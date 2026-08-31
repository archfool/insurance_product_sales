# 工作流蓝图编写规范

| 项目 | 内容 |
| --- | --- |
| 状态 | 0.9 试行；阶段 C 已完成但 10086 文档审核与升级延期；阶段 D 已完成代码和设计—代码核对，状态为 `IMPLEMENTED` |
| 版本 | 0.9 |
| 最近更新 | 2026-08-28 |
| 适用范围 | `business/src/business_platform/verticals/` 下由开发者明确指定采用工作流蓝图驱动开发的 Vertical Service 和 TaskDefinition |
| 方案依据 | [工作流蓝图驱动开发方案](../architecture/WORKFLOW_BLUEPRINT_DRIVEN_DEVELOPMENT_PLAN.md) |
| 配套规范 | [Tool 调用可靠性开发指南](TOOL_CALL_RELIABILITY_GUIDE.md) |

> 本规范处于试行阶段。它规定怎样编写 `SERVICE_DESIGN.md`、工作流蓝图和设计—代码核对表，
> 不新增 Workflow Runtime，不把 Markdown 当成运行时配置，也不开发自动检查或代码生成工具。
> 未经开发者明确指令，不得自动补写已有服务蓝图。阶段 D 的保险方案推荐服务设计和三份
> 工作流蓝图已由开发者批准；存量保单 API 断代升级后，服务设计为 `0.5`，三份 v13 蓝图均为
> `1.0`。随后 V14 修复了客户上下文首轮状态初始化故障，三份 v14 蓝图和版本核对已完成，状态为
> `IMPLEMENTED`。这次授权只适用于阶段 D，不能解释成自动
> 开始其它阶段。

## 1. 怎样使用本规范

### 1.1 什么时候必须阅读

在 0.9 试行期，出现以下任一情况时，AI 和开发者必须先完整阅读本规范：

- 开发者明确要求执行工作流蓝图驱动开发的某个阶段；
- 新建或修改试点服务的 `SERVICE_DESIGN.md`；
- 为某个 `TaskDefinition` 新建、补写或修改工作流蓝图；
- 根据已批准工作流蓝图实现或修改 Workflow；
- 为已经实现的 Workflow 编写设计—代码核对表。

本规范不授权 AI 自动开始下一阶段。特别是：

- 阶段 C 已在开发者明确指令下完成；其 10086 文档仍未批准，后续审核与升级必须另行明确下达指令；
- 阶段 D 基于实验版保险方案推荐进行断代式完整流程试点；当前服务设计和三份 v14 工作流蓝图已
  实现并完成版本核对，v13 蓝图仅供历史查阅；
- 只有开发者以后单独明确要求时，才为被断代替代的保险方案版本补历史 as-built 蓝图；
- 当前不开发 Linter、代码导出对照或 CI 检查。

### 1.2 阅读顺序

执行具体任务时，按下面顺序阅读：

1. 仓库根目录和目标模块附近的 `AGENTS.md`；
2. 本规范；
3. [Tool 调用可靠性开发指南](TOOL_CALL_RELIABILITY_GUIDE.md)；
4. 当前任务包的 `docs/README.md` 和 `SERVICE_DESIGN.md`；
5. 当前 `TaskDefinition` 的工作流蓝图；
6. 工作流蓝图声明的 `SOURCE_INDEX.md` 和适用资料（如果存在）；
7. 当前领域 README、Workflow Runtime 说明和相关架构文档。

如果上级指令、当前开发者明确要求和本规范冲突，以更高优先级的当前要求为准，并同步修改
规范或记录本次例外，不能让文档长期自相矛盾。

### 1.3 规范用语

- **必须 / 禁止**：试点任务必须遵守，除非开发者明确改变决定；
- **应当 / 不应当**：默认做法，偏离时必须写清原因；
- **可以**：按实际复杂度选择；
- `不适用`：允许某一固定章节没有内容，但必须写明为什么不适用，不能直接删除必备章节。

## 2. 本规范要产生哪些文档

每个进入试点的具体服务或任务包使用下面的目录：

~~~text
business/src/business_platform/verticals/<domain>/<task-package>/
└── docs/
    ├── README.md
    ├── SERVICE_DESIGN.md
    ├── source_materials/                         # 可选；有资料时才创建
    │   ├── SOURCE_INDEX.md
    │   ├── originals/
    │   └── normalized/
    ├── workflow_blueprints/
    │   ├── README.md
    │   └── <task-definition-name>/
    │       ├── v<definition-version>.md
    │       └── reviews/
    └── design_code_checklists/
        └── <task-definition-name>-v<definition-version>.md
