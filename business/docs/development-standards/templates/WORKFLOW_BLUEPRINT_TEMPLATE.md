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
created_at: "YYYY-MM-DD"
updated_at: "YYYY-MM-DD"
implementation_paths: []
---

# `<Workflow 名称>` 工作流蓝图

> 一份蓝图只对应一个 `TaskDefinition`。删除所有编写说明占位符后再提交审核。不适用的固定章节
> 必须写“不适用及原因”，不能直接删除。
>
> 如果确实存在 `SOURCE_INDEX.md`，在 Front Matter 增加：
>
> `source_index: "../../source_materials/SOURCE_INDEX.md"`
>
> `source_index_revision: "<版本>"`

## 1. 一页审核摘要

| 项目 | 内容 |
| --- | --- |
| Workflow 解决的问题 | `<一句话>` |
| 入口 | `<Capability/Subworkflow/其它受控入口>` |
| 业务主体 | `<类型、来源；不适用时说明>` |
| 正式成功结果 | `<Result Model 和业务含义>` |
| Node 数量 | `<数量>` |
| 并行点 | `<无或 Step ID>` |
| Dispatch | `<无或数量/ID>` |
| Subworkflow | `<无或数量/精确目标>` |
| Interaction | `<无或类型/数量>` |
| Convergence | `<无/NODE/WORKFLOW>` |
| 写操作/不可逆操作 | `<无或摘要>` |
| 当前阻塞问题 | `<数量和 ID>` |
| AI 新增与待确认事项 | `<数量和 ID>` |
| 相比上一 revision 的设计变化 | `<首次建立或摘要>` |
| 建议优先审核 | `<3～5 个高风险位置>` |

## 2. 范围、触发、主体、成功结果与非目标

### 2.1 触发条件和入口

- `<谁在什么状态下启动或创建本 TaskDefinition>`

### 2.2 业务主体

| 项目 | 设计 |
| --- | --- |
| `requires_subject` | `<true/false>` |
| 主体类型 | `<customer/order/...>` |
| 主体来源 | `<强类型输入/父任务/Runtime>` |
| 何时固定 | `<创建 TaskInstance 之前/不适用>` |
| 后续是否允许改变 | `<禁止/不适用>` |

### 2.3 前置条件

- `<必须满足的条件>`

### 2.4 正式成功结果和结束条件

- `<result_step、Result Model、业务完成定义>`

### 2.5 本 Workflow 负责什么

- `<职责>`

### 2.6 Service、Subject Memory 或其它服务负责什么

- `<边界；引用 SERVICE_DESIGN.md 或其它正式文档>`

### 2.7 明确非目标

- `<本 Workflow 不负责的相似事项>`

## 3. 术语表

| 术语 | 本蓝图中的唯一含义 | 容易混淆的含义 |
| --- | --- | --- |
| `<术语>` | `<定义>` | `<Rule/AI Evaluator/人工 Review 等>` |

## 4. 当前需求核对表

| ID | 当前要求 | 类型/优先级 | 当前状态 | 确认情况 | 蓝图落点 | 最近变更 | 已知依据（可空） |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `REQ-001` | `<一条可明确核对的要求>` | `<功能/MUST>` | `<当前有效/待确认/已替代/已取消>` | `<开发者已确认/尚未确认>` | `<NODE/合同/非目标>` | `<变化>` | `<SRC/开发者本次确认/无>` |

规则：

- 一行只表达一项要求；
- 示例不能自动升级为强制要求；
- 已替代要求必须指向替代它的 REQ 或 DEC；
- 每条 MUST 最终映射到 Node、合同、服务规则或明确非目标；
- 没有书面资料时如实记录开发者确认，不能虚构来源。

### 4.1 当前需求基线说明

`<说明当前要求来自开发者确认、哪些资料和哪些已批准 DEC；没有资料时明确写出。>`

## 5. AI 新增与待确认事项

| ID | 类别 | 内容 | 为什么出现 | 缺少的依据 | 影响范围 | 风险 | AI 建议 | 是否阻塞 | 开发者结论 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `ASM-001` | `<TEMPORARY_ASSUMPTION/OPTIONAL_PROPOSAL/CONFLICT/OPEN_QUESTION/DERIVED>` | `<内容>` | `<原因>` | `<缺少什么>` | `<Node/合同>` | `<高/中/低>` | `<最小建议>` | `<是/否>` | `<pending/accepted/rejected>` |

