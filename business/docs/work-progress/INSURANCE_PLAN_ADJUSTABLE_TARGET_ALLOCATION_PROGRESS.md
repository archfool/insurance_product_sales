# 保险方案推荐“可调整目标与成员级分配”改造进度与交接

> 创建日期：2026-07-30
> 当前状态：历史改造已完成；当前运行源码已由后续工作升级为 V7
> 工作目录：`business/src/business_platform/verticals/insurance/plan_recommendation/`
>
> V6 已进一步删除行级已有保障分摊、必填调整因素及多项业务硬失败；V7 原样保留这些
> 规则，只完善产品 Review 展示。当前接手步骤以
> `INSURANCE_PLAN_PREMIUM_PRODUCT_REVIEW_DISPLAY_PROGRESS.md` 为准；本文后续
> V3/V4/V5 内容保留为历史决策记录。

## 1. 文档用途

本文档持续记录保险方案推荐工作流中“档案目标金额与方案推荐金额冲突”的改造进度。
它既是实施清单，也是任务被中断后的交接入口。每完成一个步骤，必须先更新本文档中的
状态、实际改动、遗留问题和下一步，再继续后续工作。

接手者应先阅读本文档，再阅读：

- `business/src/business_platform/verticals/insurance/models.py`
- `business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py`
- `business/src/business_platform/verticals/insurance/service.py`
- `business/src/business_platform/integrations/deerflow/tools.py`
- `business/src/business_platform/verticals/insurance/README.md`
- `business/docs/work-progress/INSURANCE_PLAN_RECOMMENDATION_PROGRESS.md`

本次工作区在开始前已有大量用户修改和未跟踪文件。接手者不得清理、重置、覆盖或提交
与本任务无关的内容。

## 2. 问题背景

方案推荐的 `allocate-coverage` 步骤由 Workflow Model 生成成员、险种和责任级分配行。
旧 Handler 把档案八维 `coverage_needs` 当作不可改变的硬约束，逐维要求：

```text
Σ line.recommended_amount == profile.target_amount
Σ line.existing_amount    == profile.existing_amount
Σ line.coverage_gap       == profile.gap_amount
Σ line.new_amount         <= profile.gap_amount
```

实际运行中，模型基于最新收入、负债、预算、家庭成员和已有保障重新调整方案后，
`disease` 维度的分配行推荐金额合计与档案目标不同，Handler 抛出：

```text
disease recommended amount must equal profile target
```

这不是 Tool JSON、超时或单行缺口公式错误，而是业务语义冲突：档案目标应当是方案调整
前的参考基线，方案推荐本身则允许基于主观或客观因素调整目标总额、家庭成员之间的分配、
不同保险之间的分配和实际新增金额。旧代码同时要求模型“推荐”和“不得改变目标”，两项
要求不能稳定同时成立。

## 3. 本次改造目的

本次改造要把“档案参考目标”“本次方案调整后的目标”“成员/险种分配”和“本次计划新增”
拆成语义明确的结构，达到以下目的：

1. 档案目标只作为调整前基线，不再作为方案推荐的相等硬约束。
2. 方案可以根据客户偏好、收入负债、年龄健康、职业、已有保单和保费预算调整目标。
3. 任何目标调整都必须展示原目标、新目标、差额、因素和理由，不能静默改数。
4. 方案内部仍必须数学自洽；取消与档案目标相等，不等于取消全部校验。
5. 已有保障继续作为客观事实处理，不能由模型为了满足目标随意修改。
6. 保费试算、当前唯一平衡档和最终报告统一读取已接受的调整后方案，不能继续引用旧目标。
7. 失败诊断应能说明期望值、实际值和差额，避免只返回无数字的模糊错误。

## 4. 用户已经确认的业务原则

以下原则已经由用户明确确认，实施时不得重新解释成旧行为：

1. 档案中的八维目标总额只是参考目标，可以被主观因素或客观因素调整。
2. 方案推荐就是调整过程，允许调整成员之间、保险之间和目标总额本身。
3. 调整后的方案不要求分配行推荐金额合计等于档案原 `target_amount`。
4. 调整后目标默认只属于本次方案，不自动写回客户档案；未来若需同步，必须有独立明确
   的用户确认动作。
5. 已有保障是客观事实，不允许模型主观调整；档案和有效保单存在差异时应显式提示。
6. 与具体被保险人绑定的疾病、伤残、护理、身故等保障，原则上不允许用一个成员的超额
   保障抵消另一个成员的不足；家庭资金类维度可按各维度规则决定是否共享。
7. 调整后目标允许低于已有保障；此时显示超额保障，新增金额为零，不自动推导退保。
8. 理想目标可以超过预算，但至少需要一套不超过客户最高预算的可执行方案，并展示尚未
   补足的保障。
9. 基础、平衡、充分三个预算档次分别保存完整金额和预算结果，不再只通过保留行 ID
   表达删减关系。
10. 目标调整必须说明至少一个真实存在的主观因素和/或客观因素，以及原目标、调整后
    目标和差额；不要求每个维度必须同时存在两类因素。