~~~

各文档的职责如下：

| 文档 | 是否始终创建 | 唯一正式定义的内容 |
| --- | --- | --- |
| `docs/README.md` | 是 | 文档入口、简短服务职责摘要和链接；不保存完整设计规则 |
| `SERVICE_DESIGN.md` | 是 | Vertical Service 的职责范围、Capability、主体、目标选择和服务级协调 |
| `SOURCE_INDEX.md` | 否 | 确实存在的资料清单、版本、状态和适用范围 |
| 工作流蓝图 | 每个 TaskDefinition 一份 | 该 TaskDefinition 的 Workflow 合同、DAG、Node、Interaction 和失败规则 |
| 设计—代码核对表 | 实现完成后创建 | 已批准设计与实际代码的逐项对应关系和偏差结论 |

`docs/README.md` 和 `SERVICE_DESIGN.md` 从第一版开始创建。没有书面资料时，不创建空的
`source_materials` 或虚构的 `SOURCE_INDEX.md`。

模板位于：

- [资料索引模板](templates/SOURCE_INDEX_TEMPLATE.md)；
- [服务设计模板](templates/SERVICE_DESIGN_TEMPLATE.md)；
- [工作流蓝图模板](templates/WORKFLOW_BLUEPRINT_TEMPLATE.md)；
- [设计—代码核对表模板](templates/DESIGN_CODE_CHECKLIST_TEMPLATE.md)。

## 3. 先区分 Service、TaskDefinition 和 Node

### 3.1 Vertical Service

Vertical Service 回答“这个服务管到哪里”：

- 接受哪些用户请求；
- 可以执行哪些服务级业务操作；
- 怎样管理 ServiceInvocation、Primary Run 和待答 Interaction；
- 怎样解析并固定业务主体；
- 哪些事项明确不属于本服务。

这些内容正式写入 `SERVICE_DESIGN.md`，不能全部塞进某一张 DAG。

### 3.2 TaskDefinition

一个 `TaskDefinition` 定义一张可以独立创建、持久化、暂停、恢复、失败和按版本解析的 Workflow
DAG。Node 数量不决定边界：十几个 Node 的主流程可以是一份 `TaskDefinition`，只有一个 Node
但需要独立任务身份和恢复过程的 Subworkflow 也可以是另一份 `TaskDefinition`。

必须坚持：**一个 TaskDefinition 一份工作流蓝图。**

### 3.3 Workflow Node

Node 是一份工作流蓝图内部的详细设计单元，不单独建立“Node 蓝图”。Workflow Node 也不能为了
方便调用而直接暴露成 Lead Agent Capability。

## 4. 同一项设计规则只正式定义一次

为避免“双重真相”，同一项规则必须只有一个唯一正式定义处：

| 设计内容 | 唯一正式定义处 | 其它位置怎样处理 |
| --- | --- | --- |
| 服务职责、Capability 和服务级协调 | `SERVICE_DESIGN.md` | `docs/README.md` 和蓝图只摘要或链接 |
| 当前要求、状态、确认情况和蓝图落点 | 工作流蓝图“当前需求核对表” | 其它章节引用 Requirement ID |
| AI 新增设计、临时假设和待确认问题 | 工作流蓝图“AI 新增与待确认事项” | Node 只引用 ASM/PROP/Q/CONFLICT ID |
| DAG 的直接依赖关系 | 同一工作流蓝图的“第 8 节：正式拓扑表” | Mermaid 只负责可视化 |
| 每个 Node 的详细行为 | 工作流蓝图中该 Node 的详细章节 | 拓扑表只给摘要 |
| Prompt 的职责、事实边界和禁止事项 | 工作流蓝图的 Prompt 设计合同 | 代码保存最终 Prompt 文本，不在蓝图复制完整文本 |
| 蓝图与代码的实际对应 | 设计—代码核对表 | 蓝图“实现映射”只记录预期对象和位置 |

第一版只手工维护 Markdown。禁止同时手工维护一份 DAG Markdown、一份 DAG YAML 和一份 DAG
JSON。Markdown 文件开头的 YAML Front Matter 只是同一文件内的简短元数据，不是需要单独维护
的 YAML 文档。拓扑表也不是单独文件，它就在每份工作流蓝图 Markdown 内，紧跟 Mermaid 章节
之后。

