"""为工作流任务增加可持久化的任务树血缘字段。

修订 ID：0002_workflow_task_tree
前序修订：0001_business_schema
创建日期：2026-07-17

已有的 ``parent_task_id`` 是业务层关联，不一定代表引擎受管的子任务调用。因此本
迁移将每个历史任务回填为深度零的独立根任务，而非根据不完整数据猜测任务树。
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
    """添加父步骤、根任务和深度字段，并为受管子任务关系建立查询与唯一性索引。"""

    # 使用 batch_alter_table 兼容 SQLite 对 ALTER TABLE 的限制；新字段先允许为空，
    # 以便在同一迁移中完成历史根任务回填。
    with op.batch_alter_table("business_workflow_tasks") as batch_op:
        batch_op.add_column(
            sa.Column("parent_step_id", sa.String(length=128), nullable=True)
        )
        batch_op.add_column(
            sa.Column("root_task_id", sa.String(length=64), nullable=True)
        )
        batch_op.add_column(sa.Column("depth", sa.Integer(), nullable=True))

    # 旧 parent_task_id 不具备受管子工作流语义，故安全回填方式是让历史任务各自成为根。
    op.execute(
        "UPDATE business_workflow_tasks "
        "SET root_task_id = id, depth = 0 "
        "WHERE root_task_id IS NULL OR depth IS NULL"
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
        "ix_business_workflow_task_owner_domain_root",
        "business_workflow_tasks",
        ["owner_id", "task_domain", "root_task_id", "updated_at"],
        unique=False,
    )
    op.create_index(
        "uq_business_workflow_task_parent_step",
        "business_workflow_tasks",
        ["owner_id", "task_domain", "parent_task_id", "parent_step_id"],
        unique=True,
    )


def downgrade() -> None:
    """删除任务树字段及其索引，恢复到未记录受管树血缘的任务表结构。"""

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
        "ix_business_workflow_tasks_parent_step_id",
        table_name="business_workflow_tasks",
    )
    with op.batch_alter_table("business_workflow_tasks") as batch_op:
        batch_op.drop_column("depth")
        batch_op.drop_column("root_task_id")
        batch_op.drop_column("parent_step_id")
