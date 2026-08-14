# 服务启动前必填信息收集与 Workflow 主体创建期绑定：工作进度和交接文档

| 项目 | 内容 |
| --- | --- |
| 创建日期 | 2026-08-14 |
| 当前阶段 | **代码与文档已完成；静态检查通过，按要求未运行测试** |
| 当前负责人 | Codex |
| 主要问题 | 保险方案 Workflow 在客户编码尚未确定时就被创建，随后又试图在第一个节点中修改创建期不可变的 `subject_id`，导致任务卡在 `RUNNING`，并被错误展示成“正在后台推进中” |
| 方案目标 | 在任何“必须绑定主体”的主 Workflow 创建前，由 Service 层收集并解析 `subject_id`、完成身份一致性检查；保险方案再单独校验该主体的客户档案前置条件；Workflow 创建后不再允许补写或更换主体 |
| 兼容策略 | 断代修改；不保留旧参数、旧运行任务或旧定义版本的兼容入口，不增加数据迁移 |
| 验证限制 | 按用户要求，不添加或修改测试代码，不运行测试 |

> 接手要求：新开发者必须先完整阅读本文档和
> `business/docs/development-standards/TOOL_CALL_RELIABILITY_GUIDE.md`，再查看
> `git status --short`。每完成一个实施步骤，都要立刻更新本文档中的状态、实际修改和
> 剩余工作，不能等全部代码写完后再补写。

## 1. 当前状态速览

### 1.1 目的是什么

本次工作要建立一条简单、通用、可复用的规则：

1. 某个 Workflow 如果声明“执行时必须有业务主体”，例如保险方案必须对应一个客户，
   那么主体必须在创建 `TaskInstance` 之前确定。
2. Service 公共层负责在启动主 Workflow 前收集缺失的主体信息，把领域字段解析成非空
   `subject_id`，并核对 ServiceInvocation、Run 和 Workflow 使用的是同一个主体。公共层
   不要求 `subject_id` 必须对应某一份数据库文档。
3. Workflow 创建时一次性写入规范化后的 `subject_id`；创建后它始终是任务身份的一部分，
   不允许在某个节点中补写或换绑。
4. 不需要主体的 Workflow 继续允许 `subject_id=None`，不被本方案强迫增加客户、患者、
   订单等概念。
5. 领域字段不要求统一叫 `subject_id`。保险领域可以继续使用 `customer_id`，医疗领域可以
   使用 `patient_number`，企业服务可以使用 `company_code`；领域的 `subject_resolver` 负责
   把它们转换成公共层的 `subject_id`。
6. 保险方案领域另有一项业务前置条件：创建方案 Workflow 前，必须能在当前 `owner_id`
   的数据范围内读取 `subject_id` 对应的客户档案。这个条件只属于保险方案，不进入
   `subject_id` 的通用定义。

### 1.2 已经做了什么

- 已完整阅读 `TOOL_CALL_RELIABILITY_GUIDE.md` 2.1 版。
- 已核对当前 Service 公共协议中的：
  - `ServiceCapabilityDefinition.requires_subject`；
  - `subject_resolver`；
  - `TargetInputDecision`；
  - `service_request_user_input`；
  - `ServiceInteraction.invocation_id`；
  - TargetPolicy 与 `ServiceInvocation` / `ServiceCapabilityRun` 的创建顺序。
- 已核对保险方案服务中的：
  - `StartPlanCommand.customer_id`；
  - `resolve_target()`；
  - `InsuranceService.start_plan_recommendation()`；
  - `PlanRecommendationTaskInput`；
  - `insurance-plan-load-profile` Handler；
  - `SkillExecutionResult.bind_subject_id` 的调用位置。
- 已确认本次故障不是 Convergence Loop、ReAct Loop 或技术重试问题，而是“主体信息收集层级
  放错了”。
- 已确认服务级 `ServiceInteraction` 本来就允许 `invocation_id=None`，所以系统可以先保存
  一条“请提供客户编码”的 Input，而不必先创建空的 `ServiceInvocation`、Primary Run 或
  Workflow Task。
- 已确认 `subject_id` 只是公共业务主体标识，可以关联零份、一份或多份 SubjectMemory
  文档；“必须存在客户档案”是保险方案自己的领域规则。
- 已确定保险方案遇到“档案不存在或当前 owner 不可访问”时，复用现有、无 Invocation 的
  `TargetInputDecision` 提示用户修改客户编码。该路径比终止服务后要求用户重新发起请求
  改动更小，也不需要新增状态或恢复协议。
- 已形成本文档中的完整实施方案。
- 已完成公共 Workflow 创建期主体合同、公共 Service Runtime 最终主体归并、保险方案
  启动前客户档案校验，以及主/子 Workflow 创建期主体改造。
- 已删除产品代码中的 Workflow 主体晚绑定 API 和调用点。
- 已完成 V5/V6/V9 断代版本更新以及开发规范、架构说明同步。
- 已对本次涉及的 Python 文件执行 Ruff 静态检查与格式检查，并执行 `git diff --check`；
  均已通过。按用户要求没有运行任何测试。

### 1.3 还要做什么

- 本次授权范围内没有剩余代码工作。
- 由于用户明确要求不运行测试，真实对话和并发竞态仍需在后续单独授权的验证任务中观察；
  建议人工优先覆盖第 15 章的保险方案场景。

## 2. 问题背景和当前根因

### 2.1 用户期望的正常业务顺序

用户说“进行方案推荐”，但没有给出客户编码时，正确顺序应当是：

```text
用户请求保险方案推荐
  → 保险方案 ServiceAgent 判断缺少 customer_id
  → 创建服务级 Input Interaction，询问客户编码
  → 用户回答 00003
  → ServiceAgent 生成完整 start 参数
  → Service 公共层把 customer_id=00003 解析为 subject_id=00003
  → 保险方案 TargetPolicy 验证 00003 的客户档案真实存在且当前 owner 可访问
  → 创建已经绑定 subject_id=00003 的 ServiceInvocation
  → 创建已经绑定 subject_id=00003 的 Workflow Task
  → 读取并展示客户档案，进入档案 Review
  → 档案接受后，再进入年度保费预算确认
```

在用户回答客户编码前，不应出现 Primary Run 或 Workflow Task。

### 2.2 当前代码实际发生的顺序

当前保险方案 `StartPlanCommand.customer_id` 允许为空，Primary Capability 还配置了
`requires_subject=False`。因此系统会先创建一个没有主体的服务实例和 Workflow：

```text
用户请求保险方案推荐，但没有 customer_id
  → ServiceAgent 调用 action=start，customer_id=None
  → 创建 subject_id=None 的 ServiceInvocation
  → 创建 subject_id=None 的 ServiceCapabilityRun
  → 创建 subject_id=None 的 TaskInstance
  → 第一个 load-customer-profile 节点发现 customer_id 为空
  → Workflow InputRequest 询问客户编码
  → 用户回答 00003
  → 同一个节点读到客户档案
  → Handler 返回 bind_subject_id=00003
  → Engine 试图把 TaskInstance.subject_id 从 None 改成 00003
```

