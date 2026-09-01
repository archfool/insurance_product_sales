# 保险方案 coverage_allocations 与 products 一致性及 S1 投影修复

## 文档用途

这是一份工作进度和工作交接文档，记录本次保险方案问题的背景、目标、设计取舍、代码位置、
已经完成的工作和后续步骤。接手工作的开发者不需要依赖之前的聊天记录；阅读本文后，应能
理解为什么要改、哪些规则不能改错、当前做到哪里，以及如何继续完成剩余工作。

本文对应的代码范围是 `business/src/business_platform/verticals/insurance/plan_recommendation/`
下的保险方案业务代码，不涉及 `deer-flow`、`langchain` 或 `langgraph`。

## 1. 当前状态

- **状态**：已完成代码修改和静态复核。
- **开始日期**：2026-08-31。
- **当前目标**：采用宽松的“双向检查”方案，避免未配置产品的保障需求导致 S1 模型上下文投影异常。
- **版本策略**：直接替换当前 V15 的业务规则；不增加代码前后版本兼容，不增加数据库前后版本兼容。
- **版本号**：不修改工作流版本号和服务版本号。
- **测试约束**：不添加测试代码、不修改测试代码、不运行测试。完成后的检查只做代码阅读、差异检查和静态语法/格式层面的安全复核；本项目本次不执行测试命令。

## 2. 问题背景

### 2.1 日志中的实际异常

日志文件：
`/Users/yucuigao/src/insurance_product_sales/backend/debug.log`

在 18189 行，子 Workflow
`insurance-plan-subjective-adjustment` 的 `analyze-claim-scenarios` 节点在生成
`ClaimScenarioModelContext` 时失败，异常信息为：

```text
claim coverage position references a non-subject member
```

18190 和 18191 行只是这个失败向父 Workflow、Service Capability 和 Adapter 的传播，不是新的根因。

### 2.2 触发数据

本次客观方案的 `products` 只有 M001、M002 两位被保险成员，但
`coverage_allocations` 仍保留了 M003 的三条保障需求：

- `M003-disease-education`：`planned_new_amount = 500000`
- `M003-wealth_management-education`：`planned_new_amount = 500000`
- `M003-medical`：`planned_new_amount = 200000`

当前 S1 投影逻辑在
`model_context.py::build_claim_scenario_evidence_bundle` 中先从产品行得到
`scenario_subjects`，再把全部 `plan.coverage_allocations` 生成成
`coverage_positions`。因此 M003 不在产品成员集合中，却进入了 S1 的 coverage evidence，
最终被 `ClaimScenarioModelContext.validate_evidence_catalog` 拒绝。

### 2.3 为什么当前装配没有提前失败

`rules.py::assemble_plan` 已经能够校验“产品选择引用了什么 allocation”，但对反方向的
“allocation 是否被产品覆盖”目前只在 1812 行附近追加一条 warning：

```text
某成员的某保障维度保额分配没有关联任何产品。
```

这符合当前业务蓝图对“某个保障维度或成员没有完整覆盖”的处理：它可以是一个需要销售人员
继续确认的业务问题，不一定是程序非法状态。因此不能简单把所有未关联 allocation 都改成
Workflow 失败。

## 3. 本次要达到的结果

本次修改要同时满足以下目标：

1. 产品引用 allocation 时，不能跨成员、跨保障维度或引用不存在的 allocation；这类关系错误
   仍然必须确定性失败。
2. allocation 没有对应产品时仍然允许继续，包括 `planned_new_amount > 0` 的未覆盖需求；
   这种情况只进入方案的 `validation_warnings`，让业务人员看到没有产品承接的需求。
3. S1 的模型上下文只能接收属于当前拟投产品成员的 `coverage_positions`，不能因为方案中
   还保留了其它成员的未覆盖需求而构造出自相矛盾的上下文。
4. 未覆盖 allocation 不能被静默删除。它仍然保留在 `InsurancePlanSnapshot` 和最终方案的
   `validation_warnings` 中；本次只调整 S1 的模型输入投影范围。
5. 不新增 `product_line_ids` 之类的反向冗余字段。产品到 allocation 的关系继续由
   `PlanProductLine.allocation_ids` 作为唯一关系来源，反向检查通过内存索引完成。

## 4. 最终采用的宽松设计

### 4.1 “双向检查”不是两个方向都必须失败

本方案对两个方向都检查，但处罚级别不同：

| 检查方向 | 规则 | 结果 |
| --- | --- | --- |
| `products -> coverage_allocations` | 产品行引用的 allocation 必须存在；allocation 的 `member_id` 必须等于产品的 `insured_member_id`；allocation 的 `coverage_dimension` 必须属于产品实际承担的维度 | 硬失败 |
| `coverage_allocations -> products` | allocation 可以没有产品；没有产品的 allocation 代表尚未覆盖的需求或参考位置 | `validation_warnings` |
| 金额关系 | 不要求 `planned_new_amount` 与产品 `insured_amount` 相等 | 不增加新限制 |
| 关联数量 | 一个产品可以关联多个维度；多个产品可以共同覆盖一个成员/维度 | 不强制一对一 |

