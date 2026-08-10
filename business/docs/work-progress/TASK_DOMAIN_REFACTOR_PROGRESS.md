# 任务领域隔离、公共工作流组件与主体记忆泛化工作进度

## 文档用途

本文档是本次改造的进度记录和中断交接入口。它详细说明目标、约束、已经完成的
工作、尚未完成的工作、每一步的验收条件，以及下一位开发者应从哪里继续。

> 后续变更说明（2026-08-10）：本文档中的 `get_document()` 和“写入不进入公共模块”
> 记录的是当时状态。当前实现已经由
> `SUBJECT_MEMORY_DOCUMENT_CRUD_PROGRESS.md` 接续：读取改为 `read_document()`，并新增
> `MutableSubjectMemoryModule` 统一完整文档 CRUD；Catalog 和任务快照层仍然只读，不提供
> 任意 JSON 字段写入。维护当前代码时以后续交接文档为准。

每完成一个步骤，都必须同时更新：

1. “步骤计划”中的状态；
2. 对应步骤的“实际完成内容”；
3. “验证记录”；
4. “下一步接手说明”。

如果开发过程被中断，接手者应先阅读本文档，再查看 `git status --short` 和
`git diff -- business`。当前工作区原本已经包含大量暂存及未暂存修改，不得使用
`git reset`、`git checkout` 等方式清理，也不得覆盖与本任务无关的用户改动。

## 本次要解决的问题

### 1. Workflow 定义定位与运行时任务隔离

需要把两个概念明确分开：

- `workflow_namespace`：定位 `TaskDefinition` 的定义命名空间，与 `task_name`、
  `definition_version` 一起构成精确注册键；
- `task_domain`：根任务确定的运行时隔离领域，整棵受管任务树中的所有
  `TaskInstance` 都继承同一个值。

公共 Workflow 可以放在 `common` 命名空间中，并被保险等垂直 Workflow 作为
Subworkflow 调用。此时 child 的 `workflow_namespace` 是 `common`，但
`task_domain` 继续是 `insurance`。所有任务读取、任务树操作和任务焦点都必须把
`task_domain` 作为必选条件，防止同一 `owner_id` 下不同垂直领域互相读取或覆盖焦点。

### 2. 跨垂直领域复用工作流生命周期能力

需要从 `InsuranceService` 和 DeerFlow Tool 中抽取领域无关能力：

- `WorkflowTaskService`：绑定固定 `task_domain`，统一承接查询、列表、交互、焦点、
  暂停、恢复、取消，以及供领域层使用的启动和推进委托；
- `execute_workflow_action()`：统一校验并分发 DeerFlow Tool 的工作流 Action，显式
  拒绝未知 Action，绝不能通过兜底 `else` 把未知操作当成 `cancel`；
- `WorkflowPersistenceBundle`：成组创建任务、焦点、外部副作用和主体记忆 Repository；
- `ServiceHandle`：统一管理宿主生命周期安装、读取和清理的进程级服务；
- `create_deerflow_workflow_model()`：把 Workflow 核心连接到 DeerFlow 模型工厂。

领域层继续负责保障检视的初始输入、客户主体语义，以及推进前刷新主体记忆等规则，
公共组件不得把保险概念写进基类或 dispatcher。

### 3. 主体记忆泛化

需要把单一 `CustomerProfileService` 扩展成可组合的主体记忆模块体系：

- `SubjectMemoryModule` 定义一种记忆的稳定类型、说明、Pydantic Schema 和读取方法；
- `SubjectMemoryModuleSnapshot` 表达“模块已启用且有资料”或“模块已启用但当前主体
  暂无资料”，并提供可持久化的只读快照；
- `SubjectMemoryCatalog` 在启动期收集多个模块、拒绝重复 `memory_type`，并为同一
  `owner_id` / `subject_id` 聚合全部模块快照；
- `CustomerProfileMemoryModule` 保留客户档案创建、更新、候选审核和证据规则，同时
  实现 `SubjectMemoryModule`；
