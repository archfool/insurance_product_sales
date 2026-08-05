# WorkflowEngine 方法学习指南

本文档面向第一次接手 `business_platform.workflows` 的开发者，帮助读者建立
`WorkflowEngine` 的正确心智模型，并逐步理解它的公开方法、内部协作者和推进流程。

本文以当前源码为准。它不会替代：

- [`README.md`](README.md)：工作流运行时的功能概览和接入示例；
- [`TECHNICAL_GUIDE.md`](TECHNICAL_GUIDE.md)：状态机、持久化、并发和安全边界；
- [`QUERY_PROCESSING_GUIDE.md`](QUERY_PROCESSING_GUIDE.md)：一条聊天 Query 如何进入业务工作流。

## 1. 先区分五个层级

理解 `WorkflowEngine` 前，先区分下面五个概念：

```text
用户对话
  → 当前聚焦的根 TaskInstance
      → advance() 推进相关任务树
          → _advance_one() 推进一个 TaskInstance
              → 一个 wave 执行一组就绪 WorkflowStep
                  → Handler 执行一个具体 Skill
```

### 1.1 用户消息

用户消息是某一轮对话的输入，不等于工作流任务，也不会自动原样传给
`WorkflowEngine`。

Lead Agent、HTTP API 或领域服务会先判断这条消息对应什么操作：

```text
每次用户输入
    ↓
Lead Agent / 宿主判断消息意图
    ├─ 普通聊天：不调用 WorkflowEngine
    ├─ 开始新任务：start()，随后通常调用 advance()
    ├─ 回答待处理交互：respond_to_interaction()
    │                    └─ 内部调用 advance()
    └─ 查询任务状态：get() / list_page()，不一定推进任务
```

因此，不能简单理解为“每一条用户文本都无条件调用一次 `advance()`”。只有消息被解析为
开始任务、回答交互或继续任务等工作流操作时，宿主才会调用相应方法。

### 1.2 TaskDefinition

`TaskDefinition` 是一张不可变、带版本的工作流模板。它定义：

- `workflow_namespace`、工作流名称和版本，三者共同组成定义定位键；
- 使用哪个 `WorkflowAgentDefinition`；
- 有哪些 `WorkflowStep`；
- Step 之间的 `depends_on` DAG；
- 工作流输入 Pydantic `input_model`；它同时生成 handoff JSON Schema，并在根任务、
  交互补丁和 child 创建路径执行运行时校验。

它类似“流程设计图”，不是某一次实际运行。

### 1.3 TaskInstance

`TaskInstance` 是一张 `TaskDefinition` 被实际启动后产生的一次独立运行记录。
根任务启动时还必须选择 `task_domain`，所有受管 child 都继承该值；Repository 的读取
和生命周期操作始终使用 `owner_id + task_domain` 作为强制隔离边界。
它的 `id`（本文也称 `task_id`）是这次运行的唯一标识。因此，在运行时实例层面：

```text
一个 TaskInstance
    ↔ 一个唯一的 task_id
```

`task_id` 不要与 `task_name` 或 `definition_version` 混淆。后两者标识“使用哪张工作流
模板”，可以被许多运行实例共同使用；`task_id` 标识“这张模板的某一次具体运行”。

例如两个用户都启动文章工作流：

```text
TaskInstance A
  id = article-task-001
  topic = 可持续城市交通

TaskInstance B
  id = article-task-002
  topic = 人工智能教育
```

两者使用同一张 `TaskDefinition`，但拥有各自独立的：

- `input_data` 和 `output_data`；
- Step 执行状态和输出；
- `TaskStatus`；
- `agent_messages`；
- interaction、错误和 revision；
- 父子任务谱系。

### 1.4 WorkflowStep 与 wave

`WorkflowStep` 是某个 `TaskInstance` 所采用 DAG 中的静态节点。一个 Step 可以是：

- `SKILL`：调用受控 Skill Handler；
- `ROUTER`：在静态候选白名单中选择目标；
- `SUBWORKFLOW`：创建并等待独立 child `TaskInstance`。

wave 是一次 `_advance_one()` 中当前同时就绪的一组 Step。相互独立的 Step 可以在同一
wave 并行执行；后续 wave 再执行依赖它们的节点。

例如文章任务中的研究阶段：

