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
          /        |         \
 DefinitionRegistry SkillRegistry TaskRepository
                                  /            \
                 InMemoryTaskRepository  SqlTaskRepository
                                              /           \
                     business_workflow_tasks（当前）  business_workflow_task_events（审计）

它**不负责**：

- 聊天循环、HTTP 服务、LangGraph 图、后台队列或主动唤醒；
- 身份认证、owner 身份解析和权限判断；
- 自动重试、补偿、租约、单飞或恰好一次执行；
- 输出 Schema 校验、工具授权和副作用强制拦截。输入由 `input_model` 执行 Pydantic
  运行时校验，Handler 超时由默认执行器实施。

这个边界使用户回合可以在“等待输入”或“等待确认”时结束。主 Agent 可处理其他任务，
随后在另一回合重新读取同一个任务并调用 `advance()`；不会保留一个长期运行的
Python 协程来占据对话。

## 2. 文件地图与阅读顺序

| 文件 | 职责 | 推荐入口 |
| --- | --- | --- |
| `__init__.py` | 稳定的公开导入面 | 领域代码应从这里导入 |
| `models.py` | 数据契约、枚举、DAG 校验 | `TaskDefinition`、`TaskInstance` |
| `pipeline.py` | 声明式阶段 Builder，编译静态 DAG | `workflow()`、`WorkflowPipeline` |
| `catalog.py` | 启动期完整任务装配 | `TaskRegistration`、`WorkflowCatalog` |
| `registry.py` | 定义/Handler 的版本注册表 | `DefinitionRegistry`、`SkillRegistry` |
| `errors.py` | 跨协作者共享的状态迁移与模型协议异常 | `WorkflowStateError`、`WorkflowAgentProtocolError` |
| `control.py` | 步骤状态、交互和任务汇总归约 | `TaskStateController` |
| `routing.py` | 受控 Router 的 Rule、建议和选择 | `RouterCoordinator` |
| `orchestration.py` | 子任务树创建、回写和失败传播 | `TaskTreeOrchestrator` |
| `agent.py` | 每个定义独立的 LLM、消息记录、Tool scope 与参数复核 | `WorkflowAgent` |
| `execution.py` | LLM 预处理加 Handler 限流、超时与可替换执行器 | `AgentStepExecutor` |
| `engine.py` | 工作流公开门面和跨任务波次队列 | `WorkflowEngine.advance()` |
| `repository.py` | 异步仓储契约与内存实现 | `TaskRepository` |
| `persistence.py` | ORM 行模型和 SQL 仓储 | `SqlTaskRepository` |
| `README.md` | 快速概览 | 本文的精简入口 |

最容易理解实现的顺序是 `models.py → registry.py → control.py / routing.py /
orchestration.py / execution.py → engine.py → repository.py → persistence.py`：先理解数据与
局部迁移，再看协调门面，最后看存储。

`WorkflowEngine` 保留既有方法签名与任务 ID 队列，但不再直接承载所有细节：它将内存状态
归约交给 `TaskStateController`，将 Router 交给 `RouterCoordinator`，将 child 生命周期交给
`TaskTreeOrchestrator`，将 LLM 预处理和 Handler 调用交给 `WorkflowStepExecutor`，并只通过 `TaskRepository` 写入
快照。四个内部协作者均不反向导入 Engine，因此依赖方向保持单向。

## 3. 数据模型：定义与实例严格分离

### 3.1 静态定义层

| 类型 | 关键字段 | 当前代码实际保证 |
| --- | --- | --- |
| `TaskDefinition` | `name`、`version`、`steps`、`input_model` | DAG 合法；根任务、交互补丁与 child handoff 共用 Pydantic 输入契约 |
| `WorkflowStep` | `id`、`kind`、Skill 或 `subworkflow`、`depends_on`、`agent_mode` | 描述一个节点、直接依赖及普通 Skill 是否必须经过 LLM |
| `SkillDefinition` | 名称/版本、`input_model`、工具/副作用/超时元数据 | 生成 Tool Schema，并提供服务端 Pydantic Validator |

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
`ConfigDict(frozen=True)` 禁止替换模型顶层字段；`input_model` 保存 Python Model 类，
其 JSON Schema 在需要时重新生成，而 `output_schema` 等字典字段仍是可变对象。应用层
应把已发布 Definition 及其嵌套元数据都视为不可修改的版本化配置。

