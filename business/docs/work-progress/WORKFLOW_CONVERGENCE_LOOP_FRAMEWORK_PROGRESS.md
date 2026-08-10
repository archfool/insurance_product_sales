# Workflow Convergence 循环框架改造进度与工作交接

## 一、当前状态速览

- 文档创建日期：2026-08-06
- 最近恢复日期：2026-08-10
- 当前阶段：**下一轮 Producer 反馈传递开关已完成静态收口**
- 最近完成：步骤 5 至步骤 9 已逐项复核并收口；Node/Workflow Loop、五类 Evaluator、
  根预算、Supervisor/Run、External 回调、Input continuation、保险 V8 主/子 Workflow、
  断代数据库基线和架构文档已经形成一套一致实现。
- 当前正在做：无。本次新增字段、Node/Workflow 投影、Handler 快照裁剪、文档和交接记录
  已经同步完成。
- 下一步：若要改变默认值、只传部分反馈字段，或把本开关扩展成安全权限边界，需要先
  重新确认公共语义；当前没有擅自扩展。
- 验证状态：已完成 Producer 入口交叉阅读、字段搜索、测试文件差异检查、
  `git diff --check` 和 `git diff HEAD --check`。**按用户要求，没有新增或修改测试，也没有
  运行测试、导入、compile、Alembic、应用启动或其它运行时验证。**

接手者开始工作时，应先阅读本文档的“已经确认的设计”“实施步骤与状态”“当前改动和
下一步”三部分，再执行 `git status --short` 查看工作树。不得回滚不属于本任务的改动。

## 二、工作目的

改造前的 `ReviewRequest` 只能通过人工回答触发修订，并依赖 `ReviewPolicy.revise_to_step_id`
把某个节点及其后代恢复为 `PENDING`。这套机制虽然有静态祖先校验、次数上限和副作用
检查，但仍然把“展示候选”“评价质量”“指定回退位置”和“重新调度”绑在了一起。

本次工作要把它替换为通用的 Convergence 循环框架。完成后应满足：

1. `WorkflowStep` 和 `TaskDefinition` 都可以通过定义期 Python 参数声明
   `ConvergencePolicy`；这里的“配置”不是 YAML、JSON 或运行时用户参数。
2. Handler 或 Workflow Run 先产生独立 Candidate，Evaluator 再返回结构化评价；
   `LoopController` 负责持久化、预算、下一轮和最终提交。
3. 支持 Rule、AI、Human、External 和 Composite Evaluator；AI 可以直接返回
   `ACCEPT`，不强制追加人工审核。
4. Node Convergence 只循环当前 Node；多 Node 循环必须先提取为 Subworkflow；
   Workflow Convergence 由运行时 `WorkflowSupervisor` 创建多个独立 Workflow Run。
5. 不再把已完成节点及其后代原地清空。旧 Candidate 和旧 Workflow Run 必须保留为
   accepted、rejected、failed 或 cancelled 的审计记录。
6. HumanEvaluator 继续使用 `ReviewRequest` / `ReviewResponse` 与用户交互，但
   Handler 不再返回 `ReviewRequest`，也不再存在物理回退目标。
7. 每轮有独立的 iteration number、candidate revision、输出、评价、反馈和执行引用；
   进程重启后可以从持久化状态继续。
8. 循环有最大轮数、总时间、模型 token/成本接口和无进展检测；嵌套循环受根任务总
   预算约束。
9. `SideEffectLevel` 继续作为简单的外部操作等级。`ConvergencePolicy` 通过
   `max_side_effect_level` 声明允许的最高等级，默认 `READ`。
10. 删除旧 Review 回退协议，不保留旧代码路径、旧任务恢复或数据迁移。

如果没有这个框架，Rule/AI/人工审核会继续各自发明控制字段，复杂任务只能依靠物理
节点 ID 回退，Workflow 重构容易影响控制语义，长期运行也缺少清楚的轮次、预算和停滞
审计。

## 三、用户要求和不可违反的边界

1. 必须持续更新本文档。每完成一个步骤，立即把该步骤改成“已完成”，并写清楚实际
   做了什么、涉及哪些文件、还剩什么。
2. 不新增或修改任何测试代码。
3. 不运行任何测试。不要执行 pytest、unittest、测试 Make target 或其它测试命令。
4. 不做代码前后版本兼容：
   - 不保留 `ReviewPolicy` 兼容别名；
   - 不适配旧持久化 Review 状态；
   - 旧运行中任务不保证恢复；
   - 不增加一次性数据迁移。
5. 新增和修改的关键模块、类、字段、方法及不直观分支必须有详细中文注释。
6. 中文注释中提到 `WorkflowStep`、`ConvergencePolicy`、`Evaluator` 等代码实体时，
   必须保留英文标识，不翻译类名或方法名。
7. 文档、注释和用户沟通使用通俗中文，避免直译和含混术语。
8. **以最新要求为准**：2026-08-09 用户重新要求，凡是现有要求和已确认方案没有覆盖、
   且会改变公开契约、持久化结构、状态语义或执行边界的选择，都必须先向用户确认，再
   开始对应代码。2026-08-06 的“后续按推荐方案直接实施”授权已经被本条替代。
9. 用户明确要求第一版包含全部已经讨论并确认的能力，不能只交付一个缺少 Workflow
   Convergence、AI 自动接受或持久化恢复的半成品版本。开发过程可以按步骤推进，但
   最终交付必须完整。
10. 当前工作树已经有三份与本任务前置讨论有关的未提交文档改动：
    - `business/src/business_platform/workflows/README.md`
    - `business/src/business_platform/workflows/TECHNICAL_GUIDE.md`
    - `business/src/business_platform/workflows/WORKFLOW_ENGINE_METHOD_GUIDE.md`

    这些改动必须保留，并在本任务文档迁移阶段继续调整，不能回滚。

## 四、已经确认的术语和设计

### 4.1 只有两个公开配置层级

```text
WorkflowStep.convergence
  = Node Convergence

TaskDefinition.convergence
  = Workflow Convergence
```

`WorkflowSupervisor` 是实现 Workflow Convergence 的运行时组件，不是第三种用户配置。
后续代码和文档不再把 “Subworkflow Convergence” 当成独立配置类型。

当一个 Subworkflow 相关循环出现时，要明确区分：

1. 被调用的 `TaskDefinition` 自己配置 `convergence`：这是 Workflow Convergence；
2. 父 Workflow 的 `SUBWORKFLOW` 类型 `WorkflowStep` 配置 `convergence`：这是父级
   Node Convergence；
3. 两者同时存在：先完成 child Workflow 自己的内部 Convergence，再由父级 Node
   Evaluator 评价已接受的 child 结果。父级返回 `ITERATE` 时创建新的 child Workflow
   Instance，不覆盖 child 自己的策略。

### 4.2 多 Node 循环必须提取为 Subworkflow

不实现“任意选中一组 Node 形成 Region”或运行时 `goto`。例如：

```text
保额分配 → 保费试算
    ↑___________|
```

应提取为一个有明确输入和正式结果的 Subworkflow，再在它的 `TaskDefinition` 上配置
Workflow Convergence。这样父 Workflow 的其它节点不会被重放，Subworkflow 每轮也有
独立 Workflow Run。

### 4.3 Workflow 正式结果契约

只要 `TaskDefinition.convergence` 非空，就必须同时声明：

```python
result_step_id: str
result_model: type[BaseModel]
```

- `result_step_id` 是当前 Workflow 唯一的正式结果来源；它必须引用当前定义中真实且
  没有后继节点的终点 Node。
- `result_model` 是正式结果的 Pydantic 数据契约。
- 如果多个分支共同形成结果，应新增一个最终聚合 Node，而不是向 Evaluator 暴露整张
  `TaskInstance.output_data`。
- Workflow Run 完成后，Engine 先取出 `result_step_id` 的输出并用 `result_model`
  校验；校验失败属于执行契约失败，不交给 AI 猜测。
- Workflow Evaluator 只接收规范化后的正式 Candidate。

### 4.4 Candidate、评价和提交顺序

```text
Body 执行
  ├─ NeedsInput
  │    → WAITING_INPUT
  │    → 回答后继续当前 iteration
  │
  └─ Candidate
       ↓
     Evaluator
       ├─ ITERATE      → 保存反馈并创建下一轮
       ├─ NEEDS_HUMAN → HumanEvaluator 创建 ReviewRequest
       ├─ FAIL         → FAILED
       └─ ACCEPT
            ↓
          ConfirmationRequest（如果有）
            ├─ approve → COMMIT / COMPLETED
            └─ reject  → FAILED
```

