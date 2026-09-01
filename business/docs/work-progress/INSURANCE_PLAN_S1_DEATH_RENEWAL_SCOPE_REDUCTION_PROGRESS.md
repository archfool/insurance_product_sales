# 保险方案推荐 S1 保留 death 与 renewal_failure 的工作进度和交接

## 1. 文档用途

本文是本次代码改动的工作进度记录和中断交接文档。目标是让没有参与当前对话的开发者，
只阅读本文、相关源码和本文列出的规范后，就能判断当前已经完成什么、还缺什么，以及如何
安全地继续工作。

每完成一个步骤，都要先更新本文的步骤表、已完成内容、剩余事项和变更记录，再继续下一步。
如果工作被中断，接手者应先看本文的“当前状态”和“接手顺序”，不要从旧的三情景设计重新
推导需求。

本文只记录本次“删除 `disease`、保留 `death + renewal_failure`”的增量变更。此前 V15
固定三个情景的设计、实现和日志调研，仍可在
`business/docs/work-progress/INSURANCE_PLAN_NODE_MODEL_INPUT_PROJECTION_AND_G10_SIMPLIFICATION_HANDOFF.md`
中查阅；本文的用户确认优先于其中关于当前活动 S1 情景集合的旧记录。

## 2. 当前状态摘要

| 项目 | 当前状态 |
| --- | --- |
| 任务 | 已完成 |
| 当前目标 | S1 只保留 `death` 和 `renewal_failure`，删除 `disease` |
| 当前 Workflow/Skill/Service 版本 | 保持现有版本，不升版本号 |
| 版本策略 | 断代升级，不保留旧三情景输入输出兼容分支 |
| 测试边界 | 不添加、修改或运行测试 |
| 平台代码边界 | 不修改 DeerFlow、LangChain、LangGraph |
| 已完成 | 需求确认、规范阅读、脏工作区检查、源码和故障日志调查、方案冻结、生产代码修改、活动文档同步、`objective` 未定义问题修复、静态一致性检查、最终交接记录 |
| 当前步骤 | 无；步骤 1～7 已完成；已追加一个运行日志发现的单行缺陷修复 |
| 尚未完成 | 无必需工作；如果后续要扩展健康证据规则，应新建需求或单独修订蓝图，不要恢复 `disease` 情景 |

## 3. 用户目的和已确认要求

### 3.1 用户目的

当前版本的 `insurance-plan-subjective-adjustment` 仍将 G10 S1 写成三个固定情景：

1. `death`；
2. `disease`；
3. `renewal_failure`。

最近一次真实调试中，模型对 `disease` 返回了
`supported_by_current_evidence`，但没有引用合格的健康事实，导致
`CLAIM_STRONG_CONCLUSION_REQUIRES_FACT_EVIDENCE`，最终整个 Workflow 失败。

本次不打算扩展初版业务规则，而是先缩小 S1 范围，让主观调整流程能在当前数据和当前产品目录
下稳定跑通，同时保留续保失败这个已经有确定性资料缺口模型的情景。

### 3.2 用户已经确认的决定

- 当前 S1 只保留 `death` 和 `renewal_failure`。
- 删除 `disease`，不保留旧三情景输入、输出或运行时兼容分支。
- 不新增 `accident` 情景。
- `death` 的默认结论策略为 `partially_supported`。
- 当健康资料不足时，不允许 `death` 使用强结论：
  `supported_by_current_evidence` 或 `not_supported_by_current_evidence`。
- `renewal_failure` 继续保留当前续保条款未知的保守边界。
- 不更新 Workflow、Skill、TaskDefinition、Capability 或 Service 版本号。
- 采用断代升级，不做代码、Workflow payload 或数据库的前后版本兼容。
- 不添加和修改测试代码，不运行测试。
- 不修改 DeerFlow、LangChain、LangGraph 的代码。
- 代码注释和文档使用通俗易懂的中文；注释中出现类名、方法名、属性名等代码实体时使用
  原本的英文名称。

