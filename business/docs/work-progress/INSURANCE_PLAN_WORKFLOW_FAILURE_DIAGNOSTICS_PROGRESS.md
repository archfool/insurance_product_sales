# 保险方案 Workflow 失败详情与日志补全工作进度

## 1. 文档用途

本文记录保险方案推荐在用户接受“平衡档保额分配表”后，进入
`calculate-premiums` 节点却只向上返回 `capability_reported_failed_status` 的修复工作。

本文既是工作进度，也是中断后的交接说明。接手者应先完整阅读：

- `business/docs/development-standards/TOOL_CALL_RELIABILITY_GUIDE.md`；
- 本文；
- 本文“涉及文件”和“实施步骤”列出的代码。

本次不修改 DeerFlow、LangChain、LangGraph，不修改数据库表结构，不增加或修改测试，
也不运行测试。任务快照本来保存在 `business_workflow_tasks.payload_json` 中，因此新增的
强类型失败字段随完整快照持久化，不需要新增关系数据库列。

## 2. 问题现象

真实对话中，用户先修改医疗保障目标，再接受更新后的保额分配表。系统随后返回：

```text
capability_reported_failed_status
```

但 `debug.log` 只有正常的 LLM 请求和 Tool 选择记录，没有显示：

- 失败发生在哪个 Workflow、哪个 Task、哪个步骤；
- `calculate-premiums` 实际收到的完整、已校验 `skill_input`；
- 哪一项产品引用了错误的 `insured_member_id` 或 `allocation_line_id`；
- 当前允许使用的成员 ID 和保额分配行 ID；
- 最深层异常怎样经过 Workflow Run、Supervisor、父 Workflow 和 Service Capability 向上传递。

## 3. 已确认的根因

### 3.1 Review 回答和 Tool 协议没有错误

日志已经证明：

- `interaction_id`、`candidate_revision` 和 `decision=accept` 正确；
- ServiceAgent 选择了正确的保险方案 Primary Capability；
- WorkflowAgent 只生成一个 Tool Call；
- Tool JSON 外壳和 `PremiumCalculationDraft` 已通过输入校验。

所以故障发生在 Handler 已开始之后，不能当成模型参数修正，也不能自动再次调用 Handler。

### 3.2 当前失败信息在向上传递时丢失

当前链路大致如下：

```text
_premium_calculation_handler 抛出 ValueError
  ↓
StepExecution.error 保存字符串
  ↓
WORKFLOW_RUN TaskInstance.error 保存字符串
  ↓
Workflow Supervisor 只写“run ended as failed”
  ↓
父 SUBWORKFLOW 步骤只写“child task ended as failed”
  ↓
保险方案根 Task 只剩汇总字符串
  ↓
ServiceCapabilityExecutionResult 只有 error: str
  ↓
ServiceErrorEnvelope 重新生成通用 capability_reported_failed_status
```

因此，最深层步骤即使知道具体错误，Lead Agent 最终也看不到。

### 3.3 当前成功 Tool 日志不能还原 Handler 现场

`workflow_agent_llm_response` 主要记录 Tool 名、外层字段和选择理由。它能证明 Tool 协议
成功，却不会记录 Handler 随后失败时使用的完整 `SkillExecutionContext`。现有
`workflow_engine_step_failure` 又只保存异常正文的有限前缀，没有完整堆栈和已校验输入。

## 4. 修复目标

1. 在 Workflow 公共层新增强类型 `WorkflowFailure`，保存真正的失败来源。
2. `StepExecution` 和 `TaskInstance` 都保存该失败快照。
3. Workflow Run 失败时，把同一份失败快照传给 Supervisor；Subworkflow 失败时，再传给
   父步骤和根任务，不能重新生成只有摘要的错误。
4. 保险方案的未知成员、未知保额分配行使用稳定 `reason_code` 和字段级问题描述。
5. Handler 失败日志记录完整 `SkillExecutionContext`、完整已校验 `prepared_input`、完整
   依赖输出、异常正文和 traceback。
6. `ServiceCapabilityExecutionResult`、`WorkflowCapabilityState`、
   `ServiceErrorEnvelope` 继续携带同一份 `WorkflowFailure`。
7. DeerFlow 业务 Adapter 生成的普通 `ToolMessage.content.error` 包含失败详情，使 Lead
   Agent 能向用户说明真实错误，不再只看到 `capability_reported_failed_status`。
