"""定义可在应用启动期自由装配的主体记忆模块及其只读快照目录。

``SubjectMemoryRepository`` 解决的是“如何安全地保存许多版本化文档”，但它并不知道
每种 ``memory_type`` 的业务含义、Pydantic Schema 或供 LLM 阅读的说明。若只有
Repository 而没有本模块，应用服务仍然只能像旧的客户档案代码一样手工写死某一种
记忆，新增记忆时就必须反复修改服务构造函数和工作流装配逻辑。

本模块用三个层次补齐这条能力链：

* ``SubjectMemoryModule`` 封装一种记忆的类型、说明、Schema 与读取方法；
* ``SubjectMemoryModuleSnapshot`` 把某个客户在任务启动时的记忆固化为可序列化快照；
* ``SubjectMemoryCatalog`` 收集启动时关联的任意多个模块，并为工作流一次性读取全部
  快照。

``SubjectMemoryCatalog`` 只负责启动期装配和读取，不提供运行时注册、删除持久化数据
或通用写入入口。写入规则仍由具体 ``SubjectMemoryModule`` 的领域方法负责，
``SubjectMemoryRepository`` 继续承担所有者隔离、版本控制与审计。这样的配合既允许
应用通过改变启动装配列表任意增加或减少模块，又不会把不同领域的校验规则压缩成一个
可以写入任意 JSON 的危险通用接口。
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import Iterable
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from business_platform.subject_memory.models import SubjectMemoryDocument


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
    ``InsuranceService`` 把它写入 ``TaskInstance.input_data`` 后，``WorkflowAgent`` 只能
    读取启动或推进时冻结的副本，不能借此绕过领域模块修改正式记忆。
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


class SubjectMemoryModule(ABC):
    """一种可被 ``SubjectMemoryCatalog`` 装配和快照化的主体记忆能力。

    具体模块必须声明稳定的 ``memory_type``、面向 LLM 的 ``description``、用于可信
    服务端校验的 ``data_model``，并实现 ``get_document``。通用基类随后负责核对
    Repository 返回的 owner/subject/type scope，再把数据通过 ``data_model`` 规范化。

    若没有这一抽象，``SubjectMemoryCatalog`` 只能接收无约束回调或原始字典，既无法
    防止模块返回了其他客户的数据，也无法保证传给 LLM 的内容仍符合领域 Schema。
    具体模块可以在本契约之外提供自己的 create、update、candidate 等写入方法；这些
    方法不进入通用接口，避免保单、沟通摘要和客户档案被迫采用相同写入语义。
    """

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
    def data_model(self) -> type[BaseModel]:
        """返回校验 Repository 文档完整数据的 Pydantic Model。"""

        ...

    @abstractmethod
    async def get_document(
        self, *, owner_id: str, subject_id: str
    ) -> SubjectMemoryDocument | None:
        """按完整所有者范围读取模块文档；无数据或无权访问时返回 ``None``。"""

        ...

    async def snapshot(
        self, *, owner_id: str, subject_id: str
    ) -> SubjectMemoryModuleSnapshot:
        """读取并校验当前文档，生成可以安全写入任务输入的模块快照。

        scope 复核不是多余检查。未来模块可能组合缓存、远程 Adapter 或自定义
        Repository；若它错误返回其他 owner、subject 或 ``memory_type`` 的文档，
        ``snapshot`` 必须在数据进入 ``WorkflowAgent`` 前拒绝它。
        """

        document = await self.get_document(owner_id=owner_id, subject_id=subject_id)
        if document is None:
            return SubjectMemoryModuleSnapshot(
                memory_type=self.memory_type,
                description=self.description,
                available=False,
            )
        if (
            document.owner_id != owner_id
            or document.subject_id != subject_id
            or document.memory_type != self.memory_type
        ):
            raise ValueError(
                f"memory module returned a document outside its requested scope: "
                f"{self.memory_type}"
            )

        # ``data_model`` 是具体模块的领域边界。先校验再以 JSON 模式导出，可以保证日期、
        # Decimal 和 Enum 等值在进入 ``TaskInstance.input_data`` 前已经稳定序列化。
        normalized_data = self.data_model.model_validate(document.data).model_dump(
            mode="json"
        )
        return SubjectMemoryModuleSnapshot(
            memory_type=self.memory_type,
            description=self.description,
            available=True,
            version=document.version,
            data=normalized_data,
        )


class SubjectMemoryCatalog:
    """应用服务启动时冻结的主体记忆模块目录。

    调用方通过构造参数传入零个、一个或任意多个 ``SubjectMemoryModule``。目录在
    ``__init__`` 完成后不再暴露 register/remove 方法，因此同一个垂直应用服务生命
    周期内，LLM 可见的模块集合不会随并发请求变化。要增加或减少模块，只需在下一次
    服务启动时改变装配列表。``InsuranceService`` 是当前第一个调用方，但本目录本身
    不包含保险类型、客户档案字段或保障检视规则，其它垂直领域可以复用同一装配边界。

    ``snapshot_all`` 并行读取所有模块，并保留注册顺序构造返回字典。模块自己的
    ``get_document`` 负责访问 Repository，``SubjectMemoryCatalog`` 负责聚合，
    ``InsuranceService`` 负责把聚合快照放进工作流输入。没有该目录时，上述循环只能
    散落在每个业务方法中，新增模块时极易漏改 start、advance 或其它任务入口。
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
