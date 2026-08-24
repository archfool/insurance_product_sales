# 长任务 DAG 中后段失败的业务模块韧性优化分析

> 分析日期：2026-07-28  
> 分析与建议范围：仅限 `business/`，不修改 DeerFlow、LangChain、LangGraph。  
> 文档状态：分析完成；本文在代码核查过程中按阶段持续更新，并保留阶段性结论。

> **当前代码说明（2026-08-12）**：本文记录的是技术重试尚未实现时的历史分析，后文
> 出现的 `SkillDefinition.max_attempts` 已从当前模型删除，旧 `timeout_seconds` 也已拆成
> `agent_timeout_seconds` 与 `handler_timeout_seconds`。删除原因是避免一个没有执行器、
> 退避、副作用和恢复语义的字段让定义作者误以为系统已经会重试。未来若实施本文提出的
> 持久化 RetryPolicy，应作为完整新协议设计，不能通过恢复旧字段直接开启。

> **Subworkflow 更新（2026-08-24）**：本文后文把确定性 handoff Mapper 写成未来建议，
> 当前代码已经按断代方案实现，正式名称为 `SubworkflowHandoffMode.MAPPER`，并与 `LLM`
> 显式互斥。Mapper 由父 Workflow 局部注册、只读取业务快照，结果继续通过 child
> `input_model`；Tutorial 的编辑/归档以及保险定价调用边已经迁移。后文的 `DIRECT`
> 用词和 P1 待办只保留当时分析过程，不代表当前缺口。

## 1. 问题与目标

长任务 DAG 在中后段失败时，最差的体验不是“某次 Tool 调用报错”，而是：

1. 已完成的大量前置工作无法复用；
2. 用户只看到整个任务失败，无法判断是否可恢复；
3. 调用方只能重建新任务，容易重复调用外部系统；
4. 对超时、临时依赖故障、业务校验失败、未知副作用结果采用同一种终止策略。

本分析的目标是在 `business` 自己的工作流模型、执行器、持久化、领域 Handler 和
DeerFlow 适配层内建立“失败可分类、步骤可重试、任务可恢复、副作用不重复、用户可操作”
的能力。

## 2. 分析日志

### 阶段 A：结构与现有保护能力（已完成）

已确认的现状：

- `SkillDefinition` 已声明 `timeout_seconds` 和 `max_attempts`，但注释明确说明自动重试
  由上层执行策略决定。
- `AgentStepExecutor` 已按 Skill 时限使用 `asyncio.timeout()`，并用
  `SkillExecutionTimeoutError` 区分执行器超时。
- `WorkflowEngine` 与 Repository 已有步骤执行 lease、heartbeat、execution fence
  和 CAS revision，说明系统已有抵御重复 worker 提交和进程失联的基础。
- `SkillExecutionContext` 已向 Handler 提供稳定的 `idempotency_key`、
  本次随机 `execution_id` 和 `effect_ledger`。
- `effects.py` 已区分外部 effect 状态，并提供 unknown 与 compensation 流程。
- `TaskStateController.refresh_summary_status()` 当前只要发现任一步骤为
  `StepStatus.FAILED`，就立即把整个任务汇总为 `TaskStatus.FAILED`。
- `TaskStatus.FAILED` 是终态；模型注释明确写明 Engine 不会自动重放或重试，通常需要
  `start()` 新任务。

阶段性判断：

> 当前代码的短板主要不是缺少底层安全原语，而是缺少位于这些原语之上的
> **失败分类、重试决策、失败恢复状态机和面向用户的恢复操作**。因此不应先在每个
> Handler 外面简单套一个通用 retry 装饰器；应先把失败语义和持久化状态补完整。

### 阶段 B：Engine、持久化与 Tool 失败路径（已完成）

#### B.1 一次失败怎样终止长 DAG

`WorkflowEngine._execute_skill_wave()` 使用
`asyncio.gather(..., return_exceptions=True)` 并行执行同波 Skill。这样做有一个优点：
同波中已经成功返回的结果不会因为另一个协程抛错而直接丢失。Engine 会逐个处理结果，
然后用 `commit_execution_outcome()` 在全部 execution lease 仍有效时原子提交整个波次。

但是当前状态机紧接着执行：

1. 异常结果对应的 `StepExecution.status = FAILED`；
2. `state.error = "{ExceptionType}: {message}"`；
3. `TaskStateController.refresh_summary_status()` 看到任意失败步骤，将任务置为 `FAILED`；
4. `WorkflowEngine._fail_and_cancel_descendants()` 取消尚未终态的受管后代；
5. 已成功且声明补偿的 effect 被标为 `CompensationStatus.REQUIRED`。