8. Service Runtime 和 Adapter 分别打印完整单行 JSON 错误事件，便于按 `task_id`、
   `step_id`、`reason_code` 和 `error_id` 检索。

## 5. 设计方案

### 5.1 `WorkflowFailureIssue`

字段级领域问题至少保存：

- `reason_code`：稳定机器码；
- `path`：从 Workflow Tool 根开始的字段路径；
- `message`：通俗说明；
- `actual_values`：实际错误值；
- `allowed_values`：当前真实允许值；
- `suggestion`：开发者或用户下一步怎样处理。

保险方案首批机器码：

- `unknown_insured_member_reference`；
- `unknown_allocation_line_reference`。

### 5.2 `WorkflowFailure`

保存：

- 失败阶段；
- 原始 Task、Workflow、步骤、执行租约身份；
- Python 异常类型和完整异常正文；
- 顶层 `reason_code`；
- 一个或多个 `WorkflowFailureIssue`。

它是持久化和向上传递的数据，不保存 traceback 和完整任务输入。完整现场只写受限日志，避免
任务快照无限膨胀。

### 5.3 Handler 领域异常

新增公共 `WorkflowHandlerExecutionError`。领域 Handler 用它表达“Handler 已开始后的明确
业务执行失败”，并携带稳定问题列表。它不是模型协议错误，也不允许模型修正或自动重试。

`_premium_calculation_handler` 遍历产品时使用产品序号构造精确路径，例如：

```text
$.skill_input.plan.products[3].allocation_line_ids
```

未知成员时带上实际 `insured_member_id` 和所有允许的成员 ID；未知分配行时带上全部错误
`line_id` 和全部允许的 `line_id`。

### 5.4 Workflow Engine 日志

`workflow_engine_step_failure` 改为一个可独立解析的完整 JSON：

- `failure`：强类型失败快照；
- `exception`：type、text、repr、traceback；
- `handler_context`：完整 `SkillExecutionContext.model_dump(mode="json")`；
- `validated_skill_input`：明确单列，方便直接查询；
- 关联 Task、Workflow、Step、attempt、iteration、execution ID。

这些日志会包含客户档案、用户输入和产品方案。按项目现有“诊断完整性优先”规则，不在代码
中删减业务数据；部署方必须限制 `debug.log` 的访问、保存时间和外发范围。

### 5.5 任务树传播

- 普通 Skill 失败：写入 `StepExecution.failure` 和当前 `TaskInstance.failure`；
- Workflow Run 失败：Supervisor 复制 `run.failure`；
- Subworkflow child 失败：父 `StepExecution` 和父 `TaskInstance` 复制 `child.failure`；
- 传播时保留最初的 Task/Step 身份，不改写成父节点身份。

这样保险方案根任务虽然只负责汇总，仍能指出真正失败的是定价子 Workflow 的
`calculate-premiums`。

### 5.6 Service 与 Adapter 传播

- `PlanRecommendationCapabilityOutput` 增加 `workflow_failure`；
- `ServiceCapabilityExecutionResult` 和 `WorkflowCapabilityState` 增加
  `workflow_failure`；
- `ServiceErrorEnvelope` 增加 `workflow_failure`；
- Service Runtime 在 `capability_reported_failed_status` 和
  `workflow_task_reported_failed_status` 中沿用该详情；
- Adapter 的模型可见错误 JSON 和可信错误 Artifact 携带该详情；
- Runtime、Adapter 各打印一次包含完整响应和错误详情的单行 JSON。

`capability_reported_failed_status` 仍可作为外层归约码存在，但不再替换真正的 Workflow
失败码。Lead Agent 可以同时看到：外层状态为什么失败，以及最深层具体失败在哪里。

## 6. 实施步骤和进度

| 步骤 | 内容 | 状态 |
| --- | --- | --- |
| 1 | 完整阅读 Tool 调用可靠性开发指南 | 已完成 |
| 2 | 审查 Handler、Workflow 状态传播、Service Runtime 和 Adapter 链路 | 已完成 |
| 3 | 新增本文并记录完整设计和交接信息 | 已完成 |
| 4 | 新增 Workflow 强类型失败模型和领域异常 | 已完成 |
| 5 | 修改 Workflow Engine 日志及任务树失败传播 | 已完成 |
| 6 | 修改保险方案保费 Handler，提供精确错误详情 | 已完成 |
| 7 | 修改 Service Capability、Probe、ErrorEnvelope 和 Adapter 传播 | 已完成 |
| 8 | 静态检查差异、核对公开导出并更新本文 | 已完成 |

