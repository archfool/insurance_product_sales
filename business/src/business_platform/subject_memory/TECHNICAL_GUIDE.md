# Business Domain 主体记忆（`subject_memory`）技术指南

本文档面向需要维护、扩展或接入 `business_platform.subject_memory` 的开发者。内容以当前目录的
实现、持久化迁移和现有保险领域调用方为准，说明已经实现的行为与明确的边界；它不是
未来能力的规划。

## 1. 30 秒快速理解

`subject_memory` 是一个**按所有者隔离、可版本化、可审计的业务文档仓储**。它适合保存
客户档案、家庭资料、设备配置或项目事实等“需要被当作权威数据处理”的信息。

- 一份当前文档由三元 scope 唯一标识：`(owner_id, subject_id, memory_type)`。
- 当前 JSON 快照保存在 `business_subject_memories`；每次已提交变更会追加一条 revision；模型推断
  可先保存为待确认 candidate。
- 直接更新必须携带读取到的 `expected_version`；提出候选必须携带其 `base_version`。
  Repository 用比较并交换（CAS）避免旧写入静默覆盖新数据。
- Repository 提供领域无关的 JSON 存储、Patch、审计和并发原语；
  `SubjectMemoryModule` 负责类型化读取，`MutableSubjectMemoryModule` 负责完整文档 CRUD，
  具体 Schema 和业务不变量仍由领域子类声明；各层都不从对话自动提取事实。
- SQL 后端用于 SQLite/PostgreSQL 持久化；内存后端用于 `database.backend=memory` 和测试。

它和宿主 Agent 的“用户长期记忆”不同：后者通常由 LLM 尽力维护，而主体记忆是业务系统
必须显式校验、可追溯且受版本保护的“权威业务文档”。二者不应互相替代。

## 2. 模块边界、目录和阅读顺序

### 2.1 业务核心与领域层的责任边界

`subject_memory` 位于独立的业务包，不导入 DeerFlow 或宿主 `app.*`。它不知道领域术语和
鉴权实现；应用层可以依赖它并补上领域规则。当前保险垂直切片是一个接入示例，但不是该
模块的依赖。

```mermaid
flowchart LR
    Caller["调用方：HTTP / Tool / 领域服务"] --> Owner["从可信上下文解析 owner_id"]
    Owner --> Domain["领域模块：Schema、来源策略、不变量"]
    Domain --> Mutable["MutableSubjectMemoryModule：文档级 CRUD"]
    Mutable --> Repo["SubjectMemoryRepository"]
    Repo --> Patch["JSON Pointer Patch + 深拷贝"]
    Repo --> SQL["SqlSubjectMemoryRepository"]
    Repo --> Memory["InMemorySubjectMemoryRepository"]
    SQL --> Tables["快照 / revision / candidate 三张表"]
```

责任划分如下。

| 层 | 负责 | 不负责 |
| --- | --- | --- |
| `SubjectMemoryRepository` | owner 过滤、三元 scope、底层 JSON Patch、版本 CAS、逻辑删除、revision、候选暂存、深拷贝 | HTTP 鉴权、业务 Schema、字段授权、来源可信度、LLM 事实抽取 |
| `SubjectMemoryModule` / `MutableSubjectMemoryModule` | Pydantic 完整文档恢复、文档级 CRUD、模型推断分流、领域校验钩子 | 字段级通用 Mutation、HTTP/Tool 暴露方式、具体业务身份规则 |
| 领域子类/服务 | 声明 Schema 与不变量、限制来源、处理冲突和审核、按需保留旧外部接口 | 重复实现事务、SQL 行模型、通用 CRUD 编排 |
| Gateway / Tool Runtime | 从已认证请求或运行时上下文生成 `owner_id`，把错误映射为 API/UI 语义 | 信任客户端或模型传来的 owner 标识 |

### 2.2 文件地图

| 文件 | 作用 | 推荐阅读点 |
| --- | --- | --- |
| [`models.py`](models.py) | Pydantic 值对象和来源/文档/revision/候选状态枚举 | `MemoryDocumentStatus`、`SubjectMemoryDocument` |
| [`modules.py`](modules.py) | 类型化读取、文档级 CRUD、只读快照和启动期目录 | `SubjectMemoryModule`、`MutableSubjectMemoryModule` |
| [`../workflows/memory.py`](../workflows/memory.py) | 把完整目录自动固化到根任务 | `TaskMemoryContext`、`TaskMemoryCoordinator` |
| [`repository.py`](repository.py) | Patch 算法、Repository 抽象、ORM 行和两种后端实现 | `apply_patch()`、`delete()`、`accept_candidate()` |
| [`__init__.py`](__init__.py) | 稳定公开导入面 | 领域代码应优先从这里导入 |
| [`README.md`](README.md) | 模块的精简概览 | 初次定位 |
| `../persistence/migrations/versions/0001_business_schema.py` | 三张 SQL 表及索引的 Alembic 迁移 | 部署与表结构 |
| `../insurance/profile.py` | 当前领域层如何做整档校验和来源分流 | 接入范例 |

理解实现的推荐顺序是：`models.py` → `repository.py` 中的 Patch 函数 → Repository 抽象
→ SQL 后端 → 内存后端 → `modules.py` 的两个基类 → 保险
`CustomerProfileMemoryModule`。

## 3. 核心概念与数据契约

### 3.1 三元 scope 是逻辑主键

