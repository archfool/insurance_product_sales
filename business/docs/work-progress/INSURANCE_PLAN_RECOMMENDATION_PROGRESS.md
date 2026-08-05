# 保险方案推荐工作流开发进度与交接

> 最后更新：2026-07-29  
> 当前状态：已完成（按要求未运行测试）
> 本文档是本次开发的持续进度记录和中断交接入口。每完成一个步骤都必须先更新本文档，
> 再开始后续步骤。
>
> 后续版本提示：当前运行源码已经升级为 V7。V5 及更早实现记录只用于历史追溯；
> V6 业务规则精简见 `INSURANCE_PLAN_V6_BUSINESS_RULE_RELAXATION_PROGRESS.md`，
> 当前产品 Review 展示和接手步骤以
> `INSURANCE_PLAN_PREMIUM_PRODUCT_REVIEW_DISPLAY_PROGRESS.md` 为准。

## 1. 开发目的

本次工作要在保险垂直领域中增加“保险方案推荐”任务。任务读取真实客户档案，经过客户
档案确认、保费区间确认、保额分配、保费试算和理赔核验，为客户生成一套具体使用中国
平安产品的保险配置方案。

任务必须是可持久化、可跨对话恢复的业务工作流。客户要求修改档案、保额分配或保费方案
时，工作流不能把“拒绝确认”解释为失败，而应回到受控的上游步骤重新生成。因此本次工作
首先扩展通用工作流引擎，在保持基础依赖图为 DAG 的前提下增加可审计的受控反馈边。

如果没有通用反馈能力，各业务工作流只能把修改循环硬编码进单个 Handler，无法统一处理
旧交互失效、下游输出失效、并发 revision、防止确认旧版本和最大修订次数等问题。将反馈
语义放进通用引擎后，保险及未来其他业务都可以复用同一套状态机。

## 2. 已确认的业务决策

1. 八个保障维度为家庭汇总，不按家庭成员分别存储：
   - 疾病保障；
   - 医疗保障；
   - 伤残保障；
   - 护理保障；
   - 身故保障；
   - 财富管理；
   - 养老储蓄；
   - 传承储备。
2. 金额在数据库内部按人民币“元”保存，客户展示时按“万元”转换。
3. `coverage_needs` 允许为空；一旦提供就必须完整包含八个维度。
4. 方案推荐遇到 `coverage_needs` 为空时暂停，提示用户先补齐，不替客户编造或自动写入。
5. 当前数据库中的两份真实客户档案暂不补齐新字段。
6. 方案推荐必须生成具体保险公司和产品名称，限定使用中国平安产品。
7. 当前演示版本的产品、保费和条款信息由 LLM 使用自身既有知识生成，不联网、不查询
   产品库、费率库或条款库，客户输出不增加“非正式报价”类免责声明。
8. 方案推荐任务只读取和更新已有档案；客户编码错误时继续询问正确编码，不自动建档。
9. 通用反馈循环默认最多修订 16 次。
10. 本次不增加或修改测试代码，不运行测试。
11. 本次不实现旧工作流定义或旧持久化 payload 的前后版本兼容逻辑。

## 3. 当前代码基础

### 3.1 客户档案

- `verticals/insurance/models.py` 定义 `CustomerProfile`、家庭成员、财务和已有保单。
- `verticals/insurance/profile.py` 中的 `CustomerProfileMemoryModule` 是真实档案的领域
  读写边界，提供 `create()`、`get()` 和带乐观锁的 `update()`。
- Gateway 使用 SQLite 或 PostgreSQL 时，底层是 `SqlSubjectMemoryRepository`；只有
  明确的 memory 模式才使用进程内 Repository。
- 档案数据保存在主体记忆表的 JSON 快照中，因此增加 `coverage_needs` 不需要增加 SQL
  列。现有两份档案没有该字段，新增字段必须保持可空。

### 3.2 通用工作流

- `TaskDefinition` 当前强制校验静态步骤依赖为 DAG。
- `TaskStateController` 当前把 `ConfirmationRequest` 的拒绝直接转成步骤失败。
- `WorkflowInteraction` 已提供稳定交互 ID、回答指纹和 CAS 持久化基础。
- `StepExecution` 只保存当前步骤最近状态；完整任务 revision 由 Repository 的审计事件
  记录。