## 7. 涉及文件

实际修改：

- `business/src/business_platform/workflows/errors.py`
- `business/src/business_platform/workflows/models.py`
- `business/src/business_platform/workflows/engine.py`
- `business/src/business_platform/workflows/orchestration.py`
- `business/src/business_platform/workflows/__init__.py`
- `business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py`
- `business/src/business_platform/verticals/insurance/plan_service.py`
- `business/src/business_platform/services/models.py`
- `business/src/business_platform/services/orchestration.py`
- `business/src/business_platform/integrations/deerflow/service_tools.py`
- `business/docs/development-standards/TOOL_CALL_RELIABILITY_GUIDE.md`
- `business/docs/work-progress/INSURANCE_PLAN_WORKFLOW_FAILURE_DIAGNOSTICS_PROGRESS.md`

## 8. 中断后的接手顺序

1. 查看本文第 6 节，找到第一个“进行中”或“未开始”步骤。
2. 使用 `git diff -- <文件>` 核对现有未提交改动，不要回退其它历史工作。
3. 如果强类型模型已经添加，先核对 `workflows/__init__.py` 和 `services/__init__.py` 导出。
4. 核对失败详情从最深层 `WORKFLOW_RUN` 是否能连续传播到保险方案根 Task。
5. 核对 `ServiceErrorEnvelope` 和 Adapter 模型可见 JSON 是否包含同一份详情。
6. 只做静态差异和语法结构核对，不运行测试；这是用户对本次工作的明确限制。

## 9. 已完成实施结果

Workflow 层已经完成：

- `WorkflowExecutionIssue` 和 `WorkflowHandlerExecutionError`；
- `WorkflowFailureIssue` 和 `WorkflowFailure`；
- `StepExecution.failure`、`TaskInstance.failure`；
- Workflow Run → Supervisor → 父 Subworkflow 的根因传播；
- `calculate-premiums` 未知成员和未知分配行的精确错误；
- `workflow_engine_step_failure` 的完整异常、Handler 上下文和已校验输入日志；
- Service 执行结果、Probe、ErrorEnvelope 和 Adapter 模型可见错误的详情字段。

Service 与 Adapter 层已经完成：

- `PlanRecommendationCapabilityOutput.workflow_failure`；
- `ServiceCapabilityExecutionResult.workflow_failure`；
- `WorkflowCapabilityState.workflow_failure`；
- `ServiceErrorEnvelope.workflow_failure`；
- Adapter 模型可见 `content.error.workflow_failure` 和可信错误 Artifact；
- `service_capability_reported_failed_status`、
  `service_workflow_probe_reported_failed_status`、
  `vertical_service_error_result_projected` 三类上层单行 JSON 日志；
- Tool 调用可靠性开发指南 2.4 的长期规则、检查项和变更记录。

## 10. 现在可以看到哪些错误信息

如果再次出现产品引用错误，`debug.log` 应能按同一个 `failure_id` 找到以下事件：

1. `workflow_engine_step_failure`
   - `failure.reason_code`；
   - `failure.task_id`、`step_id=calculate-premiums`、iteration 和 execution ID；
   - `failure.issues[].path`、`actual_values`、`allowed_values`、`suggestion`；
   - `validated_skill_input`；
   - `handler_context`；
   - `exception.traceback`。
2. `service_capability_reported_failed_status`，或异常对账路径中的
   `service_workflow_probe_reported_failed_status`
   - 完整 `ServiceRequest`；
   - 完整 Capability Tool Call；
   - 完整 Capability 结果；
   - 带 `workflow_failure` 的 `ServiceErrorEnvelope`。
3. `vertical_service_error_result_projected`
   - 完整 ServiceResponse；
   - Lead Agent 实际看到的错误 JSON；
   - ToolMessage 使用的可信 Artifact。

Lead Agent 模型可见错误同时包含：

- 外层 `reason_code=capability_reported_failed_status`；
- `workflow_failure.reason_code` 中的真实领域码；
- 真实错误字段、错误值、允许值和处理建议。

