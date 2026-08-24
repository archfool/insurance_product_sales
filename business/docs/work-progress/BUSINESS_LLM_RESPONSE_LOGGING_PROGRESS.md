# Business 全部 LLM 返回日志补充进度与工作交接

## 一、工作目的

本次工作要解决 `business/src/business_platform` 中模型调用日志不完整的问题：开发者在排查
模型选择、Tool 参数生成、协议修复和 Workflow 评价流程时，应当能从日志中看见每一次 LLM
调用实际返回了什么，而不只看见调用前的消息、Tool Schema 或调用失败后的异常。

目标不是改变模型行为，也不是改变 Tool 校验、协议修复、Handler 执行、Workflow 状态或
持久化结构。代码改动只应位于最靠近 `ainvoke()` 的观测边界：一次模型调用成功返回后，
在任何返回类型校验、Tool Call 数量校验、Pydantic 参数校验和业务执行之前写日志。这样即使
后续拒绝模型返回，也仍能根据同一轮的关联 ID 还原原始结果。

## 二、用户明确提出的约束

- 工作过程必须拆成若干步骤，并在每一步完成后更新本文档。
- 本文档要详细说明目的、方案、已经完成的工作、剩余工作和接手方法。
- 不新增或修改任何测试代码。
- 不运行单元测试、集成测试、端到端测试或其它测试命令。
- 不增加代码前后版本兼容逻辑，也不做数据库前后版本兼容。
- 新增或修改的关键代码要有详细、通俗的中文注释。
- 中文注释提到类、方法、属性等代码实体时，保留原本的英文名称。
- 对用户没有说明、会实质影响实现结果的选择，必须先向用户确认，不能擅自编码。

## 三、必须遵守的开发规范

本任务修改 Tool 调用相关日志，因此已经完整阅读
`business/docs/development-standards/TOOL_CALL_RELIABILITY_GUIDE.md`（共 1500 行）。与本次
工作直接相关的规则如下：

1. 每条业务日志正文应当是一个完整、可解析的单行 JSON 对象。
2. 模型协议故障日志必须能够还原模型实际看到的消息、实际绑定的 Tool Schema、完整
   `AIMessage`、原始 Tool arguments 和后续修正内容。
3. 当前项目采用“诊断完整性优先”的业务日志策略。客户业务数据可以进入诊断日志，但
   API Key、密码、Authorization Header 等平台秘密不得进入普通日志；生产环境需要通过
   读取权限、保存时长和外发范围控制风险。
4. 新日志只能观测模型返回，不能把损坏参数提升为可信输入，不能绕过既有校验，也不能触发
   Handler 或副作用重试。

## 四、只读盘点结果

### 4.1 直接 LLM 调用点

通过检索 `business/src` 下的 `ainvoke()`、`invoke()`、`generate()` 和 `stream()`，目前确认
共有 4 个直接的异步 LLM 调用点：

1. `business/src/business_platform/services/agent.py`
   - `ServiceAgent.run()` 内部的 `invoke_model()` 调用一次 `bound_model.ainvoke(messages)`。
   - 负责垂直服务内部的 Capability 或服务控制 Tool 选择。
2. `business/src/business_platform/workflows/agent.py`
   - `WorkflowAgent._invoke_step_protocol()` 调用
     `bound_model.ainvoke(attempt_messages)`。
   - 负责普通 Workflow Skill 节点的结构化决定。
3. `business/src/business_platform/workflows/agent.py`
   - `WorkflowAgent._invoke_control_tool()` 调用
     `bound_model.ainvoke(attempt_messages)`。
   - 负责 Router 和 SUBWORKFLOW 节点的唯一控制 Tool。
4. `business/src/business_platform/workflows/evaluation.py`
   - `AIEvaluator.evaluate()` 调用 `bound_model.ainvoke(attempt_messages)`。
   - 负责对 Workflow Candidate 生成结构化评价。

