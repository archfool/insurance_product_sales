# 主体记忆文档级 CRUD 重构：工作进度与交接说明

## 1. 当前状态速览

- 创建日期：2026-08-10
- 当前阶段：**全部 6 个步骤已完成，可以交付**
- 当前目标：把记忆模块的创建、读取、整文档更新和整文档删除收进公共代码，同时保留
  `SubjectMemoryModule` 的只读用途，并新增 `MutableSubjectMemoryModule` 承担可写能力。
- 已完成：公共模型、只读/可写模块分工、SQL/InMemory Repository、逻辑删除、断代数据库
  基线、客户档案迁移、公开导出和文档均已落盘；没有改 Lead Agent Tool 清单或参数。
- 正在做：无。
- 还要做：本次范围内无剩余编码。客户档案 Tool 打包或下沉到垂直服务属于后续独立工作。
- 验证边界：按用户要求，**不新增或修改测试代码，也不运行测试、应用启动、数据库迁移、
  import、compile 或其它运行时验证**。

接手者应先阅读本文档的“已经确认的边界”“实施步骤与状态”和“当前工作树注意事项”，
再执行 `git status --short`。当前工作树包含上一项“任务记忆快照自动化”工作的未提交改动，
不得回滚、覆盖或据此误判为本次新改动。

## 2. 工作目的

改造前，`SubjectMemoryRepository` 已提供通用创建、读取、Patch 更新、revision 和
Candidate 审核能力，但 `SubjectMemoryModule` 只抽象了读取与快照，
`CustomerProfileMemoryModule` 仍自行重复实现 `create()`、`get()`、`update()` 和 Candidate
审核方法。新增其它可写记忆模块时，开发者还需要重复编写 Repository 调用、Pydantic
恢复、版本返回和来源分流逻辑。

本次重构完成后应达到：

1. `SubjectMemoryModule` 统一负责按 `data_model` 读取并恢复完整文档，以及生成任务记忆
   快照；只读模块不被迫获得写能力。
2. `MutableSubjectMemoryModule` 继承 `SubjectMemoryModule`，统一提供创建完整文档、读取完整
   文档、更新完整文档和删除完整文档。
3. 通用更新只接收新的完整 Pydantic 文档；底层可以继续使用根路径替换保存，但不向模块
   调用方公开字段级通用 Mutation 协议。
4. 删除采用带 `expected_version` 的逻辑删除：正式读取和任务快照不再返回已删除文档，
   revision 仍保留删除审计。真正跨任务快照和审计表的数据清除不属于普通 CRUD。
5. `CustomerProfileMemoryModule` 只保留客户档案身份、字段来源和 Schema 等领域规则；
   当前 Tool/HTTP/Workflow 的 Patch 输入在客户档案适配层转成完整文档，再调用公共更新。
6. 当前三个客户档案 Lead Agent Tool 的挂载、名称、参数和用户可见行为保持不变。本次不
   提前实现“每份档案一个 Tool”或“垂直服务内部文档服务”方案。

如果不做这次重构，后续每增加一种可写记忆都会复制客户档案的存储流程，HTTP、Tool 和
Workflow 也容易走出不同的版本、审核和删除语义。

## 3. 已经确认的边界

1. 公共操作是文档级别的 `create_document()`、`read_document()`、
   `update_document()` 和 `delete_document()`。
2. 不增加通用字段级 `ADD`、`REPLACE`、`REMOVE`，也不增加通用列表项增删协议。
3. `SubjectMemoryModule` 保持只读；新增 `MutableSubjectMemoryModule` 承担可写能力。
4. `update_document()` 必须接收完整新文档并要求 `expected_version`，避免整文档并发覆盖。
5. 模型推断仍不能直接更新正式文档；公共可写基类继续复用 Candidate 审核策略。
6. 删除默认是逻辑删除，不等于隐私数据物理清除。已冻结在 `TaskInstance.memory_context`、
   步骤输出或任务事件中的旧副本不会被普通删除追溯清除。
7. 本次不实现已删除文档恢复，也不允许 `create_document()` 静默恢复同一逻辑键。
8. 不实现“已有保单”或其它示例模块。
9. 不新增、删除或大改当前客户档案 Lead Agent Tool；外部 Patch 参数暂时保留。
10. 不做代码或数据库前后版本兼容，不恢复旧 payload，不增加数据迁移或兼容别名。
11. 不新增或修改测试代码，不运行测试。