Convergence 与 Confirmation 同时存在时，固定采用“先评价，接受后再确认”。Input 等待
不增加 iteration；Confirmation 拒绝仍是失败，不转换成质量迭代。

### 4.5 Evaluator 结构化协议

计划采用以下核心语义：

```python
class EvaluationVerdict(StrEnum):
    ACCEPT = "accept"
    ITERATE = "iterate"
    NEEDS_HUMAN = "needs_human"
    FAIL = "fail"
```

`EvaluationOutcome` 至少保存：

- `verdict`
- 用户可读且可审计的 `reason`
- 下一轮可执行的 `instructions`
- 结构化 `issues`
- 可选 `scores`、`confidence` 和 `progress_signature`
- 当前 `candidate_revision`
- Evaluator 名称、版本及 AI Prompt/模型等 provenance

规则：

- `ITERATE` 必须提供非空 `instructions` 或 `issues`；否则下一轮没有改变依据。
- AI Evaluator 可以直接 `ACCEPT`。
- HumanEvaluator 把 `ReviewResponse.ACCEPT` 映射为 `ACCEPT`，把
  `ReviewResponse.REVISE` 映射为 `ITERATE`。
- ExternalEvaluator 尚未返回时进入持久化等待状态，回调必须携带当前
  `candidate_revision`。
- CompositeEvaluator 默认按 `FAIL > ITERATE > NEEDS_HUMAN > ACCEPT` 聚合；只有
  全部必须参与的 Evaluator 都接受，最终才接受。
- Evaluator 不能动态选择回放范围、修改 DAG 或直接调用 LoopController 状态迁移。

### 4.6 ConvergencePolicy 和预算

计划字段至少包括：

```python
class ConvergencePolicy(BaseModel):
    evaluator: EvaluatorRef
    max_iterations: int
    max_elapsed_seconds: float | None = None
    max_model_tokens: int | None = None
    max_cost: float | None = None
    no_progress_limit: int = 2
    max_side_effect_level: SideEffectLevel = SideEffectLevel.READ
    on_exhausted: ExhaustedAction = ExhaustedAction.NEEDS_HUMAN
    on_evaluator_error: EvaluatorErrorAction = EvaluatorErrorAction.NEEDS_HUMAN
```

- `max_iterations` 包含第一次 Candidate，不表示“额外重试次数”。
- 技术执行 `attempts`、业务 `iteration_number` 和对外交互用
  `candidate_revision` 必须分开计数。
- 达到最大轮数或停滞上限时支持 `FAIL`、`NEEDS_HUMAN` 和显式
  `ACCEPT_LAST`；默认 `NEEDS_HUMAN`。
- 达到上限后，普通 Human Review 不能继续 `REVISE` 产生新一轮；只能接受最后结果或
  拒绝。修改预算后恢复不在本次范围中。
- Producer/Handler 异常继续走现有失败逻辑，不进入质量循环。
- Evaluator 异常不等于 Candidate 不合格；本次不实现自动技术重试，只按
  `on_evaluator_error` 转人工或失败。

### 4.7 SideEffectLevel 简化策略

继续使用现有 `SkillDefinition.side_effect: SideEffectLevel`，不引入补偿、版本化写入或
自动幂等策略。

`ConvergencePolicy.max_side_effect_level` 是定义期 Python 参数，按以下顺序比较：

```text
NONE < READ < WRITE < IRREVERSIBLE
```

- 默认 `READ`，保持“纯计算和只读可以循环”的安全默认值。
- Catalog 递归检查普通 Skill、Router 所有候选和 Subworkflow 内部节点的最高等级。
- 嵌套 Convergence 采用更严格的有效上限。
- 配置 `WRITE` 或 `IRREVERSIBLE` 表示 Workflow 作者已经人工核对并接受重复执行的
  后果。框架只做装配校验和审计，不做回滚、补偿、幂等或风险推断。

### 4.8 ReviewRequest 保留但改变归属

保留人机交互模型，但删除旧回退职责：

- `ReviewRequest` 由 HumanEvaluator 根据当前 Candidate 创建；
- Handler 不再返回 `review_request`；
- 删除 `ReviewPolicy`、`revise_to_step_id`、`RevisionFeedback`、
  `WorkflowRevisionRecord` 和目标 descendants 原地失效逻辑；
- Review 回答继续使用 Candidate revision 拒绝旧回复；
- 不增加任何兼容适配器。

### 4.9 ReAct 不属于本次新循环模块

Producer 或 AI Evaluator 内部可以使用宿主已有的 ReAct Runtime，但 LoopController 只
看到一次 Candidate 或一次 `EvaluationOutcome`。本次不会在 `business` 内重新实现
model → tool → observation → model 调度器，也不会让 `business` 直接依赖
`backend/harness` Middleware。

## 五、目标运行状态和持久化记录

### 5.1 Node Convergence

```text
PENDING
  ↓
RUNNING_BODY
  ↓
CANDIDATE_READY
  ↓
EVALUATING
  ├─ ACCEPT       → 可选 Confirmation → COMPLETED
  ├─ ITERATE      → 保存 IterationRecord → 下一轮 RUNNING_BODY
  ├─ NEEDS_HUMAN → WAITING_REVIEW
  └─ FAIL         → FAILED
```

Candidate 被接受前不能投影到正式 `TaskInstance.output_data`，也不能解锁下游。

### 5.2 Workflow Convergence

```text
Workflow Logical Task / WorkflowSupervisor
  ├─ Workflow Run 1 → rejected
  ├─ Workflow Run 2 → rejected
  └─ Workflow Run 3 → accepted
```

每轮必须有独立持久化 Run 或等价的独立执行记录。不能把同一个 `TaskInstance.steps`
原地清空后假装开始新 Run。被接受 Run 的 `result_step_id` 输出成为逻辑 Workflow 的
正式结果。

### 5.3 计划新增的持久化数据

`LoopExecution` 至少记录：

- 稳定 `loop_id`
- 当前状态
- `current_iteration`
- `candidate_revision`
- 当前 Body execution / child task / evaluation 标识
- 开始时间
- 最近 Candidate hash
- 无进展计数
- 最新 `IterationFeedback`

`IterationRecord` 至少记录：

- iteration number 和 Candidate revision
- Body execution ID 或 child task ID
- Candidate 输出及 canonical hash
- Evaluator 结果和 provenance
- 下一轮反馈
- accepted / rejected / failed / cancelled
- 开始和完成时间

大输出第一版可以继续使用 JSON；是否改成 artifact 引用不属于已经确认的必需能力，
不得在没有用户确认时扩大实现范围。

## 六、实施步骤与状态

### 步骤 1：建立工作进度和交接文档

状态：**已完成**

要做：

- 记录完整目标、用户约束、已确认设计、分步计划、风险和接手方法。
- 记录当前工作树已有改动，防止后续误删。

已经做：

- 已创建本文档。
- 已记录本次禁止测试、禁止兼容、需要详细中文注释等硬约束。
- 已记录全部已确认的公开语义和目标状态机。
- 已确认工作树已有三份 Workflow 文档改动，后续必须保留。

还要做：

- 每完成后续步骤继续更新本文档。

### 步骤 2：只读盘点现有实现和影响范围

状态：**已完成**

要做：

- 盘点 `models.py` 中 Review、Interaction、Task、Step、Skill 和状态模型。
- 盘点 `pipeline.py` 与 `catalog.py` 的 DSL 透传和装配校验。
- 盘点 `engine.py`、`control.py`、`orchestration.py`、Repository 和 SQL 持久化事务。
- 盘点 Agent、DeerFlow 集成和 Human Review 投影。
- 盘点保险方案等现有 Workflow 的 Review 使用位置。
- 识别用户尚未确认、但会影响公开契约或持久化结构的实现选择。

已经做：

- 已搜索所有 `ReviewPolicy`、`ReviewRequest`、`RevisionFeedback`、
  `review_request`、`revision_history` 和 `WAITING_REVIEW` 调用点。
- 已完成对模型/DSL、运行时/持久化、业务/集成三个方向的并行只读审查；审查过程没有
  修改文件，也没有运行测试。
- 已确认旧 Review 不是一个孤立分支，而是同时贯穿 `models.py`、`pipeline.py`、
  `catalog.py`、`control.py`、`engine.py`、`agent.py`、公共导出和 DeerFlow 投影。