## 5. 现有输入和资料怎样处理

### 5.1 没有需求文档也可以开始

需求文档不是生成工作流蓝图的前置条件。没有书面资料时：

- 以开发者当前明确说明和本次蓝图审核结论作为当前需求基线；
- 在需求核对表中写“开发者本次确认，无单独需求文档”；
- 不创建虚构资料、页码、行号或 `SOURCE_INDEX.md`；
- AI 自行推断但尚未确认的内容只能进入“AI 新增与待确认事项”。

### 5.2 有资料时保留原件与派生资料的区别

- `originals/` 保存收到的原始文件或经确认的原始说明；
- `normalized/` 保存 OCR、文本提取、表格转 Markdown、录音转写等派生内容；
- 派生内容必须标明来源，不能覆盖或冒充原件；
- `SOURCE_INDEX.md` 使用稳定 `SRC-xxx` ID 记录资料版本、状态、适用范围和读取风险。

已有资料不自动代表最新要求。开发者当前确认与旧资料冲突时，旧要求必须标为已被替代，并用
明确的 DEC 记录当前结论。

### 5.3 是否提交 Git 只使用 `.gitignore` 控制

本规范不建立 public、internal、restricted、local_only 等资料分类，也不增加代码层资料权限
机制。不希望提交到 Git 的文件或目录，直接写入适用的 `.gitignore`。

放入资料前应确认目标路径已经被忽略，提交前应检查 Git 状态。`.gitignore` 不会停止跟踪已经
提交过的文件。API Key、密码、Session、Authorization Header 等平台秘密禁止保存在资料区，
不能把 `.gitignore` 当成秘密管理工具。

### 5.4 需求变化不要求补造完整对话

需求变化时至少记录：

- 变化后的当前结论；
- 哪些旧 Requirement 被取消或替代；
- 受影响的 Service 规则、Workflow、Node、Model、Prompt 合同和副作用；
- 是否需要新的 blueprint revision 或 TaskDefinition version；
- 开发者确认情况。

不强制保存已经丢失、无法留档或从未记录的完整对话。

## 6. 文档语言和代码名称

- 面向开发者阅读的正文使用中文；
- Step ID、Model、字段、Requirement ID、错误码等使用与代码一致的稳定英文；
- `TaskDefinition`、`WorkflowStep`、`SkillDefinition`、`ServiceInvocation`、`TargetPolicy`、
  `Interaction`、`Convergence` 等代码概念保留英文名称；
- 原始术语必要时增加中文解释，但不能为了通俗化而把代码标识翻译成无法搜索的中文名称。

## 7. `SERVICE_DESIGN.md` 编写规则

每个进入试点的 Vertical Service 必须从第一版开始创建 `SERVICE_DESIGN.md`。它至少包含：

1. 服务标识、业务目的和一页摘要；
2. 接受的用户请求、触发条件、负责事项和明确非目标；
3. 主体怎样解析、创建前何时固定、后续为何不可偷换；
4. 对外 Service Capability 清单；
5. 每项 Capability 对应完整 Handler 还是完整 Workflow；
6. ServiceInvocation、Primary Run、焦点和待答 Interaction 的管理边界；
7. 启动、继续、查询、暂停、恢复和取消等服务动作；
8. TargetPolicy、候选选择和实例目标约束；
9. 会改变既有结果的操作、跨服务协调和副作用边界；
10. 本服务包含的 TaskDefinition 清单及其蓝图链接；
11. ServiceAgent Prompt 的职责、事实边界、禁止事项和最小示例；
12. AI 新增与待确认事项、开放问题和变更记录。

`SERVICE_DESIGN.md` 不重复每个 Workflow 的 Node、直接依赖和 Node 合同。`docs/README.md` 只写
简短服务职责摘要和导航，不能复制整份服务设计。

## 8. 工作流蓝图的状态和版本

### 8.1 状态

| 状态 | 含义 | 是否允许按蓝图编码 |
| --- | --- | --- |
| `DRAFT` | AI 或开发者正在整理 | 否 |
| `NEEDS_CLARIFICATION` | 存在阻塞问题或冲突 | 否；除非开发者只授权技术原型 |
| `READY_FOR_REVIEW` | 内容完整，等待开发者审核 | 否 |
| `APPROVED_FOR_IMPLEMENTATION` | 精确 revision 已由开发者明确确认 | 是 |
| `IMPLEMENTED` | 代码和设计—代码核对表已经完成 | 已完成 |
| `SUPERSEDED` | 已被新版本替代 | 不再修改，只供历史阅读 |

