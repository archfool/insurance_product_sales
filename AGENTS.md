# AGENTS.md

This file provides guidance to AI coding agents (Claude Code, Codex, and others) when working with code in this repository. It is the source of truth; the sibling `CLAUDE.md` imports it via `@AGENTS.md`.

It is the **monorepo orientation layer**: it maps the whole repo and points to the
module guides that own the depth. For anything inside a module, read that module's
guide rather than expecting full detail here:

- **[backend/AGENTS.md](backend/AGENTS.md)** — backend depth: harness/app split, agent &
  middleware chain, sandbox, MCP, skills, memory, IM channels, persistence/migrations,
  config system, test layout.
- **[frontend/AGENTS.md](frontend/AGENTS.md)** — frontend depth: Next.js App Router layout,
  thread/streaming data flow, code style, commands.

## Mandatory business development standards

Before adding or changing any model-callable Tool, Service Capability, input/output
Model, Tool description, Agent Prompt, argument validation, bounded repair, Tool result,
Interaction continuation, or Tool-call diagnostic logging under `business/`, read the
**[Tool 调用可靠性开发指南](business/docs/development-standards/TOOL_CALL_RELIABILITY_GUIDE.md)**
in full. Its checklist is part of design and code review, not optional background reading.
The standards index is
**[business/docs/development-standards/README.md](business/docs/development-standards/README.md)**.

The workflow-blueprint process is currently a **0.9 opt-in trial**. When the user explicitly
asks to run a workflow-blueprint stage, create or update a business `SERVICE_DESIGN.md`,
Workflow Blueprint, or design-code checklist, or implement a Workflow from an approved
Blueprint, read the **[工作流蓝图编写规范](business/docs/development-standards/WORKFLOW_BLUEPRINT_AUTHORING_GUIDE.md)**
in full before acting. The trial does not authorize agents to backfill existing services,
start the next rollout stage, build Blueprint automation, or change Workflow Runtime without
an explicit user request. It keeps one Blueprint per `TaskDefinition`.

## What is DeerFlow

DeerFlow is a LangGraph-based AI super-agent system with a full-stack architecture. The
backend runs a "super agent" with sandboxed execution, persistent memory, subagent
delegation, and extensible tools (built-in, MCP, community), all per-thread isolated. The
frontend is a Next.js chat UI. External IM platforms (Feishu, Slack, Telegram, Discord,
DingTalk) bridge into the same agent through the Gateway.

## Service Topology

A single `make dev` / Docker stack runs four cooperating services:

| Service         | Port   | Role                                                                 |
| --------------- | ------ | ------------------------------------------------------------------- |
| **Nginx**       | `2026` | Unified reverse-proxy entry point — open this in the browser        |
| **Gateway API** | `8001` | FastAPI REST API + embedded LangGraph-compatible agent runtime      |
| **Frontend**    | `3000` | Next.js web interface                                               |
| **Provisioner** | `8002` | Optional — only when sandbox is configured for provisioner/K8s mode |

Nginx is the single public entry: it serves the frontend and proxies `/api/langgraph/*`
to the Gateway's LangGraph runtime, rewriting it to Gateway's native `/api/*` routes; all
other `/api/*` go straight to the Gateway REST routers. See
[backend/AGENTS.md](backend/AGENTS.md) for the runtime and router detail.

## Repository Map

```
deer-flow/
├── Makefile                        # Root orchestration: drives the full stack (dev/start/stop, docker, setup)
├── config.example.yaml             # Template → copy to config.yaml (gitignored) at repo root
├── extensions_config.example.json  # Template → copy to extensions_config.json (gitignored): MCP servers + skills
├── business/                        # Independently publishable business-domain package
│   ├── docs/                          # Development standards, product, architecture, and work-progress docs
│   └── src/business_platform/         # Namespaced workflows, controlled Review feedback, subject memory, insurance review/recommendation + DeerFlow adapter
├── backend/                        # Python backend — see backend/AGENTS.md
│   ├── Makefile                    # Per-module backend commands (dev, gateway, test, lint, migrate-rev)
│   ├── packages/harness/           # deerflow-harness package (import: deerflow.*) — agent framework
│   └── app/                         # FastAPI Gateway + IM channels (import: app.*)
├── frontend/                       # Next.js frontend (pnpm) — see frontend/AGENTS.md
├── docker/                         # docker-compose files, nginx config, provisioner
├── skills/                         # Agent skills: public/ (committed), custom/ (gitignored)
├── contracts/                      # Cross-component JSON contracts (e.g. subagent status)
├── scripts/                        # Root orchestration scripts invoked by the Makefile (check, configure, doctor, support_bundle, serve, docker, deploy, setup_wizard)
├── tests/                          # Root-level tests (currently tests/skills/ — public skill tests)
└── docs/                           # Cross-cutting docs, plans, and design notes
```

