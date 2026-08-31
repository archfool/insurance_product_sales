---
service_design_schema_version: "0.9"
service_design_revision: "0.7"
status: "IMPLEMENTED"
service_id: "insurance.plan-recommendation"
service_version: "10"
created_at: "2026-08-26"
updated_at: "2026-08-31"
implementation_paths:
  - "business/pyproject.toml"
  - "config.example.yaml"
  - "business/src/business_platform/configuration.py"
  - "business/src/business_platform/integrations/http/"
  - "business/src/business_platform/integrations/deerflow/configuration.py"
  - "business/src/business_platform/integrations/deerflow/extension.py"
  - "business/src/business_platform/integrations/deerflow/runtime.py"
  - "business/src/business_platform/verticals/insurance/plan_service.py"
  - "business/src/business_platform/verticals/insurance/service.py"
  - "business/src/business_platform/verticals/insurance/models.py"
  - "business/src/business_platform/verticals/insurance/plan_recommendation/existing_policy_api.py"
  - "business/src/business_platform/verticals/insurance/plan_recommendation/models.py"
  - "business/src/business_platform/verticals/insurance/plan_recommendation/model_context.py"
  - "business/src/business_platform/verticals/insurance/plan_recommendation/rules.py"
  - "business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py"
---

# 保险方案推荐服务设计

> 本文是 `insurance.plan-recommendation` 服务层设计的唯一正式定义处。具体 DAG、Node、字段合同和
> Convergence 分别写在三个 TaskDefinition 的工作流蓝图中。

## 1. 一页摘要

| 项目 | 内容 |
| --- | --- |
| 服务解决的问题 | 帮助保险销售人员为指定客户整理上下文、形成并调整保险方案，最后得到可讲、可继续跟进的正式交付物 |
| 接受的主要请求 | 启动新方案、回答待答项、查看状态和待答项、推进、暂停、恢复、取消 |
| 业务主体 | `customer`；由 `start.customer_id` 解析并在创建 TaskInstance 前固定 |
| Primary Capability | `insurance.plan-recommendation.primary@10` |
| TaskDefinition 数量 | 3：主 Workflow、客观方案 Subworkflow、主观调整 Subworkflow |
| 写操作或不可逆操作 | 只写 Workflow/Service 的内部任务状态和快照；不写客户档案或保险方案业务数据库 |
| 当前阻塞问题 | 0；存量保单 API 已有可联调的 `SRC-003` Mock 合同；V15 产品快照由本地临时目录确定性生成，真实产品/报价 API 仍是以后事项 |
| AI 新增与待确认事项 | 2：`ASM-SVC-001`、`ASM-SVC-002`，均已由开发者接受 |
| 相比上一 revision 的变化 | V15 增加每个 AI Node 的封闭 `node_context` 投影；O3 改为本地目录确定性产品快照；M9 产品解释按 `plan_line_id` 关联；Service/Capability 和三份 TaskDefinition 升级到新版本 |

## 2. 服务职责范围

### 2.1 负责什么

- 接收保险销售人员为指定客户制定保险方案的请求；
- 创建并管理一个主体固定的 ServiceInvocation 和 Primary Run；
- 读取正式客户档案和存量保单快照，展示差异并收集确认；
- 在最多三轮追问中补全本次任务的关键客户上下文；
- 调用客观方案和主观调整两个完整 Subworkflow；
- 返回最终保险方案、S07 讲解话术、M03 假设账本和 M04 下一步行动建议；
- 管理真实 Workflow Interaction、暂停、恢复、取消和失败传播。

### 2.2 明确不负责什么

- 不自动修改正式客户档案；
- 不把临时保险方案写入业务数据库；
- 不退保、换保或替换存量保单，当前只做加保；
- 不给出正式核保结论，只给“初步可投性判断”；
- 不执行投保、支付、承保、保全或理赔操作；
- 不恢复或转换 v14、v13、v12 及更早版本的 Task、Run、Step、Model 或数据库数据；
- 不处理已停用的“保障检视”服务；
- 不在本文定义代码测试和业务验收。

### 2.3 触发和拒绝条件

