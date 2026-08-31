# `business_platform` 架构导读：从对话到可恢复的业务办理

> 面向第一次接触本项目的开发者。本文解释系统为什么这样分层、一次请求怎样穿过各层，
> 以及这套架构如何应对真实对话式业务中最常见的异常。本文以当前源码为准，不把历史阶段性
> 设计当成现状。

## 1. 先建立一个正确印象

`business_platform` 不是“给大模型挂几个 Python 函数”的工具集合。它更接近一套可以嵌入
DeerFlow 或其他宿主的**对话式业务办理平台**：

- 用户用自然语言发起业务；
- Lead Agent 只判断应进入哪个垂直服务；
- 服务内部再选择本服务允许的业务能力；
- 长流程由可持久化 Workflow 推进；
- 需要用户补资料或审核时，流程暂停并在下一轮精确续接；
- 客户档案等长期事实独立保存、带版本、可审计；
- LLM 擅长的语义判断与 Python 擅长的确定性校验、计算和状态迁移各自负责一部分。

保险销售正好把这类系统的难点集中在一起：客户资料敏感、流程跨很多轮、同一客户可能同时
办理多项业务、模型输出不总是稳定、档案可能并发变化，而且“方案不够完美”和“数据根本
无法安全解释”必须采用不同处理方式。当前架构首先解决这些通用难题，再由保险领域代码填入
具体规则。

## 2. 一张图看懂总体分层

```mermaid
flowchart TB
    U["用户自然语言"] --> H["宿主集成层<br/>DeerFlow Tool / HTTP"]
    H --> L["Lead Agent<br/>只选择垂直服务"]
    L --> S["services<br/>ServiceAgent + Capability Runtime"]
    S --> V["verticals<br/>保险、教学等领域规则"]
    V --> W["workflows<br/>可持久化 DAG、交互与收敛循环"]
    V --> M["subject_memory<br/>主体级长期业务事实"]
    W --> P["persistence<br/>任务、服务状态、副作用账本"]
    M --> P
    S --> P
    S -. "完整诊断事件" .-> O["observability<br/>单行结构化 JSON 日志"]
    W -. "完整诊断事件" .-> O
```

可以把这几层记成五个问题：

| 层 | 回答的问题 | 不负责什么 |
| --- | --- | --- |
| `integrations` | 怎样接入 DeerFlow、HTTP 和模型运行环境？ | 不复制保险业务决策 |
| `services` | 这次对话属于哪个办理实例，现在允许做哪项能力？ | 不调度某张 DAG 的内部节点 |
| `workflows` | 一项长任务下一步该运行、等待、迭代还是结束？ | 不决定客户档案的领域写入规则 |
| `subject_memory` | 某个业务主体的长期事实是什么、版本是多少？ | 不保存某次任务的临时执行过程 |
| `verticals` | 保险领域的模型、规则、流程和服务能力是什么？ | 不重新实现通用状态机和持久化协议 |

这不是为了“多分几层”而分层。服务实例、工作流任务和客户档案具有不同生命周期：把它们塞进
同一个对话状态对象，短期代码更少，随后就会遇到无法恢复、无法并发、无法审计和串错客户的
问题。

## 3. 三个最重要的运行时概念

### 3.1 Service：一次业务办理的外壳

代码入口在 [`services/`](../../src/business_platform/services/)。

Lead Agent 面向每个垂直服务只看到一个 Gateway Tool。例如，进入“保险方案推荐”后，具体是
启动、查询状态、回答审核、暂停还是恢复，由该服务自己的 `ServiceAgent` 决定。

服务层的核心对象可以这样理解：

- `VerticalServiceDefinition`：服务说明书，声明服务内有哪些 Capability；
- `ServiceInvocation`：一次独立办理实例；同一服务可以重复、并行或嵌套办理；
- `ServiceCapabilityRun`：某项 Capability 的一次长期运行记录；
- `ServiceInteraction`：服务层需要用户输入、选择或确认的事项；
- `ServiceFocus`：当前对话正在关注哪个办理实例，只负责导航，不代替真实归属；
- `ServiceCapabilityAttempt`：每次 Tool Call 的输入、执行阶段和副作用证据；
- `ServiceRequestReceipt`：同一 Lead Run 的防重收据。

为什么不把所有 Capability 直接暴露给 Lead Agent？因为 Lead Agent 应判断“用户要办理哪类
业务”，而不是同时理解每个领域的所有动作、ID、状态和参数。服务内二次路由把复杂度限制在
局部，也让不同服务可以拥有各自的 Prompt、Schema、状态投影和错误修正策略。

