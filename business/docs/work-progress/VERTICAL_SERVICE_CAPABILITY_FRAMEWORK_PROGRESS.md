# 垂直服务能力框架与客户档案服务重构：工作进度与交接说明

## 1. 当前状态速览

- 创建日期：2026-08-10
- 当前阶段：**步骤 7 已完成：代码、文档与静态审查均已收尾**
- 当前目标：在 Lead Agent 与现有 Workflow Engine 之间增加可持久化的垂直服务层，让
  Lead Agent 每个垂直领域只看见一个服务 Tool；服务内部由 `ServiceAgent` 的 LLM
  从主能力、随时能力和辅助 Workflow 对应的 `ServiceCapability` Tools 中选择实际能力。
- 已完成：公共垂直服务框架、ServiceAgent、Handler/Workflow Capability、多实例、焦点、
  服务交互、嵌套调用、内存/SQL 持久化、客户档案完整文档服务、方案推荐 Primary
  Capability、两个单一 Lead Gateway Tool、HTTP 断代接口和相关文档均已实现。
- 正在做：无。本文件已经更新为最终交接状态。
- 还要做：本次已确认范围内没有遗留编码项。具体“更新保费预算”等随时能力、第一版
  业务路由规则和旧测试文件更新均不在本次范围内。
- 验证边界：按用户要求，**不新增或修改测试代码，也不运行测试**。本次不会用测试结果
  代替交接记录；最终只进行源代码、导出、调用点和补丁格式的静态核对。

接手者应先完整阅读本文档，再执行 `git status --short`。本文档必须在每完成一个步骤后
立即更新，不允许等到最后补写。

## 2. 工作目的

当前 Lead Agent 直接看到多个领域操作 Tool，并且现有 Workflow Tool 要求 Lead Agent
选择 `start`、`respond`、`advance` 等内部生命周期 Action。这样虽然 Workflow 状态机本身
是持久化和受控的，但服务内部结构泄漏到了 Lead Agent：服务增加一个主任务、随时任务或
辅助 Workflow，Lead Agent 的 Tool 数量或单个 Tool 的 `operation` 复杂度都会增加。

本次改造完成后要达到：

1. 一个向 Lead Agent 暴露的垂直服务只生成一个 Gateway Tool；Lead Agent 只判断进入
   哪个服务，并把用户原话交给该 Tool。
2. `ServiceAgent` 以 LLM 为主要判断方式，从当前服务局部的 `ServiceCapability` Tools
   中选择主 Workflow、普通 Handler 能力或辅助 Workflow；第一版不配置具体业务路由规则，
   但保留 `ServiceRoutingRule` 扩展入口。
3. 主任务、随时任务和辅助 Workflow 在注册、权限、审计和 Tool 生成层统一为
   `ServiceCapabilityDefinition`；执行层继续区分 `HandlerExecutor` 与
   `WorkflowExecutor`。
4. 静态 `VerticalServiceDefinition` 不保存当前客户和任务；每次服务执行创建独立的
   `ServiceInvocation`，从而允许同一个服务重复执行、并行执行和受控嵌套执行。
5. `ServiceCapabilityRun` 统一记录一次能力执行；Workflow 的完整运行状态继续保存在
   `TaskInstance`，服务层只保存关联，不复制 Workflow 快照。
6. 服务级焦点按 owner、thread 和 service 隔离；焦点只是当前对话导航，不限制多个服务
   实例同时活动。无法唯一定位时保存服务级交互并向用户澄清，不能让 LLM 猜测 ID。
7. 服务之间通过结构化 Python 接口调用，不调用 Lead Tool，也不让另一个 LLM 重新解释
   已经结构化的内部请求。
8. 客户档案创建、读取、整文档更新和逻辑删除合并为一个客户档案服务 Tool；其它服务
   直接依赖 `CustomerProfileReader` / `CustomerProfileWriter`。
9. 客户档案公共更新不再接收 JSON Pointer Patch；公共基类根据完整旧/新文档在内部生成
   审计差异和字段来源，并删除 `_persist_validated_update` 临时适配。
