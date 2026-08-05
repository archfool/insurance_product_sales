# Workflow ToolMessage 回放修复进度及工作交接

## 一、工作目的

本次工作要修复 `business_platform.workflows` 在回放 `WorkflowAgent` 历史消息时生成
非法 Tool Calling 消息序列的问题。

当前 `WorkflowAgentMessage` 会持久化 user 请求和带原生 `tool_calls` 的 assistant
响应，`WorkflowAgent._history_messages()` 会将它们恢复为 `HumanMessage` 和
`AIMessage`。但是，恢复后的每个 `AIMessage(tool_calls=...)` 后面没有与
`tool_call_id` 对应的 `ToolMessage`。DeepSeek/OpenAI 兼容接口要求每个 assistant
Tool Call 后必须紧跟完整的 Tool 结果消息，因此后续 Workflow 节点再次调用模型时会
收到 HTTP 400：

```text
An assistant message with 'tool_calls' must be followed by tool messages
responding to each 'tool_call_id'.
```

修复后的目标是：

1. `WorkflowAgent._history_messages()` 回放每条 assistant 历史时，先恢复原生
   `AIMessage`，再为其中每个 Tool Call 合成匹配的 `ToolMessage`。
2. 合成的 `ToolMessage.tool_call_id` 必须与前一条
   `AIMessage.tool_calls[*]["id"]` 完全一致，使发送给 Provider 的消息序列合法。
3. 普通 Skill、Router 和 Subworkflow 共用同一回放逻辑，不分别复制修复代码。
4. 不扩展 `WorkflowAgentMessage` 的持久化角色，不把合成的 `ToolMessage` 写入
   `TaskInstance.agent_messages`。
5. 不实现前后版本兼容逻辑；代码只处理当前消息契约。

如果没有这项修复，任何成功持久化过原生 Tool Call 的 Workflow 在执行后续 LLM
节点时，都可能因为缺少对应的 Tool 结果消息而被 Provider 拒绝。该问题会让本来已经
成功完成的上游节点阻断整个 DAG。

## 二、用户约束

1. 使用“回放历史时合成 `ToolMessage`”方案。
2. 不新增或修改任何测试代码。
3. 不运行任何测试。
4. 不增加代码的前后版本兼容分支、迁移器或旧消息转换器。
5. 新增和修改的关键逻辑必须包含详细中文注释；注释提到类、方法、属性等代码实体时，
   保留原本的英文标识。
6. 当前工作必须拆成步骤记录在本文档中；每完成一个步骤，立即更新状态、已完成内容和
   剩余工作。
7. 用户没有指定的设计选择必须先确认，再开始写运行代码。
8. 仓库当前存在大量未提交改动；本次只对明确范围做增量补丁，不覆盖或整理无关改动。

## 三、当前设计边界

用户已经明确确认：

- 修复位置采用消息历史回放层，而不是修改教程 DAG。
- `ToolMessage` 在调用模型前动态合成，不写入持久化消息。
- 不做旧数据兼容。
- 不修改、不新增、也不运行测试。

用户已经确认以下实现细节：

1. 合成的 `ToolMessage.content` 固定为 `{"status":"accepted"}`。这里使用
   `accepted` 而不是 `completed`，因为持久化 Tool Call 表示 Workflow 已接受模型的
   结构化决定；`REQUEST_INPUT`、`SKIP`、Router 建议和 Subworkflow handoff 并不都
   等价于普通 Skill Handler 已完成。
2. 当前 Tool Call 缺少非空 `id` 时立即抛出 `WorkflowAgentProtocolError`，不生成
   替代 ID。替代 ID 无法与 Provider 原始调用建立可信对应关系。
3. `max_history_messages` 继续限制持久化的 `WorkflowAgentMessage` 数量；回放时动态
   合成的 `ToolMessage` 不额外占用这个限制。这样保留现有配置语义，同时保证每个被
   选入历史窗口的 assistant Tool Call 都有完整响应。

## 四、实施步骤与状态

### 步骤 1：检查工作区、定位根因并建立交接文档

状态：**已完成**

要做：

- 检查仓库和目标文件的现有未提交改动。
- 核对 `WorkflowAgentMessage`、`WorkflowAgent._history_messages()` 和 Provider
  消息构造路径。
- 创建本进度及交接文档。

已经做：