- `WorkflowPipeline` 当前只编译串行、并行、扇出、Router 和 Subworkflow，没有反馈边
  声明。

### 3.3 保险领域

- 现有 `coverage_review` 是六维保障检视，与本次八维家庭汇总需求不是同一任务。
- `adapters.py` 的 `MockCustomerDataAdapter` 只模拟外部 CRM/保险数据适配器并返回空
  Patch，不是客户档案数据库。
- `mock_data.py` 只在测试或本地代码显式调用时构造合成档案，不会自动写入真实数据库。
- 新任务计划放在 `verticals/insurance/plan_recommendation/`。

## 4. 目标工作流

```text
启动前校验客户编码并读取真实档案
    ↓
阶段1：生成档案草稿并等待 Review
    ├─ revise → 回到阶段1草稿
    └─ accept → 一次性更新真实客户档案
    ↓
阶段2：收集年度保费区间
    ↓
阶段3：生成保额分配表并等待 Review
    ├─ revise → 回到阶段3
    └─ accept → 进入阶段4
    ↓
阶段4：生成保费试算并等待 Review
    ├─ revise → 回到阶段3，旧保额分配和旧保费试算同时失效
    └─ accept → 进入阶段5
    ↓
阶段5：生成理赔说明和风险提示
    ↓
汇总最终方案
```

所有反馈循环都等待用户答复后才运行，不存在无人参与的自动无限循环。每个反馈策略仍有
默认 16 次修订上限，超过后工作流以明确错误停止。

## 5. 实施步骤与实时状态

### 步骤 1：创建交接文档

状态：**已完成**

已完成：

- 创建本文档；
- 记录业务决策、现有架构、目标流程和后续文件范围。

### 步骤 2：通用引擎受控反馈边

状态：**已完成**

已完成：

- 在 `workflows/models.py` 增加 `ReviewPolicy`、`ReviewRequest`、
  `ReviewResponse`、`RevisionFeedback`、`WorkflowRevisionRecord` 和对应状态；
- 给 `WorkflowStep`、`StepExecution`、`TaskInstance` 和
  `SkillExecutionContext` 增加静态策略、候选 revision、修订次数、反馈上下文及审计历史；
- 在 `TaskDefinition` 加载期验证反馈目标只能是当前步骤或其静态祖先；
- 在 `TaskStateController` 中实现 `accept` 完成步骤，以及 `revise` 取消旧交互、
  保存旧输出、失效反馈目标及其后代并恢复为 `PENDING`；
- 将默认最多 16 次修订实现为稳定终止条件，第 17 次 `revise` 会把步骤和任务置为失败，
  而不是留下无法保存的瞬时异常；
- 在 Engine 中为候选结果分配单调递增的 `reviewed_revision`，校验旧版本答复，并把
  `revision_feedback` 注入固定目标步骤的 Agent/Handler 上下文；
- 在 `WorkflowPipeline` 的 `node()`、`step()` 和编译过程增加
  `review_policy` 声明；
- 在 `WorkflowCatalog` 装配期拒绝反馈重放区间中的 `WRITE`、
  `IRREVERSIBLE` 和 Subworkflow，避免重复真实写入或遗留 child；
- 更新 `workflows/__init__.py` 的 Review 公共类型导出。

待步骤 6 同步：

- `workflows/README.md` 与 `workflows/TECHNICAL_GUIDE.md` 的完整使用说明。

### 步骤 3：客户档案八维保障需求

状态：**已完成**

已完成：

- 增加 `CoverageDimension`、`CoverageNeedAmounts` 和完整的
  `CoverageNeeds`；
- 在 `CustomerProfile` 增加可空 `coverage_needs`；字段不为空时八个维度均为必填；
- 每个金额均要求非负，并强制
  `gap_amount = max(target_amount - existing_amount, 0)`；