| 场景 | 是否属于本服务 | 判定依据 | 处理方式 |
| --- | --- | --- | --- |
| 为明确客户新做保险方案 | 是 | 销售人员原话和 `customer_id` | `start` 新建 Invocation 和 Primary Run |
| 回答刚展示的档案、问题或方案 Review | 是 | 可信 Continuation 和真实 PENDING Interaction | `respond` 投递到真实 Interaction |
| 查看方案状态或待答项 | 是 | 当前服务实例和 Run | `status` / `interactions` |
| 修改已经确认的客户事实、主题或预算 | 当前 Stage 4 不属于可执行调整 | 已确认上下文快照 | 拒绝本次修改；如需改变，启动新任务 |
| 明确要求把 `customer_type` 或 `focus_topic` 写回正式档案 | 不由本 Workflow 写入 | 销售人员明确写回意图 | 交给客户档案服务的公开写入流程 |
| 执行投保或保单保全 | 否 | 外部业务操作 | 转交其它服务或人工流程 |
| 保障检视 | 否 | 已停用服务范围 | 不恢复旧入口 |

## 3. 服务入口和 Lead Agent 边界

| 项目 | 设计 |
| --- | --- |
| Lead Agent 可见 Gateway Tool | 仍只暴露一个保险方案推荐垂直服务 Tool |
| Lead Agent 负责 | 理解销售人员是否要进入本服务，并把销售人员的原始请求交给 ServiceAgent |
| Lead Agent 禁止 | 组装完整客户档案或保险方案、猜 customer_id、直接调用 Workflow Node、替销售人员确认 |
| ServiceAgent 负责 | 在服务内选择唯一 Primary Capability 的合法 action，并按受控 Schema 回答 Interaction |
| ServiceAgent 禁止 | 直接设计方案、猜 Invocation/Run/Interaction ID、绕过 TargetPolicy、把普通正文当成功结果 |

## 4. 主体、身份和服务实例

| 项目 | 设计 |
| --- | --- |
| 主体类型 | `customer` |
| 主体从哪里解析 | 已通过定义版本 `10` 的 `PlanRecommendationCapabilityInput` 校验的 `start.customer_id` |
| 何时必须确定 | 创建 ServiceInvocation 和根 TaskInstance 之前 |
| 是否允许后续更换 | 禁止；后续 action 从真实 Invocation/Run 取回原主体 |
| owner/scope 来源 | Runtime 可信上下文，不允许模型填写 |
| ServiceInvocation 创建条件 | 只有合法 `start` 且该客户没有冲突的未完成方案时创建 |
| 同主体多实例处理 | 同一客户有未完成方案时不重复 start；需要选择时返回受控 Selection |
| 不同主体并行 | 允许，不因当前焦点属于另一客户就阻止新客户 start |
| 焦点的用途和限制 | 只帮助导航；不能授予主体权限或替代 TargetPolicy |

## 5. Service Capability 目录

| Capability ID/版本 | 销售人员目的 | Handler / Workflow | 输入 Model | 输出 Model | TargetPolicy | CompletionPolicy | 副作用 | 可用状态 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `insurance.plan-recommendation.primary@10` | 启动或操作完整方案任务 | `WORKFLOW` → `insurance/insurance-plan-recommendation/15` | `PlanRecommendationCapabilityInput`（定义版本 `10`） | `PlanRecommendationCapabilityOutput`（定义版本 `10`，最终产品解释保留 `plan_line_id`） | `insurance-plan-workflow-action-target-v7` | `RETURN_IMMEDIATELY` | `WRITE`，只指 Service/Workflow 状态 | 根据 action、Invocation、Run、Interaction 和 TaskStatus 确定 |

### 5.1 Capability 选择规则

- `start` 必须携带销售人员明确提供或确认的 `customer_id`；
- 销售人员正在回答刚展示的待答项时只能先执行 `respond`；
- `respond` 的 `interaction_id`、回答类型和候选值由可信 Continuation 收窄；
- `status` 和 `interactions` 只读取真实状态；
- 没有待答项且 Task 状态允许时才可 `advance`；
- `suspend`、`resume`、`cancel` 必须通过 TargetPolicy 和最新状态复核；
- ServiceAgent 永远看不到内部 Node 级 Tool。

### 5.2 同步执行和当前超时配置

