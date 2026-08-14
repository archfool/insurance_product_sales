# 保险销售领域模块

本模块是独立 `business-domain` 包的第一个领域纵向切片，负责可插拔主体记忆、
DRAFT 保障检视和保险方案推荐。它依赖本包的工作流和主体记忆契约，不依赖
DeerFlow、FastAPI 或任何宿主应用。

## 范围

第一阶段提供：

- 启动时可关联零个、一个或任意多个 `SubjectMemoryModule`；
- 默认关联客户档案模块，但保障检视不要求该模块必须存在；
- 每个 `(认证用户, customer_id, memory_type)` 一份独立当前快照；
- 显式输入或权威接口更新采用乐观锁，并保留完整修订历史；
- 模型推断先进入候选区，人工接受后才能生效；
- 客户档案与保险方案各自作为一个垂直服务暴露给 Lead Agent，具体操作由服务内部选择；
- 家庭级保障检视任务和成员级输入；
- 寿险、重疾、医疗、意外、养老、应急储备六个维度；
- 保守、基准、充分三个 DRAFT 场景；
- 相互独立的客户可见版和内部诊断版报告 Schema；
- 家庭汇总的疾病、医疗、伤残、护理、身故、财富管理、养老储蓄、传承储备八维
  `coverage_needs`；
- 可恢复的方案推荐任务：档案 Review、年度预算、已有保障核对、可调整目标的
  单平衡档保额分配 Review、中国平安具体产品保费试算 Review、理赔核验和最终方案；
- Mock 外部数据 Adapter 和合成开发数据。

六维保障检视仍不提供经过验证的行业参数、产品推荐或正式报价，其报告继续使用
DRAFT/演示口径。方案推荐是单独的当前演示任务：按业务要求由 LLM 使用既有知识生成
中国平安具体产品、保费和条款说明，不联网，也不查询产品、费率或条款数据库；生成
结果的引用安全和派生金额由 Python 校验，业务偏差以警告形式进入 Review。

## 方案推荐的目标与分配口径

方案推荐 V9 延续 V3 的单平衡档和可调整目标口径，不把档案
`coverage_needs.target_amount` 当作不可改变的推荐结果。档案金额是本次咨询开始时的
基线；当前只生成一个 `balanced` 平衡档，根据客户偏好、家庭收入负债、年龄、健康、
职业、已有保障和保费预算形成建议。模型不重复填写可计算的维度合计、成员姓名、已有
保障分摊、责任范围或保费合计；`_allocation_handler` 和
`_premium_calculation_handler` 从实际分配行及已确认上游事实计算这些字段。调整依据
与理由允许缺失，缺失时生成 `validation_warnings`，不得为了通过 Schema 编造依据。
调整后目标只保存在当前方案中，Workflow 不自动回写客户档案；最终报告只可建议客户
另行发起档案更新。

V2 曾尝试在一次 Tool Call 中生成基础、平衡、充分三套完整八维方案。实际 Provider 在
两万余字符处返回 `finish_reason=length`，导致 Tool arguments JSON 被截断。V3 为优先
跑通完整流程，不增加 DAG 节点，只生成一套完整平衡档；保费、理赔和最终报告也只处理
这一档。以后若恢复多档，必须使用分步生成和确定性汇总，不能直接恢复单次三档输出。

阶段 1 的档案修改必须留在 `review-profile-draft` 任务草稿中，且只修改用户明确指定的
字段。用户只调整年收入时，不得自动联动身故、伤残或其它档案目标；派生目标变化由后续
保额分配形成方案建议。若活动档案 Review 期间从客户档案 Service、HTTP、Candidate 接受
或外部权威同步尝试写正式文档，`PlanReviewCustomerProfileWritePolicy` 会按同一 owner 和
customer 查找真实持久化任务并统一阻止。保护不再依赖 Lead Agent 是否选对某个 Tool 或
当前 thread 焦点；真正的 `archive-profile` 只能携带匹配方案任务的受控写入用途归档。

