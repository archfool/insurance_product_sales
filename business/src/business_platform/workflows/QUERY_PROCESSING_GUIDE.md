# 从用户输入到业务工作流：Query 流转与排障指南

这是一份面向初学者的代码导读。读完后，你应该能从一条用户输入出发，找到它经过的模块，
知道为什么有些请求只生成普通回答、有些会创建业务任务，并能从症状反推该看哪里。

本文早期章节以已经退役的保险保障检视入口为例，同时说明通用工作流模块的职责。
文中的 Query 特指聊天用户消息；直接调用 HTTP API 是另一类请求，不会创建聊天 Run。

> **当前入口说明（2026-08-12）**：`insurance_coverage_review` 已经没有产品 Tool 配置入口，
> 下面以它为名的调用和排障步骤只用于阅读历史架构，不要继续优化、恢复或复制。当前 Lead
> Agent 只进入垂直服务 Tool：客户档案使用 `insurance_customer_profile_service`，保险方案
> 使用 `insurance_plan_service`，教学指导使用 `tutorial_guidance_service`。Lead 只传用户原话，
> 具体 Capability 和 Workflow 操作由服务内部 `ServiceAgent` 决定。

> 最重要的结论：自然语言 Query 不会直接进入 WorkflowEngine。聊天消息总是先经过 Lead Agent；
> 只有某个 Tool 调用或任务相关 HTTP API 明确要求创建、查询或推进任务时，才会进入
> business_platform.workflows。客户档案的读取、创建和更新则只会进入领域服务与主体记忆。

## 1. 先建立正确的心智模型

### Query、Run 和 TaskInstance 不是同一个东西

| 名词 | 通俗理解 | 保存在哪里 | 生命周期 |
| --- | --- | --- | --- |
| Query / 用户消息 | 本轮输入的文字和附件 | LangGraph 消息状态 | 本轮聊天的输入 |
| Run | Gateway 为本轮 Agent 执行创建的工作单 | RunManager / 事件流 | 通常随本轮 Agent 执行结束 |
| TaskInstance | 可跨多轮继续的业务任务，例如一次保障检视 | TaskRepository | 从创建到完成、失败或取消 |

因此，一条 Query 一定会触发一个 Run，但不一定会创建或推进 TaskInstance：

- “解释一下保险术语”：通常只由 Lead Agent 直接回答。
- “为客户 A 做保障检视”：Lead Agent 可能调用保险 Tool，进入业务工作流。
- 其他系统直接调用保险 API：会直接进入领域服务，不经过 Lead Agent。

### 总体调用图

~~~mermaid
flowchart TD
    U["用户输入 / 外部系统请求"] --> X{"入口"}
    X -->|"聊天 UI 或 Run API"| G["Gateway 创建 Run"]
    G --> W["run_agent()"]
    W --> A["Lead Agent：模型、上下文、工具"]
    A -->|"未选择业务 Tool"| SSE["SSE 返回普通回复"]
    A -->|"选择保险 Tool"| T["insurance_* Tool"]
    T --> S["InsuranceService"]

    X -->|"直接调用 /api/insurance"| R["保险 HTTP Router"]
    R --> S

    S -->|"主体记忆聚合/客户档案操作"| M["SubjectMemoryCatalog / CustomerProfileMemoryModule"]
    S -->|"任务生命周期操作"| WTS["WorkflowTaskService"]
    WTS --> E["WorkflowEngine"]
    E --> P["任务仓储 / 客户档案仓储"]
    E --> H["固定 Python Handler"]
    H --> E
    E --> S
    S --> T
    T --> A
    A --> SSE
~~~

聊天运行时和业务域之间的连接点是 business_platform.integrations.deerflow。通用工作流模块不会反向
导入 Gateway、FastAPI 或 Lead Agent。

### 四类状态不要混淆

| 数据 | 它解决的问题 | 主要代码 |
| --- | --- | --- |
| LangGraph checkpoint / ThreadState | Agent 能否看见此前消息、摘要和线程状态？ | [ThreadState](../../../../backend/packages/harness/deerflow/agents/thread_state.py)、[worker.py](../../../../backend/packages/harness/deerflow/runtime/runs/worker.py) |
| Subject Memory / CustomerProfile | 客户正式事实和档案版本是什么？ | [profile.py](../verticals/insurance/profile.py)、[subject_memory](../subject_memory/) |
| TaskInstance | 任务在哪一步、等什么输入、有哪些结果？ | [models.py](models.py)、[engine.py](engine.py)、[repository.py](repository.py) |
| Task focus | 当前会话正在查看哪一个任务树？ | [TaskFocusRepository](repository.py) |

