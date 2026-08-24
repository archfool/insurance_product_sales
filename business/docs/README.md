# Business 文档

本目录保存 `business-domain` 的产品、架构以及开发过程文档。Python 运行时代码位于
[`../src/business_platform`](../src/business_platform)，不在构建包中携带这些文档。

## 开发前先读

[`development-standards/`](development-standards/) 保存长期生效的开发规范，阅读优先级高于
普通架构说明和工作交接文档。

新增或修改模型可调用的 Tool、Service Capability、输入输出 Model、Tool description、
Agent Prompt、参数校验、失败修正、Tool 结果、Interaction 续接或诊断日志前，必须完整阅读
[`Tool 调用可靠性开发指南`](development-standards/TOOL_CALL_RELIABILITY_GUIDE.md)。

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

- [`business_platform` 架构导读](architecture/BUSINESS_PLATFORM_ARCHITECTURE_FOR_BEGINNERS.md)：
  从产品异常场景理解服务、工作流、主体记忆、持久化和模型可靠性边界；
- [保险方案推荐业务逻辑学习流程图](teaching-materials/INSURANCE_PLAN_RECOMMENDATION_BUSINESS_FLOW.md)：
  面向业务、产品和运营人员解释五个阶段、三次审核和异常处理口径。

新增文档时应按长期用途归类。只有以开发过程、执行状态或工作交接为主要内容的文档，
才放入 `work-progress/`。
