# SubjectMemoryDraft 统一草稿机制：方案、进度与交接

## 1. 文档用途

本文记录把客户档案当前两套“未提交文档”统一为主体记忆通用草稿的完整方案和实施进度。
它既是设计说明，也是中断后的交接入口。新开发者应当能够只阅读本文，理解为什么要改、最终
数据模型是什么、每一层负责什么、已经完成什么、下一步从哪里继续。

本次修改来自真实对话故障：客户档案创建草稿尚未入库时，用户要求修改家庭年收入。系统先
拒绝旧 Confirmation，又读取正式数据库；因为正式档案不存在，`ServiceAgent` 错误地使用
`service_finish` 结束，没有基于原草稿生成修改后的新版本。

## 2. 用户确认的核心原则

1. 如果当前办理实例存在尚未提交的有效草稿，修改只针对该草稿，不读取正式文档覆盖它；
2. 如果不存在有效草稿，用户明确要求修改时才读取正式文档，并把正式文档复制成更新草稿；
3. 草稿是业务生命周期上的临时数据，但必须持久化，避免进程重启或跨轮对话后丢失；
4. 提交后的草稿继续保留审计，但状态不再是 `ACTIVE`，以后不能被当作当前草稿；
5. 具体业务模块定义文档字段和领域校验，主体记忆通用层负责草稿操作；
6. 原 `SubjectMemoryCandidate` 按断代方案重构为通用 `SubjectMemoryDraft`；
7. 创建草稿和修改正式文档产生的候选草稿统一使用同一个 Draft 生命周期；
8. Confirmation 只确认一个确定的 `draft_id + draft_revision`，不能把同一个确认的正文原地
   改成另一版；
9. 不保留旧 Candidate API、旧数据库表或旧运行任务兼容，不做数据迁移。

## 3. 当前代码为什么会出问题

### 3.1 创建草稿依附于 ServiceInteraction

当前创建档案的完整正文只存在于：

```text
Pending ServiceInteraction
└─ context_data.arguments.profile
```

它没有独立草稿 ID、草稿 revision 和草稿状态。用户要求修订时，代码只能把原 Confirmation
回答为 `approved=false`，随后完整正文便不再是一个可通过公共 API 继续修改的对象。

### 3.2 更新草稿使用另一套 SubjectMemoryCandidate

正式档案存在时，`update_document(source=MODEL_INFERENCE)` 会生成
`SubjectMemoryCandidate`。旧 Candidate：

- 只支持基于已存在正式文档的 UPDATE；
- 保存 Repository Patch，不保存完整类型化文档；
- 创建后不可继续修订；
- 只有 `PENDING → ACCEPTED/REJECTED`；
- 不支持创建文档草稿；
- 没有草稿 revision；
- 语义是“一次模型建议”，不是“用户可多轮编辑的工作副本”。

因此不能只给旧 Candidate 增加几个方法继续沿用。那会让类名、字段和行为互相矛盾。本次直接
重构并重命名为 `SubjectMemoryDraft`。

## 4. 最终分层

| 层级 | 负责什么 | 不负责什么 |
| --- | --- | --- |
| 领域文档 Model | 字段、枚举、成员引用、金额单位和领域约束 | 不负责 SQL、草稿状态和并发提交 |
| `MutableSubjectMemoryModule` | 类型化草稿创建、读取、整文档修订、提交、放弃 | 不解释用户自然语言，不做字段级 Patch API |
| `SubjectMemoryRepository` | 原子持久化、Draft revision、正式文档 CAS 和审计 | 不认识客户档案、保单等具体字段 |
| 垂直服务 Capability | 把用户意图转换成完整领域文档，选择创建/修订/提交/放弃 | 不直接操作 ORM，不自行改变 Draft 状态 |
| `ServiceInteraction` | 保存用户对某个 Draft revision 的确认结论 | 不再作为草稿正文的唯一存储 |
| 正式 `SubjectMemoryDocument` | 保存已提交的权威文档版本 | 不保存未确认修改 |

客户档案不会新建一张专属 `CustomerProfileDraft` 表。它使用通用：

```text
TypedSubjectMemoryDraft[CustomerProfileFacts]
```

领域层可以定义便于 Tool 输出的 `CustomerProfileDraftView`，但它只是强类型投影，不拥有另一套
生命周期或存储。

## 5. SubjectMemoryDraft 数据模型

### 5.1 枚举

