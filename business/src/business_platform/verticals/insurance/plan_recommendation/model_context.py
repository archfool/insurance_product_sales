"""保险方案推荐节点的模型可见上下文投影。

本模块把保险方案 Workflow 的模型输入统一压成每个 Node 自己的封闭 ``node_context``。
这些 Model 只描述模型可见视图，不修改权威 Task 数据；如果没有这层投影，完整
``input_data``、``dependency_outputs`` 和上一轮 Candidate 会进入每个 Node Prompt，
模型需要自己在重复的深层对象中寻找引用，既增加上下文长度，也增加错误 JSON 和错误引用
的概率。投影器由 ``WorkflowAgent`` 从 ``SkillBinding`` 调用，Handler 随后仍接收完整的
``SkillExecutionContext`` 并使用权威输入重新校验。

每个 projector 都是同步、确定性、无副作用的函数：只读取
``WorkflowModelContextProjectionSource``，不调用 LLM、Repository、数据库、外部接口或
Handler。公共运行时会校验投影结果的 Model 类型并记录完整前后现场；投影失败必须在模型
调用前失败关闭，不能回退到旧的大输入，否则故障路径会绕过本次上下文边界。

当前模块同时包含主 Workflow 的 M5/M6/M9、客观 child 的 O1/O2/O4，以及主观 child 的
S1/S2/S3 投影。O3 在 V15 改为 DISABLED，由确定性 Handler 生成或复用产品快照，因此不
再需要模型投影器。

如果没有这层投影，S1 会同时收到完整 ``objective_result``、
``confirmed_customer_context``、``existing_policy_snapshot`` 和上一轮 Candidate；这些对象
既重复又要求模型自己寻找引用，容易产生超长 Prompt 和错误 JSON Pointer。这里给模型的
每条证据都有短 ID，Handler 随后用同一个 ``ClaimScenarioEvidenceBundle`` 把短 ID 解析回
正式引用。投影失败时公共 ``WorkflowAgent`` 会在模型调用前停止，不能回退到旧的大输入。

存量保单的计算事实以 ``ExistingPolicySnapshot`` 为准。正式客户档案中的
``profile.policies`` 只用来补充 API 当前没有的责任说明，并明确标为未由 API 复核；它不能
单独支持明确正面或负面结论。续保保证资料在当前快照中不存在，本模块只把它记录为资料
缺口，绝不把“没有看到失败记录”推断成“保证续保”。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum
from hashlib import sha256
from itertools import combinations
from types import MappingProxyType
from typing import Literal

from pydantic import Field, model_validator

from business_platform.verticals.insurance.models import (
    CoverageDimension,
    CustomerProfileFacts,
    CustomerType,
    FamilyMember,
    Gender,
    HealthcarePreference,
    IncomeStability,
    InsurancePolicy,
    PolicyCategory,
    PolicyStatus,
    Relationship,
)
from business_platform.verticals.insurance.plan_recommendation.models import (
    AnnualPremiumBudget,
    AdjustedInsurancePlanResult,
    ConfirmedLoadedCustomerContext,
    ConfirmedCustomerContextSnapshot,
    CustomerContextAnswerBatch,
    CustomerContextCompletionOutput,
    CustomerContextCompletionState,
    ClosedPlanModel,
    CustomerContextFieldState,
    ClaimScenarioAnalysis,
    CustomerTypeAssessment,
    CoverageAllocation,
    CriticalFieldAssessment,
    ExistingPolicyRecord,
    ExistingPolicyDisposition,
    ExistingPolicyLoadOutput,
    ExistingPolicyPosition,
    FieldValueStatus,
    InsurancePlanSnapshot,
    ObjectiveInsurancePlanResult,
    PaymentFrequency,
    PlanAssumption,
    PlanAssumptionDraft,
    PlanFieldChange,
    PlanProductLine,
    PreliminaryInsurabilityAssessment,
    ProductOffer,
    ProductOfferSnapshot,
    StructureAdjustmentOptions,
    CoverageAllocationDraft,
    ObjectivePlanProductSelectionDraft,
    PlanProductSelectionDraft,
    AdjustedPlanDraft,
    ObjectivePlanWorkflowInput,
    PlanRecommendationTaskInputV15,
    ExistingPolicySnapshot,
    FocusTopic,
    SubjectiveAdjustmentWorkflowInput,
)
from business_platform.workflows import (
    EvaluationIssueSeverity,
    IterationFeedback,
    WorkflowModelContextProjectionSource,
)

CLAIM_SCENARIO_STEP_ID = "analyze-claim-scenarios"


class NodeModelFeedbackIssue(ClosedPlanModel):
    """只把当前 Node 可执行的改进意见投影给下一轮模型。"""

    code: str = Field(min_length=1)
    message: str = Field(min_length=1)
    path: str | None = None
    severity: EvaluationIssueSeverity | None = None
    suggestion: str | None = None


class NodeModelFeedback(ClosedPlanModel):
    """替代完整上一版 Candidate 的短反馈视图。"""

    reason: str = Field(min_length=1)
    instructions: str = ""
    issues: tuple[NodeModelFeedbackIssue, ...] = ()
    previous_candidate_available: bool = False


class CustomerMemberModelContext(ClosedPlanModel):
    """给模型看的成员事实；它不是可写回正式档案的 Patch。"""

    member_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    relationship: Relationship
    age: int | None = None
    gender: Gender | None = None
    occupation: str | None = None
    occupation_risk_class: int | None = None
    city: str | None = None
    economic_pillar: bool
    income_share: Decimal | None = None
    social_insurance_type: str | None = None
    health_summary: str | None = None
    family_medical_history: str | None = None
    healthcare_preference: HealthcarePreference | None = None
    desired_retirement_age: int | None = None
    desired_retirement_monthly_spending: Decimal | None = None


class CustomerFinancialModelContext(ClosedPlanModel):
    """客户级财务摘要，保留未知负债与明确无负债的区别。"""

    currency: str = Field(min_length=1)
    annual_income: Decimal | None = None
    monthly_expenses: Decimal | None = None
    liabilities_status: Literal["unknown", "confirmed_empty", "present"]
    liability_count: int | None = None
    liquid_assets: Decimal | None = None
    non_liquid_assets: Decimal | None = None
    annual_premium_budget_in_profile: Decimal | None = None
    income_stability: IncomeStability | None = None
    income_structure: str | None = None


class CustomerCoverageNeedModelContext(ClosedPlanModel):
    """一个保障维度的家庭汇总目标，供模型分配到成员和产品。"""

    coverage_dimension: CoverageDimension
    existing_amount: Decimal = Field(ge=0)
    target_amount: Decimal = Field(ge=0)
    gap_amount: Decimal = Field(ge=0)
    measurement_basis: str = Field(min_length=1)


class CustomerProfileModelContext(ClosedPlanModel):
    """M5 所需的客户摘要；存量保单只展示数量和类别，不重复展开保单正文。"""

    customer_id: str = Field(min_length=1)
    household_name: str = Field(min_length=1)
    marital_status: str | None = None
    education_planning_intent: bool | None = None
    formal_customer_type: CustomerType | None = None
    formal_focus_topic: FocusTopic | None = None
    members: tuple[CustomerMemberModelContext, ...]
    financial: CustomerFinancialModelContext
    coverage_needs: tuple[CustomerCoverageNeedModelContext, ...] = ()
    existing_policy_count: int | None = Field(default=None, ge=0)
    existing_policy_categories: tuple[PolicyCategory, ...] = ()


class CustomerPlanningModelContext(ClosedPlanModel):
    """O1/O4/S2/S3/M9 共用的已确认客户规划摘要。"""

    customer_id: str = Field(min_length=1)
    household_name: str = Field(min_length=1)
    members: tuple[CustomerMemberModelContext, ...]
    focus_topic: FocusTopic
    annual_budget: AnnualPremiumBudget
    coverage_needs: tuple[CustomerCoverageNeedModelContext, ...] = ()
    existing_policy_count: int | None = Field(default=None, ge=0)


class CustomerContextCurrentStateModelContext(ClosedPlanModel):
    """M5 的恢复状态视图，明确当前轮次和仍未确认的字段。"""

    completed_rounds: int = Field(ge=0, le=3)
    last_applied_answer_round: int = Field(ge=0, le=3)
    field_states: tuple[CustomerContextFieldState, ...]
    unconfirmed_paths: tuple[str, ...] = ()
    customer_type_assessment: CustomerTypeAssessment
    focus_topic: FocusTopic
    focus_topic_confirmed: bool
    annual_budget: AnnualPremiumBudget | None = None
    annual_budget_confirmed: bool = False
    assumptions: tuple[PlanAssumption, ...] = ()


class CustomerContextModelContext(ClosedPlanModel):
    """M5 只读取当前客户摘要、恢复状态和本轮回答。"""

    customer_id: str = Field(min_length=1)
    initial_request_text: str = Field(min_length=1)
    customer: CustomerProfileModelContext
    current_state: CustomerContextCurrentStateModelContext | None = None
    current_answer: CustomerContextAnswerBatch | None = None
    calculation_rule: Literal["existing_policy_snapshot_wins"] = (
        "existing_policy_snapshot_wins"
    )


class CustomerContextReviewCandidateModelContext(ClosedPlanModel):
    """M6 的候选摘要，不把完整 WorkingCustomerContextSnapshot 再放入 Prompt。"""

    customer: CustomerProfileModelContext
    customer_type_assessment: CustomerTypeAssessment
    focus_topic: FocusTopic
    annual_budget: AnnualPremiumBudget
    assumptions: tuple[PlanAssumption, ...]
    critical_field_assessment: CriticalFieldAssessment
    completed_rounds: int = Field(ge=0, le=3)


class CustomerContextReviewModelContext(ClosedPlanModel):
    """M6 首轮接受或后续有限修改所需的最小候选和字段白名单。"""

    operation: Literal["create_initial_candidate", "revise_candidate"]
    candidate: CustomerContextReviewCandidateModelContext
    allowed_change_paths: tuple[str, ...] = ()
    feedback: NodeModelFeedback | None = None


class ExistingPolicyPositionModelContext(ClosedPlanModel):
    """O1 的统一保单证据子视图；API 快照是计算事实的唯一来源。"""

    as_of: date
    customer: CustomerPlanningModelContext
    policy_evidence: tuple[ClaimExistingPolicyEvidence, ...]
    evidence_gaps: tuple[ClaimEvidenceGap, ...] = ()
    feedback: NodeModelFeedback | None = None


class PreliminaryInsurabilityMemberModelContext(ClosedPlanModel):
    """O2 只展示初步可投性真正需要的成员事实。"""

    member_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    relationship: Relationship
    age: int | None = None
    gender: Gender | None = None
    occupation: str | None = None
    occupation_risk_class: int | None = None
    health_summary: str | None = None
    family_medical_history: str | None = None


class PreliminaryInsurabilityTargetModelContext(ClosedPlanModel):
    """O2 的保障维度目标；空集合表示档案尚未提供完整 CoverageNeeds。"""

    coverage_dimension: CoverageDimension
    target_amount: Decimal = Field(ge=0)
    existing_amount: Decimal = Field(ge=0)
    gap_amount: Decimal = Field(ge=0)
    measurement_basis: str = Field(min_length=1)


class PreliminaryInsurabilityModelContext(ClosedPlanModel):
    """O2 的成员事实、目标维度和当前主题。"""

    as_of: date
    members: tuple[PreliminaryInsurabilityMemberModelContext, ...]
    coverage_targets: tuple[PreliminaryInsurabilityTargetModelContext, ...] = ()
    coverage_needs_available: bool
    focus_topic: FocusTopic
    feedback: NodeModelFeedback | None = None


class ProductOfferModelContext(ClosedPlanModel):
    """O4/S3 可引用的冻结产品字段；offer_id 是可信快照中的短定位键。"""

    offer_id: str = Field(min_length=1)
    product_name: str = Field(min_length=1)
    product_category: PolicyCategory
    insurer: str = Field(min_length=1)
    coverage_dimensions: tuple[CoverageDimension, ...] = Field(
        min_length=1,
        description=(
            "该产品真实支持的 coverage 保障维度；不要根据产品名称或险种类别自行推断。"
        ),
    )
    configurable_responsibilities: tuple[str, ...] = Field(min_length=1)
    minimum_insured_age: int
    maximum_insured_age: int
    accepted_occupation_risk_classes: tuple[int, ...] = ()
    minimum_sum_assured: Decimal = Field(ge=0)
    maximum_sum_assured: Decimal = Field(gt=0)
    annual_premium_per_10000: Decimal = Field(gt=0)
    coverage_terms: tuple[str, ...] = Field(min_length=1)
    payment_term_years: tuple[int, ...] = Field(min_length=1)
    payment_frequencies: tuple[PaymentFrequency, ...] = Field(min_length=1)
    available_riders: tuple[str, ...] = ()
    preliminary_eligibility_notes: tuple[str, ...] = ()


class ProductAllocationOptionModelContext(ClosedPlanModel):
    """O4 可选的产品-保障维度闭合组合，由冻结产品快照确定性生成。

    一个 option 只描述产品能够承担哪些保障维度，不为每个产品单独创建一套同维度的
    `coverage_allocation`。同一份 Draft 中，同一 `insured_member_id` 和
    `coverage_dimension` 只有一条统一 allocation，多个 `product_selection` 可以共同引用
    它。如果没有这个边界，定寿和意外产品都需要 `death` 时，模型可能生成两条看起来都
    合法的分配项，`_resolve_objective_product_selections` 就无法确定产品应该绑定哪一条。
    """

    option_id: str = Field(min_length=1)
    offer_id: str = Field(min_length=1)
    product_name: str = Field(min_length=1)
    insurer: str = Field(min_length=1)
    coverage_dimensions: tuple[CoverageDimension, ...] = Field(
        min_length=1,
        description=(
            "选择该 option 时必须完整承担的 coverage 保障维度集合；这些维度必须在"
            "同一被保险人的 coverage_allocations 中逐项存在；同一 insured_member_id 的"
            "同一 coverage_dimension 在一份 Draft 中只能有一条 allocation，多个产品可以"
            "共同引用这条 allocation。"
        ),
    )
    selection_rule: str = Field(
        min_length=1,
        max_length=500,
        description=(
            "该选项只能把列出的保障维度分配给同一被保险人的这个产品；同一成员和同一"
            "保障维度只保留一条 coverage_allocation，多个产品需要共同承担时复用它。"
            "提交前还必须检查所有 allocation_key 唯一；修正已有 allocation 时替换原记录，"
            "不要追加重复项。"
        ),
    )


def product_allocation_option_id(
    offer_id: str,
    coverage_dimensions: tuple[CoverageDimension, ...],
) -> str:
    """生成由产品和保障维度共同决定的稳定选项 ID。"""

    dimensions = ",".join(
        sorted({dimension.value for dimension in coverage_dimensions})
    )
    return f"{offer_id}:coverage:{dimensions}"


def build_product_allocation_options(
    snapshot: ProductOfferSnapshot,
) -> tuple[ProductAllocationOptionModelContext, ...]:
    """为每个冻结产品生成全部非空保障维度组合，供 O4 选择。"""

    options: list[ProductAllocationOptionModelContext] = []
    for offer in snapshot.offers:
        dimensions = tuple(dict.fromkeys(offer.coverage_dimensions))
        for size in range(1, len(dimensions) + 1):
            for subset in combinations(dimensions, size):
                normalized_dimensions = tuple(
                    sorted(subset, key=lambda item: item.value)
                )
                options.append(
                    ProductAllocationOptionModelContext(
                        option_id=product_allocation_option_id(
                            offer.offer_id,
                            normalized_dimensions,
                        ),
                        offer_id=offer.offer_id,
                        product_name=offer.product_name,
                        insurer=offer.insurer,
                        coverage_dimensions=normalized_dimensions,
                        selection_rule=(
                            "该 option 的 coverage_dimensions="
                            f"[{', '.join(item.value for item in normalized_dimensions)}]；"
                            "在同一份 Draft 中，对同一 insured_member_id 的每个列出维度只"
                            "保留一条 coverage_allocation。多个 product_selection 共同承担"
                            "同一维度时，必须复用已经存在的 allocation，不能按产品重复创建"
                            "同一成员和维度的 allocation。不能用其他被保险人或其他维度的"
                            "allocation 替代；若没有匹配 allocation，才补充一条或改选其他"
                            "option。提交前逐项检查：每个 allocation_key 只出现一次；如果"
                            "修正已有 allocation，替换原记录，不要追加第二条。"
                        ),
                    )
                )
    return tuple(options)


class ExistingPolicyPositionResultModelContext(ClosedPlanModel):
    """O4 使用的 O1 正式结果摘要，不重复整个 O1 Prompt。"""

    dispositions: tuple[ExistingPolicyDisposition, ...]
    active_sum_assured: Decimal = Field(ge=0)
    future_annualized_premium: Decimal = Field(ge=0)
    coverage_gap_observations: tuple[str, ...]
    overlap_or_excess_risks: tuple[str, ...]
    unknown_items: tuple[str, ...]


class ObjectivePlanEditableModelContext(ClosedPlanModel):
    """O4 给模型看的当前方案可编辑视图，不含系统 ID、金额合计和 fingerprint。"""

    coverage_allocations: tuple[CoverageAllocationDraft, ...] = Field(min_length=1)
    product_selections: tuple[ObjectivePlanProductSelectionDraft, ...] = Field(
        min_length=1
    )
    design_summary: str = Field(min_length=1)
    assumptions: tuple[PlanAssumptionDraft, ...] = ()


class AdjustedPlanEditableModelContext(ClosedPlanModel):
    """S3 的完整业务方案可编辑视图，系统派生字段仍不暴露给模型。"""

    coverage_allocations: tuple[CoverageAllocationDraft, ...] = Field(min_length=1)
    product_selections: tuple[PlanProductSelectionDraft, ...] = Field(min_length=1)
    adopted_structure_option_ids: tuple[str, ...] = ()
    unadopted_option_reasons: tuple[str, ...] = ()
    adjustment_summary: str = Field(min_length=1)
    assumptions: tuple[PlanAssumptionDraft, ...] = ()


class ObjectivePlanModelContext(ClosedPlanModel):
    """O4 合并 O1/O2/O3 的真正需要部分。"""

    as_of: date
    customer: CustomerPlanningModelContext
    existing_policy_position: ExistingPolicyPositionResultModelContext
    preliminary_insurability: PreliminaryInsurabilityAssessment
    product_offers: tuple[ProductOfferModelContext, ...] = Field(min_length=1)
    product_allocation_options: tuple[
        ProductAllocationOptionModelContext, ...
    ] = Field(
        min_length=1,
        description=(
            "O4 产品选择只能使用这里列出的 option_id；每个 option_id 已绑定"
            "一个产品和一组该产品支持的保障维度。"
        ),
    )
    previous_plan: ObjectivePlanEditableModelContext | None = None
    feedback: NodeModelFeedback | None = None


class CurrentPlanStructureModelContext(ClosedPlanModel):
    """S2 只需要比较当前方案结构，不需要整个 objective/subjective Candidate。"""

    revision: int = Field(ge=1)
    coverage_allocations: tuple[CoverageAllocation, ...] = Field(min_length=1)
    products: tuple[PlanProductLine, ...] = Field(min_length=1)
    total_planned_new_coverage: Decimal = Field(ge=0)
    total_new_annualized_premium: Decimal = Field(ge=0)
    design_summary: str = Field(min_length=1)


class StructureAdjustmentModelContext(ClosedPlanModel):
    """S2 的当前结构、可比较产品选项和质量反馈。"""

    customer: CustomerPlanningModelContext
    current_plan: CurrentPlanStructureModelContext
    selected_product_offers: tuple[ProductOfferModelContext, ...] = Field(
        min_length=1
    )
    editable_dimensions: tuple[str, ...] = Field(min_length=1)
    feedback: NodeModelFeedback | None = None


class ProtectedCustomerContextModelContext(ClosedPlanModel):
    """S3 明确展示不可改变的已确认客户边界。"""

    customer_id: str = Field(min_length=1)
    confirmed_context_id: str = Field(min_length=1)
    focus_topic: FocusTopic
    annual_budget: AnnualPremiumBudget
    existing_policy_snapshot_id: str = Field(min_length=1)
    product_snapshot_id: str = Field(min_length=1)
    immutable_fields: tuple[
        Literal[
            "customer_facts",
            "focus_topic",
            "annual_budget",
            "existing_policy_snapshot",
            "product_offer_snapshot",
        ], ...]


class SubjectivePlanModelContext(ClosedPlanModel):
    """S3 的当前可编辑方案、G07/G10 结果和冻结引用。"""

    customer: CustomerPlanningModelContext
    current_plan: AdjustedPlanEditableModelContext
    product_offers: tuple[ProductOfferModelContext, ...] = Field(min_length=1)
    structure_options: StructureAdjustmentOptions
    claim_scenario_analysis: ClaimScenarioAnalysis
    preliminary_insurability: PreliminaryInsurabilityAssessment
    protected_context: ProtectedCustomerContextModelContext
    feedback: NodeModelFeedback | None = None


class FinalPlanProductModelContext(ClosedPlanModel):
    """M9 话术需要的一条最终产品行，保留稳定的 plan_line_id。"""

    plan_line_id: str = Field(min_length=1)
    offer_id: str = Field(min_length=1)
    product_name: str = Field(min_length=1)
    product_category: PolicyCategory
    insurer: str = Field(min_length=1)
    insured_member_id: str = Field(min_length=1)
    insured_member_name: str = Field(min_length=1)
    policyholder_member_id: str = Field(min_length=1)
    policyholder_member_name: str = Field(min_length=1)
    coverage_dimensions: tuple[CoverageDimension, ...] = Field(min_length=1)
    insured_amount: Decimal = Field(gt=0)
    annualized_premium: Decimal = Field(gt=0)
    coverage_term: str = Field(min_length=1)
    payment_term_years: int = Field(ge=1)
    payment_frequency: PaymentFrequency
    responsibilities: tuple[str, ...] = Field(min_length=1)
    beneficiary_arrangement: str | None = None
    waiver_selected: bool
    selected_riders: tuple[str, ...] = ()


class FinalPlanModelContext(ClosedPlanModel):
    """M9 的最终方案说明视图，不允许模型改写该方案。"""

    revision: int = Field(ge=1)
    coverage_allocations: tuple[CoverageAllocation, ...] = Field(min_length=1)
    products: tuple[FinalPlanProductModelContext, ...] = Field(min_length=1)
    total_planned_new_coverage: Decimal = Field(ge=0)
    total_new_annualized_premium: Decimal = Field(ge=0)
    design_summary: str = Field(min_length=1)
    validation_warnings: tuple[str, ...] = ()


class ProductExplanationRequirement(ClosedPlanModel):
    """M9 必须为每一条最终产品行提交的解释键。"""

    plan_line_id: str = Field(min_length=1)
    product_name: str = Field(min_length=1)
    insured_member_name: str = Field(min_length=1)
    responsibilities: tuple[str, ...] = Field(min_length=1)


class FinalDeliverableModelContext(ClosedPlanModel):
    """M9 只收到话术所需的最终方案、风险和证据摘要。"""

    customer: CustomerPlanningModelContext
    final_plan: FinalPlanModelContext
    product_explanation_requirements: tuple[
        ProductExplanationRequirement, ...
    ] = Field(min_length=1)
    existing_policy_evidence: tuple[ClaimExistingPolicyEvidence, ...]
    evidence_gaps: tuple[ClaimEvidenceGap, ...] = ()
    claim_scenario_analysis: ClaimScenarioAnalysis
    structure_adjustment_options: StructureAdjustmentOptions
    changes_from_objective: tuple[PlanFieldChange, ...]
    validation_warnings: tuple[str, ...] = ()
    feedback: NodeModelFeedback | None = None


class ClaimCustomerFactKind(StrEnum):
    """S1 允许读取的成员事实字段；是否确认由每条证据单独说明。"""

    AGE = "age"
    GENDER = "gender"
    RELATIONSHIP = "relationship"
    OCCUPATION_RISK_CLASS = "occupation_risk_class"
    HEALTH_SUMMARY = "health_summary"


class ClaimPolicyProfileMatchStatus(StrEnum):
    """API 保单是否找到了同保单号的正式档案记录。"""

    MATCHED_PROFILE = "matched_profile"
    SOURCE_ONLY = "source_only"


class ClaimResponsibilityEvidenceSource(StrEnum):
    """存量保单责任说明的来源强度。"""

    PROFILE_SUPPLEMENTAL_UNVERIFIED = "profile_supplemental_unverified"
    NOT_AVAILABLE = "not_available"


class ClaimEvidenceGapType(StrEnum):
    """统一证据视图中需要模型保守处理的资料缺口。"""

    PROFILE_ONLY_POLICY_EXCLUDED = "profile_only_policy_excluded"
    PROFILE_AND_API_FIELD_MISMATCH = "profile_and_api_field_mismatch"
    PROFILE_RESPONSIBILITY_NOT_API_VERIFIED = (
        "profile_responsibility_not_api_verified"
    )
    RENEWAL_TERMS_NOT_IN_SNAPSHOT = "renewal_terms_not_in_snapshot"


class ClaimScenarioSubjectEvidence(ClosedPlanModel):
    """当前方案涉及的一名被保险成员。"""

    member_id: str = Field(min_length=1)
    member_name: str = Field(min_length=1)
    relationship: Relationship
    plan_line_ids: tuple[str, ...] = Field(min_length=1)


class ClaimCustomerFactEvidence(ClosedPlanModel):
    """一个客户事实、确认状态及其短引用。"""

    fact_evidence_id: str = Field(min_length=1)
    member_id: str = Field(min_length=1)
    fact_kind: ClaimCustomerFactKind
    value: str
    known: bool
    status: FieldValueStatus
    source: Literal[
        "formal_profile",
        "salesperson_answer",
        "initial_request",
        "model_assumption",
    ]
    confirmed: bool

    @model_validator(mode="after")
    def validate_fact_state(self) -> ClaimCustomerFactEvidence:
        """避免把未知或未确认值展示成可支持明确结论的客户事实。"""

        if self.confirmed and not self.known:
            raise ValueError("confirmed claim customer fact must be known")
        if self.status is FieldValueStatus.CONFIRMED and not self.confirmed:
            raise ValueError("confirmed claim fact status requires confirmed=true")
        if self.status is FieldValueStatus.MISSING and self.known:
            raise ValueError("missing claim fact status requires known=false")
        return self


class ClaimExistingPolicyEvidence(ClosedPlanModel):
    """S1 使用的一份 API 权威存量保单证据。

    ``supplemental_responsibilities`` 可能来自正式档案，但
    ``responsibility_evidence_source`` 会明确说明它没有经过本次 API 快照复核。模型可以
    把这类内容作为提醒或资料不足依据，不能只凭它给出明确正面或负面结论。
    """

    policy_evidence_id: str = Field(min_length=1)
    policy_id: str = Field(min_length=1)
    policy_number: str = Field(min_length=1)
    product_name: str = Field(min_length=1)
    policy_category: PolicyCategory
    insurer: str = Field(min_length=1)
    policyholder_member_id: str = Field(min_length=1)
    insured_member_id: str = Field(min_length=1)
    status: PolicyStatus
    is_effective: bool
    sum_assured: Decimal | None = Field(default=None, ge=0)
    effective_date: date | None = None
    coverage_end_date: date | None = None
    coverage_term: str | None = None
    beneficiary: str | None = None
    claim_status: str | None = None
    accumulated_claim_count: int | None = Field(default=None, ge=0)
    accumulated_claim_amount: Decimal | None = Field(default=None, ge=0)
    profile_match_status: ClaimPolicyProfileMatchStatus
    supplemental_responsibilities: tuple[str, ...] = ()
    responsibility_evidence_source: ClaimResponsibilityEvidenceSource
    renewal_terms_status: Literal["not_present_in_snapshot"] = (
        "not_present_in_snapshot"
    )
    calculation_authority: Literal["existing_policy_snapshot_api"] = (
        "existing_policy_snapshot_api"
    )


class ClaimProposedPlanEvidence(ClosedPlanModel):
    """当前客观或上一轮主观方案中的一条拟投保产品证据。"""

    plan_evidence_id: str = Field(min_length=1)
    plan_line_id: str = Field(min_length=1)
    product_name: str = Field(min_length=1)
    product_category: PolicyCategory
    insurer: str = Field(min_length=1)
    insured_member_id: str = Field(min_length=1)
    policyholder_member_id: str = Field(min_length=1)
    coverage_dimensions: tuple[CoverageDimension, ...] = Field(min_length=1)
    insured_amount: Decimal = Field(gt=0)
    coverage_term: str = Field(min_length=1)
    responsibilities: tuple[str, ...] = Field(min_length=1)
    beneficiary_arrangement: str | None = None
    waiver_selected: bool
    selected_riders: tuple[str, ...] = ()
    evidence_status: Literal["proposed_plan_not_policy_contract"] = (
        "proposed_plan_not_policy_contract"
    )


class ClaimCoveragePositionEvidence(ClosedPlanModel):
    """当前方案已经确定性汇总的一项成员保障位置。"""

    coverage_evidence_id: str = Field(min_length=1)
    member_id: str = Field(min_length=1)
    coverage_dimension: CoverageDimension
    target_amount: Decimal = Field(ge=0)
    existing_amount: Decimal = Field(ge=0)
    gap_amount: Decimal = Field(ge=0)
    planned_new_amount: Decimal = Field(ge=0)
    responsibility: str = Field(min_length=1)


class ClaimEvidenceGap(ClosedPlanModel):
    """模型必须保守处理的一项确定性证据缺口。"""

    gap_id: str = Field(min_length=1)
    gap_type: ClaimEvidenceGapType
    evidence_ids: tuple[str, ...] = ()
    description: str = Field(min_length=1)
    strongest_allowed_conclusion: Literal[
        "advisory_or_evidence_insufficient"
    ] = "advisory_or_evidence_insufficient"


class ClaimRevisionIssue(ClosedPlanModel):
    """上一轮评价中与本次 S1 重做有关的有界问题。"""

    code: str = Field(min_length=1)
    message: str = Field(min_length=1)
    path: str | None = None
    severity: EvaluationIssueSeverity | None = None
    suggestion: str | None = None


class ClaimRevisionGuidance(ClosedPlanModel):
    """删除 previous_candidate 后保留的明确改进意见。"""

    reason: str = Field(min_length=1)
    instructions: str = ""
    issues: tuple[ClaimRevisionIssue, ...] = ()


class ClaimScenarioModelContext(ClosedPlanModel):
    """S1 唯一允许发送给模型的精简证据视图。

    本 Model 不包含完整 ``objective_result``、完整 ``confirmed_customer_context`` 或原始
    ``existing_policy_snapshot``。当前固定情景只有 `death` 和 `renewal_failure`，由
    `fixed_scenarios` 和 Tool Schema 同时表达；证据目录则保持一层数组，模型只需从目录
    选择短 ID，不再复制深层业务对象。`scenario_subjects` 由当前拟投产品的
    `insured_member_id` 确定，`coverage_positions` 只能包含这些成员；这样模型看到的
    保障位置和产品证据属于同一个范围。如果不定义这条边界，方案中尚未配置产品的其它
    成员仍会被送进 S1，`validate_evidence_catalog` 就会在模型调用前拒绝上下文。

    这个 Model 的作用是把“模型可以看到什么”固定下来，避免 Prompt 中写了证据但实际
    没有提供，或者模型提交了代码没有规则支持的情景。如果没有它，模型可能直接根据完整
    方案快照自由推断，Handler 也难以判断引用是否来自本轮冻结数据。`project_claim_scenario_model_context`
    负责生成它，`formalize_claim_scenarios` 再使用同源的证据目录做最终确定性校验。
    """

    as_of: date
    fixed_scenarios: tuple[Literal["death", "renewal_failure"], ...] = (
        "death",
        "renewal_failure",
    )
    scenario_subjects: tuple[ClaimScenarioSubjectEvidence, ...] = Field(
        min_length=1
    )
    customer_fact_evidence: tuple[ClaimCustomerFactEvidence, ...]
    existing_policy_evidence: tuple[ClaimExistingPolicyEvidence, ...]
    proposed_plan_evidence: tuple[ClaimProposedPlanEvidence, ...] = Field(
        min_length=1
    )
    coverage_positions: tuple[ClaimCoveragePositionEvidence, ...] = Field(
        min_length=1
    )
    evidence_gaps: tuple[ClaimEvidenceGap, ...] = ()
    revision_guidance: ClaimRevisionGuidance | None = None
    scope_rule: Literal[
        "aggregate_all_insured_members_for_each_fixed_scenario"
    ] = "aggregate_all_insured_members_for_each_fixed_scenario"
    policy_authority_rule: Literal[
        "api_snapshot_wins_profile_responsibilities_are_advisory_only"
    ] = "api_snapshot_wins_profile_responsibilities_are_advisory_only"
    renewal_rule: Literal[
        "missing_renewal_terms_never_mean_guaranteed_renewal"
    ] = "missing_renewal_terms_never_mean_guaranteed_renewal"
    # 当前 API 和产品快照都没有保证续保条款。单独保留这个布尔事实，是为了让
    # ``formalize_claim_scenarios`` 可以确定性拒绝模型给出的明确正面结论，而不是只靠
    # Prompt 中一句提醒。将来权威数据源真正提供续保条款时，应先扩展强类型证据，再由
    # builder 根据证据计算该值，不能让模型自行填写。
    renewal_terms_known: Literal[False] = False
    conclusion_boundary: Literal["不是正式理赔结论"] = "不是正式理赔结论"

    @model_validator(mode="after")
    def validate_evidence_catalog(self) -> ClaimScenarioModelContext:
        """保证短 ID、成员范围和 gap 引用在发给模型前已经闭合。"""

        subject_ids = tuple(item.member_id for item in self.scenario_subjects)
        if len(subject_ids) != len(set(subject_ids)):
            raise ValueError("claim scenario subject member ids must be unique")
        if self.fixed_scenarios != ("death", "renewal_failure"):
            raise ValueError(
                "claim scenario model context requires death and renewal_failure"
            )
        evidence_groups = (
            tuple(item.fact_evidence_id for item in self.customer_fact_evidence),
            tuple(item.policy_evidence_id for item in self.existing_policy_evidence),
            tuple(item.plan_evidence_id for item in self.proposed_plan_evidence),
            tuple(item.coverage_evidence_id for item in self.coverage_positions),
            tuple(item.gap_id for item in self.evidence_gaps),
        )
        all_evidence_ids = tuple(
            evidence_id for group in evidence_groups for evidence_id in group
        )
        if len(all_evidence_ids) != len(set(all_evidence_ids)):
            raise ValueError("claim scenario evidence ids must be globally unique")
        subject_set = set(subject_ids)
        if any(
            item.member_id not in subject_set
            for item in self.customer_fact_evidence
        ):
            raise ValueError("claim customer fact references a non-subject member")
        if any(
            item.insured_member_id not in subject_set
            for item in self.existing_policy_evidence
        ):
            raise ValueError("claim policy evidence references a non-subject member")
        if any(
            item.member_id not in subject_set for item in self.coverage_positions
        ):
            raise ValueError("claim coverage position references a non-subject member")
        if {
            item.insured_member_id for item in self.proposed_plan_evidence
        } != subject_set:
            raise ValueError(
                "claim proposed plan evidence must cover all scenario subjects"
            )
        allowed_gap_references = {
            evidence_id
            for group in evidence_groups[:-1]
            for evidence_id in group
        }
        unknown_gap_references = {
            evidence_id
            for gap in self.evidence_gaps
            for evidence_id in gap.evidence_ids
            if evidence_id not in allowed_gap_references
        }
        if unknown_gap_references:
            raise ValueError("claim evidence gap references unknown evidence ids")
        return self


@dataclass(frozen=True, slots=True)
class ClaimScenarioEvidenceBundle:
    """模型视图与 Handler 正式引用目录的一次性确定性结果。

    ``model_context`` 会发给模型；五张 Mapping/成员目录只留在 Python 内存中，Handler 用它们
    解析模型返回的短 ID。两者由同一个 builder 同时生成，避免 Prompt 展示的 ID 与
    Handler 校验目录分别实现后逐渐漂移。
    """

    model_context: ClaimScenarioModelContext
    fact_references: Mapping[str, str]
    policy_references: Mapping[str, str]
    plan_references: Mapping[str, str]
    gap_references: Mapping[str, str]
    strong_fact_evidence_ids: frozenset[str]
    subject_member_ids: tuple[str, ...]


def _project_feedback(feedback: IterationFeedback | None) -> NodeModelFeedback | None:
    """只复制结构化反馈，不把上一版完整 Candidate 重新放进模型上下文。"""

    if feedback is None:
        return None
    return NodeModelFeedback(
        reason=feedback.reason,
        instructions=feedback.instructions,
        issues=tuple(
            NodeModelFeedbackIssue(
                code=issue.code,
                message=issue.message,
                path=issue.path,
                severity=issue.severity,
                suggestion=issue.suggestion,
            )
            for issue in feedback.issues
        ),
        previous_candidate_available=bool(feedback.previous_candidate),
    )


def _member_model_context(member: FamilyMember) -> CustomerMemberModelContext:
    return CustomerMemberModelContext(
        member_id=member.id,
        name=member.name,
        relationship=member.relationship,
        age=member.age,
        gender=member.gender,
        occupation=member.occupation,
        occupation_risk_class=member.occupation_risk_class,
        city=member.city,
        economic_pillar=member.economic_pillar,
        income_share=member.income_share,
        social_insurance_type=member.social_insurance_type,
        health_summary=member.health_summary,
        family_medical_history=member.family_medical_history,
        healthcare_preference=member.healthcare_preference,
        desired_retirement_age=member.desired_retirement_age,
        desired_retirement_monthly_spending=member.desired_retirement_monthly_spending,
    )


def _insurability_member_model_context(
    member: FamilyMember,
) -> PreliminaryInsurabilityMemberModelContext:
    return PreliminaryInsurabilityMemberModelContext(
        member_id=member.id,
        name=member.name,
        relationship=member.relationship,
        age=member.age,
        gender=member.gender,
        occupation=member.occupation,
        occupation_risk_class=member.occupation_risk_class,
        health_summary=member.health_summary,
        family_medical_history=member.family_medical_history,
    )


def _coverage_need_model_context(
    profile: CustomerProfileFacts,
) -> tuple[CustomerCoverageNeedModelContext, ...]:
    if profile.coverage_needs is None:
        return ()
    return tuple(
        CustomerCoverageNeedModelContext(
            coverage_dimension=dimension,
            existing_amount=amounts.existing_amount,
            target_amount=amounts.target_amount,
            gap_amount=amounts.gap_amount,
            measurement_basis=amounts.measurement_basis,
        )
        for dimension, amounts in sorted(
            profile.coverage_needs.by_dimension().items(),
            key=lambda item: item[0].value,
        )
    )


def _financial_model_context(profile: CustomerProfileFacts) -> CustomerFinancialModelContext:
    financial = profile.financial
    liabilities_status: Literal["unknown", "confirmed_empty", "present"]
    if financial.liabilities is None:
        liabilities_status = "unknown"
        liability_count = None
    elif not financial.liabilities:
        liabilities_status = "confirmed_empty"
        liability_count = 0
    else:
        liabilities_status = "present"
        liability_count = len(financial.liabilities)
    return CustomerFinancialModelContext(
        currency=financial.currency,
        annual_income=financial.annual_income,
        monthly_expenses=financial.monthly_expenses,
        liabilities_status=liabilities_status,
        liability_count=liability_count,
        liquid_assets=financial.liquid_assets,
        non_liquid_assets=financial.non_liquid_assets,
        annual_premium_budget_in_profile=financial.annual_premium_budget,
        income_stability=financial.income_stability,
        income_structure=financial.income_structure,
    )


def _profile_model_context(
    profile: CustomerProfileFacts,
    *,
    policy_snapshot: ExistingPolicySnapshot | None = None,
) -> CustomerProfileModelContext:
    if policy_snapshot is not None:
        policy_count: int | None = len(policy_snapshot.policies)
        categories = tuple(
            sorted(
                {item.policy_category for item in policy_snapshot.policies},
                key=lambda item: item.value,
            )
        )
    elif profile.policies is not None:
        policy_count = len(profile.policies)
        categories = tuple(
            sorted(
                {item.category for item in profile.policies},
                key=lambda item: item.value,
            )
        )
    else:
        policy_count = None
        categories = ()
    return CustomerProfileModelContext(
        customer_id=profile.customer_id,
        household_name=profile.household_name,
        marital_status=profile.marital_status,
        education_planning_intent=profile.education_planning_intent,
        formal_customer_type=profile.customer_type,
        formal_focus_topic=profile.focus_topic,
        members=tuple(_member_model_context(member) for member in profile.members),
        financial=_financial_model_context(profile),
        coverage_needs=_coverage_need_model_context(profile),
        existing_policy_count=policy_count,
        existing_policy_categories=categories,
    )


def _planning_model_context(
    confirmed: ConfirmedCustomerContextSnapshot,
    *,
    policy_snapshot: ExistingPolicySnapshot,
) -> CustomerPlanningModelContext:
    profile = confirmed.working_customer_context.profile
    return CustomerPlanningModelContext(
        customer_id=profile.customer_id,
        household_name=profile.household_name,
        members=tuple(_member_model_context(member) for member in profile.members),
        focus_topic=confirmed.focus_topic,
        annual_budget=confirmed.annual_budget,
        coverage_needs=_coverage_need_model_context(profile),
        existing_policy_count=len(policy_snapshot.policies),
    )


def _planning_model_context_from_profile(
    profile: CustomerProfileFacts,
    *,
    focus_topic: FocusTopic,
    annual_budget: AnnualPremiumBudget,
    policy_snapshot: ExistingPolicySnapshot | None = None,
) -> CustomerPlanningModelContext:
    return CustomerPlanningModelContext(
        customer_id=profile.customer_id,
        household_name=profile.household_name,
        members=tuple(_member_model_context(member) for member in profile.members),
        focus_topic=focus_topic,
        annual_budget=annual_budget,
        coverage_needs=_coverage_need_model_context(profile),
        existing_policy_count=(
            len(policy_snapshot.policies)
            if policy_snapshot is not None
            else (len(profile.policies) if profile.policies is not None else None)
        ),
    )


def _customer_context_state_model_context(
    state: CustomerContextCompletionState,
) -> CustomerContextCurrentStateModelContext:
    return CustomerContextCurrentStateModelContext(
        completed_rounds=state.completed_rounds,
        last_applied_answer_round=state.last_applied_answer_round,
        field_states=state.field_states,
        unconfirmed_paths=tuple(
            item.field_path for item in state.field_states if not item.confirmed
        ),
        customer_type_assessment=state.customer_type_assessment,
        focus_topic=state.focus_topic,
        focus_topic_confirmed=state.focus_topic_confirmed,
        annual_budget=state.annual_budget,
        annual_budget_confirmed=state.annual_budget_confirmed,
        assumptions=state.assumptions,
    )


_REVIEW_MEMBER_FIELD_TOKENS: dict[str, tuple[str, ...]] = {
    "name": ("姓名", "名字", "name"),
    "relationship": ("关系", "身份", "relationship"),
    "age": ("年龄", "age"),
    "gender": ("性别", "gender"),
    "occupation": ("职业", "工作", "occupation"),
    "occupation_risk_class": ("职业风险", "职业类别", "risk class"),
    "city": ("城市", "地区", "city"),
    "economic_pillar": ("经济支柱", "家庭支柱", "economic pillar"),
    "income_share": ("收入占比", "收入份额", "income share"),
    "social_insurance_type": ("社保", "医保", "social insurance"),
    "health_summary": ("健康", "病史", "health"),
    "family_medical_history": ("家族病史", "family medical"),
    "healthcare_preference": ("就医偏好", "医疗偏好", "healthcare"),
    "desired_retirement_age": ("退休年龄", "retirement age"),
    "desired_retirement_monthly_spending": (
        "退休月支出",
        "退休生活费",
        "retirement spending",
    ),
}
_REVIEW_FINANCIAL_FIELD_TOKENS: dict[str, tuple[str, ...]] = {
    "annual_income": ("年收入", "收入", "annual income"),
    "monthly_expenses": ("月支出", "支出", "monthly expenses"),
    "liabilities": ("负债", "贷款", "liabilities"),
    "liquid_assets": ("流动资产", "现金", "liquid assets"),
    "non_liquid_assets": ("非流动资产", "固定资产", "non-liquid assets"),
    "income_stability": ("收入稳定", "收入波动", "income stability"),
    "income_structure": ("收入结构", "income structure"),
}


def _mentions(text: str, tokens: tuple[str, ...]) -> bool:
    lowered = text.lower()
    return any(token.lower() in lowered for token in tokens)


def _review_allowed_change_paths(
    profile: CustomerProfileFacts,
    instructions: str,
) -> tuple[str, ...]:
    """把 Review instructions 确定性收窄为字段路径，仅作为模型提示白名单。"""

    if not instructions:
        return ()
    paths: list[str] = []
    for member in profile.members:
        identified = _mentions(instructions, (member.id, member.name))
        if len(profile.members) == 1:
            identified = identified or _mentions(instructions, ("客户", "本人", "成员"))
        if not identified:
            continue
        for field_name, tokens in _REVIEW_MEMBER_FIELD_TOKENS.items():
            if _mentions(instructions, tokens):
                paths.append(f"/profile/members/{member.id}/{field_name}")
    for field_name, tokens in _REVIEW_FINANCIAL_FIELD_TOKENS.items():
        if _mentions(instructions, tokens):
            paths.append(f"/financial/{field_name}")
    if _mentions(instructions, ("保障需求", "保额", "coverage")):
        paths.append("/coverage_needs")
    if _mentions(instructions, ("客户类型", "判型", "customer_type")):
        paths.append("/customer_type")
    if _mentions(instructions, ("关注主题", "咨询主题", "focus_topic")):
        paths.append("/focus_topic")
    if _mentions(instructions, ("预算", "保费上限", "annual_budget")):
        paths.append("/annual_budget")
    return tuple(dict.fromkeys(paths))


def _plan_assumption_drafts(
    assumptions: tuple[PlanAssumption, ...],
) -> tuple[PlanAssumptionDraft, ...]:
    return tuple(
        PlanAssumptionDraft(
            field_path=item.field_path,
            assumption=item.assumption,
            consequence_if_wrong=item.consequence_if_wrong,
            verification_value=item.verification_value,
        )
        for item in assumptions
    )


def _current_plan_structure(plan: InsurancePlanSnapshot) -> CurrentPlanStructureModelContext:
    return CurrentPlanStructureModelContext(
        revision=plan.revision,
        coverage_allocations=plan.coverage_allocations,
        products=plan.products,
        total_planned_new_coverage=plan.total_planned_new_coverage,
        total_new_annualized_premium=plan.total_new_annualized_premium,
        design_summary=plan.design_summary,
    )


def _allocation_keys_by_id(plan: InsurancePlanSnapshot) -> dict[str, str]:
    return {item.allocation_id: item.allocation_key for item in plan.coverage_allocations}


def _objective_editable_plan(plan: InsurancePlanSnapshot) -> ObjectivePlanEditableModelContext:
    allocation_keys = _allocation_keys_by_id(plan)
    selections: list[ObjectivePlanProductSelectionDraft] = []
    for line in plan.products:
        missing = tuple(
            allocation_id
            for allocation_id in line.allocation_ids
            if allocation_id not in allocation_keys
        )
        if missing:
            raise ValueError(
                "plan product line references unknown allocation IDs: "
                f"{missing}"
            )
        selections.append(
            ObjectivePlanProductSelectionDraft(
                product_option_id=product_allocation_option_id(
                    line.offer_id,
                    line.coverage_dimensions,
                ),
                insured_member_id=line.insured_member_id,
                policyholder_member_id=line.policyholder_member_id,
                insured_amount=line.insured_amount,
                coverage_term=line.coverage_term,
                payment_term_years=line.payment_term_years,
                payment_frequency=line.payment_frequency,
                responsibilities=line.responsibilities,
                beneficiary_arrangement=line.beneficiary_arrangement,
                waiver_selected=line.waiver_selected,
                selected_riders=line.selected_riders,
                rationale=line.rationale,
            )
        )
    return ObjectivePlanEditableModelContext(
        coverage_allocations=tuple(
            CoverageAllocationDraft(
                allocation_key=item.allocation_key,
                member_id=item.member_id,
                coverage_dimension=item.coverage_dimension,
                target_amount=item.target_amount,
                planned_new_amount=item.planned_new_amount,
                responsibility=item.responsibility,
                rationale=item.rationale,
            )
            for item in plan.coverage_allocations
        ),
        product_selections=tuple(selections),
        design_summary=plan.design_summary,
        assumptions=_plan_assumption_drafts(plan.assumptions),
    )


def _adjusted_editable_plan(
    plan: InsurancePlanSnapshot,
    *,
    adopted_option_ids: tuple[str, ...] = (),
    unadopted_option_reasons: tuple[str, ...] = (),
) -> AdjustedPlanEditableModelContext:
    allocation_keys = _allocation_keys_by_id(plan)
    selections: list[PlanProductSelectionDraft] = []
    for line in plan.products:
        missing = tuple(
            allocation_id
            for allocation_id in line.allocation_ids
            if allocation_id not in allocation_keys
        )
        if missing:
            raise ValueError(
                "plan product line references unknown allocation IDs: "
                f"{missing}"
            )
        selections.append(
            PlanProductSelectionDraft(
                offer_id=line.offer_id,
                insured_member_id=line.insured_member_id,
                policyholder_member_id=line.policyholder_member_id,
                allocation_keys=tuple(
                    allocation_keys[allocation_id]
                    for allocation_id in line.allocation_ids
                ),
                insured_amount=line.insured_amount,
                coverage_term=line.coverage_term,
                payment_term_years=line.payment_term_years,
                payment_frequency=line.payment_frequency,
                responsibilities=line.responsibilities,
                beneficiary_arrangement=line.beneficiary_arrangement,
                waiver_selected=line.waiver_selected,
                selected_riders=line.selected_riders,
                rationale=line.rationale,
            )
        )
    return AdjustedPlanEditableModelContext(
        coverage_allocations=tuple(
            CoverageAllocationDraft(
                allocation_key=item.allocation_key,
                member_id=item.member_id,
                coverage_dimension=item.coverage_dimension,
                target_amount=item.target_amount,
                planned_new_amount=item.planned_new_amount,
                responsibility=item.responsibility,
                rationale=item.rationale,
            )
            for item in plan.coverage_allocations
        ),
        product_selections=tuple(selections),
        adopted_structure_option_ids=adopted_option_ids,
        unadopted_option_reasons=unadopted_option_reasons,
        adjustment_summary=plan.design_summary,
        assumptions=_plan_assumption_drafts(plan.assumptions),
    )


def _product_offer_model_context(
    offer: ProductOffer,
) -> ProductOfferModelContext:
    return ProductOfferModelContext(
        offer_id=offer.offer_id,
        product_name=offer.product_name,
        product_category=offer.product_category,
        insurer=offer.insurer,
        coverage_dimensions=offer.coverage_dimensions,
        configurable_responsibilities=offer.configurable_responsibilities,
        minimum_insured_age=offer.minimum_insured_age,
        maximum_insured_age=offer.maximum_insured_age,
        accepted_occupation_risk_classes=offer.accepted_occupation_risk_classes,
        minimum_sum_assured=offer.minimum_sum_assured,
        maximum_sum_assured=offer.maximum_sum_assured,
        annual_premium_per_10000=offer.annual_premium_per_10000,
        coverage_terms=offer.coverage_terms,
        payment_term_years=offer.payment_term_years,
        payment_frequencies=offer.payment_frequencies,
        available_riders=offer.available_riders,
        preliminary_eligibility_notes=offer.preliminary_eligibility_notes,
    )


def _existing_policy_position_result_context(
    result: ExistingPolicyPosition,
) -> ExistingPolicyPositionResultModelContext:
    return ExistingPolicyPositionResultModelContext(
        dispositions=result.dispositions,
        active_sum_assured=result.active_sum_assured,
        future_annualized_premium=result.future_annualized_premium,
        coverage_gap_observations=result.coverage_gap_observations,
        overlap_or_excess_risks=result.overlap_or_excess_risks,
        unknown_items=result.unknown_items,
    )


def _selected_product_offers(
    plan: InsurancePlanSnapshot,
    snapshot: ProductOfferSnapshot,
) -> tuple[ProductOfferModelContext, ...]:
    selected_ids = {item.offer_id for item in plan.products}
    offers = tuple(
        _product_offer_model_context(offer)
        for offer in snapshot.offers
        if offer.offer_id in selected_ids
    )
    if not offers:
        raise ValueError("current plan has no products in the frozen product snapshot")
    return offers


def _previous_objective_result_from_feedback(
    feedback: IterationFeedback | None,
) -> ObjectiveInsurancePlanResult | None:
    if feedback is None or not feedback.previous_candidate:
        return None
    return ObjectiveInsurancePlanResult.model_validate(feedback.previous_candidate)


def _previous_adjusted_result_from_feedback(
    feedback: IterationFeedback | None,
) -> AdjustedInsurancePlanResult | None:
    if feedback is None or not feedback.previous_candidate:
        return None
    return AdjustedInsurancePlanResult.model_validate(feedback.previous_candidate)


def _current_subjective_plan(
    workflow_input: SubjectiveAdjustmentWorkflowInput,
    feedback: IterationFeedback | None,
) -> InsurancePlanSnapshot:
    previous = _previous_adjusted_result_from_feedback(feedback)
    return previous.final_plan_candidate if previous else workflow_input.objective_result.plan


def _protected_context_model_context(
    workflow_input: SubjectiveAdjustmentWorkflowInput,
) -> ProtectedCustomerContextModelContext:
    confirmed = workflow_input.confirmed_customer_context
    return ProtectedCustomerContextModelContext(
        customer_id=confirmed.working_customer_context.profile.customer_id,
        confirmed_context_id=confirmed.confirmed_context_id,
        focus_topic=confirmed.focus_topic,
        annual_budget=confirmed.annual_budget,
        existing_policy_snapshot_id=workflow_input.existing_policy_snapshot.snapshot_id,
        product_snapshot_id=workflow_input.objective_result.product_offer_snapshot.snapshot_id,
        immutable_fields=(
            "customer_facts",
            "focus_topic",
            "annual_budget",
            "existing_policy_snapshot",
            "product_offer_snapshot",
        ),
    )


def _final_plan_model_context(
    plan: InsurancePlanSnapshot,
) -> FinalPlanModelContext:
    return FinalPlanModelContext(
        revision=plan.revision,
        coverage_allocations=plan.coverage_allocations,
        products=tuple(
            FinalPlanProductModelContext(
                plan_line_id=item.plan_line_id,
                offer_id=item.offer_id,
                product_name=item.product_name,
                product_category=item.product_category,
                insurer=item.insurer,
                insured_member_id=item.insured_member_id,
                insured_member_name=item.insured_member_name,
                policyholder_member_id=item.policyholder_member_id,
                policyholder_member_name=item.policyholder_member_name,
                coverage_dimensions=item.coverage_dimensions,
                insured_amount=item.insured_amount,
                annualized_premium=item.annualized_premium,
                coverage_term=item.coverage_term,
                payment_term_years=item.payment_term_years,
                payment_frequency=item.payment_frequency,
                responsibilities=item.responsibilities,
                beneficiary_arrangement=item.beneficiary_arrangement,
                waiver_selected=item.waiver_selected,
                selected_riders=item.selected_riders,
            )
            for item in plan.products
        ),
        total_planned_new_coverage=plan.total_planned_new_coverage,
        total_new_annualized_premium=plan.total_new_annualized_premium,
        design_summary=plan.design_summary,
        validation_warnings=plan.validation_warnings,
    )


def _product_explanation_requirements(
    plan: InsurancePlanSnapshot,
) -> tuple[ProductExplanationRequirement, ...]:
    return tuple(
        ProductExplanationRequirement(
            plan_line_id=item.plan_line_id,
            product_name=item.product_name,
            insured_member_name=item.insured_member_name,
            responsibilities=item.responsibilities,
        )
        for item in plan.products
    )


def project_customer_context_model_context(
    source: WorkflowModelContextProjectionSource,
) -> CustomerContextModelContext:
    """M5 投影当前回答和恢复状态；Handler 仍以完整 Task 输入执行。"""

    if source.step.id != "complete-customer-context":
        raise ValueError(f"customer context projector received unexpected step: {source.step.id}")
    task_input = PlanRecommendationTaskInputV15.model_validate(source.input_data)
    loaded = ConfirmedLoadedCustomerContext.model_validate(
        source.dependency_outputs["review-loaded-context"]
    )
    state = (
        CustomerContextCompletionState.model_validate(source.current_step_output)
        if source.current_step_output
        else None
    )
    profile = state.profile if state is not None else loaded.stored_profile_snapshot.profile
    return CustomerContextModelContext(
        customer_id=task_input.customer_id,
        initial_request_text=task_input.initial_request_text,
        customer=_profile_model_context(
            profile,
            policy_snapshot=loaded.existing_policy_snapshot,
        ),
        current_state=(
            _customer_context_state_model_context(state) if state is not None else None
        ),
        current_answer=task_input.customer_context_answer,
    )


def _review_candidate_model_context(
    candidate: CustomerContextCompletionOutput,
) -> CustomerContextReviewCandidateModelContext:
    return CustomerContextReviewCandidateModelContext(
        customer=_profile_model_context(candidate.working_customer_context.profile),
        customer_type_assessment=candidate.customer_type_assessment,
        focus_topic=candidate.focus_topic,
        annual_budget=candidate.annual_budget,
        assumptions=candidate.assumptions,
        critical_field_assessment=candidate.critical_field_assessment,
        completed_rounds=candidate.completed_rounds,
    )


def project_customer_context_review_model_context(
    source: WorkflowModelContextProjectionSource,
) -> CustomerContextReviewModelContext:
    """M6 首轮只给候选，修改轮再给明确 instructions 的字段白名单。"""

    if source.step.id != "review-completed-customer-context":
        raise ValueError(
            "customer context review projector received unexpected step: "
            f"{source.step.id}"
        )
    feedback = _project_feedback(source.iteration_feedback)
    if source.iteration_feedback is None or not source.iteration_feedback.previous_candidate:
        candidate = CustomerContextCompletionOutput.model_validate(
            source.dependency_outputs["complete-customer-context"]
        )
        profile = candidate.working_customer_context.profile
        operation: Literal["create_initial_candidate", "revise_candidate"] = (
            "create_initial_candidate"
        )
    else:
        previous = ConfirmedCustomerContextSnapshot.model_validate(
            source.iteration_feedback.previous_candidate
        )
        candidate = CustomerContextCompletionOutput(
            working_customer_context=previous.working_customer_context,
            customer_type_assessment=previous.customer_type_assessment,
            focus_topic=previous.focus_topic,
            annual_budget=previous.annual_budget,
            assumptions=previous.assumptions,
            critical_field_assessment=previous.critical_field_assessment,
            completed_rounds=previous.completed_rounds,
        )
        profile = previous.working_customer_context.profile
        operation = "revise_candidate"
    return CustomerContextReviewModelContext(
        operation=operation,
        candidate=_review_candidate_model_context(candidate),
        allowed_change_paths=_review_allowed_change_paths(
            profile,
            source.iteration_feedback.instructions
            if source.iteration_feedback is not None
            else "",
        ),
        feedback=feedback,
    )


def project_existing_policy_position_model_context(
    source: WorkflowModelContextProjectionSource,
) -> ExistingPolicyPositionModelContext:
    """O1 使用 API 权威保单证据和档案差异提示，不把四份原始保单结构重复给模型。"""

    if source.step.id != "analyze-existing-policy-position":
        raise ValueError(
            "existing policy position projector received unexpected step: "
            f"{source.step.id}"
        )
    workflow_input = ObjectivePlanWorkflowInput.model_validate(source.input_data)
    profile = workflow_input.confirmed_customer_context.working_customer_context.profile
    subject_ids = tuple(member.id for member in profile.members)
    policies, _, gaps = _build_existing_policy_evidence(
        profile=profile,
        snapshot=workflow_input.existing_policy_snapshot,
        subject_member_ids=subject_ids,
    )
    return ExistingPolicyPositionModelContext(
        as_of=workflow_input.as_of,
        customer=_planning_model_context(
            workflow_input.confirmed_customer_context,
            policy_snapshot=workflow_input.existing_policy_snapshot,
        ),
        policy_evidence=policies,
        evidence_gaps=gaps,
        feedback=_project_feedback(source.iteration_feedback),
    )


def project_preliminary_insurability_model_context(
    source: WorkflowModelContextProjectionSource,
) -> PreliminaryInsurabilityModelContext:
    """O2 只展示成员健康/年龄/职业和保障目标，不展示并行 Node 的完整结果。"""

    if source.step.id != "build-preliminary-insurability-constraints":
        raise ValueError(
            "preliminary insurability projector received unexpected step: "
            f"{source.step.id}"
        )
    workflow_input = ObjectivePlanWorkflowInput.model_validate(source.input_data)
    profile = workflow_input.confirmed_customer_context.working_customer_context.profile
    targets = tuple(
        PreliminaryInsurabilityTargetModelContext(
            coverage_dimension=item.coverage_dimension,
            target_amount=item.target_amount,
            existing_amount=item.existing_amount,
            gap_amount=item.gap_amount,
            measurement_basis=item.measurement_basis,
        )
        for item in _coverage_need_model_context(profile)
    )
    return PreliminaryInsurabilityModelContext(
        as_of=workflow_input.as_of,
        members=tuple(
            _insurability_member_model_context(member) for member in profile.members
        ),
        coverage_targets=targets,
        coverage_needs_available=profile.coverage_needs is not None,
        focus_topic=workflow_input.confirmed_customer_context.focus_topic,
        feedback=_project_feedback(source.iteration_feedback),
    )


def project_objective_plan_model_context(
    source: WorkflowModelContextProjectionSource,
) -> ObjectivePlanModelContext:
    """O4 合并精简的 O1/O2 结果和冻结产品目录，保留当前方案供有界修改。"""

    if source.step.id != "design-coverage-product-and-core-structure":
        raise ValueError(
            "objective plan projector received unexpected step: " f"{source.step.id}"
        )
    workflow_input = ObjectivePlanWorkflowInput.model_validate(source.input_data)
    existing = ExistingPolicyPosition.model_validate(
        source.dependency_outputs["analyze-existing-policy-position"]
    )
    insurability = PreliminaryInsurabilityAssessment.model_validate(
        source.dependency_outputs["build-preliminary-insurability-constraints"]
    )
    products = ProductOfferSnapshot.model_validate(
        source.dependency_outputs["load-eligible-product-offers-snapshot"]
    )
    previous = _previous_objective_result_from_feedback(source.iteration_feedback)
    return ObjectivePlanModelContext(
        as_of=workflow_input.as_of,
        customer=_planning_model_context(
            workflow_input.confirmed_customer_context,
            policy_snapshot=workflow_input.existing_policy_snapshot,
        ),
        existing_policy_position=_existing_policy_position_result_context(existing),
        preliminary_insurability=insurability,
        product_offers=tuple(
            _product_offer_model_context(offer) for offer in products.offers
        ),
        product_allocation_options=build_product_allocation_options(products),
        previous_plan=_objective_editable_plan(previous.plan) if previous else None,
        feedback=_project_feedback(source.iteration_feedback),
    )


def project_structure_adjustment_model_context(
    source: WorkflowModelContextProjectionSource,
) -> StructureAdjustmentModelContext:
    """S2 只读取当前方案结构和已选产品的可配置项。"""

    if source.step.id != "analyze-structure-adjustment-options":
        raise ValueError(
            "structure adjustment projector received unexpected step: "
            f"{source.step.id}"
        )
    workflow_input = SubjectiveAdjustmentWorkflowInput.model_validate(source.input_data)
    plan = _current_subjective_plan(workflow_input, source.iteration_feedback)
    return StructureAdjustmentModelContext(
        customer=_planning_model_context(
            workflow_input.confirmed_customer_context,
            policy_snapshot=workflow_input.existing_policy_snapshot,
        ),
        current_plan=_current_plan_structure(plan),
        selected_product_offers=_selected_product_offers(
            plan,
            workflow_input.objective_result.product_offer_snapshot,
        ),
        editable_dimensions=(
            "coverage_term",
            "payment_term_years",
            "payment_frequency",
            "insured_amount",
            "responsibilities",
            "selected_riders",
            "beneficiary_arrangement",
        ),
        feedback=_project_feedback(source.iteration_feedback),
    )


def project_subjective_plan_model_context(
    source: WorkflowModelContextProjectionSource,
) -> SubjectivePlanModelContext:
    """S3 接收可编辑方案视图、G07/G10、产品白名单和不可变客户边界。"""

    if source.step.id != "apply-subjective-plan-adjustment":
        raise ValueError(
            "subjective plan projector received unexpected step: " f"{source.step.id}"
        )
    workflow_input = SubjectiveAdjustmentWorkflowInput.model_validate(source.input_data)
    adjusted = _previous_adjusted_result_from_feedback(source.iteration_feedback)
    current_plan = adjusted.final_plan_candidate if adjusted else workflow_input.objective_result.plan
    structures = StructureAdjustmentOptions.model_validate(
        source.dependency_outputs["analyze-structure-adjustment-options"]
    )
    claim_analysis = ClaimScenarioAnalysis.model_validate(
        source.dependency_outputs["analyze-claim-scenarios"]
    )
    return SubjectivePlanModelContext(
        customer=_planning_model_context(
            workflow_input.confirmed_customer_context,
            policy_snapshot=workflow_input.existing_policy_snapshot,
        ),
        current_plan=_adjusted_editable_plan(
            current_plan,
            adopted_option_ids=(adjusted.adopted_structure_option_ids if adjusted else ()),
            unadopted_option_reasons=(adjusted.unadopted_option_reasons if adjusted else ()),
        ),
        product_offers=tuple(
            _product_offer_model_context(offer)
            for offer in workflow_input.objective_result.product_offer_snapshot.offers
        ),
        structure_options=structures,
        claim_scenario_analysis=claim_analysis,
        preliminary_insurability=workflow_input.objective_result.preliminary_insurability,
        protected_context=_protected_context_model_context(workflow_input),
        feedback=_project_feedback(source.iteration_feedback),
    )


def project_final_deliverable_model_context(
    source: WorkflowModelContextProjectionSource,
) -> FinalDeliverableModelContext:
    """M9 只收到最终方案话术视图、产品解释键和风险证据摘要。"""

    if source.step.id != "assemble-final-deliverable":
        raise ValueError(
            "final deliverable projector received unexpected step: " f"{source.step.id}"
        )
    confirmed = ConfirmedCustomerContextSnapshot.model_validate(
        source.dependency_outputs["review-completed-customer-context"]
    )
    policy_output = ExistingPolicyLoadOutput.model_validate(
        source.dependency_outputs["load-existing-policy-snapshot"]
    )
    objective = ObjectiveInsurancePlanResult.model_validate(
        source.dependency_outputs["design-objective-insurance-plan"]
    )
    adjusted = AdjustedInsurancePlanResult.model_validate(
        source.dependency_outputs["adjust-insurance-plan"]
    )
    profile = confirmed.working_customer_context.profile
    policies, _, gaps = _build_existing_policy_evidence(
        profile=profile,
        snapshot=policy_output.normalized_snapshot,
        subject_member_ids=tuple(member.id for member in profile.members),
    )
    return FinalDeliverableModelContext(
        customer=_planning_model_context(
            confirmed,
            policy_snapshot=policy_output.normalized_snapshot,
        ),
        final_plan=_final_plan_model_context(adjusted.final_plan_candidate),
        product_explanation_requirements=_product_explanation_requirements(
            adjusted.final_plan_candidate
        ),
        existing_policy_evidence=policies,
        evidence_gaps=gaps,
        claim_scenario_analysis=adjusted.claim_scenario_analysis,
        structure_adjustment_options=adjusted.structure_adjustment_options,
        changes_from_objective=adjusted.changes_from_objective,
        validation_warnings=tuple(
            dict.fromkeys(
                (
                    *objective.validation_warnings,
                    *adjusted.validation.validation_warnings,
                    *adjusted.final_plan_candidate.validation_warnings,
                )
            )
        ),
        feedback=_project_feedback(source.iteration_feedback),
    )


def project_claim_scenario_model_context(
    source: WorkflowModelContextProjectionSource,
) -> ClaimScenarioModelContext:
    """公共 ``WorkflowAgent`` 调用的 S1 纯 projector。"""

    if source.step.id != CLAIM_SCENARIO_STEP_ID:
        raise ValueError(
            "claim scenario projector received unexpected step: "
            f"{source.step.id}"
        )
    workflow_input = SubjectiveAdjustmentWorkflowInput.model_validate(
        source.input_data
    )
    plan = resolve_claim_scenario_plan(
        workflow_input,
        source.iteration_feedback,
    )
    return build_claim_scenario_evidence_bundle(
        workflow_input=workflow_input,
        plan=plan,
        feedback=source.iteration_feedback,
    ).model_context


def resolve_claim_scenario_plan(
    workflow_input: SubjectiveAdjustmentWorkflowInput,
    feedback: IterationFeedback | None,
) -> InsurancePlanSnapshot:
    """选择本轮 S1 真正要核验的当前方案，和 Handler 使用同一规则。"""

    if feedback is None or not feedback.previous_candidate:
        return workflow_input.objective_result.plan
    previous = AdjustedInsurancePlanResult.model_validate(
        feedback.previous_candidate
    )
    return previous.final_plan_candidate


def build_claim_scenario_evidence_bundle(
    *,
    workflow_input: SubjectiveAdjustmentWorkflowInput,
    plan: InsurancePlanSnapshot,
    feedback: IterationFeedback | None,
) -> ClaimScenarioEvidenceBundle:
    """由冻结输入和当前方案一次生成 S1 模型视图及正式引用目录。"""

    profile = workflow_input.confirmed_customer_context.working_customer_context.profile
    members_by_id = {member.id: member for member in profile.members}
    subject_ids = tuple(
        dict.fromkeys(line.insured_member_id for line in plan.products)
    )
    missing_members = tuple(
        member_id for member_id in subject_ids if member_id not in members_by_id
    )
    if missing_members:
        raise ValueError(
            "claim scenario plan references members outside confirmed context: "
            f"{missing_members}"
        )

    subjects = tuple(
        ClaimScenarioSubjectEvidence(
            member_id=member_id,
            member_name=members_by_id[member_id].name,
            relationship=members_by_id[member_id].relationship,
            plan_line_ids=tuple(
                line.plan_line_id
                for line in plan.products
                if line.insured_member_id == member_id
            ),
        )
        for member_id in subject_ids
    )
    facts, fact_references, strong_fact_evidence_ids = _build_customer_fact_evidence(
        subject_ids,
        members_by_id,
        field_states=(
            workflow_input.confirmed_customer_context.working_customer_context.field_states
        ),
    )
    policies, policy_references, policy_gaps = _build_existing_policy_evidence(
        profile=profile,
        snapshot=workflow_input.existing_policy_snapshot,
        subject_member_ids=subject_ids,
    )
    plan_evidence, plan_references = _build_plan_evidence(plan)
    # `scenario_subjects` 表示当前拟投产品真正涉及的成员。`coverage_allocations` 还可以
    # 保留没有产品承接的需求，但这些需求不属于本轮 S1 的拟投产品证据范围。这里仅收窄
    # 发给模型的 projection，不删除 `InsurancePlanSnapshot` 中的原始 allocation；原始
    # 需求仍会通过 `validation_warnings` 展示给销售人员。这样 `ClaimScenarioModelContext`
    # 的成员范围校验与它自己的 `scenario_subjects` 保持一致，也不会把业务告警错误升级为
    # 模型上下文投影异常。
    subject_member_ids = frozenset(subject_ids)
    coverage_positions = tuple(
        ClaimCoveragePositionEvidence(
            coverage_evidence_id=_short_evidence_id(
                "CV",
                allocation.member_id,
                allocation.coverage_dimension.value,
                allocation.allocation_key,
            ),
            member_id=allocation.member_id,
            coverage_dimension=allocation.coverage_dimension,
            target_amount=allocation.target_amount,
            existing_amount=allocation.existing_amount,
            gap_amount=allocation.gap_amount,
            planned_new_amount=allocation.planned_new_amount,
            responsibility=allocation.responsibility,
        )
        for allocation in sorted(
            plan.coverage_allocations,
            key=lambda item: (
                item.member_id,
                item.coverage_dimension.value,
                item.allocation_key,
            ),
        )
        if allocation.member_id in subject_member_ids
    )
    renewal_evidence_ids = tuple(
        [item.policy_evidence_id for item in policies]
        + [item.plan_evidence_id for item in plan_evidence]
    )
    renewal_gap = ClaimEvidenceGap(
        gap_id=_short_evidence_id(
            "EG",
            ClaimEvidenceGapType.RENEWAL_TERMS_NOT_IN_SNAPSHOT.value,
            *renewal_evidence_ids,
        ),
        gap_type=ClaimEvidenceGapType.RENEWAL_TERMS_NOT_IN_SNAPSHOT,
        evidence_ids=renewal_evidence_ids,
        description=(
            "当前 API 保单快照和拟投保方案都没有保证续保、停售后的续保安排或续保审核"
            "条款；只能核验续保失败这一假设发生后的保障影响，不能判断一定可以续保。"
        ),
    )
    model_context = ClaimScenarioModelContext(
        as_of=workflow_input.as_of,
        scenario_subjects=subjects,
        customer_fact_evidence=facts,
        existing_policy_evidence=policies,
        proposed_plan_evidence=plan_evidence,
        coverage_positions=coverage_positions,
        evidence_gaps=(*policy_gaps, renewal_gap),
        revision_guidance=_revision_guidance(feedback),
    )
    gap_references = {
        gap.gap_id: gap.description for gap in model_context.evidence_gaps
    }
    return ClaimScenarioEvidenceBundle(
        model_context=model_context,
        fact_references=MappingProxyType(fact_references),
        policy_references=MappingProxyType(policy_references),
        plan_references=MappingProxyType(plan_references),
        gap_references=MappingProxyType(gap_references),
        strong_fact_evidence_ids=frozenset(strong_fact_evidence_ids),
        subject_member_ids=subject_ids,
    )


def _build_customer_fact_evidence(
    subject_ids: tuple[str, ...],
    members_by_id: Mapping[str, FamilyMember],
    *,
    field_states: tuple[CustomerContextFieldState, ...],
) -> tuple[
    tuple[ClaimCustomerFactEvidence, ...],
    dict[str, str],
    set[str],
]:
    """只选择两情景核验需要的成员事实，并建立短 ID 到正式路径的映射。

    当前两项情景共用这份事实目录：`death` 需要其中的健康事实边界，
    `renewal_failure` 主要使用保单和续保资料缺口。即使某项事实暂时没有值，也要保留
    它的短 ID 和状态，让模型明确知道“资料缺失”而不是把空白误认为已确认事实。
    """

    fact_fields = (
        ClaimCustomerFactKind.AGE,
        ClaimCustomerFactKind.GENDER,
        ClaimCustomerFactKind.RELATIONSHIP,
        ClaimCustomerFactKind.OCCUPATION_RISK_CLASS,
        ClaimCustomerFactKind.HEALTH_SUMMARY,
    )
    states_by_path = {state.field_path: state for state in field_states}
    facts: list[ClaimCustomerFactEvidence] = []
    references: dict[str, str] = {}
    strong_evidence_ids: set[str] = set()
    for member_id in subject_ids:
        member = members_by_id[member_id]
        for fact_kind in fact_fields:
            raw_value = getattr(member, fact_kind.value)
            evidence_id = _short_evidence_id("CF", member_id, fact_kind.value)
            reference_path = f"/profile/members/{member_id}/{fact_kind.value}"
            state = states_by_path.get(reference_path)
            if state is None:
                raise ValueError(
                    "claim scenario fact has no customer context field state: "
                    f"{reference_path}"
                )
            facts.append(
                ClaimCustomerFactEvidence(
                    fact_evidence_id=evidence_id,
                    member_id=member_id,
                    fact_kind=fact_kind,
                    value=_display_fact_value(raw_value),
                    known=raw_value is not None,
                    status=state.status,
                    source=state.source,
                    confirmed=state.confirmed,
                )
            )
            references[evidence_id] = reference_path
            if (
                fact_kind is ClaimCustomerFactKind.HEALTH_SUMMARY
                and state.status is FieldValueStatus.CONFIRMED
                and state.confirmed
                and _has_meaningful_fact_value(raw_value)
            ):
                strong_evidence_ids.add(evidence_id)
    return tuple(facts), references, strong_evidence_ids


def _build_existing_policy_evidence(
    *,
    profile: CustomerProfileFacts,
    snapshot: ExistingPolicySnapshot,
    subject_member_ids: tuple[str, ...],
) -> tuple[
    tuple[ClaimExistingPolicyEvidence, ...],
    dict[str, str],
    tuple[ClaimEvidenceGap, ...],
]:
    """以 API 快照为主建立存量保单证据，并显式记录档案差异。"""

    subject_member_set = set(subject_member_ids)
    profile_policies = [
        policy
        for policy in (
            profile.policies
            or []
        )
        if policy.insured_member_id in subject_member_set
    ]
    profile_by_policy_number = {policy.id: policy for policy in profile_policies}
    evidence: list[ClaimExistingPolicyEvidence] = []
    references: dict[str, str] = {}
    gaps: list[ClaimEvidenceGap] = []
    api_policy_numbers: set[str] = set()
    for policy in sorted(
        (
            item
            for item in snapshot.policies
            if item.insured_member_id in subject_member_set
        ),
        key=lambda item: (item.policy_id, item.policy_number),
    ):
        api_policy_numbers.add(policy.policy_number)
        profile_policy = profile_by_policy_number.get(policy.policy_number)
        evidence_id = _short_evidence_id("EP", policy.policy_id)
        responsibilities = tuple(
            sorted(
                (
                    item.value
                    for item in profile_policy.medical_responsibilities
                ),
            )
        ) if profile_policy is not None else ()
        responsibility_source = (
            ClaimResponsibilityEvidenceSource.PROFILE_SUPPLEMENTAL_UNVERIFIED
            if responsibilities
            else ClaimResponsibilityEvidenceSource.NOT_AVAILABLE
        )
        evidence.append(
            ClaimExistingPolicyEvidence(
                policy_evidence_id=evidence_id,
                policy_id=policy.policy_id,
                policy_number=policy.policy_number,
                product_name=policy.product_name,
                policy_category=policy.policy_category,
                insurer=policy.insurer,
                policyholder_member_id=policy.policyholder_member_id,
                insured_member_id=policy.insured_member_id,
                status=policy.status,
                is_effective=policy.is_effective,
                sum_assured=policy.sum_assured,
                effective_date=policy.effective_date,
                coverage_end_date=policy.coverage_end_date,
                coverage_term=policy.coverage_term,
                beneficiary=policy.beneficiary,
                claim_status=policy.claim_status,
                accumulated_claim_count=policy.accumulated_claim_count,
                accumulated_claim_amount=policy.accumulated_claim_amount,
                profile_match_status=(
                    ClaimPolicyProfileMatchStatus.MATCHED_PROFILE
                    if profile_policy is not None
                    else ClaimPolicyProfileMatchStatus.SOURCE_ONLY
                ),
                supplemental_responsibilities=responsibilities,
                responsibility_evidence_source=responsibility_source,
            )
        )
        references[evidence_id] = policy.policy_id
        if responsibilities:
            gaps.append(
                ClaimEvidenceGap(
                    gap_id=_short_evidence_id(
                        "EG",
                        ClaimEvidenceGapType.PROFILE_RESPONSIBILITY_NOT_API_VERIFIED.value,
                        policy.policy_id,
                    ),
                    gap_type=(
                        ClaimEvidenceGapType.PROFILE_RESPONSIBILITY_NOT_API_VERIFIED
                    ),
                    evidence_ids=(evidence_id,),
                    description=(
                        f"保单 {policy.policy_number} 的责任字段只来自正式档案，未由本次 "
                        "ExistingPolicySnapshot API 复核，只能作为提醒或资料不足依据。"
                    ),
                )
            )
        if profile_policy is not None:
            mismatched_fields = _profile_api_mismatched_fields(
                profile_policy,
                policy,
            )
            if mismatched_fields:
                gaps.append(
                    ClaimEvidenceGap(
                        gap_id=_short_evidence_id(
                            "EG",
                            ClaimEvidenceGapType.PROFILE_AND_API_FIELD_MISMATCH.value,
                            policy.policy_id,
                            *mismatched_fields,
                        ),
                        gap_type=(
                            ClaimEvidenceGapType.PROFILE_AND_API_FIELD_MISMATCH
                        ),
                        evidence_ids=(evidence_id,),
                        description=(
                            f"保单 {policy.policy_number} 的正式档案与 API 在字段 "
                            f"{', '.join(mismatched_fields)} 上不一致；当前核验和计算以 API "
                            "快照为准。"
                        ),
                    )
                )

    for profile_policy in sorted(profile_policies, key=lambda item: item.id):
        if profile_policy.id in api_policy_numbers:
            continue
        gaps.append(
            ClaimEvidenceGap(
                gap_id=_short_evidence_id(
                    "EG",
                    ClaimEvidenceGapType.PROFILE_ONLY_POLICY_EXCLUDED.value,
                    profile_policy.id,
                ),
                gap_type=ClaimEvidenceGapType.PROFILE_ONLY_POLICY_EXCLUDED,
                description=(
                    f"正式档案保单 {profile_policy.id} 没有出现在本次 API 快照中，未计入"
                    "现有保障；需要人工核对，但不能单独支持明确结论。"
                ),
            )
        )
    return tuple(evidence), references, tuple(gaps)


def _build_plan_evidence(
    plan: InsurancePlanSnapshot,
) -> tuple[tuple[ClaimProposedPlanEvidence, ...], dict[str, str]]:
    """把当前方案产品行压成 S1 需要的一层证据目录。"""

    evidence: list[ClaimProposedPlanEvidence] = []
    references: dict[str, str] = {}
    for line in sorted(plan.products, key=lambda item: item.plan_line_id):
        evidence_id = _short_evidence_id("PL", line.plan_line_id)
        evidence.append(
            ClaimProposedPlanEvidence(
                plan_evidence_id=evidence_id,
                plan_line_id=line.plan_line_id,
                product_name=line.product_name,
                product_category=line.product_category,
                insurer=line.insurer,
                insured_member_id=line.insured_member_id,
                policyholder_member_id=line.policyholder_member_id,
                coverage_dimensions=line.coverage_dimensions,
                insured_amount=line.insured_amount,
                coverage_term=line.coverage_term,
                responsibilities=line.responsibilities,
                beneficiary_arrangement=line.beneficiary_arrangement,
                waiver_selected=line.waiver_selected,
                selected_riders=line.selected_riders,
            )
        )
        references[evidence_id] = line.plan_line_id
    return tuple(evidence), references


def _profile_api_mismatched_fields(
    profile: InsurancePolicy,
    policy: ExistingPolicyRecord,
) -> tuple[str, ...]:
    """只比较双方都有明确值的字段，未知值不伪装成冲突。"""

    pairs = (
        ("insured_member_id", profile.insured_member_id, policy.insured_member_id),
        ("policy_category", profile.category, policy.policy_category),
        ("status", profile.status, policy.status),
        ("sum_assured", profile.sum_assured, policy.sum_assured),
        ("effective_date", profile.effective_date, policy.effective_date),
        ("coverage_end_date", profile.expiry_date, policy.coverage_end_date),
        ("beneficiary", profile.beneficiary, policy.beneficiary),
    )
    result: list[str] = []
    for field_name, profile_value, api_value in pairs:
        if not _is_known_profile_value(profile_value) or api_value is None:
            continue
        if profile_value != api_value:
            result.append(field_name)
    return tuple(result)


def _is_known_profile_value(value: object) -> bool:
    """判断正式档案值是否足以参与差异比较。"""

    return value is not None and value is not PolicyStatus.UNKNOWN


def _revision_guidance(
    feedback: IterationFeedback | None,
) -> ClaimRevisionGuidance | None:
    """只保留改进依据，不把完整上一版 Candidate 再次放入 Prompt。"""

    if feedback is None:
        return None
    return ClaimRevisionGuidance(
        reason=feedback.reason,
        instructions=feedback.instructions,
        issues=tuple(
            ClaimRevisionIssue(
                code=issue.code,
                message=issue.message,
                path=issue.path,
                severity=issue.severity,
                suggestion=issue.suggestion,
            )
            for issue in feedback.issues
        ),
    )


def _display_fact_value(value: object) -> str:
    """把已确认事实转成稳定、简短且不会丢失“未知”语义的文本。"""

    if value is None:
        return "未知"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, StrEnum):
        return value.value
    return str(value)


def _has_meaningful_fact_value(value: object) -> bool:
    """判断事实是否真正含有内容，空白健康说明不能支持明确结论。"""

    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return True


def _short_evidence_id(prefix: str, *parts: object) -> str:
    """用业务键生成稳定短 ID；ID 只供本轮模型引用，不替代正式对象身份。"""

    payload = "\x1f".join(str(part) for part in parts)
    digest = sha256(payload.encode("utf-8")).hexdigest()[:10]
    return f"{prefix}-{digest}"


for _model_context_model in (
    NodeModelFeedbackIssue,
    NodeModelFeedback,
    CustomerMemberModelContext,
    CustomerFinancialModelContext,
    CustomerCoverageNeedModelContext,
    CustomerProfileModelContext,
    CustomerPlanningModelContext,
    CustomerContextCurrentStateModelContext,
    CustomerContextModelContext,
    CustomerContextReviewCandidateModelContext,
    CustomerContextReviewModelContext,
    ExistingPolicyPositionModelContext,
    PreliminaryInsurabilityMemberModelContext,
    PreliminaryInsurabilityTargetModelContext,
    PreliminaryInsurabilityModelContext,
    ProductOfferModelContext,
    ProductAllocationOptionModelContext,
    ExistingPolicyPositionResultModelContext,
    ObjectivePlanEditableModelContext,
    AdjustedPlanEditableModelContext,
    ObjectivePlanModelContext,
    CurrentPlanStructureModelContext,
    StructureAdjustmentModelContext,
    ProtectedCustomerContextModelContext,
    SubjectivePlanModelContext,
    FinalPlanProductModelContext,
    FinalPlanModelContext,
    ProductExplanationRequirement,
    FinalDeliverableModelContext,
):
    # 上述视图中有少量类型定义位于本文件后半段（例如 ClaimScenarioAnalysis）。在
    # 所有领域 Model 完成定义后统一 rebuild，避免 projector 在模块导入期看到半成品
    # Schema；这仍然只是 Schema 准备，不会调用模型或执行任何业务操作。
    _model_context_model.model_rebuild()


__all__ = [
    "CLAIM_SCENARIO_STEP_ID",
    "AdjustedPlanEditableModelContext",
    "CurrentPlanStructureModelContext",
    "CustomerContextModelContext",
    "CustomerContextReviewCandidateModelContext",
    "CustomerContextReviewModelContext",
    "CustomerContextCurrentStateModelContext",
    "CustomerCoverageNeedModelContext",
    "CustomerFinancialModelContext",
    "CustomerMemberModelContext",
    "CustomerPlanningModelContext",
    "CustomerProfileModelContext",
    "ClaimScenarioEvidenceBundle",
    "ClaimScenarioModelContext",
    "ExistingPolicyPositionModelContext",
    "ExistingPolicyPositionResultModelContext",
    "FinalDeliverableModelContext",
    "FinalPlanModelContext",
    "FinalPlanProductModelContext",
    "NodeModelFeedback",
    "NodeModelFeedbackIssue",
    "ObjectivePlanEditableModelContext",
    "ObjectivePlanModelContext",
    "PreliminaryInsurabilityMemberModelContext",
    "PreliminaryInsurabilityModelContext",
    "PreliminaryInsurabilityTargetModelContext",
    "ProductExplanationRequirement",
    "ProductAllocationOptionModelContext",
    "ProductOfferModelContext",
    "ProtectedCustomerContextModelContext",
    "StructureAdjustmentModelContext",
    "SubjectivePlanModelContext",
    "build_claim_scenario_evidence_bundle",
    "build_product_allocation_options",
    "product_allocation_option_id",
    "project_customer_context_model_context",
    "project_customer_context_review_model_context",
    "project_existing_policy_position_model_context",
    "project_final_deliverable_model_context",
    "project_objective_plan_model_context",
    "project_preliminary_insurability_model_context",
    "project_claim_scenario_model_context",
    "project_structure_adjustment_model_context",
    "project_subjective_plan_model_context",
    "resolve_claim_scenario_plan",
]
