# 保险方案 Review 回答错误建新任务：工作进度与交接说明

## 1. 当前状态速览

- 创建日期：2026-08-11
- 当前阶段：**真实多轮对话测试已完成一次，发现第二轮修复仍有运行时断口；按要求暂不改业务代码**
- 目的：第一轮已修复 `respond + start_new_invocation=true` 在写入前被拒绝的问题；第二轮
  继续修复用户回答保费预算时，`ServiceAgent` 选错实例或 Action、同一段交互又重复
  `start`，最后耗尽 `max_model_rounds` 的问题。
- 已经做了什么：第一轮已经完成通用执行前目标策略、保险方案 Action/目标组合校验、
  Review 待答项实时复核、ServiceAgent 有界修正、目标日志和相关说明文档；第二轮已经
  根据 2026-08-11 09:52 日志确认，`3-10万` 是合法预算区间，异常发生在预算进入
  Workflow 之前。
- 正在做什么：真实模型测试文件已经迁到 `business/tests/`，并改为明确使用
  `backend/.venv/bin/python`、复用 `backend/debug.py` 的日志初始化、把日志固定写到
  `backend/debug.log`。
- 还要做什么：本次用户明确要求发现 Bug 后先不要改代码，因此仍需单独修复 Lead Agent
  的 Tool 结束边界，再重新执行同一真实多轮测试；还需借助新的 `debug.log` 查清最早那次
  空错误以及预算字段别名错误的底层异常栈。历史 V1 重复实例和 Workflow 仍不自动删除。
- 验证边界：2026-08-11 已执行一次真实模型多轮测试，结果失败并保存逐轮记录；迁移测试
  文件和补充日志后不再调用模型，只执行格式、Lint 和补丁空白检查。本轮没有修改业务
  实现，也没有读写持久化数据库。

接手者必须先完整阅读本文档，再查看 `git status --short`。每完成一个步骤，应立即更新
本文档，不能等全部代码写完后再补记。

## 2. 故障证据与根因

日志中的原始任务 `d31676eb-5837-45d7-905a-2e698fafac28` 已进入
`review-profile-draft` 并产生待答 Review。用户回答后，`ServiceAgent` 选择了
`action=respond`，但服务层收到的公共 Tool 外壳还设置了
`start_new_invocation=true`。现有代码按以下顺序运行：

1. `VerticalServiceRuntime._resolve_target_invocation()` 看到
   `start_new_invocation=true`，立即创建并聚焦新的 `ServiceInvocation`。
2. 新实例没有 `primary_run_id`，`VerticalServiceRuntime._resolve_or_create_run()` 因而
   新建没有 `workflow_task_id` 的 `ServiceCapabilityRun`。
3. 保险方案 Handler 读取 `context.run.workflow_task_id` 得到空值，在处理 `respond` 时
   抛出 `workflow action respond requires an existing workflow run`。
4. 通用失败路径把这类模型目标选择错误当成 Primary Capability 业务执行失败，将新
   `ServiceInvocation` 标为 `FAILED`。焦点和上下文受到干扰后，模型又多次选择
   `action=start`，因此日志中出现多张重复的保险方案 Workflow。

现有 `PlanRecommendationCapabilityInput` 只校验 `action` 与业务参数；公共
`ServiceCapabilityToolCall` 只校验 `start_new_invocation` 与 ID 是否同时出现。两份
Model 单独看都合法，但没有任何代码校验“`respond` 绝不能创建新实例”。这是根因。

`service_resolve_interaction` 只处理服务层自己的 INPUT、SELECTION 和 CONFIRMATION；
本故障等待的是 Workflow 内部 Review，正确路径仍然是保险方案 Primary Capability 的
`respond`。不能通过向 Lead Agent 暴露内部交互 Tool 来绕开问题。

## 3. 已确认的修复原则

1. `ServiceAgent` 继续以 AI 为主要服务内部路由方式，但模型输出不是最终事实。
2. 在任何创建 `ServiceInvocation`、取得执行租约、创建 Run 或调用 Handler 之前，必须
   执行领域提供的确定性目标策略。
3. 保险方案中只有 `action=start` 可以创建新实例；其它 Action 必须复用已有 Primary
   Run。
