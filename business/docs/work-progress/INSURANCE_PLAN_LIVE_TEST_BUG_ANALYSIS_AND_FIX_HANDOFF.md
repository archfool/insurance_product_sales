# 保险方案真实多轮测试故障分析与后续修复交接

## 1. 当前状态速览

- 创建日期：2026-08-11
- 当前阶段：**已完成保费 Tool 输入合同收缩，并已修复 Workflow 级交互投影对 `step_id=null` 的错误拒绝；等待动态验证**
- 2026-08-12 后续说明：真实日志中又发现 `ServiceAgent` 连续把外层选择理由写进业务输入。
  该问题的断代 Tool 外壳、精确修正协议、动态 Schema 收窄和实施进度统一记录在
  [`SERVICE_AGENT_TOOL_ARGUMENT_REPAIR_PROGRESS.md`](SERVICE_AGENT_TOOL_ARGUMENT_REPAIR_PROGRESS.md)。
  本文后面出现的 `arguments` / `reason` 示例是当时故障现场和历史步骤，不再代表当前模型
  可见协议；当前协议只接受 `capability_input` / `selection_reason`。
- 本文目的：完整保存本次真实多轮测试发现的故障、证据、根因判断、修复建议和验收标准，
  使后续开发者不必重新翻阅整段对话和 1.4 MB 的日志，也能继续实施修复。
- 已经做了什么：
  - 使用与 `backend/debug.py` 相同的 Python 环境和 Lead Agent 入口执行七轮真实对话；
  - 把每轮用户输入、Lead Agent 回答和 Tool Call 保存成独立 transcript；
  - 把测试期间的应用日志追加到 `backend/debug.log`；
  - 对照 LangChain `create_agent`、LangGraph `ToolNode`、DeerFlow Adapter、
    `ServiceAgent`、`VerticalServiceRuntime` 和保险方案 Primary Capability 完成调用链分析；
  - 确认这次失败不是一个单独的“预算字段错误”，而是多个边界问题依次触发形成的连锁故障。
- 已经确认的修复决策：
  - Bug 一不修改 DeerFlow 的 Lead Agent、固定图、Middleware、`ThreadState` 或 Gateway
    扩展协议；
  - 接受 DeerFlow 原有的 `model → tools → model` 路径，由 Lead Agent 统一整理普通结果和
    等待结果；
  - Adapter 不再创建等待 `AIMessage`，也不再返回 `Command(goto=END)`，而是返回普通
    `ToolMessage`；
  - Workflow Interaction 定位信息放入 `ToolMessage.artifact`，下一轮只读取紧邻上一轮
    用户请求产生的受控 Tool 结果；
  - 业务服务层继续复核 Interaction 是否真实且仍为 `PENDING`，并增加同一 Lead Run 内
    的持久化请求防重；
  - Bug 二保持 Lead Agent 只选择服务并传递用户原话，不允许 Lead Agent 生成保险业务参数；
  - `PlanRecommendationCapabilityInput` 改为由 `action` 判别的强类型命令，
    `coverage_needs`、`premium_budget` 和 Interaction 回答都引用真实业务 Model；
  - Workflow Input 回答按 `/customer_id`、`/coverage_needs`、`/premium_budget` 和
    `/profile_conflict_resolution` 四条真实路径建立服务专用强类型答案，再由 Python
    确定性转换为 `WorkflowInteractionResponse`；
  - 所有参数结构和当前 `PENDING` Interaction 的匹配检查必须发生在执行、租约和长期状态
    写入之前；不在 Handler 中第一次解释任意 `dict`；
  - Bug 二按断代方案直接替换契约并提升服务、Capability 和 Prompt 版本，不解析旧字段、
    不恢复旧 arguments、不做代码或数据库前后版本兼容；本 Bug 本身不新增数据库字段；
  - Bug 三新增持久化 `ServiceCapabilityAttempt`，把“本次调用尝试”与长期
    `ServiceCapabilityRun` 分开；`ServiceRoutingDecision` 继续只记录选择理由；
  - 输入、目标、权限等执行前错误只结束 Attempt，不取得 Handler 执行权，也不修改
    ServiceInvocation、Primary Run 或 Workflow Task；
  - 已关联 `workflow_task_id` 的长期 Primary Run 只投影真实 `TaskInstance` 状态，不能因为
    任意 Python 异常直接变成 `FAILED`；只有真实 Task 为 `FAILED` 才允许业务失败向上归约；
  - Workflow Primary Capability 必须绑定只读状态探针；执行后异常先重新读取 Task，再决定
    Run、Invocation 和 Attempt 状态；结果无法确定时标记 Attempt 为 `INDETERMINATE`，阻止
    自动重复 WRITE/IRREVERSIBLE 操作；
  - Bug 三直接在业务基础 DDL 中增加 Attempt 表和索引，不写迁移、不回填旧记录、不恢复或
    自动修复旧代码已经标成 `FAILED` 的运行，不做代码或数据库前后版本兼容；
  - Bug 四规定普通 `AIMessage.content` 永远不能创建、替换或结束一个成功
    `ServiceResponse`；ServiceAgent 的每个合法出口都必须是经过 Pydantic 校验的 Tool；
  - 新增 `service_finish` 和 `service_no_action`：前者只能引用本次调用中最后一个真实 Tool
    结果并原样返回，后者明确表示本次没有执行能力，不能伪装成业务成功；
  - 用 `CapabilityCompletionPolicy` 直接替换 `stop_agent_after_execution`：Workflow Primary
    和写操作成功后立即返回，只有明确允许组合的能力才继续到 `service_finish`；
  - 用带执行证据的强类型 `ServiceAgentOutcome` 和判别式 `ServiceResponse` 替换旧的可选字段
    组合；无 Tool 文本只能有界修正，不能把普通文字送入 Lead Tool 结果；
  - Bug 四不新增专用数据库表；若 Receipt 持久化新的 Response JSON，则直接采用新结构并
    使用清理后的新数据库，不解析、不迁移、不回填旧结果，也不保留代码兼容分支；
  - Bug 五把预期目标判断从异常文本改为判别式 `TargetPolicyDecision`，固定为
    `RESOLVED`、`REPAIR_WITH_CANDIDATE`、`ASK_USER_TO_SELECT`、`ASK_USER_FOR_INPUT`、
    `RETURN_NO_ACTION`、`FAIL_NON_RETRYABLE` 六种结论；
  - 只有 `REPAIR_WITH_CANDIDATE` 可以再次进入模型循环；Selection、Input、No Action 和
    Fail 都由 Runtime 确定性结束，不能统一写成 `retryable=true`；
  - 增加稳定 `TargetReasonCode`、独立目标修正次数、修正指纹和停滞检测；唯一目标由策略
    直接绑定，多目标形成持久化 Selection，零目标不得静默变成 `start`；
  - Target Decision 在租约下按 revision/fingerprint 再次核对；状态已变化时只读刷新并重新
    决策，不使用过期候选执行；
  - Bug 五复用 `ServiceRoutingDecision`、`ServiceCapabilityAttempt`、`ServiceInteraction` 和
    Receipt，不新增专用表；直接修改当前基础 DDL 保存新审计字段，不迁移、不回填、不双写
    旧 TargetPolicyError 或 RoutingDecision 数据。
  - Bug 六规定业务 Tool 函数体内部产生的 Pydantic `ValidationError` 绝不能原样越过业务
    Tool 边界；负责 `model_validate()` 的代码层必须立即结合当前 phase 解释、记录并转换错误；
  - 根级校验错误的 `loc=()` 不能被丢弃：有业务 `base_path` 时映射到该路径，没有时统一映射
    到 `$`；对外错误使用强类型 `ServiceErrorEnvelope`，不再依赖 `str(exc)`；
  - ServiceAgent 输入阶段的校验错误可以在独立预算内有界修正；Handler、Workflow 提交、结果
    校验或 Repository 阶段的同类错误不得回到模型自动重试，必须结合 Attempt 和真实 Task
    对账；
  - 判别式 `ServiceResponse.ERROR/INCOMPLETE` 必须生成 `status="error"` 的普通
    `ToolMessage` 和结构化 Artifact；业务 Adapter 作为最后一道转换边界，保证原始
    `ValidationError` 不会到达 LangGraph `ToolNode`；
  - 真正发生在 Lead Tool 外层参数上的校验错误，单独使用业务 Tool 的
    `handle_validation_error` 公共接口格式化；该配置只处理 `user_request` 等外层参数，不能
    被用来掩盖 Tool 函数体内部错误；
  - Bug 六不修改 `.venv`、LangGraph、DeerFlow Lead Agent、固定图、Middleware 或
    `ThreadState`；复用 Bug 一的 Receipt 和 Bug 三的 Attempt，不新增专用表，不兼容旧错误
    JSON、旧 Artifact、旧数据库记录或旧运行。
  - 2026-08-11 已完成六个 Bug 的跨章节统一审查。审查确认总体方向可以兼容，但
    `ServiceResponse`、Continuation、Receipt、Attempt、phase、ServiceAgent Outcome、Target
    Decision 和 Error Envelope 必须先冻结成一套公共契约，不能按各 Bug 原先的独立草案分别
    落地；最终统一方案见第 13.4～13.15 节。
- 2026-08-12 真实测试进一步确认：模型第一次生成的保险方案嵌套参数会在 Runtime 的完整
  `input_model` 校验处被拒绝。步骤 0～6 原先只返回字段路径和笼统提示，不便于日志排查，也
  不足以告诉下一轮模型应该怎样修正。第 14 节新增步骤 7，专门补齐完整诊断日志、稳定错误
  说明、Pydantic 原始错误和逐项修改建议。
- 正在做什么：本次针对 `calculate-premiums` 协议失败的输入合同收缩与 Prompt/Tool
  description 示例补强已经落盘；同时已修复第 21 节记录的 Workflow 级 Review 输出失败。
- 还要做什么：使用清理后的新数据库重新执行第 15 节验证清单和真实多轮对话，重点观察
  首次 Tool Call 成功率、JSON 长度、Review/Confirmation 的 `loop_scope`、修正次数以及
  产品表是否仍完整。本轮没有新增或修改测试代码，也没有运行测试，因此不能把静态检查
  通过写成业务行为已经验证通过。
- 测试边界：本次只执行了一次真实多轮测试；没有在分析后再次调用模型，也没有修改或清理
  数据库。测试中的业务 Repository 使用当前进程内存实现，进程结束后不会留下本次客户的
  服务运行数据。

接手者应先完整阅读本文，再查看当前 `git status --short`。仓库中还有此前任务留下的未提交
修改，不能把它们当成本故障修复的一部分回退或覆盖。

## 2. 本次测试的目的

测试模拟一个用户在同一条 Lead Agent 对话里依次办理两个不同服务：

1. 启动教学任务；
2. 补充教学主题和字数要求；
3. 创建客户 00003 的客户档案；
4. 为客户 00003 启动保险方案推荐；
5. 在保险方案 Workflow 的档案 Review 中修改两个字段；
6. 接受修改后的档案；
7. 输入年度保费预算 3 万元至 10 万元，且不包含已有保单保费；
8. 预期最终到达保额分配 Review。

这个场景同时验证以下能力：

- Lead Agent 是否只负责选择垂直服务；
- `insurance_plan_service` 是否能在同一 Workflow 上连续恢复；
- Workflow Interaction ID 是否能从展示轮可靠传到回答轮；
- Review 的 `revise` 和 `accept` 是否能命中同一个 Candidate；
- 预算自然语言是否能转换成真实的 `AnnualPremiumBudget`；
- 每条用户消息是否只进入一次保险方案服务；
- 教学任务和保险方案任务是否互不串线。

## 3. 复现环境和证据位置

### 3.1 Python 环境

实际解释器：

```text
/Users/yucuigao/src/insurance_product_sales/backend/.venv/bin/python
```

版本：

```text
Python 3.12.11
```

`backend/.venv/bin/python3` 是 `backend/.venv/bin/python` 的链接，两者最终指向同一个
Python 3.12.11 环境。因此本次故障与解释器不一致无关。

### 3.2 测试文件

```text
business/tests/test_insurance_plan_conversation_live.py
```

测试命令必须从 `backend/` 目录执行：

```bash
RUN_INSURANCE_PLAN_CONVERSATION_LIVE=1 \
  PYTHONPATH=. .venv/bin/python -m pytest \
  ../business/tests/test_insurance_plan_conversation_live.py -vv -s
```

### 3.3 本次逐轮记录

```text
.deer-flow/live-tests/
insurance-plan-conversation-live-insurance-plan-f6cc965f0f384aafa848218f09fa72f6.json
```

这份 JSON 包含：

- thread ID 和 owner ID；
- 实际 Python 解释器；
- 每轮用户原话；
- 每轮最终回答；
- 每轮新增的 LangChain 消息；
- Lead Agent 调用的 Tool 名和参数；
- Tool 返回值或外层错误文本。

### 3.4 本次应用日志

```text
backend/debug.log
```

本次运行对应：

```text
第 6729 行至第 6905 行
时间：2026-08-11 12:17:59 至 12:21:41
```

`debug.log` 使用追加模式。后续重跑前必须记录当时的行数或开始时间，不能把其它调试会话
混进本次分析。

## 4. 测试结果

pytest 最终结果：

```text
1 failed, 1 warning in 223.36s
```

失败断言：

```text
轮次 revise_profile_draft 重复调用 insurance_plan_service 2 次
```

唯一 warning 是 LangGraph serializer 的待弃用提醒，与本次业务故障无关。

### 4.1 逐轮结果

| 轮次 | 用户意图 | 实际结果 | 结论 |
|---|---|---|---|
| 1 | 启动教学任务 10086 | 成功，进入主题 Input | 正常 |
| 2 | 提交“人工智能、100-200 字” | 成功，生成写作简报 Confirmation | 正常 |
| 3 | 创建客户 00003 详细档案 | 成功，`coverage_needs` 八个维度均有值 | 正常 |
| 4 | 启动客户 00003 保险方案 | 成功创建 Workflow 并展示档案 Review | 表面成功，但等待轮次边界已经失效 |
| 5 | 修改档案草稿两个字段 | 第一次命中原 Run 后发生空错误；Lead 又调用一次服务 | 失败，原 Primary Run 随后消失 |
| 6 | 接受修改后的档案 | 无法找到活动 Primary Run，最终耗尽 `max_model_rounds` | 前一轮失败的连锁结果 |
| 7 | 输入 3-10 万预算 | 同一轮调用服务四次，并三次尝试 `action=start` | 失败，未到达保额分配 |

### 4.2 原保险方案运行的真实定位信息

第四轮成功启动时产生：

```text
ServiceInvocation ID:
bacfdea4-9042-4075-b645-2b1d212e97bd

ServiceCapabilityRun ID:
bb49d028-c9f3-4433-8192-8c25f76f475e

Workflow task ID:
b4572b75-40e8-4cf4-98e3-b23e292c917b

Workflow Interaction ID:
6fb5f9d4-4376-5884-ac66-2fb1a1be9d19
```

第五轮第一次调用时，日志明确记录目标策略已经正确解析为：

```text
action=respond
start_new_invocation=False
invocation_id=bacfdea4-9042-4075-b645-2b1d212e97bd
run_id=bb49d028-c9f3-4433-8192-8c25f76f475e
```

因此“第一次修改调用完全找不到原 Run”不是事实。它先找到了正确 Run，随后在回答结构校验
阶段失败，并把原 Run 终结，才导致后续请求看不到活动实例。

## 5. 相关执行层级

理解本故障前，必须先分清三个 Agent/Workflow 层级：

```text
用户
  ↓
Lead Agent
  ↓ 调用 insurance_plan_service
ServiceAgent
  ↓ 选择 start/respond/status 等业务 Action
保险方案 Workflow
  ↓ 执行档案 Review、预算 Input、保额分配等 DAG 步骤
```

- Lead Agent 只应该判断“进入哪个垂直服务”。
- ServiceAgent 只应该在当前垂直服务内部选择 Capability 和业务 Action。
- Workflow 才负责真正的持久化任务状态和人机交互。

当前问题的本质是这三个层级的消息、校验和失败边界没有完全封闭：

1. Workflow 已经要求等待用户，但 Adapter 把受控 Interaction ID 放在自己生成的
   `AIMessage` 上，又试图用 `Command(goto=END)` 阻止标准 `tools → model` 路径；Lead Agent
   继续运行后，最终回答与受控定位信息分离；
2. ServiceAgent 的结构化数据没有在执行前完整校验；
3. 一个模型协议错误被当成整个 Workflow 运行失败；
4. 业务服务入口没有按同一 Lead Run 做持久化防重，失败后的重复 Tool Call 和
   ServiceAgent 继续尝试扩大了错误范围。

## 6. 完整故障链

```text
保险方案进入档案 Review
  ↓
Adapter 写入带 Workflow Interaction ID 的等待 AIMessage
  ↓
Adapter 返回 Command(goto=END)
  ↓
LangChain create_agent 预先装配的 tools → model 固定边仍然执行
  ↓
Lead Agent 又生成一条没有受控标记的普通 AIMessage
  ↓
用户下一轮回答时，最近一条 AIMessage 没有 Interaction 标记
  ↓
reply_to_workflow_interaction_ids 变成空集合
  ↓
ServiceAgent 失去“用户正在回答哪一项”的强绑定，只能根据运行快照推断
  ↓
本次恰好仍推断出原 respond Run，但生成的 response 内部结构不合法
  ↓
WorkflowInteractionResponse 在 Handler 内才执行校验并抛出 ValidationError
  ↓
VerticalServiceRuntime 把长期 Primary Run 和 ServiceInvocation 标记为 FAILED
  ↓
下一次调用的活动上下文里不再包含原 Run
  ↓
ServiceAgent 反复尝试 status/interactions/advance，最后耗尽 max_model_rounds
  ↓
预算轮被解释成新的 action=start
  ↓
premium_budget 是任意 dict，模型生成错误字段名
  ↓
新的 ServiceInvocation/CapabilityRun 在 Handler 校验阶段再次失败
  ↓
Lead Agent 继续重试，最终向用户报告“服务协议障碍”
```

## 7. Bug 一：`Command(goto=END)` 没有真正结束 Lead Agent 轮次

> 阅读说明：第 7.1～7.4 节只用于还原旧实现、真实消息顺序和故障原因，不是待实施方案。
> 第 7.5～7.14 节是用户最终确认的唯一有效方案。凡是“增加 DeerFlow Middleware”、
> “修改固定边”、“扩展 `ThreadState`”或“保留 Adapter 等待 `AIMessage`”的旧建议，均已
> 被替换，不得据此编码。

### 7.1 原设计意图

`finish_vertical_service_turn_if_waiting()` 在服务返回 Review、Input、Confirmation 或
Selection 时：

1. 写入一条精简 `ToolMessage`，保存 service、invocation、run、task 和 Interaction ID；
2. 写入一条可直接展示的 `AIMessage`；
3. 在 `AIMessage.additional_kwargs` 中保存受控 Workflow Interaction 标记；
4. 返回 `Command(goto=END)`，希望当前 Lead Agent 轮次结束。

期望消息顺序：

```text
Lead Tool Call
  → ToolMessage
  → 带标记的等待 AIMessage
  → 当前轮次结束
  → 用户下一条回答
```

### 7.2 实际消息顺序

真实 transcript 中第四轮的消息顺序是：

```text
Lead Tool Call
  → ToolMessage
  → vertical-service:...:waiting AIMessage（带受控标记）
  → Lead Agent 又生成一条普通 AIMessage（不带标记）
  → 用户下一条回答
```

这证明 `goto=END` 没有成为当前编译图唯一的后继路径。

### 7.3 为什么会这样

Lead Agent 使用 LangChain `create_agent()`。这个工厂为了实现标准 ReAct 循环，会预先
装配：

```text
model → tools → model
```

当前安装版本的 `_make_tools_to_model_edge()` 只有在以下情况才从 `tools` 退出：

- 本轮所有 Tool 都是 `return_direct=True`；或者
- 本轮产生了结构化输出 Tool。

`insurance_plan_service` 是普通 `@tool`，`return_direct` 使用默认值 `False`。因此固定边
仍会选择 `model`。

本项目实际运行表明，Tool 返回的动态 `Command(goto=END)` 没有取消这条已经装配的固定
边，而是形成两个后继方向：

```text
tools
  ├─ Command 动态方向 → END
  └─ create_agent 固定方向 → model
```

`END` 在这里是图中的一个目的地，不是“立即杀掉整张图其它分支”的全局命令。

### 7.4 为什么这不只是重复展示文字

Adapter 生成的等待 `AIMessage` 和 Lead Agent 后来生成的普通回答，虽然文字相似，但系统
含义不同：

| 消息 | 是否可直接展示 | 是否带真实 Workflow Interaction ID |
|---|---|---|
| Adapter 等待消息 | 是 | 是 |
| Lead Agent 整理回答 | 是 | 否 |

`_reply_to_workflow_interaction_ids()` 为避免使用旧页面、旧问题或其它服务的标记，只信任
当前用户消息之前最近的一条 `AIMessage`。最近消息变成 Lead 的普通回答后，它会立即返回
空集合，不会继续向前跨过该消息寻找旧标记。

严格相邻规则本身是正确的。若简单改成“继续向前找任意旧标记”，下面这种对话就可能串线：

```text
系统：请审核客户 00003 的档案    ← 有标记
用户：先帮我查天气
系统：今天上海有雨               ← 无标记
用户：接受
```

最后的“接受”不能自动提交到更早的档案 Review。因此不能放宽标记搜索规则。最终方案是把
受控定位信息放到刚才那次服务 `ToolMessage.artifact` 中，并且下一轮只检查紧邻上一用户
请求的服务 Tool 结果；无需再强行中止 DeerFlow 的标准 `tools → model` 路径。

### 7.5 最终确认的修复方向

本节记录的是已经由用户确认的最终方案，后续开发者不得再按旧的“给 DeerFlow Lead Agent
增加 Middleware”方案实施。

修复目标不是阻止 DeerFlow 的 `tools → model` 固定边，而是恢复标准 Tool 调用语义：

```text
Lead Model
  ↓
insurance_plan_service
  ↓
业务 Adapter / VerticalServiceRuntime / ServiceAgent / Workflow
  ↓
普通 ToolMessage
  ↓
Lead Model 阅读并整理
  ↓
结束当前用户轮次
```

具体决策如下：

1. Adapter 不再创建任何等待 `AIMessage`。
2. Adapter 不再返回 `Command(goto=END)`。
3. `insurance_plan_service` 保持 `return_direct=False`，接受 DeerFlow 原有的
   `model → tools → model` 路径。
4. 普通完成结果和等待用户结果，都由 Lead Agent 生成最终用户可见回答。
5. Adapter 返回一条普通 `ToolMessage`，以满足前一条 Tool Call 的消息协议。
6. Lead 可读内容放入 `ToolMessage.content`。
7. 模型不应使用、但下一轮 Adapter 需要读取的可信定位信息放入
   `ToolMessage.artifact`。
8. 下一轮只检查紧邻上一轮用户请求产生的受控 Tool 结果，不跨多个历史轮次搜索旧 ID。
9. Artifact 只提供定位线索；服务端必须读取 Repository 复核 Interaction 是否仍为
   `PENDING`。
10. 业务服务入口增加同一 Lead Run 内的持久化防重，不依赖提示词阻止重复 Tool Call。

修复后的消息顺序应为：

```text
HumanMessage：用户请求
  ↓
AIMessage：Lead 调用 insurance_plan_service
  ↓
ToolMessage：Adapter 返回 content + artifact
  ↓
AIMessage：Lead 整理后的最终回答
  ↓
HumanMessage：用户下一轮回答
```

不得再出现：

```text
ToolMessage
  ↓
Adapter AIMessage
  ↓
Lead AIMessage
```

### 7.6 为什么该方案不需要修改 DeerFlow

实施时只使用 DeerFlow/LangChain 已经公开的 Tool 运行接口：

- `Runtime.context`：读取宿主注入的 `thread_id` 和生产环境 `run_id`；
- `Runtime.state`：读取当前消息历史；
- `ToolMessage`：返回一次普通 Tool 执行结果；
- `ToolMessage.artifact`：保存不发送给模型、但业务 Adapter 后续需要使用的数据。

以下 DeerFlow 代码都不需要修改：

```text
backend/packages/harness/deerflow/agents/lead_agent/agent.py
backend/packages/harness/deerflow/agents/thread_state.py
backend/packages/harness/deerflow/agents/middlewares/
backend/app/gateway/extensions.py
```

也不允许修改：

```text
backend/.venv/lib/python*/site-packages/langchain*/
backend/.venv/lib/python*/site-packages/langgraph*/
```

本次修复不增加自定义 Lead Middleware、不改变固定图、不扩展 DeerFlow `ThreadState`，也不
需要让 Gateway Extension 提供新的 Middleware 注册钩子。

注意，“使用 `Runtime.context["run_id"]`”属于读取 DeerFlow 已经提供的公开运行信息，
不等于修改 DeerFlow。生产 Gateway 的 worker 已经注入该字段；`backend/debug.py` 没有
Gateway Run ID 时，由业务 Adapter 使用当前 `HumanMessage.id` 回退。

### 7.7 Adapter 应返回什么

当前实现从 Tool 函数返回一个 `Command`，并把 `ToolMessage` 和 `AIMessage` 放在
`Command.update` 中。修改后，Tool 函数应直接返回一条 `ToolMessage`。Artifact 先通过最终
Pydantic Model 构造，再使用 JSON 模式导出，保证消息检查点和不同持久化后端只需要保存
标准 JSON 数据：

```python
return ToolMessage(
    content=lead_visible_content,
    tool_call_id=runtime.tool_call_id,
    name="insurance_plan_service",
    artifact=trusted_artifact.model_dump(mode="json"),
)
```

这里三部分职责必须保持清楚：

- `content`：发送给 Lead Model，用于组织最终自然语言回答；
- `tool_call_id`：与 Lead 先前发出的 Tool Call 精确配对，保持 Provider 消息协议完整；
- `artifact`：由可信 Python Adapter 生成，保存下一轮定位所需的内部数据，不发送给模型。

`ToolMessage` 已经是 LangChain Tool 可以直接返回的合法类型。Tool 不需要再通过
`Command.update` 把它写入消息，也不需要另外创建 `AIMessage`。

#### 7.7.1 `ToolMessage.content` 建议结构

等待用户时，建议返回模型容易理解、但不暴露内部可填写目标参数的结构：

```json
{
  "status": "waiting_review",
  "awaiting_user": true,
  "display": {
    "prompt": "请核对以下客户档案……",
    "reason": "客户档案必须确认后才能继续",
    "risk": "",
    "options": []
  },
  "instruction": "请向用户展示当前问题并等待回答；本轮不要再次调用本服务。"
}
```

普通完成时：

```json
{
  "status": "completed",
  "awaiting_user": false,
  "result": {
    "summary": "保险方案已完成",
    "output_data": {}
  },
  "instruction": "请整理结果并回答用户。"
}
```

同一 Lead Run 发生重复调用时，不得生成一份会覆盖第一次等待上下文的全新 `blocked`
业务结果。若第一次结果已经完成，第二次 ToolMessage 必须重放同一份稳定内容，只额外说明
这是防重重放：

```json
{
  "status": "waiting_review",
  "awaiting_user": true,
  "replayed": true,
  "message": "这是同一用户轮次第一次稳定结果的防重重放，本次没有重复执行业务操作。",
  "display": {
    "prompt": "请核对以下客户档案……"
  },
  "instruction": "请使用这份稳定结果回答用户，不要在本轮继续调用本服务。"
}
```

只有同一 `lead_turn_key` 下出现不同请求指纹时，才返回
`duplicate_service_call_conflict`。该冲突结果不能删除同一轮第一次稳定结果中的 Continuation；
上一轮窗口解析器仍应优先识别已经 `FINALIZED` 的权威 Receipt 结果。

`content` 中的 `instruction` 是帮助 Lead 正确表达的软约束，不能代替后文的持久化防重、
TargetPolicy 和 Workflow 状态校验。

#### 7.7.2 长内容和 Tool 输出预算

客户档案 Review 可能很长，`ToolOutputBudgetMiddleware` 可能外置或截断
`ToolMessage.content`。因此：

1. 状态、`awaiting_user` 和下一步说明应放在 content 前部；
2. 面向 Lead 的必要摘要不能只放在尾部；
3. 完整 Workflow Request 继续以 Repository 为权威，不把完整任务快照复制进 artifact；
4. Interaction 定位不能依赖 content，因为 content 可能被截断；
5. 定位信息放在 artifact 后，即使 content 被替换，`ToolMessage.model_copy()` 仍会保留
   未被覆盖的 artifact。

### 7.8 `ToolMessage.artifact` 的可信契约

建议在业务 DeerFlow Adapter 中增加严格 Pydantic Model，例如：

```python
class VerticalServiceToolArtifact(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    artifact_version: Literal["vertical_service_tool.v1"]
    producer: Literal["business_platform.vertical_service_adapter"]
    service_id: str
    receipt_id: str
    lead_turn_key: str
    request_fingerprint: str
    response_fingerprint: str
    response_kind: Literal[
        "capability_result",
        "interaction_required",
        "no_action",
        "incomplete",
        "error",
    ]
    replayed: bool
    service_invocation_id: str | None
    capability_run_id: str | None
    workflow_task_id: str | None
    continuation: VerticalServiceContinuationArtifact | None
    error: VerticalServiceErrorArtifact | None
```

字段用途：

- `artifact_version`：为严格解析和将来明确断代提供依据；不识别的版本必须安全拒绝，不能
  猜测字段含义；
- `producer`：区分业务 Adapter 生成的 artifact 与任意普通 Tool artifact；
- `service_id`：防止保险方案服务误读其它垂直服务标记；
- `receipt_id`：把同一 Lead Run 内的首次结果和所有防重重放关联起来；
- `request_fingerprint`：用于识别同一个 `lead_turn_key` 下是否出现了不同用户请求；
- `response_fingerprint`：用于判断多条 ToolMessage 是否只是同一稳定结果的等价重放；
- `response_kind`：直接对应最终判别式 `ServiceResponse.kind`，不再另外维护容易分叉的
  `result_kind` / `outcome_kind` 两套命名；
- `replayed`：说明本条 ToolMessage 是否来自 Receipt 的稳定结果重放；它只影响审计，不改变
  Response 或 Continuation 语义；
- `service_invocation_id`：用于日志、诊断和服务实例交叉校验；
- `capability_run_id`：用于定位服务能力运行，但不能绕过 owner 校验；
- `workflow_task_id`：用于交叉检查 Interaction 所属真实任务；
- `continuation`：保存本轮实际展示的 Workflow 或 Service Interaction 定位信息；只有该字段
  非空时，下一轮才形成待答上下文；
- `error`：只保存可公开的 `error_id`、错误类别、phase、是否已执行和是否可在协议阶段修正，
  不保存原始异常正文。

`VerticalServiceContinuationArtifact` 使用 `kind` 判别联合：

```text
WorkflowInteractionContinuationArtifact
  → service_invocation_id / capability_run_id / workflow_task_id
  → workflow_interaction_ids

ServiceInteractionContinuationArtifact
  → service_invocation_id
  → service_interaction_id
```

`awaiting_user` 不再作为可以独立填写的 Artifact 字段；它由
`continuation is not None` 唯一推导，避免出现 `awaiting_user=false` 但仍携带 Interaction ID
的矛盾数据。

Artifact 不保存：

- 完整客户档案；
- 健康、收入、保单等敏感正文；
- 完整 Workflow Task 快照；
- 用户回答正文；
- 允许模型自行执行的 `action`、任意 task/run 覆盖参数。

Artifact 是“可信定位线索”，不是最终执行权威。即使字段格式合法，服务仍必须读取当前
Repository 重新校验。

### 7.9 下一轮只读取紧邻上一轮 ToolMessage

当前 `_reply_to_workflow_interaction_ids()` 查找当前 `HumanMessage` 之前最近的
`AIMessage`。修改后应改为按“用户轮次窗口”查找受控 `ToolMessage`。

假设消息历史是：

```text
H1：对客户 00003 进行保险方案推荐
A1：Lead 调用 insurance_plan_service
T1：保险服务 ToolMessage，artifact 中保存 review-003
A2：Lead 向用户展示档案审核问题

H2：把家庭年收入改成 70 万元
A3：Lead 再次调用 insurance_plan_service
```

第二次 Adapter 执行时的算法：

1. 在 `Runtime.state.messages` 中找到当前轮最后一条 `HumanMessage`，即 H2；
2. 在 H2 之前找到紧邻的上一条 `HumanMessage`，即 H1；
3. 只检查开区间 `(H1, H2)` 内的消息；
4. 从中筛选 `ToolMessage.name == 当前服务 Tool 名` 的消息；
5. 使用 `VerticalServiceToolArtifact.model_validate()` 校验 artifact；
6. 要求 `producer`、`service_id` 和当前服务完全一致；
7. 要求 `continuation` 非空；
8. 按 `receipt_id + response_fingerprint` 合并同一稳定结果的等价重放；`replayed=true` 不会让
   结果变成新的业务结论；
9. 若同一轮还包含 `duplicate_service_call_conflict` 或 `request_in_progress`，优先采用已经
   `FINALIZED` 且带 Continuation 的权威 Receipt 结果，不能让后来的防重说明抹掉待答上下文；
10. 从判别式 Continuation 读取 `workflow_interaction_ids` 或 `service_interaction_id`，构造统一
    `ServiceRequest.reply_to_continuation`；
11. 到达 H1 后立即停止，不得继续扫描更早消息。

若出现以下任一情况，应返回空上下文并让服务层走安全选择/补充流程：

- 上一轮没有受控等待 ToolMessage；
- artifact 无法通过严格 Model 校验；
- `service_id` 不匹配；
- `continuation` 为空；
- 同一轮存在多个 Receipt 或多个不同响应指纹，且无法确定哪一份是权威等待结果；
- Artifact 中 Interaction ID 为空、重复或超出数量上限；
- 上一轮在等待 ToolMessage 后又执行了其它有业务影响的 Tool，无法确认用户当前回答对象。

严禁为了“提高命中率”跨过多个 `HumanMessage` 向前查找历史 Interaction。下面的“接受”
不得自动提交给更早的档案 Review：

```text
系统：请审核客户 00003 的档案
用户：先帮我查天气
系统：今天上海有雨
用户：接受
```

### 7.10 服务端必须再次复核 `PENDING`

`reply_to_workflow_interaction_ids` 只表达“当前用户很可能正在回答刚才展示的问题”，不能
直接授权写入。

推荐校验顺序：

```text
ToolMessage.artifact 提供 Interaction ID
  ↓
按 owner + scope + service 查询真实 ServiceInvocation / CapabilityRun
  ↓
检查 Run 最近 output_data 快照是否曾公开该 ID
  ↓
根据 workflow_task_id 读取 Workflow Repository 当前待答集合
  ↓
确认 Interaction 仍存在且 status=PENDING
  ↓
确认 task_id、run、service、owner 和 Interaction 归属一致
  ↓
确认 InteractionKind 与回答结构匹配
  ↓
才允许执行 respond
```

具体要求：

1. Artifact 中的 owner 相关信息不能替代 Runtime 注入的真实 owner；建议 artifact 根本不
   保存 owner。
2. `workflow_task_id`、Run ID 和 Interaction ID 只能作为交叉校验值，不能覆盖 Repository
   查到的真实目标。
3. Interaction 已为 `RESOLVED` 时：完全相同回答只走既有幂等语义；不同回答必须拒绝。
4. Interaction 已为 `CANCELLED` 时：必须拒绝，不能恢复旧问题。
5. ID 不存在或属于其它 task/run 时：必须拒绝，不能根据 prompt 文本重建。
6. 同时命中多个待答目标时：创建明确的 `ServiceInteraction.SELECTION`，不能猜测。
7. 当前 `plan_service.py` 已有“服务 Run 快照＋Workflow 实时 pending 集合”两次核对基础，
   应在此基础上加强，不应删除实时复核。

### 7.11 同一 Lead Run 内的请求防重

接受标准 ReAct 路径意味着 Lead Model 在看完 Tool 结果后理论上仍可能再次调用 Tool。
提示词只能降低概率，不能保证不发生。因此必须在业务服务入口增加硬防护。

#### 7.11.1 生成 `lead_turn_key`

优先使用生产 Gateway 已经注入的：

```python
runtime.context["run_id"]
```

生成：

```text
run:<gateway-run-id>
```

`backend/debug.py` 和直接嵌入式调用当前没有 Gateway Run ID，因此按以下顺序回退：

1. 当前最新 `HumanMessage.id`，生成 `message:<human-message-id>`；
2. 若消息 ID 极端情况下为空，使用
   `thread_id + 当前 HumanMessage 轮次序号 + 当前内容规范化 SHA-256` 生成回退键。

不能只使用用户文本哈希，因为同一用户在不同轮次可能合法地重复说“接受”或“继续”。

#### 7.11.2 增加业务请求防重记录

建议在通用服务层增加一个持久化模型，名称可采用
`ServiceRequestReceipt`。它位于业务服务框架，不属于 DeerFlow：

```python
class ServiceRequestReceipt(BaseModel):
    id: str
    owner_id: str
    scope_id: str
    service_id: str
    lead_turn_key: str
    request_fingerprint: str
    claim_status: Literal["claimed", "finalized"]
    claim_token: str
    lease_expires_at: datetime
    revision: int
    response_kind: ServiceResponseKind | None
    response_fingerprint: str | None
    response_data: dict[str, Any] | None
    error_summary: str | None
    created_at: datetime
    updated_at: datetime
```

数据库建立唯一约束：

```text
(owner_id, scope_id, service_id, lead_turn_key)
```

