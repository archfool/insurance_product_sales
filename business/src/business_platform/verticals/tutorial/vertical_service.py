"""把教学指导主 Workflow 注册为统一垂直服务。

Lead Agent 只需要判断用户是否明确进入“编码 10086 的教学指导服务”，并把用户原话
交给一个 Gateway Tool。本模块负责教学服务内部的第二次路由：``ServiceAgent`` 只能
调用一项强类型 Primary Capability，再由 ``TargetPolicy`` 根据持久化状态定位真实
``ServiceInvocation``、``ServiceCapabilityRun`` 和 ``WorkflowInteraction``。

如果没有这一层，Lead Agent 就必须同时填写 ``action``、``task_id``、``interaction_id``
和不同类别的回答字典。这样既增加 Lead Agent 的选择负担，也容易把一位用户对某个问题
的回答投递到另一项并行教学任务。这里不改变教程 DAG，只替换它面向对话宿主的入口。
"""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from typing import Annotated, Any, Literal, NoReturn, TypeAlias

from pydantic import BaseModel, ConfigDict, Field

from business_platform.services import (
    CapabilityCompletionPolicy,
    CapabilityConcurrencyMode,
    CapabilityExecutorKind,
    CapabilityExposure,
    CapabilityRunStatus,
    RepairTargetDecision,
    ResolvedTargetDecision,
    ServiceAgentDefinition,
    ServiceCapabilityContext,
    ServiceCapabilityDefinition,
    ServiceCapabilityExecutionResult,
    ServiceCapabilityModelSchemaContext,
    ServiceCapabilityRun,
    ServiceCapabilityTarget,
    ServiceCapabilityTargetCandidate,
    ServiceCapabilityTargetContext,
    ServiceExecutionPhase,
    ServiceExposure,
    ServiceSideEffectState,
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
from business_platform.verticals.tutorial.constants import (
    TUTORIAL_TASK_CODE,
    TUTORIAL_TASK_NAME,
)
from business_platform.verticals.tutorial.service import TutorialService
from business_platform.verticals.tutorial.workflow import ArticleOutputInput
from business_platform.workflows import (
    ConfirmationRequest,
    DispatchSelectionRequest,
    InputRequest,
    InteractionKind,
    ReviewDecision,
    ReviewRequest,
    ReviewResponse,
    SideEffectLevel,
    TaskInstance,
    TaskStatus,
    WorkflowInteraction,
    WorkflowInteractionResponse,
)

TUTORIAL_GUIDANCE_SERVICE_ID = "tutorial.guidance"
# `DispatchSelectionRequest` 改变了公开 Interaction 输出 Schema，因此 Service 与 Primary
# Capability 同步硬切到新版本；目录不会同时注册旧版本，也不会把旧字段转换为新字段。
TUTORIAL_GUIDANCE_SERVICE_VERSION = "2"
TUTORIAL_GUIDANCE_PRIMARY_CAPABILITY_ID = "tutorial.guidance.primary"
TUTORIAL_GUIDANCE_PRIMARY_CAPABILITY_VERSION = "2"
TUTORIAL_GUIDANCE_TARGET_POLICY = "tutorial-guidance-workflow-target-v1"


class _StrictTutorialCapabilityModel(BaseModel):
    """教学 Capability 的封闭模型基类。

    Provider 看到的 JSON Schema、Runtime 的 Pydantic 校验和 Handler 的正式输入都由
    这些 Model 生成。``extra="forbid"`` 很重要：如果允许未知字段，模型猜出的
    ``task_id``、``reason`` 或错误层级可能被静默丢弃，随后只表现成难以定位的状态错误。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)


class TutorialTopicInputAnswer(_StrictTutorialCapabilityModel):
    """回答 ``/topic`` InputRequest 的唯一合法业务形状。"""

    field: Literal["topic"] = Field(
        description="必须与当前持久化 InputRequest.path 去掉前导斜杠后的值一致。"
    )
    value: str = Field(
        min_length=1,
        max_length=2_000,
        description="用户明确提供的文章主题；不得由 ServiceAgent 自行虚构。",
    )


class TutorialWritingRequirementsInputAnswer(_StrictTutorialCapabilityModel):
    """回答 ``/writing_requirements`` InputRequest 的唯一合法业务形状。"""

    field: Literal["writing_requirements"] = Field(
        description="必须与当前持久化 InputRequest.path 去掉前导斜杠后的值一致。"
    )
    value: str = Field(
        min_length=1,
        max_length=10_000,
        description="用户明确提出的篇幅、语气、受众、结构或格式要求。",
    )


TutorialInputAnswer: TypeAlias = Annotated[
    TutorialTopicInputAnswer | TutorialWritingRequirementsInputAnswer,
    Field(discriminator="field"),
]


class TutorialInputInteractionAnswer(_StrictTutorialCapabilityModel):
    kind: Literal["input"]
    answer: TutorialInputAnswer


class TutorialConfirmationInteractionAnswer(_StrictTutorialCapabilityModel):
    kind: Literal["confirmation"]
    approved: bool = Field(
        description="只记录用户对当前 ConfirmationRequest 的明确批准或拒绝。"
    )


class TutorialReviewInteractionAnswer(ReviewResponse):
    """保留公共 Review 语义，并增加 ServiceAgent 使用的类别判别字段。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["review"]


class TutorialSelectionInteractionAnswer(_StrictTutorialCapabilityModel):
    kind: Literal["selection"]
    selected_candidate_id: str = Field(
        min_length=1,
        description="必须来自当前 DispatchSelectionRequest.candidates 的真实候选 ID。",
    )


TutorialInteractionAnswer: TypeAlias = Annotated[
    TutorialInputInteractionAnswer
    | TutorialConfirmationInteractionAnswer
    | TutorialReviewInteractionAnswer
    | TutorialSelectionInteractionAnswer,
    Field(discriminator="kind"),
]


class StartTutorialCommand(_StrictTutorialCapabilityModel):
    """只在用户原话明确出现编码 10086 时启动新的教学任务。"""

    action: Literal["start"]
    task_code: Literal["10086"] = Field(
        description=(
            "固定启动门槛。只有用户原话明确包含完整编码 10086 时才能填写；"
            "不得猜测、补全或从历史任务复制。"
        )
    )
    topic: str | None = Field(
        default=None,
        min_length=1,
        max_length=2_000,
        description="用户本轮已经明确提供的文章主题；没有提供时省略。",
    )
    writing_requirements: str | None = Field(
        default=None,
        min_length=1,
        max_length=10_000,
        description="用户本轮已经明确提供的写作要求；没有提供时省略。",
    )


class StatusTutorialCommand(_StrictTutorialCapabilityModel):
    action: Literal["status"]


class ListTutorialInteractionsCommand(_StrictTutorialCapabilityModel):
    action: Literal["interactions"]


class RespondTutorialInteractionCommand(_StrictTutorialCapabilityModel):
    action: Literal["respond"]
    interaction_id: str = Field(
        min_length=1,
        description="必须是本轮受控 Continuation 中仍处于 PENDING 的真实 ID。",
    )
    response: TutorialInteractionAnswer


class AdvanceTutorialCommand(_StrictTutorialCapabilityModel):
    action: Literal["advance"]


class SuspendTutorialCommand(_StrictTutorialCapabilityModel):
    action: Literal["suspend"]
    lifecycle_reason: str = Field(
        min_length=1,
        max_length=2_000,
        description="用户提出暂停教学任务的原因；不得放在 capability_input 根部。",
    )


class ResumeTutorialCommand(_StrictTutorialCapabilityModel):
    action: Literal["resume"]


class CancelTutorialCommand(_StrictTutorialCapabilityModel):
    action: Literal["cancel"]
    lifecycle_reason: str = Field(
        min_length=1,
        max_length=2_000,
        description="用户提出取消教学任务的原因；不得放在 capability_input 根部。",
    )


TutorialGuidanceCommand: TypeAlias = Annotated[
    StartTutorialCommand
    | StatusTutorialCommand
    | ListTutorialInteractionsCommand
    | RespondTutorialInteractionCommand
    | AdvanceTutorialCommand
    | SuspendTutorialCommand
    | ResumeTutorialCommand
    | CancelTutorialCommand,
    Field(discriminator="action"),
]


class TutorialGuidanceCapabilityInput(_StrictTutorialCapabilityModel):
    """教学 Primary Capability 唯一的模型可见业务参数根。"""

    command: TutorialGuidanceCommand


class TutorialInputInteractionView(_StrictTutorialCapabilityModel):
    task_id: str
    interaction_id: str
    step_id: str
    kind: Literal["input"]
    input_request: InputRequest


class TutorialConfirmationInteractionView(_StrictTutorialCapabilityModel):
    task_id: str
    interaction_id: str
    step_id: str
    kind: Literal["confirmation"]
    confirmation_request: ConfirmationRequest


class TutorialReviewInteractionView(_StrictTutorialCapabilityModel):
    task_id: str
    interaction_id: str
    step_id: str
    kind: Literal["review"]
    review_request: ReviewRequest


class TutorialSelectionInteractionView(_StrictTutorialCapabilityModel):
    task_id: str
    interaction_id: str
    step_id: str
    kind: Literal["selection"]
    selection_request: DispatchSelectionRequest


TutorialInteractionView: TypeAlias = Annotated[
    TutorialInputInteractionView
    | TutorialConfirmationInteractionView
    | TutorialReviewInteractionView
    | TutorialSelectionInteractionView,
    Field(discriminator="kind"),
]


class TutorialFailedStep(_StrictTutorialCapabilityModel):
    step_id: str
    error: str


class TutorialGuidanceCapabilityOutput(_StrictTutorialCapabilityModel):
    """Lead Agent 继续教学任务所需的最小、强类型 Workflow 投影。"""

    task_id: str = Field(min_length=1)
    # 状态由 Workflow Repository 中的 ``TaskStatus`` 产生，模型不需要参与生成。
    # 输出 Model 仍然要使用同一 Enum，这样才能在 Handler 返回后及时拦住
    # 拼错或并不存在的状态，而不是把错误字符串继续传给 Lead Agent。
    status: TaskStatus
    pending_interactions: tuple[TutorialInteractionView, ...] = ()
    output_data: ArticleOutputInput | None = None
    failed_steps: tuple[TutorialFailedStep, ...] = ()
    error: str | None = None


def _interaction_view(interaction: WorkflowInteraction) -> TutorialInteractionView:
    """把持久化交互投影为不丢失原始请求的强类型展示对象。"""

    common = {
        "task_id": interaction.task_id,
        "interaction_id": interaction.id,
        "step_id": interaction.step_id,
    }
    if interaction.kind is InteractionKind.INPUT:
        if interaction.input_request is None:
            raise ValueError("INPUT interaction is missing InputRequest")
        return TutorialInputInteractionView(
            **common,
            kind="input",
            input_request=interaction.input_request,
        )
    if interaction.kind is InteractionKind.CONFIRMATION:
        if interaction.confirmation_request is None:
            raise ValueError("CONFIRMATION interaction is missing ConfirmationRequest")
        return TutorialConfirmationInteractionView(
            **common,
            kind="confirmation",
            confirmation_request=interaction.confirmation_request,
        )
    if interaction.kind is InteractionKind.REVIEW:
        if interaction.review_request is None:
            raise ValueError("REVIEW interaction is missing ReviewRequest")
        return TutorialReviewInteractionView(
            **common,
            kind="review",
            review_request=interaction.review_request,
        )
    if interaction.selection_request is None:
        raise ValueError("SELECTION interaction is missing DispatchSelectionRequest")
    return TutorialSelectionInteractionView(
        **common,
        kind="selection",
        selection_request=interaction.selection_request,
    )


def _to_workflow_response(
    answer: TutorialInteractionAnswer,
    *,
    pending_interaction: WorkflowInteraction,
) -> WorkflowInteractionResponse:
    """核对真实交互后，把服务回答确定性转换为 Workflow 回答。

    类型正确并不等于目标正确。例如 ``approved=true`` 本身合法，但不能回答
    ``/topic``；一个候选 ID 也可能属于另一轮 Dispatch。这里在任何 Repository 写入前
    同时核对 kind、Input path、Review revision 和 Selection 白名单。
    """

    if isinstance(answer, TutorialInputInteractionAnswer):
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
        return WorkflowInteractionResponse(
            input_patch={answer.answer.field: answer.answer.value}
        )

    if isinstance(answer, TutorialConfirmationInteractionAnswer):
        if pending_interaction.kind is not InteractionKind.CONFIRMATION:
            raise ValueError(
                "confirmation answer requires a real pending CONFIRMATION interaction"
            )
        return WorkflowInteractionResponse(approved=answer.approved)

    if isinstance(answer, TutorialReviewInteractionAnswer):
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
        return WorkflowInteractionResponse(
            review=ReviewResponse(
                decision=ReviewDecision(answer.decision),
                candidate_revision=answer.candidate_revision,
                instructions=answer.instructions,
            )
        )

    if isinstance(answer, TutorialSelectionInteractionAnswer):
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

    raise TypeError("unsupported tutorial interaction answer")


async def _task_output(
    service: TutorialService,
    *,
    owner_id: str,
    task: TaskInstance,
) -> TutorialGuidanceCapabilityOutput:
    """从真实任务树读取当前待答项，并生成稳定服务结果。

    `TaskInstance.output_data` 是一张以步骤 ID 为键的完整 DAG 输出表，不是教学服务对外
    声明的最终文章。只有 `finish-article` 才是这个垂直服务的正式结果来源，因此完成态
    必须先取出该步骤，再用 `ArticleOutputInput` 复核。如果直接把整张表交给
    `TutorialGuidanceCapabilityOutput`，Pydantic 会同时报告根 `article` 缺失和所有步骤
    ID 都是额外字段；更严重的是，执行后的故障对账也会经过本函数，导致真实已完成任务
    无法被 Runtime 识别。
    """

    pending = await service.tasks.get_pending_interactions(
        task.id,
        owner_id=owner_id,
    )
    failed_steps = tuple(
        TutorialFailedStep(
            step_id=step_id,
            error=state.error or "步骤失败，但没有记录更具体的错误。",
        )
        for step_id, state in task.steps.items()
        if state.status.value == "failed"
    )
    final_article: ArticleOutputInput | None = None
    if task.status is TaskStatus.COMPLETED:
        final_step_id = "finish-article"
        final_step_output = task.output_data.get(final_step_id)
        if final_step_output is None:
            available_step_ids = ", ".join(sorted(task.output_data)) or "<none>"
            raise ValueError(
                f"completed tutorial task {task.id!r} is missing the formal result "
                f"step {final_step_id!r}; available output step ids: "
                f"{available_step_ids}"
            )
        # 这里不能只做 dict.get("article")：正式 Model 校验会同时守住文章必填、长度上限
        # 和未知字段，确保执行返回与 workflow_state_probe 对账使用完全相同的输出合同。
        final_article = ArticleOutputInput.model_validate(final_step_output)

    return TutorialGuidanceCapabilityOutput(
        task_id=task.id,
        status=task.status,
        pending_interactions=tuple(_interaction_view(item) for item in pending),
        output_data=final_article,
        failed_steps=failed_steps,
        error=task.error,
    )


def _run_status(task: TaskInstance) -> CapabilityRunStatus:
    """把 Workflow 状态归约为服务层 Run 状态。"""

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
    output: TutorialGuidanceCapabilityOutput,
) -> str:
    """为异常对账生成稳定状态指纹，不依赖 Python 对象地址。"""

    value = {
        "task_id": task.id,
        "task_status": task.status.value,
        "task_revision": task.revision,
        "pending_interaction_ids": [
            item.interaction_id for item in output.pending_interactions
        ],
        "output": output.model_dump(mode="json"),
    }
    return hashlib.sha256(
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()


def _user_message(output: TutorialGuidanceCapabilityOutput) -> str:
    """给 Lead Agent 返回不会丢失受控交互语义的展示说明。"""

    if output.pending_interactions:
        return (
            "教学指导任务正在等待用户回答。请完整展示 pending_interactions 中对应请求的"
            "原始 prompt、reason、risk 和候选内容；ConfirmationRequest 尤其不得总结、"
            "改写或截断。收到回答后把用户原话交回本服务，不要自行构造任务 ID。"
        )
    if output.status is TaskStatus.COMPLETED:
        return "教学指导 Workflow 已完成，最终结果位于 output_data。"
    if output.status is TaskStatus.FAILED:
        return (
            "教学指导 Workflow 已失败。请明确展示 error 和 failed_steps，不要绕过该 "
            "Workflow 自行生成文章。"
        )
    if output.status is TaskStatus.CANCELLED:
        return "教学指导 Workflow 已取消。"
    return "教学指导 Workflow 已推进到当前稳定状态。"


def _snapshot_pending_interaction_ids(
    run: ServiceCapabilityRun,
) -> tuple[str, ...]:
    """从 Primary Run 最近输出读取公开的待答 ID；真实执行前仍会访问 Repository。"""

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


def _prune_unreachable_schema_definitions(schema: dict[str, Any]) -> dict[str, Any]:
    """动态收窄后删除不可达 ``$defs``，避免模型继续看到无关 Action。"""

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


def _tutorial_model_input_schema(
    context: ServiceCapabilityModelSchemaContext,
) -> dict[str, Any] | None:
    """根据紧邻上一用户轮次的可信 Continuation 收窄回答 Schema。

    收窄只帮助模型生成参数，不授予执行权限。``TargetPolicy`` 和 Workflow Repository
    在提交前仍会重新核对 Interaction 是否属于当前 owner、Run 且仍为 ``PENDING``。
    """

    continuation = context.request.reply_to_continuation
    if not isinstance(continuation, WorkflowInteractionContinuation):
        return None

    def fail_projection(reason: str) -> NoReturn:
        """拒绝把已确认的教学回答上下文重新扩大成完整 Lifecycle Schema。"""

        raise ValueError(
            "tutorial Workflow Continuation cannot be projected safely: "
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
        "input": "TutorialInputInteractionAnswer",
        "confirmation": "TutorialConfirmationInteractionAnswer",
        "review": "TutorialReviewInteractionAnswer",
        "selection": "TutorialSelectionInteractionAnswer",
    }
    response_definition = response_definition_by_kind.get(interaction_kind)
    if response_definition is None:
        fail_projection(f"unsupported interaction kind {interaction_kind!r}")

    schema = deepcopy(context.full_input_schema)
    definitions = schema.get("$defs")
    properties = schema.get("properties")
    if not isinstance(definitions, dict) or not isinstance(properties, dict):
        fail_projection("the full Capability Schema has no object properties/$defs")
    respond_schema = definitions.get("RespondTutorialInteractionCommand")
    response_schema = definitions.get(response_definition)
    if not isinstance(respond_schema, dict) or not isinstance(response_schema, dict):
        fail_projection("the respond command or response definition is missing")
    respond_properties = respond_schema.get("properties")
    if not isinstance(respond_properties, dict):
        fail_projection("the respond command is not an object schema")

    properties["command"] = {"$ref": "#/$defs/RespondTutorialInteractionCommand"}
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
        answer_definition = {
            "topic": "TutorialTopicInputAnswer",
            "writing_requirements": "TutorialWritingRequirementsInputAnswer",
        }.get(input_path)
        if answer_definition is None:
            fail_projection(f"unsupported INPUT path {input_path!r}")
        response_properties = response_schema.get("properties")
        if not isinstance(response_properties, dict):
            fail_projection("the INPUT response definition has no object properties")
        response_properties["answer"] = {"$ref": f"#/$defs/{answer_definition}"}

    schema["description"] = (
        f"当前轮只允许回答 interaction_id={interaction_id}、kind={interaction_kind} 的"
        " Workflow Interaction；运行时仍使用完整输入模型复核。"
    )
    return _prune_unreachable_schema_definitions(schema)


def build_tutorial_guidance_service_registration(service: TutorialService):
    """创建教学指导服务注册，并把强类型 Capability 绑定到 ``TutorialService``。"""

    capability = ServiceCapabilityDefinition(
        capability_id=TUTORIAL_GUIDANCE_PRIMARY_CAPABILITY_ID,
        version=TUTORIAL_GUIDANCE_PRIMARY_CAPABILITY_VERSION,
        description=(
            "启动或继续编码为 10086 的教学指导主 Workflow。capability_input.command "
            "必须使用 action 判别联合：start 只有在用户原话明确出现完整编码 10086 时"
            "才可使用；respond 必须按当前真实 INPUT、CONFIRMATION、REVIEW 或 SELECTION "
            "类型提交回答；status/interactions/advance/suspend/resume/cancel 只操作由"
            " TargetPolicy 定位的既有任务。实例 ID、Run ID 和 task_id 不由模型填写。"
        ),
        input_model=TutorialGuidanceCapabilityInput,
        output_model=TutorialGuidanceCapabilityOutput,
        executor_kind=CapabilityExecutorKind.WORKFLOW,
        exposure=CapabilityExposure.AGENT_AND_INTERNAL,
        side_effect=SideEffectLevel.WRITE,
        concurrency=CapabilityConcurrencyMode.SERIALIZED,
        execution_timeout_seconds=300,
        is_primary=True,
        requires_subject=False,
        can_create_invocation=True,
        target_policy=TUTORIAL_GUIDANCE_TARGET_POLICY,
        model_selects_target=False,
        completion_policy=CapabilityCompletionPolicy.RETURN_IMMEDIATELY,
    )
    definition = VerticalServiceDefinition(
        service_id=TUTORIAL_GUIDANCE_SERVICE_ID,
        version=TUTORIAL_GUIDANCE_SERVICE_VERSION,
        description=(
            "执行编码为 10086 的可恢复文章写作教学任务。Lead Agent 只负责选择本服务；"
            "服务内部负责启动、交互回答、生命周期和并行任务定位。"
        ),
        exposure=ServiceExposure.LEAD_AND_INTERNAL,
        agent=ServiceAgentDefinition(
            model_name=None,
            prompt_version="tutorial-guidance-service-agent-v2",
            system_prompt=(
                "你是编码 10086 教学指导服务内部的 ServiceAgent。你只选择当前唯一的完整"
                " Primary Capability，不直接写文章，也不调用 Workflow Node。只有用户"
                "原话明确包含完整编码 10086 并要求启动教学任务时，才可使用 start，并在"
                " command.task_code 填写字符串 10086；普通写作、润色或咨询绝不能启动。"
                "实例、Run 和 task_id 全部由 TargetPolicy 绑定，不得在参数中猜测。所有"
                "业务参数只放在 capability_input.command 中；selection_reason 只放在"
                " Capability Tool 参数最外层一次。用户正在回答 pending_interactions 时"
                "必须用 respond，使用当前动态 Schema 固定的真实 interaction_id，回答"
                "类别必须与真实 kind 一致。不得替用户确认、选择或补写事实。查询进度用"
                " status，重看问题用 interactions；有待答问题时不得 advance。你必须以"
                "一个合法 Tool Call 结束本轮，普通推理文本不能代表任务已经执行。"
            ),
            max_model_rounds=5,
            max_tool_calls=6,
            max_recent_runs=12,
            timeout_seconds=120,
            strict_tool_schema=False,
        ),
        capabilities=(capability,),
    )

    def primary_runs(
        context: ServiceCapabilityTargetContext,
    ) -> tuple[ServiceCapabilityRun, ...]:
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

    async def live_interactions_by_run(
        context: ServiceCapabilityTargetContext,
        runs: tuple[ServiceCapabilityRun, ...],
    ) -> dict[str, tuple[WorkflowInteraction, ...]]:
        result: dict[str, tuple[WorkflowInteraction, ...]] = {}
        for run in runs:
            pending = await service.tasks.get_pending_interactions(
                run.workflow_task_id or "",
                owner_id=context.request.owner_id,
            )
            if pending:
                result[run.id] = pending
        return result

    def candidate_for(
        run: ServiceCapabilityRun,
        live: dict[str, tuple[WorkflowInteraction, ...]],
    ) -> ServiceCapabilityTargetCandidate:
        return ServiceCapabilityTargetCandidate(
            invocation_id=run.invocation_id,
            run_id=run.id,
            workflow_task_id=run.workflow_task_id,
            run_status=run.status.value,
            pending_interaction_ids=tuple(item.id for item in live.get(run.id, ())),
        )

    def state_fingerprint(
        context: ServiceCapabilityTargetContext,
        *,
        runs: tuple[ServiceCapabilityRun, ...],
        live: dict[str, tuple[WorkflowInteraction, ...]],
    ) -> str:
        payload = {
            "invocations": sorted(
                (
                    item.id,
                    item.revision,
                    item.status.value,
                    item.primary_run_id,
                )
                for item in context.invocations
            ),
            "runs": sorted(
                (
                    item.id,
                    item.revision,
                    item.status.value,
                    item.workflow_task_id,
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
                for run_id, interactions in live.items()
                for item in interactions
            ),
        }
        return hashlib.sha256(
            json.dumps(
                payload,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()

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
                    operator_summary="教学任务目标修正未能在预算内满足持久化状态约束。",
                    allowed_next_actions=("status", "interactions"),
                ),
            ),
        )

    async def resolve_target(
        context: ServiceCapabilityTargetContext,
    ) -> TargetPolicyDecision:
        """在创建实例、取得租约和写 Workflow 之前唯一确定执行目标。"""

        command = TutorialGuidanceCapabilityInput.model_validate(
            context.call.arguments
        ).command
        runs = primary_runs(context)
        live = await live_interactions_by_run(context, runs)
        fingerprint = state_fingerprint(context, runs=runs, live=live)

        continuation = context.request.reply_to_continuation
        workflow_continuation = (
            continuation
            if isinstance(continuation, WorkflowInteractionContinuation)
            else None
        )
        continuation_run_id = (
            workflow_continuation.capability_run_id
            if workflow_continuation is not None
            else None
        )
        reply_to_ids = (
            set(workflow_continuation.workflow_interaction_ids)
            if workflow_continuation is not None
            else set()
        )

        if command.action == "start":
            # ``Literal["10086"]`` 只能证明模型生成的值正确，不能证明用户说过该编码。
            # 这道服务端检查阻止模型因 Prompt 误判而替用户补全启动授权。
            if TUTORIAL_TASK_CODE not in context.request.user_request:
                return TargetRejectedDecision(
                    reason_code=TargetReasonCode.ACTION_NOT_ALLOWED_IN_STATE,
                    state_fingerprint=fingerprint,
                    public_message=(
                        "用户原话没有明确包含完整编码 10086，本轮不会启动教学指导任务。"
                    ),
                    operator_summary=(
                        "tutorial start was selected without explicit task code in user request"
                    ),
                    allowed_next_actions=(),
                )
            if workflow_continuation is not None:
                continuation_run = next(
                    (item for item in runs if item.id == continuation_run_id),
                    None,
                )
                if continuation_run is not None:
                    return repair_decision(
                        reason_code=TargetReasonCode.ACTION_CONFLICT,
                        fingerprint=fingerprint,
                        instruction=(
                            "本轮正在回答刚展示的教学问题，必须使用 respond；不得新建任务。"
                        ),
                        candidates=(candidate_for(continuation_run, live),),
                        allowed_actions=("respond", "interactions"),
                        forbidden_actions=("start",),
                        required_interaction_ids=tuple(sorted(reply_to_ids)),
                        public_fallback="系统无法把回答安全投递到刚才的教学问题。",
                    )
            return ResolvedTargetDecision(
                target=ServiceCapabilityTarget(start_new_invocation=True),
                reason_code=TargetReasonCode.NEW_INVOCATION_REQUIRED,
                state_fingerprint=fingerprint,
            )

        target_run: ServiceCapabilityRun | None = None
        pending_interaction: WorkflowInteraction | None = None

        if command.action == "respond":
            if workflow_continuation is not None:
                continuation_run = next(
                    (item for item in runs if item.id == continuation_run_id),
                    None,
                )
                if (
                    continuation_run is None
                    or workflow_continuation.service_invocation_id
                    != continuation_run.invocation_id
                    or workflow_continuation.workflow_task_id
                    != continuation_run.workflow_task_id
                ):
                    return TargetRejectedDecision(
                        reason_code=TargetReasonCode.OWNER_SCOPE_MISMATCH,
                        state_fingerprint=fingerprint,
                        public_message="刚才展示的问题与当前教学任务定位不一致。",
                        operator_summary="tutorial workflow continuation lineage mismatch",
                        allowed_next_actions=("interactions", "status"),
                    )

            matching_pairs = tuple(
                (run, interaction)
                for run in runs
                for interaction in live.get(run.id, ())
                if interaction.id == command.interaction_id
            )
            if reply_to_ids and command.interaction_id not in reply_to_ids:
                reply_runs = tuple(
                    run
                    for run in runs
                    if reply_to_ids.intersection(
                        item.id for item in live.get(run.id, ())
                    )
                )
                candidates = tuple(candidate_for(run, live) for run in reply_runs)
                if len({item.invocation_id for item in candidates}) > 1:
                    return TargetSelectionDecision(
                        reason_code=TargetReasonCode.MULTIPLE_MATCHING_RUNS,
                        state_fingerprint=fingerprint,
                        prompt="请选择本次回答对应的教学任务。",
                        candidates=candidates,
                    )
                if candidates:
                    return repair_decision(
                        reason_code=TargetReasonCode.TARGET_FIELD_MISMATCH,
                        fingerprint=fingerprint,
                        instruction=(
                            "删除错误 interaction_id，改用刚展示且仍为 PENDING 的真实 ID；"
                            "同时保留用户回答的原意和正确 response.kind。"
                        ),
                        candidates=candidates,
                        allowed_actions=("respond",),
                        required_interaction_ids=tuple(sorted(reply_to_ids)),
                        public_fallback="系统无法把回答安全投递到刚才的教学问题。",
                    )

            if len(matching_pairs) > 1:
                candidates = tuple(
                    candidate_for(run, live) for run, _ in matching_pairs
                )
                if len({item.invocation_id for item in candidates}) > 1:
                    return TargetSelectionDecision(
                        reason_code=TargetReasonCode.MULTIPLE_MATCHING_RUNS,
                        state_fingerprint=fingerprint,
                        prompt="同一回答可能对应多个教学任务，请先选择具体任务。",
                        candidates=candidates,
                    )
                return TargetRejectedDecision(
                    reason_code=TargetReasonCode.TARGET_AMBIGUOUS,
                    state_fingerprint=fingerprint,
                    public_message="当前待答项存在重复定位，本轮未执行提交。",
                    operator_summary=(
                        "the same tutorial interaction ID appeared more than once"
                    ),
                    allowed_next_actions=("status",),
                )

            if not matching_pairs:
                snapshot_match = next(
                    (
                        run
                        for run in runs
                        if command.interaction_id
                        in _snapshot_pending_interaction_ids(run)
                    ),
                    None,
                )
                if snapshot_match is not None:
                    return TargetNoActionDecision(
                        reason_code=TargetReasonCode.INTERACTION_ALREADY_RESOLVED,
                        state_fingerprint=fingerprint,
                        message="该问题已经不再等待回答，本轮不会重复提交。",
                        current_invocation_id=snapshot_match.invocation_id,
                        current_run_id=snapshot_match.id,
                        current_status=snapshot_match.status.value,
                    )
                pending_runs = tuple(run for run in runs if live.get(run.id))
                candidates = tuple(candidate_for(run, live) for run in pending_runs)
                if len({item.invocation_id for item in candidates}) > 1:
                    return TargetSelectionDecision(
                        reason_code=TargetReasonCode.MULTIPLE_MATCHING_RUNS,
                        state_fingerprint=fingerprint,
                        prompt="当前有多个教学任务正在等待回答，请先选择具体任务。",
                        candidates=candidates,
                    )
                if candidates:
                    return repair_decision(
                        reason_code=TargetReasonCode.INTERACTION_NOT_PENDING,
                        fingerprint=fingerprint,
                        instruction=(
                            "当前 interaction_id 不可回答。请使用候选中仍为 PENDING 的"
                            "真实 ID，并按真实 kind 重新生成完整 response。"
                        ),
                        candidates=candidates,
                        allowed_actions=("respond", "interactions"),
                        required_interaction_ids=tuple(
                            item.id
                            for run in pending_runs
                            for item in live.get(run.id, ())
                        ),
                        public_fallback="当前回答没有可安全投递的待答问题。",
                    )
                return TargetInputDecision(
                    reason_code=TargetReasonCode.NO_EXISTING_RUN,
                    state_fingerprint=fingerprint,
                    prompt=(
                        "当前没有可回答的教学问题。请说明要查看哪项任务，或明确说出"
                        "编码 10086 后启动新任务。"
                    ),
                    required_fields=("requested_action",),
                )

            target_run, pending_interaction = matching_pairs[0]
            try:
                _to_workflow_response(
                    command.response,
                    pending_interaction=pending_interaction,
                )
            except (TypeError, ValueError):
                return repair_decision(
                    reason_code=TargetReasonCode.ACTION_CONFLICT,
                    fingerprint=fingerprint,
                    instruction=(
                        "response 必须与真实 Interaction 的 kind、Input path、Review "
                        "revision 或 Selection 白名单完全一致；请按当前候选重新生成。"
                    ),
                    candidates=(candidate_for(target_run, live),),
                    allowed_actions=("respond",),
                    required_interaction_ids=(pending_interaction.id,),
                    public_fallback="本次回答格式与当前教学问题不匹配，未执行提交。",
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
        elif command.action == "interactions" and len(live) == 1:
            only_run_id = next(iter(live))
            target_run = next((run for run in runs if run.id == only_run_id), None)
        elif len(runs) == 1:
            target_run = runs[0]

        if target_run is None:
            candidates = tuple(candidate_for(run, live) for run in runs)
            if len({item.invocation_id for item in candidates}) > 1:
                return TargetSelectionDecision(
                    reason_code=TargetReasonCode.MULTIPLE_MATCHING_RUNS,
                    state_fingerprint=fingerprint,
                    prompt="当前有多个教学任务，请选择本次要操作的任务。",
                    candidates=candidates,
                )
            if not candidates:
                return TargetInputDecision(
                    reason_code=TargetReasonCode.NO_EXISTING_RUN,
                    state_fingerprint=fingerprint,
                    prompt=(
                        "当前没有可继续的教学任务。如需新建，请明确要求启动编码为 10086 "
                        "的教学指导任务。"
                    ),
                    required_fields=("requested_action", "task_code"),
                )
            return TargetRejectedDecision(
                reason_code=TargetReasonCode.TARGET_AMBIGUOUS,
                state_fingerprint=fingerprint,
                public_message="当前教学任务目标无法唯一确定，本轮未执行任何操作。",
                operator_summary="tutorial target remained ambiguous",
                allowed_next_actions=("status", "interactions", "start"),
            )

        task = await service.tasks.get_task(
            target_run.workflow_task_id or "",
            owner_id=context.request.owner_id,
        )
        if task is None or task.task_name != TUTORIAL_TASK_NAME:
            return TargetRejectedDecision(
                reason_code=TargetReasonCode.TARGET_NOT_FOUND,
                state_fingerprint=fingerprint,
                public_message="目标教学任务已经不可用，本轮未执行任何操作。",
                operator_summary="resolved tutorial run did not have an accessible task",
                allowed_next_actions=("start", "status"),
            )

        if command.action == "advance" and live.get(target_run.id):
            pending = live[target_run.id]
            return repair_decision(
                reason_code=TargetReasonCode.ACTION_CONFLICT,
                fingerprint=fingerprint,
                instruction=(
                    "当前仍有待答问题，不能 advance。用户正在回答时改用 respond；"
                    "只想重看问题时使用 interactions。"
                ),
                candidates=(candidate_for(target_run, live),),
                allowed_actions=("respond", "interactions"),
                forbidden_actions=("advance",),
                required_interaction_ids=tuple(item.id for item in pending),
                public_fallback="当前教学任务仍有待答问题，不能直接推进。",
            )

        if command.action in {"advance", "suspend", "cancel"} and task.status.terminal:
            return TargetNoActionDecision(
                reason_code=TargetReasonCode.RUN_ALREADY_TERMINAL,
                state_fingerprint=fingerprint,
                message="该教学任务已经结束，本轮不会重复执行生命周期操作。",
                current_invocation_id=target_run.invocation_id,
                current_run_id=target_run.id,
                current_status=task.status.value,
            )
        if command.action == "suspend" and task.status is TaskStatus.SUSPENDED:
            return TargetNoActionDecision(
                reason_code=TargetReasonCode.CURRENT_STATE_ALREADY_SATISFIES,
                state_fingerprint=fingerprint,
                message="该教学任务已经暂停，本轮不会重复暂停。",
                current_invocation_id=target_run.invocation_id,
                current_run_id=target_run.id,
                current_status=task.status.value,
            )
        if command.action == "resume" and task.status is not TaskStatus.SUSPENDED:
            if task.status.terminal:
                return TargetRejectedDecision(
                    reason_code=TargetReasonCode.ACTION_NOT_ALLOWED_IN_STATE,
                    state_fingerprint=fingerprint,
                    public_message="已经结束的教学任务不能恢复。",
                    operator_summary="resume requested for a terminal tutorial task",
                    allowed_next_actions=("status", "start"),
                )
            return TargetNoActionDecision(
                reason_code=TargetReasonCode.CURRENT_STATE_ALREADY_SATISFIES,
                state_fingerprint=fingerprint,
                message="该教学任务当前并未暂停，本轮无需恢复。",
                current_invocation_id=target_run.invocation_id,
                current_run_id=target_run.id,
                current_status=task.status.value,
            )
        if command.action == "advance" and task.status is TaskStatus.SUSPENDED:
            return repair_decision(
                reason_code=TargetReasonCode.ACTION_NOT_ALLOWED_IN_STATE,
                fingerprint=fingerprint,
                instruction="当前任务已暂停；如需继续，请先使用 resume。",
                candidates=(candidate_for(target_run, live),),
                allowed_actions=("resume", "status"),
                forbidden_actions=("advance",),
                public_fallback="当前教学任务已暂停，不能直接推进。",
            )

        invocation = next(
            (
                item
                for item in context.invocations
                if item.id == target_run.invocation_id
            ),
            None,
        )
        interaction_revision = (
            pending_interaction.review_request.candidate_revision
            if pending_interaction is not None
            and pending_interaction.review_request is not None
            else None
        )
        return ResolvedTargetDecision(
            target=ServiceCapabilityTarget(
                invocation_id=target_run.invocation_id,
                run_id=target_run.id,
                start_new_invocation=False,
            ),
            reason_code=TargetReasonCode.UNIQUE_ACTIVE_RUN,
            state_fingerprint=fingerprint,
            invocation_revision=(
                invocation.revision if invocation is not None else None
            ),
            run_revision=target_run.revision,
            interaction_revision=interaction_revision,
        )

    async def execute(
        context: ServiceCapabilityContext,
    ) -> ServiceCapabilityExecutionResult:
        """执行唯一已通过 TargetPolicy 的教学 Workflow 命令。"""

        command = TutorialGuidanceCapabilityInput.model_validate(
            context.input_data
        ).command
        task_id = context.run.workflow_task_id
        if command.action == "start":
            if task_id is not None:
                raise ValueError("the tutorial primary run has already been started")

            async def report_created_task(created_task: TaskInstance) -> None:
                await context.report_execution(
                    phase=ServiceExecutionPhase.WORKFLOW_COMMIT,
                    side_effect_state=ServiceSideEffectState.COMMITTED,
                    workflow_task_id=created_task.id,
                )

            task = await service.start_tutorial(
                owner_id=context.request.owner_id,
                thread_id=context.request.thread_id,
                topic=command.topic,
                writing_requirements=command.writing_requirements,
                on_task_created=report_created_task,
            )
            await context.report_execution(
                phase=ServiceExecutionPhase.WORKFLOW_COMMIT,
                side_effect_state=ServiceSideEffectState.COMMITTED,
                workflow_task_id=task.id,
            )
        else:
            if task_id is None:
                raise ValueError(
                    f"tutorial action {command.action} requires an existing workflow run"
                )
            task = await service.tasks.get_task(
                task_id,
                owner_id=context.request.owner_id,
            )
            if task is None or task.task_name != TUTORIAL_TASK_NAME:
                raise KeyError("tutorial workflow task is unavailable")
            await context.report_execution(
                phase=ServiceExecutionPhase.HANDLER_EXECUTION,
                side_effect_state=ServiceSideEffectState.STARTED,
                workflow_task_id=task.id,
            )
            if command.action in {"status", "interactions"}:
                pass
            elif command.action == "respond":
                pending = await service.tasks.get_pending_interactions(
                    task.id,
                    owner_id=context.request.owner_id,
                )
                interaction = next(
                    (item for item in pending if item.id == command.interaction_id),
                    None,
                )
                if interaction is None:
                    raise ValueError(
                        "respond requires a real pending WorkflowInteraction"
                    )
                response = _to_workflow_response(
                    command.response,
                    pending_interaction=interaction,
                )
                await service.tasks.respond_to_interaction(
                    owner_id=context.request.owner_id,
                    task_id=interaction.task_id,
                    interaction_id=interaction.id,
                    response=response,
                )
                refreshed_root = await service.tasks.get_task(
                    task_id,
                    owner_id=context.request.owner_id,
                )
                if refreshed_root is None:
                    raise KeyError("tutorial root task disappeared after response")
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
                raise ValueError(
                    f"unsupported tutorial workflow action: {command.action}"
                )

            if command.action not in {"status", "interactions"}:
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
            complete_invocation=False,
            user_message=_user_message(output),
            error=(task.error or "tutorial workflow failed")
            if run_status is CapabilityRunStatus.FAILED
            else None,
        )

    async def probe_workflow_state(
        *,
        owner_id: str,
        workflow_task_id: str,
    ) -> WorkflowCapabilityState:
        """只读真实 Task，供 Handler 提交后异常的确定性对账使用。"""

        task = await service.tasks.get_task(workflow_task_id, owner_id=owner_id)
        if task is None or task.task_name != TUTORIAL_TASK_NAME:
            raise KeyError("tutorial workflow task is unavailable to probe")
        output = await _task_output(service, owner_id=owner_id, task=task)
        run_status = _run_status(task)
        return WorkflowCapabilityState(
            workflow_task_id=task.id,
            task_status=task.status.value,
            capability_run_status=run_status,
            output_data=output.model_dump(mode="json"),
            error=(task.error or "tutorial workflow failed")
            if run_status is CapabilityRunStatus.FAILED
            else None,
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
            target_policy=resolve_target,
            workflow_state_probe=probe_workflow_state,
            model_input_schema_projector=_tutorial_model_input_schema,
        ),
    )


__all__ = [
    "TUTORIAL_GUIDANCE_PRIMARY_CAPABILITY_ID",
    "TUTORIAL_GUIDANCE_PRIMARY_CAPABILITY_VERSION",
    "TUTORIAL_GUIDANCE_SERVICE_ID",
    "TUTORIAL_GUIDANCE_SERVICE_VERSION",
    "TUTORIAL_GUIDANCE_TARGET_POLICY",
    "TutorialGuidanceCapabilityInput",
    "TutorialGuidanceCapabilityOutput",
    "build_tutorial_guidance_service_registration",
]
