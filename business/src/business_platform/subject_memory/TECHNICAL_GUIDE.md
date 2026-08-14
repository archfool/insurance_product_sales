# 主体记忆与统一草稿技术指南

## 1. 这套模块解决什么问题

`business_platform.subject_memory` 保存“围绕某个业务主体长期存在的结构化文档”，例如客户
档案。它不是聊天 history，也不是 Workflow 步骤输出。

模块同时解决两类数据：

- 正式文档：已经获得明确授权、可供其它任务读取的权威版本；
- Draft：尚未提交、可跨多轮对话继续修改的完整工作副本。

如果没有 Draft，创建档案时的草稿只能寄存在 Prompt 或 `ServiceInteraction.context_data`
中；用户要求修改后，系统很难继续编辑同一份正文。旧 `SubjectMemoryCandidate` 只保存一次
Patch，也不能表达“创建一份尚未入库的新文档”。当前代码已按断代方案删除 Candidate，统一
使用 `SubjectMemoryDraft`。

## 2. 分层和职责

| 层级 | 负责 | 不负责 |
| --- | --- | --- |
| 领域 Pydantic Model | 文档字段、枚举、身份和业务约束 | SQL、Draft 状态、对话路由 |
| `SubjectMemoryModule` | 类型化读取和任务快照 | 写入和草稿 |
| `MutableSubjectMemoryModule` | 正式文档 CRUD、类型化 Draft 操作 | 理解用户自然语言 |
| `SubjectMemoryRepository` | owner 隔离、CAS、事务、revision、逻辑删除 | 具体业务字段含义 |
| 垂直服务 Capability | 把用户意图转成完整领域文档 | 直接操作 ORM |
| `ServiceInteraction` | 保存对某个精确 Draft revision 的确认结论 | 充当草稿正文的唯一存储 |

正式文档的逻辑 scope 是：

```text
owner_id + subject_id + memory_type
```

活动草稿的逻辑 scope 还要增加工作区：

```text
owner_id + subject_id + memory_type + draft_scope_id
```

客户档案服务把 `ServiceInvocation.id` 作为 `draft_scope_id`。因此同一个客户可以在两个独立
办理实例中拥有两份草稿，但不会互相修改；提交 UPDATE Draft 时仍由正式版本 CAS 阻止覆盖。

## 3. 正式文档模型

`SubjectMemoryDocument` 保存当前物化快照：

- `owner_id / subject_id / memory_type`：完整租户与业务作用域；
- `version`：正式文档乐观锁版本；
- `data`：完整 JSON 文档，由领域 Module 恢复为具体 Pydantic Model；
- `status`：`ACTIVE` 或 `DELETED`；
- `created_at / updated_at`：正式文档时间；
- `deleted_at / deletion_reason`：只在逻辑删除后存在。

`SubjectMemoryRevision` 是追加式正式审计：

- CREATE：`from_version=0`、`to_version=1`；
- UPDATE：正式版本加 1；
- DELETE：保留最后正文，只改变状态并记录删除 revision。

公开的 `create_document()`、`update_document()` 和 `delete_document()` 都要求完整领域文档或
明确正式版本。`MODEL_INFERENCE` 不能直接写正式文档，必须进入 Draft。

## 4. SubjectMemoryDraft

### 4.1 操作类型

`SubjectMemoryDraftOperation` 有两种：

- `CREATE`：准备创建一份新的正式文档，`base_document_version=None`；
- `UPDATE`：从已有正式文档建立，必须固定 `base_document_version`。

提交时不能再猜操作类型：CREATE 必须确认正式 scope 仍不存在；UPDATE 必须确认正式文档
仍是草稿建立时的版本。

### 4.2 生命周期

`SubjectMemoryDraftStatus`：

```text
ACTIVE ──commit──> COMMITTED
   ├────discard──> DISCARDED
   └──supersede──> SUPERSEDED
```

只有 `ACTIVE` 可以继续修订、提交或放弃。终态 Draft 保留审计，但活动查询永远排除它们。
提交后如果继续把 `COMMITTED` 当当前草稿，下一次修改就会在旧工作副本上发生，这是必须避免
的状态错误。

### 4.3 当前快照和历史

`SubjectMemoryDraft` 保存当前版本：

