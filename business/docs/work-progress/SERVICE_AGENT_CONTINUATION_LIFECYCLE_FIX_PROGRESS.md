# ServiceAgent 同一请求内 Continuation 生命周期修复进度与交接

## 1. 文档用途

本文记录一次真实客户档案对话暴露出的通用状态缺陷：用户在上一轮看到客户档案创建草稿后，
下一轮没有接受旧草稿，而是要求把年收入从 60 万元改成 90 万元。`ServiceAgent` 正确地先
拒绝旧 Confirmation，再读取正式档案，最后生成新的创建草稿；但 Runtime 仍把进入本次请求
时携带的旧 `ServiceInteractionContinuation` 当作新草稿的 Confirmation，导致新草稿在
Handler 前被错误拒绝。

本文既是工作进度，也是中断后的接手说明。新开发者应能只阅读本文和其中列出的代码位置，
继续完成尚未完成的步骤，而不需要重新分析 `debug.log` 的超长 JSON。

## 2. 用户要求和修改边界

本次按用户确认的方案实施：

1. 成功回答服务级 Interaction 后，本次 ServiceAgent Run 内的入站 Continuation 立即失效；
2. 后续模型轮次不再看到已经解决的待答项；没有其它待答项时移除
   `service_resolve_interaction`；
3. 旧 Confirmation 只有在已批准、参数完全一致且尚未消费时才能直接授权；
4. 用户拒绝旧草稿后提交了不同的新参数，应创建新的 Confirmation；
5. 用户拒绝后若模型原样重提完全相同的操作，不得再次打扰用户确认；
6. 身份损坏、错误 Invocation、丢失 Interaction 等情况继续失败关闭。

明确边界：

- 只修改 `business/src/business_platform/services/` 的通用 ServiceAgent/Runtime；
- 不在客户档案、保险方案或教学服务中增加特例；
- 不修改 DeerFlow、LangChain、LangGraph；
- 不修改数据库表和 migration；
- 不增加旧字段、旧状态或旧数据库兼容；
- 不添加或修改测试代码，也不运行测试。

## 3. 真实故障证据

日志文件：`backend/debug.log`，关键行 13679～13685。

同一个 `request_id=7fe07ad0-7907-4423-8c14-37715b6e4981` 中，三个模型轮次并非重试：

| Round | Tool | 真实含义 |
| --- | --- | --- |
| 1 | `service_resolve_interaction` | 对旧 Confirmation `4e6d1afd-...` 提交 `approved=false`，拒绝年收入 60 万的旧草稿 |
| 2 | `service_insurance_customer_profile_read` | 读取正式客户档案；旧草稿从未写入，因此正式档案不存在 |
| 3 | `service_insurance_customer_profile_create` | 为客户 `00001` 生成一份年收入 90 万的新创建草稿 |

Round 3 的主体和目标实例是正确的：

```text
resolved_subject_id = 00001
ServiceInvocation.subject_id = 00001
target.start_new_invocation = false
```

错误发生在 `checkpoint=confirmation`，Handler 没有开始，`capability_run=null`：

```text
ServiceStateError:
confirmation interaction is unavailable, rejected, or does not match the capability arguments
```

入站 `ServiceRequest.reply_to_continuation` 始终指向旧 Interaction：

```text
service_interaction_id = 4e6d1afd-b334-40f8-a44b-3673222a23d0
service_invocation_id  = f435e960-fd95-470f-ac5f-3db4ba92b25c
```

Round 1 已把该 Interaction 解决为 `approved=false`，但 Round 3 的
`_resolve_capability_confirmation()` 仍在 `orchestration.py` 中读取原始 `request`，仅凭
“它是 Confirmation 且 Invocation 相同”就先绑定旧 ID，随后才发现它被拒绝且参数不匹配。

## 4. 根因

### 4.1 入站 Continuation 被错误当成长生命周期授权

`ServiceRequest.reply_to_continuation` 表达的是“用户进入本次服务调用时，正在回答紧邻上一轮
展示的哪个问题”。它是一张一次性的入场凭证，不是整个 ServiceAgent 多轮循环都可以重复使用
的授权。

当前 Runtime 把原始 `ServiceRequest` 闭包传给每一次 Capability 调用。Round 1 解决旧
Interaction 后，这个对象没有变化；Round 3 因而再次看到旧 Continuation。

### 4.2 模型侧待答状态也是进入请求时的一次快照

`pending_interactions` 和绑定的 Tool Schema 在进入 `ServiceAgent.run()` 时构造一次。即使
Round 1 已经解决 Interaction，Round 2、Round 3 的候选 Tool 中仍有
`service_resolve_interaction`，模型上下文里也仍保留旧待答项。真实日志中模型没有重复调用，
但这种陈旧状态会提高误调用概率。

### 4.3 Confirmation 自动定位条件过宽

当前 `_resolve_capability_confirmation()` 只要发现 Continuation 指向同一 Invocation 的
Confirmation，就把该 ID 当作本次确认。正确的直接授权条件必须同时包含：

