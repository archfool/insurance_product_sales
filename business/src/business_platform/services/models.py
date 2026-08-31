"""垂直服务定义、运行实例、能力运行和路由审计的公共数据契约。

本模块位于 Lead Agent 与 ``business_platform.workflows`` 之间。Workflow 层只关心一张
DAG 怎样推进；服务层则关心“用户进入了哪个垂直服务、当前操作哪一个服务实例、应该
调用哪一种完整能力”。把两类状态分开后，同一服务可以同时存在多个客户实例，也可以
在一个服务内部选择 Handler 或完整 Workflow，而不需要把任意 Workflow Node 暴露给
Lead Agent。

``VerticalServiceDefinition`` 和 ``ServiceCapabilityDefinition`` 是启动期静态配置，
其中保存 Pydantic Model 类，不能写入数据库。``ServiceInvocation``、
``ServiceCapabilityRun``、``ServiceInteraction`` 和 ``ServiceRoutingDecision`` 才是会被
Repository 持久化的运行快照。若省略这层区分，把当前客户或 ``task_id`` 放进静态服务
对象，同一个进程内的并行请求就会互相覆盖；若把服务状态塞进 ``TaskInstance``，又会
把服务路由和 DAG 状态机重新耦合在一起。
"""

from __future__ import annotations

import re
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Literal, Self, TypeAlias
from uuid import uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    field_validator,
    model_validator,
)

from business_platform.workflows.models import (
    ExecutionUsage,
    SideEffectLevel,
    WorkflowFailure,
    utc_now,
)

_IDENTIFIER = re.compile(r"[A-Za-z][A-Za-z0-9_.-]*\Z")


def _normalized_identifier(value: str, *, field_name: str) -> str:
    """规范化启动期标识，并保证它能稳定用于 Tool 名、索引和审计字段。"""

    normalized = value.strip()
    if not _IDENTIFIER.fullmatch(normalized):
        raise ValueError(
            f"{field_name} must start with a letter and contain only letters, "
            "digits, dot, underscore or hyphen"
        )
    return normalized


class ServiceExposure(StrEnum):
    """说明整个垂直服务允许从哪些入口被调用。"""

    LEAD = "lead"
    INTERNAL = "internal"
    LEAD_AND_INTERNAL = "lead_and_internal"


class CapabilityExposure(StrEnum):
    """说明一个 ``ServiceCapability`` 是否进入 ``ServiceAgent`` 的 Tool scope。

    ``AGENT`` 并不表示 Lead Agent 能直接看到该能力；它只表示服务内部的
    ``ServiceAgent`` 可以选择。``INTERNAL`` 用于只允许可信 Python 服务调用的能力，
    例如另一个服务已经完成 Schema 校验后的结构化读取。
    """

    AGENT = "agent"
    INTERNAL = "internal"
    AGENT_AND_INTERNAL = "agent_and_internal"


class CapabilityExecutorKind(StrEnum):
    """区分一次性 Handler 与可跨多轮恢复的完整 Workflow。"""

    HANDLER = "handler"
    WORKFLOW = "workflow"


class CapabilityConcurrencyMode(StrEnum):
    """同一 ``ServiceInvocation`` 内能力调用的并发策略。

    只读能力可以并行；任何可能改变服务实例、主体资料或外部状态的能力都应使用
    ``SERIALIZED``。这项声明不会替代业务权限，运行时仍会核对 owner、状态和租约。
    """

    PARALLEL_READ = "parallel_read"
    SERIALIZED = "serialized"


class CapabilityCompletionPolicy(StrEnum):
    """规定一个真实 Capability 结果产生后，ServiceAgent 是否还能继续调用模型。

    ``RETURN_IMMEDIATELY`` 用于完整写操作和长期 Workflow：一次 Handler/Executor 返回
    已经代表本轮唯一业务动作，继续让模型选择 Tool 会产生重复提交风险。
    ``CONTINUE_UNTIL_EXPLICIT_FINISH`` 只用于明确允许组合的能力，例如先读取完整文档再
    更新；模型必须通过 ``service_finish`` 显式结束，普通推理文字没有结束权。
    """

    RETURN_IMMEDIATELY = "return_immediately"
    CONTINUE_UNTIL_EXPLICIT_FINISH = "continue_until_explicit_finish"


class ServiceCallMode(StrEnum):
    """服务主动调用另一个服务时，父调用是否等待其结果。"""

    AWAIT_RESULT = "await_result"
    BACKGROUND = "background"


class ServiceInvocationStatus(StrEnum):
    """一个可重复、可并行的服务运行实例的生命周期。"""

    READY = "ready"
    ROUTING = "routing"
    ACTIVE = "active"
    WAITING_INTERACTION = "waiting_interaction"
    COMPLETED = "completed"
    FAILED = "failed"
    SUSPENDED = "suspended"
    CANCELLED = "cancelled"

    @property
    def terminal(self) -> bool:
        """当前实例是否已经不能再接受正常能力调用。"""

        return self in {
            type(self).COMPLETED,
            type(self).FAILED,
            type(self).CANCELLED,
        }


class CapabilityRunStatus(StrEnum):
    """一次 Handler 执行或一张完整 Workflow 运行的服务级状态。"""

    PENDING = "pending"
    RUNNING = "running"
    WAITING = "waiting"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def terminal(self) -> bool:
        """当前能力运行是否已经结束。"""

        return self in {
            type(self).COMPLETED,
            type(self).FAILED,
            type(self).CANCELLED,
        }


class ServiceInteractionKind(StrEnum):
    """服务路由层需要用户补充的三类结构化交互。"""

    INPUT = "input"
    SELECTION = "selection"
    CONFIRMATION = "confirmation"


class ServiceInteractionStatus(StrEnum):
    """服务级交互是否仍等待回答。"""

    PENDING = "pending"
    RESOLVED = "resolved"
    CANCELLED = "cancelled"


class ServiceRoutingSource(StrEnum):
    """一次路由选择由哪一层作出。"""

    RULE = "rule"
    AI = "ai"
    SYSTEM = "system"
    USER_INTERACTION = "user_interaction"


class ServiceRoutingRuleAction(StrEnum):
    """确定性路由规则的统一返回动作。"""

    PASS = "pass"
    SELECT = "select"
    BLOCK = "block"


class TargetDecisionKind(StrEnum):
    """``TargetPolicy`` 在任何业务执行前可以作出的六种固定结论。"""

    RESOLVED = "resolved"
    REPAIR_WITH_CANDIDATE = "repair_with_candidate"
    ASK_USER_TO_SELECT = "ask_user_to_select"
    ASK_USER_FOR_INPUT = "ask_user_for_input"
    RETURN_NO_ACTION = "return_no_action"
    FAIL_NON_RETRYABLE = "fail_non_retryable"


class TargetReasonCode(StrEnum):
    """供分支、审计和日志使用的稳定原因码，不能用自然语言替代。"""

    TARGET_FIELD_MISMATCH = "target_field_mismatch"
    ACTION_CONFLICT = "action_conflict"
    INTERACTION_NOT_PENDING = "interaction_not_pending"
    INTERACTION_ALREADY_RESOLVED = "interaction_already_resolved"
    NO_EXISTING_RUN = "no_existing_run"
    MULTIPLE_MATCHING_RUNS = "multiple_matching_runs"
    MISSING_SUBJECT = "missing_subject"
    RUN_ALREADY_TERMINAL = "run_already_terminal"
    ACTION_NOT_ALLOWED_IN_STATE = "action_not_allowed_in_state"
    OWNER_SCOPE_MISMATCH = "owner_scope_mismatch"
    STALE_TARGET_STATE = "stale_target_state"
    TARGET_REPAIR_STALLED = "target_repair_stalled"
    TARGET_NOT_FOUND = "target_not_found"
    TARGET_AMBIGUOUS = "target_ambiguous"
    UNIQUE_ACTIVE_RUN = "unique_active_run"
    NEW_INVOCATION_REQUIRED = "new_invocation_required"
    CURRENT_STATE_ALREADY_SATISFIES = "current_state_already_satisfies"
    USER_SELECTION_REQUIRED = "user_selection_required"
    USER_INPUT_REQUIRED = "user_input_required"
    CAPABILITY_SUBJECT_INVOCATION_MISMATCH = "capability_subject_invocation_mismatch"


class ServiceCapabilityTarget(BaseModel):
    """经过 ``TargetPolicy`` 批准、可以进入执行屏障的实例与 Run 目标。

    该对象只负责定位，不能携带或改写 Capability 的业务参数。若把 arguments 也放到这里，
    TargetPolicy 就会成为第二条隐蔽的业务输入修改通道，前面的强类型校验也失去意义。
    """

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
    )

    # ``subject_id`` 是 TargetPolicy 对最终执行目标的受控主体结论，不是模型可填写的第二
    # 份客户 ID。start 一类 Action 通常从已校验 ``capability_input`` 解析；respond/status
    # 等后续 Action 则从真实 ``ServiceInvocation`` / Run 取得。公共 Runtime 只核对 ID
    # 非空和跨层一致，不要求它必须对应某种领域文档；档案或订单是否存在由领域策略检查。
    subject_id: str | None = Field(default=None, min_length=1)
    invocation_id: str | None = None
    run_id: str | None = None
    start_new_invocation: bool = False

    @model_validator(mode="after")
    def validate_target(self) -> Self:
        if self.start_new_invocation and (
            self.invocation_id is not None or self.run_id is not None
        ):
            raise ValueError(
                "new service invocation cannot reuse invocation_id or run_id"
            )
        if self.run_id is not None and self.invocation_id is None:
            raise ValueError("run_id requires invocation_id")
        return self


