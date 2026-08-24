# Subworkflow 确定性 Input Mapper 改造进度与交接

## 1. 文档用途

本文档记录业务 Workflow 中 Subworkflow handoff 增加确定性 Input Mapper 的完整设计、
实施步骤、实时进度和接手方法。它既是工作进度表，也是任务被中断后供新开发者继续工作的
交接说明。

维护规则：

1. 每完成一个步骤，立即更新第 9、10、11、13 节。
2. 实现过程中如果出现本文档没有覆盖的新设计选择，先停止编码并向需求方确认。
3. 本次不添加或修改测试代码，也不运行测试。静态检查必须与测试明确区分。
4. 本次不提供代码、持久化任务 JSON 或数据库的前后版本兼容。
5. 不修改 DeerFlow、LangChain、LangGraph 或第三方依赖代码。

## 2. 改造目的

当前每个 `WorkflowStepKind.SUBWORKFLOW` 都必须调用
`WorkflowAgent.prepare_subworkflow()`，由 LLM 生成 child `input_data`。即使 child 输入
只是从父任务业务输入和依赖输出中原样复制几个已经确认的字段，也会发生一次模型调用。

这会造成以下问题：

- 确定性字段搬运被交给概率模型，可能遗漏字段、改变金额或概括长正文；
- 父任务已经确认的档案、预算、文章等事实可能在 handoff 中被重新解释；
- 每次进入 Subworkflow 都增加模型延迟、费用和 Provider 可用性依赖；
- 审计只能看到“模型生成了 child_input”，不能明确追踪每个字段来自哪个父输入或依赖输出；
- Workflow 平台无法表达最常见的“父任务按固定规则调用 child”这一组合方式。

本次要让 Subworkflow 调用边显式选择确定性 `MAPPER` 或语义型 `LLM`，让字段复制、重命名、
组合和确定性计算回到 Python；只有真正需要语义理解时才调用模型。

## 3. 已确认的总体设计

### 3.1 不增加新的 WorkflowStepKind

Input Mapper 不是一个独立业务节点，不新增 `MAPPER` 类型的 `WorkflowStepKind`。它属于
Subworkflow 调用前的 preparation/handoff 策略。若把 Mapper 做成普通 Skill，会把父子交接
拆成两个 DAG 节点，暴露不应被下游消费的中间结果，并破坏 child 创建的统一失败和恢复边界。

### 3.2 handoff 配置位于调用边

新增概念模型：

```text
SubworkflowCallDefinition
├── target: SubworkflowRef
└── handoff: SubworkflowHandoffDefinition
```

配置不能放在 child `TaskDefinition` 上。同一个 child 可能由不同父 Workflow、不同 Step 或
不同 Dispatch 候选调用，每条调用边的字段来源都可能不同。直接 Subworkflow Step 和
`DispatchCandidate` 中的 Subworkflow 目标都应保存完整 `SubworkflowCallDefinition`。

### 3.3 第一阶段只有 MAPPER 和 LLM

```text
SubworkflowHandoffMode
├── MAPPER
└── LLM
```

- `MAPPER`：调用工作流局部注册的 Python Mapper，完全不调用 LLM。
- `LLM`：沿用唯一 Tool、有界修正和完整诊断协议生成 child 输入。
- `mode` 必填，不提供默认值；调用方必须明确选择。
- 第一阶段不增加 `MAPPER_AND_LLM`、`MAPPER_THEN_LLM` 或自动降级。
- Mapper 异常或输出校验失败时不得静默改用 LLM，否则确定性声明会失去可信度。

以后如果出现真实的“Mapper 固定大部分字段、LLM 只填写明确开放路径”需求，应单独设计
`MAPPER_THEN_LLM`，并明确可填写路径、覆盖权和冲突语义，不能隐式改变现有模式。

## 4. 目标数据合同

计划新增或替换以下类型：

- `SubworkflowHandoffMode`
- `SubworkflowHandoffSource`
- `SubworkflowHandoffDefinition`
- `SubworkflowCallDefinition`
- `SubworkflowInputMapperContext`
- `SubworkflowInputMapperResult`
- `SubworkflowHandoffDecision`
- `SubworkflowInputMapperRegistry`
- `SubworkflowInputMapperBinding`
- `bind_subworkflow_input_mapper()`