```text
SubjectMemoryDraftOperation
├─ CREATE
└─ UPDATE

SubjectMemoryDraftStatus
├─ ACTIVE
├─ COMMITTED
├─ DISCARDED
└─ SUPERSEDED
```

`SUPERSEDED` 表示整份旧 Draft 被另一份新 Draft 取代。对同一 Draft 的普通多轮修改不创建新
Draft，而是增加 `revision` 并保存 `SubjectMemoryDraftRevision`。

### 5.2 当前草稿快照

```text
SubjectMemoryDraft
├─ id
├─ owner_id
├─ subject_id
├─ memory_type
├─ draft_scope_id
├─ operation
├─ status
├─ revision
├─ base_document_version
├─ data
├─ source
├─ reason
├─ thread_id
├─ task_id
├─ created_at
├─ updated_at
├─ resolved_at
└─ committed_document_version
```

字段说明：

- `draft_scope_id` 是通用草稿工作区身份。客户档案服务传入真实
  `ServiceInvocation.id`，通用记忆层不依赖 Service 模块；
- `operation=CREATE` 时 `base_document_version=None`；
- `operation=UPDATE` 时必须绑定建立草稿时的正式文档版本；
- `data` 保存完整 JSON 文档，不向调用方公开字段级 ADD/REPLACE/REMOVE；
- `revision` 从 1 开始，每次整文档修订加一；
- `COMMITTED` 必须记录 `committed_document_version`；
- `DISCARDED/SUPERSEDED` 不修改正式文档。

### 5.3 草稿 revision

`SubjectMemoryDraftRevision` 追加式保存每一版完整草稿：

```text
draft_id + revision + data + source + reason + created_at
```

保存完整快照而不是 Patch，理由是公共草稿 API 明确采用整文档提交；这样审核、回放和
Confirmation 展示不需要再把 Patch 应用到一个可能已经变化的基线。

### 5.4 唯一活动草稿

同一：

```text
owner_id + subject_id + memory_type + draft_scope_id
```

最多存在一个 `ACTIVE` Draft。不能只按 `customer_id` 取“最近草稿”，否则并行办理同一客户的
两个 ServiceInvocation 会互相修改。不同 scope 可以各自持有 Draft；提交 UPDATE 时仍由
`base_document_version` 的 CAS 阻止覆盖。

## 6. 通用草稿 API

`MutableSubjectMemoryModule` 提供类型化 API，Repository 提供 schema-neutral 原子实现。

### 6.1 创建新文档草稿

```text
create_document_draft(document, draft_scope_id, operation=CREATE)
```

要求正式活动文档尚不存在，并完整验证文档身份和领域 Model。只写 Draft，不写正式文档。

### 6.2 从正式文档建立更新草稿

```text
create_update_draft_from_document(subject_id, draft_scope_id)
```

读取正式文档，复制完整正文，记录 `base_document_version`，建立 `operation=UPDATE` 的 Draft。
普通只读操作不会自动创建草稿；只有明确进入修改流程时才调用。

### 6.3 读取有效草稿

```text
read_active_document_draft(subject_id, draft_scope_id)
```

只返回精确 scope 下的 `ACTIVE` Draft。历史 `COMMITTED/DISCARDED/SUPERSEDED` 不参与当前
修改。

### 6.4 整文档修订

```text
replace_document_draft(draft_id, expected_revision, document)
```

领域层根据用户原话生成一份完整新文档；通用层执行完整 Pydantic 校验、主体校验、revision
CAS，并追加 DraftRevision。公共 API 不接收字段级 Patch。

### 6.5 提交草稿

```text
commit_document_draft(draft_id, expected_revision)
```

- CREATE：确认正式活动文档仍不存在，原子创建正式 version 1、正式 revision，并把 Draft
  标记为 `COMMITTED`；
- UPDATE：确认正式文档版本仍等于 `base_document_version`，原子写入下一正式版本、追加正式
  revision，并把 Draft 标记为 `COMMITTED`；
- 提交时再次运行领域校验；
- Draft、正式快照和正式 revision 必须在同一事务/同一内存锁中完成。

### 6.6 放弃草稿

```text
discard_document_draft(draft_id, expected_revision)
```

把 `ACTIVE` 变为 `DISCARDED`，不修改正式文档。

## 7. Draft 与 Confirmation 的配合

### 7.1 Confirmation 不再保存完整正文作为唯一事实来源

