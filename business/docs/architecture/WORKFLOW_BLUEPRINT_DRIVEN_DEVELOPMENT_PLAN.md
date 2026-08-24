# 从零散需求到可执行 DAG：工作流蓝图驱动开发方案

| 项目 | 内容 |
| --- | --- |
| 文档状态 | 讨论稿，供开发者评审；尚未升级为强制开发规范 |
| 版本 | 0.3 |
| 日期 | 2026-08-24 |
| 适用范围 | business/src/business_platform/verticals 下新垂直服务及其 Workflow |
| 主要目标 | 降低“零散需求 → 人工 Prompt → AI 理解 → 代码”过程中的误解、遗漏和无审核自由发挥 |
| 建议后续规范位置 | business/docs/development-standards/WORKFLOW_BLUEPRINT_AUTHORING_GUIDE.md |
| 当前依据 | 现有教学指导服务、保险方案推荐服务、Workflow Runtime 与 Tool 调用可靠性规范 |

> 本文先把方案完整写成可讨论的架构提案，而没有立即把它登记为强制规范。原因是本文包含
> 目录命名、审批责任、私密资料保存方式和自动化边界等需要开发者确认的选择。确认后，应从
> 本文提炼正式规范、模板和检查工具，并把强制阅读入口加入 AGENTS.md。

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

- 每个 Vertical Service 都要明确自己的服务职责范围；
- 每一个独立 TaskDefinition 都有一份工作流蓝图；
- 主 Workflow 和可独立版本化的 Subworkflow 分开写工作流蓝图；
- Service Capability、主体解析、实例目标选择等服务层设计不能被误画成 DAG Node；
- Workflow Node 也不能为了“方便调用”直接暴露成 Lead Agent Capability。

### 1.1 Vertical Service 的服务职责范围有多大

“服务职责范围”指的是：一个 Vertical Service 接受哪些用户请求、能执行哪些业务操作、负责
管理哪些服务实例和运行状态，以及哪些事情明确不由它负责。它回答的是“这个服务管到哪里”，
不是在描述 DAG 中某个 Node 的输入和输出。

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
- 在尚未积累两到三个真实新服务样本前，直接开发复杂的工作流蓝图编译器；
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

本文评审通过后，建议新增：

~~~text
business/docs/development-standards/
├── README.md
├── TOOL_CALL_RELIABILITY_GUIDE.md
├── WORKFLOW_BLUEPRINT_AUTHORING_GUIDE.md
└── templates/
    ├── SOURCE_INDEX_TEMPLATE.md
    ├── WORKFLOW_BLUEPRINT_TEMPLATE.md
    └── DESIGN_CODE_CHECKLIST_TEMPLATE.md
~~~

职责如下：

- WORKFLOW_BLUEPRINT_AUTHORING_GUIDE.md：规定以后怎样从当前需求和可用资料生成工作流蓝图；
- SOURCE_INDEX_TEMPLATE.md：有需求文档或参考资料时使用的可选资料清单模板；
- WORKFLOW_BLUEPRINT_TEMPLATE.md：一张 TaskDefinition 对应的工作流蓝图模板；
- DESIGN_CODE_CHECKLIST_TEMPLATE.md：代码完成后的逐项对照模板。

正式生效时还应更新：

- business/docs/development-standards/README.md；
- business/docs/README.md；
- 仓库根 AGENTS.md 的强制阅读路由；
- 必要时目标模块附近的 AGENTS.md。

### 6.2 每个具体任务包内的工作流蓝图和可选资料区

推荐在具体服务或任务包内建立：

~~~text
business/src/business_platform/verticals/<domain>/<task-package>/
├── docs/
│   ├── README.md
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

`source_materials` 不是必建目录。完全没有需求文档或参考资料时，任务包可以只有
`workflow_blueprints` 和后续生成的 `design_code_checklists`；开发者当前确认的需求直接记录在
工作流蓝图的需求核对表和变更记录中。

如果领域包本身就是具体任务包，例如 tutorial，则路径可以是：

