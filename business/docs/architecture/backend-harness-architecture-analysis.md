# DeerFlow Backend Harness 架构说明

> 本文描述 `backend/packages/harness` 下的 `deerflow-harness`：一个可独立发布、领域无关的 Agent 框架包。业务工作流、主体记忆及保险集成现位于兄弟包 `business/`，不属于 Harness。

## 1. 定位与依赖边界

Harness 的导入前缀是 `deerflow.*`。它提供 Agent 运行、工具、模型、沙箱、MCP、技能、子 Agent、持久化和终端 UI 等通用能力，但不包含 FastAPI、IM 平台实现或保险等业务领域代码。

```text
app.*  ───────▶ deerflow.*     允许：应用层使用 Harness
deerflow.* ──X─▶ app.*         禁止：Harness 不依赖应用层
```

这个边界由 `backend/tests/test_harness_boundary.py` 用 AST 扫描强制执行。应用可以通过 `config.yaml` 的字符串反射加载例如 `business_platform.integrations.deerflow.tools:*` 的工具；这不构成 Harness 对 App 的 Python 依赖。

## 2. 运行总览

```mermaid
flowchart TD
    Caller["Gateway / DeerFlowClient / TUI"] --> RM["RunManager"]
    RM --> Worker["runtime.runs.worker.run_agent"]

    Worker --> Factory["make_lead_agent"]
    Factory --> Model["create_chat_model"]
    Factory --> Tools["get_available_tools"]
    Factory --> Prompt["apply_prompt_template"]
    Factory --> Middleware["build_middlewares"]
    Model & Tools & Prompt & Middleware --> Graph["LangChain create_agent / LangGraph"]

    Graph <--> State["ThreadState + reducers"]
    Graph --> LLM["LLM provider"]
    LLM --> Calls["tool calls"]
    Calls --> Sandbox["Sandbox tools"]
    Calls --> MCP["MCP tools"]
    Calls --> Community["Community / ACP tools"]
    Calls --> Subagents["task → SubagentExecutor"]

    Worker --> Bridge["StreamBridge → SSE / StreamEvent"]
    Worker --> Journal["RunJournal"] --> Events["RunEventStore"]
    Worker --> Checkpointer["LangGraph Checkpointer"]
    Worker --> Runs["RunStore / ThreadMetaStore"]

    Middleware --> MemoryQueue["MemoryMiddleware → debounce queue"]
    MemoryQueue --> Memory["MemoryUpdater → memory.json"]

    App["业务应用层"] --> Workflows["WorkflowEngine"]
    App --> SubjectMemory["SubjectMemoryRepository"]
    Workflows & SubjectMemory --> Database["SQLite / PostgreSQL"]
```

一次 Run 的主流程如下：

1. `RunManager.create_or_reject()` 创建 `RunRecord`，处理同一线程的拒绝、打断或回滚策略。
2. `runtime/runs/worker.py::run_agent()` 安装 thread/run/user 上下文、配置快照、追踪回调和 `RunJournal`。
3. `make_lead_agent()` 解析模型、技能权限、计划模式、子 Agent 开关与自定义 Agent 配置。
4. Agent Factory 组装模型、提示词、工具、MCP 延迟工具目录和中间件，然后调用 `create_agent(..., state_schema=ThreadState)`。
5. Worker 调用图的 `astream()`，把 LangGraph 的 `values`、`messages`、`custom` 等事件转换为 StreamBridge 事件。
6. Run、模型、工具、Token 和子 Agent 步骤被分别写入状态、事件存储和持久化表；最终同步线程标题与 Run 状态。

## 3. 模块地图

