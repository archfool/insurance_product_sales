---
service_design_schema_version: "0.9"
service_design_revision: "0.1"
status: "NEEDS_CLARIFICATION"
service_id: "tutorial.guidance"
service_version: "2"
created_at: "2026-08-24"
updated_at: "2026-08-24"
implementation_paths:
  - "business/src/business_platform/verticals/tutorial/constants.py"
  - "business/src/business_platform/verticals/tutorial/service.py"
  - "business/src/business_platform/verticals/tutorial/vertical_service.py"
  - "business/src/business_platform/integrations/deerflow/tools.py"
  - "business/src/business_platform/integrations/deerflow/runtime.py"
---

# 编号 10086 教学指导服务设计

> 本文是 `tutorial.guidance@2` 完整服务层设计的唯一正式定义处。它是根据当前版本 `6`
> Workflow 和版本 `2` Vertical Service 代码反向整理的 as-built 初稿，不代表已经找回历史原始
> 需求。开发者已经确认的服务范围与代码推导规则在本文中分开标记；所有 `DERIVED` 项仍待审核。
> 具体 DAG、Node 和节点合同只在三份工作流蓝图中正式定义。

## 1. 一页摘要

| 项目 | 内容 |
| --- | --- |
| 服务解决的问题 | 在编号 `10086` 的受控入口内，启动或继续一项可恢复的文章写作教学任务 |
| 接受的主要请求 | `start`、`respond`、`status`、`interactions`、`advance`、`suspend`、`resume`、`cancel` |
| 业务主体 | 不适用；`requires_subject=false`，服务不绑定客户、订单等 `subject_id` |
| Primary Capability | `tutorial.guidance.primary@2` |
| TaskDefinition 数量 | 3：`tutorial-write-article@6`、`tutorial-editorial-review@6`、`tutorial-archive-article@6` |
| 写操作或不可逆操作 | Capability 整体声明 `WRITE`，会持久化服务/任务/交互状态；当前 Workflow Skill 没有真实外部业务写入或不可逆操作 |
| 当前阻塞问题 | 3，集中定义在主蓝图：`CONFLICT-MA-001`、`CONFLICT-MA-004`、`OPEN-MA-001` |
| AI 新增与待确认事项 | 本文 8 项 `DERIVED-SVC-001`～`008`；另有主蓝图 3 个高风险问题 |
| 相比上一 revision 的变化 | 首次根据当前代码建立服务设计 |

## 2. 服务职责范围

### 2.1 负责什么

- 只在用户原话明确包含完整编号 `10086`，并明确要求启动教学任务时，启动新的文章写作教学
  Workflow；
- 管理该教学任务的启动、继续、状态查询、待答 Interaction、暂停、恢复和取消；
- 在服务内部通过一个完整 Primary Capability 操作真实的 `ServiceInvocation`、
  `ServiceCapabilityRun` 和根 `TaskInstance`；
- 支持同一用户重复启动或并行保留多个教学任务，目标不唯一时通过受控候选选择，而不是让模型猜
  ID；
- 把根任务树中实际待答的 Input、Confirmation、Selection（以及公共协议允许的 Review）投影给
  用户，并将下一轮回答精确交回原 Interaction。

前两项和“不暴露 Node”的边界是开发者已确认的当前要求；其余精确运行方式来自代码，分别引用
`DERIVED-SVC-001`～`DERIVED-SVC-005`。

### 2.2 明确不负责什么

- 普通写作、润色、大纲或教学咨询如果没有明确编号 `10086`，不属于本服务的新任务启动范围；
- Lead Agent 和 ServiceAgent 都不直接调用 `collect-topic`、`draft-article`、
  `confirm-article` 等 Workflow Node；
- ServiceAgent 不直接创作文章、不替用户批准 Confirmation、不替用户选择 Dispatch 候选，也不
  虚构文章主题或写作要求；
- 当前服务不读取保险客户档案或其它 `SubjectMemoryModule`，也不维护业务主体；
- 代码中的“发布”和“归档”是教学 DAG 内的内容处理与任务结果，不代表调用了真实发布平台或
  真实外部归档系统；
- 本文不定义测试和业务验收。

### 2.3 触发和拒绝条件

