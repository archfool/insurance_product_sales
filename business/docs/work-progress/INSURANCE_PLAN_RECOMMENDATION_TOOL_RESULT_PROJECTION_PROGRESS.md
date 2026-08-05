# 保险方案推荐 Tool 结果精简与交互恢复——工作进度及交接

> 创建日期：2026-07-29
> 最后更新：2026-07-29
> 当前状态：已完成
> 维护规则：每完成一个步骤，必须先更新本文档，再进入下一个步骤。

## 1. 工作目的

本次修复解决 `insurance_plan_recommendation` 已成功进入业务 Workflow，却在用户回答
档案 Review 时使用错误 `interaction_id` 的问题。

现有 Tool 会把完整 `TaskInstance` 序列化给 `Lead Agent`。方案推荐任务的快照同时包含
步骤输出、Agent 历史、完整客户档案、全部交互审计和 `pending_interactions`，一次档案
Review 返回约十万字符。DeerFlow 的 `ToolOutputBudgetMiddleware` 会把超大结果保存到文件，
只把头部和尾部预览放入模型上下文。真实 UUID 格式 `interaction_id` 位于预览被省略的中间
区域，模型只能看到任务状态和部分提示，随后可能根据步骤语义臆造不存在的 ID。

Workflow Engine 必须继续严格按真实 ID 校验，不能接受语义别名或猜测值。本次改动因此放在
DeerFlow Tool 适配边界：等待用户回答时只向模型返回完成下一轮操作所需的最小字段，并确保
真实 `task_id`、`interaction_id` 和 `reviewed_revision` 出现在结果前部。

如果没有这层精简投影，增强 docstring 也无法根治问题，因为模型无法遵守一个没有进入上下文
的真实标识。如果放宽 Engine 校验，则错误回答可能被投递到错误步骤或旧 Review，破坏审计、
幂等和并发安全。

## 2. 已确认的故障证据

- 方案推荐任务 `0c6bf353-3800-46d9-9b92-a8ca29042803` 已成功进入
  `review-profile-draft`。
- 真实 Review 交互 ID 是 `9108d326-6769-544a-95a3-0d554d1b24fb`，
  `reviewed_revision=1`。
- `Lead Agent` 第一次提交了代码和任务中均不存在的
  `review-archived-customer-profile`。
- Engine 在任何状态写入前拒绝该 ID，任务没有损坏。
- Agent 随后通过重新读取交互拿到真实 ID，成功接受档案，并推进到年度保费预算 INPUT。
- 原始 `TaskInstance` JSON 约八万字符；日志记录的格式化 Tool 字符串约十万字符。
- 档案 Review 的完整 prompt 约八千字符；只保留一份 prompt 和必要定位字段后可以低于
  当前 12,000 字符外置阈值，不需要调整全局 Tool 输出预算。

## 3. 用户要求和范围约束

- 必须按已给出的建议修改代码。
- 必须持续维护本文档，使新手开发者可以从未完成步骤继续工作。
- 不新增或修改测试代码。
- 不运行测试、测试收集或运行时验证。
- 不实现旧 payload、旧 Tool 结果格式或旧客户端的前后版本兼容。
- 添加详细中文注释；涉及代码实体时保持原英文名称。
- 不修改 Workflow DAG、ReviewPolicy、Repository、交互 ID 算法或 Engine 的严格校验。
- 不通过提高预览长度、关闭 Tool 输出外置或接受模型猜测 ID 规避根因。

## 4. 设计方案

### 4.1 等待状态精简投影

在 `business_platform.integrations.deerflow.tools` 中增加保险方案推荐专用结果适配函数：

- `TaskStatus.WAITING_INPUT`
- `TaskStatus.WAITING_CONFIRMATION`
- `TaskStatus.WAITING_REVIEW`
- `TaskStatus.WAITING_SELECTION`

等待结果只返回：