这样可以保留当前“未完整覆盖是业务告警”的语义，同时阻止真正危险的产品错绑。

### 4.2 S1 的 projection 范围

S1 当前的 `scenario_subjects` 由拟投产品的 `insured_member_id` 构成，并且
`ClaimScenarioSubjectEvidence.plan_line_ids` 必须至少有一条产品行。因此本次不把没有产品
的成员强行加入 S1 subject，也不伪造一条产品证据。

构造 `coverage_positions` 时，只保留 `allocation.member_id` 属于当前
`scenario_subjects` 的行：

```text
subject_member_ids = {subject.member_id for subject in subjects}
coverage_positions = plan.coverage_allocations 中 member_id 属于 subject_member_ids 的行
```

这不是删除方案数据，也不是修改 `TaskRepository` 中的快照；它只是 S1 模型可见证据的范围
控制。没有拟投产品的成员仍在方案快照和 warning 中，但不参与“当前拟投产品成员”的固定
理赔情景分析。

### 4.3 为什么不要求所有 allocation 都有产品

当前 `coverage_allocations` 不只表示已选产品的链接，也携带已有保障、目标、缺口和未覆盖需求。
如果把所有孤立 allocation 都变成硬失败，就会把“产品暂时没有覆盖某个维度”错误地提升为
程序不可执行状态，也会改变现有业务蓝图中 warning 的含义。

本次只修复两个明确问题：

- 产品引用不能错误；
- S1 不能接收超出自身 subject 范围的 coverage position。

如果未来业务要求“所有保障需求必须配置具体产品”，那是另一个更严格的业务规则，需要单独
重新确认，不在本次改动中实现。

## 5. 代码修改计划

### 步骤 1：读取规范并检查工作区 —— 已完成

- 已阅读仓库提供的业务 Tool 调用可靠性开发指南。
- 已检查当前工作区状态，确认存在前序改动；本次修改必须避开并保留这些改动。
- 已确认不修改 `deer-flow`、`langchain`、`langgraph` 代码。
- 已确认不修改测试、不运行测试、不修改工作流和服务版本号。

### 步骤 2：建立本交接文档 —— 已完成

- 已建立本文档。
- 已记录问题现场、放宽后的设计、不变量、代码位置和后续步骤。

### 步骤 3：修改 `rules.py` —— 已完成

目标文件：
`business/src/business_platform/verticals/insurance/plan_recommendation/rules.py`

已完成内容：

1. 保留 `_resolve_objective_product_selections` 对产品选项、成员和保障维度的确定性校验。
2. 保留 `assemble_plan` 对未知 allocation、产品不支持的保障维度和其它产品配置的校验。
3. 保留装配末尾的未关联 allocation warning，不将其改成 `domain_failure`。
4. 在 `assemble_plan` 生成 `PlanProductLine` 后增加结构性复核：每个产品行的
   `allocation_ids` 都必须能在当前快照中找到，且被保险人和 coverage dimension 必须一致。
5. 补充中文注释，说明：
   - `PlanProductLine.allocation_ids` 是产品到 allocation 的唯一关系来源；
   - 未关联 allocation 是允许继续的业务告警；
   - 不能为了消除 warning 而自动删除 coverage allocation 或伪造产品。

本步骤不新增 warning 字段，不改变持久化 JSON 结构。

### 步骤 4：修改 `model_context.py` —— 已完成

目标文件：
`business/src/business_platform/verticals/insurance/plan_recommendation/model_context.py`

已完成内容：

1. 在 `build_claim_scenario_evidence_bundle` 中先得到 `subject_ids` / `subjects`。
2. 构造 `coverage_positions` 时限制为 `subject_ids` 中的成员。
3. 添加通俗中文注释，解释该过滤是模型上下文投影，不是业务快照删除；未覆盖成员仍由方案
   warning 保留。
4. 保留 `ClaimScenarioModelContext.validate_evidence_catalog` 的 fail-closed 校验。它仍然
   是最后一道安全边界，用来阻止任何超出 subject 范围的证据进入模型。

本步骤不放宽 `ClaimScenarioModelContext` 的证据引用校验，也不伪造
`ClaimProposedPlanEvidence`。

### 步骤 5：补充 O4 模型说明和中文注释 —— 已完成

目标文件：

- `business/src/business_platform/verticals/insurance/plan_recommendation/models.py`
- `business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py`

已完成内容：

1. 在 `CoverageAllocationDraft`、`ObjectivePlanDraft` 或相关字段说明中明确：
   - 产品选项引用的 allocation 必须成员和维度精确匹配；
   - 没有产品承接的 allocation 可以保留，表示未覆盖需求；
   - 模型不能把一个成员的 allocation 用给另一个成员。
