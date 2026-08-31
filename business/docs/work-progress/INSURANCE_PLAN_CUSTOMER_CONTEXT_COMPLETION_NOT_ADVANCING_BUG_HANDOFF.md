# 保险方案客户信息补全前两轮未实际生效问题分析与交接

## 1. 文档用途

本文记录一次真实“保险方案推荐”对话中，客户信息补全第 1、2 轮虽然已经通过
`ServiceAgent` 调用 Capability，也进入了 `WorkflowAgent`，但没有完成实际字段补全和确认、
仍然停留在 `complete-customer-context` Node 的问题。

本文面向后续接手修复的新开发者，目标是让接手者不依赖原聊天记录，也能理解：

1. 用户实际说了什么；
2. `ServiceAgent` 最终提交了什么；
3. `WorkflowAgent` 和 Handler 实际执行了什么；
4. 为什么结构上合法的 Tool Call 没有完成业务补全；
5. 这个问题与损坏 Tool JSON、Node Tool 参数修正之间是什么关系；
6. 后续修复时应优先处理哪些合同和状态边界。

本文只做事故分析、方案建议和工作交接。本次没有修改任何业务代码、测试代码、其它文档、
数据库、DeerFlow、LangChain 或 LangGraph，也没有运行测试。

## 2. 当前状态

- 当前阶段：**根因已经通过日志和源码静态核对，尚未实施代码修复**。
- 日志时间：2026-08-30 18:49～18:55（Asia/Shanghai）。
- 日志文件：
  `/Users/yucuigao/src/insurance_product_sales/backend/debug.log`。
- 主要 Workflow Task：`3a050ec5-d0be-4bb8-a165-cf38db6fb839`。
- Service Invocation：`f7a035d1-a695-4664-bb73-4f769abf9810`。
- Primary Capability Run：`d7590ab4-5654-468f-adc1-40ca171525a0`。
- 问题 Node：`complete-customer-context`。
- 问题 Skill：`insurance-plan-complete-customer-context@14`。
- Service Capability Tool：`service_insurance_plan_recommendation_primary`。
- Workflow Node Tool：
  `workflow_skill_insurance_plan_complete_customer_context_v_14`。
- 后续讨论结论：已经确认会新增“模型输入 → 权威 Capability 输入”的确定性转换层，以减少
  模型需要生成的固定协议层级；转换层的公共机制和保险方案接入将先作为 Tool 调用可靠性
  工作处理。
- 本文所记录的“JSON 合法但没有完成实际补全”属于另一项业务语义问题。用户已经确认修复
  方向，但决定稍后再实施；在此之前不能把它误记为已经由转换层解决。

## 3. 一句话结论

前两轮没有进入下一 Node，并不是 Workflow Runtime 没有执行，也不是前两轮最终仍有未修复的
WorkflowAgent Tool 协议错误，而是 `ServiceAgent` 把用户原话转换成了“结构合法但业务内容
严重缺失”的 `CustomerContextAnswerBatch`：

1. 第 1 轮只提交了客户类型、主题和预算值，漏掉成员健康、职业风险、负债，以及三个
   `confirm_*`；缺省的 `confirm_* = false` 还使提交的值继续处于未确认状态；
2. 第 2 轮只提交了 `round_number=2`，没有提交任何事实或确认；
3. 当前 `CustomerContextAnswerBatch` 只强制要求 `round_number`，所以这两份回答都通过了
   Pydantic；
4. Handler 会把任何通过校验且轮次正确的回答计入 `completed_rounds`，再检查高风险字段；
5. 高风险字段仍未解决，因此 Handler 正常返回 `SkillNeedsInput`，继续留在同一 Node；
6. 现有 ServiceAgent/WorkflowAgent Tool 参数修正机制只会处理协议和合同错误，不能识别
   “所有字段都是可选，所以 JSON 合法，但没有忠实表达用户原话”的语义丢失。

这是一类“合法但空洞的 Tool 参数”问题，与最后第 3 轮的“Tool JSON 本身损坏”是两个独立
问题。

## 4. 调用链和问题所在位置

本次流程可简化为：

```text
用户原话
  ↓
Lead Agent 的保险方案服务 Gateway Tool
  ↓
ServiceAgent
  ↓  生成 service_insurance_plan_recommendation_primary 参数
Capability Runtime / TargetPolicy
  ↓  把 customer_context_answer 合并进 Workflow Task input
WorkflowAgent
  ↓  生成当前 Node 的 CustomerContextCompletionDraft
complete-customer-context Handler
  ↓  apply_customer_context_answer()
assess_critical_fields()
  ├─ 仍有高风险缺失 → SkillNeedsInput，停留在当前 Node
  └─ 全部满足       → SkillCandidate，继续后续流程
```

前两轮的问题发生在第一条模型翻译边界：

```text
用户自然语言 → ServiceAgent → CustomerContextAnswerBatch
```

