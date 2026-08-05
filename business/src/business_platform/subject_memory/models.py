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

from pydantic import BaseModel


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
    # 乐观并发控制版本；Patch 和候选接受时必须与读取时的版本匹配。
    version: int
    # 当前完整 JSON 快照。Repository 会复制它，避免调用者修改内部状态。
    data: dict[str, Any]
    # 创建与最后一次成功提交 Patch 的 UTC 时间。
    created_at: datetime
    updated_at: datetime


class SubjectMemoryRevision(BaseModel):
    """一次已提交变更的追加式审计记录。

    revision 保存的是导致版本跃迁的 Patch，而不是完整快照。创建首个文档时
    使用 ``from_version=0``、``to_version=1`` 和根快照形式的审计载荷；后续
    记录保存正常的 JSON Pointer 路径替换。虽然公共
    ``apply_json_pointer_patch`` 也支持空字符串根路径，但通用 revision 重放器
    仍须把首条记录视为单独的快照基线：后续 revision 不允许与根路径混用，且
    它们表示的是基于前一版本的增量更新。
    """

    id: str
    owner_id: str
    subject_id: str
    memory_type: str
    # 单调递增的版本边，便于发现缺失或乱序的审计记录。
    from_version: int
    to_version: int
    # 采用 JSON Pointer 路径到替换值的映射，而不是 JSON Patch 操作数组。
    patch: dict[str, Any]
    # 记录为什么该变更可以提交或为何需要进一步审核。
    source: MemoryUpdateSource
    reason: str = ""
    # 可选溯源：触发变更的对话线程和持久化业务任务。
    thread_id: str | None = None
    task_id: str | None = None
    created_at: datetime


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