问题出在最后一步。`Workflow Repository` 已经把 `subject_id` 列入
`_IMMUTABLE_TASK_FIELDS`，普通保存会拒绝修改任务创建期身份。也就是说：

- Workflow 一方面允许 Handler 请求后绑定；
- Repository 另一方面又正确地把 `subject_id` 当成创建期不可变字段；
- 两套规则互相矛盾。

节点执行合同因此失败，任务可能已经没有待答 Interaction，却仍保留为 `RUNNING` 或异常状态。
上层只看到“任务没有完成、也没有待答项”，就会生成“正在后台推进中”一类误导性说明。

### 2.3 为什么不继续修补后绑定

本方案不增加 Repository 的“首次主体绑定”特殊写入口，也不增加“为空时可变、非空后不可变”
的新字段状态，原因如下：

1. 主体决定任务可以读取哪一份长期记忆，也决定所有 child、Workflow Run、交互和审计属于
   谁。它不是普通业务字段。
2. 如果任务已经执行过一个或多个节点，再改变主体，就难以证明前后步骤读取的是同一个人的
   数据。
3. 每种新垂直服务都要记住“在哪个节点后绑定、什么时候冻结”，会增加框架使用难度。
4. Service 层本来就有持久化 Input Interaction，已经能够在创建 Workflow 前补齐事实，
   没必要再增加第二种晚绑定流程。
5. 删除晚绑定通道后，运行流程更短，状态图也更容易理解。

## 3. 术语说明

### 3.1 领域主体字段

领域主体字段是用户或业务系统理解的名称，例如：

- 保险：`customer_id`；
- 医疗：`patient_number`；
- 企业服务：`company_code`；
- 订单服务：`order_id`。

这些字段属于具体服务的强类型输入 Model，不要求公共框架统一字段名。

### 3.2 `owner_id`

`owner_id` 表示“当前数据属于谁、当前调用在谁的访问范围内执行”。它通常来自宿主登录态或
受控调用上下文，不由 ServiceAgent 猜测或填写。

`owner_id` 和 `subject_id` 不是同一个东西：

```text
owner_id   = account-A   # 谁拥有或有权办理这批数据
subject_id = 00003       # 这次具体处理哪个业务目标
```

同一个字符串形式的 `subject_id=00003` 可以分别存在于不同 owner 的数据范围中。公共查询
必须先按 `owner_id` 隔离，再按 `subject_id` 找目标，不能把“知道一个主体编号”视为跨 owner
访问授权。

### 3.3 `subject_id`

`subject_id` 是公共服务层和 Workflow 层使用的统一业务目标标识。它回答的是“这次服务和
任务正在处理哪个目标”，不等于某一份数据库文档的 ID，也不承诺数据库里一定已经存在某种
文档。

它不要求模型直接填写，也不要求每个领域把自己的字段改名。`subject_resolver` 在完整业务
输入通过 Pydantic 校验后，把领域字段确定性地转换成 `subject_id`。

一个 `subject_id` 可以关联：

- 零份记忆文档，例如正在为尚未建档的潜在客户收集资料；
- 一份记忆文档，例如当前只有客户档案；
- 多份不同 `memory_type` 的文档，例如客户档案、已有保单、风险测评和历史方案。

公共层使用 `subject_id` 的主要目的包括：

- 让 `ServiceInvocation`、Capability Run、Workflow Task、Subworkflow 和 Workflow Run
  指向同一个业务目标；
- 作为 SubjectMemory 查询和任务记忆快照的关联键；
- 防止同一个任务执行过程中从客户 00003 偷偷切换到客户 00001；
- 为列表、审计和并行任务提供稳定的筛选条件。

`subject_id` 通常只在一个受控范围内唯一。SubjectMemory 读取至少同时使用
`owner_id + subject_id + memory_type`，不能因为另一个 owner 也有同名 `subject_id` 就把
两份数据视为同一个主体。

### 3.4 领域文档前置条件

某个领域是否要求 `subject_id` 已经对应一份特定文档，由该领域的 Capability / TargetPolicy
决定，不属于公共 `subject_id` 合同。

保险方案推荐要求先存在正式客户档案，因为后续档案 Review、保费预算和方案生成都以它为
输入。因此它会执行：

```text
owner_id + subject_id
  → 在 CustomerProfileService 中读取客户档案
  → 档案存在、未逻辑删除、正文 customer_id 一致
  → 才允许创建保险方案 Workflow
```

另一个“为潜在客户建档”的 Workflow 即使同样 `requires_subject=True`，也可以允许当前没有
客户档案，因为创建档案本来就是它的业务目标。

### 3.5 服务级 Input Interaction

ServiceAgent 尚不能安全选择或执行 Capability 时，使用 `service_request_user_input` 创建的
持久化等待项。它用于收集启动主任务前的定位事实，例如客户编码。

它不属于业务 DAG，不创建 Workflow Node，也不消耗 Workflow Loop 轮次。

### 3.6 Workflow Input Interaction

Workflow 已经合法创建，并推进到某个节点后，由 `InputRequest` / `SkillNeedsInput` 产生的
等待项。它用于补充不改变任务身份的业务资料，例如年度保费预算、八维保障需求或冲突处理
意见。

### 3.7 创建期常量

创建期常量表示字段在 `TaskInstance` 创建时确定，之后所有 revision 都必须保持相同。
`subject_id` 属于创建期常量；`input_data`、步骤状态和 Interaction 不属于创建期常量。

## 4. 已确认的设计原则

1. 不增加 Repository 专用的“首次主体绑定”写入口。
2. 不增加“为空时可变、非空时不可变”的第三种字段可变性类型。
3. 不增加 Workflow 初始化节点类型，也不把初始化阶段变成一种新的 DAG 状态。
4. `TaskInstance.subject_id` 继续是创建期不可变字段。
5. 需要主体的主 Workflow 必须在创建前得到非空、已经过 resolver 解析和跨层一致性检查的
   `subject_id`。这条公共规则不代表必须存在某种领域文档。
6. 不需要主体的 Workflow 可以一直使用 `subject_id=None`。
7. 领域字段名不统一，由 `subject_resolver` 映射到公共 `subject_id`。
8. 不增加一份手写的“必填字段字符串列表”作为第二套 Schema。
9. 各 Action 的 Pydantic Model 是启动业务参数的唯一结构权威。
10. `TargetInputDecision.required_fields` 只记录“本次为什么需要补充哪些事实”，用于当前等待项
    和审计；它不是静态配置，也不替代 Pydantic Model。
11. 缺少主体定位事实属于 Service 层 Input；保费预算等不改变任务身份的资料仍可属于
    Workflow 层 Input。
12. ServiceAgent 仍以 LLM 选择能力为主；公共 Runtime 负责主体解析、实例复用和跨层一致性，
    具体文档存在性与领域访问条件由对应服务的 TargetPolicy 确定性复核。
13. 保险方案在客户档案不存在或当前 owner 不可访问时，选择
    `TargetInputDecision(invocation_id=None)` 告知用户并要求修改客户编码，不直接终止整个
    服务。该选择复用现有协议，代码改动更小。