| 字段 | 含义 | 注意事项 |
| --- | --- | --- |
| `owner_id` | 数据所有者/租户边界 | 每个公开读取和写入接口都显式要求它；调用方必须从可信认证上下文解析它。 |
| `subject_id` | 业务主体 ID | 例如客户、家庭、设备或项目；**不是** LangGraph 的 `thread_id`。 |
| `memory_type` | 同一主体下的文档类别 | 例如 `insurance.customer-profile`；建议使用领域命名空间，避免不同模型共享同一份 JSON。 |

SQL 表对这三个字段建立 `uq_business_subject_memory_scope` 唯一约束。物理主键 `id` 是 UUID，但
调用方可见的身份和隔离边界始终是这个三元组。`thread_id` 与 `task_id` 只是 revision/
candidate 的可选来源信息，不参与主体身份。

### 3.2 公共值对象

公开 API 返回 Pydantic 值对象，而不是 SQLAlchemy ORM 行。这保证调用方不能在 Session
之外继续依赖 ORM，也避免经由可变 JSON 引用绕过版本控制。

| 类型 | 关键字段 | 含义 |
| --- | --- | --- |
| `SubjectMemoryDocument` | scope、`version`、`data`、`status`、删除元数据、时间 | Repository 内部使用的完整快照；逻辑删除后仍保留最后 `data`。 |
| `TypedSubjectMemoryDocument[T]` | scope、`version`、`data: T`、时间 | 模块对外返回的活动文档；`data` 已经过具体 Pydantic Schema 和身份钩子。 |
| `DeletedSubjectMemoryDocument` | scope、删除后版本、`deleted_at`、`reason` | 删除成功的最小结果；刻意不再次返回已删除的完整数据。 |
| `SubjectMemoryRevision` | 版本边、`operation`、可选 `patch`、来源和审计元数据 | CREATE/UPDATE 保存 Patch；DELETE 的 Patch 为 `None`。 |
| `SubjectMemoryCandidate` | scope、`base_version`、`patch`、`source`、`status`、`resolved_at` | 尚未写入当前文档的候选变更。 |
| `SubjectMemoryUpdateResult[T]` | `document` 或 `candidate` | 完整文档更新的统一结果；两个字段必须且只能出现一个。 |

所有 Repository 返回的 JSON/模型均经过深拷贝；修改返回对象不会修改已存数据。

### 3.3 来源与候选状态

`MemoryUpdateSource` 是审计元数据，取值如下。

| 值 | 语义 | 通常的领域策略 |
| --- | --- | --- |
| `user_explicit` | 用户在对话、表单等受信输入中明确陈述 | 可在整档校验后直接提交 |
| `authoritative_api` | 已授权外部系统返回 | 可在字段映射和整档校验后直接提交 |
| `model_inference` | LLM 基于上下文的推断 | 应先变成 candidate，等待人工/用户确认 |
| `system_derived` | 受控规则计算出的派生结论 | 通常保存到任务输出或分析结果，而不是覆盖原始事实 |

每个 SQL/内存 Repository 在构造时接受一个不可由单次请求覆盖的 `MemoryWritePolicy`：

| 策略 | `create()` / `apply_patch()` 中的 `MODEL_INFERENCE` | 使用场景 |
| --- | --- | --- |
| `REQUIRE_MODEL_REVIEW`（默认） | 拒绝，调用方必须使用 `propose_candidate()` | 所有普通业务资料和保险运行时。 |
| `ALLOW_DIRECT_MODEL_INFERENCE` | 允许直接写入，仍需要版本 CAS、审计和领域校验 | 已有等效独立审核控制的明确 Repository 装配例外。 |

策略只约束模型推断，不能证明其他来源可信；调用方仍必须从认证上下文决定谁可声称
`user_explicit` 或 `authoritative_api`，并校验完整领域文档。无论使用哪种策略，
`propose_candidate()` 始终只接受 `MODEL_INFERENCE`，不会成为普通写入的旁路。当前保险
运行时显式装配 `REQUIRE_MODEL_REVIEW`，其 `CustomerProfileMemoryModule` 也会将模型更新分流至候选区。

在没有并发的常规审核流程中，候选状态是单向生命周期：

```text
PENDING ──接受──> ACCEPTED
   │
   └──拒绝──> REJECTED
```

`ACCEPTED` 和 `REJECTED` 都是终态。拒绝不会改变当前快照，也不会新增 revision。

### 3.4 模块级文档操作

业务服务优先使用模块级 API，而不是直接编排 Repository：

| 方法 | 所属基类 | 输入/返回 | 语义 |
| --- | --- | --- | --- |
| `read_document()` | `SubjectMemoryModule` | owner、subject → 类型化文档或 `None` | 读取 ACTIVE 文档，统一复核 scope、Schema 和领域身份。 |
| `create_document()` | `MutableSubjectMemoryModule` | 完整文档、来源和审计信息 → 类型化版本 1 文档 | 创建新 scope；已存在或已删除的同 scope 都冲突。 |
| `update_document()` | `MutableSubjectMemoryModule` | 完整新文档、`expected_version` 和来源 → `SubjectMemoryUpdateResult` | 明确事实直接 CAS；模型推断生成 Candidate。 |
| `delete_document()` | `MutableSubjectMemoryModule` | `expected_version`、来源和原因 → 删除结果 | 逻辑删除并写 revision；不返回原数据。 |

`SubjectMemoryCatalog` 只接收 `SubjectMemoryModule` 并调用 `snapshot()`，不会暴露上述写入
方法。HTTP/Tool 是否提供某个文档操作仍由垂直服务决定；继承可写模块不等于自动把四个
操作挂到 Lead Agent。

## 4. Repository 接口