其语义是：同一 owner、同一会话范围、同一垂直服务、同一 Lead Run，只允许真正进入
ServiceAgent 和业务 Capability 一次。`claim_status` 只描述 Receipt 自身是否已经保存稳定
Response；业务成功、业务错误或结果不确定由 `response_kind` 描述。一个已经形成稳定
`ServiceResponse.ERROR` 的请求同样是 `FINALIZED`，不能错误写成 Receipt 自身失败。

`response_data` 是数据库 JSON 形式，不是任意字典业务入口。写入和重放时都必须使用最终
判别式 `ServiceResponse` 校验；不识别的结构直接拒绝，不为旧 JSON 增加兼容解析。Receipt
只保存有大小上限的 Lead 可见结果、Continuation、Error 和必要执行证据，不复制完整
`TaskInstance`、完整 Workflow 历史或无限增长的客户资料快照。

#### 7.11.3 第一次请求

```text
Adapter 构造受控 ServiceRequest
  ↓
业务运行时原子 claim ServiceRequestReceipt
  ↓ 不存在
创建 claim_status=CLAIMED，写入 claim_token 和租约
  ↓
调用 VerticalServiceRuntime 正常路由和执行
  ↓
保存稳定 ServiceResponse
  ↓
Receipt 更新为 FINALIZED，并保存稳定 Response 及其指纹
  ↓
Adapter 生成 ToolMessage
```

Receipt 必须在调用 ServiceAgent 之前 claim，否则第二次调用仍会重复消耗 ServiceAgent
模型并可能在更深层才冲突。

#### 7.11.4 同一 Lead Run 第二次请求

若 Receipt 已为 `FINALIZED`：

- 不再次调用 ServiceAgent；
- 不再次执行 Capability；
- 不推进 Workflow；
- 不创建新的 ServiceInvocation、CapabilityRun 或 Task；
- 必须重放第一次保存的稳定 `ServiceResponse`；可以在 ToolMessage 的展示层标记
  `replayed=true`，但不能替换成另一份 `blocked` Response；
- 若第一次结果带 Continuation，重放结果必须带完全相同的 Continuation 和 Interaction ID。

若 Receipt 仍为 `CLAIMED` 且租约未过期：

- 第二个调用不能取得业务执行权；
- 同进程可以有界等待第一份结果；
- 跨进程或等待超时则返回“同轮请求正在执行”的稳定结果；
- 绝不能并行执行第二次 WRITE/IRREVERSIBLE 操作。

若 Receipt 为 `CLAIMED` 且租约已过期：

- 不能因为租约过期就直接重新执行；
- 没有任何 Capability Attempt、Invocation、Run 或领域写入痕迹时，才允许以新的
  `claim_token` 原子接管；
- 已存在 Attempt 时，必须先读取 Attempt、Primary Run 和 Workflow Task 对账；
- 能确认稳定结果时补齐 Receipt 为 `FINALIZED`；无法确认时形成稳定
  `ServiceResponse.INCOMPLETE`，不能重放 WRITE/IRREVERSIBLE 操作。

已经形成稳定业务错误时，保存 `ServiceResponse.ERROR` 并把 Receipt 置为 `FINALIZED`。同一
Lead Run 内不得再次进入 ServiceAgent；下一用户轮次携带新的 `lead_turn_key` 后，才按 Error、
Attempt 和实时 Task 状态判断能否继续。

#### 7.11.5 请求指纹冲突

Receipt 还要保存当前 `user_request` 的规范化 SHA-256，而不是保存完整敏感原文。

如果同一 `lead_turn_key` 下第二次调用使用了不同的 `user_request`：

- 不得静默重放第一次结果冒充第二次结果；
- 不得执行第二次请求；
- 返回 `duplicate_service_call_conflict`；
- 日志只记录 key、指纹和长度，不记录完整客户请求。

#### 7.11.6 为什么不能只依赖现有 Capability 幂等键

现有 `ServiceCapabilityRun.idempotency_key` 包含随机 `ServiceRequest.request_id` 和
ServiceAgent 生成的 Tool Call ID。Lead 再次调用服务时，这两个值都会变化，因此它不能
识别“同一个 Lead Run 的第二次入口调用”。

两层幂等的职责应为：

```text
ServiceRequestReceipt
  → 防止同一 Lead Run 重复进入服务

ServiceCapabilityRun.idempotency_key
  → 防止已经进入服务后的同一次 Capability Run 重复创建
```

`lead_turn_key` Receipt 只用于 `internal_call=false` 的 Lead Adapter 入口。服务之间的可信
嵌套调用使用父 Attempt/内部调用 ID 形成自己的幂等键，不能伪造一个 Lead Run，也不能因为
缺少 `Runtime.context["run_id"]` 而错误共享同一 Receipt。

#### 7.11.7 内存和 SQL Repository 必须一致

`backend/debug.py` 和真实七轮测试可能使用内存 Repository，Gateway 使用 SQL
Repository。因此：

- 抽象 `ServiceRepository` 增加 Receipt 的 claim/get/complete/fail 操作；
- `InMemoryServiceRepository` 使用同一唯一键和锁语义；
- SQL Repository 使用数据库唯一约束处理并发 claim；
- 两种实现不能一个重放、另一个抛冲突；
- 数据库仍按当前断代方案修改业务基础 DDL，不做旧数据库兼容迁移。

### 7.12 参考旧版保留的其它风险防护

本方案接受“图结构不完全禁止重复 Tool Call”，但要像旧版一样多层降低风险，并在新服务
架构中补上硬防护：

1. Tool docstring 明确：`awaiting_user=true` 后只展示问题，本轮不要再次调用服务。
2. `ToolMessage.content.instruction` 重复给出当前唯一下一步。
3. `ServiceRequestReceipt` 在服务入口真正阻止同轮重复执行。
4. TargetPolicy 在已有未结束 Primary Run 时拒绝把同一回答重新解释成 `start`。
5. `respond` 只能使用真实且仍 `PENDING` 的 Interaction ID。
6. 已解决 Interaction 的完全相同回答按指纹幂等重放，不同回答拒绝覆盖。
7. ServiceAgent 的 `max_model_rounds`、`max_tool_calls` 和 Lead 的循环检测继续作为成本上限，
   但不能代替业务幂等。
8. 所有结构化参数必须在写长期 Run 状态前完成校验；模型协议错误不能先把原 Primary Run
   标成 `FAILED`。
9. WRITE/IRREVERSIBLE 能力不能因为模型重复 Tool Call 而自动重新执行。

旧版也没有从图结构上绝对阻止重复调用。旧版主要依靠显式 `action`、真实 task/interaction
ID、明确下一步说明和 Workflow 状态机降低概率。新版本把外层 Tool 简化为一条用户原话，
内部选择空间更大，因此必须补充 `ServiceRequestReceipt` 这一层入口硬防护。

### 7.13 不采用的方案

本 Bug 已确认不采用以下方案：

1. 不修改 DeerFlow Lead Agent 固定边。
2. 不给 DeerFlow 增加服务专用或通用的等待 Middleware。
3. 不扩展 DeerFlow `ThreadState` 保存业务待答上下文。
4. 不继续依赖 Adapter `AIMessage.additional_kwargs` 保存 Interaction 标记。
5. 不跨多个历史用户轮次搜索旧 `AIMessage` 或旧 ToolMessage。
6. 不把 `insurance_plan_service` 全局设置为 `return_direct=True`。
7. 不只删除 `goto=END`、却保留 Adapter 等待 `AIMessage`；那样仍会有两个回答生成者。
8. 不只靠 Prompt 告诉 Lead“不要重复调用”。
9. 不使用进程内临时字典作为唯一防重手段。
10. 不修改 `.venv` 中的 LangChain/LangGraph 源码。

若未来产品决定所有垂直服务都由 Adapter 完整渲染，才可以单独重新讨论全局
`return_direct=True`；它不属于本次已确认方案。

### 7.14 验收标准

消息和展示：

- 等待结果后不再存在 Adapter 创建的 `vertical-service:...:waiting AIMessage`；
- 每个 Lead Tool Call 只有一条匹配 `tool_call_id` 的 `ToolMessage`；
- 普通完成结果和等待结果都由 Lead Agent 生成最终用户可见 `AIMessage`；
- Adapter 不再返回 `Command(goto=END)`；
- `insurance_plan_service.return_direct` 仍为 false；
- DeerFlow 外层图继续使用原有 `model → tools → model`。

Interaction 定位：

- ToolMessage artifact 保存刚展示的真实 Workflow Interaction ID；
- Lead 最终 `AIMessage` 不带业务标记也不影响下一轮定位；
- 下一轮 Adapter 只从紧邻上一用户轮次的受控 ToolMessage 读取 ID；
- 经过一轮无关对话后，不能自动复用更早 ID；
- Artifact 损坏、服务不匹配或多个目标歧义时不能猜测；
- 服务端必须确认 ID 仍为 `PENDING` 后才能 respond。

同轮防重：

- 生产 Gateway 使用 Runtime `run_id` 生成稳定 `lead_turn_key`；
- `backend/debug.py` 路径使用最新 `HumanMessage.id` 回退；
- 同一 Lead Run 调用两次 `insurance_plan_service` 时，只执行一次 ServiceAgent 和业务能力；
- 第二次调用不能创建新的 ServiceInvocation、CapabilityRun 或 Workflow Task；
- 同一轮不同请求指纹被明确阻止，不能静默覆盖或二次写入；
- 新的用户轮次获得新 key，仍可合法继续原任务；
- 用户明确要求另一客户新建方案时，仍可在新用户轮次创建并行实例。

边界：

- 本 Bug 的实际代码 diff 不包含任何 `backend/packages/harness/deerflow/` 文件；
- 不包含 DeerFlow `ThreadState`、Middleware 或固定图修改；
- 内存和 SQL 业务 Repository 具有一致防重语义；
- 业务基础 DDL 按断代方案修改，不增加旧库迁移或兼容读取。

## 8. Bug 二：保险方案 Capability 的嵌套业务字段是任意 `dict`

### 8.1 当前定义

`PlanRecommendationCapabilityInput` 当前包含：

```python
coverage_needs: dict[str, Any] | None
premium_budget: dict[str, Any] | None
response: dict[str, Any] | None
```

实际生成给 ServiceAgent 的 JSON Schema 对这三个字段都是：

```json
{
  "type": "object",
  "additionalProperties": true
}
```

也就是说，Provider 只知道这里是一个 JSON 对象，不知道里面允许或必须有什么字段。

### 8.2 Review 回答为什么会变成空错误

第五轮日志证明 ServiceAgent 已经选中正确的 `action=respond`、Interaction、Invocation 和
Run。随后外层 Tool 返回：

```text
Error invoking tool 'insurance_plan_service' ... with error:

Please fix the error and try again.
```

完整 ServiceAgent Tool arguments 当前没有写入日志，因此无法逐字还原模型生成的
`response`。但结合以下事实，可以高置信度判断错误发生在统一回答结构校验：

1. `response` 的 Schema 允许任意对象；
2. Handler 执行 `WorkflowInteractionResponse.model_validate(command.response)`；
3. `WorkflowInteractionResponse` 要求 `input_patch`、`approved`、`review`、
   `selected_candidate_id` 恰好一个非空；
4. 该约束由根级 `model_validator` 实现；
5. LangGraph 对根级 ValidationError 的字段过滤会把空位置 `loc=()` 丢弃，最终形成空错误。

最可能的模型错误是没有使用 `response.review` 外壳，或者提交了零个/多个回答字段。即使具体
原始对象以后通过更完整日志确认，`response: dict[str, Any]` 仍然是必须修复的契约缺口。

### 8.3 预算字段为什么反复变化

预算轮中模型先后生成：

```text
annual_premium_budget_min / annual_premium_budget_max
min / max
excludes_existing_policy_premium
excludes_existing_policies
```

真实 `AnnualPremiumBudget` 字段是：

```text
currency
minimum_amount
maximum_amount
includes_existing_policy_premiums
```

用户说“3 万元至 10 万元，不包含已有保单保费”的正确结构是：

```json
{
  "currency": "CNY",
  "minimum_amount": 30000,
  "maximum_amount": 100000,
  "includes_existing_policy_premiums": false
}
```

所以预算使用区间没有问题，错误不是“单值和区间冲突”，而是 ServiceAgent 看不到真实嵌套
Schema，只能根据自然语言猜字段名。

### 8.4 最终确认的修复边界

本节记录的是用户已经确认的完整方案，不再保留“只把三个字段换成 Model”的最低方案作为
实施选项。接手者必须同时完成 Action、Interaction 和保险方案 Input 三层强类型化，不能只
修其中一层后宣称 Bug 已完成。

职责边界固定为：

```text
用户自然语言
  ↓
Lead Agent 只判断进入保险方案服务，并传递 user_request 原话
  ↓
ServiceAgent 根据服务状态选择强类型 Action，并生成业务参数
  ↓
Pydantic 在执行前校验完整结构
  ↓
服务端核对真实 PENDING Interaction
  ↓
Python 确定性转换为 WorkflowInteractionResponse
  ↓
Capability Handler 才能推进 Workflow
```

Lead Agent 的 `insurance_plan_service` 调用参数继续保持简单，不得增加：

```text
action
customer_id
coverage_needs
premium_budget
response
candidate_revision
interaction_id
workflow_task_id
```

这些字段只能由 ServiceAgent 依据当前服务上下文生成，或者由可信运行状态确定性提供。Lead
Agent 不读取保险方案 DAG，也不负责拼装任何结构化保险业务参数。

### 8.5 为什么不能只做三个字段的简单替换

下面的替换是必要的，但单独实施并不完整：

```text
coverage_needs → CoverageNeeds | None
premium_budget → AnnualPremiumBudget | None
response       → WorkflowInteractionResponse | None
```

原因是 `WorkflowInteractionResponse.input_patch` 为了服务所有 Workflow，仍然是通用
`dict[str, Any]`。当保险方案正在等待预算时，真实回答位于：

```json
{
  "input_patch": {
    "premium_budget": {
      "minimum_amount": 30000,
      "maximum_amount": 100000
    }
  }
}
```

只把 `response` 改成公共 `WorkflowInteractionResponse`，仍无法让 ServiceAgent 看见
`input_patch.premium_budget` 的 `AnnualPremiumBudget` Schema。Review 外壳会改善，但预算
Input 仍可能继续猜 `min/max` 等字段。因此最终方案必须增加保险方案服务专用的强类型
Interaction Answer，并由 Python 转换到公共 Workflow Model。

### 8.6 第一层：把不同 Action 建成判别联合类型

当前 `PlanRecommendationCapabilityInput` 把所有 Action 和大量可选字段放在同一 Model 中，
主要依靠根级 `model_validator` 检查字段组合。运行时能够执行该 Validator，但 Provider
Tool Schema 不能完整表达这些 Python 判断，模型仍会看到许多互相无关的可选字段。

应新增以下严格命令：

```text
StartPlanCommand
StatusPlanCommand
ListPlanInteractionsCommand
RespondPlanInteractionCommand
AdvancePlanCommand
SuspendPlanCommand
ResumePlanCommand
CancelPlanCommand
```

建议结构如下，最终命名可以遵循文件现有风格，但语义不得改变：

```python
class _StrictPlanCapabilityModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class StartPlanCommand(_StrictPlanCapabilityModel):
    action: Literal["start"]
    customer_id: str | None = None
    coverage_needs: CoverageNeeds | None = None
    premium_budget: AnnualPremiumBudget | None = None


class StatusPlanCommand(_StrictPlanCapabilityModel):
    action: Literal["status"]


class ListPlanInteractionsCommand(_StrictPlanCapabilityModel):
    action: Literal["interactions"]


class AdvancePlanCommand(_StrictPlanCapabilityModel):
    action: Literal["advance"]


class SuspendPlanCommand(_StrictPlanCapabilityModel):
    action: Literal["suspend"]
    lifecycle_reason: str = Field(min_length=1)


class ResumePlanCommand(_StrictPlanCapabilityModel):
    action: Literal["resume"]


class CancelPlanCommand(_StrictPlanCapabilityModel):
    action: Literal["cancel"]
    lifecycle_reason: str = Field(min_length=1)
```

使用 `action` 作为 Pydantic 判别字段：

```python
PlanRecommendationCommand = Annotated[
    StartPlanCommand
    | StatusPlanCommand
    | ListPlanInteractionsCommand
    | RespondPlanInteractionCommand
    | AdvancePlanCommand
    | SuspendPlanCommand
    | ResumePlanCommand
    | CancelPlanCommand,
    Field(discriminator="action"),
]
```

以上代码用于说明最终 Schema 结构。实际 Python 文件中必须先声明
`RespondPlanInteractionCommand` 及其依赖类型，再声明 `PlanRecommendationCommand`，不能
依靠尚未定义的运行时符号。

为了继续满足通用 `ServiceCapabilityDefinition.input_model` 必须是普通对象 Model 的约束，
在外面保留一层稳定包装：

```python
class PlanRecommendationCapabilityInput(_StrictPlanCapabilityModel):
    command: PlanRecommendationCommand
```

ServiceAgent Tool Call 因此形如：

```json
{
  "arguments": {
    "command": {
      "action": "start",
      "customer_id": "00003",
      "premium_budget": {
        "currency": "CNY",
        "minimum_amount": 30000,
        "maximum_amount": 100000,
        "includes_existing_policy_premiums": false
      }
    }
  },
  "reason": "用户要求为客户00003启动保险方案推荐"
}
```

这一层 `command` 嵌套是明确选择，不需要为了少一层 JSON 而修改通用服务框架的根 Model
约束。Provider 可以通过 `oneOf + discriminator` 直接看见每个 Action 的必填和允许字段，
不再依赖读不到的根级 Validator 猜组合。

### 8.7 第二层：把 Interaction 回答按类型拆分

保险方案可能回答四类 Workflow Interaction：

```text
INPUT
CONFIRMATION
REVIEW
SELECTION
```

应定义四种服务专用回答，并使用 `kind` 作为判别字段：

```python
class PlanConfirmationInteractionAnswer(_StrictPlanCapabilityModel):
    kind: Literal["confirmation"]
    approved: bool


class PlanReviewInteractionAnswer(ReviewResponse):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["review"]


class PlanSelectionInteractionAnswer(_StrictPlanCapabilityModel):
    kind: Literal["selection"]
    selected_candidate_id: str = Field(min_length=1)
```

Review 的业务规则必须在服务边界可见并复用公共语义：

- `decision=revise` 必须有非空 `instructions`；
- `decision=accept/reject` 不得夹带不会被执行的 `instructions`；
- `candidate_revision` 必须存在且大于等于 1；
- 运行时还要核对它等于当前 `ReviewRequest.candidate_revision`。

最终联合类型：

```python
PlanInteractionAnswer = Annotated[
    PlanInputInteractionAnswer
    | PlanConfirmationInteractionAnswer
    | PlanReviewInteractionAnswer
    | PlanSelectionInteractionAnswer,
    Field(discriminator="kind"),
]
```

`PlanInputInteractionAnswer` 在第 8.8 节定义；实际代码必须先声明该类型，再创建上述联合别名。
`PlanReviewInteractionAnswer` 直接继承 `ReviewResponse`，从而复用已有字段和
`validate_decision()`，而不是复制第二套 Review 校验规则；子类只增加服务判别字段和严格的
额外字段策略。

`RespondPlanInteractionCommand` 只允许回答所需字段：

```python
class RespondPlanInteractionCommand(_StrictPlanCapabilityModel):
    action: Literal["respond"]
    interaction_id: str = Field(min_length=1)
    response: PlanInteractionAnswer
```

`interaction_id` 由 ServiceAgent 从当前服务状态中列出的真实 ID 原样选择，不由 Lead Agent
生成。它在目标策略中只是一项断言，不能覆盖 Bug 一中由可信
`reply_to_workflow_interaction_ids` 和 Repository 得出的真实待答目标。

### 8.8 第三层：把保险方案 Input 按真实 path 强类型化

当前保险方案 Workflow 会产生四条明确的 `InputRequest.path`：

```text
/customer_id
/coverage_needs
/premium_budget
/profile_conflict_resolution
```

因此不能继续把服务侧 Input 回答设计为任意 `input_patch`。应定义四种答案：

```python
class CustomerIdInputAnswer(_StrictPlanCapabilityModel):
    field: Literal["customer_id"]
    value: str = Field(min_length=1)


class CoverageNeedsInputAnswer(_StrictPlanCapabilityModel):
    field: Literal["coverage_needs"]
    value: CoverageNeeds


class PremiumBudgetInputAnswer(_StrictPlanCapabilityModel):
    field: Literal["premium_budget"]
    value: AnnualPremiumBudget


class ProfileConflictResolutionInputAnswer(_StrictPlanCapabilityModel):
    field: Literal["profile_conflict_resolution"]
    value: ProfileConflictResolution
```

再使用 `field` 判别：

```python
PlanInputAnswer = Annotated[
    CustomerIdInputAnswer
    | CoverageNeedsInputAnswer
    | PremiumBudgetInputAnswer
    | ProfileConflictResolutionInputAnswer,
    Field(discriminator="field"),
]


class PlanInputInteractionAnswer(_StrictPlanCapabilityModel):
    kind: Literal["input"]
    answer: PlanInputAnswer
```

不得直接复用 `PlanRecommendationTaskInput` 作为一个可选字段很多的 Patch Model，再用普通
`model_dump()` 输出。那样未提供字段的默认 `None` 可能一起进入 Patch，含义也不如单字段
判别类型清楚。每个 `InputRequest.path` 对应一个精确答案，可以保证输出只包含用户当前正在
补充的字段。

例如用户说：

```text
保费预算为3-10万，不包含已有保单保费
```

ServiceAgent 应生成：

```json
{
  "command": {
    "action": "respond",
    "interaction_id": "当前真实预算Interaction ID",
    "response": {
      "kind": "input",
      "answer": {
        "field": "premium_budget",
        "value": {
          "currency": "CNY",
          "minimum_amount": 30000,
          "maximum_amount": 100000,
          "includes_existing_policy_premiums": false
        }
      }
    }
  }
}
```

单值预算仍使用同一个区间 Model 表达，例如每年 5 万元：

```json
{
  "currency": "CNY",
  "minimum_amount": 50000,
  "maximum_amount": 50000,
  "includes_existing_policy_premiums": false
}
```

不得增加单值预算的另一套 Model，也不得把“3-10 万”当成异常格式。

### 8.9 继续复用正式领域模型，不复制手写 Schema

以下字段必须直接引用已有正式 Model：

```text
coverage_needs             → CoverageNeeds
premium_budget             → AnnualPremiumBudget
profile_conflict_resolution → ProfileConflictResolution
review decision            → ReviewDecision / ReviewResponse 既有语义
```

`ServiceCapabilityDefinition.input_json_schema()` 和 `_tool_schema()` 继续从同一 Pydantic
Model 自动生成 Provider Schema，并把 `$defs` 正确提升到 Tool 参数根。禁止：

- 手写第二份 JSON Schema；
- 在 Prompt 中复制一份字段清单作为唯一约束；
- 给 `min/max` 等错误名称增加 Alias；
- 在 Handler 中用字段名猜测代码兼容多种输入；
- 为相同领域对象建立两份会独立演进的字段定义。

服务专用 Answer Model 只负责表达“用户正在回答保险方案哪个 Input/Interaction”，其
`value` 仍引用正式领域 Model，因此不构成第二份预算或保障需求定义。

### 8.10 Python 确定性转换为公共 Workflow 回答

ServiceAgent 不再直接拼装公共 `WorkflowInteractionResponse` 的任意字典。应在
`plan_service.py` 增加一个没有 LLM、没有 Repository 写入的纯转换函数，例如：

```text
_to_workflow_interaction_response(
    answer: PlanInteractionAnswer,
    pending_interaction: WorkflowInteraction,
) -> WorkflowInteractionResponse
```

转换规则固定为：

```text
PlanInputInteractionAnswer
  → WorkflowInteractionResponse(
        input_patch={answer.field: normalized_value}
    )

PlanConfirmationInteractionAnswer
  → WorkflowInteractionResponse(approved=answer.approved)

PlanReviewInteractionAnswer
  → WorkflowInteractionResponse(
        review=ReviewResponse(
            decision=answer.decision,
            candidate_revision=answer.candidate_revision,
            instructions=answer.instructions,
        )
    )

PlanSelectionInteractionAnswer
  → WorkflowInteractionResponse(
        selected_candidate_id=answer.selected_candidate_id
    )
```

`normalized_value` 使用正式 Pydantic Model 的 `model_dump(mode="json")`，不能把原始模型
输入字典原样透传。该函数只转换已经验证完成的对象，不能在这里第一次发现基础字段错误。

### 8.11 结构校验后还必须核对真实 Interaction

Pydantic 能证明回答“长得正确”，但不能证明它回答的是当前真实问题。目标策略在任何长期
状态写入前必须读取完整实时 `WorkflowInteraction`，而不只读取 ID 列表，并完成以下检查：

```text
response.kind=input
  → 真实 Interaction.kind 必须为 INPUT
  → answer.field 必须等于 InputRequest.path 去掉开头斜杠后的字段

response.kind=review
  → 真实 Interaction.kind 必须为 REVIEW
  → candidate_revision 必须等于当前 ReviewRequest.candidate_revision

response.kind=confirmation
  → 真实 Interaction.kind 必须为 CONFIRMATION

response.kind=selection
  → 真实 Interaction.kind 必须为 SELECTION
  → selected_candidate_id 必须属于当前候选白名单
```

还要继续执行 Bug 一已经确认的交叉校验：

- `interaction_id` 必须来自刚展示的受控 Artifact，或者当前状态中唯一可确定的目标；
- owner、scope、service、invocation、run、task 和 Interaction 归属一致；
- Interaction 当前仍为 `PENDING`；
- 已 `RESOLVED` 的相同回答只走既有幂等重放，不同回答拒绝；
- 已 `CANCELLED` 或不存在的 Interaction 拒绝；
- 多个目标不能按时间猜测，必须形成明确 Selection。

ServiceAgent 填写的 `interaction_id` 不能改变目标策略选出的真实 Run。它只能与受控上下文
一致；不一致时应在执行前返回目标错误。

### 8.12 固定输入校验和执行顺序

实施后顺序必须是：

```text
1. ServiceAgent 生成 Capability Tool arguments
2. _CapabilityToolEnvelope 校验通用外壳
3. PlanRecommendationCapabilityInput 校验 command 判别联合类型
4. CoverageNeeds / AnnualPremiumBudget / Answer Model 完成深层校验
5. target_policy 根据受控 ID 和持久化状态确定真实 ServiceInvocation / CapabilityRun
6. target_policy 读取并核对该 Run 的真实 PENDING Interaction、kind、path 和 revision
7. 取得业务执行权或写入任何长期业务运行状态
8. Capability Handler 执行确定性转换
9. Workflow 消费 WorkflowInteractionResponse
```

第 1～6 步失败统一属于执行前协议或目标错误，必须具有：

```text
execution_started=false
```

此时不得：

- 创建 Workflow Task；
- 回答 Workflow Interaction；
- 新建错误的 ServiceInvocation；
- 修改已有 Primary Run 状态；
- 把 ServiceInvocation 或 CapabilityRun 标为 `FAILED`；
- 自动重试可能发生 WRITE/IRREVERSIBLE 操作的 Handler。

这里所说的“长期业务运行状态”不包括为保证审计、防重和并发安全而提前持久化的控制记录。
在已经识别出合法 Capability Tool 名后，可以先写入：

```text
ServiceRequestReceipt
ServiceRoutingDecision
ServiceCapabilityAttempt(status=PREPARING)
必要的 ServiceInteraction
```

这些记录不表示 Handler 已经执行。禁止提前写入的是新的业务 `ServiceInvocation`、Primary
Run 输入/状态、Workflow Task、Workflow Interaction 回答、主体记忆、领域数据库写入和外部
操作。没有 Tool、多个 Tool、未知 Tool 或普通控制 Tool 参数错误没有明确 Capability，不创建
`ServiceCapabilityAttempt`，只形成请求级协议错误和 Receipt 结果。

Bug 三会进一步统一运行时失败归约；Bug 二至少必须保证这三类基础对象错误不再越过
ServiceAgent 的 `normalize_input()` 和目标校验边界。

### 8.13 Handler 不再解释任意业务字典

`context.input_data` 在通用服务层仍以规范化 JSON 保存是合理的。Handler 可以在边界重新执行
一次：

```python
PlanRecommendationCapabilityInput.model_validate(context.input_data)
```

但校验结果中的嵌套值必须已经恢复成强类型对象：

```text
StartPlanCommand.coverage_needs → CoverageNeeds
StartPlanCommand.premium_budget → AnnualPremiumBudget
RespondPlanInteractionCommand.response → 某个 PlanInteractionAnswer 子类
```

Handler 不得再出现以下模式：

```python
WorkflowInteractionResponse.model_validate(command.response)
AnnualPremiumBudget.model_validate(command.premium_budget)
CoverageNeeds.model_validate(command.coverage_needs)
```

这里禁止的是“进入 Handler 后才第一次解释任意 dict”。对已经通过同一强类型契约规范化并
序列化的 JSON 做一次相同 Model 的边界恢复不属于重复猜测，也不会发现新的合法性规则。

### 8.14 严格拒绝额外字段

所有新建的服务命令和 Answer Model 使用：

```python
ConfigDict(extra="forbid", frozen=True)
```

因此下面这种“正式字段和猜测别名一起出现”的数据也必须拒绝：

```json
{
  "minimum_amount": 30000,
  "maximum_amount": 100000,
  "max": 100000
}
```

还要审计被直接复用的：

```text
CoverageNeeds
CoverageNeedAmounts
WorkflowInteractionResponse
ReviewResponse
ProfileConflictResolution
```

如果某个服务入口相关 Model 当前会静默忽略额外字段，应选择以下方式之一，并在代码注释中
说明范围：

1. 正式领域语义本来就不允许额外字段时，直接给正式 Model 增加 `extra="forbid"`；
2. 公共 Model 因其它合法调用方必须保持宽泛时，由严格的保险方案 Answer Wrapper 接收并
   确定性构造公共 Model。

不能为了宽松接入模型输出而添加字段别名、静默丢弃未知键或在失败后猜字段含义。

### 8.15 ServiceAgent 的错误返回和日志

输入错误必须在 ServiceAgent 协议修正阶段形成结构化结果，例如：

```json
{
  "error_kind": "capability_argument_validation",
  "phase": "schema",
  "execution_started": false,
  "retryable": true,
  "field_errors": [
    {
      "path": "command.response.answer.value.minimum_amount",
      "message": "Field required"
    },
    {
      "path": "command.response.answer.value.max",
      "message": "Extra inputs are not permitted"
    }
  ]
}
```

ServiceAgent 可以在既有 `max_model_rounds` 范围内修正仍属于协议阶段的参数，但不能通过提高
轮数掩盖 Schema 缺失。超过修正上限后返回清楚的协议错误，原长期 Workflow 仍保持原状态。

日志只记录：

- service ID、capability ID 和 Action；
- Tool Call ID；
- Interaction、Invocation、Run、Task 的非敏感 ID；
- 错误 phase、异常类型和字段路径；
- `execution_started` 与 `retryable`。

上面这份早期清单已被第 12.16 节和步骤 7 的最新决定替换。Capability 完整业务参数在
`INPUT_VALIDATION` 阶段失败时，日志必须额外记录完整客户档案相关输入、用户原话、完整错误
arguments、业务 Schema、Pydantic 原始错误和堆栈，不能再按本段旧限制裁剪。

### 8.16 版本、代码兼容和数据库兼容

这是一次主动断代的 Capability 输入契约变更。实施时同步提升：

```text
INSURANCE_PLAN_SERVICE_VERSION
INSURANCE_PLAN_PRIMARY_CAPABILITY_VERSION
ServiceAgent prompt_version
```

明确不做：

- 不保留旧 `dict` 输入分支；
- 不接受旧的 `action` 平铺结构和新的 `command` 结构两套格式；
- 不给 `min/max`、`annual_premium_budget_min/max` 或
  `excludes_existing_policies` 增加 Alias；
- 不兼容缺少 `review` 外壳的旧 `response`；
- 不写双版本 Handler；
- 不迁移旧 `ServiceCapabilityRun.arguments`；
- 不保证旧运行中的保险方案任务恢复；
- 不添加旧数据库兼容读取或兼容写入。

本 Bug 只改变 Pydantic 契约、Provider Tool Schema 和执行前校验，不新增数据库列或表，
因此不需要 DDL migration。若开发环境仍保存旧运行数据，按项目已经确认的数据库断代方案
使用清理后的新数据验证；不能为保留旧数据在新代码中增加兼容判断。

版本提升用于明确新契约身份，不代表支持旧版本并行恢复。

### 8.17 预计修改位置

主要实现：

```text
business/src/business_platform/verticals/insurance/plan_service.py
```

职责：

- 定义 Action 判别命令；
- 定义 Interaction 和 Input Answer 判别类型；
- 生成确定性 `WorkflowInteractionResponse`；
- 让 target policy 核对完整实时 Interaction 的 kind/path/revision；
- 删除 Handler 对三个任意业务 `dict` 的首次解释；
- 提升服务、Capability 和 Prompt 版本。

正式领域 Model：

```text
business/src/business_platform/verticals/insurance/models.py
business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py
business/src/business_platform/workflows/models.py
```

职责：复用 `CoverageNeeds`、`AnnualPremiumBudget`、`ProfileConflictResolution`、
`ReviewDecision` 和 `ReviewResponse`，并按第 8.14 节审计额外字段策略。不得复制手写 Schema。

通用服务边界：

```text
business/src/business_platform/services/agent.py
business/src/business_platform/services/models.py
business/src/business_platform/services/orchestration.py
```

职责：确认判别联合类型生成的 `$defs/oneOf/discriminator` 被完整嵌入 Provider Tool Schema；
输出含字段路径的协议错误；保证完整输入和目标校验早于执行状态写入。若现有通用实现已经
满足某项要求，不为了“看起来有改动”重复修改。

本 Bug 不修改：

```text
backend/packages/harness/deerflow/
business/src/business_platform/integrations/deerflow/  # Bug 一另行修改
```

### 8.18 与其它 Bug 的边界

本方案负责回答两个问题：

```text
ServiceAgent 应生成什么结构？
生成的结构在什么时候完成校验？
```

它能阻止 Review 外壳错误、预算别名、缺失保障维度等问题进入 Handler，但不能单独替代：

- Bug 一的 `ToolMessage.artifact`、Interaction 定位和同 Lead Run 防重；
- Bug 三的协议错误与真实执行失败分层；
- Bug 四的 ServiceAgent 无 Tool 普通文本成功出口控制；
- Bug 六的外层 ToolNode 异常归类和脱敏日志改善。

四层关系是：

```text
ToolMessage.artifact
  → 找对用户正在回答的目标

强类型 Capability
  → 生成并验证正确参数

失败状态分层
  → 参数或执行错误不误杀长期任务

ServiceAgent 出口控制
  → 没执行 Tool 时不能伪造成功结果
```

接手者不得把“强类型已完成”当成其它 Bug 自动消失，也不得等所有 Bug 一次性改完后才验证
本节的确定性边界。

### 8.19 验收标准

#### 8.19.1 Lead Agent 职责

- Lead 调用 `insurance_plan_service` 时仍只传用户原话和宿主注入上下文；
- Lead Tool Schema 不出现 `coverage_needs`、`premium_budget`、`response`、
  `candidate_revision` 或 `interaction_id`；
- Lead 不读取保险 Workflow DAG，不构造 Action 或 `WorkflowInteractionResponse`。

#### 8.19.2 Provider Tool Schema

- ServiceAgent Capability Schema 使用 `action` 判别联合类型；
- `action=start` 只显示 start 允许字段；
- `action=respond` 明确要求 `interaction_id` 和判别后的 `response`；
- `premium_budget` 明确显示 `currency`、`minimum_amount`、`maximum_amount` 和
  `includes_existing_policy_premiums`；
- `coverage_needs` 明确显示八个保障维度；
- 每个维度明确显示 `existing_amount`、`target_amount`、`gap_amount` 和
  `measurement_basis`；
- Review Schema 明确显示 `decision`、`candidate_revision` 和 `instructions`；
- 三个目标字段不再表现为单纯的 `additionalProperties: true`；
- `$defs` 引用都能从 Tool 参数根正确解析。

#### 8.19.3 拒绝非法参数

- `min/max`、`annual_premium_budget_min/max` 和错误的 excludes 字段被明确拒绝；
- 缺少 `candidate_revision` 的 Review 被拒绝；
- `review` 与 `approved` 混填的回答无法通过判别类型；
- `decision=revise` 没有 `instructions` 被拒绝；
- `minimum_amount > maximum_amount` 被拒绝；
- 八维保障缺少任一维度被拒绝；
- `gap_amount != max(target_amount - existing_amount, 0)` 被拒绝；
- 正在等待 `/premium_budget` 时提交 `field=coverage_needs` 被拒绝；
- 回答 kind 与实时 Interaction.kind 不一致时被拒绝；
- 未声明的额外字段不被静默忽略。

上述拒绝全部发生在 Handler 和长期状态写入之前，并提供可理解的字段路径。

#### 8.19.4 正常参数

- 启动任务时可直接提供完整 `CoverageNeeds`；
- 启动任务时可直接提供 `AnnualPremiumBudget`；
- Workflow 等待预算时可通过强类型 Input Answer 提交相同预算 Model；
- 单值 5 万预算规范化为 50000～50000；
- 3～10 万预算规范化为 30000～100000；
- “不包含已有保单保费”规范化为
  `includes_existing_policy_premiums=false`；
- Review accept、revise、reject 均生成正确公共回答；
- Confirmation 和 Selection 均生成正确公共回答；
- Handler 收到的是类型恢复后的对象，不再读取任意业务 `dict`。

#### 8.19.5 状态和副作用

任一非法输入不得：