### 4.1 SubworkflowHandoffDefinition

主要字段：

- `mode`：必填的 `MAPPER` 或 `LLM`；
- `mapper_name`：`MAPPER` 时必填，`LLM` 时禁止；
- `handoff_prompt`：只允许 `LLM` 使用，用于补充本次 child 输入的语义生成说明。

`SubworkflowRef` 继续只表示 child 的命名空间、任务名和精确版本；
`SubworkflowCallDefinition` 把目标和本次调用策略组合起来。

### 4.2 Mapper Context

`SubworkflowInputMapperContext` 只向 Mapper提供经过隔离的可信快照：

- 已通过 `TaskTreeOrchestrator.business_input_snapshot()` 的父任务业务输入；
- 当前 Step 的直接依赖输出；
- 冻结的 `TaskMemoryContext`；
- 当前 Node/Workflow Convergence 允许传给 Producer 的 `IterationFeedback`；
- 当前 `WorkflowStep` 和固定 `SubworkflowRef`；
- 去除编排保留字段后的父任务业务快照。

Mapper 不得生成或修改 `owner_id`、`subject_id`、`root_task_id`、`parent_task_id`、
`parent_step_id`、`depth` 或 `__workflow_parent__`。这些字段仍由
`TaskTreeOrchestrator.new_child_task()` 在 child 业务输入校验完成后注入。

### 4.3 Mapper Result 与统一 Decision

Mapper 返回一个封闭的 `SubworkflowInputMapperResult`：

```text
READY / EXECUTE
└── child_input

REQUEST_INPUT
└── input_requests
```

为复用现有 Interaction 状态机，内部 Action 继续使用 `StepAgentAction.EXECUTE` 和
`StepAgentAction.REQUEST_INPUT`，但 Mapper 结果不携带模型、Prompt、目标身份等运行时字段。

Runtime 将 Mapper 结果或 LLM Tool 结果统一包装为 `SubworkflowHandoffDecision`，其中保存：

- `source=MAPPER | LLM`；
- 固定 child Workflow 身份；
- `action`；
- 已规范化的完整 `child_input` 或非空 `input_requests`；
- `decision_reason`；
- Mapper 名称，或者 LLM 模型和 Prompt 版本。

现有 `SubworkflowAgentDecision` 将硬删除。Subworkflow 的决定不再保存到含义不准确的
`StepExecution.agent_decision` 联合中，而是保存到专用
`StepExecution.subworkflow_handoff_decision`。普通 Skill 和 Dispatch 的 Agent 决定继续
使用原字段。

## 5. 目标运行流程

一次 Subworkflow handoff 的顺序如下：

1. Engine 从冻结定义取得 `SubworkflowCallDefinition`。
2. 使用公共投影入口取得父任务业务输入，不能把 `__workflow_parent__` 交给 Mapper 或 LLM。
3. `mode=MAPPER` 时调用当前 Workflow 局部的 `SubworkflowInputMapperRegistry`；不创建
   `AIMessage`、`ToolMessage`、模型 Usage 或伪造模型决定。
4. `mode=LLM` 时调用 `WorkflowAgent.prepare_subworkflow()`；只绑定一个控制 Tool，Tool
   Schema 仍由 child `TaskDefinition.input_model` 生成。
5. 两条路径都使用 child `TaskDefinition.normalize_input()` 校验并规范化完整
   `child_input`。Provider Schema 和 Mapper 返回类型都不能替代这道服务端校验。
6. `REQUEST_INPUT` 进入现有 `WAITING_INPUT` 和 `WorkflowInteraction`；只有 Mapper 或 LLM
   明确返回该分支才表示缺少用户事实。
7. Mapper 抛异常、返回错误类型、字段缺失或 child Model 校验失败都进入强类型
   `WorkflowFailure`，不得自动变成人工补资料。
8. `EXECUTE` 时由 `TaskTreeOrchestrator` 注入可信谱系并原子创建 child。
9. 成功 handoff 保存完整 `SubworkflowHandoffDecision`；恢复时通过冻结决定和 child ID
   对账，不重新猜测历史输入。

## 6. Convergence、恢复和失败语义

- 同一个 Node iteration 内，已经创建 child 后不得重新运行 Mapper 或 LLM。
- Node Convergence 明确进入下一 iteration 时会重新运行 handoff，使 Mapper 或 LLM 能读取
  新的 `IterationFeedback`，并创建新 child。
