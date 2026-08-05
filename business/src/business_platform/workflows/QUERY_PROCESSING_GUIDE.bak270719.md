# 从一次 Query 到可恢复工作流：后台处理与 Lead Agent 说明

本文整理两类紧密相关的问题：

1. 一条用户 Query 在 DeerFlow 后台如何被处理；
2. 当 Query 触发持久化工作流时，工作流如何跨多轮对话推进；
3. Lead Agent 的代码位于哪里，以及它在上述流程中的职责。

本文以 Gateway 接收到聊天请求的路径为例。普通 Query 和业务工作流并不是同一件事：
**每轮消息都会进入 Lead Agent，但不是每轮消息都会进入
business_platform.workflows.WorkflowEngine。**

## 1. 先建立一个直观模型

可以把这三个组件理解为不同的角色：

| 组件 | 通俗理解 | 主要职责 |
| --- | --- | --- |
| Gateway / Worker | 接待与执行人员 | 接收一轮请求，创建 Run，管理流式响应 |
| Lead Agent | 对话协调员 | 理解用户意图、选择工具、组织自然语言追问和最终回复 |
| WorkflowEngine | 可恢复的业务流程管理员 | 保存任务进度，按 DAG 调度业务步骤，在需要输入或确认时停下 |

因此，WorkflowEngine 不会替代对话 Agent。它既不理解用户原话，也不直接生成
自然语言回复；它返回的是结构化任务状态。Lead Agent 再把该状态变成用户看得懂的
回答或追问。

~~~mermaid
flowchart LR
    U["用户发来一条消息"] --> G["Gateway 创建本次 Run"]
    G --> A["Lead Agent 理解意图和上下文"]
    A -->|普通问答| R["流式返回自然语言回复"]
    A -->|选择业务 Tool| I["领域服务，例如 InsuranceService"]
    I --> W["WorkflowEngine"]
    W --> P["保存并推进 TaskInstance"]
    P --> I
    I --> A
    A --> R
~~~

## 2. 一条普通 Query 的后台路径

以浏览器或 API 发起的流式请求为例，常见入口是
POST /api/threads/{thread_id}/runs/stream。

### 2.1 Gateway 创建 Run

#### 对照代码

