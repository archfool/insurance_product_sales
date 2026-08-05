# 工作流模块优化进度

## 修改目的

提高 `business_platform.workflows` 在 SQL 持久化、工作流状态推进、任务编排与内部结构上的
确定性、可维护性和可扩展性；保留 `business_platform.workflows` 的公开 API 兼容性。

## 约束

- 不新增测试文件。
- 按阶段提交修改；每个阶段完成、验证并更新本文件后，等待用户确认再开始下一阶段。

## 阶段计划

1. **已完成：SQL 持久化正确性** — 修复焦点并发写入与默认 Session 配置兼容性。
2. **已完成：状态机与仓储不变量** — 修复无输入重试、波次状态、历史定义解析和父子关联校验。
3. **已完成：调度保护** — 抽取执行器边界，加入进程内限流、超时与遗留 RUNNING 收敛。
4. **已完成：内部职责拆分** — 将引擎拆成控制、Router、任务树编排、执行与存储协作模块，保留兼容门面。
5. **已完成：定向查询与分页** — 消除任务树/child 回写的 owner 全量读取，并提供稳定分页接口。

## 已完成的代码修改

### 阶段 1：SQL 持久化正确性

- `persistence.py`
  - `SqlTaskFocusRepository.set()` 改为 SQLite/PostgreSQL 的原子 upsert；并发首次设置同一
    `(owner_id, scope_id)` 不再因“先查询、后插入”产生唯一约束错误。
  - `SqlTaskRepository.create()` 成功提交后直接返回输入任务的深拷贝，不再访问可能因
    `expire_on_commit=True` 而过期的 ORM 行。
  - `SqlTaskFocusRepository.set()` 同样返回焦点的深拷贝，消除对宿主 Session 配置的隐式依赖。
- `TECHNICAL_GUIDE.md`
  - 补充 SQL 焦点的原子写入语义，以及 SQL Repository 不依赖
    `async_sessionmaker(expire_on_commit=False)` 的契约。
- `WORK_PROGRESS.md`
  - 创建本进度文件，并记录本阶段的完成情况。

### 阶段 1 验证

- `ruff check` 和 `ruff format --check` 通过。
- 使用默认 `async_sessionmaker` 的临时 SQLite 运行验证：任务创建不再触发
  `MissingGreenlet`；两个并发焦点写入均成功，最终可正常读取焦点。
- 未新增任何测试文件。

### 阶段 2：状态机与仓储不变量

- `engine.py`
  - 移除“无答案时重试 `WAITING_INPUT`”的隐式行为；只有输入 patch 或精确交互回答将
    步骤恢复为 `PENDING` 后才会再次调度。
  - 将 `SKIPPED` 视为已满足的上游依赖，统一步骤汇总和依赖判定的语义。
  - 波次预算耗尽且仍有可执行步骤时写入 `READY`，不再错误写为 `BLOCKED`。
  - 在第一次 RUNNING CAS 前解析任务的精确定义版本；历史定义缺失会保持原快照并报告错误。
- `repository.py` / `persistence.py`
  - 集中校验 `attach_children()` 的父步骤引用、child ID、根任务和深度；内存与 SQL 实现共享
    同一不变量，拒绝孤立或错误挂接的 child。
- `TECHNICAL_GUIDE.md` / `QUERY_PROCESSING_GUIDE.md`
  - 同步新的等待输入、`SKIPPED`、波次预算、历史定义和 child 挂接语义。

### 阶段 2 验证

- 既有的 10 个工作流/保险相关测试通过。
- `ruff check` 和 `ruff format --check` 通过。
- 使用临时内存验证确认：普通 `advance()` 不会重跑等待输入的 Handler；波次上限返回
  `READY`；`SKIPPED` 可解锁下游；缺失历史定义不改写任务状态；错误 child 挂接被拒绝。
- 未新增任何测试文件。

### 阶段 3：调度保护

- `execution.py`（新增）
  - 新增公开的 `ExecutionPolicy`、`WorkflowStepExecutor` 协议、默认
    `AgentStepExecutor` 及可区分的 `SkillExecutionTimeoutError`；默认执行器会在
    当前 Workflow 的局部 Tool scope 内完成 LLM 预处理、参数校验和 Handler 调用。
  - 默认策略限制同一 `WorkflowEngine` 内最多 8 个实际运行的 Handler；每项获得执行
    槽位后，按其 `SkillDefinition.timeout_seconds` 运行。
  - 默认将同步 Handler 卸载到线程池，避免阻塞事件循环；超时后不会自动重试。由于 Python
    不能强制终止已运行线程，带副作用的 Handler 仍需要自身 I/O 超时与幂等设计。
