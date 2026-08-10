# 保障检视任务

保障检视是一个版本化工作流，不是接管对话的子 Agent。宿主的主 Agent 始终是唯一
的用户交互控制器，可以暂停本任务、创建其他任务，并在之后恢复执行。

## DAG

```text
收集通用信息 ─┐
收集财务信息 ─┼─> 六维分析 Skill（并行） ─┬─> 客户可见版报告
收集现有保单 ─┘                           └─> 内部诊断版报告
```

该拓扑在 `workflow.py` 中使用 `WorkflowPipeline` 的 `parallel()` 与 `fan_out()`
声明，并在启动期编译为版本 `5` 的静态 `TaskDefinition`。收集、计算和报告 Skill
均引用版本 `5`；本次迁移不注册旧版本，因此历史任务不会由当前实现兼容恢复。步骤 ID
仍保持为 `collect-general`、`analyze-life`、`customer-report` 等稳定值；未来改变它们的
语义或依赖关系时必须发布新的任务版本，而不是修改已发布版本。

每个 Skill 都由 `WorkflowAgent` 为当前 DAG 节点绑定唯一 Tool。根任务业务输入只保存
DRAFT 参数；客户编码保存在 `TaskInstance.subject_id`，全部模块快照由
`TaskMemoryCoordinator` 自动保存到根 `TaskInstance.memory_context`。本工作流明确设置
`WorkflowAgentDefinition.include_memory_context=True`，所以它自己的 LLM 调用能看到
冻结记忆；其它工作流默认关闭，不会因为模块已持久化就自动把它发给模型。

信息收集 Skill 直接由 LLM 在各自 `SkillDefinition.input_model` 生成的 Schema 内整理已有
事实，服务端再运行原始 Pydantic Validator；报告 Skill 也直接由 LLM 依据全部模块、
DRAFT 参数与六维 `dependency_outputs` 生成。六维分析是例外：LLM 只原样传递 DRAFT
参数，Handler 会与可信 `TaskInstance.input_data` 做等值比较，并直接从
`SkillExecutionContext.memory_context` 读取客户档案。完整记忆不经过 Tool arguments，
模型无法提交一份形状正确但内容被改写的档案给计算器。
存在可用客户档案快照时，`calculator.py` 继续负责金额、保单有效性和资料完整性的
确定性判断；客户档案模块未关联或 `available=false` 时，六个维度返回 `UNAVAILABLE`，
但报告仍会依据其它模块生成明确标注资料不足的有限结果。

## DRAFT 场景与报告隔离

`parameters.py` 定义保守、基准、充分三个场景。所有参数都标记为 DRAFT，只是软件
占位值，不是行业标准。用于真实销售前，必须把参数表替换为经过审核、带版本的正式
业务数据。

客户事实绝不使用默认值；金额缺口最小为零，超出部分单独保存为 `surplus`。只有在
测算基准日处于有效状态和有效期限内的保单才计入当前保障。

客户版与内部版使用两份独立的 Pydantic `input_model`，分别生成 LLM Tool Schema 并
执行运行时校验，而不是共用 Python 渲染器或宽松报告对象。客户版 Model 不包含内部
置信度、缺失资料路径或心理画像字段；内部版 Model 要求显式标明“不可外发”。
`WorkflowAgent` 每次只绑定当前报告步骤的唯一 Tool，因此模型无法在客户版步骤调用
内部报告契约。