14. 不修改 DeerFlow、LangChain、LangGraph。
15. 不做代码、运行任务或数据库的前后版本兼容。

## 5. 总体架构

```mermaid
flowchart TD
    U["用户提出服务请求"] --> SA["ServiceAgent 判断 Action"]
    SA --> Q{"启动 Action 的主体事实是否齐全"}
    Q -- "否" --> SI["创建无 Invocation 的 Service Input Interaction"]
    SI --> WU["等待用户补充"]
    WU --> SR["service_resolve_interaction 保存回答"]
    SR --> SA
    Q -- "是" --> VM["Pydantic 校验完整 Action Model"]
    VM --> RES["subject_resolver 解析 subject_id"]
    RES --> CI["公共 Runtime 核对主体与实例目标一致"]
    CI --> TP["领域 TargetPolicy 校验业务前置条件和实例目标"]
    TP --> OK{"领域前置条件是否满足"}
    OK -- "保险档案不存在或不可访问" --> TI["无 Invocation 的 TargetInputDecision"]
    TI --> WU
    OK -- "有效" --> INV["创建或复用 subject_id 已确定的 ServiceInvocation"]
    INV --> RUN["创建或复用同主体 Capability Run"]
    RUN --> TASK["创建 subject_id 已确定的 Workflow Task"]
    TASK --> DAG["执行 DAG；只补充非身份业务资料"]
```

这张图有两个重要边界：

- `TASK` 之前，主体可以处于“尚未收集”的状态，但不能创建主 Workflow。
- `TASK` 之后，主体不再变化；节点只能补充普通业务输入。

图中的“领域前置条件”不能下沉成公共 `subject_id` 的存在性检查。公共 Runtime 不知道保险
方案需要客户档案，也不知道其它领域需要订单、病历还是根本不需要任何记忆文档。

## 6. 公共 Workflow 层方案

### 6.1 给 `TaskDefinition` 增加 `requires_subject`

建议增加：

```python
class TaskDefinition(BaseModel):
    ...
    requires_subject: bool = False
```

语义如下：

- `False`：Workflow 可以没有主体；也允许调用方主动提供主体。
- `True`：任何 `TaskInstance.from_definition()` 创建路径都必须收到非空 `subject_id`。

不在 `WorkflowEngine.start()` 的某一个分支里单独判断，而是在
`TaskInstance.from_definition()` 这一统一工厂边界判断。原因是根任务、Subworkflow child 和
Workflow Convergence Run 都通过这个工厂创建；在这里检查可以避免某条内部创建路径漏掉规则。

规则：

```text
definition.requires_subject = True 且 subject_id 为空
  → 在 TaskInstance 持久化前明确拒绝
```

Subworkflow child 和 Workflow Run 会继承根任务的 `subject_id`。如果一个需要主体的 child
被挂在无主体父任务下，创建 child 时直接暴露定义装配错误，不允许创建半合法子任务。

### 6.2 删除 Workflow 后绑定公共通道

为了让公共 API 与创建期不可变规则一致，建议断代删除：

- `SkillExecutionResult.bind_subject_id`；
- `WorkflowEngine.bind_subject()`；
- `WorkflowEngine._bind_subject_in_snapshot()`；
- `WorkflowTaskService.bind_subject()`；
- Engine 在 Skill 结果提交时处理 `bind_subject_id` 的分支；
- Workflow README 和技术指南中关于“节点查询成功后后绑定主体”的说明。

删除后只剩一条主体写入路径：创建 `TaskInstance` 时写入。

不删除 `TaskInstance.subject_id`，也不把它改成必填，因为仍有不需要主体的 Workflow。

### 6.3 记忆快照的行为

当前 `WorkflowEngine.start()` 在收到非空 `subject_id` 时，会在创建根任务前读取
`SubjectMemoryCatalog` 并冻结 `TaskMemoryContext`。本方案保留这个行为。

修复后，保险方案任务从一开始就同时具备：

- 正确的 `subject_id`；
- 与该主体一致的 `TaskMemoryContext`；
- 后续 child / Workflow Run 可继承的稳定身份。

不会再出现“前几个节点没有记忆，后面某个节点突然换成另一位客户记忆”的可能性。

## 7. 公共 Service 层方案

### 7.1 保留现有三项公共机制

本方案不新建另一个配置系统，继续使用：

1. `ServiceCapabilityDefinition.requires_subject`：声明这项 Capability 真正执行时必须有主体。
2. `subject_resolver`：从已经通过 `input_model` 校验的领域参数中解析显式主体。
3. `TargetPolicy`：根据最新 Repository 状态决定创建、复用、询问、选择或拒绝。

公共 Runtime 只要求最终目标具有非空且前后一致的 `subject_id`。它不会拿这个 ID 去猜某个
SubjectMemoryModule，更不会统一规定“必须读取到一份文档”。需要哪种文档、什么状态算可用，
由领域 TargetPolicy 或领域 Service 判断。

### 7.2 明确 `requires_subject` 的准确语义

保险方案 Primary Capability 是 Action 判别联合：

- `start` 参数中有 `customer_id`；
- `respond`、`status`、`advance` 等后续 Action 不应要求模型重复填写 `customer_id`，它们的
  主体来自既有 `ServiceInvocation` / Run。

因此，公共层需要把 `requires_subject` 解释为：

> 在创建 Invocation、Run、取得执行租约或调用 Handler 前，最终解析出的执行目标必须具有
> 非空主体。

它不应被解释为：

> Capability 的每一个 Action 分支都必须在模型参数中重复携带主体字段。

### 7.3 Action 感知的 `subject_resolver`

保险方案 resolver 的建议逻辑：

```python
def resolve_plan_subject(context):
    request = PlanRecommendationCapabilityInput.model_validate(
        context.capability_input
    )
    if request.command.action == "start":
        return request.command.customer_id
    return None
```

- `start`：主体来自强类型 `customer_id`。
- 后续 Action：resolver 返回 `None`，表示“本次输入没有重新选择主体”，不是“该能力允许无
  主体执行”。TargetPolicy 必须从唯一真实旧实例和 Run 返回主体。

resolver 仍是同步、确定性函数，不访问 Repository，不重新解析用户自由文本。

### 7.4 TargetPolicy 后形成唯一的 `effective_subject_id`

Runtime 在 TargetPolicy 返回 `ResolvedTargetDecision` 后，统一计算：

```text
input_subject  = subject_resolver 从业务输入解析出的主体
target_subject = TargetPolicy 从真实目标返回的主体

如果两者都有值且不相等：执行前拒绝
effective_subject_id = input_subject 或 target_subject

如果 capability.requires_subject=True 且 effective_subject_id 为空：执行前拒绝
```

之后所有创建和校验都只使用 `effective_subject_id`：

- `ServiceInvocation.subject_id`；
- `ServiceCapabilityRun.subject_id`；
- 取得租约后的最新状态复核；
- Workflow Handler 上下文；
- Workflow Task 启动参数；
- 输出结果和只读 Probe 的主体一致性检查。

这里的“校验”只指 ID 的格式、来源和跨对象一致性，不包含“客户档案是否存在”。保险档案
读取发生在第 8.3 节的领域 TargetPolicy 中。

