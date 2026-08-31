# 保险方案推荐服务文档

本目录保存“保险方案推荐”断代升级版本的服务设计、参考资料索引和工作流蓝图。目标版本面向
保险销售人员：销售人员操作系统，客户是被服务对象。

三份 v12 `TaskDefinition` 已先后断代升级；当前 V15 在 V14 的基础上完成节点级模型输入投影、
固定 `death` 与 `renewal_failure` 两情景的 G10 证据视图、确定性产品快照和按 `plan_line_id` 关联的最终产品解释。业务流程保持
五阶段，M2 通过配置驱动的存量保单 HTTP API 读取。Catalog 只注册三份 v15 定义；v14、v13、
v12 和更早版本不保留兼容分支，也不恢复未完成任务。

## 服务职责范围摘要

本服务为指定客户完成一次可暂停、可恢复的保险方案推荐：读取客户档案和存量保单，补全本次
咨询需要的客户上下文，形成并确认客观方案，再根据销售人员的判断调整方案，最后输出正式方案、
讲解话术、假设账本和下一步行动建议。

本次任务中的客户档案和保险方案都以任务快照形式保存在 Workflow 的 `TaskRepository` 中，不自动
写回正式客户档案，也不建立保险方案业务数据库表。正式客户档案的 `customer_type` 和
`focus_topic` 只有在保险销售人员另外明确要求时，才通过客户档案服务写回。

存量保单 API 的 `source_snapshot` 和本系统重算的 `normalized_snapshot` 也只保存在
`TaskRepository` 中。`TaskRepository` 可以是内存实现或 SQL 实现，但双快照不进入正式保单或
客户档案业务数据库。

完整服务层规则见 [SERVICE_DESIGN.md](SERVICE_DESIGN.md)。

## TaskDefinition 与工作流蓝图

| TaskDefinition | 工作范围 | 蓝图状态 | 工作流蓝图 |
| --- | --- | --- | --- |
| `insurance/insurance-plan-recommendation/15` | 客户上下文准备、存量保单 API、两个 Subworkflow 编排和最终交付 | `IMPLEMENTED` | [v15](workflow_blueprints/insurance-plan-recommendation/v15.md) |
| `insurance/insurance-plan-objective-design/15` | 存量分析、初步可投性、确定性产品快照、客观方案和预算收敛 | `IMPLEMENTED` | [v15](workflow_blueprints/insurance-plan-objective-design/v15.md) |
| `insurance/insurance-plan-subjective-adjustment/15` | G07/G10 建议、主观调整、复算复核和人工确认 | `IMPLEMENTED` | [v15](workflow_blueprints/insurance-plan-subjective-adjustment/v15.md) |

一个 `TaskDefinition` 只对应一份当前工作流蓝图。蓝图导航见
[workflow_blueprints/README.md](workflow_blueprints/README.md)。

## 参考资料

业务资料位于 `source_materials/originals/`，当前只在本地保存；Mock API 合同位于仓库
`task/customer_existing_policy_snapshot_server.py`。稳定资料 ID、读取范围和使用边界见
[SOURCE_INDEX.md](source_materials/SOURCE_INDEX.md)。业务逻辑说明和保单字段工作簿仍只是参考，
开发者在本轮讨论中确认的最新规则优先。

## 当前文档状态

- 开发者已在 `2026-08-28` 明确批准服务设计 `0.5` 和三份 v13 蓝图 `1.0`，并授权开始编码；
  V14 修复 M5 首轮状态初始化，V15 在同一业务拓扑上继续断代升级并重新注册三份 TaskDefinition；
- v12 的五阶段业务实现已经存在；本次已断代替换 M2 数据来源、快照合同、版本和启动装配，没有
  新增 Workflow Runtime；
- 当前 Service/Capability 为 10、TargetPolicy 仍为 7、三份 TaskDefinition/Skill 为 15；
- 按开发者要求没有新增测试代码，也没有运行测试；
- 三份 V15 Blueprint 记录当前节点投影、O3 确定性产品快照和 M9 `plan_line_id` 输出合同；V14
  的版本切换和初始化修复仍保留在 [DESIGN_CODE_CHECKLIST_V14.md](DESIGN_CODE_CHECKLIST_V14.md)，
  上一版 v13 的设计核对仍保留在 [DESIGN_CODE_CHECKLIST.md](DESIGN_CODE_CHECKLIST.md)；
- 公共 Agent/Handler/Capability 默认值为 180 秒、120 秒和 300 秒；显式 `None` 表示
  Capability 本层无限。保险方案 Primary Capability 继续显式使用 300 秒。LLM 技术重试仍是
  后续独立事项；Request Receipt 与 Invocation 租约已在 Service Runtime 独立专项中拆分为
  两个默认 180 秒的配置，并增加按各自时长三分之一执行的定期续租；
- V15 的模型输入投影会将每个 AI Node 的公开上下文限制为本节点所需的封闭视图；Handler 仍以完整
  Task 快照做权威校验。O3 首轮从本地临时中国平安目录确定性生成并在同一任务后续 Run 复用，
  M9 的 `product_explanations` 保留 `plan_line_id` 关联。
- 目标版本采用不兼容断代方案，不读取、迁移或恢复 v14、v13、v12 及更早任务和数据库数据。
