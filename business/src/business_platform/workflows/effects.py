"""持久化的外部副作用台账与显式补偿契约。

本模块以“先记录意图、再调用外部服务、最后记录观测结果”为基本约束，
用于处理发送消息、写入第三方系统、调用支付接口等无法由本地事务回滚的操作。
它不承诺端到端 exactly-once；崩溃或网络超时后仍可能不知道服务商是否实际执行，
因此调用方必须用持久化的幂等键向服务商查询或安全重试。

工作流任务快照只能告知调度器某个 Skill 是否正在运行，不能替代面向业务的消息发送、
第三方写入或 API 请求记录。本模块为具备写入能力的 Handler 提供小而确定的台账：
必须先持久化意图，再把返回的稳定幂等键交给服务商调用，最后记录实际观察到的结果。

质量循环会让同一个 Node 在不同 iteration 中再次执行，所以副作用身份必须包含
``iteration_number``：同一轮的技术重投继续共用一把幂等键，下一轮则使用新键。缺少这
一层身份后，明确允许 WRITE/IRREVERSIBLE 的新一轮可能被服务商误判为上一轮的重复请求，
或者本地台账错误复用旧结果，最终令 Candidate 与真实外部状态不一致。

台账刻意不执行补偿。超时、租约丢失或取消都可能令副作用停留在 ``UNKNOWN``；调用方
必须使用已持久化的幂等键与服务商对账，并显式开始和完成每一项补偿操作。
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import JSON, DateTime, Index, String, Text, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from business_platform.persistence.base import Base
from business_platform.workflows.models import SideEffectLevel, utc_now


class ExternalEffectStatus(StrEnum):
    """工作流已知的服务商结果，而非“恰好执行一次”的承诺。

    状态记录的是本地台账对服务商结果的观察。网络中断后本地可能无法判断请求是否
    已被接受，此时必须使用 ``UNKNOWN`` 保留不确定性，而不能将其当作可安全重放的
    普通失败。
    """

    # 意图已持久化，但尚未得到服务商确认。进程中断时该状态会被标记为 UNKNOWN。
    INTENT = "intent"
    # 已观察到服务商接受请求；这只是本工作流保存的事实，并非全局“仅执行一次”保证。
    SUCCEEDED = "succeeded"
    # 调用可能已抵达服务商但本地未收到结果，禁止把它当作可直接重放的失败。
    UNKNOWN = "unknown"


class CompensationStatus(StrEnum):
    """由领域层或人工显式请求的补偿操作生命周期。

    工作流运行时只维护该状态和补偿幂等键，不会调用补偿接口。这样可以将业务决策、
    人工审批和第三方调用保留在适合的领域处理器中。
    """

    # 原副作用无需补偿，或尚未因上层业务决策而要求补偿。
    NOT_REQUIRED = "not_required"
    # 已要求人工或领域层执行补偿，但尚未开始调用补偿接口。
    REQUIRED = "required"
    # 补偿意图已开始；重复执行时应使用补偿专用的幂等键。
    IN_PROGRESS = "in_progress"
    # 已确认补偿操作成功。
    SUCCEEDED = "succeeded"
    # 已确认补偿调用失败；保留错误信息以便后续人工处理或再次尝试。
    FAILED = "failed"


class CompensationPlan(BaseModel):
    """附加在副作用意图上的声明式或人工补偿指令。

    ``action`` 只标识业务操作（例如 ``revoke-message``），绝不嵌入可调用代码。
    领域层根据台账返回的确定性补偿幂等键，决定补偿的时机、方式和实际执行者。
    """

    model_config = ConfigDict(frozen=True)

    # 补偿操作的领域名称，而非可执行函数，避免在持久化数据中序列化代码。
    action: str = Field(min_length=1)
    # 给运营人员或领域处理器阅读的补偿说明。
    description: str = ""
    # 与具体补偿实现相关的可序列化附加信息，例如目标资源标识或撤销参数。
    metadata: dict[str, Any] = Field(default_factory=dict)


class ExternalEffectRecord(BaseModel):
    """一个按所有者隔离、可持久化的逻辑外部副作用记录。

    同一任务步骤、同一 iteration 的同名副作用在技术重投间复用记录 ID 和服务商
    幂等键；进入下一 iteration 后会获得新的身份。记录保存意图、观察到的执行结果及
    可选补偿状态，使进程崩溃后的人工对账不依赖易失的日志。
    """

    # id 由 task / step / iteration / effect_name 推导，确保技术重投定位到同一条记录，
    # 同时防止质量循环的新一轮误用上一轮已经成功的外部操作。
    id: str = Field(min_length=1)
    # 所有读取和更新均须携带所有者，防止跨租户或跨用户看到同一任务的副作用。
    owner_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    step_id: str = Field(min_length=1)
    # 质量循环中的每一轮都可能生成不同的业务写入。把 iteration_number 纳入逻辑
    # 身份后，同一轮因超时或重复投递产生的调用仍会复用一条记录，而下一轮不会错误
    # 复用上一轮的服务商幂等结果。
    iteration_number: int = Field(ge=1)
    effect_name: str = Field(min_length=1)
    # 传给服务商的稳定幂等键；它与本地记录 ID 分开，以便协议演进时保持语义清晰。
    idempotency_key: str = Field(min_length=1)
    # 最近一次尝试执行该副作用的工作流执行 ID，用来定位失租约/中断时遗留的意图。
    execution_id: str = Field(min_length=1)
    side_effect: SideEffectLevel
    status: ExternalEffectStatus = ExternalEffectStatus.INTENT
    # 请求的摘要而非完整敏感载荷，可用于核对重试是否仍然对应同一业务请求。
    request_fingerprint: str = ""
    # 服务商返回的资源 ID、消息 ID 等可追踪标识。
    external_reference: str | None = None
    # 服务商成功响应中需要留存的、可 JSON 序列化的业务结果。
    result: dict[str, Any] = Field(default_factory=dict)
    # UNKNOWN 或失败场景下的诊断原因；成功后清空，避免旧错误造成误判。
    error: str = ""
    # 可选的声明式补偿计划；台账只记录状态，从不自行执行该计划。
    compensation: CompensationPlan | None = None
    # 补偿请求使用独立幂等键，不能复用原副作用的键。
    compensation_idempotency_key: str | None = None
    compensation_status: CompensationStatus = CompensationStatus.NOT_REQUIRED
    compensation_external_reference: str | None = None
    compensation_error: str = ""
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


def workflow_external_effect_id(
    *, task_id: str, step_id: str, iteration_number: int, effect_name: str
) -> str:
    """为持久化工作流步骤中的逻辑副作用生成稳定记录 ID。"""

    if iteration_number < 1:
        raise ValueError("external effect iteration_number must be at least 1")
    # UUIDv5 对相同命名空间和输入恒定输出相同值；因此重试不会新建另一条逻辑副作用。
    return str(
        uuid5(
            NAMESPACE_URL,
            "business-workflow-effect:"
            f"{task_id}:{step_id}:{iteration_number}:{effect_name}",
        )
    )


def workflow_external_effect_idempotency_key(
    *, task_id: str, step_id: str, iteration_number: int, effect_name: str
) -> str:
    """为具名副作用推导可安全传给服务商的稳定幂等键。"""

    if iteration_number < 1:
        raise ValueError("external effect iteration_number must be at least 1")
    # 使用独立前缀隔离“记录主键”和“提供商幂等键”两个命名空间。
    return str(
        uuid5(
            NAMESPACE_URL,
            "business-workflow-effect-idempotency:"
            f"{task_id}:{step_id}:{iteration_number}:{effect_name}",
        )
    )


def workflow_compensation_idempotency_key(
    *, task_id: str, step_id: str, iteration_number: int, effect_name: str
) -> str:
    """为对应补偿调用推导独立的稳定幂等键。"""

    if iteration_number < 1:
        raise ValueError("external effect iteration_number must be at least 1")
    # 补偿可能与原操作指向同一服务商，但必须是另一种业务命令，故使用独立命名空间。
    return str(
        uuid5(
            NAMESPACE_URL,
            "business-workflow-compensation:"
            f"{task_id}:{step_id}:{iteration_number}:{effect_name}",
        )
    )


def _validate_reused_effect_intent(
    existing: ExternalEffectRecord,
    *,
    side_effect: SideEffectLevel,
    request_fingerprint: str,
    compensation: CompensationPlan | None,
) -> None:
    """保证同一幂等身份只表示同一份外部请求。

    ``task_id + step_id + iteration_number + effect_name`` 相同表示技术重投，不能表示
    另一份业务写入。若重投时 ``request_fingerprint`` 或 ``side_effect`` 已变化，复用旧
    成功结果会让 Candidate 与外部真实状态不一致；创建新记录又会破坏同一 iteration 的
    幂等语义。因此这里直接拒绝，要求 Handler 修复同轮参数不稳定的问题。

    已持久化的 ``compensation`` 也不能被另一份计划静默替换。首次没有计划时仍允许补充，
    这是现有 Ledger 明确支持的操作；一旦存在，后续只能提交完全相同的计划。
    """

    mismatched: list[str] = []
    if existing.side_effect is not side_effect:
        mismatched.append("side_effect")
    if existing.request_fingerprint != request_fingerprint:
        mismatched.append("request_fingerprint")
    if (
        existing.compensation is not None
        and compensation is not None
        and existing.compensation != compensation
    ):
        mismatched.append("compensation")
    if mismatched:
        raise ValueError(
            "external effect retry changed immutable intent fields: "
            + ", ".join(mismatched)
        )


class ExternalEffectLedger(ABC):
    """副作用意图、服务商结果和人工补偿状态的存储边界。

    实现必须按 ``owner_id`` 隔离读取与修改，并以包含 ``iteration_number`` 的确定性
    副作用 ID 合并同一轮的并发技术重投。它只持久化事实和状态，绝不在调用这些方法时
    直接发起外部服务请求；若把调用动作放进 Repository，数据库事务重试反而可能重复
    触发外部操作。
    """

    # 该抽象使运行时不依赖具体存储实现：测试可使用内存台账，生产可使用 SQL 台账。

    @abstractmethod
    async def begin(
        self,
        *,
        owner_id: str,
        task_id: str,
        step_id: str,
        iteration_number: int,
        execution_id: str,
        effect_name: str,
        side_effect: SideEffectLevel,
        request_fingerprint: str = "",
        compensation: CompensationPlan | None = None,
    ) -> ExternalEffectRecord:
        """在调用服务商前创建或获取确定性副作用意图。"""

        # 实现必须保证：相同 task、step、iteration、effect_name 返回同一逻辑记录；
        # 不同 iteration 则必须得到不同记录和服务商幂等键。
        ...

    @abstractmethod
    async def mark_succeeded(
        self,
        *,
        owner_id: str,
        task_id: str,
        step_id: str,
        iteration_number: int,
        effect_name: str,
        external_reference: str | None = None,
        result: dict[str, Any] | None = None,
    ) -> ExternalEffectRecord:
        """持久化服务商已接受的结果；晚到的成功结果仍需保留以供对账。"""

        # 即使此前曾被标为 UNKNOWN，后续收到的成功回调也应被保存，供对账使用。
        ...

    @abstractmethod
    async def mark_execution_unknown(
        self,
        *,
        owner_id: str,
        task_id: str,
        step_id: str,
        iteration_number: int,
        execution_id: str,
        reason: str,
    ) -> None:
        """将丢失执行归属中未完成的意图标为需要对账。"""

        # 只迁移仍为 INTENT 的记录，不能覆盖已经晚到的成功确认。
        ...

    @abstractmethod
    async def require_compensation(
        self,
        *,
        owner_id: str,
        task_id: str,
        reason: str,
    ) -> None:
        """将成功且可补偿的副作用标为等待人工补偿，但绝不直接执行补偿。"""

        # 调用方在此之后再显式执行补偿，台账本身绝不产生外部调用。
        ...

    @abstractmethod
    async def begin_compensation(
        self,
        *,
        owner_id: str,
        task_id: str,
        step_id: str,
        iteration_number: int,
        effect_name: str,
    ) -> ExternalEffectRecord:
        """记录显式补偿意图，并返回其稳定的服务商幂等键。"""

        ...

    @abstractmethod
    async def complete_compensation(
        self,
        *,
        owner_id: str,
        task_id: str,
        step_id: str,
        iteration_number: int,
        effect_name: str,
        succeeded: bool,
        external_reference: str | None = None,
        error: str = "",
    ) -> ExternalEffectRecord:
        """记录已经实际执行的补偿调用所观察到的结果。"""

        ...

    @abstractmethod
    async def list_for_task(
        self, *, owner_id: str, task_id: str
    ) -> tuple[ExternalEffectRecord, ...]:
        """按稳定顺序返回任务所有者可见的全部副作用记录。"""

        ...


class SkillEffectLedger:
    """严格限定在一次已租约 Skill 调用内的 Handler 台账门面。

    具备写入能力的 Handler 应按如下顺序使用它::

        effect = await context.effect_ledger.begin_effect("send-message")
        if effect.status is not ExternalEffectStatus.SUCCEEDED:
            response = await provider.send(..., idempotency_key=effect.idempotency_key)
            await context.effect_ledger.mark_succeeded(
                "send-message", external_reference=response.id
            )

    是否已有成功记录因而无需再调用服务商，必须由领域 Handler 判断，而非由运行时
    擅自决定。跨进程崩溃和网络不确定性时，服务商自身的幂等存储仍是最终权威。
    """

    def __init__(
        self,
        ledger: ExternalEffectLedger,
        *,
        owner_id: str,
        task_id: str,
        step_id: str,
        iteration_number: int,
        execution_id: str,
        side_effect: SideEffectLevel,
    ) -> None:
        # 门面绑定到一次已租约的 Skill 调用：调用者无需每次重复传入任务、步骤和执行上下文。
        if iteration_number < 1:
            raise ValueError("effect ledger iteration_number must be at least 1")
        self._ledger = ledger
        self._owner_id = owner_id
        self._task_id = task_id
        self._step_id = step_id
        self._iteration_number = iteration_number
        self._execution_id = execution_id
        self._side_effect = side_effect

    def idempotency_key(self, effect_name: str) -> str:
        """在创建意图前返回确定性的服务商幂等键。"""

        # 某些服务商 SDK 需要在请求对象构造时就拿到键，因此这里允许在创建意图前预取。
        self._validate_effect_name(effect_name)
        return workflow_external_effect_idempotency_key(
            task_id=self._task_id,
            step_id=self._step_id,
            iteration_number=self._iteration_number,
            effect_name=effect_name,
        )

    async def begin_effect(
        self,
        effect_name: str,
        *,
        request_fingerprint: str = "",
        compensation: CompensationPlan | None = None,
    ) -> ExternalEffectRecord:
        """在 Handler 调用外部服务商前持久化副作用意图。"""

        # 调用顺序至关重要：只有意图落库成功后，Handler 才能向服务商发出写请求。
        self._validate_effect_name(effect_name)
        return await self._ledger.begin(
            owner_id=self._owner_id,
            task_id=self._task_id,
            step_id=self._step_id,
            iteration_number=self._iteration_number,
            execution_id=self._execution_id,
            effect_name=effect_name,
            side_effect=self._side_effect,
            request_fingerprint=request_fingerprint,
            compensation=compensation,
        )

    async def mark_succeeded(
        self,
        effect_name: str,
        *,
        external_reference: str | None = None,
        result: dict[str, Any] | None = None,
    ) -> ExternalEffectRecord:
        """记录服务商已接受指定外部副作用。"""

        # 只在已获得明确成功响应（或等价的异步确认）后调用，不能用它掩盖超时。
        self._validate_effect_name(effect_name)
        return await self._ledger.mark_succeeded(
            owner_id=self._owner_id,
            task_id=self._task_id,
            step_id=self._step_id,
            iteration_number=self._iteration_number,
            effect_name=effect_name,
            external_reference=external_reference,
            result=result,
        )

    async def mark_unknown(self, effect_name: str, *, reason: str) -> None:
        """标记不确定的服务商结果，而不将其视为可安全重放的失败。"""

        # 虽然参数保留 effect_name 以保持调用接口一致，但底层按 execution_id 批量标记：
        # 同一执行中可能在异常发生前创建了多个尚未完成的外部意图。
        self._validate_effect_name(effect_name)
        await self._ledger.mark_execution_unknown(
            owner_id=self._owner_id,
            task_id=self._task_id,
            step_id=self._step_id,
            iteration_number=self._iteration_number,
            execution_id=self._execution_id,
            reason=reason,
        )

    def _validate_effect_name(self, effect_name: str) -> None:
        # 空白名称会破坏确定性 ID 的语义，也难以在审计记录中区分不同副作用。
        if not effect_name.strip():
            raise ValueError("external effect name must not be empty")
        # 只读 Skill 不应创建外部副作用意图；这一层在发出请求前阻断错误的使用方式。
        if self._side_effect not in {
            SideEffectLevel.WRITE,
            SideEffectLevel.IRREVERSIBLE,
        }:
            raise RuntimeError(
                "only WRITE or IRREVERSIBLE skills may create external effect intents"
            )


class InMemoryExternalEffectLedger(ExternalEffectLedger):
    """供测试和无数据库开发模式使用的进程内台账。

    该实现通过异步锁和深拷贝模拟同进程内的原子读写与隔离，但数据不会跨进程或
    重启保存，生产环境应使用 SQL 实现。
    """

    def __init__(self) -> None:
        # Pydantic 模型是可变的；锁与深拷贝共同避免调用方通过返回对象改写内部状态。
        self._records: dict[str, ExternalEffectRecord] = {}
        self._lock = asyncio.Lock()

    async def begin(
        self,
        *,
        owner_id: str,
        task_id: str,
        step_id: str,
        iteration_number: int,
        execution_id: str,
        effect_name: str,
        side_effect: SideEffectLevel,
        request_fingerprint: str = "",
        compensation: CompensationPlan | None = None,
    ) -> ExternalEffectRecord:
        # 确定性 ID 既是字典键，也是“创建或复用”操作的并发归并键。
        effect_id = workflow_external_effect_id(
            task_id=task_id,
            step_id=step_id,
            iteration_number=iteration_number,
            effect_name=effect_name,
        )
        async with self._lock:
            existing = self._records.get(effect_id)
            if existing is not None:
                # 同一逻辑效果已存在时不覆盖原请求摘要或所有者；仅更新仍未成功记录的执行归属。
                if existing.owner_id != owner_id:
                    raise KeyError("external effect is unavailable for owner")
                _validate_reused_effect_intent(
                    existing,
                    side_effect=side_effect,
                    request_fingerprint=request_fingerprint,
                    compensation=compensation,
                )
                updated = existing.model_copy(deep=True)
                if updated.status is not ExternalEffectStatus.SUCCEEDED:
                    updated.execution_id = execution_id
                    updated.updated_at = utc_now()
                if updated.compensation is None and compensation is not None:
                    # 只允许补充缺失的补偿计划，避免重试请求悄悄替换已审计的补偿语义。
                    updated.compensation = compensation
                    updated.compensation_idempotency_key = (
                        workflow_compensation_idempotency_key(
                            task_id=task_id,
                            step_id=step_id,
                            iteration_number=iteration_number,
                            effect_name=effect_name,
                        )
                    )
                    updated.updated_at = utc_now()
                self._records[effect_id] = updated
                return updated.model_copy(deep=True)
            now = utc_now()
            # 首次创建即记录 INTENT，之后 Handler 才可持幂等键调用外部服务。
            record = ExternalEffectRecord(
                id=effect_id,
                owner_id=owner_id,
                task_id=task_id,
                step_id=step_id,
                iteration_number=iteration_number,
                effect_name=effect_name,
                idempotency_key=workflow_external_effect_idempotency_key(
                    task_id=task_id,
                    step_id=step_id,
                    iteration_number=iteration_number,
                    effect_name=effect_name,
                ),
                execution_id=execution_id,
                side_effect=side_effect,
                request_fingerprint=request_fingerprint,
                compensation=compensation,
                compensation_idempotency_key=(
                    workflow_compensation_idempotency_key(
                        task_id=task_id,
                        step_id=step_id,
                        iteration_number=iteration_number,
                        effect_name=effect_name,
                    )
                    if compensation is not None
                    else None
                ),
                created_at=now,
                updated_at=now,
            )
            self._records[effect_id] = record
            return record.model_copy(deep=True)

    async def mark_succeeded(
        self,
        *,
        owner_id: str,
        task_id: str,
        step_id: str,
        iteration_number: int,
        effect_name: str,
        external_reference: str | None = None,
        result: dict[str, Any] | None = None,
    ) -> ExternalEffectRecord:
        async with self._lock:
            # _require 返回拷贝，修改后必须重新写回字典，才不会泄漏可变内部对象。
            record = self._require(
                owner_id, task_id, step_id, iteration_number, effect_name
            )
            record.status = ExternalEffectStatus.SUCCEEDED
            record.external_reference = external_reference
            record.result = dict(result or {})
            record.error = ""
            record.updated_at = utc_now()
            self._records[record.id] = record
            return record.model_copy(deep=True)

    async def mark_execution_unknown(
        self,
        *,
        owner_id: str,
        task_id: str,
        step_id: str,
        iteration_number: int,
        execution_id: str,
        reason: str,
    ) -> None:
        if iteration_number < 1:
            # mark_execution_unknown 不通过确定性 ID 查找，所以需要在这里单独校验；
            # 否则非法轮次只会静默匹配不到记录，掩盖调用方没有传当前 iteration 的错误。
            raise ValueError("external effect iteration_number must be at least 1")
        async with self._lock:
            for record in self._records.values():
                # 执行中断只能把未确认的 INTENT 标成 UNKNOWN，不能回退已成功的记录。
                if (
                    record.owner_id == owner_id
                    and record.task_id == task_id
                    and record.step_id == step_id
                    and record.iteration_number == iteration_number
                    and record.execution_id == execution_id
                    and record.status is ExternalEffectStatus.INTENT
                ):
                    record.status = ExternalEffectStatus.UNKNOWN
                    record.error = reason
                    record.updated_at = utc_now()

    async def require_compensation(
        self,
        *,
        owner_id: str,
        task_id: str,
        reason: str,
    ) -> None:
        async with self._lock:
            for record in self._records.values():
                # 仅对确实成功且预先声明了补偿方案的操作提出补偿要求。
                if (
                    record.owner_id == owner_id
                    and record.task_id == task_id
                    and record.status is ExternalEffectStatus.SUCCEEDED
                    and record.compensation is not None
                    and record.compensation_status is CompensationStatus.NOT_REQUIRED
                ):
                    record.compensation_status = CompensationStatus.REQUIRED
                    record.compensation_error = reason
                    record.updated_at = utc_now()

    async def begin_compensation(
        self,
        *,
        owner_id: str,
        task_id: str,
        step_id: str,
        iteration_number: int,
        effect_name: str,
    ) -> ExternalEffectRecord:
        async with self._lock:
            record = self._require(
                owner_id, task_id, step_id, iteration_number, effect_name
            )
            # 不存在计划时无法安全推断如何撤销，必须由上层显式处理。
            if record.compensation is None:
                raise ValueError("external effect has no declared compensation")
            if record.compensation_status not in {
                CompensationStatus.REQUIRED,
                CompensationStatus.IN_PROGRESS,
            }:
                raise ValueError("external effect compensation is not required")
            record.compensation_status = CompensationStatus.IN_PROGRESS
            record.compensation_error = ""
            record.updated_at = utc_now()
            self._records[record.id] = record
            return record.model_copy(deep=True)

    async def complete_compensation(
        self,
        *,
        owner_id: str,
        task_id: str,
        step_id: str,
        iteration_number: int,
        effect_name: str,
        succeeded: bool,
        external_reference: str | None = None,
        error: str = "",
    ) -> ExternalEffectRecord:
        async with self._lock:
            record = self._require(
                owner_id, task_id, step_id, iteration_number, effect_name
            )
            # 防止调用方跳过 begin_compensation 而直接伪造补偿完成结果。
            if record.compensation_status is not CompensationStatus.IN_PROGRESS:
                raise ValueError("external effect compensation has not been started")
            record.compensation_status = (
                CompensationStatus.SUCCEEDED if succeeded else CompensationStatus.FAILED
            )
            record.compensation_external_reference = external_reference
            record.compensation_error = "" if succeeded else error
            record.updated_at = utc_now()
            self._records[record.id] = record
            return record.model_copy(deep=True)

    async def list_for_task(
        self, *, owner_id: str, task_id: str
    ) -> tuple[ExternalEffectRecord, ...]:
        async with self._lock:
            # 按创建时间再按 ID 排序，确保 API 返回顺序稳定，便于审计和可重复测试。
            return tuple(
                record.model_copy(deep=True)
                for record in sorted(
                    (
                        item
                        for item in self._records.values()
                        if item.owner_id == owner_id and item.task_id == task_id
                    ),
                    key=lambda item: (item.iteration_number, item.created_at, item.id),
                )
            )

    def _require(
        self,
        owner_id: str,
        task_id: str,
        step_id: str,
        iteration_number: int,
        effect_name: str,
    ) -> ExternalEffectRecord:
        # 所有者是访问控制的一部分，而非仅用于筛选；未知记录与无权记录统一不透露详情。
        effect_id = workflow_external_effect_id(
            task_id=task_id,
            step_id=step_id,
            iteration_number=iteration_number,
            effect_name=effect_name,
        )
        record = self._records.get(effect_id)
        if record is None or record.owner_id != owner_id:
            raise KeyError("external effect is unavailable for owner")
        return record.model_copy(deep=True)


class WorkflowExternalEffectRow(Base):
    """外部副作用台账的当前持久化行；它与任务 payload 和任务事件独立存储。

    任务快照描述调度状态，副作用行描述第三方业务动作。二者分离可避免频繁更新
    副作用结果时重写整个任务 payload，也便于按任务和所有者单独审计。
    """

    __tablename__ = "business_workflow_external_effects"
    __table_args__ = (
        # 按所有者、任务和步骤建立索引，覆盖审计查询和中断执行的批量状态迁移。
        Index("ix_business_workflow_effect_owner_id", "owner_id"),
        Index("ix_business_workflow_effect_task_id", "task_id"),
        Index(
            "ix_business_workflow_effect_owner_task",
            "owner_id",
            "task_id",
            "created_at",
        ),
        Index(
            "ix_business_workflow_effect_owner_task_step",
            "owner_id",
            "task_id",
            "step_id",
            "iteration_number",
        ),
        # 除确定性 UUID 主键外，再用可读业务字段约束同一轮的逻辑副作用。这样即使
        # 日后 ID 生成函数演进，数据库仍不会允许同一轮出现两条同名意图。
        Index(
            "uq_business_workflow_effect_logical",
            "owner_id",
            "task_id",
            "step_id",
            "iteration_number",
            "effect_name",
            unique=True,
        ),
        # 服务商幂等键全局唯一，避免不同逻辑记录向同一提供商重复使用同一请求键。
        Index(
            "ix_business_workflow_effect_idempotency", "idempotency_key", unique=True
        ),
    )

    # 列结构与 ExternalEffectRecord 一一对应；JSON 列仅存可安全序列化的领域数据。
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(64), nullable=False)
    task_id: Mapped[str] = mapped_column(String(64), nullable=False)
    step_id: Mapped[str] = mapped_column(String(128), nullable=False)
    iteration_number: Mapped[int] = mapped_column(nullable=False)
    effect_name: Mapped[str] = mapped_column(String(128), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False)
    execution_id: Mapped[str] = mapped_column(String(36), nullable=False)
    side_effect: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(Text, nullable=False, default="")
    external_reference: Mapped[str | None] = mapped_column(Text)
    result_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    compensation_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    compensation_idempotency_key: Mapped[str | None] = mapped_column(String(64))
    compensation_status: Mapped[str] = mapped_column(String(32), nullable=False)
    compensation_external_reference: Mapped[str | None] = mapped_column(Text)
    compensation_error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class SqlExternalEffectLedger(ExternalEffectLedger):
    """以确定性 ID 作为跨进程归并键的 SQLite/PostgreSQL 台账实现。

    数据库唯一性约束和事务处理并发 ``begin`` 调用：竞争创建时获胜记录的服务商
    幂等键保持权威，其他调用回读该记录而非覆盖其请求或执行上下文。
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sf = session_factory

    @staticmethod
    def _record(row: WorkflowExternalEffectRow) -> ExternalEffectRecord:
        # ORM 行对象不离开 session 边界；转换为 Pydantic 记录可避免调用方懒加载或意外持久化修改。
        return ExternalEffectRecord(
            id=row.id,
            owner_id=row.owner_id,
            task_id=row.task_id,
            step_id=row.step_id,
            iteration_number=row.iteration_number,
            effect_name=row.effect_name,
            idempotency_key=row.idempotency_key,
            execution_id=row.execution_id,
            side_effect=SideEffectLevel(row.side_effect),
            status=ExternalEffectStatus(row.status),
            request_fingerprint=row.request_fingerprint,
            external_reference=row.external_reference,
            result=dict(row.result_json or {}),
            error=row.error,
            compensation=(
                CompensationPlan.model_validate(row.compensation_json)
                if row.compensation_json is not None
                else None
            ),
            compensation_idempotency_key=row.compensation_idempotency_key,
            compensation_status=CompensationStatus(row.compensation_status),
            compensation_external_reference=row.compensation_external_reference,
            compensation_error=row.compensation_error,
            created_at=_as_utc(row.created_at),
            updated_at=_as_utc(row.updated_at),
        )

    async def begin(
        self,
        *,
        owner_id: str,
        task_id: str,
        step_id: str,
        iteration_number: int,
        execution_id: str,
        effect_name: str,
        side_effect: SideEffectLevel,
        request_fingerprint: str = "",
        compensation: CompensationPlan | None = None,
    ) -> ExternalEffectRecord:
        # 由确定性 ID 充当跨进程“创建或复用”的自然键，而不是依赖单进程锁。
        effect_id = workflow_external_effect_id(
            task_id=task_id,
            step_id=step_id,
            iteration_number=iteration_number,
            effect_name=effect_name,
        )
        async with self._sf() as session:
            row = await session.get(WorkflowExternalEffectRow, effect_id)
            if row is None:
                now = utc_now()
                # 在事务提交前把意图与提供商幂等键一起写入，以保证二者可在崩溃后共同恢复。
                row = WorkflowExternalEffectRow(
                    id=effect_id,
                    owner_id=owner_id,
                    task_id=task_id,
                    step_id=step_id,
                    iteration_number=iteration_number,
                    effect_name=effect_name,
                    idempotency_key=workflow_external_effect_idempotency_key(
                        task_id=task_id,
                        step_id=step_id,
                        iteration_number=iteration_number,
                        effect_name=effect_name,
                    ),
                    execution_id=execution_id,
                    side_effect=side_effect.value,
                    status=ExternalEffectStatus.INTENT.value,
                    request_fingerprint=request_fingerprint,
                    result_json={},
                    error="",
                    compensation_json=(
                        compensation.model_dump(mode="json")
                        if compensation is not None
                        else None
                    ),
                    compensation_idempotency_key=(
                        workflow_compensation_idempotency_key(
                            task_id=task_id,
                            step_id=step_id,
                            iteration_number=iteration_number,
                            effect_name=effect_name,
                        )
                        if compensation is not None
                        else None
                    ),
                    compensation_status=CompensationStatus.NOT_REQUIRED.value,
                    compensation_error="",
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
                try:
                    # 先构造脱离 session 的返回值；提交成功后该对象仍可安全返回。
                    record = self._record(row)
                    await session.commit()
                except IntegrityError:
                    # 并发 worker 已创建同一确定性意图，其服务商幂等键才是权威值，
                    # 因此必须回读而不能覆盖。
                    # 并发插入冲突后必须回滚事务，再读取获胜记录；不能覆盖其执行 ID 或请求内容。
                    await session.rollback()
                    row = await session.get(WorkflowExternalEffectRow, effect_id)
                    if row is None:
                        raise
                else:
                    return record
            if row.owner_id != owner_id:
                raise KeyError("external effect is unavailable for owner")
            # 并发插入冲突和普通技术重投都会走到这里。两种情况都必须核对获胜记录，
            # 不能仅因为确定性 ID 相同就假定实际外部请求也相同。
            _validate_reused_effect_intent(
                self._record(row),
                side_effect=side_effect,
                request_fingerprint=request_fingerprint,
                compensation=compensation,
            )
            changed = False
            if row.status != ExternalEffectStatus.SUCCEEDED.value:
                # 已成功记录保持最初成功对应的执行信息，避免后续重试掩盖审计轨迹。
                row.execution_id = execution_id
                changed = True
            if row.compensation_json is None and compensation is not None:
                # 仅允许为历史记录补充缺失计划，不能替换已持久化的补偿元数据。
                row.compensation_json = compensation.model_dump(mode="json")
                row.compensation_idempotency_key = (
                    workflow_compensation_idempotency_key(
                        task_id=task_id,
                        step_id=step_id,
                        iteration_number=iteration_number,
                        effect_name=effect_name,
                    )
                )
                changed = True
            if changed:
                row.updated_at = utc_now()
            record = self._record(row)
            if changed:
                # 无变更时不发起写事务；有变更才提交以更新 updated_at 和记录内容。
                await session.commit()
            return record

    async def mark_succeeded(
        self,
        *,
        owner_id: str,
        task_id: str,
        step_id: str,
        iteration_number: int,
        effect_name: str,
        external_reference: str | None = None,
        result: dict[str, Any] | None = None,
    ) -> ExternalEffectRecord:
        return await self._update_one(
            owner_id=owner_id,
            task_id=task_id,
            step_id=step_id,
            iteration_number=iteration_number,
            effect_name=effect_name,
            values={
                "status": ExternalEffectStatus.SUCCEEDED.value,
                "external_reference": external_reference,
                "result_json": dict(result or {}),
                "error": "",
                "updated_at": utc_now(),
            },
        )

    async def mark_execution_unknown(
        self,
        *,
        owner_id: str,
        task_id: str,
        step_id: str,
        iteration_number: int,
        execution_id: str,
        reason: str,
    ) -> None:
        if iteration_number < 1:
            # 与内存后端保持同一失败语义，避免 SQL 条件更新把非法轮次当作“没有遗留意图”。
            raise ValueError("external effect iteration_number must be at least 1")
        async with self._sf() as session:
            # 使用条件 UPDATE 原子迁移整批残留意图，避免先查询后逐条更新造成竞争窗口。
            await session.execute(
                update(WorkflowExternalEffectRow)
                .where(
                    WorkflowExternalEffectRow.owner_id == owner_id,
                    WorkflowExternalEffectRow.task_id == task_id,
                    WorkflowExternalEffectRow.step_id == step_id,
                    WorkflowExternalEffectRow.iteration_number == iteration_number,
                    WorkflowExternalEffectRow.execution_id == execution_id,
                    WorkflowExternalEffectRow.status
                    == ExternalEffectStatus.INTENT.value,
                )
                .values(
                    status=ExternalEffectStatus.UNKNOWN.value,
                    error=reason,
                    updated_at=utc_now(),
                )
            )
            await session.commit()

    async def require_compensation(
        self,
        *,
        owner_id: str,
        task_id: str,
        reason: str,
    ) -> None:
        async with self._sf() as session:
            # 仅影响已确认成功且可补偿的效果；无需补偿或已开始补偿的记录保持原状态。
            await session.execute(
                update(WorkflowExternalEffectRow)
                .where(
                    WorkflowExternalEffectRow.owner_id == owner_id,
                    WorkflowExternalEffectRow.task_id == task_id,
                    WorkflowExternalEffectRow.status
                    == ExternalEffectStatus.SUCCEEDED.value,
                    WorkflowExternalEffectRow.compensation_json.is_not(None),
                    WorkflowExternalEffectRow.compensation_status
                    == CompensationStatus.NOT_REQUIRED.value,
                )
                .values(
                    compensation_status=CompensationStatus.REQUIRED.value,
                    compensation_error=reason,
                    updated_at=utc_now(),
                )
            )
            await session.commit()

    async def begin_compensation(
        self,
        *,
        owner_id: str,
        task_id: str,
        step_id: str,
        iteration_number: int,
        effect_name: str,
    ) -> ExternalEffectRecord:
        # 通过统一的受控更新路径校验补偿前置条件，再将状态推进到 IN_PROGRESS。
        record = await self._update_one(
            owner_id=owner_id,
            task_id=task_id,
            step_id=step_id,
            iteration_number=iteration_number,
            effect_name=effect_name,
            values={
                "compensation_status": CompensationStatus.IN_PROGRESS.value,
                "compensation_error": "",
                "updated_at": utc_now(),
            },
            allowed_compensation_statuses={
                CompensationStatus.REQUIRED,
                CompensationStatus.IN_PROGRESS,
            },
            require_compensation=True,
        )
        return record

    async def complete_compensation(
        self,
        *,
        owner_id: str,
        task_id: str,
        step_id: str,
        iteration_number: int,
        effect_name: str,
        succeeded: bool,
        external_reference: str | None = None,
        error: str = "",
    ) -> ExternalEffectRecord:
        # 补偿结果只允许从 IN_PROGRESS 结束，防止跳过“开始补偿”审计事件。
        return await self._update_one(
            owner_id=owner_id,
            task_id=task_id,
            step_id=step_id,
            iteration_number=iteration_number,
            effect_name=effect_name,
            values={
                "compensation_status": (
                    CompensationStatus.SUCCEEDED.value
                    if succeeded
                    else CompensationStatus.FAILED.value
                ),
                "compensation_external_reference": external_reference,
                "compensation_error": "" if succeeded else error,
                "updated_at": utc_now(),
            },
            allowed_compensation_statuses={CompensationStatus.IN_PROGRESS},
        )

    async def list_for_task(
        self, *, owner_id: str, task_id: str
    ) -> tuple[ExternalEffectRecord, ...]:
        async with self._sf() as session:
            # 将所有者条件放入 SQL，避免先读取再在应用层过滤造成跨所有者数据暴露。
            rows = (
                await session.execute(
                    select(WorkflowExternalEffectRow)
                    .where(
                        WorkflowExternalEffectRow.owner_id == owner_id,
                        WorkflowExternalEffectRow.task_id == task_id,
                    )
                    .order_by(
                        WorkflowExternalEffectRow.iteration_number.asc(),
                        WorkflowExternalEffectRow.created_at.asc(),
                        WorkflowExternalEffectRow.id.asc(),
                    )
                )
            ).scalars()
            return tuple(self._record(row) for row in rows)

    async def _update_one(
        self,
        *,
        owner_id: str,
        task_id: str,
        step_id: str,
        iteration_number: int,
        effect_name: str,
        values: dict[str, Any],
        allowed_compensation_statuses: set[CompensationStatus] | None = None,
        require_compensation: bool = False,
    ) -> ExternalEffectRecord:
        # 该帮助方法集中所有“单条记录状态推进”的访问控制与状态机校验，
        # 使 mark_succeeded、开始补偿和结束补偿共享同一套安全边界。
        effect_id = workflow_external_effect_id(
            task_id=task_id,
            step_id=step_id,
            iteration_number=iteration_number,
            effect_name=effect_name,
        )
        async with self._sf() as session:
            row = await session.get(WorkflowExternalEffectRow, effect_id)
            if row is None or row.owner_id != owner_id:
                raise KeyError("external effect is unavailable for owner")
            if require_compensation and row.compensation_json is None:
                raise ValueError("external effect has no declared compensation")
            if (
                allowed_compensation_statuses is not None
                and CompensationStatus(row.compensation_status)
                not in allowed_compensation_statuses
            ):
                # NOT_REQUIRED 与“已开始但状态不匹配”需要给出不同诊断，帮助调用方修正顺序。
                if row.compensation_status == CompensationStatus.NOT_REQUIRED.value:
                    raise ValueError("external effect compensation is not required")
                raise ValueError("external effect compensation has not been started")
            for name, value in values.items():
                # values 由本模块各公开方法构造；集中赋值避免散落的状态更新漏掉字段。
                setattr(row, name, value)
            record = self._record(row)
            await session.commit()
            return record


def _as_utc(value: datetime) -> datetime:
    """将 SQLite 可能返回的无时区时间统一为本包约定的 UTC 时间。"""

    # SQLite 可能丢失时区信息；约定将无时区值解释为 UTC，而不是按服务器本地时区猜测。
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
