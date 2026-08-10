"""为工作流任务增加可持久化的任务树血缘字段。

修订 ID：0002_workflow_task_tree
前序修订：0001_business_schema
创建日期：2026-07-17

本迁移现在是空数据库的断代基线：除普通父子工作流血缘外，还直接加入 Workflow
Convergence 的 Supervisor/Run 身份和 iteration 物化列。它不读取、回填或兼容旧任务。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002_workflow_task_tree"
down_revision: str | Sequence[str] | None = "0001_business_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """添加任务树、Supervisor/Run 和循环轮次字段及其唯一性索引。"""

    # 强制 batch 重建表，是因为 SQLite 不允许用普通 ALTER TABLE 直接添加“无默认值的
    # NOT NULL 列”，即使表当前为空也可能拒绝。迁移链只面向空数据库，重建时不会复制
    # 历史任务；因此 root_task_id、depth 和 execution_kind 可以直接声明为必填，也不必
    # 为旧数据设置会污染新 schema 的临时默认值。
    with op.batch_alter_table("business_workflow_tasks", recreate="always") as batch_op:
        batch_op.add_column(
            sa.Column("parent_step_id", sa.String(length=128), nullable=True)
        )
        batch_op.add_column(
            sa.Column("parent_iteration", sa.Integer(), nullable=True)
        )
        batch_op.add_column(
            sa.Column("root_task_id", sa.String(length=64), nullable=False)
        )
        batch_op.add_column(sa.Column("depth", sa.Integer(), nullable=False))
        batch_op.add_column(
            sa.Column("execution_kind", sa.String(length=32), nullable=False)
        )
        batch_op.add_column(
            sa.Column("supervisor_task_id", sa.String(length=64), nullable=True)
        )
        batch_op.add_column(
            sa.Column("workflow_iteration", sa.Integer(), nullable=True)
        )
    op.create_index(
        "ix_business_workflow_tasks_parent_step_id",
        "business_workflow_tasks",
        ["parent_step_id"],
        unique=False,
    )
    op.create_index(
        "ix_business_workflow_tasks_root_task_id",
        "business_workflow_tasks",
        ["root_task_id"],
        unique=False,
    )
    op.create_index(
        "ix_business_workflow_tasks_execution_kind",
        "business_workflow_tasks",
        ["execution_kind"],
        unique=False,
    )
    op.create_index(
        "ix_business_workflow_tasks_supervisor_task_id",
        "business_workflow_tasks",
        ["supervisor_task_id"],
        unique=False,
    )
    op.create_index(
        "ix_business_workflow_task_owner_domain_root",
        "business_workflow_tasks",
        ["owner_id", "task_domain", "root_task_id", "updated_at"],
        unique=False,
    )
    # SQL 的普通 UNIQUE 会把 NULL 视为“彼此不同”。如果只建立包含 parent_iteration
    # 的五列唯一索引，普通非循环 Subworkflow 的 parent_iteration 都是 NULL，数据库反而
    # 会允许同一父步骤创建多个 child。因此这里拆成两个部分唯一索引：普通 child 不把
    # iteration 放进唯一键；Node Loop child 则把 iteration 纳入唯一键，使每一轮各允许
    # 一个 child。SQLite 与 PostgreSQL 都由各自的 where 参数得到相同约束。
    op.create_index(
        "uq_business_workflow_task_parent_step",
        "business_workflow_tasks",
        ["owner_id", "task_domain", "parent_task_id", "parent_step_id"],
        unique=True,
        sqlite_where=sa.text("parent_iteration IS NULL"),
        postgresql_where=sa.text("parent_iteration IS NULL"),
    )
    op.create_index(
        "uq_business_workflow_task_parent_step_iteration",
        "business_workflow_tasks",
        [
            "owner_id",
            "task_domain",
            "parent_task_id",
            "parent_step_id",
            "parent_iteration",
        ],
        unique=True,
        sqlite_where=sa.text("parent_iteration IS NOT NULL"),
        postgresql_where=sa.text("parent_iteration IS NOT NULL"),
    )
    # 一个 Supervisor 的每个 workflow_iteration 只能创建一个 Run。owner/domain 同时
    # 位于唯一键中，避免内部关联成为跨租户定位手段。
    op.create_index(
        "uq_business_workflow_task_supervisor_iteration",
        "business_workflow_tasks",
        ["owner_id", "task_domain", "supervisor_task_id", "workflow_iteration"],
        unique=True,
    )


def downgrade() -> None:
    """删除任务树字段及其索引，恢复到未记录受管树血缘的任务表结构。"""

    op.drop_index(
        "uq_business_workflow_task_supervisor_iteration",
        table_name="business_workflow_tasks",
    )
    op.drop_index(
        "uq_business_workflow_task_parent_step_iteration",
        table_name="business_workflow_tasks",
    )
    op.drop_index(
        "uq_business_workflow_task_parent_step", table_name="business_workflow_tasks"
    )
    op.drop_index(
        "ix_business_workflow_task_owner_domain_root",
        table_name="business_workflow_tasks",
    )
    op.drop_index(
        "ix_business_workflow_tasks_root_task_id", table_name="business_workflow_tasks"
    )
    op.drop_index(
        "ix_business_workflow_tasks_supervisor_task_id",
        table_name="business_workflow_tasks",
    )
    op.drop_index(
        "ix_business_workflow_tasks_execution_kind",
        table_name="business_workflow_tasks",
    )
    op.drop_index(
        "ix_business_workflow_tasks_parent_step_id",
        table_name="business_workflow_tasks",
    )
    with op.batch_alter_table("business_workflow_tasks") as batch_op:
        batch_op.drop_column("workflow_iteration")
        batch_op.drop_column("supervisor_task_id")
        batch_op.drop_column("execution_kind")
        batch_op.drop_column("depth")
        batch_op.drop_column("root_task_id")
        batch_op.drop_column("parent_iteration")
        batch_op.drop_column("parent_step_id")
