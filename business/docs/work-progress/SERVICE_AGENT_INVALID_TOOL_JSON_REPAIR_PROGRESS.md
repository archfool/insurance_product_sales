# ServiceAgent 损坏 Tool JSON 修正与停滞识别工作进度及交接

## 1. 文档用途

本文记录 `ServiceAgent` 在模型返回损坏 Tool JSON 时的修正方案、实施步骤、完成情况、验证
边界和接手方法。它既是当前工作的进度记录，也是任务被中断后的交接说明。

接手者不需要先了解整套保险方案推荐流程。建议先阅读本文，再按第 10 节列出的文件和代码
入口继续工作。本文只讨论 `ServiceAgent` 的通用 Tool 协议，不修改保险方案 Workflow、具体
Capability、DeerFlow、LangChain 或 LangGraph。

## 2. 当前状态

- 当前阶段：**全部 8 个步骤已完成，代码和交接文档可以交付**。
- 最近更新时间：2026-08-30。
- 本次允许修改：
  - `business/src/business_platform/services/agent.py`；
  - 本进度与交接文档。
- 本次明确不修改：
  - 任何测试代码；
  - 除本文以外的其它文档；
  - Workflow 或 Service 版本号；
  - 数据库结构和迁移；
  - DeerFlow、LangChain、LangGraph；
  - 模型配置、修正次数和业务输入 Schema。
- 本次明确不执行：任何测试。最终只允许做代码走查、差异检查和不执行程序的静态检查。
- 仓库当前存在大量与本任务无关的未提交修改。目标文件 `services/agent.py` 在开始本任务时
  没有出现在 `git status --short` 中，因此接手者必须继续只修改上面列出的两个文件，不能
  清理、还原或顺手格式化其它文件。

## 3. 问题背景和目的

保险方案推荐的客户信息补全流程中，模型在调用
`service_insurance_plan_recommendation_primary` 时连续返回了三次损坏的 Tool JSON。三次
arguments 的正文相同，但每次原生 Tool Call ID 都不同。日志显示：

1. 原始 JSON 末尾缺少一个对象闭合符号，LangChain 将它放入
   `AIMessage.invalid_tool_calls`；
2. `ServiceAgent` 为了保留完整诊断，在一个对象里同时保存了原始 Tool Call、损坏的
   arguments、adapter error 和 `JSONDecodeError.document`；
3. 同一份对象随后又被直接写进模型修正 `SystemMessage`；
4. 因为原始 arguments 在多个诊断字段中重复出现，第二、第三轮 Prompt 被同一份坏 JSON
   大量占用，并可能诱导模型继续复制错误结构；
5. 停滞指纹也直接对这份完整对象做哈希。随机 Tool Call ID 和其它原始诊断字段每轮都会
   变化，所以三次相同的语义错误得到三个不同指纹，连续同错计数始终停留在 1。

本次工作的目的有两个：

1. 下一轮模型只能看到短小、明确、没有原始坏 JSON 的修正说明；
2. 停滞检测只比较稳定的错误语义，不受随机 ID、客户原值和异常自由文本影响。

完整诊断日志不能因此丢失。排障人员仍应能从专用日志中取得完整模型消息、完整模型响应、
原始损坏 arguments、原生 Tool Call、adapter error 和实际绑定的 Tool Schema。

## 4. 根因代码位置

### 4.1 完整诊断对象

`business/src/business_platform/services/agent.py` 中的
`_invalid_tool_call_diagnostic()` 会保留下列字段：

- `raw_tool_call`；
- `damaged_original_json`；
- `arguments`；
- `adapter_error`；
- `json_decode_error.document`；
- JSON 解码的行、列和字符位置。

这些字段属于完整故障现场，保留它们本身是正确的。问题不在诊断函数，而在调用方又把这个
对象用于模型反馈和停滞哈希。

### 4.2 模型修正消息被污染

`ServiceAgent.run()` 的 `ai_message.invalid_tool_calls` 分支把完整 `diagnostics` 放入
`payload`，然后调用 `_protocol_repair_message(repair_feedback(...))`。因此专供日志的完整
坏参数进入了下一轮模型上下文。