## 4. 设计方案

### 4.1 新的 S1 合同

本次修改后的 S1 仍然叫 `analyze-claim-scenarios`，但只处理两项：

```text
ClaimScenarioAnalysisDraft
  ├─ death
  ├─ renewal_failure
  └─ summary

ClaimScenarioAnalysis
  ├─ death
  ├─ renewal_failure
  ├─ summary
  └─ conclusion_boundary
```

`ClaimScenarioType` 只保留 `DEATH` 和 `RENEWAL_FAILURE`。`ClaimScenarioModelContext` 的
`fixed_scenarios` 也必须只允许 `("death", "renewal_failure")`，不能只是修改 Prompt 而
让模型仍然看到或提交旧的 `disease` 字段。

### 4.2 `death` 的默认策略和健康资料边界

本次采用两层约束：

1. **模型合同和 Prompt 提高首次成功率**：为 `death` 使用专用的
   `DeathScenarioCheckDraft`，其 `evidence_conclusion` 默认值为
   `partially_supported`。Tool description 和主观 Workflow Prompt 明确说明：
   - 默认使用 `partially_supported`；
   - 只有当前证据完整且确实支持时才考虑更强结论；
   - 健康资料缺失或未确认时，不得输出强结论。
2. **Handler 做最终确定性把关**：模型侧的默认值和 Prompt 不是安全边界。`formalize_claim_scenarios()`
   继续在 `death` 使用强结论时检查 `strong_fact_evidence_ids`。如果没有已确认、非空的
   `health_summary` 证据，强结论必须被拒绝，不能进入正式的 `ClaimScenarioAnalysis`。

这样做的含义是：当前版本不把普通年龄、性别、关系、保单金额或产品责任当成健康事实；也
不让模型因为“事件只是一个假设”就把健康资料不足写成明确支持或明确不支持。未来如果需要
开放完整健康资料条件下的 death 强结论，可以单独评估规则，不需要恢复 `disease`。

本次不采用静默把模型的强结论改写成普通结论的方式。原因是模型输出的
`evidence_conclusion` 与其 `explanation` 可能互相矛盾；静默改枚举而保留强结论说明，会
形成无法审计的正式结果。当前采用“模型默认保守、Handler 违反即拒绝”的失败关闭方式。

### 4.3 `death` 需要的证据

| 结论/字段 | 需要的证据或校验 |
| --- | --- |
| 所有结论 | 引用的 fact/policy/plan/gap ID 必须来自本轮确定性证据目录 |
| `partially_supported` | 没有健康强证据要求；按实际情况引用保单或当前方案证据 |
| `supported_by_current_evidence` | 当前方案证据；另外必须有已确认且非空的健康事实；本版本不能只靠 Prompt 放行 |
| `not_supported_by_current_evidence` | 当前方案证据；`death` 的健康事实边界仍由 Handler 检查 |
| `affects_core_plan=true` | 必须有 `plan_evidence_ids` |
| `evidence_insufficient` | 必须填写 `gaps` 或引用 `gap_evidence_ids` |

模型不提交 `affected_member_ids`。Handler 仍根据当前方案确定所有被保险成员，并把 death
情景应用到完整的成员集合。

### 4.4 `renewal_failure` 的保留策略

`renewal_failure` 使用当前已有的确定性保守设计，不重新设计：

- 当前 `renewal_terms_known` 保持 `false`；
- 证据目录继续生成 `RENEWAL_TERMS_NOT_IN_SNAPSHOT` 类型的 `ClaimEvidenceGap`；
- 模型应使用 `evidence_insufficient` 或在业务确实允许时使用
  `partially_supported`；
- 没有真实续保条款时，不允许使用 `supported_by_current_evidence`；
- 如果使用 `evidence_insufficient`，必须引用生成的续保缺口 ID；
- 续保失败影响哪些当前保障，可以用存量保单和当前方案证据说明，但不能把“当前没有看到
  续保失败”解释成“保证续保”。

