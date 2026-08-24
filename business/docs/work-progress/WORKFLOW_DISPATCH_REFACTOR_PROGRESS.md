# Workflow Router 改为 Dispatch 的重构进度与交接

## 1. 文档用途

本文档记录业务 Workflow 中 Router 节点改为 Dispatch 节点的完整设计、实施步骤、当前
进度和接手方法。它既是工作进度表，也是任务被中断后的交接说明。

维护规则：

1. 每完成一个步骤，立即更新“实施步骤与实时状态”和“已经完成的工作”。
2. 如果实现过程中发现新的设计选择，先停止编码并向需求方确认，再把结论补到本文档。
3. 本次不添加或修改测试代码，也不运行测试。交接人不能自行补做测试，除非需求方后来
   明确改变这项要求。
4. 本次不提供代码、任务数据或数据库的前后版本兼容。

## 2. 改造目的

原有 `ROUTER` 实际承担的是“从固定白名单中选出一个目标并派发执行”的职责，它不会把
请求转发到任意地址，也不支持一次选择多个目标。因此 `DISPATCH` 比 `ROUTER` 更准确。

原有 `RouterDefinition` 把 Python Rule、LLM 建议和 `require_confirmation` 隐式组合在
一起，而且执行器总会先调用 LLM。这导致即使领域只需要确定性规则，也无法得到真正不调用
模型的 Rule-only 节点。

本次改造要达到以下结果：

- 将业务 Workflow 范围内的 `ROUTER` 和 `Router*` 硬切换为 `DISPATCH` 和
  `Dispatch*`。
- 用 `selector` 明确选择目标的方式：`RULE`、`LLM`、`RULE_AND_LLM`。
- 用 `confirmation` 独立控制人工选择：`ALWAYS`、`WHEN_AMBIGUOUS`、`NEVER`。
- `selector=RULE` 的 Dispatch 选择阶段完全不调用 LLM。
- 始终只选择一个 Skill 或 Subworkflow，不增加并行派发、Join 或结果聚合。
- 保留现有候选白名单、任务恢复、失败传播、Node Convergence 冻结选择和 Workflow
  Convergence 新 Run 重新选择等能力。

## 3. 已确认的设计结论

### 3.1 Selector

| 值 | 执行 Rule | 调用 LLM | 语义 |
| --- | --- | --- | --- |
| `RULE` | 是 | 否 | Rule 过滤候选，并可推荐一个候选 |
| `LLM` | 否 | 是 | LLM 从声明的全部候选中选出一个 |
| `RULE_AND_LLM` | 是 | 是 | Rule 先形成硬性合法集合，LLM 只能从这个集合选择 |

`RULE_AND_LLM` 是严格的 AND：即使 Rule 最终只允许一个候选，也仍调用 LLM。以后若要
实现“Rule 能决定就短路，否则才调用 LLM”，应新增语义不同的模式，不能偷偷改变
`RULE_AND_LLM`。

### 3.2 Confirmation

| 值 | 语义 |
| --- | --- |
| `ALWAYS` | Selector 成功后总是创建人工选择，单候选也要确认 |
| `WHEN_AMBIGUOUS` | Selector 无法形成唯一结论时才创建人工选择 |
| `NEVER` | 不创建人工选择；若有歧义则创建强类型 Workflow Failure |

“歧义”按 Selector 是否形成唯一结论判断，不按候选数量判断。Rule 在多个合法候选中明确
推荐一个，或者 LLM 明确选出一个，都属于已经形成唯一结论。

### 3.3 Rule 与 LLM 的关系

- Rule 的 `allowed_candidate_ids` 是硬约束，LLM 看不到也不能选择被排除的候选。
- Rule 可以给出可选的 `recommended_candidate_id` 和理由。
- Rule 没有推荐而 LLM 给出合法选择时，以 LLM 结果形成唯一结论。
- Rule 与 LLM 推荐一致时，来源记为 `CONSENSUS`。
- Rule 推荐 A、LLM 选择 B 时属于业务歧义，不允许 LLM 覆盖 Rule。
- Rule 异常、空合法集合、未知候选，以及 LLM Tool 协议失败，都属于执行失败，不得伪装
  成歧义，也不得退化成人工选择。

### 3.4 人工选择

- `ALWAYS` 仍先完整执行 Selector，再让用户选择。
- 用户只能从当前合法候选集合中选择，不能绕过 Rule 的硬过滤。
- 通用 `InteractionKind.SELECTION`、`WAITING_SELECTION` 和
  `selected_candidate_id` 保留，因为它们不是 Router 专属名称。
