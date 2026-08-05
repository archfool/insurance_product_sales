# 保险方案推荐 V5 调整因素校验最小修复：工作进度与交接

> 当前状态：已完成——V5 最小修复、文档同步和非测试静态检查均已完成
>
> 最后更新：2026-07-30
>
> 后续版本提示：当前运行源码已经升级为 V7。V6 起 `adjustment_factors` 完全可选，
> 缺失时写入 `validation_warnings`；V7 原样保留该规则，只完善产品 Review 展示。
> 本文保留 V5 历史，当前接手步骤以
> `INSURANCE_PLAN_PREMIUM_PRODUCT_REVIEW_DISPLAY_PROGRESS.md` 为准。

## 1. 文档用途

本文档持续记录保险方案推荐阶段 3 `allocate-coverage` 的 V5 最小修复。目标是让任何
第一次接触该模块的开发者在任务被中断后，能够仅凭本文档理解：

- 为什么阶段 3 在已经缩减为单平衡档、并配置 DeepSeek `max_tokens=384000` 后仍会失败；
- 本轮经过用户确认的修复边界是什么；
- 每一步已经完成什么、还要完成什么；
- 哪些现有约束必须保留，哪些代码和测试不得触碰；
- 修改生效后应如何进行人工运行验证。

本文档不是测试报告。本轮用户明确要求不添加或修改测试代码，也不运行测试。

## 2. 问题现象与日志还原

失败任务：

- `task_id=97cb0b24-7431-454f-9533-a2a494a6a7f3`
- 运行时 Workflow 版本：V3
- 失败步骤：`allocate-coverage`
- 模型：`deepseek-v4-flash`
- Tool：`workflow_skill_insurance_plan_allocate_coverage_v_3`

三次 Tool protocol 尝试并不是同一种错误：

1. 第一次响应约 10,396 个 Tool arguments 字符，`finish_reason=tool_calls`，但 JSON
   第 10,095 列附近缺少逗号，LangChain 将其识别为 `invalid_tool_call`。
2. 第二次响应是可解析的原生 Tool Call，`invalid_tool_call_count=0`；随后
   `CoverageAllocationDraft` 校验发现 4 个维度的 `adjustment_factors` 没有同时包含
   `subjective` 和 `objective`，因此拒绝了这份原本结构合法的参数。
3. 第三次重新生成约 10,559 个 Tool arguments 字符，再次出现 JSON 缺少逗号，三次
   协议机会耗尽，任务终态失败。

因此，这次失败不能只解释为随机 JSON 格式错误。真正需要在业务代码中修复的是：第二次
合法参数被“每个维度必须同时具备两类因素”的过严规则丢弃，导致模型不得不重新生成整套
约 10K 字符的八维方案，并再次暴露 Provider JSON 序列化不稳定性。

## 3. 根因

`CoverageDimensionAllocationDraft.adjustment_factors` 已通过 `min_length=1` 要求每个
维度至少提供一个调整依据；`CoverageAdjustmentFactor.kind` 又通过
`CoverageAdjustmentFactorKind` 将每项限制为：

- `subjective`：客户偏好等主观因素；
- `objective`：收入、负债、年龄、健康等客观资料。

但是 `CoverageDimensionAllocationDraft.validate_dimension_allocation()` 还额外要求
因素类型集合必须与整个 `CoverageAdjustmentFactorKind` 枚举完全相等。这意味着每一个
保障维度即使只有真实的客观依据，也必须再填写一条主观依据；反之亦然。

该规则与已确认业务口径不一致：档案目标可以由主观因素或客观因素调整，“或”不等于每个
维度都必须同时存在两类因素。强制两类因素还会诱导 Workflow Model 编造没有事实依据的
调整理由。

本次也不是输出上限问题：

- 三次 `finish_reason` 均为 `tool_calls`，不是 `length`；
- 单平衡档已把此前约 21K～24K 字符的输出降至约 10K 字符；
- 根 `config.yaml` 已为两个 DeepSeek 模型配置
  `when_thinking_disabled.extra_body.max_tokens: 384000`；
- 提高输出上限不能保证 Provider 一定生成语法正确的 Tool arguments JSON。

## 4. 用户已确认的最小方案

本轮只做以下改动：

1. 保留 `adjustment_factors`，并继续通过 `min_length=1` 要求每个维度至少一个因素。
2. 保留 `CoverageAdjustmentFactorKind`，每项仍必须明确标记为 `subjective` 或
   `objective`。