- Draft 身份和完整 scope；
- `operation / status / revision`；
- `base_document_version`；
- 完整 `data`；
- 来源、原因、thread/task 追踪字段；
- 创建、更新、解决时间；
- 提交成功后的正式文档版本。

`SubjectMemoryDraftRevision` 为每个 revision 追加一份完整正文快照。公共 Draft API 使用整文档
替换，因此历史也保存完整正文，不保存对外可编辑的字段 Patch。

完整 revision 的好处是：Confirmation、审计和故障回放可以直接读取某一版，不必把 Patch
应用到一份可能已经变化的基线。

## 5. MutableSubjectMemoryModule API

### 5.1 创建 CREATE Draft

```python
await module.create_document_draft(
    owner_id=owner_id,
    subject_id=subject_id,
    draft_scope_id=invocation_id,
    document=complete_document,
    source=MemoryUpdateSource.MODEL_INFERENCE,
)
```

领域 `_prepare_create_document()` 和身份校验会在 Draft 落盘前执行。此操作不创建正式文档。

### 5.2 从正式文档建立 UPDATE Draft

```python
await module.create_update_draft_from_document(...)
```

它读取当前正式文档，复制完整正文，并绑定正式 `version`。普通 read 不会自动产生 Draft；只有
用户明确进入修改流程时才调用。

### 5.3 读取活动 Draft

```python
await module.read_active_document_draft(
    owner_id=owner_id,
    subject_id=subject_id,
    draft_scope_id=invocation_id,
)
```

查询必须带精确工作区，不能只按客户 ID 取“最近一份”。

### 5.4 整文档修订

```python
await module.replace_document_draft(
    draft_id,
    expected_revision=current.revision,
    document=complete_new_document,
    ...,
)
```

通用层执行领域 Model、身份、系统维护字段钩子和 revision CAS。修订成功后 revision 加 1，旧
revision 保持不变。

### 5.5 提交

```python
await module.commit_document_draft(
    draft_id,
    expected_revision=approved_revision,
    ...,
)
```

Repository 在同一 SQL 事务或同一内存锁中完成：

1. 读取完整 owner/subject/type scope 下的活动 Draft；
2. 核对 `expected_revision`；
3. 重新运行领域完整文档 validator；
4. CREATE 检查正式文档不存在，或 UPDATE 检查 `base_document_version`；
5. 创建/更新正式快照；
6. 追加正式 `SubjectMemoryRevision`；
7. 把 Draft 标为 `COMMITTED` 并记录正式版本。

任何一步失败都不能留下“正式文档已变，Draft 却仍是 ACTIVE”的半完成状态。

### 5.6 放弃

`discard_document_draft()` 只把精确 revision 的活动 Draft 改为 `DISCARDED`，不改变正式文档
和正式版本。

## 6. Draft 与 Confirmation

Draft 必须先持久化，Confirmation 才能绑定稳定身份。服务层使用
`ServiceCapabilityFollowUpConfirmation`：

```text
prepare Capability 执行成功
  ↓
Draft 已持久化
  ↓
Handler 返回 follow_up_confirmation
  ↓
Runtime 校验 deferred Capability 和完整输入
  ↓
创建 context_data 绑定 draft_id + expected_revision 的 Confirmation
```

Prompt 可以完整展示文档，但 Prompt 不是事实来源。提交时只能读取 Draft，并核对：

```text
capability_id
capability_version
invocation_id
arguments = {customer_id, draft_id, expected_revision}
```

用户接受后，`ServiceAgent` 把已批准 Interaction ID 作为一次性内部凭据交给参数完全匹配的
`commit-draft`。模型不能填写或修改该 ID，Runtime 仍会核对持久化状态并消费一次。

用户要求修改时，旧 Confirmation 记录 `approved=false`；随后修改 Draft，形成新 revision 和
新 Confirmation。对用户而言仍是连续编辑同一草稿，内部却不会让旧批准误投到新正文。

## 7. SQL 表

| 表 | 用途 |
| --- | --- |
| `business_subject_memories` | 当前正式文档快照 |
| `business_subject_memory_revisions` | 正式版本追加式审计 |
| `business_subject_memory_drafts` | Draft 当前物化快照 |
| `business_subject_memory_draft_revisions` | 每一版 Draft 的完整正文 |

关键约束：

