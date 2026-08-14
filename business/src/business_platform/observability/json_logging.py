"""业务包的单行 JSON 日志工具。

DeerFlow 宿主继续负责时间、logger 名称和日志级别等固定前缀；
``business_platform`` 的日志正文则统一由本模块生成一个 JSON 对象。这样做可以
让日志采集器从固定前缀后的第一个 ``{`` 开始直接调用 ``json.loads()``，
不必再猜测 ``key=value`` 的边界。

如果没有这一层，客户档案、Tool arguments、Pydantic 错误和 Python 堆栈中的
换行会把一个事件拆成很多物理行，既难以搜索，也容易被日志平台误判为
多个事件。``json_log()`` 会把这些换行编码为 JSON 字符串中的 ``\n``，
而 ``exception_diagnostic()`` 负责把原本会由 ``logger.exception()`` 另行输出的
异常堆栈收进同一个 JSON 字段。
"""

from __future__ import annotations

import json
import traceback
from typing import Any


def json_log(event: str, /, **fields: Any) -> str:
    """把一次业务日志事件编码成稳定的单行 JSON。

    ``event`` 是一个稳定、可搜索的英文事件名；其它关联 ID、模型输入、
    Tool Schema 和错误详情都保持真实 JSON 层级，不再先序列化成嵌套字符串。
    ``default=str`` 是日志边界的最后保护：UUID、datetime 或第三方对象不应因为
    不能直接 JSON 编码，反过来中断业务异常的记录。
    """

    payload = {"event": event, **fields}
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def exception_diagnostic(error: BaseException) -> dict[str, Any]:
    """返回可直接放入 ``json_log()`` 的完整异常现场。

    调用方不再使用 ``logger.exception()`` 或 ``exc_info=True``，因为 logging
    Formatter 会把 traceback 追加到 JSON 之后，破坏“固定前缀后只有一个
    JSON”的契约。本函数把类型、正文、``repr`` 和完整 traceback 都收入
    ``exception`` 对象；JSON 序列化会自动转义堆栈中的换行。
    """

    return {
        "type": type(error).__name__,
        "text": str(error),
        "repr": repr(error),
        "traceback": "".join(
            traceback.format_exception(type(error), error, error.__traceback__)
        ),
    }