`SubjectMemoryRepository` 是模块基类下面的异步存储抽象。SQL 与内存实现都提供下列
操作；普通领域代码优先使用上一节的模块 API，只有实现新的存储后端或受控旧接口适配时
才直接处理这些低层方法。

| 方法 | 必要输入 | 返回 | 实际效果 |
| --- | --- | --- | --- |
| `create()` | scope、初始 `data`、`source` | `SubjectMemoryDocument` | 创建版本 1 快照，并同时追加 `0 → 1` 的初始 revision。 |
| `get()` | 完整 scope（含 owner） | 文档或 `None` | 只读取 ACTIVE 快照；不存在、已删除和其他 owner 都不会暴露文档。 |
| `apply_patch()` | scope、`expected_version`、Patch、来源 | 新文档 | 验证 Patch，并在版本仍匹配时提交下一版快照和 revision。 |
| `delete()` | scope、`expected_version`、来源 | `DeletedSubjectMemoryDocument` | 在版本仍匹配时逻辑删除，版本加一并追加 DELETE revision。 |
| `list_revisions()` | 完整 scope、可选 `after_version` 与 `limit` | revision 列表 | 按 `to_version` 升序返回一页历史；用最后一项的 `to_version` 续页。 |
| `propose_candidate()` | scope、`base_version`、Patch、`model_inference` | candidate | 验证 Patch 后保存 `PENDING` 候选，不改变当前文档。 |
| `list_candidates()` | 完整 scope、可选 `pending_only`、`(after_created_at, after_id)` 与 `limit` | candidate 列表 | 按稳定的 `(created_at, id)` 升序返回一页历史；可仅查询 `PENDING` 候选。 |
| `accept_candidate()` | `candidate_id`、`owner_id` | 新文档 | 若候选仍 pending 且其基线版本仍匹配，则提交 Patch、追加 revision。 |
| `reject_candidate()` | `candidate_id`、`owner_id` | 已拒绝 candidate | 只把 pending 候选标记为拒绝。 |

`create()`、`apply_patch()`、`delete()` 和 `propose_candidate()` 支持可选 `reason`、`thread_id`、
`task_id`，用于解释来源和把审计记录关联到会话或持久化任务。它们不是授权参数；
`accept_candidate()` / `reject_candidate()` 只接收 candidate ID 和 owner。

两种列表的默认页大小均为 100，`limit` 必须在 1 到 500 之间。调用方以返回页最后一项作为
下一页游标：revision 传入 `after_version=last.to_version`；candidate 必须同时传入
`after_created_at=last.created_at` 和 `after_id=last.id`。两个 candidate 游标字段不得只传其一。
接口不额外返回 `has_more`，所以获得正好等于 `limit` 条的页面后，调用方可再请求一次以确认
是否还有记录。

### 4.1 常见异常与调用方动作

| 异常/结果 | 何时发生 | 调用方应该做什么 |
| --- | --- | --- |
| `MemoryConflictError` | scope 已存在、文档不存在、`expected_version` 或 `base_version` 过期、数据库 CAS 或候选条件更新失败 | 重新读取当前文档；按领域规则重新计算、合并或转人工处理，不能盲目重放旧 Patch。 |
| `InvalidMemoryPatch` | 路径不合法、父节点不存在、无法穿过标量、列表下标不合法 | 修正 Patch；不要把它当作可重试的并发冲突。 |
| `InvalidMemoryPayload` | scope、JSON 载荷、分页游标、页大小或审计元数据不满足公共约束 | 更正请求；不要把它当作基础设施或并发错误。 |
| `ValueError` | 默认写入策略拒绝模型推断直写、非 `MODEL_INFERENCE` 来源调用 `propose_candidate()`，或领域校验失败 | 走候选审核路径、更正来源或领域数据。 |
| `KeyError` | candidate 不存在、不是该 owner 的 candidate，或已经不是 pending | 将其按“找不到可操作候选项”处理；当前保险 HTTP 层映射为 404。 |
| 其他数据库/基础设施异常 | 连接、超时、驱动、序列化或迁移等非完整性错误 | 记录并按基础设施故障处理；Repository 不会把它们伪装为并发冲突。 |
| `None` / 空列表 | 没有匹配的文档或列表记录；也可能是已存在 scope 尚无 candidate | 不要据此区分不存在、无权限或其他租户中存在资源。 |

当前保险 Router 将 `KeyError` 映射为 HTTP 404，`MemoryConflictError` 映射为 409，
`InvalidMemoryPatch`、`InvalidMemoryPayload`（均为 `ValueError`）以及 Pydantic
`ValidationError` 映射为 422；未分类的基础设施异常保持为不泄露内部细节的 HTTP 500。

## 5. 数据库模型、迁移与启动装配

### 5.1 三张表

| 表 | 角色 | 关键列/约束 |
| --- | --- | --- |
| `business_subject_memories` | 当前物化快照 | scope、`version`、`data_json`、`status`、`deleted_at`、`deletion_reason`、时间；scope 三元唯一约束。 |
| `business_subject_memory_revisions` | 追加式已提交审计 | scope、版本边、`operation`、可空 `patch_json`、来源/理由/线程/任务、创建时间。 |
| `business_subject_memory_candidates` | 未决和已决的模型推断 | scope、`base_version`、`patch_json`、来源、`status`、理由/来源关联、创建/解决时间；索引 `owner_id`、`(owner_id, subject_id, memory_type, status)`、完整历史页 `(owner_id, subject_id, memory_type, created_at, id)` 和待审核页 `(owner_id, subject_id, memory_type, status, created_at, id)`。 |