Runtime config lives at the **repo root**: copy `config.example.yaml` → `config.yaml`
(main app config) and `extensions_config.example.json` → `extensions_config.json` (MCP
servers + skills). Both real files are gitignored and may be edited at runtime via the
Gateway API. Config schema and resolution order are documented in
[backend/AGENTS.md](backend/AGENTS.md).

Business workflows use `WorkflowAgentDefinition.model_name=None` when they should inherit
the host default (the first configured model); they must not assume that a literal
`default` model alias exists.

Business `SkillDefinition` uses two separate execution budgets:
`agent_timeout_seconds` covers `WorkflowAgent.prepare_step()` plus all bounded Tool
protocol repairs, while `handler_timeout_seconds` starts only after a valid `EXECUTE`
decision (and is the only budget for `StepAgentMode.DISABLED`). Do not reintroduce one
timeout around both phases. Model request payloads must not duplicate a schema already
bound in the single Tool; persisted Agent messages retain full audit data, while
model-side history projects only step/attempt/iteration feedback metadata and `action` /
`decision_reason`, with the current input/dependency/iteration snapshot remaining authoritative.
When native Workflow Tool JSON is malformed, the dedicated diagnostic log must retain the
complete rejected arguments, full model messages, full `AIMessage`, and actually bound Tool
schema so the incident can be reconstructed. Keep that full payload out of persisted task
errors and model repair prompts; malformed arguments must never become executable input.
AI `EvaluatorDefinition` must declare stable `evaluation_rubrics`; the Tool Schema and
runtime both reject unknown, duplicate, or missing required rubric IDs. Do not add governance
fields such as retry limits or Tool allowlists to a Definition unless an executor, persistence,
audit, side-effect boundary, and recovery path actually consume them.
`ConvergencePolicy.pass_feedback_to_producer` only controls the next Producer projection:
when false, keep the authoritative `IterationRecord` / `LoopExecution` feedback intact and
redact the current Node's evaluation text from Handler task snapshots; Workflow-level false
must create the next `WORKFLOW_RUN` without `workflow_feedback`.

Every non-Human primary Evaluator must also declare a locally bound Human
`escalation_evaluator`; this remains required even when the current rule normally returns
`ACCEPT`, because the runtime supports dynamic `NEEDS_HUMAN` outcomes and evaluator-error
escalation.

Business services that associate `SubjectMemoryModule` instances must build one
`SubjectMemoryCatalog` at startup and pass it to
`WorkflowTaskService(memory_catalog=...)`. The workflow layer persists the resulting
`TaskMemoryContext` only on the root `TaskInstance`; Subworkflow children and Workflow Runs
resolve it through `root_task_id` at execution time. Do not put system-loaded memory back in
business `input_data`, duplicate it into child payloads, or refresh it on ordinary `advance`.
After an explicitly approved domain write succeeds, `refresh_memory_context()` may restart
the same task only when it is a root `WAITING_INPUT` task whose DAG contains plain
`NONE`/`READ` Skill steps and no Dispatch, Subworkflow, Node Convergence, or write effect; the
whole DAG is invalidated so one result never mixes memory versions. Start a new task for more
complex workflows. `WorkflowAgentDefinition.include_memory_context` controls AI visibility
separately and defaults to `False`.

主体记忆的公共模块分成两层：`SubjectMemoryModule` 只负责类型化读取和任务快照，
`MutableSubjectMemoryModule` 统一负责创建、读取、整文档更新、逻辑删除和 `SubjectMemoryDraft`
生命周期。模型推断的创建或更新先保存完整 Draft；同一
`owner_id + subject_id + memory_type + draft_scope_id` 最多一个 `ACTIVE` Draft，每次整文档修改
增加 revision。Confirmation 必须绑定精确 `draft_id + revision`；提交后 Draft 保留审计但进入
`COMMITTED` 终态，不能继续作为当前草稿。
新增可写记忆时应提交完整 Pydantic 文档，并通过领域钩子校验正文身份和来源；不要为每种
记忆重复封装 Repository Patch，也不要向调用方增加通用字段级 ADD/REPLACE/REMOVE。
`delete_document()` 是带 `expected_version` 的逻辑删除，会保留最后快照和 revision；它
不是跨任务事件、旧 `TaskMemoryContext` 和审计历史的隐私数据物理清除。本次表结构按断代
方案直接修改 `0001_business_schema.py`，旧业务数据库不能原地升级。
客户档案创建 Tool 只能接收不含 `field_evidence` 的 `CustomerProfileFacts`；正式
`CustomerProfile.field_evidence` 由 `CustomerProfileMemoryModule` 在持久化边界统一生成。
不要只靠 Prompt 禁止模型填写一个仍出现在 Tool Schema 中的系统字段。

