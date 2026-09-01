"""保险方案推荐 v15 使用的强类型任务合同。

本模块只描述“数据长什么样”，不负责调用模型、推进 DAG 或访问数据库。主 Workflow、
两个 Subworkflow、Service Capability 和确定性规则都复用这里的 Model，避免同一份
客户快照、产品快照或保险方案在不同节点出现几套相似但不一致的字典结构。

模型提交的 Draft 与正式结果刻意分开：Draft 只允许包含需要 AI 判断的业务选择；系统
ID、快照 revision、产品名称回填、金额合计、fingerprint 和规则结论由 Python Handler
生成。若把这些系统字段也放进模型可调用 Tool Schema，模型即使填写出合法类型，也能
悄悄改写可信引用或为了满足预算而篡改合计。
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Annotated, Literal, TypeAlias

from pydantic import (
    BeforeValidator,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from business_platform.verticals.insurance.models import (
    CoverageDimension,
    CoverageNeeds,
    CustomerProfile,
    CustomerProfileFacts,
    CustomerType,
    FocusTopic,
    Gender,
    HealthcarePreference,
    IncomeStability,
    Liability,
    PolicyCategory,
    PolicyStatus,
    Relationship,
)


class ClosedPlanModel(BaseModel):
    """v12 所有 Tool、Workflow 和 Service 合同共用的封闭模型基类。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


BUDGET_TOLERANCE_FACTOR = Decimal("1.50")


def _normalize_budget_tolerance_factor(value: object) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


BudgetToleranceFactor: TypeAlias = Annotated[
    Literal[BUDGET_TOLERANCE_FACTOR], BeforeValidator(_normalize_budget_tolerance_factor)
]


class AnnualPremiumBudget(ClosedPlanModel):
    """本次任务确认的年度保费承受区间，金额单位统一为人民币元。"""

    currency: Literal["CNY"] = "CNY"
    minimum_amount: Decimal = Field(default=Decimal(0), ge=0)
    maximum_amount: Decimal = Field(gt=0)
    basis: Literal["existing_plus_new"] = "existing_plus_new"
    salesperson_statement: str | None = Field(default=None, max_length=2_000)

    @model_validator(mode="after")
    def validate_range(self) -> AnnualPremiumBudget:
        if self.minimum_amount > self.maximum_amount:
            raise ValueError("minimum_amount must not exceed maximum_amount")
        return self


class RiskLevel(StrEnum):
    """客户字段缺失对当前方案的风险等级。"""

    HIGH = "high"
    LOW = "low"


class FieldValueStatus(StrEnum):
    """任务内客户字段当前属于事实、假设还是缺失。"""

    CONFIRMED = "confirmed"
    ASSUMED = "assumed"
    MISSING = "missing"


class CriticalFieldRule(ClosedPlanModel):
    """一项只在保险方案 Workflow 中生效的关键字段规则。"""

    field_path: str = Field(min_length=1)
    risk_level: RiskLevel
    required_when: str = Field(min_length=1)
    can_infer: bool
    requires_confirmation: bool
    reason: str = Field(min_length=1)


class CriticalFieldFinding(ClosedPlanModel):
    """把关键字段目录应用到当前快照后得到的一项结论。"""

    field_path: str = Field(min_length=1)
    risk_level: RiskLevel
    status: FieldValueStatus
    reason: str = Field(min_length=1)


class CriticalFieldAssessment(ClosedPlanModel):
    """阶段二是否可以进入人工 Review 的确定性判断。"""

    findings: tuple[CriticalFieldFinding, ...]
    unresolved_high_risk_paths: tuple[str, ...] = ()
    assumed_low_risk_paths: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_paths(self) -> CriticalFieldAssessment:
        if len(self.unresolved_high_risk_paths) != len(
            set(self.unresolved_high_risk_paths)
        ):
            raise ValueError("unresolved high-risk paths must be unique")
        if len(self.assumed_low_risk_paths) != len(set(self.assumed_low_risk_paths)):
            raise ValueError("assumed low-risk paths must be unique")
        return self


class PlanAssumptionDraft(ClosedPlanModel):
    """AI 可以提出、但还没有系统 ID 的低风险临时假设。"""

    field_path: str = Field(min_length=1)
    assumption: str = Field(min_length=1, max_length=2_000)
    consequence_if_wrong: str = Field(min_length=1, max_length=2_000)
    verification_value: str = Field(min_length=1, max_length=2_000)


class PlanAssumption(PlanAssumptionDraft):
    """进入 TaskRepository 和最终 M03 假设账本的正式记录。"""

    assumption_id: str = Field(min_length=1)
    source_step_id: str = Field(min_length=1)


class CustomerTypeCandidate(ClosedPlanModel):
    """客户主类型不确定时，供销售人员比较和确认的候选。"""

    customer_type: CustomerType
    confidence: Decimal = Field(ge=0, le=1)
    reasoning: str = Field(min_length=1, max_length=2_000)


class CustomerTypeAssessment(ClosedPlanModel):
    """M01 客户判型的任务内结果。"""

    selected_type: CustomerType
    candidates: tuple[CustomerTypeCandidate, ...]
    confidence: Decimal = Field(ge=0, le=1)
    confirmed: bool
    reasoning: str = Field(min_length=1, max_length=2_000)

    @model_validator(mode="after")
    def validate_candidates(self) -> CustomerTypeAssessment:
        primary_types = [item.customer_type.primary_type for item in self.candidates]
        if len(primary_types) != len(set(primary_types)):
            raise ValueError("customer type candidates must use unique primary types")
        if self.selected_type.primary_type not in set(primary_types):
            raise ValueError("selected customer type must be one of the candidates")
        return self


class CustomerContextFieldState(ClosedPlanModel):
    """任务快照中一个重要字段的来源和确认状态。"""

    field_path: str = Field(min_length=1)
    status: FieldValueStatus
    source: Literal[
        "formal_profile",
        "salesperson_answer",
        "initial_request",
        "model_assumption",
    ]
    confirmed: bool


class StoredCustomerProfileSnapshot(ClosedPlanModel):
    """根任务创建时冻结的正式客户档案副本。"""

    snapshot_id: str = Field(min_length=1)
    revision: int = Field(ge=1)
    customer_id: str = Field(min_length=1)
    profile_version: int = Field(ge=1)
    loaded_at: datetime
    profile: CustomerProfile
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class PaymentFrequency(StrEnum):
    """存量保单和新方案统一使用的缴费频率。"""

    MONTHLY = "monthly"
    QUARTERLY = "quarterly"
    SEMIANNUAL = "semiannual"
    ANNUAL = "annual"
    SINGLE = "single"
    UNKNOWN = "unknown"