- `InsuranceService` 接收任意数量模块，并把全部快照写入保障检视任务输入；
- DeerFlow runtime 通过 `MemoryModuleFactory` 选择启用哪些模块。客户档案模块可以
  缺席，但专用 HTTP Route 和 Agent Tool 必须明确报告能力不可用。

这项泛化不改变底层隔离键。`SubjectMemoryRepository` 仍按
`owner_id + subject_id + memory_type` 隔离数据；Catalog 只提供启动期装配和读取，
不能成为绕过具体模块领域校验的通用写入口。

## 明确约束

- 不新增测试代码或测试文件。
- 不实现旧字段、旧方法签名、旧数据库或旧 payload 的兼容层；本地业务数据库需要
  按修改后的初始 Alembic 历史重新创建。
- 可以运行现有测试，但不得为了本次改造新增测试用例。
- 生产代码必须添加详细中文注释；注释提及代码实体时保留其英文名称。
- 关键模块和类的注释必须说明其作用、使用收益、缺失后果及与其它模块的协作关系。
- 遇到本文档和已确认方案没有决定、且会实质改变架构或行为的选择时，必须先向用户确认。
- 使用组合、Protocol 和小型公共组件，不引入大型 `BaseVerticalService` 继承体系。

## 步骤计划

| 步骤 | 状态 | 内容 | 完成标准 |
| --- | --- | --- | --- |
| 0 | 已完成 | 接管中断现场并建立本交接文档 | 记录目标、约束、现状、步骤和接手方法 |
| 1 | 已完成 | 审计并完成 `workflow_namespace`、`task_domain`、任务树和焦点隔离 | 模型、Catalog、Engine、内存/SQL Repository、迁移和生产调用链一致 |
| 2 | 已完成 | 完成 `WorkflowTaskService` 与 DeerFlow Action dispatcher | `InsuranceService` 不再重复封装领域无关生命周期方法，Tool 不再包含长分支链 |
| 3 | 已完成 | 完成 `WorkflowPersistenceBundle`、`ServiceHandle` 和模型工厂 | runtime 只负责领域模块选择和最终服务装配 |
| 4 | 已完成 | 完成 `SubjectMemoryModule` / `SubjectMemoryCatalog` 与保险接入 | 可装配零个或多个模块，保障检视消费统一快照，专用入口正确处理模块缺失 |
| 5 | 已完成 | 更新生产调用点、迁移、导出和说明文档 | 不存在旧生产签名调用，不存在兼容 fallback，文档与实现一致 |
| 6 | 已完成 | 格式、静态、迁移和现有测试验证 | `ruff`、编译、迁移检查及相关现有测试完成；记录与本任务无关的既有失败 |

## 当前现场与已经完成的内容

中断前已经写入了一批未完成代码，当前不能直接视为验收完成：

- `TaskDefinition`、`TaskInstance`、`SubworkflowRef`、`SubworkflowAgentDecision` 和
  `WorkflowTaskFocus` 已出现 `workflow_namespace` / `task_domain` 字段；
- `DefinitionRegistry` 和 `WorkflowAgentRegistry` 已改用
  `(workflow_namespace, task_name, definition_version)`；
- `WorkflowEngine`、`TaskRepository`、内存和 SQL 实现已大面积加入必选
  `task_domain`；
- `TaskTreeOrchestrator` 已让 child 继承父任务的 `task_domain`；
- 焦点 Repository 和焦点表已开始改为
  `(owner_id, task_domain, scope_id)`；
- 已新增但尚未完整验收：
  - `business_platform.workflows.service`
  - `business_platform.integrations.deerflow.workflow_tools`
  - `business_platform.integrations.deerflow.runtime_support`
  - `business_platform.subject_memory.modules`
  - `business_platform.verticals.insurance.constants`
- `InsuranceService`、DeerFlow runtime、Tool 和 Route 已部分接入上述组件；
- 保障检视 Workflow 已部分改为消费 `memory_modules`。

已执行的只读或验证操作：