同步执行方式从 v14 沿用到 v15。开发者于 2026-08-27 重新开始超时专项工作，先要求 Capability
公共默认值使用 `None`，随后又明确改回 300 秒。`None` 仍是合法的显式配置，表示不在
Service Capability 执行器这一层设置 Handler 总时限。本服务继续显式配置 300 秒，用代码直接
表达该服务希望保留有限总时限的设计意图。

- 第一版采用同步执行：一次 Primary Capability 调用持续推进 Workflow，直到进入稳定等待状态或
  `COMPLETED`、`FAILED`、`CANCELLED` 等终态，再把真实状态返回给销售人员；
- `SkillDefinition.agent_timeout_seconds` 的公共默认值是 `180` 秒。它是一次
  `WorkflowAgent.prepare_step()` 的总预算，包含首次模型调用和有界 Tool 协议修正，不是“每次
  模型请求各有 180 秒”；
- `SkillDefinition.handler_timeout_seconds` 的公共默认值是 `120` 秒。这个预算只在模型
  已产生合法 `EXECUTE` 决定后开始计时；
- `ServiceCapabilityDefinition.execution_timeout_seconds` 的公共默认值是 `300` 秒。具体
  Capability 可以显式配置其它正数，也可以显式配置 `None` 来取消这一层的总时限；本服务
  Primary Capability 显式配置为 `300` 秒；
- 本服务的 `300` 秒从 Runtime 即将调用 Primary Capability Handler 时开始，到 Handler 返回
  `ServiceCapabilityExecutionResult` 时结束。它包含这一次 `start`、`respond` 或 `advance`
  对 Workflow 的实际推进，但不包含此前的 ServiceAgent 选能力、TargetPolicy、取得 Invocation
  租约，也不包含 Handler 返回后的结果复核、Receipt 提交和跨轮等待销售人员回答；
- 显式配置 `None` 只取消 Capability 执行器这一层的倒计时，不会自动取消模型 Provider、
  Workflow Node、外部 API、服务租约、反向代理或客户端连接各自的时限；
- 模型客户端如果配置了针对临时网络或 Provider 错误的技术重试，这些尝试仍必须全部发生在
  `agent_timeout_seconds=180` 的总预算内。Tool 参数或协议不合法时的有界修正是另一种机制，不等于
  网络超时重试；`WorkflowAgent` 本身也不在模型客户端之外再加一层网络超时重试。模型客户端的
  技术重试耗尽后，或者 180 秒总预算先耗尽时，本次 Step 直接形成强类型 `WorkflowFailure`，不再
  从头自动重跑 Workflow；
- Handler 的 120 秒预算耗尽后同样使任务失败，不自动重放 Handler；
- M2 的 HTTP API 使用 `config.yaml` 中单独的 `timeout_seconds`，第一版默认 30 秒。它位于
  `handler_timeout_seconds=120` 的总预算内，且公共 HTTP 模块和领域 Adapter 都不自动重试；
- 第一版不向销售人员展示更细的 Node 级执行进度，仍只返回稳定等待状态或终态结果。

## 6. ServiceInvocation、Run 和 Interaction 生命周期

| 动作/事件 | 前置状态 | 目标怎样确定 | 状态变化 | 成功结果 | 等待/失败 |
| --- | --- | --- | --- | --- | --- |
| `start` | 有明确客户且无同主体冲突的未完成 Run | subject resolver + TargetPolicy | 新建 Invocation、Primary Run 和根 Task | 返回真实任务快照 | 缺主体时请求 Input；档案不存在时失败 |
| `respond` | 存在真实 PENDING Interaction | 可信 Continuation 优先，随后按 Repository 复核 | Interaction 一次性解决并推进真实 Task | 返回刷新后的根任务投影 | ID 旧、身份不符或已解决时确定性拒绝或 NoAction |
| `status` | 有可访问 Run | 唯一 Run 或受控 Selection | 无业务写入 | 返回强类型状态 | 无候选时请求说明目标 |
| `interactions` | 有可访问 Run | 同上；可优先选择唯一有待答项的 Run | 无业务写入 | 返回真实待答项 | 没有待答项时返回空集合，不编造问题 |
| `advance` | 无待答项、未暂停、未终态 | 唯一真实 Run | 推进 Workflow | 返回新状态 | 有待答项时拒绝并要求 respond |
| `suspend/resume/cancel` | 状态允许 | 唯一真实 Run | 改变生命周期状态 | 返回真实状态 | 终态不重复执行 |