## 11. 静态核对结果

已完成以下静态检查：

- `ruff check`：通过；
- `ruff format --check`：通过；
- `git diff --check`：通过；
- Workflow 和 Service 公共导出：已核对；
- 新日志均使用 `json_log()`，固定前缀后的正文是一个完整 JSON 对象。

根据用户明确要求，本次没有添加或修改测试代码，也没有运行测试。下一步若要验证真实日志，
应由后续单独授权的实际对话或测试任务触发；不要在本交接任务中补跑测试。

## 12. 动态验证说明

本次约定范围内没有未完成代码。由于没有运行动态测试，尚未取得一条真实的新
`workflow_engine_step_failure` 日志样本；代码已经为下一次真实故障保留完整现场。

## 13. 第二阶段：补齐非 Handler 失败链

### 13.1 为什么需要继续修改

2026-08-14 的新对话再次出现了相同的外层错误。`debug.log` 第 14594、14595 行已经能够
分别记录 Service Runtime 和 DeerFlow Adapter 的错误投影，但两处
`workflow_failure` 仍然是 `null`。日志已经证明：

- 用户的 `accept` 正确绑定到了真实 Review；
- ServiceAgent 正确提交了 `respond + decision=accept`；
- `calculate-premiums` 的 WorkflowAgent 返回了一个结构合法的 Tool Call；
- 随后定价 child 进入 `FAILED`，父任务只得到
  `one or more required child tasks failed or were cancelled`。

第一阶段只保证普通 Skill、Router、Subworkflow 创建等“有明确 `WorkflowStep` 的执行失败”
会调用 `_log_step_failure()`。下面这些任务级路径仍然只写 `task.error`，没有创建
`WorkflowFailure`：

1. Workflow Convergence 的 `result_step_id` 缺失或 `result_model` 校验失败；
2. Evaluator、HumanEvaluator prompt builder 或人工升级失败；
3. Workflow Run 丢失、身份不一致，或者 Run 已失败但自身没有 `failure`；
4. 普通 Subworkflow child 丢失，或者 child 已失败但自身没有 `failure`；
5. Loop 耗尽且策略要求失败，以及 Evaluator 明确给出 FAIL；
6. 用户明确拒绝 Review/Confirmation 等合理业务终止（它不是系统异常，但仍必须给父任务
   一个可解释的终止原因，不能退化成“子任务失败”）。

这些路径共同说明：`WorkflowFailure` 不能只表示 Handler 异常，还必须表示任何会让任务树
进入 `FAILED` 的最深层原因。

### 13.2 第二阶段设计

#### A. 允许没有具体 Step 的任务级失败

`WorkflowFailure.step_id`、`invoked_step_id`、`step_kind` 和 `agent_mode` 改成可空。普通 Skill
失败继续填写这些字段；Workflow Supervisor、Workflow Result Contract 和 Workflow Scope
Evaluator 失败则保持为空。不能使用 `__workflow__` 等伪造 Step ID，因为那会让日志看起来像
DAG 中存在一个并未定义的节点。

`WorkflowFailure` 继续保存原始 `task_id`、Workflow 定义、`stage`、`reason_code`、异常类型、
正文和可选问题列表。`failure_id` 在任务树传播时保持不变。

#### B. 增加任务级失败日志入口

在 `WorkflowEngine` 中增加与 `_log_step_failure()` 配套的任务级入口，统一完成：

- 构造体积受控的 `WorkflowFailure`；
- 写入一个完整 JSON 的 `workflow_engine_task_failure`；
- 记录完整异常和 traceback；
- 记录当前 Task 快照、Loop/Supervisor/Run 身份、Candidate、Result 输出、Evaluator 定义与
  Human prompt builder 输入等本路径掌握的现场。

任务快照中的 `WorkflowFailure` 仍不复制完整 Candidate、客户档案和 traceback；这些大对象
只进入受限日志。

#### C. Result Contract 和 Evaluator

- Workflow Result Contract 失败：`stage=workflow_result_contract`，保存 Supervisor、当前 Run、
  `result_step_id`、Run 的完整 `output_data` 和原始校验异常；
- Evaluator 或 Human prompt builder 失败：`stage=evaluator_execution`，保存 Evaluator 引用、
  Policy、Loop、Candidate、输入和依赖输出；