垂直领域入口使用 `business_platform.services`：Lead Agent 每个垂直服务只看到一个
Gateway Tool，原始用户请求进入该服务独占的 `ServiceAgent` 后，才从服务局部 Capability
Tool 中选择完整 Handler 或 Workflow。`ServiceInvocation` 与焦点分离，同一服务可重复、
并行和嵌套运行；一个实例绑定主体后不得在同实例偷偷切换主体。不要把 Capability 展开为
Lead Tools，不要把 Workflow Node 公开为 Capability，也不要用 Workflow 的 parent task 字段
记录服务级调用关系。客户档案使用 `CustomerProfileService` 的完整文档 API；HTTP、服务
Capability、其它垂直服务和方案归档都必须经过它的 `CustomerProfileWritePolicy`。
会改变既有主结果的随时 Capability 必须返回结构化 `ServiceCoordinationPlan`：用
`MARK_STALE` 标明同一 `ServiceInvocation` 内的真实目标 Run，正常重算完成后再用
`CLEAR_STALE` 清除逻辑失效。不要删除旧 Run、回跳 Node 或仅用自然语言表示失效。
业务 Action 与实例目标存在组合约束时，Capability 必须声明并绑定执行前
`ServiceCapabilityTargetPolicy`；策略必须返回六种判别式 `TargetPolicyDecision` 之一。只有
`REPAIR_WITH_CANDIDATE` 可以交给 `ServiceAgent` 做有界修正；Input、Selection、NoAction 和
拒绝都由 Runtime 确定性结束。Decision 必须在实例、租约、Run 和 Handler 之前完成，并在
取得租约后根据最新 revision/state 再次只读复核；Handler、Repository 和外部操作异常不得
自动重试。保险方案中只有 `action=start` 能新建实例，`respond` 必须复用待答 Interaction
所属的真实 Primary Run；不能依靠 Prompt 阻止 `respond + start_new_invocation=true`。
Workflow Lifecycle 能力可设置 `model_selects_target=False`，从模型 Tool Schema 中彻底移除
实例和 Run 字段，并用 `ServiceCapabilityTargetCandidate` 返回可执行候选。

`ServiceRequestReceipt` 与 `ServiceInvocation` 使用独立租约配置，当前默认都为 180 秒，并
按各自租约时长的三分之一独立续租。续租必须原子核对身份、token、状态和未过期条件，只更新
物化租约列，不增加业务 revision 或 `updated_at`。Receipt 接管和最终提交必须继续检查物化
租约/token；失租后一律停止提交晚到成功结果，保留 Attempt/Workflow 现场进行对账，不自动
重放 Handler 或外部操作。