这不是“晚绑定”。`effective_subject_id` 在任何 Invocation/Run/Workflow 新建和 Handler 执行
之前已经确定。

### 7.5 TargetPolicy 必须回传主体

对于 `requires_subject=True` 的 Capability：

- `start` 的 `ResolvedTargetDecision.target.subject_id` 必须等于 resolver 解析结果；
- 后续 Action 的 `target.subject_id` 必须来自所选 `ServiceInvocation` / Run；
- 多个候选时仍进入 Selection，不能用当前焦点或更新时间猜测；
- 旧实例、Run 和 Task 的主体只要有一个为空或互相不一致，就按断代策略拒绝，不尝试修复旧
  记录。

这一节要求 TargetPolicy 回传的是目标身份。它没有要求所有 TargetPolicy 都查询 SubjectMemory。
保险方案随后增加客户档案前置检查，是领域实现；其它服务可以采用不同规则。

### 7.6 启动前缺少字段时怎样询问

`StartPlanCommand.customer_id` 改成必填非空字符串。它表达“一个可以真正执行的 start 必须
具备 customer_id”。

如果用户只说“进行方案推荐”，ServiceAgent 不应调用一个缺字段的 start，也不应编造客户
编码，而应调用 `service_request_user_input`。

公共 ServiceAgent Prompt 和该控制 Tool 的 description 要明确：

- 用户事实缺失时必须询问，不能从焦点、历史自由文本或示例中猜值；
- 只询问当前启动动作缺失的最小事实；
- 询问不代表 Primary Capability 已经执行；
- 用户回答后，重新提交完整的强类型 Capability 参数。

如果模型仍错误调用了缺少 `customer_id` 的 Capability，现有有界输入修正会阻止 Handler
执行；修正说明还应提醒“用户没有提供该事实时改用 `service_request_user_input`，不能为了
满足 Schema 自行补值”。

这里不增加静态 `required_fields` 配置列表。真正的必填结构继续由
`StartPlanCommand` 的 Pydantic Schema 定义。

### 7.7 启动前 Input 不绑定旧焦点实例

当前 `request_input()` 回调在没有本轮 Capability 结果时，也可能把 Input 绑定到当前
`selected` 焦点实例。这会带来一个风险：焦点仍是客户 00003，用户正在启动另一份尚未提供
编码的方案，问题却被错误挂到 00003 的实例上。

建议把公共语义收紧为：

- `last_response is None`：这是选定 Capability/实例前的补充问题，创建
  `invocation_id=None` 的 `ServiceInteraction`；不能继承普通焦点。
- `last_response is not None`：同一轮已经执行了某个 Capability，后续补充问题才可以绑定
  到该真实结果的 Invocation。
- TargetPolicy 如果明确需要某个既有实例上的资料，继续通过
  `TargetInputDecision.invocation_id` 指定，并由 Runtime 复核。

这项规则是通用层修改，不硬编码 `customer_id` 或保险服务。

### 7.8 用户回答后的恢复

现有入站 Continuation 门保持不变：

1. 下一轮只绑定唯一 `service_resolve_interaction`；
2. Runtime 保存用户对真实 Input Interaction 的回答；
3. 保存成功后，同一 ServiceAgent Run 清除一次性 Continuation；
4. 恢复普通 Capability Tool 集合；
5. ServiceAgent 根据原请求和结构化回答生成完整 `start(customer_id=...)`；
6. 再执行 Pydantic、subject resolver、TargetPolicy 和权限校验。

Input Interaction 只负责保存用户回答，不直接创建 Workflow，也不把任意文本写进
`TaskInstance.input_data`。

## 8. 保险方案服务的具体改造

### 8.1 强类型启动命令

建议将：

```python
customer_id: str | None = None
```

改为：

```python
customer_id: str = Field(min_length=1, description="...")
```

`coverage_needs` 和 `premium_budget` 继续可选，因为它们不决定任务身份，可以在 Workflow
内部按业务需要补充。

### 8.2 Capability 定义和绑定

保险方案 Primary Capability 改为：

- `requires_subject=True`；
- 声明并绑定 action-aware `subject_resolver`；
- 保留 `model_selects_target=False`；
- 保留现有 TargetPolicy、CompletionPolicy、Attempt、Probe 和防重机制。

模型仍不能填写 `ServiceInvocation.subject_id`、`invocation_id` 或 `run_id`。

### 8.3 启动 TargetPolicy

本节是保险方案的领域规则，不属于公共 `subject_id` 语义。公共层已经完成的是
`customer_id -> subject_id` 映射和身份一致性；保险方案在此基础上判断它能否获得制定方案
所必需的客户档案。

`action=start` 的确定性处理顺序建议为：

1. 取得 resolver 已解析的 `customer_id`。
2. 使用 `CustomerProfileService` 按 `owner_id + customer_id` 读取真实档案。
3. 找不到时不区分“完全不存在”和“属于另一个 owner”，避免跨 owner 探测。
4. 返回 `TargetInputDecision`，询问用户核对并修改客户编码；此时
   `invocation_id=None`，不终止服务，也不创建 ServiceInvocation、Run 或 Workflow Task。
5. 找到后检查返回档案正文的 `customer_id` 与请求一致。
6. 查询同主体未结束的保险方案：
   - 存在唯一同主体活动 Run：根据用户意图引导继续，而不是重复 start；
   - 存在多个真实候选：进入 Selection；
   - 只有其它主体的活动 Run：允许为当前客户创建并行新实例；
   - 没有同主体 Run：返回新建目标。
7. 新建目标必须携带 `target.subject_id=customer_id`。

这里已经在两个可行出口中作出选择：

- 不采用“直接终止当前服务，要求用户重新发起”的出口；
- 采用现有无 Invocation 的 `TargetInputDecision`，让用户在下一轮修正 `subject_id`。

原因不是把 Input 当成唯一正确业务语义，而是它已经由公共 Runtime、持久化 Interaction 和
Continuation 完整支持，所需改动更少，用户也不需要重新描述“进行保险方案推荐”。

不再依靠“客户编码是否出现在用户原话字符串中”判断是不是另一位客户。强类型输入和
resolver 已经给出确定值，可以直接比较主体。

### 8.4 `InsuranceService.start_plan_recommendation()`

建议改为只接受非空 `customer_id: str`：

- 方法入口再次规范化并拒绝空值；
- 在创建 Task 前再次只读核对档案仍存在且身份一致；
- 调用 `start_task(subject_id=customer_id, input_data={"customer_id": ...})`；
- 不再创建 `subject_id=None` 的任务；
- 不再把错误 customer_id 留给第一个 Workflow 节点纠正。

TargetPolicy 的读取负责正常业务反馈；该方法内的再次核对用于防止 TargetPolicy 检查后、Task
创建前档案被并发删除或替换。若发生这种极小概率的竞态，必须在没有创建 Workflow Task 的
情况下明确失败，不能换成另一个客户继续。

### 8.5 `PlanRecommendationTaskInput`

将 `customer_id` 改为必填非空字段，并更新注释：

- 它是启动时已经校验的任务输入快照；
- 它必须与 `TaskInstance.subject_id` 完全相同；
- 它不再承担“先留空，之后由 InputRequest 补齐”的语义。

