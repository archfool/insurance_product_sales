"""受控 Router 的 Rule、建议、选择与目标投影。"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from business_platform.workflows.control import TaskStateController
from business_platform.workflows.errors import WorkflowStateError
from business_platform.workflows.memory import TaskMemoryContext
from business_platform.workflows.models import (
    RouterCandidate,
    RouterDecision,
    RouterDecisionSource,
    RouterRuleContext,
    RouterSelectionRequest,
    RouterSuggestion,
    StepStatus,
    TaskInstance,
    WorkflowStep,
    WorkflowStepKind,
    utc_now,
)
from business_platform.workflows.registry import RouterRuleRegistry


class RouterCoordinator:
    """在声明白名单内解析 Rule、LLM 建议与用户最终选择。"""

    def __init__(
        self,
        *,
        routers: RouterRuleRegistry,
        control: TaskStateController,
    ) -> None:
        self._routers = routers
        self._control = control

    @staticmethod
    def router_skill_step(
        step: WorkflowStep, candidate: RouterCandidate
    ) -> WorkflowStep:
        """把选中的 Router Skill 投影为仅供 Handler 调用的普通步骤快照。"""

        assert candidate.skill is not None
        return WorkflowStep(
            id=step.id,
            kind=WorkflowStepKind.SKILL,
            skill=candidate.skill,
            skill_version=candidate.skill_version,
            depends_on=step.depends_on,
            description=step.description,
        )

    @staticmethod
    def router_subworkflow_step(
        step: WorkflowStep, candidate: RouterCandidate
    ) -> WorkflowStep:
        """将选中的 Router child 目标投影为受控 ``SUBWORKFLOW`` 步骤快照。

        Router 原始节点本身没有 ``subworkflow`` 属性，但 child handoff 也必须经过
        ``WorkflowAgent.prepare_subworkflow``。这个仅存在于当前执行波次的投影保留原
        Router 的稳定步骤 ID 与依赖，从而让 Agent、任务树和审计仍归属同一个节点。
        """

        assert candidate.subworkflow is not None
        return WorkflowStep(
            id=step.id,
            kind=WorkflowStepKind.SUBWORKFLOW,
            subworkflow=candidate.subworkflow,
            depends_on=step.depends_on,
            description=step.description,
        )

    @staticmethod
    def candidate_by_id(
        candidates: tuple[RouterCandidate, ...], candidate_id: str
    ) -> RouterCandidate | None:
        """从声明的候选白名单中按稳定 ID 查找目标。"""

        return next(
            (candidate for candidate in candidates if candidate.id == candidate_id),
            None,
        )

    async def resolve(
        self,
        task: TaskInstance,
        step: WorkflowStep,
        *,
        suggestion: RouterSuggestion | None,
        memory_context: TaskMemoryContext | None,
        business_input_data: dict[str, Any],
    ) -> RouterCandidate | None:
        """运行 Rule、校验 LLM 建议，并决定自动执行或等待用户选择。

        ``memory_context`` 由 ``WorkflowEngine`` 根据根任务解析，而不是由调用方放进
        ``input_data``。Rule 得到的是深拷贝，只能用于确定性筛选；它不能借此修改正式
        记忆，也不能让 child 任务持久化第二份相同快照。
        """

        assert step.router is not None
        router = step.router
        state = task.steps[step.id]
        allowed = router.candidates
        rule_reason = ""
        # `RouterDefinition.prompt` 是定义期稳定的默认文案；领域 Rule 可以在看到受检
        # `dependency_outputs` 后通过 `RouterRuleResult.selection_prompt` 为本次交互
        # 提供动态展示内容。这里只替换展示 prompt，不从文本解析候选或改变白名单；
        # 如果没有这个分工，通用 Router 要么无法展示运行期产物，要么只能依赖 LLM
        # 自由 reason，失去确定性。
        selection_prompt = router.prompt
        recommended_id: str | None = None
        source: RouterDecisionSource | None = None
        if router.rule is not None:
            # Rule 只能读取业务输入。完整 Task 快照仍由 Engine 持有并用于状态写回，
            # 但其中的 ``__workflow_parent__`` 是编排层谱系字段，不属于业务 Rule 的
            # 输入。若把它直接传入，领域 Rule 可能把内部字段当成业务事实，或触发
            # ``extra=forbid`` 的模型校验错误。
            business_task = task.model_copy(deep=True)
            business_task.input_data = deepcopy(business_input_data)
            result = await self._routers.invoke(
                router.rule,
                RouterRuleContext(
                    task=business_task,
                    memory_context=(
                        memory_context.model_copy(deep=True)
                        if memory_context is not None
                        else None
                    ),
                    step=step,
                    input_data=deepcopy(business_input_data),
                    dependency_outputs=self._control.dependency_outputs(task, step),
                    candidates=router.candidates,
                ),
            )
            declared_ids = {candidate.id for candidate in router.candidates}
            allowed_ids = tuple(dict.fromkeys(result.allowed_candidate_ids))
            unknown = set(allowed_ids) - declared_ids
            if unknown:
                raise WorkflowStateError(
                    f"router rule {router.rule} returned undeclared candidates for "
                    f"{step.id}: {sorted(unknown)}"
                )
            if not allowed_ids:
                raise WorkflowStateError(
                    f"router rule {router.rule} allowed no candidates for {step.id}"
                )
            if (
                result.recommended_candidate_id is not None
                and result.recommended_candidate_id not in allowed_ids
            ):
                raise WorkflowStateError(
                    f"router rule {router.rule} recommended a disallowed candidate "
                    f"for {step.id}"
                )
            allowed = tuple(
                candidate
                for candidate in router.candidates
                if candidate.id in allowed_ids
            )
            recommended_id = result.recommended_candidate_id
            rule_reason = result.reason
            if result.selection_prompt is not None:
                selection_prompt = result.selection_prompt
            if recommended_id is not None:
                source = RouterDecisionSource.RULE

        llm_candidate_id = suggestion.candidate_id if suggestion is not None else None
        llm_reason = suggestion.reason if suggestion is not None else ""
        llm_model_name = suggestion.model_name if suggestion is not None else None
        llm_prompt_version = (
            suggestion.prompt_version if suggestion is not None else None
        )
        llm_accepted = False
        suggestion_reason = ""
        if (
            suggestion is not None
            and self.candidate_by_id(allowed, suggestion.candidate_id) is not None
        ):
            recommended_id = suggestion.candidate_id
            suggestion_reason = suggestion.reason
            source = RouterDecisionSource.LLM
            llm_accepted = True

        decision = RouterDecision(
            allowed_candidates=allowed,
            rule_name=router.rule,
            rule_reason=rule_reason,
            llm_candidate_id=llm_candidate_id,
            llm_reason=llm_reason,
            llm_model_name=llm_model_name,
            llm_prompt_version=llm_prompt_version,
            llm_accepted=llm_accepted,
            suggested_candidate_id=recommended_id,
            suggestion_reason=suggestion_reason,
        )
        selected: RouterCandidate | None = None
        if not router.require_confirmation:
            if recommended_id is not None:
                selected = self.candidate_by_id(allowed, recommended_id)
            elif len(allowed) == 1:
                selected = allowed[0]
                source = RouterDecisionSource.AUTO
        if selected is None:
            state.router_decision = decision
            state.selection_request = RouterSelectionRequest(
                prompt=selection_prompt,
                candidates=allowed,
                recommended_candidate_id=recommended_id,
                reason=suggestion_reason or rule_reason,
            )
            state.status = StepStatus.WAITING_SELECTION
            self._control.replace_step_interactions(task, step.id)
            state.updated_at = utc_now()
            return None

        state.router_decision = decision.model_copy(
            update={
                "selected_candidate_id": selected.id,
                "selected_candidate": selected,
                "selection_source": source,
            }
        )
        state.selection_request = None
        self._control.cancel_step_interactions(
            task, state, reason="router selected automatically"
        )
        return selected

    def apply_selections(self, task: TaskInstance, selections: dict[str, str]) -> None:
        """消费等待中的 Router 选择，并恢复步骤为 PENDING。"""

        for step_id, candidate_id in selections.items():
            state = task.steps.get(step_id)
            if state is None or state.status is not StepStatus.WAITING_SELECTION:
                raise WorkflowStateError(
                    f"step is not awaiting router selection: {step_id}"
                )
            if state.router_decision is None:
                raise WorkflowStateError(
                    f"router decision is unavailable for step: {step_id}"
                )
            candidate = self.candidate_by_id(
                state.router_decision.allowed_candidates, candidate_id
            )
            if candidate is None:
                raise WorkflowStateError(
                    f"router candidate is not allowed for step {step_id}: {candidate_id}"
                )
            state.router_decision = state.router_decision.model_copy(
                update={
                    "selected_candidate_id": candidate.id,
                    "selected_candidate": candidate,
                    "selection_source": RouterDecisionSource.USER,
                }
            )
            state.selection_request = None
            state.status = StepStatus.PENDING
            state.updated_at = utc_now()
