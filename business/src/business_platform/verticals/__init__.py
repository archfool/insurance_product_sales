"""业务领域垂类的聚合命名空间。

每个子包负责一个具体业务垂类的领域模型、应用服务和工作流定义，同时复用
``business_platform`` 提供的主体记忆、可恢复工作流及持久化能力。垂类不得依赖
某个特定的 HTTP、对话或 Agent 宿主；这些运行环境差异由 ``integrations`` 层处理。

可参考 :mod:`business_platform.verticals.tutorial.workflow` 中独立、可运行的教学
`WorkflowPipeline` 示例，了解共享工作流运行时的定义、注册和状态流转方式；其
`TutorialService` 则展示如何把同一 Catalog 接入宿主 Repository、模型工厂和固定
`task_domain`。
"""
