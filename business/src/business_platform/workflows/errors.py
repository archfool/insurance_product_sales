"""工作流运行时跨模块共享的异常类型。

异常类型集中在此处，能让领域服务、HTTP 路由、Agent Tool 和执行器以一致方式区分
“调用请求与当前任务状态不兼容”与底层基础设施故障。模块不包含持久化或状态迁移
逻辑，避免各层因导入具体实现而产生循环依赖。
"""

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class WorkflowExecutionIssue:
    """Handler 执行后发现的一项可结构化业务问题。

    ``WorkflowExecutionIssue`` 是异常对象内部使用的轻量载体，不负责持久化。它让领域
    Handler 可以把稳定错误码、精确字段路径、实际值和允许值交给 ``WorkflowEngine``，
    随后由 Engine 转成 ``WorkflowFailureIssue`` 写入任务快照。如果没有这一层，领域
    Handler 只能拼接一段 ``ValueError`` 文本，父 Workflow 和 Service Runtime 无法可靠
    区分“未知成员”和“未知保额分配行”，最终只能返回笼统的失败状态。

    所有值都使用字符串，是因为它们已经越过 Handler 的强类型输入边界，只用于错误说明
    和日志检索，不会被重新解释为可执行参数。
    """

    reason_code: str
    path: str
    message: str
    actual_values: tuple[str, ...] = ()
    allowed_values: tuple[str, ...] = ()
    suggestion: str = ""


class WorkflowHandlerExecutionError(RuntimeError):
    """Handler 已开始后形成的明确、不可自动重放的结构化失败。

    该异常与 ``WorkflowAgentProtocolError`` 的时间边界完全不同：后者发生在 Handler
    之前，可以在独立预算内让模型修正 Tool 参数；本异常表示 Handler 已经开始读取可信
    Task、依赖输出和已校验 ``skill_input``。Engine 必须把它记录为执行失败、持久化完整
    ``WorkflowFailure`` 并逐层向上传递，绝不能再次调用模型自动重放 Handler。

    ``issues`` 至少包含一项精确问题。``reason_code`` 是本次失败的顶层稳定分类；当只有
    一项问题时通常与该问题的 ``reason_code`` 相同。
    """

    def __init__(
        self,
        message: str,
        *,
        reason_code: str,
        issues: tuple[WorkflowExecutionIssue, ...],
    ) -> None:
        normalized_code = reason_code.strip()
        if not normalized_code:
            raise ValueError("workflow handler execution reason_code must not be empty")
        if not issues:
            raise ValueError("workflow handler execution error requires issues")
        super().__init__(message)
        self.reason_code = normalized_code
        self.issues = issues


class WorkflowStateError(RuntimeError):
    """调用方请求了与当前持久化状态不兼容的状态迁移时抛出。

    典型情形包括推进终态任务、恢复非暂停任务、回答已解决的交互，或选择不在 Dispatch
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


class WorkflowModelContextProjectionError(RuntimeError):
    """节点模型输入的确定性 projector 在模型调用前失败。

    该异常和 ``WorkflowAgentProtocolError`` 的处理方式不同。后者表示模型已经返回了
    不符合 Tool 协议的内容，可以在 Handler 尚未开始时进行有限修正；本异常表示连本轮
    模型应看到的封闭 ``node_context`` 都没有安全生成，因此没有任何内容可以交给模型
    修复。调用方必须让当前 Workflow Step 进入统一失败路径，不能发送完整
    ``input_data`` 作为回退，也不能调用 Handler。

    ``reason_code`` 使用稳定值区分 projector 执行异常、异步实现、错误返回类型和结果
    Model 校验失败。完整源快照、projector 身份、结果或异常由专用诊断日志保存；任务
    错误只需要保留本异常的有界说明，避免把客户大对象重复写进每一层失败快照。
    """

    def __init__(self, message: str, *, reason_code: str) -> None:
        normalized_code = reason_code.strip()
        if not normalized_code:
            raise ValueError(
                "workflow model context projection reason_code must not be empty"
            )
        super().__init__(message)
        self.reason_code = normalized_code


class SkillOutputProtocolError(ValueError):
    """Handler 返回的 Candidate 没有满足 ``SkillDefinition.output_model``。

    该错误发生在 Handler 已经结束之后，与“模型生成的 Tool 入参不合法”处于完全不同
    的时间边界。调用方必须把它记为 Handler 输出合同故障，不能进入任何模型修正或
    Handler 自动重放；否则 WRITE Skill 可能重复执行已经成功的外部操作。
    """


class WorkflowAgentPreparationTimeoutError(TimeoutError):
    """``WorkflowAgent`` 在模型准备和 Tool 协议修复总预算内未完成时抛出。

    这个异常是模型阶段与 Handler 阶段之间的类型化边界。它由
    ``WorkflowAgent.prepare_step()`` 在自己的 ``agent_timeout_seconds`` 到期时构造，
    随后由 ``AgentStepExecutor`` 原样交给 ``WorkflowEngine``；实际 Python Handler
    从未开始，因此不得把它降级为 ``SkillExecutionTimeoutError``。如果缺少这个独立
    类型，模型连续返回 malformed Tool JSON 后发生的超时仍会被误报为 Handler 计算慢，
    日志、任务快照和最终用户都无法知道真正的失败阶段。

    ``last_protocol_error`` 保存超时前最近一次适合写入任务错误快照的有界
    ``WorkflowAgentProtocolError``。完整模型消息、响应、Tool Schema 和原始
    arguments 保留在专用 JSON 故障日志中，不反复复制到每个 Task 错误快照。
    ``protocol_attempt`` 表示超时时正在等待的尝试，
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
