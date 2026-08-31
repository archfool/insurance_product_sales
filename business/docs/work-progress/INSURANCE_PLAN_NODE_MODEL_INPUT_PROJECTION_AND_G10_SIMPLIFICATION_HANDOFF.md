# 保险方案推荐节点级模型输入投影与 G10 简化工作进度及交接

> 当前活动 S1 合同已由
> `business/docs/work-progress/INSURANCE_PLAN_S1_DEATH_RENEWAL_SCOPE_REDUCTION_PROGRESS.md`
> 断代收窄为 `death` 与 `renewal_failure` 两个情景，并删除 `disease` 情景。本文保留此前
> 三情景设计和实现过程作为历史记录；阅读当前代码、活动蓝图或继续开发时，以新的交接文档
> 和活动 V15 蓝图为准，不要恢复本文中的旧三情景合同。

## 1. 文档用途

本文以保险方案推荐 V14 源码为调研基线，记录断代升级到 V15 时需要完成的“节点级模型输入
投影和压缩”设计工作，以及主观调整子工作流 S1（`analyze-claim-scenarios`）的 G10
简化方案。

本文最初只记录源码、日志调研和方案设计。用户随后在 2026-08-31 授权开发“公共投影基础
能力”和 S1 `analyze-claim-scenarios`，因此本文现在同时记录实际编码进度、已修改文件和
剩余交接事项。后续开发者应先完整阅读本文，再阅读：

- `business/docs/development-standards/TOOL_CALL_RELIABILITY_GUIDE.md`；
- `business/docs/work-progress/TOOL_ARGUMENT_SAFE_REPAIR_AND_SHALLOW_MODEL_INPUT_PROGRESS.md`；
- `business/docs/work-progress/WORKFLOW_AGENT_TIMEOUT_AND_CONTEXT_COMPACTION_PROGRESS.md`；
- 保险方案推荐 V14 的三份 Workflow Blueprint；它们用于核对当前实现，后续代码目标版本为
  V15。

## 2. 用户目标和已经确认的决定

### 2.1 总体目标

1. 保留 G10 对家庭“整体保障”的核验能力，但不再把四份原始保单结构全部交给模型；
2. 由确定性代码生成一份精简、权威来源明确的存量保单证据视图；
3. 当前阶段只让 S1 核验三类情景：客户身故、客户患病、保单续保失败；
4. 当前版本优先跑通全流程，不在一个 Node 中继续堆叠复杂 G10 规则；以后由业务专家列出
   具体核验项目，再拆成多个小 Node 并并发执行；
5. 将“节点级模型输入投影和压缩”的通用机制尽量放到公共 Workflow 组件，领域字段映射仍
   由保险业务模块负责；
6. 梳理保险方案推荐全部 20 个 Node，逐个判断是否需要模型输入投影，并给出详细后续方案。

### 2.2 本轮明确约束

- 本文记录的初始开发范围曾只包含公共投影基础能力和 S1；在用户随后授权继续执行未完成事项后，
  当前范围扩展为按第 8.1、8.2 节已确认的 V15 决定完成剩余生产代码和三份 V15 Blueprint；
- 不添加或修改测试代码；
- 不运行测试；
- 采用断代升级，不保留旧模型输入格式回退，不做数据库兼容；
- 后续代码需要详细、通俗的中文注释；注释中提到的代码实体保持英文原名；
- 不修改 DeerFlow、LangChain、LangGraph；
- 设计中出现用户未说明、会改变业务语义或公共合同的选择时，必须先和用户确认；
- 当前工作区已有大量未提交改动，全部视为用户已有工作，不得回退、覆盖或顺手整理。

## 3. 已知故障和设计动机

`backend/debug.log` 第 16799～16803 行表明：

1. S1 第一次模型调用使用 19,329 个输入 token；
2. 第一次 Tool Call JSON 可以解析，但缺少 `decision_reason`；
3. 协议修正把已解析的完整被拒绝 Tool Call 放进修正消息，第二次调用增加到 23,893 个
   输入 token；
4. 第二次 Tool Call 进入 Handler 后，因为模型生成了不符合业务规则的
   `fact_references` 而失败；
5. 直接错误包括把数组写成 `[0]`，以及引用只允许叶子字段时仍引用父对象；
6. 当前 S1 模型请求的 Human Prompt 约 47,216 字符，主要由以下对象组成：
   - `objective_result`：29,532 字符；
   - `confirmed_customer_context`：10,317 字符；
   - `existing_policy_snapshot`：4,159 字符。

这说明故障不能只归因于模型能力：通用 `WorkflowAgent` 当前把完整 Workflow 输入放进每个
Node，S1 又需要生成精确字符串引用，长上下文、重复事实和不够明确的模型合同共同提高了失败
概率。

进一步核对源码后还发现：

- _claim_scenario_handler() 最终只把 confirmed_customer_context 和当前 plan 交给
  formalize_claim_scenarios()；
- formalize_claim_scenarios() 只校验 confirmed context 叶子事实引用和当前方案的
  offer/plan line/责任引用；
- 它并没有使用 raw existing_policy_snapshot、完整 ExistingPolicyPosition 或完整
  ProductOfferSnapshot 来形成最终证据；
- 因此当前 Prompt 虽然包含多份保单结构，却没有形成一份真正可被 Handler 复核的“整体保障
  证据”。这次不能只删除数据，还必须补上确定性统一证据视图和短证据 ID。

另一个独立风险是：第一次响应能解析、但 Tool 外壳缺字段时，当前协议修正会携带完整被拒绝
Tool Call，令第二次输入继续增大。节点投影会显著缩短初始 Prompt，S1 固定三项也会缩短输出；
后续实现时仍应确认协议修正只携带纠错所需的有界结构，不要重新塞回整份长参数。完整坏参数
继续留在专用诊断日志，不进入修正 Prompt。

## 4. 强制规范对本设计的约束

已完整阅读 `TOOL_CALL_RELIABILITY_GUIDE.md` 2.10。后续设计和代码至少必须满足：

1. 完整 `TaskInstance`、权威 Workflow 输入、Handler 输入、持久化和诊断日志继续保留；
2. 模型输入投影只是模型可见视图，不能删除权威数据或降低 Handler 校验；
3. 公共层提供投影接口、强类型结果检查、失败关闭、可观测性和大小度量；
4. 保险领域提供每个 Node 的确定性字段映射，公共层不得硬编码保险字段；
5. 投影器只能同步、无副作用地读取当前 `SkillExecutionContext` 的可信快照，不调用 LLM、
   Repository、数据库、外部接口或 Handler；
6. 投影器失败必须在模型调用和 Handler 之前失败关闭，不能静默回退到完整大输入；
7. 模型可见数据使用封闭、强类型的 Pydantic Model，禁止任意 `dict[str, Any]`；
8. 完整投影前输入、投影后输入、投影器身份、大小变化和异常必须进入诊断日志；
9. 模型可见 JSON 的控制包装默认不超过三层；自然领域对象可以保留必要嵌套；
10. 不把模型上下文压缩误写成审计数据删除或权限收窄；
11. 断代切换后不得在投影失败时回放旧的完整模型输入格式。

## 5. 初步公共架构方向

当前建议采用“公共机制 + 领域投影器 + 权威 Handler”三层结构：

```text
完整 SkillExecutionContext
  ↓
公共 WorkflowAgent 调用已注册的 Node 模型输入投影器
  ↓
保险领域投影器返回封闭、强类型、只读的 NodeModelContext
  ↓
公共层重新校验、记录大小和投影身份
  ↓
WorkflowAgent 只把 NodeModelContext 放入当前模型请求
  ↓
模型生成当前 Skill Tool 参数
  ↓
原有权威 Skill input_model 与 Handler 使用完整 SkillExecutionContext 复核
```

公共层暂定需要承担：

- 投影器注册和启动期成对校验；
- 投影结果必须是指定 Pydantic Model；
- 同步、无副作用调用和 awaitable 拒绝；
- 投影异常失败关闭；
- 投影前后字符数、结构摘要和完整故障日志；
- 当前请求使用投影，持久化审计不受影响；
- 没有投影器的存量 Node 暂时保持当前行为，但保险方案本次改造的 Node 不保留旧格式回退。

领域层暂定需要承担：

- 明确每个 Node 真正需要的字段；
- 合并重复来源并选择权威来源；
- 生成稳定的成员、保单、方案和证据引用目录；
- 不在投影器里做新的业务推断；
- 给每份投影定义用途明确的封闭 Model。

本节是调研初期方向。20 个 Node 梳理后的最终装配位置、失败语义和断代范围见第 13 节；
S1 和统一保单证据的最终建议见第 14、15 节。本轮不写代码。

## 6. 分步计划和当前状态

