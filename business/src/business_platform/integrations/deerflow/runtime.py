"""供 Gateway 路由与 Agent Tool 共用的进程级垂直服务装配。

本模块是 HTTP 路由、模型工具与 `InsuranceService`、`VerticalServiceRuntime`、
`TutorialService` 之间的运行时连接点。它根据 Gateway 是否提供异步会话工厂选择 SQL
或内存 Repository，并保存进程级应用服务与服务路由运行时。服务的创建和清理必须由
Gateway 生命周期钩子完成；业务调用方只能通过对应的 `get_*()` 获取已就绪实例。

保险和教学拥有独立 `WorkflowEngine` 与固定 `task_domain`，但共享一次启动创建的
`WorkflowPersistenceBundle` 和一个 `VerticalServiceRuntime`。共享 Repository 组合让
内存模式也能像 SQL 模式一样保存跨服务的实例、Receipt 和焦点；如果每个垂直服务各自
创建一套内存 Repository，Lead Agent 虽然看到同一个服务目录，实际状态却会分裂。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from business_platform.configuration import BusinessPlatformConfig
from business_platform.integrations.deerflow.runtime_support import (
    ServiceHandle,
    WorkflowPersistenceBundle,
    build_workflow_persistence,
    create_deerflow_service_model,
    create_deerflow_workflow_model,
)
from business_platform.services import ServiceCatalog, VerticalServiceRuntime
from business_platform.subject_memory import (
    MemoryWritePolicy,
    SubjectMemoryModule,
    SubjectMemoryRepository,
)
from business_platform.verticals.insurance.customer_profile_service import (
    build_customer_profile_service_registration,
)
from business_platform.verticals.insurance.plan_recommendation import (
    HttpExistingPolicySnapshotSource,
)
from business_platform.verticals.insurance.plan_service import (
    build_insurance_plan_service_registration,
)
from business_platform.verticals.insurance.profile import (
    CUSTOMER_PROFILE_MEMORY_TYPE,
    CustomerProfileMemoryModule,
)
from business_platform.verticals.insurance.service import InsuranceService
from business_platform.verticals.tutorial.service import TutorialService
from business_platform.verticals.tutorial.vertical_service import (
    build_tutorial_guidance_service_registration,
)

# `ServiceHandle` 统一保护 install/get/reset，并在 Gateway startup 前读取时明确失败。
# 两个垂直服务不能复用同一个 Handle：热重载或部分初始化回滚时，必须能够按服务精确
# 清理，不能让安装 `TutorialService` 覆盖已经就绪的 `InsuranceService`。
_insurance_service_handle = ServiceHandle[InsuranceService]("insurance service")
_vertical_service_runtime_handle = ServiceHandle[VerticalServiceRuntime](
    "vertical service runtime"
)
_tutorial_service_handle = ServiceHandle[TutorialService]("tutorial service")
_workflow_persistence_handle = ServiceHandle[WorkflowPersistenceBundle](
    "business workflow persistence"
)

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


def _insurance_service_registrations(service: InsuranceService) -> list:
    """按本次记忆模块能力生成保险领域的垂直服务注册项。

    教学服务初始化时需要重建包含全部垂直服务的不可变 `ServiceCatalog`。把保险注册
    条件集中在这里，避免第一次只装配保险、第二次加入教学时采用两套不同判断。
    返回值只在启动期内部使用；具体注册对象仍由各领域模块定义。
    """

    registrations = []
    if service.memory_catalog.get(CUSTOMER_PROFILE_MEMORY_TYPE) is not None:
        registrations.append(
            build_customer_profile_service_registration(service.customer_profiles)
        )
        registrations.append(build_insurance_plan_service_registration(service))
    return registrations


def initialize_insurance_service(
    session_factory: async_sessionmaker[AsyncSession] | None,
    *,
    business_config: BusinessPlatformConfig,
    memory_module_factories: Iterable[
        MemoryModuleFactory
    ] = DEFAULT_INSURANCE_MEMORY_MODULE_FACTORIES,
) -> InsuranceService:
    """在 Gateway 完成数据库初始化后装配记忆模块并登记共享保险服务。

    ``session_factory`` 为 ``None`` 时进入嵌入式/调试内存模式，工作流任务、任务
    焦点、服务实例、服务焦点、外部效果账本和主体记忆均只保存在本进程内；提供会话
    工厂时则使用 SQL 仓储，令这些状态持久化到宿主数据库。两种模式均启用
    ``REQUIRE_MODEL_REVIEW`` 策略，模型推断出的客户事实必须先形成候选项并等待
    用户确认，不能直接写入正式档案。

    ``memory_module_factories`` 是本次启动唯一的模块装配入口。传入空集合会得到合法的
    零模块 ``InsuranceService``；传入多个 Factory 时，它们共享同一个
    ``SubjectMemoryRepository``，但各自保留独立 Schema 和领域写入规则。若没有这个
    参数，宿主只能修改 ``InsuranceService`` 才能增减记忆模块。

    ``business_config`` 已由 DeerFlow 接入层从项目根 ``config.yaml`` 读取并完成强类型校验。
    本函数据此创建 ``HttpExistingPolicySnapshotSource``，再作为必需依赖注入
    ``InsuranceService``。配置缺失会在创建 Catalog 前失败，不能等第一个任务走到 M2 时才
    发现 URL 不存在。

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
    existing_policy_source = HttpExistingPolicySnapshotSource(
        business_config.insurance.plan_recommendation.existing_policy_api
    )
    service = InsuranceService(
        task_repository=persistence.task_repository,
        task_focus_repository=persistence.task_focus_repository,
        effect_ledger=persistence.effect_ledger,
        memory_modules=memory_modules,
        workflow_model_factory=create_deerflow_workflow_model,
        existing_policy_source=existing_policy_source,
    )
    # 只有客户档案模块实际装配时，保险方案主 Workflow 才会注册；服务层必须采用相同
    # 能力边界，不能在零模块部署中暴露一个运行后才发现 TaskDefinition 缺失的 Tool。
    registrations = _insurance_service_registrations(service)
    vertical_runtime = VerticalServiceRuntime(
        catalog=ServiceCatalog(registrations),
        repository=persistence.service_repository,
        model_factory=create_deerflow_service_model,
    )
    # 两个 Handle 只在完整装配成功后写入。若 ServiceAgent 模型或 Catalog 校验失败，旧
    # 运行时不会被半更新的新 InsuranceService 覆盖。
    # 三个 Handle 在所有对象都构造成功后才安装。教学服务随后会读取同一 persistence，
    # 并用包含三个 Lead 服务的 Catalog 原子替换当前保险目录；启动期间不会处理请求。
    _workflow_persistence_handle.install(persistence)
    _insurance_service_handle.install(service)
    _vertical_service_runtime_handle.install(vertical_runtime)
    return service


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

    _vertical_service_runtime_handle.reset()
    _workflow_persistence_handle.reset()
    _insurance_service_handle.reset()