用户接受档案后，`archive-profile` 仍执行乐观锁。V9 保留 V4 的冲突恢复：正式档案
版本发生变化时不再直接让任务失败，也不会忽略版本继续覆盖，而是按原始快照、已接受
草稿和最新档案形成顶层三方合并候选，完整展示并再次取得用户确认。确认期间再次发生
并发变化时会基于新版本重复上述确认过程。

V6 起将“数据安全”和“方案质量”分开处理，V9 原样保留这些边界：

- 未知客户、成员或分配行 ID、重复的核心引用、负数金额、预算上下界颠倒、受保护档案
  字段写入和并发覆盖仍会终止，因为系统无法安全解释或保存这些数据；
- 产品公司继续由 `Literal["中国平安"]` 强制限定，不因业务规则精简而放开；
- 同一维度的 `adjusted_target_amount` 由 Python 汇总实际
  `allocated_target_amount`，维度级已有保障来自已确认档案快照；模型不再填写行级
  已有保障、行级缺口或 `allocation_scope`；
- 缺失维度会补为空结果，成员未覆盖、调整因素/理由缺失、计划新增超过计算缺口、预计
  或实际预算超限会写入 `validation_warnings`；
- 产品未完整覆盖计划新增分配行、引用零新增行、被保险人与成员级分配行不一致，以及
  理赔说明没有覆盖全部产品，也只形成警告并继续；
- Review 和最终报告保留上述警告，让客户决定接受还是修改。

V9 继续保留阶段 4 的完整用户展示。`_premium_calculation_handler` 使用规范化后的
`PremiumPlanOption.products` 按档案成员顺序逐项生成具体产品表，展示中国平安产品名称、
类别、关联保障维度/责任、保额或领取目标、首年/续期保费、缴费/保障期限和配置作用。
八维覆盖状态由产品真实 `allocation_line_ids` 与计划新增分配行比较得出，不再根据
阶段 3 存在某个维度就直接显示为产品已覆盖。等待 Review 的适配层仍只投影
`interaction.prompt`，不会重新暴露完整任务快照。

V9 保留“保额分配 → 保费试算”的独立
`insurance-plan-pricing-convergence` Subworkflow。Subworkflow 的输入是已经归档的档案、
已确认预算和已有保障三份强类型快照，正式结果固定为 `CoveragePricingResult`，同时
包含 `allocation_table` 与 `premium_calculation`。内部 `allocate-coverage` 使用 Node
Convergence，只修改当前保额分配；整个 Subworkflow 使用 Workflow Convergence，保费
Review 提出修改时由 `WorkflowSupervisor` 创建新的完整 Workflow Run，旧分配和试算
继续作为审计记录保留。主 Workflow 只读取通过 `result_model` 校验并被接受的正式结果，
不再依靠回退步骤 ID 清空旧节点。

档案已有保障与有效保单不一致、保单责任可能跨多个维度、保额缺失或保单列表未知时，
`confirm-existing-coverage` 默认采用已经过档案 Review 的维度级金额并记录警告，不再
强制暂停。客户如主动提交确认则采用确认值；成员归属只是可选资料，不要求加总严格还原
家庭总额。系统只对无歧义的定期寿险、重疾险和医疗险类别做直接金额核对，不凭保单类别
猜测意外险、终身寿险、年金险或增额终身寿险应计入哪个维度。

## 目录说明

- `models.py`：家庭、成员、财务、保单、家庭八维保障需求和字段来源模型。
- `profile.py`：继承 `MutableSubjectMemoryModule` 的可写客户档案模块，以及客户身份、来源和
  Schema 规则。
- `customer_profile_service.py`：客户档案完整文档 API、写入策略端口及六项服务内
  Capability。
- `adapters.py`：外部客户数据端口和确定性 Mock。
- `mock_data.py`：仅用于开发和测试的合成数据。
- `coverage_review/`：任务定义、LLM Tool Schema、确定性六维公式和报告生成契约。
- `plan_recommendation/`：真实档案读写、Convergence 评价、保额/保费 Subworkflow、
  理赔 Schema 和方案推荐静态 DAG。
