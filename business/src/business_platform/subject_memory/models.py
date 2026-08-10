"""主体记忆各 Repository 后端共用的可序列化模型。

本模块刻意只定义应用层可交换的数据契约，不暴露 SQLAlchemy Row。
这样 SQLite/PostgreSQL 后端、内存后端和调用这些后端的领域服务可以使用
同一套值对象；调用方也不会因为持有 ORM 对象而绕过 owner、版本或审计约束。

这里的 ``subject`` 是业务对象（例如一个客户、家庭、设备或项目），而非
LangGraph thread。一个主体可跨多个会话保留权威资料；线程和任务 ID 仅作为
修订或候选变更的来源追踪信息。
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, model_validator


class MemoryUpdateSource(StrEnum):
    """描述变更的可信来源，并决定应用层应走哪条写入路径。

    Repository 会按其 ``MemoryWritePolicy`` 默认拒绝 ``MODEL_INFERENCE`` 的直接
    ``create`` / ``apply_patch``，要求它先进入 ``propose_candidate``。应用层仍须从
    认证上下文决定谁能选择何种来源，并在提交前完成领域 Schema 校验；策略绝不替代
    鉴权或领域事实验证。
    """

    # 用户在对话、表单或其他受信输入中明确陈述的事实。
    USER_EXPLICIT = "user_explicit"
    # 外部权威系统（例如已授权的 CRM/保单系统）返回的数据。
    AUTHORITATIVE_API = "authoritative_api"
    # LLM 根据上下文得出的推断；当前保险领域服务会先将其暂存为候选变更。
    MODEL_INFERENCE = "model_inference"
    # 由受控系统规则计算出的派生值；调用方仍须负责验证其前提。
    SYSTEM_DERIVED = "system_derived"


class MemoryWritePolicy(StrEnum):
    """控制模型推断是否可以绕过候选审核的 Repository 级策略。

    默认值 ``REQUIRE_MODEL_REVIEW`` 是所有通用 Repository 实现的安全策略。
    ``ALLOW_DIRECT_MODEL_INFERENCE`` 只适合已经有同等审核保障的显式例外，必须在
    装配 Repository 时主动声明，不能由单个写请求或模型输入切换。
    """

    REQUIRE_MODEL_REVIEW = "require_model_review"
    ALLOW_DIRECT_MODEL_INFERENCE = "allow_direct_model_inference"


class CandidateStatus(StrEnum):
    """模型推断候选项的单向生命周期。

    ``PENDING`` 不会改变当前文档；接受或拒绝后均为终态。接受操作还会检查
    ``base_version``，因此旧候选不能覆盖候选创建后发生的权威更新。
    """

    PENDING = "pending"
    ACCEPTED = "accepted"
    REJECTED = "rejected"


class MemoryDocumentStatus(StrEnum):
    """表示当前文档是否仍能参与正常业务读取。

    ``DELETED`` 是逻辑删除：Repository 会保留最后一份完整数据和 revision 审计，但
    普通 ``get``、模块 ``read_document`` 与任务快照都不会再返回它。这里不提供恢复
    状态，因为恢复会重新引入删除前 Candidate、版本和事实是否仍有效等复杂问题；若
    将来确实需要恢复，应另行设计明确的领域流程。
    """

    ACTIVE = "active"
    DELETED = "deleted"


class MemoryRevisionOperation(StrEnum):
    """说明一条 ``SubjectMemoryRevision`` 对文档做了哪种文档级操作。

    仅看 ``patch`` 无法可靠区分“创建时的根快照”“普通整文档更新”和“删除”。显式
    保存操作类型后，审计读取方无需根据版本或空值猜测语义，后续增加其它记忆模块时
    也可以共享同一套重放规则。
    """

    CREATE = "create"
    UPDATE = "update"
    DELETE = "delete"


class SubjectMemoryDocument(BaseModel):
    """某一主体记忆 scope 的当前权威快照。

    ``(owner_id, subject_id, memory_type)`` 是逻辑主键：owner 是强制的租户
    隔离边界，subject 标识业务对象，memory_type 让同一主体存放多个独立文档。
    ``data`` 本身保持 schema-neutral；领域服务负责把它校验为客户档案、设备
    资料等具体模型后再写入。
    """

    # 不能由模型或客户端随意指定；所有 Repository 读写均须按它过滤。
    owner_id: str
    # 业务主体 ID，而非 thread/run ID。
    subject_id: str
    # 领域定义的文档类别，例如 ``insurance.customer-profile``。
    memory_type: str
    # 乐观并发控制版本；更新、删除和候选接受时必须与读取时的版本匹配。
    version: int
    # 当前完整 JSON 快照。Repository 会复制它，避免调用者修改内部状态。
    data: dict[str, Any]
    # 逻辑删除不会清空 data；它只让正常读取隐藏这份文档，审计和真正的数据清除仍是
    # 两种不同能力。
    status: MemoryDocumentStatus
    # 只有 status=DELETED 时才有删除时间；删除原因用于业务审计，不代替 revision。
    deleted_at: datetime | None = None
    deletion_reason: str = ""
    # 创建与最后一次成功提交文档级操作的 UTC 时间。
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def validate_deletion_state(self) -> SubjectMemoryDocument:
        """保证活动状态与删除元数据不会表达互相矛盾的事实。"""

        if self.status is MemoryDocumentStatus.ACTIVE:
            if self.deleted_at is not None or self.deletion_reason:
                raise ValueError(
                    "active memory document cannot contain deletion metadata"
                )
        elif self.deleted_at is None:
            raise ValueError("deleted memory document requires deleted_at")
        return self


class DeletedSubjectMemoryDocument(BaseModel):
    """逻辑删除成功后的最小返回值。

    删除调用方通常只需要确认 scope、删除后的版本和时间，不应在响应中再次取得已删除
    的完整业务数据。因此该模型刻意不包含 ``data``。Repository 内部仍保留最后快照，
    以便 revision 审计能够说明删除前发生过什么；这不等于隐私清除。
    """

    owner_id: str
    subject_id: str
    memory_type: str
    version: int
    deleted_at: datetime
    reason: str = ""


class SubjectMemoryRevision(BaseModel):
    """一次已提交变更的追加式审计记录。

    CREATE 使用 ``from_version=0``、``to_version=1`` 和根快照 Patch；UPDATE 保存
    导致版本跃迁的 JSON Pointer Patch，其中公共整文档更新同样采用根替换；DELETE
    不改写最后 data，只保存操作、版本边和审计原因。重放器必须按 ``operation``
    处理这些语义，不能只根据 Patch 是否为空猜测。
    """

    id: str
    owner_id: str
    subject_id: str
    memory_type: str
    # 单调递增的版本边，便于发现缺失或乱序的审计记录。
    from_version: int
    to_version: int
    # 显式记录文档级操作，避免调用方依赖版本号或 Patch 形状推断语义。
    operation: MemoryRevisionOperation
    # CREATE/UPDATE 采用 JSON Pointer 路径到替换值的映射；DELETE 不修改已保留的
    # data，只改变当前文档状态，因此 patch 必须为 None。
    patch: dict[str, Any] | None
    # 记录为什么该变更可以提交或为何需要进一步审核。
    source: MemoryUpdateSource
    reason: str = ""
    # 可选溯源：触发变更的对话线程和持久化业务任务。
    thread_id: str | None = None
    task_id: str | None = None
    created_at: datetime

    @model_validator(mode="after")
    def validate_operation_payload(self) -> SubjectMemoryRevision:
        """让 revision 的 operation 和 patch 形成可确定重放的契约。"""

        if self.operation is MemoryRevisionOperation.DELETE:
            if self.patch is not None:
                raise ValueError("delete memory revision must not contain patch")
        elif not self.patch:
            raise ValueError("create/update memory revision requires patch")
        return self


class SubjectMemoryCandidate(BaseModel):
    """尚未提交到当前文档的模型推断 Patch。

    候选项保存创建时的 ``base_version``，而不是在创建时乐观地修改文档。接受
    时 Repository 会再次执行比较并交换；若文档已前进，调用方得到冲突而不是
    静默覆盖。拒绝候选只更新候选状态，不产生文档 revision。
    """

    id: str
    owner_id: str
    subject_id: str
    memory_type: str
    # 候选在此版本快照上得到验证；它也是接受时的 CAS 前置条件。
    base_version: int
    patch: dict[str, Any]
    # 当前只允许 ``MODEL_INFERENCE`` 进入候选区。
    source: MemoryUpdateSource
    status: CandidateStatus
    reason: str = ""
    # 关联信息只用于追溯候选由哪段对话或哪个业务任务触发，不参与逻辑 scope 或
    # 授权判断；所有者隔离始终由 owner_id 强制执行。
    thread_id: str | None = None
    task_id: str | None = None
    created_at: datetime
    # 一旦候选被接受或拒绝即写入解决时间；pending 候选保持为空，便于审计和分页。
    resolved_at: datetime | None = None
