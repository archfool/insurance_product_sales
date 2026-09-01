# Service SQL SQLite 时间 UTC 归一化工作进度与交接

## 1. 文档用途

本文记录垂直服务 SQL 持久化层的 SQLite 时间归一化修复。它既是本次工作的进度表，也是任务
中断后的交接说明。接手者不需要先读完整故障日志，只要按本文给出的背景、方案、步骤和检查
清单继续工作，就能明确知道为什么要改、应该改哪里、已经完成了什么，以及剩余工作是什么。

本文只描述本次修复。它不替代长期规范
[`TOOL_CALL_RELIABILITY_GUIDE.md`](../development-standards/TOOL_CALL_RELIABILITY_GUIDE.md)。

## 2. 当前状态摘要

| 项目 | 当前值 |
| --- | --- |
| 状态 | 已完成 |
| 开始时间 | 2026-09-01 01:03 CST |
| 完成时间 | 2026-09-01 01:10 CST |
| 代码范围 | `business/src/business_platform/services/persistence.py` |
| 文档范围 | 本文 |
| 数据库范围 | 不修改表结构，不写迁移，不改现有数据 |
| 测试约束 | 按用户要求，不新增或修改测试代码，不运行测试 |
| 外部框架约束 | 不修改 DeerFlow、LangChain、LangGraph |

## 3. 工作区保护说明

开始本任务时，工作区已经存在与保险方案推荐有关的未提交修改，包括
`business/src/business_platform/verticals/insurance/plan_recommendation/`、
`business/src/business_platform/verticals/insurance/plan_service.py`、若干保险方案工作进度文档，
以及 `backend/uv.lock`。这些改动属于其它工作，本任务不会修改、格式化、回退或覆盖它们。

本任务开始前，目标文件
`business/src/business_platform/services/persistence.py` 没有未提交差异，因此可以单独核对本次
修复的代码变化。

## 4. 问题背景

在 SQLite 配置下调用客户档案创建 Capability 时，ServiceAgent 已经生成合法的业务输入，
但 Runtime 在把新建的 `ServiceCapabilityRun` 从 `pending` 更新为 `running` 时失败。日志中的
第一层错误是：

```text
service capability run creation identity cannot change: created_at
```

异常收尾继续更新 `ServiceCapabilityAttempt` 和最终化 `ServiceRequestReceipt` 时，又分别出现：

```text
service capability attempt identity cannot change: created_at
service request receipt identity cannot change: created_at
```

最终用户看到的是 `service_state_commit`。这个对外错误是安全围栏给出的保守结果，不是最早的
根因。

### 4.1 根因

业务 Model 使用 `utc_now()` 生成带 UTC 时区的 `datetime`。同一个对象写入 SQL 时，同时保存：

1. JSON 快照中的时间，例如 `2026-08-31T16:36:46.696439Z`；
2. SQLite `DATETIME` 物化列中的时间，例如 `2026-08-31 16:36:46.696439`。

SQLAlchemy 的 `DateTime(timezone=True)` 在 SQLite 上不能保留 `tzinfo`。因此，SQLite 物化列回读
后得到不带时区的 `datetime`，而同一进程中刚创建的对象仍是带 UTC 时区的 `datetime`。二者
表示同一时刻，但 Python 直接比较时不相等。

`SqlServiceRepository` 在 Row→Model 恢复时，会用物化列覆盖 JSON 快照中的同名字段。随后
`validate_run_identity_unchanged()`、`validate_attempt_identity_unchanged()` 和
`validate_receipt_identity_unchanged()` 把 `created_at` 当作不可变身份直接比较，于是把单纯的
时区信息丢失误判成身份被修改。

### 4.2 为什么要在读取边界修复

本次不放宽不可变身份校验。`created_at` 本来就应该保持不变，删除或弱化校验会掩盖真正的
篡改，也会让内存仓储和 PostgreSQL 仓储的规则出现差异。

正确边界是 `SqlServiceRepository` 的 Row→Model 恢复过程：