因此，同波成功结果虽然会写入快照，且更早波次的 `COMPLETED` 输出也仍在
`TaskInstance.output_data` 中，但当前没有入口可以让任务复用这些结果继续跑后续 DAG。
它们目前主要只剩审计价值。

#### B.2 `max_attempts` 是未闭环的声明

代码搜索确认：

- `SkillDefinition.max_attempts` 默认值为 1；
- Engine 在认领 Skill 时无条件执行 `state.attempts += 1`；
- Engine 没有读取 `skill_definition.max_attempts` 来决定重试或失败；
- tutorial 的 `_skill_binding()` 和 insurance 的 Skill 定义均未显式设置
  `max_attempts`，所以当前全部采用默认值 1；
- `WorkflowAgentDefinition.max_protocol_attempts` 已经真正实现，但它只修复 Handler
  执行前的 LLM Tool 协议错误，不是节点级重试。

这里需要明确区分三个计数：

1. **protocol attempt**：同一次节点执行内，修复 LLM Tool Call 格式；
2. **execution attempt**：真正取得新 execution lease、可能进入 Handler 的一次尝试；
3. **effect/provider attempt**：一次 execution 内对外部服务的具体请求次数。

当前 `StepExecution.attempts` 实际表示第 2 类，但没有对应的 retry policy 和 attempt
历史模型。

#### B.3 异常被压平，无法做可靠策略决策

当前 Engine 对普通 Skill 异常统一写入：

```text
StepExecution.error = "{异常类型}: {异常消息}"
TaskInstance.error = "step {step_id} failed: {异常消息}"
```

日志有 `stage`、`error_type`、`execution_id` 等结构化字段，但持久化任务快照只有字符串。
`WorkflowTaskEventRow` 能保存每次状态快照，却没有稳定的失败类别、retryable 标志、
建议重试时间、外部依赖名或本次 attempt 的独立记录。因此：

- 运行时只能解析错误字符串，或对所有异常使用相同策略；
- API/Tool 无法稳定告诉用户“正在自动重试”“等待到某时再试”“必须人工对账”；
- 修改异常消息可能意外改变策略；
- 统计“临时依赖错误占比”“第几次成功”等指标困难。

#### B.4 现有安全底座值得保留

下列能力不应被新的 retry 实现绕过：

- Skill 执行前先把 `RUNNING`、`execution_id`、稳定 `idempotency_key` 与 lease 落盘；
- heartbeat 用 revision CAS 续租；
- 最终结果只能通过 `commit_execution_outcome()` 的 execution fence 提交；
- 失租 worker 的晚到结果被丢弃；
- 进程失联或执行超时时，遗留 effect intent 被标为 `UNKNOWN`，不会伪装成安全失败；
- effect ID 与 provider 幂等键按 `(task_id, step_id, effect_name)` 稳定生成；
- SQL Repository 每次正常迁移追加任务事件。

正确的方案是在这些围栏内把失败步骤恢复为新的可调度状态，而不是绕过 Engine 直接重调
Handler。

#### B.5 外部副作用当前仍有一个重试契约缺口

effect ledger 已能复用同一逻辑 effect 和稳定 provider 幂等键，但现有 `begin()` 在发现
同名记录时，没有拒绝 `request_fingerprint` 与第一次请求不一致的情况。若失败恢复前
任务输入发生改变，而 Handler 仍使用原 `effect_name`，可能出现“新载荷复用旧幂等键”。

建议把以下约束放在 `business/workflows/effects.py`：

- 已有记录的 `request_fingerprint` 非空且与新值不同：拒绝重试并进入人工处理；
- `UNKNOWN` 只允许先对账，或向明确支持相同幂等键安全查询/重放的 provider 发请求；
- `SUCCEEDED` 必须直接复用已记录结果，不再次产生 provider 调用；
- `IRREVERSIBLE` 不参与无人值守自动重试。

#### B.6 当前用户入口没有失败恢复操作

`WorkflowTaskAction` 只有：

```text
start / status / interactions / respond / focus / focused_interactions /
advance / suspend / resume / cancel
```

其中 `resume` 只接受 `TaskStatus.SUSPENDED`。tutorial 的失败投影会返回错误与失败步骤，
同时明确说明失败任务是终态、是否新建任务由用户决定。也就是说，当前用户即使面对一个
明显的临时 Provider 故障，也没有“重试失败节点并保留此前结果”的操作。

### 阶段 C：领域工作流、Dispatch 与子任务语义（已完成）

