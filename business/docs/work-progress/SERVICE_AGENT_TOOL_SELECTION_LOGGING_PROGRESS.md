# ServiceAgent Tool 选择日志实施进度与交接

## 1. 目的

本文记录 `ServiceAgent` Tool 选择日志的设计、实施进度和接手方式。

过去的日志主要集中在 Tool JSON 损坏、参数校验失败、TargetPolicy 拒绝或 Handler 异常。
这些日志能解释“为什么已选择的 Tool 没有执行成功”，却不能稳定回答下面的问题：

- 当前运行的是哪个 `ServiceAgent`；
- 模型当时可以选择哪些 Tool；
- 模型最终选择了哪个 Tool；
- 模型是否一个 Tool 都没有选择；
- 模型是否选择多个、未知或损坏的 Tool Call；
- 选择发生在第几轮，当时有哪些实例、Run 和待处理 Interaction；
- 本轮选择是否发生在前一次参数修正之后。

本次增加统一的 `service_agent_tool_selection` 事件，让正常选择和异常选择使用相同字段查询。

## 2. 修改边界

本次只修改：

- `business/src/business_platform/services/agent.py`；
- Tool 调用可靠性开发指南；
- 本交接文档。

不修改具体保险、教学等垂直服务，不修改 DeerFlow、LangChain、LangGraph，不修改数据库，
不增加兼容分支。按用户此前对当前开发工作的要求，不添加或修改测试代码，也不运行测试。

## 3. 日志边界

### 3.1 没有候选 Tool

如果 `available_capabilities` 和 `pending_interactions` 同时为空，现有代码不会调用模型，而是
直接创建系统级 `ServiceAgentInputRequest`。此时记录：

```text
event = service_agent_tool_selection
model_invoked = false
selection_result = no_candidate_tool
selected_tool = null
candidate_tools = []
```

这可以区分“模型没有选择 Tool”和“模型根本没有拿到候选 Tool”。Catalog 的
`service_capabilities_all_filtered` 则继续解释每项 Capability 为什么被过滤，两条日志通过
`request_id` 和 `service_id` 对照。

### 3.2 模型已经返回

每轮模型返回 `AIMessage` 后，先计算并记录选择结果，再进入既有协议校验：

| `selection_result` | 含义 |
| --- | --- |
| `single_tool_selected` | 恰好选择一个当前候选 Tool |
| `no_tool_selected` | 只返回普通文本，没有 Tool Call |
| `multiple_tools_selected` | 一次返回多个 Tool Call |
| `unknown_tool_selected` | 恰好一个 Tool Call，但名称不在当前候选集合 |
| `invalid_tool_calls` | Provider/LangChain 已将 Tool Call 判为损坏 |

日志在 Pydantic 校验、TargetPolicy、Capability Runtime 和 Handler 之前写入。因此
`single_tool_selected` 只说明模型完成了一次单选，不代表参数合法，更不代表执行成功。

## 4. 字段设计

统一事件包含：

- `service_agent`：Agent 类型、service ID/版本、配置模型、运行时模型类型、Prompt 版本；
- `request_id`、`round`、`model_invoked` 和 `selection_result`；
- `selected_tool`：恰好一个 Tool Call 时的完整原始结构，否则为 `null`；
- `selected_tools`：模型返回的全部正常 Tool Call；
- `invalid_tool_calls`：损坏 Tool Call 的完整诊断；
- `candidate_tool_names` 和 `candidate_tools`：模型实际看到的全部候选，其中保留完整
  description 和 parameters，并标明 `capability` 或 `service_control`；
- `service_request`：完整可信请求；
- `routing_state`：焦点以及实例、Run、待处理 Interaction 的身份和状态摘要；
- `repair_state`：修正计数、连续同错次数、本轮之前累计 Tool Call 数；
- `round_usage`：本轮模型用量；
- `model_messages` 和 `model_response`：模型真正看到和返回的完整内容。

日志正文继续由 `json_log()` 生成单行 JSON。它会包含用户业务数据，部署方必须限制日志读取
权限、保存时长和外发范围；不能为了缩短日志而删除定位 Tool 选择错误所需的 Schema、消息或
原始 Tool Call。

## 5. 实施步骤

| 步骤 | 内容 | 状态 | 完成记录 |
| --- | --- | --- | --- |
| 1 | 定位模型调用、零候选分支和所有 Tool 协议分支的公共边界 | 已完成 | 确认零候选发生在模型调用前，其它选择结果统一发生在每轮 `AIMessage` 返回后 |
| 2 | 定义统一事件和字段 | 已完成 | 使用 `service_agent_tool_selection`，覆盖六类选择结果和完整候选 Tool |
| 3 | 实现零候选与模型响应后的日志 | 已完成 | 日志位于业务执行前，不改变既有修正、TargetPolicy 或 Handler 语义 |
| 4 | 更新开发规范 | 已完成 | 开发指南升级到 1.7，新增 13.7 节和评审项 |
| 5 | 静态检查修改 | 已完成 | `git diff --check` 通过；确认统一事件存在于零候选和每轮模型响应两个边界；未修改或运行测试 |

## 6. 中断后的接手顺序

1. 阅读 `services/agent.py` 中 `ServiceAgent.run()` 的开头零候选分支；
2. 阅读 `tools` 和 `candidate_tools` 的构造位置，确认候选与实际绑定 Schema 一致；
3. 阅读模型循环中 `service_agent_tool_selection` 日志；
4. 核对日志发生在 `invalid_tool_calls`、Tool 数量判断和参数解析之前；
5. 检查 `git diff --check`，不要运行测试；
6. 更新第 5 节和本文最终结论。

## 7. 当前结论

统一日志代码、长期开发规范和静态检查均已完成。该修改只增加观测信息，不会改变候选 Tool、
模型 Prompt、Tool 参数、修正预算或执行状态。按照用户要求，没有添加或修改测试代码，也没有
运行测试；当前工作树中原有测试文件的修改不属于本次工作。