- `plan_service.py`：把整张方案主 Workflow 注册为服务 Primary Capability。
- `service.py`：聚合全部已关联记忆模块并连接 Adapter 和工作流的应用服务。

DeerFlow 的 HTTP 路由、模型工具和进程级服务装配位于
`business_platform.integrations.deerflow`，从而使本目录可独立发布或接入其他宿主。

## Workflow 参数的稳定 JSON 边界

保险领域模型可以使用 `set` 或 `frozenset` 表达真正无序的业务集合，但这类字段进入
Workflow Tool 参数、任务持久化数据或其它 canonical JSON 边界时，必须由字段所属的
Pydantic Model 提供确定性 serializer。serializer 应按稳定业务键输出数组，不能依赖
Python 集合迭代顺序，也不能通过放宽 `WorkflowAgent` 对普通 JSON 数组的顺序比较来
规避问题。

保障检视的 `ScenarioParameters.medical_target_responsibilities` 保留
`frozenset[MedicalResponsibility]` 作为 Python 领域类型，并只在
`model_dump(mode="json")` 时按 `MedicalResponsibility.value` 排序。这样 calculator
继续获得不可变集合语义，而 `SkillDefinition.normalize_input()` 和
`WorkflowAgent.validate_execution_decision()` 对同一参数反复规范化时会得到唯一、
稳定的 JSON 表示。新增类似字段时应沿用这一边界规则，否则不同进程 hash seed 或输入
顺序可能让合法 Tool Call 被 canonical 围栏拒绝。

## 启动期记忆模块装配

`initialize_insurance_service()` 接收 `memory_module_factories`。每个 Factory 使用同一个
`SubjectMemoryRepository` 创建独立模块，随后由 `InsuranceService` 构造
`SubjectMemoryCatalog` 并冻结，再一次性交给 `WorkflowTaskService`。传入空元组会启动
零模块服务；默认集合目前只包含 `CustomerProfileMemoryModule`。

根任务绑定客户后，公共 `TaskMemoryCoordinator` 自动读取目录中的全部模块，并把
`subject_id`、采集时间和模块快照保存到 `TaskInstance.memory_context`。存在数据的快照
携带 `version` 和 `data`；模块已关联但客户没有数据时携带 `available=false`；零模块时
`memory_context.modules` 为空。业务 `input_data` 不再携带系统读取的记忆。

记忆持久化与发送给 AI 分开控制。保障检视明确设置
`WorkflowAgentDefinition.include_memory_context=True`，因此它自己的收集、分析和报告
Agent 能看到冻结快照；其它 Workflow 默认关闭。Python Handler 可以从
`SkillExecutionContext.memory_context` 读取可信副本。Subworkflow 和 Workflow Run 不
复制快照到各自 payload，而是在执行时通过 `root_task_id` 读取根任务。

普通 `advance` 不刷新记忆，防止任务执行中途悄悄换事实。用户明确更新并正式提交客户
档案后，`update_profile_and_advance()` 才调用公共 `refresh_memory_context()`。保障检视
全部节点都是 `NONE` 的普通 Skill，因此 Engine 会把整张 DAG 恢复为 `PENDING` 并从头
使用新快照重算，不会混用此前已完成的旧结果；旧快照仍保存在 SQL 任务事件的历史
revision 中。

客户档案 Route 和服务 Capability 通过 `InsuranceService.customer_profiles` 取得
`CustomerProfileService`；底层 Module 未关联时明确返回模块不可用。保障检视本身仍可
运行，并基于其它模块生成有限报告。

## 跨轮交互与任务切换

保险工作流的 HTTP 适配层提供下列统一交互端点；所有请求均从 Gateway 身份解析 `owner_id`，
不会信任客户端提交的所有者：