“Agent 记得对话”不等于“任务已保存”；“客户档案已更新”也不等于“任务已自动继续”。

### 用这些 ID 串起日志、断点和数据

| ID | 表示什么 | 最常出现在哪里 |
| --- | --- | --- |
| thread_id | 一段聊天会话 | Run 配置、Runtime.context、可选的任务关联 |
| run_id | 一次 Agent 执行 | RunRecord、SSE 事件、运行日志 |
| owner_id | 当前认证用户，也是数据隔离边界 | Tool Runtime、HTTP request.state.user、所有 Repository |
| customer_id | 客户 / 家庭主体 | CustomerProfile、TaskInstance.subject_id |
| task_id | 一次可恢复业务任务 | TaskInstance、任务 HTTP API、Tool action |
| interaction_id | 一项待回答的输入、确认或选择 | WorkflowInteraction、respond 请求 |

排错时先确认自己手上的 ID 属于哪一层。尤其不要把 thread_id 当成 task_id，也不要用父任务 ID 替代
交互返回的实际 task_id。

### 三种同名相近、但职责不同的能力

| 名称 | 它是什么 | 例子 |
| --- | --- | --- |
| DeerFlow Tool | 给 Lead Agent / 模型调用的 LangChain Tool | insurance_plan_service |
| Workflow Skill / Handler | 工作流内部固定执行的 Python 能力，不直接暴露给模型 | insurance-analyze-life |
| SKILL.md | 给 Agent 的说明或行为指引文件，不是 Workflow Skill | insurance-customer-onboarding |

排查模型没有调用业务能力时，先看 Tool；排查 DAG 中某一步计算不对时，先看 Workflow Skill / Handler；
不要因为名字相似而跳错层。

## 2. 业务功能在 Query 到来前如何被装配

理解启动期装配，有助于定位“路由存在但服务不可用”或“Tool 根本没给模型”的问题。

### Gateway 如何发现保险扩展

保险业务包通过 entry point 注册为 Gateway 扩展：

1. [business/pyproject.toml](../../../pyproject.toml) 声明 deerflow.gateway_extensions；
2. [Gateway 扩展加载器](../../../../backend/app/gateway/extensions.py) 发现并加载扩展；
3. [create_app()](../../../../backend/app/gateway/app.py) 调用 mount_gateway_extensions()；
4. [BusinessGatewayExtension.mount()](../integrations/deerflow/extension.py) 挂载 /api/insurance Router；
5. Gateway 生命周期启动后，[langgraph_runtime()](../../../../backend/app/gateway/deps.py) 在核心数据库引擎初始化完成后调用扩展 startup()；
6. [BusinessGatewayExtension.startup()](../integrations/deerflow/extension.py) 在 SQL 模式先执行业务迁移，再依次调用 initialize_insurance_service() 和 initialize_tutorial_service()；
7. [runtime.py](../integrations/deerflow/runtime.py) 根据是否存在数据库会话工厂，组装 SQL 或内存版仓储，并创建进程内共享的 InsuranceService。

InsuranceService 的构造函数会用 [WorkflowCatalog](catalog.py) 注册保障检视的 DAG 和 Handler，并创建
WorkflowEngine。若报“任务定义不存在”或“找不到 Handler”，应沿着 runtime.py → InsuranceService →
coverage_review/workflow.py 检查，而不是从聊天入口开始猜。

InsuranceService 不会在某个 Tool 第一次被调用时临时创建。启动期未成功初始化时，
get_insurance_service() 会明确报错，避免生产请求悄悄写进临时内存。

### 为什么写了 @tool 仍可能无法调用

Tool 的定义和 Tool 的可见性是两件事：

1. [tools.py](../integrations/deerflow/tools.py) 中的 @tool 定义保险能力；
2. 根目录 [config.example.yaml](../../../../config.example.yaml) 的 tools 配置把名字映射到 Python 对象；
3. [get_available_tools()](../../../../backend/packages/harness/deerflow/tools/tools.py) 读取配置、按 tool group 筛选并动态导入；
4. [Lead Agent 工厂](../../../../backend/packages/harness/deerflow/agents/lead_agent/agent.py) 还会应用自定义 Agent 的 tool_groups、Skill 的 allowed-tools 和 deferred-tool 策略；
5. 最终 Tool 列表才传给 LangChain 的 create_agent()。