### 8.6 `insurance-plan-load-profile` Handler

第一个节点保留“读取真实档案并生成阶段 1 输入”的职责，但删除主体收集和后绑定职责：

- 从 `context.task.subject_id` 取得公共层权威主体；
- 读取 `context.input_data.customer_id`，断言它与任务主体相同；
- 不再为 `/customer_id` 生成 `InputRequest`；
- 不再返回 `bind_subject_id`；
- 找不到已绑定主体的档案时，明确失败当前任务，不允许在同一任务中换客户；
- `coverage_needs` 为空时仍可生成 Workflow Input，因为它不会改变任务身份；
- 成功后照常输出档案、版本和 `stored_profile`。

### 8.7 档案 Review 和保费预算顺序

修复后，档案完整的正常路径应稳定为：

```text
服务级客户编码收集与公共身份解析
  → 保险方案领域校验客户档案存在且当前 owner 可访问
  → 创建已绑定主体的 Workflow
  → load-customer-profile
  → review-profile-draft（人工 Review）
  → archive-profile
  → confirm-premium-budget（缺少预算时 Workflow Input）
  → 后续保额与保费定价流程
```

不会在“客户编码缺失”时返回一个没有待答项的 `RUNNING` 任务，也不应再出现“正在后台推进
中”替代档案 Review 的情况。

## 9. 不同场景的处理矩阵

| 场景 | 处理层级 | 是否创建 ServiceInvocation | 是否创建 Workflow Task | 结果 |
| --- | --- | ---: | ---: | --- |
| 用户说“进行方案推荐”，未提供客户编码 | ServiceAgent Input | 否 | 否 | 询问客户编码 |
| 用户提供空字符串或结构不合法编码 | Pydantic / 输入修正 | 否 | 否 | 明确要求重新提供，不允许编造 |
| 编码格式合法，但当前 owner 下找不到档案 | 保险方案 TargetPolicy Input | 否 | 否 | 保持服务待答，提示修改编码，不泄露其它 owner 数据 |
| 编码和客户档案前置条件有效，没有同主体活动方案 | TargetPolicy Resolved | 是，绑定主体 | 是，绑定主体 | 进入档案 Review |
| 编码和客户档案前置条件有效，已有同主体活动方案 | TargetPolicy | 复用或要求用户选择 | 不重复新建 | 继续真实旧 Run |
| 编码和客户档案前置条件有效，同时还有其它客户方案在运行 | TargetPolicy | 新建当前主体实例 | 新建当前主体 Task | 两位客户并行，互不串线 |
| 用户回答档案 Review | Workflow Continuation | 复用 | 复用 | 回答真实待答项 |
| 用户补充保费预算 | Workflow Input | 复用 | 复用 | 更新当前 Task 输入并继续 |
| 已创建 Task 后档案突然被删除 | Workflow Handler 明确失败 | 复用 | 不换主体、不重建 | 结束当前异常任务，重新发起新请求 |
| 旧数据库存在 `subject_id=None` 的保险方案任务 | 断代拒绝 | 不修复 | 不恢复 | 不增加兼容或迁移逻辑 |
| 一个不需要主体的教学 Workflow | 普通启动 | 按服务需要 | 可以 `subject_id=None` | 不受影响 |

## 10. 必须保持的状态不变量

实施后，公共 Runtime 和保险方案都必须满足：

1. `TaskDefinition.requires_subject=True` 的任何 `TaskInstance` 都有非空 `subject_id`。
2. `TaskInstance.subject_id` 创建后永远不变。
3. 根任务、Subworkflow child、Workflow Run 的主体必须一致。
4. `TaskMemoryContext.subject_id` 必须与根任务主体一致。
5. `ServiceInvocation.subject_id`、`ServiceCapabilityRun.subject_id`、Workflow Task 主体必须
   一致。
6. `start` 输入显式主体与 TargetPolicy 目标主体必须一致。
7. 后续 Action 不要求模型重新填写主体，也不允许它改主体。
8. 当前焦点只用于导航，不能替代本次强类型输入的主体。
9. 缺少主体时不创建 Primary Run 或 Workflow Task。
10. 公共层不要求 `subject_id` 对应特定文档；是否存在必需文档由领域规则决定。
11. 对保险方案而言，客户档案不存在或当前 owner 不可访问时，创建无 Invocation 的 Input，
    不创建半成品任务。
12. `coverage_needs`、`premium_budget` 等普通资料的补充不会改变主体。
13. 旧的无主体保险方案任务不进行自动修复。

## 11. 预计修改范围

### 11.1 公共 Workflow 层

- `business/src/business_platform/workflows/models.py`
  - `TaskDefinition` 增加 `requires_subject`；
  - 删除 `SkillExecutionResult.bind_subject_id`。
- `business/src/business_platform/workflows/engine.py`
  - 删除后绑定方法和执行结果分支；
  - 保持主体创建期不可变。
- `business/src/business_platform/workflows/service.py`
  - 删除公开 `bind_subject()` 代理。
- `business/src/business_platform/workflows/orchestration.py`
  - child 创建继续继承主体，并依赖统一工厂检查。
- `business/src/business_platform/workflows/README.md`
- `business/src/business_platform/workflows/TECHNICAL_GUIDE.md`
  - 删除晚绑定说明，改成 Service 预收集与创建期绑定。

### 11.2 公共 Service 层

- `business/src/business_platform/services/models.py`
  - 更新 `requires_subject`、Target 与 resolver 的语义注释；预计不增加新的持久化字段。
- `business/src/business_platform/services/catalog.py`
  - 保持“有 resolver 时先向 ServiceAgent 暴露 Capability”的规则；
  - 更新装配检查和注释，允许后续 Action 由 TargetPolicy 提供既有主体。
- `business/src/business_platform/services/orchestration.py`
  - 将主体最终非空检查放到 TargetPolicy 之后、实例创建之前；
  - 统一计算并传递 `effective_subject_id`；
  - 启动前 Input 不再自动绑定普通焦点实例；
  - 不增加“公共层按 subject_id 强制读取某份记忆文档”的逻辑；
  - 在租约、Run、Handler 前继续复核一致性。
- `business/src/business_platform/services/agent.py`
  - 增强 Prompt 和 `service_request_user_input` description；
  - 明确“缺用户事实时询问，不能为满足 Schema 编造”。

### 11.3 保险方案领域层

- `business/src/business_platform/verticals/insurance/plan_service.py`
  - `StartPlanCommand.customer_id` 必填；
  - Capability 改为 `requires_subject=True`；
  - 新增并绑定 action-aware resolver；
  - TargetPolicy 在新建前验证档案并回传主体；
  - 档案不存在或不可访问时返回无 Invocation 的 `TargetInputDecision`；
  - 后续 Action 从真实 Run 回传主体。
- `business/src/business_platform/verticals/insurance/service.py`
  - `start_plan_recommendation()` 不再接受空客户编码；
  - 创建 Task 前再次核对档案；
  - 始终以客户编码启动已绑定主体的 Task。