- Primary Run 只对应主 Workflow；两个 Subworkflow 是任务树 child，不变成 Service Capability；
- 同一服务允许不同客户并行 Invocation；同一实例不能更换客户；
- child Interaction 保留真实 child `task_id`，Service 返回时从根任务汇总；
- 下一轮只从紧邻上一销售人员轮次的可信 Tool artifact 形成 Continuation；
- 旧 Run 和旧快照保留在 TaskRepository 供恢复和审计，不删除、不回跳 Node；
- v13 及更早未完成任务在 v14 切换时作废，不由新服务继续恢复。

## 7. TargetPolicy 和目标选择

| Capability/Action | 是否由模型选目标 | 候选来源 | 无候选 | 唯一候选 | 多候选 | 需要修正时 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `primary/start` | 否 | 已校验 `customer_id`、客户档案可访问性、活动 Runs | 新建 | 同主体无未完成 Run 时新建 | 同主体多个未完成 Run 时 Selection | 只允许改为 respond/status/interactions，不允许重复 start |
| `primary/respond` | 否 | Continuation、真实 PENDING Interactions | Input/拒绝 | 精确投递 | 跨 Invocation 时 Selection | 只修正真实 ID 和回答分支，保留销售人员原意 |
| `primary/status/interactions` | 否 | 当前活动 Invocation/Run | 请求说明目标 | 读取 | Selection | 不允许模型补目标字段 |
| `primary/advance/suspend/resume/cancel` | 否 | 最新 TaskStatus、Invocation 和 Run | 请求说明目标 | 状态允许才执行 | Selection | 只在预定义 action 内有限修正 |

TargetPolicy 必须在创建任务、取得租约和进入 Handler 前完成；取得租约后再次只读复核最新 revision、
状态和主体。Prompt 只能解释意图，不能替代这些规则。

## 8. 跨服务协调和副作用边界

| 操作 | 影响的对象或旧结果 | 副作用级别 | 写策略/服务边界 | 幂等或并发 | 失败后对账 |
| --- | --- | --- | --- | --- | --- |
| 读取客户档案 | 正式 `CustomerProfile` | `READ` | 通过现有客户档案服务/记忆模块读取 | 根任务创建时冻结快照 | 只读重查；不存在则失败 |
| 读取存量保单 | `SourceExistingPolicySnapshot` + `ExistingPolicySnapshot` | `READ` | v15 通过配置的 HTTP API 读取，Adapter 负责最小校验和字段转换，Handler 负责规范化 | 同一根任务成功读取一次后冻结，不刷新；销售人员认为有误也保留 `source_snapshot`，不直接修改 | API 失败时任务 `FAILED`，不自动重试、不回退 AI；加载基线被拒绝时保留双快照和原因 |
| 读取产品和保费 | `ProductOfferSnapshot`/报价基础 | `READ` | v15 首轮由 Python 从本地临时中国平安目录确定性生成，后续 Run 复用冻结快照；未来产品 API 接入后接受接口返回的任意保险公司 | 同一根任务冻结；一个方案可组合多个保险公司产品 | 本地目录合同不一致时任务 `FAILED`；真实产品 API 失败时任务 `FAILED`，不回退 AI |
| 保存客户上下文和方案 | Workflow Task/Step output | Runtime 内部持久化 | 只写 `TaskRepository` | revision/lease/CAS | 读取真实 Task 对账 |
| 写回 `customer_type`/`focus_topic` | 正式客户档案 | 本 Workflow 不执行 | 只有销售人员另外明确要求时走客户档案服务写策略 | 使用客户档案 expected version | 由客户档案服务负责 |

v15 不建立 Mock Provider、Mock 模式或 AI 回退。当前 `config.yaml` 可以指向 `SRC-003` 的本地
Mock HTTP 服务，但业务代码只认识同一份 API 合同，不根据环境切换实现。以后真实 API 接口保持
必要字段兼容时只替换配置或 Adapter 的明确映射；不会把 HTTP 失败伪装成“无保单”。

### 8.1 存量保单 HTTP 配置边界