快照表为读路径服务，因此不需要为读取当前资料重放全部 Patch。逻辑删除只把快照状态改为
`deleted`，不会清空 `data_json`；普通读取使用 `active` 条件隐藏它。revision 表只记录已经
提交的版本跃迁；candidate 表保存尚未被采纳或被拒绝的推断审计。

### 5.2 初始 revision 的特殊形式

第一次 `create()` 会在同一操作内写入：

```text
当前快照：version = 1, data = <初始完整对象>
审计记录：from_version = 0, to_version = 1, patch = {"": <初始完整对象>}
```

空字符串路径是明确支持的“根对象替换”语义，因此初始 revision 可以被理解为从概念上的
空对象替换为初始快照。重放/导出工具仍应特别处理 `0 → 1` 的版本边：它没有对应的已存
版本 0 文档，且必须验证每一条 revision 的版本链连续。

### 5.3 迁移和 Repository 选择

表结构由独立 Alembic revision `0001_business_schema` 创建，revision
`0004_subject_memory_hardening` 为候选分页补充索引。ORM 行类同时被
`business_platform.persistence.models` 导入，以便本包的 `Base.metadata` 和 Alembic 能发现
这些表。`bootstrap_business_schema(engine)` 使用独立的 `business_alembic_version` 版本表
升级业务迁移后，保险运行时依据 session factory 选择后端：

本次文档 CRUD 按断代方案直接修改了 `0001_business_schema`，没有新增给旧库补列的
migration。已经执行过旧版 `0001` 的数据库即使版本号相同，也没有 `status`、删除元数据和
revision `operation` 等新列；必须清空旧业务数据库或业务表后按当前迁移链重建，不能原地
升级。该约束是明确选择，不应补兼容分支或旧行默认值来掩盖结构不一致。

| `database.backend` | 运行时 Repository | 特性 |
| --- | --- | --- |
| `memory` | `InMemorySubjectMemoryRepository` | 进程内、重启即丢失；适合开发和测试。 |
| `sqlite` | `SqlSubjectMemoryRepository` | 本地持久化；适合单节点。 |
| `postgres` | `SqlSubjectMemoryRepository` | 持久化并适合多实例部署。 |

主体记忆没有单独的 `config.yaml` 段；它跟随通用 `database` 配置。`database` 是启动期
基础设施配置，更改后需要重启进程。接入其他宿主的程序则可直接把
`async_sessionmaker[AsyncSession]` 传给 `SqlSubjectMemoryRepository`。

不要手工只建主体记忆三张表；应由宿主的业务扩展启动钩子调用
`bootstrap_business_schema(engine)`。该调用只管理 `business_` 前缀表，不会读取或修改
宿主应用的 Alembic 版本表。

## 6. 写入与审核流程

### 6.1 创建和显式更新

```mermaid
sequenceDiagram
    participant C as 调用方/领域服务
    participant R as Repository
    participant D as 当前快照
    participant H as Revision 历史

    C->>R: create(scope, data, source)
    R->>D: 写入 version=1
    R->>H: 写入 0→1 初始审计
    Note over D,H: SQL 后端同一事务提交

    C->>R: apply_patch(scope, expected_version, patch)
    R->>R: 在副本上验证并应用 Patch
    R->>D: UPDATE ... WHERE id AND version=expected_version
    alt CAS 成功
        R->>H: 追加 expected_version→expected_version+1
        R-->>C: 新快照
    else CAS 失败
        R-->>C: MemoryConflictError（无孤儿 revision）
    end
```

SQL `apply_patch()` 的核心顺序是：

1. 用完整 scope 读取当前行，并先判断 `row.version == expected_version`；
2. 对当前 `data_json` 的副本执行 Patch 结构校验；
3. 执行带 `id AND version = expected_version` 条件的 `UPDATE`；
4. 仅当 `rowcount == 1` 时添加 revision；
5. 在一次 `commit()` 中落下新快照和新 revision。

第 3 步才是最终的并发仲裁。即使两个请求都在第 1 步读到相同版本，也至多一个请求能
推进文档版本。`create()` 的并发创建由 scope 唯一约束兜底；重复或并发创建会对调用方
表现为 `MemoryConflictError`。

### 6.2 文档级逻辑删除

`MutableSubjectMemoryModule.delete_document()` 先读取并执行领域删除钩子，再调用 Repository
的 `delete()`。SQL 后端使用 `id + expected_version + status=active` 进行 CAS；成功后：

1. 当前行版本加一，状态变成 `deleted`，记录删除时间和原因；
2. 最后一份 `data_json` 保留，不在删除响应中返回；
3. 同一事务追加一条 `operation=delete`、`patch_json=NULL` 的 revision；
4. 普通读取、更新、Candidate 创建和 Candidate 接受都不再选择该文档；
5. scope 唯一键继续保留，普通创建不能把删除偷偷解释成恢复。

逻辑删除只解决“业务流程不再使用这份当前文档”，不负责隐私数据物理清除。旧任务快照、
步骤结果、revision 和 candidate 可能仍含有删除前资料；如需合规清除，必须另行定义所有
副本、保留期和审计例外的清理流程。

### 6.3 模型推断的候选审核

```mermaid
sequenceDiagram
    participant M as 模型/调用方
    participant S as 领域服务
    participant R as Repository
    participant C as Candidate
    participant D as 当前文档
    participant H as Revision

    M->>S: 推断 Patch + 读取到的版本
    S->>S: 整档 Schema 校验、来源策略
    S->>R: propose_candidate(base_version, MODEL_INFERENCE)
    R->>D: 读取并验证版本、Patch 可应用
    R->>C: 保存 PENDING（文档不变）

    M->>R: accept_candidate(candidate_id, owner_id)
    R->>C: 读取 owner 范围内的 pending candidate
    R->>D: 用 base_version 进行文档 CAS
    R->>H: 追加 revision
    R->>C: UPDATE ... WHERE status=PENDING 标为 ACCEPTED
    Note over D,C: 快照、revision、候选终态同一事务提交
```

