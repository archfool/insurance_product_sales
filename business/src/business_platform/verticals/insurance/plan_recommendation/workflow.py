"""保险方案推荐任务的静态 DAG、强类型生成契约与真实档案读写。

本模块把客户可见的五个业务阶段编译为可持久化工作流：

1. 读取真实客户档案，形成只存在于任务内的档案草稿并等待 Review；
2. 用户接受后，以乐观锁一次性归档草稿，再收集年度保费区间；
3. 根据八维家庭保障缺口生成成员、险种和责任级保额分配表；
4. 在独立 Subworkflow 中使用中国平安具体产品生成平衡档保费方案；修改时新建完整 Run；
5. 针对最终推荐产品生成理赔说明、健康告知与核保风险，最后汇总客户报告。

需要语义分析和写作的节点由 ``WorkflowAgent`` 调用当前唯一 Skill Tool；客户编码查询、
档案归档和预算读取使用 ``StepAgentMode.DISABLED`` 直接调用确定性 Handler。若没有
这种分层，LLM 可能改写 owner、档案版本或客户编码，也可能把尚未确认的草稿提前写入
数据库；反过来若完全不用 LLM，产品组合、保额解释和理赔说明又无法按客户情况生成。

当前演示口径明确要求产品、费率和条款信息由 LLM 使用自身既有知识生成。因此本模块
不联网、不查询产品库、费率库或条款库，也不向客户输出“非正式报价”类免责声明；
但引用对象、金额非负性和中国平安公司名称等数据安全边界仍由 Python Schema/Handler
复核；预算偏差、八维或成员覆盖不完整、说明缺失等可讨论的业务问题则写入
``validation_warnings``，交给客户在 Review 中决定是否调整。
"""

from __future__ import annotations

import json
from decimal import Decimal
from enum import StrEnum
from hashlib import sha256
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from business_platform.subject_memory import (
    MemoryConflictError,
    MemoryUpdateSource,
)
from business_platform.verticals.insurance.constants import (
    INSURANCE_WORKFLOW_NAMESPACE,
)
from business_platform.verticals.insurance.customer_profile_service import (
    CustomerProfileStore,
    CustomerProfileWriteContext,
    CustomerProfileWritePurpose,
)
from business_platform.verticals.insurance.models import (
    CoverageDimension,
    CoverageNeeds,
    CustomerProfile,
    EducationPlan,
    FamilyMember,
    FinancialProfile,
    InsurancePolicy,
    ParentSupportPlan,
    PolicyCategory,
)
from business_platform.workflows import (
    ConvergencePolicy,
    EvaluationContext,
    EvaluatorDefinition,
    EvaluatorKind,
    ExternalEffectStatus,
    InputRequest,
    ReviewRequest,
    SideEffectLevel,
    SkillBinding,
    SkillCandidate,
    SkillDefinition,
    SkillExecutionContext,
    SkillExecutionResult,
    SkillNeedsInput,
    StepAgentAction,
    StepAgentMode,
    SubworkflowHandoffMode,
    SubworkflowInputMapperContext,
    SubworkflowInputMapperResult,
    TaskDefinition,
    TaskRegistration,
    WorkflowAgentDefinition,
    WorkflowExecutionIssue,
    WorkflowHandlerExecutionError,
    bind_evaluator,
    bind_skill,
    bind_subworkflow_input_mapper,
    skill,
    task_registration,
    workflow,
)

PLAN_RECOMMENDATION_TASK_NAME = "insurance-plan-recommendation"
# “保额分配→保费试算”需要作为一个整体重新运行，因此使用独立 Subworkflow。主 Workflow
# 只持有该子任务的正式结果，不再知道某次修改应该跳回哪个内部步骤。
PLAN_RECOMMENDATION_PRICING_TASK_NAME = "insurance-plan-pricing-convergence"
# 本任务是新工作流，不注册任何旧版本定义，也不解析旧持久化 payload。步骤拓扑、
# Skill Schema 或业务语义变化时应发布新版本，不能原地改写已持久化任务的恢复契约。
# 保费试算的模型输入合同在本次断代中收窄：旧版本要求模型同时填写多层说明文字，
# 新版本只让模型提交必要的产品事实，说明、合计和固定档位由 Handler 生成。
# 不兼容旧的持久化输入，直接发布新版本，避免恢复旧任务时把旧字段误当成新合同。
PLAN_RECOMMENDATION_TASK_VERSION = "11"
PLAN_RECOMMENDATION_SKILL_VERSION = "11"

# 该示例会同时放入 Workflow Prompt 和保费 Skill description。它只展示当前 Tool
# 的最小合法层级，避免模型把 recommendation_reason、budget_adjustment_summary 等
# 已经移除的说明字段重新塞回 plan。示例中的成员和分配行 ID 是占位说明，实际调用
# 必须逐字复制当前 dependency_outputs 中的真实值，不能把占位文本原样提交。
_PREMIUM_CALCULATION_MINIMAL_JSON_EXAMPLE = """
保费计算 Tool 的最小合法结构如下（只生成产品必要字段）：
```json
{
  "action": "execute",
  "skill_input": {
    "plan": {
      "products": [
        {
          "insurer": "中国平安",
          "product_name": "示例产品",
          "product_category": "定期寿险",
          "insured_member_id": "M001",
          "allocation_line_ids": ["line-id-from-dependency-output"],
          "insured_amount": 1000000,
          "first_year_premium": 5000,
          "renewal_annual_premium": 5000,
          "payment_term_years": 20,
          "coverage_term": "20年"
        }
      ]
    }
  },
  "decision_reason": "根据已接受的 balanced 保额分配生成具体产品组合"
}
```
`recommendation_reason`、`budget_adjustment_summary`、`price_comparison_notes`、
`long_term_affordability_analysis`、`product_role` 和 `pricing_basis` 不属于模型输入，
不要添加。示例中的 `M001` 和 `line-id-from-dependency-output` 仅表示字段位置；真正调用时
必须从当前依赖输出逐字复制真实 ID，不能提交占位文本。
""".strip()

_LOAD_PROFILE_STEP = "load-customer-profile"
_PROFILE_DRAFT_STEP = "review-profile-draft"
# `PLAN_RECOMMENDATION_PROFILE_REVIEW_STEP_ID` 是集成层识别“当前用户正在方案推荐中
# 审阅档案”的稳定边界。`PlanReviewCustomerProfileWritePolicy` 会使用它阻止同一客户的
# 独立档案服务调用绕过 Review 直接写库；若领域策略复制字符串而这里又调整步骤 ID，
# 保护会悄然失效并再次制造档案版本冲突，因此对外只读导出同一个常量。
PLAN_RECOMMENDATION_PROFILE_REVIEW_STEP_ID = _PROFILE_DRAFT_STEP
_ARCHIVE_PROFILE_STEP = "archive-profile"
_PREMIUM_BUDGET_STEP = "confirm-premium-budget"
_EXISTING_COVERAGE_STEP = "confirm-existing-coverage"
_ALLOCATION_STEP = "allocate-coverage"
_PREMIUM_CALCULATION_STEP = "calculate-premiums"
_PRICING_RESULT_STEP = "assemble-pricing-result"
_PRICING_SUBWORKFLOW_STEP = "converge-coverage-and-premiums"
# 该名称冻结在主 Workflow 的 Subworkflow 调用边中，并由主注册项局部绑定。Mapper 只
# 复制三份已经确认的依赖输出；若把它做成全局函数或 LLM Prompt，版本恢复时就无法确认
# 实际使用的输入组装规则，也可能把另一个 Workflow 的同名实现误接进来。
_PRICING_HANDOFF_MAPPER = "insurance-plan-pricing-handoff"
_CLAIMS_VERIFICATION_STEP = "verify-claims"
_FINAL_REPORT_STEP = "assemble-final-plan"
# 主 Workflow 的全部步骤结果保存在 `TaskInstance.output_data`，但垂直服务对外只允许
# 暴露 `FinalPlanReportOutput`。`PLAN_RECOMMENDATION_RESULT_STEP_ID` 把正式结果来源共享给
# `plan_service`，避免 Adapter 再复制一个可能与 DAG 漂移的字符串。若没有这个稳定边界，
# 服务层容易把整张 DAG 输出表误当成最终方案，直到完成态才触发 Pydantic 校验失败。
PLAN_RECOMMENDATION_RESULT_STEP_ID = _FINAL_REPORT_STEP

# 三处人工审核虽然都使用 HumanEvaluator，但展示的数据、风险说明和 Loop 范围不同，
# 因此使用三个独立的版本化定义。把它们合并成一个按 step_id 分支的大 Handler，会让
# 子 Workflow 额外看见主 Workflow 的档案审核能力，也会使审计记录无法直接说明用户
# 当时审核的是档案、保额还是完整产品方案。
_PROFILE_REVIEW_EVALUATOR = EvaluatorDefinition(
    name="insurance-plan-profile-human-review",
    version=PLAN_RECOMMENDATION_SKILL_VERSION,
    kind=EvaluatorKind.HUMAN,
    description="完整展示档案 Candidate，等待客户接受、修改或拒绝。",
)
_ALLOCATION_REVIEW_EVALUATOR = EvaluatorDefinition(
    name="insurance-plan-allocation-human-review",
    version=PLAN_RECOMMENDATION_SKILL_VERSION,
    kind=EvaluatorKind.HUMAN,
    description="展示平衡档保额分配、预算状态和全部警告，等待客户审核。",
)
_PRICING_REVIEW_EVALUATOR = EvaluatorDefinition(
    name="insurance-plan-pricing-human-review",
    version=PLAN_RECOMMENDATION_SKILL_VERSION,
    kind=EvaluatorKind.HUMAN,
    description="逐项展示平衡档中国平安产品与保费，等待客户审核完整结果。",
)


def _human_convergence(evaluator: EvaluatorDefinition) -> ConvergencePolicy:
    """为本业务的人工质量迭代建立统一上限。

    旧 `max_revisions=16` 只计算“修改次数”，第一版结果不在其中；`max_iterations=17`
    则包含第一版 Candidate，因此两者允许的总生产次数一致。主 Evaluator 与
    `escalation_evaluator` 都引用同一个 HumanEvaluator，是因为人工审核本身已经是本
    业务最终判断入口；预算耗尽或评价异常时仍由同一位用户决定接受最后一版或结束。
    """

    return ConvergencePolicy(
        evaluator=evaluator.ref,
        escalation_evaluator=evaluator.ref,
        max_iterations=17,
    )


_DIMENSION_LABELS: dict[CoverageDimension, str] = {
    CoverageDimension.DISEASE: "疾病保障",
    CoverageDimension.MEDICAL: "医疗保障",
    CoverageDimension.DISABILITY: "伤残保障",
    CoverageDimension.LONG_TERM_CARE: "护理保障",
    CoverageDimension.DEATH: "身故保障",
    CoverageDimension.WEALTH_MANAGEMENT: "财富管理",
    CoverageDimension.RETIREMENT_SAVINGS: "养老储蓄",
    CoverageDimension.LEGACY_RESERVE: "传承储备",
}

# `_HOUSEHOLD_SHARED_DIMENSIONS` 与 `_MEMBER_BOUND_DIMENSIONS` 只用于分析现有保单可否
# 无歧义地归入五个传统成员保障维度，不再限制 V6 方案分配行的表达方式。V6 的所有
# 维度都允许成员级或家庭级方案；若继续把这个保单分类表当成分配白名单，教育金等实际
# 与孩子相关的家庭资金目标就会再次被错误拒绝。
_HOUSEHOLD_SHARED_DIMENSIONS: frozenset[CoverageDimension] = frozenset(
    {
        CoverageDimension.WEALTH_MANAGEMENT,
        CoverageDimension.RETIREMENT_SAVINGS,
        CoverageDimension.LEGACY_RESERVE,
    }
)
_MEMBER_BOUND_DIMENSIONS: tuple[CoverageDimension, ...] = tuple(
    dimension
    for dimension in CoverageDimension
    if dimension not in _HOUSEHOLD_SHARED_DIMENSIONS
)