```text
wave 1：collect-topic
wave 2：research-audience + research-angle
wave 3：measure-analysis-text-length
wave 4：confirm-writing-brief
```

`research-audience` 和 `research-angle` 没有彼此依赖，因此可在同一个 wave 中并行执行。

### 1.5 父子任务树

`SUBWORKFLOW` 不会在当前任务中创建一个普通函数调用，而会创建新的 child
`TaskInstance`：

```text
写文章根任务 A
├─ 编辑审阅子任务 C
└─ 文章归档子任务 D
```

用户通常只聚焦根任务 A，但 C、D 仍是独立、可持久化的任务实例。它们拥有各自的定义、
Agent、消息历史、Step DAG 和状态。

这里必须区分“subworkflow 定义”和“一次具体的 subworkflow 调用”：

```text
一个 subworkflow 定义
    → 可以被不同父任务或不同父 Step 多次调用
    → 可以产生多个 child TaskInstance

一次成功实体化的 subworkflow 调用
    ↔ 一个 child TaskInstance
    ↔ 一个唯一的 task_id
```

所以，subworkflow 定义与 `TaskInstance` 是一对多关系；但在当前实现中，某个父
`TaskInstance` 的某个 Step 每成功创建一次受管 subworkflow child，这条具体调用边就与
一个 child `TaskInstance` 及其 `task_id` 一一对应。child 通过
`parent_task_id + parent_step_id` 记录自己来自哪次父级调用。

这项一一对应关系有三个边界：

- 根 `TaskInstance` 由 `start()` 创建，不对应任何父级 subworkflow 调用；
- subworkflow Step 如果仍在等待补充输入，还没有创建 child，因此此时只有调用准备，
  没有对应的 child `TaskInstance` 和 `task_id`；
- 如果 handoff、Schema 校验或 child 创建在实体化前失败，同样没有形成这组对应关系。

Router 选择一个 subworkflow candidate 后创建 child，也属于这里所说的一次
subworkflow 调用，并遵守相同关系。

## 2. 两个维度：Step DAG 与任务树

这是理解 `advance()` 和 `_advance_one()` 的关键。

### 2.1 单个 TaskInstance 内部是 Step DAG

```text
TaskInstance A

collect-topic
      ↓
research-audience ─┐
                   ├→ measure → confirm → draft
research-angle ────┘
```

这个维度回答：“同一个任务内部，下一个可以执行哪些 Step？”

### 2.2 多个 TaskInstance 之间是父子任务树

```text
TaskInstance A
    │
    ├─ TaskInstance C
    │
    └─ TaskInstance D
```

这个维度回答：“父任务创建了哪些子任务？子任务结束后，应回写哪个父步骤？”

`_advance_one()` 主要处理第一个维度；`advance()` 在调用 `_advance_one()` 的基础上协调
第二个维度。

## 3. `_advance_one()`：推进一个 TaskInstance

源码位置：[`WorkflowEngine._advance_one()`](engine.py)。

`_advance_one(task_id, ...)` 的处理单位是一个具体 `TaskInstance`，不是一个
`WorkflowStep`。它可能在一次调用中连续执行多个 wave，每个 wave 又可能包含多个并行
Step。

它主要负责：

1. 按 `task_id + owner_id` 加载一个任务快照；
2. 处理终态或暂停状态；
3. 按任务保存的精确版本解析 `TaskDefinition` 和 `WorkflowAgent`；
4. 回收过期的 RUNNING Step 和 execution lease；
5. 精确消费交互回答；
6. 对账当前任务的直属 child 状态；
7. 查找当前 DAG 中已经就绪的 Step；
8. 处理 Router 建议、Rule 和选择；
9. 为 Skill Step 建立 execution token、lease 和 `SkillExecutionContext`；
10. 为 Subworkflow Step 创建 child `TaskInstance`；
11. 按 wave 并行执行就绪 Skill；
12. 提交输出、交互屏障、错误和任务汇总状态；
13. 返回当前任务快照以及本次新建的 child ID。

返回值是内部 `_AdvanceOutcome`，其中至少包含：

- `task`：这个 TaskInstance 推进后的权威快照；
- `created_child_ids`：本次推进中新建、需要由外层继续处理的 child ID。

### 3.1 `_advance_one()` 何时停止