`ServiceAgent` 生成的 JSON 可以解析、Tool 名和 Interaction ID 也正确，因此公共协议和
Pydantic 都没有报错；但它没有把用户已经明确表达的事实和确认完整写进业务对象。

## 5. 日志阅读注意事项

### 5.1 同一句用户输入出现两次，不代表用户发送了两次

日志中同一句用户消息会在 DeerFlow 图继续运行时被输入清理中间件再次扫描。例如：

- 第 1 轮用户消息出现在约 16598、16618 行，位置都是 `pos=17`；
- 第 2 轮用户消息出现在约 16623、16639 行，位置都是 `pos=21`；
- 第 3 轮用户消息出现在约 16644、16661 行，位置都是 `pos=25`。

这些是同一历史消息被不同图步骤再次处理，不是六次用户输入。判断真实用户轮次时，应结合：

- 消息在历史中的 `pos`；
- `ServiceRequest.request_id`；
- `lead_turn_key`；
- 时间和紧随其后的 ServiceAgent 调用。

### 5.2 “进入 WorkflowAgent”不等于“Node 已完成”

`WorkflowAgent` 只负责为当前固定 Node 准备一个合法的
`CustomerContextCompletionDraft`。Node 是否完成由 Python Handler 决定。即使
WorkflowAgent 最终 Tool Call 合法，Handler 仍可以根据权威状态返回：

- `SkillNeedsInput`；
- `SkillCandidate`；
- 领域失败。

本次前两轮都是 WorkflowAgent 最终修正成功，但 Handler 检查后返回
`SkillNeedsInput`。

## 6. 完整事件时间线

| 时间 | 用户/组件 | 关键事件 | 结果 |
| --- | --- | --- | --- |
| 18:50:23 | 用户 | 提供全家低职业风险、全家健康、子女教育、预算 5～10 万、无负债、客户类型 | 信息本身较完整 |
| 18:50:26～18:50:29 | ServiceAgent | 第一次损坏 JSON；第二次生成可解析 Tool Call | Capability 得到一份不完整的第 1 轮回答 |
| 18:50:44～18:51:03 | WorkflowAgent | 两次客户类型候选重复；第三次修正成功 | Handler 执行后仍有 6 个高风险路径，生成第 2/3 轮 Input |
| 18:52:21 | 用户 | 回复“确认上述信息” | 用户意图是确认当前展示内容 |
| 18:52:24 | ServiceAgent | 首次生成可解析 Tool Call | 实际只提交 `round_number=2` |
| 18:52:32～18:52:55 | WorkflowAgent | `risk_level=medium`、漏 `skill_input`；第三次修正成功 | Handler 将空回答计为第 2 轮，生成第 3/3 轮 Input |
| 18:55:22 | 用户 | 明确逐项确认第 3 轮全部缺失字段 | 用户内容足以补全当前六项 |
| 18:55:26～18:55:31 | ServiceAgent | 连续三次损坏 Tool JSON | Capability/Workflow 未执行，本轮失败 |

## 7. 第 1 轮详细分析

### 7.1 用户原话

日志约 16598 行：

```text
赵平安为男性，全家职业风险等级低，全家都健康，主题是子女教育，年度保费5-10万，
家庭负债无。客户类型family_with_children。
```

这句话至少明确表达了：

- M001 赵平安性别为男性；
- 全家职业风险等级低；
- 全家健康；
- 本次主题为子女教育；
- 年度保费预算为 5～10 万元；
- 家庭无负债；
- 客户类型为 `family_with_children`。

### 7.2 ServiceAgent 最终提交的原生参数

请求 ID：`5c9c3caf-a49a-4219-ba03-d70d9c129ef1`。

第一次模型响应是损坏 JSON；第二次在日志约 16607 行生成了可解析 Tool Call。去掉公共说明
后，实际业务值是：

```json
{
  "round_number": 1,
  "customer_type": {
    "primary_type": "family_with_children",
    "secondary_traits": ["young_children"]
  },
  "focus_topic": {
    "primary_topic": "child_education"
  },
  "annual_budget": {
    "currency": "CNY",
    "minimum_amount": 50000,
    "maximum_amount": 100000,
    "basis": "existing_plus_new"
  }
}
```

它没有提交：

- `member_updates`；
- M001、M002、M003 的健康信息；
- 成员职业风险等级；
- `financial_update.liabilities=[]`；
- `confirm_customer_type=true`；
- `confirm_focus_topic=true`；
- `confirm_annual_budget=true`。

### 7.3 Pydantic 补默认值后的权威输入

日志约 16609 行的 `service_capability_subject_resolved.capability_input` 显示，完整校验后
这些未提交字段变成：

```json
{
  "round_number": 1,
  "member_updates": [],
  "financial_update": null,
  "coverage_needs": null,
  "customer_type": {
    "primary_type": "family_with_children",
    "secondary_traits": ["young_children"]
  },
  "confirm_customer_type": false,
  "focus_topic": {
    "primary_topic": "child_education",
    "supporting_topics": [],
    "salesperson_statement": null
  },
  "confirm_focus_topic": false,
  "annual_budget": {
    "currency": "CNY",
    "minimum_amount": "50000",
    "maximum_amount": "100000",
    "basis": "existing_plus_new",
    "salesperson_statement": null
  },
  "confirm_annual_budget": false,
  "cannot_provide_paths": [],
  "notes": null
}
```