| 场景 | 是否属于本服务 | 判定依据 | 处理方式 |
| --- | --- | --- | --- |
| 用户明确要求启动“编号 10086”的教学任务 | 是 | 当前用户原话同时包含启动意图和完整 `10086` | Lead 选择服务；TargetPolicy 再检查原话中的 `10086` 并创建新 Invocation |
| 用户正在回答本服务上一轮展示的待答项 | 是 | 紧邻上一用户轮次的可信 `WorkflowInteractionContinuation` | 强制收窄为 `respond`，绑定真实 Interaction ID 和回答类别 |
| 用户查询、继续、暂停、恢复或取消既有 10086 任务 | 是 | 用户意图以及 Repository 中可访问的真实 Run | 在唯一目标上执行；多目标时请求选择 |
| 用户仅说“帮我写文章”，没有完整编号 | 否（不能新启动） | 用户原话无 `10086` | Lead 不应选择本服务；即使误选 `start`，TargetPolicy 也拒绝 |
| 模型想直接调用某个 Node 或填写 `task_id` | 否 | Capability Schema 不暴露 Node 和任务目标字段 | Schema/Runtime 拒绝，不执行 |
| 用户回答的 ID、类型、Input path、Review revision 或候选不匹配 | 暂不执行 | 与真实 PENDING Interaction 复核失败 | 有界修正、选择、NoAction 或拒绝；不能把回答投递到其它任务 |

## 3. 服务入口和 Lead Agent 边界

| 项目 | 设计 |
| --- | --- |
| Lead Agent 可见 Gateway Tool | `tutorial_guidance_service(user_request)`；Lead 只看这一个教学服务 Tool |
| Lead Agent 负责 | 判断用户是否明确进入编号 10086 服务；完整传递用户原话；完整展示服务返回的受控 Interaction |
| Lead Agent 禁止 | 改写成内部 action；构造 `task_code`、`task_id`、`interaction_id`、Invocation/Run/Capability/Node ID；替用户确认或选择；直接生成 Workflow 成功结果 |
| ServiceAgent 负责 | 在唯一 `tutorial.guidance.primary@2` 内选择与用户意图相符的强类型 `command.action` 及业务字段 |
| ServiceAgent 禁止 | 直接写文章或调用 Node；猜目标 ID；替用户填写授权、主题、要求、确认或选择；用普通 `AIMessage.content` 表示执行成功 |

入口 Tool 的模型可见说明位于
`business/src/business_platform/integrations/deerflow/tools.py:tutorial_guidance_service`；服务注册、
ServiceAgent 和 Capability 合同位于
`business/src/business_platform/verticals/tutorial/vertical_service.py:build_tutorial_guidance_service_registration`。

## 4. 主体、身份和服务实例

| 项目 | 设计 |
| --- | --- |
| 主体类型 | 不适用 |
| 主体从哪里解析 | 不解析；Primary Capability `requires_subject=false`，三个 TaskDefinition `requires_subject=false` |
| 何时必须确定 | 不适用 |
| 是否允许后续更换 | 不适用；同一实例始终没有领域 `subject_id` |
| owner/scope 来源 | `ServiceRequest.owner_id` 和 Runtime 可信上下文；模型不可填写 |
| ServiceInvocation 创建条件 | 只有合法 `start`；每次 `start` 明确创建新 Invocation，不复用旧实例 |
| 同主体多实例处理 | 因无 subject，按 owner 下的 Invocation/Primary Run 管理；允许多个并存，目标不唯一时返回候选选择 |
| 焦点的用途和限制 | 可帮助定位当前 Invocation/Primary Run；只用于导航，不授予 owner 权限，也不覆盖可信 Continuation |

代码现状及空 `SubjectMemoryCatalog(())` 边界引用 `DERIVED-SVC-002`、`DERIVED-SVC-004`。

## 5. Service Capability 目录

> 当前服务只有一个完整 Workflow Primary Capability；`command.action` 是同一长期 Run 的受控
> 生命周期命令，不是把内部 Node 伪装成多个 Capability。