#### C.1 现阶段不应笼统归因于“外部 Tool 调用失败”

`business` 中需要区分两层 Tool：

1. DeerFlow Lead Agent 调用 `insurance_coverage_review` /
   `tutorial_guidance_task`，它们是控制业务任务的外层 Tool；
2. `WorkflowAgent` 给当前 LLM 绑定唯一 Tool schema，让模型返回结构化参数，然后
   Engine 才调用本地 Python Handler。

当前 tutorial 与 coverage review 注册的全部 `SkillDefinition.side_effect` 都是
`NONE`，Handler 主要是：

- 把已经过 Pydantic 校验的模型参数保存为输出；
- 执行 Python 确定性计算；
- 生成输入或确认请求。

因此当前中后段失败的主要候选是：

- 模型 Provider 网络错误、429/5xx 或响应超时；
- 原生 Tool Call 协议错误；
- Pydantic/可信快照一致性校验失败；
- 本地 Handler bug；
- worker 失联、lease 过期或数据库 CAS/连接故障；
- 包含 LLM 的 Dispatch 或 subworkflow handoff 的模型调用失败。

未来加入真正的外部写 Skill 后，effect ledger 才会成为自动重试能否放行的关键判据。

#### C.2 包含 LLM 的 Dispatch 与 Subworkflow 控制节点没有完整执行保护

普通 Skill 经过 `AgentStepExecutor`，有并发槽、`timeout_seconds`、execution lease 和
heartbeat。Dispatch 的 `prepare_dispatch()` 与 subworkflow 的 `prepare_subworkflow()`
却直接在 Engine 主循环中调用：

- 不经过 `AgentStepExecutor`；
- 没有独立节点 timeout；
- 没有 execution lease / heartbeat；
- Dispatch 调用不增加 `StepExecution.attempts`；
- `_invoke_control_tool()` 只尝试一次，没有复用普通 Skill 已有的 Tool 协议修复循环。

这意味着一个中后段 Dispatch/child handoff 的模型请求可以长期挂住一次 `advance()`，
而其失败统计、重试预算和普通 Skill 也不一致。

建议把 SKILL、包含 LLM 的 DISPATCH 和 SUBWORKFLOW 的“模型准备阶段”统一到受控节点执行协议中；
至少先抽出共用的：

```text
prepare timeout + protocol repair + attempt + execution_id + failure classification
```

然后再分别进入 Skill Handler、Dispatch resolve 或 child attach。Rule-only Dispatch 没有模型
准备阶段，应保持纯确定性路径。

#### C.3 Subworkflow 混合波次存在需要先修的状态一致性风险

当前一波中如果同时有普通 Skill 和 Subworkflow：

1. Engine 先在内存中把普通 Skill 标为 `RUNNING` 并生成 lease；
2. 再逐个调用 `prepare_subworkflow()`；
3. 所有 child 准备成功后才统一 `attach_children()` 或保存 Skill 的 RUNNING；
4. 任一 child 准备抛错时，直接把任务失败化。

由此可能出现：

- 尚未真正执行、也没有先持久化 RUNNING claim 的普通 Skill，随失败任务快照一起被保存
  为 `RUNNING`；
- 前一个 child 已在内存写入 `child_task_id`，但尚未 `attach_children()`；后一个 child
  准备失败后，任务快照可能留下指向不存在 child 的悬挂 ID；
- catch 块会把所有 `child_task_id is None` 的 subworkflow 步骤标为同一失败，不能精确
  指明是哪一个控制节点失败。

在增加 retry 前应先修复此处，否则重试会把不一致状态放大。推荐：

- 模型准备结果先放在局部不可变集合中，不提前改写持久化状态；
- 每个结构节点都有自己的 execution claim；
- 只有全部待提交对象验证成功后，才原子写入父状态和 child；
- 或把一波拆成可独立提交的同类型波次，并让并行语义由状态机而非一份未提交内存快照
  表达。

#### C.4 child 失败当前无法局部恢复

child 一旦 `FAILED`：

1. child 是终态，不能 `advance` 或 `resume`；
2. 同一次外层推进队列会重新入队 parent；
3. `reconcile_children()` 把父步骤置为 `FAILED`；
4. parent 失败后取消其全部未终态后代。

建议增加“recoverable child failure”语义：

