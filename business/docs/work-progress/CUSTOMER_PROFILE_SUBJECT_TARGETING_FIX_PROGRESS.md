# 客户档案跨主体实例串联修复进度与交接

## 1. 文档用途

本文记录客户档案服务把客户 `00001` 的创建草稿错误挂到客户 `00003` 的
`ServiceInvocation` 上的故障、最终设计、实施步骤、完成情况和接手方法。

这不是普通的客户档案字段校验错误。它涉及 `ServiceAgent` 模型可见目标字段、
`TargetPolicy`、`ServiceInvocation.subject_id`、服务级 Confirmation、Continuation、租约和
Handler 执行边界。如果只修改 `_ensure_invocation_customer()` 的异常文字，仍会在用户确认后
才发现目标错误，也仍会消费错误的 Confirmation。

本文面向第一次接触服务框架的开发者。即使当前工作突然中断，接手者也应当能够根据本文完成
剩余步骤，而不需要重新从原始日志猜测故障原因。

## 2. 用户要求和修改边界

本次按用户已经确认的方案实施：

1. 业务主体由已经通过 Pydantic 校验的 Capability 输入确定，不由模型额外填写；
2. 客户档案全部 Capability 使用 `TargetPolicy`，模型不再选择实例、Run、Confirmation ID
   或是否新建实例；
3. 新实例在创建时立即绑定客户 ID；
4. 服务级 Confirmation 通过可信 Continuation 由 Runtime 自动绑定；
5. 在创建 Confirmation、取得租约以及 Handler 前复核业务主体一致性；
6. 客户档案一次写操作完成后按业务语义结束对应实例；
7. Handler 内 `_ensure_invocation_customer()` 继续保留，作为最后一道内部断言。

允许修改：

- `business/src/business_platform/services/` 中通用 Capability 目标、装配和 Runtime；
- `business/src/business_platform/verticals/insurance/customer_profile_service.py`；
- 客户档案领域说明、Tool 调用可靠性规范和本交接文档。

明确不修改：

- DeerFlow、LangChain、LangGraph；
- 数据库表结构和 migration；
- 任何测试文件；
- 保险方案、教学指导等其它垂直服务的业务行为。

用户要求本轮不运行测试，因此最终只做代码搜索、差异和空白符等只读复核，不运行单元测试、
集成测试、真实模型测试、服务或 Python 执行式校验。

## 3. 已确认的故障证据

附件日志中的同一次执行同时出现：

| 对象 | 实际值 |
| --- | --- |
| `capability_input.profile.customer_id` | `00001` |
| `ServiceInvocation.id` | `5968642d-9b06-4f2f-a634-bf1996ea08e6` |
| `ServiceInvocation.subject_id` | `00003` |
| `ServiceCapabilityRun.subject_id` | `00003` |
| `confirmation_interaction_id` | `87df1fcc-59c7-4150-8272-5daa59c0d1a6` |
| `Attempt.execution_started` | `true` |
| Handler 异常 | `selected customer does not match the current customer profile invocation` |

`ServiceRequest.subject_id` 为 `None`，因为 Lead Tool 只传用户原话，这个设计是正确的。错误在于
Runtime 没有从已经校验的 `CreateCustomerProfileInput.profile.customer_id` 取得业务主体，
而客户档案 Capability 又没有 `TargetPolicy`，导致模型把当前焦点中的 `00003` 实例与
`00001` 业务输入组合在一起。

现有 `_ensure_invocation_customer()` 成功阻止了正式档案写错客户，但它位于 Handler 内部。
系统在到达该检查前已经：

1. 在 `00003` 实例下创建并解决了展示 `00001` 草稿的 Confirmation；
2. 创建了主体为 `00003`、输入为 `00001` 的 Capability Run；
3. 消费了 Confirmation；
4. 将 Attempt 标为 `execution_started=true` 和 `side_effect_state=started`。

因此该检查位置太晚，必须把同一约束前移到目标解析和执行屏障。

## 4. 最终设计

### 4.1 `subject_resolver` 是主体的唯一领域提取入口

在 `ServiceCapabilityBinding` 增加一个确定性的 `subject_resolver`。它只接收已经通过当前
`input_model` 校验和规范化的业务输入，返回 `str | None`：

