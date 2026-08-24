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


def model_response_diagnostic(response: Any) -> dict[str, Any]:
    """把一次 LLM 原始返回完整投影为可写入 JSON 日志的对象。

    `ServiceAgent`、`WorkflowAgent` 和 `AIEvaluator` 都通过 LangChain 的模型抽象调用
    Provider，但测试替身或其它宿主也可能返回不同的对象类型。如果每个调用点分别判断
    `AIMessage`、`BaseModel` 和普通 Python 对象，日志字段会逐渐不一致，排障时就无法用
    同一种方式查询所有模型返回。本函数因此提供统一的只读日志边界：优先调用对象公开的
    `model_dump(mode="python")` 保留全部结构；没有该接口或序列化失败时，再保存完整
    `repr()`，并保留序列化异常。

    本函数只负责观测，返回值不能进入 Tool 参数解析、Pydantic 校验、协议修复或 Handler。
    即使 `model_dump()` 失败，也不能让日志代码中断已经完成的模型调用，所以失败分支会
    退回 `repr()`。这里按照已经确认的“完整原始返回”方案不截断正文、Tool arguments 或
    metadata；日志会包含业务数据，部署环境必须限制读取权限、保存时长和外发范围。
    """

    response_type = type(response)
    diagnostic: dict[str, Any] = {
        "type": f"{response_type.__module__}.{response_type.__qualname__}",
    }
    try:
        model_dump = getattr(response, "model_dump", None)
    except Exception as exc:
        # 第三方对象也可以把 `model_dump` 实现成会抛错的动态属性。属性读取仍属于日志
        # 投影，不属于模型协议；记录后继续使用 `repr()`，不能改变调用主流程。
        model_dump = None
        diagnostic["model_dump_access_exception"] = exception_diagnostic(exc)
    if callable(model_dump):
        try:
            diagnostic["serialization"] = "model_dump"
            diagnostic["data"] = model_dump(mode="python")
            return diagnostic
        except Exception as exc:
            # 某些宿主自定义返回对象虽然暴露 `model_dump()`，内部字段却可能不能完成
            # 序列化。模型调用本身已经成功，不能因为诊断失败把成功响应改写成 Provider
            # 异常；同时保留异常可以让开发者区分“模型返回异常”与“日志投影异常”。
            diagnostic["model_dump_exception"] = exception_diagnostic(exc)

    diagnostic["serialization"] = "repr"
    try:
        diagnostic["data"] = repr(response)
    except Exception as exc:
        # `repr()` 按 Python 约定通常不会失败，但第三方对象可以覆盖它。最后一道围栏仍然
        # 只记录诊断异常，不向模型调用主流程抛出新的错误。
        diagnostic["data"] = None
        diagnostic["repr_exception"] = exception_diagnostic(exc)
    return diagnostic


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
