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

- `TaskDefinition`：由 `SKILL`、`DISPATCH` 和 `SUBWORKFLOW` 组成的不可变、带版本 DAG，并携带该 Workflow 专属的 `WorkflowAgentDefinition` 与 `input_model`。配置 Workflow Convergence 时，还必须声明唯一的 `result_step_id` 与 `result_model`。
- `WorkflowStep.agent_mode`：只属于普通 `SKILL` 的节点级执行契约。`REQUIRED` 必须经当前 Workflow 的 LLM 返回唯一 Tool 决定；`DISABLED` 完全跳过模型并直接调用固定 Handler。`DISPATCH` 是否调用 LLM 由 `selector` 决定，`SUBWORKFLOW` 使用自己的 handoff 准备协议；两者的 `agent_mode` 都必须为 `None`。
- `WorkflowStep.allow_request_input`：只控制 `REQUIRED` 普通 `SKILL` 的 WorkflowAgent 能否在 Handler 前主动补问。设为 `False` 后，当前唯一 Tool Schema 会移除 `request_input` 分支，响应解析和执行前复核也会拒绝越权动作；Handler 确定性返回的 `SkillNeedsInput` 不受影响。
- `WorkflowAgent` / `WorkflowToolScope`：每个定义版本拥有独立 LangChain LLM、Prompt、任务消息历史和局部 Skill/Dispatch 表；父子任务只传递显式业务输入和输出，绝不共享 Agent 消息或 Tool schema。
- `TaskMemoryContext` / `TaskMemoryCoordinator`：把服务启动时关联的全部
  `SubjectMemoryModuleSnapshot` 自动固化到根任务。记忆与 `input_data` 分开；child 和
  Workflow Run 通过根任务读取，不复制快照。
- `SkillDefinition`：单个可复用能力的机器可读契约。它的 `input_model` 既生成 LLM Tool JSON Schema，也保留在服务端执行 Pydantic Validator；只有规范化参数才会进入 Handler。
- `SkillNeedsInput` / `SkillCandidate`：Handler 的两个正常返回分支。前者保存追问和可继续使用的 `continuation_state`；后者保存待评价的 Candidate，以及评价通过后才展示的可选 `ConfirmationRequest`。
- `ConvergencePolicy` / `Evaluator`：把“结果够不够好”从 Handler 中拆出来。Policy 可以配置在 `WorkflowStep` 或 `TaskDefinition`；Evaluator 支持 Rule、AI、Human、External 和 Composite，统一返回 `ACCEPT`、`ITERATE`、`NEEDS_HUMAN` 或 `FAIL`。
- `TaskInstance`：可持久化的运行状态，包括输入、根任务记忆上下文、各步骤结果、带稳定 ID 的交互记录、任务树谱系、循环预算和乐观锁版本。它可表示直接运行、Workflow 逻辑 Supervisor 或某一轮内部 Workflow Run。
- `LoopExecution` / `IterationRecord`：分别保存当前循环游标和每轮不可覆盖的审计记录。Candidate 被接受前不会进入正式 `output_data`，旧 Candidate 或旧 Workflow Run 也不会被清空。
- `WorkflowEngine`：并行执行已就绪的同级 Skill，并以任务树调度子流程；在追问、评价、外部等待、确认、选择或子任务屏障处停止，并持久化每次状态变化。
- `ExecutionPolicy` / `WorkflowStepExecutor`：Engine 的可替换执行边界。默认 `AgentStepExecutor` 以每台 Engine 最多 8 个并发槽位执行 LLM 节点或直接节点；`REQUIRED` 使用独立的 `agent_timeout_seconds` 完成 `prepare_step()`，仅在 `EXECUTE` 后使用 `handler_timeout_seconds` 调用 `execute_prepared_step()`，`DISABLED` 则只在 Handler 预算内调用 `execute_step_directly()`。
- `TaskRepository` / `TaskFocusRepository`：前者保存任务状态，后者保存宿主会话中的当前任务焦点；两者都有内存与 SQL 实现。
- `TaskListCursor` / `TaskListPage`：稳定的 seek pagination 契约；避免列表展示在深页使用 OFFSET 或加载全部任务。
- `WorkflowPipeline`：开发期的声明式 Builder；按串行、并行和扇出阶段编译为既有的 `TaskDefinition` / `WorkflowStep`，不是新的运行时状态机。
- `WorkflowCatalog` / `TaskRegistration`：应用启动期将完整任务（定义 + Skill Handler）装配为可复用 `WorkflowEngine` 的静态目录。

