# Workflow SQL Effect Ledger 上下文深拷贝故障修复：工作进度与交接

## 1. 文档用途

本文档记录教学指导任务在 DeerFlow Gateway 的 SQL 持久化模式下启动失败的问题、
修复设计、实施步骤、当前进度和后续交接信息。维护本文档的目的是保证修复工作即使
被中断，接手者也能根据已确认的根因和分步状态继续实施，而不需要重新排查完整调用链。

本文档只描述本次故障修复。它不负责修改既有工作流协议、不引入历史数据兼容逻辑，
也不改变 `TaskInstance` 的终态语义。

## 2. 修复目的

用户通过 `make start` 启动 DeerFlow，并在浏览器中输入“进入一个代码为 10086 的
教学指导任务”时，教程工作流在 `collect-topic` 步骤失败，错误为：

```text
TypeError: cannot pickle 'module' object
```

修复目标如下：

1. SQL 持久化模式下，`collect-topic` 等 Workflow Skill 能够正常获得
   `SkillExecutionContext` 并执行。
2. `WorkflowAgent` 准备 Handler 上下文时，继续深拷贝可变业务数据，避免 Handler
   修改任务快照、输入、依赖输出或 Agent 决策。
3. `effect_ledger` 作为数据库运行时能力句柄保留原引用，不参与 `deepcopy`。
4. 直接节点 `execute_step_directly()` 与 LLM 节点 `execute_step_with_llm()` 使用
   同一个上下文构造入口，避免两条执行路径再次出现复制语义漂移。
5. 不增加历史数据、旧对象形状或旧行为的兼容分支。

## 3. 已确认的根因

`WorkflowEngine` 为每次 Skill 执行创建 `SkillExecutionContext`，并把
`SkillEffectLedger` 放入 `effect_ledger` 字段。Gateway 使用 SQLite 或 PostgreSQL
时，底层实现是 `SqlExternalEffectLedger`，其中持有 SQLAlchemy
`async_sessionmaker`、`AsyncEngine` 和数据库 dialect。

`WorkflowAgent.execute_step_directly()` 与
`WorkflowAgent.execute_step_with_llm()` 原本都会调用：

```python
context.model_copy(deep=True)
```

Pydantic 的 `Field(exclude=True)` 只控制 `model_dump()` 等序列化投影，不会阻止
`model_copy(deep=True)` 对该字段执行 Python 深拷贝。深拷贝沿
`SkillEffectLedger -> SqlExternalEffectLedger -> async_sessionmaker -> AsyncEngine`
进入 SQLite dialect 后遇到 `aiosqlite` 与 `sqlite3` 模块对象。Python 的
`copy.deepcopy()` 对未知对象会使用 pickle reduction 协议，因此最终抛出
`TypeError: cannot pickle 'module' object`。

`backend/debug.py` 未复现该问题，是因为它以无 `session_factory` 的 embedded 模式
初始化业务扩展，使用的是 `InMemoryExternalEffectLedger`，不是 SQL ledger。
`InMemorySaver` 不是本次故障的直接原因。

## 4. 已冻结的修复设计

在 `WorkflowAgent` 内增加一个统一的私有上下文构造方法。该方法不再对整个
`SkillExecutionContext` 执行无差别深拷贝，而是按字段语义处理：

| 字段 | 处理方式 | 原因 |
| --- | --- | --- |
| `task` | 深拷贝 | 防止 Handler 修改任务快照 |
| `step` | 深拷贝 | 防止 Handler 修改版本化步骤定义快照 |
| `input_data` | 深拷贝 | 防止 Handler 修改本轮输入快照 |
| `dependency_outputs` | 深拷贝 | 防止 Handler 污染上游输出 |
| `prepared_input` | 深拷贝 | 防止 Handler 改写已校验参数 |
| `agent_decision` | 存在时深拷贝 | 防止 Handler 改写返回给 Engine 的受控决定 |
| `execution_id`、`idempotency_key` | 直接复用 | 字符串不可变 |
| `effect_ledger` | 保留原引用 | 数据库能力句柄不可复制，且必须连接原持久化台账 |

直接把整个 `SkillExecutionContext` 改为浅拷贝不在本次方案内，因为这会削弱业务数据
与 Agent 决策的隔离。为 `SqlExternalEffectLedger` 添加伪造的可 pickle 行为也不在
本次方案内，因为数据库连接资源不应被表示成可复制的普通数据。

## 5. 用户约束

1. 必须持续维护本文档，完成每一步后更新状态和已完成内容。
2. 不添加或修改测试代码。
3. 不运行测试。
4. 不实现代码前后版本兼容。
5. 新增和修改的代码需要详细中文注释；注释中的代码实体保持原英文名称。
6. 若出现已确认方案之外、会改变修复方向的设计选择，必须先向用户确认。

## 6. 分步计划与当前状态

### 步骤 1：确认根因并冻结修复边界

状态：**已完成**

已完成内容：

- 从 `logs/gateway.log` 确认异常发生于 `collect-topic` 的 `skill_execution` 阶段。
- 使用独立 SQLite `AsyncEngine` 最小复现了
  `SkillExecutionContext.model_copy(deep=True)` 的相同异常。
- 确认不可复制对象来自 `SqlExternalEffectLedger` 持有的 SQLAlchemy/DBAPI 模块引用。
- 确认 embedded debug 模式与 Gateway SQL 模式的 ledger 实现差异。
- 与用户确认采用“业务字段深拷贝、运行时 ledger 保留引用”的修复方案。

### 步骤 2：实现统一的 Handler 上下文构造方法

状态：**已完成**

已完成内容：

- 已在 `WorkflowAgent` 中增加统一的私有方法
  `_build_handler_context()`。
