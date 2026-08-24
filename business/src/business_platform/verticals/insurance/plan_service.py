"""把保险方案推荐主 Workflow 注册为垂直服务的 Primary Capability。

Lead Agent 不再选择 start/respond/advance 等 Workflow Action。它只进入“保险方案推荐”
服务并传入用户原话；服务内部 ``ServiceAgent`` 根据当前 ``ServiceInvocation``、
``ServiceCapabilityRun`` 和真实待答交互，调用本模块定义的唯一 Primary Capability。

本模块没有改变保险方案 DAG。现有定价 Subworkflow 仍由 WorkflowEngine 在主任务内部
调度，也没有新增“更新保费预算”等随时能力。若没有这层 Adapter，ServiceAgent 要么
直接依赖保险领域类并复制任务状态判断，要么只能把 Workflow 的任意 Node 公开成 Tool，
都会破坏服务层与 DAG 层的边界。
"""

from __future__ import annotations

import hashlib
import json
import logging
from copy import deepcopy
from typing import Annotated, Any, Literal, NoReturn, TypeAlias

from pydantic import BaseModel, ConfigDict, Field, model_validator

from business_platform.observability.json_logging import json_log
from business_platform.services import (
    CapabilityCompletionPolicy,
    CapabilityConcurrencyMode,
    CapabilityExecutorKind,
    CapabilityExposure,
    CapabilityRunStatus,
    ServiceAgentDefinition,
    ServiceCapabilityContext,
    ServiceCapabilityDefinition,
    ServiceCapabilityExecutionResult,
    ServiceCapabilityModelSchemaContext,
    ServiceCapabilityRun,
    ServiceCapabilitySubjectContext,
    ServiceCapabilityTarget,
    ServiceCapabilityTargetCandidate,
    ServiceCapabilityTargetContext,
    ServiceExposure,
    ServiceExecutionPhase,
    ServiceSideEffectState,
    RepairTargetDecision,
    ResolvedTargetDecision,
    TargetInputDecision,
    TargetNoActionDecision,
    TargetPolicyDecision,
    TargetReasonCode,
    TargetRejectedDecision,
    TargetRejectedFallback,
    TargetRepairContract,
    TargetSelectionDecision,
    VerticalServiceDefinition,
    WorkflowCapabilityState,
    WorkflowInteractionContinuation,
    bind_service_capability,
    service_registration,
)
from business_platform.verticals.insurance.plan_recommendation import (
    AnnualPremiumBudget,
    FinalPlanReportOutput,
    PLAN_RECOMMENDATION_RESULT_STEP_ID,
    PLAN_RECOMMENDATION_TASK_NAME,
    ProfileConflictResolution,
)
from business_platform.verticals.insurance.models import CoverageNeeds
from business_platform.workflows import (
    ConfirmationRequest,
    DispatchSelectionRequest,
    InputRequest,
    InteractionKind,
    LoopScope,
    ReviewRequest,
    ReviewDecision,
    ReviewResponse,
    SideEffectLevel,
    TaskInstance,
    TaskStatus,
    WorkflowFailure,
    WorkflowInteraction,
    WorkflowInteractionResponse,
)

from business_platform.verticals.insurance.service import InsuranceService

INSURANCE_PLAN_SERVICE_ID = "insurance.plan-recommendation"
# `DispatchSelectionRequest` 已进入公开 Workflow Interaction 输出合同。这里采用断代
# 版本，
# 只注册新 Service/Capability，不保留旧 Schema 别名或双读入口；旧 Run 不能由本版本继续。
INSURANCE_PLAN_SERVICE_VERSION = "7"
INSURANCE_PLAN_PRIMARY_CAPABILITY_ID = "insurance.plan-recommendation.primary"
INSURANCE_PLAN_PRIMARY_CAPABILITY_VERSION = "7"
INSURANCE_PLAN_SUBJECT_RESOLVER = "insurance-plan-action-subject-v1"
INSURANCE_PLAN_TARGET_POLICY = "insurance-plan-workflow-action-target-v6"

logger = logging.getLogger(__name__)


class _StrictPlanCapabilityModel(BaseModel):
    """保险方案 Capability 的封闭基类。

    Provider Schema、ServiceAgent 校验和 Handler 边界都复用这些 Model。``extra=forbid``
    会直接拒绝 `min/max` 等猜测字段，避免它们被静默丢弃后在 Handler 内才暴露为“空错误”。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)


class CoverageNeedsInputAnswer(_StrictPlanCapabilityModel):
    field: Literal["coverage_needs"]
    value: CoverageNeeds


class PremiumBudgetInputAnswer(_StrictPlanCapabilityModel):
    field: Literal["premium_budget"]
    value: AnnualPremiumBudget


class ProfileConflictResolutionInputAnswer(_StrictPlanCapabilityModel):
    field: Literal["profile_conflict_resolution"]
    value: ProfileConflictResolution


PlanInputAnswer: TypeAlias = Annotated[
    CoverageNeedsInputAnswer
    | PremiumBudgetInputAnswer
    | ProfileConflictResolutionInputAnswer,
    Field(discriminator="field"),
]


class PlanInputInteractionAnswer(_StrictPlanCapabilityModel):
    kind: Literal["input"]
    answer: PlanInputAnswer


class PlanConfirmationInteractionAnswer(_StrictPlanCapabilityModel):
    kind: Literal["confirmation"]
    approved: bool


class PlanReviewInteractionAnswer(ReviewResponse):
    """在公共 ``ReviewResponse`` 语义上增加服务侧判别字段和严格额外字段策略。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["review"]


class PlanSelectionInteractionAnswer(_StrictPlanCapabilityModel):
    kind: Literal["selection"]
    selected_candidate_id: str = Field(min_length=1)


PlanInteractionAnswer: TypeAlias = Annotated[
    PlanInputInteractionAnswer
    | PlanConfirmationInteractionAnswer
    | PlanReviewInteractionAnswer
    | PlanSelectionInteractionAnswer,
    Field(discriminator="kind"),
]


class StartPlanCommand(_StrictPlanCapabilityModel):
    action: Literal["start"]
    customer_id: str = Field(
        min_length=1,
        description=(
            "本次新保险方案唯一对应的客户编码。该值必须来自用户本轮明确提供或确认的"
            "事实；缺失时应调用 service_request_user_input，不能从旧焦点、其它方案实例"
            "或示例中猜测。"
        ),
    )
    coverage_needs: CoverageNeeds | None = None
    premium_budget: AnnualPremiumBudget | None = None


class StatusPlanCommand(_StrictPlanCapabilityModel):
    action: Literal["status"]


class ListPlanInteractionsCommand(_StrictPlanCapabilityModel):
    action: Literal["interactions"]


class RespondPlanInteractionCommand(_StrictPlanCapabilityModel):
    action: Literal["respond"]
    interaction_id: str = Field(min_length=1)
    response: PlanInteractionAnswer


class AdvancePlanCommand(_StrictPlanCapabilityModel):
    action: Literal["advance"]


class SuspendPlanCommand(_StrictPlanCapabilityModel):
    action: Literal["suspend"]
    lifecycle_reason: str = Field(min_length=1)


class ResumePlanCommand(_StrictPlanCapabilityModel):
    action: Literal["resume"]


class CancelPlanCommand(_StrictPlanCapabilityModel):
    action: Literal["cancel"]
    lifecycle_reason: str = Field(min_length=1)


PlanRecommendationCommand: TypeAlias = Annotated[
    StartPlanCommand
    | StatusPlanCommand
    | ListPlanInteractionsCommand
    | RespondPlanInteractionCommand
    | AdvancePlanCommand
    | SuspendPlanCommand
    | ResumePlanCommand
    | CancelPlanCommand,
    Field(discriminator="action"),
]


class PlanRecommendationCapabilityInput(_StrictPlanCapabilityModel):
    """保险方案 Primary Capability 唯一的强类型 Tool 参数根。"""

    command: PlanRecommendationCommand


class _PlanInteractionViewBase(_StrictPlanCapabilityModel):
    """所有保险方案待答项共同携带的真实持久化定位键。

    ``WorkflowInteraction.step_id`` 并不是所有交互都有值：普通 Input、Selection 和
    Node Confirmation/Review 属于一个具体的 ``StepExecution``，但 Workflow Convergence
    的 Review 以及 Workflow 级 Confirmation 属于 Supervisor，没有一个可以伪造的普通
    Node。因此这里不能把 ``step_id`` 写成必填字符串，否则 Workflow 级交互在已经成功
    推进之后只会在展示结果时被 Pydantic 拒绝，调用方看到的就会是“Handler 失败”而不是
    当前真实的待答项。

    ``loop_scope`` 与 ``step_id`` 一起向 ServiceAgent 说明交互属于 Node Loop 还是完整
    Workflow Loop。它不是回答授权：真正提交前仍由 Runtime 按 ``interaction_id``、所属
    ``task_id`` 和当前 ``PENDING`` 状态复核。
    """

    task_id: str = Field(min_length=1)
    interaction_id: str = Field(min_length=1)


