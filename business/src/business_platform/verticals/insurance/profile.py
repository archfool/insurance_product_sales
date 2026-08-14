"""把客户档案 Schema 与通用完整文档记忆能力连接起来。

``CustomerProfileMemoryModule`` 只负责客户档案自身的不变量和系统维护字段：正文
``customer_id`` 必须等于 Repository scope，分析派生值不能写入权威档案，
``field_evidence`` 只能根据完整旧/新文档差异由本模块生成。文档级创建、读取、更新、
逻辑删除、Draft 和乐观锁均由 ``MutableSubjectMemoryModule`` 统一实现。

HTTP、Lead Tool、Workflow 或其它服务不能向本模块提交 JSON Pointer Patch。它们通过
``CustomerProfileService`` 传入完整 ``CustomerProfile``；公共基类再自动计算内部审计
差异。若保留旧 Patch 适配，调用方仍会依赖字段级写入协议，完整文档 API 就无法成为
唯一可信边界，也会让不同记忆模块继续复制各自的更新代码。
"""

from __future__ import annotations

from business_platform.subject_memory import (
    MemoryUpdateSource,
    MutableSubjectMemoryModule,
    SubjectMemoryRepository,
    TypedSubjectMemoryDocument,
)
from business_platform.verticals.insurance.models import (
    CustomerProfile,
    FactSource,
    FieldEvidence,
)

CUSTOMER_PROFILE_MEMORY_TYPE = "insurance.customer-profile"


def _fact_source(source: MemoryUpdateSource) -> FactSource | None:
    """把通用记忆来源映射为客户档案中的字段证据来源。"""

    return {
        MemoryUpdateSource.USER_EXPLICIT: FactSource.USER_EXPLICIT,
        MemoryUpdateSource.AUTHORITATIVE_API: FactSource.AUTHORITATIVE_API,
        MemoryUpdateSource.MODEL_INFERENCE: FactSource.MODEL_INFERENCE_CONFIRMED,
        MemoryUpdateSource.MODEL_INFERENCE_CONFIRMED: (
            FactSource.MODEL_INFERENCE_CONFIRMED
        ),
    }.get(source)


class CustomerProfileMemoryModule(MutableSubjectMemoryModule[CustomerProfile]):
    """客户档案的 Schema、身份和字段证据维护边界。

    本类不再定义 create/get/update 等领域别名。调用方使用通用
    ``create_document``、``read_document``、``update_document`` 和 ``delete_document``，
    或通过上层 ``CustomerProfileService`` 使用更明确的保险领域名称。这样其它文档模块
    只需继承同一公共基类，不必复制客户档案旧适配方法。
    """

    def __init__(self, repository: SubjectMemoryRepository) -> None:
        super().__init__(repository)

    @property
    def memory_type(self) -> str:
        return CUSTOMER_PROFILE_MEMORY_TYPE

    @property
    def description(self) -> str:
        return (
            "客户及其家庭的权威结构化档案，包含成员、财务、现有保障、规划目标与"
            "字段来源；未知值不得推断为零或空集合。"
        )

    @property
    def data_model(self) -> type[CustomerProfile]:
        return CustomerProfile

    def _validate_document_identity(
        self,
        *,
        owner_id: str,
        subject_id: str,
        document: CustomerProfile,
    ) -> None:
        """保证正文 ``customer_id`` 永远与 Repository scope 一致。"""

        del owner_id
        if document.customer_id != subject_id:
            raise ValueError("customer_id is immutable")

    def _validate_update_document(
        self,
        *,
        current: TypedSubjectMemoryDocument[CustomerProfile],
        document: CustomerProfile,
        source: MemoryUpdateSource,
    ) -> None:
        """阻止分析派生结果进入客户权威事实。"""

        del current, document
        if source is MemoryUpdateSource.SYSTEM_DERIVED:
            raise ValueError(
                "derived analysis belongs in task output, not customer facts"
            )

    def _prepare_create_document(
        self,
        *,
        owner_id: str,
        subject_id: str,
        document: CustomerProfile,
        source: MemoryUpdateSource,
        reason: str,
    ) -> CustomerProfile:
        """创建时拒绝外部证据，并为已提交顶层事实生成初始来源。"""

        del owner_id, subject_id
        if document.field_evidence:
            raise ValueError(
                "field_evidence is maintained by CustomerProfileMemoryModule"
            )
        fact_source = _fact_source(source)
        if fact_source is None:
            return document
        evidence: dict[str, FieldEvidence] = {}
        data = document.model_dump(mode="json")
        for field_name, value in data.items():
            if field_name == "field_evidence" or value is None:
                continue
            # 创建完整档案意味着调用方对这些顶层值负责；空列表和默认对象仍保留来源，
            # 但业务模型本身继续用 None 区分“未知”和“明确为空”。
            path = f"/{field_name}"
            evidence[path] = FieldEvidence(
                source=fact_source,
                source_reference=reason or None,
                confirmed=True,
            )
        return document.model_copy(update={"field_evidence": evidence})

    def _prepare_update_document(
        self,
        *,
        current: TypedSubjectMemoryDocument[CustomerProfile],
        document: CustomerProfile,
        source: MemoryUpdateSource,
        reason: str,
        changed_paths: tuple[str, ...],
    ) -> CustomerProfile:
        """根据完整旧/新文档差异维护 ``field_evidence``。

        调用方读取完整文档后通常会把原有 ``field_evidence`` 一并传回；它必须与当前版本
        完全相同，不能自行新增或改写。真正变化的业务路径由公共基类计算，本方法只为
        这些路径覆盖证据。列表变化按所属字段整体记录，不使用不稳定下标。
        """

        if document.field_evidence != current.data.field_evidence:
            raise ValueError(
                "field_evidence is maintained by CustomerProfileMemoryModule"
            )
        fact_source = _fact_source(source)
        if fact_source is None:
            return document
        evidence = dict(current.data.field_evidence)
        business_paths = tuple(
            path
            for path in changed_paths
            if path != "/field_evidence" and not path.startswith("/field_evidence/")
        )
        if not business_paths:
            raise ValueError(
                "complete customer profile update changes only field_evidence"
            )
        for path in business_paths:
            evidence[path] = FieldEvidence(
                source=fact_source,
                source_reference=reason or None,
                confirmed=True,
            )
        return document.model_copy(update={"field_evidence": evidence})


__all__ = [
    "CUSTOMER_PROFILE_MEMORY_TYPE",
    "CustomerProfileMemoryModule",
]