- `python3 -m compileall -q business/src`：通过；
- `git diff --check`：通过；
- `backend/.venv/bin/ruff check business/src business/README.md`：通过；
- `backend/.venv/bin/ruff format --check business/src`：通过。

现有相关测试尚未形成有效验收结果：

- `test_workflow_runtime.py` 仍使用旧的构造和调用签名，因此出现缺少
  `workflow_namespace`、`task_domain` 等错误；
- 部分保险测试仍导入旧的 `CustomerProfileService`；
- `test_insurance_coverage_review.py` 还引用当前代码基线已经不再公开的报告渲染函数，
  该问题是否属于本任务需要在完成生产代码审计后区分记录；
- 按用户要求，本任务不会新增测试代码。

## 步骤 0 实际完成内容

- 阅读了仓库根 `AGENTS.md` 和当前工作区状态；
- 区分了已暂存的大量既有改动与本次中断留下的未暂存改动；
- 检查了核心模型、Engine、Repository、迁移、保险服务、runtime、Tool 和新增公共模块；
- 识别并向用户确认了“主体记忆泛化”这一额外架构范围；用户明确要求必须完成；
- 创建本文档，作为后续每一步的持续进度和交接记录。

## 步骤 1 实际完成内容

- 审计 `TaskDefinition`、`TaskInstance`、`SubworkflowRef`、
  `SubworkflowAgentDecision` 和 `WorkflowTaskFocus`：
  - `workflow_namespace` 与 `task_domain` 都是必填字段，没有为本次新增字段提供旧值默认；
  - `TaskDefinition.key` 使用
    `(workflow_namespace, name, version)`；
  - `TaskInstance.from_definition()` 要求调用方显式提供 `task_domain`。
- 审计 `DefinitionRegistry`、`WorkflowCatalog` 和 `WorkflowAgentRegistry`：
  - 定义和 Agent 均按命名空间、名称、版本三元组注册和读取；
  - `namespace_dependencies` 只允许显式声明的跨命名空间调用方向；
  - Subworkflow 和 Router 中的 Subworkflow 候选都会进行存在性、调用方向和环校验。
- 审计 `WorkflowEngine`、`TaskRepository` 和两种 Repository 实现：
  - 单项读取、批量读取、任务树、列表、分页和 execution lease 续约都把
    `task_domain` 作为必选条件；
  - CAS 保存、批量保存和 child 原子附着都会核对任务自身的 `task_domain`；
  - `TaskTreeOrchestrator` 创建 child 时使用父任务的 `task_domain`，但使用目标定义的
    `workflow_namespace`；
  - 可信 `__workflow_parent__` 谱系中包含并校验 `workflow_namespace` 和
    `task_domain`。
- 审计任务焦点：
  - `WorkflowTaskFocus` 必须携带 `task_domain`；
  - 内存焦点键和 SQL 复合主键都是
    `(owner_id, task_domain, scope_id)`；
  - `WorkflowEngine.set_focus()`、`get_focus()`、`clear_focus()` 和
    `get_focused_interactions()` 都显式传递任务领域。
- 审计 SQL 模型与初始 Alembic 历史：
  - `WorkflowTaskRow` 物化 `workflow_namespace` 和 `task_domain`；
  - owner/subject、owner/thread、owner/root 和 parent/step 索引均加入
    `task_domain`；
  - 焦点表初始定义直接使用三元组主键，没有新增兼容迁移或旧数据回填逻辑；
  - 从空 SQLite 数据库执行完整业务 Alembic 链成功。

### 步骤 1 验证记录

- 跨命名空间定义验证通过：`insurance` 在显式依赖策略下可以引用 `common`；
- child 继承验证通过：目标定义的 `workflow_namespace="common"`，运行实例仍保持
  `task_domain="insurance"`；
- 内存 Repository 验证通过：错误 `task_domain` 无法读取任务，同一 owner/scope 下
  两个领域的焦点可以同时存在；
- SQL Repository 验证通过：错误 `task_domain` 无法读取任务，同一 owner/scope 下
  两个领域的焦点可以同时存在；
- 空数据库 Alembic 迁移链验证通过。