- `engine.py` / `registry.py` / `catalog.py`
  - `WorkflowEngine` 改为通过可注入执行器调用 Skill，原有构造调用保持兼容；
    `WorkflowCatalog.create_engine()` 同样支持注入策略或执行器。
  - 同波 Skill 仍一起提交，但实际并发受共享执行槽位限制；超时会写入步骤和任务失败。
  - 每次 `advance()` 会检查持久化的 `RUNNING` 步骤：超过该 Skill 声明时限或无法恢复其
    精确 Skill 定义时，收敛为失败且不重放 Handler，避免崩溃后永久卡住或重复外部副作用。
- `__init__.py` / `README.md` / `TECHNICAL_GUIDE.md` / `QUERY_PROCESSING_GUIDE.md`
  - 导出新执行 API，并同步执行边界、限流、超时和未解决的分布式恢复限制。

### 阶段 3 验证

- 既有 `backend/tests/test_workflow_runtime.py` 的 4 项测试通过。
- 使用临时内存验证确认：`max_concurrency=1` 时三个同波 Skill 串行执行；超时 Skill
  持久化为 `FAILED`；遗留且超时的 `RUNNING` 步骤会在下次 `advance()` 收敛为 `FAILED`。
- 使用 `backend/.venv` 的 Ruff 对 workflows 目录执行 `check` 和 `format --check`，均通过。
- 未新增任何测试文件。

### 阶段 4：内部职责拆分

- `errors.py`（新增）
  - 将 `WorkflowStateError` 移为跨协作者共享的异常，同时保持
    `business_platform.workflows.engine.WorkflowStateError` 和包级导入兼容。
- `control.py`（新增）
  - 抽出输入合并、依赖输出、交互记录生命周期、精确回答归约、就绪步骤判定和任务汇总状态。
  - `WorkflowEngine` 的同名内部入口保留为委托，避免既有内部调用或诊断代码中断。
- `routing.py` / `orchestration.py`（新增）
  - `RouterCoordinator` 管理 Rule、LLM 建议、用户选择与目标 Skill 投影。
  - `TaskTreeOrchestrator` 管理受管子任务的构造、树读取、状态回写和失败级联；它只依赖
    `TaskRepository`、`DefinitionRegistry` 和状态控制器，不反向依赖 Engine。
- `engine.py`
  - 保留公开 API、CAS 保存边界和跨父子任务的推进队列；改为组合控制、Router、任务树、执行器
    与 Repository 协作者，不再内嵌这些实现。
- `README.md` / `TECHNICAL_GUIDE.md` / `QUERY_PROCESSING_GUIDE.md`
  - 同步新的内部依赖方向和阅读入口。

### 阶段 4 验证

- 既有 4 个工作流/保险相关测试文件共 13 项通过。
- 使用临时内存验证确认：子流程创建、child 完成后的父步骤回写，以及任务树查询保持正确。
- 使用 `backend/.venv` 的 Ruff 对 workflows 目录执行 `check` 和 `format --check`，均通过。
- 未新增任何测试文件。

### 阶段 5：定向查询与分页

- `repository.py` / `persistence.py`
  - 扩展 `TaskRepository`：新增 `get_many()`、`list_tree()` 与 `list_page()`，并由内存和 SQL
    后端实现相同的 owner 隔离、排序和游标语义。
  - SQL 的 `list_tree()` 使用已有 `(owner_id, root_task_id)` 索引；child 状态回写改为一次
    `get_many()`，不再为少数 child 读取同一 owner 的全部任务快照。
  - `list_page()` 使用 `(updated_at, id)` seek cursor，而不是深页 OFFSET；新增公开的
    `TaskListCursor` 与 `TaskListPage` 契约。
- `engine.py` / `orchestration.py`
  - `get_task_tree()`、暂停、取消和失败传播只读取目标 root 的任务树；子任务状态回写只读取
    当前父步骤引用的 child。
  - 新增 `WorkflowEngine.list_page()`，保留原 `list()` 的完整列表兼容入口。
- `__init__.py` / `README.md` / `TECHNICAL_GUIDE.md`
  - 导出分页契约，并更新定向读取和 SQL 索引说明。

### 阶段 5 验证

- 使用临时内存与 SQLite 验证确认：`get_many()` 不泄露其它 owner；`list_tree()` 只返回目标
  root；Engine 从 child 查询任务树仍以 root 开头；连续分页恰好覆盖完整有序列表。
- 未新增任何测试文件。

## 尚未修改的代码

- 跨进程执行租约、心跳、队列 worker、幂等键、自动补偿与人工对账流程。
