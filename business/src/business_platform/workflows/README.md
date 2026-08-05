# 持久化工作流运行时

本模块为基于 DeerFlow 构建的对话式应用提供领域无关的工作流能力。它刻意不接管对话循环：每一轮用户消息仍然先进入主 Agent，由主 Agent 请求本运行时创建、推进、暂停、恢复或取消持久化任务实例。这样的边界可以避免用户被困在一个长期运行的子 Agent 中。

需要了解实现细节、状态机、持久化与扩展方式时，请继续阅读
[技术指南](TECHNICAL_GUIDE.md)。

如果要按方法学习 `WorkflowEngine`，特别是理解 `advance()`、`_advance_one()`、Step DAG
与父子任务树之间的关系，请阅读
[WorkflowEngine 方法学习指南](WORKFLOW_ENGINE_METHOD_GUIDE.md)。

如果要从一次用户 Query 的角度理解 Gateway、Lead Agent 与本模块如何协作，请阅读
[查询处理与 Lead Agent 说明](QUERY_PROCESSING_GUIDE.md)。

## 核心概念

- `TaskDefinition`：由 `SKILL`、`SUBWORKFLOW` 和受控 `ROUTER` 组成的不可变、带版本 DAG，并携带该 Workflow 专属的 `WorkflowAgentDefinition` 与 `input_model`。根任务、交互补丁和 child handoff 共用该 Pydantic 契约。
- `WorkflowStep.agent_mode`：普通 `SKILL` 的节点级执行契约。`REQUIRED` 必须经当前 Workflow 的 LLM 返回唯一 Tool 决定；`DISABLED` 完全跳过模型并直接调用固定 Handler。Router 与 Subworkflow 当前只允许 `REQUIRED`。
- `WorkflowAgent` / `WorkflowToolScope`：每个定义版本拥有独立 LangChain LLM、Prompt、任务消息历史和局部 Skill/Router 表；父子任务只传递显式业务输入和输出，绝不共享 Agent 消息或 Tool schema。
- `SkillDefinition`：单个可复用能力的机器可读契约。它的 `input_model` 既生成 LLM Tool JSON Schema，也保留在服务端执行 Pydantic Validator；只有规范化参数才会进入 Handler。
- `TaskInstance`：可持久化的运行状态，包括输入、各步骤结果、带稳定 ID 的交互记录、任务树谱系和乐观锁版本。
- `WorkflowEngine`：并行执行已就绪的同级 Skill，并以任务树调度子流程；在追问、确认、选择或子任务屏障处停止，并持久化每次状态变化。
- `ExecutionPolicy` / `WorkflowStepExecutor`：Engine 的可替换执行边界。默认 `AgentStepExecutor` 以每台 Engine 最多 8 个并发槽位执行 LLM 节点或直接节点；`REQUIRED` 使用独立的 `agent_timeout_seconds` 完成 `prepare_step()`，仅在 `EXECUTE` 后使用 `handler_timeout_seconds` 调用 `execute_prepared_step()`，`DISABLED` 则只在 Handler 预算内调用 `execute_step_directly()`。
- `TaskRepository` / `TaskFocusRepository`：前者保存任务状态，后者保存宿主会话中的当前任务焦点；两者都有内存与 SQL 实现。
- `TaskListCursor` / `TaskListPage`：稳定的 seek pagination 契约；避免列表展示在深页使用 OFFSET 或加载全部任务。
- `WorkflowPipeline`：开发期的声明式 Builder；按串行、并行和扇出阶段编译为既有的 `TaskDefinition` / `WorkflowStep`，不是新的运行时状态机。
- `WorkflowCatalog` / `TaskRegistration`：应用启动期将完整任务（定义 + Skill Handler）装配为可复用 `WorkflowEngine` 的静态目录。

内部实现按职责协作：`engine.py` 保留稳定的公开 API 与跨任务推进队列；`control.py` 处理
步骤状态、交互和汇总归约；`routing.py` 处理受控 Router；`orchestration.py` 处理受管任务树；
`execution.py` 执行 Handler；`repository.py` 与 `persistence.py` 提供存储。领域代码仍只应依赖
本包公开入口，不需要感知这些内部文件。

