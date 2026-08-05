---
name: business-workflow-tutorial
description: 当需要解释、创建或修改版本化的 business_platform TaskDefinition 或 WorkflowPipeline DAG 时使用，包括串行、并行、扇出、路由和子工作流；也适用于业务工作流教学示例及可恢复任务图相关需求。
---

# 业务工作流教学示例

将 `business/src/business_platform/verticals/tutorial/workflow.py` 作为
`business_platform.workflows` 的权威、最小可运行示例。先在当前工作区找到并阅读该文件；
只有在需要运行时契约时，才继续阅读
`business/src/business_platform/workflows/README.md`。

## 阅读顺序

1. 从 `build_tutorial_definition()` 开始。它通过 `WorkflowPipeline.build()` 返回真实、
   带版本的 `TaskDefinition`。
2. 按拓扑阅读六种常用结构：`step`、`parallel`、`serial`、构建期静态 `fan_out`、
   受控 `router` 和 `subworkflow`。后续阶段引用阶段名时，会等待该阶段的所有节点完成，
   因而也展示了汇合（join）。
3. 需要完整的可执行链路时，再查看 `build_tutorial_catalog()` 和
   `create_tutorial_engine()`。它们绑定示例 Skill、Router Rule 和子工作流；
   `tutorial/service.py` 则展示如何将同一 Catalog 接入 Gateway Repository 和模型工厂。

## 创建或修改工作流

- 优先使用 `workflow(...).step()/parallel()/serial()/fan_out()/router()/subworkflow()`，
  并让 `.build()` 产出 `TaskDefinition`。
- 保持任务名、版本和步骤 ID 稳定；已发布任务若改变拓扑，创建新版本，不要改写旧版本。
- 让 `fan_out` 的 items、key 和步骤 ID 在构建期固定；不要由用户输入或运行时状态扩展图。
- 让 Router 只从声明的 Skill 或固定版本子工作流候选中选择；同时注册每个子
  `TaskDefinition` 和被引用的 Skill。
- 生产 Gateway 只能通过 `TutorialService` 装配教学 Catalog，不能让 Route 或 Tool
  绕过固定的 `task_domain` 直接持有裸 `WorkflowEngine`。

在仓库根目录执行以下命令，可打印静态图和阅读说明：

```bash
cd backend
uv run python ../business/src/business_platform/verticals/tutorial/workflow.py
```
