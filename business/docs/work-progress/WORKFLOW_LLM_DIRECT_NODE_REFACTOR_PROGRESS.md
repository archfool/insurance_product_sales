# Workflow LLM 与直接节点执行改造进度及交接

## 一、工作目标

本次工作要把 `business_platform.workflows` 中“节点是否调用 LLM”从隐含行为改成
版本化 DAG 的显式契约，并统一 LLM 节点的结构化决定协议。完成后应满足：

1. 普通 `SKILL` 节点可以在定义期选择 `StepAgentMode.REQUIRED` 或
   `StepAgentMode.DISABLED`，运行时不再猜测是否需要 LLM。
2. `REQUIRED` 节点必须调用当前步骤唯一绑定的 Tool；业务结果只能通过
   `EXECUTE`、`REQUEST_INPUT` 或显式允许的 `SKIP` 表达。
3. `DISABLED` 节点完全跳过 `bind_tools()` 与 `ainvoke()`，但继续复用 DAG、租约、
   超时、幂等、effect ledger、Handler、交互和持久化状态机。
4. 用户资料不足或与节点目标无关时，节点通过结构化 `InputRequest` 进入
   `WAITING_INPUT`；“无 Tool Call”只表示模型协议失败，不能再隐式表示跳过或补资料。
5. 无 Tool Call、错误 Tool、无效 Tool Call 或不符合 Skill `input_model` 的模型参数，
   在 Handler 执行前进行一次有界协议修复重试；仍失败时写入明确的协议错误。
6. Agent 历史中的 Tool Call 以原生结构持久化和恢复，不再嵌入普通 assistant JSON
   文本，避免模型模仿“文本版 Tool Call”。
7. DeerFlow 教学 Tool 对 `WAITING_INPUT` 返回精简、可直接展示的交互摘要。
8. 日志能够关联任务、步骤、尝试、执行、模型、Tool Call、无效调用和 Provider
   `finish_reason`，同时限制完整文本的日志体积。

## 二、用户约束

- 不新增或修改测试文件、测试函数及其它测试代码；本次也不运行任何测试。
- 最终验证只允许使用不执行测试用例的静态检查，例如 Ruff、`py_compile`、
  `compileall` 和 `git diff --check`。
- 不实现旧持久化任务、旧 `WorkflowAgentMessage` 或旧公开 API 的前后版本兼容。
- 新增或修改的关键模块、类、方法和非直观分支使用详细中文注释。
- 注释提到代码实体时，保留其英文标识，例如 `WorkflowStep`、`StepAgentMode`、
  `WorkflowAgent.prepare_step()`。
- 每完成一个实施步骤，立即更新本文档；任务中断后，接手者应以本文档的“当前状态”
  和“下一步”继续工作。

## 三、已经确认的设计决定

1. 节点模式使用 `StepAgentMode.REQUIRED` / `StepAgentMode.DISABLED`，默认
   `REQUIRED`。
2. 第一阶段只允许 `WorkflowStepKind.SKILL` 使用 `DISABLED`；`ROUTER` 和
   `SUBWORKFLOW` 仍由现有 Agent 路径准备语义决定。
3. LLM 节点使用 `tool_choice=tool_name` 和 `parallel_tool_calls=False`。
4. `allow_skip=True` 不再允许通过零 Tool Call 隐式跳过；Tool schema 会显式提供
   `StepAgentAction.SKIP`。
5. 协议尝试次数由 `WorkflowAgentDefinition.max_protocol_attempts` 声明，默认 2
   （首次调用加一次修复调用）。
6. 普通文本中的 JSON Tool Call 不会被解析或提升为可信 Tool Call。
7. `WorkflowAgentExecution` 重命名为更符合混合执行语义的
   `WorkflowStepExecution`；直接节点的 `decision` 为 `None`，消息为空。
8. 确定性输入收集通过直接 Skill Handler 返回 `SkillExecutionResult.input_requests`
   实现，不为第一阶段增加另一套通用前置条件 DSL。
9. 教程中的 `collect-topic` 和 `measure-analysis-text-length` 改为直接节点；研究、
   写作、审阅等生成节点继续要求 LLM。