- `config.yaml` 的 `business.insurance.plan_recommendation.existing_policy_api.url` 保存完整 URL；
- 同级 `timeout_seconds` 保存一次 HTTP 请求的总时限，第一版为 30 秒；
- business 自己的强类型配置 Model 校验 URL 和正数超时，DeerFlow 只提供现有配置文件加载结果；
- URL 和超时由 Gateway 启动时读取并注入 `InsuranceService`，Handler 中禁止写死；
- 公共 HTTP 模块只处理通信，存量保单 Adapter 才处理 `customer_id`、`as_of`、成员和保单字段；
- 当前接口没有认证字段。以后增加认证时，Authorization、Cookie、API Key 等平台秘密不得进入
  Workflow 输入、TaskRepository 或普通日志。

## 9. TaskDefinition 目录

| TaskDefinition namespace/name/version | 工作范围 | 主/子 Workflow | 启动它的 Capability 或父 Workflow | 正式结果 | 工作流蓝图 |
| --- | --- | --- | --- | --- | --- |
| `insurance/insurance-plan-recommendation/15` | 准备并确认客户上下文，编排两个 child，输出最终交付 | `PRIMARY` | `insurance.plan-recommendation.primary@10` | `FinalInsurancePlanDeliverable`（M9 产品解释按 `plan_line_id`） | [蓝图](workflow_blueprints/insurance-plan-recommendation/v15.md) |
| `insurance/insurance-plan-objective-design/15` | 生成并收敛客观方案 | `SUBWORKFLOW` | 主 Workflow `design-objective-insurance-plan` | `ObjectiveInsurancePlanResult` | [蓝图](workflow_blueprints/insurance-plan-objective-design/v15.md) |
| `insurance/insurance-plan-subjective-adjustment/15` | 给出 G07/G10 建议、调整并确认最终方案 | `SUBWORKFLOW` | 主 Workflow `adjust-insurance-plan` | `AdjustedInsurancePlanResult` | [蓝图](workflow_blueprints/insurance-plan-subjective-adjustment/v15.md) |

## 10. ServiceAgent Prompt 设计合同

### 10.1 职责

- 把销售人员当前意图表达为唯一 Primary Capability 的合法 action；
- `start` 时只使用销售人员明确提供或确认的 `customer_id`；
- 销售人员回答待答项时选择 `respond`，并使用动态 Schema 中的真实受控 ID；
- 用一个真实 Tool Call 结束本轮。

### 10.2 可以使用的事实

- 当前销售人员的完整原话；
- Runtime 投影的 Invocation、Run、TaskStatus 和 PENDING Interaction；
- 紧邻上一销售人员轮次的可信 Continuation；
- 当前收窄后的强类型 Capability Schema。

### 10.3 禁止事项

- 不得直接生成保险方案或调用 Workflow Node；
- 不得猜 customer_id、Invocation、Run、Task 或 Interaction ID；
- 不得替销售人员接受档案、预算或方案；
- 不得把 `selection_reason` 放入 `capability_input`；
- 不得用普通说明文字声称 Workflow 已执行成功。

### 10.4 最小正确示例

~~~text
销售人员：“为客户 C001 开始做保险方案。”
ServiceAgent：调用 primary，command={action:"start", customer_id:"C001"}。
~~~

### 10.5 常见错误示例

~~~text
错误：销售人员没有提供客户编码，ServiceAgent 从旧焦点猜出 C001 并启动。
正确：先请求销售人员提供或确认 customer_id。
~~~

### 10.6 最终 Prompt 实现位置

| Prompt/description | 预计代码位置 | 设计—代码核对要求 |
| --- | --- | --- |
| ServiceAgent system prompt | `business/src/business_platform/verticals/insurance/plan_service.py:build_insurance_plan_service_registration` | 职责、事实边界、禁止事项和真实 Interaction 规则对应本节 |
| Primary Capability description | 同上：`ServiceCapabilityDefinition` | 只描述完整 Workflow，不暴露 Node |
| Lead Tool description | `business/src/business_platform/integrations/deerflow/tools.py` 中保险方案入口 | Lead 只选服务并传原话 |

## 11. 服务级失败、等待和结束语义