它会持续推进当前 TaskInstance，直到出现稳定边界：

- `WAITING_INPUT`：等待用户补充业务输入；
- `WAITING_CONFIRMATION`：等待用户批准或拒绝；
- `WAITING_SELECTION`：等待用户选择 Router 候选；
- `WAITING_CHILD`：等待 child TaskInstance；
- `COMPLETED`、`FAILED` 或 `CANCELLED`；
- 达到 `max_waves`；
- 发现仍有其它执行者持有有效 lease。

因此：

```text
一次 _advance_one()
≠ 执行一个 WorkflowStep

一次 _advance_one()
= 在预算内把一个 TaskInstance 的 DAG 推到下一个稳定边界
```

## 4. `advance()`：推进相关的受管任务树

源码位置：[`WorkflowEngine.advance()`](engine.py)。

`advance(task_id, ...)` 是调用方使用的公开 API。它在本次调用内维护一个任务 ID 队列，
并反复调用 `_advance_one()`。队列本身只存在于本次 `advance()` 调用的内存中，队列里的
ID 指向 Repository 中持久化的 `TaskInstance`：

```python
pending = deque([task_id])
```

每次 `_advance_one()` 返回后，`advance()` 会：

- 把新创建的 child ID 加入队列；
- 处理一个拥有受管父级的 child 后，把它的 parent ID 加回队列以同步 child 状态；
- 保证传入的用户交互回答只向最初目标任务投递一次；
- 在 `max_task_transitions` 限制内持续传播父子任务结果；
- 最终返回调用方最初指定任务的最新快照。

它不会扫描或推进同一对话中的全部任务，也不会改变当前任务焦点。队列只包含与本次目标
任务的父子调用链相关、确实需要继续推进或回写的 TaskInstance。

### 4.1 何时会再次调用 `_advance_one()`

通过参数校验后，`pending` 初始化时必定包含调用方传入的目标 `task_id`，所以一次正常
进入推进循环的 `advance()` 至少会调用一次 `_advance_one()`。即使目标任务已经是终态，
这一次调用仍会加载并直接返回它的快照。只有 `max_waves < 1`、
`max_task_transitions < 1` 等情况在进入循环前校验失败时，调用次数才是零。

实际判断标准不是“是否创建了新的 `TaskInstance`”，而是：

> `pending` 队列中是否还有一个等待处理的 `task_id`。

`advance()` 每从 `pending` 取出一个 `task_id`，就调用一次
`_advance_one(task_id, ...)`：

```text
pending.popleft()
    → 得到一个 task_id
    → _advance_one(task_id)
    → 本次 task transition 计数加一
```

任务 ID 有三个主要入队来源：

1. 调用 `advance(task_id)` 时指定的目标任务 ID；
2. `_advance_one()` 成功创建并返回的新 child ID；
3. 某个受管 child 被处理后，为同步 child 状态而重新入队的 parent ID。

第三项意味着队列处理的是“这一次需要推进的任务 ID”，而不是“此前从未处理过的新任务
ID”。一个 ID 出队时会暂时从去重集合移除，所以同一个 parent ID 可以在 child 被处理后
再次入队，并在同一次 `advance()` 中再次调用 `_advance_one(parent_id)`。

因此：

```text
一次 _advance_one() 调用
    = pending 中一个 task_id 的一次出队处理

一个 TaskInstance
    = 一个唯一的 task_id

但同一个 task_id
    → 可以在一次 advance() 中多次出队
    → 可以触发多次 _advance_one()
```

“进入新的 `TaskInstance`”确实通常会产生一次新的 `_advance_one()` 调用：新 child
拥有新 `task_id`，外层会将它加入 `pending`。但这只是充分条件之一，不是必要条件，也
不是完整判断标准：

```text
产生新的 child TaskInstance
    → 通常会产生一次新的 _advance_one(child_id)

产生一次新的 _advance_one()
    ↛ 一定产生了新的 TaskInstance
```

初始目标任务本来就已经存在；parent 为接收 child 结果重新入队时也仍然是原来的
`TaskInstance`。另外，如果循环已经达到 `max_task_transitions`，新 child 即使已经创建
并入队，本次 `advance()` 也会先停止并抛出 `WorkflowStateError`，调用方需要在后续推进
中继续处理。