| 步骤 | 工作内容 | 状态 | 当前记录 |
| --- | --- | --- | --- |
| 1 | 阅读强制规范，检查工作区和已有交接资料 | 已完成 | 已完整阅读可靠性指南；已确认脏工作区和现有浅层 Capability 转换机制 |
| 2 | 梳理三份 Workflow 的 20 个 Node、Agent 模式、输入、依赖和输出 | 已完成 | 已逐项核对 9+6+5 个 Node；其中 9 个调用 WorkflowAgent，O3 已改为确定性 Handler，另 10 个不调用模型 |
| 3 | 设计公共 Workflow Node 模型输入投影机制 | 已完成 | 已确定公共层、领域层、Handler 的职责，推荐绑定在 SkillBinding |
| 4 | 设计 S1 三情景 G10 和统一保单证据视图 | 已完成 | 已确定三种固定情景、证据来源优先级、短 ID 引用和后续 S4 处理方式 |
| 5 | 对其它 Node 给出分级投影与压缩方案 | 已完成 | 已为 9 个实际调用模型的 Node 列出保留、删除和投影视图，并已完成生产代码绑定；O3 已改为确定性 Handler |
| 6 | 完整更新交接文档并静态复核 | 已完成 | 生产代码、V15 Blueprint 和 Service/Capability 版本已同步；已完成本轮最终静态复核 |

### 6.1 本次 S1 示范开发步骤

以下记录的是前一阶段已经完成的 S1 示范开发，不是当前剩余范围。

本表只记录本次获准实施的“公共投影基础能力 + S1”范围。其它节点由后续开发者参照 S1
实现，不得在本次顺手修改。

| 步骤 | 工作内容 | 状态 | 完成标准 |
| --- | --- | --- | --- |
| A | 检查脏工作区、现有公共 Workflow 改动和 S1 权威数据读取范围 | 已完成 | 已确认相关文件有用户改动，后续只做叠加式修改 |
| B | 更新本文，冻结本次范围、已确认决定和中断后接手顺序 | 已完成 | 本表、8.1～8.3 和实际完成记录保持同步 |
| C | 实现公共 Skill 模型上下文投影基础能力 | 已完成 | SkillBinding 可选绑定强类型投影器；投影失败关闭；完整 Handler 上下文不变 |
| D | 实现 S1 精简证据视图和固定三情景 Tool/Result 合同 | 已完成 | 模型不再收到三份宽对象，也不再手写 JSON Pointer |
| E | 将 S1 绑定投影器并把保险方案 Workflow/Skill 基线切到 V15 | 已完成 | S1 无旧大输入回退；其它节点不改投影逻辑 |
| F | 静态检查源码和文档，完成交接 | 已完成 | 未修改或运行测试；已记录实际文件、风险和后续节点工作 |

### 6.2 本次继续执行的 V15 完成步骤

| 步骤 | 工作内容 | 状态 | 完成标准 |
| --- | --- | --- | --- |
| G | 完成 M5/M6/M9/O1/O2/O4/S2/S3 的封闭 `node_context` Model、projector 和 SkillBinding | 已完成 | 9 个实际调用模型的保险 Node 均有成对绑定；完整 Handler 输入不变 |
| H | 将 O1、S1、M9 接入统一保单证据的确定性子视图 | 已完成 | 模型不再接收重复原始保单结构；API 快照权威、profile-only 和续保未知状态保留 |
| I | 将 O3 改为确定性本地产品目录首轮生成及后续冻结快照复用 | 已完成 | O3 使用 `EmptySkillInput` + `DISABLED` Handler；后续校验 fingerprint/as_of 后复用 |
| J | 将 M9 `product_explanations` 改为按 `plan_line_id` 的封闭集合 | 已完成 | Handler 拒绝未知、重复和缺项，最终 `SalesConversationScript` 保留关联 ID |
| K | 将保险方案 Service/Capability 升为 10，并新增三份 V15 Blueprint | 已完成 | Service、Capability 和三个 Workflow/Skill 身份一致；V14 Blueprint 仅保留历史 |
| L | 更新本文并做最终静态复核 | 已完成 | 仅做 AST、差异格式和一致性检查；不添加、修改或运行测试 |

## 7. 工作区基线

开始时 `git status --short` 显示大量已有修改，包括：

- `business/src/business_platform/workflows/agent.py`；
- `business/src/business_platform/workflows/models.py`；
- 保险方案 `models.py`、`rules.py`、`workflow.py`；
- 三份 V14 Blueprint；
- `TOOL_CALL_RELIABILITY_GUIDE.md`；
- 多份既有工作进度文档和测试文件。

上述状态是本事项开始时的脏工作区基线，不表示当前仍全部只读。用户授权后，本轮只在既有
改动上叠加公共 Workflow 投影代码、S1 代码和本文，不回退或整理其它未提交改动。

## 8. 开发决定与剩余实施选择

### 8.1 用户已经确认的开发决定

以下事项已在 2026-08-31 得到用户明确确认，后续开发者应直接按这些决定实现，不要重复询问
或恢复旧方案：

1. “客户身故、患病”的核验对象是当前方案涉及的全部被保险成员。S1 对这些成员做汇总核验，
   不自行猜一个“主客户”，也不只核验家庭经济支柱。
2. 正式档案保单中独有的责任字段可以展示，但必须标明它没有经过本次 API 快照复核。它只能
   支持 advisory 或 evidence_insufficient，不能单独支持明确的正面或负面结论。
3. 投影后的字符不设置硬上限。公共层不因字符数失败、不自动截断，但仍记录投影前后字符数、
   减少比例和 Provider 实际 input token，供排障和后续优化使用。
4. O3 在第一个 Workflow Run 生成并冻结 ProductOfferSnapshot；后续 Workflow Run 允许直接
   确定性 REUSE，不再让模型重复选择 reuse。
5. 本次采用断代升级，目标版本从 V14 更新为 V15。旧 V14 运行中任务不兼容 V15 合同，不为
   它们增加恢复、转换或数据库兼容分支。
6. M9 的 product_explanations 在本次一起改成按 plan_line_id 提交的封闭记录。Handler 必须
   校验 plan_line_id 唯一、没有未知项，并且与最终方案的 plan_line_id 集合完全一致，不能
   缺项或多项。

### 8.2 用户随后确认的实施选择

以下问题是在把上述决定映射到当前源码时新发现的，并已在 2026-08-31 得到用户确认：

1. O3 第一个 Workflow Run 的 ProductOfferSnapshot 也从本地临时产品目录确定性生成。当前
   目标是先跑通流程，临时
   数据源本来就只包含中国平安产品，这样 O3 可以整体改为 DISABLED，后续 Run 直接复用同一
   快照，不必为“首轮 AI、后续非 AI”扩展公共 Runtime 的条件执行协议。
2. M9 的 plan_line_id 封闭记录既约束模型提交的 FinalDeliverableDraft，也保留到最终
   SalesConversationScript.product_explanations。最终结果保留
   plan_line_id + explanation；否则 Handler 排序后又把关联 ID 删除，调用方仍无法可靠判断
   每条解释对应哪个产品。
3. 当前保险方案 Service 和 Primary Capability 使用独立的版本 9，并不使用 Workflow 的
   V14。第 2 项会改变最终 Capability 输出合同，因此 Service/Capability 从 9 断代升到 10。
4. 后续完整 V15 实现同时新增三份 V15 Workflow Blueprint，并保留 V14 历史版本。
5. “投影字符不设置硬上限”只适用于发给模型的 node_context。S1 Tool 输出仍建议保留字段级
   约束，例如每个情景最多 5 个 gaps、5 个 next_actions，文本保持明确的 max_length，证据
   ID 数量不得超过本次证据目录。

### 8.3 上一阶段开发范围（已完成）

上一阶段用户只授权开发：

1. 公共 Skill 模型上下文投影基础能力；
2. S1 analyze-claim-scenarios 的模型输入投影、统一证据视图、固定三情景合同及相邻确定性
   复核；
3. 为上述断代合同把保险方案 Workflow/Skill 基线切到 V15；
4. 持续更新本文。

本节明确不开发 O3、M9、Service/Capability 10、其它 9 个 AI Node 或 V15 Blueprint。该范围已在
后续继续执行中完成；公共能力按 Skill 逐项启用：S1 一旦绑定投影器就必须使用投影结果且失败关闭；
未绑定的其它节点当时暂时沿用当前请求结构，这不是 S1 的兼容回退。

### 8.4 当前继续执行范围

本次根据用户“继续执行其中未完成的工作”的授权，直接完成第 8.2 节已经确认、且 8.3 节当时
留给后续开发者的生产代码和文档事项：

1. 为 M5、M6、M9、O1、O2、O4、S2、S3 增加封闭模型输入 `node_context` 和确定性 projector；
2. 将 O1、S1、M9 接入按用途裁剪的统一保单证据子视图；
3. 把 O3 改为 `DISABLED` 确定性本地产品目录 Handler，首 Run 生成、后续 Run 校验并复用冻结快照；
4. 把 M9 `product_explanations` 改成按最终方案 `plan_line_id` 的封闭完整集合；
5. 将保险方案 Service/Primary Capability 从 9 断代升到 10；
6. 新增三份 V15 Workflow Blueprint，保留 V14 历史文件；
7. 保持用户既定约束：不添加、修改或运行测试，不做 V14/V15 兼容和数据库兼容。