用户最新说明把四项操作写成“创建、读取、更新、修改”。结合上一轮明确确认的 CRUD
范围和“暂时不支持字段级精细修改”，本次按“创建、读取、更新、删除”实施；不会把“更新”
和“修改”解释成两种不同的字段级写入协议。

## 4. 实施步骤与状态

### 步骤 1：核对现状并建立交接文档

状态：**已完成**

要做：

- 记录当前工作树和上一项未提交改动。
- 核对公共模型、Repository 两种后端、SQL Row、Candidate、revision 和全部生产调用点。
- 确定通用文档返回模型、更新语义和逻辑删除状态。

已经做：

- 创建本交接文档。
- 确认当前工作树已有“任务记忆快照自动化”和 Workflow Convergence 等未提交改动，
  本次必须在其上增量修改。
- 确认 `SubjectMemoryRepository.apply_patch()` 已支持 `{"": complete_data}` 的根对象
  替换，可以作为 `update_document()` 的内部保存机制。
- 确认当前 Repository、`CustomerProfileMemoryModule` 和 HTTP Route 都没有文档删除入口。
- 确认当前 Lead Agent 只挂载客户档案 create/get/update 三个 Tool，Candidate 接受/拒绝
  主要由 HTTP 或 Workflow Review 处理。
- 确认生产代码中目前只有 `CustomerProfileMemoryModule` 一个
  `SubjectMemoryModule` 实现，因此可以按“不做前后版本兼容”的要求直接切换新基类契约。
- 确认 SQL 与 InMemory 两个 Repository 的创建、读取、更新、候选创建、候选接受和
  revision 构造点；逻辑删除需要同时在这些入口增加活动状态判断。
- 确认断代数据库结构直接修改 `0001_business_schema.py`：当前快照增加状态与删除元数据，
  revision 增加操作类型并允许删除记录不保存 Patch；不新增升级旧库的 migration。
- 确认通用更新返回值需要同时表达“已直接提交”和“已生成 Candidate”，不能只返回
  `bool` 或裸二元组。

### 步骤 2：实现通用文档模型和模块基类

状态：**已完成**

计划：

- 增加统一的类型化文档结果和删除结果。
- 让 `SubjectMemoryModule` 持有 Repository，并统一实现读取、类型恢复和快照。
- 新增 `MutableSubjectMemoryModule`，统一实现创建、整文档更新、逻辑删除和 Candidate 审核。
- 为具体模块保留身份校验、创建规范化、更新规范化和删除前校验钩子。

已经做：

- 增加 `MemoryDocumentStatus`、`MemoryRevisionOperation` 和
  `DeletedSubjectMemoryDocument`，明确活动/删除状态、审计操作和删除成功返回值。
- 增加 `TypedSubjectMemoryDocument[T]`，把 Repository 的通用 JSON 恢复成模块声明的
  Pydantic 类型，并统一复核 scope、活动状态和领域身份。
- `SubjectMemoryModule[T]` 现在统一持有 Repository，只暴露 `read_document()` 与
  `snapshot()`；只读模块不会因为加入 Catalog 自动获得写入能力。
- 新增 `MutableSubjectMemoryModule[T]`，提供 `create_document()`、`read_document()`、
  `update_document()`、`delete_document()` 和 Candidate 辅助方法。
- 增加 `SubjectMemoryUpdateResult[T]`，明确区分直接提交后的 `document` 与等待审核的
  `candidate`，并保证两者恰好出现一个。
- 通用更新只接收完整文档；根路径 Patch 被限制在 Repository 内部实现，不作为模块
  调用方的字段级公共协议。

### 步骤 3：扩展 Repository 和断代数据库结构

状态：**已完成**

计划：

- 为当前文档增加活动/已删除状态、删除时间和删除原因。
- 增加带版本 CAS 的逻辑删除接口；SQL 与 InMemory 语义必须一致。
- 普通 `get()` 和快照读取默认隐藏已删除文档。
- 删除时保留 revision 审计，并阻止旧 Candidate 在删除后被接受。
- 按断代要求直接修改当前基线结构，不增加兼容迁移。

已经做：

- `SubjectMemoryRepository` 新增带 `expected_version` 的 `delete()` 契约，返回不含原始
  data 的 `DeletedSubjectMemoryDocument`。
- SQL 与 InMemory 实现都在同一原子边界内完成状态更新、版本递增和 DELETE revision；
  删除失败不会留下半条审计。