4. `action=respond` 必须使用当前持久化输出中的真实待答 `interaction_id`，并确定性定位
   到唯一的 `ServiceInvocation` 和 `ServiceCapabilityRun`。
5. 模型给出互相矛盾的目标时，返回一项“尚未执行、可以安全修正”的协议错误，让
   `ServiceAgent` 在已有轮次和 Tool 次数预算内重新选择；不能先落库再重试。
6. Handler 已经开始执行后产生的异常不能当作协议错误自动重试，避免重复外部操作。
7. 路由协议错误不能把 Workflow、Primary Run 或 `ServiceInvocation` 标记为业务失败。
8. 不增加旧 payload、旧数据库或旧运行记录兼容逻辑，不修改数据库结构。
9. 当前数据库里已经产生的重复任务不由本次代码静默删除；删除是破坏性操作，应由使用者
   在确认目标后单独处理。

## 4. 实施步骤与状态

### 步骤 1：建立交接文档并冻结修复边界

状态：**已完成**

要做：

- 记录日志证据、根因、修复原则和文件范围。
- 明确区分“模型路由协议错误”和“Handler 执行失败”。
- 确认不需要数据库变更或兼容处理。

已经做：

- 创建本文档。
- 完成日志异常栈与 `plan_service.py`、`orchestration.py`、`agent.py` 的对应检查。
- 确认原错误发生在 Handler 调用前即可判定，因此可以安全地让模型修正一次目标选择。

### 步骤 2：实现通用执行前目标策略

状态：**已完成**

计划：

- 在 `services.catalog` 增加只读目标策略上下文、返回值和绑定接口。
- 目标策略读取已经规范化的 `ServiceCapabilityToolCall`、当前实例和 Run 快照，只能返回
  校验后的调用，不能执行 Handler 或写 Repository。
- 在 `VerticalServiceRuntime` 中重新读取当前服务状态，并在任何实例创建前调用策略。
- 定义独立的可修正异常，防止把目标选择错误混同于 Handler 或数据库异常。

已经做：

- `ServiceCapabilityDefinition` 新增 `target_policy` 声明名；没有配置时保持普通能力原有
  目标行为，不增加旧协议兼容分支。
- `ServiceCapabilityBinding` 新增成对绑定的 `ServiceCapabilityTargetPolicy`，并新增
  `ServiceCapabilityTargetContext`、`ServiceCapabilityTarget` 和
  `ServiceCapabilityTargetPolicyError`。
- `VerticalServiceRuntime` 会在实例创建、租约、Run 和 Handler 之前重新读取当前状态并
  应用策略；策略只能返回目标字段，不能改写业务 `arguments`。
- `ServiceAgent` 只捕获 `ServiceCapabilityTargetPolicyError` 做有界修正。Handler、
  Repository、租约及其它异常不会进入自动重试。

### 步骤 3：实现保险方案确定性目标策略

状态：**已完成**

计划：

- `start` 必须创建新实例，且不能携带旧 `invocation_id` / `run_id`。
- 非 `start` Action 必须命中已有 Primary Run，不能设置 `start_new_invocation=true`。
- `respond` 根据真实 `interaction_id` 在当前服务范围内找到唯一待答项，并把调用规范化到
  对应的实例和 Run；找不到或出现多个匹配时拒绝执行。
- 对显式给出的错误实例、错误 Run 或已失效 Interaction 直接返回可解释协议错误。

已经做：

- 保险方案 Primary Capability 声明并绑定
  `insurance-plan-workflow-action-target-v1`。
- `action=start` 被规范化为创建新 `ServiceInvocation`，且拒绝携带旧实例或旧 Run ID。
- 其它 Action 必须定位到当前活动实例的已有 Primary Run；模型遗漏 ID 时，策略可依据
  当前唯一实例或已选焦点补齐，模型显式给错 ID 时则拒绝。
- `action=respond` 先在服务 Run 的 `pending_interactions` 快照中定位，再读取
  `WorkflowTaskService.get_pending_interactions()` 复核该 ID 当前仍待回答。
- `respond + start_new_invocation=true` 会在创建实例之前被拒绝，并向 ServiceAgent 返回
  应使用的真实 `invocation_id` 和 `run_id`。