- Workflow Convergence 创建新的 `WORKFLOW_RUN`，因此自然重新运行 handoff。
- `REQUEST_INPUT` 回答后继续当前 iteration，并用最新业务输入重新运行对应策略。
- Mapper 必须是无外部副作用的确定性函数。允许同步或异步调用形态，不代表允许读取易变外部
  状态或执行写操作；需要的事实必须通过 Context 快照传入。
- Mapper/LLM/child Model/深度限制/child 创建失败都在真实 Subworkflow Step 上保存
  `WorkflowFailure`；父任务和 Service 继续传播同一 `failure_id`。

## 7. 硬切换与不兼容边界

本次不保留：

- 没有 handoff 配置的裸 Subworkflow Step；
- `SubworkflowAgentDecision` 类型别名或旧 JSON 双读；
- `WorkflowStep.subworkflow: SubworkflowRef` 的旧持久化形状；
- `DispatchCandidate.subworkflow: SubworkflowRef` 的旧持久化形状；
- `StepExecution.agent_decision` 中的旧 Subworkflow 决定；
- Pipeline `subworkflow()` 和 `.subworkflow()` 的旧无策略调用形式；
- Mapper 失败后自动调用 LLM 的隐式兼容行为；
- 旧任务 JSON 转换和数据库迁移。

已有运行中任务如果保存了旧 Subworkflow Schema，新代码将不能恢复。受影响 Workflow 必须提升
定义版本，只注册新版本。数据库不会由本任务自动删除或转换。

## 8. 主要改动范围

核心代码：

- `business/src/business_platform/workflows/models.py`
- `business/src/business_platform/workflows/pipeline.py`
- `business/src/business_platform/workflows/registry.py`
- `business/src/business_platform/workflows/catalog.py`
- `business/src/business_platform/workflows/agent.py`
- `business/src/business_platform/workflows/engine.py`
- `business/src/business_platform/workflows/dispatching.py`
- `business/src/business_platform/workflows/orchestration.py`
- `business/src/business_platform/workflows/__init__.py`

现有业务调用点：

- Tutorial `choose-channel` 的 `editor-review` Dispatch 候选；
- Tutorial `archive-article` 直接 Subworkflow；
- Tutorial `build_dispatch_policy_recipes()` 中的演示候选；
- Insurance Plan Recommendation 的 `insurance-plan-pricing-convergence` Subworkflow。

当前有效的 Workflow README、技术说明、架构文档、根 `AGENTS.md` 和
`TOOL_CALL_RELIABILITY_GUIDE.md` 也要同步更新。历史 work-progress 文档保留当时事实，不做
机械替换。

明确不修改：

- `backend/packages/harness/deerflow`；
- LangChain、LangGraph 和第三方包；
- 数据库迁移；
- 任意测试文件。

## 9. 实施步骤与实时状态

| 步骤 | 内容 | 状态 | 交接提示 |
| --- | --- | --- | --- |
| 0 | 阅读约束、强制规范，梳理 Subworkflow 全链路和工作区状态 | 已完成 | 已完整阅读可靠性指南 2.7；工作区开始时干净 |
| 1 | 创建本工作进度与交接文档 | 已完成 | 已记录目标、合同、运行语义、边界、调用点和版本待确认项 |
| 2 | 改造核心 Model、Pipeline DSL 和公共导出 | 已完成 | 已按硬切方案删除旧 handoff 形状，调用边必须显式选择 MAPPER 或 LLM |
| 3 | 实现 Mapper Registry、Catalog Binding 和启动期引用校验 | 已完成 | Mapper 已按父 Workflow 隔离，缺少绑定会在创建 Engine 前失败 |
| 4 | 接入 Agent、Engine、Interaction、恢复和 Convergence | 已完成 | MAPPER 路径不创建模型历史或 Usage；两种来源共用 Decision 和 child 状态机 |
| 5 | 迁移 Tutorial、保险方案和 Dispatch 候选 | 已完成 | 三条真实调用边及 Tutorial 静态配方均已显式使用 MAPPER |
| 6 | 更新开发标准、架构文档、AGENTS 和详细中文注释 | 已完成 | 有效文档已同步；历史分析只增加当前状态说明，未机械改写 |
| 7 | 非测试静态审阅、遗留符号检查和最终交接 | 已完成 | 代码任务完成；未运行测试，动态运行行为仍未验证 |

