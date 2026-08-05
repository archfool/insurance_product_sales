# 保险方案推荐 V6 业务规则精简：工作进度与交接

> 当前状态：已完成——V6 代码、Prompt、说明文档和非测试静态复核均已完成
>
> 最后更新：2026-07-30
>
> 后续版本提示：当前运行源码已经升级为 V7。V7 没有恢复本文件删除的业务硬规则，
> 只完善阶段 4 具体产品组合和真实覆盖状态的 Review 展示。当前接手入口见
> `INSURANCE_PLAN_PREMIUM_PRODUCT_REVIEW_DISPLAY_PROGRESS.md`。

## 1. 文档目的

本文档记录保险方案推荐 V6 对严格业务规则的整体精简。它同时承担实施清单和中断交接
入口的作用，确保新手开发者可以仅凭本文档理解：

- 为什么当前 Workflow 会把“方案不够理想”错误处理成终态失败；
- 哪些规则已经由用户确认删除、改为警告或继续保留；
- 本轮要修改哪些输入模型、Handler、持久化结果和说明文档；
- 每一步已经完成什么、还要做什么；
- 哪些实现细节尚未确认，确认前为什么不能开始业务代码修改；
- 修改后如何区分真正的数据安全错误和可由客户 Review 决定的业务偏差。

用户明确要求：

1. 写并持续更新本交接文档；
2. 不添加或修改测试代码；
3. 不运行任何测试；
4. 不做前后版本兼容；
5. 代码实体在中文注释中保持原英文名称；
6. 模块和关键类的注释要说明作用、缺失后果以及与其它模块的协作关系；
7. 未明确的设计选择必须先确认；
8. 保费产品继续硬性限制为“中国平安”。

## 2. 最新故障与直接根因

失败任务：

- `task_id=a1c5f26c-2b67-4943-932a-2c2e1b7860e0`
- 运行时版本：V4
- 步骤：`allocate-coverage`
- Tool Call：成功解析，`invalid_tool_call_count=0`
- Handler 错误：

```text
tier balanced does not allocate any member-bound responsibility
to key insured members: sunjiajia, sunyiyi
```

`CoverageAllocationDraft.key_insured_member_ids` 中包含两个孩子，但模型把教育金等方案
表达成非成员级责任，因此 `_allocation_handler` 计算出的 `tier_member_ids` 不包含这
两个 ID。代码随后把这种“重点标记与分配表达不一致”当作终态错误。

该错误不能证明预算不足。即使增加一条金额为零的成员级分配行，旧规则也会通过，因此
Agent 对用户解释的“预算不足导致孩子没有保障”属于没有日志证据的推断。

当前源码已经是 V5，但 V5 仍保留这条 `missing_key_members` 规则；所以仅重启并创建
V5 任务不能解决该问题。V6 必须删除这项业务硬失败。

## 3. 总体设计原则

V6 使用以下统一边界：

> 只有数据无法安全解析、引用对象不存在、金额本身非法或档案写入可能破坏身份/并发
> 安全时才终止；方案偏好、覆盖程度、预算匹配和说明完整度只写入
> `validation_warnings`，交给客户 Review。

业务建议不再通过 `raise ValueError` 冒充数据损坏。Handler 应尽可能：

- 从最小可信输入计算派生字段；
- 对缺失维度、缺失说明和不完整覆盖生成可持久化的默认结果；
- 把偏差写成包含维度、成员、期望和实际信息的警告；
- 继续生成 Review，让客户决定是否修改。

## 4. 用户已经确认的规则调整

### 4.1 继续硬性阻断

- JSON、字段类型或必要对象完全无法解析；
- 金额为负数；
- 预算最低值高于最高值；
- 引用不存在的客户、成员或分配行 ID；
- 会造成引用歧义的核心 ID 重复；
- 修改 `customer_id`、`field_evidence` 等受保护档案字段；
- 未经用户确认的档案并发版本覆盖；
- 必需上游步骤没有任何可读取结果；
- 产品 `insurer` 不是“中国平安”。

### 4.2 删除冗余字段或硬规则

- 删除 `key_insured_member_ids` 至少一人的要求；
- 删除“每个重点成员必须至少有一条成员级责任”；
- 删除 `priority_sequence`，由 Handler 使用 `priority_order` 排序；
- 删除 `priority_order` 必须从 1 连续编号的要求；
- 删除单方案中冗余的 `recommended_plan_label`；
- 模型不再重复填写成员姓名，由 Handler 根据 `member_id` 注入；
- 模型不再重复填写可以由分配行计算的维度目标合计。

