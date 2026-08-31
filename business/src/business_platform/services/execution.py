"""``ServiceCapability`` 的 Handler 与 Workflow 统一执行边界。

``ServiceAgent`` 只产生经过协议校验的 Tool Call，不直接调用领域函数。编排器先使用
``ServiceCapabilityDefinition.input_model`` 规范化输入，再把可信上下文交给本模块。
``HandlerExecutor`` 负责一次性 Python 业务能力；``WorkflowExecutor`` 负责创建或继续一张
完整 Workflow，并要求返回真实 ``workflow_task_id``。两者最终都返回
``ServiceCapabilityExecutionResult``，因此上层可以用同一套 ``ServiceCapabilityRun``
提交逻辑处理完成、等待和失败。

如果把两类能力都当成普通 Handler，Workflow 等待用户时容易被误标为已完成；如果完全
分成两套调用协议，权限、超时、输出 Schema 和审计又会重复实现。本模块保留执行语义
差异，同时统一可信边界。
"""

from __future__ import annotations

import asyncio
import inspect
from abc import ABC, abstractmethod
from collections.abc import Mapping

from pydantic import ValidationError as PydanticValidationError

from business_platform.services.catalog import (
    CapabilityHandler,
    ServiceCapabilityBinding,
    ServiceCapabilityContext,
)
from business_platform.services.models import (
    CapabilityExecutorKind,
    CapabilityRunStatus,
    ServiceCapabilityExecutionResult,
    ServiceExecutionPhase,
    ServiceSideEffectState,
)
from business_platform.workflows.models import SideEffectLevel


class ServiceCapabilityExecutionError(RuntimeError):
    """能力实现违反执行协议、输出 Schema 或超时预算。"""


class ServiceCapabilityExecutor(ABC):
    """Handler 与 Workflow 执行器共用的最小协议。"""

    @property
    @abstractmethod
    def kind(self) -> CapabilityExecutorKind: ...

    @abstractmethod
    async def execute(
        self,
        *,
        binding: ServiceCapabilityBinding,
        context: ServiceCapabilityContext,
    ) -> ServiceCapabilityExecutionResult: ...


class _BoundedCapabilityExecutor(ServiceCapabilityExecutor):
    """集中实现同步卸载、超时、结果类型和 output_model 校验。"""

    async def _invoke_handler(
        self,
        *,
        handler: CapabilityHandler,
        context: ServiceCapabilityContext,
    ) -> ServiceCapabilityExecutionResult:
        """按 Capability 自己的总时限调用同步或异步能力实现。

        ``execution_timeout_seconds=None`` 表示这一层不启动倒计时。具体 Workflow Node
        仍然受自己的 Agent、Handler 和外部 I/O 时限约束，不能把这里的“无限”理解成
        整条调用链所有超时都被关闭。
        """

        async def invoke() -> ServiceCapabilityExecutionResult:
            if inspect.iscoroutinefunction(handler):
                result = await handler(context)
            else:
                # 同步 Handler 可能进行较慢的领域计算。放入线程可避免阻塞 Gateway 事件
                # 循环；若同步函数返回 Awaitable，仍继续等待它，兼容装饰器包装后的实现。
                result = await asyncio.to_thread(handler, context)
                if inspect.isawaitable(result):
                    result = await result
            if not isinstance(result, ServiceCapabilityExecutionResult):
                raise ServiceCapabilityExecutionError(
                    "capability handler must return ServiceCapabilityExecutionResult"
                )
            return result

        timeout_seconds = context.definition.execution_timeout_seconds
        execution_timeout = asyncio.timeout(timeout_seconds)
        try:
            async with execution_timeout:
                return await invoke()
        except TimeoutError as exc:
            # Handler 自己也可能抛出 TimeoutError，例如外部 API 的读取时限到期。只有
            # 本执行器创建的倒计时确实到期时，才能改写成 Capability 总时限错误；否则
            # 必须保留原异常，让上层按真实失败来源记录和处理。
            if not execution_timeout.expired():
                raise
            # ``asyncio.timeout(None)`` 不会到期，因此这里一定是显式有限时限。
            assert timeout_seconds is not None
            raise ServiceCapabilityExecutionError(
                f"service capability execution timed out after "
                f"{timeout_seconds:g} seconds"
            ) from exc

    @staticmethod
    def _validate_output(
        *,
        binding: ServiceCapabilityBinding,
        result: ServiceCapabilityExecutionResult,
    ) -> ServiceCapabilityExecutionResult:
        """用唯一 ``output_model`` 复核成功或等待结果，不信任 Handler 松散字典。"""

        output_model = binding.definition.output_model
        if result.output_data is None:
            if result.status is CapabilityRunStatus.FAILED:
                # FAILED 已由 ``ServiceCapabilityExecutionResult`` 强制携带 error；此时
                # 没有业务成功结果可以校验。其它状态必须提交正式输出，即使能力没有
                # 正文也应返回满足封闭空 Model 的 ``{}``，不能让“返回了 None”与真实
                # Tool 成功混为一谈。
                return result
            raise ServiceCapabilityExecutionError(
                f"capability {binding.definition.capability_id}@"
                f"{binding.definition.version} returned {result.status.value} "
                f"without output_data required by {output_model.__name__}"
            )
        try:
            normalized = output_model.model_validate(result.output_data).model_dump(
                mode="json"
            )
        except PydanticValidationError as exc:
            raise ServiceCapabilityExecutionError(
                f"capability output violates "
                f"{binding.definition.capability_id}@{binding.definition.version} "
                f"output_model: {exc}"
            ) from exc
        return result.model_copy(update={"output_data": normalized})