- SQLite 返回无时区时间时，按当前数据库合同把它解释为 UTC；
- PostgreSQL 返回带时区时间时，把同一时刻规范成 UTC；
- 进入业务 Model 后，所有物化时间都重新满足“带时区”的运行时合同；
- 后续身份、租约、排序和序列化逻辑无需各自猜测数据库方言。

如果不在这里集中处理，每个调用方都要分别补时区，很容易再次漏掉 Run、Attempt、Receipt 或
Interaction 中的某一个字段。

### 4.3 本文术语说明

- **物化列**：为了按 owner、状态、时间或 revision 快速查询，从完整 JSON 快照中另外保存到
  普通数据库列的字段；
- **Row→Model 恢复**：把 SQLAlchemy 查询到的一行数据库记录重新组装成 Pydantic 业务对象；
- **CAS**：更新时同时核对 revision 或 token，只有数据库状态仍与读取时一致才允许写入，
  用来阻止并发请求互相覆盖；
- **`tzinfo`**：Python `datetime` 用来说明时区的信息；缺少它时，程序无法仅凭数值判断时间
  属于 UTC 还是服务器本地时区。

## 5. 详细实施方案

### 5.1 归一化函数

在 `business/src/business_platform/services/persistence.py` 中继续使用现有 `_as_utc()` 作为唯一
必填时间入口，并明确它的两种行为：

1. `value.tzinfo is None`：这是 SQLite 回读的常见结果。当前服务数据库统一按 UTC 写入，因此
   直接补上 `UTC`，不能按服务器本地时区换算；
2. `value` 已带时区：调用 `astimezone(UTC)`，保留同一时刻并统一成 UTC 表示。

另外增加一个只处理可空列的辅助函数。它在值为 `None` 时保持 `None`，否则委托 `_as_utc()`。
这样可以避免每个 Row→Model 映射重复写条件表达式，也能让接手者一眼看出哪些数据库列允许
为空。

### 5.2 需要归一化的 Row→Model 字段

本次只处理 `SqlServiceRepository` 从物化 SQL 列读回的时间，不重新遍历 JSON 快照。JSON 中的
ISO 时间已经由 Pydantic 正确解析为带时区值。

| 恢复入口 | 必填时间 | 可空时间 |
| --- | --- | --- |
| `_invocation()` | `created_at`、`updated_at` | `execution_lease_expires_at` |
| `_run()` | `created_at`、`updated_at` | 无 |
| `_interaction()` | `created_at` | `resolved_at` |
| `_decision()` | `created_at` | 无 |
| `_receipt()` | `lease_expires_at`、`created_at`、`updated_at` | 无 |
| `_attempt()` | `created_at`、`updated_at` | 无 |
| `get_focus()` | `updated_at` | 无 |

共 14 个物化时间字段。全部从同一个读取边界归一化，避免只修复当前堆栈中的三个
`created_at`，却留下租约或 Interaction 的同类隐患。

### 5.3 注释要求

代码中的中文说明需要让不熟悉 SQLAlchemy 的开发者理解以下事实：

- `DateTime(timezone=True)` 在 SQLite 上不会自动保留 `tzinfo`；
- 无时区值在这里代表 UTC，不代表服务器本地时间；
- `SqlServiceRepository` 同时负责物化查询列和完整 JSON 快照的恢复；
- 时间归一化必须先于 `ServiceRepository` 的身份和租约校验；
- 如果省略这个边界，合法状态更新会被误判为身份冲突，Receipt 也无法最终化。

注释中提到 `_as_utc()`、`SqlServiceRepository`、`ServiceRequestReceipt` 等代码实体时，保留原
英文名称。

### 5.4 断代升级说明

本次只保留一套当前行为，不增加配置开关、旧逻辑分支或双轨读取协议。SQLite 无时区时间按
UTC 恢复是当前存储合同的一部分，不是对旧数据库格式做兼容。

本次没有表结构变化，所以不创建 Alembic migration，也不转换或回填数据库数据。PostgreSQL
与 SQLite 都通过同一个当前 Row→Model 边界进入业务 Model。

## 6. 明确不做的事情

