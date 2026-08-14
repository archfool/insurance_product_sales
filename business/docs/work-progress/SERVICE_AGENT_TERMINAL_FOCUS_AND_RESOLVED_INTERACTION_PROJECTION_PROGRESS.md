# ServiceAgent 终态焦点与历史 Interaction 模型投影优化：工作进度和交接文档

| 项目 | 内容 |
| --- | --- |
| 创建日期 | 2026-08-14 |
| 当前阶段 | **代码与文档已完成；静态差异检查通过，按要求未运行测试** |
| 当前负责人 | Codex |
| 问题来源 | 在同一会话成功创建客户 `00001` 后，请求创建客户 `00003`；创建 Capability 明明已经绑定给 `ServiceAgent`，模型却受旧终态焦点和旧已解决 Confirmation 干扰，错误选择 `service_no_action` |
| 本次目标 | 只优化模型侧服务状态投影：已完成实例不再作为当前模型焦点；普通新请求不再投影旧的已解决 `ServiceInteraction` |
| 明确不做 | 不增加 `service_no_action` 的确定性校验；不修改控制 Tool description；不修改 `ServiceAgent` Prompt；不修改 DeerFlow、LangChain、LangGraph；不修改或运行测试 |
| 兼容策略 | 断代修改，不增加旧行为开关、旧状态兼容或数据库迁移 |

> 接手要求：继续工作前必须完整阅读本文档和
> `business/docs/development-standards/TOOL_CALL_RELIABILITY_GUIDE.md`，然后查看
> `git status --short`。当前工作区已有大量属于此前任务的改动，不能覆盖、回滚或整理与本次
> 工作无关的文件。

## 1. 目的是什么

本次修改解决的是“持久化审计状态”和“模型当前决策状态”没有充分分开的具体问题。

`ServiceFocus` 可以长期保存最近访问过的 `ServiceInvocation`，便于导航和审计；
`ServiceInteraction` 的已解决记录也必须完整持久化。但这两类历史状态不能不加区分地继续
进入下一次普通新请求的 `ServiceAgent` 上下文，否则模型可能把上一笔已经结束的业务误认为
当前仍在办理的业务。

本次采用以下两条规则：

1. Repository 中的 `ServiceFocus` 可以继续指向历史实例；只有当该焦点对应的
   `ServiceInvocation` 仍在本轮活动实例集合中时，才把它投影成模型的当前 `focus`。
2. 当 `ServiceRequest.reply_to_continuation is None` 时，本轮属于普通新请求。旧的、已经
   `RESOLVED` 的 `ServiceInteraction` 不进入 `ServiceAgent` 模型上下文。完整记录仍保存在
   Repository 中，不删除、不改写。

这两项修改只收窄模型能看到的上下文，不改变 Capability 权限、TargetPolicy、Interaction
状态机、请求防重或业务数据。

## 2. 已确认的故障证据

`backend/debug.log` 第 14251 行显示：

- 本轮用户明确请求创建客户 `00003`；
- 候选 Tool 中存在 `service_insurance_customer_profile_create`；
- `active_invocations=[]`，说明上一笔客户 `00001` 的服务实例已经不再活动；
- `focus.invocation_id` 仍指向上一笔已经完成的客户 `00001` 实例；
- `recent_resolved_service_interactions` 仍包含上一笔业务的两个已解决 Confirmation；
- 模型错误选择 `service_no_action`，并错误声称 Capability Tool 没有展示。

当前 `_load_state()` 只把非终态实例放进 `invocations`，但它从 Repository 读取 `focus` 后没有
同步构造模型侧的活动焦点。Capability 完成后，编排器还会调用 `_focus_invocation()`，因此
“历史焦点存在、活动实例为空”是正常可出现的持久化状态，问题只在于它不应原样进入模型。

同样，`_load_state()` 会读取最近已解决 Interaction，并由 `_compact_context()` 投影成
`recent_resolved_service_interactions`。这些记录在 Continuation、审计和排错时有价值，但对
一个没有 `reply_to_continuation` 的普通新请求没有当前控制意义。

## 3. 详细实施方案

### 3.1 保留持久化状态，不做删除

