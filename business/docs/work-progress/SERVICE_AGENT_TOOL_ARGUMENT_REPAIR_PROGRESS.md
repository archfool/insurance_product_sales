# ServiceAgent Tool 参数生成与修正协议优化进度

## 文档用途

本文档记录 `ServiceAgent` 生成 Capability Tool 参数时的结构约束和失败修正协议优化。
文档是当前工作的进度记录，也是中途换人时的交接说明。接手人不需要先阅读
全部聊天记录，应当能从本文档理解问题、设计决定、已完成工作、剩余步骤和验证限制。

- 当前状态：**代码和文档实施已完成，等待以后单独授权动态验证。**
- 完成日期：2026-08-12。
- 测试限制：本次没有新增、修改或运行任何测试。

## 目的

真实对话测试中，`ServiceAgent` 在回答保费预算 `Workflow Interaction` 时，连续三次生成了
这样的 Capability Tool 参数：

```json
{
  "arguments": {
    "command": {"action": "respond"},
    "reason": "错误的内层 reason"
  },
  "reason": "正确的外层 reason"
}
```

`PlanRecommendationCapabilityInput` 只允许 `command`，因此运行时正确拒绝了内层 `reason`，
并且没有执行 Handler。但返回给模型的错误路径只是 `reason`，没有说清完整位置是
`arguments.reason`，也没有说明外层 `reason` 必须保留。模型虽然读到了错误，却只缩短了
文字，没有删除错误字段，最终耗尽输入修正预算。

本次优化要达到以下目标：

1. 模型在首次生成前，能看到容易理解、不重名、尽可能贴合当前状态的 Tool Schema。
2. 参数被拒绝后，模型能收到绝对路径、JSON Pointer、修正动作、应保留字段、父对象
   允许字段和最小正确结构，而不是模棱两可的 Pydantic 相对路径。
3. 连续生成同一类结构错误时，系统按“错误码 + 绝对路径 + 修正动作”识别停滞，
   不因错误字段文字不同而误认为新问题。
4. 修正用 `ToolMessage` 明确标记为错误，不让模型把“参数被拒绝”误认为“Tool 成功执行”。
5. 运行时仍使用完整 Pydantic `input_model` 作为唯一可信边界；模型侧的 Schema 收窄和
   Provider 严格模式只用于降低首次出错率，不替代服务端校验。

## 已确认的设计决定

### 1. 断代更名 Capability Tool 公共外壳

模型可见字段从：

```json
{"arguments": {}, "reason": "..."}
```

改为：

```json
{"capability_input": {}, "selection_reason": "..."}
```

这样可以避免 Provider 的 `function.arguments`、公共外壳的 `arguments`和业务模型字段在
同一棵结构中反复出现，也避免外层审计理由和内层业务 `reason` 重名。不保留
`arguments` / `reason` 旧字段的兼容解析。

### 2. 统一使用完整路径

模型修正协议使用以完整 Tool 参数为根的路径：

- 人和模型可读的 `path`：`$.capability_input.reason`。
- 程序可稳定处理的 `json_pointer`：`/capability_input/reason`。
- Pydantic 原始相对路径单独保存为 `relative_path`，不再用它直接指导模型。

### 3. 结构化修正操作

每项字段错误增加：

- `required_action`：`add` / `delete` / `replace` / `rebuild`。
- `preserve_paths`：明确列出必须保留的兄弟字段。
- `allowed_fields_at_parent`：父对象实际允许的字段。
- `expected_shape`：从当前 Tool Schema 导出的最小正确结构。

本次 bad case 应明确表达为：删除 `$.capability_input.reason`，保留
`$.selection_reason` 和 `$.capability_input.command`。

### 4. 模型侧 Schema 收窄

`ServiceAgent` 可以根据已经确定的 pending `Workflow Interaction` 收窄当前 Capability Tool
Schema。例如当前只能回答 `premium_budget` 时，模型不需要同时看到 `start`、`cancel`、
`coverage_needs` 等无关分支。收窄只影响模型可见 Schema，运行时仍用完整
`PlanRecommendationCapabilityInput` 校验。

### 5. Provider 严格 Tool Schema 是可选能力

`ServiceAgentDefinition` 增加明确开关。只有部署方确认当前 Provider 支持时才请求
严格 Tool Schema；默认不假设 OpenAI 兼容接口一定支持。无论是否开启，服务端 Pydantic
校验都不能删除。

## 工作分解与当前状态