Interaction 的可信 `context_data` 保存：

```text
capability_id / capability_version / invocation_id / arguments
arguments = {draft_id, expected_revision}
```

Prompt 仍完整展示该 revision 的草稿正文，方便用户审核；真正提交时必须重新读取 Draft，并
核对 `draft_id + expected_revision`。Prompt 是展示，Draft 是业务事实来源。

### 7.2 草稿准备后创建 Follow-up Interaction

旧架构只支持 Handler 执行前 Confirmation，但 Draft 必须先持久化，Confirmation 才能绑定
稳定 revision。因此给 `ServiceCapabilityExecutionResult` 增加受控的
`follow_up_interaction`：

1. Draft 准备 Capability 先执行并持久化 Draft；
2. Handler 返回类型化 Draft 输出和 Confirmation 请求；
3. Runtime 验证输出和 Interaction 请求；
4. Runtime 创建绑定“提交 Draft Capability + draft_id + revision”的 Pending Confirmation；
5. 本轮以 `ServiceInteractionRequiredResponse` 结束。

普通 Handler 仍不能任意返回没有持久化身份的 WAITING。这里只允许“Capability 已完成，但
要求用户对其明确结果做下一步确认”的类型化 Follow-up。

### 7.3 接受

用户 `ACCEPT` 后：

1. `service_resolve_interaction` 保存 `approved=true`；
2. `ServiceAgent` 将本轮已批准 Confirmation ID 作为受控内部目标绑定到下一次 Commit Tool
   Call，模型不能填写或篡改该 ID；
3. Runtime 按 Confirmation 的完整 context 精确核对 Commit 参数；
4. `_consume_confirmation()` 把批准与唯一 Capability Run 绑定；
5. Commit Handler 调用 `commit_document_draft()`；
6. Draft 变为 `COMMITTED`，正式文档创建或更新。

这也补齐现有“一律清除 Continuation 后，批准可能无法交给下一 Capability 消费”的边界：
入站 Continuation 仍只消费一次，但已解决且批准的 Confirmation 由 ServiceAgent 内部保存为
一次性的受控确认 ID，只能交给随后参数完全匹配的 `requires_confirmation` Capability。

### 7.4 修订

当前 Service Confirmation 回答只有 `approved: bool`。本次不把业务字段修改塞入通用 Response；
`ServiceAgent` 根据用户原话区分：

- “接受” → `approved=true`，随后 Commit；
- “改成80万” → 对旧 revision 提交 `approved=false`，随后调用 Draft revise Capability；
- “不要了/放弃” → `approved=false`，随后调用 discard Capability。

修订后 Draft `revision + 1`，Runtime 创建一个绑定新 revision 的新 Confirmation。对用户而言是
继续同一草稿审核；内部旧 Confirmation 已有不可变结论，新确认绑定新版本，审计不会串。

## 8. 客户档案 ServiceAgent 的最终 Capability

| Capability | 作用 |
| --- | --- |
| `create` | 首次生成 CREATE Draft；不直接创建正式档案；返回新 Confirmation |
| `read` | 读取正式文档；普通读取不创建 Draft |
| `update` | 有 ACTIVE Draft 时整文档修订该 Draft；没有时基于正式文档建立 UPDATE Draft；返回新 Confirmation |
| `commit_draft` | 只在精确批准最新 Draft revision 后提交正式文档 |
| `discard_draft` | 放弃 ACTIVE Draft，不修改正式文档 |
| `delete` | 正式文档逻辑删除，继续使用独立高风险 Confirmation |

删除旧的 `accept_candidate`、`reject_candidate` Capability 和相关 Tool Model，不保留别名。

### 8.1 本次故障的正确路径

```text
用户：把90万改成80万
  ↓
ServiceAgent 发现 Pending Confirmation 指向 CREATE Draft revision=1
  ↓
旧 Confirmation 记录 approved=false
  ↓
不读取正式数据库
  ↓
update 基于 ACTIVE Draft 完整正文，只修改 annual_income=800000
  ↓
Draft revision=2
  ↓
新 Confirmation 绑定 draft_id + revision=2
  ↓
向用户展示80万元的新草稿
```

## 9. 数据库断代方案

本次不新增兼容 migration，直接修改当前迁移链所描述的新数据库结构：

