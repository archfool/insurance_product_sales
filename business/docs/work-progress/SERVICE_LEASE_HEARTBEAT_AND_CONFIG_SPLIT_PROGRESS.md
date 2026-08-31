# Service Request Receipt 与 Invocation 租约续租改造：工作进度与交接

> 创建日期：2026-08-27
> 最后更新：2026-08-28
> 当前状态：步骤 1～7 已完成；本项工作没有剩余必做步骤
> 实施方式：断代升级，不保留旧配置名兼容层，不迁移旧业务数据库
> 测试边界：按开发者要求，不新增或修改测试代码，也不运行测试

## 1. 这项工作的目的

`VerticalServiceRuntime` 当前有两种用途不同的租约：

1. `ServiceRequestReceipt` 租约：保证同一个 Lead 轮次的服务请求在同一时间只由一个服务请求
   处理过程负责，避免重复进入 `ServiceAgent`、Capability Handler 或 Workflow。
2. `ServiceInvocation` 租约：保证同一个 `ServiceInvocation` 的串行 Capability 在同一时间只
   由一个执行过程修改，避免两个请求同时推进同一份服务状态。

当前实现存在两个问题：

- 两种租约共用 `VerticalServiceRuntime.invocation_lease_seconds`。这会把“请求防重记录应保留
  多久”和“一个实例的串行执行权应保留多久”混成一个决定，后续无法分别调节。
- 两种租约都只在取得执行权时写一次 `lease_expires_at`，执行过程中没有定期续租。当前
  Capability 可以显式运行 300 秒，而共用租约默认只有 180 秒。一次合法的慢执行可能尚未
  完成，租约却已经过期，另一个执行过程随后可能误以为原执行者已经退出。

本次改造的目标是：拆分两个租约时长配置，并在对应执行仍然存活、仍然持有原 token 时定期
续租。进程退出、协程取消、Repository 无法确认续租或 token 已经变化时，心跳停止，租约在
到期后自然释放给恢复流程，不能由旧执行者重新取得或覆盖新执行者的状态。

## 2. 明确不做的事项

- 不修改 DeerFlow、LangChain、LangGraph。
- 不修改 Nginx、前端或 `business/` 以外的运行时。
- 不新增或修改测试代码，不运行测试。
- 不建立旧 `VerticalServiceRuntime` 构造参数的兼容别名。
- 不改数据库表结构；现有表已经保存两种租约各自所需的 token 和到期时间。本次只修改
  Repository 方法和运行时行为。
- 不把续租失败当成可自动重放业务操作的普通网络错误。

## 3. 改造前的代码实际情况（用于解释问题）

### 3.1 配置入口

文件：`business/src/business_platform/services/orchestration.py`

改造前，`VerticalServiceRuntime.__init__()` 只有：

```python
invocation_lease_seconds: float = 180.0
```

该值保存为 `self._lease_seconds`，随后同时用于：

- 新建或接管 `ServiceRequestReceipt` 时计算 `lease_expires_at`；
- `ServiceRepository.acquire_invocation_lease()` 时计算
  `ServiceInvocation.execution_lease_expires_at`。

### 3.2 Request Receipt 改造前的生命周期

`VerticalServiceRuntime.handle()` 先按 `owner_id + scope_id + service_id + lead_turn_key` 原子创建
或取得 `ServiceRequestReceipt`。取得 claim 后调用 `_handle_once()`，最后调用
`_finalize_receipt_safely()` 保存稳定 Response。

改造前没有 `renew_request_receipt_lease()`。如果 `_handle_once()` 超过租约时长，另一个相同请求
会看到过期 Receipt，并进入现有的接管和 Attempt 对账逻辑。

### 3.3 Invocation 改造前的生命周期

`VerticalServiceRuntime._invoke_capability()` 对 `SERIALIZED` Capability 调用
`acquire_invocation_lease()`，然后复核 TargetPolicy、解析 Run、调用 Handler/Workflow、提交服务
状态，最后在 `finally` 中调用 `release_invocation_lease()`。

