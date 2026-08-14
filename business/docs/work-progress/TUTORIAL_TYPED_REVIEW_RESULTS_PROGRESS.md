# 教学工作流专用强类型审阅结果：方案、进度和交接

## 1. 文档用途

本文记录 `tutorial-review-clarity` 与 `tutorial-review-style` 从通用
`TextOutputInput(content: str)` 迁移到专用强类型结果的原因、冻结方案、实施步骤和验证结果。
如果开发中途被打断，接手者应先看第 6 节进度表，再按第 7 节定位代码，不要重新扩大本次范围。

## 2. 问题与证据

`backend/debug.log` 第 14058 行记录了一次真实坏例：`tutorial-review-style` 本应输出风格审阅
意见，模型却把一篇重写后的文章放入 `skill_input.content`。那次调用同时存在 JSON 大括号
错误，所以在 Handler 前被拦截；但即使 JSON 语法正确，原来的 `TextOutputInput` 也只能证明
`content` 是字符串，不能区分“审阅意见”和“重写文章”。

`tutorial-review-clarity` 与 `tutorial-review-style` 当前共用一个宽泛合同：

```text
TextOutputInput
└─ content: str
```

下游 `confirm-article` 再按 `review-clarity.content`、`review-style.content` 读取并拼接。这使
每项审阅的维度、结论、是否需要修订和具体问题都只能藏在自由文本里，运行时无法验证。

## 3. 本次目标

只实施用户指定的优化：

1. `tutorial-review-clarity` 使用专属 `ClarityReviewResult`；
2. `tutorial-review-style` 使用专属 `StyleReviewResult`；
3. 两项结果都使用封闭 Pydantic Model，未知字段必须拒绝；
4. 具体问题使用类型化列表，区分原文位置、问题和修改建议；
5. 下游保留完整结构化结果，并由 Python 确定性渲染为用户可读文本；
6. 不再通过通用 `content` 判断一段文本是否属于审阅意见。

## 4. 明确不做

- 不更换模型；
- 不调整 temperature；
- 不开启 Provider strict Tool Schema；
- 不修改 WorkflowAgent 公共修正循环；
- 不修改 DeerFlow、LangChain 或 LangGraph；
- 不把本文扩展成通用长文本拆分方案；
- 不用模型自报字段代替 Python 能确定计算的文章字符数。

## 5. 冻结设计

### 5.1 两个专用结果

`ClarityReviewResult` 只表达结构、论证和可理解性；`StyleReviewResult` 只表达语言、节奏、语气
和可读性。它们分别拥有不同字段，不通过一个带 `review_type` 的大联合让模型自行选择维度。

两个结果共同保留：

- `overall_assessment`：该维度的总评；
- `writing_requirements_assessment`：对用户明确写作要求的核对说明；
- `meets_writing_requirements`：有限布尔结论；
- `needs_revision`：是否建议修改；
- `issues`：类型化问题列表。

问题项分别使用 `ClarityReviewIssue` 和 `StyleReviewIssue`。即使初版字段相同，也不共用一个
通用 `ReviewIssue`，避免以后一个维度增加专属信息时再次形成含义模糊的公共合同。

### 5.2 下游消费

`confirm-article` 不直接读取任意字典，也不假设上游一定正确。它应再次使用对应 Model 校验
依赖输出，然后：

1. 把完整结构保存进 `ArticleConfirmationOutput`；
2. 用 Python 按固定标题和字段顺序渲染两份审阅；
3. 在 `ConfirmationRequest.prompt` 中完整展示渲染结果；
4. 不让 LLM 再总结、改写或决定哪些问题值得展示。

### 5.3 版本

这是模型可见 Skill 输入、正式 Skill 输出和任务快照结构的断代变化，因此将
`TUTORIAL_VERSION` 从 `3` 升为 `4`，不注册旧版本别名，也不恢复运行中的 V3 教学任务。

## 6. 实施步骤和进度

| 步骤 | 内容 | 状态 | 完成记录 |
| --- | --- | --- | --- |
| 1 | 完整阅读 Tool 调用可靠性开发指南，冻结范围并创建本文 | 已完成 | 2026-08-14：确认只实施专用强类型审阅结果，不实施模型、Provider 或公共 Runtime 调整 |
| 2 | 定义 Clarity/Style 专用结果与问题模型，升级教学版本 | 已完成 | 2026-08-14：新增四个封闭 Model，`ArticleConfirmationOutput` 改存结构化结果，`TUTORIAL_VERSION` 升为 V4 |
| 3 | 修改 Skill 注册和 `confirm-article` 的结构化消费、确定性渲染 | 已完成 | 2026-08-14：两个 Skill 已分别绑定专用输入/输出合同；确认 Handler 再校验并用 Python 完整渲染 |
| 4 | 更新相关测试、长期开发规范和教学说明 | 已完成 | 2026-08-14：定向测试改为构造专用结果并验证完整渲染；开发指南升级为 V2.1；教学对话说明同步新合同 |
| 5 | 执行定向格式、静态检查和相关测试并完成交接 | 已完成 | 2026-08-14：Ruff、Catalog 装配、diff 检查和定向测试全部通过，3 个测试通过 |

## 7. 代码定位

- 领域 Model、Skill 注册、确认 Handler 和 DAG：
  `business/src/business_platform/verticals/tutorial/workflow.py`
- 教学任务版本：
  `business/src/business_platform/verticals/tutorial/constants.py`
- 确认内容测试：
  `business/tests/test_tutorial_confirmation_prompt.py`
- 长期 Tool 规范：
  `business/docs/development-standards/TOOL_CALL_RELIABILITY_GUIDE.md`

## 8. 当前交接结论

本任务已经完成，没有遗留编码步骤：

- `tutorial-review-clarity` 只接受并产出 `ClarityReviewResult`；
- `tutorial-review-style` 只接受并产出 `StyleReviewResult`；
- `confirm-article` 会再次类型校验两项依赖，持久化完整结构，并由 Python 确定性展示；
- 教学 Workflow 已升级到 V4，不注册 V3 兼容入口；
- 长期开发规范已记录“语义不同的审阅步骤不能共用 `content: str`”；
- 定向测试既验证完整展示，也验证两个新 Model 都拒绝旧的 `{content: ...}` 合同。

### 8.1 已执行检查

```text
backend/.venv/bin/ruff check ...
结果：All checks passed!

PYTHONPATH=business/src:backend/packages/harness:backend \
  backend/.venv/bin/python -c "... build_tutorial_catalog() ..."
结果：WorkflowCatalog 装配成功，两个 Result Schema 字段符合预期。

PYTHONPATH=business/src:backend/packages/harness:backend \
  backend/.venv/bin/pytest -q business/tests/test_tutorial_confirmation_prompt.py
结果：3 passed

git diff --check -- <本任务相关文件>
结果：通过，无空白错误。
```

接手者不要恢复 `content: str`，也不要因为本次结果类型调整而顺带修改模型、Provider、
WorkflowAgent 公共修正机制、DeerFlow、LangChain 或 LangGraph。