class ServiceCapabilityTargetCandidate(BaseModel):
    """可以安全交给 ServiceAgent 或用户选择的最小目标摘要。

    候选只包含受 owner/scope/service 过滤后的定位信息，不包含客户档案、健康资料、完整
    Workflow 输出或用户原话。这样既能让模型停止猜 ID，也不会把大块敏感数据写进修正消息。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    invocation_id: str = Field(min_length=1)
    # Handler Capability 的服务实例可能尚未创建任何 Run，例如刚生成客户档案草稿、正在等
    # Confirmation 的实例。此时仍必须允许用户在多个同主体实例之间选择，所以 ``run_id``
    # 不能被误当成所有候选的必填身份；候选的稳定主键始终是 ``invocation_id``。
    run_id: str | None = Field(default=None, min_length=1)
    workflow_task_id: str | None = None
    subject_id: str | None = None
    run_status: str | None = None
    pending_interaction_ids: tuple[str, ...] = Field(default=(), max_length=100)

    def model_payload(self) -> dict[str, Any]:
        """生成供模型修正使用的稳定 JSON；不暴露领域大对象。"""

        return self.model_dump(mode="json")


class TargetInputFallback(BaseModel):
    """目标修正预算耗尽后，确定性地转成一次服务级 Input。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["input"] = "input"
    prompt: str = Field(min_length=1, max_length=20_000)
    required_fields: tuple[str, ...] = Field(min_length=1, max_length=100)
    invocation_id: str | None = None


class TargetRejectedFallback(BaseModel):
    """目标修正预算耗尽后，确定性地结束为不可重试错误。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["rejected"] = "rejected"
    public_message: str = Field(min_length=1, max_length=20_000)
    operator_summary: str = Field(min_length=1, max_length=2_000)
    allowed_next_actions: tuple[str, ...] = Field(default=(), max_length=100)


TargetRepairFallback: TypeAlias = Annotated[
    TargetInputFallback | TargetRejectedFallback,
    Field(discriminator="kind"),
]


class TargetRepairContract(BaseModel):
    """告诉 ServiceAgent 本次目标错误如何修，以及修不成时如何确定性结束。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    allowed_actions: tuple[str, ...] = Field(default=(), max_length=100)
    forbidden_actions: tuple[str, ...] = Field(default=(), max_length=100)
    required_interaction_ids: tuple[str, ...] = Field(default=(), max_length=100)
    candidates: tuple[ServiceCapabilityTargetCandidate, ...] = Field(
        min_length=1,
        max_length=100,
    )
    instruction: str = Field(min_length=1, max_length=20_000)
    fallback: TargetRepairFallback

    @model_validator(mode="after")
    def validate_contract(self) -> Self:
        overlap = set(self.allowed_actions).intersection(self.forbidden_actions)
        if overlap:
            raise ValueError(
                "target repair action cannot be both allowed and forbidden: "
                + ", ".join(sorted(overlap))
            )
        candidate_keys = [(item.invocation_id, item.run_id) for item in self.candidates]
        if len(candidate_keys) != len(set(candidate_keys)):
            raise ValueError("target repair candidates must be unique")
        return self


class ResolvedTargetDecision(BaseModel):
    """目标唯一且状态核对通过，可以进入租约和 Handler 执行阶段。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[TargetDecisionKind.RESOLVED] = TargetDecisionKind.RESOLVED
    target: ServiceCapabilityTarget
    reason_code: TargetReasonCode
    state_fingerprint: str = Field(min_length=64, max_length=64)
    invocation_revision: int | None = Field(default=None, ge=0)
    run_revision: int | None = Field(default=None, ge=0)
    interaction_revision: int | None = Field(default=None, ge=0)


class RepairTargetDecision(BaseModel):
    """真实候选明确，但模型 Action/目标字段可在执行前安全修正。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[TargetDecisionKind.REPAIR_WITH_CANDIDATE] = (
        TargetDecisionKind.REPAIR_WITH_CANDIDATE
    )
    reason_code: TargetReasonCode
    state_fingerprint: str = Field(min_length=64, max_length=64)
    repair: TargetRepairContract


class TargetSelectionDecision(BaseModel):
    """存在多个真实合法目标，必须让用户选择，不能按更新时间猜测。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[TargetDecisionKind.ASK_USER_TO_SELECT] = (
        TargetDecisionKind.ASK_USER_TO_SELECT
    )
    reason_code: TargetReasonCode
    state_fingerprint: str = Field(min_length=64, max_length=64)
    prompt: str = Field(min_length=1, max_length=20_000)
    candidates: tuple[ServiceCapabilityTargetCandidate, ...] = Field(
        min_length=2,
        max_length=100,
    )

    @model_validator(mode="after")
    def validate_candidates(self) -> Self:
        keys = [(item.invocation_id, item.run_id) for item in self.candidates]
        if len(keys) != len(set(keys)):
            raise ValueError("selection candidates must be unique")
        if len({item.invocation_id for item in self.candidates}) < 2:
            raise ValueError("selection requires at least two different invocations")
        return self


class TargetInputDecision(BaseModel):
    """缺少系统不能推断的事实，Runtime 应立即创建服务级 Input。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[TargetDecisionKind.ASK_USER_FOR_INPUT] = (
        TargetDecisionKind.ASK_USER_FOR_INPUT
    )
    reason_code: TargetReasonCode
    state_fingerprint: str = Field(min_length=64, max_length=64)
    prompt: str = Field(min_length=1, max_length=20_000)
    required_fields: tuple[str, ...] = Field(min_length=1, max_length=100)
    invocation_id: str | None = None


class TargetNoActionDecision(BaseModel):
    """当前状态已满足请求；可以展示状态，但不能声称本轮执行了写操作。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[TargetDecisionKind.RETURN_NO_ACTION] = (
        TargetDecisionKind.RETURN_NO_ACTION
    )
    reason_code: TargetReasonCode
    state_fingerprint: str = Field(min_length=64, max_length=64)
    message: str = Field(min_length=1, max_length=20_000)
    current_invocation_id: str | None = None
    current_run_id: str | None = None
    current_status: str | None = None


class TargetRejectedDecision(BaseModel):
    """不存在安全的自动修正或用户选择路径，必须在执行前拒绝。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[TargetDecisionKind.FAIL_NON_RETRYABLE] = (
        TargetDecisionKind.FAIL_NON_RETRYABLE
    )
    reason_code: TargetReasonCode
    state_fingerprint: str = Field(min_length=64, max_length=64)
    public_message: str = Field(min_length=1, max_length=20_000)
    operator_summary: str = Field(min_length=1, max_length=2_000)
    allowed_next_actions: tuple[str, ...] = Field(default=(), max_length=100)


TargetPolicyDecision: TypeAlias = Annotated[
    ResolvedTargetDecision
    | RepairTargetDecision
    | TargetSelectionDecision
    | TargetInputDecision
    | TargetNoActionDecision
    | TargetRejectedDecision,
    Field(discriminator="kind"),
]
TARGET_POLICY_DECISION_ADAPTER = TypeAdapter(TargetPolicyDecision)


class ServiceExecutionPhase(StrEnum):
    """业务 Tool 从外层参数到稳定结果的统一阶段语言。

    错误处理不能只看异常类名。同一个 Pydantic ``ValidationError`` 发生在模型输入阶段时
    可以要求模型修正，发生在 Handler 或提交阶段时却可能意味着副作用已经产生。Receipt、
    Attempt、Error Envelope 和结构化日志共同使用本枚举，避免每一层各自定义一套 phase
    后无法可靠对账。
    """

    TOOL_INPUT = "tool_input"
    CONTINUATION_RESOLUTION = "continuation_resolution"
    REQUEST_CLAIM = "request_claim"
    SERVICE_AGENT_PROTOCOL = "service_agent_protocol"
    INPUT_VALIDATION = "input_validation"
    TARGET_RESOLUTION = "target_resolution"
    AUTHORIZATION = "authorization"
    CONFIRMATION = "confirmation"
    LEASE_ACQUISITION = "lease_acquisition"
    RUN_RESOLUTION = "run_resolution"
    HANDLER_EXECUTION = "handler_execution"
    WORKFLOW_COMMIT = "workflow_commit"
    RESULT_VALIDATION = "result_validation"
    SERVICE_STATE_COMMIT = "service_state_commit"
    ADAPTER_OUTPUT = "adapter_output"
    COMPLETED = "completed"


class ServiceCapabilityAttemptStatus(StrEnum):
    """一次具体 Capability Tool Call 的生命周期，而不是长期业务 Run 的状态。"""

    PREPARING = "preparing"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    DEFERRED = "deferred"
    REJECTED = "rejected"
    FAILED = "failed"
    INDETERMINATE = "indeterminate"

    @property
    def terminal(self) -> bool:
        """当前 Attempt 是否已经不会再继续推进。"""

        # INDETERMINATE 已结束当前用户请求，但仍需只读 Probe 对账；它不能像真正终态一样
        # 被 Repository 永久冻结。对账完成后才会迁移为 SUCCEEDED 或 FAILED。
        return self in {
            type(self).SUCCEEDED,
            type(self).DEFERRED,
            type(self).REJECTED,
            type(self).FAILED,
        }


class ServiceSideEffectState(StrEnum):
    """记录本次 Attempt 实际副作用进度，与静态 ``SideEffectLevel`` 分开。"""

    NOT_STARTED = "not_started"
    STARTED = "started"
    COMMITTED = "committed"
    UNKNOWN = "unknown"


class ServiceRequestReceiptClaimStatus(StrEnum):
    """同一 Lead 轮次请求防重记录自身的 claim 生命周期。"""

    CLAIMED = "claimed"
    FINALIZED = "finalized"


class ServiceResponseKind(StrEnum):
    """垂直服务返回给 Lead Adapter 的五种确定性业务结果。"""

    CAPABILITY_RESULT = "capability_result"
    INTERACTION_REQUIRED = "interaction_required"
    NO_ACTION = "no_action"
    ERROR = "error"
    INCOMPLETE = "incomplete"


class ServiceErrorKind(StrEnum):
    """可持久化、可聚合且不会依赖异常文本解析的错误类别。"""

    LEAD_TOOL_INPUT_VALIDATION = "lead_tool_input_validation"
    CONTINUATION_VALIDATION = "continuation_validation"
    SERVICE_REQUEST_VALIDATION = "service_request_validation"
    SERVICE_AGENT_PROTOCOL = "service_agent_protocol"
    CAPABILITY_INPUT_VALIDATION = "capability_input_validation"
    TARGET_REJECTED = "target_rejected"
    AUTHORIZATION = "authorization"
    CONFIRMATION = "confirmation"
    LEASE_CONFLICT = "lease_conflict"
    HANDLER_EXECUTION = "handler_execution"
    CAPABILITY_RESULT_VALIDATION = "capability_result_validation"
    SERVICE_STATE_COMMIT = "service_state_commit"
    UNCLASSIFIED_INTERNAL_VALIDATION = "unclassified_internal_validation"
    INTERNAL_ERROR = "internal_error"


