"""DeerFlow 中“一个垂直服务一个 Lead Tool”的业务适配器。

本模块属于 ``business_platform``，不是 DeerFlow、LangGraph 或 LangChain 框架代码。它只做
三件事：从宿主 ``Runtime`` 注入可信 owner/thread/Lead Run；从紧邻上一用户轮次的受控
``ToolMessage.artifact`` 恢复 Continuation；把判别式 ``ServiceResponse`` 转成普通 Tool
结果的 ``content + artifact``。Lead Agent 仍按 DeerFlow 原有 ``model → tools → model``
路径运行，不再依赖 ``Command(goto=END)`` 或 Adapter 额外写入 ``AIMessage``。

如果没有严格 Artifact，Lead 整理等待问题后会丢失真实 Interaction 定位；如果跨多个用户
轮次搜索旧 Artifact，一句“接受”又可能误答更早客户的 Review。因此 Continuation 只从上一
个用户轮次窗口读取，服务端仍会重新核对 owner、scope 和 PENDING 状态。
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping
from enum import StrEnum
from typing import Any, Literal
from uuid import uuid4

from deerflow.runtime.user_context import resolve_runtime_user_id
from deerflow.tools.types import Runtime
from langchain_core.messages import HumanMessage, ToolMessage
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from business_platform.integrations.deerflow.runtime import (
    get_vertical_service_runtime,
)
from business_platform.observability.json_logging import exception_diagnostic, json_log
from business_platform.services import (
    ServiceContinuation,
    ServiceErrorEnvelope,
    ServiceErrorKind,
    ServiceErrorResponse,
    ServiceExecutionPhase,
    ServiceIncompleteResponse,
    ServiceInteractionRequiredResponse,
    ServiceRequest,
    ServiceResponse,
)
from business_platform.workflows import WorkflowFailure

logger = logging.getLogger(__name__)

_ARTIFACT_VERSION = "vertical_service_tool.v1"
_ARTIFACT_PRODUCER = "business_platform.vertical_service_adapter"


def _log_boundary_exception(
    *,
    message: str,
    error_id: str,
    service_id: str,
    error: Exception,
    context: Mapping[str, Any] | None = None,
) -> None:
    """按“诊断完整性优先”记录 Adapter 边界异常。

    这一层是 LangChain ToolNode 之前最后一个仍知道业务服务、用户原话和 Runtime 消息的
    位置。若只记录异常类型和行号，Pydantic 的具体字段路径、损坏 Artifact 和原始用户请求
    都会丢失，外层最终只能看到难以定位的“空错误”。因此这里保留完整异常正文和堆栈；
    调用方还应通过 ``context`` 传入当时的业务现场。

    日志可能包含客户业务数据，部署方必须限制读取权限、保存时长和外发范围。API Key、
    Authorization Header 等平台秘密不属于业务上下文，调用方禁止主动传入。
    """

    logger.error(
        json_log(
            "vertical_service_adapter_boundary_exception",
            message=message,
            error_id=error_id,
            service_id=service_id,
            exception=exception_diagnostic(error),
            context=dict(context or {}),
        )
    )


class VerticalServiceErrorArtifact(BaseModel):
    """Artifact 中保存的可信错误身份和可选 Workflow 根因。

    ``workflow_failure`` 只在 Workflow 已明确失败时存在。它不包含完整客户档案、
    Handler 输入或 traceback，但会包含真实 Task/Step、错误字段和允许值，供宿主在模型
    可见 content 被外置或裁剪时仍能关联同一个失败。完整现场继续只写受限诊断日志。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    error_id: str = Field(min_length=1)
    error_kind: str = Field(min_length=1)
    phase: str = Field(min_length=1)
    execution_started: bool
    retryable: bool
    reason_code: str | None = None
    workflow_failure: WorkflowFailure | None = None


class VerticalServiceToolArtifact(BaseModel):
    """业务 Adapter 写入 ``ToolMessage.artifact`` 的严格可信契约。

    Artifact 只保存定位、指纹和错误类别，不复制客户档案、健康信息、用户回答或完整 Task
    快照。它是下一轮目标选择的可信线索，不是执行授权；Runtime/TargetPolicy 必须再次读取
    Repository 核对真实状态。
    """

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
    )

    artifact_version: Literal["vertical_service_tool.v1"] = _ARTIFACT_VERSION
    producer: Literal["business_platform.vertical_service_adapter"] = _ARTIFACT_PRODUCER
    service_id: str = Field(min_length=1)
    receipt_id: str = Field(min_length=1)
    lead_turn_key: str = Field(min_length=1)
    request_fingerprint: str = Field(min_length=64, max_length=64)
    response_fingerprint: str = Field(min_length=64, max_length=64)
    response_kind: Literal[
        "capability_result",
        "interaction_required",
        "no_action",
        "error",
        "incomplete",
    ]
    replayed: bool
    service_invocation_id: str | None = None
    capability_run_id: str | None = None
    workflow_task_id: str | None = None
    continuation: ServiceContinuation | None = None
    error: VerticalServiceErrorArtifact | None = None


