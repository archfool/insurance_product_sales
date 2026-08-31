# 保险方案 M6 禁止补问修复：工作进度与交接说明

## 1. 文档用途

本文记录保险方案推荐在 `review-completed-customer-context` 节点产生 6 个待答
Interaction、随后导致 ServiceAgent 无法唯一解析 Continuation 的问题。文档同时记录问题
证据、已确认方案、实施步骤、当前进度和继续工作的方法。

本文按“可以直接交给一名第一次接触该问题的开发者”的标准编写。如果当前工作被中断，接手者
应先阅读第 4～8 节，再按照第 10 节中第一个未完成步骤继续，不要重新猜测问题来源。

## 2. 当前状态

- 最后更新日期：2026-08-31
- 当前阶段：已完成代码、使用说明、静态差异检查和最终交接核对。
- 是否已经修改业务代码：是；通用 Workflow 框架和保险方案 M6 配置均已完成。
- 是否已经修改测试：本任务没有修改测试；工作区中
  `business/tests/test_plan_recommendation_workflow.py` 原本已有用户修改，本任务未触碰。
  本任务也没有运行任何测试。
- 是否更新 Workflow 或 Service 版本号：否；本任务明确要求不更新版本号。
- 是否修改 DeerFlow、LangChain 或 LangGraph：否；本任务禁止修改这些代码。

## 3. 用户要求和实施边界

本次工作必须遵守以下边界：

1. 采用断代方案，不增加旧行为兼容分支，也不处理旧数据库的原地升级。
2. 不添加或修改任何测试代码，不运行测试。
3. 不修改 DeerFlow、LangChain 或 LangGraph。
4. 不更新保险方案 Workflow 版本号、Skill 版本号或 Service 版本号。
5. 新增和修改的注释使用通俗中文；注释中提到类、方法和字段时保留英文名称。
6. 修复必须是机械约束，不能只依靠 Prompt 提醒模型“不要补问”。
7. 现有工作区包含大量属于用户的未提交修改。只能修改本问题直接涉及的文件，不得清理、覆盖
   或重置其它修改。

编码前已经完整阅读：

- `business/docs/development-standards/TOOL_CALL_RELIABILITY_GUIDE.md`

本方案遵守其中“Schema 是模型可用动作的机械边界”“动态限制失败时关闭执行”“运行时必须
再次复核模型决定”“不能为了领域问题修改 DeerFlow/LangChain/LangGraph”的要求。

## 4. 故障现象和直接证据

故障日志位于：

- `backend/debug.log` 第 17611～17638 行。

关键证据如下：

1. 第 17615 行显示 M5 `complete-customer-context` 正常返回 `action="execute"`。
2. 第 17618 行显示 M6 `review-completed-customer-context` 的 WorkflowAgent 返回
   `action="request_input"`，并一次提交了 6 个 `input_requests`。
3. 这 6 个请求分别询问 M001/M002 的 `healthcare_preference`、
   `social_insurance_type` 和 `family_medical_history`。
4. Workflow 把 6 个请求保存成 6 个真实的 `PENDING` Interaction。
5. 下一轮 `WorkflowInteractionContinuation.workflow_interaction_ids` 因此携带 6 个 ID。
6. 保险方案的 `_controlled_plan_interaction()` 只允许当前回答唯一对应一个 Interaction，
   因而抛出 `expected one matching pending interaction, found 6`。
7. 第一次失败发生在 ServiceAgent 模型 Schema 投影阶段，`execution_started=false`；用户回答
   “这些字段无法提供，留空吧”没有进入 Workflow Handler。
8. 外层模型随后在同一 `lead_turn_key` 下提交了不同请求，又触发
   `lead_turn_key_payload_mismatch`。这是第一次失败引起的连带错误，不是根因。

## 5. 根因说明

最初曾误以为 6 个 Interaction 是 M5 的批量问题被框架拆开。完整查看
`workflow_agent_llm_response` 后已经确认，这个判断不正确。

真实调用链是：

```text
M5 已经完成客户信息补全
  ↓
M6 的 WorkflowAgent 看到若干仍为空的非关键字段
  ↓
M6 主动选择 request_input，并生成 6 个分项 InputRequest
  ↓
Workflow 持久化 6 个 PENDING Interaction
  ↓
Service Continuation 携带全部 6 个 ID
  ↓
保险方案 ServiceAgent 无法把一轮用户回答安全绑定到唯一 Interaction
```

这里有两层设计事实：

- M5 才是客户信息补全节点。它已经通过单一 `/customer_context_answer` InputRequest 接收完整
  `CustomerContextAnswerBatch`，一轮回答可以同时更新多个成员字段。