class ServiceFieldRepairAction(StrEnum):
    """说明 ``ServiceAgent`` 应如何处理一项未通过校验的字段。

    Pydantic 的错误码只说明“哪里不合法”，并不总能直接说明应该删除、补充还是重建。
    如果缺少这层稳定动作，模型很容易把 ``extra_forbidden`` 理解成“缩短字段内容”，
    而不是删除整个字段。该枚举只指导下一轮重建参数，不会自动修改模型原始输入。
    """

    ADD = "add"
    DELETE = "delete"
    REPLACE = "replace"
    REBUILD = "rebuild"


class ServiceCoordinationAction(StrEnum):
    """随时能力完成后对既有 Capability 结果产生的显式影响。"""

    MARK_STALE = "mark_stale"
    CLEAR_STALE = "clear_stale"


class ServiceCoordinationDirective(BaseModel):
    """一条只针对同一 ``ServiceInvocation`` 内真实 Run 的协调指令。

    ``MARK_STALE`` 不删除旧输出，也不让 Workflow 跳回某个 Node；它只说明目标结果的
    事实基础已经变化。目标能力随后应通过正常入口重算，并在重算确实完成后返回
    ``CLEAR_STALE``。这种事件式记录让历史仍可审计，也避免通用服务层猜测领域 DAG 应
    从哪里恢复。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    target_run_id: str = Field(min_length=1)
    action: ServiceCoordinationAction


class ServiceCoordinationPlan(BaseModel):
    """一个 Capability 成功后要求服务层持久化的结构化协调计划。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    directives: tuple[ServiceCoordinationDirective, ...] = Field(
        min_length=1,
        max_length=32,
    )
    reason: str = Field(min_length=1, max_length=2_000)

    @model_validator(mode="after")
    def validate_unique_targets(self) -> Self:
        targets = [item.target_run_id for item in self.directives]
        if len(targets) != len(set(targets)):
            raise ValueError(
                "coordination plan may contain only one directive per target run"
            )
        return self


class ServiceCoordinationRecord(BaseModel):
    """运行时校验目标后写入来源 Run 的不可变协调审计事件。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(default_factory=lambda: str(uuid4()), min_length=1)
    plan: ServiceCoordinationPlan
    created_at: datetime = Field(default_factory=utc_now)


class ServiceAgentDefinition(BaseModel):
    """一类垂直服务内部 ``ServiceAgent`` 的版本化模型配置。

    它与 ``WorkflowAgentDefinition`` 分开：前者选择完整服务能力，后者只为已经由 DAG
    固定的 Node 准备参数。两者即使使用同一个模型供应商，也不能共享 Tool scope，
    否则服务路由模型可能绕过 DAG 直接调用 Node Handler。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    model_name: str | None = None
    system_prompt: str = Field(min_length=1)
    prompt_version: str = Field(min_length=1)
    max_model_rounds: int = Field(default=4, ge=1, le=8)
    max_tool_calls: int = Field(default=6, ge=1, le=16)
    max_protocol_repair_rounds: int = Field(default=2, ge=0, le=8)
    max_input_repair_rounds: int = Field(default=2, ge=0, le=8)
    max_target_repair_rounds: int = Field(default=2, ge=0, le=8)
    max_recent_runs: int = Field(default=12, ge=1, le=50)
    # 这两个上限只控制发给 ServiceAgent 模型的状态投影，不删除 Repository 审计数据。
    # 单项上限避免一份完整档案或长文章在多个历史 Run 中反复出现；总上限则让最近结果
    # 优先进入上下文，较旧结果只保留定位摘要。当前请求和 pending Interaction 属于必需
    # 控制信息，即使它们本身超过总上限也不能被静默截断。
    max_run_context_characters: int = Field(
        default=20_000,
        ge=2_000,
        le=200_000,
    )
    max_model_context_characters: int = Field(
        default=120_000,
        ge=10_000,
        le=1_000_000,
    )
    timeout_seconds: float = Field(default=90.0, gt=0, le=600)
    # 不同 OpenAI 兼容 Provider 对 ``strict`` Tool Schema 的支持并不一致。只有部署方
    # 已经确认当前模型支持时才打开；关闭时仍有完整 Pydantic 校验和有界修正，不能把
    # Provider 严格模式当成服务端校验的替代品。
    strict_tool_schema: bool = False