- `None` 表示该 Capability 没有可绑定的单一主体；
- 非空字符串表示本次执行唯一的业务主体；
- resolver 为空串、抛异常或给出与其它可信身份矛盾的结果，必须在 Handler 前失败关闭。

客户档案六项 Capability 的主体来源为：

| Capability | 主体来源 |
| --- | --- |
| create | `profile.customer_id` |
| read | `customer_id` |
| update | `customer_id`，输入 Model 已保证等于 `profile.customer_id` |
| delete | `customer_id` |
| accept Candidate | `customer_id` |
| reject Candidate | `customer_id` |

`subject_resolver` 不读取用户自由文本，也不修改业务输入。它和 `TargetPolicy` 配合：resolver
负责“本次业务是谁”，policy 负责“应该使用或创建哪个实例”。

### 4.2 `ServiceCapabilityTarget` 可以携带 Runtime 受控主体

为 `ServiceCapabilityTarget` 增加 `subject_id`。该字段只存在于 Runtime 内部目标决定，不进入
模型 Tool Schema。`TargetPolicy` 选择新实例时返回：

```text
ServiceCapabilityTarget(start_new_invocation=True, subject_id="00001")
```

选择既有实例时同时返回该实例真实 `subject_id`。Runtime 在创建或复用实例前复核该值与
`subject_resolver` 的结果一致。

### 4.3 客户档案统一 `TargetPolicy`

客户档案六项 Capability 全部设置：

```text
model_selects_target=False
target_policy=customer-profile-subject-target-v1
```

模型可见 Tool 参数根只剩 `capability_input` 与 `selection_reason`。`invocation_id`、`run_id`、
`confirmation_interaction_id`、`start_new_invocation` 全部由 Runtime 控制。

目标策略的确定规则：

1. 从强类型 Capability 输入取得 `customer_id`；
2. 若存在服务级 Continuation，必须核对它指向的实例仍存在、属于当前 owner/scope/service，
   且实例主体就是该 `customer_id`；
3. 没有 Continuation 时，只考虑相同 `customer_id` 的非终态实例；
4. 当前焦点恰好属于相同主体时优先使用；
5. 只有一个同主体实例时使用该实例；
6. 多个同主体实例且没有唯一可信线索时返回 Selection；
7. 没有同主体实例时，新建一个立即绑定该客户的实例；
8. 绝不因当前焦点属于其它客户而复用它。

### 4.4 Confirmation 由可信 Continuation 自动绑定

当 Capability 配置 `requires_confirmation=True` 且模型不选择目标时：

- 第一次调用没有已批准 Confirmation，Runtime 在已解析且已绑定主体的实例下创建
  Confirmation；
- 下一轮 Adapter 从紧邻上一用户轮次的可信 Artifact 恢复
  `ServiceInteractionContinuation`；
- Runtime 使用 Continuation 中的 `service_interaction_id` 和 `service_invocation_id` 自动定位
  Confirmation；
- 模型不再复制 `confirmation_interaction_id`；
- Runtime 仍核对 owner、scope、service/version、Invocation、Capability、完整 arguments、
  `approved=true`、尚未消费和主体一致性。

因此需要删除“`model_selects_target=False` 不能与 `requires_confirmation=True` 同时使用”的
旧装配限制。删除的是不完整架构限制，不是旧版本兼容分支。

### 4.5 三道主体一致性屏障

Runtime 至少在下面三个时点比较：

```text
resolved_subject_id
== ServiceCapabilityTarget.subject_id
== ServiceInvocation.subject_id
== ServiceCapabilityRun.subject_id
== Confirmation 所属 Invocation.subject_id
```

1. **目标解析后、Confirmation 前**：禁止在错误实例下展示草稿；
2. **取得租约并重新执行 TargetPolicy 后**：防止并发期间实例或焦点变化；
3. **Handler 前**：在 Attempt 标为 `execution_started=true` 之前做最终断言。

可预见的身份冲突返回 `execution_started=false` 和稳定原因码
`capability_subject_invocation_mismatch`；`phase` 记录实际拦截位置，例如
`target_resolution`、`lease_acquisition` 或 `run_resolution`，不能再被归类成 Handler 已
开始后的未知结果。

### 4.6 实例生命周期

客户档案是可重复调用的服务，但“可重复”应表现为多个相互隔离的 Invocation，而不是一个
Invocation 在不同客户间切换：