- M6 是客户信息 Review 节点。它只应根据 M5 已经形成的 Candidate 执行审核、接受明确修改并
  冻结结果，不应自行扩大资料收集范围。

因此，问题不是 Continuation 模型不支持多个 ID，也不是用户回答不清楚，而是 M6 获得了它
不应拥有的 `request_input` 动作权限。

## 6. 已确认的修复方案

用户已经确认以下方案：

> M6 遇到未填写的非关键字段时直接保留为空，不再追加问题。所有客户信息补全只在 M5 完成。

为保证该规则不依赖模型自觉，业务 Workflow 框架增加
`WorkflowStep.allow_request_input` 受控开关，并在 M6 上设置为 `False`。

### 6.1 `allow_request_input` 的职责

`allow_request_input` 只控制 `StepAgentMode.REQUIRED` 的普通 Skill Step 是否允许
WorkflowAgent 选择 `StepAgentAction.REQUEST_INPUT`：

- `True`：Tool Schema 同时提供 `execute` 和 `request_input`；需要时仍可补问。
- `False`：Tool Schema 从源头移除 `request_input` 分支；模型只能按当前节点允许的其它动作
  提交决定。

默认值保持 `True`，因为 M5 和仓库中其它确实需要补充输入的 Workflow Step 仍使用现有行为。
本次不是为旧保险协议增加兼容路径，而是为同一业务工作流中的不同节点声明不同权限。

### 6.2 必须同时落实的机械边界

仅修改 Prompt 不足以解决问题。实现必须包含以下边界：

1. **定义边界**：`WorkflowStep` 和 Pipeline DSL 保存并编译 `allow_request_input`。
2. **Schema 边界**：`WorkflowAgent._tool_schema()` 在开关为 `False` 时不生成
   `request_input` 的 `oneOf` 分支。
3. **首次解析边界**：即使 Provider 或替换模型返回 Schema 外的 `request_input`，
   `_decision_from_response()` 也必须明确拒绝。
4. **执行前复核边界**：`validate_execution_decision()` 再次拒绝不允许的
   `REQUEST_INPUT`，防止自定义 Executor 或被篡改的持久化决定绕过首次解析。
5. **提示一致性**：模型请求中的 `active_step`、当前指令和协议修正提示都展示真实的
   `allow_request_input`，不能在 Schema 已经禁止时仍告诉模型“资料不足就补问”。
6. **领域配置**：M6 设置 `allow_request_input=False`；M5 不设置，继续使用默认 `True`。

### 6.3 为什么不修改公共 Continuation

`WorkflowInteractionContinuation.workflow_interaction_ids` 本来允许携带多个 ID。其它 Workflow
可能合法地产生多个待答项，所以不能为了保险方案把公共 Continuation 强制改成单 ID。

本次应从源头阻止 M6 产生非法补问。这样既保持公共状态模型不变，也不会把“应该由哪个节点
收集资料”的领域规则错误下沉到通用 Service 编排层。

### 6.4 为什么不在 M6 聚合成一个批量问题

把 6 个问题机械合并成一个 `/customer_context_answer` 仍不完整：M6 Handler 当前只根据 M5
输出形成 Review Candidate，不负责把新的 `CustomerContextAnswerBatch` 合并回 M5 状态。强行
在 M6 收集资料会引入新的轮次、合并和 Candidate 重建语义，改动更大，也违背 M6 的原始职责。

因此，本次不在 M6 新建批量 Input，而是取消 M6 的补问权限。

## 7. 预期行为

修改后，M6 的模型可见 Tool Schema 不再包含：

```json
{
  "action": "request_input",
  "input_requests": []
}
```

M6 必须返回 `action="execute"`，并提交 `CustomerContextReviewDraft`。首次 Candidate 仍由 Handler
忽略模型自行提出的 changes，只使用 M5 结果；收到销售人员明确的 Review 修改意见后，后续
iteration 仍可使用 LLM 生成强类型修改。

客户信息中仍为空的 `healthcare_preference`、`social_insurance_type`、
`family_medical_history` 等非关键字段保持为空，不阻止 M6 形成 Review Candidate，也不生成新
Interaction。

M5 行为不变：如果确定性关键字段检查发现真正影响方案正确性的高风险信息仍缺失，它仍通过
一个 `/customer_context_answer` Interaction 一次性询问。

## 8. 预计修改文件

### 8.1 业务 Workflow 框架

- `business/src/business_platform/workflows/models.py`
  - 为 `WorkflowStep` 增加 `allow_request_input`。
  - 补充字段作用、适用范围和缺少该字段会造成的后果。