排查“为什么模型没有调用当前垂直服务 Tool”时，除了 @tool，还要确认：

- 运行中的 config.yaml 是否包含该 Tool 映射；
- 当前 Agent 的 tool_groups 是否包含 insurance；
- 已激活 Skill 是否把 Tool 过滤掉；
- business-domain 包是否可被运行进程导入。

系统中没有硬编码的“某个关键词必定路由到保险 Tool”。模型根据提示词、Tool 描述、可见工具和策略作选择；
Tool 选错或没选时，应优先检查 Lead Agent、Tool 描述和 SKILL.md，而不是先改 WorkflowEngine。

## 3. 一条聊天 Query 的主路径

本节说的是浏览器聊天页面的典型路径。公开地址通常是
/api/langgraph/threads/{thread_id}/runs/stream；Nginx 会把 /api/langgraph/ 改写为 Gateway 实际处理的
/api/ 前缀，因此 Router 中看到的是 /api/threads/{thread_id}/runs/stream。

### 第一步：前端把输入提交为 HumanMessage

聊天页面把输入交给 useThreadStream()，最终调用 thread.submit()：

- [聊天页面](../../../../frontend/src/app/workspace/chats/[thread_id]/page.tsx)
- [sendMessage()](../../../../frontend/src/core/threads/hooks.ts)
- [LangGraph API client](../../../../frontend/src/core/api/api-client.ts)

提交载荷的核心是 messages 数组，新消息的 type 为 human。附件会在提交前上传，再随消息元数据一起发送。

[Nginx 配置](../../../../docker/nginx/nginx.local.conf) 负责把 SDK 请求代理到 Gateway。浏览器没有流式响应时，
先看 Network 面板是否到达该入口，再进入后端断点。

### 第二步：Gateway 创建 Run 并立刻建立 SSE

[stream_run()](../../../../backend/app/gateway/routers/thread_runs.py) 是流式 HTTP 入口。它会校验线程访问权，
调用 [start_run()](../../../../backend/app/gateway/services.py)，然后立刻返回 SSE 响应。

start_run() 的关键工作是：

1. 创建 RunRecord，处理同一线程的并发策略；
2. 标准化图输入；
3. 组装 RunnableConfig；
4. 把服务端认证的 user_id 写入运行上下文，覆盖不可信的客户端同名字段；
5. 通过 asyncio.create_task() 在后台启动 run_agent()。

所以 HTTP handler 不会等待模型、Tool 或工作流完成；这些结果会持续从 SSE 返回。

### 第三步：Worker 运行 Lead Agent 图

[run_agent()](../../../../backend/packages/harness/deerflow/runtime/runs/worker.py) 会：

1. 将 Run 标记为 running，并读取需要的 checkpoint；
2. 组装 Runtime.context，其中包含 thread_id、run_id、认证用户和 AppConfig；
3. 创建 Lead Agent，挂上 checkpointer 与 store；
4. 调用 agent.astream(...)；
5. 将模型 token、状态和 Tool 事件通过 StreamBridge 发布为 SSE；
6. 收尾 Run 状态和线程元数据。

保险 Tool 的 owner_id 与 thread_id 正是从此运行时上下文取得的，模型不能通过参数伪造其他用户身份。

### 第四步：Lead Agent 决定是否调用业务 Tool

[make_lead_agent()](../../../../backend/packages/harness/deerflow/agents/lead_agent/agent.py) 负责组装本轮模型、
工具、中间件和系统提示词。典型循环如下：

~~~text
HumanMessage
  -> Lead Agent 调用模型
  -> 模型返回最终文字
     或
  -> 模型返回 Tool Call
  -> 执行 Tool，得到 ToolMessage
  -> 模型读取 ToolMessage，继续推理或输出最终文字
~~~

如果模型直接返回最终文字，WorkflowEngine 不参与。用户的自然语言本身不会触发业务工作流。

## 4. 保险 Query 如何进入 WorkflowEngine

以“为客户 A 做保障检视”为例：Lead Agent 先选择
insurance_coverage_review(action="start", customer_id="A")，再发生下面的调用。