class ServiceCapabilityDefinition(BaseModel):
    """服务内部一项完整能力的静态声明。

    一项能力可以由普通 Handler 或完整 Workflow 实现。``input_model`` 是唯一可信输入
    Schema；ServiceAgent 只得到它的 JSON Schema 投影，运行时在调用 Python 实现前
    会再次使用原 Model 校验。若只保存一份手写 Tool Schema，自定义 Validator、默认值
    和领域归一化会被绕过。
    """

    model_config = ConfigDict(extra="forbid", frozen=True, arbitrary_types_allowed=True)

    capability_id: str
    version: str = Field(min_length=1)
    description: str = Field(min_length=1)
    input_model: type[BaseModel]
    # Capability 的成功结果会继续被 ServiceAgent、Adapter 和 Lead Agent 消费，不能再用
    # ``None`` 表示“请相信 Handler 返回的任意字典”。即使某项能力没有业务正文，也应
    # 声明一个封闭的空结果 Model，使运行时能够区分真实执行结果与普通推理文本。
    output_model: type[BaseModel]
    executor_kind: CapabilityExecutorKind
    exposure: CapabilityExposure = CapabilityExposure.AGENT_AND_INTERNAL
    side_effect: SideEffectLevel = SideEffectLevel.NONE
    concurrency: CapabilityConcurrencyMode = CapabilityConcurrencyMode.SERIALIZED
    # 这是一次 Capability Handler 调用的总时限，不包含 ServiceAgent 选择能力、
    # TargetPolicy、取得 Invocation 租约以及 Handler 返回后的结果复核。None 表示执行器
    # 不设置这一层的总时限；具体 Capability 仍可显式配置正数或 None 覆盖默认行为。
    execution_timeout_seconds: float | None = Field(default=300.0, gt=0, le=1_800)
    requires_confirmation: bool = False
    is_primary: bool = False
    requires_subject: bool = False
    can_create_invocation: bool = True
    availability_rule: str | None = None
    # ``subject_resolver`` 声明如何从已经通过 ``input_model`` 校验的业务输入中确定显式
    # 主体。Action 联合中的后续操作可以不重复携带主体，此时 resolver 返回 None，再由
    # TargetPolicy 从真实旧实例回传主体。Runtime 会在任何实例/Run 创建和 Handler 之前
    # 要求 ``requires_subject`` 能力得到唯一非空目标；模型既看不到也不能覆盖该结果。
    subject_resolver: str | None = None
    # ``target_policy`` 只声明策略名称，实际 Python 实现由 ``ServiceCapabilityBinding``
    # 在装配期绑定。它用于校验业务 Action 与 ``ServiceInvocation`` / Run 目标是否相容，
    # 例如保险方案的 respond 必须复用已有 Primary Run，绝不能新建实例。若只依靠通用
    # Tool 外壳和 Prompt，两个分别合法但组合后矛盾的字段可能在创建实例后才被发现。
    target_policy: str | None = None
    # ``model_selects_target=false`` 表示模型只能填写公共 Tool 的 ``capability_input`` 和
    # ``selection_reason``，不能
    # 看见或提交 ``invocation_id``、``run_id``、``confirmation_interaction_id`` 与
    # ``start_new_invocation``。这些字段全部由 ``target_policy`` 根据持久化状态决定。
    # 这适合 Workflow Lifecycle 能力：用户回答待答项时，模型应理解回答内容，但不应猜
    # 回答属于哪一个运行实例。若没有这个开关，目标策略虽然能在写入前拒绝错误 ID，模型
    # 仍可能反复猜测并耗尽 ``max_model_rounds``。
    model_selects_target: bool = True
    # 完成策略没有默认值，迫使每个 Capability 在装配期明确说明“一次真实执行后立即返回”
    # 还是“允许继续组合并由 service_finish 结束”。若继续保留布尔默认值，新 Capability
    # 很容易漏配并在写操作后再次进入模型。
    completion_policy: CapabilityCompletionPolicy

    @field_validator("capability_id")
    @classmethod
    def validate_capability_id(cls, value: str) -> str:
        return _normalized_identifier(value, field_name="capability_id")

    @field_validator("version")
    @classmethod
    def normalize_version(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("version must not be empty")
        return normalized

    @field_validator("input_model")
    @classmethod
    def validate_input_model(cls, value: type[BaseModel]) -> type[BaseModel]:
        if not isinstance(value, type) or not issubclass(value, BaseModel):
            raise TypeError("input_model must be a BaseModel subclass")
        schema = value.model_json_schema()
        if schema.get("type") != "object":
            raise ValueError("input_model must define a JSON object")
        return value

    @field_validator("output_model")
    @classmethod
    def validate_output_model(cls, value: type[BaseModel]) -> type[BaseModel]:
        if not isinstance(value, type) or not issubclass(value, BaseModel):
            raise TypeError("output_model must be a BaseModel subclass")
        if value.model_json_schema().get("type") != "object":
            raise ValueError("output_model must define a JSON object")
        return value

    @model_validator(mode="after")
    def validate_executor_concurrency(self) -> Self:
        # 即使一次 Workflow 操作只是查询状态，它仍可能与同一能力的 respond/advance 交错；
        # 统一串行可避免两个服务调用同时推进同一个 TaskInstance。真正的 Node 并行仍由
        # WorkflowEngine 自己管理，不受服务实例租约影响。
        if (
            self.executor_kind is CapabilityExecutorKind.WORKFLOW
            and self.concurrency is not CapabilityConcurrencyMode.SERIALIZED
        ):
            raise ValueError("workflow capability must use serialized concurrency")
        if self.concurrency is CapabilityConcurrencyMode.PARALLEL_READ:
            # PARALLEL_READ 不取得 ServiceInvocation 写租约，因此只能用于不会修改领域
            # 数据、外部系统或实例生命周期的普通读取。若允许 WRITE、Primary 或完整
            # Workflow 使用该模式，两个 worker 可能同时推进同一业务状态，而运行时只能
            # 合并导航字段，无法替领域写入补回原子性。
            if self.side_effect not in {SideEffectLevel.NONE, SideEffectLevel.READ}:
                raise ValueError(
                    "parallel read capability must have NONE or READ side effect"
                )
            if self.is_primary:
                raise ValueError("primary capability must use serialized concurrency")
        if self.requires_confirmation and self.side_effect not in {
            SideEffectLevel.WRITE,
            SideEffectLevel.IRREVERSIBLE,
        }:
            raise ValueError(
                "requires_confirmation is only valid for WRITE or IRREVERSIBLE capability"
            )
        if not self.model_selects_target and self.target_policy is None:
            raise ValueError(
                "capability with model_selects_target=false requires target_policy"
            )
        if (
            self.executor_kind is CapabilityExecutorKind.WORKFLOW
            and self.is_primary
            and self.completion_policy
            is not CapabilityCompletionPolicy.RETURN_IMMEDIATELY
        ):
            raise ValueError(
                "primary workflow capability must return immediately after execution"
            )
        if (
            self.side_effect is SideEffectLevel.IRREVERSIBLE
            and self.completion_policy
            is not CapabilityCompletionPolicy.RETURN_IMMEDIATELY
        ):
            raise ValueError(
                "irreversible capability must return immediately after execution"
            )
        if (
            self.side_effect is SideEffectLevel.WRITE
            and self.completion_policy
            is not CapabilityCompletionPolicy.RETURN_IMMEDIATELY
        ):
            # 当前系统没有定义同一 ServiceAgent 请求连续执行多次写操作时的业务事务和补偿
            # 规则，因此本轮统一禁止。以后若确需开放，必须同时设计幂等、Attempt 顺序和
            # 失败补偿，不能只放宽此校验。
            raise ValueError("write capability must return immediately after execution")
        return self

    @property
    def key(self) -> tuple[str, str]:
        """返回 Catalog 使用的精确能力键。"""

        return self.capability_id, self.version

    @property
    def tool_name(self) -> str:
        """返回 ServiceAgent Tool 使用的稳定名称。

        Tool 名不携带运行实例 ID，因此同一服务存在一百个客户实例时仍只绑定一份
        Schema。点号和连字符转成下划线，以兼容不同模型供应商的 Tool 命名限制。
        """

        return f"service_{self.capability_id.replace('.', '_').replace('-', '_')}"

    def input_json_schema(self) -> dict[str, Any]:
        """生成模型可见 Schema；运行时校验仍使用原 ``input_model``。"""

        return self.input_model.model_json_schema()

    def output_json_schema(self) -> dict[str, Any]:
        """生成成功结果 Schema，供启动期合同审计和诊断使用。

        ``output_model`` 不会被绑定成模型需要填写的 Tool 参数，但其结果会进入
        ``ServiceAgent``、Adapter 和 Lead Agent 的上下文，所以同样属于模型可见合同。
        将输出 Schema 暴露为显式方法，可以让 ``ServiceCatalog`` 在 Handler 真正执行
        前发现任意字典或开放对象，而不是等错误结果已经持久化后才处理。
        """

        return self.output_model.model_json_schema()

    def normalize_input(self, value: dict[str, Any]) -> dict[str, Any]:
        """执行完整 Pydantic 校验并输出稳定 JSON 对象。"""

        return self.input_model.model_validate(value).model_dump(mode="json")


class VerticalServiceDefinition(BaseModel):
    """一个垂直服务的静态能力目录和内部 Agent 配置。

    Definition 不保存当前客户、会话焦点或 Workflow ``task_id``。这些值属于
    ``ServiceInvocation``。因此 Definition 可以被整个进程安全复用，而每次用户进入
    服务都会产生独立运行实例。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    service_id: str
    version: str = Field(min_length=1)
    description: str = Field(min_length=1)
    exposure: ServiceExposure = ServiceExposure.LEAD_AND_INTERNAL
    agent: ServiceAgentDefinition
    capabilities: tuple[ServiceCapabilityDefinition, ...]
    max_invocation_depth: int = Field(default=8, ge=1, le=32)

    @field_validator("service_id")
    @classmethod
    def validate_service_id(cls, value: str) -> str:
        return _normalized_identifier(value, field_name="service_id")

    @field_validator("version")
    @classmethod
    def normalize_version(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("version must not be empty")
        return normalized

    @model_validator(mode="after")
    def validate_capabilities(self) -> Self:
        if not self.capabilities:
            raise ValueError("vertical service must define at least one capability")
        keys = [item.key for item in self.capabilities]
        if len(keys) != len(set(keys)):
            raise ValueError("vertical service contains duplicate capability keys")
        ids = [item.capability_id for item in self.capabilities]
        if len(ids) != len(set(ids)):
            # ServiceAgent Tool 名只按 capability_id 生成。允许同一服务同时注册多个版本
            # 会让模型看见重名 Tool，也让运行实例无法仅凭 capability_id 恢复精确实现。
            raise ValueError(
                "vertical service may register only one version per capability_id"
            )
        if sum(item.is_primary for item in self.capabilities) > 1:
            raise ValueError(
                "vertical service may define at most one primary capability"
            )
        return self

    @property
    def key(self) -> tuple[str, str]:
        """返回 Catalog 使用的服务定义键。"""

        return self.service_id, self.version

    @property
    def primary_capability(self) -> ServiceCapabilityDefinition | None:
        """返回唯一 Primary Capability；纯操作型服务可以没有主能力。"""

        return next((item for item in self.capabilities if item.is_primary), None)


class ServiceInvocation(BaseModel):
    """一次具体且可持久化的垂直服务运行实例。

    同一 owner、thread 和 service 可以同时拥有多个实例。``ServiceFocus`` 只是指向其中
    一个实例的导航信息，不会关闭或覆盖其它实例。服务主动调用另一个服务时，
    ``parent_invocation_id``、``root_invocation_id`` 和 ``return_to_invocation_id`` 记录
    服务级调用关系；这些字段绝不复用 Workflow 的 ``parent_task_id``。
    """

    model_config = ConfigDict(extra="forbid")

    id: str = Field(default_factory=lambda: str(uuid4()), min_length=1)
    service_id: str = Field(min_length=1)
    service_version: str = Field(min_length=1)
    owner_id: str = Field(min_length=1)
    scope_id: str = Field(min_length=1)
    thread_id: str | None = None
    subject_id: str | None = None
    parent_invocation_id: str | None = None
    root_invocation_id: str = Field(min_length=1)
    return_to_invocation_id: str | None = None
    depth: int = Field(default=0, ge=0)
    call_mode: ServiceCallMode = ServiceCallMode.AWAIT_RESULT
    status: ServiceInvocationStatus = ServiceInvocationStatus.READY
    primary_run_id: str | None = None
    last_error: str | None = None
    execution_token: str | None = None
    execution_lease_expires_at: datetime | None = None
    revision: int = Field(default=0, ge=0)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    completed_at: datetime | None = None

    @classmethod
    def create(
        cls,
        *,
        service_id: str,
        service_version: str,
        owner_id: str,
        scope_id: str,
        thread_id: str | None = None,
        subject_id: str | None = None,
        parent_invocation_id: str | None = None,
        root_invocation_id: str | None = None,
        return_to_invocation_id: str | None = None,
        depth: int = 0,
        call_mode: ServiceCallMode = ServiceCallMode.AWAIT_RESULT,
    ) -> ServiceInvocation:
        """创建一份谱系自洽的新实例；根调用的 ``root_invocation_id`` 等于自身 ID。"""

        invocation_id = str(uuid4())
        return cls(
            id=invocation_id,
            service_id=service_id,
            service_version=service_version,
            owner_id=owner_id,
            scope_id=scope_id,
            thread_id=thread_id,
            subject_id=subject_id,
            parent_invocation_id=parent_invocation_id,
            root_invocation_id=root_invocation_id or invocation_id,
            return_to_invocation_id=return_to_invocation_id,
            depth=depth,
            call_mode=call_mode,
        )

    @model_validator(mode="after")
    def validate_runtime_state(self) -> Self:
        if (self.execution_token is None) != (self.execution_lease_expires_at is None):
            raise ValueError("execution token and lease expiry must be set together")
        if self.parent_invocation_id is None:
            if self.depth != 0 or self.root_invocation_id != self.id:
                raise ValueError("root service invocation has invalid lineage")
        elif self.depth < 1:
            raise ValueError("nested service invocation depth must be positive")
        if self.status.terminal and self.completed_at is None:
            raise ValueError("terminal service invocation requires completed_at")
        if not self.status.terminal and self.completed_at is not None:
            raise ValueError("non-terminal service invocation cannot have completed_at")
        return self


class ServiceCapabilityRun(BaseModel):
    """一个 ``ServiceInvocation`` 内一次能力运行的持久化记录。

    Handler 通常在一次调用内结束；Workflow 可能跨多轮处于 ``WAITING``，并通过
    ``workflow_task_id`` 关联真实 ``TaskInstance``。服务层只保存关联和最近一次命令/
    输出，不复制 Workflow 的步骤、交互或完整快照。
    """

    model_config = ConfigDict(extra="forbid")

    id: str = Field(default_factory=lambda: str(uuid4()), min_length=1)
    invocation_id: str = Field(min_length=1)
    service_id: str = Field(min_length=1)
    service_version: str = Field(min_length=1)
    capability_id: str = Field(min_length=1)
    capability_version: str = Field(min_length=1)
    executor_kind: CapabilityExecutorKind
    owner_id: str = Field(min_length=1)
    subject_id: str | None = None
    status: CapabilityRunStatus = CapabilityRunStatus.PENDING
    input_data: dict[str, Any] = Field(default_factory=dict)
    output_data: dict[str, Any] | None = None
    workflow_task_id: str | None = None
    idempotency_key: str = Field(min_length=1)
    error: str | None = None
    usage: ExecutionUsage = Field(default_factory=ExecutionUsage)
    # 协调记录保存在“产生影响的来源 Run”上，而不是回写或清空目标 Run。ServiceAgent
    # 按时间归约 MARK_STALE/CLEAR_STALE，目标 Workflow 仍通过自己的正常入口重算。
    coordination_records: tuple[ServiceCoordinationRecord, ...] = Field(
        default=(),
        max_length=100,
    )
    revision: int = Field(default=0, ge=0)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    completed_at: datetime | None = None

    @model_validator(mode="after")
    def validate_run_state(self) -> Self:
        if (
            self.executor_kind is CapabilityExecutorKind.HANDLER
            and self.workflow_task_id
        ):
            raise ValueError("handler capability run cannot reference a workflow task")
        if self.status.terminal and self.completed_at is None:
            raise ValueError("terminal capability run requires completed_at")
        if not self.status.terminal and self.completed_at is not None:
            raise ValueError("non-terminal capability run cannot have completed_at")
        return self


class ServiceFocus(BaseModel):
    """某个 owner 在一个会话范围内对某项服务的当前导航焦点。

    ``history`` 只保存最近焦点 ID，帮助用户从临时岔开的客户任务返回；它不承担服务
    运行状态，也不会使历史实例自动恢复或暂停。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    owner_id: str = Field(min_length=1)
    scope_id: str = Field(min_length=1)
    service_id: str = Field(min_length=1)
    invocation_id: str = Field(min_length=1)
    history: tuple[str, ...] = ()
    updated_at: datetime = Field(default_factory=utc_now)

    @field_validator("history")
    @classmethod
    def validate_history(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) > 20:
            raise ValueError("service focus history may contain at most 20 entries")
        if len(value) != len(dict.fromkeys(value)):
            raise ValueError("service focus history must not contain duplicates")
        return value


class ServiceInteractionOption(BaseModel):
    """服务级选择交互中一个可以由用户明确指定的候选项。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    value: str = Field(min_length=1)
    label: str = Field(min_length=1)
    description: str = ""


class ServiceInteraction(BaseModel):
    """服务路由因信息不足、目标歧义或高风险操作而保存的等待项。

    Workflow 内部交互仍由 ``WorkflowInteraction`` 管理。本对象只处理服务选择层，例如
    “当前会话有两个保险推荐实例，请选择一个”。二者分表保存，避免服务层伪造某个
    Workflow Node 的 ``interaction_id``。
    """

    model_config = ConfigDict(extra="forbid")

    id: str = Field(default_factory=lambda: str(uuid4()), min_length=1)
    service_id: str = Field(min_length=1)
    service_version: str = Field(min_length=1)
    owner_id: str = Field(min_length=1)
    scope_id: str = Field(min_length=1)
    invocation_id: str | None = None
    kind: ServiceInteractionKind
    status: ServiceInteractionStatus = ServiceInteractionStatus.PENDING
    prompt: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    options: tuple[ServiceInteractionOption, ...] = ()
    context_data: dict[str, Any] = Field(default_factory=dict)
    response_data: dict[str, Any] | None = None
    consumed_by_run_id: str | None = None
    consumed_at: datetime | None = None
    revision: int = Field(default=0, ge=0)
    created_at: datetime = Field(default_factory=utc_now)
    resolved_at: datetime | None = None

    @model_validator(mode="after")
    def validate_interaction(self) -> Self:
        if self.kind is ServiceInteractionKind.SELECTION and len(self.options) < 2:
            raise ValueError("selection interaction requires at least two options")
        if self.kind is not ServiceInteractionKind.SELECTION and self.options:
            raise ValueError("only selection interaction may define options")
        if self.status is ServiceInteractionStatus.PENDING:
            if self.response_data is not None or self.resolved_at is not None:
                raise ValueError(
                    "pending service interaction cannot contain a response"
                )
        elif self.resolved_at is None:
            raise ValueError("resolved or cancelled interaction requires resolved_at")
        if (self.consumed_by_run_id is None) != (self.consumed_at is None):
            raise ValueError(
                "confirmation consumption id and time must be set together"
            )
        if self.consumed_by_run_id is not None:
            if self.kind is not ServiceInteractionKind.CONFIRMATION:
                raise ValueError("only confirmation interaction may be consumed")
            if self.status is not ServiceInteractionStatus.RESOLVED:
                raise ValueError(
                    "only resolved confirmation interaction may be consumed"
                )
            if self.response_data != {"kind": "confirmation", "approved": True}:
                raise ValueError("only an approved confirmation may be consumed")
        return self


class ServiceSelectionInteractionResponse(BaseModel):
    """回答服务级 Selection 时唯一合法的结构。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["selection"]
    selected_option: str = Field(
        min_length=1,
        description="必须来自当前 ServiceInteraction.options 的真实 value。",
    )


class ServiceInputInteractionResponse(BaseModel):
    """回答服务级自由输入时保留用户原话，不让模型发明任意对象结构。

    服务级 Input 用来补充“要办理什么、指的是哪个实例”等路由信息，不是领域文档写入
    接口。下一轮 ``ServiceAgent`` 可以依据 ``input_text`` 和新的用户请求选择强类型
    Capability；如果这里继续使用 ``dict[str, Any]``，模型需要在没有业务 Model 的情况
    下猜测任意键，启动期 Schema 审计也无法说明哪些输入真正有效。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["input"]
    input_text: str = Field(
        min_length=1,
        max_length=20_000,
        description="用户对当前服务级 Input 问题的完整原话，不要预先改写成领域对象。",
    )


class ServiceConfirmationInteractionResponse(BaseModel):
    """回答服务级 Confirmation 时唯一合法的结构。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["confirmation"]
    approved: bool = Field(description="用户是否明确批准当前展示的受控操作。")


ServiceInteractionResponse: TypeAlias = Annotated[
    ServiceSelectionInteractionResponse
    | ServiceInputInteractionResponse
    | ServiceConfirmationInteractionResponse,
    Field(discriminator="kind"),
]


class WorkflowInteractionContinuation(BaseModel):
    """下一轮需要回答 Workflow 内真实 Interaction 的最小可信定位信息。

    本对象不会授予执行权。Adapter 只把它从上一轮受控 ``ToolMessage.artifact`` 带回
    ``ServiceRequest``；TargetPolicy 仍必须读取 Workflow Repository，重新核对 owner、
    task、run、revision 和 ``PENDING``。若没有这个独立对象，错误 Response 或防重重放
    很容易丢掉当前待答 ID，ServiceAgent 只能重新猜目标。
    """

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
    )

    kind: Literal["workflow_interaction"] = "workflow_interaction"
    service_invocation_id: str = Field(min_length=1)
    capability_run_id: str = Field(min_length=1)
    workflow_task_id: str = Field(min_length=1)
    workflow_interaction_ids: tuple[str, ...] = Field(
        min_length=1,
        max_length=100,
    )

    @field_validator("workflow_interaction_ids")
    @classmethod
    def validate_interaction_ids(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not item.strip() for item in value):
            raise ValueError("workflow interaction IDs must not be empty")
        if len(value) != len(set(value)):
            raise ValueError("workflow interaction IDs must be unique")
        return value


