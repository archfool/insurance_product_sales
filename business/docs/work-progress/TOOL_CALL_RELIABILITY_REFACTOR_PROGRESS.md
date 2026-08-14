# Tool 调用可靠性全量优化：工作进度与交接文档

| 项目 | 内容 |
| --- | --- |
| 当前状态 | 第二轮早期方案复核与补漏已完成；按用户要求未运行测试、Python、编译、lint 或格式化工具 |
| 开始日期 | 2026-08-12 |
| 工作目录 | `/Users/yucuigao/src/insurance_product_sales` |
| 代码范围 | `business/src/business_platform` |
| 开发规范 | `business/docs/development-standards/TOOL_CALL_RELIABILITY_GUIDE.md` |
| 测试约束 | 本轮不添加、不修改测试代码，也不运行测试 |
| 兼容约束 | 不做代码前后版本兼容，不做数据库前后版本兼容 |
| 框架边界 | 不修改 DeerFlow、LangChain、LangGraph 的代码 |

## 1. 这项工作的目的

本轮工作不是只修某一个保险方案 Tool，而是把已经在真实对话故障中验证有效的 Tool
调用规则，落实到 `business/src` 内所有仍在使用的、由 LLM 选择 Tool、生成参数或消费结果
的调用链上。

完成后应当达到下面几个目标：

1. 模型看到的 Tool Schema、运行时使用的 Pydantic Model、Handler 接收的对象来自同一个
   类型化合同，不再靠无约束 `dict` 和 Prompt 约定字段。
2. Tool 参数校验失败时，模型能收到明确的字段路径、错误原因、修改动作和最小正确示例，
   同时不会把一条不合法的 Tool Call 原样塞回下一次模型历史，造成消息协议错误。
3. 受控的 `interaction_id`、Run、Continuation、版本号和来源信息由系统绑定并复核，不能
   因为搜索到历史中的旧 ID 而回答错误任务。
4. 成功结果必须来自真实 Tool 执行以及类型化输出，普通推理文本不能冒充成功。
5. Workflow Tool、AI Evaluator、垂直服务 Capability 使用同一套可靠性原则：封闭 Schema、
   有界修正、执行前校验、执行后不自动重放、完整诊断日志。
6. 新发现且具有通用价值的规则要同步补充到
   `TOOL_CALL_RELIABILITY_GUIDE.md`，让后续开发者在写代码前就能避开同类问题。

## 2. 已确认的范围和不做事项

### 2.1 本轮需要修改

- `ServiceAgent` 的不合法 Tool Call 修正历史。
- DeerFlow 业务 Adapter 的 Continuation 解析和失败关闭行为。
- 客户档案垂直服务的模型输入、资料来源、版本和嵌套 Model 约束。
- `tutorial_guidance_task`：从直接挂给 Lead Agent 的旧式扁平 Tool，迁移到统一的垂直
  服务入口，由该服务的 `ServiceAgent` 选择类型化 Capability。
- `WorkflowAgent` 的公共 Tool 外壳、修正反馈、Router/Subworkflow Tool 调用和模型侧历史
  投影。
- `SkillDefinition` 的正式输出合同和 Candidate 提交前校验。
- `AIEvaluator` 的模型输入边界、评价合同、修正反馈和日志。
- 仍在使用的保险业务 Workflow Tool 中无约束或由模型重复填写的字段。
- 服务和 Workflow Catalog 的启动期 Tool 合同审计。
- Tool 调用可靠性开发指南，以及与本轮架构直接相关的说明文档和公开导出。

### 2.2 明确不修改

- `insurance_coverage_review` 已经没有产品入口。它的代码保留用于历史阅读，但本轮及后续
  常规 Tool 可靠性优化不再把它当作待维护入口；只有删除历史模块或处理安全问题时才另行
  决定。这个结论还要写入开发指南或相邻模块说明，避免后续开发者重复投入。
- 不把“更新保费预算”等具体业务节点擅自改成随时任务。
- 不修改现有测试文件，不新增测试，不运行测试。
- 不修改 `backend/packages/harness`、DeerFlow 图、LangChain 或 LangGraph。
- 不增加旧字段别名、旧消息转换器、旧数据库迁移或双轨读取逻辑。
- 不清理、回滚或重排本轮开始前已经存在的约 1.7 万行待提交改动。

## 3. 设计方案

### 3.1 ServiceAgent 修正历史

当前风险不是“报错不够长”这么简单，而是某些失败分支会把模型刚生成的不合法
`AIMessage` 原样加入下一轮消息：

- 多个 Tool Call 会留下若干个没有对应 `ToolMessage` 的悬空调用；
- `invalid_tool_calls` 可能包含 Provider 无法解析的 JSON，不能再作为合法 assistant Tool
  Call 回放；
- 缺失 Tool Call ID 时，系统既不能伪造一个可信 ID，也不能生成无法对应的 ToolMessage。

因此要增加统一的“修正历史投影”逻辑：

1. 零个 Tool Call 或 Provider 报告 `invalid_tool_calls`：保留之前的可信消息，只追加一条
   面向模型的修正说明，不回放被拒绝的 `AIMessage`。
2. 恰好一个、带真实 ID 的 Tool Call，但公共外壳或完整 `input_model` 校验失败：可以回放
   该 `AIMessage`，随后追加同一 ID 的错误 `ToolMessage`，让消息协议闭合。
