"""质量循环使用的 Evaluator 执行协议。

本模块位于业务工作流核心层，负责把 Rule、AI、Human、External 和 Composite 五种
Evaluator 统一成同一种返回形状。``WorkflowEngine`` 只需要处理三类结果：得到明确的
``EvaluationOutcome``、等待 ``ReviewRequest``，或等待 ``ExternalEvaluationRequest``。
它不需要知道 Rule 是同步函数还是异步函数，也不需要直接解析模型自由文本。

如果没有这一层，五种 Evaluator 会各自在 Engine 中增加一套分支，Composite 在人工或
外部等待后也无法知道应该从哪个子项继续。``EvaluationDispatch`` 因此还保存
``next_cursor`` 和 ``partial_outcomes``；Engine 将它们写入 ``LoopExecution``，恢复后只
执行尚未完成的子 Evaluator，不会重复调用已经完成的 AI、Rule 或外部系统。

本模块只依赖 LangChain 的 ``BaseChatModel`` 抽象，不导入 DeerFlow/Harness。宿主仍由
``WorkflowModelFactory`` 创建模型，``WorkflowCatalog`` 再把模型交给 ``AIEvaluator``，
从而保持 business 包可以嵌入不同宿主。
"""

from __future__ import annotations

import inspect
import json
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from business_platform.workflows.models import (
    EvaluationContext,
    EvaluationIssue,
    EvaluationOutcome,
    EvaluationVerdict,
    EvaluatorDefinition,
    EvaluatorRef,
    ExecutionUsage,
    ExternalEvaluationRequest,
    ReviewRequest,
)


# 业务 Rule、Human Prompt 和 External Request Builder 都可以使用同步或异步写法。
# Registry 会统一等待 awaitable；这些 callable 只接收已经由 Engine 构造的可信上下文，
# 不能自行选择 Loop、Candidate revision 或要重做的 Workflow 区域。
RuleEvaluatorHandler = Callable[
    [EvaluationContext], Awaitable[EvaluationOutcome] | EvaluationOutcome
]
HumanPromptBuilder = Callable[
    [EvaluationContext], Awaitable[ReviewRequest] | ReviewRequest
]
ExternalRequestBuilder = Callable[
    [EvaluationContext],
    Awaitable[ExternalEvaluationRequest] | ExternalEvaluationRequest,
]


class AIEvaluatorProtocolError(ValueError):
    """AI 多次返回无效结构化结果后的类型化错误。

    ``usage`` 保存本次协议窗口内所有已经取得响应的模型调用用量。Engine 捕获本异常后，
    即使按照 ``on_evaluator_error`` 转人工或结束失败，也必须先把这部分用量计入局部和根
    Loop 预算。如果只抛普通 ``ValueError``，失败响应已经实际消耗的 token 会从预算中
    消失，持续返回错误 Tool 参数的模型就可能绕过总上限。
    """

    def __init__(self, message: str, *, usage: ExecutionUsage) -> None:
        super().__init__(message)
        self.usage = usage


class AIEvaluatorInvocationError(RuntimeError):
    """AI 协议修复期间 Provider 调用失败，且此前已有可计量响应。

    第一次 Provider 调用直接失败时没有可信响应 metadata，调用方只能处理原始异常；
    如果前一轮无效 Tool 响应已经完整返回、下一次修复调用才失败，前一轮 token/cost
    仍必须进入预算。本异常只携带这些已经确认的 ``usage``，不猜测失败中调用的消耗。
    若没有这一类型，模型可以先返回无效结构、再在修复请求中失败，使已发生用量从
    ``LoopBudgetState`` 消失。
    """

    def __init__(self, message: str, *, usage: ExecutionUsage) -> None:
        super().__init__(message)
        self.usage = usage


class CompositeEvaluatorExecutionError(RuntimeError):
    """Composite 后续子项失败时保留此前已经完成的子结果。

    ``EvaluatorRegistry`` 可能在同一次调用中先成功执行 Rule/AI，再在后续 Human
    Prompt、External Request Builder 或其它 Evaluator 上抛错。普通异常只能保留最后
    的失败，前面已完成子项的用量和审计游标都会丢失。本类型把 ``partial_outcomes``
    连同原始 ``cause`` 交给 Engine；Engine 先计量新增子结果，再按
    ``on_evaluator_error`` 处理真正错误，不会把异常误当成 Candidate 的质量结论。
    """

    def __init__(
        self,
        message: str,
        *,
        cause: Exception,
        partial_outcomes: tuple[EvaluationOutcome, ...],
    ) -> None:
        super().__init__(message)
        self.cause = cause
        self.partial_outcomes = partial_outcomes