### 步骤 4：实现 ServiceAgent 有界修正和目标日志

状态：**已完成**

计划：

- 仅捕获执行前目标策略抛出的可修正异常，把错误作为 `ToolMessage` 返回给同一次
  `ServiceAgent`，要求模型在剩余预算内更正。
- 不捕获 Handler、Repository、租约和外部操作异常进行自动重试。
- 记录经过规范化后的 service、capability、Action、目标实例、目标 Run 和是否新建；
  不记录完整客户档案或其它大对象。

已经做：

- `ServiceAgent` 把执行前目标策略拒绝转换为结构化 `ToolMessage`，明确
  `execution_started=false`，并在剩余模型轮次和 Tool 次数内请求修正。
- 捕获范围严格限定为 `ServiceCapabilityTargetPolicyError`，不会自动重试 Handler、
  Repository、租约或外部操作异常。
- `VerticalServiceRuntime` 在策略通过后记录 request、service、capability、Action、是否
  新建、目标实例、目标 Run、策略名和路由来源；日志不包含完整业务参数。
- 策略拒绝和 ServiceAgent 决定修正也会留下 WARNING 日志，后续不需要再从 HTTP 请求
  次数推测模型是否选错目标。

### 步骤 5：文档同步和静态检查

状态：**已完成**

计划：

- 更新服务框架和保险方案说明，写清执行前目标策略的用途与边界。
- 对本次修改的 Python 文件执行格式化和 Ruff 检查。
- 执行关键模块导入、补丁空白和测试文件状态检查。
- 不运行测试，并把未验证边界明确写入本文档。

已经做：

- 已更新根 `AGENTS.md`、`backend/AGENTS.md`、业务 README 和保险领域 README，说明
  `ServiceCapabilityTargetPolicy` 的执行顺序、安全边界及保险方案规则。
- 已对本次修改的 Python 文件执行 `ruff format`，并执行 `ruff check business/src`，结果
  通过。
- 已使用项目离线环境导入 `business_platform.services`、`agent`、`orchestration`、保险
  `plan_service`、DeerFlow Runtime 和 Tool，结果通过。导入过程中只有依赖库现有的
  `LangChainPendingDeprecationWarning`，与本次代码无关。
- 已执行 `git diff --check`，结果通过。
- 已核对 `git status --short`，没有测试文件被新增或修改。严格按用户要求，**没有运行
  任何测试**。

## 5. 预计修改文件

- `business/src/business_platform/services/catalog.py`
- `business/src/business_platform/services/orchestration.py`
- `business/src/business_platform/services/agent.py`
- `business/src/business_platform/services/__init__.py`
- `business/src/business_platform/verticals/insurance/plan_service.py`
- `business/README.md`
- `business/src/business_platform/verticals/insurance/README.md`
- 本文档

## 6. 接手时的安全提醒

- 不要通过修改 Prompt 作为唯一修复。Prompt 可以帮助模型，但不能阻止矛盾调用落库。
- 不要让 `ServiceAgent` 捕获全部异常自动重试；Handler 可能已经执行 WRITE 或
  IRREVERSIBLE 操作。
- 不要因为 `interaction_id` 在模型参数中存在就信任它；必须以 owner、service、scope、
  invocation、run 和持久化待答集合重新核对。
- 不要为了让当前脏数据继续运行而增加旧记录兼容分支。本项目已经明确采用断代策略。
- 不要删除当前数据库中的重复任务；本次未获得该破坏性操作授权。

## 7. 最终行为说明

修复后，用户回答 Workflow Review 的正常路径是：

```text
用户回答
  → ServiceAgent 选择 action=respond 和 interaction_id
  → ServiceCapabilityTargetPolicy 查找服务 Run 快照中的待答项
  → WorkflowTaskService 复核该 interaction_id 当前仍待回答
  → 绑定真实 invocation_id + primary run_id
  → 取得实例租约
  → 调用保险方案 Handler 的 respond
```

如果模型再次给出 `respond + start_new_invocation=true`：

```text
执行前策略拒绝
  → 不创建 ServiceInvocation
  → 不创建 ServiceCapabilityRun
  → 不取得租约
  → 不调用 Handler
  → ToolMessage 告知 ServiceAgent 真实 invocation_id/run_id
  → 在剩余预算内修正一次目标
```