`_protocol_repair_message()` 使用 `SystemMessage` 而不是回放被拒绝的 `AIMessage`，这一点
是正确的，必须保留。损坏 Tool Call 没有可信、可配对的 Tool Call ID，不能伪造
`ToolMessage`，也不能把悬空的 assistant Tool Call 放回 Provider 历史。

### 4.3 停滞指纹使用了完整 payload

`consume_repair()` 当前接收任意 `payload`，并对
`{"kind": kind, "payload": payload}` 做哈希。这个函数无法区分哪些字段是稳定语义，哪些
字段只是一次请求的随机现场。虽然部分 Pydantic 校验分支已经使用
`_validation_repair_signature()` 做过投影，但仍有多个协议、输入和目标修正分支直接传入
完整 payload。

## 5. 详细设计方案

### 5.1 三种数据必须分开

每次修正都要明确区分以下三种数据：

| 数据 | 唯一用途 | 允许包含什么 | 禁止流向哪里 |
| --- | --- | --- | --- |
| 完整诊断 | 专用日志和人工排障 | 原始 arguments、Tool Call ID、adapter error、完整模型消息和 Schema | 模型修正消息、停滞指纹 |
| 模型修正反馈 | 下一轮 LLM | 稳定错误码、Tool 名、规范化语法类别、错误位置、根必填字段、修正动作 | 不得包含完整坏 JSON、随机 ID、客户原值 |
| 语义修正签名 | 连续同错判断 | 修正种类、稳定错误码、Tool 名、字段 path、required action、Runtime 已生成的稳定 fingerprint | 不得包含错误位置、原始值、异常正文、时间和用量 |

三种数据不能继续共用一个普通 `dict`。代码中会给“模型反馈”和“语义签名”分别定义内部
强类型 Model，并使用 `extra="forbid"`。完整诊断仍由现有函数生成，只传给日志调用。这样
即使以后有人给诊断对象增加字段，也不会自动进入 Prompt 或停滞哈希。

### 5.2 损坏 JSON 的模型反馈

为 `invalid_tool_calls` 定义专用、封闭的模型反馈结构。每个损坏调用只投影：

- `tool_name`：Provider 能提供时保留；
- `syntax_code`：服务端规范化后的稳定语法类别；
- `line`、`column`、`position`：只帮助模型理解错误大致发生在哪里；
- `at_end`：错误是否位于 arguments 末尾；
- `required_root_fields`：从当前真实绑定 Schema 的根 `required` 读取，不复制完整 Schema。

整个反馈再提供固定的：

- `code=invalid_tool_calls`；
- `required_action=regenerate_complete_arguments`；
- 明确要求模型根据当前绑定 Schema 从根重新生成一个完整 Tool Call 的中文说明。

下面这些字段仍完整写日志，但绝不能进入模型反馈：

- `raw_tool_call`；
- `damaged_original_json`；
- `arguments`；
- `adapter_error`；
- `json_decode_error.document`；
- 完整 Tool Schema；
- 用户或客户业务原值。

当前模型调用本身已经通过 `bind_tools()` 绑定真实 Schema，所以修正消息只需指出根必填字段，
不需要重复大段嵌套 Schema，也不需要提供可能被直接照抄的伪 JSON 示例。

### 5.3 JSON 语法类别的规范化

不能把 Python 或 Provider 的完整异常正文直接作为停滞身份。代码会把常见
`JSONDecodeError` 归入少量稳定类别，例如：

- `unterminated_string`；
- `invalid_escape`；
- `invalid_unicode_escape`；
- `invalid_control_character`；
- `extra_data`；
- `unexpected_end_of_json`；
- `expected_property_name`；
- `expected_colon`；
- `expected_comma`；
- `expected_value`；
- 无法进一步判断时使用 `invalid_json`；
- arguments 不是字符串或原始 Tool Call 结构异常时使用单独的稳定类别。

分类必须保守，只用于反馈和停滞识别，不尝试替模型补括号、补逗号或自动执行。尤其不能用
简单的大括号计数直接修复，因为字符串正文中也可能出现大括号。