## 声明式定义新任务

新任务应优先使用 `workflow()` 描述稳定的阶段，再由 `build()` 生成版本化 DAG。阶段名只在构建时展开；持久化恢复依赖的仍是稳定步骤 ID，因此发布后的 ID 或拓扑变化必须使用新的任务版本。

```python
from pydantic import BaseModel, ConfigDict, Field


class CoverageReviewInput(BaseModel):
    """保障检视任务在创建时接收的业务输入。"""

    model_config = ConfigDict(extra="forbid")

    profile_id: str = Field(min_length=1)


definition = (
    workflow(
        "coverage-review",
        workflow_namespace="insurance",
        version="2",
        agent=WorkflowAgentDefinition(system_prompt="只准备当前步骤的受控业务参数。"),
        input_model=CoverageReviewInput,
    )
    .parallel("collect", profile="load-profile", policies="load-policies")
    .fan_out(
        "analyze",
        items=dimensions,
        key=lambda dimension: dimension.value,
        target=lambda dimension: f"analyze-{dimension.value}",
        after="collect",
    )
    .parallel("reports", customer="render-customer-report", after="analyze")
    .build()
)
```

随后用 `TaskRegistration` 打包该定义及其 `SkillBinding`，并在应用启动期加入 `WorkflowCatalog`。Catalog 会在创建引擎前校验每个步骤引用的精确 Skill 版本，避免缺失 Handler 在运行时才失败。它是静态装配层：不会把任务注册持久化，也不允许用户或 LLM 运行时加入任务。

子流程使用同一 DSL 声明为固定版本引用；它会编译为 `SUBWORKFLOW` 节点，而不是在
Handler 中递归调用引擎：

```python
from pydantic import BaseModel, ConfigDict, Field


class InsuranceCaseInput(BaseModel):
    """保险案件主流程跨轮保存的业务输入。"""

    model_config = ConfigDict(extra="forbid")

    case_id: str = Field(min_length=1)


definition = (
    workflow(
        "insurance-case",
        workflow_namespace="insurance",
        version="1",
        agent=WorkflowAgentDefinition(system_prompt="只处理本工作流自己的步骤。"),
        input_model=InsuranceCaseInput,
    )
    .step("collect", "collect-case")
    .subworkflow(
        "review",
        "common",
        "coverage-review",
        definition_version="2",
        after="collect",
    )
    .step("publish", "publish-result", after="review")
    .build()
)
```

定义装配时会验证子任务的 `workflow_namespace`、名称和版本存在，依据
`namespace_dependencies` 拒绝未授权的跨命名空间调用，并拒绝任意跨定义嵌套环。
`task_domain` 不由 child 定义决定：公共 Subworkflow 仍继承根任务领域，使完整任务树
保持同一个 Repository 查询与生命周期隔离边界。Router 与外部等待也沿用这种显式
节点模型，不会伪装成普通 Skill。

## 受控动态选择

`router()` 让开发者在不开放任意执行权限的前提下选择后续 Skill 或子工作流：

```python
from pydantic import BaseModel, ConfigDict, Field


class CaseRoutingInput(BaseModel):
    """路由工作流用于选择处理分支的业务输入。"""

    model_config = ConfigDict(extra="forbid")

    case_id: str = Field(min_length=1)


definition = (
    workflow(
        "case-routing",
        workflow_namespace="insurance",
        version="1",
        agent=WorkflowAgentDefinition(system_prompt="只在声明的候选中提出路由建议。"),
        input_model=CaseRoutingInput,
    )
    .router(
        "route",
        candidates={"standard": skill("standard-review", "2"), "manual": skill("manual-review")},
        rule="risk-policy",
        require_confirmation=True,
    )
    .build()
)
```