候选流程的关键语义：

1. `propose_candidate()` 只接受 `MODEL_INFERENCE`。它先确认当前文档存在、版本等于
   `base_version`，并验证 Patch 能应用；随后只写入 `PENDING` candidate。
2. candidate 创建后，其他事务仍可更新文档。此时候选会自然变旧；系统不会自动 rebase
   或合并它。
3. `accept_candidate()` 再次检查 owner、pending 状态、当前文档版本和 Patch，并以
   candidate 的 `base_version` 执行同样的文档 CAS。随后仅在
   `status = pending` 时将 candidate 改为 `accepted`；文档 CAS、revision 插入和状态切换在
   同一事务中提交，任一步失败都会回滚整笔写入。
4. `reject_candidate()` 同样只在 `status = pending` 时改为 `rejected` 并写入
   `resolved_at`；它不会触碰快照或 revision。
5. 并发接受/拒绝（或两次接受）同一候选时，条件状态更新保证只有一个操作能赢得终态。
   落败的写入会得到 `MemoryConflictError` 或在读取时发现候选已不是 pending；不会出现
   “候选已拒绝但文档仍因该候选被更新”的状态矛盾。

SQL 后端以文档版本 CAS 防止旧候选覆盖较新的资料，并以候选 `status = pending` 的条件更新
仲裁审核决定。内存后端把候选检查、文档/revision 写入和终态切换放在同一把锁内完成；两种
后端都保证接受成功时的三项状态不可分割。

## 7. 乐观并发、事务与后端差异

### 7.1 版本的含义

- 新文档从版本 `1` 开始。
- 每次 `apply_patch()`、`delete()` 成功或 candidate 被成功接受时，版本恰好加 `1`。
- `expected_version` / `base_version` 是“我基于哪一版快照作出决定”的前置条件，不是
  用于排序的时间戳。
- 候选被拒绝不会增加文档版本。

发生冲突后的推荐处理是：重新读取 → 根据当前完整文档和领域规则重算 Patch → 再做整档
校验 → 使用新的版本提交。不要直接以新版本重发旧 Patch：它可能覆盖后来已确认的事实。

### 7.2 SQL 与内存后端比较

| 维度 | `SqlSubjectMemoryRepository` | `InMemorySubjectMemoryRepository` |
| --- | --- | --- |
| 存储 | SQLite 或 PostgreSQL 的三张表 | 进程内 `dict` / `list` |
| 并发保护 | 文档 `UPDATE ... WHERE version` CAS；候选 `UPDATE ... WHERE status='pending'` 条件终态更新；写操作使用 `AsyncSession` | 单个 `asyncio.Lock` 原子保护文档、revision 和候选状态 |
| 持久化 | 有 | 无，重启即丢失 |
| 跨进程/多实例 | 由数据库事务与 CAS 协作 | 不支持 |
| 返回对象 | 将 ORM JSON 深拷贝为 Pydantic 值对象 | `model_copy(deep=True)` |
| 适用场景 | 生产/需要审计的部署 | `database.backend=memory`、单进程测试 |

内存后端在单一事件循环内提供与 SQL 后端相同的候选终态原子性：接受候选时，文档、revision
和 `accepted` 状态会在同一临界区内写入；拒绝也在同一把锁内从 `pending` 切换到终态。它仍
不是 SQL 事务的替代品：不提供跨进程持久化、分布式锁或多实例协调，因此不要用它验证这些
部署场景。

## 8. JSON Pointer Patch 的实际语义

### 8.1 格式

本模块接受的是“**绝对 JSON Pointer 路径 → 替换值**”的字典，不是 RFC 6902 的 JSON Patch
操作数组：

```python
patch = {
    "/financial/annual_income": "350000",
    "/members/0/health_summary": "用户明确说明无慢性病",
}
```

路径 token 按 RFC 6901 解码，且顺序为先 `~1 → /`、后 `~0 → ~`。因此，若字典键本身是
`"a/b"`，路径应为 `/a~1b`；若键包含 `~`，应写成 `~0`。空字符串路径 `""` 是唯一的
特殊路径，表示把根替换为一个新的 JSON 对象；`"/"` 则表示根对象内键名为空字符串的字段。

### 8.2 支持与不支持的操作

| 情况 | 当前行为 |
| --- | --- |
| 空 Patch | 抛出 `InvalidMemoryPatch`；不会制造无内容的版本或审计记录。 |
| 路径既不是 `""`，也不以 `/` 开头 | 抛出 `InvalidMemoryPatch`。 |
| 无效的 `~` 转义 | 抛出 `InvalidMemoryPatch`；只接受 `~0` 与 `~1`。 |
| `""` 根路径 | 可将完整根替换为 JSON 对象；由于路径不可重叠，它不能和其他路径同时出现。 |
| 中间字典键/列表项不存在 | 抛出 `InvalidMemoryPatch`；不会自动创建父容器。 |
| 字典叶子 | 可新增或替换键。 |
| 列表叶子 | 只能替换已有的 `0` 或非零开头的十进制下标，不能 append。 |
| `-`、`-1`、`+1`、`01` 列表 token | 不支持。 |
| 删除、移动、复制、测试操作 | 不支持；它们属于 RFC 6902 操作模型，不是本实现的一部分。 |
| 多条路径 | 必须互不重叠；结果不依赖映射插入顺序。 |

