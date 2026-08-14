"""定义可在应用启动期装配的主体记忆模块、文档级 CRUD 与只读快照目录。

``SubjectMemoryRepository`` 解决的是“如何安全地保存许多版本化文档”，但它并不知道
每种 ``memory_type`` 的业务含义、Pydantic Schema 或供 LLM 阅读的说明。若只有
Repository 而没有本模块，应用服务仍然只能像旧的客户档案代码一样手工写死某一种
记忆，新增记忆时就必须反复修改服务构造函数和工作流装配逻辑。

本模块用三个层次补齐这条能力链：

* ``SubjectMemoryModule`` 封装一种记忆的类型、说明、Schema 与类型化读取方法；
* ``MutableSubjectMemoryModule`` 在只读能力之上统一提供正式文档 CRUD 和草稿生命周期；
* ``SubjectMemoryModuleSnapshot`` 把某个客户在任务启动时的记忆固化为可序列化快照；
* ``SubjectMemoryCatalog`` 收集启动时关联的任意多个模块，并为工作流一次性读取全部
  快照。

``SubjectMemoryCatalog`` 只负责启动期装配和读取，不提供运行时注册或写入入口。公共
可写基类只接收经过 ``data_model`` 校验的完整文档；具体模块仍可通过钩子维护不可变
身份、来源和删除限制，``SubjectMemoryRepository`` 则承担所有者隔离、版本控制、逻辑
删除、草稿 revision 与审计。这样新增记忆时无需重写存储编排，也不会向调用方暴露
“任意修改 JSON 字段”的危险通用协议。
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import Iterable
from datetime import datetime
from typing import Any, Generic, TypeVar

from pydantic import BaseModel, ConfigDict, Field, model_validator

from business_platform.subject_memory.models import (
    DeletedSubjectMemoryDocument,
    MemoryDocumentStatus,
    MemoryUpdateSource,
    SubjectMemoryDocument,
    SubjectMemoryDraft,
    SubjectMemoryDraftOperation,
    SubjectMemoryDraftRevision,
    SubjectMemoryDraftStatus,
)
from business_platform.subject_memory.repository import (
    MemoryConflictError,
    SubjectMemoryRepository,
)

MemoryModelT = TypeVar("MemoryModelT", bound=BaseModel)


def _pointer_token(value: str) -> str:
    """把一个对象键编码为 JSON Pointer token，仅供 Repository 内部审计 Patch 使用。"""

    return value.replace("~", "~0").replace("/", "~1")


def _changed_document_paths(
    current: Any,
    proposed: Any,
    *,
    path: str = "",
) -> tuple[str, ...]:
    """递归计算完整旧/新文档之间稳定、可读的变化路径。

    字典会继续比较子键；列表按整体字段处理，因为列表下标并不是稳定业务身份。调用方
    从不提交这些路径，它们只用于领域钩子维护字段证据和审计说明。
    """

    if current == proposed:
        return ()
    if isinstance(current, dict) and isinstance(proposed, dict):
        if current.keys() != proposed.keys():
            return (path or "",)
        changed: list[str] = []
        for key in sorted(current):
            child_path = f"{path}/{_pointer_token(key)}"
            changed.extend(
                _changed_document_paths(
                    current[key],
                    proposed[key],
                    path=child_path,
                )
            )
        return tuple(changed)
    return (path or "",)


def _document_update_patch(
    current: dict[str, Any],
    proposed: dict[str, Any],
) -> dict[str, Any]:
    """根据完整文档在内部生成 Repository Patch，绝不接收调用方字段操作。

    Pydantic 文档通常拥有稳定的顶层字段集合，此时只替换真正变化的顶层值，revision
    不必重复整份文档。若某个允许 extra 的 Model 改变了顶层键集合，则安全退回根替换；
    这仍然是由完整旧/新文档自动推导的内部表示，不会重新公开 Patch API。
    """

    if current.keys() != proposed.keys():
        return {"": proposed}
    return {
        f"/{_pointer_token(key)}": proposed[key]
        for key in sorted(current)
        if current[key] != proposed[key]
    }


class MemoryModuleNotRegisteredError(KeyError):
    """表示调用方请求了未关联到当前服务的 ``memory_type``。

    该异常与“模块已关联但客户尚无数据”有意保持不同：前者是启动装配能力缺失，
    后者会由 ``SubjectMemoryModuleSnapshot.available`` 表示。HTTP Route 和 Agent Tool
    可以据此返回清晰的“模块不可用”错误，而不会把装配问题伪装成普通的客户记录不存在。
    """

    def __init__(self, memory_type: str) -> None:
        self.memory_type = memory_type
        super().__init__(f"subject memory module is not registered: {memory_type}")


class SubjectMemoryModuleSnapshot(BaseModel):
    """一个 ``SubjectMemoryModule`` 针对单个业务主体生成的不可变任务输入。

    ``available`` 为 ``False`` 时仍保留 ``memory_type`` 和 ``description``，使 LLM 能够
    区分“服务没有关联此模块”和“模块已关联但当前客户还没有资料”。若没有这个显式
    状态，直接省略空模块会让模型误以为应用完全不支持该类资料，也无法在报告中准确
    说明资料边界。

    快照只包含业务数据和乐观锁版本，不包含 ``owner_id``、Repository 实例或写入方法。
    公共 ``TaskMemoryCoordinator`` 会把全部模块快照放入根
    ``TaskInstance.memory_context``；WorkflowAgent 是否可见由自己的定义开关控制，
    Handler 也只能读取执行时深拷贝，不能借此绕过领域模块修改正式记忆。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    memory_type: str = Field(min_length=1)
    description: str = Field(min_length=1)
    available: bool
    version: int | None = Field(default=None, ge=1)
    data: dict[str, Any] | None = None

    @model_validator(mode="after")
    def validate_availability_payload(self) -> SubjectMemoryModuleSnapshot:
        """保证 ``available``、``version`` 和 ``data`` 表达同一个一致状态。"""

        if self.available:
            if self.version is None or self.data is None:
                raise ValueError(
                    "available memory module snapshot requires version and data"
                )
        elif self.version is not None or self.data is not None:
            raise ValueError(
                "unavailable memory module snapshot must not contain version or data"
            )
        return self