### 3.2 运行时实例层

| 类型 | 内容 | 主要写入者 |
| --- | --- | --- |
| `TaskInstance` | owner、定义版本、输入/输出、步骤快照、任务树谱系、统一交互记录、错误、revision | 引擎经 Repository 保存 |
| `StepExecution` | 单步状态、次数、暂存输出、追问/确认/选择的交互 ID、child ID/状态、错误和时间 | `advance()` |
| `WorkflowInteraction` | 一项追问、确认或选择的稳定 ID、可展示请求、状态和时间 | 引擎经 `TaskInstance.interactions` 保存 |
| `WorkflowTaskFocus` | owner 在宿主 `scope_id` 中选中的实际 task ID | `TaskFocusRepository` |
| `SkillExecutionContext` | Handler 可读的任务、输入、直接依赖输出、execution ID 与 effect ledger 快照 | 引擎 |
| `SkillExecutionResult` | Handler 的结构化正常返回 | Handler |
| `WorkflowStepExecution` | 可选 Agent 决定、原生 Tool Call 消息与 Handler 结果 | `WorkflowStepExecutor` |

输出被有意拆成两层：

- `StepExecution.output` 是**暂存输出**；即使步骤等待输入或确认也会保留；
- `TaskInstance.output_data[step_id]` 是**已提交输出**；只有步骤变为
  `COMPLETED` 后才写入。

`SkillExecutionContext` 在调度前深拷贝。Handler 修改 `context.task`、
`context.input_data` 或 `context.dependency_outputs` 不会直接改写持久化任务；
Handler 必须返回 `SkillExecutionResult`。

`TaskInstance.parent_task_id + parent_step_id` 是引擎管理的调用边；`root_task_id` 和
`depth` 让树查询、深度配额和生命周期传播无需递归读取整个 JSON payload。旧快照中
只有 `parent_task_id` 的记录继续表示业务关联，不会被误认为子流程调用。

### 3.3 交互屏障

| Handler 返回 | 步骤状态 | 调用方下一步 |
| --- | --- | --- |
| 只有 `output` | `COMPLETED` | 使用输出，可推进后继步骤 |
| `input_requests` 非空 | `WAITING_INPUT` | 读取 `WorkflowInteraction`，以 `input_patch` 精确回答 |
| `confirmation_request` 非空 | `WAITING_CONFIRMATION` | 读取 `WorkflowInteraction`，以 `approved` 精确回答 |
| `review_request` 非空 | `WAITING_REVIEW` | 以当前 `reviewed_revision` 提交 `accept` 或带意见的 `revise` |
| 多种屏障同时存在 | 按 Input、Confirmation、Review 顺序 | Handler 不应同时返回多种屏障 |
| 异常、缺 Skill、错误返回类型 | `FAILED` | 读取错误并执行业务恢复 |

`InputRequest.path` 是稳定的“类 JSON Pointer”标识，但引擎不解释它。领域层要把用户
回答转换成嵌套字典；`_deep_merge()` 只递归合并两个字典，列表、标量和类型变化的
值由补丁整体替换。

`WorkflowInteraction.id` 由任务 ID、步骤 ID、类别、尝试次数和请求序号以 UUIDv5 确定性
生成。它既写入 `TaskInstance.interactions`，也被 `StepExecution.interaction_ids` 精确关联；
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
`SkillExecutionResult`（或其子类）。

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
解析，并在日志中记录参数类型、长度以及 `JSONDecodeError` 的 `msg`、`line`、
`column`、`position`；不会记录原始 malformed arguments。协议修复消息进一步缩小为
固定的“Tool arguments JSON 解析失败”和错误位置，不向模型回显业务正文或解析错误
文案。该只读解析只服务于诊断，解析结果不会被修复、持久化或提升为可信 Tool Call。

