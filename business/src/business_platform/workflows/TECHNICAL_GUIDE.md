# Business Domain 持久化工作流运行时技术指南

本文档面向需要维护、扩展或接入 `business_platform.workflows` 的开发者。它以当前目录中的
源码和当前 Alembic 迁移为准，解释模块
已经实现的机制及其明确边界，而不是描述未来规划。

## 1. 模块定位

`business_platform.workflows` 是一个跨对话轮次保存任务状态、按 DAG 推进步骤的**任务控制面**。
调用方可以是领域服务、HTTP API、Agent Tool 或 UI；调用方决定何时创建和推进任务，
模块只负责可持久化的任务状态与确定性调度。

核心协作关系如下：

    调用方（领域服务 / API / Agent Tool）
                  |
                  v
                         WorkflowEngine
          /          /          |             \
 DefinitionRegistry EvaluatorRegistry SkillRegistry TaskRepository
                                                /            \
                 InMemoryTaskRepository  SqlTaskRepository
                                              /           \
                     business_workflow_tasks（当前）  business_workflow_task_events（审计）

它**不负责**：

- 聊天循环、HTTP 服务、LangGraph 图、后台队列或主动唤醒；
- 身份认证、owner 身份解析和权限判断；
- Handler 或 Evaluator 的自动技术重试、自动补偿、业务回滚或恰好一次外部操作；
- External Evaluator 的 HTTP endpoint 和主动唤醒；核心只提供持久化请求及带围栏回调；
- 根据业务内容推断副作用风险。定义作者必须明确声明 `SideEffectLevel`，Catalog 只按
  `ConvergencePolicy.max_side_effect_level` 做静态比较。

这个边界使用户回合可以在“等待输入”“等待人工评价”“等待外部评价”或“等待确认”时结束。主 Agent 可处理其他任务，
随后在另一回合重新读取同一个任务并调用 `advance()`；不会保留一个长期运行的
Python 协程来占据对话。

## 2. 文件地图与阅读顺序

| 文件 | 职责 | 推荐入口 |
| --- | --- | --- |
| `__init__.py` | 稳定的公开导入面 | 领域代码应从这里导入 |
| `models.py` | 数据契约、枚举、DAG 校验 | `TaskDefinition`、`TaskInstance` |
| `pipeline.py` | 声明式阶段 Builder，编译静态 DAG | `workflow()`、`WorkflowPipeline` |
| `catalog.py` | 启动期完整任务装配 | `TaskRegistration`、`WorkflowCatalog` |
| `registry.py` | 定义、Handler、Dispatch Rule 与 Evaluator 的局部版本注册表 | `DefinitionRegistry`、`SkillRegistry`、`DispatchRuleRegistry`、`EvaluatorRegistry` |
| `evaluation.py` | Evaluator 统一调用协议、External 等待协议和模型用量归一化 | `EvaluationDispatch`、`AIEvaluator` |
| `errors.py` | 跨协作者共享的状态迁移与模型协议异常 | `WorkflowStateError`、`WorkflowAgentProtocolError` |
| `control.py` | 步骤状态、交互和任务汇总归约 | `TaskStateController` |
| `dispatching.py` | 受控 Dispatch 的 Rule、LLM 结论、歧义归约和单目标选择 | `DispatchCoordinator` |
| `orchestration.py` | 子任务树创建、回写和失败传播 | `TaskTreeOrchestrator` |
| `agent.py` | 每个定义独立的 LLM、消息记录、Tool scope 与参数复核 | `WorkflowAgent` |
| `execution.py` | LLM 预处理加 Handler 限流、超时与可替换执行器 | `AgentStepExecutor` |
| `effects.py` | iteration 级外部操作身份、请求指纹和状态围栏 | `TaskEffectLedger` |
| `memory.py` | 将启动期主体记忆目录固化为根任务纯数据快照 | `TaskMemoryContext`、`TaskMemoryCoordinator` |
| `engine.py` | 工作流公开门面和跨任务波次队列 | `WorkflowEngine.advance()` |
| `repository.py` | 异步仓储契约与内存实现 | `TaskRepository` |
| `persistence.py` | ORM 行模型和 SQL 仓储 | `SqlTaskRepository` |
| `README.md` | 快速概览 | 本文的精简入口 |

最容易理解实现的顺序是 `models.py → evaluation.py / registry.py → control.py / dispatching.py /
orchestration.py / execution.py / effects.py → engine.py → repository.py → persistence.py`：先理解数据与
局部迁移，再看协调门面，最后看存储。

`WorkflowEngine` 保留既有方法签名与任务 ID 队列，但不再直接承载所有细节：它将内存状态
归约交给 `TaskStateController`，将 Dispatch 交给 `DispatchCoordinator`，将 child 生命周期交给
`TaskTreeOrchestrator`，将 LLM 预处理和 Handler 调用交给 `WorkflowStepExecutor`，
将评价实现交给当前 `TaskRegistration` 的 `EvaluatorRegistry`，并只通过
`TaskRepository` 写入快照。这些内部协作者均不反向导入 Engine，因此依赖方向保持单向。

## 3. 数据模型：定义与实例严格分离

### 3.1 静态定义层

| 类型 | 关键字段 | 当前代码实际保证 |
| --- | --- | --- |
| `TaskDefinition` | `name`、`version`、`steps`、`input_model`、`convergence`、`result_step_id`、`result_model`、`loop_budget` | DAG 合法；配置 Workflow Convergence 时拥有唯一、受检的正式结果契约 |
| `WorkflowStep` | `id`、`kind`、Skill 或 `SubworkflowCallDefinition`、`depends_on`、`agent_mode`、`convergence` | 描述一个节点、直接依赖、执行模式及可选 Node Convergence |
| `SkillDefinition` | 名称/版本、`input_model`、`output_model`、工具/副作用/超时元数据 | 生成 Tool 输入 Schema，并在 Handler 前校验输入、Handler 后校验正式 Candidate 输出 |
| `ConvergencePolicy` | Evaluator、Producer 反馈开关、局部预算、外部操作上限、耗尽与评价错误策略 | 静态限定 Node 或 Workflow Loop 的评价、反馈投影和停止边界 |
| `EvaluatorDefinition` | Rule/AI/Human/External/Composite 的名称、版本与协议参数 | 让 Catalog 能在启动期完成引用和能力校验 |

`TaskDefinition.validate_graph()` 在对象构造期拒绝重复 ID、未知依赖、自依赖和任意
长度的依赖环。`DefinitionRegistry` 在装配所有定义后进一步验证每个 `SUBWORKFLOW`
均指向已注册的精确 `(task_name, version)`，并拒绝跨定义的调用环。
`TaskDefinition.input_model` 会在根任务工厂、交互补丁合并和 child handoff 路径执行
Pydantic 校验；普通 Skill Handler 的存在性由 `WorkflowCatalog` 校验。

任务实例只保存 `task_name + definition_version`，不把整张 DAG 复制到数据库。
恢复时，引擎按这对键重新解析定义。因此：

- 新建任务可以省略版本，使用注册表当前默认版本；
- 恢复旧任务必须使用任务快照保存的精确版本；
- 部署升级时必须继续注册历史定义版本，否则旧任务会在 `advance()` 取定义时失败。

`DefinitionRegistry` 的“最新”仅表示最后注册的同名定义，而非语义版本号比较。
`ConfigDict(frozen=True)` 禁止替换模型顶层字段；`input_model` 和 `output_model`
都保存 Python Model 类，其 JSON Schema 在需要时重新生成。当前代码已删除
无统一运行时语义的手写 `output_schema` 字典；活动 Skill 必须使用正式
`output_model`。应用层应把已发布 Definition 及其嵌套元数据都视为不可修改的
版本化配置。

### 3.2 运行时实例层