内部实现按职责协作：`engine.py` 保留公开 API、Convergence 状态机与跨任务推进队列；
`evaluation.py` 定义评价协议和用量归一化；`registry.py` 保存当前 Workflow 局部可见的
Evaluator 和 Dispatch Rule；`control.py` 处理步骤状态、交互和汇总归约；
`dispatching.py` 处理受控 Dispatch；
`orchestration.py` 处理受管任务树；`execution.py` 执行 Handler；`repository.py` 与
`persistence.py` 提供存储；`memory.py` 负责把主体记忆目录转换为纯数据任务上下文。
领域代码仍只应依赖本包公开入口，不需要感知这些内部文件。

## 自动任务记忆

需要把某个服务关联的长期主体记忆自动保存到任务时，只在服务装配处传一次目录：

```python
memory_catalog = SubjectMemoryCatalog(memory_modules)
tasks = WorkflowTaskService(
    engine,
    task_domain="insurance",
    memory_catalog=memory_catalog,
)
```

之后，`start_task(subject_id=...)` 会在创建根任务前自动采集全部模块。需要主体的定义应
声明 `TaskDefinition.requires_subject=True`；统一 Task 工厂会同时约束根任务、Subworkflow
child 和 Workflow Convergence Run，空主体在持久化和节点执行前就被拒绝。`subject_id`
写入后是创建期身份，Workflow 外没有 `bind_subject()` 特殊入口，`SkillNeedsInput` 和
`SkillCandidate` 也不能要求后绑定或换绑。Engine 不从 `input_data` 猜测哪个字段是主体；
领域 Service 必须在启动前完成身份型字段收集，并把解析后的主体显式传给 `start_task()`。

普通 `advance` 始终使用冻结快照。正式记忆经过领域规则提交成功后，调用
`tasks.refresh_memory_context(...)` 才会显式生成新快照。该入口只接受根
`WAITING_INPUT` 任务，而且整张 DAG 必须由没有 Node Convergence 的 `NONE`/`READ`
普通 Skill 构成；Engine 会从 DAG 开头重新计算，避免已完成节点与等待节点混用不同
记忆版本。业务输入、累计 attempts/usage 和历史交互审计仍保留，基于旧记忆的步骤输出
会清空。含 Dispatch、Subworkflow、Workflow/Node Loop 或写操作的复杂任务应启动新任务。
SQL 任务事件保留每个 revision 的完整 payload；本功能使用原有 JSON
`payload_json`，不需要为每一种记忆增加数据库列。

持久化与 AI 可见性分开。`WorkflowAgentDefinition.include_memory_context` 默认
`False`；明确开启的 Workflow 才会把根记忆加入自己的 Agent 请求。Python Handler、
Dispatch Rule 和 Evaluator 通过各自执行上下文读取深拷贝，不能通过任务快照写回正式记忆。
`memory_context` 仍是唯一规范化事实源；开关开启后，实际发给模型的请求会按既有审计
规则完整保存在 `agent_messages`，因此消息历史中可能留有当次请求副本，但 child 不会
拥有第二份可独立刷新的 `memory_context`。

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
        handoff_mode=SubworkflowHandoffMode.LLM,
        handoff_prompt="只交接 coverage-review 输入合同要求的已确认案件事实。",
        after="collect",
    )
    .step("publish", "publish-result", after="review")
    .build()
)
```

定义装配时会验证子任务的 `workflow_namespace`、名称和版本存在，依据
`namespace_dependencies` 拒绝未授权的跨命名空间调用，并拒绝任意跨定义嵌套环。
`task_domain` 不由 child 定义决定：公共 Subworkflow 仍继承根任务领域，使完整任务树
保持同一个 Repository 查询与生命周期隔离边界。Dispatch 与外部等待也沿用这种显式
节点模型，不会伪装成普通 Skill。

`handoff_mode` 没有默认值。字段能从父业务输入和固定依赖输出确定取得时，应使用
`SubworkflowHandoffMode.MAPPER`，同时填写稳定 `mapper_name`，并通过父
`TaskRegistration.subworkflow_mappers` / `bind_subworkflow_input_mapper()` 局部绑定 Python
Mapper；只有确实需要语义判断时才使用上例的 `LLM`。Mapper 失败不会自动改用 LLM。

## 受控动态选择

`dispatch()` 让开发者在不开放任意执行权限的前提下选择一个后续 Skill 或子工作流：

```python
from pydantic import BaseModel, ConfigDict, Field