Rule 在启动期注册，只能返回上述白名单的允许子集和可选推荐。当前 Workflow 的独立 LLM
会被强制调用只包含候选 ID 枚举的唯一 Router Tool，并关闭并行 Tool Call；该建议仍须经过 Rule 与静态白名单复核，
不能直接选择或执行分支。Router 默认进入 `WAITING_SELECTION`，调用方读取该步骤对应的
`WorkflowInteraction` 后，以
`WorkflowInteractionResponse(selected_candidate_id="standard")` 精确确认推荐或改选。
Rule 还可以返回可选 `RouterRuleResult.selection_prompt`：它适合根据受检
`dependency_outputs` 确定性展示本次选择所需的大纲、报告或草稿。
`RouterCoordinator` 只把该文本投影到 `RouterSelectionRequest.prompt`；它不会从 prompt
解析候选或赋予文本执行权限，未提供时继续使用版本化 `RouterDefinition.prompt`。
Rule 允许集、LLM 建议、最终候选及精确版本都会写入步骤快照。

## 统一跨轮交互与任务焦点

新调用方应以 `WorkflowInteraction` 作为追问、确认和 Router 选择的共同展示契约，而不是
分别读取 `pending_inputs`、`confirmation_request` 与 `pending_selections`。每一项都带实际
等待任务的 `task_id` 和稳定 `id`；答案只投递给这一个任务和这一个交互：

```python
interactions = await engine.get_pending_interactions(
    root_or_child_task_id,
    owner_id=user_id,
    task_domain="insurance",
)
interaction = interactions[0]

task = await engine.respond_to_interaction(
    interaction.task_id,
    owner_id=user_id,
    task_domain="insurance",
    interaction_id=interaction.id,
    response=WorkflowInteractionResponse(
        input_patch={"profile_id": "customer-profile-42"}
    ),
)
```

确认使用 `WorkflowInteractionResponse(approved=True)`，Router 选择使用
`WorkflowInteractionResponse(selected_candidate_id="standard")`。`advance()` 不接收按步骤
广播的输入、确认或选择参数；UI/Agent 必须先读取交互 ID，再以精确接口提交对应回答。

首次成功回答会在 `WorkflowInteraction.resolved_response_fingerprint` 保存规范化
SHA-256 指纹，而不复制回答正文。相同 `interaction_id` 携带完全相同回答时，
`respond_to_interaction()` 将其视为并行 Tool Call 或网络重试产生的幂等重放，直接返回
权威快照且不重复推进 DAG；同一 ID 携带不同回答仍明确报冲突，`CANCELLED` 记录也不会
被恢复。两个请求并发看到 `PENDING` 时，CAS 失败方只重读一次最新快照并比较指纹，不会
盲目重试状态转换。

`set_focus(task_id, owner_id=..., task_domain=..., scope_id=thread_id)` 只保存一个任务
领域内的会话导航焦点，不改变任务状态或执行 Skill；`get_focused_interactions(...)`
随后可读取该焦点任务树中的待答项。同一 thread 可以分别保存保险和其它领域的焦点。
生产环境在装配 Engine 时传入 `SqlTaskFocusRepository`，即可令焦点跨进程保存。

## 子流程与任务树

每个 `SUBWORKFLOW` 步骤只会创建一个独立、可持久化的 child `TaskInstance`。创建与
父步骤写入 child ID 使用同一原子提交；child 会继承 task_domain、owner、subject、
thread、根任务 ID、深度及由父 Workflow LLM 按 child `input_model` 生成的 Tool Schema 构造、再经
原始 Pydantic Model 校验的显式 handoff，并在
`input_data["__workflow_parent__"]` 中取得只读的父级元数据。父任务的完整输入和
`agent_messages` 不会隐式复制给 child。

父 Agent 生成 handoff 时同样被强制调用当前 Subworkflow 节点的唯一控制 Tool，并关闭
并行 Tool Call；普通文本不能替代结构化 handoff。

- 父步骤进入 `WAITING_CHILD`，父任务不会复制 child 的问题或确认；通过树级
  `get_pending_interactions()` 取得的交互会携带 child `task_id`，答案必须精确投递给它。
- child `COMPLETED` 时，其 `output_data` 深拷贝到父步骤输出，父 DAG 自动继续推进。
- child `FAILED` 或被直接取消时，父步骤失败，尚未结束的受管 sibling child 会被取消。
- `get_task_tree(task_id, owner_id=..., task_domain=...)` 可从任意节点读取根任务及全部受管后代，供 Agent
  或 UI 选择当前交互焦点。