### 3.2 Workflow：一项可暂停、可恢复的业务任务

代码入口在 [`workflows/`](../../src/business_platform/workflows/)。

Workflow 不是一串临时函数调用，而是一张被编译并版本化的静态 DAG：

- `TaskDefinition` 描述流程定义；
- `WorkflowStep` 描述节点、依赖、Skill、Dispatch 或 Subworkflow；
- `TaskInstance` 保存某次真实任务的完整状态；
- `StepExecution` 保存节点执行状态和输出；
- `WorkflowInteraction` 保存仍待回答的 Input、Confirmation、Review 或 Selection；
- `WorkflowFailure` 保存最深层、可跨任务树传播的强类型根因。

领域开发者通常通过 [`pipeline.py`](../../src/business_platform/workflows/pipeline.py) 的
`workflow().step().subworkflow().build()` 声明流程。运行时由
[`engine.py`](../../src/business_platform/workflows/engine.py) 负责找出就绪节点、领取 lease、
推进任务、等待用户、协调子工作流并提交状态。

Subworkflow 的 child 输入准备不是固定由 LLM 完成。每条调用边都显式保存
`SubworkflowCallDefinition`：`target` 固定 child 精确版本，`handoff` 选择父 Workflow 局部
的确定性 `MAPPER` 或受控 `LLM`。字段可以从父业务输入和固定依赖取得时使用 Mapper；它
不会产生模型消息或用量，结果仍要通过 child 的 Pydantic `input_model`。Mapper 异常不会
自动改用 LLM，也不会被伪装成用户缺少资料。

这里有两个容易混淆但很有价值的循环：

- **Node Convergence**：只重做一个业务节点，例如客户要求修改保额分配；
- **Workflow Convergence**：把一整张子工作流作为一个版本重新运行，例如产品保费方案被
  要求修改时，重新生成同一轮的保额和保费，而不是物理回跳旧节点。

后一种设计保留旧 Run 作为审计记录，并避免“清空几个旧 Step 后到底哪些输出还可信”的问题。

### 3.3 Subject Memory：业务主体的长期事实

代码入口在 [`subject_memory/`](../../src/business_platform/subject_memory/)。

任务状态回答“这次办理到哪一步”，主体记忆回答“这个客户当前的正式事实是什么”。二者必须
分开。主体记忆按 `owner_id + subject_id + memory_type` 隔离，支持：

- 正式文档及 revision 历史；
- 乐观锁更新和逻辑删除；
- 模型推断先进入 Draft，再由用户确认后提交；
- 同一办理范围内 Draft 的独立 revision；
- 通过 `SubjectMemoryCatalog` 在启动时冻结本次部署可用的记忆模块。

工作流启动时，`TaskMemoryCoordinator` 可以把所需记忆冻结成根任务快照。普通 `advance` 不会
悄悄刷新它，因此同一任务不会前半段使用旧档案、后半段使用新档案。安全且明确的刷新操作才会
让整张合适的 DAG 重新计算。

## 4. 一次用户请求到底怎样运行

下面以保险方案推荐为例，但链路是通用的。

```mermaid
sequenceDiagram
    participant U as 用户
    participant L as Lead Agent
    participant SA as ServiceAgent
    participant SR as Service Runtime
    participant WF as Workflow Engine
    participant DB as Repository

    U->>L: “给客户 C001 做一份保险方案”
    L->>SA: 进入保险方案服务，只传用户原话和可信上下文
    SA->>SR: 选择 Primary Capability，生成 start 参数
    SR->>SR: 完整 Schema、主体和 TargetPolicy 校验
    SR->>WF: 创建并推进绑定 C001 的任务
    WF->>DB: 保存 Task、步骤、事件与待审核 Interaction
    WF-->>SR: 返回真实 task_id 和待答 interaction_id
    SR->>DB: 保存 Run、Attempt、副作用证据与 Receipt
    SR-->>L: ToolMessage content + 可信 artifact + status
    L-->>U: 展示档案审核问题并结束本轮

    U->>L: “接受这份档案”
    L->>SA: 仅从紧邻上一轮可信 artifact 恢复 Continuation
    SA->>SR: 精确回答受控 interaction_id
    SR->>DB: 再次核对 owner、subject、Run 与 PENDING 状态
    SR->>WF: 提交回答并继续推进
    WF-->>SR: 返回下一项待答或最终结果
    SR-->>L: 返回新的可信结果
    L-->>U: 展示下一阶段
```