- 创建新 Workflow Task；
- 消费或改变 Workflow Interaction；
- 新建错误的 ServiceInvocation；
- 修改已有 CapabilityRun/Invocation 的长期状态；
- 把 Primary Run 标记为 `FAILED`；
- 触发第二次 WRITE/IRREVERSIBLE 操作。

#### 8.19.6 断代要求

- 新代码中不存在旧字段 Alias、旧结构分支或双版本解析器；
- 不增加数据库兼容迁移；
- 不恢复旧 arguments 或旧运行；
- 服务、Capability 和 Prompt 版本已经提升；
- 使用全新运行完成确定性验证和真实七轮验证。

## 9. Bug 三：模型协议错误会把长期 Primary Run 标记为 `FAILED`

### 9.1 当前失败路径

`VerticalServiceRuntime._invoke_capability()` 当前在取得租约、解析 Run 后，会先把非终态 Run
改为 `RUNNING`。之后只要 Executor/Handler 抛出任意异常，通用 `except Exception` 就会：

```text
ServiceCapabilityRun.status = FAILED
ServiceInvocation.status = FAILED（Primary Capability）
```

这套规则适合“一次 Handler 就是一项完整业务执行”的能力，但不完全适合包装长期 Workflow
的 Primary Capability。

在本次场景中：

- Workflow Task 仍停在档案 Review；
- 用户回答还没有成功通过 `WorkflowInteractionResponse` 校验；
- Workflow 没有被真正提交失败；
- 失败的是 ServiceAgent 生成的调用协议。

然而服务包装层把整个 Primary Run 和 Invocation 终结。`_load_state()` 只读取 READY、
ROUTING、ACTIVE、WAITING_INTERACTION、SUSPENDED 等活动实例，不读取 FAILED 实例。所以下
一轮的 ServiceAgent 上下文显示：

```text
无活动运行、无近期 capability run 记录
```

这正是第六轮无法定位原方案的直接原因。

### 9.2 最终确认的核心原则

本 Bug 的实施原则已经确认，不再把“增加错误类型”作为可选优化。接手者必须按以下语义
拆开状态：

```text
ServiceRoutingDecision
  → 记录为什么选择这个 Capability、Action 和目标

ServiceCapabilityAttempt
  → 记录这一次具体调用尝试执行到哪里、为什么失败、能否安全重试

ServiceCapabilityRun
  → 记录一项长期能力或 Workflow 当前处于什么业务状态

TaskInstance
  → 记录真实 DAG、Step、Interaction 和领域结果
```

唯一允许的失败传播方向是：

```text
真实 TaskInstance.status == FAILED
  ↓
长期 Primary ServiceCapabilityRun == FAILED
  ↓
按 Primary Capability 规则归约 ServiceInvocation == FAILED
```

禁止下面这条旧路径：

```text
任意 Python Exception
  ↓
Primary Run FAILED
  ↓
ServiceInvocation FAILED
```

一次 ServiceAgent 参数错误、目标选择错误或租约冲突，只能结束对应 Attempt，不得改变长期
业务状态。

### 9.3 新增持久化 `ServiceCapabilityAttempt`

需要在通用服务框架新增“单次调用尝试”模型，不能继续把 Attempt 塞进长期 Run，也不能把
执行结果塞进 `ServiceRoutingDecision`。

建议状态：

```python
class ServiceCapabilityAttemptStatus(StrEnum):
    PREPARING = "preparing"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    DEFERRED = "deferred"
    REJECTED = "rejected"
    FAILED = "failed"
    INDETERMINATE = "indeterminate"
```

语义：

- `PREPARING`：已经收到一个 Capability Tool Call，正在做 Schema、目标、权限等执行前
  检查；
- `RUNNING`：完整执行前检查已通过，已经进入 Handler/Executor；
- `SUCCEEDED`：本次调用已经得到稳定结果并完成服务层提交；
- `DEFERRED`：本次 Capability 没有取得 Handler 执行权，但已经成功创建持久化
  Continuation，正在等待用户选择、补充或确认；这不是失败；
- `REJECTED`：执行前被拒绝，`execution_started=false`；
- `FAILED`：执行已经开始，并且可以确认本次尝试失败；
- `INDETERMINATE`：执行可能产生了持久化或外部影响，但当前无法确定结果；禁止自动重放。

建议模型：

```python
class ServiceCapabilityAttempt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    request_id: str
    owner_id: str
    scope_id: str

    service_id: str
    service_version: str
    capability_id: str
    capability_version: str

    invocation_id: str | None
    capability_run_id: str | None
    workflow_task_id: str | None
    tool_call_id: str
    source: ServiceRoutingSource

    status: ServiceCapabilityAttemptStatus
    phase: ServiceExecutionPhase
    execution_started: bool
    side_effect_state: ServiceSideEffectState
    retryable: bool

    arguments_fingerprint: str | None
    error_kind: str | None
    error_code: str | None
    error_summary: str | None
    field_paths: tuple[str, ...]

    run_status_before: str | None
    workflow_status_after: str | None

    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    revision: int
```

Attempt 数据库记录本身仍不复制完整客户档案、健康信息、收入、保单、完整用户原话或完整
错误参数，只保存规范化 SHA-256、字段路径和稳定错误摘要。完整内容进入
`INPUT_VALIDATION` 日志和当前 ServiceAgent 的 `REPAIR_REQUIRED` 修正消息，不扩大到 Attempt
长期持久化表。

### 9.4 `ServiceRoutingDecision`、Receipt、Attempt 和 Run 的分工

已有对象不能互相代替：

```text
ServiceRequestReceipt
  → 防止同一 Lead Run 重复进入整个垂直服务

ServiceRoutingDecision
  → 审计 ServiceAgent 为什么选择某个能力

ServiceCapabilityAttempt
  → 审计一次能力调用从准备到结束的结果

ServiceCapabilityRun
  → 持久化长期能力或 Workflow 状态
```

`ServiceRoutingDecision` 当前保存选择的 capability/run、arguments、reason、模型与 Tool Call
信息，适合作为不可变路由审计，但它不应承担：

- Handler 是否已经开始；
- 外部操作是否可能发生；
- 异常发生在哪个阶段；
- 是否允许重试；
- Workflow 最终是否成功提交。

Attempt 也不能替代 Bug 一的 `ServiceRequestReceipt`。Receipt 的粒度是整个垂直服务入口；
Attempt 的粒度是 ServiceAgent 内部选中的一次 Capability Tool Call，同一个合法服务请求中
可能先出现一个 `REJECTED` Attempt，再出现一个修正后 `SUCCEEDED` Attempt。

### 9.5 增加明确的执行阶段

错误分类主要由“发生阶段”决定，不能只看 Python 异常类名。建议定义：

```python
class ServiceExecutionPhase(StrEnum):
    TOOL_INPUT = "tool_input"
    REQUEST_CLAIM = "request_claim"
    SERVICE_AGENT_PROTOCOL = "service_agent_protocol"
    INPUT_VALIDATION = "input_validation"
    TARGET_RESOLUTION = "target_resolution"
    AUTHORIZATION = "authorization"
    CONFIRMATION = "confirmation"
    LEASE_ACQUISITION = "lease_acquisition"
    RUN_RESOLUTION = "run_resolution"
    HANDLER_EXECUTION = "handler_execution"
    WORKFLOW_COMMIT = "workflow_commit"
    RESULT_VALIDATION = "result_validation"
    SERVICE_STATE_COMMIT = "service_state_commit"
    ADAPTER_OUTPUT = "adapter_output"
    COMPLETED = "completed"
```

同样是 `ValidationError`：

- 在 `INPUT_VALIDATION` 发生，属于模型协议错误；
- 在 `HANDLER_EXECUTION` 发生，可能属于代码缺陷；
- 在外部写入后发生，可能属于结果不确定；
- 不能因为异常类型相同，就全部交给模型重试。

`ServiceErrorEnvelope.phase` 和 `ServiceCapabilityAttempt.phase` 统一使用这一份枚举，不再
另外定义容易分叉的 `ServiceErrorPhase`。Attempt 只会使用其中与 Capability 相关的子集，
外层 Tool 和 ServiceAgent 协议错误可以没有 Attempt，但仍能使用同一个 phase 语言。

实现时由仍掌握准确执行位置的代码显式推进 `phase`：Runtime 负责输入、目标、权限、确认、
租约和 Run；Executor 在调用 Workflow 写操作前报告 `WORKFLOW_COMMIT`；输出 Model 校验代码
报告 `RESULT_VALIDATION`；Repository 提交代码报告 `SERVICE_STATE_COMMIT`。执行上下文必须
提供受控的 phase reporter/CAS 更新入口，否则 Runtime 无法知道 Handler 内部是提交前还是
提交后发生异常。未知异常使用当前 phase 归类，不能在最外层根据错误字符串猜测。

### 9.6 增加本次副作用进度

`SideEffectLevel` 表达一项 Capability 最多可能产生多大影响；还需要一个字段表达这一次
Attempt 实际进行到了哪里：

```python
class ServiceSideEffectState(StrEnum):
    NOT_STARTED = "not_started"
    STARTED = "started"
    COMMITTED = "committed"
    UNKNOWN = "unknown"
```

语义：

- 输入、目标和权限校验失败：`NOT_STARTED`；
- 已进入 Handler，但还没有确定性提交证据：`STARTED`；
- Workflow Task/effect ledger 能证明结果已经落地：`COMMITTED`；
- 外部调用或本地提交结果无法确定：`UNKNOWN`。

`retryable=true` 只表示 ServiceAgent 可以在 Handler 执行前修正参数，不表示可以自动重新
执行一个 WRITE/IRREVERSIBLE Handler。任何 `STARTED` 或 `UNKNOWN` 都不能由模型自动重放。

### 9.7 建立执行前校验屏障

固定调用顺序：

```text
1. ServiceAgent 产生 Capability Tool Call
2. 绑定真实 Capability，并创建 status=PREPARING 的 Attempt
3. _CapabilityToolEnvelope 校验公共外壳
4. input_model.normalize_input() 完成完整强类型校验
5. 校验 Action、Interaction kind/path/revision
6. target_policy 确定真实 Invocation、Run 和 PENDING Interaction
7. 校验 exposure、availability、owner、scope 和终态限制
8. 校验或创建 Capability Confirmation
9. 取得串行租约
10. 解析或创建 Run
11. Attempt → RUNNING，execution_started=true
12. 执行 Executor/Handler
```

第 3～8 步任一失败：

```text
Attempt.status = 根据 Decision 归约为 REJECTED / DEFERRED / SUCCEEDED
Attempt.execution_started = false
Attempt.side_effect_state = NOT_STARTED
```

不得：

- 创建 Workflow Task；
- 回答 Workflow Interaction；
- 修改已有 Primary Run；
- 修改 ServiceInvocation；
- 把错误 arguments 写入长期 Run.input_data；
- 取得 Handler 执行权；
- 进入通用执行失败归约。

租约冲突也不属于模型协议错误。运行时可以有界等待或返回“实例正在执行”，但不能让模型
反复更换参数规避同一把锁。

### 9.8 长期 Workflow Primary Run 不再充当本次 Attempt 的 RUNNING 标记

对于已经绑定 `workflow_task_id` 的：

```text
executor_kind=WORKFLOW
is_primary=true
```

收到新的 respond/advance/status 调用时，不应先把长期 Run 从稳定 `WAITING` 改成
`RUNNING`。本次正在执行由以下两个事实表达：

```text
ServiceCapabilityAttempt.status=RUNNING
ServiceInvocation.execution_token/lease 已取得
```

长期 Run 在 Handler 执行期间保留最近一次确认的稳定 Workflow 投影。Handler 结束后，再
根据真实 Task 一次性更新 Run。这样协议错误和进程中断不需要猜测如何“恢复”长期 Run。

普通一次性 Handler 不受这条特殊规则影响。它的 `ServiceCapabilityRun` 本身就是一次执行，
仍可使用 `PENDING → RUNNING → COMPLETED/FAILED`。

新启动的 Workflow 尚未产生 `workflow_task_id` 时，可以先创建 `PENDING` Primary Run 供
Handler 使用；执行状态仍由 Attempt 表达。只有 Task 创建成功后，它才转成长期 Workflow
Run。若确认没有任何 Task 创建且启动失败，该未绑定 Run 可以按一次失败启动记录归约，不能
套用“已有长期 Task 必须保留”的规则。

### 9.9 Primary Run 只投影真实 `TaskInstance`

为 Workflow Primary 建立唯一状态映射：

| `TaskStatus` | `CapabilityRunStatus` |
|---|---|
| `READY` | `WAITING` |
| `RUNNING` | `RUNNING` |
| `EVALUATING` | `WAITING` |
| `WAITING_EXTERNAL_EVALUATION` | `WAITING` |
| `WAITING_INPUT` | `WAITING` |
| `WAITING_CONFIRMATION` | `WAITING` |
| `WAITING_REVIEW` | `WAITING` |
| `WAITING_SELECTION` | `WAITING` |
| `WAITING_CHILD` | `WAITING` |
| `SUSPENDED` | `WAITING` |
| `BLOCKED` | `WAITING` |
| `COMPLETED` | `COMPLETED` |
| `CANCELLED` | `CANCELLED` |
| `FAILED` | `FAILED` |

已有 `plan_service._run_status()` 可以作为基础，但要形成通用 Workflow Primary 归约契约。
最重要的围栏是：

```text
TaskInstance.status != FAILED
  → 不能因为 Handler 抛异常把已绑定的 Primary Run 标成 FAILED
```

Primary Run 的 `error` 只能保存真实 Task 终态错误，不能保存某次参数错误或 Repository
临时异常；后者属于 Attempt。`completed_at` 也只能在真实终态时填写。

### 9.10 给 Workflow Primary 绑定只读状态探针

服务编排层不能靠异常字符串推断领域 Workflow 当前状态。建议为 Workflow Capability 绑定
通用只读协议：

```python
class WorkflowCapabilityStateProbe(Protocol):
    async def load(
        self,
        *,
        owner_id: str,
        workflow_task_id: str,
    ) -> WorkflowCapabilityState:
        ...
```

返回值建议包含：

```python
class WorkflowCapabilityState(BaseModel):
    workflow_task_id: str
    task_status: str
    capability_run_status: CapabilityRunStatus
    subject_id: str | None
    output_data: dict[str, Any] | None
    error: str | None
    pending_interaction_ids: tuple[str, ...]
```

保险方案注册通过 `InsuranceService.tasks.get_task()` 读取真实 `TaskInstance` 并生成这个只读
投影。Catalog 在装配期强制：

```text
executor_kind=WORKFLOW 且 is_primary=true
  → 必须绑定 WorkflowCapabilityStateProbe
```

没有 Probe 时，异常后无法判断 Task 仍在等待、已经完成还是确实失败，应在装配期拒绝，
不能等线上第一次异常后再猜。

Probe 只能读取和规范化状态，不能推进 Task、回答 Interaction 或触发外部操作。

### 9.11 正常成功路径

Handler 正常返回后仍应通过 Probe 读取真实 Task，防止 Handler 返回值与持久化状态不一致：

```text
Handler 返回 ServiceCapabilityExecutionResult
  ↓
Probe 读取真实 TaskInstance
  ↓
核对 workflow_task_id、owner、subject 和 Task 状态
  ↓
根据 Task 更新 Primary Run 稳定投影
  ↓
按服务定义更新 ServiceInvocation
  ↓
Attempt → SUCCEEDED
```

长期 Run 只在成功确认后更新：

- `status` 来自真实 Task；
- `workflow_task_id` 来自真实 Task；
- `subject_id` 必须与 Invocation 和 Task 一致；
- `output_data` 来自稳定 Task 投影；
- `error` 只在 Task 真实失败时保存；
- `input_data` 只保存已经被 Handler 接受的规范化命令；
- `completed_at` 只在 Run 真实终态时填写。

当前旧代码在进入 Handler 前用 `call.arguments` 覆盖长期 `run.input_data`，必须调整。非法或
未被消费的参数只在 Attempt 保存指纹，不能覆盖“最近一次成功命令”。

### 9.12 Handler 异常后的统一对账

对于已经关联 Workflow Task 的 Primary Run，`except Exception` 后执行：

```text
记录当前 phase、execution_started 和 side_effect_state
  ↓
使用 Probe 重新读取真实 Task
  ↓
按真实 Task 归约 Primary Run
  ↓
记录 Attempt 为 FAILED 或 INDETERMINATE
  ↓
决定本次错误如何返回；不自动重放 Handler
```

具体情况：

#### 9.12.1 Task 仍在原等待状态

例如仍为 `WAITING_REVIEW`，说明错误回答没有被 Workflow 消费：

```text
Attempt = FAILED
Primary Run = WAITING
ServiceInvocation = ACTIVE（或保留调用前的合法活动状态）
Workflow Interaction = PENDING
```

不能自动重跑 Handler；用户或 ServiceAgent 在新的合法协议阶段提交修正参数后，仍可继续同一
task/run。

#### 9.12.2 Task 已推进到新的合法状态

例如 Review 已成功消费，Task 已进入 `WAITING_INPUT`，但服务层保存响应失败：

```text
Primary Run = 根据 WAITING_INPUT 归约为 WAITING
Primary Run.output_data = 新的稳定 Task 投影
ServiceInvocation 保持可查询、可继续
Attempt.status = FAILED
Attempt.phase = SERVICE_STATE_COMMIT
Attempt.side_effect_state = COMMITTED
Attempt.retryable = false
ServiceResponse.kind = INCOMPLETE
```

这里不能再保留“`INDETERMINATE` 或 `COMMITTED_AFTER_ERROR` 二选一”的实现分叉。Probe 已经
证明 Workflow 推进时，业务影响是确定的 `COMMITTED`；失败的是服务层结果提交，所以 Attempt
使用 `FAILED + COMMITTED`，对外使用 `INCOMPLETE`。只有 Probe 也无法判断真实状态时，才使用
`INDETERMINATE + UNKNOWN`。旧 Review 不得再次提交。

#### 9.12.3 Task 已 `COMPLETED`

Primary Run 必须归约为 `COMPLETED`。Attempt 记录服务层后处理错误；ServiceInvocation 是否
完成继续服从服务定义。保险方案当前选择完成后保留 Invocation 供查询，不能因为 Attempt
错误擅自关闭。

#### 9.12.4 Task 真实 `FAILED`

只有这里允许：

```text
Primary Run.status = FAILED
Primary Run.error = TaskInstance.error
ServiceInvocation.status = FAILED
ServiceInvocation.last_error = TaskInstance.error
Attempt.status = FAILED
```

不能把捕获到的普通异常字符串当成 `TaskInstance.error` 的替代品。

#### 9.12.5 无法读取 Task

Repository 暂时不可用、Task 不存在或状态无法确认时：

```text
Attempt = INDETERMINATE
retryable = false
side_effect_state = UNKNOWN
Primary Run 保持最后一次已知稳定状态
ServiceInvocation 不标 FAILED
```

下一次写操作必须先对账，不能直接重放。

### 9.13 `INDETERMINATE` Attempt 的执行闸门

如果某个 Run 最新 Attempt 为 `INDETERMINATE`，后续 ServiceAgent 不得直接执行：

```text
start
respond
advance
cancel
其它 WRITE/IRREVERSIBLE Capability
```

必须先执行只读对账：

```text
读取 Workflow Task
读取 pending interactions
读取 Workflow effect ledger
读取 Primary Run 最近稳定投影
```

对账结果：

- 能证明 Workflow 未变化：关闭不确定 Attempt，保留原 Run，允许新的用户轮次继续；
- 能证明 Workflow 已推进：同步 Run，关闭 Attempt，不重放旧命令；
- 仍无法判断：保持 `INDETERMINATE`，只允许 status/interactions 和人工运维处理，不执行写
  操作。

这个闸门应位于通用 target/availability 边界，不能只写在保险 Prompt 中。

### 9.14 错误分类矩阵

| 错误 | phase | execution_started | Attempt | 自动处理 |
|---|---|---:|---|---|
| Pydantic 输入错误 | `INPUT_VALIDATION` | false | `REJECTED` | ServiceAgent 可有界修正 |
| Action/字段组合错误 | `INPUT_VALIDATION` | false | `REJECTED` | 可有界修正 |
| Interaction 目标错误 | `TARGET_RESOLUTION` | false | `REJECTED` | 按候选修正或询问用户 |
| 权限错误 | `AUTHORIZATION` | false | `REJECTED` | 不可自动重试 |
| Confirmation 未满足 | `CONFIRMATION` | false | `DEFERRED` | 创建持久化 Continuation 后等待用户 |
| 租约冲突 | `LEASE_ACQUISITION` | false | `REJECTED` | 运行时有界等待，不交给模型乱试 |
| Handler 代码异常 | `HANDLER_EXECUTION` | true | `FAILED` | Probe 对账，不自动重试 |
| Workflow 真实失败 | `WORKFLOW_COMMIT` | true | `FAILED` | 长期 Run 按 Task 失败 |
| 服务状态保存失败且 Probe 证明 Workflow 已推进 | `SERVICE_STATE_COMMIT` | true | `FAILED + COMMITTED` | 返回 INCOMPLETE，不重放 |
| 服务状态保存失败且 Probe 无法确认结果 | `SERVICE_STATE_COMMIT` | true | `INDETERMINATE + UNKNOWN` | 禁止自动重试 |
| 外部结果未知 | 执行后阶段 | true | `INDETERMINATE` | 禁止自动重试 |

### 9.15 重构 `_invoke_capability()` 的异常出口

删除当前“只要 run 已存在就标 FAILED，Primary 再把 Invocation 标 FAILED”的通用分支，改成
按阶段和执行器语义分流：

```python
decision = await target_policy(context)
if decision.kind is not TargetDecisionKind.RESOLVED:
    await reject_attempt_from_target_decision(decision)
    # 不改长期 Run/Invocation；按第 11 节确定性修正、等待或结束
    return decision

try:
    result = await execute_capability_after_target_resolution(decision.target)
except ServiceCapabilityProtocolError as exc:
    await reject_attempt(exc)
    # 不改 Run，不改 Invocation
    raise

except TargetPolicyInternalError as exc:
    await reject_attempt(exc, retryable=False)
    # 不改 Run，不改 Invocation
    raise

except Exception as exc:
    if is_long_lived_primary_workflow(binding, run):
        state = await probe_workflow_state(run)
        await reconcile_primary_run_from_workflow(
            invocation=invocation,
            run=run,
            state=state,
            attempt=attempt,
            error=exc,
        )
    else:
        await fail_one_shot_run(
            invocation=invocation,
            run=run,
            attempt=attempt,
            error=exc,
        )
    raise
```

伪代码只表达分层语义，实施时必须保留当前租约释放、CAS revision 和并发冲突保护。不能用
一次保存冲突覆盖原始异常；也不能基于调用前的旧快照回写并覆盖另一 worker 的新状态。

### 9.16 ServiceAgent 可见的结构化错误

执行前协议错误：

```json
{
  "error_kind": "capability_argument_validation",
  "phase": "input_validation",
  "execution_started": false,
  "retryable": true,
  "field_errors": [
    {
      "path": "command.response.candidate_revision",
      "message": "Field required"
    }
  ]
}
```

目标错误：

```json
{
  "kind": "ask_user_to_select",
  "reason_code": "multiple_matching_runs",
  "phase": "target_resolution",
  "execution_started": false,
  "retryable": false,
  "candidate_count": 2,
  "candidate_ids": ["invocation-a", "invocation-b"]
}
```

第 11 节已经确认，预期目标结果使用 `TargetPolicyDecision`，不再抛
`ServiceCapabilityTargetPolicyError`；只有 `REPAIR_WITH_CANDIDATE` 的 `retryable` 语义为真。

执行后错误：

```json
{
  "error_kind": "capability_execution_error",
  "phase": "handler_execution",
  "execution_started": true,
  "retryable": false,
  "attempt_status": "failed",
  "workflow_status": "waiting_review"
}
```

对 Handler 执行后错误，仍只把用户可以理解或模型可以修正的字段返回 ServiceAgent，不能把
内部推理或数据库异常原文放入 ToolMessage。Capability 的 `INPUT_VALIDATION` 是明确例外：
必须把被拒绝的完整 arguments 和 Pydantic 原始错误返回 ServiceAgent，完整 Python 栈进入
诊断日志，以帮助下一轮准确修正。

### 9.17 与 `CapabilityCompletionPolicy` 的配合

第 10 节已经确认直接删除 `stop_agent_after_execution`。保险方案 Primary Capability 使用
`CapabilityCompletionPolicy.RETURN_IMMEDIATELY`，修复后规则：

- 输入协议错误：Handler 未执行，ServiceAgent 可以在有限轮次内修正；
- TargetPolicy 错误：根据结构化结论修正或请求用户选择；
- Handler 成功：立即结束 ServiceAgent 本轮；
- Handler 已经开始后抛错：立即结束，不允许 ServiceAgent 自动再次调用该 Capability；
- Attempt 为 `INDETERMINATE`：立即结束并进入对账，不允许模型重试。

这样可以阻止“第一次 respond 可能已经成功，服务层保存异常后 ServiceAgent 又 respond
一次”。

### 9.18 Repository 和数据库设计

通用 Repository 增加：

```text
create_attempt()
get_attempt()
save_attempt()
list_attempts()
get_latest_unresolved_attempt()
commit_attempt_success()
commit_attempt_failure()
```

SQL 新增基础表：

```text
business_service_capability_attempts
```

建议索引：

```text
(owner_id, service_id, scope_id, created_at)
(invocation_id, created_at)
(capability_run_id, created_at)
(request_id, tool_call_id, capability_id)
(status, updated_at)
```

同一个 Tool Call 的 Attempt 使用规范化哈希唯一键，避免 worker 重投创建两份 Attempt；不要
直接把不受长度限制的 Provider `tool_call_id` 拼进数据库唯一字段。

`InMemoryServiceRepository` 和 SQL Repository 必须使用相同状态、唯一键和 CAS 语义。
服务层能够原子提交的：

```text
Attempt 结束
Primary Run 更新
ServiceInvocation 更新
```

应放在同一 Repository 事务或同一明确 commit API 中。Workflow Task 与服务表不一定处于
同一事务，所以服务提交失败后仍必须使用 Probe 从 Task 恢复投影，不能假设跨 Repository
原子性。

### 9.19 代码和数据库断代要求

按照已经确认的断代方案：

- 直接修改 `0001_business_schema.py` 增加 Attempt 表和索引；
- 不新增增量 migration；直接修改基线 DDL，并使用清理后的新数据库；
- 不回填旧 Attempt；
- 不给旧 `ServiceCapabilityRun` 推导虚构 Attempt；
- 不自动恢复或修复旧代码已经标成 `FAILED` 的 Invocation/Run；
- 不增加读取旧状态时的兼容分支；
- 不保证旧运行恢复；
- 使用清理后的全新运行验证。

新 Attempt 表是新运行协议的一部分，不是数据库兼容措施。

### 9.20 预计修改位置

通用模型与公开导出：

```text
business/src/business_platform/services/models.py
business/src/business_platform/services/__init__.py
```

增加 Attempt、phase、副作用进度、Workflow Probe 返回模型和相应 Validator。

Repository 与基础 DDL：

```text
business/src/business_platform/services/repository.py
business/src/business_platform/services/persistence.py
business/src/business_platform/persistence/migrations/versions/0001_business_schema.py
```

实现 Attempt 的内存/SQL 持久化、唯一键、CAS 和提交 API。

编排和执行边界：

```text
business/src/business_platform/services/orchestration.py
business/src/business_platform/services/execution.py
business/src/business_platform/services/catalog.py
```

实现执行前屏障、phase 跟踪、Attempt 状态、异常分流、Workflow Probe 装配校验、状态对账、
不确定闸门和一次性 Handler 原有失败语义。

保险方案绑定：

```text
business/src/business_platform/verticals/insurance/plan_service.py
```

绑定只读 Probe，从真实 `TaskInstance` 生成服务层稳定投影；不在保险 Handler 中吞异常或自行
把一次异常解释成长期失败。

本 Bug 不修改：

```text
backend/packages/harness/deerflow/
```

### 9.21 与其它 Bug 的边界

```text
ServiceRequestReceipt（Bug 一）
  → 防止同一 Lead Run 重复进入服务

强类型 Capability（Bug 二）
  → 阻止错误业务参数进入 Handler

ServiceCapabilityAttempt（Bug 三）
  → 记录单次调用，并保护长期 Run

TaskInstance
  → 真实业务状态来源
```

Bug 二会大幅减少协议错误落入 Handler，但不能替代本节的运行时保护；即使以后出现代码缺陷、
Repository 错误或外部超时，也必须正确对账。Bug 四会处理“无 Tool 普通文本伪装成功”，
不能用它替代 Attempt。Bug 六会处理外层 ValidationError 的错误归类和空错误展示，也不能
决定长期状态。

### 9.22 验收标准

#### 9.22.1 模型协议错误

构造缺少正确 Review 外壳的参数，预期：

- Attempt 为 `REJECTED`；
- `phase=INPUT_VALIDATION`；
- `execution_started=false`；
- Primary Run 仍为 `WAITING`；
- ServiceInvocation 仍为活动状态；
- Workflow Task 仍为 `WAITING_REVIEW`；
- Interaction 仍为 `PENDING`；
- 合法回答继续使用同一 task ID、run ID 和 interaction ID。

#### 9.22.2 目标错误

使用过期或不属于当前 Run 的 Interaction ID：

- Attempt 为 `REJECTED`；
- 不取得 Handler 执行权；
- 不改变长期状态；
- 不跨轮搜索旧 ID；
- 多候选时形成 Selection，不让模型猜。

#### 9.22.3 Handler 在调用 Workflow 前异常

- Attempt 为 `FAILED`；
- Probe 读取到原 Task 后，Primary Run 保持 `WAITING`；
- Invocation 不变成 `FAILED`；
- 不自动重试 Handler。

#### 9.22.4 Workflow 已推进、服务层保存失败

让 Task 从 Review 进入 Input 后模拟服务状态保存失败：

- Probe 读取到 `WAITING_INPUT`；
- Primary Run 同步为 `WAITING` 并保存新的稳定投影；
- 不重复提交旧 Review；
- Probe 证明 Workflow 已推进时，Attempt 固定为 `FAILED`、phase 为
  `SERVICE_STATE_COMMIT`、side effect 为 `COMMITTED`，Response 为 `INCOMPLETE`；
- Probe 无法确认真实状态时，Attempt 才为 `INDETERMINATE + UNKNOWN`；
- 下一次先对账，不直接重放。

#### 9.22.5 真实 Workflow 失败

- Task 真实进入 `TaskStatus.FAILED`；
- Primary Run 才进入 `FAILED`；
- Invocation 按 Primary 失败规则进入 `FAILED`；
- Run/Invocation 错误来自 `TaskInstance.error`；
- Attempt 记录真实业务失败。

#### 9.22.6 一次性 Handler

- 普通一次性 Handler 抛出执行异常时，其 Run 仍可进入 `FAILED`；
- 不能为了保护长期 Workflow 而吞掉一次性能力失败；
- Handler 已开始后不做不安全自动重试。

#### 9.22.7 不确定副作用

- Attempt 为 `INDETERMINATE`；
- `side_effect_state=UNKNOWN`；
- 长期 Run 不被盲目标成 `FAILED`；
- 自动写重试被阻止；
- 只读对账可以恢复真实投影。

#### 9.22.8 隔离、持久化和断代

- Attempt 按 owner、scope、service、invocation、run 隔离；
- 不同客户和并行服务实例不会混合 Attempt；
- 同一 Tool Call 重投不会产生两份 Attempt；
- 内存与 SQL Repository 行为一致；
- 日志和 Attempt 不保存完整敏感输入；
- 新基础 DDL 含 Attempt 表，不含兼容迁移或旧数据回填；
- 使用全新数据完成验证。

### 9.23 一句话状态规则

```text
AI 参数写错
  → Attempt REJECTED
  → Primary Run 不变

目标选错
  → Attempt REJECTED
  → Primary Run 不变

Handler 抛异常
  → Probe 读取真实 Workflow Task
  → Primary Run 按 Task 状态归约

Workflow Task FAILED
  → Primary Run FAILED

Workflow 结果不确定
  → Attempt INDETERMINATE
  → 禁止自动重试
  → 先做只读对账
```

最重要的设计变化是：`ServiceCapabilityAttempt` 记录“这一次做得怎么样”；
`ServiceCapabilityRun` 记录“这项长期业务现在怎么样”。二者不能再混为同一个生命周期。

## 10. Bug 四：ServiceAgent 可以把普通推理文本当成成功结果

### 10.1 实际表现

预算轮第二次调用中，ServiceAgent 没有调用任何 Capability Tool，而是返回了一段内部分析：

```text
我应该如何操作？
让我考虑……
我判断应该用 respond……
```

`ServiceAgent.run()` 当前逻辑是：只要模型没有 Tool Call 但返回非空文本，就创建或修改一个
`ServiceResponse`，并按成功结果返回给 Lead Agent。

这与模块注释中“模型 Tool Call 是结构化选择、普通文本不能伪装成能力执行”的目标不一致。
它还会把内部路由分析泄露给 Lead Agent，Lead 随后又根据这段不稳定文本继续重试。

### 10.2 这个 Bug 中“成功”的准确含义

这里的“成功”首先是服务调用协议层面的成功，不一定意味着底层 Workflow 已经
`COMPLETED`。当前错误路径没有抛异常，而是正常返回一个 `ServiceResponse`，因此：

```text
VerticalServiceRuntime.handle()
  → 正常 return
  → Adapter 得到普通服务结果
  → Lead Agent 认为服务已经处理本轮请求
```

真实 Task 可能仍停在 `WAITING_INPUT` 或 `WAITING_REVIEW`。也就是说，它属于“控制层假成功”：
对话层看到一次成功返回，业务层却没有发生这次回答声称或暗示的操作。

### 10.3 当前代码为什么会接受普通文字

当前调用链有四个相互放大的缺口。

#### 10.3.1 模型可以自由选择不调用 Tool

`ServiceAgent` 使用：

```python
tool_choice="auto"
```

因此 Provider 可以返回：

```text
一个 Tool Call
或
一段普通 AIMessage.content
```

`auto` 本身不是唯一根因；根因是运行时把后一种内容也定义成合法结束协议。

#### 10.3.2 无真实结果时，文字会凭空创建 `ServiceResponse`

当前分支近似为：

```python
if not tool_calls:
    text = _message_text(ai_message)
    if latest_response is None:
        latest_response = ServiceResponse(
            service_id=definition.service_id,
            message=text,
        )
    return ServiceAgentResult(response=latest_response, ...)
```

此时没有 Capability ID、Tool Call ID、Run、Task 或 Handler 结果。模型只说“我认为应该
respond”，框架却给它套上了正式服务结果外壳。

#### 10.3.3 有真实结果时，文字会覆盖最后一个真实结果

如果前面已经执行过一次 Capability，当前代码会：

```python
latest_response = latest_response.model_copy(
    update={"message": text},
)
```

这会把 Handler 确定性产生的正式提示、Interaction 问题或执行结果，替换成 ServiceAgent 的
自由文本。更严重的是，多步骤请求可能只完成第一步，就因为一句“下一步应该 update”提前
结束。

#### 10.3.4 Runtime 会给文字结果补上真实实例信息

`VerticalServiceRuntime.handle()` 收到没有 `invocation_id` 的 Response 后，如果入口已经
选中一个真实实例，会补入该实例的 ID 和状态。最终结果可能同时包含：

```text
真实 service_id
真实 invocation_id
真实 invocation_status
模型普通推理文本
```

它看起来比纯文字更像真实执行回执，但这些 ID 只能证明实例存在，不能证明本轮调用过任何
Capability。

### 10.4 两种错误场景必须分开处理

#### 10.4.1 尚未执行任何 Tool

例如保险预算轮应该调用 `respond`，模型只返回：

```text
我判断应该使用 respond，并填写 premium_budget。
```

真实情况是：

```text
Capability 执行次数 = 0
Workflow Interaction 消费次数 = 0
Workflow 状态 = 原状态
```

这种文字不能产生任何业务 Response，只能被视为 ServiceAgent 协议错误。

#### 10.4.2 已执行一部分 Tool，随后只返回文字

例如客户档案更新需要：

```text
read
  → 生成完整新文档
  → update
```

模型执行 `read` 后说“现在应该调用 update”，但没有真正调用 `update`。此时：

- `read` 是真实完成的，不能回滚或伪装成失败；
- `update` 没有发生，不能报告“更新完成”；
- 整个用户请求没有完成，不能把最后一个 read Response 当作最终成功；
- 不能让框架根据文字自动猜测并补做 update。

这一情况应返回“部分操作已经发生，但本次服务请求没有得到合法完成结论”，而不是成功。

### 10.5 可能造成的具体后果

1. 用户看到“预算已提交”，真实 Workflow 仍为 `WAITING_INPUT`；
2. 用户下一轮继续询问方案，系统再次要求相同预算；
3. 普通文字提出的问题没有形成持久化 `ServiceInteraction`，下一轮回答没有可靠目标；
4. read → update 等多 Tool 请求在 read 后提前结束；
5. Handler 生成的 Review、Confirmation、Selection 或完整业务结果被不完整文字覆盖；
6. Lead Agent 看到含真实 Invocation ID 的假结果后，再次调用服务，放大重复写风险；
7. ServiceAgent 的内部操作计划被展示给用户；
8. 审计记录显示没有 Capability Tool Call，但对话层却显示服务正常完成，无法可靠追责。

### 10.6 最终确认的协议原则

实施时必须遵守：

```text
ServiceAgent 普通文字
  ≠ 业务事实
  ≠ 执行证据
  ≠ 合法结束信号

经过校验的 Tool Call
  + 真实 Executor/Handler 结果
  + 可核对的运行标识
  = 可作为业务结果的执行响应
```

普通 `AIMessage.content` 永远不能：