### 5.4 稳定语义签名

新增内部 `RepairSemanticSignature` 类似结构，固定允许：

- 顶层稳定 `code`；
- 排序后的 Tool 名；
- 排序后的字段错误身份：`tool_name + path + code + required_action`；
- 排序后的稳定字段路径；
- 固定的顶层 `required_action`；
- Runtime 已经提供的 64 位稳定 fingerprint。

不允许把任意 payload 直接交给 `consume_repair()`。该函数的新接口只接受上述强类型签名，
再与修正预算种类 `protocol/input/target` 一起生成 SHA-256。

对于同一轮出现多个错误，Tool 名、字段 path 和错误身份都先做确定性排序。这样模型改变错误
返回顺序时不会制造新指纹；重复项仍然保留，使“一次两个错误”和“一次三个错误”不会被误判
成完全相同。

语义签名明确排除：

- Tool Call ID、Attempt ID、Request ID；
- 原始 arguments 和用户具体错误值；
- JSON 的精确行、列、字符位置；
- 异常 message、repr、堆栈；
- 时间戳、Token 用量和随机错误编号；
- 完整 Schema 和模型消息。

### 5.5 修正次数和停滞行为保持不变

本次不增加或减少任何配置预算。总修正次数和连续同错次数继续分开计算：

1. 第一次同类错误：发送精简修正反馈；
2. 第二次同类错误：仍允许一次修正，并增加“连续提交相同错误”的明确说明；
3. 第三次同类错误：按现有规则确定性结束；
4. 如果错误语义真的变化，连续计数回到 1，但总修正次数不会重置。

在本次实际事故中，三个随机 Tool Call ID 将不再改变语义签名，因此三轮应依次得到连续计数
1、2、3，而不是每轮都得到 1。

### 5.6 其它修正分支的处理

为防止同类问题以后从其它分支重新出现，本次会收紧全部 `consume_repair()` 调用点：

- 零 Tool Call 或多个 Tool Call：使用错误码和排序后的 Tool 名；
- 缺少 Tool Call ID：使用错误码和 Tool 名，不使用整个原始调用；
- arguments 根不是 JSON object：使用错误码、Tool 名和固定修正动作；
- Pydantic 校验错误：使用排序后的 `path + code + required_action`，不使用被拒绝原值；
- 禁止模型填写的受控目标字段：使用错误码、Tool 名和排序后的字段路径；
- Runtime 返回 `REPAIR_REQUIRED`：继续使用 Runtime 已生成的稳定 fingerprint。

这里必须区分两类反馈：

- **损坏 JSON** 没有可解析对象，模型反馈不携带原始 arguments；
- **合法 JSON 但 Pydantic 校验失败** 仍可在配对正确的失败 `ToolMessage` 中携带结构化
  `rejected_arguments`、`field_errors` 和 `preserve_paths`，帮助模型只修正错误字段。

本次只把后者的完整 payload 排除出“停滞指纹”，不改变其现有模型修正协议。

### 5.7 日志边界

`service_agent_invalid_tool_json` 继续完整记录：

- `ServiceRequest`；
- 本轮发给模型的完整消息；
- 完整 `AIMessage`；
- 完整损坏 Tool Call 诊断；
- 实际绑定的全部 Tool Schema。

另外记录本轮实际使用的安全模型反馈、语义签名、语义指纹和连续同错次数，便于排障人员同时
回答“模型原来返回了什么”“Runtime 告诉模型什么”“为什么被判为同一个错误”。完整日志会
包含客户业务数据，现有部署侧访问和保存期限要求不变。

## 6. 断代升级和兼容性边界

本次采用直接替换方案：

- 不保留旧的“完整 payload 可传入 `consume_repair()`”接口；
- 不为旧修正消息格式增加解析兼容；
- 不增加运行时开关或双写逻辑；
- 不改持久化 Model、表结构或数据库迁移；
- 不提升 Workflow、Service、Capability 或 Prompt 版本号。