| Capability ID/版本 | 用户目的 | Handler / Workflow | 输入 Model | 输出 Model | TargetPolicy | CompletionPolicy | 副作用 | 可用状态 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `tutorial.guidance.primary@2` | 启动或操作编号 10086 教学任务 | `WORKFLOW`；根目标 `tutorial/tutorial-write-article/6` | `TutorialGuidanceCapabilityInput` | `TutorialGuidanceCapabilityOutput` | `tutorial-guidance-workflow-target-v1` | `RETURN_IMMEDIATELY` | `WRITE`；`SERIALIZED` | `start` 可建新实例；其它 action 要求可定位既有 Primary Run |

其它静态属性：`is_primary=true`、`model_selects_target=false`、`can_create_invocation=true`、
`requires_subject=false`、执行超时 300 秒、服务暴露范围 `LEAD_AND_INTERNAL`、Capability 暴露范围
`AGENT_AND_INTERNAL`。这些均为 `DERIVED-SVC-001`。

### 5.1 Capability 选择规则

- `start`：用户明确请求启动且原话含完整 `10086`；可选携带本轮明确给出的 `topic` 和
  `writing_requirements`；
- `respond`：仅回答当前真实 PENDING Interaction，回答联合按 `kind` 区分 `input`、
  `confirmation`、`review`、`selection`；
- `status`：读取目标任务当前状态；`interactions`：重新读取目标任务树的待答项；
- `advance`：只在没有待答项且任务可推进时使用；
- `suspend`、`resume`、`cancel`：按当前任务状态执行受控生命周期动作，其中 suspend/cancel
  必须携带用户提出的 `lifecycle_reason`；
- 可信 Continuation 存在时，模型输入 Schema 只暴露与唯一真实 Interaction 匹配的
  `respond` 分支；完整输入 Model 仍在 Runtime 复核；
- 普通写作请求、错误编号、目标不唯一、终态重复动作或状态冲突不会静默执行。

## 6. ServiceInvocation、Run 和 Interaction 生命周期

| 动作/事件 | 前置状态 | 目标怎样确定 | 状态变化 | 成功结果 | 等待/失败 |
| --- | --- | --- | --- | --- | --- |
| `start` | 用户原话含 `10086`，且不是正在回答旧 Interaction | 新建 Invocation 和 Primary Run；模型不选 ID | 创建根 `TaskInstance` 并推进到稳定状态 | 当前任务状态、待答项或最终文章投影 | 缺 topic 时等待 Input；Workflow 异常时 Run/任务失败 |
| `respond` | 真实 PENDING Interaction | 优先用可信 Continuation，并按 owner、Invocation、Run、task、Interaction 复核 | 回答写入实际 Interaction 所属任务；随后刷新根任务 | 刷新后的根状态、后续待答项或结果 | 旧回答 NoAction；类别/路径/revision/候选不匹配时有界修正或拒绝 |
| `status` | 有可定位的既有 Primary Run | Continuation、已选 Invocation、唯一 Run；否则选择/输入 | 不写 Workflow | 强类型状态投影 | 无候选则请求说明；多候选则选择 |
| `interactions` | 有可定位的既有 Primary Run | 与 status 相同；只有一个带待答项 Run 时可确定 | 不写 Workflow | 当前任务树全部真实待答项 | 无候选/多候选按 TargetPolicy 处理 |
| `advance` | 非终态、非暂停、没有待答项 | 唯一真实 Primary Run | 推进 DAG 至下一个稳定屏障 | 刷新状态 | 有待答项要求改用 respond/interactions；暂停态要求 resume |
| `suspend` | 非终态且未暂停 | 唯一真实 Primary Run | 根任务进入 `SUSPENDED` | 刷新状态 | 已暂停或已终态不重复执行 |
| `resume` | 根任务是 `SUSPENDED` | 唯一真实 Primary Run | 恢复并继续推进 | 刷新状态 | 非暂停态 NoAction；终态拒绝 |
| `cancel` | 非终态 | 唯一真实 Primary Run | 根任务及未结束 child/Interaction 按 Runtime 取消语义处理 | `CANCELLED` 投影 | 终态不重复执行 |

- 每个 Invocation 只有一个长期 Primary Run；`complete_invocation=false`，等待态不会关闭实例；
- 同一服务允许重复和并行 Invocation；当前三个 Workflow 不从内部再次调用 Vertical Service，因而
  没有服务级嵌套调用；
