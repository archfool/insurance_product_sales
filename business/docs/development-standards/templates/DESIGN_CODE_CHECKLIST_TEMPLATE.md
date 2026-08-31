# `<TaskDefinition 名称和版本>` 设计—代码核对表

> 本表用于核对已经批准的工作流蓝图与实际代码，不是客户报告、测试报告、业务验收报告或新的
> 运行时组件。必须逐项填写实际证据，不能只写“已实现”。

## 1. 核对身份

| 项目 | 内容 |
| --- | --- |
| service_id | `<service_id>` |
| `SERVICE_DESIGN.md` | `<相对路径 + revision>` |
| 工作流蓝图 | `<相对路径>` |
| approved blueprint revision | `<revision>` |
| source index revision | `<不存在时写不适用>` |
| TaskDefinition | `<namespace/name/version>` |
| 实现 commit/PR | `<标识；本地未提交时说明>` |
| 核对日期 | `<YYYY-MM-DD>` |
| 核对者 | `<可识别名称；不记录角色>` |

## 2. 总体结论

| 项目 | 结论 |
| --- | --- |
| 蓝图与代码是否一致 | `<是/否/存在已批准例外>` |
| blocking 偏差数量 | `<0 才能完成>` |
| resolved 偏差数量 | `<数量>` |
| approved_exception 数量 | `<数量>` |
| 是否需要更新工作流蓝图 | `<是/否>` |
| 是否需要新的 TaskDefinition version | `<是/否 + 原因>` |

## 3. Service 设计对照

| `SERVICE_DESIGN.md` 规则 | 代码位置或对象 | 实际实现 | 结果 | 备注 |
| --- | --- | --- | --- | --- |
| `<服务职责/Capability/主体/TargetPolicy/Invocation 规则>` | `<path:symbol>` | `<实际行为>` | `<match/resolved/approved_exception/blocking>` | `<证据>` |

只核对与本 TaskDefinition 或其启动 Capability 相关的服务层规则，不在这里复制整份
`SERVICE_DESIGN.md`。

## 4. Workflow 身份与版本对照

| 蓝图字段 | 蓝图值 | 代码对象/位置 | 代码值 | 结果 |
| --- | --- | --- | --- | --- |
| namespace | `<值>` | `<path:symbol>` | `<值>` | `<结果>` |
| name | `<值>` | `<path:symbol>` | `<值>` | `<结果>` |
| version | `<值>` | `<path:symbol>` | `<值>` | `<结果>` |
| requires_subject | `<值>` | `<path:symbol>` | `<值>` | `<结果>` |
| input_model | `<Model>` | `<path:symbol>` | `<Model>` | `<结果>` |
| result_step/result_model | `<值>` | `<path:symbol>` | `<值>` | `<结果>` |
| WorkflowAgent/记忆/预算 | `<摘要>` | `<path:symbol>` | `<实际>` | `<结果>` |

## 5. DAG 拓扑对照

| 蓝图 Step ID | 代码位置 | kind | 蓝图直接依赖 | 代码 depends_on | 蓝图目标/版本 | 代码目标/版本 | 结果 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `<step-id>` | `<path:line/symbol>` | `<kind>` | `<depends_on>` | `<depends_on>` | `<target>` | `<target>` | `<match/...>` |

检查结论：

- [ ] 代码 Step 集合与蓝图第 8 节正式拓扑表一致；
- [ ] 没有代码额外增加或遗漏 Step；
- [ ] 所有直接依赖一致；
- [ ] 并行、Dispatch 和 Subworkflow 结构一致；
- [ ] 稳定 Step ID 没有因为实现方便而更名。

## 6. 输入输出合同对照

| 蓝图合同 | Pydantic Model | 代码位置 | Runtime 校验/转换位置 | 字段和不变量差异 | 结果 |
| --- | --- | --- | --- | --- | --- |
| `<Workflow/Node input/output>` | `<Model>` | `<path:symbol>` | `<path:symbol>` | `<无或说明>` | `<结果>` |

重点检查：

- [ ] 模型输入是封闭强类型合同；
- [ ] Runtime 字段没有暴露给模型；
- [ ] Handler 派生字段没有让模型重复填写；
- [ ] 每个活动 Skill 有正式 `output_model`；
- [ ] 输出合同失败没有进入模型参数修正或自动重放 Handler。

## 7. Node 行为对照

| Node/蓝图规则 | 代码位置或对象 | 蓝图责任分配 | 实际责任分配 | 实际处理 | 结果 |
| --- | --- | --- | --- | --- | --- |
| `<NODE-xx / 规则>` | `<path:symbol>` | `<AI/Handler/Runtime/人类>` | `<实际>` | `<实际步骤>` | `<结果>` |

## 8. Prompt 设计合同对照