AI 新增内容未经开发者接受并形成 DEC，不得进入正式 DAG 或 Node 规则。

## 6. Workflow 级输入、结果、Agent、记忆和预算合同

### 6.1 Workflow 身份

| 字段 | 值 | 代码映射 |
| --- | --- | --- |
| namespace | `<namespace>` | `TaskDefinition.namespace` |
| name | `<name>` | `TaskDefinition.name` |
| version | `<version>` | `TaskDefinition.version` |
| requires_subject | `<true/false>` | `TaskDefinition.requires_subject` |

### 6.2 根输入合同

| 字段 | 类型/Model | 必填 | 所有者 | 来源 | 校验/不变量 | 禁止来源 |
| --- | --- | --- | --- | --- | --- | --- |
| `<field>` | `<type>` | `<是/否>` | `<用户/模型/Runtime/Handler>` | `<来源>` | `<约束>` | `<不得从旧历史猜测等>` |

目标 Pydantic Model：`<ModelName>`。

### 6.3 正式结果合同

| 项目 | 设计 |
| --- | --- |
| result_step | `<稳定 Step ID>` |
| result_model | `<Pydantic Model>` |
| 成功不变量 | `<必须成立的条件>` |
| 用户可见结果 | `<字段或投影>` |
| 内部审计结果 | `<字段或记录>` |

### 6.4 WorkflowAgent Prompt 设计合同

> 只记录设计合同，不复制代码中的完整 Prompt。

| 项目 | 内容 |
| --- | --- |
| Agent 职责 | `<必须判断或生成什么>` |
| 允许使用的事实 | `<当前输入、依赖、记忆等>` |
| 禁止事项 | `<不得猜 ID、不得改系统字段等>` |
| 唯一 Tool/结果 | `<Tool 和输出合同>` |
| 最小正确示例 | `<短示例>` |
| 常见错误示例 | `<短示例>` |
| 最终 Prompt 代码位置 | `<待实现 path:symbol>` |

### 6.5 主体记忆

| 项目 | 设计 |
| --- | --- |
| 是否关联 SubjectMemoryModule | `<是/否>` |
| TaskMemoryContext 来源 | `<启动时快照/不适用>` |
| 哪些 Node 可见 | `<Step ID>` |
| WorkflowAgent 是否可见 | `<include_memory_context>` |
| 禁止重复放入的位置 | `<input_data/child payload 等>` |

### 6.6 预算和终态

| 项目 | 设计 |
| --- | --- |
| LoopBudget | `<限制>` |
| 模型/Handler 超时边界 | `<分别说明>` |
| 完成 | `<状态和结果>` |
| 暂停 | `<条件>` |
| 取消 | `<条件>` |
| 失败 | `<强类型根因和传播>` |

## 7. Mermaid DAG

> 只用于可视化。必须使用与第 8 节相同的稳定 Step ID。

~~~mermaid
flowchart LR
    A["step-a"] --> B["step-b"]
~~~

## 8. 正式拓扑表

> 本表位于当前 Markdown 内，是 DAG 直接依赖关系的唯一正式定义处。Mermaid 与本表不一致时，
> 先以本表为准，再修正 Mermaid。

| Node ID | 稳定 Step ID | 类型 | 目标与版本 | 直接依赖 | Agent/选择模式 | Interaction | Convergence | 副作用 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `NODE-01` | `step-a` | `<SKILL/DISPATCH/SUBWORKFLOW>` | `<skill/workflow@version>` | `无` | `<REQUIRED/DISABLED/RULE/...>` | `<无/类型>` | `<无/NODE/WORKFLOW>` | `<NONE/READ/WRITE/IRREVERSIBLE>` |
| `NODE-02` | `step-b` | `<类型>` | `<目标>` | `step-a` | `<模式>` | `<值>` | `<值>` | `<值>` |

拓扑检查：

- [ ] Node ID 唯一；
- [ ] 稳定 Step ID 唯一；
- [ ] 所有直接依赖都存在；
- [ ] 无自依赖和环；
- [ ] 并行关系由依赖决定；
- [ ] Dispatch/Subworkflow 使用精确目标版本；
- [ ] Mermaid 覆盖相同 Step ID 和边。