- 领域模型和数据库 JSON 快照统一保存人民币元，提供只读的万元展示换算方法；
- 增加 `measurement_basis`，避免把医疗年度限额、护理准备金等不同口径直接相加；
- 更新保险领域公共导出；
- 未修改现有真实档案，也未写任何数据补齐或旧 payload 迁移逻辑；
- `mock_data.py` 保持不变：因为 `coverage_needs` 已按确认口径允许整体为空，旧合成
  样本仍明确表示“尚未录入八维数据”，无需伪造新的金额。

### 步骤 4：保险方案推荐工作流

状态：**已完成**

已完成：

- 创建 `plan_recommendation/__init__.py` 和 `plan_recommendation/workflow.py`；
- 定义封闭的 Task 输入、年度预算、档案 Patch、保额分配、产品保费、理赔说明和最终
  文案 Pydantic Schema；
- 阶段 1 使用真实 `CustomerProfileMemoryModule` 按 owner 读取客户档案；客户编码
  为空或错误时产生 `InputRequest`，且不创建客户；
- `coverage_needs` 为空时暂停并要求一次性补齐八维数据；补充值先进入任务草稿；
- 档案修改由 LLM 生成受限 JSON Pointer Patch，只能在用户 accept 后由独立
  `WRITE` Handler 使用真实乐观锁和 effect ledger 一次性归档；
- 阶段 2 使用直接 Handler 收集并校验人民币年度保费区间；
- 阶段 3 输出成员/险种/责任级保额分配表，Python 逐维复核家庭目标、已有、缺口和
  新增保额，并提供基础、平衡、充分三个档次；
- 阶段 4 强制所有具体产品的 `insurer` 为“中国平安”，输出至少两套方案；Python
  计算首年、续年、整个缴费期、已有保费、收入占比和预算匹配；
- 阶段 4 Review revise 固定回到阶段 3，使旧保额分配和旧保费试算同时失效；
- 阶段 5 对推荐方案中的每个具体产品生成理赔条件、金额、给付类型、等待期、免赔额、
  免责、叠加、材料、健康告知和核保风险；
- 最终步骤汇总已接受的档案、预算、保额、保费和理赔结构，形成客户可读完整方案；
- 代码不联网、不查询产品/费率/条款数据库，也不输出非正式报价类总括免责声明。

### 步骤 5：领域服务与宿主入口

状态：**已完成**

已完成：

- 把新 Workflow 注册到 `InsuranceService` 使用的 `WorkflowCatalog`；
- 只有真实 `CustomerProfileMemoryModule` 已关联时才注册方案推荐；零模块部署不会
  隐式创建内存档案或使用 Mock；
- 增加 `InsuranceService.start_plan_recommendation()`；启动时只有已实际找到的编码
  才会写入 `TaskInstance.subject_id`；
- 更新 `InsuranceService.advance_task()`，按任务定义区分保障检视的记忆刷新和方案
  推荐的直接恢复；
- 增加 `POST /api/insurance/plan-recommendations` HTTP API；
- HTTP 统一交互响应增加强类型 `ReviewResponse`；
- 增加 `insurance_plan_recommendation` DeerFlow Agent Tool，并在
  `config.example.yaml` 登记；
- Tool 支持完整 Review 回答：`decision`、`reviewed_revision` 和
  `revision_instructions`；
- owner、task_domain、customer_id、task_id 和 interaction_id 继续经过现有隔离、
  Repository 过滤和持久化交互边界。

### 步骤 6：文档与只读审查

状态：**已完成**

已完成：

- 更新保险 README、业务包 README、根 README、工作流 README/TECHNICAL_GUIDE、
  根 AGENTS.md 和 backend/AGENTS.md；
- 更新 `config.example.yaml`，登记 `insurance_plan_recommendation` Tool；
- 核对 Review 类型在模型、状态控制器、Engine、Pipeline DSL、公开导出、HTTP 和 Tool
  之间的引用链；
- 执行 `git diff --check`，未发现空白错误；
- 使用仓库已有 `backend/.venv/bin/ruff check --no-cache` 仅对本次相关 Python 源文件
  做静态 lint，结果为 `All checks passed!`；
- 未执行 pytest、测试收集、工作流运行、数据库写入、LLM 调用或联网请求；
- 在本节和第 8 节记录仍未经过运行验证的风险。

## 6. 预计修改文件

通用引擎：