| 模块 | 职责 | 关键入口 |
|---|---|---|
| `agents/` | Lead Agent、状态、提示词和中间件组合 | `lead_agent/agent.py::make_lead_agent`、`build_middlewares`、`factory.py::create_deerflow_agent` |
| `agents/thread_state.py` | LangGraph 对话状态与并发 reducer | `ThreadState`、`merge_artifacts`、`merge_promoted`、`merge_delegations`、`merge_skill_context` |
| `agents/middlewares/` | 输入、上下文、总结、工具错误、安全、标题、Token 等横切逻辑 | `tool_error_handling_middleware.py::_build_runtime_middlewares` |
| `agents/memory/` | LLM 尽力提取的用户长期记忆 | `MemoryUpdater`、`MemoryUpdateQueue`、`FileMemoryStorage` |
| `models/` | 由配置反射创建模型，并适配厂商差异 | `factory.py::create_chat_model`、`VllmChatModel`、`PatchedChat*` |
| `tools/` | 配置工具、内建工具、MCP/ACP 与延迟工具搜索的总装 | `tools.py::get_available_tools`、`tool_search` |
| `sandbox/` | 沙箱接口、Provider 生命周期、本地实现、命令和文件工具 | `Sandbox`、`SandboxProvider`、`SandboxMiddleware`、`LocalSandboxProvider` |
| `community/` | 可选搜索、抓取与远程沙箱实现 | AIO/E2B Sandbox、Tavily、Jina、Firecrawl、DDG、Brave、SearXNG 等 |
| `subagents/` | 子 Agent 配置、注册、后台执行、状态和步骤事件 | `SubagentExecutor`、`task_tool`、`capture_new_step_messages` |
| `mcp/` | 多 MCP 服务器客户端、会话池、OAuth、缓存和工具转换 | `get_cached_mcp_tools`、`MCPSessionPool`、`OAuthTokenManager` |
| `skills/` | `SKILL.md` 扫描、解析、安装、校验、权限和工具策略 | `LocalSkillStorage`、`parse_skill_file`、`resolve_slash_skill` |
| `runtime/` | Run 生命周期、流桥、事件、checkpoint、store、序列化 | `RunManager`、`run_agent`、`StreamBridge`、`RunJournal` |
| `persistence/` | DeerFlow 应用表的 SQLAlchemy/Alembic 持久化 | `init_engine`、`bootstrap_schema`、`RunRepository`、`ThreadMetaRepository` |
| `workflows/` | 跨对话可暂停/恢复的版本化 DAG、统一交互与任务焦点控制面 | `WorkflowEngine`、`WorkflowInteraction`、`TaskDefinition`、`TaskInstance`、`SqlTaskRepository` |
| `subject_memory/` | 权威、版本化、按主体隔离的业务文档 | `SubjectMemoryRepository`、`apply_json_pointer_patch`、`propose_candidate` |
| `uploads/` | 上传目录、文件名、遍历和链接攻击防护 | `ensure_uploads_dir`、`open_upload_file_no_symlink` |
| `guardrails/` | 工具调用前的授权与策略控制 | `GuardrailMiddleware`、`GuardrailProvider`、`AllowlistProvider` |
| `tracing/` | LangSmith/Langfuse 回调和 trace 元数据 | `build_tracing_callbacks`、`build_langfuse_trace_metadata` |
| `client.py` | 无 HTTP 的进程内 SDK | `DeerFlowClient.chat`、`DeerFlowClient.stream` |
| `tui/` | 基于 `DeerFlowClient` 的 Textual 终端 UI | `cli.py::main`、`view_state.py::reduce` |
| `config/` | 配置模型、路径解析、热更新边界 | `get_app_config`、`reload_boundary.py` |
| `reflection/` | 从配置字符串动态加载类或变量 | `resolve_class`、`resolve_variable` |
| `utils/` | 文件转换、消息、可读性、网络与时间工具 | `convert_file_to_markdown` 等 |

## 4. Lead Agent 与中间件

`agents/lead_agent/agent.py::make_lead_agent` 是配置驱动的入口。它选择模型，加载可用工具，生成系统提示词，并根据运行时配置构造中间件链。

共享基础链由 `_build_runtime_middlewares()` 构造：

```text
InputSanitization
→ ToolOutputBudget
→ ThreadData
→ Uploads（仅主 Agent）
→ Sandbox
→ DanglingToolCall
→ LLMErrorHandling
→ Guardrail（可选）
→ SandboxAudit
→ ToolErrorHandling
```

Lead Agent 随后追加：

```text
DynamicContext
→ SkillActivation
→ DurableContext
→ Summarization（可选）
→ Todo（计划模式）
→ TokenUsage（可选）
→ Title
→ Memory
→ ViewImage（视觉模型）
→ DeferredToolFilter（可选）
→ SystemMessageCoalescing
→ SubagentLimit（可选）
→ LoopDetection（可选）
→ TokenBudget（可选）
→ Custom middlewares
→ SafetyFinishReason（可选）
→ Clarification（必须最后）
```

顺序是架构契约的一部分：

- `ThreadData` 必须在 `Sandbox` 前，以先建立用户/线程隔离目录。
- `DurableContext` 必须在 `Summarization` 前，以保留子任务和已读技能的可持续上下文。
- `SystemMessageCoalescing` 兼容只接受首条 system message 的模型服务。
- `Clarification` 通过 `Command(goto=END)` 中断图，因而必须位于尾部。

## 5. ThreadState 与三类记忆

`ThreadState` 在普通 LangGraph messages 之外保存：