`SkillRegistry.invoke()`、Router Registry 的 `invoke()` 等其它同名方法是 Python 业务处理器
调用，不是 LLM 调用，不能误加“模型返回”日志。

### 4.2 各调用点的现状

- `ServiceAgent`：每轮模型返回后会写 `service_agent_tool_selection`。该事件发生在参数校验
  和 Handler 之前，并且已经包含完整的 `model_response=ai_message.model_dump(...)`。不过，
  返回对象类型不正确时会走另一条错误日志；目前没有一个名称和字段都统一的“模型已返回”
  事件。
- `WorkflowAgent`：两个调用点都会调用 `WorkflowAgent._log_model_response()`，写
  `workflow_agent_llm_response`。该 INFO 事件只保存有限长度摘要，包括 Tool Call、
  `content` 和 `content_blocks` 的前缀；只有协议拒绝或损坏 JSON 时，WARNING/ERROR 日志
  才保存完整 `model_response`。
- `AIEvaluator`：Provider 抛异常时有 `ai_evaluator_model_request_failed`；模型返回内容只有
  在 Tool 协议被拒绝时才进入完整诊断日志。一次合法的成功返回目前没有对应的返回日志。
- 历史文档
  `business/docs/work-progress/WORKFLOW_MODEL_RESPONSE_LOGGING_AUDIT_PROGRESS.md` 明确说明：
  `WorkflowAgent` 的普通 INFO 日志采用文本 320 字符、集合 12 项的摘要上限；若要改成完整
  原始返回，必须把它当作新的实现方案并先取得用户确认。

### 4.3 工作区保护

任务开始时，工作区已经存在以下与本任务无关的用户改动：

- `business/docs/README.md`
- `business/docs/architecture/BUSINESS_PLATFORM_ARCHITECTURE_FOR_BEGINNERS.md`
- `business/docs/architecture/WORKFLOW_BLUEPRINT_DRIVEN_DEVELOPMENT_PLAN.md`
- `business/docs/teaching-materials/INSURANCE_PLAN_RECOMMENDATION_BUSINESS_FLOW.md`
- `business/docs/teaching-materials/README.md`

本任务必须保留并避开这些改动，不整理、不回退、不暂存，也不把它们写进本任务结论。

## 五、详细实现方案

### 5.1 共同原则

无论用户选择完整日志还是摘要日志，最终实现都应满足：

1. 日志位置紧跟每个 `await bound_model.ainvoke(...)` 的成功返回之后。
2. 日志发生在 `AIMessage` 类型校验和 Tool 协议校验之前，因此异常类型返回也能留下现场。
3. 每次协议修复都会重新调用 LLM，所以每个 `protocol_attempt` 都必须单独记录，不能只记录
   最后一次合法返回。
4. 日志包含能够关联流程的稳定字段：服务或 Workflow 身份、Task/Step/Loop、请求 ID、
   `protocol_attempt`、配置模型名和运行时模型类型等。
5. 日志使用 `json_log()` 生成单行 JSON，不使用 `logger.exception()` 破坏 JSON 边界。
6. 调用抛异常时没有模型返回，继续使用现有失败日志，不伪造 `model_response`。
7. 日志代码只读取返回对象，不修改对象，不参与 Tool 参数解析，不改变重试次数，也不触发
   Handler。

### 5.2 待用户确认的日志内容范围

存在两个会明显影响结果的方案，当前不能擅自选择：

#### 方案 A：完整记录每次模型原始返回

- 每次成功返回都记录返回对象的运行时类型和完整 `model_dump(mode="python")`；不能
  `model_dump()` 时记录完整 `repr()` 作为兜底。
- `WorkflowAgent` 不再只靠有限前缀判断正文和 Tool arguments；合法成功返回与非法返回都
  能从本轮 INFO 日志直接还原。