- 已确认现有 `TaskInstance` 同时表示逻辑任务和一次 DAG 运行，现有
  `StepExecution.child_task_id` 只能保存一个 child；Workflow Convergence 不能直接在
  同一份 `steps` 上清空重来。
- 已确认 SQL Repository 把完整 `TaskInstance` 存在 `payload_json` 中，因此
  `LoopExecution` 和 `IterationRecord` 第一版可以继续放在任务快照里，不必新建迭代表。
- 已确认 Workflow Evaluator 不能复用 Handler 的 `StepExecution.execution_id` 和
  lease；它需要独立的 `evaluation_id`、`candidate_revision` 和提交围栏。
- 已确认 Node Convergence 接受 Candidate 前不能沿用当前“Handler 返回后直接写入
  `TaskInstance.output_data`”的路径。
- 已确认档案草稿适合 Node Convergence；保额分配适合放进新方案设计 Subworkflow 的
  Node Convergence；“保额分配 → 保费试算”必须提取为配置 Workflow Convergence 的
  Subworkflow，并新增确定性结果聚合节点。
- 已确认档案、保额、保费三份人工审核 Prompt 的现有信息和展示顺序都必须保留；尤其
  保费 Prompt 必须继续逐项展示产品、被保险人、责任、保额、保费、期限和警告。
- 已确认档案归档并发冲突仍属于 `InputRequest`，不迁移为 Convergence。
- 已确认 `business` 不能直接依赖 DeerFlow/Harness；AI Evaluator 仍需通过宿主注入的
  Model Factory 创建模型。
- 已确认 External Evaluator 当前没有回调入口，若第一版真正支持异步等待，需要新增
  Engine/Service 提交协议，并决定是否暴露 DeerFlow HTTP 入口。
- 已确认现有父步骤 child 唯一索引无法保存 Subworkflow Node 的多轮 child，需要改变
  数据库索引或只支持全新数据库；这属于必须先确认的数据库升级边界。
- 已确认现有幂等键只含 `task_id + step_id`。如果 Node Loop 允许 `WRITE`，第二轮可能
  被错误当成第一轮重复请求，因此需要明确 iteration 是否进入幂等键。

还要做：

- 无。

### 步骤 3：确认审计中发现的未决实现选择

状态：**已完成**

要做：

- 只列出用户要求没有覆盖、且不能由内部实现自由决定的选择。
- 向用户说明每个选项的影响并取得明确答复。
- 如果没有新的产品/架构选择，记录“无新增未决项”后继续。

已经做：

- 已把审查发现的问题合并为本文件“十一、已经确认并实施的实现选择”。
- 已为每个选择给出推荐值和影响，避免只抛出抽象问题。
- 用户已经确认 11.1、11.3 至 11.11 的推荐方案。
- 11.4 保留字段名 `escalation_evaluator`，其含义是自动评价无法继续决定时使用的
  `HumanEvaluator`。
- 11.9 的 `loop_budget` 是整棵任务树的循环安全预算，不是向用户收费；默认只启用
  `max_total_iterations=64`，时间、token 和 cost 上限默认关闭。
- 用户最终确认 11.2 采用数据库断代方案：不新增旧库升级 migration，直接修改现有
  Alembic 基线；新代码只支持从空业务数据库创建 schema。

还要做：

- 无。

### 步骤 4：实现 Convergence 核心模型、Evaluator 协议和 DSL

状态：**已完成**

要做：

- 新增 `ConvergencePolicy`、`EvaluatorRef`、`EvaluationOutcome`、
  `IterationFeedback`、`IterationRecord` 和 `LoopExecution` 等模型。
- 为 `WorkflowStep` 与 `TaskDefinition` 增加 `convergence`。
- 为 Workflow 正式结果增加 `result_step_id` 与 `result_model`。
- 在 Pipeline DSL 透传上述定义期参数。
- 新增 Evaluator Registry/Binding，支持 Rule、AI、Human、External、Composite。
- 使用中文详细说明各模型的职责、配合关系和缺失后果。
- 删除旧 `ReviewPolicy` 等模型和公开导出，不保留兼容别名。

已经做：

- 已完成只读设计审查和全部公开选择确认。
- 已新增 Convergence、Evaluator、Candidate、Loop、iteration、usage 和根预算核心模型；
  `WorkflowStep`、`TaskDefinition`、`StepExecution`、`TaskInstance` 已加入对应静态配置和
  运行快照字段。
- 已把 Skill 正常返回契约改为 `SkillNeedsInput` / `SkillCandidate` 两个明确分支，
  `SkillExecutionContext` 改为接收 `iteration_feedback` 和 `iteration_number`。
- 已新增 Evaluator 执行模块和 Workflow 局部 Registry，Rule、AI、Human、External 与
  Composite 共用 `EvaluationDispatch`；AI Tool 协议允许自动 `ACCEPT`，并累计协议修复
  期间的全部标准模型用量。
- Pipeline DSL、Catalog 装配校验、公共注册入口和基线数据库 DDL 已完成断代迁移。
- 已把 `WorkflowAgent` 接到新的 Skill 返回分支和 `iteration_feedback`，并把模型用量
  写入 `WorkflowAgentMessage`；协议修复的每次模型调用都会计入累计用量。
- Catalog 已在装配期验证 Evaluator 局部引用、非 Human 主 Evaluator 的人工升级入口、
  Composite 禁止嵌套以及递归 Subworkflow 的 `SideEffectLevel` 上限。
- 旧 `ReviewPolicy`、`RevisionFeedback`、`WorkflowRevisionRecord` 和物理回退字段已从
  核心 Python API 删除，没有兼容别名。

还要做：

- 无。后续若静态复核发现步骤 4 的确定性缺陷，应在本文追加修复记录，不重新引入旧协议。

### 步骤 5：实现 Node Convergence 运行状态机

状态：**已完成**

要做：

- Handler/Executor 产生 Candidate 后先持久化，再调用 Evaluator。
- Candidate 接受前不得完成 Node 或解锁下游。
- `ITERATE` 保存本轮记录和反馈，再创建下一轮 Node execution。
- Human/External 等待、过期 revision、CAS、lease 和取消必须保持可恢复。
- Input 等待继续当前 iteration；Confirmation 放在接受之后。
- Producer 和 Evaluator 的 execution ID、lease 和超时彼此独立。

已经做：

- Engine 已加入 Node iteration 预留、Candidate 暂存、Evaluator lease、Human/External
  等待、`ACCEPT` 后正式提交、`ITERATE` 反馈和下一轮创建等主路径。
- `SkillNeedsInput.continuation_state` 已接入 `StepExecution.output`，等待 Input 时不会
  投影到正式 `output_data`；`StepExecution.usage` 已用于持久化普通步骤用量。
- 已加入局部/根预算检查、`exhaustion_reason` 和
  `FAIL / NEEDS_HUMAN / ACCEPT_LAST` 耗尽归约。
- 已把 WorkflowAgent、Handler、AI Evaluator、External 回调和模型协议失败的已知用量
  接到根 `LoopBudgetState.usage`；Composite 按新增子结果计量，不会在等待恢复后重复加总。
- 并行 child 的根 iteration reservation 和根 usage 使用重新读取后的 CAS 合并；Node
  Subworkflow 的 child 用量只加入局部 Loop，根预算不重复计量。
- 已复核 `ITERATE` 只把当前 Node 恢复为下一轮 `PENDING`，不会清空其它 Node；Router
  第一次选定的 `RouterDecision` 保持不变，下一轮只重做固定目标。
- 已复核 Handler/WorkflowAgent 失败直接结束 Node Loop，不会被误当成质量不合格而自动
  `ITERATE`；失败前已经完成的 Agent 响应和 usage 会先进入审计与预算。
- 已修复 WorkflowAgent 在协议修复后遭遇 Provider 异常时丢失前序 usage 的问题；Router
  或 Subworkflow 控制 Tool 收到完整但类型错误的响应时，也会把可读取 usage 随异常提交。
- 已确认 `SkillNeedsInput.continuation_state` 会保存在 `StepExecution.output`，用户补充
  输入后仍在同一 iteration 继续；它不会进入正式 `TaskInstance.output_data`，也不会
  自动撤销 Handler 已经发生的行为。

还要做：

- 无。

### 步骤 6：实现 Workflow Convergence 和 WorkflowSupervisor