- child 为 `RETRY_WAIT` / `RECOVERY_REQUIRED` 时，父步骤继续保持 `WAITING_CHILD`；
- parent 汇总为 `WAITING_CHILD` 或 `RECOVERY_REQUIRED`，不能先进入终态；
- 用户对实际 child task 执行 retry；child 成功后由既有 parent 回写机制继续；
- 只有 child 被显式放弃、发生不可恢复业务错误或用户取消时，才把父步骤终结为失败。

这能保留当前“交互和恢复都使用实际 child task ID”的良好边界。

#### C.5 当前领域 DAG 可直接减少不必要的模型失败面

**Insurance：**

- `insurance-analyze-*` 六个维度最终调用的是确定性 calculator；
- 当前 V5 已把 `subject_id` 和全部模块移入根 `TaskInstance.memory_context`，LLM 不再
  复制客户档案；`CalculationSkillInput` 只回传 `parameters`，Handler 与可信
  `context.input_data` 比对后，再从 `context.memory_context` 读取档案；
- 六个分析节点目前仍保留 LLM Tool 调用，因此模型调用、Tool 协议与超时失败面仍然
  存在，但客户身份和记忆内容已经不再由模型回传。

建议将六个 analyze 节点改为 `StepAgentMode.DISABLED`，Handler 直接从受检的
`context.input_data` 恢复 `CoverageReviewTaskInput`，再执行 calculator。为直接节点使用
一个禁止额外字段的空 InputModel。这样不改变公式、DAG 或持久化边界，却显著降低长流程
故障率、延迟和成本。

collect 与 report 确实需要自然语言整理，可保留 LLM，并仅对 Provider/协议类临时失败
进行有限重试。

**Tutorial：**

- 已经把 collect、长度统计、写作简报确认改为直接节点，应保持；
- 研究、写作、审阅和最终文章等纯生成节点可对 Provider 临时失败自动重试；
- 用户拒绝 Confirmation 是业务决定，不应自动重试；
- Dispatch 已支持 `selector=RULE | LLM | RULE_AND_LLM`。若 `choose-channel` 的产品语义只需
  Python Rule 和用户最终确认，可配置 `selector=RULE`、`confirmation=ALWAYS`，避免非必要
  模型调用；当前若保留 `RULE_AND_LLM`，则应明确这是需要 LLM 建议的产品选择；
- archive/editorial child 的 handoff 字段已经能从结构化依赖确定取得，后续可支持
  `DIRECT` handoff mapper，由 Python 构造并继续用 child `input_model` 校验，避免为
  “复制已确认文章”再次调用 LLM。

#### C.6 LLM 准备与 Handler 失败目前没有真正做到决定复用

`StepExecution.agent_decision` 的注释称它可供重试写操作复用，但
`execute_step_with_llm()` 是“准备决定 → 调 Handler → 一次性返回”。若 Handler 抛错，
有效的 decision/messages 不会返回 Engine，也不会落盘。

中期建议采用两阶段步骤：

```text
PREPARING（LLM） -> PREPARED（决定与输入已持久化） -> RUNNING（Handler） -> COMPLETED
```

Handler 临时失败时，只要 task input、dependency outputs、Skill 版本和准备输入的
fingerprint 没变，就复用已审计的决定，不重新让模型生成另一组业务参数。这样既降低
成本，也避免同一节点每次重试产生语义漂移。第一版可先只做失败分类与安全重试，不必把
两阶段改造与 P0 修复绑在一起。

### 阶段 D：目标状态机、API 和实施顺序（已完成）

最终设计取向：

1. 先实现“可诊断、可人工安全恢复”，再实现无人值守自动重试；
2. 技术临时失败不立即进入终态；
3. 已完成前置节点默认不重放；
4. 任何自动 retry 都必须同时通过异常分类和副作用安全检查；
5. 包含 LLM 的 Dispatch、Subworkflow 和普通 Skill 使用一致的 attempt/timeout 语义；
6. 不在 HTTP/Tool 请求里长时间 sleep；退避时间持久化到任务状态；
7. 生产恢复以 SQL Repository 为前提，内存模式只用于开发和测试。

## 3. 风险排序