普通 REQUIRED Skill 的准备与执行使用两个顺序但互不占用的预算：

- `SkillDefinition.agent_timeout_seconds` 包围 `WorkflowAgent.prepare_step()` 的首次
  模型调用和全部协议修复；
- `SkillDefinition.handler_timeout_seconds` 只在合法 `EXECUTE` 决定产生后包围
  `execute_prepared_step()`；DISABLED Skill 只使用该预算；
- 模型准备超时抛 `WorkflowAgentPreparationTimeoutError`，通过属性、异常链、Engine
  结构化日志和持久化错误字符串保留脱敏的 `last_protocol_error`；
- 默认三次尝试中，前两次均为 Tool JSON 解码错误且第三次被模型总预算取消时，文案为
  “Tool JSON 连续无效，第三次修复因总时限取消”；Handler 超时才抛
  `SkillExecutionTimeoutError`；
- 恢复扫描无法知道失联进程停在哪个阶段，因此 REQUIRED 的最长恢复窗口为两个预算之
  和，DISABLED 仅为 Handler 预算。

普通 Skill request payload 不复制已经绑定在唯一 Tool parameters 中的 input Schema；
Subworkflow child input Schema 也只存在于控制 Tool。`TaskInstance.agent_messages` 继续
保存完整审计内容，但模型侧历史使用只读投影：旧 user 请求仅保留步骤/attempt/revision
文字指令，旧 Tool args 仅保留 `action/reason`。最新 `input_data`、
`dependency_outputs` 和完整 `revision_feedback` 只由当前 request payload 提供，避免旧
业务快照与当前事实竞争。

Router 与 Subworkflow 当前只能使用 `REQUIRED`，各自的唯一控制 Tool 同样强制
`tool_choice` 并关闭并行调用。`WorkflowCatalog.create_engine()` 可接收执行策略或
自定义执行器；普通 Skill 的两个独立预算由上述默认 `AgentStepExecutor` 实施。

默认执行器会将同步 Handler 卸载至线程池，异步 Handler 保留在事件循环。这样阻塞同步计算
不会卡住整个工作流循环，但 Python 无法安全终止已经开始的线程；超时后任务不会重试，Handler
仍须为外部 I/O 配置自身超时并确保幂等。`REQUIRED` 的 `input_model` 由
`WorkflowAgent` 校验，`DISABLED` 则要求其空对象可通过校验；`output_schema`、
`allowed_tools`、`side_effect` 和 `max_attempts`
仍是上层策略元数据：本模块尚不执行输出 Schema 校验、退避重试、次数限制或副作用拦截。

### 4.1 声明式 Pipeline：开发期便利层

`WorkflowPipeline` 是开发期 Builder，不是另一套运行时模型。`parallel()`、`serial()`
和 `fan_out()` 最终都会生成既有的 `WorkflowStep`，`build()` 再返回普通
`TaskDefinition`；因此 Engine、Repository、版本恢复和 SQL payload 都不因使用 DSL
而改变。

- 阶段名只在构建定义时存在。`after="collect"` 会展开为该阶段全部步骤 ID；
  直接引用步骤 ID 也仍然有效。
- Builder 只允许依赖此前声明的步骤或阶段，重复阶段/步骤 ID 会在启动期失败；
  `TaskDefinition.validate_graph()` 继续负责最终的全图无环校验。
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
- Definition 和 Skill 的重复键会被拒绝，防止装配顺序静默覆盖；
- Catalog 不持久化定义，也不替代 `TaskInstance.definition_version` 的恢复语义。部署升级
  时仍必须保留所有活动/历史实例需要的定义与 Skill 版本。

