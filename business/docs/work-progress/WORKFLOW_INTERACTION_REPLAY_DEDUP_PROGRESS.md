# Workflow 交互重复提交治理：工作进度与交接

## 一、工作目的

本次工作要解决教学指导 Workflow 在用户回答确认或 Router 选择时出现的重复提交错误：

```text
WorkflowStateError: interaction is not pending: <interaction_id>
```

已观察到两类实例：

1. 用户回答“确认”时，同一个 `CONFIRMATION` 类型 `interaction_id` 被再次提交；
2. 用户回答“直接发布”时，同一个 `SELECTION` 类型 `interaction_id` 被再次提交。

`WorkflowInteraction` 的一次性消费规则本身是正确的：第一次合法回答应把状态从
`PENDING` 改为 `RESOLVED`，不同回答不能覆盖已经生效的决定。当前缺口是调用链没有为
“完全相同的回答重放”提供幂等结果；Lead Agent 同一轮生成重复 Tool Call，或客户端因
网络问题重试时，第二次调用会被当成非法状态转换并打印异常。

本次还要缩减教学 Tool 在 `WAITING_CONFIRMATION` 和 `WAITING_SELECTION` 状态返回的
完整 `TaskInstance`。完整快照同时包含历史 `interactions` 和当前
`pending_interactions`，会占用大量上下文并增加模型选择旧 ID 或重复调用的概率。

## 二、用户要求与实施边界

- 必须持续更新本文档，详细记录目的、计划、已完成工作和剩余工作，保证任务中断后
  可以交接。
- 不新增或修改测试代码。
- 不运行测试。
- 不做前后版本兼容；确认后的新交互记录直接采用新契约，不为旧快照补写或推断回答。
- 新增或修改的关键注释使用详细中文；注释中出现的类、方法、属性、字段和步骤 ID
  等代码实体保留原本的英文标识。
- 用户未指定、且会影响交互幂等语义或作用范围的选择，必须先确认再修改运行代码。
- 当前工作树已有大量未提交改动。本次只能精确修改本任务涉及的 Workflow 模型、控制
  逻辑、教学 Tool 投影及本文档，不能回滚或整理无关改动。

## 三、原因分析

### 已确认的状态机行为

- `TaskStateController.apply_interaction_responses()` 只接受状态为
  `InteractionStatus.PENDING` 的记录。
- 第一次确认回答会调用 `resolve_interaction_record()`，再完成确认步骤。
- 第一次 Router 选择会写入 Router 决策，随后调用
  `resolve_interaction_record()`。
- 相同 `interaction_id` 再次进入时，记录仍存在，但状态已是 `RESOLVED`，因此抛出
  `interaction is not pending`。

### 触发重复提交的外层条件

- Lead Agent 通过 `create_agent()` 绑定多个 Tool，没有像内部 `WorkflowAgent` 那样
  显式设置 `parallel_tool_calls=False`。
- 日志表现符合一次模型响应生成两个相同 `tutorial_guidance_task(action="respond")`
  Tool Call：第一个成功消费交互，第二个随后读取到 `RESOLVED` 并报错。
- `_tutorial_action_result()` 目前只精简 `WAITING_INPUT`；确认和选择状态返回完整
  `TaskInstance`，其中同时出现历史交互和当前待答交互，输入上下文已增长到约
  17K～20K tokens。

### 不能简单吞掉所有重复回答

如果对任何 `RESOLVED` 记录都直接返回成功，以下冲突会被错误掩盖：

- 第一次提交 `approved=True`，第二次提交 `approved=False`；
- 第一次选择 `publish`，第二次选择 `editor-review`；
- 第一次提交一个 `input_patch`，第二次使用同一个 ID 提交不同事实。

因此只有“同一个 `interaction_id` 且结构化回答完全相同”才能作为幂等重放；不同回答
必须返回明确冲突，不能覆盖第一次决定。

## 四、待确认的实施方案

