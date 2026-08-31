# 保险方案推荐 v12 断代升级：工作进度与交接

> 创建日期：2026-08-27  
> 最后更新：2026-08-27  
> 当前状态：步骤 1～14 全部完成；v12 代码、文档、设计—代码核对及超时默认值专项已完成
> 实施方式：断代升级，不兼容旧代码、旧 Workflow Task 或旧数据库内容  
> 测试边界：按开发者要求，不新增或修改测试代码，也不运行测试

## 1. 这份文档怎么使用

这份文档是本次开发的进度表，也是中断后的接手入口。任何接手者都应先阅读本文，再阅读
第 4 节列出的已批准设计文档。每完成一个步骤，都必须先更新本文中的步骤状态、实际改动、
遗留问题和下一步，然后才能继续做下一步。

本次工作区在开始前已经有一批尚未提交的文档修改，主要是工作流蓝图规范、方案设计、三份
v12 蓝图和教学示例文档。它们是开发者已有工作，不能清理、重置、覆盖或假定由本次代码
开发创建。开始时的 `git status --short` 基线记录在第 10 节。

## 2. 开发目的

本次开发要把当前实验版“保险方案推荐”整体替换为已经批准的 v12 设计。目标不是在旧流程
旁边再加一套兼容分支，而是让当前代码只注册和运行 v12：

1. 主 Workflow 读取正式客户档案，另行取得存量保单快照，展示差异并请保险销售人员确认。
2. 在任务快照中最多进行三轮客户信息补全，同时完成 `M01` 客户判型、`S01` 主题锁定和
   `S02` 保费水温；不把补全内容自动写回正式档案。
3. 客观方案子 Workflow 结合存量处置、初步可投性、保额、险种、基础结构、产品范围和
   `G06` 保费试算，形成一套完整客观方案；最多运行三轮。
4. 主观调整子 Workflow 结合 `G07` 结构建议和 `G10` 理赔情景核验，允许保险销售人员
   修改全部业务方案字段，但禁止修改已确认的客户事实、关注主题和预算；最多运行五轮。
5. 主 Workflow 输出最终方案、供销售人员使用的话术、`S07` 讲解内容、`M03` 假设账本和
   `M04` 下一步行动建议。
6. 客户档案新增 `customer_type` 和 `focus_topic` 数据结构；本 Workflow 使用任务内
   `focus_topic`，除非以后另有明确写回操作，否则不更新正式档案。

如果这次升级没有明确替换旧的 TaskDefinition、Service Capability 输入输出和服务版本，
新代码就可能错误恢复旧任务，或让旧的 `archive-profile` 写库行为继续存在。因此版本、
Schema、节点和服务投影必须一起切换，不能只改 Prompt 或局部 Handler。

## 3. 已确认且不得自行改变的业务决定

### 3.1 任务、主体和交互

- 系统的操作人是保险销售人员，客户是被服务对象和 Workflow subject。
- 每个 `TaskDefinition` 对应一份工作流蓝图；本次共三个 v12 `TaskDefinition`。
- 主任务输入包含 `customer_id`、销售人员原始请求和测算基准日 `as_of`。
- 客户信息补全最多三轮；三轮后高风险字段仍不完整，任务以
  `CRITICAL_CUSTOMER_CONTEXT_INCOMPLETE` 失败。低风险缺失可以记入假设后继续。
- 客户信息快照 Review 最多产生三个 Candidate。
- 客观方案最多产生三个完整 Workflow Run。
- 主观方案调整最多产生五个完整 Workflow Run。
- 操作人要求修改已经确认的客户事实、任务主题或预算时，不返回阶段二；应拒绝该修改，
  如确需改变则结束当前任务后新建任务。

### 3.2 数据来源和快照

- 正式 `CustomerProfile` 由现有 `CustomerProfileService` 读取。
- 正式档案中的 `policies` 与存量保单数据不一致时，以存量保单数据为准，并把差异展示给
  保险销售人员；保留原始存量保单快照，不能直接改写它。
- 真实 API 接入前，存量保单和产品范围分别由对应 AI Node 在每个新根任务中生成一次，
  同一任务内冻结为快照，不重复生成。
- v12 临时生成的产品只允许中国平安产品。将来真实 API 版本不限制保险公司，并允许一份
  方案组合多家保险公司的产品；该 API 版本不在本次范围内。
- `InsurancePlanSnapshot`、存量保单快照、产品快照、各轮 Candidate 和最终方案只保存在
  `TaskRepository`，不进入保险业务数据库。
- API 接入前产生的未完成实验任务，在真实 API 版本上线时作废，不恢复。本次 v12 不为
  将来的 API 版本增加兼容层。

### 3.3 客户类型、主题、关键字段和预算

- `customer_type` 采用“一个 `primary_type` 加多个 `secondary_traits`”结构。v12 业务逻辑
  只使用 `primary_type`；主类型使用允许业务含义重叠的单一枚举。
- `focus_topic` 可以存在于正式 `CustomerProfile`，但 v12 Workflow 使用的是任务内主题，
  不自动写回正式档案。
- “关键字段”是本 Workflow 的风险判断规则，不等同于 Pydantic 必填字段，也不把
  `critical=True` 之类标签加到全局客户档案 Model 上。
- 预算公式为：`已有未来年度保费 + 新增方案年度保费`。
- 只统计当前有效且未来仍需缴纳的已有保费。已经缴清、趸缴已完成的保单不计入未来年度
  负担；月缴、季缴、半年缴统一年化；剩余缴费不足一年时按实际剩余期数计算。
- 预算容忍系数 `budget_tolerance_factor` 固定为 `1.10`。
- `G03` 的输出只称“初步可投性判断”，不能称为正式核保结论。

### 3.4 失败和外部接口边界

- 将来真实存量保单 API 或产品 API 不可用时，当前任务直接 `FAILED`，保存强类型
  `WorkflowFailure` 和稳定错误码，不自动重试；接口恢复后由操作人启动新任务。