这层仅减少领域服务的样板代码。它不增加运行时动态注册能力，也不改变业务核心不得
导入 DeerFlow/FastAPI 的边界。

### 4.3 Subworkflow：持久化任务树

Pipeline 的
`.subworkflow("review", "common", "coverage-review", after="collect")` 会编译成
`WorkflowStep(kind=SUBWORKFLOW, subworkflow=SubworkflowRef(...))`。当全部依赖完成时，
引擎不会进入 Python 递归调用，而会：

1. 由父 `WorkflowAgent` 根据 child 的 `TaskDefinition.input_model` 生成并校验显式
   handoff，不复制父任务的完整输入；
2. 用目标定义的 `workflow_namespace`，以及继承自父任务的 `task_domain`、owner、
   subject、thread、root ID 和深度创建独立 child；
3. 在业务输入校验完成后写入只读的 `__workflow_parent__` 元数据；
4. 在一次 `TaskRepository.attach_children()` 事务中写入父步骤的 child ID 并创建 child；
5. 用持久化 task ID 的迭代队列首次推进 child，再把 child 状态投影回父步骤。

`COMPLETED` child 的 `output_data` 是父 `StepExecution.output` 与
`TaskInstance.output_data[step_id]` 的深拷贝来源。child 等待输入、确认、暂停或阻塞时，
父步骤为 `WAITING_CHILD`；父任务不会复制 child 的交互信息。任何答案和确认都必须带
child 的 `task_id` 精确调用 `advance()`。

子流程深度默认最多 16 层，单次 `advance()` 默认最多传播 128 次任务转换；两者可在
`WorkflowEngine` 构造或调用 `advance(max_task_transitions=...)` 时收紧。超过转换上限会
显式抛出 `WorkflowStateError`，调用方可以稍后从已持久化快照继续，绝不会自动重放
外部副作用。

### 4.4 Router：规则、LLM 建议和用户选择

`WorkflowStep(kind=ROUTER)` 的 `RouterDefinition.candidates` 是声明期固定白名单；每项
候选精确指向一个 Skill 或子工作流版本。`RouterRuleRegistry` 在启动期按名称注册 Python
Rule，Rule 返回 `RouterRuleResult(allowed_candidate_ids, recommended_candidate_id)`，
引擎会拒绝未声明、未允许或空允许集。Rule 还可以返回可选 `selection_prompt`，根据
受检 `dependency_outputs` 为本次 `RouterSelectionRequest` 生成动态展示文本；
`RouterCoordinator` 不会从该文本解析或执行候选，未提供时继续使用静态
`RouterDefinition.prompt`。

当前 Workflow 的 LLM 通过仅含候选白名单的 Router Tool 生成建议。引擎只会将仍在 Rule
允许集内的建议作为推荐；被拒绝的建议同样持久化到 `RouterDecision`，但不获得执行权。

Router 默认 `require_confirmation=True`，会进入 `WAITING_SELECTION` 并创建持久化
`WorkflowInteraction`。调用方必须读取该交互并以
`WorkflowInteractionResponse(selected_candidate_id=candidate_id)` 精确确认或改选。最终选择、
候选版本、Rule 结果和 LLM 输入一起保存在 `StepExecution.router_decision`。选择 Skill 后由
该 Router 步骤直接执行；选择子工作流则复用第二阶段的原子 child 附着路径。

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
- `WorkflowInteractionResponse(selected_candidate_id=...)`：只能选择 Router 持久化允许集中的候选。

