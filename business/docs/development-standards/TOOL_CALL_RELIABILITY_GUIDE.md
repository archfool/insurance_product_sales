# Tool 调用可靠性开发指南

| 项目 | 内容 |
| --- | --- |
| 状态 | 已生效，已完成业务 Tool 早期完整方案的第二轮逐项验收 |
| 版本 | 2.10 |
| 最近更新 | 2026-08-30 |
| 主要适用范围 | `business/` 内由 LLM 选择、填参或消费结果的 Tool、Service Capability、Workflow Tool 和业务 Adapter |
| 当前验证基础 | `ServiceAgent`（含模型输入到权威输入的确定性转换、Request Receipt/Invocation 租约续租）、Workflow Skill/Dispatch/Subworkflow（含坏 JSON 安全修正与确定性 Input Mapper）、AI Evaluator、保险方案与教学服务的静态全量检视，以及保险方案真实对话故障 |
| 后续工作 | 依照项目测试安排做动态验证；发现新的跨业务规律时继续修订 |

## 1. 为什么需要这份指南

Tool 调用能否成功，不只取决于模型能力。下面任何一处设计不清楚，都可能让能力足够的模型
反复生成错误参数：

- Python Model 和实际展示给模型的 Schema 不一致；
- 同一层级或不同层级反复使用 `arguments`、`data`、`reason` 等容易混淆的字段名；
- Prompt 要求模型填写某个字段，但 Pydantic Model 又禁止该字段；
- Tool description 只写“用于处理业务”，没有说明适用状态、约束和副作用；
- 校验失败后只返回 Pydantic 的简短报错，没有告诉模型应当删除、增加还是替换什么；
- 每轮报错文字略有不同，系统误以为模型在进步，实际却一直重复同一种错误；
- Handler 已经执行了写操作，系统仍把异常当成普通参数错误自动重试；
- 普通推理文本被当成成功结果，真实 Tool 从未执行；
- 日志只有一句异常摘要，无法还原模型当时看到的消息、Schema 和原始 arguments。

本指南的目标不是依靠更长的 Prompt “劝模型听话”，而是让 Tool 合同、模型可见信息、运行时
校验、失败修正、执行结果和诊断日志形成一条一致、可核对的链路。

## 2. 什么时候必须阅读

只要本次工作包含下列任一项，就必须在设计代码前阅读本指南：

- 新增、删除或修改 LLM 可以调用的 Tool；
- 修改 Pydantic `input_model`、`output_model`、JSON Schema 或 Tool 公共外壳；
- 修改 Tool description、字段 description、Agent Prompt 或 Tool 示例；
- 增加动态 Schema 收窄、结构化输出或 Provider 严格 Schema；
- 修改参数解析、输入校验、错误分类、有界修正或模型重试；
- 修改 Tool 成功、无操作、等待用户、失败等结果语义；
- 修改 Interaction ID、Run ID、Continuation 或其它受控状态的传递；
- 修改 Tool 调用相关日志、监控、回放或故障分析能力；
- 将已有 Python 函数、Workflow、记忆模块或外部服务暴露给 Agent。

纯粹的内部确定性函数如果不会被模型直接选择、填参或消费结果，可以不套用完整协议，但仍应
参考本指南中的类型化边界、执行安全和日志规则。

## 3. 规则级别

- **必须 / 禁止**：可靠性底线。偏离会造成错误执行、状态串联、重复副作用或无法排查的风险。
- **应当 / 不应当**：经过当前实现验证的默认做法。存在更合适的方案时可以调整，但要说明
  理由并验证等价的安全性。
- **可以**：扩展点或按 Provider、业务复杂度选择的能力。

本指南不是不可修改的“金科玉律”。新证据证明某项规则不准确时，应先区分是实现偏差、适用
范围变化，还是规则本身需要修订，然后同时更新代码、规范和变更记录。

## 4. 先看清整条调用链

一个业务 Tool 的可靠调用通常经过下面这些层级：

```mermaid
flowchart TD
    U["用户原话"] --> L["Lead Agent：只选择垂直服务"]
    L --> S["ServiceAgent：选择 Capability 并生成业务参数"]
    S --> M["模型可见的 Tool Schema、description 和当前状态"]
    M --> C["模型生成 Tool Call"]
    C --> J{"JSON 和公共外壳是否合法"}
    J -- "否" --> R["结构化 REPAIR_REQUIRED"]
    J -- "是" --> V{"完整 input_model 与当前状态是否合法"}
    V -- "可修正且尚未执行" --> R
    R -->|"有界修正"| M
    V -- "合法" --> P["TargetPolicy、权限、租约和并发复核"]
    P --> H["Handler / Workflow 执行"]
    H --> O["类型化结果、Interaction 或明确失败"]
    O --> T["ToolMessage.content + artifact + status"]
    C -. "完整现场" .-> D["结构化诊断日志"]
    V -. "完整现场" .-> D
    H -. "执行及副作用证据" .-> D
```

每层只承担自己的职责：

| 层级 | 负责什么 | 不应承担什么 |
| --- | --- | --- |
| Lead Agent | 理解用户意图，选择垂直服务，传递用户原话 | 组装复杂领域对象、猜业务 ID、代替服务处理 Workflow 状态 |
| ServiceAgent | 在服务内部选择 Capability，按 Schema 生成结构化业务参数 | 绕过运行时校验、把普通推理文字伪装成执行结果 |
| Tool Schema 与 description | 告诉模型当前可填字段、结构、用途和关键约束 | 代替权限、并发、业务状态校验 |
| Runtime | 解析、完整校验、分类错误、控制修正预算和执行顺序 | 根据模型解释放宽既定数据约束 |
| TargetPolicy / 状态层 | 确认真实实例、Run、Interaction 和当前是否可执行 | 让模型猜测或伪造受控定位信息 |
| Handler / Workflow | 执行业务逻辑和外部操作，返回类型化结果 | 把输入协议错误留到写操作之后才发现 |
| Adapter | 在 Agent 框架与业务服务之间转换公开消息和可信元数据 | 复制业务决策，或依靠自由文本保存受控状态 |

这张职责表是后续所有规则的基础。某一层“顺手”接管其它层的工作，短期可能少写代码，长期
通常会形成重复 Schema、错误状态或无法判断是否已经产生副作用的问题。

## 5. 核心原则

### 5.1 结构约束必须只有一个权威来源

Handler 真正接收和执行的业务结构只能有一份权威合同。在当前业务代码中，它通常是 Pydantic
`input_model`。模型可见 Schema 默认也由它生成；只有按 5.4.1 配置确定性浅层转换时，模型
Schema 才由独立的 `model_input_model` 生成，但后者不能取代权威执行合同。

必须做到：

- 嵌套业务对象使用明确的 Pydantic Model，不能用无约束的 `dict[str, Any]` 代替；
- 需要拒绝未知字段的输入边界使用 `extra="forbid"`；
- 必填、可选、数值范围、枚举、字符串长度和跨字段关系写进 Model；
- Handler 只接收已经通过完整 Model 校验的对象；
- 没有模型输入转换器时，Tool Schema 从该权威 Model 生成，不能再手写一份看起来相同的
  字段树；
- 修改 Model 时，同步核对 description、Prompt、示例、错误反馈和测试。

禁止出现下面这种三方冲突：

1. Prompt 要求填写 `model_inference`；
2. Pydantic Schema 不接受 `model_inference`；
3. Handler 又禁止调用方填写另一个仍显示在 Schema 中的系统字段。

这种冲突不是“模型不够聪明”，而是系统给出了互相矛盾的合同。应先统一合同，再评估模型。

如果权威 Capability 输入为了内部调用、审计或 Handler 复用必须保留较深结构，可以另外定义
一份封闭的 `model_input_model`。这不表示出现了两个执行权威：

- `ServiceCapabilityDefinition.input_model` 始终是 Handler 前唯一的权威输入合同；
- `model_input_model` 只定义 LLM 实际填写什么；
- 两者之间必须由公共 Runtime 管理的确定性转换器连接；
- Tool Schema 必须从 `model_input_model` 生成，转换结果仍必须通过权威 `input_model`；
- 禁止手写两份相似 Schema 后依靠人工保持同步。

具体转换规则见 5.4.1。

### 5.2 业务联合类型应使用明确判别字段

当一个 Tool 支持多种 Action 或多种回答时，应当使用判别联合，让结构和状态一一对应。例如：

- 模型侧 `operation.action = "start" | "respond_customer_context" | "status"`；
- 权威侧 `command.action = "start" | "respond" | "status"`；
- `response.kind = "input" | "confirmation" | "review" | "selection"`；
- 权威回答侧 `answer.field = "customer_context_answer" | ...`。

每个分支只保留该分支合法的字段。不要设计成十几个全部可选的字段，再依靠 Prompt 说明
“选择 A 时不要填 B”。后者会产生大量结构上可表达、业务上却非法的组合。

### 5.3 区分四类输入所有权

设计每个字段前，必须先确定由谁提供：

| 字段类别 | 来源 | 设计要求 |
| --- | --- | --- |
| 用户事实 | 用户原话，经 ServiceAgent 结构化 | 必须能追溯用户依据，不能让 Lead Agent 擅自推断复杂对象 |
| 模型判断 | ServiceAgent 或领域 Agent | 明确标注判断性质，并由业务规则复核 |
| 运行时受控字段 | Repository、Continuation、登录上下文 | 能由系统绑定就不要让模型填写；必须在执行前复核 |
| 服务端派生字段 | Handler 根据可信输入计算 | 不出现在模型输入 Schema，避免伪造和前后不一致 |

`interaction_id`、`run_id`、`owner_id`、`scope_id`、档案版本、租约和内部审计字段通常属于
运行时受控字段。模型不应从对话历史中猜它们，更不能靠 Prompt 约定其真实性。

### 5.4 模型看到的结构应当尽可能小，但不能改变真实权限

完整业务 Model 可以支持多个 Action；当前状态可能只允许其中一个。例如已经由可信
Continuation 唯一确定“正在回答客户信息补全”时，模型只需要看到浅层
`operation.action="respond_customer_context"` 和本轮真实业务字段。`interaction_id`、权威
`command.action="respond"`、`response.kind` 和 `answer.field` 都已经由 Runtime 确定，不应再
要求模型复制。

可以通过 `model_input_schema_projector` 一类扩展点动态收窄模型可见 Schema，但必须满足：

- 只根据 Repository、受控 Continuation 等可信状态收窄，不能只根据用户文字猜状态；
- 把已经确定的常量写成 `const` 或单值枚举；
- 删除不可达分支和无用 `$defs`，减少模型阅读负担；
- Runtime 仍使用完整权威 `input_model` 和最新持久化状态重新校验；
- Schema 投影只减少选择范围，不授予权限，也不能跳过 TargetPolicy；
- 无法可靠确定唯一状态时，可以不做投影并使用完整 Schema，或进入确定性的
  Selection/Input 流程；
- 投影器已经决定返回一份新 Schema 后，Runtime 必须检查它没有新增完整 Model 中不存在的
  字段、删除必填字段、留下失效 `$ref`，也没有重新引入 `Any`、裸 `dict` 或开放对象；
- 投影器执行异常或返回不安全 Schema 时必须在 Handler 之前失败关闭，不能静默回退到更宽的
  Schema。否则一个代码缺陷会被伪装成“让模型多猜几个分支”。

### 5.4.1 模型输入到权威 Capability 输入必须使用公共确定性转换层

当模型可见协议需要比权威 Capability 输入更浅时，应把公共机制放在 Service Runtime，把
领域字段映射放在具体业务模块。只在文档里约定“各业务自行转换”是不够的；各业务很容易漏掉
Attempt、双重校验、错误路径映射或失败关闭。

公共转换机制必须满足：

1. `model_input_model` 与 `model_input_adapter` 成对绑定，任意一项缺失都在装配期拒绝；
2. `model_input_model` 是封闭、强类型的 Pydantic Model；动态 Schema 投影以它为基础，只能
   收窄分支，不能扩大字段；
3. Runtime 先创建 `ServiceCapabilityAttempt`，再校验模型输入，并重新读取本轮最新的可信
   Service 状态；
4. `model_input_adapter` 只能同步、无副作用地做字段移动、固定包装和可信常量注入；不能调用
   LLM、Repository、数据库、外部接口或 Handler，也不能推断新的用户事实；
5. 转换器必须一次返回完整权威 `capability_input`，不能返回局部 Patch；
6. 转换后必须再次通过 `ServiceCapabilityDefinition.input_model`；随后照常执行主体解析、
   `TargetPolicy`、Interaction 状态、租约、并发和幂等复核；
7. 内部调用和确定性 Rule 已经使用权威输入时直接走权威合同，不应被迫伪装成模型输入；
8. 转换结果必须声明“模型路径 → 权威路径”的前缀映射，并单独声明 Runtime 注入的权威路径；
   字段错误只能在有确定映射且不属于 Runtime 控制路径时交给模型修正；
9. 转换器异常、无法映射的权威错误、Runtime 注入字段校验失败都属于实现或状态错误，必须在
   Handler 前失败关闭，不能让模型反复猜；
10. 日志保留原始模型输入、完整权威输入、转换器身份、路径声明和异常；模型修正消息继续使用
    模型可见合同，不再附上一份可复制的深层权威对象；
11. 已切换到浅层模型输入的 Capability 不得在失败时回退旧的深层模型格式，也不得同时尝试
    两种格式。断代升级应让错误尽早暴露，而不是形成无法判断来源的双协议。

`model_input_schema_projector` 与转换器职责不同：前者决定“本轮允许模型看到哪些分支”，后者
决定“已经校验的浅层值怎样组装成权威对象”。两者可以共用同一份可信状态解析函数，但不能
合并成一个既改 Schema、又改数据、还执行领域操作的函数。

### 5.4.2 模型可见 JSON 的控制包装默认不超过三层

本规则同时适用于 Tool 入参和模型可见 Tool 返回。这里限制的是“控制包装”，不是强迫所有
自然领域对象都压成扁平键值表。

统一按下面方式计数：从 Tool arguments 或模型可见结果的 JSON 根对象开始，沿一条路径走到
第一个真正承载业务含义的对象；每经过一个对象或数组容器计一层。例如：

```text
Tool 参数根（第 1 层）
  └─ capability_input（第 2 层）
       └─ operation（第 3 层，开始承载 action 和业务字段）
```