3. 删除“每个维度必须同时包含 subjective 和 objective”的集合相等校验。
4. Schema 描述、Skill 描述和 Workflow Prompt 统一改成“主观因素和/或客观因素”。
5. 保留单平衡档、完整八维、成员/家庭分配、已有保障加总、目标内部加总、预算上界和
   其它现有校验。
6. 保留最多三次 Tool protocol 尝试和 `agent_timeout_seconds=300.0`。
7. 保留两个 DeepSeek 模型的 Provider `max_tokens=384000`，不再调整输出参数。
8. Task、Skill 和 Prompt 直接升级为 V5；不注册、不恢复、不迁移 V4 或更早版本。
9. 不在服务端解析、猜测或修补 Provider 返回的 malformed Tool JSON。
10. 不增加 Workflow 步骤，不把八个维度拆成多次模型调用。

以上选择已经由用户明确确认，不需要在实施期间再次选择。

## 5. 明确不做的事项

- 不添加或修改任何测试文件。
- 不运行 pytest、测试收集、业务 Workflow、Gateway、模型请求或端到端流程。
- 不实现前后版本兼容。
- 不提高协议重试次数，不改变超时。
- 不改变 `CoverageAdjustmentFactor` 的持久化结构。
- 不删除“至少一个因素”的要求。
- 不削弱金额、成员归属、优先级或预算校验。
- 不处理日志中尚未出现的假设性下游问题。

## 6. 相关模块及协作关系

### 6.1 `CoverageAdjustmentFactorKind`

该枚举定义调整因素的审计分类。`CoverageAdjustmentFactor` 使用它约束每个因素的
`kind`，`CoverageDimensionAllocationDraft` 把因素随八维分配提交给
`_allocation_handler`，最终 `CoverageDimensionAllocation` 将这些因素提供给 Review
和最终报告。

如果删除该枚举或把 `kind` 改为任意字符串，模型可以产生无法归类的因素，后续展示也
无法稳定区分客户偏好和客观事实。本轮必须保留它。

### 6.2 `CoverageDimensionAllocationDraft`

这是 Workflow Model 为单个保障维度提交的阶段 3 草稿。它负责接收调整后目标、调整
因素、汇总理由和成员/责任分配行，并在进入 Handler 前校验维度引用及目标内部加总。

没有该模型，`_allocation_handler` 只能面对未经校验的自由 JSON；如果把所有校验都
删除，模型可能生成维度混用或金额不自洽的方案。本轮只删除与业务口径冲突的“两类因素
必须同时存在”校验，其它校验保持不变。

### 6.3 `_allocation_handler`

该 Handler 把 `CoverageAllocationDraft` 与已确认档案、预算、已有保障及逐成员金额
合并，计算缺口、超额、计划新增和剩余缺口，并生成持久化的
`CoverageAllocationTable`。`adjustment_factors` 在此处只被传递，不需要新增兼容或
归一化逻辑。

如果本轮顺带修改 `_allocation_handler` 的金额规则，会扩大问题范围，并可能掩盖下一次
运行中真正需要单独处理的错误，因此本轮不修改其业务校验。

### 6.4 `WorkflowAgentDefinition.system_prompt` 与 `SkillDefinition.description`

Tool Schema 是机器约束；Prompt 和 Skill 描述负责让 Workflow Model 在生成前理解业务
含义。三者必须保持一致。若只删除 Python Validator 而仍写“主观和客观因素都必须
提供”，模型仍会输出不必要的重复内容，最小修复就无法达到降低编造和减少输出负担的
目的。

## 7. 分步实施计划

### 步骤 1：检查现状并建立交接文档

状态：**已完成**

已完成：

- 检查工作区状态，确认仓库已有大量用户改动；
- 确认 `plan_recommendation/` 在当前工作区中仍是未跟踪目录，禁止清理或重置；
- 对照日志和当前 V4 源码定位过严 Validator；
- 确认当前源码仍为 V4，而失败日志运行的是未加载新代码的 V3 进程；
- 创建本文档并记录根因、边界、协作关系和接手步骤。

### 步骤 2：修改因素校验

状态：**已完成**

已完成：

- 更新 `CoverageAdjustmentFactor` 的中文模块说明，明确一个维度可以只有真实存在的
  一类因素，也可以同时包含两类因素；