10. Provider 的 `strict=True` 不在本次范围内；可信边界继续由服务端 Pydantic 校验。
11. `StepAgentMode.DISABLED` 与 `allow_skip=True` 禁止组合。直接节点没有
    `StepAgentDecision`，不能借用只属于 LLM 决策协议的 `SKIP`；确定性条件分支应使用
    Router 或独立直接节点表达。

## 四、实施步骤与状态

### 步骤 1：盘点工作区并建立交接文档

状态：**已完成**

要做：

- 记录现有未提交改动，确认本次涉及文件与用户已有修改重叠。
- 创建本文档，写明目标、约束、设计决定、步骤、验证和交接方式。

已经做：

- 已确认仓库存在大量已暂存和未暂存的用户工作；本次只对明确范围做增量编辑。
- 已创建本文档。

还要做：

- 无。

### 步骤 2：增加节点 Agent 模式并贯通 Pipeline DSL

状态：**已完成**

要做：

- 在 `models.py` 增加 `StepAgentMode`，并加入 `WorkflowStep.agent_mode`。
- 在 `PipelineNode`、`node()`、`WorkflowPipeline.step()` 及编译路径透传
  `agent_mode`。
- 在模型校验中拒绝非 `SKILL` 节点使用 `DISABLED`。
- 在包级 `__init__.py` 导出新的公开枚举。

已经做：

- `models.py` 已增加带详细契约说明的 `StepAgentMode`，并为 `WorkflowStep` 增加
  默认 `REQUIRED` 的 `agent_mode`。
- `WorkflowStep.validate_target()` 已拒绝非 Skill 使用 `DISABLED`，并拒绝
  `DISABLED + allow_skip=True`。
- `PipelineNode`、`node()`、`WorkflowPipeline.step()` 与 `_workflow_step()` 已完整
  透传并在 DSL 构建期提前校验 `agent_mode`。
- 包级 `business_platform.workflows` 已导出 `StepAgentMode`。
- 已通过本步骤涉及文件的 Ruff check、Ruff format check、`py_compile` 和
  `git diff --check`；未新增测试代码。

还要做：

- 无。

### 步骤 3：重构 LLM Tool 决策协议

状态：**已完成**

要做：

- LLM `SKILL` 节点绑定唯一 Tool 时指定 Tool 名并关闭并行 Tool Call。
- Tool schema 根据 `allow_skip` 条件增加显式 `SKIP`。
- 零 Tool Call 永远变成 `WorkflowAgentProtocolError`。
- 检查 `invalid_tool_calls`，区分无调用与 Provider/LangChain 参数解析失败。
- 对协议错误和 `input_model` 拒绝执行一次有界修复重试。
- `REQUEST_INPUT` 保持正常等待语义，不能被重试或改写为错误。

已经做：

- `errors.py` 已增加 `WorkflowAgentProtocolError`，明确区分模型协议错误与持久化
  `WorkflowStateError`。
- `WorkflowAgentDefinition` 已增加默认值为 2 的 `max_protocol_attempts`。
- `prepare_step()` 已使用 `tool_choice=tool_name` 和
  `parallel_tool_calls=False` 绑定当前唯一 Tool。
- `prepare_step()` 已实现 Handler 执行前的有界修复循环；被拒绝响应不写入历史，
  修复消息只携带服务端错误摘要，不回显伪造 Tool JSON 或完整响应正文。
- `_tool_schema()` 已根据 `WorkflowStep.allow_skip` 条件加入显式 `skip` Action；
  零 Tool Call 不再生成 `SKIP`。
- `_decision_from_response()` 已统一拒绝 `invalid_tool_calls`、零/多 Tool Call、
  越界名称、错误 Action、非法结构、未授权 SKIP 和不符合 Pydantic 的 arguments，
  并将它们转换为 `WorkflowAgentProtocolError`。
- system prompt 与请求 instruction 已改为：信息不足或无关时必须通过唯一 Tool 返回
  `request_input`，不得编造 execute 参数或使用普通文本代替 Tool Call。
- 已同步代码中旧的“零 Tool Call 表示 SKIP”注释。
- 已通过相关文件 Ruff check、Ruff format check 和 `py_compile`；未新增测试代码。

还要做：

- 在步骤 7 扩充日志字段；在步骤 8 使用既有运行路径验证协议重试行为。