| 类型 | 内容 | 主要写入者 |
| --- | --- | --- |
| `TaskInstance` | owner、定义版本、输入/输出、根 `memory_context`、正式 `result_data`、执行身份、步骤快照、任务树谱系、交互、根预算、错误、revision | 引擎经 Repository 保存 |
| `StepExecution` | 单步状态、次数、暂存 Candidate、用量、交互 ID、child ID/状态、Node Loop、错误和时间 | `advance()` |
| `LoopExecution` | 当前 iteration、Candidate revision、局部累计用量、评价游标、停滞与耗尽原因 | Node Loop 或 WorkflowSupervisor |
| `IterationRecord` | 每轮 Candidate、hash、结果/child 引用、评价、反馈、用量和终态 | Loop 状态机追加 |
| `WorkflowInteraction` | 一项追问、确认、选择或人工 Review 的稳定 ID、可展示请求、状态和时间 | 引擎经 `TaskInstance.interactions` 保存 |
| `WorkflowTaskFocus` | owner 在宿主 `scope_id` 中选中的实际 task ID | `TaskFocusRepository` |
| `SkillExecutionContext` | Handler 可读的任务、根记忆副本、输入、直接依赖输出、execution ID、iteration feedback 与 effect ledger | 引擎 |
| `SkillNeedsInput` / `SkillCandidate` | Handler 的追问分支或 Candidate 分支 | Handler |
| `WorkflowStepExecution` | 可选 Agent 决定、原生 Tool Call 消息与 Handler 结果 | `WorkflowStepExecutor` |

输出被有意拆成两层：

- `StepExecution.output` 是**暂存输出**；即使步骤等待输入、评价或确认也会保留；
- `TaskInstance.output_data[step_id]` 是**已提交输出**；只有步骤变为
  `COMPLETED` 后才写入。

`SkillExecutionContext` 在调度前深拷贝。Handler 修改 `context.task`、
`context.memory_context`、`context.input_data` 或 `context.dependency_outputs` 不会直接改写持久化任务；
Handler 必须返回 `SkillNeedsInput` 或 `SkillCandidate`。`SkillNeedsInput.continuation_state`
会保存为当前步骤的暂存状态；用户回答后继续同一个 iteration，不会恢复旧 Python 调用栈，
也不会撤销已发生行为。`SkillCandidate.output` 只有在评价和可选确认都通过后才会提交。

### 3.3 任务记忆与业务输入分离

`TaskInstance.input_data` 只保存根 `input_model` 允许的业务输入及精确交互补丁；系统从
正式主体记忆读取的事实保存在独立 `TaskInstance.memory_context`。后者包含
`subject_id`、统一 `captured_at` 和按 `memory_type` 索引的模块快照。只有根任务持久化
该字段，Subworkflow child 与 `WORKFLOW_RUN` 保存 `None`，执行前由 Engine 使用
`root_task_id + owner_id + task_domain` 读取根快照。

应用启动时，`WorkflowTaskService(memory_catalog=...)` 为自己的 `task_domain` 注册唯一
`TaskMemoryCoordinator`。有主体的任务在 `start()` 创建前采集；必须有主体的定义使用
`TaskDefinition.requires_subject=True`，统一 Task 工厂会在根任务、Subworkflow child 和
Workflow Convergence Run 创建时拒绝空主体。`subject_id` 是创建期身份，公共 API 和
`SkillExecutionResult` 都不提供晚绑定入口。身份型资料尚未确定时，领域 Service 应先通过
服务级 Input 收集并校验，再创建 Task；Workflow 内的 `InputRequest` 只补充不会改变任务
身份的业务信息。否则前后节点可能读取不同主体的记忆快照。

普通 `advance()` 不调用模块 Repository。正式记忆提交成功后，领域服务可以显式调用
`refresh_memory_context()`。第一版只支持根 `WAITING_INPUT` 任务，且定义中的全部节点
必须是没有 Node Convergence、外部写入的 `NONE`/`READ` 普通 Skill；Engine 更新根快照、
取消旧 INPUT 交互，并把整张 DAG 恢复为 `PENDING`，防止已完成上游与等待节点混用两版
事实。业务输入和累计用量仍保留，旧步骤输出会清空，也不会伪造 `input_patch`。Dispatch、
Subworkflow、Workflow/Node Loop 或写操作任务必须启动新任务。当前与历史快照都通过已有
`payload_json` / 追加事件保存，因此本功能不增加记忆专用任务表或数据库列。

`WorkflowAgentDefinition.include_memory_context` 只控制当前 Workflow Agent 的模型请求，
默认关闭；它不影响自动持久化。Handler、Dispatch Rule 和 Evaluator 总能在受控执行上下文
取得深拷贝，但正式写入仍必须调用具体 `SubjectMemoryModule` 的领域方法。开启该开关时，
模型实际收到的请求仍会按既有完整审计规则写入 `agent_messages`，所以消息记录可能包含
当次记忆副本；根 `memory_context` 仍是唯一规范化事实源，child 不会得到第二份可独立
刷新和分叉的上下文字段。

普通 child 的 `TaskInstance.parent_task_id + parent_step_id` 是引擎管理的调用边；
`WORKFLOW_RUN` 不使用这两个字段，而以 `supervisor_task_id + workflow_iteration` 连接
逻辑 Supervisor。`root_task_id` 和 `depth` 让树查询、深度配额和生命周期传播无需递归
读取整个 JSON payload。Repository 会冻结这些创建期身份字段，普通 `save()` 不能把
child 或 Run 改挂到另一棵树。

### 3.4 交互屏障

| 触发来源 | 步骤/任务状态 | 调用方下一步 |
| --- | --- | --- |
| `SkillNeedsInput.input_requests` | `WAITING_INPUT` | 读取 `WorkflowInteraction`，以 `input_patch` 精确回答；继续当前 iteration |
| Dispatch 需要用户选择 | `WAITING_SELECTION` | 以 `selected_candidate_id` 精确回答 |
| HumanEvaluator 产生 `ReviewRequest` | `WAITING_REVIEW` | 以当前 `candidate_revision` 提交 `accept`、带意见的 `revise` 或 `reject` |
| ExternalEvaluator 尚未返回 | `WAITING_EXTERNAL_EVALUATION` | 外部系统以当前 `evaluation_id`、component ID 和 `candidate_revision` 回调 |
| Candidate 已接受且带 `ConfirmationRequest` | `WAITING_CONFIRMATION` | 以 `approved` 精确回答；拒绝会失败，不进入新 iteration |
| 异常、缺 Skill、错误返回类型 | `FAILED` | 读取错误并执行业务恢复 |

`InputRequest.path` 是稳定的“类 JSON Pointer”标识，但引擎不解释它。领域层要把用户
回答转换成嵌套字典；`_deep_merge()` 只递归合并两个字典，列表、标量和类型变化的
值由补丁整体替换。

`WorkflowInteraction.id` 由任务 ID、步骤 ID、类别、当前 execution/iteration 和请求序号
确定性生成。它既写入 `TaskInstance.interactions`，也被 `StepExecution.interaction_ids`
或当前 `LoopExecution` 精确关联；
输入的原始答案不复制进交互记录，仍只合并到 `TaskInstance.input_data`，避免额外持久化敏感值。

## 4. 注册表与版本解析

`DefinitionRegistry` 保存两个索引：

- `(workflow_namespace, task_name, version) → TaskDefinition`，用于精确恢复；
- `(workflow_namespace, task_name) → TaskDefinition`，用于创建新任务时取默认版本。

相同 `(workflow_namespace, name, version)` 的重复注册抛 `ValueError`，不会覆盖旧
拓扑。跨命名空间 Subworkflow 必须由 `namespace_dependencies` 显式允许；例如
`insurance → common` 不会反向隐含 `common → insurance`。

`SkillRegistry` 以 `(skill_name, version)` 绑定 `SkillDefinition` 和 Python Handler。
Handler 可以是同步函数或 awaitable；`invoke()` 等待异步结果并验证最终值为
`SkillNeedsInput` 或 `SkillCandidate`。直接实例化没有明确分支语义的
`SkillExecutionResult` 会被模型校验拒绝。

`EvaluatorRegistry` 属于单个 `TaskRegistration`，不会把其它 Workflow 的 Rule、Prompt
或外部协议暴露给当前任务。它按 `(name, version)` 解析 Rule、AI、Human、External 和
Composite；Catalog 会验证主 Evaluator、人工升级 Evaluator、Composite component 和
Subworkflow 的全部精确引用，并拒绝 Composite 嵌套。

`SubworkflowInputMapperRegistry` 同样属于单个父 `TaskRegistration`。Definition 的调用边
只保存稳定 `mapper_name`，Catalog 在启动期确认直接 Subworkflow 和 Dispatch Subworkflow
候选引用的名称都已局部绑定；另一个 Workflow 的同名 Mapper 不能被隐式解析。Registry
统一适配同步/异步返回，但只接受 `SubworkflowInputMapperResult`，最终 child 输入仍由 Engine
使用目标 `TaskDefinition.input_model` 校验。