class _PlanStepInteractionViewBase(_PlanInteractionViewBase):
    """必须绑定普通 Workflow Node 的交互视图。

    Input 和 Selection 只能来自具体步骤，因此它们保留非空 ``step_id``；它们不是 Loop
    Supervisor 交互，``loop_scope`` 固定为空。单独的基类让模型可见 Schema 直接表达这条
    约束，而不是等 ServiceAgent 生成参数后才发现层级或范围不对。
    """

    step_id: str = Field(min_length=1)
    loop_scope: None = Field(
        default=None,
        description="普通步骤交互不属于 Node/Workflow Convergence Loop，固定为 null。",
    )


class PlanInputInteractionView(_PlanStepInteractionViewBase):
    kind: Literal["input"]
    input_request: InputRequest


class PlanConfirmationInteractionView(_PlanInteractionViewBase):
    """同时支持 Node Confirmation 和 Workflow Supervisor Confirmation。

    Node Confirmation 有非空 ``step_id`` 且没有 ``loop_scope``；Workflow Convergence 的
    Candidate 确认没有普通步骤，必须是 ``step_id=null``、``loop_scope=workflow``。两种
    形态都来自公共 ``WorkflowInteraction`` 的正式生命周期，不能把 Workflow 级确认强行
    填成某个结果步骤。
    """

    kind: Literal["confirmation"]
    step_id: str | None = Field(
        default=None,
        description="Node Confirmation 的步骤 ID；Workflow Confirmation 必须为 null。",
    )
    loop_scope: LoopScope | None = Field(
        default=None,
        description="Workflow Confirmation 为 workflow；Node Confirmation 为 null。",
    )
    confirmation_request: ConfirmationRequest

    @model_validator(mode="after")
    def validate_confirmation_scope(self) -> PlanConfirmationInteractionView:
        if self.step_id is None and self.loop_scope is not LoopScope.WORKFLOW:
            raise ValueError(
                "workflow confirmation must use loop_scope=workflow when step_id is null"
            )
        if self.step_id is not None and self.loop_scope is not None:
            raise ValueError(
                "node confirmation must not declare a loop_scope"
            )
        return self


class PlanReviewInteractionView(_PlanInteractionViewBase):
    """Node Review 或 Workflow Review 的强类型输出。

    Review 一定由 Loop 产生，所以 ``loop_scope`` 必须存在。Node Review 使用非空
    ``step_id`` 和 ``loop_scope=node``；Workflow Review 使用 ``step_id=null`` 和
    ``loop_scope=workflow``。这会把原先隐藏在公共 Workflow Model 中的范围约束直接带到
    ServiceAgent 可见的输出合同中。
    """

    kind: Literal["review"]
    step_id: str | None = Field(
        default=None,
        description="Node Review 的步骤 ID；Workflow Review 没有普通步骤，必须为 null。",
    )
    loop_scope: LoopScope = Field(
        description="Review 所属 Loop 范围：node 或 workflow。",
    )
    review_request: ReviewRequest

    @model_validator(mode="after")
    def validate_review_scope(self) -> PlanReviewInteractionView:
        if self.loop_scope is LoopScope.NODE and self.step_id is None:
            raise ValueError("node review requires a non-empty step_id")
        if self.loop_scope is LoopScope.WORKFLOW and self.step_id is not None:
            raise ValueError("workflow review must not have a step_id")
        return self


class PlanSelectionInteractionView(_PlanStepInteractionViewBase):
    kind: Literal["selection"]
    selection_request: DispatchSelectionRequest


PlanInteractionView: TypeAlias = Annotated[
    PlanInputInteractionView
    | PlanConfirmationInteractionView
    | PlanReviewInteractionView
    | PlanSelectionInteractionView,
    Field(discriminator="kind"),
]