修正状态只存在于一次 `ServiceAgent.run()` 的内存中，不跨任务持久化，因此不需要数据库兼容
处理，也不存在恢复旧修正状态的问题。

## 7. 分步实施清单

状态含义：`待开始`、`进行中`、`已完成`、`受阻`。

| 步骤 | 工作内容 | 状态 | 完成记录 |
| --- | --- | --- | --- |
| 1 | 核对规范、日志证据、仓库状态和全部 `consume_repair()` 调用点 | 已完成 | 已读完整 Tool 调用可靠性开发指南；已确认目标文件无原有未提交改动；已定位 15 个调用点和两条根因链路 |
| 2 | 创建本进度与交接文档，写清目的、详细方案、约束和接手方法 | 已完成 | 本文已经创建；代码修改尚未开始 |
| 3 | 增加损坏 JSON 的安全模型反馈类型、语法分类和投影函数 | 已完成 | 已增加 `_InvalidToolJsonFeedbackItem`、统一的 `_ProtocolRepairFeedback`、保守语法分类和单向投影；完整坏参数不属于这两个 Model 的字段 |
| 4 | 增加稳定语义签名类型和规范化构造函数，收紧 `consume_repair()` | 已完成 | 已增加 `_RepairErrorIdentity`、`_RepairSemanticSignature` 和统一排序构造函数；`consume_repair()` 现在只接受强类型签名并对 `kind + signature` 做哈希 |
| 5 | 修改 `invalid_tool_calls` 分支，完成诊断、反馈、指纹三路隔离 | 已完成 | 完整 `diagnostics` 现在只进入专用日志；模型消息使用 `_ProtocolRepairFeedback` 的安全投影；停滞判断使用 `_RepairSemanticSignature` |
| 6 | 迁移其它 `consume_repair()` 调用点，只传稳定语义签名 | 已完成 | 已重新检索全部调用点；零/多 Tool、缺失 ID、非对象根、控制 Tool 校验、Interaction、未知 Tool、公共外壳、受控目标字段和 Runtime repair 均已显式构造稳定签名 |
| 7 | 人工走查日志边界、消息协议、预算行为和 Handler 前阻断 | 已完成 | 走查时进一步把 `_protocol_repair_message()` 的参数收紧为 `_ProtocolRepairFeedback`；零/多 Tool 和缺失 ID 也改用安全摘要；确认损坏分支仍在参数解析和 Handler 前结束 |
| 8 | 做差异和静态格式检查，完成本文的最终交接信息 | 已完成 | 目标文件 `ruff check` 通过；机械格式化后 `ruff format --check` 通过；Python 差异和未跟踪本文的 no-index 空白检查均通过；按要求没有运行测试 |

每完成一个步骤，必须立即更新本表和第 8、9 节，不能等到所有代码写完后一次性补记。

## 8. 已经完成的工作

1. 已完整阅读
   `business/docs/development-standards/TOOL_CALL_RELIABILITY_GUIDE.md`，确认方案符合以下
   强制边界：完整诊断与模型历史分离；停滞指纹只使用稳定语义；坏 arguments 不得成为
   可执行输入。
2. 已核对 `debug.log` 对应事故，确认三次 arguments 相同、随机 Tool Call ID 不同，当前
   指纹因此变化。
3. 已核对 `services/agent.py`：
   - `_invalid_tool_call_diagnostic()` 正确保留完整现场；
   - `invalid_tool_calls` 分支错误地把完整现场发送给模型；
   - `consume_repair()` 错误地接受任意 payload；
   - `_validation_repair_signature()` 已有局部稳定投影思路，但需要改成统一强类型并排序。
