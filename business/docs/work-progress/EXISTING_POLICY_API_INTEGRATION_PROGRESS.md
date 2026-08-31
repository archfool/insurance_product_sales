# 存量保单快照 API 接入：工作进度与交接

| 项目 | 内容 |
| --- | --- |
| 当前状态 | 已完成 |
| 最近更新 | 2026-08-28 |
| 目标节点 | `insurance-plan-recommendation` 中的 `load-existing-policy-snapshot` |
| 升级方式 | 断代升级；不保留旧版兼容逻辑，不兼容旧任务与旧业务数据库 |
| 测试约束 | 不添加、不修改测试代码；不运行测试 |

## 1. 目的

把 `load-existing-policy-snapshot` 从“由 AI 临时生成存量保单”升级为“通过配置的 HTTP API
读取存量保单”。节点仍然输出两层数据：

- `source_snapshot`：从外部 API 取得并经过最小结构转换后的来源快照，用来保留外部系统实际
  返回的业务事实；它不是原始 HTTP 字节，也不包含请求 Header 等通信细节。
- `normalized_snapshot`：本系统根据 `source_snapshot` 重新计算和整理出的规范化快照，供后续
  客户档案核对、已有保费统计和保险方案设计使用。

两层快照都只作为当前 Workflow 的任务数据保存在 `TaskRepository` 中。`TaskRepository` 可以
使用内存实现，也可以使用 SQL 实现，但这里不会把数据写入正式保单数据库或客户档案业务数据库。

## 2. 已确认的设计决定

1. `ExistingPolicyLoadOutput.raw_snapshot` 断代改名为 `source_snapshot`，不保留旧字段别名。
2. HTTP 请求同时发送 `customer_id` 和任务的 `as_of`。
3. API 返回的 `as_of` 必须与任务 `as_of` 完全相等。
4. API 返回的 `member_id` 与正式 `CustomerProfile` 使用同一套 ID；返回未知成员时失败。
5. `payment_completed=true` 表示全部缴费已经完成，以后不再产生保费。
6. 外部响应先经过专用适配和转换，再进入现有领域计算；用不到的额外字段允许忽略。
7. URL 和 HTTP 超时接入项目现有 `config.yaml` 配置体系，禁止写死在 Handler 中。
8. 新增一个可复用的公共异步 JSON HTTP 模块，只负责 HTTP 通信、超时、状态码和 JSON 解析；
   存量保单字段映射和业务校验继续放在保险领域适配层。
9. 当前不增加自动重试。API 不可用、超时、状态码异常、响应无法解析或业务身份不一致时，
   Workflow 进入 `FAILED`，保存强类型 `WorkflowFailure` 和稳定错误码。API 恢复后由用户启动新任务。
10. 节点成功后，快照在同一任务内冻结；恢复任务和下游节点复用已保存结果，不重新请求 API。
11. 当前 Mock API 只用于临时提供接口；业务代码不增加 Mock Provider、Mock 模式或 AI 回退。
12. 本次不修改 DeerFlow、LangChain、LangGraph，也不改任何测试文件。

## 3. 预计代码结构

本次计划分为两层：

### 3.1 公共 HTTP 通信层

预计放在 `business_platform.integrations.http` 下。它只处理所有领域都可能复用的通信问题：

- 发送异步 JSON 请求；
- 统一连接、读取和总超时；
- 限制响应大小；
- 解析 HTTP 状态码和 JSON；
- 抛出稳定、可分类的通信异常；
- 日志不得记录 Authorization、Cookie、API Key 等平台秘密。

它不认识 `customer_id`、保单、成员、保费等保险业务概念。如果没有这层，各个 Handler 会重复
编写超时、状态码、JSON 解析和错误处理代码，后续接入其它 HTTP API 时容易出现不一致。

### 3.2 存量保单领域适配层

预计放在 `plan_recommendation` 任务包内。它负责：