- 不修改 `ServiceRepository` 的不可变身份校验；
- 不修改 ServiceAgent、Capability、Tool Schema、Handler 或 Workflow；
- 不修改 Request Receipt 与 Invocation 的租约时长和续租协议；
- 不修改 DeerFlow、LangChain、LangGraph；
- 不修改 `backend/` 或 `frontend/`；
- 不新增或修改测试代码；
- 不运行测试；
- 不创建数据库迁移，不改表，不清理现有数据库残留记录；
- 不顺带治理 `workflows/persistence.py` 或 `subject_memory/repository.py`。如果以后要统一整个
  business 包的时间边界，应另开任务并分别评估其状态机和持久化合同。

## 7. 分步计划与实时进度

| 步骤 | 工作内容 | 状态 | 完成记录 |
| --- | --- | --- | --- |
| 1 | 完整阅读 Tool 调用可靠性指南，确认持久化、租约、执行边界要求 | 已完成 | 已完整阅读指南 2.10，共 1757 行；确认不改变 Tool 协议和租约语义 |
| 2 | 核对工作区、目标文件和全部 SQL 时间回读点，创建本文 | 已完成 | 已确认目标文件原本无未提交差异；列出 7 个入口、14 个字段和现有改动保护范围 |
| 3 | 修改 `_as_utc()`，增加可空时间辅助函数，并完善模块/类中文说明 | 已完成 | `_as_utc()` 现同时处理 SQLite 无时区值和其它后端的带时区值；已增加 `_optional_as_utc()`，并补充模块及 `SqlServiceRepository` 的职责、协作关系和缺失后果说明 |
| 4 | 修改 7 个 Row→Model 恢复入口，使 14 个物化时间统一进入 UTC | 已完成 | `_invocation()`、`_run()`、`_interaction()`、`_decision()`、`_receipt()`、`_attempt()` 和 `get_focus()` 已全部接入统一 helper；必填和可空字段按数据库合同分别处理 |
| 5 | 人工审查差异和改动范围；只做静态格式/差异检查，不运行测试 | 已完成 | 已逐项核对 14 个字段；`git diff --check`、Ruff lint、Ruff format check 均通过；确认没有运行测试 |
| 6 | 更新本文的实际改动、检查结果、剩余事项和交接说明 | 已完成 | 已完成限定路径状态核对；本文已记录最终文件、检查结果、未做事项和后续建议 |

## 8. 实际代码改动

实际生产代码只修改了
`business/src/business_platform/services/persistence.py`：

1. 扩充模块说明，解释 SQLite 丢失 `tzinfo` 后为什么会影响 Run、Attempt 和 Receipt；
2. 调整 `_as_utc()`：无时区值直接解释为 UTC，已有时区值统一转换为 UTC；
3. 新增 `_optional_as_utc()`：只负责可空物化列，不伪造缺失时间；
4. 扩充 `SqlServiceRepository` 说明，写明它怎样配合 JSON 快照、物化列和
   `ServiceRepository` 校验；
5. 在 `_invocation()`、`_run()`、`_interaction()`、`_decision()`、`_receipt()`、
   `_attempt()` 和 `get_focus()` 中归一化 14 个物化时间字段；
6. 保留全部不可变身份、CAS、租约、Receipt 最终化和业务状态逻辑，没有增加数据库方言分支。

除本文外，没有新增其它文件。没有修改测试、迁移、配置、外部框架或保险领域代码。

## 9. 完成标准

在用户明确禁止测试的前提下，本次任务以以下条件作为完成标准：

- 14 个物化时间字段全部通过统一 helper 恢复；
- 可空时间不会因归一化产生 `None` 访问异常；
- `created_at` 仍保留在所有不可变身份校验中；
- 不出现数据库方言分支、旧版本分支或兼容开关；
- 没有修改测试、迁移、配置和外部框架；
- 目标代码通过人工差异审查；
- 如果本地已有 Ruff，可做目标文件的静态 lint/format 检查，但不得运行 pytest 或任何测试；
- 本文更新到能明确说明最终代码状态和未做事项。