4. 已检查工作树，确认存在大量其它任务的改动；本任务不会触碰它们。
5. 已创建本文并写入完整实施计划。
6. 已在 `services/agent.py` 增加损坏 JSON 的模型安全反馈边界：
   - `_InvalidToolJsonFeedbackItem` 只允许 Tool 名、语法类别、位置和根必填字段；
   - `_ProtocolRepairFeedback` 统一覆盖损坏 JSON、零/多 Tool Call 和缺失 ID，固定允许的
     摘要、修正动作、说明和重复错误提示，并使用 `extra="forbid"`；
   - `_invalid_tool_json_syntax_code()` 将异常正文保守归类，不尝试修补或执行；
   - `_invalid_tool_json_repair_feedback()` 只从完整诊断读取必要结构信息，并从实际绑定
     Schema 提取根 `required` 字段；
   - 多个损坏 Tool Call 会按稳定字段排序；原始 arguments、ID、adapter error 和完整 JSON
     文档没有进入安全反馈 Model。
7. 已增加统一的稳定停滞身份：
   - `_RepairErrorIdentity` 只允许 Tool 名、path、错误码和修正动作；
   - `_RepairSemanticSignature` 只允许稳定错误集合、稳定路径和 Runtime fingerprint；
   - Model 校验要求 `tool_names`、`errors`、`stable_paths` 使用规范排序；
   - `_repair_semantic_signature()` 统一排序但保留重复项；
   - `_invalid_tool_json_repair_signature()` 明确排除 JSON 的精确位置；
   - `_validation_repair_signature()` 已改为返回强类型签名，并准备接收真实 Tool 名；
   - `consume_repair()` 不再接受任意 payload。
8. 已迁移 `ai_message.invalid_tool_calls` 核心分支：
   - 完整诊断、模型安全反馈和语义签名使用三个不同变量；
   - 修正 `SystemMessage` 不再包含 `diagnostics`、原始 arguments、Tool Call ID、adapter
     error 或完整 JSON 文档；
   - `service_agent_invalid_tool_json` 继续记录完整现场，并新增安全反馈、语义签名、连续
     同错次数和本轮反馈是否真的发送；
   - 第二次相同语义错误将能触发 `repair_feedback()` 的重复错误升级说明；
   - 预算耗尽时，安全反馈只写日志说明停止原因，不会再次发给模型。
9. 已迁移其余全部 `consume_repair()` 调用点：
   - 零 Tool Call 和多个 Tool Call 使用稳定错误码、排序后的 Tool 名和固定修正动作；
   - 缺少 Tool Call ID 不再把原始调用用于哈希；
   - arguments 根不是 JSON object 不再把被拒绝原值和完整 Schema 用于哈希；
   - 所有 Pydantic 修正都使用带真实 Tool 名、并按 `path + code + required_action` 排序的
     `_validation_repair_signature()`；
   - `no_action_after_execution`、未知 Tool 和受控目标字段都显式声明稳定错误码与修正动作；
   - Interaction 和普通 Capability 的 Runtime repair 继续使用 Runtime 已生成的稳定
     fingerprint，同时加入当前 Tool 名；
   - 重新执行源码检索后，所有 `consume_repair()` 调用都传入
     `_RepairSemanticSignature`，没有剩余完整 payload 调用。
10. 已完成人工边界走查，并根据走查结果补强接口：
    - `_protocol_repair_message()` 现在只接受 `_ProtocolRepairFeedback`，不再接受任意
      `Mapping`；
    - 新增 `protocol_repair_feedback()`，给重复错误增加升级说明后，再次通过封闭 Model
      校验，防止以后新增的日志字段进入 `SystemMessage`；
    - 零/多 Tool Call 不再把 `rejected_tool_calls` 和普通文本回显给模型；缺失 ID 不再把
      完整原始调用回显给模型；这些现场仍由 `log_tool_rejection()` 完整记录；
    - 未知、空白或模型自由生成的 Tool 名不会进入 SystemMessage 或停滞指纹，而是使用
      固定标记或省略；真实原名仍保留在完整模型响应和拒绝日志中；
    - `invalid_tool_calls` 分支仍在 JSON 参数解析、Pydantic、Runtime 和 Handler 之前直接
     修正或失败，损坏 arguments 没有新增任何可执行路径；
    - 总修正预算、连续第三次停止、第二次升级提示和 Tool Call 总量限制的判断顺序均未改。