- Dispatch 专属的请求和决策类型改为 `DispatchSelectionRequest`、
  `DispatchDecision` 等。
- 人工选择请求用强类型列表分别展示 Rule 和 LLM 的推荐与理由；发生冲突时不伪造一个
  综合推荐。

### 3.5 `agent_mode`

- `agent_mode` 只适用于普通 Skill。
- Dispatch 是否调用 LLM 完全由 `selector` 决定。
- Subworkflow 使用自己的 handoff/preparation 协议，不使用 `agent_mode`。
- 模型校验应拒绝在 Dispatch 或 Subworkflow 上设置 `agent_mode`。

### 3.6 不兼容边界

本次不保留：

- `WorkflowStepKind.ROUTER` 或字符串 `"router"`；
- `Router*` 类型别名；
- `router()`、`router_candidate()`、`bind_router()` 等旧包装；
- `WorkflowStep.router`、`StepExecution.router_decision` 等旧字段别名；
- Pydantic 旧字段双读、旧 JSON 任务转换或数据库迁移。

已有任务 JSON 如果含旧 Router 字段，新代码将不能恢复它们。代码不会自动删除数据库。
受影响的 Workflow Definition 应提升版本，只注册新版本。

## 4. 目标执行流程

一次 Dispatch 的顺序如下：

1. 从 `TaskTreeOrchestrator.business_task_snapshot()` 或统一业务投影取得输入，内部编排
   字段不能进入 Rule 或 LLM。
2. `RULE`、`RULE_AND_LLM` 先执行确定性 Rule，并校验非空合法集合、重复 ID、未知 ID
   和推荐项归属。
3. `LLM`、`RULE_AND_LLM` 调用 `WorkflowAgent.prepare_dispatch()`。模型只绑定一个
  控制 Tool，且候选枚举来自当前合法集合。
4. `DispatchCoordinator` 汇总 Rule 与 LLM 的信号，得到 `RESOLVED` 或
   `AMBIGUOUS`。
5. 根据 `confirmation` 自动选择、创建 `DispatchSelectionRequest` 或失败。
6. 在执行目标前持久化完整 `DispatchDecision`。
7. 把唯一候选临时投影为同一 Step ID 的 Skill 或 Subworkflow，沿用现有执行路径。
8. 恢复时使用已经持久化的选择，不重新运行 Rule 或 LLM。

## 5. 目标数据结构

已新增或改名为：

- `WorkflowStepKind.DISPATCH`
- `DispatchSelector`
- `DispatchConfirmation`
- `DispatchResolutionStatus`
- `DispatchDecisionSource`
- `DispatchCandidate`
- `DispatchDefinition`
- `DispatchRuleContext`
- `DispatchRuleResult`
- `DispatchLlmDecision`
- `DispatchRecommendation`
- `DispatchDecision`
- `DispatchSelectionRequest`
- `DispatchCoordinator`
- `DispatchRuleRegistry`
- `DispatchBinding`

`DispatchDecisionSource` 使用 `AUTO`、`RULE`、`LLM`、`CONSENSUS`、`USER`。

`DispatchDefinition` 的主要字段：

- `candidates`：非空、ID 唯一的固定候选白名单；
- `selector`：必填，不提供默认值；
- `confirmation`：必填，不提供默认值；
- `rule_name`：`RULE` 和 `RULE_AND_LLM` 必填，`LLM` 禁止填写；
- `selector_prompt`：只用于包含 LLM 的模式；
- `confirmation_prompt`：用户选择时的默认说明。

动态 Rule 可在 `DispatchRuleResult` 中返回本次 `confirmation_prompt`，它优先于定义期
默认提示。

## 6. 代码改动范围

主要文件：

- `business/src/business_platform/workflows/models.py`
- `business/src/business_platform/workflows/pipeline.py`
- `business/src/business_platform/workflows/catalog.py`
- `business/src/business_platform/workflows/registry.py`
- `business/src/business_platform/workflows/routing.py`（已删除）
- `business/src/business_platform/workflows/dispatching.py`（已新增）
- `business/src/business_platform/workflows/agent.py`
- `business/src/business_platform/workflows/engine.py`
- `business/src/business_platform/workflows/__init__.py`
- Tutorial Workflow 和受影响的业务 Service/Adapter
- 当前有效的 Workflow 架构与开发标准文档

明确不修改：

- `backend/packages/harness/deerflow`；
- LangChain、LangGraph 或第三方依赖；
- FastAPI 的 `APIRouter`、普通 HTTP `router` 文件和变量；
- 历史 work-progress 文档中的旧术语正文。历史文档只保留当时事实，必要时增加“术语已
  废弃”的说明。

## 7. 中文注释要求

