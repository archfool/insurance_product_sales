# WorkflowAgent 独立超时、协议首因保留与上下文压缩工作进度及交接

## 一、工作目的

本次工作针对保险方案推荐任务在 `allocate-coverage` 节点暴露出的两类问题：

1. `AgentStepExecutor` 当前用一个 `SkillDefinition.timeout_seconds` 同时包围
   `WorkflowAgent.prepare_step()`、最多三次 Tool 协议生成/修复和实际 Python Handler。
   前两次慢速且非法的 Tool JSON 已经耗尽大部分 60 秒后，第三次修复会被外层时限取消，
   最终只留下 `SkillExecutionTimeoutError`，掩盖真正的
   `WorkflowAgentProtocolError`。
2. `WorkflowAgent._request_payload()` 把已经存在于原生 Tool 定义中的完整
   `input_json_schema` 再复制进用户 payload；`WorkflowAgent._history_messages()` 又把
   旧请求中的 schema、`input_data`、`dependency_outputs` 以及旧 Tool arguments 原样
   回放。对于要求生成八维保额表的长结构化节点，这会重复发送大量已经被当前可信快照
   取代的数据，增加模型延迟和 JSON 格式不稳定概率。

完成后应达到以下目标：

- 模型准备/协议修复与 Handler 使用两个互不占用的超时预算；
- 模型准备超时时保留最近一次 `WorkflowAgentProtocolError`，并让日志、持久化任务错误
  和最终用户展示能够说明 Tool JSON 首因；
- 当前故障场景展示“Tool JSON 连续无效，第三次修复因总时限取消”，不再误报成普通
  Handler 计算超时；
- 当前请求不再重复发送 Tool schema，历史消息只提供必要的紧凑语义，当前
  `input_data`、`dependency_outputs` 和 `revision_feedback` 继续作为唯一最新业务快照；
- 保险 `allocate-coverage` 的临时模型准备预算按用户要求提高到 300 秒，但文档明确说明
  这只是可靠性缓解，不是长 JSON 结构设计的最终优化。

## 二、用户约束

- 不新增或修改任何测试代码。
- 不运行单元测试、集成测试、端到端测试或其它测试命令。
- 不增加旧字段、旧超时语义或旧消息回放格式的前后版本兼容分支。
- 新增和修改的关键模块、类、方法及非直观分支使用详细中文注释；注释中的代码实体保留
  原始英文名称。
- 本文档必须持续记录目的、要做什么、已经做了什么和还要做什么；每完成一个步骤立即
  更新，以便任务中断后由新手开发者接手。
- 对用户没有明确指定、且会改变公共模型、持久化错误或模型上下文语义的设计选择，必须
  先取得用户确认再写业务代码。

## 三、故障证据和当前代码边界

原始运行中：

1. 第一次 Tool arguments 长 8,925 字符，`JSONDecodeError` 为
   `Extra data`，位置 8,924。
2. 第二次 Tool arguments 长 11,558 字符，`JSONDecodeError` 为
   `Extra data`，位置 11,416。
3. `WorkflowAgentDefinition.max_protocol_attempts=3`，所以第二次拒绝后确实启动了第三
   次调用。
4. 第三次调用尚未完成时，`AgentStepExecutor` 的 60 秒外层
   `asyncio.timeout()` 到期，将异常统一改写成 `SkillExecutionTimeoutError`。
5. `_allocation_handler()` 尚未运行，因此这不是客户收入、保费预算或保额公式的业务
   校验错误。

当前重要实现位置：

- `workflows/agent.py::WorkflowAgent.prepare_step()`：Tool 协议循环和
  `last_protocol_error` 的自然归属位置。
- `workflows/agent.py::WorkflowAgent.execute_step_with_llm()`：目前把模型准备和
  Handler 串在一个方法内。
- `workflows/execution.py::AgentStepExecutor.execute()`：目前用一个超时包住上述完整
  方法；直接节点也复用同一时限。
- `workflows/models.py::SkillDefinition`：目前只有 `timeout_seconds`，字段注释称其为
  Handler 时限，但运行实现把模型时间也计算进去。
- `workflows/agent.py::_request_payload()`：当前重复放入
  `active_step.input_json_schema`。
- `workflows/agent.py::_history_messages()`：当前原样恢复持久化的请求正文和完整 Tool
  arguments，并合成最小 `ToolMessage` 闭合 Provider 协议。
- `models.py::RevisionFeedback`：已经携带 `previous_output`、`source_output` 和最新修改
  指令，因此历史 Tool arguments 不是 revise 获取上一版候选的唯一来源。