`ExecutionPolicy` 和 `WorkflowStepExecutor` 将状态机与具体执行策略分开。未注入自定义
执行器时，Engine 使用 `AgentStepExecutor`：它以单台 Engine 共享的
`asyncio.Semaphore` 限制实际模型/Handler 并发（默认 8），然后依据
`WorkflowStep.agent_mode` 执行两条路径：

- `StepAgentMode.REQUIRED`：模型只绑定当前步骤的唯一 Tool，并显式设置
  `tool_choice` 和 `parallel_tool_calls=False`。普通 Skill 返回
  `execute` / `request_input`，只有 `allow_skip=True` 时 Tool Schema 才包含
  `skip`。服务端检查无效调用、调用数量、名称、Action 和外层结构，再以
  `SkillDefinition.input_model` 做 Pydantic 规范化；协议错误由
  `WorkflowAgentDefinition.max_protocol_attempts` 控制总尝试次数，默认 3，即首次
  调用失败后最多进行两次受控修复调用。
- `StepAgentMode.DISABLED`：不调用模型，空对象通过 Skill `input_model` 后直接进入
  Handler。返回的 `WorkflowStepExecution.decision` 必须为 `None` 且 messages 为空；
  Engine 会再次复核，避免自定义执行器伪造 LLM 审计记录。

LangChain 把无法解析的 `function.arguments` 保存到
`AIMessage.invalid_tool_calls`。`WorkflowAgent` 会以 `strict=False` 只读重放 JSON
解析。普通响应摘要会记录参数类型、长度以及 `JSONDecodeError` 的 `msg`、`line`、
`column`、`position`；同时另写一条 `WorkflowAgent damaged original Tool JSON` 日志，
完整保存损坏的原始 `arguments`、LangChain 原始错误、送给模型的完整消息、完整
`AIMessage` 和本次实际绑定的 Tool Schema。这样开发者可以直接把模型输出与
`parameters/description` 对照，而不必只靠错误位置猜测。

完整坏参数只进入受限诊断日志，不进入 `WorkflowAgentProtocolError`、任务失败摘要或下一次
模型请求。协议修复消息仍然只包含固定的“Tool arguments JSON 解析失败”和错误位置，不向
模型回显坏 JSON。该只读解析只服务于诊断，解析结果不会被修复、持久化或提升为可信 Tool
Call。日志会包含完整业务数据，部署方必须限制读取权限、保存时长和外发范围。

普通 REQUIRED Skill 的准备与执行使用两个顺序但互不占用的预算：

- `SkillDefinition.agent_timeout_seconds` 默认 180 秒，包围 `WorkflowAgent.prepare_step()`
  的首次模型调用和全部协议修复；
- `SkillDefinition.handler_timeout_seconds` 默认 120 秒，只在合法 `EXECUTE` 决定产生后
  包围 `execute_prepared_step()`；DISABLED Skill 只使用该预算；
- 模型准备超时抛 `WorkflowAgentPreparationTimeoutError`，通过属性、异常链、Engine
  结构化日志和持久化错误字符串保留脱敏的 `last_protocol_error`；
- 默认三次尝试中，前两次均为 Tool JSON 解码错误且第三次被模型总预算取消时，文案为
  “Tool JSON 连续无效，第三次修复因总时限取消”；Handler 超时才抛
  `SkillExecutionTimeoutError`；
- 恢复扫描无法知道失联进程停在哪个阶段，因此 REQUIRED 的最长恢复窗口为两个预算之
  和，DISABLED 仅为 Handler 预算。

普通 Skill request payload 不复制已经绑定在唯一 Tool parameters 中的 input Schema；
`LLM` Subworkflow child input Schema 也只存在于控制 Tool，`MAPPER` 路径不创建 Tool。
`TaskInstance.agent_messages` 继续
保存完整审计内容，但模型侧历史使用只读投影：旧 user 请求仅保留步骤、attempt、
iteration 和反馈摘要，旧 Tool args 仅保留 `action/reason`。最新 `input_data`、
`dependency_outputs` 和当前 Policy 获准传递的 `iteration_feedback` 只由当前 request
payload 提供，避免旧业务快照与当前事实竞争。`pass_feedback_to_producer=True` 时，新建
Workflow Run 会接收 Supervisor 的上一轮反馈，Node Loop 则优先使用自己的局部反馈；
设置为 `False` 时反馈仍保存在权威 Loop 审计中，只是不进入下一轮 Producer。Dispatch 在
同一个 Node iteration 中不会因反馈改变已冻结选择。

`WorkflowStep.agent_mode` 只适用于普通 Skill。Dispatch 是否使用 LLM 由
`DispatchDefinition.selector` 决定，Subworkflow 使用自己的 handoff 准备协议；二者的
`agent_mode` 都必须为 `None`。包含 LLM 的 Dispatch 和 Subworkflow handoff 都使用唯一控制
Tool，强制 `tool_choice` 并关闭并行调用；Rule-only Dispatch 和 Mapper handoff 不创建模型
请求，也不产生模型用量。
`WorkflowCatalog.create_engine()` 可接收执行策略或
自定义执行器；普通 Skill 的两个独立预算由上述默认 `AgentStepExecutor` 实施。

默认执行器会将同步 Handler 卸载至线程池，异步 Handler 保留在事件循环。这样阻塞同步计算
不会卡住整个工作流循环，但 Python 无法安全终止已经开始的线程；超时后任务不会重试，Handler
仍须为外部 I/O 配置自身超时并确保幂等。`REQUIRED` 的 `input_model` 由
`WorkflowAgent` 校验，`DISABLED` 则要求其空对象可通过校验；`SkillDefinition` 已删除
没有执行语义的 `max_attempts`，本模块不会自动做 Handler 技术重试。Workflow
Convergence 的正式结果会由 `result_model`
校验；`side_effect` 会参与 Catalog 的 Loop 上限校验和 iteration effect ledger，但这些
机制不等于自动补偿或业务幂等。

### 4.1 声明式 Pipeline：开发期便利层

`WorkflowPipeline` 是开发期 Builder，不是另一套运行时模型。`parallel()`、`serial()`
和 `fan_out()` 最终都会生成既有的 `WorkflowStep`，`build()` 再返回普通
`TaskDefinition`；因此 Engine、Repository、版本恢复和 SQL payload 都不因使用 DSL
而改变。

- 阶段名只在构建定义时存在。`after="collect"` 会展开为该阶段全部步骤 ID；
  直接引用步骤 ID 也仍然有效。
- Builder 只允许依赖此前声明的步骤或阶段，重复阶段/步骤 ID 会在启动期失败；
  `TaskDefinition.validate_graph()` 继续负责最终的全图无环校验。
- `step(..., convergence=...)` 把 Policy 配置在一个 Node；`workflow(...,
  convergence=..., result_step_id=..., result_model=..., loop_budget=...)` 把 Policy 配置在
  整个 Workflow。Builder 只透传配置，真正的跨定义校验由 Catalog 完成。
- `fan_out()` 的 `items`、`key()` 与可选 `id_for()` 必须在定义加载时稳定可枚举；
  不能依赖用户输入、时间或随机值。这一功能是静态批量展开，不是运行时扩图。
- 已发布任务的步骤 ID 是持久化实例中的恢复契约。拓扑或 ID 的语义变化必须发布
  新的 `TaskDefinition.version`，不能修改历史版本。

例如保险保障检视可写成“并行收集 → 六维扇出 → 并行报告”的流水线，而最终产物仍保留
`collect-general`、`analyze-life`、`customer-report` 等历史 ID。

### 4.2 WorkflowCatalog：完整任务的启动期装配

`TaskRegistration` 将一张 `TaskDefinition` 与其 `SkillBinding` 打包。应用启动期把多个
注册项交给 `WorkflowCatalog`，再用 `create_engine(repository)` 创建可复用
`WorkflowEngine`：

- Catalog 只在创建第一台 Engine 前允许注册；之后冻结，避免运行中修改定义或 Handler；
- 创建 Engine 前会校验每个 `WorkflowStep.skill + skill_version` 都能在目录中精确解析；
- Workflow Convergence 必须声明没有后继、不可跳过的唯一 `result_step_id`，并声明
  `result_model`；每个非 Human 主 Evaluator 都必须有一个明确的 Human
  `escalation_evaluator`；
