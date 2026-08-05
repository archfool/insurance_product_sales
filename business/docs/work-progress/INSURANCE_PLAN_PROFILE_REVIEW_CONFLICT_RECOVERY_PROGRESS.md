# 保险方案推荐档案 Review 路由与版本冲突恢复进度及交接

> 创建日期：2026-07-30
> 当前状态：已完成——V4 完成的路由与冲突恢复由当前 V7 原样保留
> 主要代码目录：`business/src/business_platform/verticals/insurance/plan_recommendation/`
>
> V6 只精简保险方案业务规则，V7 只完善产品 Review 展示；两者都没有放宽本文件记录
> 的档案身份、Review 路由和乐观锁安全边界。当前接手入口见
> `INSURANCE_PLAN_PREMIUM_PRODUCT_REVIEW_DISPLAY_PROGRESS.md`。

## 1. 文档目的

本文档记录保险方案推荐阶段 1 的档案 Review 修改被错误分流到
`insurance_update_customer_profile` 后，`archive-profile` 因客户档案版本变化而失败的
修复过程。本文档既是逐步实施清单，也是任务中断后的交接入口。

接手者必须先阅读本文档，再阅读以下文件：

- `business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py`
- `business/src/business_platform/integrations/deerflow/tools.py`
- `business/src/business_platform/integrations/deerflow/workflow_tools.py`
- `business/src/business_platform/verticals/insurance/service.py`
- `business/src/business_platform/workflows/control.py`
- `business/src/business_platform/workflows/engine.py`

每完成一个步骤，都必须先更新本文档中的状态、实际改动、剩余工作和已知限制，再继续
下一步。当前工作区在本轮开始前已有大量用户修改和未跟踪文件；不得清理、重置、覆盖或
提交与本任务无关的内容。

## 2. 故障现象

任务 `de85fac7-844d-48e4-b122-54393f3d82bc` 在用户接受档案后失败：

```text
step_id=archive-profile
error_type=MemoryConflictError
customer profile changed after review; restart plan recommendation
and confirm the latest profile
```

对话中的关键时序：

1. 方案推荐读取孙平安家庭档案并进入 `review-profile-draft`；
2. 用户要求“将年收入改成 70 万每年”；
3. `Lead Agent` 没有通过 `insurance_plan_recommendation(action="respond")` 提交
   `ReviewDecision.REVISE`，而是调用独立的 `insurance_update_customer_profile`；
4. 独立 Tool 立即把正式档案版本从 N 更新到 N+1；
5. 原方案任务中的档案草稿仍保存 `base_profile_version=N`；
6. 用户回复“接受”后，旧 Review 候选被接受；
7. `archive-profile` 读到正式档案 N+1，拒绝用旧版本 N 的草稿覆盖新事实。

这次冲突与 DeepSeek 的 `max_tokens`、阶段 3 Tool JSON 长度及保额分配规则无关。

## 3. 根因和必须保留的安全边界

### 3.1 根因一：两个模型可见 Tool 同时具备档案修改能力

当前 `config.yaml` 同时向 `Lead Agent` 暴露：

- `insurance_update_customer_profile`：立即更新正式档案；
- `insurance_plan_recommendation`：通过持久化 Review 修改任务内草稿。

用户处于方案推荐档案 Review 时，修改意见必须走第二条路径。两条路径同时可见且缺少
明确的运行时互斥保护，模型会把“修改年收入”误判为普通档案更新请求。

### 3.2 根因二：阶段 1 没有严格禁止派生修改

用户只明确要求修改年收入，但 Agent 同时声称自动调整身故和伤残目标。阶段 1 应只更新
用户明确指定的字段；收入对保障目标的推导属于后续方案调整，不应在档案 Review 中自动
写回正式档案。当前 `ProfileDraftSkillInput` 只用自然语言要求“只写需要变化的字段”，
没有进一步明确禁止派生目标调整。

### 3.3 根因三：已存在的冲突恢复结构没有接线

`workflow.py` 已定义：

- `ProfileConflictResolution`；
- `PlanRecommendationTaskInput.profile_conflict_resolution`；
- `_rebase_profile_candidate()`；
- `_profile_conflict_input_result()`。

但 `_archive_profile_handler()` 没有调用这些结构，版本不一致时直接抛出
`MemoryConflictError`，让整个任务进入终态 `FAILED`。这使本来可再次审阅的并发变化只能
通过重新启动任务恢复。