改造前没有 `renew_invocation_lease()`。因此 Handler 或 Workflow 调用超过初始租约时长时，
Invocation 租约会在原执行仍然运行时过期。

### 3.4 Repository 改造前的边界

`ServiceRepository`、`InMemoryServiceRepository` 和 `SqlServiceRepository` 改造前只实现：

- Invocation 租约的取得和释放；
- Request Receipt 的原子 claim、普通 CAS 保存和读取。

本次需要给三者补充两种明确的续租操作。续租必须同时核对 token、当前状态和未过期条件；
晚到心跳不能把已经过期或已经换人的租约重新激活。

## 4. 推荐实现方案

### 4.1 拆分配置

建议把 `VerticalServiceRuntime.__init__()` 改为两个独立参数：

```python
request_receipt_lease_seconds: float = 180.0
invocation_lease_seconds: float = 180.0
```

两个默认值先都保留 180 秒，只解除错误的共用关系，不趁本次改造改变现有业务等待长度。
内部使用含义明确的 `_request_receipt_lease_seconds` 和 `_invocation_lease_seconds`，删除模糊的
`_lease_seconds`。

### 4.2 续租周期

建议不再增加两个额外配置项，而是让每种租约按自己的时长计算续租周期：

```text
续租周期 = 租约时长 / 3
```

默认 180 秒租约会每 60 秒续租一次。这样一次续租失败后，正常情况下仍剩约 120 秒可用于
停止当前执行和进入保守对账；同时不会把四个相互约束的秒数都暴露给启动装配代码。

### 4.3 Repository 续租方法

建议增加：

- `renew_request_receipt_lease(...)`
- `renew_invocation_lease(...)`

两者只允许当前 token 续租，并且必须满足：

- 记录仍处于可续租状态；
- 当前租约尚未过期；
- 新到期时间晚于本次心跳时间；
- token 与当前持有者完全一致。

任一条件不满足都返回“没有续租成功”，旧执行者必须停止把后续结果当成自己的有效结果。

续租属于高频、短期的执行归属更新，不改变业务状态。建议只更新物化租约列，不增加
`ServiceInvocation.revision` 或 `ServiceRequestReceipt.revision`，也不刷新业务 `updated_at`。
否则心跳会持续制造 CAS 冲突，并把“最近心跳”错误地当成“最近业务变更”。SQL 读取时本来就
用物化租约列覆盖 JSON 快照中的租约字段；普通 `save_invocation()` 也需要改为不覆盖当前租约
列，保证业务状态保存和心跳可以安全并行。

### 4.4 Request Receipt 心跳

`handle()` 成功 claim 或接管 Receipt 后启动后台心跳，直到 `_handle_once()` 结束或失败。心跳
停止并等待正在进行的续租结束后，再执行 Receipt finalize，避免续租和终态提交交错。

若续租失败：

- 立即停止等待正常成功结果；
- 取消当前 `_handle_once()` 协程；
- 读取已经保存的 `ServiceCapabilityAttempt`；
- 已有执行痕迹时返回现有 `INCOMPLETE` 语义，不自动重放；
- 没有执行痕迹时返回稳定错误；
- 写完整中文诊断日志，包含 Receipt 身份、claim token、配置时长和原始异常。

### 4.5 Invocation 心跳

取得 `ServiceInvocation` 租约后启动后台心跳，在 TargetPolicy 二次复核、Run 解析、Handler、
结果复核和服务状态提交期间保持运行；`finally` 中先停止心跳，再释放租约。

长时间主要发生在 Handler/Workflow 调用，因此调用执行器时必须同时等待“执行完成”和“失去
租约”两个事件。若先失去租约，取消当前执行协程，并走现有“Handler 开始后结果不确定”的
保守处理，不能继续提交成功结果。若失租发生在 Handler 前，则按执行前拒绝处理。

同步 Handler 即使被取消，其线程也可能继续运行，这是 Python 线程无法安全强制终止的既有
限制；因此同步 Handler 的外部写入仍必须使用自身幂等和超时边界。本次不修改这一既有规则。