新增或修改模型协议时，应当遵守：

- 控制包装默认不超过 3 层；超过 3 层必须在设计或交接文档中说明每一层不可删除的业务含义，
  并在代码评审中单独核对；
- 禁止连续使用没有业务含义的单字段包装，例如
  `payload.data.result.value`、`request.arguments.command.input`；
- 已由 Runtime 确定的 Action、ID、回答类型和固定字段应从模型输入移除，通过 5.4.1 的转换层
  注入；不能仅把它们改名后继续留在深层 JSON 中；
- `member_updates[]`、保障需求、产品条款等自然领域对象可以按真实结构继续嵌套。不要为了满足
  数字而改成任意字典、JSON 字符串、平行数组或含义不清的扁平字段；
- 数组本身算一层，因此“多层数组套数组”也需要检查是否确有领域含义；
- 模型可见返回应投影成短摘要、明确状态和当前必要业务数据。完整 Repository 快照、审计树、
  原始外部响应可以更深，但只能保存在可信 artifact、Repository 或诊断日志中，不能原样反复
  回放给模型；
- 当前规则先用于新增 Tool 和本次修改的 Tool，不要求一次回溯重写所有存量模块；以后修改某个
  存量 Tool 的模型可见合同或返回时，必须顺带完成该 Tool 的层级检查。

“三层以内”不能替代 Schema 大小控制。即使只有两层，一个对象里同时放几十个联合分支或多份
完整大文档，模型仍然容易截断；反过来，一个合理的强类型领域对象偶尔超过三层，也不应为了
表面数字牺牲类型安全。

### 5.5 Prompt 是说明书，不是安全边界

Prompt 可以提高首次生成成功率，但不能承担以下职责：

- 阻止非法字段；
- 校验 ID 是否真实；
- 判断 Interaction 是否仍为 `PENDING`；
- 保证写操作只执行一次；
- 防止模型把自由文本当成成功结果。

这些约束必须由 Model、Runtime、Repository、幂等记录和状态机落实。Prompt 只负责让模型更
容易在第一次就做对。

### 5.6 失败反馈本身也是一份 Tool 协议

“参数不合法”不是足够的反馈。模型需要知道：

- 哪个字段错了；
- 它位于完整 Tool 参数的哪个位置；
- 错误类型是什么；
- 下一轮必须执行增加、删除、替换还是重建；
- 哪些正确字段必须保留；
- 当前父对象允许哪些字段；
- 最小正确结构是什么；
- 被拒绝的原始 arguments 是什么。

没有这些信息，模型只能猜测，有时会删错同名字段，或者只改说明文字而保留非法字段。

### 5.7 参数修正必须有界，执行后异常不得伪装成参数修正

允许模型修正，并不等于允许无限重试。参数修正应当有独立预算，并识别是否连续重复同一种
错误。更重要的是：只有 Handler 执行前的协议错误才可以安全地重新生成参数。

一旦 Handler、Repository 写入或外部操作已经开始：

- 不得由 ServiceAgent 自动重新执行；
- 必须保存 `execution_started` 和副作用证据；
- 先用只读方式对账真实状态；
- 由幂等策略、恢复流程或人工处理决定下一步。

### 5.8 成功必须由真实执行结果证明

普通 `AIMessage.content` 只能代表模型说了一段话，不能证明 Tool 已经执行成功。

每个 Capability 必须定义清楚：

- 什么结果算成功；
- 什么情况是明确无操作；
- 什么情况在等待用户；
- 什么情况失败；
- 成功后是立即结束，还是允许组合其它只读能力。

Workflow Primary 和写操作应使用 `CapabilityCompletionPolicy.RETURN_IMMEDIATELY`；只有明确
允许组合的读取能力才使用 `CONTINUE_UNTIL_EXPLICIT_FINISH`，并由 `service_finish` 引用最后
一个真实执行结果结束。自由推理文本不得充当成功结果。

### 5.9 日志必须能还原出错现场

发生模型协议错误时，只记录 `ValidationError` 摘要远远不够。诊断者需要知道模型当时看到
什么、生成了什么、系统按什么 Schema 校验，以及在哪一层拒绝。

本项目当前采用“诊断完整性优先”的业务日志策略：客户业务数据、用户原话和原始 Tool 参数
不在代码中脱敏，以保证能够还原现场。部署侧必须通过日志读取权限、保存时长和外发范围
控制风险。认证令牌、数据库密码、API Key 等平台秘密本来就不应进入业务 Tool 参数；如果
意外出现，仍必须阻止其进入普通日志。

### 5.10 修正历史必须保持 Tool Calling 消息成对闭合

模型生成了错误 Tool Call，不代表这条 `AIMessage` 仍适合原样放进下一轮消息历史。Provider
通常要求每个带 ID 的 assistant Tool Call 后面紧跟一个使用同一 ID 的 `ToolMessage`。下面
几类响应不能直接回放：

- Provider 已经放进 `invalid_tool_calls` 的损坏 JSON；
- 一次生成多个 Tool Call，但系统只准备回应其中一个；
- Tool Call 缺少真实 ID，系统无法证明错误结果对应哪次调用；
- ID 重复或其它结构已经不可信。

遇到这些情况，必须把完整原响应留在诊断日志，却只向下一轮模型追加一条新的结构化修正
说明；不得伪造 Tool Call ID，也不得制造悬空调用。只有“恰好一个、带真实唯一 ID 的合法
Tool Call 外壳”在后续业务校验失败时，才可以回放该 `AIMessage`，并立刻追加使用同一 ID、
`status="error"` 的修正 `ToolMessage`。

这条规则同时适用于 `ServiceAgent`、`WorkflowAgent`、包含 LLM 的 Dispatch、Subworkflow 和
AI Evaluator。
业务参数修正是否正确，与消息协议是否合法是两道独立检查，不能混在一起。

### 5.11 显式启动码和用户授权必须由服务端核对

某些 Tool 为降低误触发，会要求用户明确说出任务编码、确认语句或其它授权条件。把字段写成
`Literal["10086"]` 只能证明模型生成了正确常量，不能证明用户真的说过。模型完全可能根据
Prompt 自行补出该值。

因此，凡是业务含义为“用户必须明确提供”的启动码、确认或授权，除了使用窄 Schema，还必须
在任何实例创建和副作用之前核对本轮可信用户原话或受控 Interaction。核对失败要返回确定性
NoAction/拒绝结果，不能让模型通过修正循环替用户补全授权。

### 5.12 同一宿主中的垂直服务必须共享服务状态 Repository

多个垂直服务可以拥有独立 `WorkflowEngine` 和 `task_domain`，但如果它们共同挂在一个 Lead
Agent 下，就应由一次启动装配共享 `ServiceRepository`、请求 Receipt、服务焦点和一致的
Workflow 持久化组合。尤其在内存模式中，不能每初始化一个服务就创建一套新的 Repository，
否则统一服务目录只是表面统一：不同服务的实例、Continuation 和防重记录实际无法互相对账。

共享 Repository 不等于共享业务状态。服务仍通过 `service_id`、owner、scope、invocation 和
`task_domain` 隔离；共享的是持久化基础设施及一致生命周期，而不是把不同领域的输入数据混入
同一个任务。

### 5.13 已退役 Tool 不继续做常规优化，也不能被复制为新模板

“代码文件还存在”和“当前仍有产品入口”不是一回事。审计前必须先从真实启动配置、Tool 注册
和服务 Catalog 确认入口。已无入口的历史 Tool 应在相邻代码与长期规范中明确标记：

- 不继续投入常规 Prompt、Schema 或修正协议优化；
- 不把它当作新 Tool 的参考实现；
- 不在配置中保留“取消注释即可恢复”的暗示；
- 只有删除历史模块或修复安全问题时再单独处理。

当前仓库的 `insurance_coverage_review` 属于这一类。它的历史代码暂时保留用于阅读，但正式新
入口必须使用垂直服务协议重新设计，不能恢复旧的扁平 `action + task_id + response` Tool。

### 5.14 模型修改复杂文档时，不要直接开放任意 JSON Patch

JSON Pointer、JSON Patch 或 `dict[str, Any]` 看起来很通用，但让模型填写时会同时开放字段
路径、操作类型和任意值三层生成空间。模型可能修改身份、版本、证据等受保护字段，也可能只
提交一个局部数组后意外覆盖未讨论的数据。

当前更稳妥的默认做法是：

1. 用判别联合列出本场景明确允许修改的顶层业务字段；
2. 每个分支的 `field` 使用 `Literal`，`value` 使用该字段的真实领域 Model；
3. 修改嵌套值时提交所属顶层字段的完整新值，而不是任意路径 Patch；
4. Python 只替换用户明确修改的顶层字段；
5. 替换后重新构造并校验完整文档，继续检查跨字段引用、身份和业务规则；
6. 版本、来源、证据和审计字段仍由服务端绑定。

只有业务确实需要通用 Patch 语言，并且另有完整路径白名单、类型解析和授权模型时，才应单独
设计；不能把 Repository 内部 Patch 机制直接暴露给 LLM。

### 5.15 输入合同与输出合同同样重要

模型生成的参数通过校验，只能证明 Handler 可以开始，不能证明 Handler 返回了可被下游安全
消费的结果。每项仍在维护的 Skill 和 Capability 都必须声明正式 `output_model`：

- 成功、等待、取消等非失败结果必须提交满足 `output_model` 的 `output_data`；
- 没有业务正文时使用封闭空 Model，并返回 `{}`，不能用 `None` 表示模糊成功；
- 输出在 Handler 返回后、写入 Draft、Workflow Candidate 或 Service Run 前统一校验和规范化；
- 输出错误属于实现合同故障，不得进入模型参数修正，更不得自动重放 Handler；
- 使用 alias 作为正式 JSON wire key 时，规范化结果必须明确按 alias 写出。
- 状态、结论、动作等有限集合必须继续使用与运行时一致的 Enum 或判别联合，
  不能在输出 Model 中退化为无约束 `str`。否则 Handler 返回拼错状态也会通过
  “强类型”输出校验。
- Repository 为跨领域复用而保存的 `dict[str, Any]`、JSON Pointer Patch 或通用审计对象，
  不能直接作为领域 Capability 的模型可见输出。应投影成该领域的强类型结果，只保留后续
  决策需要的 ID、状态、版本和完整类型化业务草稿；通用 Patch 继续留在可信审计层。

这一规则对 WRITE/IRREVERSIBLE 能力尤其重要：输出校验时外部操作可能已经成功，自动重放会
制造重复副作用。

### 5.15.1 语义不同的审阅步骤必须使用各自的结果合同

“都是一段审阅文字”不代表两个步骤可以共用 `content: str`。例如清晰度审阅负责结构、论证
和可理解性，风格审阅负责语言、节奏、语气和可读性；如果两者都只返回任意字符串，Runtime
无法分辨模型提交的是对应维度的审阅、普通说明，还是一篇重写后的正文。

对这类审阅步骤，必须：

- 为每种审阅定义专用、封闭的结果 Model，不用一个含义宽泛的文本外壳；
- 把必须判断的维度、总体结论、是否需要修改和具体问题清单写进 Schema；
- 问题项至少区分位置、问题和可执行建议，有限问题类别使用 `Literal` 或 Enum；
- 即使两个问题项初期字段相同，只要允许类别和业务含义不同，也应分开定义，避免以后再次
  形成模糊的公共合同；
- Tool description 明确禁止重写、续写或返回正文，并说明没有问题、没有额外要求时的合法值；
- 下游先用对应结果 Model 复核依赖输出，再由 Python 按固定顺序完整渲染；不要让另一次 LLM
  决定展示哪些字段或把问题清单总结掉。

专用结果合同不能证明审阅判断本身一定正确，但能保证“提交了一份什么类型的结果”可以被
程序验证。只有真正跨步骤且语义完全相同的文本，才适合继续共用通用 `content` Model。

### 5.16 包含 LLM 的 Dispatch、Subworkflow handoff 和 Evaluator 也属于 Tool 协议

只有 Python Handler 才需要可靠 Tool 协议，是一个常见误区。包含 LLM 的 Dispatch 选择候选、
父 Workflow 用 LLM 生成 `child_input`、AI Evaluator 提交评价，都会影响持久化状态和下一步执行，
也必须具备：

- 当前轮只绑定唯一 Tool，并要求恰好一次原生 Tool Call；
- Action 分支封闭，字段名清楚，未知字段拒绝；
- Handler、child 创建、Dispatch 状态迁移或 Candidate 决策之前完成完整校验；
- 使用独立、有界的协议修正预算；
- 被拒绝的 Tool Call 完整写日志，但不原样回放成悬空消息；
- 修正反馈提供字段路径、操作动作、允许字段和最小示例。

它们可以共用原则和辅助逻辑，但不能共用业务 Schema，也不能因“没有普通 Handler”就只有
一次模型机会或接受自由文本。

`DispatchSelector.RULE` 是明确的例外：它只执行确定性 Python Rule，不创建 LLM 请求，
也不应伪造 Tool Call、Agent Message 或模型用量。`DispatchSelector.RULE_AND_LLM` 必须先完成
Rule 的硬过滤，再把过滤后的候选枚举绑定到唯一 Dispatch Tool；即使只剩一个候选，也仍调用
LLM。Rule 空集合、未知 ID 或非法推荐属于执行失败，不得当成人工歧义；Rule 与 LLM 选择冲突
才属于可由 `DispatchConfirmation` 处理的歧义。

### 5.17 AI Evaluator 只填写评价判断，不回填系统身份

AI Evaluator 可以自动 `ACCEPT`，也可以要求迭代或转人工，但模型只应填写它真正需要判断的
内容：结论、依据、下一轮指令、问题、评分和置信度。下面字段由 Runtime 已知或可确定计算，
不得出现在模型 Tool 输入中：

- `task_id`、`loop_id`、`evaluation_id`；
- `candidate_revision`、Evaluator 身份、模型与 Prompt 版本；
- `progress_signature` 和用量。

评分也不能使用任意字典。应使用 `rubric/value/explanation` 的类型化列表，拒绝重复 rubric，
再由 Runtime 转成内部映射。Runtime 从当前 Loop 注入 revision，并根据规范化 Candidate 计算
进展指纹，从而保证评价不会冒用旧 Candidate 或伪造停滞信号。

### 5.18 Catalog 应在启动期审计模型可见的输入和输出合同