- v12 尚未接入真实 API，不编造 URL、认证方式或请求参数，也不增加 Mock Provider、
  mock 模式或 API 兼容层。
- `G10` 只有能够由冻结的强类型事实、产品字段或确定性规则直接证明的严重冲突才阻止
  方案通过；资料不足和一般经验判断只能作为建议或待核实项。
- 不执行投保、核保、支付、保全、退保或理赔，也不承诺正式核保或正式理赔结果。

### 3.5 本次明确排除的工作

- 不新增、修改或运行测试。
- 不修改 DeerFlow、LangChain 或 LangGraph 代码。
- 不实现代码、Workflow payload 或数据库的前后版本兼容。
- 不开发真实存量保单 API、产品目录 API 或报价 API。
- 不实现报价有效期。
- 不实现更细的执行进度展示。
- v12 业务实现阶段原本不修改超时。开发者随后重新开启超时专项，最终确认公共默认值为：
  Agent 180 秒、Handler 120 秒、Capability 300 秒；显式 `None` 表示 Capability 本层无限。
  保险方案 Primary Capability 继续显式使用 300 秒。LLM 技术重试和 ServiceAgent 时限仍未
  修改。两类 Service 租约后来已在独立专项中完成配置拆分和定期续租，详见
  [Service 租约续租交接](SERVICE_LEASE_HEARTBEAT_AND_CONFIG_SPLIT_PROGRESS.md)。

### 3.6 现有 Workflow Runtime 的适配决定

开发者于 2026-08-27 确认以下三项全部按推荐方案处理：

- `PlanRecommendationTaskInputV12` 增加可选的 `customer_context_answer`，只承接阶段二
  受控 Input 回答，不出现在 `start` 的模型可见输入中；同一 Node 的前几轮状态由
  `continuation_state` 累计。
- 首次加载 Confirmation 被拒绝时，可选拒绝原因保存在 `ServiceCapabilityAttempt` 的调用
  审计中；Workflow TaskRepository 保留加载快照、差异、Interaction 和拒绝决定，但不重复
  保存拒绝原因。
- Confirmation 拒绝、Evaluator 失败和循环耗尽继续使用公共 Runtime 的顶层稳定错误码；
  领域错误码尽可能放入结构化 `issues` 和领域失败说明。蓝图补充二者的映射，不为此修改
  公共 Workflow Runtime。

## 4. 开发依据和阅读顺序

接手者必须依次阅读以下文档，不能只看本文摘要：

1. `business/docs/development-standards/WORKFLOW_BLUEPRINT_AUTHORING_GUIDE.md`
2. `business/docs/development-standards/TOOL_CALL_RELIABILITY_GUIDE.md`
3. `business/src/business_platform/verticals/insurance/plan_recommendation/docs/SERVICE_DESIGN.md`
4. `business/src/business_platform/verticals/insurance/plan_recommendation/docs/workflow_blueprints/insurance-plan-recommendation/v12.md`
5. `business/src/business_platform/verticals/insurance/plan_recommendation/docs/workflow_blueprints/insurance-plan-objective-design/v12.md`
6. `business/src/business_platform/verticals/insurance/plan_recommendation/docs/workflow_blueprints/insurance-plan-subjective-adjustment/v12.md`
7. `business/src/business_platform/verticals/insurance/plan_recommendation/docs/source_materials/SOURCE_INDEX.md`
8. 原始 Word 中的 M01、S01、S02、G02～G07、G10、S07、M03、M04 等章节。
9. 原始 Excel 的“保单字段”子表中全部 P0 字段。
10. `business/src/business_platform/workflows/README.md`

三份蓝图 revision 均为 `0.2`，状态均为 `APPROVED_FOR_IMPLEMENTATION`。开发者已在
2026-08-27 明确授权开始编码，因此蓝图中“尚未授权编码”的旧状态文字需要在文档同步
步骤里改为“已授权”；这只是状态更新，不能借机改动已批准的业务设计。

## 5. 旧实现与目标实现的断代关系

### 5.1 当前旧实现

当前 `plan_recommendation/workflow.py` 注册两个 v11 Workflow：

- `insurance-plan-recommendation/11`：主 Workflow；
- `insurance-plan-pricing-convergence/11`：保额分配和保费试算子 Workflow。

旧主 Workflow 包含 `review-profile-draft` 和 `archive-profile`。接受 Review 后会更新正式
客户档案。这个行为与 v12“只在任务快照中补全、不自动写回正式档案”冲突，必须删除，
不能保留成隐藏兼容路径。

### 5.2 v12 目标实现

只注册以下三个 Workflow：

- `insurance-plan-recommendation/12`：九个主节点；
- `insurance-plan-objective-design/12`：六个客观方案节点；
- `insurance-plan-subjective-adjustment/12`：五个主观调整节点。

旧 `insurance-plan-pricing-convergence`、旧节点 ID、旧模型字段、旧 Skill 版本和旧恢复逻辑
全部退出当前 Catalog。新代码不读取或转换 v11 Task payload。

### 5.3 服务层同步升级

按已批准的 `SERVICE_DESIGN.md`：

- `insurance.plan-recommendation` 服务版本升级到 `8`；
- Primary Capability `insurance.plan-recommendation.primary` 升级到 `8`；
- TargetPolicy 升级到 `7`；
- Capability 输出的正式结果改为 `FinalInsurancePlanDeliverable`；
- `start` 输入改为 v12 根输入，不再沿用旧版 `coverage_needs` 和 `premium_budget` 启动字段；
- `respond` 必须覆盖 v12 的 Confirmation、Input 和两个 Workflow Review，仍使用真实
  `interaction_id`、真实 Candidate revision 和现有 Continuation 安全边界。

## 6. 预计代码组织

代码组织可以比旧的单个 3,600 多行文件更清楚，但不得改变蓝图语义。当前计划是：

