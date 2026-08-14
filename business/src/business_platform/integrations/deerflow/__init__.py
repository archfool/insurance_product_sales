"""将业务领域包接入 DeerFlow Gateway 的适配器与公共装配入口。

此子包负责把保险与教学领域服务注册为 Gateway 扩展和 Agent Tool，并挂载现有保险
HTTP Router；同时公开后续垂直领域可复用的 Repository 组合、服务句柄、模型工厂和
工作流 Action dispatcher。它不承载领域规则本身。通过 `get_gateway_extension` 获取
扩展实例后，宿主可在自身生命周期中完成路由挂载、数据库初始化与两个服务的清理。

若这些公共组件只留在保险 ``runtime.py`` 或 Tool 函数内部，新垂直领域仍需复制存储
模式选择、进程生命周期和 Action 参数矩阵。统一从本模块导出后，垂直集成只需保留
自己的启动输入、正式记忆提交和 Tool 说明，领域核心也不会反向依赖 DeerFlow。
"""

from business_platform.integrations.deerflow.extension import (
    BusinessGatewayExtension,
    get_gateway_extension,
)
from business_platform.integrations.deerflow.runtime_support import (
    ServiceHandle,
    WorkflowPersistenceBundle,
    build_workflow_persistence,
    create_deerflow_service_model,
    create_deerflow_workflow_model,
)
from business_platform.integrations.deerflow.service_tools import (
    VerticalServiceErrorArtifact,
    VerticalServiceToolArtifact,
    execute_vertical_service_tool,
    vertical_service_tool_validation_error,
)
from business_platform.integrations.deerflow.workflow_tools import (
    AdvanceTaskHandler,
    StartTaskHandler,
    WorkflowTaskAction,
    execute_workflow_action,
)

__all__ = [
    "AdvanceTaskHandler",
    "BusinessGatewayExtension",
    "ServiceHandle",
    "StartTaskHandler",
    "WorkflowPersistenceBundle",
    "WorkflowTaskAction",
    "VerticalServiceErrorArtifact",
    "VerticalServiceToolArtifact",
    "build_workflow_persistence",
    "create_deerflow_service_model",
    "create_deerflow_workflow_model",
    "execute_workflow_action",
    "execute_vertical_service_tool",
    "get_gateway_extension",
    "vertical_service_tool_validation_error",
]