3. 多个带 ID 的 Tool Call：如果需要回放，就必须为每个 ID 都生成错误 `ToolMessage`；更
   简单且更稳妥的默认做法是只在审计日志中保留原响应，模型侧不回放整条非法响应，追加
   一条要求“下一轮只生成一个 Tool Call”的修正说明。
4. 缺失 ID、ID 重复或结构不可信：模型侧不回放，日志仍保存完整原响应和原始 arguments。
5. 修正次数按语义化错误指纹计数，不能只按每轮略有差异的自然语言判断是否有进展。

### 3.2 Continuation 严格分流

Continuation 解析不能继续用 `Continuation | None` 同时表达“没有”和“有但已损坏”。改为
三态结果：

- `ABSENT`：紧邻上一用户轮次没有本服务的受控 ToolMessage，可以作为新请求处理；
- `FOUND`：找到且完整校验通过，可以作为回答现有 Interaction 的可信上下文；
- `INVALID_OR_AMBIGUOUS`：发现本服务受控痕迹，但 artifact 损坏、归属不符、数量不唯一或
  状态冲突；必须确定性报错，不能降级为新建 Workflow。

只检查紧邻上一用户请求所产生的本服务 ToolMessage，不跨多轮历史搜索旧 Interaction。
进入服务后仍要复核 owner、scope、service_id、Run 和 Interaction 的 `PENDING` 状态。

### 3.3 客户档案合同

客户档案的“完整文档写入”仍然保留，但要把谁负责哪些字段分开：

- ServiceAgent 只填写用户事实和明确允许的模型整理结果；
- `owner_id`、乐观锁版本、审计来源、`field_evidence` 等由 Runtime 或 Handler 绑定；
- 创建档案时，模型自由补全的内容不能标成 `USER_EXPLICIT`；包含模型推断时先形成草稿并
  进入 Review，用户接受后才能作为正式档案写入；
- 更新档案时由服务端读取当前版本并计算完整文档差异，模型不能自行声称版本和来源；
- 所有模型可见的嵌套档案对象都要 `extra="forbid"`，关键金额、期限、枚举和单位写入字段
  description；
- 写入前继续经过 `CustomerProfileWritePolicy` 和乐观锁复核。

不增加旧 Patch 兼容入口。若现有字段只为临时适配旧 Tool，应直接删除并同步修改调用方。

### 3.4 教学任务迁移

`tutorial_guidance_task` 当前是直接挂给 Lead Agent 的旧式 Tool，输入是大量可选字段，既让
Lead Agent 负责领域参数，又不能清楚表达“启动、补充信息、确认简报、继续写作”等状态。

迁移方案：

1. 新建教学垂直服务定义，Lead Agent 只看到一个 `tutorial_guidance_service(user_request)`。
2. 服务内部注册类型化 Capability；初版至少覆盖主 Workflow 的 `start/respond/status`，并按
   当前受控 Continuation 动态收窄模型 Schema。
3. 用判别联合表达不同 Interaction 回答，不再使用一组全部可选的扁平参数。
4. `task_id`、`interaction_id`、Run 定位和已有任务状态尽量由服务端候选、Continuation 和
   TargetPolicy 绑定，模型只填写用户事实。
5. Capability 输出使用正式 `output_model`，Adapter 返回普通 `ToolMessage` 的
   `content + artifact + status`。
6. 直接删除旧 `tutorial_guidance_task` 的 Lead Tool 注册和公开导出，不保留兼容别名。

### 3.5 Workflow Tool 协议

- 将当前手写 `action/arguments/input_requests/reason` 外壳改成判别联合，业务输入统一命名为
  `skill_input`，选择理由使用 `decision_reason`，每种 Action 只出现自己的合法字段。
- Pydantic 校验失败使用与 ServiceAgent 同等级的结构化修正反馈：字段路径、稳定错误码、
  通俗说明、修改动作、允许字段、最小示例和被拒绝的输入。
- Router 与 Subworkflow 不能只有一次模型机会；复用统一的有界 Tool 调用器，但在任何
  Handler/Repository/外部操作开始后都禁止自动重放。
- 持久化消息保留完整审计内容；给模型的历史只投影 step、attempt、iteration、Action、理由
  和结构化反馈，不把旧轮完整自由文本重新注入。

### 3.6 Skill 正式输出合同

`SkillDefinition.output_schema` 当前只是松散字典且没有形成统一运行时校验。改为明确的
`output_model`：

- 注册期必须是 `BaseModel` 子类；
- Handler 返回 `SkillExecutionResult` 后、Candidate 提交前，用该 Model 校验和规范化
  `output_data`；
- 校验失败是 Handler 输出协议错误，不得当成模型输入错误自动重跑 Handler；
- 没有业务输出的 Skill 使用明确的空结果 Model，而不是靠缺省字典；
- 删除未生效且容易误导的旧 `output_schema`，不保留兼容字段。

### 3.7 AIEvaluator

- 模型只看到候选结果、评价标准和允许填写的评价字段；`candidate_revision`、loop_id、租约等
  系统字段不再要求模型回填。
- 评价分数使用明确的 rubric/score Model，不能用任意 `dict[str, Any]`。
- Tool Call 协议错误和业务评价结果严格分开；错误时走统一有界修正和完整 JSON 日志。
- Runtime 在接受评价前，把受控 `candidate_revision` 等字段重新装配到内部结果并复核租约。

### 3.8 保险 Workflow 领域合同