- `business/src/business_platform/workflows/models.py`
- `business/src/business_platform/workflows/control.py`
- `business/src/business_platform/workflows/engine.py`
- `business/src/business_platform/workflows/pipeline.py`
- `business/src/business_platform/workflows/__init__.py`
- `business/src/business_platform/workflows/README.md`
- `business/src/business_platform/workflows/TECHNICAL_GUIDE.md`

保险领域：

- `business/src/business_platform/verticals/insurance/models.py`
- `business/src/business_platform/verticals/insurance/mock_data.py`
- `business/src/business_platform/verticals/insurance/service.py`
- `business/src/business_platform/verticals/insurance/__init__.py`
- `business/src/business_platform/verticals/insurance/README.md`
- `business/src/business_platform/verticals/insurance/plan_recommendation/__init__.py`
- `business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py`

DeerFlow 集成：

- `business/src/business_platform/integrations/deerflow/router.py`
- `business/src/business_platform/integrations/deerflow/tools.py`
- 必要时更新对应公开导出或工具登记文件。

实际还修改：

- `business/src/business_platform/workflows/catalog.py`：反馈区间副作用装配校验；
- `business/README.md`、根 `README.md`、根/Backend `AGENTS.md`；
- `config.example.yaml`：方案推荐 Agent Tool 登记。

## 7. 中断后的接手方法

1. 先阅读本文档第 2 节确认不可更改的业务决策。
2. 查看第 5 节第一个未完成步骤，不要跳过通用引擎反馈能力直接在保险 Handler 中写
   私有 while 循环。
3. 使用 `git diff -- <相关文件>` 检查已有未提交改动；当前工作区在本任务开始前已经
   存在大量用户改动，不能清理、重置或覆盖无关内容。
4. 所有文件修改使用增量方式，保留现有 owner 隔离、CAS、execution lease 和交互回答
   指纹语义。
5. 每完成一个步骤，先更新本文档中的状态、已完成内容、遗留问题，再进行下一步。
6. 本任务明确禁止修改测试文件和运行测试；交接者不得用“补测试”扩大本次范围。

## 8. 当前遗留问题

- 通用反馈边和八维档案模型尚未运行测试或测试收集；这是用户明确禁止测试造成的已知
  验证限制，不代表功能已经经过运行时验证。
- 方案推荐 Workflow、真实档案写入、HTTP 和 Tool 同样未运行测试；当前只完成
  `git diff --check`、源码引用核对和改动文件静态 lint。
- 本文档记录的旧版本在阶段 1 发现档案版本变化时会 fail-closed 并提示重新启动任务。
  后续 V4 已改为保留乐观锁、展示顶层三方合并候选并再次确认；详细实现和交接见
  `INSURANCE_PLAN_PROFILE_REVIEW_CONFLICT_RECOVERY_PROGRESS.md`。不要根据本条历史记录
  恢复“版本变化即终态失败”的旧行为。
- 当前 V5 进一步修正阶段 3 的因素组合校验：每维仍至少提供一个分类明确的
  `adjustment_factor`，但不再强迫 `subjective` 和 `objective` 同时存在。详细日志
  证据、最小改动边界和交接见
  `INSURANCE_PLAN_ALLOCATION_FACTOR_VALIDATION_PROGRESS.md`。
- 当前两份真实客户档案没有 `coverage_needs`，且本次按要求没有补齐；用它们启动方案
  推荐会稳定停在八维保障需求的 `InputRequest`，直至用户提供完整数据。
- 因用户禁止运行测试，运行正确性、数据库事务行为、实际模型 Tool Call 质量和中国
  平安产品内容仍需要后续在获得测试授权后验证。

## 9. 最终交付摘要

本次计划中的六个步骤均已完成。核心交付包括：

1. 通用工作流新增保持基础 DAG 的受控 Review 反馈边；
2. 客户档案新增可空但一旦提供就完整的家庭八维 `coverage_needs`；
3. 新增 `insurance-plan-recommendation@1` 工作流及真实档案读取/更新；
4. 新增服务启动方法、HTTP API、Review 回答协议和 DeerFlow Agent Tool；
5. 同步配置示例和架构/业务文档；
6. 未新增或修改测试代码，未执行任何测试。