- 已确认工作树中存在大量用户已有改动，且 `agent.py`、`models.py`、
  `workflows/README.md`、`backend/AGENTS.md` 均与现有工作重叠。
- 已确认根因位于 `WorkflowAgent._history_messages()`：该方法只恢复
  `HumanMessage`/`AIMessage`，没有在 `AIMessage.tool_calls` 后补充
  `ToolMessage`。
- 已确认普通 Skill、Router 和 Subworkflow 都通过同一 `_history_messages()` 读取
  `TaskInstance.agent_messages`，因此修复该方法可以覆盖三条路径。
- 已创建本文档。

还要做：

- 等待步骤 2 的设计细节确认。

### 步骤 2：确认未指定的实现细节

状态：**已完成**

要做：

- 确认合成 `ToolMessage.content` 的固定、确定性内容。
- 确认缺失 Tool Call `id` 的失败策略。
- 确认 `max_history_messages` 的计数语义。

已经做：

- 已完成代码现状分析，并在“当前设计边界”中列出需要确认的三个选择。
- 用户已确认固定 `ToolMessage.content`、缺失 Tool Call ID 时严格失败，以及
  `max_history_messages` 继续按持久化消息计数。
- 确认结果已写入“当前设计边界”。

还要做：

- 无。

### 步骤 3：实现 `ToolMessage` 历史回放

状态：**已完成**

要做：

- 在 `agent.py` 引入 `ToolMessage`。
- 将 `_history_messages()` 从简单列表推导式改为显式、有序的消息展开逻辑。
- 每恢复一条 assistant `AIMessage`，立即为其 Tool Call 合成对应
  `ToolMessage`。
- 对 Tool Call ID 执行用户确认的处理策略。
- 添加详细中文模块/方法/分支注释，说明这层回放修复与持久化消息、Provider 协议及
  普通 Skill、Router、Subworkflow 的协作关系。

已经做：

- `agent.py` 已引入 LangChain `ToolMessage`，并定义固定的
  `_WORKFLOW_TOOL_ACCEPTED_CONTENT = '{"status":"accepted"}'`。
- `WorkflowAgent._history_messages()` 已从简单列表推导式改为显式顺序展开：
  user 记录恢复为 `HumanMessage`；assistant 记录恢复为 `AIMessage` 后，立即按原始
  Tool Call ID 合成 `ToolMessage`。
- 合成的 `ToolMessage.name` 沿用原始 Tool 名，`tool_call_id` 沿用原始非空 `id`，
  `content` 使用用户确认的固定确认结果。
- `_history_messages()` 已增加防御式 ID 复核；即使自定义 Repository 或绕过
  Pydantic 的对象进入该方法，也不会生成无法追溯的替代 ID。
- `WorkflowAgentMessage.validate_native_tool_calls()` 已在持久化消息边界要求
  assistant Tool Call 包含非空 `id`。这不是兼容分支；不符合当前契约的消息会直接
  失败。
- 已增加详细中文注释，说明持久化审计消息、动态 `ToolMessage`、步骤输出和
  Provider 协议之间的分工，以及普通 Skill、Router、Subworkflow 共用该逻辑的原因。
- 已人工检查修改后的源码片段，确认每个进入回放窗口的 assistant Tool Call 都按照
  `AIMessage -> ToolMessage` 顺序展开。

还要做：

- 无。

### 步骤 4：同步架构文档

状态：**已完成**

要做：

- 更新 `business/src/business_platform/workflows/README.md`，说明持久化历史与发送给
  Provider 的完整 Tool Calling 消息序列之间的区别。
- 更新 `backend/AGENTS.md` 中 business workflow 的消息历史说明。
- 不改与本次内部协议修复无关的用户使用文档。

已经做：

- `workflows/README.md` 已说明持久化 assistant 历史只保存带非空 ID 的原生
  `tool_calls`，回放层会立即合成固定 `accepted` 结果的 `ToolMessage`。
- `workflows/README.md` 已明确合成消息不会写回 `agent_messages`、不会复制 Handler
  输出，真实下游业务数据仍来自 `dependency_outputs`。
- `backend/AGENTS.md` 的 business workflow 架构说明已同步相同协议，方便后续开发者
  理解 Provider 消息完整性与持久化审计边界。
- 本次是内部协议修复，没有修改与用户操作方式无关的根级使用说明。

还要做：

- 无。

### 步骤 5：静态审查与交接

状态：**已完成**

要做：