- `verticals/insurance/models.py`：增加 `CustomerTypePrimary`、`CustomerType`、
  `FocusTopic`，并给 `CustomerProfileFacts` 增加可空字段。
- `plan_recommendation/models.py`：新增 v12 Workflow 使用的封闭 Pydantic Model。这里集中
  管理快照、Draft、方案、保费、初步可投性、G07/G10、最终话术和行动建议等合同。
- `plan_recommendation/rules.py`：放只做确定性计算和校验的规则，例如快照 fingerprint、
  存量保费年化、预算容忍计算、档案与保单差异、保护字段检查和方案派生合计。
- `plan_recommendation/workflow.py`：定义三个 `TaskDefinition`、二十个 Node 的 Handler、
  Evaluator、Review prompt builder、两个 MAPPER 调用边和三份 Registration。
- `plan_recommendation/__init__.py`：只导出 v12 的公开常量、正式结果和装配函数。
- `verticals/insurance/service.py`：注册三份 v12 Workflow，并按 v12 根输入启动任务；删除旧
  档案 Review 写回保护和 `archive-profile` 相关装配。
- `verticals/insurance/plan_service.py`：升级 Service/Capability/TargetPolicy 版本，更新
  `start`、`respond` 和最终输出投影，同时保留现有主体解析、目标定位、Continuation、
  Attempt、Probe 和完成策略。
- 相关 README、`AGENTS.md` 和批准记录：只同步已经真实实现的 v12 架构与状态。
- 实现完成后新增 `DESIGN_CODE_CHECKLIST.md`，逐项核对三份蓝图与代码；它不是测试报告。

如果实际盘点发现上述拆分会造成循环导入或必须修改公共 Workflow Runtime，先停止并在本文
记录原因，再向开发者确认。不能为了省事修改 DeerFlow/LangChain/LangGraph，也不能静默
改变已批准拓扑。

## 7. 分步实施计划与实时状态

### 步骤 1：完整读取规范、设计、蓝图和原始资料

状态：**已完成**

已完成：

- 完整阅读两份强制开发规范；
- 完整阅读 `SERVICE_DESIGN.md` 和三份 v12 工作流蓝图；
- 使用只读方式读取 Word 正文和表格；
- 读取 Excel“保单字段”子表，只保留 `优先级=P0` 的字段；
- 明确原始资料是参考材料，开发者当前确认和批准蓝图优先。

### 步骤 2：创建本进度与交接文档

状态：**已完成**

已完成：

- 创建本文档；
- 写明目的、已确认决定、排除范围、断代关系、预计代码组织和分步计划；
- 记录“超时改动本次不做”和“禁止测试、禁止改 DeerFlow/LangChain/LangGraph”；
- 在任何业务代码修改前建立可接手的进度基线。

### 步骤 3：盘点旧代码并冻结详细实现映射

状态：**已完成**

已经确认：

- 旧代码是 v11 主 Workflow 加 pricing 子 Workflow，新设计是三个 v12 Workflow；
- 旧版会归档档案，v12 不能写回正式档案；
- `CustomerProfile` 存在于主体记忆 JSON 中，增加两个可空字段不需要新增 SQL 列；
- `plan_service.py` 当前只识别旧版 `coverage_needs`、`premium_budget` 和档案冲突输入，
  必须换成 v12 强类型交互回答；
- 当前正式输出为 `FinalPlanReportOutput`，必须改成 `FinalInsurancePlanDeliverable`；
- 现有 Service TargetPolicy、Continuation 和 Probe 的安全骨架可以保留，但版本和领域
  输入输出必须断代升级；
- 已核对公共 `SkillNeedsInput`、`WorkflowInteractionResponse`、Input 合并、Confirmation、
  Review、Convergence、`WorkflowHandlerExecutionError` 和 MAPPER 的执行方式；
- `InputRequest.path` 只是定位请求的路径。操作人的回答最终会作为 `input_patch` 合并进
  `TaskInstance.input_data`，并再次由当前 `TaskDefinition.input_model` 校验；
- `SkillNeedsInput.continuation_state` 可以保存同一 Node 在多轮补充过程中的服务端中间状态，
  适合累计阶段二前几轮已经确认的事实；
- 公共 Confirmation 回答目前只有 `approved: bool`，没有“拒绝原因”字段；
- 公共 Runtime 对 Confirmation 拒绝、Evaluator 判定失败和循环耗尽分别使用固定的顶层
  `WorkflowFailure.reason_code`：`workflow_confirmation_rejected`、
  `workflow_candidate_evaluation_failed` 和 `workflow_loop_exhausted`。

本轮盘点发现三处“蓝图文字比现有公共 Runtime 能表达的内容更多”的差异，详见第 9 节。
它们不影响五阶段业务流程和三个 Workflow 的 DAG，但会影响跨轮回答如何保存、拒绝原因
保存在哪里，以及失败时顶层错误码使用领域名称还是公共 Runtime 名称。开发者已经批准
第 9 节的全部推荐方案，可以据此继续冻结实现映射。

已冻结的实现取舍：

- 阶段二使用 `customer_context_answer: CustomerContextAnswerBatch | None` 承接每轮回答，
  `plan_service.py` 的动态 Schema 只在真实 INPUT Continuation 中展示该答案；
- M4 仍使用公共 Confirmation，拒绝原因只在 `ServiceCapabilityAttempt` 中留审计；
- 公共顶层失败码保持不变，领域码通过 Handler failure、Evaluator issues 和领域说明映射；
- 旧 `_dependency_output`、金额格式化、稳定 JSON fingerprint 和存量保费计算思路可以按 v12
  合同重写复用，不能直接保留旧 Model；
- 旧 `review-profile-draft`、`archive-profile`、三方合并、档案冲突 Input、
  `insurance-plan-pricing-convergence/11`、单 `balanced` 旧档位模型、旧 claims/final report
  合同和 v11 Prompt 全部删除；
