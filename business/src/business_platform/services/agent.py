"""垂直服务内部的 AI 路由 Agent 与严格受控的 Capability Tool 协议。

Lead Agent 只负责选择垂直服务并转交用户原话；``ServiceAgent`` 只看当前服务局部的完整
Capability，不会看到任意 Workflow Node。模型输出在这里仅有“选择哪个受控 Tool”的权力，
没有直接声明业务成功、修改运行状态或编造 Interaction ID 的权力。

本模块刻意关闭普通文本出口。一次模型响应必须包含且只能包含一个合法 Tool Call；真实业务
结果来自 Runtime 返回的 ``CapabilityDispatchResult``。只有 ``REPAIR_REQUIRED`` 能继续下一
模型轮，其它 Dispatch 都会确定性地结束当前分支。若缺少这层限制，模型一句“已经完成”就
可能覆盖 Handler 的真实等待状态，随后 Lead Agent 会基于不存在的成功继续操作。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from copy import deepcopy
from enum import StrEnum
from typing import Any, Literal

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from business_platform.observability.json_logging import (
    exception_diagnostic,
    json_log,
    model_response_diagnostic,
)
from business_platform.services.catalog import (
    ServiceCapabilityBinding,
    ServiceCapabilityModelInputContext,
    ServiceCapabilityModelInputConversion,
    ServiceCapabilityModelSchemaContext,
    audit_model_visible_schema,
    audit_model_schema_projection,
)
from business_platform.services.models import (
    CapabilityCompletionPolicy,
    CapabilityDispatchResult,
    CapabilityErrorDispatch,
    CapabilityExecutedDispatch,
    CapabilityIncompleteDispatch,
    CapabilityInteractionRequiredDispatch,
    CapabilityNoActionDispatch,
    CapabilityRepairRequiredDispatch,
    ServiceAgentDefinition,
    ServiceAgentErrorOutcome,
    ServiceAgentExecutedOutcome,
    ServiceAgentIncompleteOutcome,
    ServiceAgentInteractionRequiredOutcome,
    ServiceAgentNoActionOutcome,
    ServiceAgentOutcome,
    ServiceAgentOutcomeSource,
    ServiceCapabilityResultResponse,
    ServiceCapabilityRun,
    ServiceCapabilityToolCall,
    ServiceCoordinationAction,
    ServiceErrorEnvelope,
    ServiceErrorKind,
    ServiceErrorResponse,
    ServiceExecutionPhase,
    ServiceFocus,
    ServiceIncompleteResponse,
    ServiceInteraction,
    ServiceInteractionContinuation,
    ServiceInteractionKind,
    ServiceInteractionRequiredResponse,
    ServiceInteractionResponse,
    ServiceInvocation,
    ServiceNoActionResponse,
    ServiceRepairKind,
    ServiceRequest,
    VerticalServiceDefinition,
)
from business_platform.workflows.evaluation import (
    execution_usage_from_ai_message,
    sum_execution_usages,
)
from business_platform.workflows.models import ExecutionUsage
from business_platform.services.tool_protocol import (
    CAPABILITY_INPUT_FIELD,
    SELECTION_REASON_FIELD,
    allowed_fields_at_parent,
    json_path,
    json_pointer,
    relative_path,
    schema_expected_shape,
)

logger = logging.getLogger(__name__)

ServiceModelFactory = Callable[[ServiceAgentDefinition], BaseChatModel]
CapabilityInvoker = Callable[
    [ServiceCapabilityBinding, ServiceCapabilityToolCall, str, ExecutionUsage, int],
    Awaitable[CapabilityDispatchResult],
]
InteractionResolver = Callable[
    [str, ServiceInteractionResponse, str, str, ExecutionUsage],
    Awaitable[CapabilityDispatchResult],
]
InputRequester = Callable[
    [
        "ServiceAgentInputRequest",
        ServiceCapabilityResultResponse | None,
        str,
        ExecutionUsage,
    ],
    Awaitable[ServiceInteractionRequiredResponse],
]

_REQUEST_INPUT_TOOL_NAME = "service_request_user_input"
_RESOLVE_INTERACTION_TOOL_NAME = "service_resolve_interaction"
_FINISH_TOOL_NAME = "service_finish"
_NO_ACTION_TOOL_NAME = "service_no_action"
# 未知 Tool 名属于模型自由输出，可能每轮变化，也可能异常冗长。停滞签名和没有可信 ID 的
# 修正消息只使用这个固定标记；完整原名仍在 ``AIMessage`` 和拒绝日志中供人工排查。
_UNKNOWN_TOOL_NAME_MARKER = "<unknown_tool>"


class ServiceAgentProtocolError(RuntimeError):
    """单轮模型输出无法按受控 Tool 协议解释。

    该异常只在本模块内部表示一次可修正的协议问题；``run()`` 不会把它原样抛给 LangGraph，
    而会在预算内修正或转换成结构化 ``ServiceAgentErrorOutcome``。
    """


class _InvalidToolJsonFeedbackItem(BaseModel):
    """一个损坏 Tool Call 中允许告诉模型的最小结构信息。

    ``_invalid_tool_call_diagnostic()`` 为人工排障保留原始 arguments、随机 Tool Call ID、
    adapter error 和完整 JSON 文档；这些信息很重要，但不能再次塞进修正 Prompt。这个类
    刻意只开放 Tool 名、稳定语法类别、错误位置和根必填字段。它与完整诊断对象配合使用：
    前者只进入模型消息，后者只进入日志。如果没有这层封闭结构，后来给诊断日志增加的任何
    字段都可能再次污染模型上下文。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    tool_name: str | None = None
    syntax_code: str = Field(min_length=1)
    line: int | None = Field(default=None, ge=1)
    column: int | None = Field(default=None, ge=1)
    position: int | None = Field(default=None, ge=0)
    at_end: bool | None = None
    required_root_fields: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_required_root_fields(self) -> _InvalidToolJsonFeedbackItem:
        """根必填字段必须稳定排序，避免 Schema 字段顺序改变模型反馈。"""

        if self.required_root_fields != tuple(sorted(self.required_root_fields)):
            raise ValueError("required_root_fields must use canonical sorted order")
        return self


class _RepeatedProtocolRepairFeedback(BaseModel):
    """同一协议错误第二次出现时允许附加给模型的升级说明。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    consecutive_count: int = Field(ge=2)
    instruction: str = Field(min_length=1)


class _ProtocolRepairFeedback(BaseModel):
    """没有可信 Tool Call ID 时唯一允许进入 ``SystemMessage`` 的修正协议。

    ``ServiceAgent`` 会把这个对象交给 ``_protocol_repair_message()``，模型继续从当前
    ``bind_tools()`` 取得完整 Tool Schema。这个类同时覆盖损坏 JSON、零/多 Tool Call 和
    缺失 Tool Call ID；这些分支都不能安全回放原始 ``AIMessage``，也不能伪造配对用的
    ``ToolMessage``。这里不重复 Schema，不保留原始响应，只给出稳定摘要和修正动作。

    若没有这个封闭 Model，任意 ``dict`` 都能进入 ``_protocol_repair_message()``，完整
    diagnostics、用户业务值或随机 ID 以后仍可能重新污染 Prompt。``extra="forbid"`` 把
    允许字段固定下来，使日志数据和模型数据的隔离不再依赖调用方自觉。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str = Field(min_length=1)
    tool_names: tuple[str, ...] = ()
    json_errors: tuple[_InvalidToolJsonFeedbackItem, ...] = ()
    required_action: str = Field(min_length=1)
    instruction: str = Field(min_length=1)
    repeated_error: _RepeatedProtocolRepairFeedback | None = None

    @model_validator(mode="after")
    def validate_feedback_shape(self) -> _ProtocolRepairFeedback:
        """保证集合顺序稳定，并要求损坏 JSON 反馈一定带结构化错误摘要。"""

        if self.tool_names != tuple(sorted(self.tool_names)):
            raise ValueError("tool_names must use canonical sorted order")
        if self.code == "invalid_tool_calls" and not self.json_errors:
            raise ValueError("invalid_tool_calls feedback requires json_errors")
        json_error_keys = tuple(
            (
                item.tool_name or "",
                item.syntax_code,
                item.line if item.line is not None else -1,
                item.column if item.column is not None else -1,
                item.position if item.position is not None else -1,
            )
            for item in self.json_errors
        )
        if json_error_keys != tuple(sorted(json_error_keys)):
            raise ValueError("json_errors must use canonical sorted order")
        return self


class _RepairErrorIdentity(BaseModel):
    """停滞判断中一项错误允许保留的稳定身份。

    ``tool_name`` 区分不同 Tool，``path`` 区分不同字段，``code`` 和
    ``required_action`` 区分错误性质与修正方向。这个类故意没有原始值、异常正文、位置、
    Tool Call ID 或 Attempt ID。若这些易变字段进入停滞身份，模型每次生成新的随机 ID
    就会被误判为一种新错误，连续同错升级永远无法触发。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    tool_name: str | None = None
    path: str | None = None
    code: str = Field(min_length=1)
    required_action: str | None = Field(default=None, min_length=1)


class _RepairSemanticSignature(BaseModel):
    """一次修正错误用于停滞检测的完整稳定投影。

    ``consume_repair()`` 只接受这个类型，不再接受任意诊断 payload。``tool_names``、
    ``errors`` 和 ``stable_paths`` 必须预先排序，保证同一组错误即使返回顺序改变也会得到
    相同 SHA-256。Runtime 已经生成的稳定 ``runtime_fingerprint`` 可以直接纳入；模型原始
    响应和完整修正消息则只能留在日志或反馈通道。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str = Field(min_length=1)
    tool_names: tuple[str, ...] = ()
    errors: tuple[_RepairErrorIdentity, ...] = ()
    stable_paths: tuple[str, ...] = ()
    required_action: str | None = Field(default=None, min_length=1)
    runtime_fingerprint: str | None = Field(default=None, min_length=64, max_length=64)

    @model_validator(mode="after")
    def validate_canonical_order(self) -> _RepairSemanticSignature:
        """拒绝未规范排序的集合，防止调用方不小心恢复顺序敏感的指纹。"""

        if self.tool_names != tuple(sorted(self.tool_names)):
            raise ValueError("tool_names must use canonical sorted order")
        if self.stable_paths != tuple(sorted(self.stable_paths)):
            raise ValueError("stable_paths must use canonical sorted order")
        error_keys = tuple(
            (
                item.tool_name or "",
                item.path or "",
                item.code,
                item.required_action or "",
            )
            for item in self.errors
        )
        if error_keys != tuple(sorted(error_keys)):
            raise ValueError("errors must use canonical sorted order")
        return self


class ServiceNoActionReason(StrEnum):
    """模型可以选择“本轮不执行”的四种稳定原因。"""

    ALREADY_SATISFIED = "already_satisfied"
    INFORMATIONAL_ONLY = "informational_only"
    UNSUPPORTED_BY_SERVICE = "unsupported_by_service"
    NO_APPLICABLE_CAPABILITY = "no_applicable_capability"


class ServiceAgentInputRequest(BaseModel):
    """ServiceAgent 尚未选定 Capability 时请求持久化服务级 Input。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    prompt: str = Field(min_length=1, max_length=20_000)
    request_reason: str = Field(
        min_length=1,
        max_length=2_000,
        description="说明为什么当前服务信息不足，不能安全选择 Capability。",
    )


class ServiceAgentInteractionResolution(BaseModel):
    """模型对一个真实 pending 服务级 Interaction 给出的结构化回答。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    interaction_id: str = Field(min_length=1)
    response: ServiceInteractionResponse
    resolution_reason: str = Field(
        min_length=1,
        max_length=2_000,
        description="说明用户原话如何回答了这个真实 ServiceInteraction。",
    )


class ServiceAgentFinishRequest(BaseModel):
    """显式结束允许组合的多 Tool 请求，但不能覆盖最后一个真实结果。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_tool_call_id: str = Field(min_length=1)
    completion_reason: str = Field(
        min_length=1,
        max_length=2_000,
        description="说明为什么最后一个真实 Capability 结果已经满足本轮请求。",
    )


class ServiceAgentNoActionRequest(BaseModel):
    """明确说明本轮没有执行业务能力，不允许隐式冒充成功写入。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    reason_code: ServiceNoActionReason
    no_action_reason: str = Field(
        min_length=1,
        max_length=2_000,
        description="说明本轮为什么不应执行任何业务能力。",
    )