## 10. 已经完成的工作

- 已完整阅读根 `AGENTS.md` 提供的业务约束和
  `TOOL_CALL_RELIABILITY_GUIDE.md` 2.7 全文。
- 已确认仓库中没有更深层的 `business/AGENTS.md`；本次不进入 `backend/` 或 `frontend/`。
- 已确认任务开始时 `git status --short` 无输出，工作区干净。
- 已梳理 `SubworkflowRef`、`SubworkflowAgentDecision`、Pipeline、Registry、Catalog、
  `WorkflowAgent.prepare_subworkflow()`、`WorkflowEngine`、`TaskTreeOrchestrator`、Dispatch
  投影和现有业务调用点。
- 已确认公开 Service Capability 输出只投影 task ID、状态、Interaction、正式结果和失败，
  不直接暴露 `StepExecution` 或 Subworkflow handoff 决定。
- 已确认三条真实调用边都有明确、确定性的字段来源：
  - Tutorial 编辑审阅：主题和可选要求来自父业务输入，文章来自 `draft-article`；
  - Tutorial 归档：主题和可选要求来自父业务输入，文章来自 `confirm-article`；
  - 保险定价：三个 child 字段分别原样来自 `archive-profile`、
    `confirm-premium-budget`、`confirm-existing-coverage`。
- 已创建本文档并完成步骤 1。
- 已完成步骤 2：
  - 删除 `SubworkflowAgentDecision`，增加来源中立的 `SubworkflowHandoffDecision`；
  - 增加 `SubworkflowHandoffMode`、`SubworkflowHandoffSource`、
    `SubworkflowInputMapperResult` 和 `SubworkflowInputMapperContext`；
  - 增加 `SubworkflowHandoffDefinition` 与 `SubworkflowCallDefinition`，把“调用哪个 child”
    和“如何准备 child 输入”固定在同一条调用边上；
  - `WorkflowStep.subworkflow` 与 `DispatchCandidate.subworkflow` 均改为保存完整
    `SubworkflowCallDefinition`；
  - `StepExecution` 使用独立的 `subworkflow_handoff_decision` 字段保存 handoff 结果，
    不再把它塞进只适合普通 Skill/Dispatch 的 `agent_decision`；
  - Pipeline 的直接 Subworkflow 和 Dispatch Subworkflow 候选都必须显式填写
    `handoff_mode`，裸 `SubworkflowRef` 不再是合法 DSL 目标；
  - 公共聚合入口已导出新增的 handoff Model，并删除旧 Decision 的导出。
- 已完成步骤 3：
  - 增加 `SubworkflowInputMapper` 调用协议和
    `SubworkflowInputMapperRegistry`，同步与异步 Mapper 统一返回
    `SubworkflowInputMapperResult`，异常不会被 Registry 偷换成补充资料或 LLM 回退；
  - 增加 `SubworkflowInputMapperBinding` 与 `bind_subworkflow_input_mapper()`，
    `TaskRegistration` 可显式声明当前父 Workflow 唯一可见的 Mapper；
  - `WorkflowCatalog` 为每张 Definition 创建独立 Mapper Registry，并放入对应
    `WorkflowToolScope` / `WorkflowAgent`，同名 Mapper 不能跨 Workflow 隐式借用；
  - 启动期会检查直接 Subworkflow 与 Dispatch Subworkflow 候选中的所有 `MAPPER` 名称；
    Definition 引用了未绑定名称时，在 Engine 创建前直接失败；
  - 子工作流引用、命名空间依赖和 Convergence 副作用递归检查已改为从
    `SubworkflowCallDefinition.target` 读取精确 child 引用。