本次新增的核心枚举、模型、Coordinator、Agent 方法和 Engine 分支要添加中文注释，至少
说明：

- 该模块或类负责什么；
- 使用它能解决什么问题；
- 没有它会出现什么错误或职责混乱；
- 它如何与 Rule、`WorkflowAgent`、`WorkflowTaskEngine`、Interaction 配合；
- 注释中提到类、方法、属性等代码实体时，保留实体的英文原名。

不在每一行重复显而易见的动作，重点解释约束、执行顺序和容易被错误修改的原因。

## 8. 实施步骤与实时状态

| 步骤 | 内容 | 状态 | 交接提示 |
| --- | --- | --- | --- |
| 0 | 阅读约束、梳理现状、确认所有设计选择 | 已完成 | 已完整阅读 Tool 调用可靠性指南；需求方已接受全部推荐方案 |
| 1 | 建立本进度与交接文档 | 已完成 | 已记录方案、边界、步骤、既有改动和接手方法 |
| 2 | 改模型、枚举、Pipeline、Registry、Catalog 和公共导出 | 已完成 | 已硬切换为 Dispatch，没有加入 Router 别名 |
| 3 | 实现 `DispatchCoordinator` 的 Rule/LLM 归约和确认策略 | 已完成 | 已保持单目标；Rule 是 LLM 的硬过滤器 |
| 4 | 改造 `WorkflowAgent`、`WorkflowEngine`、恢复与 Interaction | 已完成 | `RULE` 路径不调用模型；已保留 `agent.py` 里既有日志改动 |
| 5 | 迁移 Tutorial、业务 Service 和 Adapter 调用点 | 已完成 | Workflow 与公开 Capability 均使用不兼容新版本 |
| 6 | 更新当前有效文档、开发标准、AGENTS 和详细中文注释 | 已完成 | 未机械改写历史进度文档 |
| 7 | 静态人工审阅、遗留符号检查和最终交接 | 已完成 | 未运行测试；未验证边界已记录在第 10 节 |

## 9. 已经完成的工作

- 已完整阅读根目录 `AGENTS.md` 和
  `business/docs/development-standards/TOOL_CALL_RELIABILITY_GUIDE.md`。
- 已梳理 Router 在模型、Agent、Engine、Catalog、Registry、Pipeline、Tutorial、
  Interaction 和 JSON 持久化中的使用位置。
- 已确认本次不需要增加并行 DAG、Join、聚合结果或数据库表结构。
- 已与需求方确认第 3 节中的全部设计选择。
- 已创建并初次自检本工作进度与交接文档，步骤 1 完成。
- 已完成步骤 2：
  - 新增 `DispatchSelector`、`DispatchConfirmation`、
    `DispatchResolutionStatus` 和 `DispatchDecisionSource`；
  - 将核心模型、Pipeline DSL、Catalog Binding、Rule Registry 和公共导出硬切换为
    `Dispatch*`；
  - `WorkflowStep.agent_mode` 已改为只允许 Skill 使用，Dispatch/Subworkflow 必须为
    `None`；
  - `selector` 与 `confirmation` 均为必填，旧 `rule`、`require_confirmation` 和
    `prompt` 字段没有兼容入口。
- 已完成步骤 3：
  - 删除 `routing.py`，新增职责更准确的 `dispatching.py`；
  - `DispatchCoordinator.evaluate_rule()` 会在 LLM 前校验 Rule 的合法集合；
  - `DispatchCoordinator.resolve()` 已实现 Rule-only、LLM-only、双方共识、双方冲突和
    三种 Confirmation；
  - 人工选择请求会分别保存 Rule 与 LLM 推荐；
  - `confirmation=NEVER` 遇到歧义时保存决定现场并确定性失败；
  - 目标投影继续只产生一个 Skill 或 Subworkflow。
- 已完成步骤 4：
  - `WorkflowToolScope` 和 `WorkflowAgent` 已改用工作流局部的
    `DispatchRuleRegistry`；
  - 新增 `WorkflowAgent.prepare_dispatch()`，它只接受 Rule 已允许的候选，并继续使用
    单一原生 Tool、`parallel_tool_calls=False` 和既有有界修复/完整诊断链；
  - `WorkflowEngine` 会先运行 Rule，再按 `selector` 决定是否调用 LLM，最后调用
    `DispatchCoordinator.resolve()`；
  - Rule-only 分支不会写入假的 `DispatchLlmDecision`、Agent Message 或模型 Usage；
  - Selection Interaction 已改由 `apply_dispatch_selections` 归约，仍保持通用
    `InteractionKind.SELECTION` 和单个 `selected_candidate_id`；
  - 恢复、失联 Skill 定义解析和 Node Convergence 已改为读取冻结的
    `dispatch_decision`；
  - 已逐块应用补丁，未覆盖 `agent.py` 中原有的完整模型响应日志改动。