Pydantic 能在运行时拒绝错误参数，但真实用户不应等到某个低频 Tool 第一次被调用时，才发现
Schema 本身含 `Any`、裸 `dict` 或开放对象。当前活动 Service Capability 和 Workflow
Task/Skill 的模型输入，以及会继续进入 ServiceAgent、Lead Agent 或后续 WorkflowAgent 的
成功输出，都应由 Catalog 在启动期递归审计：

- 根必须是 JSON object；
- 有命名字段的对象必须关闭未知字段；
- 空 `{}` 表示的 `Any` 和无约束 `additionalProperties` 必须拒绝；
- 类型化 map 可以保留，但 `additionalProperties` 必须是非空明确 Schema；
- `properties`、`$defs` 等索引容器不是 Schema 本身，合法的封闭空参数 Model 不能被误报；
- 活动 Skill/Capability 必须存在正式输出 Model。

输出不是让模型填写的参数，但仍会成为模型下一步判断的输入；只检查 Tool 入参会让任意
Handler 结果绕过同一可靠性边界。类型化 map 可以继续使用，值类型必须有明确 Schema。

内部 Repository 快照和 Handler 私有字典不属于“模型可见合同”，不应被这项检查一刀切。
如果领域 Tool 需要引用它们，应先构造专属输出投影，不能因为底层对象已经是 Pydantic Model
就直接暴露其中的通用任意字典。
退役模块如确需暂留例外，必须精确到唯一命名空间和定义名，并在长期文档说明没有产品入口；
不能提供一个所有新 Tool 都能绕过审计的全局开关。

### 5.19 Tool 注册配置也是运行合同的一部分

Python 实现、服务 Catalog 和 Lead Agent 的 Tool 注册配置必须指向同一个当前入口。
只改函数名或只改 `config.example.yaml` 都不算完成迁移：实际 `config.yaml` 若仍引用
已删除符号，服务会在 Tool 装载阶段就失败，根本进不到模型参数校验。

删除或重命名 Lead Tool 时必须一次性核对：

- Python `@tool` 函数和公开导出；
- 当前实际启动使用的 `config.yaml`；
- 新环境生成配置使用的 `config.example.yaml`；
- Extension 装配、Tool group、服务 Catalog 和相关文档中的名称；
- 全仓对旧符号的搜索结果，区分真实注册与有明确标记的历史说明。

本项目按断代方案处理时，不保留旧函数别名或双轨配置。已退役 Tool 也不应在配置里
保留“取消注释即可恢复”的示例，否则旧协议很容易在没有重新设计的情况下回到产品入口。

### 5.20 审计历史和模型历史必须分开

完整模型请求、assistant 自由正文、原始 Tool arguments 和 Handler 结果应当保存在审计
记录中，但不能因此全部回放给下一轮模型。当前权威 Task/Run 快照已经提供最新事实时，模型
侧历史只应保留完成当前协议所需的步骤身份、Action、理由和 Tool Call/ToolMessage 配对。

裁剪历史还必须以完整逻辑轮次为单位。不能从一个 assistant Tool Call 开始，也不能留下没有
对应结果的 Tool Call；若窗口恰好切在 user/assistant 中间，应丢弃残缺半轮。上下文压缩是
模型输入投影，不是删除持久化审计数据，失败日志仍应能恢复压缩前的可信状态。

对 `ServiceAgent` 还要区分“历史上已经解决过的 Interaction”和“本轮仍有控制意义的
Interaction”。当一个普通新请求没有可信 `reply_to_continuation` 时，旧的 `RESOLVED`
Interaction 不应进入模型路由上下文；完整记录继续留在 Repository 和审计日志中。当前
`PENDING` Interaction、可信 Continuation 以及同一次 Agent Run 内刚完成的状态变化仍按各自
协议处理，不能因为隐藏旧历史而一起删除。

### 5.21 每个模型上下文都必须有明确大小策略

“只取最近 20 条”不能限制单条完整档案、文章或方案表的体积。服务路由上下文至少应同时
限制：历史 Run 数量、单个 input/output 字符数和总 JSON 字符数。最近、活动和 pending
信息优先；旧大对象只保留 ID、状态、版本、字符数和内容指纹，并提示模型通过当前读取能力
重新取得完整资料，禁止根据摘要猜字段。

当前用户原话、可信 Continuation 和 pending Interaction 是控制流程必需信息，不能为了满足
总量上限而截成不合法 JSON。若必需信息本身超限，应明确失败或记录超限状态，再从产品层拆分
输入；不能静默丢掉问题的一半。

### 5.22 Draft 和正式结果必须只有一个字段所有者

模型只填写需要判断或生成的 Draft 字段；Handler 计算的 warning、合计、身份、版本、来源和
规范化字段只出现在正式结果中。禁止让模型提交 `validation_warnings`，随后又由 Handler
覆盖它。这种设计即使最后结果正确，也会扩大 Schema、误导 Prompt，并让失败反馈无法说明
哪个值才是权威来源。

### 5.23 AI 评分维度必须声明，不能每轮自由命名

AI Evaluator 的 `scores` 应使用类型化 `rubric/value/explanation` 列表，并由定义声明稳定的
rubric ID、含义和是否必填。本轮 Tool Schema 应把 ID 收窄成 enum，Runtime 再次拒绝未知、
重复和缺失的必填维度。Prompt 中写“请评价完整性”不能替代这个合同，否则同一维度可能在
不同轮次变成 completeness、complete、完整性，持久化分数无法比较。

### 5.24 不要保留没有执行语义的配置字段

一个名为 `max_attempts` 或 `allowed_tools` 的字段会让定义作者合理地认为运行时已经实施技术
重试或 Handler 工具白名单。若执行器从不读取它，这种“预留”比没有字段更危险。未闭环字段
应直接删除；未来实现时必须同时提供执行器、持久化状态、错误分类、审计、幂等、副作用和
恢复语义，不能只把旧字段加回来。

### 5.25 业务主体必须从强类型输入确定，不能沿用会话焦点猜测

同时支持多个客户、订单或项目的垂直服务，必须区分“当前导航焦点”和“本次 Capability
业务输入的主体”。焦点只方便 ServiceAgent 展示最近上下文，不能授予写入另一个主体实例的
权限。典型错误是：焦点仍绑定客户 00003，模型却已正确生成客户 00001 的完整创建参数，
Runtime 仍复用 00003 的 `ServiceInvocation`，直到 Handler 开始后才发现不一致。

主体型 Capability 应当遵守下面的合同：

- Repository 可以保留最后访问过的终态 `ServiceInvocation` 作为历史导航焦点，但模型侧
  `focus` 只能指向当前版本、当前 owner/scope 下仍位于活动实例集合中的 Invocation。历史
  焦点已经不在活动集合时，模型投影必须使用 `focus=None`；不能同时告诉模型“当前有旧焦点”
  和“活动实例为空”，再要求模型自己判断哪个状态可信；
- 用确定性的 `subject_resolver` 从已经通过 `input_model` 校验的 `capability_input` 提取
  唯一主体；不要重新解析用户自由文本，也不要依赖 Handler 返回值补写主体；
- Catalog 在模型生成 `capability_input` 之前只能检查“主体是否已经预绑定，或者是否装配了
  `subject_resolver`”。配置了 `subject_resolver` 的主体型 Capability 即使当前
  `ServiceRequest.subject_id` 为空，也必须先向 ServiceAgent 暴露；不能在解析器有机会读取
  强类型输入之前就把 Tool 过滤掉。Runtime 随后仍必须要求解析结果非空并完成一致性复核；
- `TargetPolicy` 必须在任何 Confirmation、租约、Run 或 Handler 之前，根据解析出的主体
  选择实例。异主体焦点必须忽略，同主体无实例才能新建，同主体多实例且没有可信线索时转
  Selection，不能按更新时间猜一个；
- `ServiceCapabilityTarget.subject_id` 是 Runtime 受控字段，不得重新暴露给模型填写；
- `model_selects_target=False` 的 Capability 可以使用人工 Confirmation。此时确认 ID 只能
  从紧邻上一用户轮次的可信 `ServiceInteractionContinuation` 自动定位，再完整核对实例、
  Capability 版本、规范化业务参数、批准状态和一次性消费标记；自动定位不等于自动批准；
- Action 判别联合中，只有真正选择新主体的分支需要在模型参数里携带主体。`start` 可以让
  resolver 返回输入主体；`respond/status/advance` 等后续分支可以返回 `None`，但
  TargetPolicy 必须从真实旧实例和 Run 回传非空主体。`requires_subject=True` 的准确含义是
  “执行前最终目标必须有主体”，不是“每个 Action 都让模型重复填写主体”；
- Runtime 在 TargetPolicy 后形成唯一 `effective_subject_id`。输入主体与目标主体同时存在却
  不相等时必须拒绝；之后实例创建或复用、Confirmation、租约、Run 和 Handler 前复核都只
  使用这个最终值。不能让各阶段各自从请求、焦点或返回值选择主体；
- 选定 Capability 之前、因缺少用户事实而创建的 `service_request_user_input` 不得自动继承
  普通会话焦点。只有已有真实 Capability 结果的组合操作，或 TargetPolicy 明确给出
  `invocation_id` 时，等待项才可以挂到已有实例；
- 需要主体的 Workflow 必须在创建 `TaskInstance` 前获得非空主体。`subject_id` 是创建期
  常量，Workflow Node、Handler 输出和 InputRequest 都不得后绑定或更换它；否则前后节点
  可能读取不同主体的记忆。没有主体概念的 Workflow 应继续允许 `subject_id=None`；
- 公共层只核对 `subject_id` 的非空、稳定与跨对象一致性，不规定它必须对应某一份数据库
  文档。客户档案、订单或患者记录是否必须存在，是对应领域 TargetPolicy / Service 的前置
  条件。领域字段也不要求统一叫 `subject_id`，由 resolver 映射即可；
- Runtime 至少在实例解析后、取得租约后、Run 解析后和进入 Handler 前核对
  `effective_subject_id == invocation.subject_id == run.subject_id`。在消费一次性确认前必须
  再核对一次，避免把正确确认消耗在错误主体上；
- Handler 可以保留最后一道断言，但它只负责暴露框架回归，不能再承担正常路由。断言失败
  日志应包含业务主体、实例 ID/主体、Run ID/主体和完整已校验输入；
- 能力完成后应按业务语义结束实例。一次性 delete、commit-draft、discard-draft 通常应结束；
  create/update 已生成待审核 Draft 时必须保持实例活动，避免后续 revision 丢失工作区。

这些规则属于通用服务编排层和垂直服务 TargetPolicy 的配合，不要求修改 Lead Agent 或
DeerFlow 固定图。若一个领域的主体不叫 `customer_id`，只需要更换领域 resolver；公共
Runtime 不应硬编码保险字段名。

### 5.26 Workflow 内部输入必须先投影为业务输入

`TaskInstance.input_data` 可能同时包含用户/领域输入和 Workflow 编排层的保留字段，例如
`__workflow_parent__`。保留字段用于父子身份校验、任务恢复和审计，不是任何领域 Model 的
业务属性。`TaskTreeOrchestrator` 必须提供统一的 `business_input_snapshot()` 和
`business_task_snapshot()`：先校验可信谱系，再深拷贝并移除保留字段；如果投影失败，使用
完整 JSON 日志记录原始 Task 和异常并继续抛出。

以下消费者只能使用业务投影，不能直接读取完整 `task.input_data`：

- `SkillExecutionContext` 中的 Handler；
- `EvaluationContext`、Evaluator 和 Human prompt builder；
- WorkflowAgent 的 Dispatch/Subworkflow 模型请求；
- Subworkflow Input Mapper 的 `SubworkflowInputMapperContext`；
- Dispatch Rule 的 `DispatchRuleContext`；
- 新建 `WORKFLOW_RUN` 的业务输入。

完整 Task 快照仍必须留在 Repository、持久化审计和诊断日志中；业务投影不是删除审计数据，
也不能通过给领域 Model 增加内部字段或关闭 `extra="forbid"` 来“修复”问题。新增 Workflow
保留字段时，只能在公共投影入口集中处理，禁止每个垂直领域各写一份 `pop`。投影异常的稳定
日志事件为 `workflow_business_input_projection_failed`。

### 5.27 可多轮修改的业务文档必须先持久化 Draft，再绑定精确确认

创建或修改复杂文档时，如果用户可能在确认前继续改字段，不能把完整正文只放在 Prompt、
`ServiceInteraction.context_data` 或一次性 Patch 中。推荐做法是：

- 通用持久化层保存完整 Draft，并用 `draft_scope_id` 隔离不同办理实例；
- Draft 每次整文档修改增加 revision，旧 revision 保持不可变；
- prepare Capability 先持久化 Draft，再返回受控 Follow-up Confirmation；
- Runtime 重新校验 deferred Capability 和完整输入，Interaction 只绑定
  `draft_id + expected_revision`；
- 用户接受后，批准的 Interaction ID 由 Runtime/ServiceAgent 内部传递，模型不能填写；
- 用户要求修改时，旧 Confirmation 得到拒绝结论，新 revision 创建新 Confirmation；
- 提交成功后 Draft 进入终态，后续修改不能继续使用它；
- 当前工作区有活动 Draft 时，修改必须基于 Draft；只有没有活动 Draft 时才能从正式文档
  建立 UPDATE Draft。

这种 Follow-up 不是让 Handler 随意返回 `WAITING`。当前 Capability 必须已经形成可验证的
成功结果；只有 Runtime 可以创建持久化 Interaction，并且后续 Capability 仍要经过输入
Model、主体、TargetPolicy、Confirmation 一次性消费和 Handler 前复核。

### 5.28 入站 Continuation 是执行顺序门，不是普通候选 Tool

当可信 Adapter 已经把本轮用户请求绑定到一个仍为 `PENDING` 的
`ServiceInteractionContinuation` 时，系统已经知道“本轮第一件事是回答哪个服务待答项”。
此时不能只把 `service_resolve_interaction` 追加到普通 Capability 列表，再依靠 Prompt 希望
模型自觉先选它。真实客户档案故障证明，模型可能合法选择正式 `read`，随后用“没有正式文档”
错误结束仍可修订的 CREATE Draft。

通用 `ServiceAgent` 必须执行下面的确定性门控：

1. 在模型调用前，从当前 Repository 投影中找到与 Continuation 完全一致的唯一 PENDING
   Interaction；缺失、身份不一致或歧义都失败关闭，不能降级成新请求；