| 优先级 | 风险 | 已确认依据 | 推荐处理 |
|---|---|---|---|
| P0 | 所有步骤失败都终止整个任务 | `refresh_summary_status()` 无 recoverable 状态 | 增加 `RECOVERY_REQUIRED/RETRY_WAIT` |
| P0 | `max_attempts` 只有声明、没有策略闭环 | Engine 从不读取该字段 | 设计持久化 retry policy |
| P0 | 失败原因只保存为字符串 | Engine 异常归约逻辑 | 增加结构化 FailureRecord |
| P0 | Subworkflow 混合波次可能保存不一致状态 | child 准备前提前改写 Skill/child state | 先修原子提交边界 |
| P0 | 活跃旧版本任务跨发布无法恢复 | 当前 Catalog 只注册最新版定义 | 保留活跃版本并做启动审计 |
| P0 | 新建任务重跑可能重复外部副作用 | effect 可 UNKNOWN，fingerprint 未强校验 | retry 前做 ledger 安全判定 |
| P1 | child 失败把父任务和后代一起终止 | Orchestrator 立即失败级联 | recoverable child 保持等待 |
| P1 | 用户没有 retry/resume-from-failure 操作 | service 与 Tool Action 均无 retry | 增加 CAS retry action |

## 4. 设计约束

后续建议必须遵守：

1. 只修改 `business/`；
2. 不依赖修改 LangGraph checkpoint 或 DeerFlow 核心；
3. 继续以 `TaskInstance` + Repository 作为业务 DAG 的恢复真相；
4. 不自动重试不可逆或结果未知的外部写操作；
5. 不让失败恢复绕过 owner、task domain、definition version、lease 和 CAS；
6. 已完成步骤默认不重放，除非明确执行一次新的领域补偿或人工批准的 replay。

## 5. 推荐的目标状态机

### 5.1 新增非终态恢复状态

建议增加：

- `StepStatus.RETRY_WAIT`：已判定可自动重试，等待 `next_retry_at`；
- `StepStatus.RECOVERY_REQUIRED`：不能无人值守重试，需要用户/运营对账或明确操作；
- `TaskStatus.RETRY_WAIT`；
- `TaskStatus.RECOVERY_REQUIRED`。

不要直接把 `FAILED` 改为可恢复状态；保留它的终态含义，避免破坏已有调用方对
`terminal` 的判断。

```text
PENDING
  |
  v
RUNNING ----成功----> COMPLETED
  |
  +--安全的临时失败--> RETRY_WAIT --到期/显式重试--> PENDING
  |
  +--需对账或人工决定--> RECOVERY_REQUIRED --授权恢复--> PENDING
  |                                           \--放弃--> FAILED
  |
  +--确定不可恢复-------------------------------------> FAILED
```

任务汇总时，仍有并行节点运行则显示 `RUNNING`；没有运行节点但存在
`RECOVERY_REQUIRED` 时显示该状态；其次显示 `RETRY_WAIT`。只有真正不可恢复的失败步骤
才把任务汇总为 `FAILED`。

### 5.2 只重试失败节点，不回滚整个 DAG

第一版 retry 只允许目标是 `RETRY_WAIT` 或 `RECOVERY_REQUIRED` 的节点：

- 保留所有 `COMPLETED` / `SKIPPED` 步骤与 `output_data`；
- 保留失败节点的累计 `attempts`，不能清零伪造审计；
- 清除旧 lease，下一次认领生成新的 `execution_id`；
- 保持同一 task/step 的 `idempotency_key` 不变；
- 失败节点回到 `PENDING` 后沿原依赖关系继续；
- 不支持任意重放一个已完成中间节点。若以后支持，必须先计算并失效其全部下游输出。

## 6. 结构化失败与重试策略

### 6.1 持久化失败记录，不再靠字符串决策

建议在 `models.py` 增加类似：

```python
class FailureCategory(StrEnum):
    MODEL_TRANSIENT = "model_transient"
    MODEL_PROTOCOL = "model_protocol"
    EXECUTION_TIMEOUT = "execution_timeout"
    DEPENDENCY_TRANSIENT = "dependency_transient"
    VALIDATION = "validation"
    BUSINESS_RULE = "business_rule"
    LEASE_LOST = "lease_lost"
    EXTERNAL_EFFECT_UNKNOWN = "external_effect_unknown"
    INTERNAL = "internal"


class RetryDisposition(StrEnum):
    AUTOMATIC = "automatic"
    MANUAL = "manual"
    RECONCILE = "reconcile"
    NEVER = "never"


class FailureRecord(BaseModel):
    category: FailureCategory
    code: str
    stage: str
    disposition: RetryDisposition
    attempt: int
    execution_id: str | None
    public_message: str
    diagnostic_id: str
    retry_at: datetime | None
    occurred_at: datetime
```

`StepExecution` 增加 `last_failure`、有界 `failure_history`、`next_retry_at` 和
`manual_retry_grants`。原 `error` 可暂时保留为兼容展示字段，但 Engine 决策只能读取
结构化记录。

不要把完整 Provider 响应、堆栈或可能含客户资料的异常消息直接作为
`public_message`。日志使用 `diagnostic_id` 关联有限诊断；用户看到稳定、安全、可操作
的文案。

