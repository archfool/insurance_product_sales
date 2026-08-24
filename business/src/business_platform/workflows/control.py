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
    LoopExecution,
    LoopScope,
    LoopStatus,
    ReviewRequest,
    StepExecution,
    StepStatus,
    TaskDefinition,
    TaskExecutionKind,
    TaskInstance,
    TaskStatus,
    WorkflowInteraction,
    WorkflowInteractionResponse,
    WorkflowStep,
    utc_now,
    workflow_interaction_id,
)


# Human Review 与 Convergence 接受后的 Confirmation 都会改变 ``LoopExecution``，其中
# Composite 的游标、Evaluator 身份和预算只能由 ``WorkflowEngine`` 解释。Controller
# 只负责交互身份、回答类型和幂等指纹，验证通过后调用这个同步回调归约 Loop。若没有
# 这个窄接口，Controller 要么重新实现 Evaluator 规则，要么 Engine 必须绕过统一交互
# 生命周期；两种做法都会让状态与交互记录出现先后不一致。
LoopInteractionApplier = Callable[
    [TaskInstance, WorkflowInteraction, WorkflowInteractionResponse], None
]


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
        """从步骤当前等待字段构造确定性的统一交互记录。

        Human Review 不从 ``StepExecution`` 临时重建：它由 Evaluator 产生并绑定
        ``loop_id + candidate_revision``，必须通过 ``replace_loop_review_interaction()``
        原样持久化。这里仅构造由步骤字段完整表达的 Input、Confirmation 和 Selection。
        """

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
        """把步骤专用等待字段镜像为可持久化交互记录。"""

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
        """读取任务当前可回答交互，包括没有普通 Step 的 Workflow 级交互。

        Input、Node Confirmation 和 Selection 仍可由步骤等待字段确定生成；Human Review
        与 Workflow Confirmation 则已经由 Engine 原子写入 ``task.interactions``。统一
        从持久化字典筛选，Supervisor 即使 ``steps`` 为空也不会丢失待答请求。
        """

        if task.status.terminal or task.status is TaskStatus.SUSPENDED:
            return ()
        cls.ensure_interaction_records(task)
        interactions = [
            interaction
            for interaction in task.interactions.values()
            if interaction.status is InteractionStatus.PENDING
        ]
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

    @staticmethod
    def cancel_loop_interactions(
        task: TaskInstance, loop_id: str, *, reason: str
    ) -> None:
        """取消一个 Loop 仍待答的 Review 或 Workflow Confirmation。

        Workflow Supervisor 没有 ``StepExecution.interaction_ids``，所以不能复用
        ``cancel_step_interactions()``。按稳定 ``loop_id`` 查找只会影响当前 Loop 的
        交互；已解决记录继续保留，便于网络重放校验和审计。
        """

        now = utc_now()
        for interaction in task.interactions.values():
            if (
                interaction.loop_id == loop_id
                and interaction.status is InteractionStatus.PENDING
            ):
                interaction.status = InteractionStatus.CANCELLED
                interaction.resolved_at = now
                interaction.cancellation_reason = reason

    @staticmethod
    def loop_for_interaction(
        task: TaskInstance, interaction: WorkflowInteraction
    ) -> LoopExecution:
        """按交互保存的 Loop 身份取得当前权威 ``LoopExecution``。

        Node Review 从真实 ``step_id`` 解析 ``StepExecution.loop``；Workflow Review 和
        Workflow Confirmation 从 ``TaskInstance.workflow_loop`` 解析。两条路径都复核
        ``loop_id``，防止旧 Candidate 的迟到交互碰巧落到同一 Task 的新 Loop。
        """

        if interaction.loop_scope is LoopScope.NODE:
            if interaction.step_id is None:
                raise WorkflowStateError(
                    f"node loop interaction has no step: {interaction.id}"
                )
            state = task.steps.get(interaction.step_id)
            loop = state.loop if state is not None else None
        elif interaction.loop_scope is LoopScope.WORKFLOW:
            loop = task.workflow_loop
        else:
            raise WorkflowStateError(
                f"interaction has no loop scope: {interaction.id}"
            )
        if loop is None or loop.loop_id != interaction.loop_id:
            raise WorkflowStateError(
                f"interaction does not match the active loop: {interaction.id}"
            )
        return loop

    @classmethod
    def replace_loop_review_interaction(
        cls,
        task: TaskInstance,
        *,
        review_request: ReviewRequest,
        step_id: str | None,
    ) -> WorkflowInteraction:
        """为 Node 或 Workflow Loop 持久化当前 Candidate 的唯一 Review。

        ``review_request`` 由 HumanEvaluator 生成，Engine 已把 Loop 置为
        ``WAITING_REVIEW``。本方法只校验 Candidate revision 和 scope，生成稳定 ID，
        再取消同 Loop 的旧待答项；它不解释用户决定，也不创建下一轮。
        """

        if step_id is None:
            loop = task.workflow_loop
            scope = LoopScope.WORKFLOW
        else:
            state = task.steps.get(step_id)
            loop = state.loop if state is not None else None
            scope = LoopScope.NODE
        if loop is None or loop.scope is not scope:
            raise WorkflowStateError("review request has no matching active loop")
        if loop.status is not LoopStatus.WAITING_REVIEW:
            raise WorkflowStateError("loop is not waiting for review")
        if review_request.candidate_revision != loop.candidate_revision:
            raise WorkflowStateError(
                "review request targets a stale candidate revision"
            )
        cls.cancel_loop_interactions(
            task,
            loop.loop_id,
            reason="superseded by a new candidate review",
        )
        interaction = WorkflowInteraction(
            id=workflow_interaction_id(
                task_id=task.id,
                kind=InteractionKind.REVIEW,
                loop_id=loop.loop_id,
                loop_scope=scope,
                candidate_revision=loop.candidate_revision,
            ),
            task_id=task.id,
            step_id=step_id,
            loop_id=loop.loop_id,
            loop_scope=scope,
            kind=InteractionKind.REVIEW,
            review_request=review_request,
        )
        task.interactions[interaction.id] = interaction
        if step_id is not None:
            task.steps[step_id].interaction_ids = (interaction.id,)
        return interaction

    @classmethod
    def replace_workflow_confirmation_interaction(
        cls, task: TaskInstance
    ) -> WorkflowInteraction:
        """为已接受的 Workflow Candidate 创建 Supervisor 级确认交互。

        Supervisor 没有普通步骤，不能把 ``result_step_id`` 假装成交互所属 Step。本方法
        使用 ``loop_id + candidate_revision`` 生成稳定 ID，并把 ``step_id`` 保持为 None。
        用户批准或拒绝后的 Loop 归约仍由 Engine 回调完成。
        """

        loop = task.workflow_loop
        request = task.result_confirmation_request
        if loop is None or loop.status is not LoopStatus.WAITING_CONFIRMATION:
            raise WorkflowStateError(
                "workflow task is not waiting for result confirmation"
            )
        if request is None:
            raise WorkflowStateError(
                "workflow task has no result confirmation request"
            )
        cls.cancel_loop_interactions(
            task,
            loop.loop_id,
            reason="superseded by a new workflow candidate confirmation",
        )
        interaction = WorkflowInteraction(
            id=workflow_interaction_id(
                task_id=task.id,
                kind=InteractionKind.CONFIRMATION,
                loop_id=loop.loop_id,
                loop_scope=LoopScope.WORKFLOW,
                candidate_revision=loop.candidate_revision,
            ),
            task_id=task.id,
            step_id=None,
            loop_id=loop.loop_id,
            loop_scope=LoopScope.WORKFLOW,
            kind=InteractionKind.CONFIRMATION,
            confirmation_request=request,
        )
        task.interactions[interaction.id] = interaction
        return interaction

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

        `WorkflowInteractionResponse` 已保证 `input_patch`、`approved`、`review` 和
        `selected_candidate_id` 四者恰有一个非空；这里先用 JSON 模式排除其余 `None`
        字段，再递归排序键并采用固定分隔符编码。这样字典插入顺序不同但语义完全相同的
        回答会得到同一个 SHA-256，而不同确认值、审核决定、候选或输入事实会得到不同
        指纹。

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
        apply_dispatch_selections: Callable[[TaskInstance, dict[str, str]], None],
        apply_loop_interaction: LoopInteractionApplier,
    ) -> bool:
        """精确消费交互答案，并返回是否至少应用了一项新的状态转换。

        完全相同的 `RESOLVED` 回答属于幂等重放：它不会再次合并输入、完成确认或应用
        Dispatch 选择，也不会被计入新的状态转换。不同回答重用同一个已解决 ID 则是明确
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
            state = (
                task.steps.get(interaction.step_id)
                if interaction.step_id is not None
                else None
            )
            is_loop_interaction = interaction.loop_id is not None
            if is_loop_interaction:
                self.loop_for_interaction(task, interaction)
                if (
                    state is not None
                    and interaction_id not in state.interaction_ids
                ):
                    raise WorkflowStateError(
                        f"interaction does not match an active loop step: {interaction_id}"
                    )
            elif state is None or interaction_id not in state.interaction_ids:
                raise WorkflowStateError(
                    f"interaction does not match an active step: {interaction_id}"
                )

            if interaction.kind is InteractionKind.INPUT:
                assert state is not None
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
                # Convergence Confirmation 还要完成 IterationRecord、Loop 状态和 Workflow
                # 正式结果提交，因此交给 Engine 统一归约；普通非循环 Node 继续使用原有
                # 简单完成/失败语义。回调成功后才写回答指纹，失败时交互仍可安全重试。
                if is_loop_interaction or (state is not None and state.loop is not None):
                    apply_loop_interaction(task, interaction, response)
                else:
                    assert state is not None and interaction.step_id is not None
                    if response.approved:
                        state.status = StepStatus.COMPLETED
                        task.output_data[interaction.step_id] = deepcopy(state.output)
                    else:
                        state.status = StepStatus.FAILED
                        state.error = "user rejected confirmation"
                        task.error = (
                            f"step {interaction.step_id} confirmation was rejected"
                        )
                    state.confirmation_request = None
                    state.updated_at = utc_now()
                self.resolve_interaction_record(interaction, response)
                applied_new_response = True
                if state is not None:
                    state.interaction_ids = ()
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
                if review_response.candidate_revision != review_request.candidate_revision:
                    raise WorkflowStateError(
                        "review response targets a stale candidate revision: "
                        f"{interaction_id}"
                    )
                loop = self.loop_for_interaction(task, interaction)
                if review_response.candidate_revision != loop.candidate_revision:
                    raise WorkflowStateError(
                        "review response does not target the active loop candidate: "
                        f"{interaction_id}"
                    )
                # Evaluator 身份、Composite cursor、耗尽后是否仍可 REVISE，以及下一轮
                # Feedback 都属于 Loop 状态机。Controller 只完成版本围栏，Engine 回调
                # 成功后再解决交互；旧的 descendants 清空和任意节点回退已彻底删除。
                apply_loop_interaction(task, interaction, response)
                self.resolve_interaction_record(interaction, response)
                applied_new_response = True
                if state is not None:
                    state.interaction_ids = ()
                continue

            if response.selected_candidate_id is None:
                raise WorkflowStateError(
                    "selection interaction requires selected_candidate_id: "
                    f"{interaction_id}"
                )
            # `WorkflowInteraction` 的 Model 已保证 Selection 一定绑定真实 Step；这里保留
            # 显式断言，既让类型边界清楚，也防止以后放宽 Model 时把 `None` 当成步骤键交给
            # Dispatch 状态归约。
            assert interaction.step_id is not None
            apply_dispatch_selections(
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

        if task.execution_kind is TaskExecutionKind.CONVERGENCE_SUPERVISOR:
            cls._refresh_supervisor_status(task)
            return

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
        if any(state.status is StepStatus.EVALUATING for state in states):
            task.status = TaskStatus.EVALUATING
            task.pending_inputs = ()
            task.pending_selections = ()
            task.pending_interactions = ()
            return
        if any(
            state.status is StepStatus.WAITING_EXTERNAL_EVALUATION
            for state in states
        ):
            task.status = TaskStatus.WAITING_EXTERNAL_EVALUATION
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

    @classmethod
    def _refresh_supervisor_status(cls, task: TaskInstance) -> None:
        """把没有普通步骤的 ``WorkflowSupervisor`` Loop 投影为对外状态。

        若沿用“空 steps 等于完成”的 DAG 汇总规则，Supervisor 一创建就会错误进入
        COMPLETED，第一轮 ``WORKFLOW_RUN`` 永远不会启动。本方法只读取持久化
        ``workflow_loop``，并保留 Review/Confirmation 交互投影。
        """

        loop = task.workflow_loop
        if loop is None:
            raise WorkflowStateError("convergence supervisor has no workflow loop")
        task.pending_inputs = ()
        task.pending_selections = ()
        task.pending_interactions = cls.pending_interactions_for(task)
        if loop.status is LoopStatus.ACCEPTED:
            task.status = TaskStatus.COMPLETED
            task.pending_interactions = ()
        elif loop.status is LoopStatus.CANCELLED:
            task.status = TaskStatus.CANCELLED
            task.pending_interactions = ()
        elif loop.status in {LoopStatus.FAILED, LoopStatus.EXHAUSTED}:
            task.status = TaskStatus.FAILED
            task.pending_interactions = ()
        elif loop.status is LoopStatus.WAITING_REVIEW:
            task.status = TaskStatus.WAITING_REVIEW
        elif loop.status is LoopStatus.WAITING_CONFIRMATION:
            task.status = TaskStatus.WAITING_CONFIRMATION
        elif loop.status is LoopStatus.WAITING_EXTERNAL_EVALUATION:
            task.status = TaskStatus.WAITING_EXTERNAL_EVALUATION
        elif loop.status in {LoopStatus.CANDIDATE_READY, LoopStatus.EVALUATING}:
            task.status = TaskStatus.EVALUATING
            task.pending_interactions = ()
        elif loop.status in {
            LoopStatus.IDLE,
            LoopStatus.ITERATING,
        }:
            task.status = TaskStatus.READY
            task.pending_interactions = ()
        else:
            # RUNNING_BODY 表示当前独立 Workflow Run 尚未产生正式 Candidate。公开状态用
            # RUNNING，不把内部 Run 冒充成业务 Subworkflow 的 WAITING_CHILD。
            task.status = TaskStatus.RUNNING
            task.pending_interactions = ()