AI 不能自行把文档标记为 `APPROVED_FOR_IMPLEMENTATION`。

### 8.2 三种版本必须分开

- `blueprint_schema_version`：模板结构版本；
- `blueprint_revision`：本 Markdown 内容修订号；
- `target_definition_version`：目标 `TaskDefinition.version`。

修改稳定 Step ID、拓扑、输入输出合同、Interaction、Convergence、副作用或失败规则时，必须
显式判断是否需要新的 `target_definition_version`。

### 8.3 批准记录

批准必须绑定精确 revision，至少记录：

- `approved_blueprint_revision`；
- `approved_source_index_revision`（存在时）；
- 当前需求基线说明；
- `target_definition_version`；
- 确认者的可识别名称和日期；
- 未阻塞实现的已知问题；
- 允许采用的假设 ID。

本规范不定义产品、业务、工程等批准角色，也不记录批准人的角色。

## 9. 工作流蓝图的固定结构

每份工作流蓝图必须使用 [工作流蓝图模板](templates/WORKFLOW_BLUEPRINT_TEMPLATE.md)，并保留
下面十九个章节。不适用时写“不适用及原因”。

### 9.1 第 1～6 节：先建立业务和合同基线

1. **一页审核摘要**：目标、入口、正式结果、Node/交互/循环数量、写操作、阻塞问题和高风险项；
2. **范围、触发、主体、成功结果与非目标**：防止把整个 Service 塞进 DAG；
3. **术语表**：拆开 Rule 校验、AI Evaluator、人类 Review、合规审批等易混词；
4. **当前需求核对表**：每条当前要求使用稳定 Requirement ID；
5. **AI 新增与待确认事项**：集中记录 AI 额外设计、临时假设、建议、冲突和问题；
6. **Workflow 级合同**：namespace/name/version、输入、结果、主体、Agent、记忆、预算和结束规则。

### 9.2 第 7 节：Mermaid DAG

Mermaid 用于让开发者快速理解流程。它必须使用与正式拓扑表相同的稳定 Step ID，但不是依赖
关系的正式定义处。

### 9.3 第 8 节：正式拓扑表

拓扑表就在当前工作流蓝图 Markdown 内，不创建独立文件。至少包含：

| Node ID | 稳定 Step ID | 类型 | 目标与版本 | 直接依赖 | Agent/选择模式 | Interaction | Convergence | 副作用 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |

必须遵守：

- 所有直接依赖完整列出，不写“前一步”或“同上”；
- Node ID 和稳定 Step ID 唯一；
- 并行来自依赖可同时满足，不能只看图上是否并排；
- Dispatch 候选和 Subworkflow 目标引用精确版本；
- Subworkflow 调用边显式选择 `MAPPER` 或 `LLM` handoff；
- Mermaid 与表不一致时，以拓扑表为准并修正 Mermaid。

### 9.4 第 9～16 节：补全执行细节

9. **数据流与字段所有权**：根输入、记忆、Node 输出、Interaction 回答、派生字段和正式结果；
10. **Node 详细设计**：每个拓扑 Node 有且只有一个完整章节；
11. **Dispatch 目录**：候选、selector、Rule、confirmation 和歧义处理；
12. **Subworkflow 目录**：独立原因、精确目标、handoff 和 parent/child 合同；
13. **Interaction 目录**：Input、Confirmation、Review、Selection 分开描述；
14. **Convergence 目录**：作用范围、Producer、Candidate、Evaluator、rubric、反馈和预算；
15. **失败、警告与恢复矩阵**：区分执行前、执行后、warning、人工等待、取消和失败；
16. **非功能约束**：超时、并发、幂等、隐私、日志、恢复、成本和外部依赖。

### 9.5 第 17～19 节：核对、映射和批准

17. **需求—设计双向核对表**：既检查需求是否遗漏，也检查设计是否无依据增加；
18. **实现映射**：预计映射到的 `TaskDefinition`、`WorkflowStep`、`SkillDefinition`、Model 和
    Prompt 位置；
19. **审批与需求变更记录**：精确 revision、开发者确认、DEC、变更影响和实现状态。