class TypedSubjectMemoryDocument(BaseModel, Generic[MemoryModelT]):
    """由模块读取并通过领域 Schema 校验后的完整活动文档。

    Repository 的 ``SubjectMemoryDocument.data`` 必须保持 schema-neutral，才能为各种
    业务记忆共用；垂直服务真正需要的却是 ``CustomerProfile`` 等类型化对象。本模型
    正好连接这两层：保留 scope、版本和时间，同时把 ``data`` 恢复为具体 Pydantic
    Model。若没有该结果，所有调用方都要重复 ``model_validate``，并很容易漏掉 scope
    或不可变身份校验。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    owner_id: str = Field(min_length=1)
    subject_id: str = Field(min_length=1)
    memory_type: str = Field(min_length=1)
    version: int = Field(ge=1)
    data: MemoryModelT
    created_at: datetime
    updated_at: datetime


class TypedSubjectMemoryDraft(BaseModel, Generic[MemoryModelT]):
    """通过具体领域 Schema 校验后的主体记忆草稿。

    Repository 必须保持通用，所以 ``SubjectMemoryDraft.data`` 是 JSON 对象；服务与
    Workflow 不能直接使用这份无类型数据。本模型把它恢复成 ``CustomerProfile`` 等
    领域对象，同时保留 Draft scope、revision、基线版本和生命周期，避免每个业务模块
    重复编写类型恢复与身份复核代码。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1)
    owner_id: str = Field(min_length=1)
    subject_id: str = Field(min_length=1)
    memory_type: str = Field(min_length=1)
    draft_scope_id: str = Field(min_length=1)
    operation: SubjectMemoryDraftOperation
    status: SubjectMemoryDraftStatus
    revision: int = Field(ge=1)
    base_document_version: int | None = Field(default=None, ge=1)
    data: MemoryModelT
    source: MemoryUpdateSource
    reason: str = ""
    thread_id: str | None = None
    task_id: str | None = None
    created_at: datetime
    updated_at: datetime
    resolved_at: datetime | None = None
    committed_document_version: int | None = Field(default=None, ge=1)