本次删除 `disease` 时，不删除续保缺口构建、续保条款状态或对应的确定性校验，因为它们是
保留 `renewal_failure` 所需的完整合同。

### 4.5 不变的内容

- `ClaimCustomerFactKind.HEALTH_SUMMARY` 保留，因为 `death` 的强结论边界仍使用它。
- 统一客户事实、保单、当前方案和 gap 证据目录继续由
  `build_claim_scenario_evidence_bundle()` 生成。
- `ExistingPolicySnapshot` 仍是保单事实的权威来源。
- S1 仍然是无副作用 Skill，Handler 仍将短 ID 解析成正式引用。
- S4 仍从 `ClaimScenarioAnalysis.ordered_checks()` 读取场景结果，并继续只把明确的核心方案
  严重冲突作为阻断条件。
- Workflow/Skill/Service 的数字版本不变；这次是当前版本内的断代合同收窄，旧 payload 不恢复。

## 5. 预计修改范围

### 5.1 必须修改的生产代码

#### `business/src/business_platform/verticals/insurance/plan_recommendation/models.py`

- 删除 `ClaimScenarioType.DISEASE`。
- 新增或调整 `DeathScenarioCheckDraft`，让 `death` 的
  `evidence_conclusion` 默认使用 `partially_supported`。
- 将 `ClaimScenarioAnalysisDraft` 收窄为 `death`、`renewal_failure`、`summary`。
- 将 `ClaimScenarioAnalysis` 收窄为 `death`、`renewal_failure`、`summary` 和
  `conclusion_boundary`。
- 将 `ordered_checks()` 改为只返回 `death` 和 `renewal_failure`。
- 保留共用的 `ClaimScenarioCheckDraft`，供 `renewal_failure` 使用；不要把
  `renewal_failure` 的结论默认值错误地改成 death 专属策略。

#### `business/src/business_platform/verticals/insurance/plan_recommendation/model_context.py`

- 将 `fixed_scenarios` 的类型、默认值和校验收窄为 `death`、`renewal_failure`。
- 保留全部当前事实目录，因为 `death` 和 `renewal_failure` 都需要保单/方案引用，
  `death` 还需要健康事实边界。
- 更新相关中文注释，明确该 Context 是模型可见的精简证据视图，不是正式结果或完整审计快照。

#### `business/src/business_platform/verticals/insurance/plan_recommendation/rules.py`

- `formalize_claim_scenarios()` 只遍历 `DEATH` 和 `RENEWAL_FAILURE`。
- 删除 `DISEASE` 的结果组装。
- 保留 death 的健康事实强结论校验，但把条件改成只针对 `DEATH`。
- 保留 renewal terms 的专门校验。
- 更新函数和规则注释，说明两项情景和各自证据边界。

#### `business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py`

- 更新 S1 Skill description 和主观 Workflow system prompt，只说明两项情景。
- 明确 death 默认 `partially_supported`。
- 明确健康资料不足时，death 不能使用强结论；最终仍由 Handler 校验。
- 不修改 `PLAN_RECOMMENDATION_TASK_VERSION`、Skill 版本或其它 Workflow/Service 版本常量。
- 更新 `_claim_scenario_handler()` 注释，避免继续写“固定三情景”。

### 5.2 必须同步的活动设计文档

#### `business/src/business_platform/verticals/insurance/plan_recommendation/docs/workflow_blueprints/insurance-plan-subjective-adjustment/v15.md`

这是当前 V15 活动蓝图，必须同步：

- S1 的固定情景从三项改成两项；
- `ClaimScenarioAnalysis` 输出合同从三项改成两项；
- death 默认策略和健康资料不足边界；
- `renewal_failure` 的续保 gap 和禁止强支持结论规则；
- 处理步骤、Prompt 合同、失败矩阵和实现映射；
- 增加一个新的 blueprint revision 变更记录，但保持 `target_definition_version=15`。