class ServiceInteractionContinuation(BaseModel):
    """下一轮需要回答服务路由层 Input、Selection 或 Confirmation 的定位信息。"""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
    )

    kind: Literal["service_interaction"] = "service_interaction"
    service_invocation_id: str | None = None
    service_interaction_id: str = Field(min_length=1)


ServiceContinuation: TypeAlias = Annotated[
    WorkflowInteractionContinuation | ServiceInteractionContinuation,
    Field(discriminator="kind"),
]
SERVICE_CONTINUATION_ADAPTER = TypeAdapter(ServiceContinuation)


class ServiceFieldError(BaseModel):
    """从 Pydantic 原始错误中提炼出的稳定字段级修正说明。

    ``path`` 是以完整 Capability Tool 参数为根的 JSONPath，``json_pointer`` 便于程序
    精确定位，``relative_path`` 则保留业务 ``input_model`` 看到的原始相对位置。
    ``required_action``、``preserve_paths``、``allowed_fields_at_parent`` 和
    ``expected_shape`` 把“怎样改”也变成协议的一部分。若只有 Pydantic 的相对路径，模型
    可能删除外层同名字段，或者只改文字却不删除非法字段。

    它不是完整诊断记录；Capability 输入校验失败时，Runtime 仍会按照当前项目“诊断完整性
    优先”的要求，把原始 Capability Tool Call、Pydantic ``input``/``ctx``、异常正文和
    Schema 写入日志，并在服务内部的 ``REPAIR_REQUIRED`` 中返回完整原始错误。
    """

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
    )

    path: str = Field(min_length=1)
    json_pointer: str
    relative_path: str = Field(min_length=1)
    code: str = Field(min_length=1)
    required_action: ServiceFieldRepairAction
    message: str = Field(min_length=1, max_length=2_000)
    suggestion: str = Field(min_length=1, max_length=2_000)
    preserve_paths: tuple[str, ...] = Field(default=(), max_length=100)
    allowed_fields_at_parent: tuple[str, ...] = Field(default=(), max_length=100)
    expected_shape: dict[str, Any]


class ServiceErrorEnvelope(BaseModel):
    """业务服务各层共享的结构化错误，不允许原始异常直接越过 Tool 边界。

    ``execution_started`` 表示 Handler 是否已经开始；``retryable`` 只表示 ServiceAgent
    能否在当前协议预算内修正，绝不代表可以重新执行已经开始的写操作。完整堆栈只由安全
    日志函数记录，不能进入本对象。
    """

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
    )

    error_id: str = Field(default_factory=lambda: str(uuid4()), min_length=1)
    error_kind: ServiceErrorKind
    phase: ServiceExecutionPhase
    message: str = Field(min_length=1, max_length=2_000)
    field_errors: tuple[ServiceFieldError, ...] = Field(default=(), max_length=100)
    execution_started: bool
    retryable: bool
    attempt_id: str | None = None
    reason_code: str | None = None
    # Workflow Primary 失败时保留最深层真实 Task/Step、稳定领域码和字段级问题。普通
    # Handler、路由或输入协议错误没有 Workflow 根因时保持 None；外层归约码不能覆盖它。
    workflow_failure: WorkflowFailure | None = None

    @model_validator(mode="after")
    def validate_retry_safety(self) -> Self:
        if self.execution_started and self.retryable:
            raise ValueError("an error after execution starts cannot be retryable")
        return self


