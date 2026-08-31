"""垂直服务的实例选择、ServiceAgent、能力执行、焦点和嵌套编排。

``VerticalServiceRuntime`` 是服务层的应用入口。它接收宿主注入的 owner、scope 和用户
原话，先执行可选的确定性规则，再让服务自己的 ``ServiceAgent`` 选择完整 Capability；
随后核对真实实例、能力运行、Schema、availability、并发租约和调用深度，最后通过
``HandlerExecutor`` 或 ``WorkflowExecutor`` 执行。

服务运行实例与焦点刻意分离：切换客户只改变 ``ServiceFocus``，不会删除或暂停其它
``ServiceInvocation``。服务主动调用另一个服务时才写 parent/root/return 谱系；用户在
对话中临时转去办理另一个客户，默认创建同级实例。没有本模块时，Lead Agent 必须自己
维护这些 ID，或者垂直服务只能保存一个全局“当前任务”，并行、重复和嵌套都会串线。
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from business_platform.observability.json_logging import exception_diagnostic, json_log
from business_platform.services.agent import ServiceAgent, ServiceModelFactory
from business_platform.services.catalog import (
    ServiceCapabilityBinding,
    ServiceCapabilityConfirmationContext,
    ServiceCapabilityContext,
    ServiceCapabilityModelInputContext,
    ServiceCapabilityModelInputConversion,
    ServiceCapabilitySubjectContext,
    ServiceCapabilityTargetContext,
    ServiceCatalog,
    ServiceRegistration,
    ServiceRoutingContext,
)
from business_platform.services.execution import ServiceCapabilityExecutorRegistry
from business_platform.services.models import (
    SERVICE_RESPONSE_ADAPTER,
    TARGET_POLICY_DECISION_ADAPTER,
    CapabilityConcurrencyMode,
    CapabilityDispatchResult,
    CapabilityErrorDispatch,
    CapabilityExecutedDispatch,
    CapabilityExecutorKind,
    CapabilityIncompleteDispatch,
    CapabilityInteractionRequiredDispatch,
    CapabilityNoActionDispatch,
    CapabilityRepairRequiredDispatch,
    CapabilityRunStatus,
    RepairTargetDecision,
    ResolvedTargetDecision,
    ServiceAgentOutcomeSource,
    ServiceCallMode,
    ServiceCapabilityAttempt,
    ServiceCapabilityAttemptStatus,
    ServiceCapabilityExecutionResult,
    ServiceCapabilityResultResponse,
    ServiceCapabilityRun,
    ServiceCapabilityTarget,
    ServiceCapabilityToolCall,
    ServiceConfirmationInteractionResponse,
    ServiceCoordinationAction,
    ServiceCoordinationPlan,
    ServiceCoordinationRecord,
    ServiceErrorEnvelope,
    ServiceErrorKind,
    ServiceErrorResponse,
    ServiceExecutionEvidence,
    ServiceExecutionEvidenceSource,
    ServiceExecutionPhase,
    ServiceExposure,
    ServiceFieldError,
    ServiceFieldRepairAction,
    ServiceFocus,
    ServiceIncompleteResponse,
    ServiceInputInteractionResponse,
    ServiceInteraction,
    ServiceInteractionContinuation,
    ServiceInteractionKind,
    ServiceInteractionOption,
    ServiceInteractionRequiredResponse,
    ServiceInteractionResponse,
    ServiceInteractionStatus,
    ServiceInvocation,
    ServiceInvocationStatus,
    ServiceNoActionResponse,
    ServiceRepairKind,
    ServiceRequest,
    ServiceRequestReceipt,
    ServiceRequestReceiptClaimStatus,
    ServiceResponse,
    ServiceRoutingDecision,
    ServiceRoutingRuleAction,
    ServiceRoutingSource,
    ServiceSelectionInteractionResponse,
    ServiceSideEffectState,
    TargetInputDecision,
    TargetNoActionDecision,
    TargetPolicyDecision,
    TargetReasonCode,
    TargetRejectedDecision,
    TargetSelectionDecision,
    VerticalServiceDefinition,
    WorkflowCapabilityState,
    WorkflowInteractionContinuation,
)
from business_platform.services.repository import (
    ServiceConflictError,
    ServiceRepository,
)
from business_platform.services.tool_protocol import (
    CAPABILITY_INPUT_FIELD,
    allowed_fields_at_parent,
    capability_expected_shape,
    json_path,
    json_pointer,
    preservation_paths,
    relative_path,
)
from business_platform.workflows.models import ExecutionUsage, SideEffectLevel, utc_now

logger = logging.getLogger(__name__)


class ServiceStateError(RuntimeError):
    """服务目标、交互、嵌套或状态不允许当前操作。"""


class CapabilitySubjectMismatchError(ServiceStateError):
    """业务输入主体与实例、Run 或受控 Interaction 主体不一致。"""


class CapabilityConfirmationStateError(ServiceStateError):
    """Confirmation 已有明确结论，但不能授权当前 Capability。

    ``ServiceStateError`` 过去会把确认已拒绝、确认已消费、参数已变化等不同情况都压成
    ``pre_execution_state_rejected``。这样既不方便用户理解，也无法从日志判断应该重新
    展示确认、停止重复操作，还是排查身份串线。本异常只在 Handler 前使用：它携带稳定
    ``reason_code`` 和通俗的 ``public_message``，由 ``_invoke_capability()`` 统一归约成
    ``ServiceErrorResponse``，不会把 Python 异常正文直接暴露给调用方。
    """

    def __init__(
        self,
        reason_code: str,
        public_message: str,
        *,
        diagnostic: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(public_message)
        self.reason_code = reason_code
        self.public_message = public_message
        self.diagnostic = diagnostic


class ServiceLeaseLostError(ServiceStateError):
    """定期续租无法证明当前执行仍然持有 Request Receipt 或 Invocation。

    这个异常不是普通 Repository 超时，也不是模型参数错误。它表示运行时已经失去继续提交
    当前结果所需的执行归属证明。调用方必须采用保守处理：Handler 前停止执行；Handler
    开始后保留 Attempt 和真实 Workflow 现场进行对账，不能自动重放业务操作。
    """

    def __init__(
        self,
        *,
        reason_code: str,
        public_message: str,
        diagnostic: dict[str, Any],
    ) -> None:
        super().__init__(public_message)
        self.reason_code = reason_code
        self.public_message = public_message
        self.diagnostic = diagnostic


class _ServiceLeaseHeartbeat:
    """在一个服务执行过程存活期间定期延长一份持久化租约。

    ``renew`` 只负责一次原子续租，返回 ``False`` 表示 token、状态或未过期条件已经不再
    匹配。本类负责定时、完整失败日志和失租信号。没有这个统一边界，Request Receipt 与
    Invocation 很容易各写一套稍有差异的循环：一套可能在过期后复活旧 token，另一套可能
    吞掉数据库异常后继续提交成功结果。

    心跳不会直接修改业务对象，也不会自动重试 Repository。一次续租无法确认就采用
    fail-closed 语义；初始租约仍保留约三分之二的缓冲时间，供当前协程停止并执行保守对账。
    """

    def __init__(
        self,
        *,
        lease_kind: str,
        lease_seconds: float,
        interval_seconds: float,
        failure_event: str,
        reason_code: str,
        public_message: str,
        renew: Callable[[datetime, datetime], Awaitable[bool]],
        diagnostic: dict[str, Any],
    ) -> None:
        self._lease_kind = lease_kind
        self._lease_seconds = lease_seconds
        self._interval_seconds = interval_seconds
        self._failure_event = failure_event
        self._reason_code = reason_code
        self._public_message = public_message
        self._renew = renew
        self._diagnostic = diagnostic
        self._stop = asyncio.Event()
        self._lost = asyncio.Event()
        self._failure: Exception | None = None
        self._task: asyncio.Task[None] | None = None
        self._confirmed_stopped = False

    def start(self) -> None:
        """启动唯一心跳任务；同一个 Guard 不能重复启动。"""

        if self._task is not None:
            raise RuntimeError("service lease heartbeat has already started")
        self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        while True:
            try:
                await asyncio.wait_for(
                    self._stop.wait(),
                    timeout=self._interval_seconds,
                )
                return
            except TimeoutError:
                pass

            if not await self._renew_once():
                return

    async def _renew_once(self) -> bool:
        """执行一次续租，并把所有无法确认的结果统一转换成失租信号。"""

        heartbeat_at = utc_now()
        requested_expiry = heartbeat_at + timedelta(seconds=self._lease_seconds)
        try:
            renewed = await self._renew(heartbeat_at, requested_expiry)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 任一 Repository 失败都必须统一触发失租
            failure = exc
        else:
            if renewed:
                return True
            failure = ServiceConflictError(
                f"{self._lease_kind} lease no longer belongs to this executor"
            )

        self._failure = failure
        logger.error(
            json_log(
                self._failure_event,
                reason_code=self._reason_code,
                lease_kind=self._lease_kind,
                lease_seconds=self._lease_seconds,
                heartbeat_interval_seconds=self._interval_seconds,
                heartbeat_at=heartbeat_at,
                requested_lease_expires_at=requested_expiry,
                diagnostic=self._diagnostic,
                exception=exception_diagnostic(failure),
            )
        )
        self._lost.set()
        return False

    def raise_if_lost(self) -> None:
        """在执行和提交边界拒绝继续使用已经无法确认的租约。"""

        if not self._lost.is_set():
            return
        error = ServiceLeaseLostError(
            reason_code=self._reason_code,
            public_message=self._public_message,
            diagnostic={
                **self._diagnostic,
                "lease_kind": self._lease_kind,
                "lease_seconds": self._lease_seconds,
                "heartbeat_interval_seconds": self._interval_seconds,
            },
        )
        if self._failure is not None:
            raise error from self._failure
        raise error

    async def wait_for_operation(self, operation: Awaitable[Any]) -> Any:
        """同时等待业务执行和失租信号；失租优先，晚到业务结果必须丢弃。"""

        operation_task = asyncio.ensure_future(operation)
        if self._lost.is_set():
            # 调用方传入的通常是刚创建、尚未开始执行的协程。如果在它进入等待器前心跳已经
            # 失租，必须先把 Task 取消并收干净，再抛出失租异常；直接在 ensure_future()
            # 之前抛错会留下“coroutine was never awaited”，也可能让自定义 Awaitable 悬挂。
            operation_task.cancel()
            with suppress(Exception, asyncio.CancelledError):
                await operation_task
            self.raise_if_lost()
        lost_task = asyncio.create_task(self._lost.wait())
        try:
            done, _ = await asyncio.wait(
                (operation_task, lost_task),
                return_when=asyncio.FIRST_COMPLETED,
            )
            # 两个任务可能在同一个事件循环批次中同时完成。只要失租信号已经出现，就采用
            # 保守结论，不能因为业务结果也恰好返回而把它当作仍受租约保护的成功结果。
            if lost_task in done or self._lost.is_set():
                if not operation_task.done():
                    operation_task.cancel()
                with suppress(Exception, asyncio.CancelledError):
                    await operation_task
                self.raise_if_lost()
            return await operation_task
        finally:
            if not operation_task.done():
                operation_task.cancel()
            if not lost_task.done():
                lost_task.cancel()
            with suppress(Exception, asyncio.CancelledError):
                await operation_task
            with suppress(asyncio.CancelledError):
                await lost_task

    async def stop(self) -> None:
        """停止心跳并等待正在进行的续租结束，避免它越过最终提交或释放边界。"""

        self._stop.set()
        if self._task is not None:
            with suppress(asyncio.CancelledError):
                await self._task

    async def confirm_and_stop(self) -> None:
        """停止后台循环，并用最后一次原子续租确认终态提交仍拥有充足租约。

        业务操作可能恰好在下一次定时心跳之前结束，也可能因为事件循环曾被阻塞而靠近初始
        到期时间。仅停止心跳无法证明后面的 Receipt finalize 或 Attempt 终态提交仍处于
        租约内。本方法先等待后台循环结束，再主动续租一次；成功后调用方拥有一个完整的新
        租约窗口，可以安全完成紧接着的短事务。
        """

        if self._confirmed_stopped:
            self.raise_if_lost()
            return
        await self.stop()
        self.raise_if_lost()
        await self._renew_once()
        self.raise_if_lost()
        self._confirmed_stopped = True


def _validated_copy(value: Any, **updates: Any) -> Any:
    """通过完整 Pydantic 校验创建更新快照，避免 ``model_copy`` 跳过 Validator。"""

    return type(value).model_validate({**value.model_dump(mode="python"), **updates})


def _stable_fingerprint(value: Any) -> str:
    """生成只用于对账和防停滞的规范化 SHA-256，不保存敏感原值。"""

    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _callable_identity(value: Callable[..., Any] | None) -> str | None:
    """返回日志使用的稳定 Python 可调用对象名称，不序列化闭包或实例状态。"""

    if value is None:
        return None
    module = getattr(value, "__module__", None)
    qualname = getattr(value, "__qualname__", None)
    if isinstance(module, str) and isinstance(qualname, str):
        return f"{module}.{qualname}"
    return type(value).__qualname__


def _actual_validation_location(
    rejected_arguments: dict[str, Any],
    raw_location: tuple[Any, ...],
    *,
    error_type: str | None = None,
) -> tuple[str | int, ...]:
    """删除 Pydantic 判别联合标签，只保留真实 JSON 字段位置。

    Pydantic 的 ``loc`` 可能包含 ``respond``、``input`` 等用于说明联合分支的虚拟标签，
    这些名称并不真实存在于模型或权威 JSON 中。路径映射、修正提示和停滞指纹都必须使用
    实际数据位置，否则转换层会把一个不存在的标签当成业务字段。
    """

    current: Any = rejected_arguments
    result: list[str | int] = []
    for index, raw_part in enumerate(raw_location):
        part = raw_part if isinstance(raw_part, (str, int)) else str(raw_part)
        is_last = index == len(raw_location) - 1
        if isinstance(current, dict) and isinstance(part, str):
            if part in current:
                result.append(part)
                current = current[part]
            elif is_last and error_type == "missing":
                # 缺失字段自然不在输入对象里，只有这一类错误可以把末段当成真实字段。
                # Model Validator 和判别联合产生的函数名、分支名也可能位于 ``loc`` 末尾，
                # 若一律保留，会向模型返回一个 Schema 中根本不存在的伪路径。
                result.append(part)
            # 非末段且不在数据里的片段通常是联合标签。
            continue
        if (
            isinstance(current, list)
            and isinstance(part, int)
            and 0 <= part < len(current)
        ):
            result.append(part)
            current = current[part]
            continue
        if is_last and error_type == "missing":
            result.append(part)
    return tuple(result)


def _normalized_validation_fields(
    error: ValidationError,
    *,
    input_schema: dict[str, Any],
    rejected_arguments: dict[str, Any],
    validation_arguments: dict[str, Any] | None = None,
    location_mapper: Callable[
        [tuple[str | int, ...]], tuple[str | int, ...] | None
    ]
    | None = None,
) -> tuple[ServiceFieldError, ...]:
    """把 Pydantic 错误转换成便于程序消费的稳定字段说明。

    这份归一化结果用于稳定程序协议和逐项修改建议，不替代原始诊断。当前项目明确选择
    “诊断完整性优先”：调用方和日志还会收到完整 Pydantic 错误、原始输入与异常正文，方便
    开发者直接看到模型究竟生成了什么、业务 Model 为什么拒绝它。
    """

    guidance_by_type: dict[
        str,
        tuple[str, ServiceFieldRepairAction, str, str],
    ] = {
        "missing": (
            "field_required",
            ServiceFieldRepairAction.ADD,
            "必填字段缺失。",
            "请按当前 Tool Schema 补充该字段。",
        ),
        "extra_forbidden": (
            "unknown_field",
            ServiceFieldRepairAction.DELETE,
            "出现了当前业务模型不允许的字段。",
            "请删除该字段，并且只使用当前 Tool Schema 声明的字段名。",
        ),
        "greater_than_equal": (
            "value_below_minimum",
            ServiceFieldRepairAction.REPLACE,
            "数值小于允许的最小值。",
            "请根据当前 Tool Schema，把该字段改为不小于下限的数值。",
        ),
        "greater_than": (
            "value_not_greater_than_minimum",
            ServiceFieldRepairAction.REPLACE,
            "数值没有严格大于允许的下限。",
            "请根据当前 Tool Schema，把该字段改为严格大于下限的数值。",
        ),
        "less_than_equal": (
            "value_above_maximum",
            ServiceFieldRepairAction.REPLACE,
            "数值大于允许的最大值。",
            "请根据当前 Tool Schema，把该字段改为不大于上限的数值。",
        ),
        "less_than": (
            "value_not_less_than_maximum",
            ServiceFieldRepairAction.REPLACE,
            "数值没有严格小于允许的上限。",
            "请根据当前 Tool Schema，把该字段改为严格小于上限的数值。",
        ),
        "literal_error": (
            "unsupported_literal_value",
            ServiceFieldRepairAction.REPLACE,
            "字段值不在允许的固定选项中。",
            "请从当前 Tool Schema 的 enum 或 const 选项中重新选择。",
        ),
        "union_tag_invalid": (
            "unsupported_discriminator_value",
            ServiceFieldRepairAction.REBUILD,
            "用于选择业务结构分支的字段值不受支持。",
            "请使用当前 Tool Schema 允许的判别字段值，并按对应分支重建完整对象。",
        ),
        "union_tag_not_found": (
            "discriminator_required",
            ServiceFieldRepairAction.REBUILD,
            "缺少用于选择业务结构分支的判别字段。",
            "请按当前 Tool Schema 补充 action、kind、field 等判别字段，并重建对应对象。",
        ),
        "model_type": (
            "object_required",
            ServiceFieldRepairAction.REBUILD,
            "该字段必须是 JSON 对象。",
            "请按该字段的嵌套 Tool Schema 生成对象，不要传字符串、数字或列表。",
        ),
        "dict_type": (
            "object_required",
            ServiceFieldRepairAction.REBUILD,
            "该字段必须是 JSON 对象。",
            "请按该字段的嵌套 Tool Schema 生成对象，不要传字符串、数字或列表。",
        ),
        "list_type": (
            "array_required",
            ServiceFieldRepairAction.REBUILD,
            "该字段必须是 JSON 数组。",
            "请按当前 Tool Schema 生成数组，并保证每一项也符合对应的元素 Schema。",
        ),
        "tuple_type": (
            "array_required",
            ServiceFieldRepairAction.REBUILD,
            "该字段必须是 JSON 数组。",
            "请按当前 Tool Schema 生成数组，并保证元素数量和顺序符合要求。",
        ),
        "string_type": (
            "string_required",
            ServiceFieldRepairAction.REPLACE,
            "该字段必须是字符串。",
            "请按当前 Tool Schema 改为字符串，不要传对象、数组、数字或布尔值。",
        ),
        "string_too_short": (
            "string_too_short",
            ServiceFieldRepairAction.REPLACE,
            "字符串长度小于允许的最小长度。",
            "请按当前 Tool Schema 补充必要内容，使字符串达到最小长度。",
        ),
        "string_too_long": (
            "string_too_long",
            ServiceFieldRepairAction.REPLACE,
            "字符串长度超过允许的最大长度。",
            "请保留必要信息并缩短内容，使字符串不超过最大长度。",
        ),
        "int_type": (
            "integer_required",
            ServiceFieldRepairAction.REPLACE,
            "该字段必须是整数。",
            "请按当前 Tool Schema 改为整数。",
        ),
        "int_parsing": (
            "integer_required",
            ServiceFieldRepairAction.REPLACE,
            "该字段无法解析为整数。",
            "请按当前 Tool Schema 直接提供合法整数，不要附带单位或说明文字。",
        ),
        "float_type": (
            "number_required",
            ServiceFieldRepairAction.REPLACE,
            "该字段必须是数值。",
            "请按当前 Tool Schema 改为合法数值。",
        ),
        "float_parsing": (
            "number_required",
            ServiceFieldRepairAction.REPLACE,
            "该字段无法解析为数值。",
            "请按当前 Tool Schema 直接提供合法数值，不要附带单位或说明文字。",
        ),
        "decimal_type": (
            "number_required",
            ServiceFieldRepairAction.REPLACE,
            "该字段必须是数值。",
            "请按当前 Tool Schema 改为合法数值。",
        ),
        "decimal_parsing": (
            "number_required",
            ServiceFieldRepairAction.REPLACE,
            "该字段无法解析为数值。",
            "请按当前 Tool Schema 直接提供合法数值，不要附带单位或说明文字。",
        ),
        "bool_type": (
            "boolean_required",
            ServiceFieldRepairAction.REPLACE,
            "该字段必须是布尔值。",
            "请按当前 Tool Schema 直接使用 true 或 false。",
        ),
        "bool_parsing": (
            "boolean_required",
            ServiceFieldRepairAction.REPLACE,
            "该字段无法解析为布尔值。",
            "请按当前 Tool Schema 直接使用 true 或 false。",
        ),
        "value_error": (
            "business_constraint_failed",
            ServiceFieldRepairAction.REBUILD,
            "字段组合没有通过业务约束。",
            "请核对该对象的跨字段关系，例如区间上下限、字段组合和当前 Interaction 类型。",
        ),
        "assertion_error": (
            "business_constraint_failed",
            ServiceFieldRepairAction.REBUILD,
            "字段组合没有通过业务约束。",
            "请核对该对象的跨字段关系，例如区间上下限、字段组合和当前 Interaction 类型。",
        ),
    }
    default_guidance = (
        "business_constraint_failed",
        ServiceFieldRepairAction.REBUILD,
        "该字段没有通过当前业务模型校验。",
        "请按照当前 Tool Schema 核对字段类型、嵌套结构和业务约束后重新生成。",
    )

    expected_shape = capability_expected_shape(input_schema)
    validation_source = (
        validation_arguments
        if validation_arguments is not None
        else rejected_arguments
    )

    fields: list[ServiceFieldError] = []
    seen: set[tuple[str, str, str]] = set()
    for item in error.errors(include_url=False, include_input=False)[:100]:
        raw_location = tuple(item.get("loc", ()))
        pydantic_type = str(item.get("type") or "validation_error")
        location_parts = _actual_validation_location(
            validation_source,
            raw_location,
            error_type=pydantic_type,
        )
        if location_mapper is not None:
            mapped_location = location_mapper(location_parts)
            if mapped_location is None:
                # 调用方应在进入可修正分支前确认每条权威错误都有模型路径。这里继续跳过
                # 无法映射项，防止把内部深层路径错误展示成模型可以修改的字段。
                continue
            location_parts = mapped_location
        absolute_parts = (CAPABILITY_INPUT_FIELD, *location_parts)
        path = json_path(absolute_parts)
        code, action, message, base_suggestion = guidance_by_type.get(
            pydantic_type,
            default_guidance,
        )
        allowed_fields = allowed_fields_at_parent(input_schema, location_parts)
        preserve = preservation_paths(
            rejected_input=rejected_arguments,
            business_schema=input_schema,
            field_parts=location_parts,
        )
        action_text = {
            ServiceFieldRepairAction.ADD: f"请补充 {path}",
            ServiceFieldRepairAction.DELETE: f"请完整删除 {path}",
            ServiceFieldRepairAction.REPLACE: f"请替换 {path} 的值",
            ServiceFieldRepairAction.REBUILD: f"请按 Schema 重建 {path} 所在对象",
        }[action]
        preserve_text = "；必须保留 " + "、".join(preserve) if preserve else ""
        allowed_text = (
            "；该父对象只允许字段：" + "、".join(allowed_fields)
            if allowed_fields
            else ""
        )
        suggestion = f"{action_text}{preserve_text}{allowed_text}。{base_suggestion}"
        # 判别联合类型有时会为多个候选分支报告相同路径和错误类别。去重后模型更容易逐项
        # 修正，原始错误总数仍会单独记录，排查时不会误以为只发生了一项错误。
        identity = (path, code, action.value)
        if identity in seen:
            continue
        seen.add(identity)
        fields.append(
            ServiceFieldError(
                path=path,
                json_pointer=json_pointer(absolute_parts),
                relative_path=relative_path(location_parts),
                code=code,
                required_action=action,
                message=message,
                suggestion=suggestion,
                preserve_paths=preserve,
                allowed_fields_at_parent=allowed_fields,
                expected_shape=expected_shape,
            )
        )
    if fields:
        return tuple(fields)
    return (
        ServiceFieldError(
            path=json_path((CAPABILITY_INPUT_FIELD,)),
            json_pointer=json_pointer((CAPABILITY_INPUT_FIELD,)),
            relative_path="$",
            code="validation_error",
            required_action=ServiceFieldRepairAction.REBUILD,
            message="请求结构不符合业务约束。",
            suggestion="请依据当前 Tool Schema 重新生成完整业务参数。",
            expected_shape=expected_shape,
        ),
    )


class VerticalServiceRuntime:
    """多个垂直服务共享的持久化执行运行时。

    每项服务拥有独立 ``ServiceAgent``，但可以共享一个 ``ServiceRepository``，因此同一
    owner/thread 下既能保存各服务独立焦点，也能记录服务间嵌套谱系。Runtime 不知道
    客户档案字段或保险 DAG 节点；领域差异全部由 Registration 中的 Model 和 Handler
    提供。
    """

    def __init__(
        self,
        *,
        catalog: ServiceCatalog,
        repository: ServiceRepository,
        model_factory: ServiceModelFactory,
        executors: ServiceCapabilityExecutorRegistry | None = None,
        request_receipt_lease_seconds: float = 180.0,
        invocation_lease_seconds: float = 180.0,
    ) -> None:
        if request_receipt_lease_seconds <= 0 or request_receipt_lease_seconds > 1_800:
            raise ValueError("request_receipt_lease_seconds must be between 0 and 1800")
        if invocation_lease_seconds <= 0 or invocation_lease_seconds > 1_800:
            raise ValueError("invocation_lease_seconds must be between 0 and 1800")
        self._catalog = catalog
        self._repository = repository
        self._executors = executors or ServiceCapabilityExecutorRegistry()
        # Request Receipt 与 Invocation 保护的是两种不同范围，不能继续共用一个模糊值。
        # 心跳周期固定取各自租约时长的三分之一：默认 180 秒租约每 60 秒续租一次；一次
        # 续租无法确认后通常仍有约 120 秒缓冲，让当前执行停止并进入保守对账。
        self._request_receipt_lease_seconds = request_receipt_lease_seconds
        self._request_receipt_heartbeat_interval_seconds = (
            request_receipt_lease_seconds / 3
        )
        self._invocation_lease_seconds = invocation_lease_seconds
        self._invocation_heartbeat_interval_seconds = invocation_lease_seconds / 3
        self._agents = {
            registration.definition.service_id: ServiceAgent(
                definition=registration.definition,
                model=model_factory(registration.definition.agent),
            )
            for registration in catalog.registrations()
        }
        # Agent 和 Tool scope 已按当前目录创建完成；此后再注册会造成 Definition 与模型
        # 已绑定 Schema 不一致，因此必须冻结。
        self._catalog.seal()

    @property
    def repository(self) -> ServiceRepository:
        """返回运行时使用的 Repository，供只读管理接口查询服务状态。"""

        return self._repository

    def _request_receipt_heartbeat(
        self,
        receipt: ServiceRequestReceipt,
    ) -> _ServiceLeaseHeartbeat:
        """为当前 Lead 请求 claim 建立只绑定其 ``claim_token`` 的定期续租器。"""

        async def renew(
            heartbeat_at: datetime,
            requested_expiry: datetime,
        ) -> bool:
            return await self._repository.renew_request_receipt_lease(
                receipt.id,
                owner_id=receipt.owner_id,
                scope_id=receipt.scope_id,
                service_id=receipt.service_id,
                lead_turn_key=receipt.lead_turn_key,
                claim_token=receipt.claim_token,
                lease_expires_at=requested_expiry,
                now=heartbeat_at,
            )

        return _ServiceLeaseHeartbeat(
            lease_kind="request_receipt",
            lease_seconds=self._request_receipt_lease_seconds,
            interval_seconds=self._request_receipt_heartbeat_interval_seconds,
            failure_event="service_request_receipt_lease_renewal_failed",
            reason_code="request_receipt_lease_lost",
            public_message=(
                "服务请求处理权已经无法确认；系统已停止提交本次成功结果，也不会自动重放。"
            ),
            renew=renew,
            diagnostic={
                "receipt_id": receipt.id,
                "request_id": receipt.request_id,
                "owner_id": receipt.owner_id,
                "scope_id": receipt.scope_id,
                "service_id": receipt.service_id,
                "lead_turn_key": receipt.lead_turn_key,
                "claim_token": receipt.claim_token,
            },
        )

    def _invocation_heartbeat(
        self,
        *,
        invocation: ServiceInvocation,
        execution_token: str,
    ) -> _ServiceLeaseHeartbeat:
        """为一个串行 Capability 建立只绑定当前 ``execution_token`` 的定期续租器。"""

        async def renew(
            heartbeat_at: datetime,
            requested_expiry: datetime,
        ) -> bool:
            return await self._repository.renew_invocation_lease(
                invocation.id,
                owner_id=invocation.owner_id,
                execution_token=execution_token,
                lease_expires_at=requested_expiry,
                now=heartbeat_at,
            )

        return _ServiceLeaseHeartbeat(
            lease_kind="invocation",
            lease_seconds=self._invocation_lease_seconds,
            interval_seconds=self._invocation_heartbeat_interval_seconds,
            failure_event="service_invocation_lease_renewal_failed",
            reason_code="invocation_lease_lost",
            public_message=(
                "服务实例执行权已经无法确认；系统已停止提交本次成功结果，也不会自动重放。"
            ),
            renew=renew,
            diagnostic={
                "invocation_id": invocation.id,
                "owner_id": invocation.owner_id,
                "scope_id": invocation.scope_id,
                "service_id": invocation.service_id,
                "subject_id": invocation.subject_id,
                "execution_token": execution_token,
            },
        )

    def definition(self, service_id: str) -> VerticalServiceDefinition:
        """返回当前活动服务定义。"""

        return self._catalog.get(service_id).definition

    @staticmethod
    def _terminal_response_from_dispatch(
        dispatch: CapabilityDispatchResult,
        *,
        service_id: str,
    ) -> ServiceResponse:
        """提取终止 Dispatch；可信规则入口不能消费模型修正循环。"""

        if isinstance(dispatch, CapabilityRepairRequiredDispatch):
            error = ServiceErrorEnvelope(
                error_kind=ServiceErrorKind.TARGET_REJECTED,
                phase=ServiceExecutionPhase.TARGET_RESOLUTION,
                message="当前结构化调用需要修正目标，未执行业务操作。",
                execution_started=False,
                retryable=False,
                reason_code="trusted_call_requires_target_repair",
            )
            return ServiceErrorResponse(
                service_id=service_id,
                message=error.message,
                error=error,
            )
        return dispatch.response

    @staticmethod
    def _interaction_response(
        *,
        request: ServiceRequest,
        interaction: ServiceInteraction,
        invocation: ServiceInvocation | None,
    ) -> ServiceInteractionRequiredResponse:
        """把已持久化服务级 Interaction 变成下一轮唯一 Continuation。"""

        return ServiceInteractionRequiredResponse(
            service_id=request.service_id,
            invocation_id=invocation.id if invocation is not None else None,
            invocation_status=(
                ServiceInvocationStatus.WAITING_INTERACTION
                if invocation is not None
                else None
            ),
            interaction=interaction,
            continuation=ServiceInteractionContinuation(
                service_invocation_id=(
                    invocation.id
                    if invocation is not None
                    else interaction.invocation_id
                ),
                service_interaction_id=interaction.id,
            ),
            message=interaction.prompt,
        )

    async def _create_follow_up_confirmation(
        self,
        *,
        registration: ServiceRegistration,
        request: ServiceRequest,
        invocation: ServiceInvocation,
        result: ServiceCapabilityExecutionResult,
    ) -> tuple[ServiceInteraction, ServiceInvocation] | None:
        """把 Handler 的受控 Follow-up 请求转成持久化 Confirmation。

        这条路径用于“先得到稳定业务对象，再请用户批准下一步”的场景，例如先保存
        ``SubjectMemoryDraft``，再确认提交精确的 ``draft_id + revision``。Handler 只能
        描述后续 Capability；Runtime 会重新查 Catalog、执行完整 Pydantic 校验、复核
        subject，并把规范化参数写入 ``ServiceInteraction.context_data``。如果没有这些
        复核，领域 Handler 就能绕过服务合同直接制造一张任意写操作的通行证。
        """

        follow_up = result.follow_up_confirmation
        if follow_up is None:
            return None
        target = next(
            (
                item
                for item in registration.capabilities
                if item.definition.capability_id == follow_up.deferred_capability_id
                and item.definition.version == follow_up.deferred_capability_version
            ),
            None,
        )
        if target is None:
            raise ServiceStateError(
                "follow-up confirmation targets an unregistered capability version"
            )
        if not target.definition.requires_confirmation:
            raise ServiceStateError(
                "follow-up confirmation target does not require confirmation"
            )
        validated_input = target.definition.input_model.model_validate(
            follow_up.deferred_capability_input
        )
        normalized_input = validated_input.model_dump(mode="json")
        if target.definition.requires_subject:
            follow_up_subject = self._resolve_capability_subject(
                binding=target,
                capability_input=normalized_input,
                request_subject_id=invocation.subject_id,
            )
            if not follow_up_subject or follow_up_subject != invocation.subject_id:
                raise CapabilitySubjectMismatchError(
                    "follow-up confirmation subject does not match service invocation"
                )

        expected_context = {
            "capability_id": target.definition.capability_id,
            "capability_version": target.definition.version,
            "invocation_id": invocation.id,
            "arguments": normalized_input,
        }
        pending = await self._repository.list_interactions(
            owner_id=request.owner_id,
            service_id=request.service_id,
            scope_id=request.scope_id,
            statuses=frozenset({ServiceInteractionStatus.PENDING}),
            limit=100,
        )
        exact = next(
            (
                item
                for item in pending
                if item.invocation_id == invocation.id
                and item.kind is ServiceInteractionKind.CONFIRMATION
                and item.context_data == expected_context
            ),
            None,
        )
        if exact is not None:
            interaction = exact
        else:
            conflicting = next(
                (
                    item
                    for item in pending
                    if item.invocation_id == invocation.id
                    and item.kind is ServiceInteractionKind.CONFIRMATION
                ),
                None,
            )
            if conflicting is not None:
                raise ServiceStateError(
                    "service invocation already has another pending confirmation"
                )
            interaction = await self._repository.create_interaction(
                ServiceInteraction(
                    service_id=registration.definition.service_id,
                    service_version=registration.definition.version,
                    owner_id=request.owner_id,
                    scope_id=request.scope_id,
                    invocation_id=invocation.id,
                    kind=ServiceInteractionKind.CONFIRMATION,
                    prompt=follow_up.prompt,
                    reason=follow_up.reason,
                    context_data=expected_context,
                )
            )
        if not invocation.status.terminal:
            invocation = await self._save_invocation_updates(
                invocation,
                status=ServiceInvocationStatus.WAITING_INTERACTION,
            )
        return interaction, invocation

    @staticmethod
    def _attach_receipt_metadata(
        *,
        receipt: ServiceRequestReceipt,
        response: ServiceResponse,
        replayed: bool = False,
        request_fingerprint: str | None = None,
    ) -> ServiceResponse:
        """给不写回 Receipt 的并发/冲突结果补齐合法 Tool Artifact 元数据。"""

        response = response.model_copy(
            update={
                "request_receipt_id": receipt.id,
                "request_fingerprint": (
                    request_fingerprint or receipt.request_fingerprint
                ),
                "response_fingerprint": None,
                "replayed": replayed,
            }
        )
        return response.model_copy(
            update={
                "response_fingerprint": _stable_fingerprint(
                    response.model_dump(mode="json")
                )
            }
        )

    async def handle(self, request: ServiceRequest) -> ServiceResponse:
        """处理服务请求，并在 Lead 入口用持久化 Receipt 阻止同轮重复执行。

        ``lead_turn_key`` 由业务 Adapter 从宿主 Run/Tool Call 的可信上下文生成，不由 LLM
        提供。同一个 key 只允许一份稳定 Response；即使 Lead 模型再次调用同一服务，也只
        会读取 Receipt，而不会第二次进入 ServiceAgent、Handler 或 Workflow。
        """

        if request.internal_call:
            return await self._handle_once(request)

        if request.lead_turn_key is None:
            # ``ServiceRequest`` Validator 已保证这里不可达；保留明确断言，避免未来调用方
            # 绕过 Model 构造后悄悄失去防重边界。
            raise ServiceStateError("Lead service request requires lead_turn_key")
        request_fingerprint = _stable_fingerprint(
            {
                "service_id": request.service_id,
                "owner_id": request.owner_id,
                "scope_id": request.scope_id,
                "thread_id": request.thread_id,
                "subject_id": request.subject_id,
                "user_request": request.user_request,
                "reply_to_continuation": (
                    request.reply_to_continuation.model_dump(mode="json")
                    if request.reply_to_continuation is not None
                    else None
                ),
            }
        )
        now = utc_now()
        receipt, created = await self._repository.claim_request_receipt(
            ServiceRequestReceipt(
                request_id=request.request_id,
                owner_id=request.owner_id,
                scope_id=request.scope_id,
                service_id=request.service_id,
                lead_turn_key=request.lead_turn_key,
                request_fingerprint=request_fingerprint,
                claim_token=str(uuid4()),
                lease_expires_at=now
                + timedelta(seconds=self._request_receipt_lease_seconds),
            )
        )

        if not created:
            if receipt.request_fingerprint != request_fingerprint:
                error = ServiceErrorEnvelope(
                    error_kind=ServiceErrorKind.SERVICE_REQUEST_VALIDATION,
                    phase=ServiceExecutionPhase.REQUEST_CLAIM,
                    message="同一个 Lead 轮次键对应了不同请求，系统拒绝合并执行。",
                    execution_started=False,
                    retryable=False,
                    reason_code="lead_turn_key_payload_mismatch",
                )
                return self._attach_receipt_metadata(
                    receipt=receipt,
                    request_fingerprint=request_fingerprint,
                    response=ServiceErrorResponse(
                        service_id=request.service_id,
                        message=error.message,
                        error=error,
                    ),
                )
            if receipt.claim_status is ServiceRequestReceiptClaimStatus.FINALIZED:
                try:
                    replayed = SERVICE_RESPONSE_ADAPTER.validate_python(
                        receipt.response_data
                    )
                except ValidationError as exc:
                    logger.error(
                        json_log(
                            "finalized_service_receipt_invalid_response",
                            receipt_id=receipt.id,
                            service_id=request.service_id,
                            exception=exception_diagnostic(exc),
                        )
                    )
                    error = ServiceErrorEnvelope(
                        error_kind=ServiceErrorKind.INTERNAL_ERROR,
                        phase=ServiceExecutionPhase.REQUEST_CLAIM,
                        message="服务防重记录已经损坏，系统不会自动重新执行写操作。",
                        execution_started=True,
                        retryable=False,
                        reason_code="receipt_response_invalid",
                    )
                    return self._attach_receipt_metadata(
                        receipt=receipt,
                        replayed=True,
                        response=ServiceIncompleteResponse(
                            service_id=request.service_id,
                            message=error.message,
                            error=error,
                            request_has_prior_execution=True,
                        ),
                    )
                return replayed.model_copy(
                    update={
                        "request_receipt_id": receipt.id,
                        "replayed": True,
                    }
                )

            attempts = await self._repository.list_attempts(
                owner_id=request.owner_id,
                request_id=receipt.request_id,
                limit=100,
            )
            if receipt.lease_expires_at > now:
                error = ServiceErrorEnvelope(
                    error_kind=ServiceErrorKind.SERVICE_STATE_COMMIT,
                    phase=ServiceExecutionPhase.REQUEST_CLAIM,
                    message="同一 Lead 轮次的服务请求仍在处理中，本轮不会重复执行。",
                    execution_started=any(item.execution_started for item in attempts),
                    retryable=False,
                    reason_code="service_request_already_claimed",
                )
                return self._attach_receipt_metadata(
                    receipt=receipt,
                    response=ServiceIncompleteResponse(
                        service_id=request.service_id,
                        message=error.message,
                        error=error,
                        request_has_prior_execution=bool(attempts),
                    ),
                )

            # Receipt 租约过期不等于业务没有执行。只要已经产生 Attempt，就先冻结为稳定
            # INCOMPLETE，交给只读 Probe/人工对账；不能因进程超时直接重放写操作。
            takeover = _validated_copy(
                receipt,
                claim_token=str(uuid4()),
                lease_expires_at=now
                + timedelta(seconds=self._request_receipt_lease_seconds),
                revision=receipt.revision + 1,
                updated_at=now,
            )
            try:
                receipt = await self._repository.save_request_receipt(
                    takeover,
                    expected_revision=receipt.revision,
                )
            except ServiceConflictError:
                error = ServiceErrorEnvelope(
                    error_kind=ServiceErrorKind.SERVICE_STATE_COMMIT,
                    phase=ServiceExecutionPhase.REQUEST_CLAIM,
                    message="服务请求正在由另一个执行者完成，本轮不会重复执行。",
                    execution_started=bool(attempts),
                    retryable=False,
                    reason_code="receipt_takeover_conflict",
                )
                return self._attach_receipt_metadata(
                    receipt=receipt,
                    response=ServiceIncompleteResponse(
                        service_id=request.service_id,
                        message=error.message,
                        error=error,
                        request_has_prior_execution=bool(attempts),
                    ),
                )
            if attempts:
                error = ServiceErrorEnvelope(
                    error_kind=ServiceErrorKind.SERVICE_STATE_COMMIT,
                    phase=ServiceExecutionPhase.REQUEST_CLAIM,
                    message="上一次服务执行留下了处理痕迹，系统不会自动重放。",
                    execution_started=any(item.execution_started for item in attempts),
                    retryable=False,
                    reason_code="expired_receipt_has_attempts",
                )
                response: ServiceResponse = ServiceIncompleteResponse(
                    service_id=request.service_id,
                    request_receipt_id=receipt.id,
                    message=error.message,
                    error=error,
                    request_has_prior_execution=True,
                )
                return await self._finalize_receipt_safely(
                    receipt=receipt,
                    response=response,
                )

            # 只有完全没有 Attempt 的过期 claim 才允许接管。沿用 Receipt 原 request_id，
            # 使后续 Attempt 与这一份防重记录仍可精确对账。
            request = _validated_copy(request, request_id=receipt.request_id)

        receipt_heartbeat = self._request_receipt_heartbeat(receipt)
        receipt_heartbeat.start()
        try:
            response = await receipt_heartbeat.wait_for_operation(
                self._handle_once(request)
            )
            # `_handle_once()` 与一次续租可能同时结束。先停止并等待在途心跳，再接受成功
            # Response；否则续租稍后失败时，当前协程已经越过失租围栏开始 finalize。
            await receipt_heartbeat.confirm_and_stop()
        except Exception as exc:
            attempts = await self._repository.list_attempts(
                owner_id=request.owner_id,
                request_id=request.request_id,
                limit=100,
            )
            execution_started = any(item.execution_started for item in attempts)
            lease_lost = isinstance(exc, ServiceLeaseLostError) and (
                exc.reason_code == "request_receipt_lease_lost"
            )
            error = ServiceErrorEnvelope(
                error_kind=(
                    ServiceErrorKind.SERVICE_STATE_COMMIT
                    if lease_lost
                    else ServiceErrorKind.INTERNAL_ERROR
                ),
                phase=(
                    ServiceExecutionPhase.REQUEST_CLAIM
                    if lease_lost
                    else ServiceExecutionPhase.SERVICE_AGENT_PROTOCOL
                ),
                message=(
                    exc.public_message
                    if lease_lost
                    else (
                        "服务内部发生未归类错误；已有执行痕迹，系统不会自动重放。"
                        if execution_started
                        else "服务内部发生未归类错误，本轮没有形成成功结论。"
                    )
                ),
                execution_started=execution_started,
                retryable=False,
                reason_code=(
                    exc.reason_code
                    if lease_lost
                    else "vertical_service_unhandled_error"
                ),
            )
            logger.error(
                json_log(
                    "vertical_service_request_escaped_structured_boundary",
                    error_id=error.error_id,
                    receipt_id=receipt.id,
                    service_id=request.service_id,
                    lease_diagnostic=(exc.diagnostic if lease_lost else None),
                    exception=exception_diagnostic(exc),
                )
            )
            response = (
                ServiceIncompleteResponse(
                    service_id=request.service_id,
                    message=error.message,
                    error=error,
                    request_has_prior_execution=True,
                )
                if execution_started
                else ServiceErrorResponse(
                    service_id=request.service_id,
                    message=error.message,
                    error=error,
                )
            )
        finally:
            # 先等待正在进行的心跳结束，再提交 Receipt 终态。否则心跳可能在 FINALIZED
            # 之后写回 CLAIMED 租约，或与最终 Response 的 claim_token 围栏交错。
            await receipt_heartbeat.stop()
        return await self._finalize_receipt_safely(
            receipt=receipt,
            response=response,
        )

    async def _finalize_receipt_safely(
        self,
        *,
        receipt: ServiceRequestReceipt,
        response: ServiceResponse,
    ) -> ServiceResponse:
        """在 Receipt 提交失败时返回结构化结果，不让 Repository 异常越过 Tool。

        ``_handle_once`` 可能已经创建 Workflow Task、回答 Interaction，或者建立了服务级
        Input/Selection。此时即使最终 Receipt 的数据库提交失败，也不能把异常直接交给
        LangGraph，更不能让 Lead Agent 把它理解成“可以再试一次”。本方法保留已经得到的
        Continuation 和业务定位，并把结果降级为 ``INCOMPLETE``；如果原结果明确没有形成
        任何业务或交互状态，则返回 ``ERROR``。Receipt 本身仍保持 ``CLAIMED``，后续相同
        Lead Run 会先命中 claim，而不是重新进入 ServiceAgent。
        """

        try:
            return await self._finalize_receipt(receipt=receipt, response=response)
        except Exception as exc:
            state_may_have_changed = isinstance(
                response,
                (
                    ServiceCapabilityResultResponse,
                    ServiceInteractionRequiredResponse,
                    ServiceIncompleteResponse,
                ),
            ) or (
                isinstance(response, ServiceErrorResponse)
                and response.error.execution_started
            )
            error = ServiceErrorEnvelope(
                error_kind=ServiceErrorKind.SERVICE_STATE_COMMIT,
                phase=ServiceExecutionPhase.SERVICE_STATE_COMMIT,
                message=(
                    "业务状态可能已经改变，但服务回执未能完成提交；系统不会自动重放。"
                    if state_may_have_changed
                    else "服务回执未能完成提交，本轮没有形成可确认的稳定结果。"
                ),
                # execution_started 只表示 Handler 是否开始。服务级 Interaction 虽然也会
                # 改变持久化状态，但通过 request_has_prior_execution 单独表达，不能把两种
                # 语义混在一个布尔值里。
                execution_started=(
                    response.error.execution_started
                    if isinstance(
                        response,
                        (ServiceErrorResponse, ServiceIncompleteResponse),
                    )
                    else isinstance(response, ServiceCapabilityResultResponse)
                ),
                retryable=False,
                reason_code="request_receipt_finalize_failed",
            )
            logger.error(
                json_log(
                    "service_receipt_finalization_failed",
                    error_id=error.error_id,
                    receipt_id=receipt.id,
                    service_id=receipt.service_id,
                    response_kind=response.kind.value,
                    exception=exception_diagnostic(exc),
                )
            )
            if state_may_have_changed:
                fallback: ServiceResponse = ServiceIncompleteResponse(
                    service_id=response.service_id,
                    invocation_id=response.invocation_id,
                    invocation_status=response.invocation_status,
                    capability_run_id=response.capability_run_id,
                    capability_run_status=response.capability_run_status,
                    workflow_task_id=response.workflow_task_id,
                    continuation=response.continuation,
                    message=error.message,
                    error=error,
                    request_has_prior_execution=True,
                )
            else:
                fallback = ServiceErrorResponse(
                    service_id=response.service_id,
                    message=error.message,
                    error=error,
                )
            return self._attach_receipt_metadata(
                receipt=receipt,
                response=fallback,
            )

    async def _finalize_receipt(
        self,
        *,
        receipt: ServiceRequestReceipt,
        response: ServiceResponse,
    ) -> ServiceResponse:
        """把任何稳定 Response 与 Receipt 一起冻结，ERROR 也属于正常终止结果。"""

        response = response.model_copy(
            update={
                "request_receipt_id": receipt.id,
                "request_fingerprint": receipt.request_fingerprint,
                "response_fingerprint": None,
                "replayed": False,
            }
        )
        response_fingerprint = _stable_fingerprint(response.model_dump(mode="json"))
        response = response.model_copy(
            update={"response_fingerprint": response_fingerprint}
        )
        response = SERVICE_RESPONSE_ADAPTER.validate_python(
            response.model_dump(mode="python")
        )
        response_data = response.model_dump(mode="json")
        finalized = _validated_copy(
            receipt,
            claim_status=ServiceRequestReceiptClaimStatus.FINALIZED,
            response_kind=response.kind,
            response_fingerprint=response_fingerprint,
            response_data=response_data,
            error_summary=(
                response.error.message
                if isinstance(
                    response, (ServiceErrorResponse, ServiceIncompleteResponse)
                )
                else None
            ),
            revision=receipt.revision + 1,
            updated_at=utc_now(),
        )
        try:
            await self._repository.save_request_receipt(
                finalized,
                expected_revision=receipt.revision,
            )
        except ServiceConflictError:
            current = await self._repository.get_request_receipt(
                owner_id=receipt.owner_id,
                scope_id=receipt.scope_id,
                service_id=receipt.service_id,
                lead_turn_key=receipt.lead_turn_key,
            )
            if (
                current is not None
                and current.claim_status is ServiceRequestReceiptClaimStatus.FINALIZED
            ):
                replayed = SERVICE_RESPONSE_ADAPTER.validate_python(
                    current.response_data
                )
                return replayed.model_copy(
                    update={
                        "request_receipt_id": current.id,
                        "replayed": True,
                    }
                )
            raise
        return response

    async def _handle_once(self, request: ServiceRequest) -> ServiceResponse:
        """处理一个 Lead Gateway 或可信内部服务请求。

        Lead 请求只携带用户原话；实例 ID、能力 ID 和 Workflow task_id 都由服务层上下文
        选择。内部调用仍可使用 ``invoke_internal`` 直接指定结构化 Capability，避免另一个
        LLM 重复解释已经校验过的数据。
        """

        registration = self._catalog.get(request.service_id)
        self._validate_service_exposure(registration, internal=request.internal_call)
        focus, invocations, runs, pending, recent_resolved = await self._load_state(
            registration=registration,
            request=request,
        )
        # ``ServiceFocus`` 是持久化的历史导航位置，不保证它指向的实例仍在运行。例如一次性
        # create/commit 操作完成后，Repository 会保留最后访问的 Invocation，便于审计和
        # 后续显式查询；但 ``_load_state()`` 的 ``invocations`` 只包含当前版本下仍可继续
        # 办理的非终态实例。两者不能直接当作同一个概念交给模型。
        #
        # 因此，只有焦点仍存在于本轮已经完成 owner、scope、服务版本和非终态过滤的
        # ``invocations`` 中时，它才是 ``ServiceAgent`` 可以参考的当前焦点。终态历史焦点
        # 继续保存在 Repository，本处只把模型投影设为 ``None``；如果没有这层投影，模型会
        # 同时看到“旧 focus 存在”和“active_invocations 为空”，容易把一笔全新的业务请求
        # 误判成旧实例还在等待 Runtime 推进。
        active_invocation_ids = frozenset(item.id for item in invocations)
        model_focus = (
            focus
            if focus is not None and focus.invocation_id in active_invocation_ids
            else None
        )

        # 已解决的 ``ServiceInteraction`` 是重要审计事实，Repository 必须完整保留；但普通
        # 新请求没有 ``reply_to_continuation``，旧 Confirmation/Input 已经不再控制本轮执行，
        # 不应继续占用模型注意力或暗示旧流程仍然有效。这里仅收窄 ``ServiceAgent`` 的模型
        # 投影，不删除持久化记录，也不修改 pending Interaction。
        #
        # 带可信 Continuation 的请求暂时保持原有投影范围，避免把本次修改扩大成续接协议
        # 重构。同一次 ``ServiceAgent`` Run 内刚解决的 Interaction 仍由 Agent 自己维护的
        # ``resolved_interaction_summaries`` 表达，不依赖这里的历史入口快照。
        model_recent_resolved = (
            recent_resolved if request.reply_to_continuation is not None else ()
        )
        selected = await self._select_initial_invocation(
            registration=registration,
            request=request,
            focus=focus,
            invocations=invocations,
        )

        # 确定性规则仍优先于 ServiceAgent，但规则的 SELECT 也必须经过同一 Attempt、目标、
        # 租约和 Handler 屏障。BLOCK 是明确的业务拒绝，不再伪装成一个空“成功响应”。
        routing_context = ServiceRoutingContext(
            definition=registration.definition,
            request=request,
            focus=focus,
            invocations=invocations,
            recent_runs=runs,
            pending_interactions=pending,
        )
        for rule_binding in registration.routing_rules:
            result = rule_binding.rule(routing_context)
            if inspect.isawaitable(result):
                result = await result
            if result.action is ServiceRoutingRuleAction.PASS:
                await self._repository.append_routing_decision(
                    ServiceRoutingDecision(
                        service_id=registration.definition.service_id,
                        service_version=registration.definition.version,
                        owner_id=request.owner_id,
                        scope_id=request.scope_id,
                        invocation_id=selected.id if selected is not None else None,
                        source=ServiceRoutingSource.RULE,
                        user_request=request.user_request,
                        reason=(
                            f"{rule_binding.name}: {result.reason}"
                            if result.reason
                            else f"{rule_binding.name}: pass"
                        ),
                    )
                )
                continue
            if result.action is ServiceRoutingRuleAction.BLOCK:
                await self._repository.append_routing_decision(
                    ServiceRoutingDecision(
                        service_id=registration.definition.service_id,
                        service_version=registration.definition.version,
                        owner_id=request.owner_id,
                        scope_id=request.scope_id,
                        invocation_id=selected.id if selected is not None else None,
                        source=ServiceRoutingSource.RULE,
                        user_request=request.user_request,
                        reason=f"{rule_binding.name}: {result.reason}",
                    )
                )
                error = ServiceErrorEnvelope(
                    error_kind=ServiceErrorKind.TARGET_REJECTED,
                    phase=ServiceExecutionPhase.TARGET_RESOLUTION,
                    message=result.reason,
                    execution_started=False,
                    retryable=False,
                    reason_code="routing_rule_blocked",
                )
                return ServiceErrorResponse(
                    service_id=request.service_id,
                    invocation_id=selected.id if selected is not None else None,
                    invocation_status=selected.status if selected is not None else None,
                    message=error.message,
                    error=error,
                )

            binding = self._catalog.capability(
                service_id=request.service_id,
                capability_id=result.capability_id or "",
            )
            dispatch = await self._invoke_capability(
                registration=registration,
                request=request,
                binding=binding,
                call=ServiceCapabilityToolCall(
                    invocation_id=result.invocation_id
                    or (selected.id if selected else None),
                    start_new_invocation=(
                        result.invocation_id is None and selected is None
                    ),
                    arguments=result.arguments or {},
                    reason=result.reason or f"selected by rule {rule_binding.name}",
                ),
                selected_invocation=selected,
                source=ServiceRoutingSource.RULE,
                tool_call_id=f"rule:{rule_binding.name}:{uuid4()}",
                model_usage=ExecutionUsage(),
                target_repair_round=0,
                for_agent=True,
            )
            return self._terminal_response_from_dispatch(
                dispatch,
                service_id=request.service_id,
            )

        available = await self._available_for_agent(
            registration=registration,
            request=request,
            selected=selected,
            invocations=invocations,
            runs=runs,
        )
        agent = self._agents[registration.definition.service_id]

        # ``request`` 是本次入站请求的永久审计事实，其中的 Continuation 证明用户是从哪一个
        # 待答项进入服务；``effective_request`` 则是同一次 ServiceAgent Run 后续动作可以
        # 使用的临时授权视图。ServiceInteraction 成功落盘后，入站 Continuation 已完成
        # 一次性使命，必须从后者清除。若继续把原始 ``request`` 传给后续 Capability，旧的
        # Confirmation 会像一张永久通行证一样被新参数再次采用。
        effective_request = request

        async def invoke_capability(
            binding: ServiceCapabilityBinding,
            call: ServiceCapabilityToolCall,
            tool_call_id: str,
            usage: ExecutionUsage,
            target_repair_round: int,
        ) -> CapabilityDispatchResult:
            return await self._invoke_capability(
                registration=registration,
                request=effective_request,
                binding=binding,
                call=call,
                selected_invocation=selected,
                source=ServiceRoutingSource.AI,
                tool_call_id=tool_call_id,
                model_usage=usage,
                target_repair_round=target_repair_round,
                for_agent=True,
            )

        async def resolve_interaction(
            interaction_id: str,
            response: ServiceInteractionResponse,
            reason: str,
            tool_call_id: str,
            usage: ExecutionUsage,
        ) -> CapabilityDispatchResult:
            nonlocal effective_request, selected
            dispatch = await self._resolve_interaction(
                registration=registration,
                request=effective_request,
                interaction_id=interaction_id,
                response=response,
                reason=reason,
                tool_call_id=tool_call_id,
                model_usage=usage,
            )
            response_value = self._terminal_response_from_dispatch(
                dispatch,
                service_id=request.service_id,
            )
            continuation = effective_request.reply_to_continuation
            resolved_interaction_id = (
                response_value.data.get("interaction_id")
                if isinstance(response_value, ServiceNoActionResponse)
                and response_value.reason_code == "service_interaction_resolved"
                and isinstance(response_value.data, dict)
                else None
            )
            if (
                isinstance(continuation, ServiceInteractionContinuation)
                and resolved_interaction_id == continuation.service_interaction_id
            ):
                # 只有 Repository 已经成功保存回答、Runtime 返回确定性成功 Dispatch 后才
                # 清除。校验失败、CAS 冲突或持久化异常都不会走到这里，用户仍可针对原待答项
                # 重试。``model_copy`` 只改变本轮内存对象，不改 Receipt 和原始审计请求。
                effective_request = effective_request.model_copy(
                    update={"reply_to_continuation": None}
                )
                logger.info(
                    json_log(
                        "service_agent_continuation_consumed",
                        request_id=request.request_id,
                        service_id=request.service_id,
                        interaction_id=resolved_interaction_id,
                        invocation_id=response_value.invocation_id,
                        original_continuation=request.reply_to_continuation.model_dump(
                            mode="json"
                        ),
                        effective_continuation=None,
                        reason_code="inbound_continuation_consumed_once",
                    )
                )
            if response_value.invocation_id is not None:
                resolved_invocation = await self._repository.get_invocation(
                    response_value.invocation_id,
                    owner_id=request.owner_id,
                )
                if resolved_invocation is not None:
                    self._validate_invocation_target(
                        registration=registration,
                        request=request,
                        invocation=resolved_invocation,
                    )
                    selected = resolved_invocation
            return dispatch

        async def request_input(
            input_request: Any,
            last_response: ServiceCapabilityResultResponse | None,
            _tool_call_id: str,
            _usage: ExecutionUsage,
        ) -> ServiceInteractionRequiredResponse:
            # ``service_request_user_input`` 表达的是“ServiceAgent 还没有足够事实来选择并
            # 调用 Capability”。这类交互发生在业务目标确定之前，因此不能因为会话当前
            # 恰好聚焦于一个旧 ``ServiceInvocation``，就把新问题错误挂到旧实例上。
            #
            # 只有已经成功执行过 Capability、且 ``last_response`` 明确给出真实实例时，
            # 后续补充问题才继承该实例。TargetPolicy 自己要求输入时，会通过 Decision 中的
            # ``invocation_id`` 走另一条确定性路径，不依赖这里的会话焦点。
            interaction_invocation = None
            if last_response is not None:
                interaction_invocation = await self._repository.get_invocation(
                    last_response.invocation_id,
                    owner_id=request.owner_id,
                )
                if interaction_invocation is None:
                    raise ServiceStateError(
                        "service invocation disappeared before input interaction"
                    )
            interaction = await self._create_input_interaction(
                registration=registration,
                request=request,
                invocation=interaction_invocation,
                prompt=input_request.prompt,
                reason=input_request.request_reason,
            )
            return self._interaction_response(
                request=request,
                interaction=interaction,
                invocation=interaction_invocation,
            )

        outcome = await agent.run(
            request=request,
            available_capabilities=available,
            focus=model_focus,
            invocations=invocations,
            recent_runs=runs,
            pending_interactions=pending,
            recent_resolved_interactions=model_recent_resolved,
            invoke_capability=invoke_capability,
            resolve_interaction=resolve_interaction,
            request_input=request_input,
        )
        # Outcome 自己携带的定位就是本轮唯一可信定位。不能因为会话当前恰好有焦点，就给
        # ERROR、普通 NoAction 或协议失败补入一个没有执行证据的 Invocation；否则 Lead 会
        # 把“存在这个实例”误读成“本轮已经在这个实例上成功执行”。
        return outcome.response

    async def invoke_internal(
        self,
        *,
        service_id: str,
        capability_id: str,
        owner_id: str,
        scope_id: str,
        arguments: dict[str, Any],
        thread_id: str | None = None,
        subject_id: str | None = None,
        invocation_id: str | None = None,
        run_id: str | None = None,
        parent_invocation_id: str | None = None,
        return_to_invocation_id: str | None = None,
        call_mode: ServiceCallMode = ServiceCallMode.AWAIT_RESULT,
        reason: str = "trusted internal service call",
    ) -> ServiceResponse:
        """由可信 Python 服务直接调用结构化 Capability，不经过另一个 LLM。

        该入口仍执行 exposure、Schema、owner、目标归属、availability、租约、深度和环
        校验。所谓“内部调用”只省略自然语言路由，不等于绕过安全边界。
        """

        request = ServiceRequest(
            service_id=service_id,
            owner_id=owner_id,
            scope_id=scope_id,
            user_request=f"内部结构化调用 {capability_id}",
            thread_id=thread_id,
            subject_id=subject_id,
            requested_invocation_id=invocation_id,
            parent_invocation_id=parent_invocation_id,
            return_to_invocation_id=return_to_invocation_id,
            call_mode=call_mode,
            internal_call=True,
        )
        registration = self._catalog.get(service_id)
        self._validate_service_exposure(registration, internal=True)
        binding = self._catalog.capability(
            service_id=service_id,
            capability_id=capability_id,
        )
        selected = (
            await self._repository.get_invocation(invocation_id, owner_id=owner_id)
            if invocation_id
            else None
        )
        dispatch = await self._invoke_capability(
            registration=registration,
            request=request,
            binding=binding,
            call=ServiceCapabilityToolCall(
                invocation_id=invocation_id,
                run_id=run_id,
                start_new_invocation=invocation_id is None,
                arguments=arguments,
                reason=reason,
            ),
            selected_invocation=selected,
            source=ServiceRoutingSource.SYSTEM,
            tool_call_id=f"internal:{request.request_id}",
            model_usage=ExecutionUsage(),
            target_repair_round=0,
            for_agent=False,
        )
        return self._terminal_response_from_dispatch(
            dispatch,
            service_id=service_id,
        )

    @staticmethod
    def _validate_service_exposure(
        registration: ServiceRegistration,
        *,
        internal: bool,
    ) -> None:
        exposure = registration.definition.exposure
        allowed = (
            {ServiceExposure.INTERNAL, ServiceExposure.LEAD_AND_INTERNAL}
            if internal
            else {ServiceExposure.LEAD, ServiceExposure.LEAD_AND_INTERNAL}
        )
        if exposure not in allowed:
            raise ServiceStateError("vertical service is not exposed to this caller")

    async def _load_state(
        self,
        *,
        registration: ServiceRegistration,
        request: ServiceRequest,
    ) -> tuple[
        ServiceFocus | None,
        tuple[ServiceInvocation, ...],
        tuple[ServiceCapabilityRun, ...],
        tuple[ServiceInteraction, ...],
        tuple[ServiceInteraction, ...],
    ]:
        focus, invocations, interactions = await asyncio.gather(
            self._repository.get_focus(
                owner_id=request.owner_id,
                scope_id=request.scope_id,
                service_id=request.service_id,
            ),
            self._repository.list_invocations(
                owner_id=request.owner_id,
                service_id=request.service_id,
                scope_id=request.scope_id,
                statuses=frozenset(
                    {
                        ServiceInvocationStatus.READY,
                        ServiceInvocationStatus.ROUTING,
                        ServiceInvocationStatus.ACTIVE,
                        ServiceInvocationStatus.WAITING_INTERACTION,
                        ServiceInvocationStatus.SUSPENDED,
                    }
                ),
                limit=100,
            ),
            self._repository.list_interactions(
                owner_id=request.owner_id,
                service_id=request.service_id,
                scope_id=request.scope_id,
                limit=100,
            ),
        )
        # 当前进程只装配一个活动 Definition 版本。项目明确不恢复旧版本运行，因此旧
        # ServiceInvocation/ServiceInteraction 不能混进当前 ServiceAgent 上下文，更不能
        # 因为数量刚好为一而被自动选中。
        invocations = tuple(
            item
            for item in invocations
            if item.service_version == registration.definition.version
        )
        interactions = tuple(
            item
            for item in interactions
            if item.service_version == registration.definition.version
        )
        pending = tuple(
            sorted(
                (
                    item
                    for item in interactions
                    if item.status is ServiceInteractionStatus.PENDING
                ),
                key=lambda item: (item.created_at, item.id),
            )
        )
        recent_resolved = tuple(
            item
            for item in interactions
            if item.status is ServiceInteractionStatus.RESOLVED
        )[:20]
        run_pages = await asyncio.gather(
            *(
                self._repository.list_runs(
                    owner_id=request.owner_id,
                    invocation_id=invocation.id,
                    limit=registration.definition.agent.max_recent_runs,
                )
                for invocation in invocations
            )
        )
        runs = tuple(item for page in run_pages for item in page)
        continuation = request.reply_to_continuation
        if isinstance(continuation, WorkflowInteractionContinuation) and all(
            item.id != continuation.capability_run_id for item in runs
        ):
            # 普通历史列表按每个 Invocation 的最近数量分页；一个仍在等待用户的 Primary
            # Run 可能因同实例后来产生多个辅助 Run 而落在窗口外。Continuation 已明确
            # 指向它时必须额外读取，再用当前版本、owner/scope 下的 Invocation 白名单
            # 复核，不能让动态 Schema 因分页恰好遗漏而错误失败，也不能绕过隔离混入别
            # 的服务实例。
            referenced_run = await self._repository.get_run(
                continuation.capability_run_id,
                owner_id=request.owner_id,
            )
            valid_invocation_ids = {item.id for item in invocations}
            if (
                referenced_run is not None
                and referenced_run.invocation_id in valid_invocation_ids
                and referenced_run.invocation_id == continuation.service_invocation_id
            ):
                runs = (*runs, referenced_run)
        runs = tuple(
            sorted(runs, key=lambda item: (item.updated_at, item.id), reverse=True)
        )
        return focus, invocations, runs, pending, recent_resolved

    async def _select_initial_invocation(
        self,
        *,
        registration: ServiceRegistration,
        request: ServiceRequest,
        focus: ServiceFocus | None,
        invocations: tuple[ServiceInvocation, ...],
    ) -> ServiceInvocation | None:
        if request.requested_invocation_id is not None:
            value = await self._repository.get_invocation(
                request.requested_invocation_id,
                owner_id=request.owner_id,
            )
            if value is None:
                raise ServiceStateError("requested service invocation is unavailable")
            self._validate_invocation_target(
                registration=registration,
                request=request,
                invocation=value,
            )
            return value
        if request.subject_id is not None:
            matching = [
                item for item in invocations if item.subject_id == request.subject_id
            ]
            if len(matching) == 1:
                return matching[0]
            if focus is not None:
                focused = next(
                    (item for item in matching if item.id == focus.invocation_id),
                    None,
                )
                if focused is not None:
                    return focused
            # 多个同主体实例也不能靠“最近更新”静默选择。ServiceAgent 会看见全部真实
            # ID，并应在没有明确线索时创建选择交互。
            return None
        if focus is not None:
            focused = next(
                (item for item in invocations if item.id == focus.invocation_id),
                None,
            )
            if focused is not None:
                return focused
        return invocations[0] if len(invocations) == 1 else None

    async def _available_for_agent(
        self,
        *,
        registration: ServiceRegistration,
        request: ServiceRequest,
        selected: ServiceInvocation | None,
        invocations: tuple[ServiceInvocation, ...],
        runs: tuple[ServiceCapabilityRun, ...],
    ) -> tuple[ServiceCapabilityBinding, ...]:
        targets: tuple[ServiceInvocation | None, ...]
        if selected is not None:
            targets = (selected,)
        elif invocations:
            targets = (*invocations, None)
        else:
            targets = (None,)
        available_ids: set[str] = set()
        ordered: list[ServiceCapabilityBinding] = []
        for target in targets:
            target_runs = tuple(
                item
                for item in runs
                if target is not None and item.invocation_id == target.id
            )
            bindings = await self._catalog.available_capabilities(
                registration=registration,
                invocation=target,
                recent_runs=target_runs,
                request=request,
                for_agent=True,
            )
            for binding in bindings:
                capability_id = binding.definition.capability_id
                if capability_id not in available_ids:
                    available_ids.add(capability_id)
                    ordered.append(binding)
        return tuple(ordered)

    async def _apply_capability_target_policy(
        self,
        *,
        registration: ServiceRegistration,
        request: ServiceRequest,
        binding: ServiceCapabilityBinding,
        call: ServiceCapabilityToolCall,
        selected_invocation: ServiceInvocation | None,
        resolved_subject_id: str | None,
    ) -> TargetPolicyDecision:
        """在任何运行状态写入前应用领域的目标选择策略。

        ServiceAgent 可以判断用户意图，但它同时填写的业务 Action、``invocation_id``、
        ``run_id`` 和 ``start_new_invocation`` 可能互相矛盾。本方法重新读取当前服务状态，
        让领域策略只返回可信目标，再把目标合并回原调用。策略无法改写业务参数、确认 ID
        或理由；因此通过这里修正目标不会形成第二条隐蔽的业务输入通道。

        策略必须返回六种 ``TargetPolicyDecision`` 之一。需要模型修正、请求用户选择、
        当前无需执行和不可重试拒绝都成为显式数据，不再用同一个异常同时表达不同出口。
        """

        policy = binding.target_policy
        if policy is None:
            return ResolvedTargetDecision(
                target=ServiceCapabilityTarget(
                    subject_id=resolved_subject_id,
                    invocation_id=call.invocation_id,
                    run_id=call.run_id,
                    start_new_invocation=call.start_new_invocation,
                ),
                reason_code=TargetReasonCode.UNIQUE_ACTIVE_RUN,
                state_fingerprint=_stable_fingerprint(
                    {
                        "invocation_id": call.invocation_id,
                        "run_id": call.run_id,
                        "start_new_invocation": call.start_new_invocation,
                        "subject_id": resolved_subject_id,
                    }
                ),
            )

        current_focus, invocations, runs, _pending, _resolved = await self._load_state(
            registration=registration,
            request=request,
        )
        refreshed_selected = None
        if selected_invocation is not None:
            refreshed_selected = next(
                (item for item in invocations if item.id == selected_invocation.id),
                None,
            )
        if refreshed_selected is None and current_focus is not None:
            # ServiceAgent 可以先回答一项服务级 SELECTION，再在同一次 run 中调用业务
            # Capability。``_resolve_interaction`` 已经把新焦点持久化，但 handle() 开头的
            # selected 快照仍是旧值；这里必须采用刚重新读取的当前焦点，否则目标策略会
            # 再次认为多个 Primary Run 无法区分，重复创建同一选择交互。
            refreshed_selected = next(
                (
                    item
                    for item in invocations
                    if item.id == current_focus.invocation_id
                ),
                None,
            )
        context = ServiceCapabilityTargetContext(
            service_definition=registration.definition,
            definition=binding.definition,
            request=request,
            call=call,
            selected_invocation=refreshed_selected,
            invocations=invocations,
            recent_runs=runs,
            resolved_subject_id=resolved_subject_id,
        )
        decision = policy(context)
        if inspect.isawaitable(decision):
            decision = await decision
        # TypeAdapter 同时校验判别字段和每种 Decision 的必填结束信息。策略实现返回普通
        # dict 或缺字段对象属于代码缺陷，不得包装成模型可修正错误。
        normalized_decision = TARGET_POLICY_DECISION_ADAPTER.validate_python(decision)
        target_subject_id: str | None = None
        if isinstance(normalized_decision, ResolvedTargetDecision):
            target_subject_id = normalized_decision.target.subject_id
            subject_mismatch = (
                resolved_subject_id is not None
                and target_subject_id != resolved_subject_id
            ) or (
                request.subject_id is not None
                and target_subject_id != request.subject_id
            )
            missing_required_subject = (
                binding.definition.requires_subject and target_subject_id is None
            )
        else:
            subject_mismatch = False
            missing_required_subject = False
        if subject_mismatch or missing_required_subject:
            # TargetPolicy 是领域代码，但仍不能获得绕过 Runtime 主体屏障的特殊权限。
            # start 必须回传 resolver 解析出的主体；后续 Action 必须回传真实旧实例主体。
            # 公共层只核对 ID，不在这里读取客户档案或其它领域文档。
            return TargetRejectedDecision(
                reason_code=(TargetReasonCode.CAPABILITY_SUBJECT_INVOCATION_MISMATCH),
                state_fingerprint=_stable_fingerprint(
                    {
                        "policy_state": normalized_decision.state_fingerprint,
                        "request_subject_id": request.subject_id,
                        "resolved_subject_id": resolved_subject_id,
                        "target_subject_id": target_subject_id,
                        "requires_subject": binding.definition.requires_subject,
                    }
                ),
                public_message=(
                    "本次业务主体与服务目标不一致或缺失，系统已在执行业务操作前拒绝。"
                ),
                operator_summary=(
                    "TargetPolicy 没有返回 required subject，或其 subject_id 与 "
                    "ServiceRequest / subject_resolver 结果不一致。"
                ),
                allowed_next_actions=("重新提交当前主体的业务请求",),
            )
        return normalized_decision

    @staticmethod
    def _resolve_capability_subject(
        *,
        binding: ServiceCapabilityBinding,
        capability_input: dict[str, Any],
        request_subject_id: str | None,
    ) -> str | None:
        """从已校验业务输入确定本次执行的唯一主体。

        没有配置 ``subject_resolver`` 的 Capability 继续使用可信 ``ServiceRequest`` 的
        ``subject_id``。一旦配置了解析器，Runtime 就不再从用户自由文本、焦点或 Handler
        返回值猜主体。解析器必须同步且确定；Action 本身显式选择主体时返回非空字符串，
        不重新选择主体的后续 Action 可以返回 None，再由 TargetPolicy 从真实旧实例回传。
        """

        resolver = binding.subject_resolver
        if resolver is None:
            return request_subject_id
        resolved = resolver(
            ServiceCapabilitySubjectContext(
                definition=binding.definition,
                capability_input=dict(capability_input),
            )
        )
        if inspect.isawaitable(resolved):
            raise TypeError("capability subject_resolver must be synchronous")
        if resolved is None:
            # ``requires_subject`` 的最终非空检查不能放在这里。否则一个同时支持 start 和
            # respond 的 Capability 会被迫让 respond 重复填写 customer_id，反而把已有
            # Invocation 的可信主体重新交给模型。TargetPolicy 返回 Resolved 后会统一检查。
            return None
        if not isinstance(resolved, str) or not resolved.strip():
            raise ServiceStateError(
                "capability subject_resolver did not return a non-empty subject ID"
            )
        normalized = resolved.strip()
        if request_subject_id is not None and request_subject_id != normalized:
            raise CapabilitySubjectMismatchError(
                "capability input subject does not match trusted request subject"
            )
        return normalized

    async def _save_attempt_updates(
        self,
        attempt: ServiceCapabilityAttempt,
        **updates: Any,
    ) -> ServiceCapabilityAttempt:
        """用 CAS 推进一次 Attempt；长期 Run 不参与本次调用阶段计时。"""

        proposed = _validated_copy(
            attempt,
            **updates,
            revision=attempt.revision + 1,
            updated_at=utc_now(),
        )
        return await self._repository.save_attempt(
            proposed,
            expected_revision=attempt.revision,
        )

    @staticmethod
    def _error_kind_for_phase(phase: ServiceExecutionPhase) -> ServiceErrorKind:
        """用发生阶段分类，不根据异常字符串猜测。"""

        return {
            ServiceExecutionPhase.INPUT_VALIDATION: (
                ServiceErrorKind.CAPABILITY_INPUT_VALIDATION
            ),
            ServiceExecutionPhase.TARGET_RESOLUTION: ServiceErrorKind.TARGET_REJECTED,
            ServiceExecutionPhase.AUTHORIZATION: ServiceErrorKind.AUTHORIZATION,
            ServiceExecutionPhase.CONFIRMATION: ServiceErrorKind.CONFIRMATION,
            ServiceExecutionPhase.LEASE_ACQUISITION: ServiceErrorKind.LEASE_CONFLICT,
            ServiceExecutionPhase.HANDLER_EXECUTION: (
                ServiceErrorKind.HANDLER_EXECUTION
            ),
            # WORKFLOW_COMMIT 表示领域 Task/Interaction 写入已经开始或完成；它不是服务层
            # Receipt/Run 的提交错误。仍归到 Handler 执行类别，再由 Probe 判断真实 Task，
            # 避免把领域写入误报成一个可重试的普通服务状态冲突。
            ServiceExecutionPhase.WORKFLOW_COMMIT: (ServiceErrorKind.HANDLER_EXECUTION),
            ServiceExecutionPhase.RESULT_VALIDATION: (
                ServiceErrorKind.CAPABILITY_RESULT_VALIDATION
            ),
            ServiceExecutionPhase.SERVICE_STATE_COMMIT: (
                ServiceErrorKind.SERVICE_STATE_COMMIT
            ),
        }.get(phase, ServiceErrorKind.INTERNAL_ERROR)

    @staticmethod
    def _workflow_continuation(
        *,
        invocation: ServiceInvocation,
        run: ServiceCapabilityRun,
        workflow_task_id: str | None,
        pending_interaction_ids: tuple[str, ...],
    ) -> WorkflowInteractionContinuation | None:
        """只有真实待答项存在时才生成 Workflow Continuation。"""

        if not workflow_task_id or not pending_interaction_ids:
            return None
        return WorkflowInteractionContinuation(
            service_invocation_id=invocation.id,
            capability_run_id=run.id,
            workflow_task_id=workflow_task_id,
            workflow_interaction_ids=pending_interaction_ids,
        )

    async def _invoke_capability(
        self,
        *,
        registration: ServiceRegistration,
        request: ServiceRequest,
        binding: ServiceCapabilityBinding,
        call: ServiceCapabilityToolCall,
        selected_invocation: ServiceInvocation | None,
        source: ServiceRoutingSource,
        tool_call_id: str,
        model_usage: ExecutionUsage,
        target_repair_round: int,
        for_agent: bool,
    ) -> CapabilityDispatchResult:
        """执行一次 Capability Tool Call，并把所有预期结论收口成 Dispatch。

        本方法是“短期 Attempt”与“长期 Workflow Run”的分界。执行前错误只结束 Attempt；
        Handler 开始后的异常必须结合 Workflow Probe 对账，绝不再用捕获到的异常文本直接把
        Primary Run 标为 ``FAILED``。
        """

        attempt_tool_call_id = (
            tool_call_id
            if len(tool_call_id) <= 256
            else "sha256:" + hashlib.sha256(tool_call_id.encode("utf-8")).hexdigest()
        )
        attempt = ServiceCapabilityAttempt(
            request_id=request.request_id,
            owner_id=request.owner_id,
            scope_id=request.scope_id,
            service_id=registration.definition.service_id,
            service_version=registration.definition.version,
            capability_id=binding.definition.capability_id,
            capability_version=binding.definition.version,
            tool_call_id=attempt_tool_call_id,
            source=source,
            arguments_fingerprint=_stable_fingerprint(call.arguments),
        )
        try:
            attempt = await self._repository.create_attempt(attempt)
        except ServiceConflictError:
            existing = await self._repository.get_attempt_by_tool_call(
                owner_id=request.owner_id,
                request_id=request.request_id,
                capability_id=binding.definition.capability_id,
                tool_call_id=attempt_tool_call_id,
            )
            if existing is None:
                raise
            error = ServiceErrorEnvelope(
                error_kind=ServiceErrorKind.SERVICE_STATE_COMMIT,
                phase=existing.phase,
                message="同一个 Capability Tool Call 已经被处理，本轮不会重复执行。",
                execution_started=existing.execution_started,
                retryable=False,
                attempt_id=existing.id,
                reason_code="duplicate_capability_tool_call",
            )
            if existing.execution_started:
                return CapabilityIncompleteDispatch(
                    response=ServiceIncompleteResponse(
                        service_id=request.service_id,
                        invocation_id=existing.invocation_id,
                        capability_run_id=existing.capability_run_id,
                        workflow_task_id=existing.workflow_task_id,
                        message=error.message,
                        error=error,
                        request_has_prior_execution=True,
                    )
                )
            return CapabilityErrorDispatch(
                response=ServiceErrorResponse(
                    service_id=request.service_id,
                    invocation_id=existing.invocation_id,
                    message=error.message,
                    error=error,
                )
            )

        # Runtime 才是模型输入和权威 input_model 的最终执行边界。ServiceAgent 只检查公共
        # Tool 外壳，因此浅层模型字段错误、转换结果错误和原有权威字段错误都会先留下
        # REJECTED Attempt，再决定是否允许模型修正。内部调用和确定性 Rule 已经提交权威
        # Capability 输入，不经过仅供 LLM 使用的转换器。
        model_arguments = json.loads(
            json.dumps(call.arguments, ensure_ascii=False, default=str)
        )
        authoritative_arguments = call.arguments
        conversion: ServiceCapabilityModelInputConversion | None = None
        validation_contract = "authoritative_input"
        adapter_identity = _callable_identity(binding.model_input_adapter)
        conversion_state_diagnostic: dict[str, Any] | None = None

        async def reject_conversion_failure(
            exc: Exception,
            *,
            reason_code: str,
            diagnostic: dict[str, Any],
        ) -> CapabilityErrorDispatch:
            """把转换器或可信状态装配错误确定性结束在 Handler 之前。

            这类错误不是模型改写字段可以解决的问题。如果错误来自 Runtime 注入的 ID、
            Action 或固定回答类型，却仍返回 ``REPAIR_REQUIRED``，模型会反复生成同一份
            业务值直到预算耗尽，同时掩盖真正的服务端实现缺陷。
            """

            nonlocal attempt
            error = ServiceErrorEnvelope(
                error_kind=ServiceErrorKind.INTERNAL_ERROR,
                phase=ServiceExecutionPhase.INPUT_VALIDATION,
                message="模型输入转换发生内部错误，未执行业务操作。",
                execution_started=False,
                retryable=False,
                attempt_id=attempt.id,
                reason_code=reason_code,
            )
            attempt = await self._save_attempt_updates(
                attempt,
                status=ServiceCapabilityAttemptStatus.REJECTED,
                phase=ServiceExecutionPhase.INPUT_VALIDATION,
                retryable=False,
                error_kind=error.error_kind,
                error_code=reason_code,
                error_summary=error.message,
                completed_at=utc_now(),
            )
            logger.error(
                json_log(
                    "service_capability_model_input_conversion_failed",
                    request_id=request.request_id,
                    service_id=registration.definition.service_id,
                    capability_id=binding.definition.capability_id,
                    attempt_id=attempt.id,
                    tool_call_id=attempt_tool_call_id,
                    adapter=adapter_identity,
                    model_input=model_arguments,
                    capability_tool_call=call.model_dump(mode="json"),
                    model_input_schema=(
                        binding.model_input_json_schema()
                        if binding.has_model_input_adapter
                        else None
                    ),
                    authoritative_input_schema=(
                        binding.definition.input_json_schema()
                    ),
                    service_request=request.model_dump(mode="json"),
                    selected_invocation=(
                        selected_invocation.model_dump(mode="json")
                        if selected_invocation is not None
                        else None
                    ),
                    conversion_state=conversion_state_diagnostic,
                    diagnostic=diagnostic,
                    exception=exception_diagnostic(exc),
                    execution_started=False,
                )
            )
            return CapabilityErrorDispatch(
                response=ServiceErrorResponse(
                    service_id=request.service_id,
                    invocation_id=(
                        selected_invocation.id
                        if selected_invocation is not None
                        else None
                    ),
                    message=error.message,
                    error=error,
                )
            )

        try:
            use_model_input_adapter = (
                source is ServiceRoutingSource.AI
                and for_agent
                and binding.has_model_input_adapter
            )
            if use_model_input_adapter:
                model_input_model = binding.model_input_model
                model_input_adapter = binding.model_input_adapter
                if model_input_model is None or model_input_adapter is None:
                    # ``ServiceCapabilityBinding.__post_init__()`` 已拒绝不成对绑定；这里仍保留
                    # 运行时围栏，防止以后通过不安全反序列化或对象替换绕过装配校验。
                    return await reject_conversion_failure(
                        RuntimeError("model input binding is incomplete"),
                        reason_code="model_input_binding_incomplete",
                        diagnostic={"binding_key": binding.definition.key},
                    )

                validation_contract = "model_input"
                validated_model_input = model_input_model.model_validate(call.arguments)

                try:
                    (
                        current_focus,
                        current_invocations,
                        current_runs,
                        current_pending_interactions,
                        _,
                    ) = await self._load_state(
                        registration=registration,
                        request=request,
                    )
                    # 转换器只能读取这份由 Runtime 统一加载的快照。失败日志必须保留同一
                    # 现场，否则只能看到“找不到 Interaction”，却无法确认当时实际有哪些
                    # Run 和待答项。ServiceAgent 的完整模型消息通过相同 request_id 和
                    # tool_call_id 记录在选择日志中；这里不复制另一份可能很大的消息历史。
                    conversion_state_diagnostic = {
                        "focus": (
                            current_focus.model_dump(mode="json")
                            if current_focus is not None
                            else None
                        ),
                        "invocations": [
                            item.model_dump(mode="json")
                            for item in current_invocations
                        ],
                        "recent_runs": [
                            item.model_dump(mode="json") for item in current_runs
                        ],
                        "pending_interactions": [
                            item.model_dump(mode="json")
                            for item in current_pending_interactions
                        ],
                    }
                    current_selected = (
                        next(
                            (
                                item
                                for item in current_invocations
                                if selected_invocation is not None
                                and item.id == selected_invocation.id
                            ),
                            None,
                        )
                        if selected_invocation is not None
                        else None
                    )
                    candidate_conversion = model_input_adapter(
                        ServiceCapabilityModelInputContext(
                            service_definition=registration.definition,
                            definition=binding.definition,
                            request=request,
                            focus=current_focus,
                            invocations=current_invocations,
                            recent_runs=current_runs,
                            pending_interactions=current_pending_interactions,
                            selected_invocation=current_selected,
                            model_input=validated_model_input,
                        )
                    )
                    if inspect.isawaitable(candidate_conversion):
                        raise TypeError(
                            "model input adapter must be synchronous and side-effect free"
                        )
                    if not isinstance(
                        candidate_conversion,
                        ServiceCapabilityModelInputConversion,
                    ):
                        raise TypeError(
                            "model input adapter must return "
                            "ServiceCapabilityModelInputConversion"
                        )
                    conversion = candidate_conversion
                    authoritative_arguments = conversion.capability_input
                except Exception as exc:
                    return await reject_conversion_failure(
                        exc,
                        reason_code="model_input_conversion_failed",
                        diagnostic={
                            "model_input_model": (
                                f"{model_input_model.__module__}."
                                f"{model_input_model.__qualname__}"
                            ),
                            "adapter": adapter_identity,
                        },
                    )

                validation_contract = "authoritative_after_model_input_conversion"

            normalized_arguments = binding.definition.normalize_input(
                authoritative_arguments
            )
        except ValidationError as exc:
            # ``ctx`` 可能含有 ValueError 等不能直接编码成 JSON 的对象。这里用 ``default=str``
            # 只解决日志/ToolMessage 的序列化问题，不删除任何字段，也不隐藏原始输入。
            pydantic_errors = json.loads(
                json.dumps(
                    exc.errors(include_url=True, include_input=True),
                    ensure_ascii=False,
                    default=str,
                )
            )
            authoritative_rejected_arguments = json.loads(
                json.dumps(
                    authoritative_arguments,
                    ensure_ascii=False,
                    default=str,
                )
            )
            location_mapper: Callable[
                [tuple[str | int, ...]], tuple[str | int, ...] | None
            ] | None = None
            validation_arguments: dict[str, Any] | None = None
            validation_source_model = binding.definition.input_model
            if validation_contract == "model_input":
                input_model = binding.model_input_model
                if input_model is None:
                    return await reject_conversion_failure(
                        RuntimeError("model input model disappeared during validation"),
                        reason_code="model_input_binding_incomplete",
                        diagnostic={"validation_contract": validation_contract},
                    )
                input_schema = binding.model_input_json_schema()
                rejected_arguments = model_arguments
                validation_source_model = input_model
            elif conversion is not None:
                # 权威 Model 的每条错误都必须能回到模型真实见过的路径；Runtime 注入字段
                # 或无法映射的内部路径不能伪装成模型参数错误。
                authoritative_locations = tuple(
                    _actual_validation_location(
                        authoritative_rejected_arguments,
                        tuple(item.get("loc", ())),
                        error_type=str(item.get("type") or "validation_error"),
                    )
                    for item in exc.errors(
                        include_url=False,
                        include_input=False,
                    )
                )
                unrepairable_locations = tuple(
                    location
                    for location in authoritative_locations
                    if conversion.is_runtime_controlled(location)
                    or conversion.model_path_for(location) is None
                )
                if unrepairable_locations:
                    return await reject_conversion_failure(
                        exc,
                        reason_code="converted_authoritative_input_invalid",
                        diagnostic={
                            "validation_contract": validation_contract,
                            "authoritative_input": authoritative_rejected_arguments,
                            "runtime_controlled_paths": (
                                conversion.runtime_controlled_paths
                            ),
                            "unrepairable_locations": unrepairable_locations,
                            "path_mappings": [
                                {
                                    "model_prefix": item.model_prefix,
                                    "capability_prefix": item.capability_prefix,
                                }
                                for item in conversion.path_mappings
                            ],
                            "pydantic_errors": pydantic_errors,
                        },
                    )
                input_model = binding.model_input_model
                if input_model is None:
                    return await reject_conversion_failure(
                        RuntimeError("model input model disappeared after conversion"),
                        reason_code="model_input_binding_incomplete",
                        diagnostic={"validation_contract": validation_contract},
                    )
                input_schema = binding.model_input_json_schema()
                rejected_arguments = model_arguments
                validation_arguments = authoritative_rejected_arguments
                location_mapper = conversion.model_path_for
            else:
                input_model = binding.definition.input_model
                input_schema = binding.definition.input_json_schema()
                rejected_arguments = authoritative_rejected_arguments
            field_errors = _normalized_validation_fields(
                exc,
                input_schema=input_schema,
                rejected_arguments=rejected_arguments,
                validation_arguments=validation_arguments,
                location_mapper=location_mapper,
            )
            normalized_field_errors = [
                item.model_dump(mode="json") for item in field_errors
            ]
            attempt = await self._save_attempt_updates(
                attempt,
                status=ServiceCapabilityAttemptStatus.REJECTED,
                phase=ServiceExecutionPhase.INPUT_VALIDATION,
                retryable=True,
                error_kind=ServiceErrorKind.CAPABILITY_INPUT_VALIDATION,
                error_code=(
                    "capability_model_input_validation"
                    if validation_contract == "model_input"
                    else "capability_input_validation"
                ),
                error_summary="Capability 输入字段未通过当前输入合同校验。",
                field_paths=tuple(item.path for item in field_errors),
                completed_at=utc_now(),
            )
            # 这是模型输入或权威输入第一次被完整校验的位置，也是最适合完整记录问题的
            # 位置。用户已经明确要求以定位问题为最高优先级，因此这里主动记录用户原话、
            # 模型输入、转换后的权威输入、输入 Schema、Pydantic 原始错误正文和堆栈。
            # 这些内容可能包含客户健康、收入、保单等敏感业务数据，生产环境必须据此限制
            # ``debug.log`` 的读取权限、保存时长和外发范围；代码本身不再做脱敏或裁剪。
            full_diagnostic = {
                "service_request": request.model_dump(mode="json"),
                "selected_invocation": (
                    selected_invocation.model_dump(mode="json")
                    if selected_invocation is not None
                    else None
                ),
                "capability_tool_call": call.model_dump(mode="json"),
                "routing_source": source.value,
                "target_repair_round": target_repair_round,
                "called_for_service_agent": for_agent,
                "model_usage": model_usage.model_dump(mode="json"),
                "validation_contract": validation_contract,
                "model_input": model_arguments,
                "model_input_adapter": adapter_identity,
                "authoritative_input": authoritative_rejected_arguments,
                "conversion": (
                    {
                        "path_mappings": [
                            {
                                "model_prefix": item.model_prefix,
                                "capability_prefix": item.capability_prefix,
                            }
                            for item in conversion.path_mappings
                        ],
                        "runtime_controlled_paths": (
                            conversion.runtime_controlled_paths
                        ),
                    }
                    if conversion is not None
                    else None
                ),
                "validation_input_model": (
                    f"{validation_source_model.__module__}."
                    f"{validation_source_model.__qualname__}"
                ),
                "input_model": (
                    f"{validation_source_model.__module__}."
                    f"{validation_source_model.__qualname__}"
                ),
                "model_feedback_input_model": (
                    f"{input_model.__module__}.{input_model.__qualname__}"
                ),
                "input_schema": input_schema,
                "pydantic_exception_type": type(exc).__name__,
                "pydantic_exception_repr": repr(exc),
                "pydantic_exception_text": str(exc),
                "pydantic_errors": pydantic_errors,
                "normalized_field_errors": normalized_field_errors,
            }
            logger.warning(
                json_log(
                    "capability_input_validation_rejected_before_execution",
                    request_id=request.request_id,
                    service_id=registration.definition.service_id,
                    capability_id=binding.definition.capability_id,
                    attempt_id=attempt.id,
                    tool_call_id=attempt_tool_call_id,
                    validation_error_count=exc.error_count(),
                    reported_field_error_count=len(field_errors),
                    execution_started=False,
                    full_diagnostic=full_diagnostic,
                    exception=exception_diagnostic(exc),
                )
            )
            payload = {
                "error_kind": ServiceErrorKind.CAPABILITY_INPUT_VALIDATION.value,
                "phase": ServiceExecutionPhase.INPUT_VALIDATION.value,
                "execution_started": False,
                "retryable": True,
                "attempt_id": attempt.id,
                "validation_contract": validation_contract,
                "validation_error_count": exc.error_count(),
                "reported_field_error_count": len(field_errors),
                "field_errors": normalized_field_errors,
                # 下面三项只在 ServiceAgent 内部修正回路中使用。完整返回后，下一轮模型既能
                # 查看项目归一化建议，也能看到 Pydantic 对具体原值给出的真实错误。
                "rejected_arguments": rejected_arguments,
                # 下一轮模型只应继续填写浅层模型合同。转换后的深层权威对象完整保存在
                # ``full_diagnostic``，不能再作为一份可复制的旧答案塞进修正 ToolMessage。
                # 原始 Pydantic 明细仍按诊断完整性要求保留；实际修改位置以已经映射回模型
                # Schema 的 ``field_errors`` 为准。
                "pydantic_error_text": str(exc),
                "pydantic_errors": pydantic_errors,
                "instruction": (
                    "请重新调用同一个 Capability Tool，并提交包含 capability_input 和 "
                    "selection_reason 的完整参数。只修改模型侧 capability_input 中"
                    " field_errors 指向的字段，并逐项执行 required_action；"
                    "使用绝对 path 或 json_pointer 定位字段，保留 preserve_paths，只使用 "
                    "allowed_fields_at_parent，并依据 expected_shape 重建。不要只提交局部补丁，"
                    "也不要猜测 Invocation、Run 或 Interaction ID。"
                ),
            }
            semantic_repair_signature = {
                "error_kind": ServiceErrorKind.CAPABILITY_INPUT_VALIDATION.value,
                "capability_id": binding.definition.capability_id,
                # 只使用字段位置、稳定错误码和修正动作识别“是否还是同一个问题”。原始值、
                # Attempt ID 与异常文字每轮都可能不同，若把它们放进指纹，模型连续把 reason
                # 放错层级也会被误判为三个互不相关的新错误。
                "field_errors": [
                    {
                        "path": item.path,
                        "code": item.code,
                        "required_action": item.required_action.value,
                    }
                    for item in field_errors
                ],
            }
            return CapabilityRepairRequiredDispatch(
                repair_kind=ServiceRepairKind.INPUT,
                payload=payload,
                fingerprint=_stable_fingerprint(semantic_repair_signature),
            )

        if conversion is not None:
            # 该日志同时保存模型输入与成功通过权威 Model 的规范化结果，便于排查转换器是否
            # 注入了错误 ID 或改变了业务值。它不会替代 Attempt；后续 TargetPolicy、租约和
            # Handler 仍按原执行链继续。
            logger.info(
                json_log(
                    "service_capability_model_input_converted",
                    request_id=request.request_id,
                    service_id=registration.definition.service_id,
                    capability_id=binding.definition.capability_id,
                    attempt_id=attempt.id,
                    tool_call_id=attempt_tool_call_id,
                    adapter=adapter_identity,
                    model_input=model_arguments,
                    authoritative_input=normalized_arguments,
                    path_mappings=[
                        {
                            "model_prefix": item.model_prefix,
                            "capability_prefix": item.capability_prefix,
                        }
                        for item in conversion.path_mappings
                    ],
                    runtime_controlled_paths=conversion.runtime_controlled_paths,
                    execution_started=False,
                )
            )

        call = ServiceCapabilityToolCall(
            invocation_id=call.invocation_id,
            run_id=call.run_id,
            confirmation_interaction_id=call.confirmation_interaction_id,
            start_new_invocation=call.start_new_invocation,
            arguments=normalized_arguments,
            reason=call.reason,
        )
        # ``policy_call`` 保留模型原始目标断言。首次 Decision 会把可信目标写回 ``call``；
        # 取得租约后再次执行 TargetPolicy 时，仍必须从原始断言和最新 Repository 状态重新
        # 判断，不能把第一次策略给出的目标伪装成模型原本就提供的输入。
        policy_call = call

        try:
            resolved_subject_id = self._resolve_capability_subject(
                binding=binding,
                capability_input=normalized_arguments,
                request_subject_id=request.subject_id,
            )
            decision = await self._apply_capability_target_policy(
                registration=registration,
                request=request,
                binding=binding,
                call=call,
                selected_invocation=selected_invocation,
                resolved_subject_id=resolved_subject_id,
            )
        except Exception as exc:
            subject_resolution_rejected = isinstance(exc, ServiceStateError)
            error = ServiceErrorEnvelope(
                error_kind=(
                    ServiceErrorKind.TARGET_REJECTED
                    if subject_resolution_rejected
                    else ServiceErrorKind.INTERNAL_ERROR
                ),
                phase=ServiceExecutionPhase.TARGET_RESOLUTION,
                message=(
                    "本次业务参数中的主体与可信请求主体不一致，未执行业务操作。"
                    if subject_resolution_rejected
                    else "服务目标判断发生内部错误，未执行业务操作。"
                ),
                execution_started=False,
                retryable=False,
                attempt_id=attempt.id,
                reason_code=(
                    TargetReasonCode.CAPABILITY_SUBJECT_INVOCATION_MISMATCH.value
                    if subject_resolution_rejected
                    else "target_policy_internal_error"
                ),
            )
            attempt = await self._save_attempt_updates(
                attempt,
                status=ServiceCapabilityAttemptStatus.REJECTED,
                phase=ServiceExecutionPhase.TARGET_RESOLUTION,
                error_kind=error.error_kind,
                error_code=error.reason_code,
                error_summary=error.message,
                completed_at=utc_now(),
            )
            logger.error(
                json_log(
                    "target_policy_failed_before_execution",
                    error_id=error.error_id,
                    attempt_id=attempt.id,
                    service_id=request.service_id,
                    capability_id=binding.definition.capability_id,
                    capability_input=normalized_arguments,
                    request_subject_id=request.subject_id,
                    exception=exception_diagnostic(exc),
                )
            )
            return CapabilityErrorDispatch(
                response=ServiceErrorResponse(
                    service_id=request.service_id,
                    message=error.message,
                    error=error,
                )
            )

        await self._record_decision(
            registration=registration,
            request=request,
            source=source,
            binding=binding,
            call=call,
            invocation=None,
            run=None,
            tool_call_id=tool_call_id,
            model_usage=model_usage,
            target_decision=decision,
            target_repair_round=target_repair_round,
        )

        if isinstance(decision, RepairTargetDecision):
            attempt = await self._save_attempt_updates(
                attempt,
                status=ServiceCapabilityAttemptStatus.REJECTED,
                phase=ServiceExecutionPhase.TARGET_RESOLUTION,
                retryable=True,
                error_kind=ServiceErrorKind.TARGET_REJECTED,
                error_code=decision.reason_code.value,
                error_summary="目标字段与真实服务状态不一致，需要有界修正。",
                completed_at=utc_now(),
            )
            payload = {
                "error_kind": "target_repair_required",
                "phase": ServiceExecutionPhase.TARGET_RESOLUTION.value,
                "execution_started": False,
                "retryable": True,
                "attempt_id": attempt.id,
                "reason_code": decision.reason_code.value,
                "repair": decision.repair.model_dump(mode="json"),
            }
            return CapabilityRepairRequiredDispatch(
                repair_kind=ServiceRepairKind.TARGET,
                payload=payload,
                fingerprint=decision.state_fingerprint,
            )

        if isinstance(decision, TargetInputDecision):
            invocation = None
            if decision.invocation_id is not None:
                invocation = await self._repository.get_invocation(
                    decision.invocation_id,
                    owner_id=request.owner_id,
                )
                if invocation is None:
                    raise ServiceStateError(
                        "target input decision references an unavailable invocation"
                    )
                self._validate_invocation_target(
                    registration=registration,
                    request=request,
                    invocation=invocation,
                    expected_subject_id=resolved_subject_id,
                )
            interaction = await self._create_input_interaction(
                registration=registration,
                request=request,
                invocation=invocation,
                prompt=decision.prompt,
                reason=(
                    f"{decision.reason_code.value}; required_fields="
                    + ",".join(decision.required_fields)
                ),
            )
            attempt = await self._save_attempt_updates(
                attempt,
                invocation_id=invocation.id if invocation is not None else None,
                service_interaction_id=interaction.id,
                status=ServiceCapabilityAttemptStatus.DEFERRED,
                phase=ServiceExecutionPhase.TARGET_RESOLUTION,
                completed_at=utc_now(),
            )
            return CapabilityInteractionRequiredDispatch(
                response=self._interaction_response(
                    request=request,
                    interaction=interaction,
                    invocation=invocation,
                ),
                source=ServiceAgentOutcomeSource.TARGET_POLICY,
            )

        if isinstance(decision, TargetSelectionDecision):
            candidates: list[ServiceInvocation] = []
            for invocation_id in dict.fromkeys(
                item.invocation_id for item in decision.candidates
            ):
                candidate = await self._repository.get_invocation(
                    invocation_id,
                    owner_id=request.owner_id,
                )
                if candidate is None:
                    raise ServiceStateError(
                        "target selection candidate disappeared before persistence"
                    )
                self._validate_invocation_target(
                    registration=registration,
                    request=request,
                    invocation=candidate,
                    expected_subject_id=resolved_subject_id,
                )
                candidates.append(candidate)
            interaction = await self._create_selection_interaction(
                registration=registration,
                request=request,
                candidates=tuple(candidates),
                prompt=decision.prompt,
                reason=decision.reason_code.value,
            )
            attempt = await self._save_attempt_updates(
                attempt,
                service_interaction_id=interaction.id,
                status=ServiceCapabilityAttemptStatus.DEFERRED,
                phase=ServiceExecutionPhase.TARGET_RESOLUTION,
                completed_at=utc_now(),
            )
            return CapabilityInteractionRequiredDispatch(
                response=self._interaction_response(
                    request=request,
                    interaction=interaction,
                    invocation=None,
                ),
                source=ServiceAgentOutcomeSource.TARGET_POLICY,
            )

        if isinstance(decision, TargetNoActionDecision):
            invocation = (
                await self._repository.get_invocation(
                    decision.current_invocation_id,
                    owner_id=request.owner_id,
                )
                if decision.current_invocation_id is not None
                else None
            )
            run = (
                await self._repository.get_run(
                    decision.current_run_id,
                    owner_id=request.owner_id,
                )
                if decision.current_run_id is not None
                else None
            )
            attempt = await self._save_attempt_updates(
                attempt,
                invocation_id=invocation.id if invocation is not None else None,
                capability_run_id=run.id if run is not None else None,
                workflow_task_id=(run.workflow_task_id if run is not None else None),
                status=ServiceCapabilityAttemptStatus.SUCCEEDED,
                phase=ServiceExecutionPhase.COMPLETED,
                completed_at=utc_now(),
            )
            return CapabilityNoActionDispatch(
                response=ServiceNoActionResponse(
                    service_id=request.service_id,
                    invocation_id=invocation.id if invocation is not None else None,
                    invocation_status=(
                        invocation.status if invocation is not None else None
                    ),
                    capability_run_id=run.id if run is not None else None,
                    capability_run_status=run.status if run is not None else None,
                    workflow_task_id=(
                        run.workflow_task_id if run is not None else None
                    ),
                    message=decision.message,
                    reason_code=decision.reason_code.value,
                    data={"current_status": decision.current_status},
                ),
                source=ServiceAgentOutcomeSource.TARGET_POLICY,
            )

        if isinstance(decision, TargetRejectedDecision):
            error = ServiceErrorEnvelope(
                error_kind=ServiceErrorKind.TARGET_REJECTED,
                phase=ServiceExecutionPhase.TARGET_RESOLUTION,
                message=decision.public_message,
                execution_started=False,
                retryable=False,
                attempt_id=attempt.id,
                reason_code=decision.reason_code.value,
            )
            attempt = await self._save_attempt_updates(
                attempt,
                status=ServiceCapabilityAttemptStatus.REJECTED,
                phase=ServiceExecutionPhase.TARGET_RESOLUTION,
                error_kind=error.error_kind,
                error_code=error.reason_code,
                error_summary=decision.operator_summary,
                completed_at=utc_now(),
            )
            return CapabilityErrorDispatch(
                response=ServiceErrorResponse(
                    service_id=request.service_id,
                    message=error.message,
                    error=error,
                )
            )

        if not isinstance(decision, ResolvedTargetDecision):
            raise TypeError("unsupported target policy decision")

        # ``decision.target.subject_id`` 是 TargetPolicy 对最终执行目标的权威结论。start
        # 通常与 resolver 解析值相同；respond/status 等后续 Action 则来自既有实例。
        # `_apply_capability_target_policy()` 已经拒绝缺失和冲突，这里统一命名后，后续
        # Invocation、Run、Confirmation、租约和 Handler 不能再各自选择不同主体来源。
        effective_subject_id = decision.target.subject_id or resolved_subject_id
        logger.info(
            json_log(
                "service_capability_subject_resolved",
                request_id=request.request_id,
                service_id=request.service_id,
                capability_id=binding.definition.capability_id,
                capability_version=binding.definition.version,
                subject_resolver=(
                    getattr(binding.subject_resolver, "__qualname__", None)
                    if binding.subject_resolver is not None
                    else None
                ),
                request_subject_id=request.subject_id,
                input_subject_id=resolved_subject_id,
                target_subject_id=decision.target.subject_id,
                effective_subject_id=effective_subject_id,
                target_decision=decision.model_dump(mode="json"),
                capability_input=normalized_arguments,
                execution_started=False,
            )
        )

        call = ServiceCapabilityToolCall(
            invocation_id=decision.target.invocation_id,
            run_id=decision.target.run_id,
            confirmation_interaction_id=call.confirmation_interaction_id,
            start_new_invocation=decision.target.start_new_invocation,
            arguments=call.arguments,
            reason=call.reason,
        )
        invocation: ServiceInvocation | None = None
        run: ServiceCapabilityRun | None = None
        execution_token: str | None = None
        invocation_heartbeat: _ServiceLeaseHeartbeat | None = None
        lease_acquired = False
        execution_started = False
        current_phase = ServiceExecutionPhase.AUTHORIZATION
        reported_workflow_task_id: str | None = None
        workflow_state_before: WorkflowCapabilityState | None = None
        latest_workflow_state: WorkflowCapabilityState | None = None
        confirmation: ServiceInteraction | None = None
        result: Any = None

        async def fail_before_execution(
            *,
            phase: ServiceExecutionPhase,
            error_kind: ServiceErrorKind,
            reason_code: str,
            message: str,
            diagnostic: dict[str, Any] | None = None,
        ) -> CapabilityErrorDispatch:
            nonlocal attempt
            error = ServiceErrorEnvelope(
                error_kind=error_kind,
                phase=phase,
                message=message,
                execution_started=False,
                retryable=False,
                attempt_id=attempt.id,
                reason_code=reason_code,
            )
            attempt = await self._save_attempt_updates(
                attempt,
                invocation_id=invocation.id if invocation is not None else None,
                capability_run_id=run.id if run is not None else None,
                workflow_task_id=(run.workflow_task_id if run is not None else None),
                status=ServiceCapabilityAttemptStatus.REJECTED,
                phase=phase,
                error_kind=error_kind,
                error_code=reason_code,
                error_summary=message,
                completed_at=utc_now(),
            )
            if diagnostic is not None:
                # 主体串线属于必须完整保留现场的高风险拒绝。这里记录已校验业务输入、策略
                # 目标和最新实例/Run 身份；这些内容可能含业务数据，部署方应控制日志权限，
                # 代码不能为了“好看”而删掉排障所需的原始事实。
                logger.error(
                    json_log(
                        "capability_pre_execution_state_rejected",
                        request_id=request.request_id,
                        attempt_id=attempt.id,
                        service_id=request.service_id,
                        capability_id=binding.definition.capability_id,
                        reason_code=reason_code,
                        checkpoint=diagnostic.get("checkpoint"),
                        full_diagnostic=diagnostic,
                    )
                )
            return CapabilityErrorDispatch(
                response=ServiceErrorResponse(
                    service_id=request.service_id,
                    invocation_id=invocation.id if invocation is not None else None,
                    invocation_status=(
                        invocation.status if invocation is not None else None
                    ),
                    capability_run_id=run.id if run is not None else None,
                    capability_run_status=run.status if run is not None else None,
                    workflow_task_id=(
                        run.workflow_task_id if run is not None else None
                    ),
                    message=error.message,
                    error=error,
                )
            )

        try:
            if call.start_new_invocation and (
                not request.allow_new_invocation
                or not binding.definition.can_create_invocation
            ):
                return await fail_before_execution(
                    phase=ServiceExecutionPhase.AUTHORIZATION,
                    error_kind=ServiceErrorKind.AUTHORIZATION,
                    reason_code="new_invocation_not_allowed",
                    message="当前能力不允许创建新的服务实例。",
                )

            # availability 先针对真实旧实例或“尚未创建”上下文复核，避免权限不通过后才
            # 留下一份空 ServiceInvocation。实例创建后的状态限制还会再核对一次。
            authorization_invocation = None
            if call.invocation_id is not None:
                authorization_invocation = await self._repository.get_invocation(
                    call.invocation_id,
                    owner_id=request.owner_id,
                )
                if authorization_invocation is None:
                    return await fail_before_execution(
                        phase=ServiceExecutionPhase.AUTHORIZATION,
                        error_kind=ServiceErrorKind.AUTHORIZATION,
                        reason_code="invocation_unavailable",
                        message="目标服务实例已经不可用。",
                    )
                invocation = authorization_invocation
                self._validate_invocation_target(
                    registration=registration,
                    request=request,
                    invocation=authorization_invocation,
                    expected_subject_id=effective_subject_id,
                )
                if (
                    decision.invocation_revision is not None
                    and authorization_invocation.revision
                    != decision.invocation_revision
                ):
                    return await fail_before_execution(
                        phase=ServiceExecutionPhase.TARGET_RESOLUTION,
                        error_kind=ServiceErrorKind.TARGET_REJECTED,
                        reason_code="stale_target_invocation_revision",
                        message="目标服务实例刚刚发生变化，本轮没有使用过期目标执行。",
                    )
            elif not call.start_new_invocation:
                authorization_invocation = selected_invocation
                invocation = authorization_invocation
                if authorization_invocation is not None:
                    self._validate_invocation_target(
                        registration=registration,
                        request=request,
                        invocation=authorization_invocation,
                        expected_subject_id=effective_subject_id,
                    )
            authorization_runs = (
                await self._repository.list_runs(
                    owner_id=request.owner_id,
                    invocation_id=authorization_invocation.id,
                    limit=registration.definition.agent.max_recent_runs,
                )
                if authorization_invocation is not None
                else ()
            )
            if decision.run_revision is not None and call.run_id is not None:
                decision_run = next(
                    (item for item in authorization_runs if item.id == call.run_id),
                    None,
                )
                if (
                    decision_run is None
                    or decision_run.revision != decision.run_revision
                ):
                    return await fail_before_execution(
                        phase=ServiceExecutionPhase.TARGET_RESOLUTION,
                        error_kind=ServiceErrorKind.TARGET_REJECTED,
                        reason_code="stale_target_run_revision",
                        message="目标 Workflow Run 刚刚发生变化，本轮没有使用过期状态执行。",
                    )
            allowed = await self._catalog.available_capabilities(
                registration=registration,
                invocation=authorization_invocation,
                recent_runs=tuple(authorization_runs),
                request=request,
                for_agent=for_agent,
            )
            if binding.definition.capability_id not in {
                item.definition.capability_id for item in allowed
            }:
                return await fail_before_execution(
                    phase=ServiceExecutionPhase.AUTHORIZATION,
                    error_kind=ServiceErrorKind.AUTHORIZATION,
                    reason_code="capability_unavailable",
                    message="当前状态或调用入口不允许执行这项能力。",
                )

            invocation_or_response = await self._resolve_target_invocation(
                registration=registration,
                request=request,
                binding=binding,
                call=call,
                selected=selected_invocation,
                target_subject_id=effective_subject_id,
            )
            if isinstance(invocation_or_response, ServiceInteractionRequiredResponse):
                interaction = invocation_or_response.interaction
                attempt = await self._save_attempt_updates(
                    attempt,
                    service_interaction_id=interaction.id,
                    status=ServiceCapabilityAttemptStatus.DEFERRED,
                    phase=ServiceExecutionPhase.TARGET_RESOLUTION,
                    completed_at=utc_now(),
                )
                return CapabilityInteractionRequiredDispatch(
                    response=invocation_or_response,
                    source=ServiceAgentOutcomeSource.TARGET_POLICY,
                )
            invocation = invocation_or_response
            if invocation.subject_id != effective_subject_id:
                return await fail_before_execution(
                    phase=ServiceExecutionPhase.TARGET_RESOLUTION,
                    error_kind=ServiceErrorKind.TARGET_REJECTED,
                    reason_code=(
                        TargetReasonCode.CAPABILITY_SUBJECT_INVOCATION_MISMATCH.value
                    ),
                    message=(
                        "业务参数中的客户与目标服务实例绑定的客户不一致；本轮未执行写入。"
                    ),
                    diagnostic={
                        "checkpoint": "resolved_invocation",
                        "input_subject_id": resolved_subject_id,
                        "effective_subject_id": effective_subject_id,
                        "target_policy_subject_id": decision.target.subject_id,
                        "invocation": invocation.model_dump(mode="json"),
                        "capability_input": call.arguments,
                    },
                )
            if invocation.status is ServiceInvocationStatus.SUSPENDED:
                return await fail_before_execution(
                    phase=ServiceExecutionPhase.AUTHORIZATION,
                    error_kind=ServiceErrorKind.AUTHORIZATION,
                    reason_code="invocation_suspended",
                    message="服务实例当前已暂停，不能执行这项能力。",
                )
            if invocation.status.terminal and binding.definition.side_effect not in {
                SideEffectLevel.NONE,
                SideEffectLevel.READ,
            }:
                return await fail_before_execution(
                    phase=ServiceExecutionPhase.AUTHORIZATION,
                    error_kind=ServiceErrorKind.AUTHORIZATION,
                    reason_code="terminal_invocation_write_rejected",
                    message="已经结束的服务实例只允许读取，不能再次写入。",
                )

            current_phase = ServiceExecutionPhase.CONFIRMATION
            confirmation_or_response = await self._resolve_capability_confirmation(
                registration=registration,
                request=request,
                binding=binding,
                call=call,
                invocation=invocation,
                effective_subject_id=effective_subject_id,
            )
            if isinstance(confirmation_or_response, ServiceInteractionRequiredResponse):
                attempt = await self._save_attempt_updates(
                    attempt,
                    invocation_id=invocation.id,
                    service_interaction_id=confirmation_or_response.interaction.id,
                    status=ServiceCapabilityAttemptStatus.DEFERRED,
                    phase=ServiceExecutionPhase.CONFIRMATION,
                    completed_at=utc_now(),
                )
                return CapabilityInteractionRequiredDispatch(
                    response=confirmation_or_response,
                    source=ServiceAgentOutcomeSource.CAPABILITY_CONFIRMATION,
                )
            confirmation = confirmation_or_response

            current_phase = ServiceExecutionPhase.LEASE_ACQUISITION
            if binding.definition.concurrency is CapabilityConcurrencyMode.SERIALIZED:
                execution_token = str(uuid4())
                now = utc_now()
                invocation = await self._repository.acquire_invocation_lease(
                    invocation.id,
                    owner_id=request.owner_id,
                    execution_token=execution_token,
                    lease_expires_at=now
                    + timedelta(seconds=self._invocation_lease_seconds),
                    now=now,
                )
                lease_acquired = True
                invocation_heartbeat = self._invocation_heartbeat(
                    invocation=invocation,
                    execution_token=execution_token,
                )
                invocation_heartbeat.start()
                if invocation.subject_id != effective_subject_id:
                    return await fail_before_execution(
                        phase=ServiceExecutionPhase.LEASE_ACQUISITION,
                        error_kind=ServiceErrorKind.TARGET_REJECTED,
                        reason_code=(
                            TargetReasonCode.CAPABILITY_SUBJECT_INVOCATION_MISMATCH.value
                        ),
                        message=(
                            "取得执行权后发现实例主体已不一致；本轮未执行业务操作。"
                        ),
                        diagnostic={
                            "checkpoint": "after_lease",
                            "input_subject_id": resolved_subject_id,
                            "effective_subject_id": effective_subject_id,
                            "invocation": invocation.model_dump(mode="json"),
                            "capability_input": call.arguments,
                        },
                    )

            if binding.target_policy is not None:
                # 首次 TargetPolicy 与实际取得租约之间可能发生并发回答、暂停、取消或
                # Candidate 替换。租约只阻止后续写入，不能证明第一次读取仍然有效，因此
                # 必须在 Handler 前基于最新状态重新决策。这里不会调用 Handler，也不会
                # 自动把新的 Input/Selection 猜成另一个动作。
                current_phase = ServiceExecutionPhase.TARGET_RESOLUTION
                try:
                    refreshed_decision = await self._apply_capability_target_policy(
                        registration=registration,
                        request=request,
                        binding=binding,
                        call=policy_call,
                        selected_invocation=selected_invocation,
                        resolved_subject_id=resolved_subject_id,
                    )
                except Exception as exc:
                    logger.error(
                        json_log(
                            "target_policy_revalidation_failed_before_handler",
                            attempt_id=attempt.id,
                            service_id=request.service_id,
                            capability_id=binding.definition.capability_id,
                            exception=exception_diagnostic(exc),
                        )
                    )
                    return await fail_before_execution(
                        phase=current_phase,
                        error_kind=ServiceErrorKind.INTERNAL_ERROR,
                        reason_code="target_policy_revalidation_internal_error",
                        message="目标状态复核发生内部错误，本轮没有执行业务操作。",
                    )
                await self._record_decision(
                    registration=registration,
                    request=request,
                    source=source,
                    binding=binding,
                    call=policy_call,
                    invocation=invocation,
                    run=None,
                    tool_call_id=tool_call_id,
                    model_usage=model_usage,
                    target_decision=refreshed_decision,
                    target_repair_round=target_repair_round,
                )
                if isinstance(refreshed_decision, TargetNoActionDecision):
                    refreshed_invocation = (
                        await self._repository.get_invocation(
                            refreshed_decision.current_invocation_id,
                            owner_id=request.owner_id,
                        )
                        if refreshed_decision.current_invocation_id is not None
                        else None
                    )
                    refreshed_run = (
                        await self._repository.get_run(
                            refreshed_decision.current_run_id,
                            owner_id=request.owner_id,
                        )
                        if refreshed_decision.current_run_id is not None
                        else None
                    )
                    attempt = await self._save_attempt_updates(
                        attempt,
                        invocation_id=(
                            refreshed_invocation.id
                            if refreshed_invocation is not None
                            else None
                        ),
                        capability_run_id=(
                            refreshed_run.id if refreshed_run is not None else None
                        ),
                        workflow_task_id=(
                            refreshed_run.workflow_task_id
                            if refreshed_run is not None
                            else None
                        ),
                        status=ServiceCapabilityAttemptStatus.SUCCEEDED,
                        phase=ServiceExecutionPhase.COMPLETED,
                        completed_at=utc_now(),
                    )
                    return CapabilityNoActionDispatch(
                        response=ServiceNoActionResponse(
                            service_id=request.service_id,
                            invocation_id=(
                                refreshed_invocation.id
                                if refreshed_invocation is not None
                                else None
                            ),
                            invocation_status=(
                                refreshed_invocation.status
                                if refreshed_invocation is not None
                                else None
                            ),
                            capability_run_id=(
                                refreshed_run.id if refreshed_run is not None else None
                            ),
                            capability_run_status=(
                                refreshed_run.status
                                if refreshed_run is not None
                                else None
                            ),
                            workflow_task_id=(
                                refreshed_run.workflow_task_id
                                if refreshed_run is not None
                                else None
                            ),
                            message=refreshed_decision.message,
                            reason_code=refreshed_decision.reason_code.value,
                            data={"current_status": refreshed_decision.current_status},
                        ),
                        source=ServiceAgentOutcomeSource.TARGET_POLICY,
                    )
                if isinstance(refreshed_decision, TargetRejectedDecision):
                    return await fail_before_execution(
                        phase=current_phase,
                        error_kind=ServiceErrorKind.TARGET_REJECTED,
                        reason_code=refreshed_decision.reason_code.value,
                        message=refreshed_decision.public_message,
                    )
                if isinstance(refreshed_decision, RepairTargetDecision):
                    attempt = await self._save_attempt_updates(
                        attempt,
                        status=ServiceCapabilityAttemptStatus.REJECTED,
                        phase=current_phase,
                        retryable=True,
                        error_kind=ServiceErrorKind.TARGET_REJECTED,
                        error_code=refreshed_decision.reason_code.value,
                        error_summary=(
                            "取得租约后目标状态已变化，需要按最新候选修正。"
                        ),
                        completed_at=utc_now(),
                    )
                    payload = {
                        "error_kind": "target_repair_required",
                        "phase": current_phase.value,
                        "execution_started": False,
                        "retryable": True,
                        "attempt_id": attempt.id,
                        "reason_code": refreshed_decision.reason_code.value,
                        "repair": refreshed_decision.repair.model_dump(mode="json"),
                    }
                    return CapabilityRepairRequiredDispatch(
                        repair_kind=ServiceRepairKind.TARGET,
                        payload=payload,
                        fingerprint=refreshed_decision.state_fingerprint,
                    )
                if not isinstance(refreshed_decision, ResolvedTargetDecision):
                    # 新状态需要建立 Input/Selection 时，不应在持有旧目标租约期间创建另一
                    # 个等待上下文。当前 Attempt 明确结束；下一次服务请求会基于新状态走
                    # 正常的确定性 Input/Selection 分支。
                    return await fail_before_execution(
                        phase=current_phase,
                        error_kind=ServiceErrorKind.TARGET_REJECTED,
                        reason_code="target_state_changed_after_lease",
                        message=(
                            "目标状态在执行前发生变化，本轮没有使用过期目标执行业务操作。"
                        ),
                    )
                created_invocation_transition = (
                    decision.target.start_new_invocation
                    and not refreshed_decision.target.start_new_invocation
                    and refreshed_decision.target.invocation_id == invocation.id
                    and refreshed_decision.target.run_id is None
                    and refreshed_decision.target.subject_id
                    == decision.target.subject_id
                )
                if (
                    refreshed_decision.target != decision.target
                    and not created_invocation_transition
                ):
                    return await fail_before_execution(
                        phase=current_phase,
                        error_kind=ServiceErrorKind.TARGET_REJECTED,
                        reason_code="resolved_target_changed_after_lease",
                        message=(
                            "目标实例或运行在执行前发生变化，本轮没有使用过期目标执行。"
                        ),
                    )
                decision = refreshed_decision
                call = ServiceCapabilityToolCall(
                    invocation_id=decision.target.invocation_id,
                    run_id=decision.target.run_id,
                    confirmation_interaction_id=call.confirmation_interaction_id,
                    start_new_invocation=decision.target.start_new_invocation,
                    arguments=call.arguments,
                    reason=call.reason,
                )
                if (
                    decision.invocation_revision is not None
                    and invocation.revision != decision.invocation_revision
                ):
                    return await fail_before_execution(
                        phase=current_phase,
                        error_kind=ServiceErrorKind.TARGET_REJECTED,
                        reason_code="stale_target_after_lease",
                        message="目标实例复核未通过，本轮没有执行业务操作。",
                    )

            current_phase = ServiceExecutionPhase.RUN_RESOLUTION
            run = await self._resolve_or_create_run(
                registration=registration,
                request=request,
                binding=binding,
                call=call,
                invocation=invocation,
                tool_call_id=tool_call_id,
            )
            if (
                invocation.subject_id != effective_subject_id
                or run.subject_id != effective_subject_id
            ):
                return await fail_before_execution(
                    phase=ServiceExecutionPhase.RUN_RESOLUTION,
                    error_kind=ServiceErrorKind.TARGET_REJECTED,
                    reason_code=(
                        TargetReasonCode.CAPABILITY_SUBJECT_INVOCATION_MISMATCH.value
                    ),
                    message=(
                        "业务参数、服务实例和能力 Run 的客户身份不一致；本轮未消费确认，"
                        "也未执行业务操作。"
                    ),
                    diagnostic={
                        "checkpoint": "resolved_run_before_confirmation_consumption",
                        "input_subject_id": resolved_subject_id,
                        "effective_subject_id": effective_subject_id,
                        "invocation": invocation.model_dump(mode="json"),
                        "run": run.model_dump(mode="json"),
                        "confirmation": (
                            confirmation.model_dump(mode="json")
                            if confirmation is not None
                            else None
                        ),
                        "capability_input": call.arguments,
                    },
                )
            if (
                decision.run_revision is not None
                and run.revision != decision.run_revision
            ):
                return await fail_before_execution(
                    phase=ServiceExecutionPhase.TARGET_RESOLUTION,
                    error_kind=ServiceErrorKind.TARGET_REJECTED,
                    reason_code="stale_target_run_after_lease",
                    message="目标运行复核未通过，本轮没有执行业务操作。",
                )

            # 旧的 INDETERMINATE Attempt 是写操作硬闸门。先用只读 Probe 对账；对账失败时
            # 当前 Attempt 也不能取得 Handler 执行权，更不能自动重放旧命令。
            indeterminate = await self._repository.list_attempts(
                owner_id=request.owner_id,
                capability_run_id=run.id,
                statuses=frozenset({ServiceCapabilityAttemptStatus.INDETERMINATE}),
                limit=1,
            )
            if indeterminate:
                previous = indeterminate[0]
                probe_task_id = previous.workflow_task_id or run.workflow_task_id
                if binding.workflow_state_probe is None or not probe_task_id:
                    error = ServiceErrorEnvelope(
                        error_kind=ServiceErrorKind.SERVICE_STATE_COMMIT,
                        phase=ServiceExecutionPhase.SERVICE_STATE_COMMIT,
                        message="上一次执行结果仍未确定，本轮不会自动重试。",
                        execution_started=True,
                        retryable=False,
                        attempt_id=previous.id,
                        reason_code="indeterminate_attempt_requires_reconciliation",
                    )
                    attempt = await self._save_attempt_updates(
                        attempt,
                        invocation_id=invocation.id,
                        capability_run_id=run.id,
                        workflow_task_id=run.workflow_task_id,
                        status=ServiceCapabilityAttemptStatus.REJECTED,
                        phase=ServiceExecutionPhase.RUN_RESOLUTION,
                        error_kind=error.error_kind,
                        error_code=error.reason_code,
                        error_summary=error.message,
                        completed_at=utc_now(),
                    )
                    return CapabilityIncompleteDispatch(
                        response=ServiceIncompleteResponse(
                            service_id=request.service_id,
                            invocation_id=invocation.id,
                            invocation_status=invocation.status,
                            capability_run_id=run.id,
                            capability_run_status=run.status,
                            workflow_task_id=run.workflow_task_id,
                            message=error.message,
                            error=error,
                            request_has_prior_execution=True,
                        )
                    )
                reconciled = await binding.workflow_state_probe(
                    owner_id=request.owner_id,
                    workflow_task_id=probe_task_id,
                )
                run = await self._save_run_updates(
                    run,
                    status=reconciled.capability_run_status,
                    output_data=reconciled.output_data,
                    workflow_task_id=reconciled.workflow_task_id,
                    subject_id=reconciled.subject_id or run.subject_id,
                    error=reconciled.error,
                    completed_at=(
                        utc_now() if reconciled.capability_run_status.terminal else None
                    ),
                )
                await self._save_attempt_updates(
                    previous,
                    status=ServiceCapabilityAttemptStatus.FAILED,
                    phase=ServiceExecutionPhase.SERVICE_STATE_COMMIT,
                    side_effect_state=ServiceSideEffectState.COMMITTED,
                    error_kind=ServiceErrorKind.SERVICE_STATE_COMMIT,
                    error_code="indeterminate_reconciled",
                    error_summary="已通过 Workflow Probe 完成真实状态对账。",
                    workflow_status_after=reconciled.task_status,
                    completed_at=utc_now(),
                )
                if reconciled.capability_run_status is CapabilityRunStatus.FAILED:
                    invocation = await self._save_invocation_updates(
                        invocation,
                        status=ServiceInvocationStatus.FAILED,
                        last_error=reconciled.error,
                        completed_at=utc_now(),
                    )

                # Probe 能回答“上一次实际发生了什么”，但不能授权当前请求自动重做一次。
                # 当前 Attempt 在这里结束，并把真实最新状态交给用户；下一轮若仍需执行，必须
                # 重新经过 TargetPolicy、权限和租约。否则一次超时后的同义重试可能在完成
                # 对账后马上再次回答同一个 Interaction 或再次创建外部写入。
                error = ServiceErrorEnvelope(
                    error_kind=ServiceErrorKind.SERVICE_STATE_COMMIT,
                    phase=ServiceExecutionPhase.RUN_RESOLUTION,
                    message=(
                        "已核对上一次执行的真实 Workflow 状态；本轮不会自动重复执行业务操作。"
                    ),
                    execution_started=True,
                    retryable=False,
                    attempt_id=previous.id,
                    reason_code="prior_indeterminate_attempt_reconciled",
                )
                attempt = await self._save_attempt_updates(
                    attempt,
                    invocation_id=invocation.id,
                    capability_run_id=run.id,
                    workflow_task_id=reconciled.workflow_task_id,
                    status=ServiceCapabilityAttemptStatus.REJECTED,
                    phase=ServiceExecutionPhase.RUN_RESOLUTION,
                    error_kind=error.error_kind,
                    error_code=error.reason_code,
                    error_summary=error.message,
                    completed_at=utc_now(),
                )
                return CapabilityIncompleteDispatch(
                    response=ServiceIncompleteResponse(
                        service_id=request.service_id,
                        invocation_id=invocation.id,
                        invocation_status=invocation.status,
                        capability_run_id=run.id,
                        capability_run_status=run.status,
                        workflow_task_id=reconciled.workflow_task_id,
                        continuation=self._workflow_continuation(
                            invocation=invocation,
                            run=run,
                            workflow_task_id=reconciled.workflow_task_id,
                            pending_interaction_ids=(
                                reconciled.pending_interaction_ids
                            ),
                        ),
                        message=error.message,
                        error=error,
                        request_has_prior_execution=True,
                    )
                )

            if invocation_heartbeat is not None:
                # TargetPolicy 二次复核、Run 解析和历史对账可能包含多次 Repository 读取。
                # 在消费一次性 Confirmation 和进入 Handler 前必须确认心跳没有失租，避免
                # 已经换人的旧执行者继续消耗授权或写入业务状态。
                invocation_heartbeat.raise_if_lost()

            if confirmation is not None:
                await self._consume_confirmation(confirmation, run_id=run.id)

            stable_run_status_before = run.status.value
            if (
                binding.definition.executor_kind is CapabilityExecutorKind.WORKFLOW
                and binding.definition.is_primary
                and run.workflow_task_id is not None
            ):
                if binding.workflow_state_probe is None:
                    raise RuntimeError("primary workflow capability has no state probe")
                workflow_state_before = await binding.workflow_state_probe(
                    owner_id=request.owner_id,
                    workflow_task_id=run.workflow_task_id,
                )
            elif not run.status.terminal:
                # 一次性 Handler 的 Run 可以表达当前执行中；跨轮 Workflow Primary 则始终
                # 保留最近一次经 Probe 确认的稳定投影，执行中状态只写 Attempt。
                run = await self._save_run_updates(
                    run,
                    status=CapabilityRunStatus.RUNNING,
                    error=None,
                    completed_at=None,
                )

            if (
                invocation.subject_id != effective_subject_id
                or run.subject_id != effective_subject_id
            ):
                return await fail_before_execution(
                    phase=ServiceExecutionPhase.HANDLER_EXECUTION,
                    error_kind=ServiceErrorKind.TARGET_REJECTED,
                    reason_code=(
                        TargetReasonCode.CAPABILITY_SUBJECT_INVOCATION_MISMATCH.value
                    ),
                    message=(
                        "进入 Handler 前的最终主体复核未通过；本轮未调用业务 Handler。"
                    ),
                    diagnostic={
                        "checkpoint": "immediately_before_handler",
                        "input_subject_id": resolved_subject_id,
                        "effective_subject_id": effective_subject_id,
                        "invocation": invocation.model_dump(mode="json"),
                        "run": run.model_dump(mode="json"),
                        "capability_input": call.arguments,
                    },
                )

            current_phase = ServiceExecutionPhase.HANDLER_EXECUTION
            attempt = await self._save_attempt_updates(
                attempt,
                invocation_id=invocation.id,
                capability_run_id=run.id,
                workflow_task_id=run.workflow_task_id,
                status=ServiceCapabilityAttemptStatus.RUNNING,
                phase=current_phase,
                execution_started=True,
                side_effect_state=ServiceSideEffectState.STARTED,
                retryable=False,
                run_status_before=stable_run_status_before,
                started_at=utc_now(),
            )
            execution_started = True

            async def report_execution(
                *,
                phase: ServiceExecutionPhase,
                side_effect_state: ServiceSideEffectState,
                workflow_task_id: str | None = None,
            ) -> None:
                nonlocal attempt, current_phase, reported_workflow_task_id
                current_phase = phase
                if workflow_task_id is not None:
                    reported_workflow_task_id = workflow_task_id
                attempt = await self._save_attempt_updates(
                    attempt,
                    phase=phase,
                    side_effect_state=side_effect_state,
                    workflow_task_id=(
                        workflow_task_id
                        or reported_workflow_task_id
                        or attempt.workflow_task_id
                    ),
                )

            context = ServiceCapabilityContext(
                definition=binding.definition,
                invocation=invocation,
                run=run,
                request=request,
                input_data=call.arguments,
                report_execution=report_execution,
            )
            executor = self._executors.get(binding.definition.executor_kind)
            if invocation_heartbeat is not None:
                # Handler/Workflow 是本段最可能超过初始租约的慢操作。心跳失效时立即取消
                # 当前异步等待并丢弃晚到成功结果；同步 Handler 线程无法被 Python 强杀，
                # 其外部副作用仍由既有幂等边界负责，服务层只保证不再提交成功投影。
                result = await invocation_heartbeat.wait_for_operation(
                    executor.execute(binding=binding, context=context)
                )
            else:
                result = await executor.execute(binding=binding, context=context)

            current_phase = ServiceExecutionPhase.RESULT_VALIDATION
            attempt = await self._save_attempt_updates(
                attempt,
                phase=current_phase,
            )
            pending_interaction_ids: tuple[str, ...] = ()
            if (
                binding.definition.executor_kind is CapabilityExecutorKind.WORKFLOW
                and binding.definition.is_primary
            ):
                task_id = (
                    result.workflow_task_id
                    or reported_workflow_task_id
                    or run.workflow_task_id
                )
                if not task_id or binding.workflow_state_probe is None:
                    raise RuntimeError(
                        "primary workflow execution did not expose a probeable task"
                    )
                latest_workflow_state = await binding.workflow_state_probe(
                    owner_id=request.owner_id,
                    workflow_task_id=task_id,
                )
                if result.workflow_task_id not in {
                    None,
                    latest_workflow_state.workflow_task_id,
                }:
                    raise ServiceStateError(
                        "handler workflow_task_id does not match probed task"
                    )
                result = result.model_copy(
                    update={
                        "status": latest_workflow_state.capability_run_status,
                        "output_data": latest_workflow_state.output_data,
                        "workflow_task_id": latest_workflow_state.workflow_task_id,
                        "subject_id": latest_workflow_state.subject_id,
                        "user_message": latest_workflow_state.user_message,
                        "error": latest_workflow_state.error,
                    }
                )
                pending_interaction_ids = latest_workflow_state.pending_interaction_ids

            if (
                result.subject_id is not None
                and invocation.subject_id is not None
                and result.subject_id != invocation.subject_id
            ):
                raise ServiceStateError(
                    "capability result subject_id does not match service invocation"
                )
            if (
                result.subject_id is not None
                and run.subject_id is not None
                and result.subject_id != run.subject_id
            ):
                raise ServiceStateError(
                    "capability result subject_id does not match capability run"
                )
            if (
                result.subject_id is not None
                and invocation.subject_id is None
                and invocation.parent_invocation_id is not None
            ):
                parent = await self._repository.get_invocation(
                    invocation.parent_invocation_id,
                    owner_id=request.owner_id,
                )
                if parent is None:
                    raise ServiceStateError(
                        "parent service invocation is unavailable while binding subject"
                    )
                await self._validate_no_service_cycle(
                    parent=parent,
                    target_service_id=registration.definition.service_id,
                    target_subject_id=result.subject_id,
                    owner_id=request.owner_id,
                )

            parallel_read = (
                binding.definition.concurrency
                is CapabilityConcurrencyMode.PARALLEL_READ
            )
            coordination_record: ServiceCoordinationRecord | None = None
            if result.coordination_plan is not None:
                if parallel_read:
                    raise ServiceStateError(
                        "parallel read capability cannot coordinate mutable results"
                    )
                coordination_record = await self._build_coordination_record(
                    registration=registration,
                    request=request,
                    invocation=invocation,
                    source_run=run,
                    plan=result.coordination_plan,
                )
            if parallel_read and result.complete_invocation:
                raise ServiceStateError(
                    "parallel read capability cannot complete service invocation"
                )

            if invocation_heartbeat is not None:
                invocation_heartbeat.raise_if_lost()
            current_phase = ServiceExecutionPhase.SERVICE_STATE_COMMIT
            attempt = await self._save_attempt_updates(attempt, phase=current_phase)
            if parallel_read:
                invocation = await self._merge_parallel_read_invocation(
                    registration=registration,
                    request=request,
                    invocation_id=invocation.id,
                    result_subject_id=result.subject_id,
                )
            run = await self._save_run_updates(
                run,
                status=result.status,
                input_data=call.arguments,
                output_data=result.output_data,
                workflow_task_id=result.workflow_task_id or run.workflow_task_id,
                subject_id=result.subject_id or run.subject_id,
                error=result.error,
                completed_at=utc_now() if result.status.terminal else None,
                coordination_records=(
                    (*run.coordination_records, coordination_record)
                    if coordination_record is not None
                    else run.coordination_records
                ),
            )
            if not parallel_read:
                invocation_updates: dict[str, Any] = {
                    "status": (
                        invocation.status
                        if invocation.status.terminal
                        else ServiceInvocationStatus.ACTIVE
                    ),
                    "last_error": None,
                }
                if invocation.subject_id is None and result.subject_id is not None:
                    invocation_updates["subject_id"] = result.subject_id
                if binding.definition.is_primary and invocation.primary_run_id is None:
                    invocation_updates["primary_run_id"] = run.id
                # 只有 Probe 或一次性 Handler 的真实结果明确 FAILED，才允许终结 Primary。
                if (
                    result.status is CapabilityRunStatus.FAILED
                    and binding.definition.is_primary
                ):
                    invocation_updates.update(
                        status=ServiceInvocationStatus.FAILED,
                        last_error=result.error,
                        completed_at=utc_now(),
                    )
                elif result.complete_invocation:
                    invocation_updates.update(
                        status=ServiceInvocationStatus.COMPLETED,
                        completed_at=utc_now(),
                    )
                invocation = await self._save_invocation_updates(
                    invocation,
                    **invocation_updates,
                )
            if not request.internal_call:
                await self._focus_invocation(invocation)
            if invocation_heartbeat is not None:
                # Run、Invocation 和焦点提交完成后再检查一次。若心跳与提交恰好同时失败，
                # 本轮按“状态可能已改变”对账，不能把部分提交包装成稳定成功。
                invocation_heartbeat.raise_if_lost()

            committed_state = ServiceSideEffectState.NOT_STARTED
            if binding.definition.side_effect in {
                SideEffectLevel.WRITE,
                SideEffectLevel.IRREVERSIBLE,
            }:
                committed_state = ServiceSideEffectState.COMMITTED
            if result.status is CapabilityRunStatus.FAILED:
                # Handler 正常返回 FAILED 与“抛异常后结果未知”不是一回事。此时真实 Run/Task
                # 已经明确失败，可以稳定返回 ERROR；Attempt 也必须是 FAILED，不能因为
                # Python 调用正常 return 就错误记录成 SUCCEEDED。
                error = ServiceErrorEnvelope(
                    error_kind=ServiceErrorKind.HANDLER_EXECUTION,
                    phase=ServiceExecutionPhase.HANDLER_EXECUTION,
                    message=(
                        "业务能力已经执行，并明确进入失败状态。根本原因："
                        f"{result.workflow_failure.message[:1500]}"
                        if result.workflow_failure is not None
                        else "业务能力已经执行，并明确进入失败状态。"
                    ),
                    execution_started=True,
                    retryable=False,
                    attempt_id=attempt.id,
                    reason_code="capability_reported_failed_status",
                    workflow_failure=result.workflow_failure,
                )
                if invocation_heartbeat is not None:
                    await invocation_heartbeat.confirm_and_stop()
                attempt = await self._save_attempt_updates(
                    attempt,
                    status=ServiceCapabilityAttemptStatus.FAILED,
                    phase=ServiceExecutionPhase.HANDLER_EXECUTION,
                    side_effect_state=committed_state,
                    workflow_task_id=run.workflow_task_id,
                    workflow_status_after=(
                        latest_workflow_state.task_status
                        if latest_workflow_state is not None
                        else None
                    ),
                    error_kind=error.error_kind,
                    error_code=error.reason_code,
                    error_summary=error.message,
                    completed_at=utc_now(),
                )
                # FAILED 是领域执行形成的正常返回值，不会像未捕获异常一样自动带
                # traceback。这里必须显式打印完整 Capability 结果和 WorkflowFailure，
                # 否则日志只剩通用 reason_code，无法从 Service 层反查最深层步骤。
                logger.error(
                    json_log(
                        "service_capability_reported_failed_status",
                        request_id=request.request_id,
                        service_id=registration.definition.service_id,
                        service_version=registration.definition.version,
                        capability_id=binding.definition.capability_id,
                        capability_version=binding.definition.version,
                        attempt_id=attempt.id,
                        invocation_id=invocation.id,
                        capability_run_id=run.id,
                        workflow_task_id=run.workflow_task_id,
                        service_request=request.model_dump(mode="json"),
                        capability_tool_call=call.model_dump(mode="json"),
                        capability_result=result.model_dump(mode="json"),
                        error=error.model_dump(mode="json"),
                    )
                )
                return CapabilityErrorDispatch(
                    response=ServiceErrorResponse(
                        service_id=registration.definition.service_id,
                        invocation_id=invocation.id,
                        invocation_status=invocation.status,
                        capability_run_id=run.id,
                        capability_run_status=run.status,
                        workflow_task_id=run.workflow_task_id,
                        message=error.message,
                        error=error,
                    )
                )

            follow_up_state = await self._create_follow_up_confirmation(
                registration=registration,
                request=request,
                invocation=invocation,
                result=result,
            )
            if invocation_heartbeat is not None:
                invocation_heartbeat.raise_if_lost()
            if follow_up_state is not None:
                interaction, invocation = follow_up_state
                # 当前 Capability 已经真实完成并把草稿写入 Repository，所以 Attempt 是
                # SUCCEEDED；等待的是另一个明确 Capability 的人工批准，不能把当前 Run
                # 伪装成 WAITING 或把它记成失败。下一轮只会通过 Interaction Continuation
                # 找到后续提交动作。
                if invocation_heartbeat is not None:
                    await invocation_heartbeat.confirm_and_stop()
                attempt = await self._save_attempt_updates(
                    attempt,
                    status=ServiceCapabilityAttemptStatus.SUCCEEDED,
                    phase=ServiceExecutionPhase.COMPLETED,
                    side_effect_state=committed_state,
                    workflow_task_id=run.workflow_task_id,
                    workflow_status_after=(
                        latest_workflow_state.task_status
                        if latest_workflow_state is not None
                        else None
                    ),
                    completed_at=utc_now(),
                )
                return CapabilityInteractionRequiredDispatch(
                    response=self._interaction_response(
                        request=request,
                        interaction=interaction,
                        invocation=invocation,
                    ),
                    source=ServiceAgentOutcomeSource.CAPABILITY_CONFIRMATION,
                )
            response = ServiceCapabilityResultResponse(
                service_id=registration.definition.service_id,
                invocation_id=invocation.id,
                invocation_status=invocation.status,
                capability_run_id=run.id,
                capability_run_status=run.status,
                workflow_task_id=run.workflow_task_id,
                continuation=self._workflow_continuation(
                    invocation=invocation,
                    run=run,
                    workflow_task_id=run.workflow_task_id,
                    pending_interaction_ids=pending_interaction_ids,
                ),
                evidence=ServiceExecutionEvidence(
                    tool_call_id=tool_call_id,
                    source=ServiceExecutionEvidenceSource.CAPABILITY,
                    capability_id=binding.definition.capability_id,
                    capability_version=binding.definition.version,
                    attempt_id=attempt.id,
                    invocation_id=invocation.id,
                    capability_run_id=run.id,
                    workflow_task_id=run.workflow_task_id,
                ),
                coordination_record=coordination_record,
                message=result.user_message,
                data=result.output_data,
            )
            # 先完成最终 Response 的强类型校验，再把 Attempt 冻结为终态。否则如果最终
            # Response 自身违反契约，异常分支将无法把已经终态化的 Attempt 归约为 FAILED。
            if invocation_heartbeat is not None:
                await invocation_heartbeat.confirm_and_stop()
            attempt = await self._save_attempt_updates(
                attempt,
                status=ServiceCapabilityAttemptStatus.SUCCEEDED,
                phase=ServiceExecutionPhase.COMPLETED,
                side_effect_state=committed_state,
                workflow_task_id=run.workflow_task_id,
                workflow_status_after=(
                    latest_workflow_state.task_status
                    if latest_workflow_state is not None
                    else None
                ),
                completed_at=utc_now(),
            )
            return CapabilityExecutedDispatch(response=response)
        except Exception as exc:
            if not execution_started:
                error_kind = self._error_kind_for_phase(current_phase)
                subject_mismatch = isinstance(exc, CapabilitySubjectMismatchError)
                confirmation_state_error = (
                    exc if isinstance(exc, CapabilityConfirmationStateError) else None
                )
                lease_lost_error = (
                    exc
                    if isinstance(exc, ServiceLeaseLostError)
                    and exc.reason_code == "invocation_lease_lost"
                    else None
                )
                if subject_mismatch:
                    reason_code = (
                        TargetReasonCode.CAPABILITY_SUBJECT_INVOCATION_MISMATCH.value
                    )
                    public_message = (
                        "业务输入主体与目标服务状态不一致，本轮没有执行业务操作。"
                    )
                elif confirmation_state_error is not None:
                    reason_code = confirmation_state_error.reason_code
                    public_message = confirmation_state_error.public_message
                elif lease_lost_error is not None:
                    reason_code = lease_lost_error.reason_code
                    public_message = lease_lost_error.public_message
                else:
                    reason_code = "pre_execution_state_rejected"
                    public_message = (
                        "执行前状态发生变化或校验未通过，本轮没有执行业务操作。"
                    )
                return await fail_before_execution(
                    phase=current_phase,
                    error_kind=error_kind,
                    reason_code=reason_code,
                    message=public_message,
                    diagnostic={
                        "checkpoint": current_phase.value,
                        "input_subject_id": resolved_subject_id,
                        "effective_subject_id": effective_subject_id,
                        "target_decision": decision.model_dump(mode="json"),
                        "service_request": request.model_dump(mode="json"),
                        "capability_tool_call": call.model_dump(mode="json"),
                        "invocation": (
                            invocation.model_dump(mode="json")
                            if invocation is not None
                            else None
                        ),
                        "capability_run": (
                            run.model_dump(mode="json") if run is not None else None
                        ),
                        "confirmation": (
                            confirmation.model_dump(mode="json")
                            if confirmation is not None
                            else None
                        ),
                        # ``confirmation`` 变量只有屏障成功返回后才会赋值。拒绝通常发生在
                        # `_resolve_capability_confirmation()` 内部，因此由专用异常携带当时
                        # 读取到的完整 Interaction、期望参数和分类依据，避免失败日志只剩一
                        # 句原因码却看不到被比较的两份状态。
                        "confirmation_state_diagnostic": (
                            confirmation_state_error.diagnostic
                            if confirmation_state_error is not None
                            else None
                        ),
                        "lease_state_diagnostic": (
                            lease_lost_error.diagnostic
                            if lease_lost_error is not None
                            else None
                        ),
                        "exception": exception_diagnostic(exc),
                    },
                )

            lease_lost_error = (
                exc
                if isinstance(exc, ServiceLeaseLostError)
                and exc.reason_code == "invocation_lease_lost"
                else None
            )
            error_kind = self._error_kind_for_phase(current_phase)
            error = ServiceErrorEnvelope(
                error_kind=error_kind,
                phase=current_phase,
                message=(
                    lease_lost_error.public_message
                    if lease_lost_error is not None
                    else "业务能力已经开始，但本次请求没有形成可安全重放的成功结论。"
                ),
                execution_started=True,
                retryable=False,
                attempt_id=attempt.id,
                reason_code=(
                    lease_lost_error.reason_code
                    if lease_lost_error is not None
                    else "execution_failed_after_handler_started"
                ),
            )
            # 进入 Handler 后发生的异常不能只记录异常类名。尤其是 Pydantic 已经接受
            # Capability arguments、但领域模块又拒绝系统维护字段时，只看 ``ValueError``
            # 无法区分字段所有权冲突、写入策略拒绝、Repository 冲突或结果装配错误。
            # 用户要求当前调试以定位问题为最高优先级，因此这里完整记录业务请求、Tool
            # Call、Schema 和状态快照，并保留异常正文与 Python 堆栈，不做业务数据脱敏。
            logger.error(
                json_log(
                    "capability_execution_failed_after_start",
                    error_id=error.error_id,
                    attempt_id=attempt.id,
                    service_id=request.service_id,
                    capability_id=binding.definition.capability_id,
                    phase=current_phase.value,
                    exception=exception_diagnostic(exc),
                    service_request=request.model_dump(mode="python"),
                    capability_tool_call=call.model_dump(mode="python"),
                    input_schema=binding.definition.input_json_schema(),
                    attempt=attempt.model_dump(mode="python"),
                    invocation=invocation.model_dump(mode="python"),
                    capability_run=(
                        run.model_dump(mode="python") if run is not None else None
                    ),
                    execution_result=(
                        result.model_dump(mode="python") if result is not None else None
                    ),
                    lease_state_diagnostic=(
                        lease_lost_error.diagnostic
                        if lease_lost_error is not None
                        else None
                    ),
                )
            )

            is_primary_workflow = (
                binding.definition.executor_kind is CapabilityExecutorKind.WORKFLOW
                and binding.definition.is_primary
            )
            task_id = (
                reported_workflow_task_id
                or (
                    getattr(result, "workflow_task_id", None)
                    if result is not None
                    else None
                )
                or (run.workflow_task_id if run is not None else None)
            )
            if (
                is_primary_workflow
                and binding.workflow_state_probe is not None
                and task_id
            ):
                try:
                    latest_workflow_state = await binding.workflow_state_probe(
                        owner_id=request.owner_id,
                        workflow_task_id=task_id,
                    )
                    if run is not None:
                        run = await self._save_run_updates(
                            run,
                            status=latest_workflow_state.capability_run_status,
                            input_data=(
                                call.arguments
                                if latest_workflow_state.state_fingerprint
                                != (
                                    workflow_state_before.state_fingerprint
                                    if workflow_state_before is not None
                                    else ""
                                )
                                else run.input_data
                            ),
                            output_data=latest_workflow_state.output_data,
                            workflow_task_id=latest_workflow_state.workflow_task_id,
                            subject_id=latest_workflow_state.subject_id
                            or run.subject_id,
                            error=latest_workflow_state.error,
                            completed_at=(
                                utc_now()
                                if latest_workflow_state.capability_run_status.terminal
                                else None
                            ),
                        )
                    changed = (
                        workflow_state_before is None
                        or workflow_state_before.state_fingerprint
                        != latest_workflow_state.state_fingerprint
                    )
                    side_effect_state = (
                        ServiceSideEffectState.COMMITTED
                        if changed
                        else ServiceSideEffectState.STARTED
                    )
                    probe_error = error
                    if (
                        latest_workflow_state.capability_run_status
                        is CapabilityRunStatus.FAILED
                    ):
                        probe_error = ServiceErrorEnvelope(
                            error_kind=ServiceErrorKind.HANDLER_EXECUTION,
                            phase=ServiceExecutionPhase.HANDLER_EXECUTION,
                            message=(
                                "真实 Workflow 已进入失败状态，本次请求不会自动重试。"
                                + (
                                    "根本原因："
                                    f"{latest_workflow_state.workflow_failure.message[:1500]}"
                                    if latest_workflow_state.workflow_failure
                                    is not None
                                    else ""
                                )
                            ),
                            execution_started=True,
                            retryable=False,
                            attempt_id=attempt.id,
                            reason_code="workflow_task_reported_failed_status",
                            workflow_failure=(latest_workflow_state.workflow_failure),
                        )
                    attempt = await self._save_attempt_updates(
                        attempt,
                        status=ServiceCapabilityAttemptStatus.FAILED,
                        phase=current_phase,
                        side_effect_state=side_effect_state,
                        workflow_task_id=latest_workflow_state.workflow_task_id,
                        workflow_status_after=latest_workflow_state.task_status,
                        error_kind=probe_error.error_kind,
                        error_code=probe_error.reason_code,
                        error_summary=probe_error.message,
                        completed_at=utc_now(),
                    )
                    if (
                        invocation is not None
                        and latest_workflow_state.capability_run_status
                        is CapabilityRunStatus.FAILED
                    ):
                        invocation = await self._save_invocation_updates(
                            invocation,
                            status=ServiceInvocationStatus.FAILED,
                            last_error=latest_workflow_state.error,
                            completed_at=utc_now(),
                        )
                    if (
                        latest_workflow_state.capability_run_status
                        is CapabilityRunStatus.FAILED
                    ):
                        logger.error(
                            json_log(
                                "service_workflow_probe_reported_failed_status",
                                request_id=request.request_id,
                                service_id=request.service_id,
                                capability_id=binding.definition.capability_id,
                                capability_version=binding.definition.version,
                                attempt_id=attempt.id,
                                invocation_id=(
                                    invocation.id if invocation is not None else None
                                ),
                                capability_run_id=(run.id if run is not None else None),
                                workflow_task_id=(
                                    latest_workflow_state.workflow_task_id
                                ),
                                workflow_state=(
                                    latest_workflow_state.model_dump(mode="json")
                                ),
                                error=probe_error.model_dump(mode="json"),
                            )
                        )
                        return CapabilityErrorDispatch(
                            response=ServiceErrorResponse(
                                service_id=request.service_id,
                                invocation_id=(
                                    invocation.id if invocation is not None else None
                                ),
                                invocation_status=(
                                    invocation.status
                                    if invocation is not None
                                    else None
                                ),
                                capability_run_id=(run.id if run is not None else None),
                                capability_run_status=(
                                    run.status if run is not None else None
                                ),
                                workflow_task_id=(
                                    latest_workflow_state.workflow_task_id
                                ),
                                message=probe_error.message,
                                error=probe_error,
                            )
                        )
                    return CapabilityIncompleteDispatch(
                        response=ServiceIncompleteResponse(
                            service_id=request.service_id,
                            invocation_id=invocation.id
                            if invocation is not None
                            else None,
                            invocation_status=(
                                invocation.status if invocation is not None else None
                            ),
                            capability_run_id=run.id if run is not None else None,
                            capability_run_status=run.status
                            if run is not None
                            else None,
                            workflow_task_id=latest_workflow_state.workflow_task_id,
                            continuation=(
                                self._workflow_continuation(
                                    invocation=invocation,
                                    run=run,
                                    workflow_task_id=latest_workflow_state.workflow_task_id,
                                    pending_interaction_ids=(
                                        latest_workflow_state.pending_interaction_ids
                                    ),
                                )
                                if invocation is not None and run is not None
                                else None
                            ),
                            message=error.message,
                            error=error,
                            request_has_prior_execution=True,
                        )
                    )
                except Exception as probe_exc:
                    logger.error(
                        json_log(
                            "workflow_probe_could_not_reconcile_execution",
                            error_id=error.error_id,
                            attempt_id=attempt.id,
                            service_id=request.service_id,
                            exception=exception_diagnostic(probe_exc),
                        )
                    )

            if is_primary_workflow and task_id:
                # Task 已经出现但 Probe/服务提交无法确认结果；长期 Run 保持最后稳定快照。
                attempt = await self._save_attempt_updates(
                    attempt,
                    status=ServiceCapabilityAttemptStatus.INDETERMINATE,
                    phase=current_phase,
                    side_effect_state=ServiceSideEffectState.UNKNOWN,
                    workflow_task_id=task_id,
                    error_kind=error_kind,
                    error_code="workflow_state_indeterminate",
                    error_summary=error.message,
                )
                return CapabilityIncompleteDispatch(
                    response=ServiceIncompleteResponse(
                        service_id=request.service_id,
                        invocation_id=invocation.id if invocation is not None else None,
                        invocation_status=(
                            invocation.status if invocation is not None else None
                        ),
                        capability_run_id=run.id if run is not None else None,
                        capability_run_status=run.status if run is not None else None,
                        workflow_task_id=task_id,
                        message=error.message,
                        error=error,
                        request_has_prior_execution=True,
                    )
                )

            uncertain_write = binding.definition.side_effect in {
                SideEffectLevel.WRITE,
                SideEffectLevel.IRREVERSIBLE,
            }
            if uncertain_write:
                attempt = await self._save_attempt_updates(
                    attempt,
                    status=ServiceCapabilityAttemptStatus.INDETERMINATE,
                    phase=current_phase,
                    side_effect_state=ServiceSideEffectState.UNKNOWN,
                    error_kind=error_kind,
                    error_code="side_effect_result_unknown",
                    error_summary=error.message,
                )
                return CapabilityIncompleteDispatch(
                    response=ServiceIncompleteResponse(
                        service_id=request.service_id,
                        invocation_id=invocation.id if invocation is not None else None,
                        invocation_status=(
                            invocation.status if invocation is not None else None
                        ),
                        capability_run_id=run.id if run is not None else None,
                        capability_run_status=run.status if run is not None else None,
                        workflow_task_id=task_id,
                        message=error.message,
                        error=error,
                        request_has_prior_execution=True,
                    )
                )

            attempt = await self._save_attempt_updates(
                attempt,
                status=ServiceCapabilityAttemptStatus.FAILED,
                phase=current_phase,
                side_effect_state=ServiceSideEffectState.NOT_STARTED,
                error_kind=error_kind,
                error_code=error.reason_code,
                error_summary=error.message,
                completed_at=utc_now(),
            )
            if run is not None and not run.status.terminal:
                run = await self._save_run_updates(
                    run,
                    status=CapabilityRunStatus.FAILED,
                    error="能力执行失败。",
                    completed_at=utc_now(),
                )
            return CapabilityErrorDispatch(
                response=ServiceErrorResponse(
                    service_id=request.service_id,
                    invocation_id=invocation.id if invocation is not None else None,
                    invocation_status=(
                        invocation.status if invocation is not None else None
                    ),
                    capability_run_id=run.id if run is not None else None,
                    capability_run_status=run.status if run is not None else None,
                    message=error.message,
                    error=error,
                )
            )
        finally:
            if invocation_heartbeat is not None:
                # 必须先等待正在进行的续租结束，再释放 token。否则晚到心跳可能在 release
                # 之后重新延长一份已经结束的租约，或与下一个执行者的 acquire 交错。
                await invocation_heartbeat.stop()
            if (
                execution_token is not None
                and lease_acquired
                and invocation is not None
            ):
                try:
                    await self._repository.release_invocation_lease(
                        invocation.id,
                        owner_id=request.owner_id,
                        execution_token=execution_token,
                        now=utc_now(),
                    )
                except ServiceConflictError:
                    # 租约可能已经过期并被其它 worker 接管；当前 worker 不能清除对方 token。
                    pass

    async def _resolve_target_invocation(
        self,
        *,
        registration: ServiceRegistration,
        request: ServiceRequest,
        binding: ServiceCapabilityBinding,
        call: ServiceCapabilityToolCall,
        selected: ServiceInvocation | None,
        target_subject_id: str | None,
    ) -> ServiceInvocation | ServiceInteractionRequiredResponse:
        if call.start_new_invocation:
            return await self._create_invocation(
                registration=registration,
                request=request,
                subject_id=target_subject_id,
            )
        if call.invocation_id is not None:
            invocation = await self._repository.get_invocation(
                call.invocation_id,
                owner_id=request.owner_id,
            )
            if invocation is None:
                raise ServiceStateError("selected service invocation is unavailable")
            self._validate_invocation_target(
                registration=registration,
                request=request,
                invocation=invocation,
                expected_subject_id=target_subject_id,
            )
            return invocation
        if selected is not None:
            self._validate_invocation_target(
                registration=registration,
                request=request,
                invocation=selected,
                expected_subject_id=target_subject_id,
            )
            return selected

        candidates = await self._repository.list_invocations(
            owner_id=request.owner_id,
            service_id=request.service_id,
            scope_id=request.scope_id,
            subject_id=(
                target_subject_id
                if target_subject_id is not None
                else request.subject_id
            ),
            statuses=frozenset(
                {
                    ServiceInvocationStatus.READY,
                    ServiceInvocationStatus.ACTIVE,
                    ServiceInvocationStatus.WAITING_INTERACTION,
                }
            ),
            limit=100,
        )
        candidates = tuple(
            item
            for item in candidates
            if item.service_version == registration.definition.version
        )
        if len(candidates) == 1:
            candidate = candidates[0]
            self._validate_invocation_target(
                registration=registration,
                request=request,
                invocation=candidate,
                expected_subject_id=target_subject_id,
            )
            return candidate
        if (
            not candidates
            and request.allow_new_invocation
            and binding.definition.can_create_invocation
        ):
            return await self._create_invocation(
                registration=registration,
                request=request,
                subject_id=target_subject_id,
            )
        if not candidates:
            interaction = await self._create_input_interaction(
                registration=registration,
                request=request,
                invocation=None,
                prompt="当前没有可以继续的服务实例，请说明要查看的已有实例。",
                reason=(
                    "当前 Capability 或调用方禁止创建新 ServiceInvocation，且当前范围"
                    "没有活动实例"
                ),
            )
            return self._interaction_response(
                request=request,
                interaction=interaction,
                invocation=None,
            )
        interaction = await self._create_selection_interaction(
            registration=registration,
            request=request,
            candidates=candidates,
        )
        return self._interaction_response(
            request=request,
            interaction=interaction,
            invocation=None,
        )

    @staticmethod
    def _validate_invocation_target(
        *,
        registration: ServiceRegistration,
        request: ServiceRequest,
        invocation: ServiceInvocation,
        expected_subject_id: str | None = None,
    ) -> None:
        """复核模型、焦点或可信调用方选中的实例确实属于本次服务范围。"""

        if (
            invocation.service_id != registration.definition.service_id
            or invocation.service_version != registration.definition.version
            or invocation.scope_id != request.scope_id
        ):
            raise ServiceStateError(
                "selected service invocation does not belong to this service scope"
            )
        if (
            request.thread_id is not None
            and invocation.thread_id is not None
            and invocation.thread_id != request.thread_id
        ):
            raise ServiceStateError(
                "selected service invocation does not belong to this thread"
            )
        if (
            request.subject_id is not None
            and invocation.subject_id is not None
            and invocation.subject_id != request.subject_id
        ):
            raise ServiceStateError(
                "selected service invocation does not belong to the requested subject"
            )
        if (
            expected_subject_id is not None
            and invocation.subject_id != expected_subject_id
        ):
            raise CapabilitySubjectMismatchError(
                "selected service invocation does not belong to the capability subject"
            )

    async def _create_invocation(
        self,
        *,
        registration: ServiceRegistration,
        request: ServiceRequest,
        subject_id: str | None = None,
    ) -> ServiceInvocation:
        definition = registration.definition
        effective_subject_id = (
            subject_id if subject_id is not None else request.subject_id
        )
        parent: ServiceInvocation | None = None
        if request.parent_invocation_id is not None:
            if not request.internal_call:
                raise ServiceStateError(
                    "Lead request cannot create a nested service invocation"
                )
            parent = await self._repository.get_invocation(
                request.parent_invocation_id,
                owner_id=request.owner_id,
            )
            if parent is None:
                raise ServiceStateError("parent service invocation is unavailable")
            if parent.scope_id != request.scope_id or (
                request.thread_id is not None
                and parent.thread_id is not None
                and parent.thread_id != request.thread_id
            ):
                raise ServiceStateError(
                    "parent service invocation does not belong to this service scope"
                )
            if parent.depth + 1 > definition.max_invocation_depth:
                raise ServiceStateError("service invocation nesting depth exceeded")
            await self._validate_no_service_cycle(
                parent=parent,
                target_service_id=definition.service_id,
                target_subject_id=effective_subject_id,
                owner_id=request.owner_id,
            )
        elif request.return_to_invocation_id is not None:
            raise ServiceStateError(
                "return_to_invocation_id requires a nested service invocation"
            )
        return_to_invocation_id = parent.id if parent is not None else None
        if parent is not None and request.return_to_invocation_id is not None:
            # return_to_invocation_id 只能指向 parent 或它的祖先。该字段是返回导航，不是
            # 任意跳转地址；允许指向另一棵调用树会把两个独立客户任务错误串在一起。
            requested_return = request.return_to_invocation_id
            current: ServiceInvocation | None = parent
            visited: set[str] = set()
            while current is not None and current.id != requested_return:
                if current.id in visited:
                    raise ServiceStateError(
                        "existing service invocation lineage contains a cycle"
                    )
                visited.add(current.id)
                current = (
                    await self._repository.get_invocation(
                        current.parent_invocation_id,
                        owner_id=request.owner_id,
                    )
                    if current.parent_invocation_id is not None
                    else None
                )
            if current is None:
                raise ServiceStateError(
                    "return_to_invocation_id must reference an ancestor invocation"
                )
            return_to_invocation_id = current.id
        invocation = ServiceInvocation.create(
            service_id=definition.service_id,
            service_version=definition.version,
            owner_id=request.owner_id,
            scope_id=request.scope_id,
            thread_id=request.thread_id,
            subject_id=effective_subject_id,
            parent_invocation_id=parent.id if parent is not None else None,
            root_invocation_id=(
                parent.root_invocation_id if parent is not None else None
            ),
            return_to_invocation_id=return_to_invocation_id,
            depth=(parent.depth + 1 if parent is not None else 0),
            call_mode=request.call_mode,
        )
        created = await self._repository.create_invocation(invocation)
        if not request.internal_call:
            await self._focus_invocation(created)
        return created

    async def _validate_no_service_cycle(
        self,
        *,
        parent: ServiceInvocation,
        target_service_id: str,
        target_subject_id: str | None,
        owner_id: str,
    ) -> None:
        current: ServiceInvocation | None = parent
        visited: set[str] = set()
        while current is not None:
            if current.id in visited:
                raise ServiceStateError(
                    "existing service invocation lineage contains a cycle"
                )
            visited.add(current.id)
            if (
                current.service_id == target_service_id
                and current.subject_id == target_subject_id
            ):
                raise ServiceStateError(
                    "automatic nested call would repeat the same service and subject"
                )
            current = (
                await self._repository.get_invocation(
                    current.parent_invocation_id,
                    owner_id=owner_id,
                )
                if current.parent_invocation_id is not None
                else None
            )

    async def _resolve_or_create_run(
        self,
        *,
        registration: ServiceRegistration,
        request: ServiceRequest,
        binding: ServiceCapabilityBinding,
        call: ServiceCapabilityToolCall,
        invocation: ServiceInvocation,
        tool_call_id: str,
    ) -> ServiceCapabilityRun:
        if (
            binding.definition.executor_kind is CapabilityExecutorKind.HANDLER
            and call.run_id is not None
        ):
            raise ServiceStateError(
                "handler capability cannot reuse an existing run_id"
            )
        run_id = call.run_id
        if run_id is None and binding.definition.is_primary:
            run_id = invocation.primary_run_id
        if run_id is not None:
            run = await self._repository.get_run(run_id, owner_id=request.owner_id)
            if run is None:
                raise ServiceStateError("selected capability run is unavailable")
            if (
                run.invocation_id != invocation.id
                or run.service_id != registration.definition.service_id
                or run.capability_id != binding.definition.capability_id
                or run.capability_version != binding.definition.version
                or run.subject_id != invocation.subject_id
            ):
                raise ServiceStateError(
                    "selected capability run does not match the target capability"
                )
            return run
        run = ServiceCapabilityRun(
            invocation_id=invocation.id,
            service_id=registration.definition.service_id,
            service_version=registration.definition.version,
            capability_id=binding.definition.capability_id,
            capability_version=binding.definition.version,
            executor_kind=binding.definition.executor_kind,
            owner_id=request.owner_id,
            subject_id=invocation.subject_id,
            input_data=call.arguments,
            # Provider 的 tool_call_id 长度不受业务 Schema 控制，直接拼接可能超过数据库
            # String(256)。哈希保留同一请求/能力/Tool Call 的稳定去重语义，完整原值仍在
            # ServiceRoutingDecision 中审计，不需要塞进唯一索引。
            idempotency_key="service:"
            + hashlib.sha256(
                "\0".join(
                    (
                        request.request_id,
                        registration.definition.service_id,
                        binding.definition.capability_id,
                        tool_call_id,
                    )
                ).encode("utf-8")
            ).hexdigest(),
        )
        return await self._repository.create_run(run)

    async def _save_invocation_updates(
        self,
        invocation: ServiceInvocation,
        **updates: Any,
    ) -> ServiceInvocation:
        proposed = _validated_copy(
            invocation,
            **updates,
            revision=invocation.revision + 1,
            updated_at=utc_now(),
        )
        return await self._repository.save_invocation(
            proposed,
            expected_revision=invocation.revision,
        )

    async def _build_coordination_record(
        self,
        *,
        registration: ServiceRegistration,
        request: ServiceRequest,
        invocation: ServiceInvocation,
        source_run: ServiceCapabilityRun,
        plan: ServiceCoordinationPlan,
    ) -> ServiceCoordinationRecord:
        """校验结构化协调计划只影响同一服务实例中的真实 Run。

        计划作为事件追加到来源 ``ServiceCapabilityRun``，不会原地改写目标 Run，也不会
        直接推进或回退目标 Workflow。这样一次 Capability 结果和它声明的影响在同一个
        Run revision 中提交；如果保存失败，两者都会失败，不会留下“业务动作成功但失效
        标记只写了一半”的跨行状态。
        """

        for directive in plan.directives:
            target = await self._repository.get_run(
                directive.target_run_id,
                owner_id=request.owner_id,
            )
            if target is None:
                raise ServiceStateError(
                    "coordination plan references an unavailable capability run"
                )
            if (
                target.invocation_id != invocation.id
                or target.service_id != registration.definition.service_id
                or target.service_version != registration.definition.version
            ):
                raise ServiceStateError(
                    "coordination target does not belong to this service invocation"
                )
            if (
                target.id == source_run.id
                and directive.action is ServiceCoordinationAction.MARK_STALE
            ):
                raise ServiceStateError(
                    "capability run cannot mark its own newly produced result stale"
                )
        if len(source_run.coordination_records) >= 100:
            raise ServiceStateError(
                "capability run coordination history reached its configured limit"
            )
        # created_at 必须由受控运行时生成，不能信任 Handler 或模型提供的时间来改变事件
        # 先后顺序。Handler 只提供目标、动作和业务原因。
        return ServiceCoordinationRecord(plan=plan, created_at=utc_now())

    async def _merge_parallel_read_invocation(
        self,
        *,
        registration: ServiceRegistration,
        request: ServiceRequest,
        invocation_id: str,
        result_subject_id: str | None,
    ) -> ServiceInvocation:
        """把并行读取发现的最小导航信息安全合并回当前实例。

        每次读取拥有独立 ``ServiceCapabilityRun``，但共享同一 ``ServiceInvocation``。
        本方法只允许“未绑定主体 → 绑定主体”和“READY/ROUTING → ACTIVE”两种单调变化，
        遇到并发 CAS 时读取最新快照再合并。若此时已有串行能力持有租约，则完全不改实例，
        避免仅用于导航的读取使真实写操作在提交阶段发生 revision 冲突。
        """

        for _ in range(16):
            current = await self._repository.get_invocation(
                invocation_id,
                owner_id=request.owner_id,
            )
            if current is None:
                raise ServiceStateError("service invocation disappeared during read")
            self._validate_invocation_target(
                registration=registration,
                request=request,
                invocation=current,
            )
            if (
                result_subject_id is not None
                and current.subject_id is not None
                and current.subject_id != result_subject_id
            ):
                raise ServiceStateError(
                    "parallel read result subject_id conflicts with service invocation"
                )
            if current.execution_token is not None:
                return current

            subject_id = current.subject_id or result_subject_id
            status = (
                ServiceInvocationStatus.ACTIVE
                if current.status
                in {
                    ServiceInvocationStatus.READY,
                    ServiceInvocationStatus.ROUTING,
                }
                else current.status
            )
            if subject_id == current.subject_id and status is current.status:
                return current
            try:
                return await self._save_invocation_updates(
                    current,
                    subject_id=subject_id,
                    status=status,
                )
            except ServiceConflictError:
                # 另一个并行读取或串行能力刚刚提交；重新读取后只合并仍缺少的单调字段。
                continue
        raise ServiceConflictError(
            "service invocation changed too frequently during parallel read"
        )

    async def _save_run_updates(
        self,
        run: ServiceCapabilityRun,
        **updates: Any,
    ) -> ServiceCapabilityRun:
        proposed = _validated_copy(
            run,
            **updates,
            revision=run.revision + 1,
            updated_at=utc_now(),
        )
        return await self._repository.save_run(
            proposed,
            expected_revision=run.revision,
        )

    async def _focus_invocation(self, invocation: ServiceInvocation) -> ServiceFocus:
        current = await self._repository.get_focus(
            owner_id=invocation.owner_id,
            scope_id=invocation.scope_id,
            service_id=invocation.service_id,
        )
        history: list[str] = list(current.history if current else ())
        if current is not None and current.invocation_id != invocation.id:
            history.insert(0, current.invocation_id)
        history = [item for item in history if item != invocation.id]
        history = list(dict.fromkeys(history))[:20]
        return await self._repository.set_focus(
            ServiceFocus(
                owner_id=invocation.owner_id,
                scope_id=invocation.scope_id,
                service_id=invocation.service_id,
                invocation_id=invocation.id,
                history=tuple(history),
            )
        )

    async def _create_input_interaction(
        self,
        *,
        registration: ServiceRegistration,
        request: ServiceRequest,
        invocation: ServiceInvocation | None,
        prompt: str,
        reason: str,
    ) -> ServiceInteraction:
        if invocation is not None:
            # ServiceAgent 可能已经在同一调用中先执行读取，再提出补充问题；传入的对象
            # revision 因此可能落后。交互必须关联并更新 Repository 中的当前快照，不能用
            # 调用开始前的旧对象制造一次假的并发冲突。
            current = await self._repository.get_invocation(
                invocation.id,
                owner_id=request.owner_id,
            )
            if current is None:
                raise ServiceStateError(
                    "service invocation disappeared before input interaction"
                )
            self._validate_invocation_target(
                registration=registration,
                request=request,
                invocation=current,
            )
            invocation = current
        # 同一会话已有完全相同的 pending 问题时直接复用，避免模型协议重投制造重复项。
        pending = await self._repository.list_interactions(
            owner_id=request.owner_id,
            service_id=request.service_id,
            scope_id=request.scope_id,
            invocation_id=invocation.id if invocation is not None else None,
            statuses=frozenset({ServiceInteractionStatus.PENDING}),
            limit=100,
        )
        existing = next(
            (
                item
                for item in pending
                if item.service_version == registration.definition.version
                and item.kind is ServiceInteractionKind.INPUT
                and item.invocation_id
                == (invocation.id if invocation is not None else None)
                and item.prompt == prompt
                and item.reason == reason
            ),
            None,
        )
        if existing is not None:
            return existing
        interaction = await self._repository.create_interaction(
            ServiceInteraction(
                service_id=registration.definition.service_id,
                service_version=registration.definition.version,
                owner_id=request.owner_id,
                scope_id=request.scope_id,
                invocation_id=invocation.id if invocation is not None else None,
                kind=ServiceInteractionKind.INPUT,
                prompt=prompt,
                reason=reason,
            )
        )
        if invocation is not None and not invocation.status.terminal:
            await self._save_invocation_updates(
                invocation,
                status=ServiceInvocationStatus.WAITING_INTERACTION,
            )
        return interaction

    async def _create_selection_interaction(
        self,
        *,
        registration: ServiceRegistration,
        request: ServiceRequest,
        candidates: tuple[ServiceInvocation, ...],
        prompt: str = "当前会话中有多个可继续的服务实例，请明确选择一个。",
        reason: str = (
            "没有足够信息唯一确定 ServiceInvocation，不能按最近更新时间猜测"
        ),
    ) -> ServiceInteraction:
        if len(candidates) < 2:
            raise ServiceStateError(
                "cannot create selection interaction without at least two candidates"
            )
        options = tuple(
            ServiceInteractionOption(
                value=item.id,
                label=(
                    f"主体 {item.subject_id} 的服务实例"
                    if item.subject_id
                    else f"服务实例 {item.id}"
                ),
                description=(
                    f"状态 {item.status.value}，最近更新 {item.updated_at.isoformat()}"
                ),
            )
            for item in candidates
        )
        pending = await self._repository.list_interactions(
            owner_id=request.owner_id,
            service_id=request.service_id,
            scope_id=request.scope_id,
            statuses=frozenset({ServiceInteractionStatus.PENDING}),
            limit=100,
        )
        existing = next(
            (
                item
                for item in pending
                if item.service_version == registration.definition.version
                and item.kind is ServiceInteractionKind.SELECTION
                and item.options == options
                and item.prompt == prompt
                and item.reason == reason
            ),
            None,
        )
        if existing is not None:
            return existing
        return await self._repository.create_interaction(
            ServiceInteraction(
                service_id=registration.definition.service_id,
                service_version=registration.definition.version,
                owner_id=request.owner_id,
                scope_id=request.scope_id,
                kind=ServiceInteractionKind.SELECTION,
                prompt=prompt,
                reason=reason,
                options=options,
            )
        )

    async def _resolve_capability_confirmation(
        self,
        *,
        registration: ServiceRegistration,
        request: ServiceRequest,
        binding: ServiceCapabilityBinding,
        call: ServiceCapabilityToolCall,
        invocation: ServiceInvocation,
        effective_subject_id: str | None,
    ) -> ServiceInteraction | ServiceInteractionRequiredResponse | None:
        """为高风险 Capability 创建或核验一次性人工确认。

        ``confirmation_interaction_id`` 只是定位符，不代表批准。运行时会读取持久化交互，
        核对 owner、scope、实例、能力版本、完整规范化参数、approved 状态和是否已消费。
        因此模型不能通过填写 ``approved=true`` 或复用其它操作的确认来绕过屏障。
        """

        if not binding.definition.requires_confirmation:
            if call.confirmation_interaction_id is not None:
                raise ServiceStateError(
                    "capability does not accept confirmation_interaction_id"
                )
            return None
        if invocation.subject_id != effective_subject_id:
            raise CapabilitySubjectMismatchError(
                "confirmation invocation does not belong to the capability subject"
            )
        expected_context = {
            "capability_id": binding.definition.capability_id,
            "capability_version": binding.definition.version,
            "invocation_id": invocation.id,
            "arguments": call.arguments,
        }
        confirmation_interaction_id = call.confirmation_interaction_id
        confirmation_source = (
            "explicit_tool_argument"
            if confirmation_interaction_id is not None
            else "none"
        )
        create_reason_code = "confirmation_required_for_new_arguments"
        continuation = request.reply_to_continuation
        if confirmation_interaction_id is None and isinstance(
            continuation, ServiceInteractionContinuation
        ):
            # ``model_selects_target=False`` 时模型看不到 Confirmation ID。上一轮 Adapter 已经
            # 把可信 Artifact 转成 ``reply_to_continuation``，本轮 Runtime 只允许采用这一个
            # 紧邻上一用户轮次的 ID，并继续核对持久化 Interaction 的类型、实例、完整参数、
            # approved 状态与一次性消费标记。这里是自动定位，不是自动批准。
            continued_interaction = await self._repository.get_interaction(
                continuation.service_interaction_id,
                owner_id=request.owner_id,
            )
            if continued_interaction is None:
                raise CapabilityConfirmationStateError(
                    "confirmation_continuation_missing",
                    "上一轮确认信息已经不存在，本轮没有执行业务操作。",
                )
            if (
                continued_interaction.service_id != request.service_id
                or continued_interaction.service_version
                != registration.definition.version
                or continued_interaction.owner_id != request.owner_id
                or continued_interaction.scope_id != request.scope_id
            ):
                raise CapabilityConfirmationStateError(
                    "confirmation_continuation_identity_mismatch",
                    "上一轮确认信息不属于当前服务或会话范围，本轮没有执行业务操作。",
                    diagnostic={
                        "continuation": continuation.model_dump(mode="python"),
                        "actual_interaction": continued_interaction.model_dump(
                            mode="python"
                        ),
                        "expected_context": expected_context,
                    },
                )
            if (
                continuation.service_invocation_id is not None
                and continuation.service_invocation_id != invocation.id
            ) or continued_interaction.invocation_id != invocation.id:
                raise CapabilitySubjectMismatchError(
                    "confirmation continuation targets a different service invocation"
                )
            if continued_interaction.kind is not ServiceInteractionKind.CONFIRMATION:
                raise CapabilityConfirmationStateError(
                    "confirmation_continuation_kind_mismatch",
                    "上一轮回答的不是当前操作所需的人工确认，本轮没有执行业务操作。",
                    diagnostic={
                        "continuation": continuation.model_dump(mode="python"),
                        "actual_interaction": continued_interaction.model_dump(
                            mode="python"
                        ),
                        "expected_context": expected_context,
                    },
                )
            confirmation_interaction_id = continued_interaction.id
            confirmation_source = "inbound_continuation"

        interaction: ServiceInteraction | None = None
        if confirmation_interaction_id is not None:
            interaction = await self._repository.get_interaction(
                confirmation_interaction_id,
                owner_id=request.owner_id,
            )
            if interaction is None:
                raise CapabilityConfirmationStateError(
                    "confirmation_interaction_missing",
                    "指定的确认记录已经不存在，本轮没有执行业务操作。",
                )
            if (
                interaction.service_id != request.service_id
                or interaction.service_version != registration.definition.version
                or interaction.owner_id != request.owner_id
                or interaction.scope_id != request.scope_id
                or interaction.invocation_id != invocation.id
                or interaction.kind is not ServiceInteractionKind.CONFIRMATION
            ):
                raise CapabilityConfirmationStateError(
                    "confirmation_interaction_identity_mismatch",
                    "确认记录与当前服务、实例或能力不匹配，本轮没有执行业务操作。",
                    diagnostic={
                        "confirmation_source": confirmation_source,
                        "actual_interaction": interaction.model_dump(mode="python"),
                        "expected_context": expected_context,
                    },
                )

            context_matches = interaction.context_data == expected_context
            classification: str
            if interaction.status is ServiceInteractionStatus.PENDING:
                if context_matches:
                    classification = "pending_same_arguments_reused"
                    logger.info(
                        json_log(
                            "capability_confirmation_classified",
                            request_id=request.request_id,
                            service_id=request.service_id,
                            capability_id=binding.definition.capability_id,
                            invocation_id=invocation.id,
                            interaction_id=interaction.id,
                            confirmation_source=confirmation_source,
                            interaction_status=interaction.status.value,
                            context_matches=True,
                            approved=None,
                            consumed_by_run_id=interaction.consumed_by_run_id,
                            classification=classification,
                            reason_code="confirmation_pending_same_arguments",
                            expected_context=expected_context,
                            actual_interaction=interaction.model_dump(mode="python"),
                        )
                    )
                    return self._interaction_response(
                        request=request,
                        interaction=interaction,
                        invocation=invocation,
                    )
                raise CapabilityConfirmationStateError(
                    "confirmation_pending_for_different_arguments",
                    "当前还有另一项操作正在等待确认；请先处理该确认，再提交新的操作。",
                    diagnostic={
                        "confirmation_source": confirmation_source,
                        "actual_interaction": interaction.model_dump(mode="python"),
                        "expected_context": expected_context,
                    },
                )

            if interaction.status is ServiceInteractionStatus.CANCELLED:
                raise CapabilityConfirmationStateError(
                    "confirmation_interaction_cancelled",
                    "这项确认已经取消，本轮没有执行业务操作。",
                    diagnostic={
                        "confirmation_source": confirmation_source,
                        "actual_interaction": interaction.model_dump(mode="python"),
                        "expected_context": expected_context,
                    },
                )
            if interaction.status is not ServiceInteractionStatus.RESOLVED:
                raise CapabilityConfirmationStateError(
                    "confirmation_interaction_status_invalid",
                    "确认记录处于无法识别的状态，本轮没有执行业务操作。",
                    diagnostic={
                        "confirmation_source": confirmation_source,
                        "actual_interaction": interaction.model_dump(mode="python"),
                        "expected_context": expected_context,
                    },
                )

            approved = interaction.response_data == {
                "kind": "confirmation",
                "approved": True,
            }
            rejected = interaction.response_data == {
                "kind": "confirmation",
                "approved": False,
            }
            if not approved and not rejected:
                raise CapabilityConfirmationStateError(
                    "confirmation_response_invalid",
                    "确认记录缺少明确的接受或拒绝结论，本轮没有执行业务操作。",
                    diagnostic={
                        "confirmation_source": confirmation_source,
                        "actual_interaction": interaction.model_dump(mode="python"),
                        "expected_context": expected_context,
                    },
                )
            if context_matches and approved:
                if interaction.consumed_by_run_id is not None:
                    raise CapabilityConfirmationStateError(
                        "confirmation_already_consumed",
                        "这项确认已经用于一次业务执行，不能重复使用。",
                        diagnostic={
                            "confirmation_source": confirmation_source,
                            "actual_interaction": interaction.model_dump(mode="python"),
                            "expected_context": expected_context,
                        },
                    )
                logger.info(
                    json_log(
                        "capability_confirmation_classified",
                        request_id=request.request_id,
                        service_id=request.service_id,
                        capability_id=binding.definition.capability_id,
                        invocation_id=invocation.id,
                        interaction_id=interaction.id,
                        confirmation_source=confirmation_source,
                        interaction_status=interaction.status.value,
                        context_matches=True,
                        approved=True,
                        consumed_by_run_id=None,
                        classification="approved_same_arguments_reused",
                        reason_code="confirmation_approved_same_arguments",
                        expected_context=expected_context,
                        actual_interaction=interaction.model_dump(mode="python"),
                    )
                )
                return interaction
            if context_matches and rejected:
                raise CapabilityConfirmationStateError(
                    "confirmation_rejected_same_arguments",
                    "用户已经拒绝过这项完全相同的操作，本轮不会再次请求确认或执行。",
                    diagnostic={
                        "confirmation_source": confirmation_source,
                        "actual_interaction": interaction.model_dump(mode="python"),
                        "expected_context": expected_context,
                    },
                )

            # 已解决 Confirmation 只对当时的完整规范化参数有效。无论旧结论是接受还是
            # 拒绝，参数改变后都不能复用；后续统一进入“查找或创建新确认”的路径。真实
            # 故障中 60 万草稿被拒绝、90 万新草稿正是这一分支。
            create_reason_code = (
                "approved_confirmation_arguments_changed"
                if approved
                else "rejected_confirmation_arguments_changed"
            )
            logger.info(
                json_log(
                    "capability_confirmation_classified",
                    request_id=request.request_id,
                    service_id=request.service_id,
                    capability_id=binding.definition.capability_id,
                    invocation_id=invocation.id,
                    interaction_id=interaction.id,
                    confirmation_source=confirmation_source,
                    interaction_status=interaction.status.value,
                    context_matches=False,
                    approved=approved,
                    consumed_by_run_id=interaction.consumed_by_run_id,
                    classification="resolved_arguments_changed_requires_new_confirmation",
                    reason_code=create_reason_code,
                    expected_context=expected_context,
                    actual_interaction=interaction.model_dump(mode="python"),
                )
            )
            interaction = None

        if interaction is None:
            pending = await self._repository.list_interactions(
                owner_id=request.owner_id,
                service_id=request.service_id,
                scope_id=request.scope_id,
                invocation_id=invocation.id,
                statuses=frozenset({ServiceInteractionStatus.PENDING}),
                limit=100,
            )
            pending_confirmations = tuple(
                item
                for item in pending
                if item.service_version == registration.definition.version
                and item.kind is ServiceInteractionKind.CONFIRMATION
            )
            interaction = next(
                (
                    item
                    for item in pending_confirmations
                    if item.context_data == expected_context
                ),
                None,
            )
            if interaction is None and pending_confirmations:
                # 同一个 ServiceInvocation 上存在不同参数的待确认写操作时，不允许并排创建
                # 第二个 Confirmation。否则用户一句“接受”可能无法明确对应哪一份草稿。
                raise CapabilityConfirmationStateError(
                    "confirmation_pending_for_different_arguments",
                    "当前还有另一项操作正在等待确认；请先处理该确认，再提交新的操作。",
                    diagnostic={
                        "confirmation_source": confirmation_source,
                        "pending_confirmations": [
                            item.model_dump(mode="python")
                            for item in pending_confirmations
                        ],
                        "expected_context": expected_context,
                    },
                )
            if interaction is None:
                prompt = (
                    f"即将执行“{binding.definition.description}”。这项操作会改变"
                    "正式业务数据，请明确确认是否继续。"
                )
                if binding.confirmation_prompt_builder is not None:
                    prompt = binding.confirmation_prompt_builder(
                        ServiceCapabilityConfirmationContext(
                            service_definition=registration.definition,
                            definition=binding.definition,
                            request=request,
                            invocation=invocation,
                            capability_input=dict(call.arguments),
                        )
                    ).strip()
                    if not prompt:
                        raise ServiceStateError(
                            "confirmation prompt builder returned an empty prompt"
                        )
                interaction = await self._repository.create_interaction(
                    ServiceInteraction(
                        service_id=registration.definition.service_id,
                        service_version=registration.definition.version,
                        owner_id=request.owner_id,
                        scope_id=request.scope_id,
                        invocation_id=invocation.id,
                        kind=ServiceInteractionKind.CONFIRMATION,
                        prompt=prompt,
                        reason=(
                            f"{binding.definition.capability_id} 的 SideEffectLevel 为 "
                            f"{binding.definition.side_effect.value}，且配置了人工确认屏障"
                        ),
                        context_data=expected_context,
                    )
                )
                if not invocation.status.terminal:
                    invocation = await self._save_invocation_updates(
                        invocation,
                        status=ServiceInvocationStatus.WAITING_INTERACTION,
                    )
                classification = "new_confirmation_created"
            else:
                classification = "existing_pending_confirmation_reused"
            logger.info(
                json_log(
                    "capability_confirmation_classified",
                    request_id=request.request_id,
                    service_id=request.service_id,
                    capability_id=binding.definition.capability_id,
                    invocation_id=invocation.id,
                    interaction_id=interaction.id,
                    confirmation_source=confirmation_source,
                    interaction_status=interaction.status.value,
                    context_matches=True,
                    approved=None,
                    consumed_by_run_id=interaction.consumed_by_run_id,
                    classification=classification,
                    reason_code=create_reason_code,
                    expected_context=expected_context,
                    actual_interaction=interaction.model_dump(mode="python"),
                )
            )
            return self._interaction_response(
                request=request,
                interaction=interaction,
                invocation=invocation,
            )
        raise AssertionError("confirmation resolution reached an impossible state")

    async def _consume_confirmation(
        self,
        interaction: ServiceInteraction,
        *,
        run_id: str,
    ) -> ServiceInteraction:
        """在调用 Handler 前把批准记录与唯一 Run 原子绑定，阻止重复使用。"""

        consumed = _validated_copy(
            interaction,
            consumed_by_run_id=run_id,
            consumed_at=utc_now(),
            revision=interaction.revision + 1,
        )
        return await self._repository.save_interaction(
            consumed,
            expected_revision=interaction.revision,
        )

    async def _resolve_interaction(
        self,
        *,
        registration: ServiceRegistration,
        request: ServiceRequest,
        interaction_id: str,
        response: ServiceInteractionResponse,
        reason: str,
        tool_call_id: str,
        model_usage: ExecutionUsage,
    ) -> CapabilityDispatchResult:
        interaction = await self._repository.get_interaction(
            interaction_id,
            owner_id=request.owner_id,
        )
        if (
            interaction is None
            or interaction.service_id != request.service_id
            or interaction.service_version != registration.definition.version
            or interaction.scope_id != request.scope_id
            or interaction.status is not ServiceInteractionStatus.PENDING
        ):
            error = ServiceErrorEnvelope(
                error_kind=ServiceErrorKind.TARGET_REJECTED,
                phase=ServiceExecutionPhase.TARGET_RESOLUTION,
                message="这项服务问题已经不可回答或已经处理完成。",
                execution_started=False,
                retryable=False,
                reason_code="service_interaction_not_pending",
            )
            return CapabilityErrorDispatch(
                response=ServiceErrorResponse(
                    service_id=request.service_id,
                    message=error.message,
                    error=error,
                )
            )
        continuation = request.reply_to_continuation
        if (
            isinstance(continuation, ServiceInteractionContinuation)
            and continuation.service_interaction_id != interaction.id
        ):
            error = ServiceErrorEnvelope(
                error_kind=ServiceErrorKind.TARGET_REJECTED,
                phase=ServiceExecutionPhase.TARGET_RESOLUTION,
                message="本次回答与紧邻上一轮展示的服务问题不一致。",
                execution_started=False,
                retryable=False,
                reason_code="service_interaction_continuation_mismatch",
            )
            return CapabilityErrorDispatch(
                response=ServiceErrorResponse(
                    service_id=request.service_id,
                    message=error.message,
                    error=error,
                )
            )
        response_data = response.model_dump(mode="json", exclude_none=True)
        selected_invocation: ServiceInvocation | None = None
        invalid_reason: str | None = None
        if interaction.kind is ServiceInteractionKind.SELECTION:
            if not isinstance(response, ServiceSelectionInteractionResponse):
                invalid_reason = "selection_requires_selected_option"
            elif response.selected_option not in {
                item.value for item in interaction.options
            }:
                invalid_reason = "selection_option_not_allowed"
            else:
                selected_invocation = await self._repository.get_invocation(
                    response.selected_option,
                    owner_id=request.owner_id,
                )
                if selected_invocation is None:
                    invalid_reason = "selection_invocation_disappeared"
        elif interaction.kind is ServiceInteractionKind.INPUT and not isinstance(
            response, ServiceInputInteractionResponse
        ):
            invalid_reason = "input_requires_input_text"
        elif interaction.kind is ServiceInteractionKind.CONFIRMATION and not isinstance(
            response, ServiceConfirmationInteractionResponse
        ):
            invalid_reason = "confirmation_requires_approved"
        if invalid_reason is not None:
            payload = {
                "error_kind": "service_interaction_response_validation",
                "phase": ServiceExecutionPhase.INPUT_VALIDATION.value,
                "execution_started": False,
                "retryable": True,
                "reason_code": invalid_reason,
                "interaction_id": interaction.id,
                "interaction_kind": interaction.kind.value,
                "allowed_options": [item.value for item in interaction.options],
            }
            return CapabilityRepairRequiredDispatch(
                repair_kind=ServiceRepairKind.INPUT,
                payload=payload,
                fingerprint=_stable_fingerprint(payload),
            )

        resolved = _validated_copy(
            interaction,
            status=ServiceInteractionStatus.RESOLVED,
            response_data=response_data,
            resolved_at=utc_now(),
            revision=interaction.revision + 1,
        )
        await self._repository.save_interaction(
            resolved,
            expected_revision=interaction.revision,
        )
        if selected_invocation is not None:
            # 先完成 Interaction 的 CAS，再改变焦点。否则 Interaction 保存冲突时会留下
            # “问题仍待答、焦点却已切换”的半提交状态。
            await self._focus_invocation(selected_invocation)
        invocation_id = (
            selected_invocation.id
            if selected_invocation is not None
            else interaction.invocation_id
        )
        await self._repository.append_routing_decision(
            ServiceRoutingDecision(
                service_id=registration.definition.service_id,
                service_version=registration.definition.version,
                owner_id=request.owner_id,
                scope_id=request.scope_id,
                invocation_id=invocation_id,
                source=ServiceRoutingSource.USER_INTERACTION,
                user_request=request.user_request,
                selected_invocation_id=invocation_id,
                arguments=response_data,
                reason=reason,
                model_name=registration.definition.agent.model_name,
                prompt_version=registration.definition.agent.prompt_version,
                tool_call_id=tool_call_id,
                usage=model_usage,
            )
        )
        if interaction.invocation_id is not None:
            current = await self._repository.get_invocation(
                interaction.invocation_id,
                owner_id=request.owner_id,
            )
            if (
                current is not None
                and current.status is ServiceInvocationStatus.WAITING_INTERACTION
            ):
                remaining = await self._repository.list_interactions(
                    owner_id=request.owner_id,
                    service_id=request.service_id,
                    scope_id=request.scope_id,
                    invocation_id=current.id,
                    statuses=frozenset({ServiceInteractionStatus.PENDING}),
                    limit=100,
                )
                if not remaining:
                    await self._save_invocation_updates(
                        current,
                        status=ServiceInvocationStatus.ACTIVE,
                    )
        return CapabilityNoActionDispatch(
            response=ServiceNoActionResponse(
                service_id=request.service_id,
                invocation_id=invocation_id,
                invocation_status=(
                    selected_invocation.status
                    if selected_invocation is not None
                    else None
                ),
                message="服务级交互已记录，可以根据该回答继续选择能力。",
                reason_code="service_interaction_resolved",
                data={
                    "interaction_id": interaction.id,
                    "selected_invocation_id": invocation_id,
                },
            ),
            source=ServiceAgentOutcomeSource.SERVICE_INTERACTION,
        )

    async def _record_decision(
        self,
        *,
        registration: ServiceRegistration,
        request: ServiceRequest,
        source: ServiceRoutingSource,
        binding: ServiceCapabilityBinding,
        call: ServiceCapabilityToolCall,
        invocation: ServiceInvocation | None,
        run: ServiceCapabilityRun | None,
        tool_call_id: str,
        model_usage: ExecutionUsage,
        target_decision: TargetPolicyDecision | None = None,
        target_repair_round: int = 0,
    ) -> None:
        persisted_tool_call_id = (
            tool_call_id
            if len(tool_call_id) <= 256
            else "sha256:" + hashlib.sha256(tool_call_id.encode("utf-8")).hexdigest()
        )
        candidate_ids: tuple[str, ...] = ()
        if isinstance(target_decision, RepairTargetDecision):
            candidate_ids = tuple(
                item.run_id or item.invocation_id
                for item in target_decision.repair.candidates
            )
        elif isinstance(target_decision, TargetSelectionDecision):
            candidate_ids = tuple(
                item.run_id or item.invocation_id for item in target_decision.candidates
            )
        await self._repository.append_routing_decision(
            ServiceRoutingDecision(
                service_id=registration.definition.service_id,
                service_version=registration.definition.version,
                owner_id=request.owner_id,
                scope_id=request.scope_id,
                invocation_id=invocation.id if invocation is not None else None,
                source=source,
                user_request=request.user_request,
                selected_capability_id=binding.definition.capability_id,
                selected_run_id=run.id if run is not None else None,
                selected_invocation_id=(
                    invocation.id if invocation is not None else call.invocation_id
                ),
                arguments=call.arguments,
                reason=call.reason,
                model_name=(
                    registration.definition.agent.model_name
                    if source is ServiceRoutingSource.AI
                    else None
                ),
                prompt_version=(
                    registration.definition.agent.prompt_version
                    if source is ServiceRoutingSource.AI
                    else None
                ),
                tool_call_id=persisted_tool_call_id,
                target_decision_kind=(
                    target_decision.kind if target_decision is not None else None
                ),
                target_reason_code=(
                    target_decision.reason_code if target_decision is not None else None
                ),
                target_state_fingerprint=(
                    target_decision.state_fingerprint
                    if target_decision is not None
                    else None
                ),
                target_candidate_ids=candidate_ids,
                target_repair_round=target_repair_round,
                usage=model_usage,
            )
        )


__all__ = [
    "ServiceStateError",
    "VerticalServiceRuntime",
]