## 步骤 2 实际完成内容

- `business_platform.workflows.service`
  - 新增 `WorkflowTaskService`，通过组合持有 `WorkflowEngine`；
  - 构造时冻结一个非空 `task_domain`，所有 Engine 调用都使用该固定值，垂直服务和
    集成层不再重复传递或选择领域；
  - 统一提供 `start_task()`、`advance_task()`、单项/列表/分页读取、待答交互、
    精确交互回答、焦点读取与切换、暂停、恢复和取消；
  - 保留领域启动输入和推进前上下文刷新在 `InsuranceService` 中，没有引入
    `BaseVerticalService` 或模板钩子。
- `WorkflowTaskOperations`
  - 为 DeerFlow dispatcher 定义所需的最小结构化 Protocol；
  - dispatcher 只依赖任务操作契约，不依赖 `InsuranceService`。
- `business_platform.integrations.deerflow.workflow_tools`
  - 新增 `WorkflowTaskAction` 和 `execute_workflow_action()`；
  - 集中校验 `task_id`、`scope_id`、`interaction_id` 和 `response` 的必需组合；
  - `start` 和 `advance` 委托领域回调，其余操作委托 `WorkflowTaskOperations`；
  - 未知 Action 使用显式 `ValueError`，不会落入 `cancel` 或其它破坏性操作。
- 保险接入
  - `InsuranceService.tasks` 持有绑定 `insurance` 领域的 `WorkflowTaskService`；
  - HTTP Route 的通用任务操作统一使用 `service.tasks`；
  - `insurance_coverage_review()` 只保留 Tool 说明、运行时身份/thread 解析、客户启动
    规则和推进前主体记忆刷新，通用分发交给 `execute_workflow_action()`；
  - `InsuranceService` 不再重复定义查询、列表、焦点、暂停、恢复和取消薄包装。

### 步骤 2 验证记录

- 手工调用 dispatcher 验证通过：
  - `status` 缺少 `task_id` 返回稳定结构化错误；
  - 绕过 Literal 直接传入未知 Action 时显式抛出 `ValueError`；
  - 未知 Action 没有触发 `cancel_task()`。
- `test_gateway_extensions.py` 和 `test_tool_args_schema_no_pydantic_warning.py`
  等现有相关测试通过；
- `test_insurance_profile_tools.py` 的唯一失败是测试仍读取已经移除的
  `InsuranceService.profiles`，属于禁止保留旧属性兼容层后的旧测试调用，不是
  dispatcher 失败；按约束没有修改或新增测试代码。

## 步骤 3 实际完成内容

- `business_platform.integrations.deerflow.runtime_support`
  - 新增不可变 `WorkflowPersistenceBundle`，把 `TaskRepository`、
    `TaskFocusRepository`、`ExternalEffectLedger` 和
    `SubjectMemoryRepository` 作为同一次启动的完整组合；
  - `build_workflow_persistence()` 在没有 `session_factory` 时统一创建四个内存实现，
    有 `session_factory` 时统一创建四个 SQL 实现，避免不同持久化模式混装；
  - 新增泛型 `ServiceHandle`，使用同一把锁保护 `install()`、`get()` 和
    `reset()`；未初始化或重置后读取会明确失败，不会隐式构造临时内存服务；
  - 新增 `create_deerflow_workflow_model()`，作为
    `business_platform.workflows` 与 DeerFlow `create_chat_model()` 的唯一适配边界。
- `business_platform.integrations.deerflow.runtime`
  - 使用 `ServiceHandle[InsuranceService]` 替代裸模块变量和重复锁逻辑；
  - 使用 `build_workflow_persistence()` 替代在保险 runtime 中分别选择四种 Repository；
  - runtime 只负责选择 `MemoryModuleFactory`、创建模块、装配
    `InsuranceService`，没有把 DeerFlow 模型依赖引入 Workflow 核心或保险领域核心；
  - `get_insurance_service()` 和 `reset_insurance_service()` 保留为宿主集成入口，但只
    是 `ServiceHandle` 的领域命名薄包装，不包含兼容回退。