## 10. 静态检查结果

按用户要求，本次没有运行任何测试。已经执行的命令都属于限定目标文件的静态检查：

```text
git diff --check -- business/src/business_platform/services/persistence.py
backend/.venv/bin/ruff check --no-cache business/src/business_platform/services/persistence.py
backend/.venv/bin/ruff format --check --no-cache business/src/business_platform/services/persistence.py
```

结果：

- `git diff --check`：通过；
- Ruff lint：`All checks passed!`；
- Ruff format check：`1 file already formatted`；
- pytest、集成测试、服务调用和数据库写入验证：未执行。

## 11. 风险与检查重点

### 11.1 把本地时间误当 UTC

不能对 SQLite 无时区值调用依赖服务器本地时区的转换。当前数据库写入源统一使用
`utc_now()`，所以正确做法是直接补 `UTC`。

### 11.2 遗漏可空时间

`execution_lease_expires_at` 和 `resolved_at` 可以为 `None`。它们必须经过可空 helper，不能
直接传给只接受 `datetime` 的 `_as_utc()`。

### 11.3 只修复错误堆栈中的字段

如果只修改 Run、Attempt、Receipt 的 `created_at`，本次请求可能继续前进，但 Interaction、
Focus 或租约仍会带回无时区值。本方案一次覆盖当前服务 SQL 边界的全部物化时间。

### 11.4 不小心修改其它工作

最终必须使用限定路径的 `git diff`，只审查本文和
`business/src/business_platform/services/persistence.py`。不要对整个 business 包运行会自动
改写文件的格式化命令。

## 12. 中断后的接手方法

如果任务在步骤 3 或步骤 4 中断：

1. 先查看本文第 7 节，确认最后完成的步骤；
2. 运行只读命令 `git diff -- business/src/business_platform/services/persistence.py`；
3. 核对 `_as_utc()` 是否同时处理无时区和已有时区的值；
4. 核对是否存在处理 `None` 的可空 helper；
5. 按第 5.2 节逐项核对 14 个字段，不要只根据搜索结果猜完成度；
6. 完成一个步骤后立刻更新第 7 节和第 13 节；
7. 不运行测试，不修改测试文件；
8. 不处理第 3 节列出的其它未提交改动。

如果任务在步骤 5 或步骤 6 中断，代码应已完成。接手者只需核对限定路径 diff、静态检查结果、
本文最终状态和 `git status --short`，不要重新设计或扩大修复范围。

## 13. 工作记录

### 2026-09-01 01:03 CST

- 已完整阅读强制开发规范；
- 已确认根因和修复边界；
- 已确认目标代码文件原本没有未提交修改；
- 已创建本文；
- 已完成 `_as_utc()`、`_optional_as_utc()`、模块说明和 `SqlServiceRepository` 说明；
- 已完成 7 个恢复入口、14 个物化时间字段的 UTC 归一化；
- 已完成限定路径 diff 审查、Ruff lint、Ruff format check 和空白错误检查；
- 没有运行测试，也没有修改测试代码；
- 已完成限定路径 `git status` 和本文内容核对；
- 本任务范围内没有剩余代码工作。

## 14. 最终交接结论与后续事项

本次约定范围已经全部完成。当前代码将服务 SQL 物化列中的时间统一恢复为带 UTC 时区的
`datetime`，同时保留原有身份冻结、CAS、租约和 Receipt 最终化规则。

由于用户明确要求不修改测试、也不运行测试，本次没有做动态行为验证。以后如果项目允许补充
测试，应另开任务，为 SQLite 覆盖 Run 首次保存、Attempt 首次保存和 Receipt 最终化；不要在
没有授权时把该测试工作混入本次改动。

数据库中先前故障留下的 `pending` Run、`preparing` Attempt 和 `claimed` Receipt 没有在本次
任务中清理。它们属于运行数据恢复问题，不是代码时区归一化的一部分。后续如需处理，必须先
依据 Receipt、Attempt 和 Invocation 的真实状态制定单独方案，不能直接删除或自动重放写操作。