10. 保险方案推荐先只迁移现有主 Workflow 与生命周期入口，不实现“更新保费预算”或其它
    具体随时能力，也不改变当前保险方案 DAG 的业务步骤。

如果没有这一层，Lead Agent 会继续承担服务内部路由，多个同类任务并行时需要自己维护
`task_id` 和交互 ID；其它档案服务也会继续以多个 Tool 扩大 Lead Agent 的选择范围。

## 3. 已经确认且不得自行改变的边界

1. Lead Agent 每个可见垂直服务只挂一个 Tool，不选择服务内部 `operation`。
2. ServiceAgent 的 LLM 是第一版主要路由机制；硬性权限、状态、并发、Schema 和副作用
   校验必须由确定性代码完成。
3. 路由规则通过代码参数/绑定传入，第一版为空；不是配置文件功能。
4. ServiceAgent 只看服务级 Capability Tools，不看 Workflow Node Tools。
5. 一个 Capability Definition 只生成一个 Tool；不能按客户或运行实例动态增加 Tool 数量。
6. `HandlerExecutor` 与 `WorkflowExecutor` 使用统一外观但保留不同运行语义。
7. 现有 `Subworkflow` 仍只表示 DAG 节点调用；服务级 Workflow 不复用
   `parent_task_id` / `parent_step_id`，也不新增 `TaskExecutionKind.AUXILIARY`。
8. 用户切换客户默认是同级 `ServiceInvocation` 的焦点切换；只有服务主动调用且依赖结果
   时才建立嵌套关系。
9. 不直接执行主 DAG 的任意 Node；可复用逻辑必须下沉到领域服务或 Handler。
10. 随时能力改变主结果时使用结构化协调计划标记旧结果过期，不清空历史，不使用 `jmp`。
11. 本次不实现“更新保费预算”随时任务，不改变保险方案推荐业务 DAG。
12. 客户档案公共操作是创建、读取、整文档更新和逻辑删除；不公开字段级 Mutation。
13. 不保留旧客户档案 Tool、旧 Patch API、旧数据库或旧 payload 的兼容别名。
14. 不新增或修改测试代码，不运行测试。
15. 中文文档和注释使用通俗表述；提到类、方法、属性等代码实体时保留英文名称。

## 4. 实施步骤与状态

### 步骤 1：现状清点并建立交接文档

状态：**已完成**

要做：

- 清点工作树和已有公共组件。
- 逐项定位 Workflow Model/Repository/SQL Row/Catalog、DeerFlow Tool 装配、客户档案
  CRUD 和保险方案推荐入口。
- 确定新模块边界、公开导出、断代数据库表和现有调用点迁移顺序。
- 建立并持续更新本文档。

已经做：

- 创建本文档并记录全部已确认边界。
- 确认开始编码前 `git status --short` 没有输出，工作树干净。
- 确认业务包没有单独的 `AGENTS.md`，已阅读根说明和 `backend/AGENTS.md` 的业务包边界。
- 确认 `WorkflowCatalog` 已能注册多个 Workflow，服务层不需要另建第二套 DAG Engine。
- 确认当前 `WorkflowTaskFocus` 每个 owner/task_domain/scope 只有一个指针，能够切换任务但
  没有服务维度、历史栈或服务运行实例。
- 确认 `TaskInstance.parent_task_id` / `parent_step_id` 是 DAG Subworkflow 专用关系，不能
  承载服务级嵌套。
- 确认现有 `WorkflowTaskService` 已覆盖 Workflow 的创建、查询、推进、交互、焦点和
  生命周期操作；新服务层应通过 `WorkflowExecutor` 调用它，而不是复制 DAG Engine。
- 确认现有 `WorkflowModelFactory` 只接收 `WorkflowAgentDefinition`。新服务层会复用相同
  的宿主模型创建函数，但使用独立的 `ServiceAgentDefinition` 和 `ServiceModelFactory`
  类型，不让两个 Agent 共享 Tool scope 或消息状态。