class CaseDispatchInput(BaseModel):
    """派发工作流用于选择处理分支的业务输入。"""

    model_config = ConfigDict(extra="forbid")

    case_id: str = Field(min_length=1)


definition = (
    workflow(
        "case-dispatch",
        workflow_namespace="insurance",
        version="1",
        agent=WorkflowAgentDefinition(system_prompt="只在声明的候选中提出派发建议。"),
        input_model=CaseDispatchInput,
    )
    .dispatch(
        "dispatch",
        candidates={"standard": skill("standard-review", "2"), "manual": skill("manual-review")},
        selector=DispatchSelector.RULE_AND_LLM,
        confirmation=DispatchConfirmation.WHEN_AMBIGUOUS,
        rule_name="risk-policy",
        selector_prompt="请在规则允许的候选中选择最合适的一项。",
        confirmation_prompt="规则与模型没有形成一致结论，请选择处理方式。",
    )
    .build()
)
```

`selector` 和 `confirmation` 都必须显式填写。`RULE` 只运行已在启动期注册的 Python
Rule，不调用 LLM；`LLM` 只调用当前 Workflow 的独立 LLM；`RULE_AND_LLM` 固定先运行
Rule，再让 LLM 从 Rule 的合法子集中选择，即使合法集合只有一项也不会短路模型调用。
LLM 只绑定一个候选 ID 为枚举的 Dispatch Tool，并关闭并行 Tool Call。

Rule 返回 `DispatchRuleResult`，其中 `allowed_candidate_ids` 是不能绕过的硬约束，
`recommended_candidate_id` 是可选推荐。Rule 与 LLM 推荐一致时形成共识；两者推荐不同，
或当前 Selector 没能形成唯一结论时才算歧义。`ALWAYS` 总会创建选择交互，
`WHEN_AMBIGUOUS` 只在歧义时创建，`NEVER` 遇到歧义会确定性失败。人工选择只能落在 Rule
允许的候选中。调用方读取 `WorkflowInteraction` 后，以
`WorkflowInteractionResponse(selected_candidate_id="standard")` 精确选择。

Rule 还可以返回可选的 `DispatchRuleResult.confirmation_prompt`，根据受检
`dependency_outputs` 确定本次选择的展示文本；`DispatchCoordinator` 只负责投影文本，
不会从文本解析候选或赋予执行权限。合法集合、Rule/LLM 推荐、最终候选及精确版本都会写入
`StepExecution.dispatch_decision`，恢复时不会重新运行 Selector。

## 统一跨轮交互与任务焦点

新调用方应以 `WorkflowInteraction` 作为追问、确认和 Dispatch 选择的共同展示契约，而不是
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

确认使用 `WorkflowInteractionResponse(approved=True)`，Dispatch 选择使用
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

每个 `SUBWORKFLOW` 步骤在每个 Node iteration 中至多创建一个独立、可持久化的 child
`TaskInstance`。未配置 Node Convergence 时只有第一轮，因此仍只创建一个 child；配置后
每轮会保留自己的 child，不能复用或覆盖上一轮。创建与父步骤写入 child ID 使用同一
原子提交；child 会继承 task_domain、owner、subject、thread、根任务 ID 和深度。父调用边
使用 `SubworkflowCallDefinition` 同时冻结精确 target 与 handoff 策略：`MAPPER` 调用当前
父 Workflow 局部注册的确定性函数，`LLM` 才由 `WorkflowAgent` 按 child `input_model`
生成的 Tool Schema 准备输入。两条路径都要再经 child 的原始 Pydantic Model 校验，并在
`input_data["__workflow_parent__"]` 中取得只读的父级元数据。父任务的完整输入和
`agent_messages` 不会隐式复制给 child。

Mapper 只接收去除编排保留字段的父任务业务快照、直接依赖、冻结记忆和获准传递的迭代
反馈；它不能填写任务树身份，也不能访问易变外部状态。Mapper 返回
`SubworkflowInputMapperResult`，LLM 返回唯一控制 Tool 结果，Runtime 最终统一保存
`SubworkflowHandoffDecision`。Mapper 路径不创建模型消息或 Usage；包含 LLM 的路径强制
唯一 Tool 并关闭并行 Tool Call，普通文本不能替代结构化 handoff。

`REQUEST_INPUT` 回答后会用最新业务输入重新运行当前策略。Node Convergence 开始新
iteration、或 Workflow Convergence 创建新 Run 时也会重新 preparation；Mapper/LLM 异常、
child Model 拒绝和 child 创建失败都作为真实 Subworkflow Step 的强类型失败处理，不存在
Mapper 到 LLM 的隐式回退。

- 父步骤进入 `WAITING_CHILD`，父任务不会复制 child 的问题或确认；通过树级
  `get_pending_interactions()` 取得的交互会携带 child `task_id`，答案必须精确投递给它。
- 直接 child `COMPLETED` 时使用其 `output_data`；配置 Workflow Convergence 的 child
  由 `WorkflowSupervisor` 把已接受 Run 的 `result_data` 作为正式 child 结果。父步骤只
  读取正式结果，随后父 DAG 自动继续推进。
- child `FAILED` 或被直接取消时，父步骤失败，尚未结束的受管 sibling child 会被取消。
- `get_task_tree(task_id, owner_id=..., task_domain=...)` 可从任意节点读取根任务及全部受管后代，供 Agent
  或 UI 选择当前交互焦点。
- `suspend(parent)` 与 `cancel(parent)` 用一次多任务 CAS 分别传播到所有未终态后代。
  `resume(parent)` 只恢复父任务，child 必须显式恢复，避免意外恢复用户单独暂停的任务。

## 中断语义

`suspend()` 是可恢复的用户操作，会完整保留步骤输出、循环游标和待回答问题；
`cancel()` 是终态操作，且不会回滚已经发生的外部操作。等待用户或外部评价时，Engine
会先持久化状态并结束当前调用，不会保留仍在运行的 Python 协程。后续回答或回调通过
稳定的 interaction/evaluation ID 和当前 `candidate_revision` 精确恢复。

Handler 的正常返回只有两类：

- `SkillNeedsInput`：本轮还不能形成 Candidate。Engine 进入 `WAITING_INPUT`，并把
  `continuation_state` 保存到当前 `StepExecution.output`。用户补充资料后继续同一个
  iteration；已经保存的资料不会自动撤回。若下一次仍缺资料，Handler 可以在原状态上只
  追加新的 `InputRequest`，因此用户不需要重复提交已经保存的字段。
- `SkillCandidate`：本轮已经形成一个待评价结果。它可以附带
  `post_accept_confirmation_request`，但该确认只有在 Convergence 接受 Candidate 后才会
  显示。

普通 `REQUIRED` Skill 从依赖满足到稳定边界的主流程如下：

```text
依赖满足
  ↓