- `GET /api/insurance/tasks/{task_id}/interactions`：读取任务树中的待答交互；返回项会指向实际
  等待的 child `task_id`。
- `POST /api/insurance/tasks/{task_id}/interactions/{interaction_id}`：以四选一的
  `input_patch`、`approved`、`review` 或 `selected_candidate_id` 精确回答。`review`
  必须携带当前 `candidate_revision`，并选择 `accept`、带修改意见的 `revise` 或
  `reject`。
- `POST /api/insurance/tasks/{task_id}/focus`：按请求中的 `scope_id` 切换会话导航焦点。
- `GET /api/insurance/task-focus/{scope_id}` 和
  `GET /api/insurance/task-focus/{scope_id}/interactions`：读取焦点和焦点任务树的待答项。

`insurance_coverage_review` 已经没有产品配置入口。历史 Python 函数暂时保留用于阅读旧的
保障检视调用链，但不再做常规 Tool 可靠性优化，也不能作为新增入口的模板。HTTP 任务交互
接口仍可按上面的受控 ID 协议访问已有保障检视能力；以后如果重新开放模型入口，必须先按
垂直服务协议重新设计，不能直接恢复旧的扁平 `action/task_id/response` Tool。

方案推荐通过 `POST /api/insurance/plan-recommendations` 或 `insurance_plan_service` 进入。
Lead Agent 只传用户原话，由方案 ServiceAgent 选择主 Workflow 生命周期操作。客户编码可以
为空或错误，阶段 1 会继续追问，
但不会创建客户。年度预算缺失、已有保障资料冲突或责任有歧义时，任务通过结构化 INPUT
交互补齐；预算超限会如实写入 `validation_warnings` 供 Review，不会伪造预算内方案。
档案、保额和保费三个质量 Loop 的 `max_iterations` 都是 17，包含第一份
Candidate，因此最多可以在预算内进入 16 次下一轮；Input 补充不会增加 iteration。
档案 Review 的 `revise` 只重做档案草稿 Node，保额 Review 只重做分配 Node，保费 Review
的 `revise` 则创建新的 pricing Workflow Run。

`insurance_plan_service` 内部的 Primary Capability 是方案推荐 Workflow 面向
`ServiceAgent` 的结果预算边界。
等待 INPUT、CONFIRMATION、REVIEW 或 SELECTION 时，它不会序列化完整 `TaskInstance`，而是
只返回当前 `pending_interactions` 中展示问题和精确回答所需的字段。每项结果先放真实
`task_id`、`step_id`、`interaction_id` 和 `kind`，Review 还会在长 prompt 前放
`candidate_revision`；`interactions` 与 `focused_interactions` 操作也使用相同最小投影。
完整步骤输出、Agent 消息和已解决交互继续留在持久化快照中，不重复注入模型上下文。最终完成
状态仍返回完整结果，因此最终方案正文不受等待投影影响。

Engine 对 `interaction_id` 保持精确、fail-closed 校验。若 `respond` 使用了不存在、已解决或
已被新 Candidate 替换的 ID，Tool 只把 `WorkflowStateError` 转换为结构化恢复信息，并要求
重新调用 `interactions` 读取当前持久化 ID；它不会根据 `step_id`、prompt、数组下标或旧格式
别名匹配交互。数据库、网络及未知编程异常不属于该恢复协议。它们会在业务 Runtime 仍掌握
Attempt、phase 和真实 Task 时转换成结构化 `ERROR/INCOMPLETE`；业务 Adapter 只负责最后的
脱敏兜底，不把原始 `ValidationError` 交给 LangGraph `ToolNode`。

服务层还在 Handler 前应用 `insurance-plan-workflow-action-target-v5`。保险方案 Primary
Capability 使用 `model_selects_target=false`，模型 Tool Schema 不再公开
`invocation_id`、`run_id`、`confirmation_interaction_id` 或
`start_new_invocation`。`start` 只能在没有同主体未结束方案时创建新实例；明确提供另一位
客户的 `customer_id` 时仍可并行新建。`status`、`interactions`、`respond`、`advance`、
`suspend`、`resume` 和 `cancel` 由策略复用已有 Primary Run。`respond` 先匹配服务 Run
最近输出中的 `pending_interactions`，再从 `WorkflowTaskService` 复核该 ID 仍处于待答
状态；`advance` 不能绕过待答交互。