- `plan_service.py` 中的主体解析、TargetPolicy、真实 Interaction 定位、Continuation、
  `ServiceCapabilityAttempt`、只读 Probe 和 `RETURN_IMMEDIATELY` 骨架保留，领域输入输出和版本
  断代替换；
- 三个 v12 Workflow 分别只绑定自己 DAG 使用的 Skill、Evaluator 和 Mapper；主 Workflow
  不看见两个 child 的 AI Skill，child 不看见客户档案记忆；
- `InsuranceService` 不再安装 `PlanReviewCustomerProfileWritePolicy`，因为 v12 不存在档案
  Review 写回；启动时注册三份 v12 `TaskRegistration`，根任务只传
  `customer_id/initial_request_text/as_of`。

步骤 3 没有修改业务代码，也没有运行测试。

### 步骤 4：实现客户档案新增字段和 v12 公共数据合同

状态：**已完成**

计划：

- 增加 `customer_type`、`focus_topic` 的领域 Model 和中文说明；
- 新建 v12 Workflow Model 文件，所有模型 `extra="forbid"`；
- 明确 AI Draft 与 Handler 正式输出的字段所有权；
- 所有金额使用 `Decimal`，日期使用 `date`，枚举和错误码使用稳定英文；
- 不加入全局“关键字段”标签，不修改既有必填字段语义。

实际完成：

- 在 `verticals/insurance/models.py` 新增 `CustomerPrimaryType`、`CustomerTrait`、
  `CustomerType`、`FocusTopicKind` 和 `FocusTopic`，并给 `CustomerProfileFacts` 增加两个
  可空字段；没有增加全局关键字段标签，也没有增加数据库列；
- 新建 `plan_recommendation/models.py`，集中定义三个 v12 Workflow 的根输入、阶段二批量
  回答、客户上下文快照、存量保单快照、产品快照、客观/主观方案、保费结果、G07/G10、
  话术和最终交付合同；
- `PlanRecommendationTaskInputV12.customer_context_answer` 只承接现有 Runtime 的跨轮
  Input 合并，不改变 `start` 的业务输入；
- 所有模型可调用输入和正式输出都使用封闭 Pydantic Model，没有使用 `Any`、开放字典或
  允许模型填写的 Runtime ID；
- AI Draft 不包含快照 ID、revision、fingerprint、金额合计和 Evaluator 结论，这些字段
  明确留给 Handler。

本步骤没有修改测试，也没有运行测试。

### 步骤 5：实现确定性规则和共享 Handler 边界

状态：**已完成**

计划：

- 实现 fingerprint、引用校验和不可变快照装配；
- 实现 P0 存量保单字段对应的任务快照合同；
- 实现未来年度保费纳入/排除与年化公式；
- 实现 `maximum_amount × 1.10` 和预算偏差；
- 实现档案 `policies` 与存量保单快照的差异展示；
- 实现保护字段、只加保、非负金额和产品快照白名单校验。

实际完成：

- 新建 `plan_recommendation/rules.py`，集中实现稳定 ID、规范 JSON、fingerprint、快照引用
  和带领域 `reason_code/issues` 的 `WorkflowHandlerExecutionError`；
- 保留 AI 生成的原始存量保单快照，同时建立规范化快照；`is_effective` 不采信 AI 布尔值，
  由状态和日期重新计算；
- 档案保单与存量保单按保单标识比较，所有差异都明确写出“本次计算采用存量保单快照”；
- 已有未来年度保费只计算 `[as_of, as_of + 12个月)` 内仍需缴纳的期数，缴清和已完成趸缴
  排除，月/季/半年/年缴按实际剩余期数计算，避免边界日多算第 13 个月或第 2 个年度；
- `calculate_premium` 明确输出已有、新增、合计、原预算、`1.10` 容忍上限、超额金额、
  超额比例和逐行计算依据；
- 阶段二高风险字段只能通过销售人员确认满足，M5 的 AI 假设只允许进入明确的低风险目录；
- 方案装配会核对成员、保单、产品、保障维度、责任、附加险、期限、缴费方式和保额范围，
  模型不能引用冻结产品快照之外的数据；
- G10 的冻结事实引用使用可定位路径，产品/责任引用必须来自当前方案；后续调整移除冲突
  对应产品或责任后，该冲突降为待复核事项，不会永久卡死后续 Run；
- 保护字段 fingerprint、只加保动作、产品引用、预算和快照引用统一由确定性规则生成。

本步骤没有修改或运行测试。

### 步骤 6：实现客观方案子 Workflow

状态：**已完成**

计划：

- 实现 O1～O6 六个节点、对应 Skill、Handler 和输出合同；
- O1/O2/O3 并行；O4 合并 G04、G05 和报价所需基础 G07；G03 贯穿设计；
- O5 是明确的确定性 `calculate-premium` Node；
- O6 装配唯一 Candidate，确定性 Evaluator 只消费 O5 数据，不重复计算；
- Workflow Convergence 最多三个 Run，旧 Run 保留；
- 产品快照首个 Run 生成一次，后续 Run 使用 `REUSE`，不重复生成。

实际完成：

- 建立 `insurance-plan-objective-design/12`，固定为 O1～O6 六个节点；
- O1、O2、O3 并行执行，分别生成只加保存量位置、初步可投性判断和一次性中国平安产品
  快照；O3 后续 Run 只能提交上一 Candidate 的真实 snapshot ID 和 fingerprint 执行
  `REUSE`；
- O4 把 G04、G05 和报价必需的基础 G07 合并为一份完整方案 Draft，Handler 回填可信产品、
  成员、保额、保费、ID、合计、warnings 和 fingerprint；
- O5 是明确的确定性保费节点，O6 只装配同一 Run 的强类型结果；
- 确定性 Evaluator 只读取 O5/O6 结果：超过 `maximum × 1.10` 时重跑完整 Workflow，
  已有保费本身已超过容忍上限时转人工说明，其余 Candidate 进入完整人工 Review；