- `business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py`
  - `PlanRecommendationTaskInput.customer_id` 必填；
  - `TaskDefinition.requires_subject=True`；
  - load-profile 删除客户编码 Input 与 `bind_subject_id`。
- `business/src/business_platform/verticals/insurance/README.md`
  - 删除“客户编码错误时先建空任务、节点后绑定”的旧说明。

### 11.4 全局开发说明

- `AGENTS.md`
- `business/README.md`（如现有总览涉及主体绑定）
- `business/docs/development-standards/TOOL_CALL_RELIABILITY_GUIDE.md`

代码落地后应增加一条可跨领域复用的规范：

> 身份型启动字段必须在创建需要主体的 Workflow 前由 Service 层补齐；Workflow Node 不得
> 通过执行结果后绑定或更换 `TaskInstance.subject_id`。

## 12. 分步实施计划与进度

### 步骤 0：阅读规范并核对真实代码

状态：**已完成**

已经做：

- 完整阅读 Tool 调用可靠性开发指南。
- 核对 Service、Workflow、保险方案三个层级的真实实现。
- 确认 `ServiceInteraction` 可以无 Invocation 持久化。
- 确认当前晚绑定与 Repository 不可变检查互相冲突。
- 确认不需要修改 DeerFlow、LangChain 或 LangGraph。

### 步骤 1：形成详细方案和交接文档

状态：**已完成，且已通过用户审核**

已经做：

- 创建本文档。
- 写清目标、根因、公共合同、保险方案改造、失败矩阵、不变量、文件范围和实施顺序。
- 根据用户审核反馈，明确 `subject_id` 只是通用业务目标标识，可以关联零份、一份或多份
  记忆文档；客户档案存在性只属于保险方案领域前置条件。
- 已选择“档案不存在或不可访问时，通过无 Invocation 的 TargetInputDecision 让用户修改
  customer_id”，不选择直接终止服务。
- 在编码前标明断代版本和测试限制；用户审核后已按后续步骤实施。

### 步骤 2：用户审核方案

状态：**已完成**

审核重点：

1. 是否同意删除 Workflow 公共后绑定 API，而不只是停止保险方案调用它。
2. 是否同意 `TaskDefinition` 增加单一布尔字段 `requires_subject`，不增加手写必填字段列表。
3. 是否同意启动前、尚未选定实例的 Service Input 一律不继承普通焦点。
4. 是否同意保险方案启动的 `customer_id` 改成必填，缺失时由 ServiceAgent 先询问。
5. 是否同意对相关定义做断代版本升级，旧运行任务不恢复。

以下边界已经在本轮讨论中确认，不再作为待选项：

- 公共层只关注非空、稳定、一致的 `subject_id`，不强制其对应某一份数据库文档；
- 客户档案是否存在且当前 owner 可访问，是保险方案 TargetPolicy 的领域规则；
- 该领域检查失败时使用无 Invocation 的 `TargetInputDecision` 让用户修改客户编码。

审核结果：

- 用户已确认公共层只关注 `subject_id`，保险方案领域单独检查客户档案。
- 用户已确认档案不存在或不可访问时采用改动较小的 Input 路径。
- 用户已在 2026-08-14 明确要求按照本文档开始编码。

### 步骤 3：收紧 Workflow 创建期主体合同

状态：**已完成**

已经做：

- 在 `workflows/models.py` 的 `TaskDefinition` 增加 `requires_subject`，默认值为 `False`，
  不影响没有主体概念的 Workflow。
- 在唯一 Task 工厂 `TaskInstance.from_definition()` 中规范化 `subject_id`，并在
  `requires_subject=True` 时拒绝空值。该检查发生在持久化和任何节点执行之前。
- 在 `workflows/pipeline.py` 的 `WorkflowPipeline` 和 `workflow()` builder 中贯通
  `requires_subject`，避免只在某一个垂直服务的启动函数里临时检查。
- 删除 `SkillExecutionResult.bind_subject_id`、`WorkflowEngine.bind_subject()` 和
  `WorkflowTaskService.bind_subject()`，同时删除 Engine 在步骤提交后补写主体的分支。
- 更新记忆采集和 Engine 注释，明确根任务只能在创建前采集主体记忆，Handler 不能改变
  任务身份。

实施说明：

- 本步骤没有修改 Repository 的 `subject_id` 不可变规则；创建期身份屏障继续保留。
- 本步骤没有增加数据库字段或迁移。
- 保险方案旧 Handler 仍暂时引用已删除的 `bind_subject_id`，将在步骤 6 一并断代修改；当前
  中间状态尚不能作为最终可运行版本交付。

### 步骤 4：调整 Service Runtime 的主体归约

状态：**已完成**

已经做：

- 调整 `ServiceCapabilityDefinition.subject_resolver` 与
  `ServiceCapabilitySubjectContext` 的注释合同：start 一类 Action 返回输入主体，后续
  Action 可以返回 `None`，再由 TargetPolicy 从真实旧实例回传主体。
- 将 `requires_subject` 的最终非空检查移到 TargetPolicy 之后。Runtime 使用
  `decision.target.subject_id or resolved_subject_id` 形成唯一 `effective_subject_id`。
- 对每个 `ResolvedTargetDecision` 增加公共主体屏障：TargetPolicy 返回值必须与非空的
  resolver / `ServiceRequest.subject_id` 一致；`requires_subject=True` 时最终主体不得为空。
- Invocation 授权、创建或复用、Confirmation、租约后复核、Run 创建以及 Handler 前最终
  复核全部统一使用 `effective_subject_id`，不再各自从焦点或请求猜主体。
- 保留取得租约后的 TargetPolicy 二次只读复核；二次 Decision 若改变主体、实例或 Run，
  本轮在 Handler 前结束。
- 将选定 Capability 之前的 `service_request_user_input` 改成默认
  `invocation_id=None`。只有已经有真实 Capability 结果的组合操作才继承该结果的实例；
  TargetPolicy 自己的 Input 仍显式使用 Decision 中的 `invocation_id`。
- 加强 `service_request_user_input` description、ServiceAgent Prompt 和输入修正提示：
  必填事实不存在时必须询问用户，不能从旧焦点、其它实例、示例或常识编造。
- 增加 `service_capability_subject_resolved` JSON 日志，完整记录 resolver、输入主体、策略
  主体、最终主体、Decision 和已校验 Capability 输入。

实施说明：

- 公共层只比较主体 ID，没有读取 `CustomerProfile` 或其它领域文档。
- 没有增加静态必填字段列表，也没有增加 Repository 特殊提交入口。

### 步骤 5：改造保险方案启动边界

状态：**已完成**

已经做：

- 将 `StartPlanCommand.customer_id` 改成必填非空字段，并在字段 description 中明确值必须
  来自用户本轮提供或确认；缺失时应调用 `service_request_user_input`，不能借用旧焦点。
- 删除 `CustomerIdInputAnswer` 及动态 Workflow Input Schema 中的 `/customer_id` 回答
  分支。客户编码现在只在 Service 启动前收集，不再作为已创建 Workflow 的输入补丁。
