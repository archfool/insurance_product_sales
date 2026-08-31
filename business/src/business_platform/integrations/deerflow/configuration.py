"""把 DeerFlow 的 ``config.yaml`` 投影成 business 的强类型配置。

只有这个 DeerFlow 接入文件知道宿主使用 ``get_app_config()``。保险领域、Workflow 和公共 HTTP
模块都只接收 ``BusinessPlatformConfig`` 或更小的配置对象，不反向依赖 DeerFlow 配置实现。
这样既复用了项目现有配置体系，也没有修改 DeerFlow 的配置 Model 或加载器。
"""

from __future__ import annotations

from deerflow.config import get_app_config
from pydantic import ValidationError

from business_platform.configuration import BusinessPlatformConfig


def load_business_platform_config() -> BusinessPlatformConfig:
    """读取并校验项目根配置中的 ``business`` 段。

    DeerFlow 的 ``AppConfig`` 明确允许扩展根字段，因此 ``business`` 会保存在
    ``model_extra``。缺少配置或字段无效时必须让 Gateway 启动失败，不能把 URL 静默替换成
    localhost，也不能等到第一个 Workflow 运行后才发现配置不存在。
    """

    app_config = get_app_config()
    raw_business = (app_config.model_extra or {}).get("business")
    if raw_business is None:
        raise RuntimeError(
            "config.yaml 缺少 business 配置段，无法装配保险方案存量保单 API"
        )
    try:
        return BusinessPlatformConfig.model_validate(raw_business)
    except ValidationError as error:
        # 保留 Pydantic 原始异常作为 cause，启动日志可以看到精确字段路径；外层正文只说明
        # 这是 business 配置错误，避免被误判成数据库或 Workflow Catalog 初始化失败。
        raise RuntimeError("config.yaml 的 business 配置不合法") from error


__all__ = ["load_business_platform_config"]