- 创建一个成功 `ServiceResponse`；
- 修改真实 `ServiceResponse.message`；
- 表示 Input、Selection 或 Confirmation 已经建立；
- 表示一个多步骤请求已经完成；
- 作为无操作结束的隐式信号。

### 10.7 固定 ServiceAgent 的五个合法出口

每轮 ServiceAgent 必须选择且只能选择一个经过 Pydantic 校验的 Tool：

| 出口 | 作用 | 是否新增业务执行 |
|---|---|---:|
| Capability Tool | 执行一个真实业务能力 | 是 |
| `service_request_user_input` | 建立服务级持久化 Input | 否 |
| `service_resolve_interaction` | 回答持久化服务级交互 | 是，属于受控状态操作 |
| `service_finish` | 结束允许组合的多 Tool 调用，并返回最后一个真实结果 | 否 |
| `service_no_action` | 明确表示本次没有执行任何能力 | 否 |

除此之外不存在“返回一段普通文字就结束”的第六种出口。

### 10.8 新增 `service_finish`

`service_finish` 解决“允许 read → update 等组合时，模型如何明确告诉框架已经完成”的问题。

建议输入：

```python
class ServiceAgentFinishRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_tool_call_id: str = Field(min_length=1)
    reason: str = Field(min_length=1)
```

固定规则：

1. 本次 `ServiceAgent.run()` 中必须至少有一个真实、成功的 Capability 或受控 Interaction
   结果；
2. `source_tool_call_id` 必须等于本次调用中最后一个可信结果的 Tool Call ID；
3. 不能向历史消息、旧服务请求或其它 ServiceAgent Run 搜索结果；
4. `service_finish` 不执行领域操作，不创建新的 Capability Run；
5. `reason` 只进入路由审计，不替换业务结果；
6. 返回给 Runtime 的 Response 必须是最后一个真实结果的原始冻结副本；
7. 没有真实结果、引用过期 ID 或引用非最后结果时明确拒绝，并允许有限协议修正。

禁止给 `service_finish` 增加一个可以覆盖结果的任意 `message` 字段。最终用户文字由 Capability
的 `user_message`、确定性 Adapter 内容和 Lead Agent 整理产生，不由 ServiceAgent 重新发明。

### 10.9 新增 `service_no_action`

当前 Prompt 允许模型“用明确文本说明无需执行能力”，这会重新打开普通文本出口。应改成
结构化 Tool：

```python
class ServiceNoActionReason(StrEnum):
    ALREADY_SATISFIED = "already_satisfied"
    INFORMATIONAL_ONLY = "informational_only"
    UNSUPPORTED_BY_SERVICE = "unsupported_by_service"
    NO_APPLICABLE_CAPABILITY = "no_applicable_capability"


class ServiceAgentNoActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    reason_code: ServiceNoActionReason
    reason: str = Field(min_length=1)
```

`service_no_action` 的结果必须明确：

```text
kind = NO_ACTION
execution_performed = false
```

它不得：

- 携带 `capability_run_id` 或 `workflow_task_id`；
- 修改 Invocation、Run、Task 或 Interaction；
- 使用“已经创建、已经更新、已经提交、已经推进”等执行成功语义；
- 在需要读取业务数据才能回答时绕过读取 Capability。

即使模型错误选择 `service_no_action`，上层也能看见“没有执行”，不会把它当成业务成功。

### 10.10 无 Tool Call 时改为 fail-closed

删除当前创建或覆盖 Response 的分支，改成：

```text
AIMessage 没有 Tool Call
  ↓
不创建 ServiceResponse
  ↓
不修改 last_executed_result
  ↓
记录 protocol_error=text_without_control_tool
  ↓
在剩余 max_model_rounds 内要求模型改用合法 Tool
  ↓
仍不修正则抛出 ServiceAgentProtocolError
```

修正提示只说明允许的 Tool，不把普通文字再次解释成 Action。修正轮次计入现有
`max_model_rounds`，不能通过提高上限掩盖协议错误。

如果模型同时返回普通内容和一个合法 Tool Call：

- 只使用 Tool Call；
- 普通内容不作为控制信号；
- 普通内容不进入最终 ServiceResponse；
- 普通内容不覆盖 Handler 的确定性消息。

### 10.11 `tool_choice` 只能是第一层约束

既然所有合法出口都是 Tool，ServiceAgent 应优先使用：

```python
tool_choice="required"
parallel_tool_calls=False
```

但运行时仍必须检查“恰好一个合法 Tool Call”。不能只相信 Provider，因为不同模型对
`required` 的实现存在差异，也仍可能产生损坏或多个 Tool Call。

如果某个配置模型不支持 Tool Calling，应在服务装配或模型绑定时明确失败，不能回退到“把
普通文字当结果”的兼容路径。

### 10.12 用明确完成策略替换布尔开关

直接删除 `stop_agent_after_execution`，替换为没有旧字段兼容的必填枚举：

```python
class CapabilityCompletionPolicy(StrEnum):
    RETURN_IMMEDIATELY = "return_immediately"
    CONTINUE_UNTIL_EXPLICIT_FINISH = "continue_until_explicit_finish"
```

#### 10.12.1 `RETURN_IMMEDIATELY`

适用于：

- Workflow Primary Capability；
- create、update、delete、accept、reject 等完整写操作；
- IRREVERSIBLE 操作；
- 一次 Handler 返回就已经满足当前用户请求的能力。

真实 Capability 成功后，框架直接返回它的 Response，不再调用 ServiceAgent 模型。保险方案
Primary Capability 必须使用该策略。

#### 10.12.2 `CONTINUE_UNTIL_EXPLICIT_FINISH`

适用于：

- read 后可能继续 update；
- 多个明确允许组合的只读能力；
- 其它经过 Catalog 明确允许的安全服务内组合。

Capability 返回后，下一模型轮必须选择：

```text
另一个 Capability Tool
service_request_user_input
service_finish
```

普通文字仍不是完成方式。

Catalog 必须检查：

- 每个 Capability 都显式配置 `completion_policy`，不提供掩盖遗漏的默认值；
- `executor_kind=WORKFLOW` 且 `is_primary=true` 必须为 `RETURN_IMMEDIATELY`；
- IRREVERSIBLE 必须为 `RETURN_IMMEDIATELY`；
- WRITE 默认按当前简单系统全部配置为 `RETURN_IMMEDIATELY`；若以后确需连续写，必须另行
  定义幂等、Attempt 和调用顺序约束，不能在本次实现中隐式放开。

### 10.13 只保存“最后一个真实执行结果”

把含义含混的 `latest_response` 替换为只能由可信执行更新的内部对象，例如：

```python
class ServiceExecutionEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tool_call_id: str
    capability_id: str | None
    capability_version: str | None
    invocation_id: str | None
    capability_run_id: str | None
    workflow_task_id: str | None
    source: Literal["capability", "service_interaction"]


class ServiceExecutedResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    response: ServiceResponse
    evidence: ServiceExecutionEvidence
```

运行中使用：

```text
last_executed_result: ServiceExecutedResult | None
```

只有以下路径可以赋值：

- `invoke_capability()` 已经成功返回并经过 Runtime 校验；
- `resolve_interaction()` 已经成功持久化并返回受控结果。

`AIMessage.content`、协议修正提示和 `service_no_action` 都不能赋值。

### 10.14 用强类型 Outcome 替换旧 `ServiceAgentResult`

当前 `response/input_request/target_selection/last_response` 多个可选字段不够直接。按断代方案
替换为由 `kind` 判别的联合类型：

```text
ServiceAgentExecutedOutcome
ServiceAgentInteractionRequiredOutcome
ServiceAgentNoActionOutcome
ServiceAgentErrorOutcome
ServiceAgentIncompleteOutcome
```

#### `ServiceAgentExecutedOutcome`

必须包含真实 `ServiceExecutedResult`，不能只包含 message。

#### `ServiceAgentInteractionRequiredOutcome`

必须包含已经持久化的 `ServiceInteraction` 和判别式 Continuation，并记录来源：

```text
MODEL_CONTROL_TOOL
TARGET_POLICY
CAPABILITY_CONFIRMATION
WORKFLOW
```

`service_request_user_input` 只负责尚未选中 Capability 时由 ServiceAgent 发现的服务级信息
不足；TargetPolicy 已经选中 Capability 后返回的 `ASK_USER_FOR_INPUT` / `ASK_USER_TO_SELECT`
由 Runtime 直接建立 Interaction，不能再要求模型额外调用一次控制 Tool。

#### `ServiceAgentNoActionOutcome`

可以来自经过校验的 `service_no_action`，也可以来自 TargetPolicy 的确定性
`RETURN_NO_ACTION`，但必须记录来源并显式表示没有执行业务能力。两种来源都不能携带虚假的
执行证据。

#### `ServiceAgentErrorOutcome`

包含最终 `ServiceResponse.ERROR`。它用于没有形成成功业务结果、且真实状态已经可以确定的
终止；不能通过抛出任意字符串异常代替。

#### `ServiceAgentIncompleteOutcome`

包含最终 `ServiceResponse.INCOMPLETE`。它用于本次请求已经有真实执行或结果无法确定，不能
报告成功、也不能自动重放写操作的情况。

不保留旧 `ServiceAgentResult` 解析器，也不允许通过多个可选字段拼出模糊结果。

ServiceAgent 与 `VerticalServiceRuntime` 之间再增加一层统一的内部返回契约，避免 Capability
回调有时返回 `ServiceResponse`、有时抛 Target 异常、以后又直接返回 Interaction：

```text
CapabilityDispatchResult
  ├─ EXECUTED
  ├─ REPAIR_REQUIRED
  ├─ INTERACTION_REQUIRED
  ├─ NO_ACTION
  ├─ ERROR
  └─ INCOMPLETE
```

只有 `REPAIR_REQUIRED` 会作为结构化 ToolMessage 返回 ServiceAgent 模型并进入下一轮；其它
五种都由 Runtime 确定性归约成相应 `ServiceAgentOutcome`。这样 TargetPolicy 的非执行结论、
Capability Confirmation、Handler 错误和结果不确定都不会被误当成一个“已经执行成功”的
普通 Capability Response。

### 10.15 收紧对外 `ServiceResponse`

现有 `ServiceResponse` 只要求 `service_id`，其余执行字段全部可空，无法区分“真实执行”和
“只有一句话”。应直接替换为判别式结果，至少包含：

```text
CAPABILITY_RESULT
INTERACTION_REQUIRED
NO_ACTION
INCOMPLETE
ERROR
```

固定约束：

- `CAPABILITY_RESULT` 必须包含 `ServiceExecutionEvidence` 和真实 Run/Invocation 结果；
- `INTERACTION_REQUIRED` 必须包含已经持久化的 `ServiceInteraction`；
- `NO_ACTION` 明确 `execution_performed=false`，禁止执行证据；
- `INCOMPLETE` 表示已经发生部分真实操作，但本次请求没有合法结束；
- `ERROR` 表示没有形成成功业务结果，不能走普通成功出口。

Response kind 和“下一轮是否等待用户”是两个独立维度。所有 Response 子类都共享：

```python
continuation: ServiceContinuation | None
```

其中 `ServiceContinuation` 是 `WorkflowInteractionContinuation` 与
`ServiceInteractionContinuation` 的判别联合。因此以下组合均为合法且必须支持：

```text
CAPABILITY_RESULT + Workflow Continuation
ERROR + 原 Workflow Continuation
INCOMPLETE + 当前可确认的 Continuation
NO_ACTION + 当前真实 Continuation
```

`INTERACTION_REQUIRED` 专门表达“服务层在 Capability 执行前创建了持久化
ServiceInteraction”；Workflow 执行后进入等待仍是带执行证据的 `CAPABILITY_RESULT`，并通过
Continuation 表达下一步。

可以使用判别联合子类，也可以使用单一 Model 加严格 Validator；优先使用判别联合，避免继续
出现大量相互矛盾的可选字段组合。

### 10.16 部分执行后的协议错误

如果模型在真实 read 后只返回文字：

```text
read CapabilityRun = 保持真实 COMPLETED
update CapabilityRun = 不存在
当前无 Tool 模型轮 = ServiceAgent 协议错误
整个服务请求 = INCOMPLETE
```

不得：

- 回滚真实 read；
- 把 read 伪装成 update 成功；
- 根据文字自动执行 update；
- 用普通文字覆盖 read 的真实结果；
- 因 ServiceAgent 协议错误把长期 Workflow 标成 `FAILED`。

如果此前已经发生 WRITE，写入结果仍由真实 Repository/Task 状态决定。当前请求返回
`INCOMPLETE`，并且不能自动重放写操作。这与第 9 节的 Attempt 和结果对账规则配合：已执行
Attempt 按真实结果结束，后续无 Tool 文本不能倒推修改它。

记录错误时要同时保留两个事实：

```text
current_round_execution_started = false
request_has_prior_execution = true 或 false
```

不能因为当前无 Tool 就断言整次请求从未产生任何影响。

### 10.17 修复后的保险预算路径

```text
用户：保费预算为 3～10 万
  ↓
ServiceAgent 必须返回一个合法 Tool Call
  ├─ 普通文字
  │    → 协议修正
  │    → 仍不修正则明确失败
  │    → Workflow 保持真实 WAITING_INPUT
  └─ 保险方案 Capability：action=respond
       → 强类型预算和 Interaction 目标校验
       → Workflow 消费预算
       → Probe 读取真实 Task
       → 返回带执行证据的 CAPABILITY_RESULT
       → RETURN_IMMEDIATELY
       → Lead Agent 整理给用户
```

### 10.18 Prompt 与运行时的分工

更新每个 ServiceAgent Prompt，明确：

- 不能用普通文字结束；
- 需要补充时调用 `service_request_user_input`；
- 多步操作完成时调用 `service_finish`；
- 无需执行时调用 `service_no_action`；
- 不能在普通文本中声称已经创建、更新或提交。

但 Prompt 只是帮助模型选对 Tool。运行时必须独立强制协议；不能因为 Prompt 已写就保留普通
文本成功分支。

### 10.19 日志和审计

无 Tool 文本记录：

```text
service_id
request_id
model_name
prompt_version
round_number
protocol_error=text_without_control_tool
request_has_prior_execution
last_tool_call_id
tool_call_count
text_length
text_hash
```

不记录：

- 完整普通推理文本；
- 完整客户档案、健康信息、收入或保单；
- 完整用户原话。

尚未选出 Capability 时，不虚构 `ServiceCapabilityAttempt`。这类错误属于 ServiceAgent 或
ServiceRequest 层；已经执行过的 Capability 仍各自保存真实 Attempt。

### 10.20 代码和数据库断代要求

直接实施以下断代变更：

- 删除普通文字创建 `ServiceResponse` 的代码；
- 删除普通文字覆盖 `ServiceResponse.message` 的代码；
- 删除旧 `ServiceAgentResult`，使用判别式 Outcome；
- 删除 `stop_agent_after_execution`，使用必填 `CapabilityCompletionPolicy`；
- 新增 `service_finish` 和 `service_no_action`，不保留旧文字结束路径；
- 直接更新所有现有 Capability 注册；
- 提升服务框架协议、ServiceAgent Prompt、保险方案服务、客户档案服务和相关 Capability
  版本；
- 不解析旧 Outcome、旧 Response JSON 或旧 Capability 配置；
- 不保证旧运行恢复。

本 Bug 不需要新增专用数据库表。如果 Bug 一的 `ServiceRequestReceipt` 持久化 Response JSON，
则直接保存新判别式结构；按项目断代策略更新当前基础 Schema 或 DDL，并使用清理后的全新
数据库验证。不写数据库迁移、不回填旧 Receipt、不增加兼容读取或双写。

本 Bug 不修改 DeerFlow。

### 10.21 预计修改位置

通用协议和运行时：

```text
business/src/business_platform/services/agent.py
business/src/business_platform/services/models.py
business/src/business_platform/services/orchestration.py
business/src/business_platform/services/catalog.py
business/src/business_platform/services/__init__.py
```

职责：增加控制 Tool、完成策略、执行证据、强类型 Outcome 和判别式 Response；删除普通文本
出口；在 Catalog 装配期校验完成策略；在 Runtime 中按 Outcome 确定性返回。

当前服务注册：

```text
business/src/business_platform/verticals/insurance/plan_service.py
business/src/business_platform/verticals/insurance/customer_profile_service.py
```

职责：为每个 Capability 明确配置完成策略，更新 Prompt 和版本。保险方案 Primary 以及客户
档案 create/update/delete/accept/reject 使用 `RETURN_IMMEDIATELY`；客户档案 read 使用
`CONTINUE_UNTIL_EXPLICIT_FINISH`，以支持 read → update。

Repository/Persistence 只有在 Receipt 的 Response JSON 结构尚未实现或需要同步基础 DDL 时
才涉及；不能为了本 Bug 新建一套重复的 Agent 运行表。

### 10.22 验收标准

#### 10.22.1 未执行 Tool

- 模型第一轮只返回“我应该调用 respond”，不能产生成功 Response；
- 不修改 Invocation、Run、Task 或 Interaction；
- 有界修正仍无 Tool 时，返回稳定 `ServiceAgentProtocolError`；
- 不把模型原文交给 Lead Agent。

#### 10.22.2 补充信息

- 模型用普通文字询问预算时被拒绝；
- 只有 `service_request_user_input` 能形成服务级待答结果；
- Runtime 持久化真实 `ServiceInteraction`，下一轮可可靠定位。

#### 10.22.3 多 Tool 服务

- read 后普通文字不会结束更新请求；
- read 后 `service_finish` 返回原始 read Response；
- read 后 update 真实执行，update 按 `RETURN_IMMEDIATELY` 返回；
- 已完成 read、未执行 update 的请求明确为 `INCOMPLETE`，不报告更新成功。

#### 10.22.4 `service_finish`

- 没有先前真实结果时调用会被拒绝；
- 引用错误、历史或非最后 Tool Call ID 时被拒绝；
- 成功时不修改最后 Response 的 message/data/状态；
- 不新增 Capability Run 或业务副作用。

#### 10.22.5 `service_no_action`

- 结果明确 `execution_performed=false`；
- 不包含 Run/Task 执行证据；
- 不修改持久化业务状态；
- 需要读取数据的请求不能用它绕过 read。

#### 10.22.6 完成策略

- 保险方案 Primary 成功后不再调用下一轮 ServiceAgent 模型；
- WRITE/IRREVERSIBLE 成功后立即返回，不允许模型重复写；
- 只对明确允许的组合能力开放 `CONTINUE_UNTIL_EXPLICIT_FINISH`；
- Catalog 拒绝缺少完成策略或违反上述约束的服务定义。

#### 10.22.7 结果契约

- `CAPABILITY_RESULT` 必须有真实执行证据；
- `INTERACTION_REQUIRED` 必须有持久化 Interaction；
- `NO_ACTION`、`INCOMPLETE`、`ERROR` 不能伪装成执行成功；
- Runtime 不再给没有执行证据的文字结果补 Invocation ID；
- Lead Agent 能明确区分已执行、等待回答、无操作、未完成和错误。

#### 10.22.8 日志、断代和边界

- 日志只保存结构化摘要，不保存模型完整普通文本或敏感业务数据；
- 不修改 DeerFlow；
- 新代码不存在旧文字出口、旧布尔字段、旧 Outcome 解析或双版本 Response；
- 不新增增量 migration，不迁移/回填旧数据；直接修改基线 DDL；
- 使用全新服务运行完成确定性验证和真实七轮测试。

## 11. Bug 五：目标策略错误缺少“如何结束”的结构化结论

### 11.1 当前问题

`ServiceCapabilityTargetPolicyError` 当前主要包含：

- message；
- instruction；
- candidates；
- requires_user_selection。

`ServiceAgent` 捕获后统一向模型返回：

```json
{
  "retryable": true,
  "execution_started": false
}
```

但目标错误并不都适合自动修正：

- 有一个真实候选时，模型可以修正 Action；
- 有多个候选时，应让用户选择；
- 没有任何候选且用户要求继续旧任务时，继续尝试 status/interactions/advance 没有意义；
- 用户明确要求新建另一任务时，才可能选择 start。

第六轮没有活动 Run，ServiceAgent 仍连续尝试 `interactions`、`advance`，最终耗尽
`max_model_rounds`。提高轮数只会增加 Token 和等待时间。

### 11.2 “目标”和“如何结束”分别指什么

ServiceAgent 负责理解用户想执行的业务 Action，目标策略负责把 Action 绑定到真实对象：

```text
ServiceInvocation
ServiceCapabilityRun
Workflow Task
Workflow Interaction
start_new_invocation
```

例如用户说“接受这份客户档案”，ServiceAgent 可以生成 `action=respond` 和 Review 回答；
target policy 仍必须确认这个回答属于哪一个 Run、哪一个 Task、哪一个仍为 `PENDING` 的
Interaction。

“如何结束”不是要求错误信息写得更长，而是要求策略用程序可以直接执行的方式说明：

```text
已经找到目标，可以执行
只有一个候选，让模型有限修正 Action
存在多个候选，让用户选择
缺少事实，让用户补充
状态已经满足，无需再次执行
没有安全路径，立即失败
```

当前 `instruction` 只是自然语言建议，`requires_user_selection` 只是一个布尔值，都不能完整
表达上述控制分支。

### 11.3 当前错误协议为什么不够

当前 `ServiceCapabilityTargetPolicyError` 包含：

```text
message
instruction
candidates
requires_user_selection
```

具体缺口：

1. `requires_user_selection=false` 可能表示唯一候选、零候选、缺少信息、禁止操作或已经完成，
   语义完全不同；
2. `instruction` 要求 LLM 再理解一次自然语言，框架无法确定下一步；
3. ServiceAgent 除“至少两个 Invocation 的 Selection”外，统一返回 `retryable=true`；
4. 零候选时模型会在 `status/interactions/advance` 之间循环；
5. 不可重试的权限或终态错误也可能被交给模型；
6. 没有稳定 reason code，日志、测试和审计只能解析错误字符串；
7. 没有独立目标修正次数和停滞检测；
8. 没有记录候选所依据的 revision，用户选择或模型修正后可能使用过期状态。

### 11.4 本次真实测试的循环路径

本次前置 Bug 把原 Primary Run 错误标为 `FAILED`，活动状态加载不再返回它。ServiceAgent
随后尝试：

```text
action=interactions
  → 没有候选 Run
  → TargetPolicyError(candidates=(), requires_user_selection=false)
  → ServiceAgent 强制写成 retryable=true

action=advance
  → 仍没有候选 Run
  → 同样 retryable=true

其它 Action
  → 仍无法创造一个合法已有目标
  → max_model_rounds
```

真正缺少的结论是：

```text
当前没有任何可继续实例；不能继续猜 Action。
请询问用户是否为指定客户重新开始，或者明确返回不可重试错误。
```

### 11.5 前四个 Bug 已经覆盖了什么

#### 11.5.1 Bug 一：Interaction 定位和同 Lead Run 防重

它会提供紧邻上一轮的真实 Interaction ID、复核 `PENDING` 状态，并阻止同一 Lead Run 重复
执行业务，减少“目标丢失”和“重复回答”。但目标不存在或不唯一后，仍需要本节决定选择、
补充还是停止。

#### 11.5.2 Bug 二：强类型 Capability

它会在 target policy 前拒绝非法 Action/字段结构，把“参数格式错误”和“参数合法但目标不
存在”分开。它不能决定合法 `respond` 应落在哪个 Run，也不能处理旧 Interaction 或多实例。

#### 11.5.3 Bug 三：长期状态保护

它会防止一次参数或目标错误把长期 Primary Run 标成 `FAILED`，因此本次测试中的零候选现象
会明显减少。但零候选、多候选、终态目标、跨 scope 和已解决 Interaction 仍是正常会出现的
运行状态，不能依靠“Run 不再误死”替代结构化结论。

#### 11.5.4 Bug 四：显式 ServiceAgent 出口

它提供 `service_finish`、`service_no_action`、Input、Selection、Error 等安全出口。但 target
policy 仍需要明确选择哪个出口。否则出口虽然存在，ServiceAgent 仍会靠模型猜。

四项关系：

```text
Bug 一：帮助找对目标
Bug 二：保证 Action 和参数结构正确
Bug 三：目标错误不破坏长期任务
Bug 四：提供安全结束出口
Bug 五：决定目标错误走哪个出口
```

因此本 Bug 被前述方案部分缓解，但没有被完整解决。

### 11.6 最终架构：预期目标判断不再使用异常控制流

当前协议：

```text
目标合法 → return ServiceCapabilityTarget
目标不合法 → raise ServiceCapabilityTargetPolicyError
```

断代后改成：

```text
target_policy 永远返回强类型 TargetPolicyDecision
```

只有 Repository 失败、代码缺陷、超时、返回错误类型等非预期系统故障才抛异常。多候选、
缺少信息或 Action 与状态冲突是正常控制结果，不是 Python 异常。

### 11.7 六种固定 Target Decision

```python
class TargetDecisionKind(StrEnum):
    RESOLVED = "resolved"
    REPAIR_WITH_CANDIDATE = "repair_with_candidate"
    ASK_USER_TO_SELECT = "ask_user_to_select"
    ASK_USER_FOR_INPUT = "ask_user_for_input"
    RETURN_NO_ACTION = "return_no_action"
    FAIL_NON_RETRYABLE = "fail_non_retryable"
```

使用 `kind` 判别联合：

```text
ResolvedTargetDecision
RepairTargetDecision
TargetSelectionDecision
TargetInputDecision
TargetNoActionDecision
TargetRejectedDecision
```

所有 Model 使用 `ConfigDict(extra="forbid", frozen=True)`，不重新做一个包含大量可选字段的
宽泛对象。

### 11.8 `RESOLVED`

表示已经唯一、安全确定目标，可以继续取得租约和执行 Handler。

建议字段：

```python
class ResolvedTargetDecision(BaseModel):
    kind: Literal["resolved"]
    target: ServiceCapabilityTarget
    reason_code: TargetReasonCode
    state_fingerprint: str
    invocation_revision: int | None
    run_revision: int | None
    interaction_revision: int | None
```

`target` 继续只包含 `invocation_id`、`run_id`、`start_new_invocation`，不能改写已经通过业务
Model 校验的 arguments。

### 11.9 `REPAIR_WITH_CANDIDATE`

只用于：真实候选足够明确，但模型选择的 Action 或业务字段与当前状态冲突，而且在 Handler
执行前可以安全修正。

建议契约：

```python
class TargetRepairContract(BaseModel):
    allowed_actions: tuple[str, ...]
    forbidden_actions: tuple[str, ...]
    required_interaction_ids: tuple[str, ...]
    candidates: tuple[ServiceCapabilityTargetCandidate, ...]
    instruction: str
    fallback: TargetRepairFallback
```

适合例子：唯一 Run 正在 `WAITING_REVIEW`，用户明显正在回答 Review，模型却选择了
`interactions`。策略可以明确允许 `respond`，并提供刚展示且仍待答的 ID。

不适合自动修正：

- owner/scope/thread 不匹配；
- 候选为空；
- 多个候选且用户未选择；
- 权限拒绝；
- Action 在终态永久不允许；
- 相同修正已经重复失败。

`TargetRepairFallback` 是以 `kind` 判别的 `TargetInputFallback` 或
`TargetRejectedFallback`，必须包含最终结束所需的 prompt、required fields、稳定错误码、
公开说明和允许的下一步，不能只保存一个枚举。修正耗尽后按该对象直接形成 Input 或 Error，
不能再落入没有结论的通用 `max_model_rounds`。

### 11.10 `ASK_USER_TO_SELECT`

表示存在至少两个真实合法候选，系统不能按更新时间或焦点猜测。

建议字段：

```python
class TargetSelectionDecision(BaseModel):
    kind: Literal["ask_user_to_select"]
    reason_code: TargetReasonCode
    prompt: str
    candidates: tuple[ServiceCapabilityTargetCandidate, ...]
```

固定规则：

- 至少两个不同 Invocation；
- 候选已按 owner、scope、service、thread 和版本过滤；
- 不包含完整客户档案或 Workflow 输出；
- Runtime 立即创建持久化 `ServiceInteractionKind.SELECTION`；
- 不再调用 LLM 生成问题；
- 用户选择后重新读取状态并重新运行 target policy，不直接执行旧 Decision。

### 11.11 `ASK_USER_FOR_INPUT`

表示不是候选太多，而是缺少系统不能推断的事实。

建议字段：

```python
class TargetInputDecision(BaseModel):
    kind: Literal["ask_user_for_input"]
    reason_code: TargetReasonCode
    prompt: str
    required_fields: tuple[str, ...]
    invocation_id: str | None
```

适合：没有活动 Run 但用户说“继续”、缺少 customer ID、不清楚继续旧实例还是为另一客户
新建、用户描述无法对应任何可访问实例。

Runtime 直接创建持久化 `ServiceInteractionKind.INPUT`，不再要求模型自行决定是否调用
`service_request_user_input`。

### 11.12 `RETURN_NO_ACTION`

表示当前状态已经满足请求或不需要再次执行业务能力。

建议字段：

```python
class TargetNoActionDecision(BaseModel):
    kind: Literal["return_no_action"]
    reason_code: TargetReasonCode
    message: str
    current_invocation_id: str | None
    current_run_id: str | None
    current_status: str | None
```

适合：Interaction 已解决、重复 suspend 已暂停 Run、重复 cancel 已取消 Run，或用户只是查询
已知终态。它转换为 Bug 四的 `ServiceAgentNoActionOutcome`，明确
`execution_performed=false`，可以展示真实当前状态，但不能声称本轮重新执行过操作。

同一 Lead Run 的真正重复请求仍优先由 Receipt 重放第一次结果；`RETURN_NO_ACTION` 不替代
Bug 一的入口幂等。

### 11.13 `FAIL_NON_RETRYABLE`

表示不存在安全、合法的自动修正或用户选择路径。

建议字段：

```python
class TargetRejectedDecision(BaseModel):
    kind: Literal["fail_non_retryable"]
    reason_code: TargetReasonCode
    public_message: str
    operator_summary: str
    allowed_next_actions: tuple[str, ...]
```

适合：跨 owner/scope/thread、权限禁止、不允许在终态执行 Action、指定目标不存在且不允许
新建、安全冲突、相同修正停滞。

Runtime 必须：

```text
不再调用模型
不执行 Handler
不创建新 Invocation/Run
不自动改成 start
不选择最近实例
```

### 11.14 稳定 `TargetReasonCode`

不能解析 message 字符串控制程序。建议至少包含：

```text
TARGET_FIELD_MISMATCH
ACTION_CONFLICT
INTERACTION_NOT_PENDING
INTERACTION_ALREADY_RESOLVED
NO_EXISTING_RUN
MULTIPLE_MATCHING_RUNS
MISSING_SUBJECT
RUN_ALREADY_TERMINAL
ACTION_NOT_ALLOWED_IN_STATE
OWNER_SCOPE_MISMATCH
STALE_TARGET_STATE
TARGET_REPAIR_STALLED
```

`reason_code` 用于 ServiceAgent 分支、日志聚合、Attempt、审计、用户消息模板和确定性验证；
自然语言 reason 只负责解释。

### 11.15 Runtime 的确定性处理

```python
match decision.kind:
    case RESOLVED:
        execute_capability(decision.target)
    case REPAIR_WITH_CANDIDATE:
        send_structured_tool_result_to_model()
        continue_model_loop()
    case ASK_USER_TO_SELECT:
        create_persistent_selection()
        return_interaction_required()
    case ASK_USER_FOR_INPUT:
        create_persistent_input()
        return_interaction_required()
    case RETURN_NO_ACTION:
        return_no_action_outcome()
    case FAIL_NON_RETRYABLE:
        return_structured_error()
```

只有 `REPAIR_WITH_CANDIDATE` 可以回到模型。其它四种非执行结论和 `RESOLVED` 都确定性离开
目标判断阶段，不能统一设置 `retryable=true`。

### 11.16 独立目标修正预算和停滞检测

在 `ServiceAgentDefinition` 增加显式 `max_protocol_repair_rounds`、
`max_input_repair_rounds` 和 `max_target_repair_rounds`，当前保险方案的目标修正上限设为 2。

预算关系固定为：

```text
max_model_rounds
  → 整个 ServiceAgent 请求的模型调用总上限

max_tool_calls
  → 所有合法、损坏和被拒绝 Tool Call 的总上限

max_protocol_repair_rounds
  → 无 Tool、多 Tool、未知 Tool、损坏 Tool 等协议修正

max_input_repair_rounds
  → Capability 强类型参数修正

max_target_repair_rounds
  → 只有 REPAIR_WITH_CANDIDATE 消耗
```

每次模型调用都消耗 `max_model_rounds`，并按错误类别同时消耗相应分类预算；分类预算不能突破
总预算，也不能在同一 `ServiceRequest` 中重置。修正耗尽时，本次请求没有真实执行则返回
`ERROR`；已经存在真实执行则返回 `INCOMPLETE`。连续相同错误指纹应提前停止。

修正指纹至少包含：

```text
capability_id
action
reason_code
candidate IDs
required Interaction IDs
normalized arguments hash
```

连续得到相同修正指纹，说明没有进展，可以提前形成 `TARGET_REPAIR_STALLED`，按 Decision 中
的强类型 `fallback` 结束。Selection/Input 不消耗目标修正次数，正常多 Tool 组合也不消耗。

### 11.17 唯一目标不应让模型填写 ID

`model_selects_target=false` 时：

- 唯一真实 Invocation/Run 由策略直接返回 `RESOLVED`；
- 不要求模型重新提交 `invocation_id` 或 `run_id`；
- `REPAIR_WITH_CANDIDATE` 只修正业务 Action 或 Interaction 参数；
- 可信内部调用显式提供的目标不匹配时使用 `FAIL_NON_RETRYABLE`；
- owner/scope 不匹配永远不公开候选。

### 11.18 保险方案 Action 的建议映射

| 当前情况 | Target Decision |
|---|---|
| `start` 且没有未结束 Run | `RESOLVED(start_new_invocation=true)` |
| 明确为另一客户新建，已有其它客户 Run | `RESOLVED(start_new_invocation=true)` |
| `start` 但明显正在回答唯一 Pending Interaction | `REPAIR_WITH_CANDIDATE`，要求 `respond` |
| `respond` 的受控 ID 唯一且仍 PENDING | `RESOLVED` |
| `respond` 使用旧 ID，但当前只有一个真实待答 ID | `REPAIR_WITH_CANDIDATE` |
| 同一回答可能命中多个 Invocation | `ASK_USER_TO_SELECT` |
| 多个 Run，用户只说“继续” | `ASK_USER_TO_SELECT` |
| 没有 Run，用户只说“继续” | `ASK_USER_FOR_INPUT` |
| 缺少 customer ID，不能确定为谁新建 | `ASK_USER_FOR_INPUT` |
| Interaction 已解决且稳定结果存在 | `RETURN_NO_ACTION` |
| `advance` 时仍有 Pending Interaction | 修正为 `respond/interactions`，或要求用户输入 |
| 对已取消 Run 再执行 `cancel` | `RETURN_NO_ACTION` |
| 对终态 Run 执行非法 `respond/advance` | `FAIL_NON_RETRYABLE` |
| 跨 owner/scope/thread | `FAIL_NON_RETRYABLE` |
| 相同修正连续失败 | Decision 预设的 Input fallback 或 `FAIL_NON_RETRYABLE` |

### 11.19 并发与候选过期

`RESOLVED` 保存 invocation/run/interaction revision 和 `state_fingerprint`。取得租约后、Handler
之前再次核对：

```text
目标仍存在
revision 未冲突
Interaction 仍 PENDING
owner/scope/thread 仍匹配
```

状态变化时：

1. 不立即让模型重试；
2. Runtime 只读刷新一次；
3. 重新执行 target policy；
4. 按新 Decision 结束或执行。

不能使用过期候选执行，也不能把并发变化统一包装成模型可修正错误。

### 11.20 与 `ServiceCapabilityAttempt` 的配合

Capability Tool 已产生、但目标策略没有 `RESOLVED` 时：

```text
Attempt.phase = TARGET_RESOLUTION
Attempt.execution_started = false
Attempt.side_effect_state = NOT_STARTED
Attempt.status = REJECTED
```

| Decision | Attempt 后续 |
|---|---|
| `RESOLVED` | 继续进入 RUNNING |
| `REPAIR_WITH_CANDIDATE` | 当前 Attempt REJECTED，新 Tool Call 形成新 Attempt |
| `ASK_USER_TO_SELECT` | DEFERRED，服务返回持久化 Selection 和 Continuation |
| `ASK_USER_FOR_INPUT` | DEFERRED，服务返回持久化 Input 和 Continuation |
| `RETURN_NO_ACTION` | SUCCEEDED，但 `execution_started=false`，服务返回 No Action |
| `FAIL_NON_RETRYABLE` | REJECTED，服务返回 Error |

`DEFERRED` 表示本次 Capability 没有取得执行权，但成功建立了等待用户的持久化
Continuation；它不是失败。`REJECTED` 才表示输入、目标、权限或安全检查未通过。上述状态都
不表示长期 Workflow 失败，不得修改 Primary Run、Task 或 Workflow Interaction；只有
DEFERRED 时允许创建对应的持久化 `ServiceInteraction`。

### 11.21 非预期策略异常

Repository 失败、超时、返回错误类型、数据损坏和 Python 代码缺陷不属于预期 Decision。
它们形成：

```text
error_kind = target_policy_internal_error
retryable = false
execution_started = false
```

不能包装成 `REPAIR_WITH_CANDIDATE`，否则模型会在系统错误上循环。长期 Run 保持真实状态，
本次服务请求明确为 `ERROR`。

### 11.22 审计与持久化

不新增 Target Decision 专用表，复用：

```text
ServiceRoutingDecision
ServiceCapabilityAttempt
ServiceInteraction
ServiceRequestReceipt
```

为 `ServiceRoutingDecision` 增加强类型字段：