11. 已完成静态检查和交接收尾：
    - `backend/.venv/bin/ruff check business/src/business_platform/services/agent.py` 通过；
    - 首次 `ruff format --check` 只报告目标 Python 文件需要换行，随后只对该文件执行机械
      格式化，再次检查显示 `1 file already formatted`；
    - `git diff --check` 对目标 Python 文件没有报告空白错误；本文是新建未跟踪文件，另用
      `git diff --no-index --check /dev/null <本文>` 检查，也没有报告空白错误；
    - 重新检索确认 `_protocol_repair_message()` 的三个调用都传入
      `_ProtocolRepairFeedback`，15 个 `consume_repair()` 调用都传入强类型稳定签名；
    - 没有新增或修改测试代码，也没有运行任何测试；
    - 没有修改版本号、数据库、其它文档、DeerFlow、LangChain 或 LangGraph。

## 9. 还要完成的工作

本次用户要求范围内已经没有未完成的代码或文档工作。

由于用户明确要求不做测试，下面内容只作为以后获得单独授权后的可选验证，不属于本次待办：

1. 用固定假模型构造两次正文相同、Tool Call ID 不同的 `invalid_tool_calls`，确认日志中的
   semantic fingerprint 相同，连续次数从 1 变为 2；
2. 检查第二轮实际发给模型的 `SystemMessage`，确认不含原始 arguments、随机 ID、adapter
   error、完整 JSON 文档和客户业务原值；
3. 构造第三次同类错误，确认 Runtime 不再调用模型，并返回
   `invalid_tool_calls_stalled_or_exhausted`；
4. 用真实 DeepSeek Provider 重新执行原保险对话，观察首次 JSON 成功率、修正消息长度和
   是否仍会重复生成同类错误；真实模型具有随机性，这一步不能代替确定性回归测试；
5. 如果以后允许增加测试，优先建立 `ServiceAgent` 通用协议单元测试，不要把此问题只写进
   保险方案端到端测试。

## 10. 中断后的接手顺序

如果后续开发者要继续做动态验证或处理新的协议问题，按下面顺序接手：

1. 阅读本文第 2、5、7、8、9 节，确认最新状态；
2. 执行 `git status --short`，只识别现场，不要还原任何用户改动；
3. 阅读 `business/src/business_platform/services/agent.py` 的这些入口：
   - `_protocol_repair_message()`；
   - `_invalid_tool_call_diagnostic()`；
   - `_fingerprint()`；
   - `_validation_repair_signature()`；
   - `ServiceAgent.run()` 内的 `consume_repair()`、`repair_feedback()`；
   - `ai_message.invalid_tool_calls` 分支；
4. 用 `rg -n "consume_repair\\("` 重新确认是否还有未迁移调用点；
5. 本文当前步骤已经全部完成；新工作应新增日期和独立步骤，不要把已完成项改回进行中；
6. 不要修改或运行测试，不要更新任何版本号，不要修改其它文档；
7. 最后只做人工走查、`git diff --check`、目标文件的 lint/format check；如果环境中的静态
   工具会执行项目代码或测试，则跳过并在本文说明。

## 11. 完成判定

只有同时满足下面条件，代码工作才算完成：

- 完整坏 JSON 仍可从专用日志重建；
- 模型修正消息不再包含完整坏 JSON、随机 Tool Call ID、adapter error 或客户原值；
- `consume_repair()` 无法再接收任意完整 payload；
- 相同语义、不同随机 Tool Call ID 得到相同语义指纹；
- 所有现有修正调用点都显式构造稳定签名；
- 连续同错升级和总修正预算语义没有改变；
- 损坏 arguments 仍不会进入 Handler；
- 没有修改测试、版本号、数据库、DeerFlow、LangChain 或 LangGraph；
- 本文已经更新为最终状态，并清楚记录没有执行测试。

以上完成条件均已通过源码走查和静态检查核对。由于本次禁止运行测试，“相同语义得到相同
指纹”和“第三次停止”尚未通过动态执行证明；代码层的依据是随机字段没有出现在
`_RepairSemanticSignature`，且 `consume_repair()` 原有计数和停止条件没有改变。后续接手者
不得把这项静态结论写成已经完成真实 Provider 验证。