```text
Invocation A -> 00003 -> completed
Invocation B -> 00001 -> waiting / completed
Invocation C -> 00004 -> active
```

create、delete、accept Candidate、reject Candidate 成功后结束当前实例；update 形成 Candidate
时保持实例活动，等 accept/reject 后结束；纯 read 继续由现有 `service_finish` 语义收尾。

## 5. 实施步骤和状态

| 步骤 | 内容 | 状态 | 完成记录 |
| --- | --- | --- | --- |
| 1 | 创建本文，冻结故障证据、边界和最终设计 | 已完成 | 2026-08-13 已创建 |
| 2 | 扩展通用目标合同和 `subject_resolver` 装配接口 | 已完成 | 2026-08-13：增加受控 `subject_id`、解析器声明/绑定/上下文、稳定错误码；允许没有 Run 的 Handler 实例作为选择候选；删除 `model_selects_target=False` 与 Confirmation 的旧互斥限制 |
| 3 | 修改 Runtime：主体屏障、受控新实例主体和 Confirmation 自动绑定 | 已完成 | 2026-08-13：在完整业务输入校验后解析主体；目标策略前后复核；按解析主体创建/查询实例；在 Confirmation、租约、Run、消费确认和 Handler 前建立主体屏障；从本轮可信 `reply_to_continuation` 自动定位 Confirmation；增加完整拒绝日志 |
| 4 | 为客户档案六项 Capability 实现并绑定统一 `TargetPolicy` | 已完成 | 2026-08-13：六项输入统一解析 `customer_id`；忽略异主体旧焦点；同主体唯一实例自动复用、无实例新建、多实例转 Selection；可信 Continuation 精确绑定；六项 Tool 全部隐藏模型目标字段；服务/Capability/Prompt 断代升级到 V7 |
| 5 | 调整客户档案实例生命周期和 Handler 最后断言诊断 | 已完成 | 2026-08-13：create/delete/accept/reject 成功后结束实例；update 形成 Candidate 时保留实例，直接写入时结束；Handler 最后断言同时打印客户、实例和 Run 身份；read 保持原有显式 finish 语义 |
| 6 | 同步 Tool 调用可靠性规范与客户档案领域说明 | 已完成 | 2026-08-13：开发规范新增“强类型输入解析主体、焦点不得授权、Confirmation 自动定位和多层主体屏障”；保险领域 README 补充客户档案 V7 目标选择与实例生命周期 |
| 7 | 只读复核差异、修改范围和本文状态，不运行测试 | 已完成 | 2026-08-13：核对全部调用点、公开导出、V7 名称、六项 Definition/Binding、主体错误码和空白符；`git diff --check` 通过；未运行任何测试、服务、模型或 Python 执行式校验 |
| 8 | 修复首次创建时 Catalog 过早过滤主体型 Capability 的回归 | 已完成 | 2026-08-13：Catalog 把“已有预绑定主体”和“已装配 `subject_resolver`”都视为可继续绑定 Tool；Runtime 仍负责解析后非空与一致性校验；全部能力被过滤时新增单行 JSON 诊断日志；未修改或运行测试 |

## 6. 中断后的接手顺序

1. 先看第 5 节状态，不能假设未标为“已完成”的代码已经闭环；
2. 阅读 `services/models.py` 的 `ServiceCapabilityTarget` 与
   `ServiceCapabilityDefinition.model_selects_target`；
3. 阅读 `services/catalog.py` 的 `ServiceCapabilityBinding` 和
   `bind_service_capability()`；
4. 阅读 `services/orchestration.py` 的 `_apply_capability_target_policy()`、
   `_resolve_target_invocation()`、`_resolve_capability_confirmation()` 与 Handler 前执行边界；
5. 阅读 `customer_profile_service.py` 的六项 Capability、
   `_ensure_invocation_customer()` 和最终 `service_registration()`；
6. 每完成一个步骤立即更新第 5 节和本文末尾交接结论；
7. 遵守用户要求，不运行测试。

## 7. 风险和注意事项

- 不能把 `customer_id` 再复制进模型可见的公共 `subject_id`，否则只是换了字段名继续让模型
  维护两份身份；
- `TargetPolicy` 只能选择目标，不能改写 `capability_input`；
- 自动绑定 Confirmation 不能跳过完整 `context_data` 和一次性消费校验；
- 普通新请求不能跨历史轮次寻找旧 Confirmation；定位线索只能来自本轮
  `reply_to_continuation`；