class _CapabilityToolEnvelope(BaseModel):
    """模型 Tool Call 公共外壳的第一道校验。

    ``capability_input`` 与 ``selection_reason`` 刻意使用不重名的字段。旧外壳同时存在
    Provider 的 ``function.arguments``、公共 ``arguments`` 和业务对象自己的 ``reason``，
    模型很容易把外层选择理由再写进业务对象。这里按断代方案只接受新字段，不解析旧名。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    invocation_id: str | None = None
    run_id: str | None = None
    confirmation_interaction_id: str | None = None
    start_new_invocation: bool = False
    capability_input: dict[str, Any]
    selection_reason: str = Field(min_length=1)

    @model_validator(mode="after")
    def validate_target(self) -> _CapabilityToolEnvelope:
        if self.start_new_invocation and (
            self.invocation_id or self.run_id or self.confirmation_interaction_id
        ):
            raise ValueError(
                "start_new_invocation cannot be combined with invocation, run, or confirmation"
            )
        if self.run_id is not None and self.invocation_id is None:
            raise ValueError("run_id requires invocation_id")
        return self


def _tool_schema(
    binding: ServiceCapabilityBinding,
    *,
    business_schema: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """从本 Capability 的模型输入合同生成 Tool Schema。

    嵌套 Model 的 ``$defs`` 必须提升到 Tool 参数根，否则 ``capability_input`` 内部的引用会找不到
    定义。没有转换器时，该合同就是权威 ``input_model``；配置转换器后则是专门的浅层
    ``model_input_model``。无论哪种情况，Runtime 最后都会用权威 Pydantic Model 再校验。
    """

    definition = binding.definition
    # ``pop("$defs")`` 会修改对象，所以无论 Schema 来自完整 ``input_model`` 还是动态投影，
    # 都先复制。这样投影器和后续日志看到的仍是原始完整结构。
    business_schema = deepcopy(
        business_schema
        if business_schema is not None
        else binding.model_input_json_schema()
    )
    business_definitions = business_schema.pop("$defs", None)
    business_description = str(business_schema.get("description") or "").strip()
    business_schema["description"] = (
        business_description + " "
    ) + "这里只填写业务输入；不要放 selection_reason，也不要放任何公共目标字段。"
    properties: dict[str, Any] = {
        CAPABILITY_INPUT_FIELD: business_schema,
        SELECTION_REASON_FIELD: {
            "type": "string",
            "minLength": 1,
            "description": (
                "选择该能力和业务 Action 的简短理由；该字段只允许出现在 Tool 参数根，"
                "不要复制到 capability_input 内部"
            ),
        },
    }
    if definition.model_selects_target:
        properties.update(
            {
                "invocation_id": {
                    "type": ["string", "null"],
                    "description": "只能使用当前上下文列出的真实服务实例 ID",
                },
                "run_id": {
                    "type": ["string", "null"],
                    "description": "要继续的真实能力 Run ID；新运行留空",
                },
                "confirmation_interaction_id": {
                    "type": ["string", "null"],
                    "description": "只可使用已经批准的真实服务级 Confirmation ID",
                },
                "start_new_invocation": {
                    "type": "boolean",
                    "default": False,
                    "description": "仅在用户明确要求新建服务实例时使用",
                },
            }
        )
    parameters: dict[str, Any] = {
        "type": "object",
        "additionalProperties": False,
        "properties": properties,
        "required": [CAPABILITY_INPUT_FIELD, SELECTION_REASON_FIELD],
    }
    if business_definitions is not None:
        parameters["$defs"] = business_definitions
    return {
        "name": definition.tool_name,
        "description": (
            definition.description
            + " Tool 参数根必须且只能包含 capability_input、selection_reason，以及 Schema "
            "明确展示的可选目标字段；selection_reason 不得出现在 capability_input 内。"
        ),
        "parameters": parameters,
    }


def _repair_tool_message(
    payload: Mapping[str, Any],
    *,
    tool_call_id: str,
    name: str,
) -> ToolMessage:
    """构造明确标记为失败的模型修正消息。

    ``ToolMessage`` 默认状态是 ``success``。若参数校验失败仍使用默认值，后续模型可能把
    “收到 Tool 返回”误解为能力已经执行。统一入口确保所有可修正错误都带
    ``status=error``；真正执行成功的 Capability 结果仍由原路径使用成功状态。
    """

    return ToolMessage(
        content=json.dumps(
            dict(payload),
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        tool_call_id=tool_call_id,
        name=name,
        status="error",
    )


def _protocol_repair_message(payload: _ProtocolRepairFeedback) -> SystemMessage:
    """在没有可信 Tool Call ID 时追加一条不破坏消息协议的修正指令。

    只有“一个合法 assistant Tool Call + 每个 Tool Call ID 都有对应 ToolMessage”才能作为
    下一轮模型历史回放。损坏 JSON、多个 Tool Call、零 Tool Call 或缺失 ID 都不满足这个
    条件。如果把被拒绝的 ``AIMessage`` 原样加入历史，Provider 会先因悬空 Tool Call 拒绝
    整段消息，模型根本看不到真正的修正建议。

    因此，这类错误的完整原始响应只留在诊断日志中；模型侧只追加由 Runtime 生成的
    ``SystemMessage``。它不是用户新说的一句话，也不会伪造 Tool Call ID。下一次响应必须
    从当前绑定的 Tool Schema 重新生成一个完整 Tool Call。
    """

    return SystemMessage(
        content=json.dumps(
            {
                "result": "REPAIR_REQUIRED",
                "execution_started": False,
                "retryable": True,
                **payload.model_dump(mode="json", exclude_none=True),
            },
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
    )


def _request_input_tool_schema() -> dict[str, Any]:
    """返回尚未选定 Capability 时唯一合法的补充信息 Tool。"""

    return {
        "name": _REQUEST_INPUT_TOOL_NAME,
        "description": (
            "在尚未安全选定 Capability 和业务实例之前，若用户原话、可信 Continuation 与"
            "服务状态都没有提供某项必填业务事实，就用本 Tool 创建持久化 Input。不要从"
            "旧焦点、历史实例、示例或常识编造 customer_id 等身份字段。prompt 写给用户"
            "一个能直接回答的具体问题，request_reason 说明缺少什么事实以及为什么当前"
            "不能安全执行；不要使用通用 reason。该等待项不自动绑定旧 ServiceInvocation。"
        ),
        "parameters": ServiceAgentInputRequest.model_json_schema(),
    }


def _resolve_interaction_tool_schema(
    interaction: ServiceInteraction | None = None,
) -> dict[str, Any]:
    """返回回答服务级 Interaction 的控制 Tool。

     ``interaction`` 为空时生成完整判别联合，供没有可信 Continuation、但服务状态中确实
     存在待答项的普通路由使用。传入真实 ``ServiceInteraction`` 时，Schema 会固定 ID 和
    回答种类，并把 Selection 候选收窄到 Repository 中的真实 ``options.value``。这份
     投影只减少模型的生成空间；模型返回后仍由
     ``ServiceAgentInteractionResolution`` 和 Runtime 的最新状态完成全部校验。

     如果这里仍把 Interaction ID 和所有回答分支都交给模型，哪怕 Adapter 已经提供唯一
     Continuation，模型也可能跳到另一个待答项或生成错误分支。更严重的是，如果普通
     Capability 与它并列，模型可以完全绕过回答步骤。调用方因此必须把精确 Schema 与
     “入站 Continuation 独占第一轮 Tool”配合使用。
    """

    if interaction is None:
        parameters = ServiceAgentInteractionResolution.model_json_schema()
        description = (
            "用户正在回答 pending_service_interactions 时，使用真实 interaction_id 提交"
            "结构化答案。response.kind 必须与真实 Interaction 一致：selection 只提交"
            " selected_option，input 只提交用户原话 input_text，confirmation 只提交"
            " approved；resolution_reason 只在参数根填写。不得猜测或构造 ID。"
        )
    else:
        if interaction.kind is ServiceInteractionKind.CONFIRMATION:
            response_schema: dict[str, Any] = {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "kind": {
                        "type": "string",
                        "const": "confirmation",
                        "description": "当前待答项是 Confirmation，必须保持该固定值。",
                    },
                    "approved": {
                        "type": "boolean",
                        "description": (
                            "用户明确接受当前展示版本时填 true；用户要求修改字段或放弃"
                            "当前版本时填 false。"
                        ),
                    },
                },
                "required": ["kind", "approved"],
            }
        elif interaction.kind is ServiceInteractionKind.INPUT:
            response_schema = {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "kind": {
                        "type": "string",
                        "const": "input",
                        "description": "当前待答项是 Input，必须保持该固定值。",
                    },
                    "input_text": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 20_000,
                        "description": "完整保留用户对当前问题的原话，不改写成领域对象。",
                    },
                },
                "required": ["kind", "input_text"],
            }
        else:
            option_values = [item.value for item in interaction.options]
            response_schema = {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "kind": {
                        "type": "string",
                        "const": "selection",
                        "description": "当前待答项是 Selection，必须保持该固定值。",
                    },
                    "selected_option": {
                        "type": "string",
                        "enum": option_values,
                        "description": "只能选择当前真实候选中的一个 value。",
                    },
                },
                "required": ["kind", "selected_option"],
            }
        parameters = {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "interaction_id": {
                    "type": "string",
                    "const": interaction.id,
                    "description": "由可信 Continuation 唯一确定，不得修改或猜测。",
                },
                "response": response_schema,
                "resolution_reason": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 2_000,
                    "description": "说明本轮用户原话怎样回答了当前真实待答项。",
                },
            },
            "required": ["interaction_id", "response", "resolution_reason"],
        }
        description = (
            "本轮可信 Continuation 已唯一定位当前服务待答项。必须先使用本 Tool 回答它；"
            "在成功解决前不允许调用任何普通 Capability 或结束 Tool。Interaction ID 和"
            "回答种类已由 Runtime 固定，模型只填写用户实际答案和 resolution_reason。"
        )

    return {
        "name": _RESOLVE_INTERACTION_TOOL_NAME,
        "description": description,
        "parameters": parameters,
    }


def _finish_tool_schema() -> dict[str, Any]:
    """返回多 Tool 组合的显式结束 Tool。"""

    return {
        "name": _FINISH_TOOL_NAME,
        "description": (
            "仅当本次请求已有真实成功结果且无需再调用能力时使用；必须引用最后一个真实"
            " Tool Call ID，并在 completion_reason 说明结束依据，不能改写结果。"
        ),
        "parameters": ServiceAgentFinishRequest.model_json_schema(),
    }


def _no_action_tool_schema() -> dict[str, Any]:
    """返回明确的无操作结束 Tool。"""

    return {
        "name": _NO_ACTION_TOOL_NAME,
        "description": (
            "本轮确实不需要执行任何业务能力时使用；reason_code 给出稳定类别，"
            "no_action_reason 说明本次依据。不能声称已创建、更新或提交。"
        ),
        "parameters": ServiceAgentNoActionRequest.model_json_schema(),
    }


def _message_text_length(message: AIMessage) -> int:
    """计算普通内容长度，作为结构化诊断中一个可检索的补充指标。

    失败事件已另外完整保存 ``model_response``，这个长度不是对正文的
    替代或脱敏；它只便于统计零文本、过长文本等协议现象。
    """

    content = message.content
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        return sum(
            len(item)
            if isinstance(item, str)
            else len(str(item.get("text") or ""))
            if isinstance(item, dict)
            else 0
            for item in content
        )
    return len(str(content))


def _parse_tool_arguments(value: Any) -> dict[str, Any]:
    """接受 dict 或 JSON 对象字符串，并拒绝其它根类型。"""

    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ServiceAgentProtocolError(
                "service tool arguments are not valid JSON"
            ) from exc
        if isinstance(parsed, dict):
            return parsed
    raise ServiceAgentProtocolError("service tool arguments must be a JSON object")


def _invalid_tool_call_diagnostic(tool_call: Any) -> dict[str, Any]:
    """完整记录一个无法解析的原生 Tool Call，并重新定位 JSON 错误位置。

    ``AIMessage.invalid_tool_calls`` 表示 Provider 已经返回了 Tool Call，但 LangChain 没能
    把其中的 ``function.arguments`` 解析成对象。这个阶段比 Pydantic 业务校验更早，既
    不会进入 ``VerticalServiceRuntime``，也不会创建 ``ServiceCapabilityAttempt``。如果
    这里只写一个 ``invalid_tool_calls`` 错误码，开发者就无法判断模型究竟少了逗号、引号
    还是闭合括号，也会误以为后来增加的业务校验日志没有生效。

    用户已经明确要求以定位问题为最高优先级，因此本函数保留完整 ``args``、``error`` 和
    其它原始字段，不做脱敏或截断；同时用与标准 JSON 对象一致的规则重新解析一次，附上
    ``JSONDecodeError`` 的行、列和字符位置。这里只做只读诊断，不会修补或接受失败参数。
    """

    if not isinstance(tool_call, Mapping):
        return {
            "raw_tool_call": tool_call,
            "tool_call_type": type(tool_call).__name__,
            "damaged_original_json": None,
            "json_decode_error": None,
        }

    raw_tool_call = dict(tool_call)
    arguments = tool_call.get("args")
    diagnostic: dict[str, Any] = {
        "raw_tool_call": raw_tool_call,
        # 使用直观、稳定的字段名，让排障人员不必先了解 LangChain 的 ``args`` 命名，
        # 就能在日志中直接搜索并复制模型生成的“损坏的原始 JSON”。
        "damaged_original_json": arguments,
        "arguments": arguments,
        "arguments_type": type(arguments).__name__,
        "arguments_length": len(arguments) if isinstance(arguments, str) else None,
        "adapter_error": tool_call.get("error"),
        "json_decode_error": None,
    }
    if not isinstance(arguments, str):
        return diagnostic

    try:
        json.loads(arguments, strict=False)
    except json.JSONDecodeError as exc:
        diagnostic["json_decode_error"] = {
            "message": exc.msg,
            "line": exc.lineno,
            "column": exc.colno,
            "position": exc.pos,
            "document": exc.doc,
        }
    return diagnostic


def _invalid_tool_json_syntax_code(diagnostic: Mapping[str, Any]) -> str:
    """把一次 JSON 解码失败归入稳定、有限的语法类别。

    Python 的 ``JSONDecodeError`` 正文适合排障，却不适合直接作为停滞身份：不同 Python
    版本可能调整措辞，正文也可能携带位置等易变信息。这里仅识别对模型修正有帮助的少量
    类别，无法确定时统一返回 ``invalid_json``。这个函数只做分类，不修改原文，更不会尝试
    补括号后执行，因此业务安全边界仍由 JSON 解析和 Pydantic 校验负责。
    """

    raw_tool_call = diagnostic.get("raw_tool_call")
    if not isinstance(raw_tool_call, Mapping):
        return "invalid_tool_call_structure"
    if diagnostic.get("arguments_type") != "str":
        return "arguments_not_json_text"
    decode_error = diagnostic.get("json_decode_error")
    if not isinstance(decode_error, Mapping):
        return "provider_reported_invalid_tool_call"

    message = str(decode_error.get("message") or "").strip()
    if message.startswith("Unterminated string"):
        return "unterminated_string"
    if message.startswith("Invalid \\uXXXX escape"):
        return "invalid_unicode_escape"
    if message.startswith("Invalid \\escape"):
        return "invalid_escape"
    if message.startswith("Invalid control character"):
        return "invalid_control_character"
    if message.startswith("Extra data"):
        return "extra_data"

    position = decode_error.get("position")
    arguments_length = diagnostic.get("arguments_length")
    if (
        isinstance(position, int)
        and not isinstance(position, bool)
        and isinstance(arguments_length, int)
        and not isinstance(arguments_length, bool)
        and position >= max(arguments_length - 1, 0)
    ):
        # 位于文档末尾的“缺少逗号”等提示通常意味着对象、数组或值尚未完整闭合。这里使用
        # 保守的 ``unexpected_end_of_json``，不猜测究竟缺少哪个字符。
        return "unexpected_end_of_json"
    if message.startswith("Expecting property name enclosed in double quotes"):
        return "expected_property_name"
    if message.startswith("Expecting ':' delimiter"):
        return "expected_colon"
    if message.startswith("Expecting ',' delimiter"):
        return "expected_comma"
    if message.startswith("Expecting value"):
        return "expected_value"
    return "invalid_json"


def _diagnostic_integer(value: Any, *, minimum: int) -> int | None:
    """只接受诊断中真实的整数位置，避免把布尔值或自由文本带入模型反馈。"""

    if isinstance(value, int) and not isinstance(value, bool) and value >= minimum:
        return value
    return None


def _invalid_tool_json_repair_feedback(
    diagnostics: Iterable[Mapping[str, Any]],
    *,
    tool_parameters_by_name: Mapping[str, Mapping[str, Any]],
) -> _ProtocolRepairFeedback:
    """从完整诊断单向投影出可以安全发送给模型的修正反馈。

    ``diagnostics`` 仍由调用方完整写入 ``service_agent_invalid_tool_json`` 日志。本函数只
    读取必要的结构字段，不复制 ``damaged_original_json``、``arguments``、随机 Tool Call
    ID、adapter error 或 ``JSONDecodeError.document``。根必填字段来自本轮实际绑定的 Tool
    Schema；模型随后继续通过 ``bind_tools()`` 读取完整合同，不需要在修正消息中复制它。
    """

    errors: list[_InvalidToolJsonFeedbackItem] = []
    for diagnostic in diagnostics:
        raw_tool_call = diagnostic.get("raw_tool_call")
        raw_name = (
            raw_tool_call.get("name") if isinstance(raw_tool_call, Mapping) else None
        )
        candidate_tool_name = str(raw_name).strip() if raw_name is not None else None
        tool_name = (
            candidate_tool_name
            if candidate_tool_name in tool_parameters_by_name
            else None
        )

        decode_error = diagnostic.get("json_decode_error")
        decode_error = decode_error if isinstance(decode_error, Mapping) else {}
        line = _diagnostic_integer(decode_error.get("line"), minimum=1)
        column = _diagnostic_integer(decode_error.get("column"), minimum=1)
        position = _diagnostic_integer(decode_error.get("position"), minimum=0)
        arguments_length = _diagnostic_integer(
            diagnostic.get("arguments_length"), minimum=0
        )
        at_end = (
            position >= max(arguments_length - 1, 0)
            if position is not None and arguments_length is not None
            else None
        )

        tool_schema = (
            tool_parameters_by_name.get(tool_name) if tool_name is not None else None
        )
        required = (
            tool_schema.get("required") if isinstance(tool_schema, Mapping) else ()
        )
        required_root_fields = tuple(
            sorted(str(field) for field in required if isinstance(field, str) and field)
        )
        errors.append(
            _InvalidToolJsonFeedbackItem(
                tool_name=tool_name,
                syntax_code=_invalid_tool_json_syntax_code(diagnostic),
                line=line,
                column=column,
                position=position,
                at_end=at_end,
                required_root_fields=required_root_fields,
            )
        )

    # Provider 理论上只应返回一个 Tool Call，但 Runtime 不能依赖这一假设。确定性排序让同一
    # 组错误不会因为 Provider 调整返回顺序而改变模型反馈或后续语义签名。
    errors.sort(
        key=lambda item: (
            item.tool_name or "",
            item.syntax_code,
            item.line if item.line is not None else -1,
            item.column if item.column is not None else -1,
            item.position if item.position is not None else -1,
        )
    )
    return _ProtocolRepairFeedback(
        code="invalid_tool_calls",
        tool_names=tuple(
            sorted(item.tool_name or "" for item in errors if item.tool_name)
        ),
        json_errors=tuple(errors),
        required_action="regenerate_complete_arguments",
        instruction=(
            "不要复制上一轮损坏的 arguments。请重新阅读当前绑定的 Tool Schema，从参数根"
            "重新生成一个完整 JSON object，并且只返回一个完整的 Tool Call。"
        ),
    )


def _provider_exception_diagnostic(exc: Exception) -> dict[str, Any]:
    """提取模型 Provider 异常中可用于定位请求失败的完整正文。

    OpenAI 兼容客户端通常把 HTTP 状态码、错误 ``body``、``code`` 和 ``param`` 放在异常
    属性上。最外层服务边界原先只记录异常类名，导致 Provider 已经明确解释了 400 原因，
    ``debug.log`` 却只剩 ``BadRequestError``。本函数保留这些字段以及响应正文；认证请求头
    不属于业务诊断内容，不能通过 ``request.headers`` 写入日志。
    """

    response = getattr(exc, "response", None)
    return {
        "exception_type": type(exc).__name__,
        "exception_text": str(exc),
        "exception_repr": repr(exc),
        "status_code": getattr(exc, "status_code", None),
        "code": getattr(exc, "code", None),
        "param": getattr(exc, "param", None),
        "body": getattr(exc, "body", None),
        "response_status_code": getattr(response, "status_code", None),
        "response_text": getattr(response, "text", None),
    }


def _safe_validation_payload(
    exc: ValidationError,
    *,
    tool_schema: Mapping[str, Any],
    rejected_arguments: Mapping[str, Any],
) -> dict[str, Any]:
    """把公共外壳或控制 Tool 的 Pydantic 错误转换成可执行修正协议。

    这类错误发生在 Runtime 创建 ``ServiceCapabilityAttempt`` 之前，因此不能复用后面的
    Capability 输入诊断。按照项目当前“尽量恢复现场”的规则，返回内容保留被拒绝参数和
    Pydantic 完整错误；同时增加绝对路径和动作，避免模型只看到相对 ``reason`` 后改错层级。
    """

    field_errors = []
    expected_shape = schema_expected_shape(tool_schema)
    for item in exc.errors(include_input=True, include_url=True):
        location = tuple(
            part if isinstance(part, (str, int)) else str(part)
            for part in item.get("loc", ())
        )
        pydantic_type = str(item.get("type") or "validation_error")
        action = {
            "missing": "add",
            "extra_forbidden": "delete",
            "union_tag_invalid": "rebuild",
            "union_tag_not_found": "rebuild",
            "model_type": "rebuild",
            "dict_type": "rebuild",
            "list_type": "rebuild",
        }.get(pydantic_type, "replace")
        path = json_path(location)
        allowed_fields = allowed_fields_at_parent(tool_schema, location)
        rejected_field = location[-1] if location else None
        preserve_paths = tuple(
            sorted(
                json_path((name,))
                for name in rejected_arguments
                if name in set(allowed_fields) and name != rejected_field
            )
        )
        action_text = {
            "add": f"补充 {path}",
            "delete": f"完整删除 {path}",
            "replace": f"替换 {path} 的值",
            "rebuild": f"按当前 Schema 重建 {path} 所在对象",
        }[action]
        preserve_text = (
            "；必须保留 " + "、".join(preserve_paths) if preserve_paths else ""
        )
        allowed_text = (
            "；父对象只允许字段：" + "、".join(allowed_fields) if allowed_fields else ""
        )
        field_errors.append(
            {
                "path": path,
                "json_pointer": json_pointer(location),
                "relative_path": relative_path(location),
                "code": pydantic_type,
                "required_action": action,
                "message": str(item.get("msg") or "该字段未通过 Tool Schema 校验。"),
                "suggestion": f"请{action_text}{preserve_text}{allowed_text}。",
                "preserve_paths": preserve_paths,
                "allowed_fields_at_parent": allowed_fields,
                "expected_shape": expected_shape,
            }
        )
    pydantic_errors = json.loads(
        json.dumps(
            exc.errors(include_input=True, include_url=True),
            ensure_ascii=False,
            default=str,
        )
    )
    return {
        "error_kind": "capability_input_validation",
        "phase": "input_validation",
        "execution_started": False,
        "retryable": True,
        "field_errors": field_errors,
        "rejected_arguments": dict(rejected_arguments),
        "pydantic_error_text": str(exc),
        "pydantic_errors": pydantic_errors,
        "instruction": (
            "请重新调用同一个 Tool，逐项执行 field_errors.required_action，使用绝对 path "
            "定位字段，保留 preserve_paths，并按照 expected_shape 提交完整参数。"
        ),
    }


def _fingerprint(value: Any) -> str:
    """对已经完成稳定语义投影的数据生成规范 SHA-256。"""

    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _repair_semantic_signature(
    *,
    code: str,
    tool_names: Iterable[str] = (),
    errors: Iterable[_RepairErrorIdentity] = (),
    stable_paths: Iterable[str] = (),
    required_action: str | None = None,
    runtime_fingerprint: str | None = None,
) -> _RepairSemanticSignature:
    """规范化构造 ``_RepairSemanticSignature``。

    所有可重复集合都在这里排序；重复项不会去重，因为模型一次返回两个相同错误和返回三个
    相同错误并不是完全相同的协议现场。调用方只能传入已经筛选出的稳定字段，不能把完整
    payload 包进一个新字段绕过边界。
    """

    normalized_errors = tuple(
        sorted(
            errors,
            key=lambda item: (
                item.tool_name or "",
                item.path or "",
                item.code,
                item.required_action or "",
            ),
        )
    )
    return _RepairSemanticSignature(
        code=code,
        tool_names=tuple(sorted(name for name in tool_names if name)),
        errors=normalized_errors,
        stable_paths=tuple(sorted(path for path in stable_paths if path)),
        required_action=required_action,
        runtime_fingerprint=runtime_fingerprint,
    )


def _invalid_tool_json_repair_signature(
    feedback: _ProtocolRepairFeedback,
) -> _RepairSemanticSignature:
    """从安全 JSON 反馈生成停滞签名，错误位置不会进入签名。"""

    return _repair_semantic_signature(
        code=feedback.code,
        tool_names=feedback.tool_names,
        errors=(
            _RepairErrorIdentity(
                tool_name=item.tool_name,
                code=item.syntax_code,
                required_action=feedback.required_action,
            )
            for item in feedback.json_errors
        ),
        required_action=feedback.required_action,
    )


def _validation_repair_signature(
    payload: Mapping[str, Any],
    *,
    tool_name: str | None,
) -> _RepairSemanticSignature:
    """从完整 Pydantic 诊断中提取不会随原始文字变化的字段错误身份。"""

    field_errors = payload.get("field_errors")
    normalized: list[_RepairErrorIdentity] = []
    if isinstance(field_errors, list):
        normalized = [
            _RepairErrorIdentity(
                tool_name=tool_name,
                path=(str(item.get("path")) if item.get("path") is not None else None),
                code=str(item.get("code") or "validation_error"),
                required_action=(
                    str(item.get("required_action"))
                    if item.get("required_action")
                    else None
                ),
            )
            for item in field_errors
            if isinstance(item, Mapping)
        ]
    return _repair_semantic_signature(
        code=str(
            payload.get("error_kind") or payload.get("code") or "validation_error"
        ),
        tool_names=(tool_name or "",),
        errors=normalized,
    )


def _compact_context(
    *,
    definition: VerticalServiceDefinition,
    request: ServiceRequest,
    focus: ServiceFocus | None,
    invocations: Iterable[ServiceInvocation],
    recent_runs: Iterable[ServiceCapabilityRun],
    pending_interactions: Iterable[ServiceInteraction],
    recent_resolved_interactions: Iterable[ServiceInteraction],
) -> str:
    """构造有总量预算的服务路由状态投影。

    Repository 继续保存完整 Run、Interaction 和业务输入输出；这里仅决定模型为本轮选择
    Capability 时看见什么。最近 Run 优先携带经过单项上限处理的 input/output，较旧 Run
    在总预算不足时只保留定位摘要。当前用户请求和 pending Interaction 绝不能被裁掉，
    因为它们决定本轮要回答什么；若这些必需信息自身超过预算，会在元数据中明确标记，
    而不是悄悄截断一半 JSON 形成错误事实。
    """

    def encode(value: Any) -> str:
        return json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )

    def compact_value(
        value: dict[str, Any] | None,
        *,
        field_name: str,
    ) -> dict[str, Any] | None:
        if value is None:
            return None
        encoded = encode(value)
        if len(encoded) <= definition.agent.max_run_context_characters:
            return value
        return {
            f"{field_name}_omitted": True,
            "reason": (
                "历史业务对象超过 ServiceAgent 单项上下文上限；需要完整内容时重新调用"
                "当前读取或状态能力，不能从这个摘要猜测字段。"
            ),
            "json_character_count": len(encoded),
            "sha256": hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
        }

    invocation_values = tuple(invocations)
    run_values = tuple(recent_runs)[: definition.agent.max_recent_runs]
    coordination_events = sorted(
        (
            (
                record.created_at,
                record.id,
                source_run.id,
                directive,
                record.plan.reason,
            )
            for source_run in run_values
            for record in source_run.coordination_records
            for directive in record.plan.directives
        ),
        key=lambda item: (item[0], item[1]),
    )
    coordination_state = {
        directive.target_run_id: {
            "target_run_id": directive.target_run_id,
            "action": directive.action.value,
            "reason": reason,
            "source_run_id": source_run_id,
            "recorded_at": recorded_at.isoformat(),
        }
        for recorded_at, _record_id, source_run_id, directive, reason in coordination_events
    }
    payload: dict[str, Any] = {
        "service": {
            "service_id": definition.service_id,
            "version": definition.version,
            "description": definition.description,
        },
        "request": {
            "user_request": request.user_request,
            "subject_id": request.subject_id,
            "requested_invocation_id": request.requested_invocation_id,
            "internal_call": request.internal_call,
            "reply_to_continuation": (
                request.reply_to_continuation.model_dump(mode="json")
                if request.reply_to_continuation is not None
                else None
            ),
        },
        "focus": focus.model_dump(mode="json") if focus is not None else None,
        "active_invocations": [
            {
                "id": item.id,
                "subject_id": item.subject_id,
                "status": item.status.value,
                "parent_invocation_id": item.parent_invocation_id,
                "primary_run_id": item.primary_run_id,
                "revision": item.revision,
                "updated_at": item.updated_at.isoformat(),
            }
            for item in invocation_values
        ],
        "recent_capability_runs": [],
        "pending_service_interactions": [
            item.model_dump(mode="json") for item in pending_interactions
        ],
        # 已解决项不再把 prompt、context_data 和用户 response 重复交给模型。它们仍完整
        # 保存在 Repository 和失败日志；路由只需要知道最近哪些控制项已经结束。
        "recent_resolved_service_interactions": [
            {
                "id": item.id,
                "invocation_id": item.invocation_id,
                "kind": item.kind.value,
                "status": item.status.value,
                "revision": item.revision,
                "resolved_at": (
                    item.resolved_at.isoformat()
                    if item.resolved_at is not None
                    else None
                ),
            }
            for item in tuple(recent_resolved_interactions)[:3]
        ],
        "context_projection": {
            "max_recent_runs": definition.agent.max_recent_runs,
            "max_run_context_characters": (definition.agent.max_run_context_characters),
            "max_model_context_characters": (
                definition.agent.max_model_context_characters
            ),
            "full_run_count": 0,
            "summary_run_count": 0,
            "omitted_run_count": 0,
        },
    }

    def run_projection(item: ServiceCapabilityRun) -> dict[str, Any]:
        return {
            "id": item.id,
            "invocation_id": item.invocation_id,
            "capability_id": item.capability_id,
            "status": item.status.value,
            "workflow_task_id": item.workflow_task_id,
            "input_data": compact_value(item.input_data, field_name="input_data"),
            "output_data": compact_value(
                item.output_data,
                field_name="output_data",
            ),
            "error": item.error,
            "revision": item.revision,
            "result_stale": (
                coordination_state.get(item.id, {}).get("action")
                == ServiceCoordinationAction.MARK_STALE.value
            ),
            "coordination_state": coordination_state.get(item.id),
            "updated_at": item.updated_at.isoformat(),
        }

    def run_summary(item: ServiceCapabilityRun) -> dict[str, Any]:
        return {
            "id": item.id,
            "invocation_id": item.invocation_id,
            "capability_id": item.capability_id,
            "status": item.status.value,
            "workflow_task_id": item.workflow_task_id,
            "revision": item.revision,
            "updated_at": item.updated_at.isoformat(),
            "result_stale": (
                coordination_state.get(item.id, {}).get("action")
                == ServiceCoordinationAction.MARK_STALE.value
            ),
            "context_omitted": True,
            "reason": "总上下文预算不足，仅保留此历史 Run 的定位和状态。",
        }

    projected_runs = payload["recent_capability_runs"]
    projection_meta = payload["context_projection"]
    assert isinstance(projected_runs, list)
    assert isinstance(projection_meta, dict)
    maximum = definition.agent.max_model_context_characters
    resolved_projection = payload["recent_resolved_service_interactions"]
    assert isinstance(resolved_projection, list)
    if len(encode(payload)) > maximum and resolved_projection:
        projection_meta["omitted_resolved_interaction_count"] = len(resolved_projection)
        resolved_projection.clear()
    for item in run_values:
        full_projection = run_projection(item)
        projected_runs.append(full_projection)
        if len(encode(payload)) <= maximum:
            projection_meta["full_run_count"] += 1
            continue

        projected_runs[-1] = run_summary(item)
        if len(encode(payload)) <= maximum:
            projection_meta["summary_run_count"] += 1
            continue

        projected_runs.pop()
        projection_meta["omitted_run_count"] += 1

    final = encode(payload)
    projection_meta["actual_json_characters"] = len(final)
    projection_meta["mandatory_context_exceeded_budget"] = len(final) > maximum
    # 写入 actual_json_characters 后长度会有少量变化，因此最后再编码一次；这不是业务
    # 截断操作，只是让元数据和最终字符串保持一致的确定性序列化。
    final = encode(payload)
    projection_meta["actual_json_characters"] = len(final)
    return encode(payload)


def _no_action_message(reason: ServiceNoActionReason) -> str:
    """使用确定性文字，避免模型在 reason 中虚构“已经更新”等成功语义。"""

    return {
        ServiceNoActionReason.ALREADY_SATISFIED: (
            "当前服务状态已经满足本次请求，本轮没有执行新的业务操作。"
        ),
        ServiceNoActionReason.INFORMATIONAL_ONLY: (
            "本次请求只需要说明信息，本轮没有执行新的业务操作。"
        ),
        ServiceNoActionReason.UNSUPPORTED_BY_SERVICE: (
            "当前服务不支持这项操作，本轮没有执行任何业务能力。"
        ),
        ServiceNoActionReason.NO_APPLICABLE_CAPABILITY: (
            "当前状态下没有适用的业务能力，本轮没有执行任何业务操作。"
        ),
    }[reason]


class ServiceAgent:
    """一个 ``VerticalServiceDefinition`` 独占的严格 Tool 路由 Agent。"""

    def __init__(
        self,
        *,
        definition: VerticalServiceDefinition,
        model: BaseChatModel,
    ) -> None:
        self._definition = definition
        self._model = model

    @property
    def definition_key(self) -> tuple[str, str]:
        """返回该 Agent 服务的精确定义键。"""

        return self._definition.key

    @staticmethod
    def _finalize_dispatch(
        dispatch: CapabilityDispatchResult,
        *,
        usage: ExecutionUsage,
    ) -> ServiceAgentOutcome:
        """把五种终止 Dispatch 一对一转换为强类型 Outcome。"""

        if isinstance(dispatch, CapabilityExecutedDispatch):
            return ServiceAgentExecutedOutcome(response=dispatch.response, usage=usage)
        if isinstance(dispatch, CapabilityInteractionRequiredDispatch):
            return ServiceAgentInteractionRequiredOutcome(
                response=dispatch.response,
                source=dispatch.source,
                usage=usage,
            )
        if isinstance(dispatch, CapabilityNoActionDispatch):
            return ServiceAgentNoActionOutcome(
                response=dispatch.response,
                source=dispatch.source,
                usage=usage,
            )
        if isinstance(dispatch, CapabilityErrorDispatch):
            return ServiceAgentErrorOutcome(response=dispatch.response, usage=usage)
        if isinstance(dispatch, CapabilityIncompleteDispatch):
            return ServiceAgentIncompleteOutcome(
                response=dispatch.response,
                usage=usage,
            )
        raise TypeError("REPAIR_REQUIRED cannot be finalized as an outcome")

    def _protocol_failure(
        self,
        *,
        usage: ExecutionUsage,
        reason_code: str,
        last_result: CapabilityExecutedDispatch | None,
        request_has_prior_execution: bool,
        execution_started: bool = False,
        phase: ServiceExecutionPhase = ServiceExecutionPhase.SERVICE_AGENT_PROTOCOL,
        error_kind: ServiceErrorKind = ServiceErrorKind.SERVICE_AGENT_PROTOCOL,
    ) -> ServiceAgentOutcome:
        """把预算耗尽、超时或回调异常转换成不会泄露原始输入的稳定结果。"""

        error = ServiceErrorEnvelope(
            error_kind=error_kind,
            phase=phase,
            message="服务内部没有形成可安全确认的完成结论。",
            execution_started=execution_started,
            retryable=False,
            reason_code=reason_code,
        )
        prior_execution = (
            request_has_prior_execution or last_result is not None or execution_started
        )
        if prior_execution:
            response = last_result.response if last_result is not None else None
            return ServiceAgentIncompleteOutcome(
                response=ServiceIncompleteResponse(
                    service_id=self._definition.service_id,
                    invocation_id=(response.invocation_id if response else None),
                    invocation_status=(
                        response.invocation_status if response else None
                    ),
                    capability_run_id=(
                        response.capability_run_id if response else None
                    ),
                    capability_run_status=(
                        response.capability_run_status if response else None
                    ),
                    workflow_task_id=(response.workflow_task_id if response else None),
                    continuation=(response.continuation if response else None),
                    message=error.message,
                    error=error,
                    request_has_prior_execution=True,
                ),
                usage=usage,
            )
        return ServiceAgentErrorOutcome(
            response=ServiceErrorResponse(
                service_id=self._definition.service_id,
                message=error.message,
                error=error,
            ),
            usage=usage,
        )

    async def run(
        self,
        *,
        request: ServiceRequest,
        available_capabilities: tuple[ServiceCapabilityBinding, ...],
        focus: ServiceFocus | None,
        invocations: tuple[ServiceInvocation, ...],
        recent_runs: tuple[ServiceCapabilityRun, ...],
        pending_interactions: tuple[ServiceInteraction, ...],
        recent_resolved_interactions: tuple[ServiceInteraction, ...],
        invoke_capability: CapabilityInvoker,
        resolve_interaction: InteractionResolver,
        request_input: InputRequester,
    ) -> ServiceAgentOutcome:
        """执行有界模型循环，并只接受五类强类型 Outcome。

        ``timeout_seconds`` 只包围一次模型请求，不包围真实 Capability。取消正在执行的
        Handler 会制造“不知道写入是否发生”的状态；Capability 自己由 Executor 的超时和
        Attempt/Probe 负责。总调用次数仍受 ``max_model_rounds`` 和 ``max_tool_calls`` 限制。
        """

        if not available_capabilities and not pending_interactions:
            # 这一分支不会调用模型，所以不会产生普通 ``AIMessage.tool_calls``。它仍然是
            # 一次明确的 Tool 选择结果：当前 ServiceAgent 没有任何候选业务能力，只能由
            # Runtime 创建系统 InputRequest。若不在这里记录，日志里只会看到最终提示文字，
            # 无法区分“模型没选 Tool”和“模型根本没有拿到 Tool”。
            logger.info(
                json_log(
                    "service_agent_tool_selection",
                    service_agent={
                        "agent_type": type(self).__name__,
                        "service_id": self._definition.service_id,
                        "service_version": self._definition.version,
                        "configured_model_name": (self._definition.agent.model_name),
                        "runtime_model_type": type(self._model).__name__,
                        "prompt_version": self._definition.agent.prompt_version,
                    },
                    request_id=request.request_id,
                    round=0,
                    model_invoked=False,
                    selection_result="no_candidate_tool",
                    selected_tool=None,
                    selected_tools=[],
                    invalid_tool_calls=[],
                    candidate_tool_names=[],
                    candidate_tools=[],
                    service_request=request.model_dump(mode="python"),
                    routing_state={
                        "focus": (
                            focus.model_dump(mode="python")
                            if focus is not None
                            else None
                        ),
                        "invocation_count": len(invocations),
                        "recent_run_count": len(recent_runs),
                        "pending_interaction_count": len(pending_interactions),
                        "recent_resolved_interaction_count": len(
                            recent_resolved_interactions
                        ),
                    },
                    reason_code="no_available_capability_or_pending_interaction",
                )
            )
            system_request = ServiceAgentInputRequest(
                prompt="当前服务没有可执行的操作，请补充你希望办理的事项。",
                request_reason=(
                    "当前状态下没有通过权限、主体和可用性校验的 ServiceCapability"
                ),
            )
            response = await request_input(
                system_request,
                None,
                f"system:request-input:{request.request_id}",
                ExecutionUsage(),
            )
            return ServiceAgentInteractionRequiredOutcome(
                response=response,
                source=ServiceAgentOutcomeSource.SYSTEM,
                usage=ExecutionUsage(),
            )

        # Repository 中的 ``recent_resolved_interactions`` 是进入本轮时的持久化快照。同一个
        # ServiceAgent Run 内解决的新 Interaction 不应伪造一个不完整的 Pydantic 对象塞回
        # 该快照，因此用独立摘要记录本轮变化。摘要会进入后续模型状态更新和失败日志；完整
        # Interaction 仍以 Repository 为准。
        resolved_interaction_summaries: list[dict[str, Any]] = []
        # 已批准 Confirmation 只在当前 ServiceAgent Run 内作为一次性受控绑定使用。模型
        # 可以根据 context_data 选择后续 Capability，但不能填写或修改 Interaction ID；
        # Runtime 仍会核对完整参数并在真实 Run 建立后消费它。
        approved_confirmation_contexts: list[dict[str, Any]] = []
        # 已拒绝 Confirmation 的 deferred Capability 在同一次 Agent Run 内必须失效。
        # 例如用户要求修改 Draft 时，旧 revision 的 commit-draft 不能继续出现在下一轮
        # 候选中。这里只保存 Repository 返回的可信 context_data，不从用户文字猜目标。
        rejected_confirmation_contexts: list[dict[str, Any]] = []

        inbound_interaction: ServiceInteraction | None = None
        inbound_continuation = request.reply_to_continuation
        if isinstance(inbound_continuation, ServiceInteractionContinuation):
            matches = tuple(
                item
                for item in pending_interactions
                if item.id == inbound_continuation.service_interaction_id
            )
            if len(matches) == 1:
                candidate_interaction = matches[0]
                continuation_invocation_id = inbound_continuation.service_invocation_id
                if (
                    continuation_invocation_id is None
                    or candidate_interaction.invocation_id == continuation_invocation_id
                ):
                    inbound_interaction = candidate_interaction
            if inbound_interaction is None:
                # Adapter 已经把本轮声明成“回答一个确定的服务 Interaction”。如果本地
                # 快照找不到完全一致的 PENDING 项，继续展示普通 Capability 会把用户答案
                # 错当成新请求。这里必须在调用模型和执行 Handler 前失败关闭。
                logger.error(
                    json_log(
                        "service_agent_inbound_continuation_not_pending",
                        service_id=self._definition.service_id,
                        request_id=request.request_id,
                        continuation=inbound_continuation.model_dump(mode="python"),
                        matching_interaction_count=len(matches),
                        pending_interactions=[
                            item.model_dump(mode="python")
                            for item in pending_interactions
                        ],
                        service_request=request.model_dump(mode="python"),
                        reason_code="inbound_service_interaction_not_uniquely_pending",
                        execution_started=False,
                    )
                )
                return self._protocol_failure(
                    usage=ExecutionUsage(),
                    reason_code="inbound_service_interaction_not_uniquely_pending",
                    last_result=None,
                    request_has_prior_execution=bool(recent_runs),
                    phase=ServiceExecutionPhase.SERVICE_AGENT_PROTOCOL,
                    error_kind=ServiceErrorKind.SERVICE_AGENT_PROTOCOL,
                )

        def full_service_state_diagnostic() -> dict[str, Any]:
            """只在失败日志中恢复压缩前的完整服务状态。

            模型上下文压缩是为了提高路由稳定性，不是删除审计信息。若故障日志也只保存
            压缩后的摘要，开发者无法判断被省略的旧 Run 是否影响了目标选择。这个函数
            因此只在 WARNING/ERROR 分支按需构造完整快照，正常调用不复制大对象。
            """

            return {
                "focus": (
                    focus.model_dump(mode="python") if focus is not None else None
                ),
                "invocations": [item.model_dump(mode="python") for item in invocations],
                "recent_runs": [item.model_dump(mode="python") for item in recent_runs],
                "pending_interactions": [
                    item.model_dump(mode="python") for item in pending_interactions
                ],
                "recent_resolved_interactions": [
                    item.model_dump(mode="python")
                    for item in recent_resolved_interactions
                ],
                "resolved_during_current_agent_run": list(
                    resolved_interaction_summaries
                ),
            }

        bindings_by_tool = {
            item.definition.tool_name: item for item in available_capabilities
        }
        projected_business_schemas: dict[str, dict[str, Any]] = {}
        for binding in available_capabilities:
            # 动态投影必须从模型实际填写的合同开始。若 Capability 已配置浅层转换器，却仍
            # 从权威深层 ``input_model`` 投影，模型会看到一种结构，Runtime 又用另一种
            # Model 解析，最终所有调用都会在转换前失败。
            full_schema = binding.model_input_json_schema()
            projected_schema = full_schema
            projector = binding.model_input_schema_projector
            if projector is not None:
                try:
                    candidate = projector(
                        ServiceCapabilityModelSchemaContext(
                            service_definition=self._definition,
                            definition=binding.definition,
                            request=request,
                            focus=focus,
                            invocations=invocations,
                            recent_runs=recent_runs,
                            pending_interactions=pending_interactions,
                            full_input_schema=deepcopy(full_schema),
                        )
                    )
                    if candidate is not None:
                        if (
                            not isinstance(candidate, dict)
                            or candidate.get("type") != "object"
                        ):
                            raise TypeError(
                                "model input schema projector must return an object schema"
                            )
                        projection_errors = audit_model_schema_projection(
                            full_schema=full_schema,
                            projected_schema=candidate,
                            contract=(
                                f"{self._definition.service_id}:"
                                f"{binding.definition.capability_id}@"
                                f"{binding.definition.version} projected input"
                            ),
                        )
                        if projection_errors:
                            raise ValueError(
                                "model input schema projection is unsafe: "
                                + "; ".join(projection_errors)
                            )
                        projected_schema = candidate
                except Exception as exc:
                    # 动态投影通常会把当前唯一 Interaction、固定 Action 或候选 ID 收窄到
                    # 模型可见 Schema。异常后退回全量 Schema 虽不会绕过最终 Pydantic，
                    # 却会重新扩大生成空间，让模型回答错误任务或错误分支。这里必须
                    # fail-closed；本轮没有调用 Capability，用户可在修复投影器后重试。
                    logger.error(
                        json_log(
                            "service_agent_model_schema_projection_failed",
                            service_id=self._definition.service_id,
                            request_id=request.request_id,
                            capability_id=binding.definition.capability_id,
                            exception=exception_diagnostic(exc),
                            full_input_schema=full_schema,
                            service_request=request.model_dump(mode="python"),
                            full_service_state=full_service_state_diagnostic(),
                        )
                    )
                    return self._protocol_failure(
                        usage=ExecutionUsage(),
                        reason_code="model_schema_projection_failed",
                        last_result=None,
                        request_has_prior_execution=bool(recent_runs),
                        phase=ServiceExecutionPhase.SERVICE_AGENT_PROTOCOL,
                        error_kind=ServiceErrorKind.SERVICE_AGENT_PROTOCOL,
                    )
            projected_business_schemas[binding.definition.key] = projected_schema
        capability_tool_schemas = {
            item.definition.key: _tool_schema(
                item,
                business_schema=projected_business_schemas[item.definition.key],
            )
            for item in available_capabilities
        }

        def normal_tool_set(
            capability_bindings: Iterable[ServiceCapabilityBinding],
            *,
            remaining_interactions: tuple[ServiceInteraction, ...],
        ) -> list[dict[str, Any]]:
            """构造 Interaction 门控解除后的普通 Tool 集合。

            这套集合只在可信 Interaction 已经成功持久化解决后使用。将构造逻辑集中起来，
            可以保证 Capability、控制 Tool、参数索引、候选日志和 ``bound_model`` 在状态
            切换时一起更新，而不是只从旧列表里随手删一个 Tool。
            """

            result = [
                *(
                    capability_tool_schemas[item.definition.key]
                    for item in capability_bindings
                ),
                _request_input_tool_schema(),
                _finish_tool_schema(),
                _no_action_tool_schema(),
            ]
            if remaining_interactions:
                result.append(_resolve_interaction_tool_schema())
            return result

        normal_tools = normal_tool_set(
            available_capabilities,
            remaining_interactions=pending_interactions,
        )
        if inbound_interaction is not None:
            # 入站 Continuation 已经唯一定位一个 PENDING Interaction。第一轮只绑定这一项
            # 精确控制 Tool；普通 Capability 和结束 Tool 全部不可见，从结构上禁止模型先
            # read/finish 再处理用户回答。
            tools = [_resolve_interaction_tool_schema(inbound_interaction)]
            tool_gate_state: dict[str, Any] = {
                "mode": "inbound_continuation_required",
                "interaction_id": inbound_interaction.id,
                "interaction_kind": inbound_interaction.kind.value,
                "invocation_id": inbound_interaction.invocation_id,
            }
        else:
            tools = normal_tools
            tool_gate_state = {
                "mode": "normal_routing",
                "interaction_id": None,
                "interaction_kind": None,
                "invocation_id": None,
            }

        def describe_candidate_tools(
            current_tools: list[dict[str, Any]],
        ) -> list[dict[str, Any]]:
            """生成与本轮真实 Tool 绑定完全一致的诊断投影。

            Interaction 被解决后，``service_resolve_interaction`` 可能从下一轮绑定中移除。
            如果只更新 ``tools`` 而继续复用旧的候选日志，日志会声称模型看到了一个实际
            已不存在的 Tool，排障结论也会被误导。因此 Tool 绑定、参数索引和候选诊断必须
            作为一组一起刷新。
            """

            result: list[dict[str, Any]] = []
            for tool_schema in current_tools:
                candidate_name = str(tool_schema.get("name") or "")
                capability_binding = bindings_by_tool.get(candidate_name)
                result.append(
                    {
                        "tool_name": candidate_name,
                        "tool_kind": (
                            "capability"
                            if capability_binding is not None
                            else "service_control"
                        ),
                        "capability_id": (
                            capability_binding.definition.capability_id
                            if capability_binding is not None
                            else None
                        ),
                        "capability_version": (
                            capability_binding.definition.version
                            if capability_binding is not None
                            else None
                        ),
                        # 完整保留模型实际看到的 description 和 parameters。只打印 Tool 名
                        # 无法判断一次错误选择究竟来自候选范围、description 还是 Schema。
                        "tool_schema": tool_schema,
                    }
                )
            return result

        candidate_tools = describe_candidate_tools(tools)
        actual_schema_errors: list[str] = []
        # 第一轮若被 Continuation 独占，后续仍会恢复普通 Tool。两套真实可能绑定的 Schema
        # 都必须在第一次模型调用前完成审计，不能等 Interaction 已经落盘后才发现普通 Tool
        # 合同损坏。
        schemas_to_audit = [*normal_tools]
        if inbound_interaction is not None:
            schemas_to_audit.extend(tools)
        for item in schemas_to_audit:
            tool_name = str(item.get("name") or "<missing-name>")
            parameters = item.get("parameters")
            if not isinstance(parameters, dict):
                actual_schema_errors.append(
                    f"{self._definition.service_id}:{tool_name} parameters must be "
                    "an object schema"
                )
                continue
            actual_schema_errors.extend(
                audit_model_visible_schema(
                    parameters,
                    contract=f"{self._definition.service_id}:{tool_name} actual input",
                )
            )
        if actual_schema_errors:
            # 这里审计的是“本轮实际交给 Provider 的完整 Tool 外壳”，因此还能覆盖
            # ServiceAgent 自带的 Input/Selection/Finish/NoAction 控制 Tool，以及动态
            # 投影嵌入公共 capability_input 后的最终结构。Catalog 的启动期审计负责静态
            # Capability Model；两道检查互补，任何失败都发生在模型和 Handler 调用之前。
            logger.error(
                json_log(
                    "service_agent_actual_tool_schema_audit_failed",
                    service_id=self._definition.service_id,
                    request_id=request.request_id,
                    errors=actual_schema_errors,
                    actual_tool_schemas=schemas_to_audit,
                    service_request=request.model_dump(mode="python"),
                    full_service_state=full_service_state_diagnostic(),
                )
            )
            return self._protocol_failure(
                usage=ExecutionUsage(),
                reason_code="actual_tool_schema_audit_failed",
                last_result=None,
                request_has_prior_execution=bool(recent_runs),
                phase=ServiceExecutionPhase.SERVICE_AGENT_PROTOCOL,
                error_kind=ServiceErrorKind.SERVICE_AGENT_PROTOCOL,
            )
        # 所有合法出口都是 Tool，因此直接要求 Provider 选择 Tool。运行时仍会再次检查
        # “恰好一个”，不能把正确性完全委托给不同模型供应商的 tool_choice 实现。
        bind_options: dict[str, Any] = {
            "tool_choice": "required",
            "parallel_tool_calls": False,
        }
        if self._definition.agent.strict_tool_schema:
            # 只在配置明确开启时传入 ``strict``。某些 OpenAI 兼容 Provider 不认识该参数，
            # 因此不能为了“看起来更严格”而默认发送，最终安全边界仍是本地 Pydantic。
            bind_options["strict"] = True
        tool_parameters_by_name: dict[str, dict[str, Any]] = {}
        # 先建立一个合法绑定，使下面的闭包有明确的外层变量；``install_tool_set`` 随后会
        # 与参数索引和诊断投影一起重新绑定同一集合。这里不会调用模型或产生额外请求。
        bound_model = self._model.bind_tools(tools, **bind_options)

        def install_tool_set(
            current_tools: list[dict[str, Any]],
            *,
            gate_state: dict[str, Any],
        ) -> None:
            """原子刷新模型绑定、参数索引、候选日志和门控诊断状态。"""

            nonlocal tools
            nonlocal candidate_tools
            nonlocal tool_parameters_by_name
            nonlocal bound_model
            nonlocal tool_gate_state
            tools = current_tools
            candidate_tools = describe_candidate_tools(current_tools)
            tool_parameters_by_name = {
                str(item["name"]): item["parameters"] for item in current_tools
            }
            bound_model = self._model.bind_tools(current_tools, **bind_options)
            tool_gate_state = gate_state

        install_tool_set(tools, gate_state=tool_gate_state)
        messages: list[BaseMessage] = [
            SystemMessage(content=self._definition.agent.system_prompt),
            HumanMessage(
                content=(
                    "请根据下面的服务状态和用户原话选择且只选择一个已绑定 Tool。普通文字"
                    "不能结束本轮；需要补充时使用 service_request_user_input，组合操作完成"
                    "时使用 service_finish，无需执行时使用 service_no_action。不能猜测任何"
                    " owner、Invocation、Run 或 Interaction ID。调用 Capability Tool 时，"
                    "业务对象只能放在 capability_input；selection_reason 只在 Tool 参数根"
                    "填写一次，绝不能复制进 capability_input。若某个 Capability 的必填"
                    "业务事实没有出现在用户原话、可信 Continuation 或当前权威状态中，必须"
                    "调用 service_request_user_input 询问用户；不得从旧焦点、其它实例、"
                    "示例或常识补造该事实。\n"
                    + _compact_context(
                        definition=self._definition,
                        request=request,
                        focus=focus,
                        invocations=invocations,
                        recent_runs=recent_runs,
                        pending_interactions=pending_interactions,
                        recent_resolved_interactions=recent_resolved_interactions,
                    )
                )
            ),
        ]
        usages: list[ExecutionUsage] = []
        last_result: CapabilityExecutedDispatch | None = None
        request_has_prior_execution = False
        tool_call_count = 0
        repair_counts = {"protocol": 0, "input": 0, "target": 0}
        last_repair_fingerprint: dict[str, str] = {}
        consecutive_repair_counts = {"protocol": 0, "input": 0, "target": 0}

        def total_usage() -> ExecutionUsage:
            return sum_execution_usages(usages)

        def consume_repair(
            kind: Literal["protocol", "input", "target"],
            signature: _RepairSemanticSignature,
        ) -> tuple[bool, str]:
            """消耗一轮修正预算，并只用稳定语义判断是否连续同错。

            ``signature`` 已经排除了随机 Tool Call ID、原始 arguments、客户具体值和异常
            正文。完整诊断仍由各失败分支写日志，模型反馈仍由 ``repair_feedback()`` 生成；
            三条数据通道在这里不能重新合并，否则连续同错计数会再次被随机现场扰动。
            """

            fingerprint = _fingerprint(
                {
                    "kind": kind,
                    "signature": signature.model_dump(mode="json"),
                }
            )
            repair_counts[kind] += 1
            limit = {
                "protocol": self._definition.agent.max_protocol_repair_rounds,
                "input": self._definition.agent.max_input_repair_rounds,
                "target": self._definition.agent.max_target_repair_rounds,
            }[kind]
            repeated = last_repair_fingerprint.get(kind) == fingerprint
            consecutive_repair_counts[kind] = (
                consecutive_repair_counts[kind] + 1 if repeated else 1
            )
            last_repair_fingerprint[kind] = fingerprint
            # 第一次重复时仍把更明确的强制修正说明交给模型；连续第三次相同才判定为停滞。
            # 否则系统一识别出“还是同一个错误”就直接结束，模型反而看不到升级后的说明。
            return (
                repair_counts[kind] <= limit and consecutive_repair_counts[kind] <= 2
            ), fingerprint

        def repair_feedback(
            kind: str,
            payload: Mapping[str, Any],
        ) -> dict[str, Any]:
            """在连续第二次同类错误时追加不能误解的强制修正说明。"""

            result = dict(payload)
            if kind == "input":
                # Pydantic 能准确指出缺失路径，却不知道该事实是否已经出现在用户原话中。
                # 因此这里只增加一条条件式路线：已知事实按 Schema 重建；未知的用户事实
                # 转用 ``service_request_user_input``。这样既不会把所有漏字段都推给用户，
                # 也不会诱导模型为了通过校验而编造客户编码等身份数据。
                original_instruction = str(result.get("instruction") or "").strip()
                user_fact_instruction = (
                    "若缺失字段的真实值已明确出现在用户原话或当前可信状态中，请按"
                    " expected_shape 补入并重建完整 Capability Tool；若真实值并不存在，"
                    "不要猜测，改用 service_request_user_input 向用户询问。"
                )
                result["instruction"] = (
                    f"{original_instruction} {user_fact_instruction}".strip()
                )
            repeated_count = consecutive_repair_counts[kind]
            if repeated_count < 2:
                return result
            original_instruction = str(result.get("instruction") or "").strip()
            field_errors = result.get("field_errors")
            if isinstance(field_errors, list) and field_errors:
                decisive_instruction = (
                    "你连续提交了相同的结构错误。请不要只改写字段文字，也不要复制上一轮"
                    "参数；必须逐项执行 field_errors.required_action，严格使用绝对 path，"
                    "保留 preserve_paths，并依据 expected_shape 重建完整 Tool 参数。"
                )
            else:
                decisive_instruction = (
                    "你连续提交了相同的协议错误。不要复制上一轮参数；请重新阅读当前绑定"
                    " Tool Schema，并从参数根开始重建一个完整、合法的 Tool Call。"
                )
            result["repeated_error"] = {
                "consecutive_count": repeated_count,
                "instruction": decisive_instruction,
            }
            result["instruction"] = (
                f"{original_instruction} {decisive_instruction}".strip()
            )
            return result

        def protocol_repair_feedback(
            feedback: _ProtocolRepairFeedback,
        ) -> _ProtocolRepairFeedback:
            """给安全协议反馈增加重复错误说明，并再次执行封闭字段校验。

            ``repair_feedback()`` 还服务于带可信 Tool Call ID 的 ``ToolMessage``，因此继续
            返回普通字典。没有可信 ID 的分支必须经过本函数重新校验为
            ``_ProtocolRepairFeedback``，才能交给 ``_protocol_repair_message()``。即使以后
            ``repair_feedback()`` 增加了日志专用字段，``extra="forbid"`` 也会阻止它进入
            模型的 ``SystemMessage``。
            """

            return _ProtocolRepairFeedback.model_validate(
                repair_feedback(
                    "protocol",
                    feedback.model_dump(mode="json", exclude_none=True),
                )
            )

        def log_tool_rejection(
            *,
            event: str,
            round_number: int,
            ai_message: AIMessage,
            tool_name: str | None,
            tool_call_id: str | None,
            raw_tool_call: Any,
            raw_arguments: Any,
            repair_payload: Mapping[str, Any],
            exception: Exception | None = None,
        ) -> None:
            """统一记录 ServiceAgent 所有“Handler 执行前拒绝”的完整现场。

            Capability 业务 Model 、ServiceAgent 自带的 Input/Selection/Finish/
            NoAction Tool，以及 Tool Call 基本协议都会在这一层失败。如果
            每个分支各自挑几个字段打印，调试者就无法确定模型当时真正看到
            的 Prompt、Tool Schema 和上一次修正历史。这个私有入口因此保存完整
            ``ServiceRequest``、消息历史、``AIMessage``、原始 Tool Call、实际
            Schema 和下一轮修正内容。这些日志包含业务数据，访问权限和保存时长
            必须由部署环境控制。
            """

            logger.warning(
                json_log(
                    event,
                    service_id=self._definition.service_id,
                    request_id=request.request_id,
                    round=round_number,
                    tool_name=tool_name,
                    tool_call_id=tool_call_id,
                    # ``execution_started`` 仅表示这一条被拒绝的 Tool Call 尚未
                    # 进入 Handler；同一用户请求前面的 Capability 可能已经执行，
                    # 因此另外保存 ``request_has_prior_execution``，不把两层语义混在一起。
                    execution_started=False,
                    request_has_prior_execution=request_has_prior_execution,
                    service_request=request.model_dump(mode="python"),
                    model_messages=[
                        message.model_dump(mode="python") for message in messages
                    ],
                    model_response=ai_message.model_dump(mode="python"),
                    raw_tool_call=raw_tool_call,
                    raw_tool_arguments=raw_arguments,
                    tool_schema=(
                        tool_parameters_by_name.get(tool_name)
                        if tool_name is not None
                        else None
                    ),
                    all_bound_tool_schemas=tools,
                    repair_payload=dict(repair_payload),
                    full_service_state=full_service_state_diagnostic(),
                    exception=(
                        exception_diagnostic(exception)
                        if exception is not None
                        else None
                    ),
                )
            )

        async def invoke_model(round_number: int) -> AIMessage:
            """调用当前绑定模型，并在任何协议校验前记录完整原始返回。

            `ServiceAgent` 后面还会检查返回类型、Tool Call 数量、Tool 名、公共外壳和完整
            Capability `input_model`。日志必须放在这些检查之前，否则类型错误或损坏 Tool
            JSON 只会出现在分散的拒绝事件中，无法统一回答“这一轮模型实际返回了什么”。
            `round_number` 由外层有界循环显式传入，避免闭包读取变化中的轮次状态。

            本日志只读取 `result`，不会把返回提升为可信 Tool Call，也不会改变现有
            `service_agent_tool_selection`、协议修复、Handler 或副作用边界。
            """

            try:
                async with asyncio.timeout(self._definition.agent.timeout_seconds):
                    result = await bound_model.ainvoke(messages)
            except TimeoutError as exc:
                logger.error(
                    json_log(
                        "service_agent_model_request_timed_out",
                        service_id=self._definition.service_id,
                        request_id=request.request_id,
                        timeout_seconds=self._definition.agent.timeout_seconds,
                        execution_started=request_has_prior_execution,
                        service_request=request.model_dump(mode="python"),
                        full_service_state=full_service_state_diagnostic(),
                        model_messages=[
                            message.model_dump(mode="python") for message in messages
                        ],
                        tool_schemas=tools,
                        exception=exception_diagnostic(exc),
                    )
                )
                raise
            except Exception as exc:
                # 这里是最靠近 Provider 的业务边界，仍掌握实际发送的消息和全部 Tool Schema。
                # 若异常继续冒到 ``VerticalServiceRuntime``，外层只知道“服务内部错误”，无法
                # 判断是网络故障、Provider 参数拒绝，还是本地重试历史违反 Tool 消息协议。
                # 按用户要求完整打印业务上下文，但不读取 HTTP 请求头，避免记录认证信息。
                logger.error(
                    json_log(
                        "service_agent_model_request_failed",
                        service_id=self._definition.service_id,
                        request_id=request.request_id,
                        execution_started=request_has_prior_execution,
                        provider_error=_provider_exception_diagnostic(exc),
                        exception=exception_diagnostic(exc),
                        service_request=request.model_dump(mode="python"),
                        full_service_state=full_service_state_diagnostic(),
                        model_messages=[
                            message.model_dump(mode="python") for message in messages
                        ],
                        tool_schemas=tools,
                    )
                )
                raise
            # `ainvoke()` 已经正常结束，此时无论返回的是标准 `AIMessage` 还是宿主的异常
            # 类型对象，都先完整记录。后面的类型校验仍是唯一可信边界；记录日志不表示
            # Tool 已被接受，更不表示 Capability 已经执行。
            logger.info(
                json_log(
                    "service_agent_model_response_received",
                    service_agent={
                        "agent_type": type(self).__name__,
                        "service_id": self._definition.service_id,
                        "service_version": self._definition.version,
                        "configured_model_name": self._definition.agent.model_name,
                        "runtime_model_type": type(self._model).__name__,
                        "bound_model_type": type(bound_model).__name__,
                        "prompt_version": self._definition.agent.prompt_version,
                    },
                    request_id=request.request_id,
                    round=round_number,
                    execution_started=request_has_prior_execution,
                    model_response=model_response_diagnostic(result),
                )
            )
            if not isinstance(result, AIMessage):
                logger.error(
                    json_log(
                        "service_agent_model_response_type_rejected",
                        service_id=self._definition.service_id,
                        request_id=request.request_id,
                        execution_started=request_has_prior_execution,
                        service_request=request.model_dump(mode="python"),
                        full_service_state=full_service_state_diagnostic(),
                        model_messages=[
                            message.model_dump(mode="python") for message in messages
                        ],
                        tool_schemas=tools,
                        model_response={
                            "type": type(result).__name__,
                            "repr": repr(result),
                        },
                    )
                )
                raise ServiceAgentProtocolError(
                    "service model must return an AIMessage"
                )
            return result

        for round_number in range(1, self._definition.agent.max_model_rounds + 1):
            try:
                ai_message = await invoke_model(round_number)
            except TimeoutError:
                return self._protocol_failure(
                    usage=total_usage(),
                    reason_code="service_model_timeout",
                    last_result=last_result,
                    request_has_prior_execution=request_has_prior_execution,
                )
            except ServiceAgentProtocolError:
                return self._protocol_failure(
                    usage=total_usage(),
                    reason_code="service_model_response_type",
                    last_result=last_result,
                    request_has_prior_execution=request_has_prior_execution,
                )

            usage = execution_usage_from_ai_message(ai_message)
            usages.append(usage)
            model_tool_calls = list(ai_message.tool_calls)
            invalid_tool_call_diagnostics = [
                _invalid_tool_call_diagnostic(tool_call)
                for tool_call in ai_message.invalid_tool_calls
            ]
            if invalid_tool_call_diagnostics:
                selection_result = "invalid_tool_calls"
            elif not model_tool_calls:
                selection_result = "no_tool_selected"
            elif len(model_tool_calls) > 1:
                selection_result = "multiple_tools_selected"
            elif str(model_tool_calls[0].get("name") or "") not in {
                item["tool_name"] for item in candidate_tools
            }:
                selection_result = "unknown_tool_selected"
            else:
                selection_result = "single_tool_selected"
            selected_tool = model_tool_calls[0] if len(model_tool_calls) == 1 else None
            # 这是 ServiceAgent Tool 选择的统一观测点。日志发生在参数解析、Pydantic
            # 校验、TargetPolicy 和 Handler 之前，因此这里只陈述“模型选择了什么”，不能
            # 把它写成“Tool 已成功执行”。后续若被拒绝，既有 WARNING/ERROR 日志仍会记录
            # 完整修正或失败现场，并可通过 request_id、round、tool_call_id 与本事件关联。
            logger.info(
                json_log(
                    "service_agent_tool_selection",
                    service_agent={
                        "agent_type": type(self).__name__,
                        "service_id": self._definition.service_id,
                        "service_version": self._definition.version,
                        "configured_model_name": (self._definition.agent.model_name),
                        "runtime_model_type": type(self._model).__name__,
                        "prompt_version": self._definition.agent.prompt_version,
                    },
                    request_id=request.request_id,
                    round=round_number,
                    model_invoked=True,
                    selection_result=selection_result,
                    selected_tool=selected_tool,
                    selected_tools=model_tool_calls,
                    invalid_tool_calls=invalid_tool_call_diagnostics,
                    selected_tool_names=[
                        str(item.get("name") or "") for item in model_tool_calls
                    ],
                    candidate_tool_names=[
                        item["tool_name"] for item in candidate_tools
                    ],
                    candidate_tools=candidate_tools,
                    # 说明本轮候选集合为什么是当前形状。真实故障排查时，开发者可以直接
                    # 区分普通路由、入站 Continuation 独占、批准后的精确 Capability，或
                    # 拒绝旧确认后的重新路由，而不必从巨大 Tool Schema 反推状态。
                    tool_gate_state=tool_gate_state,
                    service_request=request.model_dump(mode="python"),
                    routing_state={
                        "focus": (
                            focus.model_dump(mode="python")
                            if focus is not None
                            else None
                        ),
                        "invocations": [
                            {
                                "invocation_id": item.id,
                                "subject_id": item.subject_id,
                                "status": item.status.value,
                                "revision": item.revision,
                            }
                            for item in invocations
                        ],
                        "recent_runs": [
                            {
                                "run_id": item.id,
                                "invocation_id": item.invocation_id,
                                "capability_id": item.capability_id,
                                "subject_id": item.subject_id,
                                "status": item.status.value,
                                "revision": item.revision,
                            }
                            for item in recent_runs
                        ],
                        "pending_interactions": [
                            {
                                "interaction_id": item.id,
                                "invocation_id": item.invocation_id,
                                "kind": item.kind.value,
                                "status": item.status.value,
                            }
                            for item in pending_interactions
                        ],
                    },
                    repair_state={
                        "repair_counts": repair_counts,
                        "consecutive_repair_counts": consecutive_repair_counts,
                        "tool_call_count_before_current_response": tool_call_count,
                    },
                    round_usage=usage.model_dump(mode="python"),
                    model_messages=[
                        message.model_dump(mode="python") for message in messages
                    ],
                    model_response=ai_message.model_dump(mode="python"),
                )
            )
            if ai_message.invalid_tool_calls:
                tool_call_count += max(1, len(ai_message.invalid_tool_calls))
                diagnostics = invalid_tool_call_diagnostics
                # ``diagnostics`` 是完整排障现场，只允许进入下面的专用日志。模型修正消息和
                # 停滞指纹分别从它单向投影成封闭 Model，不能继续共用一个 payload。这样既
                # 保留原始坏 JSON，又不会让下一轮模型反复看到并照抄同一个错误结构。
                safe_feedback = _invalid_tool_json_repair_feedback(
                    diagnostics,
                    tool_parameters_by_name=tool_parameters_by_name,
                )
                semantic_signature = _invalid_tool_json_repair_signature(safe_feedback)
                can_repair, fingerprint = consume_repair(
                    "protocol",
                    semantic_signature,
                )
                model_repair_feedback = protocol_repair_feedback(safe_feedback)
                # 该失败发生在业务 input_model 之前，Runtime 的 Pydantic 日志不会触发。
                # 必须在这里保存模型原始响应和坏 arguments，才能把首次模型错误与下一轮
                # Provider 请求串起来。当前日志按用户要求不脱敏、不截断。
                # 消息正文使用一个单行 JSON 对象，与 WorkflowAgent 的损坏 Tool JSON
                # 日志保持相同边界。logging Formatter 前缀之后的第一个 ``{`` 就是
                # JSON 起点，即使原始 arguments 包含换行也会被 JSON 转义在同一行中。
                logger.warning(
                    json_log(
                        "service_agent_invalid_tool_json",
                        service_id=self._definition.service_id,
                        request_id=request.request_id,
                        round=round_number,
                        can_repair=can_repair,
                        fingerprint=fingerprint,
                        semantic_signature=semantic_signature.model_dump(mode="json"),
                        consecutive_same_error_count=(
                            consecutive_repair_counts["protocol"]
                        ),
                        # 该字段记录 Runtime 准备给模型的安全反馈。若本轮已经耗尽预算，
                        # ``feedback_sent`` 为 false，反馈只用于说明为何停止，不会再发给模型。
                        model_repair_feedback=model_repair_feedback.model_dump(
                            mode="json",
                            exclude_none=True,
                        ),
                        feedback_sent=(
                            can_repair
                            and tool_call_count <= self._definition.agent.max_tool_calls
                        ),
                        service_request=request.model_dump(mode="python"),
                        model_messages=[
                            message.model_dump(mode="python") for message in messages
                        ],
                        model_response=ai_message.model_dump(mode="python"),
                        invalid_tool_calls=diagnostics,
                        tool_schemas=tools,
                    )
                )
                if (
                    not can_repair
                    or tool_call_count > self._definition.agent.max_tool_calls
                ):
                    return self._protocol_failure(
                        usage=total_usage(),
                        reason_code="invalid_tool_calls_stalled_or_exhausted",
                        last_result=last_result,
                        request_has_prior_execution=request_has_prior_execution,
                    )
                messages.append(_protocol_repair_message(model_repair_feedback))
                continue

            tool_calls = list(ai_message.tool_calls)
            if len(tool_calls) != 1:
                tool_call_count += max(1, len(tool_calls))
                error_code = (
                    "text_without_control_tool"
                    if not tool_calls
                    else "multiple_tool_calls"
                )
                tool_names = tuple(
                    sorted(
                        (
                            str(item.get("name") or "")
                            if str(item.get("name") or "") in tool_parameters_by_name
                            else _UNKNOWN_TOOL_NAME_MARKER
                        )
                        for item in tool_calls
                    )
                )
                safe_feedback = _ProtocolRepairFeedback(
                    code=error_code,
                    tool_names=tool_names,
                    required_action="select_exactly_one_tool",
                    instruction=(
                        "本轮必须选择且只能选择一个已绑定 Tool。普通文字不是完成结论；"
                        "请重新生成一个 Capability Tool、service_request_user_input、"
                        "service_resolve_interaction、service_finish 或 service_no_action。"
                    ),
                )
                can_repair, fingerprint = consume_repair(
                    "protocol",
                    _repair_semantic_signature(
                        code=safe_feedback.code,
                        tool_names=safe_feedback.tool_names,
                        required_action=safe_feedback.required_action,
                    ),
                )
                model_repair_feedback = protocol_repair_feedback(safe_feedback)
                log_tool_rejection(
                    event="service_agent_protocol_repair",
                    round_number=round_number,
                    ai_message=ai_message,
                    tool_name=None,
                    tool_call_id=None,
                    raw_tool_call=tool_calls,
                    raw_arguments=None,
                    repair_payload={
                        **model_repair_feedback.model_dump(
                            mode="json",
                            exclude_none=True,
                        ),
                        "prior_execution": request_has_prior_execution,
                        "tool_call_count": len(tool_calls),
                        "text_length": _message_text_length(ai_message),
                        "fingerprint": fingerprint,
                    },
                )
                if (
                    not can_repair
                    or tool_call_count > self._definition.agent.max_tool_calls
                ):
                    return self._protocol_failure(
                        usage=total_usage(),
                        reason_code=f"{error_code}_stalled_or_exhausted",
                        last_result=last_result,
                        request_has_prior_execution=request_has_prior_execution,
                    )
                messages.append(_protocol_repair_message(model_repair_feedback))
                continue

            tool_call_count += 1
            if tool_call_count > self._definition.agent.max_tool_calls:
                log_tool_rejection(
                    event="service_agent_max_tool_calls_exceeded",
                    round_number=round_number,
                    ai_message=ai_message,
                    tool_name=str(tool_calls[0].get("name") or "") or None,
                    tool_call_id=str(tool_calls[0].get("id") or "") or None,
                    raw_tool_call=tool_calls[0],
                    raw_arguments=tool_calls[0].get("args"),
                    repair_payload={
                        "code": "max_tool_calls_exceeded",
                        "maximum_tool_calls": (self._definition.agent.max_tool_calls),
                        "actual_tool_calls": tool_call_count,
                        "retryable": False,
                    },
                )
                return self._protocol_failure(
                    usage=total_usage(),
                    reason_code="max_tool_calls_exceeded",
                    last_result=last_result,
                    request_has_prior_execution=request_has_prior_execution,
                )

            call = tool_calls[0]
            tool_name = str(call.get("name") or "")
            tool_call_id = str(call.get("id") or "")
            if not tool_call_id:
                safe_tool_name = (
                    tool_name if tool_name in tool_parameters_by_name else None
                )
                safe_feedback = _ProtocolRepairFeedback(
                    code="missing_tool_call_id",
                    tool_names=(safe_tool_name,) if safe_tool_name is not None else (),
                    required_action="regenerate_tool_call_with_id",
                    instruction=(
                        "不要回放这个缺少 ID 的 Tool Call。请重新生成一个 Tool Call；"
                        "Provider 必须为它提供可供 ToolMessage 对账的唯一 id。"
                    ),
                )
                can_repair, _ = consume_repair(
                    "protocol",
                    _repair_semantic_signature(
                        code=safe_feedback.code,
                        tool_names=safe_feedback.tool_names,
                        required_action=safe_feedback.required_action,
                    ),
                )
                model_repair_feedback = protocol_repair_feedback(safe_feedback)
                log_tool_rejection(
                    event="service_agent_missing_tool_call_id",
                    round_number=round_number,
                    ai_message=ai_message,
                    tool_name=tool_name or None,
                    tool_call_id=None,
                    raw_tool_call=call,
                    raw_arguments=call.get("args"),
                    repair_payload=model_repair_feedback.model_dump(
                        mode="json",
                        exclude_none=True,
                    ),
                )
                if not can_repair:
                    return self._protocol_failure(
                        usage=total_usage(),
                        reason_code="missing_tool_call_id_stalled_or_exhausted",
                        last_result=last_result,
                        request_has_prior_execution=request_has_prior_execution,
                    )
                messages.append(_protocol_repair_message(model_repair_feedback))
                continue

            try:
                raw_arguments = _parse_tool_arguments(call.get("args"))
            except ServiceAgentProtocolError as exc:
                payload = {
                    "code": "tool_arguments_not_json_object",
                    "tool": tool_name,
                    "rejected_arguments": call.get("args"),
                    "expected_shape": tool_parameters_by_name.get(tool_name),
                    "instruction": (
                        "Tool arguments 根必须是一个完整 JSON object；"
                        "请不要复制本次值，按当前 Tool Schema 从根重建。"
                    ),
                }
                can_repair, _ = consume_repair(
                    "protocol",
                    _repair_semantic_signature(
                        code="tool_arguments_not_json_object",
                        tool_names=(tool_name,),
                        required_action="regenerate_json_object",
                    ),
                )
                model_repair_payload = repair_feedback("protocol", payload)
                log_tool_rejection(
                    event="service_agent_tool_arguments_not_json_object",
                    round_number=round_number,
                    ai_message=ai_message,
                    tool_name=tool_name or None,
                    tool_call_id=tool_call_id,
                    raw_tool_call=call,
                    raw_arguments=call.get("args"),
                    repair_payload=model_repair_payload,
                    exception=exc,
                )
                if not can_repair:
                    return self._protocol_failure(
                        usage=total_usage(),
                        reason_code="tool_argument_protocol_stalled_or_exhausted",
                        last_result=last_result,
                        request_has_prior_execution=request_has_prior_execution,
                    )
                messages.extend(
                    [
                        ai_message,
                        _repair_tool_message(
                            model_repair_payload,
                            tool_call_id=tool_call_id,
                            name=tool_name or "unknown_service_tool",
                        ),
                    ]
                )
                continue

            if tool_name == _REQUEST_INPUT_TOOL_NAME:
                try:
                    input_request = ServiceAgentInputRequest.model_validate(
                        raw_arguments
                    )
                except ValidationError as exc:
                    payload = _safe_validation_payload(
                        exc,
                        tool_schema=tool_parameters_by_name[tool_name],
                        rejected_arguments=raw_arguments,
                    )
                    can_repair, _ = consume_repair(
                        "protocol",
                        _validation_repair_signature(
                            payload,
                            tool_name=tool_name,
                        ),
                    )
                    model_repair_payload = repair_feedback("protocol", payload)
                    log_tool_rejection(
                        event="service_agent_request_input_validation_rejected",
                        round_number=round_number,
                        ai_message=ai_message,
                        tool_name=tool_name,
                        tool_call_id=tool_call_id,
                        raw_tool_call=call,
                        raw_arguments=raw_arguments,
                        repair_payload=model_repair_payload,
                        exception=exc,
                    )
                    if not can_repair:
                        return self._protocol_failure(
                            usage=total_usage(),
                            reason_code="request_input_protocol_stalled_or_exhausted",
                            last_result=last_result,
                            request_has_prior_execution=request_has_prior_execution,
                        )
                    messages.extend(
                        [
                            ai_message,
                            _repair_tool_message(
                                model_repair_payload,
                                tool_call_id=tool_call_id,
                                name=tool_name,
                            ),
                        ]
                    )
                    continue
                response = await request_input(
                    input_request,
                    last_result.response if last_result is not None else None,
                    tool_call_id,
                    usage,
                )
                return ServiceAgentInteractionRequiredOutcome(
                    response=response,
                    source=ServiceAgentOutcomeSource.MODEL_CONTROL_TOOL,
                    usage=total_usage(),
                )

            if tool_name == _FINISH_TOOL_NAME:
                try:
                    finish = ServiceAgentFinishRequest.model_validate(raw_arguments)
                except ValidationError as exc:
                    payload = _safe_validation_payload(
                        exc,
                        tool_schema=tool_parameters_by_name[tool_name],
                        rejected_arguments=raw_arguments,
                    )
                    can_repair, _ = consume_repair(
                        "protocol",
                        _validation_repair_signature(
                            payload,
                            tool_name=tool_name,
                        ),
                    )
                    model_repair_payload = repair_feedback("protocol", payload)
                    log_tool_rejection(
                        event="service_agent_finish_validation_rejected",
                        round_number=round_number,
                        ai_message=ai_message,
                        tool_name=tool_name,
                        tool_call_id=tool_call_id,
                        raw_tool_call=call,
                        raw_arguments=raw_arguments,
                        repair_payload=model_repair_payload,
                        exception=exc,
                    )
                    if not can_repair:
                        return self._protocol_failure(
                            usage=total_usage(),
                            reason_code="finish_protocol_stalled_or_exhausted",
                            last_result=last_result,
                            request_has_prior_execution=request_has_prior_execution,
                        )
                    messages.extend(
                        [
                            ai_message,
                            _repair_tool_message(
                                model_repair_payload,
                                tool_call_id=tool_call_id,
                                name=tool_name,
                            ),
                        ]
                    )
                    continue
                if (
                    last_result is None
                    or finish.source_tool_call_id
                    != last_result.response.evidence.tool_call_id
                ):
                    payload = {
                        "error_kind": "service_finish_reference",
                        "execution_started": False,
                        "retryable": True,
                        "required_source_tool_call_id": (
                            last_result.response.evidence.tool_call_id
                            if last_result is not None
                            else None
                        ),
                    }
                    can_repair, _ = consume_repair(
                        "protocol",
                        _validation_repair_signature(
                            payload,
                            tool_name=tool_name,
                        ),
                    )
                    model_repair_payload = repair_feedback("protocol", payload)
                    log_tool_rejection(
                        event="service_agent_finish_reference_rejected",
                        round_number=round_number,
                        ai_message=ai_message,
                        tool_name=tool_name,
                        tool_call_id=tool_call_id,
                        raw_tool_call=call,
                        raw_arguments=raw_arguments,
                        repair_payload=model_repair_payload,
                    )
                    if not can_repair:
                        return self._protocol_failure(
                            usage=total_usage(),
                            reason_code="finish_reference_stalled_or_exhausted",
                            last_result=last_result,
                            request_has_prior_execution=request_has_prior_execution,
                        )
                    messages.extend(
                        [
                            ai_message,
                            _repair_tool_message(
                                model_repair_payload,
                                tool_call_id=tool_call_id,
                                name=tool_name,
                            ),
                        ]
                    )
                    continue
                # finish.completion_reason 仅用于后续路由审计；它不能替换
                # response.message 或 data。
                return ServiceAgentExecutedOutcome(
                    response=last_result.response,
                    usage=total_usage(),
                    completion_tool_call_id=tool_call_id,
                    completion_reason=finish.completion_reason,
                )

            if tool_name == _NO_ACTION_TOOL_NAME:
                try:
                    no_action = ServiceAgentNoActionRequest.model_validate(
                        raw_arguments
                    )
                except ValidationError as exc:
                    payload = _safe_validation_payload(
                        exc,
                        tool_schema=tool_parameters_by_name[tool_name],
                        rejected_arguments=raw_arguments,
                    )
                    can_repair, _ = consume_repair(
                        "protocol",
                        _validation_repair_signature(
                            payload,
                            tool_name=tool_name,
                        ),
                    )
                    model_repair_payload = repair_feedback("protocol", payload)
                    log_tool_rejection(
                        event="service_agent_no_action_validation_rejected",
                        round_number=round_number,
                        ai_message=ai_message,
                        tool_name=tool_name,
                        tool_call_id=tool_call_id,
                        raw_tool_call=call,
                        raw_arguments=raw_arguments,
                        repair_payload=model_repair_payload,
                        exception=exc,
                    )
                    if not can_repair:
                        return self._protocol_failure(
                            usage=total_usage(),
                            reason_code="no_action_protocol_stalled_or_exhausted",
                            last_result=last_result,
                            request_has_prior_execution=request_has_prior_execution,
                        )
                    messages.extend(
                        [
                            ai_message,
                            _repair_tool_message(
                                model_repair_payload,
                                tool_call_id=tool_call_id,
                                name=tool_name,
                            ),
                        ]
                    )
                    continue
                if request_has_prior_execution or last_result is not None:
                    payload = {
                        "error_kind": "no_action_after_execution",
                        "execution_started": False,
                        "retryable": True,
                        "instruction": (
                            "本次请求已有真实操作；请继续所需 Capability，或用 service_finish "
                            "引用最后一个真实成功结果。"
                        ),
                    }
                    can_repair, _ = consume_repair(
                        "protocol",
                        _repair_semantic_signature(
                            code="no_action_after_execution",
                            tool_names=(tool_name,),
                            required_action="finish_or_continue_capability",
                        ),
                    )
                    model_repair_payload = repair_feedback("protocol", payload)
                    log_tool_rejection(
                        event="service_agent_no_action_after_execution_rejected",
                        round_number=round_number,
                        ai_message=ai_message,
                        tool_name=tool_name,
                        tool_call_id=tool_call_id,
                        raw_tool_call=call,
                        raw_arguments=raw_arguments,
                        repair_payload=model_repair_payload,
                    )
                    if not can_repair:
                        return self._protocol_failure(
                            usage=total_usage(),
                            reason_code="no_action_after_execution_stalled_or_exhausted",
                            last_result=last_result,
                            request_has_prior_execution=True,
                        )
                    messages.extend(
                        [
                            ai_message,
                            _repair_tool_message(
                                model_repair_payload,
                                tool_call_id=tool_call_id,
                                name=tool_name,
                            ),
                        ]
                    )
                    continue
                return ServiceAgentNoActionOutcome(
                    response=ServiceNoActionResponse(
                        service_id=self._definition.service_id,
                        execution_performed=False,
                        reason_code=no_action.reason_code.value,
                        message=_no_action_message(no_action.reason_code),
                    ),
                    source=ServiceAgentOutcomeSource.MODEL_CONTROL_TOOL,
                    usage=total_usage(),
                    control_tool_call_id=tool_call_id,
                    control_reason=no_action.no_action_reason,
                )

            if tool_name == _RESOLVE_INTERACTION_TOOL_NAME:
                try:
                    resolution = ServiceAgentInteractionResolution.model_validate(
                        raw_arguments
                    )
                except ValidationError as exc:
                    payload = _safe_validation_payload(
                        exc,
                        tool_schema=tool_parameters_by_name[tool_name],
                        rejected_arguments=raw_arguments,
                    )
                    can_repair, _ = consume_repair(
                        "input",
                        _validation_repair_signature(
                            payload,
                            tool_name=tool_name,
                        ),
                    )
                    model_repair_payload = repair_feedback("input", payload)
                    log_tool_rejection(
                        event="service_agent_interaction_resolution_validation_rejected",
                        round_number=round_number,
                        ai_message=ai_message,
                        tool_name=tool_name,
                        tool_call_id=tool_call_id,
                        raw_tool_call=call,
                        raw_arguments=raw_arguments,
                        repair_payload=model_repair_payload,
                        exception=exc,
                    )
                    if not can_repair:
                        return self._protocol_failure(
                            usage=total_usage(),
                            reason_code="interaction_input_stalled_or_exhausted",
                            last_result=last_result,
                            request_has_prior_execution=request_has_prior_execution,
                        )
                    messages.extend(
                        [
                            ai_message,
                            _repair_tool_message(
                                model_repair_payload,
                                tool_call_id=tool_call_id,
                                name=tool_name,
                            ),
                        ]
                    )
                    continue
                try:
                    dispatch = await resolve_interaction(
                        resolution.interaction_id,
                        resolution.response,
                        resolution.resolution_reason,
                        tool_call_id,
                        usage,
                    )
                except Exception as exc:  # Runtime 违反 Dispatch 协议时按未知状态收口。
                    logger.error(
                        json_log(
                            "service_interaction_callback_failed",
                            service_id=self._definition.service_id,
                            request_id=request.request_id,
                            tool_call_id=tool_call_id,
                            execution_started=True,
                            service_request=request.model_dump(mode="python"),
                            model_messages=[
                                message.model_dump(mode="python")
                                for message in messages
                            ],
                            model_response=ai_message.model_dump(mode="python"),
                            raw_tool_call=call,
                            raw_tool_arguments=raw_arguments,
                            tool_schema=tool_parameters_by_name[tool_name],
                            exception=exception_diagnostic(exc),
                        )
                    )
                    return self._protocol_failure(
                        usage=total_usage(),
                        reason_code="interaction_callback_failed",
                        last_result=last_result,
                        request_has_prior_execution=True,
                        execution_started=True,
                        phase=ServiceExecutionPhase.SERVICE_STATE_COMMIT,
                        error_kind=ServiceErrorKind.INTERNAL_ERROR,
                    )
                if isinstance(dispatch, CapabilityRepairRequiredDispatch):
                    kind = dispatch.repair_kind.value
                    can_repair, _ = consume_repair(
                        kind,
                        _repair_semantic_signature(
                            code="runtime_repair_required",
                            tool_names=(tool_name,),
                            runtime_fingerprint=dispatch.fingerprint,
                        ),
                    )
                    repair_dispatch = dispatch.model_dump(mode="json")
                    repair_dispatch["payload"] = repair_feedback(
                        kind,
                        dispatch.payload,
                    )
                    log_tool_rejection(
                        event="service_agent_interaction_resolution_repair_required",
                        round_number=round_number,
                        ai_message=ai_message,
                        tool_name=tool_name,
                        tool_call_id=tool_call_id,
                        raw_tool_call=call,
                        raw_arguments=raw_arguments,
                        repair_payload=repair_dispatch,
                    )
                    if not can_repair:
                        return self._protocol_failure(
                            usage=total_usage(),
                            reason_code=f"{kind}_repair_stalled_or_exhausted",
                            last_result=last_result,
                            request_has_prior_execution=request_has_prior_execution,
                        )
                    messages.extend(
                        [
                            ai_message,
                            _repair_tool_message(
                                repair_dispatch,
                                tool_call_id=tool_call_id,
                                name=tool_name,
                            ),
                        ]
                    )
                    continue
                if isinstance(
                    dispatch, (CapabilityErrorDispatch, CapabilityIncompleteDispatch)
                ):
                    return self._finalize_dispatch(dispatch, usage=total_usage())
                if isinstance(dispatch, CapabilityInteractionRequiredDispatch):
                    return self._finalize_dispatch(dispatch, usage=total_usage())
                # 成功消费服务 Interaction 只是恢复路由上下文，不代表用户的领域请求已经
                # 完成。把受控结果交回下一模型轮，但不允许 service_finish 引用它。同时
                # 必须立刻刷新本地待答投影；否则下一轮仍会看到已解决 Interaction，甚至会
                # 再次选择 ``service_resolve_interaction``。
                request_has_prior_execution = True
                resolved_interaction_id = (
                    dispatch.response.data.get("interaction_id")
                    if isinstance(dispatch, CapabilityNoActionDispatch)
                    and isinstance(dispatch.response.data, dict)
                    else None
                )
                resolved_interaction = next(
                    (
                        item
                        for item in pending_interactions
                        if item.id == resolved_interaction_id
                    ),
                    None,
                )
                if resolved_interaction is None:
                    # Runtime 宣称已解决的 ID 不在当前可信候选中，说明回调和 Agent 快照发生
                    # 了协议漂移。不能猜测要删哪一个待答项，也不能带着陈旧状态继续调用模型。
                    logger.error(
                        json_log(
                            "service_agent_resolved_interaction_state_mismatch",
                            service_id=self._definition.service_id,
                            request_id=request.request_id,
                            tool_call_id=tool_call_id,
                            resolved_interaction_id=resolved_interaction_id,
                            pending_interaction_ids=[
                                item.id for item in pending_interactions
                            ],
                            dispatch=dispatch.model_dump(mode="python"),
                            service_request=request.model_dump(mode="python"),
                            full_service_state=full_service_state_diagnostic(),
                        )
                    )
                    return self._protocol_failure(
                        usage=total_usage(),
                        reason_code="resolved_interaction_state_mismatch",
                        last_result=last_result,
                        request_has_prior_execution=True,
                        execution_started=True,
                        phase=ServiceExecutionPhase.SERVICE_STATE_COMMIT,
                        error_kind=ServiceErrorKind.INTERNAL_ERROR,
                    )
                pending_interactions = tuple(
                    item
                    for item in pending_interactions
                    if item.id != resolved_interaction.id
                )
                resolved_summary = {
                    "interaction_id": resolved_interaction.id,
                    "invocation_id": resolved_interaction.invocation_id,
                    "kind": resolved_interaction.kind.value,
                    "response": resolution.response.model_dump(
                        mode="json", exclude_none=True
                    ),
                    "resolution_reason": resolution.resolution_reason,
                    # context_data 来自持久化 ServiceInteraction，不是模型生成。草稿确认
                    # 会在这里携带 deferred capability 和精确 draft_id/revision，使下一轮
                    # 能选择正确提交动作，而不必从展示文字重新猜参数。
                    "context_data": resolved_interaction.context_data,
                    "status": "resolved",
                }
                resolved_interaction_summaries.append(resolved_summary)
                response_data = resolution.response.model_dump(mode="json")
                if resolved_interaction.kind is ServiceInteractionKind.CONFIRMATION:
                    confirmation_context = {
                        "interaction_id": resolved_interaction.id,
                        "context_data": deepcopy(resolved_interaction.context_data),
                    }
                    approved = response_data == {
                        "kind": "confirmation",
                        "approved": True,
                    }
                    if approved:
                        approved_confirmation_contexts.append(confirmation_context)
                    else:
                        rejected_confirmation_contexts.append(confirmation_context)

                    deferred_capability_id = str(
                        resolved_interaction.context_data.get("capability_id") or ""
                    )
                    deferred_capability_version = str(
                        resolved_interaction.context_data.get("capability_version")
                        or ""
                    )
                    if approved:
                        # 用户批准的是一个精确 deferred Capability，而不是“允许模型随便
                        # 做下一件事”。批准后只绑定该 Capability，避免模型转去 read、更新
                        # 或结束 Tool；真正的 Confirmation ID 仍由后面的参数完全匹配逻辑
                        # 内部注入，模型不能填写。
                        approved_bindings = tuple(
                            item
                            for item in available_capabilities
                            if item.definition.capability_id == deferred_capability_id
                            and item.definition.version == deferred_capability_version
                        )
                        if len(approved_bindings) != 1:
                            logger.error(
                                json_log(
                                    "service_agent_approved_confirmation_target_unavailable",
                                    service_id=self._definition.service_id,
                                    request_id=request.request_id,
                                    interaction=resolved_interaction.model_dump(
                                        mode="python"
                                    ),
                                    available_capabilities=[
                                        item.definition.key
                                        for item in available_capabilities
                                    ],
                                    reason_code=(
                                        "approved_deferred_capability_not_uniquely_available"
                                    ),
                                    execution_started=True,
                                )
                            )
                            return self._protocol_failure(
                                usage=total_usage(),
                                reason_code=(
                                    "approved_deferred_capability_not_uniquely_available"
                                ),
                                last_result=last_result,
                                request_has_prior_execution=True,
                                execution_started=True,
                                phase=ServiceExecutionPhase.SERVICE_STATE_COMMIT,
                                error_kind=ServiceErrorKind.INTERNAL_ERROR,
                            )
                        target_binding = approved_bindings[0]
                        install_tool_set(
                            [capability_tool_schemas[target_binding.definition.key]],
                            gate_state={
                                "mode": "approved_confirmation_target_required",
                                "interaction_id": resolved_interaction.id,
                                "interaction_kind": resolved_interaction.kind.value,
                                "invocation_id": resolved_interaction.invocation_id,
                                "required_capability_id": deferred_capability_id,
                                "required_capability_version": (
                                    deferred_capability_version
                                ),
                            },
                        )
                    else:
                        # 拒绝只终结旧 revision 的授权，不代表用户请求已经完成。下一轮恢复
                        # 普通领域路由，但必须删除旧 deferred Capability；否则模型仍可能把
                        # 已拒绝的 commit/delete 当成可执行目标。
                        eligible_bindings = tuple(
                            item
                            for item in available_capabilities
                            if not (
                                item.definition.capability_id == deferred_capability_id
                                and item.definition.version
                                == deferred_capability_version
                            )
                        )
                        install_tool_set(
                            normal_tool_set(
                                eligible_bindings,
                                remaining_interactions=pending_interactions,
                            ),
                            gate_state={
                                "mode": "rejected_confirmation_reprocess_request",
                                "interaction_id": resolved_interaction.id,
                                "interaction_kind": resolved_interaction.kind.value,
                                "invocation_id": resolved_interaction.invocation_id,
                                "forbidden_capability_id": deferred_capability_id,
                                "forbidden_capability_version": (
                                    deferred_capability_version
                                ),
                            },
                        )
                else:
                    # Input/Selection 已经成功落盘后，用户原话与结构化答案会通过下面的
                    # ToolMessage/SystemMessage 进入下一轮；此时才恢复普通 Capability。
                    install_tool_set(
                        normal_tool_set(
                            available_capabilities,
                            remaining_interactions=pending_interactions,
                        ),
                        gate_state={
                            "mode": "interaction_resolved_normal_routing",
                            "interaction_id": resolved_interaction.id,
                            "interaction_kind": resolved_interaction.kind.value,
                            "invocation_id": resolved_interaction.invocation_id,
                        },
                    )
                messages.extend(
                    [
                        ai_message,
                        ToolMessage(
                            content=json.dumps(
                                dispatch.model_dump(mode="json"),
                                ensure_ascii=False,
                                separators=(",", ":"),
                            ),
                            tool_call_id=tool_call_id,
                            name=tool_name,
                        ),
                        SystemMessage(
                            content=json.dumps(
                                {
                                    "runtime_state_update": (
                                        "service_interaction_resolved"
                                    ),
                                    "instruction": (
                                        "该 Interaction 已成功落盘并失效，不得再次回答。"
                                        "请根据用户原始请求、刚才的结构化回答和当前剩余"
                                        "待答项重新选择下一步。"
                                    ),
                                    "resolved_interaction": resolved_summary,
                                    "remaining_pending_interactions": [
                                        {
                                            "interaction_id": item.id,
                                            "invocation_id": item.invocation_id,
                                            "kind": item.kind.value,
                                        }
                                        for item in pending_interactions
                                    ],
                                    "currently_bound_tool_names": [
                                        item["tool_name"] for item in candidate_tools
                                    ],
                                },
                                ensure_ascii=False,
                                separators=(",", ":"),
                            )
                        ),
                    ]
                )
                logger.info(
                    json_log(
                        "service_agent_interaction_state_refreshed",
                        service_id=self._definition.service_id,
                        request_id=request.request_id,
                        resolved_interaction=resolved_summary,
                        remaining_pending_interaction_ids=[
                            item.id for item in pending_interactions
                        ],
                        resolve_tool_bound=any(
                            item["tool_name"] == _RESOLVE_INTERACTION_TOOL_NAME
                            for item in candidate_tools
                        ),
                        currently_bound_tool_names=[
                            item["tool_name"] for item in candidate_tools
                        ],
                    )
                )
                continue

            binding = bindings_by_tool.get(tool_name)
            if binding is None:
                payload = {
                    "code": "unknown_or_unavailable_tool",
                    "tool": tool_name,
                    "available_tools": sorted(tool_parameters_by_name),
                    "instruction": (
                        "请只选择 available_tools 中的一个真实 Tool，并根据它的"
                        " Schema 重建完整参数。"
                    ),
                }
                can_repair, _ = consume_repair(
                    "protocol",
                    _repair_semantic_signature(
                        code="unknown_or_unavailable_tool",
                        tool_names=(_UNKNOWN_TOOL_NAME_MARKER,),
                        required_action="select_available_tool",
                    ),
                )
                model_repair_payload = repair_feedback("protocol", payload)
                log_tool_rejection(
                    event="service_agent_unknown_or_unavailable_tool_rejected",
                    round_number=round_number,
                    ai_message=ai_message,
                    tool_name=tool_name or None,
                    tool_call_id=tool_call_id,
                    raw_tool_call=call,
                    raw_arguments=raw_arguments,
                    repair_payload=model_repair_payload,
                )
                if not can_repair:
                    return self._protocol_failure(
                        usage=total_usage(),
                        reason_code="unknown_tool_stalled_or_exhausted",
                        last_result=last_result,
                        request_has_prior_execution=request_has_prior_execution,
                    )
                messages.extend(
                    [
                        ai_message,
                        _repair_tool_message(
                            model_repair_payload,
                            tool_call_id=tool_call_id,
                            name=tool_name or "unknown_service_tool",
                        ),
                    ]
                )
                continue

            forbidden_targets: set[str] = set()
            try:
                if not binding.definition.model_selects_target:
                    forbidden_targets = {
                        "invocation_id",
                        "run_id",
                        "confirmation_interaction_id",
                        "start_new_invocation",
                    }.intersection(raw_arguments)
                    if forbidden_targets:
                        raise ValueError(
                            "target fields are controlled by target_policy: "
                            + ", ".join(sorted(forbidden_targets))
                        )
                envelope = _CapabilityToolEnvelope.model_validate(raw_arguments)
                controlled_confirmation_id: str | None = None
                normalized_for_confirmation: dict[str, Any] | None = None
                if approved_confirmation_contexts:
                    try:
                        if binding.has_model_input_adapter:
                            model_input_model = binding.model_input_model
                            model_input_adapter = binding.model_input_adapter
                            if model_input_model is None or model_input_adapter is None:
                                raise RuntimeError(
                                    "incomplete model input adapter binding"
                                )
                            validated_model_input = model_input_model.model_validate(
                                envelope.capability_input
                            )
                            selected_snapshot = next(
                                (
                                    item
                                    for item in invocations
                                    if (
                                        request.requested_invocation_id is not None
                                        and item.id == request.requested_invocation_id
                                    )
                                    or (
                                        request.requested_invocation_id is None
                                        and focus is not None
                                        and item.id == focus.invocation_id
                                    )
                                ),
                                None,
                            )
                            conversion = model_input_adapter(
                                ServiceCapabilityModelInputContext(
                                    service_definition=self._definition,
                                    definition=binding.definition,
                                    request=request,
                                    focus=focus,
                                    invocations=invocations,
                                    recent_runs=recent_runs,
                                    pending_interactions=pending_interactions,
                                    selected_invocation=selected_snapshot,
                                    model_input=validated_model_input,
                                )
                            )
                            if not isinstance(
                                conversion,
                                ServiceCapabilityModelInputConversion,
                            ):
                                raise TypeError(
                                    "model input adapter must return "
                                    "ServiceCapabilityModelInputConversion"
                                )
                            confirmation_arguments = conversion.capability_input
                        else:
                            confirmation_arguments = envelope.capability_input
                        normalized_for_confirmation = (
                            binding.definition.input_model.model_validate(
                                confirmation_arguments
                            ).model_dump(mode="json")
                        )
                    except Exception:
                        # 完整业务错误必须继续交给 Runtime 创建 Attempt 并生成统一修正反馈；
                        # 此处只做批准绑定探测，不能抢先改变既有错误分流。转换器仍会在
                        # Runtime 的 Attempt 内再次执行，并在那里记录完整失败现场。
                        normalized_for_confirmation = None
                if normalized_for_confirmation is not None:
                    for approved in reversed(approved_confirmation_contexts):
                        context_data = approved["context_data"]
                        if (
                            context_data.get("capability_id")
                            == binding.definition.capability_id
                            and context_data.get("capability_version")
                            == binding.definition.version
                            and context_data.get("arguments")
                            == normalized_for_confirmation
                        ):
                            controlled_confirmation_id = str(approved["interaction_id"])
                            break
                service_call = ServiceCapabilityToolCall(
                    invocation_id=envelope.invocation_id,
                    run_id=envelope.run_id,
                    confirmation_interaction_id=(
                        controlled_confirmation_id
                        or envelope.confirmation_interaction_id
                    ),
                    start_new_invocation=envelope.start_new_invocation,
                    # 这里只校验公共 Tool 外壳。嵌套业务参数由 Runtime 在先创建
                    # ServiceCapabilityAttempt 后使用唯一 input_model 校验；这样字段错误
                    # 才有准确 phase 和 Attempt 审计，也不会在 ServiceAgent 内绕开统一分流。
                    arguments=envelope.capability_input,
                    reason=envelope.selection_reason,
                )
            except ValidationError as exc:
                payload = _safe_validation_payload(
                    exc,
                    tool_schema=tool_parameters_by_name[tool_name],
                    rejected_arguments=raw_arguments,
                )
                can_repair, _ = consume_repair(
                    "input",
                    _validation_repair_signature(
                        payload,
                        tool_name=tool_name,
                    ),
                )
                model_repair_payload = repair_feedback("input", payload)
                # 公共外壳校验发生在 Runtime 创建 Attempt 之前，必须由 ServiceAgent 自己
                # 留下完整现场。这里不裁剪用户原话、模型消息、AIMessage、原始参数或异常；
                # 部署方应按业务日志的敏感级别限制访问和保存时长。
                log_tool_rejection(
                    event="service_agent_capability_envelope_validation_rejected",
                    round_number=round_number,
                    ai_message=ai_message,
                    tool_name=tool_name,
                    tool_call_id=tool_call_id,
                    raw_tool_call=call,
                    raw_arguments=raw_arguments,
                    repair_payload={
                        **model_repair_payload,
                        "capability_id": binding.definition.capability_id,
                        "can_repair": can_repair,
                        "consecutive_same_error_count": (
                            consecutive_repair_counts["input"]
                        ),
                    },
                    exception=exc,
                )
                if not can_repair:
                    return self._protocol_failure(
                        usage=total_usage(),
                        reason_code="capability_input_stalled_or_exhausted",
                        last_result=last_result,
                        request_has_prior_execution=request_has_prior_execution,
                    )
                messages.extend(
                    [
                        ai_message,
                        _repair_tool_message(
                            model_repair_payload,
                            tool_call_id=tool_call_id,
                            name=tool_name,
                        ),
                    ]
                )
                continue
            except ValueError as exc:
                payload = {
                    "error_kind": "capability_target_fields",
                    "phase": "input_validation",
                    "execution_started": False,
                    "retryable": True,
                    "forbidden_fields": sorted(forbidden_targets),
                    "instruction": (
                        "完整删除 forbidden_fields 列出的字段；实例、Run 和 "
                        "Interaction 由 target_policy 根据最新持久化状态绑定。"
                    ),
                }
                can_repair, _ = consume_repair(
                    "input",
                    _repair_semantic_signature(
                        code="capability_target_fields",
                        tool_names=(tool_name,),
                        stable_paths=sorted(forbidden_targets),
                        required_action="delete",
                    ),
                )
                model_repair_payload = repair_feedback("input", payload)
                log_tool_rejection(
                    event="service_agent_controlled_target_fields_rejected",
                    round_number=round_number,
                    ai_message=ai_message,
                    tool_name=tool_name,
                    tool_call_id=tool_call_id,
                    raw_tool_call=call,
                    raw_arguments=raw_arguments,
                    repair_payload=model_repair_payload,
                    exception=exc,
                )
                if not can_repair:
                    return self._protocol_failure(
                        usage=total_usage(),
                        reason_code="controlled_target_fields_stalled_or_exhausted",
                        last_result=last_result,
                        request_has_prior_execution=request_has_prior_execution,
                    )
                messages.extend(
                    [
                        ai_message,
                        _repair_tool_message(
                            model_repair_payload,
                            tool_call_id=tool_call_id,
                            name=tool_name,
                        ),
                    ]
                )
                continue

            try:
                dispatch = await invoke_capability(
                    binding,
                    service_call,
                    tool_call_id,
                    usage,
                    repair_counts["target"],
                )
            except Exception as exc:  # Runtime 应转换异常；漏网时按执行结果未知处理。
                logger.error(
                    json_log(
                        "capability_callback_failed_outside_dispatch_protocol",
                        service_id=self._definition.service_id,
                        request_id=request.request_id,
                        capability_id=binding.definition.capability_id,
                        tool_call_id=tool_call_id,
                        execution_started=True,
                        service_request=request.model_dump(mode="python"),
                        model_messages=[
                            message.model_dump(mode="python") for message in messages
                        ],
                        model_response=ai_message.model_dump(mode="python"),
                        raw_tool_call=call,
                        raw_tool_arguments=raw_arguments,
                        tool_schema=tool_parameters_by_name[tool_name],
                        exception=exception_diagnostic(exc),
                    )
                )
                return self._protocol_failure(
                    usage=total_usage(),
                    reason_code="capability_callback_failed",
                    last_result=last_result,
                    request_has_prior_execution=True,
                    execution_started=True,
                    phase=ServiceExecutionPhase.HANDLER_EXECUTION,
                    error_kind=ServiceErrorKind.INTERNAL_ERROR,
                )

            if isinstance(dispatch, CapabilityRepairRequiredDispatch):
                repair_kind = dispatch.repair_kind.value
                can_repair, fingerprint = consume_repair(
                    repair_kind,
                    _repair_semantic_signature(
                        code="runtime_repair_required",
                        tool_names=(tool_name,),
                        runtime_fingerprint=dispatch.fingerprint,
                    ),
                )
                model_repair_payload = repair_feedback(
                    repair_kind,
                    dispatch.payload,
                )
                # Runtime 已经把原始 Pydantic 错误和被拒绝的 arguments 放入 payload。这里按
                # 用户要求完整打印 request、模型消息历史、AIMessage、当前 Tool arguments 和
                # 修正 payload，使开发者可以把模型输入、第一次生成、校验结论和下一轮修正
                # 串在同一条日志中核对。
                logger.warning(
                    json_log(
                        "service_agent_capability_repair",
                        service_id=self._definition.service_id,
                        request_id=request.request_id,
                        capability_id=binding.definition.capability_id,
                        tool_call_id=tool_call_id,
                        kind=repair_kind,
                        repair_round=repair_counts[repair_kind],
                        consecutive_same_error_count=(
                            consecutive_repair_counts[repair_kind]
                        ),
                        can_repair=can_repair,
                        attempt_id=dispatch.payload.get("attempt_id"),
                        fingerprint=fingerprint,
                        execution_started=False,
                        request_has_prior_execution=request_has_prior_execution,
                        service_request=request.model_dump(mode="python"),
                        model_messages=[
                            message.model_dump(mode="python") for message in messages
                        ],
                        model_response=ai_message.model_dump(mode="python"),
                        raw_tool_call=call,
                        raw_tool_arguments=raw_arguments,
                        tool_schema=tool_parameters_by_name[tool_name],
                        all_bound_tool_schemas=tools,
                        repair_payload=model_repair_payload,
                    )
                )
                if not can_repair:
                    if dispatch.repair_kind is ServiceRepairKind.TARGET:
                        repair = dispatch.payload.get("repair")
                        fallback = (
                            repair.get("fallback") if isinstance(repair, dict) else None
                        )
                        if (
                            isinstance(fallback, dict)
                            and fallback.get("kind") == "input"
                        ):
                            response = await request_input(
                                ServiceAgentInputRequest(
                                    prompt=str(fallback["prompt"]),
                                    request_reason=(
                                        "TargetPolicy 的有界修正已经耗尽，需要用户补充："
                                        + ",".join(
                                            str(item)
                                            for item in fallback.get(
                                                "required_fields", ()
                                            )
                                        )
                                    ),
                                ),
                                last_result.response
                                if last_result is not None
                                else None,
                                tool_call_id,
                                usage,
                            )
                            return ServiceAgentInteractionRequiredOutcome(
                                response=response,
                                source=ServiceAgentOutcomeSource.TARGET_POLICY,
                                usage=total_usage(),
                            )
                        if (
                            isinstance(fallback, dict)
                            and fallback.get("kind") == "rejected"
                        ):
                            error = ServiceErrorEnvelope(
                                error_kind=ServiceErrorKind.TARGET_REJECTED,
                                phase=ServiceExecutionPhase.TARGET_RESOLUTION,
                                message=str(fallback["public_message"]),
                                execution_started=False,
                                retryable=False,
                                reason_code="target_repair_exhausted",
                            )
                            return ServiceAgentErrorOutcome(
                                response=ServiceErrorResponse(
                                    service_id=self._definition.service_id,
                                    message=error.message,
                                    error=error,
                                ),
                                usage=total_usage(),
                            )
                    return self._protocol_failure(
                        usage=total_usage(),
                        reason_code=f"{repair_kind}_repair_stalled_or_exhausted",
                        last_result=last_result,
                        request_has_prior_execution=request_has_prior_execution,
                    )
                repair_dispatch = dispatch.model_dump(mode="json")
                repair_dispatch["payload"] = model_repair_payload
                messages.extend(
                    [
                        ai_message,
                        _repair_tool_message(
                            repair_dispatch,
                            tool_call_id=tool_call_id,
                            name=tool_name,
                        ),
                    ]
                )
                continue

            if isinstance(dispatch, CapabilityExecutedDispatch):
                request_has_prior_execution = True
                last_result = dispatch
                if (
                    binding.definition.completion_policy
                    is CapabilityCompletionPolicy.RETURN_IMMEDIATELY
                ):
                    return self._finalize_dispatch(dispatch, usage=total_usage())
                messages.extend(
                    [
                        ai_message,
                        ToolMessage(
                            content=json.dumps(
                                dispatch.model_dump(mode="json"),
                                ensure_ascii=False,
                                separators=(",", ":"),
                            ),
                            tool_call_id=tool_call_id,
                            name=tool_name,
                        ),
                    ]
                )
                continue

            # Interaction、NoAction、Error 和 Incomplete 都是 Runtime 已经归约好的最终结论。
            # 继续调用模型只会让它覆盖真实状态或重复执行业务操作。
            return self._finalize_dispatch(dispatch, usage=total_usage())

        logger.warning(
            json_log(
                "service_agent_max_model_rounds_exceeded",
                service_id=self._definition.service_id,
                request_id=request.request_id,
                maximum_model_rounds=self._definition.agent.max_model_rounds,
                execution_started=request_has_prior_execution,
                service_request=request.model_dump(mode="python"),
                model_messages=[
                    message.model_dump(mode="python") for message in messages
                ],
                last_model_response=ai_message.model_dump(mode="python"),
                tool_schemas=tools,
                last_result=(
                    last_result.response.model_dump(mode="python")
                    if last_result is not None
                    else None
                ),
                repair_counts=repair_counts,
                consecutive_repair_counts=consecutive_repair_counts,
            )
        )
        return self._protocol_failure(
            usage=total_usage(),
            reason_code="max_model_rounds_exceeded",
            last_result=last_result,
            request_has_prior_execution=request_has_prior_execution,
        )


__all__ = [
    "CapabilityInvoker",
    "InputRequester",
    "InteractionResolver",
    "ServiceAgent",
    "ServiceAgentFinishRequest",
    "ServiceAgentInputRequest",
    "ServiceAgentInteractionResolution",
    "ServiceAgentNoActionRequest",
    "ServiceAgentProtocolError",
    "ServiceModelFactory",
    "ServiceNoActionReason",
]
