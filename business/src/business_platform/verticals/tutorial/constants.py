"""教学指导垂直领域的稳定标识符。

本模块集中定义 `TaskDefinition` 注册、`TutorialService` 运行时隔离和 Lead Agent Tool
启动校验共同使用的常量。`workflow.py` 负责声明 DAG，`service.py` 负责创建和推进
`TaskInstance`，DeerFlow 集成层负责验证 `TUTORIAL_TASK_CODE`；三层都从这里读取同一
份值，避免字符串分别演化。

如果缺少这个集中契约，工作流可能注册在一个 `workflow_namespace`，而
`TutorialService` 却从另一个命名空间启动；Tool 也可能用与服务不一致的教学任务编码。
这类错误通常只能在运行时表现为定义找不到或错误任务被启动，因此应在代码中保持单一
来源。
"""

from __future__ import annotations

# `TUTORIAL_WORKFLOW_NAMESPACE` 用于 `WorkflowCatalog` 中的定义定位；
# `TUTORIAL_TASK_DOMAIN` 用于 Repository 查询和所有者范围内的运行实例隔离。当前两者
# 都采用 "tutorial"，但语义不能混用：前者回答“使用哪张 DAG”，后者回答“实例属于
# 哪个垂直服务”。
TUTORIAL_WORKFLOW_NAMESPACE = "tutorial"
TUTORIAL_TASK_DOMAIN = "tutorial"

# 三个任务名与 `TUTORIAL_VERSION` 共同构成持久化恢复契约。当前版本只注册新定义，
# 不为移动前的模块路径或旧版本创建兼容别名。
TUTORIAL_TASK_NAME = "tutorial-write-article"
EDITORIAL_REVIEW_TASK_NAME = "tutorial-editorial-review"
ARCHIVE_TASK_NAME = "tutorial-archive-article"
TUTORIAL_VERSION = "3"

# `TUTORIAL_TASK_CODE` 只用于 Lead Agent Tool 的显式启动门槛，不属于文章业务输入，
# 不会写入 `ArticleTaskInput` 或 `TaskInstance.input_data`。要求用户说出完整编码可以
# 显著降低普通“帮我写文章”请求误触发教学工作流的概率。
TUTORIAL_TASK_CODE = "10086"

__all__ = [
    "ARCHIVE_TASK_NAME",
    "EDITORIAL_REVIEW_TASK_NAME",
    "TUTORIAL_TASK_CODE",
    "TUTORIAL_TASK_DOMAIN",
    "TUTORIAL_TASK_NAME",
    "TUTORIAL_VERSION",
    "TUTORIAL_WORKFLOW_NAMESPACE",
]
