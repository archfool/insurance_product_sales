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
    CustomerProfileFacts,
)
from business_platform.verticals.insurance.customer_profile_service import (
    ActiveCustomerProfileReview,
    AllowCustomerProfileWritePolicy,
    CustomerProfileDraftView,
    CustomerProfileReader,
    CustomerProfileRecord,
    CustomerProfileService,
    CustomerProfileStore,
    CustomerProfileWriteBlockedError,
    CustomerProfileWriteContext,
    CustomerProfileWriteOperation,
    CustomerProfileWritePolicy,
    CustomerProfileWritePurpose,
    CustomerProfileWriter,
    INSURANCE_CUSTOMER_PROFILE_SERVICE_ID,
    build_customer_profile_service_registration,
)
from business_platform.verticals.insurance.plan_recommendation import (
    PLAN_RECOMMENDATION_TASK_NAME,
    PLAN_RECOMMENDATION_TASK_VERSION,
)
from business_platform.verticals.insurance.profile import CustomerProfileMemoryModule
from business_platform.verticals.insurance.service import InsuranceService

__all__ = [
    "ActiveCustomerProfileReview",
    "AllowCustomerProfileWritePolicy",
    "CoverageDimension",
    "CoverageNeedAmounts",
    "CoverageNeeds",
    "CustomerProfile",
    "CustomerProfileFacts",
    "CustomerProfileDraftView",
    "CustomerProfileMemoryModule",
    "CustomerProfileReader",
    "CustomerProfileRecord",
    "CustomerProfileService",
    "CustomerProfileStore",
    "CustomerProfileWriteBlockedError",
    "CustomerProfileWriteContext",
    "CustomerProfileWriteOperation",
    "CustomerProfileWritePolicy",
    "CustomerProfileWritePurpose",
    "CustomerProfileWriter",
    "INSURANCE_CUSTOMER_PROFILE_SERVICE_ID",
    "InsuranceService",
    "PLAN_RECOMMENDATION_TASK_NAME",
    "PLAN_RECOMMENDATION_TASK_VERSION",
    "build_customer_profile_service_registration",
]