- `ServiceInvocation.subject_id` 一旦非空不得切换到另一个客户；
- 不要为了让客户档案支持 `model_selects_target=False + requires_confirmation` 而改变保险方案
  或教学服务现有 Workflow Interaction 行为；
- 当前工作树已有大量用户和前序任务修改，必须只改目标文件，不能覆盖或回滚无关内容。

## 8. 当前交接结论

步骤 1～8 已完成。客户档案 V7 已启用公共 Runtime 主体保护：例如焦点仍是 00003，而本次
create 草稿的 `profile.customer_id` 是 00001 时，策略会忽略 00003，选择或创建绑定 00001
的实例；只有同一 00001 的可信 Confirmation Continuation 才能复用确认。写操作成功后的
实例生命周期也已收口，减少旧活动实例长期占据焦点。

首次实施后真实对话发现一项阶段顺序回归：Lead Adapter 按设计不预填
`ServiceRequest.subject_id`，而 Catalog 曾在 ServiceAgent 生成业务参数之前要求
`requires_subject` Capability 必须已有主体，导致六项客户档案 Tool 全部被隐藏，后续
`subject_resolver` 永远没有运行机会。现在 Catalog 只在“既无预绑定主体、也无
`subject_resolver`”时过滤；配置了解析器的 Tool 会先展示，Runtime 再从通过校验的
`capability_input` 中解析客户 ID 并执行原有多道屏障。该修改没有放松执行前主体要求。

开发规范和保险领域说明已经同步。本轮实现已闭环，没有遗留编码步骤。按用户要求没有运行
测试；以后允许验证时，应重点复现
“先完成 00003，再创建并接受 00001”以及“同一主体存在多个活动实例时转 Selection”两条
场景，并增加“没有任何旧实例时直接创建 00001”的首次创建场景。

## 9. 首次创建回归的故障链路和诊断日志

故障对话返回“当前服务没有可执行的操作”。这不是模型没有生成正确客户档案，也不是数据库
或权限拒绝，而是 Tool 绑定前的 Catalog 过滤造成的：

```text
Lead Adapter 只传用户原话，ServiceRequest.subject_id=None
  -> 新会话没有 ServiceInvocation
  -> 六项 Capability 均 requires_subject=True
  -> Catalog 在模型填参前把六项 Tool 全部过滤
  -> ServiceAgent 无 Tool 可调用，直接创建系统 InputRequest
  -> subject_resolver 无法读取尚未生成的 profile.customer_id
```

修复后的阶段划分为：

```text
Catalog 阶段：已有主体 OR 已装配 subject_resolver -> 可以展示 Tool
  -> ServiceAgent 生成并提交强类型 capability_input
  -> Runtime 调用 subject_resolver
  -> 非空、请求主体一致性、TargetPolicy、实例、租约、Run、Confirmation 多道复核
  -> Handler
```

`ServiceCatalog.available_capabilities()` 还会在一次筛选结果为空时记录
`service_capabilities_all_filtered`。日志正文是一个完整 JSON，包含请求、目标实例、最近 Run
和每项 Capability 的 `reason_code`。这类“正常分支上的错误结果”不会产生 Python traceback，
因此必须用显式诊断事件还原为什么一个 Tool 都没有交给 ServiceAgent。

## 10. 最终修改清单

- `services/models.py`：增加受控目标主体、稳定主体冲突原因码和可无 Run 的 Handler 候选；
- `services/catalog.py`、`services/__init__.py`：增加并公开 `subject_resolver` 装配合同；
- `services/orchestration.py`：解析主体、按主体创建/复用实例、自动定位 Confirmation、多阶段
  主体屏障和完整 JSON 诊断；
- `verticals/insurance/customer_profile_service.py`：客户档案 V7 的六项 resolver/policy
  装配、模型目标字段收口、实例生命周期和 Handler 最后断言；
- `TOOL_CALL_RELIABILITY_GUIDE.md`：新增主体型 Capability 的通用开发规范；
- `verticals/insurance/README.md`：记录客户档案 V7 的运行语义；
- 本文：全过程进度、证据、设计和后续验证建议。

没有修改数据库表、migration、DeerFlow、LangChain、LangGraph 或测试文件。
