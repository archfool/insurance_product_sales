# 保险方案推荐 V7 产品组合 Review 完整展示：工作进度与交接

> 当前状态：已完成——V7 产品明细展示、说明同步和非测试静态复核均已完成
>
> 创建及最后更新：2026-07-30

## 1. 文档目的

本文档记录保险方案推荐【阶段 4－保费试算】的产品组合 Review 展示改造。它既是实施
清单，也是任务突然中断后的交接入口。新手开发者阅读本文后，应能够理解：

- “平衡档产品方案总览”究竟由哪个阶段产生；
- 为什么当前对话只显示“18 款”，却没有逐项显示产品名称；
- 产品明细已经保存在哪个结构中；
- 本轮采用什么最小改法把真实产品组合完整交给 Lead Agent；
- 哪些代码已经修改、哪些步骤尚未完成；
- 如何在不恢复旧版本兼容、不触碰测试的前提下继续工作。

用户明确要求：

1. 工作进度和交接文档必须随每个步骤更新；
2. 不添加或修改测试代码；
3. 不运行测试；
4. 不做前后版本兼容；
5. 添加详细中文注释，注释中的代码实体保持原英文名称；
6. 关键模块或类的注释说明作用、缺失后果及协作关系；
7. 用户未确认的设计选择先确认。

## 2. 问题定位

日志明确显示产品方案来自：

```text
step_id=calculate-premiums
step_skill=insurance-plan-calculate-premiums
workflow_version=6
```

因此：

- 【阶段 3－保额分配】只确定维度、成员/家庭责任、目标和计划新增金额；
- 用户接受阶段 3 后，【阶段 4－保费试算】才生成中国平安具体产品、被保险人、保额、
  首年/续期保费、缴费期限和保障期限；
- 对话中的“平衡档产品方案总览”标题是 Lead Agent 对阶段 4 Review 内容的二次排版，
  但它使用的业务数据仍属于阶段 4。

## 3. 当前只显示产品数量的根因

`_premium_calculation_handler` 已经把完整产品保存到：

```text
premium_calculation
└── plan_option
    └── products[]
```

每个 `PingAnProductPremium` 含有：

- `product_name`
- `product_category`
- `insured_member_id`
- `insured_member_name`
- `allocation_line_ids`
- `insured_amount`
- `first_year_premium`
- `renewal_annual_premium`
- `payment_term_years`
- `coverage_term`
- `product_role`
- `pricing_basis`

但是当前 `ReviewRequest.prompt` 中的 `review_summary` 只包含产品数量、保费合计、预算
状态和警告，没有包含 `option.products`。等待 Review 时，
`_insurance_plan_pending_interaction_payload` 有意只投影 `interaction.prompt` 和回答
定位字段，不把完整 `TaskInstance` 与步骤输出再次传给 Lead Agent。

这项投影设计本身没有错误：它避免客户档案、历史消息和大段步骤输出重复进入模型上下文。
真正缺失的是阶段 4 Handler 没有把“用户此刻必须审阅的具体产品明细”编入
`ReviewRequest.prompt`。如果直接放开完整步骤输出，会扩大上下文并形成两份展示事实；
因此本轮不修改投影边界。

## 4. 已确认的最小设计

### 4.1 修改范围

只增强【阶段 4－保费试算】：

- 不修改阶段 3 的职责；
- 不增加工作流节点；
- 不把完整任务快照暴露给 Lead Agent；
- 不改变“中国平安”产品硬约束；
- 不增加新的业务硬校验；
- 产品或分配覆盖不足仍使用 V6 已建立的 `validation_warnings`。

### 4.2 产品明细口径

`_premium_calculation_handler` 使用已经规范化的 `option.products` 确定性生成 Markdown。
产品按档案 `profile.members` 顺序分组，同一成员内保留模型生成并经 Handler 规范化后的
产品顺序。每个产品展示：

- 被保险人；
- 中国平安具体产品名称；
- 产品类别；
- 根据 `allocation_line_ids` 反查出的保障维度与责任；
- 保额或领取目标；
- 首年保费；
- 续期年保费；
- 缴费期限；
- 保障期限；
- 配置作用。

使用 `option.products` 而不是重新让 Lead Agent 总结，可防止产品名称、保费或被保险人
在展示阶段发生漂移。使用 `allocation_line_ids` 反查阶段 3 分配行，可以明确产品真正
承接了哪些维度和责任；如果只看阶段 3 是否存在八维，可能错误显示“八维全部被产品
覆盖”。

### 4.3 维度覆盖口径

每个维度根据“计划新增分配行”和“产品实际引用分配行”的集合关系确定：

- 没有计划新增行：`无需新增产品`；
- 所有计划新增行均被产品引用：`已匹配`；
- 仅部分计划新增行被引用：`部分匹配`；
- 存在计划新增行但没有任何产品引用：`未匹配`。

该状态只用于展示，不改变 V6 的警告化规则。覆盖不足已经由
`_premium_calculation_handler` 写入 `validation_warnings`，不能在展示辅助函数中再次
制造 `ValueError`。

### 4.4 版本策略