def composite_component_evaluation_id(root_evaluation_id: str, index: int) -> str:
    """根据 Composite 根评价 ID 和零起始子项序号生成稳定 ID。

    同一个 Composite 可能依次等待多个 ExternalEvaluator。若所有子项复用根
    ``evaluation_id``，它们在同一 ``candidate_revision`` 下会拥有相同回调围栏，第一项
    的迟到重复回调可能撞上第二项。派生 ID 让每个子项都拥有独立围栏；纯字符串拼接又能
    让 Engine 在恢复时只凭根 ID 和持久化 cursor 重建相同值，无需额外保存随机数。

    ``index`` 使用与 ``EvaluatorDefinition.evaluators``、``evaluator_cursor`` 相同的零
    起始序号。最终 Composite ``EvaluationOutcome`` 仍使用根 ID，子结果则保存各自派生
    ID。
    """

    if not root_evaluation_id:
        raise ValueError("root evaluation_id must not be empty")
    if index < 0:
        raise ValueError("composite component index must not be negative")
    return f"{root_evaluation_id}:component:{index}"


@dataclass(frozen=True, slots=True)
class EvaluationDispatch:
    """一次 Evaluator 调用交给 ``WorkflowEngine`` 的互斥结果。

    ``outcome``、``review_request`` 和 ``external_request`` 必须恰好出现一个。把三者放在
    同一对象中，是为了让 Engine 使用一条可恢复的提交路径；严格互斥则避免“既接受又
    等待人工”这类含糊状态。

    ``next_cursor`` 表示 Composite 恢复后应执行的下一个子项序号；
    ``partial_outcomes`` 是已经完成的子结果。普通 Evaluator 的这两个字段保持初始值。
    当当前子项进入 Human/External 等待时，Engine 会先持久化这里的值；回答到达后，
    Engine 把回答转换成 ``EvaluationOutcome`` 并追加到 ``partial_outcomes``，再从
    ``next_cursor`` 继续执行 Composite。
    """

    outcome: EvaluationOutcome | None = None
    review_request: ReviewRequest | None = None
    external_request: ExternalEvaluationRequest | None = None
    next_cursor: int = 0
    partial_outcomes: tuple[EvaluationOutcome, ...] = ()

    def __post_init__(self) -> None:
        branches = (
            self.outcome is not None,
            self.review_request is not None,
            self.external_request is not None,
        )
        if sum(branches) != 1:
            raise ValueError(
                "evaluation dispatch requires exactly one outcome, review request, "
                "or external request"
            )
        if self.next_cursor < 0:
            raise ValueError("evaluation dispatch next_cursor must not be negative")


