"""供 Gateway 路由与 Agent Tool 共用的进程级垂直服务装配。

本模块是 HTTP 路由、模型工具与 `InsuranceService`、`TutorialService` 之间的运行时
连接点。它根据 Gateway 是否提供异步会话工厂选择 SQL 或内存 Repository，并为两个
垂直服务分别保存一个进程级实例。服务的创建和清理必须由 Gateway 生命周期钩子完成；
业务调用方只能通过对应的 `get_*_service()` 获取已就绪实例。

两个服务使用独立 `ServiceHandle`、独立 `WorkflowEngine` 和固定 `task_domain`。如果
只增加 `TutorialService` 类而不在这里登记生命周期，Lead Agent Tool 虽然可以导入，
但在生产请求中永远只能得到“服务尚未初始化”的错误。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from business_platform.subject_memory import (
    MemoryWritePolicy,
    SubjectMemoryModule,
    SubjectMemoryRepository,
)
from business_platform.integrations.deerflow.runtime_support import (
    ServiceHandle,
    build_workflow_persistence,
    create_deerflow_workflow_model,
)
from business_platform.verticals.insurance.profile import (
    CustomerProfileMemoryModule,
)
from business_platform.verticals.insurance.service import InsuranceService
from business_platform.verticals.tutorial.service import TutorialService

# `ServiceHandle` 统一保护 install/get/reset，并在 Gateway startup 前读取时明确失败。
# 两个垂直服务不能复用同一个 Handle：热重载或部分初始化回滚时，必须能够按服务精确
# 清理，不能让安装 `TutorialService` 覆盖已经就绪的 `InsuranceService`。
_insurance_service_handle = ServiceHandle[InsuranceService]("insurance service")
_tutorial_service_handle = ServiceHandle[TutorialService]("tutorial service")

# ``MemoryModuleFactory`` 把“创建哪一种记忆模块”与“本次启动选择哪一种 Repository
# 后端”分开。Factory 只接收统一的 ``SubjectMemoryRepository``，可以是模块类本身，
# 也可以是捕获额外 Adapter 的闭包。若直接在 ``initialize_insurance_service`` 中逐个
# 写死模块构造语句，每增加或删除模块都必须修改服务核心，无法形成启动期可组合能力。
MemoryModuleFactory = Callable[[SubjectMemoryRepository], SubjectMemoryModule]

# 当前默认部署仍关联客户档案，但它不是 ``InsuranceService`` 的必需依赖。宿主可把
# ``memory_module_factories`` 显式传为空元组来启动零模块服务，也可传入任意多个新
# Factory。目录创建后会冻结，因此修改默认集合只影响下一次服务启动。
DEFAULT_INSURANCE_MEMORY_MODULE_FACTORIES: tuple[MemoryModuleFactory, ...] = (
    CustomerProfileMemoryModule,
)


def initialize_insurance_service(
    session_factory: async_sessionmaker[AsyncSession] | None,
    *,
    memory_module_factories: Iterable[
        MemoryModuleFactory
    ] = DEFAULT_INSURANCE_MEMORY_MODULE_FACTORIES,
) -> InsuranceService:
    """在 Gateway 完成数据库初始化后装配记忆模块并登记共享保险服务。

    ``session_factory`` 为 ``None`` 时进入嵌入式/调试内存模式，工作流任务、任务
    焦点、外部效果账本和主体记忆均只保存在本进程内；提供会话工厂时则使用 SQL
    仓储，令这些状态持久化到宿主数据库。两种模式均启用
    ``REQUIRE_MODEL_REVIEW`` 策略，模型推断出的客户事实必须先形成候选项并等待
    用户确认，不能直接写入正式档案。

    ``memory_module_factories`` 是本次启动唯一的模块装配入口。传入空集合会得到合法的
    零模块 ``InsuranceService``；传入多个 Factory 时，它们共享同一个
    ``SubjectMemoryRepository``，但各自保留独立 Schema 和领域写入规则。若没有这个
    参数，宿主只能修改 ``InsuranceService`` 才能增减记忆模块。

    每次调用都会以新创建的仓储替换当前进程缓存的服务。正常情况下它只应由一次
    Gateway 启动调用；热重载和测试可在 ``reset_insurance_service`` 后安全重建。
    """

    persistence = build_workflow_persistence(
        session_factory,
        memory_write_policy=MemoryWritePolicy.REQUIRE_MODEL_REVIEW,
    )
    # 先物化 Factory，确保生成器只消费一次，并在创建 ``InsuranceService`` 前完成
    # 所有模块构造。任何 Factory 失败都会终止整次启动，``ServiceHandle`` 中不会留下
    # 只装配了一部分模块却已经能被 Route 或 Tool 取得的半初始化服务。
    memory_modules = tuple(
        factory(persistence.memory_repository) for factory in memory_module_factories
    )
    service = InsuranceService(
        task_repository=persistence.task_repository,
        task_focus_repository=persistence.task_focus_repository,
        effect_ledger=persistence.effect_ledger,
        memory_modules=memory_modules,
        workflow_model_factory=create_deerflow_workflow_model,
    )
    return _insurance_service_handle.install(service)


def get_insurance_service() -> InsuranceService:
    """返回已由 Gateway 生命周期初始化的共享保险服务。

    若在启动钩子之前调用，抛出明确异常而非隐式创建内存服务。这样可以防止生产
    请求因初始化顺序错误而连接到非预期的临时仓储。
    """

    return _insurance_service_handle.get()


def reset_insurance_service() -> None:
    """清除进程级服务引用，供 Gateway 关闭、热重载和测试清理调用。

    本函数不主动关闭数据库引擎，因为引擎由宿主拥有；它只解除业务服务与其仓储
    的引用，使下一次显式初始化能够创建干净的服务实例。
    """

    _insurance_service_handle.reset()


def initialize_tutorial_service(
    session_factory: async_sessionmaker[AsyncSession] | None,
) -> TutorialService:
    """根据 Gateway 存储模式装配并登记共享的 `TutorialService`。

    教学服务的 `memory_catalog` 固定为空，但它仍需要任务 Repository、焦点 Repository
    和副作用台账。这里复用 `build_workflow_persistence()`，保证 SQL 模式中的任务可跨
    进程恢复，内存模式中的全部组件则共同受限于当前进程。创建出的
    `memory_repository` 不会传给 `TutorialService`，因此不会意外启用任何
    `SubjectMemoryModule`。
    """

    persistence = build_workflow_persistence(
        session_factory,
        # 教学服务不写主体记忆；公共工厂仍要求明确策略。选择安全默认值只约束未被
        # 使用的 Repository，不会向 `TutorialService` 注入记忆能力。
        memory_write_policy=MemoryWritePolicy.REQUIRE_MODEL_REVIEW,
    )
    service = TutorialService(
        task_repository=persistence.task_repository,
        task_focus_repository=persistence.task_focus_repository,
        effect_ledger=persistence.effect_ledger,
        workflow_model_factory=create_deerflow_workflow_model,
    )
    return _tutorial_service_handle.install(service)


def get_tutorial_service() -> TutorialService:
    """返回由 Gateway 生命周期初始化的共享 `TutorialService`。

    本函数不会隐式创建内存服务。若 Tool 在 startup 完成前被调用，会得到明确的运行时
    错误，避免生产请求把任务写进无法跨进程恢复的临时 Repository。
    """

    return _tutorial_service_handle.get()


def reset_tutorial_service() -> None:
    """清除进程级 `TutorialService` 引用，不关闭宿主持有的数据库引擎。"""

    _tutorial_service_handle.reset()