### 4.3 改为 `validation_warnings`

- 已有保费超过客户最高预算；
- 档案已有保障与有效保单不一致；
- 保单类别存在多维歧义或缺少保额；
- 逐成员已有保障没有完整还原家庭总额；
- 某成员没有得到成员级保障；
- 某个八维保障维度没有模型分配行；
- 计划新增金额超过当前计算缺口；
- 预计保费或实际保费超过最高预算；
- 产品没有完整覆盖全部计划新增分配行；
- 产品引用没有新增金额的分配行；
- 产品被保险人与成员级分配行不一致；
- 理赔说明没有覆盖全部产品和被保险人；
- 调整因素、解释或最终报告文案缺失。

### 4.4 继续保留但改变执行位置

- 已有保障仍是客观事实，不能由模型随意改写；
- 八维档案目标仍是比较基线，不恢复与档案目标相等的旧规则；
- 现有保障、缺口、超额、剩余缺口和预算状态尽量由 Handler 计算；
- 不认识的成员 ID 或分配行 ID 继续失败，因为系统无法安全判断它指向谁；
- 中国平安限制继续由 `Literal["中国平安"]` 承担。

## 5. 当前代码中的主要严格规则

### 5.1 `ExistingCoverageConfirmation`

当前要求五个成员绑定维度逐成员合计严格等于家庭总额。该规则导致成员归属资料不完整时
无法继续。V6 将成员金额改为可选事实：重复或未知成员仍失败，其余差额变成警告。

### 5.2 `CoverageAllocationLineDraft`

当前同时要求 `allocation_scope` 和 `member_id` 自洽，并限制哪些维度可以使用
`household`。这两项表达同一事实，且会阻止教育金等资金目标关联具体孩子。V6 计划只
保留可选 `member_id`，由 Handler 派生展示用 scope。

### 5.3 `CoverageDimensionAllocationDraft`

当前模型同时提交 `adjusted_target_amount` 和所有行的 `allocated_target_amount`，
再由 Validator 检查两者严格相等。V6 计划让 Handler 直接从行金额求和，避免模型重复
提交同一事实。

### 5.4 `CoverageTierAllocationDraft`

当前要求恰好八维、每维至少一行、完整 `priority_sequence`、连续
`priority_order`，并要求两个优先级表示完全一致。V6 将允许缺失维度并由 Handler 补空，
删除 `priority_sequence` 和连续编号要求。

### 5.5 `_allocation_handler`

当前包含家庭/成员已有保障严格相等、重点成员必须得到责任、逐行新增不得超过缺口、预计
预算不得超上限等终态错误。V6 只保留未知引用等无法解释的数据错误，其余进入
`validation_warnings`。

### 5.6 `_premium_calculation_handler`

当前产品必须精确覆盖所有新增分配行，且最终保费必须在最高预算内。V6 对已知引用做
确定性计算，把覆盖不足、成员不匹配和预算超限写成警告；未知 ID 继续失败。

### 5.7 `_claims_verification_handler` 与最终文案

当前理赔说明必须与产品/被保险人集合完全相等，多项说明字段必须非空。V6 将缺失说明
改为默认值或警告，不再终止任务。

## 6. 代码模块协作关系

### 6.1 LLM Draft Model

`CoverageAllocationDraft`、`PremiumCalculationDraft` 和理赔/最终说明模型只应接收
确实需要 Workflow Model 判断的内容。如果模型还要复制姓名、合计、顺序和派生状态，
Tool JSON 会变长，而且相同事实之间容易出现微小差异。

V6 将从 Draft 中删除可计算的重复字段。缺少这层精简，即使把 Validator 改成警告，
模型仍会持续输出相互矛盾的数据，Handler 只能选择其中一份作为真相。

### 6.2 Deterministic Handler

`_allocation_handler` 和 `_premium_calculation_handler` 负责读取已确认档案、预算和
已有保障，计算派生金额、填充姓名并生成 `validation_warnings`。Handler 不负责决定
客户偏好，但负责保证引用安全和计算口径一致。

如果没有 Handler 的确定性计算，仅仅删除全部校验会让错误金额进入后续保费、理赔和
最终报告；V6 的目的不是“什么都不检查”，而是“减少模型必须同时满足的重复规则”。