## 10. 每个 Node 的固定字段

每个 Node 必须包含 A～M 十三个部分：

### A. 身份与拓扑

- Node ID、稳定 Step ID、人类可读名称；
- kind、直接依赖、下游；
- Skill/Dispatch/Subworkflow 目标和精确版本；
- `allow_skip`、Convergence、Interaction 和副作用摘要。

### B. 业务目的

说明为什么需要这个 Node、解决哪条 Requirement、成功后解锁什么。禁止只写“处理数据”或
“调用模型”。

### C. 允许读取的输入

按字段列出来源、类型、是否必需、所有者、校验和禁止来源。必须区分业务输入与 Runtime 编排
字段，禁止依赖旧 Agent 历史猜受控 ID。

### D. 正式输出合同

列出字段、类型、生成者、业务含义、下游用途和不变量。区分 Candidate 与正式 output、模型字段
与 Handler 派生字段、用户可见正文与审计数据。

### E. 执行责任和 Prompt 设计合同

明确 AI、Python Handler、Runtime、人类和外部系统各自负责什么。AI 参与时记录：

- Prompt 的职责；
- 可以使用的事实；
- 禁止推断或补充的内容；
- 唯一 Tool 和正式结果合同；
- 一个最小正确示例和一个最常见错误示例。

蓝图不能复制代码中的完整 Prompt 文本。

### F. 处理步骤

按顺序写清读取、校验、模型判断、Python 派生、引用复核、持久化和解锁下游。只写“调用 AI
完成”不合格。

### G. MUST / MUST NOT / SHOULD / MAY

使用明确级别记录身份不可变、金额边界、白名单、禁止旧 ID、允许 warning 等规则。

### H. 用户交互

没有 Interaction 时写明不适用；存在时说明类型、展示生成者、回答合同、受控 ID、接受、拒绝、
修改、重复回答、旧回答和恢复行为。

### I. Convergence

没有质量循环时写明不适用；存在时记录 Node/Workflow Scope、Producer、Candidate、Evaluator、
rubric、反馈、预算、耗尽和人工升级。

### J. 副作用、幂等与并发

记录 `SideEffectLevel`、写入、幂等键、effect ledger、expected version、执行开始证据、执行后
只读对账、Confirmation 和重复请求结果。

### K. 错误与恢复

逐项记录错误发生阶段、模型能否修正、Workflow 状态、稳定根因码和恢复方式。执行后异常不能
伪装成参数修正。

### L. 可观测性与隐私

记录关键日志、完整诊断现场、模型/Prompt/Tool Schema 版本、业务敏感数据和禁止进入日志的
平台秘密。

### M. AI 新增与待确认事项

引用本 Node 关联的 ASM、PROP、CONFLICT 或 Q ID。不能把 AI 自行补充的默认值、审核、重试或
异常分支直接混入正式处理步骤。

## 11. AI 新增与待确认事项

AI 根据资料额外提出的设计，以及因资料缺失而采用的临时假设，都必须集中列入“AI 新增与待确认
事项”，由开发者逐项审核；不能直接混入正式工作流蓝图。

使用稳定类别：

- `TEMPORARY_ASSUMPTION`：资料缺失时暂用的假设；
- `OPTIONAL_PROPOSAL`：不是当前必需的增强建议；
- `CONFLICT`：两个当前输入或规则互相冲突；
- `OPEN_QUESTION`：缺少开发者决定的问题；
- `DERIVED`：as-built 蓝图中根据代码整理、尚未由开发者确认的规则。

下列高风险问题必须阻塞编码：

- 改变 DAG 拓扑、分支或 Subworkflow 边界；
- 决定主体、权限、金额、费率或合规结论；
- 决定是否写数据、执行外部操作或自动重试副作用；
- 决定是否需要人工批准；
- 决定 hard failure、warning 或自动接受；
- 决定用户可见正式结果；
- 两项已确认要求互相冲突。

纯命名、展示或已有规范唯一决定的机械映射可以不阻塞，但仍必须记录。

## 12. 从现有输入生成工作流蓝图

生成过程必须分 Pass 进行，不能把“提取需求、设计 DAG、审查自己、直接编码”压在一次输出里。

### Pass 0：确认范围

确认目标服务、当前说明、资料是否存在、代码是否存在、新建/改版/as-built、已确认要求和初步
风险。先判断 Service 与 TaskDefinition 边界。