- 已完成步骤 5：
  - Tutorial 主 DAG 已从 `.router()` 迁移到 `.dispatch()`，使用
    `selector=RULE_AND_LLM` 与 `confirmation=ALWAYS`；
  - Tutorial Rule 已迁移为 `DispatchRuleContext` / `DispatchRuleResult`，动态文案字段
    改为 `confirmation_prompt`；
  - Tutorial Catalog 使用 `dispatches=(bind_dispatch(...),)`；
  - 教学策略示例已改为 `build_dispatch_policy_recipes()`，分别展示 Rule、LLM、混合
    Selector 和不同 Confirmation；
  - `TUTORIAL_VERSION` 已从 `4` 提升为 `5`，只注册新版本；
  - Tutorial Guidance Service/Capability 版本已从 `1` 提升为 `2`；
  - Insurance Plan Recommendation Service/Capability 版本已从 `6` 提升为 `7`；
  - 两项 Service 输出都已改用 `DispatchSelectionRequest`，没有旧合同兼容入口；
  - 业务 Python 源码中的旧 Workflow Router 符号已清除，剩余 `router` 只属于 FastAPI
    HTTP Router，明确不在本次改名范围内。
- 已完成步骤 6：
  - 已更新根目录 `AGENTS.md`，把业务 Workflow 节点和输入投影约束改为 Dispatch；
  - 已更新 Workflow `README.md`、`TECHNICAL_GUIDE.md`、
    `WORKFLOW_ENGINE_METHOD_GUIDE.md` 和 `QUERY_PROCESSING_GUIDE.md`；
  - 已更新当前有效的业务架构文档和 Workflow 规格驱动开发计划，没有机械改写用于保存
    当时事实的历史 work-progress 文档；
  - `TOOL_CALL_RELIABILITY_GUIDE.md` 已提升到 `2.7`，明确规定 Rule-only、Rule 硬过滤、
    单 Tool Call、歧义归约、Confirmation 和单目标边界；
  - 新增或改造的 Dispatch Model、Coordinator、Registry、Catalog、Agent、Engine、
    Pipeline、Tutorial 和公开合同处均已补充中文注释，代码实体继续使用英文原名；
  - 没有修改 DeerFlow、LangChain、LangGraph、数据库迁移或第三方依赖代码。
- 已完成步骤 7：
  - 人工复核发现一个恢复窗口问题：持久化的 Dispatch 外壳按契约保存
    `agent_mode=None`，但选中 Skill 后实际会投影成 `agent_mode=REQUIRED`；如果恢复逻辑
    只读取外壳，会漏算 `agent_timeout_seconds`。现已改为按实际调用目标计算
    Agent 准备预算与 Handler 预算之和；
  - 业务 Python 源码已经没有 `WorkflowStepKind.ROUTER`、`RouterDefinition`、
    `RouterDecision`、`RouterSelectionRequest`、`RouterRuleRegistry`、`.router()` 等旧
    Workflow API；`models.py` 只在说明硬切换原因的注释中提到旧
    `rule + require_confirmation`，不提供任何兼容行为；
  - 当前有效文档中没有旧 Workflow Router API；保留的 `Router` 只指 Next.js App
    Router、FastAPI HTTP Router，或者开发标准变更日志里的旧名称；
  - `git diff --check` 通过；
  - 对本次涉及的生产 Python 文件运行 Ruff `F` 类静态检查，结果为通过；对核心
    Dispatch 改名文件运行 Ruff `I001,RUF022` 检查，结果为通过；
  - 较早执行的一次完整 Ruff 规则扫描仍报告 53 项导入顺序、行长、复杂度等既有或
    本次范围外问题。本次没有为消除这些问题批量改写无关代码，也不能据此声称整个项目
    已通过全部 Ruff 规则；
  - `git status` 确认测试目录没有改动，`backend/packages/harness/deerflow` 没有改动；
  - 按需求方要求，没有添加、修改或运行测试。
- 已发现工作区中存在与本任务无关的未提交修改，后续必须保留：
  - `business/src/business_platform/observability/json_logging.py`
  - `business/src/business_platform/services/agent.py`
  - `business/src/business_platform/workflows/agent.py`
  - `business/src/business_platform/workflows/evaluation.py`
  - 若干业务文档

## 10. 未执行事项和后续验证边界

