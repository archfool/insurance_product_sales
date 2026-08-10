"""持久化工作流任务实例和审计事件的 SQL 实现。

SQL 后端同时维护两类数据：``business_workflow_tasks`` 保存每个任务的当前物化快照，
便于按 owner、subject 或 thread 快速读取；``business_workflow_task_events`` 只追加每次
创建或成功状态变更后的完整快照，供审计和故障排查。两张表由同一事务写入，
而当前快照更新通过 revision 条件实现乐观锁。

Convergence 在这套基础上增加 Supervisor/Workflow Run 血缘、Node child iteration 和
Evaluator lease 围栏。关键关联既保存在完整 payload 中，也物化成可唯一约束的列；
否则数据库无法在两个进程并发时阻止同一 iteration 出现重复 child/Run，而只靠 Python
预检查仍会留下竞争窗口。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import (
    JSON,
    DateTime,
    Index,
    Integer,
    String,
    Text,
    and_,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from business_platform.persistence.base import Base
from business_platform.workflows.models import (
    StepStatus,
    TaskExecutionKind,
    TaskInstance,
    TaskStatus,
    WorkflowTaskFocus,
    utc_now,
)
from business_platform.workflows.repository import (
    EvaluationLease,
    EvaluationLeaseHeartbeat,
    EvaluationLeaseRenewal,
    ExecutionLease,
    ExecutionLeaseHeartbeat,
    ExecutionLeaseRenewal,
    TaskConflictError,
    TaskFocusRepository,
    TaskListCursor,
    TaskListPage,
    TaskRepository,
    evaluation_loop_for,
    validate_attached_children,
    validate_task_identity_unchanged,
    validate_workflow_run,
)


def _as_utc(value: datetime) -> datetime:
    """兼容 SQLite 返回的无时区值，并统一按 UTC 比较 lease 时间。"""

    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


class WorkflowTaskRow(Base):
    """``business_workflow_tasks`` 中每个任务的当前物化快照。

    ``payload_json`` 保存完整的 ``TaskInstance``，以免每次模型字段演进都要求
    增加关系列；常用于访问控制、筛选、排序和 CAS 的字段同时单独物化为列。查询
    和更新必须以 ``owner_id`` 与 ``task_domain`` 为条件，因此任务 ID 是全局定位符，
    而不是跨 owner 或跨垂直领域的访问凭据。
    """

    __tablename__ = "business_workflow_tasks"
    __table_args__ = (
        # 两个复合索引对应 Repository 的 owner 必选查询和两种可选范围；末尾
        # ``updated_at`` 让数据库能更高效地支持“最近更新优先”的访问模式。
        Index(
            "ix_business_workflow_task_owner_domain_subject",
            "owner_id",
            "task_domain",
            "subject_id",
            "updated_at",
        ),
        Index(
            "ix_business_workflow_task_owner_domain_thread",
            "owner_id",
            "task_domain",
            "thread_id",
            "updated_at",
        ),
        Index(
            "ix_business_workflow_task_owner_domain_root",
            "owner_id",
            "task_domain",
            "root_task_id",
            "updated_at",
        ),
        # 普通 Subworkflow 的 parent_iteration 是 NULL。若把它直接放进普通唯一索引，
        # SQLite/PostgreSQL 会把多个 NULL 当作互不相同，从而允许同一父步骤重复创建 child。
        # 这个部分索引只覆盖普通 child，并按父任务与父步骤保持唯一。
        Index(
            "uq_business_workflow_task_parent_step",
            "owner_id",
            "task_domain",
            "parent_task_id",
            "parent_step_id",
            unique=True,
            sqlite_where=text("parent_iteration IS NULL"),
            postgresql_where=text("parent_iteration IS NULL"),
        ),
        # Node Loop 的 Subworkflow 每一轮都可以创建一个新 child，因此非空
        # parent_iteration 必须参与唯一键；同一轮的并发重复创建仍会被数据库拦住。
        Index(
            "uq_business_workflow_task_parent_step_iteration",
            "owner_id",
            "task_domain",
            "parent_task_id",
            "parent_step_id",
            "parent_iteration",
            unique=True,
            sqlite_where=text("parent_iteration IS NOT NULL"),
            postgresql_where=text("parent_iteration IS NOT NULL"),
        ),
        # Workflow Run 不占用普通 parent_step 关系，而由 Supervisor 与 iteration 唯一
        # 定位。这条约束阻止两个 worker 为同一轮创建不同 Run。
        Index(
            "uq_business_workflow_task_supervisor_iteration",
            "owner_id",
            "task_domain",
            "supervisor_task_id",
            "workflow_iteration",
            unique=True,
        ),
    )

    # Workflow 定义三元组在创建时写入。任务运行期间的完整状态保存在 payload_json，
    # 但这些字段仍以列形式存在，便于恢复诊断、运营查询和数据检查。
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    workflow_namespace: Mapped[str] = mapped_column(
        String(128), nullable=False, index=True
    )
    task_name: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    definition_version: Mapped[str] = mapped_column(String(64), nullable=False)

    # owner 与 task_domain 共同构成强制读取边界；subject/thread/parent 是可选关联维度。
    owner_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    task_domain: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    subject_id: Mapped[str | None] = mapped_column(String(128), index=True)
    thread_id: Mapped[str | None] = mapped_column(String(64), index=True)
    parent_task_id: Mapped[str | None] = mapped_column(String(64), index=True)
    parent_step_id: Mapped[str | None] = mapped_column(String(128), index=True)
    parent_iteration: Mapped[int | None] = mapped_column(Integer)
    root_task_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    depth: Mapped[int] = mapped_column(Integer, nullable=False)
    execution_kind: Mapped[str] = mapped_column(
        String(32), nullable=False, index=True
    )
    supervisor_task_id: Mapped[str | None] = mapped_column(String(64), index=True)
    workflow_iteration: Mapped[int | None] = mapped_column(Integer)

    # status 与 revision 是轻量级查询／CAS 字段。revision 每次成功保存加一，
    # 不能仅依赖 payload_json 中的副本进行并发控制。
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)

    # 时间戳由工作流引擎在状态转换时生成；Repository 原样保存而不使用数据库
    # 默认时间，以保证内存和 SQL 后端对排序及审计的观察一致。
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class WorkflowTaskEventRow(Base):
    """``business_workflow_task_events`` 中只追加的任务状态迁移审计记录。

    Repository 从不更新或删除该模型的行：每一行记录一次成功创建或保存后的
    目标快照，以及它从哪个 revision 迁移而来。事件表不是当前任务状态的权威
    读取来源；其用途是复原审计轨迹、定位冲突和排查中断后的状态。
    """

    __tablename__ = "business_workflow_task_events"
    # 审计通常按任务、revision 顺序读取；该索引避免为单个任务回放时扫描所有
    # owner 的事件。owner 的单列索引由字段定义提供。
    __table_args__ = (
        Index(
            "ix_business_workflow_task_event_task_revision", "task_id", "to_revision"
        ),
    )

    # 事件 ID 独立于 task ID，以允许同一任务拥有多条不可变迁移记录。
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    owner_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)

    # from/to revision 明确标示 CAS 迁移；payload_json 是目标 revision 的完整
    # 可重建状态，而非仅记录一个差异 patch。
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    from_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    to_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)

    # summary 仅保存错误或挂起原因的短摘要；created_at 复用该任务快照的
    # updated_at，因此它表示状态生效时间而不是数据库提交完成的墙钟时间。
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class WorkflowTaskFocusRow(Base):
    """一个 owner 在任务领域与宿主会话范围内的持久化焦点。

    该表刻意不使用任务外键：任务快照可能按业务保留、迁移或归档，焦点只是可被
    ``WorkflowEngine.get_focus`` 安全清除的导航指针，而不是任务生命周期的一部分。
    ``task_domain`` 是复合主键的一部分，使同一 thread 能同时保存保险和其它垂直领域
    的导航位置。
    """

    __tablename__ = "business_workflow_task_focuses"

    owner_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    task_domain: Mapped[str] = mapped_column(String(128), primary_key=True)
    scope_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class SqlTaskRepository(TaskRepository):
    """SQLite 与 PostgreSQL 共用的、按 owner 隔离的乐观锁仓储。

    当前快照更新使用 ``id + owner_id + revision`` 的 SQL ``WHERE`` 条件；只有
    精确匹配一个行时才会写入下一 revision。对应事件在同一 Session／事务中
    追加，因此成功提交后当前状态和审计记录不会使用两个独立提交点。
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        """保存调用方配置的异步 Session 工厂，而非复用可变 Session。"""

        self._sf = session_factory

    @staticmethod
    def _payload(task: TaskInstance) -> dict[str, Any]:
        """将完整任务快照转换为跨方言 JSON 列可接受的基础类型。

        Pydantic 的 ``mode="json"`` 会把 ``datetime`` 和枚举转换为 JSON
        表示；反向读取时由 ``TaskInstance.model_validate`` 恢复领域类型。这样
        嵌套步骤、待回答问题和输出数据无需拆散到多张表。
        """

        return task.model_dump(mode="json")

    @staticmethod
    def _instance(row: WorkflowTaskRow) -> TaskInstance:
        """从当前快照行重建 ``TaskInstance``，并优先采用关键物化列。

        JSON payload 是完整状态载体，但 ID、owner、关联范围、生命周期、revision
        和时间戳同时存在于可检索列中。读取时以这些列覆盖 payload 中的同名值，
        可容忍异常中断或旧写入留下的 JSON／物化列暂时不一致，并避免把错误的
        owner 范围带回应用层。
        """

        # 先复制顶层映射，不能直接 update ORM 管理的 JSON 容器；读取转换本身
        # 不应原地改变当前 ORM 行的 payload 属性。
        payload = dict(row.payload_json)
        payload.update(
            {
                "id": row.id,
                "workflow_namespace": row.workflow_namespace,
                "task_domain": row.task_domain,
                "task_name": row.task_name,
                "definition_version": row.definition_version,
                "owner_id": row.owner_id,
                "subject_id": row.subject_id,
                "thread_id": row.thread_id,
                "parent_task_id": row.parent_task_id,
                "parent_step_id": row.parent_step_id,
                "parent_iteration": row.parent_iteration,
                "root_task_id": row.root_task_id,
                "depth": row.depth,
                "execution_kind": row.execution_kind,
                "supervisor_task_id": row.supervisor_task_id,
                "workflow_iteration": row.workflow_iteration,
                "status": row.status,
                "revision": row.revision,
                "created_at": row.created_at,
                "updated_at": row.updated_at,
            }
        )
        return TaskInstance.model_validate(payload)

    @staticmethod
    def _row(task: TaskInstance) -> WorkflowTaskRow:
        """将任务快照投影为当前表的一行。"""

        return WorkflowTaskRow(
            id=task.id,
            workflow_namespace=task.workflow_namespace,
            task_domain=task.task_domain,
            task_name=task.task_name,
            definition_version=task.definition_version,
            owner_id=task.owner_id,
            subject_id=task.subject_id,
            thread_id=task.thread_id,
            parent_task_id=task.parent_task_id,
            parent_step_id=task.parent_step_id,
            parent_iteration=task.parent_iteration,
            root_task_id=task.root_task_id,
            depth=task.depth,
            execution_kind=task.execution_kind.value,
            supervisor_task_id=task.supervisor_task_id,
            workflow_iteration=task.workflow_iteration,
            status=task.status.value,
            payload_json=SqlTaskRepository._payload(task),
            revision=task.revision,
            created_at=task.created_at,
            updated_at=task.updated_at,
        )

    @staticmethod
    def _event(
        task: TaskInstance, *, event_type: str, from_revision: int, to_revision: int
    ) -> WorkflowTaskEventRow:
        """构造尚未入库的审计事件，供调用方与当前快照一起提交。

        ``task`` 应是迁移后的目标状态：事件 payload、status 和摘要都描述
        ``to_revision``，而 ``from_revision`` 只用于审计前一个已确认版本。
        事件 UUID 使一次任务生命周期中的多条记录保持独立主键。
        """

        return WorkflowTaskEventRow(
            id=str(uuid4()),
            task_id=task.id,
            owner_id=task.owner_id,
            event_type=event_type,
            from_revision=from_revision,
            to_revision=to_revision,
            status=task.status.value,
            payload_json=SqlTaskRepository._payload(task),
            summary=task.error or task.suspension_reason or "",
            created_at=task.updated_at,
        )

    async def _validate_cas_identity(
        self,
        session: AsyncSession,
        *,
        proposed: TaskInstance,
        expected_revision: int,
    ) -> TaskInstance:
        """在 SQL CAS 前读取当前快照并冻结创建期身份。

        物化列的唯一索引只能防止两条记录使用同一谱系，不能防止一次 UPDATE 把已有任务
        的 ``parent_task_id``、``root_task_id`` 或 ``execution_kind`` 改成另一组合法值。
        因此 SQL 实现与内存实现一样，先用权威当前快照调用
        ``validate_task_identity_unchanged``，再由后续 ``WHERE revision=...`` 处理读取后
        发生的并发竞争。若缺少本方法，两种 Repository 会对同一非法保存给出不同结果。
        """

        row = await session.scalar(
            select(WorkflowTaskRow).where(
                WorkflowTaskRow.id == proposed.id,
                WorkflowTaskRow.owner_id == proposed.owner_id,
                WorkflowTaskRow.task_domain == proposed.task_domain,
            )
        )
        if row is None or row.revision != expected_revision:
            raise TaskConflictError(
                f"task {proposed.id} revision changed or is unavailable for owner "
                f"{proposed.owner_id}"
            )
        current = self._instance(row)
        validate_task_identity_unchanged(current, proposed)
        return current

    async def create(self, task: TaskInstance) -> TaskInstance:
        """原子写入初始快照及 ``created`` 审计事件。

        新建事件以 ``-1 → task.revision`` 表示没有前置持久化版本。当前实现将
        提交阶段的任意数据库异常统一转换为 :class:`TaskConflictError`，从而保持
        与内存仓储一致的创建失败类型；最常见原因是任务主键重复。
        """

        row = self._row(task)
        async with self._sf() as session:
            # 两行先加入同一个 Session，再只提交一次，保证不会出现只有当前
            # 快照或只有 created 事件被刻意单独提交的状态。
            session.add_all(
                [
                    row,
                    self._event(
                        task,
                        event_type="created",
                        from_revision=-1,
                        to_revision=task.revision,
                    ),
                ]
            )
            try:
                await session.commit()
            except Exception as exc:
                # 失败事务必须先回滚，Session 才能安全退出。这里不区分数据库
                # 错误类型，避免 Repository API 对不同方言泄露不同异常形态。
                await session.rollback()
                raise TaskConflictError(f"task already exists: {task.id}") from exc
            # ``async_sessionmaker`` 默认会在 commit 后使 ORM 属性过期；重新读取
            # ``row`` 会在同步属性访问中触发额外 SQL，从而在默认配置下抛出
            # ``MissingGreenlet``。新建成功后的持久化快照与传入任务等价，返回深
            # 拷贝既保持 Repository 的隔离契约，也不依赖宿主的 Session 配置。
            return task.model_copy(deep=True)

    async def get(
        self, task_id: str, *, owner_id: str, task_domain: str
    ) -> TaskInstance | None:
        """以任务 ID、owner 和 task_domain 组成 SQL 谓词读取。"""

        async with self._sf() as session:
            # 所有者不匹配时查询没有行，因此与“不存在”一样返回 None，不暴露
            # 任务状态、主体或其他 payload 内容。
            row = await session.scalar(
                select(WorkflowTaskRow).where(
                    WorkflowTaskRow.id == task_id,
                    WorkflowTaskRow.owner_id == owner_id,
                    WorkflowTaskRow.task_domain == task_domain,
                )
            )
            return self._instance(row) if row is not None else None

    async def get_many(
        self,
        task_ids: tuple[str, ...],
        *,
        owner_id: str,
        task_domain: str,
    ) -> dict[str, TaskInstance]:
        """在一条 owner 与 task_domain 范围 SQL 中批量读取任务。"""

        if not task_ids:
            return {}
        async with self._sf() as session:
            rows = (
                await session.execute(
                    select(WorkflowTaskRow).where(
                        WorkflowTaskRow.owner_id == owner_id,
                        WorkflowTaskRow.task_domain == task_domain,
                        WorkflowTaskRow.id.in_(set(task_ids)),
                    )
                )
            ).scalars()
            return {row.id: self._instance(row) for row in rows}

    async def list_tree(
        self, root_task_id: str, *, owner_id: str, task_domain: str
    ) -> list[TaskInstance]:
        """按 task_domain 与 root 定向读取任务树。"""

        stmt = (
            select(WorkflowTaskRow)
            .where(
                WorkflowTaskRow.owner_id == owner_id,
                WorkflowTaskRow.task_domain == task_domain,
                WorkflowTaskRow.root_task_id == root_task_id,
            )
            .order_by(
                WorkflowTaskRow.depth.asc(),
                WorkflowTaskRow.created_at.asc(),
                WorkflowTaskRow.id.asc(),
            )
        )
        async with self._sf() as session:
            rows = (await session.execute(stmt)).scalars().all()
            return [self._instance(row) for row in rows]

    async def save(self, task: TaskInstance, *, expected_revision: int) -> TaskInstance:
        """执行 owner 范围内的 CAS 更新，并追加对应 ``state_changed`` 事件。

        传入 ``expected_revision`` 是比较条件，成功保存的完整 JSON payload 和
        事件均使用 ``expected_revision + 1``。条件更新影响零行时，任务不存在、
        owner 不匹配和版本已变化仍保持不可区分，避免调用方借保存接口探测数据。
        """

        next_revision = expected_revision + 1
        # 不修改调用方持有的实例；返回的新快照让调用方可以继续用新 revision
        # 发起下一次状态转换。
        stored = task.model_copy(deep=True, update={"revision": next_revision})
        async with self._sf() as session:
            await self._validate_cas_identity(
                session,
                proposed=task,
                expected_revision=expected_revision,
            )
            result = await session.execute(
                update(WorkflowTaskRow)
                .where(
                    WorkflowTaskRow.id == task.id,
                    WorkflowTaskRow.owner_id == task.owner_id,
                    WorkflowTaskRow.task_domain == task.task_domain,
                    WorkflowTaskRow.revision == expected_revision,
                )
                .values(
                    # 仅更新会随状态推进变化的物化列。workflow_namespace、task_domain、
                    # task_name、定义版本、owner 和 created_at 保留创建时值；完整 JSON
                    # 仍来自 ``stored``，因此调用方必须保持这些创建元数据不变。
                    status=stored.status.value,
                    payload_json=self._payload(stored),
                    revision=next_revision,
                    subject_id=stored.subject_id,
                    thread_id=stored.thread_id,
                    parent_task_id=stored.parent_task_id,
                    parent_step_id=stored.parent_step_id,
                    parent_iteration=stored.parent_iteration,
                    root_task_id=stored.root_task_id,
                    depth=stored.depth,
                    execution_kind=stored.execution_kind.value,
                    supervisor_task_id=stored.supervisor_task_id,
                    workflow_iteration=stored.workflow_iteration,
                    updated_at=stored.updated_at,
                )
            )
            if result.rowcount != 1:
                # 没有成功更新就绝不能写事件；回滚同时清除该 Session 可能持有的
                # 事务状态，然后以统一冲突类型返回给上层。
                await session.rollback()
                raise TaskConflictError(
                    f"task {task.id} revision changed or is unavailable for owner {task.owner_id}"
                )
            # 只有当前快照的 CAS 成功后才创建事件。两者由下面同一个 commit
            # 原子提交，使审计 revision 与物化行 revision 保持对应。
            session.add(
                self._event(
                    stored,
                    event_type="state_changed",
                    from_revision=expected_revision,
                    to_revision=next_revision,
                )
            )
            await session.commit()
            return stored

    async def attach_children(
        self,
        parent: TaskInstance,
        *,
        expected_revision: int,
        children: tuple[TaskInstance, ...],
    ) -> tuple[TaskInstance, tuple[TaskInstance, ...]]:
        """在一个 SQL 事务中保存父节点关联并创建全部子任务与审计事件。"""

        validate_attached_children(parent, children)
        next_revision = expected_revision + 1
        stored_parent = parent.model_copy(deep=True, update={"revision": next_revision})
        stored_children = tuple(child.model_copy(deep=True) for child in children)
        async with self._sf() as session:
            await self._validate_cas_identity(
                session,
                proposed=parent,
                expected_revision=expected_revision,
            )
            result = await session.execute(
                update(WorkflowTaskRow)
                .where(
                    WorkflowTaskRow.id == parent.id,
                    WorkflowTaskRow.owner_id == parent.owner_id,
                    WorkflowTaskRow.task_domain == parent.task_domain,
                    WorkflowTaskRow.revision == expected_revision,
                )
                .values(
                    status=stored_parent.status.value,
                    payload_json=self._payload(stored_parent),
                    revision=next_revision,
                    subject_id=stored_parent.subject_id,
                    thread_id=stored_parent.thread_id,
                    parent_task_id=stored_parent.parent_task_id,
                    parent_step_id=stored_parent.parent_step_id,
                    parent_iteration=stored_parent.parent_iteration,
                    root_task_id=stored_parent.root_task_id,
                    depth=stored_parent.depth,
                    execution_kind=stored_parent.execution_kind.value,
                    supervisor_task_id=stored_parent.supervisor_task_id,
                    workflow_iteration=stored_parent.workflow_iteration,
                    updated_at=stored_parent.updated_at,
                )
            )
            if result.rowcount != 1:
                await session.rollback()
                raise TaskConflictError(
                    f"task {parent.id} revision changed or is unavailable for owner {parent.owner_id}"
                )

            session.add(
                self._event(
                    stored_parent,
                    event_type="state_changed",
                    from_revision=expected_revision,
                    to_revision=next_revision,
                )
            )
            for child in stored_children:
                session.add_all(
                    [
                        self._row(child),
                        self._event(
                            child,
                            event_type="created",
                            from_revision=-1,
                            to_revision=child.revision,
                        ),
                    ]
                )
            try:
                await session.commit()
            except Exception as exc:
                await session.rollback()
                raise TaskConflictError(
                    f"could not attach child tasks to {parent.id}"
                ) from exc
            return stored_parent, stored_children

    async def attach_workflow_run(
        self,
        supervisor: TaskInstance,
        *,
        expected_revision: int,
        run: TaskInstance,
    ) -> tuple[TaskInstance, TaskInstance]:
        """原子推进 Supervisor revision，并创建当前 iteration 的唯一 Workflow Run。

        这条写路径与 ``attach_children`` 分开：Workflow Run 不是普通业务 child，不使用
        ``parent_task_id`` / ``parent_step_id``，只使用专门的 Supervisor 血缘。若缺少该
        原子边界，两个 worker 可能各自创建一轮 Run，或只保存 Supervisor 关联而没有 Run。
        """

        validate_workflow_run(supervisor, run)
        next_revision = expected_revision + 1
        stored_supervisor = supervisor.model_copy(
            deep=True, update={"revision": next_revision}
        )
        stored_run = run.model_copy(deep=True)
        async with self._sf() as session:
            await self._validate_cas_identity(
                session,
                proposed=supervisor,
                expected_revision=expected_revision,
            )
            result = await session.execute(
                update(WorkflowTaskRow)
                .where(
                    WorkflowTaskRow.id == supervisor.id,
                    WorkflowTaskRow.owner_id == supervisor.owner_id,
                    WorkflowTaskRow.task_domain == supervisor.task_domain,
                    WorkflowTaskRow.execution_kind
                    == TaskExecutionKind.CONVERGENCE_SUPERVISOR.value,
                    WorkflowTaskRow.revision == expected_revision,
                )
                .values(
                    status=stored_supervisor.status.value,
                    payload_json=self._payload(stored_supervisor),
                    revision=next_revision,
                    subject_id=stored_supervisor.subject_id,
                    thread_id=stored_supervisor.thread_id,
                    parent_task_id=stored_supervisor.parent_task_id,
                    parent_step_id=stored_supervisor.parent_step_id,
                    parent_iteration=stored_supervisor.parent_iteration,
                    root_task_id=stored_supervisor.root_task_id,
                    depth=stored_supervisor.depth,
                    execution_kind=stored_supervisor.execution_kind.value,
                    supervisor_task_id=stored_supervisor.supervisor_task_id,
                    workflow_iteration=stored_supervisor.workflow_iteration,
                    updated_at=stored_supervisor.updated_at,
                )
            )
            if result.rowcount != 1:
                await session.rollback()
                raise TaskConflictError(
                    "workflow supervisor revision changed or is unavailable for owner: "
                    f"{supervisor.id}"
                )
            session.add_all(
                [
                    self._event(
                        stored_supervisor,
                        event_type="state_changed",
                        from_revision=expected_revision,
                        to_revision=next_revision,
                    ),
                    self._row(stored_run),
                    self._event(
                        stored_run,
                        event_type="created",
                        from_revision=-1,
                        to_revision=stored_run.revision,
                    ),
                ]
            )
            try:
                await session.commit()
            except Exception as exc:
                # 主键冲突和 supervisor+iteration 唯一索引冲突都回滚整个事务；调用方
                # 重新读取 Supervisor 后即可看见实际获胜的 Run。
                await session.rollback()
                raise TaskConflictError(
                    f"could not attach workflow run to supervisor {supervisor.id}"
                ) from exc
            return stored_supervisor, stored_run

    async def save_many(
        self, tasks: tuple[TaskInstance, ...]
    ) -> tuple[TaskInstance, ...]:
        """在一个事务中执行多行 CAS 更新并追加各自的审计事件。"""

        if not tasks:
            return ()
        ids = [task.id for task in tasks]
        if len(ids) != len(set(ids)):
            raise ValueError("tasks passed to save_many must have unique ids")

        stored_tasks = tuple(
            task.model_copy(deep=True, update={"revision": task.revision + 1})
            for task in tasks
        )
        async with self._sf() as session:
            for task, stored in zip(tasks, stored_tasks, strict=True):
                await self._validate_cas_identity(
                    session,
                    proposed=task,
                    expected_revision=task.revision,
                )
                result = await session.execute(
                    update(WorkflowTaskRow)
                    .where(
                        WorkflowTaskRow.id == task.id,
                        WorkflowTaskRow.owner_id == task.owner_id,
                        WorkflowTaskRow.task_domain == task.task_domain,
                        WorkflowTaskRow.revision == task.revision,
                    )
                    .values(
                        status=stored.status.value,
                        payload_json=self._payload(stored),
                        revision=stored.revision,
                        subject_id=stored.subject_id,
                        thread_id=stored.thread_id,
                        parent_task_id=stored.parent_task_id,
                        parent_step_id=stored.parent_step_id,
                        parent_iteration=stored.parent_iteration,
                        root_task_id=stored.root_task_id,
                        depth=stored.depth,
                        execution_kind=stored.execution_kind.value,
                        supervisor_task_id=stored.supervisor_task_id,
                        workflow_iteration=stored.workflow_iteration,
                        updated_at=stored.updated_at,
                    )
                )
                if result.rowcount != 1:
                    await session.rollback()
                    raise TaskConflictError(
                        f"task {task.id} revision changed or is unavailable for owner {task.owner_id}"
                    )
                session.add(
                    self._event(
                        stored,
                        event_type="state_changed",
                        from_revision=task.revision,
                        to_revision=stored.revision,
                    )
                )
            await session.commit()
            return stored_tasks

    async def renew_execution_leases(
        self,
        task_id: str,
        *,
        owner_id: str,
        task_domain: str,
        heartbeats: tuple[ExecutionLeaseHeartbeat, ...],
    ) -> ExecutionLeaseRenewal | None:
        """以 revision CAS 续约持有中的 lease，不向审计表写高频心跳事件。"""

        if not heartbeats:
            return None
        async with self._sf() as session:
            row = await session.scalar(
                select(WorkflowTaskRow).where(
                    WorkflowTaskRow.id == task_id,
                    WorkflowTaskRow.owner_id == owner_id,
                    WorkflowTaskRow.task_domain == task_domain,
                )
            )
            if row is None:
                return None
            current = self._instance(row)
            if current.status.terminal or current.status is TaskStatus.SUSPENDED:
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
                    # 到期后的旧 worker 不能凭迟到心跳重新获得执行权。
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
            result = await session.execute(
                update(WorkflowTaskRow)
                .where(
                    WorkflowTaskRow.id == task_id,
                    WorkflowTaskRow.owner_id == owner_id,
                    WorkflowTaskRow.task_domain == task_domain,
                    WorkflowTaskRow.revision == current.revision,
                )
                .values(
                    status=stored.status.value,
                    payload_json=self._payload(stored),
                    revision=stored.revision,
                    subject_id=stored.subject_id,
                    thread_id=stored.thread_id,
                    parent_task_id=stored.parent_task_id,
                    parent_step_id=stored.parent_step_id,
                    parent_iteration=stored.parent_iteration,
                    root_task_id=stored.root_task_id,
                    depth=stored.depth,
                    execution_kind=stored.execution_kind.value,
                    supervisor_task_id=stored.supervisor_task_id,
                    workflow_iteration=stored.workflow_iteration,
                    updated_at=stored.updated_at,
                )
            )
            if result.rowcount != 1:
                await session.rollback()
                return None
            await session.commit()
            return ExecutionLeaseRenewal(
                task=stored,
                renewed_leases=tuple(renewed),
            )

    async def commit_execution_outcome(
        self,
        task: TaskInstance,
        *,
        leases: tuple[ExecutionLease, ...],
    ) -> TaskInstance | None:
        """以所有 execution token 为围栏提交一次正常的状态/审计迁移。"""

        if not leases:
            raise ValueError("execution outcome requires at least one lease")
        async with self._sf() as session:
            row = await session.scalar(
                select(WorkflowTaskRow).where(
                    WorkflowTaskRow.id == task.id,
                    WorkflowTaskRow.owner_id == task.owner_id,
                    WorkflowTaskRow.task_domain == task.task_domain,
                )
            )
            if row is None:
                return None
            current = self._instance(row)
            if (
                current.revision != task.revision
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

            validate_task_identity_unchanged(current, task)
            stored = task.model_copy(
                deep=True, update={"revision": current.revision + 1}
            )
            result = await session.execute(
                update(WorkflowTaskRow)
                .where(
                    WorkflowTaskRow.id == task.id,
                    WorkflowTaskRow.owner_id == task.owner_id,
                    WorkflowTaskRow.task_domain == task.task_domain,
                    WorkflowTaskRow.revision == current.revision,
                )
                .values(
                    status=stored.status.value,
                    payload_json=self._payload(stored),
                    revision=stored.revision,
                    subject_id=stored.subject_id,
                    thread_id=stored.thread_id,
                    parent_task_id=stored.parent_task_id,
                    parent_step_id=stored.parent_step_id,
                    parent_iteration=stored.parent_iteration,
                    root_task_id=stored.root_task_id,
                    depth=stored.depth,
                    execution_kind=stored.execution_kind.value,
                    supervisor_task_id=stored.supervisor_task_id,
                    workflow_iteration=stored.workflow_iteration,
                    updated_at=stored.updated_at,
                )
            )
            if result.rowcount != 1:
                await session.rollback()
                return None
            session.add(
                self._event(
                    stored,
                    event_type="state_changed",
                    from_revision=current.revision,
                    to_revision=stored.revision,
                )
            )
            await session.commit()
            return stored

    async def renew_evaluation_lease(
        self,
        task_id: str,
        *,
        owner_id: str,
        task_domain: str,
        heartbeat: EvaluationLeaseHeartbeat,
    ) -> EvaluationLeaseRenewal | None:
        """以任务 revision CAS 续约一个未过期、未换 Candidate 的 Evaluator lease。"""

        async with self._sf() as session:
            row = await session.scalar(
                select(WorkflowTaskRow).where(
                    WorkflowTaskRow.id == task_id,
                    WorkflowTaskRow.owner_id == owner_id,
                    WorkflowTaskRow.task_domain == task_domain,
                )
            )
            if row is None:
                return None
            current = self._instance(row)
            if current.status.terminal or current.status is TaskStatus.SUSPENDED:
                return None
            loop = evaluation_loop_for(current, step_id=heartbeat.step_id)
            now = utc_now()
            heartbeat_at = _as_utc(heartbeat.heartbeat_at)
            requested_expiry = _as_utc(heartbeat.lease_expires_at)
            current_expiry = (
                loop.evaluation_lease_expires_at if loop is not None else None
            )
            if (
                loop is None
                or loop.loop_id != heartbeat.loop_id
                or loop.evaluation_id != heartbeat.evaluation_id
                or loop.candidate_revision != heartbeat.candidate_revision
                or current_expiry is None
                or _as_utc(current_expiry) <= now
                or requested_expiry <= now
                or requested_expiry <= heartbeat_at
            ):
                return None
            stored = current.model_copy(deep=True)
            stored_loop = evaluation_loop_for(stored, step_id=heartbeat.step_id)
            assert stored_loop is not None
            stored_loop.evaluation_last_heartbeat_at = heartbeat_at
            stored_loop.evaluation_lease_expires_at = requested_expiry
            # 只更新 Loop 自身时间，不改 TaskInstance.updated_at；这样列表不会被高频
            # Evaluator 心跳不断顶到最前面，但恢复诊断仍能看到 Loop 最近确实有活动。
            stored_loop.updated_at = now
            stored.revision = current.revision + 1
            result = await session.execute(
                update(WorkflowTaskRow)
                .where(
                    WorkflowTaskRow.id == task_id,
                    WorkflowTaskRow.owner_id == owner_id,
                    WorkflowTaskRow.task_domain == task_domain,
                    WorkflowTaskRow.revision == current.revision,
                )
                .values(
                    status=stored.status.value,
                    payload_json=self._payload(stored),
                    revision=stored.revision,
                    subject_id=stored.subject_id,
                    thread_id=stored.thread_id,
                    parent_task_id=stored.parent_task_id,
                    parent_step_id=stored.parent_step_id,
                    parent_iteration=stored.parent_iteration,
                    root_task_id=stored.root_task_id,
                    depth=stored.depth,
                    execution_kind=stored.execution_kind.value,
                    supervisor_task_id=stored.supervisor_task_id,
                    workflow_iteration=stored.workflow_iteration,
                    updated_at=stored.updated_at,
                )
            )
            if result.rowcount != 1:
                await session.rollback()
                return None
            await session.commit()
            return EvaluationLeaseRenewal(
                task=stored,
                renewed_lease=EvaluationLease(
                    step_id=heartbeat.step_id,
                    loop_id=heartbeat.loop_id,
                    evaluation_id=heartbeat.evaluation_id,
                    candidate_revision=heartbeat.candidate_revision,
                ),
            )

    async def commit_evaluation_outcome(
        self,
        task: TaskInstance,
        *,
        lease: EvaluationLease,
    ) -> TaskInstance | None:
        """以当前 EvaluationLease 和任务 revision 围栏提交评价后的状态归约。"""

        async with self._sf() as session:
            row = await session.scalar(
                select(WorkflowTaskRow).where(
                    WorkflowTaskRow.id == task.id,
                    WorkflowTaskRow.owner_id == task.owner_id,
                    WorkflowTaskRow.task_domain == task.task_domain,
                )
            )
            if row is None:
                return None
            current = self._instance(row)
            if (
                current.revision != task.revision
                or current.status.terminal
                or current.status is TaskStatus.SUSPENDED
            ):
                return None
            loop = evaluation_loop_for(current, step_id=lease.step_id)
            now = utc_now()
            if (
                loop is None
                or loop.loop_id != lease.loop_id
                or loop.evaluation_id != lease.evaluation_id
                or loop.candidate_revision != lease.candidate_revision
                or loop.evaluation_lease_expires_at is None
                or _as_utc(loop.evaluation_lease_expires_at) <= now
            ):
                return None
            validate_task_identity_unchanged(current, task)
            stored = task.model_copy(
                deep=True, update={"revision": current.revision + 1}
            )
            result = await session.execute(
                update(WorkflowTaskRow)
                .where(
                    WorkflowTaskRow.id == task.id,
                    WorkflowTaskRow.owner_id == task.owner_id,
                    WorkflowTaskRow.task_domain == task.task_domain,
                    WorkflowTaskRow.revision == current.revision,
                )
                .values(
                    status=stored.status.value,
                    payload_json=self._payload(stored),
                    revision=stored.revision,
                    subject_id=stored.subject_id,
                    thread_id=stored.thread_id,
                    parent_task_id=stored.parent_task_id,
                    parent_step_id=stored.parent_step_id,
                    parent_iteration=stored.parent_iteration,
                    root_task_id=stored.root_task_id,
                    depth=stored.depth,
                    execution_kind=stored.execution_kind.value,
                    supervisor_task_id=stored.supervisor_task_id,
                    workflow_iteration=stored.workflow_iteration,
                    updated_at=stored.updated_at,
                )
            )
            if result.rowcount != 1:
                await session.rollback()
                return None
            session.add(
                self._event(
                    stored,
                    event_type="state_changed",
                    from_revision=current.revision,
                    to_revision=stored.revision,
                )
            )
            await session.commit()
            return stored

    async def list(
        self,
        *,
        owner_id: str,
        task_domain: str,
        subject_id: str | None = None,
        thread_id: str | None = None,
    ) -> list[TaskInstance]:
        """按 owner 与 task_domain 读取任务，并叠加可选主体和线程条件。"""

        # owner 与 task_domain 是每次查询都必须存在的 SQL 条件；可选筛选器的 None
        # 表示不加条件，而不是生成 ``IS NULL``，与内存 Repository 语义一致。
        stmt = select(WorkflowTaskRow).where(
            WorkflowTaskRow.owner_id == owner_id,
            WorkflowTaskRow.task_domain == task_domain,
            # ``WORKFLOW_RUN`` 是 Supervisor 的内部质量 iteration。普通任务列表隐藏它，
            # 避免一次逻辑 Workflow 被展示成多项独立业务任务；任务树和按 ID 查询仍会
            # 返回完整 Run，待答 Input/Confirmation 也不会因此消失。
            WorkflowTaskRow.execution_kind != TaskExecutionKind.WORKFLOW_RUN.value,
        )
        if subject_id is not None:
            stmt = stmt.where(WorkflowTaskRow.subject_id == subject_id)
        if thread_id is not None:
            stmt = stmt.where(WorkflowTaskRow.thread_id == thread_id)
        # 在数据库侧完成排序，且用 ID 作为时间相同情况下的稳定次序；随后才将
        # 行转换为独立的 Pydantic 实例，避免调用方持有 ORM 对象。
        stmt = stmt.order_by(
            WorkflowTaskRow.updated_at.desc(), WorkflowTaskRow.id.desc()
        )
        async with self._sf() as session:
            rows = (await session.execute(stmt)).scalars().all()
            return [self._instance(row) for row in rows]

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
        """使用 ``updated_at + id`` seek pagination，避免深页 OFFSET 扫描。"""

        if page_size < 1:
            raise ValueError("page_size must be at least 1")
        stmt = select(WorkflowTaskRow).where(
            WorkflowTaskRow.owner_id == owner_id,
            WorkflowTaskRow.task_domain == task_domain,
            WorkflowTaskRow.execution_kind != TaskExecutionKind.WORKFLOW_RUN.value,
        )
        if subject_id is not None:
            stmt = stmt.where(WorkflowTaskRow.subject_id == subject_id)
        if thread_id is not None:
            stmt = stmt.where(WorkflowTaskRow.thread_id == thread_id)
        if cursor is not None:
            stmt = stmt.where(
                or_(
                    WorkflowTaskRow.updated_at < cursor.updated_at,
                    and_(
                        WorkflowTaskRow.updated_at == cursor.updated_at,
                        WorkflowTaskRow.id < cursor.task_id,
                    ),
                )
            )
        stmt = stmt.order_by(
            WorkflowTaskRow.updated_at.desc(), WorkflowTaskRow.id.desc()
        ).limit(page_size + 1)
        async with self._sf() as session:
            rows = (await session.execute(stmt)).scalars().all()
        visible_rows = rows[:page_size]
        visible = tuple(self._instance(row) for row in visible_rows)
        next_cursor = (
            TaskListCursor(
                updated_at=visible[-1].updated_at,
                task_id=visible[-1].id,
            )
            if len(rows) > page_size and visible
            else None
        )
        return TaskListPage(tasks=visible, next_cursor=next_cursor)


class SqlTaskFocusRepository(TaskFocusRepository):
    """SQLite/PostgreSQL 共用的、按 owner 与 task_domain 隔离的焦点存储。

    焦点切换采用最后一次显式写入获胜的策略，而不是任务快照的 revision CAS：它只
    是导航状态，两个客户端同时选择不同任务时不应阻塞任何工作流执行。任务所有权
    与领域验证仍由 Engine 在调用 ``set`` 前完成。
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sf = session_factory

    @staticmethod
    def _focus(row: WorkflowTaskFocusRow) -> WorkflowTaskFocus:
        return WorkflowTaskFocus(
            owner_id=row.owner_id,
            task_domain=row.task_domain,
            scope_id=row.scope_id,
            task_id=row.task_id,
            updated_at=row.updated_at,
        )

    async def get(
        self, *, owner_id: str, task_domain: str, scope_id: str
    ) -> WorkflowTaskFocus | None:
        async with self._sf() as session:
            row = await session.get(
                WorkflowTaskFocusRow,
                {
                    "owner_id": owner_id,
                    "task_domain": task_domain,
                    "scope_id": scope_id,
                },
            )
            return self._focus(row) if row is not None else None

    async def set(self, focus: WorkflowTaskFocus) -> WorkflowTaskFocus:
        """原子写入一个焦点，以最后一次成功写入的值为准。

        焦点表的复合主键同时是 SQLite/PostgreSQL 的冲突目标。不能先 ``SELECT``
        再 ``INSERT``：两个首次写入会同时看到空行，其中一个随后违反唯一约束。
        使用各方言的原子 upsert 后，两个并发写入都会成功，最后提交的值成为焦点。
        """

        values = {
            "owner_id": focus.owner_id,
            "task_domain": focus.task_domain,
            "scope_id": focus.scope_id,
            "task_id": focus.task_id,
            "updated_at": focus.updated_at,
        }
        async with self._sf() as session:
            dialect = session.get_bind().dialect.name
            if dialect == "postgresql":
                statement = postgresql_insert(WorkflowTaskFocusRow).values(**values)
            elif dialect == "sqlite":
                statement = sqlite_insert(WorkflowTaskFocusRow).values(**values)
            else:
                raise RuntimeError(
                    "SqlTaskFocusRepository supports SQLite and PostgreSQL only"
                )
            statement = statement.on_conflict_do_update(
                index_elements=("owner_id", "task_domain", "scope_id"),
                set_={
                    "task_id": focus.task_id,
                    "updated_at": focus.updated_at,
                },
            )
            await session.execute(statement)
            await session.commit()
            # 与 TaskRepository.create 一样，返回调用方输入的独立快照，避免默认
            # expire_on_commit=True 时访问已过期 ORM 行。
            return focus.model_copy(deep=True)

    async def clear(self, *, owner_id: str, task_domain: str, scope_id: str) -> None:
        async with self._sf() as session:
            row = await session.get(
                WorkflowTaskFocusRow,
                {
                    "owner_id": owner_id,
                    "task_domain": task_domain,
                    "scope_id": scope_id,
                },
            )
            if row is not None:
                await session.delete(row)
                await session.commit()