- 将保险方案 Primary Capability 改成 `requires_subject=True`，声明并绑定
  `INSURANCE_PLAN_SUBJECT_RESOLVER`。resolver 对 `start` 返回 `customer_id`，对后续 Action
  返回 `None`。
- 将 TargetPolicy 的 `start` 分支改成先按 `owner_id + customer_id` 调用
  `CustomerProfileService.read_profile()`：
  - 档案不存在或当前 owner 不可访问时，返回 `TargetInputDecision(invocation_id=None)`；
  - 档案正文身份不一致时，在创建实例前拒绝；
  - 只把同主体未结束 Run 视为重复启动冲突；其它客户的活动方案不再阻止并行新建；
  - 新建目标显式返回 `target.subject_id=customer_id`。
- 后续 Action 的 TargetPolicy 现在要求 Invocation、Primary Run 和 Workflow Task 具有同一
  非空主体，并把该主体写入 `ResolvedTargetDecision.target.subject_id`；旧无主体运行不做
  自动修复。
- 在 `execute()` 启动 Workflow 前再次断言 `command.customer_id` 与
  `ServiceInvocation.subject_id` 相同，不再使用二选一回退值。
- 增加 `insurance_plan_profile_preflight` JSON 日志，记录完整客户档案查询结果和身份核对
  结论；该日志发生在任何业务执行前。
- 加强保险方案 Capability description 和 ServiceAgent Prompt 的客户编码收集说明。

### 步骤 6：改造保险方案 Workflow

状态：**已完成**

已经做：

- 将 `InsuranceService.start_plan_recommendation()` 的 `customer_id` 改成必填字符串；方法
  入口规范化空白，并在创建 Task 前第二次读取正式客户档案和核对正文身份。
- 同步将业务 HTTP 入口 `StartPlanRecommendationRequest.customer_id` 改成必填非空字段。
  HTTP 没有 ServiceAgent 的启动前对话，不能再创建 Task 后依赖 Workflow 追问主体。
- Task 启动始终同时写入 `subject_id=customer_id` 和
  `input_data.customer_id=customer_id`；不再创建无主体方案任务。
- 将 `PlanRecommendationTaskInput.customer_id` 改成必填非空字段，明确它是创建期身份
  快照，不是等待后续补齐的参数。
- 主方案 Workflow 和 pricing Subworkflow 都声明 `requires_subject=True`，保证根任务、
  child 和 Workflow Convergence Run 都经过统一 Task 工厂的主体检查。
- `insurance-plan-load-profile` Handler 现在先断言 `TaskInstance.subject_id`、Task 输入和
  档案正文中的客户编码完全相同；它不再生成 `/customer_id` Input，也不再请求
  `bind_subject_id`。
- 已绑定档案在 Task 创建后消失时明确让当前任务失败，不允许在同一 Task 中换成另一客户。
- `coverage_needs`、`premium_budget` 和档案冲突处理仍保留原有 Workflow Input 语义，
  因为它们不会改变任务身份。

### 步骤 7：断代版本和文档同步

状态：**已完成**

已经做：

- 保险方案 Service、Primary Capability 和 TargetPolicy 已从 V4 断代升级到 V5。
- 保险方案 ServiceAgent Prompt 已从 V5 升到 V6。
- 保险方案主 Workflow、pricing Subworkflow、全部 Skill/Evaluator 引用已从 V8 升到 V9，
  两份 WorkflowAgent Prompt 版本同步改为 V9。
- 没有注册旧 V4/V8 定义，没有增加旧 payload 转换器或旧任务恢复分支。
- 更新根 `AGENTS.md`、`business/README.md`、保险模块 README、Workflow README、Workflow
  技术指南和 `TOOL_CALL_RELIABILITY_GUIDE.md`。
- 可靠性指南升级到 2.2，新增“身份型字段必须在需要主体的 Task 创建前收集”“公共主体
  一致性不等于领域文档存在性”“启动前 Input 不继承旧焦点”等跨领域规则和评审项。

### 步骤 8：静态收尾与交接

状态：**已完成**

已经做：

- 全仓静态搜索确认产品 Python 代码中已不存在 `bind_subject_id`、`bind_subject()` 定义或
  调用；README 中只保留“该入口已经删除”的说明。
- 核对主方案 Workflow、pricing Subworkflow 与 Workflow Convergence Run 的主体传递路径；
  根任务由 `InsuranceService` 传入主体，child/Run 由公共 Engine 继承父任务主体。
- 核对 HTTP、ServiceAgent、Capability、TargetPolicy、Service、Task 输入和首节点的
  `customer_id` / `subject_id` 合同一致。
- 对本次涉及的 12 个 Python 文件执行 `ruff check`，结果为 `All checks passed!`。
- 对同一组 Python 文件执行 `ruff format --check`，结果为全部已格式化。
- 对本次代码和文档文件执行 `git diff --check`，没有空白错误。
- 没有添加或修改测试代码，没有运行测试，没有修改 DeerFlow、LangChain 或 LangGraph。
- 没有新增 DDL 或数据库迁移。

## 13. 断代与数据库处理

### 13.1 不做什么

- 不为旧 `StartPlanCommand(customer_id=None)` 增加兼容分支。
- 不保留 V4/V8 定义供旧任务恢复。
- 不迁移旧 `TaskInstance` 的 `subject_id`。
- 不扫描历史 Input Interaction 猜测旧任务属于哪个客户。
- 不新增数据库列或 DDL migration。
- 不自动删除旧数据库记录。

### 13.2 为什么预计不需要数据库 DDL

本次增加的是 `TaskDefinition.requires_subject` 这类启动期内存定义字段，删除的是
`SkillExecutionResult.bind_subject_id` 这类执行协议字段；`TaskInstance.subject_id`、
`ServiceInvocation.subject_id` 和 `ServiceCapabilityRun.subject_id` 已经存在。因此预计不需要
改变表结构。

旧运行记录可以继续留在数据库中用于审计，但新代码不保证恢复或继续它们。若部署方选择清空
业务数据库，应另行确认具体文件或表，这是破坏性运维操作，不由本次代码自动执行。

## 14. 日志设计

本次修改应延续“一个事件一个完整 JSON”的日志规范，至少补充或复用以下信息：

### 14.1 启动前请求 Input

- `event`；
- `request_id`；
- `service_id`；
- `requested_action`；
- `missing_field_paths`；
- `service_interaction_id`；
- `invocation_id=null`；
- 完整 `ServiceRequest`；
- 完整模型响应和 Tool Call；
- `execution_started=false`。

### 14.2 主体解析和目标策略

- resolver 名称；
- Action；
- 完整已校验 Capability 输入；
- `input_subject_id`；
- `target_subject_id`；
- `effective_subject_id`；
- 候选 Invocation / Run 的身份摘要；
- TargetPolicy Decision；
- `execution_started=false`。

公共主体解析日志到此为止，不把“是否找到某份文档”伪装成公共主体规则。

保险方案 TargetPolicy 另行记录领域前置条件：

- `owner_id`；
- `customer_id / subject_id`；
- `CustomerProfileService` 查询是否命中；
- 返回档案正文中的 `customer_id` 是否一致；
- 最终是 `ResolvedTargetDecision` 还是无 Invocation 的 `TargetInputDecision`；
- `execution_started=false`。