- 从任务和正式客户档案取得 `customer_id`、`as_of` 和允许的 `member_id`；
- 调用公共 HTTP 客户端；
- 对 API 响应做第一版所需的最小校验；
- 构造 `source_snapshot`；
- 调用确定性规则生成 `normalized_snapshot`；
- 把通信错误和响应错误转换成 Workflow 使用的稳定领域错误。

如果没有这层，HTTP API 的字段结构会直接渗入 Workflow Handler 和下游节点，真实 API 稍有变化
就需要修改整个 DAG。

## 4. 第一版最小校验范围

只校验会影响当前 Workflow 正确性的内容：

- HTTP 请求成功且响应是 JSON 对象；
- 根对象、嵌套快照和任务中的 `customer_id` 一致；
- API 的 `as_of` 与任务 `as_of` 一致；
- `policies` 是列表；
- 保单号不重复；
- 每个被保险人的 `member_id` 都存在于正式客户档案；
- 当前计算会使用的金额非负；
- 当前计算会使用的日期、缴费频率和枚举值可以解析。

暂不对 Mock API 的全部字段做严格限制。未知且当前不用的额外字段会被忽略，以免为临时接口
增加无意义的改造成本。

## 5. 稳定失败分类

实现时至少区分以下原因；最终名称以代码和蓝图同步结果为准：

| 错误码 | 含义 | 默认结果 |
| --- | --- | --- |
| `EXISTING_POLICY_API_UNAVAILABLE` | 连接失败、超时或其它无法取得确定响应的通信问题 | 当前任务 `FAILED` |
| `EXISTING_POLICY_CUSTOMER_NOT_FOUND` | API 明确返回客户不存在 | 当前任务 `FAILED` |
| `EXISTING_POLICY_API_REQUEST_REJECTED` | API 明确拒绝当前请求 | 当前任务 `FAILED` |
| `EXISTING_POLICY_RESPONSE_INVALID` | JSON、字段类型、日期、金额或必需结构无效 | 当前任务 `FAILED` |
| `EXISTING_POLICY_SUBJECT_MISMATCH` | 响应中的 `customer_id` 或 `as_of` 与任务不一致 | 当前任务 `FAILED` |
| `EXISTING_POLICY_MEMBER_REFERENCE_INVALID` | 保单引用了正式客户档案中不存在的 `member_id` | 当前任务 `FAILED` |

以上错误发生在 Handler 已经开始之后，不属于模型参数错误，不进入 WorkflowAgent 的参数修正循环，
也不自动重放 HTTP 请求。

## 6. 工作步骤

| 步骤 | 内容 | 状态 | 完成记录 |
| --- | --- | --- | --- |
| 1 | 核对工作区、Mock API、当前配置体系、M2 代码、领域 Model、蓝图和既有依赖 | 已完成 | Mock 已接收 `customer_id + as_of`；M2 仍为 AI Skill；根配置支持业务扩展字段；v12 文档明确要求真实 API 另发断代版本；business 包尚未声明 HTTP 客户端依赖 |
| 2 | 更新 `SERVICE_DESIGN.md`、三份工作流蓝图、资料说明和版本/审批记录，形成新的已批准实现基线 | 已完成 | v12 蓝图标为 `SUPERSEDED`；新建并批准三份 v13 revision `1.0`；Service Design 为 `0.5`；Source Index 为 `2` |
| 3 | 在现有 `config.yaml` 体系增加存量保单 API 配置，并完成启动装配 | 已完成 | 新增封闭的 business 配置 Model；DeerFlow 接入层从根配置读取；Gateway 启动时构造 `HttpExistingPolicySnapshotSource` 并作为必需依赖注入 `InsuranceService` |
| 4 | 实现公共异步 JSON HTTP 通信模块 | 已完成 | 新增 `AsyncJsonHttpClient`：异步 POST JSON、总超时、响应大小、状态码、JSON 解析、无自动重试；business 包显式声明 `httpx` 依赖 |
| 5 | 实现存量保单 API Model、领域适配器、最小校验和确定性转换 | 已完成 | 新增宽进强类型 API Model、`ExistingPolicySnapshotSource`、`HttpExistingPolicySnapshotSource`、稳定失败映射、主体/日期/成员校验；`raw_snapshot` 断代改为 `source_snapshot`，规范化层保留 API `policy_id` 并重算有效性 |
| 6 | 升级 `load-existing-policy-snapshot` 的 Handler、Skill、Step、Prompt 和版本注册 | 已完成 | M2 已改为异步 HTTP Handler、`EmptySkillInput`、`READ`、`StepAgentMode.DISABLED`；三份 Workflow/Skill 为 v13，Service/Capability 为 9，TargetPolicy 保持 7；生产代码没有旧 M2 Model 或 v12 注册引用 |
| 7 | 静态核对调用点、旧字段、旧版本和配置引用；只做格式、导入或编译级检查，不运行测试 | 已完成 | 13 个 Python 文件通过 `py_compile`；目标文件通过完整 Ruff check 和 format；三份 v13 `TaskRegistration` 成功装配；当前 `config.yaml` 强类型投影成功；`git diff --check` 通过 |
| 8 | 更新设计—代码核对表、本交接文档和相关 README，记录最终结果与剩余事项 | 已完成 | 设计—代码核对表已更新为 v13，blocking 为 0；Service Design、三份 v13 蓝图和导航状态均改为 `IMPLEMENTED`；相关架构、规范和保险 README 已同步 |