## 9. 中断后接手顺序

1. 先查看第 6.2 节，从第一个“进行中”或“待开始”步骤继续，不重复已完成工作；
2. 运行 `git status --short`，不得回退既有工作区修改；
3. 完整阅读强制可靠性指南和本文；
4. 以当前 V14 `workflow.py`、`models.py`、`rules.py` 和三份历史 Blueprint 作为升级基线，
   新合同、Workflow 和 Skill 目标版本统一为 V15；
5. 每完成一个步骤，立即更新第 6 节状态，并在本文追加详细成果；
6. 本轮不修改或运行测试；如果继续扩大业务语义或公共合同范围，仍需先取得用户授权；
7. 不修改 DeerFlow、LangChain、LangGraph；
8. 发现需要改变 G10 业务范围、存量保单权威顺序或公共失败语义时，先向用户确认。

## 10. 实际完成记录

### 2026-08-31：步骤 1 完成，步骤 2 开始

已经完成：

- 完整阅读 `TOOL_CALL_RELIABILITY_GUIDE.md` 2.10；
- 阅读既有浅层 Capability 转换和 WorkflowAgent 上下文压缩交接资料；
- 检查 `git status --short`，确认已有大量未提交工作；
- 确认本轮只新增本文，不修改源码、测试、Blueprint 或其它文档；
- 从三份 V14 Blueprint 建立 9 个主 Workflow Node、6 个客观子 Workflow Node、5 个主观
  子 Workflow Node 的完整清单；
- 记录用户已经确认的整体保障、三类 G10 情景、公共组件和后续并发拆分方向。

已经完成：

- 逐 Node 核对模型是否参与、当前 Prompt 实际可见数据、依赖输出、权威 Handler 读取范围和
  可以安全删除的字段；
- 完成公共接口、失败语义、日志和装配位置的设计；
- 完成 S1 固定三情景、统一保单证据视图和短证据 ID 的设计；
- 完成全部 20 个 Node 的改造判断和 9 个 AI Node 加 O3 确定性路径的详细方案。

正在进行：

- 只对本文做静态复核并检查 Git 状态。

尚未进行：

- 任何源码实现；
- 任何测试代码修改；
- 任何测试或构建命令；
- 任何 V15 源码实现。

### 2026-08-31：步骤 2～6 完成，设计工作交接

已经完成：

- 按当前 V14 源码确认全部 20 个 Node 的执行方式；
- 确认 9 个 REQUIRED WorkflowAgent Node 需要投影，O3 已改为 DISABLED 确定性 Handler，另外 10 个 Node 不调用模型；
- 确认公共机制推荐绑定在 SkillBinding，并通过 Workflow 局部 Registry 交给
  WorkflowAgent；
- 确认完整 Task 和 Handler 上下文不变，只有模型可见 node_context 被压缩；
- 确认 S1 使用一份确定性保单证据视图，不再接收四份重复原始结构；
- 确认 S1 断代收窄为 death、disease、renewal_failure 三项；
- 确认模型改用短证据 ID，Handler 再映射正式审计引用；
- 为其它 9 个实际调用模型的 Node 写出保留和删除字段方案；
- 写出后续预计修改文件、编码顺序、完成标准和当时需要用户确认的选择；
- 静态检查本文章节和 Git 状态。

交接状态：

- 设计和文档工作已完成；
- 源码实现尚未开始；
- 本轮没有修改或运行测试；
- 第 8.1、8.2 节事项已经全部确认。后续开发者不能重复本轮调研，应按第 8.3 节范围和第
  6.1 节状态继续。

### 2026-08-31：用户确认断代开发决定

已经完成：

- 确认 S1 汇总核验当前方案涉及的全部被保险成员；
- 确认正式档案独有责任只能作为未复核补充证据；
- 确认模型投影不设置字符硬上限，但继续记录大小和 token；
- 确认 O3 后续 Workflow Run 使用确定性 REUSE；
- 确认目标版本从 V14 断代升级为 V15；
- 确认 M9 product_explanations 改为按 plan_line_id 提交的封闭记录；
- 第 17、18 节标题改为分别表达“开发顺序”和“代码落点”。

随后已经确认的事项：

- O3 第一个 Run 是否也改成确定性产品目录；
- plan_line_id 是否保留到最终 SalesConversationScript；
- Service/Capability 独立版本 9 是否需要升到 10；
- 后续实现是否同步新增 V15 Blueprint；
- node_context 无字符硬上限是否仍允许 Tool 输出保留字段级数量和长度约束。

### 2026-08-31：五项实施选择确认并开始 S1 示范开发

用户已经接受上一小节列出的五项建议。为了避免多人同时修改同一批节点，本次开发范围进一步
收窄为公共投影基础能力和 S1：

- 本次实现公共 Skill 模型上下文投影的注册、校验、执行、失败关闭和诊断；
- 本次实现 S1 精简证据视图、固定三情景合同、短证据 ID 和相邻 S4 适配；
- 本次将保险方案 Workflow/Skill 基线切到 V15；
- O3、M9、Service/Capability 10、其它 AI Node 和 V15 Blueprint 留给后续开发者；
- 不修改测试，不运行测试或构建；
- 已检查工作区，相关公共 Workflow 和保险文件都有用户既有改动，必须叠加修改，不能覆盖。

### 2026-08-31：继续完成剩余 V15 实现

用户授权继续执行本文未完成的工作后，已完成：

- 在 `plan_recommendation/model_context.py` 中补齐 M5、M6、M9、O1、O2、O4、S2、S3 的封闭
  `node_context` Model 和确定性 projector；9 个实际调用模型的保险 Node 均已在 `SkillBinding`
  中成对绑定，O3 因改为 `DISABLED` 不再调用模型；
- 将 O1、S1、M9 的模型输入接入统一保单证据的按用途子视图，保留 API 快照权威和 profile-only/
  续保未知等证据缺口；
- 将 O3 改为 `build_local_product_offer_snapshot()` 确定性生成/复用，首 Run 生成本地中国平安
  临时产品目录，后续 Run 校验 `snapshot_id`、`fingerprint`、`as_of` 后复用，不再暴露生成/复用
  Tool；
- 将 M9 `product_explanations` 改为 `plan_line_id + explanation` 的封闭记录，Handler 校验唯一、
  无未知项且与最终方案行集合完全一致，最终结果保留 `plan_line_id`；
- 将保险方案 Service/Primary Capability 版本从 9 断代升到 10，并新增三份 V15 Blueprint；
- 更新保险方案 README、Workflow Blueprint 索引、Service Design 和本文，使当前实现范围与 V15
  合同一致。

本次未添加、修改或运行测试；也未修改 DeerFlow、LangChain 或 LangGraph。剩余工作只包括未来真实
产品/报价 API 的新版本契约，以及按用户约束明确不执行的测试/构建验证。

## 11. 这次所说的“节点级模型输入投影”到底是什么

它和已经完成的“模型 Tool 入参转成权威 Capability 入参”不是同一件事。

前一个机制解决的是：模型生成的 Tool JSON 如何使用较浅的合同，再由确定性代码转换成
Handler 真正需要的完整业务输入。

本次机制解决的是：在模型生成 Tool JSON 以前，WorkflowAgent 应该把哪些业务证据放进
HumanMessage。当前 WorkflowAgent._request_payload() 会把 context.input_data 和
context.dependency_outputs 原样放进去，所以每个 AI Node 都看见整份任务输入和全部直接依赖
输出。S1 因而收到了完整 confirmed_customer_context、existing_policy_snapshot 和
objective_result，即使它实际只需要其中很少一部分。

这次改造必须保持以下边界：

1. TaskRepository、TaskInstance、Subworkflow 输入、Handler 上下文和审计数据仍保留完整值；
2. 只有发送给当前 Node 模型的视图变小；
3. Tool Schema 仍由当前 SkillDefinition.input_model 生成；
4. Handler 仍用完整 SkillExecutionContext 和权威 Pydantic Model 复核；
5. 投影失败不能回退到旧的大 Prompt；
6. 不让模型承担“从四份重复对象里选择谁更可信”的工作。

可以把它理解为：完整数据继续留在保险柜里，模型每次只拿到完成当前一项工作所需的复印件。

## 12. 20 个 Node 的完整盘点

### 12.1 主 Workflow：9 个 Node