注意其中的信任边界：模型可以帮助选择和填参，但 `owner_id`、任务归属、真实
`interaction_id`、档案版本、lease 和当前状态都由服务端绑定或复核。Prompt 是说明书，不是
权限系统。

## 5. 模型与确定性代码怎样协作

架构没有把 LLM 当成“不可信所以什么都不能做”，也没有把它当成“足够聪明所以什么都能
决定”。分工按问题性质划分：

| 适合 LLM | 适合 Python / Runtime |
| --- | --- |
| 理解自然语言意图 | 身份、主体、版本和状态校验 |
| 生成保额配置判断和说明 | 金额汇总、排序、ID 引用检查 |
| 生成产品组合草案 | 强制公司范围、非负金额和封闭 Schema |
| 撰写理赔说明与最终叙述 | 任务迁移、幂等、防重和副作用对账 |
| 根据明确反馈修订 Candidate | 决定哪些错误可以修、哪些必须停止 |

模型输入和输出使用 Pydantic Model 作为权威合同。模型可见 Schema 可以根据当前可信状态
收窄，但 Runtime 始终用完整 Model 和最新 Repository 状态复核。Handler 只处理已经通过校验
的数据；可由服务端计算的合计、名称和审计字段不会要求模型重复填写。

## 6. 真实产品最容易出什么问题，代码怎样处理

### 6.1 模型输出 JSON 截断、字段放错或猜了一个不存在的 ID

**常见现象**：一次要求生成过大的多层方案，Provider 因长度限制截断 JSON；或者模型把字段
放错层级、带上旧字段、引用了不存在的成员或分配行。

**处理机制**：

- 输入、输出都由封闭 Pydantic Model 定义，未知字段在边界被拒绝；
- ServiceAgent、WorkflowAgent、包含 LLM 的 Dispatch/Subworkflow handoff 和 AI Evaluator 都有各自的有界协议修正；Rule-only Dispatch 与确定性 Subworkflow Mapper 不调用模型；
- 修正反馈给出字段路径、错误码、应增加/删除/替换的动作和最小正确结构；
- 重复同一语义错误会被稳定指纹识别，不会无限重试；
- Handler 开始后发生的异常不再伪装成参数错误自动重放；
- 保险方案不再一次生成三套巨大完整方案，而是单平衡档、分阶段生成、确定性装配。

相关代码主要在
[`services/tool_protocol.py`](../../src/business_platform/services/tool_protocol.py)、
[`services/agent.py`](../../src/business_platform/services/agent.py) 和
[`workflows/agent.py`](../../src/business_platform/workflows/agent.py)。

### 6.2 用户回答了旧问题，或系统把回答投给了错误任务

**常见现象**：用户隔了几轮才说“同意”；历史里已经出现过多个审核项；某个 child Workflow
正在等待，但外层只记得根任务 ID。

**处理机制**：

- 等待项是持久化 `Interaction`，不是一段自然语言；
- 下一轮只从紧邻上一用户轮次的可信 Tool artifact 恢复 Continuation，不跨长历史猜 ID；
- 回答前重新核对 owner、scope、Invocation、Run、实际 child task 和 `PENDING` 状态；
- 有唯一受控 Continuation 时，第一轮只允许回答该 Interaction，普通 Capability 不参与竞争；
- 回答成功落库后，同一 Agent Run 内立即消费 Continuation 并刷新可见状态。

因此“同意”不是全局命令，只能作用于刚刚展示且仍有效的那一个问题。

### 6.3 同一个 Tool 被重复调用，写操作执行了两次

**常见现象**：Lead Agent 重复调用服务；网络返回失败但数据库其实已经写入；模型因错误反馈
又执行一次相同写操作。

**处理机制**：

- `ServiceRequestReceipt` 防止同一 Lead Run 重复办理；
- `ServiceCapabilityAttempt` 记录调用进入了哪个执行阶段；
- `SkillEffectLedger` 为外部副作用记录意图、幂等身份和结果；
- Workflow Capability 在执行后异常时先通过只读 Probe 对账真实 Task；
- `execution_started=True` 之后不进入模型参数自动修正。

这里区分了“模型需要重写参数”和“业务可能已经执行，只是结果回写失败”。这两类问题如果共用
一个 retry，会直接制造重复副作用。