- 已完成步骤 4：
  - `WorkflowAgent.prepare_subworkflow()` 现在只接受显式 `LLM` 调用边，调用前再次核对
    handoff mode 和 child 精确版本；LLM Tool 结果也统一保存为
    `SubworkflowHandoffDecision(source=LLM)`；
  - `handoff_prompt` 已进入 LLM 请求的当前调用边说明，但不会替代 child Tool Schema 或
    Pydantic 运行时校验；
  - `WorkflowEngine` 增加统一 preparation 入口：`MAPPER` 从父 Workflow 局部 Registry
    调用，`LLM` 才进入 Agent；两者之后共用补充资料、child 创建、谱系注入和失败流程；
  - Mapper Context 使用去除编排保留字段、并按 Convergence 反馈开关裁剪后的父任务深
    拷贝，同时提供依赖输出、冻结记忆、当前反馈、Step 与完整调用边；
  - Mapper 的 `EXECUTE` 结果和 LLM 结果都再次通过 child
    `TaskDefinition.normalize_input()`；Mapper 异常、返回错误类型或 child 校验失败直接
    进入真实 Subworkflow Step 的 `WorkflowFailure`，没有 LLM 回退；
  - `MAPPER` 路径不会追加 `WorkflowAgentMessage`、不会写模型 Usage，也不会伪造模型
    Decision；`LLM` 路径继续沿用现有完整诊断和用量预算；
  - `REQUEST_INPUT` 回答后重新执行当前策略；同一 iteration 的已冻结 `EXECUTE` handoff
    会核对来源、Mapper 名、child 身份和规范化输入后复用；
  - Node Convergence 开始新 iteration 时会清空 handoff Decision，但保留 Dispatch 已选
    目标；Workflow Convergence 的新 `WORKFLOW_RUN` 自然从空状态重新 preparation；
  - `TaskTreeOrchestrator.new_child_task()` 已明确同时接受 Mapper/LLM 的受检业务输入，并
    继续独占 owner、subject、root、parent、depth 和 `__workflow_parent__` 的注入权；
  - 已对本阶段涉及的核心生产文件执行 Ruff `F` 类静态检查，结果通过；这不是测试，未
    运行任何测试命令。
- 已完成步骤 5：
  - Tutorial 的 `TUTORIAL_VERSION` 已从 `5` 断代提升到 `6`，没有保留旧版本注册；
  - Tutorial 增加两个独立 Mapper：编辑审阅从 `draft-article` 读取
    `ArticleOutputInput`，归档从 `confirm-article` 读取完整
    `ArticleConfirmationOutput`；两者都从父业务输入取得主题和可选写作要求，再用
    `ArticleHandoffTaskInput` 组装 child 输入；
  - Tutorial Mapper 只有父主题确实缺失时才明确返回 `REQUEST_INPUT`；固定依赖缺失或
    结构损坏会抛错形成 `WorkflowFailure`，不会让用户为内部快照错误补资料；
  - `choose-channel` 的 `editor-review` 候选、直接 `archive-article` 调用边和
    `build_dispatch_policy_recipes()` 静态示例均显式配置 `MAPPER` 与稳定 Mapper 名；
  - Tutorial 主 `TaskRegistration` 已局部绑定两个 Mapper，两个 child Registration 不会
    看见父 Mapper；
  - Insurance Plan Recommendation 的 Workflow/Skill 版本已从 `10` 断代提升到 `11`，
    两张 Workflow 的 Agent Prompt 版本也同步为 `11`，Service/Capability 版本保持 `7`；
  - 保险定价 Mapper 严格按一一对应关系读取并校验 `archive-profile`、
    `confirm-premium-budget` 和 `confirm-existing-coverage`，再形成
    `CoveragePricingWorkflowInput`；它从不返回内部错误型 `REQUEST_INPUT`；
  - 主保险 Workflow 的定价调用边与主 Registration 已显式配置/绑定该 Mapper，定价 child
    Registration 仍只拥有自身 Skill 与 Evaluator；
  - 已对三个迁移后的生产文件执行 Ruff `F` 类静态检查，结果通过；未运行测试。