### 步骤 4：实现无 LLM 的直接 Skill 执行

状态：**已完成**

要做：

- 将执行结果改成可同时表示 Agent 和直接 Handler 的 `WorkflowStepExecution`。
- `AgentStepExecutor` 根据 `StepAgentMode` 分流，但两条路径共享并发槽位和超时。
- `DISABLED` 路径不调用模型，不生成 Agent 消息或伪造 `StepAgentDecision`。
- `WorkflowEngine` 根据 `agent_mode` 决定是否要求并复核 `decision`。
- 直接 Handler 返回的 `input_requests` 和 `confirmation_request` 继续走现有状态机。

已经做：

- `WorkflowAgentExecution` 已直接重命名为 `WorkflowStepExecution`，其中
  `decision` 为可空字段；未保留旧名称兼容别名。
- `WorkflowAgent.execute_step_with_llm()` 已限制为只处理 `REQUIRED` 节点；
  `WorkflowAgent.execute_step_directly()` 已实现直接 Skill Handler 路径，不调用
  `bind_tools()`、`ainvoke()` 或 `prepare_step()`。
- 直接路径继续通过当前 Workflow 的 `WorkflowToolScope` 解析精确 Skill 版本，并复用
  `SkillRegistry.invoke()` 的同步卸载和 Handler 边界。
- `AgentStepExecutor.execute()` 已按 `StepAgentMode` 显式分流，两条路径共享同一个
  并发信号量和 Skill timeout。
- `WorkflowEngine` 已按节点模式复核 `WorkflowStepExecution`：`REQUIRED` 必须携带
  合法 `StepAgentDecision`；`DISABLED` 必须同时满足 `decision is None` 和消息为空。
- 直接 Handler 的 `SkillExecutionResult.input_requests`、`confirmation_request` 与
  普通输出继续进入原有统一状态提交逻辑，没有复制等待或持久化状态机。
- 包级公开入口已改为导出 `WorkflowStepExecution`，并删除旧
  `WorkflowAgentExecution` 导出。
- 已通过本步骤涉及文件的 Ruff check、Ruff format check、`py_compile` 和
  `git diff --check`；按用户要求没有运行测试。

还要做：

- 无。

### 步骤 5：结构化持久化和恢复 Agent Tool Call 历史

状态：**已完成**

要做：

- 调整 `WorkflowAgentMessage`，分别保存 `content` 与规范化 `tool_calls`。
- 构造历史 `AIMessage` 时恢复原生 `tool_calls`，不再把摘要 JSON 当普通文本。
- 统一普通 Skill、Router 和 Subworkflow 的响应消息构造逻辑。
- 不读取或迁移旧消息结构。

已经做：

- `WorkflowAgentMessage.content` 已与 `AIMessage.content` 对齐，支持字符串或结构化
  content blocks；新增无默认值的 `tool_calls` 持久化字段。
- `WorkflowAgentMessage` 已校验角色不变量：user 消息必须显式携带空
  `tool_calls`，assistant 消息必须恰好携带一个包含 `name` 和 object `args` 的原生
  Tool Call。
- `tool_calls` 不提供默认值，因此旧任务中只有 JSON 文本摘要的消息不会被静默解释为
  新格式；本次未增加转换器、迁移器或兼容读取分支。
- 普通 Skill、Router 和 Subworkflow 的成功模型响应已统一使用
  `WorkflowAgent._response_message()`，分别持久化 `response.content` 与 LangChain
  规范化的 `response.tool_calls`。
- `_history_messages()` 已通过 `AIMessage(content=..., tool_calls=...)` 恢复 assistant
  历史，不再把 Tool Call 包装为普通 assistant JSON 文本。
- 已通过本步骤涉及文件的 Ruff check、Ruff format、`py_compile` 和
  `git diff --check`；按用户要求没有运行测试。

还要做：

- 无。

### 步骤 6：改造教程确定性节点和客户端等待输入投影

状态：**已完成**

要做：

- 为 `collect-topic` 编写确定性 Handler：缺少 topic 时返回固定 `InputRequest`，
  已有 topic 时复制已验证输入。
