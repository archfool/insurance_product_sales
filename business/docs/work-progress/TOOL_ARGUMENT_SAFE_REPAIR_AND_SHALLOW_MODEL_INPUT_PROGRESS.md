# Tool 参数安全修正与浅层模型输入改造进度及交接

## 1. 文档用途

本文记录 2026-08-30 开始的 Tool 参数可靠性改造。改造包含三个彼此相关、但职责不同的部分：

1. `WorkflowAgent` 遇到损坏 Tool JSON 时，不再把坏 JSON 和完整绑定 Schema 交给下一次
   重试模型；
2. 在公共 Service 组件中增加“模型输入 → 权威 Capability 输入”的确定性转换机制，并将
   保险方案 Primary Capability 断代切换到较浅的模型输入；
3. 更新 `TOOL_CALL_RELIABILITY_GUIDE.md`，为模型可见 Tool 入参和返回结果增加可执行的
   JSON 层级约束。

本文既是工作进度，也是中断后的接手说明。接手者应先阅读本文，再阅读：

- `business/docs/development-standards/TOOL_CALL_RELIABILITY_GUIDE.md`；
- `business/docs/work-progress/SERVICE_AGENT_INVALID_TOOL_JSON_REPAIR_PROGRESS.md`；
- `business/docs/work-progress/INSURANCE_PLAN_CUSTOMER_CONTEXT_COMPLETION_NOT_ADVANCING_BUG_HANDOFF.md`。

## 2. 用户目标和明确约束

### 2.1 目标

- 降低复杂 Tool 参数因为固定协议包装过深而生成损坏 JSON 的概率；
- 让 WorkflowAgent 的坏 JSON 修正过程与 ServiceAgent 的安全策略一致；
- 保留完整故障现场，同时避免损坏内容污染下一轮模型上下文；
- 用公共机制保证不同业务的模型输入转换遵守同一套校验、日志和失败关闭规则；
- 给后续新增或修改的 Tool 提供明确的 JSON 层级开发标准。

### 2.2 用户明确要求

1. 必须持续更新本文；每完成一个步骤就记录已做和待做事项；
2. 不添加或修改测试代码；
3. 不运行测试；
4. 采用断代升级，不为保险方案保留旧的深层模型输入回退；
5. 不做数据库前后版本兼容；本次预计不修改数据库；
6. 代码使用详细、通俗的中文注释，注释中的类名、方法名和字段名保持英文原名；
7. 不修改 DeerFlow、LangChain、LangGraph；
8. 不更新 Workflow 或 Service 版本号；
9. 除本文和 `TOOL_CALL_RELIABILITY_GUIDE.md` 外，不修改其它说明文档；
10. “JSON 合法但客户信息没有真正完成补全”是另一项后续工作，本次不能顺手修改其业务
    完成条件。

## 3. 工作区基线和保护要求

开始时工作区已经存在大量未提交改动，其中包括：

- `business/src/business_platform/services/agent.py`；
- `business/src/business_platform/services/models.py`；
- `business/src/business_platform/services/orchestration.py`；
- `business/src/business_platform/verticals/insurance/plan_service.py`；
- `business/docs/development-standards/TOOL_CALL_RELIABILITY_GUIDE.md`；
- 多个保险方案 V14、配置、租约和外部保单快照相关文件。

这些改动属于当前工作区的既有工作，不能回退、覆盖或格式化整份文件。本次只能在当前内容上
做最小增量，并在最终 diff 中逐段核对修改归属。

开始时以下两个公共文件没有工作区修改，可以较清楚地识别本次增量：

- `business/src/business_platform/services/catalog.py`；
- `business/src/business_platform/workflows/agent.py`。

## 4. 已确认的总体设计

### 4.1 不是“只写规范”或“全部写公共组件”二选一

本次采用三层职责：

| 层次 | 职责 |
| --- | --- |
| 公共 Service 组件 | 定义强类型模型输入合同、转换接口、固定执行顺序、双重校验、错误分类、路径映射和日志 |
| 保险方案业务模块 | 定义保险专属浅层模型输入，以及如何用可信 Continuation 组装完整权威输入 |
| 可靠性指南 | 规定使用条件、JSON 层级、禁止事项、评审清单和断代要求 |

只把要求写进文档会导致各业务重复手写转换流程，容易漏掉权威校验、错误映射或失败关闭；把
保险字段写进公共组件又会污染公共层。因此公共层只提供机制，业务层提供领域转换器。