### Pass 1：整理现有输入

有 `SOURCE_INDEX` 时逐份读取 active 且适用资料，记录未读、节选、OCR、版本和冲突。没有资料时
如实写明需求基线，不伪造索引。

### Pass 2：只提取需求

先生成术语表、当前需求核对表、冲突和缺失信息；禁止提前发明 Node。

### Pass 3：确定 Service 和 Workflow 边界

先编写或更新 `SERVICE_DESIGN.md`，确定服务入口、Capability、主体、TaskDefinition 拆分和非目标。

### Pass 4：形成最小 DAG

只使用已确认需求和平台必需约束，形成 Workflow 合同、Mermaid、正式拓扑表、Node 成立理由、
Interaction、Subworkflow 和 Convergence 边界。

### Pass 5：补全 Node 合同

逐 Node 填写 A～M，并建立字段所有权和下游消费关系。

### Pass 6：重新扫描 AI 新增内容

集中检查 AI 是否增加字段、默认值、异常分支、审核、重试、warning、外部依赖或模型判断。

### Pass 7：独立反向审查

审查当前需求覆盖、无依据设计、图与合同一致性、平台可实现性。审查只输出 findings，不静默修改
工作流蓝图。

### Pass 8：开发者审核

建议依次阅读一页摘要、阻塞问题、AI 新增事项、Mermaid 与拓扑表、高风险 Node、双向核对表和
其余细节。开发者修改必须进入文档 revision，不能只留在聊天里。

### Pass 9：批准并冻结

只有 MUST Requirement 有落点、Node 合同完整、阻塞问题清零、图表一致、字段所有权完整、交互和
失败规则明确、目标版本确定后，开发者才能批准精确 revision。

## 13. 实现阶段规则

### 13.1 不再手工重写长 Prompt

实现 AI 直接读取已批准工作流蓝图。外层执行说明只需要指定文档路径、要求先报告差异、禁止静默
改变设计，并要求完成后生成设计—代码核对表。

工作流蓝图记录 Prompt 的职责、事实边界、禁止事项和最小示例；代码保存完整实现 Prompt；
设计—代码核对表映射两者。禁止复制完整 Prompt 形成第二份可单独修改的文本。

### 13.2 先阅读 Tool 调用可靠性规范

实现包含 Tool、Capability、输入输出 Model、Agent Prompt、参数校验、Interaction 或诊断日志时，
必须完整遵守 [Tool 调用可靠性开发指南](TOOL_CALL_RELIABILITY_GUIDE.md)。工作流蓝图不能以业务
设计为由降低其强类型输入输出、受控状态、执行边界、副作用或诊断规则。

### 13.3 设计映射到现有代码对象

本方案不新增 Workflow Runtime。设计映射到现有对象：

| 蓝图设计 | 典型代码对象 |
| --- | --- |
| Workflow 身份、输入、结果和版本 | `TaskDefinition` |
| DAG Node、依赖和 Convergence | `WorkflowStep` |
| 确定性或 AI Skill 合同 | `SkillDefinition` 和 Pydantic Model |
| AI 职责和 Prompt | `WorkflowAgentDefinition`、Skill/Service Prompt |
| Dispatch | 固定候选、selector、Rule 和 confirmation 定义 |
| Subworkflow | 精确目标和 `SubworkflowCallDefinition` handoff |
| Interaction | 持久化 Input/Confirmation/Review/Selection |
| Service 规则 | Vertical Service、Capability、TargetPolicy 和 ServiceInvocation |

### 13.4 需要改变设计时先停下来

实现困难不授权 AI 改设计。拓扑、合同、Interaction、Convergence、副作用或失败规则需要变化时：

1. 停止受影响部分的编码；
2. 提出可见 patch 和原因；
3. 形成新的 blueprint revision；
4. 把状态改回 `READY_FOR_REVIEW`；
5. 等开发者重新批准后继续。

纯链接、错别字或实现路径更新可以按不影响设计规则的文档修订处理，但不能静默修改。

## 14. 设计—代码核对表

代码完成后，必须使用 [设计—代码核对表模板](templates/DESIGN_CODE_CHECKLIST_TEMPLATE.md)逐项
核对：

