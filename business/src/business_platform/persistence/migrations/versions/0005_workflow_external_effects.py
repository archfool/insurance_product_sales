"""添加持久化外部副作用意图及补偿状态。

修订 ID：0005_workflow_external_effects
前序修订：0004_subject_memory_hardening
创建日期：2026-07-19

工作流任务快照记录调度状态，而本表记录一个逻辑外部副作用面向服务商的幂等键与已
观察结果。确定性主键使并发 worker 收敛到同一意图，而不是静默发出多次副作用。

本文件与 ``0002_workflow_task_tree`` 一样属于当前空数据库断代基线。质量循环新增的
``iteration_number`` 直接写进建表语句，不为已执行旧版 0005 的数据库补列，也不迁移
旧 effect 身份；旧业务数据库必须清空后按当前迁移链重建。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005_workflow_external_effects"
down_revision: str | Sequence[str] | None = "0004_subject_memory_hardening"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """创建外部副作用台账表及按所有者、任务、步骤和幂等键查询的索引。

    表中同时保存原副作用与补偿的独立状态、幂等键和外部引用；它不替代任务事件表，
    而是为超时、失租约和人工对账提供独立的业务事实记录。
    """

    # 服务商幂等键设为全局唯一：同一键不得被两个逻辑副作用复用，否则提供商侧的
    # 去重结果将不再可解释。
    op.create_table(
        "business_workflow_external_effects",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("owner_id", sa.String(length=64), nullable=False),
        sa.Column("task_id", sa.String(length=64), nullable=False),
        sa.Column("step_id", sa.String(length=128), nullable=False),
        # 同一 Node 在质量循环的不同 iteration 中可以产生不同业务写入。该字段参与
        # 逻辑唯一键和幂等键生成，使同一轮的重复投递收敛、不同轮次彼此隔离。
        sa.Column("iteration_number", sa.Integer(), nullable=False),
        sa.Column("effect_name", sa.String(length=128), nullable=False),
        sa.Column("idempotency_key", sa.String(length=64), nullable=False),
        sa.Column("execution_id", sa.String(length=36), nullable=False),
        sa.Column("side_effect", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("request_fingerprint", sa.Text(), nullable=False, server_default=""),
        sa.Column("external_reference", sa.Text(), nullable=True),
        sa.Column("result_json", sa.JSON(), nullable=False),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
        sa.Column("compensation_json", sa.JSON(), nullable=True),
        sa.Column("compensation_idempotency_key", sa.String(length=64), nullable=True),
        sa.Column("compensation_status", sa.String(length=32), nullable=False),
        sa.Column("compensation_external_reference", sa.Text(), nullable=True),
        sa.Column("compensation_error", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_business_workflow_effect_owner_id",
        "business_workflow_external_effects",
        ["owner_id"],
        unique=False,
    )
    op.create_index(
        "ix_business_workflow_effect_task_id",
        "business_workflow_external_effects",
        ["task_id"],
        unique=False,
    )
    op.create_index(
        "ix_business_workflow_effect_owner_task",
        "business_workflow_external_effects",
        ["owner_id", "task_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_business_workflow_effect_owner_task_step",
        "business_workflow_external_effects",
        ["owner_id", "task_id", "step_id", "iteration_number"],
        unique=False,
    )
    op.create_index(
        "uq_business_workflow_effect_logical",
        "business_workflow_external_effects",
        ["owner_id", "task_id", "step_id", "iteration_number", "effect_name"],
        unique=True,
    )
    op.create_index(
        "ix_business_workflow_effect_idempotency",
        "business_workflow_external_effects",
        ["idempotency_key"],
        unique=True,
    )


def downgrade() -> None:
    """删除外部副作用索引和台账表；不会回滚已在第三方服务商发生的业务动作。"""

    op.drop_index(
        "ix_business_workflow_effect_idempotency",
        table_name="business_workflow_external_effects",
    )
    op.drop_index(
        "uq_business_workflow_effect_logical",
        table_name="business_workflow_external_effects",
    )
    op.drop_index(
        "ix_business_workflow_effect_owner_task_step",
        table_name="business_workflow_external_effects",
    )
    op.drop_index(
        "ix_business_workflow_effect_owner_task",
        table_name="business_workflow_external_effects",
    )
    op.drop_index(
        "ix_business_workflow_effect_task_id",
        table_name="business_workflow_external_effects",
    )
    op.drop_index(
        "ix_business_workflow_effect_owner_id",
        table_name="business_workflow_external_effects",
    )
    op.drop_table("business_workflow_external_effects")
