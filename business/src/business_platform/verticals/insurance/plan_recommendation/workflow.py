"""保险方案推荐 v15 的三个断代 Workflow、二十个 Node 和局部能力绑定。

本模块把已经批准的五阶段流程编译为三张可持久化 DAG：主 Workflow 负责加载、确认、
补全和最终交付；客观方案 Subworkflow 负责 G02/G03/G04/G05/G06；主观调整
Subworkflow 负责 G07/G10、方案修改和复算。旧版 ``archive-profile`` 和
``insurance-plan-pricing-convergence`` 不再注册，也没有兼容分支。

所有临时保单、产品和方案都只进入 ``TaskRepository``。正式客户档案只从根任务冻结的
``TaskMemoryContext`` 读取；任何 Handler 都不会调用客户档案写入服务。需要业务判断的
Node 使用当前唯一 Skill Tool，系统 ID、快照、引用、金额和错误由确定性 Handler 负责。
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import cast

from pydantic import BaseModel

from business_platform.observability.json_logging import json_log
from business_platform.verticals.insurance.constants import (
    INSURANCE_WORKFLOW_NAMESPACE,
)
from business_platform.verticals.insurance.models import (
    CustomerProfile,
    CustomerProfileFacts,
    FamilyMember,
    FinancialProfile,
)
from business_platform.verticals.insurance.plan_recommendation.existing_policy_api import (
    ExistingPolicySnapshotSource,
    ExistingPolicySourceError,
)
from business_platform.verticals.insurance.plan_recommendation.models import (
    AdjustedInsurancePlanResult,
    AdjustedPlanCandidate,
    AdjustedPlanDraft,
    AdjustedPlanValidationResult,
    BUDGET_TOLERANCE_FACTOR,
    ClaimScenarioAnalysis,
    ClaimScenarioAnalysisDraft,
    ConfirmedCustomerContextSnapshot,
    ConfirmedLoadedCustomerContext,
    CustomerContextCompletionDraft,
    CustomerContextCompletionOutput,
    CustomerContextCompletionState,
    CustomerContextReviewDraft,
    CustomerTypeAssessment,
    CustomerTypeCandidate,
    EmptySkillInput,
    ExistingPolicyLoadOutput,
    ExistingPolicyPosition,
    ExistingPolicyPositionDraft,
    FinalDeliverableDraft,
    FinalInsurancePlanDeliverable,
    InsurancePlanSnapshot,
    LoadedCustomerContextCandidate,
    NextAction,
    ObjectiveInsurancePlanResult,
    ObjectivePlanCandidate,
    ObjectivePlanDraft,
    ObjectivePlanWorkflowInput,
    PlanAssumption,
    PlanAssumptionDraft,
    PlanRecommendationTaskInputV15,
    PreliminaryInsurabilityAssessment,
    PreliminaryInsurabilityAssessmentDraft,
    PremiumCalculationResult,
    ProductOfferSnapshot,
    ReviewAnnualBudgetChange,
    ReviewCoverageNeedsChange,
    ReviewCustomerTypeChange,
    ReviewFinancialChange,
    ReviewFocusTopicChange,
    ReviewMemberChange,
    SalesConversationScript,
    StoredCustomerProfileSnapshot,
    StructureAdjustmentOptions,
    StructureAdjustmentOptionsDraft,
    SubjectiveAdjustmentWorkflowInput,
    WorkingCustomerContextSnapshot,
)
from business_platform.verticals.insurance.plan_recommendation.model_context import (
    ClaimScenarioModelContext,
    CustomerContextModelContext,
    CustomerContextReviewModelContext,
    ExistingPolicyPositionModelContext,
    FinalDeliverableModelContext,
    ObjectivePlanModelContext,
    PreliminaryInsurabilityModelContext,
    StructureAdjustmentModelContext,
    SubjectivePlanModelContext,
    build_claim_scenario_evidence_bundle,
    project_customer_context_model_context,
    project_customer_context_review_model_context,
    project_existing_policy_position_model_context,
    project_final_deliverable_model_context,
    project_objective_plan_model_context,
    project_preliminary_insurability_model_context,
    project_claim_scenario_model_context,
    project_structure_adjustment_model_context,
    project_subjective_plan_model_context,
    resolve_claim_scenario_plan,
)
from business_platform.verticals.insurance.plan_recommendation.rules import (
    apply_customer_context_answer,
    assemble_plan,
    assess_critical_fields,
    build_adjusted_candidate,
    build_adjusted_validation,
    build_existing_policy_position,
    build_field_states,
    build_local_product_offer_snapshot,
    build_stored_profile_snapshot,
    build_working_customer_snapshot,
    calculate_premium,
    canonical_json,
    domain_failure,
    fingerprint,
    formalize_claim_scenarios,
    formalize_customer_context_assumptions,
    formalize_preliminary_insurability,
    formalize_structure_options,
    initial_customer_context_state,
    normalize_existing_policy_snapshot,
    protected_context_fingerprint,
    reconcile_profile_and_policies,
    snapshot_reference,
    stable_id,
    utc_now,
)
from business_platform.verticals.insurance.profile import (
    CUSTOMER_PROFILE_MEMORY_TYPE,
)
from business_platform.workflows import (
    ConfirmationRequest,
    ConvergencePolicy,
    EvaluationContext,
    EvaluationIssue,
    EvaluationIssueSeverity,
    EvaluationOutcome,
    EvaluationVerdict,
    EvaluatorDefinition,
    EvaluatorErrorAction,
    EvaluatorKind,
    ExhaustedAction,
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
    WorkflowModelContextProjector,
    bind_evaluator,
    bind_skill,
    bind_subworkflow_input_mapper,
    skill,
    task_registration,
    workflow,
)

PLAN_RECOMMENDATION_TASK_NAME = "insurance-plan-recommendation"
PLAN_RECOMMENDATION_OBJECTIVE_TASK_NAME = "insurance-plan-objective-design"
PLAN_RECOMMENDATION_SUBJECTIVE_TASK_NAME = "insurance-plan-subjective-adjustment"
PLAN_RECOMMENDATION_TASK_VERSION = "15"
PLAN_RECOMMENDATION_SKILL_VERSION = "15"

PLAN_RECOMMENDATION_RESULT_STEP_ID = "assemble-final-deliverable"
PLAN_RECOMMENDATION_OBJECTIVE_RESULT_STEP_ID = "assemble-objective-plan"
PLAN_RECOMMENDATION_SUBJECTIVE_RESULT_STEP_ID = "assemble-adjusted-plan"

_M1 = "load-customer-profile-snapshot"
_M2 = "load-existing-policy-snapshot"
_M3 = "reconcile-loaded-context"
_M4 = "review-loaded-context"
_M5 = "complete-customer-context"
_M6 = "review-completed-customer-context"
_M7 = "design-objective-insurance-plan"
_M8 = "adjust-insurance-plan"
_M9 = PLAN_RECOMMENDATION_RESULT_STEP_ID

_O1 = "analyze-existing-policy-position"
_O2 = "build-preliminary-insurability-constraints"
_O3 = "load-eligible-product-offers-snapshot"
_O4 = "design-coverage-product-and-core-structure"
_O5 = "calculate-premium"
_O6 = PLAN_RECOMMENDATION_OBJECTIVE_RESULT_STEP_ID

_S1 = "analyze-claim-scenarios"
_S2 = "analyze-structure-adjustment-options"
_S3 = "apply-subjective-plan-adjustment"
_S4 = "recalculate-and-revalidate-adjusted-plan"
_S5 = PLAN_RECOMMENDATION_SUBJECTIVE_RESULT_STEP_ID

_OBJECTIVE_MAPPER = "insurance-plan-objective-handoff-v15"
_SUBJECTIVE_MAPPER = "insurance-plan-subjective-handoff-v15"

logger = logging.getLogger(__name__)


def _rule_evaluator(name: str, description: str) -> EvaluatorDefinition:
    """建立只运行确定性 Python 规则的 v15 Evaluator。"""

    return EvaluatorDefinition(
        name=name,
        version=PLAN_RECOMMENDATION_SKILL_VERSION,
        kind=EvaluatorKind.RULE,
        description=description,
    )


def _human_evaluator(name: str, description: str) -> EvaluatorDefinition:
    """建立只负责展示 Candidate 和接收 ReviewResponse 的人工 Evaluator。"""

    return EvaluatorDefinition(
        name=name,
        version=PLAN_RECOMMENDATION_SKILL_VERSION,
        kind=EvaluatorKind.HUMAN,
        description=description,
    )


_LOADED_CONTEXT_RULE = _rule_evaluator(
    "insurance-plan-loaded-context-rule",
    "检查加载快照和差异结构后进入一次销售人员 Confirmation。",
)
_LOADED_CONTEXT_HUMAN = _human_evaluator(
    "insurance-plan-loaded-context-human-review",
    "当加载基线规则无法自动决定时，展示客户档案和存量保单快照并请求销售人员裁决。",
)
_CUSTOMER_CONTEXT_HUMAN = _human_evaluator(
    "insurance-plan-customer-context-human-review",
    "完整展示补全后的客户上下文，等待销售人员接受、修改或拒绝。",
)
_OBJECTIVE_RULE = _rule_evaluator(
    "insurance-plan-objective-constraint-evaluator",
    f"检查客观方案的只加保、初步可投性、产品引用和 {BUDGET_TOLERANCE_FACTOR} 预算边界。",
)
_OBJECTIVE_HUMAN = _human_evaluator(
    "insurance-plan-objective-human-review",
    "逐产品展示客观方案和保费，等待销售人员接受、修改或拒绝。",
)
_SUBJECTIVE_RULE = _rule_evaluator(
    "insurance-plan-subjective-constraint-evaluator",
    f"检查保护字段、产品引用、只加保、G10 严重冲突和 {BUDGET_TOLERANCE_FACTOR} 预算边界。",
)
_SUBJECTIVE_HUMAN = _human_evaluator(
    "insurance-plan-subjective-human-review",
    "完整展示 G07/G10、调整方案和复算保费，等待销售人员接受、修改或拒绝。",
)


def _single_confirmation_policy() -> ConvergencePolicy:
    """M4 只做一次确定性校验，再由 Confirmation 决定是否继续。"""

    return ConvergencePolicy(
        evaluator=_LOADED_CONTEXT_RULE.ref,
        escalation_evaluator=_LOADED_CONTEXT_HUMAN.ref,
        max_iterations=1,
        on_exhausted=ExhaustedAction.FAIL,
        on_evaluator_error=EvaluatorErrorAction.FAIL,
    )


def _customer_context_review_policy() -> ConvergencePolicy:
    """阶段二快照最多产生三个完整 Review Candidate。"""

    return ConvergencePolicy(
        evaluator=_CUSTOMER_CONTEXT_HUMAN.ref,
        max_iterations=3,
        no_progress_limit=2,
        on_exhausted=ExhaustedAction.FAIL,
        on_evaluator_error=EvaluatorErrorAction.FAIL,
    )


def _objective_workflow_policy() -> ConvergencePolicy:
    """客观方案最多运行三个完整 Workflow Run。"""

    return ConvergencePolicy(
        evaluator=_OBJECTIVE_RULE.ref,
        escalation_evaluator=_OBJECTIVE_HUMAN.ref,
        max_iterations=3,
        no_progress_limit=2,
        on_exhausted=ExhaustedAction.FAIL,
        on_evaluator_error=EvaluatorErrorAction.FAIL,
    )


def _subjective_workflow_policy() -> ConvergencePolicy:
    """主观调整最多运行五个完整 Workflow Run。"""

    return ConvergencePolicy(
        evaluator=_SUBJECTIVE_RULE.ref,
        escalation_evaluator=_SUBJECTIVE_HUMAN.ref,
        max_iterations=5,
        no_progress_limit=2,
        on_exhausted=ExhaustedAction.FAIL,
        on_evaluator_error=EvaluatorErrorAction.FAIL,
    )


def _dependency(
    context: SkillExecutionContext, step_id: str, model: type[object]
) -> object:
    """读取并再次校验一个直接依赖的正式输出。"""

    value = context.dependency_outputs.get(step_id)
    if value is None:
        raise ValueError(f"missing dependency output: {step_id}")
    validator = model.model_validate
    return validator(value)


def _task_input(context: SkillExecutionContext, model: type[object]) -> object:
    """用当前 TaskDefinition 的领域 Model 再次恢复可信业务输入。"""

    validator = model.model_validate
    return validator(context.input_data)


def _main_input(context: SkillExecutionContext) -> PlanRecommendationTaskInputV15:
    return cast(
        PlanRecommendationTaskInputV15,
        _task_input(context, PlanRecommendationTaskInputV15),
    )


def _objective_input(context: SkillExecutionContext) -> ObjectivePlanWorkflowInput:
    return cast(
        ObjectivePlanWorkflowInput,
        _task_input(context, ObjectivePlanWorkflowInput),
    )


def _subjective_input(
    context: SkillExecutionContext,
) -> SubjectiveAdjustmentWorkflowInput:
    return cast(
        SubjectiveAdjustmentWorkflowInput,
        _task_input(context, SubjectiveAdjustmentWorkflowInput),
    )


def _frozen_customer_profile(
    context: SkillExecutionContext,
    *,
    task_input: PlanRecommendationTaskInputV15,
) -> tuple[CustomerProfile, int]:
    """读取根任务已经冻结的正式客户档案和版本。

    M1 与 M2 是并行 Node，但它们必须依据同一份 ``TaskMemoryContext``：M1 把完整档案冻结成
    可展示输出，M2 只读取成员 ID 来校验外部保单引用。若 M2 改为依赖 M1，会无端拉长两次
    外部读取的关键路径；若 M2 另查正式数据库，又可能和 M1 使用不同档案版本。
    """

    memory_context = context.memory_context
    if memory_context is None or memory_context.subject_id != task_input.customer_id:
        domain_failure(
            reason_code="CUSTOMER_PROFILE_MEMORY_CONTEXT_MISSING",
            path="/memory_context",
            message="保险方案任务缺少与客户一致的冻结主体记忆。",
        )
    module = memory_context.modules.get(CUSTOMER_PROFILE_MEMORY_TYPE)
    if (
        module is None
        or not module.available
        or module.data is None
        or module.version is None
    ):
        domain_failure(
            reason_code="CUSTOMER_PROFILE_NOT_AVAILABLE",
            path="/memory_context/modules/insurance.customer-profile",
            message="当前客户没有可用于保险方案的正式客户档案。",
        )
    return CustomerProfile.model_validate(module.data), module.version


def _load_profile_handler(context: SkillExecutionContext) -> SkillExecutionResult:
    """从根任务冻结的 TaskMemoryContext 读取正式档案，不刷新也不写回。"""

    task_input = _main_input(context)
    profile, profile_version = _frozen_customer_profile(
        context,
        task_input=task_input,
    )
    snapshot = build_stored_profile_snapshot(
        profile=profile,
        profile_version=profile_version,
        customer_id=task_input.customer_id,
    )
    return SkillCandidate(output=snapshot.model_dump(mode="json"))


def _build_load_existing_policies_handler(
    source: ExistingPolicySnapshotSource,
) -> Callable[[SkillExecutionContext], Awaitable[SkillExecutionResult]]:
    """把启动期注入的存量保单来源封装成 M2 的异步 Handler。

    ``source`` 是服务启动时构造的长期依赖，不是模型参数，也不会进入任务快照。Handler 每个
    新根任务只调用一次；成功输出由 Runtime 保存后，任务恢复和下游 child Workflow 都复用
    已有 Step 结果。这里不提供默认来源或 AI 回退，防止配置缺失时悄悄产生虚构保单。
    """

    async def handler(context: SkillExecutionContext) -> SkillExecutionResult:
        EmptySkillInput.model_validate(context.prepared_input)
        task_input = _main_input(context)
        profile, _ = _frozen_customer_profile(context, task_input=task_input)
        allowed_member_ids = frozenset(member.id for member in profile.members)
        try:
            source_snapshot = await source.fetch(
                customer_id=task_input.customer_id,
                as_of=task_input.as_of,
                allowed_member_ids=allowed_member_ids,
            )
        except ExistingPolicySourceError as error:
            # ``ExistingPolicySourceError`` 已在最接近 HTTP 现场的位置记录完整响应和异常。
            # 这里仅把稳定、短小的领域信息交给 Workflow Runtime，形成本 Step 的唯一
            # ``WorkflowFailure`` 根因；不能把原始响应复制进任务错误，也不能再次请求 API。
            domain_failure(
                reason_code=error.reason_code,
                path=error.path,
                message=error.message,
                actual_values=error.actual_values,
                allowed_values=error.allowed_values,
                suggestion=error.suggestion,
            )
        output = normalize_existing_policy_snapshot(source_snapshot=source_snapshot)
        logger.info(
            json_log(
                "existing_policy_snapshot_normalized",
                task_id=context.task.id,
                root_task_id=context.task.root_task_id,
                step_id=context.step.id,
                customer_id=task_input.customer_id,
                source_snapshot=output.source_snapshot.model_dump(mode="json"),
                normalized_snapshot=output.normalized_snapshot.model_dump(mode="json"),
            )
        )
        return SkillCandidate(output=output.model_dump(mode="json"))

    return handler


def _reconcile_loaded_context_handler(
    context: SkillExecutionContext,
) -> SkillExecutionResult:
    """比较正式档案 policies 与存量保单快照，并固定保单来源优先规则。"""

    profile = cast(
        StoredCustomerProfileSnapshot,
        _dependency(context, _M1, StoredCustomerProfileSnapshot),
    )
    policy_output = cast(
        ExistingPolicyLoadOutput,
        _dependency(context, _M2, ExistingPolicyLoadOutput),
    )
    candidate = reconcile_profile_and_policies(
        profile_snapshot=profile,
        policy_snapshot=policy_output.normalized_snapshot,
    )
    return SkillCandidate(output=candidate.model_dump(mode="json"))


def _review_loaded_context_handler(
    context: SkillExecutionContext,
) -> SkillExecutionResult:
    """生成唯一确认展示；批准后该 Candidate 才成为阶段二加载基线。"""

    candidate = cast(
        LoadedCustomerContextCandidate,
        _dependency(context, _M3, LoadedCustomerContextCandidate),
    )
    confirmed = ConfirmedLoadedCustomerContext(
        **candidate.model_dump(),
        confirmation_snapshot_at=utc_now(),
    )
    return SkillCandidate(
        output=confirmed.model_dump(mode="json"),
        post_accept_confirmation_request=ConfirmationRequest(
            prompt=(
                "请确认本次保险方案使用的客户档案和存量保单加载结果：\n\n"
                f"{candidate.display_text}\n\n"
                "确认后将进入客户信息补全；拒绝会结束当前任务，且不会修改原始保单快照。"
            ),
            risk=("确认只冻结本任务的计算基线，不会把保单差异写回正式客户档案。"),
        ),
    )


def _loaded_context_rule(context: EvaluationContext) -> EvaluationOutcome:
    """M4 Candidate 结构正确时接受，并让 Runtime 创建 Confirmation。"""

    ConfirmedLoadedCustomerContext.model_validate(context.candidate)
    return EvaluationOutcome(
        evaluation_id=context.evaluation_id,
        evaluator=_LOADED_CONTEXT_RULE.ref,
        verdict=EvaluationVerdict.ACCEPT,
        reason="加载快照、差异和计算优先规则结构完整，进入销售人员确认。",
        candidate_revision=context.candidate_revision,
        progress_signature=fingerprint(context.candidate),
    )


def _loaded_context_review_prompt(context: EvaluationContext) -> ReviewRequest:
    """为加载基线规则的异常人工升级展示同一份完整 Candidate。"""

    candidate = ConfirmedLoadedCustomerContext.model_validate(context.candidate)
    return ReviewRequest(
        prompt=(
            "加载结果的自动校验需要人工复核。请审核本次保险方案将使用的客户档案和"
            "存量保单计算基线：\n\n"
            f"{candidate.display_text}\n\n"
            f"差异明细：{canonical_json(candidate.differences)}\n\n"
            "请选择接受当前基线或拒绝结束任务；如需修改正式档案或原始保单，请拒绝后"
            "另行处理。"
        ),
        risk="该人工复核只冻结本任务的计算基线，不会修改正式客户档案或原始保单快照。",
        candidate_revision=context.candidate_revision,
    )


def _continuation_state(
    context: SkillExecutionContext,
) -> CustomerContextCompletionState | None:
    """恢复 M5 在上一轮 Input 前保存的任务内客户快照。"""

    state = context.task.steps[context.step.id].output
    if not state or "profile" not in state:
        return None
    return CustomerContextCompletionState.model_validate(state)


def _merge_assumptions(
    current: tuple[PlanAssumption, ...],
    additions: tuple[PlanAssumption, ...],
) -> tuple[PlanAssumption, ...]:
    """按 assumption_id 合并各轮低风险假设，旧记录不被覆盖。"""

    by_id = {item.assumption_id: item for item in current}
    for item in additions:
        by_id.setdefault(item.assumption_id, item)
    return tuple(by_id.values())


def _customer_context_questions(
    *,
    draft: CustomerContextCompletionDraft,
    unresolved_paths: tuple[str, ...],
    round_number: int,
) -> str:
    """只展示当前仍缺失的高风险字段，并把一批回答定义为一轮。"""

    allowed = set(unresolved_paths)
    proposed = [
        item
        for item in draft.questions
        if item.field_path in allowed
        or any(item.field_path.startswith(f"{path}/") for path in allowed)
    ]
    question_by_path = {item.field_path: item for item in proposed}
    lines = [
        f"客户信息补全第 {round_number}/3 轮。请在一次回答中尽量补充以下高风险信息："
    ]
    for path in unresolved_paths:
        question = question_by_path.get(path)
        if question is None:
            lines.append(f"- {path}：请提供或确认该字段；如确实无法提供，请明确说明。")
        else:
            lines.append(f"- {path}：{question.question}（原因：{question.reason}）")
    lines.extend(
        (
            "- 客户主类型候选："
            + "；".join(
                f"{item.customer_type.primary_type.value}（置信度 {item.confidence}，"
                f"{item.reasoning}）"
                for item in draft.customer_type_candidates
            ),
            "请同时确认本次咨询主题和年度保费最高预算。",
        )
    )
    return "\n".join(lines)


def _complete_customer_context_handler(
    context: SkillExecutionContext,
) -> SkillExecutionResult:
    """完成 M01/S01/S02，并把最多三轮 Input 限制落实在 Handler。"""

    task_input = _main_input(context)
    draft = CustomerContextCompletionDraft.model_validate(context.prepared_input)
    state = _continuation_state(context)
    if state is None:
        loaded = cast(
            ConfirmedLoadedCustomerContext,
            _dependency(context, _M4, ConfirmedLoadedCustomerContext),
        )
        state = initial_customer_context_state(
            loaded=loaded,
            customer_type_candidates=draft.customer_type_candidates,
            recommended_customer_type=draft.recommended_customer_type,
            proposed_focus_topic=draft.proposed_focus_topic,
        )

    additions = formalize_customer_context_assumptions(
        drafts=draft.assumptions,
        source_step_id=_M5,
    )
    default_low_risk = formalize_customer_context_assumptions(
        drafts=(
            PlanAssumptionDraft(
                field_path="/communication_preference",
                assumption="销售沟通采用中性、分步骤说明方式。",
                consequence_if_wrong="话术风格可能不符合客户偏好，但不会改变方案金额或合同结构。",
                verification_value="后续询问客户偏好的沟通详略和表达方式，可提高沟通效果。",
            ),
        ),
        source_step_id=_M5,
    )
    state = state.model_copy(
        update={
            "assumptions": _merge_assumptions(
                state.assumptions,
                (*additions, *default_low_risk),
            )
        }
    )

    answer = task_input.customer_context_answer
    if answer is not None and answer.round_number > state.last_applied_answer_round:
        state = apply_customer_context_answer(state=state, answer=answer)

    assessment = assess_critical_fields(state)
    if assessment.unresolved_high_risk_paths:
        if state.completed_rounds >= 3:
            domain_failure(
                reason_code="CRITICAL_CUSTOMER_CONTEXT_INCOMPLETE",
                path="/customer_context",
                message=("三轮补全后仍缺少会影响方案正确性或风险判断的客户信息。"),
                actual_values=assessment.unresolved_high_risk_paths,
                suggestion="补齐资料后由销售人员启动一个新任务。",
            )
        next_round = state.completed_rounds + 1
        return SkillNeedsInput(
            requests=(
                InputRequest(
                    path="/customer_context_answer",
                    prompt=_customer_context_questions(
                        draft=draft,
                        unresolved_paths=assessment.unresolved_high_risk_paths,
                        round_number=next_round,
                    ),
                    reason=(
                        "这些高风险字段会影响初步可投性、产品选择、保额或预算，不能按"
                        "未确认假设继续。"
                    ),
                    sensitive=True,
                ),
            ),
            continuation_state=state.model_dump(mode="json"),
        )

    if state.annual_budget is None:
        raise ValueError("critical assessment accepted without an annual budget")
    working = build_working_customer_snapshot(state=state)
    output = CustomerContextCompletionOutput(
        working_customer_context=working,
        customer_type_assessment=state.customer_type_assessment,
        focus_topic=state.focus_topic,
        annual_budget=state.annual_budget,
        assumptions=state.assumptions,
        critical_field_assessment=assessment,
        completed_rounds=state.completed_rounds,
    )
    return SkillCandidate(output=output.model_dump(mode="json"))


_MEMBER_FIELD_TOKENS: dict[str, tuple[str, ...]] = {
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

_FINANCIAL_FIELD_TOKENS: dict[str, tuple[str, ...]] = {
    "annual_income": ("年收入", "收入", "annual income"),
    "monthly_expenses": ("月支出", "支出", "monthly expenses"),
    "liabilities": ("负债", "贷款", "liabilities"),
    "liquid_assets": ("流动资产", "现金", "liquid assets"),
    "non_liquid_assets": ("非流动资产", "固定资产", "non-liquid assets"),
    "income_stability": ("收入稳定", "收入波动", "income stability"),
    "income_structure": ("收入结构", "income structure"),
}

_COVERAGE_DIMENSION_TOKENS: dict[str, tuple[str, ...]] = {
    "disease": ("重疾", "疾病", "disease"),
    "medical": ("医疗", "medical"),
    "disability": ("意外", "伤残", "disability"),
    "long_term_care": ("长期护理", "护理", "long term care"),
    "death": ("身故", "寿险", "death"),
    "wealth_management": ("财富管理", "理财", "wealth"),
    "retirement_savings": ("养老", "退休", "retirement"),
    "legacy_reserve": ("传承", "遗产", "legacy"),
}


def _mentions_any(instructions: str, tokens: tuple[str, ...]) -> bool:
    lowered = instructions.lower()
    return any(token.lower() in lowered for token in tokens)


def _assert_review_update_fields_explicit(
    *,
    change: object,
    instructions: str,
    profile: CustomerProfileFacts,
) -> None:
    """逐字段核对 Review 修改，不能只因为提到“成员”就放行整组联动修改。

    自然语言无法做到百分之百无歧义，但逐字段白名单至少能阻止最常见的自由发挥：例如
    销售人员只说“修改年龄”，AI 却同时改健康、职业和收入。无法证明被明确点名时直接
    拒绝当前 Candidate，保留上一版 Review 事实链。
    """

    missing_mentions: list[str] = []
    if isinstance(change, ReviewMemberChange):
        existing = next(
            (item for item in profile.members if item.id == change.update.member_id),
            None,
        )
        identity_tokens = (change.update.member_id,)
        if existing is not None:
            identity_tokens = (*identity_tokens, existing.name)
        elif change.update.name is not None:
            identity_tokens = (*identity_tokens, change.update.name)
        identity_explicit = _mentions_any(instructions, identity_tokens)
        if len(profile.members) == 1:
            identity_explicit = identity_explicit or _mentions_any(
                instructions, ("客户", "本人", "成员")
            )
        if existing is None:
            identity_explicit = identity_explicit and _mentions_any(
                instructions, ("新增", "添加", "加入", "new", "add")
            )
        if not identity_explicit:
            missing_mentions.append(f"member:{change.update.member_id}")
        for field_name in change.update.model_fields_set - {"member_id"}:
            tokens = _MEMBER_FIELD_TOKENS.get(field_name, (field_name,))
            if not _mentions_any(instructions, tokens):
                missing_mentions.append(f"member.{field_name}")
    elif isinstance(change, ReviewFinancialChange):
        for field_name in change.update.model_fields_set:
            tokens = _FINANCIAL_FIELD_TOKENS.get(field_name, (field_name,))
            if not _mentions_any(instructions, tokens):
                missing_mentions.append(f"financial.{field_name}")
    elif isinstance(change, ReviewCoverageNeedsChange):
        current = profile.coverage_needs
        if current is None:
            if not _mentions_any(instructions, ("保障需求", "保额", "coverage")):
                missing_mentions.append("coverage_needs")
        else:
            old_dimensions = current.by_dimension()
            for dimension, value in change.value.by_dimension().items():
                if value == old_dimensions[dimension]:
                    continue
                tokens = _COVERAGE_DIMENSION_TOKENS[dimension.value]
                if not _mentions_any(instructions, tokens):
                    missing_mentions.append(f"coverage_needs.{dimension.value}")
    else:
        kind_and_tokens = (
            (
                ReviewCustomerTypeChange,
                "customer_type",
                ("客户类型", "判型", "customer_type"),
            ),
            (
                ReviewFocusTopicChange,
                "focus_topic",
                ("关注主题", "咨询主题", "focus_topic"),
            ),
            (
                ReviewAnnualBudgetChange,
                "annual_budget",
                ("预算", "保费上限", "annual_budget"),
            ),
        )
        matched = False
        for change_type, field_name, tokens in kind_and_tokens:
            if isinstance(change, change_type):
                matched = True
                if not _mentions_any(instructions, tokens):
                    missing_mentions.append(field_name)
                break
        if not matched:
            raise TypeError("unsupported customer context review change")

    if missing_mentions:
        domain_failure(
            reason_code="UNREQUESTED_CUSTOMER_CONTEXT_REVIEW_CHANGE",
            path="/changes",
            message="Review Draft 修改了销售人员意见中没有明确点名的字段。",
            actual_values=tuple(missing_mentions),
            suggestion="只提交 instructions 明确要求修改的成员和具体字段。",
        )


def _apply_review_draft(
    *,
    base: CustomerContextCompletionOutput,
    draft: CustomerContextReviewDraft,
    instructions: str,
    candidate_revision: int,
) -> ConfirmedCustomerContextSnapshot:
    """只应用 Review 明确点名的任务内字段，再重新计算关键字段和保护 fingerprint。"""

    profile = base.working_customer_context.profile
    members = list(profile.members)
    financial = profile.financial
    customer_type = base.customer_type_assessment.selected_type
    focus_topic = base.focus_topic
    annual_budget = base.annual_budget

    for change in draft.changes:
        _assert_review_update_fields_explicit(
            change=change,
            instructions=instructions,
            profile=profile,
        )
        if isinstance(change, ReviewMemberChange):
            payload = change.update.model_dump(
                mode="python", exclude_unset=True, exclude={"member_id"}
            )
            index = next(
                (
                    item_index
                    for item_index, item in enumerate(members)
                    if item.id == change.update.member_id
                ),
                None,
            )
            if index is None:
                if payload.get("name") is None or payload.get("relationship") is None:
                    domain_failure(
                        reason_code="NEW_TASK_MEMBER_IDENTITY_INCOMPLETE",
                        path=f"/changes/member/{change.update.member_id}",
                        message="Review 新增成员时必须提供姓名和关系。",
                    )
                members.append(
                    FamilyMember.model_validate(
                        {"id": change.update.member_id, **payload}
                    )
                )
            else:
                merged = {
                    **members[index].model_dump(mode="python"),
                    **payload,
                }
                members[index] = FamilyMember.model_validate(merged)
        elif isinstance(change, ReviewFinancialChange):
            financial = FinancialProfile.model_validate(
                {
                    **financial.model_dump(mode="python"),
                    **change.update.model_dump(mode="python", exclude_unset=True),
                }
            )
        elif isinstance(change, ReviewCoverageNeedsChange):
            profile = profile.model_copy(update={"coverage_needs": change.value})
        elif isinstance(change, ReviewCustomerTypeChange):
            customer_type = change.value
        elif isinstance(change, ReviewFocusTopicChange):
            focus_topic = change.value
        elif isinstance(change, ReviewAnnualBudgetChange):
            annual_budget = change.value

    profile = CustomerProfileFacts.model_validate(
        {
            **profile.model_dump(mode="python"),
            "members": [item.model_dump(mode="python") for item in members],
            "financial": financial.model_dump(mode="python"),
            "customer_type": customer_type.model_dump(mode="python"),
            "focus_topic": focus_topic.model_dump(mode="python"),
        }
    )
    candidates = base.customer_type_assessment.candidates
    if not any(item.customer_type == customer_type for item in candidates):
        candidates = (
            CustomerTypeCandidate(
                customer_type=customer_type,
                confidence=Decimal(1),
                reasoning="销售人员在客户上下文 Review 中明确修改并确认。",
            ),
            *candidates[:2],
        )
    type_assessment = CustomerTypeAssessment(
        selected_type=customer_type,
        candidates=candidates,
        confidence=Decimal(1),
        confirmed=True,
        reasoning="销售人员通过当前客户上下文 Review 确认。",
    )
    state = CustomerContextCompletionState(
        profile=profile,
        field_states=build_field_states(
            profile=profile,
            answered_member_ids={item.id for item in members},
            customer_type_confirmed=True,
            focus_topic_confirmed=True,
            budget_confirmed=True,
            annual_budget=annual_budget,
        ),
        customer_type_assessment=type_assessment,
        focus_topic=focus_topic,
        focus_topic_confirmed=True,
        annual_budget=annual_budget,
        annual_budget_confirmed=True,
        assumptions=base.assumptions,
        completed_rounds=base.completed_rounds,
        last_applied_answer_round=base.completed_rounds,
    )
    assessment = assess_critical_fields(state)
    if assessment.unresolved_high_risk_paths:
        domain_failure(
            reason_code="CUSTOMER_CONTEXT_REVIEW_INVALID",
            path="/changes",
            message="Review 修改后重新出现高风险缺失字段，不能提交该 Candidate。",
            actual_values=assessment.unresolved_high_risk_paths,
        )
    working_payload = {
        "profile": profile.model_dump(mode="json"),
        "field_states": [item.model_dump(mode="json") for item in state.field_states],
        "candidate_revision": candidate_revision,
    }
    working = WorkingCustomerContextSnapshot(
        snapshot_id=stable_id("working-context-review", working_payload),
        revision=base.working_customer_context.revision
        + max(0, candidate_revision - 1),
        customer_id=profile.customer_id,
        profile=profile,
        field_states=state.field_states,
        fingerprint=fingerprint(working_payload),
    )
    confirmed_id = stable_id(
        "confirmed-context",
        working.snapshot_id,
        customer_type,
        focus_topic,
        annual_budget,
        candidate_revision,
    )
    result = ConfirmedCustomerContextSnapshot(
        working_customer_context=working,
        customer_type_assessment=type_assessment,
        focus_topic=focus_topic,
        annual_budget=annual_budget,
        assumptions=base.assumptions,
        critical_field_assessment=assessment,
        completed_rounds=base.completed_rounds,
        confirmed_context_id=confirmed_id,
        confirmed_revision=candidate_revision,
        protected_context_fingerprint="0" * 64,
        review_candidate_revision=candidate_revision,
    )
    return result.model_copy(
        update={"protected_context_fingerprint": protected_context_fingerprint(result)}
    )


def _review_customer_context_handler(
    context: SkillExecutionContext,
) -> SkillExecutionResult:
    """形成 M6 Review Candidate；revise 时只应用销售人员明确点名的任务字段。"""

    draft = CustomerContextReviewDraft.model_validate(context.prepared_input)
    feedback = context.iteration_feedback
    if feedback is None:
        base = cast(
            CustomerContextCompletionOutput,
            _dependency(context, _M5, CustomerContextCompletionOutput),
        )
        # 首个 Candidate 不需要 AI 重写任何字段。即使模型多填了 changes，Handler 也不
        # 采用，避免在人工提出意见前出现隐蔽联动修改。
        instructions = ""
        effective_draft = CustomerContextReviewDraft(
            changes=(), reasoning=draft.reasoning
        )
    else:
        previous = ConfirmedCustomerContextSnapshot.model_validate(
            feedback.previous_candidate
        )
        base = CustomerContextCompletionOutput(
            working_customer_context=previous.working_customer_context,
            customer_type_assessment=previous.customer_type_assessment,
            focus_topic=previous.focus_topic,
            annual_budget=previous.annual_budget,
            assumptions=previous.assumptions,
            critical_field_assessment=previous.critical_field_assessment,
            completed_rounds=previous.completed_rounds,
        )
        instructions = feedback.instructions
        effective_draft = draft
    result = _apply_review_draft(
        base=base,
        draft=effective_draft,
        instructions=instructions,
        candidate_revision=context.iteration_number,
    )
    return SkillCandidate(output=result.model_dump(mode="json"))


def _customer_context_review_prompt(context: EvaluationContext) -> ReviewRequest:
    """完整展示 M6 Candidate，明确修改边界和最多三个 Candidate。"""

    candidate = ConfirmedCustomerContextSnapshot.model_validate(context.candidate)
    return ReviewRequest(
        prompt=(
            "请审核本次任务补全后的客户信息快照。接受后，客户事实、客户类型、关注主题"
            "和预算将在后续两个 Subworkflow 中保持不变；这里只更新任务快照，不写回正式"
            "客户档案。\n\n"
            f"客户档案快照：\n{canonical_json(candidate.working_customer_context.profile)}\n\n"
            f"客户类型：{canonical_json(candidate.customer_type_assessment)}\n"
            f"关注主题：{canonical_json(candidate.focus_topic)}\n"
            f"年度预算：{canonical_json(candidate.annual_budget)}\n"
            f"假设：{canonical_json(candidate.assumptions)}\n"
            f"关键字段检查：{canonical_json(candidate.critical_field_assessment)}\n\n"
            "请选择接受、明确说明要修改的字段，或拒绝结束当前任务。"
        ),
        risk=(
            "本 Review 最多产生 3 个 Candidate；修改意见只能改变明确点名的任务内字段。"
        ),
        candidate_revision=context.candidate_revision,
    )


def _objective_handoff(
    context: SubworkflowInputMapperContext,
) -> SubworkflowInputMapperResult:
    """M7 只复制已确认上下文、保单快照、as_of 和固定预算容差系数。"""

    confirmed = ConfirmedCustomerContextSnapshot.model_validate(
        context.dependency_outputs[_M6]
    )
    policies = ExistingPolicyLoadOutput.model_validate(
        context.dependency_outputs[_M2]
    ).normalized_snapshot
    parent_input = PlanRecommendationTaskInputV15.model_validate(context.input_data)
    child = ObjectivePlanWorkflowInput(
        confirmed_customer_context=confirmed,
        existing_policy_snapshot=policies,
        as_of=parent_input.as_of,
    )
    return SubworkflowInputMapperResult(
        action=StepAgentAction.EXECUTE,
        child_input=child.model_dump(mode="json"),
        decision_reason="逐字段复制已经确认的客户上下文和冻结存量保单快照。",
    )


def _subjective_handoff(
    context: SubworkflowInputMapperContext,
) -> SubworkflowInputMapperResult:
    """M8 从三项直接依赖精确装配主观调整 child 输入。"""

    confirmed = ConfirmedCustomerContextSnapshot.model_validate(
        context.dependency_outputs[_M6]
    )
    policies = ExistingPolicyLoadOutput.model_validate(
        context.dependency_outputs[_M2]
    ).normalized_snapshot
    objective = ObjectiveInsurancePlanResult.model_validate(
        context.dependency_outputs[_M7]
    )
    parent_input = PlanRecommendationTaskInputV15.model_validate(context.input_data)
    child = SubjectiveAdjustmentWorkflowInput(
        confirmed_customer_context=confirmed,
        existing_policy_snapshot=policies,
        objective_result=objective,
        as_of=parent_input.as_of,
    )
    return SubworkflowInputMapperResult(
        action=StepAgentAction.EXECUTE,
        child_input=child.model_dump(mode="json"),
        decision_reason=(
            "逐字段复制已确认客户上下文、父任务冻结保单和已审核客观方案。"
        ),
    )


def _existing_policy_position_handler(
    context: SkillExecutionContext,
) -> SkillExecutionResult:
    """O1 把 AI 判断与确定性 KEEP 动作和未来保费基础合并。"""

    child_input = _objective_input(context)
    draft = ExistingPolicyPositionDraft.model_validate(context.prepared_input)
    result = build_existing_policy_position(
        snapshot=child_input.existing_policy_snapshot,
        draft=draft,
    )
    return SkillCandidate(output=result.model_dump(mode="json"))


def _preliminary_insurability_handler(
    context: SkillExecutionContext,
) -> SkillExecutionResult:
    """O2 生成“初步可投性判断”，不输出正式核保结论。"""

    child_input = _objective_input(context)
    draft = PreliminaryInsurabilityAssessmentDraft.model_validate(
        context.prepared_input
    )
    result = formalize_preliminary_insurability(
        draft=draft,
        profile=child_input.confirmed_customer_context.working_customer_context.profile,
    )
    return SkillCandidate(output=result.model_dump(mode="json"))


def _previous_objective_result(
    context: SkillExecutionContext,
) -> ObjectiveInsurancePlanResult | None:
    feedback = context.iteration_feedback
    if feedback is None or not feedback.previous_candidate:
        return None
    return ObjectiveInsurancePlanResult.model_validate(feedback.previous_candidate)


def _product_offer_snapshot_handler(
    context: SkillExecutionContext,
) -> SkillExecutionResult:
    """O3 从临时本地目录生成首个快照，后续 Run 只复用同一快照。"""

    child_input = _objective_input(context)
    EmptySkillInput.model_validate(context.prepared_input)
    previous = _previous_objective_result(context)
    local_snapshot = build_local_product_offer_snapshot(as_of=child_input.as_of)
    if previous is None:
        snapshot = local_snapshot
    else:
        previous_snapshot = previous.product_offer_snapshot
        if (
            previous_snapshot.snapshot_id != local_snapshot.snapshot_id
            or previous_snapshot.fingerprint != local_snapshot.fingerprint
            or previous_snapshot.as_of != local_snapshot.as_of
        ):
            domain_failure(
                reason_code="PRODUCT_SNAPSHOT_FROZEN_VALUE_MISMATCH",
                path="/product_offer_snapshot",
                message="同一根任务的产品快照与当前 V15 本地目录不一致，不能静默替换。",
                actual_values=(
                    previous_snapshot.snapshot_id,
                    previous_snapshot.fingerprint,
                ),
                allowed_values=(local_snapshot.snapshot_id, local_snapshot.fingerprint),
            )
        snapshot = previous_snapshot
    return SkillCandidate(output=snapshot.model_dump(mode="json"))


def _objective_plan_handler(context: SkillExecutionContext) -> SkillExecutionResult:
    """O4 合并 G04/G05 和基础 G07，把 AI Draft 装配成完整客观方案。"""

    child_input = _objective_input(context)
    draft = ObjectivePlanDraft.model_validate(context.prepared_input)
    existing = cast(
        ExistingPolicyPosition,
        _dependency(context, _O1, ExistingPolicyPosition),
    )
    products = cast(
        ProductOfferSnapshot,
        _dependency(context, _O3, ProductOfferSnapshot),
    )
    previous = _previous_objective_result(context)
    plan = assemble_plan(
        draft=draft,
        source="objective",
        context=child_input.confirmed_customer_context,
        policies=child_input.existing_policy_snapshot,
        product_snapshot=products,
        existing_position=existing,
        previous_plan=(previous.plan if previous else None),
        source_step_id=_O4,
    )
    output = ObjectivePlanCandidate(
        plan=plan,
        validation_warnings=plan.validation_warnings,
    )
    return SkillCandidate(output=output.model_dump(mode="json"))


def _calculate_objective_premium_handler(
    context: SkillExecutionContext,
) -> SkillExecutionResult:
    """O5 明确计算 G06，Evaluator 不重复生成任何金额。"""

    child_input = _objective_input(context)
    plan = cast(
        ObjectivePlanCandidate,
        _dependency(context, _O4, ObjectivePlanCandidate),
    ).plan
    result = calculate_premium(
        policies=child_input.existing_policy_snapshot,
        plan=plan,
        budget=child_input.confirmed_customer_context.annual_budget,
    )
    return SkillCandidate(output=result.model_dump(mode="json"))


def _assemble_objective_result_handler(
    context: SkillExecutionContext,
) -> SkillExecutionResult:
    """O6 只装配同一 Run 已完成的五项结果，不生成新业务判断。"""

    child_input = _objective_input(context)
    existing = cast(
        ExistingPolicyPosition,
        _dependency(context, _O1, ExistingPolicyPosition),
    )
    insurability = cast(
        PreliminaryInsurabilityAssessment,
        _dependency(context, _O2, PreliminaryInsurabilityAssessment),
    )
    products = cast(
        ProductOfferSnapshot,
        _dependency(context, _O3, ProductOfferSnapshot),
    )
    plan_candidate = cast(
        ObjectivePlanCandidate,
        _dependency(context, _O4, ObjectivePlanCandidate),
    )
    premium = cast(
        PremiumCalculationResult,
        _dependency(context, _O5, PremiumCalculationResult),
    )
    warnings = tuple(
        dict.fromkeys(
            (*plan_candidate.validation_warnings, *premium.validation_warnings)
        )
    )
    result = ObjectiveInsurancePlanResult(
        run_revision=context.task.workflow_iteration or 1,
        existing_policy_position=existing,
        preliminary_insurability=insurability,
        product_offer_snapshot=products,
        plan=plan_candidate.plan,
        premium_calculation=premium,
        validation_warnings=warnings,
        snapshot_references=(
            snapshot_reference(
                kind="confirmed_customer_context",
                snapshot_id=child_input.confirmed_customer_context.confirmed_context_id,
                revision=child_input.confirmed_customer_context.confirmed_revision,
                value=child_input.confirmed_customer_context,
            ),
            snapshot_reference(
                kind="existing_policy_snapshot",
                snapshot_id=child_input.existing_policy_snapshot.snapshot_id,
                revision=child_input.existing_policy_snapshot.revision,
                value=child_input.existing_policy_snapshot,
            ),
            snapshot_reference(
                kind="product_offer_snapshot",
                snapshot_id=products.snapshot_id,
                revision=products.revision,
                value=products,
            ),
        ),
    )
    return SkillCandidate(output=result.model_dump(mode="json"))


def _evaluation_issue(
    code: str, message: str, *, path: str | None = None
) -> EvaluationIssue:
    return EvaluationIssue(
        code=code,
        message=message,
        path=path,
        severity=EvaluationIssueSeverity.ERROR,
    )


def _objective_constraint_evaluator(
    context: EvaluationContext,
) -> EvaluationOutcome:
    """只读取 O5 金额和正式结果，决定重跑完整客观 Workflow 还是进入 Review。"""

    candidate = ObjectiveInsurancePlanResult.model_validate(context.candidate)
    premium = candidate.premium_calculation
    if not candidate.plan.products:
        return EvaluationOutcome(
            evaluation_id=context.evaluation_id,
            evaluator=_OBJECTIVE_RULE.ref,
            verdict=EvaluationVerdict.FAIL,
            reason="客观方案没有任何可选产品。",
            issues=(
                _evaluation_issue(
                    "NO_ELIGIBLE_PRODUCTS",
                    "客观方案没有任何产品，不能形成正式结果。",
                    path="/plan/products",
                ),
            ),
            candidate_revision=context.candidate_revision,
            progress_signature=candidate.plan.fingerprint,
        )
    if premium.total_annual_premium > premium.tolerated_maximum_amount:
        if (
            premium.existing_future_annualized_premium
            > premium.tolerated_maximum_amount
        ):
            return EvaluationOutcome(
                evaluation_id=context.evaluation_id,
                evaluator=_OBJECTIVE_RULE.ref,
                verdict=EvaluationVerdict.NEEDS_HUMAN,
                reason=(
                    f"已有未来年度保费本身已经超过 {BUDGET_TOLERANCE_FACTOR} 容忍上限，"
                    "自动重做新增方案无法"
                    "消除该事实，需要销售人员决定结束或接受当前信息后另开任务。"
                ),
                issues=(
                    _evaluation_issue(
                        "EXISTING_PREMIUM_ALREADY_OVER_TOLERANCE",
                        "已有未来年度保费已超过预算容忍上限。",
                        path="/premium_calculation/existing_future_annualized_premium",
                    ),
                ),
                candidate_revision=context.candidate_revision,
                progress_signature=candidate.plan.fingerprint,
            )
        gap = premium.total_annual_premium - premium.tolerated_maximum_amount
        return EvaluationOutcome(
            evaluation_id=context.evaluation_id,
            evaluator=_OBJECTIVE_RULE.ref,
            verdict=EvaluationVerdict.ITERATE,
            reason=(
                f"方案年度总保费超过 {BUDGET_TOLERANCE_FACTOR} 容忍上限，"
                "需要重做完整客观方案。"
            ),
            instructions=(
                f"保持客户事实、主题、预算和 ProductOfferSnapshot 不变，减少新增年度保费"
                f"至少 {gap} 元；下一轮继续复用已冻结的 ProductOfferSnapshot。"
            ),
            issues=(
                _evaluation_issue(
                    "OBJECTIVE_PLAN_BUDGET_TOLERANCE_EXCEEDED",
                    f"年度总保费超过容忍上限 {gap} 元。",
                    path="/premium_calculation/total_annual_premium",
                ),
            ),
            candidate_revision=context.candidate_revision,
            progress_signature=candidate.plan.fingerprint,
        )
    return EvaluationOutcome(
        evaluation_id=context.evaluation_id,
        evaluator=_OBJECTIVE_RULE.ref,
        verdict=EvaluationVerdict.NEEDS_HUMAN,
        reason="客观方案通过确定性硬边界，进入销售人员完整 Review。",
        candidate_revision=context.candidate_revision,
        progress_signature=candidate.plan.fingerprint,
    )


def _render_plan_products(plan: InsurancePlanSnapshot) -> str:
    """逐项渲染产品、成员、责任、保额、保费和期限，不能只展示数量。"""

    lines: list[str] = []
    for index, item in enumerate(plan.products, start=1):
        lines.append(
            f"{index}. {item.insurer}｜{item.product_name}｜被保险人："
            f"{item.insured_member_name}｜投保人：{item.policyholder_member_name}｜"
            f"责任：{'、'.join(item.responsibilities)}｜保额：{item.insured_amount} 元｜"
            f"年度保费：{item.annualized_premium} 元｜保障期：{item.coverage_term}｜"
            f"缴费期：{item.payment_term_years} 年｜缴费方式：{item.payment_frequency.value}"
        )
    return "\n".join(lines)


def _objective_review_prompt(context: EvaluationContext) -> ReviewRequest:
    candidate = ObjectiveInsurancePlanResult.model_validate(context.candidate)
    premium = candidate.premium_calculation
    return ReviewRequest(
        prompt=(
            "请审核完整客观保险方案。G03 仅为初步可投性判断，不是正式核保结论。\n\n"
            f"存量处置：{canonical_json(candidate.existing_policy_position)}\n\n"
            f"初步可投性判断：{canonical_json(candidate.preliminary_insurability)}\n\n"
            f"产品与方案明细：\n{_render_plan_products(candidate.plan)}\n\n"
            f"已有未来年度保费：{premium.existing_future_annualized_premium} 元\n"
            f"新增年度保费：{premium.candidate_new_annualized_premium} 元\n"
            f"合计年度保费：{premium.total_annual_premium} 元\n"
            f"预算上限：{premium.budget_maximum_amount} 元\n"
            f"{BUDGET_TOLERANCE_FACTOR} 容忍上限："
            f"{premium.tolerated_maximum_amount} 元\n"
            f"超原预算金额：{premium.over_budget_amount} 元；比例："
            f"{premium.over_budget_ratio}\n"
            f"警告：{canonical_json(candidate.validation_warnings)}\n\n"
            "请选择接受、给出明确修改意见以重做完整客观方案，或拒绝结束任务。"
        ),
        risk=(
            "客观方案最多 3 个完整 Workflow Run；修改时产品快照保持冻结，不会重新生成。"
        ),
        candidate_revision=context.candidate_revision,
    )


def _claim_scenario_handler(context: SkillExecutionContext) -> SkillExecutionResult:
    """S1 解析短证据 ID，形成固定两情景结果，严禁冒充正式理赔结论。

    这里同时连接模型输入、确定性证据目录和正式输出：`ClaimScenarioAnalysisDraft` 负责
    收住模型字段，`build_claim_scenario_evidence_bundle` 提供本轮可引用的事实，
    `formalize_claim_scenarios` 负责最终校验和引用解析。三者缺一不可；如果只在 Prompt
    中说明 `death` 的保守策略，却跳过 Handler 校验，模型仍可能在健康资料不足时提交强
    结论并污染后续方案调整。
    """

    child_input = _subjective_input(context)
    draft = ClaimScenarioAnalysisDraft.model_validate(context.prepared_input)
    # 首个 Run 检查已确认的客观方案；后续 Run 检查上一版调整方案。否则 S1 每次都对
    # objective result 重复给出同一个冲突，S3 即使已经改掉相关产品或责任，也永远无法
    # 让五轮 Workflow 收敛。
    plan_to_check = resolve_claim_scenario_plan(
        child_input,
        context.iteration_feedback,
    )
    # projector 和 Handler 共用 ``build_claim_scenario_evidence_bundle``。模型看到的短 ID
    # 与这里的正式引用目录因此来自同一段确定性代码，不会出现 Prompt 展示一个目录、
    # Handler 又按另一套规则校验的漂移。Handler 仍使用完整权威 child_input，并不依赖
    # 模型请求中那份精简 JSON 作为可信事实。
    evidence_bundle = build_claim_scenario_evidence_bundle(
        workflow_input=child_input,
        plan=plan_to_check,
        feedback=context.iteration_feedback,
    )
    result = formalize_claim_scenarios(
        draft=draft,
        evidence_bundle=evidence_bundle,
    )
    return SkillCandidate(output=result.model_dump(mode="json"))


def _structure_options_handler(
    context: SkillExecutionContext,
) -> SkillExecutionResult:
    """S2 给出 G07 主观结构建议，不机械要求每个维度都输出。"""

    _subjective_input(context)
    draft = StructureAdjustmentOptionsDraft.model_validate(context.prepared_input)
    result = formalize_structure_options(draft)
    return SkillCandidate(output=result.model_dump(mode="json"))


def _previous_subjective_result(
    context: SkillExecutionContext,
) -> AdjustedInsurancePlanResult | None:
    feedback = context.iteration_feedback
    if feedback is None or not feedback.previous_candidate:
        return None
    return AdjustedInsurancePlanResult.model_validate(feedback.previous_candidate)


def _adjusted_plan_handler(context: SkillExecutionContext) -> SkillExecutionResult:
    """S3 调整所有业务方案字段，但 Tool Schema 根本不包含保护字段和系统合计。"""

    child_input = _subjective_input(context)
    draft = AdjustedPlanDraft.model_validate(context.prepared_input)
    structures = cast(
        StructureAdjustmentOptions,
        _dependency(context, _S2, StructureAdjustmentOptions),
    )
    previous = _previous_subjective_result(context)
    plan = assemble_plan(
        draft=draft,
        source="subjective",
        context=child_input.confirmed_customer_context,
        policies=child_input.existing_policy_snapshot,
        product_snapshot=child_input.objective_result.product_offer_snapshot,
        existing_position=child_input.objective_result.existing_policy_position,
        previous_plan=(previous.final_plan_candidate if previous else None),
        source_step_id=_S3,
    )
    candidate = build_adjusted_candidate(
        plan=plan,
        objective_plan=child_input.objective_result.plan,
        draft=draft,
        structure_options=structures,
    )
    return SkillCandidate(output=candidate.model_dump(mode="json"))


def _revalidate_adjusted_plan_handler(
    context: SkillExecutionContext,
) -> SkillExecutionResult:
    """S4 重新计算全部金额并复核保护字段、G03、G10、只加保和预算。"""

    child_input = _subjective_input(context)
    candidate = cast(
        AdjustedPlanCandidate,
        _dependency(context, _S3, AdjustedPlanCandidate),
    )
    claim_analysis = cast(
        ClaimScenarioAnalysis,
        _dependency(context, _S1, ClaimScenarioAnalysis),
    )
    result = build_adjusted_validation(
        context=child_input.confirmed_customer_context,
        policies=child_input.existing_policy_snapshot,
        product_snapshot=child_input.objective_result.product_offer_snapshot,
        candidate=candidate,
        preliminary_insurability=(
            child_input.objective_result.preliminary_insurability
        ),
        claim_analysis=claim_analysis,
    )
    if not result.protected_context_fingerprint_matches:
        domain_failure(
            reason_code="CONFIRMED_CONTEXT_MUTATION_FORBIDDEN",
            path="/confirmed_customer_context",
            message="主观调整期间已确认客户事实、主题或预算发生了变化。",
        )
    return SkillCandidate(output=result.model_dump(mode="json"))


def _assemble_adjusted_result_handler(
    context: SkillExecutionContext,
) -> SkillExecutionResult:
    """S5 装配完整 Candidate；Review 展示依赖这份强类型结果而不是自由摘要。"""

    claim_analysis = cast(
        ClaimScenarioAnalysis,
        _dependency(context, _S1, ClaimScenarioAnalysis),
    )
    structures = cast(
        StructureAdjustmentOptions,
        _dependency(context, _S2, StructureAdjustmentOptions),
    )
    candidate = cast(
        AdjustedPlanCandidate,
        _dependency(context, _S3, AdjustedPlanCandidate),
    )
    validation = cast(
        AdjustedPlanValidationResult,
        _dependency(context, _S4, AdjustedPlanValidationResult),
    )
    result = AdjustedInsurancePlanResult(
        run_revision=context.task.workflow_iteration or 1,
        final_plan_candidate=candidate.plan,
        changes_from_objective=candidate.changes,
        structure_adjustment_options=structures,
        adopted_structure_option_ids=candidate.adopted_structure_option_ids,
        unadopted_option_reasons=candidate.unadopted_option_reasons,
        claim_scenario_analysis=claim_analysis,
        validation=validation,
        assumptions=candidate.plan.assumptions,
        snapshot_references=validation.snapshot_references,
    )
    return SkillCandidate(output=result.model_dump(mode="json"))


def _subjective_constraint_evaluator(
    context: EvaluationContext,
) -> EvaluationOutcome:
    """决定主观方案重跑、失败或进入完整人工 Review。"""

    candidate = AdjustedInsurancePlanResult.model_validate(context.candidate)
    validation = candidate.validation
    if not validation.protected_context_fingerprint_matches:
        return EvaluationOutcome(
            evaluation_id=context.evaluation_id,
            evaluator=_SUBJECTIVE_RULE.ref,
            verdict=EvaluationVerdict.FAIL,
            reason="已确认客户事实、主题或预算发生变化。",
            issues=(
                _evaluation_issue(
                    "CONFIRMED_CONTEXT_MUTATION_FORBIDDEN",
                    "主观方案不得修改已确认上下文。",
                    path="/confirmed_customer_context",
                ),
            ),
            candidate_revision=context.candidate_revision,
            progress_signature=candidate.final_plan_candidate.fingerprint,
        )
    if validation.blocking_issues:
        instructions = (
            "保持客户事实、主题、预算、存量保单和 ProductOfferSnapshot 不变；只修改方案"
            "业务字段以消除以下问题：" + "；".join(validation.blocking_issues)
        )
        return EvaluationOutcome(
            evaluation_id=context.evaluation_id,
            evaluator=_SUBJECTIVE_RULE.ref,
            verdict=EvaluationVerdict.ITERATE,
            reason="调整方案仍存在可以通过修改方案解决的硬问题。",
            instructions=instructions,
            issues=tuple(
                _evaluation_issue(
                    issue.split(":", 1)[0],
                    issue,
                    path="/validation/blocking_issues",
                )
                for issue in validation.blocking_issues
            ),
            candidate_revision=context.candidate_revision,
            progress_signature=candidate.final_plan_candidate.fingerprint,
        )
    return EvaluationOutcome(
        evaluation_id=context.evaluation_id,
        evaluator=_SUBJECTIVE_RULE.ref,
        verdict=EvaluationVerdict.NEEDS_HUMAN,
        reason="调整方案通过确定性硬边界，进入销售人员完整 Review。",
        candidate_revision=context.candidate_revision,
        progress_signature=candidate.final_plan_candidate.fingerprint,
    )


def _subjective_review_prompt(context: EvaluationContext) -> ReviewRequest:
    candidate = AdjustedInsurancePlanResult.model_validate(context.candidate)
    validation = candidate.validation
    return ReviewRequest(
        prompt=(
            "请审核阶段四调整后的完整保险方案。可以要求修改全部业务方案字段，但不能"
            "修改已经确认的客户事实、关注主题和预算；如需改变后者，请结束后新建任务。\n\n"
            f"G07 结构建议：{canonical_json(candidate.structure_adjustment_options)}\n\n"
            f"G10 理赔情景核验：{canonical_json(candidate.claim_scenario_analysis)}\n\n"
            f"与客观方案的变化：{canonical_json(candidate.changes_from_objective)}\n\n"
            f"完整产品明细：\n{_render_plan_products(candidate.final_plan_candidate)}\n\n"
            f"已有未来年度保费：{validation.existing_future_annualized_premium} 元\n"
            f"调整后新增年度保费：{validation.adjusted_new_annualized_premium} 元\n"
            f"合计年度保费：{validation.total_annual_premium} 元\n"
            f"预算上限：{validation.budget_maximum_amount} 元；"
            f"{BUDGET_TOLERANCE_FACTOR} 容忍上限："
            f"{validation.tolerated_maximum_amount} 元\n"
            f"超原预算金额：{validation.over_budget_amount} 元；比例："
            f"{validation.over_budget_ratio}\n"
            f"警告：{canonical_json(validation.validation_warnings)}\n\n"
            "请选择接受、给出明确方案修改意见，或拒绝结束当前任务。"
        ),
        risk="主观调整最多 5 个完整 Workflow Run；不会返回阶段二修改客户上下文。",
        candidate_revision=context.candidate_revision,
    )


def _dedupe_assumptions(
    *groups: tuple[PlanAssumption, ...],
) -> tuple[PlanAssumption, ...]:
    by_id: dict[str, PlanAssumption] = {}
    for group in groups:
        for item in group:
            by_id.setdefault(item.assumption_id, item)
    return tuple(by_id.values())


def _assemble_final_deliverable_handler(
    context: SkillExecutionContext,
) -> SkillExecutionResult:
    """M9 保留已审核方案原值，只生成 S07 话术和 M04 下一步行动。"""

    task_input = _main_input(context)
    draft = FinalDeliverableDraft.model_validate(context.prepared_input)
    confirmed = cast(
        ConfirmedCustomerContextSnapshot,
        _dependency(context, _M6, ConfirmedCustomerContextSnapshot),
    )
    policy_output = cast(
        ExistingPolicyLoadOutput,
        _dependency(context, _M2, ExistingPolicyLoadOutput),
    )
    objective = cast(
        ObjectiveInsurancePlanResult,
        _dependency(context, _M7, ObjectiveInsurancePlanResult),
    )
    adjusted = cast(
        AdjustedInsurancePlanResult,
        _dependency(context, _M8, AdjustedInsurancePlanResult),
    )
    if (
        adjusted.final_plan_candidate.customer_context_id
        != confirmed.confirmed_context_id
    ):
        domain_failure(
            reason_code="FINAL_RESULT_CONTEXT_REFERENCE_MISMATCH",
            path="/final_plan/customer_context_id",
            message="最终方案引用的客户上下文与主任务已确认快照不一致。",
        )
    expected_plan_line_ids = tuple(
        item.plan_line_id for item in adjusted.final_plan_candidate.products
    )
    submitted_explanations = draft.sales_conversation_script.product_explanations
    submitted_plan_line_ids = tuple(item.plan_line_id for item in submitted_explanations)
    duplicate_plan_line_ids = tuple(
        plan_line_id
        for plan_line_id in dict.fromkeys(submitted_plan_line_ids)
        if submitted_plan_line_ids.count(plan_line_id) > 1
    )
    unknown_plan_line_ids = tuple(
        plan_line_id
        for plan_line_id in dict.fromkeys(submitted_plan_line_ids)
        if plan_line_id not in set(expected_plan_line_ids)
    )
    missing_plan_line_ids = tuple(
        plan_line_id
        for plan_line_id in expected_plan_line_ids
        if plan_line_id not in set(submitted_plan_line_ids)
    )
    if duplicate_plan_line_ids or unknown_plan_line_ids or missing_plan_line_ids:
        domain_failure(
            reason_code="FINAL_PRODUCT_EXPLANATIONS_PLAN_LINE_SET_MISMATCH",
            path="/sales_conversation_script/product_explanations",
            message=(
                "产品解释必须为最终方案的每个 plan_line_id 恰好提交一条；"
                "不能重复、遗漏或引用未知产品行。"
            ),
            actual_values=(
                f"duplicate={duplicate_plan_line_ids}",
                f"unknown={unknown_plan_line_ids}",
                f"missing={missing_plan_line_ids}",
            ),
            allowed_values=expected_plan_line_ids,
        )
    explanation_by_plan_line_id = {
        item.plan_line_id: item.explanation for item in submitted_explanations
    }
    script_payload = draft.sales_conversation_script.model_dump(mode="python")
    # 模型可以任意排列解释，但最终结果按可信方案 products 的顺序装配，并保留
    # plan_line_id；调用方无需依赖自然语言顺序猜测哪段话对应哪条产品行。
    script_payload["product_explanations"] = [
        {
            "plan_line_id": plan_line_id,
            "explanation": explanation_by_plan_line_id[plan_line_id],
        }
        for plan_line_id in expected_plan_line_ids
    ]
    actions = tuple(
        NextAction(
            **item.model_dump(),
            action_id=stable_id(
                "next-action",
                task_input.customer_id,
                index,
                item.action,
                item.question_or_material,
            ),
            priority=index,
        )
        for index, item in enumerate(draft.next_actions, start=1)
    )
    references_by_key = {
        (item.kind, item.snapshot_id, item.revision): item
        for item in (
            *objective.snapshot_references,
            *adjusted.snapshot_references,
            snapshot_reference(
                kind="existing_policy_snapshot",
                snapshot_id=policy_output.normalized_snapshot.snapshot_id,
                revision=policy_output.normalized_snapshot.revision,
                value=policy_output.normalized_snapshot,
            ),
        )
    }
    assumptions = _dedupe_assumptions(
        confirmed.assumptions,
        objective.plan.assumptions,
        adjusted.assumptions,
    )
    warnings = tuple(
        dict.fromkeys(
            (
                *objective.validation_warnings,
                *adjusted.validation.validation_warnings,
                *adjusted.final_plan_candidate.validation_warnings,
            )
        )
    )
    result = FinalInsurancePlanDeliverable(
        customer_id=task_input.customer_id,
        generated_at=utc_now(),
        final_plan=adjusted.final_plan_candidate,
        sales_conversation_script=SalesConversationScript.model_validate(script_payload),
        assumption_ledger=assumptions,
        next_actions=actions,
        validation_warnings=warnings,
        snapshot_references=tuple(references_by_key.values()),
    )
    return SkillCandidate(output=result.model_dump(mode="json"))


def _skill_binding(
    *,
    name: str,
    description: str,
    input_model: type[BaseModel],
    output_model: type[BaseModel],
    side_effect: SideEffectLevel,
    handler: object,
    model_context_model: type[BaseModel] | None = None,
    model_context_projector: WorkflowModelContextProjector | None = None,
) -> SkillBinding:
    """用同一版本、封闭 Tool 合同和可选模型输入 projector 建立局部绑定。"""

    return bind_skill(
        SkillDefinition(
            name=name,
            version=PLAN_RECOMMENDATION_SKILL_VERSION,
            description=description,
            input_model=cast(type, input_model),
            output_model=cast(type, output_model),
            side_effect=side_effect,
        ),
        cast(object, handler),
        model_context_model=model_context_model,
        model_context_projector=model_context_projector,
    )


def _main_skill_bindings(
    existing_policy_source: ExistingPolicySnapshotSource,
) -> tuple[SkillBinding, ...]:
    """主 Workflow 只看见九个主 Node 实际使用的六个 Skill。"""

    return (
        _skill_binding(
            name="insurance-plan-load-customer-profile",
            description="从 TaskMemoryContext 读取并冻结正式客户档案，不刷新、不写回。",
            input_model=EmptySkillInput,
            output_model=StoredCustomerProfileSnapshot,
            side_effect=SideEffectLevel.READ,
            handler=_load_profile_handler,
        ),
        _skill_binding(
            name="insurance-plan-load-existing-policies",
            description=(
                "通过启动期配置的 HTTP API 读取当前客户在任务 as_of 下的存量保单，校验"
                "主体、日期和正式档案成员引用，并冻结 source_snapshot 与"
                " normalized_snapshot。API 失败时任务失败，不自动重试，也不回退 AI。"
            ),
            input_model=EmptySkillInput,
            output_model=ExistingPolicyLoadOutput,
            side_effect=SideEffectLevel.READ,
            handler=_build_load_existing_policies_handler(existing_policy_source),
        ),
        _skill_binding(
            name="insurance-plan-reconcile-loaded-context",
            description="确定性比较正式档案 policies 和存量保单快照。",
            input_model=EmptySkillInput,
            output_model=LoadedCustomerContextCandidate,
            side_effect=SideEffectLevel.NONE,
            handler=_reconcile_loaded_context_handler,
        ),
        _skill_binding(
            name="insurance-plan-review-loaded-context",
            description="组装加载结果并创建一次销售人员 Confirmation。",
            input_model=EmptySkillInput,
            output_model=ConfirmedLoadedCustomerContext,
            side_effect=SideEffectLevel.NONE,
            handler=_review_loaded_context_handler,
        ),
        _skill_binding(
            name="insurance-plan-complete-customer-context",
            description=(
                "完成 M01 客户判型、S01 主题锁定和 S02 保费水温。只提交 1～3 个客户类型"
                "候选、建议主题、当前缺失字段问题和低风险假设；不得把年龄、健康、收入、"
                "预算等推断直接标成确认事实。模型只使用 node_context 中的当前回答和恢复"
                "状态；最多三轮 Input 由 Handler 控制。"
            ),
            input_model=CustomerContextCompletionDraft,
            output_model=CustomerContextCompletionOutput,
            side_effect=SideEffectLevel.NONE,
            handler=_complete_customer_context_handler,
            model_context_model=CustomerContextModelContext,
            model_context_projector=project_customer_context_model_context,
        ),
        _skill_binding(
            name="insurance-plan-review-customer-context",
            description=(
                "首个 Candidate 提交空 changes；收到 iteration_feedback 后，只按销售人员"
                "明确点名的字段生成强类型修改。模型只使用 node_context 中的候选和白名单；"
                "不得联动未点名字段，不得写正式档案。本节点只审核 M5 已经完成的客户"
                "上下文，不再补充资料；未填写的非关键字段必须保留为空。"
            ),
            input_model=CustomerContextReviewDraft,
            output_model=ConfirmedCustomerContextSnapshot,
            side_effect=SideEffectLevel.NONE,
            handler=_review_customer_context_handler,
            model_context_model=CustomerContextReviewModelContext,
            model_context_projector=project_customer_context_review_model_context,
        ),
        _skill_binding(
            name="insurance-plan-assemble-final-deliverable",
            description=(
                "只根据 node_context 中的已审核方案、风险摘要和产品解释键生成销售人员使用"
                "的 S07 话术和 M04 下一步行动。product_explanations 必须按每个最终"
                "plan_line_id 提交一条；不得改写最终产品、保额、保费、客户事实或快照引用。"
            ),
            input_model=FinalDeliverableDraft,
            output_model=FinalInsurancePlanDeliverable,
            side_effect=SideEffectLevel.NONE,
            handler=_assemble_final_deliverable_handler,
            model_context_model=FinalDeliverableModelContext,
            model_context_projector=project_final_deliverable_model_context,
        ),
    )


def _objective_skill_bindings() -> tuple[SkillBinding, ...]:
    return (
        _skill_binding(
            name="insurance-plan-analyze-existing-policies",
            description=(
                "按 G02 分析存量保单、保障缺口和重复风险。只能引用当前快照 policy_id；"
                "模型只使用 node_context 的 API 权威保单证据和 evidence_gaps；不得提出退保"
                "或替换，KEEP 动作和金额由 Handler 生成。"
            ),
            input_model=ExistingPolicyPositionDraft,
            output_model=ExistingPolicyPosition,
            side_effect=SideEffectLevel.NONE,
            handler=_existing_policy_position_handler,
            model_context_model=ExistingPolicyPositionModelContext,
            model_context_projector=project_existing_policy_position_model_context,
        ),
        _skill_binding(
            name="insurance-plan-build-insurability-constraints",
            description=(
                "按成员和保障维度生成 G03 初步可投性判断，列出已知事实、未知项、可能"
                "影响、备选方向和预核保事项；只使用 node_context 中的成员事实和目标；"
                "不得声称正式核保通过。"
            ),
            input_model=PreliminaryInsurabilityAssessmentDraft,
            output_model=PreliminaryInsurabilityAssessment,
            side_effect=SideEffectLevel.NONE,
            handler=_preliminary_insurability_handler,
            model_context_model=PreliminaryInsurabilityModelContext,
            model_context_projector=project_preliminary_insurability_model_context,
        ),
        _skill_binding(
            name="insurance-plan-load-product-offers",
            description=(
                "由确定性 Handler 从 V15 本地临时中国平安产品目录生成首个 ProductOfferSnapshot；"
                "同一根任务后续 Run 复用第一次快照。该步骤不调用模型、不接受产品字段。"
            ),
            input_model=EmptySkillInput,
            output_model=ProductOfferSnapshot,
            side_effect=SideEffectLevel.NONE,
            handler=_product_offer_snapshot_handler,
        ),
        _skill_binding(
            name="insurance-plan-design-objective-plan",
            description=(
                "合并 G04/G05 和报价需要的基础 G07，选择冻结产品、成员、责任、保额、"
                "保障期、缴费期、投被保受结构和豁免。产品选择必须使用"
                "node_context.product_allocation_options 中的 product_option_id；"
                "该选项已绑定产品及其 coverage_dimensions，不得自行填写 offer_id 或"
                "allocation_keys。每条 product_selection 都必须与 coverage_allocations"
                " 逐条对齐：其 insured_member_id 必须相同，且所选 option 的每个"
                " coverage_dimensions 都必须在该被保险人的 allocation 中逐项存在；"
                "同一 insured_member_id 和同一 coverage_dimension 在整份 Draft 中只允许"
                "一条 coverage_allocation；多个 product_selection 共同承担该维度时必须"
                "复用同一条 allocation，不得按产品重复创建。"
                "提交前还要确认每个 allocation_key 在完整 coverage_allocations 中只出现一次；"
                "如果修正已有 allocation，必须替换原项，不要追加重复项。"
                "先建立匹配 allocation，再选择 product_option。缺少匹配项时应补充"
                " allocation 或改选 option，不得用其他成员或其他维度替代。"
                "coverage_allocations 中没有被 product_selection 承接的行可以保留，表示"
                "当前尚未覆盖的需求或参考位置；不要为了消除这类 warning 自动删除 allocation，"
                "也不要在 decision_reason 中声称所有 allocation 都已经由产品覆盖。"
                "不得填写产品名称、系统 ID、合计、premium 或 Evaluator 结论；"
                "只使用 node_context 的产品和约束。"
            ),
            input_model=ObjectivePlanDraft,
            output_model=ObjectivePlanCandidate,
            side_effect=SideEffectLevel.NONE,
            handler=_objective_plan_handler,
            model_context_model=ObjectivePlanModelContext,
            model_context_projector=project_objective_plan_model_context,
        ),
        _skill_binding(
            name="insurance-plan-calculate-objective-premium",
            description="按冻结保单和产品价格确定性计算 G06，不调用模型补金额。",
            input_model=EmptySkillInput,
            output_model=PremiumCalculationResult,
            side_effect=SideEffectLevel.NONE,
            handler=_calculate_objective_premium_handler,
        ),
        _skill_binding(
            name="insurance-plan-assemble-objective-result",
            description="确定性装配同一 Run 的客观方案正式 Candidate。",
            input_model=EmptySkillInput,
            output_model=ObjectiveInsurancePlanResult,
            side_effect=SideEffectLevel.NONE,
            handler=_assemble_objective_result_handler,
        ),
    )


def _subjective_skill_bindings() -> tuple[SkillBinding, ...]:
    return (
        _skill_binding(
            name="insurance-plan-analyze-claim-scenarios",
            description=(
                "只核验 death、renewal_failure 两个固定情景。Handler 会把每个情景固定"
                "应用到 node_context.scenario_subjects 中的全部被保险成员，模型不提交成员"
                "列表，也不能自行选择主客户。模型只能引用当前 node_context 里展示的"
                "fact_evidence_id、policy_evidence_id、plan_evidence_id 和 gap_id。"
                "death 默认使用 partially_supported；只有健康资料已经确认且有值，并且当前"
                "方案证据足够时，才可以考虑 supported_by_current_evidence 或 "
                "not_supported_by_current_evidence。健康资料不足时，death 不得输出强结论；"
                "renewal_failure 没有续保条款时也不得输出 supported_by_current_evidence。"
                "如果某项判断确实因资料缺口无法确定，再使用 evidence_insufficient 并说明"
                "缺口。本结果不是正式理赔结论。"
            ),
            input_model=ClaimScenarioAnalysisDraft,
            output_model=ClaimScenarioAnalysis,
            side_effect=SideEffectLevel.NONE,
            handler=_claim_scenario_handler,
            model_context_model=ClaimScenarioModelContext,
            model_context_projector=project_claim_scenario_model_context,
        ),
        _skill_binding(
            name="insurance-plan-analyze-structure-options",
            description=(
                "执行 G07 主观结构分析，按相关维度比较当前设置、可选设置、利弊、前提和"
                "推荐等级；只使用 node_context 中的当前结构和已选产品，不要求机械输出全部"
                "维度。"
            ),
            input_model=StructureAdjustmentOptionsDraft,
            output_model=StructureAdjustmentOptions,
            side_effect=SideEffectLevel.NONE,
            handler=_structure_options_handler,
            model_context_model=StructureAdjustmentModelContext,
            model_context_projector=project_structure_adjustment_model_context,
        ),
        _skill_binding(
            name="insurance-plan-apply-subjective-adjustment",
            description=(
                "根据 G07/G10 和 workflow_feedback 调整所有业务方案字段。只能引用冻结产品"
                "和成员；模型只使用 node_context 中的可编辑方案、产品白名单、G07/G10 和"
                "保护边界；Tool 不包含客户事实、主题、预算、系统 ID 或金额合计。"
            ),
            input_model=AdjustedPlanDraft,
            output_model=AdjustedPlanCandidate,
            side_effect=SideEffectLevel.NONE,
            handler=_adjusted_plan_handler,
            model_context_model=SubjectivePlanModelContext,
            model_context_projector=project_subjective_plan_model_context,
        ),
        _skill_binding(
            name="insurance-plan-recalculate-and-revalidate",
            description="确定性复算保费并复核保护字段、产品引用、只加保、G03、G10 和预算。",
            input_model=EmptySkillInput,
            output_model=AdjustedPlanValidationResult,
            side_effect=SideEffectLevel.NONE,
            handler=_revalidate_adjusted_plan_handler,
        ),
        _skill_binding(
            name="insurance-plan-assemble-adjusted-result",
            description="确定性装配阶段四完整 Candidate，供 Workflow Review 使用。",
            input_model=EmptySkillInput,
            output_model=AdjustedInsurancePlanResult,
            side_effect=SideEffectLevel.NONE,
            handler=_assemble_adjusted_result_handler,
        ),
    )


def build_plan_recommendation_task_definition() -> TaskDefinition:
    """编译九节点主 Workflow；两个加载 Node 并行，两个 child 使用显式 MAPPER。"""

    return (
        workflow(
            PLAN_RECOMMENDATION_TASK_NAME,
            workflow_namespace=INSURANCE_WORKFLOW_NAMESPACE,
            version=PLAN_RECOMMENDATION_TASK_VERSION,
            description=(
                "加载并确认客户档案和存量保单，补全本次客户上下文，依次调用客观方案和"
                "主观调整 Subworkflow，输出最终方案、话术和行动建议。"
            ),
            requires_subject=True,
            agent=WorkflowAgentDefinition(
                system_prompt=(
                    "你负责保险方案推荐主 Workflow 当前唯一 Node。系统操作人是保险销售"
                    "人员，客户是被服务对象。必须调用当前唯一 Tool 并严格遵守 Schema。"
                    "不得修改 customer_id、正式客户档案、已确认事实、关注主题、预算、"
                    "Runtime ID 或 DAG。临时推断必须写成假设，不能冒充确认事实。M2 是"
                    "确定性 HTTP 读取 Node，不由你生成或修改保单；M5 最多三轮补全；M6 只"
                    "按明确 Review instructions 修改；M9 只生成话术和行动建议。两个"
                    " Subworkflow 的输入由 Python Mapper 组装，你不得自行构造 handoff。"
                ),
                model_name=None,
                prompt_version=PLAN_RECOMMENDATION_SKILL_VERSION,
                include_memory_context=False,
            ),
            input_model=PlanRecommendationTaskInputV15,
        )
        .step(
            _M1,
            skill(
                "insurance-plan-load-customer-profile",
                PLAN_RECOMMENDATION_SKILL_VERSION,
            ),
            description="阶段一：从冻结主体记忆读取正式客户档案快照。",
            agent_mode=StepAgentMode.DISABLED,
        )
        .step(
            _M2,
            skill(
                "insurance-plan-load-existing-policies",
                PLAN_RECOMMENDATION_SKILL_VERSION,
            ),
            description="阶段一：通过配置的 HTTP API 一次性取得并冻结存量保单双快照。",
            agent_mode=StepAgentMode.DISABLED,
        )
        .step(
            _M3,
            skill(
                "insurance-plan-reconcile-loaded-context",
                PLAN_RECOMMENDATION_SKILL_VERSION,
            ),
            after=(_M1, _M2),
            description="确定性比较正式档案与存量保单，并生成差异展示。",
            agent_mode=StepAgentMode.DISABLED,
        )
        .step(
            _M4,
            skill(
                "insurance-plan-review-loaded-context",
                PLAN_RECOMMENDATION_SKILL_VERSION,
            ),
            after=_M3,
            description="请销售人员确认加载基线；拒绝则当前任务失败。",
            agent_mode=StepAgentMode.DISABLED,
            convergence=_single_confirmation_policy(),
        )
        .step(
            _M5,
            skill(
                "insurance-plan-complete-customer-context",
                PLAN_RECOMMENDATION_SKILL_VERSION,
            ),
            after=_M4,
            description="阶段二：最多三轮补全关键字段，同时完成 M01/S01/S02。",
            allow_request_input=False,
        )
        .step(
            _M6,
            skill(
                "insurance-plan-review-customer-context",
                PLAN_RECOMMENDATION_SKILL_VERSION,
            ),
            after=_M5,
            description=(
                "阶段二：最多三个 Candidate，审核并冻结任务内客户上下文。M6 不是补全"
                "节点，未填写的非关键字段保持为空，不得追加问题。"
            ),
            # 客户资料只能由 M5 的批量补全合同收集。M6 若仍能返回 request_input，模型会
            # 把一个审核节点扩展成多个分项 Interaction，Service Continuation 就无法把一轮
            # 回答安全绑定到唯一待答项。关闭这个 Step 级权限后，WorkflowAgent 的 Tool
            # Schema 只保留 execute；Handler 自己的 SkillNeedsInput 机制不受影响。
            allow_request_input=False,
            convergence=_customer_context_review_policy(),
        )
        .subworkflow(
            _M7,
            INSURANCE_WORKFLOW_NAMESPACE,
            PLAN_RECOMMENDATION_OBJECTIVE_TASK_NAME,
            definition_version=PLAN_RECOMMENDATION_TASK_VERSION,
            handoff_mode=SubworkflowHandoffMode.MAPPER,
            mapper_name=_OBJECTIVE_MAPPER,
            after=(_M6, _M2),
            description="阶段三：调用最多三个完整 Run 的客观方案 Subworkflow。",
        )
        .subworkflow(
            _M8,
            INSURANCE_WORKFLOW_NAMESPACE,
            PLAN_RECOMMENDATION_SUBJECTIVE_TASK_NAME,
            definition_version=PLAN_RECOMMENDATION_TASK_VERSION,
            handoff_mode=SubworkflowHandoffMode.MAPPER,
            mapper_name=_SUBJECTIVE_MAPPER,
            after=(_M6, _M2, _M7),
            description="阶段四：调用最多五个完整 Run 的主观调整 Subworkflow。",
        )
        .step(
            _M9,
            skill(
                "insurance-plan-assemble-final-deliverable",
                PLAN_RECOMMENDATION_SKILL_VERSION,
            ),
            after=(_M6, _M2, _M7, _M8),
            description="阶段五：输出最终方案、按 plan_line_id 关联的 S07 和 M04。",
        )
        .build()
    )


def build_objective_plan_task_definition() -> TaskDefinition:
    """编译六节点客观方案 Workflow；O1/O2/O3 并行，O5 明确计算保费。"""

    return (
        workflow(
            PLAN_RECOMMENDATION_OBJECTIVE_TASK_NAME,
            workflow_namespace=INSURANCE_WORKFLOW_NAMESPACE,
            version=PLAN_RECOMMENDATION_TASK_VERSION,
            description=(
                "根据冻结客户上下文、存量保单和产品快照设计只加保的客观保险方案，并"
                "按已有未来年度保费加新增保费执行 G06。"
            ),
            requires_subject=True,
            agent=WorkflowAgentDefinition(
                system_prompt=(
                    "你负责客观保险方案设计当前唯一 Node。必须调用当前唯一 Tool，客户"
                    "事实、主题、预算和存量保单均不可修改。G02 只允许 KEEP 和加保；G03"
                    "只能称为初步可投性判断；O3 由 Python 从本地临时目录确定性生成并复用"
                    "中国平安产品快照；O4 只能使用快照内产品，不能填写系统 ID、产品合计或"
                    "保费合计。O4 中每个 product_option 都明确列出其 coverage_dimensions。"
                    "生成 product_selections 前，必须先在 coverage_allocations 中为同一"
                    " insured_member_id 建立所选 option 每个维度的匹配项；两者必须逐项"
                    "一致。同一 insured_member_id 和同一 coverage_dimension 只能保留一条"
                    " coverage_allocation；如果多个产品都需要这个维度，必须共同引用同一条"
                    " allocation，不能按产品重复创建。不能把一个成员的 allocation 用给另一个"
                    "成员，也不能把 disease allocation 用来满足 death option。没有产品承接的"
                    " coverage_allocations"
                    " 可以保留为未覆盖需求或参考位置，不能因此伪造产品，也不能把未覆盖需求"
                    " 写成已经被产品覆盖。提交 Tool Call 前必须检查每个 allocation_key 只出现"
                    "一次；修正已有 allocation 时替换原记录，不要追加重复项。workflow_feedback"
                    " 只用于改进新方案，"
                    "不得改变冻结事实。"
                ),
                model_name=None,
                prompt_version=PLAN_RECOMMENDATION_SKILL_VERSION,
                include_memory_context=False,
            ),
            input_model=ObjectivePlanWorkflowInput,
            convergence=_objective_workflow_policy(),
            result_step_id=_O6,
            result_model=ObjectiveInsurancePlanResult,
        )
        .step(
            _O1,
            skill(
                "insurance-plan-analyze-existing-policies",
                PLAN_RECOMMENDATION_SKILL_VERSION,
            ),
            description="G02：分析存量和加保缺口，旧保单一律 KEEP。",
        )
        .step(
            _O2,
            skill(
                "insurance-plan-build-insurability-constraints",
                PLAN_RECOMMENDATION_SKILL_VERSION,
            ),
            description="G03：建立贯穿方案设计的初步可投性约束。",
        )
        .step(
            _O3,
            skill(
                "insurance-plan-load-product-offers",
                PLAN_RECOMMENDATION_SKILL_VERSION,
            ),
            description="由确定性 Handler 生成或复用本任务的本地临时产品快照。",
            agent_mode=StepAgentMode.DISABLED,
        )
        .step(
            _O4,
            skill(
                "insurance-plan-design-objective-plan",
                PLAN_RECOMMENDATION_SKILL_VERSION,
            ),
            after=(_O1, _O2, _O3),
            description="合并设计保额、险种组合和报价所需基础结构。",
        )
        .step(
            _O5,
            skill(
                "insurance-plan-calculate-objective-premium",
                PLAN_RECOMMENDATION_SKILL_VERSION,
            ),
            after=(_O1, _O2, _O3, _O4),
            description=(
                f"G06：明确计算已有、新增、合计保费和 "
                f"{BUDGET_TOLERANCE_FACTOR} 容忍上限。"
            ),
            agent_mode=StepAgentMode.DISABLED,
        )
        .step(
            _O6,
            skill(
                "insurance-plan-assemble-objective-result",
                PLAN_RECOMMENDATION_SKILL_VERSION,
            ),
            after=(_O1, _O2, _O3, _O4, _O5),
            description="装配完整客观方案 Candidate，供 Workflow Review。",
            agent_mode=StepAgentMode.DISABLED,
        )
        .build()
    )


def build_subjective_plan_task_definition() -> TaskDefinition:
    """编译五节点主观调整 Workflow；G10/G07 并行，所有修改都经过复算。"""

    return (
        workflow(
            PLAN_RECOMMENDATION_SUBJECTIVE_TASK_NAME,
            workflow_namespace=INSURANCE_WORKFLOW_NAMESPACE,
            version=PLAN_RECOMMENDATION_TASK_VERSION,
            description=(
                "根据 G07 和 G10 调整全部业务方案字段，同时冻结客户事实、主题、预算、"
                "存量保单和产品范围，并重新计算保费。"
            ),
            requires_subject=True,
            agent=WorkflowAgentDefinition(
                system_prompt=(
                    "你负责主观保险方案调整当前唯一 Node。必须调用当前唯一 Tool。可以"
                    "调整产品、成员、责任、保额、期限、缴费、投被保受、豁免和组合，但"
                    "绝不能修改已确认客户事实、主题、预算、存量保单或 ProductOfferSnapshot。"
                    "S1 只核验 death、renewal_failure 两个固定情景，并对当前方案涉及的全部"
                    "被保险成员做汇总判断。S1 只能引用 node_context 给出的短证据 ID。"
                    "death 默认使用 partially_supported；当已确认且有值的 health_summary 不足"
                    "时，不能输出 supported_by_current_evidence 或 "
                    "not_supported_by_current_evidence。正式档案独有责任不能单独支持明确"
                    "结论，续保资料未知也不能推断保证续保；资料不足时应说明 gap 并使用"
                    "evidence_insufficient（仅在该项判断确实无法确定时）。G10 结果不能称为"
                    "正式理赔结论。所有方案修改都会由 Python "
                    "重新计算保费和硬边界。"
                ),
                model_name=None,
                prompt_version=PLAN_RECOMMENDATION_SKILL_VERSION,
                include_memory_context=False,
            ),
            input_model=SubjectiveAdjustmentWorkflowInput,
            convergence=_subjective_workflow_policy(),
            result_step_id=_S5,
            result_model=AdjustedInsurancePlanResult,
        )
        .step(
            _S1,
            skill(
                "insurance-plan-analyze-claim-scenarios",
                PLAN_RECOMMENDATION_SKILL_VERSION,
            ),
            description="G10：按证据等级进行理赔情景反向核验。",
        )
        .step(
            _S2,
            skill(
                "insurance-plan-analyze-structure-options",
                PLAN_RECOMMENDATION_SKILL_VERSION,
            ),
            description="G07：提出与本方案有关的主观结构建议。",
        )
        .step(
            _S3,
            skill(
                "insurance-plan-apply-subjective-adjustment",
                PLAN_RECOMMENDATION_SKILL_VERSION,
            ),
            after=(_S1, _S2),
            description="根据建议和销售人员修改意见形成一版完整调整方案。",
        )
        .step(
            _S4,
            skill(
                "insurance-plan-recalculate-and-revalidate",
                PLAN_RECOMMENDATION_SKILL_VERSION,
            ),
            after=(_S1, _S2, _S3),
            description="重新计算并复核保护字段、可投性、G10、只加保和预算。",
            agent_mode=StepAgentMode.DISABLED,
        )
        .step(
            _S5,
            skill(
                "insurance-plan-assemble-adjusted-result",
                PLAN_RECOMMENDATION_SKILL_VERSION,
            ),
            after=(_S1, _S2, _S3, _S4),
            description="装配完整调整方案 Candidate，供 Workflow Review。",
            agent_mode=StepAgentMode.DISABLED,
        )
        .build()
    )


def build_plan_recommendation_task_registrations(
    existing_policy_source: ExistingPolicySnapshotSource,
) -> tuple[TaskRegistration, TaskRegistration, TaskRegistration]:
    """返回主、客观、主观三份 v15 注册项，并向 M2 注入唯一 API 来源。

    ``existing_policy_source`` 没有默认值。缺少外部来源时应在服务启动阶段明确失败，而不是让
    Catalog 看似可用，等任务执行到 M2 后才临时创建 Mock 或回退到 AI。
    """

    main = task_registration(
        build_plan_recommendation_task_definition(),
        *_main_skill_bindings(existing_policy_source),
        subworkflow_mappers=(
            bind_subworkflow_input_mapper(_OBJECTIVE_MAPPER, _objective_handoff),
            bind_subworkflow_input_mapper(_SUBJECTIVE_MAPPER, _subjective_handoff),
        ),
        evaluators=(
            bind_evaluator(_LOADED_CONTEXT_RULE, rule_handler=_loaded_context_rule),
            bind_evaluator(
                _LOADED_CONTEXT_HUMAN,
                human_prompt_builder=_loaded_context_review_prompt,
            ),
            bind_evaluator(
                _CUSTOMER_CONTEXT_HUMAN,
                human_prompt_builder=_customer_context_review_prompt,
            ),
        ),
    )
    objective = task_registration(
        build_objective_plan_task_definition(),
        *_objective_skill_bindings(),
        evaluators=(
            bind_evaluator(
                _OBJECTIVE_RULE, rule_handler=_objective_constraint_evaluator
            ),
            bind_evaluator(
                _OBJECTIVE_HUMAN,
                human_prompt_builder=_objective_review_prompt,
            ),
        ),
    )
    subjective = task_registration(
        build_subjective_plan_task_definition(),
        *_subjective_skill_bindings(),
        evaluators=(
            bind_evaluator(
                _SUBJECTIVE_RULE,
                rule_handler=_subjective_constraint_evaluator,
            ),
            bind_evaluator(
                _SUBJECTIVE_HUMAN,
                human_prompt_builder=_subjective_review_prompt,
            ),
        ),
    )
    return (main, objective, subjective)


__all__ = [
    "PLAN_RECOMMENDATION_OBJECTIVE_RESULT_STEP_ID",
    "PLAN_RECOMMENDATION_OBJECTIVE_TASK_NAME",
    "PLAN_RECOMMENDATION_RESULT_STEP_ID",
    "PLAN_RECOMMENDATION_SUBJECTIVE_RESULT_STEP_ID",
    "PLAN_RECOMMENDATION_SUBJECTIVE_TASK_NAME",
    "PLAN_RECOMMENDATION_TASK_NAME",
    "PLAN_RECOMMENDATION_TASK_VERSION",
    "build_objective_plan_task_definition",
    "build_plan_recommendation_task_definition",
    "build_plan_recommendation_task_registrations",
    "build_subjective_plan_task_definition",
]
