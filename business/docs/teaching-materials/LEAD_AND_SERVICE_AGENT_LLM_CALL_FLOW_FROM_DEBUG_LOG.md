# 从 debug.log 看 Lead Agent 与 ServiceAgent 的完整调用流程

## 1. 这份文档解决什么问题

这是一份面向新手开发者的学习资料。它使用 `backend/debug.log` 第 13674～13689 行的真实日志，
解释下面这轮用户请求在系统内部经历了什么：

```text
将赵平安的年收入改成90万元
```

这段日志最容易产生两个误解：

1. 看到多条 DeepSeek HTTP 日志，就认为同一次请求失败重试了很多次；
2. 看到同一用户原话被 `InputSanitizationMiddleware` 处理两次，就认为用户消息被重复提交了。

实际情况不是这样。本轮共有 **5 次 LLM 调用**：

- Lead Agent 调用 LLM 2 次；
- CustomerProfile ServiceAgent 调用 LLM 3 次。

ServiceAgent 的 3 次调用属于同一个受控多轮 Tool 循环，分别完成三个不同决策，并不是把同一
请求重试三遍。

> 本次真实日志的第 13685 行记录了一个执行前状态错误。本文的目标是讲解正常调用结构，因此
> 按要求暂时忽略该错误，并假设新的创建草稿顺利进入人工 Confirmation。需要注意：这里的
> “成功”是指草稿成功生成并等待用户确认，不是指正式客户档案已经直接写入数据库。

## 2. 先认识四个主要参与者

| 参与者 | 所在层级 | 主要职责 | 是否调用 LLM |
| --- | --- | --- | --- |
| Lead Agent | 宿主对话层 | 理解用户属于哪个垂直服务；最后阅读 Tool 结果并组织面向用户的回答 | 是 |
| CustomerProfile ServiceAgent | 客户档案服务内部 | 只在客户档案服务的候选 Tool 中选择下一步，并生成 Tool 参数 | 是 |
| Service Runtime | 通用业务服务运行层 | 校验状态、执行 Tool、保存 Interaction、控制多轮循环 | 否 |
| CustomerProfile Capability/Repository | 领域能力与持久化层 | 读取档案、创建草稿、执行正式领域操作 | 否 |

这里最重要的区别是：

- **Agent 负责判断和生成结构化 Tool Call；**
- **Runtime 和 Capability 负责校验并真正执行。**

日志中的 `service_agent_tool_selection` 只表示“ServiceAgent 选择了哪个 Tool”，不表示该 Tool
已经校验成功或执行成功。Tool 的真实执行发生在这条选择日志之后。

## 3. 一眼看懂本轮调用顺序

下面先给出精简版顺序：

```text
13674          Lead Agent 注入动态上下文
13675/13676    Lead Agent 处理用户原话
13677          Lead Agent 第一次调用 DeepSeek：选择垂直服务 Tool
13678          Lead Agent 第一次调用的 Token 用量

13679          CustomerProfile ServiceAgent 第 1 轮调用 DeepSeek
13680          ServiceAgent 选择 service_resolve_interaction
               Runtime 执行该 Tool：拒绝旧的 60 万年收入草稿

13681          CustomerProfile ServiceAgent 第 2 轮调用 DeepSeek
13682          ServiceAgent 选择 service_insurance_customer_profile_read
               Runtime 执行该 Tool：读取客户 00001 的正式档案

13683          CustomerProfile ServiceAgent 第 3 轮调用 DeepSeek
13684          ServiceAgent 选择 service_insurance_customer_profile_create
               Runtime 执行该 Tool：生成年收入 90 万的新完整草稿
               正常情况下进入新的 Confirmation 等待

13685          真实日志中的旧状态错误；本文忽略并按成功路径理解

13686/13687    Lead Agent 再次处理同一用户原话，准备读取业务 ToolMessage
13688          Lead Agent 第二次调用 DeepSeek：阅读服务结果并组织最终回答
13689          Lead Agent 第二次调用的 Token 用量
```

## 4. 完整流程图