状态：**已完成**

要做：

- Workflow 直接配置 `TaskDefinition.convergence`。
- 每轮创建独立 Workflow Run，不清空上一轮。
- 按 `result_step_id` 和 `result_model` 提取、校验正式 Candidate。
- 接受后把被接受 Run 的正式结果投影给调用方。
- 根 Workflow 和作为 Subworkflow 被调用时使用同一机制。
- 正确定义内部 Convergence 与父级 Node Convergence 的嵌套顺序和预算消费。

已经做：

- 已新增 `CONVERGENCE_SUPERVISOR` / `WORKFLOW_RUN` 身份、每轮独立 Run、正式
  `result_data`、Supervisor→Run 树关系和内部 Run 列表隐藏。
- Engine 已写入 Run 创建、结果模型校验、Workflow Evaluator、接受/迭代/确认和失败
  传播主路径；Repository 与 SQL 基线已有 Run 唯一约束和评价 lease。
- `IterationRecord.child_task_id` 与 `WORKFLOW_RUN.id` 已在 attach 和恢复读取时双向核对；
  Repository 的所有普通保存/提交路径会冻结创建期身份，不能把 Run 或 child 改挂。
- Supervisor 会从已完成 Run 的 `StepExecution.usage`、Node Loop 和业务 child 确定性汇总
  本轮 Producer 用量，只加入 Workflow 局部预算；内部 Run 仍不会出现在普通任务列表。
- 已确认 Supervisor 本身不执行 DAG；每次 `ITERATE` 都创建新的 `WORKFLOW_RUN`，旧 Run
  及其步骤、消息、Candidate、评价和副作用记录继续保留。
- 已确认 `result_step_id` 必须是不可跳过的终点，Run 完成后由 `result_model` 规范化唯一
  Candidate；接受后写入 Supervisor 的 `result_data`，父 Subworkflow 只读取正式结果。
- 已确认 Workflow Confirmation 不伪造结果 Step：Run 先完成，Supervisor 先评价，接受后
  才用 `step_id=None` 的稳定交互等待确认。
- 任务树查询、失败传播、暂停/取消和待答交互查询都沿 Supervisor→Run 内部边继续遍历；
  Run 与 Supervisor 同一 `depth`，不会冒充普通业务 child。

还要做：

- 无。

### 步骤 7：迁移 Human Review 和全部 Evaluator 实现

状态：**已完成**

要做：

- HumanEvaluator 创建 `ReviewRequest` 并处理 accept/revise。
- RuleEvaluator 执行确定性规则。
- AIEvaluator 使用结构化结果并允许自动 `ACCEPT`。
- ExternalEvaluator 支持持久化等待和带 Candidate revision 的回调。
- CompositeEvaluator 支持已确认的聚合优先级和顺序式执行。
- 实现耗尽、停滞和 Evaluator 异常转人工/失败策略。

已经做：

- 已新增 Rule、AI、Human、External、Composite 五类 Evaluator 的定义、局部 Registry
  和统一 `EvaluationDispatch`。
- AI 已使用单一结构化 Tool、允许自动 `ACCEPT`、保存来源和累计协议修复用量；Composite
  已使用稳定 component evaluation ID、部分结果游标和 `FAIL` 短路。
- Human Review 已迁移为 Evaluator 交互；旧物理回退模型已从核心代码删除。
- `WorkflowTaskService` 已提供 Pending External 请求读取与带围栏回调提交；相同回调幂等、
  旧 Candidate 和错误 Composite component 会被拒绝，仍未增加未经设计的 HTTP endpoint。
- `LoopExecution.exhaustion_reason` 已持久化；预算耗尽转人工后允许接受或拒绝最后 Candidate，
  明确拒绝 `REVISE` 绕过上限。
- Catalog 已强制所有非 Human 主 Evaluator 配置 Human 类型的
  `escalation_evaluator`，避免运行到动态 `NEEDS_HUMAN` 时才发现没有人工入口。
- Composite 在 Human/External 等待前保存已完成前缀和游标，使用稳定 component
  evaluation ID；子项 `FAIL` 立即短路，协议失败前的已完成结果仍先计量。
- External 回调会核对 `evaluation_id`、Evaluator、Candidate revision、Candidate hash
  和 Composite 当前子项；完全相同的已提交结果幂等返回，旧结果或不同结果明确拒绝。
- 评价 lease、心跳、过期恢复和 fenced commit 已与普通 Handler lease 分开，Evaluator
  不会借用 Producer 的 execution ID。

还要做：

- 无。

### 步骤 8：迁移现有业务 Workflow 和集成接口

状态：**已完成**

要做：

- 删除现有 Handler 返回的 `ReviewRequest`。
- 把人工 prompt/risk 生成迁移到对应 HumanEvaluator。
- 把单 Node Review 改为 Node Convergence。
- 把保额分配与保费试算等多 Node 循环提取为有正式结果的 Subworkflow。
- 为配置 Workflow Convergence 的定义增加唯一 `result_step_id` 与 `result_model`。
- 更新 DeerFlow 交互投影、服务入口和状态说明。
- 删除全部旧 Review 回退调用点，不保留旧分支。

已经做：

- Tutorial、保险 Coverage Review 和 Plan Recommendation 已切换
  `SkillCandidate` / `SkillNeedsInput`；DeerFlow Review 字段已切换到
  `candidate_revision` / `instructions`。
- Plan Recommendation 已完成 V8 主 Workflow 与“保额分配→保费试算”子 Workflow：
  三份上游快照使用强类型输入，唯一结果为 `CoveragePricingResult`，主流程只保留一个
  Subworkflow Node，下游从正式 child 结果读取保额和保费。
- 主/子 Workflow 已使用两份局部 `TaskRegistration` 同时装配；保险服务改用复数注册
  Builder，公开导出已同步，未注册 V7 入口。
- Tutorial、Coverage Review 和 Plan Recommendation 的 Handler 正常返回已经全部改为
  `SkillNeedsInput` / `SkillCandidate`；DeerFlow Review 使用
  `candidate_revision` / `instructions` / `reject`。
- Plan Recommendation 主 Workflow、价格子 Workflow、相关 Skill 和 Prompt 已统一使用
  V8；服务层同时注册两份局部 `TaskRegistration`，没有保留 V7 注册或单注册兼容包装。
- 价格子 Workflow 输入只包含档案归档、预算和已有保障三份强类型快照；终点聚合为
  `CoveragePricingResult`。主 Workflow 的理赔与最终报告只读取该正式结果中的保额和保费。
- 档案、保额和保费 HumanEvaluator 的 Prompt Builder 已迁移并保留原有详细展示内容；
  保费审核仍逐项列出产品、被保险人、责任、保额、保费和期限。
- DeerFlow Tool 的公开 Review 负载、说明、冲突恢复提示和档案修改保护均已切换到新字段；
  Handler 不再生成 `ReviewRequest`，也不存在物理回退目标。

还要做：

- 无。

### 步骤 9：更新架构文档、注释并完成交接

状态：**已完成**

要做：

- 更新 workflows `README.md`、`TECHNICAL_GUIDE.md`、
  `WORKFLOW_ENGINE_METHOD_GUIDE.md` 和相关业务文档。
- 更新仓库架构说明中已经失效的 ReviewPolicy 描述。
- 检查新增/修改代码的中文注释是否说明职责、目的、配合方式和缺失后果。
- 进行纯人工代码审阅和差异检查；按用户要求不运行测试。
- 更新本文档为最终交接状态，列出完成内容、未完成内容和未验证风险。

已经做：

- 已更新根 `README.md`、`AGENTS.md`、`business/README.md`、保险 README，以及 Workflow
  的 `README.md`、`TECHNICAL_GUIDE.md` 和 `WORKFLOW_ENGINE_METHOD_GUIDE.md`。
- 文档已经说明 Node/Workflow 两种 Loop、Supervisor/Run、五类 Evaluator、先评价后确认、
  Input continuation、根/局部预算、SideEffectLevel、External 回调和数据库断代要求。
- 已补充核心模型、Evaluator、Engine、Repository、SQL 持久化、effect ledger、保险 V8
  业务模块及服务装配的中文注释，重点说明职责、配合关系和缺失后的后果。
- 已用源码搜索确认生产 Python 中没有旧 `ReviewPolicy`、`revise_to_step_id`、
  `WorkflowRevisionRecord`、旧 Review 字段或直接实例化旧 `SkillExecutionResult` 的路径；
  文档中的少量旧词只用于解释“已经删除什么”。