- HTTP 流式入口：[stream_run()](../../../../backend/app/gateway/routers/thread_runs.py#L424)
- Run 的创建和后台任务启动：[start_run()](../../../../backend/app/gateway/services.py#L407)
- Agent 工厂的解析：[resolve_agent_factory()](../../../../backend/app/gateway/services.py#L193)

Gateway 的 stream_run() 会先检查当前用户是否有该 thread_id 的访问权，然后调用
start_run()：

1. 创建 RunRecord，初始状态为 pending；
2. 将 HTTP 输入转换为 LangChain 的消息对象；
3. 准备模型、线程、用户、思考模式和子 Agent 等运行配置；
4. 将已认证的用户身份放入运行上下文；
5. 用 asyncio.create_task() 启动后台 run_agent()；
6. 立即建立 SSE 响应，把事件持续返回客户端，而不等待模型执行完成。

入口函数的关键部分如下：

~~~python
@router.post("/{thread_id}/runs/stream")
async def stream_run(thread_id: str, body: RunCreateRequest, request: Request) -> StreamingResponse:
    bridge = get_stream_bridge(request)
    run_mgr = get_run_manager(request)
    record = await start_run(body, thread_id, request)

    return StreamingResponse(
        sse_consumer(bridge, record, request, run_mgr),
        media_type="text/event-stream",
        ...
    )
~~~

同一个线程通常会保留 LangGraph checkpoint，因此下一轮消息可看到此前消息、摘要和
Agent 状态。每一轮仍会创建新的 Run，但它们可以共享该线程的对话上下文。

### 2.2 Worker 执行 Agent 图

run_agent() 在后台执行下列工作：

1. 将 Run 标记为 running；
2. 读取执行前 checkpoint，以便某些中断策略可回滚；
3. 将 thread_id、run_id、认证用户和 AppConfig 放进 LangGraph Runtime.context；
4. 创建 Lead Agent，附加 checkpointer、store 和 RunJournal；
5. 调用 agent.astream(graph_input, ...) 执行 LangGraph 图；
6. 将模型 token、状态更新和工具事件发布到 StreamBridge，再由 SSE 发送给客户端；
7. 最后将 Run 记录为 success、error 或 interrupted，并发送结束事件。

其中第 4 步不是把三个对象放进同一个字段，而是有两层绑定：

- RunJournal 同时放进 Runtime.context 的内部键和 LangChain callbacks，供中间件写审计
  事件、供回调记录模型调用与生命周期；
- checkpointer 和 store 在 Agent 创建后赋给 Agent 图本身；同时 store 也会放进
  LangGraph Runtime。

对应的核心代码如下：

~~~python
runtime_ctx = _build_runtime_context(thread_id, run_id, config.get("context"), ctx.app_config)
if journal is not None:
    runtime_ctx["__run_journal"] = journal
_install_runtime_context(config, runtime_ctx)
runtime = Runtime(context=cast(Any, runtime_ctx), store=store)
config.setdefault("configurable", {})["__pregel_runtime"] = runtime

if journal is not None:
    config.setdefault("callbacks", []).append(journal)

runnable_config = RunnableConfig(**config)
if ctx.app_config is not None and _agent_factory_supports_app_config(agent_factory):
    agent = agent_factory(config=runnable_config, app_config=ctx.app_config)
else:
    agent = agent_factory(config=runnable_config)

if checkpointer is not None:
    agent.checkpointer = checkpointer
if store is not None:
    agent.store = store
~~~

#### 对照代码

Worker 的完整入口是 [run_agent()](../runtime/runs/worker.py#L180)。最重要的是下面
两处：先调用 Agent 工厂创建图，再调用 astream() 执行图。

~~~python
runnable_config = RunnableConfig(**config)
if ctx.app_config is not None and _agent_factory_supports_app_config(agent_factory):
    agent = agent_factory(config=runnable_config, app_config=ctx.app_config)
else:
    agent = agent_factory(config=runnable_config)

...

async for chunk in agent.astream(
    graph_input,
    config=runnable_config,
    stream_mode=single_mode,
):
    await bridge.publish(run_id, sse_event, serialize(chunk, mode=single_mode))
~~~

可直接设置断点的位置：

- RunJournal 注入 Runtime 与 callbacks：[worker.py#L283](../runtime/runs/worker.py#L283)、
  [worker.py#L294](../runtime/runs/worker.py#L294)
- Agent 工厂调用：[worker.py#L316](../runtime/runs/worker.py#L316)
- checkpointer / store 绑定：[worker.py#L332](../runtime/runs/worker.py#L332)
- 首次图流式调用：[worker.py#L379](../runtime/runs/worker.py#L379)

### 2.3 Lead Agent 的正常循环

Lead Agent 的典型工作方式是：

~~~text
模型判断
  -> 可选地发起 Tool Call
  -> 工具执行并返回 ToolMessage
  -> 模型读取工具结果并继续判断
  -> 输出最终 AIMessage
~~~

如果用户只是闲聊、问知识问题或处理不需要业务流程的内容，Agent 可在一次模型调用后
直接回复，WorkflowEngine 完全不参与。Lead Agent 图本身的组装代码放在第 8 节，
可与这里的 Worker 调用点对照阅读。

#### 为什么在 DeerFlow 中看不到显式 bind_tools()

DeerFlow 不直接写 model.bind_tools(...)。它把最终 Tool 列表传给 LangChain 的
create_agent(...)：

~~~python
raw_tools = get_available_tools(...)
filtered = filter_tools_by_skill_allowed_tools(raw_tools + extra_tools, skills_for_tool_policy)
final_tools, setup = assemble_deferred_tools(filtered, enabled=...)

return create_agent(
    model=create_chat_model(...),
    tools=final_tools,
    ...
)
~~~

这段代码位于
[_make_lead_agent()](../agents/lead_agent/agent.py#L533)。随后，LangChain 的
langchain.agents.factory.create_agent 在模型节点实际执行时会对非空 final_tools
调用 request.model.bind_tools(final_tools, ...)。因此：

- DeerFlow 负责加载、筛选并传入 tools；
- LangChain 负责将 Tool schema 绑定到本次模型调用；
- 所以在 DeerFlow 源码中搜索不到直接的 bind_tools() 调用是预期行为。

### 2.4 在项目代码中调试工具绑定与选择

无需进入 LangChain 的公共包，也可以在 DeerFlow 的两个边界点观察“本轮模型能使用
哪些工具”以及“模型最终选择了哪些工具”。以下行号对应 Gateway 的异步执行路径。

#### 查看本次实际绑定给模型的 Tool schema

在
[SystemMessageCoalescingMiddleware.awrap_model_call()](../agents/middlewares/system_message_coalescing_middleware.py#L150)
设置断点。停住后可在调试器中查看：

~~~python
[t.name for t in request.tools]
request.state.get("promoted")
~~~

`request.tools` 是本次请求实际会送给模型绑定的 Tool schema。若启用了
`tool_search`，未被 promote 的 MCP Tool 已在此前被过滤，因此不会出现在这里；
`request.state["promoted"]` 可用于确认当前线程已经暴露了哪些 deferred Tool。

#### 查看 Query 选择的 Tool Call

在
[DurableContextMiddleware.aafter_model()](../agents/middlewares/durable_context_middleware.py#L143)
设置断点。此时模型已经返回 `AIMessage`，但图尚未进入 ToolNode；可查看本轮将被
路由的 Tool Call：

~~~python
last_ai = next(
    m for m in reversed(state["messages"])
    if getattr(m, "type", None) == "ai"
)
last_ai.tool_calls
~~~

`last_ai.tool_calls` 中包含模型本轮选择的 `name`、`args` 和 `id`。同步调用路径则在
[DurableContextMiddleware.after_model()](../agents/middlewares/durable_context_middleware.py#L139)
设置断点。

## 3. 什么时候会进入 Workflow

只有两个典型入口会显式使用 WorkflowEngine：

- Lead Agent 选择调用某个领域 Tool；
- 外部调用方直接访问领域 HTTP API。

### 3.1 insurance_coverage_review 如何注册和装载

@tool 装饰器会把 insurance_coverage_review 对象包装为 LangChain 的 BaseTool；
但这还不等于它已进入某个 Lead Agent。将它加入 DeerFlow 可配置 Tool 目录的是
根目录运行时 config.yaml 中的映射；仓库中的 config.example.yaml 提供同一配置的
模板：

~~~yaml
- name: insurance_coverage_review
  group: insurance
  use: business_platform.integrations.deerflow.tools:insurance_coverage_review
~~~

对应位置：

- Tool 定义：[business_platform/integrations/deerflow/tools.py](../integrations/deerflow/tools.py)
- 配置映射：[config.yaml#L59](../../../../../config.yaml#L59)
- 已提交配置模板：[config.example.yaml#L853](../../../../../config.example.yaml#L853)

Lead Agent 创建时，get_available_tools() 从 config.tools 取出符合 group 条件的配置，
再用 resolve_variable() 按 use 字符串导入 Tool 对象，并要求导入结果是 BaseTool：

~~~python
tool_configs = [
    tool for tool in config.tools
    if groups is None or tool.group in groups
]
loaded_tools_raw = [
    (cfg, resolve_variable(cfg.use, BaseTool))
    for cfg in tool_configs
]
~~~

源码位置：

- 配置筛选与反射加载：[deerflow/tools/tools.py#L66](../tools/tools.py#L66)
- use 路径的导入与类型校验：[resolve_variable()](../reflection/resolvers.py#L25)
- Tool 列表传给 create_agent()：[agent.py#L533](../agents/lead_agent/agent.py#L533)

默认 Lead Agent，以及未显式设置 tool_groups 的自定义 Agent，都会传 groups=None，
因此会取得配置中的全部 Tool，包括 group 为 insurance 的 Tool。只有自定义 Agent
显式设置了 tool_groups 时，该列表才必须包含 insurance；并且 Skill 的
allowed-tools 策略仍可能在随后过滤掉该 Tool。

### 3.2 Tool 被调用后，才会进入 Workflow

当前保险保障检视的 Agent Tool 是 `insurance_coverage_review()`。当模型判断用户的
请求需要启动、继续、查看待答项或回答一项保障检视交互时，调用链为：

~~~text
Lead Agent Tool Call
  -> insurance_coverage_review()
  -> InsuranceService 的 start / advance / get_pending_interactions / respond_to_interaction
  -> WorkflowEngine.start() / advance() / get_pending_interactions() / respond_to_interaction()
  -> TaskInstance、WorkflowInteraction 或 WorkflowTaskFocus JSON 作为 ToolMessage 回到 Lead Agent
  -> Lead Agent 组织成自然语言回复
~~~

#### 对照代码

保险 Tool 的核心入口是
[insurance_coverage_review()](../integrations/deerflow/tools.py)。它从可信 Runtime
上下文取得 owner_id 和 thread_id，而不是让模型传入 owner_id：

~~~python
service = get_insurance_service()
owner_id = resolve_runtime_user_id(runtime)
thread_id = runtime.context.get("thread_id") if runtime.context else None

if action == "start":
    task = await service.start_coverage_review(
        owner_id=owner_id,
        customer_id=customer_id,
        thread_id=thread_id,
    )
elif action == "advance":
    task = await service.advance_task(task_id, owner_id=owner_id)
elif action == "interactions":
    return await service.get_pending_interactions(task_id, owner_id=owner_id)
elif action == "respond":
    task = await service.respond_to_interaction(
        owner_id=owner_id,
        task_id=task_id,
        interaction_id=interaction_id,
        response=WorkflowInteractionResponse.model_validate(response),
    )
~~~

工作流并不会“接管对话”。一次 Tool Call 返回后，当前 Agent Run 可以正常结束；
下一条用户消息仍先由 Lead Agent 处理。通用 UI/Agent 应先读取 `interactions`，再使用
返回项携带的实际 `task_id + interaction_id` 调用 `respond`；保险档案更新的既有路径仍可
通过 `advance` 以最新档案快照批量恢复等待输入步骤。

## 4. 以保障检视为例：DAG 如何推进

这里的 DAG 是有向无环图（Directed Acyclic Graph）。它描述的是
`business_platform.workflows` 中可恢复的**业务工作流**，而不是 Lead Agent 的聊天循环：

- 每个 `WorkflowStep` 是一个节点，例如 `collect-financial` 或 `analyze-life`；
- `depends_on` 是有方向的前置依赖；只有全部前置步骤完成，节点才会成为可执行步骤；
- 没有相互依赖的节点可并行执行；“无环”表示不会出现两个步骤彼此等待的循环；
- 若某个步骤因资料缺失进入 `WAITING_INPUT`，其下游步骤不会运行；补充资料后再次调用
  `advance()`，任务会从可恢复的位置继续推进。

保障检视的整体拓扑如下：

~~~mermaid
flowchart LR
    A["收集家庭通用信息"] --> D["六维保障分析"]
    B["收集财务信息"] --> D
    C["收集已有保单"] --> D
    D --> E["客户报告"]
    D --> F["内部报告"]
~~~

用户说“帮我给客户 A 做一份保障检视”后，若 Lead Agent 调用
insurance_coverage_review(action="start")，InsuranceService 会：

1. 读取客户 A 的档案和档案版本；
2. 创建一个 TaskInstance；
3. 将客户 ID、线程 ID、owner ID、档案快照和定义版本写入任务；
4. 随即调用 advance() 推进当前可达步骤。

保障检视的 DAG 分为三个波次：

| 波次 | 可并行执行的步骤 | 前置条件 |
| --- | --- | --- |
| 第 1 波 | 收集家庭通用信息、财务信息、已有保单 | 无 |
| 第 2 波 | 并行分析寿险、重疾、医疗、意外、养老、应急储备 | 三个收集步骤均完成 |
| 第 3 波 | 并行生成客户报告、内部报告 | 六个维度分析均完成 |

也就是说，它不会机械地一项一项执行：同一波次中彼此没有依赖的步骤会并发运行；
只有真正依赖前置结果的步骤才等待下一波。

#### 对照代码

这张 DAG 在
[build_coverage_review_task_definition()](../insurance/coverage_review/workflow.py)
中定义；同文件的
[build_coverage_review_task_registration()](../insurance/coverage_review/workflow.py)
将静态 DAG 与 Python Handler 绑定为启动期注册项。

核心拓扑以 `WorkflowPipeline` 写成“并行收集 → 静态扇出分析 → 并行报告”；
`build()` 最终仍生成同一张 `TaskDefinition`，并保留所有持久化步骤 ID：

~~~python
(
    workflow("insurance-coverage-review", version="1")
    .parallel(
        "collect",
        general="insurance-collect-general",
        financial="insurance-collect-financial",
        policies="insurance-collect-policies",
    )
    .fan_out(
        "analyze",
        items=CoverageDimension,
        key=lambda dimension: dimension.value,
        target=lambda dimension: f"insurance-analyze-{dimension.value}",
        after="collect",
    )
    .parallel(
        "reports",
        after="analyze",
        id_for=lambda kind: f"{kind}-report",
        customer="insurance-generate-customer-report",
        internal="insurance-generate-internal-report",
    )
    .build()
)
~~~

## 5. 一次 advance() 的内部动作

WorkflowEngine.advance() 是工作流的核心。一次调用可理解为“把任务安全推进到下一个
稳定停靠点”，而不是永久运行到结束。

#### “波”与一次 Query、一次 `advance()` 的关系

这里的“波”是一次 `advance()` 内部的**调度批次**，不是一次新的用户 Query，也不是一次
新的 `advance()` 调用。每一波包含当前所有依赖已完成、彼此之间没有依赖的就绪步骤：引擎
将它们并发执行、保存整批结果，再重新计算下一波。因此，同一次 `advance()` 可以跨越多波；
保障检视通常依次经过“三个收集步骤 → 六个分析步骤 → 两份报告”三波，默认最多推进 32 波。

一条普通 Query 不会进入工作流。若 Lead Agent 在该 Query 中调用
`action="start"` 或 `action="advance"` 的 `insurance_coverage_review()`，领域服务通常只会调用一次
`WorkflowEngine.advance()`；这一次调用已经会在内部连续推进所有当前可达的波次，无需用户为
每一波单独发送 Query。若某个步骤需要补充资料或确认，当前调用会在稳定状态停下；用户下一条
消息被整理为结构化输入后，Agent 再显式调用一次 `advance()`，任务便从保存的位置继续。

一次 Query 也**可能**出现多次 `advance()`，但这只会发生在 Agent 在同一轮中主动多次调用业务
Tool，或外部调用方显式多次调用它时；波次之间不会自动发起新的 `advance()`。

### WorkflowEngine 生命周期方法总览

`WorkflowEngine` 不是一个在内存中永久运行的后台状态机。公开方法要么创建一个新任务，
要么按 `owner_id` 读取已有的 `TaskInstance` 快照；发生状态变化时，再通过 Repository 持久化。
下一条消息、另一个进程或另一个调用方都从该持久化快照继续。任务级 `TaskStatus` 表示整个
任务的汇总状态，步骤级 `StepStatus` 则分别记录每个 DAG 节点的执行情况；两者不能混为一谈。

下面的图展示了主要生命周期。图中的“任一非终态状态”是操作范围说明，不是一个实际保存的
`TaskStatus`；`COMPLETED`、`CANCELLED` 和 `FAILED` 才是终态。

~~~mermaid
flowchart TD
    Start["start(): 仅创建并持久化任务"] --> Ready["READY"]
    Ready -->|"advance()"| Running["RUNNING：在一次调用内调度一个或多个波次"]
    Running -->|"仍有下一波"| Running
    Running --> WaitingInput["WAITING_INPUT"]
    Running --> WaitingConfirmation["WAITING_CONFIRMATION"]
    Running --> WaitingSelection["WAITING_SELECTION"]
    Running --> WaitingChild["WAITING_CHILD"]
    Running --> Blocked["BLOCKED"]
    Running --> Completed["COMPLETED（终态）"]
    Running --> Failed["FAILED（终态）"]
    WaitingInput -->|"respond_to_interaction(input_patch)"| Running
    WaitingConfirmation -->|"respond_to_interaction(approved)"| Running
    WaitingSelection -->|"respond_to_interaction(selected_candidate_id)"| Running
    WaitingChild -->|"child 状态变化后自动回写父任务"| Running
    Blocked -->|"业务状态修复后再 advance()"| Running

    Controllable["任一非终态状态"] -->|"suspend(reason)"| Suspended["SUSPENDED"]
    Suspended -->|"resume()"| Ready
    Controllable -->|"cancel(reason)"| Cancelled["CANCELLED（终态）"]
~~~

| 方法 | 它负责什么 | 状态、执行与下一步 |
| --- | --- | --- |
| `start()` | 依据 `task_name` 和可选 `definition_version` 取得已校验的 DAG，创建含所有步骤初始状态的 `TaskInstance`，并写入 `owner_id`、可选 `subject_id`、`thread_id`、`parent_task_id` 与输入快照。未指定版本时使用注册表当前默认版本，选中的版本会固化到任务中。此入口的 `parent_task_id` 仍只是业务关联；真正的 child 只能由 `SUBWORKFLOW` 节点原子创建。 | 只创建并持久化 `READY` 任务（通常初始 revision 为 0），**不调用任何 Skill Handler**。调用方若要执行工作流，必须随后显式调用 `advance()`；保险领域的 `start_coverage_review()` 正是“先 `start()`、再 `advance()`”的适配层。 |
| `get()` | 在给定 `owner_id` 作用域内读取单个任务快照。 | 不改变状态。任务不存在和 owner 不匹配都返回 `None`，避免用 task ID 探测其他用户的数据。 |
| `list()` | 列出某个 owner 的任务，可再按 `subject_id`、`thread_id` 取交集缩小范围；参数为 `None` 表示不增加该筛选条件，而不是筛选数据库中的 NULL。 | 不改变状态，返回按 `updated_at`、任务 ID 倒序排列的独立快照。它适合 UI 或领域服务寻找候选任务；当前会话选择哪一个任务由显式焦点 API 保存，而不是由引擎自动猜测。 |
| `get_task_tree()` | 从任何 task ID 定位根任务，读取根及所有带 `parent_step_id` 的受管后代。 | 不改变状态；通常应直接使用 `get_pending_interactions()`，由返回项的实际 child `task_id` 确定交互目标。 |
| `get_pending_interactions()` | 读取指定任务或默认整棵受管树的统一待答交互。 | 每项都有稳定 `interaction_id`、实际等待的 `task_id` 和可安全展示的输入/确认/选择请求；读取不改变任务状态。 |
| `respond_to_interaction()` | 对一项持久化交互提交 `input_patch`、`approved` 或 `selected_candidate_id`。 | 只影响这一个 task/交互；输入步骤有多项追问时，全部回答后才恢复 Handler。 |
| `advance()` | 兼容合并**目标 task ID** 的旧式输入、确认、`router_suggestions` 或 `router_selections`，或精确接收 `interaction_responses`。 | 对终态直接返回，对目标 `SUSPENDED` 抛出 `WorkflowStateError`；`interaction_responses` 不可同旧式回答参数混用。 |
| `set_focus()` / `get_focus()` / `clear_focus()` | 在 owner + 宿主会话 `scope_id` 中切换、读取或清除任务焦点。 | 焦点由独立的 `TaskFocusRepository` 保存；它只是导航状态，不执行 Skill，也不改 TaskInstance 的 DAG 状态。 |
| `get_focused_interactions()` | 读取当前焦点任务树中的统一待答交互。 | 未设置焦点或焦点任务已不可读取时返回空元组；悬挂焦点会被安全清除。 |
| `suspend()` | 将非终态任务显式暂停，并记录可选 `reason`。 | 用一次 `save_many()` 原子暂停该任务及其所有未终态受管后代；不会中止已经开始的 Handler，晚到保存会因 CAS 冲突而失败。 |
| `resume()` | 解除指定任务的显式暂停。 | 仅恢复指定任务到 `READY`，不会恢复 child；child 必须显式 `resume()`，以保留用户单独暂停 child 的语义。 |
| `cancel()` | 放弃尚未终态的任务，并保存可选取消原因。 | 用一次 `save_many()` 取消该任务及其未终态受管后代；不会撤销已经发生的外部副作用。直接取消 child 会使父步骤失败并取消父任务其余未结束 child。 |

#### 术语：`patch`（增量更新）

`patch` 可理解为“只提交本轮需要新增或改动的那一小部分数据”，而不是重新提交整份任务输入
快照。创建任务时的 `input_data` 通常是一份完整的初始快照；后续调用
`respond_to_interaction(..., response=WorkflowInteractionResponse(input_patch=...))` 或兼容的
`advance(input_patch=...)` 时，调用方只传入用户刚补充或领域服务刚刷新过的字段。引擎通过
[_deep_merge()](engine.py) 将它合并到既有的 `task.input_data`。

合并规则是确定的：

- 新旧值都为对象（Python `dict`）时，逐层递归合并；未出现在 patch 中的已有字段保留。
- 标量、列表、`None`（JSON 中的 `null`）或类型发生变化时，patch 中的值会**完整替换**旧值。
  列表不会自动追加、按索引合并或删除其中的元素；`None` 也代表一个实际写入的值，而不是
  “删除该字段”。
- 它不是 RFC 6902 那种由 `add`、`remove`、`replace` 操作组成的 JSON Patch，也不会解释
  JSON Pointer。`InputRequest.path` 只标识缺少的业务事实；领域服务或 Agent 必须自行把用户
  话语转换成正确的嵌套 `input_patch`。
- 精确输入交互要求**非空** `input_patch`；它只解决对应的一个 `interaction_id`。同一步骤
  有多个追问时，全部关联交互解决后才恢复为 `PENDING`。兼容的 `advance(input_patch=...)`
  同样要求非空，但会恢复当前任务**所有** `WAITING_INPUT` 步骤；空字典 `{}` 不等于
  “确认已补充资料”。引擎也不在这里校验领域 Schema，调用方或 Handler 应在各自边界完成校验。

例如，已有输入为：

~~~python
task.input_data = {
    "profile": {
        "name": "客户 A",
        "financial": {
            "income": 20_000,
            "liabilities": None,  # 尚未确认是否有负债
        },
    },
    "profile_version": 7,
}
~~~

用户确认“目前没有负债”后，领域服务可以只提交：

~~~python
input_patch = {
    "profile": {"financial": {"liabilities": []}},
    "profile_version": 8,
}
~~~

合并后的输入会保留 `name` 与 `income`，将 `liabilities` 从 `None` 替换为 `[]`，并将
`profile_version` 更新为 8。这里的 `[]` 表示“已确认没有负债”，与 `None` 表示“尚未确认”
不同；这正是 patch 需要由领域层明确构造、而不能由引擎猜测的原因。

#### 输入、确认和步骤状态如何影响生命周期

- 新调用方应先调用 `get_pending_interactions()`，再以返回的实际 `task_id` 和稳定
  `interaction_id` 调用 `respond_to_interaction()`。输入交互的 `input_patch` 是调用方已经从
  用户话语整理好的嵌套数据；引擎只会深度合并它，不会把 `InputRequest.path` 自动解释为
  写入规则。一个步骤有多项追问时，只有全部关联交互均已回答才恢复为 `PENDING`。
- 旧式 `advance(input_patch=...)` 保持兼容：提供**非空** patch 时会恢复当前任务所有
  `WAITING_INPUT` 步骤。它适合既有领域服务批量刷新档案，但不适合 UI/Agent 的单项追问回答。
- 不带 `input_patch` 的 `advance()` 不会重跑 `WAITING_INPUT` 步骤；正常的用户回复路径必须先
  提交结构化数据，才会将对应步骤恢复为 `PENDING`。`attempted` 只限制同一次调用，不能替代
  输入交互的显式状态迁移。
- 确认交互提交 `WorkflowInteractionResponse(approved=...)`：批准会把已暂存的 `state.output`
  提升到 `task.output_data`，拒绝会将步骤标为 `FAILED`；两种情况都不会重新运行 Handler。
  旧式 `confirmations` 映射保留兼容，但基于步骤 ID，不能与精确交互回答混用。
- `WAITING_CHILD` 不会把 child 的等待状态复制到父任务快照；树级
  `get_pending_interactions()` 会直接返回 child 的交互与 `task_id`，child 稳定后，引擎才将
  状态和完成输出回写父步骤。
- `router_suggestions` 是 Agent/领域层提供的 `step_id -> RouterSuggestion` 结构化建议，不是
  对任意 Skill 的授权。引擎持久化其理由并与 Rule 允许集交叉校验；新 UI/Agent 通过选择交互
  的 `selected_candidate_id` 回答，旧式 `router_selections` 仅为兼容保留。
- `BLOCKED` 表示没有可推进步骤、也没有更具体的等待或终态可解释当前任务，例如依赖未满足或
  不一致的恢复状态。波次上限耗尽但仍有可执行步骤时会返回 `READY`。它不是自动失败；领域服务修复原因后可以再次调用
  `advance()`，但引擎不会自行猜测该怎样修复。
- 持久化为步骤级 `RUNNING` 的 Handler 不会被 `_ready_steps()` 悄悄重跑。若进程在 Handler
  执行期间崩溃，任务可能仍显示 `RUNNING`；是否对账、重试或补偿必须由领域服务按副作用风险
  显式决定。

#### 所有者隔离、CAS 与错误语义

除 `start()` 外，改变生命周期的 `advance()`、`suspend()`、`resume()` 和 `cancel()` 都会先用
`task_id + owner_id` 读取任务。不存在和 owner 不匹配对这些方法都会表现为 `KeyError`，而
`get()` 则统一返回 `None`；两种接口都不泄露其他 owner 的任务内容。

每次修改都经由 `TaskRepository.save(task, expected_revision=...)` 进行比较并交换。保存成功会
返回 revision 已递增的新快照，调用方必须继续使用返回值；若另一条 Query、暂停或取消已先更新
同一任务，方法会抛出 `TaskConflictError`。引擎不会自动重读、合并或重放 Handler，因为重放
可能重复外部副作用；正确的恢复步骤是先重新读取最新快照，再由领域服务决定是否重试、补偿或
向用户说明当前状态。`start()` 的 Repository 创建也有相同的原子性边界：若任务 ID 已存在，
创建会以 `TaskConflictError` 失败。

#### 与一次对话的典型配合

~~~python
# 用户请求“为客户 A 发起保障检视”：创建任务本身不执行任何 Handler。
task = await engine.start(
    task_name="insurance-coverage-review",
    owner_id=owner_id,
    subject_id=customer_id,
    thread_id=thread_id,
    input_data=profile_snapshot,
)
task = await engine.advance(task.id, owner_id=owner_id)  # 一次调用可运行多波

# 后续用户回答被领域服务转换为结构化资料后，继续同一 task_id。
task = await engine.advance(
    task.id,
    owner_id=owner_id,
    input_patch={"profile": updated_profile_snapshot},
)

# 管理或人工控制是显式生命周期动作；resume() 后仍需再次 advance()。
paused = await engine.suspend(task.id, owner_id=owner_id, reason="等待人工复核")
if should_resume:
    resumed = await engine.resume(paused.id, owner_id=owner_id)
    continued = await engine.advance(resumed.id, owner_id=owner_id)
else:
    # 取消是替代 resume()/advance() 的另一条分支，不是完成后的回滚。
    cancelled = await engine.cancel(paused.id, owner_id=owner_id, reason="客户撤回申请")
~~~

上例中的暂停/恢复与取消是互斥的业务分支：真实调用方会根据当前任务状态和业务决定选择其一，
而不是在已经终态的任务上期待新的 Handler 执行。

本章以下各节使用同一个贯穿场景：客户 A 的档案除负债外都已完整，但
`/financial/liabilities` 是 `None`，表示“尚未确认是否有负债”，而不是空列表 `[]`
所代表的“已确认没有负债”。首次启动保障检视时，寿险分析会因此等待输入；用户随后
确认“目前没有负债”，领域服务把这句话更新为档案 patch
`{"/financial/liabilities": []}`，并对同一任务再次调用 `advance()`。这条“等待输入后
恢复同一任务”的路径由
[test_missing_fact_waits_then_profile_update_resumes_same_task()](../../../../tests/test_insurance_coverage_workflow.py#L42)
覆盖。

#### 对照代码

- 引擎类及其依赖装配：[WorkflowEngine](engine.py)
- 只创建任务、不执行 Skill：`WorkflowEngine.start()`
- owner 作用域的只读接口：`get()`、`list()`、`get_task_tree()` 与 `get_pending_interactions()`
- 本节主入口：`advance()` 与 `respond_to_interaction()`
- 生命周期控制：`set_focus()`、`get_focus()`、`clear_focus()`、`suspend()`、`resume()`、`cancel()`

### 5.1 读取并保护任务

引擎先按 task_id 和 owner_id 读取 TaskInstance：

- 找不到任务与 owner 不匹配对调用方都表现为任务不存在；
- 已完成、失败或取消的终态任务直接返回，不会再次执行 Skill；
- 已暂停任务必须先 resume()，才能继续 advance()。

在贯穿场景中，首次调用会读取客户 A 新建的保障检视任务；用户补充负债后，第二次
`advance()` 仍读取同一个 `task_id`。如果其他用户尝试用该任务 ID 推进，或任务在两次
调用之间被暂停，状态门会分别阻止越权读取或继续执行。

对应源码从
[_load_required()](engine.py) 开始。`advance()` 的开头正是这一层状态门：

~~~python
task = await self._load_required(task_id, owner_id)
if task.status.terminal:
    return _AdvanceOutcome(task)
if task.status is TaskStatus.SUSPENDED:
    raise WorkflowStateError("suspended task must be resumed before it can advance")
~~~

### 5.2 接收精确交互回答或兼容参数

`advance()` 先加载目标任务，再把回答限制在该任务自身。新调用方传入
`interaction_responses={interaction_id: WorkflowInteractionResponse(...)}`，或调用
`respond_to_interaction()` 这个单项便利入口。引擎会先把旧快照中的专用等待字段镜像为
`WorkflowInteraction`，然后验证交互仍属于当前任务、仍是 `PENDING`，且关联到当前等待步骤。

三种回答的效果如下：

| 交互类别 | `WorkflowInteractionResponse` | 引擎效果 |
| --- | --- | --- |
| `INPUT` | `input_patch={...}` | 深度合并到 `input_data`；一个步骤有多项追问时，全部解决才恢复为 `PENDING`。 |
| `CONFIRMATION` | `approved=True/False` | 批准将暂存 `state.output` 写入 `task.output_data`；拒绝将步骤标为 `FAILED`；均不重跑 Handler。 |
| `SELECTION` | `selected_candidate_id="..."` | 仅允许 Router 决策中已持久化的候选，并把 Router 步骤恢复为 `PENDING`。 |

这里有一个重要边界：`InputRequest.path` 只是“缺少哪项事实”的标识。引擎不会把自然语言或
path 自动转成档案写入规则；领域服务或 Agent 必须先完成“用户话语 → 结构化 patch”的转换。

在贯穿场景中，`analyze-life` 返回
`InputRequest(path="/financial/liabilities")` 后会进入 `WAITING_INPUT`，并产生一项输入交互。
保险领域的既有 `advance_task()` 路径仍会先把“目前没有负债”更新为
`{"/financial/liabilities": []}`，再读取最新档案并以兼容的 `input_patch` 批量恢复当前任务。
通用 UI 或 Agent 则应从 `get_pending_interactions()` 取得该项的实际 `task_id` 和
`interaction_id`，再精确提交一份 `input_patch`。

旧的 `input_patch`、`confirmations`、`router_selections` 参数保持兼容，但一旦传入
`interaction_responses` 就不能混用。旧式非空 `input_patch` 会恢复当前任务所有等待输入步骤，
所以更适合“档案整体刷新”，不适合单项表单或 child 任务的精确回答。

### 5.3 开工前先持久化

引擎将任务标为 RUNNING，并通过 revision 的比较并交换（CAS）保存。这样两个基于
同一旧任务快照的并发推进请求中，只有一个能成功写入；另一个会得到冲突，不能静默
覆盖较新的暂停、取消或推进结果。

在贯穿场景的两次 `advance()` 中，引擎都会先清空任务级待答投影、标记任务为 `RUNNING`
并保存 revision，之后才运行收集或分析 Skill。这样即使第二次推进刚开始时进程中断，或
另一条请求同时尝试暂停任务，也不会把旧快照的结果悄悄覆盖到新状态上。

这里的 `TaskStatus.RUNNING` 是**任务级**状态，不表示某个 Skill Handler 已经开始执行；
它表达的是“本次 `advance()` 已接收最新资料，准备寻找并调度可执行步骤”。清空的
`task.pending_inputs`、`task.pending_selections` 与 `task.pending_interactions` 都只是任务级
展示投影；步骤自身已保存的输出和交互审计记录仍保留，之后会根据本轮结果重新计算新的待答项。

~~~text
处理 interaction_responses 或兼容的 input_patch / confirmations / router_selections
  -> 任务级 RUNNING，并通过 CAS 保存
  -> 找出就绪步骤
  -> 步骤级 RUNNING，并再次保存
  -> 调用实际 Skill Handler
~~~

这段转换会通过
[_save()](engine.py) 统一更新时间并调用 Repository.save()：

~~~python
task.status = TaskStatus.RUNNING
task.pending_inputs = ()
task.pending_selections = ()
task.pending_interactions = ()
task = await self._save(task)
~~~

保存成功后，`advance()` 不会启动新的流程，而是在同一个函数调用中继续进入第 5.4 节：
它先按任务创建时固定的 `task_name` 与 `definition_version` 取回 DAG 定义，再创建本轮的
`attempted` 集合，并调用 `_ready_steps()` 找出当前可以运行的节点。

~~~python
definition = self._definitions.get(task.task_name, task.definition_version)
attempted: set[str] = set()

for _wave in range(max_waves):
    ready = self._ready_steps(task, definition, attempted)
~~~

因此，客户 A 的第二次推进会按“5.2 将 `analyze-life` 恢复为 `PENDING` → 5.3 保存新状态
→ 5.4 发现其三个收集依赖早已 `COMPLETED`，把它放入 `ready`”的顺序继续。若 `ready`
为空，说明当前没有可执行节点，循环退出并汇总任务状态；否则才进入第 5.5 节，标记并
执行这些步骤。

### 5.4 找出当前波次的就绪步骤

只有同时满足以下条件的步骤才会进入本波：

- 当前状态是 PENDING；
- 本次 advance() 尚未尝试过它；
- 它所有直接依赖步骤都已经是 COMPLETED 或 SKIPPED。

DAG 在定义加载时会拒绝重复步骤、未知依赖和循环依赖。任务实例固定保存
task_name 与 definition_version，因此恢复旧任务时会使用它创建时的定义版本，而
不是悄悄换成最新定义。

在贯穿场景的首次推进中，三个收集步骤先就绪；它们完成后，六个保障分析步骤才同时
就绪。寿险分析等待负债资料时，两份报告仍不就绪，因为它们依赖全部六个分析。第二次
推进时，其他五个分析已经完成，只有恢复为 `PENDING` 的 `analyze-life` 会先重试；它
完成后，客户报告与内部报告才成为下一波的就绪步骤。

这个判断由 `control.py` 的 `TaskStateController.ready_steps()` 集中实现；Engine 保留
`_ready_steps()` 的内部兼容委托：

~~~python
if step.id in attempted or state.status is not StepStatus.PENDING:
    continue
if all(task.steps[dependency].status is StepStatus.COMPLETED for dependency in step.depends_on):
    ready.append(step)
~~~

#### 从 5.4 到 5.5：将 `ready` 固化为可执行批次

`_ready_steps()` 只做选择：它既不调用 Handler，也不修改或保存任务。只有 `ready` 非空时，
`advance()` 才会进入第 5.5 节；若为空，循环会退出，并在本次调用结束前统一汇总、保存当前
状态。

对于非空的 `ready`，引擎会按定义顺序为每个步骤完成同一轮的准备工作：标为
`RUNNING`、递增 `attempts`、仅在首次启动时写入 `started_at`、加入本轮的 `attempted` 集合，
并构造带有任务、输入和依赖输出深拷贝的 `SkillExecutionContext`。随后会先对整个批次调用
一次 `_save()`；这个 CAS 保存成功后，才会进入 `asyncio.gather()` 将 Handler 交给执行器。因而如果
预执行保存发生 `TaskConflictError`，本波 Handler 尚未开始，调用方可以重新读取最新快照后
再决定是否重试。`attempted` 也保证了某个步骤即使再次变为可选状态，也不会在同一次
`advance()` 中被重复执行。

### 5.5 分派 Skill、Router 和子工作流，并写回结果

一个就绪波次不只包含普通 Skill：

- `SKILL` 节点会进入并发 Handler 批次；
- `SUBWORKFLOW` 节点会创建独立 child，并在父步骤写入 child ID 的同一原子提交中附着；
- `ROUTER` 节点先读取持久化选择，或依次执行 Rule、校验 LLM 建议、创建选择交互。选中
  Skill 后复用当前 Router 步骤执行 Handler；选中子工作流后复用 child 附着路径。

所有本波将执行的 Skill 会先一起被标为 RUNNING，attempts 加一并持久化。随后 Engine 通过
`asyncio.gather()` 并发提交这些 Skill 给执行器；默认 `RegistrySkillExecutor` 会在单台 Engine
中以最多 8 个实际运行 Handler 的配额限流，并按每个 Skill 的 `timeout_seconds` 保护执行。child
的首次推进和父级回写由外层持久化 task-ID 队列完成，不使用 Python 递归调用栈。

每个 Handler 收到的都是任务、输入和依赖输出的深拷贝；Handler 不能通过修改
context 直接改写数据库，只能返回 SkillExecutionResult。

这一步的 `StepStatus.RUNNING` 与第 5.3 节的任务级 `TaskStatus.RUNNING` 不同：前者
表示具体步骤已被选中执行。引擎会为每个就绪步骤设置 `RUNNING`、递增 `attempts`、记录
`started_at`，并在调用外部 Handler 前再次保存；只有这次保存成功后，才真正开始由
`self._executor.execute(context)` 执行。子流程 child 的构造和状态回写则由
`TaskTreeOrchestrator` 完成。因此，客户 A 的第二次推进先看到 `analyze-life` 成为步骤级
`RUNNING`，随后才实际重新计算寿险分析。

在贯穿场景中，第一次推进会先并发运行三个收集 Handler，再并发运行六个分析 Handler。
其中 `analyze-life` 返回带 `input_requests` 的结果，于是被写为 `WAITING_INPUT`，并生成
稳定的 `WorkflowInteraction`；其余可完成分析的输出仍会保留。第二次推进先重试寿险分析，
待六个分析全部完成后，客户报告和内部报告会在下一波并发生成。

实际并发调用发生在 advance() 内：

~~~python
results = await asyncio.gather(
    *(self._executor.execute(context) for context in contexts),
    return_exceptions=True,
)
~~~

波次结果回写后，引擎通过
[_refresh_summary_status()](engine.py) 计算任务的聚合状态，再次调用 `_save()`
持久化。

结果会被统一映射为步骤状态：

| Handler 结果 | 步骤状态 | 含义 |
| --- | --- | --- |
| 仅有正常输出 | COMPLETED | 输出写入 task.output_data |
| input_requests 非空 | WAITING_INPUT | 暂存输出与待补资料保留，并创建一个或多个输入交互 |
| confirmation_request 非空 | WAITING_CONFIRMATION | 暂存候选输出，创建确认交互，等待人工决定 |
| Router 等待用户确认/改选 | WAITING_SELECTION | 创建选择交互；只允许 Rule 过滤后持久化的候选 |
| 子任务尚未结束 | WAITING_CHILD | 父步骤保存 child ID；交互留在实际 child 任务上 |
| 异常、找不到 Skill 或返回类型错误 | FAILED | 保存错误供上层处理 |

同波的所有结果写回后，引擎再次汇总任务状态并保存。默认最多推进 32 个波次；
同一次 advance() 中不会反复执行一个因为缺资料而等待的步骤。

#### 从 5.5 到 5.6：将波次结果提交为稳定快照

Handler 返回后的状态变更先发生在当前内存快照中；只有调用
`_refresh_summary_status()` 并再次 `_save()` 成功后，它们才成为 Repository 中可由下一轮
读取的稳定状态。`asyncio.gather(return_exceptions=True)` 的结果顺序与 `ready` 保持一致，
所以单个 Handler 的异常会被映射为该步骤的 `FAILED`，但不会丢弃同波其他独立步骤的结果。

这次保存是“执行后”的第二道 CAS 边界。若它发生冲突，Handler 已经运行，可能已产生外部
副作用，但这批旧快照的结果不会覆盖较新的任务状态；引擎不会自动重试或重放 Handler，
调用方必须重新读取并按业务语义处理。保存成功后，`WAITING_CONFIRMATION`、
`WAITING_SELECTION`、`WAITING_CHILD`、`FAILED` 和 `COMPLETED` 会让本次推进停在稳定屏障；
`WAITING_INPUT` 刻意不会立即结束，使不依赖缺失资料的其他就绪分支仍可在下一波继续执行。
第 5.6 节说明上述两道保存边界共同依赖的 CAS 与审计契约。

### 5.6 Repository 的 CAS 保存与审计

WorkflowEngine 不直接操作数据库，而是通过 TaskRepository 保存。抽象契约在
[repository.py](repository.py)，要求 save(task, expected_revision) 用任务 ID、owner ID
和 revision 原子比较并更新。CAS 是所有 Repository 都必须满足的契约；`state_changed`
审计事件则是 SQL Repository 的附加持久化行为，InMemoryTaskRepository 只模拟 CAS，不写
审计记录。

例如，客户 A 回答“目前没有负债”后，一条请求正准备据此继续 `advance()`，另一条请求
同时暂停该任务。两者都从同一 revision 出发时，只有先保存的一方会成功；另一方会得到
`TaskConflictError`，不能把较旧的推进结果覆盖暂停状态。成功保存的一方还会留下
`state_changed` 审计事件（在 SQL 后端中），便于追踪这次恢复或暂停发生的先后顺序。

SQL 后端的核心条件在
[SqlTaskRepository.save()](persistence.py)：

~~~python
result = await session.execute(
    update(WorkflowTaskRow)
    .where(
        WorkflowTaskRow.id == task.id,
        WorkflowTaskRow.owner_id == task.owner_id,
        WorkflowTaskRow.revision == expected_revision,
    )
    .values(...)
)
~~~

只有更新到一行时，SQL Repository 才会追加 state_changed 审计事件并提交事务。若此处
出现 TaskConflictError，优先检查是否有另一个 Run、暂停或取消动作已经更新同一任务。

### 5.7 从第 5 节到第 6 节：内层推进与外层对话恢复

第 5 节与第 6 节不是“先完成第 5 节、再自动进入第 6 节”的线性阶段，而是同一工作流的
两层视角：

- **第 5 节是内层执行视角**：它解释单次 `WorkflowEngine.advance()` 内部如何选择波次、执行
  Handler、保存结果，并停在一个稳定状态。
- **第 6 节是外层对话编排视角**：它解释当第 5 节返回任一交互等待状态后，Lead Agent、
  领域服务和下一条用户消息怎样读取交互、准备结构化回答并精确投递，再显式推进任务。

因此，两节构成的是一个跨对话轮次的循环，而不是一条只向前的调用链：

~~~mermaid
flowchart LR
    Q["用户 Query 选择业务 Tool"] --> A["Lead Agent / 领域服务"]
    A --> E["advance()：按第 5 节推进一个或多个波次"]
    E --> S{"保存后的任务状态"}
    S -->|"WAITING_INPUT / WAITING_CONFIRMATION / WAITING_SELECTION"| I["get_pending_interactions(): 读取带 task_id + interaction_id 的待答项"]
    S -->|"WAITING_CHILD"| T["读取受管任务树中的实际 child 交互"]
    T --> I
    I --> R["Tool/API 返回 Agent 或 UI，向用户追问、确认或选择"]
    R --> N["用户下一条 Query"]
    N --> P["Agent / 领域服务生成 WorkflowInteractionResponse"]
    P --> X["respond_to_interaction() 或 advance(interaction_responses=...)"]
    X --> E
    S -->|"COMPLETED / FAILED / CANCELLED"| Done["任务结束，无需进入第 6 节的恢复路径"]
~~~

换言之，第 6 节不会重新实现 DAG 调度，也不会绕过第 5 节直接修改工作流结果；它只在对话层
收集和结构化下一轮所需的信息，然后把控制权交回 `respond_to_interaction()` 或
`advance()`。如果第 5 节的一次调用已经将任务完成、失败或取消，第 6 节的“多轮恢复”便不会
发生；如果任务等待用户交互，下一轮对话则会重新进入第 5 节的同一套推进逻辑。

## 6. 多轮对话怎样继续一个等待中的任务

新的统一路径以 `WorkflowInteraction` 为交互契约。假设医疗保障分析发现缺少健康信息：

1. 分析 Skill 返回 `InputRequest`；
2. Workflow 将步骤保存为 `WAITING_INPUT`，并在 `TaskInstance.interactions` 中保存一项
   输入交互；任务的 `pending_interactions` 是其展示投影；
3. Agent/UI 调用 `get_pending_interactions(root_or_child_task_id)`，获得可展示的 prompt、
   实际等待的 `task_id` 和稳定 `interaction_id`；
4. 用户回答后，调用方构造 `WorkflowInteractionResponse(input_patch=...)`，并以该实际
   `task_id` 调用 `respond_to_interaction()`；
5. 引擎只解决该交互，满足该步骤全部输入后继续后续可达波次；新任务快照再返回 Agent/UI。

当当前会话同时存在多个任务时，UI 或 Agent 可用
`set_focus(task_id, owner_id=..., scope_id=thread_id)` 显式保存导航焦点，再用
`get_focused_interactions()` 获取焦点任务树的待答项。焦点不会推进、暂停、取消或修改任何
`TaskInstance`。

### 6.1 保障检视的档案刷新兼容路径

保险领域保留一条面向整份客户档案的兼容路径。用户下一轮回复后，新的消息仍先进入 Lead Agent：

1. Agent 根据对话上下文、焦点或 `task_id` 识别正在继续的任务；
2. Agent 调用客户档案读取/更新 Tool，把用户说的话变成结构化 patch；
3. Agent 再调用 `insurance_coverage_review(action="advance", task_id=...)`；
4. `InsuranceService.advance_task()` 读取最新档案，作为旧式 `input_patch` 交给 Engine；
5. 引擎恢复当前任务所有等待输入步骤，继续执行后续可达波次；
6. 新任务状态再次以 ToolMessage 返回，Agent 据此回复用户。

这条路径适合一次资料更新会同时满足多个问题的场景。对表单式单项回答、确认、Router 选择或
child 任务回答，应优先使用 `interactions` / `respond`，避免旧式输入 patch 的广播语义。

#### 对照代码

InsuranceService 是“对话/领域数据”和“通用工作流引擎”之间的适配层。

首次启动位于
[start_coverage_review()](../insurance/service.py)：它读取客户档案，把
档案快照作为输入创建任务，并立刻推进一次。

~~~python
task = await engine.start(
    task_name=COVERAGE_REVIEW_TASK_NAME,
    owner_id=owner_id,
    subject_id=customer_id,
    thread_id=thread_id,
    input_data={
        "profile": profile.model_dump(mode="json"),
        "profile_version": version,
        "parameters": parameters.model_dump(mode="json"),
    },
)
return await engine.advance(task.id, owner_id=owner_id)
~~~

继续任务位于
[advance_task()](../insurance/service.py)：它读取最新档案，再把档案和
版本作为 input_patch 交给引擎。

~~~python
return await engine.advance(
    task_id,
    owner_id=owner_id,
    input_patch={
        "profile": profile.model_dump(mode="json"),
        "profile_version": version,
    },
)
~~~

因此，对话连续性来自三类不同的持久化状态：

| 保存内容 | 主要位置 | 用途 |
| --- | --- | --- |
| 消息、摘要、Agent 状态 | LangGraph checkpoint | 让 Agent 记得对话进行到哪里 |
| 客户事实及其版本 | Subject Memory / 客户档案 | 保存用户明确补充的业务数据 |
| 任务、步骤、交互记录和输出 | TaskRepository | 让 Workflow 能跨多轮、跨重启继续 |
| 会话任务焦点 | TaskFocusRepository | 让 UI/Agent 在同一 owner + scope 中恢复导航位置 |

### 6.2 DeerFlow Tool 与 HTTP 投影

保险适配层不会把 `owner_id` 暴露给模型或 HTTP body：Tool 从 `Runtime` 取得它，HTTP Router
从 Gateway 认证状态取得它。两种入口都只把结构化请求交给 `InsuranceService`，不会直接写
`TaskInstance` 或 Repository。

| 场景 | DeerFlow Tool | HTTP API |
| --- | --- | --- |
| 读取待答项 | `insurance_coverage_review(action="interactions", task_id=...)` | `GET /api/insurance/tasks/{task_id}/interactions` |
| 精确回答 | `action="respond"` + `interaction_id` + `response` | `POST /api/insurance/tasks/{task_id}/interactions/{interaction_id}` |
| 切换焦点 | `action="focus"`（当前 Runtime thread） | `POST /api/insurance/tasks/{task_id}/focus`，body 含 `scope_id` |
| 读取焦点交互 | `action="focused_interactions"` | `GET /api/insurance/task-focus/{scope_id}/interactions` |

`response` 或 HTTP body 必须且只能提供 `input_patch`、`approved`、
`selected_candidate_id` 之一。交互列表返回的 `task_id` 可能是 child；此时回答请求必须使用
该 child ID，而不是最初查询的父 task ID。具体 Router、Tool 与服务实现在
[business_platform/integrations/deerflow](../integrations/deerflow/)。

## 7. 并发、暂停与恢复的边界

WorkflowEngine 的 revision/CAS 能防止旧快照覆盖新状态，但它不提供自动重试、租约、
分布式单飞或“恰好执行一次”保证。

- 若进程在 Handler 执行中崩溃，持久化任务可能停留在 RUNNING；引擎不会自动重跑。
- suspend() 会阻止未来 advance()，但不会杀掉其他进程中已经开始的 Handler。
- cancel() 会终止任务，但不能撤销 Handler 之前已经产生的外部副作用。
- SQL Repository 同时保存当前任务快照和追加式审计事件，便于复盘状态迁移。

这些边界的意义是：是否重试、如何补偿、是否允许有副作用的步骤再次执行，应由领域
服务根据业务风险明确决定，而不是由通用工作流引擎擅自决定。

## 8. Lead Agent 代码在哪里

第 2 节的 Worker 负责调用 Agent 工厂；Lead Agent 本身的定义和组装位于
[deerflow/agents/lead_agent/agent.py](../agents/lead_agent/agent.py)。

### 8.1 工厂入口

公开入口是 [make_lead_agent()](../agents/lead_agent/agent.py#L418)。它只负责读取
运行时配置，并交给实际组装函数：

~~~python
def make_lead_agent(config: RunnableConfig):
    runtime_config = _get_runtime_config(config)
    runtime_app_config = runtime_config.get("app_config")
    return _make_lead_agent(config, app_config=runtime_app_config or get_app_config())
~~~

真正的实现是
[_make_lead_agent()](../agents/lead_agent/agent.py#L425)。

### 8.2 图的组装

_make_lead_agent() 依次完成：

1. 解析模型、思考模式、计划模式和子 Agent 开关；
2. 调用 [get_available_tools()](../tools/tools.py#L44) 获取工具；
3. 按 Skill/Agent 策略过滤工具；
4. 调用 [build_middlewares()](../agents/lead_agent/agent.py#L260) 组装中间件；
5. 调用 [apply_prompt_template()](../agents/lead_agent/prompt.py) 构造系统提示词；
6. 调用 LangChain 的 create_agent(...) 返回实际的 LangGraph Agent 图。

最终组装的关键形态如下：

~~~python
return create_agent(
    model=create_chat_model(...),
    tools=final_tools,
    middleware=build_middlewares(...),
    system_prompt=apply_prompt_template(...),
    state_schema=ThreadState,
)
~~~

这样，第 2.2 节中的 agent_factory(...) 实际上会产出这里创建的图；随后 Worker 对它
调用 agent.astream(...)。

### 8.3 相关代码

| 位置 | 作用 |
| --- | --- |
| [agent.py](../agents/lead_agent/agent.py) | Lead Agent 公开工厂、模型、工具、中间件和 Prompt 的实际组装 |
| [prompt.py](../agents/lead_agent/prompt.py) | 系统 Prompt 构造 |
| [tools.py](../tools/tools.py) | 可用工具加载 |
| [worker.py](../runtime/runs/worker.py) | Worker 调用工厂创建 Agent |

## 9. 推荐阅读与断点顺序

按照实际调用顺序阅读或在 PyCharm 设置断点，可以一边看流程、一边看对应代码：

1. [stream_run()](../../../../backend/app/gateway/routers/thread_runs.py#L424)：收到一轮流式聊天请求；
2. [start_run()](../../../../backend/app/gateway/services.py#L407)：创建 Run 并启动后台 Worker；
3. [run_agent()](../runtime/runs/worker.py#L180)：安装上下文、创建并运行 Agent 图；
4. [make_lead_agent()](../agents/lead_agent/agent.py#L418)：组装本轮的 Lead Agent；
5. [insurance_coverage_review()](../integrations/deerflow/tools.py)：模型选择进入保险业务工作流、交互或焦点操作时命中；
6. [InsuranceService](../insurance/service.py)：创建、继续、读取/回答交互或切换焦点；
7. [WorkflowEngine](engine.py)：按 DAG 波次执行 Skill、子流程和 Router，并精确消费交互；
8. [SqlTaskRepository](persistence.py) / `SqlTaskFocusRepository`：以 CAS 保存任务审计，持久化会话焦点。

想进一步了解 Workflow 模块的状态机、Repository 和 SQL 审计实现，请继续阅读
同目录的 TECHNICAL_GUIDE.md。
