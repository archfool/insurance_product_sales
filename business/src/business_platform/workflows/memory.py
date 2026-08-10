"""把可插拔主体记忆目录转换成可持久化的任务记忆上下文。

``SubjectMemoryCatalog`` 负责回答“当前服务关联了哪些记忆模块，以及某个业务主体在
这些模块中有哪些数据”；``TaskRepository`` 负责保存完整 ``TaskInstance``。如果没有
本模块，这两层之间仍缺少一个公共边界，每个保险、医疗或其它垂直服务都只能自己遍历
目录、拼字典并决定保存位置，久而久之会出现不同入口保存不同形状的快照。

``TaskMemoryContext`` 是进入任务快照的纯数据契约，只保存主体、采集时刻和结构化模块
快照。``TaskMemoryCoordinator`` 则是应用启动时装配的只读协调组件，集中调用
``SubjectMemoryCatalog.snapshot_all()``。它们都不提供正式记忆写入方法，也不保存
Repository、数据库 Session 或模块实例；正式数据的修改仍必须经过具体
``SubjectMemoryModule`` 的领域 API。
"""

from __future__ import annotations

from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field, model_validator

from business_platform.subject_memory import (
    SubjectMemoryCatalog,
    SubjectMemoryModuleSnapshot,
)


def _utc_now() -> datetime:
    """返回带 UTC 时区的采集时间，避免不同宿主使用本地时区解释快照。"""

    return datetime.now(UTC)


class TaskMemoryContext(BaseModel):
    """根 ``TaskInstance`` 在绑定业务主体时冻结的一份结构化记忆快照。

    ``modules`` 以 ``memory_type`` 为键，值只能是已经过模块自身 Pydantic Schema 校验
    的 ``SubjectMemoryModuleSnapshot``。该对象设置为冻结状态，禁止直接替换字段；
    ``WorkflowEngine`` 在交给 Handler、Rule 或 Evaluator 前还会做深拷贝，使嵌套
    ``dict`` 的误修改也只影响调用方自己的副本。真正持久化时仍会由 ``TaskInstance``
    一并序列化为普通 JSON。

    如果没有独立的 ``TaskMemoryContext``，系统读取的正式记忆就只能伪装成用户提交的
    ``input_data``，既分不清数据来源，也很容易在一次 Input 回答时被覆盖。把它单独
    建模后，业务输入、任务记忆和正式记忆写入各自保持清楚边界。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    # 已经由领域逻辑确认的业务主体。它必须与根 TaskInstance.subject_id 完全一致。
    subject_id: str = Field(min_length=1)
    # 全部模块读取完成并组装本快照的时间。它是任务审计时间，不表示多个独立模块来自
    # 同一个数据库事务；普通 advance 不会自动刷新这个时间或模块内容。
    captured_at: datetime = Field(default_factory=_utc_now)
    # 服务启动时关联的全部模块；空目录会保存为空字典，而不是伪造某一种默认记忆。
    modules: dict[str, SubjectMemoryModuleSnapshot] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_module_keys(self) -> TaskMemoryContext:
        """保证字典键与快照声明的 ``memory_type`` 一致。"""

        mismatched = [
            memory_type
            for memory_type, snapshot in self.modules.items()
            if memory_type != snapshot.memory_type
        ]
        if mismatched:
            raise ValueError(
                "task memory module keys must match snapshot memory_type: "
                + ", ".join(mismatched)
            )
        return self


class TaskMemoryCoordinator:
    """连接启动期 ``SubjectMemoryCatalog`` 与任务运行时快照的只读协调组件。

    一个垂直服务只需在构造 ``WorkflowTaskService`` 时传入一次目录，后续根任务只要
    绑定了 ``subject_id``，公共 Workflow 层就会调用 ``capture()``。新增记忆模块时只需
    改服务启动装配列表，不需要修改任务表、任务启动方法或持久化代码。

    本类故意没有 ``refresh``、``update`` 或任意 JSON 写入接口。任务需要可复现的事实
    基线，普通推进期间如果每轮都重读正式记忆，同一任务前后步骤可能看到不同版本；
    正式数据需要更新时，应由领域 Handler 完成审核、乐观锁和写入，再启动新任务或走
    明确的新快照流程。
    """

    def __init__(self, catalog: SubjectMemoryCatalog) -> None:
        if not isinstance(catalog, SubjectMemoryCatalog):
            raise TypeError("catalog must be SubjectMemoryCatalog")
        self._catalog = catalog

    @property
    def memory_types(self) -> tuple[str, ...]:
        """返回服务启动时冻结的模块类型，主要用于装配诊断和文档展示。"""

        return self._catalog.memory_types

    async def capture(self, *, owner_id: str, subject_id: str) -> TaskMemoryContext:
        """按完整 owner/subject scope 采集全部模块并生成冻结上下文。"""

        normalized_owner_id = owner_id.strip()
        normalized_subject_id = subject_id.strip()
        if not normalized_owner_id:
            raise ValueError("owner_id must not be empty")
        if not normalized_subject_id:
            raise ValueError("subject_id must not be empty")
        # owner_id 和 subject_id 都是 Repository 隔离键，不能在本层静默改写后再查询。
        # 上游若错误地传入前后空白，直接失败比“任务属于原 ID、记忆却读取另一个 ID”
        # 更安全。WorkflowEngine 会在正常启动和后绑定入口预先规范化 subject_id。
        if owner_id != normalized_owner_id:
            raise ValueError("owner_id must be a trimmed string")
        if subject_id != normalized_subject_id:
            raise ValueError("subject_id must be a trimmed string")
        modules = await self._catalog.snapshot_all(
            owner_id=owner_id,
            subject_id=subject_id,
        )
        return TaskMemoryContext(
            subject_id=subject_id,
            modules=modules,
        )