- 只检查目标文件差异和 `git diff --check`；这不是测试执行。
- 人工审查展开后的顺序是否始终为
  `HumanMessage -> AIMessage(tool_calls) -> ToolMessage`。
- 确认没有新增或修改测试代码，也没有运行测试。
- 更新本文档的最终状态、已完成事项、剩余风险和接手说明。

已经做：

- 已对本次五个目标文件执行 `git diff --check`，检查通过，没有空白错误。
- 已使用源码检索核对 `ToolMessage` import、固定 `accepted` 内容、严格 ID 校验、
  回放构造和两处架构文档说明均存在。
- 已人工确认 `_history_messages()` 的顺序：持久化 user 记录恢复为
  `HumanMessage`；持久化 assistant 记录恢复为 `AIMessage(tool_calls)` 后立即追加
  匹配的 `ToolMessage`，然后才处理下一条持久化消息。
- 本次没有新增或修改任何测试代码，也没有运行单元测试、集成测试、端到端测试、
  编译测试或测试脚本。
- 已确认 `workflow.py`、持久化 Schema、Repository 和数据库迁移均未改动。

还要做：

- 无。受用户“不做测试”约束，尚未通过真实 DeepSeek 请求验证 Provider 往返；需要
  后续运行环境按正常教学流程重新执行任务来确认 HTTP 400 不再出现。

## 五、当前工作范围

预计修改：

- `business/src/business_platform/workflows/agent.py`
- `business/src/business_platform/workflows/models.py`
- `business/src/business_platform/workflows/README.md`
- `backend/AGENTS.md`
- 本文档

明确不修改：

- `business/src/business_platform/verticals/tutorial/workflow.py`
- 所有测试文件
- 持久化 Schema、Repository 和数据库迁移

## 六、当前交接说明

全部五个步骤均已完成，没有剩余代码或文档工作。工作树在本任务开始前已有大量未提交
改动，本次没有整理或覆盖它们。

后续接手者如果进行运行验证，应使用一个至少包含两个连续 LLM 节点的 Workflow，观察
第二个节点提交给 Provider 的历史是否包含：

```text
HumanMessage
AIMessage(tool_calls=[id=call_xxx])
ToolMessage(tool_call_id=call_xxx, content={"status":"accepted"})
HumanMessage
```

如果仍收到同类 HTTP 400，应优先检查 Provider 适配器是否在序列化
`ToolMessage.tool_call_id` 时丢失字段，而不是在持久化层加入兼容消息或替代 ID。

## 七、追加任务：扩充 `_log_model_response()` 诊断字段

### 追加任务目的

用户要求核对并补充 `WorkflowAgent._log_model_response()` 的以下日志字段：

1. `WorkflowStep.id` 和 `WorkflowStep.skill`。
2. 传入该方法的 `bound_model.kwargs["tools"][*]["function"]["name"]`。
3. `AIMessage.content_blocks[*]["type"]`。
4. content block 的 `type == "text"` 时打印 `text`。
5. content block 的 `type == "tool_call"` 时打印 `name` 和
   `args["reason"]`。

这些字段用于区分“当前 DAG 节点声明的 Skill”“实际绑定给 Provider 的 Tool”以及
“Provider 返回的标准化 content block”。如果没有这些字段，日志只能看到调用方传入的
`tool_choice` 和规范化 `response.tool_calls`，无法确认 `RunnableBinding.kwargs`
中的实际 Tool schema，也无法直接排查 `AIMessage.content_blocks` 的转换结果。

本次继续沿用 `_LOG_TEXT_PREFIX_LIMIT`、`_LOG_COLLECTION_LIMIT` 和
`_text_log_summary()`：`text` 与 `args.reason` 会以包含类型、原始长度、有限前缀和
截断标志的结构打印，不把任意长度正文完整写入日志。该做法保留用户要求的字段，同时
遵守本模块既有的日志体积与敏感数据边界。

### 步骤 6：核对现有日志覆盖范围

状态：**已完成**

要做：

- 阅读 `_log_model_response()`、`_content_log_summary()` 和 LangChain bound model
  的本地使用方式。
- 逐项判断用户要求的字段是否已经打印。

已经做：

- 已确认 `step_id` 当前已打印。
- 已确认 `step.skill` 当前没有打印。
- 已确认 `tool_choice` 不能替代对
  `bound_model.kwargs["tools"][*]["function"]["name"]` 的实际读取；后者当前没有
  打印。