- 已显式深拷贝 `task`、`step`、`input_data`、`dependency_outputs`、
  `prepared_input` 和非空的 `agent_decision`。
- 已直接复用不可变的 `execution_id`、`idempotency_key`。
- 已让 `effect_ledger` 保留原运行时引用，不再进入 Pydantic/Python 的整体深拷贝。
- 已将 `execute_step_directly()` 与 `execute_step_with_llm()` 改为共同调用
  `_build_handler_context()`。
- 已在方法文档字符串和字段处理位置补充详细中文注释，说明业务快照隔离、
  SQLAlchemy module 报错原因和运行时 capability 的身份边界。

### 步骤 3：静态审查复制与隔离语义

状态：**已完成**

已完成内容：

- 已通过代码检索确认 `execute_step_directly()` 与
  `execute_step_with_llm()` 都只通过 `_build_handler_context()` 构造 Handler
  上下文，原有两处整体 `context.model_copy(deep=True)` 已移除。
- 已确认非空 `agent_decision` 使用 `model_copy(deep=True)` 创建 Handler 专用副本，
  Handler 无法借该字段改写 `WorkflowStepExecution` 返回的原始决定。
- 已确认全部可变业务字段继续深拷贝，`effect_ledger` 是唯一保留身份的运行时字段。
- 已补充 `SkillExecutionContext.effect_ledger` 字段注释，明确 `exclude=True` 与
  Pydantic 深拷贝是两个不同边界。
- 已执行限定文件的静态差异与空白检查，没有发现新增的尾随空白或超出仓库
  240 字符行宽的本次代码。
- 本次没有新增或修改测试代码，没有加入历史兼容分支。

根据用户要求，本步骤只做代码阅读和差异检查，不运行测试。

### 步骤 4：同步开发与用户文档

状态：**已完成**

已完成内容：

- 已在 `backend/AGENTS.md` 的 Independent Business Domain 说明中记录
  `_build_handler_context()` 的逐字段复制规则、`Field(exclude=True)` 的实际边界和
  REQUIRED/DISABLED 两条路径必须共用该方法的约束。
- 已在根 `README.md` 的“持久化工作流与主体记忆”章节增加 Handler 上下文隔离说明。
- 已在 `business/README.md` 的教学 Workflow 说明中记录 embedded 内存模式与
  Gateway SQL 模式共用的上下文语义。
- 文档修改均采用局部补丁，没有覆盖工作区中用户已有的其它内容。

### 步骤 5：完成交接记录

状态：**已完成**

已完成内容：

- 已检查最终修改范围和关键调用位置。
- 已执行限定文件的 `git diff --check` 静态检查，未发现空白错误。
- 已确认 `WorkflowAgent` 中不存在旧的
  `prepared_context = context.model_copy(..., deep=True)` 调用。
- 已确认本任务没有修改测试代码，也没有运行测试；这是用户明确约束，不是遗漏。
- 已记录旧任务终态与新任务验证要求。
- 本文档全部步骤已经更新为最终状态。

## 7. 最终修改清单

### 7.1 运行时代码

- `business/src/business_platform/workflows/agent.py`
  - 新增 `WorkflowAgent._build_handler_context()`。
  - REQUIRED 与 DISABLED 两条 Handler 执行路径共同使用该方法。
  - 业务快照保持深拷贝，`effect_ledger` 保留原引用。
- `business/src/business_platform/workflows/models.py`
  - 更新 `SkillExecutionContext.effect_ledger` 字段注释，明确序列化排除与深拷贝
    是不同边界。

### 7.2 文档

- `README.md`
  - 记录 Workflow Skill Handler 的业务快照与运行时 ledger 隔离语义。
- `backend/AGENTS.md`
  - 记录 `_build_handler_context()` 的开发约束和 SQLAlchemy/DBAPI 深拷贝风险。
- `business/README.md`
  - 记录 embedded 内存模式与 Gateway SQL 模式一致的 Handler 上下文规则。
- `business/docs/work-progress/WORKFLOW_SQL_EFFECT_LEDGER_CONTEXT_COPY_FIX_PROGRESS.md`
  - 本进度与交接文档。

### 7.3 明确未修改的内容

- 没有新增或修改任何测试文件。
- 没有增加旧数据、旧对象或旧行为兼容分支。
- 没有改变 `TaskInstance`、`WorkflowStep` 或 Repository 的持久化 schema。
- 没有修改既有失败任务的终态恢复规则。

## 8. 最终交接说明

本次要求范围内的代码和文档工作已经完成，没有剩余的必需实现步骤。

根据用户要求，本次没有运行单元测试、集成测试或端到端测试。最终只完成了代码检索、
逐字段语义审查、行宽检查和限定文件的差异/空白检查。后续如果用户解除“不做测试”的
限制，建议优先验证以下两个场景：

1. SQLite Gateway 中启动新的编码 10086 教学任务，缺少主题时应进入
   `WAITING_INPUT`，不再进入 `FAILED`。
2. SQL ledger 下执行一个 LLM `EXECUTE` Skill，确认 Handler 能使用
   `effect_ledger` 且 `agent_decision` 仍与 Handler 副本隔离。

已经持久化为 `FAILED` 的旧教学任务属于终态，本次修复不会自动修改或恢复该任务。
应用重新加载修改后的代码后，应创建新的编码 10086 教学任务进行验证。

工作区仍包含大量与本修复无关的既有改动。后续接手者必须保留这些改动，不得使用
`git reset`、`git checkout` 或其它覆盖式命令。若继续扩展本修复，应以
`WorkflowAgent._build_handler_context()` 作为唯一 Handler 上下文复制入口，不要重新
引入整体 `SkillExecutionContext.model_copy(deep=True)`，也不要把 SQL ledger 包装成
伪造的可 pickle 业务对象。