### 4.6 日志与稳定原因码

建议增加至少两条日志事件：

- `service_request_receipt_lease_renewal_failed`
- `service_invocation_lease_renewal_failed`

并使用稳定原因码区分：

- `request_receipt_lease_lost`
- `invocation_lease_lost`

日志保留完整可信身份和异常现场，但不能把续租失败伪装成模型参数错误，也不能进入
`ServiceAgent` 的参数修正预算。

## 5. 工作步骤与当前进度

| 步骤 | 内容 | 状态 | 完成记录 |
| --- | --- | --- | --- |
| 1 | 阅读业务可靠性规范；检查 `git status`、现有 diff、Runtime、Model、内存/SQL Repository 和装配入口 | 已完成 | 2026-08-27：确认两种租约共用 `_lease_seconds`，两者都没有续租；确认工作区已有大量保险方案 v12 改动，后续必须避开测试文件和无关改动 |
| 2 | 与开发者确认两个默认租约时长、续租周期和失租后的保守处理 | 已完成 | 2026-08-27：开发者确认全部按第 4 节推荐方案处理 |
| 3 | 扩展 `ServiceRepository`，实现内存与 SQL 两种租约的原子续租，并隔离心跳字段与业务 revision | 已完成 | 2026-08-27：两个实现均已加入 token、状态、未过期和只延长不缩短的原子条件；心跳不增加 revision/updated_at；普通 Invocation 保存不覆盖租约物化列；Receipt takeover 与 finalize 增加物化租约和 claim token 围栏 |
| 4 | 修改 `VerticalServiceRuntime`：拆分配置、增加两种后台心跳、失租围栏、停止与释放顺序 | 已完成 | 2026-08-27：已拆成两个默认 180 秒配置并实现共用 `_ServiceLeaseHeartbeat`；Request Receipt 已接入。2026-08-28：Invocation 已覆盖取得租约后到终态提交前的完整串行执行区间；慢 Handler/Workflow 同时等待失租信号；成功提交前执行最后一次原子续租；失租使用稳定原因码并走现有保守对账；finally 先停心跳再释放 token |
| 5 | 同步当前架构说明、业务 README、代码注释和本交接文档 | 已完成 | 2026-08-28：已更新业务 README、入门架构说明、可靠性指南 2.9、根开发规则、保险方案当前说明/核对表和 v12 交接；历史步骤仍保留当时“未修改租约”的事实，并链接到本独立专项 |
| 6 | 只做静态核对 | 已完成 | 2026-08-28：语法编译、Ruff 格式、F/I 定向 lint、构造器/Repository 引用搜索和全工作区 `git diff --check` 均通过；默认全量 Ruff 只剩 7 个本专项开始前已有的规则告警，详见第 11 节；没有运行任何测试或业务流程 |
| 7 | 完成最终交接 | 已完成 | 2026-08-28：已复核最终 `git status`、全工作区差异、任务文件清单和未完成标记；确认旧保险方案 v12 改动及原有测试文件差异均被保留，本专项没有剩余必做步骤 |

## 6. 当前工作区保护说明

开始本项工作时，工作区已经包含保险方案推荐 v12、工作流蓝图、超时默认值和相关文档的大量
未提交改动。它们属于当前连续开发成果，不能重置或覆盖。本项工作只应修改 Service Runtime、
Repository、必要的当前说明文档，以及本交接文档。

`business/tests/test_plan_recommendation_workflow.py` 当前已经处于修改状态，但按开发者要求，
本项工作不得打开后顺手修改，也不得运行它。

## 7. 如果任务此刻中断，下一位开发者从哪里继续

1. 本专项步骤 1～7 已全部完成，没有需要接着编码的必做步骤，不要重复改写 Repository、
   Runtime 或已经同步的说明文档。
2. 如需评审，先阅读本文件和完整的
   `business/docs/development-standards/TOOL_CALL_RELIABILITY_GUIDE.md`，再按第 12 节文件清单查看
   本专项改动。
