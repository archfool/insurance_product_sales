# 保险方案：多个产品共享同一 `death` 保额分配的工作进度与交接

## 1. 文档目的

本文档记录本次“小范围修复客观方案中重复 `death` 保额分配”的目的、设计决定、代码进度和
后续交接方法。它不是运行时数据，也不是给模型看的 Prompt。任务如果中途被打断，接手者
应先阅读本文档，再查看 `git status --short` 和 `git diff`，不要覆盖工作树中已有的其它
业务改动。

## 2. 问题背景

在 `backend/debug.log` 的 18855--18857 行，`insurance-plan-objective-design` 在
`design-coverage-product-and-core-structure` 步骤失败。根因是同一被保险人 `M001` 同时
生成了两个 `death` 分配项：

- `M001-death-gap-150w`
- `M001-death-accident`

某个产品选项只说明自己需要 `M001 + death`，没有能力再判断应当关联哪一个分配项，于是
`_resolve_objective_product_selections` 报出
`AMBIGUOUS_PRODUCT_ALLOCATION_OPTION_TARGET`。18856 和 18857 行只是把这个根因分别
包装到 Service 和 DeerFlow Adapter，不是新的独立异常。

## 3. 本次目的和范围

### 3.1 目的

让 O4 目标方案设计遵守以下统一规则：

> 同一份 `ObjectivePlanDraft` 中，同一 `insured_member_id` 和同一
> `coverage_dimension` 只保留一条 `coverage_allocation`。多个产品如果共同承担这个维度，
> 共同引用这一条 allocation。

以 `M001` 为例，目标结构是：

```text
M001 + death      -> 只有一条 death allocation
M001 + disability -> 只有一条 disability allocation（如果产品需要）

定寿产品              -> 引用 M001 + death
意外产品（death、disability） -> 共同引用 M001 + death，并另外引用 M001 + disability
```

### 3.2 不在本次范围内的事项

- 不把不同产品的同一保障维度拆成多条 allocation。
- 不让 Handler 在发现重复 allocation 后静默选择或自动合并；那会隐藏模型输出错误，且
  无法确定金额、责任和来源应该怎样合并。
- 不重新设计产品明细保额的合计规则。本次接受 `coverage_allocation` 表示某个成员某个
  保障维度的统一目标/计划新增金额，而不是每个产品一行的金额账本。产品行仍保留各自的
  `insured_amount`，但分配层对同一维度只计一次。
- 不修改数据库结构、旧数据兼容逻辑、工作流版本号、服务版本号或底层 DeerFlow、
  LangChain、LangGraph 代码。
- 不添加、修改或运行测试代码。

## 4. 方案设计

### 4.1 为什么核心运行时可以复用同一 allocation

`_resolve_objective_product_selections` 会根据产品选项的
`coverage_dimensions` 查找同一 `insured_member_id` 下的 allocation：

- 查不到时，返回缺少目标的领域错误；
- 查到一条时，把这一条的 `allocation_key` 绑定到产品；
- 查到多条时，失败关闭并报告目标歧义。

因此，只要 `M001 + death` 只有一条 allocation，定寿产品和意外产品都会得到同一个
`allocation_key`。随后 `assemble_plan` 生成的不同 `PlanProductLine` 可以共同引用同一个
`allocation_id`；现有校验只禁止同一产品行内部重复引用，并不禁止不同产品行共享引用。

这意味着本次不需要改变解析算法或数据库模型，重点是让模型在第一次生成 Draft 时理解并
遵守这个合同。

### 4.2 代码修改方向

计划修改以下模型可见说明和中文注释：

1. `ProductAllocationOptionModelContext.coverage_dimensions` 和 `selection_rule`：说明
   同一成员、同一维度只能有一条 allocation；已经存在时必须复用，不能按产品重复创建。
2. `build_product_allocation_options` 生成的 `selection_rule`：把上述规则写入每个冻结
   产品选项的实际上下文，避免只改静态字段描述而遗漏模型真正看到的内容。
3. `CoverageAllocationDraft`、`ObjectivePlanProductSelectionDraft` 和
   `ObjectivePlanDraft` 的说明：解释 allocation 是成员-维度级的统一分配，多个产品可以
   共享，产品选项仍需逐项找到对应维度。
4. O4 Skill description 和客观方案 Workflow 的 `system_prompt`：增加定寿和意外产品
   共同引用 `M001 + death` 的语义，明确禁止生成第二条同维度 allocation。
5. `_resolve_objective_product_selections` 的函数注释：说明它为什么允许多个产品命中同一
   allocation、为什么发现多个候选时必须失败而不能猜选。

### 4.3 模型、运行时和 Prompt 的职责