- 同一 owner、scope、service/version、Invocation；
- Interaction 类型为 Confirmation；
- 状态为 `RESOLVED`；
- `approved=true`；
- `context_data` 与当前 Capability ID、版本、Invocation 和完整规范化参数一致；
- 尚未被其它 Run 消费。

不满足这些条件时不能笼统抛一个异常：不同情况需要不同结束语义。

## 5. 最终设计

### 5.1 Runtime 维护本次调用的 `effective_request`

`VerticalServiceRuntime` 在进入 `ServiceAgent` 前建立本地 `effective_request`，初始值等于入站
`ServiceRequest`。`resolve_interaction` 成功持久化回答后，将：

```text
effective_request.reply_to_continuation = None
```

后续 `invoke_capability` 使用 `effective_request`，而不是继续使用原始请求。原始请求仍保存在
Receipt、路由审计和模型消息中，用于证明用户是从哪个待答项进入；清除只影响同一次
ServiceAgent Run 后续动作的授权视图，不删除审计。

清除时机只能是 Interaction 已通过 CAS 成功保存并返回成功 Dispatch 后。输入修正、状态冲突
或 Repository 异常时不能提前清除，否则用户答案没有落盘却失去重试目标。

### 5.2 ServiceAgent 更新本地待答投影

`ServiceAgent` 成功收到 `service_interaction_resolved` 后：

1. 从本地 `pending_interactions` 删除该 Interaction；
2. 把它加入本地已解决摘要，供后续模型理解刚才发生了什么；
3. 若没有其它待答项，下一轮 Tool 绑定移除 `service_resolve_interaction`；
4. 向消息历史追加 Runtime 生成的状态更新，明确旧 Interaction 已解决且不可再次回答；
5. 后续 Tool 选择日志使用更新后的候选 Tool 和待答摘要。

本次不尝试在 ServiceAgent 中复制整个 Repository。Capability 执行前 Runtime 仍重新读取真实
状态；模型侧刷新只负责减少陈旧选择空间，不替代权限校验。

### 5.3 Confirmation 按状态和参数分类

对于 Continuation 指向的真实 Confirmation：

| 状态 | 当前参数 | 处理 |
| --- | --- | --- |
| 已批准、未消费 | 完全一致 | 复用，允许后续执行 |
| 已批准 | 不同 | 不复用；为新参数创建/复用新的 Pending Confirmation |
| 已拒绝 | 不同 | 旧草稿已经结束；为修改后的新参数创建/复用新 Confirmation |
| 已拒绝 | 完全一致 | 确定性拒绝，不再次展示相同操作 |
| 仍 Pending | 完全一致 | 返回原 Pending Interaction，不重复创建 |
| 仍 Pending | 不同 | 先要求处理当前待答项，不并行覆盖 |
| 已消费 | 完全一致 | 拒绝重复执行 |
| Interaction 丢失、服务/范围/实例不符 | 任意 | 失败关闭 |

因此，真实故障中的 60 万旧草稿 `approved=false` 与 90 万新草稿参数不同，会进入“创建新
Confirmation”，而不是抛 `pre_execution_state_rejected`。

### 5.4 日志和错误分类

增加单行 JSON 状态事件，记录：

- 哪个 Interaction 在本次 ServiceAgent Run 内被成功解决；
- 原 Continuation 是否已从后续授权视图清除；
- 后续还剩哪些 Pending Interaction；
- Confirmation 是复用批准、复用 Pending、因参数变化创建新确认，还是因相同操作已拒绝而
  结束。

不能继续把“丢失、拒绝、已消费、参数不同”全部压成同一个异常文本。公开响应保持通俗，日志
使用稳定 `reason_code` 区分。

## 6. 实施步骤和状态

| 步骤 | 内容 | 状态 | 完成记录 |
| --- | --- | --- | --- |
| 1 | 创建本文，记录证据、根因、最终设计和修改边界 | 已完成 | 2026-08-13 已创建 |
| 2 | Runtime 增加本次调用的有效 Continuation 生命周期 | 已完成 | 新增 `effective_request`；成功解决入站 Interaction 后才清除，失败时保留原 Continuation |
| 3 | ServiceAgent 刷新已解决 Interaction 的模型可见状态与候选 Tool | 已完成 | 删除已解决项、追加可信状态更新；无剩余待答时同步移除并重新绑定 resolve Tool |
| 4 | 强化 Confirmation 状态与参数分类 | 已完成 | 已批准/拒绝/Pending/已消费/身份错误分别处理；新参数生成新确认，相同已拒绝操作不重复询问 |
| 5 | 更新长期开发规范 | 已完成 | 开发指南升至 1.8，并同步根 `AGENTS.md` 的强制约定 |
| 6 | 静态差异和空白符检查 | 已完成 | `git diff --check` 与两个改动 Python 文件的 `ruff check` 均通过；未运行测试、服务或模型 |

## 7. 中断后的接手顺序