- Task 输入、Workflow 正式结果、Skill 输入和 Skill 输出都会执行启动期 Schema 审计，
  拒绝模型可见的 `Any`、裸字典和开放对象；输出虽然不是模型本轮生成的参数，但会成为
  后续 WorkflowAgent 的依赖快照，因此不能绕过相同合同边界；
- AI Evaluator 必须声明稳定的 `EvaluationRubric`，Tool Schema 和 Runtime 会共同拒绝
  未声明、重复或缺失的必填评分维度；
- Catalog 会递归计算 Skill、Dispatch 所有候选和 Subworkflow 内部的最高
  `SideEffectLevel`，并与当前有效 `max_side_effect_level` 比较；定义作者显式允许
  `WRITE` 或 `IRREVERSIBLE` 时，框架只记录并放行，不提供补偿；
- Definition 和 Skill 的重复键会被拒绝，防止装配顺序静默覆盖；
- Catalog 不持久化定义，也不替代 `TaskInstance.definition_version` 的恢复语义。部署升级
  时仍必须保留所有活动/历史实例需要的定义与 Skill 版本。

这层仅减少领域服务的样板代码。它不增加运行时动态注册能力，也不改变业务核心不得
导入 DeerFlow/FastAPI 的边界。

### 4.3 Subworkflow：持久化任务树

Pipeline 的
`.subworkflow(..., handoff_mode=SubworkflowHandoffMode.MAPPER, mapper_name="map-review")`
会编译成
`WorkflowStep(kind=SUBWORKFLOW, subworkflow=SubworkflowCallDefinition(...))`。调用定义内部
用 `target: SubworkflowRef` 固定 child 精确版本，并用 `handoff` 固定 `MAPPER` 或 `LLM`；
两项都没有运行时猜测或旧形状兼容。当全部依赖完成时，
引擎不会进入 Python 递归调用，而会：

1. 使用公共业务投影构造父输入和任务快照，不把 `__workflow_parent__` 交给 Mapper 或模型；
2. `MAPPER` 调用当前父 Workflow 局部 Registry，`LLM` 才调用
   `WorkflowAgent.prepare_subworkflow()` 的唯一控制 Tool；
3. 两条路径都归一成 `SubworkflowHandoffDecision`，并用 child 精确
   `TaskDefinition.normalize_input()` 校验完整 `child_input`；
4. 用目标定义的 `workflow_namespace`，以及继承自父任务的 `task_domain`、owner、
   subject、thread、root ID 和深度创建独立 child；
5. 在业务输入校验完成后写入只读的 `__workflow_parent__` 元数据；
6. 在一次 `TaskRepository.attach_children()` 事务中写入父步骤的 child ID 并创建 child；
7. 用持久化 task ID 的迭代队列首次推进 child，再把 child 状态投影回父步骤。

`MAPPER` 与 `LLM` 必须显式互斥，不支持失败回退。Mapper 只获得业务快照、直接依赖、
冻结记忆和获准传递的迭代反馈，不得执行外部副作用或填写任务树身份；它明确返回
`REQUEST_INPUT` 才进入交互。异常、错误返回类型、child Model 拒绝和 child 创建失败都
保存为真实 Subworkflow Step 的 `WorkflowFailure`。Node 新 iteration 和 Workflow 新 Run
会重新 preparation；同轮补充输入回答后也用最新业务输入重跑当前策略。

未配置 Workflow Convergence 的 `COMPLETED` child 以 `output_data` 作为父步骤结果。
配置了 Workflow Convergence 时，父步骤最先创建的是逻辑
`CONVERGENCE_SUPERVISOR`；Supervisor 为每个 iteration 创建独立 `WORKFLOW_RUN`，用
`result_step_id` 取值并通过 `result_model` 校验，只有 accepted Run 的正式
`result_data` 才回写父步骤。Run 不使用普通 `parent_task_id`，但仍属于同一
`root_task_id`、同一深度，并通过 `supervisor_task_id` 出现在任务树中。

child 等待输入、评价、确认、暂停或阻塞时，
父步骤为 `WAITING_CHILD`；父任务不会复制 child 的交互信息。任何答案和确认都必须带
child 的 `task_id` 精确调用 `advance()`。

子流程深度默认最多 16 层，单次 `advance()` 默认最多传播 128 次任务转换；两者可在
`WorkflowEngine` 构造或调用 `advance(max_task_transitions=...)` 时收紧。超过转换上限会
显式抛出 `WorkflowStateError`，调用方可以稍后从已持久化快照继续，绝不会自动重放
外部副作用。

### 4.4 Dispatch：Selector、Confirmation 和单目标派发

`WorkflowStep(kind=DISPATCH)` 的 `DispatchDefinition.candidates` 是声明期固定白名单；
每项候选精确指向一个 Skill 或子工作流版本。Dispatch 只会选出一个目标，不负责并行分支、
Join 或多路结果聚合。

`selector` 与 `confirmation` 都是必填字段。`selector` 的执行方式为：

- `RULE`：通过 `DispatchRuleRegistry` 运行 Python Rule，完全不调用 LLM；
- `LLM`：跳过 Rule，让当前 Workflow 的 LLM 从全部声明候选中选择；
- `RULE_AND_LLM`：先运行 Rule，再让 LLM 从 Rule 允许的子集中选择。即使 Rule 只留下一个
  候选，也仍执行 LLM，这样模式名称和运行成本不会因数据碰巧唯一而变化。

Rule 返回 `DispatchRuleResult(allowed_candidate_ids, recommended_candidate_id)`。
`allowed_candidate_ids` 是硬约束；空集合、重复或未知 ID、落在允许集外的推荐都会在 LLM
或目标 Handler 执行前失败。Rule 可用 `confirmation_prompt` 根据受检
`dependency_outputs` 生成本次人工选择文本；`DispatchCoordinator` 不会从该文本解析候选。
包含 LLM 的模式只绑定一个候选 ID 为当前合法枚举的 Dispatch Tool，并关闭并行 Tool Call。

`DispatchCoordinator` 会把信号归约为唯一结论或歧义：Rule 推荐、LLM 合法选择，或者二者
一致的推荐都可以形成唯一结论；`RULE_AND_LLM` 中双方选择不同目标属于歧义。歧义不是简单
按候选数量判断，例如 Rule 在多个合法候选中明确推荐一个时仍然是唯一结论。

`confirmation` 独立决定是否让用户参与：`ALWAYS` 总是创建选择交互；
`WHEN_AMBIGUOUS` 只在没有唯一结论时创建；`NEVER` 遇到歧义会保存完整决定现场并创建
强类型 `WorkflowFailure`。调用方以
`WorkflowInteractionResponse(selected_candidate_id=candidate_id)` 精确选择，而且不能绕过
Rule 的合法集合。最终合法集合、Rule/LLM 推荐、归约状态和选择保存在
`StepExecution.dispatch_decision`；同一个 Node iteration 恢复时复用冻结选择，不重新调用
Rule 或 LLM。选择 Skill 后由该 Dispatch 步骤执行；选择 Subworkflow 后复用原子 child
附着路径。

### 4.5 统一交互与任务焦点

`get_pending_interactions(task_id, owner_id=..., task_domain=...,
include_task_tree=True)` 是 API、Tool 和 UI 的统一读取入口。传入父或 child 均会先在
owner 与任务领域的交集内定位受管任务树；返回值中的每项都携带实际等待节点的
`task_id`，因此不会把 child 的答案投递到父任务。

使用 `respond_to_interaction(task_id, owner_id=..., task_domain=...,
interaction_id=..., response=...)` 或带同样 owner/domain 条件的
`advance(interaction_responses={interaction_id: response})` 精确回答：

- `WorkflowInteractionResponse(input_patch=...)`：只解决这一个追问；同一步骤存在多项追问时，
  全部解决后才恢复为 `PENDING`；
- `WorkflowInteractionResponse(approved=...)`：完成或拒绝确认，不重跑 Handler；
- `WorkflowInteractionResponse(selected_candidate_id=...)`：只能选择 Dispatch 持久化允许集中的候选。
- `WorkflowInteractionResponse(review=...)`：只回答当前 HumanEvaluator 的
  `candidate_revision`；旧 Candidate 的延迟回答会被拒绝。`revise` 必须提供非空
  `instructions`，`reject` 会使当前 Loop 失败。