- `get()`、`apply_patch()`、`propose_candidate()` 和 `accept_candidate()` 统一只处理
  ACTIVE 文档；旧 Candidate 在文档删除后无法再被接受。
- 同一 scope 逻辑删除后仍占用唯一键，`create()` 不会静默恢复或覆盖它。
- CREATE、UPDATE、DELETE revision 都显式保存 `MemoryRevisionOperation`；DELETE 的
  `patch` 为 `None`，其它操作必须有 Patch。
- 根路径整文档更新按文档大小上限校验；普通字段 Patch 仍使用更严格的 Patch 上限。
- 已直接修改 `0001_business_schema.py` 与 ORM Row，增加文档状态、删除时间、删除原因、
  revision 操作类型和可空删除 Patch；没有新增面向旧数据库的 migration。

### 步骤 4：迁移 CustomerProfileMemoryModule

状态：**已完成**

计划：

- 改为继承 `MutableSubjectMemoryModule[CustomerProfile]`。
- 删除重复 Repository 编排，只保留 `customer_id`、`field_evidence`、来源和完整 Schema
  约束。
- 现有 Patch 入口先在客户档案领域层得到完整 `CustomerProfile`，再调用公共
  `update_document()`。
- 保持当前 Tool 名称、参数、配置和面向 Lead Agent 的返回协议。

已经做：

- `CustomerProfileMemoryModule` 改为继承
  `MutableSubjectMemoryModule[CustomerProfile]`，Repository 由公共父类统一持有。
- 客户档案模块只保留 `customer_id` 与 scope 一致性、`SYSTEM_DERIVED` 禁止写入、
  `field_evidence` 生成和外部旧接口适配。
- 现有 Patch 先在领域层应用到当前档案并完成 `CustomerProfile` 全量校验，然后把完整
  新文档交给公共基类；受保护的 `_persist_validated_update()` 会验证旧 Patch 与完整文档
  完全等价，再统一执行直接提交或 Candidate 分流。这样现有 API 返回的 Candidate Patch
  不会膨胀成整份客户档案。
- 现有 `create()`、`get()`、`update()`、`list_candidates()`、`accept_candidate()`、
  `reject_candidate()` 的方法签名和返回形状保持不变，现有 Tool/HTTP/Workflow 调用方
  不需要改动。
- 没有修改 Lead Agent Tool 文件、Tool 名称、Tool 参数或挂载配置，也没有增加删除 Tool。

### 步骤 5：同步导出和文档

状态：**已完成**

计划：

- 更新 `subject_memory/__init__.py`、README 和技术指南。
- 更新业务包 README、根 `AGENTS.md` 中受本次重构影响的开发约束。
- 记录删除不是跨任务审计的隐私清除，以及 Tool 打包优化属于后续工作。

已经做：

- `business_platform.subject_memory` 已导出文档状态、revision 操作、删除结果、类型化文档、
  `MutableSubjectMemoryModule` 和统一更新结果。
- 更新主体记忆 README 与技术指南，说明只读/可写模块分工、完整文档 API、逻辑删除、
  Candidate、SQL/InMemory 对齐和新增领域接入方法。
- 技术指南明确逻辑删除不清除旧任务快照、步骤结果、revision 或 candidate 历史，也不
  提供恢复；物理清除需要另行设计合规流程。
- 更新业务包 README 与根 `AGENTS.md`，记录公共模块约束和数据库断代要求。
- 更新上一项任务记忆交接文档，并在更早的领域重构交接文档顶部增加后续变更提示，避免
  接手者继续照旧实现 `get_document()` 或重复领域 Repository 编排。
- 明确记录当前客户档案 Tool 打包或下沉到垂直服务属于后续工作，本次没有动 Tool 清单。

### 步骤 6：静态复查与交付

状态：**已完成**

计划：

- 搜索旧的重复 CRUD 和直接 Repository 调用。
- 核对 SQL/InMemory 方法签名、导出、注释和文档。
- 使用 `git diff --check` 做补丁格式检查。
- 核对没有测试文件被修改。
- 不运行任何测试或运行时验证。

已经做：

- 搜索全部生产代码后，只有 `CustomerProfileMemoryModule` 一个模块实现；它已经继承
  `MutableSubjectMemoryModule`，不再直接调用 Repository 的 create/get/update/Candidate
  方法，也没有遗留生产调用 `get_document()`。