- 确定性计算节点不再让模型复述 Handler 已知的档案、预算或计算参数；改为
  `StepAgentMode.DISABLED` 或最小空输入，由 Handler 从可信 Task 快照读取。
- `ProfileConflictResolution.patch`、`ProfileDraftSkillInput.patch` 等任意字典改为类型化字段
  变更联合或完整文档加服务端 diff。
- `validation_warnings` 等 Handler 派生字段从模型输入 Draft 中移除，只保留在结果 Model。
- 教学长文本和其它可能超过 Provider 单次 Tool JSON 限制的输出，要设置明确长度上限；确有
  长文需要时采用分块生成和 Python 确定性组装。

### 3.9 启动期合同审计

Catalog `seal()` 时只审计模型可见合同。可以由通用代码稳定判断的
结构问题要自动检查：

- 对象是否关闭未知字段；
- 是否出现 `Any`、无界 `dict` 或开放对象；
- 输入与正式 `output_model` 是否存在；
- 动态 projector 是否真的收窄而不是在失败时静默退回更危险的全量 Schema。

下面几项依赖领域语义，不能靠全局黑名单一刀切，必须在具体 Model、
description、Prompt 和开发指南检查清单中复核：字段名是否模糊，金额/期限是否
有单位，系统字段是否应由 Runtime 绑定，以及 Schema 是否大到需要动态投影或
分块生成。例如 `interaction_id` 在某些 respond 分支中是必需位置键，盲目全局禁止
反而会破坏正常协议。

内部持久化快照和 Repository 字典不属于模型可见合同，不能因为内部实现使用字典就一概
阻止启动。

## 4. 分步计划和实时状态

| 步骤 | 内容 | 状态 | 已完成内容 / 交接提示 |
| --- | --- | --- | --- |
| 1 | 核对仓库、模块说明、待提交改动和现有文档 | 已完成 | 已确认仓库存在大量前序未提交改动；只做增量修改。根目录没有额外的 `business/AGENTS.md`。 |
| 2 | 建立本轮工作进度与交接文档 | 已完成 | 本文件即本轮唯一进度主文档；每完成一步必须更新本表和第 5 节。 |
| 3 | 修复 ServiceAgent 修正历史与 Continuation | 已完成 | 损坏、多调用、缺 ID 等响应不再回放为悬空 Tool Call；Continuation 已改为三态，损坏或歧义时在 Receipt/Handler 前确定性关闭。 |
| 4 | 收紧客户档案合同 | 已完成 | 模型只提交业务正文；嵌套 Model 关闭未知字段；创建草稿需受控确认；版本、证据、来源由 Handler 绑定；模型更新统一进入 Candidate。 |
| 5 | 迁移教学任务、备注停用保险保额复核 | 已完成 | 新增 `tutorial_guidance_service` 与强类型 Primary Capability；移除旧 Lead 注册；三个服务共享持久化组合；长期指南已明确保障检视旧 Tool 停止维护。 |
| 6 | 统一 Workflow Tool 协议与输出校验 | 已完成 | Step/Router/Subworkflow 已使用分支明确的封闭 Tool Schema 和同一套有界修正；活动 Skill 已配置 `output_model`，Handler 返回后统一校验，失败不自动重放 Handler。 |
| 7 | 收紧 AIEvaluator 与领域 Tool | 已完成 | AI 评价字段和评分已类型化，系统字段由 Runtime 注入；保险档案修改改为类型化顶层字段变更，方案与教学输出合同已补齐。 |
| 8 | 增加启动期 Tool 合同审计并清理失效字段 | 已完成 | Service/Workflow Catalog 已递归拒绝模型可见输入和成功输出中的 `Any`、裸 `dict` 和开放对象；动态 Schema 投影只要不能完整绑定 Run、Interaction、Input 路径和唯一 ID 就关闭调用；退役模块仅保留窄例外。 |
| 9 | 更新开发指南和相关说明，做静态人工核对 | 已完成 | 开发指南已升级到 1.4；实际配置已改为新教学服务；第二轮末尾再次用 `rg`、`sed`、`git status` 和 `git diff --check` 完成只读核对。未运行任何测试、Python、lint、编译或格式化工具。 |

## 5. 已经完成的工作

### 2026-08-12：接续开始

- 阅读了仓库根 `AGENTS.md` 中与业务服务、Workflow、记忆、Adapter 和保险方案 V8 有关的
  约束。
- 核对 `git status` 和 `git diff --stat`：本轮开始时已有 50 个文件发生变化，约
  17,591 行新增、2,649 行删除；这些改动属于前序工作，不能回滚。
- 定位了全部直接 `@tool`、`ServiceAgent`、Workflow Tool、`AIEvaluator`、
  `SkillDefinition`、Continuation 和保险领域输入 Model 的主要实现文件。
- 根据用户最终确认，把 `insurance_coverage_review` 从本轮维护范围移除，并把
  `tutorial_guidance_task` 纳入垂直服务迁移范围。
- 建立本交接文档，记录目标、完整方案、顺序和禁止事项。

### 2026-08-12：完成 ServiceAgent 与 Continuation 通用修复

- 在 `services/agent.py` 增加统一修正消息构造。Provider 已判定为
  `invalid_tool_calls`、零/多 Tool Call、缺少可信 Tool Call ID 时，完整模型响应只写入
  诊断日志，不再原样进入下一轮模型历史；模型侧只追加结构化修正说明。
- 仍然允许“恰好一个、具有真实 ID 的 Tool Call”在完整业务 Model 校验失败时形成
  `AIMessage + status=error ToolMessage` 的闭合消息对，便于模型精确修正。