```mermaid
sequenceDiagram
    autonumber
    actor User as 用户
    participant Lead as Lead Agent
    participant LeadLLM as DeepSeek（Lead）
    participant Service as CustomerProfile ServiceAgent
    participant ServiceLLM as DeepSeek（Service）
    participant Runtime as Service Runtime
    participant Domain as CustomerProfile Capability / Repository

    User->>Lead: 将赵平安的年收入改成90万元
    Lead->>Lead: 注入动态上下文并清洗用户输入<br/>13674～13676
    Lead->>LeadLLM: 第一次 LLM 调用：应该进入哪个垂直服务？<br/>13677
    LeadLLM-->>Lead: 调用 insurance_customer_profile_service
    Note over Lead: 记录 Token 用量<br/>13678

    Lead->>Service: 转交用户原话和可信 Continuation

    Service->>ServiceLLM: 第 1 轮：用户是在回答旧 Confirmation 吗？<br/>13679
    ServiceLLM-->>Service: 选择 service_resolve_interaction<br/>13680
    Service->>Runtime: approved=false，拒绝旧草稿
    Runtime->>Domain: 保存旧 Confirmation 的拒绝结果
    Domain-->>Runtime: Interaction 已解决
    Runtime-->>Service: 继续处理用户真正的修改请求

    Service->>ServiceLLM: 第 2 轮：下一步怎样取得可修改的权威档案？<br/>13681
    ServiceLLM-->>Service: 选择 customer_profile_read<br/>13682
    Service->>Runtime: 读取 customer_id=00001
    Runtime->>Domain: 查询正式客户档案
    Domain-->>Runtime: 返回“正式档案不存在”等真实结果
    Runtime-->>Service: 把结构化 Tool 结果交回下一轮

    Service->>ServiceLLM: 第 3 轮：根据用户要求和读取结果生成下一步<br/>13683
    ServiceLLM-->>Service: 选择 customer_profile_create<br/>完整草稿中的 annual_income=900000<br/>13684
    Service->>Runtime: 提交完整客户档案草稿
    Runtime->>Runtime: Pydantic、主体、TargetPolicy、Confirmation 校验
    Runtime->>Domain: 创建新的待确认草稿
    Domain-->>Runtime: 返回新的 Confirmation
    Runtime-->>Service: 返回等待用户确认的业务结果
    Service-->>Lead: 返回垂直服务 ToolMessage

    Lead->>Lead: 再次清洗当前用户原话<br/>13686～13687
    Lead->>LeadLLM: 第二次 LLM 调用：阅读 ToolMessage 并组织回答<br/>13688
    LeadLLM-->>Lead: 生成面向用户的草稿审核说明
    Note over Lead: 记录 Token 用量<br/>13689
    Lead-->>User: 展示新草稿，请用户接受或修改
```

## 5. 逐行解释 13674～13689

### 5.1 13674：Lead Agent 注入动态上下文

```text
DynamicContextMiddleware._inject: msg_count=6 ...
```

这一行不是 LLM 调用。`DynamicContextMiddleware` 在 Lead Agent 调用模型前，为消息上下文补充
当前日期等运行信息。`msg_count=6` 表示当时送入中间件的消息数量。

### 5.2 13675～13676：Lead Agent 第一次处理用户原话

```text
found genuine user message ... content='将赵平安的年收入改成90万元'
original='...' -> processed='--- BEGIN USER INPUT --- ...'
```

`InputSanitizationMiddleware` 找到真实用户消息，并增加明确的用户输入边界。这仍然不是一次 LLM
调用，也没有修改客户档案。

### 5.3 13677～13678：Lead Agent 第一次调用 LLM

13677：

```text
POST https://api.deepseek.com/chat/completions "HTTP/1.1 200 OK"
```

这表示 Lead Agent 完成了一次 DeepSeek 请求。它此时的主要任务是判断：用户的“修改客户年
收入”请求应该交给哪个垂直服务。模型选择了客户档案服务的 Gateway Tool。

13678 记录这次调用的 Token：

```text
input=14207 output=142 total=14349
```

这一次 LLM 不负责生成完整客户档案业务参数。它只负责从 Lead Agent 能看到的服务 Tool 中，
选择 `insurance_customer_profile_service`，再把用户原话交给该服务。

### 5.4 13679～13680：ServiceAgent 第 1 轮，处理旧 Confirmation

13679 是 CustomerProfile ServiceAgent 的第一次 DeepSeek 调用。

13680 的 `service_agent_tool_selection` 日志说明模型选择了：

