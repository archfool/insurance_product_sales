# business-platform

`business-domain` 是发布包名称；其 Python 导入命名空间为 `business_platform`。它是 DeerFlow
宿主之外的独立业务平台，当前包含可恢复的业务
工作流、版本化业务记忆，以及保险客户档案、DRAFT 保障检视和方案推荐纵向切片。

核心领域包不会导入 DeerFlow 或 FastAPI：

- `business_platform.workflows`：带 `workflow_namespace` 的版本化任务定义、按
  `task_domain` 隔离的任务实例、声明式 Pipeline Builder、启动期任务目录、DAG
  调度器和内存/SQL 仓储；
- `business_platform.subject_memory`：按 owner/subject 隔离的版本化文档；
  `SubjectMemoryModule` 提供类型化只读能力，`MutableSubjectMemoryModule` 提供创建、读取、
  整文档更新和逻辑删除，`SubjectMemoryCatalog` 负责启动期组合；
- `business_platform.verticals.insurance`：保险领域模型、可选客户档案模块、保障检视
  和基于 Convergence 质量循环的方案推荐。

`business_platform.integrations.deerflow` 是唯一的 DeerFlow 适配层。安装
`business-domain[deerflow]` 时，它通过 `deerflow.gateway_extensions` entry point
注册 Gateway 路由、生命周期服务装配和模型可见工具。宿主只需提供通用扩展发现和
生命周期调用，不需要了解保险或教学领域。`WorkflowTaskService`、
`WorkflowPersistenceBundle` 和 `ServiceHandle` 提供跨垂直领域复用的任务操作与运行时
装配；`BusinessGatewayExtension` 会同时初始化 `InsuranceService` 和
`TutorialService`，具体垂直服务仍负责自己的启动输入和领域写入规则。

垂直服务只需在启动时把 `SubjectMemoryCatalog` 传给 `WorkflowTaskService`。公共
`TaskMemoryCoordinator` 会在根任务绑定主体后，把全部模块自动固化到
`TaskInstance.memory_context`；Subworkflow 和 Workflow Run 通过根任务读取，不复制
快照。普通推进不会刷新正式资料，只有领域写入成功后才显式调用
`refresh_memory_context()`；该入口只原地重启正在等待输入的纯只读根任务，复杂流程
应启动新任务。记忆持久化与 AI 可见性分开，后者由默认关闭的
`WorkflowAgentDefinition.include_memory_context` 控制。

## 入门示例

[`verticals/tutorial/workflow.py`](src/business_platform/verticals/tutorial/workflow.py)
是一个不接入生产路由或数据库的可运行教学示例。它展示 Pipeline 的单节点、并行、
串行、扇出、路由和子工作流结构，列出全部任务/步骤状态与 Router 决策来源，并附有
五轮人工对话演练说明。其中主题收集和文本长度统计使用
`StepAgentMode.DISABLED` 直接 Handler，研究、写作和审阅步骤继续使用强制唯一 Tool 的
LLM 协议；缺少主题时 Tool 返回带真实 `task_id + interaction_id` 的精简
`WAITING_INPUT` 摘要。`TutorialService` 将该 Catalog 接入 Gateway 的持久化和模型
工厂，但固定使用空的主体记忆目录；Lead Agent 只有在用户明确要求启动编码为 10086
的教学指导任务时才应调用 `tutorial_guidance_task`。默认 Lead Agent 也会自动发现
[`/business-workflow-tutorial`](../skills/public/business-workflow-tutorial/SKILL.md)，用于在
解释或创建 `TaskDefinition` / `WorkflowPipeline` DAG 时定位并遵循这个示例。

Workflow Handler 收到的 `SkillExecutionContext` 会把任务、步骤、输入、依赖输出和
Agent 决策复制为本次执行专用快照，同时保留宿主注入的 `effect_ledger` 运行时引用。
该边界让 Handler 的原地修改不能污染 Engine 状态，也避免 SQLite/PostgreSQL 模式把
`async_sessionmaker`、`AsyncEngine` 或 DBAPI module 当作普通业务数据深拷贝。直接节点
与 LLM 节点共同使用这套规则，因此 embedded 内存模式与 Gateway SQL 模式具有一致的
Handler 上下文语义。

