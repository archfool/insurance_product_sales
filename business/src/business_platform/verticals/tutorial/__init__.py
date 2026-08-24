"""文章写作教学工作流和应用服务的公开入口。

`workflow` 模块声明版本化 DAG、Skill 和 Dispatch；`TutorialService` 把这些定义连接到
宿主提供的 Repository 与 `WorkflowModelFactory`，供 DeerFlow Tool、脚本或其它宿主
统一启动和推进任务。通过本包导出稳定入口，可以避免集成层深入依赖工作流文件内部的
辅助 Model 和 Handler。
"""

from business_platform.verticals.tutorial.constants import (
    TUTORIAL_TASK_CODE,
    TUTORIAL_TASK_DOMAIN,
    TUTORIAL_TASK_NAME,
    TUTORIAL_VERSION,
    TUTORIAL_WORKFLOW_NAMESPACE,
)
from business_platform.verticals.tutorial.service import TutorialService
from business_platform.verticals.tutorial.vertical_service import (
    TUTORIAL_GUIDANCE_PRIMARY_CAPABILITY_ID,
    TUTORIAL_GUIDANCE_PRIMARY_CAPABILITY_VERSION,
    TUTORIAL_GUIDANCE_SERVICE_ID,
    TUTORIAL_GUIDANCE_SERVICE_VERSION,
    TUTORIAL_GUIDANCE_TARGET_POLICY,
    TutorialGuidanceCapabilityInput,
    TutorialGuidanceCapabilityOutput,
    build_tutorial_guidance_service_registration,
)

__all__ = [
    "TUTORIAL_TASK_CODE",
    "TUTORIAL_TASK_DOMAIN",
    "TUTORIAL_TASK_NAME",
    "TUTORIAL_VERSION",
    "TUTORIAL_WORKFLOW_NAMESPACE",
    "TUTORIAL_GUIDANCE_PRIMARY_CAPABILITY_ID",
    "TUTORIAL_GUIDANCE_PRIMARY_CAPABILITY_VERSION",
    "TUTORIAL_GUIDANCE_SERVICE_ID",
    "TUTORIAL_GUIDANCE_SERVICE_VERSION",
    "TUTORIAL_GUIDANCE_TARGET_POLICY",
    "TutorialService",
    "TutorialGuidanceCapabilityInput",
    "TutorialGuidanceCapabilityOutput",
    "build_tutorial_guidance_service_registration",
]