本次不删除或清空 Repository 中的 `ServiceFocus`，也不删除已解决 `ServiceInteraction`。
原因是：

- `ServiceFocus` 仍可用于历史导航和审计；
- 已解决 Interaction 是人工确认和状态变更的真实证据；
- 删除历史数据会把模型投影优化错误地变成数据生命周期修改；
- 本次需求只要求减少模型干扰，不要求改变持久化合同。

### 3.2 构造模型可见的活动焦点

在 `VerticalServiceRuntime._handle_once()` 完成 `_load_state()` 后，根据本轮已经过滤出的活动
`invocations` 构造 `model_focus`：

```text
focus 为空
  → model_focus = None

focus.invocation_id 存在于活动 invocations
  → model_focus = focus

focus.invocation_id 不存在于活动 invocations
  → model_focus = None
```

`model_focus` 只传给 `ServiceAgent.run()`。原始 `focus` 仍可供现有确定性初始实例选择和路由
代码使用；而该选择逻辑本来就只会在活动 `invocations` 中匹配焦点，因此不会复用终态实例。

这样可以把影响严格限制在模型状态投影，不扩大到 Repository 或业务目标选择语义。

### 3.3 普通新请求隐藏旧的已解决 Interaction

在调用 `ServiceAgent.run()` 前构造 `model_recent_resolved_interactions`：

```text
request.reply_to_continuation is None
  → model_recent_resolved_interactions = ()

request.reply_to_continuation 非空
  → model_recent_resolved_interactions = recent_resolved
```

普通新请求因此不会在 `_compact_context()` 中生成旧的
`recent_resolved_service_interactions`，统一 Tool 选择日志中的模型路由投影也不会把这些旧项
描述成当前上下文。

带可信 Continuation 的请求暂时保持原有投影范围，避免本次修改顺便扩大成 Interaction
续接协议重构。Continuation 的真实性仍由现有 Repository 和 Runtime 校验负责。

### 3.4 注释要求

代码注释要明确说明：

- Repository 历史焦点与模型当前焦点不是一回事；
- 判断是否活动必须基于当前版本、当前 owner/scope 下已经过滤后的 `invocations`；
- 普通新请求隐藏旧已解决 Interaction 只是模型投影，不是删除审计记录；
- 同一次 `ServiceAgent` Run 内新解决的 Interaction 仍由现有
  `resolved_interaction_summaries` 维护，不受本次入口投影影响。

## 4. 工作步骤与实时进度

| 步骤 | 工作内容 | 状态 | 实际结果 |
| --- | --- | --- | --- |
| 1 | 完整阅读 Tool 调用可靠性开发指南，核对日志和 Service 状态加载/投影调用链 | 已完成 | 已确认根因、边界和最小修改位置 |
| 2 | 建立本工作进度和交接文档，写明目标、非目标、方案和风险 | 已完成 | 本文档已创建 |
| 3 | 在通用 Service 编排层构造活动 `model_focus` | 已完成 | Repository 中仍保留历史焦点；只有仍位于活动实例集合中的焦点才传给 `ServiceAgent` |
| 4 | 普通新请求向 `ServiceAgent` 传入空的旧已解决 Interaction 投影 | 已完成 | `reply_to_continuation is None` 时传入空元组；pending 和持久化审计均未改变 |
| 5 | 静态核对调用路径、查看差异并更新本文档 | 已完成 | `git diff --check` 通过，相关文件未发现行尾空白；按要求未运行测试 |

## 5. 预计修改文件

### 5.1 业务代码

- `business/src/business_platform/services/orchestration.py`
  - 在 `_handle_once()` 中区分 Repository 状态和模型投影状态；
  - 不修改 `service_no_action`；
  - 不修改 Tool Schema、description 或 Prompt。

### 5.2 文档

- `business/docs/work-progress/SERVICE_AGENT_TERMINAL_FOCUS_AND_RESOLVED_INTERACTION_PROJECTION_PROGRESS.md`
  - 每完成一步立即更新状态和实际结果。