- `sandbox` 与 `thread_data`：隔离运行环境。
- `title`、`artifacts`、`todos`、`uploaded_files`、`viewed_images`：UI 和文件状态。
- `promoted`：按 MCP catalog hash 隔离的已提升延迟工具。
- `delegations`：子任务台账，终态不允许被降级。
- `skill_context`：已激活/读取的技能引用，而不是完整 `SKILL.md` 正文。
- `summary_text`：总结后的 durable channel，而不是伪造的历史消息。

项目中有三种语义不同的“记忆”：

| 类型 | 存放处 | 语义 |
|---|---|---|
| 对话状态 | `ThreadState` + LangGraph Checkpointer | 精确、按线程、可恢复的图状态。 |
| 用户长期记忆 | `agents/memory/` + 用户目录中的 `memory.json` | LLM 尽力提取的偏好和事实，不应当作权威业务资料。 |
| 主体业务记忆 | `subject_memory/` | `(owner_id, subject_id, memory_type)` 范围内的权威、版本化 JSON 文档。 |

用户长期记忆由 `MemoryMiddleware` 入队，经 debounce 后由后台 LLM 提取，并以原子文件替换写入。日期作为系统上下文注入；可能受用户影响的记忆数据以隐藏 HumanMessage 形式注入，避免获得 system 权限。

主体业务记忆要求 JSON Pointer patch、`expected_version` 比较交换、追加式修订历史和严格 owner 过滤。模型推断只能先写入候选记录，必须由人工接受后才影响当前快照。

## 6. 工具、沙箱、MCP 与技能

### 工具

`get_available_tools()` 汇总由配置反射获得的工具、内建工具、MCP 工具、ACP 工具及可选的 `task` 工具。随后会依据技能的 `allowed-tools` 做过滤。启用 `tool_search` 时，MCP schema 会延迟暴露；只有在工具搜索后被提升的工具才会绑定到模型。

常见内建能力包括：

- 文件呈现、澄清请求、图像查看；
- 沙箱的 `bash`、`ls`、`glob`、`grep`、`read_file`、`write_file`、`str_replace`；
- 子任务委派 `task`；
- 自定义 Agent 的初始化和更新工具。

### 沙箱

`Sandbox` 是统一的命令和文件接口，`SandboxProvider` 管理 acquire/get/release 生命周期。默认本地 Provider 的线程沙箱标识实际形如：

```text
local:{user_id}:{thread_id}
```

它将 `/mnt/user-data/{workspace,uploads,outputs}`、`/mnt/acp-workspace` 和 `/mnt/skills` 映射到本机的线程隔离目录。宿主 bash 不是安全隔离边界，因此默认不向模型暴露；生产隔离应使用 Docker/AIO/Kubernetes 等 Provider。

### MCP

- MCP 工具惰性初始化，并在 `extensions_config.json` 改动时失效缓存。
- stdio 会话按 server 与 `user_id:thread_id` 隔离，并在该线程 workspace 下启动。
- HTTP/SSE 支持 OAuth client-credentials 和 refresh-token。
- MCP 返回的本地路径仅在位于当前线程 user-data 树内时才翻译成虚拟路径。

### 技能

- `LocalSkillStorage` 扫描 `skills/public` 和 `skills/custom`。
- 系统提示词仅列出技能元数据；严格的 `/skill-name task` 由 `SkillActivationMiddleware` 在当前轮注入正文。
- `.skill` 安装器防范 Zip Slip、绝对路径、符号链接和 Zip Bomb，并对可执行内容做安全扫描；扫描不可靠时采用 fail-closed。

## 7. 子 Agent

子任务调用链：

```text
task tool
→ 继承父任务的用户、线程、模型、工具组和技能权限
→ 移除 task，禁止递归委派
→ SubagentExecutor
→ 子 Agent 图 astream(values)
→ task_started / task_running / task_completed|failed|timed_out
→ 父 Agent 收到 ToolMessage
```

内建类型为 `general-purpose` 和 `bash`，也可通过配置扩展。子 Agent 使用新的 `ThreadState`，但共享父任务的 sandbox/线程数据；它们显式 `checkpointer=False`，因此是一次性执行单元而非可独立恢复会话。并行委派由 `SubagentLimitMiddleware` 限制为最多 3 个。

子 Agent 的 assistant/tool 步骤会被转换为 `subagent.start`、`subagent.step`、`subagent.end` 事件并批量存入 RunEventStore，供前端在任务卡片中流式显示和历史回填。

## 8. 持久化与工作流

需要区分三套存储所有权：

1. **LangGraph Checkpointer**：保存图的 checkpoint。
2. **LangGraph BaseStore**：图运行时的通用 store。
3. **DeerFlow persistence**：保存 `runs`、`threads_meta`、`feedback`、用户、频道连接、运行事件、工作流和主体记忆等应用数据。