### 4.2 模型输入与权威 Capability 输入分开

当前 `ServiceCapabilityDefinition.input_model` 继续是 Handler 和 Runtime 的权威合同。
新增的模型输入合同只决定 LLM 实际填写的 `capability_input` 形状。

推荐执行顺序：

```text
模型可见 Tool Schema
  ↓
模型生成公共外壳 + 浅层 capability_input
  ↓
模型输入 Model 完整校验
  ↓
领域确定性转换器注入可信字段并组装权威对象
  ↓
ServiceCapabilityDefinition.input_model 再次完整校验
  ↓
TargetPolicy / 主体 / 租约 / Attempt / Handler
```

任何时候都不能因为模型输入已经通过，就跳过权威 `input_model`。

### 4.3 转换器的安全边界

转换器必须：

- 输入是已经通过模型输入 Model 校验的封闭对象；
- 只读取公共 Runtime 提供的可信只读上下文；
- 只做字段包装、路径迁移和可信常量注入；
- 不调用 LLM、数据库、Repository、外部接口或 Handler；
- 不推断新的用户事实，不改变模型已经提交的业务值；
- 返回完整的权威 Capability 输入；
- 声明模型路径与权威路径的映射，使修正消息只引用模型看得到的路径。

转换器自己的异常、Runtime 注入字段失败、或者没有模型路径可对应的权威校验错误，属于系统
实现错误，不能交给 LLM 重试。

### 4.4 与 `model_input_schema_projector` 的关系

保留现有 `model_input_schema_projector`，但调整其输入基础：

- 模型输入 Model 定义浅层基础 Schema；
- `model_input_schema_projector` 根据当前可信状态进一步收窄分支和候选值；
- 转换器处理已经生成的值；
- 三者不能混成一个既改 Schema、又改数据、还执行业务判断的函数。

没有配置转换器的存量 Capability 继续使用权威 `input_model` 作为模型输入，这是公共能力的
正常身份映射，不是保险旧协议兼容。保险方案一旦接入转换器，就不再接受旧的模型侧深层
`command.response.answer.value` 结构，也不做双格式尝试。

## 5. WorkflowAgent 坏 JSON 改造方案

### 5.1 当前问题

`WorkflowAgent._protocol_repair_message()` 当前会把：

- `rejected_invalid_tool_calls`；
- 每个坏调用的完整原始参数；
- `bound_tool_schemas`

写入下一次模型修正 `HumanMessage`。坏 JSON 中可能存在截断、缺括号、Provider 私有标记或
随机 Tool Call ID；把它再次交给模型，会污染修正上下文并增加重复错误概率。

### 5.2 目标行为

损坏 JSON 时：

- 完整 `AIMessage`、完整坏 arguments、完整绑定 Tool Schema 只进入专用诊断日志；
- 模型只看到 `SystemMessage` 形式的稳定安全摘要；
- 摘要只包含当前唯一 Tool 名、规范化语法错误码、是否发生在末尾、根层必填字段和明确的
  `REGENERATE_COMPLETE_ARGUMENTS` 动作；
- 不回放损坏 `AIMessage`，不伪造 `ToolMessage`；
- 不把随机 Tool Call ID、坏 JSON 正文、Provider 异常正文或完整 Schema放进修正消息；
- 停滞指纹只使用稳定 Tool 名、错误码和修正动作，不使用 ID、位置或错误原值。

可解析但 Pydantic 不合法的 Tool Call 仍保留字段级错误、允许字段、`preserve_paths` 和最小
结构；本次不能为了“隐藏坏 JSON”而降低这类有效修正信息。

### 5.3 预计修改位置

- `business/src/business_platform/workflows/agent.py`
  - `WorkflowAgent._protocol_repair_message()`；
  - Workflow 原生无效 Tool JSON 的反馈构造；
  - Workflow 协议停滞指纹；
  - 必要的安全错误码辅助函数。

## 6. 公共模型输入转换机制方案

### 6.1 预计公共类型

最终名称需要结合现有命名确定，但概念上至少需要：

- 模型输入只读上下文：包含当前 Service、Capability、Request、焦点、Invocation、Run、
  pending Interaction 和模型基础 Schema；
- 模型输入转换结果：包含完整权威 `capability_input` 和模型路径到权威路径的稳定前缀映射；
- 模型输入转换器类型：接收已校验模型对象和只读上下文，返回上述结果；
- `ServiceCapabilityBinding` 上成对出现的模型输入 Model 与转换器绑定。

