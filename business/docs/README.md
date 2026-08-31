# Business 文档

本目录保存 `business-domain` 的产品、架构以及开发过程文档。Python 运行时代码位于
[`../src/business_platform`](../src/business_platform)，不在构建包中携带这些文档。

## 开发前先读

[`development-standards/`](development-standards/) 保存长期生效的开发规范，阅读优先级高于
普通架构说明和工作交接文档。

新增或修改模型可调用的 Tool、Service Capability、输入输出 Model、Tool description、
Agent Prompt、参数校验、失败修正、Tool 结果、Interaction 续接或诊断日志前，必须完整阅读
[`Tool 调用可靠性开发指南`](development-standards/TOOL_CALL_RELIABILITY_GUIDE.md)。

开发者明确要求执行工作流蓝图试点阶段，新建或修改 `SERVICE_DESIGN.md`、工作流蓝图、
设计—代码核对表，或依据已批准蓝图实现 Workflow 时，还必须完整阅读 0.9 试行版
[`工作流蓝图编写规范`](development-standards/WORKFLOW_BLUEPRINT_AUTHORING_GUIDE.md)。该试行
入口不会自动触发已有服务蓝图补写或下一步编码。阶段 D 已按开发者明确指令形成保险方案推荐的
目标设计；当前服务设计 revision `0.6` 和三份 v14 蓝图 revision `1.0` 已完成编码，状态为
`IMPLEMENTED`；v13 仅作为历史版本保留。当前不包含自动检查工具开发。

规范不是某次故障的复盘。如果真实测试或其它 Tool 的专项检视得出了新的通用结论，应在修复
代码的同一批改动中更新对应规范。

## 目录

- [`development-standards/`](development-standards/)：开发前必须阅读、代码评审时逐项核对的
  长期规范。
- [`product/`](product/)：产品形态、业务需求和用户体验说明。
- [`architecture/`](architecture/)：架构设计、技术模块和实现分析。
- [`teaching-materials/`](teaching-materials/)：面向新手开发者和非技术业务人员的学习资料与
  流程图。
- [`work-progress/`](work-progress/)：开发进度、修复记录和工作交接文档。

推荐的新手入口：

- [`工作流蓝图编写规范`](development-standards/WORKFLOW_BLUEPRINT_AUTHORING_GUIDE.md)：
  说明怎样把零散需求整理成可审核的 `SERVICE_DESIGN.md`、工作流蓝图和设计—代码核对表；
- [`工作流蓝图驱动开发方案`](architecture/WORKFLOW_BLUEPRINT_DRIVEN_DEVELOPMENT_PLAN.md)：
  记录方案解释、已确认决策和分阶段试点计划；
- [`编号 10086 教学服务文档`](../src/business_platform/verticals/tutorial/docs/README.md)：
  阶段 C 的 `SERVICE_DESIGN.md` 和三份 as-built 工作流蓝图；阶段 C 已完成，但文档审核与升级
  延期且当前仍未批准；
- [`保险方案推荐断代升级设计`](../src/business_platform/verticals/insurance/plan_recommendation/docs/README.md)：
  阶段 D 的服务设计、资料索引、三份 v14 工作流蓝图和设计—代码核对表；当前状态为
  `IMPLEMENTED`；
- [`business_platform` 架构导读](architecture/BUSINESS_PLATFORM_ARCHITECTURE_FOR_BEGINNERS.md)：
  从产品异常场景理解服务、工作流、主体记忆、持久化和模型可靠性边界；
- [保险方案推荐业务逻辑学习流程图](teaching-materials/INSURANCE_PLAN_RECOMMENDATION_BUSINESS_FLOW.md)：
  面向业务、产品和运营人员解释五个阶段、三次审核和异常处理口径。

新增文档时应按长期用途归类。只有以开发过程、执行状态或工作交接为主要内容的文档，
才放入 `work-progress/`。