> 不复制完整 Prompt，只核对设计合同和代码实现。

| Workflow/Node/Service Prompt | 蓝图中的职责 | 代码位置 | 实际职责 | 事实边界是否一致 | 禁止事项是否落实 | 示例是否与 Schema 一致 | 结果 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `<名称>` | `<摘要>` | `<path:symbol>` | `<摘要>` | `<是/否>` | `<是/否>` | `<是/否>` | `<结果>` |

检查：

- [ ] 蓝图没有复制完整实现 Prompt；
- [ ] Prompt、description、Model 和示例使用相同字段；
- [ ] Prompt 没有代替 Runtime 权限、状态、幂等或副作用校验；
- [ ] AI 没有获得蓝图未批准的自由发挥空间。

## 9. Dispatch 对照

> 没有 Dispatch 时写“不适用”。

| Dispatch Step | 候选与版本 | selector | Rule | confirmation | 歧义处理 | 代码位置 | 结果 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `<step>` | `<候选>` | `<值>` | `<实际>` | `<值>` | `<实际>` | `<path:symbol>` | `<结果>` |

## 10. Subworkflow 对照

> 没有 Subworkflow 时写“不适用”。

| 调用 Step | child 精确目标 | handoff mode | Mapper/LLM 职责 | parent→child 字段 | child 校验 | 代码位置 | 结果 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `<step>` | `<namespace/name/version>` | `<MAPPER/LLM>` | `<实际>` | `<映射>` | `<Model/边界>` | `<path:symbol>` | `<结果>` |

## 11. Interaction 对照

> 没有 Interaction 时写“不适用”。

| Interaction | 类型 | 创建位置 | 展示和回答合同 | Continuation/ID 约束 | 接受/拒绝/旧回答行为 | 结果 |
| --- | --- | --- | --- | --- | --- | --- |
| `<ID>` | `<Input/Confirmation/Review/Selection>` | `<path:symbol>` | `<实际>` | `<实际>` | `<实际>` | `<结果>` |

## 12. Convergence 对照

> 没有 Convergence 时写“不适用”。

| Convergence | scope | Producer/Candidate | Evaluator/rubric | feedback | budgets | 耗尽/人工升级 | 代码位置 | 结果 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `<ID>` | `<NODE/WORKFLOW>` | `<实际>` | `<实际>` | `<实际>` | `<实际>` | `<实际>` | `<path:symbol>` | `<结果>` |

## 13. 主体、记忆、字段所有权和服务边界

| 蓝图规则 | 代码位置 | 实际实现 | 结果 |
| --- | --- | --- | --- |
| `<主体创建前绑定/不可变/记忆快照/字段所有权等>` | `<path:symbol>` | `<实际>` | `<结果>` |

## 14. 副作用、幂等、并发、失败与恢复

| 蓝图规则 | 代码位置或证据 | 实际实现 | 执行前/后边界 | 恢复或只读对账 | 结果 |
| --- | --- | --- | --- | --- | --- |
| `<规则>` | `<path:symbol>` | `<实际>` | `<边界>` | `<方式>` | `<结果>` |

检查：

- [ ] SideEffectLevel 与蓝图一致；
- [ ] 写操作具有幂等、租约、版本或 effect ledger 边界；
- [ ] Handler 开始后的异常不会自动重复执行；
- [ ] WorkflowFailure 根因按任务树传播；
- [ ] warning、Interaction、取消和 hard failure 没有被混为一类。

## 15. AI 新增与待确认事项落实情况

| ID | 开发者结论 | 蓝图落点 | 代码位置 | 实际落实 | 结果 |
| --- | --- | --- | --- | --- | --- |
| `<ASM/PROP/CONFLICT/Q/DERIVED>` | `<accepted/rejected>` | `<章节>` | `<path:symbol/不适用>` | `<说明>` | `<结果>` |

## 16. 偏差清单

偏差状态只允许：

- `resolved`：代码或蓝图已经修正；
- `approved_exception`：开发者明确批准，并记录原因；
- `blocking`：不能结束实现或交付。

| DEV-ID | 偏差 | 影响范围 | 原因 | 状态 | 处理方式 | 开发者确认 | 关联 revision/代码 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `DEV-001` | `<偏差>` | `<范围>` | `<原因>` | `<resolved/approved_exception/blocking>` | `<处理>` | `<确认>` | `<证据>` |

## 17. 最终核对结论

- [ ] `blocking` 偏差为零；
- [ ] 所有 `approved_exception` 都有开发者明确确认；
- [ ] 代码未静默改变已批准蓝图；
- [ ] 如设计发生变化，已经形成新 blueprint revision 并重新批准；
- [ ] 工作流蓝图状态可以更新为 `IMPLEMENTED`。

最终说明：`<核对结果和仍需关注的非阻塞事项>`