- `suspend(parent)` 与 `cancel(parent)` 用一次多任务 CAS 分别传播到所有未终态后代。
  `resume(parent)` 只恢复父任务，child 必须显式恢复，避免意外恢复用户单独暂停的任务。

## 中断语义

`suspend()` 是可恢复的用户操作，会完整保留步骤输出和待回答问题；`cancel()` 是终态操作，且不会回滚已经发生的外部副作用。任务树不强制界面采用单一调用栈：同一时间可以存在多个活动任务实例，当前对话焦点仍由调用方决定。

引擎每次只推进到下一个稳定屏障。Skill 可以返回 `InputRequest`、
`ConfirmationRequest` 或带静态 `ReviewPolicy` 的 `ReviewRequest`，当前 Agent Run
随即结束，后续用户消息再调用 `advance()`。等待用户时不会保留仍在运行的 Python 协程。

### 受控反馈边

基础 `depends_on` 图始终保持 DAG。需要“修改—重新生成—确认”的步骤在
`WorkflowStep.review_policy` 中声明固定 `revise_to_step_id` 和默认 16 次的
`max_revisions`。Handler 返回 `ReviewRequest` 后，Engine 分配单调递增的
`reviewed_revision`：

- `accept` 把当前暂存输出提交到 `output_data`；
- `revise` 必须携带当前 revision 和非空修改意见；Engine 保存被替换输出，取消旧交互，
  失效固定目标及其后代，并把修改意见、目标上一版输出和 Review 来源输出放进
  `SkillExecutionContext.revision_feedback`；
- 目标只能是 Review 步骤自身或其静态祖先，用户、LLM 和 Handler 均不能动态指定；
- `WorkflowCatalog` 拒绝反馈重放区间中的 `WRITE`、`IRREVERSIBLE` 和
  Subworkflow，确保修改循环不会重复真实写入或遗留 child；
- 第 `max_revisions + 1` 次 revise 会使步骤和任务稳定失败，不会留下可无限回答的
  待审交互。

默认 `AgentStepExecutor` 以每台 Engine 最多 8 个槽位执行同波 Skill，并按
`WorkflowStep.agent_mode` 分流：

- `REQUIRED`：当前 Workflow 的 LLM 只绑定当前步骤唯一 Tool，同时设置
  `tool_choice=<当前 Tool>` 与 `parallel_tool_calls=False`。必需节点只能显式返回
  `execute` 或 `request_input`；`allow_skip=True` 的可选节点才额外允许显式
  `skip`。零 Tool Call、多个 Tool Call、错误名称、`invalid_tool_calls`、非法外层结构
  或不符合 `input_model` 的参数都是 `WorkflowAgentProtocolError`，默认总共尝试三次，
  且修复期间绝不调用 Handler。
- `DISABLED`：不执行 `bind_tools()` 或 `ainvoke()`，不产生 `StepAgentDecision` 与
  Agent 消息，直接以受检任务输入和依赖输出调用固定 Handler。当前只允许普通
  `SKILL` 使用，且禁止与 `allow_skip=True` 组合。

模型请求中的 `dependency_statuses` 让下游明确识别已执行和未执行的依赖。完整输入
JSON Schema 只存在于当前唯一 Tool parameters，不会再复制进 request payload；
Subworkflow child input Schema 采用同一规则。服务端仍校验 Tool 名、Skill 版本、
Prompt/模型标识，并使用 `input_model` 执行 Pydantic Validator 和 JSON 规范化后，才把
`prepared_input` 交给 Handler。`REQUEST_INPUT` 是正常等待决定，不进入协议修复；
Handler 已开始执行后的异常也不会触发模型协议重试。