class ServiceCapabilityAttempt(BaseModel):
    """持久化一次 Capability Tool Call 的阶段、结果和副作用证据。

    ``ServiceCapabilityRun`` 可能跨很多用户轮次长期存在，不能再被拿来表示本次模型参数
    是否正确或本次 Handler 是否正在执行。本对象只记录指纹、稳定错误码和非敏感 ID；若
    没有它，协议错误会继续错误修改长期 Run，执行后异常也无法判断能否安全重试。
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    id: str = Field(default_factory=lambda: str(uuid4()), min_length=1)
    request_id: str = Field(min_length=1)
    owner_id: str = Field(min_length=1)
    scope_id: str = Field(min_length=1)
    service_id: str = Field(min_length=1)
    service_version: str = Field(min_length=1)
    capability_id: str = Field(min_length=1)
    capability_version: str = Field(min_length=1)
    invocation_id: str | None = None
    capability_run_id: str | None = None
    workflow_task_id: str | None = None
    service_interaction_id: str | None = None
    tool_call_id: str = Field(min_length=1)
    source: ServiceRoutingSource
    status: ServiceCapabilityAttemptStatus = ServiceCapabilityAttemptStatus.PREPARING
    phase: ServiceExecutionPhase = ServiceExecutionPhase.INPUT_VALIDATION
    execution_started: bool = False
    side_effect_state: ServiceSideEffectState = ServiceSideEffectState.NOT_STARTED
    retryable: bool = False
    arguments_fingerprint: str | None = None
    error_kind: ServiceErrorKind | None = None
    error_code: str | None = None
    error_summary: str | None = Field(default=None, max_length=2_000)
    field_paths: tuple[str, ...] = Field(default=(), max_length=100)
    run_status_before: str | None = None
    workflow_status_after: str | None = None
    revision: int = Field(default=0, ge=0)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    started_at: datetime | None = None
    completed_at: datetime | None = None

    @model_validator(mode="after")
    def validate_attempt_state(self) -> Self:
        if self.execution_started != (
            self.status
            in {
                ServiceCapabilityAttemptStatus.RUNNING,
                ServiceCapabilityAttemptStatus.SUCCEEDED,
                ServiceCapabilityAttemptStatus.FAILED,
                ServiceCapabilityAttemptStatus.INDETERMINATE,
            }
        ):
            # ``SUCCEEDED`` 也允许 TargetPolicy 返回确定性的 NO_ACTION，此时没有进入
            # Handler。这个唯一例外由 side_effect_state=NOT_STARTED 表达。
            if not (
                self.status is ServiceCapabilityAttemptStatus.SUCCEEDED
                and not self.execution_started
                and self.side_effect_state is ServiceSideEffectState.NOT_STARTED
            ):
                raise ValueError(
                    "attempt execution_started is inconsistent with status"
                )
        if self.status.terminal != (self.completed_at is not None):
            raise ValueError("terminal attempt and completed_at must be set together")
        if self.status is ServiceCapabilityAttemptStatus.DEFERRED:
            if self.service_interaction_id is None:
                raise ValueError("deferred attempt requires service_interaction_id")
            if self.side_effect_state is not ServiceSideEffectState.NOT_STARTED:
                raise ValueError("deferred attempt cannot have side effects")
        if (
            self.status is ServiceCapabilityAttemptStatus.INDETERMINATE
            and self.side_effect_state is not ServiceSideEffectState.UNKNOWN
        ):
            raise ValueError("indeterminate attempt requires UNKNOWN side effect")
        if self.execution_started and self.retryable:
            raise ValueError("attempt cannot be retryable after execution starts")
        return self


class ServiceRequestReceipt(BaseModel):
    """阻止同一 Lead Run 重复进入 ServiceAgent 的持久化请求收据。

    Receipt 的 claim 生命周期与业务 Response 分开。稳定 ERROR/INCOMPLETE 同样是
    ``FINALIZED``；租约过期时必须结合 Attempt 和真实 Task 对账，不能直接重新执行写操作。
    内部服务调用不使用本模型，而使用可信父调用幂等键。
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    id: str = Field(default_factory=lambda: str(uuid4()), min_length=1)
    request_id: str = Field(min_length=1)
    owner_id: str = Field(min_length=1)
    scope_id: str = Field(min_length=1)
    service_id: str = Field(min_length=1)
    lead_turn_key: str = Field(min_length=1)
    request_fingerprint: str = Field(min_length=64, max_length=64)
    claim_status: ServiceRequestReceiptClaimStatus = (
        ServiceRequestReceiptClaimStatus.CLAIMED
    )
    claim_token: str = Field(min_length=1)
    lease_expires_at: datetime
    response_kind: ServiceResponseKind | None = None
    response_fingerprint: str | None = Field(default=None, min_length=64, max_length=64)
    response_data: dict[str, Any] | None = None
    error_summary: str | None = Field(default=None, max_length=2_000)
    revision: int = Field(default=0, ge=0)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    @model_validator(mode="after")
    def validate_receipt_state(self) -> Self:
        finalized = self.claim_status is ServiceRequestReceiptClaimStatus.FINALIZED
        if finalized != (
            self.response_kind is not None
            and self.response_fingerprint is not None
            and self.response_data is not None
        ):
            raise ValueError(
                "finalized receipt requires kind, fingerprint and response data"
            )
        return self


class ServiceRoutingRuleResult(BaseModel):
    """一条确定性路由规则的标准返回值。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    action: ServiceRoutingRuleAction = ServiceRoutingRuleAction.PASS
    capability_id: str | None = None
    invocation_id: str | None = None
    arguments: dict[str, Any] | None = None
    reason: str = ""

    @model_validator(mode="after")
    def validate_action_payload(self) -> Self:
        if self.action is ServiceRoutingRuleAction.SELECT and not self.capability_id:
            raise ValueError("SELECT routing rule requires capability_id")
        if self.action is not ServiceRoutingRuleAction.SELECT and (
            self.capability_id is not None
            or self.invocation_id is not None
            or self.arguments is not None
        ):
            raise ValueError("only SELECT routing rule may provide a target")
        if self.action is ServiceRoutingRuleAction.BLOCK and not self.reason.strip():
            raise ValueError("BLOCK routing rule requires a reason")
        return self


class ServiceRoutingDecision(BaseModel):
    """一次规则、AI 或用户交互产生的不可变路由审计记录。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(default_factory=lambda: str(uuid4()), min_length=1)
    service_id: str = Field(min_length=1)
    service_version: str = Field(min_length=1)
    owner_id: str = Field(min_length=1)
    scope_id: str = Field(min_length=1)
    invocation_id: str | None = None
    source: ServiceRoutingSource
    user_request: str = Field(min_length=1, max_length=20_000)
    selected_capability_id: str | None = None
    selected_run_id: str | None = None
    selected_invocation_id: str | None = None
    arguments: dict[str, Any] | None = None
    reason: str = ""
    model_name: str | None = None
    prompt_version: str | None = None
    tool_call_id: str | None = None
    target_decision_kind: TargetDecisionKind | None = None
    target_reason_code: TargetReasonCode | None = None
    target_state_fingerprint: str | None = None
    target_candidate_ids: tuple[str, ...] = Field(default=(), max_length=100)
    target_repair_round: int = Field(default=0, ge=0)
    usage: ExecutionUsage = Field(default_factory=ExecutionUsage)
    created_at: datetime = Field(default_factory=utc_now)


class ServiceRequest(BaseModel):
    """Lead Gateway 或内部服务交给服务运行时的可信请求。

    Lead Tool 只向模型暴露 ``user_request``；owner、scope 和 thread 必须由宿主 Runtime
    注入。``requested_invocation_id``、父调用关系和 ``call_mode`` 只供可信 Python
    内部入口使用，不能成为 Lead Agent 可伪造的 Tool 参数。
    """

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
    )

    request_id: str = Field(default_factory=lambda: str(uuid4()), min_length=1)
    service_id: str = Field(min_length=1)
    owner_id: str = Field(min_length=1)
    scope_id: str = Field(min_length=1)
    user_request: str = Field(min_length=1, max_length=20_000)
    thread_id: str | None = None
    subject_id: str | None = None
    requested_invocation_id: str | None = None
    parent_invocation_id: str | None = None
    return_to_invocation_id: str | None = None
    call_mode: ServiceCallMode = ServiceCallMode.AWAIT_RESULT
    allow_new_invocation: bool = True
    internal_call: bool = False
    # Lead Adapter 注入的本轮幂等键和上一轮 Continuation 都是受控字段，不对模型开放。
    # Continuation 同时覆盖 Workflow Interaction 和服务级 Input/Selection/Confirmation；若
    # 只传 Workflow ID，TargetPolicy 创建的服务级等待下一轮仍会失去精确目标。
    lead_turn_key: str | None = None
    reply_to_continuation: ServiceContinuation | None = None

    @model_validator(mode="after")
    def validate_request_origin(self) -> Self:
        if self.internal_call and self.lead_turn_key is not None:
            raise ValueError("internal service request cannot use a Lead turn key")
        if not self.internal_call and not self.lead_turn_key:
            raise ValueError("Lead service request requires lead_turn_key")
        return self


