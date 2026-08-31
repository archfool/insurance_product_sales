# 保险方案推荐 V14 首轮上下文状态修复

| 项目 | 内容 |
| --- | --- |
| 日期 | `2026-08-28` |
| 状态 | `IMPLEMENTED` |
| 影响范围 | `complete-customer-context`（M5）及三份保险方案推荐 TaskDefinition |
| 旧版本 | V13；不提供兼容注册或旧任务恢复 |
| 新版本 | V14 |

## 故障结论

客户 `00001` 的存量保单 API 请求已经成功，响应中的 `customer_id`、`as_of` 和
`M001/M002/M003` 成员 ID 也已通过 M2 Adapter 校验。故障发生在 M5 首次执行：
`initial_customer_context_state()` 构造 `CustomerContextCompletionState` 时遗漏必填字段
`completed_rounds`，所以在模型结果处理前就被 Pydantic 拒绝。

这不是 Mock 保单 ID 或正式客户档案 ID 的冲突。两边应继续使用同一套成员 ID；本修复不修改
Mock 接口数据，也不修改客户档案。

## 修复决定

- 在首轮状态构造处显式设置 `completed_rounds=0`；收到并成功应用回答后，仍由现有规则推进到
  对应的 `round_number`。
- 将主 Workflow、两个 child Workflow、Skill、Evaluator、Prompt 和 Mapper 统一断代到 V14。
- 将根输入合同命名为 `PlanRecommendationTaskInputV14`，并移除 V13 的运行时注册入口。
- 保持 Service/Capability `9` 和 TargetPolicy `7` 不变，因为本次没有改变服务公共动作合同或
  目标选择规则。

## 未执行事项

按开发者要求，本次没有新增或修改测试代码，也没有运行测试、测试收集、真实 Workflow、LLM、
数据库、网络或 Mock HTTP 联调。