第一次成功消费会把 `WorkflowInteractionResponse` 的 JSON 模式结果去除 `None` 字段、
递归排序键并以固定分隔符编码，再把 SHA-256 写入
`WorkflowInteraction.resolved_response_fingerprint`。交互记录不复制回答正文；后续相同
ID、相同指纹属于幂等重放，直接返回当前快照，不再次合并输入、提交确认、应用 Router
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
| `WAITING_INPUT` | 有步骤请求输入 | 等待结构化补丁 |
| `WAITING_CONFIRMATION` | 有步骤请求确认 | 等待批准或拒绝 |
| `WAITING_REVIEW` | 有步骤等待接受候选或提出修改 | 接受当前 revision，或沿静态反馈边回退 |
| `WAITING_SELECTION` | Router 等待当前用户确认或改选 | 展示 `pending_interactions`，以精确 interaction ID 提交候选 |
| `WAITING_CHILD` | 有子流程步骤尚未终态 | child 是唯一交互目标，父任务等待其状态变化 |
| `SUSPENDED` | `suspend()` | 显式暂停，不能直接推进 |
| `BLOCKED` | 无其他可归类状态 | 依赖或恢复状态须诊断 |
| `COMPLETED` | 无步骤或全部成功结束 | 终态 |
| `CANCELLED` | `cancel()` | 终态 |
| `FAILED` | 有步骤失败或确认被拒绝 | 终态 |

`_refresh_summary_status()` 的优先级是：全部 `COMPLETED/SKIPPED`、任一
`FAILED`、任一 `RUNNING`、任一 `WAITING_SELECTION`、任一 `WAITING_CHILD`、任一
`WAITING_CONFIRMATION`、任一 `WAITING_REVIEW`、存在输入请求、最后才是 `BLOCKED`。终态上的 `advance()` 和
`cancel()` 均不会再次运行 Handler。

### 5.2 步骤状态

通常的转换是：

    PENDING -> RUNNING -> COMPLETED
                       -> WAITING_INPUT
                       -> WAITING_CONFIRMATION
                       -> WAITING_REVIEW
                       -> WAITING_SELECTION
                       -> WAITING_CHILD
                       -> FAILED

    WAITING_INPUT --全部关联交互收到 input_patch--> PENDING
    WAITING_CONFIRMATION --交互批准--> COMPLETED
    WAITING_CONFIRMATION --交互拒绝--> FAILED
    WAITING_REVIEW --accept + 当前 revision--> COMPLETED
    WAITING_REVIEW --revise + 当前 revision--> 固定目标及受影响后代 PENDING
    WAITING_SELECTION --交互选择--> PENDING
    WAITING_CHILD --child COMPLETED--> COMPLETED
    WAITING_CHILD --child FAILED/CANCELLED--> FAILED

- 每次调度前 `attempts` 加一，`started_at` 只记录首次启动；
- `WAITING_INPUT` 仅在该步骤的精确交互回答全部到齐时重设为 `PENDING`；不带答案的
  `advance()` 不会重跑 Handler 或更换 interaction ID；
- `RUNNING` 不会被自动重试；一次后续 `advance()` 发现它已超过该 Skill 声明的时限时，会
  将其收敛为 `FAILED`，绝不会再次调用 Handler；
- `SKIPPED` 只能由显式声明 `WorkflowStep.allow_skip=True` 的普通 `SKILL` 产生：
  模型必须通过当前唯一 Tool 显式返回 `skip`，`WorkflowEngine` 再次核验定义后把
  步骤提交为 `SKIPPED`。零 Tool Call 永远是协议错误；默认会在 Handler 执行前进行
  最多两次修复调用，第三次协议尝试仍失败才进入 `FAILED`。
  `StepAgentMode.DISABLED`、`ROUTER` 与 `SUBWORKFLOW` 都不允许开启 `allow_skip`，
  确定性条件分支应使用 Router 或独立节点。
- 下游会把 `SKIPPED` 和 `COMPLETED` 都视为依赖已满足。模型请求同时包含
  `dependency_outputs` 与 `dependency_statuses`，因此汇总步骤能明确区分“已执行但
  输出为空”和“没有执行”，不需要从空对象猜测状态。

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
| `advance()` | 迭代推进可达 child 与父级回写；可通过 `interaction_responses` 批量精确接收持久化交互答案 |
| `set_focus()` / `get_focus()` / `clear_focus()` | 按 owner + task_domain + 宿主 scope 保存、读取或清除当前任务焦点 |
| `get_focused_interactions()` | 读取当前焦点任务树的统一待答交互投影 |
| `suspend()` | 原子暂停非终态任务及所有未终态受管后代 |
| `resume()` | 只解除指定任务暂停，设为 `READY`；child 必须显式恢复 |
| `cancel()` | 原子取消任务及所有未终态受管后代；终态调用幂等 |