- 将 `collect-topic` 与 `measure-analysis-text-length` 标记为 `DISABLED`。
- 教程 Tool 对 `WAITING_INPUT` 返回包含 `task_id`、实际等待任务、`step_id`、
  `interaction_id`、`prompt`、`reason`、`path` 和 `sensitive` 的精简结构。

已经做：

- 教程增加 `_collect_topic()` 直接 Handler，只读取经 `ArticleTaskInput` 校验的
  `SkillExecutionContext.input_data`；缺少 topic 时返回唯一 `/topic`
  `InputRequest`，已有 topic 时原样输出 topic 和可选 `writing_requirements`。
- `collect-topic` 和 `measure-analysis-text-length` 均已显式设置
  `agent_mode=StepAgentMode.DISABLED`；两者的 `SkillDefinition.input_model` 使用
  `extra="forbid"` 的 `EmptySkillInput`，直接执行前只接受空对象。
- 已删除只服务于旧 LLM 收集路径的 `ArticleTopicInput`，未保留兼容别名或旧
  Tool schema。
- 教程 Agent Prompt、Skill 说明和人工对话演练说明已同步为：两个确定性节点不调用
  LLM，后续研究、写作等节点仍使用唯一 Tool 协议。
- `_tutorial_action_result()` 已在 `TaskStatus.WAITING_INPUT` 时返回精简结果：
  顶层保留根 `task_id`，每项 interaction 保留实际等待任务 `task_id`、`step_id`、
  `interaction_id` 和完整可展示 `InputRequest` 字段，并明确下一轮 `respond` 的提交
  规则。
- 已通过本步骤两份文件的 Ruff check、Ruff format check、`py_compile` 和
  `git diff --check`；按用户要求没有运行测试。

还要做：

- 无。

### 步骤 7：完善日志、中文注释和架构文档

状态：**已完成**

要做：

- 扩充模型响应日志的关联字段和 Tool Call/无效 Tool Call 摘要。
- 对文本日志进行长度限制，保留类型、长度和排障所需前缀。
- 在协议最终拒绝和 Engine 执行失败处记录可关联的异常信息。
- 更新 workflows `README.md`、`TECHNICAL_GUIDE.md` 和
  `QUERY_PROCESSING_GUIDE.md`。

已经做：

- `WorkflowAgent._log_model_response()` 已记录 `task_id`、workflow
  namespace/name/version、step attempt、execution ID、配置模型、从 LangChain 底层对象
  解析的实际模型、模型类型、`tool_choice`、`parallel_tool_calls`、协议尝试/重试次数、
  response ID、`finish_reason`，以及规范化、无效和 Provider 原始 Tool Call 的数量与
  摘要。
- 模型 `content`、Provider 错误、协议校验错误只记录类型、原始长度、有限前缀和截断
  标记；原始 `function.arguments` 只记录类型和长度。Tool Call/content block 集合也有
  数量上限，避免单条日志无界增长。
- `WorkflowAgent._log_protocol_rejection()` 已区分将要修复的警告与尝试耗尽的最终错误，
  明确记录 `will_retry`、`maximum_protocol_attempts` 和最终校验异常类型。
- Router 与 Subworkflow 的 `_invoke_control_tool()` 也已使用
  `tool_choice=tool_name`、`parallel_tool_calls=False`，并进入同一响应日志；控制 Tool
  的 `invalid_tool_calls`、调用数量和名称继续由服务端复核。
- `WorkflowEngine` 已增加统一失败日志，覆盖 Router、Subworkflow 创建、Skill 执行、
  可替换执行器提交契约和未授权 SKIP；日志在清除 execution lease 前冻结执行 ID。
- 同步修复了 Skill 异常路径在 `_clear_execution_lease()` 后使用空 execution ID 标记
  effect 状态的问题，改为使用清理前冻结的真实 ID。
- 已更新 workflows `README.md`、`TECHNICAL_GUIDE.md`、
  `QUERY_PROCESSING_GUIDE.md`、`business/README.md` 与 `backend/AGENTS.md`，清除了
  “零 Tool Call 表示 SKIP”的旧描述，并补充直接节点、协议修复、原生 Tool Call 历史、
  日志和教学 `WAITING_INPUT` 投影。
- 关键模块、类、Helper 和非直观安全分支已补充中文注释，注释中的代码实体保留英文
  标识。
