"""业务包自有的 SQLAlchemy 元数据与独立 schema 引导入口。

``business_platform`` 的表、Alembic 修订历史和版本表均与宿主应用隔离。调用方从此
模块获取 ``Base`` 或 schema 引导函数，无需依赖迁移文件布局；引导 API 采用延迟导入，
从而让只使用领域模型或内存仓储的场景不必加载 Alembic 依赖。
"""

from typing import TYPE_CHECKING

from business_platform.persistence.base import Base

BusinessBase = Base

if TYPE_CHECKING:
    from alembic.config import Config as AlembicConfig
    from sqlalchemy.ext.asyncio import AsyncEngine

    from business_platform.persistence.bootstrap import VERSION_TABLE

    async def bootstrap_business_schema(engine: AsyncEngine) -> None: ...

    async def bootstrap_schema(engine: AsyncEngine) -> None: ...

    def get_business_alembic_config(engine: AsyncEngine) -> AlembicConfig: ...


_BOOTSTRAP_EXPORTS = frozenset(
    {
        "VERSION_TABLE",
        "bootstrap_business_schema",
        "bootstrap_schema",
        "get_business_alembic_config",
    }
)


def __getattr__(name: str):
    """仅在调用方明确请求 schema 引导 API 时才加载 Alembic 模块。

    这避免普通 ORM 模型导入引入迁移运行时，同时仍保持公开 API 的稳定导入路径。
    未列入白名单的属性按标准模块语义抛出 ``AttributeError``。
    """

    if name in _BOOTSTRAP_EXPORTS:
        from business_platform.persistence import bootstrap

        return getattr(bootstrap, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "Base",
    "BusinessBase",
    "VERSION_TABLE",
    "bootstrap_business_schema",
    "bootstrap_schema",
    "get_business_alembic_config",
]