- Workflow Convergence 上限为三个完整 Run，正式结果节点为
  `assemble-objective-plan`，结果合同为 `ObjectiveInsurancePlanResult`。

本步骤没有修改或运行测试。

### 步骤 7：实现主观调整子 Workflow

状态：**已完成**

计划：

- 实现 S1～S5 五个节点；S1 的 G10 与 S2 的 G07 并行；
- 只有有强类型证据的 G10 严重冲突阻塞，其余进入 warning；
- S3 允许调整全部业务方案字段，但不接收系统派生字段或受保护上下文；
- S4 每次重新计算并复核初步可投性、理赔情景和预算；
- S5 形成完整 Review；Workflow Convergence 最多五个 Run。

实际完成：

- 建立 `insurance-plan-subjective-adjustment/12`，固定为 S1～S5 五个节点；
- S1 与 S2 并行生成 G10 理赔情景核验和 G07 结构建议；首个 Run 检查客观方案，后续 Run
  检查上一版调整方案，避免已经改掉的冲突被反复从初始方案重新带回；
- G10 只有同时引用冻结事实和当前产品/责任的 `DETERMINISTIC_CONFLICT` 才能成为 blocker，
  `ADVISORY/UNKNOWN` 只进入 warning，正式结论始终声明“不是正式理赔结论”；
- S3 的 Tool Schema 只含可修改的业务方案字段，不含客户事实、主题、预算、系统 ID 或
  派生合计；S4 每次重新计算保费并复核引用、只加保、G03、G10 和预算；
- Service TargetPolicy 会在消费阶段四 Review 前拒绝明确要求修改客户事实、主题或预算的
  指令，原 Review 保持待答；
- S5 完整展示 G07、G10、变化摘要、逐产品责任/成员/保额/保费/期限和预算偏差；
- Workflow Convergence 上限为五个完整 Run，正式结果节点为
  `assemble-adjusted-plan`，结果合同为 `AdjustedInsurancePlanResult`。

本步骤没有修改或运行测试。

### 步骤 8：实现主 Workflow 和两个确定性 MAPPER

状态：**已完成**

计划：

- 实现 M1～M9 九个节点；
- 实现正式档案快照、AI 存量保单快照、差异核对和首次确认；
- 实现最多三轮补全、客户判型、主题锁定、预算水温和高风险缺失失败；
- 实现客户上下文 Review 最多三个 Candidate；
- 通过 MAPPER 精确调用客观和主观两个 v12 Subworkflow，不使用 LLM handoff 或回退；
- 最终输出完整方案、话术、假设账本和下一步行动建议。

实际完成：

- 建立 `insurance-plan-recommendation/12` 的 M1～M9 九节点 DAG；M1/M2 并行加载，M3/M4
  核对并确认，M5/M6 补全并审核，M7/M8 串联两个 child，M9 形成最终交付；
- M1 只从根任务冻结的 `TaskMemoryContext` 读取正式档案，不刷新、不写回；M2 每个新任务
  只生成一次存量保单并保存 raw/normalized 两份快照；
- M4 使用一次 Confirmation；M5 通过 `customer_context_answer` 和
  `continuation_state` 完成最多三轮批量补充，三轮后仍缺高风险资料时产生
  `CRITICAL_CUSTOMER_CONTEXT_INCOMPLETE` 领域失败；
- M6 最多产生三个 Review Candidate，首个 Candidate 不采纳 AI 自由修改，后续只允许按
  Review instructions 逐字段修改任务快照，接受后计算保护 fingerprint；
- 两条 Subworkflow 调用边都使用父 Workflow 局部注册的确定性 MAPPER，child 输入经过精确
  Pydantic Model 校验，不使用 LLM handoff 或失败回退；
- M9 不重写已审核方案，只生成 S07 话术和 M04 行动，并汇总 M03 假设账本、warnings 和
  三类快照引用；
- 主 Workflow 没有 Workflow Convergence，因此按公共 Runtime 约束不设置
  `TaskDefinition.result_step_id/result_model`；Service 从固定终点
  `assemble-final-deliverable` 读取并校验 `FinalInsurancePlanDeliverable`。

本步骤没有修改或运行测试。

### 步骤 9：升级 Service、Capability 和保险应用服务装配

状态：**已完成**

计划：

- 服务、Primary Capability 和 TargetPolicy 升级到批准版本；
- 替换 `start` 和 Interaction Answer Model；
- 保留现有 `RETURN_IMMEDIATELY`、TargetPolicy、Continuation、Attempt 和只读 Probe；
- `InsuranceService` 同时注册三个 v12 TaskDefinition；
- 删除旧 pricing 子 Workflow、档案归档和写回保护装配；
- 不修改公共 Service Runtime 或 Workflow Runtime，除非发现蓝图无法由现有公开接口表达；
  如发生这种情况必须先向开发者确认。

实际完成：

- 服务版本升级到 `8`，Primary Capability 升级到 `8`，TargetPolicy 升级到 `7`；旧版本
  Invocation/Run 不进入新版本候选，不做恢复兼容；
- `StartPlanCommand` 只让 ServiceAgent 提交 `customer_id`；根任务的
  `initial_request_text` 直接使用可信 `ServiceRequest.user_request`，`as_of` 使用任务
  创建时的服务器日期；
- Input 回答只保留 `customer_context_answer`，旧 `coverage_needs`、`premium_budget` 和
  `profile_conflict_resolution` 回答合同已经移除；Confirmation 增加可选拒绝原因，但只
  留在 `ServiceCapabilityAttempt`；
- Capability 完成输出改为 `FinalInsurancePlanDeliverable`，动态模型 Schema 只向真实
  Input Continuation 展示当前答案类型；
- 保留主体解析、创建前档案检查、确定性 TargetPolicy、真实 Interaction 定位、Continuation、
  Attempt、只读 Probe 和 `RETURN_IMMEDIATELY`；