如果异常发生在 Handler、Repository、租约或外部操作阶段，则不会进入上述自动修正，仍按
真实执行失败处理。这个区别防止模型重试已经可能产生副作用的操作。

## 8. 第二轮修复：预算回答被错误路由

### 8.1 新故障证据

用户在 Workflow 明确等待年度保费区间时回答“保费预算为 3-10 万”。
`AnnualPremiumBudget` 本来就使用 `minimum_amount` 和 `maximum_amount` 表达区间，因此
该回答可以合法转换成 30000 至 100000 元。日志中没有出现
`AnnualPremiumBudget` 校验异常；相反，业务回答尚未进入 Workflow，服务层就已经出现：

1. 正确 `respond` 后紧接着再次选择 `start`，建立多个相似方案实例。
2. 预算回答到达时选择 `action=interactions`，但只给出一个没有 Primary Run 的
   `invocation_id`。
3. 执行前目标策略正确拒绝该目标，但只要求模型“使用真实 ID”，没有直接给出可选的真实
   目标；模型随后猜测互相矛盾的外壳字段。
4. 模型又把 Tool 外壳的调用说明和业务 `reason` 混淆，在 `action=start` 中填写只允许
   `suspend` / `cancel` 使用的 `reason`。
5. 多轮修正最终以 `service model exceeded max_model_rounds` 结束。

因此第二轮根因不是保费预算的单值/区间差异，而是“当前用户正在回答哪一项待答交互”仍由
AI 间接猜测。第一轮目标策略保证了错误组合不会写入，但还没有负责在明确待答场景中替 AI
确定 Action、实例和 Run。

### 8.2 第二轮修复原则

1. `ServiceAgent` 仍负责理解用户回答内容，但不负责猜测待答交互所属的
   `invocation_id`、`run_id` 或 Lifecycle Action。
2. Adapter 应把刚展示的 Workflow Interaction ID 作为受控回复上下文带回运行时；
   `target_policy` 据此固定对应实例和 Run，并禁止把同一回答解释成重复 `start`。AI 只
   负责判断这是正常回答还是明确的查询、暂停或取消，并生成相应业务参数。
3. 当前服务范围存在多项待答交互时，不能任意选择，也不能新建任务；必须返回明确候选并
   形成服务级选择请求。
4. 只要当前请求处于回答待答交互的上下文，`action=start` 就必须在写入前被拒绝。
5. Primary Capability 一次执行已产生明确的等待或终态结果后，本次
   `ServiceAgent.run()` 应立即返回，不能继续要求模型再调用一次 Lifecycle Tool。
6. 目标策略错误必须携带当前真实候选 ID 和状态，修正过程不得要求模型凭空猜 ID。
7. 业务生命周期说明字段改用不会与公共 Tool 外壳混淆的名称；不保留旧 payload 兼容。
8. 不通过提高 `max_model_rounds` 掩盖错误路由。
9. 不修改数据库结构，不清理历史重复实例，不新增或修改测试代码，也不运行测试。

### 8.3 第二轮实施步骤

#### 第二轮步骤 1：更新诊断与交接边界

状态：**已完成**

已经做：

- 对照日志确认档案预算单值与方案预算区间属于不同数据层，不构成本次异常。
- 记录重复 `start`、错误 `interactions` 目标、外壳字段冲突和 `reason` 字段混淆。
- 冻结“不删数据、不改数据库、不提高轮数、不做测试”的边界。

#### 第二轮步骤 2：梳理完整调用链

状态：**已完成**

要做：

- 检查服务上下文如何投影焦点、实例、Run 和待答交互。
- 检查 Lead Tool 是否会在同一次调用内重复进入 ServiceAgent。
- 找到能够在调用模型前确定唯一待答目标、在能力执行后立即结束本次调用的最小公共入口。

已经做：

- 确认 `ServiceAgent` 当前 Tool Schema 总是向模型暴露 `invocation_id`、`run_id` 和
  `start_new_invocation`；即使领域已经配置 `target_policy`，模型仍会先猜一遍目标。
