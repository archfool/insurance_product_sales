# ServiceAgent Continuation 优先处理与 Draft 修订修复：方案、进度和交接

## 1. 文档用途

本文记录一次真实客户档案对话故障的完整分析、冻结方案、实施步骤和完成情况。它既是本次
开发进度表，也是中断后的交接入口。新的开发者应当能够只阅读本文，就理解问题为什么发生、
正确状态机是什么、通用层和客户档案层分别要改什么，以及尚未完成的工作从哪里继续。

本次修改只涉及 `business/`，不修改 DeerFlow、LangChain 或 LangGraph；不增加、修改或运行
测试；不提供旧代码或旧数据库兼容。

## 2. 真实故障

日志位置：`backend/debug.log` 第 13756～13769 行。

对话背景：

1. 客户 `00001` 的 CREATE Draft 已经持久化；
2. Draft ID 为 `f5859f9f-cdbd-4e49-8387-15b9209de3a1`，revision 为 1；
3. `ServiceInvocation` 为 `6da13850-3035-4e95-825a-86780ae57e72`；
4. Pending Confirmation 为 `1a2d64a9-aa5e-433a-9c8b-0bf5963828b8`；
5. 用户没有接受 revision 1，而是说“将赵平安的家庭年收入改成100万元”。

日志证明 Draft、Invocation、主体、Continuation 和 Pending Confirmation 都定位正确。但是
`ServiceAgent` 第一轮在所有候选 Tool 中选择了 `service_insurance_customer_profile_read`，
读取正式文档后得到 `found=false`；第二轮又使用 `service_finish`，最终错误地告诉用户“正式
档案不存在，无法修改”。

这是语义路由错误，不是数据库错误、Draft 丢失、Pydantic 错误或 Python 异常，所以原日志中
没有 ERROR。当前 Runtime 只是把 `service_resolve_interaction` 添加到所有普通 Tool 后面，
没有把“先回答入站 Continuation”落实为状态机约束。

## 3. 正确业务流程

```text
用户：将赵平安的家庭年收入改成100万元
  ↓
可信 Continuation 精确指向 Pending Confirmation
  ↓
第一轮只允许 service_resolve_interaction
  ↓
旧 Confirmation 记录 approved=false
  ↓
旧 Continuation 在同一 ServiceAgent Run 内消费一次
  ↓
客户档案后续只允许修订或放弃当前 Draft，不允许读取正式档案
  ↓
ServiceAgent 调用 customer-profile update
  ↓
Handler 按 ServiceInvocation.id 读取 CREATE Draft revision 1
  ↓
完整正文中只把 annual_income 改为 1,000,000
  ↓
保存同一个 Draft 的 revision 2
  ↓
创建绑定 draft_id + revision 2 的新 Confirmation
  ↓
向用户展示修改后的草稿
```

## 4. 冻结方案

### 4.1 通用层：入站 Continuation 必须独占第一步

当 `ServiceRequest.reply_to_continuation` 是 `ServiceInteractionContinuation` 时，Runtime 已经
声明“本轮用户正在回答一个服务级待答项”。`ServiceAgent` 必须先从当前
`pending_interactions` 中找到完全一致的唯一 Interaction，并在第一轮只绑定
`service_resolve_interaction`。

不能同时向模型暴露普通 Capability、`service_finish`、`service_no_action` 或另一个控制 Tool。
否则 Prompt 只能建议顺序，模型仍可像本次故障一样合法选择 `read`。

精确目标不存在、已经结束、Invocation 不一致或出现歧义时必须在调用模型前失败关闭，不能把
Continuation 降级成普通新请求。

### 4.2 精确收窄 Interaction Tool Schema

第一轮 `service_resolve_interaction` 的模型可见 Schema 由真实 Interaction 投影：

- `interaction_id` 固定为 Continuation 指向的真实 ID；
- `response.kind` 固定为真实 Interaction 类型；
- Confirmation 只让模型填写 `approved`；
- Input 只让模型填写 `input_text`；
- Selection 只允许真实 `options.value`；
- `resolution_reason` 继续由模型解释用户原话怎样回答了该 Interaction。

Runtime 仍用完整 `ServiceAgentInteractionResolution` 做最终校验，并再次调用 Repository 的
CAS 解决逻辑。Schema 收窄只降低生成空间，不授予权限。

### 4.3 Interaction 成功后恢复业务 Tool

只有 Interaction 已经成功持久化为 resolved 后，才能：

