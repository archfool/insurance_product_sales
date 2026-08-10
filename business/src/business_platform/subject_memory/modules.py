"""定义可在应用启动期装配的主体记忆模块、文档级 CRUD 与只读快照目录。

``SubjectMemoryRepository`` 解决的是“如何安全地保存许多版本化文档”，但它并不知道
每种 ``memory_type`` 的业务含义、Pydantic Schema 或供 LLM 阅读的说明。若只有
Repository 而没有本模块，应用服务仍然只能像旧的客户档案代码一样手工写死某一种
记忆，新增记忆时就必须反复修改服务构造函数和工作流装配逻辑。

本模块用三个层次补齐这条能力链：

* ``SubjectMemoryModule`` 封装一种记忆的类型、说明、Schema 与类型化读取方法；
* ``MutableSubjectMemoryModule`` 在只读能力之上统一提供文档级创建、更新和删除；
* ``SubjectMemoryModuleSnapshot`` 把某个客户在任务启动时的记忆固化为可序列化快照；
* ``SubjectMemoryCatalog`` 收集启动时关联的任意多个模块，并为工作流一次性读取全部
  快照。

``SubjectMemoryCatalog`` 只负责启动期装配和读取，不提供运行时注册或写入入口。公共
可写基类只接收经过 ``data_model`` 校验的完整文档；具体模块仍可通过钩子维护不可变
身份、来源和删除限制，``SubjectMemoryRepository`` 则承担所有者隔离、版本控制、逻辑
删除与审计。这样新增记忆时无需重写存储编排，也不会向调用方暴露“任意修改 JSON 字段”
的危险通用协议。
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
    SubjectMemoryCandidate,
    SubjectMemoryDocument,
)
from business_platform.subject_memory.repository import (
    MemoryConflictError,
    SubjectMemoryRepository,
    apply_json_pointer_patch,
)

MemoryModelT = TypeVar("MemoryModelT", bound=BaseModel)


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


class SubjectMemoryUpdateResult(BaseModel, Generic[MemoryModelT]):
    """统一表达“直接提交成功”或“等待 Candidate 审核”两种更新结果。

    明确事实和权威接口更新会返回 ``document``；模型推断更新只返回 ``candidate``。
    使用带约束的命名字段比裸二元组更不容易被调用方写反，也能让新记忆模块直接复用
    Candidate 策略，而不必再定义一套领域专属返回协议。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    document: TypedSubjectMemoryDocument[MemoryModelT] | None = None
    candidate: SubjectMemoryCandidate | None = None

    @model_validator(mode="after")
    def validate_exact_result(self) -> SubjectMemoryUpdateResult[MemoryModelT]:
        """一次更新必须且只能产生一种结果。"""

        if (self.document is None) == (self.candidate is None):
            raise ValueError(
                "memory update result requires exactly one document or candidate"
            )
        return self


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
        该钩子会用于读取、创建、更新和 Candidate 接受，避免只在某一个入口校验身份。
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
    """为可写记忆统一实现安全的文档级 CRUD 和 Candidate 审核。

    调用方只能提交完整 Pydantic 文档，不能通过本类直接发起字段级 ADD、REPLACE 或
    REMOVE。基类会执行完整 Schema、身份钩子、乐观锁和来源分流；Repository 再负责
    原子持久化、revision 与逻辑删除。具体模块通常只需声明 Schema 并覆写少量领域钩子，
    就能获得一致的创建、读取、整文档更新和删除能力。

    如果没有该类，每个领域模块都要重复判断 ``MODEL_INFERENCE``、构造根替换 Patch、
    恢复 Pydantic 对象并注入 Candidate validator。复制出来的实现很容易漏掉其中一个
    安全步骤，导致不同记忆类型拥有不同的并发或审核语义。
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

    def _validate_update_document(
        self,
        *,
        current: TypedSubjectMemoryDocument[MemoryModelT],
        document: MemoryModelT,
        source: MemoryUpdateSource,
    ) -> None:
        """供领域模块校验整文档更新；公共默认实现没有额外限制。"""

    def _validate_delete_document(
        self,
        *,
        current: TypedSubjectMemoryDocument[MemoryModelT],
        source: MemoryUpdateSource,
    ) -> None:
        """供领域模块禁止特定来源或状态删除；公共默认实现没有额外限制。"""

    def _validate_candidate_document(
        self,
        owner_id: str,
        subject_id: str,
        memory_type: str,
        data: dict[str, Any],
    ) -> None:
        """在 Candidate 真正提交前重新执行 Schema、类型和身份校验。

        Candidate 可能等待很久才被接受。把 validator 统一放在公共基类中，可以确保
        等待期间 Schema 或领域身份规则发生变化时，旧候选不会绕过最新边界。
        """

        if memory_type != self.memory_type:
            raise ValueError("candidate memory_type does not match memory module")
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

        validated = self.data_model.model_validate(document)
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
    ) -> SubjectMemoryUpdateResult[MemoryModelT]:
        """以完整新文档更新当前版本，或把模型推断暂存为 Candidate。

        ``expected_version`` 是调用方读取旧文档时拿到的版本。即使传入的是完整文档，
        Repository 仍会做 CAS，避免另一个请求已经更新后被整份覆盖。
        """

        current = await self.read_document(owner_id=owner_id, subject_id=subject_id)
        if current is None:
            raise KeyError(f"subject memory document not found: {subject_id}")
        validated = self.data_model.model_validate(document)
        # 根路径替换只是 Repository 内部的默认持久化表示。模块调用方只看到完整文档
        # API，不会因此获得任意 JSON Pointer 字段写入能力。
        root_replacement = {"": validated.model_dump(mode="json")}
        return await self._persist_validated_update(
            current=current,
            expected_version=expected_version,
            document=validated,
            source=source,
            reason=reason,
            thread_id=thread_id,
            task_id=task_id,
            repository_patch=root_replacement,
        )

    async def _persist_validated_update(
        self,
        *,
        current: TypedSubjectMemoryDocument[MemoryModelT],
        expected_version: int,
        document: MemoryModelT,
        source: MemoryUpdateSource,
        reason: str,
        thread_id: str | None,
        task_id: str | None,
        repository_patch: dict[str, Any],
    ) -> SubjectMemoryUpdateResult[MemoryModelT]:
        """提交已校验的完整文档，并允许领域适配层保留原有审计 Patch。

        这是受保护的扩展点，不是字段级公共 CRUD。当前客户档案旧接口仍接收用户点名
        字段的 Patch；如果强制改成根替换，HTTP/Tool 返回的 Candidate 和 revision 会
        突然包含整份档案。领域适配层可把原 Patch 传到这里，但基类会重新应用它，并
        要求结果与 ``document`` 的规范化完整 JSON 完全相同。因此调用方不能借该入口
        提交一份通过 Schema 校验的文档、却让 Repository 实际保存另一份数据。
        """

        if current.version != expected_version:
            raise MemoryConflictError("subject memory version changed")
        self._validate_document_identity(
            owner_id=current.owner_id,
            subject_id=current.subject_id,
            document=document,
        )
        self._validate_update_document(
            current=current,
            document=document,
            source=source,
        )
        patched_data = apply_json_pointer_patch(
            current.data.model_dump(mode="json"), repository_patch
        )
        normalized_patched = self.data_model.model_validate(patched_data).model_dump(
            mode="json"
        )
        normalized_document = document.model_dump(mode="json")
        if normalized_patched != normalized_document:
            raise ValueError(
                "repository patch result does not match validated complete document"
            )

        if source is MemoryUpdateSource.MODEL_INFERENCE:
            candidate = await self._repository.propose_candidate(
                owner_id=current.owner_id,
                subject_id=current.subject_id,
                memory_type=self.memory_type,
                base_version=expected_version,
                patch=repository_patch,
                source=source,
                reason=reason,
                thread_id=thread_id,
                task_id=task_id,
            )
            update_result_model = SubjectMemoryUpdateResult[self.data_model]
            return update_result_model(candidate=candidate)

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
        update_result_model = SubjectMemoryUpdateResult[self.data_model]
        return update_result_model(document=self._typed_document(raw))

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

    async def list_document_candidates(
        self,
        *,
        owner_id: str,
        subject_id: str,
        pending_only: bool = False,
        after_created_at: datetime | None = None,
        after_id: str | None = None,
        limit: int = 100,
    ) -> list[SubjectMemoryCandidate]:
        """读取该文档的 Candidate 历史；它不改变任何正式文档状态。"""

        return await self._repository.list_candidates(
            owner_id=owner_id,
            subject_id=subject_id,
            memory_type=self.memory_type,
            pending_only=pending_only,
            after_created_at=after_created_at,
            after_id=after_id,
            limit=limit,
        )

    async def accept_document_candidate(
        self, candidate_id: str, *, owner_id: str
    ) -> TypedSubjectMemoryDocument[MemoryModelT]:
        """接受一个仍有效的 Candidate，并返回类型化的新版本文档。"""

        raw = await self._repository.accept_candidate(
            candidate_id,
            owner_id=owner_id,
            validator=self._validate_candidate_document,
        )
        return self._typed_document(raw)

    async def reject_document_candidate(
        self, candidate_id: str, *, owner_id: str
    ) -> SubjectMemoryCandidate:
        """拒绝一个 Candidate，不修改正式文档和文档版本。"""

        return await self._repository.reject_candidate(candidate_id, owner_id=owner_id)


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
