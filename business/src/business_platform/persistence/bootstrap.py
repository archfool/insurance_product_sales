"""业务包独立 Alembic 修订历史的运行时 schema 引导。

宿主应用提供已配置完成的 ``AsyncEngine``。本模块只升级 ``business_platform`` 拥有的
表，并将修订状态写入 ``business_alembic_version``；它绝不读取、写入或接管宿主应用
自己的 Alembic 历史，因此可安全嵌入已有数据库与迁移链。
"""

from __future__ import annotations

import asyncio
import weakref
from pathlib import Path

from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from sqlalchemy.ext.asyncio import AsyncEngine

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
VERSION_TABLE = "business_alembic_version"

_ENGINE_LOCKS: weakref.WeakKeyDictionary[AsyncEngine, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


def _lock_for(engine: AsyncEngine) -> asyncio.Lock:
    """返回与指定引擎关联的进程内锁，不会绑定无关测试事件循环。

    同一引擎的重复启动钩子会串行执行迁移，避免同时升级；弱引用键确保临时测试
    引擎释放后不会被全局锁表长期持有。
    """

    lock = _ENGINE_LOCKS.get(engine)
    if lock is None:
        lock = asyncio.Lock()
        _ENGINE_LOCKS[engine] = lock
    return lock


def _escape_url_for_alembic(url: str) -> str:
    """转义渲染后的 SQLAlchemy URL 中的 ConfigParser 插值标记。"""

    return url.replace("%", "%%")


def get_business_alembic_config(engine: AsyncEngine) -> AlembicConfig:
    """构造以当前已安装业务包为根的进程内 Alembic 配置。

    配置显式指定迁移目录、宿主引擎 URL 和本包独立版本表，避免 Alembic 从当前工作
    目录推断配置后误用宿主应用的 ``alembic.ini`` 或版本历史。
    """

    config = AlembicConfig()
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    config.set_main_option(
        "sqlalchemy.url",
        _escape_url_for_alembic(engine.url.render_as_string(hide_password=False)),
    )
    # 运行时仍以 ``env.py`` 为准；此处重复设置使检查构造后 Config 的工具也能明确
    # 观察到业务包与宿主的版本表隔离。
    config.set_main_option("version_table", VERSION_TABLE)
    return config


def _upgrade(config: AlembicConfig) -> None:
    """同步 Alembic 入口，单独保留以便在线程和测试中隔离调用。"""

    alembic_command.upgrade(config, "head")


async def bootstrap_business_schema(engine: AsyncEngine) -> None:
    """幂等地将业务 schema 升级到本包迁移历史的最新版本。

    Alembic 管理 DDL 和独立版本表，数据库已经处于最新版本时调用为无操作。每引擎
    锁防止同进程的重复生命周期启动并发迁移；``env.py`` 中的 SQLite busy timeout
    则让分别启动的本地进程有机会等待文件锁释放。
    """

    async with _lock_for(engine):
        await asyncio.to_thread(_upgrade, get_business_alembic_config(engine))


# 简短别名方便非 DeerFlow 宿主使用；显式名称则在同时存在宿主与业务两层 schema
# 引导逻辑的启动代码中保留清晰语义。
bootstrap_schema = bootstrap_business_schema

__all__ = [
    "MIGRATIONS_DIR",
    "VERSION_TABLE",
    "bootstrap_business_schema",
    "bootstrap_schema",
    "get_business_alembic_config",
]
