"""保险销售、可插拔主体记忆与家庭保障检视领域的公开入口。

本子包包含可选客户档案模块、外部数据适配端口、保障检视工作流和应用服务。领域层
只定义保险业务事实与流程，不解析 HTTP 请求、不鉴权，也不直接依赖 DeerFlow；宿主
通过集成层提供所有者身份、仓储实现、记忆模块启动装配和生命周期管理。
"""

from business_platform.verticals.insurance.models import (
    CoverageDimension,
    CoverageNeedAmounts,
    CoverageNeeds,
    CustomerProfile,
)
from business_platform.verticals.insurance.plan_recommendation import (
    PLAN_RECOMMENDATION_TASK_NAME,
    PLAN_RECOMMENDATION_TASK_VERSION,
)
from business_platform.verticals.insurance.profile import CustomerProfileMemoryModule
from business_platform.verticals.insurance.service import InsuranceService

__all__ = [
    "CoverageDimension",
    "CoverageNeedAmounts",
    "CoverageNeeds",
    "CustomerProfile",
    "CustomerProfileMemoryModule",
    "InsuranceService",
    "PLAN_RECOMMENDATION_TASK_NAME",
    "PLAN_RECOMMENDATION_TASK_VERSION",
]