### 6.3 Review 与下游阶段

`CoverageAllocationTable`、`PremiumCalculationResult` 和 `ClaimsVerification` 会携带
`validation_warnings`。Review Prompt 必须展示警告，客户可接受或 revise。最终报告也
要保留这些警告，不能在下游静默丢失。

### 6.4 档案安全与并发控制

V4 引入并由 V5 保留的档案 Review 路由、受保护字段和三方合并不属于保险偏好规则。
这些边界防止错误写库和并发覆盖，V6 必须原样保留。

## 7. 实施前尚需确认的三项细节

以下三项已经由用户确认，实施时按推荐方案执行，不再保留其它分支。

### 7.1 已有保障采用维度级还是继续行级

推荐：模型不再提交 `allocated_existing_amount`；持久化结果只在
`CoverageDimensionAllocation.recognized_existing_amount` 保存家庭维度总额。
`CoverageAllocationLine` 不再保存行级已有、行级缺口和行级剩余缺口；维度缺口统一按：

```text
max(adjusted_target_amount - recognized_existing_amount, 0)
```

计算。

原因：成员已有金额已经允许不完整，如果继续把家庭总额强行分配到具体行，系统必须猜测
未知归属，反而引入新的业务规则。

### 7.2 调整因素完全可选

推荐：`adjustment_factors` 改为默认空列表，`adjustment_reason` 缺失时使用“未说明调整
理由”，并产生警告。因素存在时仍使用 `CoverageAdjustmentFactorKind` 分类。

原因：这样才能落实“说明缺失不终止任务”，同时保留已有因素的审计结构。

### 7.3 删除 `allocation_scope`

推荐：从 Draft 删除 `allocation_scope`，只保留可选 `member_id`；Handler 按
`member_id is None` 派生 `household`，否则派生 `member`。所有八维都允许两种表达。

原因：同时让模型填写 scope 和 member ID 是重复事实，也是当前维度白名单错误的来源。

## 8. 分步工作清单

### 步骤 1：审计现状并建立交接文档

状态：**已完成**

已完成：

- 对照最新日志定位 `missing_key_members`；
- 确认本次是 V4 Handler 业务错误，不是 Tool JSON 或长度错误；
- 确认相同规则在 V5 中仍存在；
- 枚举 V5 的 51 处显式 `raise ValueError`、7 个 Model Validator 及主要字段约束；
- 按用户确认的表格整理保留、删除和警告边界；
- 创建本文档；
- 识别三项表格未完全定义的持久化结构选择。

### 步骤 2：确认三项数据结构选择

状态：**已完成**

确认结果：

- 已有保障改为维度级口径，不再分摊到具体分配行；
- `adjustment_factors` 完全可选，缺失时使用默认说明并产生警告；
- 删除 Draft 中的 `allocation_scope`，由可选 `member_id` 派生展示 scope。

### 步骤 3：精简预算和已有保障规则

状态：**已完成**

已完成：

- `_premium_budget_handler` 在已有保费超过最高预算时不再返回 `InputRequest`，而是
  输出 `confirmed_with_warnings`；
- 有效保单缺少年度保费时增加预算口径警告；
- `ExistingCoverageConfirmation` 只硬性禁止重复 `member_id`，不再要求逐成员合计
  严格等于家庭总额；
- `_existing_coverage_handler` 不再因档案/保单差异、歧义类别、缺失保额或保单列表
  未知而暂停；
- 没有客户覆盖确认时默认使用已经过档案 Review 的八维家庭金额；
- 客户主动提交确认时继续使用确认家庭金额，但逐成员差额只写警告；
- 未知成员 ID 继续失败；
- 自动推导的 `member_amounts` 只保留有无歧义非零保单金额的成员，不再为所有成员补零；
- 预算和已有保障输出都增加 `validation_warnings`。

### 步骤 4：精简保额分配 Schema 和 Handler

状态：**已完成**

已完成：

- `CoverageAllocationLineDraft` 已删除 `allocation_scope` 和
  `allocated_existing_amount`，成员 ID 改为全维度可选；
- 险种、责任、目的、理由和优先级提供可执行默认值；
- `CoverageDimensionAllocationDraft` 已删除模型填写的 `adjusted_target_amount`，
  `lines` 与 `adjustment_factors` 允许为空；