为了避免只配置 Model、不配置转换器，或只配置转换器、不配置 Model，公共装配期必须拒绝
不完整绑定。

### 6.2 公共执行和错误分类

公共 `ServiceAgent` 负责：

1. 从模型输入 Model 生成基础 Schema；
2. 在该基础上调用现有 `model_input_schema_projector`；
3. 先验证模型提交的浅层 `capability_input`；
4. 调用确定性转换器；
5. 再验证权威 `input_model`；
6. 将权威对象传给现有 Runtime；
7. 记录原始 Tool arguments、模型输入、权威输入、转换器身份和路径映射；
8. 将可修正的业务错误映射回模型路径；
9. 对转换器自身错误失败关闭，不进入模型参数修正循环。

公共 Runtime 仍必须进行原有最终 `input_model` 校验，防止 ServiceAgent 与 Runtime 之间的
代码路径绕过权威合同。

### 6.3 预计修改位置

- `business/src/business_platform/services/catalog.py`
  - 新增上下文、转换结果和转换器类型；
  - 扩展 `ServiceCapabilityBinding`；
  - 增加装配期成对校验。
- `business/src/business_platform/services/agent.py`
  - 基础 Schema 选择；
  - 浅层模型输入校验；
  - 确定性转换；
  - 权威复核；
  - 错误路径映射和完整诊断。
- `business/src/business_platform/services/orchestration.py`
  - 原则上保留最终权威校验；只有现有调用合同确实需要区分模型输入和权威输入时才做最小
    修改。

## 7. 保险方案断代接入方案

### 7.1 当前深层结构

模型当前必须生成：

```text
capability_input.command.response.answer.value
```

在受控 Continuation 回答客户信息补全时，模型还要重复填写：

- `command.action=respond`；
- 真实 `interaction_id`；
- `response.kind=input`；
- `answer.field=customer_context_answer`；
- `round_number`。

前四项能由 Runtime 的可信状态确定，不需要模型重复生成。`round_number` 理论上也可以从
Workflow 状态确定，但用户已经把“轮次由 Runtime 控制”归入稍后处理的客户补全语义问题；
本次只把它移到浅层输入，仍不改变它的现有来源和业务语义。

### 7.2 目标浅层结构

保险方案受控客户信息补全时，模型只填写公共 Tool 外壳中的浅层业务字段，例如：

```json
{
  "capability_input": {
    "operation": {
      "action": "respond_customer_context",
      "round_number": 1,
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
  },
  "selection_reason": "正在回答当前客户信息补全问题"
}
```

转换器从可信 Continuation 和 pending Interaction 注入固定外壳，形成现有
`PlanRecommendationCapabilityInput`。本次不改变权威 Capability `input_model`、Handler、
Workflow 定义或版本号。

最终采用一个强类型 `operation` 判别联合：普通 Lifecycle Action 只做
`operation → command` 移动；四种受控 Interaction 回答使用各自的浅层 `respond_*` 分支。
模型侧通用深层 `respond` 已删除，只有内部调用仍可直接提交权威
`RespondPlanInteractionCommand`。这样既保留权威 Handler 合同，也不会给模型留下绕过可信
Continuation、继续生成旧深层回答的入口。

### 7.3 明确不在本次处理的语义问题

本次不修改：

- 空 `CustomerContextAnswerBatch` 是否允许；
- `unresolved_high_risk_paths` 是否全部覆盖；
- `confirm_*` 缺省值是否会降低已有确认状态；
- “确认上述信息”的产品语义；
- 有效回答与 `completed_rounds` 推进的关系。

这些事项已经详细记录在：

`business/docs/work-progress/INSURANCE_PLAN_CUSTOMER_CONTEXT_COMPLETION_NOT_ADVANCING_BUG_HANDOFF.md`

## 8. 可靠性指南修改方案

`TOOL_CALL_RELIABILITY_GUIDE.md` 需要：

1. 增加模型输入合同与权威输入合同分离时的公共转换规则；
2. 定义“模型可见控制包装层级”，默认不得超过 3 层；
3. 说明自然领域对象可以合理嵌套，不能把所有业务 JSON 强制压成三层；
4. 禁止连续的无业务含义单字段包装，例如 `payload.data.result.value`；
5. 要求模型可见 Tool 返回结果同样使用浅层投影；
6. 说明完整内部审计对象可以更深，但不能原样反复进入模型历史；
7. 把层级检查加入设计清单和代码评审清单；
8. 更新已检视范围、文档版本和变更记录；
9. 不要求回溯修改所有现有 Tool，规则先适用于新增和本次修改的 Tool。