- 蓝图和 TaskDefinition 身份、版本；
- Step ID、kind、depends_on 和目标版本；
- 输入输出 Pydantic Model；
- Agent/Handler/Runtime 的责任分配；
- Prompt 职责、事实边界、禁止事项和最小示例如何落实；
- Dispatch、Subworkflow、Interaction 和 Convergence；
- 主体、副作用、幂等、并发、失败和恢复；
- `SERVICE_DESIGN.md` 中服务规则的实现位置；
- AI 新增事项和批准决策是否落实；
- 所有蓝图—代码偏差。

偏差只允许：

- `resolved`：代码或蓝图已经修正；
- `approved_exception`：开发者明确批准并记录原因；
- `blocking`：不能结束实现或交付。

禁止只写“实现略有不同”后继续。

## 15. as-built 工作流蓝图

as-built 蓝图用于描述已有代码当前怎样运行，不得伪装成最初需求。编写时必须：

- 区分开发者确认的当前要求和根据代码整理的事实；
- 将代码推断但尚未确认的规则标为 `DERIVED` 或待确认；
- 发现代码与当前期望不一致时先记录问题，不反向修改需求迎合代码；
- 不因为补写蓝图而自动修改代码；
- 由开发者批准 revision 后，才把它作为以后的当前设计基线。

0.9 试行顺序已经更新为：10086 as-built 格式试点已完成，但其开发者内容审核、问题决定、批准和
格式升级明确延期，当前文档状态保持 `NEEDS_CLARIFICATION` 或 `READY_FOR_REVIEW`。这些延期事项
以后按独立指令执行，不阻塞阶段 D。阶段 D 已收到明确开始指令，并以当前实验版保险方案推荐为
现状参考形成了允许删、改、增现有节点和流程的断代目标设计；服务设计和三份蓝图已经批准。
存量保单 API 断代升级后，服务设计为 `0.5`、三份 v13 蓝图均为 `1.0`；随后 V14 修复了
M5 首轮状态初始化并完成三份 v14 版本核对。开发者已经明确授权编码。保险
方案实验版的现状盘点属于完整流程试点的输入，正式工作流蓝图描述已批准的目标版本；不再另设阶段先
把实验版补成长期维护的 as-built 设计基线。

## 16. 当前明确不做的事情

- 不开发自动读取蓝图并生成代码的工具；
- 不开发 Linter、代码事实导出对照或 CI 阻塞检查；
- 不新增或修改 Workflow Runtime；
- 不把 Markdown 变成必须由机器执行的配置；
- 不自动补写已有服务蓝图；
- 不用蓝图替代 Tool 调用可靠性规范、Pydantic、Runtime、Repository 或领域规则；
- 不在本规范中规定代码测试和业务验收；这些属于其它工作事项。

以后只有开发者重新作出明确决定，才评估自动检查；拥有多个样本本身不构成开发工具的授权。

## 17. 提交审核前检查清单

### 17.1 `SERVICE_DESIGN.md`

- [ ] 服务职责、触发条件和非目标明确；
- [ ] Capability 是完整 Handler 或完整 Workflow，没有暴露内部 Node；
- [ ] 主体、Invocation、Run、Interaction 和目标选择边界明确；
- [ ] 已链接全部 TaskDefinition 蓝图；
- [ ] `docs/README.md` 只有摘要和导航，没有复制完整规则。

### 17.2 工作流蓝图

- [ ] 一个 TaskDefinition 只有一份当前蓝图；
- [ ] 当前需求基线和确认情况已记录；
- [ ] AI 新增和临时假设全部进入集中清单；
- [ ] 所有高风险开放问题已经解决；
- [ ] Mermaid 和第 8 节正式拓扑表使用同一组稳定 Step ID；
- [ ] 每个拓扑 Node 都有 A～M 完整章节；
- [ ] 输入输出、字段所有权、Interaction、Convergence 和失败恢复明确；
- [ ] Prompt 只记录设计合同，没有复制代码中的完整文本；
- [ ] 需求—设计双向核对没有遗漏或无依据设计；
- [ ] 精确 blueprint revision 已由开发者明确批准，AI 没有自行批准。

### 17.3 实现与核对

- [ ] 实现前已经阅读 Tool 调用可靠性规范；
- [ ] 代码映射到现有 Runtime 对象，没有新增平行 Runtime；
- [ ] 实现未静默改变已批准设计；
- [ ] 设计—代码核对表覆盖拓扑、合同、行为、Prompt 和服务规则；
- [ ] 所有偏差为 resolved、approved_exception 或 blocking，且 blocking 为零。