## 四、已经确认的设计

用户已于 2026-07-30 明确回复“同意四项”。后续实现必须采用以下方案；如果实现中出现
这些方案没有覆盖的新选择，仍须先向用户确认。

### 设计 A：两个超时字段的归属和数值

建议采用：

- 删除 `SkillDefinition.timeout_seconds`；
- 新增 `SkillDefinition.agent_timeout_seconds`，表示一次
  `WorkflowAgent.prepare_step()` 连同全部协议修复的总预算，默认 60 秒；
- 新增 `SkillDefinition.handler_timeout_seconds`，只包围实际
  `SkillRegistry.invoke()`，默认 60 秒；
- `StepAgentMode.DISABLED` 没有模型准备阶段，只使用
  `handler_timeout_seconds`；
- `insurance-plan-allocate-coverage@1` 显式设置
  `agent_timeout_seconds=300`，Handler 仍为默认 60 秒，所以最坏总耗时可能达到 360 秒。

确认结果：300 秒是 `allocate-coverage` 的模型准备/协议修复总预算；Handler 另有独立
60 秒预算，因此该节点最坏总耗时可以达到 360 秒。两个预算不得互相借用。

### 设计 B：`last_protocol_error` 的保留载体

建议新增 `WorkflowAgentPreparationTimeoutError`：

- 属性 `last_protocol_error: WorkflowAgentProtocolError | None` 保存最近一次完整的脱敏
  协议异常；
- 属性保存当前 `protocol_attempt` 和最大次数；
- 通过 `raise ... from last_protocol_error` 保留 Python 异常链；
- `WorkflowEngine` 持久化的 `StepExecution.error` 和 `TaskInstance.error` 写入面向用户的
  超时说明及脱敏后的 `last_protocol_error` 摘要；
- `_log_step_failure()` 增加结构化 `last_protocol_error` 字段，不记录 malformed
  arguments 正文。

确认结果：采用上述 `WorkflowAgentPreparationTimeoutError` 方案，并将脱敏的
`last_protocol_error` 摘要附加进持久化错误字符串，使进程结束后仍可排查；不修改
数据库表结构。

### 设计 C：历史消息压缩边界

建议保持 `TaskInstance.agent_messages` 的持久化审计内容不变，只在发给模型时投影：

- 历史 `HumanMessage` 仅保留步骤 ID、Skill、版本、是否允许跳过、当时是否有
  revision feedback 及其文字指令；删除 schema、旧 `input_data` 和旧
  `dependency_outputs`；
- 历史 `AIMessage.tool_calls[*].args` 仅保留 `action` 和简短 `reason`，删除已经由当前
  `dependency_outputs` 或 `revision_feedback.previous_output` 取代的完整业务
  `arguments` 与旧 `input_requests`；
- Tool Call 的 ID、名称以及配对的最小 `ToolMessage` 保留，继续满足 OpenAI 兼容消息
  协议；
- 当前 `_request_payload()` 继续携带最新 `input_data`、`dependency_outputs` 和完整
  `revision_feedback`，但删除重复的 `input_json_schema`。

确认结果：采用上述只读投影；持久化审计消息保持完整，历史 Tool arguments 发给模型时
只保留 `action/reason`，不完全删除历史消息。

### 设计 D：精确错误文案的触发条件

建议只在以下条件全部满足时使用指定文案：

- 超时发生在 `WorkflowAgent.prepare_step()`；
- 此前至少一次拒绝均来自 `AIMessage.invalid_tool_calls` 的 JSON 解码错误；
- 当前正在执行最后一次允许的协议尝试，默认即第 3 次。

确认结果：采用上述严格触发条件。展示文案以“Tool JSON 连续无效，第三次修复因总时限
取消”开头，并附带脱敏 `last_protocol_error` 摘要。首次模型调用直接超时、Pydantic
业务参数持续不合法或 Handler 超时继续使用各自准确的错误类型和文案。

## 五、实施步骤与状态

### 步骤 1：恢复现场并建立交接文档

状态：**已完成**

已经做：

- 检查了目标目录和当前工作树，没有发现本任务此前留下的专用交接文档。
- 确认仓库存在大量用户已有的已暂存和未暂存改动；本任务不得覆盖、回退或整理这些
  改动。
- 重新定位了模型协议循环、统一超时、请求 payload、历史回放和保险
  `allocate-coverage` Skill 定义。
- 创建本文档，并记录故障证据、用户约束、拟议步骤和待确认设计。