- `InsuranceService` 同时注册主/客观/主观三个 v12 TaskDefinition，删除旧
  `PlanReviewCustomerProfileWritePolicy` 和档案归档装配；
- 没有修改公共 Service Runtime、Workflow Runtime、DeerFlow、LangChain 或 LangGraph；
- 按最新指令保留现有 Capability `execution_timeout_seconds=300`，本次没有继续修改任何
  超时默认值或重试行为。

本步骤没有修改或运行测试。

### 步骤 10：同步文档、批准状态和架构说明

状态：**已完成**

计划：

- 把三份蓝图和 `SERVICE_DESIGN.md` 的编码授权状态改为已授权/正在实现或已实现；
- 更新方案推荐 README、保险 README 和根 `AGENTS.md` 中已经过时的 v9/v11 说明；
- 明确超时相关实现仍延期，不能把它写成已完成；
- 不改变蓝图 revision 中已经批准的业务规则。

实际完成：

- 更新方案推荐 `docs/README.md`、蓝图索引、三份蓝图的编码授权和第 18 节实现映射，实际
  Python 名称、文件位置和 Runtime 适配差异已经写清；在核对表完成前，正式状态仍保持
  `APPROVED_FOR_IMPLEMENTATION`；
- 更新 `SERVICE_DESIGN.md`，明确同步业务流程已经实现，但 Agent 180 秒、Handler 120 秒和
  Capability 无总时限的代码改造已经延期；当前显式 `execution_timeout_seconds=300` 没有在
  本次改动中移除；
- 更新保险领域 README、Workflow 技术指南和根 `AGENTS.md`，当前架构改为主 9 节点、客观
  6 节点、主观 5 节点三个 v12 Workflow；旧 pricing Subworkflow、档案归档和 Review 写回
  只作为历史对象保留，不再描述为当前实现；
- 更新 Business 文档索引、工作流蓝图规范的当前试行状态、总开发方案和新手架构导读，消除
  “尚未授权编码”的过时当前状态，同时保留变更记录中的历史事实；
- 更新少量代码注释和销售人员提示，把旧版档案 Review 写策略以及“用户/客户操作系统”的
  模糊说法改成 v12 的真实边界。

本步骤没有修改或运行测试。

### 步骤 11：只做静态检查，不做测试

状态：**已完成**

计划：

- 只检查 Python 语法、导入关系、格式和 `git diff --check`；
- 不运行 pytest、测试收集、真实 Workflow、LLM、数据库写入或网络请求；
- 若静态工具会导入并执行应用副作用，则不运行并在本文记录。

实际完成：

- 使用 `business/.venv/bin/python -m py_compile` 检查本次修改的 7 个 Python 文件，全部通过；
- 使用 Ruff 的 `F`、`I`、`B`、`SIM`、`DTZ`、`RUF022` 规则检查同一组文件，全部通过；
- 使用 `ruff format --check` 检查同一组文件，全部通过；
- 只在内存中构造三份 `TaskRegistration`、`WorkflowCatalog` 和 `WorkflowEngine`，启动期静态
  校验通过：主
  Workflow 为 9 个节点且没有 Workflow 级正式结果 Step，客观 Workflow 为 6 个节点且结果
  Step 是 `assemble-objective-plan`，主观 Workflow 为 5 个节点且结果 Step 是
  `assemble-adjusted-plan`；
- 使用未初始化的 `InsuranceService` 占位对象只构造静态 Service 注册项，没有调用 Handler、
  Repository、模型或网络；确认 Service 版本 `8`、Capability 版本 `8`，并确认当前显式
  `execution_timeout_seconds` 仍为 `300.0`；
- `git diff --check` 通过。第一次执行曾发现本文第 5 行有一个行尾空格，修正后重新执行通过；
- 没有运行 pytest、测试收集、真实 Workflow、LLM、数据库写入或网络请求。
- 最终并发改动加入 M4 Human escalation 后，再次静态创建 `WorkflowEngine`，确认
  `_LOADED_CONTEXT_HUMAN` 和 Prompt builder 可解析；仍未运行任何 Workflow 或测试。

### 步骤 12：生成“设计—代码核对表”并完成最终交接

状态：**已完成**

计划：

- 新建 `docs/DESIGN_CODE_CHECKLIST.md`；
- 逐项映射三个 TaskDefinition、二十个 Node、输入输出、Interaction、Convergence、
  Subworkflow Mapper、错误码、数据快照和 Service Capability；
- 明确哪些项目只完成静态核对，哪些仍需以后运行验证；
- 更新本文为“已完成”或清楚列出未完成项、原因和下一条可执行操作。

实际完成：

- 新建 `plan_recommendation/docs/DESIGN_CODE_CHECKLIST.md`，逐项核对 Service/Capability、三个
  TaskDefinition、20 个 Node、主要输入输出 Model、Prompt 合同、两个 MAPPER、六类 Interaction、
  四套 Convergence、主体记忆、字段所有权、副作用和失败恢复；
- 记录 6 项已解决的 Runtime/命名/平台装配映射偏差和 1 项开发者明确批准的例外；
  `blocking` 偏差为 0；
- 把阶段二 `customer_context_answer`、Confirmation 拒绝原因审计位置、公共顶层失败码、主
  Workflow 结果投影和标准 `workflow_feedback` 等实际适配同步回蓝图；
- 把服务设计、三份蓝图和各级文档索引的当前状态更新为 `IMPLEMENTED`；
- 最终交接明确保留三个后续边界：真实 API 需要新版本，超时/重试需要单独工作，真实运行和
  业务验收本次没有执行。
- 最终检查期间，工作区并发出现了 `business/README.md`、
  `business/tests/test_plan_recommendation_workflow.py` 和 M4 Human escalation 的修改。本任务没有
  编辑或运行该测试；保留这些外部修改，并用直接 Engine 静态装配确认当前 M4 注册可解析。

本步骤没有修改或运行测试。