3. 工作区还包含保险方案 v12、工作流蓝图和超时专项的大量连续开发成果；不要重置、覆盖或
   把它们误算成本专项新增内容。
4. 只有开发者以后明确授权，才执行测试或动态业务验证；不要碰 DeerFlow、LangChain、
   LangGraph。

## 8. 2026-08-28 中断恢复检查

- 已重新检查 `git status`、本项四个文件的 diff、交接步骤和全仓新配置/续租方法引用。
- 上次所有命令均已正常返回，没有可续接的构建或静态检查会话。沙箱不允许读取系统级
  `ps`，但当前工具没有返回任何仍在运行的 session ID，因此不存在需要等待的命令。
- 当时没有重复 Repository 和 Request Receipt 已完成部分，而是从
  `_invoke_capability()` 的 Invocation 心跳继续；该恢复点随后已经完成，不是当前待办。

## 9. 步骤 3～4 的实际实现结果

### 9.1 两个配置已经真正分开

`VerticalServiceRuntime` 当前分别接收：

```python
request_receipt_lease_seconds: float = 180.0
invocation_lease_seconds: float = 180.0
```

原来的 `invocation_lease_seconds` 只再控制 Invocation；Request Receipt 使用新配置。两者的
默认续租周期均由自己的时长除以三得到，默认都是 60 秒。

### 9.2 两种 Repository 都实现了同一续租合同

`ServiceRepository`、`InMemoryServiceRepository` 和 `SqlServiceRepository` 已同步增加：

- `renew_request_receipt_lease()`；
- `renew_invocation_lease()`。

续租会核对 owner、范围、记录 ID、当前 token、状态和未过期条件。现有租约若已经比请求的
新到期时间更长，方法保持原值并返回成功，不会因为系统时钟轻微回拨而缩短租约。SQL 使用
物化列原子判断，内存实现使用同一把 `asyncio.Lock`。

心跳不增加 revision、不刷新业务 `updated_at`。普通 `save_invocation()` 不能再修改租约字段，
避免一个较旧的业务快照覆盖刚完成的续租。Receipt takeover 在 SQL UPDATE 中直接检查物化
到期时间；Receipt finalize 直接检查当前 `claim_token`，因此心跳不增加 revision 也不会让旧
执行者越过围栏提交晚到结果。

### 9.3 Runtime 使用同一个心跳控制器

`_ServiceLeaseHeartbeat` 统一负责：

- 等待各自的 60 秒周期；
- 调用一次原子续租；
- token、状态、租约或 Repository 任一条件无法确认时立即记录完整错误并设置失租信号；
- 同时等待慢业务操作和失租信号，失租优先，晚到结果丢弃；
- 成功或明确失败落终态前停止后台循环，并主动做最后一次原子续租，确保紧接着的短事务仍有
  一个完整租约窗口；
- finally 中等待在途心跳结束，再释放 Invocation token。

Request Receipt 失租使用 `request_receipt_lease_lost`；Invocation 失租使用
`invocation_lease_lost`。两者都不进入模型参数修正，也不自动重新执行 Handler 或 Workflow。

### 9.4 中断恢复时发现并补齐的方法签名

2026-08-28 恢复任务后逐段核对了抽象协议、Runtime 调用和两个 Repository 实现。发现
`InMemoryServiceRepository.renew_request_receipt_lease()` 的方法体已经按 Receipt 唯一范围
使用 `scope_id`、`service_id` 和 `lead_turn_key`，但中断前的方法签名漏写了这三个参数。
现已补齐，内存实现与 `ServiceRepository`、`SqlServiceRepository` 及 Runtime 调用保持一致。
该问题是在静态核对开始前发现的，因此没有重复改写已完成的续租方案。

## 10. 步骤 5 的实际文档同步结果

- `business/README.md` 和业务平台入门架构说明已经解释两种租约分别保护什么、两个默认值、
  默认心跳周期和失租后的保守处理。
- `TOOL_CALL_RELIABILITY_GUIDE.md` 已更新为 2.9，把独立配置、原子续租、revision 隔离、
  Receipt 接管/终态围栏、Invocation 晚到结果处理和禁止自动重放写成长期开发规则，并补充
  开发前与代码评审核对项。