- `CoverageTierAllocationDraft` 不再要求恰好八维、`priority_sequence` 或连续
  `priority_order`，但重复维度和重复 `line_id` 仍失败；
- `key_insured_member_ids` 允许为空；
- `_allocation_handler` 从分配行汇总调整后目标，并在维度级读取家庭已有保障；
- 行级结果不再保存已有保障、缺口、超额和剩余缺口，避免猜测成员归属；
- 缺失维度补为空方案；
- 因素/理由缺失、成员未覆盖、重点成员未覆盖、计划新增超缺口和预计预算超限全部改为
  `validation_warnings`；
- 未知成员、重复核心 ID、缺失必需上游结果继续失败；
- `CoverageAllocationTable` 持久化并在 Review 展示全部警告。

### 步骤 5：精简保费产品规则

状态：**已完成**

已完成：

- 新增 `PingAnProductPremiumDraft`，继续以 `Literal["中国平安"]` 硬性限制产品品牌；
- Draft 只提交 `insured_member_id`，`PingAnProductPremium` 的成员姓名由 Handler
  根据档案注入；
- `PremiumCalculationDraft` 改为单个 `plan`，删除 `plan_options` 和
  `recommended_plan_label`；
- 产品行重复引用由 Handler 去重并警告；
- 无新增行引用、产品无关联行、成员不匹配、零保额、覆盖不足和实际预算超限改为警告；
- 未知成员 ID、未知分配行 ID 和非中国平安产品继续失败；
- `PremiumCalculationResult` 改为单个 `plan_option` 并持久化
  `validation_warnings`；
- 保费 Review 展示警告，不再因业务偏差终止任务。

### 步骤 6：精简理赔和最终报告规则

状态：**已完成**

已完成：

- `ProductClaimExplanation` 只保留产品/成员关联字段必填，其它理赔说明允许默认值；
- `ClaimsVerification` 的核保结果和整体摘要允许缺省，并增加
  `validation_warnings`；
- `_claims_verification_handler` 不再要求产品/成员集合严格相等；
- 缺失说明、多余说明、重复说明和缺少核保结果改为警告；
- `FinalPlanNarrative` 的全部说明字段提供明确默认值，实施步骤允许为空；
- `_final_report_handler` 汇总预算、已有保障、保额、保费和理赔的全部警告并稳定
  去重；
- 最终输出即使文案不完整，也会保留结构化结果和 `validation_warnings`。

### 步骤 7：升级 V6、同步文档和静态复核

状态：**已完成**

已完成：

- `PLAN_RECOMMENDATION_TASK_VERSION`、`PLAN_RECOMMENDATION_SKILL_VERSION` 和
  `WorkflowAgentDefinition.prompt_version` 已直接升级为 `6`；
- 没有注册 V5 或更早兼容定义，也没有增加旧 payload 的解析或迁移分支；
- 全部 Skill description 和 system prompt 已删除“完整八维、已有保障逐行严格相等、
  每个成员必须覆盖、产品精确覆盖、预算不得超限、理赔逐项齐全”等旧指令；
- Prompt 已明确模型不要复制由 Handler 计算的合计、姓名、scope 和已有保障分摊，
  业务不完整时无需编造信息规避校验；
- 保留 `PingAnProductPremiumDraft.insurer: Literal["中国平安"]` 与
  `PingAnProductPremium.insurer: Literal["中国平安"]` 两层品牌硬约束；
- `AGENTS.md`、根 `README.md`、`business/README.md`、保险领域 README 和四份历史
  进度入口已同步 V6 当前口径；
- 使用项目已有 `backend/.venv/bin/ruff` 完成格式化和单文件静态检查；
- 使用 Python AST 只读解析确认语法有效；
- 使用 `rg` 确认旧 Draft 字段只存在于解释“已删除”的历史注释中，不存在运行时引用；
- 使用 `git diff --check` 确认本轮文件没有空白符错误；
- 严格遵守用户要求，没有添加、修改或运行任何测试。

## 9. 当前已完成与剩余工作

已经完成：

- 故障诊断；
- 严格规则审计；
- 用户确认范围整理；
- 交接文档；
- 三项未明确选择识别；
- 三项数据结构选择确认；
- 预算和已有保障规则精简；
- 保额分配 Schema 与 Handler 精简；
- 保费产品 Schema 与 Handler 精简；
- 理赔与最终报告规则精简。
- Task、Skill 与 Prompt V6 升级；
- 主说明文档与历史交接入口同步；
- formatter、Ruff、AST、引用检索和差异静态复核。