1. 从本地 `pending_interactions` 删除旧项；
2. 记录本轮 resolved 摘要；
3. 清除同轮有效请求中的入站 Continuation；
4. 根据解决结果重新装配下一轮 Tool；
5. 同步更新 `bound_model`、参数 Schema 索引和候选 Tool 日志。

若解决失败，仍保持第一步独占状态，不能提前暴露业务 Capability。

### 4.4 批准与拒绝使用不同后续约束

- `approved=true`：下一步只能执行 Confirmation `context_data` 指向的 deferred Capability；
  Capability ID、版本和规范化输入必须完全一致，Interaction ID 由 Runtime 内部注入。
- `approved=false`：不得执行旧 deferred Capability。随后恢复领域允许的普通处理路径，由
  ServiceAgent 根据用户原话判断是修订、放弃，还是补充说明。

通用层不解析“年收入”等领域字段，也不硬编码客户档案 Tool 名。

### 4.5 客户档案层：有活动 Draft 时禁止正式 read 路径参与修改

客户档案服务将增加确定性的 Capability availability：当本轮 Continuation 指向当前客户档案
实例的 Draft Confirmation 时，普通 `create`、正式 `read`、`delete` 和未经批准的
`commit-draft` 不向 `ServiceAgent` 暴露；旧确认被拒绝后只保留 `update`、`discard-draft`
及必要的服务控制 Tool。

`update` Handler 已经具备正确行为：先按 `ServiceInvocation.id` 读取活动 Draft，只有没有
活动 Draft 时才从正式文档建立 UPDATE Draft。本次不改变完整文档提交原则，不向模型开放
任意 JSON Patch。

### 4.6 Prompt 和 description 消除冲突

客户档案 `ServiceAgent` 的选择顺序改成：

1. 存在入站 Continuation 时必须先解决 Interaction；
2. 用户修改待确认 Draft 时，对旧 revision 提交 `approved=false`；
3. 活动 Draft 存在时直接调用 `update`，禁止先读取正式档案；
4. 只有没有活动 Draft 且用户修改正式文档时，才允许使用正式 `read`；
5. `service_finish` 不能把“正式档案不存在”当作活动 CREATE Draft 无法修改的结论。

### 4.7 日志

`service_agent_tool_selection` 必须如实记录每轮实际绑定的候选 Tool。第一轮独占状态下，候选
列表只能出现 `service_resolve_interaction`，并额外记录 Continuation 门控状态、目标
Interaction ID 和 Interaction 类型。Interaction 解决后，下一轮日志记录重新装配后的真实
候选集合，便于确认领域收窄是否生效。

## 5. 明确不做的事情

- 不修改 DeerFlow、LangChain、LangGraph；
- 不增加、修改或运行测试；
- 不保留旧的“Continuation 与所有业务 Tool 并列”兼容模式；
- 不修改数据库表结构，不做数据库兼容或迁移；
- 不允许模型填写受控 Interaction、Invocation、Draft 或 revision 身份；
- 不把客户档案字段判断放进通用 ServiceAgent；
- 不把 Repository 内部 Patch 暴露给模型。

## 6. 实施步骤和进度

| 步骤 | 内容 | 状态 | 完成记录 |
| --- | --- | --- | --- |
| 1 | 阅读 Tool 调用可靠性开发指南，冻结方案并创建本文 | 已完成 | 2026-08-13：根据真实日志记录通用门控、精确 Schema、批准/拒绝后续路径和客户 Draft 收窄方案 |
| 2 | 实现 ServiceAgent 入站 Continuation 独占 Tool 和精确 Interaction Schema | 已完成 | 2026-08-13：第一轮只绑定精确 `service_resolve_interaction`；Confirmation/Input/Selection 分别投影最小封闭 Schema；目标失效时在模型调用前失败关闭 |
| 3 | 实现 Interaction 解决后的 Tool 重绑定及批准/拒绝分流 | 已完成 | 2026-08-13：新增原子化 Tool 重绑定；批准后只保留 deferred Capability，拒绝后明确排除旧 deferred Capability，再恢复领域允许的普通操作；日志携带真实门控状态 |
| 4 | 实现客户档案 Draft 状态下的 Capability 收窄并消除 Prompt 冲突 | 已完成 | 2026-08-13：服务升为 V9；Draft Continuation 期间隐藏 create/read/delete；commit/discard 要求活动 Draft；Prompt 与 description 明确 Draft 优先和禁止正式读取误终止 |
| 5 | 更新长期开发规范、架构说明和相关业务文档 | 已完成 | 2026-08-13：开发指南升为 2.0，新增执行顺序门规范、反例和检查项；同步更新根 `AGENTS.md` 与保险业务 README |
| 6 | 执行非测试型静态检查并完成交接 | 已完成 | 2026-08-13：定向 Ruff format/check、客户档案服务注册构造检查和 `git diff --check` 均通过；未运行任何测试 |