| 情况 | Capability 是否执行 | Service/Run 状态 | 销售人员看到什么 | 是否可自动重试 | 恢复方式 |
| --- | --- | --- | --- | --- | --- |
| customer_id 缺失 | 否 | 不创建 Run | 请求提供客户编码 | 否 | 销售人员补充后重新请求 |
| 正式客户档案不存在 | 否或创建前失败 | `FAILED`/不创建 | 客户档案不可用 | 否 | 先通过客户档案服务处理，再启动新任务 |
| 等待 Input/Confirmation/Review/Selection | 是 | Run=`WAITING` | 唯一完整展示正文和真实 Interaction | 不自动越过 | 销售人员 respond |
| 存量保单 API 不可用、超时或响应无效 | 已开始 | Task/Run=`FAILED` | 对应稳定错误码和根因摘要 | 否 | API/档案修复后新任务 |
| 销售人员认为保单 API 快照有误并拒绝 | 已完成读取 | Task/Run=`FAILED` | 拒绝原因；`source_snapshot` 保持不变 | 否 | 外部数据处理后新任务 |
| 产品或报价 API 不可用（真实 API 版本） | 已开始 | Task/Run=`FAILED` | 稳定错误码和根因摘要 | 否 | API 恢复后新任务 |
| Agent 的 180 秒总预算耗尽 | 已开始 | Task/Run=`FAILED` | 稳定超时错误和根因摘要 | 否；预算内的 Provider 技术重试和协议修正不算 Workflow 重跑 | 修复慢调用或调整明确配置后启动新任务 |
| Handler 的 120 秒预算耗尽 | 已开始 | Task/Run=`FAILED` | 稳定超时错误和根因摘要 | 否 | 修复慢 Handler 或调整明确配置后启动新任务 |
| 一次 Primary Capability Handler 执行超过 300 秒 | 已开始 | Run 状态按执行后只读对账结果归约 | Capability 总时限错误或对账后的真实 Workflow 状态 | 否 | 核对真实 Task 状态后，由销售人员按稳定结果决定是否启动新任务 |
| Workflow 完成 | 是 | Task/Run=`COMPLETED` | `FinalInsurancePlanDeliverable` | 不适用 | 新方案必须新建任务 |
| Workflow 取消 | 是 | `CANCELLED` | 已取消 | 否 | 新建任务 |
| Workflow/Handler/Evaluator/Result 失败 | 是或已开始 | `FAILED` | 同一 `WorkflowFailure.failure_id` 的根因 | 否 | 修复原因后新建任务 |

普通 `AIMessage.content` 不能成为成功结果。执行后异常不得当作参数修正自动重放。

## 12. 当前需求和服务规则核对

