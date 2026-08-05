"""为主体记忆候选项添加游标分页索引。

修订 ID：0004_subject_memory_hardening
前序修订：0003_workflow_task_focuses
创建日期：2026-07-17

候选历史改为使用稳定的 ``(created_at, id)`` 游标读取，并可选择仅筛选待审核项。
这些索引确保主体积累大量审计历史后，两种访问模式仍保持有界扫描。
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0004_subject_memory_hardening"
down_revision: str | Sequence[str] | None = "0003_workflow_task_focuses"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """为完整候选历史和仅待审核候选历史分别创建 seek-pagination 复合索引。"""

    op.create_index(
        "ix_business_subject_memory_candidate_page",
        "business_subject_memory_candidates",
        ["owner_id", "subject_id", "memory_type", "created_at", "id"],
        unique=False,
    )
    op.create_index(
        "ix_business_subject_memory_candidate_pending_page",
        "business_subject_memory_candidates",
        ["owner_id", "subject_id", "memory_type", "status", "created_at", "id"],
        unique=False,
    )


def downgrade() -> None:
    """删除候选分页索引；不删除任何候选记录或主体记忆数据。"""

    op.drop_index(
        "ix_business_subject_memory_candidate_pending_page",
        table_name="business_subject_memory_candidates",
    )
    op.drop_index(
        "ix_business_subject_memory_candidate_page",
        table_name="business_subject_memory_candidates",
    )