- child Interaction 保留在真实 child Task 上，但服务结果从任务树汇总并携带真实 `task_id`；
- 下一轮只从紧邻上一用户轮次、同服务的可信 Tool artifact 形成 Continuation，不跨历史搜索旧 ID；
- 当前服务没有会改写既有主结果的辅助 Capability，因此没有 stale 标记场景，也不删除旧 Run；
- 以上代码现状引用 `DERIVED-SVC-003`、`DERIVED-SVC-004`。

## 7. TargetPolicy 和目标选择

| Capability/Action | 是否由模型选目标 | 候选来源 | 无候选 | 唯一候选 | 多候选 | 需要修正时 |
| --- | --- | --- | --- | --- | --- | --- |
| `primary/start` | 否 | 当前用户原话和是否存在 Continuation | 原话有 `10086` 时新建 | 同左；start 不复用旧候选 | 不适用 | 正在回答旧 Interaction 时只允许改为 respond/interactions |
| `primary/respond` | 否 | Continuation、真实 Primary Runs、Repository PENDING Interactions | `TargetInputDecision` 或已解决时 `NoAction` | 复核 kind/path/revision/白名单后执行 | 跨 Invocation 时 `TargetSelectionDecision`；重复定位则拒绝 | 只能保留回答原意并修正 action/真实 Interaction ID/回答分支 |
| `primary/status/interactions` | 否 | Continuation、所选 Invocation、唯一 Run；interactions 还可用唯一带待答项 Run | 请求用户说明或明确启动 | 读取 | 返回 Invocation/Run 候选选择 | 不允许模型新增目标字段 |
| `primary/advance/suspend/resume/cancel` | 否 | 同上，并读取最新 TaskStatus | 请求说明目标 | 状态允许才执行 | 候选选择 | 只在预定义合法 action 间修正；终态、暂停和待答冲突由 Runtime 决定 |

TargetPolicy 在 Capability、Handler 和 Workflow 写入之前确定目标；Runtime 取得序列化租约后还会按
revision/state 复核。`state_fingerprint` 只根据 Invocation、Run 和 PENDING Interaction 状态生成，
用于限制修正针对同一快照。Prompt 只解释意图，不能替代这些校验。完整代码现状见
`DERIVED-SVC-003`。

## 8. 跨服务协调和副作用边界

| 操作 | 影响的对象或旧结果 | 副作用级别 | 写策略/服务边界 | 幂等或并发 | 失败后对账 |
| --- | --- | --- | --- | --- | --- |
| 启动/推进/回答/生命周期动作 | ServiceInvocation、Capability Run、TaskInstance、Step 和 Interaction 状态 | Capability=`WRITE`；Workflow Skill=`NONE` | 只经过 `VerticalServiceRuntime`、`TutorialService` 和 `WorkflowTaskService`；不调用保险领域服务 | Capability `SERIALIZED`；Runtime 租约/revision/CAS；同一 Run 不并发重复执行 | `probe_workflow_state()` 只读真实 Task 并生成稳定指纹 |
| `status`/`interactions` | 无业务写入 | 同一 Capability 静态声明仍为 `WRITE`，实际 action 只读 | 读取 owner 范围内真实 Repository | 不改变 Workflow | 不需要写后重放 |
| 教学“发布” | 仅生成文章文本 | `NONE` | `tutorial-publish-article` 不连接外部发布平台 | 由 Workflow Step 状态保证一次正式提交 | 失败形成 WorkflowFailure/FAILED |
| 教学“归档” | 创建 child 并生成归档摘要文本 | `NONE`（外部业务副作用） | `tutorial-archive-article` 不连接外部归档系统 | child 由父调用边和任务树持久化 | child 失败传播给父步骤 |

当前无跨服务写入、无 `ServiceCoordinationPlan`、无 stale 标记，也无真实不可逆操作。Capability
整体的 `WRITE` 不能被解释为每个 action 或 Skill 都会写外部业务系统。代码现状引用
`DERIVED-SVC-006`。

## 9. TaskDefinition 目录