| Requirement ID | 当前要求 | 当前状态 | 本文落点 | 关联 Capability/TaskDefinition | 已知依据（可空） |
| --- | --- | --- | --- | --- | --- |
| `REQ-SVC-001` | 操作者是保险销售人员，客户是被服务对象 | 当前有效；开发者已确认 | 1～3、10 | 全服务 | 开发者本次确认 |
| `REQ-SVC-002` | 一个客户方案由主 Workflow 和两个独立 Subworkflow 完成 | 当前有效；开发者已确认 | 1、6、9 | 三个 v15 TaskDefinition | 开发者本次确认 |
| `REQ-SVC-003` | 客户档案和方案只形成任务快照，不自动写业务数据库 | 当前有效；开发者已确认 | 2、8、11 | 主 Workflow、两个 child | 开发者本次确认 |
| `REQ-SVC-004` | 采用断代升级，不兼容代码或数据库旧版本 | 当前有效；开发者已确认 | 2.2、6、8、14 | Service@10、TaskDefinition@15 | 开发者本次确认 |
| `REQ-SVC-005` | 同一任务的外部数据成功取得一次后冻结 | 当前有效；开发者已确认 | 8 | 存量保单和产品节点 | 开发者本次确认 |
| `REQ-SVC-006` | API 接入前临时产品只生成中国平安；接入后不过滤保险公司并允许多公司组合 | 当前有效；开发者已确认 | 8 | objective/subjective child | 开发者本次确认 |
| `REQ-SVC-007` | API 不可用时置为 FAILED，保存强类型失败，不自动重试 | 当前有效；开发者已确认 | 8、11 | 外部读取/报价节点 | 开发者本次确认 |
| `REQ-SVC-008` | `customer_type`、`focus_topic` 可进入正式档案结构，但本 Workflow 不自动写回 | 当前有效；开发者已确认 | 2.3、8 | 主 Workflow、客户档案服务边界 | 开发者本次确认；`SRC-001` |
| `REQ-SVC-009` | 参考资料模块可以合并、拆分、修改或删除 | 当前有效；开发者已确认 | 2、9 | 三份蓝图 | 开发者本次确认；`SRC-001` |
| `REQ-SVC-010` | 销售人员认为保单 API 数据有误时保留 `source_snapshot`，不在本服务内直接修改 | 当前有效；开发者已确认 | 8、11 | 主 Workflow 加载/确认阶段 | 开发者本次确认 |
| `REQ-SVC-011` | 采用同步执行；公共 Agent/Handler/Capability 默认值分别为 180 秒、120 秒和 300 秒；显式 `None` 表示 Capability 本层无限；本服务 Primary Capability 显式为 300 秒 | 当前有效并已实现 | 5.2、11 | Service/Capability/三个 v15 TaskDefinition | 开发者本次明确确认 |
| `REQ-SVC-012` | 第一版不向销售人员展示更细的 Node 级执行进度 | 当前有效；开发者已确认 | 5.2 | Primary Capability | 开发者本次确认 |
| `REQ-SVC-013` | 存量保单 API 的 URL 和 30 秒默认总时限写入现有 `config.yaml` 体系，由启动期注入 | 当前有效；开发者已确认 | 5.2、8.1 | business 配置、HTTP、InsuranceService | 开发者本次确认 |
| `REQ-SVC-014` | HTTP 行为放入公共异步 JSON 模块，保险字段适配单独放在领域 Adapter | 当前有效；开发者已确认 | 8.1 | integrations/http + existing_policy_api | 开发者本次确认 |
| `REQ-SVC-015` | 存量保单双快照只保存在 TaskRepository，不进入正式保单或客户档案数据库 | 当前有效；开发者已确认 | 2、8、11 | M2/TaskRepository | 开发者本次确认 |

### 12.1 实验版 v11 的处理决定

| 实验版对象 | 目标处理 | 原因/目标落点 |
| --- | --- | --- |
| `load-customer-profile` | 修改后保留用途 | 只形成任务快照，不再配合归档写库 |
| `review-profile-draft` | 替换 | 改为“加载确认＋最多三轮补全＋完成后确认” |
| `archive-profile` | 删除 | 新流程禁止自动写正式客户档案 |
| `confirm-premium-budget` | 合并 | 并入客户上下文补全，同时完成 S02 |
| `confirm-existing-coverage` | 替换 | 改为独立存量保单快照、差异展示和确认 |
| `insurance-plan-pricing-convergence` | 删除并重建 | 被客观方案和主观调整两个 Subworkflow 取代 |
| `allocate-coverage`、`calculate-premiums`、`assemble-pricing-result` | 重新拆分职责 | G04/G05 合并设计，G03 贯穿，G06 明确 Node + Workflow Evaluator |
| `verify-claims` | 修改并移入主观调整 child | G10 与 G07 建议、方案修改和复核合并考虑 |
| `assemble-final-plan` | 替换 | 输出最终方案、S07、M03、M04 |
| 中国平安固定校验、`balanced` 单档和旧 Prompt/Model | 删除或重写 | 不作为新 API 版本的长期合同 |

## 13. AI 新增与待确认事项

| ID | 类别 | 内容 | 为什么出现 | 影响范围 | 风险 | 建议 | 是否阻塞 | 开发者结论 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `ASM-SVC-001` | `TEMPORARY_ASSUMPTION` | v12 曾使用 Service/Capability 8、TargetPolicy 7 和 TaskDefinition/Skill 12 | 历史断代需要稳定版本号 | 历史实现映射 | 低 | v12 保留为历史，不再注册 | 否 | `resolved` |
| `ASM-SVC-002` | `TEMPORARY_ASSUMPTION` | 真实存量保单 API 接入时发布新的 TaskDefinition 版本，不原地改变 v12 数据来源 | v12 编写时 API 契约尚未提供 | 外部数据节点和恢复 | 中 | 本次发布 v13，并作废 v12 未完成任务 | 否 | `resolved` |