- `ServiceAgent`、`WorkflowAgent` 和 `AIEvaluator` 采用一致的返回诊断结构。
- 优点：最符合“排查时知道模型返回了什么”的目标，合法响应和失败响应都可完整复盘。
- 代价：日志体积可能明显增加；模型返回中的客户档案、保险方案、文章等业务数据会完整进入
  INFO 日志，生产环境必须严格限制访问和保存时间。

#### 方案 B：普通返回只记录有限摘要，失败时才记录完整返回

- 保留 `WorkflowAgent` 现有的 320 字符和 12 项摘要上限，并为 `AIEvaluator`、
  `ServiceAgent` 补齐同等摘要事件。
- Tool 协议错误、损坏 JSON 和类型错误继续由现有 WARNING/ERROR 事件记录完整返回。
- 优点：正常流量的日志体积较小，业务正文暴露范围较窄。
- 代价：合法成功响应仍不能完整还原；如果问题与被截断的正文、Tool arguments 尾部或
  Provider metadata 有关，普通日志可能仍无法回答“模型完整返回了什么”。

从本次问题描述看，方案 A 更直接解决排障缺口；但历史交接文档明确要求这一变化先确认，且
日志体积与业务数据范围差异很大，因此编码前必须等待用户选择。

### 5.3 方案 A 的实际代码改动

1. 已在 `business/src/business_platform/observability/json_logging.py` 增加只读辅助函数
   `model_response_diagnostic()`，统一把模型返回投影为 `{type, serialization, data}`；对
   不支持或无法执行 `model_dump()` 的自定义返回使用完整 `repr()`，并记录序列化异常。
2. 已在 `ServiceAgent.invoke_model()` 中让 `ainvoke()` 成功后立即写
   `service_agent_model_response_received`，包含完整返回、请求 ID、服务身份和本轮模型
   round；`round_number` 由外层循环显式传入。
3. 已在 `WorkflowAgent._invoke_step_protocol()` 和 `_invoke_control_tool()` 中，让每次
   `ainvoke()` 返回后、类型校验前调用统一的 `_log_model_response()`。现有
   `workflow_agent_llm_response` 已直接增加完整 `model_response`，没有再新增一条重复的
   Workflow 大正文事件；原有摘要字段继续服务快速查询。
4. 已在 `AIEvaluator.evaluate()` 中，让每次 `ainvoke()` 返回后、
   `execution_usage_from_ai_message()` 和 `_decision_from_response()` 之前写
   `ai_evaluator_model_response_received`，包含 Task/Loop/Step、Evaluator、
   `protocol_attempt`、Tool 名和完整返回。
5. 已保留所有现有错误诊断事件，因为它们还包含 Tool Schema、模型消息、修正内容和堆栈，
   不能用一条普通返回日志替代。

### 5.4 用户选择方案 B 后的预计代码改动

1. 复用 `WorkflowAgent` 现有摘要辅助函数的思路，不把 Workflow 专属字段硬搬到公共模块。
2. 给 `AIEvaluator` 增加成功响应摘要日志，至少包含响应类型、response ID、finish reason、
   Tool Call 数量、Tool 名、content 摘要和 usage metadata 摘要。
3. 视重复情况整理 `ServiceAgent` 的现有 `service_agent_tool_selection`，保证每次成功返回都
   可定位，但不额外重复打印完整 `AIMessage`。
4. `WorkflowAgent` 两个调用点继续共用现有 `_log_model_response()`，只核对调用时机覆盖每个
   `protocol_attempt`，不取消已有上限。

## 六、实施步骤与状态

### 步骤 1：阅读规范并盘点全部 LLM 调用

状态：**已完成**

已经做：

- 已完整阅读 1500 行 Tool 调用可靠性开发指南。
- 已检索并人工区分 LLM `ainvoke()` 与普通 Python Registry `invoke()`。
- 已确认 4 个直接 LLM 调用点及其日志现状。
- 已阅读与本任务直接相关的历史响应日志核查文档。
- 已检查工作区已有改动，记录需要避开的文件。