- 当前 `status`；
- 根/目标 `task_id`；
- 当前 `pending_interactions`；
- 每项交互的真实 `task_id`、`step_id`、`interaction_id` 和 `kind`；
- 与交互类别匹配的 prompt、risk、path、候选项或 `reviewed_revision`；
- 明确告诉 `Lead Agent` 下一轮如何构造 `response` 的 instruction。

字段顺序必须先放定位 ID，再放可能较长的 prompt。即使以后某个 prompt 再次超过全局 Tool
预算，头部预览仍会保留真实定位字段。

### 4.2 interactions 操作投影

`action=interactions` 返回的是 `WorkflowInteraction` 元组，不是 `TaskInstance`。同一适配
函数必须识别该结果并投影成最小交互列表，避免重新查询后又把真实 ID 放到大 prompt 后面。

### 4.3 失败与状态冲突

- `TaskStatus.FAILED` 返回任务 ID、真实失败步骤、错误信息和用户可见处理指令。
- 普通结构化错误继续保持 JSON 结果，不伪装成成功。
- `WorkflowStateError` 在 `insurance_plan_recommendation` Tool 边界转换为可恢复错误；
  `respond` 失败时明确要求调用 `interactions` 获取当前真实 ID，禁止重试猜测值。
- Engine 继续抛出并记录严格状态错误；只有模型可见 Tool 边界负责将其转换为可操作结果。

### 4.4 明确不做的改动

- 不重构或改变 `tutorial_guidance_task` 的现有行为。
- 保险投影可复用现有交互字段选择逻辑，但不修改教学 Tool 的返回协议。
- 非等待且非失败的任务继续按原有完整 JSON 返回；最终方案内容不在本次修复中裁剪。

## 5. 实施步骤与实时状态

### 步骤 1：创建工作进度与交接文档

状态：**已完成**

已完成：

- 创建本文档；
- 记录故障证据、根因、约束、设计方案和中断接手方法。

### 步骤 2：实现等待/失败结果精简投影

状态：**已完成**

已完成：

- 新增 `_insurance_plan_pending_interaction_payload()`，按 INPUT、CONFIRMATION、
  REVIEW、SELECTION 四类交互选择最小展示字段；
- 每个交互对象先序列化真实 `task_id`、`step_id`、`interaction_id` 和 `kind`，再放
  `reviewed_revision`、候选项与可能很长的 prompt；
- 新增 `_insurance_plan_waiting_instruction()`，明确不同等待状态下一轮必须提交的
  `WorkflowInteractionResponse` 字段；
- 新增 `_insurance_plan_action_result()`，对四种 `TaskStatus.WAITING_*` 只投影
  `pending_interactions`，对 `TaskStatus.FAILED` 只返回任务错误和失败步骤；
- 对 `action=interactions` 与 `action=focused_interactions` 返回的
  `WorkflowInteraction` 元组做同样的最小投影，空列表明确禁止猜测 ID；
- 已将 `insurance_plan_recommendation` 的正常返回接入专用投影；完成等非等待状态仍
  保留完整 JSON，最终方案内容没有被裁剪；
- 未修改 `_tutorial_action_result()` 或 `tutorial_guidance_task` 的返回协议。

### 步骤 3：转换 WorkflowStateError

状态：**已完成**

已完成：

- 新增 `_insurance_plan_state_error_result()`，返回 `error_type`、真实异常消息、
  `attempted_action`、调用时的 `task_id`、`interaction_id` 和恢复指令；
- `respond` 冲突明确禁止根据旧快照判断回答是否已生效，要求先以当前任务调用
  `interactions`；仅当该项仍待答时，才使用返回项自身的真实 ID 与
  `reviewed_revision` 重投用户原回答；
- 非 `respond` 状态冲突要求先读取 `status`，需要交互时再查询 `interactions`；
- `insurance_plan_recommendation` 只捕获 `WorkflowStateError` 并记录带堆栈的 warning；
  `MemoryModuleNotRegisteredError` 继续沿用原协议，数据库、网络和未知编程异常继续交给
  既有 `ToolErrorHandlingMiddleware`；