建议把文档自身版本从 `2.9` 更新为 `2.10`。这不是 Workflow 或 Service 版本号。

## 9. 分步计划和当前状态

| 步骤 | 工作内容 | 状态 | 完成记录 |
| --- | --- | --- | --- |
| 1 | 阅读强制规范，核对工作区和现有 ServiceAgent/WorkflowAgent/保险方案实现 | 已完成 | 已通读可靠性指南；已确认目标文件和既有脏工作区 |
| 2 | 创建本进度交接文档 | 已完成 | 已写明目标、边界、方案、风险和后续步骤 |
| 3 | 改造 WorkflowAgent 坏 JSON 安全修正和稳定停滞指纹 | 已完成 | 坏 JSON 只向模型返回稳定 SystemMessage；完整现场仍只进专用日志 |
| 4 | 实现公共模型输入转换合同、装配校验和 ServiceAgent 执行链 | 已完成 | 已增加强类型转换合同、双重校验、错误路径映射、失败关闭和完整日志 |
| 5 | 将保险方案受控回复断代切换到浅层模型输入 | 已完成 | 已使用 `operation` 判别联合和四个受控浅层回答分支，可信字段由 Runtime 注入 |
| 6 | 更新 Tool 调用可靠性指南 | 已完成 | 指南已升为 2.10，并加入转换层、三层控制包装、坏 JSON 隔离和保险方案浅层示例 |
| 7 | 逐文件静态复核、检查 diff、更新本文并交接 | 已完成 | 已检查导出、调用链、浅层分支、版本号、冲突标记和 diff；未运行测试 |

## 10. 风险和复核重点

### 10.1 消息历史协议风险

WorkflowAgent 修正消息不能留下带 ID 但没有配对 `ToolMessage` 的 `AIMessage`。完整坏响应只
进日志，修正模型看到独立 `SystemMessage`。

### 10.2 权限扩大风险

浅层模型输入只能减少模型填写内容，不能绕过：

- `TargetPolicy`；
- 主体解析；
- Interaction 当前状态；
- Invocation/Run 归属；
- 租约和并发；
- Handler 前权威 `input_model` 校验。

### 10.3 错误路径错位风险

权威输入可能位于 `command.response.answer.value`，模型只看到浅层字段。可修正错误必须映射
回浅层路径；无法映射的错误不能假装成模型参数错误。

### 10.4 存量工作覆盖风险

目标文件已有其它未提交修改。禁止整文件替换、自动格式化全仓或使用会覆盖用户改动的 Git
命令。每次只用小范围 `apply_patch`，并在最后查看本次相关 diff。

### 10.5 缺少动态验证的风险

用户明确要求不修改测试代码且不运行测试。因此本次只能通过源码阅读、局部语法和 diff
静态复核降低风险。最终交接必须明确“未运行测试”，不能把静态复核描述为测试通过。

## 11. 中断后接手步骤

如果工作中断，接手者按下面顺序继续：

1. 查看第 9 节步骤状态，先完成第一个“进行中”或“待开始”步骤；
2. 运行 `git status --short`，确认没有回退既有工作区改动；
3. 阅读目标文件当前内容和本文件最后一次完成记录；
4. 只使用 `apply_patch` 做局部修改；
5. 每完成一个步骤，立即更新第 9 节状态，并在第 12 节追加具体变更；
6. 不修改或运行测试；
7. 不改 DeerFlow、LangChain、LangGraph 和版本号；
8. 最终逐项核对第 10 节风险，明确尚未验证的内容。

## 12. 实际完成记录

### 2026-08-30：步骤 1、2 完成

已经完成：

- 通读 `TOOL_CALL_RELIABILITY_GUIDE.md`；
- 核对根 `AGENTS.md` 的强制业务开发要求；
- 查看工作区状态，确认存在大量既有未提交修改；
- 定位 `WorkflowAgent._protocol_repair_message()`、ServiceAgent 安全坏 JSON 反馈、
  `ServiceCapabilityBinding`、`model_input_schema_projector` 和保险方案动态 Schema；
- 与用户确认公共机制、业务转换器、规范三层职责；
- 创建本文。

还要完成：