### 6.2 使用业务模块自己的异常与分类器

在 `errors.py` 增加明确的业务异常，例如：

- `TransientDependencyError(code, retry_after_seconds)`；
- `PermanentDependencyError(code)`；
- `BusinessRuleError(code)`；
- `ExternalEffectReconciliationRequired(code)`。

再定义可注入的 `FailureClassifier` 协议，将 LangChain 模型实现、数据库驱动或领域 SDK
异常映射为 `FailureRecord`。不要在 Engine 中解析异常消息字符串。

保守默认值：

| 失败类别 | 默认处理 |
|---|---|
| 429、连接失败、明确的 Provider 5xx | 对纯节点有限自动重试 |
| 普通 Skill Tool 协议修复耗尽 | `RECOVERY_REQUIRED`；避免在已经做过 3 次协议修复后无限放大 |
| Pydantic、可信快照不一致、业务规则拒绝 | 不自动重试 |
| CAS 冲突 | 重读权威快照；不能归为 Handler 失败 |
| lease 丢失/超时，且无副作用 | 可重试 |
| lease 丢失/超时，存在未知外部 effect | 必须先对账 |
| 未分类异常 | 默认人工处理，不自动重试 |
| 用户拒绝确认 | 业务拒绝/取消语义，不自动重试 |

### 6.3 让 retry policy 成为版本化契约

可以先扩充现有 `SkillDefinition.max_attempts`，增加：

```text
automatic_categories
initial_backoff_seconds
backoff_multiplier
max_backoff_seconds
jitter_ratio
manual_retry_allowed
```

相同 Skill 在不同节点需要不同策略时，再允许 `WorkflowStep` 覆盖。Pipeline DSL 也应
显式接受策略，不能根据 description 猜测。

建议初始值：

- tutorial/insurance 的 LLM 纯生成节点：最多 3 次 execution attempt；
- 确定性 Python 节点：默认 1 次；如果抛错通常是数据契约或代码问题；
- 包含 LLM 的 Dispatch/Subworkflow 模型准备：最多 2～3 次，并复用协议修复；
- exponential backoff + jitter，尊重可用的 `Retry-After`；
- `max_attempts` 表示总 execution attempt，不是“额外重试次数”。

### 6.4 副作用安全矩阵

| `SideEffectLevel` | 自动重试建议 |
|---|---|
| `NONE` | 对已分类临时错误允许 |
| `READ` | 允许，但仍应设置 provider timeout/rate limit |
| `WRITE` | 默认不允许；只有 provider 明确支持稳定幂等键、fingerprint 一致且 ledger 无 UNKNOWN 时才允许 |
| `IRREVERSIBLE` | 永不无人值守自动重试 |

`effects.py` 还应补上已有 effect 的 `request_fingerprint` 一致性校验。任何
`ExternalEffectStatus.UNKNOWN` 都先进入 `RECOVERY_REQUIRED`，由领域对账动作把它解析为
`SUCCEEDED` 或明确未执行，再决定是否恢复步骤。

## 7. API、DeerFlow Tool 与用户体验

### 7.1 增加明确 retry 操作

建议在 `WorkflowEngine` 增加：

```text
retry(task_id, owner_id, task_domain, step_id=None, reason="")
```

行为：

1. owner + task_domain 读取；
2. 精确解析任务冻结的 definition version；
3. 只选择 recoverable step；
4. 检查副作用台账与 retry budget；
5. 用 CAS 写入 retry grant 和 `PENDING`/`RETRY_WAIT`；
6. 再由正常 `advance()` 取得新 lease，绝不直接调用 Handler。

`WorkflowTaskOperations` / `WorkflowTaskService` 增加 `retry_task()`；
`WorkflowTaskAction` 增加 `"retry"` 和可选 `step_id`；保险 HTTP 增加
`POST /tasks/{task_id}/retry`。

第一版不要提供 `force=True` 给模型可见 Tool。需要绕过副作用或预算时，应走运营专用、
不暴露给 LLM 的接口，并保留操作者和原因。

### 7.2 返回统一的恢复视图

tutorial 已有精简失败投影，insurance Tool 目前没有同等的 try/except 与恢复摘要。
建议两者共用：

```json
{
  "status": "retry_wait",
  "task_id": "...",
  "progress": {"completed": 8, "total": 12},
  "failure": {
    "step_id": "review-style",
    "category": "model_transient",
    "attempt": 1,
    "max_attempts": 3,
    "retry_at": "...",
    "public_message": "模型服务暂时不可用，已保留前 8 个步骤的结果。"
  },
  "allowed_actions": ["status", "retry", "cancel"]
}
```