## 7. 实际代码落点

### 7.1 `services/agent.py`

- `_resolve_interaction_tool_schema()` 新增精确 Interaction 投影；
- `ServiceAgent.run()` 在调用模型前复核入站 Continuation 仍唯一对应 PENDING Interaction；
- 第一轮使用 `inbound_continuation_required` 门控，只绑定一个精确回答 Tool；
- `install_tool_set()` 统一刷新真实 Tool 列表、模型绑定、参数索引、候选日志和门控日志；
- Confirmation 批准后进入 `approved_confirmation_target_required`，只绑定 deferred
  Capability；
- Confirmation 拒绝后进入 `rejected_confirmation_reprocess_request`，排除旧 deferred
  Capability，再恢复领域可用 Tool；
- `service_agent_tool_selection` 日志增加 `tool_gate_state`，能够直接说明本轮候选集合为什么
  是当前形状。

### 7.2 `customer_profile_service.py`

- 客户档案服务及六项 Capability 断代升为 V9；
- `no_active_draft_during_continuation()` 在 Draft Continuation 期间隐藏 create、正式 read 和
  delete；
- `active_draft_required()` 让 commit-draft、discard-draft 只在真实活动 Draft 存在时可用；
- update 保持通用完整文档语义：优先修订活动 Draft，仅在没有 Draft 时才从正式档案建立
  UPDATE Draft；
- Prompt 和 Tool description 明确“先解决 Interaction、再修订 Draft”，并禁止把正式读取的
  `found=false` 当成 CREATE Draft 无法继续修改。

### 7.3 文档

- `TOOL_CALL_RELIABILITY_GUIDE.md` 升为 2.0，把入站 Continuation 执行顺序门纳入强制规范、
  反例和检查表；
- 根 `AGENTS.md` 同步新增仓库级硬性约束；
- 保险领域 `README.md` 更新为客户档案服务 V9 状态机说明；
- 本文持续记录每一步完成状态和中断接手信息。

## 8. 静态检查结果

本次只执行以下非测试型检查：

1. `ruff format`：两个 Python 修改文件无需继续格式化；
2. `ruff check`：两个 Python 修改文件通过；
3. 客户档案服务注册构造：成功得到 V9 服务和六项 Capability；
4. `git diff --check`：本次涉及文件没有空白符或补丁格式错误；
5. 旧 V8 客户档案服务标识检索：业务代码和文档中没有残留，保险方案自身的 V8 不属于本次
   修改范围。

按照用户要求，没有增加、修改或运行测试。工作区已有
`business/tests/test_insurance_plan_conversation_live.py` 改动属于此前工作，本次没有触碰。

## 9. 还要做什么

本次约定范围内没有未完成代码。服务进程需要重启才能加载 V9 定义；由于本项目明确不做代码
或数据库前后兼容，不应尝试让 V8 的运行中 `ServiceInvocation`、Interaction 或 Draft 原地
恢复到 V9。后续如需真实对话验证，应在用户另行安排测试时，从新的会话和新的服务实例开始。

## 10. 中断后的接手顺序

1. 先看第 6 节，未标记完成的步骤不能假设已经落盘；
2. 通用入口从 `business/src/business_platform/services/agent.py` 开始；
3. Runtime 对 Continuation 的持久化复核在 `services/orchestration.py`，不能只改 Prompt；
4. 客户档案 availability、Prompt 和 Capability description 位于
   `verticals/insurance/customer_profile_service.py`；
5. 每完成一个步骤立即更新本文；
6. 最后只运行 Ruff、`git diff --check` 和模块 import 等非测试检查；
7. 不要触碰现有测试文件，它们属于用户工作区已有改动。

## 11. 当前交接结论

核心代码、配套文档和非测试型静态检查已经完成。修复后的状态机不再允许
`ServiceAgent` 在入站 Continuation 尚未解决时选择普通 Capability；客户档案 Draft 修改也不
再依赖正式文档是否存在。接手者不需要再从数据库丢失、客户 ID 绑定或 Draft scope 方向重复
排查；如果将来真实对话仍有异常，应首先查看 `service_agent_tool_selection.tool_gate_state`：
第一轮必须是 `inbound_continuation_required`，拒绝旧确认后的下一轮必须是
`rejected_confirmation_reprocess_request`，并核对候选 Tool 中没有正式 read。