class ServiceCapabilityToolCall(BaseModel):
    """公共 Tool 外壳通过校验后交给 Runtime 的内部规范化调用。

    模型可见字段已经是 ``capability_input`` / ``selection_reason``；``ServiceAgent`` 校验后
    才映射到本对象的 ``arguments`` / ``reason``，供现有 Runtime、Attempt 和审计语义使用。
    这不是旧协议兼容入口，模型直接提交旧字段会被拒绝。``arguments`` 还必须由每项
    ``input_model`` 再次校验；目标字段也会由运行时复核 owner、service 和真实状态。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    invocation_id: str | None = None
    run_id: str | None = None
    confirmation_interaction_id: str | None = None
    start_new_invocation: bool = False
    arguments: dict[str, Any] = Field(default_factory=dict)
    reason: str = Field(min_length=1)

    @model_validator(mode="after")
    def validate_target(self) -> Self:
        if self.start_new_invocation and (
            self.invocation_id is not None
            or self.run_id is not None
            or self.confirmation_interaction_id is not None
        ):
            raise ValueError(
                "start_new_invocation cannot reuse invocation, run, or confirmation"
            )
        if self.run_id is not None and self.invocation_id is None:
            raise ValueError("run_id requires invocation_id")
        return self


class ServiceCapabilityFollowUpConfirmation(BaseModel):
    """Capability 成功后由 Runtime 创建的下一步人工确认。

    普通 ``requires_confirmation`` 会在 Handler 之前确认模型提交的参数；主体记忆草稿
    则必须先持久化，才能获得稳定的 ``draft_id + revision``。本模型专门表达后一种情况：
    当前 Capability 已成功完成，Runtime 接着为一个明确的、已注册的后续 Capability
    创建 Confirmation。Handler 不能直接写 ``ServiceInteraction``，也不能把任意状态
    伪装成 WAITING；Runtime 会重新校验后续 Capability、版本、输入 Model、主体和实例。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    deferred_capability_id: str = Field(min_length=1)
    deferred_capability_version: str = Field(min_length=1)
    deferred_capability_input: dict[str, Any]
    prompt: str = Field(min_length=1, max_length=100_000)
    reason: str = Field(min_length=1, max_length=20_000)


class ServiceCapabilityExecutionResult(BaseModel):
    """HandlerExecutor 与 WorkflowExecutor 交给服务编排器的统一结果。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: CapabilityRunStatus
    output_data: dict[str, Any] | None = None
    workflow_task_id: str | None = None
    subject_id: str | None = None
    complete_invocation: bool = False
    coordination_plan: ServiceCoordinationPlan | None = None
    follow_up_confirmation: ServiceCapabilityFollowUpConfirmation | None = None
    user_message: str = ""
    error: str | None = None
    # 只有 Workflow Capability 明确失败时才会携带。Service Runtime 使用它构造
    # ServiceErrorEnvelope，并继续传给 Adapter 和 Lead Agent。
    workflow_failure: WorkflowFailure | None = None

    @model_validator(mode="after")
    def validate_execution_result(self) -> Self:
        if self.status is CapabilityRunStatus.FAILED and not self.error:
            raise ValueError("failed capability result requires error")
        if self.status is not CapabilityRunStatus.FAILED and self.error is not None:
            raise ValueError("only failed capability result may contain error")
        if (
            self.status is not CapabilityRunStatus.FAILED
            and self.workflow_failure is not None
        ):
            raise ValueError("only failed capability result may carry workflow_failure")
        if (
            self.coordination_plan is not None
            and self.status is not CapabilityRunStatus.COMPLETED
        ):
            raise ValueError(
                "coordination plan requires a successfully completed capability"
            )
        if self.follow_up_confirmation is not None:
            if self.status is not CapabilityRunStatus.COMPLETED:
                raise ValueError(
                    "follow-up confirmation requires a successfully completed capability"
                )
            if self.complete_invocation:
                raise ValueError(
                    "follow-up confirmation cannot complete the service invocation"
                )
        return self


class WorkflowCapabilityState(BaseModel):
    """Workflow Primary Capability 的只读权威状态投影。

    ``ServiceCapabilityExecutionResult`` 表示 Handler 自己报告的结果；本模型则必须由
    ``WorkflowCapabilityStateProbe`` 重新读取真实 ``TaskInstance`` 后生成。Runtime 会用
    它核对 Task 是否仍在等待、已经完成或真实失败。没有这份独立投影，Handler 在业务提交
    之后抛出的异常只能被粗暴地归类成失败，长期 ``ServiceCapabilityRun`` 就会被一次临时
    协议错误错误终结。

    Probe 只能读取和规范化状态，不能推进 Task、回答 Interaction 或产生外部操作。
    ``state_fingerprint`` 用来比较 Handler 前后的稳定状态，不保存完整敏感业务输入。
    """

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
    )

    workflow_task_id: str = Field(min_length=1)
    task_status: str = Field(min_length=1)
    capability_run_status: CapabilityRunStatus
    subject_id: str | None = None
    output_data: dict[str, Any] | None = None
    error: str | None = None
    workflow_failure: WorkflowFailure | None = None
    pending_interaction_ids: tuple[str, ...] = Field(default=(), max_length=100)
    user_message: str = Field(default="", max_length=100_000)
    state_fingerprint: str = Field(min_length=64, max_length=64)

    @model_validator(mode="after")
    def validate_workflow_state(self) -> Self:
        if self.capability_run_status is CapabilityRunStatus.FAILED and not self.error:
            raise ValueError("failed workflow capability state requires error")
        if (
            self.capability_run_status is not CapabilityRunStatus.FAILED
            and self.error is not None
        ):
            raise ValueError("only a failed workflow state may carry error")
        if (
            self.capability_run_status is not CapabilityRunStatus.FAILED
            and self.workflow_failure is not None
        ):
            raise ValueError("only a failed workflow state may carry workflow_failure")
        if len(self.pending_interaction_ids) != len(set(self.pending_interaction_ids)):
            raise ValueError("workflow pending interaction IDs must be unique")
        return self


class ServiceExecutionEvidenceSource(StrEnum):
    """一个成功业务结果来自真实 Capability 还是服务级交互消费。"""

    CAPABILITY = "capability"
    SERVICE_INTERACTION = "service_interaction"


class ServiceExecutionEvidence(BaseModel):
    """证明 ServiceAgent 返回不是普通推理文字的最小执行证据。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tool_call_id: str = Field(min_length=1)
    source: ServiceExecutionEvidenceSource
    capability_id: str | None = None
    capability_version: str | None = None
    attempt_id: str | None = None
    invocation_id: str | None = None
    capability_run_id: str | None = None
    workflow_task_id: str | None = None

    @model_validator(mode="after")
    def validate_capability_evidence(self) -> Self:
        if self.source is ServiceExecutionEvidenceSource.CAPABILITY:
            if not self.capability_id or not self.capability_version:
                raise ValueError("capability evidence requires capability identity")
        return self


class _ServiceResponseBase(BaseModel):
    """五种 Response 共用的非敏感定位和展示字段。"""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
    )

    service_id: str = Field(min_length=1)
    invocation_id: str | None = None
    invocation_status: ServiceInvocationStatus | None = None
    capability_run_id: str | None = None
    capability_run_status: CapabilityRunStatus | None = None
    workflow_task_id: str | None = None
    continuation: ServiceContinuation | None = None
    # Lead 入口由持久化 Receipt 保护。同一 Lead 轮次重放时，业务 Response 不变，只把
    # ``replayed`` 设为 True；Adapter 可以据此审计，但不能因此丢掉 Continuation。
    request_receipt_id: str | None = None
    request_fingerprint: str | None = Field(default=None, min_length=64, max_length=64)
    response_fingerprint: str | None = Field(default=None, min_length=64, max_length=64)
    replayed: bool = False
    message: str = Field(default="", max_length=100_000)

    @property
    def awaiting_user(self) -> bool:
        """是否存在下一轮必须回答的受控 Continuation。"""

        return self.continuation is not None


class ServiceCapabilityResultResponse(_ServiceResponseBase):
    """真实 Capability 已经执行并产生了可核对结果。"""

    kind: Literal[ServiceResponseKind.CAPABILITY_RESULT] = (
        ServiceResponseKind.CAPABILITY_RESULT
    )
    invocation_id: str = Field(min_length=1)
    invocation_status: ServiceInvocationStatus
    capability_run_id: str = Field(min_length=1)
    capability_run_status: CapabilityRunStatus
    evidence: ServiceExecutionEvidence
    coordination_record: ServiceCoordinationRecord | None = None
    data: dict[str, Any] | None = None

    @model_validator(mode="after")
    def validate_evidence_links(self) -> Self:
        if self.evidence.invocation_id not in {None, self.invocation_id}:
            raise ValueError("execution evidence invocation does not match response")
        if self.evidence.capability_run_id not in {None, self.capability_run_id}:
            raise ValueError("execution evidence run does not match response")
        if self.evidence.workflow_task_id not in {None, self.workflow_task_id}:
            raise ValueError("execution evidence task does not match response")
        return self


class ServiceInteractionRequiredResponse(_ServiceResponseBase):
    """Capability 执行前已经建立服务级持久化 Interaction。"""

    kind: Literal[ServiceResponseKind.INTERACTION_REQUIRED] = (
        ServiceResponseKind.INTERACTION_REQUIRED
    )
    interaction: ServiceInteraction
    continuation: ServiceInteractionContinuation

    @model_validator(mode="after")
    def validate_interaction_continuation(self) -> Self:
        if self.interaction.id != self.continuation.service_interaction_id:
            raise ValueError("interaction continuation does not match interaction")
        if self.interaction.status is not ServiceInteractionStatus.PENDING:
            raise ValueError(
                "interaction-required response needs a pending interaction"
            )
        return self


class ServiceNoActionResponse(_ServiceResponseBase):
    """本轮确定无需执行业务能力，不允许伪装成成功写入。"""

    kind: Literal[ServiceResponseKind.NO_ACTION] = ServiceResponseKind.NO_ACTION
    execution_performed: Literal[False] = False
    reason_code: str = Field(min_length=1)
    data: dict[str, Any] | None = None


class ServiceErrorResponse(_ServiceResponseBase):
    """真实状态已经可以确定、但没有形成成功业务结果。"""

    kind: Literal[ServiceResponseKind.ERROR] = ServiceResponseKind.ERROR
    error: ServiceErrorEnvelope


class ServiceIncompleteResponse(_ServiceResponseBase):
    """已经存在真实执行或结果未知，当前请求不能安全报告成功或自动重放。"""

    kind: Literal[ServiceResponseKind.INCOMPLETE] = ServiceResponseKind.INCOMPLETE
    error: ServiceErrorEnvelope
    request_has_prior_execution: bool


ServiceResponse: TypeAlias = Annotated[
    ServiceCapabilityResultResponse
    | ServiceInteractionRequiredResponse
    | ServiceNoActionResponse
    | ServiceErrorResponse
    | ServiceIncompleteResponse,
    Field(discriminator="kind"),
]
SERVICE_RESPONSE_ADAPTER = TypeAdapter(ServiceResponse)


