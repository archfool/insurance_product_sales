# 保险领域 Pydantic 对象访问修复与审计：进度和交接

## 1. 文档用途

本文记录保险方案服务把 Pydantic Model 当成 `dict` 使用所造成的真实故障、修复方案、
`verticals/insurance` 同类代码审计范围和实施进度。如果工作中断，接手者应从第 6 节继续，
不要重新扩大到用户明确排除的 `coverage_review`。

## 2. 真实故障

`backend/debug.log` 第 14099 行记录：保险方案 V8 已创建任务
`cde508ff-4c7d-4482-b1bc-963600afa753`，并在 `review-profile-draft` 生成真实
`PlanReviewInteractionView` 后进入 `WAITING_REVIEW`。执行后状态探针却运行：

```python
item["interaction_id"]
```

`PlanReviewInteractionView` 是 Pydantic Model，只支持 `item.interaction_id` 属性访问，因此抛出：

```text
TypeError: 'PlanReviewInteractionView' object is not subscriptable
```

第 14100 行是 Runtime 再次调用同一探针进行只读对账，因同一代码再次失败，不是第二个独立
Bug。日志同时表明 `side_effect_state=committed`，不能把这次故障误判成“Workflow 未启动”。

## 3. 修复原则

1. Pydantic Model 使用属性访问，例如 `item.interaction_id`；
2. 只有边界上明确保存为 JSON `dict` 的数据才使用 `item["..."]` 或 `item.get(...)`；
3. 不通过给 Pydantic Model 增加 `__getitem__` 做伪兼容；
4. 不把已经类型化的 Interaction 再转回字典，只为沿用旧访问方式；
5. 同时核对执行返回、状态指纹、动态 Schema 投影、TargetPolicy 和故障探针，避免只修一条路径；
6. 按用户要求，不修改 DeerFlow、LangChain、LangGraph，不做代码或数据库前后版本兼容。

审计中还发现了相反方向、但属于同一类型边界的错误：完成态的
`PlanRecommendationCapabilityOutput.output_data` 要求 `FinalPlanReportOutput`，原代码却把
整张 `TaskInstance.output_data` DAG 字典传进去。本次同时把正式结果来源固定为
`PLAN_RECOMMENDATION_RESULT_STEP_ID="assemble-final-plan"`，避免问题延迟到最终完成态才出现。

## 4. 审计范围

纳入：

- `business/src/business_platform/verticals/insurance/*.py`；
- `business/src/business_platform/verticals/insurance/plan_recommendation/**/*.py`；
- 该目录后续发现的其它 Python 模块。

明确排除：

- `business/src/business_platform/verticals/insurance/coverage_review/**`。

审计方法：

1. 搜索字符串键下标 `value["field"]`；
2. 搜索 `.get("field")`；
3. 回溯每个变量来源、类型注解和构造位置；
4. 区分 Pydantic Model、Workflow 持久化 JSON、Schema 字典、普通索引和映射；
5. 只修改能由类型来源证明的错误，不机械替换合法字典访问。

## 5. 已知合法字典场景

下列场景通常应保留字典访问，但仍需逐项核对：

- `context.input_data`、`context.dependency_outputs`、`context.candidate` 等 Workflow JSON 快照；
- `ServiceCapabilityRun.output_data` 等已经序列化的服务结果；
- `model_json_schema()` 返回的 JSON Schema；
- Handler 为下游组装的普通业务字典；
- 以 ID 为键的普通 Python 索引。

## 6. 实施步骤和进度

| 步骤 | 内容 | 状态 | 完成记录 |
| --- | --- | --- | --- |
| 1 | 核对日志、真实对象类型与错误调用链，创建本文 | 已完成 | 2026-08-14：确认 `PlanReviewInteractionView` 被错误地下标访问 |
| 2 | 修复 `probe_workflow_state()` 的已知错误并添加中文注释 | 已完成 | 2026-08-14：改为 `item.interaction_id`，并说明执行返回与故障对账为何必须使用强类型属性 |
| 3 | 全量审计保险领域字符串下标和 `.get()`，排除 `coverage_review` | 已完成 | 2026-08-14：逐项回溯 Pydantic Model、Workflow JSON、Run 快照、Schema 字典和普通索引的来源 |
| 4 | 修复审计确认的其它同类问题 | 已完成 | 2026-08-14：发现并修复完成态整张 DAG 字典误传给 `FinalPlanReportOutput`，其它候选均确认是合法字典或索引访问 |
| 5 | 执行格式和静态检查，完成交接 | 已完成 | 2026-08-14：Ruff 与 `git diff --check` 通过；按用户要求未添加、未修改测试，也未运行测试 |

## 7. 当前交接结论

本任务已经完成，没有遗留编码步骤。两处确认问题均已修复，格式与静态检查通过。接手者不要
把已经确认的 JSON 字典访问改成属性访问，也不要进入 `coverage_review`。

## 8. 审计结果明细

### 8.1 已修复

1. `plan_service.py::probe_workflow_state()`：
   `output.pending_interactions` 是 `tuple[PlanInteractionView, ...]`，原代码错误使用
   `item["interaction_id"]`，已改为 `item.interaction_id`。
2. `plan_service.py::_task_output()`：
   `TaskInstance.output_data` 是整张 DAG 输出表，不能直接作为
   `FinalPlanReportOutput`。完成态现只读取 `PLAN_RECOMMENDATION_RESULT_STEP_ID` 对应输出，
   并再次执行正式 Model 校验。

### 8.2 已核对并保留

- `plan_service.py::_snapshot_pending_interaction_ids()` 和动态 Schema 投影读取的是已经写入
  `ServiceCapabilityRun.output_data` 的 JSON，因此其中的 `item.get(...)`、
  `item["interaction_id"]` 是合法字典访问；
- `plan_service.py` 对 `$defs`、`properties`、`$ref` 的访问对象来自
  `model_json_schema()`，属于 JSON Schema 字典；
- `plan_recommendation/workflow.py` 的 `context.input_data`、`dependency_outputs`、
  `candidate`、`previous_candidate` 和 `StepExecution.output` 都是 Workflow 持久化 JSON；
- `ProfileBusinessFieldChange` 等 Pydantic Model 均先用 `model_dump()` 转为字典后，才读取
  `change_data["value"]`；其它成员、保单、预算、分配和产品 Model 使用属性访问；
- `service.py` 的 `input_data` 是启动任务时新建的普通字典；
- `customer_profile_service.py` 的 `context.capability_input` 是 Capability 边界映射，正式
  Handler 随后仍会用对应 Pydantic Model 校验；
- `profile.py` 的 `evidence`、各类 `by_id`/`by_dimension` 对象是显式普通索引；
- `adapters.py`、`mock_data.py`、`models.py` 和包导出文件中未发现 Pydantic Model 被当成
  字典访问的问题。

以上审计没有进入 `coverage_review`，也没有修改其中任何文件。

## 9. 已执行检查

```text
backend/.venv/bin/ruff format \
  business/src/business_platform/verticals/insurance/plan_service.py \
  business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py \
  business/src/business_platform/verticals/insurance/plan_recommendation/__init__.py
结果：3 files left unchanged

backend/.venv/bin/ruff check <上述三个文件>
结果：All checks passed!

git diff --check -- <本任务相关代码与交接文档>
结果：通过。
```

根据用户明确要求，本任务没有添加或修改测试代码，也没有运行任何测试。