- Evaluator 明确返回 FAIL：`stage=evaluator_decision`，保存结构化 `EvaluationOutcome`；这是
  业务评价失败，不冒充 Python 异常，但必须形成可传播结论。

#### D. Supervisor 与 child 的兜底规则

正常原则仍然是复制最深层 `child.failure`。只有发现终态 child 没有 `failure` 时才创建兜底
根因：

- `workflow_run_terminal_without_detail`：Supervisor 看到失败或取消的 Run 却没有根因；
- `child_task_terminal_without_detail`：父 Subworkflow 看到失败或取消的 child 却没有根因；
- `workflow_run_unavailable` / `child_task_unavailable`：持久化引用指向不存在的任务。

兜底日志必须同时记录父任务、父 Step、child ID、child 状态、child.error 和可取得的完整 child
快照。这样即使未来新增一条遗漏路径，错误也不会再次静默变成 `workflow_failure=null`。

#### E. 预期业务终止和系统异常分开

用户拒绝、Evaluator 明确 FAIL、Loop 预算耗尽会让当前任务业务上无法继续，但不等于 Python
代码崩溃。它们仍生成结构化 `WorkflowFailure` 供父任务解释；日志事件会保留稳定
`reason_code`，并用专门的阶段区分，不把它们错误归为 Handler exception。

### 13.3 第二阶段实施步骤和进度

| 步骤 | 内容 | 状态 |
| --- | --- | --- |
| 13.3.1 | 完整阅读 Tool 调用可靠性开发指南 2.4 | 已完成 |
| 13.3.2 | 核对 14568～14599 日志并列出未覆盖失败路径 | 已完成 |
| 13.3.3 | 把第二阶段设计和交接要求写入本文 | 已完成 |
| 13.3.4 | 扩展 `WorkflowFailure`，支持任务级根因 | 已完成 |
| 13.3.5 | 增加任务级失败构造和完整 JSON 日志 | 已完成 |
| 13.3.6 | 补齐 Result Contract、Evaluator、Loop 和 Supervisor | 已完成 |
| 13.3.7 | 补齐 child 缺失/无根因兜底传播 | 已完成 |
| 13.3.8 | 核对 Service/Adapter 原样传播并更新开发指南 | 已完成 |
| 13.3.9 | 只做静态检查并更新本文；不运行测试 | 已完成 |

### 13.4 中断后的接手提示

第二阶段接手者从上表第一个“进行中”步骤继续。不要删除第一阶段已经完成的
`workflow_engine_step_failure`，也不要在父层无条件重建根因；只在 child 确实没有
`failure` 时启用兜底。修改完成后必须用全仓搜索核对所有会让 `TaskStatus`、`StepStatus`
或 `LoopStatus` 进入 `FAILED` 的路径，确认每条路径要么复制既有根因，要么创建新的根因。

本阶段仍然禁止修改 DeerFlow、LangChain、LangGraph，禁止添加或修改测试，也禁止运行测试。

### 13.5 已完成的代码改动

#### 13.5.1 `WorkflowFailure` 现在可以准确表达任务级失败

`business_platform.workflows.models.WorkflowFailure` 的 Step 位置字段已经改为可空，并增加
完整性校验：

- 有真实 Step 时，`step_id`、`invoked_step_id`、`step_kind`、`agent_mode` 必须一起出现；
- 没有真实 Step 时，上述字段必须一起为空，`step_attempt=0`，`execution_id=None`；
- 不再为了 Result Contract 或 Workflow Scope Evaluator 伪造一个不存在的 DAG 节点。

这是当前数据库断代合同的一部分，不提供旧快照兼容或迁移逻辑。

#### 13.5.2 Engine 增加任务级完整失败事件

`business_platform.workflows.engine._log_task_failure()` 会同时生成体积受控的
`WorkflowFailure` 和完整 JSON 事件 `workflow_engine_task_failure`。事件固定带有：

- Task、Workflow、execution kind、阶段和稳定 reason code；
- 完整异常、异常链和 traceback；
- 完整 `TaskInstance` 快照；
- 当前 Loop、真实 Step（如果有）以及调用路径提供的完整诊断上下文。

各路径额外保存的现场如下：