- 没有修改 Engine 的交互查找、UUID 算法、幂等指纹或状态迁移规则。

### 步骤 4：同步 README 与 AGENTS

状态：**已完成**

已完成：

- 更新根 `README.md`，面向使用者说明四类等待状态和两个交互查询 Action 都采用最小
  投影，以及状态冲突后的重新查询方式；
- 更新 `backend/AGENTS.md`，记录模型上下文预算边界、定位字段序列化顺序、
  `ToolOutputBudgetMiddleware` 的职责分界和不得放宽 Engine 精确校验的开发约束；
- 更新保险领域 `README.md`，详细记录等待投影保留/剔除的内容、完成状态仍返回完整
  结果，以及 `WorkflowStateError` 与未知基础设施异常的不同处理路径；
- 文档明确禁止按 `step_id`、prompt、数组下标或兼容别名匹配交互。

### 步骤 5：静态审查与完成交接

状态：**已完成**

已完成：

- 静态检查了 `WorkflowStateError` 的公开导入、四类 `InteractionKind` 字段分支、
  `TaskInstance` 等待/失败分支、两个交互查询 Action 的 tuple 分支和保险 Tool 的异常
  捕获顺序；
- 审查时修正了恢复文案：任意 `WorkflowStateError` 都不能笼统断言“任务完全没有
  写入”，现在统一要求先重读权威状态；仅当交互仍待答时才重投用户原回答；
- 检查了三个说明文档与代码的职责分界一致；
- `git diff --check` 已通过，没有发现空白错误；
- 没有新增、修改或运行测试，没有执行测试收集、Python 导入、业务运行时调用或模型
  行为验证。

## 6. 实际修改文件

- `business/src/business_platform/integrations/deerflow/tools.py`
- `README.md`
- `backend/AGENTS.md`
- `business/src/business_platform/verticals/insurance/README.md`
- 本文档

不会修改 `business/src/business_platform/workflows/engine.py`、测试目录或配置中的 Tool 输出
预算。

## 7. 中断后的接手方法

1. 阅读第 1 至第 4 节，确认修复边界。
2. 查看第 5 节第一个未完成步骤。
3. 用只读 `git diff -- <目标文件>` 检查已有改动；工作区存在大量用户改动，禁止清理、
   reset 或覆盖无关内容。
4. 保留 Engine 的 UUID 精确匹配，不增加 step ID、字符串前缀或 prompt 文本匹配。
5. 等待投影必须把 `interaction_id` 放在 `prompt` 之前。
6. 不新增、修改或运行测试。
7. 每完成一步，先更新本文档再继续。

## 8. 当前剩余工作

- 本次约定范围内没有剩余代码或文档工作。
- Tool 等待/失败投影、交互查询投影与 `WorkflowStateError` 恢复协议已经实现。
- README 与 AGENTS 已同步，静态审查已完成。
- 按用户要求未运行测试或运行时验证；真实模型在完整方案推荐会话中的行为和实际 Tool
  输出字符数仍是明确未验证项，后续只有在用户另行授权验证时才能执行。

## 9. 最终交接摘要

后续维护者应从 `_insurance_plan_action_result()` 进入结果协议：

1. `TaskInstance` 处于四种用户等待状态时，调用
   `_insurance_plan_pending_interaction_payload()` 生成最小结果；
2. `interactions` 与 `focused_interactions` 返回 tuple 时走同一交互投影，不返回完整
   审计对象；
3. `TaskStatus.FAILED` 返回真实错误和失败步骤，完成等其它状态仍返回完整 JSON；
4. `execute_workflow_action()` 抛出的 `WorkflowStateError` 由
   `_insurance_plan_state_error_result()` 转换为重新读取权威状态的指令；
5. Engine、Repository、ReviewPolicy、交互 ID 算法、Tool 输出预算配置和教学 Tool 协议
   均未因本次修复改变。
