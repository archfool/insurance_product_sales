"""隔离且版本化的业务主体记忆公开 API。

调用业务服务时应优先从本模块导入值对象、Repository 抽象和异常，而不是
直接耦合 SQLAlchemy Row。``SqlSubjectMemoryRepository`` 用于持久化部署，
``InMemorySubjectMemoryRepository`` 用于内存模式和测试；两者保持相同的
owner 过滤、版本冲突和草稿生命周期语义。

主体记忆以 ``(owner_id, subject_id, memory_type)`` 为逻辑 scope：同一业务主体可
保存多类独立文档，更新与逻辑删除均采用乐观锁，并将模型推断先放入可修订草稿区。
领域代码优先继承 ``SubjectMemoryModule`` 或 ``MutableSubjectMemoryModule``，由公共基类
完成类型恢复和文档级 CRUD，再通过领域钩子补充身份、来源与权限规则。
"""

from business_platform.subject_memory.modules import (
    MemoryModuleNotRegisteredError,
    MutableSubjectMemoryModule,
    SubjectMemoryCatalog,
    SubjectMemoryModule,
    SubjectMemoryModuleSnapshot,
    TypedSubjectMemoryDraft,
    TypedSubjectMemoryDocument,
)
from business_platform.subject_memory.models import (
    DeletedSubjectMemoryDocument,
    MemoryDocumentStatus,
    MemoryRevisionOperation,
    MemoryUpdateSource,
    MemoryWritePolicy,
    SubjectMemoryDocument,
    SubjectMemoryDraft,
    SubjectMemoryDraftOperation,
    SubjectMemoryDraftRevision,
    SubjectMemoryDraftStatus,
    SubjectMemoryRevision,
)
from business_platform.subject_memory.repository import (
    DEFAULT_MEMORY_PAGE_SIZE,
    MAX_MEMORY_DOCUMENT_BYTES,
    MAX_MEMORY_JSON_DEPTH,
    MAX_MEMORY_PAGE_SIZE,
    MAX_MEMORY_PATCH_BYTES,
    MAX_MEMORY_PATCH_OPERATIONS,
    MAX_MEMORY_PATCH_PATH_DEPTH,
    MAX_MEMORY_REASON_LENGTH,
    InMemorySubjectMemoryRepository,
    InvalidMemoryPatch,
    InvalidMemoryPayload,
    MemoryConflictError,
    MemoryDocumentValidator,
    SqlSubjectMemoryRepository,
    SubjectMemoryDraftRevisionRow,
    SubjectMemoryDraftRow,
    SubjectMemoryRepository,
    SubjectMemoryRevisionRow,
    SubjectMemoryRow,
    apply_json_pointer_patch,
)

__all__ = [
    "DEFAULT_MEMORY_PAGE_SIZE",
    "DeletedSubjectMemoryDocument",
    "InMemorySubjectMemoryRepository",
    "InvalidMemoryPatch",
    "InvalidMemoryPayload",
    "MAX_MEMORY_DOCUMENT_BYTES",
    "MAX_MEMORY_JSON_DEPTH",
    "MAX_MEMORY_PAGE_SIZE",
    "MAX_MEMORY_PATCH_BYTES",
    "MAX_MEMORY_PATCH_OPERATIONS",
    "MAX_MEMORY_PATCH_PATH_DEPTH",
    "MAX_MEMORY_REASON_LENGTH",
    "MemoryConflictError",
    "MemoryDocumentStatus",
    "MemoryDocumentValidator",
    "MemoryModuleNotRegisteredError",
    "MemoryUpdateSource",
    "MemoryRevisionOperation",
    "MemoryWritePolicy",
    "MutableSubjectMemoryModule",
    "SqlSubjectMemoryRepository",
    "SubjectMemoryCatalog",
    "SubjectMemoryDocument",
    "SubjectMemoryDraft",
    "SubjectMemoryDraftOperation",
    "SubjectMemoryDraftRevision",
    "SubjectMemoryDraftRevisionRow",
    "SubjectMemoryDraftRow",
    "SubjectMemoryDraftStatus",
    "SubjectMemoryModule",
    "SubjectMemoryModuleSnapshot",
    "SubjectMemoryRepository",
    "SubjectMemoryRevision",
    "SubjectMemoryRevisionRow",
    "SubjectMemoryRow",
    "TypedSubjectMemoryDraft",
    "TypedSubjectMemoryDocument",
    "apply_json_pointer_patch",
]