### 6.4 销售人员在方案任务里补全客户信息，会不会改掉正式档案

**常见疑问**：方案推荐为了完成本次咨询，会追问并补全客户类型、关注主题、预算等信息。这些
内容如果直接写回正式档案，可能把本次临时判断误当成长期事实。

**处理机制**：

- v12 启动时冻结一份正式 `CustomerProfile` 快照，后续补全只修改任务内快照；
- 客户信息 Review 最多产生 3 个 Candidate，每次只允许修改销售人员明确点名的字段；
- 接受 Review 后继续使用确认后的任务快照，不执行旧版 `archive-profile`；
- `customer_type` 和 `focus_topic` 虽然可以存在于正式档案结构中，本 Workflow 也不会自动写回；
- 如果以后确实需要更新正式档案，必须由销售人员另行明确提出，再经过独立的客户档案服务写策略。

因此方案 Workflow 和正式客户档案的写入职责是分开的：前者负责本次任务事实，后者负责长期
正式记录。

### 6.5 方案质量不完美，到底应该失败还是继续？

**常见现象**：某个维度没有分配、预算超限、产品没有覆盖所有新增责任、理赔说明缺一项。
这些问题值得提醒，但未必表示数据不可解释。

**处理机制**：保险方案把问题分成两类：

- **硬失败**：负数金额、未知或歧义 ID、受保护字段写入、主体漂移、无法解析的数据等；继续
  执行可能产生错误对象或错误客户的数据；
- **质量警告**：维度或成员覆盖不完整、说明缺失、预算偏差、产品覆盖不足、理赔说明缺项等；
  统一累积到 `validation_warnings`，在 Review 和最终报告中展示。

这种边界让系统既不“带病写错数据”，也不因为方案存在可讨论的不足而把整个办理流程打成
技术失败。

### 6.6 进程重启、并行请求或多个 worker 同时推进

**常见现象**：长任务跨越多轮甚至跨重启；两个请求同时回答或推进同一个任务。

**处理机制**：

- Service、Workflow、Interaction、Receipt、Attempt 和焦点均可持久化；
- Repository 使用 revision/CAS、短 lease 和 fenced commit 控制并发；
- `ServiceRequestReceipt` 的租约保护一次 Lead 请求不会被重复处理，`ServiceInvocation` 的租约
  保护同一实例的串行 Capability 不会被两个执行过程同时推进；两者分别配置，当前默认都是
  180 秒；
- 执行过程按各自租约时长的三分之一（默认 60 秒）定期续租。只有 token、状态和“当前仍未
  过期”都匹配时才能延长；续租不增加业务 revision，也不改变业务更新时间；
- 一次续租无法确认就停止提交当前成功结果，并根据已保存的 Attempt 或 Workflow 现场进行
  保守对账，不自动重新执行 Handler 或外部操作；
- 静态定义按 namespace、名称和精确版本恢复，旧任务不会误用新 DAG；
- 子工作流是独立持久化 Task，通过父子谱系对账，不是递归 Python 调用；
- 业务表使用独立 `business_alembic_version`，不接管宿主迁移历史。

### 6.7 子工作流深处失败，外层只剩一句“能力失败”

**常见现象**：错误发生在保费 Handler、Evaluator、Result Contract 或 child 对账阶段，经过
Supervisor、父任务和 Service 层后只剩通用状态，开发者无法定位。

**处理机制**：最深层创建一份强类型 `WorkflowFailure`，后续 Workflow Run、Supervisor、父
Subworkflow、Service Probe 和 Adapter 只复制它并保持同一 `failure_id`。完整客户数据、模型
消息和 traceback 留在最靠近故障位置的结构化日志中；持久化根因只保存稳定定位和处理建议，
避免无界复制。

## 7. 保险领域怎样落在通用架构上

保险代码位于 [`verticals/insurance/`](../../src/business_platform/verticals/insurance/)。主要
分工是：

| 位置 | 作用 |
| --- | --- |
| `models.py` | 客户、家庭成员、财务、保单与八维保障需求 |
| `profile.py` | 客户档案记忆模块及领域校验 |
| `customer_profile_service.py` | 正式档案、Draft 和写入策略 |
| `coverage_review/` | 历史保障检视能力；当前无 Lead 产品入口，不应作为新 Tool 模板 |
| `plan_recommendation/workflow.py` | 保险方案主 Workflow、定价子 Workflow、强类型合同和 Handler |
| `plan_service.py` | 把整张方案 Workflow 包装为服务内唯一 Primary Capability |
| `service.py` | 组装记忆目录、Workflow Catalog、领域写入策略和应用服务 |