### 3.4 不能删除或放宽乐观锁

`current_version != expected_version` 的校验必须保留。删除它会允许旧草稿覆盖更新后的
年收入、保障目标或其它并发写入事实。正确修复是“阻止错误分流，并在真实并发发生时
重新展示合并候选”，不是“忽略版本冲突继续写库”。

## 4. 用户已经确认的修复方向

用户已明确同意以下三项：

1. 方案推荐处于档案 Review 时，档案修改必须通过
   `insurance_plan_recommendation` 的 Review revise 路径，不再直接更新正式档案。
2. 阶段 1 只修改用户明确指定的字段；收入变化引起的保障目标调整留到后续方案推荐阶段。
3. 接通现有版本冲突恢复机制：发生真实并发变化时，读取最新档案、形成合并候选并再次
   请求用户确认，不直接让任务失败。

## 5. 用户规定的实施边界

1. 必须持续维护本文档，保证新手开发者可以从首个未完成步骤继续。
2. 不添加测试代码，不修改测试代码，不运行测试。
3. 不实现旧任务 payload、旧 Task/Skill 版本或旧交互协议的前后版本兼容。
4. 新增和修改的复杂模块、类、函数及关键分支必须提供详细中文注释：
   - 注释提到类名、方法名、属性名等代码实体时保留英文原名；
   - 说明作用、目的、缺失后的后果以及与其它模块的配合方式。
5. 用户没有明确、且会改变交互或落库结果的设计选择必须先确认，再修改业务代码。
6. 本轮允许只读检索、差异检查和源码级静态检查；禁止运行测试或用工作流实跑代替确认。

## 6. 已核对的现有代码事实

1. `_profile_draft_handler()` 只生成任务内候选，不写客户档案数据库。
2. `insurance_update_customer_profile()` 使用 `expected_version` 立即调用
   `CustomerProfileMemoryModule.update()`；用户明确事实会直接产生下一版正式档案。
3. `_archive_profile_handler()` 从档案草稿读取 `base_profile_version`，再读取当前正式
   档案版本；内容不相同且版本变化时直接抛出 `MemoryConflictError`。
4. `TaskStateController` 对 Review revise 会使固定回退区域失效，并把
   `revision_feedback` 只注入 `review-profile-draft`，所以正确路径不会提前写库。
5. `SkillExecutionContext.dependency_outputs` 只包含当前步骤的直接依赖。
   `archive-profile` 当前只直接依赖 `review-profile-draft`，无法直接读取
   `load-customer-profile.stored_profile`；接线冲突合并时必须显式解决原始基线来源。
6. `WorkflowTaskService.get_focused_interactions()` 可以按当前 DeerFlow thread 的保险
   任务焦点读取待答交互，可用于识别是否正处于 `review-profile-draft`。
7. 本地可见 SQLite 数据库不包含日志中的任务，无法补充 N 和 N+1 的具体数字；日志、
   Agent 自述和唯一错误分支已足以确认调用链。
8. `workflow.py` 当前是未跟踪文件，`tools.py` 当前已有用户修改；本轮必须使用局部补丁，
   不能重写整个文件。

## 7. 待确认的设计选择

### 7.1 独立更新 Tool 遇到活动档案 Review 时如何处理

推荐方案：**拒绝直接写库并返回结构化引导**。

当 `insurance_update_customer_profile()` 根据当前 `thread_id` 发现保险任务焦点中存在
`review-profile-draft` 的待答 Review 时：

- 不调用 `CustomerProfileMemoryModule.update()`；
- 返回真实 `task_id`、`interaction_id`、`reviewed_revision`；
- 明确要求 `Lead Agent` 改用
  `insurance_plan_recommendation(action="respond", review.decision="revise")`；
- 不由独立 Tool 自动替用户提交 revise，避免一个 Tool 暗中改变另一个 Workflow 的
  持久化交互。

另一种方案是让独立 Tool 自动重定向并提交 revise。它更省一次模型调用，但会让
`insurance_update_customer_profile` 在不同会话状态下具有两种写入语义，也会把普通
档案 Patch 隐式翻译成 Review 自然语言，审计边界较差，因此不推荐。

### 7.2 并发合并的粒度

现有 `_rebase_profile_candidate()` 按 `CustomerProfile` 顶层字段合并：