2. 调整 O4 的描述，使模型不要在 `decision_reason` 中声称“所有 allocation 都已与产品逐条
   对齐”，除非数据确实如此。
3. 对 `InsurancePlanSnapshot`、`ClaimScenarioModelContext` 等边界类补充必要的中文类级说明，
   说明它们的作用、缺少它们的后果，以及它们如何和 Handler、projection、Repository 配合。

提示文字只用于提高模型首次生成成功率，不能代替 `rules.py` 的确定性校验。

### 步骤 6：静态复核并更新本文档 —— 已完成

已完成以下非测试复核：

1. 查看 `git diff`，确认当前差异涉及 4 个保险方案 Python 文件和本文档；没有加入测试文件。
2. 使用 `git diff --check` 检查空白和补丁格式，检查通过。
3. 搜索确认没有改动测试文件、DeerFlow/LangChain/LangGraph 文件、工作流版本号和服务版本号。
4. 检查中文注释中引用的代码实体全部使用英文原名，例如 `assemble_plan`、
   `coverage_allocations`、`PlanProductLine`、`ClaimScenarioModelContext`。
5. 已更新本文档的“当前状态”“已完成步骤”“剩余工作”和“交接说明”。

`ruff` 在当前环境中不可用，因此没有执行 `ruff format --check`；本次也没有运行任何测试命令。
除该工具不可用外，计划内的静态复核已经完成。

## 6. 预期行为变化

### 6.1 本次异常数据

客观方案仍可以携带 M003 的未配置产品需求，并继续留下 warning；主观调整的 S1 投影只把
M001/M002 的 coverage position 发送给模型，因此不会再出现：

```text
claim coverage position references a non-subject member
```

### 6.2 仍然必须失败的情况

以下情况不能因为“放宽校验”而被接受：

- 产品引用不存在的 allocation；
- 产品的 `insured_member_id` 与 allocation 的 `member_id` 不一致；
- 产品使用其冻结产品快照不支持的 coverage dimension；
- 产品选项引用未知成员、未知产品或未知配置；
- `ClaimScenarioModelContext` 收到超出 `scenario_subjects` 的证据。

### 6.3 允许继续并告警的情况

- 某个 coverage allocation 当前没有产品；
- 某个成员的部分保障维度尚未配置产品；
- `planned_new_amount` 超出缺口；
- 产品没有覆盖全部计划新增责任。

这些情况应继续出现在 `validation_warnings`，不能被静默删除或伪装成已覆盖。

## 7. 兼容性和数据处理约束

- 本次是当前 V15 代码的直接替换，不保留旧逻辑的分支兼容。
- 不改变 `InsurancePlanSnapshot` 的持久化字段结构，因此不增加数据库迁移。
- 不为旧任务、旧快照或旧 JSON 增加兼容读取路径。
- 不修改工作流版本号、Skill 版本号或服务版本号。
- 不修改任何测试文件，也不执行测试。

## 8. 接手说明

如果本任务在步骤 3～6 中断，接手者应按以下顺序继续：

1. 先查看本文档“当前状态”和“代码修改计划”中的步骤状态。
2. 查看 `git status --short` 和 `git diff`，确认前序用户改动，不要使用破坏性 Git 命令覆盖它们。
3. 重点阅读：
   - `rules.py::assemble_plan`
   - `rules.py::_resolve_objective_product_selections`
   - `model_context.py::build_claim_scenario_evidence_bundle`
   - `ClaimScenarioModelContext.validate_evidence_catalog`
   - `workflow.py` 中 O4 的 Skill description 和 Agent prompt
4. 保持“产品引用硬校验、未覆盖 allocation 软告警、S1 projection 按 subject 收窄”的设计，
   不要把本次修改重新变成“所有 allocation 必须有产品”。
5. 每完成一个步骤，先更新本文档，再继续下一步；中断时把准确的文件、行号、已完成内容和
   未完成内容写入本文档。

## 9. 变更记录

### 2026-08-31

- 完成问题日志和相关代码路径复核。
- 确认 18189 的根因是 S1 coverage projection 把非 product subject 的 allocation 送入
  `ClaimScenarioModelContext`。
- 根据用户反馈，将原先“正向新增 allocation 必须关联产品”的严格方案放宽为：产品引用
  关系硬校验，allocation 未关联产品只告警。
- 建立本工作进度和工作交接文档。
- 已完成：修改业务代码、补充中文注释和 O4 说明。
- 已完成：完成静态差异、补丁空白、测试文件、基础框架文件和版本号复核。
- 后续如需继续工作：如果业务希望“未覆盖需求继续参与 S1 分析”，需要重新设计
  `build_claim_scenario_evidence_bundle` 的 subject 语义；本次设计明确只分析有拟投产品的成员。
