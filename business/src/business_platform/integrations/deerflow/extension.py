"""业务垂直服务接入 DeerFlow Gateway 的统一生命周期适配器。

本模块是 ``business-domain`` 中唯一感知 DeerFlow Gateway 进程的边界层。
保险和教学领域核心因此无需依赖 Gateway，仍可被脚本或其他 ASGI 宿主复用。当宿主
完成数据库引擎初始化后，扩展才会挂载现有保险 HTTP Router、执行业务库迁移并组装
两个服务；这样可避免在模块导入阶段过早连接或初始化数据库。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from business_platform.integrations.deerflow.configuration import (
    load_business_platform_config,
)
from business_platform.integrations.deerflow.router import router
from business_platform.integrations.deerflow.runtime import (
    initialize_insurance_service,
    initialize_tutorial_service,
    reset_insurance_service,
    reset_tutorial_service,
)

if TYPE_CHECKING:
    from business_platform.verticals.insurance.service import InsuranceService
    from business_platform.verticals.tutorial.service import TutorialService


class BusinessGatewayExtension:
    """在 DeerFlow Gateway 中挂载并运行全部业务垂直服务。

    方法名称刻意遵循 DeerFlow 的精简 Gateway 扩展协议。服务不会在模块导入时
    创建：内存模式的嵌入式客户端使用内存 Repository；SQL Gateway 则会先执行本业务
    包自己的迁移链，再依次创建共享的 `InsuranceService` 和 `TutorialService`。

    如果每个服务分别注册一个 entry point，业务迁移和 Router 挂载可能被重复执行；
    使用一个 `BusinessGatewayExtension` 可以统一启动顺序和失败回滚，同时让两个服务
    仍各自拥有独立 `ServiceHandle` 与 `WorkflowEngine`。
    """

    _MOUNTED_STATE_ATTRIBUTE = "_business_platform_router_mounted"

    def mount(self, app: FastAPI) -> None:
        """将保险 HTTP 路由挂载到 Gateway 应用，且同一应用只挂载一次。

        Gateway 的扩展钩子在重载或组合式启动时可能被重复调用。挂载标记保存在
        ``app.state`` 上，因此同一 ``FastAPI`` 实例不会重复注册端点，避免产生
        重复路由和不确定的匹配顺序。
        """

        if getattr(app.state, self._MOUNTED_STATE_ATTRIBUTE, False):
            return
        app.include_router(router)
        setattr(app.state, self._MOUNTED_STATE_ATTRIBUTE, True)

    @staticmethod
    def _engine_for(session_factory: async_sessionmaker[AsyncSession]) -> AsyncEngine:
        """从会话工厂解析宿主的异步引擎，而不依赖 DeerFlow 的内部实现。

        迁移需要 ``AsyncEngine``，而扩展协议只传入异步会话工厂。这里兼容常规
        ``async_sessionmaker`` 公开的 ``bind`` 属性，以及 SQLAlchemy 在 ``kw``
        中保存绑定对象的形式，以便该适配器也能嵌入其他 ASGI 宿主。
        """

        # 常规 async_sessionmaker 通常在 ``kw`` 中保存 bind。若替代会话工厂
        # 提供 ``bind`` 属性，则优先使用该更直观的接口，以降低对具体实现的耦合。
        engine: Any = getattr(session_factory, "bind", None)
        if engine is None:
            options = getattr(session_factory, "kw", None)
            if options is not None:
                engine = options.get("bind")
        if engine is None:
            raise RuntimeError(
                "business extension requires a bound AsyncEngine for SQL persistence"
            )
        return cast(AsyncEngine, engine)

    async def startup(
        self, session_factory: async_sessionmaker[AsyncSession] | None
    ) -> tuple[InsuranceService, TutorialService]:
        """初始化业务表结构，再创建两个进程内共享垂直服务。

        ``None`` 是 DeerFlow 明确传递的内存后端信号：此时跳过 SQL 迁移，并选择
        内存 Repository，以保持调试与嵌入式客户端行为。提供会话工厂时则先确保业务
        schema 已就绪，避免任一服务在表尚未创建时处理请求。
        """

        # 业务配置在任何数据库迁移和服务句柄安装之前一次性完成校验。配置错误属于
        # 启动问题，不应让 Gateway 先改数据库，再在 M2 第一次发请求时才暴露。
        business_config = load_business_platform_config()
        if session_factory is not None:
            # 延迟导入使未启用 DeerFlow/Gateway 集成的调用路径仍可只使用可移植的
            # 领域包，而无需加载持久化启动逻辑。
            from business_platform.persistence.bootstrap import (
                bootstrap_business_schema,
            )

            await bootstrap_business_schema(self._engine_for(session_factory))
        insurance_service = initialize_insurance_service(
            session_factory,
            business_config=business_config,
        )
        try:
            # `initialize_insurance_service()` 已经按本次 Gateway 模式创建并安装一份
            # `WorkflowPersistenceBundle`。教学服务必须复用它，不能再次根据同一个
            # `session_factory` 另建内存 Repository；因此第二阶段不再接收存储参数。
            tutorial_service = initialize_tutorial_service()
        except Exception:
            # Gateway loader 只有在 `startup()` 整体成功后才会把扩展加入已启动列表。
            # 因此第二个服务失败时必须在本方法内回滚第一个 Handle，否则 shutdown
            # 不会回调当前扩展，进程会残留一个看似可用但启动流程已经失败的服务。
            reset_insurance_service()
            raise
        return insurance_service, tutorial_service

    async def shutdown(self) -> None:
        """在宿主关闭数据库引擎前，反向清理两个服务句柄。

        先清理后初始化的 `TutorialService`，再清理 `InsuranceService`。Handle 清理
        不关闭数据库引擎；引擎继续由宿主管理。
        """

        reset_tutorial_service()
        reset_insurance_service()

    async def initialize_embedded(
        self,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
    ) -> tuple[InsuranceService, TutorialService]:
        """为 DeerFlow 的嵌入式或调试运行时初始化扩展。

        未传入会话工厂时，调用会沿用 ``startup`` 的内存模式语义。
        """

        return await self.startup(session_factory)

    async def reset_embedded(self) -> None:
        """释放 :meth:`initialize_embedded` 创建的进程内共享状态。"""

        await self.shutdown()


_gateway_extension = BusinessGatewayExtension()


def get_gateway_extension() -> BusinessGatewayExtension:
    """供 DeerFlow Gateway 扩展加载器调用的入口工厂。

    返回模块级单例，确保挂载标记和服务生命周期在当前进程内保持一致。
    """

    return _gateway_extension


__all__ = ["BusinessGatewayExtension", "get_gateway_extension"]