- `business/docs/development-standards/TOOL_CALL_RELIABILITY_GUIDE.md`
  - 版本更新为 2.3；
  - 增加终态历史焦点不进入模型当前焦点的规则；
  - 增加普通新请求不投影旧已解决 Interaction 的规则和评审项。

## 6. 风险和静态核对点

1. **不能误删审计记录**：Repository 查询和保存逻辑保持不变。
2. **不能破坏活动焦点**：活动实例中的真实焦点仍必须原样传给模型。
3. **不能影响确定性目标选择**：`_select_initial_invocation()` 继续使用原有状态和活动实例
   白名单，不因模型投影而改变。
4. **不能破坏 Continuation**：带 `reply_to_continuation` 的请求仍保留现有已解决项投影；
   `pending_interactions` 不做任何裁剪。
5. **不能改用户明确排除的方案**：不得增加 `service_no_action` 语义检查，不得改 Prompt 或
   Tool description。
6. **不能碰外部框架**：修改范围仅限 `business/`。
7. **不能运行测试**：完成后只查看相关代码、`git diff` 和 `git diff --check`；不运行 pytest、
   live test 或服务。

## 7. 中断后的接手方法

1. 阅读本文档第 1～6 章。
2. 执行 `git status --short`，确认工作区已有大量历史改动。
3. 查看 `business/src/business_platform/services/orchestration.py` 中：
   - `_handle_once()`；
   - `_load_state()`；
   - `_select_initial_invocation()`；
   - 调用 `agent.run()` 的位置。
4. 只在 `_handle_once()` 的模型投影边界实施第 3 章方案。
5. 不要修改 `business/src/business_platform/services/agent.py` 中的：
   - `ServiceNoActionReason`；
   - `_no_action_tool_schema()`；
   - `_no_action_message()`；
   - `ServiceAgent` Prompt。
6. 修改完成后更新第 4、8、9 章，并执行第 6 章列出的静态核对。

## 8. 已经完成的代码改动

已修改 `business/src/business_platform/services/orchestration.py` 中的
`VerticalServiceRuntime._handle_once()`：

1. 使用 `_load_state()` 已经完成版本、owner/scope 和非终态过滤的 `invocations` 构造
   `active_invocation_ids`。
2. 新增模型投影变量 `model_focus`。只有持久化 `focus.invocation_id` 仍属于活动实例时才保留；
   否则向 `ServiceAgent` 传入 `None`。
3. 新增模型投影变量 `model_recent_resolved`。普通新请求传入空元组；带 Continuation 的请求
   暂时保留原有已解决 Interaction 快照。
4. `ServiceAgent.run()` 改为接收上述两个模型投影变量。原始 `focus` 仍供现有确定性初始实例
   选择使用，Repository 数据没有被删除或改写。
5. 已在代码中补充详细中文注释，解释持久化历史与模型当前状态的区别，以及为什么不能让
   普通新请求继续携带旧已解决 Interaction。
6. 已把上述两条可跨垂直服务复用的结论同步到
   `TOOL_CALL_RELIABILITY_GUIDE.md` 2.3，后续新服务可直接按同一规则实现。
7. 已执行静态差异检查：
   - `git diff --check` 通过；
   - 本次涉及文件未发现行尾空白；
   - 核对 `ServiceAgent.run()` 实参后，确认 `focus` 使用 `model_focus`，
     `recent_resolved_interactions` 使用 `model_recent_resolved`；
   - 未修改 `service_no_action` 校验、控制 Tool description、`ServiceAgent` Prompt；
   - 未修改 DeerFlow、LangChain、LangGraph；
   - 未修改或运行测试。

## 9. 剩余工作

本次授权范围内没有剩余代码工作。

由于用户明确要求不运行测试，本次没有通过真实 LLM 对话验证模型是否会稳定选择
`service_insurance_customer_profile_create`。后续若单独安排人工验证，建议复现以下最小场景：

```text
创建并确认客户 00001
  → 再请求创建客户 00003
  → 查看 service_agent_tool_selection
  → 预期 routing_state.focus 为 null
  → 预期模型消息中的 recent_resolved_service_interactions 为空
  → 预期候选 create Tool 正常保留
```

这项后续验证不是本次未完成代码，不应在没有新的测试授权时自行执行。