Alembic 只管理 DeerFlow 自有表，并明确排除 LangGraph 的 checkpoint 表。`bootstrap_schema()` 支持空数据库、历史未版本化数据库和已版本化数据库三种启动路径；PostgreSQL 用 advisory lock，SQLite 主要适合单实例或开发场景。

`workflows/` 是领域无关、跨对话的任务控制面，并不接管聊天循环：

- `TaskDefinition` 是不可变、版本化 DAG，可显式包含 Skill 或固定版本子流程；加载时拒绝未知依赖、循环和跨定义子流程环。
- `SkillDefinition` 声明输入、输出、工具、副作用、超时和重试策略。
- `WorkflowEngine.advance()` 将相互独立的 ready Skill 并行执行，并以持久化 task-ID 队列创建/推进子流程，在输入、确认、选择或 child 屏障处停止。
- `TaskInstance` 保存输入、步骤输出、带稳定 ID 的 `WorkflowInteraction`、任务树谱系和乐观锁 revision；child 完成输出会投影回父步骤。
- `DISPATCH` 节点只能在声明期白名单中选择一个固定 Skill/子流程版本：`selector` 明确采用 Rule、LLM 或二者组合，`confirmation` 独立决定总是确认、仅歧义时确认或从不确认；Rule-only 路径不会调用模型。
- UI/Agent 通过 `get_pending_interactions()` 与 `respond_to_interaction()` 精确读取/投递跨轮交互；`TaskFocusRepository` 独立保存 owner + 会话范围的导航焦点，不影响 DAG 或聊天 Run。
- `suspend()` 与 `cancel()` 分别原子传播至未终态受管 child；`resume()` 只恢复指定任务，同一线程可同时存在多个业务任务。

Repository 不应直接暴露给 LLM Tool；应用层应以领域服务封装 owner 校验与业务语义。

## 9. 配置、嵌入式客户端与可观测性

- `config.yaml` 管模型、工具、sandbox、记忆、总结、子 Agent、Token、数据库和追踪等。
- `extensions_config.json` 管 MCP server 与技能开关。
- `get_app_config()` 使用路径、文件元数据和内容签名进行热重载。
- 模型、工具、标题、总结、记忆等通常可在下一条消息生效；`database`、`checkpointer`、`run_events`、`stream_bridge`、`sandbox`、`channels` 等基础设施字段需要重启。
- `DeerFlowClient` 在不启动 FastAPI 的情况下复用同一 Agent 图，提供聊天、流、模型、MCP、技能、记忆、上传和产物能力。
- `tracing/` 将 LangSmith/Langfuse 回调挂在图调用根部，确保一个 Agent Run 中的图节点、模型和工具成为同一 trace 的子 span。

## 10. 测试重点

| 目标 | 代表测试 |
|---|---|
| Harness/App 依赖防火墙 | `test_harness_boundary.py` |
| Agent 组装与状态 reducer | `test_create_deerflow_agent.py`、`test_thread_state_reducers.py` |
| 总结与 durable context | `test_durable_context_middleware.py`、`test_summarization_summary_text.py` |
| 沙箱与用户隔离 | `test_local_sandbox_virtual_path_contract.py`、`test_sandbox_tools_security.py` |
| MCP 与延迟工具 | `test_mcp_session_pool.py`、`test_deferred_promotion_integration.py` |
| 子 Agent | `test_subagent_executor.py`、`test_subagent_step_events.py` |
| 记忆、工作流和主体记忆 | `test_memory_*_user_isolation.py`、`test_workflow_runtime.py`、`test_subject_memory_repository.py` |
| Run/持久化/迁移 | `test_run_manager.py`、`test_persistence_bootstrap*.py` |
| event loop 阻塞门禁 | `backend/tests/blocking_io/` |

## 11. 代码核查注记

- `backend/AGENTS.md` 中对本地线程 sandbox ID 的简写与当前实现不同：代码已包含 `user_id`，即 `local:{user_id}:{thread_id}`。
- 后端指南曾描述子 Agent 为“双线程池”；当前实现的关键并发结构是一个 3 worker scheduler pool 加一个长期运行的独立 asyncio event-loop 线程。维护该处时应以 `subagents/executor.py` 的实际实现为准。

## 12. 推荐阅读顺序

1. `agents/lead_agent/agent.py`：了解 Agent 组装和中间件。
2. `runtime/runs/worker.py` 与 `runtime/runs/manager.py`：了解 Run、流和状态机。
3. `tools/tools.py`、`sandbox/`、`mcp/`、`skills/`：了解模型可调用能力的来源与安全边界。
4. `persistence/`、`workflows/`、`subject_memory/`：了解可恢复状态和业务数据。
5. `client.py` 与 `tui/`：了解脱离 Gateway 的嵌入式使用方式。