- 确认现有 SQL 持久化采用“物化查询列 + 完整 JSON payload + revision/CAS”的模式。
  服务运行实例、能力运行、交互、焦点和路由决定会沿用这套存储原则，但使用独立表，
  不把服务字段塞进 `TaskInstance`。
- 确认客户档案公共基类已经有文档级 CRUD，但 `CustomerProfileMemoryModule.update()` 仍
  接收 JSON Pointer，并依赖 `_persist_validated_update` 适配旧接口；步骤 6 会删除这条
  适配，只接受完整 `CustomerProfile`。
- 确认现有客户档案 Review 写保护位于 DeerFlow Tool，不能保护 HTTP 或内部调用；步骤
  6 会将它移动到客户档案应用服务。
- 确认保险方案推荐的现有 Primary Workflow 和其定价 Subworkflow 均保持原样；服务层
  只负责选择、关联和调用整张 Workflow，不公开任意 Node。
- 确认现有 `config.yaml` 与 `config.example.yaml` 分别挂载三个客户档案 Tool 和一个
  保险方案 Tool；步骤 5、6 会改成每个服务一个 Gateway Tool。

### 步骤 2：实现服务核心模型、Catalog 和持久化

状态：**已完成**

计划：

- 增加服务定义、能力定义、执行器定义、路由规则结果和统一执行结果模型。
- 增加 `ServiceInvocation`、`ServiceCapabilityRun`、`ServiceFocus`、服务级交互和路由
  决策模型。
- 增加内存与 SQL Repository，使用 revision/CAS 保护并发写。
- 按数据库断代原则直接更新当前业务基线和 ORM，不增加升级旧库的 migration。
- 增加 Catalog 启动期唯一性、主能力、引用和暴露边界校验。

已经做：

- 新增 `business_platform.services.models`，定义 `VerticalServiceDefinition`、
  `ServiceCapabilityDefinition`、`ServiceInvocation`、`ServiceCapabilityRun`、
  `ServiceFocus`、`ServiceInteraction` 和 `ServiceRoutingDecision` 等显式契约。
- 明确区分静态 Definition 与持久化运行快照；Definition 不保存当前客户、焦点或任务 ID。
- 增加 `ServiceExposure` / `CapabilityExposure`、Handler/Workflow 执行器类型、同实例并发
  策略、服务调用等待方式和运行状态枚举。
- 新增 `ServiceCatalog`、`ServiceRegistration` 和局部 Capability/Rule Binding；同一
  `service_id` 当前进程只允许一个活动版本，符合“不恢复旧版本运行”的断代要求。
- Catalog 会在 Tool 绑定前执行 exposure、主体要求、是否允许新建实例和 availability
  过滤；不可用能力不会先展示给 LLM。
- 新增 `ServiceRepository` 与 `InMemoryServiceRepository`，所有读取强制 owner 过滤；
  可变快照使用 revision/CAS，串行能力使用可过期执行租约，焦点最后写入获胜，路由审计
  只追加。
- 冻结 `ServiceInvocation` 创建期 owner、service、scope 和调用谱系；`subject_id` 只允许
  从空值绑定一次。冻结 `ServiceCapabilityRun` 的能力版本、实例、owner 和幂等身份。
- 新增 `SqlServiceRepository` 及五类 ORM Row。服务快照采用“高频查询列 + 完整 JSON”
  存储，Workflow 运行只保存 `workflow_task_id` 关联。
- 按数据库断代方案直接修改 `0001_business_schema.py`，加入服务实例、能力运行、焦点、
  服务交互和路由决定表；没有新增升级旧业务库的 migration。
- 已把新 Row 加入 `business_platform.persistence.models`，并建立
  `business_platform.services` 公开导出入口。

### 步骤 3：实现 ServiceAgent、规则链和 Capability 执行

状态：**已完成**

计划：