Capability Tool 的模型可见公共外壳只接受 `capability_input` 和根字段
`selection_reason`，不再接受旧的 `arguments` / `reason`。当受控 Continuation 精确指向
一个待答项时，本服务会把模型 Schema 收窄到对应的 `respond`、Interaction kind、Input
field 和真实 `interaction_id`；TargetPolicy 和 Workflow Repository 在执行前仍会使用完整
业务 Model 复核，Schema 投影本身不会授予回答权限。

目标策略拒绝时会通过 `ServiceCapabilityTargetCandidate` 返回真实实例、Run、Workflow
task、主体、状态和待答 Interaction ID，不再让模型凭提示猜 ID。该 Primary Capability
使用 `CapabilityCompletionPolicy.RETURN_IMMEDIATELY`，一次服务调用只执行一个 Lifecycle
Action。每次 Action 都建立 `ServiceCapabilityAttempt`；已经关联 Task 的 Primary Run 只按
只读 Probe 得到的真实 Task 状态更新，模型参数或结果协议错误不会直接杀死长期 Run。

DeerFlow 业务 Adapter 返回普通 `ToolMessage.content + artifact`，Lead Agent 仍可按原有固定
图整理一次。Artifact 中的 `WorkflowInteractionContinuation` 保存刚展示的真实 Interaction
ID；下一条用户消息进入同一服务时，只从紧邻上一用户轮次的 Artifact 恢复，再由目标策略做
实时 `PENDING` 校验。同一 Lead Run 的 `ServiceRequestReceipt` 会稳定重放第一次结果，因此
即使 Lead 重复调用，也不会再次 `start` 或重复 `respond`。业务生命周期说明字段使用
`lifecycle_reason`，与公共 Tool 外壳的 `selection_reason` 分开。

## 数据所有权

`owner_id` 由宿主 Gateway 或 Tool Runtime 解析，不会作为模型可见参数。保险方案
`StartPlanCommand.customer_id` 是必填的身份型字段：用户没有提供时，`ServiceAgent` 使用
无 Invocation 的 `service_request_user_input` 在创建任务前询问，不能借用旧焦点客户。
`subject_resolver` 将已校验 `customer_id` 映射为公共 `subject_id`，TargetPolicy 再按当前
`owner_id + subject_id` 读取正式客户档案；不存在或不可访问时只要求用户核对编码，不区分
具体原因，也不创建 Invocation、Run 或 Workflow Task。

档案检查通过后，`ServiceInvocation`、Capability Run 和 `TaskInstance` 从创建时就持有同一
`subject_id`。`insurance-plan-load-profile` 只断言 Task 输入、Task 主体和档案正文身份一致，
不再请求客户编码，也没有 `bind_subject_id` 晚绑定通道。Task 创建后主体不可更换；另一个
客户的方案应创建独立服务实例，因此同一服务可以并行处理多位客户而不会串线。公共 Runtime
只核对主体 ID 的非空和跨对象一致性，“必须存在正式客户档案”是保险方案自己的领域规则。

客户事实不会填充默认值。`None` 表示未知，空列表表示用户或权威接口已经明确确认
“没有记录”。这一区别对负债和现有保单尤其重要。

## 新建客户档案

