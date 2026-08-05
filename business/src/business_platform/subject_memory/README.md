# 版本化主体记忆

DeerFlow 自带的长期记忆描述的是使用 Agent 的用户。业务应用还需要保存另一个业务主体的权威记忆，例如一个保险代理人会管理多个客户家庭。本模块以 `(owner_id, subject_id, memory_type)` 作为组合身份保存这类文档。

## 可插拔记忆模块

`SubjectMemoryRepository` 保存任意多个 `memory_type`，`SubjectMemoryModule` 则为其中一种
类型补充稳定名称、LLM 说明、Pydantic Schema 和领域读取方法。应用启动时把零个、一个或
任意多个模块交给 `SubjectMemoryCatalog`；目录生成后不允许运行时增删，从而保证同一个
服务生命周期内的 LLM 可见资料集合稳定。

`SubjectMemoryCatalog.snapshot_all()` 会为每个模块生成
`SubjectMemoryModuleSnapshot`。模块已关联但指定主体没有数据时，快照仍会出现，并使用
`available=false` 明确表达资料缺失。移除模块只改变下一次服务启动的能力装配，不删除
Repository 中已存在的文档、revision 或 candidate。

具体模块负责 create、update 和候选审核等领域写入语义；Catalog 不提供可以写入任意 JSON
的通用接口。这样新增保单、沟通摘要等模块时可以复用同一 Repository，同时仍保留各自的
Schema、来源策略和权限边界。

## 为什么不复用 `agents/memory`

通用长期记忆更新器采用尽力而为的 LLM 提取方式。业务事实则需要 Schema 校验、来源记录、乐观并发控制和审计历史。因此，主体记忆 Repository 不负责从文本中提取事实：应用必须先校验领域模型，再提交明确的 JSON Pointer Patch。

## 数据表

- `business_subject_memories`：保存当前 JSON 快照和单调递增版本号。
- `business_subject_memory_revisions`：保存已提交 Patch 的追加式历史，可按版本游标分页读取。
- `business_subject_memory_candidates`：保存等待人工确认的推断变更，可按 `(created_at, id)` 游标分页并筛选待审核项。

用户明确陈述和权威服务返回的数据可以由应用提交。Repository 的默认 `MemoryWritePolicy.REQUIRE_MODEL_REVIEW` 会拒绝模型推断的直接写入，要求其通过 `propose_candidate()`；只有在装配 Repository 时显式选择例外策略，才允许绕过审核。接受候选项时，会执行与普通更新相同的乐观锁检查并写入修订历史。接受和拒绝都会用 `status = pending` 的条件更新争夺候选项终态，因此并发审核至多一个操作成功；接受路径中的文档、修订和候选状态会在同一事务内提交。派生分析结果通常应保存在任务输出中，不应反写为客户事实。

## 隔离与并发

所有查询都包含 `owner_id`。即使知道文档或候选项 ID，调用方也无法读取或接受其他所有者的数据。`expected_version` 实现比较并交换；多个任务并发更新，或并发接受/拒绝同一候选时，落败的一方会收到 `MemoryConflictError`，而不会静默覆盖较新的客户数据或产生矛盾的候选终态。

历史读取一律使用受限页面：revision 以最后一条 `to_version` 续页；candidate 以最后一条
`(created_at, id)` 续页，并可使用 `pending_only=true` 只读取待审核项。Repository 不会自动
删除 revision 或候选记录；归档/清理必须由符合业务保留和审计规则的运维流程显式执行。

Patch 使用 RFC 6901 JSON Pointer 路径，例如 `/financial/annual_income`。Repository 支持字典键和严格的非负十进制列表索引，并拒绝穿越不存在的父节点、空 Patch、无效转义和重叠路径；空字符串路径 `""` 明确表示将根替换为新的 JSON 对象。文档、Patch、路径深度和审计理由均有公共大小上限，领域服务仍必须在提交前重新校验完整文档。

深入的架构、数据模型、事务/并发语义、Patch 边界、保险接入和扩展方式，见 [技术指南](TECHNICAL_GUIDE.md)。