| Node | 作用 | 执行方式 | 是否需要模型输入投影 | 结论 |
| --- | --- | --- | --- | --- |
| M1 load-customer-profile-snapshot | 冻结正式客户档案 | DISABLED + READ Handler | 否 | 不调用 WorkflowAgent |
| M2 load-existing-policy-snapshot | 调 API 冻结存量保单双快照 | DISABLED + READ Handler | 否 | 不调用 WorkflowAgent |
| M3 reconcile-loaded-context | 比较档案保单与 API 保单 | DISABLED Handler | 否 | 不调用 WorkflowAgent |
| M4 review-loaded-context | 组装确认内容并等待人工确认 | DISABLED + Rule/Human | 否 | Human Prompt 可能长，但不消耗 LLM token |
| M5 complete-customer-context | 判型、主题、预算及最多三轮补全 | REQUIRED WorkflowAgent | 是，高优先级 | 只给当前未解决字段、当前轮答案和必要客户摘要 |
| M6 review-completed-customer-context | 审核并冻结任务内客户上下文 | REQUIRED WorkflowAgent | 是，高优先级 | 首版只需 no-op 说明；修改轮只给当前 Candidate 和明确意见 |
| M7 design-objective-insurance-plan | 调客观方案 child | MAPPER Subworkflow | 否 | Mapper 需要完整数据，但数据不进入模型 |
| M8 adjust-insurance-plan | 调主观调整 child | MAPPER Subworkflow | 否 | Mapper 需要完整数据，但数据不进入模型 |
| M9 assemble-final-deliverable | 生成销售话术和下一步行动 | REQUIRED WorkflowAgent | 是，最高优先级 | 只给最终方案说明视图、风险与待办，不给四套原始结果 |

### 12.2 客观方案 child：6 个 Node

| Node | 作用 | 执行方式 | 是否需要模型输入投影 | 结论 |
| --- | --- | --- | --- | --- |
| O1 analyze-existing-policy-position | G02 存量保单、缺口和重复风险 | REQUIRED WorkflowAgent | 是，高优先级 | 使用统一精简保单证据视图 |
| O2 build-preliminary-insurability-constraints | G03 初步可投性 | REQUIRED WorkflowAgent | 是，高优先级 | 只给成员健康、职业、年龄和目标保障维度 |
| O3 load-eligible-product-offers-snapshot | 首轮生成、后续复用产品快照 | DISABLED Handler | 否 | 首 Run 由本地目录确定性生成；后续校验 fingerprint/as_of 后复用 |
| O4 design-coverage-product-and-core-structure | 选择保障、产品和结构 | REQUIRED WorkflowAgent | 是，最高优先级 | 给精简目标、约束、产品目录和当前反馈 |
| O5 calculate-premium | 确定性计算保费 | DISABLED Handler | 否 | 不调用 WorkflowAgent |
| O6 assemble-objective-plan | 装配完整客观 Candidate | DISABLED + Rule/Human | 否 | 不调用 WorkflowAgent |

### 12.3 主观调整 child：5 个 Node

| Node | 作用 | 执行方式 | 是否需要模型输入投影 | 结论 |
| --- | --- | --- | --- | --- |
| S1 analyze-claim-scenarios | 当前 G10 反向核验 | REQUIRED WorkflowAgent | 是，最高优先级 | 固定为身故、患病、续保失败三项；使用统一证据视图 |
| S2 analyze-structure-adjustment-options | G07 结构建议 | REQUIRED WorkflowAgent | 是，高优先级 | 只给当前方案结构、可选项、偏好和反馈 |
| S3 apply-subjective-plan-adjustment | 形成完整调整方案 | REQUIRED WorkflowAgent | 是，最高优先级 | 给可编辑方案视图、S1/S2、产品白名单和保护约束 |
| S4 recalculate-and-revalidate-adjusted-plan | 确定性复算和硬边界检查 | DISABLED Handler | 否 | 不调用 WorkflowAgent，但要适配新的 S1 结果合同 |
| S5 assemble-adjusted-plan | 装配完整调整 Candidate | DISABLED + Rule/Human | 否 | 不调用 WorkflowAgent |

结论：需要新增投影器的是 M5、M6、M9、O1、O2、O3、O4、S1、S2、S3，共 10 个。其它
10 个 Node 不要为了“形式统一”增加无意义投影器。

## 13. 公共组件的推荐设计

### 13.1 为什么推荐绑定在 SkillBinding

推荐把“模型上下文 Model + 投影器”绑定在 SkillBinding，而不是 WorkflowStep：

1. SkillBinding 本来就负责把 SkillDefinition 和 Handler 的实际实现配在一起；
2. 投影器是该 Skill 如何读取上下文、帮助模型生成该 Skill 入参的一部分；
3. WorkflowStep 是可持久化的 DAG 声明，不适合直接保存 Python callable；
4. 同一个 Skill 如果在不同 Workflow 中使用，调用方必须显式绑定投影器，不会借用全局
   函数；
5. 如果同一 Skill 在两个 Node 中真的需要完全不同的模型视图，说明两个 Node 的语义已经
   不同，应拆成不同 Skill，而不是在一个投影器里堆大量 step_id 分支。

公共接口的名称可以在开发时再定，但职责建议固定为以下两项：

- model_context_model：投影结果必须符合的封闭 Pydantic Model；
- model_context_projector：同步、确定性投影函数。

model_context_model 与 model_context_projector 必须成对配置。配置了一半，Catalog 在启动期
直接失败。用户已经确认不设置 maximum_model_context_chars 或同类字符硬上限；公共层只度量
大小，不按字符数拒绝模型请求。

### 13.2 不要直接把完整 SkillExecutionContext 交给投影器

建议公共层先构造一个只读投影来源对象，只包含：

- Workflow 和 Step 的稳定名称、版本；
- input_data 的深拷贝；
- 当前直接依赖输出的深拷贝；
- 当前 Step 暂存的 continuation_state；
- iteration_feedback；
- iteration_number；
- 在 WorkflowAgentDefinition 明确允许时，才提供 memory_context 的深拷贝。

不要把 effect_ledger、Repository、数据库会话、模型客户端或可执行 Handler 放进这个对象。
这样虽然不能从语言层面绝对禁止开发者在投影器里写网络调用，但至少不提供现成的副作用
能力，也不会误复制 SQLAlchemy 资源。

### 13.3 推荐的运行流程

1. Engine 仍构造完整 SkillExecutionContext；
2. WorkflowAgent.prepare_step() 在调用模型前，从当前 Workflow 局部 Registry 取得投影配置；
3. 公共层构造只读 projection source；
4. 同步调用领域 projector；
5. 拒绝 coroutine 或任意 awaitable，防止投影器悄悄变成外部任务；
6. 使用 model_context_model.model_validate() 再校验一次结果；
7. 用 canonical JSON 计算投影前、投影后字符数和 fingerprint；
8. _request_payload() 只放 active_step、instruction、node_context 和 iteration_number；
9. 模型生成 Tool Call 后，仍由原 SkillDefinition.input_model 和 Handler 完整复核。

新的模型消息建议保持以下控制层级：

    root
      instruction
      active_step
      node_context

node_context 内可以有领域数组，但不要再出现
task.input_data.confirmed_customer_context.working_customer_context.profile 这一类多层控制包装。

### 13.4 断代范围和回退规则

公共能力可以继续让其它未改造 Workflow 不配置投影器；当前保险方案的 9 个 REQUIRED、实际
调用模型的 Skill 已逐一成对绑定 projector，O3 已是 `DISABLED` 确定性 Handler。这样：

- 其它业务不会因为本次保险改造被迫同时重写；
- 本次改过的 9 个保险 AI Node 缺少投影器时会在启动期失败；O3 不适用该约束；
- 保险 Node 投影失败时绝不回退到完整 input_data/dependency_outputs；
- 不保留旧 S1 Tool 合同兼容分支。

当前没有新增只声明不执行的 `WorkflowAgentDefinition.require_model_context_projection` 开关；
绑定关系由各 Workflow 的 `SkillBinding` 显式表达并由公共 Catalog 校验。

### 13.5 失败语义

建议新增明确的 WorkflowAgentModelContextProjectionError，至少区分：

- projector_binding_incomplete；
- projector_return_type_invalid；
- projector_validation_failed；
- projector_returned_awaitable；
- projector_execution_failed。

这些都是服务端确定性代码或数据合同错误，不是模型 Tool 协议错误，因此：

- 不消耗 max_protocol_attempts；
- 不生成 Tool 修正消息；
- 不调用 Handler；
- 不重试 LLM；
- 由现有 Workflow 最深层失败路径生成同一个 WorkflowFailure；
- 完整异常和原始上下文进入受限诊断日志；
- 面向任务错误只保存稳定 reason_code 和简明说明。

### 13.6 日志和大小度量

建议增加两个专用事件：

1. workflow_agent_model_context_projected；
2. workflow_agent_model_context_projection_failed。

成功事件至少记录：

- task_id、step_id、Workflow/Skill 精确版本；
- projector callable 身份和 model_context_model 身份；
- 投影前 canonical JSON 字符数；
- 投影后 canonical JSON 字符数；
- 减少比例；
- 投影结果 fingerprint；
- 完整 projection source 和投影结果。