11. 这是业务语义和持久化 Schema 的变化；不实现旧任务 payload 的前后版本兼容。
12. 档案与有效保单已有保障不一致时暂停，由客户确认正确值；系统不自动选择一方。
13. 同一份保单金额默认不能重复计入多个维度；只有明确存在相互独立的责任和金额时才
    能分别计入。意外险、终身寿险、增额终身寿险和年金险不能只凭类别自动重复计算。
14. 财富管理、养老储蓄和传承储备允许家庭共享且可以使用家庭级分配行；疾病、医疗、
    伤残、护理和身故必须绑定具体成员，成员之间不能用超额保障相互抵消。
15. 低于保费预算下限但不超过上限的方案仍属于可执行方案，标记为低于计划投入；最高
    预算是硬上限。预算比较继续服从 `includes_existing_policy_premiums`。
16. 三档必须全部生成；基础档必须不超过最高预算，平衡档和充分档允许超出但需展示超出
    金额，最终推荐档必须不超过最高预算。
17. 本次不在方案推荐 Workflow 内写回调整后目标。最终输出同步建议；客户后续明确要求
    时，通过独立客户档案更新流程再次确认和写入。
18. 三档只要求整体计划新增保障和预计保费按基础、平衡、充分递增，不要求八个维度逐项
    递增；某个维度逆向调整时必须在档次说明中解释。
19. 当预算包含已有保费，且已有保费本身已经超过最高预算时暂停方案推荐，要求客户确认
    提高预算或先评估已有保单；系统不伪造预算内方案，也不自动退保。
20. 已有保障满足调整后目标时，允许某档没有任何新增产品，新增保额和新增保费均为零，
    但该档仍需完整展示已有保障、目标和无需新增的理由。
21. 2026-07-30 第二次实跑发现，阶段 3 一次生成三套完整方案会触发 Provider
    `finish_reason=length`，导致 Tool arguments JSON 在末尾被截断。为优先跑通完整流程，
    当前 V3 暂时只生成一个 `balanced` 平衡档；保费、理赔和最终报告也只处理该档。
    本轮不增加 DAG 步骤、不提高工作流复杂度。此前关于三档齐全及三档递增的规则作为
    后续扩展目标保留，但不再是 V3 当前运行约束。

## 5. 用户规定的实施边界

1. 必须维护本文档；每完成一个步骤先更新本文档。
2. 不添加测试代码，不修改测试代码，不运行测试。
3. 不实现代码或持久化 payload 的前后版本兼容。
4. 新增和修改的复杂模块、类、字段及校验必须提供详细中文注释：
   - 注释中提到类名、方法名、属性名等代码实体时保留英文名称；
   - 说明模块或类解决什么问题、缺少它会有什么后果，以及它如何与其它模块配合。
5. 用户没有覆盖、且会改变业务结果的选择，必须先确认，再修改业务代码。
6. 文档、只读检索、Schema 打印和静态代码审查可以进行；禁止用测试执行替代用户确认。

## 6. 目标数据语义

最终模型至少需要明确表达以下概念；具体字段名和嵌套方式在完成剩余业务确认后冻结：

| 概念 | 业务含义 |
| --- | --- |
| 档案基线目标 | 客户档案进入方案推荐时保存的原始八维目标，仅供比较 |
| 方案调整后目标 | 本次方案综合主客观因素后建议达到的目标 |
| 目标调整差额 | 调整后目标减去档案基线目标 |
| 分配目标 | 调整后目标分配到成员、险种和责任后的金额 |
| 已识别已有保障 | 从可信档案和有效保单识别、且不会重复计算的客观保障 |
| 成员/责任缺口 | 对应分配目标扣除该成员/责任已有保障后的非负缺口 |
| 计划新增金额 | 本次具体档次计划配置的新增保障，可小于缺口 |
| 超额保障 | 已有保障超过调整后目标的部分，只展示，不自动建议退保 |

方案必须保留“档案基线 → 调整后目标 → 成员/险种分配 → 平衡档实际新增 → 保费”的可审计
链路。若只删除旧相等校验而不新增该链路，模型仍可能生成内部不一致、无法解释的金额。

## 7. 分步实施计划

### 步骤 1：创建进度与交接文档

状态：**已完成**

已完成：

- 创建本文档；
- 记录问题背景、目的、已确认业务原则和用户规定边界；
- 建立可逐步更新的实施清单。

### 步骤 2：核对现有数据模型和下游依赖，整理剩余业务选择

状态：**已完成**

已完成：

- 核对 `PolicyCategory` 与八维保障的现有映射能力；
- 核对有效保单、档案 `existing_amount` 和成员/责任行之间是否存在确定性来源；
- 核对三个预算档次、保费产品引用和最终报告当前依赖哪些字段；
- 核对家庭成员间不可抵消规则是否需要按维度配置；
- 把仍会改变业务结果的选项以通俗语言提交给用户确认；
- 在用户确认前不修改业务代码。

核对结论：

1. `PolicyCategory` 只有 `life_term`、`life_whole`、`critical_illness`、`medical`、
   `accident`、`annuity` 和 `incremental_life` 七类，无法无歧义地直接映射八个维度：
   - `critical_illness` 可以明确计入疾病；
   - `medical` 可以识别医疗责任，但医疗保障在现有保障检视中按“成员 + 责任集合”
     计算，不适合简单把所有报销限额相加；
   - `accident` 同时可能包含意外身故、伤残和意外医疗，单一 `sum_assured` 无法自动
     判断应计入伤残、身故还是两者；
   - `life_whole`、`incremental_life` 可能同时服务身故、财富管理和传承目的；
   - `annuity` 可能服务养老或财富管理；
   - 当前没有专门的长期护理保单类别。