### 步骤 13：落实公共超时默认值并同步设计—代码记录

状态：**已完成**

计划：

- 把 `SkillDefinition.agent_timeout_seconds` 默认值改为 180 秒；
- 把 `SkillDefinition.handler_timeout_seconds` 默认值改为 120 秒；
- 把 `ServiceCapabilityDefinition.execution_timeout_seconds` 默认值改为 `None`，并让执行器把
  `None` 解释为“不设置 Capability Handler 总时限”；
- 保留保险方案 Primary Capability 的显式 300 秒配置；
- 同步服务设计、三份蓝图和设计—代码核对表，不修改或运行测试。

实际完成：

- `SkillDefinition` 两个公共默认值已经改为 180 秒和 120 秒；未显式覆盖的 v12 Skill 会使用
  这两个值；
- `ServiceCapabilityDefinition.execution_timeout_seconds` 已改为 `float | None`，公共默认值为
  `None`；具体 Capability 仍可配置 0～1800 秒范围内的正数；
- Capability Executor 在 `None` 时不启动总倒计时；有限时限到期时仍返回 Capability 超时，
  Handler 自己抛出的 `TimeoutError` 不再被误写成这一层的总时限错误；
- 保险方案 Primary Capability 的 `execution_timeout_seconds=300` 保持不变。它只包围一次
  Capability Handler 调用，不是整个跨轮对话的总时长；
- `SERVICE_DESIGN.md` 和三份蓝图同步到 revision `0.3`，TaskDefinition 版本仍为 `12`；原
  `DEV-006` 延期例外已在设计—代码核对表中改为 `resolved`；
- 没有修改或运行测试，也没有修改 LLM 技术重试、ServiceAgent 时限、请求 Receipt 租约或
  Invocation 租约。

### 步骤 14：把 Capability 公共默认值改回 300 秒

状态：**已完成**

计划：

- 只把 `ServiceCapabilityDefinition.execution_timeout_seconds` 的公共默认值从 `None` 改回
  300 秒；
- 保留 `float | None` 类型和“显式 `None` 表示本层无限”的执行逻辑；
- 保留保险方案 Primary Capability 的显式 300 秒配置；
- 同步服务设计、三份蓝图、核对表和交接记录，不修改租约和测试。

实际完成：

- Capability 公共默认值已经改回 `300.0` 秒；正数仍限制在 0～1800 秒范围内；
- Executor 对显式 `None` 的处理没有删除，仍会关闭这一层的总倒计时；
- 保险方案和教学服务已有的显式 300 秒配置均保持不变；
- `SERVICE_DESIGN.md` 和三份蓝图同步到 revision `0.4`，TaskDefinition 版本仍为 `12`；
- 没有修改或运行测试，也没有修改请求 Receipt 或 Invocation 租约。

## 8. 接手者的下一条操作

本次任务没有剩余的必做步骤。若以后继续工作，应按独立事项选择其一：接入真实保单/产品/报价
API 并发布新 TaskDefinition/蓝图版本；继续讨论 LLM 技术重试；或者在
开发者明确授权后开展运行验证和测试。不能把其中任何一项当成本次工作的隐含续作。

在步骤 3 结束前不要修改业务代码。如果发现任何会改变客户事实、方案金额、阻塞条件、
Interaction 行为、Convergence 上限、外部数据来源或正式输出内容的新选择，先把问题写入
本文“待开发者确认”并向开发者提问。纯代码拆分、命名细化和注释组织不需要重复确认，
但不能借这些技术调整改变蓝图行为。

## 9. 已确认的 Runtime 适配事项

状态：**开发者已于 2026-08-27 全部按推荐方案批准，不再阻塞编码。**

### 9.1 阶段二多轮补充答案放在哪里

蓝图把 `PlanRecommendationTaskInputV12` 定义为只含 `customer_id`、
`initial_request_text` 和 `as_of`，同时设置 `extra="forbid"`。但是现有 Runtime 会把每次
Input 回答合并到 `TaskInstance.input_data`，再用同一个 `TaskDefinition.input_model` 校验。
如果不增加一个可选字段，阶段二的回答会因为“根输入合同没有这个字段”而被拒绝。

**推荐决定**：给 `PlanRecommendationTaskInputV12` 增加可选字段
`customer_context_answer: CustomerContextAnswerBatch | None`。它不出现在 `start` 的模型
可见输入里，只供阶段二受控 Input 回答使用；每轮提交当前完整回答批次，Handler 用
`continuation_state` 累计前几轮已经确认的内容。这样无需改公共 Runtime，也不会让销售人员
在启动任务时填写该字段。

未采用本方案时，另一条路是修改公共 Workflow Runtime，把 Input 回答另存到任务输入之外。
这会扩大本次改动范围，也会改变所有 Workflow 的公共行为，因此不推荐。

### 9.2 首次加载确认被拒绝时，拒绝原因保存在哪里

蓝图要求 `RejectLoadedContext` 可以填写原因，并把原因保存在 `TaskRepository`。但现有
`WorkflowInteractionResponse` 的 Confirmation 分支只有 `approved: bool`，任务内没有承接
拒绝原因的字段。Service 层虽然可以接收原因并把它保留在
`ServiceCapabilityAttempt` 的完整调用参数中，但公共 Runtime 不会把它转写到 Workflow
TaskRepository。

**推荐决定**：仍使用现有 Confirmation。允许 Service 的拒绝回答携带可选原因，原因保存在
`ServiceCapabilityAttempt` 审计记录中；Workflow TaskRepository 保留原始档案、原始保单
快照、差异、Interaction 和“已拒绝”决定，但不重复保存拒绝原因。同步修正蓝图中“拒绝原因
也保存在 TaskRepository”的表述。这样不需要为了一个说明字段修改公共 Runtime。

如果必须让拒绝原因也进入 TaskRepository，就需要扩展公共 Confirmation 回答和状态归约，
这不是单纯的方案推荐领域代码修改。