这份对象在类型上完全合法，所以 ServiceAgent 的 Tool 参数修正机制不会启动。

### 7.4 WorkflowAgent 内部修正不是最终阻塞原因

第 1 轮进入 WorkflowAgent 后：

1. 协议尝试 1：三个 `customer_type_candidates` 都使用
   `family_with_children`，被 Pydantic 拒绝，日志约 16612 行；
2. 协议尝试 2：仍然重复主类型，再次被拒绝，日志约 16615 行；
3. 协议尝试 3：改成三个不同主类型，Tool Call 合法，日志约 16617 行。

因此 WorkflowAgent 的 Node Tool 参数错误最终已经修正。Node 没有完成，是因为 Handler
接收到的 `customer_context_answer` 仍不完整。

### 7.5 Handler 如何处理第 1 轮回答

`apply_customer_context_answer()` 会：

1. 检查 `round_number` 是否等于 `completed_rounds + 1`；
2. 合并 `member_updates`；本轮为空，所以健康和职业风险没有写入；
3. 合并 `financial_update`；本轮为 `null`，所以“无负债”没有写入；
4. 如果提交了 `customer_type`，使用本轮 `confirm_customer_type` 重建
   `CustomerTypeAssessment`；本轮为 `false`，所以类型被标记为未确认；
5. 如果提交了 `focus_topic`，使用本轮 `confirm_focus_topic` 设置确认状态；本轮为
   `false`；
6. 如果提交了 `annual_budget`，使用本轮 `confirm_annual_budget` 设置确认状态；本轮为
   `false`；
7. 把 `completed_rounds` 和 `last_applied_answer_round` 都更新为 1。

特别需要注意：如果正式档案中的 `customer_type` 原本已经被初始状态视为确认，当前实现仍会
在“同一个类型被重新提交、但 `confirm_customer_type` 缺省为 false”时把确认状态降级成
未确认。这不是模型参数格式错误，而是状态合并语义存在风险。

### 7.6 第 1 轮结束后的真实未解决字段

第 2 轮 ServiceAgent 模型上下文中保存了第 1 轮运行输出。`pending_interactions` 明确列出：

```text
/profile/members/M001/health_summary
/profile/members/M002/occupation_risk_class
/profile/members/M002/health_summary
/customer_type
/focus_topic
/annual_budget
```

这与第 1 轮被漏掉或未确认的字段完全一致。因此 Handler 返回第 2/3 轮 Input 是当前代码下
的确定性结果，不是 WorkflowAgent 随机重复提问。

## 8. 第 2 轮详细分析

### 8.1 用户原话

日志约 16623 行：

```text
确认上述信息
```

从对话语义看，用户是在确认 Agent 刚展示的当前内容。ServiceAgent 同时可以看到：

- 用户原话；
- 可信 `reply_to_continuation`；
- 当前唯一 pending Interaction；
- 第 2/3 轮完整 prompt；
- 最近 Capability Run 的输入和输出。

### 8.2 ServiceAgent 实际提交

请求 ID：`a162fefb-8dd0-48f5-aa35-cfd9bc80b67d`。

日志约 16628 行的模型 Tool Call 实际只包含：

```json
{
  "capability_input": {
    "command": {
      "action": "respond",
      "interaction_id": "2f7dc39a-7962-516f-8578-b88657bf5dad",
      "response": {
        "kind": "input",
        "answer": {
          "field": "customer_context_answer",
          "value": {
            "round_number": 2
          }
        }
      }
    }
  },
  "selection_reason": "对应当前待答的阶段二客户信息补全交互，用户确认上述信息。"
}
```

它正确选择了：

- `respond`；
- 当前真实 Interaction ID；
- `kind=input`；
- `field=customer_context_answer`；
- 第 2 轮。

但没有提交任何被确认的值或确认标记。

### 8.3 完整校验后的空回答

日志约 16630 行显示，Pydantic 默认值把它扩展为：

```json
{
  "round_number": 2,
  "member_updates": [],
  "financial_update": null,
  "coverage_needs": null,
  "customer_type": null,
  "confirm_customer_type": false,
  "focus_topic": null,
  "confirm_focus_topic": false,
  "annual_budget": null,
  "confirm_annual_budget": false,
  "cannot_provide_paths": [],
  "notes": null
}
```

它是一个“只有轮次，没有实际回答”的空批次。

### 8.4 为什么空批次通过了合同

`CustomerContextAnswerBatch` 当前只有：

```python
round_number: int
```

是无默认值的必填字段。其它字段要么默认空集合、要么默认 `None`、要么默认 `false`。

当前 Model Validator 只检查：