2. 档案 `coverage_needs.existing_amount` 与保单之间没有交叉校验。现有
   `CustomerProfile.validate_references()` 只确认保单引用已知成员，不证明八维已有金额
   等于有效保单合计。
3. 旧三档结构只有一张 `lines` 表，`CoverageTierAdjustment.retained_line_ids` 仅表示
   每档保留哪些行；它不能表达同一行在三个档次中使用不同金额。
4. `PingAnProductPremium.allocation_line_ids` 当前引用全局行 ID，改成每档完整分配后，
   产品必须同时引用明确档次及该档内部行，避免一个基础版产品错误引用充分版金额。
5. 当前保费预算是否包含已有保费已经由
   `AnnualPremiumBudget.includes_existing_policy_premiums` 明确表达，应继续尊重该字段，
   不需要写死一种预算口径。
6. `within_customer_budget` 当前要求保费同时不低于最低金额且不高于最高金额；用户只明确
   了“至少一套不超过最高预算”，因此低于最低金额是否仍算可执行需要确认。
7. 当前保费阶段只要求至少两套方案，并允许推荐超预算方案；新业务规则需要确认是否要求
   三档齐全，以及最终推荐档是否必须在最高预算内。
8. 当前工作流没有“接受方案后同步新目标回档案”的独立步骤。是否在本次增加该可选入口
   会改变 DAG、副作用和 Review 范围，必须先确认。

### 步骤 3：冻结新业务契约和工作流版本

状态：**已完成**

已完成：

- 用户已确认步骤 2 提出的六项规则，并已写入第 4 节；
- 已确定已有保障冲突时暂停，不由系统猜测；
- 已确定家庭共享维度、预算上下限语义、三档完整性、最终推荐预算约束和档案同步边界；
- 已确定不在本次 Workflow 内增加自动或隐式档案写回。
- 用户已确认三档只要求整体递增、已有保费先行超预算时暂停、零新增产品档次合法；
- 本轮将 `PLAN_RECOMMENDATION_TASK_VERSION` 和
  `PLAN_RECOMMENDATION_SKILL_VERSION` 直接提升到 `"2"`，只注册新定义；不注册 V1，
  不迁移旧 payload，也不增加兼容解析分支；
- 最终金额公式冻结如下：

```text
target_adjustment_amount
    = adjusted_target_amount - baseline_target_amount

Σ tier.dimension.lines.allocated_target_amount
    = tier.dimension.adjusted_target_amount

line.coverage_gap
    = max(line.allocated_target_amount - line.recognized_existing_amount, 0)

line.excess_existing_amount
    = max(line.recognized_existing_amount - line.allocated_target_amount, 0)

line.planned_new_amount
    <= line.coverage_gap
```

- `baseline_target_amount`、档案已有金额和档案缺口只用于对比，不再要求调整后方案与其
  相等；
- 每档保留完整八维和成员/家庭分配。保费产品必须引用同一档次的分配行；
- 本轮聚焦修复方案推荐代码路径，不继续扩大业务规则讨论。若实现中出现纯技术选择，
  采用最小、显式、可审计的实现，不引入新的业务推断。

### 步骤 4：重构保额分配输入输出模型

> 步骤 4 至步骤 8 记录的是已经完成的 V2 三档实现历史。其目标调整、已有保障、成员归属、
> 预算和下游引用规则继续有效；其中“三档齐全、跨档递增”的运行时行为已被步骤 9 的
> V3 单平衡档最小方案取代。

状态：**已完成**

已完成：

- 增加 `CoverageAdjustmentFactorKind` 和 `CoverageAdjustmentFactor`，区分并记录主观、
  客观调整因素及其影响；
- 增加 `CoverageAllocationScope`，明确成员级分配和家庭共同资金分配；
- 用 `CoverageAllocationLineDraft` 替代模型直接输出最终结果的旧方式：
  - `allocated_target_amount` 表示调整后目标在本行的分配；
  - `allocated_existing_amount` 表示已确认客观已有保障在本行的分配；
  - `planned_new_amount` 表示该档计划新增；
  - 缺口、超额和剩余缺口不再由模型填写；
- 增加 `CoverageDimensionAllocationDraft`，允许 `adjusted_target_amount` 不等于档案
  `target_amount`，但严格要求其等于本维度所有 `allocated_target_amount` 之和；
- 增加 `CoverageTierAllocationDraft`，要求每档独立包含完整八维、完整金额、优先顺序和
  数值型预计新增年度保费区间；
- 增加 `CoverageAllocationDraft`，要求基础、平衡、充分三档齐全、所有 `line_id` 全局
  唯一，并按已确认规则校验整体计划新增保障和预计保费区间不递减；
- 将最终持久化结果拆为 `CoverageAllocationLine`、
  `CoverageDimensionAllocation`、`CoverageTierAllocation` 和
  `CoverageAllocationTable`。这些结果由确定性 Handler 注入档案基线、成员事实并计算
  缺口、超额和剩余缺口；