HTTP API 的 `POST /api/insurance/customers` 可以创建完整 `CustomerProfile`。对话侧只进入
`insurance_customer_profile_service`：Lead Agent 传入用户原话，客户档案 ServiceAgent
在服务局部能力中先读取、再决定创建或更新。所有者从受控 Tool Runtime 解析，不由模型
传入。create Capability 的 `profile` 使用 `CustomerProfileFacts`，只包含客户业务正文，
不会把系统维护的 `field_evidence` 暴露给模型；执行器把正文转换为正式
`CustomerProfile` 后，由 `CustomerProfileMemoryModule` 统一生成来源证据。Prompt、Tool
description 和 Pydantic Schema 都遵守这一边界，不能再要求模型填写 `field_evidence`。
创建至少需要 `customer_id` 和 `household_name`；只写入用户明确确认的事实，未知值保持
为空。公共 skill
[`insurance-customer-onboarding`](../../../../../skills/public/insurance-customer-onboarding/SKILL.md)
会先检查是否已存在同 ID 档案，再引导收集最小资料并调用该 Tool。

客户档案垂直服务 V9 不再让 ServiceAgent 选择或复制 `invocation_id`、`run_id`、
`confirmation_interaction_id` 和 `start_new_invocation`。六项 Capability 都先从已通过
Pydantic 校验的业务输入中解析 `customer_id`，再由统一 TargetPolicy 选择
`ServiceInvocation`：异主体旧焦点会被忽略，同主体没有活动实例时新建，唯一实例时复用，
多个实例且没有可信线索时转成 Selection。create/update 先在当前 ServiceInvocation 下保存
完整 `SubjectMemoryDraft`，再由 Follow-up Confirmation 绑定精确 `draft_id + revision`；
commit-draft/delete 的人工确认只从紧邻上一轮的可信 Continuation 定位。Runtime 仍会核对
确认属于同一客户、同一实例、同一 Capability 版本和完全相同的规范化业务参数，并在消费
确认、创建 Run 和进入 Handler 前复核主体。

可信 `ServiceInteractionContinuation` 不是与普通 Capability 并列的候选项。它出现时，
`ServiceAgent` 第一轮只会看到精确的 `service_resolve_interaction`：Interaction ID 和回答类型
由 Runtime 固定，模型只能依据用户原话填写该类型真正需要的回答。用户接受 Draft 时，下一步
只绑定旧 Confirmation 指向的 `commit-draft`；用户要求修改 Draft 时，旧 Confirmation 先以
拒绝结束，然后只恢复当前 Draft 允许的操作。此时 `create`、正式 `read` 和 `delete` 会被
领域 availability 隐藏，`update` 直接读取同一 `ServiceInvocation` 下的活动 Draft 并生成新
revision。因此，尚未正式入库的 CREATE Draft 可以持续修改，不会因为正式读取返回
`found=false` 而被错误中止。

因此，先完成客户 00003 的档案，再创建客户 00001 时，00003 仍可留在焦点历史中，但绝不能
成为 00001 写操作的执行目标。commit-draft、discard-draft、delete 成功后实例结束；
create/update 产生待审核 Draft 时保留活动，等待后续 commit/revise/discard；read 继续使用显式
`service_finish` 收尾。Handler 内仍保留最后身份断言，但不再用它代替执行前目标选择。

## 更新客户档案

HTTP PUT、客户档案 Service Capability、其它垂直服务和方案归档都向
`CustomerProfileService` 提交完整 `CustomerProfile + expected_version`。公共文档基类在
内部比较完整旧、新文档，生成 Repository 审计差异或 Draft revision；
调用方不能提交 JSON Pointer Patch。

- `user_explicit` 和 `authoritative_api` 可以立即提交。
- `model_inference` 必须创建完整 Draft，并经精确 revision 的 Confirmation 后提交。
- `system_derived` 会被拒绝；计算结果属于任务输出，不属于客户事实。

HTTP `DELETE /api/insurance/customers/{customer_id}` 提供带 `expected_version` 的逻辑删除；
对话侧删除由客户档案服务的 delete Capability 处理，并在 Handler 执行前要求一次性
Confirmation。删除保留最后快照和 revision，不等于隐私数据物理清除。旧 Candidate HTTP
路径已删除；HTTP PUT 只接受用户明确事实，模型推断走垂直服务的 Draft 流程。