失败事件还要记录完整堆栈。因为这些日志包含客户资料，部署方必须限制读取权限、保存时长和
外发范围。不能为了“安全”在代码里删除排障必需的完整现场，再导致同类问题无法复盘。

字符数只是模型调用前可确定的度量值，不等于 Provider token。用户已确认不根据字符数阻断
请求；Provider 返回 usage 后仍保留实际 input token，才能判断投影是否真的有效。

## 14. 精简保单证据视图

### 14.1 四份重复保单表达是什么

当前 S1 Prompt 中至少出现四种保单表达：

1. confirmed_customer_context.working_customer_context.profile.policies；
2. existing_policy_snapshot.policies；
3. objective_result.existing_policy_position；
4. objective_result.plan.existing_policy_actions。

它们的性质不同：

- 第一份是正式档案中的旧记录；
- 第二份是本任务冻结的 API 规范化快照；
- 第三份是 O1 对快照的派生判断；
- 第四份是方案中固定的 KEEP 动作。

把四份都给模型并不会增加权威性，反而让模型自己判断哪个字段可信、哪个只是派生结果。统一
证据视图必须由 Python 确定性生成。

### 14.2 权威来源顺序

本设计沿用 M3 已经落地的规则：

1. API 的 ExistingPolicySnapshot 是保单存在性、身份、状态、日期、保额、保费和理赔状态的
   权威来源；
2. profile.policies 与 API 冲突时，使用 API 值，并在证据缺口中保留冲突说明；
3. 只出现在 profile.policies 的保单不计入现有保障，不伪装成有效保单，只记录
   profile_only_policy_not_counted；
4. 只出现在 API 的保单正常计入；
5. profile.policies 独有、API 没有对应字段的责任信息，可以作为
   profile_supplemental_unverified 展示，但不能单独支持明确结论；
6. ExistingPolicyPosition 和 existing_policy_actions 都是派生判断，不能覆盖事实，也不再
   原样复制进 S1 模型输入。

### 14.3 建议的内部统一证据记录

保险领域可以先构造一份内部 CanonicalExistingPolicyEvidence，再由 O1、S1、M9 的投影器取
各自需要的子集。每条记录建议包含：

- policy_evidence_id：稳定短 ID，模型只引用它；
- policy_id；
- product_name、policy_category、insurer；
- policyholder_member_id、insured_member_id；
- status、is_effective；
- sum_assured；
- effective_date、coverage_end_date、payment_end_date、next_due_date；
- coverage_term、payment_completed；
- beneficiary；
- claim_status、accumulated_claim_count、accumulated_claim_amount；
- responsibility_evidence；
- responsibility_evidence_source；
- evidence_warnings。

内部记录可以保留 annual_premium 供 O1 使用；S1 投影时可以删除保费字段。不要因为要复用就
迫使所有 Node 看同一份最大视图。

续保相关数据目前并不完整。coverage_term、coverage_end_date 和 next_due_date 不能直接证明
“保证续保”，也不能把“下次缴费”误写成“续保”。证据视图应明确
renewal_terms_known=false 或 renewal_evidence_status=unknown，而不是让模型从产品名称猜。

### 14.4 S1 实际收到的扁平证据

S1 的 node_context 建议只包含以下数组，每条数组元素尽量是扁平记录：

- scenario_subjects：本次核验涉及的成员；
- customer_facts：健康、家庭角色等经过确认的事实，使用 fact_id；
- policy_evidence：统一存量保单证据，使用 policy_evidence_id；
- plan_evidence：当前方案产品和责任，使用 plan_evidence_id；
- coverage_summary：按成员和保障维度汇总的现有保额、计划新增保额和已知缺口；
- evidence_gaps：缺失责任、续保条款未知、来源冲突等；
- workflow_feedback：只保留当前轮明确修改意见；
- as_of。

不要把 objective_result、confirmed_customer_context、existing_policy_snapshot 作为任何一个
字段再嵌回 node_context，否则只是换了字段名，问题没有解决。

coverage_summary 由确定性代码按 PolicyCategory/CoverageDimension 映射和金额规则计算，模型
只解释，不自行求和。

## 15. S1 的三情景断代简化方案

### 15.1 固定核验范围

当前 S1 只核验：

1. death：如果方案涉及的客户成员身故，当前整体保障是否有证据支持预期作用；
2. disease：如果方案涉及的客户成员患病，当前整体保障是否有证据支持预期作用；
3. renewal_failure：如果依赖续保的保单无法续保，当前整体保障是否出现明显缺口。

不再允许模型自由生成任意数量、任意名字的 scenario。后续业务专家列出具体项目后，再拆成
多个小 Node 并并发执行；当前版本不提前实现未来规则。

### 15.2 推荐替换现有 Tool Draft

现有 ClaimScenarioAnalysisDraft.findings 是无限制自由数组，还要求模型填写 scenario、
member_id、JSON Pointer 和责任引用。建议断代替换为固定三个字段：

    ClaimScenarioAnalysisDraft
      death: ClaimScenarioCheckDraft
      disease: ClaimScenarioCheckDraft
      renewal_failure: ClaimScenarioCheckDraft
      summary

每个 ClaimScenarioCheckDraft 只让模型提交：

- affected_member_ids；
- evidence_conclusion；
- fact_evidence_ids；
- policy_evidence_ids；
- plan_evidence_ids；
- explanation；
- gaps；
- next_actions；
- affects_core_plan。

evidence_conclusion 建议使用不会冒充正式理赔结论的四值枚举：

- supported_by_current_evidence；
- partially_supported；
- not_supported_by_current_evidence；
- evidence_insufficient。

每个文本字段和数组都要有明确上限。具体上限由开发前结合真实家庭成员数和产品数确认，不要
继续保留无限 findings。

固定三个字段有四个直接好处：

1. 不会漏掉某一种情景；
2. 不会重复生成十几条近义情景；
3. Tool JSON 层级稳定在外壳、skill_input、情景对象三层左右；
4. 输出变短后，协议修正不再把一大段 findings 重复送回模型。

### 15.3 不再让模型手写 JSON Pointer

当前错误中的 fact_references=[0] 和父对象路径问题，本质是把“找到正确证据路径”的机械工作
交给了模型。

建议由投影器为每条事实生成短 ID，例如：

- fact:M001:health；
- fact:M001:economic_pillar；
- policy:P001；
- plan:LINE001；
- plan:LINE001:responsibility:重大疾病。

模型只选择这些 ID。Handler 根据本次投影时使用的同一证据目录，把 ID 映射回权威对象和审计
引用。未知 ID 直接返回明确的业务校验错误，但模型不再需要拼写长 JSON Pointer。

模型可见 ID 应稳定、短且无歧义；不要使用数组位置 0、1、2，因为顺序变化会让旧引用指向
另一条记录。

### 15.4 Handler 的确定性规则

新的 formalize_claim_scenarios() 建议执行：

1. 恢复固定 death、disease、renewal_failure 三项；
2. 校验 affected_member_ids 都在 scenario_subjects；
3. 校验所有 evidence ID 都在本次证据目录；
4. 把短 ID 转为正式审计引用；
5. 为三项生成稳定 finding_id/check_id；
6. supported 或 not_supported 结论必须具有对应情景所需的事实和保单/方案证据；
7. 只有 profile_supplemental_unverified 时，结论最多为 partially_supported 或
   evidence_insufficient；
8. renewal_terms_known=false 时，不允许生成 supported_by_current_evidence；
9. 固定写入“不是正式理赔结论”的边界；
10. 不允许模型生成 totals、fingerprint 或系统 ID。

### 15.5 S4 如何适配，避免全流程陷入死循环

当前 S4 会把 affects_core_plan=true 的 DETERMINISTIC_CONFLICT 变成 blocking issue。新合同
建议改成：

- not_supported_by_current_evidence 且引用当前仍存在的 plan_evidence，才可以成为可通过
  修改方案解决的 blocking issue；
- 只引用存量保单、资料缺失或续保条款未知的问题，进入 validation warning 和 next action，
  不强迫 S3 无限改产品；
- evidence_insufficient 和 partially_supported 只作为警告；
- 如果 S3 已删除或修改了相关 plan evidence，S4 降级为待人工复核；
- supported_by_current_evidence 也必须保留“基于当前证据，不是正式理赔结论”。

这样既保留整体保障核验，又符合当前“先跑通全流程”的目标。

### 15.6 后续拆并发 Node 时如何复用

将来可以把 S1 替换为三个并行 Node：

- check-death-protection；
- check-disease-protection；
- check-renewal-failure。

再增加一个确定性聚合 Node。当前的 scenario_subjects、customer_facts、policy_evidence、
plan_evidence 和 ClaimScenarioCheck 结果都可以继续复用，所以现在不要把三个情景写成一大段
只适用于单 Node 的自由文本。