- 删除旧模型 `CoverageTierAdjustment` 及其 `retained_line_ids` 表达；
- 给新增模型和模型可见字段增加了人民币元、分配范围、可加性和下游引用规则的中文说明。

后续衔接：

- Skill 绑定已在步骤 6 切换到 `CoverageAllocationDraft`；
- `_allocation_handler` 及下游保费、理赔和最终报告已在步骤 5 至步骤 7 全部切换到
  V2 字段，当前不存在旧模型的运行时引用。

### 步骤 5：重构确定性校验和已有保障处理

状态：**已完成**

已完成：

- 增加 `_existing_annual_premium_summary`，预算确认和具体产品试算将统一按任务测算日的
  有效保单汇总已知年度保费，并保留保费未知的保单 ID；
- 改造 `_premium_budget_handler`：
  - 尊重 `includes_existing_policy_premiums`；
  - 当预算包含已有保费且已知已有年度保费本身超过最高预算时，通过
    `InputRequest` 暂停；
  - 明确要求客户提高预算或先评估已有保单，不生成虚假预算内方案，也不自动建议退保；
- 增加 `_existing_coverage_handler`：
  - 只把 `critical_illness`、`medical`、`life_term` 作为可直接核对疾病、医疗、身故
    的无歧义类别；
  - 对意外、终身寿、年金、增额终身寿等可能跨维度的类别不做自动分配；
  - 保单列表未知、有效保单保额缺失、无歧义保单合计与档案不一致或存在歧义保单时，
    通过 `ExistingCoverageConfirmation` 暂停并要求客户确认八维金额；
  - 确认金额仅写入当前 Task 输出，不回写 `CustomerProfile`；
- 完整改写 `_allocation_handler`：
  - 删除旧的
    `Σ recommended_amount == profile.target_amount` 硬校验；
  - 档案目标改为 `baseline_profile_target_amount`，并计算
    `target_adjustment_amount = adjusted_target_amount - baseline_profile_target_amount`；
  - 每档逐维要求 `Σ allocated_existing_amount` 等于已确认的客观已有保障；
  - 按每一成员或家庭责任行计算缺口、超额、计划新增和剩余缺口，避免成员间直接抵消；
  - 允许目标低于已有保障，此时计算 `excess_existing_amount`，并限制新增不超过本行缺口；
  - 校验成员引用、重点保障对象和三档内部金额；
  - 基础档预计预算比较上界必须不超过最高预算；低于最低预算只标记，不判失败；
  - 平衡档和充分档可以超预算，并保存预计超出金额；
  - 错误信息包含档次、维度或行、期望值、实际值及差额；
- Review 摘要展示三档的档案基线、调整后目标、差额、已有、计划新增、剩余缺口、超额和
  预算状态。

静态审查后的补强：

- 静态审查发现当前 `ExistingCoverageAmounts` 只有家庭八维总额，仍不足以证明疾病、
  医疗、伤残、护理和身故的已有保障归属于哪位成员。若只校验家庭总额，Workflow Model
  仍可能把丈夫已有重疾保额分配给妻子，违反已确认的“成员绑定维度不得跨成员抵消”。
- 已增加 `ExistingMemberCoverageAmounts` 和
  `ExistingCoverageConfirmation.member_amounts`。成员绑定维度按成员加总必须分别等于
  家庭八维总额中的对应金额；
- 可无歧义的重疾险、医疗险和定期寿险按 `insured_member_id` 自动形成成员快照；伤残、
  护理已有金额无法自动定位成员时也会要求确认；
- `_allocation_handler` 现在除家庭维度总额外，还逐档、逐维、逐成员校验
  `allocated_existing_amount`，从结构上阻止跨成员挪用已有保障；
- 这是对已确认规则的必要落实，没有增加新的业务规则。

### 步骤 6：同步 Workflow 提示、Review 和三档预算方案

状态：**已完成**

已完成：

- 注册 `insurance-plan-confirm-existing-coverage` Skill，并将
  `_existing_coverage_handler` 作为无 LLM 的确定性步骤；
- 在 DAG 中增加 `confirm-existing-coverage`，与预算确认并行位于档案归档之后；
- `allocate-coverage` 现在同时依赖已归档档案、已确认预算和已确认已有保障；
- 保额 Skill 的 `input_model` 已从旧的最终结果模型切换为
  `CoverageAllocationDraft`；
- 更新保额 Skill 描述，明确档案目标是基线、三档完整输出、已有保障完整分配、成员与
  家庭范围以及基础档预算硬约束；
- 将 `WorkflowAgentDefinition.prompt_version` 提升为 `"2"`，系统提示明确要求：
  - 允许基于主客观因素调整目标；
  - 每维输出调整因素和理由；
  - 不改变、不遗漏、不跨维重复使用已确认已有保障；
  - 三档整体计划新增和预计保费不递减；
  - 基础档不超过最高预算，低于最低预算可执行；
  - 已有保障满足目标时允许零新增；
- Review 已展示调整前后金额、成员分配结果、未补足缺口、超额保障与三档预算摘要。

完成结果：