| 路径 | `stage` / `reason_code` | 额外现场 |
| --- | --- | --- |
| Evaluator/人工升级异常 | `evaluator_execution` / `workflow_evaluator_failed` | Policy、主/升级 EvaluatorDefinition、Candidate、任务输入、依赖输出、最初异常和升级后的最终异常 |
| Evaluator 明确 FAIL | `evaluator_decision` / `workflow_candidate_evaluation_failed` | 完整 EvaluationOutcome、Candidate、Policy、输入与依赖 |
| Loop 耗尽并失败 | `loop_exhaustion` / `workflow_loop_exhausted` | 耗尽原因、全部 iteration、当前和已接受 Candidate、输入与依赖 |
| 用户拒绝 Confirmation | `human_confirmation_decision` / `workflow_confirmation_rejected` | Interaction、回答、Candidate 或 Step 输出 |
| Supervisor 缺少/找不到/错配 Run | `workflow_supervisor_state` / 对应 Run 身份 reason code | IterationRecord、期望身份、实际 Run 或定义摘要 |
| Result Contract 失败 | `workflow_result_contract` / `workflow_result_contract_failed` | `result_step_id`、result model/schema、完整 Run 和 `output_data` |
| Run 用量归集失败 | `workflow_usage_accounting` / `workflow_run_usage_accounting_failed` | 完整 Run、已规范化 Candidate 和 IterationRecord |

`_advance_one_evaluation()` 还包住了 EvaluationDispatch 后的 Human prompt builder、人工升级和
最终归约。以前这几处异常可能直接越过 Engine；现在统一进入 `_apply_evaluator_error()`，不会
再形成没有 `WorkflowFailure` 的外层错误。

#### 13.5.3 child 和终态不变量的最后围栏

`business_platform.workflows.orchestration` 已经补齐三类防线：

1. 普通 Subworkflow child 找不到时生成 `child_task_unavailable`；
2. child 已经 FAILED/CANCELLED、却没有 `failure` 时生成
   `child_task_terminal_without_detail`，并在日志保留父子完整快照；
3. `fail_and_cancel_descendants()` 提交任意 `TaskStatus.FAILED` 前再次检查
   `TaskInstance.failure`。若某个未来分支只写了 `status/error`，会生成
   `workflow_terminal_failure_detail_missing`，打印完整 Task 快照，并尽量锚定真实失败
   Step。

第三项是发现框架遗漏的报警围栏，不是正常分支的替代实现。线上一旦出现这个 reason code，
开发者仍要回到最初把状态设为 FAILED 的位置补充真实异常现场。

#### 13.5.4 向上传递已经核对

本轮复核了既有 Service 和 Adapter 路径，没有再增加第二套包装：

- 保险方案 `WorkflowCapabilityStateProbe` 从 `TaskInstance.failure` 原样返回；
- Service Runtime 的 `ServiceErrorEnvelope.workflow_failure` 原样携带该对象，并在
  `service_capability_reported_failed_status` 或
  `service_workflow_probe_reported_failed_status` 中打印完整结果；
- DeerFlow Adapter 把同一根因写进模型可见错误和可信 Artifact，并通过
  `vertical_service_error_result_projected` 打印最终投影。

所以一条错误可以用同一个 `failure_id` 从 Engine 日志一路查到 Lead Agent 收到的
`ToolMessage`。本轮没有修改 DeerFlow、LangChain、LangGraph。

#### 13.5.5 规范同步

`TOOL_CALL_RELIABILITY_GUIDE.md` 已升级到 2.5，并把规则从“Handler 失败”扩展为“任何
Workflow 终态失败”。根 `AGENTS.md` 同步加入这一强制约束，避免后续开发只顾 Handler 而
再次遗漏 Evaluator、Supervisor 或 Result Contract。

### 13.6 静态检查结果和后续工作

本阶段按用户要求没有添加或修改测试，也没有运行单元测试、集成测试、真实模型测试或服务。
只执行了以下静态检查：

- `ruff check`：`models.py`、`engine.py`、`orchestration.py` 全部通过；
- `ruff format --check`：上述三个 Python 文件全部通过；
- `git diff --check`：本阶段涉及的代码、规范、`AGENTS.md` 和本文全部通过。

当前约定范围内没有未完成代码。下一次真实对话若仍失败，应按同一 `failure_id` 依次查找：