- 删除 `business_subject_memory_candidates`；
- 新增 `business_subject_memory_drafts`；
- 新增 `business_subject_memory_draft_revisions`；
- 把原 0004 Candidate 分页索引修改为 Draft 历史/活动查询索引；
- ORM Row 与 Pydantic Model 同步改名；
- 旧数据库必须清空并按当前 migration chain 重建；
- 不读取旧 Candidate，不迁移旧草稿，不恢复旧运行中的任务。

## 10. 明确不做的事

- 不修改 DeerFlow、LangChain、LangGraph；
- 不添加、修改或运行测试；
- 不实现旧 Candidate API、表名、字段和状态兼容；
- 不实现数据库数据迁移；
- 不提供通用字段级 Patch Tool；
- 不把所有只读自动变成 Draft；
- 不允许按客户 ID 全局抢占另一 ServiceInvocation 的活动 Draft；
- 不允许旧 Confirmation 提交新 revision。

## 11. 实施步骤和进度

| 步骤 | 内容 | 状态 | 完成记录 |
| --- | --- | --- | --- |
| 1 | 冻结方案并创建本文 | 已完成 | 2026-08-13：记录模型、状态机、API、Interaction 和断代数据库方案 |
| 2 | 重构通用 Pydantic Model、Repository 契约、SQL/InMemory 实现和 DDL | 已完成 | 2026-08-13：Candidate 断代替换为 Draft，增加完整 DraftRevision；SQL/InMemory 均实现 CREATE/UPDATE 提交原子边界；0001/0004 改为新表和索引 |
| 3 | 重构 `MutableSubjectMemoryModule` 的类型化 Draft API | 已完成 | 2026-08-13：增加类型化创建、从正式文档加载、精确 scope 读取、整文档修订、提交、放弃和 revision 查询；直接更新不再分流 Candidate |
| 4 | 扩展 Service Capability 的 Follow-up Interaction 和批准传递 | 已完成 | 2026-08-13：增加 `ServiceCapabilityFollowUpConfirmation`；Runtime 校验 deferred Capability/输入/主体后创建 Interaction；ServiceAgent 在同一 Run 内一次性绑定已批准 ID |
| 5 | 重构客户档案 Capability、Prompt、输出和 Handler | 已完成 | 2026-08-13：服务升级 V8；create/update/commit-draft/discard-draft 使用统一 Draft；旧 Candidate Capability 与 HTTP 路径删除 |
| 6 | 更新主体记忆技术文档、架构文档和开发规范 | 已完成 | 2026-08-13：重写 `subject_memory/TECHNICAL_GUIDE.md`，同步 `subject_memory/README.md`，更新保险 README、根 `AGENTS.md`，开发规范增加 5.26 和 1.9 变更记录 |
| 7 | 执行非测试型静态检查并完成交接 | 已完成 | 2026-08-13：执行目标文件 Ruff format/check、`git diff --check` 和模块 import；按用户要求未运行、未添加、未修改测试 |

## 12. 中断后的接手顺序

1. 先查看第 11 节，未标记完成的步骤都不能假设已落盘；
2. 通用 Model 从 `subject_memory/models.py` 开始；
3. Repository 需要同时修改抽象接口、SQL 实现、内存实现和 ORM Row；
4. DDL 同时核对 `0001_business_schema.py` 与原 0004 索引 revision；
5. Module API 修改 `subject_memory/modules.py`，保持领域钩子和完整文档校验；
6. Service Follow-up 修改 `services/models.py`、`execution.py`、`orchestration.py`、`agent.py`；
7. 客户档案最后修改，避免领域代码先引用尚未存在的通用 API；
8. 每完成一步立即更新本文，不等待全部完成后再补写；
9. 不修改测试，不运行测试，不改外部框架。

## 13. 当前交接结论

本次断代改造已完成，业务代码不再引用旧 `SubjectMemoryCandidate`。通用 Draft 底座、Service
Follow-up Confirmation、客户档案 V8、DDL 和开发文档已经同步。目标文件 Ruff 检查、diff
空白检查及真实模块 import 均通过；按用户要求没有执行测试。

## 14. 实际修改清单

### 14.1 主体记忆通用层

- `subject_memory/models.py`
  - 删除 `CandidateStatus` / `SubjectMemoryCandidate`；
  - 增加 `SubjectMemoryDraftOperation`、`SubjectMemoryDraftStatus`、
    `SubjectMemoryDraft`、`SubjectMemoryDraftRevision`。
