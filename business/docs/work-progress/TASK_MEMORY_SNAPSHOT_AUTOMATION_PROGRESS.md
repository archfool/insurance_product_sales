# 任务记忆快照自动化：工作进度与交接说明

## 1. 目的

当前 `SubjectMemoryCatalog` 已经能够把一个服务关联的全部
`SubjectMemoryModule` 读取成结构化 `SubjectMemoryModuleSnapshot`，通用
`TaskRepository` 也已经能够把完整 `TaskInstance` 自动保存到数据库。但是这两段能力
还没有直接连接起来：例如保障检视需要由 `InsuranceService` 手工调用
`snapshot_all()`，再把 `memory_modules` 塞进具体任务的 `input_data`；其它新服务也要
重复这段装配代码。

本次工作的目标是把这条链路收进公共 Workflow 层：服务只在启动时注册记忆模块，
任务绑定业务主体后，公共组件就自动生成结构化记忆快照，并随 `TaskInstance` 一起
持久化。具体服务不再负责遍历模块、拼装 `memory_modules` 输入或为每一种记忆修改数据
库结构。

本次只自动化“读取并固化任务记忆快照”。后续文档 CRUD 重构已经增加
`MutableSubjectMemoryModule`，统一创建、读取、整文档更新、逻辑删除和 Candidate 分流；
具体领域仍通过其子类钩子维护身份、来源与权限，`TaskMemoryCoordinator` 不参与写入。

## 2. 已确认的设计边界

1. 在 `TaskInstance` 中增加独立的 `memory_context`，不再把系统读取的可信记忆伪装成
   用户业务输入。
2. `memory_context` 保存业务主体、采集时间和按 `memory_type` 索引的
   `SubjectMemoryModuleSnapshot`；模块对象、Repository、数据库 Session 和写入方法
   都不能进入任务快照。
3. 增加公共 `TaskMemoryCoordinator`，由它调用 `SubjectMemoryCatalog.snapshot_all()`，
   负责生成和校验任务记忆上下文。
4. `WorkflowTaskService` 在构造时一次性接收 `SubjectMemoryCatalog`；之后所有绑定
   `subject_id` 的根任务都自动采集快照。
5. 任务快照默认冻结，普通 `advance` 不无条件刷新，避免任务执行过程中外部修改在
   未经审核的情况下改变 AI 看到的事实。
6. 任务一开始还没有有效 `subject_id` 时，不猜测业务输入字段。待具体领域确认主体后，
   通过公共绑定入口一次性绑定主体并采集快照。
7. Subworkflow 和 Workflow Run 不重复读取正式记忆；它们继续依赖根任务中已经冻结的
   上下文，避免同一任务树出现多个不同时点的事实版本。
8. 记忆是否持久化和是否发送给某个 AI Step 是两件事。本次保证结构化快照进入任务，
   不把全部记忆无条件复制到每一个 Prompt。
9. 不提供旧任务 JSON、旧数据库或旧调用方式的兼容逻辑，也不增加数据迁移。
10. 按用户要求，不新增或修改测试代码，也不运行测试。

## 3. 工作步骤

### 步骤 1：核对现状并建立交接文档

状态：**已完成**

要做：

- 记录当前工作区状态。
- 核对 `SubjectMemoryCatalog`、`TaskInstance`、`WorkflowTaskService`、任务树和保险服务
  的实际调用链。
- 找出目前所有手工 `memory_modules` 装配点。

已经做：

- 确认开始工作时 Git 工作区没有未提交改动。
- 确认 `SubjectMemoryCatalog.snapshot_all()` 已经提供通用并行快照能力。
- 确认 `SqlTaskRepository` 通过完整 `TaskInstance.payload_json` 持久化任意结构化状态。
- 创建本交接文档。
- 确认 `TaskInstance.from_definition()` 是根任务、Subworkflow child 和 Workflow Run 的
  统一构造入口；child 与 Run 都保存 `root_task_id`，可以在运行时定位根任务快照。
- 确认 `WorkflowTaskService` 是各垂直服务共用的任务启动入口，适合一次性接收
  `SubjectMemoryCatalog`，不需要每个业务启动方法重复遍历模块。
- 找到保险服务当前两处手工逻辑：`start_coverage_review()` 把 `memory_modules` 塞入
  `input_data`，`advance_task()` 又在每次推进时重新读取并注入模块。