- 已确认任务范围内没有测试文件差异，并完成 `git diff HEAD --check` 空白/冲突标记检查。
- 按用户要求没有执行测试、导入、compile 或运行时装配；最终结论只能表述为“静态收口
  完成”，不能表述为“运行验证通过”。

还要做：

- 无。后续只剩本文“已知但未擅自扩展的边界”中列出的可选增强项。

## 七、实际影响文件

以下是本次最终改动范围；接手者应把它作为差异审阅清单，不要只检查 `engine.py`：

- `business/src/business_platform/workflows/models.py`
- `business/src/business_platform/workflows/evaluation.py`
- `business/src/business_platform/workflows/pipeline.py`
- `business/src/business_platform/workflows/catalog.py`
- `business/src/business_platform/workflows/engine.py`
- `business/src/business_platform/workflows/control.py`
- `business/src/business_platform/workflows/orchestration.py`
- `business/src/business_platform/workflows/execution.py`
- `business/src/business_platform/workflows/repository.py`
- `business/src/business_platform/workflows/persistence.py`
- `business/src/business_platform/workflows/service.py`
- `business/src/business_platform/workflows/agent.py`
- `business/src/business_platform/workflows/execution.py`
- `business/src/business_platform/workflows/registry.py`
- `business/src/business_platform/workflows/effects.py`
- `business/src/business_platform/workflows/errors.py`
- `business/src/business_platform/workflows/__init__.py`
- `business/src/business_platform/integrations/deerflow/tools.py`
- `business/src/business_platform/persistence/migrations/versions/0002_workflow_task_tree.py`
- `business/src/business_platform/persistence/migrations/versions/0005_workflow_external_effects.py`
- `business/src/business_platform/persistence/models/__init__.py`
- `business/src/business_platform/verticals/tutorial/workflow.py`
- `business/src/business_platform/verticals/insurance/coverage_review/workflow.py`
- `business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py`
- `business/src/business_platform/verticals/insurance/plan_recommendation/__init__.py`
- `business/src/business_platform/verticals/insurance/service.py`
- `README.md`、`AGENTS.md`、`business/README.md`
- `business/src/business_platform/workflows/README.md`
- `business/src/business_platform/workflows/TECHNICAL_GUIDE.md`
- `business/src/business_platform/workflows/WORKFLOW_ENGINE_METHOD_GUIDE.md`
- `business/src/business_platform/verticals/insurance/README.md`
- 本工作进度与交接文档

用户明确禁止修改测试代码，因此现有测试若仍引用旧 breaking API，本次也没有编辑；最终
测试文件差异为空。

## 八、已知风险

前四项属于当前实现的明确边界，不是遗漏了一半的既定功能。若产品要改变这些语义，必须
先确认新的公共契约或持久化方案：

1. **并发 External 重复回调的 usage 可能保守多记。** 两个完全相同的回调若同时越过
   读取围栏，可能分别先把 usage 加到根预算，随后只有一个本地任务结果通过 CAS。最终
   Candidate 仍然幂等，但根 usage 可能偏大。要做到严格只记一次，需要新增持久化 usage
   charge ID/ledger，并调整 Repository 事务契约；本次没有擅自增加该设计。
2. **根任务本身失去 fenced commit 时的 usage 需要独立 ledger 才能严格保留。** child 和
   `WORKFLOW_RUN` 会先独立保存根 usage，根任务直接执行时则让 usage 与当前 lease 结果
   同一次提交。若提交前失租，不能再用普通 save 覆盖权威状态；严格保存这部分消耗同样
   需要按调用 ID 去重的 usage ledger。
3. **`ExternalEvaluationRequest.expires_at` 目前只保存信息，不会自动触发超时状态迁移。**
   Engine 会一直等待受围栏保护的外部结果。自动过期后应失败、转人工还是接受最后版本
   尚未确认，因此本次没有猜测。
4. **Evaluator 异常转人工时不另存一份独立错误事件模型。** 最终 Loop 状态、人工结果和
   已知 usage 会持久化，但如果需要把错误、Composite 部分结果和人工裁决同时作为独立
   结构化记录长期查询，需要先设计新的审计字段或事件表。
5. 允许 `WRITE` 或 `IRREVERSIBLE` 仍是 Workflow 作者的显式人工决定。框架只校验静态
   `SideEffectLevel` 上限和 iteration 幂等身份，不会让外部操作自动可撤销或安全重放。
6. 数据库采用断代基线。已经执行过旧 migration 的业务数据库不能原地升级，使用新代码
   前必须清空并按当前 Alembic 链重建；没有旧列回填、旧 payload 转换或数据恢复工具。
7. 用户禁止运行测试，因此最终只能报告“完成静态收口，未做运行验证”。现有测试代码
   可能仍引用已经删除的旧 API，本次按要求没有修改，也没有运行来确认其失败清单。

## 九、任务中断后的接手方法

1. 阅读“当前状态速览”“实施步骤与状态”“已知风险”和“中断恢复审计”。当前没有进行中
   步骤；如果后续重新打开工作，应先确认目标属于本次缺陷修复还是新的公共设计。
2. 执行 `git status --short`，区分本任务文件和用户已有改动；不要使用
   `git reset --hard`、`git checkout --` 等方式清理工作树。
3. 执行 `git diff HEAD --check` 做空白与冲突标记检查，再使用 `git diff HEAD -- <file>`
   阅读完整差异。当前有新增文件曾进入暂存区，只看不带 `HEAD` 的 `git diff` 可能漏掉
   staged 部分。
4. 使用 `rg` 搜索旧符号，重点包括：

   ```text
   ReviewPolicy
   revise_to_step_id
   RevisionFeedback
   WorkflowRevisionRecord
   review_policy
   reviewed_revision
   revision_instructions
   max_revisions
   ```

   `review_request` 本身不应作为旧符号删除：它现在是 HumanEvaluator 的合法 dispatch
   字段。`SkillExecutionResult` 也保留为返回联合类型的基类，但业务 Handler 只能实例化
   `SkillNeedsInput` 或 `SkillCandidate`。
5. 使用 `git diff HEAD --name-only -- '*test*' 'tests/**' '*/tests/**'` 确认测试文件仍无差异；
   不运行测试、导入、compile 或测试 Make target。
6. 如果发现会改变公开契约、持久化结构、状态语义或执行边界的新选择，先更新本文档的
   未决事项并询问用户；纯粹让代码符合本文已经确认语义的确定性修复可以直接完成，但要
   在本文补充修复原因。
7. 每完成一个后续步骤，立即更新本文档，不要等到任务最后一次性补写。

## 十、当前改动和下一步

当前已确认范围内没有待写代码。完整文件清单见“七、实际影响文件”，完成内容见步骤 4
至步骤 9。工作树尚未由本任务提交；接手者不得把已有 staged/unstaged 差异误当成可清理
垃圾，也不要回滚用户或其它工作留下的改动。

如果继续开发，建议按以下顺序：

1. 先由用户确认是否需要 usage ledger 或 External 自动过期策略；
2. 在本文新增一个步骤，写清公共契约、持久化变化和验收边界；
3. 再修改代码和对应架构文档；
4. 继续遵守本任务“不得修改/运行测试”的限制，除非用户之后明确撤销该限制。

## 十一、已经确认并实施的实现选择

下面保留的是只读审查后曾向用户确认的选择及其理由，便于接手者理解代码为什么采用当前
形状。用户已经逐项或汇总确认，并已按这些方案实施；它们不再是当前待答问题。后续若要
改变其中任一项，应作为新的 breaking 设计重新确认，不能把历史“推荐”字样理解成尚未
落盘。

### 11.1 WorkflowSupervisor 和 Workflow Run 的持久化身份

推荐：新增 `TaskExecutionKind.DIRECT`、`TaskExecutionKind.CONVERGENCE_SUPERVISOR` 和
`TaskExecutionKind.WORKFLOW_RUN`。

- 配置 Workflow Convergence 时，对外公开的任务 ID 对应一个独立
  `CONVERGENCE_SUPERVISOR TaskInstance`；它不直接执行 DAG。
- 每轮使用独立 `WORKFLOW_RUN TaskInstance` 执行原 DAG，并通过
  `supervisor_task_id + workflow_iteration` 关联 Supervisor。