推荐采用以下组合，而不是全局关闭 Lead Agent 的并行 Tool Call：

1. 在通用 `WorkflowInteraction` 审计记录中保存第一次成功消费的结构化回答。
2. `TaskStateController.apply_interaction_responses()` 遇到 `RESOLVED` 时：
   - 如果本次回答与已保存回答完全相同，将其视为幂等重放，不再次修改步骤或任务；
   - 如果回答不同，抛出明确的回答冲突错误；
   - `CANCELLED` 仍然拒绝。
3. 不为没有已保存回答的旧 `RESOLVED` 记录推断结果；旧记录重放仍明确失败，符合“不做
   前后版本兼容”的约束。
4. 将教学 Tool 的 `WAITING_INPUT`、`WAITING_CONFIRMATION` 和
   `WAITING_SELECTION` 统一投影为精简结果，只返回当前 `pending_interactions` 所需的
   `task_id`、`step_id`、`interaction_id`、类别、展示内容和下一步说明，不返回完整
   历史 `interactions`。
5. 不全局设置 `parallel_tool_calls=False`。全局禁用会影响 Lead Agent 中其它可以安全
   并行的只读 Tool；通用精确幂等协议可以同时处理同轮重复调用和网络重试。

这是会改变通用 Workflow `respond` 语义的设计选择，必须得到用户确认后才能修改运行
代码。

## 五、实施步骤与状态

### 步骤 1：审计异常调用链和现有交互模型

状态：**已完成**

已经做：

- 已检查 `tutorial_guidance_task()`、`execute_workflow_action()`、
  `WorkflowTaskOperations.respond_to_interaction()`、
  `WorkflowEngine.respond_to_interaction()` 和
  `TaskStateController.apply_interaction_responses()` 的完整调用链。
- 已确认两个异常发生在同一处 `PENDING` 状态检查，且都属于交互重复消费。
- 已确认内部 `WorkflowAgent` 的 `parallel_tool_calls=False` 不约束外层 Lead Agent。
- 已确认教学 Tool 对确认/选择状态返回完整快照，是上下文膨胀和历史 ID 暴露的风险点。

还要做：

- 无。

### 步骤 2：确认幂等作用范围和冲突语义

状态：**已完成**

需要确认：

- 是否采用第四节的推荐组合：通用 Workflow 层保存并识别完全相同的回答重放，不同
  回答报冲突；教学 Tool 精简全部待交互状态；不全局关闭 Lead Agent 并行 Tool Call。

已经做：

- 已记录推荐方案、选择理由和简单吞错的风险。
- 用户已确认采用第四节的推荐组合。
- 用户已特别确认本次改动范围只能位于
  `/Users/yucuigao/src/insurance_product_sales/business`：
  - 可以修改 `business_platform.workflows` 的通用交互模型与控制逻辑；
  - 可以修改 `business_platform.integrations.deerflow.tools` 的教学 Tool 投影；
  - 不得修改 `backend/packages/harness/deerflow/agents/lead_agent/agent.py`；
  - 不得修改 DeerFlow 的全局模型、Tool 调度逻辑或 `parallel_tool_calls` 配置。
- 已确认完全相同回答重放视为幂等成功，不同回答重放报冲突，`CANCELLED` 继续拒绝。

还要做：

- 无。

### 步骤 3：实现通用交互回答幂等协议

状态：**已完成**

计划：

- 为 `WorkflowInteraction` 增加首次成功回答的持久化审计字段。
- 修改 `resolve_interaction_record()`，在状态变成 `RESOLVED` 时同步记录规范化回答。
- 修改 `apply_interaction_responses()`，识别完全相同的 `RESOLVED` 回答并安全跳过，
  对不同回答返回明确冲突。
- 添加详细中文注释，说明 `WorkflowInteraction`、`WorkflowInteractionResponse`、
  `TaskStateController` 和 Repository JSON 快照如何配合，以及缺少响应审计会导致的
  后果。
- 不增加旧字段推断或旧快照兼容分支。