## 16. 9 个 AI Node 与 O3 确定性路径的详细方案

### 16.1 M5 complete-customer-context

保留：

- initial_request_text；
- 当前 CustomerContextCompletionState 的客户摘要，但删除 policies；
- 当前仍未解决的高风险字段及当前值；
- 当前 round_number；
- 本轮 customer_context_answer；
- 已有客户类型候选、主题和预算确认状态；
- 允许提问的字段路径目录。

删除：

- M4 的 source_snapshot、完整 existing_policy_snapshot、differences、display_text；
- 已经解决且与当前轮无关的 field_states；
- snapshot_id、fingerprint、revision 等模型不能修改的字段；
- 旧轮回答全文，旧轮事实已在 continuation_state 中合并。

建议结果：模型只判断当前还缺什么，不再每一轮重新阅读完整加载基线。

### 16.2 M6 review-completed-customer-context

首个 Candidate：

- 只给 M5 的可审核摘要；
- 明确 operation=create_initial_candidate；
- allowed_changes 为空；
- 模型只生成简短 reasoning，changes 必须为空。

收到人工修改意见后：

- 给当前 ConfirmedCustomerContextSnapshot 的可编辑字段视图；
- 给精确 feedback.instructions；
- 给根据 instructions 确定性生成的 allowed_change_fields；
- 只给允许修改字段的当前值和必要成员身份。

删除：

- M5 的完整历史、旧 Candidate 列表；
- 未点名字段的大对象；
- fingerprints 和内部 Review ID。

当前 Handler 在首轮会丢弃模型提交的 changes，这说明首轮模型工作本来就很少。以后如果公共
Runtime 支持“首轮确定性、修改轮 AI”的分支，可再拆开；本次先用极小投影，不擅自改拓扑。

### 16.3 O1 analyze-existing-policy-position

保留：

- 第 14 节统一保单证据视图；
- 按成员/保障维度的 coverage needs 和已知缺口；
- focus_topic；
- 当前 Workflow feedback。

删除：

- profile.policies 原始结构；
- existing_policy_snapshot 原始结构；
- field_states、客户类型候选、预算确认元数据；
- product_offer_snapshot、完整方案和保费计算。

O1 Tool 继续只输出判断，KEEP、保费年化和金额汇总仍由 Handler 计算。

### 16.4 O2 build-preliminary-insurability-constraints

保留：

- member_id、年龄、健康摘要、家族史、职业、职业风险等级、社保情况；
- 每个成员拟讨论的 CoverageDimension；
- 关键未知项；
- focus_topic；
- 必要时只给与保额规模有关的家庭收入摘要。

删除：

- 所有存量保单；
- 客户档案中的政策/流程元数据；
- 产品快照；
- 完整财务对象和不参与初步可投性的字段；
- O1/O3 结果，因为 O2 与它们并行。

### 16.5 O3 load-eligible-product-offers-snapshot

O3 已按用户随后确认的决定改为 `DISABLED` 确定性 Handler，不再把产品快照任务交给模型，因而不
需要 `node_context` projector。当前 V15 的处理是：

- 首个 Run 使用 `EmptySkillInput`，由 `build_local_product_offer_snapshot()` 确定性生成只含中国
  平安产品的本地临时目录；
- 后续 Run 从 previous candidate 取得冻结快照，校验 `snapshot_id`、`fingerprint`、`as_of` 和
  业务版本后原样复用；
- 产品 ID、费率字段、可配置责任、期限和 insurer 仍由 Handler 强类型校验，模型不能填写或修改；
- 完整快照继续留在 TaskRepository，O4 只通过自己的 `ObjectivePlanModelContext` 查看所需字段；
- 真实产品 API 是后续新版本事项，不在本 V15 中通过模型或隐式回退接入。

这样既满足“已有 previous snapshot 时确定性 REUSE、完全不调用模型”，也避免为静态
`StepAgentMode` 增加首轮/复用两套模型协议。

### 16.6 O4 design-coverage-product-and-core-structure

保留：

- 成员和 coverage target/gap 的扁平视图；
- O1 的精简存量处置和缺口结论；
- O2 的成员级初步可投性约束；
- O3 的可选产品目录，保留可配置责任、年龄、职业、保额、期限、缴费和价格字段；
- 年度预算上限；
- 当前 focus_topic；
- 后续 Run 的上一版可编辑方案和明确 feedback。

删除：

- 完整 confirmed_customer_context；
- 原始 existing_policy_snapshot；
- O1/O2/O3 的重复摘要、fingerprint 和快照元数据；
- previous objective result 中的完整 premium lines、snapshot references 和 review gate；
- Handler 会计算的 totals、ID 和现有保费。

产品目录虽然可能仍较大，但它是 O4 真正需要的业务信息，不能靠截断删除。应先删除外层重复
对象，再根据当前成员和保障维度确定性过滤不可能使用的 offer。

### 16.7 S1 analyze-claim-scenarios

使用第 14、15 节方案。只给固定三情景所需的扁平事实、统一保单证据、当前方案证据、汇总和
反馈。完全删除三份原始输入对象。

这是第一优先级。目标不是简单把 47,216 字符缩短一点，而是让模型只看一份权威证据目录。

### 16.8 S2 analyze-structure-adjustment-options

保留：

- 当前要调整的 plan editable view；
- 该方案实际选择的 offer 及其可配置选项；
- 投保人、被保险人、受益人、豁免、缴费期等相关偏好和约束；
- 年度预算摘要；
- 当前 Workflow feedback。

删除：

- 未被当前方案使用且与替代选择无关的产品；
- raw existing_policy_snapshot；
- objective_result 的完整 O1/O2/premium/snapshot references；
- confirmed context 中的 field_states 和补全过程元数据。

StructureAdjustmentOptionsDraft.options 目前没有数量上限。后续断代修改时应增加合理上限，避免
S2 又变成新的长输出节点。

### 16.9 S3 apply-subjective-plan-adjustment

保留：

- 当前方案的可编辑 Draft 视图：coverage_allocations、product selections、结构和理由；
- S1 三项固定核验结果；
- S2 结构选项；
- 当前所需 offer 白名单；
- O2 初步可投性约束的精简摘要；
- add-only 和已确认客户上下文不可修改的保护说明；
- 精确 Workflow feedback；
- 当前预算上限。

删除：

- raw existing_policy_snapshot；
- objective_result 的完整 plan 以外的重复字段；
- premium lines、snapshot references、review gate；
- 完整 confirmed_customer_context；
- 上一版 AdjustedInsurancePlanResult 中与可编辑计划无关的 validation 副本。

S3 的 Tool 要提交完整替换方案，因此不能只给“差异”。但应给与 Tool Draft 同形的可编辑视图，
而不是完整 InsurancePlanSnapshot 和所有系统派生字段。

### 16.10 M9 assemble-final-deliverable

保留：

- 客户称呼、家庭关系、focus_topic、annual_budget 的销售摘要；
- 最终 plan 的可解释产品明细；
- 保费总额、预算、假设和 validation warnings；
- S1 三项结论和 evidence gaps；
- S2 已采用/未采用建议摘要；
- 需要销售人员继续核验的保单资料；
- 话术边界和下一步行动要求。

删除：

- M2 source_snapshot 和 normalized_snapshot 原始记录；
- M7 完整 ObjectiveInsurancePlanResult；
- M8 完整 AdjustedInsurancePlanResult；
- 重复的 objective plan、adjusted plan、premium lines、snapshot references；
- 系统 fingerprint、revision、review gate；
- 对销售话术没有意义的内部 calculation_basis。

M9 只生成话术和行动。V15 已把 product_explanations 从无标识字符串数组改为按
plan_line_id 提交的封闭记录，由 Handler 按方案顺序装配，避免模型漏掉某个产品或顺序错乱。
用户已经确认把这项 Tool 合同断代修改纳入 V15。模型必须为每个最终 plan_line_id 恰好提交
一条解释；Handler 拒绝未知、重复或缺失的 plan_line_id。

## 17. 实施顺序与完成记录

本节记录原定实施顺序及本次继续执行后的结果：

1. 公共投影基础能力、统一保单证据视图、S1 固定三情景和 S4 规则：已完成；
2. S3、O4、O1、O2、M9、M5、M6、S2 的封闭 `node_context` 与绑定：已完成；
3. O3 首轮确定性本地目录和后续冻结快照复用：已完成；
4. M9 `plan_line_id` 解释合同、Service/Capability 10 和三份 V15 Blueprint：已完成；
5. 测试、构建和运行验证：按用户约束未执行。

三个批次不是兼容阶段。只要开始切换某个保险 Workflow，就应在同一次代码变更中让该
Workflow 的全部 REQUIRED Node 都绑定投影器，避免同一 DAG 一半走新机制、一半静默回退。

## 18. 公共投影基础能力涉及的文件

公共投影基础能力的代码落点：