| 步骤 | 内容 | 状态 | 已完成内容 / 交接说明 |
|---|---|---|---|
| 1 | 建立交接文档，固化目标和设计决定 | 已完成 | 已建立本文档。 |
| 2 | 断代更名 Capability Tool 公共外壳 | 已完成 | `_CapabilityToolEnvelope` 和模型 Schema 已只接受 `capability_input` / `selection_reason`；已同步通用 Prompt、保险 Prompt、Capability description 和内部映射，不解析旧字段。 |
| 3 | 增强错误定位和可执行修正建议 | 已完成 | `ServiceFieldError` 和公共外壳错误均已提供绝对路径、JSON Pointer、相对路径、动作、保留路径、父字段白名单、最小结构及完整原始错误；Runtime 日志继续保存完整现场。 |
| 4 | 改造修正 ToolMessage 和语义停滞指纹 | 已完成 | 所有进入下一模型轮的失败 `ToolMessage` 均由统一函数设置 `status=error`；Capability 输入指纹只看路径、错误码和动作，连续第二次会升级说明，连续第三次或预算耗尽会停止。 |
| 5 | 按当前状态收窄模型可见 Schema | 已完成 | 已增加通用 `model_input_schema_projector` 扩展点；保险方案只在受控 Continuation 精确命中单个待答项时，收窄到对应 `respond`、Interaction kind、Input field 和真实 ID，并清理不可达 `$defs`。 |
| 6 | 增加可选 Provider 严格 Schema 开关 | 已完成 | `ServiceAgentDefinition.strict_tool_schema` 默认关闭；只有显式开启时才向 Provider 传 `strict=True`，保险方案和客户档案当前都明确关闭。 |
| 7 | 更新架构说明和开发约定 | 已完成 | 已更新根 `AGENTS.md`、`business/README.md`、保险领域 README，并在原真实测试总交接文档顶部增加本后续文档链接。 |
| 8 | 静态检查和源码审计 | 已完成 | Ruff 检查通过，8 个代码文件均符合 Ruff 格式，`git diff --check` 通过；已审计旧公共字段引用和失败 ToolMessage 分支。按要求没有新增/修改测试，也没有运行测试或真实模型调用。 |

## 已完成的代码行为

### 首次生成前

1. `ServiceAgent` 只向模型公开 `capability_input` 和 `selection_reason` 两个必填公共字段。
2. Capability description、字段 description、通用服务 Prompt 和两个保险服务 Prompt 都明确
   说明：`selection_reason` 只能在参数根出现一次。
3. `model_input_schema_projector` 是通用扩展点；它只能影响模型看到的 Schema，不能替换
   Runtime 的完整 `input_model` 校验。
4. 保险方案收到可信 `WorkflowInteractionContinuation` 后，只在精确命中一个持久化待答
   快照时收窄 Schema。以保费预算为例，模型只会看到 `respond + input + premium_budget`、
   当前真实 `interaction_id` 和 `AnnualPremiumBudget`，不会再同时看到 start/cancel 等分支。

### 校验失败后

假设模型错误提交：

```json
{
  "capability_input": {
    "command": {"action": "respond"},
    "reason": "错误放进业务对象的选择理由"
  },
  "selection_reason": "回答当前保费预算问题"
}
```

Runtime 会在 Handler、租约和长期 Run 变更前拒绝它。归一化错误会明确表达：

```json
{
  "path": "$.capability_input.reason",
  "json_pointer": "/capability_input/reason",
  "relative_path": "reason",
  "code": "unknown_field",
  "required_action": "delete",
  "preserve_paths": [
    "$.capability_input.command",
    "$.selection_reason"
  ],
  "allowed_fields_at_parent": ["command"],
  "expected_shape": {
    "capability_input": {"command": "<按当前 Tool Schema 选择一个合法分支并填写完整对象>"},
    "selection_reason": "<填写选择该 Capability 和业务 Action 的简短理由>"
  }
}
```

完整 `rejected_arguments`、Pydantic 错误正文、错误明细、输入 Schema、`ServiceRequest`、模型
消息历史和 `AIMessage` 仍会写入业务日志。返回下一轮模型的 `ToolMessage` 使用
`status=error`。如果下一次仍是同一个“路径 + 错误码 + 动作”，第二份反馈会明确要求不要只
改文字、必须执行 `delete`；不会因为 reason 文字变化或 Attempt ID 变化而把它当成新问题。

### Provider 严格模式