REQUIRED Skill 的模型准备/Tool 协议修复与 Python Handler 使用两个独立预算：
`agent_timeout_seconds` 不会挤占 `handler_timeout_seconds`。模型准备超时会保留脱敏后的
`last_protocol_error`；实际 Handler 超时才使用 `SkillExecutionTimeoutError`。当前唯一
Tool 已携带完整 input Schema，因此 request payload 不再复制 Schema；持久化 Agent
消息保持完整审计内容，但发送给模型的旧请求会删除过期业务快照，旧 Tool args 只投影
`action/reason`。当前请求中的最新输入、依赖输出和 Policy 获准传递的 iteration feedback
是唯一事实源。

工作流的修改循环由 `ConvergencePolicy`、Evaluator、`LoopExecution` 和
`IterationRecord` 共同完成，不在静态 DAG 中加入回边，也不清空旧节点。Policy 可配置
在一个 `WorkflowStep` 或整个 `TaskDefinition`；Rule、AI、Human、External 和 Composite
Evaluator 共用 ACCEPT/ITERATE/NEEDS_HUMAN/FAIL 协议。Human Review 使用当前
`candidate_revision` 防止旧回答误投，Confirmation 固定在 Candidate 接受后执行。
整个 Workflow 循环由 Supervisor 为每轮创建独立 `WORKFLOW_RUN`，根预算统一限制嵌套
Loop 的总 iteration 和可选模型用量。`pass_feedback_to_producer` 默认让下一轮
Handler/Agent 收到未接受原因和修改意见；关闭时反馈仍完整持久化，只是不投影给下一轮
Producer。

保险方案推荐使用这一能力完成档案、保额和保费的多轮确认；真实档案只在档案 Review
接受后的独立写入步骤更新。方案推荐 V8 延续 V3 的单平衡档口径，把档案八维目标作为
调整前基线，当前只生成一套 `balanced` 平衡档。模型提交责任、计划新增和可选调整依据，
Handler 计算调整后维度目标、已有保障、缺口、顺序、成员姓名及保费合计。档案与有效
保单差异、成员或维度未覆盖、调整说明缺失、产品/理赔覆盖不足和预算偏差都进入
`validation_warnings`，由客户 Review 决定是否修改，不再作为业务硬失败。确认值和
调整后目标均不会被方案 Workflow 自动写回档案；不存在的成员/分配行等不安全引用仍会
失败，产品公司仍硬性限定为“中国平安”。阶段 4 Review 从规范化产品结果按成员逐项
展示产品名称、关联维度/责任、保额、保费和期限，并按产品实际引用的分配行计算覆盖
状态。V8 还把“保额分配 → 保费试算”提取为独立 Subworkflow：保额分配使用 Node
Convergence，完整产品/保费 Review 使用 Workflow Convergence，正式结果由
`CoveragePricingResult` 同时提交同一 Run 的保额表和保费方案。V2 的单次三档完整输出
因 Provider 长度截断而停止使用；以后恢复多档必须分步生成。

V8 保留 V4 的阶段 1 约束：只修改用户明确点名的档案字段；活动档案 Review 会阻断独立
`insurance_update_customer_profile` 写库。归档时如检测到档案版本变化，系统保留
乐观锁并展示顶层三方合并候选，用户针对最新版本再次确认后才写入，不再因可恢复的版本
变化直接终止整项方案任务。

产品说明、架构分析及开发进度记录统一收录在 [`docs/`](docs/README.md)，不放入
`src/business_platform` Python 包目录。

需要从零收集明确资料并创建保险客户家庭档案时，默认 Lead Agent 还会发现
[`/insurance-customer-onboarding`](../skills/public/insurance-customer-onboarding/SKILL.md)。
该 skill 使用受认证用户上下文保护的建档 Tool；它不会把推断或未知事实写入客户档案。

## 数据库迁移

SQL 部署时，适配层会在 DeerFlow 核心数据库初始化后运行本包自己的 Alembic 链。
业务表以 `business_` 为前缀，版本记录保存于 `business_alembic_version`；因此它
不会修改宿主的 `alembic_version` 或 DeerFlow 表。`database.backend=memory` 时不
运行 SQL 迁移，而改用内存仓储。

Convergence 与主体记忆文档 CRUD 改造采用数据库断代：任务树、外部操作表和主体记忆表
直接修改既有 Alembic 基线，没有提供旧业务数据库升级 migration，也不会恢复旧 Review
payload。使用本版本时必须从空业务数据库按当前基线重建；仅保留旧库的相同 Alembic
revision 号不能获得新列和索引。

在本仓库中，`backend/pyproject.toml` 将该目录声明为 editable path dependency，
所以以下既有入口保持不变：

```bash
cd backend && PYTHONPATH=. uv run python debug.py
make dev
make start
```
