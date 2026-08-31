"""可供所有业务领域复用的异步 JSON HTTP 通信层。

本模块只解决 HTTP 层的共同问题：总超时、连接错误、状态码、响应大小和 JSON 解析。它不知道
客户、保单、产品或任何保险字段，也不会把一个领域的错误码硬编码进公共层。领域 Adapter 必须
在拿到 ``JsonHttpResponse`` 后继续完成自己的身份、字段和业务校验。

如果每个 Workflow Handler 直接创建 HTTP 客户端，超时、重试、响应大小和错误分类会逐渐出现
多套实现。这个公共层统一规定“不自动重试”和“完整读取后才返回”，使外部调用是否已经发生
始终可以由上层保守判断。它不会记录请求 Header，避免 Authorization、Cookie 或 API Key 等
平台秘密误入普通日志。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any

import httpx

DEFAULT_MAX_JSON_RESPONSE_BYTES = 5 * 1024 * 1024


class JsonHttpError(RuntimeError):
    """所有公共 JSON HTTP 错误的基类。"""


class JsonHttpUnavailableError(JsonHttpError):
    """连接、DNS、传输或超时导致无法取得确定响应。"""


class JsonHttpRequestEncodingError(JsonHttpError):
    """调用方给出的 JSON 请求对象无法编码。"""


class JsonHttpStatusError(JsonHttpError):
    """HTTP 服务返回 2xx 之外的明确状态码。

    ``response_body`` 保存完整响应正文，供最接近领域边界的诊断日志还原现场。领域层生成的
    ``WorkflowFailure`` 只能保存短错误摘要，不能把整份客户数据复制进去。
    """

    def __init__(self, *, status_code: int, response_body: str) -> None:
        super().__init__(f"JSON HTTP 服务返回非成功状态码 {status_code}")
        self.status_code = status_code
        self.response_body = response_body


class JsonHttpResponseTooLargeError(JsonHttpError):
    """响应超过公共客户端允许的最大字节数。"""

    def __init__(self, *, maximum_bytes: int, received_bytes: int) -> None:
        super().__init__(
            f"JSON HTTP 响应超过 {maximum_bytes} 字节，已读取 {received_bytes} 字节"
        )
        self.maximum_bytes = maximum_bytes
        self.received_bytes = received_bytes


class JsonHttpInvalidResponseError(JsonHttpError):
    """2xx 响应不是合法 JSON。"""

    def __init__(self, *, response_body: str) -> None:
        super().__init__("JSON HTTP 服务返回的成功响应不是合法 JSON")
        self.response_body = response_body


@dataclass(frozen=True, slots=True)
class JsonHttpResponse:
    """公共层已经确认成功并解析完成的 JSON 响应。

    ``data`` 仍然是普通 JSON 值，因为公共层不知道领域 Schema；领域 Adapter 必须立即把它
    转成封闭 Pydantic Model，不能把该任意对象直接暴露给 WorkflowAgent。
    """

    status_code: int
    data: Any
    response_body: str


class AsyncJsonHttpClient:
    """发送无自动重试的异步 JSON HTTP 请求。

    每次调用创建并关闭一个 ``httpx.AsyncClient``。当前业务每个新 Workflow 只读取一次存量
    保单，这种生命周期可以避免在 Gateway shutdown 时额外维护连接池关闭顺序。以后若高频 API
    确实需要连接复用，应在宿主生命周期中显式管理客户端，而不能悄悄留下未关闭的全局连接池。
    """

    def __init__(
        self,
        *,
        maximum_response_bytes: int = DEFAULT_MAX_JSON_RESPONSE_BYTES,
    ) -> None:
        if maximum_response_bytes <= 0:
            raise ValueError("maximum_response_bytes must be positive")
        self._maximum_response_bytes = maximum_response_bytes

    async def post_json(
        self,
        *,
        url: str,
        json_body: object,
        timeout_seconds: float,
    ) -> JsonHttpResponse:
        """发送一个 POST JSON 请求并返回完整解析结果。

        ``asyncio.timeout`` 包住客户端创建、连接、发送、响应读取和 JSON 解析，因此这里的
        ``timeout_seconds`` 是一次操作的总时限。``httpx.Timeout`` 同时防止某个底层读写阶段
        长时间占用连接。两层使用同一值，但只有外层定义完整操作预算。
        """

        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        try:
            async with asyncio.timeout(timeout_seconds):
                return await self._post_json_once(
                    url=url,
                    json_body=json_body,
                    timeout_seconds=timeout_seconds,
                )
        except TimeoutError as error:
            raise JsonHttpUnavailableError("JSON HTTP 请求超过总时限") from error
        except httpx.TimeoutException as error:
            raise JsonHttpUnavailableError("JSON HTTP 请求在传输阶段超时") from error
        except httpx.RequestError as error:
            raise JsonHttpUnavailableError("JSON HTTP 请求无法完成传输") from error
        except (TypeError, ValueError) as error:
            # httpx 在真正发出网络请求前会用标准库 json 编码请求体。该阶段失败说明调用方
            # 构造的对象不合法，不能归类为外部服务不可用，也不能自动重试。
            raise JsonHttpRequestEncodingError("JSON HTTP 请求体无法编码") from error

    async def _post_json_once(
        self,
        *,
        url: str,
        json_body: object,
        timeout_seconds: float,
    ) -> JsonHttpResponse:
        """执行一次真实 HTTP 调用；本方法没有重试分支。"""

        timeout = httpx.Timeout(timeout_seconds)
        async with (
            httpx.AsyncClient(
                timeout=timeout,
                follow_redirects=False,
            ) as client,
            client.stream(
                "POST",
                url,
                json=json_body,
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                },
            ) as response,
        ):
            body = await self._read_limited_body(response)
            response_text = body.decode("utf-8", errors="replace")
            if not 200 <= response.status_code < 300:
                raise JsonHttpStatusError(
                    status_code=response.status_code,
                    response_body=response_text,
                )
            try:
                # ``json.loads`` 接收 bytes 并按 JSON 标准处理 UTF-8/16/32 与 BOM；错误
                # 正文另用替换模式解码，只服务于诊断，不会成为成功业务数据。
                parsed = json.loads(body)
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise JsonHttpInvalidResponseError(
                    response_body=response_text
                ) from error
            return JsonHttpResponse(
                status_code=response.status_code,
                data=parsed,
                response_body=response_text,
            )

    async def _read_limited_body(self, response: httpx.Response) -> bytes:
        """流式读取响应，并在超过上限时立即停止。"""

        content_length = response.headers.get("content-length")
        if content_length is not None:
            try:
                declared_length = int(content_length)
            except ValueError:
                # 错误的 Content-Length 不作为业务响应依据；真实读取循环仍会执行字节上限。
                declared_length = None
            if (
                declared_length is not None
                and declared_length > self._maximum_response_bytes
            ):
                raise JsonHttpResponseTooLargeError(
                    maximum_bytes=self._maximum_response_bytes,
                    received_bytes=declared_length,
                )

        chunks = bytearray()
        async for chunk in response.aiter_bytes():
            chunks.extend(chunk)
            if len(chunks) > self._maximum_response_bytes:
                raise JsonHttpResponseTooLargeError(
                    maximum_bytes=self._maximum_response_bytes,
                    received_bytes=len(chunks),
                )
        return bytes(chunks)


__all__ = [
    "DEFAULT_MAX_JSON_RESPONSE_BYTES",
    "AsyncJsonHttpClient",
    "JsonHttpError",
    "JsonHttpInvalidResponseError",
    "JsonHttpRequestEncodingError",
    "JsonHttpResponse",
    "JsonHttpResponseTooLargeError",
    "JsonHttpStatusError",
    "JsonHttpUnavailableError",
]
