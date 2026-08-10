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
│   ├── docs/                          # Product, architecture, and work-progress documentation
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
`reason`, with the current input/dependency/iteration snapshot remaining authoritative.
`ConvergencePolicy.pass_feedback_to_producer` only controls the next Producer projection:
when false, keep the authoritative `IterationRecord` / `LoopExecution` feedback intact and
redact the current Node's evaluation text from Handler task snapshots; Workflow-level false
must create the next `WORKFLOW_RUN` without `workflow_feedback`.

Business services that associate `SubjectMemoryModule` instances must build one
`SubjectMemoryCatalog` at startup and pass it to
`WorkflowTaskService(memory_catalog=...)`. The workflow layer persists the resulting
`TaskMemoryContext` only on the root `TaskInstance`; Subworkflow children and Workflow Runs
resolve it through `root_task_id` at execution time. Do not put system-loaded memory back in
business `input_data`, duplicate it into child payloads, or refresh it on ordinary `advance`.
After an explicitly approved domain write succeeds, `refresh_memory_context()` may restart
the same task only when it is a root `WAITING_INPUT` task whose DAG contains plain
`NONE`/`READ` Skill steps and no Router, Subworkflow, Node Convergence, or write effect; the
whole DAG is invalidated so one result never mixes memory versions. Start a new task for more
complex workflows. `WorkflowAgentDefinition.include_memory_context` controls AI visibility
separately and defaults to `False`.

主体记忆的公共模块分成两层：`SubjectMemoryModule` 只负责类型化读取和任务快照，
`MutableSubjectMemoryModule` 统一负责创建、读取、整文档更新、逻辑删除和 Candidate 分流。
新增可写记忆时应提交完整 Pydantic 文档，并通过领域钩子校验正文身份和来源；不要为每种
记忆重复封装 Repository Patch，也不要向调用方增加通用字段级 ADD/REPLACE/REMOVE。
`delete_document()` 是带 `expected_version` 的逻辑删除，会保留最后快照和 revision；它
不是跨任务事件、旧 `TaskMemoryContext` 和审计历史的隐私数据物理清除。本次表结构按断代
方案直接修改 `0001_business_schema.py`，旧业务数据库不能原地升级。

Business tools decorated with `@tool(parse_docstring=True)` use Google-style `Args:`
sections. Keep JSON examples outside `Args:` so LangChain does not parse JSON keys as
function parameter names during module import.

Insurance plan recommendation V8 retains V3's single `balanced` tier and V4's
profile-review conflict recovery. It treats
`CustomerProfile.coverage_needs.*.target_amount` as a comparison baseline, not an
immutable allocation total. The LLM Draft contains only judgments it must make; Python
Handlers derive adjusted dimension totals, allocation scope, names, existing coverage,
gaps, ordering, and premium totals. Missing dimensions, member coverage, adjustment
factors, explanations, product coverage, claims explanations, and budget deviations are
persisted as `validation_warnings` for Review instead of terminating the task. Only
unparseable data, negative amounts, unsafe unknown/ambiguous references, protected
profile writes, and profile concurrency conflicts remain hard failures. Product insurer
remains strictly `中国平安`. Do not reintroduce exact line-level existing-coverage
allocation, mandatory per-member totals, exact product/claim coverage, or maximum-budget
business failures. V2's single Tool Call for three complete tiers exceeded the provider
output limit; do not restore multiple complete tiers without chunked generation and
deterministic assembly. The stage-4 premium Review must deterministically render every
normalized Ping An product, insured member, linked allocation responsibility, insured
amount, premium, and term from `PremiumPlanOption.products`; do not replace that list
with only a product count or infer dimension coverage from stage 3 alone.

V8 extracts allocation plus premium calculation into the
`insurance-plan-coverage-pricing` subworkflow. Its strong input contract contains the
archived profile, confirmed budget, and confirmed existing-coverage snapshots; its sole
formal result is `CoveragePricingResult`. Allocation uses Node Convergence and premium
review uses Workflow Convergence, so a premium revision creates a fresh workflow run
instead of rewinding step IDs. Do not merge those nodes back into the main DAG or restore
`ReviewPolicy`/physical rewind behavior.

During `review-profile-draft`, profile edits must stay inside the Workflow Review and
may change only fields the user explicitly named; do not call
`insurance_update_customer_profile` or derive other profile targets. The standalone
update Tool enforces this boundary by checking the focused insurance task first and
then same-thread tasks for the same customer. `archive-profile` keeps optimistic
locking: concurrent versions are top-level three-way merged and shown for explicit
confirmation, never silently overwritten or failed merely because the version changed.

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