本轮改变阶段 4 的持久化 Review Prompt 与用户可见语义。按照仓库的版本化工作流规则，
Task、Skill 和 Prompt 直接升级为 V7；不注册、不迁移、不恢复 V6 或更早定义。该策略
同时满足用户“不做代码前后版本兼容”的要求。

## 5. 模块协作关系

### 5.1 `PremiumCalculationDraft`

`WorkflowAgent` 在阶段 4 提交中国平安产品建议。它负责产品选择和保费估计，不负责生成
最终 Markdown。若让模型同时提交结构化产品和完整展示文本，两份内容可能不一致。

### 5.2 `_premium_calculation_handler`

Handler 校验安全引用、注入真实成员姓名、计算保费合计，并生成
`PremiumCalculationResult`。本轮由它额外根据同一规范化结果生成用户可见产品表。
这样结构化结果和 Review 展示共享同一事实源。

### 5.3 `ReviewRequest.prompt`

这是阶段 4 等待客户接受或修改时的权威展示内容。
`_insurance_plan_pending_interaction_payload` 会把它交给 Lead Agent。若这里仍只有产品
数量，Lead Agent 无法从精简投影中恢复产品名称；若这里包含完整明细，就不需要扩大
Tool 结果边界。

### 5.4 `_insurance_plan_pending_interaction_payload`

本轮不修改该函数。它继续只暴露定位键、`prompt`、`risk` 和 Review 回答协议，从而避免
完整任务输出重复进入上下文。产品明细作为 `prompt` 的必要用户内容自然通过该边界。

## 6. 分步实施清单

### 步骤 1：复核数据链路并建立交接文档

状态：**已完成**

已完成：

- 使用日志确认用户看到的产品总览属于 `calculate-premiums`；
- 确认具体产品已经存在于 `PremiumCalculationResult.plan_option.products`；
- 确认当前 `review_summary` 只有 `product_count`，没有产品列表；
- 确认等待 Review 的适配层只投影 `interaction.prompt`；
- 确认最小修复应位于 `_premium_calculation_handler`；
- 确认当前工作区已有大量用户改动和未跟踪文件，不得清理或覆盖；
- 创建本文档。

### 步骤 2：实现产品组合明细与真实维度覆盖摘要

状态：**已完成**

已完成：

- 增加 `_markdown_table_cell`，统一转义模型文本中的竖线与换行，防止产品名称或责任
  说明破坏 Markdown 表格；
- 增加 `_format_cny_amount`，统一用千分位和必要小数展示人民币金额；
- 增加 `_premium_review_prompt`，使用规范化后的 `PremiumPlanOption`、真实档案成员和
  阶段 3 `tier_lines` 生成客户 Review Markdown；
- 产品按 `profile.members` 顺序分组，同一成员内保留 Handler 规范化后的顺序；
- 每款产品展示具体名称、类别、真实关联维度/责任、保额、首年/续期保费、缴费/保障期
  和配置作用；
- 根据计划新增 `line_id` 与产品实际引用 `line_id` 的集合关系，逐维生成“无需新增
  产品、已匹配、部分匹配、未匹配”；
- 产品无关联行、覆盖不足等情况继续由现有 `validation_warnings` 表达，没有增加新的
  `ValueError`；
- 新增的关键函数均包含中文注释，并说明与结构化结果、Review 投影的协作关系及缺失
  后果。

### 步骤 3：更新阶段 4 Review Prompt

状态：**已完成**

已完成：

- `_premium_calculation_handler` 不再把只有 `product_count` 的 JSON 摘要作为
  `ReviewRequest.prompt`；
- Handler 使用 `_premium_review_prompt` 输出按成员分组的具体产品明细、真实维度覆盖、
  首年/续期/现有/家庭合计保费、预算比较口径和全部警告；
- Prompt 明确写入“必须逐项完整展示，不得只展示产品数量、保费合计或八维概括”；
- 保留 accept/revise 协议，revise 仍回到阶段 3 重新分配并试算；
- `ReviewRequest.risk` 已改为提醒逐项核对产品、被保险人、保额、保费、保障期限和警告。

### 步骤 4：升级 V7 并同步说明文档

状态：**已完成**

已完成：

- `PLAN_RECOMMENDATION_TASK_VERSION`、`PLAN_RECOMMENDATION_SKILL_VERSION` 和
  `WorkflowAgentDefinition.prompt_version` 已直接升级为 `7`；
- 没有注册 V6 或更早定义，也没有增加旧任务 payload 的解析、迁移或恢复分支；
- 阶段 4 Skill description 已明确 Review 必须逐项展示具体产品、被保险人、关联
  维度/责任、保额、保费和期限；
- 阶段 4 DAG description 已同步“生成并逐项展示”；
- `AGENTS.md`、根 `README.md`、`business/README.md` 和保险领域 README 已说明 V7
  产品明细与真实覆盖口径；
- V6 交接文档及四份历史进度入口已增加 V7 当前接手指引，历史正文仍保留原版本事实。

### 步骤 5：非测试静态检查和最终交接

状态：**已完成**

已完成：