- 增加服务局部 Tool scope，按当前状态只绑定可用 Capability Tools。
- 增加 `ServiceRoutingRule` 的 PASS/SELECT/BLOCK 结果；第一版默认空绑定。
- 使用宿主提供的模型工厂创建 ServiceAgent，要求结构化 Tool Call 并限制调用轮次。
- 让 `HandlerExecutor` 保存直接结果，让 `WorkflowExecutor` 创建/恢复现有
  `TaskInstance` 并保存关联。
- 增加确定性 owner、target、Schema、availability、SideEffect 和并发校验。

已经做：

- 新增 `ServiceAgent`，为每个 `VerticalServiceDefinition` 创建独立模型和局部 Tool
  scope；模型只能看当前服务且当前状态可用的 Capability，不能看其它服务或 Workflow
  Node。
- Tool Schema 的 `arguments` 直接来自唯一 `input_model`；模型响应后再次用原 Pydantic
  Model 执行 Validator 和规范化，不维护手写的第二份业务 Schema。
- ServiceAgent 支持有界多轮 Tool 调用，能够完成“先读取完整文档，再提交整文档更新”
  等组合；同时限制模型轮数、Tool 次数、单次响应一个 Tool 和总超时。
- 增加 `service_request_user_input` 与 `service_resolve_interaction` 两个服务控制 Tool，
  让 Lead Gateway 仍只接收用户原话，具体服务交互 ID 和回答由 ServiceAgent 在局部上下文
  中处理。
- 新增 PASS/SELECT/BLOCK 规则链；领域第一版可以传空规则。规则 SELECT 也必须经过和 AI
  相同的 Schema、availability、owner、状态与执行器检查。
- 新增 `HandlerExecutor` 和 `WorkflowExecutor`。二者共用同步卸载、超时、返回类型和
  output_model 校验；普通 Handler 不能伪造 `workflow_task_id` 或返回不可恢复的 WAITING，
  Workflow 非失败结果必须关联真实任务。
- 新增 `ServiceCapabilityExecutorRegistry`，启动期要求完整且类型匹配的执行器集合。
- `requires_confirmation` 能为 WRITE/IRREVERSIBLE 能力建立通用人工确认屏障；持久化确认
  必须与能力版本、真实实例和完整参数完全一致，并在 Handler 调用前一次性绑定到唯一
  `ServiceCapabilityRun`，已消费确认不能复用。

### 步骤 4：实现焦点、交互、多实例和嵌套

状态：**已完成**

计划：

- 按 owner/thread/service 保存焦点，活动实例与焦点分离。
- 根据 Runtime 指定、用户明确主体、焦点和唯一候选定位实例；歧义时保存服务级选择交互。
- 同一服务允许重复创建、多个实例同时活动；同实例写能力串行，不同实例可并行。
- 区分用户焦点切换与服务主动嵌套，支持 AWAIT_RESULT/BACKGROUND，并限制自动调用深度与环。
- 为需要修改主任务结果的能力保留协调接口，但不实现具体保险预算动作。

已经做：

- 新增 `VerticalServiceRuntime`，统一执行规则、ServiceAgent、实例解析、能力校验、执行器
  调用、运行提交和路由审计。
- `ServiceFocus` 以 owner/scope/service 隔离并保留最多 20 个历史实例；焦点切换不结束、
  覆盖或暂停其它实例。
- 同一服务可重复创建多个 `ServiceInvocation`；相同实例的写/Workflow 能力使用可过期
  租约串行，不同实例和显式只读能力可并行。
- 实例目标可以来自可信指定 ID、明确 subject、服务焦点或唯一活动候选；多个候选且模型
  没有给出真实 ID 时创建持久化 SELECTION，不按最近更新时间猜测。
- 服务级 INPUT/SELECTION/CONFIRMATION 与 WorkflowInteraction 分开持久化；回答时复核
  owner、service、scope、类别、候选白名单和 revision。
- `invoke_internal()` 为服务间结构化调用提供不经过第二个 LLM 的入口，但仍执行 exposure、
  Schema、availability、owner、租约、深度和环校验。