第一次成功消费会把 `WorkflowInteractionResponse` 的 JSON 模式结果去除 `None` 字段、
递归排序键并以固定分隔符编码，再把 SHA-256 写入
`WorkflowInteraction.resolved_response_fingerprint`。交互记录不复制回答正文；后续相同
ID、相同指纹属于幂等重放，直接返回当前快照，不再次合并输入、提交确认、应用 Dispatch
选择、递增 revision 或调度下游。相同 ID、不同指纹属于决定冲突；`CANCELLED` 仍然拒绝。
如果两个请求都先读到 `PENDING`，CAS 失败方只重读一次权威快照并复核指纹，只有另一方
已经提交完全相同回答时才转成幂等成功。

`advance()` 只接受按 `interaction_id` 组织的 `interaction_responses`；不提供旧式的批量
输入、确认或路由选择参数，因此一次答复不会误恢复同一任务的其他等待步骤。

任务焦点属于宿主导航状态，不属于 DAG。`set_focus(task_id, owner_id, task_domain, scope_id)`
先校验 owner 与 task_domain 后保存指针；`get_focus()`、`clear_focus()` 和
`get_focused_interactions()` 支持切换/读取。默认引擎
使用内存焦点仓储，生产部署应在 `WorkflowCatalog.create_engine(..., focus_repository=SqlTaskFocusRepository(...))`
注入 SQL 实现；迁移 `0003_workflow_task_focuses` 创建对应表。SQL 焦点写入使用以
`(owner_id, task_domain, scope_id)` 为冲突目标的原子 upsert，因此并发首次设置同一焦点不会暴露唯一约束
错误，最终值遵循最后一次成功写入。SQL Repository 的创建和焦点写入均返回独立的 Pydantic
快照，不依赖宿主把 `async_sessionmaker` 配置为 `expire_on_commit=False`。

## 5. 状态机

### 5.1 任务状态

| 状态 | 产生方式 | 含义 |
| --- | --- | --- |
| `READY` | `start()` 或 `resume()` | 可由下一次 `advance()` 推进 |
| `RUNNING` | 引擎启动推进，或仍有运行步骤 | 存在在途/尚未写回结果的执行观察点 |
| `EVALUATING` | Candidate 已持久化且 Evaluator 已取得 lease | 评价与 Producer 是两个独立执行阶段 |
| `WAITING_EXTERNAL_EVALUATION` | ExternalEvaluator 请求已持久化 | 等待带当前 Candidate 围栏的外部回调 |
| `WAITING_INPUT` | 有步骤请求输入 | 等待结构化补丁 |
| `WAITING_CONFIRMATION` | 有步骤请求确认 | 等待批准或拒绝 |
| `WAITING_REVIEW` | HumanEvaluator 正在展示当前 Candidate | 接受、带改进意见进入下一 iteration，或拒绝 |
| `WAITING_SELECTION` | Dispatch 等待当前用户确认或改选 | 展示 `pending_interactions`，以精确 interaction ID 提交候选 |
| `WAITING_CHILD` | 有子流程步骤尚未终态 | child 是唯一交互目标，父任务等待其状态变化 |
| `SUSPENDED` | `suspend()` | 显式暂停，不能直接推进 |
| `BLOCKED` | 无其他可归类状态 | 依赖或恢复状态须诊断 |
| `COMPLETED` | 无步骤或全部成功结束 | 终态 |
| `CANCELLED` | `cancel()` | 终态 |
| `FAILED` | 有步骤失败或确认被拒绝 | 终态 |

直接任务和 `WORKFLOW_RUN` 的汇总由步骤状态计算；`CONVERGENCE_SUPERVISOR` 没有步骤，
它的状态由 `workflow_loop` 直接决定。汇总会优先保留失败和实际在途执行，并区分
`EVALUATING`、外部等待、人工 Review、确认、输入、Dispatch 和 child 屏障。终态上的
`advance()` 和 `cancel()` 均不会再次运行 Handler 或 Evaluator。

### 5.2 步骤状态

通常的转换是：

    PENDING -> RUNNING -> COMPLETED（无 Convergence，或 Candidate 被接受并确认）
                       -> WAITING_INPUT
                       -> EVALUATING
                       -> WAITING_CONFIRMATION
                       -> WAITING_REVIEW
                       -> WAITING_EXTERNAL_EVALUATION
                       -> WAITING_SELECTION
                       -> WAITING_CHILD
                       -> FAILED

    WAITING_INPUT --全部关联交互收到 input_patch--> PENDING
    WAITING_CONFIRMATION --交互批准--> COMPLETED
    WAITING_CONFIRMATION --交互拒绝--> FAILED
    WAITING_REVIEW --accept + 当前 candidate_revision--> 可选确认或 COMPLETED
    WAITING_REVIEW --revise + 当前 candidate_revision--> 当前 Node 下一 iteration
    WAITING_REVIEW --reject + 当前 candidate_revision--> FAILED
    WAITING_EXTERNAL_EVALUATION --合法回调--> 继续评价归约
    WAITING_SELECTION --交互选择--> PENDING
    WAITING_CHILD --child COMPLETED--> COMPLETED
    WAITING_CHILD --child FAILED/CANCELLED--> FAILED

- 每次调度前 `attempts` 加一，`started_at` 只记录首次启动；
- `WAITING_INPUT` 仅在该步骤的精确交互回答全部到齐时重设为 `PENDING`；不带答案的
  `advance()` 不会重跑 Handler 或更换 interaction ID；它保留当前 iteration 和
  `continuation_state`，但会从 Python Handler 入口重新调用，因为旧协程已经结束；
- Producer 和 Evaluator 分别使用 execution/evaluation ID 与 lease。有效 lease 不会被
  重复认领；lease 过期后的恢复按持久化阶段收敛，业务异常不会自动技术重试；
- `SKIPPED` 只能由显式声明 `WorkflowStep.allow_skip=True` 的普通 `SKILL` 产生：
  模型必须通过当前唯一 Tool 显式返回 `skip`，`WorkflowEngine` 再次核验定义后把
  步骤提交为 `SKIPPED`。零 Tool Call 永远是协议错误；默认会在 Handler 执行前进行
  最多两次修复调用，第三次协议尝试仍失败才进入 `FAILED`。
  `StepAgentMode.DISABLED`、`DISPATCH` 与 `SUBWORKFLOW` 都不允许开启 `allow_skip`，
  确定性条件分支应使用 Rule-only Dispatch 或独立节点。
- 下游会把 `SKIPPED` 和 `COMPLETED` 都视为依赖已满足。模型请求同时包含
  `dependency_outputs` 与 `dependency_statuses`，因此汇总步骤能明确区分“已执行但
  输出为空”和“没有执行”，不需要从空对象猜测状态。

### 5.3 普通 SKILL 节点与 Convergence

`StepAgentMode.REQUIRED` 的一次 Body 执行分为 WorkflowAgent 参数准备和 Handler
执行两个阶段；`DISABLED` 从 Handler 开始。Handler 正常返回后，是否进入评价由静态
`WorkflowStep.convergence` 决定：

```text
节点依赖全部满足
  ↓
WorkflowAgent 准备当前节点的结构化决定
  ├─ REQUEST_INPUT
  │    └─ Handler 不执行
  │         └─ WAITING_INPUT
  │
  ├─ SKIP
  │    └─ 仅 allow_skip=True 时允许
  │         └─ Handler 不执行
  │              └─ SKIPPED
  │
  └─ EXECUTE
       ↓
     校验 prepared_input
       ↓
     Handler 完整执行一次并返回
       ├─ SkillNeedsInput
       │    └─ 保存 continuation_state → WAITING_INPUT
       │
       ├─ SkillCandidate（未配置 Convergence）
       │    └─ 可选 Confirmation → COMPLETED / FAILED
       │
       ├─ SkillCandidate（已配置 Convergence）
       │    └─ CANDIDATE_READY → EVALUATING
       │         ├─ ACCEPT       → 可选 Confirmation → COMPLETED / FAILED
       │         ├─ ITERATE      → 保存反馈 → 当前 Node 下一 iteration
       │         ├─ NEEDS_HUMAN → WAITING_REVIEW
       │         ├─ External 等待 → WAITING_EXTERNAL_EVALUATION
       │         └─ FAIL         → FAILED
       │
       └─ 异常、超时或执行契约错误
            └─ FAILED
```

