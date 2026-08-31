"""垂直服务运行状态的 Repository 契约与进程内实现。

服务层需要同时保存服务实例、能力运行、会话焦点、待答交互和路由审计。Repository
只负责 owner 隔离、乐观并发、执行租约和稳定查询，不调用 LLM，也不决定选择哪项能力。
``SqlServiceRepository`` 在 ``persistence.py`` 中实现同一契约；本文件的内存实现用于
没有数据库的嵌入式运行。

``ServiceInvocation`` 与 ``TaskInstance`` 分开持久化十分重要：服务实例可以包含多次
Handler 调用和多张 Workflow，Workflow 也可以在服务实例等待期间独立恢复。若只保存
其中一边，重启后就无法知道当前 Workflow 属于哪个服务会话；若把两边强行合成一份
快照，又会在任何服务焦点变化时重写整张 DAG 状态。
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from datetime import UTC, datetime
from typing import Any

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


class ServiceConflictError(RuntimeError):
    """服务快照 revision、租约或创建期身份发生冲突。"""


def _as_utc(value: datetime) -> datetime:
    """把 SQLite 常见的无时区时间解释为 UTC，保证租约比较一致。"""

    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def validate_invocation_identity_unchanged(
    current: ServiceInvocation,
    proposed: ServiceInvocation,
) -> None:
    """冻结服务实例创建时的 owner、服务版本、会话范围和调用谱系。

    ``subject_id`` 唯一允许从空值绑定为真实主体，绑定后不能改挂。用户临时切换到另一
    个客户时应创建或聚焦另一个 ``ServiceInvocation``，不能原地把当前实例改名。
    """

    immutable = (
        "id",
        "service_id",
        "service_version",
        "owner_id",
        "scope_id",
        "thread_id",
        "parent_invocation_id",
        "root_invocation_id",
        "return_to_invocation_id",
        "depth",
        "call_mode",
        "created_at",
    )
    changed = [
        name for name in immutable if getattr(current, name) != getattr(proposed, name)
    ]
    if changed:
        raise ServiceConflictError(
            "service invocation creation identity cannot change: " + ", ".join(changed)
        )
    if current.subject_id is not None and proposed.subject_id != current.subject_id:
        raise ServiceConflictError("service invocation subject_id cannot be changed")


def validate_run_identity_unchanged(
    current: ServiceCapabilityRun,
    proposed: ServiceCapabilityRun,
) -> None:
    """冻结一次能力运行所属的服务、实例、能力版本和幂等身份。"""

    immutable = (
        "id",
        "invocation_id",
        "service_id",
        "service_version",
        "capability_id",
        "capability_version",
        "executor_kind",
        "owner_id",
        "idempotency_key",
        "created_at",
    )
    changed = [
        name for name in immutable if getattr(current, name) != getattr(proposed, name)
    ]
    if changed:
        raise ServiceConflictError(
            "service capability run creation identity cannot change: "
            + ", ".join(changed)
        )
    if current.subject_id is not None and proposed.subject_id != current.subject_id:
        raise ServiceConflictError(
            "service capability run subject_id cannot be changed"
        )
    if (
        current.workflow_task_id is not None
        and proposed.workflow_task_id != current.workflow_task_id
    ):
        raise ServiceConflictError(
            "service capability run workflow_task_id cannot change"
        )


def validate_interaction_identity_unchanged(
    current: ServiceInteraction,
    proposed: ServiceInteraction,
) -> None:
    """冻结交互类别、候选集合和所属范围，只允许状态与回答发生一次迁移。"""

    immutable = (
        "id",
        "service_id",
        "service_version",
        "owner_id",
        "scope_id",
        "invocation_id",
        "kind",
        "prompt",
        "reason",
        "options",
        "context_data",
        "created_at",
    )
    changed = [
        name for name in immutable if getattr(current, name) != getattr(proposed, name)
    ]
    if changed:
        raise ServiceConflictError(
            "service interaction identity cannot change: " + ", ".join(changed)
        )
    if current.status is not ServiceInteractionStatus.PENDING and proposed != current:
        consumable_confirmation = (
            current.kind.value == "confirmation"
            and current.status is ServiceInteractionStatus.RESOLVED
            and current.consumed_by_run_id is None
            and proposed.status is current.status
            and proposed.response_data == current.response_data
            and proposed.resolved_at == current.resolved_at
            and proposed.consumed_by_run_id is not None
            and proposed.consumed_at is not None
        )
        if not consumable_confirmation:
            raise ServiceConflictError("resolved service interaction is immutable")


def validate_receipt_identity_unchanged(
    current: ServiceRequestReceipt,
    proposed: ServiceRequestReceipt,
) -> None:
    """冻结 Receipt 的防重身份，只允许 claim 租约和最终结果变化。"""

    immutable = (
        "id",
        "request_id",
        "owner_id",
        "scope_id",
        "service_id",
        "lead_turn_key",
        "request_fingerprint",
        "created_at",
    )
    changed = [
        name for name in immutable if getattr(current, name) != getattr(proposed, name)
    ]
    if changed:
        raise ServiceConflictError(
            "service request receipt identity cannot change: " + ", ".join(changed)
        )
    if current.claim_status.value == "finalized" and proposed != current:
        raise ServiceConflictError("finalized service request receipt is immutable")


def validate_attempt_identity_unchanged(
    current: ServiceCapabilityAttempt,
    proposed: ServiceCapabilityAttempt,
) -> None:
    """冻结一次 Capability Tool Call 的请求、能力和审计来源。"""

    immutable = (
        "id",
        "request_id",
        "owner_id",
        "scope_id",
        "service_id",
        "service_version",
        "capability_id",
        "capability_version",
        "tool_call_id",
        "source",
        "created_at",
    )
    changed = [
        name for name in immutable if getattr(current, name) != getattr(proposed, name)
    ]
    if changed:
        raise ServiceConflictError(
            "service capability attempt identity cannot change: " + ", ".join(changed)
        )
    if current.status.terminal and proposed != current:
        raise ServiceConflictError("terminal service capability attempt is immutable")


class ServiceRepository(ABC):
    """SQL 与内存后端共同实现的服务状态存储协议。

    所有读取都要求 ``owner_id``。仅知道 invocation、run 或 interaction ID 不能越过
    owner 边界。可变快照使用 revision/CAS；焦点采用最后写入获胜；路由决定只追加。
    """

    @abstractmethod
    async def create_invocation(
        self, invocation: ServiceInvocation
    ) -> ServiceInvocation: ...

    @abstractmethod
    async def get_invocation(
        self, invocation_id: str, *, owner_id: str
    ) -> ServiceInvocation | None: ...

    @abstractmethod
    async def list_invocations(
        self,
        *,
        owner_id: str,
        service_id: str,
        scope_id: str | None = None,
        subject_id: str | None = None,
        statuses: frozenset[ServiceInvocationStatus] | None = None,
        limit: int = 100,
    ) -> tuple[ServiceInvocation, ...]: ...

    @abstractmethod
    async def save_invocation(
        self,
        invocation: ServiceInvocation,
        *,
        expected_revision: int,
    ) -> ServiceInvocation: ...

    @abstractmethod
    async def acquire_invocation_lease(
        self,
        invocation_id: str,
        *,
        owner_id: str,
        execution_token: str,
        lease_expires_at: datetime,
        now: datetime,
    ) -> ServiceInvocation: ...

    @abstractmethod
    async def renew_invocation_lease(
        self,
        invocation_id: str,
        *,
        owner_id: str,
        execution_token: str,
        lease_expires_at: datetime,
        now: datetime,
    ) -> bool:
        """延长仍由同一 ``execution_token`` 持有且尚未过期的 Invocation 租约。

        续租只改变短期执行归属，不属于一次业务状态修改，因此不增加
        ``ServiceInvocation.revision``，也不刷新 ``updated_at``。返回 ``False`` 表示
        token 已变化、租约已经过期或记录不可用；调用方必须停止继续提交当前执行结果，
        不能用晚到心跳重新激活旧执行者。
        """

    @abstractmethod
    async def release_invocation_lease(
        self,
        invocation_id: str,
        *,
        owner_id: str,
        execution_token: str,
        now: datetime,
    ) -> ServiceInvocation: ...

    @abstractmethod
    async def create_run(self, run: ServiceCapabilityRun) -> ServiceCapabilityRun: ...

    @abstractmethod
    async def get_run(
        self, run_id: str, *, owner_id: str
    ) -> ServiceCapabilityRun | None: ...

    @abstractmethod
    async def list_runs(
        self,
        *,
        owner_id: str,
        invocation_id: str,
        limit: int = 100,
    ) -> tuple[ServiceCapabilityRun, ...]: ...

    @abstractmethod
    async def save_run(
        self,
        run: ServiceCapabilityRun,
        *,
        expected_revision: int,
    ) -> ServiceCapabilityRun: ...

    @abstractmethod
    async def get_focus(
        self, *, owner_id: str, scope_id: str, service_id: str
    ) -> ServiceFocus | None: ...

    @abstractmethod
    async def set_focus(self, focus: ServiceFocus) -> ServiceFocus: ...

    @abstractmethod
    async def create_interaction(
        self, interaction: ServiceInteraction
    ) -> ServiceInteraction: ...

    @abstractmethod
    async def get_interaction(
        self, interaction_id: str, *, owner_id: str
    ) -> ServiceInteraction | None: ...

    @abstractmethod
    async def list_interactions(
        self,
        *,
        owner_id: str,
        service_id: str,
        scope_id: str,
        invocation_id: str | None = None,
        statuses: frozenset[ServiceInteractionStatus] | None = None,
        limit: int = 100,
    ) -> tuple[ServiceInteraction, ...]: ...

    @abstractmethod
    async def save_interaction(
        self,
        interaction: ServiceInteraction,
        *,
        expected_revision: int,
    ) -> ServiceInteraction: ...

    @abstractmethod
    async def append_routing_decision(
        self, decision: ServiceRoutingDecision
    ) -> ServiceRoutingDecision: ...

    @abstractmethod
    async def list_routing_decisions(
        self,
        *,
        owner_id: str,
        service_id: str,
        scope_id: str,
        invocation_id: str | None = None,
        limit: int = 100,
    ) -> tuple[ServiceRoutingDecision, ...]: ...

    @abstractmethod
    async def claim_request_receipt(
        self,
        receipt: ServiceRequestReceipt,
    ) -> tuple[ServiceRequestReceipt, bool]:
        """原子创建 Lead 请求 Receipt；已存在时返回原记录和 ``False``。"""

    @abstractmethod
    async def get_request_receipt(
        self,
        *,
        owner_id: str,
        scope_id: str,
        service_id: str,
        lead_turn_key: str,
    ) -> ServiceRequestReceipt | None: ...

    @abstractmethod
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
        """延长仍处于 ``CLAIMED``、token 未变化且尚未过期的 Receipt 租约。

        Request Receipt 心跳与最终 Response 的 CAS 提交使用不同字段。续租不会增加
        ``revision`` 或刷新 ``updated_at``，因此高频心跳不会让最终提交不断遇到过期
        revision，也不会把心跳时间伪装成服务请求完成时间。
        """

    @abstractmethod
    async def save_request_receipt(
        self,
        receipt: ServiceRequestReceipt,
        *,
        expected_revision: int,
    ) -> ServiceRequestReceipt: ...

    @abstractmethod
    async def create_attempt(
        self,
        attempt: ServiceCapabilityAttempt,
    ) -> ServiceCapabilityAttempt: ...

    @abstractmethod
    async def get_attempt(
        self,
        attempt_id: str,
        *,
        owner_id: str,
    ) -> ServiceCapabilityAttempt | None: ...

    @abstractmethod
    async def get_attempt_by_tool_call(
        self,
        *,
        owner_id: str,
        request_id: str,
        capability_id: str,
        tool_call_id: str,
    ) -> ServiceCapabilityAttempt | None: ...

    @abstractmethod
    async def list_attempts(
        self,
        *,
        owner_id: str,
        request_id: str | None = None,
        capability_run_id: str | None = None,
        statuses: frozenset[ServiceCapabilityAttemptStatus] | None = None,
        limit: int = 100,
    ) -> tuple[ServiceCapabilityAttempt, ...]: ...

    @abstractmethod
    async def save_attempt(
        self,
        attempt: ServiceCapabilityAttempt,
        *,
        expected_revision: int,
    ) -> ServiceCapabilityAttempt: ...


class InMemoryServiceRepository(ServiceRepository):
    """单进程调试环境使用的线程安全服务 Repository。

    所有返回值都是深拷贝，调用方原地修改不会污染已保存快照。一个 ``asyncio.Lock``
    覆盖检查和写入，使 revision、执行租约和交互一次性回答在进程内具有原子语义。
    """

    def __init__(self) -> None:
        self._invocations: dict[str, ServiceInvocation] = {}
        self._runs: dict[str, ServiceCapabilityRun] = {}
        self._focuses: dict[tuple[str, str, str], ServiceFocus] = {}
        self._interactions: dict[str, ServiceInteraction] = {}
        self._decisions: dict[str, ServiceRoutingDecision] = {}
        self._receipts: dict[tuple[str, str, str, str], ServiceRequestReceipt] = {}
        self._attempts: dict[str, ServiceCapabilityAttempt] = {}
        self._lock = asyncio.Lock()

    @staticmethod
    def _copy(value: Any) -> Any:
        # 运行时实际传入的都是 Pydantic Model；集中深拷贝可避免每个方法漏掉隔离。
        return value.model_copy(deep=True)

    @staticmethod
    def _validate_limit(limit: int) -> None:
        if limit < 1 or limit > 500:
            raise ValueError("service repository limit must be between 1 and 500")

    async def create_invocation(
        self, invocation: ServiceInvocation
    ) -> ServiceInvocation:
        if invocation.revision != 0:
            raise ServiceConflictError(
                "new service invocation must start at revision 0"
            )
        async with self._lock:
            if invocation.id in self._invocations:
                raise ServiceConflictError(
                    f"service invocation already exists: {invocation.id}"
                )
            self._invocations[invocation.id] = self._copy(invocation)
            return self._copy(invocation)

    async def get_invocation(
        self, invocation_id: str, *, owner_id: str
    ) -> ServiceInvocation | None:
        async with self._lock:
            value = self._invocations.get(invocation_id)
            if value is None or value.owner_id != owner_id:
                return None
            return self._copy(value)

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
        async with self._lock:
            values = [
                item
                for item in self._invocations.values()
                if item.owner_id == owner_id
                and item.service_id == service_id
                and (scope_id is None or item.scope_id == scope_id)
                and (subject_id is None or item.subject_id == subject_id)
                and (statuses is None or item.status in statuses)
            ]
            values.sort(key=lambda item: (item.updated_at, item.id), reverse=True)
            return tuple(self._copy(item) for item in values[:limit])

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
        async with self._lock:
            current = self._invocations.get(invocation.id)
            if (
                current is None
                or current.owner_id != invocation.owner_id
                or current.revision != expected_revision
            ):
                raise ServiceConflictError("service invocation revision changed")
            # execution_token 和 execution_lease_expires_at 只能由 acquire/renew/release
            # 三个租约方法修改。普通业务状态保存可能与心跳并发；如果这里信任调用方较旧的
            # Invocation 快照，就会把刚刚续到未来的租约覆盖回旧到期时间，甚至提前清空。
            stored = invocation.model_copy(
                update={
                    "execution_token": current.execution_token,
                    "execution_lease_expires_at": (current.execution_lease_expires_at),
                }
            )
            validate_invocation_identity_unchanged(current, stored)
            self._invocations[invocation.id] = self._copy(stored)
            return self._copy(stored)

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
        async with self._lock:
            current = self._invocations.get(invocation_id)
            if current is None or current.owner_id != owner_id:
                raise ServiceConflictError("service invocation is unavailable")
            if current.execution_token is not None and (
                current.execution_token != execution_token
                and current.execution_lease_expires_at is not None
                and _as_utc(current.execution_lease_expires_at) > _as_utc(now)
            ):
                raise ServiceConflictError(
                    "service invocation is already being executed"
                )
            updated = current.model_copy(
                update={
                    "execution_token": execution_token,
                    "execution_lease_expires_at": lease_expires_at,
                    "revision": current.revision + 1,
                    "updated_at": now,
                }
            )
            self._invocations[invocation_id] = self._copy(updated)
            return self._copy(updated)

    async def renew_invocation_lease(
        self,
        invocation_id: str,
        *,
        owner_id: str,
        execution_token: str,
        lease_expires_at: datetime,
        now: datetime,
    ) -> bool:
        """在同一进程锁内续租，不改变业务 revision 与更新时间。"""

        heartbeat_at = _as_utc(now)
        requested_expiry = _as_utc(lease_expires_at)
        if requested_expiry <= heartbeat_at:
            raise ValueError("service invocation lease must expire in the future")
        async with self._lock:
            current = self._invocations.get(invocation_id)
            current_expiry = (
                _as_utc(current.execution_lease_expires_at)
                if current is not None
                and current.execution_lease_expires_at is not None
                else None
            )
            if (
                current is None
                or current.owner_id != owner_id
                or current.execution_token != execution_token
                or current_expiry is None
                or current_expiry <= heartbeat_at
            ):
                return False
            if requested_expiry > current_expiry:
                self._invocations[invocation_id] = self._copy(
                    current.model_copy(
                        update={"execution_lease_expires_at": lease_expires_at}
                    )
                )
            return True

    async def release_invocation_lease(
        self,
        invocation_id: str,
        *,
        owner_id: str,
        execution_token: str,
        now: datetime,
    ) -> ServiceInvocation:
        async with self._lock:
            current = self._invocations.get(invocation_id)
            if current is None or current.owner_id != owner_id:
                raise ServiceConflictError("service invocation is unavailable")
            if current.execution_token != execution_token:
                raise ServiceConflictError("service invocation lease token changed")
            updated = current.model_copy(
                update={
                    "execution_token": None,
                    "execution_lease_expires_at": None,
                    "revision": current.revision + 1,
                    "updated_at": now,
                }
            )
            self._invocations[invocation_id] = self._copy(updated)
            return self._copy(updated)

    async def create_run(self, run: ServiceCapabilityRun) -> ServiceCapabilityRun:
        if run.revision != 0:
            raise ServiceConflictError("new capability run must start at revision 0")
        async with self._lock:
            invocation = self._invocations.get(run.invocation_id)
            if (
                invocation is None
                or invocation.owner_id != run.owner_id
                or invocation.service_id != run.service_id
                or invocation.service_version != run.service_version
            ):
                raise ServiceConflictError(
                    "capability run does not belong to an existing invocation"
                )
            if run.id in self._runs:
                raise ServiceConflictError(f"capability run already exists: {run.id}")
            if any(
                item.idempotency_key == run.idempotency_key
                for item in self._runs.values()
            ):
                raise ServiceConflictError(
                    "capability run idempotency key already exists"
                )
            self._runs[run.id] = self._copy(run)
            return self._copy(run)

    async def get_run(
        self, run_id: str, *, owner_id: str
    ) -> ServiceCapabilityRun | None:
        async with self._lock:
            value = self._runs.get(run_id)
            if value is None or value.owner_id != owner_id:
                return None
            return self._copy(value)

    async def list_runs(
        self,
        *,
        owner_id: str,
        invocation_id: str,
        limit: int = 100,
    ) -> tuple[ServiceCapabilityRun, ...]:
        self._validate_limit(limit)
        async with self._lock:
            values = [
                item
                for item in self._runs.values()
                if item.owner_id == owner_id and item.invocation_id == invocation_id
            ]
            values.sort(key=lambda item: (item.updated_at, item.id), reverse=True)
            return tuple(self._copy(item) for item in values[:limit])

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
        async with self._lock:
            current = self._runs.get(run.id)
            if (
                current is None
                or current.owner_id != run.owner_id
                or current.revision != expected_revision
            ):
                raise ServiceConflictError("capability run revision changed")
            validate_run_identity_unchanged(current, run)
            self._runs[run.id] = self._copy(run)
            return self._copy(run)

    async def get_focus(
        self, *, owner_id: str, scope_id: str, service_id: str
    ) -> ServiceFocus | None:
        async with self._lock:
            value = self._focuses.get((owner_id, scope_id, service_id))
            return self._copy(value) if value is not None else None

    async def set_focus(self, focus: ServiceFocus) -> ServiceFocus:
        async with self._lock:
            self._focuses[(focus.owner_id, focus.scope_id, focus.service_id)] = (
                self._copy(focus)
            )
            return self._copy(focus)

    async def create_interaction(
        self, interaction: ServiceInteraction
    ) -> ServiceInteraction:
        if interaction.revision != 0:
            raise ServiceConflictError(
                "new service interaction must start at revision 0"
            )
        async with self._lock:
            if interaction.id in self._interactions:
                raise ServiceConflictError(
                    f"service interaction already exists: {interaction.id}"
                )
            self._interactions[interaction.id] = self._copy(interaction)
            return self._copy(interaction)

    async def get_interaction(
        self, interaction_id: str, *, owner_id: str
    ) -> ServiceInteraction | None:
        async with self._lock:
            value = self._interactions.get(interaction_id)
            if value is None or value.owner_id != owner_id:
                return None
            return self._copy(value)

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
        """按服务范围列出交互；状态过滤由调用方明确传入。"""

        self._validate_limit(limit)
        async with self._lock:
            values = [
                item
                for item in self._interactions.values()
                if item.owner_id == owner_id
                and item.service_id == service_id
                and item.scope_id == scope_id
                and (invocation_id is None or item.invocation_id == invocation_id)
                and (statuses is None or item.status in statuses)
            ]
            values.sort(key=lambda item: (item.created_at, item.id), reverse=True)
            return tuple(self._copy(item) for item in values[:limit])

    async def claim_request_receipt(
        self,
        receipt: ServiceRequestReceipt,
    ) -> tuple[ServiceRequestReceipt, bool]:
        """在一把进程锁内完成唯一键检查和 Receipt 创建。"""

        if receipt.revision != 0:
            raise ServiceConflictError("new request receipt must start at revision 0")
        key = (
            receipt.owner_id,
            receipt.scope_id,
            receipt.service_id,
            receipt.lead_turn_key,
        )
        async with self._lock:
            current = self._receipts.get(key)
            if current is not None:
                return self._copy(current), False
            self._receipts[key] = self._copy(receipt)
            return self._copy(receipt), True

    async def get_request_receipt(
        self,
        *,
        owner_id: str,
        scope_id: str,
        service_id: str,
        lead_turn_key: str,
    ) -> ServiceRequestReceipt | None:
        key = (owner_id, scope_id, service_id, lead_turn_key)
        async with self._lock:
            current = self._receipts.get(key)
            return self._copy(current) if current is not None else None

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
        """在一把进程锁内核对 Receipt claim 并延长到期时间。"""

        heartbeat_at = _as_utc(now)
        requested_expiry = _as_utc(lease_expires_at)
        if requested_expiry <= heartbeat_at:
            raise ValueError("service request receipt lease must expire in the future")
        async with self._lock:
            key = (owner_id, scope_id, service_id, lead_turn_key)
            current = self._receipts.get(key)
            current_expiry = (
                _as_utc(current.lease_expires_at) if current is not None else None
            )
            if (
                current is None
                or current.id != receipt_id
                or current.claim_status is not ServiceRequestReceiptClaimStatus.CLAIMED
                or current.claim_token != claim_token
                or current_expiry is None
                or current_expiry <= heartbeat_at
            ):
                return False
            if requested_expiry > current_expiry:
                self._receipts[key] = self._copy(
                    current.model_copy(update={"lease_expires_at": lease_expires_at})
                )
            return True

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
        key = (
            receipt.owner_id,
            receipt.scope_id,
            receipt.service_id,
            receipt.lead_turn_key,
        )
        async with self._lock:
            current = self._receipts.get(key)
            if current is None or current.revision != expected_revision:
                raise ServiceConflictError("service request receipt revision changed")
            validate_receipt_identity_unchanged(current, receipt)
            takeover = (
                current.claim_status is ServiceRequestReceiptClaimStatus.CLAIMED
                and receipt.claim_status is ServiceRequestReceiptClaimStatus.CLAIMED
                and current.claim_token != receipt.claim_token
            )
            if takeover and _as_utc(current.lease_expires_at) > _as_utc(
                receipt.updated_at
            ):
                # 调用方可能在读取“已过期”快照后，恰好与原执行者的心跳竞争。只有锁内
                # 当前租约在 takeover 决定时间仍已过期，才能换 token；否则会抢走仍存活
                # 的请求执行权。
                raise ServiceConflictError("service request receipt lease was renewed")
            if (
                receipt.claim_status is ServiceRequestReceiptClaimStatus.FINALIZED
                and current.claim_token != receipt.claim_token
            ):
                # 只有仍持有当前 claim token 的请求处理过程可以冻结最终 Response。旧执行者
                # 即使保留相同 revision，也不能在另一个执行者接管后用晚到结果覆盖它。
                raise ServiceConflictError(
                    "service request receipt claim token changed"
                )
            stored = (
                receipt.model_copy(
                    update={"lease_expires_at": current.lease_expires_at}
                )
                if receipt.claim_status is ServiceRequestReceiptClaimStatus.FINALIZED
                else receipt
            )
            self._receipts[key] = self._copy(stored)
            return self._copy(stored)

    async def create_attempt(
        self,
        attempt: ServiceCapabilityAttempt,
    ) -> ServiceCapabilityAttempt:
        if attempt.revision != 0:
            raise ServiceConflictError(
                "new capability attempt must start at revision 0"
            )
        async with self._lock:
            if attempt.id in self._attempts:
                raise ServiceConflictError(
                    f"service capability attempt already exists: {attempt.id}"
                )
            duplicate = next(
                (
                    item
                    for item in self._attempts.values()
                    if item.owner_id == attempt.owner_id
                    and item.request_id == attempt.request_id
                    and item.capability_id == attempt.capability_id
                    and item.tool_call_id == attempt.tool_call_id
                ),
                None,
            )
            if duplicate is not None:
                raise ServiceConflictError(
                    "service capability attempt tool call already exists"
                )
            self._attempts[attempt.id] = self._copy(attempt)
            return self._copy(attempt)

    async def get_attempt(
        self,
        attempt_id: str,
        *,
        owner_id: str,
    ) -> ServiceCapabilityAttempt | None:
        async with self._lock:
            value = self._attempts.get(attempt_id)
            if value is None or value.owner_id != owner_id:
                return None
            return self._copy(value)

    async def get_attempt_by_tool_call(
        self,
        *,
        owner_id: str,
        request_id: str,
        capability_id: str,
        tool_call_id: str,
    ) -> ServiceCapabilityAttempt | None:
        async with self._lock:
            value = next(
                (
                    item
                    for item in self._attempts.values()
                    if item.owner_id == owner_id
                    and item.request_id == request_id
                    and item.capability_id == capability_id
                    and item.tool_call_id == tool_call_id
                ),
                None,
            )
            return self._copy(value) if value is not None else None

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
        async with self._lock:
            values = [
                item
                for item in self._attempts.values()
                if item.owner_id == owner_id
                and (request_id is None or item.request_id == request_id)
                and (
                    capability_run_id is None
                    or item.capability_run_id == capability_run_id
                )
                and (statuses is None or item.status in statuses)
            ]
            values.sort(key=lambda item: (item.created_at, item.id), reverse=True)
            return tuple(self._copy(item) for item in values[:limit])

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
        async with self._lock:
            current = self._attempts.get(attempt.id)
            if (
                current is None
                or current.owner_id != attempt.owner_id
                or current.revision != expected_revision
            ):
                raise ServiceConflictError(
                    "service capability attempt revision changed"
                )
            validate_attempt_identity_unchanged(current, attempt)
            self._attempts[attempt.id] = self._copy(attempt)
            return self._copy(attempt)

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
        async with self._lock:
            current = self._interactions.get(interaction.id)
            if (
                current is None
                or current.owner_id != interaction.owner_id
                or current.revision != expected_revision
            ):
                raise ServiceConflictError("service interaction revision changed")
            validate_interaction_identity_unchanged(current, interaction)
            self._interactions[interaction.id] = self._copy(interaction)
            return self._copy(interaction)

    async def append_routing_decision(
        self, decision: ServiceRoutingDecision
    ) -> ServiceRoutingDecision:
        async with self._lock:
            if decision.id in self._decisions:
                raise ServiceConflictError(
                    f"service routing decision already exists: {decision.id}"
                )
            self._decisions[decision.id] = self._copy(decision)
            return self._copy(decision)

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
        async with self._lock:
            values = [
                item
                for item in self._decisions.values()
                if item.owner_id == owner_id
                and item.service_id == service_id
                and item.scope_id == scope_id
                and (invocation_id is None or item.invocation_id == invocation_id)
            ]
            values.sort(key=lambda item: (item.created_at, item.id), reverse=True)
            return tuple(self._copy(item) for item in values[:limit])


__all__ = [
    "InMemoryServiceRepository",
    "ServiceConflictError",
    "ServiceRepository",
    "validate_attempt_identity_unchanged",
    "validate_interaction_identity_unchanged",
    "validate_invocation_identity_unchanged",
    "validate_receipt_identity_unchanged",
    "validate_run_identity_unchanged",
]