- 步骤 3～7 的代码、规范和交接更新；
- 最终说明未运行测试。

### 2026-08-30：步骤 3 完成

已经完成：

- `WorkflowAgent._protocol_repair_message()` 现在区分“JSON 已损坏”和“JSON 可解析但字段
  合同失败”两类错误；
- 损坏 JSON 分支改为独立 `SystemMessage`，不再包含原始 arguments、完整
  `AIMessage`、随机 Tool Call ID、Provider 错误正文或完整 Tool Schema；
- 新增稳定语法分类，包括末尾截断、缺逗号、缺冒号、字符串未闭合等有限类别；
- 从本轮实际绑定 Schema 中只提取根层必填形状，避免在修正消息中重复整份深层 Schema；
- Workflow Skill、LLM Dispatch 和 LLM Subworkflow 共用同一安全反馈分支；
- 坏 JSON 的停滞指纹只使用当前唯一 Tool 名、稳定语法类别和固定重建动作，不再受随机 ID、
  字符位置、参数长度和坏 JSON 正文扰动；
- 可解析的 Pydantic 字段错误仍沿用原有详细字段路径、允许字段和修正动作，没有被本次安全
  摘要削弱；
- `workflow_agent_damaged_tool_json` 仍保留完整坏 JSON、模型消息、完整响应和实际绑定
  Schema，排障现场没有丢失。

本步骤没有修改 Workflow、Skill 或 Service 版本，没有修改测试，也没有运行测试。

还要完成：

- 步骤 4：公共模型输入转换机制；
- 步骤 5：保险方案浅层输入；
- 步骤 6：可靠性指南；
- 步骤 7：最终静态复核和交接。

### 2026-08-30：步骤 4 完成

已经完成：

- 在 `services/catalog.py` 增加 `ServiceCapabilityModelInputContext`、
  `ServiceCapabilityModelInputConversion`、`ServiceCapabilityModelInputPathMapping` 和
  `ServiceCapabilityModelInputAdapter`；这些类型把模型合同、可信状态、完整权威输入、
  路径映射和 Runtime 控制字段分别表达清楚；
- `ServiceCapabilityBinding` 现在可以成对绑定 `model_input_model` 与
  `model_input_adapter`，少配任意一项都会在装配时失败；没有绑定转换器的 Capability
  仍使用权威 `input_model` 作为正常的身份映射；
- `ServiceCatalog.seal()` 会分别审计权威输入、模型输入和成功输出，浅层模型合同不能用来
  掩盖一个开放的权威对象；
- `ServiceAgent` 的 Tool Schema 和动态 `model_input_schema_projector` 改为以真实
  `model_input_model` 为基础；Service Confirmation 的精确参数比对会先做同一确定性转换，
  不会因为模型协议变浅而无法匹配已批准参数；
- `VerticalServiceRuntime` 在创建 `ServiceCapabilityAttempt` 后，先校验模型输入，再重新
  读取当前 Service 状态并执行同步转换器，最后仍用
  `ServiceCapabilityDefinition.input_model` 复核权威对象；
- 内部调用和确定性 Rule 已经提交权威输入，不经过只为 LLM 服务的转换器，避免内部调用方
  被迫改成模型专用格式；
- 转换结果必须使用封闭的数据类，路径集合必须是合法 tuple，Runtime 控制路径不能使用空
  根路径；转换器返回 awaitable、错误类型、无法映射的权威错误或 Runtime 注入字段校验失败
  时，都在 Handler 前失败关闭；
- 能由模型修改的权威校验错误会映射回模型实际看到的浅层路径。判别联合和 Model Validator
  写入 Pydantic `loc` 的虚拟分支名不会被误报成真实 JSON 字段；
- 成功转换日志同时保留原始模型输入和规范化权威输入。失败日志还保留 Service Request、
  当前 Invocation、转换器身份、路径声明和原始异常；下一次模型修正只回放模型侧被拒绝
  arguments，不再额外附上一份可复制的深层权威对象。

本步骤没有修改数据库、DeerFlow、LangChain、LangGraph、测试代码或任何版本号，也没有运行
测试。

### 2026-08-30：步骤 5 完成

已经完成：

- 在 `insurance/plan_service.py` 增加 `PlanRecommendationModelInput`，模型输入固定使用
  `capability_input.operation`；权威 `PlanRecommendationCapabilityInput.command`、
  Handler、TargetPolicy 和 Workflow 输入保持不变；