- 在 DeerFlow 业务 Adapter 中把 Continuation 解析从 `Continuation | None` 改为
  `ABSENT / FOUND / INVALID_OR_AMBIGUOUS`。发现属于本服务的 artifact 却校验失败、归属
  不符、数量不唯一或被后续 ToolMessage 覆盖时，Adapter 返回
  `CONTINUATION_VALIDATION` 错误；不会再降级成新用户请求并误建 Workflow。
- Adapter 的边界异常日志改为诊断完整性优先，包含完整用户请求、Runtime 上下文、消息和
 异常堆栈，而不是只记录摘要。

### 2026-08-12：完成客户档案模型边界收紧

- `CustomerProfileFacts` 及其家庭成员、财务、保单、责任、保障需求等全部模型可见嵌套
 对象统一使用 `extra="forbid"`，未知字段不再静默丢弃。
- `CreateCustomerProfileInput` 只保留 `profile: CustomerProfileFacts`；删除模型不应填写的
  `field_evidence`、版本、来源和自由审计理由。Runtime 会完整展示草稿并使用输入指纹绑定
  一次性 Confirmation，确认后 Handler 才以 `MODEL_INFERENCE_CONFIRMED` 来源创建档案。
- `UpdateCustomerProfileInput` 只包含客户编码和完整业务正文。Handler 在写入前读取最新
  正式档案、复用系统证据和当前版本，并以 `MODEL_INFERENCE` 形成 Candidate；ServiceAgent
  不能把自己的补全伪装成用户明确事实。
- 删除同样由 Handler 读取最新版本，并使用领域化 Confirmation 文案展示真实删除目标。
- 新增 `ServiceCapabilityConfirmationPromptBuilder`，让通用 Runtime 可以展示完整领域草稿，
  同时不允许文案构造器修改输入或执行 Handler。
- 在主体记忆来源中新增 `model_inference_confirmed`，并在技术指南中说明它只能由受控人工
  确认后的 Runtime 绑定，模型不能直接声称。

### 2026-08-12：完成教学任务垂直服务迁移

- 新增 `verticals/tutorial/vertical_service.py`。教学服务只有一个 Primary Capability，
  使用 `command.action` 判别联合表达 start/status/interactions/respond/advance/suspend/
  resume/cancel，并用强类型联合表达 INPUT、CONFIRMATION、REVIEW、SELECTION 回答。
- `model_selects_target=False`：ServiceAgent 看不到 invocation/run/task 目标字段；
  `TargetPolicy` 从持久化状态和紧邻上一轮的 Continuation 唯一定位真实任务。并行任务无法
  唯一判断时进入确定性 Selection，不按“最近一次”猜测。
- `task_code="10086"` 除了 Schema `Literal`，还会在创建实例前核对本轮可信用户原话；
  模型自行补出的 10086 不能形成启动授权。
- 教学 Capability 提供动态 Schema 投影。当前轮只回答一个真实 Interaction 时，模型只会
  看到 respond、固定 ID、固定 kind 和对应 Input 字段；执行前仍由完整 Model 与 Repository
  复核。
- 新增只读 `WorkflowCapabilityStateProbe` 和 Task 创建即时上报，避免 Workflow 已写入后
  展示失败导致重复启动。
- Lead Tool 已替换为 `tutorial_guidance_service(user_request)`，`config.example.yaml` 不再
  注册 `tutorial_guidance_task`，未保留兼容别名。
- 保险、教学 Workflow 现在共享同一次启动创建的 `WorkflowPersistenceBundle` 与一个
  `VerticalServiceRuntime`；独立 `task_domain` 继续隔离业务任务，内存模式不再分裂成多套
  服务状态仓库。
- `insurance_coverage_review` 的代码只保留历史阅读用途。配置、代码注释、保险说明和开发
  指南均已明确：它没有产品入口，停止常规优化，不能通过取消注释恢复，也不能作为新 Tool
  模板。
- 开发指南升级到 1.1，补充了“损坏 Tool Call 不得回放”“显式授权必须服务端核对”
  “同宿主服务共享持久化基础设施”“退役 Tool 停止维护”等通用规则。

### 2026-08-12：完成 Workflow Tool、输出合同与 Evaluator 收紧

- `StepAgentDecision`、`RouterAgentDecision`、`SubworkflowAgentDecision` 改用
  `skill_input`、`child_input`、`decision_reason` 等不会混淆职责的字段名，并禁止未知
  字段。Step 与 Subworkflow 的不同 Action 使用独立 `oneOf` 分支，模型不再同时看到某个
  Action 根本不该填写的字段。
- Step、Router、Subworkflow 共用有界 Tool 协议修正。校验失败会反馈完整字段路径、稳定
  错误码、被拒绝的 arguments、允许字段、明确修改动作和最小正确示例；损坏或被拒绝的
  `AIMessage` 只进入完整诊断日志，不原样回放到下一轮模型消息。
- `SkillDefinition.output_schema` 已被正式的 `output_model` 取代。`SkillRegistry` 在 Handler
  返回以后、Candidate 进入 Engine 以前校验并规范化完整输出；输出错误抛出
  `SkillOutputProtocolError`，不会被误认为模型参数错误，也不会自动重放可能已经产生外部
  副作用的 Handler。
