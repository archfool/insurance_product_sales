# 从零散需求到可执行 DAG：工作流蓝图驱动开发方案

| 项目 | 内容 |
| --- | --- |
| 文档状态 | 方案记录；阶段 C 已完成但 10086 文档审核与升级延期；阶段 D 已完成代码和设计—代码核对，状态为 `IMPLEMENTED` |
| 版本 | 0.9 |
| 日期 | 2026-08-28 |
| 适用范围 | business/src/business_platform/verticals 下新建、重构或由开发者明确纳入试点的垂直服务及其 Workflow |
| 主要目标 | 降低“零散需求 → 人工 Prompt → AI 理解 → 代码”过程中的误解、遗漏和无审核自由发挥 |
| 0.9 试行规范位置 | business/docs/development-standards/WORKFLOW_BLUEPRINT_AUTHORING_GUIDE.md |
| 当前进度 | 阶段 A、B、C 已完成；阶段 D 的保险方案推荐三个 v14 Workflow 和版本核对已完成，状态为 `IMPLEMENTED` |
| 当前依据 | 现有教学指导服务、保险方案推荐服务、Workflow Runtime 与 Tool 调用可靠性规范 |

> 第 20 节中的十二项落地选择已经得到开发者确认。阶段 B 已按照这些决定发布 0.9 试行规范、
> 四个模板、文档索引和 AGENTS.md 条件性阅读入口。开发者随后明确要求执行阶段 C；当前已经
> 生成 10086 服务设计和三份 as-built 蓝图初稿。开发者已决定暂不审核，先把阶段 C 标记为
> 已完成；这不表示文档已批准，审核和升级以后另行执行。当前不开发自动检查工具。开发者已经
> 明确要求开始阶段 D，并完成了需求讨论、目标设计和审核。当前服务设计 `0.6` 与三份 v14
> 工作流蓝图 `1.0` 已完成编码；v13 已由三个 v14 Workflow 断代替换，版本核对表也已完成，
> 当前状态为 `IMPLEMENTED`。

## 1. 先说结论

建议把现有开发链路：

~~~text
需求文档、参考资料或开发者当前说明
  → 开发者理解并手写一个实现 Prompt
  → AI 再理解 Prompt
  → AI 直接写 Workflow 和业务代码
~~~

改造成下面这条可审阅、可记录、可核对的链路：

~~~text
现有输入（允许没有书面资料）
  → 梳理当前需求和已知变更
  → 需求核对表
  → 工作流蓝图
  → 独立一致性审查
  → 开发者批准
  → AI 直接依据已批准工作流蓝图编码
  → 设计—代码核对表
~~~

这里最关键的变化不是“再写一个更长的 Prompt”，而是建立一份有固定结构、能被人修改、
能记录当前要求及其确认情况、能和代码逐项对照的工作流蓝图。有可查资料时记录已知依据；没有
书面资料时，开发者当前确认的要求本身就可以进入需求核对表。开发者以后不再把工作流蓝图重新
总结成另一个自由文本 Prompt；工作流蓝图本身就是实现 AI 的主要业务输入，只在外面附加一段
稳定、很短的执行说明。

这份位于当前需求与代码之间、供开发者审核的文档，统一称为：

**工作流蓝图。**

整套开发方式称为：

**工作流蓝图驱动开发。**

它的通俗原则就是“先审核工作流蓝图，再让 AI 写代码”。

一个服务可以有多个 Workflow，因此应坚持：

- 每个 Vertical Service 都要用 `SERVICE_DESIGN.md` 正式定义自己的服务职责范围和服务层设计；
- 任务 `docs/README.md` 始终保留一份简短的服务职责范围摘要，并链接到 `SERVICE_DESIGN.md`；
- 每一个独立 TaskDefinition 都有一份工作流蓝图；
- 主 Workflow 和可独立版本化的 Subworkflow 分开写工作流蓝图；
- Service Capability、主体解析、实例目标选择等服务层设计不能被误画成 DAG Node；
- Workflow Node 也不能为了“方便调用”直接暴露成 Lead Agent Capability。

### 1.1 Vertical Service 的服务职责范围有多大

“服务职责范围”指的是：一个 Vertical Service 接受哪些用户请求、能执行哪些业务操作、负责
管理哪些服务实例和运行状态，以及哪些事情明确不由它负责。它回答的是“这个服务管到哪里”，
不是在描述 DAG 中某个 Node 的输入和输出。

完整服务职责范围在任务包的 `docs/SERVICE_DESIGN.md` 中正式定义；`docs/README.md` 只保留方便
快速了解服务的摘要和链接。

例如，保险方案推荐服务的职责范围是：

- 接收用户为指定客户制定、继续、查询、暂停、恢复或取消保险方案的请求；
- 在创建任务前解析并固定客户主体，管理保险方案对应的 ServiceInvocation、Primary Run、
  主 Workflow、定价 Subworkflow 和待处理的用户 Interaction；
- 在用户明确审核和确认后，按照既有写策略处理保险方案流程内允许的客户档案归档；
- 不直接把内部 Workflow Node 暴露给 Lead Agent，也不让 ServiceAgent 自己生成保险方案；
- 不负责与保险方案流程无关的普通聊天；独立的客户档案维护应交给客户档案服务处理。

再例如，编号为 10086 的教学服务的职责范围是：

- 只在用户原话明确包含完整编号 `10086`，并明确要求启动教学任务时，启动文章写作教学流程；
- 负责该教学任务的启动、继续、状态查询、待答 Interaction、暂停、恢复和取消；
- 普通写作、润色或咨询请求如果没有明确编号 `10086`，不属于这个服务的新任务启动范围；
- Lead Agent 只负责选择该服务，ServiceAgent 只负责选择完整 Capability；两者都不直接调用
  `collect-topic`、`draft-article`、`confirm-article` 等内部 Workflow Node。

这两个例子说明：Vertical Service 的职责范围首先划定“哪些用户意图和业务操作归这个服务
管理”，然后才由服务内部的 Capability 决定启动或继续哪一个 Workflow。

### 1.2 TaskDefinition 的工作范围有多大

`TaskDefinition` 定义的是一张可以作为独立任务创建、持久化、暂停、恢复、失败和按版本解析的
Workflow DAG。它的范围不由 Node 数量决定：十几个 Node 的主流程可以是一个 `TaskDefinition`，
只有一个 Node 的可独立恢复子流程也可以是另一个 `TaskDefinition`。

以编号为 10086 的教学任务为例，同一个教学服务目前包含三个独立 `TaskDefinition`：

| TaskDefinition | 工作范围 | 为什么单独定义 |
| --- | --- | --- |
| `tutorial-write-article` | 从收集文章主题、并行研究、确认写作简报、生成大纲和初稿、选择发布渠道、审阅、确认、归档，到交付最终文章的主流程 | 它是用户启动和持续交互的主任务，有完整的生命周期和正式结果 |
| `tutorial-editorial-review` | 接收主流程显式交接的文章材料，生成编辑审阅意见 | 它是 Dispatch 可选择的独立子任务，拥有自己的输入、输出、持久化状态和恢复过程 |
| `tutorial-archive-article` | 接收已经确认的文章材料并生成归档结果 | 它虽然目前只有一个 Node，但需要作为独立 child 被创建、等待、恢复和审计 |

因此，10086 教学服务应有三份工作流蓝图，而不是一份“大服务蓝图”，也不是每个 Node 一份
蓝图。判断是否需要独立 `TaskDefinition`，主要看它是否需要独立的任务身份、版本、输入输出
合同、持久化与恢复过程，或者是否会被父 Workflow 作为一个完整 Subworkflow 调用。

工作流蓝图不是需求原文、不是代码、不是运行时状态，也不是 AI 的思考记录。它是位于当前需求
与代码之间、经过开发者批准的版本化设计合同。当历史需求没有留档时，开发者批准的工作流蓝图
revision 同时成为从这一刻开始使用的当前需求基线。

## 2. 为什么只改 Prompt 不能解决问题

当前流程至少存在三次理解偏差或信息丢失。

### 2.1 第一次损失：零散需求到开发者理解

需求文档可能质量不高，参考资料可能互相冲突，也可能根本没有需求文档，只有没有留档的口头或
对话要求。开发者在整理 Prompt 时通常会自然地：

- 只保留自己认为重要的内容；
- 把资料中的模糊表达解释成一个具体流程；
- 忘记记录某项要求现在是否仍然有效、是否已经确认；
- 把“业务必须”与“当前建议做法”写成同一种语气；
- 把尚未确认的问题临时填上一个默认值，但没有标出它是默认值。

这些行为并不一定错误，但如果没有结构化记录，后续无法判断代码中的一项规则究竟是当前有效
需求、已经被替代的旧要求、开发者判断，还是为了让流程跑通而补出的设计。

### 2.2 第二次损失：开发者 Prompt 到 AI 理解

即使开发者理解正确，自由文本 Prompt 仍可能让 AI：

- 把业务阶段误解成一个代码 Node，或者把多个独立责任塞进一个 Node；
- 为了显得完整，补出资料没有要求的字段、审核或异常分支；
- 忽略隐含在段落中的副作用、身份、并发或恢复约束；
- 把“需要询问用户”实现成普通模型文本，而不是持久化 Interaction；
- 把确定性计算交给模型，把模型判断硬编码进 Python；
- 把主 Workflow、Subworkflow、Service Capability 和 Lead Tool 混为同一层；
- 只实现顺利路径，没有实现等待、修订、拒绝、并发变化和失败传播。

### 2.3 第三次损失：AI 设计到 AI 代码

即使 AI 先给出了一张正确的图，编码阶段仍可能出现：

- 图中的边与实际 depends_on 不一致；
- 文档说是确定性节点，代码却使用 REQUIRED Agent；
- 文档写了人工审核，代码只返回一段提示文字；
- 输出在文档中有结构，代码却使用任意字典；
- Subworkflow 输入在代码里重新推断，而不是原样交接；
- 代码为解决实现困难而暗中改了业务设计规则；

因此，可靠方案必须同时解决“当前需求记录”“设计审核”和“实现对照”，不能只优化一次性 Prompt。

## 3. 方案目标与明确不做的事情

### 3.1 目标

本方案希望实现以下结果：

1. 开发者先看到完整业务流程和高风险问题，再阅读节点细节。
2. 每条需求都能说明当前状态、确认情况和蓝图落点；有可查资料时再记录已知依据。
3. 每个 Node 都使用固定字段描述目的、输入、输出、执行者、处理方式、交互和失败。
4. AI 的推导、假设、建议和冲突处理全部集中列出，不能藏在正文里。
5. 阻塞性问题未确认时，AI 不能把自己的选择伪装成已经批准的需求。
6. 已批准工作流蓝图可以直接交给实现 AI，减少开发者再次转述造成的理解偏差和信息丢失。
7. 代码完成后，可以逐项核对 TaskDefinition、Skill、Model、Interaction 与工作流蓝图是否一致。
8. 工作流蓝图能够覆盖当前 Runtime 的 Dispatch、Subworkflow、并行、人工交互、Node Convergence、
   Workflow Convergence、主体记忆和副作用，而不只覆盖简单串行流程。

### 3.2 不做的事情

第一版不应承诺：

- 只要把任意需求文档丢给 AI，就能自动生成无需人工审核的正确 DAG；
- 用一张 Mermaid 图代替输入输出合同和异常处理规则；
- 让模型运行时动态增加、删除或重连 DAG Node；
- 用工作流蓝图替代原始需求、AGENTS.md、Tool 调用可靠性规范或领域法规；
- 强制每条需求都有正式文档、精确页码，或要求开发者补写已经丢失的完整对话；
- 用 Prompt 代替 Pydantic、TargetPolicy、Repository、Interaction 和幂等校验；
- 在本方案中规定代码测试和业务验收；这些内容由单独的开发标准或任务计划负责；
- 把自动读取、自动检查或自动生成代码的工具作为本方案生效的前提；
- 为了机器解析而要求开发者同时手工维护 Markdown、YAML 和 JSON 三份相同事实。

## 4. 工作流蓝图怎样对应现有代码

本方案只增加工作流蓝图、审核流程和设计—代码核对机制，不新增 Workflow Runtime
（Workflow 运行时代码模块）。
工作流蓝图中的设计最终映射到现有 TaskDefinition、WorkflowStep、SkillDefinition 等代码对象。

### 4.1 用两个已有 Workflow 检查蓝图需要覆盖哪些情况

本节只把本次讨论明确点名的教学指导和保险方案推荐作为 Workflow 样本，不据此断言仓库没有
其它 Capability 或服务入口。

#### 编号 10086 的教学指导服务

相关实现：

- ../../src/business_platform/verticals/tutorial/vertical_service.py
- ../../src/business_platform/verticals/tutorial/workflow.py
- ../../src/business_platform/verticals/tutorial/constants.py

它提醒我们工作流蓝图需要覆盖：