2. 第一轮只绑定一个精确的 `service_resolve_interaction`，不同时绑定普通 Capability、
   `service_finish`、`service_no_action` 或 Input Tool；
3. 模型可见 Schema 把 `interaction_id` 固定成真实 ID，把 `response.kind` 固定成真实
   Interaction 类型；Selection 只保留真实候选 value；
4. Runtime 仍用完整判别联合、owner/scope/service/Invocation 和最新 PENDING 状态复核；
5. 只有回答成功持久化后，才消费同轮有效 Continuation，并一起刷新待答投影、Tool 集合、
   参数索引、Provider 绑定和候选日志；
6. Confirmation 批准后只绑定其 `context_data` 指向的 deferred Capability；拒绝后必须从
   下一轮候选中删除旧 deferred Capability，再恢复领域允许的修订、放弃或补充路径；
7. 领域 availability 继续根据可信状态缩小普通 Capability。例如活动客户档案 Draft 的确认
   被拒绝后，应隐藏正式 `read/create/delete`，只保留 `update/discard-draft`，避免模型再次
   绕开 Draft。

精确 Schema 和单 Tool 绑定不等于自动替用户作答。模型仍负责把用户原话归约成 approved、
input_text 或 selected_option；Runtime 负责保证它只能回答当前真实待答项。Prompt 只解释接受、
修改、放弃等语义，不再承担执行顺序安全。

### 5.29 Subworkflow 的确定性字段映射必须使用显式 Input Mapper

Subworkflow handoff 是“父 Workflow 怎样形成 child 业务输入”的调用边策略，不是 child
自身的一项 Agent 能力，也不是新的 `WorkflowStepKind`。如果 child 字段可以从父业务输入、
固定依赖输出、冻结记忆或当前迭代反馈中确定性取得，应使用工作流局部注册的 Python Input
Mapper，不应为了复制、改名或组合字段再调用 LLM。

实现必须遵守以下规则：

- 直接 Subworkflow Step 和 Dispatch 的 Subworkflow 候选都保存完整
  `SubworkflowCallDefinition(target, handoff)`；`handoff.mode` 必须显式选择 `MAPPER` 或
  `LLM`，不得根据是否“碰巧注册了 Mapper”猜测；
- `MAPPER` 只允许填写稳定 `mapper_name`，`LLM` 只允许填写可选 `handoff_prompt`；当前
  不支持混合模式，也禁止 Mapper 失败后自动回退到 LLM；
- Mapper 必须通过父 `TaskRegistration` 局部绑定，Catalog 在启动期校验每条调用边的名称；
  另一个 Workflow 注册的同名 Mapper 不能被借用；
- Mapper 只接收经过 `business_task_snapshot()` / `business_input_snapshot()` 投影并深拷贝的
  父任务业务输入、直接依赖输出、冻结记忆、当前策略允许的迭代反馈、Step 和调用边；
- Mapper 只能返回封闭的 `SubworkflowInputMapperResult`：`EXECUTE + child_input` 或
  `REQUEST_INPUT + input_requests`。owner、subject、root、parent、depth 和
  `__workflow_parent__` 继续由 Runtime 独占；
- 两种模式最终都必须使用 child 精确版本的 `TaskDefinition.normalize_input()` 完整校验，
  再保存统一的 `SubworkflowHandoffDecision`。Mapper 返回类型不能代替 child Model；
- Mapper 异常、错误返回类型或 child Model 拒绝都创建真实 Subworkflow Step 的
  `WorkflowFailure`，不能改写成补充资料；只有 Mapper 明确返回 `REQUEST_INPUT` 才进入
  Interaction；
- `MAPPER` 路径不创建 `AIMessage`、`ToolMessage`、模型 Usage 或伪造模型决定。`LLM` 路径
  继续遵守唯一 Tool、有界修正、完整诊断和用量预算；
- 同一 iteration 已创建的 child 不重新 preparation；`REQUEST_INPUT` 回答后用最新业务输入
  重跑当前策略。Node Convergence 的新 iteration 与 Workflow Convergence 的新 Run 都重新
  执行 handoff；
- Mapper 必须没有外部副作用，不读取易变外部状态。需要的事实必须放进 Context 快照；需要
  查询或写入外部系统时，应由正式 Skill/Service Capability 承担。

这项规则不会删除 `LLM` handoff。只有当 child 输入确实需要语义判断，而且无法由强类型、
确定性来源完整形成时，才使用 `LLM`，并明确它可判断什么。以后若需要“Mapper 固定字段、
LLM 只填开放字段”的组合，必须另行设计可填写路径、覆盖权和冲突处理，不能暗中改变现有
`MAPPER` 语义。

### 5.30 Service Request Receipt 与 Invocation 的长执行必须定期续租

`ServiceRequestReceipt` 和 `ServiceInvocation` 保护的范围不同：前者防止同一 Lead 请求被
重复处理，后者防止同一服务实例的串行 Capability 被多个执行过程同时推进。因此两者必须有
独立配置，不能继续共用一个含义模糊的租约时长。当前默认分别为
`request_receipt_lease_seconds=180` 和 `invocation_lease_seconds=180`；运行时按每份租约时长
的三分之一进行心跳，默认每 60 秒续租一次。

实现必须遵守以下规则：

- Repository 的续租必须在一个原子操作中同时核对记录身份、owner、当前 token、可续租状态
  和“租约在本次心跳时仍未过期”；任一项不匹配都返回失败；
- 续租只能延长到期时间，不能缩短租约，也不能让已经过期或已换 token 的旧执行者复活；
- 心跳只更新物化租约字段，不增加业务 revision，不刷新业务 `updated_at`，也不改写业务
  JSON 快照；普通业务状态保存同样不能用旧快照覆盖刚完成的续租；
- Request Receipt 的接管必须在最终 UPDATE 中再次检查旧 token 和物化到期时间；最终保存
  Response 必须再次检查当前 `claim_token`，不能只依赖没有被心跳改变的 revision；
- Invocation 的心跳覆盖取得执行权之后到终态提交之前的整个串行区间。慢 Handler 或
  Workflow 必须同时等待业务结果和失租信号；失租优先，晚到成功结果不能继续提交；
- 正常终态提交前应停止后台心跳，再做一次原子续租确认，为紧接着的短事务取得一个完整租约
  窗口；finally 中先等待心跳结束，再释放 Invocation token；
- token 不匹配、租约过期、Repository 异常或任务取消都不能被吞掉。一次续租无法确认就采用
  fail-closed：Handler 前停止执行；Handler 开始后保留 Attempt 和真实 Workflow 现场进行
  对账，禁止自动重试或自动重放外部副作用；
- 诊断日志必须区分 `request_receipt_lease_lost` 与 `invocation_lease_lost`，并保存租约身份、
  token、配置时长、心跳周期和原始异常。这类错误不是模型参数错误，不能占用参数修正预算。

同步 Handler 即使对应协程被取消，其工作线程也可能继续运行，这是 Python 无法安全强制停止
线程的既有限制。同步 Handler 的外部副作用仍必须依靠自身幂等、超时和对账边界；租约心跳
不能替代这些保护。

## 6. Tool 合同怎样设计

### 6.1 先写清输入和输出，再写 Handler

设计顺序应当是：

1. 写清 Tool 的业务目的、允许调用的状态和副作用；
2. 列出每个输入字段的所有者；
3. 定义封闭的权威 `input_model` 和判别联合；
4. 检查模型可见控制包装深度；确需降层时，再定义成对的 `model_input_model`、确定性转换器、
   路径映射和 Runtime 控制路径；
5. 定义类型化 `output_model` 或稳定结果协议，并检查模型可见返回投影；
6. 明确成功、无操作、等待、失败语义；
7. 明确哪些错误可以让模型修正；
8. 最后实现 Handler。

如果先写 Handler，再用任意 `dict` 包一层暴露给模型，输入合同通常会变成 Handler 内部条件
分支的零散集合，难以生成准确 Schema，也难以返回可执行的修正意见。

### 6.2 当前 Capability Tool 的公共外壳

当前 `ServiceAgent` 模型可见的 Capability Tool 使用下面的公共外壳：

```json
{
  "capability_input": {
    "operation": {
      "action": "status"
    }
  },
  "selection_reason": "用户正在询问当前保险方案任务的状态"
}
```

- `capability_input`：只放该 Capability 当前模型输入合同定义的业务输入；没有转换器时，它
  就是权威 `input_model`，有转换器时则是 `model_input_model`；
- `selection_reason`：只在公共外壳根部出现一次，说明为什么选择该 Capability 和 Action；
- 目标实例字段只有在 `model_selects_target=True` 且 Schema 明确展示时才允许模型填写。

禁止恢复旧的公共字段 `arguments` / `reason`。Provider 本身已经把 Tool 参数称为
`function.arguments`；业务外壳再叫 `arguments`，调试时很难区分“Provider 原始参数字符串”
和“业务输入对象”。多个层级都叫 `reason` 时，模型也容易把外层选择理由塞进业务对象。

业务内部确实需要原因时，应使用带语义的名称，例如：

- `selection_reason`：为什么选择这个 Capability；
- `lifecycle_reason`：为什么暂停或取消任务；
- `revision_instructions`：为什么本轮结果未被接受、下一轮怎样修改；
- `rejection_reason`：明确的拒绝结论。

不要为了字段更短而丢失语义边界。

ServiceAgent 自带的控制 Tool 同样遵守这条规则：请求补充资料使用 `request_reason`，回答
服务级交互使用 `resolution_reason`，组合结果结束使用 `completion_reason`，明确不执行使用
`no_action_reason`。这些 Tool 虽然不会直接进入领域 Handler，但仍由模型生成参数，不能成为
模糊字段名的例外。

### 6.3 一个符合当前保险方案协议的示例

下面示例用于说明受控客户信息补全时的模型输入层级。真实 `interaction_id`、权威
`action="respond"`、`response.kind` 和 `answer.field` 均由 Runtime 从受控 Continuation 注入，
因此不会出现在模型参数中：

```json
{
  "capability_input": {
    "operation": {
      "action": "respond_customer_context",
      "round_number": 3,
      "member_updates": [
        {
          "member_id": "M001",
          "health_summary": "身体健康"
        }
      ],
      "financial_update": {
        "liabilities": []
      },
      "focus_topic": {
        "primary_topic": "child_education",
        "salesperson_statement": "本次咨询主题为子女教育"
      },
      "confirm_focus_topic": true,
      "annual_budget": {
        "currency": "CNY",
        "minimum_amount": 50000,
        "maximum_amount": 100000,
        "basis": "existing_plus_new"
      },
      "confirm_annual_budget": true
    }
  },
  "selection_reason": "用户正在回答当前客户信息补全问题"
}
```

公共控制包装只有“Tool 根 → `capability_input` → `operation`”三层。`member_updates`、
`focus_topic` 和 `annual_budget` 仍是自然的强类型领域对象；它们不属于无意义包装，不能为了
把总 JSON 压成三层而改成字符串或任意字典。

### 6.4 字段命名检查

字段名必须在离开上下文后仍能大致看懂。下面是当前代码中更合适的命名方向：

| 容易混淆 | 更清楚 | 原因 |
| --- | --- | --- |
| `arguments` | `capability_input` | 避免与 Provider 的 `function.arguments` 重名 |
| 多层都叫 `reason` | `selection_reason`、`lifecycle_reason` 等 | 明确每个原因属于哪个决策 |
| `min` / `max` | `minimum_amount` / `maximum_amount` | 明确这是金额边界，不是数量或其它范围 |
| `id` | `customer_id`、`interaction_id`、`run_id` | 避免模型和开发者猜 ID 类型 |
| `data` / `payload` | `customer_profile`、`premium_budget` 等 | 让字段名表达领域含义 |
| `response: dict` | 判别联合的 `response` Model | 让合法分支和字段组合进入 Schema |
| 服务级 Input 的 `input_data: dict` | `kind="input" + input_text` | 路由层保留用户原话，领域结构交给随后选中的强类型 Capability |

不是所有短字段名都错误，但同一个 Tool 中出现多个近义、同名或含义不明的字段时，必须优先
消除歧义。

服务级 Selection、Input、Confirmation 也应使用 `response.kind` 判别联合。Selection 只接受
`selected_option`，Input 只接受 `input_text`，Confirmation 只接受 `approved`；不要用三个
全部可选字段加任意 `input_data`，再让 Runtime 猜本次回答属于哪一类。

### 6.5 不要把系统字段暴露后再靠 Prompt 禁止填写

如果 `field_evidence`、审计时间、档案版本或内部路由字段由服务端生成，就应从模型输入 Model
中移除，而不是继续显示在 Schema 中，再在 Prompt 写“不要填写”。Schema 对模型来说是更强
的结构信号；Prompt 与 Schema 冲突时，不同 Provider 的行为并不稳定。

### 6.6 控制 Schema 大小

Schema 越大，不代表能力越强。过大的联合、重复 `$defs` 和一次生成多个完整大对象，会增加：

- 模型遗漏必填字段的概率；
- JSON 被 Provider 截断的概率；
- Prompt 和 Tool 定义的 Token 成本；
- 修正时需要重新生成的内容；
- 人工排查难度。

应依次考虑：

1. 按 5.4.2 计算控制包装层级，删除没有业务含义的单字段包装；
2. 按可信当前状态收窄分支；
3. 删除模型不负责填写的字段；
4. 让 Python Handler 派生确定性数据；
5. 必要时使用 5.4.1 的确定性转换层，而不是让模型复制 Runtime 已知外壳；
6. 将超大输出拆成分步生成和确定性组装；
7. 必要时拆分 Capability，但不能把内部 Workflow Node 直接暴露成 Tool。

所有模型生成的长文本字段都应声明与业务相符的 `max_length`，让限制同时进入 Tool Schema
和服务端校验。当前教学 Workflow 采用：主题 2,000、写作要求 10,000、研究/大纲等辅助文本
20,000、每个结构化审阅文本字段 4,000、每种审阅最多 12 个问题、完整文章 100,000 字符。
上限只防止无界生成，并不能保证 Provider 能在一次响应中输出接近上限的内容；确需超长正文
时必须分块生成，并由 Python 确定性排序和组装。

### 6.7 Provider 严格 Schema 只能作为增强项