```text
target_decision_kind
target_reason_code
target_state_fingerprint
target_candidate_ids
target_repair_number
```

只记录经过 owner/scope 过滤的 ID、数量、状态摘要和指纹，不保存完整客户档案、健康信息、
完整 Workflow 输出或完整用户原话。

### 11.23 代码和数据库断代要求

直接：

- 删除 `ServiceCapabilityTargetPolicyError` 作为预期控制流的用法；
- 删除 `instruction/candidates/requires_user_selection` 旧异常协议；
- 把 `ServiceCapabilityTargetPolicy` 返回类型改为判别式 `TargetPolicyDecision`；
- 更新保险方案 `resolve_target()` 中所有预期 `raise` 分支；
- 删除 ServiceAgent 统一写死 `retryable=true` 的 catch；
- 使用 Decision 分支确定性处理；
- 增加 `max_target_repair_rounds`、修正指纹和停滞检测；
- 更新公共导出、服务框架、保险方案服务、Capability 和 Prompt 版本；
- 不保留旧异常与新 Decision 两套路径；
- 不保证旧运行恢复。

若 `ServiceRoutingDecision` 增加字段，直接修改当前基础 DDL，并使用清理后的全新数据库验证。
不新增增量 migration，不迁移/回填旧 Decision，不从旧 message 猜 reason code，不双写新旧
结构。本 Bug 不自动修复历史 FAILED Run，也不修改 DeerFlow。

### 11.24 预计修改位置

```text
business/src/business_platform/services/catalog.py
business/src/business_platform/services/agent.py
business/src/business_platform/services/orchestration.py
business/src/business_platform/services/models.py
business/src/business_platform/services/repository.py
business/src/business_platform/services/persistence.py
business/src/business_platform/services/__init__.py
business/src/business_platform/persistence/migrations/versions/0001_business_schema.py
business/src/business_platform/verticals/insurance/plan_service.py
```

职责：定义 Decision 联合类型和 reason code；改造 target policy 协议；由 Runtime 持久化
Selection/Input/No Action/Error；增加修正预算和停滞检测；保存 RoutingDecision 审计；在
保险方案中为各 Action 返回完整 Decision。

### 11.25 验收标准

#### 11.25.1 零候选

- “继续旧方案”没有任何 Run 时，不循环尝试多个 Action；
- 不达到 `max_model_rounds`；
- 不静默变成 `start`；
- 形成 Input 或非重试错误；
- 不创建空 Invocation/Run。

#### 11.25.2 唯一候选

- 策略直接绑定真实 Invocation/Run，不让模型填写目标 ID；
- Action 修正受独立次数限制；
- 修正成功后继续同一 Run。

#### 11.25.3 多候选

- 立即建立持久化 Selection；
- 候选全部经过 owner/scope/service/thread 过滤；
- 不按更新时间猜测；
- 用户选择后重新读取和决策。

#### 11.25.4 缺少信息与无需执行

- 缺少事实时建立持久化 Input，不依赖模型自行提问；
- 状态已满足时返回 `NO_ACTION` 和 `execution_performed=false`；
- 不重复提交 Interaction 或写操作。

#### 11.25.5 非重试错误

- 权限、终态非法 Action 和安全冲突立即结束；
- 不消耗剩余模型轮次；
- 不修改长期 Run/Task；
- 不泄露其它 owner/scope 候选。

#### 11.25.6 修正循环

- 只有 `REPAIR_WITH_CANDIDATE` 进入下一模型轮；
- 受 `max_target_repair_rounds` 限制；
- 重复指纹提前识别停滞；
- 耗尽后按预设 fallback 结束。

#### 11.25.7 并发、审计和断代

- 执行前复核 revision/fingerprint；
- 状态变化时只读刷新并重新决策，不使用过期候选；
- Attempt、RoutingDecision 和 Interaction 记录一致；
- 新代码不存在旧 TargetPolicyError 控制分支或统一 `retryable=true`；
- 不解析、迁移、回填或双写旧数据库结构；
- 使用全新数据完成确定性验证和真实七轮测试。

## 12. Bug 六：Tool 内部 ValidationError 被外层转换成空错误

### 12.1 本节结论和修复边界

本 Bug 的最终修复原则是：

> 业务 Tool 函数体内部产生的 Pydantic `ValidationError`，绝不能原样越过业务 Tool 边界。

前面五个 Bug 的方案会显著减少本问题出现的机会，Bug 二尤其能够消除本次真实测试最可能的
具体触发路径；但是，这些方案还不能证明所有 Handler、Workflow 提交、输出校验和 Repository
模型重建都不会抛出 `ValidationError`。因此，本 Bug 仍必须单独建立完整的错误转换边界。

实施范围固定为：

- 修改 `business_platform.services` 中的公共错误模型、ServiceAgent、Runtime 和执行器；
- 修改保险方案 Capability 中仍在执行阶段首次解释任意字典的代码；
- 修改 `business_platform.integrations.deerflow` 中由本项目拥有的业务 Adapter 和业务 Tool；
- 复用 Bug 一的 `ServiceRequestReceipt` 和 Bug 三的 `ServiceCapabilityAttempt`；
- 更新服务、Capability、Prompt 和 Artifact 版本，直接采用新协议。

明确不做：

- 不修改 `backend/packages/harness/deerflow/`；
- 不修改 DeerFlow Lead Agent、固定图、Middleware、`ThreadState` 或 Gateway 扩展协议；
- 不修改 `.venv` 中的 LangGraph、LangChain 或 Pydantic 源码；
- 不保留旧异常字符串、旧 `ServiceResponse`、旧 Artifact 或旧错误 JSON 的兼容读取；
- 不做数据库迁移、旧数据回填、双写、旧运行恢复或其它数据库前后版本兼容。

`business/src/business_platform/integrations/deerflow/` 虽然目录名带有 `deerflow`，但它是本项目
业务包拥有的宿主适配代码，不属于 DeerFlow 框架源码。修改这层业务 Adapter 不等于修改
DeerFlow。

### 12.2 “内部错误被当成外层参数错误”是什么意思

`insurance_plan_service` 对 Lead Agent 暴露的参数很简单：

```text
user_request
runtime（由系统注入，Lead Agent 不填写）
```

这部分属于外层 Tool 参数。它的校验错误可能是：

- Lead Tool Call 缺少 `user_request`；
- `user_request` 不是字符串；
- `user_request` 超过外层 Schema 的长度限制。

Tool 函数真正开始执行后，业务服务内部还会校验另一批完全不同的数据：

- ServiceAgent 生成的 Action 是否符合 Capability Schema；
- Review、Input、Confirmation、Selection 回答是否符合当前 Interaction；
- `premium_budget` 和 `coverage_needs` 是否符合保险领域 Model；
- Workflow 提交对象是否完整；
- Handler 返回结果是否符合 Capability `output_model`；
- 从 Repository 读取的数据是否仍符合当前业务 Model。

外层参数校验和内部业务校验都使用 Pydantic，因此都可能抛出同一个 Python 异常类型：
`ValidationError`。如果内部异常不在业务层转换，而是一直越过
`insurance_plan_service()`，LangGraph 只能看到：

```text
await tool.ainvoke(...) 抛出了 ValidationError
```

它看不到业务代码所处的 `phase`，也无法知道 Handler 是否已经开始。因此当前 LangGraph
`ToolNode` 按自己的通用规则，把它统一包装成“Tool 调用参数非法”的
`ToolInvocationError`。

所以本 Bug 不是只有“错误文字为空”一个问题，而是两个问题叠加：

1. **错误归类错误**：ServiceAgent 或 Handler 内部错误被说成 Lead Agent 调用 Tool 时参数
   写错；
2. **错误内容丢失**：当内部错误恰好是根级校验错误时，LangGraph 的字段过滤又把唯一错误
   详情删掉。

即使某个内部 `ValidationError` 带有非空字段路径，最终错误不为空，第一项架构问题仍然存在。
Lead Agent 只负责传递用户原话，不应该被要求构造或修正 `command.response`、
`premium_budget.minimum_amount` 等服务内部字段。

### 12.3 本次真实测试中最可能的具体触发路径

第五轮日志已经证明 ServiceAgent 选中了正确的 `action=respond`、真实 Interaction、
ServiceInvocation 和 Primary Run。但是当时没有记录完整 ServiceAgent Tool arguments，所以
不能逐字还原模型生成的 `response`。结合代码和错误表现，最可能的路径是：

```text
用户要求修改客户档案草稿
  ↓
Lead Agent 调用 insurance_plan_service(user_request=...)
  ↓
ServiceAgent 选择 action=respond
  ↓
ServiceAgent 生成一个 response 字典
  ↓
保险方案 Handler 执行
WorkflowInteractionResponse.model_validate(command.response)
  ↓
response 没有提供答案，或同时提供了多种答案
  ↓
WorkflowInteractionResponse 根级 model_validator 抛出 ValidationError
  ↓
异常原样越过 VerticalServiceRuntime 和业务 Adapter
  ↓
LangGraph ToolNode 把它当成外层 Tool 参数错误
  ↓
根级错误被字段过滤删除
  ↓
Lead Agent 收到没有正文的 ToolInvocationError
```

当前直接执行二次校验的代码位于保险方案 Capability 的 `respond` 分支：

```python
WorkflowInteractionResponse.model_validate(command.response)
```

而 `WorkflowInteractionResponse` 的根级约束要求以下字段必须且只能有一个非空：

```text
input_patch
approved
review
selected_candidate_id
```

例如以下输入都不合法：

```json
{}
```

```json
{
  "approved": true,
  "review": {
    "decision": "accept"
  }
}
```

第一份没有提供答案，第二份同时提供了两种答案。两种情况都是“整个对象的组合关系不合法”，
不是某一个普通字段类型错误。

Bug 二实施后，`RespondCommand.response` 必须在 Handler 之前就是强类型回答，由确定性 Python
转换生成 `WorkflowInteractionResponse`。Handler 不再第一次解释任意 `dict`，上述具体路径
应被直接删除。

### 12.4 根级错误为什么会变成空字符串

Pydantic 的字段错误通常有位置，例如：

```text
("command", "premium_budget", "minimum_amount")
```

根级 `model_validator` 检查的是整个对象的组合关系，因此它产生的位置是：

```text
loc = ()
```

空元组的含义是“错误属于整个对象”，不是“错误没有原因”。当前代码只读复现得到的原始错误
仍然包含完整信息：

```text
raw errors = [
  {
    "loc": (),
    "msg": "Value error, workflow interaction response requires exactly one value"
  }
]
```

当前 LangGraph `ToolNode` 为了避免把系统注入的 state、store、runtime 等参数暴露给模型，会
过滤错误位置。关键条件是：

```python
if error["loc"] and error["loc"][0] not in injected_arg_names:
```

`loc=()` 在 Python 中为假，因此这一条完整错误没有进入 `filtered_errors`，结果变成：

```text
filtered errors = []
```

`ToolInvocationError` 再把 `filtered_errors` 逐项拼接。空列表得到空字符串，于是最终只剩下：

```text
Error invoking tool 'insurance_plan_service' ... with error:

Please fix the error and try again.
```

原始 `ValidationError` 曾短暂保存在 `ToolInvocationError.source`，但默认错误处理最终只把格式化
字符串写进普通 `ToolMessage`。原始异常和 Python 堆栈没有跨过消息边界，所以对话和
`debug.log` 都看不到真实原因。

### 12.5 为什么 `debug.log` 没有坏

本次测试已经在 DeerFlow 导入和 Agent 创建前安装 `debug.py` 的 FileHandler。后续
`ServiceAgentProtocolError` 能记录完整 Python 栈，证明日志配置正常。

实际顺序是：

```text
业务 Tool 抛出 ValidationError
  ↓
LangGraph ToolNode 内层捕获
  ↓
转换成 ToolInvocationError
  ↓
ToolNode 默认错误处理转换成普通 ToolMessage(status="error")
  ↓
DeerFlow ToolErrorHandlingMiddleware 收到正常返回值
```

DeerFlow `ToolErrorHandlingMiddleware` 的 `logger.exception()` 只有在它调用的 handler 真正向外
抛异常时才执行。这里 handler 已经正常返回一个 `ToolMessage`，所以外层没有异常可记录。

因此，正确修复不是再调整 `debug.py`，也不是修改 DeerFlow Middleware，而是在异常仍处于
业务上下文、尚未被 LangGraph 转换时记录并归类。

### 12.6 与前五个 Bug 方案的关系

| 前置方案 | 对 Bug 六的作用 | 是否彻底解决 |
|---|---|---|
| Bug 一：普通 ToolMessage、Artifact、同轮防重 | 空错误发生后可以阻止 Lead 在同一 Lead Run 重复执行业务，降低重复提交和新建任务风险 | 否 |
| Bug 二：强类型 Capability 参数 | 让错误在 ServiceAgent 输入校验阶段被发现；预计可以消除本次 `response` 空错误的主要触发路径 | 解决具体路径，不覆盖所有内部校验 |
| Bug 三：Attempt、phase、长期 Run 保护 | 能区分执行前错误、执行后错误和结果不确定，避免 ValidationError 杀死长期 Primary Run | 解决状态安全，不解决外层归类 |
| Bug 四：显式 ServiceAgent 出口和判别式 Response | 防止空错误后的一段普通推理文字被当成成功结果，并为 `ERROR/INCOMPLETE` 提供正式出口 | 部分解决结果表达 |
| Bug 五：结构化 TargetPolicyDecision | 预期目标问题不再用异常控制流程，减少一种异常穿透路径 | 只减少目标阶段路径 |

最终关系是：

```text
Bug 二减少内部 ValidationError 的产生
  +
Bug 三决定错误对 Attempt、Run、Task 的影响
  +
Bug 四提供正式 ERROR/INCOMPLETE 出口
  +
Bug 一防止同一 Lead Run 重复执行
  +
Bug 六确保原始 ValidationError 永远不越过业务 Tool 边界
```

任何一项都不能单独替代 Bug 六的最后边界保证。

### 12.7 公共结构化错误模型

在 `business_platform.services` 增加公共、强类型错误结构。名称建议采用：

```text
ServiceErrorEnvelope
ServiceFieldError
ServiceErrorKind
```

错误 phase 统一使用第 9.5 节的 `ServiceExecutionPhase`，不再定义第二套
`ServiceErrorPhase`。外层 Tool 错误可以没有 Attempt，但仍使用同一套 phase 名称。

跨 Bug 统一审查后不再新增 `ServiceBoundaryError`。掌握 phase 的 Runtime 直接返回判别式
`ServiceResponse.ERROR/INCOMPLETE`；Adapter 的最后兜底直接把未知异常转换为安全 Response。
这样不需要先把一个错误包装成项目异常、再在相邻一层解包，正常控制流也不会重新依赖异常。

`ServiceErrorEnvelope` 至少包含：

```text
error_id
error_kind
phase
message
field_errors
execution_started
retryable
attempt_id
```

示例：

```json
{
  "error_id": "err-...",
  "error_kind": "CAPABILITY_INPUT_VALIDATION",
  "phase": "INPUT_VALIDATION",
  "message": "审核回答格式不完整，本次回答尚未执行。",
  "field_errors": [
    {
      "path": "command.response",
      "code": "exactly_one_answer_required",
      "message": "必须且只能提供一种回答"
    }
  ],
  "execution_started": false,
  "retryable": true,
  "attempt_id": null
}
```

字段职责：

- `error_id`：连接对话结果、业务日志、Receipt 和 Attempt 的稳定编号；
- `error_kind`：说明这是外层 Tool 输入、ServiceAgent 协议、Capability 输入、Handler、结果
  校验、状态冲突还是未知内部错误；
- `phase`：必须由当前执行代码明确传入，不能根据异常文本或 Python 栈猜测；
- `message`：可以安全交给 Lead Agent 或用户阅读的简短说明；
- `field_errors`：保存字段路径、稳定错误码和通俗修正说明；
- `execution_started`：说明 Handler 是否已经开始；
- `retryable`：说明 ServiceAgent 能否在当前有限预算内修正，不代表可以重放 Handler；
- `attempt_id`：已经建立 Attempt 时必须关联；尚未选出 Capability 时可以为空。

面向 Lead Agent 或最终用户的 `ServiceErrorEnvelope` 仍禁止包含：

- 完整客户档案、健康资料、收入或保单数据；
- 完整用户原话；
- 完整 ServiceAgent Tool arguments；
- Pydantic `errors()` 中的原始 `input`；
- 数据库连接信息或 SQL；
- Python 堆栈和内部异常对象。

这里的“对外结构”不包括 ServiceAgent 内部 `REPAIR_REQUIRED`。`INPUT_VALIDATION` 失败时，
内部修正 payload 必须额外包含 `rejected_arguments`、`pydantic_error_text` 和完整
`pydantic_errors`；日志保留完整堆栈以及相同的原始数据，不再脱敏。

### 12.8 Pydantic 错误转换规则

新增统一的错误转换函数。调用方必须显式提供：

```text
base_path
error_kind
phase
execution_started
retryable
当前安全关联 ID
```

用于最终用户错误摘要时，可以使用 Pydantic
`errors(include_input=False, include_url=False)`。用于 Capability `INPUT_VALIDATION` 诊断和
ServiceAgent 内部修正时，必须使用 `errors(include_input=True, include_url=True)`，并同时
保存 `str(exc)`、`repr(exc)`、被拒绝的 arguments、业务 Schema 和异常堆栈。

路径规则固定为：

1. 普通字段位置按层级拼接：

   ```text
   loc=("premium_budget", "minimum_amount")
   base_path="command"
   → command.premium_budget.minimum_amount
   ```

2. 数组索引保留真实位置：

   ```text
   loc=("products", 0, "premium")
   → products.0.premium
   ```

3. 根级错误 `loc=()` 不能删除：

   ```text
   base_path="command.response"
   → command.response
   ```

4. 根级错误没有 `base_path` 时统一表示为：

   ```text
   $
   ```

5. Pydantic 的内部 `type` 映射为项目稳定错误码，例如：

   ```text
   missing → field_required
   extra_forbidden → unknown_field
   greater_than_equal → value_below_minimum
   根级 exactly-one 规则 → exactly_one_answer_required
   ```

6. Validator 的错误消息不得拼接完整客户字段值；转换器只使用白名单消息，不能直接把
   `ctx.error` 或 `input` 输出给模型、用户或普通日志。

### 12.9 各执行阶段必须怎样处理 ValidationError

不能看见异常类名后统一决定 `retryable=true`。相同的 `ValidationError` 在不同阶段代表完全
不同的风险。

| 阶段 | `execution_started` | 正确处理 | 是否允许模型自动修正 |
|---|---:|---|---:|
| Lead Tool 外层参数校验 | false | 返回外层参数错误，不进入服务 | 可以 |
| ServiceRequest 可信装配 | false | 视为 Adapter/运行时配置错误 | 否 |
| ServiceAgent Capability 输入校验 | false | 返回结构化字段错误，使用独立预算有界修正 | 可以 |
| Target 解析 | false | 使用 Bug 五的 `TargetPolicyDecision` | 只有 `REPAIR_WITH_CANDIDATE` |
| 权限、Confirmation、租约前校验 | false | 结束 Attempt 或返回确定性 Interaction/Fail | 通常不允许 |
| Handler 执行 | true | 结束本次 ServiceAgent 执行，按 Attempt 和真实 Task 归约 | 否 |
| Workflow 状态提交 | true | 先读取真实 Task 对账，可能标记 `INDETERMINATE` | 否 |
| Capability 输出校验 | true | 代码或领域输出错误，不能要求模型修改输入后重放 | 否 |
| Repository 提交 | true | 按 CAS、Attempt 和状态探针对账 | 否 |

`retryable=true` 只表示 ServiceAgent 可以在 Handler 尚未开始时修正模型协议，不表示 Runtime
可以自动重跑一次写操作。

### 12.10 ServiceAgent 输入边界

Bug 二实施后，ServiceAgent 生成的每一个 Capability Tool Call 都先经过强类型命令校验。
正确流程是：

```text
ServiceAgent 生成 Tool Call
  ↓
Action 判别联合类型校验
  ↓
保险领域嵌套 Model 校验
  ├─ 成功：才进入 TargetPolicy
  └─ 失败：
       转成 ServiceErrorEnvelope
       phase=INPUT_VALIDATION
       execution_started=false
       retryable=true
       作为结构化 ToolMessage 返回 ServiceAgent
```

需要直接替换当前只有 `{"error": str(exc)}` 的无结构形式：

- 同时提供字段路径、稳定错误码、通俗说明和修改建议；
- 同时提供 Pydantic 原始错误正文/明细和被拒绝的完整参数，使 ServiceAgent 可以结合两种信息
  修正，而不是只解析一段自然语言；
- 使用独立 `max_input_repair_rounds` 或已确认的协议修正预算；
- 同一错误指纹反复出现时提前停止，不耗尽通用 `max_model_rounds`；
- 修正耗尽后形成明确 `ServiceResponse.ERROR`，不能继续进入 Handler，也不能把长期 Run 标成
  `FAILED`。

这一层可以解决本次 `response`、`premium_budget` 和 `coverage_needs` 大多数模型格式错误。

### 12.11 Handler 和执行器边界

Handler 必须只接收已经通过输入 Model 校验的强类型对象，不再承担“第一次解释任意字典”的
职责。

保险方案 `respond` 路径应改为：

```text
强类型 RespondCommand
  ↓
强类型 Review/Input/Confirmation/Selection Answer
  ↓
确定性 Python 转换为 WorkflowInteractionResponse
  ↓
TargetPolicy 核对实时 Interaction kind、path、revision 和 PENDING 状态
  ↓
Handler 使用已校验对象提交回答
```

不再在 Handler 中执行：

```python
WorkflowInteractionResponse.model_validate(command.response)
```

执行器的 Capability `output_model` 校验仍然保留，因为它负责验证 Handler 返回契约；但是该层
捕获到 `ValidationError` 后必须转换为：

```text
error_kind=CAPABILITY_RESULT_VALIDATION
phase=RESULT_VALIDATION
execution_started=true
retryable=false
```

不能把输出错误重新交给 ServiceAgent 修改输入并自动重跑 Handler。

### 12.12 VerticalServiceRuntime 的归约规则

复用 Bug 四确认的判别式 `ServiceResponse`：

```text
CAPABILITY_RESULT
INTERACTION_REQUIRED
NO_ACTION
INCOMPLETE
ERROR
```

错误归约规则：

- 执行前协议错误修正耗尽：`ServiceResponse.ERROR`；
- 确认未执行、且明确失败：`ServiceResponse.ERROR`；
- Handler 已开始但状态可以确认失败：更新 Attempt，再返回 `ERROR`；
- Handler 或 Workflow 提交后真实状态无法确认：Attempt 为 `INDETERMINATE`，返回
  `ServiceResponse.INCOMPLETE`；
- 长期 Workflow Primary Run 只按真实 `TaskInstance` 投影，不能因为 Python
  `ValidationError` 直接改成 `FAILED`；
- 已经存在外部写入可能性时，当前 ServiceAgent 轮立即结束，不得自动调用相同 Capability。

Runtime 应在仍掌握准确 phase、Attempt 和 Task 关联时完成转换。不能先让原始异常到 Adapter，
再由 Adapter 根据异常文字猜测 Handler 是否执行过。

### 12.13 业务 Adapter 的最后转换边界

`business_platform.integrations.deerflow` 中的业务 Adapter 是原始业务异常进入 LangChain Tool
之前的最后一层。它必须保证：

```text
ServiceResponse.CAPABILITY_RESULT
  → ToolMessage(status="success")

ServiceResponse.INTERACTION_REQUIRED
  → ToolMessage(status="success"，带 Interaction Artifact)

ServiceResponse.ERROR
  → ToolMessage(status="error"，带结构化 Error Artifact)

ServiceResponse.INCOMPLETE
  → ToolMessage(status="error"，明确禁止自动重试)
```

Adapter 增加两层处理：

1. 正常接收判别式 `ServiceResponse` 并生成普通 `ToolMessage`；
2. 最后捕获仍然泄漏出来的原始 `ValidationError` 和未知 `Exception`。

第三层属于安全兜底，不是正常业务流程。一旦命中原始 `ValidationError`：

- 使用统一的脱敏异常记录器保存 Python 栈帧位置、异常类型和 `error_id`，但用安全的
  `ServiceErrorEnvelope.message` 替换原始异常正文；不得直接执行会把
  `ValidationError.__str__()` 写入日志的 `logger.exception()`；
- 生成新的 `error_id`；
- 返回 `error_kind=UNCLASSIFIED_INTERNAL_VALIDATION`；
- `retryable=false`；
- 不声称“本次操作没有执行”；
- 若 Runtime 已创建 Attempt，必须根据 Attempt 和状态探针确定结果；
- 无法确认时返回 `INCOMPLETE`，阻止同一 Lead Run 自动重试；
- 绝不能让原始异常继续到 LangGraph `ToolNode`。

不要只把内部 `ValidationError` 换成普通 `ValueError` 后继续抛出。所有项目可预期错误应在
仍掌握 phase 的位置转换成强类型结果；未知异常只在 Adapter 保存脱敏栈帧，并在业务 Tool
边界结束传播。

### 12.14 真正的外层 Tool 参数错误

外层 Tool Schema 仍只让 Lead Agent 提供 `user_request`。`runtime`、owner、scope、thread、
Interaction ID 和其它可信字段继续由系统或业务 Artifact 注入，不能暴露给 Lead Agent。

业务 Tool 使用 LangChain `BaseTool.handle_validation_error` 的公共配置处理真正的外层错误，
例如：

```json
{
  "kind": "ERROR",
  "error": {
    "error_kind": "LEAD_TOOL_INPUT_VALIDATION",
    "phase": "TOOL_INPUT",
    "field_errors": [
      {
        "path": "user_request",
        "code": "field_required",
        "message": "必须提供用户的完整原话"
      }
    ],
    "execution_started": false,
    "retryable": true
  }
}
```

这只是配置本项目业务 Tool 的公开接口，不需要修改 LangChain、LangGraph 或 DeerFlow。

重要前提：Tool 函数体内部必须已经捕获所有业务 `ValidationError`。因为
`handle_validation_error` 本身也无法识别异常来自参数解析还是 Tool 函数体；如果内部异常仍
会逃出，这个配置只会把错误再次误归类为外层参数问题。

### 12.15 ToolMessage、Artifact 和 Receipt

不能为了避免异常而把错误作为普通成功字符串返回。错误出口必须同时满足：

```text
ToolMessage.status = "error"
VerticalServiceToolArtifact.response_kind = "error"
ServiceResponse.kind = "ERROR" 或 "INCOMPLETE"
```

错误 Artifact 至少保存：

```json
{
  "artifact_version": "vertical_service_tool.v1",
  "receipt_id": "receipt-...",
  "lead_turn_key": "run:...",
  "request_fingerprint": "...",
  "response_fingerprint": "...",
  "service_id": "insurance.plan-recommendation",
  "response_kind": "error",
  "replayed": false,
  "service_invocation_id": "...",
  "capability_run_id": "...",
  "workflow_task_id": "...",
  "continuation": {
    "kind": "workflow_interaction",
    "workflow_interaction_ids": ["..."]
  },
  "error": {
    "error_id": "err-...",
    "error_kind": "CAPABILITY_INPUT_VALIDATION",
    "phase": "INPUT_VALIDATION",
    "execution_started": false,
    "retryable": true
  }
}
```

`ToolMessage.content` 给 Lead Agent 阅读，必须包含：

- 发生了什么；
- 本次业务是否已经开始执行；
- 是否可以修正；
- 当前 Workflow 是否仍在等待；
- 唯一合理的下一步；
- 可供排查的 `error_id`。

Artifact 保存可信结构，但不能替代 Repository 对 owner、scope、service、task、run 和
Interaction 状态的复核。

Bug 一的 `ServiceRequestReceipt` 必须保存稳定的错误结果：

- 同一 Lead Run 第二次调用服务时不再次进入 ServiceAgent；
- 不再次执行 Capability；
- 不重新回答 Interaction；
- 重放同一个 `error_id` 和稳定错误结果；
- Handler 后结果不确定时重放 `INCOMPLETE`，不能重放写操作；
- 下一用户轮次也必须依据 `retryable`、Attempt 和实时 Task 状态决定是否可以继续。

### 12.16 日志和隐私要求

错误应在“第一次知道准确业务 phase 的代码层”记录，而不是等到最外层统一猜测。

> **2026-08-12 最新决定：Capability 完整业务入参校验失败是本节通用脱敏规则的明确例外。**
> 用户要求这一节点以定位问题为最高优先级，因此必须记录完整 `ServiceRequest`、用户原话、
> Capability Tool Call、原始嵌套 arguments、业务 `input_model` Schema、Pydantic 原始
> `errors()`、异常正文和堆栈；并把被拒绝的 arguments 与原始 Pydantic 错误返回服务内部
> `ServiceAgent`。本节后续关于“不记录完整输入”的旧规则只继续约束其它阶段，不能再用于
> 裁剪 `INPUT_VALIDATION` 这一条诊断日志。

结构化日志至少包含：

```text
error_id
request_id
lead_turn_key
service_id
capability_id
tool_call_id
attempt_id
invocation_id
run_id
workflow_task_id
interaction_id
action
phase
error_kind
field_paths
execution_started
retryable
```

日志级别建议：

- ServiceAgent 可预期的输入校验错误：结构化 `WARNING` 或 `INFO`，不必每次打印长堆栈；
- 输入修正预算耗尽：`WARNING`，记录最终错误指纹和轮次；
- Handler、结果校验、提交或 Repository 错误：`ERROR`；
- 原始 `ValidationError` 意外到达 Adapter：必须 `logger.exception()`，因为这代表某一业务层
  没有遵守转换规则；
- Adapter 已收到结构化 `ServiceErrorEnvelope` 时只记录摘要，避免同一异常重复打印堆栈。

其它阶段的普通日志和对外结果仍不主动复制完整客户健康、收入、保单、档案草稿、用户原话
和完整模型 arguments。这里的“对外结果”不包括服务内部用于下一轮 Tool 参数修正的
`REPAIR_REQUIRED` ToolMessage。Capability `INPUT_VALIDATION` 的日志与内部修正消息按上面的
最新例外保留完整内容。

### 12.17 Repository 和数据库处理

Bug 六本身不新增专用数据库表。它复用：

- Bug 一的 `ServiceRequestReceipt`：保存同一 Lead Run 的稳定结果和错误摘要；
- Bug 三的 `ServiceCapabilityAttempt`：保存 phase、执行是否开始、副作用状态、字段路径、
  脱敏错误和 Attempt 结论。

如果 Bug 一、Bug 三的最终基础 DDL 需要为新判别式 Response 或错误字段补充列，直接修改
当前业务基础 DDL，以清空后的新数据库启动。明确不做：

- 不新增 migration 文件；
- 不读取或转换旧 `error_summary`；
- 不回填旧 Attempt、Receipt 或 Run；
- 不双写旧字符串错误和新 `ServiceErrorEnvelope`；
- 不恢复旧代码已经错误标成 `FAILED` 的运行；
- 不保证旧 Artifact、旧 `ServiceResponse` 或旧任务快照可以恢复。

### 12.18 建议实施顺序

1. 完成 Bug 二的强类型 Action、Interaction Answer、预算和保障需求 Model；
2. 增加 `ServiceErrorEnvelope`、`ServiceFieldError`、错误枚举和统一转换函数；
3. 在 ServiceAgent 输入边界把 Pydantic 错误转换为结构化、可有界修正的协议错误；
4. 按 Bug 三在 Runtime 中建立 Attempt、phase 和 `execution_started`；
5. 删除 Handler 内对任意 `response`、`premium_budget` 和 `coverage_needs` 的首次校验；
6. 把 Handler、Workflow 提交、输出和 Repository 错误归约为判别式
   `ServiceResponse.ERROR/INCOMPLETE`；
7. 在业务 Adapter 增加项目错误处理和原始 `ValidationError` 最后兜底；
8. 为业务 Tool 配置真正外层参数专用的 `handle_validation_error`；
9. 通过普通 `ToolMessage`、强类型 Artifact 和 Receipt 返回并防重；
10. 提升服务、Capability、Prompt 和 Artifact 版本，删除旧协议分支；
11. 按第 12.19 节完成确定性验收，再运行全新数据的真实七轮测试。

### 12.19 确定性验收标准

错误转换：

- `WorkflowInteractionResponse.model_validate({})` 的根级错误最终路径为
  `command.response` 或 `$`，不能变成空列表；
- 字段错误能够准确显示 `command.premium_budget.minimum_amount` 等完整路径；
- 错误 ToolMessage 有非空 `content`、`status="error"`、新 Artifact 和唯一 `error_id`；
- Lead Agent 不再看到 `Error invoking tool ... with error:` 后正文为空的模板；
- Lead Agent 不会被要求构造仅属于 ServiceAgent 的保险业务字段。

执行安全：

- ServiceAgent 生成非法 Review 回答时，Handler 不执行，Primary Run 和 Workflow Task 保持
  原来的等待状态；
- Handler 已开始后发生输出校验错误时，不允许 ServiceAgent 自动重跑 Handler；
- Workflow 提交后状态不确定时 Attempt 为 `INDETERMINATE`，Tool 结果为 `INCOMPLETE`；
- 原始 `ValidationError` 若意外到达 Adapter，`debug.log` 有完整栈和 `error_id`，但对外没有
  敏感值；
- 同一 Lead Run 的第二次 Tool Call 命中 Receipt，不产生第二个 Attempt、Run、Task、
  Interaction 回答或外部写操作。

边界和断代：

- `backend/packages/harness/deerflow/` 没有改动；
- `.venv` 中的 LangGraph、LangChain 和 Pydantic 没有改动；
- DeerFlow 固定图、Middleware、`ThreadState` 和 Gateway Extension 协议没有改动；
- 新代码不存在旧错误 JSON、旧 Artifact、旧 `ServiceResponse` 或旧异常字符串兼容解析；
- 新数据库直接使用更新后的基础 DDL，不存在 migration、回填、双写或旧运行恢复逻辑。

## 13. 根因、放大因素和表面症状

为防止后续只修最显眼的报错，必须区分层级。

### 13.1 根因

1. Adapter 使用 `AIMessage + Command(goto=END)` 承载等待结果和 Interaction ID，但该设计
   与 DeerFlow 原有的 `tools → model` 路径并不闭合；Lead 整理后，最终回答与受控定位信息
   分离，同时服务入口缺少同一 Lead Run 的持久化防重；
2. Capability 嵌套业务对象使用任意 `dict`，单一 Pydantic 契约没有贯穿 Provider Schema；
3. 运行时没有区分模型协议错误和长期 Workflow 失败。

### 13.2 放大因素

1. ServiceAgent 允许无 Tool 的自由文本成为成功结果；
2. 所有 TargetPolicyError 都倾向于交给模型继续修正；
3. Lead Agent 在 Tool 错误后按普通 ReAct 行为继续调用 Tool；
4. ToolNode 把内部 ValidationError 归类为外层 Tool 参数错误，并丢失根级错误详情。

### 13.3 表面症状

以下不是独立根因：

- `max_model_rounds`；
- `respond requires an existing workflow run`；
- “无法唯一确定目标”；
- 预算 `minimum_amount` / `maximum_amount` 缺失；
- 一条用户消息重复调用两次或四次服务；
- Lead Agent 向用户解释“服务协议障碍”。

只针对表面症状提高轮数、改 Prompt 或增加重试，不能恢复正确状态机。

### 13.4 跨 Bug 统一审查结论

2026-08-11 对六个独立方案进行了全盘交叉审查。总体方向没有根本冲突，但实现时不能继续把
每一节当成互不相关的改动。最终依赖关系固定为：

```text
Adapter 与 Receipt
  → 解决同一 Lead 轮次如何进入和如何重放

ServiceAgent 强制 Tool 出口
  → 解决服务内部怎样合法结束

强类型 Capability 命令
  → 解决模型到底提交了什么业务参数

TargetPolicyDecision
  → 解决目标不能直接执行时下一步是什么

Attempt + phase + Probe
  → 解决本次尝试和长期 Workflow 的状态怎样分开

ServiceResponse + Continuation + Error
  → 解决最后返回什么、是否仍等待用户、错误是否可继续
```

后续章节出现局部草案名称与本节不一致时，以第 13.5～13.15 节和第 14 节的最终契约为准；
实施时应同步删除旧草案，不保留兼容分支。

### 13.5 最终 `ServiceResponse` 与 Continuation

最终 `ServiceResponse` 使用 `kind` 判别联合：

```text
CAPABILITY_RESULT
INTERACTION_REQUIRED
NO_ACTION
ERROR
INCOMPLETE
```

所有 Response 都有独立的：

```python
continuation: ServiceContinuation | None
```

`ServiceContinuation` 只有两种：

```text
WorkflowInteractionContinuation
ServiceInteractionContinuation
```

Response kind 表示“本次调用得到了什么结果”，Continuation 表示“下一轮是否有一个受控问题
需要回答”。两者不能合并成一个枚举。`awaiting_user` 只由 Continuation 是否为空推导。

### 13.6 最终 Receipt 语义

`ServiceRequestReceipt` 的 claim 生命周期与业务结果分开：

```text
claim_status = CLAIMED | FINALIZED
response_kind = 最终 ServiceResponse.kind
```

稳定 `ERROR` 和 `INCOMPLETE` 同样会把 Receipt 结束为 `FINALIZED`。Receipt 使用
`claim_token + lease_expires_at + revision` 处理 worker 中断；过期 claim 必须先核对 Attempt、
Run 和 Task，不能直接重放写操作。完成后的重复调用只重放同一稳定 Response；不得另造一份
`blocked + awaiting_user=false` 结果覆盖第一次 Continuation。

### 13.7 最终 Attempt 语义

`ServiceCapabilityAttemptStatus` 固定为：

