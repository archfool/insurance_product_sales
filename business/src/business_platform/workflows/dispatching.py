"""受控 Dispatch 的 Rule 评估、结果归约、人工选择与单目标投影。

``WorkflowEngine`` 负责调度和持久化，``WorkflowAgent`` 负责需要 LLM 时的唯一 Tool
Call，本模块位于两者之间，负责把定义期策略变成确定性的运行结果。它先按
``DispatchSelector`` 得到合法候选集合：使用 Rule 时通过 ``DispatchRuleRegistry``
执行硬过滤，不使用 Rule 时沿用声明白名单；随后把可选的 ``DispatchLlmDecision`` 与
Rule 推荐归约为唯一结论或歧义，最后应用 ``DispatchConfirmation``。

如果没有 ``DispatchCoordinator``，这些规则只能散落在 Engine 的并发调度分支中：Rule
可能在 LLM 之后才运行，模型会看到被禁止的候选；人工选择也可能被错误地当成模型协议失败
的后备方案。本模块通过窄接口保证 Dispatch 始终只选择一个已声明目标，不创建任意跳转，
也不实现并行派发或结果 Join。
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from business_platform.workflows.control import TaskStateController
from business_platform.workflows.errors import WorkflowStateError
from business_platform.workflows.memory import TaskMemoryContext
from business_platform.workflows.models import (
    DispatchCandidate,
    DispatchConfirmation,
    DispatchDecision,
    DispatchDecisionSource,
    DispatchLlmDecision,
    DispatchRecommendation,
    DispatchResolutionStatus,
    DispatchRuleContext,
    DispatchSelectionRequest,
    StepAgentMode,
    StepStatus,
    TaskInstance,
    WorkflowStep,
    WorkflowStepKind,
    utc_now,
)
from business_platform.workflows.registry import DispatchRuleRegistry


@dataclass(frozen=True, slots=True)
class DispatchRuleEvaluation:
    """Rule 阶段交给 LLM 和最终归约阶段的只读结果。

    该对象只在一次 ``advance()`` 的内存中存在，不写入任务 JSON。最终需要恢复和审计的
    字段会统一写进 ``DispatchDecision``。把临时结果集中在这里，可以让
    ``WorkflowEngine`` 在 Rule 与 LLM 之间只传递已经校验的合法集合，而不是重新
    读取或猜测 ``DispatchRuleResult``。
    """

    allowed_candidates: tuple[DispatchCandidate, ...]
    rule_name: str | None
    rule_recommended_candidate_id: str | None
    rule_reason: str
    confirmation_prompt: str


class DispatchCoordinator:
    """在声明白名单内完成单目标 Dispatch 的确定性协调。

    ``evaluate_rule()`` 必须先于任何 LLM 调用；``resolve()`` 只接受已经过唯一 Tool
    协议校验的 ``DispatchLlmDecision``。最后选中的 Skill 或 Subworkflow 会被投影为
    使用原 Dispatch Step ID 的临时 ``WorkflowStep``，因此后续 Handler、child task、
    Convergence 和审计仍属于同一个持久化节点。
    """

    def __init__(
        self,
        *,
        dispatches: DispatchRuleRegistry,
        control: TaskStateController,
    ) -> None:
        self._dispatches = dispatches
        self._control = control

    @staticmethod
    def dispatch_skill_step(
        step: WorkflowStep,
        candidate: DispatchCandidate,
    ) -> WorkflowStep:
        """把选中的 Skill 候选投影为本次执行使用的普通步骤。

        Dispatch 候选目前不单独声明 ``agent_mode``，因此沿用既有行为：选中 Skill 后由
        ``WorkflowAgent`` 通过唯一 Tool 准备参数。若错误地把 ``agent_mode=None`` 带入
        Skill，``WorkflowStep`` 的强校验会拒绝这份临时步骤，避免产生没有明确准备策略的
        Handler 调用。
        """

        assert candidate.skill is not None
        return WorkflowStep(
            id=step.id,
            kind=WorkflowStepKind.SKILL,
            skill=candidate.skill,
            skill_version=candidate.skill_version,
            depends_on=step.depends_on,
            description=step.description,
            agent_mode=StepAgentMode.REQUIRED,
            convergence=step.convergence,
        )

    @staticmethod
    def dispatch_subworkflow_step(
        step: WorkflowStep,
        candidate: DispatchCandidate,
    ) -> WorkflowStep:
        """把选中的 child 候选投影为受控 ``SUBWORKFLOW`` 步骤。

        ``agent_mode`` 对 Subworkflow 不适用；完整 ``SubworkflowCallDefinition`` 会原样
        保留，因此被选分支可继续按自己的 ``MAPPER`` 或 ``LLM`` handoff 策略准备 child
        输入。保留原 Step ID 和 ``convergence``，可以确保 Node Loop 重做的是已经选定的
        分支，而不是重新执行 Dispatch。
        """

        assert candidate.subworkflow is not None
        return WorkflowStep(
            id=step.id,
            kind=WorkflowStepKind.SUBWORKFLOW,
            subworkflow=candidate.subworkflow,
            depends_on=step.depends_on,
            description=step.description,
            agent_mode=None,
            convergence=step.convergence,
        )

    @staticmethod
    def candidate_by_id(
        candidates: tuple[DispatchCandidate, ...],
        candidate_id: str,
    ) -> DispatchCandidate | None:
        """从当前合法候选集合中按稳定 ID 查找目标。"""

        return next(
            (candidate for candidate in candidates if candidate.id == candidate_id),
            None,
        )

    async def evaluate_rule(
        self,
        task: TaskInstance,
        step: WorkflowStep,
        *,
        memory_context: TaskMemoryContext | None,
        business_input_data: dict[str, Any],
    ) -> DispatchRuleEvaluation:
        """按 Selector 执行可选 Rule，并返回已经校验的合法候选集合。

        ``selector=LLM`` 直接返回定义期全部候选。使用 Rule 时，本方法只向 Rule 提供
        业务输入投影、依赖输出、记忆快照和声明候选；完整 Task 中的编排保留字段不会进入
        领域 Rule。空集合、重复 ID、未知 ID 或集合外推荐都会在 LLM 调用前失败。
        """

        assert step.dispatch is not None
        definition = step.dispatch
        if not definition.selector.uses_rule:
            return DispatchRuleEvaluation(
                allowed_candidates=definition.candidates,
                rule_name=None,
                rule_recommended_candidate_id=None,
                rule_reason="",
                confirmation_prompt=definition.confirmation_prompt,
            )

        # ``DispatchDefinition`` 已在定义加载期保证使用 Rule 的 Selector 必须配置名称。
        # 这里继续断言，防止未来调用方绕开 Model 构造不完整对象。
        assert definition.rule_name is not None
        business_task = task.model_copy(deep=True)
        business_task.input_data = deepcopy(business_input_data)
        result = await self._dispatches.invoke(
            definition.rule_name,
            DispatchRuleContext(
                task=business_task,
                memory_context=(
                    memory_context.model_copy(deep=True)
                    if memory_context is not None
                    else None
                ),
                step=step,
                input_data=deepcopy(business_input_data),
                dependency_outputs=self._control.dependency_outputs(task, step),
                candidates=definition.candidates,
            ),
        )
        declared_ids = {candidate.id for candidate in definition.candidates}
        allowed_ids = result.allowed_candidate_ids
        unknown = set(allowed_ids) - declared_ids
        if unknown:
            raise WorkflowStateError(
                f"dispatch rule {definition.rule_name} returned undeclared "
                f"candidates for {step.id}: {sorted(unknown)}"
            )
        # ``DispatchRuleResult`` 自己会拒绝空集合和重复 ID；这里保留显式防线，让本模块
        # 即使将来接受其它 Rule Adapter，也不会把不完整白名单传给 LLM。
        if not allowed_ids:
            raise WorkflowStateError(
                f"dispatch rule {definition.rule_name} allowed no candidates "
                f"for {step.id}"
            )
        if len(allowed_ids) != len(set(allowed_ids)):
            raise WorkflowStateError(
                f"dispatch rule {definition.rule_name} returned duplicate "
                f"candidates for {step.id}"
            )
        if (
            result.recommended_candidate_id is not None
            and result.recommended_candidate_id not in allowed_ids
        ):
            raise WorkflowStateError(
                f"dispatch rule {definition.rule_name} recommended a disallowed "
                f"candidate for {step.id}"
            )
        allowed_candidates = tuple(
            candidate
            for candidate in definition.candidates
            if candidate.id in set(allowed_ids)
        )
        return DispatchRuleEvaluation(
            allowed_candidates=allowed_candidates,
            rule_name=definition.rule_name,
            rule_recommended_candidate_id=result.recommended_candidate_id,
            rule_reason=result.reason,
            confirmation_prompt=(
                result.confirmation_prompt or definition.confirmation_prompt
            ),
        )

    def resolve(
        self,
        task: TaskInstance,
        step: WorkflowStep,
        *,
        rule_evaluation: DispatchRuleEvaluation,
        llm_decision: DispatchLlmDecision | None,
    ) -> DispatchCandidate | None:
        """归约 Rule/LLM 信号，并应用人工确认策略。

        返回候选表示可以立即派发；返回 ``None`` 表示已经创建
        ``WAITING_SELECTION``。`confirmation=NEVER` 遇到歧义时会先把
        ``DispatchDecision`` 写入当前 Task 快照，再抛出 ``WorkflowStateError``，让 Engine
        按统一失败链持久化原因，而不是任意选择第一个候选。
        """

        assert step.dispatch is not None
        definition = step.dispatch
        state = task.steps[step.id]
        allowed = rule_evaluation.allowed_candidates

        if definition.selector.uses_llm and llm_decision is None:
            raise WorkflowStateError(
                f"dispatch selector {definition.selector.value} requires an LLM "
                f"decision for {step.id}"
            )
        if not definition.selector.uses_llm and llm_decision is not None:
            raise WorkflowStateError(
                f"rule-only dispatch must not receive an LLM decision for {step.id}"
            )
        if (
            llm_decision is not None
            and self.candidate_by_id(allowed, llm_decision.candidate_id) is None
        ):
            # Tool Schema 已把候选收窄为 allowed，但服务端仍要复核，不能把 Provider
            # Schema 遵循当成权限边界。
            raise WorkflowStateError(
                f"dispatch LLM selected a disallowed candidate for {step.id}: "
                f"{llm_decision.candidate_id}"
            )

        (
            resolution_status,
            resolved_candidate_id,
            resolution_source,
            resolution_reason,
        ) = self._resolve_selector_signals(
            allowed=allowed,
            rule_recommended_candidate_id=(
                rule_evaluation.rule_recommended_candidate_id
            ),
            rule_reason=rule_evaluation.rule_reason,
            llm_decision=llm_decision,
        )
        decision = DispatchDecision(
            selector=definition.selector,
            confirmation=definition.confirmation,
            allowed_candidates=allowed,
            rule_name=rule_evaluation.rule_name,
            rule_reason=rule_evaluation.rule_reason,
            rule_recommended_candidate_id=(
                rule_evaluation.rule_recommended_candidate_id
            ),
            llm_candidate_id=(
                llm_decision.candidate_id if llm_decision is not None else None
            ),
            llm_reason=(
                llm_decision.decision_reason if llm_decision is not None else ""
            ),
            llm_model_name=(
                llm_decision.model_name if llm_decision is not None else None
            ),
            llm_prompt_version=(
                llm_decision.prompt_version if llm_decision is not None else None
            ),
            resolution_status=resolution_status,
            resolved_candidate_id=resolved_candidate_id,
            resolution_source=resolution_source,
            resolution_reason=resolution_reason,
        )
        state.dispatch_decision = decision

        must_wait = definition.confirmation is DispatchConfirmation.ALWAYS or (
            definition.confirmation is DispatchConfirmation.WHEN_AMBIGUOUS
            and resolution_status is DispatchResolutionStatus.AMBIGUOUS
        )
        if must_wait:
            state.selection_request = DispatchSelectionRequest(
                prompt=rule_evaluation.confirmation_prompt,
                candidates=allowed,
                recommended_candidate_id=resolved_candidate_id,
                recommendations=self._recommendations(
                    rule_recommended_candidate_id=(
                        rule_evaluation.rule_recommended_candidate_id
                    ),
                    rule_reason=rule_evaluation.rule_reason,
                    llm_decision=llm_decision,
                ),
                reason=resolution_reason,
            )
            state.status = StepStatus.WAITING_SELECTION
            self._control.replace_step_interactions(task, step.id)
            state.updated_at = utc_now()
            return None

        if resolution_status is DispatchResolutionStatus.AMBIGUOUS:
            # 只有 NEVER 会到达这里；WHEN_AMBIGUOUS 和 ALWAYS 已在上面转成人工选择。
            raise WorkflowStateError(
                f"dispatch {step.id} is ambiguous while confirmation is never: "
                f"{resolution_reason}"
            )

        assert resolved_candidate_id is not None
        assert resolution_source is not None
        selected = self.candidate_by_id(allowed, resolved_candidate_id)
        assert selected is not None
        state.dispatch_decision = decision.model_copy(
            update={
                "selected_candidate_id": selected.id,
                "selected_candidate": selected,
                "selection_source": resolution_source,
            }
        )
        state.selection_request = None
        self._control.cancel_step_interactions(
            task,
            state,
            reason="dispatch selected automatically",
        )
        return selected

    @staticmethod
    def _resolve_selector_signals(
        *,
        allowed: tuple[DispatchCandidate, ...],
        rule_recommended_candidate_id: str | None,
        rule_reason: str,
        llm_decision: DispatchLlmDecision | None,
    ) -> tuple[
        DispatchResolutionStatus,
        str | None,
        DispatchDecisionSource | None,
        str,
    ]:
        """把确定性 Rule 与 LLM 意见归约为唯一结论或歧义。

        是否存在 LLM 已经由 ``DispatchSelector`` 在 ``resolve()`` 中复核。这里仅处理
        信号组合：没有 LLM 时使用 Rule/单候选；有 LLM 且 Rule 无推荐时使用 LLM；双方
        同意时记为共识，冲突时明确保留歧义。
        """

        if llm_decision is None:
            if rule_recommended_candidate_id is not None:
                return (
                    DispatchResolutionStatus.RESOLVED,
                    rule_recommended_candidate_id,
                    DispatchDecisionSource.RULE,
                    rule_reason or "Rule 已明确推荐一个候选。",
                )
            if len(allowed) == 1:
                return (
                    DispatchResolutionStatus.RESOLVED,
                    allowed[0].id,
                    DispatchDecisionSource.AUTO,
                    rule_reason or "Rule 过滤后只剩一个合法候选。",
                )
            return (
                DispatchResolutionStatus.AMBIGUOUS,
                None,
                None,
                rule_reason or "Rule 保留了多个合法候选，但没有给出唯一推荐。",
            )

        if rule_recommended_candidate_id is None:
            return (
                DispatchResolutionStatus.RESOLVED,
                llm_decision.candidate_id,
                DispatchDecisionSource.LLM,
                llm_decision.decision_reason,
            )
        if rule_recommended_candidate_id == llm_decision.candidate_id:
            return (
                DispatchResolutionStatus.RESOLVED,
                llm_decision.candidate_id,
                DispatchDecisionSource.CONSENSUS,
                llm_decision.decision_reason or rule_reason,
            )
        return (
            DispatchResolutionStatus.AMBIGUOUS,
            None,
            None,
            "Rule 与 LLM 推荐了不同候选，需要用户做最终选择。",
        )

    @staticmethod
    def _recommendations(
        *,
        rule_recommended_candidate_id: str | None,
        rule_reason: str,
        llm_decision: DispatchLlmDecision | None,
    ) -> tuple[DispatchRecommendation, ...]:
        """为人工选择请求构造互不覆盖的结构化推荐。"""

        recommendations: list[DispatchRecommendation] = []
        if rule_recommended_candidate_id is not None:
            recommendations.append(
                DispatchRecommendation(
                    source=DispatchDecisionSource.RULE,
                    candidate_id=rule_recommended_candidate_id,
                    reason=rule_reason,
                )
            )
        if llm_decision is not None:
            recommendations.append(
                DispatchRecommendation(
                    source=DispatchDecisionSource.LLM,
                    candidate_id=llm_decision.candidate_id,
                    reason=llm_decision.decision_reason,
                )
            )
        return tuple(recommendations)

    def apply_selections(self, task: TaskInstance, selections: dict[str, str]) -> None:
        """消费等待中的 Dispatch 单选回答，并把步骤恢复为 ``PENDING``。

        Interaction 层已经验证回答属于当前 Task/Step；这里仍使用持久化
        ``allowed_candidates`` 再次校验 ID。这样即使调用方绕过 UI，也不能选择 Rule 当时
        已经排除的目标。
        """

        for step_id, candidate_id in selections.items():
            state = task.steps.get(step_id)
            if state is None or state.status is not StepStatus.WAITING_SELECTION:
                raise WorkflowStateError(
                    f"step is not awaiting dispatch selection: {step_id}"
                )
            if state.dispatch_decision is None:
                raise WorkflowStateError(
                    f"dispatch decision is unavailable for step: {step_id}"
                )
            candidate = self.candidate_by_id(
                state.dispatch_decision.allowed_candidates,
                candidate_id,
            )
            if candidate is None:
                raise WorkflowStateError(
                    f"dispatch candidate is not allowed for step {step_id}: "
                    f"{candidate_id}"
                )
            state.dispatch_decision = state.dispatch_decision.model_copy(
                update={
                    "selected_candidate_id": candidate.id,
                    "selected_candidate": candidate,
                    "selection_source": DispatchDecisionSource.USER,
                }
            )
            state.selection_request = None
            state.status = StepStatus.PENDING
            state.updated_at = utc_now()
