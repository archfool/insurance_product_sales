"""隔离且版本化的主体记忆 Repository 实现。

本模块把业务主体的权威资料建模为三类记录：

* ``SubjectMemoryRow`` 是某个 ``(owner_id, subject_id, memory_type)``
  scope 的当前物化快照；
* ``SubjectMemoryRevisionRow`` 是每次成功提交后的追加式审计记录；
* ``SubjectMemoryCandidateRow`` 是尚未获人工确认的推断变更。

Repository 负责 owner 过滤、乐观并发控制、JSON 数据的防御性复制和审计写入。默认
写入策略会将模型推断拦截在候选区；它仍不认识具体领域 schema 或调用者身份，领域服务
必须在调用前验证完整文档并从可信上下文确定其他来源的授权。
"""

from __future__ import annotations

import asyncio
import json
import re
from abc import ABC, abstractmethod
from collections.abc import Callable
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import (
    JSON,
    DateTime,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    and_,
    or_,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from business_platform.persistence.base import Base
from business_platform.subject_memory.models import (
    CandidateStatus,
    DeletedSubjectMemoryDocument,
    MemoryDocumentStatus,
    MemoryRevisionOperation,
    MemoryUpdateSource,
    MemoryWritePolicy,
    SubjectMemoryCandidate,
    SubjectMemoryDocument,
    SubjectMemoryRevision,
)

# 这些上限先保护公共 Repository 的数据库和审计表；领域服务仍可施加更严格的
# 业务字段限制。值特意保守，避免单次对话或异常外部响应写入过大的 JSON 文档。
MAX_MEMORY_DOCUMENT_BYTES = 1_000_000
MAX_MEMORY_PATCH_BYTES = 256_000
MAX_MEMORY_PATCH_OPERATIONS = 100
MAX_MEMORY_JSON_DEPTH = 64
MAX_MEMORY_PATCH_PATH_DEPTH = 64
MAX_MEMORY_REASON_LENGTH = 4_000
DEFAULT_MEMORY_PAGE_SIZE = 100
MAX_MEMORY_PAGE_SIZE = 500

# JSON Pointer 对数组下标采用 RFC 6901 语法。Python 的 ``int`` 会接受 ``-1``、
# ``+1`` 和 ``01``，这些值不应成为外部持久化 API 的长期契约。
_ARRAY_INDEX = re.compile(r"(?:0|[1-9][0-9]*)\Z")

# 接受候选前由领域层执行的同步完整文档校验。scope 一并提供，使领域服务可验证
# 文档内不可变 ID 与 subject_id 的对应关系。
MemoryDocumentValidator = Callable[[str, str, str, dict[str, Any]], None]


def _now() -> datetime:
    """返回带 UTC 时区的时间，避免 SQLite/PostgreSQL 间的本地时区歧义。"""

    return datetime.now(UTC)


class MemoryConflictError(RuntimeError):
    """文档不存在、scope 已存在或比较并交换（CAS）失败时抛出。

    对调用方而言，这表示“以当前读取版本为前提的写入已不再安全”。应重新读取
    文档或候选项，并按领域规则决定重试、合并还是要求人工处理，而不是盲目重放
    旧 Patch。
    """


class InvalidMemoryPatch(ValueError):
    """JSON Pointer 路径或替换值无法安全应用到当前文档结构。

    此异常表示请求在进入任何持久化事务前就被拒绝，例如路径重叠、父容器不存在、
    数组下标不符合 RFC 6901 约定，或根替换后不再是 JSON 对象。调用方应修正补丁，
    而不是以相同输入重复提交。
    """


class InvalidMemoryPayload(ValueError):
    """主体记忆文档、补丁或审计元数据不满足公共存储约束。

    约束包括 JSON 原生类型、深度、编码大小、标识符长度和分页参数范围。这些是所有
    后端共享的防御边界，目的是避免内存与 SQL 实现保存出不同语义的数据，也避免把
    未清洗的大型对话内容写入业务记忆或审计历史。
    """


def _validate_json_value(
    value: Any,
    *,
    label: str,
    max_depth: int,
    error_type: type[ValueError],
) -> None:
    """验证值是有界、无循环且跨后端一致的 JSON 值树。"""

    # ``json.dumps`` 可序列化 tuple 或非字符串字典键，但 SQL 后端会将它们规范化，
    # 内存后端却会保留 Python 原值。这里明确只接受 JSON 的原生六种值，避免两个
    # 后端存入不同语义的数据。显式入栈/出栈还能在不依赖 Python 递归深度的情况下
    # 检测循环和限制嵌套。
    active_containers: set[int] = set()
    stack: list[tuple[Any, int, bool]] = [(value, 0, False)]
    while stack:
        current, depth, leaving = stack.pop()
        if leaving:
            active_containers.remove(id(current))
            continue
        if depth > max_depth:
            raise error_type(f"{label} exceeds the {max_depth}-level depth limit")
        if isinstance(current, dict):
            container_id = id(current)
            if container_id in active_containers:
                raise error_type(f"{label} must not contain circular references")
            active_containers.add(container_id)
            stack.append((current, depth, True))
            for key, child in current.items():
                if not isinstance(key, str):
                    raise error_type(f"{label} object keys must be strings")
                stack.append((child, depth + 1, False))
        elif isinstance(current, list):
            container_id = id(current)
            if container_id in active_containers:
                raise error_type(f"{label} must not contain circular references")
            active_containers.add(container_id)
            stack.append((current, depth, True))
            stack.extend((child, depth + 1, False) for child in current)
        elif current is not None and not isinstance(current, (str, int, float, bool)):
            raise error_type(f"{label} must contain only JSON values")


def _json_size(
    value: Any,
    *,
    label: str,
    limit: int,
    error_type: type[ValueError] = InvalidMemoryPayload,
) -> int:
    """验证值可作为跨后端 JSON 保存，并返回 UTF-8 编码后的大小。"""

    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError, UnicodeError) as exc:
        raise error_type(f"{label} must be JSON-serializable") from exc
    if len(encoded) > limit:
        raise error_type(f"{label} exceeds the {limit}-byte memory safety limit")
    return len(encoded)


def _validate_document_data(data: Any) -> dict[str, Any]:
    """保证 SQL 与内存后端都只接受受限大小的 JSON 对象根。"""

    if not isinstance(data, dict):
        raise InvalidMemoryPayload("subject memory data must be a JSON object")
    _validate_json_value(
        data,
        label="subject memory data",
        max_depth=MAX_MEMORY_JSON_DEPTH,
        error_type=InvalidMemoryPayload,
    )
    _json_size(
        data,
        label="subject memory data",
        limit=MAX_MEMORY_DOCUMENT_BYTES,
    )
    return deepcopy(data)


def _validate_identifier(name: str, value: str, *, limit: int) -> None:
    """验证存储 schema 中的字符串标识符。"""

    if not isinstance(value, str) or not value.strip():
        raise InvalidMemoryPayload(f"{name} must be a non-empty string")
    if len(value) > limit:
        raise InvalidMemoryPayload(f"{name} exceeds the {limit}-character limit")


def _validate_scope(*, owner_id: str, subject_id: str, memory_type: str) -> None:
    """在 SQLite 不强制 VARCHAR 长度时仍保持与数据库 schema 一致。"""

    _validate_identifier("owner_id", owner_id, limit=64)
    _validate_identifier("subject_id", subject_id, limit=128)
    _validate_identifier("memory_type", memory_type, limit=128)


def _validate_metadata(
    *, reason: str, thread_id: str | None, task_id: str | None
) -> None:
    """限制审计元数据，避免把未清洗的对话或大对象写入历史。"""

    if not isinstance(reason, str):
        raise InvalidMemoryPayload("reason must be a string")
    if len(reason) > MAX_MEMORY_REASON_LENGTH:
        raise InvalidMemoryPayload(
            f"reason exceeds the {MAX_MEMORY_REASON_LENGTH}-character limit"
        )
    for name, value in (("thread_id", thread_id), ("task_id", task_id)):
        if value is not None and (
            not isinstance(value, str) or not value.strip() or len(value) > 64
        ):
            raise InvalidMemoryPayload(
                f"{name} must be a non-empty string of at most 64 characters"
            )