- Workflow Run 不伪装成普通 Subworkflow，不填写虚假的 `parent_step_id`，也不增加
  `depth`；`depth` 继续只表示业务 Subworkflow 深度。
- 普通任务列表默认隐藏内部 Workflow Run；任务树待答交互仍会包含当前活动 Run，保证
  用户可以回答 Run 内的 `InputRequest` 或 `ConfirmationRequest`。
- 没有 Workflow Convergence 的 Workflow 仍用 `DIRECT TaskInstance` 直接执行 DAG。

不采用该方案而让同一个 `TaskInstance` 同时保存 Supervisor 和当前 Run，会重新出现
清空 `steps`、覆盖旧轮次和 Run 递归创建 Supervisor 的问题。

### 11.2 数据库升级边界

状态：**用户已确认采用本节修正后的断代方案**。

只读核对后修正推荐方案：不新增一份用于把旧数据库原地升级到新结构的增量 migration；
直接修改全新数据库会执行的现有 Alembic 基线迁移，让它一次创建任务角色、
Supervisor/Run 关系、iteration 物化列和新唯一索引。

本项目的 `bootstrap_business_schema()` 固定执行 `alembic upgrade head`，没有使用 ORM
`create_all()` 自动建表。因此即使旧数据库已经清空，也仍然必须在 Alembic 基线中保留
建表 DDL；区别只是：

- 不增加兼容旧 schema 的 `0006` 之类增量迁移；
- 不写旧列回填、旧 payload 转换或 Review 数据迁移；
- 直接更新现有基线修订，使空数据库创建出来就是新结构；
- 已经执行过旧迁移的数据库不支持原地升级，使用新代码前必须清空并重新建库。

这更符合“不做任何代码前后版本兼容”的要求。若连基线 DDL 也没有，空数据库不会自动
出现工作流表、列和索引，新代码不能运行。

### 11.3 Workflow 正式结果的保存形状

推荐：为 `TaskInstance` 新增独立 `result_data`。

- Workflow Run 的 `output_data` 继续保存全部内部步骤输出。
- Supervisor 的 `result_data` 只保存经过 `result_model` 校验并被接受的正式结果。
- 父 `SUBWORKFLOW WorkflowStep` 接收 child 的 `result_data`，不再复制整张内部
  `output_data`。
- `result_step_id/result_model` 第一版只允许和 `TaskDefinition.convergence` 同时配置；
  结果 Node 必须是终点且不能 `allow_skip=True`，但可以是 Skill、Router 或 Subworkflow，
  最终以 `result_model` 校验为准。

另一种做法是让 Supervisor 的 `output_data` 只保留 `{result_step_id: result}`，改动较少，
但会继续混淆“内部步骤输出”和“Workflow 正式结果”。

### 11.4 Evaluator 注册与人工升级路径

状态：**用户已确认采用本节推荐方案，并保留字段名 `escalation_evaluator`**。

推荐：让 `EvaluatorRef` 只保存 `name + version`，另建启动期
`EvaluatorDefinition/Binding`。

- Rule、AI、Human、External、Composite 都通过 Workflow 自己的 Evaluator Registry
  注册，不允许借用其它 Workflow 的同名实现。
- AI 的 `model_name`、`system_prompt`、`prompt_version` 和结构化结果契约放在
  `EvaluatorDefinition`，不重复塞进每个 `ConvergencePolicy`。
- `ConvergencePolicy` 除主 `evaluator` 外，增加可选 `escalation_evaluator`；当
  `on_exhausted`、`on_evaluator_error` 或主 Evaluator 返回 `NEEDS_HUMAN` 时，用它生成
  `ReviewRequest`。需要转人工的策略必须配置一个 Human 类型的
  `escalation_evaluator`。
- `EvaluationIssue` 第一版固定为 `code`、`message`、`path`、`severity`、`suggestion`，
  其中 `code/message` 必填，其它字段可选。

### 11.5 Human Review 的 breaking 字段和耗尽后拒绝

推荐：不保留旧字段名，改为：

```json
{
  "decision": "revise",
  "candidate_revision": 1,
  "instructions": "具体修改意见"
}
```

- `ReviewRequest.reviewed_revision` 改为 `candidate_revision`。
- `ReviewResponse.reviewed_revision` 改为 `candidate_revision`。
- `ReviewResponse.revision_instructions` 改为 `instructions`。
- `ReviewDecision` 增加 `REJECT`。在预算耗尽后，人工只能 `ACCEPT` 或 `REJECT`；
  `REVISE` 会被拒绝，不会创建超预算的新一轮。
- 保险旧策略 `max_revisions=16` 表示“首次 Candidate 加最多 16 次修改”，迁移为
  `max_iterations=17`，保持实际最多 Candidate 数不变。

### 11.6 Router Node 和 fan_out 的循环语义

推荐：Router 第一次 iteration 完成筛选/人工选择后固定 `RouterDecision`；后续
`ITERATE` 只重新执行已选目标，并把反馈传给该目标，不重复询问用户选哪个分支。若业务
需要重新选择分支，应把选择放在 Loop 外，或把整个过程提取为 Subworkflow。

`fan_out()` 第一版只增加一份共享 `convergence` 参数，应用到本次展开的全部 Node；如需
每项不同策略，使用显式 `node(...)`/`parallel(...)` 声明，避免再增加一个按 item 返回
Policy 的动态 API。

### 11.7 对外状态

推荐：除 `LoopStatus` 的细状态外，在 `TaskStatus` 和 `StepStatus` 增加：

- `EVALUATING`：Rule/AI/Composite Evaluator 已被认领，正在运行；
- `WAITING_EXTERNAL_EVALUATION`：External Evaluator 请求已持久化，等待外部结果。

人工等待继续使用 `WAITING_REVIEW`，Input 和 Confirmation 保持现有状态。这样 API 不用
读取内部 `LoopExecution` 才能知道当前为什么没有继续推进，Workflow Supervisor 没有
普通 Step 时也能准确表达状态。

### 11.8 ExternalEvaluator 的第一版接入面

推荐：第一版完整实现 Engine 和 `WorkflowTaskService` 的异步提交接口、Pending 请求读取、
幂等提交和过期结果拒绝，使用 `evaluation_id + candidate_revision` 作为围栏；先不增加
DeerFlow HTTP endpoint。

原因是当前没有外部评价方的认证方式、签名协议和网络入口要求。核心回调能力已经可由
宿主代码调用；等有实际外部系统时，再单独设计受认证保护的 HTTP Adapter。未经确认直接
开放 endpoint 会自行假定安全边界。

### 11.9 根任务总预算和 token/cost 计量

状态：**用户已确认采用本节推荐方案**。

推荐：在 `TaskDefinition` 增加独立 `loop_budget`，即使根 Workflow 本身没有 Workflow
Convergence、只有 Node Convergence，也能限制整棵嵌套 Loop。

- 默认 `max_total_iterations=64`；每个 `ConvergencePolicy.max_iterations` 仍是更小的
  局部上限。
- 总 elapsed、token、cost 默认不限制；一旦配置就与各 Policy 的局部上限同时生效，
  谁先耗尽用谁。
- 新增标准 `ExecutionUsage`，模型 token 为非负整数，cost 用 `Decimal`，币种默认 USD。
- 框架自动统计自己管理的 `WorkflowAgent` 和 AI Evaluator；Rule/Human 记 0；External
  可以在回调中报告 usage；Handler 内部自行调用而框架看不到的模型，必须由 Handler
  显式报告，否则不猜测用量。
- 配置 token/cost 上限后，参与计量的 AI 路径若没有返回 usage，按执行契约错误处理，
  不能把未知消耗当成 0。

`64` 是安全默认值，但它是新增的产品参数，必须由用户确认后才能写入公开模型。

### 11.10 Node iteration 的幂等键

推荐：把 `iteration_number` 加进步骤幂等键和外部 effect 唯一键：

```text
task_id + step_id + iteration_number
task_id + step_id + iteration_number + effect_name
```

同一 iteration 的技术重投仍使用稳定键；不同质量 iteration 使用新键。这样作者明确把
`max_side_effect_level` 放宽到 `WRITE/IRREVERSIBLE` 后，新一轮不会被 effect ledger 或
外部服务错误当成第一轮重复请求。框架仍不自动补偿或回滚。

### 11.11 Skill Handler 的返回联合类型

推荐：删除多个可空字段组成的优先级协议，第一版只保留两个正常返回分支：

