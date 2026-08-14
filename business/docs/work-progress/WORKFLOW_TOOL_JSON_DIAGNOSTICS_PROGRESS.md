# Workflow Tool JSON 诊断与安全重试改造进度及交接

## 一、工作目的

本次工作修复 `WorkflowAgent` 处理无效原生 Tool Call 时的两个诊断与安全问题，并提高
临时模型格式错误的恢复机会：

1. LangChain 将 Provider 返回的非法 `function.arguments` 放入
   `AIMessage.invalid_tool_calls` 后，现有日志只保留错误字符串前缀。真正有定位价值的
   `JSONDecodeError.msg`、行号、列号和字符位置位于错误尾部，排障人员无法从日志判断
   是未转义引号、非法转义还是未闭合 JSON。
2. `WorkflowAgent._protocol_repair_message()` 当前把 `WorkflowAgentProtocolError`
   的完整字符串作为 `validation_error` 发回模型。对于非法 Tool JSON，该字符串包含
   原始 malformed arguments，既与“不回显失败正文”的设计说明冲突，也可能让模型在
   下一次协议尝试中继续模仿相同错误。
3. `WorkflowAgentDefinition.max_protocol_attempts` 当前默认只允许首次调用加一次修复
   调用。把总尝试次数调整为三次，可以在不重试已经开始的 Handler、也不自动修复模型
   JSON 的前提下，多提供一次重新生成原生 Tool Call 的机会。

完成后，日志应直接给出结构化 JSON 解析位置，模型重试上下文不再包含原始坏参数，
默认协议尝试总数为三次。工作流仍保持 fail-closed：非法 JSON 不会被修复、提升为可信
Tool Call 或交给 Handler 执行。

## 二、用户约束

- 不新增或修改任何测试代码。
- 不运行单元测试、集成测试、端到端测试或其它测试命令。
- 不增加旧行为、旧错误格式或旧默认值的前后版本兼容分支。
- 新增和修改的关键方法、辅助函数及非直观分支使用详细中文注释。
- 注释提及代码实体时保留其原始英文名称，例如 `WorkflowAgent`、
  `AIMessage.invalid_tool_calls`、`JSONDecodeError`。
- 遇到用户未指定的设计选择时，必须先确认再实施。
- 每完成一个步骤立即更新本文档，保证工作中断后可由其他人继续。

## 三、已经确认的设计

> 2026-08-12 后续决定：用户把日志的最高准则改为“尽可能恢复出错现场”。因此下面第 2 条
> 原先“不记录 malformed arguments”的历史决定已经被新决定替换。当前实现以本文第七节为
> 准：完整坏参数进入专用诊断日志，但仍不进入模型修正提示、任务错误或 Handler。

用户已确认以下实现方案：

1. 从 `invalid_tool_call["args"]` 读取 LangChain 保存的原始参数字符串，并使用
   `json.loads(args, strict=False)` 重新解析。该解析只用于取得
   `JSONDecodeError.msg`、`lineno`、`colno` 和 `pos`，与 LangChain 当前解析宽松度
   保持一致；不会修改、修复或执行参数。
2. 无效 Tool Call 日志记录参数类型、参数长度和结构化 JSON 错误字段，不再记录
   malformed arguments 或包含它的错误前缀。
3. 确认属于 JSON 解析失败时，重试提示只传递固定消息
   `Tool arguments JSON 解析失败`，以及 `line`、`column`、`position`；不传递原始
   arguments、LangChain 错误前缀或 `JSONDecodeError.msg`。其它协议错误保持现有
   重试语义。
4. `WorkflowAgentDefinition.max_protocol_attempts` 的全局默认值由 2 改为 3。
5. 同步现行的 `workflows/TECHNICAL_GUIDE.md` 和
   `workflows/QUERY_PROCESSING_GUIDE.md`；已经完成的历史进度文档不回改。
6. 最终只做人工差异审查和 `git diff --check`，不做测试。

## 四、文件范围

计划修改：

- `business/src/business_platform/workflows/agent.py`
- `business/src/business_platform/workflows/models.py`
- `business/src/business_platform/workflows/TECHNICAL_GUIDE.md`
- `business/src/business_platform/workflows/QUERY_PROCESSING_GUIDE.md`
- 本文档

明确不修改：

- 所有测试文件和测试辅助代码
- Workflow 持久化 Schema、Repository 和数据库迁移
- 教程 DAG 与 Skill 定义
- 已经完成的历史工作进度文档

## 五、实施步骤与状态

### 步骤 1：只读盘点工作区并建立交接文档

状态：**已完成**

要做：

- 检查工作树和目标文件的现有未提交改动。
- 查明非法 Tool Call 的日志、协议拒绝、修复消息和默认尝试次数代码路径。
- 建立本工作进度与交接文档。

已经做：

- 已确认仓库存在大量用户已有的暂存和未暂存改动；`agent.py`、`models.py` 和两份
  现行技术文档均在这些改动范围内。本次只基于当前工作树做最小增量编辑，不覆盖或
  整理其它改动。