蓝图修订号不是 Workflow 版本号。用户已经明确要求不更新 Workflow、Skill 和 Service 版本；
本次只记录当前 V15 合同的已确认收窄。

#### `business/src/business_platform/verticals/insurance/plan_recommendation/docs/README.md`

如果摘要仍写“固定三情景 G10”，应改成“固定 death 与 renewal_failure 两情景 G10”，
避免文档入口与活动蓝图不一致。

### 5.3 历史交接文档的处理

旧的 V15 投影交接文档记录的是此前已完成的三情景实现过程，不能直接把历史章节全部改写成
好像从未存在 `disease`。本次在该文档开头增加“当前活动合同已由本交接文档 supersede”的
说明即可；详细的新合同、步骤和实际改动以本文为准。

不修改旧测试文件，也不通过修改测试来消除旧三情景断言。

## 6. 分步工作计划和状态

| 步骤 | 工作内容 | 状态 | 完成标准 |
| --- | --- | --- | --- |
| 1 | 阅读 AGENTS、Tool 调用可靠性指南、Workflow Blueprint 规范，检查工作区和相关文档 | 已完成 | 已确认必须同步 Model、Prompt、Handler、活动蓝图；已确认大量脏工作区改动属于用户既有工作 |
| 2 | 固定本次需求、证据边界、版本边界和接手方法，创建本文 | 已完成 | 本文已创建；已记录断代范围、death/renewal_failure 合同、证据边界、验收标准和接手顺序 |
| 3 | 修改 `models.py` 的两情景 Draft/Result 合同和 death 默认值 | 已完成 | `ClaimScenarioType`、`ClaimScenarioAnalysisDraft`、`ClaimScenarioAnalysis` 已删除 `disease`；`death` 使用专用 `DeathScenarioCheckDraft`，默认 `partially_supported`；`ordered_checks()` 只返回两项 |
| 4 | 修改 `model_context.py`、`rules.py`、`workflow.py` 的两情景装配和 death 约束 | 已完成 | `fixed_scenarios`、`formalize_claim_scenarios()`、S1 Tool description 和主观 Workflow Prompt 已统一为 `death`、`renewal_failure`；保留 renewal 条款校验，并对 death 缺少健康事实的强结论继续确定性拒绝 |
| 5 | 同步活动 V15 蓝图、README 摘要和历史交接说明 | 已完成 | 活动 V15 蓝图已升到 blueprint revision `1.2` 并收窄为两情景；README 已同步；旧交接文档已明确标为历史记录；`target_definition_version` 仍为 `15` |
| 6 | 做静态文本/差异一致性检查，不运行测试 | 已完成 | `rg` 未发现活动生产代码中的旧 S1 `disease` 入口；活动 V15 蓝图只在标明历史的 revision `1.1` 记录中保留旧表述；目标文件 `git diff --check` 无新增空白错误；未修改测试文件 |
| 7 | 最终更新本文并交接 | 已完成 | 本节已记录实际文件、静态检查、未做事项、剩余风险和接手顺序 |

## 7. 详细验收标准

### 7.1 Model 和 Tool Schema

- [x] `ClaimScenarioType` 不再包含 `DISEASE`。
- [x] `ClaimScenarioAnalysisDraft` 不再要求 `disease`。
- [x] `ClaimScenarioAnalysis` 不再输出 `disease`。
- [x] `death.evidence_conclusion` 缺省时使用 `partially_supported`。
- [x] `renewal_failure` 仍能使用现有 `ClaimScenarioCheckDraft` 合同。
- [x] 未知字段仍因 `ClosedPlanModel` 的 `extra="forbid"` 被拒绝。

### 7.2 模型输入和 Prompt

- [x] `ClaimScenarioModelContext.fixed_scenarios` 精确等于
  `("death", "renewal_failure")`。