- 保额阶段从输入、已有保障确认、模型 Schema、确定性计算到 Review 已形成闭环；
- 下游保费 Handler 已在步骤 7 改为按 `tier_allocations` 读取同档分配行。

### 步骤 7：同步保费试算、理赔说明和最终报告

状态：**已完成**

已完成：

- `PremiumPlanDraft.products` 改为允许空列表，并由 Handler 根据该档计划新增金额判断
  是否合法；已有保障满足目标时不再被迫生成产品；
- `PremiumCalculationDraft` 改为恰好三套方案，基础、平衡、充分各一套；
- `_premium_calculation_handler` 已改为：
  - 按 `tier` 读取 `CoverageAllocationTable.tier_allocations`；
  - 产品只能引用同档分配行；
  - 产品引用必须恰好覆盖该档全部 `planned_new_amount > 0` 的行；
  - 产品被保险人必须存在于档案，并与成员级分配行一致；
  - 统一使用 `_existing_annual_premium_summary` 计算已有年度保费；
  - `within_customer_budget` 只表示不超过最高预算；
  - 新增 `below_customer_budget_minimum`、`budget_comparison_amount` 和
    `over_budget_amount`；
  - 基础档和最终推荐档必须在最高预算内；
  - 实际新增年度保费按基础、平衡、充分不递减；
- `PremiumCalculationResult` 保存年度保费未知的有效保单 ID；
- `ClaimsVerification.product_explanations` 允许在零新增推荐档中为空；
- `_claims_verification_handler` 改为按“产品名称 + 被保险人姓名”逐项核对，避免同一产品
  配给多人时漏解释；
- `FinalPlanNarrative` 增加 `profile_target_sync_suggestion`，只说明是否建议客户另行
  发起档案更新，不在本 Workflow 写回；
- 最终结果增加 `confirmed_existing_coverage`，保留本次方案实际使用的客观存量快照；
- 保费、理赔和最终报告 Skill 描述已同步新三档、零新增和档案不自动回写规则；
- 最终报告 DAG 已显式依赖 `confirm-existing-coverage`。

完成结果：

- 核心代码已从档案基线、已有保障确认、三档保额、产品保费、理赔到最终报告全链路切换
  为 V2 新语义；
- 项目说明和非测试静态核查已在步骤 8 完成。

### 步骤 8：同步项目文档并完成非测试核对

状态：**已完成**

文档同步已完成：

- 更新 `business/src/business_platform/verticals/insurance/README.md`，详细记录 V2 的
  可调整目标、已有保障确认、成员/家庭分配、三档、预算和零新增规则；
- 更新 `business/README.md`，说明档案基线和本次方案不自动写回；
- 更新根 `README.md`，同步用户可见的方案推荐行为；
- 更新根 `AGENTS.md`，把不得恢复原目标等值校验、共享行表和错误预算语义写成长期
  维护约束。

非测试静态核查已完成：

- 对 `workflow.py` 运行 Ruff formatter，完成机械格式化；
- 使用 Python `ast.parse()` 只解析 `workflow.py` 源码，结果为 `AST syntax OK`；该命令
  不导入业务模块、不构造工作流、不执行测试；
- 对 `workflow.py` 运行 Ruff 静态 lint，结果为 `All checks passed!`；
- 检索旧运行时字段和旧等值错误文本：
  - 没有 `line.recommended_amount`；
  - 没有 `input_model=CoverageAllocationTable`；
  - 没有 `recommended amount must equal`；
  - 没有 `existing amount must equal profile`；
  - 没有 `coverage gap must equal profile`；
  - 没有旧 `retained_line_ids` 或 `budget_adjustments` 字段定义；
- 对受影响的已跟踪说明文件运行 `git diff --check`，无空白错误；
- Ruff 格式化后的 `workflow.py` 没有行尾空白；
- 未添加或修改测试代码，未运行 pytest、测试收集、工作流执行或任何测试命令。

### 步骤 9：V3 单平衡档最小改造

状态：**已完成**

错误证据：

- 三次 `allocate-coverage` 响应的 `finish_reason` 均为 `length`；
- 三次 Tool arguments 长度分别约为 22231、21195、24116 字符；
- JSON 错误位置均在字符串末尾，表现为 `Expecting value` 或
  `Unterminated string`；
- 三次均为 `tool_call_count=0`、`invalid_tool_call_count=1`，说明
  `_allocation_handler` 尚未执行；
- `agent_timeout_seconds=300` 只控制等待时间，不能扩大 Provider 的单次输出上限。

本轮实施步骤：

1. 将 `CoverageTier` 缩减为只暴露 `balanced`；
2. 将 `CoverageAllocationDraft.tier_allocations` 限制为恰好一个平衡档；
3. 删除三档之间的新增保额和预计保费递增校验；
4. `_allocation_handler` 只处理平衡档，并要求该唯一档的预计预算上界不超过最高预算；
5. `PremiumCalculationDraft.plan_options` 限制为恰好一个平衡档；
6. `_premium_calculation_handler` 只处理平衡档，删除跨档保费递增和基础档专属校验，
   但保留唯一最终推荐档的最高预算硬约束；
7. 更新 Skill 描述、系统提示、Review、最终报告和说明文档中的三档表述；
8. Task/Skill 直接升级为 V3，不兼容 V2 payload；
9. 只做格式化、AST、Ruff、旧三档运行时引用和差异检查，不运行测试。

