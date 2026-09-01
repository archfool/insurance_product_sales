# 保险方案 Review candidate_revision 运行时控制修复：工作进度与交接

## 1. 文档用途

本文档记录保险方案服务在跨阶段回答 Review 时出现的
`candidate_revision` 错位问题，包括问题目的、原因、设计方案、代码修改、检查结果和交接
方法。它不是运行时数据，也不是给模型读取的 Prompt。任务如果被中断，接手者应先阅读本文，
再查看工作区状态和差异，不要覆盖其它开发者已经存在的改动。

本文档对应的代码范围主要是：

```text
business/src/business_platform/verticals/insurance/plan_service.py
```

本次不修改 `deer-flow`、`langchain`、`langgraph`，不修改数据库结构，也不修改测试代码。

## 2. 当前状态

- **状态**：代码修改和静态复核已完成。
- **开始日期**：2026-09-01。
- **完成目标**：不再让 ServiceAgent 从历史消息中填写 Review 的
  `candidate_revision`；由 Runtime 从当前可信 Workflow Interaction 注入真实值。
- **版本策略**：采用当前协议的直接替换方案，不保留旧模型输入协议的前后兼容分支。
- **版本号**：没有修改 Workflow 版本号、Skill 版本号或服务版本号。
- **数据库**：没有修改数据库表、迁移或旧数据兼容逻辑。
- **测试约束**：没有添加或修改测试代码，没有运行测试；只进行代码差异和补丁格式检查。

## 3. 问题背景

### 3.1 日志中的实际异常

日志文件：

```text
/Users/yucuigao/src/insurance_product_sales/backend/debug.log
```

在 [19605]( /Users/yucuigao/src/insurance_product_sales/backend/debug.log:19605) 到
[19624]( /Users/yucuigao/src/insurance_product_sales/backend/debug.log:19624) 的调用中，用户原话
是“接受”。模型选择了 `respond_review`，但服务最终返回：

```text
reason_code=target_repair_exhausted
phase=target_resolution
execution_started=false
workflow_failure=null
```

这说明请求没有进入 Workflow Handler，也没有产生 Workflow 副作用；失败发生在 Service
TargetPolicy 校验阶段。

### 3.2 触发链路

前一个客观方案 Review 在 [19574]( /Users/yucuigao/src/insurance_product_sales/backend/debug.log:19574)
使用的是：

```text
interaction_id=f76e04a8...
interaction_revision=2
candidate_revision=2
```

之后系统进入主观方案调整子 Workflow，并创建了新的待答 Review。当前用户回答对应的
Continuation ID 是：

```text
interaction_id=2dd95e3c...
```

但是当前模型输入 Schema 仍要求 `RespondReviewModelOperation` 填写
`candidate_revision`，而动态描述只明确展示了当前 `interaction_id` 和 `kind=review`，没有
展示真实 revision。ServiceAgent 的历史上下文又保留了上一阶段的
`candidate_revision=2`，所以模型把上一阶段的版本号复制到了新的 Review。

第一次模型输出在 [19605]( /Users/yucuigao/src/insurance_product_sales/backend/debug.log:19605)
结构上合法，Adapter 也成功转换了输入；但 TargetPolicy 使用持久化的真实 Review 再次校验
时，发现回答版本不匹配，于是以 `action_conflict` 要求修正。

### 3.3 为什么出现多次修正

修正过程不是业务重试，而是执行前的协议修正：

1. 第一次修正仍然提交旧的 `candidate_revision=2`。
2. 第二次修正额外生成了拼写错误字段 `ccandidate_revision`，被 Pydantic 的
   `extra_forbid` 拒绝，见 [19612]( /Users/yucuigao/src/insurance_product_sales/backend/debug.log:19612)。
3. 后续修正删除了拼写错误字段，但仍重复提交 `candidate_revision=2`。
4. 同一个 Target 错误连续达到修正上限，最终在 [19623]( /Users/yucuigao/src/insurance_product_sales/backend/debug.log:19623)
   和 [19624]( /Users/yucuigao/src/insurance_product_sales/backend/debug.log:19624) 结束。

因此，根因不是模型不理解“接受”，也不是产品方案或 `coverage_allocations` 业务校验失败，
而是把系统并发控制字段错误地交给了模型。

## 4. 本次目的

本次修改要达到以下结果：

1. `RespondReviewModelOperation` 只让模型表达用户的 Review 决定和修改意见。
2. `candidate_revision` 不再出现在模型可见的 Review 分支 Schema 中。
3. Runtime 从当前可信的 `pending_interactions` 快照中读取真实
   `ReviewRequest.candidate_revision`。
4. Adapter 构造权威 `PlanReviewInteractionAnswer` 时只使用 Runtime 读取的 revision，不能
   采用模型历史消息中的值。