class _ContinuationLookupStatus(StrEnum):
    """区分“确实没有上一轮等待”和“发现等待痕迹但不能安全恢复”。"""

    ABSENT = "absent"
    FOUND = "found"
    INVALID_OR_AMBIGUOUS = "invalid_or_ambiguous"


class _ContinuationLookupResult(BaseModel):
    """Adapter 内部的 Continuation 三态结果。

    如果只返回 ``ServiceContinuation | None``，损坏 Artifact、多个不同等待结果和真正没有
    等待都会坍缩为 ``None``。调用方随后可能把用户的“接受”当成新请求并新建 Workflow。
    本 Model 让异常痕迹必须显式失败关闭，同时把完整诊断留给结构化日志。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: _ContinuationLookupStatus
    continuation: ServiceContinuation | None = None
    reason_code: str | None = None
    diagnostics: tuple[dict[str, Any], ...] = ()


def _messages(runtime: Runtime) -> tuple[Any, ...]:
    """兼容 Runtime state 的对象/字典外形，只返回只读消息快照。"""

    state = getattr(runtime, "state", None)
    raw = (
        state.get("messages")
        if isinstance(state, dict)
        else getattr(
            state,
            "messages",
            None,
        )
    )
    return tuple(raw) if isinstance(raw, (list, tuple)) else ()


def _lead_turn_key(runtime: Runtime, *, service_id: str) -> str:
    """生成同一 Lead Run 内稳定、跨不同 Tool Call ID 不变的 Receipt 键。"""

    context = runtime.context if isinstance(runtime.context, dict) else {}
    run_id = context.get("run_id")
    if isinstance(run_id, str) and run_id:
        return f"deerflow-run:{run_id}"

    # 嵌入式调试入口可能没有 run_id。退化时使用当前 HumanMessage 的稳定 ID；若宿主也
    # 没提供消息 ID，再用 thread + 消息位置 + 文本哈希。不能使用 tool_call_id，因为 Lead
    # 在同一轮第二次调用服务时会得到新的 tool_call_id，无法防重。
    messages = _messages(runtime)
    latest_human = next(
        (
            (index, message)
            for index, message in reversed(tuple(enumerate(messages)))
            if isinstance(message, HumanMessage)
        ),
        None,
    )
    if latest_human is not None:
        index, message = latest_human
        message_id = getattr(message, "id", None)
        if isinstance(message_id, str) and message_id:
            return f"deerflow-human:{message_id}"
        content = message.content
        content_text = (
            content
            if isinstance(content, str)
            else json.dumps(
                content,
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            )
        )
        raw = "\0".join(
            (
                str(context.get("thread_id") or "embedded"),
                service_id,
                str(index),
                content_text,
            )
        )
        return (
            "deerflow-human-fallback:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()
        )
    return (
        "deerflow-runtime-fallback:"
        + hashlib.sha256(
            "\0".join(
                (
                    str(context.get("thread_id") or "embedded"),
                    service_id,
                    str(runtime.tool_call_id or "missing"),
                )
            ).encode("utf-8")
        ).hexdigest()
    )


def _claims_vertical_service_artifact(value: Any) -> bool:
    """判断普通 Tool 的 Artifact 是否声称采用垂直服务受控协议。

    不同宿主 Tool 可以拥有自己的任意 Artifact，不能把“存在 artifact”直接等同于业务
    Continuation。只有出现本协议的 ``producer`` 或 ``artifact_version`` 标记时，才要求它
    通过完整 ``VerticalServiceToolArtifact`` 校验。这样 ``read_file`` 等普通 Tool 不会
    干扰业务等待；而伪装成业务结果、结构却已经损坏的消息也不能借“普通 Tool”身份被忽略。
    """

    if isinstance(value, VerticalServiceToolArtifact):
        return True
    if not isinstance(value, Mapping):
        return False
    return (
        value.get("producer") == _ARTIFACT_PRODUCER
        or value.get("artifact_version") == _ARTIFACT_VERSION
    )


def _ordinary_tool_diagnostic(index: int, message: ToolMessage) -> dict[str, Any]:
    """记录普通 Tool 被排除出业务控制判断的原因，不复制可能很长的正文。"""

    return {
        "window_index": index,
        "reason": "non_business_tool_message_ignored",
        "tool_name": message.name,
        "tool_call_id": message.tool_call_id,
        "status": getattr(message, "status", None),
    }


def _reply_to_continuation(
    runtime: Runtime,
    *,
    service_id: str,
    tool_name: str,
) -> _ContinuationLookupResult:
    """只从紧邻上一用户轮次的受控 ToolMessage 恢复 Continuation。

    搜索一旦到达上一条 ``HumanMessage`` 就停止。普通 ``read_file``、文件展示或其它不带
    ``VerticalServiceToolArtifact`` 的 ToolMessage 没有资格改变业务状态，因此只记录为
    ignored diagnostic。当前服务 Tool 或声称采用本业务协议的 Artifact 一旦损坏，则必须
    失败关闭；多个不等价待答身份也必须返回 ``INVALID_OR_AMBIGUOUS``，不能把用户的
    “接受”猜给某一个目标。

    本函数只恢复定位线索，不授予执行权。即使返回 ``FOUND``，服务 Runtime 仍会重新读取
    Repository，核对 owner、scope、Invocation 和 Interaction 的 ``PENDING`` 状态。
    """

    messages = _messages(runtime)
    latest_human_index = next(
        (
            index
            for index in range(len(messages) - 1, -1, -1)
            if isinstance(messages[index], HumanMessage)
        ),
        None,
    )
    if latest_human_index is None:
        return _ContinuationLookupResult(status=_ContinuationLookupStatus.ABSENT)
    previous_human_index = next(
        (
            index
            for index in range(latest_human_index - 1, -1, -1)
            if isinstance(messages[index], HumanMessage)
        ),
        -1,
    )
    window = messages[previous_human_index + 1 : latest_human_index]
    current_service_results: list[tuple[int, VerticalServiceToolArtifact]] = []
    other_service_waits: list[tuple[int, str | None, VerticalServiceToolArtifact]] = []
    other_service_results: list[dict[str, Any]] = []
    ignored_ordinary_tools: list[dict[str, Any]] = []
    invalid_artifacts: list[dict[str, Any]] = []
    for index, message in enumerate(window):
        if not isinstance(message, ToolMessage):
            continue
        is_current_tool = message.name == tool_name
        claims_business_artifact = _claims_vertical_service_artifact(message.artifact)
        if not is_current_tool and not claims_business_artifact:
            ignored_ordinary_tools.append(_ordinary_tool_diagnostic(index, message))
            continue
        try:
            artifact = VerticalServiceToolArtifact.model_validate(message.artifact)
        except ValidationError as exc:
            invalid_artifacts.append(
                {
                    "window_index": index,
                    "reason": "artifact_validation_failed",
                    "tool_message": message.model_dump(mode="python"),
                    "validation_error": exception_diagnostic(exc),
                    "validation_errors": exc.errors(
                        include_input=True,
                        include_url=True,
                    ),
                }
            )
            continue
        # Pydantic 的 Literal 已复核 producer/version。这里继续核对 Tool 名与服务身份：
        # 当前 Tool 名不能携带另一服务的 Artifact；当前服务的 Artifact 也不能借其它 Tool
        # 名进入窗口，否则下一轮无法证明消息到底由哪个注册入口产生。
        if is_current_tool and artifact.service_id != service_id:
            invalid_artifacts.append(
                {
                    "window_index": index,
                    "reason": "current_tool_artifact_service_mismatch",
                    "tool_message": message.model_dump(mode="python"),
                    "artifact": artifact.model_dump(mode="python"),
                }
            )
            continue
        if not is_current_tool and artifact.service_id == service_id:
            invalid_artifacts.append(
                {
                    "window_index": index,
                    "reason": "current_service_artifact_under_unexpected_tool",
                    "tool_message": message.model_dump(mode="python"),
                    "artifact": artifact.model_dump(mode="python"),
                }
            )
            continue
        if is_current_tool:
            current_service_results.append((index, artifact))
            continue
        other_service_results.append(
            {
                "window_index": index,
                "tool_name": message.name,
                "service_id": artifact.service_id,
                "receipt_id": artifact.receipt_id,
                "response_fingerprint": artifact.response_fingerprint,
                "has_continuation": artifact.continuation is not None,
            }
        )
        if artifact.continuation is not None:
            other_service_waits.append((index, message.name, artifact))
    if invalid_artifacts:
        return _ContinuationLookupResult(
            status=_ContinuationLookupStatus.INVALID_OR_AMBIGUOUS,
            reason_code="invalid_controlled_tool_artifact",
            diagnostics=tuple(
                [*invalid_artifacts, *ignored_ordinary_tools, *other_service_results]
            ),
        )
    diagnostics = tuple([*ignored_ordinary_tools, *other_service_results])
    if not current_service_results:
        return _ContinuationLookupResult(
            status=_ContinuationLookupStatus.ABSENT,
            diagnostics=diagnostics,
        )

    # 相同 Receipt 与 response_fingerprint 是同一个稳定结果的等价重放。保留窗口中最后
    # 一条即可；不同身份不能合并，因为它们可能分别绑定不同 Interaction。
    latest_by_identity: dict[
        tuple[str, str], tuple[int, VerticalServiceToolArtifact]
    ] = {}
    for index, artifact in current_service_results:
        latest_by_identity[(artifact.receipt_id, artifact.response_fingerprint)] = (
            index,
            artifact,
        )
    distinct_results = sorted(latest_by_identity.values(), key=lambda item: item[0])
    waiting_results = [
        item for item in distinct_results if item[1].continuation is not None
    ]
    latest_index, latest = distinct_results[-1]

    if latest.continuation is None:
        if waiting_results:
            # 窗口中确实出现过受控等待，但后来同一服务又形成一个没有 Continuation 的
            # 新稳定结果。此时返回 ABSENT 会把“接受”当作全新请求；必须明确失败关闭。
            return _ContinuationLookupResult(
                status=_ContinuationLookupStatus.INVALID_OR_AMBIGUOUS,
                reason_code="continuation_superseded_by_later_service_result",
                diagnostics=tuple(
                    [
                        {
                            "current_service_results": [
                                {
                                    "window_index": index,
                                    "artifact": artifact.model_dump(mode="python"),
                                }
                                for index, artifact in distinct_results
                            ],
                            "superseding_window_index": latest_index,
                        },
                        *ignored_ordinary_tools,
                        *other_service_results,
                    ]
                ),
            )
        return _ContinuationLookupResult(
            status=_ContinuationLookupStatus.ABSENT,
            diagnostics=diagnostics,
        )

    if len(waiting_results) != 1:
        return _ContinuationLookupResult(
            status=_ContinuationLookupStatus.INVALID_OR_AMBIGUOUS,
            reason_code="multiple_continuation_identities",
            diagnostics=tuple(
                [
                    *(
                        {
                            "window_index": index,
                            "artifact": artifact.model_dump(mode="python"),
                        }
                        for index, artifact in waiting_results
                    ),
                    *ignored_ordinary_tools,
                    *other_service_results,
                ]
            ),
        )

    if other_service_waits:
        # 同一用户轮次同时展示了多个服务的受控问题时，一句没有明确目标的“接受”不能由
        # 当前 Adapter 擅自绑定。这里不分析自然语言，交给下一轮明确的服务选择流程。
        return _ContinuationLookupResult(
            status=_ContinuationLookupStatus.INVALID_OR_AMBIGUOUS,
            reason_code="multiple_pending_service_continuations",
            diagnostics=tuple(
                [
                    {
                        "current_service_wait": latest.model_dump(mode="python"),
                        "other_service_waits": [
                            {
                                "window_index": index,
                                "tool_name": other_tool_name,
                                "artifact": artifact.model_dump(mode="python"),
                            }
                            for index, other_tool_name, artifact in other_service_waits
                        ],
                    },
                    *ignored_ordinary_tools,
                    *other_service_results,
                ]
            ),
        )
    return _ContinuationLookupResult(
        status=_ContinuationLookupStatus.FOUND,
        continuation=latest.continuation,
        diagnostics=diagnostics,
    )


def _workflow_waiting_message(item: dict[str, Any]) -> str:
    """确定性渲染一项 Workflow 待答请求，不把内部 ID 暴露成模型参数。"""

    request: dict[str, Any] | None = None
    kind = str(item.get("kind") or "")
    for key in (
        "input_request",
        "confirmation_request",
        "review_request",
        "selection_request",
    ):
        candidate = item.get(key)
        if isinstance(candidate, dict):
            request = candidate
            break
    if request is None:
        return "业务 Workflow 正在等待用户回答，请根据刚才展示的问题继续。"
    prompt = str(request.get("prompt") or "").strip()
    parts = [prompt] if prompt else ["业务 Workflow 正在等待用户回答。"]
    reason = str(request.get("reason") or "").strip()
    risk = str(request.get("risk") or "").strip()
    if reason:
        parts.append(f"\n原因：{reason}")
    if risk:
        parts.append(f"\n影响或风险：{risk}")
    options = request.get("options")
    if not isinstance(options, list):
        options = request.get("candidates")
    if isinstance(options, list) and options:
        lines: list[str] = []
        for index, option in enumerate(options, 1):
            if isinstance(option, dict):
                label = (
                    option.get("label")
                    or option.get("description")
                    or option.get("candidate_id")
                    or option.get("id")
                    or option.get("value")
                    or "候选项"
                )
                description = str(option.get("description") or "").strip()
                line = f"{index}. {label}"
                if description and description != str(label):
                    line += f"：{description}"
                lines.append(line)
            else:
                lines.append(f"{index}. {option}")
        parts.append("\n" + "\n".join(lines))
    elif kind == "review":
        parts.append("\n请明确回复：接受；或者说明需要怎样修改；也可以明确拒绝。")
    elif kind == "confirmation":
        parts.append("\n请明确回复是否确认继续。")
    return "".join(parts)


def _service_waiting_message(response: ServiceInteractionRequiredResponse) -> str:
    """确定性渲染服务路由层 Input、Selection 或 Confirmation。"""

    interaction = response.interaction
    parts = [interaction.prompt]
    if interaction.reason:
        parts.append(f"\n原因：{interaction.reason}")
    if interaction.options:
        parts.append("")
        for index, option in enumerate(interaction.options, 1):
            line = f"{index}. {option.label}"
            if option.description:
                line += f"：{option.description}"
            parts.append(line)
    return "\n".join(parts)


def _service_waiting_summary(response: ServiceInteractionRequiredResponse) -> str:
    """为服务级等待生成不含完整业务正文的模型可见摘要。

    ``response.interaction.prompt`` 可能是一份数千字符的客户档案草稿。完整 Prompt 已由
    ``_service_waiting_message()`` 放入唯一的 ``display.text``；如果这里再把
    ``response.message`` 原样写入 ``message``，同一草稿会在一次 ``ToolMessage`` 中出现
    两遍，不仅浪费 Token，还会无谓触发 DeerFlow 的大结果外置。摘要必须由可信的
    ``ServiceInteraction.kind`` 确定性生成，不能截取长 Prompt 的前几百字符来假装去重。
    """

    return {
        "input": "当前服务正在等待用户补充信息。",
        "selection": "当前服务正在等待用户选择目标。",
        "confirmation": "当前服务操作正在等待用户确认。",
    }[response.interaction.kind.value]


def _workflow_waiting_summary(items: list[dict[str, Any]]) -> str:
    """根据本轮 Workflow 待答类型生成一条短摘要。

    一个 Workflow 可能同时等待多项输入，甚至同时出现不同 Interaction 类型。摘要只负责
    告诉 Lead Agent 当前处于什么状态；所有 Prompt、reason、risk 和选项仍只存在于
    ``display.text``。类型混合或缺失时使用通用摘要，不根据自由文本猜测。
    """

    kinds = {
        str(item.get("kind") or "").strip() for item in items if isinstance(item, dict)
    }
    kinds.discard("")
    if len(kinds) != 1:
        return "业务 Workflow 正在等待用户回答。"
    kind = next(iter(kinds))
    return {
        "input": "业务 Workflow 正在等待用户补充信息。",
        "selection": "业务 Workflow 正在等待用户选择候选项。",
        "confirmation": "业务 Workflow 正在等待用户确认是否继续。",
        "review": "业务 Workflow 正在等待用户审核当前结果。",
    }.get(kind, "业务 Workflow 正在等待用户回答。")


def vertical_service_tool_result(
    response: ServiceResponse,
    *,
    lead_turn_key: str,
    tool_name: str,
    tool_call_id: str | None,
) -> ToolMessage:
    """把 Response 变成一条完整的 LangChain ``ToolMessage``。

    ``content`` 会发送给 Lead Model；``artifact`` 不发送给模型，只供下一用户轮次的业务
    Adapter 读取。业务函数直接使用 LangChain 的公开 ``ToolMessage`` 类型，因此可以在
    不修改 LangChain、LangGraph 或 DeerFlow 的前提下，明确区分 ``success`` 与 ``error``。
    无论等待、完成、错误还是 Receipt 重放，都走同一个普通 ToolMessage 通道，不再额外
    生成 AIMessage，也不尝试改变 DeerFlow 固定图的边。
    """

    if (
        response.request_receipt_id is None
        or response.request_fingerprint is None
        or response.response_fingerprint is None
    ):
        raise ValueError(
            "external service response is missing finalized Receipt metadata"
        )

    display: str | None = None
    waiting_summary: str | None = None
    response_data = getattr(response, "data", None)
    if isinstance(response, ServiceInteractionRequiredResponse):
        display = _service_waiting_message(response)
        waiting_summary = _service_waiting_summary(response)
    elif response.continuation is not None and isinstance(response_data, dict):
        pending = response_data.get("pending_interactions")
        if isinstance(pending, list):
            pending_items = [item for item in pending if isinstance(item, dict)]
            rendered = [_workflow_waiting_message(item) for item in pending_items]
            if rendered:
                display = "\n\n".join(rendered)
                waiting_summary = _workflow_waiting_summary(pending_items)
    if response.continuation is not None and display is None:
        display = response.message or "当前服务正在等待用户回答。"
        waiting_summary = "当前服务正在等待用户回答。"

    is_error_result = isinstance(
        response,
        (ServiceErrorResponse, ServiceIncompleteResponse),
    )
    content_payload: dict[str, Any] = {
        # Tool 函数正常返回，才能同时保留严格 Artifact；这里的 status 是 Lead Model 可读
        # 的业务状态。ERROR 与 INCOMPLETE 都统一为 error，原始判别值另放 result_kind。
        "status": "error" if is_error_result else response.kind.value,
        "result_kind": response.kind.value,
        "awaiting_user": response.continuation is not None,
        "replayed": response.replayed,
        # 等待状态的完整正文只允许进入 ``display.text``。即使 Receipt 正在重放，也不能
        # 为说明“这是重放”而把完整 ``response.message`` 再塞回来；``replayed`` 已经是
        # 独立机器字段。非等待结果没有长展示正文，继续保留领域层的简短结论。
        "message": (
            waiting_summary
            if display is not None
            else (
                "这是同一 Lead 轮次第一次稳定结果的防重重放，本次没有重复执行业务操作。"
                if response.replayed
                else response.message
            )
        ),
    }
    if display is not None:
        content_payload["display"] = {"text": display}
        content_payload["instruction"] = (
            "请完整展示 display.text，然后结束本轮并等待用户回答；"
            "不要把 message 与 display.text 拼接展示，本轮不要再次调用本服务。"
        )
    else:
        if response_data is not None:
            content_payload["result"] = response_data
        if isinstance(response, (ServiceErrorResponse, ServiceIncompleteResponse)):
            content_payload["error"] = {
                "error_id": response.error.error_id,
                "error_kind": response.error.error_kind.value,
                "phase": response.error.phase.value,
                "reason_code": response.error.reason_code,
                "message": response.error.message,
                "execution_started": response.error.execution_started,
                "retryable": response.error.retryable,
                "workflow_failure": (
                    response.error.workflow_failure.model_dump(mode="json")
                    if response.error.workflow_failure is not None
                    else None
                ),
            }
        content_payload["instruction"] = (
            "请根据这份稳定结果向用户说明，本轮不要重复调用本服务。"
        )

    error_artifact = None
    if isinstance(response, (ServiceErrorResponse, ServiceIncompleteResponse)):
        error_artifact = VerticalServiceErrorArtifact(
            error_id=response.error.error_id,
            error_kind=response.error.error_kind.value,
            phase=response.error.phase.value,
            execution_started=response.error.execution_started,
            retryable=response.error.retryable,
            reason_code=response.error.reason_code,
            workflow_failure=response.error.workflow_failure,
        )
    artifact = VerticalServiceToolArtifact(
        service_id=response.service_id,
        receipt_id=response.request_receipt_id,
        lead_turn_key=lead_turn_key,
        request_fingerprint=response.request_fingerprint,
        response_fingerprint=response.response_fingerprint,
        response_kind=response.kind.value,
        replayed=response.replayed,
        service_invocation_id=response.invocation_id,
        capability_run_id=response.capability_run_id,
        workflow_task_id=response.workflow_task_id,
        continuation=response.continuation,
        error=error_artifact,
    )
    # 正常的模型 Tool Call 一定带有 tool_call_id。嵌入式诊断入口若绕过模型直接调用本
    # Tool，Runtime 可能没有该值；此时使用 Receipt 生成仅供该诊断结果关联的稳定 ID，
    # 不能使用随机值，否则同一结果在日志和回调中无法对照。
    resolved_tool_call_id = (
        tool_call_id or f"business-receipt:{response.request_receipt_id}"
    )
    model_visible_content = json.dumps(
        content_payload,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )
    if display is not None:
        # 这里只记录体积，不把正文复制到另一条普通日志。需要排查具体业务内容时，原始
        # ``ServiceResponse``、Receipt 和 ToolMessage 仍保留完整现场。该事件可快速发现
        # Adapter 再次把同一长正文装进多个模型可见字段的回归。
        logger.debug(
            json_log(
                "vertical_service_waiting_content_projected",
                service_id=response.service_id,
                tool_name=tool_name,
                response_kind=response.kind.value,
                message_characters=len(str(content_payload["message"])),
                display_characters=len(display),
                content_characters=len(model_visible_content),
                replayed=response.replayed,
            )
        )
    if is_error_result:
        # ServiceErrorResponse 是正常返回的判别分支，不会触发 Adapter 异常兜底。显式
        # 记录完整 response、模型可见错误和可信 Artifact，才能把 Engine 的 failure_id
        # 与 Lead Agent 实际看到的内容逐层对齐。
        logger.error(
            json_log(
                "vertical_service_error_result_projected",
                service_id=response.service_id,
                tool_name=tool_name,
                tool_call_id=resolved_tool_call_id,
                lead_turn_key=lead_turn_key,
                response=response.model_dump(mode="json"),
                model_visible_content=content_payload,
                artifact=artifact.model_dump(mode="json"),
            )
        )
    return ToolMessage(
        content=model_visible_content,
        artifact=artifact.model_dump(mode="json"),
        tool_call_id=resolved_tool_call_id,
        name=tool_name,
        status="error" if is_error_result else "success",
    )


def vertical_service_tool_validation_error(error: ValidationError) -> str:
    """把 Lead Tool 外层 Pydantic 失败转换成完整、可操作的 JSON。

    Lead Tool 当前只有 ``user_request``，但 Provider 仍可能漏传、传错类型或增加未知外层
    字段。只返回“参数不正确”会让 Lead 无法知道下一轮到底该补什么；这里保留完整原始
    Pydantic 正文、字段路径、错误码和被拒绝输入。该信息只涉及本次 Tool arguments，
    业务内部 Capability 字段仍不会因此暴露给 Lead。
    """

    details = error.errors(
        include_input=True,
        include_context=True,
        include_url=True,
    )
    payload = {
        "status": "lead_tool_input_validation_error",
        "awaiting_user": False,
        "reason_code": "lead_tool_input_validation",
        "validation_error": {
            "type": type(error).__name__,
            "message": str(error),
            "details": details,
        },
        "message": "服务 Tool 的外层参数不完整或类型不正确。",
        "instruction": (
            "逐项按照 validation_error.details 修正；只提交完整 user_request 外层参数，"
            "不要构造服务内部业务字段。"
        ),
        "minimal_example": {"user_request": "完整保留用户本轮原话"},
    }
    logger.warning(
        json_log(
            "vertical_service_lead_tool_input_validation_rejected",
            validation_error={
                "type": type(error).__name__,
                "message": str(error),
                "details": details,
            },
            model_visible_feedback=payload,
        )
    )
    return json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )


async def _execute_vertical_service_request(
    *,
    service_id: str,
    tool_name: str,
    user_request: str,
    runtime: Runtime,
) -> tuple[ServiceResponse, str]:
    """把模型可见服务 Tool 调用转换为可信 ``ServiceRequest``。"""

    owner_id = resolve_runtime_user_id(runtime)
    context = runtime.context if isinstance(runtime.context, dict) else {}
    thread_id = context.get("thread_id")
    lead_turn_key = _lead_turn_key(runtime, service_id=service_id)
    continuation_lookup = _reply_to_continuation(
        runtime,
        service_id=service_id,
        tool_name=tool_name,
    )
    if continuation_lookup.status is _ContinuationLookupStatus.INVALID_OR_AMBIGUOUS:
        # 这里已经看到了本服务上一轮受控 ToolMessage，却无法唯一、完整地恢复等待上下文。
        # 把它降级为“没有 Continuation”会让“接受”“三到十万”等回答被当成全新请求，可能
        # 重复创建任务。按失败关闭原则，在进入 Receipt、ServiceAgent 和业务 Handler 之前
        # 确定性结束，并完整记录上一轮窗口供开发者还原现场。
        error_id = str(uuid4())
        logger.error(
            json_log(
                "vertical_service_continuation_rejected",
                error_id=error_id,
                service_id=service_id,
                tool_name=tool_name,
                owner_id=owner_id,
                thread_id=thread_id,
                lead_turn_key=lead_turn_key,
                user_request=user_request,
                reason_code=continuation_lookup.reason_code,
                diagnostics=continuation_lookup.diagnostics,
                runtime_messages=[
                    message.model_dump(mode="python")
                    if hasattr(message, "model_dump")
                    else message
                    for message in _messages(runtime)
                ],
            )
        )
        request_fingerprint = hashlib.sha256(
            "\0".join((service_id, owner_id, str(thread_id), user_request)).encode(
                "utf-8"
            )
        ).hexdigest()
        envelope = ServiceErrorEnvelope(
            error_id=error_id,
            error_kind=ServiceErrorKind.CONTINUATION_VALIDATION,
            phase=ServiceExecutionPhase.CONTINUATION_RESOLUTION,
            message=(
                "上一轮业务等待上下文已损坏或不唯一。系统已停止本次请求，"
                "不会把当前回答当成新任务执行。"
            ),
            execution_started=False,
            retryable=False,
            reason_code=(
                continuation_lookup.reason_code or "continuation_invalid_or_ambiguous"
            ),
        )
        response = ServiceErrorResponse(
            service_id=service_id,
            request_receipt_id=f"adapter-error:{error_id}",
            request_fingerprint=request_fingerprint,
            message=envelope.message,
            error=envelope,
        )
        response_fingerprint = hashlib.sha256(
            json.dumps(
                response.model_dump(mode="json"),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        return (
            response.model_copy(update={"response_fingerprint": response_fingerprint}),
            lead_turn_key,
        )
    if (
        continuation_lookup.status is _ContinuationLookupStatus.FOUND
        and continuation_lookup.diagnostics
    ):
        # 普通 Tool 位于业务等待结果之后是允许的，但保留一条轻量 DEBUG 记录，便于确认
        # ``read_file`` 等消息确实被当作“无业务控制权”而忽略。这里只记元数据；若随后
        # Repository 复核失败，错误边界仍会记录完整 Runtime 消息和业务状态。
        logger.debug(
            json_log(
                "vertical_service_continuation_restored",
                service_id=service_id,
                tool_name=tool_name,
                owner_id=owner_id,
                thread_id=thread_id,
                lead_turn_key=lead_turn_key,
                continuation=continuation_lookup.continuation.model_dump(mode="python"),
                diagnostics=continuation_lookup.diagnostics,
            )
        )
    continuation = continuation_lookup.continuation
    try:
        request = ServiceRequest(
            service_id=service_id,
            owner_id=owner_id,
            scope_id=str(thread_id or "deerflow-embedded-default"),
            thread_id=str(thread_id) if thread_id is not None else None,
            user_request=user_request,
            lead_turn_key=lead_turn_key,
            reply_to_continuation=continuation,
        )
    except ValidationError as exc:
        # 这是业务 Adapter 自己违反可信装配契约，不是模型业务字段错误。保留完整栈和唯一
        # error_id 供 debug.log 排查，但不让原始 ValidationError 越过 ToolNode 变成空错误。
        error_id = str(uuid4())
        _log_boundary_exception(
            message="Vertical service Adapter created an invalid ServiceRequest",
            error_id=error_id,
            service_id=service_id,
            error=exc,
            context={
                "owner_id": owner_id,
                "thread_id": thread_id,
                "lead_turn_key": lead_turn_key,
                "user_request": user_request,
                "continuation_lookup": continuation_lookup.model_dump(mode="python"),
                "runtime_messages": [
                    message.model_dump(mode="python")
                    if hasattr(message, "model_dump")
                    else message
                    for message in _messages(runtime)
                ],
            },
        )
        envelope = ServiceErrorEnvelope(
            error_id=error_id,
            error_kind=ServiceErrorKind.SERVICE_REQUEST_VALIDATION,
            phase=ServiceExecutionPhase.TOOL_INPUT,
            message="服务请求装配失败，未进入业务执行。",
            execution_started=False,
            retryable=False,
            reason_code="adapter_service_request_validation",
        )
        # 该错误发生在 Receipt 之前，因此使用明确的 adapter-error 定位，而不伪造数据库
        # Receipt。它没有 Continuation，下一轮也不会把它误读成可回答的等待上下文。
        request_fingerprint = hashlib.sha256(
            "\0".join((service_id, owner_id, str(thread_id), user_request)).encode(
                "utf-8"
            )
        ).hexdigest()
        response = ServiceErrorResponse(
            service_id=service_id,
            request_receipt_id=f"adapter-error:{error_id}",
            request_fingerprint=request_fingerprint,
            message=envelope.message,
            error=envelope,
        )
        response_fingerprint = hashlib.sha256(
            json.dumps(
                response.model_dump(mode="json"),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        return (
            response.model_copy(update={"response_fingerprint": response_fingerprint}),
            lead_turn_key,
        )
    response = await get_vertical_service_runtime().handle(request)
    return response, lead_turn_key


async def execute_vertical_service_tool(
    *,
    service_id: str,
    tool_name: str,
    user_request: str,
    runtime: Runtime,
) -> ToolMessage:
    """执行并渲染一个垂直服务 Tool，同时封住业务 Adapter 的最后异常出口。

    ``VerticalServiceRuntime`` 会在仍掌握 phase、Attempt 和 Workflow Task 的位置转换绝大
    多数错误；这里负责最后一道保险。若 Runtime 初始化、Receipt Repository 或 Artifact
    渲染仍意外抛错，本函数会在业务日志中记录完整异常正文、堆栈、用户请求、Runtime
    上下文和消息现场，再向 Lead 返回非空的 ``INCOMPLETE`` Tool 结果。模型可见结果不
    复制内部堆栈，但会携带稳定 ``error_id`` 和 ``reason_code``，可与完整日志精确关联。
    由于 Adapter 已无法可靠判断 Handler 是否开始，兜底结果按“可能已经执行”处理，禁止
    Lead 在同一轮自动重放。

    这段逻辑位于业务包自己的 DeerFlow 适配层，没有修改 LangChain、LangGraph 或
    DeerFlow 的 ToolNode、固定图和 Middleware。
    """

    try:
        response, lead_turn_key = await _execute_vertical_service_request(
            service_id=service_id,
            tool_name=tool_name,
            user_request=user_request,
            runtime=runtime,
        )
        return vertical_service_tool_result(
            response,
            lead_turn_key=lead_turn_key,
            tool_name=tool_name,
            tool_call_id=runtime.tool_call_id,
        )
    except Exception as exc:
        error_id = str(uuid4())
        _log_boundary_exception(
            message="Vertical service Adapter caught an unclassified boundary error",
            error_id=error_id,
            service_id=service_id,
            error=exc,
            context={
                "user_request": user_request,
                "tool_name": tool_name,
                "tool_call_id": runtime.tool_call_id,
                "runtime_context": runtime.context,
                "runtime_messages": [
                    message.model_dump(mode="python")
                    if hasattr(message, "model_dump")
                    else message
                    for message in _messages(runtime)
                ],
            },
        )
        try:
            lead_turn_key = _lead_turn_key(runtime, service_id=service_id)
        except Exception:
            # 连宿主上下文都不可读时，使用不含用户正文的本地错误键。该键只用于当前
            # ToolMessage Artifact 对账，不冒充数据库里已经成功 claim 的 Receipt。
            lead_turn_key = (
                "adapter-error:"
                + hashlib.sha256(
                    "\0".join(
                        (
                            service_id,
                            str(runtime.tool_call_id or "missing"),
                            error_id,
                        )
                    ).encode("utf-8")
                ).hexdigest()
            )
        request_fingerprint = hashlib.sha256(
            "\0".join((service_id, lead_turn_key, user_request)).encode("utf-8")
        ).hexdigest()
        envelope = ServiceErrorEnvelope(
            error_id=error_id,
            error_kind=(
                ServiceErrorKind.UNCLASSIFIED_INTERNAL_VALIDATION
                if isinstance(exc, ValidationError)
                else ServiceErrorKind.INTERNAL_ERROR
            ),
            phase=ServiceExecutionPhase.ADAPTER_OUTPUT,
            message=(
                "业务服务没有形成可安全确认的最终结果；系统不会在本轮自动重复执行。"
            ),
            execution_started=True,
            retryable=False,
            reason_code="vertical_service_adapter_boundary_error",
        )
        fallback = ServiceIncompleteResponse(
            service_id=service_id,
            request_receipt_id=f"adapter-error:{error_id}",
            request_fingerprint=request_fingerprint,
            message=envelope.message,
            error=envelope,
            request_has_prior_execution=True,
        )
        response_fingerprint = hashlib.sha256(
            json.dumps(
                fallback.model_dump(mode="json"),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        fallback = fallback.model_copy(
            update={"response_fingerprint": response_fingerprint}
        )
        return vertical_service_tool_result(
            fallback,
            lead_turn_key=lead_turn_key,
            tool_name=tool_name,
            tool_call_id=runtime.tool_call_id,
        )


__all__ = [
    "VerticalServiceErrorArtifact",
    "VerticalServiceToolArtifact",
    "execute_vertical_service_tool",
    "vertical_service_tool_validation_error",
]