- 确认方案推荐的 `insurance-plan-load-profile` 会在真实档案存在后返回可信客户编码；
  公共执行协议需要允许该只读 Handler 请求一次“后绑定主体”，才能覆盖用户在
  `InputRequest` 中补正客户编码的情况。

还要做：

- 无。

### 步骤 2：增加通用任务记忆模型和协调组件

状态：**已完成**

要做：

- 定义 `TaskMemoryContext`。
- 在 `TaskInstance` 增加 `memory_context`。
- 实现 `TaskMemoryCoordinator`，集中处理快照采集、作用域复核和冻结语义。
- 补齐公共导出和详细中文注释。

已经做：

- 新增 `workflows/memory.py`，定义 `TaskMemoryContext` 和只读
  `TaskMemoryCoordinator`。
- `TaskMemoryContext` 保存 `subject_id`、统一 `captured_at` 和按 `memory_type` 索引的
  `SubjectMemoryModuleSnapshot`，并校验字典键与快照类型一致。
- `TaskInstance` 增加必填但可空的 `memory_context` 新断代字段；旧 payload 缺少字段时
  不做兼容恢复。
- `TaskInstance` 校验只有根任务可以持久化 `memory_context`，并要求其中主体与
  `TaskInstance.subject_id` 一致。
- `SkillExecutionContext`、`RouterRuleContext` 和 `EvaluationContext` 增加运行时记忆
  投影；Handler、Rule 和 Evaluator 不需要从业务输入中寻找系统记忆。
- `WorkflowAgentDefinition` 增加 `include_memory_context`，默认关闭；持久化和 AI
  可见性由此分开。
- 已从 `business_platform.workflows` 公共入口导出 `TaskMemoryContext` 和
  `TaskMemoryCoordinator`。

还要做：无。

### 步骤 3：接入任务服务和主体绑定流程

状态：**已完成**

要做：

- 让 `WorkflowTaskService` 一次性接收 `SubjectMemoryCatalog`。
- 根任务在已有有效 `subject_id` 时自动采集记忆。
- 为“先创建任务、后确认主体”的流程增加公共绑定入口。
- 保证绑定和任务保存使用任务 revision，不允许并发静默覆盖。
- 明确 child/Workflow Run 如何读取根任务冻结的记忆，避免重复采集。

已经做：

- `WorkflowTaskService` 构造函数增加 `memory_catalog`；存在目录时会一次性创建并注册
  `TaskMemoryCoordinator`。
- `WorkflowEngine.start()` 在创建根任务前自动采集全部模块；显式空目录也会生成
  `modules={}`，未声明目录的领域仍可创建无记忆任务。
- `SkillExecutionResult.bind_subject_id` 支持确定性只读 Handler 在确认真实主体后请求
  后绑定。Engine 只允许 `StepAgentMode.DISABLED` 且 `SideEffectLevel` 为 `NONE/READ`
  的根任务步骤使用，禁止 child 改绑和已有主体换绑。
- 增加 `WorkflowTaskService.bind_subject()`，供 Workflow 外已经确认主体的领域入口使用。
  该公开入口只接受尚未执行的 `READY` 根任务，防止运行中途补绑后混用两个主体；
  Handler 后绑定继续在步骤结果的 lease/CAS 提交中原子完成。
- 增加显式 `refresh_memory_context()`：普通 `advance` 不刷新；只有正式记忆提交成功后
  由领域代码调用。第一版只允许纯只读根任务在 `WAITING_INPUT` 时刷新；Engine 取消旧
  INPUT 交互并从 DAG 开头重算，不把系统记忆伪装成 `input_patch`；SQL 追加事件保留旧
  revision 的完整快照。
- Subworkflow child 和 Workflow Run 不保存第二份快照。Engine 在每一执行波次按
  `root_task_id + owner_id + task_domain` 读取根上下文，再投影给 Handler、Rule 和 Agent。
- 保险与教学服务都已把各自目录传给 `WorkflowTaskService`；教学服务传入显式空目录。

还要做：无。

### 步骤 4：改造保险服务和 Workflow

状态：**已完成**

要做：

- 移除 `InsuranceService._memory_snapshot_payload()` 等手工遍历代码。
- 保障检视改为读取 `TaskInstance.memory_context`，不再要求业务 `input_data` 携带
  `memory_modules`。
- 保险产品推荐在客户编码被真实档案校验后，通过公共入口绑定主体并采集全部模块；
  档案 Review 继续保存领域 Candidate，`archive-profile` 继续负责正式写入和并发恢复。
- 教学服务继续显式使用空目录，但不需要记忆专用业务代码。

已经做：

