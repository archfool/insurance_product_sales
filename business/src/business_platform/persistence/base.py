"""带通用 ``to_dict`` 支持的业务包 SQLAlchemy 声明式基类。

所有由业务包拥有的 ORM 模型均继承此 ``Base``。它通过 SQLAlchemy 的映射检查提供
通用序列化能力，因此每个 Row 模型不必重复实现字段枚举逻辑。LangGraph 的检查点表
不属于此元数据，也绝不由本包的迁移历史管理。
"""

from __future__ import annotations

from functools import cache

from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import DeclarativeBase


@cache
def _column_keys(cls: type) -> tuple[str, ...]:
    """按映射器顺序返回 ORM 类的列键，并按类缓存结果。

    ``to_dict`` 和 ``__repr__`` 可能在一次事件列表序列化中对多行反复调用。列映射在
    类定义后保持固定，因此以类为键缓存 SQLAlchemy 反射结果既避免重复开销，也不会
    因实例数据变化而失效。
    """
    return tuple(c.key for c in sa_inspect(cls).mapper.column_attrs)


class Base(DeclarativeBase):
    """所有业务包 ORM 模型的共同基类。

    基类通过映射列检查提供 ``to_dict``，并提供展示所有列值的统一 ``__repr__``。
    它只处理已映射列，不会触发关联对象遍历或加载关系，因此适合调试与受控的值对象
    转换；对外 API 仍应优先使用显式 Pydantic 模型。
    """

    def to_dict(self, *, exclude: set[str] | None = None) -> dict:
        """将 ORM 实例的已映射列转换为普通字典。

        使用 :func:`_column_keys` 的缓存结果，不读取关联属性。``exclude`` 可用于在
        日志或返回值中省略敏感列；它仅影响本次返回，不会修改实例或数据库。
        """
        keys = _column_keys(type(self))
        if exclude:
            return {k: getattr(self, k) for k in keys if k not in exclude}
        return {k: getattr(self, k) for k in keys}

    def __repr__(self) -> str:
        cols = ", ".join(f"{k}={getattr(self, k)!r}" for k in _column_keys(type(self)))
        return f"{type(self).__name__}({cols})"