- 教学 Workflow 和保险方案 V8 的所有活动 Skill 均已声明具体输出 Model；使用 JSON alias
  的既有输出键在规范化时继续按正式 wire contract 写出，但没有增加旧字段兼容入口。
- `AIEvaluator` 不再让模型回填 `candidate_revision`、loop、task 等系统字段；评分改为
  `rubric/value/explanation` 的类型化列表，评价理由和下一轮指令使用职责清楚的独立字段。
  Runtime 从可信 Loop 状态注入 revision，并根据规范化 Candidate 计算进展指纹。
- AI 评价 Tool 的错误修正和日志已提升到与 ServiceAgent 相同的诊断完整度：包含完整模型
  输入历史、完整响应、完整 Tool Schema、Pydantic 原始错误和堆栈，同时不回放被拒绝的
  Tool Call。

### 2026-08-12：完成保险领域合同和启动期 Schema 审计

- 保险档案 Review 内的修改不再使用任意 JSON Pointer Patch。模型只能从类型化判别联合中
  选择一个顶层业务字段，并提交该字段的完整新值；Python 统一替换后重新执行完整
  `CustomerProfile` 校验。客户身份字段、审计字段和其它未明确修改的字段不在模型合同中。
- 保险方案服务的待答 Interaction 已改为按 INPUT、CONFIRMATION、REVIEW、SELECTION 区分的
  类型化联合，最终 `output_data` 使用正式 `FinalPlanReportOutput`；教学服务最终输出也使用
  正式 `ArticleOutputInput`，不再用无类型结果字典。
- 动态 `model_input_schema_projector` 如果异常，ServiceAgent 现在会在 Capability 执行前
  确定性返回协议失败，不再静默回退到更宽、更容易生成错误参数的完整 Schema。
- 动态投影返回新 Schema 后还会检查：不得新增完整 Model 中不存在的字段、删除必填字段、
  留下失效 `$ref`，也不得引入 `Any`、裸 `dict` 或开放对象。ServiceAgent 还会审计本轮
  实际绑定的全部 Tool 外壳，因此通用 Input、Selection、Finish、NoAction Tool 不在审计
  盲区。
- `ServiceCatalog.seal()` 和 `WorkflowCatalog` 装配期都会递归审计真正需要模型生成的输入
  Schema，拒绝空 `{}` 表示的 `Any`、无约束 `dict` 和未关闭未知字段的对象。审计会区分
  Schema 索引容器与实际 Schema，因此合法的封闭空输入模型不会被误报。
- `insurance_coverage_review` 仍没有产品入口，Catalog 只为它保留一个精确到
  `insurance:insurance-coverage-review` 的历史模块例外；其它当前或未来 Workflow 都不能
  借此省略正式输出合同或启动期输入审计。
- `ServiceCapabilityDefinition.output_model` 已改为活动 Capability 的必填合同。非失败结果
  如果没有 `output_data` 会被当作实现错误；没有正文的能力也必须使用封闭空 Model 并返回
  `{}`，不能以 `None` 表示含糊成功。
- 服务级 `ServiceInteractionResponse` 已从三个可选字段加任意 `input_data` 改为
  Selection/Input/Confirmation 判别联合。路由层 Input 只保存用户原话 `input_text`，随后
  由真正选中的强类型 Capability 负责领域结构化；通用控制理由分别命名为
  `request_reason`、`resolution_reason`、`completion_reason`、`no_action_reason`。
- 教学 Workflow 的主题、写作要求、研究/审阅文本和文章正文已配置与现有服务边界一致的
  明确字符上限；超过单次文章上限的未来需求必须改为分块生成和 Python 确定性组装。

### 2026-08-12：完成全部失败边界日志、配置同步和最终静态收口

- `ServiceAgent` 不再只为 Capability 业务 Model 失败打印完整日志。它自带的
  Input、Interaction Resolution、Finish、NoAction Tool，以及零/多 Tool Call、缺少 ID、
  非 JSON object、未知 Tool、越权目标字段、轮次耗尽和 Provider 失败，现在都会
  记录完整 `ServiceRequest`、模型消息、`AIMessage`、原始 Tool Call/arguments、本轮
  全部 Tool Schema、修正内容和异常。
- Workflow Skill、Router 和 Subworkflow 的修正消息现在会携带本轮真正绑定的
  Tool Schema。Pydantic 错误会转成从 Tool 参数根开始的 `path`、`json_pointer`、
  `error_code`、`required_action`、`suggestion`、被拒绝值和允许字段；普通协议
  错误也会得到明确 `rebuild` 动作。被拒绝的 `AIMessage` 仍不进入下一轮历史。
- 保险方案和教学服务输出中的 `status` 从无约束 `str` 改为与 Workflow 相同的
  `TaskStatus`，不存在的状态不能继续通过正式输出校验。
- 静态搜索发现：可提交的 `config.example.yaml` 已使用
  `tutorial_guidance_service`，但本地实际启动的、被 Git 忽略的 `config.yaml` 仍引用
  已删除的 `tutorial_guidance_task`。已将实际配置同步为新服务，并删除
  “取消注释即可恢复 `insurance_coverage_review`”的误导说明。这一本地文件
  不会出现在 `git status`，接手者必须单独核对。
- 开发指南升级到 1.2，除了原计划内的规则，还根据最终核对新增两项通用结论：
  有限状态/动作输出不能退化成任意字符串；Python Tool、实际配置、示例配置和
  Catalog 必须在 Tool 删除或重命名时一次性同步。