还要做：

- 等待用户确认“第四节”的设计 A～D。

### 步骤 2：确认公共模型和上下文投影设计

状态：**已完成**

要做：

- 确认 300 秒的预算归属。
- 确认 `last_protocol_error` 的持久化方式。
- 确认历史 Tool arguments 的模型侧投影边界。
- 确认精确错误文案只用于 JSON 协议错误耗尽准备预算的场景。

已经做：

- 给出推荐方案和每项方案的状态、审计及运行时影响。
- 用户已于 2026-07-30 回复“同意四项”，确认第四节设计 A～D。
- 已把确认后的 300 秒预算语义、异常载体、历史投影边界和错误文案触发条件固化到本文档。

还要做：

- 无。

### 步骤 3：实现独立的模型准备与 Handler 超时

状态：**已完成**

计划：

- 修改 `SkillDefinition` 的超时字段，不保留旧字段兼容逻辑。
- 重构 `WorkflowAgent` 与 `AgentStepExecutor` 的调用边界，使模型准备和 Handler 分别
  进入自己的 `asyncio.timeout()`。
- 直接节点只应用 Handler 预算。
- 给保险 `allocate-coverage` 设置经用户确认的 300 秒预算。
- 添加详细中文注释，解释两个预算的职责、配合方式和缺失任一预算的后果。

已经做：

- `SkillDefinition` 已删除旧 `timeout_seconds`，新增默认 60 秒的
  `agent_timeout_seconds` 和 `handler_timeout_seconds`，没有增加旧字段兼容分支。
- `insurance-plan-allocate-coverage@1` 已显式设置
  `agent_timeout_seconds=300.0`；Handler 保持独立默认 60 秒，最坏总耗时为 360 秒。
- `WorkflowAgent.execute_step_with_llm()` 已拆为 `prepare_step()` 与
  `execute_prepared_step()`。前者只负责模型准备和协议决定，后者只复核决定并进入固定
  Handler。
- `AgentStepExecutor` 已先调用带模型总预算的 `prepare_step()`；只有 `EXECUTE` 决定
  才以 `handler_timeout_seconds` 包围 `execute_prepared_step()`。`REQUEST_INPUT` 和
  `SKIP` 不虚构 Handler timeout，`DISABLED` 节点只使用 Handler 预算。
- `SkillExecutionTimeoutError` 的语义已收窄为实际 Handler 阶段超时；Provider 或
  Handler 自己抛出的 `TimeoutError` 只有在本地 `asyncio.Timeout.expired()` 为 True
  时才被转换。
- `WorkflowEngine` 的失联恢复窗口已按节点模式计算：REQUIRED 使用两个顺序预算之和，
  DISABLED 只使用 Handler 预算，避免 300 秒合法模型调用被旧 60 秒窗口提前失败化。
- 公开导出已增加 `WorkflowAgentPreparationTimeoutError`，`workflows/__init__.py` 的
  模块职责说明已改为两个独立预算。

还要做：

- 无。

### 步骤 4：保留 `last_protocol_error` 并准确分类超时

状态：**已完成**

计划：

- 新增经用户确认的类型化准备超时异常。
- 在协议循环中跟踪最近一次脱敏 `WorkflowAgentProtocolError`、当前尝试和 JSON 解码
  错误类别。
- 让日志和持久化任务错误保留首因，并在指定场景展示准确中文文案。
- 保持 fail-closed：不得自动裁剪或修复 Provider 返回的 malformed JSON，也不得将可
  解析前缀提升为可信 Tool Call。

已经做：

- `errors.py` 已新增 `WorkflowAgentPreparationTimeoutError`，保存
  `last_protocol_error`、当前/最大协议尝试、模型总预算和连续 Tool JSON 错误次数。
- `agent.py` 已新增 `_ProtocolPreparationState`，在每次 `ainvoke()` 前冻结当前尝试，
  并在协议拒绝后保存最近一次 `WorkflowAgentProtocolError`。
- `_invalid_tool_calls_are_json_decode_errors()` 只读复用现有 JSON 诊断，要求本轮所有
  invalid Tool Call 都能复现 `JSONDecodeError`；它不解析执行合法前缀。
- 默认三次尝试中，前两次连续 Tool JSON 无效且第三次等待被总预算取消时，异常消息以
  “Tool JSON 连续无效，第三次修复因总时限取消”开头，并附加已经脱敏的
  `last_protocol_error`。
- 其它模型准备超时使用通用文案；非 JSON 协议错误写入持久化消息时只保留错误类型和
  长度，完整异常仅存在于进程内属性和 `__cause__`。