5. TargetPolicy 和 Workflow Controller 的最终实时 revision 校验继续保留，用于处理模型
   调用期间发生的并发更新或旧页面重放。
6. 本次修改不放宽 Review 版本围栏，不自动接受旧 Candidate，也不重复执行已经发生过的
   外部副作用。

## 5. 为什么这是最优选项

### 5.1 字段所有权正确

`candidate_revision` 是防止旧 Candidate 被重复提交的并发控制字段，不是用户事实，也不是
模型判断。它的正确来源是当前真实 Workflow Interaction 的持久化状态。

字段职责如下：

| 字段 | 正确来源 | 模型是否填写 |
| --- | --- | --- |
| `decision` | 用户原话经 ServiceAgent 结构化 | 是 |
| `instructions` | 用户明确提出的修改意见 | 是 |
| `interaction_id` | 可信 Continuation 和当前 Run | 否，由 Runtime 注入 |
| `response.kind` | 当前真实 Interaction 类型 | 否，由 Runtime 注入 |
| `candidate_revision` | 当前真实 `ReviewRequest` | 否，由 Runtime 注入 |

这和当前已经由 Runtime 注入 `interaction_id`、`response.kind` 的做法一致。让模型继续填写
revision，即使 Prompt 中写出具体数字，也仍然存在复制历史值、忽略提示或在修正轮次中重复
错误的可能。

### 5.2 比“只在 Prompt 中告诉 revision”更安全

Prompt 只能提高首次生成成功率，不能保证模型一定使用当前数字。把字段从模型 Schema 删除
后，模型即使在历史消息中看到旧的 `candidate_revision=2`，也没有合法的模型参数位置再次
提交它。真正的权威值只在 Adapter 中由 Runtime 装配。

### 5.3 比“只覆盖模型填写的值”更干净

临时方案可以保留字段并在 Adapter 中覆盖模型值，这能修复本次错误，但模型仍会看到并生成
一个它不拥有的系统字段，Schema、日志和模型职责仍然混杂。完整方案从合同层删除该字段，
可以同时减少误解和无意义的修正。

### 5.4 仍保留最终实时校验

从 Run 快照读取 revision 只是模型输入转换阶段的可信快照，不等于授予执行权。TargetPolicy
仍然会读取最新持久化 Interaction，Workflow Controller 也会再次核对 revision。若在模型
调用期间 Candidate 已更新，系统仍应安全拒绝旧回答，而不是自动把旧回答改投给新 Candidate。

## 6. 代码修改计划和完成情况

### 步骤 1：阅读规范并检查工作区 —— 已完成

- 已阅读业务 Tool 调用可靠性开发指南的相关要求。
- 已确认本次属于模型输入合同、Interaction Continuation 和输入转换边界的修改。
- 已检查工作区，发现已有保险方案代码、`backend/uv.lock` 和其它交接文档改动；这些改动均
  未被覆盖或清理。
- 已确认不触碰 `deer-flow`、`langchain`、`langgraph` 和测试文件。

### 步骤 2：收窄 `RespondReviewModelOperation` —— 已完成

目标类：

```text
business/src/business_platform/verticals/insurance/plan_service.py::RespondReviewModelOperation
```

已完成内容：

- 不再继承带有 `candidate_revision` 的 `ReviewResponse`。
- 改为继承 `_StrictPlanCapabilityModel`。
- 模型侧只保留：
  - `action: Literal["respond_review"]`
  - `decision: ReviewDecision`
  - `instructions: str`。
- 增加中文类级说明，解释 `candidate_revision` 是运行时控制字段，以及错误暴露给模型的
  后果。

这样，动态模型 Schema 的 Review 分支不再要求模型生成 `candidate_revision`。

### 步骤 3：扩展可信待答项摘要 —— 已完成

目标类和函数：

```text
_ControlledPlanInteraction
_controlled_plan_interaction()
```

已完成内容：

- `_ControlledPlanInteraction` 增加 `review_candidate_revision`。
- `_controlled_plan_interaction()` 在找到唯一待答项后，针对 `review` 读取并校验
  `review_request`，通过 `ReviewRequest.model_validate()` 获取真实
  `candidate_revision`。
- 缺少结构化 `review_request` 时安全失败，不让模型猜 revision。
- 类级注释同步说明该摘要同时携带 Review revision，但完整 Run 输出仍以 Repository 和日志
  为准。

### 步骤 4：在 Adapter 中注入权威 revision —— 已完成

目标函数：

```text
_insurance_plan_model_input_adapter()
```

已完成内容：

- 构造 `PlanReviewInteractionAnswer` 时，`candidate_revision` 使用
  `controlled.review_candidate_revision`。