```text
PREPARING
RUNNING
SUCCEEDED
DEFERRED
REJECTED
FAILED
INDETERMINATE
```

- `DEFERRED`：正常建立持久化 Interaction，等待用户；
- `REJECTED`：执行前输入、目标、权限或安全检查未通过；
- `FAILED + COMMITTED`：业务影响已经确认落地，但服务层后处理失败；
- `INDETERMINATE + UNKNOWN`：连 Probe 也无法确认真实结果。

Attempt、Receipt 和 RoutingDecision 属于控制与审计记录，可以在业务执行前持久化；它们不等于
Handler 已经执行。没有明确合法 Capability 的请求级协议错误不创建 Capability Attempt。

### 13.8 最终 phase 与推进责任

全系统只定义一份 `ServiceExecutionPhase`。顺序和责任为：

```text
TOOL_INPUT                    Adapter
REQUEST_CLAIM                 Receipt 入口
SERVICE_AGENT_PROTOCOL        ServiceAgent
INPUT_VALIDATION              Capability 输入边界
TARGET_RESOLUTION             TargetPolicy
AUTHORIZATION                 Runtime
CONFIRMATION                  Runtime
LEASE_ACQUISITION             Runtime/Repository
RUN_RESOLUTION                Runtime/Repository
HANDLER_EXECUTION             Executor
WORKFLOW_COMMIT               WorkflowExecutor
RESULT_VALIDATION             output_model 边界
SERVICE_STATE_COMMIT          Service Repository
ADAPTER_OUTPUT                业务 Adapter
COMPLETED                     最终稳定结果
```

Executor 使用受控 phase reporter 把 Handler 内部的关键阶段写回 Attempt；外层捕获代码不能根据
异常字符串猜 phase。

### 13.9 最终内部 Dispatch 契约

`VerticalServiceRuntime` 交给 `ServiceAgent` 的 Capability 回调只返回判别式
`CapabilityDispatchResult`：

```text
EXECUTED
REPAIR_REQUIRED
INTERACTION_REQUIRED
NO_ACTION
ERROR
INCOMPLETE
```

只有 `REPAIR_REQUIRED` 进入下一模型轮。其它结果都确定性结束当前分支并转换为
`ServiceAgentOutcome`。Outcome 同步包含 Executed、InteractionRequired、NoAction、Error 和
Incomplete，不能再使用多个可选字段拼装。

### 13.10 ServiceAgent 控制 Tool 与 TargetPolicy 的分工

- `service_request_user_input`：尚未选中 Capability 时，ServiceAgent 发现服务级信息不足；
- `service_finish`：明确允许组合的多 Tool 请求，引用本次最后一个真实结果结束；
- `service_no_action`：模型在执行前明确判断无需能力；
- `TargetPolicy.ASK_USER_FOR_INPUT/SELECT`：已经选择 Capability 后，Runtime 根据真实状态直接
  创建 Interaction，不再让模型二次决定；
- `TargetPolicy.RETURN_NO_ACTION`：直接形成 NoAction Outcome。

InteractionRequired 和 NoAction Outcome 必须带来源枚举，允许控制 Tool 和 TargetPolicy 两种
合法来源，但不允许普通 AI 文本成为第三种来源。

### 13.11 最终修正预算

总预算与分类预算同时生效：

```text
max_model_rounds
max_tool_calls
max_protocol_repair_rounds
max_input_repair_rounds
max_target_repair_rounds
```

分类预算不重置，也不能突破总预算。相同错误/目标修正指纹连续出现时提前停止。耗尽时无真实
执行返回 `ERROR`，已有真实执行返回 `INCOMPLETE`。Target repair 使用强类型 fallback 对象，
不能只保存一个 `on_exhausted` 枚举。

### 13.12 最终 Artifact 与上一轮定位

最终只实现 `vertical_service_tool.v1`，不先实现临时 v1 再升级。Artifact 使用
`response_kind`、判别式 Continuation、Receipt ID、请求/响应指纹和 `replayed`。写入
`ToolMessage` 前使用 `model_dump(mode="json")`。

上一轮解析器按 Receipt 和响应指纹合并等价重放；读取 Workflow 或 Service Interaction 的
统一 Continuation。Artifact 只帮助定位，执行前仍必须核对 owner、scope、service、run、task、
revision 和 `PENDING`。

### 13.13 最终错误和隐私边界

`ServiceErrorEnvelope` 与 Attempt 共享 `ServiceExecutionPhase`。原始 Pydantic
`ValidationError` 不能越过业务 Tool 到达 LangGraph，但 Capability `INPUT_VALIDATION` 必须
在业务 Runtime 内完整记录并转成内部 `REPAIR_REQUIRED`：使用
`errors(include_input=True, include_url=True)`，保存完整请求、用户原话、arguments、Schema、
异常正文和堆栈。其它执行阶段继续使用面向最终用户的错误摘要，不能因为本例外把数据库异常
或 Handler 后敏感状态塞进对外 ToolMessage。

Response 为 `ERROR/INCOMPLETE` 时，ToolMessage 使用 `status="error"`；如果真实 Workflow 仍在
等待，错误 Response 同时保留 Continuation，保证下一轮修正仍能回到正确 Interaction。

### 13.14 数据库断代的准确含义

本轮不新增增量 migration，不读取、迁移、回填或双写旧结构。直接修改业务基线 DDL：

```text
business/src/business_platform/persistence/migrations/versions/0001_business_schema.py
```

运行新代码前使用清理后的新数据库按基线 DDL 建表。不增加任何旧数据库兼容逻辑。

### 13.15 本轮实施和验证边界

用户已经授权在统一文档完成后开始修复业务代码，并明确要求：

- 不新增或修改测试代码；
- 不运行测试；
- 不修改 LangChain、LangGraph 或 DeerFlow；
- 不做代码和数据库前后版本兼容；
- 代码增加详细、通俗的中文注释；
- 每完成一个步骤立即更新本文。

因此第 15 节继续作为后续验证标准保留，但本轮不得把“未运行测试”写成“验证通过”。本轮末尾
只允许做人工 diff、导入关系和契约一致性审查，并明确记录未执行测试。

## 14. 推荐实施顺序

以下步骤按照跨 Bug 的真实依赖重排。每完成一个步骤，必须立即更新状态、实际修改文件、已经
完成的内容和仍待处理内容。后续步骤不得重新引入已经由前一步删除的旧契约。

### 步骤 0：冻结共享契约并更新交接文档

状态：**已完成（2026-08-11）**

要做：

- 把第 13.4～13.15 节的统一方案写入本文；
- 统一 `ServiceResponse + ServiceContinuation + ServiceErrorEnvelope`；
- 统一 Receipt、Attempt、Target Decision、DispatchResult、phase 和修正预算；
- 删除或替换各 Bug 章节中相互冲突的旧草案表述；
- 明确本轮不改测试、不运行测试、不改 LangChain/LangGraph/DeerFlow、不做兼容；
- 完成后把本步骤标记为已完成，再开始业务源码。

实际修改文件：

```text
business/docs/work-progress/INSURANCE_PLAN_LIVE_TEST_BUG_ANALYSIS_AND_FIX_HANDOFF.md
```

已经完成：

- 新增第 13.4～13.15 节，冻结 Response、Continuation、Receipt、Attempt、phase、Dispatch、
  Target、修正预算、Artifact、错误隐私和数据库断代语义；
- 修正 Receipt 重放覆盖 Continuation、Attempt 正常等待被记为失败、两套 phase、提交后状态
  二选一、ServiceAgent Outcome 来源冲突和原始 ValidationError 日志泄露等跨章节问题；
- 把第 14 节重排为步骤 0～6，并保留旧细化清单作为核对材料；
- 明确本轮不修改测试、不运行测试、不改框架和不做兼容。

还要做：从步骤 1 开始修改业务源码，并在每一步完成后继续更新本文。

### 步骤 1：实现共享模型、基础 DDL 和 Repository

状态：**已完成（2026-08-11）**

要做：

- 在 `services.models` 定义最终 `ServiceResponse`、Continuation、Error、Receipt、Attempt、
  Target Decision、DispatchResult、Outcome、phase 和预算字段；
- 在内存和 SQL Repository 实现 Receipt/Attempt 的 claim、租约、CAS、finalize、查询和对账
  基础接口；
- 扩展 `ServiceRoutingDecision` 的稳定 Decision 审计字段；
- 直接修改 `0001_business_schema.py` 基线 DDL；不新增增量 migration；
- 补齐公共导出和详细中文注释。

不做：

- 不在本步骤改 Adapter 行为；
- 不增加旧模型、旧 JSON 或旧数据库兼容解析；
- 不改测试和框架代码。

实际修改文件：

```text
business/src/business_platform/services/models.py
business/src/business_platform/services/catalog.py
business/src/business_platform/services/repository.py
business/src/business_platform/services/persistence.py
business/src/business_platform/services/__init__.py
business/src/business_platform/persistence/models/__init__.py
business/src/business_platform/persistence/migrations/versions/0001_business_schema.py
```

已经完成：

- 定义最终判别式 `ServiceResponse`、Workflow/Service 两类 `ServiceContinuation`、
  `ServiceErrorEnvelope`、`ServiceExecutionPhase` 和 `CapabilityDispatchResult`；
- 定义 `ServiceRequestReceipt`、`ServiceCapabilityAttempt`、Attempt 状态、副作用状态以及三个
  分类修正预算；
- 把 `ServiceCapabilityTarget` 和候选改成强类型公共 Model，并定义六种
  `TargetPolicyDecision`、稳定 `TargetReasonCode`、强类型修正契约和确定性 fallback；
- 在内存 Repository 和 SQL Repository 中实现 Receipt/Attempt 的 claim、读取、创建、CAS
  保存和按请求/Run 查询；最终响应的 finalize 由步骤 5 的 Runtime 入口调用这些接口完成；
- 为 `ServiceRoutingDecision` 增加 Target Decision 种类、原因码、状态指纹、候选 ID 和修正
  轮次，并在 SQL 行中物化常用审计字段；
- 直接扩展 `0001_business_schema.py` 基线 DDL，加入 Receipt、Attempt 表及约束/索引；没有
  新增增量 migration，也没有旧结构兼容；
- 补齐 ORM 注册和服务层公共导出。没有修改或运行测试，没有改框架代码。

还要做：步骤 2 开始改造 `ServiceAgent`，删除自由文本成功出口并接入统一 Dispatch 协议。

### 步骤 2：实现 ServiceAgent 强制出口和统一 Dispatch 协议

状态：**已完成（2026-08-11）**

要做：

- 删除自由文本创建或覆盖成功 Response 的路径；
- 增加 `service_finish`、`service_no_action` 和强制恰好一个 Tool 的协议；
- 实现 `CapabilityCompletionPolicy`、最终 `ServiceAgentOutcome`、
  `CapabilityDispatchResult` 和全部修正预算；
- 只有 `REPAIR_REQUIRED` 继续模型循环，Error/Incomplete/Interaction/NoAction 确定性结束；
- 实现相同错误指纹停滞检测。

实际修改文件：

```text
business/src/business_platform/services/agent.py
business/src/business_platform/services/models.py
business/src/business_platform/services/__init__.py
business/src/business_platform/verticals/insurance/customer_profile_service.py
business/src/business_platform/verticals/insurance/plan_service.py
```

已经完成：

- 删除普通 `AIMessage.content` 创建或覆盖成功 Response 的路径，模型无 Tool、多个 Tool、损坏
  Tool 或未知 Tool 都只能进入有界协议修正；
- 模型绑定使用 `tool_choice="required"` 和 `parallel_tool_calls=false`，运行时仍独立校验恰好
  一个合法 Tool Call；
- 新增 `service_finish` 和 `service_no_action`。`service_finish` 只能引用本次最后一个真实成功
  Tool Call，不能覆盖业务消息；`service_no_action` 使用稳定原因并固定显示“本轮未执行”；
- 用五种判别式 `ServiceAgentOutcome` 删除旧 `ServiceAgentResult` 的多个可选字段组合；
- `CapabilityInvoker` 和 `InteractionResolver` 统一接收六种 `CapabilityDispatchResult`，只有
  `REPAIR_REQUIRED` 回到模型，其它结果立即归约并离开模型循环；
- 分别执行 protocol/input/target 修正预算、总模型轮次和总 Tool 次数限制；连续相同修正指纹
  会提前停止；预算耗尽时按是否已有真实执行返回 Error 或 Incomplete；
- 用必填 `CapabilityCompletionPolicy` 替换 `stop_agent_after_execution`。保险方案 Primary 和
  客户档案写操作均为 `RETURN_IMMEDIATELY`，客户档案 read 为
  `CONTINUE_UNTIL_EXPLICIT_FINISH`；
- 模型调用超时只包围模型请求，不再取消正在执行的 Handler；Capability 执行由步骤 4 的
  Attempt/Executor 超时和 Probe 负责；
- 日志只记录请求 ID、Tool ID、错误码、长度和指纹，不记录普通推理正文或完整业务输入。

还要做：步骤 3 将保险方案的宽泛 `dict` 参数改成强类型 command/answer，并让现有
`target_policy` 全面返回六种 `TargetPolicyDecision`。Runtime 对新 Agent/Dispatch 的接线在
步骤 4 完成。

### 步骤 3：实现保险方案强类型输入和 TargetPolicyDecision

状态：**已完成（2026-08-11）**

要做：

- 完成第 8 节的强类型 `command` 判别联合、预算、保障需求和四种 Interaction Answer；
- 完成确定性 `WorkflowInteractionResponse` 转换；
- 用六种 Target Decision 替换预期 Target 异常；
- 实现强类型 target repair fallback、revision/fingerprint 复核和明确的 Input/Selection/
  NoAction/Error 归约；
- 同步提升服务、Capability 和 Prompt 版本，不兼容旧参数。

实际修改文件：

```text
business/src/business_platform/verticals/insurance/plan_service.py
business/src/business_platform/verticals/insurance/models.py
business/src/business_platform/verticals/insurance/plan_recommendation/__init__.py
business/src/business_platform/verticals/insurance/service.py
business/src/business_platform/verticals/insurance/customer_profile_service.py
business/src/business_platform/integrations/deerflow/router.py
business/src/business_platform/services/catalog.py
business/src/business_platform/services/__init__.py
```

已经完成：

- 将旧的平铺 `action + 大量可选字段` 改成 `arguments.command` 判别联合，分别定义 start、
  status、interactions、respond、advance、suspend、resume 和 cancel；
- 将 Workflow 回答拆成 INPUT、CONFIRMATION、REVIEW、SELECTION 四种强类型 Answer；INPUT
  再按 customer_id、coverage_needs、premium_budget、profile_conflict_resolution 四个真实 path
  判别；
- `CoverageNeeds`、`AnnualPremiumBudget`、`ProfileConflictResolution` 和公共 Review 规则均直接
  复用正式领域 Model，没有手写第二份 Schema；`CoverageNeeds` 与金额对象拒绝额外字段；
- 增加纯 Python `_to_workflow_interaction_response()`，确定性核对真实 Interaction kind、Input
  path、Review candidate revision 和 Selection 白名单，再构造公共 Workflow 回答；
- Handler 不再对任意 `response` 字典做首次解释；回答 Subworkflow/Workflow Run 的问题时使用
  持久化 Interaction 自己的 task_id，并重新读取根任务投影到 Primary Run；
- `target_policy` 会读取完整实时 pending Interaction，并全面返回六种强类型 Decision；多候选
  创建 Selection、缺资料创建 Input、状态已满足返回 NoAction、可修正冲突返回带确定性
  fallback 的 Repair、永久不合法返回 Rejected；
- 删除 `ServiceCapabilityTargetPolicyError` 的预期控制流协议，Catalog 的 target policy 返回
  类型直接改为 `TargetPolicyDecision`；
- 保险方案服务/Capability/Prompt 提升到 v3；客户档案服务/Capability/Prompt 提升到 v2；不
  接受旧平铺 Action、旧任意 dict、字段别名或旧运行恢复；
- HTTP 业务 Adapter 继续接收自己已经校验过的正式 Model，并直接交给强类型
  `InsuranceService`。该文件属于业务包适配层，不是 DeerFlow 框架源码。

还要做：步骤 4 在 `VerticalServiceRuntime` 和 Executor 中接入 Decision、Dispatch、Attempt、
phase、Probe 和最终 Response，并移除旧的宽松 `ServiceResponse(...)` 构造路径。

### 步骤 4：实现 Attempt 阶段推进、Probe 对账和最终 Response

状态：**已完成（2026-08-12）**

要做：

- 在 Runtime 建立执行前屏障并推进统一 phase；
- 在 Executor/WorkflowExecutor 接入 phase reporter；
- 实现 DEFERRED、REJECTED、FAILED+COMMITTED 和 INDETERMINATE+UNKNOWN 的确定性归约；
- Primary Run 只投影真实 Workflow Task；
- 实现最终判别式 `ServiceResponse + Continuation + Error`；
- 实现脱敏错误转换和安全栈记录。

实际修改文件：

```text
business/src/business_platform/services/orchestration.py
business/src/business_platform/services/execution.py
business/src/business_platform/services/catalog.py
business/src/business_platform/services/models.py
business/src/business_platform/services/agent.py
business/src/business_platform/verticals/insurance/plan_service.py
business/src/business_platform/verticals/insurance/service.py
```

已经完成：

- `ServiceCapabilityAttempt` 在业务 input 校验前创建，并依次记录 Input、Target、Authorization、
  Confirmation、Lease、Run、Handler、Workflow commit、结果校验和服务状态提交阶段；
- Handler/Workflow Executor 通过受控 `report_execution` 上报 Task ID 与副作用进度。保险方案
  `start` 在 Task 创建后、首次推进前就登记真实 Task ID，`respond` 等写操作提交后登记
  `COMMITTED`；
- 保险方案 Primary Capability 绑定只读 `WorkflowCapabilityStateProbe`。正常返回也以真实
  Task 为准；Handler 后异常先 Probe，再分别归约为可确认失败或 `INDETERMINATE`；
- 已存在 `INDETERMINATE` Attempt 时形成写操作硬闸门。Probe 即使完成对账，当前请求也只返回
  最新真实状态，不会紧接着再次执行同一 Action；
- TargetPolicy 在首次选择后、取得实例租约后再次读取最新状态。revision、Run 或真实待答项
  变化时不使用旧候选执行；每轮 target repair 次数写入路由审计；
- 执行前错误只结束当前 Attempt，不修改长期 Primary Run；只有 Probe 看到真实 Task 为
  `FAILED` 才允许长期 Run/Invocation 归约为失败；
- 最终结果使用五种判别式 `ServiceResponse`。没有执行证据的 Error/NoAction 不再因为当前焦点
  恰好存在就被补入虚假 Invocation 定位；
- Receipt 最终提交失败也会转换成带原定位和 Continuation 的结构化 `INCOMPLETE`，不会让
  Repository 异常越过业务 Tool 边界。

没有修改或运行测试，没有修改 LangChain、LangGraph 或 DeerFlow 框架源码。

还要做：步骤 5 把判别式 Response 接入标准 ToolMessage、Artifact、Continuation 和 Receipt
入口防重。

### 步骤 5：恢复标准 ToolMessage，并接入 Continuation 和 Receipt 防重

状态：**已完成（2026-08-12）**

要做：

- 删除 Adapter 生成等待 `AIMessage` 的分支；
- 删除 Adapter 返回 `Command(goto=END)` 的分支；
- 保持 `insurance_plan_service.return_direct=False`，普通完成和等待结果都沿用 DeerFlow
  原有的 `model → tools → model` 路径，由 Lead Agent 生成最终用户回答；
- 定义最终 `vertical_service_tool.v1`，在 `ToolMessage.artifact` 中保存 service、Receipt、
  invocation、run、task、判别式 Continuation、Error、请求/响应指纹和重放标记；
- `ToolMessage.content` 只保存 Lead 需要阅读和整理的业务结果、当前状态以及明确的下一步，
  不让模型依赖 Artifact；
- 重写 `_reply_to_workflow_interaction_ids()`：只读取紧邻上一用户请求产生、且属于目标服务的
  `ToolMessage.artifact`，不跨越其它用户轮次、其它服务结果或歧义消息向前搜索；
- 服务层收到 ID 后，重新核对 owner、scope、service、task、run、Interaction 类型以及
  `PENDING` 状态；Artifact 只能帮助定位，不能越过 Repository 校验；
- 从生产 `Runtime.context["run_id"]` 取得 `lead_turn_key`；`backend/debug.py` 没有 Gateway
  Run ID 时，依次使用最新 `HumanMessage.id` 和稳定的本轮回退键；
- 在调用 ServiceAgent 之前使用步骤 1 的 Receipt 原子 claim；完成重复请求只重放第一次稳定
  Response，不能另造 blocked 结果；CLAIMED 重复不得取得执行权；租约过期先对账；
- 上一轮解析器同时支持 Workflow 和 Service Continuation，并按 Receipt/响应指纹合并等价重放；
- 补充结构化日志，只记录 key、ID、状态、请求指纹和长度，不记录完整客户档案或用户原话。

不做：

- 不修改 `backend/packages/harness/deerflow/`；
- 不增加 Lead `before_model` Middleware；
- 不修改固定图、`ThreadState` 或 Gateway Extension 协议；
- 不把 Tool 改成 `return_direct=True`；
- 不依赖 Prompt 或进程内临时字典作为唯一防重手段。

优先原因：如果不先修这里，即使后续结构化回答正确，下一轮仍可能失去刚展示的真实
Interaction ID；同一 Lead Run 的重复 Tool Call 也仍可能重复创建任务或重复提交回答。

实际修改文件：

```text
business/src/business_platform/integrations/deerflow/service_tools.py
business/src/business_platform/integrations/deerflow/tools.py
business/src/business_platform/integrations/deerflow/__init__.py
business/src/business_platform/services/orchestration.py
business/src/business_platform/services/repository.py
business/src/business_platform/services/persistence.py
business/src/business_platform/services/models.py
business/src/business_platform/persistence/migrations/versions/0001_business_schema.py
```

已经完成：

- 客户档案和保险方案两个 Lead Tool 均使用 LangChain 公开接口直接返回普通
  `ToolMessage`；消息同时带模型可见 `content`、可信 `artifact` 和明确的
  `success/error` 状态。Adapter 不再创建等待 `AIMessage`，不再导入或返回
  `Command(goto=END)`，也没有修改 DeerFlow 固定图；
- 定义严格 `vertical_service_tool.v1` Artifact，只保存 service、Receipt、Invocation、Run、
  Task、Continuation、错误类别和请求/响应指纹，不复制完整客户档案或用户原话；
- 下一轮 Continuation 只检查紧邻上一用户轮次；只有能通过
  `VerticalServiceToolArtifact` 严格校验、且身份一致的业务 ToolMessage 才参与判断；
  `read_file` 等不携带可信业务 Artifact 的普通展示 Tool 不覆盖、也不破坏 Continuation；
  多个不等价 Receipt、不同响应指纹、当前服务 Artifact 损坏，或者后续又出现冲突的可信业务
  结果时才失败关闭；
- Runtime 仍重新核对 owner、scope、service、Run、Task 和 Interaction 的实时 `PENDING` 状态，
  Artifact 只负责定位，不授予提交权限；
- `lead_turn_key` 优先使用宿主真实 Run ID，嵌入式入口依次退化到 HumanMessage ID 和稳定哈希；
  不使用每次都会变化的 Tool Call ID 作为正常防重键；
- `ServiceRequestReceipt` 在 ServiceAgent 前原子 claim；已完成请求重放第一次完整 Response，
  处理中或已有 Attempt 的过期请求不取得第二次执行权；
- Error 与 Incomplete 的 `ToolMessage.status` 和模型可见 content 均统一使用
  `error`，同时用 `result_kind` 保留精确判别值；Artifact 保留唯一 `error_id` 和结构化
  错误摘要；
- 真正的 Lead Tool 外层校验通过业务 Tool 自己的 `handle_validation_error` 返回非空脱敏信息；
  Runtime/Artifact 转换的漏网异常由业务 Adapter 最后收口。未知 `ValidationError` 使用
  `UNCLASSIFIED_INTERNAL_VALIDATION`，日志只写栈帧、异常类型和 `error_id`，不调用可能包含
  客户数据的异常字符串；
- 删除旧 Adapter helper 的公共导出，两个 Lead Tool 统一调用
  `execute_vertical_service_tool()`，没有保留双协议兼容分支。

没有修改或运行测试，没有修改 LangChain、LangGraph 或 DeerFlow 框架源码。

步骤 5 交接：其代码与说明已经完成；步骤 6 已继续完成公共文档同步和静态差异审查。

### 步骤 6：同步公共文档并完成只读差异审查

状态：**已完成（2026-08-12）**

要做：

- 更新根 `AGENTS.md` 与必要的 README/架构说明，使共享契约、ServiceAgent 出口、Receipt、
  Attempt 和 Adapter 行为与源码一致；
- 人工检查 git diff，确认没有测试文件、LangChain、LangGraph 或 DeerFlow 代码改动；
- 人工核对导入、公开导出、字段名、DDL 与文档一致；
- 明确记录本轮没有运行任何测试，不能把验收清单标成已通过；
- 在本文写清楚已经完成、尚未验证和后续接手步骤。

实际修改的公共说明：

```text
AGENTS.md
business/README.md
business/src/business_platform/verticals/insurance/README.md
business/docs/work-progress/INSURANCE_PLAN_LIVE_TEST_BUG_ANALYSIS_AND_FIX_HANDOFF.md
```

已经完成：

- 根说明、业务 README、保险领域 README 和本文已经统一到同一套最终契约，不再把六个 Bug
  的早期独立草案当成并行实现；
- 已核对旧的 `stop_agent_after_execution`、`reply_to_workflow_interaction_ids`、
  `ServiceCapabilityTargetPolicyError` 和 V2 TargetPolicy 名称没有残留在当前业务源码与公共
  说明中；
- 已核对 Adapter 不再公开旧的执行 helper，也不再导入或返回 `Command(goto=END)`；文档中
  仅保留该名称用于解释为什么删除旧方案；
- 已核对客户档案和保险方案 Tool 直接使用 LangChain 公开接口返回普通 `ToolMessage`：成功
  和等待结果为 `status="success"`，`ERROR/INCOMPLETE` 为 `status="error"`；所有结果都可
  同时保存可信 Artifact，不需要修改 LangChain、LangGraph 或 DeerFlow；
- 已运行 Ruff 只读规则检查，目标为 `services`、DeerFlow 业务适配层、保险领域代码和业务
  基线 DDL，结果为 `All checks passed!`；
- 已运行 Ruff 格式检查，结果为 `33 files already formatted`；
- 已运行 `git diff --check`，没有空白符或补丁格式错误；
- 已单独核对 `backend/packages/harness/deerflow` 和 `backend/app`，本轮业务修复没有修改这些
  DeerFlow 框架源码；
- 本轮没有新增、修改或运行测试。仓库中已有一份此前任务暂存的
  `business/tests/test_insurance_plan_conversation_live.py`，本轮没有碰它；后续接手者不要把它
  误认为步骤 0～6 新增的测试变更。

尚未验证：

- 没有执行单元测试、集成测试、真实模型调用或 `backend/debug.py`；
- 没有对现有数据库做迁移或兼容验证；本方案要求清理旧业务表后直接按新的基础 DDL 建表；
- Receipt 并发占用、Attempt 的 `INDETERMINATE` 闸门、Workflow Probe 对账、强类型预算回答、
  Lead Agent 第二次 Tool Call 防重和七轮真实对话仍需在后续验证任务中按第 15 节逐项确认。

交接结论：源码实现已经完成，但动态行为尚未验证。后续开发者应先阅读第 13 节最终统一契约，
再按第 15 节验证；若验证发现问题，应优先修正业务包，不得通过修改 DeerFlow 固定图或恢复
`Command(goto=END)` 绕过问题。

### 步骤 7：增强嵌套业务参数校验的日志和模型修正反馈

状态：**已完成（2026-08-12）**

#### 目的

真实测试已经证明，保险方案 Capability 的第一次 Tool Call 能进入 Runtime，但其中的嵌套
业务参数可能没有通过 `PlanRecommendationCapabilityInput` 的完整 Pydantic 校验。原实现
虽然会创建 `REJECTED` 的 `ServiceCapabilityAttempt`，也会把错误字段路径返回
`ServiceAgent`，但存在两个不足：

1. `debug.log` 只能看到一条 `ServiceAgent capability repair` 摘要，看不到具体是哪一个字段、
   哪一种错误；
2. 返回给下一轮模型的所有字段都只有一句“缺失、类型不正确或不符合约束”，模型不知道应
   补字段、删未知字段、改嵌套对象、选择合法判别值，还是修正区间关系。

本步骤只修正这条“Handler 执行前输入校验失败”的诊断链路，不扩大到 Handler 执行后的自动
重试，也不修改 LangChain、LangGraph 或 DeerFlow。2026-08-12 的后续决定进一步明确：这一
节点不做脱敏，以完整定位模型第一次生成参数的问题为最高优先级。

#### 已确认的设计

- `ServiceFieldError` 固定包含：
  - `path`：错误字段在完整 Capability arguments 中的位置；根级错误使用 `$`；
  - `code`：项目稳定错误码，不把 Pydantic 内部自然语言作为程序协议；
  - `message`：通俗说明为什么没有通过；
  - `suggestion`：告诉下一轮 `ServiceAgent` 应如何依据当前 Tool Schema 修正。
- 错误映射覆盖缺少字段、未知字段、数值上下限、非法判别值、缺少判别字段、对象/数组/
  字符串/整数/数值/布尔类型、字符串长度和跨字段业务约束；未知类型使用安全的通用建议。
- Runtime 必须保留 Pydantic 的 `input`、`ctx`、`msg`、错误 URL、`str(exc)`、`repr(exc)` 和
  Python 堆栈；同时保留完整 `ServiceRequest`、用户原话、Capability Tool Call、嵌套
  arguments 与当前业务 Schema。这样才能直接比较“模型生成了什么”和“业务 Model 为什么
  拒绝”。
- Runtime 在唯一 `input_model` 校验边界记录 `WARNING`，包括：`request_id`、`service_id`、
  `capability_id`、`attempt_id`、`tool_call_id`、错误数量、`execution_started=false` 和上述
  完整诊断对象；完整对象使用多行缩进 JSON 输出，使用 `exc_info=true` 记录实际堆栈，不做
  长度截断。
- ServiceAgent 收到 `REPAIR_REQUIRED` 时再记录修正种类、修正轮次、Attempt、指纹、完整
  `ServiceRequest`、送给模型的完整消息历史、模型完整 `AIMessage`、原始 Tool arguments 和
  整个修正 payload，不再使用白名单投影。
- 返回给下一轮模型的 ToolMessage 明确要求：重新调用同一个 Capability Tool，提交完整
  arguments，按每项 `path/code/message/suggestion` 并结合 `rejected_arguments`、
  `pydantic_error_text` 和完整 `pydantic_errors` 修正；不得只提交局部补丁，也不得猜测
  Invocation、Run 或 Interaction ID。
- 该结果仍受既有 `max_input_repair_rounds`、总模型轮次、总 Tool 次数和相同指纹停滞检测
  约束；补充诊断不等于无限自动重试。
- 完整日志会包含客户档案、健康、收入、保单和用户原话。当前决策是不在代码中裁剪这些内容；
  运行部署需要通过 `debug.log` 文件权限、日志平台访问控制、保存期限和外发管理承担保护职责。

#### 返回给 ServiceAgent 的结构示例

以下只展示协议形状，实际字段路径由本次 Pydantic 校验生成：

```json
{
  "error_kind": "capability_input_validation",
  "phase": "input_validation",
  "execution_started": false,
  "retryable": true,
  "attempt_id": "...",
  "validation_error_count": 2,
  "reported_field_error_count": 2,
  "field_errors": [
    {
      "path": "command.response.answer.value.minimum_amount",
      "code": "field_required",
      "message": "必填字段缺失。",
      "suggestion": "请按当前 Tool Schema 补充该字段。"
    }
  ],
  "rejected_arguments": {
    "command": "这里保存模型第一次生成的完整业务参数"
  },
  "pydantic_error_text": "这里保存完整 ValidationError 正文",
  "pydantic_errors": [
    {
      "type": "missing",
      "loc": ["command", "response", "answer", "value", "minimum_amount"],
      "msg": "Field required",
      "input": {},
      "url": "https://errors.pydantic.dev/..."
    }
  ],
  "instruction": "重新调用同一个 Capability Tool并提交完整 arguments，逐项修正字段。"
}
```

这里的“调用方”是服务内部下一轮 `ServiceAgent`，不是 Lead Agent。Lead Agent 仍只传用户原话，
不会因为这一改动承担生成 `coverage_needs` 或 `premium_budget` 等结构化业务参数的职责。

#### 实际修改文件

```text
business/src/business_platform/services/models.py
business/src/business_platform/services/orchestration.py
business/src/business_platform/services/agent.py
AGENTS.md
business/README.md
business/docs/work-progress/INSURANCE_PLAN_LIVE_TEST_BUG_ANALYSIS_AND_FIX_HANDOFF.md
```

#### 已经完成

- 为 `ServiceFieldError` 增加必填 `suggestion`，没有保留缺少该字段的旧协议兼容分支；
- `_normalized_validation_fields()` 已将 Pydantic 错误映射为稳定、可操作的字段诊断，并按
  `path + code` 压缩重复的联合类型错误；这份归一化说明与原始错误同时保留；
- Runtime 已在 `normalize_input()` 失败且 Attempt 保存为 `REJECTED` 后写入完整结构化日志和
  实际异常堆栈；日志包含请求、用户原话、Tool Call、业务 arguments、Schema 和原始错误；
- `CapabilityRepairRequiredDispatch.payload` 已包含错误数量、归一化字段诊断、被拒绝的完整
  arguments、Pydantic 原始错误正文/明细和重建完整 arguments 的明确指令；
- `ServiceAgent` 已记录完整请求、送给模型的完整消息历史、完整 `AIMessage` 模型响应、原始
  Tool arguments、整个修正 payload 和当前修正轮次，并继续把完整 `REPAIR_REQUIRED`
  ToolMessage 交给下一模型轮；
- 本节点不再脱敏或裁剪客户业务数据；日志的访问、保存和外发风险由部署管理承担；
- 没有修改测试代码、数据库契约、LangChain、LangGraph 或 DeerFlow。

#### 还要做

- 本步骤已经用 `backend/.venv/bin/ruff check` 检查 `models.py`、`orchestration.py` 和
  `agent.py`，结果为 `All checks passed!`；
- 本步骤已经用 `backend/.venv/bin/ruff format --check` 检查同一组文件，结果为三个文件均已
  格式化；
- 本步骤已经执行 `git diff --check`，没有空白符或补丁格式错误；
- 按用户当前要求，本步骤没有运行测试或真实模型调用。以后再次运行真实测试时，应从
  `backend/debug.log` 同时看到 Runtime 拒绝日志、完整堆栈、用户原话、完整 Tool arguments、
  完整模型消息历史、完整 `AIMessage`、Schema、Pydantic 原始错误和 ServiceAgent 修正日志，
  并检查第二次 Tool Call 是否根据具体错误内容修正了嵌套业务参数。

### 步骤 8：补齐原生 Tool JSON 解析失败日志并重新执行七轮真实测试

状态：**已完成本轮诊断（2026-08-12；日志已补齐，三次正式复测均已归档）**

#### 本步骤为什么新增

步骤 7 增强的是“原生 Tool arguments 已经是合法 JSON，但嵌套业务对象没有通过 Pydantic
校验”的链路。2026-08-12 使用
`backend/.venv/bin/python` 重新执行七轮真实测试后，新的 Runtime 校验日志没有出现；第一处
失败提前发生在第三轮“创建客户档案”的原生 Tool JSON 解析阶段，因此必须补齐更靠前的
诊断边界。

本次正式测试的证据如下：

- transcript：
  `.deer-flow/live-tests/insurance-plan-conversation-live-insurance-plan-4d8fc6349c2542f7badec46d3156d4d8.json`；
- Python：`/Users/yucuigao/src/insurance_product_sales/backend/.venv/bin/python`；
- `backend/debug.log` 第 8685 行：客户档案 `ServiceAgent` 第一次模型请求返回 HTTP 200；
- 第 8686 行：紧接着的第二次模型请求返回 HTTP 400；
- 第 8687 行：外层只记录了 `BadRequestError`，错误编号为
  `907227ca-9f1a-4162-a0f3-d8a6fdeaa2a9`，没有任何 Capability Attempt，说明写操作尚未
  开始；
- 第三轮没有创建客户 `00003`，第四至第七轮的“客户档案不存在”都是连锁结果，不是新的
  保险预算或保额分配错误。

代码核对已经定位到第二次 HTTP 400 的确定性原因：`ServiceAgent` 在
`AIMessage.invalid_tool_calls` 分支把被拒绝的 `AIMessage` 原样追加到重试历史，后面接一条
普通 `HumanMessage`。LangChain 再次发送时，会把这条坏 `AIMessage` 序列化成带原生
`tool_calls` 的 assistant 消息；由于后面没有相同 `tool_call_id` 的 `ToolMessage`，Provider
会把整段消息历史判为不合法。仓库内 `WorkflowAgent` 的实现不会回放被拒绝的
`AIMessage`，而是复用原始可信消息并添加服务端修正指令；同一次测试中教学 Workflow 连续
两次生成无效 Tool JSON，第三次成功修正，已经形成直接对照证据。

#### 当前要做

1. 在 `ServiceAgent` 的 `invalid_tool_calls` 分支记录完整 `ServiceRequest`、送给模型的消息、
   完整 `AIMessage`、原始 `InvalidToolCall.args/error`、JSON 解码行列位置和全部 Tool Schema；