## 18. 与其它文档的关系

- 本规范回答“怎样编写和使用工作流蓝图”；
- [工作流蓝图驱动开发方案](../architecture/WORKFLOW_BLUEPRINT_DRIVEN_DEVELOPMENT_PLAN.md)记录
  方案形成过程、解释和已确认决策；
- [Tool 调用可靠性开发指南](TOOL_CALL_RELIABILITY_GUIDE.md)回答模型可调用合同怎样安全实现；
- [Workflow Runtime 说明](../../src/business_platform/workflows/README.md)回答当前 Runtime 能
  怎样表达和执行设计；
- 当前任务的 `SERVICE_DESIGN.md` 和工作流蓝图回答具体服务与具体 Workflow 应当是什么。

## 19. 变更记录

| 版本 | 日期 | 变化 |
| --- | --- | --- |
| 0.9（阶段 D 存量保单 API 断代升级） | 2026-08-28 | 开发者批准把 M2 从 AI 临时生成改为配置驱动的 HTTP API，并明确请求身份、双快照、TaskRepository、失败和不重试边界；服务设计升为 `0.5`，三份 v13 蓝图 revision `1.0` 获批后完成编码和设计—代码核对。没有新增、修改或运行测试。 |
| 0.9（阶段 D V14 修复） | 2026-08-28 | 开发者要求对客户上下文首轮状态初始化故障采用断代修复；`completed_rounds` 初始化为 `0`，三份 TaskDefinition/Skill 切换到 `14`，不保留 v13 兼容注册，也没有新增或运行测试。 |
| 0.9（阶段 D Capability 默认值回调） | 2026-08-27 | 开发者要求把 `ServiceCapabilityDefinition.execution_timeout_seconds` 公共默认值从 `None` 改回 300 秒；显式 `None` 仍表示本层无限，保险方案 Primary 继续显式为 300 秒。服务设计、三份蓝图和核对表同步到 revision `0.4`；没有修改或运行测试。 |
| 0.9（阶段 D 超时专项） | 2026-08-27 | 开发者重新开始超时工作并要求把公共 Agent/Handler/Capability 默认值改为 180 秒、120 秒和 `None`；具体 Capability 仍可显式覆盖默认值，保险方案 Primary 保留 300 秒。服务设计、三份蓝图和核对表同步到 revision `0.3`，TaskDefinition 版本不变；没有修改或运行测试。 |
| 0.9（阶段 D 编码与核对） | 2026-08-27 | 开发者在批准设计后另行明确授权编码；三个 v12 Workflow 已实现，当前进入设计—代码核对和最终状态同步。按最新指令，本次不继续修改超时默认值或重试机制，也不新增、修改或运行测试。 |
| 0.9（阶段 D 设计批准） | 2026-08-27 | 开发者批准保险方案推荐服务设计 `0.2` 和三份 v12 蓝图 `0.2` 用于代码实现；同时明确暂不开始编码。记录 Stage 2 Review 最多 3 Candidate、阶段四最多 5 Run、G10 第一版范围、版本号和同步超时方案。 |
| 0.9（阶段 D 设计初稿） | 2026-08-26 | 按开发者明确指令开始阶段 D；保险方案推荐目标服务设计、资料索引和三份 v12 蓝图已生成并保持 `READY_FOR_REVIEW`，在开发者批准前不开始编码。 |
| 0.9（阶段状态更新） | 2026-08-26 | 按开发者决定把阶段 C 标记为已完成，同时明确 10086 服务设计和蓝图仍未批准，内容审核、问题决定和格式升级延期为以后独立事项；这些延期事项不再阻塞阶段 D。 |
| 0.9（试行路线更新） | 2026-08-26 | 阶段 D 改为基于当前实验版保险方案推荐执行断代式完整开发流程试点；当前节点和流程允许删除、修改或新增，不要求兼容旧方案；原保险方案 as-built 补写阶段并入阶段 D，且本次路线修改不授权自动开始设计或编码。 |
| 0.9 | 2026-08-24 | 根据工作流蓝图驱动开发方案和开发者确认的 Q-01～Q-12 发布试行版：一个 TaskDefinition 一份蓝图；拓扑表位于蓝图第 8 节；资料提交只用 `.gitignore`；不定义批准人角色；始终创建 `SERVICE_DESIGN.md` 和 README 摘要；当前不开发自动检查工具；存量蓝图只在明确指令后补写。 |