- 显式启动码由服务端核对；
- 确定性输入收集；
- parallel、serial、fan_out；
- Dispatch 白名单、Selector、Confirmation 与用户 Selection；
- Confirmation；
- Dispatch 候选 Subworkflow；
- 普通 Subworkflow；
- 职责不同的审阅结果使用不同输出合同。

教学主 Workflow 之外还有编辑审阅和归档两个独立 TaskDefinition。若为它补工作流蓝图，应当是
三份工作流蓝图，而不是把三张可独立恢复的 DAG 挤进一个节点表。

#### 保险方案推荐服务

相关实现：

- ../../src/business_platform/verticals/insurance/plan_service.py
- ../../src/business_platform/verticals/insurance/plan_recommendation/workflow.py
- ../../src/business_platform/verticals/insurance/README.md

它提醒我们工作流蓝图需要覆盖：

- 服务启动前解析并固定 subject；
- 主体记忆和正式客户档案；
- 带乐观锁的写操作；
- Input、Review、Confirmation 和多轮 Continuation；
- Node Convergence；
- Workflow Convergence；
- 主 Workflow 向定价 Subworkflow 的强类型交接；
- 警告与硬失败的区别；
- 最深层 WorkflowFailure 的传播；
- 最终客户报告的完整结构。

保险方案推荐当前包含主 Workflow 与
insurance-plan-pricing-convergence Subworkflow。两者应分别拥有工作流蓝图，并通过明确的
Subworkflow 输入、输出和版本引用相连。

### 4.2 当前可映射的运行时概念

| 工作流蓝图中的设计概念 | 当前代码落点 |
| --- | --- |
| Workflow 身份 | workflow_namespace + task name + definition version |
| Workflow 总体输入 | TaskDefinition.input_model |
| Workflow 正式结果 | result_step_id + result_model |
| 普通节点 | WorkflowStepKind.SKILL |
| 子流程节点 | WorkflowStepKind.SUBWORKFLOW + SubworkflowCallDefinition(target + handoff) |
| 受控单目标派发 | WorkflowStepKind.DISPATCH + DispatchDefinition |
| 直接依赖边 | WorkflowStep.depends_on |
| 普通 Skill 的模型参与方式 | WorkflowStep.agent_mode |
| Dispatch 的选择与人工介入方式 | DispatchDefinition.selector + DispatchDefinition.confirmation |
| 节点可跳过权限 | WorkflowStep.allow_skip |
| 节点质量循环 | WorkflowStep.convergence |
| 整体质量循环 | TaskDefinition.convergence |
| 节点输入合同 | SkillDefinition.input_model |
| 节点输出合同 | SkillDefinition.output_model |
| 副作用级别 | SkillDefinition.side_effect |
| 模型全局业务指令 | WorkflowAgentDefinition.system_prompt |
| 模型历史和修正预算 | WorkflowAgentDefinition 的版本化配置 |
| 等待用户 | WorkflowInteraction 及其 Input、Confirmation、Review、Selection 分支 |
| 任务级消耗上限 | LoopBudget |
| 服务入口 | VerticalServiceDefinition |
| 服务内操作 | ServiceCapabilityDefinition |

工作流蓝图不必机械复制所有 Python 属性，但每一个会改变业务行为的上述决策，都必须能在
工作流蓝图中找到依据。

### 4.3 不应作为新服务模板的代码

insurance/coverage_review 是已退役、没有当前产品入口的历史模块。它可以帮助理解历史问题，
但不能作为新工作流蓝图或新服务的复制模板。新服务应以当前垂直服务协议、Workflow Catalog 和
强类型 Tool 合同为基线。

## 5. 核心原则

### 5.1 有资料时保留依据，没有资料时如实记录

需求文档和参考资料不是生成工作流蓝图的前置条件。有原始文件、链接快照或会议纪要时，应把它们
保留为可选依据；AI 生成的摘要只能放在派生资料区，不能覆盖原件。没有书面资料时，不要求开发者
补造一份“看起来正式”的需求文档，也不允许 AI 编造页码、行号或资料名称。

开发者在当前蓝图审核中明确确认的要求，可以直接记为当前有效需求，并把“开发者本次确认，无
单独需求文档”写入已知依据。只有 AI 根据现状自行推断、尚未得到开发者确认的内容，才应进入
“AI 新增与待确认事项”。

已有资料也不自动代表最新要求。开发者当前确认与旧资料冲突时，应把旧要求标为已被替代，并用
DEC 记录当前结论；不能为了迁就旧文档而把已经变化的需求写回旧版本。

### 5.2 同一项设计不要重复定义

同一项设计规则只在一个地方正式定义，其他地方只做摘要或引用。这个地方就是该项设计规则的
“唯一正式定义处”。例如：

- DAG 的直接依赖关系在“拓扑表”中正式定义，Mermaid 只负责把它画出来；
- 每个 Node 的详细行为在对应的 Node 章节中正式定义；
- AI 根据现有输入新增的设计和临时假设集中写入“AI 新增与待确认事项”；
- 需求内容、当前状态、确认情况、落实位置和可选的已知依据集中写入“需求核对表”；
- Vertical Service 的完整职责范围和服务层规则集中写入 `SERVICE_DESIGN.md`，任务
  `docs/README.md` 只写摘要和引用；
- 工作流蓝图与代码的对应关系集中写入“设计—代码核对表”。

其他章节可以摘要或引用这些内容，但不能复制出另一份可以单独修改的详细定义，否则两处内容
修改不同步时，开发者和实现 AI 将无法判断应该以哪一处为准。

### 5.3 事实、推导、建议和未知必须分开

每项关键结论至少属于以下一种：

| 类别 | 含义 | 是否可直接编码 |
| --- | --- | --- |
| EXPLICIT_REQUIREMENT | 资料或开发者明确确认的要求 | 可以 |
| PLATFORM_CONSTRAINT | 当前架构和长期规范已经明确的约束 | 可以 |
| NECESSARY_DERIVATION | 为满足明确要求而必然得到的技术推导 | 经审阅后可以 |
| DESIGN_PROPOSAL | AI 或开发者提出的可选设计 | 批准后才可以 |
| TEMPORARY_ASSUMPTION | 信息缺失时为了形成草案采用的临时假设 | 高风险项批准前禁止编码 |
| INPUT_CONFLICT | 两项当前要求或可用资料互相冲突 | 解决前禁止编码受影响部分 |
| OPEN_QUESTION | 没有足够信息作出选择 | 按风险等级决定是否阻塞 |

“看起来合理”不能自动变成 EXPLICIT_REQUIREMENT。

### 5.4 合同先于流程图，流程图先于代码

只画出 A → B → C 并不能说明：

- A 从哪里取得数据；
- B 是模型判断还是 Python 计算；
- C 失败时是警告、追问、人工复核还是终止；
- 用户修改 B 后只重做 B，还是重做整张子流程；
- A 和 C 是否会写外部状态。

因此每个 Node 必须先形成输入、输出和控制合同，再进入实现。

### 5.5 不把所有业务内容都做成 Node

以下内容通常不是独立 Node：

- 只用于字段校验的一条 Validator；
- 无独立业务结果的内部辅助函数；
- ServiceAgent 选择哪个 Capability；
- 纯 UI 排版；
- 日志格式化；
- 一个 Node 内部的确定性小步骤。

只有具有独立业务结果、依赖边界、等待/恢复边界、并行价值、复用价值或副作用边界的责任，
才值得成为 Node。工作流蓝图必须写出“为什么这是一个 Node”。

### 5.6 人工批准是状态迁移，不是一句话

如果流程需要用户补资料、确认、选择或审核，工作流蓝图必须说明：

- Interaction 类型；
- 谁生成展示内容；
- 等待前持久化什么；
- 回答字段和允许值；
- 回答绑定哪个真实 Interaction；
- 接受、拒绝、修改分别怎样继续；
- 是否产生新 Candidate 或新 Workflow Run；
- 下一轮如何防止回答旧 Interaction。

不能只写“询问用户是否同意”。

### 5.7 AI 做判断，Python 做确定性工作

每个 Node 都要把职责分成两列：

- AI 负责：理解业务文字、生成文本、产出需要领域判断的草稿；
- Python/Runtime 负责：身份、版本、权限、计算、聚合、排序、引用校验、状态迁移、派生字段、
  幂等、副作用和输出复核。

如果某个结果能由可信输入唯一计算，就不应让 AI 重新猜一遍。

### 5.8 “需求核对表”和“需求—设计双向核对表”解决什么问题

这两个表的重点是记录“现在要做什么”，不是要求开发者证明每项需求最初来自哪份正式文档。

#### 需求核对表：保存当前需求快照

需求核对表不是项目进度表，也不是开发任务列表。它把需求文档、零散参考资料、开发者当前说明、
历史口头约定和已批准变更整理成一条条当前可核对的要求。

建议字段如下：

| 字段 | 是否必填 | 作用 |
| --- | --- | --- |
| 需求 ID | 必填 | 稳定识别一项需求 |
| 当前要求 | 必填 | 说明当前需要什么，不混入旧版本要求 |
| 当前状态 | 必填 | 当前有效、待确认、已取消或已被替代 |
| 确认情况 | 必填 | 开发者已确认、暂未确认、根据现有代码推断等 |
| 蓝图落点 | 必填 | 对应 Node、数据合同、服务规则或明确的非目标 |
| 最近变更 | 建议填写 | 说明本次新增、修改、取消或替代了什么 |
| 已知依据 | 可选 | 文档位置、代码、开发者当前确认、无留档口头要求或未知 |

例如：

| 需求 ID | 当前要求 | 当前状态 | 确认情况 | 蓝图落点 | 最近变更 | 已知依据 |
| --- | --- | --- | --- | --- | --- | --- |
| REQ-001 | 生成方案前必须让客户审核档案 | 当前有效 | 开发者已确认 | `review-profile-draft` | 本 revision 无变化 | `SRC-001 p.6` |
| REQ-002 | 只有用户明确给出编号 `10086` 才能启动教学任务 | 当前有效 | 开发者已确认 | 服务启动规则 | 首次建立基线 | 开发者本次确认，无单独需求文档 |
| REQ-003 | 用户修改预算后是否重做定价 | 待确认 | 尚未确认 | 暂不进入正式 DAG | 新增问题 | 历史口头要求，无原始记录 |

没有资料来源不是错误。规则如下：

- 有可查资料时记录文件、版本和位置；
- 没有书面资料时，如实写“开发者本次确认，无单独需求文档”或“历史口头要求，无原始记录”；
- 开发者已经确认的无来源要求仍是正式需求，不应误记为 AI 假设；
- 根据代码或上下文推断但尚未确认的要求必须标为待确认；
- 不得为了填满“来源”一栏而编造资料、页码、会议或对话记录。

#### 需求变更只保留结论，不要求保存完整对话

需求经常变化时，应在工作流蓝图中保留一条简短的 DEC 或变更记录，而不是强制保存完整聊天：

~~~text
DEC-012
日期：2026-08-24
结论：用户修改保险预算后，需要重新进入预算确认步骤
提出方式：开发者在本次蓝图审核中确认
原始对话：未留档
影响范围：confirm-budget、pricing Subworkflow 输入
状态：已批准
~~~

历史信息已经丢失时，不倒推、不伪造。开发者可以直接声明：“历史依据不完整；以本次批准的
工作流蓝图 revision 作为当前需求基线。”从这个 revision 开始，只记录变更结论即可。

#### 需求—设计双向核对表：从两个方向检查遗漏和多余设计

第一个方向是“当前需求 → 工作流蓝图落点”：

~~~text
REQ-001
  → review-profile-draft Node
  → Review Interaction 规则
~~~

它回答：“每条当前有效需求落实到哪里了？”找不到 Node、合同、服务规则或明确非目标的需求，
可能被遗漏。

第二个方向是“设计 → 依据”：

~~~text
archive-profile Node
  → REQ-005：用户批准后归档
  → PLATFORM-003：写入必须使用乐观锁
  → DEC-002：版本冲突采用三方合并
~~~

它回答：“每个 Node 和重要设计规则为什么存在？”依据可以是当前需求、平台约束或已批准决策，
不要求一定是正式需求文档。如果三者都找不到，该设计就可能是未经审核的 AI 新增内容。

因此可以把两者记成：

- 需求核对表：保存当前有效需求，防止漏做或继续实现旧要求；
- 需求—设计双向核对表：既防止漏做，也防止无依据地多做。

## 6. 推荐目录结构

### 6.1 跨服务的正式规范

阶段 B 已新增：

~~~text
business/docs/development-standards/
├── README.md
├── TOOL_CALL_RELIABILITY_GUIDE.md
├── WORKFLOW_BLUEPRINT_AUTHORING_GUIDE.md
└── templates/
    ├── SOURCE_INDEX_TEMPLATE.md
    ├── SERVICE_DESIGN_TEMPLATE.md
    ├── WORKFLOW_BLUEPRINT_TEMPLATE.md
    └── DESIGN_CODE_CHECKLIST_TEMPLATE.md
