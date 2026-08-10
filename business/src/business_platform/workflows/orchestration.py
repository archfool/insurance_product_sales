"""受管任务树的创建、查询、子状态回写与失败传播。

任务树现在同时包含两种边：SUBWORKFLOW 形成的业务父子边，以及 Workflow Convergence
中 Supervisor 指向每轮 WORKFLOW_RUN 的内部执行边。前一种边表达业务调用层级，后一种
边只保存同一逻辑 Workflow 的迭代历史，不增加 ``depth``。如果查询和生命周期传播只沿
业务边遍历，界面会看不到真正执行 DAG 的 Run，祖先失败或取消时也可能留下仍在运行的
Run 及其 child。
"""

from __future__ import annotations

from collections import deque
from copy import deepcopy
from typing import Any

from business_platform.workflows.control import TaskStateController
from business_platform.workflows.errors import WorkflowStateError
from business_platform.workflows.models import (
    LoopExecution,
    LoopStatus,
    StepStatus,
    SubworkflowRef,
    TaskDefinition,
    TaskExecutionKind,
    TaskInstance,
    TaskStatus,
    WorkflowStep,
    utc_now,
)
from business_platform.workflows.registry import DefinitionRegistry
from business_platform.workflows.repository import TaskRepository


_SUBWORKFLOW_PARENT_INPUT_KEY = "__workflow_parent__"

# 这些状态已经给 Loop 一个最终结论，祖先失败传播不能把 ACCEPTED/FAILED 改写成
# CANCELLED。其余状态仍可能持有 Evaluator lease、External 请求或待答交互，必须在任务
# 被取消时一并封口，防止晚到回调继续修改终态任务。
_TERMINAL_LOOP_STATUSES = frozenset(
    {
        LoopStatus.ACCEPTED,
        LoopStatus.FAILED,
        LoopStatus.EXHAUSTED,
        LoopStatus.CANCELLED,
    }
)