- 普通 `start/status/interactions/advance/suspend/resume/cancel` Action 直接从 `operation`
  确定性移动到权威 `command`；模型侧不再保留通用深层 `respond`，回答待答项只能使用当前
  Continuation 收窄出的四个浅层 `respond_*`，也没有旧的模型侧 `command` 回退；
- 对可信 Workflow Continuation 增加 `respond_customer_context`、
  `respond_confirmation`、`respond_review` 和 `respond_selection` 四个浅层分支；
- Schema 投影器和转换器共用 `_controlled_plan_interaction()`，都按真实
  `capability_run_id + workflow_task_id + workflow_interaction_ids` 唯一定位当前待答项；两边
  不会各自选择不同 Interaction；
- 受控回答由 Runtime 注入权威 `action=respond`、真实 `interaction_id`、`response.kind`
  和 Input `answer.field`。这些路径被明确标为 Runtime 控制字段，模型不能猜测，也不能在
  后置错误中被要求修改；
- 客户信息补全的模型控制包装从
  `capability_input.command.response.answer.value` 降为
  `capability_input.operation`。`member_updates` 等自然领域对象仍保持原有强类型结构，没有
  为追求数字层级而压平成含义不清的键值表；
- 按已确认边界，`round_number` 本次仍由模型提交，只是移动到 `operation`。空回答、确认
  覆盖和实际轮次推进仍留给后续“合法 JSON 但没有完成补全”任务；
- Capability description 和 `ServiceAgent` Prompt 已改用浅层结构，并给出一份只说明层级
  的最小示例；Service、Capability 和 Prompt 版本号均未修改。

本步骤没有修改测试代码，也没有运行测试。

还要完成：

- 步骤 6：更新 `TOOL_CALL_RELIABILITY_GUIDE.md`；
- 步骤 7：按文件做最终静态复核，检查版本号、文档范围和工作区差异，并完成交接。

### 2026-08-30：步骤 6 完成

已经完成：

- 将 `TOOL_CALL_RELIABILITY_GUIDE.md` 的文档版本从 2.9 更新到 2.10，未修改任何 Workflow、
  Service、Capability 或 Prompt 版本；
- 说明 `ServiceCapabilityDefinition.input_model` 始终是 Handler 前唯一权威合同，独立
  `model_input_model` 只负责 LLM 实际填写的浅层协议；
- 增加公共确定性转换层的 11 项规则，包括成对装配、Attempt 后执行、最新可信状态、同步且
  无副作用、双重校验、内部调用继续使用权威输入、路径映射、Runtime 控制路径、失败关闭、
  完整日志和断代无回退；
- 为 Tool 入参和模型可见返回增加可计算的“控制包装”标准：从 JSON 根开始计数，默认不超过
  三层；超过时必须说明每层业务含义并单独评审；
- 明确三层限制不强迫自然领域对象扁平化，禁止用 JSON 字符串、任意字典或平行数组替代
  `member_updates`、保障需求、产品条款等强类型对象；
- 明确完整审计快照和外部响应可以更深，但只能留在 artifact、Repository 或日志，进入模型
  历史前必须做任务相关投影；
- 明确损坏 JSON 的完整原文、`AIMessage`、Tool Schema 和消息历史只进入诊断日志，下一轮
  模型只接收稳定语法摘要和从根重新生成的动作；
- 更新保险方案示例为 `capability_input.operation.respond_customer_context`，不再让示例要求
  模型填写真实 Interaction ID 和深层固定回答外壳；
- 将转换层、控制包装、坏 JSON 隔离加入合同检查、失败检查、反模式、开发前清单、代码评审
  清单、实现参考、已检视范围和变更记录；
- 明确本层级规则先约束新增和本次修改的 Tool，不要求一次回溯改完所有存量模块。

本步骤只修改了用户指定的可靠性指南和本文，没有修改其它说明文档，也没有运行测试。

还要完成：

- 步骤 7：最终静态复核代码引用、路径映射、版本号、文档链接和相关 diff；
- 更新本文最终交接状态，并明确没有动态测试证据。

### 2026-08-31：中断恢复和步骤 7 完成

中断恢复检查：

- 重新查看 `git status --short` 和 `git diff --stat`，确认工作区仍有开始任务前就存在的大量
  未提交改动；没有回退或覆盖这些改动；
- 中断前最后一次 `apply_patch` 因上下文不匹配整体失败，没有留下半份修改；恢复后按当前
  文件精确定位并重新提交了所需的小范围补丁；