def _validate_version(version: int, *, name: str) -> None:
    """验证乐观锁版本是严格正整数，且排除 Python ``bool`` 的整数子类语义。"""

    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise InvalidMemoryPayload(f"{name} must be a positive integer")


def _validate_page_size(limit: int) -> None:
    """验证历史查询页大小处于公共仓储允许的有界范围。"""

    if (
        not isinstance(limit, int)
        or isinstance(limit, bool)
        or not 1 <= limit <= MAX_MEMORY_PAGE_SIZE
    ):
        raise InvalidMemoryPayload(
            f"limit must be an integer between 1 and {MAX_MEMORY_PAGE_SIZE}"
        )


def _decode_pointer_token(token: str) -> str:
    """按 RFC 6901 还原 JSON Pointer 中的转义路径片段。"""

    decoded: list[str] = []
    index = 0
    while index < len(token):
        char = token[index]
        if char != "~":
            decoded.append(char)
            index += 1
            continue
        if index + 1 >= len(token) or token[index + 1] not in {"0", "1"}:
            raise InvalidMemoryPatch(f"invalid JSON Pointer escape in token {token!r}")
        decoded.append("~" if token[index + 1] == "0" else "/")
        index += 2
    return "".join(decoded)


def _array_index(token: str, *, pointer: str) -> int:
    """将一个已验证的 JSON Pointer 数组 token 解析为非负下标。"""

    if _ARRAY_INDEX.fullmatch(token) is None:
        raise InvalidMemoryPatch(
            f"array index must be a non-negative decimal integer in {pointer!r}"
        )
    return int(token)


def _validate_patch(patch: Any) -> list[tuple[str, tuple[str, ...]]]:
    """验证 Patch 的 JSON 表示、Pointer 语法和相互独立性。"""

    if not isinstance(patch, dict) or not patch:
        raise InvalidMemoryPatch("patch must be a non-empty mapping")
    if len(patch) > MAX_MEMORY_PATCH_OPERATIONS:
        raise InvalidMemoryPatch(
            f"patch exceeds the {MAX_MEMORY_PATCH_OPERATIONS}-operation limit"
        )
    _validate_json_value(
        patch,
        label="subject memory patch",
        max_depth=MAX_MEMORY_JSON_DEPTH,
        error_type=InvalidMemoryPatch,
    )
    # ``{"": complete_document}`` 是 ``MutableSubjectMemoryModule.update_document``
    # 内部使用的整文档替换表示。它受文档的 1 MB 上限约束，而普通字段 Patch 继续受
    # 更严格的 256 KB 上限约束；否则一份允许创建的合法文档可能无法再整份更新。
    if set(patch) == {""} and isinstance(patch.get(""), dict):
        try:
            _validate_document_data(patch[""])
        except InvalidMemoryPayload as exc:
            raise InvalidMemoryPatch(str(exc)) from exc
    else:
        _json_size(
            patch,
            label="subject memory patch",
            limit=MAX_MEMORY_PATCH_BYTES,
            error_type=InvalidMemoryPatch,
        )

    paths: list[tuple[str, tuple[str, ...]]] = []
    for pointer in patch:
        if not isinstance(pointer, str):
            raise InvalidMemoryPatch("patch paths must be strings")
        if pointer == "":
            tokens: tuple[str, ...] = ()
        elif pointer.startswith("/"):
            tokens = tuple(
                _decode_pointer_token(token) for token in pointer.split("/")[1:]
            )
        else:
            raise InvalidMemoryPatch(
                f"patch path must be an absolute JSON Pointer: {pointer!r}"
            )
        if len(tokens) > MAX_MEMORY_PATCH_PATH_DEPTH:
            raise InvalidMemoryPatch(
                "patch path exceeds the "
                f"{MAX_MEMORY_PATCH_PATH_DEPTH}-token depth limit"
            )
        paths.append((pointer, tokens))

    for index, (pointer, tokens) in enumerate(paths):
        for other_pointer, other_tokens in paths[index + 1 :]:
            if (
                tokens == other_tokens[: len(tokens)]
                or other_tokens == tokens[: len(other_tokens)]
            ):
                raise InvalidMemoryPatch(
                    f"patch paths must not overlap: {pointer!r} and {other_pointer!r}"
                )
    return paths


def _validate_direct_source(
    source: MemoryUpdateSource, *, write_policy: MemoryWritePolicy
) -> None:
    """执行 Repository 级模型推断写入策略，不替代领域授权与 Schema 校验。

    默认策略下，``MODEL_INFERENCE`` 只能通过候选区进入系统；其他来源是否可信、
    是否有权写入指定字段仍由调用方和领域服务负责判定。
    """

    if not isinstance(source, MemoryUpdateSource):
        raise InvalidMemoryPayload("source must be a MemoryUpdateSource")
    if not isinstance(write_policy, MemoryWritePolicy):
        raise InvalidMemoryPayload("write_policy must be a MemoryWritePolicy")
    if (
        source is MemoryUpdateSource.MODEL_INFERENCE
        and write_policy is MemoryWritePolicy.REQUIRE_MODEL_REVIEW
    ):
        raise ValueError(
            "model inference must be staged with propose_candidate(); "
            "use MemoryWritePolicy.ALLOW_DIRECT_MODEL_INFERENCE only for "
            "an explicit repository-level exception"
        )


def _validate_write_request(
    *,
    owner_id: str,
    subject_id: str,
    memory_type: str,
    source: MemoryUpdateSource,
    reason: str,
    thread_id: str | None,
    task_id: str | None,
    write_policy: MemoryWritePolicy,
) -> None:
    """在创建或直接更新前集中验证 scope、审计元数据和来源策略。"""

    _validate_scope(owner_id=owner_id, subject_id=subject_id, memory_type=memory_type)
    _validate_metadata(reason=reason, thread_id=thread_id, task_id=task_id)
    _validate_direct_source(source, write_policy=write_policy)


def _cursor_is_valid(created_at: datetime | None, candidate_id: str | None) -> bool:
    """判断候选分页游标是否同时提供时间与稳定 ID，防止不完整游标改变排序语义。"""

    return (created_at is None and candidate_id is None) or (
        created_at is not None
        and candidate_id is not None
        and isinstance(candidate_id, str)
        and bool(candidate_id)
    )


def apply_json_pointer_patch(
    data: dict[str, Any], patch: dict[str, Any]
) -> dict[str, Any]:
    """将受限的 JSON Pointer 替换 Patch 应用于文档深拷贝。

    ``patch`` 是“绝对路径 → 新值”的映射，而不是 RFC 6902 的完整 JSON Patch
    操作数组。路径 ``""`` 可以替换整个根对象；其他路径必须以 ``/`` 开头。中间父节点必须已经存在。字典叶子
    可以新增或替换，列表叶子只能替换现有索引，因而不支持 ``-`` 追加语义或隐式
    创建嵌套容器。

    输入、每个写入值和返回值均使用深拷贝。这样调用者不能通过保留可变对象引用
    绕过 Repository 的版本控制，失败的 Patch 也不会部分修改原始 ``data``。
    空 Patch、重叠路径、非标准数组下标和无效 ``~`` 转义都会被拒绝，使同一 Patch
    在不同语言客户端和审计重放中保持确定性。
    """

    result: Any = _validate_document_data(data)
    paths = _validate_patch(patch)
    for pointer, tokens in paths:
        value = patch[pointer]
        if not tokens:
            if not isinstance(value, dict):
                raise InvalidMemoryPatch("root replacement must remain a JSON object")
            result = deepcopy(value)
            continue

        # 仅允许穿过现有容器。这里不自动补齐父路径，避免拼写错误悄悄生成一份
        # 看似有效、实则缺失关键事实的业务文档。
        current: Any = result
        for token in tokens[:-1]:
            if isinstance(current, dict):
                if token not in current:
                    raise InvalidMemoryPatch(
                        f"missing patch parent {token!r} in {pointer!r}"
                    )
                current = current[token]
            elif isinstance(current, list):
                try:
                    current = current[_array_index(token, pointer=pointer)]
                except IndexError as exc:
                    raise InvalidMemoryPatch(
                        f"invalid list index {token!r} in {pointer!r}"
                    ) from exc
            else:
                raise InvalidMemoryPatch(f"cannot traverse scalar value in {pointer!r}")

        leaf = tokens[-1]
        if isinstance(current, dict):
            current[leaf] = deepcopy(value)
        elif isinstance(current, list):
            try:
                index = _array_index(leaf, pointer=pointer)
                current[index] = deepcopy(value)
            except IndexError as exc:
                raise InvalidMemoryPatch(
                    f"invalid list index {leaf!r} in {pointer!r}"
                ) from exc
        else:
            raise InvalidMemoryPatch(
                f"cannot replace a child of scalar value in {pointer!r}"
            )

    return _validate_document_data(result)