- 已完成步骤 6：
  - 根 `AGENTS.md` 已加入 Subworkflow 调用边、Mapper 局部绑定、业务投影、统一 child
    校验、失败、不计模型 Usage 和 Convergence 重跑的强制约束；
  - `TOOL_CALL_RELIABILITY_GUIDE.md` 从 `2.7` 更新为 `2.8`，新增 5.29 专节、开发前清单、
    代码评审清单、反模式、实现索引、检视状态和变更记录；开发标准索引同步到 `2.8`；
  - Workflow `README.md`、`TECHNICAL_GUIDE.md`、`WORKFLOW_ENGINE_METHOD_GUIDE.md` 已更新
    DSL 示例、数据模型、Registry、运行顺序、恢复和任务树说明；旧的无 handoff
    `.subworkflow()` 示例不再作为当前 API；
  - 初学者架构说明、保险技术模块说明和 Workflow Blueprint 设计方案已补充
    `SubworkflowCallDefinition`、`MAPPER | LLM` 选择及 Blueprint 字段要求；
  - 历史性的 `WORKFLOW_DAG_FAILURE_RESILIENCE_ANALYSIS.md` 没有机械重写旧分析，只在开头
    增加 2026-08-24 当前状态说明，明确后文 `DIRECT` Mapper 待办已经由正式 `MAPPER`
    方案实现；
  - 核心 Model、Registry、Catalog、Agent、Engine、Orchestrator、Pipeline 以及两个业务
    Workflow 均增加或修正了详细中文注释，说明职责、协作方式和缺失该边界的后果；代码
    实体名在注释中保持英文。
- 已完成步骤 7：
  - 对本次修改的 12 个生产 Python 文件执行了 Ruff format，随后执行
    `ruff format --check`，结果为 12 个文件均已格式化；
  - 对上述生产文件执行 Ruff 的 `F`、`I`、`RUF022` 关键规则检查，结果全部通过；这些
    规则分别覆盖未定义名称/无效导入等基础正确性、导入顺序和公共导出顺序；
  - 完整 Ruff 规则扫描仍会报告 64 条存量告警：23 条 `FURB157`、19 条 `BLE001`、
    6 条 `ISC004`、6 条 `TRY004`、5 条 `B023`、3 条 `SIM102`、1 条 `B004` 和 1 条
    `PLW0120`。已按报告行号核对，它们都位于本次新增 handoff/Mapper 区间之外；本次一度
    引入的 `catalog.py` import 顺序告警已修正。为避免夹带无关重构，没有修改这些存量代码；
  - `git diff --check` 通过，没有空白错误；
  - 已搜索生产源码，确认不存在 `SubworkflowAgentDecision` 或旧解析方法名残留；生产代码
    只有 Pipeline 内部负责构造新调用合同的 `SubworkflowRef(...)`，业务调用点不再直接
    创建裸引用；
  - 已逐个展开四处业务 `subworkflow(...)` 调用，确认 Tutorial 两个真实调用点、一个
    Dispatch 配方，以及保险定价调用点都显式填写 `handoff_mode=MAPPER` 和稳定 Mapper 名；
  - 已确认 Tutorial 版本为 6，Insurance Plan Workflow/Skill 与 Prompt 版本为 11；旧
    版本常量没有残留；
  - 已检查变更文件清单，没有修改 `backend/`、任意测试目录、DeerFlow、LangChain 或
    LangGraph；没有添加或修改测试，也没有运行测试、测试收集或测试入口。

### 10.1 还要做什么

本次需求范围内没有剩余编码步骤。由于需求方明确禁止测试，以下内容有意没有执行，不能把
静态检查通过写成“运行行为已经验证”：

- 没有验证 Mapper 的 `EXECUTE`、`REQUEST_INPUT`、异常失败和恢复路径的真实运行结果；
- 没有验证 Node/Workflow Convergence 下的新 iteration/new run 行为；
- 没有验证旧任务 JSON 的恢复结果；本次本来就要求硬切，旧数据应直接不兼容；
- 没有运行 Tutorial 或 Insurance 的 Workflow/Service 测试。

如果以后需求方另行允许测试，应由新的任务先评估并更新现有测试合同，再执行测试；不要在
本次交接后偷偷补兼容代码，也不要把旧任务恢复失败改成自动降级。

## 11. 已确认的实施选择

### 11.1 现有调用边是否全部迁移为 MAPPER

需求方已确认：上述三条真实调用边全部改为 `MAPPER`，因为它们都只需要复制和强类型校验，
不需要语义判断。`LLM` 模式继续保留为框架能力，但当前活动 Workflow 不为了示例强行调用
模型。

### 11.2 版本断代范围

需求方已确认核心持久化 Schema 按以下范围断代：

- Tutorial 的共享 `TUTORIAL_VERSION` 从 `5` 提升到 `6`；由于该常量同时用于 Tutorial
  Workflow 和 Skill，只注册整套新版本；