- 同步修正了 `workflows/TECHNICAL_GUIDE.md` 中仍把 `output_schema` 当作当前字段的过时
  说明，以及 `QUERY_PROCESSING_GUIDE.md` 中仍把退役保障检视当作当前排障入口的内容。
- 已用 `rg`、`sed`、`git status` 和 `git diff --check` 完成只读静态核对；
  `git diff --check` 退出码为 0。没有运行 Python、测试、lint、编译、格式化或启动服务。

## 6. 还要做什么

早期方案的第二轮逐项复核和本轮发现的静态缺漏已经全部完成，当前用户授权范围内没有待完成
代码项。由于用户明确禁止运行测试，Catalog 启动装配、Provider Tool Schema 接受情况和真实
多轮对话属于尚未执行的动态验证，不是本轮遗漏。后续获得测试授权后，建议按顺序验证：

1. 启动时 Service/Workflow Catalog 能否通过全部 Schema 审计；
2. 客户档案创建、更新 Candidate、接受/拒绝和删除的首次 Tool 生成成功率；
3. 保险方案从档案 Review、预算 Input 到保额分配的真实多轮续接；
4. 编码 10086 教学服务的启动、补充信息、确认和长文生成；
5. 人为制造多 Tool Call、损坏 JSON、多余字段、错误 Interaction 和错误输出，检查修正、
   停滞、日志和“Handler 只执行一次”语义。

注意：当前工作树在本轮开始前就已有大量未提交改动，其中
`business/tests/test_insurance_plan_conversation_live.py` 已经处于修改状态。本轮 Tool
可靠性实施没有编辑任何测试文件，不能为了让 `git status` 变干净而回滚该前序改动。

接手或审阅本次实现时应先阅读：

1. 本文件；
2. `business/docs/development-standards/TOOL_CALL_RELIABILITY_GUIDE.md`；
3. `AGENTS.md` 中“垂直领域入口”“Workflow Skill”“DeerFlow 业务 Adapter”三部分；
4. `git diff`，确认将要修改的位置是否已经包含前序未提交代码。

任何后续新设计如果会改变用户可见行为、持久化结构、公共 Tool 合同或执行语义，
必须按当时用户要求确认授权；不得把“后续动态测试”当成自动修改已发现行为的授权。

## 7. 最终交付前检查清单

- [x] 所有仍有入口的 Lead 业务 Tool 都只让 Lead 选择服务并传用户原话。
- [x] ServiceAgent 的失败分支不会制造不合法的 LangChain 消息历史，并且关键 Tool 拒绝都有完整 JSON 故障现场。
- [x] Continuation 的损坏状态不会静默启动新任务。
- [x] 客户档案模型可见嵌套 Schema 全部关闭未知字段。
- [x] 教学任务只有统一垂直服务入口，Python 、实际配置和示例配置均已使用新 Tool 名。
- [x] Workflow Skill、Router、Subworkflow 和 AI Evaluator 使用类型化输入、输出和有界修正。
- [x] Handler 执行后的异常不会触发模型自动重放写操作。
- [x] Catalog 能在启动期同时拒绝输入和成功输出中的明显不可靠模型可见合同。
- [x] `insurance_coverage_review` 的“无入口、停止常规维护”结论已写入长期文档和代码相邻说明。
- [x] 新发现的通用规则已补入开发指南 1.4。
- [x] 本轮没有编辑测试文件，也没有运行任何测试。工作树中的测试改动是本轮开始前的前序内容。
- [x] 没有修改 DeerFlow、LangChain 或 LangGraph 框架代码。

## 8. 第二轮：按早期完整方案逐项复核

### 8.1 为什么还要做第二轮

用户提供了最早一次覆盖全部 Tool 调用层级的检视方案，要求结合当前代码重新验收。上一轮
已经完成了主体改造，但“已经有相近实现”不等于“早期问题已经彻底关闭”。本轮因此逐项
对照 Lead Tool、ServiceAgent、WorkflowAgent、Router/Subworkflow、AIEvaluator、领域
Model、Adapter 和 Catalog，不以交接文档中的完成结论代替代码事实。

`insurance_coverage_review` 继续按已经确认的退役策略处理：只检查它没有重新进入产品配置，
不修它的业务 Model、Prompt、Skill 或 Handler。任何只存在于该历史模块的问题都不属于本轮
缺漏。

### 8.2 复核后确认已经完成、无需重复修改的事项

- ServiceAgent 对损坏 JSON、多 Tool Call、缺少 Tool Call ID 和业务 Model 校验失败已经使用
  合法的修正历史，不会留下悬空 Tool Call。
- `tutorial_guidance_task` 已迁移为 `tutorial_guidance_service`；客户档案、保险方案和教学
  都是“Lead 只选服务并传用户原话”的垂直服务入口。
- 客户档案事实正文、系统字段、来源、版本、Candidate 和人工确认的职责已经分离；嵌套业务
  Model 统一关闭未知字段。
- Continuation 已区分 `ABSENT / FOUND / INVALID_OR_AMBIGUOUS`，损坏或歧义不会降级为新任务。
- 普通 Skill、Router 和 Subworkflow 已使用封闭分支 Schema、有界协议修正和完整失败日志。
- 活动 Skill/Capability 已有正式 `output_model`，Handler 输出错误不会触发副作用重放。
- 保险方案档案 Review 已使用类型化顶层字段变更，不再暴露任意 JSON Pointer Patch。
- Catalog 已能递归拒绝模型可见输入和成功输出中的 `Any`、裸 `dict` 和开放对象。字段业务
  含义、单位和命名歧义仍由领域 Model、Prompt 和开发指南评审，不能使用全局字段名黑名单
  误伤合法协议。