用户最关心的是“保留了多少进度、系统是否会重试、何时重试、是否需要我操作”，而不是
Python 异常类名。技术诊断通过 `diagnostic_id` 查询日志。

### 7.3 延迟重试不要占住一次请求

`advance()` 遇到未来的 `next_retry_at` 时直接返回 `RETRY_WAIT`，不要在 Tool/HTTP 请求中
sleep。第一阶段采用 pull 模式：用户或宿主稍后再次调用 `advance/retry`。

如果确实需要无人值守唤醒，再在 `business` 中增加持久化 due-retry 扫描器：

- 将 `next_retry_at` 物化为可索引列；
- Repository 按时间小批量读取 due task；
- 仍由 CAS + execution lease 竞争执行权；
- Gateway 多 worker 下不能依赖单进程 `asyncio.create_task()` 作为唯一调度真相。

## 8. 长任务跨发布的定义版本保留是 P0

Engine 严格按任务创建时的：

```text
(workflow_namespace, task_name, definition_version)
```

恢复定义，这是正确设计。但当前：

- insurance coverage review 明确只注册 v4，并注明历史旧任务不能恢复；
- tutorial 只注册 v3，也不提供旧版本兼容定义。

长 DAG 可能跨越一次代码发布。若发布时移除仍有非终态实例的定义，即使没有 Tool 失败，
下一次 `advance/retry` 也无法解析原 DAG。

建议：

1. 每次发布保留所有仍存在非终态任务的 Task/Skill 版本；
2. 启动时做 active-task definition audit，缺失即健康检查失败或明确告警；
3. 先查询某版本没有 `READY/RUNNING/WAITING_*/RETRY_*/RECOVERY_REQUIRED/SUSPENDED`
   实例，再删除代码注册；
4. 不在旧版本定义中就地修改拓扑、step ID、input model 或 retry policy；
5. legacy `FAILED` 任务没有结构化失败记录时，默认不自动开放 retry，防止无法判断旧
   effect 安全性。

## 9. 建议的分阶段改造清单

### P0-A：先修正确性和降低故障面

- `engine.py`：修复混合 Skill/Subworkflow 波次的未提交 RUNNING 与悬挂 child 风险；
- `agent.py` / `execution.py`：包含 LLM 的 Dispatch、Subworkflow 准备增加 timeout、attempt 与协议修复；
- insurance `workflow.py`：六个确定性 analyze 节点改为 `DISABLED`，直接读取可信输入；
- Dispatch 已提供无需 LLM 的 `selector=RULE`；是否用于 tutorial `choose-channel` 由产品语义决定；
- catalog/runtime：保留活跃任务使用的历史定义版本；
- `effects.py`：拒绝同一 effect name 的请求 fingerprint 漂移；
- 为上述每项先补测试。

### P0-B：实现人工安全恢复闭环

- `models.py`：结构化 FailureRecord 与 `RECOVERY_REQUIRED`；
- `errors.py`：业务异常分类；
- `engine.py`：统一失败归约和 CAS `retry()`；
- `control.py`：新的任务汇总优先级；
- `orchestration.py`：recoverable child 不再导致 parent 终态；
- `service.py`、`workflow_tools.py`、`tools.py`、`router.py`：retry 入口与统一恢复视图；
- 第一版仅开放 `NONE/READ` 且没有 effect UNKNOWN 的人工 retry。

### P1：自动重试与决定复用

- 实现 `RETRY_WAIT`、持久化 backoff/jitter 和 due 检查；
- 将 `max_attempts` 真正接入 Engine；
- 模型准备与 Handler 两阶段持久化，Handler retry 复用经过 fingerprint 校验的决定；
- 为 direct subworkflow handoff 增加受注册表约束的 Python mapper；
- SQL 中增加可查询的 step attempt 记录，或至少物化 `next_retry_at`。

### P2：运营与自动恢复

- 业务模块自己的 due-retry worker；
- effect reconciliation 与补偿处理器；
- 任务树级恢复视图和运营接口；
- 指标：失败类别、首次成功率、retry 成功率、恢复耗时、UNKNOWN effect 数、失败所在 DAG
  深度、已保留步骤比例。

## 10. 文件级修改落点

