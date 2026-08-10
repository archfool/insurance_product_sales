# 版本化主体记忆

DeerFlow 自带的长期记忆描述的是使用 Agent 的用户。业务应用还需要保存另一个业务主体的权威记忆，例如一个保险代理人会管理多个客户家庭。本模块以 `(owner_id, subject_id, memory_type)` 作为组合身份保存这类文档。

## 可插拔记忆模块

`SubjectMemoryRepository` 保存任意多个 `memory_type`，`SubjectMemoryModule` 则为其中一种
类型补充稳定名称、LLM 说明、Pydantic Schema 和类型化读取。需要写入的模块继承
`MutableSubjectMemoryModule`，即可获得创建、读取、整文档更新、逻辑删除和 Candidate 审核
的公共能力；只读模块继续使用 `SubjectMemoryModule`，不会因为加入目录自动获得写入口。
应用启动时把零个、一个或任意多个模块交给 `SubjectMemoryCatalog`；目录生成后不允许运行时
增删，从而保证同一个服务生命周期内的 LLM 可见资料集合稳定。

`SubjectMemoryCatalog.snapshot_all()` 会为每个模块生成
`SubjectMemoryModuleSnapshot`。模块已关联但指定主体没有数据时，快照仍会出现，并使用
`available=false` 明确表达资料缺失。移除模块只改变下一次服务启动的能力装配，不删除
Repository 中已存在的文档、revision 或 candidate。

领域服务不需要自己调用 `snapshot_all()` 再拼业务输入。把目录一次性传给
`WorkflowTaskService(memory_catalog=...)` 后，公共 `TaskMemoryCoordinator` 会在根任务
绑定 `subject_id` 时自动创建 `TaskMemoryContext`，并随完整 `TaskInstance` 保存到任务
Repository。新增模块只需要修改服务启动时的模块列表，不需要增加任务表字段或修改每个
start/advance 方法。

任务记忆默认冻结，普通 `advance` 不重新读取正式文档。正式记忆经过领域审核并提交成功
后，纯只读根任务若正处于 `WAITING_INPUT`，可以显式调用
`WorkflowTaskService.refresh_memory_context()` 从 DAG 开头重算；复杂任务应启动新任务。
旧任务 revision 仍保留刷新前快照。是否把快照发给 AI 是另一项权限：只有设置
`WorkflowAgentDefinition.include_memory_context=True` 的工作流才会在自己的模型请求中
携带它，Python Handler 则从 `SkillExecutionContext.memory_context` 读取受控副本。

`MutableSubjectMemoryModule` 的公共接口只接收完整 Pydantic 文档，不公开字段级
`ADD`、`REPLACE`、`REMOVE`。具体模块通过身份、更新和删除钩子保留自己的来源策略与
权限边界；Catalog 仍不提供写入入口。这样新增记忆模块时无需复制 Repository 编排，也不会
让模型获得“修改任意 JSON 字段”的通用工具。

## 为什么不复用 `agents/memory`

通用长期记忆更新器采用尽力而为的 LLM 提取方式。业务事实则需要 Schema 校验、来源记录、
乐观并发控制和审计历史。因此，主体记忆不会从文本中自动提取事实：调用方先形成完整领域
模型，再交给可写模块创建或更新。Repository 内部仍使用受限 JSON Pointer Patch 完成原子
持久化，但它不是面向模块调用方的字段级 CRUD 协议。

## 数据表

- `business_subject_memories`：保存当前 JSON 快照、活动/删除状态、删除元数据和单调递增版本号。
- `business_subject_memory_revisions`：保存 CREATE、UPDATE、DELETE 的追加式历史，可按版本游标分页读取。
- `business_subject_memory_candidates`：保存等待人工确认的推断变更，可按 `(created_at, id)` 游标分页并筛选待审核项。

用户明确陈述和权威服务返回的数据可以由应用提交。Repository 的默认 `MemoryWritePolicy.REQUIRE_MODEL_REVIEW` 会拒绝模型推断的直接写入，要求其通过 `propose_candidate()`；只有在装配 Repository 时显式选择例外策略，才允许绕过审核。接受候选项时，会执行与普通更新相同的乐观锁检查并写入修订历史。接受和拒绝都会用 `status = pending` 的条件更新争夺候选项终态，因此并发审核至多一个操作成功；接受路径中的文档、修订和候选状态会在同一事务内提交。派生分析结果通常应保存在任务输出中，不应反写为客户事实。

`delete_document()` 是带 `expected_version` 的逻辑删除。成功后版本加一，普通读取、任务快照、
更新和 Candidate 接受都不再看见该文档；最后完整数据、revision 和 candidate 历史仍保留。
同一 scope 不允许用 `create_document()` 静默恢复。逻辑删除不是隐私数据物理清除，也不会
追溯删除已经冻结在旧 `TaskInstance.memory_context`、步骤输出或任务事件中的副本。

## 隔离与并发

所有查询都包含 `owner_id`。即使知道文档或候选项 ID，调用方也无法读取或接受其他所有者的数据。`expected_version` 实现比较并交换；多个任务并发更新，或并发接受/拒绝同一候选时，落败的一方会收到 `MemoryConflictError`，而不会静默覆盖较新的客户数据或产生矛盾的候选终态。

历史读取一律使用受限页面：revision 以最后一条 `to_version` 续页；candidate 以最后一条
`(created_at, id)` 续页，并可使用 `pending_only=true` 只读取待审核项。Repository 不会自动
删除 revision 或候选记录；归档/清理必须由符合业务保留和审计规则的运维流程显式执行。

Patch 使用 RFC 6901 JSON Pointer 路径，例如 `/financial/annual_income`。Repository 支持字典键和严格的非负十进制列表索引，并拒绝穿越不存在的父节点、空 Patch、无效转义和重叠路径；空字符串路径 `""` 明确表示将根替换为新的 JSON 对象。文档、Patch、路径深度和审计理由均有公共大小上限，领域服务仍必须在提交前重新校验完整文档。

深入的架构、数据模型、事务/并发语义、Patch 边界、保险接入和扩展方式，见 [技术指南](TECHNICAL_GUIDE.md)。