### 8.3 发现的真实缺漏和详细修复方案

| 缺漏 | 风险 | 本轮方案 | 状态 |
| --- | --- | --- | --- |
| Workflow 模型历史仍恢复旧 `AIMessage.content` | 旧自由推理文字会与当前权威 Task 快照竞争，还会重复注入大段正文 | 持久化审计继续保存完整正文；模型侧 assistant 历史统一投影为空正文，只保留闭合后的 Tool Call `action/decision_reason` | 已完成 |
| Workflow 协议修正只特别统计损坏 JSON | 模型连续把同一字段放错层级时，只看到重复的普通反馈，无法明确知道自己没有实质改进 | 根据结构化错误的 path/error_code/required_action 计算稳定指纹；第二次同错给出升级说明，第三次同错按停滞结束 | 已完成 |
| AIEvaluator 没有声明式评分维度，Provider 异常缺少最近边界日志 | 模型可以自由发明 `rubric`；网络或 Provider 协议失败离开最近边界后丢失完整消息和 Tool Schema | 增加 `EvaluationRubric`；AI 定义必须声明允许维度，动态 Schema 使用 enum，Runtime 复核；补完整 Provider 失败 JSON 日志和语义停滞识别 | 已完成 |
| `SkillDefinition.allowed_tools/max_attempts` 没有执行器消费 | 定义作者会误以为已经有 Handler Tool 白名单和技术重试，实际运行时完全不执行 | 断代删除两个字段并同步当前技术文档；以后若实现技术重试或 Handler Tool 授权，必须连同执行器、审计和副作用策略重新设计 | 已完成 |
| `ClaimsVerification.validation_warnings` 仍在模型输入 | 模型被要求填写一个随后必然由 Handler 重算覆盖的字段，造成字段所有权冲突 | 拆成不含警告的 `ClaimsVerificationDraft` 和 Handler 正式产出的 `ClaimsVerification`；Skill 输入改为 Draft | 已完成 |
| 可信 Workflow Continuation 存在、但领域动态 Schema 返回 `None` | ServiceAgent 会退回完整 start/status/respond 联合，扩大错误生成空间 | 只有“没有 Workflow Continuation”可以返回 `None`；已有 Continuation 却无法唯一定位 Run/Interaction/Schema 时直接抛出协议错误，由 ServiceAgent 在 Handler 前失败关闭 | 已完成 |
| ServiceAgent 上下文只限制 Run 数和单个 output，仍复制完整 input 且没有总预算 | 多个历史 Run 会重复带入档案、Candidate 和大结果，影响 Tool 选择并挤占模型上下文 | 为 Agent 增加单个 Run payload 与总上下文字符预算；历史 input/output 都做确定性摘要，已解决 Interaction 只保留最小审计摘要，超预算时优先移除旧结果而不丢当前请求和 pending 项 | 已完成 |
| Adapter 模型可见错误没有 `reason_code`，Lead 外层校验只给通用路径 | Lead 无法区分具体失败原因，外层参数错误也缺少原始输入和 Pydantic 明细 | 在错误 `ToolMessage.content` 中加入 `reason_code`；外层校验结果保留完整 `errors(include_input=True)` 和异常正文 | 已完成 |
| 客户档案 Capability 输出仍暴露通用 `SubjectMemoryCandidate.patch` | 通用记忆层为跨领域审计保留的 `dict[str, Any]` 会绕过领域输出合同，重新进入 ServiceAgent 上下文 | 新增客户档案专属 `PendingCustomerProfileCandidate`、`RejectedCustomerProfileCandidate` 和更新输出；只暴露强类型完整草稿及决策需要的 ID、状态、版本，底层 Patch 只留在主体记忆层 | 已完成 |
| Catalog 只审计模型生成的输入，不审计随后被模型消费的成功输出 | Handler 返回任意字典或开放对象时，虽然存在 `output_model`，仍可能静默丢字段或污染后续 Agent 判断 | Service/Workflow Catalog 同时递归审计 Capability、Skill 和 Workflow 正式结果的输入/输出 Schema；共享 Workflow Interaction 与删除结果同步关闭未知字段 | 已完成 |
| 动态 Schema 对未知 Input 路径或无法固定 `interaction_id` 时仍可能返回宽分支 | Continuation 已存在，但模型仍会看到其它 Input 分支或无法唯一绑定目标 | 保险方案和教学投影器在未知路径、缺失 InputRequest、缺失 response properties 或无法写入唯一 ID 时统一抛出协议错误 | 已完成 |

动态 Schema 中的 `interaction_id` 本轮不强行从业务 Command 删除。当前字段在可信
Continuation 下已经被收窄为唯一 `const`，TargetPolicy 和 Workflow Repository 还会在执行前
复核；若直接删字段，却不同时增加“TargetPolicy 向 Handler 传递已解析 Interaction”的新
受控通道，Handler 只能再次猜测或重复查询，反而会产生第二条隐式目标协议。后续若要彻底
移除，应先把解析后的 Interaction 身份加入明确的 Runtime 执行上下文，而不是只删 Schema。

### 8.4 第二轮实施步骤