`subject_id` 和 `thread_id` 用于筛选。只有 `SUBWORKFLOW` 原子创建、同时带
`parent_task_id` 与 `parent_step_id` 的边才会建立调用、自动回写及生命周期传播。
同一 owner、线程或主体可以同时拥有多个活动任务；宿主/UI 通过独立的
`TaskFocusRepository` 显式切换焦点，而不会让导航状态改变工作流执行快照。

## 7. advance() 的波次调度

一次推进的主要路径：

    调用方 -> Engine.advance(task_id, owner_id, task_domain, interaction_responses?)
             -> Repository.get(task_id, owner_id, task_domain)
             -> 精确消费交互答复 / 保存任务 RUNNING
             -> 找到 ready Skill / Subworkflow 步骤
             -> 原子附着 child，或保存 Skill 的 RUNNING 状态
             -> 并发调用同波 Skill，并写回结果
             -> 用 task-ID 队列推进新 child、回写父步骤，保存稳定快照
             -> 返回 TaskInstance

算法精确如下：

1. 以 `task_id + owner_id` 读取任务；终态直接返回，暂停任务抛 `WorkflowStateError`；
2. 用任务保存的精确定义版本取得 DAG；缺失版本直接报告配置错误，不改写任务快照；
3. 处理输入补丁和确认决定，将任务标为 `RUNNING` 并通过 CAS 保存；
4. 在最多 `max_waves=32` 个波次中，找出处于 `PENDING`、本次未尝试且依赖已
   `COMPLETED` 或 `SKIPPED` 的步骤；
5. 将同波 `SUBWORKFLOW` 节点及其 child 在 `attach_children()` 中原子附着，将同波
   Skill 标为 `RUNNING` 后持久化；
6. 用 `asyncio.gather(..., return_exceptions=True)` 将同波 Skill 交给执行器；默认执行器按共享
   配额限流，并对每项执行应用声明的超时；
7. 写回 Skill 结果，或把 child 的稳定状态投影回父步骤；
8. 以持久化 task ID 队列继续首次推进 child，并在 child 状态变化后重新检查父 DAG；
9. 到输入、确认、child、失败、完成或波次边界时保存稳定快照。

调度规则：

- 同波会同时提交给执行器，但默认执行器每台 Engine 最多真正运行 8 个 Handler；同步 Handler
  默认在线程池运行，异步 Handler 在事件循环运行，这都不是跨进程并行；
- 下游只能看到已完成的直接依赖输出，无法读取同波兄弟的中间结果；
- `attempted` 只在本次 `advance()` 生效，防止没有新输入时忙等；
- `WAITING_INPUT` 不立即阻断独立分支，但不带答案的调用不会重新调度该等待步骤；
  `WAITING_CHILD` 不会复制 child 交互，等待确认、Review、失败和完成会在本波后阻断
  下一波；
- `max_waves` 限制本调用跨越的依赖层数，不实施 `SkillDefinition.max_attempts`；若预算
  耗尽但后续仍可调度，任务状态为 `READY`，而不是 `BLOCKED`。

确认处理规则：

- `confirmations[step_id] is True`：提交该步骤已暂存的输出，不重跑 Handler；
- 值为假：步骤变 `FAILED`，错误文本为 `user rejected confirmation`；
- 目标不存在或不在等待确认：抛 `WorkflowStateError`。

## 8. Repository、审计与乐观并发

### 8.1 跨后端契约