- `confirm_customer_type=true` 时必须有 `customer_type`；
- `confirm_focus_topic=true` 时必须有 `focus_topic`；
- `confirm_annual_budget=true` 时必须有 `annual_budget`；
- 成员 ID 和 `cannot_provide_paths` 不重复。

它没有检查：

- 至少提交一个实际更新或无法提供路径；
- 当前 pending prompt 中每一个高风险路径都被回答；
- 用户说“确认”时必须有具体值和 `confirm_* = true`；
- 空回答不能消耗轮次。

所以 ServiceAgent 没有收到任何修正反馈。

### 8.5 WorkflowAgent 第二轮内部修正

第 2 轮进入 WorkflowAgent 后：

1. 协议尝试 1：两个问题使用了不允许的 `risk_level="medium"`，Schema 只允许
   `high` 或 `low`，日志约 16633 行；
2. 协议尝试 2：`action="execute"` 但漏掉整个 `skill_input`，日志约 16636 行；
3. 协议尝试 3：提交完整合法的 Tool Call，日志约 16638 行。

这些错误也都在 Node 层完成了修正，不是最终停留原因。

### 8.6 Handler 为什么继续第 3 轮

Handler 接受 `round_number=2` 后：

- 没有合并任何成员、财务、类型、主题或预算事实；
- 没有改变任何确认状态；
- 仍然把 `completed_rounds` 更新为 2；
- `assess_critical_fields()` 再次得到同一批未解决高风险路径；
- 返回第 3/3 轮 `SkillNeedsInput`。

第 3 轮 ServiceAgent 上下文中的最近 Run 清楚保存了第 2 轮空输入，以及完全相同的六项待补
字段。这证明第 2 轮不是“确认已经落盘但 WorkflowAgent 没看到”，而是确认根本没有进入
`CustomerContextAnswerBatch`。

## 9. 第 3 轮为何最终没有挽回

第 3 轮用户改为逐项明确回答：

```text
确认以下信息：赵平安身体健康，李慧职业风险等级低，李慧身体健康，
客户主类型为family_with_children，咨询主题为子女教育，年度保费最高预算10万元。
```

ServiceAgent 三次生成的业务内容已经覆盖当前六项：

- M001 健康；
- M002 职业风险等级；
- M002 健康；
- 客户类型和确认标记；
- 主题和确认标记；
- 预算和确认标记。

但这三次 `function.arguments` 都不是合法 JSON：

1. 第一次在 `selection_reason` 前缺少关闭 `capability_input` 的 `}`；
2. 第二次重复同类错误；
3. 第三次混入 `</invoke>` 和 `DSML parameter` 标记。

因此第 3 轮在 ServiceAgent 协议层结束：

```text
error_kind=service_agent_protocol
reason_code=invalid_tool_calls_stalled_or_exhausted
execution_started=false
```

本轮没有创建 Capability Attempt，也没有进入 WorkflowAgent。它与前两轮的“合法但空洞”是
不同问题，但两者叠加后造成三轮补全全部用完、用户最终仍看到错误。

## 10. 源码行为和根因代码位置

### 10.1 业务回答合同过于宽松

文件：

`business/src/business_platform/verticals/insurance/plan_recommendation/models.py`

实体：`CustomerContextAnswerBatch`

关键行为：

- 只有 `round_number` 必填；
- 所有实际更新字段都允许为空；
- 三个确认字段默认 `false`；
- 没有“非空回答”校验；
- 没有“覆盖当前请求路径”校验。

### 10.2 状态合并允许确认状态被缺省 false 降级

文件：

`business/src/business_platform/verticals/insurance/plan_recommendation/rules.py`

实体：`apply_customer_context_answer()`

关键行为：

- 提交 `customer_type` 时，`confirmed` 直接等于本轮
  `answer.confirm_customer_type`；
- 提交 `focus_topic` 时，确认状态直接取本轮 `confirm_focus_topic`；
- 提交 `annual_budget` 时，确认状态直接取本轮 `confirm_annual_budget`；
- 无论是否真正更新了字段，只要轮次匹配，最后都把 `completed_rounds` 更新为
  `answer.round_number`。

### 10.3 Handler 只能相信结构化回答

文件：

`business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py`

实体：`_complete_customer_context_handler()`

关键行为：

1. 从 Workflow Task input 读取 `customer_context_answer`；
2. 调用 `apply_customer_context_answer()`；
3. 调用 `assess_critical_fields()`；
4. 仍有高风险路径就返回 `SkillNeedsInput`；
5. Handler 不重新解析本轮 `ServiceRequest.user_request`，也不会从自然语言恢复 ServiceAgent
   漏掉的字段。

这意味着 ServiceAgent 是当前用户回答进入 Workflow 权威状态的唯一自然语言翻译边界。

### 10.4 动态 Schema 只收窄分支，没有收紧当前必答字段

文件：

`business/src/business_platform/verticals/insurance/plan_service.py`

实体：`_insurance_plan_model_input_schema()`