## 9. 数据流与字段所有权

| 字段/对象 | 所有者 | 唯一正式来源 | 谁可修改 | 首次产生位置 | 下游消费者 | 生命周期 | 敏感性 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `<field>` | `<用户/模型/Runtime/Handler>` | `<输入/依赖/记忆>` | `<主体>` | `<位置>` | `<Step>` | `<范围>` | `<说明>` |

重点检查：

- 模型填写后是否又被 Handler 覆盖；
- Runtime 字段是否错误暴露给模型；
- parent/child 是否重复推断同一事实；
- 编排保留字段是否进入领域 Model；
- Candidate、正式结果和审计数据是否混用。

## 10. Node 详细设计

> 为第 8 节每个 Node 复制一份下面的 A～M 模板。每个拓扑 Node 必须有且只有一个详细章节。

### NODE-01：`<稳定 Step ID>` — `<人类可读名称>`

#### A. 身份与拓扑

| 字段 | 值 |
| --- | --- |
| Node ID | `NODE-01` |
| 稳定 Step ID | `<step-id>` |
| kind | `<SKILL/DISPATCH/SUBWORKFLOW>` |
| 目标与版本 | `<target@version>` |
| 直接依赖 | `<Step ID；无则写无>` |
| 下游 | `<Step ID>` |
| allow_skip | `<true/false + 依据>` |
| agent_mode/selector | `<模式>` |
| Interaction | `<无/类型>` |
| Convergence | `<无/NODE/WORKFLOW>` |
| SideEffectLevel | `<级别>` |

#### B. 业务目的

- 对应 Requirement：`<REQ ID>`；
- 为什么需要：`<原因>`；
- 成功后解锁：`<下游>`。

#### C. 允许读取的输入

| 字段/对象 | 类型 | 必填 | 来源 | 所有者 | 校验 | 禁止来源 |
| --- | --- | --- | --- | --- | --- | --- |
| `<field>` | `<type>` | `<是/否>` | `<根输入/依赖/记忆/反馈>` | `<主体>` | `<规则>` | `<旧 Agent 历史等>` |

#### D. 正式输出合同

| 字段/对象 | 类型 | 生成者 | 业务含义 | 下游用途 | 校验/不变量 |
| --- | --- | --- | --- | --- | --- |
| `<field>` | `<type>` | `<AI/Handler/Runtime>` | `<含义>` | `<用途>` | `<约束>` |

- Candidate 与正式 output：`<区别/不适用>`；
- 空成功：`<允许/禁止>`；
- warning：`<位置>`；
- 用户可见正文：`<位置>`；
- 审计数据：`<位置>`；
- 输出合同失败：`<处理>`。

#### E. 执行责任和 Prompt 设计合同

| 责任 | AI | Python Handler | Runtime | 人类 | 外部系统 |
| --- | --- | --- | --- | --- | --- |
| `<事项>` | `<职责>` | `<职责>` | `<职责>` | `<职责>` | `<职责>` |

AI 参与时填写：

| Prompt 设计项 | 内容 |
| --- | --- |
| 职责 | `<必须判断/生成什么>` |
| 允许事实 | `<输入和依赖>` |
| 禁止事项 | `<不得补充什么>` |
| 唯一 Tool/正式结果 | `<合同>` |
| 最小正确示例 | `<短示例>` |
| 常见错误示例 | `<短示例>` |
| 最终 Prompt 实现位置 | `<path:symbol>` |

`agent_mode=DISABLED` 时说明为什么可信输入足以确定性执行。

#### F. 处理步骤

1. `<读取已校验输入>`；
2. `<确定性校验>`；
3. `<模型在封闭合同内判断或生成；不适用则删除本步>`；
4. `<Handler 规范化和派生字段>`；
5. `<引用与跨字段复核>`；
6. `<形成 Candidate/Interaction/正式输出>`；
7. `<持久化副作用证据>`；
8. `<解锁下游>`。

#### G. MUST / MUST NOT / SHOULD / MAY

**MUST**

- `<必须满足>`

**MUST NOT**

- `<禁止发生>`

**SHOULD**

- `<默认做法>`

**MAY**

- `<可选做法>`

#### H. 用户交互

