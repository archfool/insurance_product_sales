"""工作流任务仓储契约及进程内实现。

工作流引擎只依赖本文件定义的 ``TaskRepository``，从而不会把内存、SQL
或其他存储后端的细节带入任务状态机。所有读取都必须以 ``owner_id`` 与
``task_domain`` 的交集为作用域：任务 ID 仅是定位符，不能单独构成访问权限；同一
owner 也不能借已知 ID 越过垂直领域边界。仓储还负责实现 ``TaskInstance.revision``
的比较并交换（CAS）语义，避免两个并发对话轮次在不知情的情况下互相覆盖状态。
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import UTC, datetime

from business_platform.workflows.models import (
    StepStatus,
    TaskInstance,
    TaskStatus,
    WorkflowTaskFocus,
    utc_now,
)


class TaskConflictError(RuntimeError):
    """任务创建或保存无法满足原子性／乐观锁约束时抛出。

    对 ``save`` 而言，任务不存在、任务属于其他所有者、或当前 revision
    已被其他写入方推进，都会表现为同一种冲突。调用方不应通过异常内容
    推断其他所有者是否拥有某个任务；如需重试，应在自身 ``owner_id``
    作用域内重新读取最新快照。
    """


@dataclass(frozen=True, slots=True)
class TaskListCursor:
    """按 ``updated_at DESC, id DESC`` 翻页时使用的不透明位置标记。"""

    updated_at: datetime
    task_id: str


@dataclass(frozen=True, slots=True)
class TaskListPage:
    """任务列表的一页不可变快照及其下一页位置。"""

    tasks: tuple[TaskInstance, ...]
    next_cursor: TaskListCursor | None = None


@dataclass(frozen=True, slots=True)
class ExecutionLeaseHeartbeat:
    """某个 RUNNING 步骤的一次执行归属续约请求。"""

    step_id: str
    execution_id: str
    heartbeat_at: datetime
    lease_expires_at: datetime


@dataclass(frozen=True, slots=True)
class ExecutionLease:
    """一个正在执行的步骤所持有的 fencing token。

    ``execution_id`` 仅在该次实际 Handler 调用期间有效。完成结果必须同时携带
    这个 token，Repository 才会接受写回；这会阻止超时、取消或已失租的旧 worker
    用晚到结果覆盖较新的快照。
    """

    step_id: str
    execution_id: str


@dataclass(frozen=True, slots=True)
class ExecutionLeaseRenewal:
    """一次批量心跳后的当前快照及逐 lease 的续约结果。"""

    task: TaskInstance
    renewed_leases: tuple[ExecutionLease, ...]


def _as_utc(value: datetime) -> datetime:
    """兼容 SQLite/旧 payload 的无时区时间，并统一按 UTC 比较。"""

    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def validate_attached_children(
    parent: TaskInstance, children: tuple[TaskInstance, ...]
) -> None:
    """验证 ``attach_children`` 的父快照和 child 谱系完全对应。

    Repository 的原子性只能保证“父快照和 child 同时落库”；调用方仍可能把一个
    任意带 ``parent_task_id`` 的任务塞进这次提交。每个 child 必须由父任务中实际
    处于 ``WAITING_CHILD`` 的步骤引用，并继承同一个根任务与下一层深度，才能参与
    后续的树查询、暂停、取消和失败传播。
    """

    ids = [child.id for child in children]
    if len(ids) != len(set(ids)):
        raise ValueError("child task ids must be unique")
    for child in children:
        if child.owner_id != parent.owner_id:
            raise ValueError("child task owner must match parent owner")
        if child.task_domain != parent.task_domain:
            # ``workflow_namespace`` 可以因为调用公共 Subworkflow 而不同，但运行时
            # ``task_domain`` 必须继承根任务。否则一次树级暂停或交互查询会遗漏 child。
            raise ValueError("child task domain must match parent task domain")
        if child.parent_task_id != parent.id or child.parent_step_id is None:
            raise ValueError("child task must reference parent task and parent step")
        state = parent.steps.get(child.parent_step_id)
        if state is None:
            raise ValueError(
                f"child task references an unknown parent step: {child.parent_step_id}"
            )
        if state.status is not StepStatus.WAITING_CHILD:
            raise ValueError(
                f"parent step is not waiting for a child: {child.parent_step_id}"
            )
        if state.child_task_id != child.id:
            raise ValueError(
                f"parent step does not reference child task: {child.parent_step_id}"
            )
        if child.root_task_id != parent.root_task_id:
            raise ValueError("child task root must match parent root")
        if child.depth != parent.depth + 1:
            raise ValueError("child task depth must be exactly parent depth plus one")


class TaskRepository(ABC):
    """工作流引擎使用的任务持久化契约。

    实现必须满足以下跨后端不变量：

    * 读取、列举及更新均按所有者和任务领域隔离；任一条件不匹配时不能暴露内容。
    * ``save`` 是以 ``(task.id, task.owner_id, expected_revision)`` 为条件的
      原子比较并交换；成功后返回 revision 恰好加一的快照。
    * 返回给调用方的是与存储解耦的任务快照，调用方随后修改该对象不能绕过
      ``save`` 直接改变已持久化状态。

    ``TaskRepository`` 不决定工作流状态如何推进，也不自动合并冲突；这些
    语义由 ``WorkflowEngine`` 和上层调用方负责。
    """

    @abstractmethod
    async def create(self, task: TaskInstance) -> TaskInstance:
        """原子地创建任务，并保留传入任务的初始 revision。

        同一任务 ID 已存在时必须抛出 :class:`TaskConflictError`。创建成功后
        返回独立快照；通常新建任务的 revision 为 ``0``，但仓储不擅自改写
        调用方提供的初始值。
        """

        ...

    @abstractmethod
    async def get(
        self, task_id: str, *, owner_id: str, task_domain: str
    ) -> TaskInstance | None:
        """在指定所有者与任务领域的交集作用域内获取任务快照。

        任务不存在、属于其他所有者或属于其他任务领域都返回 ``None``。这使调用方
        无法用已知或猜测的任务 ID 枚举其他租户或垂直领域的数据。
        """

        ...

    @abstractmethod
    async def get_many(
        self,
        task_ids: tuple[str, ...],
        *,
        owner_id: str,
        task_domain: str,
    ) -> dict[str, TaskInstance]:
        """按 owner 与 task_domain 批量读取已知 ID。"""

        ...

    @abstractmethod
    async def list_tree(
        self, root_task_id: str, *, owner_id: str, task_domain: str
    ) -> list[TaskInstance]:
        """在领域隔离范围内读取同一 root 的任务快照。"""

        ...

    @abstractmethod
    async def save(self, task: TaskInstance, *, expected_revision: int) -> TaskInstance:
        """以乐观锁原子保存任务，并返回 revision 加一后的快照。

        ``expected_revision`` 是调用方读取到的版本，通常等于
        ``task.revision``。仅当同一所有者的当前版本仍等于该值时才可写入；
        任一条件不成立均抛出 :class:`TaskConflictError`，且不得留下部分更新。
        仓储不会静默重读、重试或合并并发修改。
        """

        ...

    @abstractmethod
    async def attach_children(
        self,
        parent: TaskInstance,
        *,
        expected_revision: int,
        children: tuple[TaskInstance, ...],
    ) -> tuple[TaskInstance, tuple[TaskInstance, ...]]:
        """原子保存已关联子任务的父快照，并创建全部子任务。

        ``parent`` 必须已在对应步骤中写入每个 child ID；所有 ``children`` 必须
        属于同一 owner，且其 ``parent_task_id`` 指向 ``parent.id``。成功时父任务
        revision 恰好加一、每个子任务保留其初始 revision，并且调用方不会观察到
        “子任务已创建但父步骤尚未关联”或反向的部分状态。
        """

        ...

    @abstractmethod
    async def save_many(
        self, tasks: tuple[TaskInstance, ...]
    ) -> tuple[TaskInstance, ...]:
        """以各任务自身 revision 为 CAS 条件，原子保存一组任务快照。

        任一任务不存在、owner 不匹配或 revision 已变化时，整组更新均不得提交。
        该接口用于暂停、取消等必须一致传播到整棵已关联任务树的生命周期操作。
        """

        ...

    @abstractmethod
    async def renew_execution_leases(
        self,
        task_id: str,
        *,
        owner_id: str,
        task_domain: str,
        heartbeats: tuple[ExecutionLeaseHeartbeat, ...],
    ) -> ExecutionLeaseRenewal | None:
        """原子续约仍由同一 execution_id 持有的 RUNNING 步骤。

        成功续约只更新当前物化快照与 revision，不追加完整审计事件；没有任一
        可续约 lease 时返回 ``None``，从而让旧 worker 停止继续心跳。返回值显式
        列出续约成功的每个 token，调用方不得因为同批另一个步骤成功续约而继续
        使用已失效的 execution_id。
        """

        ...

    @abstractmethod
    async def commit_execution_outcome(
        self,
        task: TaskInstance,
        *,
        leases: tuple[ExecutionLease, ...],
    ) -> TaskInstance | None:
        """以未过期 lease 和 execution_id 为围栏，原子提交一次 Skill 波次结果。

        ``task`` 是调用方基于最近一次心跳快照更新得到的目标状态。只有所有
        ``leases`` 仍处于 ``RUNNING``、token 完全匹配且尚未到期时，Repository 才
        会保存该结果并写入一条正常状态审计事件。返回 ``None`` 表示某个 worker
        已失租、任务已被暂停/取消，或 CAS 已被其他写入推进；调用方必须丢弃晚到
        结果，绝不能重放 Handler 或覆写当前状态。
        """

        ...

    @abstractmethod
    async def list(
        self,
        *,
        owner_id: str,
        task_domain: str,
        subject_id: str | None = None,
        thread_id: str | None = None,
    ) -> list[TaskInstance]:
        """列出指定所有者和任务领域的快照，并可按主体和线程交集筛选。

        ``None`` 表示不对对应字段增加筛选条件，而不是筛选数据库中的 NULL。
        结果按 ``updated_at`` 倒序、再按任务 ID 倒序排列，以便分页或展示层在
        时间相同的情况下仍得到确定性顺序。
        """

        ...

    @abstractmethod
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
        """按最近更新时间分页列出任务，返回下一页所需的游标。"""

        ...


class TaskFocusRepository(ABC):
    """按 owner、task_domain 与宿主会话范围保存任务焦点的契约。

    焦点是 UI/Agent 的导航状态，不属于 TaskInstance 的 DAG 执行快照，因此不应通过
    ``TaskRepository.save`` 与步骤状态混在一起。实现采用最后一次显式切换获胜的语义；
    调用 ``WorkflowEngine.set_focus`` 前会先验证目标任务属于同一 owner 和
    task_domain。若焦点键缺少 task_domain，同一 thread 中后选择的其它垂直领域任务会
    覆盖当前领域焦点，使下一轮回答可能投递到错误任务。
    """

    @abstractmethod
    async def get(
        self, *, owner_id: str, task_domain: str, scope_id: str
    ) -> WorkflowTaskFocus | None:
        """在 owner 与 task_domain 范围内读取会话焦点。"""

        ...

    @abstractmethod
    async def set(self, focus: WorkflowTaskFocus) -> WorkflowTaskFocus:
        """原子创建或替换一个会话焦点，并返回隔离快照。"""

        ...

    @abstractmethod
    async def clear(self, *, owner_id: str, task_domain: str, scope_id: str) -> None:
        """清除一个会话焦点；不存在时也视为成功。"""

        ...


class InMemoryTaskFocusRepository(TaskFocusRepository):
    """用于本地开发的进程内焦点存储。

    生产环境应使用 ``SqlTaskFocusRepository``，使用户切换的 child/父任务焦点能跨
    进程与对话轮次保留。该实现与内存任务仓储一样仅适合单进程临时状态。
    """

    def __init__(self) -> None:
        # 三元组键与 SQL 复合主键保持一致，确保内存和生产后端不会出现不同焦点语义。
        self._focuses: dict[tuple[str, str, str], WorkflowTaskFocus] = {}
        self._lock = asyncio.Lock()

    async def get(
        self, *, owner_id: str, task_domain: str, scope_id: str
    ) -> WorkflowTaskFocus | None:
        async with self._lock:
            focus = self._focuses.get((owner_id, task_domain, scope_id))
            return focus.model_copy(deep=True) if focus is not None else None

    async def set(self, focus: WorkflowTaskFocus) -> WorkflowTaskFocus:
        async with self._lock:
            stored = focus.model_copy(deep=True)
            self._focuses[(stored.owner_id, stored.task_domain, stored.scope_id)] = (
                stored
            )
            return stored.model_copy(deep=True)

    async def clear(self, *, owner_id: str, task_domain: str, scope_id: str) -> None:
        async with self._lock:
            self._focuses.pop((owner_id, task_domain, scope_id), None)


class InMemoryTaskRepository(TaskRepository):
    """用于测试和 ``database.backend=memory`` 的进程内仓储。

    单个 ``asyncio.Lock`` 将“读取当前版本 → 校验 → 替换快照”串行化，模拟
    SQL 后端的原子 CAS。它只在当前 Python 进程和当前事件循环中有效；数据
    不会持久化，也不能协调多进程或多实例写入，因此不适合作为需要恢复能力的
    生产存储。
    """

    def __init__(self) -> None:
        self._tasks: dict[str, TaskInstance] = {}
        # 任务字典中的对象是唯一的内部权威副本。所有访问路径均在该锁下完成
        # 查找、所有者检查和版本比较，避免 await 切换造成检查与写入间的竞争。
        self._lock = asyncio.Lock()

    async def create(self, task: TaskInstance) -> TaskInstance:
        """存入深拷贝，防止调用方继续修改 ``task`` 影响内部状态。"""

        async with self._lock:
            if task.id in self._tasks:
                raise TaskConflictError(f"task already exists: {task.id}")
            # 入库副本和返回副本分开创建；即使调用方修改返回值，也无法修改
            # ``_tasks`` 中的权威快照。
            stored = task.model_copy(deep=True)
            self._tasks[stored.id] = stored
            return stored.model_copy(deep=True)

    async def get(
        self, task_id: str, *, owner_id: str, task_domain: str
    ) -> TaskInstance | None:
        """在复制前完成 owner 与 task_domain 检查。"""

        async with self._lock:
            task = self._tasks.get(task_id)
            if (
                task is None
                or task.owner_id != owner_id
                or task.task_domain != task_domain
            ):
                return None
            return task.model_copy(deep=True)

    async def get_many(
        self,
        task_ids: tuple[str, ...],
        *,
        owner_id: str,
        task_domain: str,
    ) -> dict[str, TaskInstance]:
        """在一次锁定读取中返回同一 owner 与 task_domain 的独立快照。"""

        if not task_ids:
            return {}
        requested = set(task_ids)
        async with self._lock:
            return {
                task_id: task.model_copy(deep=True)
                for task_id in requested
                if (task := self._tasks.get(task_id)) is not None
                and task.owner_id == owner_id
                and task.task_domain == task_domain
            }

    async def list_tree(
        self, root_task_id: str, *, owner_id: str, task_domain: str
    ) -> list[TaskInstance]:
        """读取同一任务领域和 root 的快照。"""

        async with self._lock:
            tasks = [
                task.model_copy(deep=True)
                for task in self._tasks.values()
                if task.owner_id == owner_id
                and task.task_domain == task_domain
                and task.root_task_id == root_task_id
            ]
        return sorted(tasks, key=lambda item: (item.depth, item.created_at, item.id))

    async def save(self, task: TaskInstance, *, expected_revision: int) -> TaskInstance:
        """在同一临界区内执行所有者检查、版本检查和 revision 递增。"""

        async with self._lock:
            current = self._tasks.get(task.id)
            # 不把“不存在”和“属于其他 owner”拆成不同错误，防止写接口被用来
            # 探测其他所有者的任务 ID。
            if (
                current is None
                or current.owner_id != task.owner_id
                or current.task_domain != task.task_domain
            ):
                raise TaskConflictError(f"task does not exist for owner: {task.id}")
            if current.revision != expected_revision:
                raise TaskConflictError(
                    f"task {task.id} revision changed: expected {expected_revision}, current {current.revision}"
                )
            # revision 的来源是 CAS 条件而非传入对象的字段：这与 SQL 的
            # ``WHERE revision = expected_revision`` 语义保持一致。
            stored = task.model_copy(
                deep=True, update={"revision": expected_revision + 1}
            )
            self._tasks[stored.id] = stored
            return stored.model_copy(deep=True)

    async def attach_children(
        self,
        parent: TaskInstance,
        *,
        expected_revision: int,
        children: tuple[TaskInstance, ...],
    ) -> tuple[TaskInstance, tuple[TaskInstance, ...]]:
        """在一把锁下完成父 CAS 与全部子任务创建。"""

        validate_attached_children(parent, children)
        async with self._lock:
            current = self._tasks.get(parent.id)
            if (
                current is None
                or current.owner_id != parent.owner_id
                or current.task_domain != parent.task_domain
            ):
                raise TaskConflictError(f"task does not exist for owner: {parent.id}")
            if current.revision != expected_revision:
                raise TaskConflictError(
                    f"task {parent.id} revision changed: expected {expected_revision}, current {current.revision}"
                )
            duplicate = next(
                (child.id for child in children if child.id in self._tasks), None
            )
            if duplicate is not None:
                raise TaskConflictError(f"task already exists: {duplicate}")

            stored_parent = parent.model_copy(
                deep=True, update={"revision": expected_revision + 1}
            )
            stored_children = tuple(child.model_copy(deep=True) for child in children)
            self._tasks[stored_parent.id] = stored_parent
            for child in stored_children:
                self._tasks[child.id] = child
            return (
                stored_parent.model_copy(deep=True),
                tuple(child.model_copy(deep=True) for child in stored_children),
            )

    async def save_many(
        self, tasks: tuple[TaskInstance, ...]
    ) -> tuple[TaskInstance, ...]:
        """在同一锁内验证并提交一组 CAS 更新，避免树状态部分传播。"""

        if not tasks:
            return ()
        ids = [task.id for task in tasks]
        if len(ids) != len(set(ids)):
            raise ValueError("tasks passed to save_many must have unique ids")
        async with self._lock:
            for task in tasks:
                current = self._tasks.get(task.id)
                if (
                    current is None
                    or current.owner_id != task.owner_id
                    or current.task_domain != task.task_domain
                ):
                    raise TaskConflictError(f"task does not exist for owner: {task.id}")
                if current.revision != task.revision:
                    raise TaskConflictError(
                        f"task {task.id} revision changed: expected {task.revision}, current {current.revision}"
                    )
            stored = tuple(
                task.model_copy(deep=True, update={"revision": task.revision + 1})
                for task in tasks
            )
            for task in stored:
                self._tasks[task.id] = task
            return tuple(task.model_copy(deep=True) for task in stored)

    async def renew_execution_leases(
        self,
        task_id: str,
        *,
        owner_id: str,
        task_domain: str,
        heartbeats: tuple[ExecutionLeaseHeartbeat, ...],
    ) -> ExecutionLeaseRenewal | None:
        """在一把锁内续约匹配且尚未到期的 lease，不产生审计快照。"""

        if not heartbeats:
            return None
        async with self._lock:
            current = self._tasks.get(task_id)
            if (
                current is None
                or current.owner_id != owner_id
                or current.task_domain != task_domain
                or current.status.terminal
                or current.status is TaskStatus.SUSPENDED
            ):
                return None
            stored = current.model_copy(deep=True)
            now = utc_now()
            renewed: list[ExecutionLease] = []
            for heartbeat in heartbeats:
                state = stored.steps.get(heartbeat.step_id)
                lease_expires_at = state.lease_expires_at if state is not None else None
                heartbeat_at = _as_utc(heartbeat.heartbeat_at)
                requested_expiry = _as_utc(heartbeat.lease_expires_at)
                if (
                    state is None
                    or state.status is not StepStatus.RUNNING
                    or state.execution_id != heartbeat.execution_id
                    # 不允许晚到心跳在当前 lease 已过期后“复活”旧 worker。
                    or lease_expires_at is None
                    or _as_utc(lease_expires_at) <= now
                    or requested_expiry <= now
                    or requested_expiry <= heartbeat_at
                ):
                    continue
                state.last_heartbeat_at = heartbeat_at
                state.lease_expires_at = requested_expiry
                state.updated_at = now
                renewed.append(
                    ExecutionLease(
                        step_id=heartbeat.step_id,
                        execution_id=heartbeat.execution_id,
                    )
                )
            if not renewed:
                return None
            stored.revision = current.revision + 1
            self._tasks[stored.id] = stored
            return ExecutionLeaseRenewal(
                task=stored.model_copy(deep=True),
                renewed_leases=tuple(renewed),
            )

    async def commit_execution_outcome(
        self,
        task: TaskInstance,
        *,
        leases: tuple[ExecutionLease, ...],
    ) -> TaskInstance | None:
        """只接受仍拥有全部未过期 token 的 worker 的最终写回。"""

        if not leases:
            raise ValueError("execution outcome requires at least one lease")
        async with self._lock:
            current = self._tasks.get(task.id)
            if (
                current is None
                or current.owner_id != task.owner_id
                or current.task_domain != task.task_domain
                or current.revision != task.revision
                or current.status.terminal
                or current.status is TaskStatus.SUSPENDED
            ):
                return None
            now = utc_now()
            for lease in leases:
                state = current.steps.get(lease.step_id)
                if (
                    state is None
                    or state.status is not StepStatus.RUNNING
                    or state.execution_id != lease.execution_id
                    or state.lease_expires_at is None
                    or _as_utc(state.lease_expires_at) <= now
                ):
                    return None
            stored = task.model_copy(
                deep=True, update={"revision": current.revision + 1}
            )
            self._tasks[stored.id] = stored
            return stored.model_copy(deep=True)

    async def list(
        self,
        *,
        owner_id: str,
        task_domain: str,
        subject_id: str | None = None,
        thread_id: str | None = None,
    ) -> list[TaskInstance]:
        """在锁内取得隔离快照，再在锁外执行确定性排序。"""

        async with self._lock:
            # ``None`` 是“忽略该筛选器”，因此此接口不能用于只查询
            # ``subject_id is None`` 或 ``thread_id is None`` 的任务。
            tasks = [
                task.model_copy(deep=True)
                for task in self._tasks.values()
                if task.owner_id == owner_id
                and task.task_domain == task_domain
                and (subject_id is None or task.subject_id == subject_id)
                and (thread_id is None or task.thread_id == thread_id)
            ]
        # 排序无需持有锁：上面的深拷贝已经固定了本次读取的观察快照，也缩短了
        # 其他协程等待写锁的时间。
        return sorted(tasks, key=lambda item: (item.updated_at, item.id), reverse=True)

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
        """在内存快照上实现与 SQL 后端相同的 seek pagination 语义。"""

        if page_size < 1:
            raise ValueError("page_size must be at least 1")
        tasks = await self.list(
            owner_id=owner_id,
            task_domain=task_domain,
            subject_id=subject_id,
            thread_id=thread_id,
        )
        if cursor is not None:
            boundary = (cursor.updated_at, cursor.task_id)
            tasks = [task for task in tasks if (task.updated_at, task.id) < boundary]
        visible = tuple(tasks[:page_size])
        next_cursor = (
            TaskListCursor(
                updated_at=visible[-1].updated_at,
                task_id=visible[-1].id,
            )
            if len(tasks) > page_size and visible
            else None
        )
        return TaskListPage(tasks=visible, next_cursor=next_cursor)