每项 Capability 必须显式配置 `CapabilityCompletionPolicy`。Workflow Primary 和所有写操作
使用 `RETURN_IMMEDIATELY`；明确允许组合的读取能力才使用
`CONTINUE_UNTIL_EXPLICIT_FINISH`，并由 `service_finish` 引用最后一个真实执行结果结束。
普通 `AIMessage.content` 永远不能成为成功结果。每次 Capability Tool Call 用
`ServiceCapabilityAttempt` 记录输入、执行阶段和副作用证据；长期 Primary Run 只投影真实
Workflow Task，执行后异常先通过只读 `WorkflowCapabilityStateProbe` 对账。
Service/Workflow Catalog 必须同时审计模型可见输入和成功输出，拒绝 `Any`、裸
`dict[str, Any]` 和开放对象；Repository 为跨领域复用保存的通用 Patch 或审计对象必须先
投影成领域专属、强类型的 Capability 结果，不能直接进入 Agent 上下文。ServiceAgent 模型
上下文必须同时限制历史数量、单个 Run 的 input/output 大小和总 JSON 大小；完整 Repository
状态仍用于审计和故障日志，不能因为模型投影压缩而删除。
Capability 的完整 `input_model` 校验失败时，Runtime 必须在 Handler 执行前返回结构化
`REPAIR_REQUIRED`：模型可见的 Capability Tool 公共外壳固定使用 `capability_input` 和
`selection_reason`，不得恢复旧的 `arguments` / `reason` 同名外壳。每项错误必须包含从完整
Tool 根开始的 `path`、`json_pointer`、业务相对路径、稳定错误码、`required_action`、
`preserve_paths`、父对象允许字段、最小正确结构和通俗说明，供 `ServiceAgent` 在独立输入
修正预算内重新生成完整 Tool 参数。失败的内部 `ToolMessage` 必须使用 `status=error`；停滞
指纹只使用错误路径、错误码和修正动作，不能把随机 Attempt ID、错误原值或异常正文混进去。
已经由受控 Continuation 确定唯一 Workflow Interaction 时，可用
`model_input_schema_projector` 只向模型展示对应 Action/Answer 分支和真实 ID，但 Runtime 仍必须
用完整 `input_model` 校验。Provider 严格 Tool Schema 只能通过 `strict_tool_schema` 显式打开，
不得假设任意 OpenAI 兼容模型都支持。此校验节点采用“诊断完整性
优先”：日志必须同时记录完整 `ServiceRequest`、用户原话、Capability Tool Call、原始
arguments、ServiceAgent 发送给模型的完整消息历史、完整 `AIMessage` 模型响应、业务 Schema、
Pydantic 原始错误正文/明细和堆栈；内部修正 ToolMessage 也要携带被拒绝的 arguments 与原始
Pydantic 错误。以上日志会包含客户业务数据，部署方必须限制日志读取权限、保存时长和外发
范围，不得再通过代码脱敏导致排查信息缺失。

任何会让 Workflow 进入 `FAILED` 的最深层路径都必须创建并持久化同一个强类型
`WorkflowFailure`，不只包括 Handler，还包括 Result Contract、Evaluator/Human prompt
builder、Loop 耗尽、Supervisor、Workflow Run 用量归集和 child 对账。真实 Step 存在时填写
完整 Step 身份；任务级失败不得伪造节点。Run、Supervisor、父 Subworkflow、Service Probe
和 Adapter 只能复制根因并保持 `failure_id`。提交终态失败前若仍没有根因，统一围栏必须记录
`workflow_terminal_failure_detail_missing` 和完整 Task 快照，以暴露遗漏的原始失败分支。

`TaskInstance.input_data` 可能同时含有业务输入和 Workflow 编排层的
`__workflow_parent__` 等保留字段。完整任务快照继续用于 Repository、恢复、身份校验和审计；
Handler、Evaluator、Dispatch Rule、WorkflowAgent 的 Dispatch/Subworkflow 请求以及新建
`WORKFLOW_RUN` 必须统一使用 `TaskTreeOrchestrator.business_input_snapshot()` 或
`business_task_snapshot()`。不要把内部字段加入领域 Model，也不要在各垂直领域分别手写
`pop`；投影失败必须记录 `workflow_business_input_projection_failed` 的完整 JSON 现场并继续
抛出。

Subworkflow handoff 必须作为调用边上的显式策略保存：直接 Subworkflow Step 和 Dispatch
Subworkflow 候选都使用 `SubworkflowCallDefinition(target, handoff)`，并强制选择
`SubworkflowHandoffMode.MAPPER` 或 `LLM`，不得提供默认模式、混合模式或失败后自动回退。
可从父业务输入、固定依赖输出、冻结记忆或迭代反馈确定性形成的 child 输入必须使用父
Workflow 局部注册的 `SubworkflowInputMapper`；Catalog 在启动期校验 Mapper 绑定，Mapper
只能读取业务投影深拷贝并返回封闭的 `SubworkflowInputMapperResult`，不得执行外部副作用或
生成 owner/subject/root/parent/depth/`__workflow_parent__`。Mapper 与 LLM 的结果都必须通过
child 精确 `TaskDefinition.input_model` 并保存统一 `SubworkflowHandoffDecision`；Mapper 路径
不产生模型消息或 Usage，异常和 child 校验失败必须形成真实 Step 的 `WorkflowFailure`，不能
伪装成 `REQUEST_INPUT` 或转交 LLM。Node 新 iteration 和 Workflow 新 Run 重新执行 handoff，
同轮补充输入也使用最新业务事实重跑当前策略。