- business/src/business_platform/workflows/models.py
  - 增加只读 projection source 或相关公共类型；
- business/src/business_platform/workflows/registry.py
  - 增加 projector callable 和 Workflow 局部 Registry；
- business/src/business_platform/workflows/catalog.py
  - 扩展 SkillBinding、bind_skill 和启动期审计；
- business/src/business_platform/workflows/agent.py
  - 在 _request_payload() 前执行投影，只发送 node_context；
- business/src/business_platform/workflows/errors.py
  - 增加类型化投影失败；
- business/src/business_platform/workflows/__init__.py
  - 只导出真正需要给领域模块使用的公共接口。

保险领域：

- business/src/business_platform/verticals/insurance/plan_recommendation/model_context.py
  - 建议新增，集中放 10 个 Node 的模型上下文 Model 和纯投影器；
- business/src/business_platform/verticals/insurance/plan_recommendation/models.py
  - 替换 S1 Draft/Result 合同和结论枚举；
- business/src/business_platform/verticals/insurance/plan_recommendation/rules.py
  - 生成统一保单证据、短 ID 目录、S1 正式结果及 S4 新规则；
- business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py
  - 把 Workflow 和 Skill 目标版本更新为 V15，绑定投影器，更新 S1 描述和系统 Prompt，
    适配新结果；
- business/src/business_platform/verticals/insurance/plan_recommendation/__init__.py
  - 如公共构造函数需要导出，再做最小更新。

不要修改：

- DeerFlow；
- LangChain；
- LangGraph；
- 数据库迁移；
- 任何测试文件；
- 与本事项无关的文档；
- 用户工作区中已有的其它未提交改动。

## 19. 编码步骤和完成标准（本次已执行）

### 步骤 A：建立 V15 断代基线（已完成）

- 记录第 8.2 节新增实施选择的用户结论，并与第 8.1 节六项已确认决定一起形成完整基线；
- 把三个保险方案 Workflow 及其受影响 Skill 的目标版本统一更新为 V15；
- 明确 V14 运行中任务不能按 V15 合同恢复；
- 不增加旧 Draft、旧结果或数据库兼容分支。

完成标准：注册和持久化身份能够明确区分 V14、V15，代码中没有隐式兼容或回退到 V14。

### 步骤 B：实现公共投影骨架（已完成）

- 新增强类型 projection source；
- 新增 projector Registry；
- 扩展 SkillBinding；
- 加入 Catalog 成对校验和 REQUIRED Node 强制检查；
- WorkflowAgent 改为发送 node_context；
- 加入失败关闭、字符度量、token 度量和完整日志，不增加字符硬上限。

完成标准：公共层不含任何保险字段；投影失败不会调用模型或回退大 Prompt；Handler 仍收到
完整 SkillExecutionContext。

### 步骤 C：实现统一保单证据（已完成）

- 明确 API 权威字段；
- 确定性关联 profile policy；
- 表达 profile-only、source-only 和字段冲突；
- 生成稳定短 ID；
- 生成按成员/保障维度的汇总；
- 为 O1/S1/M9 分别投影所需子集。

完成标准：S1 模型上下文中不再出现第 14.1 节四份原始结构。

### 步骤 D：断代简化 S1 和 S4（已完成）

- 固定 death、disease、renewal_failure；
- 替换自由 findings Draft；
- 模型只返回短证据 ID；
- Handler 解析并生成正式引用；
- S4 只阻断可由当前方案调整解决的明确缺口；
- 更新 S1 Tool description 和主观 Workflow system prompt。

完成标准：模型无需生成 JSON Pointer；续保条款未知不会被伪装成有效，也不会造成不可修复
的无限重跑。

### 步骤 E：完成其它 9 个 AI Node 投影（已完成）

- 逐项按照第 16 节建立封闭 Model；
- 投影器只做字段选择、确定性映射和已存在规则的汇总；
- 不在投影器中新增业务推理；
- 所有保险 REQUIRED Node 完成绑定；
- 记录每个 Node 投影前后字符数。

完成标准：三个保险 Workflow 启动时都能证明每个 REQUIRED Node 有投影器；没有旧大输入
回退。

### 步骤 F：更新本文进度并交接（已完成）

- 每完成一个步骤立即更新第 6 节和本节；
- 记录实际修改文件、未完成事项和已知风险；
- 不修改、不添加、不运行测试；
- 不覆盖工作区中既有改动。

完成标准：开发者只看本文、可靠性指南和实际 diff 就能说明每个改动的目的、数据来源和失败边界。

本次实现还完成了用户随后确认的两个断代事项：O3 由 `DISABLED` Handler 确定性生成/复用本地
产品快照，M9 以 `plan_line_id` 校验完整产品解释集合；Service/Capability 与三份 Blueprint 也已
同步到 V15 设计。

## 20. 代码注释要求

后续实现公共类和保险投影模块时，中文注释至少说清：

1. 该类/模块负责“模型可见视图”，不修改权威 Task 数据；
2. 如果没有它，完整 input_data/dependency_outputs 会进入每个 Node Prompt；
3. 它和 WorkflowAgent、SkillBinding、Handler 如何配合；
4. 为什么投影失败必须停止，不能回退；
5. 为什么 API ExistingPolicySnapshot 胜过 profile.policies；
6. 为什么模型只引用短 ID，不再写 JSON Pointer；
7. 为什么续保资料未知不能推断为保证续保；
8. 为什么 S4 只阻断能够通过调整当前方案解决的明确问题。

注释中提到类名、方法名、字段名时保持英文原名。不要把“投影”“权威边界”等词堆成翻译体，
要直接说明输入是什么、输出是什么、错了会怎样。

## 21. 本次实际开发结果

### 21.1 公共投影基础能力

已修改以下公共 Workflow 文件：

1. `business/src/business_platform/workflows/models.py`
   - 新增 `WorkflowModelContextProjectionSource`；
   - 它只包含 Task/Step 身份、业务输入、直接依赖输出、当前步骤中间状态、iteration
     feedback 和按开关提供的 memory；
   - 它不包含 `effect_ledger`、Handler、Repository、模型客户端或租约操作能力；
   - `WorkflowAgent` 先深拷贝再构造 source，领域 projector 只能把它当只读快照使用。
2. `business/src/business_platform/workflows/registry.py`
   - 新增 `WorkflowModelContextProjector` callable 合同；
   - 新增 Workflow 局部 `WorkflowModelContextProjectorRegistry`；
   - Registry 拒绝 async projector、awaitable 返回值、自由字典和错误 Model 类型；
   - projector 返回的 Model 会先展开再重新校验，避免实现方保留引用后修改实际请求；
   - 所有失败都会转成稳定的 `WorkflowModelContextProjectionError`，不进入模型修正重试。
3. `business/src/business_platform/workflows/catalog.py`
   - `SkillBinding` 和 `bind_skill()` 新增成对的 `model_context_model` /
     `model_context_projector`；
   - 只提供其中一个会在装配期失败；
   - Catalog 对投影结果 Schema 使用既有模型可见 Schema 审计，继续拒绝 `Any`、开放对象和
     裸 `dict`；
   - 每张 Workflow 建立独立 projector Registry，不能借用其它 Workflow 的同名实现。
4. `business/src/business_platform/workflows/agent.py`
   - REQUIRED Skill 若绑定 projector，会在任何 Provider 调用之前生成强类型
     `node_context`；
   - 新模型请求只包含 `instruction`、`active_step`、`iteration_number` 和
     `node_context`，不再重复完整 `input_data`、依赖输出、上一版 Candidate 或记忆；
   - projector 失败会立即停止，不回退旧大 Prompt，也不会调用 Handler；
   - 成功日志 `workflow_agent_model_context_projected` 保存完整投影前来源、投影后结果、
     projector/Model 身份、字符数、减少比例和 fingerprint；
   - 失败日志 `workflow_agent_model_context_projection_failed` 保存完整来源、Schema、稳定
     reason code、异常和堆栈；
   - 字符数只度量，不设置硬上限；Provider 实际 token 仍沿用现有模型响应和 Usage 归集。
5. `business/src/business_platform/workflows/errors.py` 与 `__init__.py`
   - 增加并导出类型化投影错误及领域模块真正需要的公共类型。

在前一阶段只改 S1 的范围内，未绑定 projector 的存量 Skill 仍走原模型输入；这是当时为了遵守
用户“本次只改 S1，其它节点由后续开发者参照 S1 修改”的明确范围，不是 S1 的兼容回退。随着
本次继续实施，保险方案其余实际调用模型的 Node 也已绑定 projector；所有已绑定的 projector
失败时都不会进入旧路径。

### 21.2 S1 精简证据视图

新增：

- `business/src/business_platform/verticals/insurance/plan_recommendation/model_context.py`

该模块现已实现 M5、M6、M9、O1、O2、O4、S1、S2、S3 的封闭 Model 和纯 projector。S1 的
`ClaimScenarioModelContext` 只包含：

