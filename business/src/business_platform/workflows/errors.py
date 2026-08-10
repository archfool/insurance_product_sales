"""工作流运行时跨模块共享的异常类型。

异常类型集中在此处，能让领域服务、HTTP 路由、Agent Tool 和执行器以一致方式区分
“调用请求与当前任务状态不兼容”与底层基础设施故障。模块不包含持久化或状态迁移
逻辑，避免各层因导入具体实现而产生循环依赖。
"""

from typing import Any


class WorkflowStateError(RuntimeError):
    """调用方请求了与当前持久化状态不兼容的状态迁移时抛出。

    典型情形包括推进终态任务、恢复非暂停任务、回答已解决的交互，或选择不在 Router
    白名单中的候选。上层应将它映射为可预期的冲突或校验错误，而不把它误报为系统
    内部异常。
    """


class WorkflowAgentProtocolError(ValueError):
    """LLM 没有按当前 ``WorkflowStep`` 的唯一 Tool 协议返回有效决定时抛出。

    该异常专门描述模型响应层面的可修复错误，例如零 Tool Call、无效 Tool Call、越界
    Tool 名、错误 Action 或不符合 ``SkillDefinition.input_model`` 的 arguments。它与
    ``WorkflowStateError`` 不同：前者发生在 Handler 执行前，可以安全进行有限次数的
    模型修复重试；后者表示持久化任务状态与调用请求冲突，不能通过重新询问模型解决。

    如果没有独立异常类型，执行器只能把模型格式错误、用户交互冲突和 Handler 业务异常
    都归为普通 ``ValueError``，既无法采用正确重试策略，也无法向日志和客户端说明真实
    失败边界。

    ``usage`` 只在模型已经返回过响应、但全部响应都未通过 Tool 协议时携带累计
    ``ExecutionUsage``。本模块不导入 ``models.py``，避免异常层反向形成循环依赖；
    ``WorkflowEngine`` 会在使用前再次检查对象类型。没有响应的本地校验错误保持为
    ``None``。
    """

    def __init__(self, message: str, *, usage: Any | None = None) -> None:
        super().__init__(message)
        self.usage = usage


class WorkflowAgentPreparationTimeoutError(TimeoutError):
    """``WorkflowAgent`` 在模型准备和 Tool 协议修复总预算内未完成时抛出。

    这个异常是模型阶段与 Handler 阶段之间的类型化边界。它由
    ``WorkflowAgent.prepare_step()`` 在自己的 ``agent_timeout_seconds`` 到期时构造，
    随后由 ``AgentStepExecutor`` 原样交给 ``WorkflowEngine``；实际 Python Handler
    从未开始，因此不得把它降级为 ``SkillExecutionTimeoutError``。如果缺少这个独立
    类型，模型连续返回 malformed Tool JSON 后发生的超时仍会被误报为 Handler 计算慢，
    日志、任务快照和最终用户都无法知道真正的失败阶段。

    ``last_protocol_error`` 保存超时前最近一次已经通过服务端脱敏边界的
    ``WorkflowAgentProtocolError``。``protocol_attempt`` 表示超时时正在等待的尝试，
    ``maximum_protocol_attempts`` 表示本节点允许的总次数；两者配合
    ``consecutive_tool_json_errors``，让日志能够区分“第一次 Provider 调用直接卡住”和
    “前两次 Tool JSON 无效，最后一次修复又被总时限取消”。这些字段不包含 Provider
    原始 arguments，不能被用来自动修补或执行失败 JSON。
    """

    def __init__(
        self,
        message: str,
        *,
        last_protocol_error: WorkflowAgentProtocolError | None,
        protocol_attempt: int,
        maximum_protocol_attempts: int,
        timeout_seconds: float,
        consecutive_tool_json_errors: int,
        usage: Any | None = None,
    ) -> None:
        super().__init__(message)
        self.last_protocol_error = last_protocol_error
        self.protocol_attempt = protocol_attempt
        self.maximum_protocol_attempts = maximum_protocol_attempts
        self.timeout_seconds = timeout_seconds
        self.consecutive_tool_json_errors = consecutive_tool_json_errors
        # 超时前已经完整返回的协议尝试仍然真实消耗模型资源。正在超时的那次调用没有
        # 可验证响应，不能猜测它的数值；Engine 只累计这里保存的已知部分。
        self.usage = usage