## 14. 审批与变更记录

### 14.1 当前批准记录

| 项目 | 内容 |
| --- | --- |
| approved service design revision | `0.7`；开发者已确认交接文档中的 V15 实施选择，当前状态为 `IMPLEMENTED` |
| approved source index revision | `2` |
| 当前需求基线 | 开发者 2026-08-26 至 2026-08-28 当前确认 + `SRC-001`/`SRC-002`/`SRC-003` 参考 |
| 确认者 | 开发者（本次对话明确确认） |
| 确认日期 | `2026-08-28` |
| 未阻塞事项 | 当前先连接 `SRC-003` Mock；真实 API 后续若出现新增字段或认证要求，在 Adapter/配置中明确升级 |
| 允许采用的假设 | `ASM-SVC-001`、`ASM-SVC-002` |
| 编码授权 | 已授权；开发者随后明确要求按已批准服务设计和蓝图开始编码 |
| 实现核对 | 已完成；见三份 V15 Blueprint 第 19 节和交接文档第 22 节 |

### 14.2 变更记录

| revision | 日期 | 变化 | 受影响 Capability/TaskDefinition | 是否需要更新蓝图 | 开发者确认 |
| --- | --- | --- | --- | --- | --- |
| `0.1` | `2026-08-26` | 首次建立断代升级目标服务设计，并记录 v11 删除/修改/替换关系 | Primary Capability 和三个 v12 TaskDefinition | 是；本次同时创建三份蓝图 | 待审核 |
| `0.2` | `2026-08-27` | 确认版本号和 API 分期；采用同步执行；确定 Agent 180 秒、Handler 120 秒、Capability 执行器层无总时限；暂不展示详细进度 | Primary Capability、三个 v12 TaskDefinition 和运行时默认值的后续实现 | 是；三份蓝图同步升为 `0.2` | 已确认；随后已授权编码。超时改造又被明确延期，本次只实现同步业务流程 |
| `0.3` | `2026-08-27` | 实现公共默认值 180 秒、120 秒和 `None`；明确默认值允许被具体 Capability 覆盖，本服务保留显式 300 秒 | 公共 Definition/Executor、Primary Capability 和三个 v12 TaskDefinition 的实际超时 | 是；三份蓝图同步升为 `0.3`，TaskDefinition 版本保持 `12` | 开发者本次明确确认并要求修改代码 |
| `0.4` | `2026-08-27` | Capability 公共默认值从 `None` 改回 300 秒；显式 `None` 仍表示本层无限 | 公共 Definition、Primary Capability 和三个 v12 TaskDefinition 的实际超时说明 | 是；三份蓝图同步升为 `0.4`，TaskDefinition 版本保持 `12` | 开发者本次明确确认并要求修改代码 |
| `0.5` | `2026-08-28` | 存量保单从 AI 临时生成断代改为配置驱动 HTTP API；采用公共 HTTP 层、领域 Adapter、双快照、严格身份核对和不重试失败语义 | Primary Capability 升为 9；三个 TaskDefinition/Skill 升为 13；TargetPolicy 仍为 7 | 是；新建并批准三份 v13 蓝图，v12 标为 SUPERSEDED | 开发者明确确认并授权编码 |
| `0.6` | `2026-08-28` | 修复 M5 首次初始化遗漏 `completed_rounds` 导致的确定性失败；首轮状态固定为 `0`，并采用断代版本 | Service/Capability 保持 9；三个 TaskDefinition/Skill 升为 14；TargetPolicy 仍为 7 | 是；新增三份 v14 蓝图，v13 标为 SUPERSEDED | 开发者明确要求直接修复并采用断代方案 |
| `0.7` | `2026-08-31` | 补齐保险方案 AI Node 的封闭 `node_context` 投影；O3 改为确定性本地产品快照；M9 产品解释按 `plan_line_id` 关联 | Service/Capability 升为 10；三个 TaskDefinition/Skill 使用 15；TargetPolicy 保持 7 | 是；新增三份 v15 蓝图，v14 标为 SUPERSEDED | 开发者确认继续执行交接文档中的 V15 实施选择 |
