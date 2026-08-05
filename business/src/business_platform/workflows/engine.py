"""以确定性、可恢复的执行波次推进持久化工作流任务。

工作流的运行状态始终保存到 :class:`TaskRepository`，而不是保存在 Python
调用栈或一轮 LangGraph Run 中。普通 ``SKILL`` 节点在同一波次并行执行；
``SUBWORKFLOW`` 节点则原子地附着一个独立子任务。子任务的完成、失败和等待状态
会投影回父步骤，因此一个任务树可以跨进程、跨对话轮次继续推进。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Mapping
from collections import deque
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from business_platform.workflows.control import TaskStateController
from business_platform.workflows.errors import (
    WorkflowAgentPreparationTimeoutError,
    WorkflowAgentProtocolError,
    WorkflowStateError,
)
from business_platform.workflows.effects import (
    ExternalEffectLedger,
    ExternalEffectRecord,
    InMemoryExternalEffectLedger,
    SkillEffectLedger,
)
from business_platform.workflows.agent import (
    WorkflowAgent,
    WorkflowAgentRegistry,
    WorkflowStepExecution,
)
from business_platform.workflows.execution import (
    AgentStepExecutor,
    ExecutionPolicy,
    WorkflowStepExecutor,
)
from business_platform.workflows.orchestration import TaskTreeOrchestrator
from business_platform.workflows.routing import RouterCoordinator
from business_platform.workflows.models import (
    InteractionStatus,
    SkillExecutionContext,
    StepAgentAction,
    StepAgentMode,
    StepStatus,
    SubworkflowRef,
    TaskInstance,
    TaskStatus,
    WorkflowInteraction,
    WorkflowInteractionResponse,
    WorkflowStep,
    WorkflowStepKind,
    WorkflowTaskFocus,
    utc_now,
    workflow_step_idempotency_key,
)
from business_platform.workflows.registry import DefinitionRegistry
from business_platform.workflows.repository import (
    ExecutionLease,
    ExecutionLeaseHeartbeat,
    InMemoryTaskFocusRepository,
    TaskConflictError,
    TaskFocusRepository,
    TaskListCursor,
    TaskListPage,
    TaskRepository,
)

logger = logging.getLogger(__name__)

# Engine 错误可能包裹 Provider 或 Pydantic 的长消息，甚至回显部分业务参数。这里只记录
# 有限诊断前缀；完整失败仍保存在既有 StepExecution.error / TaskInstance.error 字段，
# 不通过日志复制第二份无界内容。
_LOG_FAILURE_PREFIX_LIMIT = 640


def _log_step_failure(
    *,
    task: TaskInstance,
    step: WorkflowStep,
    stage: str,
    error: BaseException,
    execution_id: str | None,
    state_step_id: str | None = None,
) -> None:
    """记录 Engine 拒绝或执行失败的统一关联摘要。

    `WorkflowAgent` 负责记录模型响应和协议修复细节；`WorkflowEngine` 掌握最终
    `TaskInstance`、持久化步骤尝试和 execution lease，因此只有这里能可靠说明失败最终
    落在哪个任务与步骤。Router 展开的临时 Skill 可能与持久化 `state_step_id` 表达不同
    的执行目标，所以日志同时保留两者，避免排障时把 Router 候选误认为独立 DAG 节点。
    """

    message = str(error)
    # `WorkflowAgentPreparationTimeoutError` 由模型协议层携带最近一次脱敏首因。Engine
    # 不读取 Provider 原始 arguments，也不重新解析错误字符串；这里只把类型、长度和
    # 尝试计数展开成结构化字段，方便日志平台区分“第三次修复被取消”和普通 Handler
    # timeout。其它异常没有这些字段时保持 None。
    preparation_timeout = (
        error
        if isinstance(error, WorkflowAgentPreparationTimeoutError)
        else None
    )
    last_protocol_error = (
        preparation_timeout.last_protocol_error
        if preparation_timeout is not None
        else None
    )
    last_protocol_error_text = (
        str(last_protocol_error) if last_protocol_error is not None else ""
    )
    logger.error(
        "WorkflowEngine step failure: task_id=%s workflow_namespace=%s "
        "workflow_name=%s workflow_version=%s step_id=%s invoked_step_id=%s "
        "step_kind=%s agent_mode=%s step_attempt=%s execution_id=%s stage=%s "
        "error_type=%s error_length=%s error_prefix=%s error_truncated=%s "
        "protocol_attempt=%s maximum_protocol_attempts=%s "
        "consecutive_tool_json_errors=%s last_protocol_error_type=%s "
        "last_protocol_error_length=%s",
        task.id,
        task.workflow_namespace,
        task.task_name,
        task.definition_version,
        state_step_id or step.id,
        step.id,
        step.kind.value,
        step.agent_mode.value,
        task.steps[state_step_id or step.id].attempts,
        execution_id,
        stage,
        type(error).__name__,
        len(message),
        message[:_LOG_FAILURE_PREFIX_LIMIT],
        len(message) > _LOG_FAILURE_PREFIX_LIMIT,
        (
            preparation_timeout.protocol_attempt
            if preparation_timeout is not None
            else None
        ),
        (
            preparation_timeout.maximum_protocol_attempts
            if preparation_timeout is not None
            else None
        ),
        (
            preparation_timeout.consecutive_tool_json_errors
            if preparation_timeout is not None
            else None
        ),
        (
            type(last_protocol_error).__name__
            if last_protocol_error is not None
            else None
        ),
        len(last_protocol_error_text) if last_protocol_error is not None else None,
    )


@dataclass(frozen=True, slots=True)
class _AdvanceOutcome:
    """一次单任务推进的内部结果。

    子任务 ID 由外层迭代队列继续处理，刻意不在这里递归调用 ``advance``，从而
    让任意有限层级的定义不会消耗 Python 调用栈。
    """

    task: TaskInstance
    created_child_ids: tuple[str, ...] = ()


@dataclass(slots=True)
class _LeaseHeartbeatState:
    """同一波 Handler 与其后台心跳之间共享的最新持久化快照。"""

    task: TaskInstance
    lost: bool = False


class WorkflowEngine:
    """以有界、持久化波次推进版本固定的任务 DAG 与其子任务树。

    ``max_subworkflow_depth`` 防止异常配置或未来运行时扩图无限增加任务树；
    ``max_task_transitions`` 则限制一次 ``advance`` 在父子任务之间传播的次数。
    静态定义还会在装配期拒绝跨定义环，因此两道限制是运行时保险丝，而非正常
    控制流。
    """

    def __init__(
        self,
        *,
        definitions: list,
        agents: WorkflowAgentRegistry,
        repository: TaskRepository,
        focus_repository: TaskFocusRepository | None = None,
        effect_ledger: ExternalEffectLedger | None = None,
        namespace_dependencies: Mapping[str, Iterable[str]] | None = None,
        execution_policy: ExecutionPolicy | None = None,
        executor: WorkflowStepExecutor | None = None,
        max_subworkflow_depth: int = 16,
        max_task_transitions: int = 128,
    ) -> None:
        if max_subworkflow_depth < 1:
            raise ValueError("max_subworkflow_depth must be at least 1")
        if max_task_transitions < 1:
            raise ValueError("max_task_transitions must be at least 1")
        # DefinitionRegistry 同时验证精确三元组引用、Workflow 命名空间调用方向和
        # 跨定义环。若 Engine 绕过这项校验，公共 Workflow 与垂直 Workflow 的依赖
        # 边界只能在执行期碰运气，错误配置可能在任务已经持久化后才暴露。
        self._definitions = DefinitionRegistry(
            definitions,
            namespace_dependencies=namespace_dependencies,
        )
        # AgentRegistry 是 Skill/Router 可见范围的唯一入口。Engine 不能保存一张全局
        # SkillRegistry，否则同一进程中的父、子或并列工作流又会相互解析 Handler。
        self._agents = agents
        for definition in definitions:
            self._agents.get(
                definition.workflow_namespace,
                definition.name,
                definition.version,
            )
        self._control = TaskStateController()
        # Engine 只负责拓扑、租约与持久化围栏。默认执行器在一个受限并发槽位中完成
        # “LLM 预处理 + 当前 scope Handler 调用”；自定义执行器也必须接收 Agent，
        # 不能绕过 scope 直接拿全局 Handler。
        self._execution_policy = execution_policy or ExecutionPolicy()
        self._executor = executor or AgentStepExecutor(policy=self._execution_policy)
        self._repository = repository
        self._tree = TaskTreeOrchestrator(
            repository=repository,
            definitions=self._definitions,
            control=self._control,
            max_subworkflow_depth=max_subworkflow_depth,
        )
        # 焦点不参与 DAG 的 CAS 快照，也不允许影响执行。未注入持久化后端时仍提供
        # 本地开发可用的实现；生产宿主应注入 SqlTaskFocusRepository。
        self._focus_repository = focus_repository or InMemoryTaskFocusRepository()
        # 外部副作用账本与 task 状态快照分离：它记录 provider-facing intent 和
        # 补偿状态，而 Engine 永远不自动重放或执行补偿。
        self._effect_ledger = effect_ledger or InMemoryExternalEffectLedger()
        self._max_task_transitions = max_task_transitions

    async def start(
        self,
        *,
        workflow_namespace: str,
        task_domain: str,
        task_name: str,
        owner_id: str,
        subject_id: str | None = None,
        thread_id: str | None = None,
        input_data: dict[str, Any] | None = None,
        definition_version: str | None = None,
    ) -> TaskInstance:
        """创建并持久化一个尚未执行的根任务。

        使用时机：当业务层已经确定任务名称、所有者和初始事实，准备开始一条新的
        工作流时调用。``input_data`` 应是本次任务启动时可信的输入快照；若需要在
        已有工作流中派生子任务，应在定义中声明 ``SUBWORKFLOW``，而不是调用本方法。

        执行内容：引擎按 ``workflow_namespace``、``task_name`` 和可选的
        ``definition_version`` 查找已验证的 DAG，先由 ``TaskDefinition.input_model``
        校验并规范化 ``input_data``，再为每个步骤建立 ``PENDING`` 状态，并把
        ``task_domain``、所有者、主体、会话和输入快照一并写入 Repository。该方法只
        创建根任务，不调用任何 Skill，也不创建子工作流；受管子任务只能在
        ``advance`` 执行到 ``SUBWORKFLOW`` 步骤时经由 ``attach_children`` 原子创建，
        因此其父步骤、根任务、领域和深度信息不会被伪造。

        结果与后续：返回已持久化的 ``READY`` 任务快照。调用方通常应立即使用返回
        的 ``task.id`` 调用 ``advance``，将当前可执行步骤推进到完成或某个等待状态；
        若只需稍后执行，可以安全保存该 ID 并在后续进程或对话轮次继续推进。
        """

        definition = self._definitions.get(
            workflow_namespace,
            task_name,
            definition_version,
        )
        task = TaskInstance.from_definition(
            definition,
            task_domain=task_domain,
            owner_id=owner_id,
            subject_id=subject_id,
            thread_id=thread_id,
            input_data=input_data,
        )
        return await self._repository.create(task)

    async def get(
        self, task_id: str, *, owner_id: str, task_domain: str
    ) -> TaskInstance | None:
        """按所有者与任务领域读取一个任务。

        ``task_domain`` 是必选过滤条件而不是返回后的内存断言；Repository 必须在读取
        权威快照前同时应用它与 ``owner_id``。不存在、所有者不匹配和领域不匹配均返回
        ``None``，避免调用方使用已知 ID 探测其它垂直领域任务。
        """

        return await self._repository.get(
            task_id,
            owner_id=owner_id,
            task_domain=task_domain,
        )

    async def list(
        self,
        *,
        owner_id: str,
        task_domain: str,
        subject_id: str | None = None,
        thread_id: str | None = None,
    ) -> list[TaskInstance]:
        """列出某一所有者和任务领域的任务，可按主体与线程继续筛选。"""

        return await self._repository.list(
            owner_id=owner_id,
            task_domain=task_domain,
            subject_id=subject_id,
            thread_id=thread_id,
        )

    async def list_page(
        self,
        *,
        owner_id: str,
        task_domain: str,
        subject_id: str | None = None,
        thread_id: str | None = None,
        page_size: int = 50,
        cursor: TaskListCursor | None = None,
    ) -> TaskListPage:
        """以稳定 seek cursor 分页列出某一 owner 的任务，不加载完整结果集。"""

        return await self._repository.list_page(
            owner_id=owner_id,
            task_domain=task_domain,
            subject_id=subject_id,
            thread_id=thread_id,
            page_size=page_size,
            cursor=cursor,
        )

    async def get_external_effects(
        self, task_id: str, *, owner_id: str, task_domain: str
    ) -> tuple[ExternalEffectRecord, ...]:
        """读取任务的独立外部副作用账本，不改变工作流状态。"""

        await self._load_required(task_id, owner_id, task_domain)
        return await self._effect_ledger.list_for_task(
            owner_id=owner_id,
            task_id=task_id,
        )

    async def begin_effect_compensation(
        self,
        task_id: str,
        *,
        owner_id: str,
        task_domain: str,
        step_id: str,
        effect_name: str,
    ) -> ExternalEffectRecord:
        """显式记录补偿 intent；调用方随后自行使用返回的稳定 key 调用提供方。"""

        await self._load_required(task_id, owner_id, task_domain)
        return await self._effect_ledger.begin_compensation(
            owner_id=owner_id,
            task_id=task_id,
            step_id=step_id,
            effect_name=effect_name,
        )

    async def complete_effect_compensation(
        self,
        task_id: str,
        *,
        owner_id: str,
        task_domain: str,
        step_id: str,
        effect_name: str,
        succeeded: bool,
        external_reference: str | None = None,
        error: str = "",
    ) -> ExternalEffectRecord:
        """记录由领域代码实际执行的补偿结果；Engine 从不替调用方调用提供方。"""

        await self._load_required(task_id, owner_id, task_domain)
        return await self._effect_ledger.complete_compensation(
            owner_id=owner_id,
            task_id=task_id,
            step_id=step_id,
            effect_name=effect_name,
            succeeded=succeeded,
            external_reference=external_reference,
            error=error,
        )

    async def get_task_tree(
        self, task_id: str, *, owner_id: str, task_domain: str
    ) -> tuple[TaskInstance, ...]:
        """返回包含指定任务的受管任务树，根任务排在第一位。

        任务树只由 ``SUBWORKFLOW`` 创建的调用边组成。传入任意子任务 ID 时会先
        定位根任务，再按父子关系返回该根下的全部受管任务；不存在或无权访问时
        返回空元组。该查询结果可直接用于展示树状进度和诊断父子状态传播。
        """

        selected = await self._repository.get(
            task_id,
            owner_id=owner_id,
            task_domain=task_domain,
        )
        if selected is None:
            return ()
        tasks = await self._repository.list_tree(
            selected.root_task_id or selected.id,
            owner_id=owner_id,
            task_domain=task_domain,
        )
        by_id = {task.id: task for task in tasks}
        root = by_id.get(selected.root_task_id or selected.id, selected)
        return tuple(TaskTreeOrchestrator.managed_subtree_from_snapshot(root, tasks))

    async def set_focus(
        self,
        task_id: str,
        *,
        owner_id: str,
        task_domain: str,
        scope_id: str,
    ) -> WorkflowTaskFocus:
        """将一个 owner 在宿主会话范围内的焦点切换到指定任务。

        该操作只验证任务所有权并保存导航状态；它不调用 ``advance``，也不要求目标
        一定正等待交互，因此 UI 可以先切换查看父任务、再切到真正等待的 child。
        """

        await self._load_required(task_id, owner_id, task_domain)
        return await self._focus_repository.set(
            WorkflowTaskFocus(
                owner_id=owner_id,
                task_domain=task_domain,
                scope_id=scope_id,
                task_id=task_id,
            )
        )

    async def get_focus(
        self, *, owner_id: str, task_domain: str, scope_id: str
    ) -> WorkflowTaskFocus | None:
        """读取领域内会话焦点；任务被外部清理时自动移除悬挂指针。"""

        focus = await self._focus_repository.get(
            owner_id=owner_id,
            task_domain=task_domain,
            scope_id=scope_id,
        )
        if focus is None:
            return None
        if (
            await self._repository.get(
                focus.task_id,
                owner_id=owner_id,
                task_domain=task_domain,
            )
            is not None
        ):
            return focus
        await self._focus_repository.clear(
            owner_id=owner_id,
            task_domain=task_domain,
            scope_id=scope_id,
        )
        return None

    async def clear_focus(
        self, *, owner_id: str, task_domain: str, scope_id: str
    ) -> None:
        """清除指定任务领域与宿主会话的焦点，不影响任务生命周期。"""

        await self._focus_repository.clear(
            owner_id=owner_id,
            task_domain=task_domain,
            scope_id=scope_id,
        )

    async def get_pending_interactions(
        self,
        task_id: str,
        *,
        owner_id: str,
        task_domain: str,
        include_task_tree: bool = True,
    ) -> tuple[WorkflowInteraction, ...]:
        """读取可展示的统一交互投影，默认覆盖受管任务树。

        传入根或 child ID 均可；默认会定位根并返回树中每个实际等待任务的交互。这样
        Agent/UI 能先展示总览，再以交互记录自带的 ``task_id`` 精确投递下一轮回答。
        读取不改变持久化状态。交互记录在步骤进入等待状态时已持久化，返回值按
        创建时间、任务、步骤和交互 ID 排序，使界面与调用方在并发读取时获得稳定
        的展示顺序。
        """

        selected = await self._repository.get(
            task_id,
            owner_id=owner_id,
            task_domain=task_domain,
        )
        if selected is None:
            return ()
        tasks = (
            await self.get_task_tree(
                task_id,
                owner_id=owner_id,
                task_domain=task_domain,
            )
            if include_task_tree
            else (selected,)
        )
        interactions = [
            interaction
            for task in tasks
            for interaction in self._control.pending_interactions_for(task)
        ]
        return tuple(
            sorted(
                interactions,
                key=lambda item: (item.created_at, item.task_id, item.step_id, item.id),
            )
        )

    async def get_focused_interactions(
        self, *, owner_id: str, task_domain: str, scope_id: str
    ) -> tuple[WorkflowInteraction, ...]:
        """按当前焦点读取树级待交互项；未选择焦点时返回空元组。"""

        focus = await self.get_focus(
            owner_id=owner_id,
            task_domain=task_domain,
            scope_id=scope_id,
        )
        if focus is None:
            return ()
        return await self.get_pending_interactions(
            focus.task_id,
            owner_id=owner_id,
            task_domain=task_domain,
            include_task_tree=True,
        )

    async def _load_required(
        self, task_id: str, owner_id: str, task_domain: str
    ) -> TaskInstance:
        """在 owner 与 task_domain 双重隔离范围内读取必需任务。"""

        task = await self._repository.get(
            task_id,
            owner_id=owner_id,
            task_domain=task_domain,
        )
        if task is None:
            raise KeyError(f"task not found: {task_id}")
        return task

    async def _save(self, task: TaskInstance) -> TaskInstance:
        """更新时间并以该快照 revision 执行一次 CAS 保存。"""

        task.updated_at = utc_now()
        return await self._repository.save(task, expected_revision=task.revision)

    async def _save_many(self, tasks: list[TaskInstance]) -> tuple[TaskInstance, ...]:
        """一次原子 CAS 中保存多项已改变的任务快照。"""

        for task in tasks:
            task.updated_at = utc_now()
        return await self._repository.save_many(tuple(tasks))

    def _apply_interaction_responses(
        self,
        task: TaskInstance,
        responses: dict[str, WorkflowInteractionResponse],
    ) -> bool:
        """精确消费交互答复，并将其归约为当前任务快照。

        Router 的候选白名单属于当前 ``TaskDefinition`` 的 ``WorkflowToolScope``。
        因此即使输入交互和 Router 选择都由通用控制器处理，真正校验选择时仍必须先
        依据任务快照解析其专属 ``WorkflowAgent``；不能使用进程级 Router 表兜底。

        返回值表示是否实际应用了至少一项新回答。全部都是完全相同的幂等重放时返回
        `False`，让 `_advance_one()` 直接返回当前权威快照，不再次调度 DAG。
        """

        agent = self._agents.get(
            task.workflow_namespace,
            task.task_name,
            task.definition_version,
        )
        definition = self._definitions.get(
            task.workflow_namespace,
            task.task_name,
            task.definition_version,
        )
        router = RouterCoordinator(routers=agent.routers, control=self._control)
        return self._control.apply_interaction_responses(
            task,
            responses,
            definition=definition,
            # Router 的选择校验和决策写入由协调器统一负责；控制器只处理交互
            # 生命周期，避免两处代码分别修改同一 Router 步骤状态。
            apply_router_selections=router.apply_selections,
        )

    async def _fail_and_cancel_descendants(self, task: TaskInstance) -> TaskInstance:
        """委托树级失败传播，并把已成功的可补偿 effect 标为人工待处理。"""

        subtree = tuple(await self._tree.managed_subtree(task))
        stored = await self._tree.fail_and_cancel_descendants(task)
        await self._require_compensation_for_tasks(
            subtree,
            reason=stored.error or "workflow task failed",
        )
        return stored

    def _definition_for_running_step(self, task: TaskInstance, step: WorkflowStep):
        """取得已持久化 RUNNING 步骤实际调用的 Skill 定义。

        普通 Skill 直接使用工作流步骤引用；Router 成功选择 Skill 后，状态仍挂在
        Router 步骤上，因此必须从冻结的 ``router_decision`` 还原它当时选中的精确
        目标。其它步骤类型不会由引擎写入 RUNNING。
        """

        invoked_step: WorkflowStep | None = None
        if step.kind is WorkflowStepKind.SKILL:
            invoked_step = step
        elif (
            step.kind is WorkflowStepKind.ROUTER
            and (state := task.steps[step.id]).router_decision is not None
            and state.router_decision.selected_candidate is not None
            and state.router_decision.selected_candidate.is_skill
        ):
            invoked_step = RouterCoordinator.router_skill_step(
                step, state.router_decision.selected_candidate
            )
        if invoked_step is None:
            return None
        # 只能从持有该 TaskDefinition 的 Agent scope 解析超时和副作用声明。恢复期
        # 也遵守这条边界，避免历史 RUNNING 步骤意外使用另一个 workflow 的同名 Skill。
        agent = self._agents.get(
            task.workflow_namespace,
            task.task_name,
            task.definition_version,
        )
        return agent.skill_definition(
            invoked_step.skill or "", invoked_step.skill_version
        )

    async def _recover_expired_running_steps(
        self, task: TaskInstance, definition
    ) -> bool:
        """收敛失联或超时的 RUNNING 步骤，且绝不自动重放。

        当前 worker 的 lease 仍有效时，另一个进程只观察并返回该运行快照；只有
        lease 已过期、声明的单次执行时限已过，或恢复所需的精确 Skill 定义不可用时
        才会把步骤失败化。原 Handler 即使随后完成也会因 fencing token 失效而无法
        写回结果。
        """

        now = utc_now()
        recovered = False
        for step in definition.steps:
            state = task.steps[step.id]
            if state.status is not StepStatus.RUNNING:
                continue
            try:
                skill_definition = self._definition_for_running_step(task, step)
            except KeyError as exc:
                self._mark_running_step_failed(
                    state,
                    error=f"running skill definition is unavailable: {exc}",
                    now=now,
                )
                task.error = f"step {step.id} cannot recover: {exc}"
                if state.execution_id is not None:
                    await self._effect_ledger.mark_execution_unknown(
                        owner_id=task.owner_id,
                        task_id=task.id,
                        step_id=step.id,
                        execution_id=state.execution_id,
                        reason=state.error,
                    )
                recovered = True
                continue
            if skill_definition is None:
                self._mark_running_step_failed(
                    state,
                    error="running state is invalid for this workflow step",
                    now=now,
                )
                task.error = f"step {step.id} has an invalid running state"
                if state.execution_id is not None:
                    await self._effect_ledger.mark_execution_unknown(
                        owner_id=task.owner_id,
                        task_id=task.id,
                        step_id=step.id,
                        execution_id=state.execution_id,
                        reason=state.error,
                    )
                recovered = True
                continue
            # 所有当前任务快照都遵循 UTC 时区约定，因此直接使用持久化时间计算
            # 恢复窗口；若存储层写入不合约的值，应由存储层校验而非引擎猜测修复。
            #
            # REQUIRED 节点的模型准备和 Handler 拥有两个真正独立的顺序预算，最坏运行
            # 窗口是两者之和；DISABLED 节点没有模型阶段，只计算 Handler。恢复扫描无法
            # 从持久化 RUNNING 快照精确知道进程崩溃前停在哪个阶段，因此必须使用完整
            # 上界。若仍沿用旧的单一 60 秒窗口，`allocate-coverage` 合法使用 300 秒模型
            # 预算时会被另一进程提前标记失败，破坏 execution lease 围栏。
            started_at = (
                state.attempt_started_at or state.started_at or state.updated_at
            )
            recoverable_execution_seconds = (
                skill_definition.handler_timeout_seconds
                + (
                    skill_definition.agent_timeout_seconds
                    if step.agent_mode is StepAgentMode.REQUIRED
                    else 0.0
                )
            )
            deadline = started_at + timedelta(seconds=recoverable_execution_seconds)
            lease_expired = (
                state.lease_expires_at is not None and state.lease_expires_at <= now
            )
            timed_out = now >= deadline
            if not lease_expired and not timed_out:
                continue
            if lease_expired:
                error = (
                    f"execution lease for {skill_definition.name}@{skill_definition.version} "
                    "expired before recovery"
                )
                task_error = f"step {step.id} execution lease expired before recovery"
            else:
                error = (
                    f"skill {skill_definition.name}@{skill_definition.version} exceeded "
                    f"its {recoverable_execution_seconds:g}s recoverable execution "
                    "window before recovery"
                )
                task_error = f"step {step.id} timed out before recovery"
            self._mark_running_step_failed(state, error=error, now=now)
            task.error = task_error
            if state.execution_id is not None:
                await self._effect_ledger.mark_execution_unknown(
                    owner_id=task.owner_id,
                    task_id=task.id,
                    step_id=step.id,
                    execution_id=state.execution_id,
                    reason=error,
                )
            recovered = True
        return recovered

    @staticmethod
    def _mark_running_step_failed(
        state,
        *,
        error: str,
        now: datetime,
    ) -> None:
        """结束一个当前 lease，不丢失最后的 execution/idempotency 审计关联。"""

        state.status = StepStatus.FAILED
        state.error = error
        state.lease_expires_at = None
        state.last_heartbeat_at = None
        state.updated_at = now

    @staticmethod
    def _clear_execution_lease(state) -> None:
        """在 Handler 结果已被围栏提交前，移除仅 RUNNING 有意义的租约字段。"""

        state.lease_expires_at = None
        state.last_heartbeat_at = None

    async def _mark_execution_effects_unknown(
        self,
        task: TaskInstance,
        *,
        owner_id: str,
        leases: tuple[ExecutionLease, ...],
        reason: str,
    ) -> None:
        """保留失联/异常执行的不确定外部结果，供人工或 provider 对账。"""

        await asyncio.gather(
            *(
                self._effect_ledger.mark_execution_unknown(
                    owner_id=owner_id,
                    task_id=task.id,
                    step_id=lease.step_id,
                    execution_id=lease.execution_id,
                    reason=reason,
                )
                for lease in leases
            )
        )

    async def _require_compensation_for_tasks(
        self,
        tasks: tuple[TaskInstance, ...],
        *,
        reason: str,
    ) -> None:
        """将已成功且声明补偿方案的 effect 标为待人工处理。"""

        await asyncio.gather(
            *(
                self._effect_ledger.require_compensation(
                    owner_id=task.owner_id,
                    task_id=task.id,
                    reason=reason,
                )
                for task in tasks
            )
        )

    @staticmethod
    def _has_running_steps(task: TaskInstance) -> bool:
        """是否仍存在其它 worker 已认领、当前调用不得触碰的步骤。"""

        return any(state.status is StepStatus.RUNNING for state in task.steps.values())

    async def _execute_skill_wave(
        self,
        task: TaskInstance,
        *,
        owner_id: str,
        agent: WorkflowAgent,
        contexts: list[SkillExecutionContext],
        leases: tuple[ExecutionLease, ...],
    ) -> tuple[TaskInstance, list[WorkflowStepExecution | BaseException], bool]:
        """运行一波 Skill，并把心跳与最终结果提交严格串行化。

        心跳每次都会得到一个更新后的 task revision；最终结果只能基于该最新快照
        调用 ``commit_execution_outcome``。续约失败或其中任一 token 不在返回集合中
        均视为失租，结果会被调用方丢弃。
        """

        stop = asyncio.Event()
        heartbeat_state = _LeaseHeartbeatState(task=task)
        expected_leases = {(lease.step_id, lease.execution_id) for lease in leases}

        async def heartbeat_loop() -> None:
            while True:
                try:
                    await asyncio.wait_for(
                        stop.wait(),
                        timeout=self._execution_policy.heartbeat_interval_seconds,
                    )
                    return
                except TimeoutError:
                    now = utc_now()
                    try:
                        renewal = await self._repository.renew_execution_leases(
                            task.id,
                            owner_id=owner_id,
                            task_domain=task.task_domain,
                            heartbeats=tuple(
                                ExecutionLeaseHeartbeat(
                                    step_id=lease.step_id,
                                    execution_id=lease.execution_id,
                                    heartbeat_at=now,
                                    lease_expires_at=now
                                    + timedelta(
                                        seconds=self._execution_policy.lease_seconds
                                    ),
                                )
                                for lease in leases
                            ),
                        )
                    except Exception:
                        # 数据库错误、取消/暂停竞争或任何无法确认的续约结果都采用
                        # fail-closed 语义：不再允许这个 worker 提交晚到结果。
                        heartbeat_state.lost = True
                        return
                    if (
                        renewal is None
                        or {
                            (lease.step_id, lease.execution_id)
                            for lease in renewal.renewed_leases
                        }
                        != expected_leases
                    ):
                        heartbeat_state.lost = True
                        return
                    heartbeat_state.task = renewal.task

        heartbeat_task = asyncio.create_task(heartbeat_loop())
        try:
            results = await asyncio.gather(
                *(self._executor.execute(agent, context) for context in contexts),
                return_exceptions=True,
            )
        finally:
            stop.set()
            # 等待正在进行的续约完成，避免它在结果围栏提交之后写入过期 RUNNING
            # 快照；外层取消时仍让原始 CancelledError 继续向上传播。
            with suppress(asyncio.CancelledError):
                await heartbeat_task
        return heartbeat_state.task, results, heartbeat_state.lost

    async def _advance_one(
        self,
        task_id: str,
        *,
        owner_id: str,
        task_domain: str,
        interaction_responses: dict[str, WorkflowInteractionResponse] | None,
        max_waves: int,
        require_active: bool,
    ) -> _AdvanceOutcome:
        """推进单个任务；由外层队列负责推进新建子任务和回写父任务。"""

        task = await self._load_required(task_id, owner_id, task_domain)
        if task.status.terminal:
            if interaction_responses:
                # `respond_to_interaction()` 的预检查与这里的第二次读取之间，另一个调用
                # 可能刚好把任务推进到终态。终态不能像普通 status/advance 那样直接
                # 忽略携带的回答：完全相同的已解决回答应幂等成功，不同回答、未知 ID
                # 或损坏快照必须继续由 `TaskStateController` 拒绝。
                applied_new_response = self._apply_interaction_responses(
                    task, interaction_responses
                )
                if applied_new_response:
                    # 合法终态快照不应包含仍可消费的 PENDING 交互。控制器只修改了本次
                    # 内存副本，抛错后不会保存，从而避免异常数据重新打开终态任务。
                    raise WorkflowStateError(
                        f"terminal task cannot accept a new interaction response: {task.id}"
                    )
            return _AdvanceOutcome(task)
        if task.status is TaskStatus.SUSPENDED:
            if interaction_responses:
                # 暂停可能发生在第一次回答成功之后、客户端重试之前。已解决的完全相同
                # 回答仍应返回当前 SUSPENDED 快照；真正的新回答不能借幂等入口绕过
                # resume。若控制器识别到新转换，下面保持原有 suspended 错误且不保存
                # 这个内存副本。
                applied_new_response = self._apply_interaction_responses(
                    task, interaction_responses
                )
                if not applied_new_response:
                    return _AdvanceOutcome(task)
            if require_active:
                raise WorkflowStateError(
                    "suspended task must be resumed before it can advance"
                )
            # 内部父级回写不会解除用户暂停：child 正常完成时只更新父步骤快照，
            # 父任务仍保持 SUSPENDED，等待显式 resume。例外是 child 失败或直接
            # 取消；此时“必要子任务失败”优先于暂停，父步骤和父任务必须失败。
            before = task.model_copy(deep=True)
            await self._tree.reconcile_children(task)
            self._control.refresh_summary_status(task)
            if task.status is TaskStatus.FAILED:
                return _AdvanceOutcome(await self._fail_and_cancel_descendants(task))
            task.status = TaskStatus.SUSPENDED
            task.pending_inputs = ()
            task.pending_interactions = ()
            if task != before:
                return _AdvanceOutcome(await self._save(task))
            return _AdvanceOutcome(task)

        # 任务始终按创建时冻结的定义版本恢复。必须在任何状态写回前解析定义，
        # 这样 RUNNING 步骤的超时回收会使用该次执行实际声明的时限，而不会受
        # 后续发布的同名定义影响。
        definition = self._definitions.get(
            task.workflow_namespace,
            task.task_name,
            task.definition_version,
        )
        # 一个任务从创建到恢复始终解析同一个 WorkflowAgent。该 Agent 内封装的模型、
        # Prompt、历史消息和 Tool scope 都以 definition key 隔离，父子任务不会共享。
        agent = self._agents.get(
            task.workflow_namespace,
            task.task_name,
            task.definition_version,
        )
        router = RouterCoordinator(routers=agent.routers, control=self._control)
        await self._recover_expired_running_steps(task, definition)
        self._control.refresh_summary_status(task)
        if task.status is TaskStatus.FAILED:
            return _AdvanceOutcome(await self._fail_and_cancel_descendants(task))
        # 另一个实例已经持有仍有效的 lease 时，本次调用只返回当前快照。绝不能
        # 对该任务继续保存、重试或再认领同一 PENDING 步骤，否则会让持有者的
        # heartbeat/finalize 因 revision 冲突而失效。
        if self._has_running_steps(task):
            return _AdvanceOutcome(task)

        if interaction_responses:
            # ``__workflow_parent__`` 属于 Engine 注入的可信谱系，不是业务输入。必须在
            # ``_apply_interaction_responses`` 深度合并用户补丁前冻结并核验原值；若在
            # 合并后才读取，补丁就可能伪造父任务、父步骤、根任务或深度。
            trusted_parent_metadata = self._tree.trusted_parent_metadata(task)
            applied_new_response = self._apply_interaction_responses(
                task, interaction_responses
            )
            if not applied_new_response:
                # 完全相同的回答重放已经在 `TaskStateController` 中完成指纹校验。这里
                # 必须直接返回读取到的权威快照，不能把任务临时写成 RUNNING、递增
                # revision 或继续调度下游步骤；否则“幂等成功”仍会产生额外状态变化。
                self._control.refresh_summary_status(task)
                return _AdvanceOutcome(task)
            # ``TaskStateController`` 只负责把某项精确交互的 ``input_patch`` 合并到任务
            # 快照；字段类型、跨字段 Validator 和额外字段策略属于当前定义的
            # ``TaskDefinition.input_model``。这里在任何新 Step 或 Handler 执行前重新
            # 校验完整业务输入，同时由 ``TaskTreeOrchestrator`` 隔离 child 的可信谱系
            # 元数据。没有这道边界，用户补充资料会成为绕过根任务和 handoff 校验的入口。
            task.input_data = self._tree.normalize_task_input(
                definition,
                task.input_data,
                trusted_parent_metadata=trusted_parent_metadata,
            )

        await self._tree.reconcile_children(task)
        self._control.refresh_summary_status(task)
        if task.status is TaskStatus.FAILED:
            return _AdvanceOutcome(await self._fail_and_cancel_descendants(task))

        # 第一条 CAS 边界在任一外部 Handler 或子任务创建前发生。
        task.status = TaskStatus.RUNNING
        task.pending_inputs = ()
        task.pending_selections = ()
        task.pending_interactions = ()
        task = await self._save(task)
        attempted: set[str] = set()
        created_child_ids: list[str] = []
        wave_budget_exhausted = True

        for _wave in range(max_waves):
            ready = self._control.ready_steps(task, definition, attempted)
            if not ready:
                wave_budget_exhausted = False
                break

            skill_steps: list[tuple[WorkflowStep, WorkflowStep]] = [
                (step, step) for step in ready if step.kind is WorkflowStepKind.SKILL
            ]
            subworkflow_steps: list[tuple[WorkflowStep, SubworkflowRef]] = [
                (step, step.subworkflow)
                for step in ready
                if step.kind is WorkflowStepKind.SUBWORKFLOW
                and step.subworkflow is not None
            ]
            for step in (
                step for step in ready if step.kind is WorkflowStepKind.ROUTER
            ):
                state = task.steps[step.id]
                try:
                    if (
                        state.router_decision is not None
                        and state.router_decision.selected_candidate is not None
                    ):
                        candidate = state.router_decision.selected_candidate
                    else:
                        suggestion, decision, messages = await agent.prepare_router(
                            task=task,
                            step=step,
                            dependency_outputs=self._control.dependency_outputs(
                                task, step
                            ),
                        )
                        # Router 的模型建议和消息与普通 Skill 的决策一样写在当前任务。
                        # RouterCoordinator 仍会用静态 Rule/白名单过滤 suggestion，模型
                        # 从未直接获得选择分支或调用其它 workflow 的权限。
                        state.agent_decision = decision
                        task.agent_messages = (*task.agent_messages, *messages)
                        candidate = await router.resolve(
                            task,
                            step,
                            suggestion=suggestion,
                        )
                except Exception as exc:
                    _log_step_failure(
                        task=task,
                        step=step,
                        stage="router",
                        error=exc,
                        execution_id=state.execution_id,
                    )
                    state.status = StepStatus.FAILED
                    state.error = f"{type(exc).__name__}: {exc}"
                    state.updated_at = utc_now()
                    task.error = f"router {step.id} failed: {exc}"
                    self._control.refresh_summary_status(task)
                    return _AdvanceOutcome(
                        await self._fail_and_cancel_descendants(task)
                    )
                attempted.add(step.id)
                if candidate is None:
                    continue
                if state.router_decision is None:
                    raise RuntimeError(
                        f"router {step.id} selected a candidate without a decision"
                    )
                if candidate.is_skill:
                    skill_steps.append(
                        (step, RouterCoordinator.router_skill_step(step, candidate))
                    )
                else:
                    assert candidate.subworkflow is not None
                    subworkflow_steps.append(
                        (
                            RouterCoordinator.router_subworkflow_step(step, candidate),
                            candidate.subworkflow,
                        )
                    )
            # 同一波的所有实际 Handler 都先写入一个独立 execution token 与初始
            # lease，再统一持久化。CAS 输者会在此边界失败，因此绝不会调用 Handler。
            contexts: list[SkillExecutionContext] = []
            leases: list[ExecutionLease] = []
            for state_step, invoked_step in skill_steps:
                state = task.steps[state_step.id]
                self._control.cancel_step_interactions(
                    task, state, reason="step started a new skill attempt"
                )
                claim_at = utc_now()
                idempotency_key = workflow_step_idempotency_key(
                    task_id=task.id,
                    step_id=state_step.id,
                )
                if (
                    state.idempotency_key is not None
                    and state.idempotency_key != idempotency_key
                ):
                    raise WorkflowStateError(
                        f"step {state_step.id} has an invalid persisted idempotency key"
                    )
                state.status = StepStatus.RUNNING
                state.attempts += 1
                state.execution_id = str(uuid4())
                state.idempotency_key = idempotency_key
                state.attempt_started_at = claim_at
                state.started_at = state.started_at or claim_at
                state.last_heartbeat_at = claim_at
                state.lease_expires_at = claim_at + timedelta(
                    seconds=self._execution_policy.lease_seconds
                )
                state.updated_at = claim_at
                attempted.add(state_step.id)
                leases.append(
                    ExecutionLease(
                        step_id=state_step.id,
                        execution_id=state.execution_id,
                    )
                )

            for (state_step, invoked_step), lease in zip(
                skill_steps, leases, strict=True
            ):
                skill_definition = agent.skill_definition(
                    invoked_step.skill or "",
                    invoked_step.skill_version,
                )
                contexts.append(
                    SkillExecutionContext(
                        task=task.model_copy(deep=True),
                        step=invoked_step,
                        input_data=deepcopy(task.input_data),
                        dependency_outputs=self._control.dependency_outputs(
                            task, state_step
                        ),
                        # revise 产生的修改意见只注入固定反馈目标。该字段不进入业务
                        # input_data，也不会让 Handler 或 LLM 动态选择下一步骤。
                        revision_feedback=state.revision_feedback,
                        execution_id=lease.execution_id,
                        idempotency_key=task.steps[state_step.id].idempotency_key or "",
                        effect_ledger=SkillEffectLedger(
                            self._effect_ledger,
                            owner_id=owner_id,
                            task_id=task.id,
                            step_id=state_step.id,
                            execution_id=lease.execution_id,
                            side_effect=skill_definition.side_effect,
                        ),
                    )
                )

            children: list[TaskInstance] = []
            try:
                for step, target in subworkflow_steps:
                    state = task.steps[step.id]
                    child_definition = self._definitions.get(
                        target.workflow_namespace,
                        target.task_name,
                        target.definition_version,
                    )
                    decision, messages = await agent.prepare_subworkflow(
                        task=task,
                        step=step,
                        child_definition=child_definition,
                        dependency_outputs=self._control.dependency_outputs(task, step),
                    )
                    state.agent_decision = decision
                    task.agent_messages = (*task.agent_messages, *messages)
                    attempted.add(step.id)
                    if decision.action is not StepAgentAction.EXECUTE:
                        self._control.cancel_step_interactions(
                            task,
                            state,
                            reason="subworkflow agent requested additional input",
                        )
                        state.status = StepStatus.WAITING_INPUT
                        state.attempts += 1
                        state.input_requests = decision.input_requests
                        state.confirmation_request = None
                        state.error = None
                        state.updated_at = utc_now()
                        self._control.replace_step_interactions(task, step.id)
                        continue
                    # 子任务由编排器根据父任务冻结的定义与步骤引用构造，并在后续
                    # attach_children 中与父步骤 WAITING_CHILD 状态同一事务提交。传入的
                    # input_data 是 Agent 按 child Schema 生成的显式 handoff，不复制父
                    # 任务的 Agent history、Tool scope 或完整 input_data。
                    child = self._tree.new_child_task(
                        task,
                        step,
                        subworkflow=target,
                        input_data=decision.input_data,
                    )
                    self._control.cancel_step_interactions(
                        task, state, reason="step started a child workflow"
                    )
                    state.status = StepStatus.WAITING_CHILD
                    state.attempts += 1
                    state.started_at = state.started_at or utc_now()
                    state.updated_at = utc_now()
                    state.child_task_id = child.id
                    state.child_task_status = child.status
                    state.input_requests = ()
                    state.confirmation_request = None
                    state.error = None
                    children.append(child)
            except Exception as exc:
                # child handoff 的模型错误、Schema 拒绝或深度保护都属于本节点的
                # 受控执行失败；不启动同波尚未调用的 Skill，避免在已知无法完成的父
                # 任务下继续产生无必要的外部副作用。
                for step, _target in subworkflow_steps:
                    state = task.steps[step.id]
                    if state.child_task_id is None:
                        _log_step_failure(
                            task=task,
                            step=step,
                            stage="subworkflow_creation",
                            error=exc,
                            execution_id=state.execution_id,
                        )
                        self._control.cancel_step_interactions(
                            task, state, reason="subworkflow creation failed"
                        )
                        state.status = StepStatus.FAILED
                        state.error = str(exc)
                        state.updated_at = utc_now()
                task.error = str(exc)
                self._control.refresh_summary_status(task)
                return _AdvanceOutcome(await self._fail_and_cancel_descendants(task))

            if children:
                # 一次原子提交同时让父步骤进入 WAITING_CHILD 并创建所有同波子
                # 任务；不会留下孤儿或悬挂的 child ID。
                self._control.refresh_summary_status(task)
                task.updated_at = utc_now()
                task, stored_children = await self._repository.attach_children(
                    task,
                    expected_revision=task.revision,
                    children=tuple(children),
                )
                created_child_ids.extend(child.id for child in stored_children)
            elif skill_steps:
                # 没有子任务时沿用普通 Skill 的“先持久化 RUNNING，再调用”语义。
                task = await self._save(task)

            if not skill_steps:
                continue

            task, results, lease_lost = await self._execute_skill_wave(
                task,
                owner_id=owner_id,
                agent=agent,
                contexts=contexts,
                leases=tuple(leases),
            )
            if lease_lost:
                # 不写入 Handler 的结果：可能已被 cancel、过期回收或其它 worker 的
                # 围栏更新取代。当前调用只交还权威快照，下一次 advance 会在必要时
                # 以过期语义将遗留 RUNNING 收敛为 FAILED。
                await self._mark_execution_effects_unknown(
                    task,
                    owner_id=owner_id,
                    leases=tuple(leases),
                    reason="execution lease was lost before handler result commit",
                )
                current = await self._repository.get(
                    task.id,
                    owner_id=owner_id,
                    task_domain=task.task_domain,
                )
                return _AdvanceOutcome(
                    current or task,
                    tuple(created_child_ids),
                )
            for (step, invoked_step), result in zip(skill_steps, results, strict=True):
                state = task.steps[step.id]
                # `_clear_execution_lease()` 会按安全约束清除持久化 token；日志必须先冻结
                # 本轮 ID，才能把 Handler/协议失败与启动、心跳和 effect ledger 对齐。
                execution_id = state.execution_id
                state.updated_at = utc_now()
                self._clear_execution_lease(state)
                if isinstance(result, BaseException):
                    await self._mark_execution_effects_unknown(
                        task,
                        owner_id=owner_id,
                        leases=(
                            ExecutionLease(
                                step_id=step.id,
                                execution_id=execution_id or "",
                            ),
                        ),
                        reason=f"{type(result).__name__}: {result}",
                    )
                    _log_step_failure(
                        task=task,
                        step=invoked_step,
                        state_step_id=step.id,
                        stage="skill_execution",
                        error=result,
                        execution_id=execution_id,
                    )
                    self._control.cancel_step_interactions(
                        task, state, reason="skill execution failed"
                    )
                    state.status = StepStatus.FAILED
                    state.error = f"{type(result).__name__}: {result}"
                    task.error = f"step {step.id} failed: {result}"
                    continue
                # `WorkflowStepExecution` 是可替换执行器与 Engine 之间的提交协议。
                # Engine 必须根据版本化 `agent_mode` 独立复核形状：LLM 节点必须有
                # `StepAgentDecision`，直接节点则不得伪造决定或消息。若仅相信默认
                # `AgentStepExecutor`，远程 Worker 或自定义执行器就可能污染审计记录。
                try:
                    if invoked_step.agent_mode is StepAgentMode.REQUIRED:
                        if result.decision is None:
                            raise WorkflowAgentProtocolError(
                                f"LLM workflow step {invoked_step.id!r} returned "
                                "no agent decision"
                            )
                        agent.validate_execution_decision(
                            step=invoked_step,
                            decision=result.decision,
                        )
                    elif invoked_step.agent_mode is StepAgentMode.DISABLED:
                        if result.decision is not None or result.messages:
                            raise ValueError(
                                f"direct workflow step {invoked_step.id!r} must not "
                                "contain an agent decision or agent messages"
                            )
                    else:
                        raise ValueError(
                            f"unsupported workflow step agent mode: "
                            f"{invoked_step.agent_mode!r}"
                        )
                except Exception as exc:
                    _log_step_failure(
                        task=task,
                        step=invoked_step,
                        state_step_id=step.id,
                        stage="execution_contract",
                        error=exc,
                        execution_id=execution_id,
                    )
                    self._control.cancel_step_interactions(
                        task,
                        state,
                        reason="workflow step execution contract was rejected",
                    )
                    state.status = StepStatus.FAILED
                    state.error = f"{type(exc).__name__}: {exc}"
                    task.error = (
                        f"step {step.id} execution contract was rejected: {exc}"
                    )
                    continue
                # 只追加该 TaskInstance 自己的 Agent 消息。child 任务的消息会保存在
                # child.agent_messages，父步骤只在完成时接收 child 的结构化 output。
                # 直接节点的 messages 已被上面的契约检查限制为空，因此不会制造一条
                # 看似经过 LLM 的虚假审计历史。
                state.agent_decision = result.decision
                task.agent_messages = (*task.agent_messages, *result.messages)
                if (
                    result.decision is not None
                    and result.decision.action is StepAgentAction.SKIP
                ):
                    # `WorkflowAgent` 只有在 `invoked_step.allow_skip=True` 且模型通过
                    # 唯一 Tool 显式返回 SKIP 时才会生成该决定。此处仍以 Engine 持有的
                    # 版本化 DAG
                    # 作为最终授权边界：若替换执行器伪造 `SKIP`，上面的
                    # `validate_execution_decision()` 虽能校验 Tool scope，却不能替代
                    # 步骤可跳过策略，所以提交前必须再次检查定义。
                    if not invoked_step.allow_skip:
                        _log_step_failure(
                            task=task,
                            step=invoked_step,
                            state_step_id=step.id,
                            stage="skip_authorization",
                            error=WorkflowAgentProtocolError(
                                f"required workflow step {step.id!r} cannot be skipped"
                            ),
                            execution_id=execution_id,
                        )
                        self._control.cancel_step_interactions(
                            task,
                            state,
                            reason="required workflow step cannot be skipped",
                        )
                        state.status = StepStatus.FAILED
                        state.error = (
                            f"required workflow step {step.id!r} cannot be skipped"
                        )
                        task.error = f"step {step.id} failed: {state.error}"
                        continue
                    self._control.cancel_step_interactions(
                        task,
                        state,
                        reason="optional workflow step was skipped",
                    )
                    state.status = StepStatus.SKIPPED
                    state.output = {}
                    state.error = None
                    state.input_requests = ()
                    state.confirmation_request = None
                    state.review_request = None
                    # SKIPPED 表示 Handler 从未运行，不得在任务级输出中留下一个看似
                    # 成功的空对象。下游通过 dependency_statuses 和 StepExecution.status
                    # 明确区分“已执行但输出为空”与“未执行”。
                    task.output_data.pop(step.id, None)
                    continue
                state.output = deepcopy(result.result.output)
                state.error = None
                if result.result.input_requests:
                    state.status = StepStatus.WAITING_INPUT
                    state.input_requests = result.result.input_requests
                    state.confirmation_request = None
                    state.review_request = None
                    self._control.replace_step_interactions(task, step.id)
                elif result.result.confirmation_request is not None:
                    state.status = StepStatus.WAITING_CONFIRMATION
                    state.confirmation_request = result.result.confirmation_request
                    state.input_requests = ()
                    state.review_request = None
                    self._control.replace_step_interactions(task, step.id)
                elif result.result.review_request is not None:
                    if invoked_step.review_policy is None:
                        # Handler 不能通过返回 ReviewRequest 自行获得回退权限。反馈目标和
                        # 次数上限必须已经冻结在 TaskDefinition 的 WorkflowStep 中。
                        state.status = StepStatus.FAILED
                        state.error = (
                            f"step {step.id!r} returned a review request without "
                            "a review policy"
                        )
                        task.error = f"step {step.id} failed: {state.error}"
                        state.input_requests = ()
                        state.confirmation_request = None
                        state.review_request = None
                        continue
                    state.review_revision += 1
                    state.status = StepStatus.WAITING_REVIEW
                    state.input_requests = ()
                    state.confirmation_request = None
                    # Handler 只负责可见提示，候选 revision 必须由 Engine 单调分配。
                    # model_copy 保留冻结模型语义，同时覆盖 Handler 可能传入的默认 0。
                    state.review_request = result.result.review_request.model_copy(
                        update={"reviewed_revision": state.review_revision}
                    )
                    self._control.replace_step_interactions(task, step.id)
                else:
                    self._control.cancel_step_interactions(
                        task, state, reason="skill completed"
                    )
                    state.status = StepStatus.COMPLETED
                    state.input_requests = ()
                    state.confirmation_request = None
                    state.review_request = None
                    task.output_data[step.id] = deepcopy(result.result.output)

            self._control.refresh_summary_status(task)
            task.updated_at = utc_now()
            committed = await self._repository.commit_execution_outcome(
                task,
                leases=tuple(leases),
            )
            if committed is None:
                # 最后一次心跳之后到提交前仍可能刚好失租。条件提交未命中时不得用
                # 普通 save 重试，否则晚到的线程可覆盖超时/取消后的状态。
                current = await self._repository.get(
                    task.id,
                    owner_id=owner_id,
                    task_domain=task.task_domain,
                )
                return _AdvanceOutcome(
                    current or task,
                    tuple(created_child_ids),
                )
            task = committed
            if task.status is TaskStatus.FAILED:
                return _AdvanceOutcome(
                    await self._fail_and_cancel_descendants(task),
                    tuple(created_child_ids),
                )
            if task.status in {
                TaskStatus.WAITING_CONFIRMATION,
                TaskStatus.WAITING_REVIEW,
                TaskStatus.WAITING_SELECTION,
                TaskStatus.COMPLETED,
            }:
                wave_budget_exhausted = False
                break

        self._control.refresh_summary_status(task)
        if wave_budget_exhausted and task.status is TaskStatus.BLOCKED:
            # 波次预算只是一次调用的工作量上限；仍有可调度 PENDING 步骤时，任务
            # 应明确表示“下一次 advance 可以继续”，而不是诊断性的 BLOCKED。
            task.status = TaskStatus.READY
        if task.status is TaskStatus.FAILED:
            return _AdvanceOutcome(
                await self._fail_and_cancel_descendants(task),
                tuple(created_child_ids),
            )
        return _AdvanceOutcome(await self._save(task), tuple(created_child_ids))

    async def advance(
        self,
        task_id: str,
        *,
        owner_id: str,
        task_domain: str,
        interaction_responses: dict[str, WorkflowInteractionResponse] | None = None,
        max_waves: int = 32,
        max_task_transitions: int | None = None,
    ) -> TaskInstance:
        """将任务推进到下一个可持久化的稳定状态，并传播受管父子任务结果。

        使用时机：根任务创建后、用户回答一项 ``WorkflowInteraction`` 后、收到可用
        的 Router 建议后，或需要观察子任务完成结果时调用。目标任务若处于
        ``SUSPENDED``，必须先调用 ``resume``；若已经是终态，本方法只返回当前快照。
        用户答案只能通过
        ``interaction_responses={interaction_id: WorkflowInteractionResponse(...)}``
        提交。每项答复绑定一个持久化 ``interaction_id``，因此同一任务中的输入、
        确认和路由选择不会互相误消费；子任务答案必须使用子任务自身的 ID 提交。

        执行内容：引擎先在 ``owner_id`` 与 ``task_domain`` 的交集范围内读取目标快照，
        回收已经失联或超时的运行中步骤，精确消费本次交互答复，并同步直属子任务的
        状态。随后它以 CAS 和执行 lease 为边界按波次认领所有就绪步骤：同波 Skill
        并行执行，``SUBWORKFLOW`` 步骤与其子任务在同一原子提交中附着。外层使用
        持久化任务 ID 队列继续推进新建子任务，并在子任务状态改变后回写相应父步骤；
        单次传播量受 ``max_waves`` 和 ``max_task_transitions`` 限制。

        结果与后续：返回目标任务的最新权威快照。它可能已经 ``COMPLETED``、
        ``FAILED`` 或 ``CANCELLED``，也可能稳定在 ``WAITING_INPUT``、
        ``WAITING_CONFIRMATION``、``WAITING_SELECTION``、``WAITING_CHILD`` 或
        ``READY``。对于等待交互的结果，调用方应先读取
        ``get_pending_interactions``，再以返回的交互 ID 调用本方法或
        ``respond_to_interaction``；``READY`` 表示可在之后再次调用本方法继续推进。
        """

        if max_waves < 1:
            raise ValueError("max_waves must be at least 1")
        limit = (
            self._max_task_transitions
            if max_task_transitions is None
            else max_task_transitions
        )
        if limit < 1:
            raise ValueError("max_task_transitions must be at least 1")

        pending = deque([task_id])
        queued = {task_id}
        transitions = 0
        target_result: TaskInstance | None = None
        target_action_delivered = False
        while pending:
            if transitions >= limit:
                raise WorkflowStateError(
                    f"maximum task transitions reached ({limit}); continue the task in a later advance call"
                )
            current_id = pending.popleft()
            queued.remove(current_id)
            is_target = current_id == task_id
            # 同一根任务会在子任务创建或结束后再次入队。交互答复只能在首次处理
            # 目标任务时消费一次；父步骤回写时重复消费会破坏交互审计和幂等语义。
            deliver_target_action = is_target and not target_action_delivered
            outcome = await self._advance_one(
                current_id,
                owner_id=owner_id,
                task_domain=task_domain,
                interaction_responses=interaction_responses
                if deliver_target_action
                else None,
                max_waves=max_waves,
                require_active=deliver_target_action,
            )
            transitions += 1
            if is_target:
                target_result = outcome.task
                target_action_delivered = True

            for child_id in outcome.created_child_ids:
                if child_id not in queued:
                    pending.append(child_id)
                    queued.add(child_id)
            # 仅当父任务和父步骤都存在时才沿受管调用边回写。父步骤是区分任务树
            # 与一般任务关联的必要条件，也使子任务结果能精确投影回对应步骤。
            if (
                outcome.task.parent_task_id is not None
                and outcome.task.parent_step_id is not None
            ):
                parent_id = outcome.task.parent_task_id
                if parent_id not in queued:
                    pending.append(parent_id)
                    queued.add(parent_id)

        if target_result is None:
            # 队列至少含初始 task_id；此处仅作为静态分析与异常防御。
            raise RuntimeError("advance finished without processing the target task")
        return target_result

    async def respond_to_interaction(
        self,
        task_id: str,
        *,
        owner_id: str,
        task_domain: str,
        interaction_id: str,
        response: WorkflowInteractionResponse,
        max_waves: int = 32,
        max_task_transitions: int | None = None,
    ) -> TaskInstance:
        """以稳定交互 ID 回答一项跨轮请求，并继续推进该任务。

        使用时机：UI、Agent 或领域服务通过 ``get_pending_interactions`` 获得一项
        ``WorkflowInteraction`` 后调用。它适用于填写输入、批准/拒绝确认和选择
        Router 候选，不适用于直接修改任务快照或替代 ``suspend``、``resume``、
        ``cancel`` 等生命周期操作。

        执行内容：本方法将单个 ``interaction_id`` 和 ``response`` 封装为
        ``advance(interaction_responses=...)`` 的一次精确投递，由 ``advance`` 校验
        任务所有者、交互类别、待答状态和步骤前置条件，然后执行正常的波次调度。首次
        成功回答会保存规范化指纹；完全相同的顺序重放直接返回当前快照，并发重放若在
        CAS 边界冲突则重读一次权威快照再比较指纹。相同 ID 的不同回答仍明确失败。

        结果与后续：返回答复被消费后的目标任务快照。若同一步骤仍有其他待答交互，
        任务会继续等待；若所有前置条件均满足，则 Handler 或后续 DAG 步骤会在本次
        推进中继续执行。调用方应根据返回状态再次展示交互、继续 ``advance``，或
        结束本轮任务处理。幂等重放不会重复执行 Handler、Router 或下游步骤。
        """

        # 在进入完整 DAG 推进前先读取一次权威记录，可以让顺序到达的重复 Tool Call
        # 直接返回，而不必经历 RUNNING/CAS 边界。该预检查不是授权捷径：
        # `_load_required()` 仍同时校验 owner_id 与 task_domain，只有已保存指纹完全相同
        # 才视为成功；不同回答仍交给状态机返回冲突。
        current = await self._load_required(task_id, owner_id, task_domain)
        interaction = current.interactions.get(interaction_id)
        if interaction is None or interaction.task_id != current.id:
            raise WorkflowStateError(
                f"interaction is unavailable for task {current.id}: {interaction_id}"
            )
        if interaction.status is InteractionStatus.RESOLVED:
            if self._control.is_exact_resolved_replay(interaction, response):
                self._control.refresh_summary_status(current)
                return current
            if interaction.resolved_response_fingerprint is None:
                raise WorkflowStateError(
                    "resolved interaction has no response fingerprint and cannot "
                    f"be replayed: {interaction_id}"
                )
            raise WorkflowStateError(
                f"interaction response conflicts with resolved response: {interaction_id}"
            )
        if interaction.status is not InteractionStatus.PENDING:
            raise WorkflowStateError(f"interaction is not pending: {interaction_id}")

        try:
            return await self.advance(
                task_id,
                owner_id=owner_id,
                task_domain=task_domain,
                interaction_responses={interaction_id: response},
                max_waves=max_waves,
                max_task_transitions=max_task_transitions,
            )
        except TaskConflictError:
            # 同一 AIMessage 中的两个 Tool Call 可能都在预检查时看到 PENDING。第一个
            # 调用通过 CAS 保存回答后，第二个调用会在保存边界收到 TaskConflictError。
            # 此时只重读一次最新快照并比较持久化指纹：若第一个调用提交的是完全相同
            # 回答，第二个调用获得幂等成功；若是其它并发变更或不同回答，保留原冲突。
            latest = await self._load_required(task_id, owner_id, task_domain)
            latest_interaction = latest.interactions.get(interaction_id)
            if (
                latest_interaction is not None
                and self._control.is_exact_resolved_replay(
                    latest_interaction, response
                )
            ):
                self._control.refresh_summary_status(latest)
                return latest
            raise

    async def suspend(
        self,
        task_id: str,
        *,
        owner_id: str,
        task_domain: str,
        reason: str = "",
    ) -> TaskInstance:
        """原子暂停一个任务及其所有未终态的受管子任务。

        使用时机：用户希望暂时离开当前任务、等待外部条件或切换处理优先级，但
        仍计划稍后继续时调用。它不能用于终态任务；如果任务不再需要，应调用
        ``cancel``，而不是暂停后遗忘。

        执行内容：引擎读取目标所在的受管任务树，将其中每个未终态快照统一标为
        ``SUSPENDED``，清空任务级待展示交互投影，并记录目标提供的暂停原因以及
        子任务由哪个祖先触发暂停。该操作不启动任何新的 Skill，不删除步骤、输入
        或持久化交互审计记录，也不自动补偿已经发生的外部副作用。

        结果与后续：返回目标任务已保存的 ``SUSPENDED`` 快照。之后对该目标直接
        调用 ``advance`` 会被拒绝；需要先调用 ``resume``。``resume`` 只恢复指定
        任务，因此若整棵树都要继续，调用方必须按业务需要显式恢复相应的子任务，
        再调用 ``advance`` 重建等待投影或继续执行。
        """

        task = await self._load_required(task_id, owner_id, task_domain)
        if task.status.terminal:
            raise WorkflowStateError("terminal task cannot be suspended")
        subtree = await self._tree.managed_subtree(task)
        to_save: list[TaskInstance] = []
        for item in subtree:
            if item.status.terminal:
                continue
            item.status = TaskStatus.SUSPENDED
            item.pending_inputs = ()
            item.pending_selections = ()
            item.pending_interactions = ()
            item.suspension_reason = (
                reason
                if item.id == task.id
                else f"suspended by ancestor task {task.id}"
            )
            to_save.append(item)
        stored = await self._save_many(to_save)
        return next(item for item in stored if item.id == task.id)

    async def resume(
        self, task_id: str, *, owner_id: str, task_domain: str
    ) -> TaskInstance:
        """解除一个指定任务的暂停，使其重新具备被推进的资格。

        使用时机：仅当任务当前为 ``SUSPENDED``，且调用方确认可以继续处理时调用。
        暂停传播到子任务后，本方法不会自动恢复它们；这样可以让业务层先恢复父任务
        查看状态，再决定哪些子任务仍应继续。

        执行内容：引擎在所有者范围内读取任务，校验其确为 ``SUSPENDED``，将该任务
        的汇总状态改为 ``READY``，清除暂停原因，并通过 CAS 保存。它不会执行 Skill、
        消费交互答复或重试任何步骤。

        结果与后续：返回已保存的 ``READY`` 快照。调用方随后应调用 ``advance``：
        引擎会重新汇总步骤状态，恢复为需要的等待状态、同步已完成子任务，或继续
        调度就绪步骤。若有子任务仍暂停，须对其分别调用本方法后才能继续执行。
        """

        task = await self._load_required(task_id, owner_id, task_domain)
        if task.status is not TaskStatus.SUSPENDED:
            raise WorkflowStateError("only a suspended task can be resumed")
        task.status = TaskStatus.READY
        task.suspension_reason = None
        return await self._save(task)

    async def cancel(
        self,
        task_id: str,
        *,
        owner_id: str,
        task_domain: str,
        reason: str = "",
    ) -> TaskInstance:
        """永久取消一个任务及其全部未终态的受管子任务。

        使用时机：用户明确放弃任务、业务前置条件不再成立，或需要终止整棵任务树
        时调用。对已经处于终态的任务调用是幂等的，会直接返回现有快照；如果只是
        暂时停止处理，应使用 ``suspend``，以便之后还能恢复。

        执行内容：引擎遍历目标所在的受管任务树，取消每个未终态步骤仍待答的交互，
        将任务写为 ``CANCELLED`` 并保存取消原因，然后把已成功且声明补偿方案的
        外部 effect 标记为需要人工处理。它不会替调用方撤销已经发送给外部提供方的
        请求，也不会自动执行补偿。当直接取消一个子任务时，引擎还会沿父任务队列
        回写，使依赖该子任务的父步骤和必要祖先按失败语义收敛。

        结果与后续：返回目标任务的 ``CANCELLED`` 快照；受管后代也不再可推进，待答
        交互会显示为已取消。调用方应根据 effect 账本安排人工或领域层补偿，并停止
        对该任务调用 ``advance``、``resume`` 或提交新的交互答复；若需要重新办理，
        应调用 ``start`` 创建一个全新的根任务。
        """

        task = await self._load_required(task_id, owner_id, task_domain)
        if task.status.terminal:
            return task
        subtree = await self._tree.managed_subtree(task)
        to_save: list[TaskInstance] = []
        for item in subtree:
            if item.status.terminal:
                continue
            for state in item.steps.values():
                self._control.cancel_step_interactions(
                    item,
                    state,
                    reason=reason or f"cancelled by ancestor task {task.id}",
                )
            item.status = TaskStatus.CANCELLED
            item.pending_inputs = ()
            item.pending_selections = ()
            item.pending_interactions = ()
            item.error = reason or f"cancelled by ancestor task {task.id}"
            to_save.append(item)
        stored = await self._save_many(to_save)
        cancelled = next(item for item in stored if item.id == task.id)
        await self._require_compensation_for_tasks(
            stored,
            reason=reason or f"cancelled by ancestor task {task.id}",
        )

        # 直接取消子任务时，其父步骤必须转为失败，并取消该父任务的其余子分支。
        # 使用同一无递归队列的推进路径完成这项投影；目标已终态，因此不会运行
        # 任何新的 Skill。
        if (
            cancelled.parent_task_id is not None
            and cancelled.parent_step_id is not None
        ):
            pending = deque([cancelled.parent_task_id])
            seen: set[str] = set()
            transitions = 0
            while pending:
                if transitions >= self._max_task_transitions:
                    raise WorkflowStateError(
                        "maximum task transitions reached while propagating cancellation"
                    )
                parent_id = pending.popleft()
                if parent_id in seen:
                    continue
                seen.add(parent_id)
                outcome = await self._advance_one(
                    parent_id,
                    owner_id=owner_id,
                    task_domain=task_domain,
                    interaction_responses=None,
                    max_waves=1,
                    require_active=False,
                )
                transitions += 1
                if (
                    outcome.task.parent_task_id is not None
                    and outcome.task.parent_step_id is not None
                ):
                    pending.append(outcome.task.parent_task_id)
        return cancelled