如果 Provider 明确支持，可以通过 `strict_tool_schema` 等显式配置启用严格 Tool Schema。
禁止假设所有标注为 OpenAI 兼容的模型都支持同一严格模式。

无论 Provider 是否严格，Runtime 的完整 Pydantic 校验都不能删除。Provider 严格模式用于减少
错误，不是业务安全边界。

## 7. Tool description、字段 description 和 Agent Prompt 怎样配合

### 7.1 每一层写什么

| 位置 | 应当说明什么 | 不要写什么 |
| --- | --- | --- |
| 字段 description | 该字段的业务含义、单位、格式、取值依据 | 与 Model 不一致的“额外字段”规则 |
| Tool description | 什么时候调用、什么时候不调用、主要副作用、当前结果语义 | 大段重复全部 JSON Schema |
| ServiceAgent Prompt | Agent 的职责边界、选择顺序、状态处理、禁止跨层推断 | 只有 Runtime 才能落实的权限保证 |
| 最小示例 | 一个合法结构和最常见的错误结构 | 与当前 Schema 不匹配的旧版本示例 |
| 修正反馈 | 针对本次实际错误给出精确动作 | 泛泛地重复整个系统 Prompt |

Schema 负责“能填什么”，description 负责“这个字段是什么意思”，Prompt 负责“何时选择和怎样
思考”，Runtime 负责“实际上允不允许执行”。四者互相补充，不能互相矛盾。

### 7.2 Tool description 至少回答六个问题

一个面向模型的 Tool description 应当用简洁、直接的语言回答：

1. 这个 Tool 完成什么业务目标？
2. 在什么用户意图和服务状态下调用？
3. 哪些相似场景不应调用？
4. 输入中的关键判别字段是什么？
5. 它会不会创建任务、修改数据或执行外部操作？
6. 返回成功、等待用户或失败后，ServiceAgent 应当怎样结束本轮？

如果 Tool 支持多种 Action，应概括 Action 的用途，但不要再手写一套与 Schema 可能漂移的字段
定义。字段细节由生成的 Schema 和字段 description 提供。

### 7.3 Prompt 应包含最小正确示例和常见错误示例

对于容易混淆的公共外壳，应明确给出：

```text
正确：selection_reason 只在 Tool 参数根出现一次。
错误：把 selection_reason 或 reason 放进 capability_input。
```

示例必须来自当前 Model，并在字段改名时同步更新。过时示例比没有示例更危险，因为模型通常
会强烈模仿示例。

### 7.4 根据当前状态缩小 Prompt 内容

当前只需要回答一个 `customer_context_answer` Interaction 时，不应继续向模型讲解所有 `start`、
`cancel`、`review` 和 `selection` 分支。可以保留稳定的公共职责说明，再附加当前状态的最小
指令和收窄 Schema。

这不是删除审计上下文。完整用户请求、任务状态和失败证据仍保存在可信运行时和日志中；只是
避免把与本次决策无关的结构同时塞给模型。

### 7.5 LangChain docstring 的特殊约束

使用 `@tool(parse_docstring=True)` 时，必须使用 Google 风格的 `Args:` 段。JSON 示例应放在
`Args:` 之外，否则 LangChain 可能把 JSON Key 误当成函数参数名，导致模块导入阶段失败。

## 8. 校验顺序和执行边界

Runtime 应按下面顺序推进，前一层未通过时禁止进入后一层：

1. Provider 响应和 Tool Call 基本结构；
2. 原始 `arguments` JSON 解析；
3. Capability Tool 公共外壳校验；
4. 如已配置独立模型合同，先做完整 `model_input_model` 校验；
5. 创建或确认 Attempt 后，使用最新可信状态执行同步确定性转换；
6. 完整权威 `ServiceCapabilityDefinition.input_model` 校验；
7. Capability 与目标实例的组合策略；
8. owner、scope、Run、Interaction 和当前状态校验；
9. 租约、revision、并发和幂等复核；
10. Handler 或 Workflow 执行；
11. 输出 Model、状态投影和副作用证据；
12. ToolMessage 与受控 artifact 生成。

没有配置模型输入转换器时，第 4～6 步合并为原有的一次权威 `input_model` 校验。必须在第 10
步之前完成所有可预见的输入协议校验。否则一个原本只需要模型删除错误字段的问题，
可能变成“外部操作是否已经执行”的恢复问题。

## 9. 错误怎样分类

不要把所有异常都归为“Tool 调用失败”。错误类别决定下一步能否自动修正：

| 错误类别 | 典型例子 | Handler 是否开始 | 默认处理 |
| --- | --- | --- | --- |
| Tool JSON 语法错误 | 截断、缺引号、括号不配对 | 否 | 保存完整原文，允许有界重新生成 |
| 公共外壳错误 | 缺 `capability_input`、外层字段放错 | 否 | 返回结构化修正动作 |
| 模型输入 Model 错误 | 浅层字段缺失、额外字段、金额范围错误 | 否 | 按模型可见路径返回逐字段结构化修正动作 |
| 转换或 Runtime 注入错误 | 转换器异常、真实 ID 组装失败、权威错误无法映射 | 否 | 作为实现或可信状态错误失败关闭，禁止模型重试 |
| 权威业务 Model 错误 | 转换后的字段组合未通过权威合同 | 否 | 只有错误能映射到模型字段时才修正；否则失败关闭 |
| 目标策略错误 | Action 与当前实例不兼容 | 否 | 由 `TargetPolicyDecision` 明确选择 Input、Selection、NoAction、拒绝或有限修正 |
| 状态或并发错误 | Interaction 已回答、revision 已变化 | 通常否 | 读取最新状态后确定性结束或请求用户决策 |
| Handler 业务拒绝 | 受保护字段、领域规则不允许 | 可能已开始 | 返回明确业务结论，不自动重复执行 |
| Repository / 外部操作异常 | 数据库超时、外部 API 结果不确定 | 是或不确定 | 记录副作用证据，先只读对账，禁止当作输入修正 |
| 输出合同错误 | Handler 返回值不符合 `output_model` | 是 | 标为实现错误，保留真实执行状态，禁止模型猜测补救 |
| Provider 暂时故障 | 连接失败、限流 | 否 | 走独立的技术重试策略，不消耗业务参数修正语义 |

“技术重试”和“模型修正业务参数”必须分开计数和记录。前者是同一请求的基础设施恢复，后者是
模型重新生成不同的 Tool 参数；混在一起会让轮次上限和错误原因都失真。

## 10. 校验失败后必须返回什么

### 10.1 字段级错误的最小结构

每一项字段错误必须包含：

- `path`：从完整 Tool 参数根开始的 JSONPath；
- `json_pointer`：可供程序精确定位的 RFC 6901 路径；
- `relative_path`：业务 `input_model` 中的相对位置；
- `code`：稳定错误码，例如 `extra_forbidden`、`missing`；
- `required_action`：`add`、`delete`、`replace` 或 `rebuild`；
- `message`：通俗说明发生了什么；
- `suggestion`：下一轮具体怎么改；
- `preserve_paths`：必须保留的正确字段；
- `allowed_fields_at_parent`：该父对象允许的字段；
- `expected_shape`：当前 Tool 参数的最小正确形状。

使用模型输入转换器时，上述三个路径都必须指向模型实际看到的
`capability_input`，不能返回只存在于权威对象中的 `command.response.answer.value`。完整转换
后对象、权威 Schema 和路径映射保存在诊断日志；内部修正 ToolMessage 仍携带模型提交的完整
arguments 和原始 Pydantic 错误，但不再额外附上一份可供复制的深层权威对象。字段实际怎么改，
以已经映射的 `field_errors` 为准。

### 10.2 典型错误：把 `reason` 放错层级

被拒绝的参数：

```json
{
  "capability_input": {
    "operation": {
      "action": "status"
    },
    "reason": "想查看任务状态"
  },
  "selection_reason": "想查看任务状态"
}
```

只返回下面这段 Pydantic 文字是不够的：

```text
PlanRecommendationModelInput
reason
Extra inputs are not permitted
type=extra_forbidden
```

它没有告诉模型应该删除内层 `reason`，也没有提醒必须保留外层 `selection_reason`。更合适的
反馈形态如下：

```json
{
  "result": "REPAIR_REQUIRED",
  "execution_started": false,
  "retryable": true,
  "field_errors": [
    {
      "path": "$.capability_input.reason",
      "json_pointer": "/capability_input/reason",
      "relative_path": "reason",
      "code": "extra_forbidden",
      "required_action": "delete",
      "message": "capability_input 里不允许出现 reason。",
      "suggestion": "删除 $.capability_input.reason；不要删除最外层 $.selection_reason。",
      "preserve_paths": [
        "$.capability_input.operation",
        "$.selection_reason"
      ],
      "allowed_fields_at_parent": [
        "operation"
      ],
      "expected_shape": {
        "capability_input": {
          "operation": {
            "action": "status"
          }
        },
        "selection_reason": "填写选择该 Capability 的简短理由"
      }
    }
  ]
}
```

这个反馈把“错在哪里”和“怎样结束修正”都结构化了。模型下一轮无需猜测，也不会因为删除
所有 `reason` 而制造一个新的缺失字段错误。

### 10.3 修正 ToolMessage 必须标记为错误

用于让 ServiceAgent 重新生成参数的内部 `ToolMessage` 必须设置 `status="error"`。如果沿用
默认成功状态，模型可能把“参数被拒绝”理解成 Tool 已经执行完成，再用普通文本收尾。

模型可见内容应当包括清楚的修正指令；可信 `artifact` 可以保存结构化错误、被拒绝参数和关联
ID。不能只靠自然语言字符串承载状态。

### 10.4 “空错误”必须在业务边界内被正确分类

Pydantic `ValidationError`、Tool JSON 解析错误和输出校验错误应当在业务 Tool/Runtime 边界内
捕获并转换成明确的结构化错误。不能让它们穿透到 LangGraph 或 LangChain 外层后，被误归类
成内容为空的 Tool 异常。

错误分类时必须保留：

- 原始异常类型和正文；
- 结构化 `errors()` 明细；
- 发生阶段；
- `execution_started`；
- 是否允许模型修正；
- 关联的 Tool Call 和 Attempt。

外层框架可以继续负责调度，但不应负责猜测业务异常语义。实现该规则不要求修改 LangChain、
LangGraph 或 DeerFlow。

## 11. 有界修正循环怎样实现

### 11.1 使用独立预算

至少区分：

- 模型总轮次预算；
- Tool 参数修正预算；
- Provider 技术重试预算；
- Workflow 或 Convergence 的业务循环预算。

它们代表不同问题，不能共用一个模糊的 `max_rounds` 后只报“超过轮次上限”。

### 11.2 每轮重新提交完整参数

修正反馈可以指向单个路径，但下一轮应重新提交符合当前 Tool Schema 的完整 arguments，而不是
把一小段 JSON Patch 当作 Tool 参数。Runtime 每轮都从头校验完整 Model，避免前一轮的非法
字段被隐式保留。

### 11.3 用语义指纹识别停滞

同一种错误的指纹只应使用稳定语义，例如：

```text
错误类别 + 字段路径 + 错误码 + required_action
```

禁止把以下内容放进停滞指纹：

- 随机 Tool Call ID；
- 随机 `attempt_id`；
- 随机 `error_id`；
- 用户本轮具体错误值；
- Pydantic 异常的完整自由文本；
- 时间戳。

否则同一个错误每轮都会得到不同指纹，系统无法识别模型没有进步。

推荐处理方式：

1. 第一次出现：返回完整结构化修正说明；
2. 第二次连续出现同一语义错误：明确指出“你重复了同一错误”，对比应删除和应保留路径；
3. 第三次或修正预算耗尽：停止自动调用，返回稳定的协议失败结果，不继续盲目循环。

### 11.4 执行副作用是硬边界

`execution_started=True` 时，错误对象不得同时声明 `retryable=True`。如果外部结果不确定，应先
查询幂等记录、Attempt、副作用台账或业务对象的真实状态。没有证据时不能把同一写操作再执行
一遍。

## 12. Tool 结果和多轮续接

### 12.1 结果至少包含三部分

当前业务 Adapter 返回普通 `ToolMessage` 时，应明确区分：

- `content`：模型和用户可以理解的结果说明；
- `artifact`：程序可信的结构化结果、Interaction ID、Run ID 和续接上下文；
- `status`：`success` 或 `error`。

可展示文字不是可信状态，可信状态也不应只存在于一段文字里。

模型可见的 `content` 和结果投影同样遵守 5.4.2：默认使用三层以内的控制包装，直接给出状态、
当前必要数据和下一步。深层完整业务结果可以留在类型化 `artifact` 或 Repository，但进入下一
轮模型历史前必须按当前任务投影，不能把审计树再包成 `result.payload.data.snapshot` 后原样
回放。

等待用户回答时，`content` 内部还必须遵守“长正文只有一个权威位置”的规则：

- `message` 只放简短、确定性的状态摘要，例如“当前服务操作正在等待用户确认”；
- `display.text` 放本轮需要完整展示的唯一正文，例如客户档案草稿、Review 问题和候选项；
- `instruction` 只说明 Lead Agent 应怎样展示和结束本轮，不复制业务正文；
- 完整 `ServiceResponse`、Receipt 和 Repository 审计数据继续保留，模型可见投影变短不等于
  删除业务现场。

禁止把同一份客户档案、方案表或长 Prompt 同时放入 `message` 和 `display.text`。这种重复
不会提高准确性，反而会增加 Token、触发宿主的大结果外置，并诱使 Lead Agent 重复展示。
摘要应根据受控 Interaction 类型确定性生成，不能通过截取长正文前几百字符来伪装成摘要。

### 12.2 等待用户时保留真实 Interaction

Review、Confirmation、Input 和 Selection 等 Workflow Interaction 必须携带真实、仍待回答的
ID。下一轮续接应当：

1. 只检查紧邻上一用户轮次的消息窗口，不跨多轮历史搜索旧 Interaction ID；
2. 只有能通过当前 `VerticalServiceToolArtifact` 协议校验、且 `producer`、`service_id`、
   Tool 身份一致的业务消息，才有资格创建、覆盖或使 Continuation 产生歧义；
3. `read_file`、文件展示和其它不携带可信业务 Artifact 的普通宿主 Tool 只提供展示能力，
   必须从 Continuation 身份计算中排除，不能因为它出现在等待结果之后就宣布上下文损坏；