~~~text
business/src/business_platform/verticals/tutorial/docs/
~~~

如果一个领域包含多个任务包，例如保险方案推荐，则路径可以是：

~~~text
business/src/business_platform/verticals/insurance/plan_recommendation/docs/
~~~

### 6.3 两个现有服务按该约定展开后的示例

~~~text
verticals/tutorial/docs/
└── workflow_blueprints/
    ├── tutorial-write-article/v4.md
    ├── tutorial-editorial-review/v4.md
    └── tutorial-archive-article/v4.md

verticals/insurance/plan_recommendation/docs/
├── workflow_blueprints/
    ├── insurance-plan-recommendation/v10.md
    └── insurance-plan-pricing-convergence/v10.md
└── source_materials/                     # 仅在确有资料时增加
    └── SOURCE_INDEX.md
~~~

这些是未来补写“当前实现蓝图”时的建议路径，不是要求本次立刻根据代码反推并伪造原始需求。

### 6.4 为什么工作流蓝图和可选资料放在任务包旁边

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
verticals/**/docs/** 不进入运行时 Wheel，除非团队明确希望发布这些资料。敏感原件是否进入
Git 需要单独确认，不能因为目录位置统一就默认允许提交。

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
| 机密级别 | public、internal、restricted、local_only |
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

### 7.6 敏感资料的建议

建议把资料分成三类：

1. 可提交：已脱离真实客户、许可证允许进入仓库；
2. 仓库内受限：团队明确允许，但需代码库权限保护；
3. 本地私密：放在约定的 private 子目录并由 .gitignore 排除，SOURCE_INDEX 只提交逻辑名称、
   版本、校验值和获取方式，不提交正文。

任何 API Key、密码、Session、Authorization Header 都不属于业务需求资料，禁止保存在这里。

## 8. 工作流蓝图的文档状态与版本

### 8.1 建议状态

| 状态 | 含义 | 是否允许编码 |
| --- | --- | --- |
| DRAFT | AI 或开发者正在整理 | 否 |
| NEEDS_CLARIFICATION | 存在阻塞问题、需求冲突或资料冲突 | 否；除非只做明确授权的技术原型 |
| READY_FOR_REVIEW | 内容完整，等待开发者审阅 | 否 |
| APPROVED_FOR_IMPLEMENTATION | 指定 revision 已由责任人批准 | 是 |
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
- 批准人；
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
blueprint_schema_version: "1.0"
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
owners:
  business: ""
  engineering: ""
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

### 9.13 Convergence 目录

每个质量循环写明：

- scope：NODE 或 WORKFLOW；
- Producer；
- Candidate 合同；
- Evaluator 类型和版本；
- rubric；
- ACCEPT、ITERATE、NEEDS_HUMAN、FAIL 各自代表的处理规则；
- iteration_feedback 对下一轮的可见性；
- max_iterations；
- no_progress_limit；
- 耗尽策略；
- Evaluator 异常策略；
- 副作用上限；
- 人工升级；
- 旧 Candidate/Run 的审计保留方式。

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
副作用或失败处理规则。第一阶段可以由实现 AI 填写、开发者审核；后续再自动导出部分拓扑和 Schema
进行比较。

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
- approved_exception：责任人明确批准，并记录原因；
- blocking：不能合并。

不能写“实现略有不同”后继续合并。

## 16. 检查与自动化建议

### 16.1 第一阶段：先稳定文档协议

第一到第二个新服务先使用 Markdown 模板和人工检查，不急于开发完整解析器。原因：

- 字段结构仍会根据真实项目调整；
- 过早写编译器会把不成熟模板固化；
- 为了机器解析而牺牲可读性，会偏离本方案初衷。

### 16.2 第二阶段：轻量 Linter

模板稳定后，可以新增脚本检查：

- Front Matter 必填字段；
- Node ID 和 Step ID 唯一；
- 拓扑表中的依赖都存在；
- 不允许自依赖；
- 图无环；
- 每个拓扑 Node 都有详细章节；
- 每个 Node 都有当前需求、平台约束或已批准 DEC；
- MUST Requirement 都有映射；
- 阻塞问题为零时才允许 APPROVED；
- Subworkflow 引用包含精确版本；
- Subworkflow 调用边包含显式 handoff mode；Mapper 名称和每个 child 字段来源均已登记；
- 写操作包含副作用与恢复说明；
- APPROVED 文档包含批准信息。

脚本只检查结构，不声称能证明业务设计规则正确。

### 16.3 第三阶段：从运行时代码导出事实

可以利用 TaskDefinition 和 WorkflowCatalog 的真实对象导出：

- namespace/name/version；
- Step ID；
- kind；
- depends_on；
- target/version；
- agent_mode；
- allow_skip；
- convergence presence；
- input/output JSON Schema 指纹。

然后与工作流蓝图的正式拓扑表和合同索引比较。这样比解析 workflow.py 的源代码字符串更可靠。

### 16.4 Mermaid 的处理

不建议第一版手工维护独立 DAG YAML 再生成 Markdown，因为会产生双重真相。建议：

- 拓扑表是 DAG 依赖关系的唯一正式定义处；
- Mermaid 是可视化；
- Linter 从拓扑表计算边，再检查 Mermaid 中是否覆盖相同 Step ID；
- 等格式稳定后，再考虑由工具从拓扑表生成 Mermaid。

### 16.5 后续自动一致性检查

格式稳定后，可以把以下两项接入自动化：

1. 工作流蓝图结构检查；
2. 代码导出拓扑与工作流蓝图对照。

这些检查只用于发现蓝图结构错误和蓝图—代码偏差，不承担其它代码质量或交付确认职责。

## 17. 推荐的分阶段落地计划

### 阶段 A：确认方案

需要开发者先确认第 20 节中的关键问题，特别是：

- 试行还是立即强制；
- 有资料时，私密资料是否允许进入 Git；
- 谁批准工作流蓝图；
- 一个 TaskDefinition 一份工作流蓝图；
- Markdown 是唯一手工维护的正式版本；
- 是否回填两个现有服务。

### 阶段 B：建立正式规范和模板

建议改动：

1. 从本文提炼 WORKFLOW_BLUEPRINT_AUTHORING_GUIDE.md；
2. 新增三个模板；
3. 更新 business/docs 索引；
4. 更新根 AGENTS.md，要求新建/修改 Workflow 前读取规范；
5. 明确正式规范与 Tool 调用可靠性规范的阅读顺序。

### 阶段 C：用下一个新服务试点

不要先追求自动化。对一个真实新服务完整执行：

1. 整理开发者当前说明；
2. 有资料时才建立 `source_materials` 和 `SOURCE_INDEX`；
3. 生成当前需求核对表并声明需求基线；
4. 生成并评审工作流蓝图；
5. 批准；
6. 实现；
7. 生成设计—代码核对表；
8. 记录哪些字段太重、缺失或含义重复；
9. 修订规范到 1.0。

### 阶段 D：为现有服务补 as-built 工作流蓝图

推荐补写，但必须标明：

- 这是根据当前代码、开发者说明和能够找到的资料整理的 as-built 工作流蓝图；
- 不能把代码现状伪装成最初业务需求；
- 根据代码推断但尚未得到开发者确认的规则标为 DERIVED 或待确认；
- 历史依据不完整时，由开发者审核当前要求，并以批准的 blueprint revision 建立当前需求基线；
- 发现代码与当前业务期望不一致时，先形成问题，不反向修改“需求”来迎合代码。

建议顺序：

1. 10086 教学服务，结构覆盖广但业务风险较低；
2. 保险定价 Subworkflow；
3. 保险方案主 Workflow。

### 阶段 E：增加 Linter 和代码导出对照

至少有两到三个稳定工作流蓝图样本后再实现，避免把试行模板写死。

### 阶段 F：接入 CI 和开发入口

- 新 TaskDefinition 没有 APPROVED 工作流蓝图时 CI 提示或失败；
- 修改已实现拓扑/Schema 时要求更新工作流蓝图，或说明这次修改不影响设计规则；
- 设计—代码核对表成为 PR 交付物；
- AGENTS.md 为 AI 提供固定阅读路由。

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

预防：第一版只手工维护一份正式 Markdown；派生视图由工具生成，不允许三份手改。

### 18.7 AI 一边审查一边静默修正

预防：审查输出 findings；修改形成新的 blueprint revision，开发者能看到差异。

### 18.8 代码为了好写而改变设计

预防：任何拓扑、合同、Interaction、Convergence、副作用或失败处理规则变化先回到工作流蓝图。

### 18.9 把当前代码反推成原始需求

预防：as-built 工作流蓝图明确哪些内容根据代码整理；开发者未确认前保持待确认，不伪装成历史
需求。

### 18.10 原始资料被打进 Wheel 或泄露

预防：构建排除、资料分级、private 本地目录、禁止平台秘密、Git 审核。

### 18.11 所有异常都做 hard failure

预防：失败、warning、Input、Review、Confirmation、Selection 和迭代分别建模，并有业务依据。

### 18.12 所有智能行为都交给同一个 Agent Prompt

预防：把模型职责放到具体 Workflow/Node，确定性工作放 Handler，状态与权限放 Runtime。

## 19. 一个精简的工作流蓝图模板

下面骨架可作为未来模板的起点。

~~~markdown
---
blueprint_schema_version: "1.0"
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

## 20. 需要与开发者讨论的问题

下面的问题不影响理解本方案，但会影响正式落地方式。每项都给出推荐默认值，方便直接讨论。

### Q-01：规范现在立即生效，还是先试行一次？

推荐：**先把本文作为讨论稿，确认后发布 0.9 试行规范；用下一个真实服务完成全流程后发布
1.0。**

原因：核心原则可以立即采用，但字段数量、目录名称和审批流程最好先用真实任务实践并调整一次。

### Q-02：是否坚持“一个 TaskDefinition 一份工作流蓝图”？

推荐：**坚持。**

原因：当前教学服务和保险方案都已经证明一个服务可以拥有多个独立 Workflow。按服务只写一份
大文档，会模糊版本、输入、结果和恢复边界。

### Q-03：工作流蓝图是否只用 Markdown？

推荐：**第一版只手工维护 Markdown；DAG 依赖关系在拓扑表中正式定义，不同时手写 YAML/JSON。**

原因：当前首要目标是让开发者容易阅读和修改。自动化成熟后可以从 Markdown 派生机器快照。

### Q-04：有原始资料时，是否全部提交 Git？

推荐：**不默认全部提交。按 public/internal/restricted/local_only 分类；真实客户数据、受限
材料和超大二进制文件采用本地私密或受控文档系统，仓库只保留索引、版本和校验值。**

没有书面资料时不创建空的资料目录；有资料时再确认团队的实际权限、备份和审计方式。

### Q-05：谁有权把工作流蓝图标记为 APPROVED_FOR_IMPLEMENTATION？

推荐：

- 业务设计规则由产品/领域责任人批准；
- 技术边界由实现责任人批准；
- 高风险写操作、合规或隐私按现有组织流程增加审批者。

小团队可以由同一个人兼任，但文档仍记录其两种责任。

### Q-06：开放问题是否一律阻止编码？

推荐：**只让高风险问题阻塞，但所有问题都记录。**

拓扑、主体、写操作、金额、人工批准、正式输出和失败处理规则相关问题必须阻塞；纯命名或展示问题
可以带批准默认值继续。

### Q-07：是否为两个现有服务补工作流蓝图？

推荐：**补，但作为 as-built 工作流蓝图分阶段完成，不阻塞新服务试点。**

先补 10086 可以检查大多数结构是否表达清楚；再补保险定价子流程和保险主流程，可以检查复杂
交互与 Convergence 是否表达清楚。

### Q-08：工作流蓝图是否包含完整 Agent Prompt？

推荐：**记录 Prompt 的职责、事实边界、禁止事项和最小示例；最终实现 Prompt 可以在代码中，
但必须在设计—代码核对表中映射。**

把数百行最终 Prompt 全复制到工作流蓝图会形成双重真相；完全不写 Prompt 合同又无法审查 AI 是否
会自由发挥。两者之间应保留“Prompt 设计合同”。

### Q-09：何时开发 Linter？

推荐：**至少完成一个新服务工作流蓝图和一个现有服务 as-built 工作流蓝图后。**

这时才有足够样本判断哪些字段真正稳定。

### Q-10：现有输入和工作流蓝图使用中文还是英文？

推荐：

- 面向人的正文用中文；
- Step ID、Model、字段、Requirement ID、错误码使用稳定英文；
- 原始术语必要时保留中英文对照。

这符合当前代码风格，也便于开发者审阅。

### Q-11：是否允许实现 AI 直接修改已批准工作流蓝图？

推荐：**不允许静默修改。**

AI 可以提出 patch，但设计规则变更必须让状态回到 READY_FOR_REVIEW，并重新批准。纯链接、
错别字或实现位置更新可以按预先约定的“不影响设计规则的修改流程”处理。

### Q-12：是否需要单独的服务设计说明书？

推荐：**第一阶段先在任务 docs/README.md 中写服务职责范围摘要；当一个服务出现多个 Capability、
多个主体动作或复杂 TargetPolicy 时，再增加 SERVICE_DESIGN.md。**

这样既不会把 Service 设计塞进工作流蓝图，也不会在简单服务中过早增加文档负担。

## 21. 建议默认采用的决策

如果希望尽快开始试点，建议先直接采用以下默认值：

1. 本文确认后转成 0.9 试行规范；
2. 一个 TaskDefinition 一份工作流蓝图；
3. Markdown 是唯一手工维护的工作流蓝图文档；
4. 拓扑表是 DAG 依赖关系的唯一正式定义处，Mermaid 是派生视图；
5. 需求核对表必须记录当前要求、状态、确认情况和蓝图落点；已知依据为可选项；
6. 需求变化只保存结论和影响范围，不强制保存完整对话；
7. 每个任务包建立 docs/workflow_blueprints；只有确有资料时才建立 docs/source_materials；
8. 存在资料时，原件与 normalized 派生资料分开；
9. 所有 AI 新增设计和临时假设进入“AI 新增与待确认事项”；
10. 高风险开放问题阻塞编码；
11. 工作流蓝图批准后不再由开发者手工改写成长 Prompt；
12. 实现完成必须有设计—代码核对表；
13. 下一个新服务先试点，随后补 10086 as-built 工作流蓝图；
14. 两个样本稳定后再写 Linter；
15. 明确排除任务 docs 进入运行时 Wheel；
16. 存在敏感资料时按权限分类，不默认提交 Git。

## 22. 如何判断这套开发方式有没有起作用

正式实施后，应能用下面问题判断它是否真的解决了原始痛点：

- 开发者能否只看摘要、图和核对表就指出关键误解？
- 每条 MUST 需求能否找到当前状态、确认情况和蓝图落点？
- 每个 Node 能否回答“目的、输入、输出、谁做、怎么做、失败怎么办”？
- AI 增加的每项业务设计规则是否都能在“AI 新增与待确认事项”中找到？
- 阻塞问题是否会阻止代码生成，而不是被 AI 默认填平？
- 实现 AI 是否直接读取批准工作流蓝图，而不是依赖开发者再次转述？
- 代码中的 Step、依赖、Model、Interaction 和 Convergence 能否自动或人工与工作流蓝图对照？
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
4. 当前 TaskDefinition 的工作流蓝图；
5. 当前任务 SOURCE_INDEX（工作流蓝图声明该索引时）；
6. 当前领域 README 和相关架构说明。

工作流蓝图负责回答“这个具体 Workflow 应当是什么”；Tool 调用可靠性规范负责回答“模型可调用
合同怎样安全实现”；Workflow Runtime 文档负责回答“当前框架能怎样表达和执行它”。三者职责
不同，但实现前都需要阅读。