- 已确认 `WorkflowAgent._log_model_response()` 通过
  `_invalid_tool_call_log_summary()` 记录 `AIMessage.invalid_tool_calls`，但当前只
  截取 LangChain 错误字符串前缀。
- 已确认 `WorkflowAgent._decision_from_response()` 把完整 LangChain 错误写入
  `WorkflowAgentProtocolError`，随后 `WorkflowAgent._protocol_repair_message()`
  又把该字符串放入下一次模型请求。
- 已确认默认协议尝试次数定义在
  `WorkflowAgentDefinition.max_protocol_attempts`。
- 已创建本文档。

还要做：

- 从步骤 2 继续。

### 步骤 2：确认未明确的实现设计

状态：**已完成**

要做：

- 确认 JSON 诊断的提取方式和字段结构。
- 确认重试提示允许携带的内容边界。
- 确认默认尝试次数、文档范围和静态审查方式。

已经做：

- 用户已经确认“第三节”列出的全部设计。

还要做：

- 无。

### 步骤 3：实现结构化 JSON 诊断和安全重试消息

状态：**已完成**

要做：

- 在 `agent.py` 增加只读 JSON 诊断辅助函数。
- 让 `_invalid_tool_call_log_summary()` 记录 `msg`、`line`、`column`、`position`
  及参数类型和长度，不再记录错误前缀。
- 让 `_decision_from_response()` 使用相同的脱敏诊断生成
  `WorkflowAgentProtocolError`，防止完整 malformed arguments 进入异常链。
- 让 `_protocol_repair_message()` 对 JSON 解析失败只发送固定消息与位置。
- 补充详细中文注释，说明诊断、日志、协议重试和 Handler 安全边界如何协作。

已经做：

- `agent.py` 已增加 `_invalid_tool_call_json_diagnostic()`。该函数只读取
  `InvalidToolCall.args`，以 `strict=False` 重新调用 `json.loads()`，并在失败时提取
  `JSONDecodeError.msg`、`line`、`column`、`position`；解析成功值不会返回，也不会
  进入执行路径。
- `_invalid_tool_call_log_summary()` 已改为记录 Tool Call ID、名称、类型、参数类型、
  参数长度和结构化 `json_decode_error`，不再读取或截断
  `InvalidToolCall.error`。
- `WorkflowAgent._log_protocol_rejection()` 已接收本轮原始响应，并独立记录
  `invalid_tool_call_count` 与脱敏后的 `invalid_tool_calls`，因此协议拒绝日志不会只
  依赖错误字符串前缀。
- `WorkflowAgent._decision_from_response()` 已复用同一脱敏摘要构造
  `WorkflowAgentProtocolError`。Engine 最终失败文本和下一次协议修复都不会再通过
  该异常携带 malformed arguments。
- `agent.py` 已增加 `_protocol_repair_error()`：能复现 `JSONDecodeError` 时只返回
  固定消息 `Tool arguments JSON 解析失败` 和 `line`、`column`、`position`；不向模型
  发送原始参数或 `JSONDecodeError.msg`。没有 JSON 解码位置的其它协议错误继续使用
  原有错误字符串。
- `WorkflowAgent._protocol_repair_message()` 已接收本轮
  `invalid_tool_calls` 并使用上述安全错误载荷。
- 已人工阅读修改后的调用链，确认 JSON 重新解析仅发生在诊断辅助函数内，解析结果没有
  任何返回或执行分支。

还要做：

- 无。

### 步骤 4：将默认协议尝试总数调整为三次

状态：**已完成**

要做：

- 修改 `WorkflowAgentDefinition.max_protocol_attempts` 默认值及相邻中文注释。
- 不增加读取旧默认值或按版本分支的兼容逻辑。

已经做：

- `WorkflowAgentDefinition.max_protocol_attempts` 的默认值已从 2 改为 3。
- 相邻中文注释已明确：三次表示首次调用加最多两次受控修复调用，只发生在 Handler
  尚未开始的 Tool 协议窗口，不等同于 Provider 网络重试，也不会重跑已经接触业务代码
  或外部副作用的 Handler。
- 没有增加按 Workflow 版本、任务快照或旧默认值分支的兼容代码。

还要做：

- 无。

### 步骤 5：同步现行技术文档

状态：**已完成**

要做：

- 更新 `TECHNICAL_GUIDE.md` 中默认尝试次数及安全重试说明。
- 更新 `QUERY_PROCESSING_GUIDE.md` 中协议错误处理说明。
- 保留历史进度文档对当时实现状态的记录，不把历史“默认 2”改写成当前状态。

已经做：

- `TECHNICAL_GUIDE.md` 已把 `max_protocol_attempts` 说明更新为默认总尝试三次，并明确
  表示首次失败后最多两次受控修复调用。