本轮保持不变：

- 档案目标仍是基线，不恢复原目标等值校验；
- 平衡档仍完整包含八个维度和成员/家庭责任分配；
- 已有保障仍按家庭总额及成员归属双重校验；
- 目标调整因素、缺口、超额、剩余缺口和预算口径保持不变；
- 零新增产品方案仍合法；
- 调整后目标和已有保障确认值仍不自动回写档案。

当前完成进度：

- 已将 `CoverageTier` 缩减为只暴露 `BALANCED`；
- `CoverageAllocationDraft.tier_allocations` 已限制为恰好一个平衡档；
- 已删除 `CoverageAllocationDraft` 的跨档新增保额和预计保费递增校验；
- `_allocation_handler` 只遍历 `CoverageTier.BALANCED`；
- 唯一平衡档的预计预算比较上界必须不超过最高预算；
- 保额 Review 已改为只展示和修改平衡档；
- `PremiumCalculationDraft.plan_options` 已限制为恰好一个平衡档；
- `_premium_calculation_handler` 已删除跨档保费递增和基础档专属校验，只处理并校验
  唯一平衡档；
- 唯一平衡档也是最终推荐档，实际预算比较金额仍必须不超过最高预算；
- 零新增平衡档仍允许 `products=[]`，理赔阶段相应允许空产品说明；
- 保费 Review、Skill 描述、系统提示和 DAG 阶段说明已改为单平衡档；
- `PLAN_RECOMMENDATION_TASK_VERSION`、`PLAN_RECOMMENDATION_SKILL_VERSION` 和
  `prompt_version` 已提升为 `"3"`，不注册或兼容 V2；
- 根 `README.md`、`business/README.md`、保险领域 README 和 `AGENTS.md` 已同步
  V3 单平衡档口径及 V2 长度截断原因；
- 对 `workflow.py` 重新运行 Ruff formatter；
- 使用 `ast.parse()` 完成源码语法解析，结果为 `AST syntax OK`；
- Ruff 静态 lint 结果为 `All checks passed!`；
- 运行时源码中已无 `CoverageTier.BASIC`、`CoverageTier.COMPREHENSIVE`、对应枚举值、
  三档数量约束或跨档递增错误文本；
- 已确认 Task、Skill、Prompt 均为 V3，保额和保费 Handler 都只遍历
  `CoverageTier.BALANCED`；
- 受影响说明文件的 `git diff --check` 通过，源码和交接文档无行尾空白；
- 未添加或修改测试代码，未运行测试、测试收集或工作流实跑。

## 8. 当前待确认事项

步骤 2、步骤 3 和步骤 9 的业务选择均已由用户确认，没有待答业务选择。V3 完成了
单平衡档最小改造，V4 接通档案 Review 冲突恢复；当前运行定义已在后续阶段 3 因素
校验最小修复中升级为 V5。V5 只要求每维至少一个主观因素和/或客观因素，不再要求两类
同时存在；详细实施见
`INSURANCE_PLAN_ALLOCATION_FACTOR_VALIDATION_PROGRESS.md`。

## 9. 当前改动文件

- 新增：
  - `business/docs/work-progress/INSURANCE_PLAN_ADJUSTABLE_TARGET_ALLOCATION_PROGRESS.md`
- 修改：
  - `business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py`
    - 工作流和 Skill 版本从 V2 继续提升为 V3；
    - 增加已有保障确认输入模型；
    - 保留完整八维保额分配输入/输出模型，并把当前运行档次缩减为单平衡档；
    - 完成预算硬上限、已有保障冲突确认和新保额分配确定性 Handler；
    - 增加成员级已有保障快照与逐成员校验，防止成员绑定维度跨成员抵消；
    - 完成已有保障 Skill、保额 Skill 和 DAG 依赖接线；
    - 完成保费、理赔、最终报告模型、Handler、Skill 描述和 DAG 依赖切换；
  - `business/src/business_platform/verticals/insurance/README.md`
    - 增加方案推荐 V3 的目标、单平衡档、已有保障、预算和零新增说明；
  - `business/README.md`
    - 增加独立业务包层面的 V3 单平衡档语义说明；
  - `README.md`
    - 同步根项目的用户可见行为；
  - `AGENTS.md`
    - 增加保险方案推荐 V3 的长期开发约束；
    - 明确成员绑定维度还必须保留已确认的逐成员已有金额。

未添加或修改测试代码，未运行测试。

## 10. 最终金额和预算公式

```text
target_adjustment_amount
    = adjusted_target_amount - baseline_profile_target_amount

Σ tier.dimension.lines.allocated_target_amount
    = tier.dimension.adjusted_target_amount

Σ tier.dimension.lines.allocated_existing_amount
    = confirmed_existing_coverage.amounts[dimension]

对于 disease / medical / disability / long_term_care / death：
Σ tier.dimension.lines[member_id].allocated_existing_amount
    = confirmed_existing_coverage.member_amounts[member_id][dimension]

line.coverage_gap_amount
    = max(line.allocated_target_amount - line.recognized_existing_amount, 0)

line.excess_existing_amount
    = max(line.recognized_existing_amount - line.allocated_target_amount, 0)

line.remaining_gap_amount
    = line.coverage_gap_amount - line.planned_new_amount

0 <= line.planned_new_amount <= line.coverage_gap_amount

budget_comparison_amount
    = new_annual_premium + known_existing_annual_premium
      （仅当 includes_existing_policy_premiums=true）
    = new_annual_premium
      （当 includes_existing_policy_premiums=false）

within_customer_budget
    = budget_comparison_amount <= maximum_amount

below_customer_budget_minimum
    = budget_comparison_amount < minimum_amount
```