- 根 `AGENTS.md` 已同步最短必要规则，避免以后新增 Service Capability 时重新把两种租约
  合并或用普通业务快照覆盖心跳字段。
- 保险方案 README、设计—代码核对表和 v12 工作交接已经移除“Service 租约尚未处理”的
  当前表述。v12 原步骤中“当时没有修改租约”的历史记录继续保留，并明确后续由本独立专项
  完成；没有改动任何工作流蓝图业务节点。

## 11. 步骤 6 的静态核对结果

本步骤只核对源代码和文档，没有启动任何业务执行：

- `python -m py_compile`：三个 Service Runtime/Repository Python 文件通过；
- `ruff format` 与 `ruff format --check`：三个文件格式一致；
- `ruff check --select F,I`：通过，说明没有未定义名称和 import 排序问题；
- 构造器与引用搜索：`VerticalServiceRuntime` 只有两个独立的 180 秒租约参数；旧的
  `self._lease_seconds` 只存在于通用 `_ServiceLeaseHeartbeat` 内部，已经不再被 Runtime 用来
  同时控制两类租约；
- Repository 覆盖搜索：抽象协议、内存实现和 SQL 实现都各有两种续租方法；
- 当前说明搜索：没有剩余“Service 租约尚未处理”“仍使用既有租约”等过时结论；
- 全工作区 `git diff --check`：通过。

默认全量 Ruff 仍报告 7 项既有规则告警：`orchestration.py` 中 6 处原有的边界级
`except Exception`（`BLE001`），以及 1 处原有的稳定键字符串拼接（`FLY002`）。差异核对确认
本专项没有新增这 7 处；新心跳确实需要把任意 Repository 异常转成失租信号的一处捕获已经
加上原因明确的 `noqa`。本次不顺手改写无关的既有异常边界或稳定键算法。

明确没有执行：pytest、测试收集、真实 Workflow、LLM、数据库读写、网络请求或业务验收；
也没有新增或修改测试代码。

## 12. 最终交接

### 12.1 已完成的代码

- `business/src/business_platform/services/orchestration.py`
  - 两个独立的 180 秒租约配置；
  - 共用但按租约类型隔离的 `_ServiceLeaseHeartbeat`；
  - Request Receipt 从 claim 到最终 Response 前的续租与失租处理；
  - Invocation 从取得串行执行权到终态提交前的续租、慢执行竞争和保守对账；
  - 最终提交前主动续租确认，以及停止心跳后再释放 token 的顺序。
- `business/src/business_platform/services/repository.py`
  - 公共续租合同和内存实现；
  - 心跳字段与普通业务 revision 隔离；
  - Receipt 接管与最终提交的 token/到期时间围栏。
- `business/src/business_platform/services/persistence.py`
  - SQL 原子续租；
  - 普通 Invocation 保存不覆盖物化租约列；
  - Receipt 并发接管和最终提交的 SQL 条件围栏。

### 12.2 已同步的当前说明

- 根 `AGENTS.md`、`business/README.md`、业务平台入门架构说明；
- 开发规范索引和 2.9 版 `TOOL_CALL_RELIABILITY_GUIDE.md`；
- 保险方案 v12 工作交接、方案目录 README、设计—代码核对表；
- 本文件。

这些文档只同步 Service Runtime 的公共租约行为，没有修改三份保险方案工作流蓝图的节点、
输入输出或业务规则。

### 12.3 工作区边界和剩余事项

- 本专项没有数据库表结构变化，不需要迁移，也没有旧配置兼容层；
- 没有修改 DeerFlow、LangChain、LangGraph；
- `business/tests/test_plan_recommendation_workflow.py` 在本专项开始前已经有未提交差异，本专项
  没有打开后修改它；
- 工作区中的保险方案 v12、蓝图、超时默认值等其它未提交改动均原样保留；
- 本专项没有剩余必做步骤。动态测试与真实运行验证按开发者要求不在本次范围内。
