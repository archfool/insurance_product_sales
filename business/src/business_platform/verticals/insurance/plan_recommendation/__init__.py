"""保险方案推荐工作流的公开入口。

本子包只负责方案推荐这一项任务的定义、强类型输出和 Skill 绑定。真实客户档案读写
通过调用方注入的 ``CustomerProfileMemoryModule`` 完成；工作流本身不创建 Repository、
不选择 SQLite/PostgreSQL，也不回退到 ``mock_data.py``。这样可以保证 Gateway、其它
宿主和本地持久化模式始终复用同一条客户档案权限与乐观锁边界。
"""

from business_platform.verticals.insurance.plan_recommendation.workflow import (
    AnnualPremiumBudget,
    CoveragePricingResult,
    PLAN_RECOMMENDATION_PROFILE_REVIEW_STEP_ID,
    PLAN_RECOMMENDATION_PRICING_TASK_NAME,
    PLAN_RECOMMENDATION_TASK_NAME,
    PLAN_RECOMMENDATION_TASK_VERSION,
    build_plan_recommendation_task_registrations,
)

__all__ = [
    "AnnualPremiumBudget",
    "CoveragePricingResult",
    "PLAN_RECOMMENDATION_PROFILE_REVIEW_STEP_ID",
    "PLAN_RECOMMENDATION_PRICING_TASK_NAME",
    "PLAN_RECOMMENDATION_TASK_NAME",
    "PLAN_RECOMMENDATION_TASK_VERSION",
    "build_plan_recommendation_task_registrations",
]