- Pydantic Model/字段说明负责说明字段含义和合法结构。
- O4 Prompt 和 `selection_rule` 负责提高模型首次生成正确 Draft 的概率。
- `_resolve_objective_product_selections` 继续作为确定性安全边界：重复候选不猜选，缺失
  候选不伪造，成员或维度不匹配不放行。
- `assemble_plan` 继续生成正式 `PlanProductLine` 和 allocation 关系，后续保费、Review
  和 S1 只读取正式快照，不直接读取模型原始 Draft。

## 5. 分步计划和当前状态

### 步骤 1：检查现状和开发规范 —— 已完成

已完成：

- 阅读 `AGENTS.md` 中关于 Business Tool、模型 Prompt、强类型边界、日志和版本的要求。
- 完整阅读 `business/docs/development-standards/TOOL_CALL_RELIABILITY_GUIDE.md`。
- 检查当前工作树，确认 `model_context.py`、`models.py`、`rules.py`、`workflow.py` 已有
  前序业务改动，后续必须在其基础上增量修改。
- 确认当前运行时已经支持不同产品行共享同一 allocation。

### 步骤 2：修改模型上下文、字段说明和 O4 Prompt —— 已完成

已完成：

- 在 `model_context.py` 中补充 `ProductAllocationOptionModelContext` 的类说明、字段说明和
  `build_product_allocation_options` 的实际 `selection_rule`：明确同一成员、同一维度只保留
  一条 allocation，多个 `product_selection` 必须复用它。
- 在 `models.py` 中补充 `CoverageAllocationDraft`、`ObjectivePlanProductSelectionDraft` 和
  `ObjectivePlanDraft` 的说明：明确 allocation 是成员-维度级统一分配，不是产品专属行；
  产品选项仍然必须逐维度找到同一成员的 allocation。
- 在 `workflow.py` 中同步修改 O4 Skill description 和客观方案 Workflow 的
  `system_prompt`，加入重复 `death` allocation 的禁止规则。
- 在 `rules.py` 的 `_resolve_objective_product_selections` 中补充中文函数说明，记录多个
  产品共享同一个 allocation 是允许的，而多个候选必须失败关闭，不能由 Handler 猜选。
- 没有修改 `_resolve_objective_product_selections` 的执行逻辑；它本来就能把多个产品解析到
  同一个唯一 allocation。

完成标准：模型看到的规则、字段 description 和运行时行为一致，并且没有引入旧协议兼容
分支。该标准已满足。

### 步骤 3：更新本文档 —— 已完成

已记录步骤 2 的实际修改文件、关键规则、运行时边界和金额语义。后续差异检查结果完成后，
会在本文档末尾补充最终状态、未做测试的原因和剩余风险。

### 步骤 4：静态差异检查 —— 已完成

已完成以下检查：

- 查看 `git diff`、`git status --short` 和 `git diff --check`；`git diff --check` 没有发现
  空白或补丁格式问题。
- 检查新增交接文档没有行尾空白。
- 当前差异文件没有测试文件，也没有新增或修改测试代码。
- 当前差异没有版本号、数据库迁移或 DeerFlow/LangChain/LangGraph 文件。
- 确认已有工作树中的前序保险方案改动仍然保留；本次只在相关文件中增加共享 allocation
  的说明和注释，没有使用覆盖工作树的 Git 命令。

没有运行测试，没有启动服务，没有调用模型，也没有修改日志文件。

## 8. 本次完成结果

截至 2026-08-31，本次代码和文档修改已经完成：

- `ProductAllocationOptionModelContext`、`CoverageAllocationDraft`、
  `ObjectivePlanProductSelectionDraft` 和 `ObjectivePlanDraft` 已明确“同一成员 + 同一
  保障维度只保留一条 allocation，多个产品共同引用”。
- `build_product_allocation_options` 生成的实际 `selection_rule` 已包含复用规则；模型在
  O4 上下文中不会只看到“逐项存在”，还会看到“不能按产品重复创建”。
- O4 Skill description 和客观方案 Workflow 的 `system_prompt` 已同步说明该规则。
- `_resolve_objective_product_selections` 的确定性行为未改变：唯一匹配项可以被多个产品
  复用；多个候选仍会以 `AMBIGUOUS_PRODUCT_ALLOCATION_OPTION_TARGET` 失败关闭。
- 没有新增数据库字段、兼容分支或版本号变更。

### 本次仍保留的边界

如果将来要求把多个产品的同一 `death` 保额作为独立产品金额相加，不能只依赖本次共享
allocation 规则。那会改变 `planned_new_amount`、产品保额和汇总金额的业务含义，需要另行
设计、确认和实现；接手者不得在本次改动上直接增加自动合并逻辑。