成功的 assistant 历史将完整 `content` 与带非空 `id` 的原生 `tool_calls` 分开保存，
作为持久化审计记录。发送给模型时不会原样回放：旧 user 请求只投影步骤身份、attempt
和 revision 文字指令，删除旧 Schema、`input_data`、`dependency_outputs` 与候选输出；
旧 Tool args 只投影 `action/reason`。当前 request payload 中的最新 `input_data`、
`dependency_outputs` 和完整 `revision_feedback` 是唯一业务事实快照。模型回放先恢复
紧凑的 `AIMessage(..., tool_calls=...)`，再为每个调用立即合成
`ToolMessage(content='{"status":"accepted"}', tool_call_id=<原始 id>)`，保证发送给
OpenAI 兼容 Provider 的每个 assistant Tool Call 都有对应结果，不能直接被下一条
`HumanMessage` 截断。合成消息不写回 `agent_messages`，也不复制 Handler 输出；真实步骤
结果仍通过 `dependency_outputs` 提供给下游。缺失 Tool Call ID 的当前消息会直接被拒绝，
旧的“把 Tool Call 编成普通 JSON 文本”结构不读取或迁移。模型与 Engine 日志会记录
task/workflow/step/execution 关联键、`step.skill`、实际模型、`bound_model.kwargs`
中的 Tool function 名称、Tool Call 摘要、`finish_reason`、协议重试次数，以及
`AIMessage.content_blocks`。content block 日志会保留 `type`；text block 额外保留受限
`text` 摘要，tool-call block 额外保留 `name` 与受限 `args.reason` 摘要。所有正文和
reason 都会截断，且不记录完整原始 arguments。

模型准备/协议修复的总上限来自 `SkillDefinition.agent_timeout_seconds`，Handler 的独立
上限来自 `handler_timeout_seconds`；前者不会挤占后者。准备超时会抛
`WorkflowAgentPreparationTimeoutError` 并保留 `last_protocol_error`。当默认三次协议
尝试中前两次均为 Tool JSON 解码错误、第三次被模型总预算取消时，错误以“Tool JSON
连续无效，第三次修复因总时限取消”开头；实际 Handler 超时才抛
`SkillExecutionTimeoutError`。两类超时都会使步骤和任务失败，不会自动重放。同步
Handler 默认在线程池运行；Python 无法强制终止已经开始的线程，因此有外部副作用的
Handler 仍须保持幂等，并为其 I/O 设置自身超时。宿主可在
`WorkflowCatalog.create_engine()` 时传入 `ExecutionPolicy` 或自定义
`WorkflowStepExecutor`，接入队列或远程 Worker。

## 安全性与确定性

- 定义加载时会拒绝未知依赖、单定义循环、缺失的精确子流程引用和跨定义嵌套环。
- Review 反馈边不加入静态依赖图；定义加载和 Catalog 装配会分别校验目标祖先关系与
  重放区间副作用。
- 任务读取与生命周期操作必须同时携带 `owner_id` 和 `task_domain`；仅知道任务 ID
  或仅属于同一 owner 都不代表可以跨垂直领域访问。
- Repository 保存采用乐观锁版本，防止并发对话轮次静默覆盖状态。
- 相互独立的步骤可以并行；默认执行器会限制每台 Engine 的实际 Handler 并发数。副作用等级必须在 `SkillDefinition` 中声明，并由应用 Guardrail 执行限制。
- 确定性输入检查、格式转换和纯 Python 计算应优先使用 `StepAgentMode.DISABLED`；内容理解、生成和需要语义判断的节点使用 `REQUIRED`。
- 不支持 Skill 隐式递归调用。复用关系必须表示为显式 DAG 或子任务，确保依赖、树谱系和审计事件保持可见。

## 最小示例

```python
registration = task_registration(task_definition, bind_skill(skill_definition, handler))
engine = WorkflowCatalog((registration,)).create_engine(
    repository,
    model_factory=create_workflow_model,
)
task = await engine.start(
    workflow_namespace="insurance",
    task_domain="insurance",
    task_name="coverage-review",
    owner_id=user_id,
    subject_id=customer_id,
)
task = await engine.advance(
    task.id,
    owner_id=user_id,
    task_domain="insurance",
)
```

应用层应通过领域服务暴露任务状态，不应把 Repository 对象直接交给 LLM Tool。