`REQUEST_INPUT`、`SKIP` 都发生在 Handler 之前，Handler 不会被调用。Handler
返回 `SkillNeedsInput` 则表示本次调用已经结束；用户补充输入后从 Handler 入口重新调用，
不是恢复旧 Python 调用栈，但 `continuation_state`、已合并输入和 iteration number 都会
保留。等待期间的暂存状态不会投影到 `TaskInstance.output_data`，已经发生的外部操作也
不会自动回滚。

Evaluator 接收规范化 Candidate、当前 revision、输入、依赖输出和上一轮
`IterationFeedback`，但拿不到 Repository 或 Engine 状态迁移方法。`ITERATE` 只重做当前
Node；如果需要重做多个 Node，必须先提取为 Subworkflow，并使用 Workflow Convergence。
Convergence 与 Confirmation 同时存在时固定“先评价，接受后再确认”。

`ConvergencePolicy.pass_feedback_to_producer` 默认开启，只控制下一轮生产侧上下文，不
控制持久化和评价侧。关闭 Node 开关后，Engine 会同时把显式 `iteration_feedback` 设为
外层已获准反馈或 `None`，并从交给 Handler 的任务深拷贝中删去当前 Node 的反馈和评价
文字、旧 Candidate 以及对应的已解决 Review 请求，避免 Handler 绕过开关；Repository
中的 `IterationRecord`、`LoopExecution`、`WorkflowInteraction` 和 `EvaluationOutcome`
不变。关闭 Workflow 开关后，Supervisor 创建的新 `WORKFLOW_RUN` 不写
`workflow_feedback`，但 Supervisor 自己仍保留完整反馈供下一次评价和审计。