## 7. 已完成的工作

- 开发者已经确认本节第 2 节列出的全部设计决定。
- 已读取 Mock API 的上一版和当前结构，并确认新的 Mock 请求现已增加 `as_of`；实现依据的是
  当前文件，不是旧版口头描述。
- 已完整阅读 `TOOL_CALL_RELIABILITY_GUIDE.md` 2.9 和
  `WORKFLOW_BLUEPRINT_AUTHORING_GUIDE.md` 0.9。
- 已检查 `git status` 和 `git diff --stat`。工作区已有大量前序改动，其中
  `business/tests/test_plan_recommendation_workflow.py` 是已有修改；本次不会修改、覆盖或运行它。
- 已确认 Mock API 当前请求合同为 `customer_id + as_of`，响应中的三份医疗险也已改为
  `payment_completed=false`；此前提出的两个主要 Mock 问题已经修正。
- 已确认根 `AppConfig` 允许业务扩展字段。business 集成层可以读取 `config.yaml` 中独立的
  `business` 配置段，不需要修改 DeerFlow 的配置模型或加载器。
- 实施前已确认 M2 使用 `ExistingPolicyGenerationDraft`、AI `REQUIRED` 模式和
  `SideEffectLevel.NONE`；v13 现已改为封闭空输入、`DISABLED` 模式和 `READ`。
- 实施前 `business/pyproject.toml` 没有 HTTP 客户端依赖；现已由 business 包自己声明
  `httpx`，不借用 backend 的传递依赖。
- 已确认 v12 蓝图和服务设计已经提前约定“真实 API 接入时另发断代版本”。本次将创建并只注册
  三份 v13 `TaskDefinition`，不让 v13 恢复 v12 未完成任务。
- 已完成 `SERVICE_DESIGN.md` revision `0.5`、三份 v13 蓝图 revision `1.0` 和
  `SOURCE_INDEX.md` revision `2`。开发者本次明确确认和编码授权已记录为精确批准基线。
- 三份 v12 蓝图已标为 `SUPERSEDED` 并保留历史正文；没有删除历史设计，也不会继续注册 v12。
- 主 v13 蓝图已经正式定义 M2 使用 `EmptySkillInput`、`StepAgentMode.DISABLED`、
  `SideEffectLevel.READ`，并定义双快照、最小校验、稳定错误码、不重试和 TaskRepository 边界。
- 已新增 business 自己的强类型配置和 DeerFlow 配置投影；`config.example.yaml` 与本地
  `config.yaml` 已增加存量保单 URL 和 30 秒 HTTP 总超时。
- 已新增公共 `AsyncJsonHttpClient`。它不认识保险字段，不自动重试，不跟随重定向，并限制
  响应大小；公共层不会记录认证 Header。