`<不适用：本节点不产生 Interaction；或者填写下表。>`

| 项目 | 设计 |
| --- | --- |
| 类型 | `<Input/Confirmation/Review/Selection>` |
| 展示内容生成者 | `<Handler/Runtime>` |
| 回答 Model | `<Model>` |
| ID 怎样受控 | `<Runtime/Continuation>` |
| 接受后 | `<行为>` |
| 拒绝/修改后 | `<行为>` |
| 重复或旧回答 | `<处理>` |
| 恢复后 | `<行为>` |

#### I. Convergence

`<不适用：一次执行产生正式输出；或者引用第 14 节对应 ID。>`

#### J. 副作用、幂等与并发

| 项目 | 设计 |
| --- | --- |
| SideEffectLevel | `<级别>` |
| 数据库/外部写入 | `<无或说明>` |
| 幂等键 | `<规则>` |
| effect ledger | `<规则>` |
| expected_version/lease | `<规则>` |
| 执行开始证据 | `<记录>` |
| 执行后异常对账 | `<只读 Probe/人工>` |
| 是否需要 Confirmation | `<是/否 + 依据>` |
| 重复请求结果 | `<处理>` |

#### K. 错误与恢复

| 错误 | 发生阶段 | 模型能否修正 | Workflow 状态 | 根因码 | 恢复方式 |
| --- | --- | --- | --- | --- | --- |
| `<错误>` | `<执行前/执行后>` | `<是/否>` | `<状态>` | `<reason_code>` | `<恢复>` |

#### L. 可观测性与隐私

- 关键日志事件：`<event>`；
- 必须保留的完整诊断：`<消息、Schema、输入、异常等>`；
- 模型/Prompt/Tool Schema 版本：`<记录位置>`；
- 业务敏感数据：`<范围>`；
- 禁止进入普通日志的平台秘密：`<API Key/密码/Session 等>`。

#### M. AI 新增与待确认事项

- `<ASM/PROP/CONFLICT/Q/DERIVED ID；没有时写“无，经 Pass 6 复核”>`

## 11. Dispatch 目录

> 没有 Dispatch 时写“不适用：本 Workflow 不包含 Dispatch”。

| Dispatch ID/Step | 固定候选与精确目标 | selector | Rule 允许集/推荐 | confirmation | 唯一结论 | 歧义/冲突 | 可信选择来源 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `<ID>` | `<candidate -> target@version>` | `<RULE/LLM/RULE_AND_LLM>` | `<规则>` | `<ALWAYS/WHEN_AMBIGUOUS/NEVER>` | `<处理>` | `<处理>` | `<来源>` |

## 12. Subworkflow 目录

> 没有 Subworkflow 时写“不适用：本 Workflow 不调用 Subworkflow”。

| 调用 Step | 为什么独立 | child namespace/name/version | handoff mode | Mapper/LLM 职责 | parent→child 字段 | Runtime 注入字段 | child Result | 等待/失败传播 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `<step>` | `<原因>` | `<精确目标>` | `<MAPPER/LLM>` | `<稳定 mapper 名/模型判断>` | `<逐字段>` | `<owner/subject/...>` | `<Model>` | `<规则>` |

## 13. Interaction 目录

| Interaction ID | Node | 类型 | 展示内容生成者 | 回答合同 | 接受后 | 拒绝/修改后 | 重复/旧回答 | 是否阻塞 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `<ID>` | `<Step>` | `<Input/Confirmation/Review/Selection>` | `<主体>` | `<Model>` | `<行为>` | `<行为>` | `<处理>` | `<是/否>` |

## 14. Convergence 目录

> 没有 Convergence 时写“不适用：本 Workflow 不包含质量收敛循环”。

| 字段 | 内容 |
| --- | --- |
| convergence_id | `<ID>` |
| scope | `<NODE/WORKFLOW>` |
| Producer | `<Node/Workflow>` |
| Candidate 合同 | `<Model>` |
| Evaluator 类型/版本 | `<定义>` |
| rubric | `<稳定 ID 和含义>` |
| ACCEPT | `<处理>` |
| ITERATE | `<处理>` |
| NEEDS_HUMAN | `<处理>` |
| FAIL | `<处理>` |
| iteration_feedback 可见性 | `<规则>` |
| max_iterations | `<数值>` |
| no_progress_limit | `<数值>` |
| 耗尽策略 | `<处理>` |
| Evaluator 异常 | `<处理>` |
| 副作用上限 | `<规则>` |
| 人工升级 | `<规则>` |
| 旧 Candidate/Run 保留 | `<规则>` |