如果节点使用 `StepAgentMode.DISABLED`，则跳过 WorkflowAgent 准备阶段，直接执行
固定 Handler。Dispatch 和 Subworkflow 分别使用 `WAITING_SELECTION` 和
`WAITING_CHILD`；它们也可以在各自 `WorkflowStep` 上配置 Node Convergence，但 Dispatch
的最终选择在同一个 Node iteration 中保持冻结，Subworkflow 的每轮 child 都单独保留。
交互字段对应关系另见 [3.3 交互屏障](#33-交互屏障)。

## 6. WorkflowEngine 的公开操作

| 方法 | 作用 |
| --- | --- |
| `start()` | 按 workflow_namespace 中的定义创建并持久化带 task_domain 的 `READY` 快照，不执行 Handler |
| `get()` | owner + task_domain 范围内读取；不存在或越界时返回 `None` |
| `list()` | owner + task_domain 必填；可按 subject/thread 交集筛选 |
| `list_page()` | 使用 `TaskListCursor` 按更新时间和 ID 稳定分页 |
| `get_task_tree()` | 从任意节点返回根及受管后代，根任务排在第一位 |
| `get_pending_interactions()` | 读取一个任务或整棵受管树的统一待答交互投影 |
| `respond_to_interaction()` | 以稳定 interaction ID 精确投递输入、确认或选择，并推进任务 |
| `get_pending_external_evaluations()` | 读取当前任务或受管树中仍等待回调的 External 请求，不重复发送 |
| `submit_external_evaluation()` | 以 evaluation/component ID、Candidate revision 和请求指纹提交幂等回调 |
| `advance()` | 迭代推进可达 child 与父级回写；可通过 `interaction_responses` 批量精确接收持久化交互答案 |
| `set_focus()` / `get_focus()` / `clear_focus()` | 按 owner + task_domain + 宿主 scope 保存、读取或清除当前任务焦点 |
| `get_focused_interactions()` | 读取当前焦点任务树的统一待答交互投影 |
| `suspend()` | 原子暂停非终态任务及所有未终态受管后代 |
| `resume()` | 只解除指定任务暂停，设为 `READY`；child 必须显式恢复 |
| `cancel()` | 原子取消任务及所有未终态受管后代；终态调用幂等 |

`subject_id` 和 `thread_id` 用于筛选。普通 `SUBWORKFLOW` 调用边同时带
`parent_task_id` 与 `parent_step_id`；Workflow Convergence 的内部 Run 则通过
`supervisor_task_id + workflow_iteration` 建立血缘。两类受管关系都会进入任务树、自动
回写和生命周期传播，内部 `WORKFLOW_RUN` 默认不会出现在普通任务列表中。
同一 owner、线程或主体可以同时拥有多个活动任务；宿主/UI 通过独立的
`TaskFocusRepository` 显式切换焦点，而不会让导航状态改变工作流执行快照。

## 7. advance() 的波次调度

一次推进的主要路径：

    调用方 -> Engine.advance(task_id, owner_id, task_domain, interaction_responses?)
             -> Repository.get(task_id, owner_id, task_domain)
             -> 精确消费交互答复 / 恢复合法 lease
             -> 按 DIRECT、CONVERGENCE_SUPERVISOR、WORKFLOW_RUN 分流
             -> 执行 ready Body / 原子附着 child 或 Workflow Run
             -> 持久化 Candidate，再以独立 evaluation lease 评价
             -> 用 task-ID 队列推进 child、Supervisor 和父级回写
             -> 返回 TaskInstance

主序列如下：

1. 以 `task_id + owner_id` 读取任务；终态直接返回，暂停任务抛 `WorkflowStateError`；
2. 用任务保存的精确定义版本取得 DAG；缺失版本直接报告配置错误，不改写任务快照；
3. 精确消费 Input、Review、Confirmation 或 Dispatch 交互；旧 Candidate revision 和不同
   回答指纹会被拒绝；
4. 如果任务是 `CONVERGENCE_SUPERVISOR`，预留根/局部 iteration，原子创建本轮
   `WORKFLOW_RUN`；否则在最多 `max_waves=32` 个波次中找出处于 `PENDING`、本次未尝试且依赖已
   `COMPLETED` 或 `SKIPPED` 的步骤；
5. 将同波 `SUBWORKFLOW` 节点及其 child 在 `attach_children()` 中原子附着，将同波
   Skill 标为 `RUNNING` 并写入 execution lease 后持久化；
6. 用 `asyncio.gather(..., return_exceptions=True)` 将同波 Skill 交给执行器；默认执行器按共享
   配额限流，并对每项执行应用声明的超时；
7. 通过 fenced commit 写回 `SkillNeedsInput` 或 `SkillCandidate`。Candidate 先进入暂存
   和 `IterationRecord`，不会直接解锁下游；
8. 对配置 Convergence 的 Candidate 认领独立 evaluation lease，按 Rule/AI/Human/
   External/Composite 结果接受、等待、失败或创建下一 iteration；
9. 以持久化 task ID 队列继续推进 child、内部 Run、Supervisor 和父级，直到输入、评价、
   确认、child、失败、完成或波次/任务转换边界。

调度规则：

- 同波会同时提交给执行器，但默认执行器每台 Engine 最多真正运行 8 个 Handler；同步 Handler
  默认在线程池运行，异步 Handler 在事件循环运行，这都不是跨进程并行；
- 下游只能看到已完成的直接依赖输出，无法读取同波兄弟的中间结果；
- `attempted` 只在本次 `advance()` 生效，防止没有新输入时忙等；
- `WAITING_INPUT` 不立即阻断独立分支，但不带答案的调用不会重新调度该等待步骤；
  `WAITING_CHILD` 不会复制 child 交互，等待 External、确认、Review、失败和完成会在
  本波后形成稳定屏障；
- `max_waves` 限制本调用跨越的依赖层数，不是 Handler 技术重试次数；若预算
  耗尽但后续仍可调度，任务状态为 `READY`，而不是 `BLOCKED`。
- `max_task_transitions` 限制一次调用跨多少个持久化任务；它与
  `ConvergencePolicy.max_iterations`、根 `loop_budget.max_total_iterations` 彼此独立。

确认处理规则：

- `WorkflowInteractionResponse(approved=True)`：提交已通过评价的暂存 Candidate，不重跑
  Handler 或 Evaluator；
- `approved=False`：步骤或 Workflow Loop 变 `FAILED`；
- 目标不存在、不在等待确认或 interaction ID 不匹配：抛 `WorkflowStateError`。

## 8. Repository、审计与乐观并发

### 8.1 跨后端契约

| 方法 | 不变量 |
| --- | --- |
| `create(task)` | 原子创建，保留初始 revision；重复 ID 抛 `TaskConflictError` |
| `get(task_id, owner_id)` | owner 范围内读取；不存在和 owner 不匹配均为 `None` |
| `get_many(task_ids, owner_id)` | 一次 owner 范围批量读取已知 ID；不存在或无权项不出现在返回映射 |
| `list_tree(root_task_id, owner_id)` | 按 root 定向读取单棵任务树；按 depth、创建时间和 ID 稳定排序 |
| `save(task, expected_revision)` | 以 `(id, owner_id, revision)` CAS；成功后 revision 加一 |
| `attach_children(parent, children)` | 原子保存父快照并创建普通/iteration child；逐项核对父步骤、`parent_iteration`、根任务与深度 |
| `attach_workflow_run(supervisor, run)` | 原子保存 Supervisor 并创建当前 iteration 唯一 Run；核对 `IterationRecord.child_task_id` |
| `save_many(tasks)` | 以每项当前 revision 为 CAS，在一个事务传播树级状态 |
| `renew_execution_leases()` / `commit_execution_outcome()` | 批量续租 Producer，并以 execution token 围栏提交结果 |
| `renew_evaluation_lease()` / `commit_evaluation_outcome()` | 续租 Evaluator，并以 evaluation ID、component 和 Candidate revision 围栏提交 |
| `list(owner_id, subject_id, thread_id)` | owner 必填；可选条件交集；按更新时间和 ID 倒序 |
| `list_page(..., cursor)` | 使用 `(updated_at, id)` seek cursor，按更新时间和 ID 倒序返回有限一页 |

`None` 在列表筛选中表示“不加筛选条件”，不是筛选数据库 NULL。`list_page()` 的 cursor
指向上一页最后一项；下一页只读取更早的 `(updated_at, id)`，不会因深页 OFFSET 扫描而退化。
Repository 返回独立快照，调用方不能通过修改返回对象绕过 `save()`。Repository 不提供删除、
自动冲突合并或审计事件读取 API。

### 8.2 内存与 SQL 实现

| 维度 | `InMemoryTaskRepository` | `SqlTaskRepository` |
| --- | --- | --- |
| 存储 | 进程内字典 | SQLite/PostgreSQL 的两张表 |
| 并发 | 一把 `asyncio.Lock` | SQL 条件 UPDATE |
| 隔离 | 每次存取深拷贝 | ORM 行重建为 Pydantic 快照 |
| 持久性 | 进程退出即丢失 | 跨重启/实例保留 |
| 审计 | 无 | 创建和每次成功保存均追加事件 |
| 场景 | 测试、memory 后端 | 持久化部署 |

内存锁是进程内单锁，而非 per-task 锁，不能协调多进程或多实例。

### 8.3 SQL 当前快照与审计快照

`business_workflow_tasks` 保存当前权威状态。`payload_json` 保存完整 `TaskInstance` 的 JSON；
物化列保存 ID、任务名、定义版本、owner、关联范围、树谱系、执行身份、状态、revision
和时间。除了 owner+subject/thread 与 owner+root 索引，还使用三类唯一约束：普通 child
以 `(owner, domain, parent_task_id, parent_step_id)` 唯一；循环 child 再加入
`parent_iteration`；内部 Run 以 `(owner, domain, supervisor_task_id,
workflow_iteration)` 唯一。前两类使用按 `parent_iteration IS NULL / IS NOT NULL` 分开的
partial unique index，避免 SQL 对 NULL 的唯一语义放过重复普通 child。

`business_workflow_task_events` 是追加式审计表：

- `create()` 生成 `created` 事件，revision 为 `-1 → 初始 revision`；
- 成功 `save()` 生成 `state_changed` 事件；
- 每条事件保存目标 revision 的完整快照、状态和摘要；
- `summary` 优先取 `task.error`，再取暂停原因；
- CAS 未命中不会生成事件。

`TaskInstance.model_dump(mode="json")` 把时间和枚举转为 JSON 值；
`TaskInstance.model_validate()` 在读取时恢复领域类型。读取路径会用关键物化列覆盖
payload 中的 owner、状态、revision、关联范围和时间。

Repository 会把 `task_name`、定义版本、owner、task domain、父子/根谱系、执行身份、
Supervisor/Run 血缘和创建时间当作创建期不可变字段。内存与 SQL 的所有普通保存、批量
保存和 lease commit 都会先与当前权威快照比较；调用方不能通过修改 payload 或 Model
对象把任务迁移、改挂或伪装成另一类运行。

### 8.4 CAS 的实际范围

    调用方 A、B 都读到 revision = 7
    A 使用 expected_revision = 7 保存 -> 成功，得到 revision = 8
    B 使用 expected_revision = 7 保存 -> TaskConflictError

SQL 的条件更新等价于：

    UPDATE business_workflow_tasks
    SET revision = :expected_revision + 1, ...
    WHERE id = :task_id
      AND owner_id = :owner_id
      AND revision = :expected_revision

CAS 防止旧快照**静默覆盖**新状态；Producer 与 Evaluator 还使用各自 lease 和提交围栏，
避免过期 worker 提交到新的 execution 或 Candidate。它们仍不承诺全局单飞或外部系统的
恰好一次执行；冲突后不会自动重放 Handler，因为自动重放可能重复外部操作。

SQL 在同一 Session/事务中提交当前快照和对应事件。`create()` 的提交异常当前统一
包装为 `TaskConflictError`；`save()` 的条件更新未命中也会包装为该异常。
`save()` 的其他提交异常则按原异常向上抛出，调用方不应把所有数据库故障都当作并发
冲突处理。

## 9. 所有者隔离、安全与恢复边界

`owner_id` 是每次读写必须携带的范围键：

- `get()` 将“不存在”和“owner 不匹配”统一为 `None`；
- 引擎的 `_load_required()` 将两者统一为相同 `KeyError`；
- `save()` 的 CAS WHERE 条件包含 owner；
- `list()` 总是从 owner 条件开始。

任务 ID 是定位符，不是授权凭据。不过 Repository 仅比较传入字符串；认证、权限和
可信 owner 解析必须由上层实现。

| 场景 | 当前行为 | 上层仍需负责 |
| --- | --- | --- |
| Handler 异常 | 同波其他 Handler 仍收尾；步骤和任务失败 | 恢复/补偿 |
| Handler 所在进程崩溃 | execution lease 停止续期；后续恢复把过期执行收敛为失败，并把相关 effect 标为结果未知 | 外部系统对账、人工恢复 |
| Evaluator 所在进程崩溃 | evaluation lease 停止续期；后续恢复按 `on_evaluator_error` 转人工或失败 | Provider 对账 |
| 暂停/取消时仍有 Handler | 不保证中止已经进入线程或外部系统的调用；晚到提交被 lease/CAS 围栏拒绝 | 处理已发生的外部操作 |
| 重复并发 `advance()` | CAS 防丢写 | 单飞、幂等、外部锁 |
| 高风险 Skill | Catalog 校验 Loop 允许等级；effect ledger 记录 iteration 身份和请求指纹 | 确认、授权、业务幂等与补偿 |

Producer 和 Evaluator 各自有持久化 lease 与 heartbeat，结果提交还要核对 execution/
evaluation ID 和 Candidate revision。lease 解决的是“过期 worker 不得覆盖新状态”，不是
外部系统的 exactly-once。当前模块仍没有跨进程强制取消、自动业务对账、自动补偿或副作用
重放；过期 Producer 也不会被当作技术重试自动执行一遍。

## 10. 当前领域接入与数据库生命周期

工作流核心不反向导入宿主应用或 DeerFlow。当前领域接入在保险垂直模块：

1. `business_platform.integrations.deerflow.runtime` 获取已初始化的 session factory；
2. factory 为空时选择 `InMemoryTaskRepository`，否则选择 `SqlTaskRepository`；
3. `business_platform.verticals.insurance.service` 为业务操作构建引擎并传入 owner/customer/thread；
4. `business_platform.verticals.insurance.coverage_review.workflow` 注册收集、六个并行维度和报告 Skill，
   并构造 DAG；
5. 方案推荐 V12 注册一份 9 节点主 Workflow、6 节点客观方案 Subworkflow 和 5 节点
   主观调整 Subworkflow。主 Workflow 通过两个明确的 MAPPER 调用边传递强类型快照；
   客观方案最多收敛 3 个完整 Run，主观调整最多收敛 5 个完整 Run，旧
   `insurance-plan-pricing-convergence` 和 `CoveragePricingResult` 已退出当前 Catalog；
6. 客户档案服务以完整文档和版本提交正式事实；纯只读保障检视在提交成功后显式刷新根
   `memory_context`、取消旧资料交互并从新快照重算，不把档案伪装成任务 `input_patch`；
7. Lead Agent 每个垂直服务只调用一个 Gateway Tool，服务自己的 `ServiceAgent` 再从局部
   Capability 中选择完整 Handler 或 Workflow，Workflow Node 不会直接暴露给 Lead。

因此模块可以由 API、Agent Tool 或领域服务调用；对话和任务焦点仍属于宿主应用/UI。

工作流表由本包迁移
`business_platform/persistence/migrations/versions/0001_business_schema.py` 创建；
`business_platform.persistence.models` 导入 ORM 行模型，使它们进入本包自己的
`Base.metadata`。`bootstrap_business_schema(engine)` 使用独立的
`business_alembic_version` 版本表升级这些表；仓储本身只接收已装配的
`async_sessionmaker`。

本次 Convergence 改造采用数据库断代：直接修改既有 Alembic 基线中的任务树和 effect
表结构，没有新增从旧业务库升级到新结构的 migration，也不会读取旧 Review payload。
新代码只支持从空业务数据库创建 schema。若数据库曾运行旧基线，即使 revision 字符串
相同，Alembic 也不会重新执行已经标记完成的文件，必须先清空并按当前基线重建；不要把
这种情况当作 Repository 运行时兼容问题处理。

## 11. 接入新领域：最小配方

1. 为每个能力定义稳定的名称、版本和 Handler；
2. 用 `workflow()` / `WorkflowStep` 声明稳定依赖；复用完整任务时使用 `subworkflow()`；
3. 在领域服务中注册定义/Handler 并选择 Repository；
4. 用可信 owner 创建任务，在用户回合中调用 `advance()`；
5. 将 `WorkflowInteraction` 转换成 UI/Agent 的追问、Review、确认或选择；External
   Evaluator 另行接入核心回调；
6. 需要质量循环时，先决定是单 Node 还是整个 Workflow，并声明 Evaluator、预算、
   `SideEffectLevel` 上限以及人工升级入口。

下面的最小结构示例假设代码运行在一个异步函数中：

    from pydantic import BaseModel, ConfigDict, Field

    from business_platform.workflows import (
        InMemoryTaskRepository,
        SkillDefinition,
        SkillExecutionContext,
        SkillCandidate,
        WorkflowAgentDefinition,
        WorkflowCatalog,
        bind_skill,
        skill,
        task_registration,
        workflow,
    )

    class GreetingTaskInput(BaseModel):
        model_config = ConfigDict(extra="forbid")
        name: str | None = Field(default=None, min_length=1)

    class NameSkillInput(BaseModel):
        model_config = ConfigDict(extra="forbid")
        name: str = Field(min_length=1)

    class GreetingSkillInput(BaseModel):
        model_config = ConfigDict(extra="forbid")
        message: str = Field(min_length=1)

    def store_llm_output(
        context: SkillExecutionContext,
    ) -> SkillCandidate:
        return SkillCandidate(output=context.prepared_input)

    definition = workflow(
        name="greeting",
        workflow_namespace="tutorial",
        version="1",
        agent=WorkflowAgentDefinition(
            system_prompt=(
                "你负责问候语工作流。缺少 name 时必须请求输入；资料齐全后只调用"
                "当前唯一 Tool，并按照 arguments Schema 生成结果。"
            )
        ),
        input_model=GreetingTaskInput,
    ).step(
        "collect",
        skill("collect-name"),
        description="取得用户姓名；缺少 name 时请求用户补充。",
    ).step(
        "greet",
        skill("make-greeting"),
        after="collect",
        description="根据已确认姓名生成问候语。",
    ).build()

    registration = task_registration(
        definition,
        bind_skill(
            SkillDefinition(
                name="collect-name",
                version="1",
                description="取得用户姓名；缺少资料时返回 request_input。",
                input_model=NameSkillInput,
            ),
            store_llm_output,
        ),
        bind_skill(
            SkillDefinition(
                name="make-greeting",
                version="1",
                description="在 arguments.message 中生成完整问候语。",
                input_model=GreetingSkillInput,
            ),
            store_llm_output,
        ),
    )
    engine = WorkflowCatalog((registration,)).create_engine(
        repository=InMemoryTaskRepository(),
        model_factory=model_factory,
    )

    task = await engine.start(
        workflow_namespace="tutorial",
        task_domain="tutorial",
        task_name="greeting",
        owner_id=owner_id,
    )
    task = await engine.advance(
        task.id,
        owner_id=owner_id,
        task_domain="tutorial",
    )

避免以下误用：

- 在 Handler 内直接改 `context.task` 后期待自动落库；
- 将版本字符串当作可排序的语义版本；
- 假定 `InputRequest.path` 会自动写入任务输入；
- 手工创建带 `parent_step_id` 的 child，或假定仅有 `parent_task_id` 会触发自动调度；
- 在没有幂等和补偿策略时自动重放高副作用 Handler。

## 12. 调试与维护清单

| 想观察的行为 | 推荐断点 |
| --- | --- |
| DAG 校验 | `models.py::TaskDefinition.validate_graph` |
| Catalog / Evaluator 引用校验 | `catalog.py::WorkflowCatalog._validate_registration` |
| 就绪步骤 | `engine.py::WorkflowEngine._ready_steps` |
| Node iteration 预留与耗尽 | `engine.py::WorkflowEngine._reserve_iteration` / `_apply_loop_exhaustion` |
| Candidate 评价与归约 | `engine.py::WorkflowEngine._advance_one_evaluation` / `_apply_evaluation_dispatch` |
| Workflow Run 创建/回写 | `engine.py::WorkflowEngine._advance_supervisor` |
| External 回调围栏 | `engine.py::WorkflowEngine.submit_external_evaluation` |
| 持久化/CAS | `engine.py::WorkflowEngine._save` |
| Producer / Evaluator lease commit | `repository.py::TaskRepository.commit_execution_outcome` / `commit_evaluation_outcome` |
| effect 意图复用 | `effects.py::TaskEffectLedger.begin` |
| SQL 事件 | `persistence.py::SqlTaskRepository._event` |

修改模块或接入新领域前，请确认：

- [ ] 历史任务所需定义版本仍会被注册；
- [ ] 子流程引用精确版本，且没有跨定义调用环；
- [ ] 每个步骤都有匹配名称/版本的 Handler；
- [ ] 所有调用传入可信 `owner_id`；
- [ ] 用户回答已由领域层正确映射为 `input_patch`；
- [ ] Convergence 的 Evaluator、人工升级入口、结果契约和预算均已装配；
- [ ] `max_iterations` 按“包含第一份 Candidate”计算，没有把它误当额外重试次数；
- [ ] 高副作用操作具备幂等、确认、取消和补偿策略；
- [ ] 冲突后调用方会重新读取并作出业务决策；
- [ ] 当前数据库按本次断代要求从空库基线创建，没有尝试恢复旧 Review payload。

## 13. 术语表

| 术语 | 含义 |
| --- | --- |
| DAG | 有向无环图；此处表示步骤依赖 |
| 波次 | 一次 `advance()` 中同时启动的一批就绪步骤 |
| 稳定屏障 | 等待输入、人工/外部评价、确认、child、失败、完成或无可运行步骤后的状态 |
| owner | 任务数据的强制范围键，不是认证实现本身 |
| subject | 与任务关联的领域对象，例如客户 |
| 暂存输出 | 尚未提交到 `output_data` 的 `StepExecution.output` |
| Candidate | Producer 本轮生成、尚未通过 Evaluator 和可选确认的候选结果 |
| Node Convergence | `WorkflowStep.convergence`；每次只重做当前 Node |
| Workflow Convergence | `TaskDefinition.convergence`；Supervisor 为每轮创建独立 Workflow Run |
| iteration | 一次 Body 产生 Candidate 并被评价的业务轮次；不等于技术 attempt |
| Candidate revision | 人工/外部回答使用的单调编号，防止旧 Candidate 的迟到结果被应用 |
| execution lease | Producer 在途执行及结果提交的围栏 |
| evaluation lease | Evaluator 在途执行及结果提交的围栏 |
| CAS | 以 revision 条件保存的 Compare-And-Swap，防止旧快照覆盖新快照 |
| 审计快照 | `business_workflow_task_events` 中记录的目标 revision 完整状态 |