| TaskDefinition namespace/name/version | 工作范围 | 主/子 Workflow | 启动它的 Capability 或父 Workflow | 正式结果 | 工作流蓝图 |
| --- | --- | --- | --- | --- | --- |
| `tutorial/tutorial-write-article/6` | 主题收集、研究、简报确认、大纲/初稿、渠道选择、审阅、文章确认、归档与最终交付 | `PRIMARY` | `tutorial.guidance.primary@2` 的 `start` | 服务正式投影 `finish-article` 的 `ArticleOutputInput`；TaskDefinition 本身未配置 Workflow Convergence result | [蓝图](workflow_blueprints/tutorial-write-article/v6.md) |
| `tutorial/tutorial-editorial-review/6` | 对主流程交接的文章生成具体编辑意见 | `SUBWORKFLOW` | 主 Workflow `choose-channel` 的 `editor-review` Dispatch 候选 | child `output_data[editorial-feedback]` 为 `EditorialFeedbackInput`；父节点接收完整 child output map | [蓝图](workflow_blueprints/tutorial-editorial-review/v6.md) |
| `tutorial/tutorial-archive-article/6` | 对主流程已确认文章生成归档摘要 | `SUBWORKFLOW` | 主 Workflow `archive-article` 直接调用 | child `output_data[archive-article]` 为 `TextOutputInput`；父节点接收完整 child output map | [蓝图](workflow_blueprints/tutorial-archive-article/v6.md) |

三个定义均为版本 `6`、`requires_subject=false`、没有 Node/Workflow Convergence。代码现状引用
`DERIVED-SVC-008`。

## 10. ServiceAgent Prompt 设计合同

> 本节只记录设计规则，不复制 `vertical_service.py` 中完整 Prompt。

### 10.1 职责

- 在唯一 Primary Capability 中把当前用户意图表达为一个合法 `command.action`；
- `start` 时只提取用户本轮明确给出的 `topic` 和 `writing_requirements`；
- 用户回答待答项时选择 `respond`，遵守动态收窄后的真实 ID 和回答类别；
- 查询、重看问题和生命周期请求分别选择对应 action，并以一个 Tool Call 结束本轮。

### 10.2 可以使用的事实

- 当前完整用户原话；
- Runtime 投影的最近 Invocation/Run 状态和强类型 Capability Schema；
- 紧邻上一用户轮次的可信 `WorkflowInteractionContinuation`；
- 当前 PENDING Interaction 的受控 Model 投影。

### 10.3 禁止事项

- 不得补全用户没有说出的编号 `10086`、主题、写作要求、确认、选择或 Review 决定；
- 不得猜测 Invocation、Run、Task、Interaction 或 Node ID；
- 不得直接写文章、直接调用 Workflow Node、绕过 TargetPolicy 或把普通文本当执行成功；
- 有待答项时不得使用 `advance`；正在回答 Continuation 时不得新建任务；
- `selection_reason` 只出现在 Capability Tool 公共外壳一次，不能混入 `command`。

### 10.4 最小正确示例

~~~text
用户：“启动编号 10086 的教学任务，主题是城市公共交通。”
ServiceAgent：调用 tutorial.guidance.primary，command={action:"start", task_code:"10086", topic:"城市公共交通"}。
~~~

### 10.5 常见错误示例

~~~text
错误：用户只说“帮我写文章”，ServiceAgent 自行填写 task_code="10086" 并 start。
正确：不得启动；没有用户明确编号时不能补全授权。
~~~

### 10.6 最终 Prompt 实现位置

| Prompt/description | 代码位置 | 设计—代码核对要求 |
| --- | --- | --- |
| ServiceAgent system prompt | `business/src/business_platform/verticals/tutorial/vertical_service.py:build_tutorial_guidance_service_registration` | 职责、事实边界、禁止事项和唯一 Tool 行为必须与本节对应 |
| Primary Capability description | 同上：`ServiceCapabilityDefinition` | action 联合、目标由 TargetPolicy 确定、Node 不暴露 |
| Lead Tool description | `business/src/business_platform/integrations/deerflow/tools.py:tutorial_guidance_service` | Lead 只传原话，启动编号与 Interaction 展示边界一致 |

## 11. 服务级失败、等待和结束语义