class SubjectMemoryModule(ABC, Generic[MemoryModelT]):
    """一种可被 ``SubjectMemoryCatalog`` 装配和快照化的主体记忆能力。

    具体模块必须声明稳定的 ``memory_type``、面向 LLM 的 ``description`` 和可信服务端
    ``data_model``。基类统一从 Repository 读取活动文档，复核 owner/subject/type，恢复
    Pydantic 对象并生成任务快照。

    该类有意只暴露读取能力。某些记忆来自外部权威系统，只允许同步读取，不应因为加入
    Catalog 就自动获得写入入口；需要文档级写入的模块应继承
    ``MutableSubjectMemoryModule``。如果没有这种分工，只读资料也可能被误接到通用更新
    流程中，服务的信任边界会变得含糊。
    """

    def __init__(self, repository: SubjectMemoryRepository) -> None:
        """绑定统一 Repository；具体模块无需再重复保存和读取仓储实例。"""

        if not isinstance(repository, SubjectMemoryRepository):
            raise TypeError("repository must be a SubjectMemoryRepository")
        self._repository = repository

    @property
    @abstractmethod
    def memory_type(self) -> str:
        """返回该模块唯一且稳定的记忆类型。"""

        ...

    @property
    @abstractmethod
    def description(self) -> str:
        """返回随每份快照暴露给 LLM 的业务用途和资料边界说明。"""

        ...

    @property
    @abstractmethod
    def data_model(self) -> type[MemoryModelT]:
        """返回校验 Repository 文档完整数据的 Pydantic Model。"""

        ...

    def _validate_document_identity(
        self,
        *,
        owner_id: str,
        subject_id: str,
        document: MemoryModelT,
    ) -> None:
        """校验文档内部身份与 Repository scope 的关系。

        默认实现不增加规则，因为不是每种文档都把 ``subject_id`` 重复存进数据正文。
        例如客户档案模块会覆写它并保证 ``CustomerProfile.customer_id == subject_id``。
        该钩子会用于读取、创建、更新和 Draft 提交，避免只在某一个入口校验身份。
        """

    def _typed_document(
        self, raw: SubjectMemoryDocument
    ) -> TypedSubjectMemoryDocument[MemoryModelT]:
        """复核原始快照的 scope 和状态，再恢复为领域类型。"""

        if raw.memory_type != self.memory_type:
            raise ValueError(
                "memory repository returned a document with unexpected memory_type: "
                f"{raw.memory_type} != {self.memory_type}"
            )
        if raw.status is not MemoryDocumentStatus.ACTIVE:
            raise ValueError("memory repository returned a deleted document as active")
        data = self.data_model.model_validate(raw.data)
        self._validate_document_identity(
            owner_id=raw.owner_id,
            subject_id=raw.subject_id,
            document=data,
        )
        # Pydantic 在运行时必须拿到真正的 data_model，不能只看到 TypeVar 的 BaseModel
        # 上界；否则泛型结果序列化时可能丢掉具体领域字段。
        document_result_model = TypedSubjectMemoryDocument[self.data_model]
        return document_result_model(
            owner_id=raw.owner_id,
            subject_id=raw.subject_id,
            memory_type=raw.memory_type,
            version=raw.version,
            data=data,
            created_at=raw.created_at,
            updated_at=raw.updated_at,
        )

    def _typed_draft(
        self, raw: SubjectMemoryDraft
    ) -> TypedSubjectMemoryDraft[MemoryModelT]:
        """复核草稿 scope、Schema 和正文身份，再恢复为领域类型。"""

        if raw.memory_type != self.memory_type:
            raise ValueError(
                "memory repository returned a draft with unexpected memory_type: "
                f"{raw.memory_type} != {self.memory_type}"
            )
        data = self.data_model.model_validate(raw.data)
        self._validate_document_identity(
            owner_id=raw.owner_id,
            subject_id=raw.subject_id,
            document=data,
        )
        draft_result_model = TypedSubjectMemoryDraft[self.data_model]
        return draft_result_model(
            id=raw.id,
            owner_id=raw.owner_id,
            subject_id=raw.subject_id,
            memory_type=raw.memory_type,
            draft_scope_id=raw.draft_scope_id,
            operation=raw.operation,
            status=raw.status,
            revision=raw.revision,
            base_document_version=raw.base_document_version,
            data=data,
            source=raw.source,
            reason=raw.reason,
            thread_id=raw.thread_id,
            task_id=raw.task_id,
            created_at=raw.created_at,
            updated_at=raw.updated_at,
            resolved_at=raw.resolved_at,
            committed_document_version=raw.committed_document_version,
        )

    async def read_document(
        self, *, owner_id: str, subject_id: str
    ) -> TypedSubjectMemoryDocument[MemoryModelT] | None:
        """读取当前活动文档，并统一完成 scope、状态、Schema 与身份校验。"""

        raw = await self._repository.get(
            owner_id=owner_id,
            subject_id=subject_id,
            memory_type=self.memory_type,
        )
        if raw is None:
            return None
        if raw.owner_id != owner_id or raw.subject_id != subject_id:
            raise ValueError(
                "memory repository returned a document outside its requested scope"
            )
        return self._typed_document(raw)

    async def snapshot(
        self, *, owner_id: str, subject_id: str
    ) -> SubjectMemoryModuleSnapshot:
        """读取并校验当前文档，生成可以安全写入任务输入的模块快照。

        scope 复核不是多余检查。未来模块可能组合缓存、远程 Adapter 或自定义
        Repository；若它错误返回其他 owner、subject 或 ``memory_type`` 的文档，
        ``snapshot`` 必须在数据进入 ``WorkflowAgent`` 前拒绝它。
        """

        document = await self.read_document(owner_id=owner_id, subject_id=subject_id)
        if document is None:
            return SubjectMemoryModuleSnapshot(
                memory_type=self.memory_type,
                description=self.description,
                available=False,
            )
        # ``read_document`` 已恢复具体 Pydantic 类型。以 JSON 模式导出可以保证日期、
        # Decimal 和 Enum 等值在进入 ``TaskInstance.memory_context`` 前稳定序列化。
        normalized_data = document.data.model_dump(mode="json")
        return SubjectMemoryModuleSnapshot(
            memory_type=self.memory_type,
            description=self.description,
            available=True,
            version=document.version,
            data=normalized_data,
        )