```json
{
  "tool_name": "service_resolve_interaction",
  "response": {
    "kind": "confirmation",
    "approved": false
  }
}
```

当时服务状态中存在一个真实 Pending Confirmation：旧草稿的年收入是 60 万元。用户现在说
“改成 90 万元”，语义上不是接受旧草稿。因此 ServiceAgent 先选择
`service_resolve_interaction`，把旧 Confirmation 记录为拒绝。

13680 还包含几个非常有用的诊断字段：

| 字段 | 含义 |
| --- | --- |
| `request_id` | 本次服务请求的统一关联 ID；三轮都相同，说明它们属于同一次 ServiceAgent Run |
| `round=1` | ServiceAgent 内部第 1 个模型轮次 |
| `selection_result=single_tool_selected` | 模型只选择了一个合法 Tool |
| `selected_tool` | 模型实际生成的 Tool 名、ID 和完整参数 |
| `candidate_tool_names` | 这一轮模型可以选择的全部 Tool |
| `routing_state.pending_interactions` | Runtime 提供的真实待答 Interaction 摘要 |
| `model_messages` | 本轮真正发给模型的消息 |
| `model_response` | Provider 返回的完整 `AIMessage` |

这不是失败重试，而是用户新要求与旧待确认草稿之间必须先完成的一次状态处理。

### 5.5 13681～13682：ServiceAgent 第 2 轮，读取权威档案

旧 Confirmation 处理完成后，Runtime 把结构化 Tool 结果交回同一个 ServiceAgent。ServiceAgent
再次调用 DeepSeek，于是出现 13681。

13682 显示它选择：

```json
{
  "tool_name": "service_insurance_customer_profile_read",
  "capability_input": {
    "customer_id": "00001"
  }
}
```

读取的目的不是多余地调用一次模型，而是遵守“更新前先取得最新权威文档”的原则。因为旧的
创建草稿没有被用户接受，正式数据库中可能仍然没有客户 00001 的档案。Runtime 执行读取后，
把真实读取结果交回 ServiceAgent，供下一轮决定应该调用 `update` 还是 `create`。

### 5.6 13683～13684：ServiceAgent 第 3 轮，生成新完整草稿

13683 是 ServiceAgent 第三次调用 DeepSeek。此时模型已经知道：

- 用户要求年收入改为 90 万元；
- 旧的 60 万元草稿已经拒绝；
- 正式客户档案的读取结果；
- 当前仍可选择的客户档案 Capability Schema。

13684 显示模型选择：

```json
{
  "tool_name": "service_insurance_customer_profile_create",
  "capability_input": {
    "profile": {
      "customer_id": "00001",
      "financial": {
        "annual_income": "900000"
      }
    }
  }
}
```

真实参数中还包含完整家庭成员、财务数据、已有保单和八维 `coverage_needs`。这说明复杂业务
参数由 CustomerProfile ServiceAgent 生成，而不是由 Lead Agent 生成。

选择日志之后，Python Runtime 才会依次做：

1. 公共 Tool 外壳校验；
2. 完整 Pydantic 业务模型校验；
3. 客户主体和目标实例校验；
4. TargetPolicy 校验；
5. 人工 Confirmation 校验或创建；
6. 条件满足后才调用真正的 Handler/Repository。

由于客户档案创建属于写操作，正常路径不会立刻写入正式档案，而是返回一份新草稿和新的
Confirmation，等待用户明确回复“接受”。

### 5.7 13685：真实错误所在位置

13685 是 Runtime 在 Confirmation 阶段打印的执行前状态错误。本教学文档按要求忽略具体错误，
假设校验成功并创建了新的 Confirmation。

但从学习角度应注意：它证明了 13684 只是“模型成功选择 Tool”，不能证明 Tool 已经执行成功。
判断真实执行结论必须继续看 Runtime、Capability 和最终 ToolMessage 日志。

### 5.8 13686～13687：Lead Agent 第二次处理同一用户原话

业务服务结束后，LangGraph 回到 Lead Agent 的 `model` 节点。中间件再次围绕同一个真实用户
消息构造 Lead Agent 的模型输入，所以同一句话又被打印一次。

这不表示：

- 用户发了两遍；
- ServiceAgent 又收到一次新请求；
- 第一次 Lead LLM 调用失败了。