| 情况 | Capability 是否执行 | Service/Run 状态 | 用户看到什么 | 是否可自动重试 | 恢复方式 |
| --- | --- | --- | --- | --- | --- |
| start 原话没有 `10086` | 否 | Run 不执行 | 明确说明不会启动 | 否 | 用户明确说出编号并重新请求 |
| 没有既有 Run | 否 | `TargetInputDecision` | 请求说明目标或明确启动 | 否 | 用户补充意图 |
| 多个 Invocation 可匹配 | 否 | `TargetSelectionDecision` | 受控候选 | 否 | 用户选择真实候选 |
| Interaction 已解决 | 否 | `TargetNoActionDecision` | 不重复提交 | 否 | 读取当前状态/待答项 |
| Interaction 答案不匹配 | 否 | `REPAIR_WITH_CANDIDATE` 或拒绝 | 通俗修正说明 | 只允许 Handler 前的有界参数修正 | 按真实 kind/path/revision/candidate 重新生成 |
| Workflow 等待输入/确认/选择/child | 是 | Primary Run=`WAITING`，Task 为相应等待态 | 强类型 `pending_interactions`；child 等待项带真实 child task ID | 不自动越过 Interaction | 用户回答后再次进入服务 |
| Workflow 完成 | 是 | Run=`COMPLETED`，Task=`COMPLETED` | 仅 `finish-article` 经 `ArticleOutputInput` 校验后的 `output_data` | 不适用 | 新请求应新建任务 |
| Workflow 取消 | 是 | Run=`CANCELLED` | 已取消 | 否 | 如需重新办理，新建任务 |
| Workflow/Handler/Result 失败 | 是或已开始 | Run=`FAILED`，Task=`FAILED` | `error` 和 `failed_steps`；不能由 Lead 绕过 Workflow 生成文章 | Handler/写入开始后不自动重试 | 读取根因；按明确的新操作处理 |
| Capability Handler 提交后异常 | 未必能从调用结果判断 | 以真实 Task 为准 | Runtime 通过 Probe 对账 | 不重放写操作 | `probe_workflow_state()` 返回真实状态和指纹 |

普通 `AIMessage.content` 永远不是成功结果。等待只来自真实 Workflow Interaction；服务层把
TaskStatus 归约为 Run 状态，但不丢失 Task 和 failed step 细节。代码现状引用
`DERIVED-SVC-005`、`DERIVED-SVC-006`。

## 12. 当前需求和服务规则核对

| Requirement ID | 当前要求 | 当前状态 | 本文落点 | 关联 Capability/TaskDefinition | 已知依据（可空） |
| --- | --- | --- | --- | --- | --- |
| `REQ-SVC-001` | 只有用户原话明确包含完整编号 `10086` 并要求启动时，才能新建教学任务 | 当前有效；开发者已确认 | 2.1、2.3、5.1、7、10 | `tutorial.guidance.primary@2` | 开发者已确认并写入工作流蓝图驱动开发方案；无独立需求文档 |
| `REQ-SVC-002` | 服务负责启动、继续、状态、待答项、暂停、恢复和取消 | 当前有效；开发者已确认 | 2.1、5.1、6 | Primary Capability 和主 Workflow | 开发者已确认并写入工作流蓝图驱动开发方案 |
| `REQ-SVC-003` | 没有编号的普通写作、润色或咨询不能作为本服务新任务启动 | 当前有效；开发者已确认 | 2.2、2.3、10.3 | Lead Tool、Primary Capability | 开发者已确认并写入工作流蓝图驱动开发方案 |
| `REQ-SVC-004` | Lead 只选择服务，ServiceAgent 只选择完整 Capability，二者不能直接调用 Node | 当前有效；开发者已确认 | 2.1～3、5 | Lead Tool、Primary Capability、三个 TaskDefinition | 开发者已确认并写入工作流蓝图驱动开发方案 |
| `REQ-SVC-005` | 当前具体服务 ID、Capability 合同、目标选择和输出投影按版本 2 代码运行 | 待确认的 as-built 当前规则 | 4～11 | `tutorial.guidance@2` | 当前代码；`DERIVED-SVC-001`～`DERIVED-SVC-007` |
| `REQ-SVC-006` | 服务包含三个版本 6 TaskDefinition，各有一份蓝图 | TaskDefinition 数量已由开发者确认；精确版本待审核 | 9 | 三个 TaskDefinition | 开发者确认拆分；版本来自当前代码，`DERIVED-SVC-008` |

## 13. AI 新增与待确认事项