~~~

职责如下：

- WORKFLOW_BLUEPRINT_AUTHORING_GUIDE.md：规定以后怎样从当前需求和可用资料生成工作流蓝图；
- SOURCE_INDEX_TEMPLATE.md：有需求文档或参考资料时使用的可选资料清单模板；
- SERVICE_DESIGN_TEMPLATE.md：记录 Vertical Service 职责范围和服务层设计的模板；
- WORKFLOW_BLUEPRINT_TEMPLATE.md：一张 TaskDefinition 对应的工作流蓝图模板；
- DESIGN_CODE_CHECKLIST_TEMPLATE.md：代码完成后的逐项对照模板。

阶段 B 已同步更新：

- business/docs/development-standards/README.md；
- business/docs/README.md；
- 根 AGENTS.md 的 0.9 条件性试行阅读路由。

当前不额外增加模块级 `AGENTS.md`：根阅读路由已经能够约束显式试点任务。以后某个模块确实需要
更局部的规则时，再在开发者明确要求下补充。

### 6.2 每个具体任务包内的服务设计、工作流蓝图和可选资料区

推荐在具体服务或任务包内建立：

~~~text
business/src/business_platform/verticals/<domain>/<task-package>/
├── docs/
│   ├── README.md
│   ├── SERVICE_DESIGN.md
│   ├── source_materials/                 # 可选；有资料时才创建
│   │   ├── SOURCE_INDEX.md
│   │   ├── originals/
│   │   └── normalized/
│   ├── workflow_blueprints/
│   │   ├── README.md
│   │   └── <task-definition-name>/
│   │       ├── v<definition-version>.md
│   │       └── reviews/
│   └── design_code_checklists/
│       └── <task-definition-name>-v<definition-version>.md
├── workflow.py
├── service.py
└── ...
~~~

其中，workflow_blueprints/<name>/reviews 只保存独立审查意见和处理结论，不是第二份
正式工作流蓝图；design_code_checklists 保存代码完成后的设计—代码核对表。当前有效工作流
蓝图仍只有对应版本目录下的主 Markdown 文件。

任务 `docs/README.md` 始终创建，用作这个文档目录的简短入口，其中必须包含服务职责范围摘要，
并链接到 `SERVICE_DESIGN.md`、各 TaskDefinition 的工作流蓝图、可选资料区和设计—代码核对表。
`SERVICE_DESIGN.md` 也从第一版开始创建，用来正式定义服务职责范围、Capability、主体与目标选择、
ServiceInvocation 协调等服务层设计。为了避免“双重真相”，完整服务层设计只在
`SERVICE_DESIGN.md` 中正式定义；`docs/README.md` 只保留摘要和链接，不复制整套规则。

`SERVICE_DESIGN.md` 至少包含：

- 服务标识、业务目的、触发条件、负责事项和明确不负责事项；
- 主体怎样解析和固定，以及服务实例、Primary Run 和待答 Interaction 的管理边界；
- 对外 Service Capability 清单，每项 Capability 对应完整 Handler 还是完整 Workflow；
- 启动、继续、查询、暂停、恢复、取消等服务级动作及其目标选择规则；
- 会改变既有结果的操作、跨服务协调和副作用边界；
- 本服务包含的 TaskDefinition 清单，以及指向各自工作流蓝图的链接；
- AI 新增与待确认事项、开放问题和设计变更记录。

具体 DAG 的 Node、直接依赖和 Node 合同不在 `SERVICE_DESIGN.md` 重复定义，而是链接到对应
TaskDefinition 的工作流蓝图。

`docs/README.md` 中的服务职责范围摘要保持简短，至少让开发者看到服务解决什么问题、接受哪些
请求、明确不处理哪些请求，并能继续进入 `SERVICE_DESIGN.md` 和各工作流蓝图阅读细节。

`source_materials` 不是必建目录。完全没有需求文档或参考资料时，任务包仍保留
`docs/README.md`、`SERVICE_DESIGN.md`、`workflow_blueprints` 和后续生成的
`design_code_checklists`，但不创建空的 `source_materials`；开发者当前确认的需求直接记录在
工作流蓝图的需求核对表和变更记录中。

如果领域包本身就是具体任务包，例如 tutorial，则路径可以是：

~~~text
business/src/business_platform/verticals/tutorial/docs/
~~~

如果一个领域包含多个任务包，例如保险方案推荐，则路径可以是：

~~~text
business/src/business_platform/verticals/insurance/plan_recommendation/docs/
~~~

### 6.3 两个试点服务按该约定展开后的目录示例

~~~text
verticals/tutorial/docs/
├── README.md
├── SERVICE_DESIGN.md
└── workflow_blueprints/
    ├── tutorial-write-article/v4.md
    ├── tutorial-editorial-review/v4.md
    └── tutorial-archive-article/v4.md

verticals/insurance/plan_recommendation/docs/
├── README.md
├── SERVICE_DESIGN.md
├── workflow_blueprints/
│   ├── <approved-main-task-definition>/v<approved-version>.md
│   └── <approved-subworkflow-task-definition>/v<approved-version>.md  # 目标设计保留 Subworkflow 时
└── source_materials/                     # 仅在确有资料时增加
    └── SOURCE_INDEX.md
~~~

尖括号内容是占位说明，实际路径必须使用阶段 D 最终批准的 `TaskDefinition.name` 和
`TaskDefinition.version`。保险方案推荐当前实验版的名称、版本和主/子 Workflow 拆分只是设计
输入，不预先决定断代升级后的文档路径。这些目录示例也不构成自动开始阶段 D 的授权。

### 6.4 为什么服务设计、工作流蓝图和可选资料放在任务包旁边

优点：

- 修改代码时容易看到当前需求、工作流蓝图和可用资料；
- 代码评审可以在同一改动中查看当前需求、设计和代码；
- 不同服务的材料不会混在一个大目录里；
- 删除或迁移一个任务时能一起处理相关资料；
- AI 可以先定位当前任务包，而不必扫描整个 business/docs。

风险：

- docs 位于 src/business_platform 下，构建 Wheel 时可能被意外打包；
- 需求资料可能包含内部信息、个人信息或许可证受限内容；
- 大型 PDF、录音或图片会让 Git 仓库膨胀。