常见场景如下：

| 场景 | 本次 `advance()` 中典型的 `_advance_one()` 调用序列 | 是否创建新实例 |
| --- | --- | --- |
| 推进无 subworkflow 的根任务 | `root` | 否 |
| 根任务创建并运行一个 child | `parent → child → parent` | 是，创建一个 child |
| 直接推进一个已有 child | `child → parent` | 否 |
| 多层嵌套 subworkflow | 在 child、parent、grandparent 之间继续入队传播 | 可能创建多层 child |

第一行虽然通常只有一次 `_advance_one(root)`，这一次调用内部仍然可以执行多个 wave，
每个 wave 也可以执行多个并行 Step。反过来，第三行虽然没有创建新实例，仍然会为了父级
回写而调用不止一次 `_advance_one()`。

### 4.2 文章工作流示例

假设当前对话焦点是文章根任务 A，用户选择“编辑审阅”：

```text
advance(A)
  │
  ├─ _advance_one(A)
  │    ├─ Router 选中 editorial-review
  │    ├─ 创建编辑子任务 C
  │    └─ A 进入 WAITING_CHILD
  │
  ├─ _advance_one(C)
  │    └─ C 执行编辑审阅并完成
  │
  └─ _advance_one(A)
       ├─ 对账 C 的状态
       ├─ 将 C.output_data 投影回父步骤
       ├─ 完成父步骤
       └─ 继续 A 后续的 fan-out 审阅
```

这里第一次 `_advance_one(A)` 处理的是已有根实例，并创建唯一的新 child 实例 C；
`_advance_one(C)` 处理 C 的新 `task_id`；最后一次 `_advance_one(A)` 再次处理原来的
根任务 ID，并没有创建第二个 A。这个序列同时展示了“新 child 入队”和“已有 parent
重新入队”两种触发来源。

整个过程中，用户仍然只聚焦根任务 A。子任务 C 是实现该用户目标所需的独立运行单元，
不是另一个无关的对话任务。

如果没有外层 `advance()`，调用方将不得不自己编写：

```python
await _advance_one(parent_id)
child_id = ...
await _advance_one(child_id)
await _advance_one(parent_id)
```

这会迫使 UI、Lead Agent、HTTP Router 或领域服务理解内部任务树。`advance()` 的价值就是
封装这段父子任务协调。

## 5. 用户交互如何触发继续推进

工作流中的三类直接人机交互最终统一为 `WorkflowInteraction`：

| 交互类型 | Step 状态 | 典型响应 |
| --- | --- | --- |
| 输入请求 | `WAITING_INPUT` | `input_patch` |
| 确认请求 | `WAITING_CONFIRMATION` | `approved=True/False` |
| Router 选择 | `WAITING_SELECTION` | `selected_candidate_id` |

调用方先读取待处理交互：

```python
interactions = await engine.get_pending_interactions(
    task_id,
    owner_id=owner_id,
    task_domain=task_domain,
)
```

再精确回答其中一项：

```python
task = await engine.respond_to_interaction(
    interaction.task_id,
    owner_id=owner_id,
    task_domain=task_domain,
    interaction_id=interaction.id,
    response=WorkflowInteractionResponse(approved=True),
)
```

`respond_to_interaction()` 会把回答包装为
`advance(interaction_responses={interaction_id: response})`。回答通过
`task_id + interaction_id` 精确投递，不会被同一对话中的其它任务或其它 Step 误消费。

## 6. 两种预算不要混淆

| 参数 | 限制对象 | 防止的问题 |
| --- | --- | --- |
| `max_waves` | 一次 `_advance_one()` 内某个 TaskInstance 的 DAG wave 数 | 单个巨大 DAG 在一次请求中执行过久 |
| `max_task_transitions` | 一次 `advance()` 中 task ID 的出队次数，也就是 `_advance_one()` 的总调用次数 | 父子任务链过深或异常传播不停止 |

达到 `max_waves` 后，如果当前任务仍有可继续调度的 PENDING Step，引擎会返回 `READY`，
表示调用方之后可以再次 `advance()`。

`max_task_transitions` 统计调用次数，不统计不同 `TaskInstance` 的数量；同一个 parent
ID 再次入队会再次占用一次预算。达到该限制时，`advance()` 会抛出
`WorkflowStateError`，要求调用方在后续调用中继续，避免一次请求无限处理任务树。