| ID | 类别 | 内容 | 为什么出现 | 影响范围 | 风险 | 建议 | 是否阻塞 | 开发者结论 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `DERIVED-SVC-001` | `DERIVED` | 当前服务为 `tutorial.guidance@2`，只有 `tutorial.guidance.primary@2`；输入/输出、暴露、超时、串行和完成策略按第 5 节 | 从代码反向整理，缺少原始设计记录 | 服务入口和 Capability | 中 | 核对这些精确版本和策略是否仍是希望保留的当前设计 | 否 | `pending` |
| `DERIVED-SVC-002` | `DERIVED` | 服务与三个 Workflow 都不要求 subject，且 `TutorialService` 固定使用空 `SubjectMemoryCatalog` | 从代码反向整理 | 主体、记忆、输入隐私 | 中 | 确认教程未来也不应使用作者长期偏好等记忆 | 否 | `pending` |
| `DERIVED-SVC-003` | `DERIVED` | `tutorial-guidance-workflow-target-v1` 按 Continuation、Invocation、Run、Interaction 和任务状态确定全部 action 目标 | 从代码反向整理 | 目标选择和错误恢复 | 中 | 以第 7、11 节核对当前预期 | 否 | `pending` |
| `DERIVED-SVC-004` | `DERIVED` | 同一 owner 可有多个并行 Invocation；目标不唯一时显式选择，每次 start 都创建新实例 | 从代码与 Lead Tool 说明整理 | 多任务使用方式 | 中 | 确认是否要长期支持并行教学任务 | 否 | `pending` |
| `DERIVED-SVC-005` | `DERIVED` | 服务完成态只把 `finish-article` 校验为 `ArticleOutputInput` 后对外投影；其它步骤留作内部任务输出 | 从 `_task_output()` 整理 | 成功结果合同 | 高 | 优先核对最终结果是否确实只能来自该 Step | 否 | `pending` |
| `DERIVED-SVC-006` | `DERIVED` | Capability 整体为 WRITE/SERIALIZED，并用只读 Probe 对账；当前 Skill 没有真实外部写入 | 从代码反向整理 | 副作用、并发和故障恢复 | 高 | 核对“发布/归档只是文本处理”是否符合教学目标 | 否 | `pending` |
| `DERIVED-SVC-007` | `DERIVED` | 服务回答 Model 支持 Review Interaction，但当前三个版本 6 DAG 没有 Review/Convergence 节点 | 公共服务协议比当前 DAG 更宽 | Capability Schema 与可用交互 | 低 | 保留兼容分支；若希望最小 Schema，可在另一次代码设计中评估，当前不改代码 | 否 | `pending` |
| `DERIVED-SVC-008` | `DERIVED` | 三个 TaskDefinition 的当前精确版本均为 `6`，主/子调用也固定指向版本 `6` | 从常量和 Catalog 反向整理 | 恢复与版本合同 | 高 | 优先确认 v6 是否是要建立当前基线的版本 | 否 | `pending` |

服务级审核还被主工作流蓝图中的 `CONFLICT-MA-001`（两项评审没有统一文章输入）、
`CONFLICT-MA-004`（合法 research 合并后可能超过简报合同）和 `OPEN-MA-001`（最终文章可能在
用户确认后再次生成）阻塞。为遵守“同一项设计不要重复定义”，三个问题的完整说明、影响和候选处理方案只写在
[主工作流蓝图](workflow_blueprints/tutorial-write-article/v6.md) 第 5 节，本文只引用 ID。

## 14. 审批与变更记录

### 14.1 当前批准记录

| 项目 | 内容 |
| --- | --- |
| approved service design revision | 未批准；当前 `0.1` 为 `NEEDS_CLARIFICATION` |
| 确认者 | 未填写 |
| 确认日期 | 未填写 |
| 未阻塞事项 | `DERIVED-SVC-001`～`DERIVED-SVC-008`；阻塞项见主蓝图 `CONFLICT-MA-001`、`CONFLICT-MA-004`、`OPEN-MA-001` |

### 14.2 变更记录

| revision | 日期 | 变化 | 受影响 Capability/TaskDefinition | 是否需要更新蓝图 | 开发者确认 |
| --- | --- | --- | --- | --- | --- |
| `0.1` | 2026-08-24 | 首次根据现有代码建立 as-built 服务设计 | Primary Capability 和三个 TaskDefinition | 是；本次同时创建三份 `0.1` 蓝图 | 待审核 |
