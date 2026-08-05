"""工作流步骤、交互与任务汇总状态的纯内存控制逻辑。

本模块不读取 Repository、不调用 Handler，也不创建子任务。它只将一个已经载入的
``TaskInstance`` 归约到下一份内存快照；``WorkflowEngine`` 负责外层 CAS 保存和
外部协作者的调度。这使交互协议与状态机规则不再依附于庞大的引擎门面。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from copy import deepcopy
from hashlib import sha256
from typing import Any

from business_platform.workflows.errors import WorkflowStateError
from business_platform.workflows.models import (
    InteractionKind,
    InteractionStatus,
    ReviewDecision,
    RevisionFeedback,
    StepExecution,
    StepStatus,
    TaskDefinition,
    TaskInstance,
    TaskStatus,
    WorkflowInteraction,
    WorkflowInteractionResponse,
    WorkflowRevisionRecord,
    WorkflowStep,
    utc_now,
    workflow_interaction_id,
)


class TaskStateController:
    """封装工作流快照的局部状态迁移和交互生命周期。"""

    @staticmethod
    def merge_input(target: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
        """递归合并输入补丁，并隔离两侧可变值。"""

        merged = deepcopy(target)
        for key, value in patch.items():
            if isinstance(value, dict) and isinstance(merged.get(key), dict):
                merged[key] = TaskStateController.merge_input(merged[key], value)
            else:
                merged[key] = deepcopy(value)
        return merged

    @staticmethod
    def dependency_outputs(
        task: TaskInstance, step: WorkflowStep
    ) -> dict[str, dict[str, Any]]:
        """取得当前步骤直接依赖的隔离输出快照。"""

        return {
            dependency: deepcopy(task.steps[dependency].output)
            for dependency in step.depends_on
        }

    @staticmethod
    def interactions_for_waiting_step(
        task: TaskInstance, step_id: str
    ) -> tuple[WorkflowInteraction, ...]:
        """从一个等待步骤的旧字段构造确定性统一交互记录。"""

        state = task.steps[step_id]
        if state.status is StepStatus.WAITING_INPUT:
            return tuple(
                WorkflowInteraction(
                    id=workflow_interaction_id(
                        task_id=task.id,
                        step_id=step_id,
                        kind=InteractionKind.INPUT,
                        attempt=state.attempts,
                        ordinal=index,
                    ),
                    task_id=task.id,
                    step_id=step_id,
                    kind=InteractionKind.INPUT,
                    input_request=request,
                )
                for index, request in enumerate(state.input_requests)
            )
        if (
            state.status is StepStatus.WAITING_CONFIRMATION
            and state.confirmation_request is not None
        ):
            return (
                WorkflowInteraction(
                    id=workflow_interaction_id(
                        task_id=task.id,
                        step_id=step_id,
                        kind=InteractionKind.CONFIRMATION,
                        attempt=state.attempts,
                    ),
                    task_id=task.id,
                    step_id=step_id,
                    kind=InteractionKind.CONFIRMATION,
                    confirmation_request=state.confirmation_request,
                ),
            )
        if (
            state.status is StepStatus.WAITING_REVIEW
            and state.review_request is not None
        ):
            return (
                WorkflowInteraction(
                    id=workflow_interaction_id(
                        task_id=task.id,
                        step_id=step_id,
                        kind=InteractionKind.REVIEW,
                        attempt=state.attempts,
                    ),
                    task_id=task.id,
                    step_id=step_id,
                    kind=InteractionKind.REVIEW,
                    review_request=state.review_request,
                ),
            )
        if (
            state.status is StepStatus.WAITING_SELECTION
            and state.selection_request is not None
        ):
            return (
                WorkflowInteraction(
                    id=workflow_interaction_id(
                        task_id=task.id,
                        step_id=step_id,
                        kind=InteractionKind.SELECTION,
                        attempt=state.attempts,
                    ),
                    task_id=task.id,
                    step_id=step_id,
                    kind=InteractionKind.SELECTION,
                    selection_request=state.selection_request,
                ),
            )
        return ()

    @classmethod
    def ensure_interaction_records(cls, task: TaskInstance) -> None:
        """把旧专用等待字段镜像为可持久化交互记录。"""

        for step_id, state in task.steps.items():
            generated = cls.interactions_for_waiting_step(task, step_id)
            if not generated:
                continue
            for interaction in generated:
                task.interactions.setdefault(interaction.id, interaction)
            ids = tuple(interaction.id for interaction in generated)
            if state.interaction_ids != ids:
                state.interaction_ids = ids

    @classmethod
    def pending_interactions_for(
        cls, task: TaskInstance
    ) -> tuple[WorkflowInteraction, ...]:
        """读取任务当前可回答交互，并兼容尚未镜像的新字段的历史快照。"""

        if task.status.terminal or task.status is TaskStatus.SUSPENDED:
            return ()
        by_id = dict(task.interactions)
        interactions: list[WorkflowInteraction] = []
        for step_id in task.steps:
            generated = cls.interactions_for_waiting_step(task, step_id)
            for fallback in generated:
                interaction = by_id.get(fallback.id, fallback)
                if interaction.status is InteractionStatus.PENDING:
                    interactions.append(interaction)
        return tuple(sorted(interactions, key=lambda item: (item.created_at, item.id)))

    @staticmethod
    def cancel_step_interactions(
        task: TaskInstance, state: StepExecution, *, reason: str
    ) -> None:
        """取消一个步骤仍待答的交互，不删除其审计记录。"""

        now = utc_now()
        for interaction_id in state.interaction_ids:
            interaction = task.interactions.get(interaction_id)
            if (
                interaction is not None
                and interaction.status is InteractionStatus.PENDING
            ):
                interaction.status = InteractionStatus.CANCELLED
                interaction.resolved_at = now
                interaction.cancellation_reason = reason
        state.interaction_ids = ()

    @classmethod
    def replace_step_interactions(cls, task: TaskInstance, step_id: str) -> None:
        """以步骤当前等待字段替换未解决交互，保留已解决历史。"""

        state = task.steps[step_id]
        cls.cancel_step_interactions(task, state, reason="superseded by a new attempt")
        interactions = cls.interactions_for_waiting_step(task, step_id)
        for interaction in interactions:
            task.interactions[interaction.id] = interaction
        state.interaction_ids = tuple(interaction.id for interaction in interactions)

    @staticmethod
    def interaction_response_fingerprint(
        response: WorkflowInteractionResponse,
    ) -> str:
        """为一个受检交互回答生成跨进程稳定的规范化指纹。

        `WorkflowInteractionResponse` 已保证 `input_patch`、`approved` 和
        `selected_candidate_id` 三者恰有一个非空；这里先用 JSON 模式排除其余 `None`
        字段，再递归排序键并采用固定分隔符编码。这样字典插入顺序不同但语义完全相同的
        回答会得到同一个 SHA-256，而不同确认值、候选或输入事实会得到不同指纹。

        只保存指纹而不复制回答正文，可以让 `WorkflowInteraction` 与 Repository JSON
        快照共同提供持久化幂等判断，同时避免在交互审计记录中额外复制可能敏感的
        `input_patch`。如果直接对 `repr()` 或未排序 JSON 求哈希，同一对象仅因键顺序
        不同就会被误判为冲突。
        """

        payload = response.model_dump(mode="json", exclude_none=True)
        canonical = json.dumps(
            payload,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return sha256(canonical.encode("utf-8")).hexdigest()

    @classmethod
    def is_exact_resolved_replay(
        cls,
        interaction: WorkflowInteraction,
        response: WorkflowInteractionResponse,
    ) -> bool:
        """判断本次回答是否与已经成功消费的回答完全一致。

        该方法同时供 `TaskStateController` 的正常状态归约和 `WorkflowEngine` 的 CAS
        冲突恢复使用，保证进程内顺序重放与并发请求重读最新快照后采用同一套规则。
        没有已保存指纹时不会猜测旧决定；这种记录不满足新幂等协议。
        """

        fingerprint = interaction.resolved_response_fingerprint
        return (
            interaction.status is InteractionStatus.RESOLVED
            and fingerprint is not None
            and fingerprint == cls.interaction_response_fingerprint(response)
        )

    @classmethod
    def resolve_interaction_record(
        cls,
        interaction: WorkflowInteraction,
        response: WorkflowInteractionResponse,
    ) -> None:
        """标记交互已回答并保存回答指纹；具体步骤状态仍由调用方按类别推进。"""

        interaction.status = InteractionStatus.RESOLVED
        interaction.resolved_at = utc_now()
        interaction.resolved_response_fingerprint = (
            cls.interaction_response_fingerprint(response)
        )
        interaction.cancellation_reason = ""

    def apply_interaction_responses(
        self,
        task: TaskInstance,
        responses: dict[str, WorkflowInteractionResponse],
        *,
        definition: TaskDefinition,
        apply_router_selections: Callable[[TaskInstance, dict[str, str]], None],
    ) -> bool:
        """精确消费交互答案，并返回是否至少应用了一项新的状态转换。

        完全相同的 `RESOLVED` 回答属于幂等重放：它不会再次合并输入、完成确认或应用
        Router 选择，也不会被计入新的状态转换。不同回答重用同一个已解决 ID 则是明确
        冲突，必须拒绝。返回值让 `WorkflowEngine` 在全部回答都是重放时直接交还权威
        快照，避免一次无操作请求继续调度 DAG 或制造无意义 revision。
        """

        self.ensure_interaction_records(task)
        applied_new_response = False
        for interaction_id, response in responses.items():
            interaction = task.interactions.get(interaction_id)
            if interaction is None or interaction.task_id != task.id:
                raise WorkflowStateError(
                    f"interaction is unavailable for task {task.id}: {interaction_id}"
                )
            if interaction.status is InteractionStatus.RESOLVED:
                if self.is_exact_resolved_replay(interaction, response):
                    continue
                if interaction.resolved_response_fingerprint is None:
                    raise WorkflowStateError(
                        "resolved interaction has no response fingerprint and cannot "
                        f"be replayed: {interaction_id}"
                    )
                raise WorkflowStateError(
                    f"interaction response conflicts with resolved response: {interaction_id}"
                )
            if interaction.status is not InteractionStatus.PENDING:
                raise WorkflowStateError(
                    f"interaction is not pending: {interaction_id}"
                )
            state = task.steps.get(interaction.step_id)
            if state is None or interaction_id not in state.interaction_ids:
                raise WorkflowStateError(
                    f"interaction does not match an active step: {interaction_id}"
                )

            if interaction.kind is InteractionKind.INPUT:
                if response.input_patch is None:
                    raise WorkflowStateError(
                        f"input interaction requires input_patch: {interaction_id}"
                    )
                task.input_data = self.merge_input(
                    task.input_data, response.input_patch
                )
                self.resolve_interaction_record(interaction, response)
                applied_new_response = True
                unresolved = [
                    item_id
                    for item_id in state.interaction_ids
                    if task.interactions[item_id].status is InteractionStatus.PENDING
                ]
                if not unresolved:
                    state.input_requests = ()
                    state.interaction_ids = ()
                    state.status = StepStatus.PENDING
                    state.updated_at = utc_now()
                continue

            if interaction.kind is InteractionKind.CONFIRMATION:
                if response.approved is None:
                    raise WorkflowStateError(
                        f"confirmation interaction requires approved: {interaction_id}"
                    )
                self.resolve_interaction_record(interaction, response)
                applied_new_response = True
                if response.approved:
                    state.status = StepStatus.COMPLETED
                    task.output_data[interaction.step_id] = deepcopy(state.output)
                else:
                    state.status = StepStatus.FAILED
                    state.error = "user rejected confirmation"
                    task.error = f"step {interaction.step_id} confirmation was rejected"
                state.confirmation_request = None
                state.interaction_ids = ()
                state.updated_at = utc_now()
                continue

            if interaction.kind is InteractionKind.REVIEW:
                review_response = response.review
                if review_response is None:
                    raise WorkflowStateError(
                        f"review interaction requires review: {interaction_id}"
                    )
                review_request = interaction.review_request
                if review_request is None:
                    raise WorkflowStateError(
                        f"review interaction has no request: {interaction_id}"
                    )
                if review_response.reviewed_revision != review_request.reviewed_revision:
                    raise WorkflowStateError(
                        "review response targets a stale candidate revision: "
                        f"{interaction_id}"
                    )

                step_definition = next(
                    (
                        step
                        for step in definition.steps
                        if step.id == interaction.step_id
                    ),
                    None,
                )
                if step_definition is None or step_definition.review_policy is None:
                    raise WorkflowStateError(
                        f"review interaction has no static policy: {interaction_id}"
                    )

                if review_response.decision is ReviewDecision.ACCEPT:
                    # Review accept 与 Confirmation approve 的结果投影相同，但拒绝语义
                    # 完全不同，因此仍保留独立分支和 InteractionKind。
                    self.resolve_interaction_record(interaction, response)
                    applied_new_response = True
                    state.status = StepStatus.COMPLETED
                    task.output_data[interaction.step_id] = deepcopy(state.output)
                    state.review_request = None
                    state.interaction_ids = ()
                    state.updated_at = utc_now()
                    continue

                policy = step_definition.review_policy
                if state.revision_count >= policy.max_revisions:
                    # 第 max_revisions + 1 次 revise 是确定的业务终止条件，不是瞬时
                    # 参数错误。必须解决当前交互并把失败写入任务快照；若只抛异常，
                    # Repository 不会保存任何状态，任务会永久停在一个仍可重复提交
                    # revise 的 WAITING_REVIEW 交互上。
                    self.resolve_interaction_record(interaction, response)
                    applied_new_response = True
                    state.status = StepStatus.FAILED
                    state.review_request = None
                    state.interaction_ids = ()
                    state.error = (
                        f"review revision limit exceeded: {policy.max_revisions}"
                    )
                    state.updated_at = utc_now()
                    task.error = (
                        f"step {interaction.step_id} exceeded its "
                        f"{policy.max_revisions} review revisions"
                    )
                    continue

                # 先把当前交互标记为已解决，再取消同一回退区域中其它仍待答交互。
                # ``resolve_interaction_record`` 保存回答指纹，使网络重试仍可幂等识别。
                self.resolve_interaction_record(interaction, response)
                applied_new_response = True
                state.revision_count += 1
                revision_number = state.revision_count
                target_step_id = policy.revise_to_step_id
                invalidated_step_ids = definition.descendant_step_ids(target_step_id)

                # Feedback 只能回退没有活动执行租约或已物化 child 的步骤。运行中步骤
                # 可能仍提交晚到结果，已有 child 则拥有独立持久化生命周期；直接清空
                # 二者都会制造孤儿状态，所以必须 fail-closed。
                for invalidated_step_id in invalidated_step_ids:
                    invalidated_state = task.steps[invalidated_step_id]
                    if invalidated_state.status is StepStatus.RUNNING:
                        raise WorkflowStateError(
                            "review feedback cannot invalidate a running step: "
                            f"{invalidated_step_id}"
                        )
                    if invalidated_state.child_task_id is not None:
                        raise WorkflowStateError(
                            "review feedback cannot invalidate a materialized child "
                            f"workflow: {invalidated_step_id}"
                        )

                previous_outputs = {
                    invalidated_step_id: deepcopy(
                        task.steps[invalidated_step_id].output
                    )
                    for invalidated_step_id in invalidated_step_ids
                    if task.steps[invalidated_step_id].output
                }
                feedback = RevisionFeedback(
                    source_step_id=interaction.step_id,
                    target_step_id=target_step_id,
                    reviewed_revision=review_response.reviewed_revision,
                    revision_number=revision_number,
                    instructions=review_response.revision_instructions.strip(),
                    previous_output=deepcopy(
                        previous_outputs.get(target_step_id, {})
                    ),
                    source_output=deepcopy(
                        previous_outputs.get(interaction.step_id, {})
                    ),
                )
                task.revision_history = (
                    *task.revision_history,
                    WorkflowRevisionRecord(
                        source_step_id=interaction.step_id,
                        target_step_id=target_step_id,
                        reviewed_revision=review_response.reviewed_revision,
                        revision_number=revision_number,
                        instructions=feedback.instructions,
                        invalidated_step_ids=invalidated_step_ids,
                        previous_outputs=previous_outputs,
                    ),
                )

                now = utc_now()
                for invalidated_step_id in invalidated_step_ids:
                    invalidated_state = task.steps[invalidated_step_id]
                    self.cancel_step_interactions(
                        task,
                        invalidated_state,
                        reason=(
                            f"invalidated by review feedback from "
                            f"{interaction.step_id}"
                        ),
                    )
                    invalidated_state.status = StepStatus.PENDING
                    invalidated_state.output = {}
                    invalidated_state.agent_decision = None
                    invalidated_state.input_requests = ()
                    invalidated_state.confirmation_request = None
                    invalidated_state.review_request = None
                    invalidated_state.router_decision = None
                    invalidated_state.selection_request = None
                    invalidated_state.child_task_id = None
                    invalidated_state.child_task_status = None
                    invalidated_state.error = None
                    invalidated_state.execution_id = None
                    invalidated_state.lease_expires_at = None
                    invalidated_state.last_heartbeat_at = None
                    invalidated_state.attempt_started_at = None
                    invalidated_state.revision_feedback = None
                    invalidated_state.updated_at = now
                    task.output_data.pop(invalidated_step_id, None)

                # 只有回退目标接收本次反馈。其它步骤会通过依赖输出看到重新生成的
                # 上游结果，避免同一修改意见被每个下游节点重复解释。
                task.steps[target_step_id].revision_feedback = feedback
                task.error = None
                continue

            if response.selected_candidate_id is None:
                raise WorkflowStateError(
                    "selection interaction requires selected_candidate_id: "
                    f"{interaction_id}"
                )
            apply_router_selections(
                task, {interaction.step_id: response.selected_candidate_id}
            )
            self.resolve_interaction_record(interaction, response)
            applied_new_response = True
            state.interaction_ids = ()
        return applied_new_response

    @staticmethod
    def ready_steps(
        task: TaskInstance,
        definition: TaskDefinition,
        attempted: set[str],
    ) -> list[WorkflowStep]:
        """按定义顺序找出依赖已满足且尚未尝试的 PENDING 步骤。"""

        ready: list[WorkflowStep] = []
        for step in definition.steps:
            state = task.steps[step.id]
            if step.id in attempted or state.status is not StepStatus.PENDING:
                continue
            if all(
                task.steps[dependency].status
                in {StepStatus.COMPLETED, StepStatus.SKIPPED}
                for dependency in step.depends_on
            ):
                ready.append(step)
        return ready

    @classmethod
    def refresh_summary_status(cls, task: TaskInstance) -> None:
        """根据步骤快照重算任务汇总状态和待交互投影。"""

        states = list(task.steps.values())
        if not states or all(
            state.status in {StepStatus.COMPLETED, StepStatus.SKIPPED}
            for state in states
        ):
            task.status = TaskStatus.COMPLETED
            task.pending_inputs = ()
            task.pending_selections = ()
            task.pending_interactions = ()
            return
        if any(state.status is StepStatus.FAILED for state in states):
            task.status = TaskStatus.FAILED
            task.pending_inputs = ()
            task.pending_selections = ()
            task.pending_interactions = ()
            return
        if any(state.status is StepStatus.RUNNING for state in states):
            task.status = TaskStatus.RUNNING
            task.pending_inputs = ()
            task.pending_selections = ()
            task.pending_interactions = ()
            return
        pending_interactions = cls.pending_interactions_for(task)
        selections = [
            state.selection_request
            for state in states
            if state.status is StepStatus.WAITING_SELECTION
            and state.selection_request is not None
        ]
        if selections:
            task.status = TaskStatus.WAITING_SELECTION
            task.pending_inputs = ()
            task.pending_selections = tuple(selections)
            task.pending_interactions = pending_interactions
            return
        if any(state.status is StepStatus.WAITING_CHILD for state in states):
            task.status = TaskStatus.WAITING_CHILD
            task.pending_inputs = ()
            task.pending_selections = ()
            task.pending_interactions = pending_interactions
            return
        if any(state.status is StepStatus.WAITING_CONFIRMATION for state in states):
            task.status = TaskStatus.WAITING_CONFIRMATION
            task.pending_inputs = ()
            task.pending_selections = ()
            task.pending_interactions = pending_interactions
            return
        if any(state.status is StepStatus.WAITING_REVIEW for state in states):
            task.status = TaskStatus.WAITING_REVIEW
            task.pending_inputs = ()
            task.pending_selections = ()
            task.pending_interactions = pending_interactions
            return
        waiting = [
            request
            for state in states
            for request in state.input_requests
            if state.status is StepStatus.WAITING_INPUT
        ]
        if waiting:
            deduplicated = {request.path: request for request in waiting}
            task.pending_inputs = tuple(
                deduplicated[path] for path in sorted(deduplicated)
            )
            task.status = TaskStatus.WAITING_INPUT
            task.pending_selections = ()
            task.pending_interactions = pending_interactions
            return
        task.status = TaskStatus.BLOCKED
        task.pending_inputs = ()
        task.pending_selections = ()
        task.pending_interactions = ()