- Insurance Plan Recommendation 的 `PLAN_RECOMMENDATION_TASK_VERSION` 和
  `PLAN_RECOMMENDATION_SKILL_VERSION` 从 `10` 提升到 `11`；只注册新版本；
- Tutorial Service/Capability 保持当前 `2`，Insurance Plan Service/Capability 保持当前
  `7`。原因是两项公开输出 Model 不包含 `StepExecution` 或 handoff Decision，公开 JSON
  Schema 不发生变化，不应为内部 Workflow 断代无意义地提升 Service 合同版本。

只按该方案注册新版本，不保留旧版本注册、别名、双读或数据迁移。

## 12. 接手操作说明

当前编码、文档同步和非测试静态检查都已经完成，没有尚未实现的步骤。如果后续开发者需要
继续做经需求方另行授权的测试、上线或新模式扩展，应：

1. 先阅读本文档第 2 至第 7 节，不要重新设计已经确认的 `MAPPER | LLM` 语义。
2. 阅读 `TOOL_CALL_RELIABILITY_GUIDE.md` 2.8 全文，尤其是 5.16、5.26、5.29、8、9、13.8。
3. 执行 `git status --short`，确认是否出现本文档未记录的新改动。
4. 查看第 9 节第一个未完成步骤，并核对第 11 节是否已有需求方答复。
5. 每完成一个步骤，立即更新第 9、10、11、13 节。
6. 不给旧 `SubworkflowRef` 持久化形状增加兼容 Validator，不读取旧任务 JSON。
7. 不添加、修改或运行测试；只做静态阅读、搜索和需求方允许的非测试检查。
8. 不修改 DeerFlow、LangChain 或 LangGraph 来实现业务 handoff。
9. 发现新的语义或版本选择时停止编码，先向需求方确认。

## 13. 变更日志

- 2026-08-24：创建文档；记录目的、完整推荐方案、运行与恢复语义、硬切边界、现有调用点、
  实施步骤和两项待确认的断代范围。
- 2026-08-24：完成步骤 0 和步骤 1；核心代码尚未修改，等待需求方确认第 11 节。
- 2026-08-24：需求方确认三条真实调用全部使用 `MAPPER`，Workflow/Skill 按推荐范围提升
  版本，Service/Capability 保持现有版本；开始步骤 2。
- 2026-08-24：完成步骤 2。核心 Model、持久化执行字段、Pipeline DSL 和 Model 公共导出
  已完成断代改造；开始步骤 3，准备增加 Workflow 局部 Mapper Registry、Catalog Binding
  与启动期闭包校验。
- 2026-08-24：完成步骤 3。Mapper 的调用协议、Workflow 局部 Registry、Catalog Binding、
  Tool scope 和启动期引用校验已经接通；开始步骤 4，接入 Agent/Engine 的统一 handoff
  决定、交互、恢复和 Convergence 重跑规则。
- 2026-08-24：完成步骤 4。Mapper/LLM 已归一到独立 handoff Decision 与同一 child 状态
  机，确定性路径没有模型消息和 Usage，恢复与两层 Convergence 语义已经落地；核心生产
  文件 Ruff `F` 静态检查通过。开始步骤 5，迁移 Tutorial 与保险方案的真实调用边。
- 2026-08-24：完成步骤 5。Tutorial 两条调用边、Dispatch 静态配方和保险定价调用边均已
  使用确定性 Mapper；Tutorial 提升到版本 6，Insurance Plan Workflow/Skill 和 Prompt
  提升到版本 11，公开 Service/Capability 版本未改。开始步骤 6，同步有效开发标准、架构
  文档、根 AGENTS 和源码说明。
- 2026-08-24：完成步骤 6。可靠性指南发布 2.8，根 AGENTS、Workflow 三份主要指南、
  初学者/保险/Blueprint 架构说明和源码中文注释均已同步；历史分析仅追加当前实现说明。
  开始步骤 7，只做非测试静态审阅、格式/遗留符号检查和最终交接。
- 2026-08-24：完成步骤 7。12 个生产 Python 文件的格式检查通过，Ruff `F`/`I`/`RUF022`
  通过，空白、旧符号、调用策略、版本和禁改目录检查完成；完整 Ruff 的 64 条存量告警已
  记录且未夹带修复。按要求没有添加、修改或运行测试，本次编码任务完成。