档案的 `target_amount`、`existing_amount` 和 `gap_amount` 保留在结果中供对比，但都不再
替代本次方案的调整后目标、已确认已有保障和按行计算的缺口。

## 11. 已知限制

1. 按当前演示要求，具体产品、费率和条款仍由 LLM 使用既有知识生成，不联网、不查询产品、
   费率或条款数据库；本次没有改变这一既有口径。
2. 有效保单 `annual_premium` 未填写时，不猜测金额；结果会保留
   `policies_missing_annual_premium`。最高预算硬校验只能基于已知已有保费和新增保费。
3. 意外险、终身寿险、年金险和增额终身寿险无法仅凭现有 `PolicyCategory` 无歧义映射
   八维责任，任务会暂停并要求客户确认家庭总额和成员绑定维度的具体归属。
4. 调整后目标和已有保障冲突确认值只保存在当前 Task。若需更新档案，必须由客户另行
   发起现有客户档案更新流程。
5. 当前只注册 Task/Skill V5，不注册 V1/V2/V3/V4，不迁移或兼容旧任务 payload；
   旧任务不能按 V5 Schema 恢复。V4 引入并由 V5 保留的档案 Review 路由与冲突恢复
   详见 `INSURANCE_PLAN_PROFILE_REVIEW_CONFLICT_RECOVERY_PROGRESS.md`；V5 因素校验
   修复详见 `INSURANCE_PLAN_ALLOCATION_FACTOR_VALIDATION_PROGRESS.md`。
6. 按用户要求，本次没有通过自动化测试或工作流实跑验证行为；只完成了第 8 步列出的
   非测试静态核查。

## 12. 后续接手方法

V5 保险业务代码没有遗留的必做项；本地模型运行配置的实施和接手说明见第 13 节，档案
Review 冲突恢复和 V5 因素校验修复分别见对应独立交接文档。若后续开发者继续扩展：

1. 先阅读第 4 节已确认规则、第 10 节公式和第 11 节限制。
2. 查看 `git status --short`。本任务开始前工作区已经有大量用户修改，且
   `workflow.py` 在本次开始时就是未跟踪文件；不得清理、重置或覆盖其它改动。
3. 不要恢复档案目标等值校验。若未来恢复多档，不要把多档压缩成一张共享分配表，也
   不要在一次 Tool Call 中重新生成三套完整 JSON；应使用分步生成和确定性汇总。
4. 修改已有保障逻辑时，同时维护家庭八维总额和五个成员绑定维度的逐成员金额，不能只
   校验其中一层。
5. 若新增“把方案目标同步到档案”的能力，必须设计独立明确的客户确认动作，不能在最终
   报告或 Review 接受时隐式写回。
6. 若业务方未来允许使用产品库、费率库或条款库，需要另行设计数据来源、时点、版本和
   失败处理；不要在当前 Handler 中临时联网。

## 13. DeepSeek 单次最大输出上限配置

### 13.1 本轮目的

2026-07-30 用户确认将当前系统使用的 `deepseek-v4-flash` 和 `deepseek-v4-pro` 单次
最大输出上限配置为 `384000` tokens。这样做的直接目的，是让 Provider 在生成阶段 3
保额分配 Tool arguments 时不会因为系统未明确传递足够大的输出上限而过早截断 JSON。

本轮只调整本地运行配置 `config.yaml`，不改变保险业务模型、Workflow DAG、Tool Schema
或 Handler。此前完成的 V3 单平衡档仍然保留；提高输出上限是额外的运行参数保障，不用
它替代单平衡档精简方案。

### 13.2 为什么使用 `when_thinking_disabled.extra_body`

当前保险 Workflow 通过 `create_deerflow_workflow_model()` 创建模型时使用
`thinking_enabled=False`，因此模型工厂会合并 `when_thinking_disabled` 下的配置。
当前 `langchain_openai:ChatOpenAI` 会把普通构造参数 `max_tokens` 映射为
`max_completion_tokens`，而 DeepSeek 接口使用的原始字段名是 `max_tokens`。所以本轮
把 `max_tokens: 384000` 放入现有的 `when_thinking_disabled.extra_body`：

- `extra_body` 用于把 Provider 专用字段原样加入请求体；
- 与现有 `thinking.type: disabled` 放在同一个映射中，可以避免模型工厂合并
  `when_thinking_disabled` 时覆盖另一个独立的 `extra_body`；
- 如果错误地只修改顶层 `token_budget.max_tokens`，只会影响 DeerFlow 的任务预算，
  不会设置 DeepSeek 单次生成上限；