当前投影会确定：

- `action=respond`；
- 当前真实 Interaction ID；
- Interaction kind；
- `answer.field=customer_context_answer`。

但它仍然复用完整 `CustomerContextAnswerBatch` Schema，没有根据当前
`unresolved_high_risk_paths` 把本轮实际待答字段设为必填，也没有改变“只有
`round_number` 必填”的事实。

## 11. 根因分层

### 11.1 直接根因：ServiceAgent 语义提取不完整

模型理解了应该调用哪个 Tool、哪个 Action、哪个 Interaction，但没有忠实地把用户自然语言
中的全部事实和确认映射成强类型字段。

第 1 轮属于“部分提取”；第 2 轮属于“几乎完全没有提取”。

### 11.2 合同根因：空回答在 Schema 上合法

如果合同要求当前回答必须至少包含一个实际更新或 `cannot_provide_paths`，第 2 轮会在
Capability/Handler 前被拒绝，并得到结构化修正机会。当前合同没有该约束。

### 11.3 状态根因：缺省确认值具有破坏性

`confirm_* = false` 同时承担两种含义：

1. 用户明确表示“不确认”；
2. 模型根本没有填写这个字段。

这两种语义不应等价。当前 Pydantic 默认值无法区分它们，状态合并又把 false 当成权威结果，
因此可能把原本已确认的状态降级。

### 11.4 轮次根因：轮次计数与有效业务变更没有绑定

当前只要轮次号正确，空批次也会推进 `completed_rounds`。三轮上限因此可能被模型的空回答
消耗，而不是被三次真实补全尝试消耗。

### 11.5 协议修正盲区：合法 JSON 不会触发坏参数修正

两套 Tool 参数修正机制都基于可观察的协议或合同错误：

- JSON 无法解析；
- 字段缺失；
- 字段多余；
- 枚举错误；
- 类型错误；
- 自定义 Pydantic Validator 失败；
- Runtime 返回结构化 `REPAIR_REQUIRED`。

如果所有缺失业务字段在 Schema 中都是可选，模型的回答就不会触发任何修正。系统当前没有
“用户原话明确说了 X，但 Tool 参数没有 X”的通用语义完整性校验。

## 12. ServiceAgent 与 WorkflowAgent 两套修正机制的关系

### 12.1 ServiceAgent 修正机制

ServiceAgent 面向完整 Capability，处理：

- Tool JSON 损坏；
- 零个或多个 Tool Call；
- Tool Call ID 缺失；
- Tool arguments 根不是对象；
- 公共外壳错误；
- Capability `input_model` 校验错误；
- 受控目标字段错误；
- Runtime/TargetPolicy 的可修正决定。

可解析、且有可信 Tool Call ID 的错误使用配对的 `ToolMessage(status="error")`，可携带：

- 完整路径；
- JSON Pointer；
- `required_action`；
- `preserve_paths`；
- 父对象允许字段；
- 最小正确结构；
- 被拒绝参数和 Pydantic 明细。

损坏 JSON 没有可信可配对的 Tool Call，因此不回放损坏 `AIMessage`，而是追加一个短小的
`SystemMessage`，只告诉模型：

- Tool 名；
- 规范化语法类别；
- 行、列、字符位置；
- 是否发生在末尾；
- 根必填字段；
- 从参数根重新生成完整 Tool Call。

### 12.2 WorkflowAgent 修正机制

WorkflowAgent 面向当前唯一 Node Tool，处理：

- 没有调用唯一 Tool；
- 调用了错误 Tool；
- Action 与分支字段不匹配；
- `execute` 缺少 `skill_input` 或 `child_input`；
- Node Skill input 的 Pydantic 错误；
- 原生 Node Tool JSON 损坏。

本次实际例子：

- 重复客户主类型候选；
- `risk_level="medium"`；
- `execute` 没有 `skill_input`。

WorkflowAgent 会重新使用同一份可信 Node 上下文，附加一个修正 `HumanMessage`，明确当前
唯一 Tool、允许的 Action、错误明细、顶层结构和重试次数。当前实现对损坏 JSON 还会把完整
被拒绝参数和绑定 Schema 放进修正消息；这与 ServiceAgent 最近采用的“完整坏 JSON 只写日志、
模型只看安全摘要”策略不同，后续若统一两层行为需要单独设计，不能直接复制实现。

### 12.3 两套机制都无法自动发现本次语义丢失

第 1、2 轮的 ServiceAgent 参数：

- JSON 合法；
- Tool 名正确；
- Interaction ID 正确；
- Action、kind、field 正确；
- `CustomerContextAnswerBatch` Pydantic 合法。

所以 ServiceAgent 不会修正。

WorkflowAgent 看到的是已经合并进 Task input 的空缺业务对象，它的职责是生成 Node Draft，
不是回头重新解析用户原话。因此 WorkflowAgent 也无法补回 ServiceAgent 丢失的信息。

## 13. 建议修复方向