~~~mermaid
sequenceDiagram
    participant Agent as Lead Agent
    participant Tool as insurance_coverage_review
    participant Service as InsuranceService
    participant Engine as WorkflowEngine
    participant Repo as 档案/任务仓储
    participant Handler as 保障检视 Handler

    Agent->>Tool: action=start, customer_id
    Tool->>Service: start_coverage_review(owner_id, customer_id, thread_id)
    Service->>Repo: 读取 CustomerProfile 和 version
    Service->>Engine: start(...)
    Engine->>Repo: 保存 READY TaskInstance
    Service->>Engine: advance(task_id)
    Engine->>Repo: 保存状态、认领步骤和执行租约
    Engine->>Handler: 并行执行当前就绪步骤
    Handler-->>Engine: output 或 InputRequest
    Engine->>Repo: 提交新的任务快照
    Engine-->>Service: TaskInstance
    Service-->>Tool: TaskInstance
    Tool-->>Agent: JSON ToolMessage
~~~

### Tool：只做边界转换

[insurance_coverage_review()](../integrations/deerflow/tools.py) 只负责：

- 从 Runtime 取得 owner_id 和 thread_id；
- 校验保险领域的 `customer_id` 启动条件，并把通用 Action 参数交给
  `execute_workflow_action()`；
- 调用 `InsuranceService` 或其 `tasks` 组件；
- 将领域对象序列化为 JSON，作为 ToolMessage 返回。

Tool 不直接读写 TaskRepository，也不自己调度 DAG。HTTP API 和模型 Tool 因此可以共享同一套领域规则。

### Service：让公共组件自动固化全部主体记忆

[InsuranceService](../verticals/insurance/service.py) 在启动时把关联模块构造成
`SubjectMemoryCatalog`，并只在创建 `WorkflowTaskService` 时传入一次。创建保障检视时：

1. `InsuranceService.start_coverage_review()` 生成本次 DRAFT 参数，并传入可信
   `subject_id`；
2. `WorkflowEngine.start()` 通过 `TaskMemoryCoordinator` 调用目录的
   `snapshot_all()`；
3. Engine 把主体、采集时间和全部 `SubjectMemoryModuleSnapshot` 保存到根
   `TaskInstance.memory_context`，业务 `input_data` 只保存参数；
4. Repository 在同一个完整任务 `payload_json` 中持久化上下文，不增加记忆专用任务列；
5. Service 立即调用 `WorkflowTaskService.advance_task()`。

普通推进不重新读数据库，Handler 读取的是冻结的
`SkillExecutionContext.memory_context`。正式客户档案提交成功后，领域更新入口才显式
调用 `refresh_memory_context()`；旧 revision 仍在任务事件中可审计。是否把快照发给 AI
由 `WorkflowAgentDefinition.include_memory_context` 单独控制，保障检视明确开启，其它
Workflow 默认关闭。

### 当前保障检视的固定 DAG

[coverage_review/workflow.py](../verticals/insurance/coverage_review/workflow.py) 定义三波步骤：

| 波次 | 可并行步骤 | 下游条件 |
| --- | --- | --- |
| 1 | 收集家庭通用信息、财务信息、已有保单 | 三项收集完成 |
| 2 | 寿险、重疾、医疗、意外、养老、应急储备分析 | 六项分析完成 |
| 3 | 客户版报告、内部报告 | 两份报告完成后结束 |

~~~mermaid
flowchart LR
    G["通用信息"] --> A["六维保障分析"]
    F["财务信息"] --> A
    P["已有保单"] --> A
    A --> C["客户版报告"]
    A --> I["内部报告"]
~~~

当前保障检视没有 Dispatch 或子工作流，但收集与报告步骤仍使用各自唯一绑定的 LLM Tool；
六维 Handler 则调用确定性 calculator。通用引擎仍负责步骤准备、Tool 参数校验、并行
波次和持久化。排查时应同时查看 `workflow.py`、`calculator.py`、WorkflowAgent 日志和
根任务 `memory_context`，不能把整个流程误认为纯 Python 渲染。

### Engine：推进到下一个稳定状态

[WorkflowEngine.advance()](engine.py) 的简化流程：