还要做：无。

### 步骤 2：创建工作进度与交接文档

状态：**已完成**

已经做：

- 已创建本文档。
- 已记录目的、约束、规范、调用点、现状、两个可选方案和各自详细实施方法。
- 已把用户确认设置为进入业务代码修改前的明确关口。

还要做：无。

### 步骤 3：确认普通成功返回的日志内容范围

状态：**已完成**

要做：

- 请用户在“完整原始返回”和“有限摘要”之间作出选择。
- 收到选择后，在本节记录决定、原因和最终事件字段边界。

已经做：

- 已说明两种方案对排障能力、日志体积和业务数据范围的影响。
- 用户已在 2026-08-20 明确选择方案 A：每次 LLM 成功返回后记录完整原始返回。
- 最终字段边界确定为：优先记录返回对象的运行时类型和完整
  `model_dump(mode="python")`；对象不支持或无法完成 `model_dump()` 时，记录完整
  `repr()` 及序列化异常，避免日志代码掩盖原始返回。
- 已确认完整业务返回进入 INFO 日志是本次有意选择。生产环境需要通过日志读取权限、
  保存时长和外发范围控制业务数据的使用范围。

还要做：

- 无。

### 步骤 4：实现所有调用点的模型返回日志

状态：**已完成**

要做：

- 根据步骤 3 的确认结果修改对应生产代码。
- 为公共日志辅助函数、调用位置和非直观边界增加详细中文注释。
- 每完成一个调用域（Service、Workflow、Evaluator）立即更新本文档。

已经做：

- 已在 `observability/json_logging.py` 增加公共
  `model_response_diagnostic()`。该函数记录返回对象的完整模块限定类型；优先保存完整
  `model_dump(mode="python")`，失败时保存完整 `repr()` 和序列化异常。
- `model_response_diagnostic()` 已增加详细中文说明，明确它只用于日志观测，不能参与 Tool
  参数解析、协议修复或 Handler；诊断序列化失败也不能反过来中断已成功的模型调用。
- 已在 `ServiceAgent` 的 `ainvoke()` 返回后、`AIMessage` 类型校验前增加
  `service_agent_model_response_received` INFO 事件。
- `ServiceAgent.invoke_model()` 现在显式接收 `round_number`，返回日志可与外层模型轮次准确
  关联，不依赖变化中的闭包状态。
- 新事件已经记录服务 ID/版本、请求 ID、模型 round、配置模型名、运行时及绑定模型类型、
  Prompt 版本、先前是否已有执行，以及完整原始模型返回。
- 没有删除现有 `service_agent_tool_selection` 或错误诊断；新事件只证明模型已经返回，不把
  Tool 选择误写成校验或执行成功。
- 已升级 `WorkflowAgent._log_model_response()`：现有
  `workflow_agent_llm_response` 现在新增完整 `model_response` 字段，同时保留原有 Tool 名、
  content block、finish reason 等有限摘要，便于日志平台快速检索。
- 完整 `model_response` 不受 320 字符和 12 项摘要上限影响；相邻常量和方法注释已更新，
  避免后续开发者误以为原始返回仍被截断。
- 已把普通 Skill 路径 `_invoke_step_protocol()` 和 Router/SUBWORKFLOW 路径
  `_invoke_control_tool()` 的日志调用都移动到 `ainvoke()` 成功返回之后、返回类型与 Tool
  协议校验之前。每一次 `protocol_attempt` 都会单独记录。
- `_log_model_response()` 现在可以安全接收任意返回类型；非 `AIMessage` 仍会由原有协议
  边界拒绝，但拒绝前已经留下完整返回。
- 没有删除 `workflow_agent_damaged_tool_json` 或
  `workflow_agent_tool_protocol_rejected`。这些事件仍负责记录实际 Tool Schema、模型消息、
  拒绝原因和修正状态，与普通返回日志各司其职。