算法始终在 `data` 的深拷贝上工作，并且写入值也会深拷贝。若任一路径失败，原始输入和
已持久化快照均不会被部分修改。

调用方不能在同一个 Patch 中提交相互重叠的 Pointer（包括根路径和任意其他路径）；这避免
了将结果建立在 Python 映射插入顺序上的审计和重放歧义。

### 8.3 写入载荷上限

公共 Repository 在进入任一后端前验证下列上限，以保护当前快照、revision 和候选审计表。
字节数以紧凑 UTF-8 JSON 表示计算；领域可设置更严格的限制。

| 载荷 | 上限 |
| --- | --- |
| 当前文档 JSON | 1,000,000 字节，最多 64 层 |
| Patch JSON | 256,000 字节，最多 100 个路径，最多 64 层 |
| 单条 Pointer 路径 | 最多 64 个 token |
| `reason` | 最多 4,000 个字符 |

文档和 Patch 只接受原生 JSON 值（对象、数组、字符串、数值、布尔值和 `null`），对象键必须是
字符串，且不能有循环引用。这避免 SQLite/PostgreSQL 与内存后端对 Python 专有值（例如
`tuple`、`set`、`datetime` 或非字符串字典键）的不同规范化行为。

## 9. 安全、完整性和审计边界

### 9.1 owner 是必须的租户过滤器，不是完整鉴权系统

所有 Repository 操作要求或内部使用 `owner_id`：

- 当前文档的读取/更新按完整三元 scope 过滤；
- revision/candidate 列表同样带 owner 条件；
- candidate 的接受和拒绝按 `candidate_id + owner_id` 查询。

这降低了“仅凭 subject ID 或猜测 candidate UUID 跨租户访问”的风险，但 Repository 无法知道
调用者提供的 owner 是否可信。HTTP 层必须从认证中取得 owner，Tool 必须从受控 runtime
context 取得 owner；不能把它暴露为客户端/模型可自由填写的参数。

### 9.2 Schema 校验必须在领域层完成

通用 Repository 只知道“根对象 + Pointer 可遍历”，不知道字段类型、必填关系、枚举、
引用完整性或不可变 ID。`SubjectMemoryModule.read_document()` 负责按 `data_model` 恢复
类型，`MutableSubjectMemoryModule.create_document()` / `update_document()` 则统一执行完整
Schema、身份钩子、来源分流和版本提交。新模块的正确顺序是：

1. 定义完整 Pydantic 文档和稳定 `memory_type`；
2. 在 `_validate_document_identity()` 等领域钩子中声明正文与 scope 的关系；
3. 调用 `create_document()` 或向 `update_document()` 提交完整新文档；
4. 检查 `SubjectMemoryUpdateResult` 是已提交文档还是 Candidate；
5. 处理 `MemoryConflictError` 并在必要时重新读取、重算完整文档。

当前客户档案的外部接口暂时仍接收 JSON Pointer Patch。该 Patch 只在保险领域适配层中
应用到副本，用来维护 `field_evidence` 并生成完整 `CustomerProfile`；从那里开始仍走公共
基类的受保护持久化入口。基类会复核 Patch 结果与完整文档完全一致，再执行 Candidate 或
CAS；这不是新记忆模块需要复制的通用写法。

`data` 和 Patch 的值必须是原生 JSON 值，通用仓储不会替调用方执行 `jsonable_encoder` 或
领域序列化；领域模型应像保险实现一样使用 `model_dump(mode="json")` 生成载荷。两个后端
都执行这项校验，因此不能借内存模式写入 SQL 后端无法一致表示的 Python 对象。

### 9.3 事实未知与“确认没有”必须区分

JSON 数据中的 `null` 与空数组/空对象由领域定义，不应被 Repository 自动归一化。当前保险
模型明确把 `policies: null` 解释为“尚未收集”，把 `policies: []` 解释为“已确认无保单”；
将前者误写为后者会制造虚假的业务结论。

### 9.4 审计边界

每条已提交 revision 都记录来源、理由以及可选 thread/task 关联。它提供的是“哪次提交
改变了什么”的审计链，不等同于字段级事实来源、审批人身份或不可篡改事件账本。

当前模块提供带版本控制的文档逻辑删除，但没有恢复到旧版、已删除文档恢复、物理清除、
candidate 自动过期清理或历史自动压缩 API。逻辑删除仍保留最后快照和审计历史。需要其它
能力时，应先定义保留/合规规则，再在领域或通用层增加明确操作；不能通过直接改写表来绕过
版本和审计约束。

### 9.5 历史保留与运行监控

revision 是版本链的一部分，默认永久保留；candidate 也默认保留其审核结论。Repository 不会
因年龄、状态或页数自动清理记录，以免在未知的合规期限下破坏审计证据。需要归档或清理时，
应由应用/运维任务在明确授权后实施，并至少满足以下规则：

1. 定义每个 `memory_type` 的保留期限、法务保全例外和可恢复归档位置；不能使用全局固定期限。
2. 归档 revision 时保留完整的版本边、顺序和完整性校验信息；删除前必须确认审计方不再需要
   在线重放该 scope。
3. 仅处理已决 candidate，按 owner/scope、稳定游标和小批次执行；不得删除仍为 `PENDING` 的
   用户审核项。
4. 监控每个 scope 的 revision 增长、待审核候选数量与年龄、分页查询延迟、Patch 大小和 CAS
   冲突率；它们分别揭示异常写入、审核积压、索引退化、载荷膨胀和并发竞争。