class SourceExistingPolicyRecord(ClosedPlanModel):
    """从存量保单 API 选取并完成基础类型转换的一条来源记录。

    这里保存 API 提供的业务事实，``is_effective`` 和金额字段仍只是来源值。后续
    ``ExistingPolicyRecord`` 会由 Python 根据任务 ``as_of`` 重新计算有效性，并作为方案计算的
    唯一输入。如果只保存规范化结果，销售人员认为接口数据有误时就无法看到系统最初收到了什么。
    """

    policy_id: str = Field(min_length=1)
    policy_number: str = Field(min_length=1)
    product_name: str = Field(min_length=1)
    policy_category: PolicyCategory
    insurer: str = Field(min_length=1)
    policyholder_member_id: str = Field(min_length=1)
    insured_member_id: str = Field(min_length=1)
    policyholder_insured_relationship: str | None = Field(default=None, max_length=200)
    status: PolicyStatus
    is_effective: bool
    sum_assured: Decimal | None = Field(default=None, ge=0)
    first_premium: Decimal | None = Field(default=None, ge=0)
    installment_premium: Decimal | None = Field(default=None, ge=0)
    annual_premium: Decimal | None = Field(default=None, ge=0)
    payment_frequency: PaymentFrequency
    payment_completed: bool
    policy_year: int | None = Field(default=None, ge=1)
    application_date: date | None = None
    effective_date: date | None = None
    coverage_end_date: date | None = None
    payment_end_date: date | None = None
    next_due_date: date | None = None
    coverage_term: str | None = Field(default=None, max_length=200)
    beneficiary: str | None = Field(default=None, max_length=500)
    allows_top_up: bool | None = None
    claim_status: str | None = Field(default=None, max_length=200)
    accumulated_claim_count: int | None = Field(default=None, ge=0)
    accumulated_claim_amount: Decimal | None = Field(default=None, ge=0)


class SourceExistingPolicySnapshot(ClosedPlanModel):
    """API 数据经过最小结构转换后的来源快照。

    ``SourceExistingPolicySnapshot`` 不是原始 HTTP 字节：通信 Header、无关根字段和当前流程不用
    的额外字段不会进入 Workflow 输出。它仍完整保留本流程采用的 API 事实、外部 snapshot ID
    和 revision，并用内部 fingerprint 防止任务恢复时把不同响应误认为同一份数据。
    """

    snapshot_id: str = Field(min_length=1)
    revision: int = Field(ge=1)
    customer_id: str = Field(min_length=1)
    as_of: date
    received_at: datetime
    policies: tuple[SourceExistingPolicyRecord, ...]
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def validate_source_policy_ids(self) -> SourceExistingPolicySnapshot:
        """来源快照中的 API policy_id 和保单号都必须唯一。"""

        ids = [item.policy_id for item in self.policies]
        numbers = [item.policy_number for item in self.policies]
        if len(ids) != len(set(ids)):
            raise ValueError("source existing policy ids must be unique")
        if len(numbers) != len(set(numbers)):
            raise ValueError("source existing policy numbers must be unique")
        return self


class ExistingPolicyRecord(ClosedPlanModel):
    """供差异、存量处置、G06 和 G10 使用的规范化保单。"""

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
    first_premium: Decimal | None = Field(default=None, ge=0)
    installment_premium: Decimal | None = Field(default=None, ge=0)
    annual_premium: Decimal | None = Field(default=None, ge=0)
    payment_frequency: PaymentFrequency
    payment_completed: bool
    effective_date: date | None = None
    coverage_end_date: date | None = None
    payment_end_date: date | None = None
    next_due_date: date | None = None
    coverage_term: str | None = None
    beneficiary: str | None = None
    allows_top_up: bool | None = None
    claim_status: str | None = None
    accumulated_claim_count: int | None = Field(default=None, ge=0)
    accumulated_claim_amount: Decimal | None = Field(default=None, ge=0)


class ExistingPolicySnapshot(ClosedPlanModel):
    """同一根任务全程冻结的规范化存量保单快照。"""

    snapshot_id: str = Field(min_length=1)
    revision: Literal[1] = 1
    source_snapshot_id: str = Field(min_length=1)
    customer_id: str = Field(min_length=1)
    as_of: date
    policies: tuple[ExistingPolicyRecord, ...]
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def validate_policy_ids(self) -> ExistingPolicySnapshot:
        ids = [item.policy_id for item in self.policies]
        numbers = [item.policy_number for item in self.policies]
        if len(ids) != len(set(ids)):
            raise ValueError("existing policy ids must be unique")
        if len(numbers) != len(set(numbers)):
            raise ValueError("existing policy numbers must be unique")
        return self


class ExistingPolicyLoadOutput(ClosedPlanModel):
    """NODE-M-02 同时保留来源快照和可计算快照。"""

    source_snapshot: SourceExistingPolicySnapshot
    normalized_snapshot: ExistingPolicySnapshot


class DifferenceKind(StrEnum):
    """正式档案 policies 与存量保单快照之间的差异类型。"""

    ONLY_IN_PROFILE = "only_in_profile"
    ONLY_IN_POLICY_SOURCE = "only_in_policy_source"
    FIELD_MISMATCH = "field_mismatch"


class PolicyProfileDifference(ClosedPlanModel):
    """一项需要向销售人员展示的保单差异。"""

    difference_id: str = Field(min_length=1)
    kind: DifferenceKind
    policy_key: str = Field(min_length=1)
    field_path: str = Field(min_length=1)
    profile_value: str | None = None
    policy_source_value: str | None = None
    calculation_uses: Literal["policy_source"] = "policy_source"
    explanation: str = Field(min_length=1)


class LoadedCustomerContextCandidate(ClosedPlanModel):
    """M3 形成、M4 完整展示的加载结果。"""

    stored_profile_snapshot: StoredCustomerProfileSnapshot
    existing_policy_snapshot: ExistingPolicySnapshot
    differences: tuple[PolicyProfileDifference, ...]
    display_text: str = Field(min_length=1)
    calculation_rule: Literal["existing_policy_snapshot_wins"] = (
        "existing_policy_snapshot_wins"
    )


class ConfirmedLoadedCustomerContext(LoadedCustomerContextCandidate):
    """销售人员通过 M4 Confirmation 后供阶段二使用的冻结基线。"""

    confirmation_snapshot_at: datetime


class FamilyMemberContextUpdate(ClosedPlanModel):
    """阶段二补充已有成员字段，或在任务快照中新增一名成员。"""

    member_id: str = Field(min_length=1)
    # ``name`` 和 ``relationship`` 只在新增任务内成员时必填；更新已有成员时省略表示
    # 保留正式档案原值。Handler 会拒绝借补全流程改写已有的非空身份事实。
    name: str | None = Field(default=None, min_length=1, max_length=200)
    relationship: Relationship | None = None
    age: int | None = Field(default=None, ge=0, le=120)
    gender: Gender | None = None
    occupation: str | None = Field(default=None, max_length=500)
    occupation_risk_class: int | None = Field(default=None, ge=1, le=6)
    city: str | None = Field(default=None, max_length=200)
    economic_pillar: bool | None = None
    income_share: Decimal | None = Field(default=None, ge=0, le=1)
    social_insurance_type: str | None = Field(default=None, max_length=500)
    health_summary: str | None = Field(default=None, max_length=2_000)
    family_medical_history: str | None = Field(default=None, max_length=2_000)
    healthcare_preference: HealthcarePreference | None = None
    desired_retirement_age: int | None = Field(default=None, ge=40, le=80)
    desired_retirement_monthly_spending: Decimal | None = Field(default=None, ge=0)


class FinancialContextUpdate(ClosedPlanModel):
    """阶段二可补充的家庭财务事实；没有提交的字段保持原值。"""

    annual_income: Decimal | None = Field(default=None, ge=0)
    monthly_expenses: Decimal | None = Field(default=None, ge=0)
    liabilities: tuple[Liability, ...] | None = None
    liquid_assets: Decimal | None = Field(default=None, ge=0)
    non_liquid_assets: Decimal | None = Field(default=None, ge=0)
    income_stability: IncomeStability | None = None
    income_structure: str | None = Field(default=None, max_length=2_000)


