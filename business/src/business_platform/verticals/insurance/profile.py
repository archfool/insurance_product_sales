"""把客户档案实现为可选的主体记忆模块。

``CustomerProfileMemoryModule`` 是客户档案的领域读写边界，同时实现通用
``SubjectMemoryModule`` 契约。把它加入 ``SubjectMemoryCatalog`` 后，保障检视会将客户
档案快照与其它已关联模块一起暴露给 LLM；从启动装配列表移除它后，客户档案专用
HTTP Route 和 Agent Tool 会明确报告模块不可用，保障检视仍可使用其它记忆继续生成
资料不足的有限报告。

该模块维护 ``customer_id`` 不可变约束、为每次字段替换记录来源证据，并区分可直接
写入的明确事实与必须等待确认的模型推断。底层 ``SubjectMemoryRepository`` 负责并发
版本、候选项持久化和所有者隔离，本模块负责 ``CustomerProfile`` Schema 和保险领域
规则。若没有这一层而让调用方直接写 Repository，客户档案可以绕过成员引用、事实
来源和不可变 ID 校验，随后进入计算器的数据就不再可信。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from business_platform.subject_memory import (
    MemoryUpdateSource,
    SubjectMemoryCandidate,
    SubjectMemoryDocument,
    SubjectMemoryModule,
    SubjectMemoryRepository,
    apply_json_pointer_patch,
)
from business_platform.verticals.insurance.models import (
    CustomerProfile,
    FactSource,
    FieldEvidence,
)

# 主体记忆类型是仓储分区与候选项验证的稳定契约，修改它会使历史档案无法被当前
# 保险服务读取，因此应通过迁移或版本化策略演进，而不是直接改写已有值。
CUSTOMER_PROFILE_MEMORY_TYPE = "insurance.customer-profile"


class CustomerProfileMemoryModule(SubjectMemoryModule):
    """负责客户档案校验、事实来源策略和 ``customer_id`` 不变量。

    调用方必须提供已鉴权的 ``owner_id``；服务不会从请求内容推断所有者。由此可使
    HTTP Route、Agent Tool、后台任务和 ``SubjectMemoryCatalog`` 共享同一套档案规则，
    而不会绕过租户隔离。

    ``CustomerProfileMemoryModule`` 除了提供 create、get、update 和 candidate 审核等
    客户档案专用方法，还通过 ``get_document``、``memory_type``、``description`` 和
    ``data_model`` 与通用目录协作。通用目录只读取这些稳定契约，不知道客户档案的
    字段细节；本模块也不负责决定哪些工作流会消费快照，该编排职责属于
    ``InsuranceService``。
    """

    def __init__(self, repository: SubjectMemoryRepository) -> None:
        """绑定已配置的主体记忆仓储；仓储实现可以是内存或 SQL。"""

        self._repository = repository

    @property
    def memory_type(self) -> str:
        """返回客户档案在 ``SubjectMemoryRepository`` 中使用的稳定分区类型。"""

        return CUSTOMER_PROFILE_MEMORY_TYPE

    @property
    def description(self) -> str:
        """返回随客户档案快照提供给 LLM 的用途与可信边界说明。"""

        return (
            "客户及其家庭的权威结构化档案，包含成员、财务、现有保障、规划目标与"
            "字段来源；未知值不得推断为零或空集合。"
        )

    @property
    def data_model(self) -> type[CustomerProfile]:
        """返回用于规范化模块快照的 ``CustomerProfile`` Schema。"""

        return CustomerProfile

    async def get_document(
        self, *, owner_id: str, subject_id: str
    ) -> SubjectMemoryDocument | None:
        """读取客户档案的原始版本化文档，供 ``SubjectMemoryModule.snapshot`` 使用。

        该方法只连接通用模块协议与 Repository，不把原始 ``SubjectMemoryDocument``
        暴露给 HTTP Route 或 Agent Tool；领域调用方应继续使用 ``get`` 获得经过
        ``CustomerProfile`` 校验的对象。
        """

        return await self._repository.get(
            owner_id=owner_id,
            subject_id=subject_id,
            memory_type=self.memory_type,
        )

    @staticmethod
    def _patch_with_evidence(
        patch: dict[str, Any],
        *,
        source: MemoryUpdateSource,
        reason: str,
    ) -> dict[str, Any]:
        """为每一次领域数据替换附加字段级来源信息。

        修订记录回答“哪个操作修改了文档”；Evidence Map 则无需重放完整事件日志，
        即可回答报告生成时更重要的问题：“当前字段值来自哪里”。推断来源与候选
        Patch 一同暂存，因此只会在候选项被接受后生效。
        """

        if any(
            path == "/field_evidence" or path.startswith("/field_evidence/")
            for path in patch
        ):
            raise ValueError(
                "field_evidence is maintained by CustomerProfileMemoryModule"
            )
        fact_source = {
            MemoryUpdateSource.USER_EXPLICIT: FactSource.USER_EXPLICIT,
            MemoryUpdateSource.AUTHORITATIVE_API: FactSource.AUTHORITATIVE_API,
            MemoryUpdateSource.MODEL_INFERENCE: FactSource.MODEL_INFERENCE_CONFIRMED,
        }.get(source)
        if fact_source is None:
            return dict(patch)

        effective_patch = dict(patch)
        for path in patch:
            # JSON Pointer 本身也可以作为 field_evidence 的字典键。这里再转义一次，
            # 确保通用 Patcher 把 `/foo/bar` 保存为一个键，而不是尝试创建嵌套对象。
            evidence_key = path.replace("~", "~0").replace("/", "~1")
            effective_patch[f"/field_evidence/{evidence_key}"] = FieldEvidence(
                source=fact_source,
                source_reference=reason or None,
                confirmed=True,
            ).model_dump(mode="json")
        return effective_patch

    @staticmethod
    def _profile(document: SubjectMemoryDocument) -> CustomerProfile:
        """将仓储文档数据重新校验为保险领域档案对象。"""

        return CustomerProfile.model_validate(document.data)

    @staticmethod
    def _validate_candidate_document(
        _owner_id: str,
        subject_id: str,
        memory_type: str,
        data: dict[str, Any],
    ) -> None:
        """在候选项真正提交前复用领域 Schema 和不可变 ID 规则。

        仓储在接受模型推断候选项时调用该回调。这样即使候选项等待确认期间领域
        Schema 已收紧，也不会把无效数据写入正式客户档案。
        """

        if memory_type != CUSTOMER_PROFILE_MEMORY_TYPE:
            raise ValueError("candidate memory type does not match customer profile")
        profile = CustomerProfile.model_validate(data)
        if profile.customer_id != subject_id:
            raise ValueError("customer_id is immutable")

    async def create(
        self,
        *,
        owner_id: str,
        profile: CustomerProfile,
        thread_id: str | None = None,
    ) -> tuple[CustomerProfile, int]:
        """创建当前所有者的一份新客户档案，并返回其初始版本号。

        创建操作视为用户明确提供事实；若资料来自外部权威接口或模型推断，应改用
        相应来源的 ``update`` 流程，避免伪造事实来源。
        """

        document = await self._repository.create(
            owner_id=owner_id,
            subject_id=profile.customer_id,
            memory_type=self.memory_type,
            data=profile.model_dump(mode="json"),
            source=MemoryUpdateSource.USER_EXPLICIT,
            reason="create insurance customer profile",
            thread_id=thread_id,
        )
        return self._profile(document), document.version

    async def get(
        self, *, owner_id: str, customer_id: str
    ) -> tuple[CustomerProfile, int] | None:
        """读取当前所有者的客户档案及乐观锁版本；不存在或无权访问时返回 ``None``。"""

        document = await self.get_document(
            owner_id=owner_id,
            subject_id=customer_id,
        )
        return (self._profile(document), document.version) if document else None

    async def update(
        self,
        *,
        owner_id: str,
        customer_id: str,
        expected_version: int,
        patch: dict[str, Any],
        source: MemoryUpdateSource,
        reason: str = "",
        thread_id: str | None = None,
        task_id: str | None = None,
    ) -> tuple[CustomerProfile | None, int | None, SubjectMemoryCandidate | None]:
        """按 JSON Pointer 更新档案，或为模型推断创建待确认候选项。

        任何更新均先在内存中应用补丁并通过完整 Schema 校验。用户明确事实和权威
        接口事实会以 ``expected_version`` 执行乐观锁写入；模型推断则只创建候选项，
        返回 ``(None, None, candidate)``，在用户确认前绝不改变正式档案。
        """

        current = await self._repository.get(
            owner_id=owner_id,
            subject_id=customer_id,
            memory_type=self.memory_type,
        )
        if current is None:
            raise KeyError(f"customer profile not found: {customer_id}")

        effective_patch = self._patch_with_evidence(patch, source=source, reason=reason)
        # 先在当前快照上试应用补丁，可在写入仓储之前同时验证字段类型、跨对象引用
        # 和 customer_id 不可变约束，避免保存无法被计算器读取的中间数据。
        candidate_data = apply_json_pointer_patch(current.data, effective_patch)
        validated = CustomerProfile.model_validate(candidate_data)
        if validated.customer_id != customer_id:
            raise ValueError("customer_id is immutable")

        if source is MemoryUpdateSource.SYSTEM_DERIVED:
            raise ValueError(
                "derived analysis belongs in task output, not customer facts"
            )
        if source is MemoryUpdateSource.MODEL_INFERENCE:
            # 推断事实只能进入候选队列。候选带基准版本，仓储会在确认时检测其是否
            # 已因其他更新过期，防止旧推断覆盖用户后来明确提供的事实。
            candidate = await self._repository.propose_candidate(
                owner_id=owner_id,
                subject_id=customer_id,
                memory_type=self.memory_type,
                base_version=expected_version,
                patch=effective_patch,
                source=source,
                reason=reason,
                thread_id=thread_id,
                task_id=task_id,
            )
            return None, None, candidate

        document = await self._repository.apply_patch(
            owner_id=owner_id,
            subject_id=customer_id,
            memory_type=self.memory_type,
            expected_version=expected_version,
            patch=effective_patch,
            source=source,
            reason=reason,
            thread_id=thread_id,
            task_id=task_id,
        )
        return self._profile(document), document.version, None

    async def list_candidates(
        self,
        *,
        owner_id: str,
        customer_id: str,
        pending_only: bool = False,
        after_created_at: datetime | None = None,
        after_id: str | None = None,
        limit: int = 100,
    ) -> list[SubjectMemoryCandidate]:
        """按稳定游标分页列出当前所有者该客户的档案候选项。"""

        return await self._repository.list_candidates(
            owner_id=owner_id,
            subject_id=customer_id,
            memory_type=self.memory_type,
            pending_only=pending_only,
            after_created_at=after_created_at,
            after_id=after_id,
            limit=limit,
        )

    async def accept_candidate(
        self, candidate_id: str, *, owner_id: str
    ) -> tuple[CustomerProfile, int]:
        """确认候选事实并写入正式档案，同时再次执行领域校验。"""

        document = await self._repository.accept_candidate(
            candidate_id,
            owner_id=owner_id,
            validator=self._validate_candidate_document,
        )
        return self._profile(document), document.version

    async def reject_candidate(
        self, candidate_id: str, *, owner_id: str
    ) -> SubjectMemoryCandidate:
        """拒绝当前所有者的候选事实；正式档案及其版本保持不变。"""

        return await self._repository.reject_candidate(candidate_id, owner_id=owner_id)