- 方案推荐的 `insurance-plan-load-profile` 在真实档案查询成功后返回
  `bind_subject_id`；初始已绑定时幂等，用户后补客户编码时在步骤结果提交中原子绑定。
- 保障检视 Task/Skill 版本已断代升级到 V5，根 `input_model` 只保留检视参数。
- 保障检视的确定性计算 Handler 已改为从 `SkillExecutionContext.memory_context` 读取
  客户档案，不再让 LLM 把完整模块快照复制回 Tool arguments。
- 保障检视 Workflow 明确设置 `include_memory_context=True`，收集和报告 Agent 仍能
  看到全部已关联模块；其它 Workflow 默认不发送。
- `InsuranceService.start_coverage_review()` 已停止手工调用 `snapshot_all()`，只传检视
  参数；普通 `advance_task()` 也已停止刷新和注入模块。
- `update_profile_and_advance()` 在正式客户档案更新成功后显式调用公共刷新入口，模型
  推断候选未确认时仍不刷新、不推进。
- DeerFlow Tool 和 HTTP PATCH 都增加可选的保障检视 `task_id`。调用方明确传入实际
  等待任务时，领域服务会先核对 owner、任务类型、客户和 `WAITING_INPUT` 状态，再提交
  正式档案、刷新根记忆并继续任务；不传时只更新档案，不猜测需要刷新哪项任务。
- 刷新会取消旧 INPUT 交互、把保障检视整张纯只读 DAG 恢复为 `PENDING`，并清掉基于
  旧记忆形成的全部步骤输出；已持久化的业务输入、attempts、usage 和交互审计仍保留。
  非 `WAITING_INPUT` 根任务，以及带 Router、Subworkflow、Loop 或写操作的复杂任务不能
  原地换事实基线，应启动新任务。
- 已完整搜索生产 Python 代码；保险服务中不再存在手工调用 `snapshot_all()` 后把全部
  模块放进 `input_data` 的路径。保留的 `memory_modules` 名称只用于启动期模块列表或
  文档说明，不再是保障检视任务字段。

还要做：无。

### 步骤 5：更新文档和公共说明

状态：**已完成**

要做：

- 更新主体记忆 README/技术指南。
- 更新 Workflow README/技术指南和业务包说明。
- 如公共开发约束发生变化，同步更新 `AGENTS.md`。
- 持续更新本交接文档中的已完成内容、剩余事项和关键文件。

已经做：

- 更新 `subject_memory/README.md` 和 `subject_memory/TECHNICAL_GUIDE.md`，说明新服务只需
  装配模块、构造目录并传给任务服务，不需要修改任务表或逐个 start/advance 方法。
- 更新 Workflow README、技术指南和 Query 处理指南，说明 `memory_context`、后绑定、
  根任务投影、AI 可见性开关和显式刷新语义。
- 更新保险 README、保障检视 README 和业务包 README，记录 V5 输入断代、Tool/HTTP
  更新路径以及方案推荐后绑定主体的行为。
- 更新根 `AGENTS.md`，把任务记忆装配、根任务唯一存储和普通推进不刷新列为后续开发
  约束。
- 更新当前架构分析文档中过时的“LLM 回传完整记忆”描述，避免后续开发者按旧架构
  继续实现。

还要做：无。

### 步骤 6：静态复查与交付

状态：**已完成**

要做：

- 搜索并确认不再存在由具体服务手工把全部模块塞进业务输入的路径。
- 检查新增类型的导入、公开导出、注释和文档是否一致。
- 使用 `git diff --check` 做格式层面的静态检查。
- 不运行测试、不修改测试文件。

已经做：

- 使用 `rg` 核对 `EvaluationContext`、`SkillExecutionContext`、`RouterRuleContext`、
  `prepare_router()`、`prepare_subworkflow()` 和 `TaskInstance.from_definition()` 的生产
  调用点，新增必填运行时字段均已接通。
- 使用仓库虚拟环境中的 Ruff 对全部改动 Python 文件执行格式化和静态检查。新增
  `memory.py`、保险服务、保障检视、Router、Tool、服务门面等本次路径均通过；
  `models.py`、`agent.py`、`engine.py` 和方案推荐文件仍报告与修改前完全相同的既有
  Ruff 告警，已用 `git show HEAD:文件 | ruff check --stdin-filename ... -` 对照确认，
  本次没有新增告警，并顺手移除了 Engine 原有的一处未使用变量和导入顺序问题。