- 如果完全不传这个字段，请求可能继续使用 SDK 或 Provider 的默认输出上限，阶段 3
  仍可能出现 `finish_reason=length` 和末尾 JSON 截断。

### 13.3 分步实施清单

#### 步骤 10：检查配置传递路径和改动边界

状态：**已完成**

已完成：

- 确认当前实际运行配置文件为仓库根目录下的 `config.yaml`；
- 确认两个模型都已有 `when_thinking_disabled.extra_body.thinking`；
- 确认保险 Workflow 使用关闭思考模式的模型创建路径；
- 确认 `config.yaml` 被 `.gitignore` 忽略，本轮修改会影响当前本地运行环境，但不会
  自动进入 Git 提交；
- 确认工作区已有大量其它未提交修改，本轮不会清理、重置或覆盖这些内容；
- 再次确认用户要求：不添加或修改测试，不运行测试，不实现前后版本兼容。

#### 步骤 11：配置两个 DeepSeek 模型的输出上限

状态：**已完成**

已完成：

- 在 `deepseek-v4-flash` 的 `when_thinking_disabled.extra_body` 中加入
  `max_tokens: 384000`；
- 在 `deepseek-v4-pro` 的同一路径加入相同配置；
- 添加详细中文注释，说明 `extra_body` 的用途、与 `ChatOpenAI` 及
  `when_thinking_disabled` 的配合关系，以及缺少配置可能导致的后果；
- 没有修改顶层 `token_budget`，避免混淆“整个任务预算”和“单次模型输出上限”；
- 没有修改保险业务模型、Workflow、Handler、Tool Schema 或任何测试文件。

#### 步骤 12：静态复核和交接收尾

状态：**已完成**

已完成：

- 只读检查两个模型的最终 YAML 片段，确认 `max_tokens: 384000` 恰好出现两次，并分别
  位于 `deepseek-v4-flash` 和 `deepseek-v4-pro` 的
  `when_thinking_disabled.extra_body` 中；
- 确认顶层 `token_budget` 保持原值，仍为 `enabled: false`、
  `max_tokens: 200000`，没有被误当作 Provider 单次生成参数；
- 对本文档执行 `git diff --check`，没有空白格式错误；
- 检查本轮文件范围：只修改本地 `config.yaml` 和本文档，没有修改保险业务代码或测试
  文件；
- 没有启动或重启服务，没有调用 DeepSeek，没有执行 Workflow 实跑，没有运行测试、
  测试收集、Lint、格式化或其它会执行项目代码的命令。

### 13.4 本轮实际改动文件

- `config.yaml`
  - 为 `deepseek-v4-flash` 增加
    `when_thinking_disabled.extra_body.max_tokens: 384000`；
  - 为 `deepseek-v4-pro` 增加相同配置；
  - 添加中文注释，解释 `ChatOpenAI`、`extra_body`、
    `when_thinking_disabled` 和顶层 `token_budget` 之间的职责边界；
  - 该文件被 `.gitignore` 忽略，只影响当前本地运行环境，不会显示为 Git 待提交文件。
- `business/docs/work-progress/INSURANCE_PLAN_ADJUSTABLE_TARGET_ALLOCATION_PROGRESS.md`
  - 增加本轮目的、技术原因、逐步进度、静态复核结果、限制和接手说明。

### 13.5 已知限制和剩余运行操作

1. `384000` 是单次请求允许生成的最大上限，不保证模型实际生成这么多内容；模型正常完成
   时可以提前停止。
2. 输入 Token 和输出 Token 仍共同受模型上下文窗口约束，设置该值不能突破 Provider 的
   上下文限制。
3. 如果模型真的生成接近 384K 的内容，当前 Workflow 的 `agent_timeout_seconds` 等运行
   时限可能先到达；本轮按照最小改动要求没有调整任何超时值。
4. 本轮没有执行运行验证。要让新配置生效，运维或接手者需要重启 Gateway/后端服务，
   然后新建一个保险方案推荐任务。
5. 已经失败或已经创建的旧任务不会因为修改配置自动重跑，也不应依赖旧进程热加载模型
   实例。

### 13.6 后续接手方法

本轮配置修改已经完成。接手者需要进行运行操作时应：

1. 打开仓库根目录的 `config.yaml`，确认两个 DeepSeek 模型仍都配置
   `when_thinking_disabled.extra_body.max_tokens: 384000`。
2. 不要把该值写到顶层 `token_budget.max_tokens` 作为替代；两者含义不同。
3. 不要把新的 `extra_body` 写在 `when_thinking_disabled` 外部，否则可能与现有
   `when_thinking_disabled.extra_body` 在模型工厂合并时互相覆盖。
4. 在业务允许时重启 Gateway/后端服务，再新建一个方案推荐任务；不要复用已经失败的
   旧任务。
5. 观察 `allocate-coverage` 日志中的 `finish_reason`、`tool_call_count` 和
   `invalid_tool_call_count`。期望得到完整 Tool Call；如果仍为 `finish_reason=length`，
   再核对实际 HTTP 请求体是否包含顶层 `max_tokens: 384000`，以及 Provider 是否接受
   该参数。
6. 如果输出不再因长度截断但发生超时，应单独评估 `agent_timeout_seconds`；这属于新的
   运行参数调整，不应在没有确认的情况下顺带扩大。