## 7. WorkflowEngine 方法分类索引

下面先给出方法职责地图，后续可继续为每个方法增加独立章节和时序示例。

### 7.1 创建与查询

| 方法 | 作用 |
| --- | --- |
| `start()` | 先用 `TaskDefinition.input_model` 校验输入，再创建并保存新的 `TaskInstance`；不等于自动完成整个 DAG |
| `get()` | 按 owner + task_domain 隔离读取一个任务；不存在或领域不匹配时返回 `None` |
| `list()` | 按必填 task_domain 列出任务 |
| `list_page()` | 使用稳定游标分页列出任务 |
| `get_task_tree()` | 从任意节点读取其受管根任务及后代 |

### 7.2 任务推进与交互

| 方法 | 作用 |
| --- | --- |
| `advance()` | 维护待处理 task ID 队列，推进目标任务及相关父子任务树到下一个稳定边界 |
| `_advance_one()` | 内部按一个 task ID 推进一个具体 TaskInstance 的 Step DAG；同一实例可被多次调用 |
| `respond_to_interaction()` | 精确回答一项输入、确认或选择，然后调用 `advance()` |
| `get_pending_interactions()` | 读取目标任务树中当前等待用户处理的交互 |
| `get_focused_interactions()` | 读取当前会话焦点任务树中的待处理交互 |

### 7.3 对话焦点

| 方法 | 作用 |
| --- | --- |
| `set_focus()` | 为 owner + task_domain + scope 保存当前关注的任务 ID，不改变任务状态 |
| `get_focus()` | 读取当前焦点 |
| `clear_focus()` | 清除当前焦点，不取消任务 |

### 7.4 生命周期

| 方法 | 作用 |
| --- | --- |
| `suspend()` | 暂停目标任务及其未终态受管后代，保留可恢复状态 |
| `resume()` | 只恢复指定 TaskInstance，不隐式恢复所有 child |
| `cancel()` | 将目标任务和受管后代转为终态，并处理必要补偿标记 |

### 7.5 外部副作用与补偿

| 方法 | 作用 |
| --- | --- |
| `get_external_effects()` | 查询某个任务记录的外部副作用台账 |
| `begin_effect_compensation()` | 显式开始一项补偿操作并取得稳定幂等信息 |
| `complete_effect_compensation()` | 记录补偿成功或失败结果 |

### 7.6 重要内部方法

| 方法 | 作用 |
| --- | --- |
| `_load_required()` | 按 owner + task_domain 加载必需任务，不存在或领域不匹配时失败 |
| `_save()` / `_save_many()` | 通过 Repository 和 revision 保存任务 |
| `_apply_interaction_responses()` | 校验并应用精确交互回答 |
| `_recover_expired_running_steps()` | 回收执行者失联或超时的 RUNNING Step |
| `_execute_skill_wave()` | 并发执行同一 wave 的 Skill，并维护 lease heartbeat |
| `_fail_and_cancel_descendants()` | 父任务失败时取消未终态受管后代 |
| `_mark_execution_effects_unknown()` | lease 丢失或执行结果不明时标记外部副作用 |

## 8. 新开发者阅读源码的建议顺序

1. 先阅读 `models.py` 中的 `TaskDefinition`、`TaskInstance`、`WorkflowStep` 和状态枚举。
2. 阅读 `WorkflowEngine.start()`，理解定义如何变成任务实例。
3. 阅读 `control.py` 的 `ready_steps()` 和状态归约。
4. 阅读 `_advance_one()`，只关注一个 TaskInstance 内部的 wave 循环。
5. 阅读 `advance()`，理解外层任务 ID 队列和父子回写。
6. 阅读 `respond_to_interaction()`，理解跨对话轮次如何继续任务。
7. 最后阅读 lease、副作用和补偿方法；这些是并发与故障恢复层，而非最初的 DAG 概念。

始终带着下面两个问题阅读：

```text
当前代码是在推进一个 TaskInstance 内部的 Step DAG？
还是在协调多个 TaskInstance 组成的父子任务树？
```

能够稳定区分这两个维度后，`WorkflowEngine` 的大部分方法职责都会变得清晰。