- 已通过步骤 6/7 相关四份 Python 文件的 Ruff check、Ruff format check、
  `py_compile`，以及代码和文档的 `git diff --check`；按用户要求没有运行测试。

还要做：

- 无。

### 步骤 8：验证与最终交接

状态：**已完成**

要做：

- 不新增或修改测试代码，也不运行任何测试。
- 运行 Ruff check、Ruff format check、`py_compile`/`compileall` 和
  `git diff --check` 等静态检查。
- 检查最终 diff，确保未覆盖无关用户改动。
- 更新本文档的最终完成情况、验证结果、剩余风险和接手说明。

已经做：

- 对本次九份 Python 目标文件运行 Ruff check，结果为 `All checks passed!`。
- 对同一组文件运行 Ruff format check，结果为 `9 files already formatted`。
- 使用独立 `/tmp` pycache 目录运行 `py_compile`，九份文件全部通过。
- 使用独立 `/tmp` pycache 目录对 workflows、tutorial 和 DeerFlow integration 包运行
  `compileall -q`，全部通过。
- 对本次代码、架构文档、业务 README、`backend/AGENTS.md` 和本文档运行
  `git diff --check`，结果通过。
- 已复核公开导出：新增 `StepAgentMode`、`WorkflowAgentProtocolError` 和
  `WorkflowStepExecution`；旧 `WorkflowAgentExecution` 未保留兼容导出。
- 已复核所有工作流模型调用点：普通 Skill 与 Router/Subworkflow 控制节点都显式指定
  当前唯一 `tool_choice` 并关闭并行 Tool Call；直接节点没有模型调用点。
- 最终审阅补充了 `SubworkflowAgentDecision` 与解析入口对
  `StepAgentAction.SKIP` 的双重拒绝，防止全局 Action 枚举被越界复用。
- 没有新增、修改或运行测试代码；工作区中原先存在的 tests 改动属于用户已有工作，
  本任务没有覆盖它们。

还要做：

- 无。

剩余验证边界：

- 按用户要求没有运行自动化测试，因此真实 Provider 对 `tool_choice` 参数的支持、
  协议修复的端到端响应以及 SQL 持久化回放尚未通过运行时用例验证。
- 本次明确不兼容旧持久化消息：缺少 `WorkflowAgentMessage.tool_calls` 的旧任务需要重新
  创建，不提供迁移、兼容读取或别名。
- Provider `strict=True` 不在范围内；可信边界仍是服务端 Tool Call 检查和 Pydantic。

## 五、当前状态

- 当前步骤：全部步骤已完成。
- 当前代码修改：节点 Agent 模式与 DSL、强制 Tool 协议和修复重试、LLM/直接 Handler
  分流、原生 Tool Call 历史、教程直接节点、`WAITING_INPUT` 精简投影、关联日志和
  架构文档均已完成。
- 用户已确认：禁止 `StepAgentMode.DISABLED` 与 `allow_skip=True` 组合。
- 下一步：无；如后续允许运行测试，应优先验证本文“验证场景”中的协议重试、直接节点、
  原生历史恢复和等待输入投影。

## 六、预期涉及文件

- `business/src/business_platform/workflows/models.py`
- `business/src/business_platform/workflows/pipeline.py`
- `business/src/business_platform/workflows/__init__.py`
- `business/src/business_platform/workflows/errors.py`
- `business/src/business_platform/workflows/agent.py`
- `business/src/business_platform/workflows/execution.py`
- `business/src/business_platform/workflows/engine.py`
- `business/src/business_platform/verticals/tutorial/workflow.py`
- `business/src/business_platform/integrations/deerflow/tools.py`
- `business/src/business_platform/workflows/README.md`
- `business/src/business_platform/workflows/TECHNICAL_GUIDE.md`
- `business/src/business_platform/workflows/QUERY_PROCESSING_GUIDE.md`

## 七、交接原则

若工作中断，接手者应：

1. 先读取本文档和 `git status --short`，不要重置或覆盖现有工作区。
2. 找到第一个不是“已完成”的步骤，只继续该步骤。
3. 检查该步骤“已经做”和“还要做”，不要重复完成的编辑。
4. 每完成一个步骤，先更新本文档，再进入下一步。
5. 不新增测试代码；验证只使用仓库既有测试和一次性命令。