- 核对 `SubjectMemoryRepository` 抽象、`SqlSubjectMemoryRepository` 和
  `InMemorySubjectMemoryRepository` 都实现同一组九个方法，其中包含 `delete()`。
- 核对每个 CREATE、UPDATE、Candidate 接受和 DELETE revision 构造点都显式填写
  `MemoryRevisionOperation`。
- 对本次涉及的六个 Python 文件（包含断代 migration）运行 `ruff format`；随后运行静态
  `ruff check`，结果为 `All checks passed!`。这不是测试，也没有导入或执行业务模块。
- 运行 `git diff --check`，没有空白字符或补丁格式错误。
- 按文件名核对当前差异，没有任何测试文件被本次工作修改。
- 没有运行测试、应用启动、数据库迁移、Python import 或 compile。

## 5. 当前工作树注意事项

开始本任务时，工作树已经有多项未提交改动，主要来自前面的 Workflow Convergence 和
任务记忆快照自动化工作。其中与本次重叠的文件包括：

- `business/src/business_platform/subject_memory/modules.py`
- `business/src/business_platform/integrations/deerflow/tools.py`
- `business/src/business_platform/integrations/deerflow/router.py`
- `business/src/business_platform/verticals/insurance/service.py`
- 多份 README、技术指南和根 `AGENTS.md`

这些改动均属于用户此前要求，不能回滚。本次编辑必须保留现有 `TaskMemoryContext`、
主体后绑定、显式刷新和 Tool 的可选 `task_id` 行为。

## 6. 接手者首先要检查的文件

- `business/src/business_platform/subject_memory/models.py`
- `business/src/business_platform/subject_memory/repository.py`
- `business/src/business_platform/subject_memory/modules.py`
- `business/src/business_platform/subject_memory/__init__.py`
- `business/src/business_platform/verticals/insurance/profile.py`
- `business/src/business_platform/integrations/deerflow/tools.py`
- `business/src/business_platform/integrations/deerflow/router.py`
- `business/src/business_platform/persistence/migrations/versions/0001_business_schema.py`

本文件必须在每完成一个步骤后立即更新，不能等到最后一次性补写。

## 7. 新增可写记忆模块的最短接入路径

接手者新增一种文档时，按以下顺序即可，不需要复制客户档案的 Repository 编排：

1. 定义完整 Pydantic Model，并确定稳定的 `memory_type`。
2. 继承 `MutableSubjectMemoryModule[YourModel]`，实现 `memory_type`、`description` 和
   `data_model`；如果正文保存主体 ID，覆写 `_validate_document_identity()`。
3. 有特殊来源或删除限制时，覆写 `_validate_create_document()`、
   `_validate_update_document()` 或 `_validate_delete_document()`。不要绕过这些入口直接
   操作 ORM Row。
4. 使用 `create_document()`、`read_document()`、`update_document()` 和
   `delete_document()`。`update_document()` 传完整新文档与 `expected_version`，并检查
   `SubjectMemoryUpdateResult.document` 或 `.candidate`。
5. 在垂直服务启动时把模块实例加入 `SubjectMemoryCatalog`，再把 Catalog 一次传给
   `WorkflowTaskService`；不需要给任务表增加字段。
6. 是否把操作暴露为 HTTP 或 Agent Tool 由垂直服务决定。公共模块不会自动挂 Tool。

`_persist_validated_update()` 是为当前客户档案旧 Patch 协议保留的受保护适配点。普通新
模块不要调用它，更不要把它包装成通用字段修改 API。

## 8. 数据库与后续工作提醒

- 本次直接修改 `0001_business_schema.py`，旧数据库即使已经记录相同 revision ID，也没有
  新列。SQL 模式启动前必须使用空业务数据库或清空旧业务表后按当前基线重建；不要新增
  兼容 migration、旧行默认回填或双读分支。
- `delete_document()` 是逻辑删除。需要隐私数据物理清除时，必须另行覆盖当前快照、旧任务
  `memory_context`、任务事件、revision、candidate 和其它副本，不能把本接口当成合规清除。
- 已删除 scope 当前不能恢复，也不能用同 scope 的 create 静默重建。这是本次确认的边界。
- 客户档案 Tool 的合并、打包或下沉到垂直服务尚未实施；后续改造不得把多个文档的全部
  CRUD Tool 无限制地重新挂到 Lead Agent。