- 本次需求范围内没有未完成的编码或文档步骤。
- 按需求方明确要求，本次没有添加、修改或运行测试。因此没有用单元测试、集成测试或
  实际模型调用验证运行期行为，也没有启动应用做端到端验证。
- 静态检查只能确认语法可分析、名称可解析、导入和公共导出没有本次改名造成的明显
  错误，不能替代运行期验证。若需求方以后允许测试，应优先覆盖第 3、4 节列出的九种
  Selector/Confirmation 组合，以及任务恢复、Selection Interaction、Node Convergence
  和 Workflow Convergence。
- 本次没有创建数据库迁移，也没有转换旧任务 JSON。部署新代码前应自行处理或清理仍
  使用旧 Router Schema 的未完成任务；新代码不会恢复它们。

### 10.1 已确认的 Service Capability 版本选择

`RouterSelectionRequest` 不只是 Workflow 内部类型，还嵌在以下公开输出合同中：

- `TutorialGuidanceCapabilityOutput`，改造前 Service/Capability 版本都是 `1`；
- `PlanRecommendationCapabilityOutput`，改造前 Service/Capability 版本都是 `6`。

改成 `DispatchSelectionRequest` 后，生成的 JSON Schema 不仅会改 `$defs` 名称，还会新增
结构化 `recommendations`。即使保险方案当前 DAG 没有 Dispatch，它的公开联合类型仍会
发生变化。这是一个此前方案没有单独说明的版本选择，因此曾按需求方要求暂停编码。

需求方已经确认按推荐处理：Tutorial Guidance 的 Service/Capability 版本从 `1` 提升到
`2`，Insurance Plan Recommendation 的 Service/Capability 版本从 `6` 提升到 `7`；只
注册新版本，不保留旧合同、别名或双读逻辑。

## 11. 后续维护与交接说明

本任务已经完成。后续开发者若继续维护 Dispatch，应按以下顺序接手：

1. 先阅读本文档第 2 至第 7 节，不要重新发明 Selector 或 Confirmation 语义。
2. 执行 `git status --short`，辨认并保留第 9 节记录的既有改动。
3. 新增 Workflow 时必须显式填写 `selector` 与 `confirmation`，并只注册新 Definition
   版本；不要恢复本次已经删除的兼容入口。
4. 修改 `RULE_AND_LLM` 时先保证 Rule 硬过滤，再把合法集合交给
   `WorkflowAgent.prepare_dispatch()`；不能把 Rule 降成仅供参考的提示。
5. 修改恢复逻辑时必须通过冻结的 `dispatch_decision.selected_candidate` 解析实际目标，
   并继续把 Dispatch Skill 当作需要 Agent 准备的 Skill 计算恢复窗口。
6. 不修改 DeerFlow、LangChain 或 LangGraph 来绕过业务 Workflow 的状态机约束。
7. 若需求方以后允许测试，再按第 10 节补足验证；在此之前不要把本次静态检查描述成
   已完成运行期验证。
8. 若遇到本文档没有覆盖的新语义选择，先向需求方确认，再修改代码和本文档。

## 12. 变更日志

- 2026-08-24：创建文档；记录目标、完整设计、实施步骤、工作区既有改动和接手方法。
- 2026-08-24：完成步骤 1，开始模型、声明 API、Registry 和 Catalog 的硬切换。
- 2026-08-24：完成步骤 2，核心模型和声明 API 已硬切换为 Dispatch。
- 2026-08-24：完成步骤 3，新增 `DispatchCoordinator` 并实现单目标归约与确认策略。
- 2026-08-24：开始步骤 4，接入 `WorkflowAgent`、`WorkflowEngine`、恢复和 Interaction。
- 2026-08-24：完成步骤 4，Dispatch 已接入 Agent、Engine、恢复、用量和 Interaction。
- 2026-08-24：开始步骤 5，迁移 Tutorial、业务服务和 Adapter 的调用点。
- 2026-08-24：Tutorial Workflow 已迁移并提升到版本 `5`；发现公开 Service Capability
  Schema 的版本选择此前未确认，已暂停编码等待需求方决定。
- 2026-08-24：需求方确认 Service/Capability 采用不兼容的新版本；恢复步骤 5。
- 2026-08-24：完成步骤 5，Tutorial、Service Capability 和业务调用点已迁移到新合同。
- 2026-08-24：开始步骤 6，更新当前有效文档、开发标准和注释。
- 2026-08-24：完成步骤 6，开始静态人工审阅、遗留符号检查和最终交接。
- 2026-08-24：完成步骤 7；修正 Dispatch Skill 恢复窗口，完成静态检查并记录未执行的
  测试与运行期验证边界。本次任务范围内全部步骤完成。
