"""添加可持久化的工作流任务焦点存储。

修订 ID：0003_workflow_task_focuses
前序修订：0002_workflow_task_tree
创建日期：2026-07-17

任务焦点是按所有者、任务领域和宿主会话范围隔离的导航状态。它刻意不以外键引用
任务表：归档或被外部清理的任务只会留下可由引擎安全清除的陈旧指针，不应影响任务
历史。若主键不包含 task_domain，同一会话中新选择的其它垂直领域任务会覆盖当前焦点。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003_workflow_task_focuses"
down_revision: str | Sequence[str] | None = "0002_workflow_task_tree"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """创建以 ``(owner_id, task_domain, scope_id)`` 定位的焦点表。"""

    # task_id 索引支持引擎在任务外部清理后定位并移除悬挂焦点，不建立外键以保留历史。
    op.create_table(
        "business_workflow_task_focuses",
        sa.Column("owner_id", sa.String(length=64), nullable=False),
        sa.Column("task_domain", sa.String(length=128), nullable=False),
        sa.Column("scope_id", sa.String(length=128), nullable=False),
        sa.Column("task_id", sa.String(length=64), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("owner_id", "task_domain", "scope_id"),
    )
    op.create_index(
        "ix_business_workflow_task_focuses_task_id",
        "business_workflow_task_focuses",
        ["task_id"],
        unique=False,
    )


def downgrade() -> None:
    """删除任务焦点索引和表；该导航状态不参与任务快照或审计历史。"""

    op.drop_index(
        "ix_business_workflow_task_focuses_task_id",
        table_name="business_workflow_task_focuses",
    )
    op.drop_table("business_workflow_task_focuses")