- 服务主动嵌套使用独立 parent/root/return/depth/call_mode 字段，并禁止自动嵌套同一
  service + subject；用户临时切换客户仍是同级实例和焦点切换。
- 已增加 `ServiceCoordinationPlan` / `ServiceCoordinationRecord`。随时能力成功后可以对同一
  实例的真实 Run 追加 `MARK_STALE` 或 `CLEAR_STALE` 事件；事件与来源 Run 结果在同一
  revision 保存，不删除目标输出、不回跳 Node。ServiceAgent 会看到归约后的失效状态。
  当前没有实现任何保险预算随时任务，也没有公开 Node ID。

### 步骤 5：实现 DeerFlow Gateway Tool 并迁移保险方案推荐

状态：**已完成**

计划：

- 增加通用的一个服务一个 Lead Tool 的 DeerFlow 适配器。
- Lead Tool 只接收用户原话和 Runtime，不要求 Lead Agent 选择内部 Action。
- 将现有保险方案推荐注册为 Primary Capability；当前定价 Subworkflow 仍留在原 DAG。
- 让 ServiceAgent 处理启动、继续、交互回答、状态和焦点，删除旧 Tool 的内部生命周期泄漏。
- 同步 Lead Tool 配置和说明，不新增任何具体随时能力。

已经做：

- `WorkflowPersistenceBundle` 已增加与其它 Repository 同模式的 `service_repository`；
  SQL 和内存启动不会出现 Workflow 已持久化、服务实例却只在内存的混装。
- 新增 `create_deerflow_service_model()`，ServiceAgent 可继承宿主默认模型，但会从未绑定
  Tool 的原始模型配置创建独立逻辑模型，不能看到 Workflow Step Tool。
- DeerFlow 保险生命周期已同步装配 `VerticalServiceRuntime`，并与 `InsuranceService`
  共用一次启动选择出的 Repository 组合；关闭和失败回滚会同时清理两个 Handle。
- 新增通用 `execute_vertical_service_request()`。具体 Lead Gateway Tool 只保留名称、业务
  说明和 `user_request`，owner/thread/scope 均从可信 Runtime 注入。
- 新增 `insurance.plan-recommendation` 服务和唯一 Primary Capability。Capability 内部
  管理 start/status/interactions/respond/advance/suspend/resume/cancel，`task_id` 从
  `ServiceCapabilityRun.workflow_task_id` 读取，不对 ServiceAgent 或 Lead Agent开放。
- 方案 Capability 输出保留真实 task/interaction ID 和完整 Input/Confirmation/Review/
  Selection 请求；状态归约为 WAITING/COMPLETED/FAILED/CANCELLED，但 DAG 仍由原 Engine
  管理。
- 未修改方案推荐主 DAG、定价 Subworkflow、Loop、Review、产品规则或任何 Node Handler，
  也没有新增“更新保费预算”等随时能力。
- 新增 `insurance_plan_service(user_request, runtime)`；已从 `tools.py` 删除旧
  `insurance_plan_recommendation` Tool 和其专用结果/错误适配代码。
- `config.yaml` 与 `config.example.yaml` 均已改挂 `insurance_plan_service`，Lead Agent
  不再看到 Workflow action、task_id 或 interaction_id 参数。

### 步骤 6：实现客户档案服务并删除旧适配

状态：**已完成**

计划：

- 增加 `CustomerProfileService` 及最小权限 Reader/Writer 接口。
- 将 create/read/update/delete 注册为服务能力，对 Lead 只暴露一个客户档案 Gateway Tool。
- 更新采用完整 `CustomerProfile + expected_version`；内部计算差异并维护 `field_evidence`。
- 把活动档案 Review 的写入保护从 DeerFlow Tool 移到服务/写入守卫。
- 迁移 HTTP、Workflow 和其它服务调用；删除旧三个 Lead Tools、Patch 公共入口和
  `_persist_validated_update`。

已经做：