## 6. 接手指南

如果任务在步骤 2 中断：

1. 读取本文档的“当前状态”和 `git status --short`。
2. 检查以下文件的未提交差异：
   - `business/src/business_platform/verticals/insurance/plan_recommendation/model_context.py`
   - `business/src/business_platform/verticals/insurance/plan_recommendation/models.py`
   - `business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py`
   - `business/src/business_platform/verticals/insurance/plan_recommendation/rules.py`
3. 不要使用 `git reset --hard`、`git checkout --` 或其它覆盖工作树的命令。
4. 保持“一个成员 + 一个保障维度 + 一个 allocation，多个产品共享引用”的设计；不要为了
   自动容错而在 `_resolve_objective_product_selections` 中随机选择一个重复候选。
5. 完成代码后先更新本文档，再做步骤 4 的差异检查。

## 7. 最终交付检查表

- [x] `M001 + death` 的模型规则明确要求只保留一条 allocation。
- [x] 多个 `product_selection` 共同承担同一维度时明确要求复用现有 allocation。
- [x] 意外产品的 `disability` 仍使用单独的 `M001 + disability` allocation（如该产品选项
      包含该维度）。
- [x] 运行时仍对重复候选失败关闭，不自动猜选。
- [x] 没有修改测试代码，也没有运行测试。
- [x] 没有修改工作流版本号、服务版本号、数据库兼容逻辑或底层框架。
- [x] 代码注释通俗易懂，代码实体使用英文原名。
- [x] 本文档的步骤状态和最终差异保持一致。

## 9. 2026-09-01 后续修复：重复 `allocation_key`

### 9.1 新问题

新的 `backend/debug.log` 19383--19385 行显示，O4 模型在修正 `M001` 的 `disease` 分配时，
在同一个 `coverage_allocations` 数组中重复提交了 `M001-disease-500000`。两条记录的
`member_id`、`coverage_dimension` 和 `planned_new_amount` 相同，说明模型把“修正原记录”
错误地做成了“追加新记录”。

`assemble_plan` 已经能够拒绝重复的 `allocation_key`，但原错误反馈没有 `suggestion`，而且
路径只有 `/coverage_allocations/allocation_key`，没有指出具体的重复数组项。因此模型只能
知道调用失败，不能稳定地知道应该删除重复项还是替换原项。

### 9.2 本次后续步骤

1. **改进重复键诊断 —— 已完成**
   - `assemble_plan` 现在使用重复项的数组下标生成精确路径，例如
     `/coverage_allocations/3/allocation_key`。
   - 增加稳定、通俗的 `suggestion`：同一 `allocation_key` 只保留一条；修正时替换原项，
     不要追加副本。
   - 保持 `DUPLICATE_COVERAGE_ALLOCATION_KEY` 和失败关闭行为，不做静默去重。
2. **补充模型提交前检查 —— 已完成**
   - 在 `CoverageAllocationDraft.allocation_key` 的字段说明、`selection_rule`、O4 Skill
     description 和 Workflow `system_prompt` 中明确检查所有 key 唯一。
   - 明确模型自我修正必须替换数组项，不能追加重复项；`planned_new_amount=0` 也不能
     因此重复创建 allocation。
3. **更新文档和静态检查 —— 已完成**
   - 已记录实际修改和剩余边界。
   - 已完成 `git diff`、`git diff --check` 等静态检查；没有运行测试、没有启动服务、没有调用模型。

本次后续修复仍然不修改数据库、版本号、旧数据兼容逻辑或 DeerFlow/LangChain/LangGraph。

### 9.3 本次后续修复结果

- `rules.py::assemble_plan` 现在使用 `enumerate` 获取重复项下标，错误路径会定位到具体的
  `/coverage_allocations/{index}/allocation_key`。
- `DUPLICATE_COVERAGE_ALLOCATION_KEY` 现在会返回明确的 `suggestion`，要求模型删除重复项；
  如果是修正已有记录，必须替换原记录，不能追加第二条。
- `CoverageAllocationDraft.allocation_key` 的字段说明、`ProductAllocationOptionModelContext`
  的 `selection_rule`、O4 Skill description 和 Workflow `system_prompt` 已加入提交前检查：
  每个 `allocation_key` 只能出现一次。
- 运行时没有增加自动去重。两条记录即使看起来相同，也继续由 `assemble_plan` 拒绝，避免
  静默丢失不同的金额、责任或 `rationale`。
- 工作树中原有的 `backend/uv.lock`、S1 进度文档及其它保险方案改动均未被清理或覆盖；它们
  不属于本次修改范围。