### 14.3 一致性拒绝

主体不一致时记录：

- ServiceRequest 主体；
- resolver 主体；
- TargetPolicy 主体；
- Invocation 主体；
- Run 主体；
- Workflow Task 主体；
- 当前 checkpoint；
- 完整已校验输入和堆栈。

日志可以包含客户业务数据，但不能包含 API Key、Authorization Header、Cookie、数据库密码等
平台秘密。

## 15. 验收标准

虽然本任务按要求不写、不改、不运行测试，代码完成后仍要按下面标准做静态验收，并把动态
验证留给后续人工或单独授权的测试任务。

下面的勾选表示对应代码路径和静态合同已经核对，不表示已经跑过真实模型对话、数据库或并发
测试。

### 15.1 公共合同

- [x] `TaskDefinition.requires_subject=True` 时，所有 Task 创建路径都拒绝空主体。
- [x] 产品代码中不存在 `SkillExecutionResult.bind_subject_id`。
- [x] 产品代码中不存在公共 `WorkflowTaskService.bind_subject()`。
- [x] `subject_id` 仍在 Repository 创建期不可变字段中。
- [x] 不需要主体的 Workflow 仍可以正常定义。
- [x] 公共 Runtime 没有要求 `subject_id` 必须对应某个 SubjectMemory 文档。

### 15.2 Service Runtime

- [x] `requires_subject=True` 的 Capability 在 Handler 前一定得到 `effective_subject_id`。
- [x] 输入主体与目标主体不一致时，在任何写操作前拒绝。
- [x] 后续 Action 不要求模型重复填写主体。
- [x] 启动前 Input 不继承旧焦点 Invocation。
- [x] TargetPolicy 可以返回无 Invocation 的 `TargetInputDecision`。
- [x] 没有增加领域字段名硬编码或静态必填字符串列表。

### 15.3 保险方案

- [x] `start` 缺少客户编码时，不创建 Invocation、Run 或 Workflow Task。
- [x] 无效或无权访问的客户编码返回无 Invocation 的 Input，不创建 Workflow Task。
- [x] 有效客户编码创建的三层对象主体完全一致。
- [x] 第一个 Workflow 节点不再请求 customer_id，也不再后绑定。
- [x] 正常首个用户交互是档案 Review；若档案缺少 coverage_needs，则是明确的保障需求 Input。
- [x] 档案确认后仍进入年度保费预算步骤。
- [x] 同一服务可以并行运行不同客户的方案，不借用旧焦点主体。
- [x] 旧无主体任务不被自动修复。

### 15.4 约束

- [x] 没有修改 DeerFlow、LangChain、LangGraph。
- [x] 没有新增数据库迁移。
- [x] 没有代码或数据库兼容分支。
- [x] 没有添加或修改测试代码。
- [x] 没有运行测试。

## 16. 风险与防护

### 16.1 模型没有主动选择 Input Tool

风险：用户缺少客户编码时，模型仍尝试调用不完整的 `start`。

防护：强类型 Model 在 Handler 前拒绝；Prompt 和 Input Tool description 明确要求询问；修正
反馈禁止编造缺失事实。即使模型连续失败，也不会创建任务或产生写操作。

### 16.2 把领域文档错误做成公共主体规则

风险：公共 Runtime 看到 `requires_subject=True` 后，就假设每个主体都必须在某个记忆模块中
存在文档。这会阻止“为尚未建档主体收集资料”等合法 Workflow，也会让公共层硬编码领域知识。

防护：公共层只做 ID 解析与一致性检查。只有保险方案 TargetPolicy 调用
`CustomerProfileService`；其它服务自行声明自己的业务前置条件。

### 16.3 旧焦点干扰新任务

风险：当前焦点是 00003，用户要为另一位客户启动方案但尚未给出编码。

防护：选定 Capability 前的 Service Input 使用 `invocation_id=None`；收到强类型
`customer_id` 后再由 TargetPolicy 按主体选实例，焦点不授予路由权。

### 16.4 TargetPolicy 检查后档案发生并发变化

风险：档案在 TargetPolicy 验证后、Workflow Task 创建前被删除或替换。

防护：`InsuranceService.start_plan_recommendation()` 在创建 Task 前再次只读核对；失败时不创建
Workflow Task，也不自动换客户。

### 16.5 删除晚绑定影响其它领域

风险：未来或未发现的代码仍依赖 `bind_subject_id`。

防护：实施时全仓搜索所有引用；当前静态搜索显示，产品代码中只有保险方案
load-profile Handler 使用该字段，`coverage_review` 之外没有其它领域调用。若发现新的真实
入口，应暂停该步骤并把具体位置写入本文档，再与用户沟通，不能偷偷保留双轨协议。

### 16.6 版本升级使旧任务无法恢复

这是本次断代策略的预期结果，不是待修复缺陷。旧任务无需迁移，新任务只使用新版本定义。

## 17. 明确不在本次范围内的内容

- 不把“更新保费预算”改造成随时任务。
- 不改变保险方案定价 Convergence 结构。
- 不修改客户档案 Draft/Confirmation 协议。
- 不修改 `insurance_coverage_review` 退役模块。
- 不修改 Lead Agent 固定图或 DeerFlow Tool 调度。
- 不增加技术重试、业务 Loop 或 ReAct 模块。
- 不处理历史数据库记录的物理删除。
- 不为旧运行任务做恢复工具。

## 18. 给后续开发者的交接顺序

如果工作在编码中途被打断，请按以下顺序接手：

1. 阅读本文档“当前状态速览”和第 12 章，找到第一个未完成步骤。
2. 运行 `git status --short`，不要覆盖用户或其它开发者的现有修改。
3. 阅读 `TOOL_CALL_RELIABILITY_GUIDE.md` 全文。
4. 先完成公共 Workflow 创建期不变量，再改 Service Runtime，最后改保险方案；不要反过来。
5. 每完成一层，立刻更新本文档：
   - 实际修改文件；
   - 关键类和方法；
   - 与原计划的差异及原因；
   - 还剩什么；
   - 是否发现需要用户确认的新选择。
6. 不通过恢复旧 `bind_subject_id` 让代码“先跑起来”。
7. 不修改 DeerFlow、LangChain、LangGraph。
8. 不添加或修改测试，不运行测试。

## 19. 本轮交付结论

本轮已经按用户审核通过的方案完成代码和文档实施：主体型保险方案在 Service 层先收集并
校验客户编码，再由领域 TargetPolicy 检查正式客户档案，最后创建从 Invocation、Run 到
Workflow Task 全程主体一致的任务树；Workflow 不再承担客户编码补齐或主体后绑定。

本轮没有修改测试代码、数据库 DDL、DeerFlow、LangChain 或 LangGraph，也没有增加旧版本
兼容。Ruff 检查、Ruff 格式检查和 `git diff --check` 已通过。按用户明确限制没有运行测试，
因此后续如需验证 DeepSeek 首轮 Tool 选择、真实数据库读取和并发竞态，应另开有测试授权的
任务，并以第 15 章场景为准，不要在本方案里恢复晚绑定入口。