### 9.3 拒绝和循环耗尽时使用哪一层错误码

蓝图写了 `LOADED_CONTEXT_REJECTED`、`CUSTOMER_CONTEXT_REVIEW_EXHAUSTED`、
`OBJECTIVE_PLAN_CONVERGENCE_EXHAUSTED`、`ADJUSTED_PLAN_REJECTED` 等领域错误码；现有公共
Runtime 对这些通用分支使用固定的顶层 `WorkflowFailure.reason_code`。如果要求这些领域码
全部成为顶层错误码，就要给 Confirmation 和 Convergence 公共定义增加新的配置，再修改
Runtime 的失败归约逻辑。

**推荐决定**：不修改公共 Runtime。顶层 `WorkflowFailure.reason_code` 继续使用公共稳定码；
领域错误码在能够承载结构化问题的 Evaluator 分支写入 `WorkflowFailure.issues[*].reason_code`，
并在领域可见的失败说明中保留。Confirmation 拒绝若当前公共结构不能承载 `issues`，就保留
公共顶层码和清楚的领域说明，不伪造一个 Handler 失败。同步把蓝图写成“领域失败标识与
公共顶层错误码的映射”，避免文档承诺代码做不到的行为。

以上三项已全部获得开发者明确同意。实现和文档同步时必须按这些决定执行，不能又改回
“扩展公共 Runtime”的方案。

## 10. 开始时的工作区基线

开始时 `git status --short` 显示的改动全部是本次编码前已存在的文档工作：

- `AGENTS.md`；
- `business/docs/README.md`；
- `business/docs/architecture/WORKFLOW_BLUEPRINT_DRIVEN_DEVELOPMENT_PLAN.md`；
- `business/docs/development-standards/README.md`；
- `business/docs/development-standards/WORKFLOW_BLUEPRINT_AUTHORING_GUIDE.md`；
- 四个工作流蓝图模板/核对表模板；
- 方案推荐的 `docs/README.md`、`SERVICE_DESIGN.md`、`SOURCE_INDEX.md`、蓝图索引和三份
  v12 蓝图；
- 教学服务的 `SERVICE_DESIGN.md`、蓝图索引和三份 v6 蓝图。

本文是本次实现新增加的第一个文件。后续任何代码改动都应在相应步骤下登记，不能把上述
已有文档改动误算为本次实现产物，也不能回退它们。

## 11. 当前已修改文件

- `business/docs/work-progress/INSURANCE_PLAN_RECOMMENDATION_V12_BREAKING_UPGRADE_PROGRESS.md`
  - 新建并持续更新本文。
- `business/src/business_platform/verticals/insurance/models.py`
  - 新增正式客户档案可选的客户类型和关注主题结构。
- `business/src/business_platform/verticals/insurance/plan_recommendation/models.py`
  - 新建三个 v12 Workflow 共用的封闭数据合同。
- `business/src/business_platform/verticals/insurance/plan_recommendation/rules.py`
  - 新建确定性快照、关键字段、差异、金额、产品引用和方案校验规则。
- `business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py`
  - 断代替换为三份 v12 TaskDefinition、二十个 Node、两个 MAPPER 和三套 Convergence。
- `business/src/business_platform/verticals/insurance/plan_recommendation/__init__.py`
  - 只导出 v12 的公开合同和装配入口。
- `business/src/business_platform/verticals/insurance/service.py`
  - 注册三个 v12 Workflow，按 v12 根输入启动任务，删除旧档案归档装配。
- `business/src/business_platform/verticals/insurance/plan_service.py`
  - 升级 Service/Capability/TargetPolicy 和 v12 交互、结果投影。
- `business/src/business_platform/verticals/insurance/README.md`、方案推荐 `docs/`（包括
  `DESIGN_CODE_CHECKLIST.md`）、
  `business/src/business_platform/workflows/TECHNICAL_GUIDE.md`、根 `AGENTS.md` 和 Business
  文档索引/试行状态说明
  - 同步当前 v12 架构、实现映射、`IMPLEMENTED` 状态和当前超时配置；核对表完整记录
    设计—代码证据和偏差。
- `business/src/business_platform/workflows/models.py`
  - Agent/Handler 公共默认值改为 180/120 秒。
- `business/src/business_platform/services/models.py`、`services/execution.py`
  - Capability 公共默认值最终为 300 秒；显式 `None` 仍实现“不设置本层总时限”的语义。

## 12. 当前风险和验证缺口

- 三份蓝图和 v12 代码已经完成静态对应；真实运行尚未验证，因此不能把静态一致性等同于
  业务流程已经在线运行通过。
- v12 有二十个 Node，模型合同较多。若让单个 Tool 一次生成过大的完整对象，可能重现旧版
  Provider 输出截断问题；应保持蓝图规定的 Draft/Handler 分工，不能合并成一个巨型 Node。
- 本次按要求不运行测试和真实 Workflow。因此即使语法、导入和静态核对都通过，也不能写成
  “业务流程已经运行验证通过”。最终交接必须明确保留这个验证缺口。
- 公共 Agent/Handler/Capability 默认值最终为 180/120/300 秒；显式 `None` 表示 Capability
  本层无限；保险方案 Primary 仍显式
  使用 300 秒。v12 业务编码步骤本身没有修改 Service 租约；后续独立专项已经把 Request
  Receipt 与 Invocation 拆成两个默认 180 秒的配置，并为两者增加定期续租。该专项没有改变
  保险方案 Workflow 的业务设计，具体见
  [Service 租约续租交接](SERVICE_LEASE_HEARTBEAT_AND_CONFIG_SPLIT_PROGRESS.md)。
- 蓝图的阶段二根输入、Confirmation 拒绝原因和领域顶层失败码与公共 Runtime 的适配已经按
  第 9 节确认方案实现，并同步写入三份蓝图和设计—代码核对表；后续不得擅自改回扩展公共
  Runtime 的方案。