class CustomerContextAnswerBatch(ClosedPlanModel):
    """销售人员对阶段二一批问题提交的一次完整回答。"""

    round_number: int = Field(ge=1, le=3)
    member_updates: tuple[FamilyMemberContextUpdate, ...] = ()
    financial_update: FinancialContextUpdate | None = None
    coverage_needs: CoverageNeeds | None = None
    customer_type: CustomerType | None = None
    confirm_customer_type: bool = False
    focus_topic: FocusTopic | None = None
    confirm_focus_topic: bool = False
    annual_budget: AnnualPremiumBudget | None = None
    confirm_annual_budget: bool = False
    cannot_provide_paths: tuple[str, ...] = ()
    notes: str | None = Field(default=None, max_length=4_000)

    @model_validator(mode="after")
    def validate_confirmed_values(self) -> CustomerContextAnswerBatch:
        if self.confirm_customer_type and self.customer_type is None:
            raise ValueError("confirm_customer_type requires customer_type")
        if self.confirm_focus_topic and self.focus_topic is None:
            raise ValueError("confirm_focus_topic requires focus_topic")
        if self.confirm_annual_budget and self.annual_budget is None:
            raise ValueError("confirm_annual_budget requires annual_budget")
        member_ids = [item.member_id for item in self.member_updates]
        if len(member_ids) != len(set(member_ids)):
            raise ValueError("member updates must use unique member_id values")
        if len(self.cannot_provide_paths) != len(set(self.cannot_provide_paths)):
            raise ValueError("cannot_provide_paths must be unique")
        return self


class PlanRecommendationTaskInputV15(ClosedPlanModel):
    """根任务启动与阶段二 Input 合并共同使用的 v15 输入合同。

    ``customer_context_answer`` 不向 `start` Tool 暴露，只是现有 Workflow Runtime 合并
    Input 回答所需的承接字段。每轮回答会覆盖该字段，前几轮已确认内容由 M5 的
    `continuation_state` 保存。
    """

    customer_id: str = Field(min_length=1)
    initial_request_text: str = Field(min_length=1, max_length=20_000)
    as_of: date
    customer_context_answer: CustomerContextAnswerBatch | None = None


class CustomerContextQuestionDraft(ClosedPlanModel):
    """AI 建议在下一轮询问的一项问题；Handler 会按关键字段目录复核。"""

    field_path: str = Field(min_length=1)
    question: str = Field(min_length=1, max_length=1_000)
    reason: str = Field(min_length=1, max_length=1_000)
    risk_level: RiskLevel


class CustomerContextCompletionDraft(ClosedPlanModel):
    """M5 唯一 AI Tool 只提交判断、建议问题和低风险假设。"""

    customer_type_candidates: tuple[CustomerTypeCandidate, ...] = Field(
        min_length=1, max_length=3
    )
    recommended_customer_type: CustomerType
    proposed_focus_topic: FocusTopic
    questions: tuple[CustomerContextQuestionDraft, ...] = ()
    assumptions: tuple[PlanAssumptionDraft, ...] = ()
    reasoning: str = Field(min_length=1, max_length=4_000)

    @model_validator(mode="after")
    def validate_candidate_primary_types(self) -> CustomerContextCompletionDraft:
        primary_types = [
            item.customer_type.primary_type for item in self.customer_type_candidates
        ]
        if len(primary_types) != len(set(primary_types)):
            raise ValueError("customer type candidates must use unique primary types")
        return self


class WorkingCustomerContextSnapshot(ClosedPlanModel):
    """只存在于当前任务中的补全客户档案快照。"""

    snapshot_id: str = Field(min_length=1)
    revision: int = Field(ge=1)
    customer_id: str = Field(min_length=1)
    profile: CustomerProfileFacts
    field_states: tuple[CustomerContextFieldState, ...]
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class CustomerContextCompletionOutput(ClosedPlanModel):
    """M5 在全部高风险事实满足后形成的完整 Candidate。"""

    working_customer_context: WorkingCustomerContextSnapshot
    customer_type_assessment: CustomerTypeAssessment
    focus_topic: FocusTopic
    annual_budget: AnnualPremiumBudget
    assumptions: tuple[PlanAssumption, ...]
    critical_field_assessment: CriticalFieldAssessment
    completed_rounds: int = Field(ge=0, le=3)


class CustomerContextCompletionState(ClosedPlanModel):
    """M5 等待下一轮 Input 时暂存在 StepExecution.output 的恢复数据。"""

    profile: CustomerProfileFacts
    field_states: tuple[CustomerContextFieldState, ...]
    customer_type_assessment: CustomerTypeAssessment
    focus_topic: FocusTopic
    focus_topic_confirmed: bool
    annual_budget: AnnualPremiumBudget | None = None
    annual_budget_confirmed: bool = False
    assumptions: tuple[PlanAssumption, ...] = ()
    completed_rounds: int = Field(ge=0, le=3)
    last_applied_answer_round: int = Field(default=0, ge=0, le=3)


class ReviewMemberChange(ClosedPlanModel):
    kind: Literal["member"]
    update: FamilyMemberContextUpdate


class ReviewFinancialChange(ClosedPlanModel):
    kind: Literal["financial"]
    update: FinancialContextUpdate


class ReviewCoverageNeedsChange(ClosedPlanModel):
    kind: Literal["coverage_needs"]
    value: CoverageNeeds


class ReviewCustomerTypeChange(ClosedPlanModel):
    kind: Literal["customer_type"]
    value: CustomerType


class ReviewFocusTopicChange(ClosedPlanModel):
    kind: Literal["focus_topic"]
    value: FocusTopic


class ReviewAnnualBudgetChange(ClosedPlanModel):
    kind: Literal["annual_budget"]
    value: AnnualPremiumBudget


CustomerContextReviewChange: TypeAlias = Annotated[
    ReviewMemberChange
    | ReviewFinancialChange
    | ReviewCoverageNeedsChange
    | ReviewCustomerTypeChange
    | ReviewFocusTopicChange
    | ReviewAnnualBudgetChange,
    Field(discriminator="kind"),
]


class CustomerContextReviewDraft(ClosedPlanModel):
    """M6 按销售人员明确 Review instructions 提交的有限修改。"""

    changes: tuple[CustomerContextReviewChange, ...] = ()
    reasoning: str = Field(min_length=1, max_length=4_000)


class ConfirmedCustomerContextSnapshot(CustomerContextCompletionOutput):
    """M6 Review 接受后供两个 child 使用的最终客户上下文。"""

    confirmed_context_id: str = Field(min_length=1)
    confirmed_revision: int = Field(ge=1)
    protected_context_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    review_candidate_revision: int = Field(ge=1)


class SnapshotReference(ClosedPlanModel):
    """最终结果和 child result 使用的稳定快照引用。"""

    kind: str = Field(min_length=1)
    snapshot_id: str = Field(min_length=1)
    revision: int = Field(ge=1)
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class ExistingPolicyAction(StrEnum):
    """v12 对存量保单只允许保留，不提供退保或替换动作。"""

    KEEP = "keep"


class ExistingPolicyJudgmentDraft(ClosedPlanModel):
    policy_id: str = Field(min_length=1)
    observations: tuple[str, ...] = ()
    unknown_items: tuple[str, ...] = ()


class ExistingPolicyPositionDraft(ClosedPlanModel):
    """O1 的 AI 判断部分，金额与 KEEP 动作由 Handler 生成。"""

    policy_judgments: tuple[ExistingPolicyJudgmentDraft, ...]
    coverage_gap_observations: tuple[str, ...] = ()
    overlap_or_excess_risks: tuple[str, ...] = ()
    unknown_items: tuple[str, ...] = ()