1. 先核对第 6 节，未标“已完成”的步骤都不能假设已经闭环；
2. 阅读 `services/orchestration.py` 中 `handle()` 内的 `invoke_capability`、
   `resolve_interaction` 闭包；
3. 阅读 `_resolve_capability_confirmation()` 的 Continuation 自动定位分支；
4. 阅读 `services/agent.py` 中 Tool Schema 构造和 `service_resolve_interaction` 成功分支；
5. 每完成一步立即更新本文；
6. 不修改测试，不运行测试，不改外部框架。

## 8. 实际修改清单

### 8.1 `services/orchestration.py`

- 在 `_handle_once()` 中增加 `effective_request`。原始 `request` 不变，继续承担 Receipt 与
  审计职责；Agent 成功解决入站 Interaction 后，才清除有效请求中的
  `reply_to_continuation`；
- 增加 `service_agent_continuation_consumed` 单行 JSON 日志，记录原 Continuation、已解决
  Interaction、Invocation 和清除结论；
- 新增 `CapabilityConfirmationStateError`，携带稳定 `reason_code`、用户可读消息和完整诊断；
- `_resolve_capability_confirmation()` 不再先绑定旧 ID 再做一个笼统判断，而是按状态表分类；
- 执行前拒绝日志新增 `confirmation_state_diagnostic`，保存实际 Interaction、期望完整参数、
  Pending 候选和 Continuation 来源。

### 8.2 `services/agent.py`

- 成功执行 `service_resolve_interaction` 后，从本地 `pending_interactions` 删除已解决项；
- 记录 `resolved_during_current_agent_run` 摘要，不伪造 Repository Pydantic 快照；
- 追加 Runtime 生成的 `SystemMessage`，明确旧 Interaction 已失效，并列出剩余待答项；
- 没有其它待答项时，同时刷新 `tools`、`candidate_tools`、`tool_parameters_by_name` 和
  `bound_model`，确保下一轮 Provider 实际看不到 `service_resolve_interaction`；
- 增加 `service_agent_interaction_state_refreshed` 日志；若 Runtime 返回的已解决 ID 不在
  Agent 可信待答快照中，则以 `resolved_interaction_state_mismatch` 失败关闭。

### 8.3 规范文档

- `TOOL_CALL_RELIABILITY_GUIDE.md` 升到 1.8，增加“同一次 Agent Run 内 Continuation 只能
  消费一次”和 Confirmation 分类规则；
- 根 `AGENTS.md` 同步该规则，后续 Agent 修改相关代码前会自动看到；
- 本文持续记录了每一步的完成状态。

## 9. 诊断事件与稳定原因码

新增或强化的事件：

- `service_agent_continuation_consumed`：Runtime 已清除同轮后续授权视图中的入站 Continuation；
- `service_agent_interaction_state_refreshed`：Agent 已刷新待答项和真实 Tool 绑定；
- `capability_confirmation_classified`：记录复用批准、复用 Pending、参数变化或创建新确认；
- `capability_pre_execution_state_rejected`：拒绝时使用细分原因码，并携带完整确认诊断。

主要 Confirmation 原因码包括：

- `confirmation_approved_same_arguments`；
- `confirmation_rejected_same_arguments`；
- `approved_confirmation_arguments_changed`；
- `rejected_confirmation_arguments_changed`；
- `confirmation_pending_for_different_arguments`；
- `confirmation_already_consumed`；
- `confirmation_continuation_missing`；
- `confirmation_continuation_identity_mismatch`；
- `confirmation_continuation_kind_mismatch`。

## 10. 当前交接结论

Runtime 的一次性 Continuation 生命周期和 `ServiceAgent` 同轮状态刷新已经完成：原始
`request` 继续用于 Receipt 和审计，同轮后续 Capability 只接收 `effective_request`；只有
Interaction 已成功持久化且返回 `service_interaction_resolved` 后，才从有效请求中清除匹配
的入站 Continuation。`ServiceAgent` 会删除本地已解决项、保存本轮解决摘要、追加可信的
`runtime_state_update`；没有其它待答项时会同步刷新 `tools`、`candidate_tools`、参数索引和
`bound_model`，使 `service_resolve_interaction` 真正从下一轮 Provider Schema 消失。下一步应
强化 Confirmation 的状态与参数分类。

Confirmation 分类现已完成。新增 `CapabilityConfirmationStateError`，把原先笼统的
`pre_execution_state_rejected` 拆成稳定原因码；`_resolve_capability_confirmation()` 会对
owner、scope、service/version、Invocation、kind、status、完整参数、批准结果和消费标记逐项
核对。旧确认与新参数不一致时不再授权，也不再误判为同一操作：已解决旧确认会退回新确认
创建路径；完全相同且已拒绝的操作会确定性结束；完全相同且仍 Pending 的操作复用原待答项；
同一实例还有不同参数的 Pending Confirmation 时禁止并排创建。

本次方案已经全部落盘，没有剩余必做代码。按用户要求没有添加、修改或运行测试，也没有启动
服务、调用模型或访问数据库；因此真实对话动态验证仍待用户后续明确安排。静态检查已经通过。
