# 教学 Capability 最终结果投影修复：进度与交接

## 1. 目的

修复教学 Workflow 已完成、归档和 `finish-article` 均已执行后，垂直服务仍因
`TutorialGuidanceCapabilityOutput` 校验失败而向上层报告错误的问题。

## 2. 根因

`TaskInstance.output_data` 是按步骤 ID 保存的整张 DAG 输出表；
`TutorialGuidanceCapabilityOutput.output_data` 则只接受 `ArticleOutputInput`，正式形状为
`{"article": "..."}`。原 `_task_output()` 把整张 `task.output_data` 直接传入最终文章字段，
导致根字段 `article` 缺失，并把每个步骤 ID 都判定为额外字段。

`backend/debug.log` 第 14083 行是执行已经提交后的第一次输出校验失败；第 14084 行是只读故障
对账再次经过同一错误投影，因此不是第二个独立问题。日志中的任务是 V3，本问题不由 V4
强类型审阅结果引入，但未修复时也会影响新的 V4 任务。

## 3. 修复边界

1. 未完成任务继续不返回最终文章；
2. 完成任务只读取 `task.output_data["finish-article"]`；
3. 在进入 Capability 输出前再次用 `ArticleOutputInput` 校验；
4. 缺少正式结果时明确报告任务 ID 和当前步骤键；
5. 执行返回和 `workflow_state_probe` 继续共用 `_task_output()`，一次修复两个路径；
6. 不修改 Workflow DAG、模型 Prompt、DeerFlow、LangChain 或 LangGraph。

## 4. 实施进度

| 步骤 | 内容 | 状态 | 记录 |
| --- | --- | --- | --- |
| 1 | 复核日志、输出 Model 和任务快照语义 | 已完成 | 2026-08-14：确认整张 DAG 输出被错误传给单篇文章合同 |
| 2 | 修改 `_task_output()` 的完成态投影 | 已完成 | 2026-08-14：完成态只读取 `finish-article` 并用 `ArticleOutputInput` 复核；缺失时输出任务和步骤信息 |
| 3 | 增加定向回归测试 | 已完成 | 2026-08-14：覆盖整张 DAG 表只投影最终步骤，以及完成态缺失最终步骤的明确报错 |
| 4 | 执行格式、静态检查和定向测试 | 已完成 | 2026-08-14：Ruff、Catalog/Schema 装配、diff 检查和 5 个相关测试全部通过 |

## 5. 代码位置

- 修复位置：`business/src/business_platform/verticals/tutorial/vertical_service.py`
- 回归测试：`business/tests/test_tutorial_vertical_service_output.py`

## 6. 验证结果与交接结论

本修复已经完成，没有遗留编码步骤。已执行：

```text
backend/.venv/bin/ruff check <修复代码与回归测试>
结果：All checks passed!

PYTHONPATH=business/src:backend/packages/harness:backend \
  backend/.venv/bin/pytest -q \
  business/tests/test_tutorial_vertical_service_output.py \
  business/tests/test_tutorial_confirmation_prompt.py
结果：5 passed

build_tutorial_catalog() 与 TutorialGuidanceCapabilityOutput.model_json_schema()
结果：Catalog 装配成功；output_data 继续严格引用 ArticleOutputInput。

git diff --check -- <本任务相关文件>
结果：通过。
```

原日志任务是 V3，且已采用断代策略，不保证在只注册 V4 的新进程中恢复；修复的代码路径同时
适用于新的 V4 任务。对于曾出现第 14083/14084 行错误的任务，不应仅凭上层错误再次启动写作
流程，因为日志已显示其 Workflow 写入和归档已经提交。