class HandlerExecutor(_BoundedCapabilityExecutor):
    """执行一次性领域 Handler，并拒绝伪造 Workflow 关联。"""

    @property
    def kind(self) -> CapabilityExecutorKind:
        return CapabilityExecutorKind.HANDLER

    async def execute(
        self,
        *,
        binding: ServiceCapabilityBinding,
        context: ServiceCapabilityContext,
    ) -> ServiceCapabilityExecutionResult:
        if binding.definition.executor_kind is not self.kind:
            raise ServiceCapabilityExecutionError(
                "handler executor received a non-handler capability"
            )
        result = await self._invoke_handler(handler=binding.handler, context=context)
        await context.report_execution(
            phase=ServiceExecutionPhase.RESULT_VALIDATION,
            side_effect_state=(
                ServiceSideEffectState.COMMITTED
                if binding.definition.side_effect
                in {SideEffectLevel.WRITE, SideEffectLevel.IRREVERSIBLE}
                else ServiceSideEffectState.NOT_STARTED
            ),
        )
        if result.workflow_task_id is not None:
            raise ServiceCapabilityExecutionError(
                "handler capability must not return workflow_task_id"
            )
        if result.status is CapabilityRunStatus.WAITING:
            # 普通 Handler 不拥有可恢复 DAG 或独立交互 Repository。需要跨轮等待的行为
            # 应实现为 Workflow，或由服务编排层在执行前创建 ServiceInteraction。
            raise ServiceCapabilityExecutionError(
                "handler capability cannot return WAITING without a workflow"
            )
        return self._validate_output(binding=binding, result=result)


class WorkflowExecutor(_BoundedCapabilityExecutor):
    """执行一张完整 Workflow 的启动或生命周期操作。

    领域 Adapter 仍负责调用自己的 ``WorkflowTaskService``，本类只保证非失败结果携带
    真实 ``workflow_task_id``，并把 WAITING 保留为可恢复状态。它不会解析 DAG Node，
    也不会允许 ServiceAgent 直接选择任意 step。
    """

    @property
    def kind(self) -> CapabilityExecutorKind:
        return CapabilityExecutorKind.WORKFLOW

    async def execute(
        self,
        *,
        binding: ServiceCapabilityBinding,
        context: ServiceCapabilityContext,
    ) -> ServiceCapabilityExecutionResult:
        if binding.definition.executor_kind is not self.kind:
            raise ServiceCapabilityExecutionError(
                "workflow executor received a non-workflow capability"
            )
        result = await self._invoke_handler(handler=binding.handler, context=context)
        await context.report_execution(
            phase=ServiceExecutionPhase.RESULT_VALIDATION,
            side_effect_state=(
                ServiceSideEffectState.COMMITTED
                if binding.definition.side_effect
                in {SideEffectLevel.WRITE, SideEffectLevel.IRREVERSIBLE}
                else ServiceSideEffectState.NOT_STARTED
            ),
            workflow_task_id=result.workflow_task_id,
        )
        if (
            result.status is not CapabilityRunStatus.FAILED
            and not result.workflow_task_id
        ):
            raise ServiceCapabilityExecutionError(
                "workflow capability result requires workflow_task_id"
            )
        return self._validate_output(binding=binding, result=result)


class ServiceCapabilityExecutorRegistry:
    """按 ``CapabilityExecutorKind`` 解析唯一执行器的冻结注册表。"""

    def __init__(
        self,
        executors: Mapping[CapabilityExecutorKind, ServiceCapabilityExecutor]
        | None = None,
    ) -> None:
        configured = dict(
            executors
            or {
                CapabilityExecutorKind.HANDLER: HandlerExecutor(),
                CapabilityExecutorKind.WORKFLOW: WorkflowExecutor(),
            }
        )
        expected = set(CapabilityExecutorKind)
        if set(configured) != expected:
            raise ValueError(
                "service capability executor registry must define every executor kind"
            )
        for kind, executor in configured.items():
            if executor.kind is not kind:
                raise ValueError(
                    "service capability executor is registered under wrong kind"
                )
        self._executors = configured

    def get(self, kind: CapabilityExecutorKind) -> ServiceCapabilityExecutor:
        """返回指定类型的冻结执行器。"""

        return self._executors[kind]


__all__ = [
    "HandlerExecutor",
    "ServiceCapabilityExecutionError",
    "ServiceCapabilityExecutor",
    "ServiceCapabilityExecutorRegistry",
    "WorkflowExecutor",
]
