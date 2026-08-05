"""外部客户/保险数据服务的领域端口与确定性 Mock 适配器。

领域服务只依赖本模块定义的抽象端口，不直接调用 HTTP SDK 或供应商 API。真实适配器
应负责鉴权、传输、字段映射和错误归一化，再返回可由客户档案服务应用的 JSON
Pointer 补丁；这使外部系统替换不会扩散到保障检视工作流。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any


class CustomerDataAdapter(ABC):
    """将外部服务响应转换为可校验的客户档案 JSON Pointer 补丁。

    返回值不能直接绕过 ``CustomerProfileMemoryModule`` 写入档案。调用方应使用
    ``AUTHORITATIVE_API`` 来源和当前版本提交补丁，以保留字段来源、并发控制和
    完整 Schema 校验。
    """

    @abstractmethod
    async def fetch_profile_patch(
        self, *, owner_id: str, customer_id: str
    ) -> dict[str, Any]:
        """获取指定所有者客户的外部事实补丁，不返回或伪造其他所有者的数据。"""

        ...


class MockCustomerDataAdapter(CustomerDataAdapter):
    """在真实 HTTP 契约可用前使用的无网络 Adapter。

    Adapter 默认返回空 Patch，而不是合成事实；Mock 客户记录必须通过
    `mock_data.py` 显式创建。这样可以避免调用方把 Adapter 的回退数据
    误认为权威来源。
    """

    async def fetch_profile_patch(
        self, *, owner_id: str, customer_id: str
    ) -> dict[str, Any]:  # noqa: ARG002
        """稳定返回空补丁，明确表示当前演示环境没有外部权威数据可合并。"""

        return {}