一个值得注意的边界是：Service Capability 不等于 Workflow Node。Lead Agent 进入“保险方案
推荐”服务后，只面对整个业务能力；`load-profile`、`allocate-coverage`、
`calculate-premiums` 等节点只属于内部 DAG，不会逐个暴露为外部业务按钮。

## 8. 持久化与可观察性

[`persistence/`](../../src/business_platform/persistence/) 拥有独立 Alembic 历史，当前保存的
核心数据包括：

- 主体记忆、正式 revision、Draft 与 Draft revision；
- Workflow Task、Task Event、Task Focus 和外部副作用；
- Service Invocation、Capability Run、Interaction、Focus、Receipt、Attempt 和路由决定。

Repository 接口同时有 SQL 与内存实现。内存实现方便测试，不代表生产状态可以只放进进程。

[`observability/json_logging.py`](../../src/business_platform/observability/json_logging.py) 统一把
一次事件编码为单行 JSON。模型协议故障会记录实际消息、Schema、原始 arguments、Pydantic
错误和堆栈，以便恢复现场。业务日志可能包含客户数据，因此读取权限、保留期限和外发范围应由
部署环境严格控制。

## 9. 新手最推荐的阅读顺序

不要从数千行的 Engine 中间开始。按下面顺序更容易形成整体模型：

1. 先读本页和 [`workflows/__init__.py`](../../src/business_platform/workflows/__init__.py) 的模块地图；
2. 看 [`verticals/insurance/plan_service.py`](../../src/business_platform/verticals/insurance/plan_service.py)，理解“服务”和“工作流”为什么是两层；
3. 只读 [`plan_recommendation/workflow.py`](../../src/business_platform/verticals/insurance/plan_recommendation/workflow.py) 最后的两个 `build_*_task_definition()`，先看业务 DAG；
4. 再看同文件相关 Handler，理解模型判断怎样变成确定性结果；
5. 看 [`workflows/models.py`](../../src/business_platform/workflows/models.py) 与 [`workflows/control.py`](../../src/business_platform/workflows/control.py)，理解状态和交互；
6. 看 [`services/models.py`](../../src/business_platform/services/models.py) 与 [`services/orchestration.py`](../../src/business_platform/services/orchestration.py)，理解办理实例、TargetPolicy 和 Attempt；
7. 最后进入 Engine、Agent、Repository 和持久化实现。

## 10. 新增一个业务能力时的思考顺序

先回答下面的问题，再决定改哪个文件：

1. 这是新的垂直服务、现有服务内的新 Capability，还是 Workflow 内部的一个 Node？
2. 输入字段分别来自用户、模型、Runtime 还是 Handler 派生？
3. 是否绑定某个 `subject_id`，绑定后能否改变？
4. 是一次性动作，还是需要持久化、暂停和跨轮恢复？
5. 哪些情况必须硬失败，哪些应该进入业务警告或人工 Review？
6. 是否有写操作；如果结果回传失败，怎样证明它有没有执行？
7. 用户下一轮怎样精确回答当前 Interaction，而不是猜历史状态？
8. 定义、Schema、Prompt、错误修正、输出合同、日志和测试是否来自同一套语义？

如果这些问题能在设计阶段回答清楚，实现通常会自然落入现有边界；如果回答不清，单纯增加
Prompt 或 Tool 参数往往只是把状态问题延后到线上。

## 11. 当前边界

- `business_platform` 是可独立发布的业务包；DeerFlow 只是当前宿主之一；
- 保险方案当前任务定义版本为 `10`，服务协议版本为 `6`；恢复任务时按精确版本匹配；
- 当前方案只生成一套 `balanced` 平衡档；
- 产品范围由 Schema 限定为“中国平安”；
- 当前演示流程不联网，也不查询真实产品库、费率库或条款库；产品与条款描述来自模型既有
  知识，结构和安全边界由代码复核；
- 旧的 `insurance_coverage_review` 没有当前产品入口，后续新能力应使用垂直服务协议，而不是
  恢复历史扁平 Tool。

这些边界不是隐藏限制，而是架构可演进的接口：将来接入真实产品、费率或核保系统时，应替换
领域 Adapter/Capability 和数据合同，不需要推翻服务办理、Workflow、Interaction、记忆与
持久化的通用骨架。