- 确认 `VerticalServiceRuntime` 的目标策略能够在写入前修正目标，但旧错误只给自然语言
  提示，没有把真实候选作为结构化字段交给模型。
- 确认 `ServiceAgent.run()` 在 Primary Capability 已经返回等待结果后仍会再次调用模型；
  这对客户档案的“先读后更新”有用，但不适合一次只允许执行一个 Lifecycle Action 的
  方案 Workflow。
- 通过不同 `request_id` 和重复的 Lead 输入日志确认，方案服务返回等待结果后，Lead Agent
  还会在同一用户轮次再次调用 `insurance_plan_service`；因此只终止 ServiceAgent 内部循环
  还不够，DeerFlow Adapter 也需要在待答结果处结束当前 Lead 轮次。
- 选定最小公共扩展：`ServiceCapabilityDefinition` 声明“目标仅由策略选择”和“执行后结束
  ServiceAgent”；保险方案启用这两个声明。DeerFlow Adapter 只在真实待答结果上生成
  `Command(goto=END)`，不改变普通完成结果的展示方式。

#### 第二轮步骤 3：实现确定性待答路由和重复 start 防护

状态：**已完成**

要做：

- 向 ServiceAgent 提供结构化的唯一待答目标约束。
- 唯一回复上下文固定待答 Interaction 所属实例和 Run；多目标时返回结构化选择，不让
  模型猜测。
- 在保险方案目标策略中拒绝待答上下文里的 `start`，并返回真实候选。

已经做：

- `ServiceCapabilityDefinition` 新增 `model_selects_target`。保险方案设为 `false` 后，模型
  Tool Schema 不再包含 `invocation_id`、`run_id`、`confirmation_interaction_id` 和
  `start_new_invocation`；这些字段全部由 `target_policy` 决定。
- 新增 `ServiceCapabilityTargetCandidate`，目标策略错误可以结构化返回真实实例、Run、
  Workflow task、主体、状态和待答 Interaction ID；ServiceAgent 不再只收到“请使用真实
  ID”这种无法直接执行的提示。
- DeerFlow Adapter 会把刚展示的 Workflow Interaction ID 写入受控 `AIMessage` 元数据；
  下一条用户消息进入同一服务时，将其注入
  `ServiceRequest.reply_to_workflow_interaction_ids`。该字段不对模型开放，目标策略仍会
  实时复核 ID，避免把旧消息当成当前待答项。
- 目标策略确认有多个真实实例且无法唯一定位时，ServiceAgent 不再猜测，而是让 Runtime
  创建带真实实例选项的持久化 `ServiceInteractionKind.SELECTION`。
- 用户解决服务级 SELECTION 后，Runtime 会把白名单内选中的真实实例立即同步到本次
  `ServiceAgent.run()` 的局部 `selected`。这样同一次调用随后执行 status、interactions
  或 Primary Capability 时，不会继续使用进入服务时的旧焦点。
- 保险方案 `target_policy` 会实时复核 Workflow 待答项，并阻止未结束 Primary Run 被
  同一客户或无明确客户的 `action=start` 重复创建。明确提供另一位已识别客户 ID 时仍可
  并行新建，保留多客户同时办理能力。
- `action=advance` 在存在待答交互时会被写入前拒绝；`action=respond` 仍按真实
  `interaction_id` 唯一绑定 Primary Run。
- 保险方案服务、Primary Capability、Prompt 和目标策略均升级为 V2；旧 V1 实例继续留在
  数据库但不会进入当前 V2 上下文，符合不恢复旧运行的断代要求。

#### 第二轮步骤 4：实现调用结束边界和字段消歧

状态：**已完成**

要做：

- Primary Capability 返回等待或终态后立即结束本次服务调用。
- 将保险方案生命周期操作使用的 `reason` 改成含义明确的字段，并同步 Schema、Handler
  与说明；不保留旧字段兼容。

已经做：

- `ServiceCapabilityDefinition` 新增 `stop_agent_after_execution`。保险方案启用后，一次
  Primary Capability 成功返回 `ServiceResponse` 就结束本次 `ServiceAgent.run()`；执行前
  目标拒绝仍可在剩余轮次内修正。
