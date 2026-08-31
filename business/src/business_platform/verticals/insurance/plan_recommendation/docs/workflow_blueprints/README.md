# 保险方案推荐工作流蓝图

本目录保存断代升级目标版本的三份工作流蓝图。每份蓝图只对应一个 `TaskDefinition`，其第 8 节
“正式拓扑表”是该 DAG 直接依赖关系的唯一正式定义处，Mermaid 只用于帮助阅读。

| Blueprint ID | TaskDefinition | 类型 | 状态 | 文档 |
| --- | --- | --- | --- | --- |
| `BP-INSURANCE-PLAN-RECOMMENDATION-V15` | `insurance/insurance-plan-recommendation/15` | 主 Workflow | `IMPLEMENTED` | [v15](insurance-plan-recommendation/v15.md) |
| `BP-INSURANCE-PLAN-OBJECTIVE-DESIGN-V15` | `insurance/insurance-plan-objective-design/15` | 客观方案 Subworkflow | `IMPLEMENTED` | [v15](insurance-plan-objective-design/v15.md) |
| `BP-INSURANCE-PLAN-SUBJECTIVE-ADJUSTMENT-V15` | `insurance/insurance-plan-subjective-adjustment/15` | 主观调整 Subworkflow | `IMPLEMENTED` | [v15](insurance-plan-subjective-adjustment/v15.md) |
| `BP-INSURANCE-PLAN-RECOMMENDATION-V14` | `insurance/insurance-plan-recommendation/14` | 主 Workflow（历史） | `SUPERSEDED` | [v14](insurance-plan-recommendation/v14.md) |
| `BP-INSURANCE-PLAN-OBJECTIVE-DESIGN-V14` | `insurance/insurance-plan-objective-design/14` | 客观方案 Subworkflow（历史） | `SUPERSEDED` | [v14](insurance-plan-objective-design/v14.md) |
| `BP-INSURANCE-PLAN-SUBJECTIVE-ADJUSTMENT-V14` | `insurance/insurance-plan-subjective-adjustment/14` | 主观调整 Subworkflow（历史） | `SUPERSEDED` | [v14](insurance-plan-subjective-adjustment/v14.md) |
| `BP-INSURANCE-PLAN-RECOMMENDATION-V13` | `insurance/insurance-plan-recommendation/13` | 主 Workflow（历史） | `SUPERSEDED` | [v13](insurance-plan-recommendation/v13.md) |
| `BP-INSURANCE-PLAN-OBJECTIVE-DESIGN-V13` | `insurance/insurance-plan-objective-design/13` | 客观方案 Subworkflow（历史） | `SUPERSEDED` | [v13](insurance-plan-objective-design/v13.md) |
| `BP-INSURANCE-PLAN-SUBJECTIVE-ADJUSTMENT-V13` | `insurance/insurance-plan-subjective-adjustment/13` | 主观调整 Subworkflow（历史） | `SUPERSEDED` | [v13](insurance-plan-subjective-adjustment/v13.md) |

三份蓝图共同引用 [服务设计](../SERVICE_DESIGN.md) 和
[资料索引](../source_materials/SOURCE_INDEX.md)，但不重复正式定义 Service Capability、
ServiceInvocation 和 TargetPolicy。

目标版本不兼容 v14、v13、v12 及更早版本：不恢复旧任务，不读取旧 payload，不保留旧
TaskDefinition 双轨注册，也不要求数据库兼容。三份 v15 蓝图在 v14 已批准业务拓扑上增加节点级
模型输入投影、确定性 O3 产品快照和 M9 `plan_line_id` 解释合同，作为当前 `IMPLEMENTED` 版本。
v14、v13 和 v12 蓝图仍保存在各自目录中，状态为 `SUPERSEDED`，只用于查看历史设计。