class ExistingPolicyDisposition(ClosedPlanModel):
    policy_id: str = Field(min_length=1)
    action: Literal[ExistingPolicyAction.KEEP] = ExistingPolicyAction.KEEP
    observations: tuple[str, ...] = ()
    unknown_items: tuple[str, ...] = ()


class ExistingPolicyPosition(ClosedPlanModel):
    """G02 只做加保的正式存量处置结果。"""

    track: Literal["add_only"] = "add_only"
    dispositions: tuple[ExistingPolicyDisposition, ...]
    active_sum_assured: Decimal = Field(ge=0)
    future_annualized_premium: Decimal = Field(ge=0)
    coverage_gap_observations: tuple[str, ...]
    overlap_or_excess_risks: tuple[str, ...]
    unknown_items: tuple[str, ...]


class InsurabilityRiskLevel(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    UNKNOWN = "unknown"


class PreliminaryInsurabilityFindingDraft(ClosedPlanModel):
    member_id: str = Field(min_length=1)
    coverage_dimension: CoverageDimension
    risk_level: InsurabilityRiskLevel
    known_facts: tuple[str, ...] = ()
    unknown_items: tuple[str, ...] = ()
    possible_impacts: tuple[str, ...] = ()
    alternative_directions: tuple[str, ...] = ()
    pre_underwriting_items: tuple[str, ...] = ()


class PreliminaryInsurabilityAssessmentDraft(ClosedPlanModel):
    findings: tuple[PreliminaryInsurabilityFindingDraft, ...]
    overall_summary: str = Field(min_length=1, max_length=4_000)


class PreliminaryInsurabilityFinding(PreliminaryInsurabilityFindingDraft):
    finding_id: str = Field(min_length=1)


class PreliminaryInsurabilityAssessment(ClosedPlanModel):
    """G03 的正式称呼只能是“初步可投性判断”。"""

    findings: tuple[PreliminaryInsurabilityFinding, ...]
    overall_summary: str = Field(min_length=1)
    conclusion_label: Literal["初步可投性判断"] = "初步可投性判断"
    formal_underwriting_conclusion: Literal[False] = False


class ProductOfferDraft(ClosedPlanModel):
    """O3 临时产品目录中的一个中国平安可选产品及价格基础。"""

    product_name: str = Field(min_length=1)
    product_category: PolicyCategory
    insurer: Literal["中国平安"] = "中国平安"
    coverage_dimensions: tuple[CoverageDimension, ...] = Field(min_length=1)
    configurable_responsibilities: tuple[str, ...] = Field(min_length=1)
    minimum_insured_age: int = Field(ge=0, le=120)
    maximum_insured_age: int = Field(ge=0, le=120)
    accepted_occupation_risk_classes: tuple[int, ...] = ()
    minimum_sum_assured: Decimal = Field(ge=0)
    maximum_sum_assured: Decimal = Field(gt=0)
    annual_premium_per_10000: Decimal = Field(gt=0)
    coverage_terms: tuple[str, ...] = Field(min_length=1)
    payment_term_years: tuple[int, ...] = Field(min_length=1)
    payment_frequencies: tuple[PaymentFrequency, ...] = Field(min_length=1)
    available_riders: tuple[str, ...] = ()
    preliminary_eligibility_notes: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_offer_ranges(self) -> ProductOfferDraft:
        if self.minimum_insured_age > self.maximum_insured_age:
            raise ValueError("minimum insured age must not exceed maximum insured age")
        if self.minimum_sum_assured > self.maximum_sum_assured:
            raise ValueError("minimum sum assured must not exceed maximum sum assured")
        if PaymentFrequency.UNKNOWN in self.payment_frequencies:
            raise ValueError("product offers must not use unknown payment frequency")
        if any(item < 1 for item in self.payment_term_years):
            raise ValueError("product payment terms must be positive years")
        if any(item < 1 or item > 6 for item in self.accepted_occupation_risk_classes):
            raise ValueError("accepted occupation risk classes must be between 1 and 6")
        unique_collections = {
            "coverage_dimensions": self.coverage_dimensions,
            "configurable_responsibilities": self.configurable_responsibilities,
            "coverage_terms": self.coverage_terms,
            "payment_term_years": self.payment_term_years,
            "payment_frequencies": self.payment_frequencies,
            "available_riders": self.available_riders,
            "accepted_occupation_risk_classes": (self.accepted_occupation_risk_classes),
        }
        for field_name, values in unique_collections.items():
            if len(values) != len(set(values)):
                raise ValueError(f"product offer {field_name} values must be unique")
        return self


class GenerateProductOffersDraft(ClosedPlanModel):
    action: Literal["generate"]
    offers: tuple[ProductOfferDraft, ...] = Field(min_length=1)
    generation_basis: str = Field(min_length=1, max_length=2_000)


class ReuseProductOffersDraft(ClosedPlanModel):
    action: Literal["reuse"]
    source_snapshot_id: str = Field(min_length=1)
    source_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


ProductOfferSnapshotDraft: TypeAlias = Annotated[
    GenerateProductOffersDraft | ReuseProductOffersDraft,
    Field(discriminator="action"),
]


class ProductOffer(ProductOfferDraft):
    offer_id: str = Field(min_length=1)


class ProductOfferSnapshot(ClosedPlanModel):
    """同一根任务的 objective/subjective 所有 Run 共用的产品白名单。"""

    snapshot_id: str = Field(min_length=1)
    revision: Literal[1] = 1
    as_of: date
    insurer_scope: Literal["中国平安"] = "中国平安"
    offers: tuple[ProductOffer, ...] = Field(min_length=1)
    generation_basis: str = Field(min_length=1)
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def validate_offer_ids(self) -> ProductOfferSnapshot:
        offer_ids = [item.offer_id for item in self.offers]
        if len(offer_ids) != len(set(offer_ids)):
            raise ValueError("product offer ids must be unique")
        return self


class CoverageAllocationDraft(ClosedPlanModel):
    """O4 提交的一条成员-保障维度级保额分配。

    `CoverageAllocationDraft` 表示某个被保险人在某个保障维度上的统一目标和计划新增金额，
    不是某个产品专属的一行金额账本。因此，同一份 `ObjectivePlanDraft` 中同一
    `member_id + coverage_dimension` 只应保留一条 allocation；多个
    `product_selection` 需要该维度时共同引用它。`_resolve_objective_product_selections`
    会用这条唯一关系把产品 option 转成正式的 `allocation_id`。如果没有这个统一边界，
    不同产品对同一保障维度的需求会被错误拆成多条，最终导致产品无法确定引用目标。
    """

    allocation_key: str = Field(
        min_length=1,
        max_length=200,
        description=(
            "该条 coverage_allocation 在当前 Draft 中的稳定业务键；同一份 Draft 中只能"
            "出现一次。如果要修正已有分配，必须替换原记录，不能追加相同 allocation_key。"
        ),
    )
    member_id: str = Field(
        min_length=1,
        description=(
            "保额分配所属的被保险人；如果这条 allocation 被 product_selection 承担，"
            "必须与对应 product_selection 的 insured_member_id 完全一致。没有产品承接"
            "的 allocation 可以保留，用来表示尚未覆盖的需求或参考位置；同一成员和同一"
            "保障维度在同一份 Draft 中只保留一条，多个产品需要时共同引用它。"
        ),
    )
    coverage_dimension: CoverageDimension = Field(
        description=(
            "该被保险人的保障维度；选择产品时必须与所选 product_option 的"
            " coverage_dimensions 逐项完全一致。同一 insured_member_id 和该维度只能"
            "有一条 coverage_allocation，不能按产品重复建立。"
        )
    )
    target_amount: Decimal = Field(ge=0)
    planned_new_amount: Decimal = Field(
        ge=0,
        description=(
            "本次计划新增的保障金额；即使大于 0 但暂时没有产品承接，也可以保留，"
            "系统会在 validation_warnings 中提示未覆盖，不会自动伪造产品。"
        ),
    )
    responsibility: str = Field(min_length=1, max_length=500)
    rationale: str = Field(min_length=1, max_length=2_000)


class ObjectivePlanProductSelectionDraft(ClosedPlanModel):
    """O4 只提交服务端生成的产品分配选项，不自行拼接产品与保障维度。

    `ObjectivePlanProductSelectionDraft` 只表达“选择哪个产品 option”和该产品的投保参数；
    它不直接填写 `allocation_keys`。Handler 会根据 option 的
    `coverage_dimensions` 查找同一被保险人的唯一 allocation，所以多个产品可以自然地
    得到同一个 `allocation_id`。这样产品选择和成员保障目标各自只有一个来源，后续
    `PlanProductLine`、保费计算和 Review 都使用 Handler 生成的正式关系。
    """

    product_option_id: str = Field(
        min_length=1,
        description=(
            "只能选择 node_context.product_allocation_options 中的 option_id；"
            "该 ID 已绑定产品及其可承担的 coverage_dimensions。选择后，必须在"
            " coverage_allocations 中为同一 insured_member_id 建立每个维度的匹配项；"
            "同一成员和同一维度只能有一条 allocation，多个产品需要该维度时必须共同"
            "引用它；如果没有匹配 allocation，才补充 allocation 或改选其他 option。"
        ),
    )
    insured_member_id: str = Field(min_length=1)
    policyholder_member_id: str = Field(min_length=1)
    insured_amount: Decimal = Field(gt=0)
    coverage_term: str = Field(min_length=1)
    payment_term_years: int = Field(ge=1)
    payment_frequency: PaymentFrequency
    responsibilities: tuple[str, ...] = Field(min_length=1)
    beneficiary_arrangement: str | None = Field(default=None, max_length=1_000)
    waiver_selected: bool = False
    selected_riders: tuple[str, ...] = ()
    rationale: str = Field(min_length=1, max_length=2_000)

    @model_validator(mode="after")
    def validate_unique_options(self) -> ObjectivePlanProductSelectionDraft:
        if self.payment_frequency is PaymentFrequency.UNKNOWN:
            raise ValueError(
                "plan product selection must use a known payment frequency"
            )
        for field_name, values in (
            ("responsibilities", self.responsibilities),
            ("selected_riders", self.selected_riders),
        ):
            if len(values) != len(set(values)):
                raise ValueError(f"plan product {field_name} values must be unique")
        return self


class PlanProductSelectionDraft(ClosedPlanModel):
    offer_id: str = Field(min_length=1)
    insured_member_id: str = Field(min_length=1)
    policyholder_member_id: str = Field(min_length=1)
    allocation_keys: tuple[str, ...] = Field(min_length=1)
    insured_amount: Decimal = Field(gt=0)
    coverage_term: str = Field(min_length=1)
    payment_term_years: int = Field(ge=1)
    payment_frequency: PaymentFrequency
    responsibilities: tuple[str, ...] = Field(min_length=1)
    beneficiary_arrangement: str | None = Field(default=None, max_length=1_000)
    waiver_selected: bool = False
    selected_riders: tuple[str, ...] = ()
    rationale: str = Field(min_length=1, max_length=2_000)

    @model_validator(mode="after")
    def validate_unique_options(self) -> PlanProductSelectionDraft:
        if self.payment_frequency is PaymentFrequency.UNKNOWN:
            raise ValueError(
                "plan product selection must use a known payment frequency"
            )
        for field_name, values in (
            ("allocation_keys", self.allocation_keys),
            ("responsibilities", self.responsibilities),
            ("selected_riders", self.selected_riders),
        ):
            if len(values) != len(set(values)):
                raise ValueError(f"plan product {field_name} values must be unique")
        return self


class ObjectivePlanDraft(ClosedPlanModel):
    """O4 只提交保额分配和服务端生成的产品分配选项。

    ``coverage_allocations`` 与 ``product_selections`` 是一组相互约束的 Draft：每条产品
    选择的 ``insured_member_id`` 和产品 option 的每个 ``coverage_dimensions``，都必须在
    同一 Draft 的保额分配中找到完全匹配的成员和维度。反方向不要求每条 allocation 都有
    产品；没有产品承接的 allocation 可以作为未覆盖需求保留，并由 Handler 写入
    ``validation_warnings``。同一成员和同一维度只保留一条 allocation，多个产品可以共享
    该条引用。这样既能阻止产品跨成员或跨维度引用，又不会把业务上的“暂时没有合适产品”
    误判成输入结构错误。
    """

    coverage_allocations: tuple[CoverageAllocationDraft, ...] = Field(min_length=1)
    product_selections: tuple[ObjectivePlanProductSelectionDraft, ...] = Field(
        min_length=1
    )
    design_summary: str = Field(min_length=1, max_length=4_000)
    assumptions: tuple[PlanAssumptionDraft, ...] = ()


class CoverageAllocation(ClosedPlanModel):
    allocation_id: str = Field(min_length=1)
    allocation_key: str = Field(min_length=1)
    member_id: str = Field(min_length=1)
    member_name: str = Field(min_length=1)
    coverage_dimension: CoverageDimension
    target_amount: Decimal = Field(ge=0)
    existing_amount: Decimal = Field(ge=0)
    gap_amount: Decimal = Field(ge=0)
    planned_new_amount: Decimal = Field(ge=0)
    responsibility: str = Field(min_length=1)
    rationale: str = Field(min_length=1)


class PlanProductLine(ClosedPlanModel):
    """服务端生成的一条正式产品行。

    `PlanProductLine` 把冻结产品快照、被保险人、产品金额和 allocation 引用组合成最终方案
    中可展示的一行。模型不直接填写这个类；`assemble_plan` 根据已经校验的
    `PlanProductSelectionDraft` 生成它，并把 `allocation_ids` 作为产品到保额分配的唯一
    关系来源。如果没有这个正式产品行，后续保费计算、方案 Review 和理赔证据就无法知道
    某个产品对应哪个成员和保障维度。
    """

    plan_line_id: str = Field(min_length=1)
    offer_id: str = Field(min_length=1)
    insurer: str = Field(min_length=1)
    product_name: str = Field(min_length=1)
    product_category: PolicyCategory
    insured_member_id: str = Field(min_length=1)
    insured_member_name: str = Field(min_length=1)
    policyholder_member_id: str = Field(min_length=1)
    policyholder_member_name: str = Field(min_length=1)
    allocation_ids: tuple[str, ...] = Field(min_length=1)
    coverage_dimensions: tuple[CoverageDimension, ...] = Field(min_length=1)
    insured_amount: Decimal = Field(gt=0)
    annualized_premium: Decimal = Field(gt=0)
    coverage_term: str = Field(min_length=1)
    payment_term_years: int = Field(ge=1)
    payment_frequency: PaymentFrequency
    responsibilities: tuple[str, ...] = Field(min_length=1)
    beneficiary_arrangement: str | None = None
    waiver_selected: bool
    selected_riders: tuple[str, ...]
    rationale: str = Field(min_length=1)


class InsurancePlanSnapshot(ClosedPlanModel):
    """客观或主观 Workflow 的一版完整、不可原地修改的临时保险方案。

    `InsurancePlanSnapshot` 是 Handler 生成并保存到 `TaskRepository` 的方案事实快照，供
    Review、保费计算、主观调整和最终交付重复使用。`coverage_allocations` 可以包含尚未被
    产品承接的需求；这类业务不完整性通过 `validation_warnings` 表达，而不是在快照层自动
    删除。产品引用本身仍由 `assemble_plan` 在创建快照前闭合校验，S1 的
    `build_claim_scenario_evidence_bundle` 再根据当前产品成员范围投影模型证据。
    """

    plan_id: str = Field(min_length=1)
    revision: int = Field(ge=1)
    source: Literal["objective", "subjective"]
    as_of: date
    customer_context_id: str = Field(min_length=1)
    product_snapshot_id: str = Field(min_length=1)
    product_snapshot_revision: int = Field(ge=1)
    coverage_allocations: tuple[CoverageAllocation, ...] = Field(min_length=1)
    products: tuple[PlanProductLine, ...] = Field(min_length=1)
    existing_policy_actions: tuple[ExistingPolicyDisposition, ...]
    total_planned_new_coverage: Decimal = Field(ge=0)
    total_new_annualized_premium: Decimal = Field(ge=0)
    design_summary: str = Field(min_length=1)
    assumptions: tuple[PlanAssumption, ...] = ()
    validation_warnings: tuple[str, ...] = ()
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class ObjectivePlanCandidate(ClosedPlanModel):
    """O4 的正式步骤输出；AI Draft 本身不会直接进入下游。"""

    plan: InsurancePlanSnapshot
    validation_warnings: tuple[str, ...] = ()


class ExistingPremiumLine(ClosedPlanModel):
    policy_id: str = Field(min_length=1)
    included: bool
    annualized_amount: Decimal = Field(ge=0)
    calculation_basis: str = Field(min_length=1)


class NewPremiumLine(ClosedPlanModel):
    plan_line_id: str = Field(min_length=1)
    offer_id: str = Field(min_length=1)
    insured_member_id: str = Field(min_length=1)
    annualized_amount: Decimal = Field(ge=0)
    calculation_basis: str = Field(min_length=1)


class PremiumCalculationResult(ClosedPlanModel):
    """G06 由明确 Node 生成、供 Evaluator 只读的预算事实。"""

    existing_future_annualized_premium: Decimal = Field(ge=0)
    candidate_new_annualized_premium: Decimal = Field(ge=0)
    total_annual_premium: Decimal = Field(ge=0)
    budget_maximum_amount: Decimal = Field(gt=0)
    budget_tolerance_factor: BudgetToleranceFactor = BUDGET_TOLERANCE_FACTOR
    tolerated_maximum_amount: Decimal = Field(gt=0)
    over_budget_amount: Decimal = Field(ge=0)
    over_budget_ratio: Decimal = Field(ge=0)
    existing_lines: tuple[ExistingPremiumLine, ...]
    new_lines: tuple[NewPremiumLine, ...]
    precision: Literal["0.01"] = "0.01"
    validation_warnings: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_totals(self) -> PremiumCalculationResult:
        if self.total_annual_premium != (
            self.existing_future_annualized_premium
            + self.candidate_new_annualized_premium
        ):
            raise ValueError("total annual premium does not match its components")
        expected_tolerated = (
            self.budget_maximum_amount * BUDGET_TOLERANCE_FACTOR
        ).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        if self.tolerated_maximum_amount != expected_tolerated:
            raise ValueError(
                "tolerated maximum amount must use "
                f"factor {BUDGET_TOLERANCE_FACTOR}"
            )
        return self


class ObjectivePlanWorkflowInput(ClosedPlanModel):
    confirmed_customer_context: ConfirmedCustomerContextSnapshot
    existing_policy_snapshot: ExistingPolicySnapshot
    as_of: date
    budget_tolerance_factor: BudgetToleranceFactor = BUDGET_TOLERANCE_FACTOR


class ObjectiveInsurancePlanResult(ClosedPlanModel):
    """客观方案 Workflow 经确定性检查并等待/通过 Review 的完整 Candidate。"""

    run_revision: int = Field(ge=1)
    existing_policy_position: ExistingPolicyPosition
    preliminary_insurability: PreliminaryInsurabilityAssessment
    product_offer_snapshot: ProductOfferSnapshot
    plan: InsurancePlanSnapshot
    premium_calculation: PremiumCalculationResult
    validation_warnings: tuple[str, ...] = ()
    snapshot_references: tuple[SnapshotReference, ...]
    review_gate: Literal["requires_salesperson_acceptance"] = (
        "requires_salesperson_acceptance"
    )


class ClaimScenarioType(StrEnum):
    """当前版本固定核验的两个理赔相关情景。

    这里的枚举是 S1、Handler 和后续校验共同使用的情景边界。删除某个情景时，必须同时从
    这个枚举、Draft、正式结果和确定性规则中删除；如果只修改 Prompt，模型仍可能提交旧
    情景，而运行时会出现“模型看见的合同”和“代码真正接受的合同”不一致。
    """

    DEATH = "death"
    RENEWAL_FAILURE = "renewal_failure"


class ClaimEvidenceConclusion(StrEnum):
    """S1 在冻结证据范围内允许使用的结论强度。"""

    SUPPORTED_BY_CURRENT_EVIDENCE = "supported_by_current_evidence"
    PARTIALLY_SUPPORTED = "partially_supported"
    NOT_SUPPORTED_BY_CURRENT_EVIDENCE = "not_supported_by_current_evidence"
    EVIDENCE_INSUFFICIENT = "evidence_insufficient"


class ClaimScenarioCheckDraft(ClosedPlanModel):
    """模型对一个固定情景提交的封闭判断。

    模型只能引用本轮 ``node_context`` 中的短 evidence ID，不再手写 JSON Pointer、
    ``offer_id`` 或责任拼接字符串。``formalize_claim_scenarios`` 会用同一份确定性证据目录
    把这些 ID 解析成正式引用，并核对成员范围和结论强度。这样 Tool JSON 保持两到三层，
    也避免模型在长 Prompt 中抄错一个字符就让 Handler 整体失败。
    """

    evidence_conclusion: ClaimEvidenceConclusion = Field(
        description="只能依据当前证据目录选择的结论强度"
    )
    fact_evidence_ids: tuple[str, ...] = Field(
        default=(),
        description="node_context.customer_fact_evidence 中的短 ID",
    )
    policy_evidence_ids: tuple[str, ...] = Field(
        default=(),
        description="node_context.existing_policy_evidence 中的短 ID",
    )
    plan_evidence_ids: tuple[str, ...] = Field(
        default=(),
        description="node_context.proposed_plan_evidence 中的短 ID",
    )
    gap_evidence_ids: tuple[str, ...] = Field(
        default=(),
        description="node_context.evidence_gaps 中的短 ID",
    )
    explanation: str = Field(min_length=1, max_length=2_000)
    gaps: tuple[str, ...] = Field(default=(), max_length=5)
    next_actions: tuple[str, ...] = Field(default=(), max_length=5)
    affects_core_plan: bool

    @field_validator(
        "fact_evidence_ids",
        "policy_evidence_ids",
        "plan_evidence_ids",
        "gap_evidence_ids",
        "gaps",
        "next_actions",
    )
    @classmethod
    def validate_unique_strings(
        cls,
        values: tuple[str, ...],
    ) -> tuple[str, ...]:
        """拒绝空字符串和重复值，避免同一证据被重复计数。"""

        if any(not value.strip() for value in values):
            raise ValueError("claim scenario list values must not be empty")
        if len(values) != len(set(values)):
            raise ValueError("claim scenario list values must be unique")
        return values

    @field_validator("gaps", "next_actions")
    @classmethod
    def validate_bounded_explanatory_text(
        cls,
        values: tuple[str, ...],
    ) -> tuple[str, ...]:
        """每项说明保持简短，避免五项列表再次变成长篇自由文本。"""

        if any(len(value) > 1_000 for value in values):
            raise ValueError("claim scenario gap and next action must not exceed 1000")
        return values


class DeathScenarioCheckDraft(ClaimScenarioCheckDraft):
    """模型对 `death` 情景提交的保守判断。

    `ClaimScenarioCheckDraft` 是多个情景共用的基础合同，但不同情景的默认策略不能互相
    影响。因此单独定义 `DeathScenarioCheckDraft`，只把 `death` 的默认
    `evidence_conclusion` 设为 `partially_supported`，而 `renewal_failure` 继续使用基础
    合同并要求模型明确填写结论。

    默认值只能减少模型第一次调用时过早选择强结论的概率，不能代替运行时校验。
    `formalize_claim_scenarios` 仍会检查：当健康资料没有“已确认且有值”的
    `health_summary` 证据时，`death` 不得使用 `supported_by_current_evidence` 或
    `not_supported_by_current_evidence`。这样既保留了当前版本的保守边界，也为将来在证据
    完整时讨论更强结论留下明确入口。
    """

    evidence_conclusion: ClaimEvidenceConclusion = Field(
        default=ClaimEvidenceConclusion.PARTIALLY_SUPPORTED,
        description=(
            "death 默认使用 partially_supported；只有证据完整时才可考虑强结论，"
            "健康资料不足时不得使用强结论"
        ),
    )


class ClaimScenarioAnalysisDraft(ClosedPlanModel):
    """S1 唯一 Tool 的固定两情景入参，不接受自由 findings 数组。

    `death` 和 `renewal_failure` 是当前版本有确定性证据边界的两项情景。使用显式字段而
    不是开放的 findings 数组，可以让 Tool Schema、模型 Prompt 和 Handler 共享同一份
    合同；如果没有这个封闭模型，模型可能遗漏必需情景，或偷偷增加没有运行时规则支持的
    情景。
    """

    death: DeathScenarioCheckDraft
    renewal_failure: ClaimScenarioCheckDraft
    summary: str = Field(min_length=1, max_length=2_000)


class ClaimScenarioCheck(ClosedPlanModel):
    """Handler 已将短证据 ID 解析为正式引用的一项核验结果。"""

    check_id: str = Field(min_length=1)
    scenario_type: ClaimScenarioType
    affected_member_ids: tuple[str, ...] = Field(min_length=1)
    evidence_conclusion: ClaimEvidenceConclusion
    fact_references: tuple[str, ...] = ()
    policy_references: tuple[str, ...] = ()
    plan_references: tuple[str, ...] = ()
    evidence_gap_references: tuple[str, ...] = ()
    explanation: str = Field(min_length=1)
    gaps: tuple[str, ...] = ()
    next_actions: tuple[str, ...] = ()
    affects_core_plan: bool


class ClaimScenarioAnalysis(ClosedPlanModel):
    """S1 的固定两情景正式结果，供 S3、S4、S5 和 Review 复用。

    这个正式结果是 Handler 将短 evidence ID 解析为正式引用后的稳定边界。下游只应通过
    `ordered_checks` 消费情景集合，不应自行假设还有已经删除的 `disease` 属性；否则删除
    `disease` 后会在 S4、Review 或调整结果组装阶段再次出现运行时错误。
    """

    death: ClaimScenarioCheck
    renewal_failure: ClaimScenarioCheck
    summary: str = Field(min_length=1)
    conclusion_boundary: Literal["不是正式理赔结论"] = "不是正式理赔结论"

    def ordered_checks(self) -> tuple[ClaimScenarioCheck, ...]:
        """按固定业务顺序返回两个情景，供确定性规则统一遍历。

        `build_adjusted_validation` 等下游逻辑通过这个方法读取结果，因此情景集合的收窄
        集中在这里表达，可以避免多个消费者各自维护一份容易过期的情景列表。
        """

        return (self.death, self.renewal_failure)


class StructureRecommendationLevel(StrEnum):
    RECOMMENDED = "recommended"
    OPTIONAL = "optional"
    NOT_RECOMMENDED = "not_recommended"


class StructureAdjustmentOptionDraft(ClosedPlanModel):
    dimension: str = Field(min_length=1, max_length=200)
    current_setting: str = Field(min_length=1, max_length=1_000)
    proposed_setting: str = Field(min_length=1, max_length=1_000)
    advantages: tuple[str, ...] = ()
    disadvantages: tuple[str, ...] = ()
    affected_fields: tuple[str, ...] = ()
    prerequisites: tuple[str, ...] = ()
    recommendation_level: StructureRecommendationLevel
    explanation: str = Field(min_length=1, max_length=2_000)


class StructureAdjustmentOptionsDraft(ClosedPlanModel):
    options: tuple[StructureAdjustmentOptionDraft, ...]
    summary: str = Field(min_length=1, max_length=4_000)


class StructureAdjustmentOption(StructureAdjustmentOptionDraft):
    option_id: str = Field(min_length=1)


class StructureAdjustmentOptions(ClosedPlanModel):
    options: tuple[StructureAdjustmentOption, ...]
    summary: str = Field(min_length=1)


class AdjustedPlanDraft(ClosedPlanModel):
    """S3 可修改全部业务方案字段，但不暴露任何保护字段或系统派生字段。"""

    coverage_allocations: tuple[CoverageAllocationDraft, ...] = Field(min_length=1)
    product_selections: tuple[PlanProductSelectionDraft, ...] = Field(min_length=1)
    adopted_structure_option_ids: tuple[str, ...] = ()
    unadopted_option_reasons: tuple[str, ...] = ()
    adjustment_summary: str = Field(min_length=1, max_length=4_000)
    assumptions: tuple[PlanAssumptionDraft, ...] = ()


class PlanFieldChange(ClosedPlanModel):
    field_path: str = Field(min_length=1)
    before: str | None = None
    after: str | None = None
    reason: str = Field(min_length=1)


class AdjustedPlanCandidate(ClosedPlanModel):
    plan: InsurancePlanSnapshot
    changes: tuple[PlanFieldChange, ...]
    adopted_structure_option_ids: tuple[str, ...]
    unadopted_option_reasons: tuple[str, ...]


class AdjustedPremiumLine(NewPremiumLine):
    product_name: str = Field(min_length=1)
    insured_member_name: str = Field(min_length=1)
    responsibilities: tuple[str, ...]
    insured_amount: Decimal = Field(gt=0)
    coverage_term: str = Field(min_length=1)
    payment_term_years: int = Field(ge=1)


class AdjustedPlanValidationResult(ClosedPlanModel):
    protected_context_fingerprint_matches: bool
    product_references_valid: bool
    existing_policy_actions_valid: bool
    preliminary_insurability_recheck: PreliminaryInsurabilityAssessment
    claim_scenario_recheck: ClaimScenarioAnalysis
    premium_lines: tuple[AdjustedPremiumLine, ...]
    existing_future_annualized_premium: Decimal = Field(ge=0)
    adjusted_new_annualized_premium: Decimal = Field(ge=0)
    total_annual_premium: Decimal = Field(ge=0)
    budget_maximum_amount: Decimal = Field(gt=0)
    tolerated_maximum_amount: Decimal = Field(gt=0)
    over_budget_amount: Decimal = Field(ge=0)
    over_budget_ratio: Decimal = Field(ge=0)
    blocking_issues: tuple[str, ...] = ()
    validation_warnings: tuple[str, ...] = ()
    snapshot_references: tuple[SnapshotReference, ...]


class SubjectiveAdjustmentWorkflowInput(ClosedPlanModel):
    confirmed_customer_context: ConfirmedCustomerContextSnapshot
    existing_policy_snapshot: ExistingPolicySnapshot
    objective_result: ObjectiveInsurancePlanResult
    as_of: date
    budget_tolerance_factor: BudgetToleranceFactor = BUDGET_TOLERANCE_FACTOR


class AdjustedInsurancePlanResult(ClosedPlanModel):
    """阶段四完整 Candidate；Runtime 的 Workflow Review 决定是否正式交给父任务。"""

    run_revision: int = Field(ge=1)
    final_plan_candidate: InsurancePlanSnapshot
    changes_from_objective: tuple[PlanFieldChange, ...]
    structure_adjustment_options: StructureAdjustmentOptions
    adopted_structure_option_ids: tuple[str, ...]
    unadopted_option_reasons: tuple[str, ...]
    claim_scenario_analysis: ClaimScenarioAnalysis
    validation: AdjustedPlanValidationResult
    assumptions: tuple[PlanAssumption, ...] = ()
    snapshot_references: tuple[SnapshotReference, ...]
    review_gate: Literal["requires_salesperson_acceptance"] = (
        "requires_salesperson_acceptance"
    )


class ProductExplanationDraft(ClosedPlanModel):
    """M9 为一条最终方案产品行提交的话术解释。"""

    plan_line_id: str = Field(min_length=1)
    explanation: str = Field(min_length=1, max_length=4_000)


class ProductExplanation(ProductExplanationDraft):
    """保留 plan_line_id 的正式产品解释，避免装配时丢失产品关联。"""


class SalesConversationScriptDraft(ClosedPlanModel):
    opening: str = Field(min_length=1, max_length=4_000)
    customer_needs_summary: str = Field(min_length=1, max_length=4_000)
    topic_explanation: str = Field(min_length=1, max_length=4_000)
    plan_explanation: str = Field(min_length=1, max_length=8_000)
    product_explanations: tuple[ProductExplanationDraft, ...] = Field(min_length=1)
    boundary_statement: str = Field(min_length=1, max_length=2_000)
    next_step_transition: str = Field(min_length=1, max_length=2_000)

    @model_validator(mode="after")
    def validate_product_explanation_ids(self) -> SalesConversationScriptDraft:
        """同一话术中不能重复解释同一产品行；完整集合由 M9 Handler 再核对。"""

        plan_line_ids = [item.plan_line_id for item in self.product_explanations]
        if len(plan_line_ids) != len(set(plan_line_ids)):
            raise ValueError("product explanations must use unique plan_line_id values")
        return self


class SalesConversationScript(SalesConversationScriptDraft):
    """S07 供保险销售人员使用的话术，不是直接向客户自动发送的消息。"""

    product_explanations: tuple[ProductExplanation, ...] = Field(min_length=1)


class NextActionDraft(ClosedPlanModel):
    action: str = Field(min_length=1, max_length=1_000)
    timing: str = Field(min_length=1, max_length=500)
    question_or_material: str = Field(min_length=1, max_length=2_000)
    remedy_if_unavailable: str = Field(min_length=1, max_length=2_000)


class NextAction(NextActionDraft):
    action_id: str = Field(min_length=1)
    priority: int = Field(ge=1)


class FinalDeliverableDraft(ClosedPlanModel):
    """M9 AI 只生成话术和下一步行动，不得重写最终方案或金额。"""

    sales_conversation_script: SalesConversationScriptDraft
    next_actions: tuple[NextActionDraft, ...] = Field(min_length=1)


class FinalInsurancePlanDeliverable(ClosedPlanModel):
    """保险方案推荐 v15 唯一正式成功结果。"""

    customer_id: str = Field(min_length=1)
    generated_at: datetime
    final_plan: InsurancePlanSnapshot
    sales_conversation_script: SalesConversationScript
    assumption_ledger: tuple[PlanAssumption, ...]
    next_actions: tuple[NextAction, ...]
    validation_warnings: tuple[str, ...]
    snapshot_references: tuple[SnapshotReference, ...]


class EmptySkillInput(ClosedPlanModel):
    """完全由可信 Task/依赖快照驱动的确定性 Handler 输入。"""


__all__ = [
    "AdjustedInsurancePlanResult",
    "AdjustedPlanCandidate",
    "AdjustedPlanDraft",
    "AdjustedPlanValidationResult",
    "AdjustedPremiumLine",
    "AnnualPremiumBudget",
    "BUDGET_TOLERANCE_FACTOR",
    "ClaimEvidenceConclusion",
    "ClaimScenarioAnalysis",
    "ClaimScenarioAnalysisDraft",
    "ClaimScenarioCheck",
    "ClaimScenarioCheckDraft",
    "DeathScenarioCheckDraft",
    "ClaimScenarioType",
    "ClosedPlanModel",
    "ConfirmedCustomerContextSnapshot",
    "ConfirmedLoadedCustomerContext",
    "CoverageAllocation",
    "CoverageAllocationDraft",
    "CriticalFieldAssessment",
    "CriticalFieldFinding",
    "CriticalFieldRule",
    "CustomerContextAnswerBatch",
    "CustomerContextCompletionDraft",
    "CustomerContextCompletionOutput",
    "CustomerContextCompletionState",
    "CustomerContextFieldState",
    "CustomerContextReviewDraft",
    "CustomerTypeAssessment",
    "CustomerTypeCandidate",
    "DifferenceKind",
    "EmptySkillInput",
    "ExistingPolicyAction",
    "ExistingPolicyLoadOutput",
    "ExistingPolicyPosition",
    "ExistingPolicyPositionDraft",
    "ExistingPolicyRecord",
    "ExistingPolicySnapshot",
    "FieldValueStatus",
    "FinalDeliverableDraft",
    "FinalInsurancePlanDeliverable",
    "GenerateProductOffersDraft",
    "InsurabilityRiskLevel",
    "InsurancePlanSnapshot",
    "LoadedCustomerContextCandidate",
    "NewPremiumLine",
    "NextAction",
    "ObjectiveInsurancePlanResult",
    "ObjectivePlanCandidate",
    "ObjectivePlanDraft",
    "ObjectivePlanProductSelectionDraft",
    "ObjectivePlanWorkflowInput",
    "PaymentFrequency",
    "PlanAssumption",
    "PlanAssumptionDraft",
    "PlanFieldChange",
    "PlanProductLine",
    "PlanProductSelectionDraft",
    "PlanRecommendationTaskInputV15",
    "PolicyProfileDifference",
    "PreliminaryInsurabilityAssessment",
    "PreliminaryInsurabilityAssessmentDraft",
    "PremiumCalculationResult",
    "ProductOffer",
    "ProductOfferDraft",
    "ProductOfferSnapshot",
    "ProductOfferSnapshotDraft",
    "ProductExplanation",
    "ProductExplanationDraft",
    "RiskLevel",
    "SalesConversationScript",
    "SnapshotReference",
    "SourceExistingPolicyRecord",
    "SourceExistingPolicySnapshot",
    "StoredCustomerProfileSnapshot",
    "StructureAdjustmentOptions",
    "StructureAdjustmentOptionsDraft",
    "SubjectiveAdjustmentWorkflowInput",
    "WorkingCustomerContextSnapshot",
]