| 方法 | 不变量 |
| --- | --- |
| `create(task)` | 原子创建，保留初始 revision；重复 ID 抛 `TaskConflictError` |
| `get(task_id, owner_id)` | owner 范围内读取；不存在和 owner 不匹配均为 `None` |
| `get_many(task_ids, owner_id)` | 一次 owner 范围批量读取已知 ID；不存在或无权项不出现在返回映射 |
| `list_tree(root_task_id, owner_id)` | 按 root 定向读取单棵任务树；按 depth、创建时间和 ID 稳定排序 |
| `save(task, expected_revision)` | 以 `(id, owner_id, revision)` CAS；成功后 revision 加一 |
| `attach_children(parent, children)` | 原子保存带 child ID 的父快照，并创建全部 child；每个 child 必须被父步骤以相同 ID 引用，且根任务与深度连续 |
| `save_many(tasks)` | 以每项当前 revision 为 CAS，在一个事务传播树级状态 |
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
物化列保存 ID、任务名、定义版本、owner、关联范围、树谱系、状态、revision 和时间。
除了 owner+subject/thread 索引外，还有 owner+root 索引以及 `(owner, parent_task_id,
parent_step_id)` 唯一索引；前者服务 `list_tree()`，后者保证一个父步骤最多附着一个 child。

`business_workflow_task_events` 是追加式审计表：

- `create()` 生成 `created` 事件，revision 为 `-1 → 初始 revision`；
- 成功 `save()` 生成 `state_changed` 事件；
- 每条事件保存目标 revision 的完整快照、状态和摘要；
- `summary` 优先取 `task.error`，再取暂停原因；
- CAS 未命中不会生成事件。

`TaskInstance.model_dump(mode="json")` 把时间和枚举转为 JSON 值；
`TaskInstance.model_validate()` 在读取时恢复领域类型。读取路径会用关键物化列覆盖
payload 中的 owner、状态、revision、关联范围和时间。

实现细节：`_instance()` 不会用物化列覆盖 payload 中的 `task_name` 与
`definition_version`；`save()` 也不会更新任务名、定义版本、owner 或创建时间的
物化列。调用方应把这些创建元数据当作不可变值，而不要通过修改任务快照来“迁移”它们。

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

CAS 防止旧快照**静默覆盖**新状态；它不提供任务租约、单飞、全局锁或恰好一次
Handler 执行。冲突后不会自动重读/重试/合并，因为自动重放可能重复外部副作用。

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
| Handler 中崩溃 | 步骤已持久化为 `RUNNING`；后续 `advance()` 超过声明时限会标失败，不会重试 | 对账、租约/心跳、人工恢复 |
| 暂停/取消时仍有 Handler | 不主动中止；晚到保存 CAS 冲突 | 处理已发生的副作用 |
| 重复并发 `advance()` | CAS 防丢写 | 单飞、幂等、外部锁 |
| 高风险 Skill | 执行器会应用声明超时，可读取 `side_effect` 等元数据 | 确认、授权、补偿 |

持久化 `RUNNING` 既提供可观察性，也让下一次 `advance()` 能按照步骤固定的超时边界收敛
遗留执行。不过它不是分布式 lease：`_ready_steps()` 不会自动重试 `RUNNING` 步骤，当前模块
仍没有 heartbeat、跨进程取消、自动对账或副作用重放机制。

## 10. 当前领域接入与数据库生命周期

工作流核心不反向导入宿主应用或 DeerFlow。当前领域接入在保险垂直模块：

1. `business_platform.integrations.deerflow.runtime` 获取已初始化的 session factory；
2. factory 为空时选择 `InMemoryTaskRepository`，否则选择 `SqlTaskRepository`；
3. `business_platform.verticals.insurance.service` 为业务操作构建引擎并传入 owner/customer/thread；
4. `business_platform.verticals.insurance.coverage_review.workflow` 注册收集、六个并行维度和报告 Skill，
   并构造 DAG；
5. 领域服务根据更新后的客户档案形成 `input_patch`，再调用 `advance()`。