1. `workflow_engine_step_failure` 或 `workflow_engine_task_failure`；
2. 如果原始分支漏写根因，查 `workflow_terminal_failure_detail_missing`；
3. child/Run 断裂时查 `workflow_child_failure_without_detail` 和对应 Supervisor 事件；
4. `service_capability_reported_failed_status` 或
   `service_workflow_probe_reported_failed_status`；
5. `vertical_service_error_result_projected`。

真实测试取得新日志后，重点确认 14594/14595 中原来为 `null` 的 `workflow_failure` 已经带有
`failure_id`、`stage`、`reason_code`、原始 Task/Workflow 位置和异常正文。本阶段没有擅自运行
该验证，后续接手者也应先遵守当时用户给出的测试安排。

## 14. 第三阶段：隔离 Workflow 内部谱系字段与业务输入

### 14.1 本阶段的目的

真实日志 14698～14718 暴露了一个与业务规则无关、但会直接杀死保险方案流程的公共层问题：
保险方案定价的 `CoveragePricingWorkflowInput` 在审阅阶段校验失败，错误内容是：
`__workflow_parent__ Extra inputs are not permitted`。这个字段不是用户输入，也不是保险方案
业务字段，而是 `TaskTreeOrchestrator` 为 `SUBWORKFLOW` child 保存的父任务谱系快照。

任务快照本来同时承担两件事：

1. 保存完整的输入、父子身份、版本和审计现场，供 Repository 恢复任务树、校验 child 身份和
   记录故障；
2. 为 Handler、Evaluator、Router、Subworkflow Agent 和业务领域 Pydantic Model 提供业务输入。

过去这两类数据共用同一个 `TaskInstance.input_data` 字典。child 创建后，编排层会把
`__workflow_parent__` 放回这个字典；后续业务代码又把完整字典直接交给 `CoveragePricingWorkflowInput`
等 `extra="forbid"` 模型，于是框架字段被误判为非法业务字段。这个问题不能通过放宽保险模型、
删除 `__workflow_parent__` 或给旧数据库做迁移来解决，因为那会破坏任务树身份安全和审计能力。

本阶段采用断代方案：保留完整任务快照，在公共 Workflow 层新增只读业务投影；所有业务消费者
统一使用投影后的输入。保险方案、教学任务和其它垂直领域不需要各自实现 `pop` 或特殊判断。

### 14.2 约定的完整快照与业务投影

`TaskTreeOrchestrator.business_input_snapshot(task, consumer=...)` 是唯一的公共入口：

- 先调用 `trusted_parent_metadata()` 校验 child 的 `__workflow_parent__` 是否与任务身份一致；
- 深拷贝 `TaskInstance.input_data`，只移除保留字段 `__workflow_parent__`；
- 不修改 Repository 中的原始任务，也不改变任务的版本、状态、父子 ID 或审计数据；
- 如果谱系不合法或投影失败，记录 `workflow_business_input_projection_failed`，日志包含
  `consumer`、完整原始 `input_data`、完整 Task 快照和异常类型、正文、`repr`、traceback，
  然后继续抛出异常，不能静默返回一个不安全的半成品输入。

`TaskTreeOrchestrator.business_task_snapshot(task, consumer=...)` 在深拷贝的 `TaskInstance` 上
替换投影后的 `input_data`。业务上下文仍然能够读取任务 ID、步骤、Loop 和状态，但不能从
`snapshot.input_data` 读取编排层谱系字段。

这意味着：

| 数据用途 | 使用的内容 | 是否保留 `__workflow_parent__` |
| --- | --- | --- |
| Repository 持久化、恢复、父子身份校验、完整审计和故障日志 | 原始 `TaskInstance` | 是 |
| Handler 的 `SkillExecutionContext` | `business_task_snapshot` + 投影 `input_data` | 否 |
| `EvaluationContext`、Evaluator 和 Human prompt builder | `business_task_snapshot` + 投影 `input_data` | 否 |
| WorkflowAgent 的 Router/Subworkflow 模型请求 | `business_input_snapshot` | 否 |
| Router Rule 的 `RouterRuleContext` | 投影 Task 和投影 `input_data` | 否 |
| 新建 `WORKFLOW_RUN` 的业务输入 | `business_input_snapshot` | 否 |

完整字段仍可出现在诊断日志中，因为日志的职责是还原现场；它不会进入领域模型、模型 Prompt
或可执行的 child 业务输入。

### 14.3 实施步骤与进度