- `TECHNICAL_GUIDE.md` 已补充 `AIMessage.invalid_tool_calls` 的只读诊断流程、日志字段、
  重试消息脱敏边界，以及“诊断解析结果不得进入可信 Tool Call”的安全约束。
- `QUERY_PROCESSING_GUIDE.md` 已更新状态表中的失败时机，并增加
  `JSONDecodeError.msg/line/column/position`、参数类型和长度的排障说明。
- `QUERY_PROCESSING_GUIDE.md` 的症状定位表已增加 `invalid_tool_calls` 专项条目，说明
  Provider JSON 无效时应检查哪些结构化字段。
- 没有修改任何历史进度文档。

还要做：

- 无。

### 步骤 6：静态差异审查与最终交接

状态：**已完成**

要做：

- 人工阅读本次目标文件差异。
- 运行仅检查空白错误的 `git diff --check`。
- 确认没有新增或修改测试代码，也没有运行测试。
- 更新本文档的最终状态、剩余风险和后续接手方式。

已经做：

- 已对五个目标文件执行 `git diff --check`，检查通过，没有空白错误。
- 已通过源码检索确认 `agent.py` 不再读取 `InvalidToolCall.error` 作为日志或
  `WorkflowAgentProtocolError` 内容；该实体只在中文注释中用于解释旧风险。
- 已通过源码检索确认 `models.py` 和两份现行技术文档不再声明默认两次或只修复一次。
- 已人工确认 `_protocol_repair_error()` 返回给模型的 JSON 解码错误载荷只包含固定
  `message` 和 `locations[*].line/column/position`，不包含 `msg`、`args` 或错误前缀。
- 已人工确认日志摘要中的 `json_decode_error` 包含
  `msg/line/column/position`，同时仅额外记录参数类型和长度。
- 本次没有新增或修改任何测试文件，也没有运行 Python、Ruff、类型检查、单元测试、
  集成测试、端到端测试或运行时模型请求。

还要做：

- 无。

## 六、当前交接说明

全部六个步骤均已完成，没有剩余代码或文档工作。工作树在本任务开始前已有大量用户
未提交改动，本次只增量修改“第四节”列出的五个文件，没有整理、覆盖或暂存其它改动。

由于用户明确禁止测试，本次尚未通过真实 Provider 响应验证运行结果。后续接手者若获得
运行验证授权，可构造一个包含非法 `function.arguments` 的 `AIMessage.invalid_tool_calls`
或重新执行正常 Workflow，重点观察：

1. `WorkflowAgent LLM response` 和 `WorkflowAgent Tool protocol rejected` 日志中的
   `json_decode_error` 是否直接包含 `msg/line/column/position`。
2. 下一次模型请求的 `validation_error` 是否只包含固定消息和
   `locations[*].line/column/position`。
3. 第三次协议尝试仍失败时，Handler 是否保持未执行并由 Engine 提交 `FAILED`。

如果上述行为异常，应优先检查 `InvalidToolCall.args` 的 Provider 适配器形状和
LangChain 版本，不要添加 JSON 自动修复、Provider 专属 strict 模式、测试改动或旧错误
格式兼容。

## 七、2026-08-12 后续变更：完整记录损坏的原始 JSON

状态：**已完成；源码、现行技术文档和静态检查均已完成，未运行测试**

### 为什么修改原方案

后续真实测试需要比较“LLM 实际生成的 Tool arguments”和“Tool 实际绑定的 Schema”。旧
方案只保存参数长度和错误位置，进程结束后无法还原第几个引号、逗号或括号损坏，也无法判断
根因更接近模型能力、Prompt、Tool description 还是 Schema。用户因此重新确认：日志以尽可能
恢复故障现场为最高准则，允许记录完整业务数据。

### 已经做了什么

- `WorkflowAgent._log_model_response()` 在发现 `AIMessage.invalid_tool_calls` 时，新增
  `WorkflowAgent damaged original Tool JSON` WARNING；
- 专用日志完整记录 `damaged_original_json`、原始 `InvalidToolCall`、LangChain 错误、
  `JSONDecodeError` 位置、送给模型的完整消息、完整 `AIMessage` 和真正绑定的 Tool Schema；
- `ServiceAgent._invalid_tool_call_diagnostic()` 增加直观的 `damaged_original_json` 字段；
  客户档案 ServiceAgent 再出现无效 Tool Call 时，可以直接从该字段复制原始 arguments；
- 普通 INFO 摘要、任务失败字符串和协议修正提示仍不携带完整坏参数。模型下一轮只收到固定
  错误和位置，Handler 仍不会执行损坏输入；
- 已同步 `AGENTS.md`、`workflows/TECHNICAL_GUIDE.md` 和
  `workflows/QUERY_PROCESSING_GUIDE.md`。

### 还要做什么

- 后续获得明确测试请求后，再从 `backend/debug.log` 检查专用日志是否包含完整现场；
- 本轮已对目标 Python 文件执行 Ruff check 和 format check，并通过 `git diff --check`；没有
  执行单元、集成或真实模型测试。