它表示标准的：

```text
Lead model → 垂直服务 Tool → Lead model
```

前一次 Lead model 负责选服务，后一次 Lead model 负责阅读 ToolMessage 并形成用户回答。

### 5.9 13688～13689：Lead Agent 第二次调用 LLM

13688 是本轮第五次、也是最后一次 LLM 调用。Lead Agent 此时阅读客户档案服务返回的
ToolMessage，把结构化结果组织成用户可读的草稿审核说明。

13689 记录这次调用 Token：

```text
input=14503 output=270 total=14773
```

在正常成功路径中，Lead Agent 最终会展示年收入已改为 90 万元的新草稿，并要求用户确认。

## 6. 从日志怎样判断“调用了几次 LLM”

在这段日志中，一条下面形式的成功 HTTP 记录，通常对应一次模型 API 调用：

```text
httpx - INFO - HTTP Request: POST .../chat/completions "HTTP/1.1 200 OK"
```

本轮对应 5 行：

| 行号 | LLM 调用者 | 用途 |
| --- | --- | --- |
| 13677 | Lead Agent | 选择客户档案垂直服务 |
| 13679 | CustomerProfile ServiceAgent | 第 1 轮：处理旧 Confirmation |
| 13681 | CustomerProfile ServiceAgent | 第 2 轮：读取正式档案 |
| 13683 | CustomerProfile ServiceAgent | 第 3 轮：生成新的完整创建草稿 |
| 13688 | Lead Agent | 阅读服务 ToolMessage，组织最终用户回答 |

ServiceAgent 自己没有使用 DeerFlow 的 `TokenUsageMiddleware`，所以 13679、13681、13683 后面
没有出现与 Lead Agent 完全相同格式的 Token 行。它们是否属于 ServiceAgent，可以通过紧随其
后的 `business_platform.services.agent` 的 `service_agent_tool_selection` 日志判断。

## 7. 为什么 ServiceAgent 需要三轮，而不是一轮生成全部结果

这三轮之间存在真实的数据依赖：

```text
先拒绝旧草稿
   ↓
才能结束旧的等待状态
   ↓
再读取正式档案
   ↓
才能知道应当 update 还是 create
   ↓
最后生成与真实状态相符的新完整文档
```

如果强行压成一次 LLM 调用，模型必须在不知道读取结果的情况下猜测正式档案是否存在，还可能
同时回答旧 Confirmation 和执行新写操作。这会降低 Tool 命中率，也容易把两个不同状态混在
一起。

因此，多轮本身不是问题。判断是否存在异常重试，应看：

- `request_id` 是否相同；
- `round` 是否递增；
- 每轮 `selected_tool` 是否不同；
- 上一 Tool 的真实结果是否成为下一轮的新信息；
- 是否反复出现相同错误指纹和相同 Tool 参数。

本例的三轮 Tool 分别是 resolve、read、create，目标逐步推进，属于正常的多步业务编排。

## 8. 最终总结图

```text
用户：将赵平安的年收入改成90万元
  │
  ├─ Lead Agent LLM #1
  │    选择：insurance_customer_profile_service
  │
  ├─ CustomerProfile ServiceAgent LLM #1
  │    选择：service_resolve_interaction
  │    Runtime：拒绝旧的60万元草稿
  │
  ├─ CustomerProfile ServiceAgent LLM #2
  │    选择：service_insurance_customer_profile_read
  │    Runtime：读取客户00001的正式档案
  │
  ├─ CustomerProfile ServiceAgent LLM #3
  │    选择：service_insurance_customer_profile_create
  │    Runtime：校验年收入900000的完整新草稿
  │    正常结果：创建新的Confirmation，等待用户审核
  │
  └─ Lead Agent LLM #2
       阅读业务ToolMessage
       向用户展示新草稿和确认提示
```

所以，这一轮不是“同一个 LLM 请求重复执行五次”，而是两个 Agent 在不同层级、基于前一步
真实结果完成的五次不同决策。Lead Agent 负责“进入哪个服务”和“怎样向用户表达”，
CustomerProfile ServiceAgent 负责“在客户档案服务内部下一步调用哪个 Capability”，Python
Runtime 则负责“这个选择是否真的合法、能否执行以及怎样持久化”。