- 新增 `customer_profile_service.py`，用 `CustomerProfileService` 作为客户档案唯一应用
  写入口，并提供 `CustomerProfileReader`、`CustomerProfileWriter` 和组合端口
  `CustomerProfileStore`。其它服务只依赖自己需要的最小接口，不依赖 DeerFlow Tool。
- 新增 `CustomerProfileWriteContext` / `CustomerProfileWritePurpose` /
  `CustomerProfileWritePolicy`。owner、thread、task 和写入用途由可信 Python 上下文提供，
  不进入模型参数。
- 在 `InsuranceService` 中实现 `PlanReviewCustomerProfileWritePolicy`：同一 owner、同一
  客户只要还有 `review-profile-draft` 等待回答，普通客户档案服务、HTTP、Candidate 接受
  和权威同步都不能改变正式档案；真正的 `archive-profile` 必须携带当前版本方案任务的
  task_id，才能使用 `WORKFLOW_REVIEW_COMMIT` 归档。
- 客户档案 Service 定义了 create/read/update/delete 和 Candidate accept/reject 六项局部
  Handler Capability。它是纯操作型服务，没有 Primary Workflow；删除配置了通用一次性
  Confirmation，读取允许同实例并行，其它写操作使用实例租约串行。
- 新增唯一 Lead Tool `insurance_customer_profile_service(user_request, runtime)`。Lead
  Agent 只选择客户档案服务，具体文档操作、完整 Profile、version 和 Candidate ID 均由
  客户档案 ServiceAgent 在自己的局部上下文中处理。
- 从 `tools.py` 删除旧 `insurance_create_customer_profile`、
  `insurance_get_customer_profile`、`insurance_update_customer_profile` 和
  `_active_plan_profile_reviews`；`config.yaml` 与 `config.example.yaml` 已改为只挂载一个
  客户档案服务 Tool，没有保留旧名称别名。
- HTTP 更新从 PATCH + JSON Pointer 改为 PUT + 完整 `CustomerProfile`，新增按版本逻辑
  DELETE；Candidate 接受/拒绝 URL 现在必须携带 customer_id。没有保留旧 Route 或旧
  request/response Model。
- Candidate Repository 接受和拒绝现在必须同时匹配 owner、subject_id 和 memory_type，
  避免同一 owner 下只凭 Candidate ID 把另一份文档的决定投到当前客户。
- 方案推荐的档案读取和归档已迁移到 `CustomerProfileStore`；归档传入完整 Profile，不再
  把 Repository Patch 当成公共更新协议。任务内部 Review/冲突修正仍保留受限 Patch，
  因为它只描述用户对任务草稿的精确意见，不是主体记忆 CRUD 接口。
- `CustomerDataAdapter` 已改为返回完整 `CustomerProfile | None`；权威资料同步仍通过
  `CustomerProfileService` 完成，不会绕过 Review 写保护、field_evidence、Schema 或
  乐观锁。
- `VerticalServiceRuntime` 启动时同时注册客户档案服务和保险方案服务；两者共用持久化
  Service Repository，但拥有独立 ServiceAgent、Tool scope 和 ServiceInvocation。
- 已使用项目 `backend/.venv` 的离线依赖环境完成非测试模块导入检查，
  `business_platform.services`、客户档案服务、方案服务、DeerFlow Router、Runtime 和
  Tool 均可导入。先前直接使用系统 Python 时缺少 `langchain_core` 的问题只是解释器
  选择不对，不是当前代码的 import 缺陷；没有安装或下载新依赖。

### 步骤 7：文档、静态审查与交付

状态：**已完成**

计划：

- 更新业务 README、Workflow/主体记忆技术文档、保险说明和根/后端 `AGENTS.md`。
- 搜索旧 Tool、旧 Patch、旧 service/task 直连和遗漏导出。
- 核对 SQL/InMemory Repository 契约、断代基线、注释和类型引用。
- 核对没有测试文件被修改，也不运行测试。
- 记录未验证边界、剩余工作和接手步骤。

已经做：