1. 当前方案全部被保险成员；
2. 每名成员经过 `CustomerContextFieldState` 标明状态、来源和是否确认的有限事实；
3. 与这些成员有关的 API `ExistingPolicySnapshot` 存量保单；
4. 当前客观方案或上一轮主观方案的产品行；
5. 当前方案已经确定性计算的成员/保障维度汇总；
6. profile-only 保单、档案/API 冲突、档案独有责任未被 API 复核、续保条款缺失等证据缺口；
7. 去掉 `previous_candidate` 后的本轮改进意见。

明确删除出 S1 模型输入的内容：

- 完整 `objective_result`；
- 完整 `confirmed_customer_context`；
- 完整 `existing_policy_snapshot` 原结构；
- `ExistingPolicyPosition`、完整 `ProductOfferSnapshot`、保费计算和其它与三个情景无关的结果；
- 存量保单的保费、缴费频率、缴费完成状态、缴费截止日和下次缴费日；
- 拟投保产品的年度保费、缴费年限和缴费频率；这些字段由 O5/S4 的确定性保费计算负责，
  不能因为同一份方案中存在就重复进入 S1；
- iteration feedback 中已经通过当前方案投影吸收的整份上一版 Candidate。

证据来源规则：

- 保单状态、金额、日期、受保成员等计算事实以 API `ExistingPolicySnapshot` 为准；
- 正式档案按 `InsurancePolicy.id == API policy_number` 确定性关联；
- 档案独有 `medical_responsibilities` 可以展示，但标记为
  `profile_supplemental_unverified`，只能支持建议或资料不足，不能单独支持明确结论；
- 正式档案中有、API 快照中没有的保单不计入现有保障，只生成待人工核对的 gap；
- 当前数据没有保证续保条款，因此固定生成续保资料 gap，并显式设置
  `renewal_terms_known=false`；不能从“未看到失败记录”、缴费日期或产品名称推断保证续保；
- 证据 ID 使用业务键的稳定 SHA-256 短摘要；模型只提交短 ID，Handler 使用同一次 builder
  生成的 Mapping 解析成正式客户事实路径、`policy_id` 和 `plan_line_id`。

### 21.3 S1 Tool/Result 断代合同

`models.py` 已删除自由 `findings`、自由 `scenario`、`ClaimFindingLevel`、JSON Pointer 和责任
拼接字符串，替换为：

- 固定 `death`；
- 固定 `disease`；
- 固定 `renewal_failure`；
- 每项只能选择 `supported_by_current_evidence`、`partially_supported`、
  `not_supported_by_current_evidence`、`evidence_insufficient`；
- 每项只提交 fact/policy/plan/gap 短证据 ID、解释、最多 5 个 gaps、最多 5 个
  next_actions 和 `affects_core_plan`；
- 模型不再提交 `affected_member_ids`。Handler 会把三个情景都确定性应用到当前方案的全部
  被保险成员，彻底消除模型漏成员或自行猜“主客户”的参数错误。

`rules.py` 的 `formalize_claim_scenarios()` 负责：

- 校验所有短 ID 都属于本轮目录；
- 将短 ID 解析为正式引用；
- 明确正面/负面结论必须有当前方案产品证据；
- 身故/患病的明确结论还必须引用已确认且有实际内容的健康事实；
- `renewal_terms_known=false` 时，`renewal_failure` 不允许返回
  `supported_by_current_evidence`；这条规则由 Handler 确定性拦截，不只写在 Prompt 里；
- `affects_core_plan=true` 必须引用当前方案产品；
- `evidence_insufficient` 必须引用已知 gap 或说明具体缺口；
- 生成固定三项正式 `ClaimScenarioAnalysis` 和稳定 `check_id`。

S4 只在以下条件同时成立时阻断：

1. 结论是 `not_supported_by_current_evidence`；
2. `affects_core_plan=true`；
3. 引用了当前方案产品；
4. 所引用 `plan_line_id` 在 S3 调整后的方案中仍然存在。

资料不足、部分支持、仅存量保单问题、正式档案独有责任、或已经被 S3 替换的方案行都只生成
Review 警告，不再制造当前方案无法解决的无限重跑。

### 21.4 V15 接入

- `PLAN_RECOMMENDATION_TASK_VERSION` 已从 `14` 改为 `15`；
- `PLAN_RECOMMENDATION_SKILL_VERSION` 已从 `14` 改为 `15`；
- 根输入类已从 `PlanRecommendationTaskInputV14` 断代改名为
  `PlanRecommendationTaskInputV15`，没有旧名称 alias；
- 两条 Subworkflow handoff Mapper 的注册名也已从 `v14` 改为 `v15`，避免 V15 定义继续
  暴露误导性的旧身份；
- M5/M6/M9/O1/O2/O4/S1/S2/S3 的 `SkillBinding` 已分别绑定封闭 `node_context` Model 和
  projector；O3 改为 `DISABLED`，因此没有模型输入投影；
- O1/S1/M9 的 projector 已复用按用途裁剪的统一保单证据构造，不把完整的四份保单结构重复交给模型；
- S1 的 `SkillBinding` 已绑定 `ClaimScenarioModelContext` 和
  `project_claim_scenario_model_context`，并保持固定 death/disease/renewal_failure 三情景；
- S1 Tool description、主观 Workflow system prompt 和步骤说明已同步三情景、短 ID 和
  证据边界；
- O3 的 `SkillBinding` 使用 `EmptySkillInput` 和 `StepAgentMode.DISABLED`；首 Run 调用
  `build_local_product_offer_snapshot()`，后续 Run 只复用并校验冻结快照；
- M9 的 `SalesConversationScript.product_explanations` 使用封闭
  `ProductExplanation`，由 Handler 校验最终方案的 `plan_line_id` 完整集合并保留关联 ID；
- Service/Primary Capability 版本已从 9 升为 10；三份 V15 Blueprint 已新增，V14 文件仅保留历史。

当前 V15 生产代码不再有其它待迁移的 AI Node；未来真实产品/报价 API 是后续新版本事项。

这是断代切换：旧 V14 运行中任务不能靠 V15 定义恢复，本次没有添加 Model、代码或数据库
兼容分支。

## 22. 静态检查记录

本次遵守用户要求，没有添加或修改测试代码，也没有运行测试。没有运行应用构建或启动服务。

已做的只读静态检查：

1. 重新检查 `git status --short`、`git diff --stat`、`git diff --name-status` 和相关文件状态；
2. 搜索并确认保险方案 Python 源码中已没有：
   - `PlanRecommendationTaskInputV14`；
   - `ClaimFindingLevel`；
   - `ClaimScenarioFinding`；
   - `offer_or_responsibility_references`；
   - `claim_analysis.findings`；
3. 对相关生产 Python 文件做 AST 语法解析，最终结果为 `syntax-ok: 26 files`；该命令不导入
   模块、不调用业务代码、不启动服务；
4. 执行相关路径的 `git diff --check`，最终结果为通过；
5. 单独检查未跟踪的 `model_context.py`、三份 V15 Blueprint 和本文；代码和本文没有发现行尾空格，
   Blueprint 命中的行尾空格均是 Markdown 硬换行语法；
6. 搜索确认当前 V15 Python 源码和 V15 Blueprint 没有旧 V14 输入类、旧自由 findings 合同、
   旧 O3 Tool 或 `v14` Mapper 名称残留；明确标注历史的 V14 文档引用保留；
7. 没有任何中断中的构建、测试或后台命令需要恢复。

整个仓库在本事项开始前就有大量其它未提交修改，包括测试文件。它们属于用户现有工作；本次
没有回退、整理或声称完成这些改动。

## 23. 当前完成状态和后续事项

本次继续执行已完成本文原先列出的生产代码和文档事项：

1. 9 个实际调用模型的保险 Node（M5/M6/M9/O1/O2/O4/S1/S2/S3）均已绑定封闭模型输入投影；
2. O1/S1/M9 已使用统一保单证据的按用途子视图；
3. O3 已改为本地产品目录确定性首轮生成和后续冻结快照复用；
4. M9 `product_explanations` 已改为按 `plan_line_id` 的封闭完整集合；
5. 保险方案 Service/Primary Capability 已从 9 升到 10；
6. 三份 V15 Workflow Blueprint 已新增并在索引中注册，V14 继续作为历史版本；
7. 测试补充、测试迁移和实际运行验证按用户明确约束未执行，不属于本次遗漏。

后续仅有两类事项：真实产品/报价 API 的新版本契约，以及用户明确要求暂不执行的测试和构建
验证。若未来继续改动，应先阅读本文第 13～18 节和 `TOOL_CALL_RELIABILITY_GUIDE.md`，保持
Handler 使用完整 `SkillExecutionContext`、模型只使用封闭 `node_context`、投影失败关闭和不
恢复 V14 兼容分支。