还要做：

- 无。

已经做：

- 已为 `WorkflowInteraction` 增加 `resolved_response_fingerprint`，保存首次成功回答
  的规范化 SHA-256 指纹，不复制可能敏感的回答正文。
- 已更新 `WorkflowInteraction` 和 `WorkflowInteractionResponse` 的详细中文注释，
  说明持久化指纹、一次性决定和幂等重放如何配合，以及缺少指纹时无法区分重试与冲突
  的后果。
- 已在 `TaskStateController` 增加统一的
  `interaction_response_fingerprint()`：
  - 使用 `WorkflowInteractionResponse.model_dump(mode="json",
    exclude_none=True)` 取得受检结构；
  - 递归排序 JSON 键并使用固定分隔符；
  - 对规范化 UTF-8 JSON 计算 SHA-256。
- 已增加 `is_exact_resolved_replay()`，供正常状态归约和并发 CAS 冲突恢复共享同一
  指纹比较规则。
- 已修改 `resolve_interaction_record()`，让状态变成 `RESOLVED` 时同步保存回答指纹。
- 已修改 `apply_interaction_responses()`：
  - 完全相同的 `RESOLVED` 回答直接跳过，不重复合并输入、确认或选择；
  - 不同回答重用同一个 ID 时返回明确冲突；
  - 没有指纹的已解决记录不做推断；
  - `CANCELLED` 仍按非待答交互拒绝；
  - 返回是否实际应用了新回答。
- 已修改 `WorkflowEngine._advance_one()`，当全部回答都是幂等重放时直接返回当前权威
  快照，不写入 RUNNING、不递增 revision，也不调度 DAG。
- 已修改 `WorkflowEngine.respond_to_interaction()`：
  - 顺序重放在完整推进前直接识别；
  - 不存在、不同回答和取消记录继续明确失败；
  - 两个并发调用都先看到 PENDING 时，第二个调用若遇到 `TaskConflictError`，只重读
    一次权威快照并比较持久化指纹；完全相同才返回成功，其它冲突继续抛出。
- 已补齐预检查与第二次权威读取之间的竞态：
  - 任务刚好进入终态时，完全相同回答仍幂等成功，不同回答继续报冲突；
  - 任务刚好被暂停时，完全相同回答返回当前 SUSPENDED 快照，新回答不能绕过 resume；
  - 合法终态中若异常残留 PENDING 交互，只修改内存副本后报错，不重新打开终态任务。
- 已同步 `WorkflowEngine.respond_to_interaction()` 和公共
  `execute_workflow_action()` 的中文说明。
- 全部改动位于 `business` 目录，没有修改 DeerFlow Lead Agent 或全局并行 Tool
  配置。

### 步骤 4：精简教学 Tool 的待交互返回

状态：**已完成**

计划：

- 抽取统一的 `pending_interactions` 精简投影。
- 分别保留 `INPUT`、`CONFIRMATION` 和 `SELECTION` 所需的请求字段。
- 返回明确 instruction，要求只使用数组中当前真实的 `task_id` 和
  `interaction_id`。
- 不返回完整历史 `interactions`、步骤快照或 Agent 消息。
- 添加详细中文注释，说明精简投影与通用 Workflow 审计记录的职责边界。

还要做：

- 无。

已经做：

- 已增加 `_tutorial_pending_interaction_payload()`，按 `InteractionKind` 只投影当前
  待答项所需字段。
- `INPUT` 投影保留 path、prompt、reason、sensitive。
- `CONFIRMATION` 投影保留 prompt、risk。
- `SELECTION` 投影保留 prompt、候选 ID/说明、推荐候选和理由；不暴露内部
  Skill/Subworkflow 目标引用。
- 已增加 `_tutorial_waiting_instruction()`，分别说明三类等待状态下一轮必须提交
  input_patch、approved 或 selected_candidate_id，且必须使用实际 task_id 和
  interaction_id。