class MutableSubjectMemoryModule(SubjectMemoryModule[MemoryModelT], ABC):
    """为可写记忆统一实现安全的文档级 CRUD 和 Draft 生命周期。

    调用方只能提交完整 Pydantic 文档，不能通过本类直接发起字段级 ADD、REPLACE 或
    REMOVE。基类会执行完整 Schema、身份钩子、乐观锁和来源分流；Repository 再负责
    原子持久化、revision 与逻辑删除。具体模块通常只需声明 Schema 并覆写少量领域钩子，
    就能获得一致的创建、读取、整文档更新和删除能力。

    如果没有该类，每个领域模块都要重复处理 ``MODEL_INFERENCE`` 草稿、根据完整旧/新文档
    生成内部审计差异、恢复 Pydantic 对象并注入 Draft validator。复制出来的实现
    很容易漏掉其中一个安全步骤，导致不同记忆类型拥有不同的并发或审核语义。
    """

    def _validate_create_document(
        self,
        *,
        owner_id: str,
        subject_id: str,
        document: MemoryModelT,
        source: MemoryUpdateSource,
    ) -> None:
        """供领域模块增加创建规则；公共默认实现没有额外限制。"""

    def _prepare_create_document(
        self,
        *,
        owner_id: str,
        subject_id: str,
        document: MemoryModelT,
        source: MemoryUpdateSource,
        reason: str,
    ) -> MemoryModelT:
        """允许领域模块在创建前补充由系统维护的完整文档字段。"""

        del owner_id, subject_id, source, reason
        return document

    def _validate_update_document(
        self,
        *,
        current: TypedSubjectMemoryDocument[MemoryModelT],
        document: MemoryModelT,
        source: MemoryUpdateSource,
    ) -> None:
        """供领域模块校验整文档更新；公共默认实现没有额外限制。"""

    def _prepare_update_document(
        self,
        *,
        current: TypedSubjectMemoryDocument[MemoryModelT],
        document: MemoryModelT,
        source: MemoryUpdateSource,
        reason: str,
        changed_paths: tuple[str, ...],
    ) -> MemoryModelT:
        """允许领域模块根据完整文档差异补充由系统维护的字段。

        默认实现原样返回文档。客户档案模块会在这里维护 ``field_evidence``；调用方仍只
        提交完整业务文档，不能提供 Repository Patch。返回值稍后会再次经过 ``data_model``
        和身份校验，因此钩子也不能保存另一种未受检结构。
        """

        del current, source, reason, changed_paths
        return document

    def _validate_delete_document(
        self,
        *,
        current: TypedSubjectMemoryDocument[MemoryModelT],
        source: MemoryUpdateSource,
    ) -> None:
        """供领域模块禁止特定来源或状态删除；公共默认实现没有额外限制。"""

    def _validate_draft_document(
        self,
        owner_id: str,
        subject_id: str,
        memory_type: str,
        data: dict[str, Any],
    ) -> None:
        """在 Draft 真正提交前重新执行 Schema、类型和身份校验。

        Draft 可能经过多轮修改并等待很久才提交。把 validator 统一放在公共基类中，
        可以确保等待期间 Schema 或领域身份规则变化时，旧草稿不会绕过最新边界。
        """

        if memory_type != self.memory_type:
            raise ValueError("draft memory_type does not match memory module")
        document = self.data_model.model_validate(data)
        self._validate_document_identity(
            owner_id=owner_id,
            subject_id=subject_id,
            document=document,
        )

    async def create_document(
        self,
        *,
        owner_id: str,
        subject_id: str,
        document: MemoryModelT | dict[str, Any],
        source: MemoryUpdateSource,
        reason: str = "initial document",
        thread_id: str | None = None,
        task_id: str | None = None,
    ) -> TypedSubjectMemoryDocument[MemoryModelT]:
        """创建一份完整文档；同一 scope 已存在或已逻辑删除时都不会静默覆盖。"""

        submitted = self.data_model.model_validate(document)
        prepared = self._prepare_create_document(
            owner_id=owner_id,
            subject_id=subject_id,
            document=submitted,
            source=source,
            reason=reason,
        )
        validated = self.data_model.model_validate(prepared)
        self._validate_document_identity(
            owner_id=owner_id,
            subject_id=subject_id,
            document=validated,
        )
        self._validate_create_document(
            owner_id=owner_id,
            subject_id=subject_id,
            document=validated,
            source=source,
        )
        raw = await self._repository.create(
            owner_id=owner_id,
            subject_id=subject_id,
            memory_type=self.memory_type,
            data=validated.model_dump(mode="json"),
            source=source,
            reason=reason,
            thread_id=thread_id,
            task_id=task_id,
        )
        return self._typed_document(raw)

    async def update_document(
        self,
        *,
        owner_id: str,
        subject_id: str,
        expected_version: int,
        document: MemoryModelT | dict[str, Any],
        source: MemoryUpdateSource,
        reason: str = "",
        thread_id: str | None = None,
        task_id: str | None = None,
    ) -> TypedSubjectMemoryDocument[MemoryModelT]:
        """以完整新文档直接更新当前正式版本。

        ``expected_version`` 是调用方读取旧文档时拿到的版本。即使传入的是完整文档，
        Repository 仍会做 CAS，避免另一个请求已经更新后被整份覆盖。未经确认的
        ``MODEL_INFERENCE`` 必须使用本类的 Draft API，不能再通过返回类型暗中分流成
        旧的一次性 Candidate。
        """

        current = await self.read_document(owner_id=owner_id, subject_id=subject_id)
        if current is None:
            raise KeyError(f"subject memory document not found: {subject_id}")
        if current.version != expected_version:
            raise MemoryConflictError("subject memory version changed")
        submitted = self.data_model.model_validate(document)
        self._validate_document_identity(
            owner_id=current.owner_id,
            subject_id=current.subject_id,
            document=submitted,
        )
        current_json = current.data.model_dump(mode="json")
        submitted_json = submitted.model_dump(mode="json")
        changed_paths = _changed_document_paths(current_json, submitted_json)
        if not changed_paths:
            raise ValueError("complete document update does not contain any changes")
        prepared = self._prepare_update_document(
            current=current,
            document=submitted,
            source=source,
            reason=reason,
            changed_paths=changed_paths,
        )
        validated = self.data_model.model_validate(prepared)
        self._validate_document_identity(
            owner_id=current.owner_id,
            subject_id=current.subject_id,
            document=validated,
        )
        self._validate_update_document(
            current=current,
            document=validated,
            source=source,
        )
        normalized_document = validated.model_dump(mode="json")
        if normalized_document == current_json:
            # 领域钩子可以规范化或撤销某些提交值。规范化后若与当前文档完全相同，就不应
            # 生成空草稿或只增加版本号的 revision；调用方应把它当作无实际变化。
            raise ValueError("complete document update does not contain any changes")
        repository_patch = _document_update_patch(current_json, normalized_document)

        raw = await self._repository.apply_patch(
            owner_id=current.owner_id,
            subject_id=current.subject_id,
            memory_type=self.memory_type,
            expected_version=expected_version,
            patch=repository_patch,
            source=source,
            reason=reason,
            thread_id=thread_id,
            task_id=task_id,
        )
        return self._typed_document(raw)

    async def delete_document(
        self,
        *,
        owner_id: str,
        subject_id: str,
        expected_version: int,
        source: MemoryUpdateSource,
        reason: str = "",
        thread_id: str | None = None,
        task_id: str | None = None,
    ) -> DeletedSubjectMemoryDocument:
        """按版本逻辑删除整份文档，并保留最后快照与 revision 审计。"""

        current = await self.read_document(owner_id=owner_id, subject_id=subject_id)
        if current is None:
            raise KeyError(f"subject memory document not found: {subject_id}")
        if current.version != expected_version:
            raise MemoryConflictError("subject memory version changed")
        self._validate_delete_document(current=current, source=source)
        return await self._repository.delete(
            owner_id=owner_id,
            subject_id=subject_id,
            memory_type=self.memory_type,
            expected_version=expected_version,
            source=source,
            reason=reason,
            thread_id=thread_id,
            task_id=task_id,
        )

    async def create_document_draft(
        self,
        *,
        owner_id: str,
        subject_id: str,
        draft_scope_id: str,
        document: MemoryModelT | dict[str, Any],
        source: MemoryUpdateSource,
        reason: str = "",
        thread_id: str | None = None,
        task_id: str | None = None,
    ) -> TypedSubjectMemoryDraft[MemoryModelT]:
        """创建尚未影响正式文档的 CREATE Draft。

        领域准备钩子在草稿落盘前执行，使系统维护字段也进入稳定 revision。正式文档
        是否仍不存在会由 Repository 在同一原子边界复核；本方法不会调用
        ``create_document``，因此模型生成内容不会在用户确认前写入权威资料。
        """

        submitted = self.data_model.model_validate(document)
        prepared = self._prepare_create_document(
            owner_id=owner_id,
            subject_id=subject_id,
            document=submitted,
            source=source,
            reason=reason,
        )
        validated = self.data_model.model_validate(prepared)
        self._validate_document_identity(
            owner_id=owner_id, subject_id=subject_id, document=validated
        )
        self._validate_create_document(
            owner_id=owner_id,
            subject_id=subject_id,
            document=validated,
            source=source,
        )
        raw = await self._repository.create_draft(
            owner_id=owner_id,
            subject_id=subject_id,
            memory_type=self.memory_type,
            draft_scope_id=draft_scope_id,
            operation=SubjectMemoryDraftOperation.CREATE,
            base_document_version=None,
            data=validated.model_dump(mode="json"),
            source=source,
            reason=reason,
            thread_id=thread_id,
            task_id=task_id,
        )
        return self._typed_draft(raw)

    async def create_update_draft_from_document(
        self,
        *,
        owner_id: str,
        subject_id: str,
        draft_scope_id: str,
        source: MemoryUpdateSource,
        reason: str = "",
        thread_id: str | None = None,
        task_id: str | None = None,
    ) -> TypedSubjectMemoryDraft[MemoryModelT]:
        """把当前正式文档复制为 UPDATE Draft，并固定其正式版本基线。"""

        current = await self.read_document(owner_id=owner_id, subject_id=subject_id)
        if current is None:
            raise KeyError(f"subject memory document not found: {subject_id}")
        raw = await self._repository.create_draft(
            owner_id=owner_id,
            subject_id=subject_id,
            memory_type=self.memory_type,
            draft_scope_id=draft_scope_id,
            operation=SubjectMemoryDraftOperation.UPDATE,
            base_document_version=current.version,
            data=current.data.model_dump(mode="json"),
            source=source,
            reason=reason,
            thread_id=thread_id,
            task_id=task_id,
        )
        return self._typed_draft(raw)

    async def read_active_document_draft(
        self,
        *,
        owner_id: str,
        subject_id: str,
        draft_scope_id: str,
    ) -> TypedSubjectMemoryDraft[MemoryModelT] | None:
        """读取精确工作区的活动草稿；终态草稿不会被重新使用。"""

        raw = await self._repository.get_active_draft(
            owner_id=owner_id,
            subject_id=subject_id,
            memory_type=self.memory_type,
            draft_scope_id=draft_scope_id,
        )
        return None if raw is None else self._typed_draft(raw)

    async def read_document_draft(
        self,
        draft_id: str,
        *,
        owner_id: str,
        subject_id: str,
    ) -> TypedSubjectMemoryDraft[MemoryModelT] | None:
        """按完整 scope 读取任意状态草稿，主要用于审计和精确提交前检查。"""

        raw = await self._repository.get_draft(
            draft_id,
            owner_id=owner_id,
            subject_id=subject_id,
            memory_type=self.memory_type,
        )
        return None if raw is None else self._typed_draft(raw)

    async def replace_document_draft(
        self,
        draft_id: str,
        *,
        owner_id: str,
        subject_id: str,
        expected_revision: int,
        document: MemoryModelT | dict[str, Any],
        source: MemoryUpdateSource,
        reason: str = "",
        thread_id: str | None = None,
        task_id: str | None = None,
    ) -> TypedSubjectMemoryDraft[MemoryModelT]:
        """整文档修订活动草稿，并让旧 revision 保持不可变。"""

        current_draft = await self.read_document_draft(
            draft_id,
            owner_id=owner_id,
            subject_id=subject_id,
        )
        if (
            current_draft is None
            or current_draft.status is not SubjectMemoryDraftStatus.ACTIVE
        ):
            raise KeyError("active subject memory draft not found")
        if current_draft.revision != expected_revision:
            raise MemoryConflictError("subject memory draft revision changed")
        submitted = self.data_model.model_validate(document)
        current_json = current_draft.data.model_dump(mode="json")
        submitted_json = submitted.model_dump(mode="json")
        changed_paths = _changed_document_paths(current_json, submitted_json)
        if not changed_paths:
            raise ValueError("draft replacement does not contain any changes")

        # UPDATE Draft 沿用正式文档的领域更新钩子；CREATE Draft 没有正式版本，但仍需
        # 保持系统维护字段不可由模型直接篡改，因此构造只读的类型化基线供同一钩子使用。
        baseline = TypedSubjectMemoryDocument[self.data_model](
            owner_id=owner_id,
            subject_id=subject_id,
            memory_type=self.memory_type,
            version=current_draft.base_document_version or 1,
            data=current_draft.data,
            created_at=current_draft.created_at,
            updated_at=current_draft.updated_at,
        )
        prepared = self._prepare_update_document(
            current=baseline,
            document=submitted,
            source=source,
            reason=reason,
            changed_paths=changed_paths,
        )
        validated = self.data_model.model_validate(prepared)
        self._validate_document_identity(
            owner_id=owner_id, subject_id=subject_id, document=validated
        )
        self._validate_update_document(
            current=baseline,
            document=validated,
            source=source,
        )
        raw = await self._repository.replace_draft(
            draft_id,
            owner_id=owner_id,
            subject_id=subject_id,
            memory_type=self.memory_type,
            expected_revision=expected_revision,
            data=validated.model_dump(mode="json"),
            source=source,
            reason=reason,
            thread_id=thread_id,
            task_id=task_id,
        )
        return self._typed_draft(raw)

    async def commit_document_draft(
        self,
        draft_id: str,
        *,
        owner_id: str,
        subject_id: str,
        expected_revision: int,
    ) -> TypedSubjectMemoryDocument[MemoryModelT]:
        """提交精确 Draft revision；CREATE/UPDATE 并发规则由 Repository 原子执行。"""

        raw = await self._repository.commit_draft(
            draft_id,
            owner_id=owner_id,
            subject_id=subject_id,
            memory_type=self.memory_type,
            expected_revision=expected_revision,
            validator=self._validate_draft_document,
        )
        return self._typed_document(raw)

    async def discard_document_draft(
        self,
        draft_id: str,
        *,
        owner_id: str,
        subject_id: str,
        expected_revision: int,
    ) -> TypedSubjectMemoryDraft[MemoryModelT]:
        """放弃精确 Draft revision，不修改正式文档。"""

        raw = await self._repository.discard_draft(
            draft_id,
            owner_id=owner_id,
            subject_id=subject_id,
            memory_type=self.memory_type,
            expected_revision=expected_revision,
        )
        return self._typed_draft(raw)

    async def list_document_draft_revisions(
        self,
        draft_id: str,
        *,
        owner_id: str,
        subject_id: str,
        after_revision: int = 0,
        limit: int = 100,
    ) -> list[SubjectMemoryDraftRevision]:
        """读取草稿的完整 revision 历史；不改变草稿或正式文档。"""

        return await self._repository.list_draft_revisions(
            draft_id,
            owner_id=owner_id,
            subject_id=subject_id,
            memory_type=self.memory_type,
            after_revision=after_revision,
            limit=limit,
        )