- 更新 `CoverageDimensionAllocationDraft` 的中文说明，解释
  `CoverageAdjustmentFactorKind`、字段约束和 Handler 的协作边界；
- 将 `adjustment_factors` 字段描述改为“至少一个主观因素和/或客观因素”；
- 删除 `factor_kinds` 必须等于完整枚举集合的校验及旧错误文本；
- 在 `validate_dimension_allocation()` 中增加详细中文注释，说明最少数量和类型约束
  已分别由 `min_length=1` 与 `CoverageAdjustmentFactorKind` 承担；
- 保留维度引用一致性和 `allocated_target_amount` 加总必须等于
  `adjusted_target_amount` 的校验。

### 步骤 3：同步 Prompt、Skill 和 V5 版本

状态：**已完成**

已完成：

- `insurance-plan-allocate-coverage` 的 Skill 描述已经明确：每个维度至少一个真实存在
  的主观因素和/或客观因素，不要求同时编造两种因素；
- `WorkflowAgentDefinition.system_prompt` 已明确允许只有 `subjective`、只有
  `objective` 或两者都有，并禁止为了凑齐类型编造依据；
- `CoverageTier`、`CoverageTierAllocationDraft`、`CoverageAllocationTable` 和
  Skill 超时注释已同步 V5 仍使用单平衡档的语义；
- `PLAN_RECOMMENDATION_TASK_VERSION`、`PLAN_RECOMMENDATION_SKILL_VERSION` 和
  `prompt_version` 已直接升级为 `"5"`；
- 没有注册或保留 V4 任务定义，没有添加旧 payload 解析逻辑。

### 步骤 4：同步项目文档和历史交接记录

状态：**已完成**

已完成：

- 根 `AGENTS.md` 已记录 V5 长期约束：每维至少一个真实因素，允许
  `subjective` 和/或 `objective`，禁止为满足 Schema 编造另一类因素；
- 根 `README.md`、`business/README.md` 和保险领域 README 已同步 V5 用户可见行为；
- 保险领域 README 的确定性约束清单已增加因素最少数量和分类规则；
- `INSURANCE_PLAN_ADJUSTABLE_TARGET_ALLOCATION_PROGRESS.md` 已更新当前版本、业务原则、
  兼容边界和本文档入口；
- `INSURANCE_PLAN_PROFILE_REVIEW_CONFLICT_RECOVERY_PROGRESS.md` 保留 V4 实施历史，同时
  说明当前 V5 原样保留该能力以及重启后必须新建 V5 任务；
- `INSURANCE_PLAN_RECOMMENDATION_PROGRESS.md` 已增加 V5 阶段 3 修复入口；
- 旧 V2/V3/V4 的故障和实施记录仍按发生时版本保留，没有改写历史。

### 步骤 5：执行非测试静态检查并完成交接

状态：**已完成**

已完成：

- 使用 Ruff formatter 只处理 `workflow.py`，结果为 `1 file left unchanged`；
- 使用 Python `ast.parse()` 只解析 `workflow.py` 源码，结果为 `AST syntax OK`；没有
  导入业务模块、构造 Workflow 或连接数据库；
- 对 `workflow.py` 执行 Ruff 静态检查，结果为 `All checks passed!`；
- 检索确认：
  - `PLAN_RECOMMENDATION_TASK_VERSION` 为 `"5"`；
  - `PLAN_RECOMMENDATION_SKILL_VERSION` 为 `"5"`；
  - `prompt_version` 为 `"5"`；
  - 字段说明和 Prompt 均明确“主观因素和/或客观因素”；
  - 旧 `factor_kinds` 集合校验和
    `adjustment_factors must contain both subjective and objective factors`
    错误文本已从运行时代码删除；
  - `adjustment_factors` 的 `min_length=1`、`CoverageAdjustmentFactorKind` 类型、
    维度引用校验和目标加总校验仍在；
- 对本轮已跟踪代码说明和文档运行 `git diff --check`，结果通过；
- 对包含未跟踪 `workflow.py` 和本文档在内的全部本轮文件检索行尾空白，只命中旧
  `INSURANCE_PLAN_RECOMMENDATION_PROGRESS.md` 第 3 行原有的 Markdown 强制换行，
  不是本轮新增差异；
- 没有添加或修改测试代码，没有运行测试、测试收集、服务、模型调用或 Workflow 实跑。