1. 按 task_id + owner_id 读取任务；终态任务直接返回；
2. 消费本轮交互回答，读取任务创建时固定的定义版本；
3. 检查并恢复过期的 RUNNING 步骤，避免和持有有效租约的其他 worker 冲突；
4. 先以 CAS 保存状态变化；
5. 通过 [TaskStateController.ready_steps()](control.py) 找出依赖已满足的 PENDING 步骤；
6. 为同一波 Skill 保存 RUNNING、execution_id 和 lease，再并发执行；
7. 按 `WorkflowStep.agent_mode` 执行：`REQUIRED` 强制调用当前唯一 Tool，
   `DISABLED` 完全跳过 LLM；随后提交 Handler 返回的 output、输入请求或错误。只有
   `allow_skip=True` 的 LLM 节点显式返回 `skip` 时才提交为 SKIPPED；
8. 通过 [refresh_summary_status()](control.py) 汇总状态，继续下一波或停止。

LLM Tool 决定与 Handler 结果共同决定步骤状态：

| Agent / Handler 结果 | 步骤状态 | 后续含义 |
| --- | --- | --- |
| 正常 output | COMPLETED | 输出进入 task.output_data，可解锁下游 |
| Agent `request_input` 或 Handler `input_requests` | WAITING_INPUT | 不编造参数；生成可展示交互，等待用户补资料 |
| confirmation_request | WAITING_CONFIRMATION | 暂存输出，等待批准或拒绝 |
| `allow_skip=True` 且 Agent 显式 `skip` | SKIPPED | Handler 未执行；状态解锁下游，但不伪造业务输出 |
| 零/多 Tool Call、错误 Tool、`invalid_tool_calls` 或参数不合法 | 修复重试或 FAILED | Handler 尚未执行；默认最多修复两次，第三次协议尝试仍不合法才失败 |
| 异常、超时或不合法结果 | FAILED | 错误保留在任务和步骤快照中 |

`invalid_tool_calls` 如果来自 `function.arguments` JSON 解析失败，Workflow 日志会直接
记录参数类型、长度和 `JSONDecodeError.msg/line/column/position`，并额外通过
`WorkflowAgent damaged original Tool JSON` 完整记录损坏的原始 JSON、模型输入、模型响应
和实际 Tool Schema。发送给模型的下一次修复提示仍只包含固定错误消息与
`line/column/position`；服务端不会自动补全 JSON，也不会把完整坏参数或诊断解析结果交给
Handler。

一个分支等待输入时，引擎仍会尽量继续不依赖该输入的其他并行分支；它不会丢弃已经完成的结果。
教学入口已经迁移为 `tutorial_guidance_service`。它在 `WAITING_INPUT` 时通过普通
`ToolMessage.content + artifact + status` 返回强类型待答项；可信 Continuation 保存真实 Run
和 Interaction 定位。Lead Agent 只展示问题并传递用户下一轮原话，不再自己构造
`task_id`、`interaction_id` 或 `input_patch`。

## 5. 多轮对话如何继续同一个任务

任务等待用户时，当前 Agent Run 可以结束。用户的下一条消息会再次从第 3 节的 Lead Agent 路径开始；
没有常驻协程在后台等用户回复。

### 历史保障检视路径：只用于阅读，不再作为产品调用说明

1. 调用 insurance_coverage_review(action="interactions", task_id=...)；
2. 从返回值读取 task_id、interaction_id 和问题；
3. 将用户回答变成结构化响应；
4. 调用 insurance_coverage_review(action="respond", task_id=..., interaction_id=..., response=...)；
5. Tool 经 `InsuranceService.tasks.respond_to_interaction()` 调用
   `WorkflowEngine.advance()`，继续 DAG。

响应必须且只能是下面三种之一：

| 交互类型 | response 字段 |
| --- | --- |
| 补充输入 | input_patch |
| 批准 / 拒绝 | approved |
| 选择 Dispatch 候选 | selected_candidate_id |

不要用问题文本或列表下标猜 interaction_id。通用任务树中，交互可能属于 child task；返回值里的 task_id
才是应提交回答的真实目标。

### 自然语言不会自动转换成字段

如果 Handler 提示 `/financial/liabilities` 缺失，这个 path 只是“缺哪项事实”的标识，
不是自动写入规则。保障检视的 `TaskInstance.input_data` 只保存检视参数，系统读取的
版本化资料在 `TaskInstance.memory_context`；两者都不允许直接写入客户档案字段。要让
该事实成为后续检视可信输入，应先通过客户档案服务读取完整 `CustomerProfile` 和 version，
只修改 `financial.liabilities`，再把其余字段原样保留的完整文档、`expected_version` 和
实际保障检视 `task_id` 一同提交。HTTP 使用 PUT；对话侧只进入
`insurance_customer_profile_service`，由服务内部执行相同步骤。明确事实提交成功后，
领域服务显式刷新根任务记忆并继续；模型推断 Candidate 未确认时不会刷新。