- `WorkflowEngine._log_step_failure()` 已记录协议尝试、最大尝试、连续 JSON 错误数、
  `last_protocol_error` 类型和长度；任务原有错误字符串持久化路径会保留准确文案和
  脱敏摘要。

还要做：

- 无。

### 步骤 5：移除重复 schema 并压缩历史模型上下文

状态：**已完成**

计划：

- 从 `_request_payload()` 删除 `active_step.input_json_schema`。
- 实现经用户确认的历史 `HumanMessage` 和 `AIMessage.tool_calls` 只读投影。
- 保留原始持久化审计消息，压缩只发生在模型请求边界。
- 保持 Tool Call ID 与 `ToolMessage` 一一配对，避免重新引入 OpenAI 兼容接口的悬空
  Tool Call 400 错误。

已经做：

- 普通 Skill `_request_payload()` 已删除 `active_step.input_json_schema`；Schema 只保留
  在当前唯一 Tool parameters 中，Pydantic 服务端校验路径不变。
- Subworkflow 请求中重复的 child `input_json_schema` 也已删除；child Schema 只嵌入
  控制 Tool 的 `input_data`，请求 payload 仅标识固定 child 名称和版本。
- `_history_messages()` 已改为只读投影，不修改
  `TaskInstance.agent_messages` 中的完整审计记录。
- 历史 `HumanMessage` 现在只包含步骤 ID、Skill、版本、是否允许跳过、步骤 attempt 和
  revision 来源/目标/序号/文字指令；旧 schema、`input_data`、`dependency_outputs`、
  `previous_output` 与 `source_output` 不再回放给模型。
- 历史 `AIMessage.tool_calls` 保留原始 ID、名称和类型，args 只投影
  `action/reason`；配对的最小 `ToolMessage` 继续由相同 ID 合成。
- 历史请求若不再符合当前内部 JSON 协议会明确抛出
  `WorkflowAgentProtocolError`，不会回退发送原始正文；这符合用户“不做前后版本兼容”
  的约束。
- 当前请求仍携带唯一最新 `input_data`、`dependency_outputs` 和完整
  `revision_feedback`，多轮 revise 可从 `previous_output` 取得上一版候选。

还要做：

- 无。

### 步骤 6：同步开发文档

状态：**已完成**

计划：

- 更新 `business/src/business_platform/workflows/README.md`。
- 更新 `business/src/business_platform/workflows/TECHNICAL_GUIDE.md`。
- 更新 `business/src/business_platform/workflows/QUERY_PROCESSING_GUIDE.md`。
- 按仓库规则更新相关 `README.md` 和 `AGENTS.md` 中受本次架构变更影响的说明。

已经做：

- `workflows/README.md` 已说明两个独立预算、新异常类型、第三次修复精确文案、Schema
  单一来源和历史模型投影。
- `workflows/TECHNICAL_GUIDE.md` 已记录 `prepare_step()` /
  `execute_prepared_step()` 分阶段边界、恢复窗口、`last_protocol_error` 和上下文权威源。
- `workflows/QUERY_PROCESSING_GUIDE.md` 的症状表已增加连续 Tool JSON 超时、
  `SkillExecutionTimeoutError` 新语义和 REQUIRED 恢复窗口诊断。
- `business/README.md` 与根 `README.md` 已同步用户可见的准确超时分类和上下文压缩行为。
- 根 `AGENTS.md` 与 `backend/AGENTS.md` 已同步开发约束，明确禁止重新用一个 timeout
  包围模型与 Handler，并更新为 `prepare_step()` / `execute_prepared_step()` 调用链。
- 已检索现行文档，未发现仍引用 `SkillDefinition.timeout_seconds`、
  `execute_step_with_llm()` 或“默认最多尝试两次”的旧说明。历史 work progress 和备份
  文档按审计语义不回改。

还要做：

- 无。

### 步骤 7：人工差异审查和非测试检查

状态：**已完成**

计划：

- 人工阅读所有目标文件的增量差异，重点防止覆盖用户已有改动。
- 只运行 `git diff --check` 等非测试型空白检查。
- 不运行 Python 测试、Ruff 测试替代命令、集成流程或真实模型请求。
- 更新本文档的最终状态、变更文件、未验证风险和后续接手说明。

已经做：

- 逐段复核了 `WorkflowAgent.prepare_step()`、`_invoke_step_protocol()`、
  `_preparation_timeout_error()`、`AgentStepExecutor.execute()`、
  `_execute_handler_with_timeout()`、`WorkflowEngine._log_step_failure()` 和失联恢复窗口。