2. 在 `ServiceAgent` 模型调用异常边界记录 Provider 错误类型、正文、状态码、code、param、
   完整请求消息和 Tool Schema，但不输出认证请求头；
3. 不修改重试算法，不修改测试文件，也不修改 LangChain、LangGraph 或 DeerFlow；先保持本次
   错误能够原样重现，以取得第一份完整坏参数和 Provider 拒绝正文；
4. 使用相同 Python 和相同七轮测试再次执行，并把新的 transcript、日志范围、第一处失败、
   根因和后续修复建议补回本节。

#### 已经完成

- 已完成第一次正式联网复测和逐轮 transcript 核对；
- 已通过本地只读序列化实验确认：`InvalidToolCall` 会重新变成 assistant
  `tool_calls`，其后当前代码只发送普通 user 消息；
- 已确认 `CreateCustomerProfileInput` 的 Tool 业务 Schema 约 13,806 个字符、包含 18 个
  `$defs`，其中 `CoverageNeeds` 要求八个完整维度；这会提高一次性生成 Tool JSON 的难度，
  但它只是首次坏 JSON 的诱因，不是第二次 HTTP 400 的根因；
- 日志增强和第二次正式复测尚未完成。

#### 第二次正式复测结果

增加原生 Tool JSON 与 Provider 请求日志后，使用相同 Python 和相同七轮测试再次执行。模型
具有随机性，这一次没有复现上一轮客户档案 ServiceAgent 的坏 JSON，而是走到了更深的业务
校验和 Handler：

- transcript：
  `.deer-flow/live-tests/insurance-plan-conversation-live-insurance-plan-736bb9d379024af68295b6cc5439df95.json`；
- 执行耗时约 90.15 秒，测试仍在最终“平衡档保额分配表已经生成”断言处失败；
- 第一次客户档案 create Tool Call 是合法 JSON，但
  `profile.field_evidence.household_name/members/financial/policies/coverage_needs.source`
  都错误使用了 `model_inference`；`FactSource` 只允许 `user_explicit`、
  `authoritative_api` 和 `model_inference_confirmed`；
- Runtime 在 `backend/debug.log` 第 8779 行开始记录完整输入拒绝日志，创建了
  `REJECTED` Attempt `fd776440-cab9-4aff-8e05-4a277d5a100d`；第 10173 行开始的
  `ServiceAgent capability repair` 包含完整首次 Tool Call、五项错误和修正指令；
- 下一次模型请求返回 HTTP 200，说明新增错误内容已经真实交给模型，且模型修正后的参数通过
  Pydantic，进入第二个 Attempt `5874b1ef-81c4-4c03-a14f-897fac19aed3`；
- 第二次 Attempt 在 Handler 阶段抛出 `ValueError`，错误编号为
  `02f4d2a8-24bf-4603-9644-b8c7f7e29781`。原 Handler 异常日志只记录异常类型，没有
  `str(exc)`、入参或堆栈，暂时还不能只凭日志断言具体 ValueError；
- 代码静态核对显示最可能路径是：修正后的模型仍提交了非空 `field_evidence`，而
  `CustomerProfileMemoryModule._prepare_create_document()` 明确要求该字段只能由系统根据
  顶层事实生成，并会抛出
  `ValueError("field_evidence is maintained by CustomerProfileMemoryModule")`。这只是待下一
  份完整堆栈确认的高可信推断，不能冒充已由现有日志证明的事实。

因此已经确认步骤 7 的“把校验错误反馈给下一轮模型”功能正常工作；本轮失败不再是
`premium_budget` 区间，也不是错误反馈没有送达，而是客户档案 Tool Schema 暴露了一个
Handler 禁止调用方填写的系统维护字段，加上 Handler 异常日志仍不完整。当前已继续增强
Handler 失败日志，下一次正式测试将用于确认确切异常正文；仍不修改重试和业务执行逻辑。

#### 第三次正式复测结果

补齐 Handler 完整异常日志后又执行了一次同样的七轮测试：

- transcript：
  `.deer-flow/live-tests/insurance-plan-conversation-live-insurance-plan-610f189f37164eaa815d930732bad6ab.json`；
- 执行耗时约 50.41 秒；Python 仍是
  `/Users/yucuigao/src/insurance_product_sales/backend/.venv/bin/python`；
- 第三轮 Lead Agent 普通文本明确说“让我调用客户档案服务”，但消息中没有真正的
  `insurance_customer_profile_service` Tool Call；第四轮也只说“我将用户原话完整传入”，
  同样没有 Tool Call；
- 第五轮才第一次调用 `insurance_plan_service`。因为客户档案从未创建，它正确返回
  `no_existing_run`，后续继续返回客户 `00003` 不存在；
- 测试在“第三轮必须调用客户档案服务”的前置断言处失败，尚未走到最终保额分配断言；
- 本轮没有进入客户档案 Handler，因此刚补齐的 Handler 完整异常日志没有触发。这个结果
  证明 Lead Agent 仍可能把“准备调用 Tool”的普通推理文字直接作为本轮最终回答，是独立于
  ServiceAgent 参数修正链路的随机入口问题。

准备再运行一次以取得 Handler 完整堆栈时，真实模型调用被当前账户的使用额度限制拒绝，进程
没有启动，`debug.log` 也没有新增测试轮次。不得用其它网络入口绕过这一限制；后续如需动态
确认 Handler 异常正文，应在模型额度恢复后使用同一命令运行。

#### 本轮最终分层定位

本次“最终没有生成平衡档保额分配表”不是一个单点错误，而是下面三条互相独立、均可能在
客户档案创建阶段提前截断流程的路径。三次运行的模型输出不同，所以每次最先暴露的路径也
不同。

1. **原生 Tool JSON 偶发损坏，当前 ServiceAgent 修正历史又违反 Provider 协议。**
   第一份正式 transcript 对应的日志中，客户档案 ServiceAgent 首次请求为 HTTP 200，随后
   第二次请求直接为 HTTP 400。代码确认 `invalid_tool_calls` 分支把坏 `AIMessage` 原样放回
   历史，再追加普通 `HumanMessage`。LangChain 会把坏消息重新发送成带 `tool_calls` 的
   assistant 消息，但后面没有对应 `tool_call_id` 的 Tool 结果，所以消息历史不合法。这个
   问题与业务 Pydantic 字段无关，发生得更早。
2. **客户档案 create Tool 的公开 Schema、Prompt 和 Handler 对 `field_evidence` 的所有权
   互相冲突。**第二次运行中，模型第一次填了五个 `source=model_inference`，Pydantic 明确
   告知该枚举不合法；下一轮模型收到完整反馈后成功通过 Pydantic，随后 Handler 抛出
   `ValueError`。从确定性代码路径看，最高可信根因是修正后的非空 `field_evidence` 到达
   `CustomerProfileMemoryModule._prepare_create_document()`，而该方法明确只允许系统生成
   此字段并拒绝调用方提交。能够确定的契约矛盾包括：
   - `CreateCustomerProfileInput.profile` 直接使用 `CustomerProfile`，因此 Tool Schema 向
     模型公开了 `field_evidence`；
   - ServiceAgent Prompt 又要求模型为推断内容填写 `source=model_inference`；
   - `FactSource` 没有该枚举，只允许 `model_inference_confirmed`；
   - 即使模型按 Schema 改成 `model_inference_confirmed`，记忆模块仍拒绝任何非空
     `field_evidence`；
   - `execute_create()` 又无条件把整份档案标记为 `MemoryUpdateSource.USER_EXPLICIT`，但本次
     用户只明确说了 customer ID 和姓名，其余内容由模型自由发挥，来源语义也不真实。
3. **Lead Agent 可能只生成“准备调用”的普通文字，不产生 Tool Call。**第三次运行已经由
   transcript 直接证明。测试对此有前置断言，所以不会误把后续“客户不存在”当作保险方案
   自身成功或失败。

无论命中哪条路径，直接后果都一样：客户 `00003` 没有正式写入当前 owner 的主体记忆，保险
方案服务随后查不到客户，阶段 1 都无法启动，自然不可能推进到阶段 3 的平衡档保额分配。
因此“3 万至 10 万”的预算区间没有机会进入保险方案 Workflow，不是本轮故障原因。

#### 已落地的日志改动

- `business/src/business_platform/services/agent.py`：
  - `invalid_tool_calls` 分支完整记录 `ServiceRequest`、模型消息、完整 `AIMessage`、原始
    `args/error`、重新解析得到的行列位置和全部 Tool Schema；
  - Provider 调用异常完整记录异常正文、状态码、body、code、param、实际模型消息和 Tool
    Schema；不记录认证请求头；
- `business/src/business_platform/services/orchestration.py`：Handler 已开始后若抛异常，完整
  记录 `str/repr`、Python 堆栈、请求、Capability Tool Call、input Schema、Attempt、
  Invocation、Run 和已有执行结果；
- 没有修改测试文件、业务执行算法、数据库契约、LangChain、LangGraph 或 DeerFlow；
- 两个 Python 文件已经通过 `ruff check`、`ruff format --check` 和 `git diff --check`。

#### 后续修复优先级（本轮只定位，尚未实施）

1. `ServiceAgent` 协议修正应参考 `WorkflowAgent`：重试只复用原始可信消息并追加服务端修正
   指令，不得回放被拒绝的 `AIMessage`；同时保留本轮新增的完整日志。
2. 为 create 定义专用输入 Model，不把系统维护的 `field_evidence` 放进模型可写 Schema；由
   `CustomerProfileMemoryModule` 统一生成证据。不要用 Prompt 要求模型填写一个 Handler
   必然拒绝的字段。
3. 明确“用户允许模型自由发挥”的档案来源语义：模型补全内容不能由 `execute_create()`
   冒充 `USER_EXPLICIT` 直接写正式档案，应进入可审核的草稿或 Candidate；用户明确提供的
   customer ID、姓名与模型建议字段应有清楚边界。
4. 在不修改 DeerFlow 的前提下，单独处理 Lead Agent 的“只说要调用、实际零 Tool Call”
   入口问题；至少继续保留真实测试的逐轮 Tool 断言，不能只看自然语言中的“我将调用”。
5. 修复后先检查第三轮确实完成建档，再继续保险方案七轮测试。若第三轮失败，应立即报告
   第一处错误，避免让后四轮的“客户不存在”淹没根因。

### 步骤 9：完整记录损坏 Tool JSON，并收敛客户档案创建契约

状态：**已完成（2026-08-12；源码、文档和静态检查均已完成，未运行测试）**

#### 本步骤目的

真实测试已经证明仅记录 JSON 错误位置不足以判断根因。需要在错误发生时同时保存模型看到的
Prompt/消息、实际 Tool Schema、完整响应和损坏的原始 arguments，才能把下面几类问题分开：

- 模型或 Provider 没有正确生成/转义 JSON；
- Prompt 指示了错误字段；
- Tool description 表述含糊；
- Pydantic Schema 暴露了 Handler 禁止调用方填写的字段；
- LangChain Provider 适配器改变了原始 Tool Call。

客户档案第二次正式复测还确认 create 契约存在三方冲突：Prompt 提到
`source=model_inference`，`FactSource` 不接受该值，而 Handler 又拒绝模型填写任何
`field_evidence`。只改 Prompt 和 Tool description 不能从机器契约消除字段，模型仍能在
Schema 中看到并生成它。

#### 当前统一方案

1. `WorkflowAgent` 只在 `AIMessage.invalid_tool_calls` 失败分支写专用完整日志，字段包括：
   - `damaged_original_json`；
   - 原始 `InvalidToolCall` 和 LangChain adapter error；
   - `JSONDecodeError.msg/line/column/position`；
   - 本次送给模型的完整消息；
   - 完整 `AIMessage`；
   - 本次实际绑定的全部 Tool Schema。
2. `ServiceAgent` 的同类诊断增加同名 `damaged_original_json` 字段。原有日志已经包含完整
   `ServiceRequest`、模型消息、`AIMessage`、invalid Tool Call 和 Tool Schema，因此客户档案
   的疑似无效 Tool Call 再次发生时可以完整还原。
3. 完整坏参数只进诊断日志，不进入任务错误、持久化协议摘要或模型修正提示；下一轮模型仍
   只接收固定错误与位置，坏参数不会被修补后执行。
4. 新增 `CustomerProfileFacts`，包含客户业务正文和全部引用校验，但不包含系统维护的
   `field_evidence`；正式 `CustomerProfile` 继承该正文并增加审计字段。
5. `CreateCustomerProfileInput.profile` 改用 `CustomerProfileFacts`。Pydantic 以
   `extra="forbid"` 从机器层拒绝额外 `field_evidence`，执行器再构造空证据的
   `CustomerProfile`，交给 `CustomerProfileMemoryModule` 生成初始证据。
6. create Tool description 和 ServiceAgent Prompt 明确：create 不存在
   `field_evidence` 参数；`source=user_explicit/model_inference` 只属于 update 命令的顶层
   来源，不是 `field_evidence.source`。
7. 客户档案服务、全部 Capability 和 Prompt 直接提升到 V3；不增加 V2 解析、运行恢复、
   数据迁移或数据库兼容逻辑。

#### 已经做了什么

- 已修改 `workflows/agent.py` 和 `services/agent.py`，实现上述完整诊断字段；
- 已修改 `insurance/models.py`、`customer_profile_service.py` 和保险公开导出，完成
  `CustomerProfileFacts`、create V3 Schema、执行转换和 Prompt/description 收敛；
- 已同步根 `AGENTS.md`、保险 README、Workflow 两份现行技术指南和专项诊断进度文档；
- 没有修改 LangChain、LangGraph、DeerFlow、数据库 DDL 或测试文件。

#### 还要做什么

- 后续获得明确测试请求后，重新执行真实七轮对话；出现坏 JSON 时检查专用日志是否包含
  原始参数、完整模型消息、完整响应和 Tool Schema；
- 检查客户档案 create 的模型调用不再生成 `field_evidence`，且持久化后的正式
  `CustomerProfile` 由 `CustomerProfileMemoryModule` 自动带上该字段；
- 本轮不再有待落盘事项。

#### 静态检查结果

- `backend/.venv/bin/ruff check` 已检查本步骤修改的五个 Python 文件，结果为
  `All checks passed!`；
- `backend/.venv/bin/ruff format --check` 已确认五个 Python 文件格式正确；
- `git diff --check` 已通过；
- 源码检索确认 `CreateCustomerProfileInput.profile` 只引用 `CustomerProfileFacts`，而
  `field_evidence` 只定义在正式 `CustomerProfile`；
- 源码检索确认旧 Prompt V2 不再存在，服务版本、Capability 版本和 Prompt 均为 V3；
- 本轮没有修改 LangChain、LangGraph、DeerFlow、数据库 DDL 或现有测试文件，也没有运行
  测试及真实模型调用。`business/tests/test_insurance_plan_conversation_live.py` 在本轮开始前
  已经是待提交新增文件，本轮未编辑它。

### 旧的按 Bug 分步清单

以下旧步骤保留为各 Bug 的细化核对清单，但不再表示真实编码顺序。实施者必须按上面的步骤
0～6 推进，并在对应新步骤中同时满足下面的细节要求。

#### 旧步骤：拆分协议失败和真实执行失败

状态：**待实施**

要做：

- 在 `services.models` 中增加 `ServiceCapabilityAttemptStatus`、
  `ServiceExecutionPhase`、`ServiceSideEffectState`、`ServiceCapabilityAttempt`、
  `WorkflowCapabilityState` 和 `WorkflowCapabilityStateProbe`，并补齐公共导出；
- 在一次 Capability Tool Call 到达后创建持久化 Attempt。Attempt 只记录本次调用的阶段、
  执行是否开始、副作用进度、可否重试、参数指纹、字段路径和脱敏错误，不保存完整客户资料
  或完整参数；
- 为 `InMemoryServiceRepository` 和 SQL Repository 增加 Attempt 的创建、查询、CAS 保存、
  按 Run 查询最新未解决 Attempt 以及成功/失败原子提交接口；同一 Tool Call 重投只能命中
  同一条 Attempt；
- 按断代方案直接修改 `0001_business_schema.py`，增加
  `business_service_capability_attempts` 表、唯一约束和查询索引；不写迁移，不回填旧数据；
- 在 `_invoke_capability()` 建立执行前校验屏障：完整 Schema、Action、Interaction 目标、
  权限、Availability 和 Confirmation 检查必须早于租约、Handler 和长期状态写入；
- 执行前被拒绝时，将 Attempt 结束为 `REJECTED`，并明确记录
  `execution_started=false`、`side_effect_state=NOT_STARTED`；不得创建 Workflow Task、消费
  Interaction、覆盖 Run.input_data 或修改 Primary Run/Invocation；
- 用 `ServiceExecutionPhase` 显式推进输入校验、目标解析、权限、确认、租约、Run
  解析、Handler、Workflow 提交、服务状态提交和结果校验阶段；不能只凭异常类名或错误文本
  猜错误发生在哪一步；
- 已经绑定 `workflow_task_id` 的长期 Workflow Primary Run 不再作为“本次调用正在执行”的
  标志。本次执行状态由 Attempt 和租约表达，Primary Run 在 Handler 执行期间保留最近一次
  已确认的稳定 Workflow 投影；
- 为每个 `executor_kind=WORKFLOW` 且 `is_primary=true` 的 Capability 强制绑定只读
  `WorkflowCapabilityStateProbe`。Catalog 在装配期发现缺少 Probe 时直接拒绝服务定义；
- 正常返回后仍通过 Probe 读取真实 `TaskInstance`，再更新 Primary Run 和 Invocation。
  `run.status`、`run.output_data`、`run.error` 和 `completed_at` 都以真实 Task 为准；
- Handler 已经开始后若抛异常，先通过 Probe 重新读取 Task，再进行对账：Task 仍等待则保留
  长期 Run；Task 已推进则同步新状态且不重放旧命令；Task 真实 `FAILED` 时才把 Primary Run
  和 Invocation 归约为 `FAILED`；
- Task 或副作用结果无法确认时，将 Attempt 标为 `INDETERMINATE`、
  `side_effect_state=UNKNOWN`、`retryable=false`，保留长期 Run 的最后稳定状态；后续写操作
  必须先只读对账，不能由 ServiceAgent 自动重放；
- 保留普通一次性 Handler 的原有失败语义：其 Run 本身就是一次执行，Handler 确认失败时
  仍可进入 `FAILED`；不能为了保护长期 Workflow 而吞掉真正的一次性能力失败；
- 向 ServiceAgent 返回包含 `error_kind`、`phase`、`execution_started`、`retryable`、字段路径
  和脱敏摘要的结构化错误；Handler 一旦开始，无论失败还是结果不确定，都必须结束当前
  ServiceAgent 执行轮次；
- 在 Repository 能控制的范围内，原子提交 Attempt、Primary Run 和 ServiceInvocation；
  Workflow Repository 与服务 Repository 无法跨库原子提交时，必须依靠 Probe 对账，不能
  假设旧快照仍是真实状态；
- 按第 9.22 节逐项完成确定性验收，并使用全新数据库状态完成真实七轮验证。

不做：

- 不再保留“任意 `Exception` 都把 Primary Run/Invocation 标成 `FAILED`”的旧分支；
- 不把所有 Pydantic `ValidationError` 都当成模型协议错误，必须结合当前 phase 判断；
- 不在异常后用调用前的旧 Run/Task 快照覆盖并发 worker 已经提交的新状态；
- 不在 Handler 已经开始、Workflow 可能推进或外部结果未知时自动重试；
- 不把 `SUSPENDED`、`WAITING` 或 `FAILED` 当成 `INDETERMINATE` 的替代状态；
- 不自动修复旧代码已经标成 `FAILED` 的 Run/Invocation；
- 不增加旧 Attempt 推导、旧状态读取、数据库迁移、数据回填或其它代码和数据库兼容逻辑；
- 不修改 DeerFlow。

#### 旧步骤：关闭 ServiceAgent 自由文本成功出口

状态：**待实施**

要做：

- 删除 `ServiceAgent.run()` 中“无 Tool 但有文字时创建 `ServiceResponse`”的分支；
- 删除普通文字通过 `model_copy(update={"message": text})` 覆盖最后真实结果的分支；
- 将无 Tool、空 Tool、多个 Tool、损坏 Tool Call 统一纳入有界协议修正；普通文字不进入
  Lead Tool 结果，修正耗尽后 fail-closed；
- 所有 ServiceAgent 模型轮优先使用 `tool_choice="required"` 和
  `parallel_tool_calls=false`，同时保留运行时“恰好一个合法 Tool”校验，不依赖 Provider
  单独保证；
- 新增 `service_finish`：只能引用本次 ServiceAgent 调用中最后一个真实结果的 Tool Call
  ID，原样返回最后 Response，不允许覆盖 message/data/status；
- 新增 `service_no_action`：使用稳定原因枚举，明确 `execution_performed=false`，不得携带
  Capability Run/Workflow Task 执行证据或修改业务状态；
- 直接用必填 `CapabilityCompletionPolicy` 替换 `stop_agent_after_execution`，包含
  `RETURN_IMMEDIATELY` 和 `CONTINUE_UNTIL_EXPLICIT_FINISH`；
- 保险方案 Primary 以及当前 create/update/delete/accept/reject 等写能力配置为
  `RETURN_IMMEDIATELY`；客户档案 read 配置为
  `CONTINUE_UNTIL_EXPLICIT_FINISH`，支持确定性的 read → update；
- Catalog 在装配期拒绝缺少完成策略的 Capability，并强制 Workflow Primary、
  IRREVERSIBLE 和当前 WRITE 能力立即返回；
- 用 `last_executed_result` 和 `ServiceExecutionEvidence` 保存最后一个真实结果及 Tool、
  Capability、Invocation、Run、Task 来源；普通 `AIMessage.content` 永远不能修改它；
- 用判别式 `ServiceAgentOutcome` 替换旧 `ServiceAgentResult` 可选字段组合，分别表达真实执行、
  Input、Selection 和 No Action；
- 收紧对外结果，明确区分 `CAPABILITY_RESULT`、`INTERACTION_REQUIRED`、`NO_ACTION`、
  `INCOMPLETE` 和 `ERROR`；只有 `CAPABILITY_RESULT` 可以携带真实执行证据；
- 部分执行后出现普通文字时，保留已经完成的真实 Attempt/Run，将整个请求标为
  `INCOMPLETE`；不得把最后 read 当成 update 成功，也不得自动补做写操作；
- 增加脱敏结构化日志，记录 service/request/round、错误码、是否已有真实执行、最后 Tool
  ID、文字长度和哈希，不保存完整推理文本或敏感业务数据；
- 更新通用协议、ServiceAgent Prompt、保险方案服务、客户档案服务和相关 Capability 版本；
- 按第 10.22 节逐项完成确定性验收，再运行全新数据的真实七轮测试。

不做：

- 不允许 `latest_response is not None` 时继续用普通文字表示“整理完成”；多步骤完成只能调用
  `service_finish`；
- 不给 `service_finish` 增加可覆盖真实结果的自由 `message`；
- 不把 `service_no_action` 作为读取数据或声称写操作成功的捷径；
- 不只修改 Prompt 或只设置 `tool_choice="required"`；运行时必须强制协议；
- 不通过提高 `max_model_rounds` 接受更多普通文字；
- 不保留 `stop_agent_after_execution`、旧 `ServiceAgentResult`、旧 Response JSON 或普通文字
  出口的兼容解析；
- 不为旧 Receipt、旧运行或旧数据库结果做迁移、回填、双写或恢复；
- 不修改 DeerFlow。

#### 旧步骤：给目标错误增加明确处理结论

状态：**待实施**

要做：

- 删除 `ServiceCapabilityTargetPolicyError` 作为预期业务控制流的用法；系统实现故障继续抛
  非重试异常；
- 定义由 `kind` 判别的 `TargetPolicyDecision`：`RESOLVED`、
  `REPAIR_WITH_CANDIDATE`、`ASK_USER_TO_SELECT`、`ASK_USER_FOR_INPUT`、
  `RETURN_NO_ACTION`、`FAIL_NON_RETRYABLE`；
- 定义稳定 `TargetReasonCode`，覆盖目标字段冲突、Action 冲突、Interaction 不再 PENDING、
  Interaction 已解决、零 Run、多 Run、缺少主体、终态、状态不允许、范围不匹配、候选过期
  和修正停滞；程序不解析自然语言 message 决定分支；
- `RESOLVED` 保存目标以及 invocation/run/interaction revision 和状态指纹，只有该结论允许
  继续租约和 Handler；
- `REPAIR_WITH_CANDIDATE` 提供允许/禁止 Action、真实待答 ID、过滤后的候选和强类型
  `fallback`，只有此结论可以再次进入 ServiceAgent 模型；
- `ASK_USER_TO_SELECT` 至少包含两个经过 owner/scope/service/thread/版本过滤的 Invocation，
  Runtime 立即创建持久化 Selection，不再让模型写选择问题；
- `ASK_USER_FOR_INPUT` 明确 prompt 和缺少字段，Runtime 立即创建持久化 Input，不要求模型
  再调用一次 `service_request_user_input`；
- `RETURN_NO_ACTION` 转成 Bug 四的 No Action Outcome，明确
  `execution_performed=false`，可以展示真实当前状态但不能声称本轮重新执行；
- `FAIL_NON_RETRYABLE` 立即返回结构化 Error，不再调用模型，不自动 start，不创建空实例；
- 在 `ServiceAgentDefinition` 增加显式 `max_protocol_repair_rounds`、
  `max_input_repair_rounds` 和 `max_target_repair_rounds`，当前保险方案的目标修正上限设为 2；记录
  capability/action/reason/candidates/Interaction/arguments hash 修正指纹，重复指纹提前判定
  `TARGET_REPAIR_STALLED`；
- `model_selects_target=false` 且唯一目标可确定时由策略直接绑定，不让模型填写 ID；可信内部
  调用显式目标不匹配时非重试失败；
- 用户完成 Selection 或 Input 后重新读取 Repository 并重新运行 target policy，不直接执行
  等待期间可能已经过期的旧 Decision；
- `RESOLVED` 在取得租约后、Handler 前再次核对 revision/fingerprint；状态变化时只读刷新
  一次并重新决策，不把并发变化统一交给模型；
- Target 非执行结论按最终语义把当前 `ServiceCapabilityAttempt` 结束为 `DEFERRED`、
  `SUCCEEDED` 或 `REJECTED`；均为 `execution_started=false`、
  `side_effect_state=NOT_STARTED`，不修改长期 Run/Task；
- 为 `ServiceRoutingDecision` 增加 decision kind、reason code、state fingerprint、候选 ID 和
  修正次数审计字段；只保存脱敏摘要；
- 把保险方案 start/respond/status/interactions/advance/suspend/resume/cancel 的每种目标状态
  映射到明确 Decision；
- 更新通用协议、ServiceAgent Prompt、保险方案服务和 Capability 版本；直接修改基础 DDL，
  不迁移或回填旧 Decision；
- 按第 11.25 节逐项完成确定性验收，再运行全新数据的真实七轮测试。

不做：

- 不保留旧 `instruction/candidates/requires_user_selection` 异常和新 Decision 两套控制路径；
- 不把所有 Target 结果统一写成 `retryable=true`；
- 不允许零候选在 `status/interactions/advance` 之间循环；
- 不把“继续旧任务”静默改成 `start`；
- 不按最近更新时间猜测多候选目标；
- 不把 owner/scope/thread 或权限错误交给模型修正，也不公开越界候选；
- 不在修正停滞后继续耗尽通用 `max_model_rounds`；
- 不使用用户选择前保存的旧候选直接执行；
- 不把 Repository/代码异常包装成模型可修正 Target Decision；
- 不迁移、回填、双写或兼容读取旧 RoutingDecision/TargetPolicyError 数据；
- 不自动修复旧 FAILED 运行；
- 不修改 DeerFlow。

#### 旧步骤：关闭 ValidationError 穿透并补充结构化日志

状态：**待实施**

要做：

- 在 `business_platform.services` 增加 `ServiceErrorEnvelope`、`ServiceFieldError` 和稳定错误
  枚举；旧字符串错误协议直接删除，不新增只在相邻层包装、解包的异常类型；
- 增加统一 Pydantic 错误转换函数。调用方必须提供 `base_path`、phase、
  `execution_started` 和 `retryable`，不能由转换函数根据异常文字猜测；
- 普通字段路径完整保留；根级 `loc=()` 映射到业务 `base_path`，没有 `base_path` 时映射到
  `$`，绝不能过滤成空列表；
- ServiceAgent Capability 输入错误在 Handler 前转换为结构化 ToolMessage，只在独立、有限
  的输入修正预算内允许模型修正；重复错误指纹提前停止；
- 删除保险方案 Handler 对任意 `response` 字典的首次
  `WorkflowInteractionResponse.model_validate()`；由 Bug 二的强类型 Answer 在执行前完成
  确定性转换；
- 执行器的输出 Model 校验继续保留，但输出 `ValidationError` 归为
  `CAPABILITY_RESULT_VALIDATION`、`execution_started=true`、`retryable=false`，不得重放
  Handler；
- Runtime 根据 Attempt 和真实 Task 把错误归约为判别式 `ServiceResponse.ERROR` 或
  `INCOMPLETE`；长期 Primary Run 仍只投影真实 Workflow 状态；
- 业务 Adapter 为正常、等待、错误和结果不确定分别生成普通 `ToolMessage`；错误结果必须有
  `status="error"`、强类型 Artifact 和唯一 `error_id`；
- 业务 Adapter 捕获项目自有错误，并对仍然泄漏的原始 `ValidationError` 增加最后兜底：记录
  完整异常栈、返回不可自动重试的安全错误，绝不继续抛给 LangGraph `ToolNode`；
- 为真正的外层 Tool 参数校验配置业务 Tool 自己的 `handle_validation_error`，只处理
  `user_request` 等模型可填写字段；
- Receipt 保存稳定 Error/Incomplete 结果，同一 Lead Run 重复 Tool Call 不再次进入
  ServiceAgent 或业务 Capability；
- 记录 ServiceAgent Tool Call 的 Action、字段路径和目标摘要，以及 error/request/turn/
  service/capability/tool-call/attempt/invocation/run/task/interaction ID、phase、error kind、
  `execution_started` 和 `retryable`；
- 预期输入错误使用脱敏结构化摘要；未预期原始 `ValidationError` 使用统一的安全栈记录函数，
  只保留 traceback frame、异常类型和安全摘要，不能把原始异常字符串、完整客户档案、健康
  资料、用户原话或完整 Tool arguments 写入普通日志；服务边界 Pydantic Model 同时尽量配置
  `hide_input_in_errors=True`，但不能把该配置当成唯一保护；
- 提升服务、Capability、Prompt 和 Artifact 版本；直接使用清空后的新数据库和新协议；
- 按第 12.19 节逐项完成确定性验收。

不做：

- 不修改 `backend/packages/harness/deerflow/`、DeerFlow 图、Middleware 或 `ThreadState`；
- 不修改 `.venv` 中的 LangGraph、LangChain 或 Pydantic；
- 不把内部 `ValidationError` 简单改成 `ValueError` 后继续外抛；
- 不把错误作为普通成功字符串返回；
- 不把所有 `ValidationError` 统一视为可修正的模型输入错误；
- 不解析旧错误 JSON、旧 Artifact、旧 `ServiceResponse` 或旧异常字符串；
- 不新增增量 migration、旧数据回填、双写、旧任务恢复或其它代码和数据库兼容逻辑；直接
  修改基线 DDL。

#### 旧步骤：完成验证

状态：**待实施**

要做：

- 先做不调用真实模型的确定性边界验证；
- 再运行现有真实模型七轮测试；
- 是否新增或修改其它测试文件，以后续编码任务的用户授权为准；
- 逐轮向用户报告测试输入、输出、Tool 次数和状态变化。

## 15. 建议的验证清单

### 15.1 Tool 返回、Interaction 定位和同轮防重

- Adapter 只为每次 Tool Call 返回一条匹配 `tool_call_id` 的普通 `ToolMessage`；
- Adapter 不再额外创建等待 `AIMessage`，也不再返回 `Command(goto=END)`；
- `insurance_plan_service.return_direct` 保持 false，等待和完成结果都可以进入 Lead Model
  整理；
- `ToolMessage.content` 能让 Lead 清楚说明当前结果和唯一下一步；
- `ToolMessage.artifact` 保存本次刚展示的真实 Workflow Interaction ID，但该内容不发送给
  Lead Model；
- 下一用户轮次只从紧邻上一用户请求的受控服务 Tool 结果取得 Interaction ID；
- 跨过无关用户轮次、遇到其它服务 Tool、Artifact 损坏或多个目标歧义时，不得使用更早 ID；
- 服务层对 Artifact 中的 ID 完成 owner、scope、service、task、run、类型和 `PENDING`
  复核后才允许 respond；
- 同一 Lead Run 即使产生两次 `insurance_plan_service` Tool Call，也只允许一次 ServiceAgent
  和业务能力取得执行权；第二次只能重放、报告正在执行或明确拒绝冲突；
- 新的用户轮次会产生新的 `lead_turn_key`，可以合法继续同一 Workflow 或按用户意图启动
  另一个客户的新实例。

### 15.2 强类型契约

- Lead Tool 仍只接收用户原话，所有结构化参数由 ServiceAgent 生成；
- Provider Schema 显示 Action、Interaction kind 和 Input field 三层判别联合类型；
- `CoverageNeeds`、`AnnualPremiumBudget`、`ProfileConflictResolution` 和 Review 语义来自
  正式 Pydantic Model，不存在复制的手写 Schema；
- 非法 Review 外壳、错误 Interaction kind 和错误 InputRequest.path 在执行前被拒绝；
- 缺少 `candidate_revision` 时给出明确字段路径；
- 非法预算别名在 ServiceAgent 协议阶段被拒绝或有界修正，不进入 Handler；
- 正确预算规范化成 30000、100000、
  `includes_existing_policy_premiums=false`；
- 八维保障必须完整，每个维度的 gap 关系必须成立；
- 输入错误保持 `execution_started=false`，不创建任务、不消费 Interaction、不修改长期 Run；
- Handler 只恢复已经验证和规范化的强类型 JSON，不再解释三个任意业务 `dict`；
- 新版本不接受旧平铺结构、旧字段别名或旧 response 外壳，不迁移旧 arguments。

### 15.3 状态保护

- 缺少 Review 外壳、字段类型错误等模型协议错误只创建并结束一条 `REJECTED` Attempt，
  `execution_started=false`；Workflow 保持 `WAITING_REVIEW`，Interaction 保持 `PENDING`，
  Primary Run 保持 `WAITING`，Invocation 保持活动状态；
- 修正后的合法回答继续使用同一 task ID、run ID 和 interaction ID，不需要重建整个保险方案
  任务；
- 过期、跨 owner/scope 或不属于当前 Run 的 Interaction ID 在目标解析阶段被拒绝，不取得
  Handler 执行权，也不改变任何长期状态；
- Handler 在调用 Workflow 前异常时，Attempt 可以为 `FAILED`，但 Probe 确认真实 Task 仍在
  等待后，Primary Run 和 Invocation 不得被标成 `FAILED`；
- Workflow 已经消费回答并推进到新状态、随后服务状态保存失败时，Probe 能读到新 Task
  状态并同步稳定投影；旧 Interaction 不得再次提交，旧命令不得自动重放；
- 只有真实 `TaskInstance.status=FAILED` 才能把长期 Primary Run 和 Invocation 归约为
  `FAILED`，并且服务层错误信息来自 `TaskInstance.error`，而不是外层捕获到的任意异常文本；
- 普通一次性 Handler 确认执行失败时，其自身 Run 仍能进入 `FAILED`，不会因为长期 Workflow
  的保护规则而把真实失败伪装成等待；
- Task、外部操作或服务提交结果无法确定时，Attempt 进入 `INDETERMINATE`，长期 Run 保持
  最后稳定状态；所有后续 WRITE/IRREVERSIBLE 操作先做只读对账，不能自动重试；
- Attempt 按 owner、scope、service、invocation、run 隔离；同一 Tool Call 重投不会产生两条
  Attempt，不同客户和并行服务实例不会串线；
- `InMemoryServiceRepository` 与 SQL Repository 对 Attempt 状态、唯一键、CAS 和状态归约
  具有相同语义；Attempt 和日志都不保存完整敏感业务参数。

### 15.4 ServiceAgent 协议

- 第一轮只返回“我应该调用 respond”等普通文字时，不能创建或返回成功
  `ServiceResponse`，也不能修改 Invocation、Run、Task 或 Interaction；
- 普通文字、空响应、多个 Tool Call 和损坏 Tool Call 均进入有界协议修正；超过预算后明确
  失败，不把最后一段文字当成降级结果；
- 模型同时返回文字和一个合法 Tool Call 时，只执行 Tool，文字不覆盖 Handler 的正式
  message/data/status，也不进入 Lead ToolMessage；
- 模型用普通文字向用户提问时不能直接结束，必须调用 `service_request_user_input`，并由
  Runtime 建立可恢复、可定位的持久化 `ServiceInteraction`；
- `service_finish` 在没有真实先前结果时被拒绝，引用历史、错误或非最后 Tool Call ID 时被
  拒绝；成功时原样返回最后真实 Response，不创建新的 Capability Run；
- `service_no_action` 明确 `execution_performed=false`，不携带 Run/Task 执行证据，不修改
  持久化业务状态，也不能替代需要读取数据的 Capability；
- 保险方案 Primary 成功执行后按 `RETURN_IMMEDIATELY` 直接结束，不发生第二次 ServiceAgent
  模型调用；
- 客户档案 read 可以继续到 update 或 `service_finish`；read 后只说“下一步应该 update”时，
  update 不得被报告为完成，整个请求明确为 `INCOMPLETE`；
- create/update/delete/accept/reject 和其它 WRITE/IRREVERSIBLE 成功后立即返回，不给模型
  重复写的机会；