因此正式实施时，建议在 business/pyproject.toml 中显式检查并配置构建排除规则，确保
verticals/**/docs/** 不进入运行时 Wheel，除非团队明确希望发布这些资料。哪些资料不提交 Git，
直接通过仓库中的 `.gitignore` 规则排除；本方案不为资料增加分级字段、权限分类或运行时代码机制。

## 7. 有资料时才适用的资料区规则

本节是条件性规则。只有任务确实收到需求文档、参考资料、会议纪要或外部合同等文件时，才创建
`source_materials` 和 `SOURCE_INDEX.md`。完全没有书面资料时，跳过本节；不能为了满足目录格式
而伪造资料文件。

### 7.1 originals 与 normalized 的区别

source_materials/originals 保存收到的原始版本：

- 需求文档；
- PDF、Word、表格；
- 经确认的会议纪要；
- 产品规则；
- API 或外部系统合同快照；
- 开发者明确补充的说明。

source_materials/normalized 保存为了让人和 AI 更容易阅读而产生的派生文件：

- PDF 提取文本；
- 图片 OCR；
- 表格转 Markdown；
- 录音转写；
- 带页码或段落锚点的清洗文本；
- 对多个原件的主题索引。

normalized 文件必须写明来源，不能冒充 originals。

### 7.2 原件不可静默覆盖

原件更新时应：

1. 保存新版本；
2. 在 SOURCE_INDEX.md 增加或更新 revision；
3. 标明旧版本是否失效；
4. 说明哪些需求可能受影响；
5. 让现有工作流蓝图回到 NEEDS_REVIEW，而不是继续保持已批准状态。

### 7.3 建议的资料命名

~~~text
SRC-001__business-requirements__v1.0.pdf
SRC-002__confirmed-meeting-notes__2026-08-20.md
SRC-003__external-api-contract__2026-08-18.yaml
~~~

稳定的 SRC ID 比文件名更重要。文件可以改名，工作流蓝图中的引用仍使用 SRC-001。

### 7.4 SOURCE_INDEX.md 建议字段

| 字段 | 说明 |
| --- | --- |
| source_id | 稳定 ID，例如 SRC-001 |
| 标题 | 人能读懂的名称 |
| 路径或链接 | 本地相对路径或受控外部地址 |
| 类型 | requirement、policy、meeting、example、api_contract 等 |
| 版本/日期 | 资料本身的版本，不是导入日期 |
| 权威级别 | authoritative、supporting、example_only |
| 状态 | active、superseded、draft |
| 适用范围 | 整个服务、某个 Workflow 或某些 Node |
| 完整性 | full、excerpt、transcript、ocr |
| 校验值 | 可选 SHA-256，用于确认原件是否变化 |
| 备注 | 冲突、缺页、OCR 风险或使用限制 |

### 7.5 引用格式

建议使用：

- PDF：SRC-001 p.12 或 SRC-001 pp.12-14；
- Markdown/Text：SRC-002 L40-L58；
- 表格：SRC-003 sheet=产品规则 row=18；
- 会议纪要：SRC-004 section=已确认决策；
- 无稳定位置的材料：SRC-005，并在引用旁解释主题。

AI 不应编造不存在的页码或行号。无法定位时写“文档级引用，无稳定位置”即可，不要求开发者
为了补齐格式重新制作资料。

### 7.6 用 `.gitignore` 决定哪些资料不提交

本方案不建立 public、internal、restricted、local_only 等资料分类，也不在系统或代码框架中增加
资料权限机制。需要保留在开发者本地、但不希望提交到 Git 的文件或目录，直接在仓库适用的
`.gitignore` 中添加明确规则；是否提交由开发者通过这些规则控制。

使用时只需注意：

- 放入资料前先确认目标路径已经被 `.gitignore` 匹配；
- 提交代码前通过 Git 状态确认这些资料没有进入待提交列表；
- `.gitignore` 不会自动停止跟踪已经提交过的文件，已经被 Git 跟踪的资料需要单独处理；
- 本方案不要求为被忽略的资料建立机密级别字段或代码层权限对象。

任何 API Key、密码、Session、Authorization Header 都不属于业务需求资料，禁止保存在这里，
不能把 `.gitignore` 当成保存系统秘密的安全机制。

## 8. 工作流蓝图的文档状态与版本

### 8.1 建议状态

| 状态 | 含义 | 是否允许编码 |
| --- | --- | --- |
| DRAFT | AI 或开发者正在整理 | 否 |
| NEEDS_CLARIFICATION | 存在阻塞问题、需求冲突或资料冲突 | 否；除非只做明确授权的技术原型 |
| READY_FOR_REVIEW | 内容完整，等待开发者审阅 | 否 |
| APPROVED_FOR_IMPLEMENTATION | 指定 revision 已由开发者明确批准 | 是 |
| IMPLEMENTED | 已有代码与设计—代码核对表，蓝图与实现已经完成核对 | 已完成 |
| SUPERSEDED | 已被新定义版本取代 | 只用于恢复或审计，不再修改 |

### 8.2 三种版本不能混为一个

工作流蓝图中应分别记录：

- blueprint_schema_version：工作流蓝图模板本身的版本；
- blueprint_revision：这份文档内容的修订号；
- target_definition_version：计划生成的 TaskDefinition.version。

修改错别字不一定需要新的 TaskDefinition 版本；修改稳定 Step ID、拓扑、输入合同、输出规则、
Interaction 或 Convergence 行为通常需要新的 definition version。是否升级应在一致性审查时
显式判断。

### 8.3 批准绑定精确 revision

批准记录至少包括：

- approved_blueprint_revision；
- approved_source_index_revision（存在 SOURCE_INDEX 时才填写）；
- 批准时采用的当前需求基线说明；
- target_definition_version；
- 批准人或确认者的可识别名称；不记录业务、产品、工程等角色；
- 批准日期；
- 尚未阻塞实现的已知问题；
- 允许采用的假设 ID。

“我大概看过了”不能证明后来被 AI 修改的版本也得到批准。

## 9. 工作流蓝图的标准结构

每份工作流蓝图建议固定包含以下章节。标为“必须”的章节不能删除；不适用时填写“不适用及原因”。

### 9.1 文档元数据

建议使用简短 YAML Front Matter：

~~~yaml
---
blueprint_schema_version: "0.9"
blueprint_id: "BP-insurance-insurance-plan-recommendation"
blueprint_revision: "0.3"
status: "READY_FOR_REVIEW"
service_id: "insurance.plan-recommendation"
workflow_namespace: "insurance"
task_definition_name: "insurance-plan-recommendation"
target_definition_version: "11"
requires_subject: true
source_index: "../../source_materials/SOURCE_INDEX.md"
source_index_revision: "2"
created_at: "2026-08-20"
updated_at: "2026-08-20"
implementation_paths:
  - "../../../workflow.py"
---
~~~

Front Matter 只保存稳定元数据，不应把整张 DAG 塞进 YAML。

`source_index` 和 `source_index_revision` 是可选字段，只在任务确实存在 `SOURCE_INDEX.md` 时填写；
没有书面资料时直接省略，不能填写虚构路径或占位版本。

### 9.2 一页审核摘要

必须让开发者在几分钟内看到：

- 这个 Workflow 为谁解决什么问题；
- 入口和成功结果；
- Node 数、并行点、Dispatch、Subworkflow 和人工等待点；
- 写操作和不可逆操作；
- Node/Workflow Convergence；
- 当前阻塞问题数量；
- AI 新增设计数量；
- 当前需求冲突和待确认事项数量；
- 相比上一 revision 的设计规则变化；
- 建议开发者优先检查的三到五项高风险内容。

### 9.3 范围与非目标

必须明确：

- 触发条件；
- 业务主体；
- 前置条件；
- 结束条件；
- 本 Workflow 负责什么；
- Service 层负责什么；
- Subject Memory 或其它服务负责什么；
- 明确不负责什么。

这一节用于防止把整个垂直服务都塞进 DAG。

### 9.4 术语表

对现有输入中含义可能不同的词给出唯一解释。例如“审核”可能是 Rule 校验、AI Evaluator、人类
Review 或合规审批，必须拆开定义。

### 9.5 当前需求核对表

每条当前要求使用稳定 ID。建议字段与第 5.8 节一致：

| ID | 当前要求 | 类型/优先级 | 当前状态 | 确认情况 | 映射位置 | 最近变更 | 已知依据（可空） |
| --- | --- | --- | --- | --- | --- | --- | --- |
| REQ-001 | 示例要求 | 功能/MUST | 当前有效 | 开发者已确认 | NODE-01 | 首次建立基线 | 无单独需求文档 |

规则：

- 一条记录只表达一个能够明确说明和核对的要求；
- 当前要求与旧版本要求分开，不能把相互冲突的两个版本写在同一行；
- 示例不能自动升级为强制规则；
- 已知依据是可选项；有资料就记录位置，没有资料就如实记录开发者确认、历史口头要求或未知；
- 开发者已确认的无资料要求可以是正式需求；AI 推断且尚未确认的内容必须引用 ASM 或 Q；
- 每条 MUST 要求最终必须映射到 Node、服务职责范围、数据合同、全局规则或明确的 out-of-scope；
- 已取消或已被替代的要求必须标明状态，并指向替代它的 REQ 或 DEC；
- 不允许为了达到“100% 覆盖”而把未知内容强行映射到一个无关 Node。

### 9.6 Workflow 级合同

必须包含：

- workflow_namespace、name、version；
- requires_subject 及 subject 从哪里解析；
- 根输入 Model 的字段级草案；
- 正式结果和 result_step；
- 是否读取 TaskMemoryContext；
- 是否允许模型看到记忆；
- WorkflowAgent 负责什么、禁止什么；
- 总 Loop Budget；
- 运行前条件；
- 完成、取消和失败处理规则；
- 对外展示结果与内部审计结果的区别。

### 9.7 DAG 总览

必须同时有：

1. 面向人的 Mermaid 图；
2. 正式拓扑表。

这里的“拓扑表”不是单独的文档，也不是另一份 YAML 或 JSON 文件。它就放在**每个
TaskDefinition 自己的工作流蓝图 Markdown 文件中**：按照第 19 节模板，`## 7. Mermaid DAG`
之后紧接着写 `## 8. 正式拓扑表`。例如
`docs/workflow_blueprints/tutorial-write-article/v4.md` 内部就同时包含 Mermaid 图和这张表。
Mermaid 便于阅读；表中的“稳定 Step ID”和“直接依赖”才是 DAG 依赖关系的唯一正式定义处。

示例：

~~~mermaid
flowchart LR
    A["load-profile"] --> B["review-profile-draft"]
    B --> C["archive-profile"]
    C --> D["confirm-budget"]
    C --> E["confirm-existing-coverage"]
    D --> F["pricing subworkflow"]
    E --> F
    F --> G["verify-claims"]
    G --> H["final-report"]
~~~

拓扑表建议字段：

| Node ID | 稳定 Step ID | 类型 | 目标 | 直接依赖 | Agent 模式 | Interaction | Convergence | 副作用 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| NODE-01 | load-profile | SKILL | insurance-plan-load-profile@x | 无 | DISABLED | 无 | 无 | READ |

拓扑表规则：

- 直接依赖全部写在表中；
- 不使用“同上”“前一步”这类不稳定表达；
- Mermaid 必须由同一组 Step ID 绘制；
- 并行是“拥有相同已满足依赖且可同时就绪”，不能只因为图上并排就称为并行；
- fan_out 在当前 Runtime 中仍是定义期展开的固定节点，不能写成运行时任意增图；
- Dispatch 候选必须是固定 Skill 或固定版本 Subworkflow；
- Subworkflow 必须写完整 namespace、name、version，以及显式 `MAPPER` 或 `LLM` handoff；
- 可由固定输入和依赖确定取得的字段使用父 Workflow 局部 Mapper，不能用 LLM 复制。

### 9.8 数据流与所有权

至少列出：

- 根输入字段；
- Subject Memory 字段；
- 各 Node 的正式输出；
- Subworkflow handoff；
- 用户 Interaction 回答；
- 服务端派生字段；
- 最终结果字段。

每个字段标明所有者：

| 字段 | 所有者 | 权威来源 | 谁可修改 | 生命周期 | 敏感性 |
| --- | --- | --- | --- | --- | --- |
| customer_id | 用户事实/Runtime 绑定 | 已校验 Capability 输入 | 启动后无人可更换 | 整个任务 | internal |

这张表能发现“模型填写后又被 Handler 覆盖”“父子流程重复推断”和“系统字段暴露给模型”等问题。

### 9.9 Node 详细设计

每个拓扑表中的 Node 必须有且只有一个详细章节，使用第 10 节模板。

### 9.10 Dispatch 设计

每个 Dispatch 额外写明：

- 固定候选 ID；
- 每个候选的精确目标与版本；
- `selector` 是 `RULE`、`LLM` 还是 `RULE_AND_LLM`；
- Rule 的允许集、硬过滤和可选推荐职责；
- `confirmation` 是 `ALWAYS`、`WHEN_AMBIGUOUS` 还是 `NEVER`；
- 动态 `confirmation_prompt` 由谁确定性生成；
- 唯一结论和歧义分别怎样处理；
- Rule 与 LLM 冲突时怎样展示两份结构化推荐；
- 最终选择的可信来源；
- 禁止选择的相似分支。

### 9.11 Subworkflow 设计

每个 Subworkflow 额外写明：

- 为什么需要独立 TaskDefinition；
- child 的精确版本引用；
- parent → child 字段映射；
- handoff mode；使用 Mapper 时写稳定名称和逐字段来源，使用 LLM 时写必须由模型判断的内容；
- 哪些字段必须原样复制，哪些由 Runtime 注入；
- child 是否需要 subject；
- child 正式结果合同；
- child 等待、失败、取消怎样向 parent 传播；
- 是否存在 Workflow Convergence；
- parent 不能读取或猜测的 child 内部状态。

### 9.12 Interaction 目录

把所有等待点集中列出：

| Interaction ID | Node | 类型 | 展示内容生成者 | 回答合同 | 接受后 | 拒绝/修改后 | 是否阻塞 |
| --- | --- | --- | --- | --- | --- | --- | --- |

Review、Confirmation、Input、Selection 必须分别描述，不能统一写成“等待用户回复”。

### 9.13 Convergence（质量收敛循环）目录

每个质量循环写明：

- `scope`（质量循环的作用范围）：`NODE` 表示只反复生成和评估当前 Node 的候选结果；
  `WORKFLOW` 表示对整个 Workflow 的正式结果进行评估，不通过时创建新的 Workflow Run；
- `Producer`（候选结果生产者）：负责首次生成以及根据反馈修订候选结果的 Node 或 Workflow；
- `Candidate`（待评估的候选结果）合同：明确交给评估者检查的数据结构、字段和版本；
- `Evaluator`（评估者）的类型和版本：明确由哪个评估定义判断候选结果是否达到要求；
- `rubric`（评估标准）：列出稳定的评估项 ID、每一项检查什么，以及怎样才算达到要求；
- `ACCEPT`、`ITERATE`、`NEEDS_HUMAN`、`FAIL` 的处理规则：分别说明“接受候选结果”、
  “带反馈继续修改”、“转交人工处理”和“质量循环失败”之后怎样继续；
- `iteration_feedback`（迭代反馈）的可见性：说明本轮评估意见是否以及怎样提供给下一轮
  `Producer`；
- `max_iterations`（最大迭代次数）：允许“生成—评估—修改”最多执行多少轮；
- `no_progress_limit`（无进展次数上限）：连续多少轮没有实质改进后停止继续迭代；
- 耗尽策略：达到最大迭代次数或无进展上限后，是转人工、接受当前结果还是失败；
- `Evaluator` 异常策略：评估者执行出错、输出不合法或无法判断时怎样处理；
- 副作用上限：质量循环反复执行时，哪些写操作不得重复，以及最多允许发生几次；
- 人工升级：什么情况下转交人工、向人工展示什么，以及人工处理后怎样继续；
- 旧 `Candidate`（历史候选结果）和 `Run`（运行记录）的审计保留方式。

### 9.14 失败、警告与恢复矩阵

必须区分：

| 情况 | 分类 | 是否执行过副作用 | Workflow 状态 | 用户看到什么 | 是否可自动重试 | 恢复方式 |
| --- | --- | --- | --- | --- | --- | --- |

至少覆盖：

- 缺少用户事实；
- Tool JSON 或 input_model 不合法；
- 业务引用未知或歧义；
- 可接受但不完美的业务结果；
- 用户拒绝 Candidate；
- 并发版本变化；
- Handler 开始前失败；
- Handler 开始后异常；
- Subworkflow 失败；
- Result Contract 失败；
- Evaluator 或 Human prompt builder 失败；
- Loop 耗尽；
- 取消和暂停。

“warning 继续”与“hard failure 终止”必须来自业务要求或明确设计决策，不能由实现 AI 临时选择。

### 9.15 非功能约束

按适用性说明：

- 模型输出长度和 Schema 大小；
- 超时边界；
- 并发与 lease；
- 幂等和 effect ledger；
- 数据权限与主体隔离；
- 隐私和日志；
- 可恢复性；
- 可观测性；
- 外部依赖；
- 性能；
- 成本和 Token；
- 版本兼容。

### 9.16 需求—设计双向核对表

需求到设计：

| Requirement | 当前状态 | 工作流蓝图位置 | Node/合同/服务规则 |
| --- | --- | --- | --- |

设计到依据：

| Node/规则 | 当前需求 | 平台依据 | 已批准 DEC | AI 新增项 | 批准状态 |
| --- | --- | --- | --- | --- | --- |

这样既能发现当前需求遗漏，也能发现“找不到当前需求、平台约束或已批准决策的多余设计”。

### 9.17 AI 新增与待确认事项

使用第 11 节的集中清单，不能把这些内容散落在 Node 文本里。

### 9.18 审批与需求变更记录

必须列出：

- 每个 blueprint revision 的设计规则变化；
- 资料清单 revision（存在 SOURCE_INDEX 时）；
- 当前需求基线说明；
- 每项需求的新增、修改、取消或替代结论；
- 已解决问题；
- 新增/删除的假设；
- 批准信息；
- 是否要求新的 TaskDefinition.version；
- 已实现代码的 commit 或 PR；
- 设计—代码核对表路径。

## 10. 每个 Node 的固定字段

下面是建议的完整模板。字段较多，是因为真实风险通常藏在“怎么做”之外。对简单节点可以写得
很短，但不能无声省略。

### NODE-XX：稳定 Step ID — 人类可读名称

#### A. 身份与拓扑

| 字段 | 内容 |
| --- | --- |
| Node ID | NODE-XX |
| 稳定 Step ID | 英文、稳定、可持久化 |
| 类型 | SKILL / DISPATCH / SUBWORKFLOW |
| 目标 | Skill 名称与版本，或 Subworkflow 精确引用 |
| 直接依赖 | 全部 depends_on |
| 下游消费者 | 哪些 Node 读取本输出 |
| 是否允许跳过 | 是/否及业务依据 |
| 需求引用 | REQ、NFR、DEC、PLATFORM ID |

#### B. 业务目的

- 用一句话描述完成后的业务状态；
- 解释为什么它值得成为独立 Node；
- 明确不负责的相邻责任；
- 给出可观察的完成条件。

错误示例：“处理客户资料。”

较好示例：“读取当前 owner 对指定 customer_id 可访问的正式客户档案，冻结版本化快照供后续
Review；不修改档案，也不推断缺失字段。”

#### C. 允许读取的输入

输入必须按来源列出：

| 字段/对象 | 类型 | 必填 | 权威来源 | 允许的提供者 | 校验 | 缺失时行为 |
| --- | --- | --- | --- | --- | --- | --- |

来源只允许明确类型，例如：

- task business input；
- dependency output: step-id.field；
- TaskMemoryContext；
- current iteration_feedback；
- Runtime 受控身份；
- 当前 Interaction 回答；
- 外部只读系统。

禁止写“从上下文获取需要的数据”。如果 Node 不应读取 Agent 历史，也应明确写出。

#### D. 正式输出合同

| 字段/对象 | 类型 | 生成者 | 业务含义 | 下游用途 | 校验/不变量 |
| --- | --- | --- | --- | --- | --- |

还要说明：

- Candidate 与正式 output 的区别；
- 空成功是否允许；
- warning 放在哪里；
- 哪些字段由模型生成，哪些由 Handler 派生；
- 是否包含用户可展示正文；
- 是否包含只供审计的数据；
- 输出不合法时属于哪类失败。

#### E. 执行责任分配

| 责任 | AI | Python Handler | Runtime | 人类 | 外部系统 |
| --- | --- | --- | --- | --- | --- |
| 示例 | 形成文案草稿 | 计算合计 | 校验身份 | 审核 | 查询保单 |

普通 Skill 必须明确 `agent_mode`：

- REQUIRED：为什么模型必须参与，唯一 Tool 要生成什么；
- DISABLED：为什么可信输入足以确定性执行；

Dispatch 不使用 `agent_mode`，必须单独说明 `selector` 与 `confirmation`；Subworkflow 也不
使用 `agent_mode`，必须说明 `MAPPER` 或 `LLM` handoff。两者都不能伪装成 DISABLED Skill；
Mapper 也不是一个单独的 Workflow Step。

#### F. 处理步骤

按顺序写业务算法：

1. 读取哪些已校验输入；
2. 执行哪些确定性校验；
3. 模型在什么封闭合同内生成什么；
4. Handler 如何规范化和派生字段；
5. 如何校验引用和跨字段关系；
6. 如何形成 Candidate、Interaction 或正式输出；
7. 如何持久化副作用证据；
8. 完成后解锁哪些 Node。

“调用 AI 完成”不是可实现的处理说明。

#### G. 必须满足与禁止发生

分别列出：

- MUST；
- MUST NOT；
- SHOULD；
- MAY。

这里适合记录身份不可变、产品白名单、金额不能为负、不得根据旧 Agent 历史猜 ID 等规则。

#### H. 用户交互

如果没有，写“不适用：本节点不产生 Interaction”。

如果有，写：

- Interaction 类型；
- prompt/display 由谁构造；
- 回答 Model；
- Interaction ID 如何受控；
- 接受；
- 拒绝；
- 修改；
- 重复回答；
- 旧回答；
- 恢复后的行为。

#### I. Convergence

如果没有，写“不适用：一次执行产生正式输出”。

如果有，写完整 Node/Workflow Scope、Evaluator、Candidate、反馈、预算、耗尽和升级策略。

#### J. 副作用、幂等与并发

必须写：

- SideEffectLevel；
- 外部/数据库写入；
- 幂等键；
- effect ledger；
- expected_version；
- 执行开始的证据；
- 执行后异常是否需要只读 Probe；
- 是否要求用户 Confirmation；
- 重复请求的结果。

#### K. 错误与恢复

| 错误 | 发生阶段 | 是否可由模型修正 | 状态 | 根因码建议 | 恢复 |
| --- | --- | --- | --- | --- | --- |

#### L. 可观测性与隐私

- 关键日志事件；
- 需要保留的完整诊断；
- 不应进入普通日志的平台秘密；
- 需要记录的模型、Prompt、Tool Schema 和版本；
- 敏感数据范围。

#### M. AI 新增与待确认事项

列出本 Node 关联的 ASM、PROP、CONFLICT、Q ID。不能写“无”来掩盖实际上出现在处理步骤中的
自由发挥。

## 11. 如何管理 AI 新增内容与待确认事项

AI 根据现有输入额外提出的设计，以及因信息缺失而采用的临时假设，都必须集中列入“AI 新增与
待确认事项”，由开发者逐项审核；不能直接混入正式工作流蓝图。

其中某一项经开发者批准后，才能通过明确的 DEC 记录写入正式拓扑、Node 合同或其它正式设计
章节；集中清单仍保留该事项及其审批结果，便于以后知道这项设计不是开发者直接提出或平台已经
规定的要求。

这里的“AI 新增”是指开发者当前要求和现有平台规则没有直接要求、由 AI 额外提出的设计。例如新增
一个审核步骤、默认值、异常分支或自动重试。“待确认事项”是指信息缺失、互相冲突或表述不清，
暂时还不能成为正式设计规则的假设和问题。

### 11.1 建立集中清单

建议使用：

| ID | 类别 | 内容 | 为什么出现 | 缺少的依据 | 影响范围 | 风险 | AI 建议默认值 | 是否阻塞 | 审批状态 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| ASM-001 | TEMPORARY_ASSUMPTION | 示例 | 现有输入未说明 | 缺少开发者确认 | NODE-03 | 高 | 暂停并询问 | 是 | pending |

### 11.2 哪些问题必须阻塞编码

默认把以下问题视为阻塞：

- 改变 DAG 拓扑或分支；
- 决定是否写数据或调用外部系统；
- 决定业务主体或跨主体权限；
- 改变金额、费率、计价或合规结论；
- 决定是否需要人工批准；
- 决定 hard failure、warning 或自动接受；
- 决定用户可见正式结果；
- 决定是否允许自动重试副作用；
- 决定 Subworkflow 的输入输出边界；
- 两项已经确认的要求冲突，或两份 authoritative 资料冲突。

非阻塞候选通常只包括：

- 不影响合同的内部变量名；
- 文档章节顺序；
- 可随时替换的展示性示例；
- 已有规范唯一决定的机械映射。

即使不阻塞，也要记录。

### 11.3 AI 必须给出“最小设计”和“增强建议”

为避免 AI 为了显得完整而把建议混入主方案，要求它分开输出：

- 最小可满足设计：只实现明确需求与平台必需约束；
- 可选增强：改善体验、性能或运维，但不是当前必需；
- 不建议现在做：证据不足或复杂度不值得；
- 待确认：需要业务或开发者选择。

只有被批准的增强才进入正式 DAG。

### 11.4 AI 不得静默解决冲突

遇到冲突时应：

1. 列出冲突的两个要求，以及能够找到的资料位置或确认情况；
2. 解释冲突对哪些 Node、Model 和下游设计有影响；
3. 给出两个或多个可选处理；
4. 推荐一个方案并说明代价；
5. 把工作流蓝图状态设为 NEEDS_CLARIFICATION；
6. 等开发者确认后记录为 DEC。

## 12. 从现有输入生成工作流蓝图的标准流程

建议把一次生成拆成多个有边界的 Pass。可以由同一个 AI 分轮完成，也可以由不同 AI 分工，但
不能把“提取需求、设计 DAG、审查自己、直接编码”压在一次响应里。

### Pass 0：范围确认

输入：

- 目标服务/任务包；
- 开发者当前说明；
- 是否存在需求文档或参考资料，以及资料目录（如果有）；
- 当前代码是否存在；
- 是新建、改版还是补写 as-built 工作流蓝图；
- 当前哪些要求已确认，哪些仍不确定；
- 存在多份资料时，哪些资料优先级更高。

输出：

- 预计创建哪些 TaskDefinition；
- 哪些属于 Service 层而不是 Workflow；
- 当前需求缺失和待确认事项；
- 初步风险。

### Pass 1：整理现有输入

如果存在 `SOURCE_INDEX`，AI 先读取索引，再逐份读取 active 且适用的资料，并记录：

- 成功读取；
- 无法读取；
- 只读到节选；
- OCR 或格式风险；
- 版本冲突；
- 外部链接的快照日期。

资料未读完时，不允许声称“已根据全部材料生成”。

如果没有需求文档或参考资料，本 Pass 不阻塞工作流蓝图生成。此时记录“无书面资料，以开发者
当前说明和本次审核结论为需求基线”，然后直接整理开发者提出的当前要求。不能为了让流程看起来
完整而生成虚构的 `SOURCE_INDEX`。

### Pass 2：只提取需求，不设计 DAG

输出当前需求核对表、术语表、冲突和缺失信息。这个 Pass 禁止提前发明 Node。

这样开发者可以先发现“AI 是否准确记录了我现在的要求”，而不是在一张复杂图里寻找误解。已有
资料只作为可选依据，不取代开发者对当前需求状态的确认。

### Pass 3：确定 Vertical Service 的职责范围和 Workflow 的拆分范围

回答：

- 用户进入哪个 Vertical Service；
- Lead 只看到哪个 Gateway Tool；
- 服务内有哪些 Capability；
- 哪项 Capability 启动主 Workflow；
- 一个 Workflow 是否需要拆成多个可独立版本化的 Subworkflow；
- 哪些操作属于 Subject Memory 或另一个服务；
- 哪些身份和目标必须在创建任务前确定。

只有这一层明确后，才开始画 DAG。

### Pass 4：形成最小 DAG

先只使用明确需求和平台必需约束，生成：

- Workflow 级合同；
- Mermaid；
- 正式拓扑表；
- 每个 Node 成立的理由；
- 人工等待点；
- 子流程边界；
- 质量循环边界。

不要在此 Pass 填充大量 Prompt 文案。

### Pass 5：补全 Node 合同

逐 Node 填写第 10 节全部字段，并建立数据所有权和下游消费关系。

### Pass 6：整理 AI 新增与待确认事项

把前面所有未直接来自开发者当前要求、已知资料或平台约束的内容重新集中审查。特别检查：

- 新增字段；
- 新增默认值；
- 新增异常分支；
- 新增审核；
- 新增自动重试；
- 新增警告；
- 新增外部依赖；
- 新增模型判断；
- 资料中的示例是否被误当成规则。

### Pass 7：独立反向审查

最好由没有参与初稿生成的 AI 或独立上下文执行，只产出审查意见，不直接静默改文档。

审查分四个方向：

1. 当前需求覆盖：每条 MUST 是否有明确落点；
2. 无依据设计：每个 Node/规则是否能对应当前需求、平台约束或已批准 DEC；
3. 图和合同一致：边、输入、输出、交互、循环是否自洽；
4. 平台可实现性：是否能映射到当前 Service/Workflow Runtime。

### Pass 8：开发者审核

推荐阅读顺序：

1. 一页摘要；
2. 阻塞问题和 AI 新增与待确认事项；
3. Mermaid 与拓扑表；
4. 写操作、人工审核、主体和金额等高风险 Node；
5. 需求—设计双向核对表；
6. 其余 Node 细节。

开发者的修改应直接进入工作流蓝图，并形成 DEC 记录，不要只在聊天里说一句后让文档失去依据。

### Pass 9：批准并冻结

满足以下条件后才能标记 APPROVED_FOR_IMPLEMENTATION：

- 当前需求基线及其确认情况已经记录；
- 存在 `SOURCE_INDEX` 时，所有 active 资料已读或明确排除；
- 所有 MUST 需求有明确的蓝图落点；
- 所有 Node 有完整合同；
- 所有阻塞问题已解决；
- 所有高风险假设已批准或删除；
- Mermaid 与拓扑表一致；
- 输入输出和字段所有权完整；
- Interaction、Convergence 和失败矩阵完整；
- target_definition_version 已确定。

## 13. 实现阶段不再手工重写业务 Prompt

开发者现在的痛点之一，是需要把理解整理成一个“适合 AI 写代码的 Prompt”。采用工作流蓝图后，
不应再次把工作流蓝图压缩成另一份长 Prompt，否则重新引入一次信息损失。

实现 AI 的固定启动说明可以很短：

~~~text
请先完整阅读仓库 AGENTS.md、目标模块说明、
business/docs/development-standards/TOOL_CALL_RELIABILITY_GUIDE.md，
以及下面指定的 APPROVED_FOR_IMPLEMENTATION 工作流蓝图。如果工作流蓝图声明了
SOURCE_INDEX，再额外读取该索引和适用资料。

以已批准工作流蓝图中的正式定义为实现依据，不得根据原始资料、旧对话或代码现状静默推翻已经
批准的设计，也不得解决其中仍标为阻塞的开放问题。先输出“蓝图—当前代码差异清单”和实现计划，
再开始实现。
任何为了可实现性而需要改变拓扑、输入输出、Interaction、Convergence、副作用或失败处理规则的
事项，必须先停止相关编码，把差异写回工作流蓝图并请求审批。完成后生成设计—代码核对表。

目标工作流蓝图：
<path>
~~~

对存在原始资料的新 Workflow，资料可以作为复核依据一起提供，但实现 AI 不应绕过批准记录自行
选另一个设计。没有原始资料时，已批准工作流蓝图就是实现阶段的当前需求与设计基线。

## 14. 工作流蓝图到当前代码的映射规则

### 14.1 Workflow 级

| 工作流蓝图内容 | 实现要求 |
| --- | --- |
| namespace/name/version | workflow(...) 中精确声明 |
| requires_subject | 创建 TaskInstance 前由服务解析并绑定 |
| 根输入 | 封闭 Pydantic input_model |
| Workflow 说明 | TaskDefinition.description |
| Agent 职责 | WorkflowAgentDefinition.system_prompt |
| 记忆可见性 | include_memory_context 明确配置 |
| Workflow Convergence | TaskDefinition.convergence + result_step_id + result_model |
| 总预算 | LoopBudget |

WorkflowAgentDefinition.model_name 默认使用 None 继承宿主默认模型，不能假定存在名为 default
的模型别名。

### 14.2 Node 级

| 工作流蓝图内容 | 实现要求 |
| --- | --- |
| 稳定 Step ID | .step/.parallel/.serial/.fan_out 展开的固定 ID |
| 直接依赖 | after 编译后的 depends_on 与拓扑表一致 |
| 确定性节点 | StepAgentMode.DISABLED |
| AI 生成节点 | StepAgentMode.REQUIRED + 唯一 Tool |
| 输入合同 | SkillDefinition.input_model |
| 输出合同 | SkillDefinition.output_model |
| 副作用 | side_effect + 写策略/副作用记录 |
| Node Convergence | WorkflowStep.convergence |
| 可跳过 | allow_skip，且必须有明确业务依据 |

每个活动 Skill 都必须有正式 output_model。无参数 Skill 也使用 extra=forbid 的封闭空 Model，
不能使用裸字典。

### 14.3 Dispatch

- 候选在定义期固定，并且一次只选择一个 Skill 或固定版本 Subworkflow；
- `selector=RULE` 完全不调用 LLM，`RULE_AND_LLM` 固定先执行 Rule 再调用 LLM；
- Rule 的允许集是硬约束，LLM 不能跳出白名单或 Rule 允许集；
- `confirmation=WHEN_AMBIGUOUS` 按能否形成唯一结论判断，不按候选数量判断；
- `confirmation=NEVER` 遇到歧义必须确定性失败；
- 用户 Selection 使用真实 `WorkflowInteraction`；
- Dispatch 不等于 ServiceAgent Capability 选择，也不负责多路并行或结果聚合。

### 14.4 Subworkflow

- 使用精确 namespace、task_name、definition_version；
- 调用边显式选择 `MAPPER` 或 `LLM`，不允许默认模式、混合模式或错误后回退；
- Mapper 由父 Workflow 局部绑定，只读取业务投影和固定快照，不产生模型 Usage；
- parent 只传显式业务输入；
- child 不读取 parent Agent 消息历史；
- 编排保留字段不能进入领域 input_model；
- 需要主体的 child 在创建时已有同一 subject；
- child 失败向上复制同一 WorkflowFailure 根因。

### 14.5 Interaction

- Input、Confirmation、Review、Selection 使用真实持久化 Interaction；
- 下一轮通过受控 Continuation 精确回答；
- 普通模型文本不能代表 Interaction 已解决；
- 批准与拒绝具有确定的状态迁移规则；
- 入站 Continuation 在同一 Agent Run 只消费一次。

### 14.6 Service 层

- 一个垂直服务只向 Lead 暴露一个 Gateway Tool；
- Capability 必须有强类型输入输出和 Completion Policy；
- Workflow Primary 和写操作通常 RETURN_IMMEDIATELY；
- subject、TargetPolicy、Invocation、Run、lease 的约束在 Handler 前完成；
- Workflow Node 不能被直接展开成 Lead Capability；
- ServiceInvocation 关系不能借用 Workflow parent task 字段。

## 15. 设计—代码核对表

设计—代码核对表不是 Workflow 运行后交给客户的业务报告，也不是新的运行时组件。它是开发
完成后的核对材料，用来逐项回答：“工作流蓝图要求怎样做，对应代码在哪里，代码实际上怎样做，
两者是否一致？”

它主要防止实现 AI 因为编码方便，悄悄改变 Step、依赖、输入输出、Interaction、Convergence、
副作用或失败处理规则。第一阶段可以由实现 AI 填写、开发者审核；以后如果人工核对确实成为明显
负担，再考虑自动导出部分拓扑和 Schema 事实进行比较。

代码完成后必须生成一份设计—代码核对表，至少包含：

### 15.1 身份与版本

- 工作流蓝图路径和 blueprint revision；
- source index revision（存在 SOURCE_INDEX 时）；
- TaskDefinition key；
- 实现 commit/PR；
- 已知偏差。

### 15.2 拓扑对照

| 工作流蓝图 Step ID | 代码位置 | kind | depends_on | target/version | 结果 |
| --- | --- | --- | --- | --- | --- |

### 15.3 合同对照

| 工作流蓝图合同 | Pydantic Model | Runtime 校验或转换位置 | 结果 |
| --- | --- | --- | --- |

### 15.4 行为对照

| 工作流蓝图中的关键行为 | 代码位置或对象 | 实际实现 | 结果 |
| --- | --- | --- | --- |

### 15.5 偏差

偏差只允许三种状态：

- resolved：代码或工作流蓝图已修正；
- approved_exception：开发者明确批准，并记录原因；
- blocking：不能合并。

不能写“实现略有不同”后继续合并。

## 16. 以后是否需要自动检查（当前不是必做内容）

工作流蓝图驱动开发的核心流程到第 15 节已经完整：开发者和 AI 共同整理当前需求、编写并审核
工作流蓝图，AI 再依据批准后的工作流蓝图编写现有 `TaskDefinition`、`WorkflowStep`、
`SkillDefinition` 等代码对象，最后由开发者审核设计—代码核对表。

因此，采用本方案**不要求**另外开发“让机器读取蓝图、再按蓝图生成代码”的工具、检查脚本或
新的 Workflow Runtime，也不要求立即接入 CI。工作流蓝图首先是一份供开发者理解、修改和批准
的设计文档，不是必须交给机器执行的配置文件。

保留本节，是为了把自动化的边界说清楚：以后如果工作流蓝图数量明显增加，人工反复检查相同
结构已经成为实际负担，团队可以再决定是否增加辅助检查。是否开发这些工具，不影响本方案成立，
也不能作为工作流蓝图获批或开始试点的前置条件。

当前已经确认的决定是：**试行阶段不开发自动检查工具。**除非开发者以后另行明确提出，不启动
附录 A 中的工具开发，也不因为完成了若干蓝图样本就自动进入工具开发阶段。

可能采用的辅助检查设想已经移到“附录 A：以后按需要考虑的自动检查”。附录只记录备选思路，
不是当前实施步骤或已经确定的开发任务。

## 17. 推荐的分阶段落地计划

### 阶段 A（已完成）：固化已经确认的试行决策

第 20 节列出的十二项问题已经得到开发者回复。本阶段已经把结论固化在本方案中，作为阶段 B
编写 0.9 试行规范的输入基线，不再把它们当作待定项。特别是：一个 TaskDefinition 一份工作流
蓝图、第一版只手工维护 Markdown、资料是否提交由 `.gitignore` 控制、不设计批准人角色、当前
不开发自动检查工具，以及始终创建 `SERVICE_DESIGN.md`。

第 17 节只是推荐执行顺序，不会自动触发存量蓝图补写或 Workflow 重构。阶段 C 已经在开发者明确
指令下执行并关闭；阶段 D 也已收到单独指令并完成目标设计审核，当前停在编码开始之前。以后审核或升级 10086 文档
仍需要单独指令，不会因阶段 C 标记为已完成而自动发生。

### 阶段 B（已完成）：建立 0.9 试行规范和模板

已完成：

1. 从本文提炼 `WORKFLOW_BLUEPRINT_AUTHORING_GUIDE.md` 0.9 试行版；
2. 新增 `SOURCE_INDEX_TEMPLATE.md`、`SERVICE_DESIGN_TEMPLATE.md`、
   `WORKFLOW_BLUEPRINT_TEMPLATE.md` 和 `DESIGN_CODE_CHECKLIST_TEMPLATE.md`；
3. 更新 `business/docs/README.md` 和 `business/docs/development-standards/README.md`；
4. 更新根 `AGENTS.md`，为开发者明确指定的试点任务增加条件性阅读路由；
5. 明确工作流蓝图规范与 Tool 调用可靠性规范的阅读顺序和职责边界。

### 阶段 C（已完成；开发者审核与升级延期）：用 10086 的 as-built 工作流蓝图试行蓝图格式

开发者已经明确要求执行本阶段，并在 2026-08-26 决定暂不进行内容审核，先把阶段 C 标记为
已完成。这里的“阶段已完成”表示 10086 代码反向梳理、文档初稿生成和蓝图格式覆盖试验已经完成；
它不表示开发者已经认可文档内容，也不表示任何蓝图已经获得实现批准。

先选择已有的 10086 教学服务，是因为它的代码和运行结构已经存在，不需要同时完成新需求设计和
代码实现。发现蓝图字段、章节结构或表达方式有问题时，只需修改规范、模板和蓝图，试错链路更短。

这一阶段是“工作流蓝图格式和表达能力试点”，不是完整开发流程试点，也不修改现有 Workflow
代码。本阶段已经完成：

1. 根据当前代码、开发者当前说明和能够找到的资料，分别为 10086 教学服务的三个
   `TaskDefinition` 补写 as-built 工作流蓝图：`tutorial-write-article`、
   `tutorial-editorial-review` 和 `tutorial-archive-article`；
2. 检查蓝图能否清楚表达主 Workflow、Dispatch Subworkflow、单 Node Subworkflow、并行步骤、
   Interaction、输入输出合同和恢复方式；
3. 明确区分“开发者已经确认的当前要求”和“根据现有代码整理或推断的内容”；
4. 根据代码推断但尚未得到开发者确认的设计规则标为 `DERIVED` 或待确认；
5. 反向核对代码与蓝图数据流，集中记录三个高风险问题和其它 `DERIVED`、`CONFLICT`、
   `OPEN_QUESTION` 项；
6. 检查三份蓝图的固定章节、Node 字段、拓扑表、Mermaid 和实现映射是否完整落位。

下列原计划内容由开发者明确延期，不再作为“阶段 C 已完成”的前置条件：

1. 审核蓝图是否易读、字段是否足够、是否存在重复、遗漏或容易误解的表达；
2. 逐项决定 `DERIVED` 内容和三个高风险问题；
3. 根据审核结果修改 10086 服务设计、工作流蓝图、试行规范和模板；
4. 批准某个精确 blueprint revision，或把任何文档标记为 `APPROVED_FOR_IMPLEMENTATION`。

以后恢复这些工作时，把它作为单独的“10086 蓝图审核与升级”事项执行并形成新的文档 revision，
不需要为了继续工作而把阶段 C 状态重新改回进行中。

补写 as-built 工作流蓝图时必须遵守：

- 不能把代码现状伪装成最初业务需求；
- 历史依据不完整时，由开发者审核当前要求，并以批准的 blueprint revision 建立当前需求基线；
- 发现代码与当前业务期望不一致时，先记录为问题，不反向修改“需求”来迎合代码；
- 本阶段不因为补写蓝图而自动修改现有代码，也不包含代码测试或业务验收。

当前阶段 C 产物位于 `business/src/business_platform/verticals/tutorial/docs/`：

- `SERVICE_DESIGN.md`；
- `tutorial-write-article/6`、`tutorial-editorial-review/6`、
  `tutorial-archive-article/6` 三份工作流蓝图；
- 任务文档和蓝图导航 README。

反向核对发现的三个高风险问题集中记录在主蓝图第 5 节：Dispatch 两条路径没有为后续评审提供
统一的文章输入；两份各自合法的 research 全文合并后可能超过写作简报的输出上限；用户批准
`confirm-article` 后，`finish-article` 仍可能生成不同文章。主蓝图和服务设计因此保持
`NEEDS_CLARIFICATION`，两个 child 蓝图保持 `READY_FOR_REVIEW`。这些状态与“阶段 C 已完成”
并不冲突：前者表示文档是否已审核和可用于实现，后者只表示本轮格式试点工作已经关闭。AI 没有
自行批准文档或修改代码。

### 阶段 D（进行中）：基于当前实验版“保险方案推荐”试行完整开发流程

当前“保险方案推荐”是实验版本，不作为上线版本的设计基线或兼容性合同。阶段 C 已经关闭，其
延期的 10086 内容审核不再是阶段 D 的前置条件。开发者已经明确要求开始阶段 D；当前以这个实验
版本作为现状参考和问题样本，执行“整理当前要求 → 设计目标方案 → 审核工作流蓝图 → 依据蓝图
编码 → 设计—代码核对”的完整流程，将服务断代升级为面向上线要求的新版本。

本阶段允许重新判断当前服务中的每个 Node、直接依赖、Interaction、Convergence、Subworkflow、
输入输出 Model、Prompt、失败规则和服务层边界：应当删除的删除，应当修改的修改，确有必要的
新增。当前主 Workflow 的 8 个 Node、定价 Subworkflow 的 3 个 Node、两个 `TaskDefinition` 的
拆分方式以及现有版本号都只是待审核的代码事实，不能因为已经存在就默认保留；最终
`TaskDefinition` 数量和边界以开发者批准的新设计为准。

不要先追求自动化。阶段 D 已得到开发者明确指令，按下面顺序执行：

1. 整理开发者对上线版本的当前要求；有资料时才建立 `source_materials` 和
   `SOURCE_INDEX.md`，没有资料时不补造来源；
2. 盘点当前实验版的服务职责、Capability、两个 `TaskDefinition`、11 个 Node、字段合同、
   Interaction、Convergence、Prompt、副作用、失败与恢复方式，把它们标为“当前代码事实”，
   而不是自动升级为目标要求；
3. 建立当前需求核对表，逐项决定现有设计的 `保留`、`修改`、`删除`，并记录为满足上线要求
   需要 `新增` 的设计；根据代码推断且尚未确认的内容继续集中标为 `DERIVED`；
4. 更新 `SERVICE_DESIGN.md`，重新确定服务职责、Capability、主体、TargetPolicy、
   ServiceInvocation、Primary Run、正式结果和明确非目标；
5. 重新确定目标 `TaskDefinition` 和 Subworkflow 边界，并按照“一个 `TaskDefinition` 一份蓝图”
   生成目标版本工作流蓝图；不因为实验版已经采用两个 `TaskDefinition` 和 8+3 Node 结构就自动
   保留。若目标设计需要改变当前强制开发规范中的边界，必须由开发者明确批准，并在同一变更中
   同步修订相关规范，不能让蓝图和仓库规则互相冲突；
6. 完整设计并审核目标 DAG、Node 合同、Interaction、Convergence、数据所有权、Prompt 边界、
   警告、失败、恢复和副作用；所有高风险问题解决后，由开发者批准精确 blueprint revision；
7. 对具有 `version` 且发生不兼容变化的 Service、Capability、`TaskDefinition` 和 Skill 发布新的
   断代版本；发生不兼容变化的 Model 使用新的封闭 Schema，不解析旧 payload；新任务只进入新
   版本；
8. AI 只依据已批准的服务设计和工作流蓝图实现代码，不为了复用实验版代码而静默改变设计；
9. 实现完成后生成并审核设计—代码核对表，逐项说明新设计怎样映射到代码，以及旧节点和旧流程
   分别被删除、替换或保留在哪里；
10. 记录规范、模板和开发流程中仍然过重、缺失、重复或容易误解的内容，并结合 10086 文档生成
    经验与本次完整流程试点结果，决定是否已经具备把试行规范修订到 1.0 的条件；不得把延期的
    10086 开发者审核伪装成已经完成的反馈。

当前进度：第 1～9 步已经完成。当前服务设计 `0.6` 和三份 v14 蓝图 `1.0` 已完成；Service/
Capability 和三个 v14 Workflow 已按断代方式实现，版本核对表的
`blocking` 偏差为 0，当前状态为 `IMPLEMENTED`。第 10 步中“是否把试行规范升级到 1.0”的决定
没有自动执行，仍需以后由开发者单独安排；这不影响当前 v14 实现状态。

“断代式升级，不兼容旧方案”在本阶段具体表示：

- 不要求新代码读取、迁移或恢复实验版 Workflow 的持久化任务 payload；
- 不为旧 Step ID、旧 Model、旧 Prompt、旧 Capability 参数或旧任务状态增加兼容转换、fallback
  或双版本路由；
- 不为了兼容实验版而继续注册已经被新设计替代的旧 `TaskDefinition`；
- 旧数据是否保留作审计、另行清理或停止访问，需要在实施前明确记录，但阶段 D 本身不授权自动
  删除数据库中的历史数据；
- 断代只免除对旧方案的兼容责任，不免除新版本对当前 Workflow Runtime、Tool 调用可靠性规范、
  主体、权限、副作用和失败传播规则的遵守。

### 阶段 E（已并入阶段 D）：不再单独补实验版保险方案的 as-built 蓝图

原阶段 E 计划分别为实验版 `insurance-plan-pricing-convergence/11` 和
`insurance-plan-recommendation/11` 补 as-built 蓝图。现在阶段 D 已改为直接以实验版为参考，
重新设计并实现断代上线版本，因此不再先把实验版整理成一套准备长期维护或批准的正式设计基线。

阶段 D 仍然必须盘点实验版的两个 `TaskDefinition` 和全部 11 个 Node，但盘点结果用于判断哪些
内容应当保留、修改、删除或新增；正式工作流蓝图描述的是开发者准备批准和实现的目标版本。只有
开发者以后明确要求保存实验版历史设计时，才另外为版本 `11` 补 as-built 蓝图。

已经停用并从 Lead Agent 屏蔽的保障检视 Workflow `insurance/insurance-coverage-review/5` 仍不在
本试点范围内；除非开发者以后单独明确要求，否则不为它补写蓝图或恢复产品入口。

### 阶段 F（可选）：评估是否需要辅助检查

当前不执行本阶段。只有开发者以后明确重新提出自动检查需求，并且工作流蓝图数量增加、人工检查
反复产生明显负担时，才评估是否开发附录 A 中的辅助工具。即使不开发这些工具，工作流蓝图驱动
开发也已经能够正常实施。

### 阶段 G（可选）：决定是否接入 CI 或 PR 流程

当前不执行本阶段。只有开发者以后明确决定开发辅助检查，并确认检查已经稳定且确有收益后，才
决定是否接入 CI 或 PR 流程。是否接入不属于本方案当前的落地条件。

## 18. 常见失败方式与预防

### 18.1 只有 Mermaid，没有合同

预防：图只作导航，Node 输入输出、交互和失败必须有结构化章节。

### 18.2 工作流蓝图变成另一份模糊需求文档

预防：固定 ID、固定字段、当前需求状态、字段所有权和需求—设计双向核对。

### 18.3 AI 把建议写进主流程，却不登记

预防：独立 Pass 重新扫描所有不能对应开发者当前要求、平台约束或已批准 DEC 的内容；未登记增强
视为审查失败。

### 18.4 开发者批准了图，却没批准高风险细节

预防：批准记录绑定完整 blueprint revision，并把写操作、人工审核、主体、金额和失败处理规则列入
一页摘要。

### 18.5 一份工作流蓝图写整个 Service 的所有内容

预防：每个 TaskDefinition 一份；Vertical Service 的职责范围单独说明并链接。

### 18.6 同时手工维护 Markdown、YAML、JSON

预防：只手工维护一份正式 Markdown，不允许同时手工维护三份相同内容。以后如果确有需要增加
机器使用的派生视图，也只能从正式 Markdown 生成，不能形成新的手工维护版本。

### 18.7 AI 一边审查一边静默修正

预防：审查输出 findings；修改形成新的 blueprint revision，开发者能看到差异。

### 18.8 代码为了好写而改变设计

预防：任何拓扑、合同、Interaction、Convergence、副作用或失败处理规则变化先回到工作流蓝图。

### 18.9 把当前代码反推成原始需求

预防：as-built 工作流蓝图明确哪些内容根据代码整理；开发者未确认前保持待确认，不伪装成历史
需求。

### 18.10 原始资料被打进 Wheel 或泄露

预防：构建排除、`.gitignore`、禁止保存平台秘密，并在提交前检查 Git 状态；不增加资料分级或
代码层权限机制。

### 18.11 所有异常都做 hard failure

预防：失败、warning、Input、Review、Confirmation、Selection 和迭代分别建模，并有业务依据。

### 18.12 所有智能行为都交给同一个 Agent Prompt

预防：把模型职责放到具体 Workflow/Node，确定性工作放 Handler，状态与权限放 Runtime。

## 19. 一个精简的工作流蓝图模板

下面骨架可作为未来模板的起点。

~~~markdown
---
blueprint_schema_version: "0.9"
blueprint_id: ""
blueprint_revision: "0.1"
status: "DRAFT"
service_id: ""
workflow_namespace: ""
task_definition_name: ""
target_definition_version: ""
requires_subject: false
---

# <Workflow 名称>

## 1. 一页审核摘要

## 2. 范围、触发、主体、成功结果与非目标

## 3. 术语表

## 4. 当前需求核对表

## 5. AI 新增与待确认事项

## 6. Workflow 级输入、结果、Agent、记忆和预算合同

## 7. Mermaid DAG

## 8. 正式拓扑表

## 9. 数据流与字段所有权

## 10. Node 详细设计

### NODE-01: <step-id>

#### A. 身份与拓扑
#### B. 业务目的
#### C. 允许读取的输入
#### D. 正式输出合同
#### E. 执行责任分配
#### F. 处理步骤
#### G. MUST / MUST NOT / SHOULD / MAY
#### H. 用户交互
#### I. Convergence
#### J. 副作用、幂等与并发
#### K. 错误与恢复
#### L. 可观测性与隐私
#### M. AI 新增与待确认事项

## 11. Dispatch 目录

## 12. Subworkflow 目录

## 13. Interaction 目录

## 14. Convergence 目录

## 15. 失败、警告与恢复矩阵

## 16. 非功能约束

## 17. 需求—设计双向核对表

## 18. 实现映射

## 19. 审批与需求变更记录
~~~

没有书面资料时，以上 Front Matter 不填写 `source_index`。有资料时再增加：

~~~yaml
source_index: "../../source_materials/SOURCE_INDEX.md"
source_index_revision: "2"
~~~

## 20. 开发者已确认的落地决策

下面十二项问题已经得到开发者明确回复，不再作为待讨论的默认建议。正式规范和模板必须按照这些
决定编写；以后如果结论变化，再通过新的文档 revision 记录变更。

### Q-01：规范现在立即生效，还是先试行？

**已确认决定：先试行。**

0.9 试行规范已经发布；10086 的 as-built 服务设计和三份蓝图初稿已经生成。开发者已知晓仍有
文档格式、`DERIVED` 项和三个高风险问题需要审核，但决定暂不审核，先把阶段 C 标记为已完成。
这些文档仍未批准，后续审核和升级作为独立事项执行，不阻塞阶段 D。阶段 D 已收到明确开始指令，
并已根据当前实验版“保险方案推荐”完成删、改、增后的目标设计。服务设计后来升为 `0.5`，三份
v13 蓝图为 `1.0`；开发者已批准并授权编码，代码和设计—代码核对均已完成。是否发布 1.0 仍需
结合已有试点反馈，由开发者以后单独决定。

### Q-02：是否坚持“一个 TaskDefinition 一份工作流蓝图”？

**已确认决定：是，一个 TaskDefinition 一份工作流蓝图。**

一个 Vertical Service 可以有多个独立 `TaskDefinition`，因此也可以有多份工作流蓝图；不能按
整个服务只写一份大蓝图，也不能按每个 Node 拆成一份蓝图。

### Q-03：工作流蓝图是否只用 Markdown？

**已确认决定：第一版只手工维护 Markdown。**

“DAG 依赖关系在拓扑表中正式定义”中的拓扑表，就放在**每一个 TaskDefinition 自己的工作流
蓝图 Markdown 文件里**，不是另一个文档。按照第 19 节模板，它是 `## 8. 正式拓扑表`，位于
`## 7. Mermaid DAG` 之后。例如：

~~~text
docs/workflow_blueprints/tutorial-write-article/v4.md
├── 第 7 节：Mermaid DAG       # 供人直观看图
└── 第 8 节：正式拓扑表        # 正式记录每个 Step 及其直接依赖
~~~

第一版不再同时手工维护 DAG YAML 或 JSON。Mermaid 和其它摘要只帮助阅读；如果图与正式拓扑表
不一致，以同一工作流蓝图内的正式拓扑表为准。

### Q-04：有原始资料时，是否全部提交 Git？

**已确认决定：不全部提交，直接使用 `.gitignore` 控制。**

本方案不采用 public、internal、restricted、local_only 分类，也不在系统或代码框架层增加资料
分级和权限机制。开发者不希望提交的资料路径直接写入适用的 `.gitignore`；提交前检查 Git 状态。
`source_materials` 和 `SOURCE_INDEX.md` 仍然只在确有资料时创建。

### Q-05：谁有权把工作流蓝图标记为 APPROVED_FOR_IMPLEMENTATION？

**已确认决定：本方案不定义批准人角色。**

不区分产品、业务、工程或其它批准角色，也不记录批准人的角色。只有在开发者明确确认某个精确
blueprint revision 后，才能把它标记为 `APPROVED_FOR_IMPLEMENTATION`；AI 不能自行批准。批准
记录可以保留确认者的可识别名称和日期，但不增加角色或权限矩阵。

### Q-06：开放问题是否一律阻止编码？

**已确认决定：只让高风险问题阻塞，但所有问题都记录。**

拓扑、主体、写操作、金额、人工批准、正式输出和失败处理规则等高风险问题必须先解决。纯命名、
展示或其它已经具有明确临时处理方式的低风险问题，可以在完整记录后继续。

### Q-07：是否为两个现有服务补工作流蓝图？

**已更新决定：10086 补 as-built 蓝图；当前实验版保险方案不再单独补成准备长期维护的
as-built 设计基线，而是在阶段 D 中直接作为现状参考完成断代式重构。所有阶段仍须开发者明确
下达执行指令；阶段 D 的设计指令已经收到。**

当前顺序是：阶段 C 已在未批准 10086 文档的情况下关闭；开发者以后可单独安排 10086 蓝图审核
与升级，但它不再阻塞阶段 D。阶段 D 已先盘点
`insurance-plan-recommendation/11`、`insurance-plan-pricing-convergence/11` 和全部 11 个 Node，
再通过工作流蓝图明确哪些内容保留、修改、删除或新增，最后实现不兼容旧方案的新版本。原保险
方案 as-built 补写阶段已经并入阶段 D，不再作为后续独立阶段。

### Q-08：工作流蓝图是否包含完整 Agent Prompt？

**已确认决定：工作流蓝图记录 Prompt 的职责、事实边界、禁止事项和最小示例；最终实现 Prompt
可以保存在代码中，但必须在设计—代码核对表中映射。**

不能把代码中的完整 Prompt 再复制到工作流蓝图，也不能在蓝图之外维护另一份详细 Prompt 设计。
工作流蓝图中的“Prompt 设计合同”是设计规则的唯一正式定义处；代码保存最终实现文本，设计—代码
核对表负责说明两者怎样对应，以避免“双重真相”。

### Q-09：是否需要开发自动检查工具？

**已确认决定：当前不需要开发。**

试行阶段只采用人工阅读、审核和设计—代码核对。附录 A 仅保留为以后可能讨论的备选思路；除非
开发者以后重新作出明确决定，不能自动启动检查工具、代码导出对照或 CI 集成的开发。

### Q-10：现有输入和工作流蓝图使用中文还是英文？

**已确认决定：**

- 面向人的正文使用中文；
- Step ID、Model、字段、Requirement ID、错误码使用稳定英文；
- 原始术语必要时保留中英文对照。

### Q-11：是否允许实现 AI 直接修改已批准工作流蓝图？

**已确认决定：不允许静默修改。**

AI 可以提出可见的修改建议或 patch。任何设计规则变更都必须形成新的 blueprint revision，使文档
回到 `READY_FOR_REVIEW` 并由开发者重新批准；不能为了配合代码实现而在后台改写已批准蓝图。

### Q-12：是否需要单独的服务设计说明书？

**已确认决定：从第一版开始直接创建 `SERVICE_DESIGN.md`；任务 `docs/README.md` 也始终包含
服务职责范围摘要。**

`SERVICE_DESIGN.md` 正式定义完整的服务职责范围、Capability、主体与目标选择、ServiceInvocation
协调等服务层设计。`docs/README.md` 是文档入口，只保留简短的服务职责范围摘要以及指向
`SERVICE_DESIGN.md`、工作流蓝图、资料区和设计—代码核对表的链接。完整规则不在两处重复定义，
从而避免“双重真相”。

## 21. 已确认的决策汇总

以下内容是第 20 节回复和前文已经确认事项的汇总，不再是建议默认值：

1. 已发布 0.9 试行规范，当前不立即升级为 1.0 正式规范；
2. 一个 `TaskDefinition` 对应一份工作流蓝图；
3. 第一版只手工维护 Markdown，不同时手工维护 DAG YAML 或 JSON；
4. 每份工作流蓝图自己的 `## 8. 正式拓扑表` 是 DAG 依赖关系的唯一正式定义处，Mermaid 只负责
   可视化；
5. 每个服务从第一版开始创建 `docs/SERVICE_DESIGN.md`，完整定义服务层设计；
6. 每个任务 `docs/README.md` 始终包含服务职责范围摘要和文档导航，但不重复
   `SERVICE_DESIGN.md` 的完整规则；
7. 需求核对表必须记录当前要求、状态、确认情况和蓝图落点；已知依据为可选项；
8. 需求变化只要求保存结论和影响范围，不强制保存已经丢失或未留档的完整对话；
9. 每个任务包建立 `docs/workflow_blueprints`；只有确有资料时才建立 `docs/source_materials`；
10. 存在资料时，原件与 normalized 派生资料分开；不希望提交的资料直接通过 `.gitignore`
    排除；
11. 不采用 public、internal、restricted、local_only 资料分类，也不新增代码层资料权限机制；
12. 所有 AI 新增设计和临时假设进入“AI 新增与待确认事项”；
13. 只让高风险开放问题阻塞编码，但所有开放问题都必须记录；
14. 本方案不定义批准人角色；只有开发者明确确认的精确 blueprint revision 才能标记为
    `APPROVED_FOR_IMPLEMENTATION`，AI 不能自行批准；
15. 工作流蓝图只记录 Prompt 设计合同，不复制代码中的完整 Prompt；最终 Prompt 必须在
    设计—代码核对表中映射，避免“双重真相”；
16. 实现 AI 不得静默修改已批准工作流蓝图；设计规则变化必须形成新 revision 并重新批准；
17. 实现完成必须生成并审核设计—代码核对表；
18. 阶段 C 已完成，但 10086 文档仍未批准，审核与升级以后按独立指令执行且不阻塞阶段 D；阶段 D
    的保险方案推荐服务设计 `0.5` 和三份 v13 蓝图 `1.0` 已批准，开发者随后另行授权编码，三个 v13
    Workflow 和设计—代码核对表已完成，状态为 `IMPLEMENTED`；原保险方案 as-built 补写已并入
    阶段 D，不再单独执行；
19. 当前不开发自动检查工具，也不自动接入代码导出对照或 CI；
20. 任务 `docs` 应明确排除在运行时 Wheel 之外。

## 22. 如何判断这套开发方式有没有起作用

正式实施后，应能用下面问题判断它是否真的解决了原始痛点：

- 开发者能否只看摘要、图和核对表就指出关键误解？
- 每条 MUST 需求能否找到当前状态、确认情况和蓝图落点？
- 每个 Node 能否回答“目的、输入、输出、谁做、怎么做、失败怎么办”？
- AI 增加的每项业务设计规则是否都能在“AI 新增与待确认事项”中找到？
- 阻塞问题是否会阻止代码生成，而不是被 AI 默认填平？
- 实现 AI 是否直接读取批准工作流蓝图，而不是依赖开发者再次转述？
- 代码中的 Step、依赖、Model、Interaction 和 Convergence 能否通过设计—代码核对表与工作流
  蓝图逐项对照？
- 代码因实现困难改变设计时，是否会产生可见的工作流蓝图变更和重新审批？
- 开发者提出新要求或修改旧要求后，受影响的工作流蓝图是否会回到待审状态？
- 有原始资料且资料发生变化时，是否会检查它对当前需求和蓝图的影响？
- 现有 Tool 可靠性、主体、持久化和失败传播规则是否仍被遵守？

如果答案只是“我们有了一份更长的文档”，而不能完成上述需求记录、审核和实现核对，那么这套
流程并没有真正解决问题。

## 23. 与现有文档的关系

本方案不替代：

- ../development-standards/TOOL_CALL_RELIABILITY_GUIDE.md；
- ../../src/business_platform/workflows/README.md；
- ../../src/business_platform/verticals/insurance/README.md；
- 仓库根 ../../../AGENTS.md。

建议正式规范的阅读顺序是：

1. 根和目标模块 AGENTS.md；
2. 工作流蓝图编写规范；
3. Tool 调用可靠性开发指南；
4. 当前任务 `docs/README.md` 和 `SERVICE_DESIGN.md`；
5. 当前 TaskDefinition 的工作流蓝图；
6. 当前任务 SOURCE_INDEX（工作流蓝图声明该索引时）；
7. 当前领域 README 和相关架构说明。

`SERVICE_DESIGN.md` 负责回答“这个 Vertical Service 管什么、有哪些服务层能力和约束”；工作流
蓝图负责回答“这个具体 Workflow 应当是什么”；Tool 调用可靠性规范负责回答“模型可调用合同
怎样安全实现”；Workflow Runtime 文档负责回答“当前框架能怎样表达和执行它”。这些文档职责
不同，但实现前都需要阅读；`docs/README.md` 只负责摘要和导航。

## 附录 A：以后按需要考虑的自动检查

> 本附录不是当前实施步骤，也不是已确定的开发任务。只有当团队已经通过人工方式使用了工作流
> 蓝图，并确认某类重复检查长期存在、规则已经稳定、开发工具的收益大于维护成本时，才从本附录
> 选择需要的内容。实现本附录中的任何工具，都不应新增或改变 Workflow Runtime。

### A.1 什么时候才值得考虑自动检查

同时出现下面大部分情况时，才值得进一步评估：

- 已经存在多份结构稳定的工作流蓝图；
- 开发者经常重复检查相同的格式或 DAG 结构问题；
- 人工漏检已经造成可观察的蓝图—代码偏差；
- 待检查的规则能够明确写成确定性条件，而不是需要业务判断的模糊问题；
- 团队愿意长期维护工具，并在蓝图格式变化时同步更新工具。

如果人工审核仍然清楚、可靠且成本可接受，就没有必要为了“看起来更自动化”而开发工具。

### A.2 可选的轻量结构检查脚本（Linter）

这里的 `Linter` 是“读取工作流蓝图并检查固定格式和引用关系的轻量脚本”。它不是理解业务需求
的 AI，也不会替开发者判断业务设计是否正确。可以考虑检查：

- Front Matter（文档开头的元数据区）是否包含规定的必填字段；
- Node ID 和 Step ID 是否唯一；
- 拓扑表中的依赖是否都指向真实存在的 Step；
- 是否存在自依赖或 DAG 环路；
- 每个拓扑 Node 是否都有对应的详细设计章节；
- 每个 Node 是否标明当前需求、平台约束或已批准的 DEC（设计决定）；
- 每条 MUST Requirement（必须满足的要求）是否都记录蓝图落点；
- 文档标记为 APPROVED（已批准）时，是否仍存在阻塞问题；
- Subworkflow 是否引用精确版本；
- Subworkflow 调用边是否声明 handoff mode（输入交接方式）；使用 Mapper 时，是否登记 Mapper
  名称和每个 child 字段的来源；
- 写操作是否说明副作用和恢复方式；
- APPROVED 文档是否包含批准人、批准时间和批准的 blueprint revision（蓝图修订号）。

这类脚本只能发现结构缺失、引用错误和明显矛盾，不能证明需求理解、金额规则、人工审核方式或
其它业务设计是正确的。

### A.3 可选的代码事实导出和对照

如果人工填写设计—代码核对表变得非常重复，可以利用现有 `TaskDefinition` 和
`WorkflowCatalog` 对象，只读导出下列代码事实：

- namespace/name/version（命名空间、名称和版本）；
- Step ID（步骤标识）；
- kind（步骤类型）；
- depends_on（依赖的步骤）；
- target/version（目标 Workflow 或 Skill 及其版本）；
- agent_mode（Agent 参与方式）；
- allow_skip（是否允许跳过）；
- convergence presence（是否配置 Convergence）；
- input/output JSON Schema 指纹（输入输出结构的稳定摘要）。

然后把导出的事实与工作流蓝图中的正式拓扑表和合同索引进行对照。这里是“从现有代码中读取
事实并比较”，不是“根据蓝图自动生成代码”，也不是增加新的 Workflow Runtime。与直接分析
`workflow.py` 源码文本相比，读取已经建立的代码对象通常更可靠，但是否值得开发仍需单独评估。

### A.4 Mermaid 图的可选辅助检查

无论是否开发工具，拓扑表都是 DAG 依赖关系的唯一正式定义处，Mermaid 只是帮助人阅读的图。
以后如果 Mermaid 图经常与拓扑表不一致，可以考虑：

- 从拓扑表计算 DAG 边；
- 检查 Mermaid 是否覆盖相同的 Step ID 和依赖边；
- 或直接从拓扑表生成 Mermaid 图。

不建议为了这个目的再让开发者手工维护一份独立 DAG YAML 或 JSON，否则会重新产生多份内容不一致
的问题。

### A.5 是否接入 CI 或 PR 流程

只有辅助检查经过一段时间使用、误报率可接受且维护责任明确后，团队才决定是否把它接入 CI 或
PR 流程。可能的用途包括：

1. 提示工作流蓝图存在结构错误；
2. 提示代码导出的拓扑或 Schema 与已批准工作流蓝图不一致；
3. 提醒开发者补充或更新设计—代码核对表。

这些工具只能帮助发现蓝图结构错误和蓝图—代码偏差，不承担业务判断、代码测试、业务验收或
交付批准职责。接入前不得把尚未稳定的试行格式设成阻塞规则。