空数组表示“已确认没有负债”；`null` 或 `None` 表示“仍未知”。客户档案模块会校验
完整 `CustomerProfile`、记录字段来源并递增版本；引擎不会把用户原话自动解析成 JSON，
也不会把任意字段路径自动映射到主体记忆。

### “回答当前任务”与“更新客户档案”不同

| 目的 | 推荐动作 | 结果 |
| --- | --- | --- |
| 只回答当前任务的一项问题 | interactions → respond | input_patch 写入当前 TaskInstance.input_data，精确恢复步骤 |
| 写入客户正式事实，并使用最新档案继续检视 | 进入 `insurance_customer_profile_service`，或 HTTP PUT 提交完整 Profile、version 和实际保障检视 task_id | 档案版本递增；显式刷新根 `memory_context`，取消旧资料请求并继续任务 |

[CustomerProfileService.update_profile()](../verticals/insurance/customer_profile_service.py)
只接受完整文档，并由通用记忆基类在内部计算审计差异。之后
[InsuranceService.update_profile_and_advance()](../verticals/insurance/service.py) 调用
公共 `refresh_memory_context()`；保障检视是纯只读根任务，Engine 会取消旧 INPUT 交互，
把整张 DAG 恢复为 `PENDING` 并从新上下文重算，避免已完成节点继续引用旧档案。它不会
伪造一份 `memory_modules` input patch。

不携带 `task_id` 的独立档案更新只改变正式档案，不会猜测、批量刷新或推进任何任务。

Task focus 只是会话导航状态：它不创建、推进、暂停任务，也不修改客户档案。

## 6. 直接 HTTP API 的路径

保险 Router 位于 [router.py](../integrations/deerflow/router.py)，前缀是 /api/insurance。它和 Tool
最终都调用同一个 InsuranceService。

| 用途 | HTTP 入口 | 服务方法 |
| --- | --- | --- |
| 创建客户档案 | POST /api/insurance/customers | `customer_profiles.create_profile()` |
| 读取客户档案 | GET /api/insurance/customers/{customer_id} | `customer_profiles.read_profile()` |
| 整文档更新 | PUT /api/insurance/customers/{customer_id} | `customer_profiles.update_profile()` |
| 逻辑删除 | DELETE /api/insurance/customers/{customer_id} | `customer_profiles.delete_profile()` |
| 创建保障检视 | POST /api/insurance/customers/{customer_id}/coverage-reviews | start_coverage_review() |
| 查询任务 | GET /api/insurance/tasks/{task_id} | `tasks.get_task()` |
| 读取待答交互 | GET /api/insurance/tasks/{task_id}/interactions | `tasks.get_pending_interactions()` |
| 精确回答 | POST /api/insurance/tasks/{task_id}/interactions/{interaction_id} | `tasks.respond_to_interaction()` |
| 使用冻结快照继续 | POST /api/insurance/tasks/{task_id}/advance | advance_task() |

普通 `advance` 不会读取最新正式档案。若本次档案修改是在回答保障检视的缺失资料，
应通过 `PUT /api/insurance/customers/{customer_id}` 同时提交完整 Profile、version 和实际
等待中的 `task_id`；
领域服务会先更新档案，再显式刷新根 `memory_context` 并继续任务。

HTTP Router 从 request.state.user 取得 owner_id；模型 Tool 从 ToolRuntime 取得 owner_id。两条入口都不相信
请求体或模型参数里伪造的 owner_id。

对于表单、批处理程序或其他后端服务，直接 HTTP API 通常更确定：它不依赖模型是否正确理解意图，也不受
Tool 可见性或提示词影响。

## 7. 状态、并发与恢复

### 常见任务状态

[TaskStatus](models.py) 是任务级状态，[StepStatus](models.py) 是单个 DAG 节点的状态，二者不要混用。

