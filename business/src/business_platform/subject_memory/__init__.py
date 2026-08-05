"""隔离且版本化的业务主体记忆公开 API。

调用业务服务时应优先从本模块导入值对象、Repository 抽象和异常，而不是
直接耦合 SQLAlchemy Row。``SqlSubjectMemoryRepository`` 用于持久化部署，
``InMemorySubjectMemoryRepository`` 用于内存模式和测试；两者保持相同的
owner 过滤、版本冲突和候选审核语义。

主体记忆以 ``(owner_id, subject_id, memory_type)`` 为逻辑 scope：同一业务主体可
保存多类独立文档，所有直接更新均采用乐观锁，并将模型推断先放入待确认候选区。
领域服务应在调用仓储前完成完整 Schema 校验与来源授权，再使用本模块提供的稳定
值对象向 HTTP、Agent 或后台任务暴露结果。
"""

from business_platform.subject_memory.modules import (
    MemoryModuleNotRegisteredError,
    SubjectMemoryCatalog,
    SubjectMemoryModule,
    SubjectMemoryModuleSnapshot,
)
from business_platform.subject_memory.models import (
    CandidateStatus,
    MemoryUpdateSource,
    MemoryWritePolicy,
    SubjectMemoryCandidate,
    SubjectMemoryDocument,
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
    SubjectMemoryCandidateRow,
    SubjectMemoryRepository,
    SubjectMemoryRevisionRow,
    SubjectMemoryRow,
    apply_json_pointer_patch,
)

__all__ = [
    "CandidateStatus",
    "DEFAULT_MEMORY_PAGE_SIZE",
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
    "MemoryDocumentValidator",
    "MemoryModuleNotRegisteredError",
    "MemoryUpdateSource",
    "MemoryWritePolicy",
    "SqlSubjectMemoryRepository",
    "SubjectMemoryCandidate",
    "SubjectMemoryCandidateRow",
    "SubjectMemoryCatalog",
    "SubjectMemoryDocument",
    "SubjectMemoryModule",
    "SubjectMemoryModuleSnapshot",
    "SubjectMemoryRepository",
    "SubjectMemoryRevision",
    "SubjectMemoryRevisionRow",
    "SubjectMemoryRow",
    "apply_json_pointer_patch",
]