这是一项运维/合规策略边界，而不是当前 Repository 可安全默认执行的删除策略。

## 10. 当前保险接入：一个完整范例

保险模块用 `memory_type = "insurance.customer-profile"` 保存每位认证用户拥有的客户家庭
档案。调用链如下：

```text
Gateway 生命周期
  └─ initialize_insurance_service(session_factory)
       └─ build_workflow_persistence(...)
            ├─ 有 session factory：四个 SQL Repository
            └─ 无 session factory：四个 InMemory Repository

REST /api/insurance 或保险 Agent Tool
  └─ InsuranceService
       ├─ SubjectMemoryCatalog
       │    ├─ CustomerProfileMemoryModule
       │    │    ├─ 继承 MutableSubjectMemoryModule
       │    │    ├─ 旧 Patch 只在领域适配层生成完整新档案
       │    │    ├─ CustomerProfile.model_validate(...)
       │    │    ├─ 维护 field_evidence 与 customer_id 不变量
       │    │    └─ 公共基类：校验 Patch 与完整文档一致，再提交或生成 Candidate
       │    └─ 其它启动期关联的 SubjectMemoryModule
       └─ WorkflowTaskService → WorkflowEngine
```

### 10.1 API 和 Tool 的 owner 处理

| 入口 | owner 来源 | 对主体记忆的作用 |
| --- | --- | --- |
| `POST/GET/PATCH /api/insurance/customers/...` | Gateway 认证用户；无认证本地模式回退到 DeerFlow 的有效默认用户 | 创建、读取、直接更新或生成候选项 |
| `GET /api/insurance/customers/{id}/candidates` | 同上 | 以 `pending_only`、`limit`、`after_created_at` 和 `after_id` 列出该 owner 的候选历史页 |
| `POST /api/insurance/candidates/{id}/accept` / `reject` | 同上 | 审核候选项 |
| `insurance_create_customer_profile` / `insurance_get_customer_profile` / `insurance_update_customer_profile` Tool | `ToolRuntime` 的受控用户上下文 | 模型不能伪造 `owner_id` |

保险 PATCH 请求目前只公开 `user_explicit` 和 `model_inference` 两种来源：前者直接提交，后者
返回 `profile=null`、`version=null` 和 `candidate`。保险 Agent Tool 则额外把同一情形包装为
`status="pending_confirmation"`。真实外部适配器若带来权威资料，应该先把数据转换为受校验的
客户档案 Patch，再通过 `CustomerProfileMemoryModule` 以 `AUTHORITATIVE_API` 提交。
当前保障检视启动流程不会自动把外部 Adapter 返回值写入档案：现有 Mock 返回空 Patch，真实
同步仍是领域集成方需要实现的工作。

### 10.2 任务记忆如何自动固化

`InsuranceService` 构造 `SubjectMemoryCatalog` 后，只在创建
`WorkflowTaskService` 时传入一次。根任务已经有可信 `subject_id` 时，
`WorkflowEngine.start()` 会在创建任务前通过 `TaskMemoryCoordinator` 调用
`snapshot_all()`；客户编码在 Input 后才被真实档案验证时，确定性只读 Handler 通过
`SkillExecutionResult.bind_subject_id` 请求同一条绑定路径。

最终快照保存在根 `TaskInstance.memory_context`，包含主体、统一采集时间和按
`memory_type` 索引的 `SubjectMemoryModuleSnapshot`。有数据的快照携带说明、版本和经
领域 Pydantic Model 规范化的完整数据；模块已关联但当前主体没有文档时显式保存
`available=false`。Subworkflow 和 Workflow Run 只保存 `root_task_id`，执行时由 Engine
读取根上下文，不在每个 child payload 中复制大块资料。

普通 `advance` 使用冻结快照，不自动跟随正式文档变化。用户明确补充资料并由领域模块
成功提交后，纯只读根任务若正处于 `WAITING_INPUT`，应用可以调用
`refresh_memory_context()`。Engine 生成新的任务 revision，并从 DAG 开头重算所有节点，
而不是只丢弃等待节点的 `continuation_state`；否则已完成结果可能仍引用旧资料。Router、
Subworkflow、Loop 或写操作任务应启动新任务。SQL 任务事件保存每个 revision 的完整
payload，所以刷新前后的依据都可审计。

持久化不等于自动向模型公开。`WorkflowAgentDefinition.include_memory_context` 默认
`False`；需要全部记忆参与推理的保障检视显式开启。Handler、Rule 和 Evaluator 通过各自
执行上下文读取深拷贝，不能借该对象绕过具体 `SubjectMemoryModule` 的写入规则。

## 11. 接入新领域的推荐做法

以“设备维护档案”为例，建议按以下顺序实现：

1. 定义稳定的 `memory_type`，如 `asset.device-profile`；不要把不同 JSON Schema 混在同一
   type 下。
2. 用 Pydantic 定义完整文档模型，明确 `None`、空集合和默认值的业务含义。
3. 只读资料继承 `SubjectMemoryModule[DeviceProfile]`；需要文档 CRUD 的资料继承
   `MutableSubjectMemoryModule[DeviceProfile]`。声明 `memory_type`、说明、`data_model`，
   并在 `_validate_document_identity()` 中核对正文身份和 `subject_id`。
4. 在服务启动时把所有模块装进一个 `SubjectMemoryCatalog`，并传给
   `WorkflowTaskService(memory_catalog=...)`。不要在每个任务启动方法中手工遍历模块。