## 15. 失败、警告与恢复矩阵

| 情况 | 分类 | 是否已执行副作用 | Workflow 状态 | 用户看到什么 | 是否可自动重试 | 恢复方式 | 依据 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `<缺少事实/校验失败/并发/Handler 异常/...>` | `<Input/warning/failure/...>` | `<是/否/未知>` | `<状态>` | `<展示>` | `<是/否>` | `<方式>` | `<REQ/DEC/平台规范>` |

至少覆盖：缺少用户事实、Tool/input_model 不合法、未知引用、warning、用户拒绝、并发变化、
执行前失败、执行后异常、Subworkflow 失败、Result Contract 失败、Evaluator 失败、Loop 耗尽、
取消和暂停。

## 16. 非功能约束

| 约束 | 设计 | 依据/代码映射 |
| --- | --- | --- |
| 模型输出和 Schema 大小 | `<限制>` | `<依据>` |
| Agent/Handler 超时 | `<分别说明>` | `<依据>` |
| 并发与 lease | `<规则>` | `<依据>` |
| 幂等与 effect ledger | `<规则>` | `<依据>` |
| 主体和数据隔离 | `<规则>` | `<依据>` |
| 隐私和日志 | `<规则>` | `<依据>` |
| 可恢复性 | `<规则>` | `<依据>` |
| 可观测性 | `<规则>` | `<依据>` |
| 外部依赖 | `<规则>` | `<依据>` |
| 性能、成本和 Token | `<规则>` | `<依据>` |
| 版本兼容 | `<规则>` | `<依据>` |

## 17. 需求—设计双向核对表

### 17.1 当前需求 → 设计

| Requirement | 当前状态 | 工作流蓝图位置 | Node/合同/服务规则 | 结果 |
| --- | --- | --- | --- | --- |
| `REQ-001` | `<状态>` | `<章节>` | `<对象>` | `<covered/out-of-scope/blocking>` |

### 17.2 设计 → 依据

| Node/设计规则 | 当前需求 | 平台依据 | 已批准 DEC | AI 新增项 | 批准状态 |
| --- | --- | --- | --- | --- | --- |
| `<NODE/规则>` | `<REQ>` | `<规范>` | `<DEC>` | `<ASM/无>` | `<状态>` |

## 18. 实现映射

> 实现前填写预计对象；代码完成后的实际对应关系写入设计—代码核对表。

| 蓝图设计 | 预计代码对象/Model | 预计位置 | 当前状态 |
| --- | --- | --- | --- |
| `<Workflow/Node/合同/Prompt>` | `<TaskDefinition/WorkflowStep/SkillDefinition/Model>` | `<path:symbol>` | `<待实现/已有>` |

## 19. 审批与需求变更记录

### 19.1 当前批准记录

| 项目 | 内容 |
| --- | --- |
| approved_blueprint_revision | `<未批准则写未批准>` |
| approved_source_index_revision | `<不存在时写不适用>` |
| 当前需求基线 | `<说明>` |
| target_definition_version | `<版本>` |
| 确认者 | `<可识别名称；不记录角色>` |
| 确认日期 | `<YYYY-MM-DD>` |
| 未阻塞事项 | `<ID>` |
| 允许采用的假设 | `<ID>` |

AI 不得自行填写批准结论。

### 19.2 DEC 记录

| DEC ID | 日期 | 问题 | 选项 | 开发者决定 | 影响范围 |
| --- | --- | --- | --- | --- | --- |
| `DEC-001` | `<YYYY-MM-DD>` | `<问题>` | `<选项>` | `<决定>` | `<Node/合同>` |

### 19.3 revision 变更记录

| blueprint revision | 日期 | 当前需求变化 | 设计规则变化 | target definition version 影响 | 开发者确认 |
| --- | --- | --- | --- | --- | --- |
| `0.1` | `<YYYY-MM-DD>` | `<首次基线>` | `<首次设计>` | `<版本>` | `<状态>` |