- 本任务没有修改的顶层字段采用最新正式档案；
- 本任务修改过的顶层字段整体采用已接受草稿；
- 合并结果必须再次展示并由用户确认后才能写库。

推荐本轮继续使用现有顶层字段合并，不新增递归 JSON Pointer 三方合并算法，以保持改动
最小。代价是：如果两个请求同时修改 `financial` 内不同子字段，任务草稿的整个
`financial` 会覆盖最新档案的该顶层对象；不过覆盖发生前会完整展示合并候选，用户仍有
机会修正。

更细的递归合并可以保留同一顶层对象内互不冲突的子字段，但会引入列表、删除、空值和
同路径冲突规则，明显扩大本轮复杂度，不建议在当前“先跑通”目标中实施。

### 7.3 原始档案基线如何传给 `archive-profile`

推荐方案：把 `archive-profile` 的直接依赖改为
`(load-customer-profile, review-profile-draft)`。这不会增加新步骤或改变执行顺序，只
让 Engine 把已经存在的 `stored_profile` 作为隔离依赖输出传给 Handler，避免把完整基线
重复复制进档案草稿输出。

### 7.4 新发现：方案任务启动后没有自动设置 thread 焦点

步骤 4 实施后静态复核发现，`insurance_plan_recommendation(action="start")` 只创建并
推进任务，`execute_workflow_action()` 不会自动调用 `focus_task()`。因此用户或
`Lead Agent` 没有额外执行 `focus` 时，当前 `_focused_plan_profile_review()` 只查询
焦点可能返回空，独立更新阻断就会失效。

这是实施前未显现的新设计选择，当前按用户要求暂停：

1. **推荐：焦点优先，同 thread 任务回退查询。**
   - 先读取当前保险任务焦点；
   - 焦点没有匹配时，按 `owner_id + thread_id + customer_id` 列出方案任务；
   - 只有一个档案 Review 时返回它并阻断独立写库；
   - 多个档案 Review 时全部阻断，不擅自选择任务，返回候选定位信息并要求先显式
     `focus`。
   - 优点是不改变任务导航语义，也能覆盖当前实际对话没有手动 focus 的情况。
2. **备选：启动方案推荐时自动 focus 新任务。**
   - 实现更短，但每次 start 都会覆盖同一 thread 原有保险任务焦点；
   - 这会改变现有 `focus` Action 的显式导航语义，不适合作为本次隐式附带修改。

在用户确认前，不继续修改此分支。

确认结果：

- 用户确认采用“焦点优先，同 thread 任务回退查询”；
- 不修改 `insurance_plan_recommendation(action="start")` 的既有焦点语义；
- 回退找到多个候选时只阻断并返回候选定位信息，必须先显式 `focus`，系统不自动选择。

## 8. 分步实施计划

### 步骤 1：核对代码路径、依赖输出和工作区边界

状态：**已完成**

已完成：

- 定位 `review-profile-draft`、`archive-profile`、独立档案更新 Tool 和 Review 状态机；
- 确认版本冲突唯一触发分支；
- 确认现有冲突恢复类型和函数未被调用；
- 确认 `dependency_outputs` 只包含直接依赖；
- 确认可以通过保险任务焦点读取活动 Review；
- 确认本轮涉及文件已有用户修改，后续只做局部补丁；
- 未修改业务代码或测试代码，未运行测试。

### 步骤 2：创建进度与交接文档

状态：**已完成**

已完成：

- 创建本文档；
- 记录故障时序、根因、安全边界、已确认方向和实现约束；
- 记录三个会影响交互或合并语义的选择及推荐方案；
- 建立逐步完成和中断接手清单。

### 步骤 3：确认交互阻断和冲突合并语义

状态：**已完成**

用户已确认：

1. 活动档案 Review 期间，独立更新 Tool 采用“拒绝写库并返回结构化引导”，不自动代交
   revise。
2. 本轮使用现有的顶层字段三方合并，不实现递归子字段合并。
3. `archive-profile` 增加对 `load-customer-profile` 的直接依赖，只为取得原始
   `stored_profile`，不增加新步骤。

确认结果：

- 三项全部采用第 7 节的推荐方案；
- 本轮不新增递归子字段合并、自动 Tool 重定向或新的 Workflow 阶段；
- Task、Skill 和 Prompt 直接升级为 V4，只注册 V4，不保留 V3 恢复兼容。

### 步骤 4：实现 Review 路由限制和显式字段约束

状态：**已完成**

已完成：

