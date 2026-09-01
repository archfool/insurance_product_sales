"""垂直服务运行快照的 SQLAlchemy Row 与 SQL Repository。

本模块把 ``ServiceInvocation``、``ServiceCapabilityRun``、``ServiceInteraction``、
``ServiceRoutingDecision``、``ServiceRequestReceipt`` 和 ``ServiceCapabilityAttempt``
的完整 Pydantic 快照保存到 JSON，同时把 owner、service、scope、status、phase、
revision 和谱系等高频查询字段物化为普通列。这样的分工与现有 Workflow 持久化一致：
JSON 负责完整恢复，物化列负责访问控制、筛选、唯一约束和 CAS。

服务层表不复制 ``TaskInstance``。Workflow 能力只在 ``workflow_task_id`` 中保存关联，
真实 DAG 状态仍由 ``SqlTaskRepository`` 管理。若在本表再次保存整张 Workflow 快照，
两份状态会在进程中断或并发推进后出现不同 revision，无法判断哪一份才是权威数据。

SQLite 的 ``DateTime(timezone=True)`` 不会像 PostgreSQL 那样保留 ``tzinfo``。因此，本模块
从物化列恢复 Pydantic Model 时，必须先把所有时间统一成带 UTC 时区的 ``datetime``。
JSON 快照虽然仍保留 ``Z`` 后缀，但物化列会覆盖其中的查询字段；如果直接使用 SQLite
返回的无时区值，同一时刻会在不可变身份校验中被误判为 ``created_at`` 发生了变化，
随后 Run、Attempt 和 Receipt 都无法完成正常状态迁移。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    DateTime,
    Index,
    Integer,
    String,
    UniqueConstraint,
    case,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from business_platform.persistence.base import Base
from business_platform.services.models import (
    ServiceCapabilityAttempt,
    ServiceCapabilityAttemptStatus,
    ServiceCapabilityRun,
    ServiceFocus,
    ServiceInteraction,
    ServiceInteractionStatus,
    ServiceInvocation,
    ServiceInvocationStatus,
    ServiceRequestReceipt,
    ServiceRequestReceiptClaimStatus,
    ServiceRoutingDecision,
)
from business_platform.services.repository import (
    ServiceConflictError,
    ServiceRepository,
    validate_attempt_identity_unchanged,
    validate_interaction_identity_unchanged,
    validate_invocation_identity_unchanged,
    validate_receipt_identity_unchanged,
    validate_run_identity_unchanged,
)


def _as_utc(value: datetime) -> datetime:
    """把 SQL 物化列中的必填时间恢复成统一的 UTC 时间。

    SQLite 不能保存 ``DateTime(timezone=True)`` 的时区信息，所以它回读出的时间通常没有
    ``tzinfo``。本项目写入这些列时使用的都是 UTC；这里直接补上 ``UTC``，表示“原值本来
    就是 UTC”，不能按运行机器的本地时区再次换算。PostgreSQL 等后端返回的时间已经带
    时区，此时使用 ``astimezone(UTC)`` 保留同一时刻并统一表示方式。

    这个函数同时服务于 Row→Model 恢复和租约比较。如果省略读取边界的归一化，
    ``ServiceRepository`` 会把 SQLite 丢失时区造成的差异误判成身份字段被修改。
    """

    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _optional_as_utc(value: datetime | None) -> datetime | None:
    """恢复可空 SQL 时间；``None`` 保持未设置，其余值交给 ``_as_utc()``。

    ``execution_lease_expires_at`` 和 ``resolved_at`` 在对应状态尚未发生时合法为空。
    单独保留这个 helper，可以让每个 Row→Model 映射明确表达数据库列是否可空，避免各处
    重复条件判断，或者误把“尚未发生”转换成一个伪造时间。
    """

    return None if value is None else _as_utc(value)


class ServiceInvocationRow(Base):
    """``business_service_invocations`` 中一个服务实例的当前物化快照。"""

    __tablename__ = "business_service_invocations"
    __table_args__ = (
        Index(
            "ix_business_service_invocation_owner_scope_service",
            "owner_id",
            "scope_id",
            "service_id",
            "updated_at",
        ),
        Index(
            "ix_business_service_invocation_owner_service_subject",
            "owner_id",
            "service_id",
            "subject_id",
            "updated_at",
        ),
        Index(
            "ix_business_service_invocation_owner_root",
            "owner_id",
            "root_invocation_id",
            "depth",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    service_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    service_version: Mapped[str] = mapped_column(String(64), nullable=False)
    owner_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    scope_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    thread_id: Mapped[str | None] = mapped_column(String(64), index=True)
    subject_id: Mapped[str | None] = mapped_column(String(128), index=True)
    parent_invocation_id: Mapped[str | None] = mapped_column(String(64), index=True)
    root_invocation_id: Mapped[str] = mapped_column(
        String(64), nullable=False, index=True
    )
    return_to_invocation_id: Mapped[str | None] = mapped_column(String(64))
    depth: Mapped[int] = mapped_column(Integer, nullable=False)
    call_mode: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    execution_token: Mapped[str | None] = mapped_column(String(64), index=True)
    execution_lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class ServiceCapabilityRunRow(Base):
    """``business_service_capability_runs`` 中一次能力运行的当前快照。"""

    __tablename__ = "business_service_capability_runs"
    __table_args__ = (
        Index(
            "ix_business_service_run_owner_invocation",
            "owner_id",
            "invocation_id",
            "updated_at",
        ),
        Index(
            "ix_business_service_run_owner_capability",
            "owner_id",
            "service_id",
            "capability_id",
            "updated_at",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    invocation_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    service_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    service_version: Mapped[str] = mapped_column(String(64), nullable=False)
    capability_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    capability_version: Mapped[str] = mapped_column(String(64), nullable=False)
    executor_kind: Mapped[str] = mapped_column(String(24), nullable=False)
    owner_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    subject_id: Mapped[str | None] = mapped_column(String(128), index=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    workflow_task_id: Mapped[str | None] = mapped_column(String(64), index=True)
    idempotency_key: Mapped[str] = mapped_column(
        String(256), nullable=False, unique=True
    )
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class ServiceFocusRow(Base):
    """owner、会话范围和服务三元组对应的当前导航焦点。"""

    __tablename__ = "business_service_focuses"

    owner_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    service_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    invocation_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    history_json: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class ServiceInteractionRow(Base):
    """服务路由层的一项待答或已解决交互。"""

    __tablename__ = "business_service_interactions"
    __table_args__ = (
        Index(
            "ix_business_service_interaction_pending",
            "owner_id",
            "scope_id",
            "service_id",
            "status",
            "created_at",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    service_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    service_version: Mapped[str] = mapped_column(String(64), nullable=False)
    owner_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    scope_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    invocation_id: Mapped[str | None] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ServiceRoutingDecisionRow(Base):
    """服务路由规则、AI 和用户选择产生的只追加审计记录。"""

    __tablename__ = "business_service_routing_decisions"
    __table_args__ = (
        Index(
            "ix_business_service_decision_owner_scope",
            "owner_id",
            "scope_id",
            "service_id",
            "created_at",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    service_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    service_version: Mapped[str] = mapped_column(String(64), nullable=False)
    owner_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    scope_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    invocation_id: Mapped[str | None] = mapped_column(String(64), index=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    selected_capability_id: Mapped[str | None] = mapped_column(String(128), index=True)
    # TargetPolicy 的结论不能只埋在 payload_json 中。把决定种类、稳定原因码和
    # 候选快照物化后，运维人员无需解析整段模型输出，也能回答“为什么执行/为什么
    # 追问/为什么拒绝”。这些列只用于审计和检索，完整记录仍以 payload_json 为准。
    target_decision_kind: Mapped[str | None] = mapped_column(String(32), index=True)
    target_reason_code: Mapped[str | None] = mapped_column(String(64), index=True)
    target_state_fingerprint: Mapped[str | None] = mapped_column(String(64))
    target_candidate_ids_json: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    target_repair_round: Mapped[int] = mapped_column(Integer, nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class ServiceRequestReceiptRow(Base):
    """同一 Lead Run 进入一个垂直服务时的唯一防重收据。"""

    __tablename__ = "business_service_request_receipts"
    __table_args__ = (
        UniqueConstraint(
            "owner_id",
            "scope_id",
            "service_id",
            "lead_turn_key",
            name="uq_business_service_receipt_turn",
        ),
        Index(
            "ix_business_service_receipt_claim",
            "claim_status",
            "lease_expires_at",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    request_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    owner_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    scope_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    service_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    lead_turn_key: Mapped[str] = mapped_column(String(256), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    claim_status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    claim_token: Mapped[str] = mapped_column(String(64), nullable=False)
    lease_expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    response_kind: Mapped[str | None] = mapped_column(String(32), index=True)
    response_fingerprint: Mapped[str | None] = mapped_column(String(64))
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class ServiceCapabilityAttemptRow(Base):
    """一次 Capability Tool Call 的独立执行尝试和对账状态。"""

    __tablename__ = "business_service_capability_attempts"
    __table_args__ = (
        UniqueConstraint(
            "owner_id",
            "request_id",
            "capability_id",
            "tool_call_id",
            name="uq_business_service_attempt_tool_call",
        ),
        Index(
            "ix_business_service_attempt_request",
            "owner_id",
            "request_id",
            "created_at",
        ),
        Index(
            "ix_business_service_attempt_run",
            "owner_id",
            "capability_run_id",
            "status",
            "created_at",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    request_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    owner_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    scope_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    service_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    service_version: Mapped[str] = mapped_column(String(64), nullable=False)
    capability_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    capability_version: Mapped[str] = mapped_column(String(64), nullable=False)
    invocation_id: Mapped[str | None] = mapped_column(String(64), index=True)
    capability_run_id: Mapped[str | None] = mapped_column(String(64), index=True)
    workflow_task_id: Mapped[str | None] = mapped_column(String(64), index=True)
    service_interaction_id: Mapped[str | None] = mapped_column(String(64), index=True)
    tool_call_id: Mapped[str] = mapped_column(String(256), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    phase: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    side_effect_state: Mapped[str] = mapped_column(String(32), nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class SqlServiceRepository(ServiceRepository):
    """SQLite 与 PostgreSQL 共用的服务运行 Repository。

    可变对象的更新条件同时包含 ID、owner 和 revision。创建期身份先由 Python 读取并
    校验，随后仍由 SQL CAS 抵抗读取后的并发竞争。焦点使用原子 upsert，路由决定只
    INSERT；这些语义与内存实现保持一致。

    本类还负责把“完整 JSON 快照”和“用于查询及 CAS 的物化列”重新合成为同一个业务
    Model。物化列是身份、状态和租约的数据库权威值，因此不能简单退回 JSON 值；但所有
    物化时间必须先经 ``_as_utc()`` 或 ``_optional_as_utc()`` 恢复运行时合同。若没有这个
    边界，SQLite 的存储细节会泄漏到 ``ServiceRepository``，合法更新可能被拒绝，
    ``ServiceRequestReceipt`` 也无法最终化。
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sf = session_factory

    @staticmethod
    def _validate_limit(limit: int) -> None:
        if limit < 1 or limit > 500:
            raise ValueError("service repository limit must be between 1 and 500")

    @staticmethod
    def _invocation_payload(value: ServiceInvocation) -> dict[str, Any]:
        return value.model_dump(mode="json")

    @staticmethod
    def _invocation(row: ServiceInvocationRow) -> ServiceInvocation:
        payload = dict(row.payload_json)
        payload.update(
            {
                "id": row.id,
                "service_id": row.service_id,
                "service_version": row.service_version,
                "owner_id": row.owner_id,
                "scope_id": row.scope_id,
                "thread_id": row.thread_id,
                "subject_id": row.subject_id,
                "parent_invocation_id": row.parent_invocation_id,
                "root_invocation_id": row.root_invocation_id,
                "return_to_invocation_id": row.return_to_invocation_id,
                "depth": row.depth,
                "call_mode": row.call_mode,
                "status": row.status,
                "execution_token": row.execution_token,
                # 下面三个值来自物化时间列，而不是 JSON 快照。先恢复 UTC，
                # 再交给 Model 和租约校验，避免 SQLite 的无时区值泄漏到业务层。
                "execution_lease_expires_at": _optional_as_utc(
                    row.execution_lease_expires_at
                ),
                "revision": row.revision,
                "created_at": _as_utc(row.created_at),
                "updated_at": _as_utc(row.updated_at),
            }
        )
        return ServiceInvocation.model_validate(payload)

    @classmethod
    def _invocation_row(cls, value: ServiceInvocation) -> ServiceInvocationRow:
        return ServiceInvocationRow(
            id=value.id,
            service_id=value.service_id,
            service_version=value.service_version,
            owner_id=value.owner_id,
            scope_id=value.scope_id,
            thread_id=value.thread_id,
            subject_id=value.subject_id,
            parent_invocation_id=value.parent_invocation_id,
            root_invocation_id=value.root_invocation_id,
            return_to_invocation_id=value.return_to_invocation_id,
            depth=value.depth,
            call_mode=value.call_mode.value,
            status=value.status.value,
            execution_token=value.execution_token,
            execution_lease_expires_at=value.execution_lease_expires_at,
            payload_json=cls._invocation_payload(value),
            revision=value.revision,
            created_at=value.created_at,
            updated_at=value.updated_at,
        )

    @staticmethod
    def _run_payload(value: ServiceCapabilityRun) -> dict[str, Any]:
        return value.model_dump(mode="json")

    @staticmethod
    def _run(row: ServiceCapabilityRunRow) -> ServiceCapabilityRun:
        payload = dict(row.payload_json)
        payload.update(
            {
                "id": row.id,
                "invocation_id": row.invocation_id,
                "service_id": row.service_id,
                "service_version": row.service_version,
                "capability_id": row.capability_id,
                "capability_version": row.capability_version,
                "executor_kind": row.executor_kind,
                "owner_id": row.owner_id,
                "subject_id": row.subject_id,
                "status": row.status,
                "workflow_task_id": row.workflow_task_id,
                "idempotency_key": row.idempotency_key,
                "revision": row.revision,
                "created_at": _as_utc(row.created_at),
                "updated_at": _as_utc(row.updated_at),
            }
        )
        return ServiceCapabilityRun.model_validate(payload)

    @classmethod
    def _run_row(cls, value: ServiceCapabilityRun) -> ServiceCapabilityRunRow:
        return ServiceCapabilityRunRow(
            id=value.id,
            invocation_id=value.invocation_id,
            service_id=value.service_id,
            service_version=value.service_version,
            capability_id=value.capability_id,
            capability_version=value.capability_version,
            executor_kind=value.executor_kind.value,
            owner_id=value.owner_id,
            subject_id=value.subject_id,
            status=value.status.value,
            workflow_task_id=value.workflow_task_id,
            idempotency_key=value.idempotency_key,
            payload_json=cls._run_payload(value),
            revision=value.revision,
            created_at=value.created_at,
            updated_at=value.updated_at,
        )

    @staticmethod
    def _interaction(row: ServiceInteractionRow) -> ServiceInteraction:
        payload = dict(row.payload_json)
        payload.update(
            {
                "id": row.id,
                "service_id": row.service_id,
                "service_version": row.service_version,
                "owner_id": row.owner_id,
                "scope_id": row.scope_id,
                "invocation_id": row.invocation_id,
                "kind": row.kind,
                "status": row.status,
                "revision": row.revision,
                "created_at": _as_utc(row.created_at),
                "resolved_at": _optional_as_utc(row.resolved_at),
            }
        )
        return ServiceInteraction.model_validate(payload)

    @staticmethod
    def _interaction_row(value: ServiceInteraction) -> ServiceInteractionRow:
        return ServiceInteractionRow(
            id=value.id,
            service_id=value.service_id,
            service_version=value.service_version,
            owner_id=value.owner_id,
            scope_id=value.scope_id,
            invocation_id=value.invocation_id,
            kind=value.kind.value,
            status=value.status.value,
            payload_json=value.model_dump(mode="json"),
            revision=value.revision,
            created_at=value.created_at,
            resolved_at=value.resolved_at,
        )

    @staticmethod
    def _decision(row: ServiceRoutingDecisionRow) -> ServiceRoutingDecision:
        payload = dict(row.payload_json)
        payload.update(
            {
                "id": row.id,
                "service_id": row.service_id,
                "service_version": row.service_version,
                "owner_id": row.owner_id,
                "scope_id": row.scope_id,
                "invocation_id": row.invocation_id,
                "source": row.source,
                "selected_capability_id": row.selected_capability_id,
                "target_decision_kind": row.target_decision_kind,
                "target_reason_code": row.target_reason_code,
                "target_state_fingerprint": row.target_state_fingerprint,
                "target_candidate_ids": tuple(row.target_candidate_ids_json),
                "target_repair_round": row.target_repair_round,
                "created_at": _as_utc(row.created_at),
            }
        )
        return ServiceRoutingDecision.model_validate(payload)

    @staticmethod
    def _receipt(row: ServiceRequestReceiptRow) -> ServiceRequestReceipt:
        payload = dict(row.payload_json)
        payload.update(
            {
                "id": row.id,
                "request_id": row.request_id,
                "owner_id": row.owner_id,
                "scope_id": row.scope_id,
                "service_id": row.service_id,
                "lead_turn_key": row.lead_turn_key,
                "request_fingerprint": row.request_fingerprint,
                "claim_status": row.claim_status,
                "claim_token": row.claim_token,
                "lease_expires_at": _as_utc(row.lease_expires_at),
                "response_kind": row.response_kind,
                "response_fingerprint": row.response_fingerprint,
                "revision": row.revision,
                "created_at": _as_utc(row.created_at),
                "updated_at": _as_utc(row.updated_at),
            }
        )
        return ServiceRequestReceipt.model_validate(payload)

    @staticmethod
    def _receipt_row(value: ServiceRequestReceipt) -> ServiceRequestReceiptRow:
        return ServiceRequestReceiptRow(
            id=value.id,
            request_id=value.request_id,
            owner_id=value.owner_id,
            scope_id=value.scope_id,
            service_id=value.service_id,
            lead_turn_key=value.lead_turn_key,
            request_fingerprint=value.request_fingerprint,
            claim_status=value.claim_status.value,
            claim_token=value.claim_token,
            lease_expires_at=value.lease_expires_at,
            response_kind=(
                value.response_kind.value if value.response_kind is not None else None
            ),
            response_fingerprint=value.response_fingerprint,
            payload_json=value.model_dump(mode="json"),
            revision=value.revision,
            created_at=value.created_at,
            updated_at=value.updated_at,
        )

    @staticmethod
    def _attempt(row: ServiceCapabilityAttemptRow) -> ServiceCapabilityAttempt:
        payload = dict(row.payload_json)
        payload.update(
            {
                "id": row.id,
                "request_id": row.request_id,
                "owner_id": row.owner_id,
                "scope_id": row.scope_id,
                "service_id": row.service_id,
                "service_version": row.service_version,
                "capability_id": row.capability_id,
                "capability_version": row.capability_version,
                "invocation_id": row.invocation_id,
                "capability_run_id": row.capability_run_id,
                "workflow_task_id": row.workflow_task_id,
                "service_interaction_id": row.service_interaction_id,
                "tool_call_id": row.tool_call_id,
                "status": row.status,
                "phase": row.phase,
                "side_effect_state": row.side_effect_state,
                "revision": row.revision,
                "created_at": _as_utc(row.created_at),
                "updated_at": _as_utc(row.updated_at),
            }
        )
        return ServiceCapabilityAttempt.model_validate(payload)

    @staticmethod
    def _attempt_row(
        value: ServiceCapabilityAttempt,
    ) -> ServiceCapabilityAttemptRow:
        return ServiceCapabilityAttemptRow(
            id=value.id,
            request_id=value.request_id,
            owner_id=value.owner_id,
            scope_id=value.scope_id,
            service_id=value.service_id,
            service_version=value.service_version,
            capability_id=value.capability_id,
            capability_version=value.capability_version,
            invocation_id=value.invocation_id,
            capability_run_id=value.capability_run_id,
            workflow_task_id=value.workflow_task_id,
            service_interaction_id=value.service_interaction_id,
            tool_call_id=value.tool_call_id,
            status=value.status.value,
            phase=value.phase.value,
            side_effect_state=value.side_effect_state.value,
            payload_json=value.model_dump(mode="json"),
            revision=value.revision,
            created_at=value.created_at,
            updated_at=value.updated_at,
        )

    async def create_invocation(
        self, invocation: ServiceInvocation
    ) -> ServiceInvocation:
        if invocation.revision != 0:
            raise ServiceConflictError(
                "new service invocation must start at revision 0"
            )
        try:
            async with self._sf() as session, session.begin():
                session.add(self._invocation_row(invocation))
        except IntegrityError as exc:
            raise ServiceConflictError(
                f"service invocation already exists: {invocation.id}"
            ) from exc
        return invocation.model_copy(deep=True)

    async def get_invocation(
        self, invocation_id: str, *, owner_id: str
    ) -> ServiceInvocation | None:
        async with self._sf() as session:
            row = await session.scalar(
                select(ServiceInvocationRow).where(
                    ServiceInvocationRow.id == invocation_id,
                    ServiceInvocationRow.owner_id == owner_id,
                )
            )
            return self._invocation(row) if row is not None else None

    async def list_invocations(
        self,
        *,
        owner_id: str,
        service_id: str,
        scope_id: str | None = None,
        subject_id: str | None = None,
        statuses: frozenset[ServiceInvocationStatus] | None = None,
        limit: int = 100,
    ) -> tuple[ServiceInvocation, ...]:
        self._validate_limit(limit)
        stmt = select(ServiceInvocationRow).where(
            ServiceInvocationRow.owner_id == owner_id,
            ServiceInvocationRow.service_id == service_id,
        )
        if scope_id is not None:
            stmt = stmt.where(ServiceInvocationRow.scope_id == scope_id)
        if subject_id is not None:
            stmt = stmt.where(ServiceInvocationRow.subject_id == subject_id)
        if statuses is not None:
            stmt = stmt.where(
                ServiceInvocationRow.status.in_([item.value for item in statuses])
            )
        stmt = stmt.order_by(
            ServiceInvocationRow.updated_at.desc(), ServiceInvocationRow.id.desc()
        ).limit(limit)
        async with self._sf() as session:
            rows = (await session.execute(stmt)).scalars().all()
        return tuple(self._invocation(row) for row in rows)

    async def save_invocation(
        self,
        invocation: ServiceInvocation,
        *,
        expected_revision: int,
    ) -> ServiceInvocation:
        if invocation.revision != expected_revision + 1:
            raise ServiceConflictError(
                "saved service invocation revision must equal expected_revision + 1"
            )
        async with self._sf() as session, session.begin():
            current_row = await session.scalar(
                select(ServiceInvocationRow).where(
                    ServiceInvocationRow.id == invocation.id,
                    ServiceInvocationRow.owner_id == invocation.owner_id,
                )
            )
            if current_row is None or current_row.revision != expected_revision:
                raise ServiceConflictError("service invocation revision changed")
            current = self._invocation(current_row)
            # Invocation 租约是独立的短期执行归属。普通业务状态保存可能与心跳同时发生，
            # 因此必须沿用数据库当前 token/expiry，不能让调用方较旧的 Pydantic 快照覆盖
            # 刚刚续租的物化列。读取时 `_invocation()` 会再次用物化列覆盖 JSON，所以即使
            # 心跳在本次读取后又推进，权威租约仍不会被 payload_json 中的旧值反向覆盖。
            stored = invocation.model_copy(
                update={
                    "execution_token": current.execution_token,
                    "execution_lease_expires_at": (current.execution_lease_expires_at),
                }
            )
            validate_invocation_identity_unchanged(current, stored)
            result = await session.execute(
                update(ServiceInvocationRow)
                .where(
                    ServiceInvocationRow.id == invocation.id,
                    ServiceInvocationRow.owner_id == invocation.owner_id,
                    ServiceInvocationRow.revision == expected_revision,
                )
                .values(
                    subject_id=stored.subject_id,
                    status=stored.status.value,
                    # execution_token 与 execution_lease_expires_at 故意不在普通业务
                    # UPDATE 中；只有专用租约方法可以改变这两个物化列。
                    payload_json=self._invocation_payload(stored),
                    revision=stored.revision,
                    updated_at=stored.updated_at,
                )
            )
            if result.rowcount != 1:
                raise ServiceConflictError("service invocation revision changed")
        return stored.model_copy(deep=True)

    async def acquire_invocation_lease(
        self,
        invocation_id: str,
        *,
        owner_id: str,
        execution_token: str,
        lease_expires_at: datetime,
        now: datetime,
    ) -> ServiceInvocation:
        if _as_utc(lease_expires_at) <= _as_utc(now):
            raise ValueError("service invocation lease must expire in the future")
        async with self._sf() as session, session.begin():
            row = await session.scalar(
                select(ServiceInvocationRow).where(
                    ServiceInvocationRow.id == invocation_id,
                    ServiceInvocationRow.owner_id == owner_id,
                )
            )
            if row is None:
                raise ServiceConflictError("service invocation is unavailable")
            current = self._invocation(row)
            if current.execution_token is not None and (
                current.execution_token != execution_token
                and current.execution_lease_expires_at is not None
                and _as_utc(current.execution_lease_expires_at) > _as_utc(now)
            ):
                raise ServiceConflictError(
                    "service invocation is already being executed"
                )
            updated = ServiceInvocation.model_validate(
                {
                    **current.model_dump(mode="python"),
                    "execution_token": execution_token,
                    "execution_lease_expires_at": lease_expires_at,
                    "revision": current.revision + 1,
                    "updated_at": now,
                }
            )
            result = await session.execute(
                update(ServiceInvocationRow)
                .where(
                    ServiceInvocationRow.id == invocation_id,
                    ServiceInvocationRow.owner_id == owner_id,
                    ServiceInvocationRow.revision == current.revision,
                    or_(
                        ServiceInvocationRow.execution_token.is_(None),
                        ServiceInvocationRow.execution_token == execution_token,
                        ServiceInvocationRow.execution_lease_expires_at <= now,
                    ),
                )
                .values(
                    execution_token=execution_token,
                    execution_lease_expires_at=lease_expires_at,
                    payload_json=self._invocation_payload(updated),
                    revision=updated.revision,
                    updated_at=now,
                )
            )
            if result.rowcount != 1:
                raise ServiceConflictError("service invocation lease changed")
        return updated

    async def renew_invocation_lease(
        self,
        invocation_id: str,
        *,
        owner_id: str,
        execution_token: str,
        lease_expires_at: datetime,
        now: datetime,
    ) -> bool:
        """原子延长未过期 Invocation 租约，不写业务 JSON、revision 或更新时间。"""

        if _as_utc(lease_expires_at) <= _as_utc(now):
            raise ValueError("service invocation lease must expire in the future")
        async with self._sf() as session, session.begin():
            result = await session.execute(
                update(ServiceInvocationRow)
                .where(
                    ServiceInvocationRow.id == invocation_id,
                    ServiceInvocationRow.owner_id == owner_id,
                    ServiceInvocationRow.execution_token == execution_token,
                    ServiceInvocationRow.execution_lease_expires_at.is_not(None),
                    ServiceInvocationRow.execution_lease_expires_at > now,
                )
                .values(
                    execution_lease_expires_at=case(
                        (
                            ServiceInvocationRow.execution_lease_expires_at
                            < lease_expires_at,
                            lease_expires_at,
                        ),
                        else_=ServiceInvocationRow.execution_lease_expires_at,
                    )
                )
            )
        return result.rowcount == 1

    async def release_invocation_lease(
        self,
        invocation_id: str,
        *,
        owner_id: str,
        execution_token: str,
        now: datetime,
    ) -> ServiceInvocation:
        async with self._sf() as session, session.begin():
            row = await session.scalar(
                select(ServiceInvocationRow).where(
                    ServiceInvocationRow.id == invocation_id,
                    ServiceInvocationRow.owner_id == owner_id,
                )
            )
            if row is None:
                raise ServiceConflictError("service invocation is unavailable")
            current = self._invocation(row)
            if current.execution_token != execution_token:
                raise ServiceConflictError("service invocation lease token changed")
            updated = ServiceInvocation.model_validate(
                {
                    **current.model_dump(mode="python"),
                    "execution_token": None,
                    "execution_lease_expires_at": None,
                    "revision": current.revision + 1,
                    "updated_at": now,
                }
            )
            result = await session.execute(
                update(ServiceInvocationRow)
                .where(
                    ServiceInvocationRow.id == invocation_id,
                    ServiceInvocationRow.owner_id == owner_id,
                    ServiceInvocationRow.revision == current.revision,
                    ServiceInvocationRow.execution_token == execution_token,
                )
                .values(
                    execution_token=None,
                    execution_lease_expires_at=None,
                    payload_json=self._invocation_payload(updated),
                    revision=updated.revision,
                    updated_at=now,
                )
            )
            if result.rowcount != 1:
                raise ServiceConflictError("service invocation lease changed")
        return updated

    async def create_run(self, run: ServiceCapabilityRun) -> ServiceCapabilityRun:
        if run.revision != 0:
            raise ServiceConflictError("new capability run must start at revision 0")
        try:
            async with self._sf() as session, session.begin():
                invocation = await session.scalar(
                    select(ServiceInvocationRow).where(
                        ServiceInvocationRow.id == run.invocation_id,
                        ServiceInvocationRow.owner_id == run.owner_id,
                        ServiceInvocationRow.service_id == run.service_id,
                        ServiceInvocationRow.service_version == run.service_version,
                    )
                )
                if invocation is None:
                    raise ServiceConflictError(
                        "capability run does not belong to an existing invocation"
                    )
                session.add(self._run_row(run))
        except IntegrityError as exc:
            raise ServiceConflictError(
                "capability run id or idempotency key already exists"
            ) from exc
        return run.model_copy(deep=True)

    async def get_run(
        self, run_id: str, *, owner_id: str
    ) -> ServiceCapabilityRun | None:
        async with self._sf() as session:
            row = await session.scalar(
                select(ServiceCapabilityRunRow).where(
                    ServiceCapabilityRunRow.id == run_id,
                    ServiceCapabilityRunRow.owner_id == owner_id,
                )
            )
            return self._run(row) if row is not None else None

    async def list_runs(
        self,
        *,
        owner_id: str,
        invocation_id: str,
        limit: int = 100,
    ) -> tuple[ServiceCapabilityRun, ...]:
        self._validate_limit(limit)
        stmt = (
            select(ServiceCapabilityRunRow)
            .where(
                ServiceCapabilityRunRow.owner_id == owner_id,
                ServiceCapabilityRunRow.invocation_id == invocation_id,
            )
            .order_by(
                ServiceCapabilityRunRow.updated_at.desc(),
                ServiceCapabilityRunRow.id.desc(),
            )
            .limit(limit)
        )
        async with self._sf() as session:
            rows = (await session.execute(stmt)).scalars().all()
        return tuple(self._run(row) for row in rows)

    async def save_run(
        self,
        run: ServiceCapabilityRun,
        *,
        expected_revision: int,
    ) -> ServiceCapabilityRun:
        if run.revision != expected_revision + 1:
            raise ServiceConflictError(
                "saved capability run revision must equal expected_revision + 1"
            )
        async with self._sf() as session, session.begin():
            current_row = await session.scalar(
                select(ServiceCapabilityRunRow).where(
                    ServiceCapabilityRunRow.id == run.id,
                    ServiceCapabilityRunRow.owner_id == run.owner_id,
                )
            )
            if current_row is None or current_row.revision != expected_revision:
                raise ServiceConflictError("capability run revision changed")
            validate_run_identity_unchanged(self._run(current_row), run)
            result = await session.execute(
                update(ServiceCapabilityRunRow)
                .where(
                    ServiceCapabilityRunRow.id == run.id,
                    ServiceCapabilityRunRow.owner_id == run.owner_id,
                    ServiceCapabilityRunRow.revision == expected_revision,
                )
                .values(
                    subject_id=run.subject_id,
                    status=run.status.value,
                    workflow_task_id=run.workflow_task_id,
                    payload_json=self._run_payload(run),
                    revision=run.revision,
                    updated_at=run.updated_at,
                )
            )
            if result.rowcount != 1:
                raise ServiceConflictError("capability run revision changed")
        return run.model_copy(deep=True)

    async def get_focus(
        self, *, owner_id: str, scope_id: str, service_id: str
    ) -> ServiceFocus | None:
        async with self._sf() as session:
            row = await session.get(
                ServiceFocusRow,
                {
                    "owner_id": owner_id,
                    "scope_id": scope_id,
                    "service_id": service_id,
                },
            )
            if row is None:
                return None
            return ServiceFocus(
                owner_id=row.owner_id,
                scope_id=row.scope_id,
                service_id=row.service_id,
                invocation_id=row.invocation_id,
                history=tuple(row.history_json),
                updated_at=_as_utc(row.updated_at),
            )

    async def set_focus(self, focus: ServiceFocus) -> ServiceFocus:
        values = {
            "owner_id": focus.owner_id,
            "scope_id": focus.scope_id,
            "service_id": focus.service_id,
            "invocation_id": focus.invocation_id,
            "history_json": list(focus.history),
            "updated_at": focus.updated_at,
        }
        async with self._sf() as session, session.begin():
            dialect = session.bind.dialect.name
            if dialect == "sqlite":
                stmt = sqlite_insert(ServiceFocusRow).values(**values)
                stmt = stmt.on_conflict_do_update(
                    index_elements=["owner_id", "scope_id", "service_id"],
                    set_={
                        "invocation_id": focus.invocation_id,
                        "history_json": list(focus.history),
                        "updated_at": focus.updated_at,
                    },
                )
            elif dialect == "postgresql":
                stmt = postgresql_insert(ServiceFocusRow).values(**values)
                stmt = stmt.on_conflict_do_update(
                    index_elements=["owner_id", "scope_id", "service_id"],
                    set_={
                        "invocation_id": focus.invocation_id,
                        "history_json": list(focus.history),
                        "updated_at": focus.updated_at,
                    },
                )
            else:
                # 当前业务包只支持 SQLite/PostgreSQL。明确失败可避免其它方言用非原子
                # 的 SELECT+INSERT 模拟焦点首次写入并在并发时产生唯一键异常。
                raise RuntimeError(
                    f"unsupported SQL dialect for service focus upsert: {dialect}"
                )
            await session.execute(stmt)
        return focus.model_copy(deep=True)

    async def create_interaction(
        self, interaction: ServiceInteraction
    ) -> ServiceInteraction:
        if interaction.revision != 0:
            raise ServiceConflictError(
                "new service interaction must start at revision 0"
            )
        try:
            async with self._sf() as session, session.begin():
                session.add(self._interaction_row(interaction))
        except IntegrityError as exc:
            raise ServiceConflictError(
                f"service interaction already exists: {interaction.id}"
            ) from exc
        return interaction.model_copy(deep=True)

    async def get_interaction(
        self, interaction_id: str, *, owner_id: str
    ) -> ServiceInteraction | None:
        async with self._sf() as session:
            row = await session.scalar(
                select(ServiceInteractionRow).where(
                    ServiceInteractionRow.id == interaction_id,
                    ServiceInteractionRow.owner_id == owner_id,
                )
            )
            return self._interaction(row) if row is not None else None

    async def list_interactions(
        self,
        *,
        owner_id: str,
        service_id: str,
        scope_id: str,
        invocation_id: str | None = None,
        statuses: frozenset[ServiceInteractionStatus] | None = None,
        limit: int = 100,
    ) -> tuple[ServiceInteraction, ...]:
        """按 owner/service/scope 查询最近交互，并可显式限定状态集合。"""

        self._validate_limit(limit)
        stmt = select(ServiceInteractionRow).where(
            ServiceInteractionRow.owner_id == owner_id,
            ServiceInteractionRow.service_id == service_id,
            ServiceInteractionRow.scope_id == scope_id,
        )
        if invocation_id is not None:
            stmt = stmt.where(ServiceInteractionRow.invocation_id == invocation_id)
        if statuses is not None:
            stmt = stmt.where(
                ServiceInteractionRow.status.in_([item.value for item in statuses])
            )
        stmt = stmt.order_by(
            ServiceInteractionRow.created_at.desc(),
            ServiceInteractionRow.id.desc(),
        ).limit(limit)
        async with self._sf() as session:
            rows = (await session.execute(stmt)).scalars().all()
        return tuple(self._interaction(row) for row in rows)

    async def save_interaction(
        self,
        interaction: ServiceInteraction,
        *,
        expected_revision: int,
    ) -> ServiceInteraction:
        if interaction.revision != expected_revision + 1:
            raise ServiceConflictError(
                "saved interaction revision must equal expected_revision + 1"
            )
        async with self._sf() as session, session.begin():
            current_row = await session.scalar(
                select(ServiceInteractionRow).where(
                    ServiceInteractionRow.id == interaction.id,
                    ServiceInteractionRow.owner_id == interaction.owner_id,
                )
            )
            if current_row is None or current_row.revision != expected_revision:
                raise ServiceConflictError("service interaction revision changed")
            validate_interaction_identity_unchanged(
                self._interaction(current_row), interaction
            )
            result = await session.execute(
                update(ServiceInteractionRow)
                .where(
                    ServiceInteractionRow.id == interaction.id,
                    ServiceInteractionRow.owner_id == interaction.owner_id,
                    ServiceInteractionRow.revision == expected_revision,
                )
                .values(
                    status=interaction.status.value,
                    payload_json=interaction.model_dump(mode="json"),
                    revision=interaction.revision,
                    resolved_at=interaction.resolved_at,
                )
            )
            if result.rowcount != 1:
                raise ServiceConflictError("service interaction revision changed")
        return interaction.model_copy(deep=True)

    async def append_routing_decision(
        self, decision: ServiceRoutingDecision
    ) -> ServiceRoutingDecision:
        row = ServiceRoutingDecisionRow(
            id=decision.id,
            service_id=decision.service_id,
            service_version=decision.service_version,
            owner_id=decision.owner_id,
            scope_id=decision.scope_id,
            invocation_id=decision.invocation_id,
            source=decision.source.value,
            selected_capability_id=decision.selected_capability_id,
            target_decision_kind=(
                decision.target_decision_kind.value
                if decision.target_decision_kind is not None
                else None
            ),
            target_reason_code=(
                decision.target_reason_code.value
                if decision.target_reason_code is not None
                else None
            ),
            target_state_fingerprint=decision.target_state_fingerprint,
            target_candidate_ids_json=list(decision.target_candidate_ids),
            target_repair_round=decision.target_repair_round,
            payload_json=decision.model_dump(mode="json"),
            created_at=decision.created_at,
        )
        try:
            async with self._sf() as session, session.begin():
                session.add(row)
        except IntegrityError as exc:
            raise ServiceConflictError(
                f"service routing decision already exists: {decision.id}"
            ) from exc
        return decision.model_copy(deep=True)

    async def list_routing_decisions(
        self,
        *,
        owner_id: str,
        service_id: str,
        scope_id: str,
        invocation_id: str | None = None,
        limit: int = 100,
    ) -> tuple[ServiceRoutingDecision, ...]:
        self._validate_limit(limit)
        stmt = select(ServiceRoutingDecisionRow).where(
            ServiceRoutingDecisionRow.owner_id == owner_id,
            ServiceRoutingDecisionRow.service_id == service_id,
            ServiceRoutingDecisionRow.scope_id == scope_id,
        )
        if invocation_id is not None:
            stmt = stmt.where(ServiceRoutingDecisionRow.invocation_id == invocation_id)
        stmt = stmt.order_by(
            ServiceRoutingDecisionRow.created_at.desc(),
            ServiceRoutingDecisionRow.id.desc(),
        ).limit(limit)
        async with self._sf() as session:
            rows = (await session.execute(stmt)).scalars().all()
        return tuple(self._decision(row) for row in rows)

    async def claim_request_receipt(
        self,
        receipt: ServiceRequestReceipt,
    ) -> tuple[ServiceRequestReceipt, bool]:
        """依靠唯一约束原子 claim；并发失败后读取胜出的稳定记录。"""

        if receipt.revision != 0:
            raise ServiceConflictError("new request receipt must start at revision 0")
        try:
            async with self._sf() as session, session.begin():
                session.add(self._receipt_row(receipt))
            return receipt.model_copy(deep=True), True
        except IntegrityError:
            current = await self.get_request_receipt(
                owner_id=receipt.owner_id,
                scope_id=receipt.scope_id,
                service_id=receipt.service_id,
                lead_turn_key=receipt.lead_turn_key,
            )
            if current is None:
                raise ServiceConflictError(
                    "request receipt conflicted but the winning record is unavailable"
                )
            return current, False

    async def get_request_receipt(
        self,
        *,
        owner_id: str,
        scope_id: str,
        service_id: str,
        lead_turn_key: str,
    ) -> ServiceRequestReceipt | None:
        async with self._sf() as session:
            row = await session.scalar(
                select(ServiceRequestReceiptRow).where(
                    ServiceRequestReceiptRow.owner_id == owner_id,
                    ServiceRequestReceiptRow.scope_id == scope_id,
                    ServiceRequestReceiptRow.service_id == service_id,
                    ServiceRequestReceiptRow.lead_turn_key == lead_turn_key,
                )
            )
        return self._receipt(row) if row is not None else None

    async def renew_request_receipt_lease(
        self,
        receipt_id: str,
        *,
        owner_id: str,
        scope_id: str,
        service_id: str,
        lead_turn_key: str,
        claim_token: str,
        lease_expires_at: datetime,
        now: datetime,
    ) -> bool:
        """原子延长当前 Receipt claim；终态、过期或已换 token 时返回 ``False``。"""

        if _as_utc(lease_expires_at) <= _as_utc(now):
            raise ValueError("service request receipt lease must expire in the future")
        async with self._sf() as session, session.begin():
            result = await session.execute(
                update(ServiceRequestReceiptRow)
                .where(
                    ServiceRequestReceiptRow.id == receipt_id,
                    ServiceRequestReceiptRow.owner_id == owner_id,
                    ServiceRequestReceiptRow.scope_id == scope_id,
                    ServiceRequestReceiptRow.service_id == service_id,
                    ServiceRequestReceiptRow.lead_turn_key == lead_turn_key,
                    ServiceRequestReceiptRow.claim_status
                    == ServiceRequestReceiptClaimStatus.CLAIMED.value,
                    ServiceRequestReceiptRow.claim_token == claim_token,
                    ServiceRequestReceiptRow.lease_expires_at > now,
                )
                .values(
                    lease_expires_at=case(
                        (
                            ServiceRequestReceiptRow.lease_expires_at
                            < lease_expires_at,
                            lease_expires_at,
                        ),
                        else_=ServiceRequestReceiptRow.lease_expires_at,
                    )
                )
            )
        return result.rowcount == 1

    async def save_request_receipt(
        self,
        receipt: ServiceRequestReceipt,
        *,
        expected_revision: int,
    ) -> ServiceRequestReceipt:
        if receipt.revision != expected_revision + 1:
            raise ServiceConflictError(
                "saved request receipt revision must equal expected_revision + 1"
            )
        async with self._sf() as session, session.begin():
            current_row = await session.scalar(
                select(ServiceRequestReceiptRow).where(
                    ServiceRequestReceiptRow.id == receipt.id,
                    ServiceRequestReceiptRow.owner_id == receipt.owner_id,
                )
            )
            if current_row is None or current_row.revision != expected_revision:
                raise ServiceConflictError("service request receipt revision changed")
            current = self._receipt(current_row)
            validate_receipt_identity_unchanged(current, receipt)
            takeover = (
                current.claim_status is ServiceRequestReceiptClaimStatus.CLAIMED
                and receipt.claim_status is ServiceRequestReceiptClaimStatus.CLAIMED
                and current.claim_token != receipt.claim_token
            )
            if takeover and _as_utc(current.lease_expires_at) > _as_utc(
                receipt.updated_at
            ):
                raise ServiceConflictError("service request receipt lease was renewed")
            finalizing = (
                receipt.claim_status is ServiceRequestReceiptClaimStatus.FINALIZED
            )
            if finalizing and current.claim_token != receipt.claim_token:
                raise ServiceConflictError(
                    "service request receipt claim token changed"
                )
            stored = (
                receipt.model_copy(
                    update={"lease_expires_at": current.lease_expires_at}
                )
                if finalizing
                else receipt
            )
            conditions = [
                ServiceRequestReceiptRow.id == stored.id,
                ServiceRequestReceiptRow.owner_id == stored.owner_id,
                ServiceRequestReceiptRow.revision == expected_revision,
            ]
            if takeover:
                # 心跳不增加 revision，因此 takeover 的 SQL 围栏还必须直接检查物化租约。
                # 如果原执行者在 Python 读取后完成续租，本次 UPDATE 会匹配零行，不能抢走
                # 仍然有效的 claim。
                conditions.extend(
                    (
                        ServiceRequestReceiptRow.claim_token == current.claim_token,
                        ServiceRequestReceiptRow.lease_expires_at <= stored.updated_at,
                    )
                )
            if finalizing:
                # Receipt 心跳不修改 revision。最终提交必须再用 claim_token 围栏，防止
                # 已经失租的旧请求凭相同 revision 保存晚到 Response。
                conditions.append(
                    ServiceRequestReceiptRow.claim_token == receipt.claim_token
                )
            result = await session.execute(
                update(ServiceRequestReceiptRow)
                .where(*conditions)
                .values(
                    claim_status=stored.claim_status.value,
                    claim_token=stored.claim_token,
                    lease_expires_at=stored.lease_expires_at,
                    response_kind=(
                        stored.response_kind.value
                        if stored.response_kind is not None
                        else None
                    ),
                    response_fingerprint=stored.response_fingerprint,
                    payload_json=stored.model_dump(mode="json"),
                    revision=stored.revision,
                    updated_at=stored.updated_at,
                )
            )
            if result.rowcount != 1:
                raise ServiceConflictError(
                    "service request receipt revision or lease changed"
                )
        return stored.model_copy(deep=True)

    async def create_attempt(
        self,
        attempt: ServiceCapabilityAttempt,
    ) -> ServiceCapabilityAttempt:
        if attempt.revision != 0:
            raise ServiceConflictError(
                "new capability attempt must start at revision 0"
            )
        try:
            async with self._sf() as session, session.begin():
                session.add(self._attempt_row(attempt))
        except IntegrityError as exc:
            raise ServiceConflictError(
                "service capability attempt tool call already exists"
            ) from exc
        return attempt.model_copy(deep=True)

    async def get_attempt(
        self,
        attempt_id: str,
        *,
        owner_id: str,
    ) -> ServiceCapabilityAttempt | None:
        async with self._sf() as session:
            row = await session.scalar(
                select(ServiceCapabilityAttemptRow).where(
                    ServiceCapabilityAttemptRow.id == attempt_id,
                    ServiceCapabilityAttemptRow.owner_id == owner_id,
                )
            )
        return self._attempt(row) if row is not None else None

    async def get_attempt_by_tool_call(
        self,
        *,
        owner_id: str,
        request_id: str,
        capability_id: str,
        tool_call_id: str,
    ) -> ServiceCapabilityAttempt | None:
        async with self._sf() as session:
            row = await session.scalar(
                select(ServiceCapabilityAttemptRow).where(
                    ServiceCapabilityAttemptRow.owner_id == owner_id,
                    ServiceCapabilityAttemptRow.request_id == request_id,
                    ServiceCapabilityAttemptRow.capability_id == capability_id,
                    ServiceCapabilityAttemptRow.tool_call_id == tool_call_id,
                )
            )
        return self._attempt(row) if row is not None else None

    async def list_attempts(
        self,
        *,
        owner_id: str,
        request_id: str | None = None,
        capability_run_id: str | None = None,
        statuses: frozenset[ServiceCapabilityAttemptStatus] | None = None,
        limit: int = 100,
    ) -> tuple[ServiceCapabilityAttempt, ...]:
        self._validate_limit(limit)
        stmt = select(ServiceCapabilityAttemptRow).where(
            ServiceCapabilityAttemptRow.owner_id == owner_id
        )
        if request_id is not None:
            stmt = stmt.where(ServiceCapabilityAttemptRow.request_id == request_id)
        if capability_run_id is not None:
            stmt = stmt.where(
                ServiceCapabilityAttemptRow.capability_run_id == capability_run_id
            )
        if statuses is not None:
            stmt = stmt.where(
                ServiceCapabilityAttemptRow.status.in_(
                    tuple(item.value for item in statuses)
                )
            )
        stmt = stmt.order_by(
            ServiceCapabilityAttemptRow.created_at.desc(),
            ServiceCapabilityAttemptRow.id.desc(),
        ).limit(limit)
        async with self._sf() as session:
            rows = (await session.execute(stmt)).scalars().all()
        return tuple(self._attempt(row) for row in rows)

    async def save_attempt(
        self,
        attempt: ServiceCapabilityAttempt,
        *,
        expected_revision: int,
    ) -> ServiceCapabilityAttempt:
        if attempt.revision != expected_revision + 1:
            raise ServiceConflictError(
                "saved capability attempt revision must equal expected_revision + 1"
            )
        async with self._sf() as session, session.begin():
            current_row = await session.scalar(
                select(ServiceCapabilityAttemptRow).where(
                    ServiceCapabilityAttemptRow.id == attempt.id,
                    ServiceCapabilityAttemptRow.owner_id == attempt.owner_id,
                )
            )
            if current_row is None or current_row.revision != expected_revision:
                raise ServiceConflictError(
                    "service capability attempt revision changed"
                )
            validate_attempt_identity_unchanged(self._attempt(current_row), attempt)
            result = await session.execute(
                update(ServiceCapabilityAttemptRow)
                .where(
                    ServiceCapabilityAttemptRow.id == attempt.id,
                    ServiceCapabilityAttemptRow.owner_id == attempt.owner_id,
                    ServiceCapabilityAttemptRow.revision == expected_revision,
                )
                .values(
                    invocation_id=attempt.invocation_id,
                    capability_run_id=attempt.capability_run_id,
                    workflow_task_id=attempt.workflow_task_id,
                    service_interaction_id=attempt.service_interaction_id,
                    status=attempt.status.value,
                    phase=attempt.phase.value,
                    side_effect_state=attempt.side_effect_state.value,
                    payload_json=attempt.model_dump(mode="json"),
                    revision=attempt.revision,
                    updated_at=attempt.updated_at,
                )
            )
            if result.rowcount != 1:
                raise ServiceConflictError(
                    "service capability attempt revision changed"
                )
        return attempt.model_copy(deep=True)


__all__ = [
    "ServiceCapabilityAttemptRow",
    "ServiceCapabilityRunRow",
    "ServiceFocusRow",
    "ServiceInteractionRow",
    "ServiceInvocationRow",
    "ServiceRequestReceiptRow",
    "ServiceRoutingDecisionRow",
    "SqlServiceRepository",
]