- DeerFlow Adapter 新增待答轮次边界：服务级交互或 Workflow
  `pending_interactions` 出现时，写入只含真实定位摘要的 `ToolMessage` 和用户可直接回答的
  `AIMessage`，随后使用 `Command(goto=END)` 结束当前 Lead Agent 轮次，防止 Lead 用同一
  条用户原话再次调用 `insurance_plan_service`。
- 普通完成结果不触发该边界，仍交给 Lead Agent 整理最终方案。
- `PlanRecommendationCapabilityInput.reason` 已断代改名为 `lifecycle_reason`，只允许
  `suspend` 和 `cancel` 使用；公共 Tool 外壳的 `reason` 继续表示模型为什么选择该能力，
  两者不再同名。

#### 第二轮步骤 5：同步说明并静态复核

状态：**已完成**

要做：

- 更新相关 `README.md` 和 `AGENTS.md`，说明确定性待答路由和单次调用边界。
- 只做源码、导出、调用点、差异和文档的一致性复核；严格不运行测试。

已经做：

- 更新根 `README.md`、根 `AGENTS.md`、`backend/AGENTS.md`、业务 README 和保险领域
  README，说明策略独占目标、结构化候选、受控回复上下文、双层结束边界和 V2 断代。
- 对本次涉及的 8 个 Python 文件执行 Ruff 格式化；随后执行同一范围的 Ruff 检查，结果
  为 `All checks passed!`。
- 执行 `git diff --check`，结果通过。
- 检查 `git status --short`，没有测试文件被新增或修改。
- 严格按用户要求，没有运行任何测试；也没有运行模块导入、启动服务、调用模型或执行
  数据库读写。运行时行为需要使用者重启服务后在真实对话中观察。
- 代码编写因环境原因中断并恢复后，又对同一组 8 个 Python 文件执行了一次 Ruff 格式化
  和 Ruff 检查：格式均无需变化，Lint 结果仍为 `All checks passed!`；发现并修正服务级
  SELECTION 后局部 `selected` 仍可能指向旧实例的边界后，再次格式化
  `orchestration.py`、复查同一组 8 个文件并执行 `git diff --check`，结果仍通过。测试文件
  状态没有变化，仍未运行任何测试。

## 9. 第二轮最终行为

正常的待答路径现在是：

```text
Workflow 返回 pending_interactions
  → Primary Capability 立即结束 ServiceAgent 本次调用
  → DeerFlow Adapter 保存定位摘要并直接展示问题
  → Command(goto=END) 结束当前 Lead Agent 轮次
  → 下一条用户消息带回受控 reply_to_workflow_interaction_ids
  → ServiceAgent 只填写业务 Action/response，不填写实例或 Run 目标
  → target_policy 实时复核 Interaction 并绑定真实 Primary Run
```

如果模型把预算回答再次解释为 `start`：

```text
target_policy 发现已有未结束 Primary Run
  → 在任何实例、租约、Run 或 Handler 写入前拒绝
  → 返回 ServiceCapabilityTargetCandidate 真实候选
  → ServiceAgent 在剩余预算内改为 respond/interactions
```

只有用户原话中明确出现另一位客户 ID，且该 ID 与所有未结束方案的已绑定主体不同，才允许
并行 `start`。若多个实例确实无法唯一选择，Runtime 会创建持久化 SELECTION，而不是让模型
按更新时间猜测。

## 10. 真实多轮测试与最新诊断

### 10.1 本轮测试文件和入口

状态：**已完成一次真实测试；文件迁移与日志补充已完成，迁移后没有再次调用模型**

- 测试文件：`business/tests/test_insurance_plan_conversation_live.py`
- 解释器：`backend/.venv/bin/python`
- 启动目录：`backend/`
- 启动命令：

  ```bash
  RUN_INSURANCE_PLAN_CONVERSATION_LIVE=1 \
    PYTHONPATH=. .venv/bin/python -m pytest \
    ../business/tests/test_insurance_plan_conversation_live.py -vv -s
  ```

- 逐轮记录：仓库根目录 `.deer-flow/live-tests/insurance-plan-conversation-<thread_id>.json`
- 运行日志：`backend/debug.log`