- [x] 模型可见说明只提到 death 和 renewal_failure。
- [x] Prompt 明确 death 默认使用 `partially_supported`。
- [x] Prompt 明确健康资料不足时不能使用 death 强结论。
- [x] Prompt 没有把普通人口属性、保单金额或产品名称说成健康事实。

### 7.3 Handler 和规则

- [x] `formalize_claim_scenarios()` 只构造两个 `ClaimScenarioCheck`。
- [x] death 强结论仍受 `strong_fact_evidence_ids` 确定性检查。
- [x] renewal terms 未知时，`renewal_failure=supported_by_current_evidence` 仍被拒绝。
- [x] `evidence_insufficient` 仍要求 gap ID 或明确 gaps。
- [x] S4 的 `ordered_checks()` 可以消费两项结果，且不再读取 `disease`。

### 7.4 文档和版本

- [x] 活动 V15 蓝图、README 和本交接文档一致。
- [x] 不修改 Workflow、Skill、TaskDefinition、Capability、Service 版本号。
- [x] 不修改或新增测试代码。
- [x] 不运行测试。
- [x] 不修改 DeerFlow、LangChain、LangGraph。

## 8. 接手者操作顺序

如果当前任务中断，接手者按以下顺序继续：

1. 阅读本文第 2～7 节，确认用户决定和当前步骤状态。
2. 阅读 `TOOL_CALL_RELIABILITY_GUIDE.md`，至少确认 Model、Prompt、Handler、失败边界和日志
   要求；本次开始前主开发者已经完整阅读过，但接手者不能只依赖摘要。
3. 查看 `git status --short`。不要清理、重置或覆盖工作区中的既有用户改动。
4. 查看本文“预计修改范围”，只编辑本次列出的生产代码和活动文档。
5. 先修改 Model 合同，再同步 projector/Handler/Prompt，避免 Tool Schema 与运行时分叉。
6. 修改每个步骤后，立即更新本文步骤表和“已完成内容”。
7. 只做静态搜索、差异检查和必要的语法/格式检查；不要添加、修改或运行测试。
8. 完成后再次搜索 `disease`，区分历史文档、非 S1 的 `CoverageDimension.DISEASE` 和已经退役
   的 S1 情景引用；不能因为保险保障维度仍然有 disease 就误删领域产品字段。
9. 最后记录实际变更文件、没有做的验证和潜在风险。

## 9. 已完成的调查依据

### 9.1 调试日志

- [ ] [debug.log:18027](/Users/yucuigao/src/insurance_product_sales/backend/debug.log:18027) 显示
  `death` 已经返回 `partially_supported`，并提供当前方案证据。
- [ ] 同一行显示 `disease` 返回 `supported_by_current_evidence`，但其事实 ID 是年龄、
  性别和关系，没有引用健康摘要 ID。
- [ ] [debug.log:18033](/Users/yucuigao/src/insurance_product_sales/backend/debug.log:18033) 显示
  失败发生在 `rules.py` 的 `formalize_claim_scenarios()` 业务校验，而不是 API 或网络异常。
- [ ] 当前 `renewal_failure` 已使用 `evidence_insufficient` 和续保资料 gap，未成为本次根因。

### 9.2 关键源码位置

- `models.py`：`ClaimScenarioType`、`ClaimScenarioAnalysisDraft`、`ClaimScenarioAnalysis`。
- `model_context.py`：`ClaimScenarioModelContext`、`build_claim_scenario_evidence_bundle()`、
  `_build_customer_fact_evidence()`、续保 gap 构建。
- `rules.py`：`formalize_claim_scenarios()` 和 `build_adjusted_validation()`。
- `workflow.py`：`_claim_scenario_handler()`、S1 `SkillBinding`、主观 Workflow Prompt。

## 10. 已知风险和处理原则