## 8. 当前已完成、还要做什么

已经完成：

- 根因诊断；
- 最小修复方案确认；
- 工作区边界检查；
- 交接文档和步骤清单创建；
- 因素校验最小修复；
- Prompt、Skill 描述和 V5 版本同步；
- 项目说明与历史交接文档同步；
- 非测试静态复核和最终交接。

还要完成：

- 本轮代码没有未完成的必做项；
- 运行验证由获得相应权限的接手者在重启 Gateway 后执行。

## 9. 后续接手方法

接手者进行运行验证或后续扩展时：

1. 从本文第 4 节确认不可扩大范围的最小方案。
2. 查看 `git status --short`，不要清理任何既有修改。
3. 重启 Gateway/后端，使进程加载 V5 定义；日志必须出现
   `workflow_version=5`、`step_skill=insurance-plan-allocate-coverage` 和
   `..._v_5` Tool 名称。
4. 新建 V5 方案推荐任务；不要恢复日志中的 V3 失败任务，也不要继续任何 V4 任务。
5. 首次人工运行重点观察：
   - 单类因素（只有 `subjective` 或只有 `objective`）是否能通过
     `CoverageAllocationDraft`；
   - `finish_reason` 是否为 `tool_calls`；
   - 是否仍有 `invalid_tool_call_count`；
   - 进入 `_allocation_handler` 后是否暴露新的、独立的金额或成员归属错误。
6. 如果 Provider 仍偶发 malformed JSON，应保留原生 Tool 协议边界和脱敏诊断；不要
   把坏 JSON 猜测修复后提升为可执行参数。
7. 如果后续确需提高重试次数、拆分八维生成或改变因素字段结构，必须作为新方案重新取得
   用户确认，不得混入本次最小修复。

## 10. 本轮实际改动文件

### 10.1 业务代码

- `business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py`
  - 删除每维因素类型必须等于完整枚举集合的过严 Validator；
  - 保留至少一个因素、因素类型、维度引用和目标加总约束；
  - 增加详细中文注释，说明 `CoverageAdjustmentFactor`、
    `CoverageDimensionAllocationDraft`、`CoverageAdjustmentFactorKind` 与
    `_allocation_handler` 的职责边界；
  - 同步 Tool Schema 描述、Skill 描述和 Workflow Prompt；
  - Task、Skill 和 Prompt 直接升级为 V5。

### 10.2 当前说明文档

- `AGENTS.md`
- `README.md`
- `business/README.md`
- `business/src/business_platform/verticals/insurance/README.md`

这些文档统一说明 V5 的单平衡档、V4 冲突恢复继承关系和“主观因素和/或客观因素”
口径。

### 10.3 进度和历史交接文档

- 新增本文档：
  `INSURANCE_PLAN_ALLOCATION_FACTOR_VALIDATION_PROGRESS.md`
- 更新：
  - `INSURANCE_PLAN_ADJUSTABLE_TARGET_ALLOCATION_PROGRESS.md`
  - `INSURANCE_PLAN_PROFILE_REVIEW_CONFLICT_RECOVERY_PROGRESS.md`
  - `INSURANCE_PLAN_RECOMMENDATION_PROGRESS.md`

历史文档继续保留旧版本当时的故障与实施记录，只更新当前版本说明和 V5 交接入口。

没有添加或修改测试代码。

## 11. 已知限制

1. 本轮按用户要求没有执行运行时验证，因此只能确认源码语法、静态规则和文本约束一致，
   不能声称整个保险方案流程已经实际跑通。
2. 放宽 Validator 可以避免日志中第二次合法 Tool Call 因 4 个因素组合错误被丢弃，
   但不能保证下一次模型生成的全部金额、成员归属、优先级和预算都满足 Handler 约束。
3. `max_tokens=384000` 只是 Provider 单次输出上限，不保证 Tool arguments JSON 一定
   合法。本轮没有改变协议重试或坏 JSON 的可信边界。
4. 当前仍要求一次 Tool Call 提交完整八维平衡档；这是用户确认的最小复杂度方案。
5. V5 不兼容 V4 及更早任务。旧任务必须保持历史状态，不能用 V5 Schema 恢复。
6. 当前工作区包含大量用户已有修改，且 `plan_recommendation/` 是未跟踪目录；接手者
   不得用清理或重置命令处理这些文件。