- `SkillNeedsInput(requests=...)`
- `SkillCandidate(output=..., post_accept_confirmation_request=...)`

Handler 失败继续通过抛异常表达，不新增 `SkillFailure`；Human Review 完全由 Evaluator
产生。这样 Input 仍会重新进入当前 iteration，Confirmation 只会在 Candidate 已接受后
出现。

## 十二、实施中发现的新边界

### 12.1 CompositeEvaluator 是否允许直接嵌套 CompositeEvaluator

状态：**用户已确认采用推荐方案**。

实施 Evaluator 恢复协议时发现，单层 `CompositeEvaluator` 只需保存一个
`evaluator_cursor`；如果它可以直接包含另一个 `CompositeEvaluator`，Human/External
等待后的恢复位置就必须从整数改成多层路径，并保存每一层的部分评价结果。

推荐第一版在 Catalog 禁止 `CompositeEvaluator → CompositeEvaluator`，需要分组时把
子 Evaluator 展平。展平后仍然可以混合 Rule、AI、Human 和 External，固定聚合优先级也
不变。Catalog/Registry 将在启动装配期明确拒绝直接嵌套，不为多层等待游标保留兼容
分支。

### 12.2 普通 Subworkflow 与循环 Subworkflow 的数据库唯一性

状态：**用户已确认采用推荐方案**。

`parent_iteration` 对普通非循环 Subworkflow 为 `NULL`，对 Node Convergence 每轮创建的
child 则是从 1 开始的轮次。SQLite 和 PostgreSQL 的普通 UNIQUE 都允许出现多个包含
`NULL` 的组合，因此不能把 `parent_iteration` 简单追加到旧唯一索引中。

本次采用两个条件唯一索引：

- `parent_iteration IS NULL`：按普通的父任务、父步骤关系保证唯一；
- `parent_iteration IS NOT NULL`：在父任务、父步骤之外再按 iteration 保证每轮唯一。

这样普通 Subworkflow 仍然只能有一个直接 child，循环 Subworkflow 可以每轮保留一个
不同 child，且不会因为 `NULL` 的数据库语义产生重复记录。

### 12.3 AI 协议失败用量与 Composite FAIL 短路

状态：**用户已确认采用推荐方案**。

- AI Evaluator 多次修复 Tool 协议后仍失败时，异常必须携带已经产生的累计
  `ExecutionUsage`。Engine 即使随后按策略转人工或失败，也要先把真实消耗计入预算。
- Composite 任一子 Evaluator 返回 `FAIL` 后立即停止后续子项。`FAIL` 已经是固定聚合
  优先级中的最高结论，继续调用 AI、External 或 Human 只会增加费用或无意义等待；
  短路前已经完成的子结果仍完整保留。

### 12.4 Workflow Confirmation 与 Composite 子评价身份

状态：**用户已确认采用推荐方案**。

- Workflow Candidate 被接受后的 `ConfirmationRequest` 属于 Supervisor，不伪造
  `result_step_id` 对应的 `StepExecution`。其 `WorkflowInteraction.step_id=None`，使用
  `loop_id + candidate_revision` 生成稳定交互 ID；Node Confirmation 仍使用真实
  `step_id`。
- Composite 每个子 Evaluator 使用由根 `evaluation_id` 和子项序号稳定派生的
  component evaluation ID。Human/External 回答按 component ID 进行围栏校验，最终
  Composite `EvaluationOutcome` 仍保存根 evaluation ID。

### 12.5 普通 Step usage 与耗尽后人工裁决标记

状态：**用户已确认采用推荐方案**。

实施预算汇总时发现，未配置 Node Convergence 的普通 Step 也可能通过
`SkillCandidate.usage` 报告 Handler 内部模型用量。若它位于 `WORKFLOW_RUN` 中，只在
内存累加会在恢复或 CAS 冲突后丢失。推荐给 `StepExecution` 增加
`usage: ExecutionUsage`，与结果一起持久化，再由 Supervisor 确定性汇总。

另一个缺口是预算耗尽后转人工：对外仍应是 `WAITING_REVIEW`，但人工只能接受或拒绝，
不能再要求创建下一轮。推荐给 `LoopExecution` 增加
`exhaustion_reason: str | None`；非空表示 Loop 已耗尽，Engine 拒绝 `REVISE`，最终结束
后仍保留原因用于审计。

### 12.6 保险方案子 Workflow 的正式契约和断代版本

状态：**用户已汇总确认采用推荐方案**。

“保额分配 → 保费试算”提取为一个配置 Workflow Convergence 的子 Workflow，并采用
以下固定契约：

- 输入只取主 Workflow 中 `archive-profile`、`confirm-premium-budget` 和
  `confirm-existing-coverage` 三个上游步骤的输出，不读取主 Workflow 的整张
  `output_data`；
- 唯一正式结果模型为 `CoveragePricingResult`，其中明确包含
  `allocation_table` 与 `premium_calculation`；
- 主 Workflow 用一个 `SUBWORKFLOW WorkflowStep` 替代原来的保额分配、保额审核、
  保费试算和保费审核节点；下游步骤只读取 `CoveragePricingResult` 的两个字段；
- 子 Workflow Evaluator 返回 `ITERATE` 时，Supervisor 创建全新的完整
  `WORKFLOW_RUN`，不清空或覆盖上一轮节点状态；
- 因为本次同时改变了 Workflow 拓扑、Skill 返回协议和持久化语义，主 Workflow、相关
  Skill 与新增子 Workflow 统一使用 V8 标识，不注册 V7 兼容入口。

保险迁移已经完成正式结果聚合、主 Workflow 拓扑替换、双定义注册、V8 公开导出和服务
装配；没有保留 V7 入口。

### 12.7 Input 等待期间的中间状态

状态：**用户已汇总确认采用推荐方案**。

保险档案归档遇到并发版本冲突时，Handler 已经算出了合并候选、合并基准和版本信息，
但还需要用户补充选择。如果 `SkillNeedsInput` 只能返回问题列表，这些尚未成为正式结果
的中间状态会在等待时丢失；用户回答后只能从头重新计算，也无法稳定表达“上一轮已经
补充 a，这一轮只补 b”。

推荐给 `SkillNeedsInput` 增加
`continuation_state: dict[str, Any] = Field(default_factory=dict)`。Engine 在进入
`WAITING_INPUT` 时把它写入当前 `StepExecution.output`，但绝不写入正式
`TaskInstance.output_data`；用户回答后，Handler 在同一个 iteration 中读取并继续。
该字段只保存续跑所需的可序列化业务状态，不增加 iteration，也不回滚已经发生的外部
操作。

### 12.8 后续未明确选择的处理方式

状态：**已被 2026-08-09 的最新要求替代**。

2026-08-06 曾授权后续未明确细节按推荐方案直接实施；2026-08-09 用户在恢复任务时重新
明确要求先确认。接手者必须以最新要求为准：发现会改变公开契约、持久化结构、状态语义
或执行边界的新选择时，先记录并询问用户；纯粹修复已经确认语义的明显断口不需要重复
确认。

## 十三、2026-08-09 中断恢复审计

### 13.1 恢复时看到的中断现场

- `models.py` 已包含 Convergence、Evaluator、Loop、usage、Supervisor/Run、
  `SkillNeedsInput.continuation_state`、`StepExecution.usage` 和
  `LoopExecution.exhaustion_reason`。
- `evaluation.py`、`registry.py`、`catalog.py` 已包含五类 Evaluator 的统一协议和装配。
- `engine.py` 已包含 Node Loop、Workflow Supervisor、评价 lease、外部等待、耗尽归约、
  根 usage 计量和 Input continuation 主路径。
- Repository、SQL 持久化、Alembic 基线和 effect ledger 已有 iteration、Run 与评价围栏
  相关改动。
- 保险 Plan Recommendation 已迁移大量 V8 模型和 Handler，但恢复当时的底部 DAG 与注册
  曾处于中间状态，不能仅凭新增模型判断已经可装配。

### 13.2 已逐项解决的中断断口

1. `coverage_review/workflow.py`、Tutorial 和 Plan Recommendation 的业务 Handler 已全部
   改为返回 `SkillNeedsInput` 或 `SkillCandidate`；生产代码没有直接实例化基类。
2. parent/root/depth/execution kind/Supervisor/iteration/feedback 等创建期身份已在内存与
   SQL Repository 的 save、save_many、attach、execution commit、evaluation commit 等
   写路径冻结；Supervisor 当前 `IterationRecord.child_task_id` 也与 Run ID 双向核对。