4. 不得维护 `read_file` 等 Tool 名称白名单。判断依据是业务 Artifact，而不是当前已知的
   宿主 Tool 名，否则新增另一个展示 Tool 后会再次出现同类错误；
5. 当前服务 ToolMessage 的 Artifact 缺失、损坏、服务不匹配，或同一窗口存在多个不等价
   待答身份时，必须失败关闭，不能把用户回答降级成全新请求；
6. 相同 Receipt 与响应指纹可以合并为同一稳定结果的等价重放；后续可信业务结果已经没有
   Continuation 时，旧等待视为已被覆盖，不能越过该结果向前恢复；
7. 找到 Artifact 后仍要在服务端再次核对 owner、scope、Run 和 Interaction 是否仍为
   `PENDING`；已回答、已取消或不属于当前主体时确定性拒绝。

“普通 Tool 不影响 Continuation”只表示它没有业务控制权，不表示所有后续业务 Tool 都可以
忽略。是否属于业务消息必须先依据严格 Artifact 分类，再进行服务身份、Receipt、指纹和
Continuation 的合并与歧义判断。

### 12.3 入站 Continuation 在同一次 Agent Run 内只能消费一次

Adapter 找到的入站 Continuation 表示“本轮用户正在回答紧邻上一轮的哪个待答项”。它是一次
性的入场定位，不是同一个 ServiceAgent 多轮循环可以反复使用的长期授权。

当 ServiceAgent 先回答旧 Confirmation，随后又读取状态、构造修改后的新业务参数时，Runtime
必须同时维护两份请求视图：

- 原始 `ServiceRequest` 永久保留 Continuation，用于 Receipt、审计和故障还原；
- 同轮后续 Capability 使用的有效请求，在 Interaction 已经 CAS 成功保存后清除该
  Continuation。

清除必须发生在持久化成功之后。输入校验失败、状态冲突或 Repository 异常时不得提前清除，
否则用户回答尚未落盘，系统却失去了合法重试目标。

同一时刻还必须刷新模型可见状态：

1. 从本地 `pending_interactions` 删除已经解决的 Interaction；
2. 追加 Runtime 生成的已解决摘要，明确旧 ID 已失效；
3. 没有其它待答项时，从下一轮真实 Tool 绑定中移除 `service_resolve_interaction`；
4. Tool Schema、参数索引、候选 Tool 日志和 `bound_model` 必须一起刷新，不能只改 Prompt；
5. Runtime 在每次 Capability 执行前仍读取和复核 Repository，模型侧刷新不能替代状态校验。

Confirmation 只能在 owner、scope、service/version、Invocation、完整规范化参数、批准结论和
一次性消费标记全部匹配时授权。状态分支应有明确语义：已批准且参数相同可复用；已拒绝且
参数相同确定性结束；已解决但参数变化应创建新的 Confirmation；相同 Pending 复用原等待项；
不同参数的 Pending 不得并排覆盖；已消费、身份不符或记录丢失必须失败关闭。禁止把这些情况
再次压成一个无法判断方向的 `pre_execution_state_rejected`。

### 12.4 防止同一 Lead Run 重复调用

Prompt 中写“不要重复调用”只能降低概率，不能形成保证。具有创建任务、回答 Interaction 或
写数据能力的服务必须有持久化请求收据、幂等键或等价机制，防止同一 Lead Run 的重复 Tool
Call 产生第二次副作用。

当前 DeerFlow 业务 Adapter 使用公开的 LangChain `ToolMessage` 协议，不额外创建可展示的
`AIMessage`，也不依赖 `Command(goto=END)` 修改 DeerFlow 固定图。这个实现规则用于避免一轮
同时产生两条不同来源的等待消息，并让受控 metadata 跟随唯一的 Tool 结果。

## 13. 诊断日志规范

### 13.1 一条事件使用一个完整 JSON 对象

除日志框架自动添加的时间、级别、logger 名等固定前缀外，业务日志正文应当是一个完整 JSON
对象。不要把同一个事件拆成多行 Python repr、半段 JSON 加半段自由文本，否则后续很难按
字段查询和还原。

建议的公共字段：

```json
{
  "event": "service_agent_capability_input_validation_failed",
  "request_id": "...",
  "service_id": "...",
  "capability_id": "...",
  "attempt_id": "...",
  "phase": "input_validation",
  "execution_started": false,
  "service_request": {},
  "user_request": "...",
  "model_messages": [],
  "tool_schema": {},
  "model_response": {},
  "raw_tool_call": {},
  "raw_arguments_text": "...",
  "parsed_arguments": {},
  "validation_exception_text": "...",
  "validation_errors": [],
  "repair_response": {},
  "stack_trace": "..."
}
```

字段可以按事件增减，但 `event`、关联 ID、阶段和 `execution_started` 应保持稳定。

### 13.2 损坏 JSON 必须保留原始文本

JSON 无法解析时，`parsed_arguments` 本来就不存在。如果只记录解析异常，就会丢失最重要的
证据。必须记录 Provider 返回的完整 `raw_arguments_text`，包括截断位置、转义字符和结尾。

同样地，疑似无效 Tool Call 不能只打印 Tool 名；还要记录完整原始 arguments、模型响应、
实际绑定的 Tool Schema 和当轮消息历史。

但“日志完整”不等于“把坏 JSON 再交给模型”。ServiceAgent 和 WorkflowAgent 的下一次修正
调用必须使用一份单向生成的安全摘要：

- 不回放被拒绝的 `AIMessage`，避免留下悬空 Tool Call；
- 不包含坏 arguments、随机 Tool Call ID、Provider 异常正文、字符位置或完整 Tool Schema；
- 只包含当前 Tool 名、稳定语法类别、是否疑似末尾截断、根层必填形状和“从参数根重新生成
  完整 Tool Call”的明确动作；
- 下一轮仍通过 Provider 绑定取得完整当前 Schema，不在修正正文中再复制一份；
- 可解析但没有通过 Pydantic 的合法 JSON 仍使用字段级反馈，不能因为本条而删掉
  `field_errors`、允许字段和保留路径。

坏 JSON 的停滞指纹同样不能包含 Tool Call ID、字符位置、参数长度、坏 JSON 正文或 Provider
自由文本。同一模型连续在不同位置漏掉闭合符号，仍应被识别为相同语义错误。

### 13.3 Pydantic 错误必须同时保留两种形态

- 完整异常正文，方便人工阅读和复现；
- `errors()` 等结构化明细，方便程序生成字段路径和修正动作。

只留其中一种都不够：正文可能不稳定、难以解析；结构化明细又可能缺少完整上下文和嵌套输入。

### 13.4 记录模型真正看到的内容

排查模型能力、Prompt 或 description 问题时，必须能够回答：

- 当轮完整模型消息是什么；
- 实际绑定给 Provider 的 Tool Schema 是什么；
- 动态投影后删掉了哪些分支；
- Provider 返回的完整 `AIMessage` 和 Tool Calls 是什么；
- 模型生成的原始 arguments 与解析后对象分别是什么；
- Runtime 用哪一份完整业务 Schema 做最终校验；
- 反馈给下一轮模型的 ToolMessage 是什么。

只查看源代码里的 Prompt 或 Model 不足以回答这些问题，因为运行时可能做过模板渲染、状态
注入、Schema 投影或 Provider 格式转换。

### 13.5 日志数据管理

当前项目为了定位复杂模型协议问题，要求完整保留客户业务数据和失败现场，不在代码中做业务
字段脱敏。相应地，部署和运维必须：

- 限制 `debug.log` 等文件的读取权限；
- 设置合理的保存时长和清理策略；
- 限制日志复制、上传和外发；
- 对真实生产日志建立访问审计；
- 禁止把 API Key、密码、Session、Authorization Header 等平台秘密放进业务日志。

调试完整性和日志安全不是二选一：业务现场由代码完整记录，访问范围由运行环境严格控制。

### 13.6 Continuation 分类日志要区分“忽略”和“拒绝”

当 Adapter 成功忽略 `read_file` 等普通 Tool 并恢复 Continuation 时，可以记录轻量 DEBUG
事件，包含 Tool 名、Call ID、状态和“无业务控制权”的原因，不必再次复制长文件正文。

当当前服务 Artifact 损坏、服务身份不一致、等待被后续业务结果覆盖或存在多个待答身份时，
必须记录 ERROR 事件。该事件应包含紧邻用户轮次的完整消息现场、解析后的 Artifact、校验错误
和稳定 `reason_code`，使开发者能够判断是展示 Tool 被正确忽略，还是业务可信链真正断裂。

### 13.7 ServiceAgent 每轮都要记录 Tool 选择结果

只在 Tool 参数失败时写日志，会漏掉两类重要现场：模型没有选择任何 Tool，以及模型虽然选择
成功，但选错了业务能力。`ServiceAgent` 每次拿到模型响应后、进入参数解析和 Handler 之前，
应统一记录 `service_agent_tool_selection`；如果连模型都没有调用，因为当前没有任何可用
Capability 和待处理 Interaction，也要使用同一个事件记录 `no_candidate_tool`。

事件至少包含：

- 当前 `ServiceAgent` 的 `service_id`、服务版本、模型配置、模型运行时类型和 Prompt 版本；
- `request_id`、模型轮次、模型是否实际调用；
- `selection_result`，区分没有候选、没有选择、选择一个、选择多个、未知 Tool 和损坏 Tool；
- 当前唯一选中 Tool（如果恰好一个）、模型返回的全部 Tool Call 和损坏 Tool Call；
- 本轮实际绑定给模型的全部候选 Tool 名、description 和 parameters，并标明 Capability Tool
  还是服务控制 Tool；
- 完整 `ServiceRequest`、模型实际看到的消息和完整 `AIMessage`；
- 焦点、实例、Run、待处理 Interaction 的路由摘要；
- 当前修正次数、此前 Tool Call 数量和本轮模型用量。

这条日志只表示“模型选择了什么”，不能表示 Tool 已校验或执行成功。参数拒绝、TargetPolicy
拒绝和 Handler 结果仍由后续独立事件记录，并通过 `request_id`、`round`、`tool_call_id` 关联。
选择日志会包含完整用户原话、Tool 参数和 Schema，继续遵守本章的访问权限与保存时长要求。

### 13.8 任何 Workflow 终态失败都必须保留根因，并穿透任务树

失败不能只保存一段 `error: str`，再在 Workflow Run、Supervisor、Subworkflow 和 Service
Capability 每一层重新生成“子任务失败”“能力失败”等摘要。这个要求不只适用于 Handler：
Workflow Result Contract、Evaluator、Human prompt builder、Loop 耗尽、Supervisor 状态归约
和 child 对账也都可能让任务进入 `FAILED`。任何一条路径遗漏根因，都会使最深层掌握的错误
逐级丢失，最终只剩 `capability_reported_failed_status`。

工作流公共层应当保存一份强类型根因，至少包含：

- 稳定 `failure_id` 和 `reason_code`；
- 真正失败的 Workflow、Task、iteration，以及存在时的真实 Step、attempt 和 execution ID；
- 异常类型和可读正文；
- 字段级路径、实际错误值、当前允许值和明确处理建议。

普通 Skill、Dispatch 和 Subworkflow 创建失败发生在真实 `WorkflowStep`，步骤身份必须完整填写。
Workflow Scope Evaluator 和 Result Contract 没有真实 Step，步骤字段必须保持为空；禁止伪造
`__workflow__` 之类的节点只为复用 Step 级日志函数。

任务树向上汇总时只能复制这份根因，不能改写原始身份：

- Workflow Run 失败后，Supervisor 复制 Run 的根因；
- Subworkflow child 失败后，父步骤和父 Task 复制 child 的根因；
- Service Workflow 结果和只读 Probe 继续携带同一根因；
- 外层 `ServiceErrorEnvelope` 可以保留自己的状态归约码，但不能用它覆盖 Workflow
  `reason_code`；
- Adapter 的模型可见错误必须包含该根因，使 Lead Agent 能说明真实失败，而不是建议用户
  盲目重复整项服务。

持久化根因用于状态传播，不应无界复制完整客户档案、全部依赖输出和 traceback。完整现场由
最接近失败位置的日志保存：Handler 路径至少包含完整、已校验的 `SkillExecutionContext`、
`prepared_input`、依赖输出、异常正文和 traceback；任务级路径应包含 Task、Loop、Candidate、
Evaluator 定义、Policy、Workflow Run、Result 输出或 child 快照中该路径掌握的完整现场。
Handler 已开始后的错误不能进入模型参数修正，也不能自动重放 Handler。

任务树提交 `TaskStatus.FAILED` 前必须有统一不变量检查。若未来新增路径只写了 `status/error`
而没有创建 `WorkflowFailure`，最后防线应生成
`workflow_terminal_failure_detail_missing` 并记录完整 Task 快照。该兜底用于暴露框架漏点，
不能代替在原始失败分支记录真实异常。终态 child 缺少根因、child 引用丢失、Workflow Run
身份不一致等情况也必须使用单独的稳定 `reason_code`，不能继续传播 `None`。

## 14. 开发和评审时应验证什么

### 14.1 合同级检查

- 从 `input_model` 生成的 Schema 能否独立说明完整结构；
- 如果存在 `model_input_model`，它能否独立说明模型实际输入，并与转换器成对装配；
- 模型输入、权威输入和模型可见输出的控制包装分别有多少层，超过三层的理由是什么；
- 所有嵌套对象是否都有明确类型；
- 判别联合能否排除非法字段组合；
- `extra="forbid"` 是否位于真正的模型输入边界；
- Prompt、description、示例和 Schema 是否使用相同字段名；
- 系统派生字段是否已经从模型输入中移除；
- 业务金额、币种、单位、范围和枚举是否明确。

### 14.2 失败级检查

至少覆盖以下输入：

- 缺必填字段；
- 多余字段；
- 字段放错层级；
- 判别字段与分支内容不一致；
- 数值范围或跨字段关系不合法；
- 损坏或被截断的 Tool JSON；
- 模型输入合法但转换器失败、Runtime 注入字段无效或权威错误无法映射；
- 权威业务错误能映射回模型字段，以及不能映射时是否失败关闭；
- 旧 Interaction ID、错误主体和已回答 Interaction；
- 连续两次、三次重复同一语义错误；
- Handler 执行前失败与执行后失败。

每个失败都要核对：错误分类、`execution_started`、是否可修正、字段路径、修正动作、保留路径、
ToolMessage status、日志完整性和最终结束方式。