DeerFlow 业务 Adapter 使用 LangChain 公开接口直接返回普通 `ToolMessage`，不创建额外
`AIMessage`，也不返回 `Command(goto=END)`。该消息同时带有模型可见 `content`、可信
`artifact` 和明确的 `success/error` 状态。同一 Lead Run 由持久化
`ServiceRequestReceipt` 防重；下一轮 Continuation 只从紧邻上一用户轮次、属于同一服务的
受控 `ToolMessage.artifact` 读取，随后仍由服务端复核 owner、scope、Run 和 Interaction 的
`PENDING` 状态。不要跨历史轮次搜旧 Interaction ID，也不要修改 DeerFlow 固定图来实现业务
等待。可信入站 `ServiceInteractionContinuation` 是执行顺序门：`ServiceAgent` 第一轮只能
绑定精确的 `service_resolve_interaction`，Interaction ID、回答类型和 Selection 候选值均由
持久化待答项收窄，普通 Capability 和结束 Tool 不得参与竞争。入站 Continuation 在同一次
`ServiceAgent` Run 内只能消费一次：原始 `ServiceRequest` 保留审计，Interaction 成功落盘
后，同轮后续 Capability 使用清除了 Continuation 的有效请求并刷新本地待答投影。批准
Confirmation 后只允许执行其完整规范化参数指向的 deferred Capability；拒绝后必须移除旧
deferred Capability，再由领域 availability 收窄可用操作。Prompt 只能解释语义，不能替代
上述装配约束。

Business tools decorated with `@tool(parse_docstring=True)` use Google-style `Args:`
sections. Keep JSON examples outside `Args:` so LangChain does not parse JSON keys as
function parameter names during module import.

Insurance plan recommendation V14 is a breaking replacement composed of three definitions:
the 9-node `insurance-plan-recommendation`, the 6-node
`insurance-plan-objective-design`, and the 5-node
`insurance-plan-subjective-adjustment`. The main Workflow freezes the formal profile and
one API-loaded existing-policy snapshot, reconciles their differences, completes and
confirms task-local customer context, invokes both children through deterministic MAPPER
handoffs, and assembles `FinalInsurancePlanDeliverable`. It never archives or writes the
task-local profile back to `CustomerProfile`. `customer_type` and `focus_topic` are optional
fields of the formal profile document, but V14 uses task snapshots unless another service
later performs an explicitly requested write.

V14 `load-existing-policy-snapshot` is a `DISABLED`/`READ` Skill with `EmptySkillInput`.
It uses the startup-injected `ExistingPolicySnapshotSource` to POST the task's exact
`customer_id + as_of` to the URL in the root `config.yaml` business section. The Adapter
must validate root and nested customer identity, exact `as_of`, and policyholder/insured
member IDs against the same frozen formal profile used by M1. It returns
`source_snapshot + normalized_snapshot`; both live only in `TaskRepository`, and
`source_snapshot` is not raw HTTP bytes. Do not retry automatically, treat failure as an
empty policy list, or fall back to AI/Mock generation. API failures must become stable
typed Workflow failures; API recovery requires a new task. The common HTTP client owns
transport, total timeout, response-size, status and JSON parsing only; insurance mapping
stays in the domain Adapter.

The objective child produces one complete candidate per Workflow Run. Its product snapshot
is generated once per root task, contains only China Ping An products in the temporary V14
data-source implementation, and is reused unchanged by later objective Runs. Python
Handlers own IDs, fingerprints, trusted references, totals, annualized existing premiums,
the budget calculation, and validation warnings; LLM Drafts own only business judgments.
G06 evaluates `existing future annual premium + new annual premium` against
`annual_budget.maximum_amount * 1.10`; the objective Workflow may create at most three
complete Runs. Do not restore the removed `insurance-plan-pricing-convergence`, multiple
complete tiers in one Tool Call, or V11 payload compatibility.

The subjective child keeps confirmed customer facts, topic, budget, and source snapshots
immutable while allowing all plan fields to change. It combines G10 evidence-bounded claim
checks with G07 structure advice, recalculates the adjusted plan deterministically, and may
create at most five complete Runs. Only severe conflicts provable from frozen typed facts,
product fields, or deterministic rules block a candidate; other uncertainty remains Review
advice or a validation warning. Stage-2 customer-context Review is separately limited to
three Candidates. All plan and context snapshots live only in `TaskRepository`.