1. 当前活动代码和部分历史文档来自前一项 V15 三情景改造，`rg disease` 可能仍会找到产品
   保障维度、历史记录或蓝图说明。接手者必须按“活动 S1 情景 / 保险保障维度 / 历史记录”
   分类处理，不要全局机械删除。
2. `ClaimScenarioAnalysis` 被 S3、S4、S5 和 Review 使用。删除字段后必须保证所有这些消费者
   继续使用两项结果合同；不能只修改 S1 Handler。
3. `death` 的默认值只是提高模型首次调用的成功率，Handler 的证据校验仍是最终安全边界。
4. 本次不通过自动降级掩盖模型违反合同。若模型提交 death 强结论但健康证据不足，运行时应
   以稳定业务错误拒绝；模型原始响应仍按既有诊断规则保存，不能把完整敏感参数放入普通修正
   Prompt。
5. 本次不改变 `CoverageDimension.DISEASE` 或产品目录中的重疾产品。删除的是 S1 的 G10
   `disease` 情景，不是删除保险方案的重疾保障能力。

## 11. 变更记录

| 日期 | 事件 | 记录 |
| --- | --- | --- |
| 2026-08-31 | 用户确认范围 | 保留 `death + renewal_failure`，删除 `disease`；不更新版本号；不改测试、不做测试 |
| 2026-08-31 | 设计确认 | death 默认 `partially_supported`；健康资料不足时不接受强结论；renewal 保留既有 gap 边界 |
| 2026-08-31 | 文档创建 | 创建本文，并冻结本次方案、步骤、验收标准和接手顺序；开始进入生产代码修改 |
| 2026-08-31 | Model 合同 | 完成 `models.py` 的两情景 Draft/Result 收窄、`DeathScenarioCheckDraft` 默认策略和 `ordered_checks()` 调整 |
| 2026-08-31 | 上下文、规则和 Prompt | 完成 `model_context.py`、`rules.py`、`workflow.py` 的两情景同步，以及 death 健康资料边界和 renewal 条款边界的保留 |
| 2026-08-31 | 活动文档 | 完成活动 V15 蓝图 revision `1.2`、目录 README 和旧交接文档的当前合同说明同步；保持 TaskDefinition 版本 `15` |
| 2026-08-31 | 日志缺陷修复 | 将 `_adjusted_editable_plan()` 中未定义的 `objective.assumptions` 改为当前 `plan` 的 `_plan_assumption_drafts(plan.assumptions)`；代码只改动 1 行，未运行测试 |

## 12. 最终交接信息

### 12.1 本次实际修改的文件和关键内容

1. `business/src/business_platform/verticals/insurance/plan_recommendation/models.py`
   - `ClaimScenarioType` 删除 `DISEASE`。
   - 新增 `DeathScenarioCheckDraft`，只为 `death` 提供默认
     `evidence_conclusion=partially_supported`。
   - `ClaimScenarioAnalysisDraft` 和 `ClaimScenarioAnalysis` 删除 `disease` 字段。
   - `ClaimScenarioAnalysis.ordered_checks()` 只返回 `death`、`renewal_failure`。
2. `business/src/business_platform/verticals/insurance/plan_recommendation/model_context.py`
   - `ClaimScenarioModelContext.fixed_scenarios` 的类型、默认值和校验只允许
     `("death", "renewal_failure")`。
   - `_build_customer_fact_evidence()` 的注释明确两情景共用事实目录，保留
     `health_summary` 的状态供 death 证据边界使用。
3. `business/src/business_platform/verticals/insurance/plan_recommendation/rules.py`
   - `formalize_claim_scenarios()` 只装配两项结果。
   - `death` 强结论仍必须引用已确认且有值的健康事实；不足时直接拒绝，不静默降级。
   - `renewal_failure` 的续保条款缺失校验和 `evidence_insufficient` 缺口校验保留。