- 导出 `PLAN_RECOMMENDATION_PROFILE_REVIEW_STEP_ID`，让 Workflow 和集成层共享同一个
  档案 Review 步骤标识，避免复制字符串后因步骤改名让保护失效；
- 增加 `_focused_plan_profile_review()`：
  - 通过 `WorkflowTaskService.get_focused_interactions()` 只读当前 thread 的保险焦点；
  - 只匹配 `InteractionKind.REVIEW`、方案推荐任务、档案 Review 步骤和同一
    `customer_id`；
  - 没有 `thread_id` 时不猜测任务归属，保留独立更新 Tool 的正常用途；
- `insurance_update_customer_profile()` 在正式写库前调用上述函数：
  - 命中活动档案 Review 时不调用 `CustomerProfileMemoryModule.update()`；
  - 返回真实 `task_id`、`interaction_id`、`reviewed_revision` 和完整 revise 请求；
  - 明确禁止重试独立更新 Tool；
  - 损坏的 REVIEW 交互缺少 `review_request` 时 fail-closed，不允许绕过保护写库；
- 更新 `insurance_update_customer_profile()` docstring，说明独立 Tool 与任务草稿的
  写入职责和服务端阻断行为；
- 更新 `_insurance_plan_waiting_instruction()` 和
  `insurance_plan_recommendation()` docstring，要求档案 Review 修改只走 revise；
- 更新 `ProfileDraftSkillInput` 类注释和 `patch` 字段说明，禁止 LLM 修改用户未点名
  的字段；
- 更新方案 Workflow `system_prompt`，明确收入、职业等变化不能在阶段 1 自动联动保障
  目标，派生调整留到保额分配阶段；
- 全部新增关键分支均添加了详细中文注释，没有修改测试文件，也没有运行测试。

静态复核新发现：

- 方案任务启动不会自动设置 thread 焦点；
- 当前焦点查询保护在显式 focus 的任务上有效，但不足以覆盖未 focus 的真实对话；
- 用户已经确认补充第 7.4 节推荐的同 thread 任务回退查询，不采用自动 focus。

补充实现：

- 将 `_focused_plan_profile_review()` 扩展并重命名为
  `_active_plan_profile_reviews()`；
- 先调用 `get_focused_interactions()`；只要焦点中存在同客户方案档案 Review，就直接
  使用焦点结果，不扫描并选择其它任务；
- 没有匹配焦点时，调用 `list_tasks(owner_id, thread_id)`，再按
  `PLAN_RECOMMENDATION_TASK_NAME` 和 `customer_id` 筛选，并读取真实待答交互；
- 使用 `interaction.id` 去重并稳定排序，不根据列表下标构造或猜测定位字段；
- 恰好一个候选时返回原有 revise 引导；
- 多个候选时返回 `blocked_by_ambiguous_profile_reviews`、全部真实候选定位字段和
  `required_action="focus"`，不执行写库、不自动选择任务；
- 没有修改方案任务 start 的焦点行为。

### 步骤 5：接通 `archive-profile` 版本冲突恢复

状态：**已完成**

已完成：

- 让 `archive-profile` 同时直接依赖读取步骤和档案草稿步骤；
- 第一次发现版本变化时调用 `_profile_conflict_input_result()`，返回
  `/profile_conflict_resolution` 的 `InputRequest`，不抛终态异常；
- 用户提交与当前版本匹配的 `ProfileConflictResolution` 后，重新构造合并候选并应用
  其增量 `patch`；
- 如果确认期间版本再次变化，忽略旧确认并展示基于新版本的候选；
- 最终仍以最新确认版本执行乐观锁更新；
- 保留 effect ledger 幂等保护；
- Task、Skill 和 Prompt 直接升级为新版本，只注册新版本，不兼容 V3 payload。

具体实现：

- 为 `ProfileConflictResolution.reviewed_profile_version` 和 `patch` 增加模型可见中文
  字段说明；
- 增加 `_apply_profile_conflict_resolution()`：
  - 先调用 `_rebase_profile_candidate()` 形成顶层三方合并候选；
  - 再应用用户相对该候选提交的 JSON Pointer `patch`；
  - 重新验证完整 `CustomerProfile`；
  - 阻止修改 `customer_id`、`field_evidence` 或删除 `coverage_needs`；