Capabilities that start a subject-bound Workflow must resolve the subject before creating
the `TaskInstance`. `TaskDefinition.requires_subject=True` makes that creation-time contract
explicit for roots, Subworkflow children, and Workflow Runs. `subject_id` is then immutable:
Workflow Nodes and Handler results must not bind or replace it later. The common Service
Runtime checks only non-empty, stable, cross-object subject identity; domain prerequisites
such as an accessible customer profile belong in the domain TargetPolicy/Service. Action
unions may resolve a subject from `start` input while returning `None` for follow-up Actions,
provided TargetPolicy returns the existing Invocation/Run subject. A pre-Capability
`service_request_user_input` must not inherit an unrelated focused Invocation.

During V14 `review-customer-context`, edits remain inside the Workflow Review and may change
only fields the insurance salesperson explicitly named. Do not route that request to the
standalone customer-profile service, derive additional profile changes, or restore the old
`PlanReviewCustomerProfileWritePolicy` / `archive-profile` path. Stage-4 Review requests
that try to change confirmed customer facts, topic, or budget are rejected before Workflow
execution; a genuinely changed context requires a new plan task.

## Commands: Root vs. Module

**Root `make` targets drive the whole stack** (run from the repo root):

```bash
make setup       # Interactive setup wizard (recommended for new users)
make doctor      # Check configuration and system requirements
make support-bundle  # Generate redacted troubleshooting summary, AI issue draft, and optional zip
make config      # Generate local config files from the examples
make check       # Check that required tools are installed
make install     # Install all dependencies (frontend + backend + pre-commit hooks)
make dev         # Start all services with hot-reload (Gateway + Frontend + Nginx)
make start       # Start all services in production mode (local, optimized)
make stop        # Stop all running services
make up / down   # Build/stop the production Docker stack (browser at localhost:2026)
make docker-start / docker-stop / docker-logs   # Docker development environment
```

Run `make help` for the full list.

**Per-module commands drive a single module** (run inside that module):

```bash
# Backend (see backend/AGENTS.md for the full set)
cd backend && make dev        # Gateway API with reload (port 8001)
cd backend && make test       # Backend test suite
cd backend && make lint       # ruff check
cd backend && make format     # ruff format

# Frontend (see frontend/AGENTS.md for the full set)
cd frontend && pnpm dev       # Dev server with Turbopack (port 3000)
cd frontend && pnpm check     # Lint + type check (run before committing)
cd frontend && pnpm test      # Unit tests
```

Rule of thumb: **root `make` = the full application**; **`backend/Makefile` and `frontend/`
(`pnpm`) = per-module work.**

## Where to Go Next

- Backend work → **[backend/AGENTS.md](backend/AGENTS.md)**
- Frontend work → **[frontend/AGENTS.md](frontend/AGENTS.md)**
- Business Tool / Agent protocol work →
  **[business/docs/development-standards/TOOL_CALL_RELIABILITY_GUIDE.md](business/docs/development-standards/TOOL_CALL_RELIABILITY_GUIDE.md)**
- Business Workflow Blueprint trial work →
  **[business/docs/development-standards/WORKFLOW_BLUEPRINT_AUTHORING_GUIDE.md](business/docs/development-standards/WORKFLOW_BLUEPRINT_AUTHORING_GUIDE.md)**
- Setup & install → **[Install.md](Install.md)**, **[CONTRIBUTING.md](CONTRIBUTING.md)**
- Project overview & usage → **[README.md](README.md)** (translations: `README_zh.md`,
  `README_ja.md`, `README_fr.md`, `README_ru.md`)
- Security policy → **[SECURITY.md](SECURITY.md)**
- Changes → **[CHANGELOG.md](CHANGELOG.md)**

## Cross-Cutting Conventions

These apply repo-wide; module guides own the module-specific detail.

- **Documentation update policy** — keep docs in sync with code: update `README.md` for
  user-facing changes and the relevant `AGENTS.md` for development/architecture changes in
  the same change set.
- **Test-driven development** — features and bug fixes ship with tests. Backend tests live
  in `backend/tests/` (TDD is mandatory there; see [backend/AGENTS.md](backend/AGENTS.md));
  frontend tests live in `frontend/tests/`.
- **Format before pushing** — run `make format` (backend) / `pnpm check` (frontend). Backend
  CI enforces `ruff format --check`, so formatting must be clean before a push.
- **Canonical JSON for unordered collections** — a business Pydantic Model may keep
  `set` / `frozenset` semantics in Python, but any such field crossing Workflow Tool,
  persistence, or canonical JSON boundaries must define a deterministic JSON serializer
  using a stable business sort key. Do not weaken global JSON list-order comparisons to
  accommodate unordered domain collections.