- 已新增 `HttpExistingPolicySnapshotSource`。它忽略 Mock 响应中当前不用的额外字段，但严格
  校验会进入方案计算的日期、金额、枚举、主体和正式档案成员引用；完整响应只进入诊断日志，
  `WorkflowFailure` 只保存稳定短信息。
- 已把 M2 的核心路径改为“读取冻结 `TaskMemoryContext` 中的成员 ID → 调用注入的来源 → 形成
  `source_snapshot` → 确定性生成 `normalized_snapshot`”。M1 和 M2 仍可并行，但读取的是同一份
  正式档案版本。
- 已把 Service/Primary Capability 升为 `9/9`，三份 TaskDefinition/Skill 升为 `13`，并从
  Workflow Agent Prompt 和 Skill description 中删除 M2 的 AI 生成说明；M2 明确使用
  `StepAgentMode.DISABLED`。
- 已完成静态质量核对：目标 Python 文件通过 `py_compile`、Ruff check 和 Ruff format；三份
  `TaskRegistration` 在不调用模型和网络的情况下成功装配为 `13/13/13`；DeerFlow 接入层从当前
  `config.yaml` 成功读取 URL 和 `30.0` 秒超时；`git diff --check` 通过。
- 已更新 `DESIGN_CODE_CHECKLIST.md`、服务设计、三份 v13 蓝图、蓝图导航、保险领域 README、
  试行规范和方案进度说明。当前 Service Design 与三份 v13 蓝图状态均为 `IMPLEMENTED`。
- 按开发者要求，本次没有新增或修改测试代码，也没有运行 pytest、测试收集、真实 Workflow、
  Mock HTTP 联调、数据库、LLM、网络请求或业务验收。

## 8. 后续另行事项

本次批准范围内的代码和文档工作已经完成，没有遗留的必做编码步骤。后续拿到真实生产 API 时，
接手者需要根据真实合同决定是否只改 URL/认证/Adapter 字段映射，还是发布新的 TaskDefinition；
不要在当前版本中加入 v12 兼容层或 API 失败后的 AI 回退。产品 catalog/quote API 仍是另一个
后续事项，不属于这次存量保单 API 接入。

## 9. 如果以后再开启相关工作

1. 运行 `git status --short` 和 `git diff --stat`，不要清理或回退任何既有改动。
2. 阅读本文件第 6 节，确认本次八个步骤已经全部完成，不要重复实现 M2 API 接入。
3. 根据新的真实 API 合同或开发者新指令另列步骤，并查看相关文件的当前 diff。
4. 只修改新合同真正影响的配置、公共 HTTP 能力、Adapter、领域 Model 或新版本蓝图。
5. 严格遵守“不修改测试、不运行测试、断代升级、不修改 DeerFlow/LangChain/LangGraph”。

## 10. 最终核对和后续边界

开发者已经决定字段改名、请求参数、配置来源、持久化边界、失败语义和升级方式；当前实现没有
阻塞项。当前 Mock API 与批准合同一致，业务代码不会读取 Mock 根对象中的 `family_members`，
而是以冻结正式客户档案的成员 ID 为准。

需要特别留给后续开发者的边界：

- `source_snapshot` 是“API 中当前流程采用的字段经过最小类型转换后的来源快照”，不是原始 HTTP
  字节；完整响应只进入受限诊断日志；
- `normalized_snapshot` 会重新计算 `is_effective`，下游不能直接采信 API 的同名布尔值；
- 双快照可以由内存或 SQL `TaskRepository` 保存，但不会进入正式保单或客户档案业务数据库；
- API 404、请求拒绝、不可用、响应无效、主体日期不一致、成员引用无效都有稳定错误码；Handler
  不自动重试，失败恢复方式是 API 修复后由销售人员启动新任务；
- `config.yaml` 当前没有认证字段。真实 API 如果需要 Header、Token、签名或证书，应先明确合同，
  再扩展配置和公共 HTTP 调用边界；不得把秘密放入 Workflow 输入、任务快照或普通日志；
- 当前没有调用 Mock API 做联调，这是开发者明确要求“不做测试”的结果，不代表网络联调已经
  通过。