class _ClosedModel(BaseModel):
    """本工作流 Task/Skill Schema 的封闭字段基类。

    ``extra="forbid"`` 保证 LLM 或 API 不能通过未声明字段向 Handler 偷渡动态步骤 ID、
    owner、档案版本或其它控制信息。没有这项公共约束，每个 Model 都需要重复声明，
    任一遗漏都会让 Tool Schema 与实际业务边界不一致。
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class AnnualPremiumBudget(_ClosedModel):
    """客户可长期承担的年度保费区间，金额单位统一为人民币元。"""

    currency: Literal["CNY"] = "CNY"
    minimum_amount: Decimal = Field(ge=0)
    maximum_amount: Decimal = Field(gt=0)
    includes_existing_policy_premiums: bool = False

    @model_validator(mode="after")
    def validate_range(self) -> AnnualPremiumBudget:
        """拒绝最低预算高于最高预算的反向区间。"""

        if self.minimum_amount > self.maximum_amount:
            raise ValueError("minimum_amount must not exceed maximum_amount")
        return self


class ExistingCoverageAmounts(_ClosedModel):
    """客户明确确认的八维已有保障金额，所有金额单位均为人民币元。

    `CoverageNeeds` 同时包含目标、已有和缺口，不适合用来回答“档案与保单已有保障
    不一致”这种只需要确认客观存量的问题。`ExistingCoverageAmounts` 把八个已有金额
    单独建模，使 `confirm-existing-coverage` 可以暂停并精确收集冲突值，而不会要求
    客户连带修改本次并未讨论的目标金额。若没有这个模型，交互只能接收任意字典，
    恢复后便无法保证八个维度完整或金额非负。
    """

    disease: Decimal = Field(ge=0, description="疾病保障已有金额，人民币元。")
    medical: Decimal = Field(ge=0, description="医疗保障已有金额，人民币元。")
    disability: Decimal = Field(ge=0, description="伤残保障已有金额，人民币元。")
    long_term_care: Decimal = Field(ge=0, description="护理保障已有金额，人民币元。")
    death: Decimal = Field(ge=0, description="身故保障已有金额，人民币元。")
    wealth_management: Decimal = Field(
        ge=0,
        description="财富管理已有金额，人民币元。",
    )
    retirement_savings: Decimal = Field(
        ge=0,
        description="养老储蓄已有金额，人民币元。",
    )
    legacy_reserve: Decimal = Field(
        ge=0,
        description="传承储备已有金额，人民币元。",
    )

    def by_dimension(self) -> dict[CoverageDimension, Decimal]:
        """返回稳定的八维金额映射，供确定性 Handler 和分配校验统一遍历。"""

        return {
            CoverageDimension.DISEASE: self.disease,
            CoverageDimension.MEDICAL: self.medical,
            CoverageDimension.DISABILITY: self.disability,
            CoverageDimension.LONG_TERM_CARE: self.long_term_care,
            CoverageDimension.DEATH: self.death,
            CoverageDimension.WEALTH_MANAGEMENT: self.wealth_management,
            CoverageDimension.RETIREMENT_SAVINGS: self.retirement_savings,
            CoverageDimension.LEGACY_RESERVE: self.legacy_reserve,
        }


class ExistingMemberCoverageAmounts(_ClosedModel):
    """一名家庭成员在五个成员绑定维度上的已有保障金额。

    家庭八维总额只能证明“有多少”，不能证明“属于谁”。疾病、医疗、伤残、护理和身故
    的缺口必须在同一被保险人内部扣减，因此 `ExistingMemberCoverageAmounts` 为
    `_existing_coverage_handler` 与 `_allocation_handler` 建立成员级客观快照。若没有
    该模型，即使家庭总额校验通过，Workflow Model 仍能把一个成员的已有保障挪给另一
    成员，造成隐蔽的跨成员抵消。
    """

    member_id: str = Field(
        min_length=1,
        description="档案中的家庭成员 ID。",
    )
    disease: Decimal = Field(
        ge=0,
        description="该成员的疾病保障已有金额，人民币元。",
    )
    medical: Decimal = Field(
        ge=0,
        description="该成员的医疗保障已有金额，人民币元。",
    )
    disability: Decimal = Field(
        ge=0,
        description="该成员的伤残保障已有金额，人民币元。",
    )
    long_term_care: Decimal = Field(
        ge=0,
        description="该成员的护理保障已有金额，人民币元。",
    )
    death: Decimal = Field(
        ge=0,
        description="该成员的身故保障已有金额，人民币元。",
    )

    def by_dimension(self) -> dict[CoverageDimension, Decimal]:
        """返回五个成员绑定维度的稳定金额映射。"""

        return {
            CoverageDimension.DISEASE: self.disease,
            CoverageDimension.MEDICAL: self.medical,
            CoverageDimension.DISABILITY: self.disability,
            CoverageDimension.LONG_TERM_CARE: self.long_term_care,
            CoverageDimension.DEATH: self.death,
        }


class ExistingCoverageConfirmation(_ClosedModel):
    """档案与保单无法自动对齐时，由客户确认的本次方案已有保障快照。

    本对象只进入当前 Task 输入，不自动回写 `CustomerProfile`。它与
    `confirm-existing-coverage` 配合，让客户可以主动覆盖本次任务使用的档案金额；
    没有提交时，V6 默认继续使用已经过档案 Review 的家庭八维金额，并把保单差异写入
    `validation_warnings`。若直接让 Workflow Model 在分配表中重写
    `existing_amount`，模型便可以为了凑齐目标而改变客观事实。

    `member_amounts` 从 V6 起只是可选的成员归属资料，不再承担“必须完整还原家庭总额”
    的硬约束。成员资料缺失或合计不同会由 `_existing_coverage_handler` 生成警告；
    相同 `member_id` 重复仍会造成引用歧义，因此继续拒绝。
    """

    amounts: ExistingCoverageAmounts
    member_amounts: list[ExistingMemberCoverageAmounts] = Field(
        default_factory=list,
        description=(
            "可选的成员已有保障归属；相同 member_id 只能出现一次。成员合计与家庭总额"
            "存在差异时只产生 validation_warnings，不阻止方案继续。"
        ),
    )
    confirmation_reason: str = Field(
        min_length=1,
        description="说明客户依据哪些保单或最新资料确认了这组已有保障金额。",
    )

    @model_validator(mode="after")
    def validate_member_amounts(self) -> ExistingCoverageConfirmation:
        """禁止会让成员归属无法确定的重复记录。

        家庭总额与成员合计的比较已经从硬校验移到
        `_existing_coverage_handler`。如果仍在此处要求严格相等，成员资料只要暂时
        不完整就无法进入后续方案，与 V6“业务偏差进入 Review”的原则冲突。
        """

        member_ids = [amount.member_id for amount in self.member_amounts]
        if len(member_ids) != len(set(member_ids)):
            raise ValueError(
                "existing coverage member_amounts must not repeat member_id"
            )
        return self


class _HouseholdNameChange(_ClosedModel):
    field: Literal["household_name"]
    value: str = Field(min_length=1)


class _MaritalStatusChange(_ClosedModel):
    field: Literal["marital_status"]
    value: str | None


class _EducationPlanningIntentChange(_ClosedModel):
    field: Literal["education_planning_intent"]
    value: bool | None


class _MembersChange(_ClosedModel):
    field: Literal["members"]
    value: list[FamilyMember]


class _FinancialChange(_ClosedModel):
    field: Literal["financial"]
    value: FinancialProfile


class _PoliciesChange(_ClosedModel):
    field: Literal["policies"]
    value: list[InsurancePolicy] | None


class _CoverageNeedsChange(_ClosedModel):
    field: Literal["coverage_needs"]
    value: CoverageNeeds


class _EducationPlansChange(_ClosedModel):
    field: Literal["education_plans"]
    value: list[EducationPlan] | None


class _ParentSupportPlansChange(_ClosedModel):
    field: Literal["parent_support_plans"]
    value: list[ParentSupportPlan] | None


ProfileBusinessFieldChange = Annotated[
    _HouseholdNameChange
    | _MaritalStatusChange
    | _EducationPlanningIntentChange
    | _MembersChange
    | _FinancialChange
    | _PoliciesChange
    | _CoverageNeedsChange
    | _EducationPlansChange
    | _ParentSupportPlansChange,
    Field(discriminator="field"),
]


class ProfileBusinessFieldsUpdate(_ClosedModel):
    """档案 Review 允许提交的类型化顶层字段替换集合。

    每个分支的 ``field`` 是固定 Literal，``value`` 使用该领域字段的真实 Model。模型
    无法再通过任意 JSON Pointer 修改 ``customer_id``、``field_evidence`` 或构造未知
    路径；修改一个嵌套字段时，必须提交所属顶层字段的完整新值，并保留其中未修改内容。
    Handler 会再次构造完整 ``CustomerProfile``，因此成员和保单引用仍经过领域校验。
    """

    changes: list[ProfileBusinessFieldChange] = Field(
        default_factory=list,
        description=(
            "本轮明确修改的顶层字段；同一 field 最多出现一次。初次展示或接受现有"
            "候选时保持空数组。修改嵌套值时提交该顶层字段的完整 value。"
        ),
    )

    @model_validator(mode="after")
    def validate_unique_fields(self) -> ProfileBusinessFieldsUpdate:
        fields = [change.field for change in self.changes]
        if len(fields) != len(set(fields)):
            raise ValueError("profile changes must not repeat field")
        return self


class ProfileConflictResolution(_ClosedModel):
    """并发版本冲突后，用户对最新合并候选作出的结构化确认。

    提交本对象即表示接受 ``reviewed_profile_version`` 对应的最新候选；若还需修改，
    ``profile_update`` 只包含相对于该候选的类型化顶层字段替换。若数据库版本再次变化，Handler 会忽略旧确认
    并展示新的候选，防止延迟回答覆盖更新后的档案。
    """

    reviewed_profile_version: int = Field(
        ge=1,
        description=(
            "本次确认所针对的最新正式档案版本；必须与 Handler 重新读取的版本一致。"
        ),
    )
    profile_update: ProfileBusinessFieldsUpdate = Field(
        default_factory=ProfileBusinessFieldsUpdate,
        description=(
            "相对于系统展示的合并候选、且由用户明确指定仍需修改的类型化顶层字段；"
            "接受候选时 changes 保持为空。"
        ),
    )
    change_summary: str = Field(
        default="接受最新合并档案",
        min_length=1,
    )


class PlanRecommendationTaskInput(_ClosedModel):
    """方案推荐任务跨轮累积的客户编码、八维补充资料和保费预算。

    ``customer_id`` 是 Service Runtime 在创建任务前已经解析并完成领域校验的身份快照，
    必须与 ``TaskInstance.subject_id`` 完全一致。它不再承担“先留空、再由 Workflow
    InputRequest 补齐”的语义。``coverage_needs`` 只在真实档案对应字段为空时作为待确认
    草稿使用，最终仍须经过阶段 1 Review 后写入档案。
    ``profile_conflict_resolution`` 只在档案 Review 后发生并发版本变化时出现。
    """

    customer_id: str = Field(
        min_length=1,
        description="创建 TaskInstance 前已经确定、且必须与任务 subject_id 一致的客户编码",
    )
    coverage_needs: CoverageNeeds | None = None
    premium_budget: AnnualPremiumBudget | None = None
    existing_coverage_confirmation: ExistingCoverageConfirmation | None = None
    profile_conflict_resolution: ProfileConflictResolution | None = None


class PricingArchivedProfile(_ClosedModel):
    """主 Workflow 交给保额与保费 Subworkflow 的已归档档案事实。

    本模型对应 `archive-profile` 的正式输出，只保留该输出本来就拥有的字段，不允许
    Subworkflow 再次查询或写入客户档案。这样 Workflow Convergence 创建新的 Run 时，
    每一轮都使用用户已经接受的同一份档案快照；如果重新读取数据库，外部并发修改会在
    用户没有重新审核档案的情况下改变保额方案。
    """

    customer_id: str = Field(min_length=1)
    profile_version: int = Field(ge=1)
    profile: CustomerProfile
    updated: bool


class PricingBudgetSnapshot(_ClosedModel):
    """主 Workflow 已确认的预算步骤完整输出。"""

    budget_status: Literal["confirmed", "confirmed_with_warnings"]
    premium_budget: AnnualPremiumBudget
    known_existing_annual_premium: Decimal = Field(ge=0)
    policies_missing_annual_premium: list[str] = Field(default_factory=list)
    validation_warnings: list[str] = Field(default_factory=list)


class PricingExistingCoverage(_ClosedModel):
    """主 Workflow 已核对的已有保障明细和相关警告。"""

    amounts: ExistingCoverageAmounts
    member_amounts: list[ExistingMemberCoverageAmounts] = Field(default_factory=list)
    source: str = Field(min_length=1)
    confirmation_reason: str = Field(min_length=1)
    comparison_notes: list[str] = Field(default_factory=list)
    validation_warnings: list[str] = Field(default_factory=list)


class PricingExistingCoverageSnapshot(_ClosedModel):
    """`confirm-existing-coverage` 交给 Subworkflow 的完整正式输出。"""

    coverage_status: Literal["confirmed", "confirmed_with_warnings"]
    existing_coverage: PricingExistingCoverage


class CoveragePricingWorkflowInput(_ClosedModel):
    """“保额分配→保费试算” Subworkflow 每个 Run 的封闭输入。

    三个字段分别来自主 Workflow 的 `archive-profile`、`confirm-premium-budget` 和
    `confirm-existing-coverage`。它们都是用户已确认或确定性 Handler 已核对的事实，
    子 Workflow 只能据此生成新 Candidate，不能接收任意主任务输入。没有这层强类型
    handoff，父 Mapper 可能漏传警告或把尚未确认的数据带进新的 Workflow Run。
    """

    archived_profile: PricingArchivedProfile
    budget_snapshot: PricingBudgetSnapshot
    existing_coverage_snapshot: PricingExistingCoverageSnapshot


def _map_pricing_subworkflow_input(
    context: SubworkflowInputMapperContext,
) -> SubworkflowInputMapperResult:
    """把主 Workflow 的三份固定依赖确定性映射为定价 Subworkflow 输入。

    字段来源是一一对应的：``archived_profile`` 只能来自 ``archive-profile``，
    ``budget_snapshot`` 只能来自 ``confirm-premium-budget``，
    ``existing_coverage_snapshot`` 只能来自 ``confirm-existing-coverage``。每份依赖先用
    自己的 Pydantic Model 完整复核，再由 ``CoveragePricingWorkflowInput`` 复核组合结果；
    Mapper 不概括、不补写、不重新推断任何客户事实，也完全不调用 LLM。

    这三个上游节点已经成功并经过用户确认后，本调用边才会就绪。因此缺少或损坏依赖是
    Workflow 接线/快照错误，不是用户尚未提供某个普通字段：函数应抛出异常，让 Engine 在
    真实 Subworkflow Step 上保存 ``WorkflowFailure``，不能错误地返回
    ``REQUEST_INPUT``，更不能回退到模型猜测缺失内容。
    """

    archived_output = context.dependency_outputs.get(_ARCHIVE_PROFILE_STEP)
    if archived_output is None:
        raise ValueError(f"pricing handoff requires {_ARCHIVE_PROFILE_STEP!r} output")
    budget_output = context.dependency_outputs.get(_PREMIUM_BUDGET_STEP)
    if budget_output is None:
        raise ValueError(f"pricing handoff requires {_PREMIUM_BUDGET_STEP!r} output")
    existing_output = context.dependency_outputs.get(_EXISTING_COVERAGE_STEP)
    if existing_output is None:
        raise ValueError(f"pricing handoff requires {_EXISTING_COVERAGE_STEP!r} output")

    child_input = CoveragePricingWorkflowInput(
        archived_profile=PricingArchivedProfile.model_validate(archived_output),
        budget_snapshot=PricingBudgetSnapshot.model_validate(budget_output),
        existing_coverage_snapshot=PricingExistingCoverageSnapshot.model_validate(
            existing_output
        ),
    ).model_dump(mode="json")
    return SubworkflowInputMapperResult(
        action=StepAgentAction.EXECUTE,
        child_input=child_input,
        decision_reason="已逐字段复制并校验三份已确认上游输出，形成定价 Subworkflow 输入。",
    )


class EmptySkillInput(_ClosedModel):
    """确定性直接节点使用的空 Tool 参数模型。"""


class ProfileDraftSkillInput(_ClosedModel):
    """LLM 根据最新 Review 意见生成的类型化顶层字段替换。

    初次展示必须返回空 ``profile_update.changes``；只有 ``iteration_feedback`` 存在时
    才可生成修改。
    Handler 会在上一版草稿上应用字段替换、重新校验完整 ``CustomerProfile``；Tool
    Schema 根本不暴露 ``customer_id`` 或 ``field_evidence``。变更只能对应用户在本轮
    ``iteration_feedback.instructions`` 中明确点名的字段；例如用户只修改年收入时，
    不得自动联动身故、伤残或其它保障目标，派生调整应留给后续保额分配阶段。这里不让
    LLM 直接提交整份 Profile，可以减少无关顶层字段被重新措辞、推断或丢失的风险。
    """

    profile_update: ProfileBusinessFieldsUpdate = Field(
        default_factory=ProfileBusinessFieldsUpdate,
        description=(
            "初次展示时 changes 必须为空；收到修改意见后只提交用户明确指定变化的"
            "顶层字段。嵌套字段变化要提交所属顶层字段的完整新值并保留其它内容。"
        ),
    )
    change_summary: str = Field(
        min_length=1,
        description="用中文说明本轮修改；初次展示填写“未修改，等待客户确认”。",
    )


class CoverageTier(StrEnum):
    """当前 V9 流程唯一生成和向下游传递的平衡档。

    V2 一次要求模型输出三个完整档次，实际 Provider 会在两万余字符处以
    `finish_reason=length` 截断 Tool arguments。V3 引入单平衡档，V4 至 V9 保持该分配
    契约，继续用 `CoverageTier` 关联保额、保费和最终报告，但只暴露 `BALANCED`，从
    Schema 根源阻止模型继续生成基础档或充分档。后续若重新引入多档，应先设计分步
    生成机制，不能只恢复枚举值。
    """

    BALANCED = "balanced"


class CoverageAdjustmentFactorKind(StrEnum):
    """方案调整因素是客户偏好还是可验证的客观情况。"""

    SUBJECTIVE = "subjective"
    OBJECTIVE = "objective"


class CoverageAllocationScope(StrEnum):
    """保额分配行属于具体成员还是家庭共同资金。"""

    MEMBER = "member"
    HOUSEHOLD = "household"


class CoverageAdjustmentFactor(_ClosedModel):
    """解释档案基线目标为何在本次方案中被保留或调整。

    `CoverageAdjustmentFactor` 会随逐维方案一起进入 Review 和最终报告，使客户能够
    看见收入负债、年龄健康等客观事实或保障偏好等主观选择产生了什么影响。一个维度
    可以只有真实存在的一类因素，也可以同时包含两类因素；`kind` 仍负责明确区分因素
    类型，禁止用无分类的自由文本代替审计信息。若没有该结构，Workflow Model 只需
    提交一个新金额，目标调整就会变成无法审计的静默改数。
    """

    kind: CoverageAdjustmentFactorKind = Field(
        description="因素类型：subjective 表示客户偏好，objective 表示客观资料。",
    )
    factor: str = Field(
        min_length=1,
        description="本次调整所依据的具体主观偏好或客观事实。",
    )
    impact: str = Field(
        min_length=1,
        description="说明该因素使目标上调、下调或保持不变，以及影响方向。",
    )


class CoverageAllocationLineDraft(_ClosedModel):
    """Workflow Model 提交的一条成员或家庭责任建议。

    V6 删除 `allocation_scope` 和 `allocated_existing_amount`：`member_id` 是否为空
    已经足以让 `_allocation_handler` 派生 member/household scope，已有保障又属于已
    确认的维度级客观事实，不应让模型重复分摊。该模型只保留目标、新增、责任和优先级
    等确实需要模型判断的内容。若继续让模型复制 scope、已有金额和派生缺口，同一事实
    会出现多份相互矛盾的表达，并重新引入大量相等硬校验。
    """

    line_id: str = Field(
        min_length=1,
        description="平衡档内唯一、并由后续保费步骤引用的分配行标识。",
    )
    dimension: CoverageDimension = Field(
        description="本行所属的八维保障维度。",
    )
    member_id: str | None = Field(
        default=None,
        description=(
            "可选的档案家庭成员 ID；填写时表示成员级责任，留空时表示家庭共同责任。"
            "所有八维都允许两种表达，未知 ID 仍会被 Handler 拒绝。"
        ),
    )
    insurance_type: str = Field(
        default="未说明险种",
        description="实现本行保障目标的保险类型或家庭资金配置类型。",
    )
    coverage_responsibility: str = Field(
        default="未说明保障责任",
        description="本行对应的具体保险责任或家庭资金用途。",
    )
    allocated_target_amount: Decimal = Field(
        ge=0,
        description="调整后维度目标分配到本行的金额，单位为人民币元。",
    )
    planned_new_amount: Decimal = Field(
        ge=0,
        description=(
            "本档计划新增的保障金额，单位为人民币元。超过维度缺口时继续生成方案，并"
            "由 Handler 写入 validation_warnings。"
        ),
    )
    purpose: str = Field(
        default="未说明配置目的",
        description="用客户能理解的语言说明本行保障要解决的风险或资金目标。",
    )
    allocation_reason: str = Field(
        default="未说明分配理由",
        description="说明为何把该金额分配给该成员、险种和责任。",
    )
    priority_order: int = Field(
        default=1,
        ge=1,
        description=(
            "建议优先级，较小值优先；允许并列或跳号，Handler 会按数值和 line_id 稳定排序。"
        ),
    )


class CoverageDimensionAllocationDraft(_ClosedModel):
    """Workflow Model 为某个维度提交的可选调整说明和分配行。

    V6 不再让模型同时填写 `adjusted_target_amount` 和各行目标；前者由
    `_allocation_handler` 对 `allocated_target_amount` 求和得到。`lines` 和
    `adjustment_factors` 都允许为空，缺失内容会补成空维度并生成警告。存在因素时，
    `CoverageAdjustmentFactorKind` 仍保证每项可分类、可审计。

    该模型与 `_allocation_handler` 配合形成“模型表达建议、程序计算结果”的边界。
    如果没有该分工，就必须继续依赖多组相等 Validator 才能决定哪一份金额是真相。
    """

    dimension: CoverageDimension
    adjustment_factors: list[CoverageAdjustmentFactor] = Field(
        default_factory=list,
        description=("可选的主观因素和/或客观因素；留空时方案继续并产生说明缺失警告。"),
    )
    adjustment_reason: str = Field(
        default="未说明调整理由",
        description="汇总说明档案基线目标为何被调整为本档目标。",
    )
    lines: list[CoverageAllocationLineDraft] = Field(
        default_factory=list,
        description="本档该维度的完整成员、险种和责任级分配行。",
    )

    @model_validator(mode="after")
    def validate_dimension_allocation(self) -> CoverageDimensionAllocationDraft:
        """只拒绝一条分配行声明了另一个维度的不可解释引用。

        因素、说明、分配行和目标合计都不再由本 Validator 强制完整；Handler 会计算
        目标并把业务缺失写入 `validation_warnings`。行自身若引用另一个维度，系统无法
        安全判断它应归到哪一维，因此仍属于必须拒绝的数据引用错误。
        """

        mismatched_lines = [
            line.line_id for line in self.lines if line.dimension is not self.dimension
        ]
        if mismatched_lines:
            raise ValueError(
                f"{self.dimension.value} contains lines with another dimension: "
                + ", ".join(mismatched_lines)
            )
        return self


class CoverageTierAllocationDraft(_ClosedModel):
    """Workflow Model 提交的一套平衡档保额建议。

    V6 允许 `dimensions` 缺少某些维度；`_allocation_handler` 会按
    `CoverageDimension` 枚举补成空结果并生成警告。模型不再提交
    `priority_sequence`，排序由 Handler 根据各行 `priority_order` 和 `line_id`
    确定性生成。相同维度或相同 `line_id` 会让引用对象无法唯一识别，因此仍拒绝。
    """

    tier: CoverageTier
    dimensions: list[CoverageDimensionAllocationDraft] = Field(
        default_factory=list,
        description="模型实际生成的保障维度；缺失维度由 Handler 补空并警告。",
    )
    estimated_new_annual_premium_min: Decimal = Field(
        default=Decimal("0"),
        ge=0,
        description="本档预计新增年度保费下界，单位为人民币元。",
    )
    estimated_new_annual_premium_max: Decimal = Field(
        default=Decimal("0"),
        ge=0,
        description="本档预计新增年度保费上界，单位为人民币元。",
    )
    adjustment_explanation: str = Field(
        default="未说明整体调整理由",
        description=("解释平衡档如何在保障目标、现有缺口和客户预算之间作出整体取舍。"),
    )

    @model_validator(mode="after")
    def validate_tier(self) -> CoverageTierAllocationDraft:
        """只校验唯一引用和数值区间，不再校验业务完整度。"""

        dimensions = [item.dimension for item in self.dimensions]
        if len(dimensions) != len(set(dimensions)):
            raise ValueError(
                f"tier {self.tier.value} must not repeat a coverage dimension"
            )
        line_ids = [
            line.line_id
            for dimension_allocation in self.dimensions
            for line in dimension_allocation.lines
        ]
        if len(line_ids) != len(set(line_ids)):
            raise ValueError(
                f"tier {self.tier.value} allocation line_id values must be unique"
            )
        if (
            self.estimated_new_annual_premium_min
            > self.estimated_new_annual_premium_max
        ):
            raise ValueError(
                f"tier {self.tier.value} estimated premium minimum must not exceed "
                "maximum"
            )
        return self


class CoverageAllocationDraft(_ClosedModel):
    """阶段 3 的 LLM Tool 输入，只包含模型需要作出的方案判断。

    `CoverageAllocationDraft` 与持久化的 `CoverageAllocationTable` 分离：前者由模型
    生成，后者由 `_allocation_handler` 注入档案基线、成员姓名、重点保障标记并计算
    全部派生金额。若让模型直接复制这些确定性事实，不仅 Tool 参数更长，也容易在长
    JSON 中出现姓名、缺口或档案金额漂移。
    """

    key_insured_member_ids: list[str] = Field(
        default_factory=list,
        description="本次方案优先保障的档案家庭成员 ID。",
    )
    tier_allocations: list[CoverageTierAllocationDraft] = Field(
        min_length=1,
        max_length=1,
        description="当前流程唯一的完整 balanced 平衡档保额方案。",
    )
    assumptions: list[str] = Field(
        default_factory=list,
        description="生成方案时使用、但仍需向客户展示的假设。",
    )
    missing_information_notes: list[str] = Field(
        default_factory=list,
        description="可能影响目标或产品选择、但当前档案尚未提供的信息。",
    )

    @model_validator(mode="after")
    def validate_draft(self) -> CoverageAllocationDraft:
        """校验唯一平衡档。

        行 ID 唯一性已由 `CoverageTierAllocationDraft` 校验；当前只有一个平衡档，
        不再在外层复制同一规则。
        """

        tiers = [allocation.tier for allocation in self.tier_allocations]
        if tiers != [CoverageTier.BALANCED]:
            raise ValueError("tier_allocations must contain exactly one balanced tier")
        return self


class CoverageAllocationLine(_ClosedModel):
    """Python 复核后持久化的一条成员或家庭级保额建议。

    行级只保留模型真正分配的目标和新增金额。已有保障、缺口、超额和剩余缺口统一在
    `CoverageDimensionAllocation` 维度级计算，避免在成员资料不完整时猜测家庭已有
    保障应归入哪一行。
    """

    line_id: str
    dimension: CoverageDimension
    allocation_scope: CoverageAllocationScope
    member_id: str | None
    member_name: str | None
    is_key_insured: bool
    insurance_type: str
    coverage_responsibility: str
    allocated_target_amount: Decimal
    planned_new_amount: Decimal
    purpose: str
    allocation_reason: str
    priority_order: int


class CoverageDimensionAllocation(_ClosedModel):
    """一档方案中某维度从档案基线到实际新增的完整可审计结果。"""

    dimension: CoverageDimension
    dimension_label: str
    measurement_basis: str
    baseline_profile_target_amount: Decimal
    adjusted_target_amount: Decimal
    target_adjustment_amount: Decimal
    profile_existing_amount: Decimal
    recognized_existing_amount: Decimal
    baseline_profile_gap_amount: Decimal
    adjusted_coverage_gap_amount: Decimal
    excess_existing_amount: Decimal
    planned_new_amount: Decimal
    planned_new_over_gap_amount: Decimal
    remaining_gap_amount: Decimal
    adjustment_factors: list[CoverageAdjustmentFactor]
    adjustment_reason: str
    lines: list[CoverageAllocationLine]


class CoverageTierAllocation(_ClosedModel):
    """确定性计算完成的一档八维完整保额方案。"""

    tier: CoverageTier
    dimensions: list[CoverageDimensionAllocation]
    estimated_new_annual_premium_min: Decimal
    estimated_new_annual_premium_max: Decimal
    estimated_budget_comparison_min: Decimal
    estimated_budget_comparison_max: Decimal
    estimated_within_budget_maximum: bool
    estimated_below_budget_minimum: bool
    estimated_over_budget_amount: Decimal
    overall_planned_new_amount: Decimal
    overall_remaining_gap_amount: Decimal
    adjustment_explanation: str


class CoverageAllocationTable(_ClosedModel):
    """阶段 3 的单平衡档持久化结果，供 Review、保费试算和最终报告共同使用。

    `tier_allocations` 从 V3 起恰好保存一套 `balanced` 方案及档案基线差异，V6
    开始允许该方案缺少模型未能生成的维度或成员责任，并以空维度和
    `validation_warnings` 明示，不再把“方案不够完整”当成数据损坏。
    `_premium_calculation_handler` 只能从该档解析 `line_id`，
    `_final_report_handler` 则原样汇总审计链路。字段仍保留列表形态，是为了减少本次
    最小修复对 Handler 和最终 JSON 的结构改动；这不表示当前允许多个档次。
    """

    key_insured_member_ids: list[str]
    tier_allocations: list[CoverageTierAllocation]
    existing_coverage_source: str
    existing_coverage_confirmation_reason: str
    assumptions: list[str] = Field(default_factory=list)
    missing_information_notes: list[str] = Field(default_factory=list)
    validation_warnings: list[str] = Field(default_factory=list)


class PingAnProductPremiumDraft(_ClosedModel):
    """Workflow Model 提交的一项中国平安产品与保费建议。

    这个 Model 是故意收窄后的 LLM 输入合同，只保留 Handler 无法可靠推导的产品事实：
    产品名称和类别、被保险人、保额分配行、首年/续期保费以及缴费和保障期限。成员姓名、
    方案档位、产品作用、定价依据和各种摘要由 `_premium_calculation_handler` 确定性
    生成，不再让模型重复填写。这样既减少 JSON 长度，也避免同一事实在多个层级出现。

    `insurer: Literal["中国平安"]` 仍然保留，因为它是本业务对模型输出的硬约束。产品
    覆盖不完整、引用无新增行或成员不匹配会成为警告，但未知成员或未知分配行仍因无法
    安全解释而失败。
    """

    insurer: Literal["中国平安"] = Field(
        description="固定填写中国平安；本节点不允许推荐其它保险公司。"
    )
    product_name: str = Field(
        min_length=1,
        description="具体中国平安产品名称，不要填写产品数量或泛化险种名称。",
    )
    product_category: str = Field(
        min_length=1,
        description="该产品的具体类别，例如定期寿险、医疗险或重疾险。",
    )
    insured_member_id: str = Field(
        min_length=1,
        description="被保险人 ID，必须逐字复制已确认客户档案中的成员 ID。",
    )
    allocation_line_ids: list[str] = Field(
        description="该产品对应的保额分配行 ID 列表，必须逐字复制 dependency_outputs。"
    )
    insured_amount: Decimal = Field(
        ge=0,
        description="该产品对应的保额或领取目标，单位为人民币元，不得为负数。",
    )
    first_year_premium: Decimal = Field(
        ge=0,
        description="首年预计保费，单位为人民币元，不得为负数。",
    )
    renewal_annual_premium: Decimal = Field(
        ge=0,
        description="续期年度预计保费，单位为人民币元，不得为负数。",
    )
    payment_term_years: int = Field(
        default=1,
        ge=1,
        description="缴费年限；不确定时可以使用 1，但不要填写 0 或负数。",
    )
    coverage_term: str = Field(
        min_length=1,
        description="保障期限，例如 20年、终身；这是客户审核产品时需要看到的事实。",
    )


class PingAnProductPremium(_ClosedModel):
    """Handler 注入真实成员姓名后的中国平安产品保费结果。

    该模型与 `PingAnProductPremiumDraft` 分离，防止 Workflow Model 重复填写档案已有的
    `insured_member_name`。若不分离 Draft 和结果，姓名文本差异会继续触发与保险方案
    本身无关的终态错误。
    """

    insurer: Literal["中国平安"]
    product_name: str
    product_category: str
    insured_member_id: str
    insured_member_name: str
    allocation_line_ids: list[str]
    insured_amount: Decimal
    first_year_premium: Decimal
    renewal_annual_premium: Decimal
    payment_term_years: int
    coverage_term: str
    product_role: str
    pricing_basis: str

    @property
    def estimated_total_premium(self) -> Decimal:
        """按首年加后续年度保费计算整个缴费期预计总保费。"""

        return self.first_year_premium + self.renewal_annual_premium * Decimal(
            self.payment_term_years - 1
        )


class PremiumPlanDraft(_ClosedModel):
    """LLM 生成的一档具体中国平安产品组合，合计和说明由 Handler 计算。

    当前只有一个固定的 `balanced` 档位，所以 `plan_label` 和 `tier` 不再让模型填写；
    `price_comparison_notes`、`long_term_affordability_analysis` 也由 Handler 根据产品、
    预算和已确认快照生成。`products` 允许为空，既可以表达已有保障已经满足本档目标的
    零新增方案，也允许模型暂时没有给出产品；Handler 会把覆盖不足写入
    `validation_warnings`，不会为了形式完整强迫模型虚构产品。
    """

    products: list[PingAnProductPremiumDraft] = Field(
        default_factory=list,
        description="本轮需要生成的中国平安产品列表；没有新增产品时提交空列表。",
    )


class PremiumCalculationDraft(_ClosedModel):
    """阶段 4 的唯一平衡档 Tool 参数。

    模型现在只提交 `plan.products`。档位、推荐理由、预算摘要、价格比较和长期负担说明
    都是服务端可以根据固定输入确定性计算的结果，不再出现在模型可见 Schema 中。这样
    `skill_input` 只有一条清晰路径，模型不会把同名说明字段放进 `plan` 或反复复制到
    外层。`plan` 仍保留对象层级，便于正式结果与阶段 4 的业务含义对应。
    """

    plan: PremiumPlanDraft = Field(
        default_factory=PremiumPlanDraft,
        description="唯一的 balanced 平衡档产品组合，只包含 products。",
    )


class PremiumPlanOption(_ClosedModel):
    """Python 复核合计后的单档保费试算结果。

    `within_customer_budget` 只表示没有突破最高预算；`below_customer_budget_minimum`
    单独表达低于计划投入下限。拆开两个状态后，低保费或零新增的可执行方案不会再被
    错误标记为预算外，同时客户仍能看见它低于原计划投入。
    """

    plan_label: str
    tier: CoverageTier
    products: list[PingAnProductPremium]
    first_year_premium: Decimal
    existing_annual_premium: Decimal
    new_annual_premium: Decimal
    budget_comparison_amount: Decimal
    total_payment_period_premium: Decimal
    premium_income_ratio_percent: Decimal | None
    within_customer_budget: bool
    below_customer_budget_minimum: bool
    over_budget_amount: Decimal
    price_comparison_notes: str
    long_term_affordability_analysis: str


class PremiumCalculationResult(_ClosedModel):
    """阶段 4 最终持久化的单平衡档价格与推荐结论。"""

    plan_option: PremiumPlanOption
    policies_missing_annual_premium: list[str]
    recommendation_reason: str
    budget_adjustment_summary: str
    validation_warnings: list[str] = Field(default_factory=list)


class CoveragePricingResult(_ClosedModel):
    """保额与保费 Subworkflow 的唯一正式结果。

    `allocation_table` 与 `premium_calculation` 必须作为一个整体被 Workflow
    Convergence 接受。主 Workflow 的理赔和最终报告只读取本对象，不再分别观察某一轮
    的两个内部步骤；若没有该结果边界，保额可能来自新 Run、保费却来自旧 Run。
    """

    allocation_table: CoverageAllocationTable
    premium_calculation: PremiumCalculationResult


class ClaimPaymentMode(StrEnum):
    """理赔金属于定额给付还是费用补偿。"""

    FIXED_BENEFIT = "fixed_benefit"
    EXPENSE_REIMBURSEMENT = "expense_reimbursement"


class ProductClaimExplanation(_ClosedModel):
    """模型已经提供的一项产品理赔说明。

    `product_name` 与 `insured_member_name` 用于关联产品，其它字段从 V6 起允许缺省。
    缺省不代表条款事实成立，只表示模型没有提供；`_claims_verification_handler` 会把
    缺少整项产品说明的情况写入 `validation_warnings`，最终报告必须展示这些警告。
    """

    product_name: str = Field(min_length=1)
    insured_member_name: str = Field(min_length=1)
    claimable_events: list[str] = Field(default_factory=list)
    estimated_claim_amount: str = Field(default="未说明预计理赔金额")
    payment_mode: ClaimPaymentMode | None = None
    waiting_period: str = Field(default="未说明等待期")
    deductible: str = Field(default="未说明免赔额")
    major_exclusions: list[str] = Field(default_factory=list)
    can_stack_with_other_policies: str = Field(default="未说明能否叠加赔付")
    required_claim_documents: list[str] = Field(default_factory=list)


class ClaimsVerificationDraft(_ClosedModel):
    """阶段 5 只允许模型填写的理赔判断草稿。

    V6 不再用必填文案阻止流程。`product_explanations` 可以只覆盖部分产品，
    `_claims_verification_handler` 会比较实际产品并把缺失或多余说明加入
    正式 `ClaimsVerification.validation_warnings`。警告字段不属于模型输入：它依赖
    已确认产品和服务端比较结果，若让模型填写再由 Handler 覆盖，同一个字段就会同时有
    两个所有者，Prompt 和 Schema 也会互相矛盾。
    """

    product_explanations: list[ProductClaimExplanation] = Field(default_factory=list)
    health_disclosure_risks: list[str] = Field(default_factory=list)
    possible_underwriting_outcomes: list[str] = Field(default_factory=list)
    manual_underwriting_items: list[str] = Field(default_factory=list)
    overall_risk_summary: str = Field(default="未说明整体理赔与核保风险")


class ClaimsVerification(ClaimsVerificationDraft):
    """Handler 规范化后的正式理赔结果，额外包含确定性校验警告。"""

    validation_warnings: list[str] = Field(default_factory=list)


class FinalPlanNarrative(_ClosedModel):
    """最终汇总步骤由 LLM 生成的可选客户说明。

    结构化档案、保额、保费、理赔与警告由 `_final_report_handler` 原样汇总，不依赖这些
    文案字段才能继续。V6 为缺失文案提供明确默认值，避免模型少写一段说明就让已经完成
    的结构化方案终态失败。
    """

    executive_summary: str = Field(default="未说明方案摘要")
    family_risk_and_allocation_summary: str = Field(default="未说明家庭风险与分配")
    product_and_budget_summary: str = Field(default="未说明产品与预算")
    claims_summary: str = Field(default="未说明理赔事项")
    profile_target_sync_suggestion: str = Field(
        default="未说明是否建议同步档案目标",
        description=(
            "说明是否建议客户另行发起档案更新以同步本次调整后目标；本工作流不得直接"
            "写回这些目标。"
        ),
    )
    implementation_steps: list[str] = Field(default_factory=list)


class LoadedProfileOutput(_ClosedModel):
    """档案读取成功后供 Review 和并发合并共同使用的正式快照。"""

    lookup_status: Literal["found"]
    customer_id: str = Field(min_length=1)
    profile_version: int = Field(ge=1)
    profile: CustomerProfile
    stored_profile: CustomerProfile


class ProfileDraftOutput(_ClosedModel):
    """每轮档案 Review 实际评价的完整草稿 Candidate。"""

    customer_id: str = Field(min_length=1)
    base_profile_version: int = Field(ge=1)
    profile: CustomerProfile
    change_summary: str = Field(min_length=1)


class CoverageAllocationOutput(_ClosedModel):
    """保额分配节点写入依赖输出的稳定外壳。"""

    allocation_table: CoverageAllocationTable


class PremiumCalculationOutput(_ClosedModel):
    """保费试算节点写入依赖输出的稳定外壳。"""

    premium_calculation: PremiumCalculationResult


class ClaimsVerificationOutput(_ClosedModel):
    """理赔说明节点写入依赖输出的稳定外壳。"""

    claims_verification: ClaimsVerification


class FinalPlanReportOutput(_ClosedModel):
    """主 Workflow 对外提交的完整保险方案结果。

    该 Model 不让 Handler 用任意字典拼接最终结果。若上游字段改名、漏传或把错误轮次的
    子结果接进来，``SkillRegistry`` 会在 Candidate 提交前拒绝；否则任务可能表面标记
    完成，消费者直到读取某个深层字段时才发现结果损坏。
    """

    customer_id: str = Field(min_length=1)
    profile_version: int = Field(ge=1)
    narrative: FinalPlanNarrative
    confirmed_profile: CustomerProfile
    premium_budget: AnnualPremiumBudget
    confirmed_existing_coverage: PricingExistingCoverage
    allocation_table: CoverageAllocationTable
    premium_calculation: PremiumCalculationResult
    claims_verification: ClaimsVerification
    validation_warnings: list[str] = Field(default_factory=list)


def _dependency_output(
    context: SkillExecutionContext,
    step_id: str,
) -> dict[str, Any]:
    """读取一个必需的直接依赖输出，并在定义接线错误时立即失败。"""

    output = context.dependency_outputs.get(step_id)
    if output is None:
        raise ValueError(
            f"workflow step {context.step.id!r} requires dependency {step_id!r}"
        )
    return output


def _existing_annual_premium_summary(
    profile: CustomerProfile,
    context: SkillExecutionContext,
) -> tuple[Decimal, list[str]]:
    """汇总测算日有效保单的已知年度保费，并列出金额未知的保单。

    预算步骤和具体产品保费步骤必须调用同一个函数，否则一个步骤可能按有效保单计算，
    另一个步骤却把失效保单也计入，最终出现“保额阶段未超预算、产品阶段又超预算”的
    口径漂移。年度保费未知时不会被臆测为某个金额，返回的保单 ID 供结果和报告显式
    提示资料不完整。
    """

    effective_policies = profile.effective_policies(context.task.created_at.date())
    known_total = sum(
        (
            policy.annual_premium
            for policy in effective_policies
            if policy.annual_premium is not None
        ),
        Decimal("0"),
    )
    missing_policy_ids = sorted(
        policy.id for policy in effective_policies if policy.annual_premium is None
    )
    return known_total, missing_policy_ids


def _profile_existing_coverage_amounts(
    coverage_needs: CoverageNeeds,
) -> ExistingCoverageAmounts:
    """从已确认档案提取八维已有保障，避免各 Handler 手工拼装时漏项。"""

    by_dimension = coverage_needs.by_dimension()
    return ExistingCoverageAmounts(
        disease=by_dimension[CoverageDimension.DISEASE].existing_amount,
        medical=by_dimension[CoverageDimension.MEDICAL].existing_amount,
        disability=by_dimension[CoverageDimension.DISABILITY].existing_amount,
        long_term_care=by_dimension[CoverageDimension.LONG_TERM_CARE].existing_amount,
        death=by_dimension[CoverageDimension.DEATH].existing_amount,
        wealth_management=by_dimension[
            CoverageDimension.WEALTH_MANAGEMENT
        ].existing_amount,
        retirement_savings=by_dimension[
            CoverageDimension.RETIREMENT_SAVINGS
        ].existing_amount,
        legacy_reserve=by_dimension[CoverageDimension.LEGACY_RESERVE].existing_amount,
    )


def _profile_business_data(profile: CustomerProfile) -> dict[str, Any]:
    """返回排除自动 Evidence Map 后的客户业务字段，用于差异比较。"""

    return profile.model_dump(
        mode="json",
        exclude={"field_evidence"},
    )


def _profile_review_prompt(
    profile: CustomerProfile,
    *,
    change_summary: str,
) -> str:
    """把档案完整打印成客户可查看的 JSON，并要求接受或提出修改。"""

    rendered = json.dumps(
        profile.model_dump(mode="json"),
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
    )
    return (
        "请核对以下客户档案。若内容正确，请选择 accept；若需要修改，请选择 revise，"
        "并在 instructions 中明确说明要修改的字段和值。\n\n"
        f"本轮变更摘要：{change_summary}\n\n"
        f"客户档案：\n{rendered}"
    )


def _profile_review_request(context: EvaluationContext) -> ReviewRequest:
    """从档案 Node 的 Candidate 构造第一阶段人工审核请求。

    `HumanEvaluator` 只能读取 `EvaluationContext.candidate`，不能依赖 Handler 的局部
    变量。这样每次恢复、重新展示或多轮修改都以已经持久化的 Candidate 为唯一事实源；
    如果仍由 `_profile_draft_handler` 直接返回 `ReviewRequest`，运行时就无法统一记录
    Evaluator、Candidate revision 和 Loop iteration，也无法阻止旧页面回答新候选。
    """

    profile = CustomerProfile.model_validate(context.candidate["profile"])
    change_summary = str(context.candidate.get("change_summary") or "未说明本轮变更")
    return ReviewRequest(
        prompt=_profile_review_prompt(profile, change_summary=change_summary),
        risk=(
            "选择 accept 后，下一步骤会把本草稿与真实客户档案做版本校验；"
            "版本一致时直接归档，版本变化时展示合并后的候选档案并要求再次确认，"
            "绝不静默覆盖其他请求已经写入的内容。"
        ),
        candidate_revision=context.candidate_revision,
    )


def _apply_profile_business_update(
    profile: CustomerProfile,
    update: ProfileBusinessFieldsUpdate,
) -> CustomerProfile:
    """把类型化顶层字段替换应用到完整档案并重新执行领域校验。

    ``ProfileBusinessFieldsUpdate`` 已从 Schema 中排除了身份和审计字段。本函数仍不原地
    修改 ``profile``，而是基于完整 JSON 副本逐项替换，再重新构造
    ``CustomerProfile``。这样成员、保单、教育计划和父母支持计划之间的引用约束会在
    每轮 Review 中重新验证；若直接 ``model_copy(update=...)``，Pydantic 不会保证所有
    跨字段 Validator 再次运行。
    """

    profile_data = profile.model_dump(mode="json")
    for change in update.changes:
        change_data = change.model_dump(mode="json")
        profile_data[change.field] = change_data["value"]
    candidate = CustomerProfile.model_validate(profile_data)
    if candidate.customer_id != profile.customer_id:
        raise ValueError("customer_id is immutable during profile review")
    if candidate.coverage_needs is None:
        raise ValueError("profile review cannot remove coverage_needs")
    return candidate


def _rebase_profile_candidate(
    *,
    original: CustomerProfile,
    desired: CustomerProfile,
    latest: CustomerProfile,
) -> CustomerProfile:
    """把已接受草稿相对原始档案的字段变化叠加到最新数据库快照。

    这里按顶层领域字段做三方重建，不直接写库。即使并发请求和本草稿修改了同一字段，
    合并候选也必须先完整展示给用户，再由 ``ProfileConflictResolution`` 确认；因此
    本函数只负责形成可审阅候选，不宣称自动解决业务冲突。
    """

    original_data = original.model_dump(mode="json")
    desired_data = desired.model_dump(mode="json")
    rebased_data = latest.model_dump(mode="json")
    for field_name in type(desired).model_fields:
        if field_name in {"customer_id", "field_evidence"}:
            continue
        if original_data.get(field_name) != desired_data.get(field_name):
            rebased_data[field_name] = desired_data[field_name]
    candidate = CustomerProfile.model_validate(rebased_data)
    if candidate.customer_id != latest.customer_id:
        raise ValueError("customer_id is immutable during profile rebase")
    return candidate


def _profile_conflict_input_result(
    *,
    original: CustomerProfile,
    desired: CustomerProfile,
    latest: CustomerProfile,
    latest_version: int,
) -> SkillExecutionResult:
    """展示并发合并候选，并等待用户对最新版本作结构化确认。"""

    candidate = _rebase_profile_candidate(
        original=original,
        desired=desired,
        latest=latest,
    )
    prompt = _profile_review_prompt(
        candidate,
        change_summary=(
            "检测到客户档案在确认期间被其它请求更新；以下内容已把本任务接受的修改"
            "叠加到最新档案，请重新核对"
        ),
    )
    return SkillNeedsInput(
        # `continuation_state` 只保存恢复同一 iteration 所需的服务端中间状态，不会进入
        # TaskInstance.output_data，也不会被下游当成正式结果。用户回答后 Engine 会把
        # 它恢复到当前 StepExecution.output，供 `_archive_profile_handler` 继续三方合并。
        continuation_state={
            "customer_id": candidate.customer_id,
            "profile_version": latest_version,
            "profile": candidate.model_dump(mode="json"),
            # `merge_base_profile` 不进入最终报告，只为同一个 `archive-profile` 再次
            # 执行时保存用户实际看过的三方合并基线。如果确认期间数据库又变化，
            # Handler 会把用户对这版候选的修改继续叠加到新快照并再次展示；若只保存
            # candidate 而丢失 base，就无法区分候选中的任务变更和当时已有的数据库事实。
            "merge_base_profile": latest.model_dump(mode="json"),
            "updated": False,
            "concurrent_change_detected": True,
        },
        requests=(
            InputRequest(
                path="/profile_conflict_resolution",
                prompt=(
                    f"{prompt}\n\n确认无误时，请提交 "
                    '{"profile_conflict_resolution": {'
                    f'"reviewed_profile_version": {latest_version}, '
                    '"profile_update": {"changes": []}, '
                    '"change_summary": "接受最新合并档案"}}。'
                    "如仍需修改，请只把用户明确指定的顶层字段及其完整类型化新值放入 "
                    "profile_update.changes；不得自动联动或推导其它档案字段。"
                ),
                reason=(
                    "数据库版本已变化，旧 expected_version 不能写入；必须基于最新版本"
                    "再次取得用户确认。"
                ),
            ),
        ),
    )


def _apply_profile_conflict_resolution(
    *,
    original: CustomerProfile,
    desired: CustomerProfile,
    latest: CustomerProfile,
    resolution: ProfileConflictResolution,
) -> CustomerProfile:
    """把用户针对最新版本确认的增量应用到三方合并候选。

    `_rebase_profile_candidate()` 负责把任务草稿相对 `original` 的顶层字段变化叠加到
    `latest`，`ProfileConflictResolution.profile_update` 则表达用户看过合并候选后仍
    要求的类型化修正。二者必须按这个顺序配合：若先把修改应用到旧草稿，再做顶层合并，
    最新正式档案中与本任务无关的字段可能被旧对象覆盖；若完全忽略修改，用户在冲突 Review
    中提出的修正又不会进入最终归档。

    本函数只构造并校验候选，不写数据库。`_archive_profile_handler()` 会在确认版本仍
    匹配时使用乐观锁归档；没有该分层，候选计算和外部效果台账会混在一起，难以保证
    再次并发时仍能安全返回新的 `InputRequest`。
    """

    candidate = _rebase_profile_candidate(
        original=original,
        desired=desired,
        latest=latest,
    )
    resolved = _apply_profile_business_update(candidate, resolution.profile_update)
    if resolved.customer_id != latest.customer_id:
        raise ValueError("customer_id is immutable during profile conflict resolution")
    if resolved.coverage_needs is None:
        raise ValueError("profile conflict resolution cannot remove coverage_needs")
    return resolved


def _load_profile_handler(
    profiles: CustomerProfileStore,
):
    """创建只读真实客户档案、并处理八维缺失的直接 Handler。

    客户编码已由 Service 层在创建 Task 前收集和校验。本 Handler 只核对任务身份没有
    漂移，不再询问或后绑定主体；否则同一个 Task 的早期步骤和后续步骤可能读取不同客户。
    """

    async def handler(context: SkillExecutionContext) -> SkillExecutionResult:
        customer_id = str(context.input_data.get("customer_id") or "").strip()
        task_subject_id = str(context.task.subject_id or "").strip()
        if not customer_id or not task_subject_id:
            raise ValueError(
                "insurance plan task requires customer_id and subject_id at creation"
            )
        if customer_id != task_subject_id:
            raise ValueError(
                "insurance plan task customer_id does not match task subject_id"
            )

        found = await profiles.read_profile(
            owner_id=context.task.owner_id,
            customer_id=customer_id,
        )
        if found is None:
            # TargetPolicy 与 ``InsuranceService.start_plan_recommendation()`` 已在创建前
            # 两次核对档案。若执行到这里仍消失，说明发生了并发删除或存储异常；同一
            # Task 不能再通过 Input 换客户，只能明确失败并由用户为正确主体重新启动。
            raise ValueError(
                "bound customer profile disappeared after insurance plan task creation"
            )

        profile = found.profile
        if profile.customer_id != customer_id:
            raise ValueError(
                "loaded customer profile does not match insurance plan task subject"
            )
        profile_version = found.version
        # ``stored_profile`` 保留本次读取到的真实数据库基线。若 coverage_needs 需要从
        # 任务输入补入，下面的 ``profile`` 会成为待确认候选；并发三方合并仍必须知道
        # 哪些字段相对于真实基线发生过变化，不能把补入值误当成数据库原值。
        stored_profile = profile.model_copy(deep=True)
        if profile.coverage_needs is None:
            supplied_needs = context.input_data.get("coverage_needs")
            if supplied_needs is None:
                return SkillNeedsInput(
                    requests=(
                        InputRequest(
                            path="/coverage_needs",
                            prompt=(
                                "该客户档案尚未填写八维保障需求。请一次性补齐疾病保障、"
                                "医疗保障、伤残保障、护理保障、身故保障、财富管理、"
                                "养老储蓄和传承储备；每项均需提供现有保障、目标保障、"
                                "保障缺口（人民币元）及计量口径。"
                            ),
                            reason=(
                                "coverage_needs 为空时不能进入保额分配；补充内容会先进入"
                                "档案草稿，待阶段 1 确认后才写入真实档案。"
                            ),
                        ),
                    ),
                )
            profile = profile.model_copy(
                update={"coverage_needs": CoverageNeeds.model_validate(supplied_needs)},
                deep=True,
            )

        return SkillCandidate(
            output={
                "lookup_status": "found",
                "customer_id": customer_id,
                "profile_version": profile_version,
                "profile": profile.model_dump(mode="json"),
                "stored_profile": stored_profile.model_dump(mode="json"),
            },
        )

    return handler


def _profile_draft_handler(
    context: SkillExecutionContext,
) -> SkillExecutionResult:
    """应用受限 Patch，生成只存在于任务快照中的档案候选版本。"""

    loaded = _dependency_output(context, _LOAD_PROFILE_STEP)
    if loaded.get("lookup_status") != "found":
        raise ValueError("customer profile is not ready for review")
    base_profile = CustomerProfile.model_validate(loaded["profile"])

    feedback = context.iteration_feedback
    if feedback is not None and feedback.previous_candidate.get("profile") is not None:
        # 每轮修改以上一次展示的候选为基线，避免第二次 revise 丢失第一次调整。
        base_profile = CustomerProfile.model_validate(
            feedback.previous_candidate["profile"]
        )

    prepared = ProfileDraftSkillInput.model_validate(context.prepared_input)
    profile_update = (
        prepared.profile_update
        if feedback is not None
        else ProfileBusinessFieldsUpdate()
    )
    candidate = _apply_profile_business_update(base_profile, profile_update)
    if candidate.customer_id != loaded["customer_id"]:
        raise ValueError("customer_id is immutable during profile review")
    if candidate.coverage_needs is None:
        raise ValueError("profile review cannot remove coverage_needs")

    change_summary = (
        prepared.change_summary if feedback is not None else "未修改，等待客户确认"
    )
    output = {
        "customer_id": candidate.customer_id,
        "base_profile_version": loaded["profile_version"],
        "profile": candidate.model_dump(mode="json"),
        "change_summary": change_summary,
    }
    # 档案审核由 Node Convergence 的 HumanEvaluator 统一创建 ReviewRequest。Handler
    # 只提交 Candidate，避免生产结果的代码同时决定“谁来评价”和“下一轮如何执行”。
    return SkillCandidate(output=output)


def _archive_profile_handler(
    profiles: CustomerProfileStore,
):
    """创建在 Review 接受后归档档案并恢复并发冲突的写入 Handler。

    `review-profile-draft` 保存用户接受的任务内候选，`load-customer-profile` 保存候选
    所基于的真实档案快照，本 Handler 使用两者完成乐观锁写入。正常情况下只产生一次
    revision；若正式档案在 Review 期间变化，则通过 `_profile_conflict_input_result()`
    展示顶层三方合并候选，等待 `ProfileConflictResolution` 后再尝试写入。

    如果没有这一恢复层，任何其它请求——包括独立档案服务的并发更新——都会把任务
    直接推进终态 `FAILED`；如果反过来删除版本校验，旧草稿又会覆盖并发写入。本 Handler
    因此同时依赖 Review、乐观锁和 effect ledger：Review 决定业务内容，乐观锁保护最新
    数据，effect ledger 防止写库成功但任务提交失败后重复增加档案 revision。
    """

    async def handler(context: SkillExecutionContext) -> SkillExecutionResult:
        loaded = _dependency_output(context, _LOAD_PROFILE_STEP)
        draft = _dependency_output(context, _PROFILE_DRAFT_STEP)
        original = CustomerProfile.model_validate(loaded["stored_profile"])
        draft_candidate = CustomerProfile.model_validate(draft["profile"])
        draft_base_version = int(draft["base_profile_version"])

        raw_resolution = context.input_data.get("profile_conflict_resolution")
        resolution = (
            ProfileConflictResolution.model_validate(raw_resolution)
            if raw_resolution is not None
            else None
        )

        # `archive-profile` 因 InputRequest 再次执行时，`StepExecution.output` 保留上一轮
        # 展示的合并候选和对应数据库基线。先把用户针对上一候选提交的 Patch 应用进去，
        # 可以在确认期间数据库再次变化时继续携带用户已经表达的修改，再基于新快照重新
        # 展示；若每次都回到最初 draft，用户刚确认的冲突修正会静默丢失。
        continuation_state = context.task.steps[context.step.id].output
        previous_version = continuation_state.get("profile_version")
        has_previous_conflict = (
            continuation_state.get("concurrent_change_detected") is True
            and continuation_state.get("merge_base_profile") is not None
            and continuation_state.get("profile") is not None
        )
        if has_previous_conflict:
            merge_original = CustomerProfile.model_validate(
                continuation_state["merge_base_profile"]
            )
            merge_desired = CustomerProfile.model_validate(
                continuation_state["profile"]
            )
            if (
                resolution is not None
                and resolution.reviewed_profile_version == previous_version
            ):
                merge_desired = _apply_profile_conflict_resolution(
                    original=merge_original,
                    desired=merge_desired,
                    latest=merge_original,
                    resolution=resolution,
                )
        else:
            merge_original = original
            merge_desired = draft_candidate

        found = await profiles.read_profile(
            owner_id=context.task.owner_id,
            customer_id=draft_candidate.customer_id,
        )
        if found is None:
            raise KeyError(f"customer profile not found: {draft_candidate.customer_id}")
        current = found.profile
        current_version = found.version
        accepted = draft_candidate
        expected_version = draft_base_version
        accepted_business = _profile_business_data(accepted)
        current_business = _profile_business_data(current)

        # 如果进程在数据库写入成功、任务结果提交前中断，重入时档案可能已经等于接受
        # 草稿。此时直接复用当前版本，不能再递增一次客户档案 revision。
        # 已经展示过冲突候选时不能走这个捷径：用户可能在
        # `ProfileConflictResolution.profile_update` 中对候选增加修正，必须先消费该确认。
        if current_business == accepted_business and not has_previous_conflict:
            return SkillCandidate(
                output={
                    "customer_id": current.customer_id,
                    "profile_version": current_version,
                    "profile": current.model_dump(mode="json"),
                    "updated": current_version != draft_base_version,
                }
            )
        if current_version != draft_base_version:
            if (
                resolution is None
                or resolution.reviewed_profile_version != current_version
                or previous_version != current_version
            ):
                # 没有确认、确认针对旧版本，或任务没有保存该版本实际展示过的候选时，
                # 都不能猜测用户已经接受当前快照。使用上一轮 merge_original /
                # merge_desired 继续做顶层三方合并，并把新版本完整展示给用户。
                return _profile_conflict_input_result(
                    original=merge_original,
                    desired=merge_desired,
                    latest=current,
                    latest_version=current_version,
                )
            accepted = merge_desired
            expected_version = current_version
            accepted_business = _profile_business_data(accepted)
            if accepted_business == current_business:
                # 并发合并候选经用户确认后可能与最新档案完全一致，此时目标状态已经
                # 达成，不应为了留下本任务痕迹再制造一个内容相同的新 revision。
                return SkillCandidate(
                    output={
                        "customer_id": current.customer_id,
                        "profile_version": current_version,
                        "profile": current.model_dump(mode="json"),
                        "updated": current_version != draft_base_version,
                    }
                )

        if accepted_business == current_business:
            return SkillCandidate(
                output={
                    "customer_id": current.customer_id,
                    "profile_version": current_version,
                    "profile": current.model_dump(mode="json"),
                    "updated": False,
                }
            )

        if context.effect_ledger is None:
            raise RuntimeError("archive profile step requires an effect ledger")
        fingerprint_payload = json.dumps(
            accepted_business,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        fingerprint = sha256(fingerprint_payload.encode("utf-8")).hexdigest()
        effect = await context.effect_ledger.begin_effect(
            "archive-customer-profile",
            request_fingerprint=fingerprint,
        )
        if effect.status is ExternalEffectStatus.SUCCEEDED and effect.result:
            return SkillCandidate(output=effect.result)

        try:
            update_result = await profiles.update_profile(
                owner_id=context.task.owner_id,
                customer_id=accepted.customer_id,
                expected_version=expected_version,
                profile=accepted,
                # 用户已经在 Review 中明确接受本草稿，或在冲突 InputRequest 中重新
                # 确认合并候选，因此这里按明确事实归档，不再创建第二个主体记忆候选。
                source=MemoryUpdateSource.USER_EXPLICIT,
                reason=(
                    resolution.change_summary
                    if current_version != draft_base_version and resolution is not None
                    else "insurance plan recommendation profile review accepted"
                ),
                context=CustomerProfileWriteContext(
                    owner_id=context.task.owner_id,
                    purpose=CustomerProfileWritePurpose.WORKFLOW_REVIEW_COMMIT,
                    thread_id=context.task.thread_id,
                    task_id=context.task.id,
                ),
            )
        except MemoryConflictError:
            # 从 `profiles.read_profile()` 到原子 `profiles.update_profile()` 之间仍存在
            # 极小的 CAS 竞争
            # 窗口。CAS 失败可以确定本次档案写入没有发生，因此重新读取并再次展示候选，
            # 而不是把可恢复并发升级成终态失败。effect ledger 中保留的是同一个逻辑
            # “归档客户档案”意图；后续成功仍使用相同幂等效果记录。
            latest_found = await profiles.read_profile(
                owner_id=context.task.owner_id,
                customer_id=accepted.customer_id,
            )
            if latest_found is None:
                raise KeyError(
                    f"customer profile not found: {accepted.customer_id}"
                ) from None
            latest = latest_found.profile
            latest_version = latest_found.version
            if _profile_business_data(latest) == accepted_business:
                result = {
                    "customer_id": latest.customer_id,
                    "profile_version": latest_version,
                    "profile": latest.model_dump(mode="json"),
                    "updated": True,
                }
                await context.effect_ledger.mark_succeeded(
                    "archive-customer-profile",
                    external_reference=str(latest_version),
                    result=result,
                )
                return SkillCandidate(output=result)
            return _profile_conflict_input_result(
                original=current,
                desired=accepted,
                latest=latest,
                latest_version=latest_version,
            )
        updated = update_result.profile
        updated_version = update_result.version
        result = {
            "customer_id": updated.customer_id,
            "profile_version": updated_version,
            "profile": updated.model_dump(mode="json"),
            "updated": True,
        }
        await context.effect_ledger.mark_succeeded(
            "archive-customer-profile",
            external_reference=str(updated_version),
            result=result,
        )
        return SkillCandidate(output=result)

    return handler


def _premium_budget_handler(
    context: SkillExecutionContext,
) -> SkillExecutionResult:
    """读取年度预算，并把已有保费超限转换为可审阅警告。

    `AnnualPremiumBudget.includes_existing_policy_premiums` 决定最高预算约束是否需要把
    已有保费一起计算。V5 以前在已有保费高于上限时暂停；V6 仍如实计算超限金额，但
    通过 `validation_warnings` 把决定交给客户 Review，不再把“预算不理想”当作数据
    无法解释。没有该警告，后续阶段可能把超限方案展示成预算内；继续使用 InputRequest
    硬暂停，又会让客户无法先看到完整方案再作取舍。
    """

    raw_budget = context.input_data.get("premium_budget")
    if raw_budget is None:
        return SkillNeedsInput(
            requests=(
                InputRequest(
                    path="/premium_budget",
                    prompt=(
                        "请输入客户能长期接受的年度保费区间（人民币元），并说明该区间"
                        "是否已经包含现有保单的年度保费。"
                    ),
                    reason="保额分配和产品组合必须受客户可持续缴费能力约束。",
                ),
            )
        )
    budget = AnnualPremiumBudget.model_validate(raw_budget)
    archived = _dependency_output(context, _ARCHIVE_PROFILE_STEP)
    profile = CustomerProfile.model_validate(archived["profile"])
    existing_annual_premium, missing_policy_ids = _existing_annual_premium_summary(
        profile, context
    )
    validation_warnings: list[str] = []
    if (
        budget.includes_existing_policy_premiums
        and existing_annual_premium > budget.maximum_amount
    ):
        validation_warnings.append(
            "预算包含已有保单保费，但测算日有效保单的已知年度保费 "
            f"{existing_annual_premium} 元已经超过最高预算 "
            f"{budget.maximum_amount} 元；即使本次不新增产品也会超出预算。"
        )
    if missing_policy_ids:
        validation_warnings.append(
            "以下有效保单缺少年度保费，当前预算比较没有计入这些未知金额："
            + "、".join(missing_policy_ids)
        )
    return SkillCandidate(
        output={
            "budget_status": (
                "confirmed_with_warnings" if validation_warnings else "confirmed"
            ),
            "premium_budget": budget.model_dump(mode="json"),
            "known_existing_annual_premium": existing_annual_premium,
            "policies_missing_annual_premium": missing_policy_ids,
            "validation_warnings": validation_warnings,
        }
    )


def _existing_coverage_handler(
    context: SkillExecutionContext,
) -> SkillExecutionResult:
    """形成以已 Review 档案为默认值的八维已有保障快照。

    档案中的八维已有金额已经过客户 Review，但有效保单是另一组客观资料。该 Handler
    只对责任无歧义的 `PolicyCategory.CRITICAL_ILLNESS`、`PolicyCategory.MEDICAL`
    和 `PolicyCategory.LIFE_TERM` 做金额汇总；其它类别可能同时服务多个维度，不能
    由系统猜测或重复计入。V6 发现档案与保单合计不同、责任类别有歧义、保额缺失或
    保单列表未知时，不再暂停任务，而是继续使用已经过 Review 的档案家庭总额，并把
    差异写入 `validation_warnings`。客户主动提交 `ExistingCoverageConfirmation`
    时仍以确认值覆盖本次任务，不写回正式档案。

    输出只属于当前 Task，不写回 `CustomerProfile`。`_allocation_handler` 从 V6 起
    直接在维度级读取这里的家庭总额，Workflow Model 不再复制或分摊已有保障。若没有
    这一分工，放宽成员资料后模型仍会被迫猜测每笔已有保障属于哪一分配行。
    """

    archived = _dependency_output(context, _ARCHIVE_PROFILE_STEP)
    profile = CustomerProfile.model_validate(archived["profile"])
    if profile.coverage_needs is None:
        raise ValueError("coverage_needs must be complete before coverage confirmation")

    profile_amounts = _profile_existing_coverage_amounts(profile.coverage_needs)
    confirmation_raw = context.input_data.get("existing_coverage_confirmation")
    confirmation = (
        ExistingCoverageConfirmation.model_validate(confirmation_raw)
        if confirmation_raw is not None
        else None
    )

    issue_notes: list[str] = []
    comparison_notes: list[str] = []
    derived_member_amounts = {
        member.id: {dimension: Decimal("0") for dimension in _MEMBER_BOUND_DIMENSIONS}
        for member in profile.members
    }
    effective_policies = profile.effective_policies(context.task.created_at.date())
    if profile.policies is None:
        issue_notes.append(
            "档案中的保单列表仍为未知，无法确认八维已有保障是否覆盖全部有效保单。"
        )
    else:
        direct_category_dimensions = {
            PolicyCategory.CRITICAL_ILLNESS: CoverageDimension.DISEASE,
            PolicyCategory.MEDICAL: CoverageDimension.MEDICAL,
            PolicyCategory.LIFE_TERM: CoverageDimension.DEATH,
        }
        ambiguous_categories = {
            PolicyCategory.ACCIDENT,
            PolicyCategory.LIFE_WHOLE,
            PolicyCategory.ANNUITY,
            PolicyCategory.INCREMENTAL_LIFE,
        }
        derived_amounts = {
            CoverageDimension.DISEASE: Decimal("0"),
            CoverageDimension.MEDICAL: Decimal("0"),
            CoverageDimension.DEATH: Decimal("0"),
        }
        for policy in effective_policies:
            if policy.category in ambiguous_categories:
                issue_notes.append(
                    f"有效保单 {policy.id} 的类别 {policy.category.value} 可能服务多个保障"
                    "维度，不能仅凭保单类别自动分摊。"
                )
                continue
            dimension = direct_category_dimensions.get(policy.category)
            if dimension is None:
                continue
            if policy.sum_assured is None:
                issue_notes.append(
                    f"有效保单 {policy.id} 缺少 sum_assured，无法核对 "
                    f"{dimension.value} 已有保障。"
                )
                continue
            derived_amounts[dimension] += policy.sum_assured
            derived_member_amounts[policy.insured_member_id][dimension] += (
                policy.sum_assured
            )

        profile_by_dimension = profile_amounts.by_dimension()
        for dimension, policy_amount in derived_amounts.items():
            profile_amount = profile_by_dimension[dimension]
            difference = policy_amount - profile_amount
            comparison_notes.append(
                f"{dimension.value}: 档案已有={profile_amount}，无歧义有效保单合计="
                f"{policy_amount}，差额={difference}"
            )
            if policy_amount != profile_amount:
                issue_notes.append(
                    f"{dimension.value} 档案已有金额 {profile_amount} 与无歧义有效保单"
                    f"合计 {policy_amount} 不一致，差额为 {difference}。"
                )
        for dimension in (
            CoverageDimension.DISABILITY,
            CoverageDimension.LONG_TERM_CARE,
        ):
            profile_amount = profile_by_dimension[dimension]
            if profile_amount > 0:
                issue_notes.append(
                    f"{dimension.value} 档案已有金额为 {profile_amount}，但当前保单模型"
                    "没有可无歧义定位到成员的对应类别，需要确认具体成员归属。"
                )

    # `issue_notes` 已经是对档案与保单资料的客观比较结果。V6 把它们原样带到后续
    # Review，不再转换成 InputRequest；这样客户可以先看到完整方案，再决定是否提交
    # `ExistingCoverageConfirmation` 修正本次任务口径。
    validation_warnings = list(issue_notes)

    if confirmation is not None:
        resolved_amounts = confirmation.amounts
        confirmed_member_ids = {
            amount.member_id for amount in confirmation.member_amounts
        }
        unknown_member_ids = confirmed_member_ids - set(derived_member_amounts)
        if unknown_member_ids:
            raise ValueError(
                "existing coverage confirmation references unknown family members: "
                + ", ".join(sorted(unknown_member_ids))
            )
        resolved_member_amounts = list(confirmation.member_amounts)
        confirmed_member_totals = {
            dimension: sum(
                (
                    amount.by_dimension()[dimension]
                    for amount in resolved_member_amounts
                ),
                Decimal("0"),
            )
            for dimension in _MEMBER_BOUND_DIMENSIONS
        }
        confirmed_family_totals = resolved_amounts.by_dimension()
        for dimension, member_total in confirmed_member_totals.items():
            family_total = confirmed_family_totals[dimension]
            if member_total != family_total:
                validation_warnings.append(
                    f"{dimension.value} 已确认的逐成员已有保障合计为 {member_total} 元，"
                    f"家庭总额为 {family_total} 元；差额 "
                    f"{member_total - family_total} 元未强制分摊到成员。"
                )
        source = "user_confirmed_for_current_plan"
        comparison_notes.append(
            "客户已提交 ExistingCoverageConfirmation；本次 Task 使用确认值，未写回档案。"
        )
        confirmation_reason = confirmation.confirmation_reason
    else:
        resolved_amounts = profile_amounts
        # 只输出能从无歧义有效保单推导出非零金额的成员记录。缺失成员不再补全五个
        # 零值字段，因为 V6 已把 `member_amounts` 定义为可选参考资料；强行补零会让
        # 下游误以为系统已经确认该成员确实没有已有保障。
        resolved_member_amounts = []
        for member in profile.members:
            member_amounts = derived_member_amounts[member.id]
            if not any(amount > 0 for amount in member_amounts.values()):
                continue
            resolved_member_amounts.append(
                ExistingMemberCoverageAmounts(
                    member_id=member.id,
                    disease=member_amounts[CoverageDimension.DISEASE],
                    medical=member_amounts[CoverageDimension.MEDICAL],
                    disability=member_amounts[CoverageDimension.DISABILITY],
                    long_term_care=member_amounts[CoverageDimension.LONG_TERM_CARE],
                    death=member_amounts[CoverageDimension.DEATH],
                )
            )
        source = "reviewed_profile"
        confirmation_reason = (
            "默认使用已通过档案 Review 的家庭已有保障金额；保单核对差异保存在 "
            "validation_warnings。"
        )

    return SkillCandidate(
        output={
            "coverage_status": (
                "confirmed_with_warnings" if validation_warnings else "confirmed"
            ),
            "existing_coverage": {
                "amounts": resolved_amounts.model_dump(mode="json"),
                "member_amounts": [
                    amount.model_dump(mode="json") for amount in resolved_member_amounts
                ],
                "source": source,
                "confirmation_reason": confirmation_reason,
                "comparison_notes": comparison_notes,
                "validation_warnings": validation_warnings,
            },
        }
    )


def _allocation_handler(
    context: SkillExecutionContext,
) -> SkillExecutionResult:
    """把模型建议转换为可审阅的维度级保额分配结果。

    V6 的 `_allocation_handler` 只对无法安全解释的引用失败：成员 ID 和重点成员 ID
    必须存在，核心 ID 不得重复。维度缺失、说明缺失、成员未覆盖、计划新增超过缺口和
    预计预算超限都进入 `validation_warnings`。

    档案目标只作基线；`adjusted_target_amount` 由各行
    `allocated_target_amount` 求和。已有保障只在维度级读取
    `ExistingCoverageAmounts`，不再猜测到具体成员或责任行。该分工使 Model 负责方案
    判断，Handler 负责可重复计算；若把这些派生字段重新交给 Model，就必须恢复多组
    相等校验并再次造成合法方案终态失败。
    """

    pricing_input = CoveragePricingWorkflowInput.model_validate(context.input_data)
    # 这里读取的是主 Workflow 已确认后交接的不可变快照，不重新读取客户档案或预算。
    # 每个 Workflow Run 因此只改变模型生成的方案，不会让外部数据变化混进质量迭代。
    profile = pricing_input.archived_profile.profile
    if profile.coverage_needs is None:
        raise ValueError("coverage_needs must be complete before allocation")
    budget_output = pricing_input.budget_snapshot.model_dump(mode="json")
    budget = pricing_input.budget_snapshot.premium_budget
    existing_snapshot = pricing_input.existing_coverage_snapshot.existing_coverage
    existing_amounts = existing_snapshot.amounts
    draft = CoverageAllocationDraft.model_validate(context.prepared_input)

    validation_warnings: list[str] = []
    for source_warnings in (
        budget_output.get("validation_warnings", []),
        existing_snapshot.validation_warnings,
    ):
        if isinstance(source_warnings, list):
            validation_warnings.extend(str(item) for item in source_warnings)

    members_by_id = {member.id: member for member in profile.members}
    if len(draft.key_insured_member_ids) != len(set(draft.key_insured_member_ids)):
        raise ValueError("key_insured_member_ids must not contain duplicates")
    unknown_key_members = set(draft.key_insured_member_ids) - set(members_by_id)
    if unknown_key_members:
        raise ValueError(
            "key insured list references unknown family members: "
            + ", ".join(sorted(unknown_key_members))
        )

    needs_by_dimension = profile.coverage_needs.by_dimension()
    existing_by_dimension = existing_amounts.by_dimension()
    tier_draft = draft.tier_allocations[0]
    dimension_drafts = {
        allocation.dimension: allocation for allocation in tier_draft.dimensions
    }
    if (
        not tier_draft.adjustment_explanation.strip()
        or tier_draft.adjustment_explanation == "未说明整体调整理由"
    ):
        validation_warnings.append("平衡档没有提供具体的整体 adjustment_explanation。")
    existing_annual_premium = Decimal(
        str(budget_output.get("known_existing_annual_premium", "0"))
    )
    dimension_results: list[CoverageDimensionAllocation] = []
    tier_member_ids: set[str] = set()

    for dimension in CoverageDimension:
        needs = needs_by_dimension[dimension]
        dimension_draft = dimension_drafts.get(dimension)
        if dimension_draft is None:
            validation_warnings.append(
                f"平衡档没有生成 {dimension.value} 维度，系统已补为空方案。"
            )
            draft_lines: list[CoverageAllocationLineDraft] = []
            adjustment_factors: list[CoverageAdjustmentFactor] = []
            adjustment_reason = "未说明调整理由"
        else:
            draft_lines = dimension_draft.lines
            adjustment_factors = dimension_draft.adjustment_factors
            adjustment_reason = (
                dimension_draft.adjustment_reason.strip() or "未说明调整理由"
            )
            if not draft_lines:
                validation_warnings.append(
                    f"平衡档的 {dimension.value} 维度没有分配行，系统按空方案继续。"
                )
            if not adjustment_factors:
                validation_warnings.append(
                    f"平衡档的 {dimension.value} 维度没有 adjustment_factors。"
                )
            if adjustment_reason == "未说明调整理由":
                validation_warnings.append(
                    f"平衡档的 {dimension.value} 维度没有具体 adjustment_reason。"
                )

        line_results: list[CoverageAllocationLine] = []
        for line in draft_lines:
            # 这些说明字段影响方案可读性，但不影响金额与引用能否安全计算。V6 不再用
            # `min_length` 迫使 Workflow Model 编造内容；命中默认值时保留分配行并给出
            # 精确警告，客户可在 Review 中决定是否补充。
            missing_line_descriptions = [
                field_label
                for field_label, field_value, default_value in (
                    ("insurance_type", line.insurance_type, "未说明险种"),
                    (
                        "coverage_responsibility",
                        line.coverage_responsibility,
                        "未说明保障责任",
                    ),
                    ("purpose", line.purpose, "未说明配置目的"),
                    ("allocation_reason", line.allocation_reason, "未说明分配理由"),
                )
                if not field_value.strip() or field_value == default_value
            ]
            if missing_line_descriptions:
                validation_warnings.append(
                    f"分配行 {line.line_id} 缺少说明字段："
                    + "、".join(missing_line_descriptions)
                    + "。"
                )
            member_name: str | None = None
            is_key_insured = False
            allocation_scope = CoverageAllocationScope.HOUSEHOLD
            if line.member_id is not None:
                member = members_by_id.get(line.member_id)
                if member is None:
                    raise ValueError(
                        f"balanced/{dimension.value} line {line.line_id!r} references "
                        f"unknown family member {line.member_id!r}"
                    )
                allocation_scope = CoverageAllocationScope.MEMBER
                member_name = member.name
                is_key_insured = member.id in draft.key_insured_member_ids
                tier_member_ids.add(member.id)
            line_results.append(
                CoverageAllocationLine(
                    line_id=line.line_id,
                    dimension=line.dimension,
                    allocation_scope=allocation_scope,
                    member_id=line.member_id,
                    member_name=member_name,
                    is_key_insured=is_key_insured,
                    insurance_type=line.insurance_type,
                    coverage_responsibility=line.coverage_responsibility,
                    allocated_target_amount=line.allocated_target_amount,
                    planned_new_amount=line.planned_new_amount,
                    purpose=line.purpose,
                    allocation_reason=line.allocation_reason,
                    priority_order=line.priority_order,
                )
            )
        line_results.sort(key=lambda item: (item.priority_order, item.line_id))

        adjusted_target = sum(
            (line.allocated_target_amount for line in line_results),
            Decimal("0"),
        )
        recognized_existing = existing_by_dimension[dimension]
        adjusted_gap = max(
            adjusted_target - recognized_existing,
            Decimal("0"),
        )
        excess_existing = max(
            recognized_existing - adjusted_target,
            Decimal("0"),
        )
        planned_new = sum(
            (line.planned_new_amount for line in line_results),
            Decimal("0"),
        )
        planned_new_over_gap = max(
            planned_new - adjusted_gap,
            Decimal("0"),
        )
        remaining_gap = max(
            adjusted_gap - planned_new,
            Decimal("0"),
        )
        if planned_new_over_gap > 0:
            validation_warnings.append(
                f"平衡档 {dimension.value} 计划新增 {planned_new} 元，超过按维度计算的"
                f"缺口 {adjusted_gap} 元，超出 {planned_new_over_gap} 元。"
            )

        dimension_results.append(
            CoverageDimensionAllocation(
                dimension=dimension,
                dimension_label=_DIMENSION_LABELS[dimension],
                measurement_basis=needs.measurement_basis,
                baseline_profile_target_amount=needs.target_amount,
                adjusted_target_amount=adjusted_target,
                target_adjustment_amount=adjusted_target - needs.target_amount,
                profile_existing_amount=needs.existing_amount,
                recognized_existing_amount=recognized_existing,
                baseline_profile_gap_amount=needs.gap_amount,
                adjusted_coverage_gap_amount=adjusted_gap,
                excess_existing_amount=excess_existing,
                planned_new_amount=planned_new,
                planned_new_over_gap_amount=planned_new_over_gap,
                remaining_gap_amount=remaining_gap,
                adjustment_factors=adjustment_factors,
                adjustment_reason=adjustment_reason,
                lines=line_results,
            )
        )

    uncovered_member_ids = set(members_by_id) - tier_member_ids
    if uncovered_member_ids:
        uncovered_names = [
            members_by_id[member_id].name for member_id in sorted(uncovered_member_ids)
        ]
        validation_warnings.append(
            "以下家庭成员没有成员级保障责任："
            + "、".join(uncovered_names)
            + "。家庭级责任不计入成员覆盖。"
        )
    uncovered_key_ids = set(draft.key_insured_member_ids) - tier_member_ids
    if uncovered_key_ids:
        uncovered_key_names = [
            members_by_id[member_id].name for member_id in sorted(uncovered_key_ids)
        ]
        validation_warnings.append(
            "以下重点保障成员没有成员级责任："
            + "、".join(uncovered_key_names)
            + "。该偏差不再阻止方案进入 Review。"
        )

    estimated_budget_comparison_min = (
        tier_draft.estimated_new_annual_premium_min + existing_annual_premium
        if budget.includes_existing_policy_premiums
        else tier_draft.estimated_new_annual_premium_min
    )
    estimated_budget_comparison_max = (
        tier_draft.estimated_new_annual_premium_max + existing_annual_premium
        if budget.includes_existing_policy_premiums
        else tier_draft.estimated_new_annual_premium_max
    )
    estimated_within_maximum = estimated_budget_comparison_max <= budget.maximum_amount
    estimated_over_budget = max(
        estimated_budget_comparison_max - budget.maximum_amount,
        Decimal("0"),
    )
    if estimated_over_budget > 0:
        validation_warnings.append(
            "平衡档预计预算比较上界 "
            f"{estimated_budget_comparison_max} 元超过客户最高预算 "
            f"{budget.maximum_amount} 元，超出 {estimated_over_budget} 元。"
        )

    tier_result = CoverageTierAllocation(
        tier=CoverageTier.BALANCED,
        dimensions=dimension_results,
        estimated_new_annual_premium_min=tier_draft.estimated_new_annual_premium_min,
        estimated_new_annual_premium_max=tier_draft.estimated_new_annual_premium_max,
        estimated_budget_comparison_min=estimated_budget_comparison_min,
        estimated_budget_comparison_max=estimated_budget_comparison_max,
        estimated_within_budget_maximum=estimated_within_maximum,
        estimated_below_budget_minimum=(
            estimated_budget_comparison_max < budget.minimum_amount
        ),
        estimated_over_budget_amount=estimated_over_budget,
        # 八个维度计量口径不同，以下整体金额只用于展示计划规模和剩余缺口，不能解释成
        # 同一次事故可合并领取的单一赔付金额。
        overall_planned_new_amount=sum(
            (allocation.planned_new_amount for allocation in dimension_results),
            Decimal("0"),
        ),
        overall_remaining_gap_amount=sum(
            (allocation.remaining_gap_amount for allocation in dimension_results),
            Decimal("0"),
        ),
        adjustment_explanation=(
            tier_draft.adjustment_explanation.strip() or "未说明整体调整理由"
        ),
    )
    # 上游可能对同一客观问题重复生成说明，稳定去重可减少 Review 噪声，同时不改变
    # 首次出现顺序，便于审计问题是在哪个阶段产生的。
    validation_warnings = list(dict.fromkeys(validation_warnings))
    table = CoverageAllocationTable(
        key_insured_member_ids=draft.key_insured_member_ids,
        tier_allocations=[tier_result],
        existing_coverage_source=existing_snapshot.source,
        existing_coverage_confirmation_reason=existing_snapshot.confirmation_reason,
        assumptions=draft.assumptions,
        missing_information_notes=draft.missing_information_notes,
        validation_warnings=validation_warnings,
    )
    # 保额分配的人工审核由 Node Convergence 执行。Handler 只产生结构化 Candidate；
    # HumanEvaluator 会从同一 Candidate 重建完整摘要，因此审核展示与正式候选不会分叉。
    return SkillCandidate(output={"allocation_table": table.model_dump(mode="json")})


def _allocation_review_request(context: EvaluationContext) -> ReviewRequest:
    """从保额分配 Candidate 构造第三阶段人工审核请求。

    原流程在 `_allocation_handler` 中一边生产结果一边决定是否等待 Review。Node
    Convergence 把两件事拆开后，本函数仍按原来的字段顺序展示预算、警告和八维摘要，
    但审核身份、轮次和下一轮反馈由通用 Loop 运行时负责。若省略本函数而只让 UI 展示
    Candidate 原始 JSON，客户会失去原有的核对重点和风险说明。
    """

    table = CoverageAllocationTable.model_validate(
        context.candidate["allocation_table"]
    )
    tier = table.tier_allocations[0]
    review_summary = {
        "tier": tier.tier.value,
        "estimated_budget_comparison": [
            tier.estimated_budget_comparison_min,
            tier.estimated_budget_comparison_max,
        ],
        "within_maximum": tier.estimated_within_budget_maximum,
        "below_minimum": tier.estimated_below_budget_minimum,
        "over_budget_amount": tier.estimated_over_budget_amount,
        "validation_warnings": table.validation_warnings,
        "dimensions": [
            {
                "dimension": dimension.dimension.value,
                "baseline_target": dimension.baseline_profile_target_amount,
                "adjusted_target": dimension.adjusted_target_amount,
                "target_adjustment": dimension.target_adjustment_amount,
                "recognized_existing": dimension.recognized_existing_amount,
                "planned_new": dimension.planned_new_amount,
                "planned_new_over_gap": dimension.planned_new_over_gap_amount,
                "remaining_gap": dimension.remaining_gap_amount,
                "excess_existing": dimension.excess_existing_amount,
            }
            for dimension in tier.dimensions
        ],
    }
    return ReviewRequest(
        prompt=(
            "平衡档保额分配表已经生成。业务偏差不会再直接终止任务，请重点核对"
            " validation_warnings、各维度基线目标、程序汇总的调整后目标、维度级"
            "已有保障、成员或家庭责任、计划新增、未补足缺口和预算状态。若认可"
            "请选择 accept；如需修改请选择 revise，并说明要调整的维度、成员、"
            "险种、金额或优先级。\n\n调整、预算与警告摘要：\n"
            + json.dumps(
                review_summary,
                ensure_ascii=False,
                indent=2,
                default=str,
            )
        ),
        risk=(
            "本阶段只调整任务内方案，不写入客户档案或提交投保；接受前应核对"
            " validation_warnings。"
        ),
        candidate_revision=context.candidate_revision,
    )


def _markdown_table_cell(value: Any) -> str:
    """把业务值转换成不会破坏 Markdown 表格结构的单元格文本。

    阶段 4 的产品名称、责任说明和配置作用来自 Workflow Model，内容中可能包含竖线或
    换行。`_premium_review_prompt` 会把这些结构化字段放入持久化
    `ReviewRequest.prompt`；如果不在统一入口转义，一个产品说明就可能意外拆成两列或
    多行，Lead Agent 随后即使完整展示 prompt，客户看到的产品与金额仍会错位。

    本函数只处理展示字符，不改写 `PremiumCalculationResult` 中的原值，也不承担 HTML
    清洗或业务校验。结构化结果继续由 Pydantic Model 和 Handler 负责。
    """

    return str(value).replace("|", "\\|").replace("\r\n", "<br>").replace("\n", "<br>")


def _format_cny_amount(amount: Decimal) -> str:
    """以千分位格式展示人民币金额，并去掉没有业务意义的尾随小数零。"""

    formatted = f"{amount:,.2f}"
    return formatted.rstrip("0").rstrip(".") + " 元"


def _premium_review_prompt(
    *,
    option: PremiumPlanOption,
    profile: CustomerProfile,
    tier_lines: dict[str, CoverageAllocationLine],
    budget: AnnualPremiumBudget,
    validation_warnings: list[str],
) -> str:
    """从规范化结果生成阶段 4 客户必须完整审阅的产品方案 Markdown。

    `PremiumCalculationResult` 是阶段 4 的结构化权威结果，而 Workflow Convergence 的
    HumanEvaluator 通过本函数生成 `ReviewRequest.prompt`。本函数把客户当前必须看到的
    `option.products` 编入该 prompt，使具体产品、被保险人、保额与保费和正式 Candidate
    使用同一事实源。若缺少这一步，Lead Agent 只能自行概括，容易省略产品名称或把
    不同 Run 的数据混在一起。

    产品按 `profile.members` 的档案顺序分组；同一成员内保留 Handler 规范化后的产品
    顺序。保障覆盖不是根据“阶段 3 是否存在八个维度”推断，而是使用每个产品真实的
    `allocation_line_ids` 与计划新增分配行求交集。展示为“部分匹配”或“未匹配”时只
    复述 V6 已有的业务警告，不新增 `ValueError`，因此不会提高流程复杂度。
    """

    product_names_by_line_id: dict[str, list[str]] = {}
    for product in option.products:
        for line_id in product.allocation_line_ids:
            names = product_names_by_line_id.setdefault(line_id, [])
            if product.product_name not in names:
                names.append(product.product_name)

    sections = [
        "## 📋 平衡档产品方案总览",
        "",
        "> 以下具体产品组合来自阶段 4 的结构化保费试算结果。必须逐项完整展示，"
        "不得只展示产品数量、保费合计或八维概括。",
        "",
    ]

    products_by_member_id: dict[str, list[PingAnProductPremium]] = {
        member.id: [] for member in profile.members
    }
    for product in option.products:
        # `_premium_calculation_handler` 已在构造 `PingAnProductPremium` 前拒绝未知
        # `insured_member_id`。这里使用 `setdefault` 只是保持展示辅助函数的局部稳健性，
        # 不能把未知成员变成新的合法业务路径。
        products_by_member_id.setdefault(product.insured_member_id, []).append(product)

    if not option.products:
        sections.extend(
            [
                "本方案没有生成新增中国平安产品。",
                "",
            ]
        )
    else:
        for member in profile.members:
            member_products = products_by_member_id.get(member.id, [])
            if not member_products:
                continue
            sections.extend(
                [
                    f"### {member.name}的产品组合",
                    "",
                    "| 序号 | 中国平安具体产品 | 产品类别 | 对应保障维度/责任 | "
                    "保额或领取目标 | 首年保费 | 续期年保费 | 缴费/保障期 | 配置作用 |",
                    "|:---:|---|---|---|---:|---:|---:|---|---|",
                ]
            )
            for index, product in enumerate(member_products, start=1):
                responsibility_descriptions = list(
                    dict.fromkeys(
                        (
                            f"{_DIMENSION_LABELS[tier_lines[line_id].dimension]} / "
                            f"{tier_lines[line_id].coverage_responsibility}"
                        )
                        for line_id in product.allocation_line_ids
                        if line_id in tier_lines
                    )
                )
                responsibility_text = (
                    "；".join(responsibility_descriptions)
                    if responsibility_descriptions
                    else "未关联保额分配责任"
                )
                term_text = (
                    f"{product.payment_term_years}年交 / {product.coverage_term}"
                )
                cells = (
                    index,
                    product.product_name,
                    product.product_category,
                    responsibility_text,
                    _format_cny_amount(product.insured_amount),
                    _format_cny_amount(product.first_year_premium),
                    _format_cny_amount(product.renewal_annual_premium),
                    term_text,
                    product.product_role,
                )
                sections.append(
                    "| "
                    + " | ".join(_markdown_table_cell(cell) for cell in cells)
                    + " |"
                )
            sections.append("")

    sections.extend(
        [
            "### 产品对计划新增责任的覆盖情况",
            "",
            "| 保障维度 | 计划新增责任数 | 已匹配责任数 | 覆盖状态 | 对应具体产品 |",
            "|---|---:|---:|:---:|---|",
        ]
    )
    lines_by_dimension: dict[CoverageDimension, list[CoverageAllocationLine]] = {
        dimension: [] for dimension in CoverageDimension
    }
    for line in tier_lines.values():
        lines_by_dimension[line.dimension].append(line)
    for dimension in CoverageDimension:
        planned_lines = [
            line
            for line in lines_by_dimension[dimension]
            if line.planned_new_amount > 0
        ]
        planned_line_ids = {line.line_id for line in planned_lines}
        matched_line_ids = planned_line_ids & set(product_names_by_line_id)
        if not planned_line_ids:
            coverage_status = "无需新增产品"
        elif matched_line_ids == planned_line_ids:
            coverage_status = "已匹配"
        elif matched_line_ids:
            coverage_status = "部分匹配"
        else:
            coverage_status = "未匹配"
        matched_product_names = list(
            dict.fromkeys(
                product_name
                for line in planned_lines
                for product_name in product_names_by_line_id.get(line.line_id, [])
            )
        )
        coverage_cells = (
            _DIMENSION_LABELS[dimension],
            len(planned_line_ids),
            len(matched_line_ids),
            coverage_status,
            "、".join(matched_product_names) if matched_product_names else "—",
        )
        sections.append(
            "| "
            + " | ".join(_markdown_table_cell(cell) for cell in coverage_cells)
            + " |"
        )

    total_known_annual_premium = (
        option.new_annual_premium + option.existing_annual_premium
    )
    if option.over_budget_amount > 0:
        budget_status = f"超过最高预算 {_format_cny_amount(option.over_budget_amount)}"
    elif option.below_customer_budget_minimum:
        budget_status = "低于预算区间下限"
    else:
        budget_status = "在预算区间内"
    budget_basis = (
        "包含现有保单年保费"
        if budget.includes_existing_policy_premiums
        else "不包含现有保单年保费"
    )
    sections.extend(
        [
            "",
            "### 保费汇总",
            "",
            "| 项目 | 金额或状态 |",
            "|---|---:|",
            f"| 新购产品首年保费合计 | {_format_cny_amount(option.first_year_premium)} |",
            f"| 新购产品续期年保费合计 | {_format_cny_amount(option.new_annual_premium)} |",
            f"| 现有保单已知年保费 | {_format_cny_amount(option.existing_annual_premium)} |",
            f"| 家庭已知续期年保费合计 | {_format_cny_amount(total_known_annual_premium)} |",
            f"| 预算比较金额（{budget_basis}） | "
            f"{_format_cny_amount(option.budget_comparison_amount)} |",
            f"| 客户预算区间 | {_format_cny_amount(budget.minimum_amount)} ～ "
            f"{_format_cny_amount(budget.maximum_amount)} |",
            f"| 产品数量 | {len(option.products)} 款 |",
            f"| 预算状态 | {budget_status} |",
            "",
            "### ⚠️ 提示信息",
            "",
        ]
    )
    if validation_warnings:
        sections.extend(
            f"- {_markdown_table_cell(warning)}" for warning in validation_warnings
        )
    else:
        sections.append("- 当前没有 validation_warnings。")

    sections.extend(
        [
            "",
            "**请问这份具体产品组合和保费试算是否满意？**",
            "",
            "- 接受（accept）：接受本产品组合并继续后续理赔说明。",
            "- 修改（revise）：说明希望调整的成员、险种、保额、产品或预算目标；"
            "系统会新建一轮并重新执行阶段 3 保额分配与阶段 4 保费试算。",
        ]
    )
    return "\n".join(sections)


def _premium_calculation_handler(
    context: SkillExecutionContext,
) -> SkillExecutionResult:
    """注入真实成员姓名，并计算中国平安单方案的保费和警告。

    未知成员或未知 `line_id` 无法安全解释，仍会失败；重复引用、没有新增金额的引用、
    成员不匹配、覆盖不完整和预算超限只进入 `validation_warnings`。产品品牌约束由
    `PingAnProductPremiumDraft.insurer: Literal["中国平安"]` 在进入 Handler 前硬性
    校验。

    `PingAnProductPremiumDraft` 与 `PingAnProductPremium` 的分离让姓名成为档案派生
    事实，而不是模型输入。没有这层转换，姓名标点或写法差异会再次把可审阅方案变成
    终态错误。当前 Handler 还负责生成产品作用、定价依据、档位、价格比较和预算摘要，
    因为这些内容都能从已经校验的产品、分配行和固定快照得到；如果继续让模型填写，
    会扩大 Tool JSON，并产生多个字段所有者。
    """

    pricing_input = CoveragePricingWorkflowInput.model_validate(context.input_data)
    budget_output = pricing_input.budget_snapshot.model_dump(mode="json")
    allocation_output = _dependency_output(context, _ALLOCATION_STEP)
    profile = pricing_input.archived_profile.profile
    budget = pricing_input.budget_snapshot.premium_budget
    allocation = CoverageAllocationTable.model_validate(
        allocation_output["allocation_table"]
    )
    draft = PremiumCalculationDraft.model_validate(context.prepared_input)
    # 预算步骤已经按主任务的测算日固定了现有保费口径。新 Workflow Run 直接复用该
    # 快照，避免跨过午夜或外部档案变化后，同一轮保额与保费使用不同测算基线。
    existing_annual_premium = (
        pricing_input.budget_snapshot.known_existing_annual_premium
    )
    missing_policy_ids = list(
        pricing_input.budget_snapshot.policies_missing_annual_premium
    )
    members_by_id = {member.id: member for member in profile.members}
    tier_allocation = allocation.tier_allocations[0]
    tier_lines = {
        line.line_id: line
        for dimension_allocation in tier_allocation.dimensions
        for line in dimension_allocation.lines
    }
    planned_line_ids = {
        line_id for line_id, line in tier_lines.items() if line.planned_new_amount > 0
    }
    validation_warnings = list(allocation.validation_warnings)
    for source_warnings in (budget_output.get("validation_warnings", []),):
        if isinstance(source_warnings, list):
            validation_warnings.extend(str(item) for item in source_warnings)

    plan = draft.plan
    referenced_line_ids: set[str] = set()
    products: list[PingAnProductPremium] = []
    for product_index, product in enumerate(plan.products):
        member = members_by_id.get(product.insured_member_id)
        if member is None:
            allowed_member_ids = tuple(sorted(members_by_id))
            raise WorkflowHandlerExecutionError(
                f"平衡档第 {product_index + 1} 项产品 {product.product_name!r} 引用了"
                f"客户档案中不存在的被保险人 ID {product.insured_member_id!r}。",
                reason_code="unknown_insured_member_reference",
                issues=(
                    WorkflowExecutionIssue(
                        reason_code="unknown_insured_member_reference",
                        path=(
                            "$.skill_input.plan.products"
                            f"[{product_index}].insured_member_id"
                        ),
                        message=(
                            f"产品 {product.product_name!r} 的 insured_member_id "
                            f"{product.insured_member_id!r} 不在已确认客户档案中。"
                        ),
                        actual_values=(product.insured_member_id,),
                        allowed_values=allowed_member_ids,
                        suggestion=(
                            "重新生成本产品时，insured_member_id 必须从 allowed_values "
                            "中选择；不要猜测、缩写或改写成员 ID。"
                        ),
                    ),
                ),
            )
        # 重复 line_id 不会改变集合语义，但会扩大 JSON 并误导审计，因此稳定去重并警告。
        unique_line_ids = list(dict.fromkeys(product.allocation_line_ids))
        if len(unique_line_ids) != len(product.allocation_line_ids):
            validation_warnings.append(
                f"产品 {product.product_name} 重复引用了 allocation_line_ids，系统已去重。"
            )
        product_line_ids = set(unique_line_ids)
        unknown_line_ids = product_line_ids - set(tier_lines)
        if unknown_line_ids:
            invalid_line_ids = tuple(sorted(unknown_line_ids))
            allowed_line_ids = tuple(sorted(tier_lines))
            raise WorkflowHandlerExecutionError(
                f"平衡档第 {product_index + 1} 项产品 {product.product_name!r} 引用了"
                "不存在的保额分配行：" + "、".join(invalid_line_ids) + "。",
                reason_code="unknown_allocation_line_reference",
                issues=(
                    WorkflowExecutionIssue(
                        reason_code="unknown_allocation_line_reference",
                        path=(
                            "$.skill_input.plan.products"
                            f"[{product_index}].allocation_line_ids"
                        ),
                        message=(
                            f"产品 {product.product_name!r} 的 allocation_line_ids "
                            "包含当前保额分配表中不存在的 ID。"
                        ),
                        actual_values=invalid_line_ids,
                        allowed_values=allowed_line_ids,
                        suggestion=(
                            "重新生成本产品时，只能逐字复用 allowed_values 中的 line_id；"
                            "不要自行拼接、缩写或根据维度名称猜测 line_id。"
                        ),
                    ),
                ),
            )
        non_planned_line_ids = product_line_ids - planned_line_ids
        if non_planned_line_ids:
            validation_warnings.append(
                f"产品 {product.product_name} 引用了没有计划新增金额的分配行："
                + "、".join(sorted(non_planned_line_ids))
            )
        if not product_line_ids:
            validation_warnings.append(
                f"产品 {product.product_name} 没有关联任何保额分配行。"
            )
        bound_member_ids = {
            tier_lines[line_id].member_id
            for line_id in product_line_ids
            if tier_lines[line_id].member_id is not None
        }
        if bound_member_ids and bound_member_ids != {product.insured_member_id}:
            validation_warnings.append(
                f"产品 {product.product_name} 的被保险人 {member.name} 与成员级分配行 "
                f"{sorted(bound_member_ids)} 不完全一致。"
            )
        if product.insured_amount == 0:
            validation_warnings.append(
                f"产品 {product.product_name} 的 insured_amount 为 0。"
            )
        # 产品作用和定价依据不是模型必须生成的事实。它们由已校验的分配行、产品名称
        # 和本次保费字段确定性生成，避免模型再为同一产品重复编写两段长说明。
        responsibility_texts = list(
            dict.fromkeys(
                tier_lines[line_id].coverage_responsibility
                for line_id in unique_line_ids
                if line_id in tier_lines
                and tier_lines[line_id].coverage_responsibility.strip()
            )
        )
        product_role = (
            "覆盖" + "、".join(responsibility_texts)
            if responsibility_texts
            else "补充客户保障缺口"
        )
        pricing_basis = (
            "依据已确认档案、保额分配行、保障期限及模型提交的首年/续期保费计算；"
            "总额和预算状态由 Handler 汇总。"
        )
        referenced_line_ids.update(product_line_ids)
        products.append(
            PingAnProductPremium(
                insurer=product.insurer,
                product_name=product.product_name,
                product_category=product.product_category,
                insured_member_id=member.id,
                insured_member_name=member.name,
                allocation_line_ids=unique_line_ids,
                insured_amount=product.insured_amount,
                first_year_premium=product.first_year_premium,
                renewal_annual_premium=product.renewal_annual_premium,
                payment_term_years=product.payment_term_years,
                coverage_term=product.coverage_term,
                product_role=product_role,
                pricing_basis=pricing_basis,
            )
        )

    missing_lines = sorted(planned_line_ids - referenced_line_ids)
    if missing_lines:
        validation_warnings.append(
            "以下计划新增分配行没有被任何中国平安产品覆盖：" + "、".join(missing_lines)
        )
    if products and not planned_line_ids:
        validation_warnings.append(
            "当前保额方案没有计划新增金额，但模型仍生成了中国平安产品。"
        )

    first_year = sum(
        (product.first_year_premium for product in products),
        Decimal("0"),
    )
    annual = sum(
        (product.renewal_annual_premium for product in products),
        Decimal("0"),
    )
    total = sum(
        (product.estimated_total_premium for product in products),
        Decimal("0"),
    )
    income = profile.financial.annual_income
    ratio = (
        (annual + existing_annual_premium) / income * Decimal("100")
        if income is not None and income > 0
        else None
    )
    budget_comparison_amount = (
        annual + existing_annual_premium
        if budget.includes_existing_policy_premiums
        else annual
    )
    over_budget_amount = max(
        budget_comparison_amount - budget.maximum_amount,
        Decimal("0"),
    )
    if over_budget_amount > 0:
        validation_warnings.append(
            f"平衡档实际预算比较金额 {budget_comparison_amount} 元超过最高预算 "
            f"{budget.maximum_amount} 元，超出 {over_budget_amount} 元。"
        )
    validation_warnings = list(dict.fromkeys(validation_warnings))
    within_budget = budget_comparison_amount <= budget.maximum_amount
    below_budget_minimum = budget_comparison_amount < budget.minimum_amount
    if within_budget and not below_budget_minimum:
        affordability_summary = (
            "按当前预算口径，首年/续期保费及已有保费合计处于客户年度预算区间内。"
        )
    elif below_budget_minimum:
        affordability_summary = (
            "按当前预算口径，保费比较金额低于客户年度预算下限，需在 Review 中确认是否"
            "需要增加保障或接受较低投入。"
        )
    else:
        affordability_summary = (
            "按当前预算口径，保费比较金额超过客户年度预算上限 "
            f"{_format_cny_amount(over_budget_amount)}，需在 Review 中确认是否调整方案。"
        )
    price_comparison_notes = (
        "本轮只生成一套 balanced 平衡档；价格比较基于 "
        f"{len(products)} 款中国平安产品的首年及续期年度保费，由 Handler 计算合计。"
    )
    recommendation_reason = "根据本 Run 已接受的 balanced 保额分配、已确认预算和已有保障快照生成具体产品组合。"
    budget_adjustment_summary = affordability_summary
    option = PremiumPlanOption(
        plan_label="平衡档",
        tier=CoverageTier.BALANCED,
        products=products,
        first_year_premium=first_year,
        existing_annual_premium=existing_annual_premium,
        new_annual_premium=annual,
        budget_comparison_amount=budget_comparison_amount,
        total_payment_period_premium=total,
        premium_income_ratio_percent=ratio,
        within_customer_budget=within_budget,
        below_customer_budget_minimum=below_budget_minimum,
        over_budget_amount=over_budget_amount,
        price_comparison_notes=price_comparison_notes,
        long_term_affordability_analysis=affordability_summary,
    )
    result = PremiumCalculationResult(
        plan_option=option,
        policies_missing_annual_premium=missing_policy_ids,
        recommendation_reason=recommendation_reason,
        budget_adjustment_summary=budget_adjustment_summary,
        validation_warnings=validation_warnings,
    )
    # 产品明细审核已经提升为子 Workflow 的 Workflow Convergence。当前 Handler 只返回
    # 保费 Candidate；Supervisor 会在整个“保额分配→保费试算”Run 结束后，从正式结果
    # 中生成原有完整产品表格，用户提出修改时创建新的 Run，而不是物理回退步骤。
    return SkillCandidate(
        output={"premium_calculation": result.model_dump(mode="json")}
    )


def _pricing_result_handler(context: SkillExecutionContext) -> SkillExecutionResult:
    """把同一 Workflow Run 的保额和保费合并成唯一正式结果 Candidate。

    本 Handler 是 Subworkflow 的终点 Node，只做强类型装配，不调用模型、不新增业务
    判断。`TaskDefinition.result_step_id` 指向它以后，WorkflowSupervisor 会先使用
    `CoveragePricingResult` 校验完整结果，再交给 Workflow Convergence；没有这个终点，
    主 Workflow 无法只通过一个 child 结果同时取得同一 Run 的保额表和保费方案。
    """

    allocation_output = _dependency_output(context, _ALLOCATION_STEP)
    premium_output = _dependency_output(context, _PREMIUM_CALCULATION_STEP)
    result = CoveragePricingResult(
        allocation_table=CoverageAllocationTable.model_validate(
            allocation_output["allocation_table"]
        ),
        premium_calculation=PremiumCalculationResult.model_validate(
            premium_output["premium_calculation"]
        ),
    )
    return SkillCandidate(output=result.model_dump(mode="json"))


def _pricing_review_request(context: EvaluationContext) -> ReviewRequest:
    """从 Subworkflow 正式 Candidate 构造第四阶段完整产品审核请求。

    该 HumanEvaluator 运行在 Workflow Supervisor 上，`context.step` 因此为 `None`。
    产品、被保险人、关联责任、保额、保费、期限与警告全部从
    `EvaluationContext.candidate` 读取；档案和预算只从本 Run 的强类型输入读取。这样
    用户选择 revise 时，框架可以丢弃整轮 Run 并创建新 Run，而不需要跳回内部节点。
    """

    result = CoveragePricingResult.model_validate(context.candidate)
    pricing_input = CoveragePricingWorkflowInput.model_validate(context.input_data)
    tier_allocation = result.allocation_table.tier_allocations[0]
    tier_lines = {
        line.line_id: line
        for dimension_allocation in tier_allocation.dimensions
        for line in dimension_allocation.lines
    }
    return ReviewRequest(
        prompt=_premium_review_prompt(
            option=result.premium_calculation.plan_option,
            profile=pricing_input.archived_profile.profile,
            tier_lines=tier_lines,
            budget=pricing_input.budget_snapshot.premium_budget,
            validation_warnings=result.premium_calculation.validation_warnings,
        ),
        risk=(
            "选择 revise 会把当前 Candidate 记为 rejected，并创建新的 Workflow Run "
            "重新生成保额分配和保费试算；旧 Run 仍保留在任务树中供审计。"
            "接受前应逐项核对具体产品、被保险人、保额、保费、保障期限和 "
            "validation_warnings。"
        ),
        candidate_revision=context.candidate_revision,
    )


def _claims_verification_handler(
    context: SkillExecutionContext,
) -> SkillExecutionResult:
    """比较理赔说明覆盖范围，并把缺失或多余项转换为警告。

    同一产品可能配置给多名成员，因此仍使用“产品名称 + 被保险人姓名”复合标识。V6
    不再要求集合严格相等；缺失和多余说明进入 `validation_warnings`。该比较仍有价值，
    因为完全删除后最终报告无法提醒客户哪些中国平安产品尚无理赔说明。
    """

    pricing_output = _dependency_output(context, _PRICING_SUBWORKFLOW_STEP)
    premium = PremiumCalculationResult.model_validate(
        pricing_output["premium_calculation"]
    )
    recommended = premium.plan_option
    draft = ClaimsVerificationDraft.model_validate(context.prepared_input)
    expected_products = {
        (product.product_name, product.insured_member_name)
        for product in recommended.products
    }
    explained_products = {
        (explanation.product_name, explanation.insured_member_name)
        for explanation in draft.product_explanations
    }
    validation_warnings = list(premium.validation_warnings)
    missing_products = sorted(expected_products - explained_products)
    unexpected_products = sorted(explained_products - expected_products)
    if missing_products:
        validation_warnings.append(
            "以下产品/被保险人缺少理赔说明："
            + "、".join(f"{product}/{member}" for product, member in missing_products)
        )
    if unexpected_products:
        validation_warnings.append(
            "以下理赔说明没有对应当前中国平安产品："
            + "、".join(
                f"{product}/{member}" for product, member in unexpected_products
            )
        )
    if len(draft.product_explanations) != len(set(explained_products)):
        validation_warnings.append("理赔说明中存在重复的产品/被保险人组合。")
    for explanation in draft.product_explanations:
        missing_claim_fields: list[str] = []
        if not explanation.claimable_events:
            missing_claim_fields.append("claimable_events")
        if explanation.estimated_claim_amount == "未说明预计理赔金额":
            missing_claim_fields.append("estimated_claim_amount")
        if explanation.payment_mode is None:
            missing_claim_fields.append("payment_mode")
        if explanation.waiting_period == "未说明等待期":
            missing_claim_fields.append("waiting_period")
        if explanation.deductible == "未说明免赔额":
            missing_claim_fields.append("deductible")
        if not explanation.major_exclusions:
            missing_claim_fields.append("major_exclusions")
        if explanation.can_stack_with_other_policies == "未说明能否叠加赔付":
            missing_claim_fields.append("can_stack_with_other_policies")
        if not explanation.required_claim_documents:
            missing_claim_fields.append("required_claim_documents")
        if missing_claim_fields:
            validation_warnings.append(
                f"产品 {explanation.product_name}/{explanation.insured_member_name} "
                "的理赔说明缺少字段：" + "、".join(missing_claim_fields) + "。"
            )
    if not draft.possible_underwriting_outcomes:
        validation_warnings.append("没有提供 possible_underwriting_outcomes。")
    validation_warnings = list(dict.fromkeys(validation_warnings))
    verification = ClaimsVerification.model_validate(
        {
            **draft.model_dump(mode="json"),
            "validation_warnings": validation_warnings,
        }
    )
    return SkillCandidate(
        output={"claims_verification": verification.model_dump(mode="json")}
    )


def _final_report_handler(
    context: SkillExecutionContext,
) -> SkillExecutionResult:
    """汇总结构化结果、可选文案和全流程警告。

    `validation_warnings` 从预算、已有保障、保额、保费和理赔逐层汇总并稳定去重。最终
    文案即使使用默认值，结构化结果与警告仍完整保留；如果只依赖 LLM 文案复述，遗漏的
    业务偏差会在最后一步被静默丢失。
    """

    narrative = FinalPlanNarrative.model_validate(context.prepared_input)
    archived = _dependency_output(context, _ARCHIVE_PROFILE_STEP)
    budget = _dependency_output(context, _PREMIUM_BUDGET_STEP)
    existing = _dependency_output(context, _EXISTING_COVERAGE_STEP)
    pricing = _dependency_output(context, _PRICING_SUBWORKFLOW_STEP)
    allocation = {"allocation_table": pricing["allocation_table"]}
    premium = {"premium_calculation": pricing["premium_calculation"]}
    claims = _dependency_output(context, _CLAIMS_VERIFICATION_STEP)
    # `FinalPlanNarrative` 的默认值只代表 Workflow Model 没有提供这段文字，并不代表
    # 相关业务结论成立。这里把缺失文案变成最终警告，同时继续汇总结构化结果；若省略
    # 这一步，V6 虽然不会失败，但客户也无法察觉最终报告有哪一段尚未生成。
    narrative_warnings = [
        field_label
        for field_label, field_value, default_value in (
            ("executive_summary", narrative.executive_summary, "未说明方案摘要"),
            (
                "family_risk_and_allocation_summary",
                narrative.family_risk_and_allocation_summary,
                "未说明家庭风险与分配",
            ),
            (
                "product_and_budget_summary",
                narrative.product_and_budget_summary,
                "未说明产品与预算",
            ),
            ("claims_summary", narrative.claims_summary, "未说明理赔事项"),
            (
                "profile_target_sync_suggestion",
                narrative.profile_target_sync_suggestion,
                "未说明是否建议同步档案目标",
            ),
        )
        if not field_value.strip() or field_value == default_value
    ]
    if not narrative.implementation_steps:
        narrative_warnings.append("implementation_steps")
    warning_sources = (
        budget.get("validation_warnings", []),
        existing.get("existing_coverage", {}).get("validation_warnings", []),
        allocation.get("allocation_table", {}).get("validation_warnings", []),
        premium.get("premium_calculation", {}).get("validation_warnings", []),
        claims.get("claims_verification", {}).get("validation_warnings", []),
        (
            ["最终报告缺少文案字段：" + "、".join(narrative_warnings) + "。"]
            if narrative_warnings
            else []
        ),
    )
    validation_warnings: list[str] = []
    for source_warnings in warning_sources:
        if isinstance(source_warnings, list):
            validation_warnings.extend(str(item) for item in source_warnings)
    validation_warnings = list(dict.fromkeys(validation_warnings))
    return SkillCandidate(
        output={
            "customer_id": archived["customer_id"],
            "profile_version": archived["profile_version"],
            "narrative": narrative.model_dump(mode="json"),
            "confirmed_profile": archived["profile"],
            "premium_budget": budget["premium_budget"],
            "confirmed_existing_coverage": existing["existing_coverage"],
            "allocation_table": allocation["allocation_table"],
            "premium_calculation": premium["premium_calculation"],
            "claims_verification": claims["claims_verification"],
            "validation_warnings": validation_warnings,
        }
    )


def _build_plan_recommendation_skill_bindings(
    profiles: CustomerProfileStore,
) -> tuple[SkillBinding, ...]:
    """构造方案推荐的全部局部 Skill 绑定。

    ``profiles`` 是宿主已经按 SQLite/PostgreSQL 或内存模式装配的最小读写端口；本函数
    只捕获同一实例供读取和归档 Handler 使用。若不显式注入而在这里创建 Repository，
    方案推荐会与客户档案服务写到不同数据库或绕过统一写入策略。
    """

    return (
        bind_skill(
            SkillDefinition(
                name="insurance-plan-load-profile",
                version=PLAN_RECOMMENDATION_SKILL_VERSION,
                description="按 owner 和客户编码读取真实客户档案；不得创建客户。",
                input_model=EmptySkillInput,
                output_model=LoadedProfileOutput,
                side_effect=SideEffectLevel.READ,
            ),
            _load_profile_handler(profiles),
        ),
        bind_skill(
            SkillDefinition(
                name="insurance-plan-profile-draft",
                version=PLAN_RECOMMENDATION_SKILL_VERSION,
                description=(
                    "初次执行返回空 profile_update.changes；收到 iteration_feedback 后，"
                    "仅根据用户修改意见在 previous_candidate.profile 上生成类型化顶层"
                    "字段替换。修改嵌套值时必须保留该顶层字段内未修改的完整内容。"
                ),
                input_model=ProfileDraftSkillInput,
                output_model=ProfileDraftOutput,
                side_effect=SideEffectLevel.NONE,
            ),
            _profile_draft_handler,
        ),
        bind_skill(
            SkillDefinition(
                name="insurance-plan-archive-profile",
                version=PLAN_RECOMMENDATION_SKILL_VERSION,
                description=(
                    "在档案草稿被接受后以乐观锁更新真实客户档案；若版本变化，基于原始"
                    "快照、已接受草稿和最新档案形成顶层三方合并候选，重新确认后再归档。"
                ),
                input_model=EmptySkillInput,
                output_model=PricingArchivedProfile,
                side_effect=SideEffectLevel.WRITE,
            ),
            _archive_profile_handler(profiles),
        ),
        bind_skill(
            SkillDefinition(
                name="insurance-plan-confirm-budget",
                version=PLAN_RECOMMENDATION_SKILL_VERSION,
                description="读取客户提交的年度保费区间；缺失时请求输入。",
                input_model=EmptySkillInput,
                output_model=PricingBudgetSnapshot,
                side_effect=SideEffectLevel.NONE,
            ),
            _premium_budget_handler,
        ),
        bind_skill(
            SkillDefinition(
                name="insurance-plan-confirm-existing-coverage",
                version=PLAN_RECOMMENDATION_SKILL_VERSION,
                description=(
                    "核对档案八维已有保障与测算日有效保单。默认采用已经过 Review 的"
                    "档案维度级金额；金额冲突、责任歧义、保额缺失、逐成员资料不完整"
                    "或保单列表未知时继续执行并生成 validation_warnings。客户如主动"
                    "提交确认则采用确认值；未知 member_id 仍拒绝。不自动回写客户档案。"
                ),
                input_model=EmptySkillInput,
                output_model=PricingExistingCoverageSnapshot,
                side_effect=SideEffectLevel.NONE,
            ),
            _existing_coverage_handler,
        ),
        bind_skill(
            SkillDefinition(
                name="insurance-plan-allocate-coverage",
                version=PLAN_RECOMMENDATION_SKILL_VERSION,
                description=(
                    "根据已确认档案、已有保障快照和年度预算，只生成一套 balanced 平衡档"
                    "保额方案。档案 target_amount 只是比较基线；模型只提交实际形成的"
                    "维度、分配行、计划新增和可选 adjustment_factors，不提交调整后目标"
                    "合计、已有保障分摊或 allocation_scope。Handler 从分配行汇总目标，"
                    "按维度套用已确认已有保障，并从可选 member_id 派生成员/家庭责任。"
                    "缺失维度、成员未覆盖、因素或说明缺失、新增超过缺口以及预计预算"
                    "超限只生成 validation_warnings；未知成员、重复核心 ID 或重复"
                    "分配行等无法安全解释的数据仍拒绝。"
                ),
                input_model=CoverageAllocationDraft,
                output_model=CoverageAllocationOutput,
                side_effect=SideEffectLevel.NONE,
                # `CoverageAllocationDraft` 从 V3 起只生成一个平衡档，V6 继续保持该
                # 输出规模约束，但允许缺失维度由 Handler 补为空结果并警告。这里把
                # `WorkflowAgent.prepare_step()` 与最多三次协议修复的总预算临时提高到
                # 300 秒，避免慢响应挤占协议修复机会。Handler 仍使用独立的默认 60 秒；
                # 该时间预算不改变 Provider 输出上限，输出长度问题由单平衡档 Schema
                # 直接解决。
                agent_timeout_seconds=300.0,
            ),
            _allocation_handler,
        ),
        bind_skill(
            SkillDefinition(
                name="insurance-plan-calculate-premiums",
                version=PLAN_RECOMMENDATION_SKILL_VERSION,
                description=(
                    "根据已接受的 balanced 平衡档保额分配生成唯一一套中国平安具体产品"
                    "组合。insurer 必须填写“中国平安”，未知成员或未知 allocation_line_id"
                    " 会被拒绝。产品覆盖不足、引用零新增行、被保险人与分配行不一致、"
                    "保额为零或预算超限只生成 validation_warnings。Handler 注入成员"
                    "姓名、产品作用、定价依据、档位和说明，去重引用并计算合计。模型只"
                    "填写产品名称、类别、被保险人 ID、分配行 ID、保额、首年/续期保费和"
                    "期限；阶段 4 Review 必须逐项展示具体产品、被保险人、关联维度/责任、"
                    "保额、保费和期限，不得只显示产品数量。不要联网或查询产品数据库。\n\n"
                    + _PREMIUM_CALCULATION_MINIMAL_JSON_EXAMPLE
                ),
                input_model=PremiumCalculationDraft,
                output_model=PremiumCalculationOutput,
                side_effect=SideEffectLevel.NONE,
            ),
            _premium_calculation_handler,
        ),
        bind_skill(
            SkillDefinition(
                name="insurance-plan-assemble-pricing-result",
                version=PLAN_RECOMMENDATION_SKILL_VERSION,
                description=(
                    "把同一 Workflow Run 的保额分配和保费试算装配成唯一正式结果；"
                    "不生成新业务内容。"
                ),
                input_model=EmptySkillInput,
                output_model=CoveragePricingResult,
                side_effect=SideEffectLevel.NONE,
            ),
            _pricing_result_handler,
        ),
        bind_skill(
            SkillDefinition(
                name="insurance-plan-verify-claims",
                version=PLAN_RECOMMENDATION_SKILL_VERSION,
                description=(
                    "针对最终推荐方案中的中国平安具体产品及被保险人生成理赔条件、"
                    "金额、定额给付/费用报销、等待期、免赔额、免责、叠加赔付、材料、"
                    "健康告知风险和可能核保结论。说明缺失、多余、重复或没有覆盖全部"
                    "产品时生成 validation_warnings，不终止流程。使用模型既有知识，"
                    "不联网、不查条款库。"
                ),
                input_model=ClaimsVerificationDraft,
                output_model=ClaimsVerificationOutput,
                side_effect=SideEffectLevel.NONE,
            ),
            _claims_verification_handler,
        ),
        bind_skill(
            SkillDefinition(
                name="insurance-plan-final-report",
                version=PLAN_RECOMMENDATION_SKILL_VERSION,
                description=(
                    "根据已确认档案、预算、保额分配、保费试算和理赔说明生成客户能"
                    "直接阅读的中文总结与实施步骤；说明是否建议客户另行发起档案更新"
                    "以同步调整后目标，但不得在本工作流写回目标。文案缺失时使用默认"
                    "说明，并汇总前序阶段全部 validation_warnings。"
                ),
                input_model=FinalPlanNarrative,
                output_model=FinalPlanReportOutput,
                side_effect=SideEffectLevel.NONE,
            ),
            _final_report_handler,
        ),
    )


def build_plan_recommendation_task_definition() -> TaskDefinition:
    """编译面向客户的方案推荐主 Workflow。

    主 Workflow 只在档案草稿 Node 上执行质量迭代；真实档案归档、预算和已有保障
    随后各执行一次。“保额分配→保费试算”由独立 Subworkflow 负责，主 Workflow 只
    接收其已经通过 Workflow Convergence 的 `CoveragePricingResult`。这种边界保证
    产品审核 revise 会创建新的完整 Run，不会清空或跳回主 DAG 中的任意步骤。
    """

    return (
        workflow(
            PLAN_RECOMMENDATION_TASK_NAME,
            workflow_namespace=INSURANCE_WORKFLOW_NAMESPACE,
            version=PLAN_RECOMMENDATION_TASK_VERSION,
            description=(
                "读取并确认客户档案与已有保障，制定可调整目标的单平衡档保额分配、"
                "中国平安产品保费方案和理赔说明。"
            ),
            requires_subject=True,
            agent=WorkflowAgentDefinition(
                system_prompt=(
                    "你负责中国家庭客户的保险方案推荐。每次必须调用当前 DAG 节点唯一"
                    "绑定的 Tool，并严格遵守参数 Schema。客户档案、年度预算和 dependency_"
                    "outputs 是本任务事实；iteration_feedback 是用户对上一版 Candidate"
                    "的明确修改意见。档案 Review 只能修改 iteration_feedback.instructions "
                    "中"
                    "用户明确指定的字段，禁止根据收入、职业等修改自动联动其它档案字段；"
                    "例如只修改年收入时不得同时改写身故或伤残目标，派生目标调整应留到"
                    "保额分配阶段。不得修改客户编码、owner、档案版本、DAG 或反馈目标。"
                    "converge-coverage-and-premiums 的 child 输入由确定性 Mapper 逐字段复制"
                    "并校验，你不负责生成或改写这份 handoff。"
                    "理赔阶段尽量说明能赔、赔多少、不能赔、材料和健康告知风险；缺少"
                    "部分说明会被保留为警告，不应编造内容。按当前演示要求，不输出"
                    "“非正式报价”“仅供参考”“需人工核保或条款核验”等总括免责声明；"
                    "但 manual_underwriting_items 字段仍应如实列出业务上需要进一步处理"
                    "的具体健康或核保事项。最终报告必须保留档案基线、调整后目标、"
                    "平衡档、剩余缺口和调整理由，并在"
                    " profile_target_sync_suggestion 中说明是否建议客户另行发起档案"
                    "更新；本工作流不得自行写回方案目标。"
                ),
                model_name=None,
                prompt_version="11",
            ),
            input_model=PlanRecommendationTaskInput,
        )
        .step(
            _LOAD_PROFILE_STEP,
            skill(
                "insurance-plan-load-profile",
                PLAN_RECOMMENDATION_SKILL_VERSION,
            ),
            description="阶段1：校验客户编码并读取当前 owner 的真实客户档案。",
            agent_mode=StepAgentMode.DISABLED,
        )
        .step(
            _PROFILE_DRAFT_STEP,
            skill(
                "insurance-plan-profile-draft",
                PLAN_RECOMMENDATION_SKILL_VERSION,
            ),
            after=_LOAD_PROFILE_STEP,
            description="阶段1：完整展示档案草稿，按用户意见修改并反复确认。",
            convergence=_human_convergence(_PROFILE_REVIEW_EVALUATOR),
        )
        .step(
            _ARCHIVE_PROFILE_STEP,
            skill(
                "insurance-plan-archive-profile",
                PLAN_RECOMMENDATION_SKILL_VERSION,
            ),
            # `archive-profile` 需要 `review-profile-draft` 中用户接受的候选，也需要
            # `load-customer-profile.stored_profile` 作为三方合并原始基线。增加这条
            # 直接依赖不会创建新步骤或改变执行顺序，只会让 Engine 按隔离快照把两个
            # 已有输出都交给 Handler；若仍只依赖草稿，版本冲突时无法区分任务变更与
            # 数据库并发变更，只能失败或冒险覆盖。
            after=(_LOAD_PROFILE_STEP, _PROFILE_DRAFT_STEP),
            description=(
                "阶段1：Review 接受后以乐观锁归档；版本变化时展示合并候选并再次确认。"
            ),
            agent_mode=StepAgentMode.DISABLED,
        )
        .step(
            _PREMIUM_BUDGET_STEP,
            skill(
                "insurance-plan-confirm-budget",
                PLAN_RECOMMENDATION_SKILL_VERSION,
            ),
            after=_ARCHIVE_PROFILE_STEP,
            description="阶段2：收集并确认客户可长期承担的年度保费区间。",
            agent_mode=StepAgentMode.DISABLED,
        )
        .step(
            _EXISTING_COVERAGE_STEP,
            skill(
                "insurance-plan-confirm-existing-coverage",
                PLAN_RECOMMENDATION_SKILL_VERSION,
            ),
            after=_ARCHIVE_PROFILE_STEP,
            description=(
                "阶段2：核对档案与有效保单已有保障；业务差异继续执行并记录警告。"
            ),
            agent_mode=StepAgentMode.DISABLED,
        )
        .subworkflow(
            _PRICING_SUBWORKFLOW_STEP,
            INSURANCE_WORKFLOW_NAMESPACE,
            PLAN_RECOMMENDATION_PRICING_TASK_NAME,
            definition_version=PLAN_RECOMMENDATION_TASK_VERSION,
            handoff_mode=SubworkflowHandoffMode.MAPPER,
            mapper_name=_PRICING_HANDOFF_MAPPER,
            after=(
                _ARCHIVE_PROFILE_STEP,
                _PREMIUM_BUDGET_STEP,
                _EXISTING_COVERAGE_STEP,
            ),
            description=(
                "阶段3至4：把三份已确认上游输出原样交给独立 Subworkflow；其内部先"
                "审核保额分配，再生成并审核中国平安具体产品及保费。"
            ),
        )
        .step(
            _CLAIMS_VERIFICATION_STEP,
            skill(
                "insurance-plan-verify-claims",
                PLAN_RECOMMENDATION_SKILL_VERSION,
            ),
            after=(
                _ARCHIVE_PROFILE_STEP,
                _PRICING_SUBWORKFLOW_STEP,
            ),
            description="阶段5：生成可用的理赔说明、健康告知、核保风险及缺失警告。",
        )
        .step(
            _FINAL_REPORT_STEP,
            skill(
                "insurance-plan-final-report",
                PLAN_RECOMMENDATION_SKILL_VERSION,
            ),
            after=(
                _ARCHIVE_PROFILE_STEP,
                _PREMIUM_BUDGET_STEP,
                _EXISTING_COVERAGE_STEP,
                _PRICING_SUBWORKFLOW_STEP,
                _CLAIMS_VERIFICATION_STEP,
            ),
            description="汇总已确认的全部阶段结果，形成客户可直接阅读的完整方案。",
        )
        .build()
    )


def build_plan_recommendation_pricing_task_definition() -> TaskDefinition:
    """编译“保额分配→保费试算”的可独立迭代 Subworkflow。

    `allocate-coverage` 使用 Node Convergence，让客户先把保额、成员和责任核对清楚；
    `assemble-pricing-result` 是唯一终点，并通过 `CoveragePricingResult` 同时提交本 Run
    的保额与保费。Workflow Convergence 在终点之后逐项展示产品，revise 时由
    WorkflowSupervisor 创建全新 Workflow Run，因此无需声明任何跳转目标。
    """

    return (
        workflow(
            PLAN_RECOMMENDATION_PRICING_TASK_NAME,
            workflow_namespace=INSURANCE_WORKFLOW_NAMESPACE,
            version=PLAN_RECOMMENDATION_TASK_VERSION,
            description=(
                "根据已确认档案、预算和已有保障，反复收敛单平衡档保额分配与中国平安"
                "产品保费方案。"
            ),
            requires_subject=True,
            agent=WorkflowAgentDefinition(
                system_prompt=(
                    "你负责保险方案推荐中的保额分配与保费试算。每次必须调用当前 DAG "
                    "节点唯一绑定的 Tool，并严格遵守参数 Schema。input_data 中的已归档"
                    "档案、预算快照和已有保障快照是本 Run 的固定事实，不得改写。"
                    "iteration_feedback 是客户对上一版 Candidate 的明确修改意见，必须"
                    "优先处理，但不得借此修改客户事实、DAG 或 Loop 范围。保额分配时，"
                    "档案 coverage_needs.target_amount 只是比较基线而非固定总额；只生成"
                    "一个 balanced 平衡档。请尽量生成实际有依据的八维、成员/家庭责任、"
                    "planned_new_amount、adjustment_factors 和说明，不要为了形式完整编造"
                    "信息。member_id 可选，填写时必须来自档案；不要提交可由 Handler "
                    "计算的调整后目标合计、已有保障行级分摊或 allocation_scope。Handler "
                    "会补齐缺失维度、汇总分配行目标、套用维度级已有保障，并把成员未"
                    "覆盖、新增超过缺口、预算超限和说明缺失写入 validation_warnings。"
                    "产品和保费阶段只能使用中国平安及具体产品名称，member_id 和 "
                    "allocation_line_id 必须引用 dependency_outputs 中真实对象；覆盖不足、"
                    "成员不匹配或预算偏差由 Handler 记录警告。产品、费率和条款使用既有"
                    "知识生成，不联网、不查询产品库、费率库或条款库。当当前步骤是"
                    "calculate-premiums 时，只生成产品必要字段，严格照抄下面的最小 JSON"
                    "结构；不要添加说明字段或把字段移动到 plan 外。\n\n"
                    + _PREMIUM_CALCULATION_MINIMAL_JSON_EXAMPLE
                ),
                model_name=None,
                prompt_version="11",
            ),
            input_model=CoveragePricingWorkflowInput,
            convergence=_human_convergence(_PRICING_REVIEW_EVALUATOR),
            result_step_id=_PRICING_RESULT_STEP,
            result_model=CoveragePricingResult,
        )
        .step(
            _ALLOCATION_STEP,
            skill(
                "insurance-plan-allocate-coverage",
                PLAN_RECOMMENDATION_SKILL_VERSION,
            ),
            description=(
                "阶段3：以已确认档案目标为基线，生成单平衡档逐维、成员和责任级分配。"
            ),
            convergence=_human_convergence(_ALLOCATION_REVIEW_EVALUATOR),
        )
        .step(
            _PREMIUM_CALCULATION_STEP,
            skill(
                "insurance-plan-calculate-premiums",
                PLAN_RECOMMENDATION_SKILL_VERSION,
            ),
            after=_ALLOCATION_STEP,
            description=(
                "阶段4：根据本 Run 已接受的保额分配生成中国平安具体产品及保费。"
                "模型只提交必要产品字段；档位、推荐理由、预算摘要、产品作用、定价依据"
                "和价格说明由 Handler 生成。\n\n"
                + _PREMIUM_CALCULATION_MINIMAL_JSON_EXAMPLE
            ),
        )
        .step(
            _PRICING_RESULT_STEP,
            skill(
                "insurance-plan-assemble-pricing-result",
                PLAN_RECOMMENDATION_SKILL_VERSION,
            ),
            after=(_ALLOCATION_STEP, _PREMIUM_CALCULATION_STEP),
            description="装配本 Run 的保额与保费，形成供 Workflow Convergence 审核的结果。",
            agent_mode=StepAgentMode.DISABLED,
        )
        .build()
    )


def build_plan_recommendation_task_registrations(
    profiles: CustomerProfileStore,
) -> tuple[TaskRegistration, TaskRegistration]:
    """返回主 Workflow 与保额保费 Subworkflow 的两份独立注册项。

    每张 `TaskRegistration` 只绑定自身 DAG 实际引用的 Skill 和 HumanEvaluator。若把全部
    能力塞进同一注册项，Subworkflow 会看见档案写入 Handler，主 Workflow 也会看见只应
    由 child 使用的生产工具，破坏 Catalog 的局部能力边界。调用方必须用 `extend` 同时
    加入返回的两项；只注册主项会在 Catalog 装配期报告 Subworkflow 定义缺失。
    """

    bindings = _build_plan_recommendation_skill_bindings(profiles)
    by_name = {binding.definition.name: binding for binding in bindings}
    main_skill_names = (
        "insurance-plan-load-profile",
        "insurance-plan-profile-draft",
        "insurance-plan-archive-profile",
        "insurance-plan-confirm-budget",
        "insurance-plan-confirm-existing-coverage",
        "insurance-plan-verify-claims",
        "insurance-plan-final-report",
    )
    pricing_skill_names = (
        "insurance-plan-allocate-coverage",
        "insurance-plan-calculate-premiums",
        "insurance-plan-assemble-pricing-result",
    )
    main_registration = task_registration(
        build_plan_recommendation_task_definition(),
        *(by_name[name] for name in main_skill_names),
        subworkflow_mappers=(
            bind_subworkflow_input_mapper(
                _PRICING_HANDOFF_MAPPER,
                _map_pricing_subworkflow_input,
            ),
        ),
        evaluators=(
            bind_evaluator(
                _PROFILE_REVIEW_EVALUATOR,
                human_prompt_builder=_profile_review_request,
            ),
        ),
    )
    pricing_registration = task_registration(
        build_plan_recommendation_pricing_task_definition(),
        *(by_name[name] for name in pricing_skill_names),
        evaluators=(
            bind_evaluator(
                _ALLOCATION_REVIEW_EVALUATOR,
                human_prompt_builder=_allocation_review_request,
            ),
            bind_evaluator(
                _PRICING_REVIEW_EVALUATOR,
                human_prompt_builder=_pricing_review_request,
            ),
        ),
    )
    return (main_registration, pricing_registration)