- `business/src/business_platform/workflows/pipeline.py`
  - 让 `PipelineNode`、`node()`、`WorkflowPipeline.step()` 和编译函数传递该字段。
- `business/src/business_platform/workflows/agent.py`
  - 按开关裁剪 Tool Schema。
  - 在响应解析和执行前复核中拒绝越权 `REQUEST_INPUT`。
  - 同步模型指令、`active_step` 和修正提示。

### 8.2 保险方案领域

- `business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py`
  - 在 M6 节点声明 `allow_request_input=False`。
  - 在节点说明和相关中文注释中明确 M5/M6 的职责边界。

### 8.3 文档

- 本交接文档：每完成一个步骤立即更新状态和完成记录。
- `business/src/business_platform/workflows/README.md`：补充 `allow_request_input` 的使用说明，
  防止后续 Workflow 作者继续只靠 Prompt 限制补问。

不会修改测试文件、数据库迁移、Workflow 版本号、Service 版本号、DeerFlow、LangChain 或
LangGraph。

## 9. 实施风险和检查重点

1. `_tool_schema()` 的 `oneOf` 至少必须保留一个分支。M6 不允许 skip，因此最终应只剩
   `execute`。
2. Prompt、请求快照和 Schema 必须一致。否则模型可能持续生成 Schema 已禁止的动作。
3. 不能只在 `_decision_from_response()` 拒绝。Schema 必须先缩小，执行前还要再次复核。
4. Pipeline DSL 中通过 `parallel()`、`serial()` 使用 `node()` 创建的普通 Skill，也要能传递
   该字段；不能只改 `WorkflowPipeline.step()`。
5. `StepAgentMode.DISABLED` 不调用 WorkflowAgent，`allow_request_input` 对它没有执行意义；
   注释必须说清楚，避免开发者把该开关误认为 Handler 返回 `SkillNeedsInput` 的总开关。
6. Handler 自己返回 `SkillNeedsInput` 不受该字段控制。本次只禁止 WorkflowAgent 在 Handler
   之前自行补问；M5 Handler 的确定性批量补问必须继续有效。
7. 当前工作区已有大量未提交修改。静态检查时只查看本任务涉及的差异，不得把其它修改归入
   本任务成果。

## 10. 分步计划和实时进度

| 步骤 | 内容 | 状态 | 完成标准 |
| --- | --- | --- | --- |
| 1 | 阅读可靠性规范，分析日志和创建路径 | 已完成 | 确认 6 个请求来自 M6 WorkflowAgent 的 `request_input` |
| 2 | 与用户确认 M5/M6 职责和机械限制方案 | 已完成 | 用户确认 M6 不允许补问，并允许新增 Step 级开关 |
| 3 | 创建本进度与交接文档 | 已完成 | 文档记录目的、方案、步骤、风险和接手方法 |
| 4 | 在 Workflow 定义和 Pipeline DSL 中增加 `allow_request_input` | 已完成 | 字段从 DSL 编译进 `WorkflowStep`，中文注释完整 |
| 5 | 在 WorkflowAgent Schema、解析、执行复核和提示中落实开关 | 已完成 | Schema 移除分支，两个运行时边界拒绝越权动作，提示保持一致 |
| 6 | 在保险方案 M6 关闭补问，并更新 Workflow 使用说明 | 已完成 | M6 设置 `False`，M5 保持原行为，文档说明职责边界 |
| 7 | 做静态差异检查并完成交接记录 | 已完成 | 不运行测试；完成 `git diff --check`、定向搜索和人工核对 |

## 11. 完成记录

### 2026-08-31：完成步骤 1

- 完整阅读 `TOOL_CALL_RELIABILITY_GUIDE.md`。
- 读取 `debug.log` 第 17611～17638 行。
- 展开第 17615、17618、17628 行完整 JSON，确认故障不是 Provider HTTP 或 Tool JSON 错误。
- 追踪 `_controlled_plan_interaction()`、`_workflow_continuation()`、
  `WorkflowAgent._tool_schema()`、`_decision_from_response()` 和 Pipeline DSL。
- 确认公共 Continuation 支持多个 ID，不能在公共层简单截取第一个。

### 2026-08-31：完成步骤 2

- 向用户说明 M6 主动 `request_input` 的新证据。
- 用户确认 M6 本来就不应提出新问题。
- 用户同意增加 Step 级 `allow_request_input` 机械开关，并在 M6 关闭。

### 2026-08-31：完成步骤 3

- 创建本文档。
- 写明断代实施方案、代码边界、风险、预期行为和后续步骤。

### 2026-08-31：完成步骤 4