- `_profile_conflict_input_result()` 在步骤 output 中额外保存
  `merge_base_profile`。该字段不进入最终报告，只用于下一次 Handler 执行时区分上一轮
  展示候选中的任务变更和当时数据库事实；
- `_archive_profile_handler()` 已改为：
  - 读取 `load-customer-profile.stored_profile`、档案草稿和
    `profile_conflict_resolution`；
  - 正常无并发路径继续保持单次乐观锁写入；
  - 内容已经完全一致时继续幂等复用当前版本；
  - 版本变化且缺少当前版本确认时返回新的 InputRequest；
  - 当前版本确认有效时应用合并候选和用户 Patch，再以当前版本写库；
  - 确认期间版本再次变化时，携带上一轮用户修改重新合并并再次展示；
  - `profiles.get()` 与 `profiles.update()` 之间发生 CAS 竞争时重新读取并再次请求确认，
    不把可恢复并发变成终态失败；
  - 如果并发请求已经写入完全相同的最终内容，关闭 effect ledger 并复用该版本，不重复
    增加 revision；
- `archive-profile` 的直接依赖改为
  `(load-customer-profile, review-profile-draft)`，没有增加新步骤或改变阶段顺序；
- `insurance-plan-archive-profile` Skill 描述已同步三方合并和再次确认语义；
- `PLAN_RECOMMENDATION_TASK_VERSION`、`PLAN_RECOMMENDATION_SKILL_VERSION` 和
  `prompt_version` 已直接升级为 `"4"`，只注册 V4，不兼容 V3 payload；
- 没有添加或修改测试代码，没有运行测试。

### 步骤 6：同步文档并完成非测试静态复核

状态：**已完成**

文档同步：

- 更新根 `README.md`、`business/README.md` 和保险领域 README，说明 V4 的阶段 1
  显式字段、独立写库阻断、三方合并和再次确认；
- 更新根 `AGENTS.md`，把上述行为写成长期维护约束；
- 更新旧 `INSURANCE_PLAN_RECOMMENDATION_PROGRESS.md`，明确“版本变化即终态失败”只
  是旧版本历史，不能恢复；
- 更新 `INSURANCE_PLAN_ADJUSTABLE_TARGET_ALLOCATION_PROGRESS.md` 的当前运行版本和
  交接指向，同时保留 V2/V3 实施历史。

非测试静态复核：

- 使用 Ruff formatter 只格式化本轮三个 Python 文件；首次有两个文件被格式化，最终
  再次执行时三个文件均无需变化；
- 使用 Python `ast.parse()` 只解析三个 Python 源文件，结果为 `AST syntax OK`；没有
  导入业务模块、创建 Workflow 或连接数据库；
- 对三个 Python 文件执行 Ruff 静态检查，结果为 `All checks passed!`；
- 检索确认：
  - Task、Skill 和 Prompt 版本均为 `"4"`；
  - `PLAN_RECOMMENDATION_PROFILE_REVIEW_STEP_ID` 已导出并由集成层使用；
  - `_active_plan_profile_reviews()` 已在独立更新 Tool 写库前调用；
  - 唯一候选和多候选阻断状态均存在；
  - `_profile_conflict_input_result()` 与
    `_apply_profile_conflict_resolution()` 都有实际运行时调用；
  - `archive-profile` 同时直接依赖读取基线和档案草稿；
  - 旧错误文本
    `customer profile changed after review; restart plan recommendation` 已从运行时
    源码删除；
- 对全部本轮代码和文档执行 `git diff --check`，没有空白格式错误；
- 人工复核发现并修正一项安全细节：被阻断独立 Tool 的 `attempted_patch` 只作为诊断
  返回，不自动包装成 revise 内容；`Lead Agent` 必须根据用户原话重新构造明确字段，
  避免重放模型已经推导出的保障目标；
- 最终一致性复核修正了档案确认提示中的旧版描述：现在明确说明版本一致时直接归档，
  版本变化时展示合并候选并再次确认，避免继续向用户错误提示“版本变化后只能重启”；
- 没有添加或修改测试代码，没有运行测试、测试收集、服务、模型调用或 Workflow 实跑。

## 9. 当前改动文件

- 新增：
  - `business/docs/work-progress/INSURANCE_PLAN_PROFILE_REVIEW_CONFLICT_RECOVERY_PROGRESS.md`