4. `business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py`
   - `_claim_scenario_handler()`、S1 Tool description 和主观 Workflow system prompt
     同步为两情景。
   - Prompt 明确 death 默认 `partially_supported`，健康资料不足时不得输出强结论；只有
     判断确实无法确定时才使用 `evidence_insufficient`。
   - 保留产品 `CoverageDimension` 中的 `disease`，因为它代表重疾保障维度，不是被删除的
     S1 理赔情景。
5. `business/src/business_platform/verticals/insurance/plan_recommendation/docs/workflow_blueprints/insurance-plan-subjective-adjustment/v15.md`
   - 活动蓝图更新为 blueprint revision `1.2`，同步两情景合同、death 默认策略、健康资料
     边界和 renewal 条款边界。
   - `target_definition_version` 仍为 `15`；旧 revision `1.1` 的三情景文字已标为历史记录。
6. `business/src/business_platform/verticals/insurance/plan_recommendation/docs/README.md`
   - 将当前 G10 摘要改为 `death` 与 `renewal_failure` 两情景。
7. `business/docs/work-progress/INSURANCE_PLAN_NODE_MODEL_INPUT_PROJECTION_AND_G10_SIMPLIFICATION_HANDOFF.md`
   - 文件开头增加当前合同已由本文断代收窄的说明，保留旧三情景章节作为历史过程。
8. 本文档本身记录了方案、步骤、验收标准、静态检查和接手顺序。
9. 针对 [debug.log:18360](/Users/yucuigao/src/insurance_product_sales/backend/debug.log:18360) 暴露的
   `NameError: name 'objective' is not defined`，已在 `_adjusted_editable_plan()` 中改为使用当前
   `plan.assumptions` 并转换为 `PlanAssumptionDraft`；这次代码修复只涉及 1 行。

### 12.2 验证边界

- 已执行静态 `rg` 检索：未发现活动生产代码中的 `ClaimScenarioType.DISEASE`、
  `draft.disease`、正式结果 `.disease` 或 `fixed_scenarios` 中的 `disease`。
- 已执行目标文件的 `git diff --check`：没有发现新增空白错误。
- 活动 V15 蓝图中剩余的“三情景”只位于标为历史记录的 revision `1.1` 行；不能把它当作当前
  合同。
- 没有添加、修改或运行测试。工作区原先已有测试文件改动，本次没有清理或覆盖。
- 没有修改 DeerFlow、LangChain、LangGraph。
- 没有修改 `PLAN_RECOMMENDATION_TASK_VERSION` 或 `PLAN_RECOMMENDATION_SKILL_VERSION`；
  它们仍为 `"15"`。蓝图的 `blueprint_revision=1.2` 只是设计文档修订号，不是 Workflow
  或 Service 版本号。
- 没有执行真实模型调用、Workflow 回归、数据库迁移或 API 验证；这些都不属于本次用户授权
  的测试范围。
- 本次针对日志缺陷的修复也没有添加、修改或运行测试；只做了目标文件的静态差异检查。

### 12.3 剩余风险和接手建议

- 如果模型仍显式提交 death 强结论，运行时会按
  `CLAIM_STRONG_CONCLUSION_REQUIRES_FACT_EVIDENCE` 拒绝，而不是自动改写结果。接手者应
  先检查模型原始响应和完整诊断日志，再决定是补充健康资料、调整 Prompt，还是重新讨论业务规则。
- 当前 `renewal_terms_known` 仍为 `False`，所以没有真实续保条款时不能把
  `renewal_failure` 说成已有明确支持；如要放宽，必须先接入权威强类型条款证据并重新修订蓝图。
- 若未来要恢复 `disease`，不能只加回枚举或 Prompt，必须重新确认业务范围、证据来源、Draft/
  Result、Context、Handler、下游消费者、活动蓝图和迁移策略；本次断代改动不保留这条兼容路径。
- 当前没有下一步必做代码；后续开发者若要继续扩展，应从本文件第 8 节接手顺序和第 7 节验收
  标准开始，并先获得新的业务确认。