测试复用 `backend/debug.py` 的 `_setup_logging`。安装 `FileHandler` 时会临时把工作目录切到
`backend/`，所以即使调用者从其它目录启动，日志仍会写入上述固定文件。每轮用户原话和
Agent 最终回答都会打印到 pytest 控制台，同时写入逐轮 JSON；以后汇报测试时也应逐轮向
用户展示，而不能只给最终的通过或失败结论。

### 10.2 第一次真实测试结果

测试使用 Python 3.12.11，实际 pytest 进程显示为 `backend/.venv/bin/python3`。该文件是
`backend/.venv/bin/python` 的链接，两者最终指向同一个 Python 环境，因此不存在解释器
不一致问题。

真实测试执行了用户指定的七轮输入，结果为 **1 failed**：

1. 启动教学任务、补充教学主题、创建客户 00003 的详细档案、启动保险方案，这四轮成功。
2. 修改方案内档案草稿时，同一轮调用 `insurance_plan_service` 四次，还误用了 `bash`；
   修改没有落到原方案任务。
3. 接受和输入预算后，系统继续围绕新的档案 Review 打转，没有进入保额分配。
4. 预算轮再次调用 `insurance_plan_service` 四次，并出现
   `premium_budget.minimum_amount`、`premium_budget.maximum_amount` 缺失以及错误别名
   被拒绝的问题。
5. 测试最终在“一条用户消息最多调用一次 `insurance_plan_service`”的断言处失败，没有
   把重复调用当作偶发现象重试。

本次证据保存在：
`.deer-flow/live-tests/insurance-plan-conversation-live-insurance-plan-6cc3102f842d4fe1ac59137750567b62.json`。

### 10.3 已定位的主因

重复调用的主因已经定位到 Lead Agent 的 Tool 图结束语义：

1. `finish_vertical_service_turn_if_waiting` 返回 `Command(goto=END)`，并写入带受控
   Workflow Interaction ID 的等待 `AIMessage`。
2. `insurance_plan_service` 使用普通 `@tool`，其 `return_direct` 仍为默认的 `false`。
3. 当前 LangChain `create_agent` 为 `tools` 节点另外装配了一条固定条件边。该边只有在本轮
   所有 Tool 都是 `return_direct=true`，或产生结构化输出时，才会结束 Agent；普通 Tool
   完成后仍返回 `model`。
4. 因此 `Command(goto=END)` 没有独占本轮后续路径；真实记录显示等待消息写入后，Lead
   模型仍被再次调用，并可能用同一句用户原话重复调用服务。
5. Lead 后续又生成一条普通、没有受控标记的 `AIMessage`。下一轮只查看最近一条回答时，
   已经看不到前一条等待消息携带的 Workflow Interaction ID，于是回复目标绑定丢失，随后
   出现实例定位失败、新建重复 Workflow 和预算回答投错任务等连锁问题。

这说明之前“只返回 `Command(goto=END)` 就能终止 `create_agent` 当前轮次”的假设不成立。
后续修复必须在 Lead Agent 实际装配的图上建立真正的条件结束边界，不能只在业务 Tool 内
返回一个动态 `goto`。也不能简单把整个 `insurance_plan_service` 永久改成
`return_direct=true`，因为没有待答项的最终方案仍需要 Lead Agent 做正常整理；结束条件必须
只针对 `awaiting_user` 结果。

### 10.4 仍未完全定位的次级异常

第一次测试没有在开始前复用 `debug.py` 的文件日志配置，因此逐轮 JSON 只保存了
`Error invoking tool ... with error:` 这类已经被外层简化的文本，没有保存最早那次异常的
完整 Python 栈。以下两项还不能宣称已经找到全部底层原因：

- 修改档案草稿时，第一次空错误究竟由哪个内部校验或运行时分支抛出；
- 预算进入 ServiceAgent 后，模型为什么先后生成 `annual_budget_min` /
  `annual_budget_max`、`min` / `max` 等错误字段名。

迁移后的测试已经把日志固定到 `backend/debug.log`。下一次在修复 Lead 结束边界后重跑时，
应先保存或标注运行开始位置，再对照逐轮 JSON 和完整异常栈继续定位这两项；不要在缺少栈
证据时修改预算 Model。按用户本轮要求，目前没有修改任何业务代码。