- 修改：
  - `business/src/business_platform/integrations/deerflow/tools.py`
    - 增加活动档案 Review 的确定性只读识别和独立写库阻断；
    - 强化两个 Tool 的模型可见路由说明和显式字段约束。
  - `business/src/business_platform/verticals/insurance/plan_recommendation/__init__.py`
    - 导出稳定的档案 Review 步骤 ID。
  - `business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py`
    - 增加档案 Review 公共步骤 ID；
    - 强化 `ProfileDraftSkillInput` 和 Workflow 提示中的显式字段约束；
    - 接通 `ProfileConflictResolution`、三方合并、再次确认和 CAS 竞争恢复；
    - 让 `archive-profile` 同时直接依赖读取基线和已接受草稿；
    - Task、Skill 和 Prompt 升级为 V4。
  - `AGENTS.md`
    - 增加 V4 档案 Review 路由、显式字段和并发确认长期约束。
  - `README.md`
    - 同步根项目的 V4 用户可见行为。
  - `business/README.md`
    - 同步业务包的 V4 Review 与归档语义。
  - `business/src/business_platform/verticals/insurance/README.md`
    - 详细说明阶段 1 修改边界、Tool 阻断和顶层三方合并。
  - `business/docs/work-progress/INSURANCE_PLAN_RECOMMENDATION_PROGRESS.md`
    - 标注旧版本终态冲突行为已被 V4 取代。
  - `business/docs/work-progress/INSURANCE_PLAN_ADJUSTABLE_TARGET_ALLOCATION_PROGRESS.md`
    - 更新当前版本和独立交接文档入口。

没有添加或修改测试代码，没有运行测试。

## 10. 已知限制和后续运行操作

1. 本轮按用户要求没有运行时验证。当前源码已在后续阶段 3 最小修复中升级为 V5；修改
   生效需要重启 Gateway/后端服务，并创建新的 V5 方案推荐任务。
2. V4 及更早任务没有兼容定义，不能在 V5 代码中恢复；日志中的失败任务也不会自动
   变成可继续状态。V5 的因素校验修复详见
   `INSURANCE_PLAN_ALLOCATION_FACTOR_VALIDATION_PROGRESS.md`。
3. 没有 `thread_id` 时，独立更新 Tool 无法判断自然语言属于哪个任务，仍按普通档案
   更新处理；有 thread 的 DeerFlow 对话已具备焦点优先和同 thread 回退保护。
4. 多个同 thread、同客户档案 Review 同时存在时，系统只阻断并返回候选，必须由用户
   明确选择并 `focus` 后再 revise。
5. 顶层三方合并是用户确认的最小实现。同一个顶层对象内的不同子字段并发修改不会自动
   递归合并，必须依靠再次展示的完整候选由用户核对。
6. “只改用户明确字段”在模型侧由 Tool docstring、等待指令、Skill Schema 和 Workflow
   Prompt 多层约束；Python Handler 能确定性禁止受保护路径和自动重放
   `attempted_patch`，但无法纯靠字符串规则理解任意自然语言中所有显式字段。运行观察时
   仍应检查档案 Review 的实际 Patch。
7. 直接通过 HTTP、后台任务或其它 thread 更新正式档案不会被 DeerFlow Tool 路由阻断，
   但 `archive-profile` 会通过乐观锁和再次确认处理这种真实并发。

## 11. 后续接手方法

本轮必做代码项已经完成。接手者进行运行验证或后续扩展时：

1. 先阅读第 4 节已确认方向、第 7 节设计选择和第 10 节限制。
2. 查看 `git status --short`；本轮开始前工作区已有大量用户修改，且
   `plan_recommendation/` 是未跟踪目录，不得清理、重置或覆盖其它内容。
3. 重启服务后必须新建 V5 任务，不要尝试恢复日志中的 V3/V4 失败任务。
4. 首次人工验证应覆盖：
   - 无显式 focus 时，档案 Review 中误调用独立更新 Tool 被唯一候选阻断；
   - 正确 revise 后只改变用户点名字段；
   - 真正并发更新后 `archive-profile` 返回合并候选而不是任务失败；
   - 合并候选接受后按最新版本归档；
   - 多个候选时只返回候选并要求 focus。
5. 不要删除乐观锁、静默选择多个任务、自动重放 `attempted_patch`，或恢复旧的
   “版本变化即终态失败”行为。
6. 若以后实现递归子字段三方合并，必须另行确认列表、删除、空值和同路径冲突规则，不要
   在现有顶层合并中临时加入不完整逻辑。