`ServiceAgentDefinition.strict_tool_schema` 是显式参数，默认值为 `False`。设置为 `True` 时才
会向 `bind_tools()` 传 `strict=True`。当前 DeepSeek 环境尚未确认支持，因此保险方案和客户
档案服务都明确配置为 `False`；这不影响本地 Pydantic 校验。

## 实际修改文件

- `business/src/business_platform/services/tool_protocol.py`：公共字段名、JSONPath、JSON
  Pointer、Schema 定位、保留字段和最小结构生成。
- `business/src/business_platform/services/models.py`：`ServiceFieldRepairAction`、扩展后的
  `ServiceFieldError` 和 `strict_tool_schema`。
- `business/src/business_platform/services/catalog.py`：通用
  `ServiceCapabilityModelSchemaContext` / `model_input_schema_projector` 装配入口。
- `business/src/business_platform/services/agent.py`：新 Tool 外壳、动态 Schema、统一错误
  `ToolMessage`、重复错误识别、升级反馈和公共外壳完整日志。
- `business/src/business_platform/services/orchestration.py`：业务输入绝对路径、动作、保留字段、
  Schema 白名单、最小结构和语义指纹。
- `business/src/business_platform/verticals/insurance/plan_service.py`：保险方案动态收窄与 v4。
- `business/src/business_platform/verticals/insurance/customer_profile_service.py`：公共协议 Prompt
  与 v4。
- `business/src/business_platform/services/__init__.py`、根 `AGENTS.md`、`business/README.md`、
  保险领域 README 和真实测试总交接文档：公开导出和文档同步。

## 还要做什么

本次授权范围内没有剩余代码步骤。由于用户明确要求“不做测试”，本次没有运行单元测试、
集成测试、真实多轮测试或 DeepSeek 调用。后续如果用户单独授权验证，应先运行现有真实对话
测试，并重点观察：模型首次 Tool 参数、动态收窄后的 Tool Schema、
`service_agent_capability_repair` 中的绝对路径，以及第二次同类错误的升级说明。发现问题时
直接在本文追加新的步骤，不要恢复旧字段或绕过 Pydantic。

## 关键代码位置

- `business/src/business_platform/services/agent.py`
  - `_CapabilityToolEnvelope`：模型 Tool Call 公共外壳。
  - `_tool_schema()`：把 Capability `input_model` 包装成模型可见 Tool Schema。
  - `ServiceAgent.run()`：模型调用、Tool 解析、有界修正和 ToolMessage 回放。
- `business/src/business_platform/services/orchestration.py`
  - `_normalized_validation_fields()`：把 Pydantic 错误转换成稳定修正协议。
  - `_invoke_capability()`：创建 Attempt 后执行完整业务 `input_model` 校验。
- `business/src/business_platform/services/models.py`
  - `ServiceFieldError`：跨 Runtime 和 `ServiceAgent` 传递的字段错误契约。
  - `ServiceAgentDefinition`：模型轮数、修正预算和待增加的严格 Schema 开关。
- `business/src/business_platform/verticals/insurance/plan_service.py`
  - `PlanRecommendationCapabilityInput`：本次 bad case 的业务根模型。
  - `build_insurance_plan_service_registration()`：保险方案 `ServiceAgent` Prompt 和 Capability description。

## 本次工作的限制

1. 不修改 DeerFlow、LangChain 或 LangGraph 源码。
2. 不添加、修改或运行测试。
3. 不做旧 Tool 字段兼容，不做数据库兼容或迁移。
4. 不放宽 Handler 前的 Pydantic 校验，不自动删除模型错误字段后继续执行。
5. 模型修正仍是有界的；新协议用于让每次修正更准确，不是无限重试。

## 断代版本

- 保险方案服务、Primary Capability、TargetPolicy 名称和 ServiceAgent Prompt 已提升到 v4。
- 客户档案服务、全部文档 Capability 和 ServiceAgent Prompt 已提升到 v4，因为它们也使用
  同一套 Capability Tool 公共外壳。
- 不恢复 v3 Tool 参数，不为旧服务实例增加转换逻辑，也没有数据库迁移。

## 中断时如何接手

1. 先阅读“已确认的设计决定”，不要恢复 `arguments` / `reason` 旧外壳。
2. 根据“工作分解与当前状态”中第一个未完成项继续。
3. 每完成一步，立即更新表格状态和“已完成内容”，不要等到全部完成后一次性补写。
4. 只能做静态检查；如果需要真实 DeepSeek 验证，必须等用户后续单独授权。