| 步骤 | 内容 | 状态 |
| --- | --- | --- |
| 14.3.1 | 在 `TaskTreeOrchestrator` 增加统一业务输入/任务投影，并集中校验 `__workflow_parent__` | 已完成 |
| 14.3.2 | 将四类 `EvaluationContext`（普通评估、耗尽转人工、NEEDS_HUMAN、Evaluator 错误升级）改为使用业务任务快照 | 已完成 |
| 14.3.3 | 将 Skill Handler 的 `SkillExecutionContext` 改为使用业务任务快照和业务输入 | 已完成 |
| 14.3.4 | 将 Router Agent、Router Rule、Subworkflow Agent 和 `WORKFLOW_RUN` 创建改为使用业务输入投影 | 已完成 |
| 14.3.5 | 为投影失败增加完整 JSON 诊断日志，并补充中文注释 | 已完成 |
| 14.3.6 | 静态检查、更新开发指南和本交接文档；不添加/修改测试、不运行测试 | 已完成 |

### 14.4 代码改动说明

#### 14.4.1 `orchestration.py`

新增的 `business_input_snapshot()` 和 `business_task_snapshot()` 是跨领域公共能力。以后
新增 Workflow 保留字段时，必须在这里集中投影，不能在保险、教学或其它垂直领域的 Handler
中各写一份 `pop`。这样可以保证：字段校验、身份校验、日志和深拷贝行为只有一个来源。

#### 14.4.2 `engine.py`

- `_apply_loop_exhaustion()`、`_execute_evaluator()`、`_apply_evaluation_dispatch()` 和
  `_apply_evaluator_error()` 创建 `EvaluationContext` 时使用 `business_task_snapshot()`；
- `_producer_task_snapshot()` 先做公共业务投影，再按 `ConvergencePolicy` 裁剪 Producer 不应
 看到的评价反馈；
- Skill Handler 使用这个 Producer 快照，而不是把完整 `task.input_data` 另行复制进去；
- Router 和 Subworkflow Agent 调用前生成业务输入投影；
- `RouterCoordinator.resolve()` 同时接收该投影，Rule 不能通过 `RouterRuleContext.task` 看到
  内部谱系字段；
- 新的 `WORKFLOW_RUN` 只复制业务字段，不再在 Engine 内部散落一个局部 `pop`。

#### 14.4.3 `agent.py` 与 `routing.py`

`WorkflowAgent.prepare_router()`、`prepare_subworkflow()` 和 `RouterCoordinator.resolve()`
现在显式接收 `business_input_data`。这个参数名刻意不叫 `input_data`，提醒调用者它已经
经过公共投影；完整任务快照仍由 Engine 持有，不能从模型请求或 Rule 上下文反向取得。

### 14.5 为什么不放宽领域模型

不能给 `CoveragePricingWorkflowInput`、`CustomerProfile` 或其它业务模型增加
`__workflow_parent__` 字段，也不能关闭 `extra="forbid"`。这样做会把编排层身份字段变成
模型可写业务字段，带来三类风险：

1. 模型可能伪造父任务、根任务或深度，破坏任务树隔离；
2. 领域模型会长期携带无法解释的内部字段，后续序列化、审计和数据库合同都会变复杂；
3. 同一问题会在其它垂直领域重复出现，开发者不得不逐个记住并修补特殊字段。

公共投影把两类责任分开：编排层保证谱系真实，领域层继续严格校验业务字段。

### 14.6 静态检查和接手说明

本阶段遵守用户要求，没有添加或修改测试，也没有运行测试、真实模型调用或服务启动。已完成：

- `backend/.venv/bin/ruff check`：`orchestration.py`、`engine.py`、`agent.py`、`routing.py` 通过；
- `backend/.venv/bin/ruff format --check`：上述四个文件通过；
- `git diff --check`：本阶段代码无空白错误。

后续若再次出现领域模型报告 `__workflow_parent__` 或其它 Workflow 保留字段，先检查业务
消费者是否绕过 `business_input_snapshot()`，不要修改领域模型。若日志出现
`workflow_business_input_projection_failed`，先查看其中的 `full_task_input_data`、
`task_snapshot` 和 `exception.traceback`，判断是任务谱系被篡改还是新的保留字段未纳入公共
投影。任何新的 Workflow 内部字段都必须同时加入本方法、相应文档和静态审查规则。