- 正式文档 `(owner_id, subject_id, memory_type)` 唯一；
- Draft revision `(draft_id, revision)` 唯一；
- 部分唯一索引保证同一 Draft scope 最多一个 `status='active'`；
- Draft 与 DraftRevision 的 owner、subject、memory type 都重复保存，查询必须使用完整 scope。

本项目按断代方案维护数据库：`0001_business_schema.py` 直接创建当前表，
`0004_subject_memory_hardening.py` 创建 Draft 分页索引。旧 Candidate 表不迁移，旧业务数据库
必须清空后重建。

## 8. SQL 与内存实现的一致语义

| 能力 | SQL | 内存 |
| --- | --- | --- |
| 正式并发 | 条件 UPDATE / 唯一约束 | `asyncio.Lock` |
| Draft revision | 条件 UPDATE `revision=expected` | 同一锁内比较 |
| Draft 提交 | 单一 AsyncSession 事务 | 同一锁内修改全部结构 |
| 返回对象 | ORM 转 Pydantic 后深拷贝 | `model_copy(deep=True)` |

内存后端只保证单进程、单事件循环语义，不提供跨进程持久化或分布式锁。

## 9. 错误处理

| 异常 | 常见含义 | 正确处理 |
| --- | --- | --- |
| `MemoryConflictError` | 正式版本、Draft revision 或活动 scope 已变化 | 重新读取，向用户展示最新状态；不要盲目重放 |
| `KeyError` | 精确 scope 下没有可操作的活动 Draft/正式文档 | 作为资源不可用处理，不猜其它 owner 或 scope |
| `InvalidMemoryPayload` | ID、JSON、大小、分页参数不合法 | 修正调用方输入 |
| `InvalidMemoryPatch` | Repository 内部正式文档 Patch 不合法 | 修复实现；公共 Draft API 不接收 Patch |
| `ValueError` | 领域 Model、身份、来源或状态规则失败 | 按明确错误修正领域数据 |

Repository 不区分“其它 owner 存在”和“完全不存在”，避免跨租户信息泄露。

## 10. 逻辑删除不是物理清除

`delete_document()` 会：

- 增加正式版本；
- 标记 `DELETED`；
- 普通读取和新任务快照不再返回；
- 保留最后正文、正式 revision、历史任务和 Draft 审计。

如果业务需要隐私数据物理清除，必须单独设计跨表、跨日志和跨任务的清除流程，不能把逻辑
删除当成完整清除。

## 11. 新增可写记忆模块的检查清单

1. 定义封闭的 Pydantic 完整文档 Model，嵌套对象也禁止意外额外字段；
2. 继承 `MutableSubjectMemoryModule`，声明稳定 `memory_type` 和说明；
3. 用 `_validate_document_identity()` 绑定正文身份与 `subject_id`；
4. 系统维护字段通过 `_prepare_create_document()` / `_prepare_update_document()` 生成；
5. 垂直服务只让模型提交完整业务正文，不暴露 Draft ID、owner、来源等受控字段；
6. 用真实办理实例作为 `draft_scope_id`，不要全局按 subject 共享草稿；
7. prepare Capability 返回强类型 Draft 输出和 Follow-up Confirmation；
8. commit Capability 必须 `requires_confirmation=True`，并只提交精确 revision；
9. 用户修改时生成新 revision 和新 Confirmation；
10. 不增加 Candidate 别名、旧表读取或旧 API 转换器。

## 12. 当前客户档案流程

```text
create
  └─ 保存 CREATE Draft revision 1
       └─ Follow-up Confirmation

update
  ├─ 当前 ServiceInvocation 有 ACTIVE Draft → 直接修订它
  └─ 没有 ACTIVE Draft → 从正式档案建立 UPDATE Draft，再修订
       └─ Follow-up Confirmation

accept
  └─ resolve Confirmation(approved=true)
       └─ commit-draft(draft_id, expected_revision)

revise
  └─ resolve 旧 Confirmation(approved=false)
       └─ update 完整正文
            └─ 新 revision + 新 Confirmation

discard
  └─ resolve Confirmation(approved=false)
       └─ discard-draft
```

这一流程保证：创建尚未入库时的字段修改不会错误读取正式数据库；提交后的草稿不会继续充当
活动工作副本；并行办理不会因为“最近草稿”查询而串客户或串实例。