class _AIEvaluationToolResult(BaseModel):
    """AI 唯一可提交的结构化评价参数。

    该 Model 刻意不包含 ``evaluation_id``、Evaluator 身份、模型名称、Prompt 版本和
    usage。这些都是服务端已经知道的审计事实，不能让模型自行填写。``AIEvaluator`` 在
    Tool 参数通过校验后再把可信字段写进 ``EvaluationOutcome``。如果直接把完整
    ``EvaluationOutcome`` 暴露成 Tool，模型就可能伪造来源或把旧 Candidate 的结论冒充
    成当前结果。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    candidate_revision: int = Field(ge=1)
    verdict: EvaluationVerdict
    reason: str = Field(min_length=1)
    instructions: str = ""
    issues: tuple[EvaluationIssue, ...] = ()
    scores: dict[str, float] = Field(default_factory=dict)
    confidence: float | None = Field(default=None, ge=0, le=1)
    progress_signature: str | None = None

    @model_validator(mode="after")
    def validate_iteration_guidance(self) -> _AIEvaluationToolResult:
        """要求 AI 在提出下一轮时给出可以真正执行的修改依据。"""

        if (
            self.verdict is EvaluationVerdict.ITERATE
            and not self.instructions.strip()
            and not self.issues
        ):
            raise ValueError("iterate evaluation requires instructions or issues")
        return self


class AIEvaluator:
    """使用一个受限结构化 Tool 执行 AI 质量评价。

    ``AIEvaluator`` 只把当前 Candidate、明确输入、依赖输出和上一轮反馈交给模型。模型
    每次响应必须且只能调用当前评价 Tool；普通文本、零个或多个 Tool Call、错误 Tool
    名称、无效参数和过期 ``candidate_revision`` 都会失败。AI 可以直接返回 ``ACCEPT``，
    但它不能调用 Producer Skill，也不能修改 Loop 状态。

    ``max_protocol_attempts`` 只允许模型修复结构化协议，不会重新执行 Producer，也不
    属于 Handler 技术重试。每次协议尝试仍使用同一个 Tool；已经产生的模型 token 会被
    合并进最终 ``ExecutionUsage``，避免修复调用从根预算中消失。
    """

    def __init__(
        self,
        *,
        definition: EvaluatorDefinition,
        model: BaseChatModel,
    ) -> None:
        self._definition = definition
        self._model = model

    async def evaluate(self, context: EvaluationContext) -> EvaluationOutcome:
        """调用 AI，并将唯一合法 Tool 参数转换成可信 ``EvaluationOutcome``。"""

        tool_name = self._tool_name()
        bound_model = self._model.bind_tools(
            [self._tool_schema(tool_name)],
            tool_choice=tool_name,
            parallel_tool_calls=False,
        )
        base_messages = [
            SystemMessage(content=self._system_prompt()),
            HumanMessage(content=_canonical_json(self._request_payload(context))),
        ]
        attempt_messages = list(base_messages)
        usages: list[ExecutionUsage] = []
        last_error: Exception | None = None
        for protocol_attempt in range(1, self._definition.max_protocol_attempts + 1):
            try:
                response = await bound_model.ainvoke(attempt_messages)
            except Exception as exc:
                if not usages:
                    # 没有任何完整响应时不存在可验证的用量，保留 Provider 原始异常。
                    raise
                raise AIEvaluatorInvocationError(
                    (
                        f"ai evaluator {self._definition.name}@"
                        f"{self._definition.version} provider invocation failed during "
                        f"protocol attempt {protocol_attempt}: {type(exc).__name__}"
                    ),
                    usage=sum_execution_usages(usages),
                ) from exc
            usages.append(execution_usage_from_ai_message(response))
            try:
                decision = self._decision_from_response(
                    response=response,
                    expected_tool_name=tool_name,
                    candidate_revision=context.candidate_revision,
                )
            except (TypeError, ValueError, ValidationError) as exc:
                last_error = exc
                if protocol_attempt >= self._definition.max_protocol_attempts:
                    break
                # 修复消息只说明服务端拒绝的协议原因，不回放 Provider 的原始 arguments，
                # 避免把可能包含完整 Candidate 的无效响应再次复制进模型上下文。
                attempt_messages = [
                    *base_messages,
                    HumanMessage(
                        content=(
                            "上一条响应没有通过结构化评价协议。请仍然只调用指定 Tool，"
                            f"并修正以下问题：{type(exc).__name__}: {exc}"
                        )
                    ),
                ]
                continue
            return EvaluationOutcome(
                evaluation_id=context.evaluation_id,
                evaluator=self._definition.ref,
                verdict=decision.verdict,
                reason=decision.reason,
                instructions=decision.instructions,
                issues=decision.issues,
                scores=decision.scores,
                confidence=decision.confidence,
                progress_signature=decision.progress_signature,
                candidate_revision=context.candidate_revision,
                model_name=self._definition.model_name,
                prompt_version=self._definition.prompt_version,
                usage=sum_execution_usages(usages),
            )
        assert last_error is not None
        raise AIEvaluatorProtocolError(
            (
                f"ai evaluator {self._definition.name}@{self._definition.version} "
                "failed structured protocol after "
                f"{self._definition.max_protocol_attempts} attempt(s): {last_error}"
            ),
            usage=sum_execution_usages(usages),
        ) from last_error

    def _system_prompt(self) -> str:
        """组合业务评价标准和不可越过的通用协议边界。"""

        assert self._definition.system_prompt is not None
        return "\n\n".join(
            (
                self._definition.system_prompt.strip(),
                (
                    "你只负责评价本次提供的 Candidate。必须且只能调用指定的一个评价 "
                    "Tool；不得输出普通文本，不得改变 candidate_revision，不得选择工作流"
                    "跳转目标，也不得调用 Producer 或其它工具。可以直接返回 accept；若"
                    "返回 iterate，必须给出 instructions 或至少一项 issues。"
                ),
            )
        )

    def _request_payload(self, context: EvaluationContext) -> dict[str, Any]:
        """生成 AI 本轮唯一权威的 Candidate 快照。"""

        return {
            "evaluation_id": context.evaluation_id,
            "evaluator": self._definition.ref.model_dump(mode="json"),
            "task_id": context.task.id,
            "loop_id": context.loop.loop_id,
            "scope": context.loop.scope.value,
            "step_id": context.step.id if context.step is not None else None,
            "iteration_number": context.loop.current_iteration,
            "candidate_revision": context.candidate_revision,
            "candidate": context.candidate,
            "iteration_feedback": (
                context.iteration_feedback.model_dump(mode="json")
                if context.iteration_feedback is not None
                else None
            ),
            "input_data": context.input_data,
            "dependency_outputs": context.dependency_outputs,
        }

    @staticmethod
    def _decision_from_response(
        *,
        response: Any,
        expected_tool_name: str,
        candidate_revision: int,
    ) -> _AIEvaluationToolResult:
        """拒绝自由文本、多 Tool Call 和过期 Candidate，再运行 Pydantic 校验。"""

        if not isinstance(response, AIMessage):
            raise TypeError(
                "ai evaluator model must return AIMessage, got "
                f"{type(response).__name__}"
            )
        invalid_tool_calls = tuple(response.invalid_tool_calls or ())
        if invalid_tool_calls:
            raise ValueError(
                "ai evaluator returned invalid tool calls: "
                f"{len(invalid_tool_calls)}"
            )
        tool_calls = tuple(response.tool_calls or ())
        if len(tool_calls) != 1:
            raise ValueError(
                f"ai evaluator must return exactly one tool call, got {len(tool_calls)}"
            )
        tool_call = tool_calls[0]
        if tool_call.get("name") != expected_tool_name:
            raise ValueError(
                "ai evaluator called an unexpected tool: "
                f"{tool_call.get('name')!r}"
            )
        arguments = tool_call.get("args")
        if not isinstance(arguments, dict):
            raise TypeError("ai evaluator tool arguments must be an object")
        decision = _AIEvaluationToolResult.model_validate(arguments)
        if decision.candidate_revision != candidate_revision:
            raise ValueError(
                "ai evaluator candidate_revision does not match the current candidate"
            )
        return decision

    def _tool_name(self) -> str:
        """把版本化 Evaluator 键转换成 Provider 可接受的稳定 Tool 名称。"""

        name = re.sub(r"[^a-zA-Z0-9_]", "_", self._definition.name)
        version = re.sub(r"[^a-zA-Z0-9_]", "_", self._definition.version)
        return f"workflow_evaluator_{name}_v_{version}"

    def _tool_schema(self, tool_name: str) -> dict[str, Any]:
        """从唯一 Pydantic 契约生成评价 Tool，避免再维护一份手写字段表。"""

        return {
            "type": "function",
            "function": {
                "name": tool_name,
                "description": self._definition.description
                or "提交对当前 Candidate 的结构化质量评价。",
                "parameters": _AIEvaluationToolResult.model_json_schema(),
            },
        }


async def invoke_rule_handler(
    handler: RuleEvaluatorHandler,
    context: EvaluationContext,
) -> EvaluationOutcome:
    """统一调用同步或异步 Rule Handler，并校验它没有评价错误的 Candidate。"""

    value = handler(context)
    if inspect.isawaitable(value):
        value = await value
    if not isinstance(value, EvaluationOutcome):
        raise TypeError(
            "rule evaluator returned "
            f"{type(value).__name__}, expected EvaluationOutcome"
        )
    return value


async def invoke_human_prompt_builder(
    builder: HumanPromptBuilder,
    context: EvaluationContext,
) -> ReviewRequest:
    """调用 Human Prompt Builder，并保证请求绑定当前 Candidate revision。"""

    value = builder(context)
    if inspect.isawaitable(value):
        value = await value
    if not isinstance(value, ReviewRequest):
        raise TypeError(
            "human evaluator prompt builder returned "
            f"{type(value).__name__}, expected ReviewRequest"
        )
    if value.candidate_revision != context.candidate_revision:
        raise ValueError(
            "human evaluator ReviewRequest candidate_revision does not match the "
            "current candidate"
        )
    return value


async def invoke_external_request_builder(
    builder: ExternalRequestBuilder,
    context: EvaluationContext,
) -> ExternalEvaluationRequest:
    """调用 External Request Builder；完整身份围栏由 Registry 再作精确校验。"""

    value = builder(context)
    if inspect.isawaitable(value):
        value = await value
    if not isinstance(value, ExternalEvaluationRequest):
        raise TypeError(
            "external evaluator request builder returned "
            f"{type(value).__name__}, expected ExternalEvaluationRequest"
        )
    return value


def aggregate_composite_outcomes(
    *,
    definition: EvaluatorDefinition,
    context: EvaluationContext,
    outcomes: tuple[EvaluationOutcome, ...],
    usage_kinds: Mapping[tuple[str, str], str],
) -> EvaluationOutcome:
    """按固定优先级聚合 Composite 的全部子结果。

    最终优先级固定为 ``FAIL > ITERATE > NEEDS_HUMAN > ACCEPT``。即使前面的子项已经
    ``ITERATE``，后续子项仍可能发现必须 ``FAIL`` 的问题，所以 Registry 会继续评价；
    一旦出现最高优先级的 ``FAIL`` 才会立即短路，并保存短路前的全部审计明细。

    分数名称增加 Evaluator 前缀，避免两个子项都返回 ``quality`` 时静默覆盖。置信度取
    已报告值中的最低值，表达“所有评价都通过”时最保守的可信程度。
    """

    if not outcomes:
        raise ValueError("composite evaluator requires at least one component outcome")
    ranks = {
        EvaluationVerdict.ACCEPT: 0,
        EvaluationVerdict.NEEDS_HUMAN: 1,
        EvaluationVerdict.ITERATE: 2,
        EvaluationVerdict.FAIL: 3,
    }
    verdict = max(outcomes, key=lambda item: ranks[item.verdict]).verdict
    reasons = [
        f"[{item.evaluator.name}@{item.evaluator.version}] {item.reason}"
        for item in outcomes
    ]
    instruction_parts = [
        f"[{item.evaluator.name}@{item.evaluator.version}] {item.instructions.strip()}"
        for item in outcomes
        if item.instructions.strip()
    ]
    scores: dict[str, float] = {}
    for item in outcomes:
        prefix = f"{item.evaluator.name}@{item.evaluator.version}"
        for name, score in item.scores.items():
            scores[f"{prefix}.{name}"] = score
    confidences = [item.confidence for item in outcomes if item.confidence is not None]
    signatures = [
        item.progress_signature for item in outcomes if item.progress_signature is not None
    ]
    signature = (
        sha256(_canonical_json(signatures).encode("utf-8")).hexdigest()
        if signatures
        else None
    )
    return EvaluationOutcome(
        evaluation_id=context.evaluation_id,
        evaluator=definition.ref,
        verdict=verdict,
        reason="\n".join(reasons),
        instructions="\n".join(instruction_parts),
        issues=tuple(issue for item in outcomes for issue in item.issues),
        scores=scores,
        confidence=min(confidences) if confidences else None,
        progress_signature=signature,
        candidate_revision=context.candidate_revision,
        usage=_sum_composite_usage(outcomes, usage_kinds=usage_kinds),
        component_outcomes=outcomes,
    )


def validate_outcome_identity(
    *,
    outcome: EvaluationOutcome,
    context: EvaluationContext,
    evaluator: EvaluatorRef,
) -> None:
    """检查 Rule 或恢复结果的可信关联字段，拒绝过期或冒名评价。"""

    if outcome.evaluation_id != context.evaluation_id:
        raise ValueError("evaluation outcome evaluation_id does not match the request")
    if outcome.evaluator != evaluator:
        raise ValueError("evaluation outcome evaluator does not match the binding")
    if outcome.candidate_revision != context.candidate_revision:
        raise ValueError(
            "evaluation outcome candidate_revision does not match the current candidate"
        )


def execution_usage_from_ai_message(response: Any) -> ExecutionUsage:
    """读取 LangChain 标准 token metadata；未知用量不会被伪装成已报告的零。"""

    metadata = getattr(response, "usage_metadata", None)
    if not isinstance(metadata, Mapping):
        return ExecutionUsage()
    token_keys = {"input_tokens", "output_tokens", "total_tokens"}
    tokens_reported = bool(token_keys.intersection(metadata))
    input_tokens = _non_negative_int(metadata.get("input_tokens", 0))
    output_tokens = _non_negative_int(metadata.get("output_tokens", 0))
    total_tokens = _non_negative_int(metadata.get("total_tokens", 0))
    total_tokens = max(total_tokens, input_tokens + output_tokens)
    return ExecutionUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        tokens_reported=tokens_reported,
        # LangChain 的通用 AIMessage 没有标准费用字段。不能猜 Provider 单价，因此费用
        # 保持“未报告”；启用 cost 上限的 Engine 会据此明确拒绝未知消耗。
        cost_reported=False,
    )


def sum_execution_usages(usages: Iterable[ExecutionUsage]) -> ExecutionUsage:
    """累计一次 AI 协议的全部模型调用，并保留“是否完整报告”的含义。"""

    collected = tuple(usages)
    if not collected:
        return ExecutionUsage()
    currencies = {usage.currency for usage in collected}
    if len(currencies) != 1:
        raise ValueError("execution usages use different currencies")
    return ExecutionUsage(
        input_tokens=sum(item.input_tokens for item in collected),
        output_tokens=sum(item.output_tokens for item in collected),
        total_tokens=sum(item.total_tokens for item in collected),
        cost=sum((item.cost for item in collected), start=Decimal("0")),
        currency=collected[0].currency,
        tokens_reported=all(item.tokens_reported for item in collected),
        cost_reported=all(item.cost_reported for item in collected),
    )


def _sum_composite_usage(
    outcomes: tuple[EvaluationOutcome, ...],
    *,
    usage_kinds: Mapping[tuple[str, str], str],
) -> ExecutionUsage:
    """加总 Composite 用量；Rule/Human 的零用量视为框架已知。"""

    usages = [item.usage for item in outcomes]
    currencies = {usage.currency for usage in usages}
    if len(currencies) != 1:
        raise ValueError("composite evaluation usages use different currencies")
    token_reporting = []
    cost_reporting = []
    for outcome in outcomes:
        kind = usage_kinds[outcome.evaluator.key]
        # Rule 和 Human 不调用模型或外部计费服务，它们的零值是已知零。Composite 的
        # reported 标记已经由它自己的子项聚合；AI/External 则必须真实报告。
        known_zero = kind in {"rule", "human"}
        token_reporting.append(known_zero or outcome.usage.tokens_reported)
        cost_reporting.append(known_zero or outcome.usage.cost_reported)
    return ExecutionUsage(
        input_tokens=sum(item.input_tokens for item in usages),
        output_tokens=sum(item.output_tokens for item in usages),
        total_tokens=sum(item.total_tokens for item in usages),
        cost=sum((item.cost for item in usages), start=Decimal("0")),
        currency=usages[0].currency,
        tokens_reported=all(token_reporting),
        cost_reported=all(cost_reporting),
    )


def _non_negative_int(value: Any) -> int:
    """严格读取 Provider token 数；布尔值和负数都不是合法用量。"""

    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("model usage token counts must be non-negative integers")
    return value


def _canonical_json(value: Any) -> str:
    """以稳定 JSON 表示构造模型请求和 Composite progress signature。"""

    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


__all__ = [
    "AIEvaluator",
    "AIEvaluatorInvocationError",
    "AIEvaluatorProtocolError",
    "CompositeEvaluatorExecutionError",
    "EvaluationDispatch",
    "ExternalRequestBuilder",
    "HumanPromptBuilder",
    "RuleEvaluatorHandler",
    "aggregate_composite_outcomes",
    "composite_component_evaluation_id",
    "execution_usage_from_ai_message",
    "invoke_external_request_builder",
    "invoke_human_prompt_builder",
    "invoke_rule_handler",
    "sum_execution_usages",
    "validate_outcome_identity",
]
