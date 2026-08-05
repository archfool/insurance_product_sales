"""保险家庭保障检视的公开 API。

本包将版本化参数、确定性六维计算器和可恢复工作流注册项组合为完整能力。计算由
``calculator.py`` 消费不可变输入快照；客户版与内部版报告则由 ``WorkflowAgent``
为各自 Skill 绑定唯一 Tool 后直接生成并持久化。此入口不再导出 Python 报告渲染器，
避免调用方绕过工作流的 Tool Schema、任务隔离与客户/内部信息边界。
"""

from business_platform.verticals.insurance.coverage_review.calculator import (
    calculate_coverage_review,
)
from business_platform.verticals.insurance.coverage_review.models import (
    CoverageDimension,
    CoverageReviewResult,
    DimensionAssessment,
    DimensionStatus,
    ScenarioAssessment,
)
from business_platform.verticals.insurance.coverage_review.parameters import (
    CoverageReviewParameters,
    ParameterStatus,
    ScenarioParameters,
    build_draft_parameters,
)
from business_platform.verticals.insurance.coverage_review.workflow import (
    COVERAGE_REVIEW_SKILL_VERSION,
    COVERAGE_REVIEW_TASK_NAME,
    COVERAGE_REVIEW_TASK_VERSION,
    build_coverage_review_skill_bindings,
    build_coverage_review_task_definition,
    build_coverage_review_task_registration,
)

__all__ = [
    "CoverageDimension",
    "COVERAGE_REVIEW_SKILL_VERSION",
    "COVERAGE_REVIEW_TASK_NAME",
    "COVERAGE_REVIEW_TASK_VERSION",
    "CoverageReviewParameters",
    "CoverageReviewResult",
    "DimensionAssessment",
    "DimensionStatus",
    "ParameterStatus",
    "ScenarioAssessment",
    "ScenarioParameters",
    "build_draft_parameters",
    "build_coverage_review_skill_bindings",
    "build_coverage_review_task_definition",
    "build_coverage_review_task_registration",
    "calculate_coverage_review",
]