5. 调用 `create_document()`、`read_document()`、`update_document()` 或
   `delete_document()`；更新传入完整新文档和读取到的 `expected_version`，不要为每种
   记忆重复包装 Repository Patch。
6. 为每种 `MemoryUpdateSource` 制定显式策略：哪些可直接提交，哪些要 candidate，哪些根本
   不能作为事实写入。
7. 用 `reason`、`thread_id`、`task_id` 写入足够的可追溯信息；不要把未清洗的外部响应或
   大段提示词直接塞进理由字段。
8. 在应用启动时把模块 Factory 加入对应垂直 runtime，由 `SubjectMemoryCatalog` 拒绝
   重复类型并冻结本次服务可见模块集合。
9. 为冲突、非法 Patch、跨 owner、候选过期以及 `None`/空集合语义写测试。
10. 仅当通用 ORM 表结构发生变化时才增加 Alembic revision。新增一个 `memory_type` 本身不
   需要新表或新迁移，因为文档有效载荷存放在 `data_json`。

一个最小可写模块骨架如下：

```python
class DeviceProfileMemoryModule(MutableSubjectMemoryModule[DeviceProfile]):
    @property
    def memory_type(self) -> str:
        return "asset.device-profile"

    @property
    def description(self) -> str:
        return "设备的权威结构化维护档案。"

    @property
    def data_model(self) -> type[DeviceProfile]:
        return DeviceProfile

    def _validate_document_identity(
        self,
        *,
        owner_id: str,
        subject_id: str,
        document: DeviceProfile,
    ) -> None:
        del owner_id
        if document.device_id != subject_id:
            raise ValueError("device_id must match subject_id")

result = await module.update_document(
    owner_id=owner_id,
    subject_id=device_id,
    expected_version=expected_version,
    document=complete_new_profile,
    source=source,
    reason=reason,
)
```

`result.document` 表示已直接提交，`result.candidate` 表示模型推断正在等待审核；二者恰好
出现一个。基类内部仍会把 `expected_version` 传给 Repository 做最终 CAS，因此调用方读取
后发生的并发更新不会被整份覆盖。

## 12. 运维、测试与扩展检查清单

### 12.1 运行前检查

- 生产需要历史和跨进程并发保证时，使用 SQL 后端；多实例部署优先 PostgreSQL。
- 确保 Gateway 启动完成迁移，再开始访问保险服务；运行时会在持久化引擎准备后装配服务。
- 监控 `MemoryConflictError` 的频率、长时间 pending 的 candidate 数量和 revision 增长率。
- 域模型演进时，评估已有 `data_json` 是否仍可被新 Schema 解析；JSON 有效载荷没有数据库
  列级迁移并不代表不需要数据迁移策略。

### 12.2 现有测试覆盖

| 测试 | 已验证内容 |
| --- | --- |
| `backend/tests/test_subject_memory_repository.py` | SQLite SQL 后端的 owner 隔离、乐观版本冲突、revision、候选暂存与接受。 |
| `backend/tests/test_insurance_profile_service.py` | 显式事实提交、模型推断待确认、字段 evidence、派生结果拒绝、跨 owner 读取、不可变客户 ID。 |
| `backend/tests/test_insurance_coverage_workflow.py` | `None` 与空集合的领域语义，以及更新档案后恢复同一保障检视任务。 |

从 `backend/` 目录运行相关回归测试：

```bash
PYTHONPATH=. uv run pytest \
  tests/test_subject_memory_repository.py \
  tests/test_insurance_profile_service.py \
  tests/test_insurance_coverage_workflow.py -v
```

新增通用能力时，至少补充 SQL 和内存后端的同一行为测试；涉及并发候选终态、删除/恢复或
复杂 Patch 语义时，应编写明确的交错并发测试，而不是只依赖顺序调用。

## 13. 常见误解

| 误解 | 实际情况 |
| --- | --- |
| “这是 Agent 自动长期记忆。” | 不是。它不会从聊天中自动提取事实，也不会自动注入 Prompt。 |
| “Repository 已经保证模型推断一定需要确认。” | 默认策略会保证这一点；只有在构造 Repository 时明确选择 `ALLOW_DIRECT_MODEL_INFERENCE` 才会放宽，且领域服务仍必须完成鉴权和 Schema 校验。 |
| “revision 可以直接从头用 Patch 函数重放。” | 可以，但重放器必须把 `0 → 1` 视为从概念空对象的根替换，并验证后续版本边连续。 |
| “`expected_version` 只是提示信息。” | 不是。它是写入安全的必要前置条件，版本不匹配必须处理冲突。 |
| “内存后端和 SQL 后端有完全相同的事务能力。” | 不具有。内存后端只提供单事件循环内的锁保护，不能替代数据库事务。 |
| “`/` 可以替换整个 JSON 文档。” | 不可以；`/` 是空字符串键。空路径 `""` 才是受支持的根替换契约。 |

## 14. 维护时的原则

1. 保持核心领域与宿主框架的边界：`workflows`、`subject_memory` 和
   `insurance` 不得导入 DeerFlow、FastAPI 或其他宿主代码；这类依赖只允许出现在
   `integrations/` 中。
2. 每个新增写入路径都要检查 owner、版本、完整 Schema 和来源策略，不要直接操作 ORM 行。
3. 变更 ORM 表、列或索引时，必须随代码新增 Alembic revision，并更新对应测试。
4. 变更 Patch 语义、候选状态机或错误类型时，先定义兼容性策略；这些行为会直接影响审计
   重放、API 客户端和人工审核界面。
5. 同步更新本指南和 [`README.md`](README.md)，让简短入口与实际实现保持一致。