class SubjectMemoryRow(Base):
    """当前文档的物化快照。

    三元唯一约束既是数据模型的一部分，也是安全边界的一部分：同一 owner 下的
    同一业务主体和 memory type 至多有一份当前文档。历史不保存在这个表中，而是
    写入 revision 表，避免读取当前资料时重放全部 Patch。
    """

    __tablename__ = "business_subject_memories"
    __table_args__ = (
        UniqueConstraint(
            "owner_id",
            "subject_id",
            "memory_type",
            name="uq_business_subject_memory_scope",
        ),
        Index("ix_business_subject_memory_owner_subject", "owner_id", "subject_id"),
    )

    # UUID 是物理主键；三元 scope 才是调用方可见的逻辑主键。
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    subject_id: Mapped[str] = mapped_column(String(128), nullable=False)
    memory_type: Mapped[str] = mapped_column(String(128), nullable=False)
    # 每次成功更新、接受候选项或逻辑删除都恰好加一，用于数据库层 CAS。
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    data_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    # 逻辑删除保留最后完整 data_json，但普通读取只选择 ACTIVE；这让删除审计可以
    # 保持完整，同时避免任务快照再次加载已删除资料。
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deletion_reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class SubjectMemoryRevisionRow(Base):
    """单次已提交 Patch 的追加式审计记录。

    新建文档会产生从 0 到 1 的 CREATE 记录，其 ``patch_json`` 使用
    ``{"": data}`` 保存完整初始快照；更新记录保存可由
    ``apply_json_pointer_patch`` 验证的 Patch；DELETE 记录不保存 Patch，只记录状态
    变化的版本边和原因。这个表不承载可变的“当前状态”，候选被拒绝时也不会改写它。
    """

    __tablename__ = "business_subject_memory_revisions"
    __table_args__ = (
        Index(
            "ix_business_subject_memory_revision_scope",
            "owner_id",
            "subject_id",
            "memory_type",
            "to_version",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    subject_id: Mapped[str] = mapped_column(String(128), nullable=False)
    memory_type: Mapped[str] = mapped_column(String(128), nullable=False)
    from_version: Mapped[int] = mapped_column(Integer, nullable=False)
    to_version: Mapped[int] = mapped_column(Integer, nullable=False)
    operation: Mapped[str] = mapped_column(String(24), nullable=False)
    patch_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    thread_id: Mapped[str | None] = mapped_column(String(64))
    task_id: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class SubjectMemoryCandidateRow(Base):
    """等待所有者决策、尚未提交的推断 Patch。

    候选项保留创建时的 ``base_version``。它可以在此后变得陈旧，但不会自动合并：
    ``accept_candidate`` 会再次比较该版本，保证人工确认不会覆盖新的权威资料。
    """

    __tablename__ = "business_subject_memory_candidates"
    __table_args__ = (
        Index(
            "ix_business_subject_memory_candidate_scope",
            "owner_id",
            "subject_id",
            "memory_type",
            "status",
        ),
        Index(
            "ix_business_subject_memory_candidate_page",
            "owner_id",
            "subject_id",
            "memory_type",
            "created_at",
            "id",
        ),
        Index(
            "ix_business_subject_memory_candidate_pending_page",
            "owner_id",
            "subject_id",
            "memory_type",
            "status",
            "created_at",
            "id",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    subject_id: Mapped[str] = mapped_column(String(128), nullable=False)
    memory_type: Mapped[str] = mapped_column(String(128), nullable=False)
    base_version: Mapped[int] = mapped_column(Integer, nullable=False)
    patch_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    thread_id: Mapped[str | None] = mapped_column(String(64))
    task_id: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SubjectMemoryRepository(ABC):
    """SQL 与纯内存部署共用的存储契约。

    每个读取和写入方法都显式接收 ``owner_id``。这是接口的一部分而非可选过滤
    条件：仅知道 subject、memory type 或 candidate ID 不能获得跨 owner 的访问。
    实现应返回与内部存储脱离的值对象，并把并发失败统一表示为
    :class:`MemoryConflictError`。
    """

    @abstractmethod
    async def create(
        self,
        *,
        owner_id: str,
        subject_id: str,
        memory_type: str,
        data: dict[str, Any],
        source: MemoryUpdateSource,
        reason: str = "initial document",
        thread_id: str | None = None,
        task_id: str | None = None,
    ) -> SubjectMemoryDocument:
        """创建版本 1 快照及其从 0 到 1 的审计 revision。

        同一逻辑 scope 已存在时必须抛出 ``MemoryConflictError``；实现不得静默覆盖
        现有资料。初始 revision 保存完整根快照，后续变更才使用增量补丁。
        """

        ...

    @abstractmethod
    async def get(
        self, *, owner_id: str, subject_id: str, memory_type: str
    ) -> SubjectMemoryDocument | None:
        """按完整 owner scope 读取当前快照；不存在或无权访问时返回 ``None``。"""

        ...

    @abstractmethod
    async def apply_patch(
        self,
        *,
        owner_id: str,
        subject_id: str,
        memory_type: str,
        expected_version: int,
        patch: dict[str, Any],
        source: MemoryUpdateSource,
        reason: str = "",
        thread_id: str | None = None,
        task_id: str | None = None,
    ) -> SubjectMemoryDocument:
        """在 ``expected_version`` 仍匹配时提交补丁和对应 revision。

        该调用必须原子地更新当前快照并追加审计记录。版本落后、文档不存在或并发
        写入获胜时统一抛出 ``MemoryConflictError``，不会留下只有快照或只有审计的
        半完成状态。
        """

        ...

    @abstractmethod
    async def delete(
        self,
        *,
        owner_id: str,
        subject_id: str,
        memory_type: str,
        expected_version: int,
        source: MemoryUpdateSource,
        reason: str = "",
        thread_id: str | None = None,
        task_id: str | None = None,
    ) -> DeletedSubjectMemoryDocument:
        """在版本仍匹配时逻辑删除整份文档，并追加 DELETE revision。

        删除后的当前行和最后完整数据仍用于审计，但普通 ``get`` 必须隐藏它；同一
        scope 再次 ``create`` 也必须冲突，不能把创建操作偷偷解释成恢复。
        """

        ...

    @abstractmethod
    async def list_revisions(
        self,
        *,
        owner_id: str,
        subject_id: str,
        memory_type: str,
        after_version: int = 0,
        limit: int = DEFAULT_MEMORY_PAGE_SIZE,
    ) -> list[SubjectMemoryRevision]:
        """按版本升序返回一个有上限的审计历史页。

        ``after_version`` 是排他游标，调用方可将本页最后一项的 ``to_version`` 作为
        下一页起点。返回记录均受完整 owner scope 过滤，不泄露其他所有者的历史。
        """

        ...

    @abstractmethod
    async def propose_candidate(
        self,
        *,
        owner_id: str,
        subject_id: str,
        memory_type: str,
        base_version: int,
        patch: dict[str, Any],
        source: MemoryUpdateSource,
        reason: str = "",
        thread_id: str | None = None,
        task_id: str | None = None,
    ) -> SubjectMemoryCandidate:
        """验证当前快照后暂存一个尚未影响文档的候选补丁。

        候选只能来自模型推断，并固定其 ``base_version``。创建操作只验证补丁能应用
        于当前快照，不更新正式文档；用户接受时会重新执行版本比较与可选领域校验。
        """

        ...

    @abstractmethod
    async def list_candidates(
        self,
        *,
        owner_id: str,
        subject_id: str,
        memory_type: str,
        pending_only: bool = False,
        after_created_at: datetime | None = None,
        after_id: str | None = None,
        limit: int = DEFAULT_MEMORY_PAGE_SIZE,
    ) -> list[SubjectMemoryCandidate]:
        """按 ``(created_at, id)`` 返回一个有上限的候选历史页。

        两字段共同构成排他 seek cursor，确保多个候选拥有相同创建时间时翻页仍稳定。
        ``pending_only`` 只影响结果筛选，不改变候选状态。
        """

        ...

    @abstractmethod
    async def accept_candidate(
        self,
        candidate_id: str,
        *,
        owner_id: str,
        validator: MemoryDocumentValidator | None = None,
    ) -> SubjectMemoryDocument:
        """接受仍为 pending 且 ``base_version`` 未过期的候选项，并提交对应补丁。

        实现必须在同一原子边界内应用补丁、递增文档版本、追加审计记录并将候选标为
        已接受。``validator`` 可由领域层注入，用于重新验证完整文档和不可变字段。
        """

        ...

    @abstractmethod
    async def reject_candidate(
        self, candidate_id: str, *, owner_id: str
    ) -> SubjectMemoryCandidate:
        """拒绝 pending 候选项而不修改当前文档或创建 revision。

        拒绝只是候选审核记录的终态迁移；它不回滚其他操作，也不会改变当前快照的
        版本号。不存在、非 pending 或无权访问的候选应统一以不可用语义处理。
        """

        ...


class SqlSubjectMemoryRepository(SubjectMemoryRepository):
    """同时兼容 SQLite 和 PostgreSQL 的 SQLAlchemy Repository。

    每次公共写入均在一个 AsyncSession 事务中提交：快照、revision 和（接受时）
    candidate 状态不会只写入其中一部分。读取 ORM JSON 字段后立即深拷贝为
    Pydantic 值对象，避免 Session 生命周期或调用方的可变引用影响存储状态。
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        write_policy: MemoryWritePolicy = MemoryWritePolicy.REQUIRE_MODEL_REVIEW,
    ) -> None:
        """绑定宿主提供的异步会话工厂和不可由单次请求覆盖的写入策略。"""

        self._sf = session_factory
        if not isinstance(write_policy, MemoryWritePolicy):
            raise InvalidMemoryPayload("write_policy must be a MemoryWritePolicy")
        self._write_policy = write_policy

    @staticmethod
    def _document(row: SubjectMemoryRow) -> SubjectMemoryDocument:
        """把 ORM 快照转换为脱离 Session 的公开值对象。"""

        return SubjectMemoryDocument(
            owner_id=row.owner_id,
            subject_id=row.subject_id,
            memory_type=row.memory_type,
            version=row.version,
            data=deepcopy(row.data_json),
            status=MemoryDocumentStatus(row.status),
            deleted_at=row.deleted_at,
            deletion_reason=row.deletion_reason,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )

    @staticmethod
    def _revision(row: SubjectMemoryRevisionRow) -> SubjectMemoryRevision:
        """把审计 Row 转换为可安全返回给领域服务的值对象。"""

        return SubjectMemoryRevision(
            id=row.id,
            owner_id=row.owner_id,
            subject_id=row.subject_id,
            memory_type=row.memory_type,
            from_version=row.from_version,
            to_version=row.to_version,
            operation=MemoryRevisionOperation(row.operation),
            patch=deepcopy(row.patch_json),
            source=MemoryUpdateSource(row.source),
            reason=row.reason,
            thread_id=row.thread_id,
            task_id=row.task_id,
            created_at=row.created_at,
        )

    @staticmethod
    def _candidate(row: SubjectMemoryCandidateRow) -> SubjectMemoryCandidate:
        """把候选 Row 转换为公开值对象，同时隔离其可变 Patch。"""

        return SubjectMemoryCandidate(
            id=row.id,
            owner_id=row.owner_id,
            subject_id=row.subject_id,
            memory_type=row.memory_type,
            base_version=row.base_version,
            patch=deepcopy(row.patch_json),
            source=MemoryUpdateSource(row.source),
            status=CandidateStatus(row.status),
            reason=row.reason,
            thread_id=row.thread_id,
            task_id=row.task_id,
            created_at=row.created_at,
            resolved_at=row.resolved_at,
        )

    @staticmethod
    def _scope(owner_id: str, subject_id: str, memory_type: str):
        """生成当前快照表的完整 tenant/subject/type 过滤条件。

        集中定义该条件可降低遗漏 owner filter 的风险。revision 和 candidate 表
        使用各自字段构造同样的逻辑 scope，因为它们不是当前快照表的外键代理。
        """

        return (
            SubjectMemoryRow.owner_id == owner_id,
            SubjectMemoryRow.subject_id == subject_id,
            SubjectMemoryRow.memory_type == memory_type,
        )

    async def create(
        self,
        *,
        owner_id: str,
        subject_id: str,
        memory_type: str,
        data: dict[str, Any],
        source: MemoryUpdateSource,
        reason: str = "initial document",
        thread_id: str | None = None,
        task_id: str | None = None,
    ) -> SubjectMemoryDocument:
        """创建当前快照和首条审计记录。

        先查询是为了向正常重复创建返回可读错误；真正抵抗并发创建的是数据库的
        三元唯一约束。两个并发事务都未看到旧行时，最终只有一个 commit 能成功，
        另一个会被转换为 :class:`MemoryConflictError`。
        """

        _validate_write_request(
            owner_id=owner_id,
            subject_id=subject_id,
            memory_type=memory_type,
            source=source,
            reason=reason,
            thread_id=thread_id,
            task_id=task_id,
            write_policy=self._write_policy,
        )
        validated_data = _validate_document_data(data)
        now = _now()
        row = SubjectMemoryRow(
            id=str(uuid4()),
            owner_id=owner_id,
            subject_id=subject_id,
            memory_type=memory_type,
            version=1,
            data_json=validated_data,
            status=MemoryDocumentStatus.ACTIVE.value,
            deleted_at=None,
            deletion_reason="",
            created_at=now,
            updated_at=now,
        )
        # 首条 revision 不是来自客户端的普通 Patch，而是记录“版本 1 的完整初始
        # 快照”。它采用空字符串键作为审计约定，不能直接传给 update Patch API。
        revision = SubjectMemoryRevisionRow(
            id=str(uuid4()),
            owner_id=owner_id,
            subject_id=subject_id,
            memory_type=memory_type,
            from_version=0,
            to_version=1,
            operation=MemoryRevisionOperation.CREATE.value,
            patch_json={"": deepcopy(validated_data)},
            source=source.value,
            reason=reason,
            thread_id=thread_id,
            task_id=task_id,
            created_at=now,
        )
        async with self._sf() as session:
            existing = await session.scalar(
                select(SubjectMemoryRow).where(
                    *self._scope(owner_id, subject_id, memory_type)
                )
            )
            if existing is not None:
                raise MemoryConflictError("subject memory already exists")
            # 快照和首条 revision 必须属于同一事务；否则“已存在但没有来源记录”的
            # 文档会破坏审计链。
            session.add_all([row, revision])
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise MemoryConflictError(
                    "subject memory was created concurrently"
                ) from exc
            return self._document(row)

    async def get(
        self, *, owner_id: str, subject_id: str, memory_type: str
    ) -> SubjectMemoryDocument | None:
        """读取完整 scope 的当前快照，不以 subject ID 单独作为授权条件。"""

        _validate_scope(
            owner_id=owner_id, subject_id=subject_id, memory_type=memory_type
        )
        async with self._sf() as session:
            row = await session.scalar(
                select(SubjectMemoryRow).where(
                    *self._scope(owner_id, subject_id, memory_type),
                    SubjectMemoryRow.status == MemoryDocumentStatus.ACTIVE.value,
                )
            )
            return self._document(row) if row is not None else None

    async def apply_patch(
        self,
        *,
        owner_id: str,
        subject_id: str,
        memory_type: str,
        expected_version: int,
        patch: dict[str, Any],
        source: MemoryUpdateSource,
        reason: str = "",
        thread_id: str | None = None,
        task_id: str | None = None,
    ) -> SubjectMemoryDocument:
        """以数据库层比较并交换提交一个已验证 Patch。

        初始 ``SELECT`` 提供快速的“缺失或版本过期”反馈；真正的并发保护来自
        随后的 ``UPDATE ... WHERE id AND version``。即使另一事务在 SELECT 后更新
        了同一行，``rowcount`` 也会为零，且不会插入孤立的 revision。
        """

        _validate_write_request(
            owner_id=owner_id,
            subject_id=subject_id,
            memory_type=memory_type,
            source=source,
            reason=reason,
            thread_id=thread_id,
            task_id=task_id,
            write_policy=self._write_policy,
        )
        _validate_version(expected_version, name="expected_version")
        async with self._sf() as session:
            row = await session.scalar(
                select(SubjectMemoryRow).where(
                    *self._scope(owner_id, subject_id, memory_type),
                    SubjectMemoryRow.status == MemoryDocumentStatus.ACTIVE.value,
                )
            )
            if row is None or row.version != expected_version:
                raise MemoryConflictError(
                    "subject memory version changed or document is unavailable"
                )
            # 先在 Python 中验证所有路径，并保留旧 JSON 直到 CAS 成功；数据库中
            # 不存在“部分应用”的 Patch 状态。
            new_data = apply_json_pointer_patch(row.data_json, patch)
            now = _now()
            result = await session.execute(
                update(SubjectMemoryRow)
                .where(
                    SubjectMemoryRow.id == row.id,
                    SubjectMemoryRow.version == expected_version,
                    SubjectMemoryRow.status == MemoryDocumentStatus.ACTIVE.value,
                )
                .values(
                    data_json=new_data, version=expected_version + 1, updated_at=now
                )
            )
            if result.rowcount != 1:
                await session.rollback()
                raise MemoryConflictError(
                    "subject memory version changed during update"
                )
            # CAS 成功后才追加审计记录；它和快照更新在同一 commit 中落盘。
            session.add(
                SubjectMemoryRevisionRow(
                    id=str(uuid4()),
                    owner_id=owner_id,
                    subject_id=subject_id,
                    memory_type=memory_type,
                    from_version=expected_version,
                    to_version=expected_version + 1,
                    operation=MemoryRevisionOperation.UPDATE.value,
                    patch_json=deepcopy(patch),
                    source=source.value,
                    reason=reason,
                    thread_id=thread_id,
                    task_id=task_id,
                    created_at=now,
                )
            )
            await session.commit()
            return SubjectMemoryDocument(
                owner_id=owner_id,
                subject_id=subject_id,
                memory_type=memory_type,
                version=expected_version + 1,
                data=new_data,
                status=MemoryDocumentStatus.ACTIVE,
                deleted_at=None,
                deletion_reason="",
                created_at=row.created_at,
                updated_at=now,
            )

    async def delete(
        self,
        *,
        owner_id: str,
        subject_id: str,
        memory_type: str,
        expected_version: int,
        source: MemoryUpdateSource,
        reason: str = "",
        thread_id: str | None = None,
        task_id: str | None = None,
    ) -> DeletedSubjectMemoryDocument:
        """以数据库 CAS 将活动文档标成 DELETED，并保留最后一份 data_json。

        状态更新和 DELETE revision 属于同一事务。并发更新或删除只会有一个成功，
        失败事务不会留下孤立的删除审计记录。
        """

        _validate_write_request(
            owner_id=owner_id,
            subject_id=subject_id,
            memory_type=memory_type,
            source=source,
            reason=reason,
            thread_id=thread_id,
            task_id=task_id,
            write_policy=self._write_policy,
        )
        _validate_version(expected_version, name="expected_version")
        async with self._sf() as session:
            row = await session.scalar(
                select(SubjectMemoryRow).where(
                    *self._scope(owner_id, subject_id, memory_type),
                    SubjectMemoryRow.status == MemoryDocumentStatus.ACTIVE.value,
                )
            )
            if row is None or row.version != expected_version:
                raise MemoryConflictError(
                    "subject memory version changed or document is unavailable"
                )

            now = _now()
            result = await session.execute(
                update(SubjectMemoryRow)
                .where(
                    SubjectMemoryRow.id == row.id,
                    SubjectMemoryRow.version == expected_version,
                    SubjectMemoryRow.status == MemoryDocumentStatus.ACTIVE.value,
                )
                .values(
                    version=expected_version + 1,
                    status=MemoryDocumentStatus.DELETED.value,
                    deleted_at=now,
                    deletion_reason=reason,
                    updated_at=now,
                )
            )
            if result.rowcount != 1:
                await session.rollback()
                raise MemoryConflictError(
                    "subject memory version changed during deletion"
                )
            session.add(
                SubjectMemoryRevisionRow(
                    id=str(uuid4()),
                    owner_id=owner_id,
                    subject_id=subject_id,
                    memory_type=memory_type,
                    from_version=expected_version,
                    to_version=expected_version + 1,
                    operation=MemoryRevisionOperation.DELETE.value,
                    patch_json=None,
                    source=source.value,
                    reason=reason,
                    thread_id=thread_id,
                    task_id=task_id,
                    created_at=now,
                )
            )
            await session.commit()
            return DeletedSubjectMemoryDocument(
                owner_id=owner_id,
                subject_id=subject_id,
                memory_type=memory_type,
                version=expected_version + 1,
                deleted_at=now,
                reason=reason,
            )

    async def list_revisions(
        self,
        *,
        owner_id: str,
        subject_id: str,
        memory_type: str,
        after_version: int = 0,
        limit: int = DEFAULT_MEMORY_PAGE_SIZE,
    ) -> list[SubjectMemoryRevision]:
        """按目标版本排序读取 scope 的一个审计历史页。"""

        _validate_scope(
            owner_id=owner_id, subject_id=subject_id, memory_type=memory_type
        )
        if (
            not isinstance(after_version, int)
            or isinstance(after_version, bool)
            or after_version < 0
        ):
            raise InvalidMemoryPayload("after_version must be a non-negative integer")
        _validate_page_size(limit)

        stmt = (
            select(SubjectMemoryRevisionRow)
            .where(
                SubjectMemoryRevisionRow.owner_id == owner_id,
                SubjectMemoryRevisionRow.subject_id == subject_id,
                SubjectMemoryRevisionRow.memory_type == memory_type,
                SubjectMemoryRevisionRow.to_version > after_version,
            )
            .order_by(SubjectMemoryRevisionRow.to_version.asc())
            .limit(limit)
        )
        async with self._sf() as session:
            rows = (await session.execute(stmt)).scalars().all()
            return [self._revision(row) for row in rows]

    async def propose_candidate(
        self,
        *,
        owner_id: str,
        subject_id: str,
        memory_type: str,
        base_version: int,
        patch: dict[str, Any],
        source: MemoryUpdateSource,
        reason: str = "",
        thread_id: str | None = None,
        task_id: str | None = None,
    ) -> SubjectMemoryCandidate:
        """暂存模型推断，并在展示前验证其针对当前快照可应用。

        此方法只接受 ``MODEL_INFERENCE``，以防候选表被用作普通写入的旁路。验证
        与插入之间允许其他事务推进文档；那会使候选项自然变旧，而接受时的 CAS
        会阻止它覆盖新版本。这比在候选创建时长时间锁住业务文档更适合对话场景。
        """

        _validate_scope(
            owner_id=owner_id, subject_id=subject_id, memory_type=memory_type
        )
        _validate_metadata(reason=reason, thread_id=thread_id, task_id=task_id)
        _validate_version(base_version, name="base_version")
        if source is not MemoryUpdateSource.MODEL_INFERENCE:
            raise ValueError("candidate staging is reserved for model inference")
        document = await self.get(
            owner_id=owner_id,
            subject_id=subject_id,
            memory_type=memory_type,
        )
        if document is None or document.version != base_version:
            raise MemoryConflictError("candidate base version is stale")
        # 在创建候选项时即校验路径，避免把不可应用的候选项展示给用户，
        # 并在用户批准后才失败。这里只验证结构，不提交任何文档状态。
        apply_json_pointer_patch(document.data, patch)
        row = SubjectMemoryCandidateRow(
            id=str(uuid4()),
            owner_id=owner_id,
            subject_id=subject_id,
            memory_type=memory_type,
            base_version=base_version,
            patch_json=deepcopy(patch),
            source=source.value,
            status=CandidateStatus.PENDING.value,
            reason=reason,
            thread_id=thread_id,
            task_id=task_id,
            created_at=_now(),
        )
        async with self._sf() as session:
            session.add(row)
            await session.commit()
            return self._candidate(row)

    async def list_candidates(
        self,
        *,
        owner_id: str,
        subject_id: str,
        memory_type: str,
        pending_only: bool = False,
        after_created_at: datetime | None = None,
        after_id: str | None = None,
        limit: int = DEFAULT_MEMORY_PAGE_SIZE,
    ) -> list[SubjectMemoryCandidate]:
        """按稳定 ``(created_at, id)`` 游标返回候选审计历史。"""

        _validate_scope(
            owner_id=owner_id, subject_id=subject_id, memory_type=memory_type
        )
        if not isinstance(pending_only, bool):
            raise InvalidMemoryPayload("pending_only must be a boolean")
        if not _cursor_is_valid(after_created_at, after_id):
            raise InvalidMemoryPayload(
                "after_created_at and after_id must either both be set or both be omitted"
            )
        if after_created_at is not None and not isinstance(after_created_at, datetime):
            raise InvalidMemoryPayload("after_created_at must be a datetime")
        _validate_page_size(limit)

        conditions = [
            SubjectMemoryCandidateRow.owner_id == owner_id,
            SubjectMemoryCandidateRow.subject_id == subject_id,
            SubjectMemoryCandidateRow.memory_type == memory_type,
        ]
        if pending_only:
            conditions.append(
                SubjectMemoryCandidateRow.status == CandidateStatus.PENDING.value
            )
        if after_created_at is not None and after_id is not None:
            conditions.append(
                or_(
                    SubjectMemoryCandidateRow.created_at > after_created_at,
                    and_(
                        SubjectMemoryCandidateRow.created_at == after_created_at,
                        SubjectMemoryCandidateRow.id > after_id,
                    ),
                )
            )

        stmt = (
            select(SubjectMemoryCandidateRow)
            .where(*conditions)
            .order_by(
                SubjectMemoryCandidateRow.created_at.asc(),
                SubjectMemoryCandidateRow.id.asc(),
            )
            .limit(limit)
        )
        async with self._sf() as session:
            rows = (await session.execute(stmt)).scalars().all()
            return [self._candidate(row) for row in rows]

    async def accept_candidate(
        self,
        candidate_id: str,
        *,
        owner_id: str,
        validator: MemoryDocumentValidator | None = None,
    ) -> SubjectMemoryDocument:
        """在单个事务中把有效候选提交为下一版当前快照。

        查询 candidate 时带 owner 条件，因此猜到 ID 也不能跨租户接受它。候选的
        ``base_version`` 同时是当前文档 UPDATE 的 CAS 条件；成功后快照更新、
        revision 追加和 candidate 状态切换会一起提交。
        """

        if not isinstance(candidate_id, str) or not candidate_id:
            raise InvalidMemoryPayload("candidate_id must be a non-empty string")
        _validate_identifier("owner_id", owner_id, limit=64)
        async with self._sf() as session:
            candidate = await session.scalar(
                select(SubjectMemoryCandidateRow).where(
                    SubjectMemoryCandidateRow.id == candidate_id,
                    SubjectMemoryCandidateRow.owner_id == owner_id,
                )
            )
            if candidate is None or candidate.status != CandidateStatus.PENDING.value:
                raise KeyError("pending candidate not found")
            document = await session.scalar(
                select(SubjectMemoryRow).where(
                    *self._scope(owner_id, candidate.subject_id, candidate.memory_type),
                    SubjectMemoryRow.status == MemoryDocumentStatus.ACTIVE.value,
                )
            )
            if document is None or document.version != candidate.base_version:
                raise MemoryConflictError("candidate base version is stale")
            # 再次验证 Patch，因为候选创建与人工接受之间可能隔了很长时间，甚至
            # 有管理员已修改文档。版本检查和路径验证共同防止旧推断被静默合并。
            new_data = apply_json_pointer_patch(
                document.data_json, candidate.patch_json
            )
            if validator is not None:
                validator(
                    owner_id,
                    candidate.subject_id,
                    candidate.memory_type,
                    deepcopy(new_data),
                )
            now = _now()
            result = await session.execute(
                update(SubjectMemoryRow)
                .where(
                    SubjectMemoryRow.id == document.id,
                    SubjectMemoryRow.version == candidate.base_version,
                    SubjectMemoryRow.status == MemoryDocumentStatus.ACTIVE.value,
                )
                .values(
                    data_json=new_data,
                    version=candidate.base_version + 1,
                    updated_at=now,
                )
            )
            if result.rowcount != 1:
                await session.rollback()
                raise MemoryConflictError(
                    "subject memory changed while accepting candidate"
                )
            # 候选终态同样使用条件更新。若审核人并发拒绝了它，整笔事务会回滚，
            # 因而不会留下“文档已更新、候选已拒绝”的审计矛盾。
            decision = await session.execute(
                update(SubjectMemoryCandidateRow)
                .where(
                    SubjectMemoryCandidateRow.id == candidate.id,
                    SubjectMemoryCandidateRow.owner_id == owner_id,
                    SubjectMemoryCandidateRow.status == CandidateStatus.PENDING.value,
                )
                .values(
                    status=CandidateStatus.ACCEPTED.value,
                    resolved_at=now,
                )
            )
            if decision.rowcount != 1:
                await session.rollback()
                raise MemoryConflictError(
                    "candidate decision changed during acceptance"
                )
            session.add(
                SubjectMemoryRevisionRow(
                    id=str(uuid4()),
                    owner_id=owner_id,
                    subject_id=candidate.subject_id,
                    memory_type=candidate.memory_type,
                    from_version=candidate.base_version,
                    to_version=candidate.base_version + 1,
                    operation=MemoryRevisionOperation.UPDATE.value,
                    patch_json=deepcopy(candidate.patch_json),
                    source=candidate.source,
                    reason=candidate.reason,
                    thread_id=candidate.thread_id,
                    task_id=candidate.task_id,
                    created_at=now,
                )
            )
            await session.commit()
            return SubjectMemoryDocument(
                owner_id=owner_id,
                subject_id=candidate.subject_id,
                memory_type=candidate.memory_type,
                version=candidate.base_version + 1,
                data=new_data,
                status=MemoryDocumentStatus.ACTIVE,
                deleted_at=None,
                deletion_reason="",
                created_at=document.created_at,
                updated_at=now,
            )

    async def reject_candidate(
        self, candidate_id: str, *, owner_id: str
    ) -> SubjectMemoryCandidate:
        """标记候选被拒绝；当前快照和 revision 历史均保持不变。"""

        if not isinstance(candidate_id, str) or not candidate_id:
            raise InvalidMemoryPayload("candidate_id must be a non-empty string")
        _validate_identifier("owner_id", owner_id, limit=64)
        async with self._sf() as session:
            row = await session.scalar(
                select(SubjectMemoryCandidateRow).where(
                    SubjectMemoryCandidateRow.id == candidate_id,
                    SubjectMemoryCandidateRow.owner_id == owner_id,
                )
            )
            if row is None or row.status != CandidateStatus.PENDING.value:
                raise KeyError("pending candidate not found")
            now = _now()
            rejected = self._candidate(row).model_copy(
                update={
                    "status": CandidateStatus.REJECTED,
                    "resolved_at": now,
                }
            )
            decision = await session.execute(
                update(SubjectMemoryCandidateRow)
                .where(
                    SubjectMemoryCandidateRow.id == candidate_id,
                    SubjectMemoryCandidateRow.owner_id == owner_id,
                    SubjectMemoryCandidateRow.status == CandidateStatus.PENDING.value,
                )
                .values(
                    status=CandidateStatus.REJECTED.value,
                    resolved_at=now,
                )
            )
            if decision.rowcount != 1:
                await session.rollback()
                raise MemoryConflictError("candidate decision changed during rejection")
            await session.commit()
            return rejected


class InMemorySubjectMemoryRepository(SubjectMemoryRepository):
    """关闭 ORM 持久化时使用的功能等价进程内后端。

    此实现主要服务于 ``database.backend=memory`` 和单进程测试。一个
    ``asyncio.Lock`` 保护同一事件循环内的直接读改写，并尽量与 SQL Repository
    的 owner、版本、revision 和候选审核语义保持一致；它不提供跨进程持久化或
    分布式锁保证。
    """

    def __init__(
        self,
        *,
        write_policy: MemoryWritePolicy = MemoryWritePolicy.REQUIRE_MODEL_REVIEW,
    ) -> None:
        """初始化与 SQL 语义对齐的内存索引、审计列表、候选表和异步互斥锁。"""

        # 文档按逻辑 scope 索引；revision 保留追加顺序，候选按全局 UUID 查询。
        self._documents: dict[tuple[str, str, str], SubjectMemoryDocument] = {}
        self._revisions: list[SubjectMemoryRevision] = []
        self._candidates: dict[str, SubjectMemoryCandidate] = {}
        self._lock = asyncio.Lock()
        if not isinstance(write_policy, MemoryWritePolicy):
            raise InvalidMemoryPayload("write_policy must be a MemoryWritePolicy")
        self._write_policy = write_policy

    @staticmethod
    def _key(owner_id: str, subject_id: str, memory_type: str) -> tuple[str, str, str]:
        """构造与 SQL 三元唯一约束完全对应的内存键。"""

        return owner_id, subject_id, memory_type

    def _apply_patch_locked(
        self,
        *,
        owner_id: str,
        subject_id: str,
        memory_type: str,
        expected_version: int,
        patch: dict[str, Any],
        source: MemoryUpdateSource,
        reason: str,
        thread_id: str | None,
        task_id: str | None,
        new_data: dict[str, Any] | None = None,
    ) -> SubjectMemoryDocument:
        """在已持有 ``_lock`` 时原子提交快照和 revision。"""

        key = self._key(owner_id, subject_id, memory_type)
        current = self._documents.get(key)
        if (
            current is None
            or current.status is not MemoryDocumentStatus.ACTIVE
            or current.version != expected_version
        ):
            raise MemoryConflictError(
                "subject memory version changed or document is unavailable"
            )
        now = _now()
        updated = current.model_copy(
            deep=True,
            update={
                "version": current.version + 1,
                "data": (
                    new_data
                    if new_data is not None
                    else apply_json_pointer_patch(current.data, patch)
                ),
                "updated_at": now,
            },
        )
        self._documents[key] = updated
        self._revisions.append(
            SubjectMemoryRevision(
                id=str(uuid4()),
                owner_id=owner_id,
                subject_id=subject_id,
                memory_type=memory_type,
                from_version=current.version,
                to_version=updated.version,
                operation=MemoryRevisionOperation.UPDATE,
                patch=deepcopy(patch),
                source=source,
                reason=reason,
                thread_id=thread_id,
                task_id=task_id,
                created_at=now,
            )
        )
        return updated

    async def create(
        self,
        *,
        owner_id: str,
        subject_id: str,
        memory_type: str,
        data: dict[str, Any],
        source: MemoryUpdateSource,
        reason: str = "initial document",
        thread_id: str | None = None,
        task_id: str | None = None,
    ) -> SubjectMemoryDocument:
        """在同一锁保护下写入版本 1 快照及首条审计记录。"""

        _validate_write_request(
            owner_id=owner_id,
            subject_id=subject_id,
            memory_type=memory_type,
            source=source,
            reason=reason,
            thread_id=thread_id,
            task_id=task_id,
            write_policy=self._write_policy,
        )
        validated_data = _validate_document_data(data)
        key = self._key(owner_id, subject_id, memory_type)
        async with self._lock:
            if key in self._documents:
                raise MemoryConflictError("subject memory already exists")
            now = _now()
            document = SubjectMemoryDocument(
                owner_id=key[0],
                subject_id=key[1],
                memory_type=key[2],
                version=1,
                data=validated_data,
                status=MemoryDocumentStatus.ACTIVE,
                deleted_at=None,
                deletion_reason="",
                created_at=now,
                updated_at=now,
            )
            # 保存内部实例，但永远不把它直接返回给调用者；否则调用者可绕开版本
            # 控制直接修改 ``data``。
            self._documents[key] = document
            self._revisions.append(
                SubjectMemoryRevision(
                    id=str(uuid4()),
                    owner_id=key[0],
                    subject_id=key[1],
                    memory_type=key[2],
                    from_version=0,
                    to_version=1,
                    operation=MemoryRevisionOperation.CREATE,
                    patch={"": deepcopy(validated_data)},
                    source=source,
                    reason=reason,
                    thread_id=thread_id,
                    task_id=task_id,
                    created_at=now,
                )
            )
            return document.model_copy(deep=True)

    async def get(
        self, *, owner_id: str, subject_id: str, memory_type: str
    ) -> SubjectMemoryDocument | None:
        """返回深拷贝快照，使读取方不能修改内存后端的内部文档。"""

        _validate_scope(
            owner_id=owner_id, subject_id=subject_id, memory_type=memory_type
        )
        async with self._lock:
            document = self._documents.get(self._key(owner_id, subject_id, memory_type))
            if document is None or document.status is not MemoryDocumentStatus.ACTIVE:
                return None
            return document.model_copy(deep=True)

    async def apply_patch(
        self,
        *,
        owner_id: str,
        subject_id: str,
        memory_type: str,
        expected_version: int,
        patch: dict[str, Any],
        source: MemoryUpdateSource,
        reason: str = "",
        thread_id: str | None = None,
        task_id: str | None = None,
    ) -> SubjectMemoryDocument:
        """在锁内执行内存版 CAS，并同步追加 revision。"""

        _validate_write_request(
            owner_id=owner_id,
            subject_id=subject_id,
            memory_type=memory_type,
            source=source,
            reason=reason,
            thread_id=thread_id,
            task_id=task_id,
            write_policy=self._write_policy,
        )
        _validate_version(expected_version, name="expected_version")
        async with self._lock:
            updated = self._apply_patch_locked(
                owner_id=owner_id,
                subject_id=subject_id,
                memory_type=memory_type,
                expected_version=expected_version,
                patch=patch,
                source=source,
                reason=reason,
                thread_id=thread_id,
                task_id=task_id,
            )
            return updated.model_copy(deep=True)

    async def delete(
        self,
        *,
        owner_id: str,
        subject_id: str,
        memory_type: str,
        expected_version: int,
        source: MemoryUpdateSource,
        reason: str = "",
        thread_id: str | None = None,
        task_id: str | None = None,
    ) -> DeletedSubjectMemoryDocument:
        """在同一锁内更新删除状态并追加 DELETE revision。"""

        _validate_write_request(
            owner_id=owner_id,
            subject_id=subject_id,
            memory_type=memory_type,
            source=source,
            reason=reason,
            thread_id=thread_id,
            task_id=task_id,
            write_policy=self._write_policy,
        )
        _validate_version(expected_version, name="expected_version")
        key = self._key(owner_id, subject_id, memory_type)
        async with self._lock:
            current = self._documents.get(key)
            if (
                current is None
                or current.status is not MemoryDocumentStatus.ACTIVE
                or current.version != expected_version
            ):
                raise MemoryConflictError(
                    "subject memory version changed or document is unavailable"
                )
            now = _now()
            deleted = current.model_copy(
                deep=True,
                update={
                    "version": expected_version + 1,
                    "status": MemoryDocumentStatus.DELETED,
                    "deleted_at": now,
                    "deletion_reason": reason,
                    "updated_at": now,
                },
            )
            self._documents[key] = deleted
            self._revisions.append(
                SubjectMemoryRevision(
                    id=str(uuid4()),
                    owner_id=owner_id,
                    subject_id=subject_id,
                    memory_type=memory_type,
                    from_version=expected_version,
                    to_version=expected_version + 1,
                    operation=MemoryRevisionOperation.DELETE,
                    patch=None,
                    source=source,
                    reason=reason,
                    thread_id=thread_id,
                    task_id=task_id,
                    created_at=now,
                )
            )
            return DeletedSubjectMemoryDocument(
                owner_id=owner_id,
                subject_id=subject_id,
                memory_type=memory_type,
                version=expected_version + 1,
                deleted_at=now,
                reason=reason,
            )

    async def list_revisions(
        self,
        *,
        owner_id: str,
        subject_id: str,
        memory_type: str,
        after_version: int = 0,
        limit: int = DEFAULT_MEMORY_PAGE_SIZE,
    ) -> list[SubjectMemoryRevision]:
        """过滤完整 scope 后返回版本游标之后的一页审计记录。"""

        _validate_scope(
            owner_id=owner_id, subject_id=subject_id, memory_type=memory_type
        )
        if (
            not isinstance(after_version, int)
            or isinstance(after_version, bool)
            or after_version < 0
        ):
            raise InvalidMemoryPayload("after_version must be a non-negative integer")
        _validate_page_size(limit)
        async with self._lock:
            return [
                item.model_copy(deep=True)
                for item in self._revisions
                if (
                    item.owner_id,
                    item.subject_id,
                    item.memory_type,
                )
                == (owner_id, subject_id, memory_type)
                and item.to_version > after_version
            ][:limit]

    async def propose_candidate(
        self,
        *,
        owner_id: str,
        subject_id: str,
        memory_type: str,
        base_version: int,
        patch: dict[str, Any],
        source: MemoryUpdateSource,
        reason: str = "",
        thread_id: str | None = None,
        task_id: str | None = None,
    ) -> SubjectMemoryCandidate:
        """验证模型推断 Patch 后保存为 pending 候选项。

        当前文档检查与候选写入分属两个短锁区间，避免等待锁时阻塞其他读写。若其间
        文档前进，候选只是变旧；接受操作的 version CAS 会拒绝它，而不会覆盖新值。
        """

        _validate_scope(
            owner_id=owner_id, subject_id=subject_id, memory_type=memory_type
        )
        _validate_metadata(reason=reason, thread_id=thread_id, task_id=task_id)
        _validate_version(base_version, name="base_version")
        if source is not MemoryUpdateSource.MODEL_INFERENCE:
            raise ValueError("candidate staging is reserved for model inference")
        async with self._lock:
            document = self._documents.get(self._key(owner_id, subject_id, memory_type))
            if (
                document is None
                or document.status is not MemoryDocumentStatus.ACTIVE
                or document.version != base_version
            ):
                raise MemoryConflictError("candidate base version is stale")
            apply_json_pointer_patch(document.data, patch)
            candidate = SubjectMemoryCandidate(
                id=str(uuid4()),
                owner_id=owner_id,
                subject_id=subject_id,
                memory_type=memory_type,
                base_version=base_version,
                patch=deepcopy(patch),
                source=source,
                status=CandidateStatus.PENDING,
                reason=reason,
                thread_id=thread_id,
                task_id=task_id,
                created_at=_now(),
            )
            self._candidates[candidate.id] = candidate
        return candidate.model_copy(deep=True)

    async def list_candidates(
        self,
        *,
        owner_id: str,
        subject_id: str,
        memory_type: str,
        pending_only: bool = False,
        after_created_at: datetime | None = None,
        after_id: str | None = None,
        limit: int = DEFAULT_MEMORY_PAGE_SIZE,
    ) -> list[SubjectMemoryCandidate]:
        """按稳定 ``(created_at, id)`` 游标返回候选历史的一页副本。"""

        _validate_scope(
            owner_id=owner_id, subject_id=subject_id, memory_type=memory_type
        )
        if not isinstance(pending_only, bool):
            raise InvalidMemoryPayload("pending_only must be a boolean")
        if not _cursor_is_valid(after_created_at, after_id):
            raise InvalidMemoryPayload(
                "after_created_at and after_id must either both be set or both be omitted"
            )
        if after_created_at is not None and not isinstance(after_created_at, datetime):
            raise InvalidMemoryPayload("after_created_at must be a datetime")
        _validate_page_size(limit)
        async with self._lock:
            candidates = sorted(
                (
                    item
                    for item in self._candidates.values()
                    if (item.owner_id, item.subject_id, item.memory_type)
                    == (owner_id, subject_id, memory_type)
                    and (not pending_only or item.status is CandidateStatus.PENDING)
                    and (
                        after_created_at is None
                        or after_id is None
                        or (item.created_at, item.id) > (after_created_at, after_id)
                    )
                ),
                key=lambda item: (item.created_at, item.id),
            )
            return [item.model_copy(deep=True) for item in candidates[:limit]]

    async def accept_candidate(
        self,
        candidate_id: str,
        *,
        owner_id: str,
        validator: MemoryDocumentValidator | None = None,
    ) -> SubjectMemoryDocument:
        """在同一锁内原子提交文档、revision 和 accepted 候选终态。"""

        if not isinstance(candidate_id, str) or not candidate_id:
            raise InvalidMemoryPayload("candidate_id must be a non-empty string")
        _validate_identifier("owner_id", owner_id, limit=64)
        async with self._lock:
            candidate = self._candidates.get(candidate_id)
            if (
                candidate is None
                or candidate.owner_id != owner_id
                or candidate.status is not CandidateStatus.PENDING
            ):
                raise KeyError("pending candidate not found")
            current = self._documents.get(
                self._key(owner_id, candidate.subject_id, candidate.memory_type)
            )
            if (
                current is None
                or current.status is not MemoryDocumentStatus.ACTIVE
                or current.version != candidate.base_version
            ):
                raise MemoryConflictError("candidate base version is stale")
            new_data = apply_json_pointer_patch(current.data, candidate.patch)
            if validator is not None:
                validator(
                    owner_id,
                    candidate.subject_id,
                    candidate.memory_type,
                    deepcopy(new_data),
                )
            document = self._apply_patch_locked(
                owner_id=owner_id,
                subject_id=candidate.subject_id,
                memory_type=candidate.memory_type,
                expected_version=candidate.base_version,
                patch=candidate.patch,
                source=candidate.source,
                reason=candidate.reason,
                thread_id=candidate.thread_id,
                task_id=candidate.task_id,
                new_data=new_data,
            )
            self._candidates[candidate_id] = candidate.model_copy(
                update={
                    "status": CandidateStatus.ACCEPTED,
                    "resolved_at": _now(),
                }
            )
            return document.model_copy(deep=True)

    async def reject_candidate(
        self, candidate_id: str, *, owner_id: str
    ) -> SubjectMemoryCandidate:
        """在锁内拒绝候选，不触碰当前文档和 revision 列表。"""

        if not isinstance(candidate_id, str) or not candidate_id:
            raise InvalidMemoryPayload("candidate_id must be a non-empty string")
        _validate_identifier("owner_id", owner_id, limit=64)
        async with self._lock:
            candidate = self._candidates.get(candidate_id)
            if (
                candidate is None
                or candidate.owner_id != owner_id
                or candidate.status is not CandidateStatus.PENDING
            ):
                raise KeyError("pending candidate not found")
            rejected = candidate.model_copy(
                update={
                    "status": CandidateStatus.REJECTED,
                    "resolved_at": _now(),
                }
            )
            self._candidates[candidate_id] = rejected
            return rejected.model_copy(deep=True)