WorkflowAgent 准备（REQUIRED 模式）
  ├─ REQUEST_INPUT → WAITING_INPUT
  ├─ SKIP          → SKIPPED
  └─ EXECUTE
       ↓
     Handler 执行一次并返回
       ├─ SkillNeedsInput → WAITING_INPUT
       └─ SkillCandidate
            ├─ 未配置 Convergence → 可选确认 → COMPLETED
            └─ 已配置 Convergence → CANDIDATE_READY → EVALUATING
```

`DISABLED` 节点跳过 `WorkflowAgent`，直接从 Handler 分支开始。Handler 抛异常或超时会使
步骤失败；质量不合格必须由 Evaluator 返回 `ITERATE`，不会把执行异常伪装成质量循环。
完整状态分流见
[技术指南：普通 SKILL 节点与 Convergence](TECHNICAL_GUIDE.md#53-普通-skill-节点与-convergence)。

### Convergence 质量循环

基础 `depends_on` 图始终保持 DAG。Convergence 不再把某个旧节点及其后代清空，也不
接收动态跳转目标：

- `WorkflowStep.convergence` 只重新执行当前 Node。若该 Node 是 `SUBWORKFLOW`，每轮
  创建一个新的 child `TaskInstance`，旧 child 继续保留在任务树中。
- `TaskDefinition.convergence` 重新执行整个 Workflow，但由逻辑
  `WorkflowSupervisor` 为每轮创建独立 `WORKFLOW_RUN`。旧 Run 保留为 rejected、failed、
  cancelled 或 accepted。
- 需要同时重做多个 Node 时，先把这些 Node 提取成一个有明确输入和正式结果的
  Subworkflow，再在它的 `TaskDefinition` 上配置 Convergence。本模块不提供 Region Loop
  或运行时 `goto`。

Node 和 Workflow 共用同一套评价结果：

```text
Candidate
  ↓