### 步骤 3 验证记录

- 内存模式验证通过：Bundle 中四个组件全部是内存实现；
- SQL 模式验证通过：Bundle 中四个组件全部是 SQL 实现；
- `ServiceHandle` 验证通过：
  - 安装前 `get()` 明确失败；
  - `install()` 返回并保存同一实例；
  - `reset()` 后 `get()` 再次明确失败；
- 全部 `business_platform.integrations` 和保险 runtime 中只有
  `runtime_support.py` 直接导入 DeerFlow `create_chat_model()`。

## 步骤 4 实际完成内容

- `business_platform.subject_memory.modules`
  - `SubjectMemoryModule` 明确要求 `memory_type`、`description`、`data_model` 和
    `get_document()`，并由通用 `snapshot()` 复核 owner/subject/type scope 后执行
    Pydantic 校验；
  - `SubjectMemoryModuleSnapshot` 使用 `available` 明确区分“模块已关联但当前主体
    无数据”，并保证可用快照必须同时有 `version` 和 `data`；
  - `SubjectMemoryCatalog` 接受零个或多个模块，拒绝空白类型/说明、非 Pydantic
    `data_model` 和重复 `memory_type`，目录创建后不提供运行时增删接口；
  - `snapshot_all()` 并行读取模块并保持装配顺序；
  - 增加 Catalog 二次身份检查：即使某个子类覆写 `snapshot()`，其返回
    `snapshot.memory_type` 也必须与注册模块一致，防止覆盖其它模块的字典键；
  - 将 Catalog 注释改为领域无关表达，明确 `InsuranceService` 只是第一个调用方。
- `CustomerProfileMemoryModule`
  - 保留原客户档案 create/get/update、候选接受/拒绝、`customer_id` 不变量和
    `field_evidence` 来源规则；
  - 新增通用模块属性与 `get_document()`，但没有把客户档案的写入方法提升为危险的
    通用 JSON 写接口；
  - 旧 `profiles` 属性和 `CustomerProfileService` 名称没有保留兼容别名。
- `InsuranceService`
  - 构造时用 `SubjectMemoryCatalog` 冻结模块集合；
  - `customer_profiles` 只解析真正的 `CustomerProfileMemoryModule`，未关联时抛出
    `MemoryModuleNotRegisteredError`；
  - start/advance 使用 `_memory_snapshot_payload()` 聚合全部模块；
  - 零模块是合法状态，任务输入会显式携带空的 `memory_modules={}`；
  - `CustomerDataAdapter` 只在客户档案模块已关联时调用，避免已关闭能力通过旁路执行。
- 保障检视 Workflow
  - `CoverageReviewTaskInput` 显式要求 `subject_id`、`memory_modules` 和
    `parameters`；`memory_modules` 可以为空但不能省略，从而不把旧输入静默解释为
    零模块；
  - 校验每个字典键与 `SubjectMemoryModuleSnapshot.memory_type` 一致；
  - 六维 calculator 只在可用客户档案快照存在时运行，并在 Handler 内再次恢复
    `CustomerProfile`；
  - 客户档案模块缺失或暂无数据时，维度返回 `UNAVAILABLE`，不会创建无法通过普通
    交互解决的模块安装请求；客户版和内部版报告仍可根据其它模块生成有限报告；
  - 确定性计算前比较 LLM `prepared_input` 与可信任务快照，防止模型提交形状合法但
    被改写的模块数据。
- 集成层
  - runtime 通过 `MemoryModuleFactory` 在启动时创建零个或多个模块；
  - Profile HTTP Route 将模块未注册映射为 503；
  - Profile Agent Tool 将模块未注册转换为包含 `memory_type` 的结构化错误。

### 步骤 4 验证记录