3. effect ledger 的逻辑身份已包含 `iteration_number`；同一身份复用时会核对
   `request_fingerprint`、`side_effect` 和补偿计划，不再静默复用不同意图。
4. `WorkflowTaskService` 与 `WorkflowTaskOperations` 已提供 Pending External 请求读取和
   结构化回调门面；核心没有擅自开放缺少认证设计的 HTTP endpoint。
5. 保险 V8 的价格子 Workflow、唯一 `CoveragePricingResult`、主 Workflow Subworkflow
   Node、两份局部注册、服务装配和公开导出已经一起闭合。
6. Workflow README、技术指南、Engine 方法指南、保险 README、根/业务 README 和
   `AGENTS.md` 已按最终代码更新。
7. `_LoopBudgetExhausted` 已在 Node 和 Workflow 入口归约到
   `FAIL / NEEDS_HUMAN / ACCEPT_LAST`；`LoopExecution.exhaustion_reason` 会阻止人工
   `REVISE` 绕过上限。
8. Producer、Evaluator、协议修复和 External 回调的已知 usage 已接入局部/根预算；
   `StepExecution.usage` 支持 Run 恢复后的确定性汇总。
9. Input continuation、Node/外层 Workflow feedback 优先级、Workflow 先评价后确认、
   Router 轮内冻结和 child 正式结果投影均已做源码交叉核对。

### 13.3 验证边界

本次仍然不得新增、修改或运行测试。最终只执行了源码阅读、符号搜索、测试文件差异检查
和 `git diff HEAD --check`；没有运行导入、compile、Alembic、应用启动或任何测试命令。
因此本次交付是“代码与文档静态收口完成”，不是“运行验证通过”。运行层面的剩余不确定性
以及需要新设计才能处理的并发边界见“八、已知风险”。

## 十四、2026-08-10 下一轮 Producer 反馈传递开关

### 14.1 本次目的和已经确认的语义

状态：**已完成**

要做：

- 允许 Workflow 作者通过 Python 定义参数决定，Evaluator 返回 `ITERATE` 后，上一轮没有
  被接受的原因和改进意见是否提供给下一轮 Producer。
- 保证关闭传递不等于删除审计数据，也不影响停滞判断、人工审核或 Evaluator 恢复。
- 分清 Node Loop 和 Workflow Loop：每一层只控制自己产生的反馈，不能误删另一层明确
  允许传递的反馈。

已经确认并采用：

- 在 `ConvergencePolicy` 增加
  `pass_feedback_to_producer: bool = True`。默认值为 `True`，表示下一轮继续收到完整反馈。
- `IterationFeedback` 无论开关值如何都写入 `IterationRecord.feedback` 和
  `LoopExecution.latest_feedback`，供审计、无进展判断和后续 Evaluator 使用。
- 开关只控制 Producer 投影。这里的 Producer 包括普通 Skill Handler、`WorkflowAgent`、
  Router Agent 和 Subworkflow handoff Agent；Evaluator 不受该开关影响。
- Node Loop 关闭时，只屏蔽该 Node Loop 自己产生的反馈。如果外层 Workflow Loop 明确
  开启传递，当前 Node 仍可收到外层 `workflow_feedback`。
- Workflow Loop 关闭时，新 `WORKFLOW_RUN` 不携带 `workflow_feedback`；Supervisor 自己的
  `LoopExecution.latest_feedback` 仍完整保留。
- 本字段位于 JSON 任务快照使用的定义模型中，不增加数据库列，也不修改 Alembic 基线。
  本次仍然不提供旧任务或旧数据库兼容处理。

还要做：

- 无。上述语义已经由用户授权按推荐方案实施。

### 14.2 实现模型字段和 Node/Workflow 投影

状态：**已完成**

要做：

- 在 `ConvergencePolicy` 增加带详细中文说明的开关字段。
- 在 Node Producer 上下文中根据当前 `WorkflowStep.convergence` 决定是否注入局部反馈。
- 在 Router/Subworkflow Agent 使用同一优先级，不让结构节点绕过开关。
- 在 `WorkflowSupervisor` 创建新 `WORKFLOW_RUN` 时，根据
  `TaskDefinition.convergence` 决定是否注入外层反馈。

已经做：

- 已搜索 `iteration_feedback`、`workflow_feedback` 和 `latest_feedback` 的全部生产代码
  调用点，确认 Evaluator 上下文与 Producer 上下文必须分开处理。
- `ConvergencePolicy` 已增加 `pass_feedback_to_producer: bool = True`，字段注释明确说明
  默认行为、关闭范围以及持久化数据不受影响。
- Engine 已用 `_producer_iteration_feedback()` 统一选择 Node 局部反馈或已获准的外层
  `workflow_feedback`，普通 Skill Handler 与 WorkflowAgent 使用同一结果。
- Engine 已用 `_producer_task_snapshot()` 处理 Handler 的完整任务只读副本。Node 开关
  关闭时，只从副本删除该 Node 的 `latest_feedback`、历史 `feedback`、评价文字、旧
  Candidate 和对应的已解决 Review 请求，避免 Handler 绕过显式字段读取改进材料；
  Repository 中的权威记录没有被修改。
- `WorkflowSupervisor` 创建新 `WORKFLOW_RUN` 时已按 Workflow 层开关决定是否写入
  `workflow_feedback`。关闭后 Run 看不到原因，Supervisor 的 Loop 审计仍保留。
- Router/Subworkflow Agent 会按稳定 step ID 回到原始 `TaskDefinition` 读取策略，解决
  Router 目标临时 `WorkflowStep` 不携带 `convergence` 的边界。

还要做：

- 无。

### 14.3 更新使用文档和关键中文注释

状态：**已完成**

要做：

- 更新 Workflow README 和技术指南中的 `ConvergencePolicy` 示例与行为说明。
- 说明关闭开关后反馈仍被持久化，且 Node/Workflow 两层开关各自生效。
- 将实际修改文件、完成内容和剩余事项回写到本节。

已经做：

- 已更新 Workflow `README.md`，加入字段示例、默认行为、关闭后的持久化边界以及
  Node/Workflow 两层关系。
- 已更新 `TECHNICAL_GUIDE.md`，说明静态定义、Agent 请求投影、Handler 任务副本裁剪和
  Evaluator 不受影响的运行细节。
- 已更新 `WORKFLOW_ENGINE_METHOD_GUIDE.md`，把反馈开关与 Candidate 循环、预算的职责
  区分开。
- 已同步根 `README.md`、`business/README.md` 和 `AGENTS.md`，避免后续维护者误把关闭
  投影实现成删除持久化反馈。
- 已在 `models.py`、`engine.py` 和 `agent.py` 为字段、选择方法、Handler 快照裁剪、
  Supervisor Run 创建和 Router 临时步骤边界补充详细中文注释。

还要做：

- 无。

### 14.4 非测试静态检查与交付

状态：**已完成**

要做：

- 搜索所有 Producer 反馈入口，确认没有遗漏或把 Evaluator 反馈错误屏蔽。
- 执行 `git diff HEAD --check` 和测试文件差异检查。
- 明确记录没有运行测试、导入、compile、Alembic 或应用启动。

已经做：

- 已搜索生产代码中所有 `SkillExecutionContext` 构造点，确认 Engine 是唯一初始构造入口，
  `WorkflowAgent` 只复制已经过滤的上下文给 Handler。
- 已搜索 `workflow_feedback` 的全部赋值点，确认只有 `TaskInstance.from_definition()` 接收
  参数和 Supervisor 创建 Run 两处；后者已经应用 Workflow Policy 开关。
- 已搜索直接读取 `loop.latest_feedback` 的路径。Producer 只通过两个受控选择方法读取；
  其余直接读取全部属于 Evaluator、Human 升级或耗尽评价上下文，按设计继续保留。
- 已核对 Router/Subworkflow Agent、普通 WorkflowAgent、DISABLED Handler、Router 目标
  Skill Handler 和 Workflow Run 的反馈边界。
- `git diff HEAD --name-only -- '*test*' 'tests/**' '*/tests/**'` 没有输出，确认没有测试文件
  差异。
- `git diff --check` 与 `git diff HEAD --check` 均没有输出，未发现空白错误或冲突标记。
- 按用户要求没有执行测试、导入、compile、Alembic、应用启动或运行时装配。

还要做：

- 无。