- 已修改 `_tutorial_action_result()`，统一精简 `WAITING_INPUT`、
  `WAITING_CONFIRMATION` 和 `WAITING_SELECTION`，只读取
  `TaskInstance.pending_interactions`，不返回完整历史 interactions、步骤输出或 Agent
  消息。
- 已更新 `tutorial_guidance_task()` 的详细说明，记录三类精简等待结果和完全相同
  response 的安全重放语义。

### 步骤 5：同步说明并完成人工静态审阅

状态：**已完成**

计划：

- 更新相关 docstring 和用户可见 Tool 参数说明。
- 人工审阅完全相同回答、冲突回答、取消交互和三类待答投影的代码路径。
- 检查本次目标文件差异与工作树状态。
- 不新增或修改测试代码，不运行测试、Workflow 或测试性质的验证命令。
- 更新本文档的最终已完成内容、剩余风险和交接事项。

还要做：

- 无。

已经做：

- 已更新 `business/src/business_platform/workflows/README.md`，记录响应指纹、顺序/并发
  幂等重放、不同回答冲突和 CAS 失败方只重读一次的公开使用语义。
- 已更新 `business/src/business_platform/workflows/TECHNICAL_GUIDE.md`，记录规范化 JSON
  与 SHA-256 的生成方式，以及重放不递增 revision、不调度下游的技术边界。
- 已人工审阅三类首次回答路径，确认只有合法 PENDING 记录会写入指纹并产生新状态
  转换。
- 已人工审阅顺序重放路径，确认相同指纹在 `respond_to_interaction()` 预检查阶段直接
  返回，不进入完整 DAG 推进。
- 已人工审阅并发路径，确认 CAS 失败后只重读一次；只有最新记录为 RESOLVED 且指纹
  完全相同才返回成功。
- 已人工审阅冲突和取消路径：
  - RESOLVED + 不同指纹返回 `interaction response conflicts with resolved response`；
  - RESOLVED 但没有新协议指纹时不推断旧回答；
  - CANCELLED 继续返回 `interaction is not pending`；
  - 未知 ID 继续返回 `interaction is unavailable`。
- 已人工审阅终态与暂停竞态，确认幂等重放不会重新打开任务，新回答不能绕过生命周期
  约束。
- 已人工审阅 `_tutorial_pending_interaction_payload()`：
  - INPUT 只返回输入请求字段；
  - CONFIRMATION 只返回确认展示字段；
  - SELECTION 只返回候选 ID/说明和推荐信息；
  - 三类 TaskInstance 等待结果都只读取 `pending_interactions`。
- 已对本次八个目标代码/文档文件执行 `git diff --check`，检查通过，没有空白错误。该
  命令只检查补丁格式，没有运行代码或测试。
- 已核对工作树状态：本次运行代码和说明改动全部位于 `business` 目录；没有修改
  `backend/packages/harness/deerflow/agents/lead_agent/agent.py`，没有修改 DeerFlow
  全局 `parallel_tool_calls` 配置。
- 工作树中原本存在多项 `backend/tests` 改动，本次没有编辑、覆盖或整理这些既有
  文件。
- 遵照用户要求，没有新增或修改测试代码，也没有运行测试、Workflow、编译测试或
  测试性质的验证命令。

## 六、当前交接

步骤 1 至步骤 5 均已完成，没有剩余代码或文档工作。通用 Workflow 交互现在可以安全
识别完全相同的顺序/并发回答重放，同时继续拒绝冲突回答和取消记录；教学 Tool 的三类
等待状态只向 Lead Agent 返回当前待答交互。

受用户“不做测试”约束，本次没有进行运行环境验证。后续如由其他人验收，应分别观察
同一确认/选择的两个相同 Tool Call、同一 ID 的不同回答，以及三类精简 JSON 返回；不
得把所有 RESOLVED 回答无条件吞掉，也不得修改 DeerFlow Lead Agent 或全局
`parallel_tool_calls` 配置。