下面只是供后续设计讨论的建议，本次没有实施。修复时应先确定边界，再修改代码。

### 13.1 首要：拒绝空的 `CustomerContextAnswerBatch`

至少应满足下列条件之一：

- `member_updates` 非空；
- `financial_update` 有显式字段；
- `coverage_needs` 非空；
- 提交并确认客户类型、主题或预算；
- `cannot_provide_paths` 非空；
- 有其它明确允许的实质回答。

只提交 `round_number` 不应被视为完成一轮。

需要进一步决定：这是放在领域 Model Validator、TargetPolicy、Capability Handler，还是
`complete-customer-context` Handler 中。为了取得当前 pending 路径，单靠领域 Model
Validator 可能不够，通常还需要 Runtime 上下文校验。

### 13.2 把轮次号改为 Runtime 权威字段

当前轮次可以从 `continuation_state.completed_rounds + 1` 确定，不需要模型生成。让模型填写
轮次增加了错误和空耗轮次机会。建议由 Runtime 在受控 Continuation 中确定性填写。

### 13.3 区分“未提交确认字段”和“明确不确认”

可选方向包括：

1. 把 `confirm_*` 改成 `bool | None`，`None` 表示未提交，`false` 表示明确不确认；
2. 使用判别式确认 Action，而不是缺省布尔值；
3. 如果新提交值与已有已确认值相同且没有明确否认，保留原确认状态；
4. 只有明确拒绝或变更流程才能把已确认状态降级。

无论选哪一种，都不应继续让模型漏字段产生的默认 false 破坏已有确认事实。

### 13.4 根据当前 pending 路径生成更严格的模型可见 Schema

当前受控 Continuation 已经唯一确定 pending Interaction。模型侧 Schema 可以进一步明确：

- 当前必须回答哪些成员和字段；
- 哪些值必须配套 `confirm_*`；
- 无法提供时必须写入哪个 `cannot_provide_paths`；
- 只允许当前轮真实成员 ID；
- 不允许提交一个完全空的批次。

Runtime 仍应使用完整 `input_model` 做最终校验，不能只相信投影 Schema。

### 13.5 减少模型生成的固定 JSON 层级

当前模型必须重复生成：

```text
capability_input.command.response.answer.value
```

但在可信 Continuation 中，`action`、Interaction ID、kind、answer field 和轮次都已经确定。
可考虑让模型只生成真正的 `CustomerContextAnswerBatch` 业务字段，再由 Runtime 确定性扩展成
完整权威 Capability 输入。

若采用该方案，需要新增明确的模型输入转换边界或断代修改 Capability 输入合同；当前
`model_input_schema_projector` 只允许安全收窄原 Schema，不能任意把扁平对象转换为另一棵
权威输入结构。

### 13.6 校验本轮待答路径是否被覆盖

建议在 Handler 前或 Handler 内使用当前 `unresolved_high_risk_paths` 进行确定性覆盖检查：

- 一个路径已经由本轮结构化回答提供；或
- 一个路径被明确列入 `cannot_provide_paths`；
- 否则本轮不能被计为完成。

这比尝试通用比较“用户原话是否遗漏”更可靠，因为 Runtime 已经知道自己具体问了哪些路径。

### 13.7 为“确认上述信息”定义明确语义

需要产品和技术共同确认：

- 用户说“确认上述信息”时，是确认 pending prompt 中展示的当前值，还是仍要求模型重新
  抄写一遍所有值？
- 候选列表、待确认事实和真正缺失值之间如何区分？
- 对健康等此前没有结构化值的字段，普通“确认”能否视为确认“健康”，还是必须逐项说明？

如果允许确认当前展示值，建议 Runtime 保存可确认的结构化候选快照，并让模型提交
`confirm_current_values` 或确认路径，而不是重新生成全部值。没有结构化候选的字段仍必须由
用户明确提供。

### 13.8 与“模型输入 → 权威 Capability 输入”转换层的职责边界

后续已经确认会新增公共的确定性转换机制，但转换层本身只解决“模型应该填写什么结构、
Runtime 应该补齐哪些可信协议字段”的问题，不能自动承担全部客户信息补全语义。

建议把两层职责明确分开：

1. 公共转换机制负责验证模型可见的强类型输入，调用领域绑定的确定性转换器，并把转换结果
   重新交给 Capability 的完整 `input_model` 校验；
2. 保险方案转换器负责把浅层客户回答包装成权威 `respond` 命令，并从可信 Continuation
   注入 `action`、`interaction_id`、Interaction kind、`answer.field` 和当前轮次；
3. 转换器不得调用 LLM、数据库或外部接口，不得根据模糊文本推断新的客户事实，也不得改变
   模型已经提交的业务值；
4. `CustomerContextAnswerBatch` 是否为空、是否覆盖本轮待答路径、确认状态如何合并，仍是
   保险方案领域合同和状态规则，不能藏在公共转换组件中；