def get_vertical_service_runtime() -> VerticalServiceRuntime:
    """返回与当前 InsuranceService 同一次生命周期装配的垂直服务运行时。"""

    return _vertical_service_runtime_handle.get()


def initialize_tutorial_service() -> TutorialService:
    """使用同一次 Gateway 启动的 Repository 装配并登记 `TutorialService`。

    `initialize_insurance_service()` 必须先执行并安装 `WorkflowPersistenceBundle`。教学
    服务不读取其中的主体记忆 Repository，但必须复用任务、焦点、副作用和服务状态
    Repository。这样内存模式中的三个垂直服务与 SQL 模式具有一致的状态边界，而不是
    每个服务维护一座互不相通的临时数据库。

    创建完成后，本函数用“客户档案 + 保险方案 + 教学指导”的完整注册集合替换启动期
    暂存的保险目录。没有保留旧 `tutorial_guidance_task` 的双轨入口。
    """

    persistence = _workflow_persistence_handle.get()
    service = TutorialService(
        task_repository=persistence.task_repository,
        task_focus_repository=persistence.task_focus_repository,
        effect_ledger=persistence.effect_ledger,
        workflow_model_factory=create_deerflow_workflow_model,
    )
    insurance_service = _insurance_service_handle.get()
    registrations = _insurance_service_registrations(insurance_service)
    registrations.append(build_tutorial_guidance_service_registration(service))
    vertical_runtime = VerticalServiceRuntime(
        catalog=ServiceCatalog(registrations),
        repository=persistence.service_repository,
        model_factory=create_deerflow_service_model,
    )
    _vertical_service_runtime_handle.install(vertical_runtime)
    return _tutorial_service_handle.install(service)


def get_tutorial_service() -> TutorialService:
    """返回由 Gateway 生命周期初始化的共享 `TutorialService`。

    本函数不会隐式创建内存服务。若 Tool 在 startup 完成前被调用，会得到明确的运行时
    错误，避免生产请求把任务写进无法跨进程恢复的临时 Repository。
    """

    return _tutorial_service_handle.get()


def reset_tutorial_service() -> None:
    """清除教学服务及包含它的统一服务目录，不关闭宿主持有的数据库引擎。

    正常关闭会紧接着调用 `reset_insurance_service()`。单独清理教学服务时也必须先让
    统一 `VerticalServiceRuntime` 失效，否则其 Capability Handler 仍捕获已经从生命周期
    移除的 `TutorialService`，外层 Tool 看起来可用却绕过了 Handle 状态。
    """

    _vertical_service_runtime_handle.reset()
    _tutorial_service_handle.reset()
