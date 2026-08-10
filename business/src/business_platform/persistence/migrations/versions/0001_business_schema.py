"""创建业务包持久化工作流与主体记忆的初始 schema。

修订 ID：0001_business_schema
前序修订：无
创建日期：2026-07-17

这是业务包独立 Alembic 历史中刻意设立的首个修订。它记录在
``business_alembic_version`` 而不是 DeerFlow 的 ``alembic_version`` 表中，因此业务
包可以独立升级，而无需加入或改写宿主应用的迁移链。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001_business_schema"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """创建主体记忆、工作流快照与工作流事件的初始持久化表和查询索引。

    当前快照与追加式审计历史分表保存：前者优化按所有者读取和 CAS 更新，后者保留
    每次已提交状态的可追溯记录。所有表均以 ``business_`` 前缀隔离命名空间。
    """

    # 主体记忆当前快照以 owner、subject、memory_type 三元组作为业务唯一范围，
    # ``version`` 用于后续更新、删除和候选确认的乐观锁比较。逻辑删除保留最后完整
    # data_json，但正式读取只选择 status=active；删除并不等于跨审计表的物理清除。
    op.create_table(
        "business_subject_memories",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("owner_id", sa.String(length=64), nullable=False),
        sa.Column("subject_id", sa.String(length=128), nullable=False),
        sa.Column("memory_type", sa.String(length=128), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("data_json", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deletion_reason", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "owner_id",
            "subject_id",
            "memory_type",
            name="uq_business_subject_memory_scope",
        ),
    )
    op.create_index(
        "ix_business_subject_memories_owner_id",
        "business_subject_memories",
        ["owner_id"],
        unique=False,
    )
    op.create_index(
        "ix_business_subject_memory_owner_subject",
        "business_subject_memories",
        ["owner_id", "subject_id"],
        unique=False,
    )

    # revision 表只追加每次文档级操作和来源信息，不承担当前文档读取职责。CREATE 与
    # UPDATE 保存 patch_json；DELETE 只记录操作、版本边和原因，因此 patch_json 可为空。
    op.create_table(
        "business_subject_memory_revisions",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("owner_id", sa.String(length=64), nullable=False),
        sa.Column("subject_id", sa.String(length=128), nullable=False),
        sa.Column("memory_type", sa.String(length=128), nullable=False),
        sa.Column("from_version", sa.Integer(), nullable=False),
        sa.Column("to_version", sa.Integer(), nullable=False),
        sa.Column("operation", sa.String(length=24), nullable=False),
        sa.Column("patch_json", sa.JSON(), nullable=True),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("thread_id", sa.String(length=64), nullable=True),
        sa.Column("task_id", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_business_subject_memory_revisions_owner_id",
        "business_subject_memory_revisions",
        ["owner_id"],
        unique=False,
    )
    op.create_index(
        "ix_business_subject_memory_revision_scope",
        "business_subject_memory_revisions",
        ["owner_id", "subject_id", "memory_type", "to_version"],
        unique=False,
    )

    # 模型推断候选与正式快照分离，等待人工决定期间不会修改当前文档。
    op.create_table(
        "business_subject_memory_candidates",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("owner_id", sa.String(length=64), nullable=False),
        sa.Column("subject_id", sa.String(length=128), nullable=False),
        sa.Column("memory_type", sa.String(length=128), nullable=False),
        sa.Column("base_version", sa.Integer(), nullable=False),
        sa.Column("patch_json", sa.JSON(), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("thread_id", sa.String(length=64), nullable=True),
        sa.Column("task_id", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_business_subject_memory_candidates_owner_id",
        "business_subject_memory_candidates",
        ["owner_id"],
        unique=False,
    )
    op.create_index(
        "ix_business_subject_memory_candidate_scope",
        "business_subject_memory_candidates",
        ["owner_id", "subject_id", "memory_type", "status"],
        unique=False,
    )

    # 工作流任务表保存每个任务的最新物化快照；JSON payload 允许版本化状态整体恢复。
    op.create_table(
        "business_workflow_tasks",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("workflow_namespace", sa.String(length=128), nullable=False),
        sa.Column("task_domain", sa.String(length=128), nullable=False),
        sa.Column("task_name", sa.String(length=128), nullable=False),
        sa.Column("definition_version", sa.String(length=64), nullable=False),
        sa.Column("owner_id", sa.String(length=64), nullable=False),
        sa.Column("subject_id", sa.String(length=128), nullable=True),
        sa.Column("thread_id", sa.String(length=64), nullable=True),
        sa.Column("parent_task_id", sa.String(length=64), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    for column in (
        "workflow_namespace",
        "task_domain",
        "task_name",
        "owner_id",
        "subject_id",
        "thread_id",
        "parent_task_id",
        "status",
    ):
        op.create_index(
            f"ix_business_workflow_tasks_{column}",
            "business_workflow_tasks",
            [column],
            unique=False,
        )
    op.create_index(
        "ix_business_workflow_task_owner_domain_subject",
        "business_workflow_tasks",
        ["owner_id", "task_domain", "subject_id", "updated_at"],
        unique=False,
    )
    op.create_index(
        "ix_business_workflow_task_owner_domain_thread",
        "business_workflow_tasks",
        ["owner_id", "task_domain", "thread_id", "updated_at"],
        unique=False,
    )

    # 事件表保存每次创建或成功 CAS 更新后的完整快照，供审计、回放和故障排查。
    op.create_table(
        "business_workflow_task_events",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("task_id", sa.String(length=64), nullable=False),
        sa.Column("owner_id", sa.String(length=64), nullable=False),
        sa.Column("event_type", sa.String(length=32), nullable=False),
        sa.Column("from_revision", sa.Integer(), nullable=False),
        sa.Column("to_revision", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_business_workflow_task_events_task_id",
        "business_workflow_task_events",
        ["task_id"],
        unique=False,
    )
    op.create_index(
        "ix_business_workflow_task_events_owner_id",
        "business_workflow_task_events",
        ["owner_id"],
        unique=False,
    )
    op.create_index(
        "ix_business_workflow_task_event_task_revision",
        "business_workflow_task_events",
        ["task_id", "to_revision"],
        unique=False,
    )


def downgrade() -> None:
    """按依赖反序删除初始 schema 中的事件、任务与主体记忆表。"""

    op.drop_table("business_workflow_task_events")
    op.drop_table("business_workflow_tasks")
    op.drop_table("business_subject_memory_candidates")
    op.drop_table("business_subject_memory_revisions")
    op.drop_table("business_subject_memories")