- 已在 `AIEvaluator.evaluate()` 的 `ainvoke()` 成功返回后、usage 提取和
  `_decision_from_response()` 之前增加 `ai_evaluator_model_response_received` INFO 事件。
- `AIEvaluator` 新事件记录 Task/Loop/Step、Candidate revision、Evaluator 定义、模型与
  Prompt 身份、Tool 名、当前及最大协议尝试次数，以及完整原始模型返回。
- `AIEvaluator` 的每次协议修复调用都会单独记录；合法成功评价不再是日志盲区，非法评价仍由
  现有 `ai_evaluator_tool_protocol_rejected` 保存 Schema、消息、异常和修正状态。
- 已重新检索确认 4 个直接 LLM `ainvoke()` 调用点全部进入上述返回日志边界。

还要做：无。

### 步骤 5：静态复核与最终交接

状态：**已完成**

要做：

- 人工检查所有 `ainvoke()` 调用点是否覆盖。
- 查看生产代码和本文档的差异，确认没有碰到用户已有改动。
- 只运行 `git diff --check` 检查空白错误；不运行测试、测试收集、Linter、类型检查、
  格式化器或任何会间接执行测试的命令。
- 更新本文档中的最终文件清单、验证结果、剩余风险和接手步骤。

已经做：

- 已人工阅读公共辅助函数、3 个调用域及 4 个 `ainvoke()` 周边的最终代码。
- 已重新检索 `business/src` 中所有直接 `ainvoke()`：仍为 4 处，且每处成功返回后都有完整
  返回日志；普通 Registry/Handler 的 `invoke()` 没有被误改。
- 已检索 `model_response_diagnostic()` 的生产代码调用点，确认分别覆盖
  `ServiceAgent`、`WorkflowAgent` 和 `AIEvaluator`。
- 已使用尾随空白检索检查 4 个生产文件和本文档，没有发现尾随空白。
- 已先对 4 个生产文件运行 `git diff --check`，随后对 4 个生产文件和本文档运行
  `git diff HEAD --check`；两次命令都通过且没有输出空白错误。
- 已检查 `git status --short`，确认本次只修改下方列出的生产文件并新增/更新本文档；开始
  前已有的其它文档改动仍然保留，没有整理、回退或覆盖。
- 按用户要求，没有读取、增加或修改任何测试代码，没有运行测试、测试收集、Linter、类型
  检查、格式化器或真实模型调用。

还要做：无。

## 七、当前交接说明

本次 5 个步骤已全部完成，没有剩余编码工作。

实际改动文件如下：

- `business/src/business_platform/observability/json_logging.py`
- `business/src/business_platform/services/agent.py`
- `business/src/business_platform/workflows/agent.py`
- `business/src/business_platform/workflows/evaluation.py`
- `business/docs/work-progress/BUSINESS_LLM_RESPONSE_LOGGING_PROGRESS.md`

上线后可使用以下事件检索每次模型返回：

- `service_agent_model_response_received`
- `workflow_agent_llm_response`
- `ai_evaluator_model_response_received`

其中 `model_response.type` 是返回对象的模块限定类型，`model_response.serialization` 表示使用
`model_dump` 还是 `repr`，`model_response.data` 保存完整原始返回。`WorkflowAgent` 的同一事件
还保留有限摘要字段，不能把摘要字段的上限误解为 `model_response.data` 仍被截断。

剩余风险不是代码缺口，而是方案 A 的已知运维代价：正常 INFO 日志可能显著增大，并包含
客户档案、保险方案、文章和完整 Tool arguments 等业务数据。部署方必须限制日志读取权限、
保存时长和外发范围，并在日志平台容量规划中计入增长。按用户要求本次没有运行任何测试或
真实模型验证；后续如果允许动态验证，应由新的明确任务安排，不能把未运行测试误写成已经
验证 Provider 行为。

本次到目前为止没有修改任何测试代码，也没有运行任何测试。