- 空 Catalog 返回空快照字典；
- 已注册但无数据的模块返回 `available=False`，且不包含 `version` 或 `data`；
- 实际客户档案和第二个示例记忆模块可以同时生成按装配顺序排列的强类型快照；
- 重复 `memory_type` 被拒绝；
- 覆写 `snapshot()` 并返回错误 `memory_type` 的模块被 Catalog 拒绝；
- 缺少 `memory_modules` 的保障检视根输入被拒绝，没有旧输入兼容 fallback；
- 零模块 `InsuranceService` 可以完成装配并生成空聚合快照；
- 零模块服务访问 `customer_profiles` 会抛出 `MemoryModuleNotRegisteredError`；
- 不兼容模块不能占用客户档案 `memory_type`；
- 缺少客户档案快照时，六维 Handler 返回 `UNAVAILABLE` 且不创建输入交互；
- Profile HTTP 异常映射和 Agent Tool 的模块缺失结构化结果均验证通过。

## 步骤 5 实际完成内容

- 生产调用点审计
  - `business/src` 中已不存在 `CustomerProfileService`、`InsuranceService.profiles`
    或垂直服务重复实现的旧生命周期薄包装；
  - 所有 `TaskRepository`、`WorkflowEngine` 和任务焦点读取链路都显式传递
    `task_domain`；
  - 所有 `TaskDefinition`、`TaskInstance`、`SubworkflowRef` 和 Agent 定义解析均使用
    当前 `workflow_namespace` 契约，没有为旧签名增加默认值或 fallback。
- 公开导出审计
  - `business_platform.workflows` 公开 `WorkflowTaskOperations` 和
    `WorkflowTaskService`；
  - `business_platform.subject_memory` 公开 `SubjectMemoryModule`、
    `SubjectMemoryModuleSnapshot`、`SubjectMemoryCatalog` 及模块缺失异常；
  - `business_platform.integrations.deerflow` 公开 `WorkflowPersistenceBundle`、
    `ServiceHandle`、统一模型工厂和 Action dispatcher，使新垂直集成无需导入保险
    runtime 内部实现。
- 持久化审计
  - 初始任务表、SQL Row、Repository 查询和焦点复合主键对
    `workflow_namespace` / `task_domain` 的字段、长度和索引语义一致；
  - 当前变更直接修改业务包初始 Alembic 历史，没有新增旧数据回填或旧字段兼容迁移。
- 文档同步
  - 更新业务包、Workflow、Subject Memory、保险和保障检视说明；
  - 活动文档示例现在显式传入 `workflow_namespace` 与 `task_domain`；
  - 删除活动文档中的 `CustomerProfileService`、`profile/profile_version` 和旧 Engine
    调用说明，改为 `SubjectMemoryCatalog`、`CustomerProfileMemoryModule`、
    `WorkflowTaskService` 及 `memory_modules` 快照语义；
  - 保留 `.bak` 文件作为既有历史备份，没有把它们当作当前 API 文档修改。

### 步骤 5 验证记录

- `rg` 审计生产 Python 代码：没有旧客户档案类名/属性或旧服务调用；
- `rg` 审计活动 Markdown（排除 `.bak` 和本进度文档）：没有与当前输入模型冲突的
  `CustomerProfileService` 或 `profile_version` 说明；
- `git diff --check -- business`：通过。

## 步骤 6 实际完成内容

- 语法、格式与导入
  - `backend/.venv/bin/python -m compileall -q business/src`：通过；
  - `backend/.venv/bin/ruff check business/src`：通过；
  - `backend/.venv/bin/ruff format --check business/src`：55 个文件均已格式化；
  - `git diff --check -- business`：通过；
  - 公开导入 `business_platform.workflows`、`business_platform.subject_memory` 和
    `business_platform.integrations.deerflow`：通过。
- 数据库迁移
  - 从空临时 SQLite 数据库执行完整业务 Alembic 链：通过；
  - 最终任务表中的 `workflow_namespace` 与 `task_domain` 均为非空列；
  - 焦点表主键为 `(owner_id, task_domain, scope_id)`；
  - owner/domain/subject、owner/domain/thread、owner/domain/root 和
    owner/domain/parent-step 索引均存在；
  - 在迁移后的数据库运行 Alembic `check`：`No new upgrade operations detected.`，
    说明当前 ORM metadata 与迁移结果没有未生成差异。