- 中断时没有构建、测试或后台命令仍在运行，不需要重启任何命令；
- 进度表确认步骤 1～6 已完成，因此没有重复阅读、重写或重新执行这些步骤，只继续步骤 7。

最终静态复核已经完成：

- 核对 `ServiceCapabilityModelInputAdapter`、`ServiceCapabilityModelInputContext`、
  `ServiceCapabilityModelInputConversion` 和 `ServiceCapabilityModelInputPathMapping` 已从
  `business_platform.services` 公共入口完整导出；
- 核对 Tool 基础 Schema 和动态 Schema 投影都使用 `model_input_json_schema()`；没有转换器
  的 Capability 仍使用权威 `input_model`，保险方案使用独立浅层 Model；
- 核对 Runtime 只在 `ServiceRoutingSource.AI + for_agent=True` 时执行模型输入转换；Rule 和
  Internal 调用继续提交权威输入；
- 核对转换顺序为：创建 Attempt、模型输入校验、重新加载可信状态、同步转换、权威
  `input_model` 复核、TargetPolicy、主体/Interaction/租约复核、Handler；
- 转换失败日志现在同时保留原始模型输入、Capability Tool Call、模型和权威 Schema、完整
  Service Request、当前 Invocation、转换时实际读取的 Focus/Invocation/Run/待答项快照、
  转换器身份和异常；
- 核对模型错误路径使用最长权威前缀映射回浅层路径；Runtime 控制路径、空根控制路径和无法
  映射路径都不会伪装成模型可修正错误；
- 核对 WorkflowAgent 损坏 JSON 修正消息不包含坏 arguments、原始 `AIMessage`、随机 Tool
  Call ID、模型报告的任意 Tool 名、Provider 正文、字符位置或完整 Schema；完整数据仍在
  `workflow_agent_damaged_tool_json`；
- 核对 Workflow Skill、LLM Dispatch 和 LLM Subworkflow 两条协议循环都使用新的稳定坏
  JSON 指纹和安全修正消息；
- 核对保险模型联合已经删除通用深层 `respond`。模型在无可信 Continuation 时只能看到
  `start/status/interactions/advance/suspend/resume/cancel`；有可信 Continuation 时只看到
  与当前 Interaction 类型对应的一个 `respond_*`；
- 权威 `RespondPlanInteractionCommand` 仍保留，用于转换后的完整对象、TargetPolicy、Handler
  和 Internal 调用。这不是旧模型协议兼容入口；
- 核对保险方案 Service/Capability 当前版本仍为 `9`，Prompt 版本仍为
  `insurance-plan-service-agent-v8`；本次没有修改任何这些版本常量；
- 核对可靠性指南版本为 2.10，日期为 2026-08-30，文档链接和变更记录完整；
- `git diff --check` 返回成功；目标代码和文档没有未合并冲突标记。

本次实际涉及的实现和指定文档：

- `business/src/business_platform/workflows/agent.py`；
- `business/src/business_platform/services/catalog.py`；
- `business/src/business_platform/services/__init__.py`；
- `business/src/business_platform/services/agent.py`；
- `business/src/business_platform/services/orchestration.py`；
- `business/src/business_platform/verticals/insurance/plan_service.py`；
- `business/docs/development-standards/TOOL_CALL_RELIABILITY_GUIDE.md`；
- 本文。

验证边界和后续事项：

- 按用户要求，没有添加或修改测试代码，没有运行测试、构建、Lint、模块导入或真实模型调用；
- `business/tests/test_plan_recommendation_workflow.py` 在本任务开始前已经处于修改状态，本次没有
  触碰；工作区其它业务、架构、DeerFlow Adapter、配置和 V14 文件改动同样属于既有工作；
- 本任务的代码和文档工作已经完成，没有遗留实现步骤；
- 后续如获准验证，应优先覆盖浅层 Schema 投影、四种 `respond_*` 转换、权威错误路径映射、
  Runtime 控制字段失败关闭，以及 WorkflowAgent 连续损坏 JSON 的安全重试；
- “JSON 合法但实际上没有完成客户信息补全”仍是独立 Bug，继续以
  `INSURANCE_PLAN_CUSTOMER_CONTEXT_COMPLETION_NOT_ADVANCING_BUG_HANDOFF.md` 为交接入口，
  本次没有改变它的业务完成条件。
