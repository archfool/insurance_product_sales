"""独立业务包拥有的 Alembic 迁移环境。

业务包刻意与宿主应用维护相互独立的修订历史。其版本标记为
``business_alembic_version``，所有受管表均使用 ``business_`` 前缀，因此自动生成和
运行时升级不会接管同一数据库中的 DeerFlow 或 LangGraph 表。
"""

from __future__ import annotations

import asyncio
import logging
from logging.config import fileConfig

from alembic import context
from sqlalchemy.ext.asyncio import create_async_engine

from business_platform.observability.json_logging import json_log
from business_platform.persistence.base import Base
from business_platform.persistence.bootstrap import VERSION_TABLE

BUSINESS_TABLE_PREFIX = "business_"


def include_object(object_, name, type_, reflected, compare_to):  # noqa: ANN001, ARG001
    """将迁移树严格限制在业务包拥有的表及其子对象。

    版本表不参与目标元数据比较；表、索引和约束仅在其所属表具有 ``business_`` 前缀
    时才纳入迁移。该过滤器是与宿主共用数据库时防止自动生成误报的关键边界。
    """

    if name == VERSION_TABLE:
        return False
    if type_ == "table":
        return bool(name and name.startswith(BUSINESS_TABLE_PREFIX))
    parent_table = getattr(object_, "table", None)
    if parent_table is not None:
        return bool(
            parent_table.name and parent_table.name.startswith(BUSINESS_TABLE_PREFIX)
        )
    return True


config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# 导入注册模块可确保无论 Alembic 是直接用于自动生成，还是由运行时引导调用，
# ``Base.metadata`` 都已包含业务包拥有的全部 Row 模型。
try:
    import business_platform.persistence.models as models

    _ = models
except ImportError:
    logging.getLogger(__name__).warning(
        json_log(
            "business_persistence_models_import_failed",
            message=(
                "Could not import business persistence models; "
                "Alembic metadata may be incomplete"
            ),
        )
    )

target_metadata = Base.metadata


def _configure(**kwargs) -> None:
    """以统一的元数据过滤器、批处理模式和独立版本表配置 Alembic 上下文。"""

    context.configure(
        target_metadata=target_metadata,
        render_as_batch=True,
        include_object=include_object,
        version_table=VERSION_TABLE,
        **kwargs,
    )


def run_migrations_offline() -> None:
    """在离线模式下生成 SQL，不建立数据库连接。"""

    _configure(
        url=config.get_main_option("sqlalchemy.url"),
        literal_binds=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection) -> None:  # noqa: ANN001
    """在同步连接上执行迁移事务，供异步引擎的 ``run_sync`` 调用。"""

    _configure(connection=connection)
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    """创建临时异步引擎并在线执行迁移，随后始终释放其连接池。"""

    connectable = create_async_engine(config.get_main_option("sqlalchemy.url"))
    if connectable.url.drivername.startswith("sqlite"):
        from sqlalchemy import event

        @event.listens_for(connectable.sync_engine, "connect")
        def _alembic_sqlite_busy_timeout(dbapi_conn, _record):  # noqa: ANN001
            """为 SQLite 连接设置等待锁释放的超时，降低并发启动立即失败的概率。"""

            cursor = dbapi_conn.cursor()
            try:
                cursor.execute("PRAGMA busy_timeout=30000;")
            finally:
                cursor.close()

    try:
        async with connectable.connect() as connection:
            await connection.run_sync(do_run_migrations)
    finally:
        await connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