class PlanRecommendationCapabilityOutput(BaseModel):
    """ServiceAgent 和 Lead Agent 继续多轮任务所需的强类型 Workflow 投影。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str = Field(min_length=1)
    # ``TaskStatus`` 会把可能状态直接写入正式输出 Schema。如果只用
    # ``str``，Handler 即使返回一个拼错状态也能通过输出校验，ServiceAgent
    # 和 Lead Agent 随后就无法准确判断任务是等待、完成还是失败。
    status: TaskStatus
    subject_id: str = Field(min_length=1)
    pending_interactions: tuple[PlanInteractionView, ...] = ()
    output_data: FinalPlanReportOutput | None = None
    error: str | None = None
    # 失败时保留定价子 Workflow 最深层的真实失败位置和字段级问题。它与 error 摘要
    # 分开，避免经过 Supervisor、父 Subworkflow 和 Service Capability 后只剩通用文字。
    workflow_failure: WorkflowFailure | None = None


def _interaction_payload(interaction: WorkflowInteraction) -> PlanInteractionView:
    """保留回答一项 Workflow 交互所需的真实定位键和完整请求。"""

    common = {
        "task_id": interaction.task_id,
        "interaction_id": interaction.id,
        "step_id": interaction.step_id,
        "loop_scope": interaction.loop_scope,
    }
    if interaction.kind is InteractionKind.INPUT:
        if interaction.input_request is None:
            raise ValueError("INPUT interaction is missing InputRequest")
        return PlanInputInteractionView(
            **common,
            kind="input",
            input_request=interaction.input_request,
        )
    if interaction.kind is InteractionKind.CONFIRMATION:
        if interaction.confirmation_request is None:
            raise ValueError("CONFIRMATION interaction is missing ConfirmationRequest")
        return PlanConfirmationInteractionView(
            **common,
            kind="confirmation",
            confirmation_request=interaction.confirmation_request,
        )
    if interaction.kind is InteractionKind.REVIEW:
        if interaction.review_request is None:
            raise ValueError("REVIEW interaction is missing ReviewRequest")
        return PlanReviewInteractionView(
            **common,
            kind="review",
            review_request=interaction.review_request,
        )
    if interaction.kind is InteractionKind.SELECTION:
        if interaction.selection_request is None:
            raise ValueError(
                "SELECTION interaction is missing DispatchSelectionRequest"
            )
        return PlanSelectionInteractionView(
            **common,
            kind="selection",
            selection_request=interaction.selection_request,
        )
    raise ValueError(f"unsupported workflow interaction kind: {interaction.kind}")


def _to_workflow_interaction_response(
    answer: PlanInteractionAnswer,
    *,
    pending_interaction: WorkflowInteraction,
) -> WorkflowInteractionResponse:
    """把已校验的保险服务 Answer 确定性转换成公共 Workflow 回答。

    这个函数不调用 LLM、不写 Repository，也不尝试兼容旧字典。它同时核对真实
    ``WorkflowInteraction.kind``、Input path、Review revision 和 Selection 白名单；因此
    一个结构上合法的预算回答也不能被投递到 Review 或另一个 Input。若省略这一步，强类型
    Schema 只能证明回答“长得正确”，仍不能证明它回答了当前真实问题。
    """

    if isinstance(answer, PlanInputInteractionAnswer):
        if (
            pending_interaction.kind is not InteractionKind.INPUT
            or pending_interaction.input_request is None
        ):
            raise ValueError("input answer requires a real pending INPUT interaction")
        expected_field = pending_interaction.input_request.path.removeprefix("/")
        if answer.answer.field != expected_field:
            raise ValueError(
                "input answer field does not match the pending InputRequest path"
            )
        value = answer.answer.value
        normalized_value = (
            value.model_dump(mode="json") if isinstance(value, BaseModel) else value
        )
        return WorkflowInteractionResponse(
            input_patch={answer.answer.field: normalized_value}
        )

    if isinstance(answer, PlanConfirmationInteractionAnswer):
        if pending_interaction.kind is not InteractionKind.CONFIRMATION:
            raise ValueError(
                "confirmation answer requires a real pending CONFIRMATION interaction"
            )
        return WorkflowInteractionResponse(approved=answer.approved)

    if isinstance(answer, PlanReviewInteractionAnswer):
        if (
            pending_interaction.kind is not InteractionKind.REVIEW
            or pending_interaction.review_request is None
        ):
            raise ValueError("review answer requires a real pending REVIEW interaction")
        if (
            answer.candidate_revision
            != pending_interaction.review_request.candidate_revision
        ):
            raise ValueError(
                "review answer candidate_revision does not match the current candidate"
            )
        # 只显式构造公共字段，不把服务专用的 kind 偷渡到 Workflow Model。
        review = ReviewResponse(
            decision=ReviewDecision(answer.decision),
            candidate_revision=answer.candidate_revision,
            instructions=answer.instructions,
        )
        return WorkflowInteractionResponse(review=review)

    if isinstance(answer, PlanSelectionInteractionAnswer):
        if (
            pending_interaction.kind is not InteractionKind.SELECTION
            or pending_interaction.selection_request is None
        ):
            raise ValueError(
                "selection answer requires a real pending SELECTION interaction"
            )
        allowed_ids = {
            item.id for item in pending_interaction.selection_request.candidates
        }
        if answer.selected_candidate_id not in allowed_ids:
            raise ValueError(
                "selected_candidate_id is not present in the persisted candidate list"
            )
        return WorkflowInteractionResponse(
            selected_candidate_id=answer.selected_candidate_id
        )

    raise TypeError("unsupported insurance plan interaction answer")


async def _task_output(
    service: InsuranceService,
    *,
    owner_id: str,
    task: TaskInstance,
) -> PlanRecommendationCapabilityOutput:
    """读取当前任务树的待答项，并生成服务层稳定输出。

    `TaskInstance.output_data` 是按步骤 ID 保存的完整 DAG 结果表，而
    `PlanRecommendationCapabilityOutput.output_data` 只接受最终的
    `FinalPlanReportOutput`。完成态必须通过 `PLAN_RECOMMENDATION_RESULT_STEP_ID` 选出正式
    终点并再次校验；不能把整张表交给 Pydantic，否则最终报告的字段会被判为缺失，所有步骤
    ID 又会被判为额外字段，真实已完成任务也无法通过执行后对账。
    """

    interactions = await service.tasks.get_pending_interactions(
        task.id,
        owner_id=owner_id,
    )
    final_report: FinalPlanReportOutput | None = None
    if task.status is TaskStatus.COMPLETED:
        final_step_output = task.output_data.get(PLAN_RECOMMENDATION_RESULT_STEP_ID)
        if final_step_output is None:
            available_step_ids = ", ".join(sorted(task.output_data)) or "<none>"
            raise ValueError(
                f"completed insurance plan task {task.id!r} is missing the formal "
                f"result step {PLAN_RECOMMENDATION_RESULT_STEP_ID!r}; available "
                f"output step ids: {available_step_ids}"
            )
        # 正式 Model 校验不仅确认对象可以读取，还会检查完整客户、预算、分配、保费和
        # 理赔合同；执行返回与 workflow_state_probe 因此不会接受结构不完整的终态结果。
        final_report = FinalPlanReportOutput.model_validate(final_step_output)

    return PlanRecommendationCapabilityOutput(
        task_id=task.id,
        status=task.status,
        subject_id=task.subject_id,
        pending_interactions=tuple(_interaction_payload(item) for item in interactions),
        output_data=final_report,
        error=task.error,
        workflow_failure=(task.failure if task.status is TaskStatus.FAILED else None),
    )


def _run_status(task: TaskInstance) -> CapabilityRunStatus:
    """把 Workflow 详细状态归约为服务级 Capability Run 状态。"""

    if task.status is TaskStatus.COMPLETED:
        return CapabilityRunStatus.COMPLETED
    if task.status is TaskStatus.CANCELLED:
        return CapabilityRunStatus.CANCELLED
    if task.status is TaskStatus.FAILED:
        return CapabilityRunStatus.FAILED
    return CapabilityRunStatus.WAITING


def _workflow_state_fingerprint(
    *,
    task: TaskInstance,
    output: PlanRecommendationCapabilityOutput,
) -> str:
    """为 Probe 生成不依赖对象地址的稳定状态指纹。"""

    payload = {
        "task_id": task.id,
        "task_status": task.status.value,
        "task_revision": task.revision,
        "subject_id": task.subject_id,
        "pending_interaction_ids": [
            item.interaction_id for item in output.pending_interactions
        ],
        "output": output.model_dump(mode="json"),
    }
    return hashlib.sha256(
        json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()


def _user_message(output: PlanRecommendationCapabilityOutput) -> str:
    """为 Lead Agent 提供不丢失交互原文的简短操作说明。"""

    if output.pending_interactions:
        return (
            "保险方案推荐正在等待用户回答。请原样展示 pending_interactions 中的 prompt、"
            "reason、risk 和候选内容；收到回答后由本服务继续处理真实 interaction_id。"
        )
    if output.status is TaskStatus.COMPLETED:
        return "保险方案推荐 Workflow 已完成，完整结果位于 output_data。"
    if output.status in {TaskStatus.FAILED, TaskStatus.CANCELLED}:
        return f"保险方案推荐 Workflow 已结束，状态为 {output.status.value}。"
    return "保险方案推荐 Workflow 已推进到当前稳定状态。"


def _snapshot_pending_interaction_ids(
    run: ServiceCapabilityRun,
) -> tuple[str, ...]:
    """读取服务 Run 最近输出中公开的 Workflow 待答 ID。

    这里只读取 Primary Capability 自己持久化的最小投影，不读取完整 ``TaskInstance``。
    目标策略随后还会向 ``WorkflowTaskService`` 复核实时待答集合，防止已经回答或取消的
    旧 ID 被再次使用。独立 helper 也用于生成结构化目标候选，使修正信息不再只说“请使用
    真实 ID”。
    """

    output = run.output_data
    if not isinstance(output, dict):
        return ()
    pending = output.get("pending_interactions")
    if not isinstance(pending, list):
        return ()
    return tuple(
        interaction_id
        for item in pending
        if isinstance(item, dict)
        and isinstance((interaction_id := item.get("interaction_id")), str)
        and interaction_id
    )


def _snapshot_contains_pending_interaction(
    run: ServiceCapabilityRun,
    *,
    interaction_id: str,
) -> bool:
    """检查指定 ID 是否属于最近一次持久化待答投影。"""

    return interaction_id in _snapshot_pending_interaction_ids(run)


def _prune_unreachable_schema_definitions(schema: dict[str, Any]) -> dict[str, Any]:
    """删除动态投影后已经不可达的 ``$defs``。

    仅把根 ``command`` 指向 ``respond`` 还不够：如果旧的 ``start``、``cancel`` 和完整
    ``coverage_needs`` 定义仍留在 ``$defs``，模型依然会看到大量当前无关结构。该函数从
    根 Schema 出发追踪本地 ``$ref``，只保留真正可达的定义。它不会改变运行时
    ``PlanRecommendationCapabilityInput``，只缩短本轮模型看到的提示。
    """

    result = deepcopy(schema)
    definitions = result.get("$defs")
    if not isinstance(definitions, dict):
        return result

    root = dict(result)
    root.pop("$defs", None)
    reachable: set[str] = set()

    def visit(value: Any) -> None:
        if isinstance(value, dict):
            reference = value.get("$ref")
            if isinstance(reference, str) and reference.startswith("#/$defs/"):
                name = reference.removeprefix("#/$defs/")
                if name not in reachable and name in definitions:
                    reachable.add(name)
                    visit(definitions[name])
            for key, child in value.items():
                if key != "$defs":
                    visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(root)
    result["$defs"] = {
        name: definition
        for name, definition in definitions.items()
        if name in reachable
    }
    return result


def _insurance_plan_model_input_schema(
    context: ServiceCapabilityModelSchemaContext,
) -> dict[str, Any] | None:
    """根据可信 Workflow Continuation 收窄本轮保险方案 Capability Schema。

    只有 ``reply_to_continuation`` 精确指向一个真实 Primary Run、且该 Run 的最近持久化
    输出里恰好能找到一个待答项时才收窄。这里不会跨历史轮次搜索旧 Interaction，也不会
    把快照当成执行授权；TargetPolicy 和 Workflow Repository 在真正提交前仍会重新核对
    ``PENDING`` 状态。
    """

    continuation = context.request.reply_to_continuation
    if not isinstance(continuation, WorkflowInteractionContinuation):
        return None

    def fail_projection(reason: str) -> NoReturn:
        """拒绝把已确认的回答上下文重新扩大成完整 Lifecycle Schema。"""

        raise ValueError(
            "insurance plan Workflow Continuation cannot be projected safely: "
            f"{reason}; capability_run_id={continuation.capability_run_id!r}; "
            f"workflow_task_id={continuation.workflow_task_id!r}; "
            "the request must not fall back to start/status/respond union"
        )

    run = next(
        (
            item
            for item in context.recent_runs
            if item.id == continuation.capability_run_id
            and item.workflow_task_id == continuation.workflow_task_id
        ),
        None,
    )
    if run is None or not isinstance(run.output_data, dict):
        fail_projection("the referenced Primary Run or its output snapshot is missing")
    pending = run.output_data.get("pending_interactions")
    if not isinstance(pending, list):
        fail_projection("the referenced Run has no typed pending_interactions list")
    allowed_ids = set(continuation.workflow_interaction_ids)
    matching = [
        item
        for item in pending
        if isinstance(item, dict)
        and isinstance(item.get("interaction_id"), str)
        and item["interaction_id"] in allowed_ids
    ]
    if len(matching) != 1:
        fail_projection(
            f"expected one matching pending interaction, found {len(matching)}"
        )

    interaction = matching[0]
    interaction_id = str(interaction["interaction_id"])
    interaction_kind = str(interaction.get("kind") or "")
    response_definition_by_kind = {
        "confirmation": "PlanConfirmationInteractionAnswer",
        "input": "PlanInputInteractionAnswer",
        "review": "PlanReviewInteractionAnswer",
        "selection": "PlanSelectionInteractionAnswer",
    }
    response_definition = response_definition_by_kind.get(interaction_kind)
    if response_definition is None:
        fail_projection(f"unsupported interaction kind {interaction_kind!r}")

    schema = deepcopy(context.full_input_schema)
    definitions = schema.get("$defs")
    properties = schema.get("properties")
    if not isinstance(definitions, dict) or not isinstance(properties, dict):
        fail_projection("the full Capability Schema has no object properties/$defs")
    respond_schema = definitions.get("RespondPlanInteractionCommand")
    response_schema = definitions.get(response_definition)
    if not isinstance(respond_schema, dict) or not isinstance(response_schema, dict):
        fail_projection("the respond command or response definition is missing")
    respond_properties = respond_schema.get("properties")
    if not isinstance(respond_properties, dict):
        fail_projection("the respond command is not an object schema")

    properties["command"] = {"$ref": "#/$defs/RespondPlanInteractionCommand"}
    interaction_id_schema = respond_properties.get("interaction_id")
    if not isinstance(interaction_id_schema, dict):
        fail_projection("the respond command cannot bind the controlled interaction_id")
    interaction_id_schema["const"] = interaction_id
    interaction_id_schema["description"] = (
        "当前受控 Workflow Continuation 唯一允许回答的真实 interaction_id"
    )
    respond_properties["response"] = {"$ref": f"#/$defs/{response_definition}"}

    if interaction_kind == "input":
        input_request = interaction.get("input_request")
        if not isinstance(input_request, dict):
            fail_projection("the pending INPUT item has no typed input_request")
        input_path = str(input_request.get("path") or "").removeprefix("/")
        answer_definition_by_field = {
            "coverage_needs": "CoverageNeedsInputAnswer",
            "premium_budget": "PremiumBudgetInputAnswer",
            "profile_conflict_resolution": "ProfileConflictResolutionInputAnswer",
        }
        answer_definition = answer_definition_by_field.get(input_path)
        if answer_definition is None:
            fail_projection(f"unsupported INPUT path {input_path!r}")
        response_properties = response_schema.get("properties")
        if not isinstance(response_properties, dict):
            fail_projection("the INPUT response definition has no object properties")
        response_properties["answer"] = {"$ref": f"#/$defs/{answer_definition}"}

    schema["description"] = (
        f"当前轮只允许回答 interaction_id={interaction_id}、kind={interaction_kind} 的"
        " Workflow Interaction；运行时仍使用完整保险方案输入模型复核。"
    )
    return _prune_unreachable_schema_definitions(schema)


def build_insurance_plan_service_registration(service: InsuranceService):
    """创建保险方案垂直服务注册项，并绑定现有 ``InsuranceService``。"""

    capability = ServiceCapabilityDefinition(
        capability_id=INSURANCE_PLAN_PRIMARY_CAPABILITY_ID,
        version=INSURANCE_PLAN_PRIMARY_CAPABILITY_VERSION,
        description=(
            "启动或继续保险方案推荐主任务。该能力会按固定 DAG 读取并审核客户档案、"
            "分析保障缺口、收集年度保费预算、分配保额、试算中国平安产品，并核验投保、"
            "核保和理赔条件。capability_input.command 使用 action 判别联合：start 创建"
            "新主任务，并且必须携带用户明确提供或确认的 customer_id；缺失时不要调用"
            "不完整的 start，也不要借用旧焦点，应先使用 service_request_user_input 询问。"
            "已有 run 时选择 status、interactions、respond、advance、suspend、resume 或 "
            "cancel。respond 必须使用最近输出中的真实 interaction_id，并按 INPUT、"
            "CONFIRMATION、REVIEW 或 SELECTION 的强类型回答结构提交。"
        ),
        input_model=PlanRecommendationCapabilityInput,
        output_model=PlanRecommendationCapabilityOutput,
        executor_kind=CapabilityExecutorKind.WORKFLOW,
        exposure=CapabilityExposure.AGENT_AND_INTERNAL,
        side_effect=SideEffectLevel.WRITE,
        concurrency=CapabilityConcurrencyMode.SERIALIZED,
        execution_timeout_seconds=300,
        is_primary=True,
        requires_subject=True,
        can_create_invocation=True,
        subject_resolver=INSURANCE_PLAN_SUBJECT_RESOLVER,
        target_policy=INSURANCE_PLAN_TARGET_POLICY,
        model_selects_target=False,
        completion_policy=CapabilityCompletionPolicy.RETURN_IMMEDIATELY,
    )
    definition = VerticalServiceDefinition(
        service_id=INSURANCE_PLAN_SERVICE_ID,
        version=INSURANCE_PLAN_SERVICE_VERSION,
        description=(
            "为指定客户制定可恢复、可人工审核的保险方案。服务内部管理主 Workflow 和"
            "其定价 Subworkflow，Lead Agent 只需把用户关于保险方案推荐的原话交给本服务。"
        ),
        exposure=ServiceExposure.LEAD_AND_INTERNAL,
        agent=ServiceAgentDefinition(
            model_name=None,
            prompt_version="insurance-plan-service-agent-v6",
            system_prompt=(
                "你是保险方案推荐服务内部的 ServiceAgent。你只负责判断如何操作本服务的"
                "完整 Primary Capability，不直接生成保险方案，不直接调用 Workflow Node。"
                "实例和 Run 目标全部由 target_policy 根据持久化状态确定；Tool Schema 不会"
                "提供 invocation_id、run_id 或 start_new_invocation，你不得在参数中补写或"
                "猜测这些字段。所有业务参数都放在 capability_input.command 中；"
                "selection_reason 只在 Capability Tool 参数根填写一次，绝不能放进 "
                "capability_input。首次明确要求制定方案时使用 command.action=start，且"
                " customer_id 必须来自用户本轮明确提供或确认的客户编码。若用户没有给出"
                "编码，必须调用 service_request_user_input 询问，不能从旧焦点、其它实例、"
                "历史示例或常识猜一个编码。已有待答项时，"
                "除非用户明确要求为另一位客户新建独立方案，否则不得再次 start。用户正在"
                "回答 pending_interactions 时，使用 command.action=respond，并逐字采用"
                "当前动态 Schema 用 const 固定的真实 interaction_id；task_id 由 Runtime"
                "定位，不在 Capability 输入中，不得自行增加。response.kind 必须与真实"
                " Interaction kind 一致，Input answer.field 必须与 InputRequest.path 一致。"
                "不得替用户接受 Review、确认或编造输入。用户只是询问进度时用 status，"
                "需要重新读取问题时用 interactions；只有状态可推进且没有待答交互时才用"
                " advance。无法唯一确定实例时调用 service_request_user_input。"
                "你必须通过一个合法 Tool Call 结束本轮，普通说明文字不能代表 Workflow "
                "已经启动、已经响应或已经推进。"
            ),
            max_model_rounds=5,
            max_tool_calls=6,
            max_recent_runs=12,
            timeout_seconds=120,
            # 当前保险环境使用的 DeepSeek OpenAI 兼容入口尚未确认支持 Provider ``strict``。
            # 因此本服务暂时关闭；本地完整 Pydantic 校验和修正协议始终生效。
            strict_tool_schema=False,
        ),
        capabilities=(capability,),
    )

    def resolve_subject(context: ServiceCapabilitySubjectContext) -> str | None:
        """把保险领域的 ``customer_id`` 映射为公共 ``subject_id``。

        解析器只读取已经通过 ``PlanRecommendationCapabilityInput`` 校验的参数，不读取
        Repository，也不重新理解用户原话。``start`` 明确选择新客户，因此返回
        ``customer_id``；后续 Action 只是操作已有运行，返回 ``None``，由 TargetPolicy
        从真实 ``ServiceInvocation`` / Run 回传原主体。若在这里让后续 Action 再填写客户
        编码，模型就可能把一次回答错误投递到另一位客户的方案。
        """

        request_model = PlanRecommendationCapabilityInput.model_validate(
            context.capability_input
        )
        if request_model.command.action == "start":
            return request_model.command.customer_id
        return None

    def primary_runs(
        context: ServiceCapabilityTargetContext,
    ) -> tuple[ServiceCapabilityRun, ...]:
        """返回当前活动实例中已经关联真实 Workflow 的 Primary Runs。"""

        invocation_ids = {item.id for item in context.invocations}
        return tuple(
            run
            for run in context.recent_runs
            if run.invocation_id in invocation_ids
            and run.service_id == context.service_definition.service_id
            and run.service_version == context.service_definition.version
            and run.capability_id == context.definition.capability_id
            and run.capability_version == context.definition.version
            and run.workflow_task_id is not None
        )

    def target_candidate(
        run: ServiceCapabilityRun,
        *,
        pending_interaction_ids: tuple[str, ...] | None = None,
    ) -> ServiceCapabilityTargetCandidate:
        """把 Primary Run 投影成不含完整业务数据的可执行目标候选。"""

        return ServiceCapabilityTargetCandidate(
            invocation_id=run.invocation_id,
            run_id=run.id,
            workflow_task_id=run.workflow_task_id,
            subject_id=run.subject_id,
            run_status=run.status.value,
            pending_interaction_ids=(
                pending_interaction_ids
                if pending_interaction_ids is not None
                else _snapshot_pending_interaction_ids(run)
            ),
        )

    async def live_interactions_by_run(
        context: ServiceCapabilityTargetContext,
        runs: tuple[ServiceCapabilityRun, ...],
    ) -> dict[str, tuple[WorkflowInteraction, ...]]:
        """从真实 Workflow Task 读取每个 Primary Run 当前仍可回答的完整 Interaction。

        ``ServiceCapabilityRun.output_data`` 只是上一次展示投影，不能作为提交权威来源。
        本函数不因快照里没有 ID 就跳过查询，避免进程恰好在 Workflow 已提交、服务投影尚未
        更新时漏掉新问题。返回的完整对象会继续校验 kind、path、candidate revision 和白名单。
        """

        result: dict[str, tuple[WorkflowInteraction, ...]] = {}
        for run in runs:
            if run.workflow_task_id is None:
                continue
            pending = await service.tasks.get_pending_interactions(
                run.workflow_task_id,
                owner_id=context.request.owner_id,
            )
            if pending:
                result[run.id] = pending
        return result

    def state_fingerprint(
        context: ServiceCapabilityTargetContext,
        *,
        runs: tuple[ServiceCapabilityRun, ...],
        live_interactions: dict[str, tuple[WorkflowInteraction, ...]],
    ) -> str:
        """生成 Target Decision 的稳定状态指纹，供取得租约后再次核对。"""

        payload = {
            "resolved_subject_id": context.resolved_subject_id,
            "invocations": sorted(
                (
                    item.id,
                    item.revision,
                    item.status.value,
                    item.primary_run_id,
                    item.subject_id,
                )
                for item in context.invocations
            ),
            "runs": sorted(
                (
                    item.id,
                    item.revision,
                    item.status.value,
                    item.workflow_task_id,
                    item.subject_id,
                )
                for item in runs
            ),
            "pending": sorted(
                (
                    run_id,
                    item.task_id,
                    item.id,
                    item.kind.value,
                    (
                        item.review_request.candidate_revision
                        if item.review_request is not None
                        else None
                    ),
                )
                for run_id, interactions in live_interactions.items()
                for item in interactions
            ),
        }
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def candidate_for(
        run: ServiceCapabilityRun,
        live_interactions: dict[str, tuple[WorkflowInteraction, ...]],
    ) -> ServiceCapabilityTargetCandidate:
        return target_candidate(
            run,
            pending_interaction_ids=tuple(
                item.id for item in live_interactions.get(run.id, ())
            ),
        )

    def repair_decision(
        *,
        reason_code: TargetReasonCode,
        fingerprint: str,
        instruction: str,
        candidates: tuple[ServiceCapabilityTargetCandidate, ...],
        allowed_actions: tuple[str, ...],
        forbidden_actions: tuple[str, ...] = (),
        required_interaction_ids: tuple[str, ...] = (),
        public_fallback: str,
    ) -> RepairTargetDecision:
        """为唯一真实候选构造可修正结论，并冻结预算耗尽后的明确 Error 出口。"""

        return RepairTargetDecision(
            reason_code=reason_code,
            state_fingerprint=fingerprint,
            repair=TargetRepairContract(
                allowed_actions=allowed_actions,
                forbidden_actions=forbidden_actions,
                required_interaction_ids=required_interaction_ids,
                candidates=candidates,
                instruction=instruction,
                fallback=TargetRejectedFallback(
                    public_message=public_fallback,
                    operator_summary=(
                        "保险方案目标修正未能在预算内满足持久化状态约束。"
                    ),
                    allowed_next_actions=("status", "interactions"),
                ),
            ),
        )

    async def resolve_target(
        context: ServiceCapabilityTargetContext,
    ) -> TargetPolicyDecision:
        """在租约、Run 创建和 Workflow 写入之前返回六种强类型目标结论。

        多候选、缺资料、状态已满足和模型 Action 冲突都是正常控制结果，不再抛 Python
        异常。只有 Repository/代码故障才允许异常离开本函数，并由 Runtime 归为内部错误。
        """

        request_model = PlanRecommendationCapabilityInput.model_validate(
            context.call.arguments
        )
        command = request_model.command
        call = context.call
        runs = primary_runs(context)
        live_interactions = await live_interactions_by_run(context, runs)
        fingerprint = state_fingerprint(
            context,
            runs=runs,
            live_interactions=live_interactions,
        )

        continuation = context.request.reply_to_continuation
        workflow_continuation = (
            continuation
            if isinstance(continuation, WorkflowInteractionContinuation)
            else None
        )
        reply_to_ids: set[str] = set()
        continuation_run_id: str | None = None
        if workflow_continuation is not None:
            reply_to_ids = set(workflow_continuation.workflow_interaction_ids)
            continuation_run_id = workflow_continuation.capability_run_id

        if command.action == "start":
            if call.invocation_id is not None or call.run_id is not None:
                return TargetRejectedDecision(
                    reason_code=TargetReasonCode.TARGET_FIELD_MISMATCH,
                    state_fingerprint=fingerprint,
                    public_message="启动新方案时不能复用已有实例或运行。",
                    operator_summary="start command carried an existing target",
                    allowed_next_actions=("start", "status", "interactions"),
                )
            customer_id = context.resolved_subject_id
            if not customer_id or customer_id != command.customer_id:
                # 按正常装配，这一分支会先被公共主体屏障拒绝。领域策略仍显式检查，避免
                # 以后有人绕过 ``subject_resolver`` 单独调用策略时创建无主体任务。
                return TargetRejectedDecision(
                    reason_code=TargetReasonCode.MISSING_SUBJECT,
                    state_fingerprint=fingerprint,
                    public_message="启动保险方案前必须先明确客户编码。",
                    operator_summary=(
                        "start command customer_id did not match resolved subject"
                    ),
                    allowed_next_actions=("重新提供客户编码",),
                )

            # 这是保险方案自己的领域前置条件，不是公共 ``subject_id`` 语义。按
            # ``owner_id + customer_id`` 查询时，不存在和属于其它 owner 对用户采用同一
            # 提示，避免通过客户编码探测其它账号的数据。
            profile_record = await service.customer_profiles.read_profile(
                owner_id=context.request.owner_id,
                customer_id=customer_id,
            )
            profile_identity_matches = (
                profile_record is not None
                and profile_record.profile.customer_id == customer_id
            )
            logger.info(
                json_log(
                    "insurance_plan_profile_preflight",
                    request_id=context.request.request_id,
                    owner_id=context.request.owner_id,
                    customer_id=customer_id,
                    profile_found=profile_record is not None,
                    profile_identity_matches=profile_identity_matches,
                    profile=(
                        profile_record.model_dump(mode="json")
                        if profile_record is not None
                        else None
                    ),
                    execution_started=False,
                )
            )
            if profile_record is None:
                return TargetInputDecision(
                    reason_code=TargetReasonCode.TARGET_NOT_FOUND,
                    state_fingerprint=fingerprint,
                    prompt=(
                        f"当前数据范围内找不到客户编码 {customer_id} 的正式客户档案。"
                        "请核对并提供正确的客户编码；如果尚未建档，请先完成客户档案创建。"
                    ),
                    required_fields=("customer_id",),
                    invocation_id=None,
                )
            if not profile_identity_matches:
                return TargetRejectedDecision(
                    reason_code=TargetReasonCode.CAPABILITY_SUBJECT_INVOCATION_MISMATCH,
                    state_fingerprint=fingerprint,
                    public_message="客户档案身份校验失败，本轮没有启动保险方案。",
                    operator_summary=(
                        "CustomerProfileService returned a profile whose customer_id "
                        "did not match the requested subject"
                    ),
                    allowed_next_actions=("联系开发人员检查客户档案数据",),
                )

            # 只阻止同一主体重复 start。其它客户的活动方案属于合法并行实例，不能因为
            # 当前焦点碰巧指向它们，就迫使用户先继续或结束旧方案。
            same_subject_unfinished = tuple(
                run
                for run in runs
                if not run.status.terminal and run.subject_id == customer_id
            )
            if same_subject_unfinished:
                candidates = tuple(
                    candidate_for(run, live_interactions)
                    for run in same_subject_unfinished
                )
                if len({item.invocation_id for item in candidates}) > 1:
                    return TargetSelectionDecision(
                        reason_code=TargetReasonCode.MULTIPLE_MATCHING_RUNS,
                        state_fingerprint=fingerprint,
                        prompt=(
                            f"客户 {customer_id} 当前有多个未结束的保险方案，请先选择"
                            "要继续的方案。"
                        ),
                        candidates=candidates,
                    )
                return repair_decision(
                    reason_code=TargetReasonCode.ACTION_CONFLICT,
                    fingerprint=fingerprint,
                    instruction=(
                        f"客户 {customer_id} 已有未结束方案。用户正在回答时改用 respond；"
                        "只想查看问题时改用 interactions；不要再次 start。"
                    ),
                    candidates=candidates,
                    allowed_actions=("respond", "interactions", "status"),
                    forbidden_actions=("start",),
                    required_interaction_ids=tuple(
                        item.id
                        for run in same_subject_unfinished
                        for item in live_interactions.get(run.id, ())
                    ),
                    public_fallback=(
                        f"客户 {customer_id} 已有进行中的保险方案，但系统无法安全判断"
                        "这句话要执行的操作。"
                    ),
                )
            return ResolvedTargetDecision(
                target=ServiceCapabilityTarget(
                    subject_id=customer_id,
                    start_new_invocation=True,
                ),
                reason_code=TargetReasonCode.NEW_INVOCATION_REQUIRED,
                state_fingerprint=fingerprint,
            )

        target_run: ServiceCapabilityRun | None = None
        pending_interaction: WorkflowInteraction | None = None

        if command.action == "respond":
            if continuation_run_id is not None:
                continuation_run = next(
                    (item for item in runs if item.id == continuation_run_id),
                    None,
                )
                if continuation_run is None:
                    return TargetRejectedDecision(
                        reason_code=TargetReasonCode.OWNER_SCOPE_MISMATCH,
                        state_fingerprint=fingerprint,
                        public_message="刚才展示的问题已不属于当前可访问的保险方案。",
                        operator_summary=(
                            "workflow continuation did not match an accessible primary run"
                        ),
                        allowed_next_actions=("interactions", "status"),
                    )
                if (
                    workflow_continuation is None
                    or workflow_continuation.service_invocation_id
                    != continuation_run.invocation_id
                    or workflow_continuation.workflow_task_id
                    != continuation_run.workflow_task_id
                ):
                    return TargetRejectedDecision(
                        reason_code=TargetReasonCode.OWNER_SCOPE_MISMATCH,
                        state_fingerprint=fingerprint,
                        public_message="刚才展示的问题与当前保险方案的定位信息不一致。",
                        operator_summary="workflow continuation lineage mismatch",
                        allowed_next_actions=("interactions", "status"),
                    )

            matching_pairs = tuple(
                (run, interaction)
                for run in runs
                for interaction in live_interactions.get(run.id, ())
                if interaction.id == command.interaction_id
            )
            if reply_to_ids and command.interaction_id not in reply_to_ids:
                reply_runs = tuple(
                    run
                    for run in runs
                    if reply_to_ids.intersection(
                        item.id for item in live_interactions.get(run.id, ())
                    )
                )
                candidates = tuple(
                    candidate_for(run, live_interactions) for run in reply_runs
                )
                if len({item.invocation_id for item in candidates}) > 1:
                    return TargetSelectionDecision(
                        reason_code=TargetReasonCode.MULTIPLE_MATCHING_RUNS,
                        state_fingerprint=fingerprint,
                        prompt="请选择本次回答对应的保险方案。",
                        candidates=candidates,
                    )
                if candidates:
                    return repair_decision(
                        reason_code=TargetReasonCode.TARGET_FIELD_MISMATCH,
                        fingerprint=fingerprint,
                        instruction=(
                            "必须使用 reply_to_continuation 中刚展示且仍为 PENDING 的真实 "
                            "interaction_id，并保留用户回答语义。"
                        ),
                        candidates=candidates,
                        allowed_actions=("respond",),
                        required_interaction_ids=tuple(sorted(reply_to_ids)),
                        public_fallback="系统无法把本次回答安全投递到刚才展示的问题。",
                    )

            if len(matching_pairs) > 1:
                candidates = tuple(
                    candidate_for(run, live_interactions)
                    for run, _interaction in matching_pairs
                )
                if len({item.invocation_id for item in candidates}) > 1:
                    return TargetSelectionDecision(
                        reason_code=TargetReasonCode.MULTIPLE_MATCHING_RUNS,
                        state_fingerprint=fingerprint,
                        prompt="同一回答可能对应多个保险方案，请先选择具体方案。",
                        candidates=candidates,
                    )
                return TargetRejectedDecision(
                    reason_code=TargetReasonCode.TARGET_AMBIGUOUS,
                    state_fingerprint=fingerprint,
                    public_message="当前待答项存在重复定位，系统未执行提交。",
                    operator_summary=(
                        "the same workflow interaction ID appeared more than once in one invocation"
                    ),
                    allowed_next_actions=("status",),
                )
            if not matching_pairs:
                snapshot_matches = tuple(
                    run
                    for run in runs
                    if _snapshot_contains_pending_interaction(
                        run,
                        interaction_id=command.interaction_id,
                    )
                )
                if len(snapshot_matches) == 1:
                    run = snapshot_matches[0]
                    return TargetNoActionDecision(
                        reason_code=TargetReasonCode.INTERACTION_ALREADY_RESOLVED,
                        state_fingerprint=fingerprint,
                        message=(
                            "该问题已经不再等待回答，本轮不会重复提交；可重新查看当前状态。"
                        ),
                        current_invocation_id=run.invocation_id,
                        current_run_id=run.id,
                        current_status=run.status.value,
                    )
                pending_runs = tuple(
                    run for run in runs if live_interactions.get(run.id)
                )
                candidates = tuple(
                    candidate_for(run, live_interactions) for run in pending_runs
                )
                if len({item.invocation_id for item in candidates}) > 1:
                    return TargetSelectionDecision(
                        reason_code=TargetReasonCode.MULTIPLE_MATCHING_RUNS,
                        state_fingerprint=fingerprint,
                        prompt="当前有多个保险方案正在等待回答，请先选择具体方案。",
                        candidates=candidates,
                    )
                if candidates:
                    return repair_decision(
                        reason_code=TargetReasonCode.INTERACTION_NOT_PENDING,
                        fingerprint=fingerprint,
                        instruction=(
                            "当前 interaction_id 不可回答。请使用候选中仍为 PENDING 的真实 ID。"
                        ),
                        candidates=candidates,
                        allowed_actions=("respond", "interactions"),
                        required_interaction_ids=tuple(
                            item.id
                            for run in pending_runs
                            for item in live_interactions.get(run.id, ())
                        ),
                        public_fallback="当前回答没有可安全投递的待答问题。",
                    )
                return TargetInputDecision(
                    reason_code=TargetReasonCode.NO_EXISTING_RUN,
                    state_fingerprint=fingerprint,
                    prompt="当前没有可回答的问题，请说明要查看哪个客户的方案或重新开始方案。",
                    required_fields=("customer_id", "requested_action"),
                )
            target_run, pending_interaction = matching_pairs[0]
            try:
                _to_workflow_interaction_response(
                    command.response,
                    pending_interaction=pending_interaction,
                )
            except (TypeError, ValueError):
                return repair_decision(
                    reason_code=TargetReasonCode.ACTION_CONFLICT,
                    fingerprint=fingerprint,
                    instruction=(
                        "回答结构必须与真实 Interaction 的 kind、Input path、Review revision "
                        "或 Selection 白名单完全一致；请根据候选中当前问题修正 response。"
                    ),
                    candidates=(candidate_for(target_run, live_interactions),),
                    allowed_actions=("respond",),
                    required_interaction_ids=(pending_interaction.id,),
                    public_fallback="本次回答格式与当前真实问题不匹配，未执行提交。",
                )
        elif call.run_id is not None:
            target_run = next((run for run in runs if run.id == call.run_id), None)
        elif call.invocation_id is not None:
            target_run = next(
                (run for run in runs if run.invocation_id == call.invocation_id),
                None,
            )
        elif continuation_run_id is not None:
            target_run = next(
                (run for run in runs if run.id == continuation_run_id),
                None,
            )
        elif (
            context.selected_invocation is not None
            and context.selected_invocation.primary_run_id is not None
        ):
            target_run = next(
                (
                    run
                    for run in runs
                    if run.id == context.selected_invocation.primary_run_id
                ),
                None,
            )
        elif command.action == "interactions" and len(live_interactions) == 1:
            only_run_id = next(iter(live_interactions))
            target_run = next((run for run in runs if run.id == only_run_id), None)
        elif len(runs) == 1:
            target_run = runs[0]

        if target_run is None:
            candidates = tuple(candidate_for(run, live_interactions) for run in runs)
            if len({item.invocation_id for item in candidates}) > 1:
                return TargetSelectionDecision(
                    reason_code=TargetReasonCode.MULTIPLE_MATCHING_RUNS,
                    state_fingerprint=fingerprint,
                    prompt="当前有多个保险方案，请选择本次要操作的客户方案。",
                    candidates=candidates,
                )
            if not candidates:
                return TargetInputDecision(
                    reason_code=TargetReasonCode.NO_EXISTING_RUN,
                    state_fingerprint=fingerprint,
                    prompt=(
                        "当前没有可继续的保险方案。请提供客户编码，并说明是否启动新方案。"
                    ),
                    required_fields=("customer_id", "requested_action"),
                )
            return TargetRejectedDecision(
                reason_code=TargetReasonCode.TARGET_AMBIGUOUS,
                state_fingerprint=fingerprint,
                public_message="当前保险方案目标无法唯一确定，未执行任何操作。",
                operator_summary="target remained ambiguous after deterministic selection",
                allowed_next_actions=("status", "interactions", "start"),
            )

        if (
            (
                call.invocation_id is not None
                and call.invocation_id != target_run.invocation_id
            )
            or (call.run_id is not None and call.run_id != target_run.id)
            or call.start_new_invocation
        ):
            return TargetRejectedDecision(
                reason_code=TargetReasonCode.TARGET_FIELD_MISMATCH,
                state_fingerprint=fingerprint,
                public_message="请求携带的目标与当前真实保险方案不一致。",
                operator_summary="explicit target assertion did not match resolved run",
                allowed_next_actions=("status", "interactions"),
            )

        task = await service.tasks.get_task(
            target_run.workflow_task_id or "",
            owner_id=context.request.owner_id,
        )
        if task is None or task.task_name != PLAN_RECOMMENDATION_TASK_NAME:
            return TargetRejectedDecision(
                reason_code=TargetReasonCode.TARGET_NOT_FOUND,
                state_fingerprint=fingerprint,
                public_message="目标保险方案任务已经不可用，未执行任何操作。",
                operator_summary="resolved primary run did not have an accessible task",
                allowed_next_actions=("start", "status"),
            )
        if not target_run.subject_id or task.subject_id != target_run.subject_id:
            # 旧的无主体 Run/Task 不做恢复兼容。后续 Action 只有在服务 Run 和 Workflow
            # Task 都已绑定同一主体时才可执行，避免一次 respond 在历史脏状态上串客户。
            return TargetRejectedDecision(
                reason_code=TargetReasonCode.CAPABILITY_SUBJECT_INVOCATION_MISMATCH,
                state_fingerprint=fingerprint,
                public_message="目标保险方案的主体信息不完整或不一致，本轮没有执行操作。",
                operator_summary=(
                    "primary run and workflow task did not share one non-empty subject"
                ),
                allowed_next_actions=("为正确客户重新启动方案",),
            )

        if command.action == "advance" and live_interactions.get(target_run.id):
            pending = live_interactions[target_run.id]
            return repair_decision(
                reason_code=TargetReasonCode.ACTION_CONFLICT,
                fingerprint=fingerprint,
                instruction=(
                    "当前仍有待答问题，不能 advance。用户正在回答时使用 respond；只想查看"
                    "问题时使用 interactions。"
                ),
                candidates=(candidate_for(target_run, live_interactions),),
                allowed_actions=("respond", "interactions"),
                forbidden_actions=("advance",),
                required_interaction_ids=tuple(item.id for item in pending),
                public_fallback="当前方案仍有待答问题，不能直接推进。",
            )

        if command.action in {"advance", "suspend", "cancel"} and task.status.terminal:
            return TargetNoActionDecision(
                reason_code=TargetReasonCode.RUN_ALREADY_TERMINAL,
                state_fingerprint=fingerprint,
                message="该保险方案已经结束，本轮不会重复执行生命周期操作。",
                current_invocation_id=target_run.invocation_id,
                current_run_id=target_run.id,
                current_status=task.status.value,
            )
        if command.action == "suspend" and task.status is TaskStatus.SUSPENDED:
            return TargetNoActionDecision(
                reason_code=TargetReasonCode.CURRENT_STATE_ALREADY_SATISFIES,
                state_fingerprint=fingerprint,
                message="该保险方案已经暂停，本轮不会重复暂停。",
                current_invocation_id=target_run.invocation_id,
                current_run_id=target_run.id,
                current_status=task.status.value,
            )
        if command.action == "resume" and task.status is not TaskStatus.SUSPENDED:
            if task.status.terminal:
                return TargetRejectedDecision(
                    reason_code=TargetReasonCode.ACTION_NOT_ALLOWED_IN_STATE,
                    state_fingerprint=fingerprint,
                    public_message="已经结束的保险方案不能恢复。",
                    operator_summary="resume requested for a terminal workflow task",
                    allowed_next_actions=("status", "start"),
                )
            return TargetNoActionDecision(
                reason_code=TargetReasonCode.CURRENT_STATE_ALREADY_SATISFIES,
                state_fingerprint=fingerprint,
                message="该保险方案当前并未暂停，本轮无需恢复。",
                current_invocation_id=target_run.invocation_id,
                current_run_id=target_run.id,
                current_status=task.status.value,
            )
        if command.action == "advance" and task.status is TaskStatus.SUSPENDED:
            return repair_decision(
                reason_code=TargetReasonCode.ACTION_NOT_ALLOWED_IN_STATE,
                fingerprint=fingerprint,
                instruction="当前任务已暂停；如需继续，请先使用 resume。",
                candidates=(candidate_for(target_run, live_interactions),),
                allowed_actions=("resume", "status"),
                forbidden_actions=("advance",),
                public_fallback="当前方案已暂停，不能直接推进。",
            )

        invocation = next(
            (
                item
                for item in context.invocations
                if item.id == target_run.invocation_id
            ),
            None,
        )
        if invocation is None or invocation.subject_id != target_run.subject_id:
            return TargetRejectedDecision(
                reason_code=TargetReasonCode.CAPABILITY_SUBJECT_INVOCATION_MISMATCH,
                state_fingerprint=fingerprint,
                public_message="目标保险方案实例的主体信息不一致，本轮没有执行操作。",
                operator_summary=(
                    "service invocation and primary run did not share one subject"
                ),
                allowed_next_actions=("为正确客户重新启动方案",),
            )
        interaction_revision = (
            pending_interaction.review_request.candidate_revision
            if pending_interaction is not None
            and pending_interaction.review_request is not None
            else None
        )
        return ResolvedTargetDecision(
            target=ServiceCapabilityTarget(
                subject_id=target_run.subject_id,
                invocation_id=target_run.invocation_id,
                run_id=target_run.id,
                start_new_invocation=False,
            ),
            reason_code=TargetReasonCode.UNIQUE_ACTIVE_RUN,
            state_fingerprint=fingerprint,
            invocation_revision=invocation.revision,
            run_revision=target_run.revision,
            interaction_revision=interaction_revision,
        )

    async def execute(
        context: ServiceCapabilityContext,
    ) -> ServiceCapabilityExecutionResult:
        command = PlanRecommendationCapabilityInput.model_validate(
            context.input_data
        ).command
        task_id = context.run.workflow_task_id
        if command.action == "start":
            if task_id is not None:
                raise ValueError("the primary workflow run has already been started")
            bound_customer_id = context.invocation.subject_id
            if not bound_customer_id or command.customer_id != bound_customer_id:
                # ``requires_subject``、resolver 和 TargetPolicy 理论上已经保证二者相同。
                # Handler 仍在真正创建 Workflow 前做最后一道领域断言；若装配被误改，
                # 宁可明确失败，也不能回退到任一值或创建 subject_id=None 的任务。
                raise ValueError(
                    "customer_id does not match the plan service invocation subject"
                )

            async def report_created_task(created_task: TaskInstance) -> None:
                await context.report_execution(
                    phase=ServiceExecutionPhase.WORKFLOW_COMMIT,
                    side_effect_state=ServiceSideEffectState.COMMITTED,
                    workflow_task_id=created_task.id,
                )

            task = await service.start_plan_recommendation(
                owner_id=context.request.owner_id,
                customer_id=command.customer_id,
                coverage_needs=command.coverage_needs,
                premium_budget=command.premium_budget,
                thread_id=context.request.thread_id,
                on_task_created=report_created_task,
            )
            # ``start_plan_recommendation`` 返回时，真实 Workflow Task 已经创建并完成了首轮
            # 推进。立即把 Task ID 与 COMMITTED 证据交给 Runtime；即使后面的展示输出
            # 组装失败，异常路径也能通过 Probe 找回真实 Task，而不会重复启动一份方案。
            await context.report_execution(
                phase=ServiceExecutionPhase.WORKFLOW_COMMIT,
                side_effect_state=ServiceSideEffectState.COMMITTED,
                workflow_task_id=task.id,
            )
        else:
            if task_id is None:
                raise ValueError(
                    f"workflow action {command.action} requires an existing workflow run"
                )
            task = await service.tasks.get_task(
                task_id,
                owner_id=context.request.owner_id,
            )
            if task is None or task.task_name != PLAN_RECOMMENDATION_TASK_NAME:
                raise KeyError("insurance plan workflow task is unavailable")
            await context.report_execution(
                phase=ServiceExecutionPhase.HANDLER_EXECUTION,
                side_effect_state=ServiceSideEffectState.STARTED,
                workflow_task_id=task.id,
            )
            if command.action == "status":
                pass
            elif command.action == "interactions":
                pass
            elif command.action == "respond":
                pending = await service.tasks.get_pending_interactions(
                    task.id,
                    owner_id=context.request.owner_id,
                )
                pending_interaction = next(
                    (item for item in pending if item.id == command.interaction_id),
                    None,
                )
                if pending_interaction is None:
                    raise ValueError(
                        "respond requires a real pending WorkflowInteraction"
                    )
                workflow_response = _to_workflow_interaction_response(
                    command.response,
                    pending_interaction=pending_interaction,
                )
                await service.tasks.respond_to_interaction(
                    owner_id=context.request.owner_id,
                    # Subworkflow/Workflow Run 的 Interaction 属于实际 child task；必须用
                    # 持久化 Interaction 自己的 task_id 精确投递，不能一律写根 task_id。
                    task_id=pending_interaction.task_id,
                    interaction_id=command.interaction_id,
                    response=workflow_response,
                )
                # Engine 会沿受管父子边推进根任务；Service Run 的权威关联仍是根 task_id，
                # 因此重新读取根快照，而不是把 child Task 投影成 Primary Run。
                refreshed_root = await service.tasks.get_task(
                    task_id,
                    owner_id=context.request.owner_id,
                )
                if refreshed_root is None:
                    raise KeyError(
                        "insurance plan root task disappeared after response"
                    )
                task = refreshed_root
            elif command.action == "advance":
                task = await service.tasks.advance_task(
                    task.id,
                    owner_id=context.request.owner_id,
                )
            elif command.action == "suspend":
                task = await service.tasks.suspend_task(
                    task.id,
                    owner_id=context.request.owner_id,
                    reason=command.lifecycle_reason,
                )
            elif command.action == "resume":
                task = await service.tasks.resume_task(
                    task.id,
                    owner_id=context.request.owner_id,
                )
            elif command.action == "cancel":
                task = await service.tasks.cancel_task(
                    task.id,
                    owner_id=context.request.owner_id,
                    reason=command.lifecycle_reason,
                )
            else:
                raise ValueError(f"unsupported plan workflow action: {command.action}")

            if command.action not in {"status", "interactions"}:
                # 到达这里说明 WorkflowTaskService 已经返回了新的真实 Task 快照。后续即使
                # Service Run 保存失败，本次回答或生命周期动作也不能再次自动执行。
                await context.report_execution(
                    phase=ServiceExecutionPhase.WORKFLOW_COMMIT,
                    side_effect_state=ServiceSideEffectState.COMMITTED,
                    workflow_task_id=task.id,
                )

        output = await _task_output(
            service,
            owner_id=context.request.owner_id,
            task=task,
        )
        run_status = _run_status(task)
        return ServiceCapabilityExecutionResult(
            status=run_status,
            output_data=output.model_dump(mode="json"),
            workflow_task_id=task.id,
            subject_id=task.subject_id,
            # 即使主 Workflow 已完成，也保留 ServiceInvocation 供同一会话查询结果；用户
            # 明确重新办理时创建新实例，不会覆盖本实例的审计链。
            complete_invocation=False,
            user_message=_user_message(output),
            error=(task.error or "insurance plan workflow failed")
            if run_status is CapabilityRunStatus.FAILED
            else None,
            workflow_failure=(
                task.failure if run_status is CapabilityRunStatus.FAILED else None
            ),
        )

    async def probe_workflow_state(
        *,
        owner_id: str,
        workflow_task_id: str,
    ) -> WorkflowCapabilityState:
        """只读投影真实保险方案 Task，供 Runtime 成功核对和异常对账。

        本函数不会调用 ``advance_task``、``respond_to_interaction`` 或任何外部写操作。
        如果没有它，Handler 在 Workflow 已推进后发生展示或持久化异常时，通用运行时无法
        区分“回答未消费”和“回答已消费但结果回写失败”。
        """

        task = await service.tasks.get_task(
            workflow_task_id,
            owner_id=owner_id,
        )
        if task is None or task.task_name != PLAN_RECOMMENDATION_TASK_NAME:
            raise KeyError("insurance plan workflow task is unavailable to probe")
        output = await _task_output(service, owner_id=owner_id, task=task)
        run_status = _run_status(task)
        return WorkflowCapabilityState(
            workflow_task_id=task.id,
            task_status=task.status.value,
            capability_run_status=run_status,
            subject_id=task.subject_id,
            output_data=output.model_dump(mode="json"),
            error=(task.error or "insurance plan workflow failed")
            if run_status is CapabilityRunStatus.FAILED
            else None,
            workflow_failure=(
                task.failure if run_status is CapabilityRunStatus.FAILED else None
            ),
            # `output.pending_interactions` 已由 `PlanInteractionView` 判别联合完成 Pydantic
            # 校验，其中每一项都是 `PlanInputInteractionView`、
            # `PlanConfirmationInteractionView`、`PlanReviewInteractionView` 或
            # `PlanSelectionInteractionView`，不是 Repository JSON 字典。这里必须使用
            # 属性访问；若沿用 `item["interaction_id"]`，真实 Workflow 虽已推进并创建
            # Interaction，执行后探针仍会抛出 “object is not subscriptable”，随后连
            # 只读故障对账也无法识别已经提交的 WAITING 状态。
            pending_interaction_ids=tuple(
                item.interaction_id for item in output.pending_interactions
            ),
            user_message=_user_message(output),
            state_fingerprint=_workflow_state_fingerprint(task=task, output=output),
        )

    return service_registration(
        definition,
        bind_service_capability(
            capability,
            execute,
            subject_resolver=resolve_subject,
            target_policy=resolve_target,
            workflow_state_probe=probe_workflow_state,
            model_input_schema_projector=_insurance_plan_model_input_schema,
        ),
    )


__all__ = [
    "INSURANCE_PLAN_PRIMARY_CAPABILITY_ID",
    "INSURANCE_PLAN_PRIMARY_CAPABILITY_VERSION",
    "INSURANCE_PLAN_SERVICE_ID",
    "INSURANCE_PLAN_SERVICE_VERSION",
    "INSURANCE_PLAN_SUBJECT_RESOLVER",
    "INSURANCE_PLAN_TARGET_POLICY",
    "PlanRecommendationCapabilityInput",
    "PlanRecommendationCapabilityOutput",
    "build_insurance_plan_service_registration",
]