5. 权威输入校验发现的可修正业务错误，需要映射回模型实际看得见的浅层字段路径；内部深层
   路径和完整输入继续保留在诊断日志中；
6. 转换器自身异常、可信运行时字段装配失败或转换后出现本应不可能的合同错误，应按系统
   实现错误处理，不能让模型无意义地重复生成参数。

这项边界意味着：先完成转换层，只能降低 Tool JSON 层级和损坏概率，不代表本问题已经修复。
只有下面的业务语义事项全部落地后，才能关闭“客户信息补全未实际生效”问题。

### 13.9 已确认延后实施的业务语义事项

用户已接受以下方向，但决定在 Tool 参数可靠性改造完成后再单独实施。接手者不得在转换层
改造中顺手改变这些规则，也不得因为浅层 Tool Call 成功就把这些事项标记为完成。

1. **拒绝空回答**：只有 `round_number`，或者所有业务字段均为空、`None`、`false` 的回答，
   不得进入 Handler，也不得消耗补全轮次。
2. **校验待答路径覆盖情况**：当前 `unresolved_high_risk_paths` 中的每一个路径，都必须由
   本轮结构化值覆盖，或者被明确写入 `cannot_provide_paths`；否则返回结构化修正信息。
3. **轮次由 Runtime 控制**：根据当前持久化状态计算下一轮编号，模型可见输入中不再要求
   填写 `round_number`，避免错误轮次或空回答推进计数。
4. **区分未填写与明确否认**：不能继续用缺省 `confirm_* = false` 同时表示“模型漏填”和
   “用户明确不确认”。应使用可区分的合同，或者由明确的确认 Action 表达否认。
5. **保护已有确认状态**：重复提交相同值但没有明确否认时，不得把已经确认的客户类型、
   主题或预算降级为未确认。
6. **定义简写确认语义**：若产品允许“确认上述信息”，Runtime 应保存本轮可确认的强类型
   候选快照，并让回答绑定精确候选或路径；没有候选值的字段不能靠一句笼统确认凭空补齐。
7. **动态收紧模型可见合同**：受控 Continuation 已经确定当前待答项时，模型只看到本轮
   允许填写的成员、字段和无法提供路径，不再看到无关 Action 或无关回答分支。
8. **错误反馈使用模型侧路径**：例如模型填写的是浅层 `member_updates`，修正消息就不能只
   返回 `command.response.answer.value.member_updates` 这类模型从未见过的权威路径。
9. **轮次推进与有效回答绑定**：只有完成本轮覆盖校验并成功合并至少一个有效业务事实或
   明确无法提供项后，才能更新 `completed_rounds` 和 `last_applied_answer_round`。
10. **保持 WorkflowAgent 边界**：WorkflowAgent 继续只处理当前 Node Draft，不重新解析
    `ServiceRequest.user_request`，也不替 ServiceAgent 猜测被遗漏的客户事实。

后续设计时，建议把这些事项组成一个独立的领域修复变更，并逐项核对第 15 节的完成判定。
不要把它们做成公共转换器的默认行为，因为其它 Capability 未必存在“轮次”“待答路径”或
“确认状态”等保险方案专属概念。

## 14. 建议实施步骤

后续获得代码修改授权后，建议按以下顺序推进：

| 步骤 | 工作内容 | 当前状态 |
| --- | --- | --- |
| 1 | 与用户确认空回答、确认降级、简写确认和模型可见降层的目标方向 | 已确认方向；具体业务语义延后设计 |
| 2 | 确定修复边界：领域 Model、TargetPolicy、Capability Runtime、Workflow Handler 各负责什么 | 待开始 |
| 3 | 设计新的 `CustomerContextAnswerBatch` 非空和路径覆盖合同 | 待开始 |
| 4 | 设计确认状态不被缺省值降级的合并规则 | 待开始 |
| 5 | 由 Runtime 确定轮次、Interaction 元数据和固定回答外壳，并明确与公共转换层的边界 | 方向已确认；尚未实施 |
| 6 | 通过公共转换机制降低 ServiceAgent 模型可见 JSON 层级 | 方向已确认；另项 Tool 可靠性工作实施 |
| 7 | 实施代码并补充诊断日志，确保能区分空回答、未覆盖路径和明确无法提供 | 待开始 |
| 8 | 按用户届时授权和仓库规范完成验证，复查三轮上限不会被空回答消耗 | 待开始 |

### 14.1 与当前 Tool 参数可靠性工作的先后关系

当前先处理两项通用协议工作：WorkflowAgent 不向修正模型重放坏 JSON，以及建立公共的
“模型输入 → 权威 Capability 输入”确定性转换机制。保险方案可以作为转换机制的第一个
接入点，但当前阶段只改变模型可见协议和可信字段装配，不改变客户补全的业务完成条件。

上述通用工作完成后，再从本节步骤 2 开始处理本问题。届时应以转换后的浅层模型输入为基础
设计非空、路径覆盖和确认合同，避免重新恢复深层 `command.response.answer.value` 输入。