- 已同步根 `README.md` / `AGENTS.md`、`backend/AGENTS.md`、业务 README、保险说明、
  Workflow/主体记忆技术说明、中文架构说明和客户建档 Skill。现行说明统一使用
  `insurance_customer_profile_service`、`insurance_plan_service`、完整文档 PUT/DELETE
  和当前 `insurance-plan-pricing-convergence` 名称。
- 已搜索旧代码库 `/Users/yucuigao/src/deer-flow` 的绝对路径；当前代码、配置和现行文档
  没有命中。也已搜索旧三个客户档案 Tool、旧方案 Tool、`fetch_profile_patch`、
  `_persist_validated_update` 和旧 HTTP Patch 名称，非测试代码与现行配置没有遗留调用。
- 已补齐并发读取边界：`PARALLEL_READ` 只能用于 `NONE` / `READ` 的非 Primary Handler；
  每个读取保存独立 `ServiceCapabilityRun`，只用单调合并绑定主体和活动状态，不会用过期
  revision 干扰持有写租约的串行能力。
- 已补齐多轮与恢复边界：每次执行前重新读取最新 Run 做 availability 校验；模型先执行
  能力再请求输入时，INPUT 会关联刚创建的真实实例；最近已回答的 INPUT/CONFIRMATION
  交互也会从 Repository 恢复进 ServiceAgent 上下文，避免进程中断后丢失回答。
- 已补齐实例与嵌套防线：精确复核 service version、scope、thread、subject；
  `can_create_invocation` 和调用方禁止新建的约束不能被 `start_new_invocation` 绕过；
  `return_to_invocation_id` 只能指向父调用或其祖先；主体在 Capability 完成后才绑定时会
  重新做嵌套环检查。
- 已把 Pydantic 业务输入中的 `$defs` 提升到 Service Tool parameters 根节点，保证完整
  `CustomerProfile` 等嵌套 Schema 的 `#/$defs/...` 引用能被 Provider 正确解析，同时仍只
  保留唯一 `input_model` 作为服务端校验来源。
- 已执行 `ruff check business/src`，结果通过；已对本次修改的 Python 文件执行
  `ruff format`。仓库里另有未被本次修改的旧文件不符合全目录 `ruff format --check`，
  本次没有借机格式化或改动那些无关文件。
- 已使用项目离线环境做非测试 import 检查，业务服务、保险服务和 DeerFlow 集成模块均
  导入成功；已使用 `yaml.safe_load` 检查 `config.yaml` 与 `config.example.yaml`，两者
  均可解析；补丁空白检查通过。
- 已核对 `git status`，没有任何测试文件被新增或修改。严格按用户要求，**没有运行任何
  测试**。`backend/tests/test_tool_args_schema_no_pydantic_warning.py` 仍引用已经断代删除的旧
  Tool 名；本次故意没有修改它，后续若解除“不得修改测试”限制，需要按新 Service Tool
  契约重写，而不是在生产代码中增加旧别名。

## 5. 已落地的核心模块分工

已经新增独立的 `business_platform.services` 包，避免把服务层塞进
`business_platform.workflows`：

```text
business_platform/services/
├─ models.py          # 服务定义、运行状态、交互、路由和结果值对象
├─ catalog.py         # 启动期服务与 Capability 装配、校验和冻结
├─ repository.py      # 抽象与 InMemory Repository
├─ persistence.py     # SQL Row 与 SQL Repository
├─ execution.py       # HandlerExecutor / WorkflowExecutor 与统一执行边界
├─ agent.py           # ServiceAgent、Tool scope、Prompt 和协议修复
├─ orchestration.py   # 焦点、实例选择、嵌套和协调
└─ __init__.py        # 稳定公开 API
```

领域层已经新增：

```text
verticals/insurance/customer_profile_service.py
verticals/insurance/plan_service.py
```

## 6. 数据库断代说明

本次已新增服务层业务表，并直接加入当前业务 Alembic 基线。项目已经明确采用断代
策略，因此：

- 不新增从旧业务数据库升级的兼容 migration；
- 不读取缺少新字段的旧 Row；
- 不为旧 Tool 或旧 payload 增加默认兼容值；
- 使用新版本时需要从空业务数据库按当前基线重建。