- `git diff --check` 已通过，没有尾随空格或补丁格式问题。
- `git status` 核对后没有测试文件、数据库迁移文件或 DDL 文件被修改。
- 按要求没有运行任何测试，也没有新增或修改测试代码。

还要做：无。

## 4. 当前关键文件

- `business/src/business_platform/subject_memory/modules.py`
  - 定义 `SubjectMemoryModuleSnapshot`、`SubjectMemoryModule` 和
    `SubjectMemoryCatalog.snapshot_all()`。
- `business/src/business_platform/workflows/models.py`
  - `TaskInstance.memory_context`、AI 可见性开关、运行时上下文投影和后绑定结果字段。
- `business/src/business_platform/workflows/memory.py`
  - 新增 `TaskMemoryContext` 与 `TaskMemoryCoordinator`；这是目录和任务快照之间唯一的
    通用只读连接层。
- `business/src/business_platform/workflows/persistence.py`
  - `SqlTaskRepository` 继续把完整 `TaskInstance` 保存到 `payload_json`；本次没有修改
    该文件，也没有增加记忆专用数据库列。
- `business/src/business_platform/workflows/service.py`
  - 已实现一次性 `memory_catalog` 装配，以及公开的后绑定和显式刷新入口。
- `business/src/business_platform/workflows/engine.py`
  - 自动启动快照、根任务投影、原子后绑定、显式刷新及 Handler/Rule/Agent/Evaluator
    上下文接线。
- `business/src/business_platform/verticals/insurance/service.py`
  - 已移除手工快照装配；负责保险领域正式档案更新后的受控刷新。
- `business/src/business_platform/verticals/insurance/coverage_review/workflow.py`
  - V5 根输入只保留参数，Handler 从 `memory_context` 读取档案，LLM 是否看到记忆由定义
    开关控制。
- `business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py`
  - 真实档案查询成功后通过 `bind_subject_id` 请求一次性后绑定；任务内草稿 Review 和
    正式归档边界保持不变。
- `business/src/business_platform/integrations/deerflow/runtime.py`
  - 继续作为模块 Factory 的一次性装配位置；新增模块只需要加入这里的启动列表。
- `business/src/business_platform/integrations/deerflow/tools.py` 与 `router.py`
  - 客户档案更新可显式携带实际保障检视 `task_id`，从同一领域服务完成刷新和推进。

## 5. 接手注意事项

1. 不要把 `SubjectMemoryModule` 实例直接保存到 `TaskInstance`。其中可能包含 Repository
   和数据库资源，只能保存 `SubjectMemoryModuleSnapshot`。
2. 不要让通用 `TaskMemoryCoordinator` 提供任意 JSON 写入接口。写入应走
   `MutableSubjectMemoryModule` 的完整文档 API，并由具体领域子类执行身份与来源校验；
   不要重新增加字段级 ADD/REPLACE/REMOVE 公共协议。
3. 不要在普通 `advance` 中自动刷新全部记忆。任务快照必须可复现；需要同一任务使用
   新资料时，先由领域模块完成乐观锁和正式写入。只有纯只读根任务可以在
   `WAITING_INPUT` 时调用 `refresh_memory_context()` 从头重算，其它流程应启动新任务。
4. 不要把新的 `memory_context` 再复制进每个 child 或每个 Prompt。任务树应以根任务
   快照为事实源，需要时由公共执行上下文投影。
5. 不要修改测试文件，也不要运行测试。
6. 当前没有旧任务或旧数据库兼容要求；不要增加回填、旧字段别名或迁移分支。

## 6. 当前交接状态

本次“任务记忆快照自动化”工作已经完成，没有剩余编码步骤。通用模型、任务服务、
自动启动快照、后绑定、根任务运行时投影、保险保障检视 V5、正式档案刷新入口和文档
均已落盘。下一位开发者如果继续扩展，只读资料按 `SubjectMemoryModule` 实现，可写资料
按 `MutableSubjectMemoryModule` 实现；随后在对应服务启动时加入 `SubjectMemoryCatalog`，
并把目录一次性传给
`WorkflowTaskService`；不要回退到每次 `advance` 自动刷新、把快照塞进业务输入或给每
种记忆增加任务表字段的旧做法。

由于用户明确要求不做测试，本次只完成了格式、调用点和差异层面的静态核对。后续若
授权测试，应优先覆盖：根任务自动采集、后绑定 CAS、child/Run 根投影、刷新只允许
`WAITING_INPUT`、不同 owner 隔离，以及保障检视从新档案重新计算。