class ServiceAgentOutcomeSource(StrEnum):
    """说明确定性出口由哪一层建立，普通 AI 文字永远不在此枚举中。"""

    CAPABILITY = "capability"
    MODEL_CONTROL_TOOL = "model_control_tool"
    TARGET_POLICY = "target_policy"
    CAPABILITY_CONFIRMATION = "capability_confirmation"
    WORKFLOW = "workflow"
    SERVICE_INTERACTION = "service_interaction"
    SYSTEM = "system"


class CapabilityDispatchKind(StrEnum):
    """Runtime 交给 ServiceAgent 的统一 Capability 回调结果。"""

    EXECUTED = "executed"
    REPAIR_REQUIRED = "repair_required"
    INTERACTION_REQUIRED = "interaction_required"
    NO_ACTION = "no_action"
    ERROR = "error"
    INCOMPLETE = "incomplete"


class ServiceRepairKind(StrEnum):
    """一次 ``REPAIR_REQUIRED`` 消耗哪一类独立修正预算。"""

    INPUT = "input"
    TARGET = "target"


class CapabilityExecutedDispatch(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[CapabilityDispatchKind.EXECUTED] = CapabilityDispatchKind.EXECUTED
    response: ServiceCapabilityResultResponse


class CapabilityRepairRequiredDispatch(BaseModel):
    """唯一允许再次进入 ServiceAgent 模型的结构化修正结果。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[CapabilityDispatchKind.REPAIR_REQUIRED] = (
        CapabilityDispatchKind.REPAIR_REQUIRED
    )
    repair_kind: ServiceRepairKind
    payload: dict[str, Any]
    fingerprint: str = Field(min_length=64, max_length=64)


class CapabilityInteractionRequiredDispatch(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[CapabilityDispatchKind.INTERACTION_REQUIRED] = (
        CapabilityDispatchKind.INTERACTION_REQUIRED
    )
    response: ServiceInteractionRequiredResponse
    source: ServiceAgentOutcomeSource


class CapabilityNoActionDispatch(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[CapabilityDispatchKind.NO_ACTION] = CapabilityDispatchKind.NO_ACTION
    response: ServiceNoActionResponse
    source: ServiceAgentOutcomeSource


class CapabilityErrorDispatch(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[CapabilityDispatchKind.ERROR] = CapabilityDispatchKind.ERROR
    response: ServiceErrorResponse


class CapabilityIncompleteDispatch(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[CapabilityDispatchKind.INCOMPLETE] = CapabilityDispatchKind.INCOMPLETE
    response: ServiceIncompleteResponse


CapabilityDispatchResult: TypeAlias = Annotated[
    CapabilityExecutedDispatch
    | CapabilityRepairRequiredDispatch
    | CapabilityInteractionRequiredDispatch
    | CapabilityNoActionDispatch
    | CapabilityErrorDispatch
    | CapabilityIncompleteDispatch,
    Field(discriminator="kind"),
]
CAPABILITY_DISPATCH_ADAPTER = TypeAdapter(CapabilityDispatchResult)


class ServiceAgentOutcomeKind(StrEnum):
    """``ServiceAgent`` 可以交给 Runtime 的五种确定性出口。"""

    EXECUTED = "executed"
    INTERACTION_REQUIRED = "interaction_required"
    NO_ACTION = "no_action"
    ERROR = "error"
    INCOMPLETE = "incomplete"


class ServiceAgentExecutedOutcome(BaseModel):
    """真实 Capability 已执行，并带有可核对的执行证据。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[ServiceAgentOutcomeKind.EXECUTED] = ServiceAgentOutcomeKind.EXECUTED
    response: ServiceCapabilityResultResponse
    usage: ExecutionUsage = Field(default_factory=ExecutionUsage)
    completion_tool_call_id: str | None = None
    completion_reason: str | None = Field(default=None, max_length=2_000)

    @model_validator(mode="after")
    def validate_completion_audit(self) -> Self:
        if (self.completion_tool_call_id is None) != (self.completion_reason is None):
            raise ValueError(
                "explicit finish tool call ID and completion reason must be set together"
            )
        return self


class ServiceAgentInteractionRequiredOutcome(BaseModel):
    """持久化 Interaction 已经建立，可以把 Continuation 交给下一用户轮次。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[ServiceAgentOutcomeKind.INTERACTION_REQUIRED] = (
        ServiceAgentOutcomeKind.INTERACTION_REQUIRED
    )
    response: ServiceInteractionRequiredResponse
    source: ServiceAgentOutcomeSource
    usage: ExecutionUsage = Field(default_factory=ExecutionUsage)


class ServiceAgentNoActionOutcome(BaseModel):
    """确定没有执行业务能力；不能携带虚假的 Run/Task 执行证据。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[ServiceAgentOutcomeKind.NO_ACTION] = ServiceAgentOutcomeKind.NO_ACTION
    response: ServiceNoActionResponse
    source: ServiceAgentOutcomeSource
    usage: ExecutionUsage = Field(default_factory=ExecutionUsage)
    control_tool_call_id: str | None = None
    control_reason: str | None = Field(default=None, max_length=2_000)

    @model_validator(mode="after")
    def validate_control_audit(self) -> Self:
        if (self.control_tool_call_id is None) != (self.control_reason is None):
            raise ValueError(
                "no-action control tool call ID and reason must be set together"
            )
        return self


class ServiceAgentErrorOutcome(BaseModel):
    """没有形成成功业务结果，而且当前真实状态已经可以确定。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[ServiceAgentOutcomeKind.ERROR] = ServiceAgentOutcomeKind.ERROR
    response: ServiceErrorResponse
    usage: ExecutionUsage = Field(default_factory=ExecutionUsage)


class ServiceAgentIncompleteOutcome(BaseModel):
    """本请求已有真实执行或结果未知，不能报告成功也不能自动重放。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[ServiceAgentOutcomeKind.INCOMPLETE] = (
        ServiceAgentOutcomeKind.INCOMPLETE
    )
    response: ServiceIncompleteResponse
    usage: ExecutionUsage = Field(default_factory=ExecutionUsage)


ServiceAgentOutcome: TypeAlias = Annotated[
    ServiceAgentExecutedOutcome
    | ServiceAgentInteractionRequiredOutcome
    | ServiceAgentNoActionOutcome
    | ServiceAgentErrorOutcome
    | ServiceAgentIncompleteOutcome,
    Field(discriminator="kind"),
]
SERVICE_AGENT_OUTCOME_ADAPTER = TypeAdapter(ServiceAgentOutcome)


__all__ = [
    "CAPABILITY_DISPATCH_ADAPTER",
    "SERVICE_CONTINUATION_ADAPTER",
    "SERVICE_AGENT_OUTCOME_ADAPTER",
    "SERVICE_RESPONSE_ADAPTER",
    "TARGET_POLICY_DECISION_ADAPTER",
    "CapabilityCompletionPolicy",
    "CapabilityConcurrencyMode",
    "CapabilityDispatchKind",
    "CapabilityDispatchResult",
    "CapabilityErrorDispatch",
    "CapabilityExecutedDispatch",
    "CapabilityExecutorKind",
    "CapabilityExposure",
    "CapabilityIncompleteDispatch",
    "CapabilityInteractionRequiredDispatch",
    "CapabilityNoActionDispatch",
    "CapabilityRepairRequiredDispatch",
    "CapabilityRunStatus",
    "ServiceAgentErrorOutcome",
    "ServiceAgentDefinition",
    "ServiceAgentExecutedOutcome",
    "ServiceAgentIncompleteOutcome",
    "ServiceAgentInteractionRequiredOutcome",
    "ServiceAgentNoActionOutcome",
    "ServiceAgentOutcome",
    "ServiceAgentOutcomeKind",
    "ServiceAgentOutcomeSource",
    "ServiceCallMode",
    "ServiceCapabilityAttempt",
    "ServiceCapabilityAttemptStatus",
    "ServiceCoordinationAction",
    "ServiceCoordinationDirective",
    "ServiceCoordinationPlan",
    "ServiceCoordinationRecord",
    "ServiceCapabilityDefinition",
    "ServiceCapabilityExecutionResult",
    "ServiceCapabilityFollowUpConfirmation",
    "ServiceCapabilityRun",
    "ServiceCapabilityToolCall",
    "ServiceCapabilityTarget",
    "ServiceCapabilityTargetCandidate",
    "ServiceCapabilityResultResponse",
    "ServiceContinuation",
    "ServiceErrorEnvelope",
    "ServiceErrorKind",
    "ServiceErrorResponse",
    "ServiceExecutionEvidence",
    "ServiceExecutionEvidenceSource",
    "ServiceExecutionPhase",
    "ServiceExposure",
    "ServiceFieldError",
    "ServiceFieldRepairAction",
    "ServiceFocus",
    "ServiceIncompleteResponse",
    "ServiceConfirmationInteractionResponse",
    "ServiceInputInteractionResponse",
    "ServiceInteraction",
    "ServiceInteractionContinuation",
    "ServiceInteractionKind",
    "ServiceInteractionOption",
    "ServiceInteractionRequiredResponse",
    "ServiceInteractionResponse",
    "ServiceSelectionInteractionResponse",
    "ServiceInteractionStatus",
    "ServiceInvocation",
    "ServiceInvocationStatus",
    "ServiceNoActionResponse",
    "ServiceRequest",
    "ServiceRequestReceipt",
    "ServiceRequestReceiptClaimStatus",
    "ServiceResponse",
    "ServiceResponseKind",
    "ServiceRepairKind",
    "ServiceRoutingDecision",
    "ServiceRoutingRuleAction",
    "ServiceRoutingRuleResult",
    "ServiceRoutingSource",
    "ServiceSideEffectState",
    "RepairTargetDecision",
    "ResolvedTargetDecision",
    "TargetDecisionKind",
    "TargetInputDecision",
    "TargetInputFallback",
    "TargetNoActionDecision",
    "TargetPolicyDecision",
    "TargetReasonCode",
    "TargetRejectedDecision",
    "TargetRejectedFallback",
    "TargetRepairContract",
    "TargetRepairFallback",
    "TargetSelectionDecision",
    "VerticalServiceDefinition",
    "WorkflowCapabilityState",
    "WorkflowInteractionContinuation",
]