- 已确认当前只调用 `_content_log_summary(response.content)`，没有显式读取
  `response.content_blocks`。
- 已确认 `_content_log_summary()` 对 text block 已提供受限 `text` 摘要，但对
  tool-call block 只记录参数类型和键名，没有记录 `args.reason`。

还要做：

- 无。

### 步骤 7：实现新增日志字段

状态：**已完成**

要做：

- 在主日志中增加 `step_skill`。
- 增加辅助函数，从 `bound_model.kwargs["tools"]` 安全提取每个
  `function.name`，并把结果写入主日志。
- 显式读取并摘要 `response.content_blocks`。
- 对 text block 写入 `text` 摘要；对 tool-call block 写入 `name` 和
  `args.reason` 摘要。
- 添加详细中文注释，说明声明 Skill、实际 bound Tool 和 Provider 标准化 block 的
  区别及协作关系。

已经做：

- `_log_model_response()` 的主日志已在既有 `step_id` 后增加 `step_skill`，值直接读取
  `WorkflowStep.skill`。
- 主日志已增加 `bound_tool_function_names`，通过新增的
  `_bound_tool_function_names_log_summary()` 直接读取传入 `model`（即调用点的
  `bound_model`）的 `kwargs["tools"][*]["function"]["name"]`。
- `_bound_tool_function_names_log_summary()` 只记录实际 Tool 数量、有限名称列表和
  省略数量，不复制完整 parameters schema；非标准 `kwargs`/`tools` 形状会打印类型
  摘要而不是使日志抛错。
- 主日志已增加 `content_blocks`，通过
  `_response_content_blocks_log_summary()` 显式访问 `AIMessage.content_blocks`。
- `_content_log_summary()` 已扩展为：text block 打印 `type` 和受限 `text`；tool-call
  block 打印 `type`、`name`、参数键/类型和受限 `args.reason`。
- `content_blocks` 属性标准化异常会转为有限错误摘要，诊断代码不会覆盖真实模型响应
  或改变 Workflow 状态。
- 已增加详细中文注释，说明 `step.skill`、实际 bound Tool schema、
  `response.content`、`response.content_blocks` 和下游协议校验之间的区别。
- 已人工核对主日志共有 26 个 `%s` 占位符，传入参数的数量和顺序与字段一致。

还要做：

- 无。

### 步骤 8：同步日志架构文档

状态：**已完成**

要做：

- 更新 `workflows/README.md` 的日志字段说明。
- 更新 `backend/AGENTS.md` 的 business workflow 日志摘要说明。

已经做：

- `workflows/README.md` 已补充 `step.skill`、实际 `bound_model.kwargs` Tool function
  名称和 `AIMessage.content_blocks` 的日志字段说明。
- `workflows/README.md` 已明确 text block 的 `text` 及 tool-call block 的 `name`、
  `args.reason` 都按受限摘要记录，不打印完整 arguments。
- `backend/AGENTS.md` 的 business workflow 日志架构说明已同步相同边界。

还要做：

- 无。

### 步骤 9：静态差异检查与最终交接

状态：**已完成**

要做：

- 人工审查日志格式化占位符和参数数量、顺序。
- 对目标文件执行 `git diff --check`。
- 确认没有修改或运行测试。
- 更新本文档最终状态与剩余验证风险。

已经做：

- 已人工核对 `_log_model_response()` 的日志字段、26 个格式化占位符及参数顺序。
- 已对 `agent.py`、`workflows/README.md`、`backend/AGENTS.md` 和本文档执行
  `git diff --check`，检查通过，没有空白错误。
- 已使用源码检索确认 `step_skill`、`bound_tool_function_names`、`content_blocks`、
  text block 的 `text` 和 tool-call block 的 `reason` 均已接入主日志路径。
- 没有新增或修改测试代码，也没有运行任何测试、测试脚本或编译测试。

还要做：

- 无。受用户“不做测试”约束，尚未用真实模型响应观察新增日志行；后续可在正常教学
  Workflow 运行时确认 Provider 的实际 `content_blocks` 形状与日志摘要。

### 追加任务当前交接

追加任务步骤 6 至步骤 9 已全部完成，没有剩余代码或文档工作。后续接手者只需在正常
运行环境观察日志；不应改为记录未限制长度的完整正文或完整 Tool arguments。