- `subject_memory/repository.py`
  - 抽象接口、SQL 后端和内存后端统一增加 Draft create/read/list/replace/commit/discard；
  - CREATE commit 检查正式文档不存在；UPDATE commit 使用 `base_document_version`；
  - 正式快照、正式 revision 和 Draft 终态在同一事务或同一锁完成。
- `subject_memory/modules.py`
  - 增加 `TypedSubjectMemoryDraft`；
  - 增加创建、加载、活动读取、整文档修订、提交、放弃和 revision 查询；
  - `update_document()` 只表示正式直接更新，不再根据来源返回两种形态。
- `subject_memory/README.md` 与 `subject_memory/TECHNICAL_GUIDE.md`
  - 入口说明和完整技术指南均改为 Draft 生命周期，不再把已删除的 Candidate 表或 API 写成
    当前能力。

### 14.2 数据库断代

- `0001_business_schema.py` 删除 Candidate 表定义，创建 Draft 和 DraftRevision；
- `0004_subject_memory_hardening.py` 改为 Draft 历史/活动分页索引；
- ORM 注册改为 `SubjectMemoryDraftRow` / `SubjectMemoryDraftRevisionRow`；
- 旧数据库不能原地升级，必须清空并重建。

### 14.3 服务通用层

- `ServiceCapabilityExecutionResult.follow_up_confirmation` 只允许 COMPLETED 且当前实例未完成；
- Runtime 只接受指向当前注册表中、声明 `requires_confirmation=True` 的 deferred Capability；
- deferred 输入再次通过其唯一 `input_model`，主体必须与当前 `ServiceInvocation` 一致；
- Interaction context 使用与执行前 Confirmation 完全相同的规范化结构；
- 已批准 Interaction ID 只保存在当前 `ServiceAgent.run()` 的内部列表中，只有 Capability
  ID、版本和完整参数完全一致时才注入 `ServiceCapabilityToolCall`；模型不能填写它。

### 14.4 客户档案 V8

- create：保存 CREATE Draft；若极少数中断后同 scope 已有 Draft，相同正文复用、不同正文
  增加 revision；然后创建 commit-draft Follow-up Confirmation；
- update：先读取当前 `ServiceInvocation.id` 下的活动 Draft；存在就直接修改，不存在才从正式
  文档建立 UPDATE Draft；
- commit-draft：消费精确批准并提交 Draft；
- discard-draft：明确放弃 Draft，不改正式文档；
- delete：保留独立执行前 Confirmation；
- read：仍只读取正式档案，不因普通查询自动建立 Draft；
- 用户修改旧草稿时，旧 Confirmation 先记录 `approved=false`，新 revision 产生新确认；
- commit/discard 后实例完成，后续修改会创建新的 ServiceInvocation 和新 Draft scope。

### 14.5 删除的旧入口

- `accept-candidate` / `reject-candidate` Service Capability；
- Candidate list/accept/reject HTTP API；
- `CustomerProfileUpdateResult` 的“record 或 candidate”二选一返回；
- `SubjectMemoryCandidate` 公开导出和 ORM Row；
- 任何旧字段别名、旧表读取和数据迁移。

## 15. 静态检查记录

本次只执行了用户允许的非测试检查：

```text
ruff format（目标改动 Python 文件）
ruff check（目标改动 Python 文件） → All checks passed
git diff --check → 通过
使用 backend/.venv 和真实 PYTHONPATH import：
  business_platform.subject_memory
  business_platform.services
  business_platform.verticals.insurance.customer_profile_service
  business_platform.integrations.deerflow.router
→ 通过；只有依赖包自身的 LangChainPendingDeprecationWarning
```

没有运行任何测试文件，也没有新增或修改测试代码。

## 16. 后续接手者注意事项

1. 本功能代码已完成，不要恢复 Candidate 兼容层；
2. 启动服务前必须按断代方案清空并重建业务数据库，否则旧表结构与当前 ORM 不一致；
3. 如果后续安排真实对话验证，重点观察 create → revise → accept 和正式档案 update → revise →
   accept 两条路径；该验证不属于本次工作，本文没有声称测试通过；
4. 若 Interaction 创建在 Draft 落盘后失败，create Handler 已支持同 scope Draft 的复用/修订，
   不应另建第二份活动草稿；
5. 新增其它记忆模块时直接复用 `MutableSubjectMemoryModule` Draft API，并在领域层只定义完整
   文档 Model、身份和系统字段钩子。