### 14.3 成功级检查

- 模型第一次生成合法 Tool Call 的比例；
- 修正后成功的比例和平均修正轮数；
- 相同错误连续出现的比例；
- Tool Schema 的大小和模型输入 Token；
- 模型可见入参和返回的控制包装深度；
- 转换前模型输入与转换后权威输入是否保持同一业务值；
- Handler 是否只执行一次；
- 等待用户时是否保留真实 Interaction；
- 普通推理文字是否可能被误判为成功；
- Adapter 是否生成重复可展示消息；
- Tool 结果能否在下一轮安全续接。

### 14.4 测试层次

后续开发应根据风险选择以下验证层次：

1. Model 和 JSON Schema 合同测试；
2. Runtime 参数校验与结构化反馈测试；
3. 修正预算和语义停滞测试；
4. Handler 未执行、只执行一次和副作用对账测试；
5. Adapter 的 ToolMessage / artifact 续接测试；
6. 使用实际 Provider 的受控多轮测试；
7. 真实服务入口的端到端测试。

单元测试不能证明某个 Provider 一定会遵守 Schema，真实模型测试也不能替代确定性的合同测试。
两者解决的问题不同。

## 15. 常见反模式

下面做法看起来省事，但应当在设计或评审阶段阻止：

- 用 `dict[str, Any]` 接收复杂嵌套业务参数；
- 用 `payload.data.result.value` 一类无业务含义的单字段外壳制造深层 JSON；
- 为了表面上减少层级，把强类型领域对象改成 JSON 字符串、任意字典或平行数组；
- 另外定义浅层模型 Schema，却没有公共确定性转换、权威复核和错误路径映射；
- 浅层转换失败后自动尝试旧的深层模型格式；
- 把转换后的深层权威对象原样放进下一轮模型修正消息；
- Prompt 要求填写 Schema 中不存在或被禁止的字段；
- Schema 暴露系统字段，再靠 Prompt 让模型不要填；
- Provider 外壳、公共 Tool 外壳和业务对象都使用 `arguments`；
- 不同层级的原因字段全部叫 `reason`；
- 只返回 Pydantic 原始错误，不告诉模型具体修正动作；
- 修正消息使用成功状态；
- 用随机 ID 和完整异常正文计算重复错误指纹；
- 参数错误、网络重试和业务 Loop 共用一个轮次上限；
- Handler 开始后仍自动重新调用带写操作的 Tool；
- 把普通 `AIMessage.content` 当成 Capability 成功结果；
- 让模型从长历史中猜旧 Interaction ID；
- 有可信入站 Continuation 时，仍把 `service_resolve_interaction` 与所有普通 Capability 并列；
- 把同一份等待正文同时放进 `message` 和 `display.text`；
- 看到等待结果后出现任意 `ToolMessage` 就判定 Continuation 无效；
- 为 `read_file`、`present_files` 等普通 Tool 建名称白名单来维持 Continuation；
- 动态收窄 Schema 后跳过完整 Model 和状态复核；
- 动态 Schema 投影失败后静默回退到更宽的完整 Schema；
- 只约束 Tool 输入，却允许 Handler 返回任意字典或用 `None` 表示成功；
- 把 Repository 内部 JSON Patch/JSON Pointer 直接暴露给模型修改复杂文档；
- 让 AI Evaluator 回填 revision、进展指纹或任意评分字典；
- 包含 LLM 的 Dispatch、Subworkflow 或 Evaluator 只调用模型一次，失败后既无结构化反馈也无独立预算；
- 明明可以从强类型依赖确定复制 Subworkflow 输入，却仍调用 LLM，或在 Mapper 失败后静默回退到 LLM；
- 只记录异常摘要，不记录原始 Tool JSON、Schema 和消息历史；
- 把日志中的坏 JSON、随机 Tool Call ID 和完整 Schema再次复制到模型修正 Prompt；
- 把完整审计历史不加投影地反复回放给模型；
- 只限制历史条数，不限制单项和总上下文大小；
- 让模型填写随后必然被 Handler 覆盖的 warning、合计或系统字段；
- 允许 AI Evaluator 每轮自由发明评分维度名称；
- 保留没有任何执行器消费的 `max_attempts`、`allowed_tools` 等“未来配置”；
- 一次让模型生成多个巨大完整方案，再把截断归因于模型不听话；
- 重命名 Python Tool 后只修改示例配置，让实际 `config.yaml` 继续引用已删除符号；
- 在已退役 Tool 旁保留“取消注释即可恢复”的配置片段；
- 为避免修改业务层，转而修改 LangChain、LangGraph 或 DeerFlow 的通用图行为。

## 16. 开发前检查清单

开始编码前，开发者应当能清楚回答：

- [ ] 用户是在选择 Tool、选择服务，还是只表达业务意图？
- [ ] 哪一层负责选择具体 Capability？
- [ ] 每个输入字段由用户、模型、Runtime 还是 Handler 产生？
- [ ] 哪些 ID 和状态必须由系统绑定？
- [ ] `input_model` 是否足够表达所有合法分支并排除非法组合？
- [ ] Tool 入参和模型可见返回的控制包装分别有多少层，是否默认不超过三层？
- [ ] 超过三层时，每一层是否都有不能删除的业务含义并已写入设计或交接说明？
- [ ] 如果权威输入较深，是否需要成对的 `model_input_model` 和确定性转换器，而不是让模型
      复制 Runtime 已知字段？
- [ ] 转换后的每个可修正权威路径怎样映射回模型路径，哪些路径由 Runtime 控制？
- [ ] 输出怎样证明 Tool 真正成功执行？
- [ ] 语义不同的审阅或评价步骤是否各有专用结果 Model，而不是共用 `content: str`？
- [ ] 该 Tool 是否有写操作或外部副作用？
- [ ] 哪些错误可以自动修正，修正预算是多少？
- [ ] Handler 开始后怎样判断真实执行状态？
- [ ] 一次请求处理时间或串行 Capability 执行时间可能超过初始租约吗？如果可能，两类租约
      是否分别配置并定期续租？
- [ ] 续租失败后怎样阻止旧执行者提交结果，并依据 Attempt/Workflow 现场保守对账？
- [ ] 等待用户时，Interaction 如何安全进入下一轮？
- [ ] 等待结果的完整正文是否只存在于一个模型可见字段？
- [ ] Continuation 分类是否依据可信业务 Artifact，并排除普通展示 Tool？
- [ ] Interaction 成功解决后，入站 Continuation 是否只在同一 Agent Run 内消费一次？
- [ ] 入站服务级 Continuation 是否在第一轮独占 Tool，并把 ID、回答类型和候选值收窄到
      当前真实 Interaction？
- [ ] Confirmation 批准后是否只允许精确 deferred Capability，拒绝后是否移除了旧授权目标？
- [ ] 本地待答项、真实 Tool 绑定、参数索引和候选 Tool 日志是否同步刷新？
- [ ] Confirmation 的批准、拒绝、参数变化、Pending、已消费和身份错误是否分别归约？
- [ ] 出错时日志能否完整恢复模型看到和生成的内容？
- [ ] 当前 Schema 是否大到需要状态投影、拆分或分步生成？
- [ ] 哪些内容只应进入审计历史，哪些内容才应回放给模型？
- [ ] Draft 与正式结果中的每个字段是否只有一个明确所有者？
- [ ] Subworkflow 每个 child 字段能否确定性取得；调用边是否显式选择了 `MAPPER` 或 `LLM`？
- [ ] Mapper 是否只读取业务投影和固定快照，且没有外部副作用或 LLM 回退？

任何一个问题答不清，都应先补设计，而不是先写 Prompt 试运行。

## 17. 代码评审检查清单

- [ ] 没有转换器时，Tool Schema 与运行时 `input_model` 来自同一权威定义；有转换器时，
      Tool Schema 来自封闭的 `model_input_model`，转换结果仍通过权威 `input_model`；
- [ ] `model_input_model` 与 `model_input_adapter` 成对装配；转换器同步、无副作用，不访问
      Repository、数据库、外部接口或 LLM；
- [ ] 转换器声明了完整路径映射和 Runtime 控制路径；无法映射或受控字段错误不会交给模型
      修正；
- [ ] 内部调用继续提交权威输入，浅层协议没有形成两种模型格式的兼容回退；
- [ ] 模型可见入参和返回的控制包装默认不超过三层；超过时有明确理由，且没有无含义的
      单字段包装；
- [ ] 没有任意嵌套 `dict`、重复 Schema 或 Prompt/Model 冲突；
- [ ] 字段名在各层级不歧义；
- [ ] description 说明使用时机、限制、副作用和结束语义；
- [ ] 示例与当前 Schema 一致；
- [ ] 动态 Schema 只依赖可信状态，Runtime 仍做完整复核；
- [ ] 主体型 Capability 配置了 `subject_resolver` 时，不会因 Tool 绑定前尚无预绑定主体而
      被 Catalog 提前过滤；Runtime 仍在执行前强制校验解析结果；
- [ ] `requires_subject=True` 的 Workflow 在创建 Task 前已经得到主体，Node/Handler 没有
      `bind_subject_id` 或其它晚绑定通道；
- [ ] 启动前缺失主体事实时使用无实例的 Service Input；公共层没有把主体 ID 错误等同于
      某一份领域文档必须存在；
- [ ] 动态投影失败会关闭调用，投影结果没有扩大字段、删除必填项或留下失效 `$ref`；
- [ ] Catalog 能在启动期拒绝模型可见输入和输出里的 `Any`、裸 `dict` 和开放对象；
- [ ] 每个活动 Skill/Capability 都有正式 `output_model`，非失败结果不会绕过输出校验；
- [ ] Repository 通用 Patch、任意字典和审计对象已投影成领域专属输出，没有直接进入 Agent 上下文；
- [ ] 输出中的状态、动作和结论使用 Enum/判别联合，没有退化为任意字符串；
- [ ] 不同审阅维度使用各自的封闭结果合同，下游会再次校验并确定性展示全部字段；
- [ ] 每条 Subworkflow 调用边都携带完整 handoff 配置；Mapper 名称由父 Workflow 局部绑定
      并在 Catalog 启动期校验；
- [ ] Mapper/LLM 结果都通过 child 精确 `input_model` 校验并保存统一 handoff Decision；
- [ ] Mapper 路径没有模型消息或 Usage，异常不会变成 `REQUEST_INPUT` 或 LLM 回退；
- [ ] 错误包含绝对路径、稳定错误码、修正动作和保留路径；
- [ ] 修正 ToolMessage 使用 `status="error"`；
- [ ] 修正有独立预算，并能识别重复语义错误；
- [ ] 损坏 JSON 的修正消息不含坏 arguments、随机 Tool Call ID、Provider 正文或完整
      Schema；完整现场只进入受控日志；
- [ ] 执行后错误不会自动重复副作用；
- [ ] Request Receipt 与 Invocation 没有共用同一个租约配置；两种心跳都核对当前 token、
      状态和未过期条件；
- [ ] 续租不会增加业务 revision/更新时间，普通业务保存不会覆盖物化租约字段；Receipt 接管
      和最终提交仍有 token/到期时间围栏；
- [ ] 续租丢失采用失败关闭，晚到 Handler/Workflow 结果不会提交，也不会自动重放；
- [ ] 成功只来自真实 Tool 结果；
- [ ] 受控状态保存在 artifact 或 Repository，不只存在于文字；
- [ ] 有可信入站 Continuation 时，普通 Capability 和结束 Tool 不会与回答 Tool 同轮竞争；
- [ ] 等待正文只进入 `display.text`，`message` 和 `instruction` 没有重复长业务内容；
- [ ] 普通 ToolMessage 不会覆盖受控 Continuation，损坏的当前服务 Artifact 仍会失败关闭；
- [ ] 模型历史按完整逻辑轮次裁剪，旧 assistant 自由正文不会与当前权威快照竞争；
- [ ] `ServiceAgent` 的模型焦点仍属于当前活动实例；普通新请求已经排除旧的已解决
      Interaction；
- [ ] 历史数量、单项大小和总上下文都有明确预算，失败日志仍保留压缩前状态；
- [ ] AI Evaluator 的评分维度由定义声明并在 Schema/Runtime 双重复核；
- [ ] Definition 中没有运行时从不读取、却看起来已经生效的治理字段；
- [ ] 日志正文是可解析的完整 JSON，并包含原始 arguments 和实际 Schema；
- [ ] Handler、Result Contract、Evaluator、Loop、Supervisor 和 child 对账等所有终态失败
      是否保存最深层强类型根因，并在 Run、Supervisor、父 Workflow、Service 和 Adapter
      之间保持同一 `failure_id`；
- [ ] ServiceAgent 每轮都记录统一的 Tool 选择事件；没有候选、没有选择、选择多个和损坏
      Tool Call 都能与正常单选使用同一字段结构查询；
- [ ] 当前 `config.yaml`、`config.example.yaml`、Python 导出和 Catalog 使用同一个 Tool 名；
- [ ] 没有为了业务问题修改 LangChain、LangGraph 或 DeerFlow 通用代码；
- [ ] 相关规范、架构说明和工作交接文档已经同步更新。

## 18. 线上故障排查顺序

遇到 Tool 调用失败时，按下面顺序排查，避免一开始就归因于模型能力：

1. 找到同一 `request_id`、`attempt_id` 和 Tool Call 的完整 JSON 日志；
2. 查看模型实际收到的消息和 Tool Schema；
3. 查看 Provider 返回的完整 `AIMessage` 与 `raw_arguments_text`；
4. 对比原始 arguments、模型输入对象、确定性转换后的权威对象和两份完整 Schema；
5. 判断是 JSON 语法、外壳、模型输入 Model、转换层、权威业务 Model、目标状态、Handler
   还是输出错误；
6. 查看反馈给模型的修正消息是否指出了准确动作；
7. 查看模型是否重复同一语义错误，以及系统是否正确识别；
8. 核对 Handler 是否开始、有无写入或外部副作用；
9. 再判断主要原因属于 Model 能力、Prompt、description、Schema、状态投影、Runtime 或 Provider；
10. 修复后把可复用结论更新到本指南，而不是只留在一次故障记录中。

## 19. 当前仓库中的实现参考

下面文件是本指南第一版的主要实现依据：

