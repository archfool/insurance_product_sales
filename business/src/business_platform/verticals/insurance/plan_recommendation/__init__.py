"""保险方案推荐 v15 的公开入口。

本包只导出 Service 装配、Task 注册和最终强类型合同需要的稳定对象。旧版本的
``CoveragePricingResult``、``ProfileConflictResolution``、档案 Review Step 和 pricing
Subworkflow 常量已经随断代升级删除；继续导出它们会让其它模块误以为旧任务仍可恢复。
"""

from business_platform.verticals.insurance.plan_recommendation.existing_policy_api import (
    ExistingPolicySnapshotSource,
    ExistingPolicySourceError,
    HttpExistingPolicySnapshotSource,
)
from business_platform.verticals.insurance.plan_recommendation.models import (
    AdjustedInsurancePlanResult,
    AnnualPremiumBudget,
    CustomerContextAnswerBatch,
    FinalInsurancePlanDeliverable,
    ObjectiveInsurancePlanResult,
    PlanRecommendationTaskInputV15,
)
from business_platform.verticals.insurance.plan_recommendation.workflow import (
    PLAN_RECOMMENDATION_OBJECTIVE_RESULT_STEP_ID,
    PLAN_RECOMMENDATION_OBJECTIVE_TASK_NAME,
    PLAN_RECOMMENDATION_RESULT_STEP_ID,
    PLAN_RECOMMENDATION_SUBJECTIVE_RESULT_STEP_ID,
    PLAN_RECOMMENDATION_SUBJECTIVE_TASK_NAME,
    PLAN_RECOMMENDATION_TASK_NAME,
    PLAN_RECOMMENDATION_TASK_VERSION,
    build_objective_plan_task_definition,
    build_plan_recommendation_task_definition,
    build_plan_recommendation_task_registrations,
    build_subjective_plan_task_definition,
)

__all__ = [
    "PLAN_RECOMMENDATION_OBJECTIVE_RESULT_STEP_ID",
    "PLAN_RECOMMENDATION_OBJECTIVE_TASK_NAME",
    "PLAN_RECOMMENDATION_RESULT_STEP_ID",
    "PLAN_RECOMMENDATION_SUBJECTIVE_RESULT_STEP_ID",
    "PLAN_RECOMMENDATION_SUBJECTIVE_TASK_NAME",
    "PLAN_RECOMMENDATION_TASK_NAME",
    "PLAN_RECOMMENDATION_TASK_VERSION",
    "AdjustedInsurancePlanResult",
    "AnnualPremiumBudget",
    "CustomerContextAnswerBatch",
    "ExistingPolicySnapshotSource",
    "ExistingPolicySourceError",
    "FinalInsurancePlanDeliverable",
    "HttpExistingPolicySnapshotSource",
    "ObjectiveInsurancePlanResult",
    "PlanRecommendationTaskInputV15",
    "build_objective_plan_task_definition",
    "build_plan_recommendation_task_definition",
    "build_plan_recommendation_task_registrations",
    "build_subjective_plan_task_definition",
]
