# 编号 10086 教学服务工作流蓝图

本目录按“一个 `TaskDefinition` 一份工作流蓝图”组织版本 `6` 的 as-built 试点文档。每份蓝图
内部的“第 8 节：正式拓扑表”是该 DAG 直接依赖关系的唯一正式定义处；Mermaid 只用于帮助阅读。

| Blueprint ID | TaskDefinition | 类型 | 状态 | 文档 |
| --- | --- | --- | --- | --- |
| `BP-TUTORIAL-WRITE-ARTICLE-V6` | `tutorial/tutorial-write-article/6` | 主 Workflow | `NEEDS_CLARIFICATION` | [v6](tutorial-write-article/v6.md) |
| `BP-TUTORIAL-EDITORIAL-REVIEW-V6` | `tutorial/tutorial-editorial-review/6` | Dispatch Subworkflow | `READY_FOR_REVIEW` | [v6](tutorial-editorial-review/v6.md) |
| `BP-TUTORIAL-ARCHIVE-ARTICLE-V6` | `tutorial/tutorial-archive-article/6` | 直接 Subworkflow | `READY_FOR_REVIEW` | [v6](tutorial-archive-article/v6.md) |

三份蓝图共同引用 [服务设计](../SERVICE_DESIGN.md)，但不在各自文档里重复正式定义服务入口、
Capability、ServiceInvocation 或 TargetPolicy。当前文档全部根据已有代码反向整理；开发者批准
前，代码推导出的设计规则仍是待确认的 `DERIVED` 项。主蓝图还记录了三个高风险问题：
editor-review 分支后的评审没有统一文章输入、两份合法 research 可能使完整简报超过输出合同，
以及最终文章可能在用户确认后再次变化。
