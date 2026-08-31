"""业务包自己的强类型运行配置。

本模块只描述 business 需要哪些配置，不负责读取 DeerFlow 的文件。这样命令行程序、其它
ASGI 宿主或以后独立部署 business 包时，都可以直接构造 ``BusinessPlatformConfig``，不必
依赖 DeerFlow。当前 DeerFlow 接入层会从项目现有 ``config.yaml`` 的 ``business`` 段读取原始
值，再交给这里做完整校验。

如果没有这层，外部 API 的 URL 和超时只能散落在 Handler、环境变量读取或宿主代码中。同一
配置会出现多个默认值，启动时也无法一次发现拼错字段或非法 URL。
"""

from __future__ import annotations

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field


class _ClosedBusinessConfig(BaseModel):
    """所有 business 配置对象共用的封闭边界。

    ``extra="forbid"`` 会让拼错的配置项在启动阶段直接失败。若静默忽略拼写错误，系统可能
    看似读取了新 URL，实际仍在使用另一个默认值，排查外部接口故障会非常困难。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)


class ExistingPolicyApiConfig(_ClosedBusinessConfig):
    """存量保单 HTTP API 的连接配置。

    ``timeout_seconds`` 是一次 HTTP 操作从开始到完整响应读取和 JSON 解析结束的总时限。
    它位于 ``SkillDefinition.handler_timeout_seconds`` 的 Handler 总预算之内，两者不是同一
    配置。当前不定义认证字段；以后拿到真实接口认证合同后再明确增加，不能预造 API Key。
    """

    url: AnyHttpUrl = Field(
        description="客户存量保单快照 HTTP POST 接口的完整 URL。",
    )
    timeout_seconds: float = Field(
        default=30.0,
        gt=0,
        description="一次 HTTP 请求、响应读取和 JSON 解析合计允许的秒数。",
    )


class PlanRecommendationConfig(_ClosedBusinessConfig):
    """保险方案推荐服务使用的外部依赖配置。"""

    existing_policy_api: ExistingPolicyApiConfig


class InsuranceConfig(_ClosedBusinessConfig):
    """保险垂直领域的运行配置。"""

    plan_recommendation: PlanRecommendationConfig


class BusinessPlatformConfig(_ClosedBusinessConfig):
    """项目根 ``config.yaml`` 中 ``business`` 段的完整强类型合同。"""

    insurance: InsuranceConfig


__all__ = [
    "BusinessPlatformConfig",
    "ExistingPolicyApiConfig",
    "InsuranceConfig",
    "PlanRecommendationConfig",
]