- 模型侧只提供 `decision` 和 `instructions`，不能覆盖 Runtime 注入值。
- `runtime_controlled_paths` 增加：

```text
command.response.candidate_revision
```

这样完整权威 `PlanRecommendationCapabilityInput` 仍然包含必需的
`candidate_revision`，但它只由 Runtime 组装，不由模型输入合同提供。

### 步骤 5：同步 Schema 描述和注释 —— 已完成

已更新 `_insurance_plan_model_input_schema()` 的说明，明确真实 ID、回答类型和 Review
`candidate_revision` 均由 Runtime 从当前可信快照注入。

已更新 `_insurance_plan_model_input_adapter()` 中的中文说明，明确该函数只做无副作用的
确定性转换，不读取 Repository、不调用 Workflow、不推断用户事实。

### 步骤 6：静态检查并更新本文档 —— 已完成

- 已查看本次文件差异，确认业务代码修改只涉及
  `business/src/business_platform/verticals/insurance/plan_service.py`。
- 已使用 `git diff --check`，没有发现补丁空白错误。
- 没有修改 Workflow、Service、Skill 版本号。
- 没有添加、修改或运行测试。
- 当前环境没有可用的 `ruff` 命令，因此没有执行 `ruff format --check`。

## 7. 修改后的调用流程

修改后，模型只需要生成：

```json
{
  "capability_input": {
    "operation": {
      "action": "respond_review",
      "decision": "accept",
      "instructions": ""
    }
  },
  "selection_reason": "用户明确表示接受当前 Review"
}
```

Runtime 随后从当前可信快照补齐：

```text
interaction_id=当前 Continuation 指向的真实 ID
response.kind=review
response.candidate_revision=当前 ReviewRequest 的真实 revision
command.action=respond
```

最终流程是：

```text
用户原话
  -> ServiceAgent 只生成 decision/instructions
  -> Runtime 定位真实 Interaction
  -> Runtime 注入 interaction_id/kind/candidate_revision
  -> PlanRecommendationCapabilityInput 完整校验
  -> TargetPolicy 使用最新状态复核
  -> Workflow Controller 再次校验 revision
  -> 消费当前 Review 或安全拒绝旧回答
```

## 8. 兼容性和边界

- 这是模型侧输入协议的直接替换：旧模型如果仍主动提交 `candidate_revision`，会因当前
  Schema 不再接受该字段而被拒绝；不增加旧协议兼容分支。
- 权威 `PlanRecommendationCapabilityInput` 和 Workflow 内部的 `ReviewResponse` 仍保留
  `candidate_revision`，因为它们需要完成最终状态围栏；删除的是模型侧字段，不是业务状态
  字段。
- 不修改 `WorkflowInteractionContinuation` 的数据库或 JSON 结构。Runtime 从当前
  `pending_interactions` 快照重新解析 revision，避免在 Continuation 中复制一份可能过期的
  revision。
- 不放宽 `ReviewRequest`、`WorkflowInteractionController` 或 TargetPolicy 的版本校验。
- 不修改数据库、不增加迁移、不处理旧数据库兼容。
- 不修改工作流版本、服务版本或 Skill 版本。

## 9. 交接说明

如果任务后续需要继续处理，接手者应按以下顺序操作：

1. 阅读本文“当前状态”和“修改后的调用流程”。
2. 查看：

   ```bash
   git status --short
   git diff -- business/src/business_platform/verticals/insurance/plan_service.py
   ```

3. 重点阅读以下代码：

   - `_ControlledPlanInteraction`
   - `_controlled_plan_interaction()`
   - `_insurance_plan_model_input_schema()`
   - `_insurance_plan_model_input_adapter()`
   - `resolve_target()` 中调用 `_to_workflow_interaction_response()` 的部分

4. 不要把 `candidate_revision` 重新放回 `RespondReviewModelOperation`，也不要只通过 Prompt
   告诉模型 revision。
5. 如果后续日志仍出现 `action_conflict`，先区分：
   - 是否是模型输入转换后仍使用了旧 revision；
   - 是否是模型调用期间真实 Review 已被并发更新；
   - 是否是 Interaction 的 `kind` 或 `review_request` 数据损坏。
6. 只有确认是新的业务需求时，才考虑修改其它模块；不要为了修复本问题修改
   `deer-flow`、`langchain` 或 `langgraph`。

## 10. 当前剩余工作

本次代码任务没有必需的剩余代码工作。后续可以在实际运行日志中确认：

- 新的 Review Tool Schema 是否已经不包含 `candidate_revision`；
- 用户直接回复“接受”时是否能够进入 Workflow，而不再出现
  `target_repair_exhausted`；
- 发生真正并发更新时，系统是否仍按预期安全拒绝旧回答。

以上属于后续运行观察，不在本次任务中通过测试或重新调用模型完成。