- 当前契约冒烟验证
  - `insurance` 父 Workflow 可按显式依赖调用 `common` Subworkflow；
  - child 的 `workflow_namespace="common"`，但继承
    `task_domain="insurance"`；
  - 错误 `task_domain` 无法从内存 Repository 读取任务；
  - 同一 owner/scope 的 insurance 与 healthcare 焦点可以同时存在；
  - 客户档案模块能生成可用强类型快照，零模块 Catalog 返回空字典；
  - 未知 dispatcher Action 显式失败，且没有调用 `cancel_task()`；
  - 内存 `WorkflowPersistenceBundle` 四个组件模式一致；
  - `ServiceHandle` 在 install/reset 前后保持明确生命周期语义。
- 现有测试
  - `test_subject_memory_repository.py`、`test_gateway_extensions.py` 和
    `test_tool_args_schema_no_pydantic_warning.py`：36 项全部通过；
  - 扩大到相关现有测试集时，另有 1 项不依赖旧调用的测试通过，总计观察到 37 项通过；
  - 13 项失败都在到达被测生产行为前使用了本次明确删除的旧构造或属性：
    `TaskDefinition` 缺少必填 `workflow_namespace` / Agent / `input_model`、
    `SkillDefinition` 缺少必填 `input_model`、`InsuranceService.profiles` 或
    `InsuranceService(memory_repository=...)`；
  - `test_insurance_profile_service.py` 在收集阶段导入已删除的
    `CustomerProfileService`；
  - `test_insurance_coverage_review.py` 在收集阶段导入当前基线不再公开的旧报告渲染函数；
  - 按用户要求，没有新增或修改测试代码，也没有为使旧测试通过而增加兼容别名、
    默认字段或旧构造参数。

### 步骤 6 验证记录

步骤 6 的生产代码、迁移和当前契约验证全部通过。唯一剩余的测试失败是旧测试代码与
明确不兼容的新 API 不一致；它们已完整记录，但不属于本次允许修改的范围。

## 总体验收与已知限制

本次计划中的步骤 0–6 均已完成。当前实现已经具备：

1. `workflow_namespace` 三元组定义定位和显式命名空间依赖；
2. 整棵任务树继承 `task_domain`，所有读取、生命周期和焦点按领域隔离；
3. 可供其它垂直领域组合使用的 `WorkflowTaskService`、Action dispatcher、
   `WorkflowPersistenceBundle`、`ServiceHandle` 和 DeerFlow 模型工厂；
4. 可装配零个或多个模块的 `SubjectMemoryModule` / `SubjectMemoryCatalog`，以及保险
   客户档案模块和保障检视统一快照接入；
5. 直接修改后的初始迁移历史和同步活动文档，没有旧数据、旧 payload、旧类名或旧方法
   签名兼容层。

已知限制和后续工作：

- 已使用旧业务 Alembic 历史创建的本地数据库必须删除后从空库重建；本次没有也不会
  提供数据回填；
- 旧测试需要未来在明确允许修改测试时整体迁移到新契约，不能以恢复兼容 API 的方式
  处理；
- 本次没有调用真实远程 LLM，因此完整保障检视自然语言质量仍应在宿主配置好模型后做
  集成验收；确定性计算、Schema、存储和装配边界已通过本地验证；
- 工作区包含大量本任务开始前就存在的其它暂存/未暂存改动；本次没有清理或回退它们。

## 下一步接手说明

本次生产代码工作已经完成，没有未实现步骤。后续接手者应先阅读“总体验收与已知限制”，
再根据新的明确任务决定是否：

1. 在获得允许后迁移旧测试到新构造和新公开 API；
2. 配置真实 LLM 做保障检视端到端内容验收；
3. 开发第二个垂直领域或 `common` Workflow，以验证公共组件在真实复用场景中的边界。

不要恢复 `CustomerProfileService`、`profiles`、旧 Engine 签名或缺省 `task_domain` 来让旧
调用继续运行；这会违反本次“不做前后版本兼容”和领域隔离的明确要求。