## 15. 修复完成判定建议

后续修复至少应满足：

1. 第 1 轮示例原话中的健康、职业风险、负债、客户类型、主题和预算不会静默丢失；
2. `confirm_*` 缺省值不会把已有确认状态降级；
3. 只有 `round_number` 的回答被拒绝，且不增加 `completed_rounds`；
4. 当前待答高风险路径必须被值或 `cannot_provide_paths` 覆盖；
5. ServiceAgent 的结构化修正消息能指出未覆盖路径和应执行动作；
6. WorkflowAgent Node Tool 修正仍只处理 Node Draft，不承担重新解析 ServiceRequest 的责任；
7. 第 3 轮示例如果生成合法 JSON，应能完成 M5 并进入后续 Candidate/Review 流程；
8. 损坏 Tool JSON 仍保持 fail-closed，不允许自动补括号后直接执行；
9. 完整用户原话、模型 Tool Call、权威 Capability 输入和 Handler 未解决路径都能从日志串联；
10. 不通过修改 DeerFlow、LangChain 或 LangGraph 来绕开业务合同问题。

## 16. 关键证据索引

### 16.1 日志

文件：`/Users/yucuigao/src/insurance_product_sales/backend/debug.log`

- 16598：第 1 轮用户原话；
- 16603～16607：第 1 轮 ServiceAgent 损坏 JSON 和修正后的合法 Tool Call；
- 16609：第 1 轮 Pydantic 默认值补全后的 Capability 输入；
- 16612、16615、16617：第 1 轮 WorkflowAgent 两次拒绝和第三次成功；
- 16623：第 2 轮用户“确认上述信息”；
- 16628：第 2 轮只含 `round_number=2` 的 ServiceAgent Tool Call；
- 16630：第 2 轮完整默认值对象；
- 16633、16636、16638：第 2 轮 WorkflowAgent 两次拒绝和第三次成功；
- 16644：第 3 轮逐项确认原话；
- 16651、16655、16659：三次损坏 Tool JSON；
- 16660：`service_agent_protocol` 最终错误投影。

### 16.2 代码

- `business/src/business_platform/verticals/insurance/plan_recommendation/models.py`
  - `CustomerContextAnswerBatch`
  - `PlanRecommendationTaskInputV14`
- `business/src/business_platform/verticals/insurance/plan_recommendation/rules.py`
  - `initial_customer_context_state()`
  - `apply_customer_context_answer()`
  - `build_field_states()`
  - `assess_critical_fields()`
- `business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py`
  - `_complete_customer_context_handler()`
  - `_customer_context_questions()`
- `business/src/business_platform/verticals/insurance/plan_service.py`
  - `_insurance_plan_model_input_schema()`
  - `build_insurance_plan_service_registration()`
- `business/src/business_platform/services/agent.py`
  - `_repair_tool_message()`
  - `_protocol_repair_message()`
  - `_safe_validation_payload()`
  - `_invalid_tool_json_repair_feedback()`
  - `ServiceAgent.run()` 的 Tool 协议和 Capability 输入修正分支
- `business/src/business_platform/workflows/agent.py`
  - `WorkflowAgent._protocol_repair_message()`
  - `WorkflowAgent._decision_from_response()`
  - 原生 Workflow Tool JSON 诊断和 Pydantic 修正路径

### 16.3 相关交接文档

- `business/docs/work-progress/SERVICE_AGENT_TOOL_ARGUMENT_REPAIR_PROGRESS.md`
- `business/docs/work-progress/SERVICE_AGENT_INVALID_TOOL_JSON_REPAIR_PROGRESS.md`
- `business/docs/work-progress/WORKFLOW_TOOL_JSON_DIAGNOSTICS_PROGRESS.md`
- `business/docs/work-progress/TOOL_CALL_RELIABILITY_REFACTOR_PROGRESS.md`

## 17. 本次文档工作完成记录

1. 已核对三轮用户输入、三个 ServiceRequest、三个 Interaction ID 和最终错误投影；
2. 已提取第 1、2 轮原生 ServiceAgent Tool 参数及 Pydantic 默认值补全后的权威输入；
3. 已核对两轮 WorkflowAgent 的拒绝原因和最终成功尝试；
4. 已核对 `CustomerContextAnswerBatch`、`apply_customer_context_answer()`、
   `assess_critical_fields()` 和 `_complete_customer_context_handler()`；
5. 已区分“合法但空洞的参数”“Node Tool 合同错误”和“ServiceAgent 损坏 JSON”三类问题；
6. 已记录建议修复方向、实施顺序、完成判定和证据索引；
7. 后续讨论已确认新增公共确定性转换机制，并明确转换层与客户补全业务语义校验的职责
   边界；
8. 已把拒绝空回答、路径覆盖、Runtime 权威轮次、确认状态保护、简写确认和错误路径映射等
   延后实施事项记录在第 13.9 节；
9. 截至本次更新，仍没有修改业务代码、测试代码和其它文档，也没有运行测试。
