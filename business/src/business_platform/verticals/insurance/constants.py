"""保险垂直领域的 Workflow 命名空间与运行时任务领域常量。

``INSURANCE_WORKFLOW_NAMESPACE`` 用于定位保险包发布的 ``TaskDefinition``；
``INSURANCE_TASK_DOMAIN`` 用于隔离一次实际运行的 ``TaskInstance``。当前两个值都为
``insurance``，但语义刻意分开：保险 Workflow 将来调用 ``common`` 命名空间中的公共
Subworkflow 时，child 的 ``workflow_namespace`` 会是 ``common``，而 ``task_domain``
仍继承为 ``insurance``。若把两个概念合并，公共 Workflow 要么无法复用，要么会从
保险任务树的领域过滤结果中消失。
"""

from __future__ import annotations

INSURANCE_WORKFLOW_NAMESPACE = "insurance"
INSURANCE_TASK_DOMAIN = "insurance"

# 保险 Workflow 可以调用同命名空间定义；该方向由框架默认允许。这里额外声明对
# ``common`` 的单向依赖，为未来公共 Subworkflow 留出稳定边界，同时不允许 common
# 自动反向依赖保险。
INSURANCE_WORKFLOW_NAMESPACE_DEPENDENCIES: dict[str, frozenset[str]] = {
    INSURANCE_WORKFLOW_NAMESPACE: frozenset({"common"}),
}

__all__ = [
    "INSURANCE_TASK_DOMAIN",
    "INSURANCE_WORKFLOW_NAMESPACE",
    "INSURANCE_WORKFLOW_NAMESPACE_DEPENDENCIES",
]