- 确认模型与 Handler 的本地 `TimeoutError` 转换都以
  `asyncio.Timeout.expired()` 为条件，Provider 或 Handler 主动抛出的同名异常不会被
  错误改写。
- 确认精确中文文案只在 `maximum_protocol_attempts == 3`、当前为第三次尝试、前两次
  连续属于 Tool arguments JSON 解码错误且第三次被模型准备总预算取消时出现；其它模型
  准备超时使用通用文案。
- 确认 `WorkflowAgentPreparationTimeoutError.last_protocol_error`、异常链、Engine
  结构化日志以及现有 `StepExecution.error` / `TaskInstance.error` 持久化路径均可保留
  最近协议失败的诊断信息；malformed Tool arguments 正文不会进入精确场景的摘要。
- 确认 `_request_payload()` 与 Subworkflow 请求不再重复发送已绑定 Tool 的 Schema；
  `_history_messages()` 只创建模型侧投影，不会修改
  `TaskInstance.agent_messages` 的完整审计记录。
- 确认所有现行 Python 调用点都已改用 `prepare_step()`、
  `execute_prepared_step()` 或 `execute_step_directly()`，现行源码中没有继续读取旧
  `SkillDefinition.timeout_seconds` 的路径。
- 对本任务涉及的代码、说明文档和本文档运行了 `git diff --check`，命令成功且没有
  输出，未发现空白错误。
- 按用户要求，没有添加或修改测试代码，也没有运行测试、Python、Ruff、集成流程或
  真实模型请求。

还要做：

- 无。若后续允许验证，建议由接手者另开任务执行现有测试与真实 Provider 回归；该动作
  不属于本次已获授权范围。

## 六、当前交接说明

本次计划的步骤 1～7 均已完成，当前没有待实现代码。最终行为如下：

- 普通 REQUIRED Skill 先使用 `agent_timeout_seconds` 完成模型首次生成和全部协议修复；
  只有合法 `EXECUTE` 决定才开始独立的 `handler_timeout_seconds`。DISABLED Skill 只
  使用 Handler 预算。
- `insurance-plan-allocate-coverage@1` 的模型总预算是 300 秒，Handler 预算仍为默认
  60 秒，因此顺序执行的理论最坏上界为 360 秒。
- 模型准备超时抛 `WorkflowAgentPreparationTimeoutError`，Handler 超时才抛
  `SkillExecutionTimeoutError`。指定故障场景的最终错误以
  “Tool JSON 连续无效，第三次修复因总时限取消”开头。
- 当前唯一 Tool 的 Schema 是模型可见的契约来源；当前请求不再复制同一 Schema，历史
  请求和历史 Tool Call 在发送给模型前使用紧凑投影，持久化审计内容不变。

工作区已有大量与本任务无关或早于本任务的改动，尤其
`workflows/agent.py`、`execution.py`、`models.py`、保险方案推荐目录和多份文档本来就
不是干净状态。后续只能基于当前内容做最小增量补丁，不得使用
`git checkout`、`git reset` 或任何覆盖性恢复操作。

本次直接涉及的文件：

- `business/src/business_platform/workflows/errors.py`
- `business/src/business_platform/workflows/models.py`
- `business/src/business_platform/workflows/agent.py`
- `business/src/business_platform/workflows/execution.py`
- `business/src/business_platform/workflows/engine.py`
- `business/src/business_platform/workflows/__init__.py`
- `business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py`
- `business/src/business_platform/workflows/README.md`
- `business/src/business_platform/workflows/TECHNICAL_GUIDE.md`
- `business/src/business_platform/workflows/QUERY_PROCESSING_GUIDE.md`
- `business/README.md`
- `README.md`
- `AGENTS.md`
- `backend/AGENTS.md`
- `business/docs/work-progress/WORKFLOW_AGENT_TIMEOUT_AND_CONTEXT_COMPACTION_PROGRESS.md`

由于用户明确禁止测试，本次没有做运行时、类型检查器或真实 Provider 验证。剩余风险
主要是只能通过运行环境发现的第三方 Provider 行为和既有测试预期；这不是已知代码
缺陷。接手者若获得新的测试授权，应重点覆盖“两次慢速 invalid Tool JSON 后第三次被
总预算取消”、合法第三次修复成功、Handler 独立超时，以及历史 Tool Call ID 与
`ToolMessage` 配对四条路径，但不要在本次任务中补写或修改测试。