| 状态 | 含义 | 正确下一步 |
| --- | --- | --- |
| READY | 已创建或恢复，可继续推进 | advance |
| RUNNING | 有步骤正在执行 | 等待结果，不要盲目重复提交 |
| WAITING_INPUT | 缺少资料 | 读取 interactions 并提交结构化回答 |
| WAITING_CONFIRMATION | 等待批准 | 回答 approved |
| SUSPENDED | 调用方显式暂停 | 先 resume，再 advance |
| BLOCKED | 没有可推进步骤且没有更具体等待原因 | 检查依赖、步骤状态和定义 |
| COMPLETED | 所有步骤成功完成 | 读取 output_data |
| FAILED | 有步骤失败 | 看 step.error、task.error 和事件 |
| CANCELLED | 任务终止 | 不会自动回滚外部副作用 |

### 两层并发保护

当前引擎有两层保护：

1. **任务级 CAS**：每次保存以 task.id、owner_id 和 revision 做比较并交换。TaskConflictError 表示另一请求已更新
   快照，应先重新读取再决定重试、提示或补偿。
2. **步骤执行租约**：Handler 开始前保存 execution_id 与 lease，运行中续约，提交结果时再次校验。
   失去租约、被取消或过期的旧 worker 不能用晚到结果覆盖新状态。

相关代码在 [engine.py](engine.py) 的执行波次和 [repository.py](repository.py) 的
renew_execution_leases()、commit_execution_outcome() 契约。

进程中断留下的 RUNNING 步骤会在后续 advance() 中按过期 / 超时语义收敛为 FAILED，但引擎不会自动重放
Handler。对于有外部副作用的 Skill，引擎会记录外部效果账本，却不会自动重试或自动补偿；领域代码必须按
业务风险决定如何对账、重试和补偿。

### 内存模式不会跨重启保存

[initialize_insurance_service()](../integrations/deerflow/runtime.py) 没有数据库会话工厂时会使用内存仓储。
这适合测试和本地调试，但进程重启后数据消失，也不能协调多个进程。需要恢复能力时必须使用 SQL 后端。

## 8. 从症状反推代码位置

| 现象 | 首先检查 | 常见原因 |
| --- | --- | --- |
| 浏览器没有流式响应 | Network、Nginx、stream_run() | 请求未到 Gateway，或认证 / 线程权限失败 |
| Run 创建了但模型没有保险 Tool | config.yaml、get_available_tools()、Lead Agent 策略 | 未配置、被 tool group 或 Skill 过滤 |
| Agent 回复了文字但没有任务 | 本轮 tool_calls、对应的 `*_service` Tool 和 `ServiceRequestReceipt` | Lead 没有选中垂直服务，或服务内部 Tool 协议在 Handler 前被拒绝 |
| Workflow LLM 返回普通文本后步骤失败 | WorkflowAgent 协议日志、tool_choice、invalid_tool_calls | 节点要求唯一原生 Tool Call；修复尝试耗尽后以 WorkflowAgentProtocolError 失败 |
| Workflow LLM 返回 invalid_tool_calls | `WorkflowAgent damaged original Tool JSON` 中的 `damaged_original_json`、完整模型消息、完整响应和 `bound_tool_schemas`，以及 `json_decode_error.msg/line/column/position` | Provider 返回的 `function.arguments` 不是合法 JSON；完整现场只进诊断日志，修复提示仍只发送错误位置 |
| allocate-coverage 显示“Tool JSON 连续无效，第三次修复因总时限取消” | `protocol_attempt`、`maximum_protocol_attempts`、`consecutive_tool_json_errors`、`last_protocol_error_type` | 前两次 Tool JSON 解码失败，最后一次修复未在 `agent_timeout_seconds` 总预算内完成；Handler 尚未开始 |
| SkillExecutionTimeoutError | `handler_timeout_seconds`、Handler 自身 I/O timeout、effect ledger | 只有实际 Handler 阶段超过独立预算才使用该异常；不要再把模型准备超时归入此类 |
| Tool 报服务未初始化 | 扩展 entry point、startup()、runtime.py | 扩展未安装、启动失败或生命周期顺序错误 |
| task_id 查不到 | owner_id、task_domain、TaskRepository.get() | 任务不存在、owner 不匹配或任务领域不匹配；三者故意不区分 |
| 一直 WAITING_INPUT | get_pending_interactions() | 没有用正确 task_id + interaction_id 提交结构化回答 |
| 更新档案后没继续 | 档案更新请求是否携带实际保障检视 task_id | 不带 task_id 的独立更新不会猜测要刷新哪个 Task |
| RUNNING 持续很久 | StepExecution 的 execution_id、lease_expires_at、worker 日志、Skill 两个 timeout 字段 | 模型准备或 Handler 卡住、进程中断或租约问题；REQUIRED 恢复窗口为两个独立预算之和 |
| TaskConflictError | revision、并发 Run、暂停 / 取消操作 | 先重新读取快照，不要直接重放有副作用 Handler |
| 重启后数据消失 | runtime.py、数据库配置 | 使用了 memory 后端 |
| 报告使用旧资料 | 根 task.memory_context、captured_at、各模块 version、任务事件 revision | Handler 使用冻结快照；正式更新时必须携带 task_id 走显式 refresh_memory_context() |