## 7. 接手者首先要查看的文件

- `business/src/business_platform/services/models.py`
- `business/src/business_platform/services/catalog.py`
- `business/src/business_platform/services/agent.py`
- `business/src/business_platform/services/orchestration.py`
- `business/src/business_platform/services/repository.py`
- `business/src/business_platform/services/persistence.py`
- `business/src/business_platform/services/execution.py`
- `business/src/business_platform/integrations/deerflow/service_tools.py`
- `business/src/business_platform/integrations/deerflow/tools.py`
- `business/src/business_platform/integrations/deerflow/runtime.py`
- `business/src/business_platform/integrations/deerflow/router.py`
- `business/src/business_platform/verticals/insurance/customer_profile_service.py`
- `business/src/business_platform/verticals/insurance/plan_service.py`
- `business/src/business_platform/verticals/insurance/service.py`
- `business/src/business_platform/verticals/insurance/profile.py`
- `business/src/business_platform/subject_memory/modules.py`
- `business/src/business_platform/subject_memory/repository.py`
- `business/src/business_platform/persistence/migrations/versions/0001_business_schema.py`

推荐阅读顺序是：先看本文档和 `services/models.py`，再看 `catalog.py`、`agent.py` 与
`orchestration.py`；接着看两个保险 Service Registration；最后查看 DeerFlow Runtime、
Tool、HTTP Router 和数据库基线。这样能先理解通用边界，再进入具体保险业务。

## 8. 明确不在本次范围内的内容

- 不实现“更新保费预算”或其它尚未确定业务规则的随时能力。
- 不改变保险方案推荐现有 Node、依赖、Convergence、Review 或 Subworkflow 业务逻辑。
- 不把 Node ID 作为服务能力公开执行。
- 不实现旧 Tool、旧数据库或旧运行任务恢复。
- 不把 ServiceAgent 的具体路由规则写进第一版。
- 不新增或修改测试代码，不运行测试。

## 9. 最终交付与后续启动提醒

本次范围内没有待续写的代码。接手者不要重新添加旧 Tool、旧 Patch API 或旧数据库字段
默认值。要本地运行新版本，应注意：

1. 这是数据库断代改造。旧业务数据库不能通过本次代码原地升级；请按项目既定流程清空
   旧业务库，再从当前 `0001_business_schema.py` 重建。不要为保留旧数据临时增加兼容
   migration。
2. 当前实际 `config.yaml` 已改为两个服务 Tool；`config.example.yaml` 也已同步。Tool 配置
   变更后需要重启 Gateway/Lead Agent，已创建的 Agent 不会自动获得新 Tool scope。
3. `config.yaml` 是本地忽略文件，通常不会出现在 `git status`，但本机内容已经改好；其他
   环境需要从新的示例配置复制相同条目。
4. 本次没有创建具体“随时更新保费预算”能力。以后新增时，把它注册为完整
   `ServiceCapabilityDefinition`，不要暴露主 DAG Node；若它会改变主方案的事实基础，
   Handler 应返回包含 `ServiceCoordinationDirective(action=MARK_STALE)` 的
   `ServiceCoordinationPlan`。主 Workflow 通过正常入口完成重算后，再返回包含
   `ServiceCoordinationDirective(action=CLEAR_STALE)` 的协调计划；不能物理回跳、清空
   历史或只靠提示词声称结果已更新。
5. 第一版 `routing_rules` 为空，`ServiceAgent` 的 LLM 是主要路由方式。以后添加规则时，
   规则只允许 PASS/SELECT/BLOCK，SELECT 仍须经过同一 Schema、owner、availability、租约
   和执行器校验，不能在 Rule 中直接调用 Handler。
6. 测试文件保持原样且未运行。若后续允许修改测试，应删除对旧 Tool 的导入并按一个服务
   一个 Lead Tool 的新协议重写；不要为了让旧测试导入成功而恢复兼容别名。