- [`../../src/business_platform/services/agent.py`](../../src/business_platform/services/agent.py)：
  Capability Tool 公共外壳、浅层模型 Schema、模型调用、坏 JSON 安全反馈和有界修正；
- [`../../src/business_platform/services/tool_protocol.py`](../../src/business_platform/services/tool_protocol.py)：
  公共字段名、JSONPath、JSON Pointer、允许字段和最小正确结构；
- [`../../src/business_platform/services/models.py`](../../src/business_platform/services/models.py)：
  `ServiceFieldError`、`ServiceErrorEnvelope`、Attempt、Completion Policy 等协议 Model；
- [`../../src/business_platform/services/orchestration.py`](../../src/business_platform/services/orchestration.py)：
  Attempt 后模型输入校验、确定性转换、权威输入复核、错误路径映射和执行边界；
- [`../../src/business_platform/services/catalog.py`](../../src/business_platform/services/catalog.py)：
  Capability 模型输入转换合同、成对装配、启动期输入/输出审计和动态 Schema 投影安全复核；
- [`../../src/business_platform/workflows/agent.py`](../../src/business_platform/workflows/agent.py)：
  Skill、包含 LLM 的 Dispatch 和 Subworkflow handoff 的唯一 Tool、坏 JSON 隔离、稳定停滞
  指纹、有界修正及完整诊断；
- [`../../src/business_platform/workflows/dispatching.py`](../../src/business_platform/workflows/dispatching.py)：
  Dispatch 的 Rule 硬过滤、Rule/LLM 归约、Confirmation 策略和单目标投影；
- [`../../src/business_platform/workflows/catalog.py`](../../src/business_platform/workflows/catalog.py)：
  活动 Workflow Task/Skill 输入 Schema、正式 Skill 输出 Schema、Mapper 局部绑定和调用边
  名称的启动期审计；
- [`../../src/business_platform/workflows/registry.py`](../../src/business_platform/workflows/registry.py)：
  Handler 返回后的正式输出校验边界，以及同步/异步 Subworkflow Input Mapper 的局部调用协议；
- [`../../src/business_platform/workflows/engine.py`](../../src/business_platform/workflows/engine.py)：
  Mapper/LLM handoff 归一、child Model 复核、Interaction、恢复和 Convergence 重跑语义；
- [`../../src/business_platform/workflows/evaluation.py`](../../src/business_platform/workflows/evaluation.py)：
  AI Evaluator 的最小模型字段、类型化评分、有界修正和可信系统字段注入；
- [`../../src/business_platform/verticals/insurance/plan_service.py`](../../src/business_platform/verticals/insurance/plan_service.py)：
  保险方案浅层 `operation`、模型输入到权威 `command` 的确定性转换、状态 Schema 投影、
  Prompt 和 description；
- [`../../src/business_platform/integrations/deerflow/service_tools.py`](../../src/business_platform/integrations/deerflow/service_tools.py)：
  Lead Agent 与垂直服务之间的 ToolMessage 和可信 artifact 边界。

相关故障证据和实施进度仍保留在：

- [`../work-progress/SERVICE_AGENT_TOOL_ARGUMENT_REPAIR_PROGRESS.md`](../work-progress/SERVICE_AGENT_TOOL_ARGUMENT_REPAIR_PROGRESS.md)；
- [`../work-progress/INSURANCE_PLAN_LIVE_TEST_BUG_ANALYSIS_AND_FIX_HANDOFF.md`](../work-progress/INSURANCE_PLAN_LIVE_TEST_BUG_ANALYSIS_AND_FIX_HANDOFF.md)；
- [`../work-progress/WORKFLOW_TOOL_JSON_DIAGNOSTICS_PROGRESS.md`](../work-progress/WORKFLOW_TOOL_JSON_DIAGNOSTICS_PROGRESS.md)；
- [`../work-progress/TOOL_ARGUMENT_SAFE_REPAIR_AND_SHALLOW_MODEL_INPUT_PROGRESS.md`](../work-progress/TOOL_ARGUMENT_SAFE_REPAIR_AND_SHALLOW_MODEL_INPUT_PROGRESS.md)。

规范负责长期规则，交接文档负责说明当时为什么改、改到哪一步。后续不要把两者合并成一份
不断增长、难以阅读的故障流水账。

## 20. 已检视范围与待检视范围

第一版不能假装已经覆盖所有 Tool。当前状态如下：

| 范围 | 当前状态 | 后续动作 |
| --- | --- | --- |
| `ServiceAgent` Capability 公共协议 | 已专项检视，并增加模型输入到权威输入的公共确定性转换、双重校验和路径映射 | 后续接入新业务时核对转换器纯度和三层控制包装 |
| 保险方案 Primary Capability | 已结合真实多轮故障检视，受控 Interaction 回答已断代改用浅层 `operation` | 按项目测试安排继续观察不同 Provider 的首次成功率和修正效果 |
| 客户档案 Service Capability | 已完成静态专项检视：模型事实、版本/证据所有权、确认、输出合同和启动期 Schema 审计已落实 | 后续按项目测试安排观察真实模型首次成功率 |
| 教学指导服务 | 已迁移为垂直服务，并完成强类型命令、动态 Interaction Schema、Workflow Skill 输出合同检视 | 后续按项目测试安排观察长文本 Provider 限制和并行实例选择 |
| `insurance_coverage_review` | 已确认没有产品入口，停止常规维护 | 只在删除历史模块或处理安全问题时单独评估 |
| WorkflowAgent 原生 Tool | 已完成 Skill、Dispatch、LLM Subworkflow handoff、AI Evaluator 的静态协议检视和公共修正；损坏 JSON 已与重试 Prompt 隔离，停滞指纹不再受随机 Tool Call ID 扰动；Rule-only Dispatch 与 Mapper handoff 不调用模型 | 后续按项目测试安排验证不同 Provider 的 Tool Schema 行为 |
| Lead Agent 业务 Tool | 已完成 `business/src` 现有产品入口静态检视；Lead 只见客户档案、保险方案、教学三个垂直服务 Tool | 新服务继续遵守“一个服务一个 Lead Tool” |
| DeerFlow 内置、MCP 和社区 Tool | 不属于本指南第一版的业务实现结论 | 如需统一全仓规范，先阅读对应模块 `AGENTS.md` 并专项检视 |
| 其它模型 Provider | 当前以现有 DeepSeek 调用经验为主 | 验证 Tool Schema、严格模式、截断和错误返回差异 |

后续完成上述检视后，必须回到本节更新状态，并将新的通用结论合并到正文。不要只新增一篇
互相重复的临时说明。

## 21. 规范更新流程

出现以下情况时，应当更新本指南：

- 新增一种 Tool 公共外壳或 Agent 层级；
- 更换模型 Provider，Schema 或 Tool Calling 行为发生变化；
- 真实测试发现模型持续出现一种新的结构错误；
- 错误反馈、重试、Interaction 或副作用策略发生变化；
- 某条规则被证明只适用于局部模块；
- 专项检视覆盖了本节列出的待检视范围。

更新步骤：

1. 在 `work-progress/` 保存真实问题、日志位置、分析和实施进度；
2. 判断哪些结论可以跨具体业务复用；
3. 修改本指南的规则、示例、检查清单和适用范围；
4. 更新本页的“已检视范围”和下方变更记录；
5. 核对根 `AGENTS.md` 与模块开发约定是否一致；
6. 在代码评审说明中指出规范是否发生变化。

## 22. 变更记录

| 版本 | 日期 | 变化 |
| --- | --- | --- |
| 2.10 | 2026-08-30 | 增加模型输入到权威 Capability 输入的公共确定性转换规则、双重校验、路径映射和失败关闭；规定模型可见 Tool 入参及返回的控制包装默认不超过三层，禁止无意义单字段包装；明确损坏 Tool JSON 完整现场只进日志，模型修正仅接收稳定安全摘要；更新保险方案浅层 `operation` 示例。 |
| 2.9 | 2026-08-28 | 增加 Service Request Receipt 与 Invocation 长执行续租规则：拆分配置，按各自租约三分之一心跳；续租原子核对 token、状态和未过期条件，不修改业务 revision；Receipt 接管/终态与 Invocation 晚到结果继续使用 fenced commit；失租失败关闭并禁止自动重放。 |
| 2.8 | 2026-08-24 | 增加 Subworkflow 确定性 Input Mapper 规则：handoff 策略位于调用边，MAPPER/LLM 必须显式互斥，Mapper 按父 Workflow 局部绑定并只读取业务快照，两种来源统一通过 child Model 和 handoff Decision；禁止模型用量伪造、错误型 REQUEST_INPUT 与 LLM 回退，并明确恢复和 Convergence 重跑语义。 |
| 2.7 | 2026-08-24 | 将 Workflow Router 硬切换为 Dispatch；明确 `selector=RULE/LLM/RULE_AND_LLM` 与 `confirmation=ALWAYS/WHEN_AMBIGUOUS/NEVER` 的独立职责，规定 Rule-only 不创建模型协议、Rule 是 LLM 的硬过滤器、冲突才进入歧义处理，并补充 `dispatching.py` 检视入口。 |
| 2.6 | 2026-08-14 | 增加 Workflow 内部输入与业务输入的公共投影规则：保留完整 `TaskInstance` 供 Repository/审计，Handler、Evaluator、Dispatch、Subworkflow Agent 和 `WORKFLOW_RUN` 只使用去除 `__workflow_parent__` 的业务快照；投影失败必须记录完整 JSON 诊断。 |
| 2.5 | 2026-08-14 | 把强类型失败链从 Handler 扩展到所有 Workflow 终态失败：补充任务级失败位置、Result Contract、Evaluator/Human prompt builder、Loop、Supervisor、Workflow Run 用量归集、child 对账和终态无根因统一围栏的规则。 |
| 2.4 | 2026-08-14 | 根据保险方案 `calculate-premiums` 执行后失败但只返回通用状态的问题，新增 Handler 失败强类型根因、任务树原样传播、Service/Adapter 向上传递和完整 Handler 现场日志规则。 |
| 2.3 | 2026-08-14 | 明确 Service 模型投影与持久化历史分离：终态 Invocation 可以保留为 Repository 历史焦点，但不能作为模型当前焦点；没有可信 Continuation 的普通新请求不再投影旧的已解决 Interaction。 |
| 2.2 | 2026-08-14 | 明确主体必须在需要主体的 Workflow 创建前收集：Action-aware resolver 与 TargetPolicy 共同形成唯一 `effective_subject_id`，启动前 Input 不继承旧焦点，Node/Handler 禁止晚绑定；同时区分公共主体一致性与领域文档存在性。 |
| 2.1 | 2026-08-14 | 根据教学 Workflow 的真实坏例，增加“语义不同的审阅步骤必须使用各自结果合同”规则：清晰度与风格审阅分别使用封闭 Model、类型化问题清单和确定性下游渲染，不再共用宽泛 `content: str`。 |
| 2.0 | 2026-08-13 | 根据客户档案 CREATE Draft 修订真实故障，增加“入站 Continuation 是执行顺序门”规则：第一轮独占精确 Interaction Tool、ID/回答分支收窄、批准后仅绑定 deferred Capability、拒绝后删除旧授权并由领域 availability 收窄普通能力。 |
| 1.9 | 2026-08-13 | 增加可多轮编辑业务文档的统一 Draft 规则：完整草稿先持久化、按办理实例隔离、revision 不可变、Follow-up Confirmation 精确绑定、批准 ID 内部传递，以及“有活动 Draft 先改 Draft、没有才加载正式文档”的顺序。 |
| 1.8 | 2026-08-13 | 增加同一次 ServiceAgent Run 内的 Continuation 一次性消费规则：原始请求保留审计，有效请求在 Interaction 成功落盘后清除定位；同步刷新待答投影和真实 Tool 绑定；补充 Confirmation 按状态、参数和消费标记分类的明确结束语义。 |
| 1.7 | 2026-08-13 | 增加 ServiceAgent 每轮 Tool 选择日志规范：统一记录 Agent 身份、选择结果、完整候选 Tool、模型消息/响应、路由摘要、修正状态和用量；没有候选且未调用模型时也使用同一事件。 |
| 1.6 | 2026-08-13 | 修正主体型 Capability 的两阶段语义：Catalog 允许已装配 `subject_resolver` 的 Tool 在没有预绑定主体时先展示，Runtime 再从强类型输入解析并强制复核，避免 create/read Tool 在模型填参前被全部隐藏。 |
| 1.5 | 2026-08-13 | 增加垂直服务等待内容的唯一正文规则：`message` 只放短摘要，完整问题只放 `display.text`；明确 Continuation 只受严格业务 Artifact 影响，普通 `read_file`/展示 Tool 被排除，当前服务损坏 Artifact 和多待答身份继续失败关闭；补充对应日志、反模式和评审项。 |
| 1.4 | 2026-08-12 | 补充“Catalog 同时审计模型可见输入和成功输出”“Repository 通用 Patch 必须投影为领域专属结果”规则；客户档案 Candidate 不再把任意 Patch 暴露给 ServiceAgent。 |
| 1.3 | 2026-08-12 | 根据早期全量方案对当前代码做第二轮验收，新增审计历史与模型投影分离、按完整逻辑轮次裁剪、ServiceAgent 单项/总上下文预算、Draft/正式结果字段单一所有权、AI Evaluator 声明式 rubric、删除无执行语义配置等规则。 |
| 1.2 | 2026-08-12 | 完成 `business/src` 活动 Tool 全量静态检视后，补充类型化文档变更、正式输出合同、有限状态输出、Dispatch/Subworkflow/Evaluator 同等协议、AI Evaluator 系统字段归属、Catalog 启动期 Schema 审计、动态投影失败关闭与投影安全复核、实际/示例 Tool 注册配置同步等规则；更新已检视范围。 |
| 1.1 | 2026-08-12 | 补充损坏 Tool Call 不得原样回放、显式启动授权必须服务端核对、同一宿主垂直服务共享持久化基础设施、退役 Tool 不再作为维护或复制模板等规则；记录教学任务垂直服务迁移和 `insurance_coverage_review` 停用范围。 |
| 1.0 | 2026-08-12 | 根据 `ServiceAgent` Capability 参数外壳、强类型嵌套业务 Model、动态 Schema 投影、结构化修正反馈、语义停滞识别、ToolMessage 状态、完整 JSON 日志和保险方案真实故障经验建立第一版。明确后续检视其它 Tool 后必须继续更新。 |