推荐断点顺序：

1. [stream_run()](../../../../backend/app/gateway/routers/thread_runs.py)；
2. [start_run()](../../../../backend/app/gateway/services.py)；
3. [run_agent()](../../../../backend/packages/harness/deerflow/runtime/runs/worker.py)；
4. [make_lead_agent()](../../../../backend/packages/harness/deerflow/agents/lead_agent/agent.py)；
5. [垂直服务 Tool](../integrations/deerflow/tools.py) 和 [服务 Adapter](../integrations/deerflow/service_tools.py)；
6. [VerticalServiceRuntime](../services/orchestration.py) 和对应领域服务；
7. [WorkflowEngine.advance()](engine.py)；
8. [TaskStateController](control.py)；
9. [TaskRepository](repository.py) 或 [SQL 持久化实现](persistence.py)。

## 9. 想修改功能时，从哪里开始

| 想改什么 | 首先修改 | 通常还要检查 |
| --- | --- | --- |
| 模型调用保险能力的描述或参数 | [tools.py](../integrations/deerflow/tools.py) | config.example.yaml、Tool 测试、Agent tool group |
| 保险 HTTP 接口 | [router.py](../integrations/deerflow/router.py) | InsuranceService、认证和错误映射测试 |
| 客户字段、校验或事实来源 | [insurance/models.py](../verticals/insurance/models.py)、[profile.py](../verticals/insurance/profile.py) | Subject Memory 兼容性、迁移、测试 |
| 当前保险方案 DAG 拓扑或步骤绑定 | [plan_recommendation/workflow.py](../verticals/insurance/plan_recommendation/workflow.py) | 按当前断代策略同步定义、子 Workflow 和服务输出合同 |
| 历史保障检视计算或 Workflow | `coverage_review/` 历史模块 | 已无产品入口，不再常规修改或作为新实现模板 |
| 通用交互、状态汇总 | [control.py](control.py)、[models.py](models.py) | engine.py、历史快照兼容性 |
| CAS、租约或任务树 | [engine.py](engine.py)、[repository.py](repository.py)、[orchestration.py](orchestration.py) | SQL 与内存仓储一致性、外部副作用安全 |
| 启动、存储选择或路由挂载 | [extension.py](../integrations/deerflow/extension.py)、[runtime.py](../integrations/deerflow/runtime.py) | Gateway extension 生命周期和迁移 |

已经持久化的任务保存 task_name、definition_version 和稳定步骤 ID。修改 DAG 拓扑、步骤语义或输入输出契约时，
通常应发布新版本，而不是让旧任务恢复到一张被悄悄改写的图上。

## 10. 推荐的阅读和验证顺序

第一次阅读不必从 engine.py 每一行开始。建议依次看：

1. 本文第 1、3、4、5 节；
2. [保险 Tool](../integrations/deerflow/tools.py)；
3. [InsuranceService](../verticals/insurance/service.py)；
4. [保障检视 DAG 和 Handler](../verticals/insurance/coverage_review/workflow.py)；
5. [工作流 README](README.md)；
6. [WorkflowEngine](engine.py) 和 [TaskStateController](control.py)；
7. [保险工作流端到端测试](../../../../backend/tests/test_insurance_coverage_workflow.py)；
8. [通用工作流运行时测试](../../../../backend/tests/test_workflow_runtime.py)。

其中 test_missing_fact_waits_then_profile_update_resumes_same_task() 最适合跟读：
它覆盖“缺少负债信息 → 任务等待 → 更新客户档案 → 继续同一 task_id → 任务完成”的完整闭环。

若要深入定义注册、子工作流、Dispatch、SQL 审计和外部效果账本，请继续阅读
[TECHNICAL_GUIDE.md](TECHNICAL_GUIDE.md)。本文的目标是让你从一次输入开始，快速找到下一段真实执行代码。
