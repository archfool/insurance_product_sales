"""同时支持 LLM 节点与直接节点的工作流步骤执行策略。

``WorkflowEngine`` 只负责决定哪一个步骤在 DAG 上已经就绪，并在调用外部代码前后
持久化状态；本模块依据 ``WorkflowStep.agent_mode`` 选择“LLM 预处理后调用 Handler”
或“直接调用 Handler”，并为模型准备与 Handler 提供互不占用的超时预算，同时让两条
路径共享限流和同步卸载边界。若没有这一层，慢模型会挤占 Handler 时限，直接节点也
容易绕过已有资源保护，或者迫使 ``WorkflowEngine`` 同时理解模型与 Handler 的部署
细节。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from dataclasses import dataclass
from typing import Protocol

from business_platform.workflows.agent import (
    WorkflowAgent,
    WorkflowStepExecution,
)
from business_platform.workflows.evaluation import sum_execution_usages
from business_platform.workflows.models import (
    ExecutionUsage,
    SkillExecutionContext,
    StepAgentAction,
    StepAgentMode,
    WorkflowAgentMessage,
)


class SkillExecutionTimeoutError(TimeoutError):
    """Python Handler 阶段超过其独立执行时限时抛出。

    引擎会将此异常和其它 Handler 异常一样持久化为对应步骤的 ``FAILED`` 状态。
    它不表示 ``WorkflowAgent`` 模型准备超时；后者由
    ``WorkflowAgentPreparationTimeoutError`` 表达。保留两个异常类型，宿主才能在
    日志、指标和用户展示中区别 Provider/Tool 协议失败与实际业务执行超时。
    """


@dataclass(frozen=True, slots=True)
class ExecutionPolicy:
    """默认进程内执行器的资源保护策略。

    ``max_concurrency`` 限制的是一台 ``WorkflowEngine`` 中同时占用本执行器的节点
    数量；超出上限的步骤会等待配额。每个 REQUIRED Skill 的模型准备总预算来自
    ``SkillDefinition.agent_timeout_seconds``，Handler 预算来自
    ``SkillDefinition.handler_timeout_seconds``；DISABLED Skill 只使用后者。

    同步 Handler 默认在线程池中运行，因此 CPU 或阻塞 I/O 不会阻塞事件循环，超时
    计时也能正常触发。Python 无法安全强杀已经开始的线程：Handler 应保持幂等、并为
    外部 I/O 自己设置更短的超时。关闭 ``offload_sync_handlers`` 可保留旧的事件循环
    内调用方式，但这类 Handler 阻塞事件循环时无法可靠地被本执行器超时中断。
    """

    max_concurrency: int = 8
    offload_sync_handlers: bool = True
    # lease 属于持久化执行归属，而非单个 asyncio timeout。Handler 正常运行时由
    # Engine 定期续约；进程崩溃、失联或被取消后，另一调用方只能在该时间过去后
    # 才会把遗留 RUNNING 收敛为失败。
    lease_seconds: float = 75.0
    heartbeat_interval_seconds: float = 10.0

    def __post_init__(self) -> None:
        if self.max_concurrency < 1:
            raise ValueError("max_concurrency must be at least 1")
        if self.lease_seconds <= 0:
            raise ValueError("lease_seconds must be greater than 0")
        if self.heartbeat_interval_seconds <= 0:
            raise ValueError("heartbeat_interval_seconds must be greater than 0")
        if self.heartbeat_interval_seconds >= self.lease_seconds:
            raise ValueError(
                "heartbeat_interval_seconds must be less than lease_seconds"
            )


class WorkflowStepExecutor(Protocol):
    """可替换的单个 ``WorkflowStep`` 执行边界。

    自定义执行器可以将 LLM 预处理与 Handler 调用提交到队列或远程 Worker；它应在
    成功时返回 ``WorkflowStepExecution``，并在不可恢复的执行失败时抛出异常。任务
    状态、CAS 保存和结果投影始终由 ``WorkflowEngine`` 负责。若没有该协议，Engine
    会被迫同时了解 LangChain 调用、并发控制和领域 Handler 的部署细节。
    """

    async def execute(
        self, agent: WorkflowAgent, context: SkillExecutionContext
    ) -> WorkflowStepExecution:
        """按节点模式执行一个已由 DAG 固定的普通 Skill 步骤。"""


class AgentStepExecutor:
    """默认的进程内 ``WorkflowStepExecutor``。

    它先从当前 ``WorkflowAgent`` 的局部 Tool scope 取得两个 Skill 超时配置，再在同一
    个并发槽位内按 ``StepAgentMode`` 分流。``REQUIRED`` 路径先让
    ``WorkflowAgent.prepare_step()`` 使用完整模型预算；只有决定为 ``EXECUTE`` 时才
    启动独立 Handler 预算。``DISABLED`` 路径完全不调用模型，只执行固定 Handler。
    两条路径都不接受全局 SkillRegistry，因此父子工作流即使并发运行也不会越过各自
    的能力边界。

    如果继续用一个 ``asyncio.timeout()`` 包围整个节点，三次协议修复会与 Handler 争抢
    同一时限，最终把模型 JSON 错误误报成 ``SkillExecutionTimeoutError``。本类因此只
    负责 Handler timeout；模型准备 timeout 留在 ``WorkflowAgent.prepare_step()``，
    让它能在取消前保留 ``last_protocol_error``。
    """

    def __init__(
        self,
        *,
        policy: ExecutionPolicy | None = None,
    ) -> None:
        self._policy = policy or ExecutionPolicy()
        # 该信号量由同一 Engine 的所有 advance 调用共用，因此并发请求不会分别绕过
        # 波次限制。它是单进程保护；多进程部署仍需在未来接入租约/队列执行器。
        self._slots = asyncio.Semaphore(self._policy.max_concurrency)

    @property
    def policy(self) -> ExecutionPolicy:
        """返回不可变策略快照，供宿主诊断当前资源边界。"""

        return self._policy

    async def execute(
        self, agent: WorkflowAgent, context: SkillExecutionContext
    ) -> WorkflowStepExecution:
        """等待执行配额，并以两个独立预算完成受控执行。"""

        definition = agent.skill_definition(
            context.step.skill or "", context.step.skill_version
        )
        async with self._slots:
            if context.step.agent_mode is StepAgentMode.REQUIRED:
                decision, messages = await agent.prepare_step(
                    context,
                    timeout_seconds=definition.agent_timeout_seconds,
                )
                if decision.action is not StepAgentAction.EXECUTE:
                    # REQUEST_INPUT 和 SKIP 都不会接触 Handler，因此不能为了统一代码形状
                    # 虚构一次 Handler timeout。它们仍交给 `execute_prepared_step()` 做
                    # 决定复核并形成统一执行结果。
                    return await agent.execute_prepared_step(
                        context,
                        decision=decision,
                        messages=messages,
                        offload_sync=self._policy.offload_sync_handlers,
                    )
                try:
                    return await self._execute_handler_with_timeout(
                        agent.execute_prepared_step(
                            context,
                            decision=decision,
                            messages=messages,
                            offload_sync=self._policy.offload_sync_handlers,
                        ),
                        skill_name=definition.name,
                        skill_version=definition.version,
                        timeout_seconds=definition.handler_timeout_seconds,
                    )
                except Exception as exc:
                    # Handler 失败不会产生 WorkflowStepExecution，但此前的模型准备响应
                    # 已经真实发生。把已知用量挂到原异常上，Engine 就能继续保留原始
                    # Handler/timeout 类型和错误文本，同时把这部分消耗写入局部与根预算。
                    # 若不这样做，持续让 Handler 失败便能反复绕过 token/cost 上限。
                    self._attach_completed_agent_context(
                        exc,
                        decision=decision,
                        messages=messages,
                    )
                    raise
            # `WorkflowStep` 的模型校验已经保证只有普通 SKILL 可以使用 `DISABLED`。
            # 这里仍以枚举显式分流，避免以后增加新模式时静默落入直接 Handler 路径。
            if context.step.agent_mode is StepAgentMode.DISABLED:
                return await self._execute_handler_with_timeout(
                    agent.execute_step_directly(
                        context,
                        offload_sync=self._policy.offload_sync_handlers,
                    ),
                    skill_name=definition.name,
                    skill_version=definition.version,
                    timeout_seconds=definition.handler_timeout_seconds,
                )
            raise ValueError(
                f"unsupported workflow step agent mode: {context.step.agent_mode!r}"
            )

    @staticmethod
    def _attach_completed_agent_context(
        error: Exception,
        *,
        decision: object,
        messages: tuple[WorkflowAgentMessage, ...],
    ) -> None:
        """将 Handler 开始前已经完成的 Agent 审计上下文附在原异常上。

        Engine 已用 ``error.usage`` 作为失败路径的窄计量协议。这里不包装异常，是为了
        让 ``SkillExecutionTimeoutError`` 和领域 Handler 的具体错误类型保持不变；只
        增加已验证的 decision/messages 和 ``ExecutionUsage`` 属性。Engine 随后会把
        decision/messages 写入失败步骤的正常审计历史；否则 Handler 抛错会让已经发生
        的模型决定看似从未存在。若 Handler 自己也通过异常报告了用量，两部分会合并，
        且默认全零未报告值不会污染真实 Provider 的 reported 标记。
        """

        setattr(error, "workflow_agent_decision", decision)
        setattr(error, "workflow_agent_messages", messages)
        usages = [
            message.usage for message in messages if message.role == "assistant"
        ]
        existing = getattr(error, "usage", None)
        if isinstance(existing, ExecutionUsage) and (
            existing.input_tokens != 0
            or existing.output_tokens != 0
            or existing.total_tokens != 0
            or existing.cost != 0
            or existing.tokens_reported
            or existing.cost_reported
        ):
            usages.append(existing)
        if not usages:
            return
        setattr(error, "usage", sum_execution_usages(usages))

    @staticmethod
    async def _execute_handler_with_timeout(
        execution: Awaitable[WorkflowStepExecution],
        *,
        skill_name: str,
        skill_version: str,
        timeout_seconds: float,
    ) -> WorkflowStepExecution:
        """只为已经开始的 Handler 阶段应用 ``handler_timeout_seconds``。

        ``execution`` 是 ``WorkflowAgent.execute_prepared_step()`` 或
        ``WorkflowAgent.execute_step_directly()`` 返回的 awaitable。辅助方法集中处理
        `asyncio.Timeout.expired()` 判断，使 Provider/Handler 自己抛出的
        ``TimeoutError`` 保留原始语义；只有本地预算确实到期才转换为
        ``SkillExecutionTimeoutError``。如果每个分支各写一份捕获逻辑，后续新增节点模式
        很容易把业务 TimeoutError 再次错误归类。
        """

        handler_timeout = asyncio.timeout(timeout_seconds)
        try:
            async with handler_timeout:
                # `Awaitable[WorkflowStepExecution]` 允许默认 WorkflowAgent 和自定义
                # awaitable 采用同一边界，不把执行器绑定到具体 Coroutine 实现。
                return await execution
        except TimeoutError as exc:
            if not handler_timeout.expired():
                raise
            raise SkillExecutionTimeoutError(
                f"handler for skill {skill_name}@{skill_version} exceeded its "
                f"{timeout_seconds:g}s timeout"
            ) from exc