- 在 `WorkflowStep` 增加 `allow_request_input`，默认值为 `True`。
- 在 `PipelineNode`、`node()` 和 `WorkflowPipeline.step()` 增加同名参数，并在
  `_workflow_step()` 中把它编译进普通 Skill 的 `WorkflowStep`。
- 增加定义期校验：非 Skill 节点不能借用这个开关，`StepAgentMode.DISABLED` 节点也不能声明
  一个实际无人读取的 `allow_request_input=False`。
- 注释明确说明：该开关只限制 Handler 前的 WorkflowAgent 决定，不限制 Handler 自己返回
  `SkillNeedsInput`。

### 2026-08-31：完成步骤 5

- `WorkflowAgent._tool_schema()` 现在只在 `allow_request_input=True` 时生成
  `request_input` 的 `oneOf` 分支；关闭后仍至少保留 `execute` 分支。
- `_decision_from_response()` 增加首次解析围栏。即使 Provider 没有遵守 Tool Schema，越权的
  `request_input` 也会在形成 `StepAgentDecision` 前被拒绝，并进入现有有界协议修正。
- `validate_execution_decision()` 增加 Handler 前复核。自定义 Executor、恢复数据或被篡改的
  决定不能绕过首次解析重新获得补问权限。
- 当前请求、普通协议修正、损坏 Tool JSON 修正和历史投影都携带真实的
  `allow_request_input` 与 `allowed_actions`，避免 Schema 已经关闭补问但文字仍要求补问。
- 通用系统 Prompt 改为以当前 Tool Schema 为准：只有 Schema 提供 `request_input` 时才能
  补问；没有该分支时只能使用权威快照执行，非必需空字段保持为空且不得编造。

### 2026-08-31：完成步骤 6

- 在 M6 `review-completed-customer-context` 的 Pipeline 定义中设置
  `allow_request_input=False`，没有改变 M5 的默认 `True`。
- 更新 M6 的 Skill description 和 Step description，明确它只审核并冻结 M5 的结果，未填写
  的非关键字段保持为空，不得继续扩大资料收集范围。
- 在 M6 配置旁增加中文注释，说明原来的多个 Interaction 是怎样产生的、为什么会破坏
  Service Continuation 的唯一绑定，以及该开关不会阻止 Handler 返回 `SkillNeedsInput`。
- 更新 `business/src/business_platform/workflows/README.md`，说明开关的适用范围、Schema 与
  两道运行时围栏，以及资料补全应放在前置节点的使用原则。
- 没有修改 M5、Workflow/Skill/Service 版本号、数据库迁移、测试代码、DeerFlow、LangChain
  或 LangGraph。

### 2026-08-31：完成步骤 7

- 对本任务涉及的 6 个已有文件和本文档执行 `git diff --check`，没有发现空白或补丁格式
  错误。
- 定向搜索 `allow_request_input`，确认传递链完整：`PipelineNode` → `WorkflowStep` →
  `_tool_schema()` → 首次响应解析 → Handler 前复核 → 请求和修正提示 → M6 配置。
- 定向搜索所有相关 `request_input` 指令，确认仍写有“execute 或 request_input”的内容只位于
  `allow_request_input=True` 的动态分支；M6 的 Schema 和提示不会再暴露该动作。
- 确认保险方案中只有 M6 显式设置 `allow_request_input=False`，M5 继续使用默认 `True`。
- 确认当前 Workflow 和 Skill 版本常量仍为原值 `15`，本任务没有调整 Service 版本，也没有
  修改数据库迁移。
- 按用户要求，没有导入模块、启动服务、运行测试、运行测试收集、编译检查或执行工作流。
- `git status` 显示的 `business/tests/test_plan_recommendation_workflow.py` 修改在本任务开始前
  已经存在；本任务没有打开、编辑或覆盖它。

## 12. 中断后的接手方法

如果工作在步骤 4～7 中断，接手者按以下顺序继续：

1. 先运行 `git status --short`，确认工作区仍有大量用户修改；不要执行 reset、checkout 或清理。
2. 阅读本文第 6～10 节，找到第一个“未开始”或“进行中”的步骤。
3. 阅读对应文件当前差异，避免覆盖用户已经修改的相邻代码。
4. 修改业务 Workflow 框架时同时检查：Schema、首次解析、执行前复核、请求提示四个边界。
5. 每完成一个步骤，立即把第 10 节状态改为“已完成”，并在第 11 节增加完成记录。
6. 最后只做静态检查，不运行任何测试；不要修改测试文件或版本号。

如果发现实现必须改变 M5/M6 已确认职责、需要修改 DeerFlow/LangChain/LangGraph、需要恢复旧
任务，或者需要数据库迁移，应停止编码并先向用户说明，因为这些内容超出本次授权范围。