class SubjectMemoryCatalog:
    """应用服务启动时冻结的主体记忆模块目录。

    调用方通过构造参数传入零个、一个或任意多个 ``SubjectMemoryModule``。目录在
    ``__init__`` 完成后不再暴露 register/remove 方法，因此同一个垂直应用服务生命
    周期内，LLM 可见的模块集合不会随并发请求变化。要增加或减少模块，只需在下一次
    服务启动时改变装配列表。``InsuranceService`` 是当前第一个调用方，但本目录本身
    不包含保险类型、客户档案字段或保障检视规则，其它垂直领域可以复用同一装配边界。

    ``snapshot_all`` 并行读取所有模块，并保留注册顺序构造返回字典。模块自己的
    ``read_document`` 负责访问 Repository，``SubjectMemoryCatalog`` 负责聚合，公共
    ``TaskMemoryCoordinator`` 负责把聚合结果放进根任务快照。没有该目录与协调组件，
    上述循环只能散落在每个业务方法中，新增模块时极易漏改 start、advance 或其它入口。
    """

    def __init__(self, modules: Iterable[SubjectMemoryModule] = ()) -> None:
        registered: dict[str, SubjectMemoryModule] = {}
        for module in modules:
            if not isinstance(module, SubjectMemoryModule):
                raise TypeError("memory catalog entries must be SubjectMemoryModule")
            memory_type = module.memory_type
            description = module.description
            if not memory_type or memory_type != memory_type.strip():
                raise ValueError(
                    "memory module type must be a non-empty trimmed string"
                )
            if not description or description != description.strip():
                raise ValueError(
                    f"memory module description must be non-empty and trimmed: "
                    f"{memory_type}"
                )
            data_model = module.data_model
            if not isinstance(data_model, type) or not issubclass(
                data_model, BaseModel
            ):
                raise TypeError(
                    f"memory module data_model must be a BaseModel type: {memory_type}"
                )
            if memory_type in registered:
                raise ValueError(f"duplicate subject memory module type: {memory_type}")
            registered[memory_type] = module
        self._modules = registered

    @property
    def memory_types(self) -> tuple[str, ...]:
        """按启动装配顺序返回全部已关联的 ``memory_type``。"""

        return tuple(self._modules)

    def __len__(self) -> int:
        """返回已关联模块数量；空目录是合法状态。"""

        return len(self._modules)

    def get(self, memory_type: str) -> SubjectMemoryModule | None:
        """读取一个已关联模块；未关联时返回 ``None``。"""

        return self._modules.get(memory_type)

    def require(self, memory_type: str) -> SubjectMemoryModule:
        """读取一个必需模块，未关联时抛出可由宿主明确呈现的领域异常。"""

        module = self.get(memory_type)
        if module is None:
            raise MemoryModuleNotRegisteredError(memory_type)
        return module

    async def snapshot_all(
        self, *, owner_id: str, subject_id: str
    ) -> dict[str, SubjectMemoryModuleSnapshot]:
        """并行读取当前目录全部模块，为一个业务主体生成完整 LLM 输入。

        空目录直接返回空字典；已注册但无客户数据的模块仍产生 ``available=False`` 的
        快照。``asyncio.gather`` 保持输入顺序，因此最终字典顺序与启动装配顺序一致，
        有利于审计和稳定 Prompt，同时避免多个远程模块被不必要地串行读取。
        """

        modules = tuple(self._modules.values())
        if not modules:
            return {}
        snapshots = await asyncio.gather(
            *(
                module.snapshot(owner_id=owner_id, subject_id=subject_id)
                for module in modules
            )
        )
        result: dict[str, SubjectMemoryModuleSnapshot] = {}
        for module, snapshot in zip(modules, snapshots, strict=True):
            # ``SubjectMemoryModule.snapshot`` 已提供标准实现，但 Python 子类仍可覆写它。
            # Catalog 必须再次确认返回快照没有冒充其它 ``memory_type``；否则一个错误
            # 模块可以覆盖同批另一模块的字典键，使 Workflow 看到的资料来源与启动装配
            # 不一致。该检查只核对声明身份，不提供任何通用写入或跨模块访问能力。
            if snapshot.memory_type != module.memory_type:
                raise ValueError(
                    "memory module snapshot type does not match registered module: "
                    f"{module.memory_type} != {snapshot.memory_type}"
                )
            result[module.memory_type] = snapshot
        return result
