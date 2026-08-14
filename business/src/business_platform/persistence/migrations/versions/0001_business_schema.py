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
    # ``version`` 用于后续更新、删除和 Draft 提交的乐观锁比较。逻辑删除保留最后完整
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

    # 草稿保存完整工作副本，并通过 revision 支持多轮修改。草稿与正式快照分离，
    # 用户确认前不会改变权威文档。
    op.create_table(
        "business_subject_memory_drafts",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("owner_id", sa.String(length=64), nullable=False),
        sa.Column("subject_id", sa.String(length=128), nullable=False),
        sa.Column("memory_type", sa.String(length=128), nullable=False),
        sa.Column("draft_scope_id", sa.String(length=64), nullable=False),
        sa.Column("operation", sa.String(length=24), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("base_document_version", sa.Integer(), nullable=True),
        sa.Column("data_json", sa.JSON(), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("thread_id", sa.String(length=64), nullable=True),
        sa.Column("task_id", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("committed_document_version", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_business_subject_memory_drafts_owner_id",
        "business_subject_memory_drafts",
        ["owner_id"],
        unique=False,
    )
    op.create_index(
        "ux_business_subject_memory_draft_active_scope",
        "business_subject_memory_drafts",
        ["owner_id", "subject_id", "memory_type", "draft_scope_id"],
        unique=True,
        sqlite_where=sa.text("status = 'active'"),
        postgresql_where=sa.text("status = 'active'"),
    )

    op.create_table(
        "business_subject_memory_draft_revisions",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("draft_id", sa.String(length=36), nullable=False),
        sa.Column("owner_id", sa.String(length=64), nullable=False),
        sa.Column("subject_id", sa.String(length=128), nullable=False),
        sa.Column("memory_type", sa.String(length=128), nullable=False),
        sa.Column("draft_scope_id", sa.String(length=64), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("data_json", sa.JSON(), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("thread_id", sa.String(length=64), nullable=True),
        sa.Column("task_id", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "draft_id",
            "revision",
            name="uq_business_subject_memory_draft_revision",
        ),
    )
    op.create_index(
        "ix_business_subject_memory_draft_revisions_owner_id",
        "business_subject_memory_draft_revisions",
        ["owner_id"],
        unique=False,
    )
    op.create_index(
        "ix_business_subject_memory_draft_revisions_draft_id",
        "business_subject_memory_draft_revisions",
        ["draft_id"],
        unique=False,
    )
    op.create_index(
        "ix_business_subject_memory_draft_revision_page",
        "business_subject_memory_draft_revisions",
        ["draft_id", "revision"],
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

    # 垂直服务实例与 Workflow 任务是两个独立层级。实例表保存服务会话、主体、焦点谱系
    # 和短租约；完整 DAG 状态仍只保存在 business_workflow_tasks。当前项目采用数据库
    # 断代策略，因此这些表直接进入当前基线，不另建兼容旧业务库的增量 migration。
    op.create_table(
        "business_service_invocations",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("service_id", sa.String(length=128), nullable=False),
        sa.Column("service_version", sa.String(length=64), nullable=False),
        sa.Column("owner_id", sa.String(length=64), nullable=False),
        sa.Column("scope_id", sa.String(length=128), nullable=False),
        sa.Column("thread_id", sa.String(length=64), nullable=True),
        sa.Column("subject_id", sa.String(length=128), nullable=True),
        sa.Column("parent_invocation_id", sa.String(length=64), nullable=True),
        sa.Column("root_invocation_id", sa.String(length=64), nullable=False),
        sa.Column("return_to_invocation_id", sa.String(length=64), nullable=True),
        sa.Column("depth", sa.Integer(), nullable=False),
        sa.Column("call_mode", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("execution_token", sa.String(length=64), nullable=True),
        sa.Column(
            "execution_lease_expires_at", sa.DateTime(timezone=True), nullable=True
        ),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    for column in (
        "service_id",
        "owner_id",
        "scope_id",
        "thread_id",
        "subject_id",
        "parent_invocation_id",
        "root_invocation_id",
        "status",
        "execution_token",
    ):
        op.create_index(
            f"ix_business_service_invocations_{column}",
            "business_service_invocations",
            [column],
            unique=False,
        )
    op.create_index(
        "ix_business_service_invocation_owner_scope_service",
        "business_service_invocations",
        ["owner_id", "scope_id", "service_id", "updated_at"],
        unique=False,
    )
    op.create_index(
        "ix_business_service_invocation_owner_service_subject",
        "business_service_invocations",
        ["owner_id", "service_id", "subject_id", "updated_at"],
        unique=False,
    )
    op.create_index(
        "ix_business_service_invocation_owner_root",
        "business_service_invocations",
        ["owner_id", "root_invocation_id", "depth"],
        unique=False,
    )

    # 每个 Capability Run 只保存服务级状态和 Workflow task_id 关联。idempotency_key
    # 全局唯一，防止同一个已受检能力调用因网络重投生成两份外部操作或两张 Workflow。
    op.create_table(
        "business_service_capability_runs",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("invocation_id", sa.String(length=64), nullable=False),
        sa.Column("service_id", sa.String(length=128), nullable=False),
        sa.Column("service_version", sa.String(length=64), nullable=False),
        sa.Column("capability_id", sa.String(length=128), nullable=False),
        sa.Column("capability_version", sa.String(length=64), nullable=False),
        sa.Column("executor_kind", sa.String(length=24), nullable=False),
        sa.Column("owner_id", sa.String(length=64), nullable=False),
        sa.Column("subject_id", sa.String(length=128), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("workflow_task_id", sa.String(length=64), nullable=True),
        sa.Column("idempotency_key", sa.String(length=256), nullable=False),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "idempotency_key",
            name="uq_business_service_capability_run_idempotency",
        ),
    )
    for column in (
        "invocation_id",
        "service_id",
        "capability_id",
        "owner_id",
        "subject_id",
        "status",
        "workflow_task_id",
    ):
        op.create_index(
            f"ix_business_service_capability_runs_{column}",
            "business_service_capability_runs",
            [column],
            unique=False,
        )
    op.create_index(
        "ix_business_service_run_owner_invocation",
        "business_service_capability_runs",
        ["owner_id", "invocation_id", "updated_at"],
        unique=False,
    )
    op.create_index(
        "ix_business_service_run_owner_capability",
        "business_service_capability_runs",
        ["owner_id", "service_id", "capability_id", "updated_at"],
        unique=False,
    )

    # 焦点是导航指针，不是实例所有权或生命周期。复合主键保证同一会话可以分别聚焦
    # 不同垂直服务，也不会让切换客户覆盖仍在运行的其它 ServiceInvocation。
    op.create_table(
        "business_service_focuses",
        sa.Column("owner_id", sa.String(length=64), nullable=False),
        sa.Column("scope_id", sa.String(length=128), nullable=False),
        sa.Column("service_id", sa.String(length=128), nullable=False),
        sa.Column("invocation_id", sa.String(length=64), nullable=False),
        sa.Column("history_json", sa.JSON(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("owner_id", "scope_id", "service_id"),
    )
    op.create_index(
        "ix_business_service_focuses_invocation_id",
        "business_service_focuses",
        ["invocation_id"],
        unique=False,
    )

    # 服务级交互只处理实例歧义、路由补充和服务操作确认，不替代 WorkflowInteraction。
    op.create_table(
        "business_service_interactions",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("service_id", sa.String(length=128), nullable=False),
        sa.Column("service_version", sa.String(length=64), nullable=False),
        sa.Column("owner_id", sa.String(length=64), nullable=False),
        sa.Column("scope_id", sa.String(length=128), nullable=False),
        sa.Column("invocation_id", sa.String(length=64), nullable=True),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    for column in ("service_id", "owner_id", "scope_id", "invocation_id", "status"):
        op.create_index(
            f"ix_business_service_interactions_{column}",
            "business_service_interactions",
            [column],
            unique=False,
        )
    op.create_index(
        "ix_business_service_interaction_pending",
        "business_service_interactions",
        ["owner_id", "scope_id", "service_id", "status", "created_at"],
        unique=False,
    )

    # Receipt 是 Lead 一轮请求进入某个垂直服务时的唯一收据。先原子 claim，再允许
    # ServiceAgent 和 Capability 执行；最终响应写回同一行。这样即使 Lead 在同一轮
    # 重复调用 Tool，也只会复用稳定结果，不会重复创建任务或重复消费 Interaction。
    op.create_table(
        "business_service_request_receipts",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("request_id", sa.String(length=64), nullable=False),
        sa.Column("owner_id", sa.String(length=64), nullable=False),
        sa.Column("scope_id", sa.String(length=128), nullable=False),
        sa.Column("service_id", sa.String(length=128), nullable=False),
        sa.Column("lead_turn_key", sa.String(length=256), nullable=False),
        sa.Column("request_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("claim_status", sa.String(length=32), nullable=False),
        sa.Column("claim_token", sa.String(length=64), nullable=False),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("response_kind", sa.String(length=32), nullable=True),
        sa.Column("response_fingerprint", sa.String(length=64), nullable=True),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "owner_id",
            "scope_id",
            "service_id",
            "lead_turn_key",
            name="uq_business_service_receipt_turn",
        ),
    )
    for column in (
        "request_id",
        "owner_id",
        "scope_id",
        "service_id",
        "claim_status",
        "response_kind",
    ):
        op.create_index(
            f"ix_business_service_request_receipts_{column}",
            "business_service_request_receipts",
            [column],
            unique=False,
        )
    op.create_index(
        "ix_business_service_receipt_claim",
        "business_service_request_receipts",
        ["claim_status", "lease_expires_at"],
        unique=False,
    )

    # Attempt 把“一次 Capability Tool Call”从长期 ServiceInvocation 中拆出来。
    # 输入校验失败只终结当前 Attempt；执行结果不确定则保留为 INDETERMINATE，等待后续
    # 对账。没有这张表时，模型协议错误容易误伤整条 Primary Run，也无法安全判断重试。
    op.create_table(
        "business_service_capability_attempts",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("request_id", sa.String(length=64), nullable=False),
        sa.Column("owner_id", sa.String(length=64), nullable=False),
        sa.Column("scope_id", sa.String(length=128), nullable=False),
        sa.Column("service_id", sa.String(length=128), nullable=False),
        sa.Column("service_version", sa.String(length=64), nullable=False),
        sa.Column("capability_id", sa.String(length=128), nullable=False),
        sa.Column("capability_version", sa.String(length=64), nullable=False),
        sa.Column("invocation_id", sa.String(length=64), nullable=True),
        sa.Column("capability_run_id", sa.String(length=64), nullable=True),
        sa.Column("workflow_task_id", sa.String(length=64), nullable=True),
        sa.Column("service_interaction_id", sa.String(length=64), nullable=True),
        sa.Column("tool_call_id", sa.String(length=256), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("phase", sa.String(length=32), nullable=False),
        sa.Column("side_effect_state", sa.String(length=32), nullable=False),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "owner_id",
            "request_id",
            "capability_id",
            "tool_call_id",
            name="uq_business_service_attempt_tool_call",
        ),
    )
    for column in (
        "request_id",
        "owner_id",
        "scope_id",
        "service_id",
        "capability_id",
        "invocation_id",
        "capability_run_id",
        "workflow_task_id",
        "service_interaction_id",
        "status",
        "phase",
    ):
        op.create_index(
            f"ix_business_service_capability_attempts_{column}",
            "business_service_capability_attempts",
            [column],
            unique=False,
        )
    op.create_index(
        "ix_business_service_attempt_request",
        "business_service_capability_attempts",
        ["owner_id", "request_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_business_service_attempt_run",
        "business_service_capability_attempts",
        ["owner_id", "capability_run_id", "status", "created_at"],
        unique=False,
    )

    # 路由决定只追加，保存规则/AI/用户选择的来源、目标和有限模型用量，便于解释为什么
    # 进入某项 Capability；它不保存完整 Provider 消息，也不承担当前运行状态读取。
    op.create_table(
        "business_service_routing_decisions",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("service_id", sa.String(length=128), nullable=False),
        sa.Column("service_version", sa.String(length=64), nullable=False),
        sa.Column("owner_id", sa.String(length=64), nullable=False),
        sa.Column("scope_id", sa.String(length=128), nullable=False),
        sa.Column("invocation_id", sa.String(length=64), nullable=True),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("selected_capability_id", sa.String(length=128), nullable=True),
        sa.Column("target_decision_kind", sa.String(length=32), nullable=True),
        sa.Column("target_reason_code", sa.String(length=64), nullable=True),
        sa.Column("target_state_fingerprint", sa.String(length=64), nullable=True),
        sa.Column("target_candidate_ids_json", sa.JSON(), nullable=False),
        sa.Column("target_repair_round", sa.Integer(), nullable=False),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    for column in (
        "service_id",
        "owner_id",
        "scope_id",
        "invocation_id",
        "selected_capability_id",
        "target_decision_kind",
        "target_reason_code",
    ):
        op.create_index(
            f"ix_business_service_routing_decisions_{column}",
            "business_service_routing_decisions",
            [column],
            unique=False,
        )
    op.create_index(
        "ix_business_service_decision_owner_scope",
        "business_service_routing_decisions",
        ["owner_id", "scope_id", "service_id", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    """按依赖反序删除服务、工作流与主体记忆初始表。"""

    op.drop_table("business_service_routing_decisions")
    op.drop_table("business_service_capability_attempts")
    op.drop_table("business_service_request_receipts")
    op.drop_table("business_service_interactions")
    op.drop_table("business_service_focuses")
    op.drop_table("business_service_capability_runs")
    op.drop_table("business_service_invocations")
    op.drop_table("business_workflow_task_events")
    op.drop_table("business_workflow_tasks")
    op.drop_table("business_subject_memory_draft_revisions")
    op.drop_table("business_subject_memory_drafts")
    op.drop_table("business_subject_memory_revisions")
    op.drop_table("business_subject_memories")