| 文件 | 建议职责 |
|---|---|
| `workflows/models.py` | RetryPolicy、FailureRecord、新状态和 StepExecution 恢复字段 |
| `workflows/errors.py` | 可分类的业务执行异常 |
| `workflows/execution.py` | 分阶段 timeout、统一执行结果/失败 envelope |
| `workflows/engine.py` | 分类、重试决策、retry CAS、due retry、结构节点 execution fence |
| `workflows/control.py` | `RETRY_WAIT/RECOVERY_REQUIRED` 汇总 |
| `workflows/orchestration.py` | recoverable child 的父级投影 |
| `workflows/effects.py` | fingerprint 一致性与对账前置条件 |
| `workflows/pipeline.py` | 节点 retry policy / Dispatch selector 与 confirmation DSL |
| `workflows/repository.py` / `persistence.py` | attempt/due-retry 查询与原子状态事件 |
| `persistence/migrations/versions/` | 需要扫描器或 attempt 表时新增 migration |
| `workflows/service.py` | 固定 task domain 的 retry 操作 |
| `integrations/deerflow/workflow_tools.py` | `"retry"` action 参数矩阵 |
| `integrations/deerflow/tools.py` | 统一恢复结果与模型可见操作说明 |
| `integrations/deerflow/router.py` | 保险 retry/recovery HTTP 接口 |
| `verticals/insurance/coverage_review/workflow.py` | 确定性节点直执行、节点策略 |
| `verticals/tutorial/workflow.py` | LLM 生成节点策略、Dispatch selector/confirmation、direct handoff |
| `business/tests/` | 失败、重试、并发、重启、child/effect 安全测试 |

## 11. 必须覆盖的验收测试

1. 第 8/12 个节点临时失败，前 7 个完成输出保持不变，retry 只重跑失败节点；
2. retry 使用新的 `execution_id`、相同 `idempotency_key`；
3. 并发两次 retry 只有一个 CAS 获胜，Handler 只执行一次；
4. SQL 模式进程重启后仍能从 `RETRY_WAIT/RECOVERY_REQUIRED` 恢复；
5. `NONE` 节点临时超时按策略重试，Pydantic/业务错误不重试；
6. effect 为 `UNKNOWN` 时自动和模型可见人工 retry 都被拒绝；
7. 同 effect name、不同 request fingerprint 被拒绝；
8. recoverable child 失败时 parent 仍等待；child retry 成功后 parent 继续；
9. 多 child 准备中一个失败，不产生悬挂 child ID，也不把未执行 Skill 保存为 RUNNING；
10. 包含 LLM 的 Dispatch/Subworkflow Provider 挂起会按 timeout 收敛，不无限占住请求；
11. 用户拒绝确认不会被技术 retry 重新打开；
12. 活跃任务所需 definition version 缺失时，启动审计能提前发现；
13. Tool/API 只返回 public failure 与 diagnostic ID，不泄漏敏感 Provider 响应；
14. legacy FAILED 快照没有结构化 failure 时不会被自动重试。

当前 `business/tests/` 只有 tutorial confirmation prompt 相关测试，几乎没有 Engine
失败/租约/effect/child 恢复测试。按仓库的测试驱动约定，这一测试缺口应在实现 retry
之前补齐。

## 12. 不建议的做法

- 给所有 Handler 套一个通用 retry decorator；
- 看到 `TimeoutError` 就一律重放；
- 把 `FAILED` 直接改回 `PENDING`，但不保留 failure/attempt 审计；
- retry 时重新创建整个根任务；
- 对 WRITE/IRREVERSIBLE 节点仅凭“相同参数看起来一样”自动重试；
- 在 HTTP 或 DeerFlow Tool 调用中长时间指数退避 sleep；
- 解析异常字符串决定是否 retry；
- retry 时重新请求 LLM，却不检查输入与依赖 fingerprint；
- child 失败后先终结 parent，再尝试把整棵已取消任务树复活；
- 发布新 DAG 时移除仍有活跃实例引用的旧 definition。

## 13. 最终优先级结论

最值得先做的不是“增加更多重试次数”，而是以下四项：

1. **修正结构节点执行边界和 Subworkflow 混合波次一致性；**
2. **引入结构化失败 + `RECOVERY_REQUIRED` + 安全人工 retry；**
3. **把 insurance 的确定性计算、适合 Rule-only Dispatch 的节点从不必要的 LLM 调用中
   移出；**
4. **保留活跃任务使用的旧定义版本。**

完成这四项后，再让 `max_attempts`、backoff 与自动唤醒参与运行。这样即使长 DAG 在
中后段遇到模型或依赖临时故障，用户也能看到“已保留的进度、失败节点、下一步动作”，
并从失败点继续，而不是重新开始整条任务。