还要完成：

- 本轮代码工作没有未完成项；
- 修改要在运行中的系统生效，需要由部署/运行人员重启 Gateway/后端，并新建 V6
  方案推荐任务。按用户要求，本轮没有启动服务或执行 Workflow。

## 10. 中断交接方法

本轮实现已经完成。后续接手者应按以下顺序继续部署或定位新问题：

1. 阅读第 3～8 节，三项数据结构选择已经确认，不要恢复已经删除的重复字段或硬规则；
2. 查看第 11 节的实际修改文件和静态复核结果；
3. 查看 `git status --short`，不得清理当前大量用户改动；
4. 重启 Gateway/后端，让进程重新注册 Task/Skill V6；
5. 创建全新的方案推荐任务。V5 或更早任务没有兼容定义，不能用 V6 Schema 恢复；
6. 若新任务失败，先按日志区分 Tool JSON/Schema 错误、未知引用硬失败和
   `validation_warnings`。警告不应进入 `WorkflowEngine step failure`；
7. 如需继续修改，完成一个步骤后立即更新本文档，并继续遵守“不触碰测试文件、不运行
   测试”的本轮限制，除非用户之后明确改变要求。

## 11. 实际修改文件

### 11.1 业务实现

- `business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py`
  - Task、Skill、Prompt V6；
  - 预算与已有保障警告化；
  - 保额 Draft/结果拆分与维度级确定性计算；
  - 中国平安单方案保费 Draft/结果拆分；
  - 理赔与最终报告缺失警告；
  - 各阶段 `validation_warnings` 贯通。

### 11.2 当前说明文档

- `AGENTS.md`
- `README.md`
- `business/README.md`
- `business/src/business_platform/verticals/insurance/README.md`
- `business/docs/work-progress/INSURANCE_PLAN_V6_BUSINESS_RULE_RELAXATION_PROGRESS.md`

### 11.3 历史交接入口

以下文档的历史正文没有改写，仅在顶部增加 V6 当前状态和新交接入口，避免接手者误把
V5 当成当前运行规则：

- `INSURANCE_PLAN_RECOMMENDATION_PROGRESS.md`
- `INSURANCE_PLAN_ADJUSTABLE_TARGET_ALLOCATION_PROGRESS.md`
- `INSURANCE_PLAN_PROFILE_REVIEW_CONFLICT_RECOVERY_PROGRESS.md`
- `INSURANCE_PLAN_ALLOCATION_FACTOR_VALIDATION_PROGRESS.md`

## 12. 非测试静态复核记录

执行过：

```text
backend/.venv/bin/ruff format \
  business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py

backend/.venv/bin/ruff check \
  business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py

python3 -c "<使用 ast.parse 解析 workflow.py>"

rg "<旧字段和旧版本引用>" workflow.py

git diff --check -- <本轮实现和说明文件>
```

结果：

- Ruff：`All checks passed!`
- AST：解析通过；
- 旧字段检索：`allocated_existing_amount`、`priority_sequence`、
  `plan_options`、`recommended_plan_label` 等只出现在说明它们已被 V6 删除的注释中，
  没有运行时字段访问；
- 中国平安硬约束仍同时存在于 Draft 和持久化产品模型；
- `git diff --check`：通过；
- 测试：按用户要求未运行。

第一次尝试使用 `uv run --project business ruff format` 时，沙箱禁止访问用户全局
`~/.cache/uv`，所以没有执行格式化。随后改用仓库已有的
`backend/.venv/bin/ruff` 成功完成同一静态工作；该权限问题不影响业务代码。

## 13. 已知边界

- V6 是破坏性 Schema 升级，不支持 V5 及更早任务恢复，这是用户明确要求；
- 当前仍只生成一个 `balanced` 平衡档，后续阶段也只消费这一档；
- 产品仍只能是“中国平安”，其它品牌会在 Pydantic Schema 阶段失败；
- 未知客户、成员或分配行 ID 仍硬失败，因为 Handler 无法安全推断引用对象；
- 缺失维度会把该维度的调整后目标按分配行合计计算为零，并明确警告；系统不会擅自复制
  档案目标或虚构分配行；
- 本轮没有运行端到端任务，真实模型输出和运行服务加载情况需要重启后通过新建 V6 任务
  观察。