因此模块可以由 API、Agent Tool 或领域服务调用；对话和任务焦点仍属于宿主应用/UI。

工作流表由本包迁移
`business_platform/persistence/migrations/versions/0001_business_schema.py` 创建；
`business_platform.persistence.models` 导入 ORM 行模型，使它们进入本包自己的
`Base.metadata`。`bootstrap_business_schema(engine)` 使用独立的
`business_alembic_version` 版本表升级这些表；仓储本身只接收已装配的
`async_sessionmaker`。

## 11. 接入新领域：最小配方

1. 为每个能力定义稳定的名称、版本和 Handler；
2. 用 `workflow()` / `WorkflowStep` 声明稳定依赖；复用完整任务时使用 `subworkflow()`；
3. 在领域服务中注册定义/Handler 并选择 Repository；
4. 用可信 owner 创建任务，在用户回合中调用 `advance()`；
5. 将 `WorkflowInteraction` 转换成 UI/Agent 的追问、确认或选择；
6. 为状态、并发和副作用添加回归测试。

下面的最小结构示例假设代码运行在一个异步函数中：

    from pydantic import BaseModel, ConfigDict, Field

    from business_platform.workflows import (
        InMemoryTaskRepository,
        SkillDefinition,
        SkillExecutionContext,
        SkillExecutionResult,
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
    ) -> SkillExecutionResult:
        return SkillExecutionResult(output=context.prepared_input)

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

## 12. 调试、测试与维护清单

| 想观察的行为 | 推荐断点 |
| --- | --- |
| DAG 校验 | `models.py::TaskDefinition.validate_graph` |
| 版本解析 | `registry.py::DefinitionRegistry.get` |
| 就绪步骤 | `engine.py::WorkflowEngine._ready_steps` |
| child 创建/回写 | `engine.py::WorkflowEngine._new_child_task` / `_reconcile_children` |
| 持久化/CAS | `engine.py::WorkflowEngine._save` |
| Handler 结果映射 | `engine.py::WorkflowEngine.advance` 的 gather 后循环 |
| SQL 事件 | `persistence.py::SqlTaskRepository._event` |

在 `backend` 目录运行工作流契约测试：

    PYTHONPATH=. uv run pytest tests/test_workflow_runtime.py -q

当前测试验证定义期环拒绝、独立 async 步骤并发及汇合、等待输入后的暂停/恢复/补丁、
以及 owner 隔离。保险领域的内存端到端示例在
`backend/tests/test_insurance_coverage_workflow.py`。新增确认分支、SQL 路径、CAS
冲突、崩溃恢复或高副作用策略时，应补充专门测试。

修改模块或接入新领域前，请确认：

- [ ] 历史任务所需定义版本仍会被注册；
- [ ] 子流程引用精确版本，且没有跨定义调用环；
- [ ] 每个步骤都有匹配名称/版本的 Handler；
- [ ] 所有调用传入可信 `owner_id`；
- [ ] 用户回答已由领域层正确映射为 `input_patch`；
- [ ] 高副作用操作具备幂等、确认、取消和补偿策略；
- [ ] 冲突后调用方会重新读取并作出业务决策；
- [ ] 新 ORM 结构有 Alembic 迁移；
- [ ] 新状态和边界条件有回归测试。

## 13. 术语表

| 术语 | 含义 |
| --- | --- |
| DAG | 有向无环图；此处表示步骤依赖 |
| 波次 | 一次 `advance()` 中同时启动的一批就绪步骤 |
| 稳定屏障 | 等待输入、等待确认、失败、完成或无可运行步骤后的状态 |
| owner | 任务数据的强制范围键，不是认证实现本身 |
| subject | 与任务关联的领域对象，例如客户 |
| 暂存输出 | 尚未提交到 `output_data` 的 `StepExecution.output` |
| CAS | 以 revision 条件保存的 Compare-And-Swap，防止旧快照覆盖新快照 |
| 审计快照 | `business_workflow_task_events` 中记录的目标 revision 完整状态 |