- `CAPABILITY_RESULT` 必须有真实 `ServiceExecutionEvidence`；
  `INTERACTION_REQUIRED` 必须有持久化 Interaction；`NO_ACTION`、`INCOMPLETE`、`ERROR` 不能
  走业务执行成功语义；
- Runtime 不再给没有执行证据的文字结果补入当前 Invocation ID 或状态；
- 候选为空不会循环到 `max_model_rounds`；多个实例时生成真实 Selection；一个实例时由
  target policy 确定性绑定，不让模型填写 ID；
- 断代后的代码不存在 `stop_agent_after_execution`、旧 `ServiceAgentResult`、普通文字结束
  分支、旧 Response 解析或双版本配置；
- 日志能定位 `text_without_control_tool`，但不保存完整模型推理文本和敏感业务数据。

### 15.5 Target Policy 结论

- 零候选且用户要求继续时，立即形成持久化 Input 或 `FAIL_NON_RETRYABLE`，不循环尝试
  status/interactions/advance，不静默 start，不创建空 Invocation/Run；
- 唯一候选由 target policy 直接绑定真实 Invocation/Run；模型不填写目标 ID，只有 Action 或
  Interaction 参数需要修正时才使用 `REPAIR_WITH_CANDIDATE`；
- 多候选立即形成持久化 Selection，候选已经过 owner/scope/service/thread/版本过滤，不按
  最近更新时间猜测；
- 用户完成 Selection 后重新读取候选并重新执行 target policy；过期候选不能直接取得执行权；
- 缺少 customer ID、是否新建等事实时形成持久化 Input，不依赖模型自行提出问题；
- Interaction 已解决或状态已经满足时返回 `RETURN_NO_ACTION`，明确
  `execution_performed=false`，不重复回答或写入；
- owner/scope/thread、权限和终态非法 Action 使用 `FAIL_NON_RETRYABLE`，立即结束且不泄露
  越界候选；
- 只有 `REPAIR_WITH_CANDIDATE` 进入下一模型轮，受 `max_target_repair_rounds` 限制；相同修正
  指纹重复时提前形成 `TARGET_REPAIR_STALLED`；
- 修正耗尽后按 Decision 预设的 Input 或 Fail fallback 结束，不落入通用
  `max_model_rounds`；
- `RESOLVED` 在租约内复核 invocation/run/interaction revision 和 state fingerprint；状态变化
  时只读刷新并重新决策；
- 预期非执行 Decision 将当前 Attempt 记为 `REJECTED`、`execution_started=false`、
  `side_effect_state=NOT_STARTED`，长期 Primary Run、Task 和 Workflow Interaction 不变；
- Repository、超时、错误返回类型和策略代码缺陷形成 `target_policy_internal_error`，不交给
  模型修正；
- RoutingDecision 保存 decision kind、reason code、候选指纹和修正次数，不保存完整客户资料
  或越界候选；
- 新代码不存在旧 TargetPolicyError 控制流、统一 `retryable=true`、旧 Decision 解析、兼容
  migration、数据回填或双写。

### 15.6 ValidationError 边界和非空错误

- ServiceAgent 输入校验失败时，错误在 Handler 前转换为结构化
  `ServiceErrorEnvelope`，`execution_started=false`；
- `WorkflowInteractionResponse.model_validate({})` 的根级 `loc=()` 映射到业务
  `base_path` 或 `$`，不能被过滤成空列表；
- 字段错误保留完整路径，例如 `command.premium_budget.minimum_amount`；
- 真正的 Lead Tool 外层参数错误由业务 Tool 的 `handle_validation_error` 处理，不进入
  VerticalServiceRuntime；
- Handler、Workflow 提交、结果校验或 Repository 阶段的 `ValidationError` 不得被写成
  `retryable=true` 的模型协议错误；
- Capability 输出校验错误为 `execution_started=true`、`retryable=false`，不自动重放
  Handler；
- Runtime 根据 Attempt 和实时 Task 把错误归约为 `ServiceResponse.ERROR` 或
  `INCOMPLETE`，不直接杀死长期 Primary Run；
- Adapter 为错误结果生成 `status="error"`、非空 content、强类型 Artifact 和唯一
  `error_id`；
- 原始 `ValidationError` 意外到达 Adapter 时，`debug.log` 记录完整异常栈，对外只返回脱敏
  错误，不再到达 LangGraph `ToolNode`；
- Lead Agent 不再看到正文为空的 `Error invoking tool ...` 模板，也不会被要求构造
  ServiceAgent 内部业务字段；
- 同一 Lead Run 重复调用时 Receipt 重放同一错误结果，不再次执行 ServiceAgent、Capability、
  Interaction 回答或外部写操作；
- 错误内容和日志不包含完整客户档案、健康资料、用户原话、原始 Pydantic input 或完整模型
  arguments；
- `backend/packages/harness/deerflow/`、DeerFlow 图和 Middleware、`.venv` 中第三方源码均无
  改动；
- 新代码和新数据库不存在旧错误 JSON、旧 Artifact、旧 `ServiceResponse`、migration、回填、
  双写或旧运行恢复逻辑。

### 15.7 真实七轮测试最终标准

```text
第一轮：教学任务启动
第二轮：教学要求提交
第三轮：客户档案创建
第四轮：保险方案启动并展示档案 Review
第五轮：只修改用户明确指定的两个档案字段，并展示新 Candidate
第六轮：接受新 Candidate，进入预算 Input
第七轮：提交 3-10 万预算且不含已有保单，返回保额分配 Review
```

最终 pytest 必须通过。正常情况下，Prompt 和清楚的 `ToolMessage.content` 仍应尽量让
transcript 中每轮只出现一次 `insurance_plan_service` Tool Call；但本次方案明确接受模型
偶尔再次发起 Tool Call，因此硬性正确性标准不能只看 Tool Call 数量，而必须同时检查：

- 同一 `lead_turn_key` 只创建一条有效 `ServiceRequestReceipt`；
- ServiceAgent 和业务 Capability 只真正执行一次；
- 不重复创建 ServiceInvocation、CapabilityRun 或 Workflow Task；
- 不重复回答同一个 Interaction，不发生第二次外部写入；
- 第二次 Tool Call 返回稳定重放、`running` 提示或指纹冲突，不再次推进状态机。

若继续保留“每轮 Tool Call 次数不得超过 1”的测试断言，应把它视为 Lead 模型行为质量的
回归指标，而不是业务幂等成立的唯一证据。接手者不得为了让该断言通过而删除入口防重。

## 16. 不应采用的修复方式

1. **不要只提高 `max_model_rounds` 或递归上限。**
   当前循环是在错误状态上继续猜，提高上限只会增加费用和失败记录。
2. **不要只修改 Prompt。**
   Prompt 可以帮助模型，但不能替代 Tool Schema、状态机和执行前校验。
3. **不要让 Interaction 查找跨过任意普通 AIMessage 向前搜索。**
   这会把新回答错误提交给旧问题。
4. **不要直接修改 `.venv` 中的 LangChain/LangGraph 源码。**
   应在业务 Adapter、服务入口、Repository 和异常边界内解决。
5. **不要不加分析地把 Tool 设成全局 `return_direct=True`。**
   除非同时决定由服务完整渲染所有最终结果。
6. **不要捕获所有 Handler 异常后自动让模型重试。**
   Handler 可能已经产生外部写入或不可逆操作。
7. **不要为了恢复本次内存测试而兼容或迁移旧运行。**
   本次测试数据随进程退出，修复目标是正确的新运行协议。
8. **不要在日志中记录完整客户健康、收入、保单等敏感大对象。**
   日志只需要字段路径、ID、状态和错误阶段。
9. **不要看见 Pydantic `ValidationError` 就统一判定为模型协议错误。**
   输入校验阶段的 `ValidationError` 才属于可修正协议错误；Handler 或提交阶段的同类异常
   可能是代码缺陷或结果不确定，必须结合 `ServiceExecutionPhase` 判断。
10. **不要在异常后恢复调用前保存的旧 Run/Task 快照。**
    Workflow 或另一个 worker 可能已经推进状态，必须重新读取真实 Task 并按 revision/CAS
    对账，不能用旧快照覆盖新结果。
11. **不要用现有 `WAITING`、`SUSPENDED` 或 `FAILED` 勉强表达结果不确定。**
    `INDETERMINATE` 属于本次 Attempt，不是长期业务终态；缺少这个独立状态会导致系统误重试
    或错误终结业务。
12. **不要自动修复旧代码已经错误标成 `FAILED` 的历史运行。**
    本次按断代方案只保证全新运行；不增加旧状态识别、恢复、数据库迁移或数据回填逻辑。
13. **不要在 `latest_response` 已存在时继续接受普通文本结束。**
    最后一个真实结果只能证明最后一个 Capability 完成，不能证明整个多步骤用户请求完成；
    必须通过 `service_finish` 或立即返回策略明确结束。
14. **不要只把 `tool_choice` 改成 `required` 就宣布修复完成。**
    Provider 约束只能降低发生概率，运行时仍必须拒绝无 Tool、多个 Tool、损坏 Tool 和未知
    Tool，且普通文字永远不能成为降级结果。
15. **不要让 `service_finish` 接受一段可以替换真实结果的自由 message。**
    它只能引用本次最后一个可信 Tool Call，并原样返回真实冻结 Response；否则只是把旧 Bug
    换了一个 Tool 名字继续保留。
16. **不要在部分执行后把最后一个成功 Tool 当成整个请求成功。**
    read 成功但 update 未执行时，必须明确为 `INCOMPLETE`；既不能回滚 read，也不能报告
    update 完成或自动补做写操作。
17. **不要为没有执行证据的文字 Response 补入选中实例的 ID 和状态。**
    Invocation 存在不等于本轮 Capability 已执行；只有强类型 `CAPABILITY_RESULT` 才能携带
    经核对的执行证据。
18. **不要把所有 TargetPolicy 拒绝统一写成 `retryable=true`。**
    零候选、多候选、缺少信息、状态已满足和安全禁止需要不同出口；只有明确的
    `REPAIR_WITH_CANDIDATE` 可以再次进入模型。
19. **不要继续用异常 message 和 `requires_user_selection` 布尔值承载完整控制流。**
    预期目标判断必须返回判别式 Decision 和稳定 reason code；自然语言只负责解释。
20. **不要把“继续旧任务但没有 Run”自动改成 `start`。**
    这会把恢复请求变成新任务创建；应要求用户补充或明确非重试失败。
21. **不要按最近更新时间、焦点或数组顺序猜多候选目标。**
    多候选必须形成持久化 Selection，用户选择后重新读取并复核目标。
22. **不要把越权目标作为候选交给模型或用户。**
    owner、scope、service、thread、版本和权限过滤必须早于 Decision；越界情况直接非重试
    失败，日志也不能泄露候选详情。
23. **不要让相同 Target 修正循环耗尽通用模型轮数。**
    使用独立修正预算和指纹检测；停滞后按预设 Input/Fail fallback 确定性结束。
24. **不要使用用户等待期间保存的旧候选直接执行。**
    Selection/Input 回答后以及取得执行租约后，都必须重新读取 revision/fingerprint 并重新
    决策。
25. **不要把 Repository、超时或策略代码缺陷包装成模型可修正错误。**
    这些属于 `target_policy_internal_error`，应明确失败并保持长期业务状态，不让模型重试。

## 17. 预计涉及的源码位置

以下是预计范围，不表示所有文件都必须修改；接手者实施前应再次核对当前代码。

### 明确不修改的 DeerFlow 文件

```text
backend/packages/harness/deerflow/agents/lead_agent/agent.py
backend/packages/harness/deerflow/agents/thread_state.py
backend/packages/harness/deerflow/agents/middlewares/
backend/app/gateway/extensions.py
```

这些文件仅作为宿主行为的阅读依据，不属于本 Bug 的修改范围。不得在这里增加等待
Middleware、修改固定边、扩展 `ThreadState` 或增加业务专用注册接口。

### 业务垂直服务 Adapter（不是 DeerFlow 框架）

```text
business/src/business_platform/integrations/deerflow/service_tools.py
business/src/business_platform/integrations/deerflow/tools.py
```

用途：删除等待 `AIMessage` 和 `Command(goto=END)`，返回普通 `ToolMessage`；定义和读取
受控 Artifact；生成 `lead_turn_key`；把普通完成与等待结果交给 Lead Agent 整理；把
`ServiceResponse.ERROR/INCOMPLETE` 转成 `status="error"`、内容非空并带强类型 Error
Artifact 的 Tool 结果；为意外泄漏的原始 `ValidationError` 或未知异常记录脱敏栈帧并生成
安全兜底结果；配置真正外层 Tool 参数专用的
`handle_validation_error`。这里是业务包的宿主适配层，不得因此修改 DeerFlow 框架文件。

### 服务请求模型、运行时和 Repository

```text
business/src/business_platform/services/models.py
business/src/business_platform/services/errors.py（若公共错误单独成模块）
business/src/business_platform/services/orchestration.py
business/src/business_platform/services/repository.py
business/src/business_platform/services/persistence.py
business/src/business_platform/services/__init__.py
business/src/business_platform/persistence/migrations/versions/0001_business_schema.py
```

用途：定义 `ServiceRequestReceipt`、`ServiceCapabilityAttempt`、`ServiceErrorEnvelope`、
`ServiceFieldError`、稳定错误枚举和 Pydantic 错误转换规则；增加 Receipt 的
claim/get/complete/fail 抽象，以及 Attempt 的创建、查询、CAS 保存、最新未解决查询和原子
结束接口；在 ServiceAgent 执行前取得同轮执行权；统一内存与 SQL 的防重、Attempt 和并发
语义；保存稳定响应；为 `ServiceRoutingDecision` 增加 Target Decision kind、reason code、
state fingerprint、候选 ID 和修正次数审计；按断代策略直接在基础 DDL 中增加或修改表、字段
与索引，不增加兼容迁移或旧数据回填。

### ServiceAgent

```text
business/src/business_platform/services/agent.py
business/src/business_platform/services/catalog.py
business/src/business_platform/services/models.py
business/src/business_platform/services/__init__.py
```

用途：删除普通文字创建/覆盖 `ServiceResponse` 的路径；增加 `service_finish` 和
`service_no_action`；使用 `last_executed_result` 保存真实执行证据；用判别式
`ServiceAgentOutcome` 替换旧可选字段结果；无 Tool 文本只允许有界修正，耗尽后 fail-closed；
定义六种 `TargetPolicyDecision`、`TargetReasonCode`、修正契约和
`max_target_repair_rounds`；只有 `REPAIR_WITH_CANDIDATE` 回到模型，Selection/Input/No
Action/Fail 确定性结束；记录脱敏结构化协议日志。Catalog 同时校验目标策略返回协议、
`CapabilityCompletionPolicy` 和 `WorkflowCapabilityStateProbe`，缺少或组合不合法时在
装配期拒绝。ServiceAgent 的输入校验错误必须映射根级和字段级路径，并在 Handler 前使用
独立预算有界修正；不得继续返回 `{"error": str(exc)}`，也不得让原始 `ValidationError`
进入 Runtime 或外层 Tool。

### 服务运行时

```text
business/src/business_platform/services/orchestration.py
business/src/business_platform/services/models.py
business/src/business_platform/services/execution.py
business/src/business_platform/services/catalog.py
```

用途：除步骤 1 的 Receipt 防重外，还要定义和持久化 Attempt、显式推进执行 phase、记录
本次副作用进度、建立执行前校验屏障、保护长期 Primary Run、在正常返回和异常后通过 Probe
读取真实 Task、按真实 Task 归约 Run/Invocation，并为 `INDETERMINATE` Attempt 增加写操作
闸门；同时按 `CAPABILITY_RESULT`、`INTERACTION_REQUIRED`、`NO_ACTION`、`INCOMPLETE`、
`ERROR` 处理 ServiceAgent Outcome，不给无执行证据结果补入 Invocation 信息；运行
`TargetPolicyDecision`，确定性创建 Selection/Input，记录 Target Decision，在租约下复核
revision/fingerprint，状态变化时只读刷新并重新决策。普通一次性 Handler 仍保留明确的执行
失败语义。与上一小节重复列出是因为同一文件会承载多个修复职责，实施时应分开记录实际
改动。Runtime 还要在仍掌握准确 phase 时把 Handler、Workflow 提交、输出校验和 Repository
错误转换为 `ServiceErrorEnvelope`，再结合 Attempt 和真实 Task 归约为 `ERROR` 或
`INCOMPLETE`；不能把原始 Pydantic 异常留给 Adapter 猜测是否已经执行。

### 保险方案 Capability

```text
business/src/business_platform/verticals/insurance/plan_service.py
business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py
business/src/business_platform/verticals/insurance/models.py
business/src/business_platform/workflows/models.py
```

用途：按第 8 节已经确认的完整方案实现 Action、Interaction kind 和 Input field 三层判别
联合类型；直接复用 `AnnualPremiumBudget`、`CoverageNeeds`、
`ProfileConflictResolution`、`ReviewDecision` 和 `ReviewResponse`；确定性构造
`WorkflowInteractionResponse`；核对实时 kind/path/revision；审计额外字段策略；提升服务、
Capability 和 Prompt 版本；为保险方案 Workflow Primary Capability 绑定只读
`WorkflowCapabilityStateProbe`，从真实 `TaskInstance` 生成稳定服务投影。这里不再存在
“必要时才采用联合类型”或“异常时直接沿用捕获异常归约长期状态”的选择项。同时把
`resolve_target()` 的每个预期 `raise ServiceCapabilityTargetPolicyError` 分支改成六种明确
Decision，为 start/respond/status/interactions/advance/suspend/resume/cancel 建立完整状态
映射；零候选不循环或静默 start，多候选不猜测，旧 Interaction 不重复提交。

### 客户档案 Capability

```text
business/src/business_platform/verticals/insurance/customer_profile_service.py
```

用途：更新 ServiceAgent Prompt 和服务/Capability 版本；create、update、delete、accept、
reject 明确使用 `RETURN_IMMEDIATELY`，read 使用
`CONTINUE_UNTIL_EXPLICIT_FINISH`。验证 read → update 正常组合、只读请求通过
`service_finish` 明确结束，以及 read 后普通文字不能伪装成 update 完成。

### 现有真实模型测试

```text
business/tests/test_insurance_plan_conversation_live.py
```

用途：最后验证完整七轮跨服务对话。当前文件已经逐轮打印并保存 transcript，不应添加自动
重试来掩盖重复 Tool Call。

## 18. 接手者开始编码前的检查清单

1. 阅读本文全部内容。
2. 阅读相关旧文档：
   `business/docs/work-progress/INSURANCE_PLAN_INTERACTION_TARGETING_FIX_PROGRESS.md`。
3. 查看 `git status --short`，保留已有未提交修改。
4. 从 transcript 核对第四轮和第五轮的完整消息顺序。
5. 从 `debug.log` 第 6792 行确认第一次 revise 已正确命中原 respond Run。
6. 从 `debug.log` 第 6819 行开始查看 `max_model_rounds` 完整异常栈。
7. 先实现步骤 1；确认实际 diff 不包含任何 DeerFlow 文件，也不要用 Prompt、
   `return_direct=True` 或提高轮数绕开。
8. 每完成一个实施步骤，立即更新本文第 14 节状态、实际修改文件和验证结果。
9. 未获得新的删除授权前，不删除数据库文件、任务记录或历史 transcript。
10. 实施步骤 3 前再次核对第 9.22 节：必须同时覆盖执行前拒绝、Handler 执行后异常、
    Workflow 已推进但服务提交失败、真实 Task 失败、一次性 Handler 失败和结果不确定六类
    状态；不能只修复本次出现的 Pydantic 错误分支。
11. 实施步骤 4 前再次核对第 10.22 节：必须同时验证零次执行、部分执行、Input、
    `service_finish`、`service_no_action`、立即返回策略和判别式 Response；不能只删除
    `message=text` 一行后停止。
12. 实施步骤 5 前再次核对第 11.25 节：必须覆盖零候选、唯一候选、多候选、缺少信息、
    No Action、非重试失败、修正停滞和候选并发过期；不能只把
    `requires_user_selection` 换成一个更大的枚举后仍统一重试。
13. 实施步骤 6 前再次核对第 12.19 节：必须覆盖根级和字段级输入错误、真正的外层 Tool
    参数错误、Handler 后输出错误、Workflow 提交后结果不确定、Adapter 原始异常兜底、
    Receipt 错误重放、脱敏日志和不修改 DeerFlow；不能只把空错误补成一句通用文字后停止。

## 19. 一句话结论

这次故障不是用户把预算说成区间造成的。真正问题是：Adapter 用
`AIMessage + Command(goto=END)` 对抗标准 `tools → model` 路径，导致 Lead 整理后最终回答与
Interaction 强绑定分离，而且同一 Lead Run 没有入口防重；随后任意 `dict` 让错误回答结构
进入 Handler，运行时又把模型协议错误误判成整个长期 Workflow 失败。后续修复必须按
“标准 ToolMessage + Artifact + 同轮防重 → 强类型契约 → 失败状态分层 → ServiceAgent
出口 → 日志与验证”的顺序处理。其中失败状态分层的关键是：用持久化
`ServiceCapabilityAttempt` 记录一次调用，用真实 `TaskInstance` 决定长期 Primary Run；
ServiceAgent 出口的关键是：普通文字永远不生成或覆盖业务结果，成功必须来自带执行证据的
真实 Tool，通过 `service_finish` 或 `RETURN_IMMEDIATELY` 明确结束；目标策略的关键是：每次
目标判断必须在执行、修正、选择、补充、无操作和停止失败之间返回一个机器可执行的
Decision，只有明确可修正的情况才回到模型；错误边界的关键是：内部
`ValidationError` 必须在仍掌握业务 phase 的代码层转换为 `ServiceErrorEnvelope`，根级错误
不能丢失，业务 Adapter 必须保证原始异常不再到达 LangGraph `ToolNode`。全程不修改
DeerFlow，也不为旧代码或旧数据库增加兼容路径。

## 20. 本次 `calculate-premiums` Tool 合同收缩与最小 JSON 示例修复（2026-08-15）

### 20.1 修复目的

真实日志 `backend/debug.log` 的 14818、14822、14826 行显示，保费计算节点连续三次没有
形成可以交给 Handler 的合法 Tool 参数：

1. 第一次参数的 JSON 可以解析，但模型把 `recommendation_reason` 和
   `budget_adjustment_summary` 放到了 `skill_input.plan` 内，触发 `extra_forbidden`；
2. 第二次参数在根对象结束后又追加字段，触发 `Extra data`；
3. 第三次参数多出一个结束大括号，仍触发 `Extra data`。

这说明旧合同让模型一次填写了过多说明性字段和嵌套层级。修复目标不是放宽校验，而是让
模型只生成 Handler 真正需要的产品事实，并用一个与当前 Schema 完全一致的最小示例说明
每一层的位置。这样可以同时降低输出长度、字段放错层级的概率和修正时重新生成的内容量。

### 20.2 本次实施范围

只修改以下业务文件，不修改 DeerFlow、LangChain、LangGraph、Gateway 或测试：

```text
business/src/business_platform/verticals/insurance/plan_recommendation/workflow.py
business/docs/work-progress/INSURANCE_PLAN_LIVE_TEST_BUG_ANALYSIS_AND_FIX_HANDOFF.md
```

本次没有修改数据库 DDL，也没有增加迁移或旧数据转换。输入合同发生断代变化，因此保险
方案 Workflow 和 Skill 版本从 `9` 直接提升到 `10`；旧运行中的任务不保证恢复，符合项目
“不做代码和数据库前后版本兼容”的约定。

### 20.3 已完成步骤

#### 步骤 1：收窄 `PremiumCalculationDraft`

已完成。当前 LLM 输入只保留：

- `plan.products`；
- 每项产品的 `insurer`、`product_name`、`product_category`；
- `insured_member_id` 和 `allocation_line_ids`；
- `insured_amount`、`first_year_premium`、`renewal_annual_premium`；
- `payment_term_years` 和 `coverage_term`。

以下字段已从模型输入中删除：

- `plan_label`、`tier`；
- `recommendation_reason`、`budget_adjustment_summary`；
- `price_comparison_notes`、`long_term_affordability_analysis`；
- 每项产品的 `product_role`、`pricing_basis`。

这些字段不是客户或依赖输出中的新事实，可以由 Handler 根据已确认快照、分配行、产品和
保费确定性生成。正式结果 Model 仍保留这些展示字段，因此下游 Review 和最终报告的结果
结构没有被删掉；变化只发生在模型填写的输入边界。

#### 步骤 2：把派生字段的所有权移到 Handler

已完成。`_premium_calculation_handler` 现在：

- 固定写入唯一档位 `平衡档` / `CoverageTier.BALANCED`；
- 根据产品数量生成价格比较说明；
- 根据预算比较结果生成长期负担分析和预算摘要；
- 根据已经校验的分配行生成 `product_role`；
- 使用固定文字说明生成 `pricing_basis`；
- 继续由 Python 计算首年保费、续期保费、缴费期总额、预算状态、收入比例和
  `validation_warnings`。

这样每个派生字段只有一个来源，模型不再需要为同一事实同时填写“产品内说明”和“方案外
摘要”。未知成员、未知分配行、负金额和不安全引用的硬校验仍保持不变；预算超限仍是
`validation_warnings`，不会因为本次收缩而改变原有业务语义。

#### 步骤 3：补充最小合法 JSON 示例

已完成。新增 `_PREMIUM_CALCULATION_MINIMAL_JSON_EXAMPLE`，并同时放入：

- 保费 Skill 的 `description`，即模型实际看到的 Tool description；
- pricing Subworkflow 的 `WorkflowAgentDefinition.system_prompt`；
- `calculate-premiums` 步骤描述，即当前步骤输入 Prompt。

示例明确展示以下层级：

```text
Tool 参数根
├── action = execute
├── skill_input
│   └── plan
│       └── products
└── decision_reason
```

示例还明确说明：

- `recommendation_reason`、`budget_adjustment_summary`、`price_comparison_notes`、
  `long_term_affordability_analysis`、`product_role` 和 `pricing_basis` 不允许添加；
- `insured_member_id` 和 `allocation_line_ids` 必须逐字取自当前依赖输出；
- 示例中的 `M001` 和 `line-id-from-dependency-output` 是位置示意，不能原样提交。

示例不是 Runtime 安全边界。真实执行仍然先经过 JSON 解析、公共 Workflow Tool 外壳校验、
`PremiumCalculationDraft` 完整 Pydantic 校验、目标状态检查和 Handler 输入校验。

#### 步骤 4：提升版本并同步中文注释

已完成。`PLAN_RECOMMENDATION_TASK_VERSION`、`PLAN_RECOMMENDATION_SKILL_VERSION` 和两份
Workflow Agent 的 `prompt_version` 已提升到 `10`。相关 Model、Handler 和版本常量均补充了
中文注释，说明：

- 为什么模型只生成必要事实；
- 为什么姓名、档位、说明和合计必须由 Handler 生成；
- 为什么不能把旧输入字段继续塞回新合同；
- 为什么版本变化采用断代而不是兼容解析。

### 20.4 尚未完成的验证

本次按用户要求没有添加、修改或运行测试。代码层目前只做了静态检查准备，尚需在清理后的
新数据库和真实 Provider 环境中验证：

1. `calculate-premiums` 首次 Tool Call 是否更常直接通过 JSON 解析和 Pydantic 校验；
2. 模型输出是否明显减少，尤其是不再出现多余说明字段；
3. 产品字段仍能逐项展示在阶段 4 Review 中；
4. Handler 生成的价格比较、长期负担、产品作用和预算摘要内容是否完整；
5. 产品覆盖警告、预算超限警告和未知 ID 硬失败语义是否保持不变；
6. 如果仍然出现 JSON 损坏，日志中的 `raw_arguments_text`、实际 Tool Schema 和模型消息
   是否足以区分 Provider 输出截断与其它协议问题。

接手者进行动态验证时，不要把旧版本 `v9` 的持久化任务拿来恢复；应使用新数据库或新任务
运行 `v10`。验证结束后，把首次成功率、输出长度、修正次数和新的失败现场追加到本节，
并在必要时再更新 `TOOL_CALL_RELIABILITY_GUIDE.md` 的通用规则。

### 20.5 当前结论

本次修复已经落实两个指定方向：**缩小模型输入合同**，以及在 **Prompt 和 Tool description
中加入精确的最小合法 JSON 示例**。没有通过放宽 `extra="forbid"`、增加重试次数、修改
LangGraph/DeerFlow 或恢复旧参数兼容来掩盖问题。动态验证前，不能声称模型一定不会再生成
损坏 JSON；但从合同设计上，第一次故障中的错误说明字段已经不再存在，且模型需要生成的
内容和 JSON 层级都明显减少。

## 21. Workflow 级 Review 的 `step_id=null` 被错误拒绝（2026-08-15）

### 21.1 现象和日志证据

用户在保费计算步骤的 Tool JSON 修复后再次回复“接受”。日志
`backend/debug.log` 的 15128～15144 行显示：

1. ServiceAgent 正确选择了唯一的
   `service_insurance_plan_recommendation_primary`，参数是
   `command.action=respond`，并使用了真实 `interaction_id`、`kind=review`、
   `decision=accept` 和 `candidate_revision=1`；这一步没有重复 Tool Call，也没有坏的
   Tool JSON。
2. Service Runtime 正确解析了主体 00001、真实 Service Invocation 和 Primary Run。
3. `calculate-premiums` 的 WorkflowAgent 已经成功生成唯一、可解析的 v10 Tool Call，
   因此前一轮“多余数据/多一个大括号”的协议错误在这次不再是根因。
4. Workflow 已经提交并产生副作用，日志记录
   `side_effect_state=committed`，随后服务在组装对外结果时抛出：

   ```text
   1 validation error for PlanReviewInteractionView
   step_id
   Input should be a valid string [type=string_type, input_value=None, input_type=NoneType]
   ```

5. 同一个异常又出现在只读 `workflow_probe_could_not_reconcile_execution` 日志中。Adapter
   最后只能返回“业务能力已经开始，但没有形成可安全重放的成功结论”，并把 Service Run
   留在 `waiting`。这会让用户误以为接受动作失败，实际上 Workflow 可能已经推进到新的
   待答状态。

### 21.2 根本原因（通俗解释）

公共 `WorkflowInteraction` 允许 `step_id` 为空。它不是遗漏，而是 Workflow Convergence
的正式设计：

- Node 级 Input、Selection、Confirmation 和 Review 属于某个普通步骤，所以有
  `step_id`；
- Workflow 级 Review 属于完整 Workflow 的 Supervisor，没有一个真实 Node 可以填写；
- Workflow Candidate 被接受后产生的 Workflow 级 Confirmation 也属于 Supervisor，同样
  没有普通步骤。

Workflow 层用 `loop_scope` 区分两种循环范围：`node` 表示重新执行当前 Node，`workflow`
表示创建/推进完整 Workflow Run。公共模型已经校验：Workflow Review 必须是
`loop_scope=workflow` 且 `step_id=null`；Node Review 必须是 `loop_scope=node` 且有
`step_id`。

保险方案服务自己的展示模型却把所有交互都继承到同一个必填字段：

```python
class _PlanInteractionViewBase(...):
    step_id: str
```

因此 Workflow Engine 创建合法的 Workflow Review 后，`_task_output()` 在把真实交互转换
成 `PlanReviewInteractionView` 时才失败。这个错误不在 LLM 输入、保费算法或用户的 Review
回答里，而在“公共 Workflow 交互 → 保险方案服务输出”这一层的契约不一致。

### 21.3 修复目标和边界

修复要让合法的 Workflow 级交互能够被 ServiceAgent 和 Lead Agent 看到，同时继续保护：

- `task_id`、`interaction_id` 必须是持久化真实值；
- `step_id` 为空只能表示 Supervisor 级交互，不能让模型随意填写；
- Review 必须带 `loop_scope`，Node/Workflow 的 `step_id` 组合必须匹配；
- Service Runtime 在真正 `respond` 前，仍要重新读取当前 `PENDING` Interaction，不能把输出
  快照当成执行授权；
- 不修改 DeerFlow、LangChain、LangGraph、Lead Agent 固定图或 Middleware；
- 不解析旧版本输出、不为旧运行添加兼容分支、不做数据库迁移。由于模型可见输出合同发生
  断代变化，保险方案服务和 Primary Capability 版本直接提升到 v6。

### 21.4 已实施的代码修改

文件：

```text
business/src/business_platform/verticals/insurance/plan_service.py
```

#### 步骤 1：引入公共 `LoopScope`

从 `business_platform.workflows` 导入原有的 `LoopScope`，不在保险领域重复定义一份枚举。
这样输出使用的范围值与 `WorkflowInteraction`、Loop Engine 和 Repository 完全一致。

#### 步骤 2：重构保险方案交互输出模型

原先所有交互共用一个必填 `step_id: str`。现在按交互语义拆成三种边界：

- `_PlanStepInteractionViewBase`：给 Input 和 Selection 使用，要求非空 `step_id`，并把
  `loop_scope` 固定为 `null`；
- `PlanConfirmationInteractionView`：同时接受 Node Confirmation（`step_id` 非空、
  `loop_scope=null`）和 Workflow Confirmation（`step_id=null`、`loop_scope=workflow`），
  并用 `model_validator` 拒绝其它组合；
- `PlanReviewInteractionView`：要求 `loop_scope`，并用 `model_validator` 强制 Node Review
  使用 `step_id + node`、Workflow Review 使用 `null + workflow`。

这不是放宽校验。相反，原先把合法 Workflow 交互误判成非法，现在改成了直接表达公共
模型真实允许的两种形态；不匹配的 Node/Workflow 组合仍在输出模型边界失败。

#### 步骤 3：在 `_interaction_payload()` 传递 `loop_scope`

真实 `WorkflowInteraction.loop_scope` 现在随 `task_id`、`interaction_id` 和 `step_id` 一起
进入 `PlanInteractionView`。因此 ServiceAgent 能明确知道某条 Review 是修改当前 Node，还是
等待完整 Workflow 的 Candidate 审核；同时 Workflow 级 Review 的 `step_id=null` 不会被
强行替换成伪造的结果步骤。

#### 步骤 4：提升保险方案服务合同版本

以下常量从 v5 提升到 v6：

- `INSURANCE_PLAN_SERVICE_VERSION`；
- `INSURANCE_PLAN_PRIMARY_CAPABILITY_VERSION`；
- `INSURANCE_PLAN_TARGET_POLICY` 的版本标识。

这是断代变更，不提供 v5 输入/输出别名，也不尝试恢复已经持久化的旧 Service Run。保险
方案 Workflow/Skill 的 v10 版本保持不变，因为本次没有改变 `calculate-premiums` 的输入
字段。

### 21.5 受影响的运行路径

修复后，用户接受 Workflow 级保额分配或保费 Candidate 时，路径变为：

```text
用户回复 accept
  ↓
ServiceAgent 生成 respond Tool Call
  ↓
TargetPolicy 复核真实 Primary Run 与 PENDING interaction
  ↓
Workflow Engine 消费 Review
  ↓
_task_output() 读取新的 Workflow/Node pending interactions
  ├─ Node Review: step_id="...", loop_scope="node"
  ├─ Workflow Review: step_id=null, loop_scope="workflow"
  ├─ Node Confirmation: step_id="...", loop_scope=null
  └─ Workflow Confirmation: step_id=null, loop_scope="workflow"
  ↓
PlanRecommendationCapabilityOutput 通过校验并回传 ToolMessage
```

如果 Workflow 已经推进但结果投影仍有其它错误，已有的只读
`probe_workflow_state` 会继续尝试从真实 Task 对账；本次修复只消除已定位的
`PlanReviewInteractionView.step_id` 类型错误，不把其它 Handler/Repository 异常变成可自动
重放的成功。

### 21.6 已完成步骤

- [x] 对照 15128～15144 行日志定位到结果投影而非 LLM Tool JSON。
- [x] 核对 `WorkflowInteraction`、`LoopScope`、`replace_loop_review_interaction` 和
  `replace_workflow_confirmation_interaction` 的公共语义。
- [x] 允许 Workflow Review 使用 `step_id=null`，并在服务输出中增加 `loop_scope`。
- [x] 为 Node/Workflow Review 和 Confirmation 增加组合校验和中文注释。
- [x] 提升保险方案服务/Capability/TargetPolicy 到 v6，采用断代方案。
- [x] 检查动态输入 Schema、待答 ID 快照和状态指纹：它们继续使用真实
  `interaction_id`，不会跨历史轮次搜索旧交互；`output.model_dump(mode="json")` 会自然
  保存新的 `step_id=null` 与 `loop_scope`。

### 21.7 尚未完成的验证

按当前任务要求，本轮没有添加、修改或运行测试。后续动态验证应使用新数据库和新 v6 服务
运行至少观察：

1. 保额分配 Workflow Review（`loop_scope=workflow`）能否正常展示并接受；
2. 定价 Workflow Review（`loop_scope=workflow`）接受后能否继续到下一个步骤；
3. Node 级 Review 仍输出非空 `step_id` 和 `loop_scope=node`；
4. Workflow/Node Confirmation 两种组合均能通过输出校验；
5. `workflow_probe_could_not_reconcile_execution` 不再因为
   `PlanReviewInteractionView.step_id` 抛出异常；
6. Service Run 的 `pending_interaction_ids`、Continuation 和最终产品分配表仍来自真实
   Workflow 状态，而不是被展示模型的旧快照覆盖。

如果动态验证仍失败，应先查看完整 JSON 日志中的 `workflow_task_id`、`interaction_id`、
`interaction_kind`、`loop_scope`、`step_id`、`side_effect_state` 和异常堆栈，再判断是新的
输出投影问题、Workflow 真实失败，还是服务提交后的不确定状态。不要通过把 `step_id` 随意
填成结果步骤、增加 Lead Agent 重试或修改框架固定图来绕过。
