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

方案推荐 V8 延续 V3 的单平衡档和可调整目标口径，不把档案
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
保额分配形成方案建议。若 `Lead Agent` 在活动档案 Review 期间误调用
`insurance_update_customer_profile`，Tool 会先检查焦点，再回退查询同 thread、同客户
方案任务并阻止正式写库；多个候选时必须先显式选择焦点。

用户接受档案后，`archive-profile` 仍执行乐观锁。V8 保留 V4 的冲突恢复：正式档案
版本发生变化时不再直接让任务失败，也不会忽略版本继续覆盖，而是按原始快照、已接受
草稿和最新档案形成顶层三方合并候选，完整展示并再次取得用户确认。确认期间再次发生
并发变化时会基于新版本重复上述确认过程。

V6 起将“数据安全”和“方案质量”分开处理，V8 原样保留这些边界：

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

V8 继续保留阶段 4 的完整用户展示。`_premium_calculation_handler` 使用规范化后的
`PremiumPlanOption.products` 按档案成员顺序逐项生成具体产品表，展示中国平安产品名称、
类别、关联保障维度/责任、保额或领取目标、首年/续期保费、缴费/保障期限和配置作用。
八维覆盖状态由产品真实 `allocation_line_ids` 与计划新增分配行比较得出，不再根据
阶段 3 存在某个维度就直接显示为产品已覆盖。等待 Review 的适配层仍只投影
`interaction.prompt`，不会重新暴露完整任务快照。

V8 把“保额分配 → 保费试算”从主 DAG 提取为独立
`insurance-plan-coverage-pricing` Subworkflow。Subworkflow 的输入是已经归档的档案、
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
- `adapters.py`：外部客户数据端口和确定性 Mock。
- `mock_data.py`：仅用于开发和测试的合成数据。
- `coverage_review/`：任务定义、LLM Tool Schema、确定性六维公式和报告生成契约。
- `plan_recommendation/`：真实档案读写、Convergence 评价、保额/保费 Subworkflow、
  理赔 Schema 和方案推荐静态 DAG。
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

客户档案 Route 和 Tool 通过 Catalog 查找 `CustomerProfileMemoryModule`。模块未关联时，
它们明确返回模块不可用；保障检视本身仍可运行，并基于其它模块生成有限报告。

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

模型 Tool `insurance_coverage_review` 也提供同名的 `interactions`、`respond`、`focus` 与
`focused_interactions` 操作。焦点不会推进、暂停或取消任务；它只决定当前会话下一轮优先展示
和回答哪一项持久化任务。

方案推荐通过 `POST /api/insurance/plan-recommendations` 或
`insurance_plan_recommendation` Tool 启动。客户编码可以为空或错误，阶段 1 会继续追问，
但不会创建客户。年度预算缺失、已有保障资料冲突或责任有歧义时，任务通过结构化 INPUT
交互补齐；预算包含已有保费且已有保费本身已超过最高预算时，也会先暂停而不是伪造预算
内方案。档案、保额和保费三个质量 Loop 的 `max_iterations` 都是 17，包含第一份
Candidate，因此最多可以在预算内进入 16 次下一轮；Input 补充不会增加 iteration。
档案 Review 的 `revise` 只重做档案草稿 Node，保额 Review 只重做分配 Node，保费 Review
的 `revise` 则创建新的 pricing Workflow Run。

`insurance_plan_recommendation` 是方案推荐 Workflow 面向 `Lead Agent` 的结果预算边界。
等待 INPUT、CONFIRMATION、REVIEW 或 SELECTION 时，它不会序列化完整 `TaskInstance`，而是
只返回当前 `pending_interactions` 中展示问题和精确回答所需的字段。每项结果先放真实
`task_id`、`step_id`、`interaction_id` 和 `kind`，Review 还会在长 prompt 前放
`candidate_revision`；`interactions` 与 `focused_interactions` 操作也使用相同最小投影。
完整步骤输出、Agent 消息和已解决交互继续留在持久化快照中，不重复注入模型上下文。最终完成
状态仍返回完整结果，因此最终方案正文不受等待投影影响。

Engine 对 `interaction_id` 保持精确、fail-closed 校验。若 `respond` 使用了不存在、已解决或
已被新 Candidate 替换的 ID，Tool 只把 `WorkflowStateError` 转换为结构化恢复信息，并要求
重新调用 `interactions` 读取当前持久化 ID；它不会根据 `step_id`、prompt、数组下标或旧格式
别名匹配交互。数据库、网络及未知编程异常不属于该恢复协议，仍由 DeerFlow 的通用 Tool 错误
中间件处理。

## 数据所有权

`owner_id` 由宿主 Gateway 或 Tool Runtime 解析，不会作为模型可见参数。已验证客户编码
会写入任务 `subject_id`；客户编码为空或错误时，方案推荐先保留为空并通过任务输入交互
取得正确编码。`insurance-plan-load-profile` 只有在当前 owner 的真实档案查询成功后，
才通过 `bind_subject_id` 一次性绑定根任务并自动采集记忆；已有主体不能换绑。对话切换
客户不会改变已经持久化的任务身份。

客户事实不会填充默认值。`None` 表示未知，空列表表示用户或权威接口已经明确确认
“没有记录”。这一区别对负债和现有保单尤其重要。

## 新建客户档案

HTTP API 的 `POST /api/insurance/customers` 可以创建完整 `CustomerProfile`。模型侧使用
`insurance_create_customer_profile` 完成相同的从零建档操作：所有者从受控的 Tool Runtime
解析，而不是由模型传入。该 Tool 至少需要 `customer_id` 和 `household_name`；只写入用户
明确确认的事实，未知值保持为空。公共 skill
[`insurance-customer-onboarding`](../../../../../skills/public/insurance-customer-onboarding/SKILL.md)
会先检查是否已存在同 ID 档案，再引导收集最小资料并调用该 Tool。

## 更新客户档案

服务接收 JSON Pointer Patch。它先把 Patch 应用到副本，校验完整
`CustomerProfile`，再交给公共文档基类执行版本提交或 Candidate 分流。Patch 只是为了保留
现有 HTTP/Tool 协议和精确审计，不是其它记忆模块需要复制的公共字段级接口。

- `user_explicit` 和 `authoritative_api` 可以立即提交。
- `model_inference` 创建待确认候选项。
- `system_derived` 会被拒绝；计算结果属于任务输出，不属于客户事实。

公共父类已经提供 `delete_document()` 逻辑删除能力，但本次没有增加客户档案删除 Route 或
Lead Agent Tool。现有 create/get/update 三个 Tool 的名称、参数和挂载方式保持不变；后续
若把同一档案的操作打包成一个 Tool，或下沉到垂直服务内部，应作为独立改造处理。