class TaskTreeOrchestrator:
    """协调业务 Subworkflow 与内部 Workflow Run 共同形成的持久化任务树。

    ``WorkflowEngine`` 负责调度单个任务的 DAG，但 child 的创建、谱系注入、状态回写和
    失败传播需要同时理解多个 ``TaskInstance``，因此集中由本类管理。若把这些规则散落在
    Handler 或业务模块中，父任务可能创建没有 ``parent_step_id`` 的孤儿、把可信谱系当成
    LLM 可伪造的业务输入，或在 child 失败后遗漏父级状态传播。

    配置 Workflow Convergence 后，对外的 Supervisor 不直接执行 DAG；真正的执行发生在
    通过 ``supervisor_task_id`` 关联的 WORKFLOW_RUN 中。本类把这条内部边纳入查询、失败
    和取消传播，但不会把它伪装成 ``parent_task_id`` 业务边，也不会增加任务 ``depth``。
    Node Convergence 的 Subworkflow child 完成时，本类只暂存 Candidate，正式接受、迭代
    和下游解锁仍由 ``WorkflowEngine`` 的 Loop 状态机决定。

    本类还负责在重新校验 child 输入时隔离 ``__workflow_parent__``。该字段由 Engine
    注入，不属于业务 ``TaskDefinition.input_model``；业务 Model 可以安全使用
    ``extra="forbid"``，而不必知道框架内部谱系结构。
    """

    def __init__(
        self,
        *,
        repository: TaskRepository,
        definitions: DefinitionRegistry,
        control: TaskStateController,
        max_subworkflow_depth: int,
    ) -> None:
        self._repository = repository
        self._definitions = definitions
        self._control = control
        self._max_subworkflow_depth = max_subworkflow_depth

    @staticmethod
    def trusted_parent_metadata(task: TaskInstance) -> dict[str, Any] | None:
        """读取并核验交互补丁应用前的可信父级谱系快照。

        ``__workflow_parent__`` 虽存放在 ``TaskInstance.input_data`` 中，却不是用户可修改
        的业务字段。``WorkflowEngine`` 必须在合并 ``input_patch`` 前调用本方法冻结原值；
        若在合并后才读取，恶意补丁便能伪造 parent task、parent step、root 或 depth。

        根任务不允许携带该字段；child 则必须让其中可由自身快照验证的字段与
        ``parent_task_id``、``parent_step_id``、``root_task_id`` 和 ``depth`` 一致。
        ``workflow_namespace``、``task_name`` 与 ``definition_version`` 描述父定义；
        ``task_domain`` 则必须与 child 自身一致，因为整棵运行时任务树共享同一领域。
        当前 child 快照无法单独验证父定义三元组，但它们会随整份已核验字典冻结，后续
        补丁不能改写。
        """

        metadata = task.input_data.get(_SUBWORKFLOW_PARENT_INPUT_KEY)
        if task.parent_task_id is None:
            if metadata is not None:
                raise WorkflowStateError(
                    "root task must not contain __workflow_parent__ metadata"
                )
            return None
        if not isinstance(metadata, dict):
            raise WorkflowStateError(
                "child task is missing valid __workflow_parent__ metadata"
            )
        if task.depth < 1:
            raise WorkflowStateError("child task depth must be at least one")
        required_keys = {
            "task_id",
            "step_id",
            "workflow_namespace",
            "task_domain",
            "task_name",
            "definition_version",
            "root_task_id",
            "depth",
        }
        if set(metadata) != required_keys:
            raise WorkflowStateError(
                "child task has unexpected __workflow_parent__ metadata fields"
            )
        if not all(
            isinstance(metadata[key], str) and metadata[key]
            for key in (
                "workflow_namespace",
                "task_domain",
                "task_name",
                "definition_version",
            )
        ):
            raise WorkflowStateError(
                "child task has invalid parent definition metadata"
            )
        expected = {
            "task_id": task.parent_task_id,
            "step_id": task.parent_step_id,
            "task_domain": task.task_domain,
            "root_task_id": task.root_task_id,
            "depth": task.depth - 1,
        }
        mismatched = [
            key for key, value in expected.items() if metadata.get(key) != value
        ]
        if mismatched:
            raise WorkflowStateError(
                "child task has inconsistent __workflow_parent__ metadata: "
                f"{', '.join(mismatched)}"
            )
        return deepcopy(metadata)

    @staticmethod
    def normalize_task_input(
        definition: TaskDefinition,
        input_data: dict[str, Any],
        *,
        trusted_parent_metadata: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """重新校验任务业务输入，并只恢复补丁应用前冻结的可信谱系。

        根任务没有 ``__workflow_parent__``，可直接通过 ``TaskDefinition.input_model``；
        child 在创建后会拥有该保留字段。用户提交 ``input_patch`` 时必须重新校验合并后的
        完整业务输入，但不能让业务 Model 接受或重写可信谱系，因此这里先分离保留字段，
        调用 ``TaskDefinition.normalize_input()``，再把补丁前冻结的原值放回。

        ``input_data`` 中的保留字段必须与 ``trusted_parent_metadata`` 完全相等。这样根
        任务不能借补丁新增伪造谱系，child 也不能改写任意嵌套谱系字段；若只是在校验前
        无条件 ``pop``，非法补丁会被静默接受，审计记录与实际任务树可能出现分歧。
        """

        candidate = deepcopy(input_data)
        patched_parent_metadata = candidate.pop(_SUBWORKFLOW_PARENT_INPUT_KEY, None)
        if patched_parent_metadata != trusted_parent_metadata:
            raise WorkflowStateError(
                "__workflow_parent__ metadata cannot be added or modified"
            )
        normalized = definition.normalize_input(candidate)
        if trusted_parent_metadata is not None:
            normalized[_SUBWORKFLOW_PARENT_INPUT_KEY] = deepcopy(
                trusted_parent_metadata
            )
        return normalized

    @staticmethod
    def managed_subtree_from_snapshot(
        root: TaskInstance, tasks: list[TaskInstance]
    ) -> list[TaskInstance]:
        """从同一 owner 的读取快照中取出根任务和全部受管后代。

        普通 child 通过 ``parent_task_id`` 连接；WORKFLOW_RUN 则通过
        ``supervisor_task_id`` 连接到 Supervisor。Run 自己仍可能执行 SUBWORKFLOW，
        因此遍历到 Run 后还要继续沿其业务 child 边向下。若只把 Run 加进展示列表而不
        加进同一邻接表，它下面的等待交互、活动 Handler 和后代任务仍会被遗漏。
        """

        children_by_parent: dict[str, list[TaskInstance]] = {}
        for candidate in tasks:
            if (
                candidate.parent_task_id is not None
                and candidate.parent_step_id is not None
            ):
                # 业务 Subworkflow 边会增加 depth，也是用户看到的实际调用关系。
                children_by_parent.setdefault(candidate.parent_task_id, []).append(
                    candidate
                )
            elif (
                candidate.execution_kind is TaskExecutionKind.WORKFLOW_RUN
                and candidate.supervisor_task_id is not None
            ):
                # Workflow Run 与 Supervisor 同层，只是后者某一 iteration 的执行载体。
                # 把它放入相同邻接表后，统一 BFS 就能继续找到 Run 创建的普通 child。
                children_by_parent.setdefault(
                    candidate.supervisor_task_id, []
                ).append(candidate)
        for children in children_by_parent.values():
            children.sort(key=lambda child: (child.depth, child.created_at, child.id))

        result: list[TaskInstance] = []
        pending = deque([root])
        seen: set[str] = set()
        while pending:
            task = pending.popleft()
            if task.id in seen:
                continue
            seen.add(task.id)
            result.append(task)
            pending.extend(children_by_parent.get(task.id, ()))
        return result

    async def managed_subtree(self, root: TaskInstance) -> list[TaskInstance]:
        """读取 root 所有受管后代的当前持久化快照。"""

        tasks = await self._repository.list_tree(
            root.root_task_id or root.id,
            owner_id=root.owner_id,
            task_domain=root.task_domain,
        )
        return self.managed_subtree_from_snapshot(root, tasks)

    async def reconcile_children(
        self, task: TaskInstance, definition: TaskDefinition
    ) -> bool:
        """将直接 child 的稳定状态投影回父任务的对应步骤。

        非 Convergence Node 延续原语义：child 成功后立即完成父步骤，并把结果写入
        ``TaskInstance.output_data``。配置 Node Convergence 后，child 成功只说明本轮
        Producer 已得到 Candidate；这里把结果暂存在 ``StepExecution.output``，同时保持
        ``WAITING_CHILD + child_task_status=COMPLETED`` 这个明确组合，不写正式输出。
        ``WorkflowEngine`` 随后识别该组合并在自己的 CAS 边界中提升 Candidate、调用
        Evaluator。若在此处直接写 COMPLETED，下游会在评价之前被错误解锁。

        Workflow Convergence 的 child 是 Supervisor，它对外公开的正式结果位于
        ``result_data``；普通 child 仍使用 ``output_data``。不区分二者会把 Supervisor
        空的内部 DAG 输出投影给父节点，丢失已经通过评价的正式结果。
        """

        child_ids = [
            state.child_task_id
            for state in task.steps.values()
            if state.child_task_id is not None
        ]
        if not child_ids:
            return False
        children = await self._repository.get_many(
            tuple(child_ids),
            owner_id=task.owner_id,
            task_domain=task.task_domain,
        )
        steps_by_id = {step.id: step for step in definition.steps}
        failed = False
        for step_id, state in task.steps.items():
            child_id = state.child_task_id
            if child_id is None:
                continue
            child = children.get(child_id)
            before = state.model_copy(deep=True)
            step = steps_by_id.get(step_id)
            if step is None:
                # TaskInstance 必须始终按创建时冻结的 definition 恢复。出现未知步骤说明
                # 调用方传错定义或持久化快照已经损坏，不能猜测它是否需要 Convergence。
                raise WorkflowStateError(
                    f"task step is absent from its workflow definition: {step_id}"
                )
            if child is None:
                self._control.cancel_step_interactions(
                    task, state, reason="attached child task is unavailable"
                )
                state.status = StepStatus.FAILED
                state.child_task_status = None
                state.error = f"attached child task is unavailable: {child_id}"
                task.output_data.pop(step_id, None)
                failed = True
            elif child.status is TaskStatus.COMPLETED:
                if (
                    step.convergence is not None
                    and state.status is not StepStatus.WAITING_CHILD
                ):
                    # Candidate 提升后 child_task_id 仍保留作审计。后续 advance 会再次
                    # reconcile；此时 EVALUATING/WAITING_REVIEW 等状态属于 Loop 状态机，
                    # 不能仅因同一个 child 仍是 COMPLETED 就倒退回 WAITING_CHILD。
                    continue
                self._control.cancel_step_interactions(
                    task, state, reason="child workflow completed"
                )
                state.child_task_status = child.status
                if (
                    child.execution_kind
                    is TaskExecutionKind.CONVERGENCE_SUPERVISOR
                ):
                    child_output = child.result_data
                else:
                    child_output = child.output_data
                state.output = deepcopy(child_output)
                state.input_requests = ()
                state.confirmation_request = None
                state.error = None
                if step.convergence is None:
                    # 普通 Node 的 child 成功就是正式成功，可以立即解锁下游。
                    state.status = StepStatus.COMPLETED
                    task.output_data[step_id] = deepcopy(child_output)
                else:
                    # 这是“Producer 已完成、Candidate 尚未评价”的持久化交接状态。
                    # Candidate/revision/LoopStatus 由 Engine 原子提升，编排器不能提前修改。
                    state.status = StepStatus.WAITING_CHILD
                    task.output_data.pop(step_id, None)
            elif child.status in {TaskStatus.FAILED, TaskStatus.CANCELLED}:
                self._control.cancel_step_interactions(
                    task, state, reason="child workflow did not complete"
                )
                state.status = StepStatus.FAILED
                state.child_task_status = child.status
                state.error = f"child task {child_id} ended as {child.status.value}"
                task.output_data.pop(step_id, None)
                failed = True
            else:
                self._control.cancel_step_interactions(
                    task, state, reason="waiting for child workflow"
                )
                state.status = StepStatus.WAITING_CHILD
                state.child_task_status = child.status
                state.input_requests = ()
                state.confirmation_request = None
            if state != before:
                state.updated_at = utc_now()
        if failed and task.error is None:
            task.error = "one or more required child tasks failed or were cancelled"
        return failed

    def _cancel_all_pending_interactions(
        self, task: TaskInstance, *, reason: str
    ) -> None:
        """取消一个任务内普通 Step 与 Loop 的全部待答交互和活动 Loop。

        普通 Input/Confirmation/Selection 以及 Node Review 可以挂在
        ``StepExecution.interaction_ids`` 上；Workflow Supervisor 没有普通 Step，其
        Review/Confirmation 只能通过 ``workflow_loop.loop_id`` 定位。只遍历 Step 会让
        Supervisor 在祖先失败后仍暴露一个看似可以回答、实际已经失效的交互。

        活动 Loop 还可能持有 Evaluator lease 或 ``pending_external_request``。仅把任务
        标成 CANCELLED 而保留这些围栏，晚到 Evaluator/External 回调仍可能看起来属于
        当前 Candidate；因此这里同时清空执行归属并把非终态 Loop 归约为 CANCELLED。
        """

        now = utc_now()

        def cancel_loop(loop: LoopExecution) -> bool:
            """取消一个仍活动的 Loop，并返回本次是否实际改变其状态。"""

            self._control.cancel_loop_interactions(task, loop.loop_id, reason=reason)
            if loop.status in _TERMINAL_LOOP_STATUSES:
                return False
            loop.status = LoopStatus.CANCELLED
            # evaluation_id 本身也是提交围栏的一部分；只清过期时间仍可能让错误的
            # 回调被上层误认为当前 Evaluator，所以租约身份和时间必须一起清空。
            loop.evaluation_id = None
            loop.evaluation_lease_expires_at = None
            loop.evaluation_last_heartbeat_at = None
            loop.pending_external_request = None
            loop.completed_at = now
            loop.updated_at = now
            return True

        for state in task.steps.values():
            self._control.cancel_step_interactions(task, state, reason=reason)
            if state.loop is not None:
                # 正常情况下 Node Review 也位于 interaction_ids；再按 loop_id 扫描可以
                # 处理崩溃恢复时投影尚未同步的快照，并且不会改动已解决的审计记录。
                if cancel_loop(state.loop):
                    state.updated_at = now
        if task.workflow_loop is not None:
            cancel_loop(task.workflow_loop)

    async def fail_and_cancel_descendants(self, task: TaskInstance) -> TaskInstance:
        """保存父任务失败，并在同一 CAS 事务中取消其未结束受管后代。

        ``managed_subtree()`` 同时沿业务 child 和 Supervisor→WORKFLOW_RUN 内部边遍历，
        所以当前活动 Run、已经由 Run 创建的 Subworkflow child 以及普通业务后代都会进入
        同一次 ``save_many``。如果只取消 Supervisor 而遗漏 Run，Run 中持有 lease 的
        worker 仍可能继续产生 Candidate 或外部操作。
        """

        self._control.refresh_summary_status(task)
        if task.status is not TaskStatus.FAILED:
            raise RuntimeError("fail_and_cancel_descendants requires a failed task")
        subtree = await self.managed_subtree(task)
        to_save = [task]
        self._cancel_all_pending_interactions(
            task, reason="task failed before interaction was answered"
        )
        for descendant in subtree:
            if descendant.id == task.id or descendant.status.terminal:
                continue
            self._cancel_all_pending_interactions(
                descendant,
                reason=f"cancelled because ancestor task {task.id} failed",
            )
            descendant.status = TaskStatus.CANCELLED
            descendant.error = f"cancelled because ancestor task {task.id} failed"
            descendant.pending_inputs = ()
            descendant.pending_selections = ()
            descendant.pending_interactions = ()
            to_save.append(descendant)
        for item in to_save:
            item.updated_at = utc_now()
        stored = await self._repository.save_many(tuple(to_save))
        return stored[0]

    def new_child_task(
        self,
        parent: TaskInstance,
        step: WorkflowStep,
        *,
        input_data: dict,
        subworkflow: SubworkflowRef | None = None,
        parent_iteration: int | None = None,
    ) -> TaskInstance:
        """从已验证的子流程引用和显式 handoff 构造 child ``TaskInstance``。

        ``input_data`` 必须来自父 ``WorkflowAgent.prepare_subworkflow``，并已按 child
        ``TaskDefinition.input_model`` 校验。``TaskInstance.from_definition()`` 会在此处
        再执行一次 Pydantic 校验，形成 child 创建前的第二道可信边界。这里刻意不再深拷贝
        父任务的完整输入：那会把无关或敏感事实隐式泄露给 child，也会让父子 Agent 的
        逻辑上下文边界形同虚设。

        ``__workflow_parent__`` 必须在业务输入校验完成后注入。若提前注入，所有使用
        ``extra="forbid"`` 的 child Model 都会把 Engine 自己的保留字段误判成非法业务
        参数；若交给父 Agent 生成，模型又可能伪造父任务身份和调用步骤。

        ``parent_iteration`` 只在父 Node 配置 Convergence 时由 Engine 传入，表示该
        child 属于哪一轮。普通 Subworkflow 保持 ``None``；Node Loop 每次 ITERATE 都创建
        新 child，并用新的 iteration 形成独立血缘。若不持久化这个值，数据库唯一约束会
        把新一轮误当成重复创建，任务树也无法判断某个历史 child 属于哪一轮。
        """

        target = subworkflow or step.subworkflow
        assert target is not None
        if parent.depth >= self._max_subworkflow_depth:
            raise WorkflowStateError(
                f"subworkflow depth limit reached at {parent.id}: "
                f"{self._max_subworkflow_depth}"
            )
        definition = self._definitions.get(
            target.workflow_namespace,
            target.task_name,
            target.definition_version,
        )
        child = TaskInstance.from_definition(
            definition,
            # child 可以使用 ``common`` 命名空间中的定义，但运行时隔离领域必须继承
            # parent。这样 Repository 的 task_domain 条件仍能一次读取完整任务树。
            task_domain=parent.task_domain,
            owner_id=parent.owner_id,
            subject_id=parent.subject_id,
            thread_id=parent.thread_id,
            parent_task_id=parent.id,
            parent_step_id=step.id,
            parent_iteration=parent_iteration,
            root_task_id=parent.root_task_id,
            depth=parent.depth + 1,
            input_data=deepcopy(input_data),
        )
        child.input_data[_SUBWORKFLOW_PARENT_INPUT_KEY] = {
            "task_id": parent.id,
            "step_id": step.id,
            "workflow_namespace": parent.workflow_namespace,
            "task_domain": parent.task_domain,
            "task_name": parent.task_name,
            "definition_version": parent.definition_version,
            "root_task_id": parent.root_task_id,
            "depth": parent.depth,
        }
        return child