Evaluator
  ├─ ACCEPT       → 可选 Confirmation → COMMIT / COMPLETED
  ├─ ITERATE      → 保存反馈和本轮审计 → 创建下一 iteration
  ├─ NEEDS_HUMAN → HumanEvaluator → WAITING_REVIEW
  └─ FAIL         → FAILED
```

Rule、AI、Human、External 和 Composite Evaluator 通过同一
`EvaluationDispatch` 协议接入。AI 可以直接 `ACCEPT`；Human 把用户的 `accept` 映射为
`ACCEPT`，把带非空 `instructions` 的 `revise` 映射为 `ITERATE`，把 `reject` 映射为
`FAIL`。External 返回前进入 `WAITING_EXTERNAL_EVALUATION`。Composite 按声明顺序执行，
保存稳定的 component evaluation ID，并按 `FAIL > ITERATE > NEEDS_HUMAN > ACCEPT`
归约；嵌套 Composite 在装配期被拒绝。

非 Human 主 Evaluator 必须配置 `escalation_evaluator`，且该引用必须指向
`HumanEvaluator`。主 Evaluator 动态返回 `NEEDS_HUMAN`、预算耗尽需要人工判断，或
`on_evaluator_error` 选择转人工时，都使用这一入口。`ReviewRequest` 因此仍然存在，但
只能由 HumanEvaluator 根据当前 Candidate 生成；Handler 不再创建它，也不存在
`ReviewPolicy`、`revise_to_step_id` 或后代原地回退。

`ConvergencePolicy.pass_feedback_to_producer` 控制 `ITERATE` 后是否把上一轮
`IterationFeedback` 提供给下一轮 Producer，默认值为 `True`：

```python
ConvergencePolicy(
    evaluator=quality_evaluator.ref,
    escalation_evaluator=human_evaluator.ref,
    max_iterations=5,
    pass_feedback_to_producer=True,
)
```

反馈包含未接受原因 `reason`、可执行修改要求 `instructions`、结构化 `issues` 和上一版
`previous_candidate`。设置为 `False` 时，下一轮 WorkflowAgent、包含 LLM 的
Dispatch/Subworkflow 准备过程和 Handler 都看不到本层反馈；但 `IterationRecord.feedback`、评价结果和
`LoopExecution.latest_feedback` 仍完整持久化，Evaluator、停滞判断和审计不会失去依据。
Node 与 Workflow 分别读取各自 Policy：关闭 Node 反馈不会屏蔽外层 Workflow 明确允许的
反馈；关闭 Workflow 反馈则让新 `WORKFLOW_RUN` 不携带 `workflow_feedback`。

### 循环预算与外部操作

`ConvergencePolicy.max_iterations` 包含第一份 Candidate，不表示额外重试次数。局部
Policy 还可以限制总时间、模型 token、模型成本和连续无进展次数；根
`TaskDefinition.loop_budget` 对完整受管任务树限制总 iteration，并可选限制总时间、
token 和成本。Producer、协议修复、Evaluator 和 child Workflow 的已知模型用量都会进入
对应局部记录和根预算。达到上限时按照 `on_exhausted` 选择 `FAIL`、`NEEDS_HUMAN` 或
显式 `ACCEPT_LAST`；耗尽后转人工只能接受或拒绝最后 Candidate，不能继续 `REVISE`
绕过上限。

`SkillDefinition.side_effect` 使用 `NONE < READ < WRITE < IRREVERSIBLE` 标记外部操作
等级，`ConvergencePolicy.max_side_effect_level` 声明该循环愿意接受的最高等级，默认
`READ`。Catalog 会递归检查 Dispatch 候选和 Subworkflow。允许 `WRITE` 或
`IRREVERSIBLE` 表示定义作者已经人工核对重复执行风险；框架提供 iteration 级 effect
身份和审计，但不会自动回滚、补偿或推断业务幂等性。

默认 `AgentStepExecutor` 以每台 Engine 最多 8 个槽位执行同波 Skill，并按
`WorkflowStep.agent_mode` 分流：

- `REQUIRED`：当前 Workflow 的 LLM 只绑定当前步骤唯一 Tool，同时设置
  `tool_choice=<当前 Tool>` 与 `parallel_tool_calls=False`。必需节点只能显式返回
  `execute`，默认 `allow_request_input=True` 时才同时提供 `request_input`；
  `allow_skip=True` 的可选节点才额外允许显式 `skip`。Tool Schema、当前请求、协议修正
  提示、响应解析和 Handler 前复核都读取同一个 Step 权限。零 Tool Call、多个 Tool Call、
  错误名称、`invalid_tool_calls`、越权 Action、非法外层结构或不符合 `input_model` 的参数
  都是 `WorkflowAgentProtocolError`，默认总共尝试三次，且修复期间绝不调用 Handler。
- `DISABLED`：不执行 `bind_tools()` 或 `ainvoke()`，不产生 `StepAgentDecision` 与
  Agent 消息，直接以受检任务输入和依赖输出调用固定 Handler。当前只允许普通
  `SKILL` 使用，且禁止与 `allow_skip=True` 组合。它没有 WorkflowAgent 补问阶段，因而
  也不能声明 `allow_request_input=False`；是否返回 `SkillNeedsInput` 完全由 Handler 决定。

纯审核、确定性装配等节点如果必须使用现有权威快照完成，不允许模型因为非关键空字段扩大
资料收集范围，应在定义中明确关闭补问：

```python
.step(
    "review-completed-context",
    "review-completed-context",
    allow_request_input=False,
)
```

关闭后，模型只能选择该 Step 仍被授权的 `execute`（以及定义明确允许时的 `skip`）。模型应
让未填写的非必需字段保持为空，不得自行编造。这个开关不能用来掩盖 Handler 的必需输入：
如果节点确实缺少无法执行的关键参数，应把资料收集放到前置补全节点，或由 Handler 通过
强类型 `SkillNeedsInput` 明确返回，而不是让审核节点临时补问。

模型请求中的 `dependency_statuses` 让下游明确识别已执行和未执行的依赖。完整输入
JSON Schema 只存在于当前唯一 Tool parameters，不会再复制进 request payload；
`LLM` Subworkflow child input Schema 采用同一规则；`MAPPER` 不创建 Tool Schema。服务端
仍校验 Tool 名、Skill 版本、Prompt/模型标识，并使用对应 `input_model` 执行 Pydantic
Validator 和 JSON 规范化后，才把 `prepared_input` 交给 Handler 或把 `child_input` 交给
任务树编排器。`REQUEST_INPUT` 是正常等待决定，不进入协议修复；
Handler 已开始执行后的异常也不会触发模型协议重试。

成功的 assistant 历史将完整 `content` 与带非空 `id` 的原生 `tool_calls` 分开保存，
作为持久化审计记录。发送给模型时不会原样回放：旧 user 请求只投影步骤身份、attempt、
iteration 和反馈摘要，删除旧 Schema、`input_data`、`dependency_outputs` 与候选输出；
旧 Tool args 只投影 `action/reason`。当前 request payload 中的最新 `input_data`、
`dependency_outputs` 和获准传递的 `iteration_feedback` 是唯一业务事实快照。Node
iteration 在自己的 `pass_feedback_to_producer=True` 时优先使用局部反馈；新建 Workflow
Run 也只在 Workflow Policy 开启该字段时收到 Supervisor 保存的上一轮反馈。
模型回放先恢复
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

模型准备/协议修复的总上限来自 `SkillDefinition.agent_timeout_seconds`（默认 180 秒），
Handler 的独立上限来自 `handler_timeout_seconds`（默认 120 秒）；前者不会挤占后者。准备超时会抛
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
- Convergence 范围由 `WorkflowStep` 或 `TaskDefinition` 静态决定；Evaluator 不能修改
  DAG、指定跳转目标或直接操作 `LoopController`。
- 配置 Workflow Convergence 时，Catalog 会校验 `result_step_id` 是唯一声明的正式
  结果来源、没有后继且不可跳过，并用 `result_model` 在运行时验证每轮结果。
- 任务读取与生命周期操作必须同时携带 `owner_id` 和 `task_domain`；仅知道任务 ID
  或仅属于同一 owner 都不代表可以跨垂直领域访问。
- Repository 保存采用乐观锁版本；Producer execution lease、Evaluator lease、当前
  `candidate_revision` 和稳定 external evaluation ID 共同防止过期结果静默覆盖新状态。
- `WORKFLOW_RUN`、普通 child 和 Supervisor 的创建期谱系字段在普通保存中不可改写，
  防止内部 Run 被改挂后从受管任务树消失。
- 相互独立的步骤可以并行；默认执行器会限制每台 Engine 的实际 Handler 并发数。
  副作用等级必须在 `SkillDefinition` 中声明，并由 Catalog 与应用 Guardrail 共同限制。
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