1. 修正 Workflow 历史投影和协议错误稳定指纹。
2. 补齐 AIEvaluator 评分合同、停滞识别和 Provider 日志。
3. 删除 `SkillDefinition` 的无效配置并同步当前说明文档。
4. 拆分理赔 Draft/正式结果字段所有权。
5. 收紧保险方案、教学动态 Schema 的失败关闭行为。
6. 给 ServiceAgent 模型上下文增加单项和总量预算。
7. 补齐 Adapter 错误信息。
8. 更新开发指南；最后只运行 `rg`、`sed`、`git diff --check` 等静态核对，不运行测试、
   Python、编译、lint 或格式化工具。

### 8.5 第二轮实际完成内容与接手说明

1. `workflows/agent.py`
   - `WorkflowAgentMessage.content` 仍完整持久化用于审计，但模型历史中的旧 assistant
     `content` 固定投影为空；历史只保留受控 `action/decision_reason`，并在裁剪后检查完整
     user/assistant 逻辑轮次。
   - 普通 Skill、Router 和 Subworkflow 的协议错误都使用稳定语义指纹。第二次连续出现相同
     path/error_code/action 时，修正消息会明确指出“没有修到结构问题”；第三次相同错误停止，
     不再把模型略微改写的说明文字误判为进步。
2. `workflows/evaluation.py`、`workflows/models.py`
   - 新增 `EvaluationRubric`。AI Evaluator 定义必须声明稳定 rubric ID、含义和是否必填；
     Tool Schema 把 ID 收窄为 enum，Runtime 继续拒绝未知、重复和缺少的必填项。
   - Provider 请求异常在仍掌握完整 Candidate、模型消息和真实 Tool Schema 的边界记录 JSON
     现场；AI Tool 参数错误也加入语义停滞识别。
   - 删除没有任何执行器消费的 `SkillDefinition.allowed_tools` 和 `max_attempts`。这不是关闭
     已有能力，因为旧字段从未生效；若未来实现技术重试，必须另行设计副作用与恢复协议。
3. `services/agent.py`、`services/models.py`
   - `ServiceAgentDefinition` 增加单个 Run 和总模型上下文字符预算。历史 `input_data` 与
     `output_data` 都受单项限制，超限时保存字符数和 SHA-256；总量不足时旧 Run 退化为定位
     摘要或省略，pending Interaction 和当前请求不被静默截断。
   - 失败日志会额外记录压缩前完整服务状态，因此模型投影缩小不会降低故障复现能力。
4. `plan_recommendation/workflow.py`
   - `ClaimsVerificationDraft` 只包含模型真正负责生成的理赔判断；
     `ClaimsVerification.validation_warnings` 只由 Handler 根据正式依赖结果计算，消除双重
     字段所有权。
5. `plan_service.py`、`tutorial/vertical_service.py`、`services/orchestration.py`
   - 有 Workflow Continuation 时，Runtime 会确保被引用的 Run 即使不在普通最近分页窗口也
     被读取并复核归属。
   - 投影器找不到唯一 Run、唯一 pending Interaction、已声明种类、已支持 Input path、
     response 定义或可固定的 `interaction_id` 时直接失败关闭；只有确实没有 Continuation
     才允许返回完整 Lifecycle Schema。
6. `customer_profile_service.py`
   - ServiceAgent 不再看到主体记忆通用 `SubjectMemoryCandidate.patch`。更新 Candidate 返回
     强类型 `proposed_profile: CustomerProfileFacts`、Candidate ID、客户 ID、基线版本和
     pending 状态；拒绝结果只返回强类型终态定位。
   - 客户档案服务和 Capability 合同直接提升到 V6，不提供 V5 输出转换。
7. `services/catalog.py`、`workflows/catalog.py`
   - 启动期审计扩展为模型可见输入和成功输出两侧。Capability 输出、Skill 输出和 Workflow
     `result_model` 都必须是封闭、无任意 `Any`/裸字典的 Schema。
   - 公共审查函数直接改名为 `audit_model_visible_schema`，准确表达输入和输出两侧用途；
     没有保留旧 `audit_model_generated_schema` 别名。
   - `InputRequest`、`ConfirmationRequest`、`ReviewRequest`、`ReviewResponse`、
     `RouterCandidate`、`RouterSelectionRequest`、`SubworkflowRef` 和逻辑删除结果关闭未知
     字段；这是断代合同，不解析旧快照中的额外字段。
8. `integrations/deerflow/service_tools.py`
   - 模型可见错误加入 `reason_code`；Lead Tool 外层校验返回完整 Pydantic 正文、字段明细、
     被拒绝输入、修改说明和最小示例。
   - Adapter 最终边界日志记录完整用户请求、Runtime 上下文、消息、异常正文和堆栈；向 Lead
     返回的稳定 `error_id/reason_code` 可与日志对应，同时不把内部堆栈复制进普通回复。
9. 长期规范和静态核对
   - `TOOL_CALL_RELIABILITY_GUIDE.md` 已升级到 1.4，新增“输入与成功输出同时审计”和
     “Repository 通用 Patch 必须先投影成领域结果”规则；根 `AGENTS.md` 已同步。
   - `rg` 确认活动源码中没有 `SkillDefinition.allowed_tools`、`max_attempts` 或旧
     `output_schema` 残留；`git diff --check` 退出码为 0。
   - 按用户要求没有运行测试、Python、编译、lint、格式化或服务启动。工作树中的
     `business/tests/test_insurance_plan_conversation_live.py` 修改是本轮开始前已有内容，本轮
     没有编辑它。