- 使用仓库已有 `backend/.venv/bin/ruff` 格式化
  `plan_recommendation/workflow.py`；
- Ruff 单文件检查通过：`All checks passed!`；
- Python AST 只读解析通过；
- 使用 `rg` 确认 Task、Skill、Prompt 均为 V7，当前主说明不存在仍把 V6 写成运行版本
  的内容；
- 确认旧的仅含 `product_count` 的 `review_summary` 和“平衡档保费与警告摘要”运行
  代码已经删除；
- 使用 `git diff --check` 检查本轮已跟踪说明文件；
- 使用 `awk` 检查未跟踪业务源码和进度文档的行尾空白；
- 没有添加、修改或运行任何测试。

## 7. 当前完成情况

已经完成：

- 根因分析；
- 最小设计确认；
- 版本策略确认；
- 工作区保护检查；
- 交接文档；
- 产品 Markdown 安全格式化；
- 按成员分组的完整产品明细；
- 基于产品真实引用的八维覆盖状态；
- 阶段 4 完整 Review Prompt。
- Task、Skill 和 Prompt V7；
- 主说明文档和历史交接入口同步；
- formatter、Ruff、AST、版本/旧引用检索和差异静态复核。

还要完成：

- 本轮代码没有未完成项；
- 要让运行中的系统加载 V7，需要由运行人员重启 Gateway/后端并创建新的 V7 方案推荐
  任务。按用户要求，本轮没有启动服务或执行 Workflow。

## 8. 中断交接方法

本轮实现已经完成。后续接手者应按以下顺序部署或定位新问题：

1. 从本文第 4 节了解已确认设计，不要重新引入阶段 3 产品选择；
2. 查看第 9 节的实际修改文件和第 10 节的静态复核记录；
3. 首先查看 `git status --short`，不得清理用户已有改动；
4. 重启 Gateway/后端，使进程注册 Task/Skill V7；
5. 创建新的 V7 方案推荐任务；V6 或更早任务没有兼容定义，不能使用 V7 Schema 恢复；
6. 在阶段 4 检查 `interaction.prompt` 是否包含每个成员的产品表、八维真实覆盖表、保费
   汇总和警告；
7. 如需继续修改，先更新本文档；不要触碰测试或运行测试，除非用户之后明确改变要求。

## 9. 实际修改文件

### 9.1 业务实现

- `business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py`
  - 新增 `_markdown_table_cell`；
  - 新增 `_format_cny_amount`；
  - 新增 `_premium_review_prompt`；
  - `_premium_calculation_handler` 改为使用完整产品 Review Prompt；
  - Task、Skill、Prompt 升级为 V7；
  - 阶段 4 Skill/DAG 描述同步逐项产品展示。

### 9.2 当前说明

- `AGENTS.md`
- `README.md`
- `business/README.md`
- `business/src/business_platform/verticals/insurance/README.md`
- `business/docs/work-progress/INSURANCE_PLAN_PREMIUM_PRODUCT_REVIEW_DISPLAY_PROGRESS.md`

### 9.3 历史交接入口

- `INSURANCE_PLAN_V6_BUSINESS_RULE_RELAXATION_PROGRESS.md`
- `INSURANCE_PLAN_RECOMMENDATION_PROGRESS.md`
- `INSURANCE_PLAN_PROFILE_REVIEW_CONFLICT_RECOVERY_PROGRESS.md`
- `INSURANCE_PLAN_ALLOCATION_FACTOR_VALIDATION_PROGRESS.md`
- `INSURANCE_PLAN_ADJUSTABLE_TARGET_ALLOCATION_PROGRESS.md`

历史正文保留当时事实，只在顶部增加 V7 当前状态和新接手入口。

## 10. 非测试静态复核记录

执行过：

```text
backend/.venv/bin/ruff format \
  business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py

backend/.venv/bin/ruff check \
  business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py

python3 -c "<使用 ast.parse 解析 workflow.py>"

rg "<V7 版本、旧产品摘要和当前文档版本引用>" <本轮文件>

git diff --check -- <本轮已跟踪说明文件>

awk "<检查行尾空白>" <本轮未跟踪源码和进度文档>
```

结果：

- Ruff：通过；
- AST：通过；
- V7 Task/Skill/Prompt：均已确认；
- 旧运行摘要：已删除；
- 差异和行尾空白：通过；
- 测试：按用户要求未运行。

## 11. 已知边界

- V7 是直接版本升级，不支持恢复 V6 或更早任务；
- 当前仍只生成一个 `balanced` 平衡档；
- 产品仍只能是“中国平安”；
- 产品明细来自阶段 4 Workflow Model 已生成并经 Handler 规范化的结果，不查询产品库；
- 产品表可能较长，例如 18 款产品会逐项展示，这是本轮用户明确要求，不应再次压缩为
  产品数量；
- 等待 Review 的 Tool 投影仍只传 `interaction.prompt`，因此本轮没有扩大完整任务数据
  的模型可见范围；
- 本轮没有运行真实 Workflow；服务加载和 Lead Agent 是否逐字保留完整 Markdown，需要
  重启后用新的 V7 任务观察。
