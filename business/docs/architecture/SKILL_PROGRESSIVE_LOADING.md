# DeerFlow Skill 的“按需渐进加载”实现说明

本文依据当前代码解释 DeerFlow 的 skill 如何实现“按需渐进加载”。讨论重点是 Lead Agent 的正常运行路径，并单独标出 slash 激活、长对话摘要、前端与子代理的差异。

## 一句话结论

DeerFlow 的“按需渐进加载”主要是**模型上下文的渐进披露**，而不是启动时完全不读取 skill 文件：

1. 先扫描 skill 并解析 frontmatter，建立名称、描述和路径组成的目录；
2. Lead Agent 的系统提示只带这个目录，不带所有 <code>SKILL.md</code> 正文；
3. 模型判断某个 skill 与任务相关时，才通过 <code>read_file</code> 读取它的主文件；
4. 主文件中引用的脚本、模板、references 等资源继续按需读取或执行；
5. 对话被摘要压缩后，只保留“该 skill 曾被读取”的轻量引用，真正需要细节时再读正文。

因此，它主要节省的是模型输入 token、避免无关工作流干扰，以及避免每一轮都重复携带所有 skill 正文；它不是一个完全懒惰的磁盘索引器。

~~~mermaid
flowchart TD
  A["skills/public 或 skills/custom 中的 SKILL.md"] --> B["发现并解析 frontmatter"]
  B --> C["Skill 元数据：name / description / path / enabled"]
  C --> D["Lead Agent prompt 中的 available_skills"]
  D --> E{"当前请求"}
  E -->|"模型认为 description 匹配"| F["调用 read_file 读取主 SKILL.md"]
  F --> G["ToolMessage 中出现 skill 正文"]
  G --> H["按需读取或执行 references / scripts / templates / assets"]
  E -->|"用户输入 /skill-name task"| I["SkillActivationMiddleware 直接安全读取正文"]
  I --> J["隐藏 HumanMessage 注入当前模型请求"]
  G --> K["DurableContext 记录 name / path / description"]
  K --> L["摘要压缩后仅保留轻量引用"]
  L --> M["以后需要细节时重新 read_file"]
~~~

## 分层总览

| 层级 | 发生的动作 | 模型获得什么 | 是否把完整正文放入 Lead Agent prompt |
| --- | --- | --- | --- |
| 发现 / catalog | 扫描目录、读取并解析每个 <code>SKILL.md</code> 的 frontmatter | 尚未直接给模型 | 否 |
| 初始系统提示 | 生成 <code>available_skills</code> 元数据目录 | 名称、描述、类别、虚拟路径 | 否 |
| 隐式匹配 | 模型自行选择并调用 <code>read_file</code> | 对应主文件的工具结果 | 仅该 skill，且通过 ToolMessage |
| 资源加载 | 模型按主文件说明读取参考资料或运行脚本 | 所需资源 | 仅实际需要的资源 |
| slash 激活 | 中间件直接读取指定主文件 | 隐藏的当前请求上下文 | 是，但不是持久 state 正文 |
| 摘要后续轮次 | 保存轻量引用 | 名称、描述、路径、重新读取提示 | 否 |
| 子代理 | 读取已选中 skill 的全部正文 | 合并后的初始 SystemMessage | 是；这是当前的例外 |

## 1. 发现与元数据索引

### 目录与 Skill 对象

默认目录布局是：

~~~text
skills/
├── public/
│   └── <skill-name>/SKILL.md
└── custom/
    └── <skill-name>/SKILL.md
~~~

<code>Skill</code> 数据类保存：

- <code>name</code>、<code>description</code>、<code>license</code>；
- host 上的 <code>skill_dir</code>、<code>skill_file</code>；
- 相对目录路径和 <code>public</code> / <code>custom</code> 分类；
- 可选的 <code>allowed-tools</code> 与 <code>enabled</code> 状态。

实现位置：

- [Skill 类型](backend/packages/harness/deerflow/skills/types.py)
- [SkillsConfig：host 路径与容器路径配置](backend/packages/harness/deerflow/config/skills_config.py)

<code>skills.path</code> 或环境变量 <code>DEER_FLOW_SKILLS_PATH</code> 决定 host 根目录；<code>skills.container_path</code> 决定模型使用的虚拟路径，默认是 <code>/mnt/skills</code>。

### 扫描行为

[LocalSkillStorage._iter_skill_files](backend/packages/harness/deerflow/skills/storage/local_skill_storage.py) 会在 <code>public</code> 和 <code>custom</code> 下递归查找 <code>SKILL.md</code>：

- 跳过隐藏目录；
- 保留嵌套目录的相对路径；
- 先枚举 public，后枚举 custom；
- 以 skill name 建立临时字典，因此 custom 与 public 同名时 custom 覆盖 public。

例如：

~~~text
skills/public/parent/child/SKILL.md
→ /mnt/skills/public/parent/child/SKILL.md
~~~

### 重要边界：这一步不是“零正文读取”

[parse_skill_file](backend/packages/harness/deerflow/skills/parser.py) 当前对每个发现到的 <code>SKILL.md</code> 调用 <code>read_text(encoding="utf-8")</code>，再从内容开头解析 YAML frontmatter。

通常会提取：

~~~yaml
---
name: data-analysis
description: Use this skill when the user uploads Excel or CSV files ...
license: MIT
allowed-tools:
  - read_file
  - bash
---
~~~

也就是说：

> 代码当前会读取每个 skill 文件以建立 catalog；“渐进”不是完全避免这一磁盘 I/O，而是避免把所有正文送进模型上下文。

[SkillStorage.load_skills](backend/packages/harness/deerflow/skills/storage/skill_storage.py) 随后会使用 <code>ExtensionsConfig.from_file()</code> 合并启用状态、过滤 <code>enabled_only=True</code>、并排序返回。

在 <code>extensions_config.json</code> 没有显式条目时，public/custom skill 默认启用；逻辑见 [ExtensionsConfig.is_skill_enabled](backend/packages/harness/deerflow/config/extensions_config.py)。

## 2. Lead Agent：只向模型展示 metadata catalog

[get_skills_prompt_section](backend/packages/harness/deerflow/agents/lead_agent/prompt.py) 生成系统提示中的 <code>skill_system</code> 和 <code>available_skills</code> 段。每个条目只包含：

~~~xml
<skill>
  <name>data-analysis</name>
  <description>Use this skill when the user uploads Excel ...</description>
  <location>/mnt/skills/public/data-analysis/SKILL.md</location>
</skill>
~~~

这段 prompt 明确要求模型遵循下面的协议：

1. 用户请求匹配某个 skill 的使用场景时，立即读取其主 <code>SKILL.md</code>；
2. 先理解该 skill 的工作流和说明；
3. skill 正文引用同目录的外部资源时，只在执行需要时继续读取；
4. 显式 slash 激活时，主文件正文已被 runtime 注入，无需再读同一文件。

因此 <code>description</code> 就是此设计的“语义索引”。例如 [data-analysis skill](skills/public/data-analysis/SKILL.md) 的 description 明确指出 Excel、CSV、统计、SQL、透视等适用任务；模型先用这些元数据判断是否加载正文。

### 这不是硬路由或 RAG

正常 Lead Agent 路径没有一个“用户消息关键词 → 强制 skill”的固定路由器。实际链路是：

~~~text
frontmatter description
→ 系统提示中的 available_skills
→ LLM 根据任务语义自行判断
→ LLM 决定是否调用 read_file
~~~

所以自动触发质量依赖于：

- frontmatter 的 description 是否精确、覆盖足够的触发语境；
- 模型是否遵循系统提示；
- 当前工具策略中是否仍有 <code>read_file</code>。

对于需要确定性选择的场景，应使用 slash 激活。

### custom agent 白名单

Lead Agent 工厂会根据 custom agent 配置计算 <code>available_skills</code>：

- <code>skills: null</code> 或省略：继承所有 globally enabled skill；
- <code>skills: []</code>：不暴露 skill；
- <code>skills: ["a", "b"]</code>：只暴露白名单。

相关组装逻辑位于 [lead_agent/agent.py](backend/packages/harness/deerflow/agents/lead_agent/agent.py) 的 <code>_available_skill_names</code>、<code>_make_lead_agent</code> 和 <code>build_middlewares</code>。

## 3. 普通隐式加载：模型使用 read_file 读取正文

若模型判断用户请求匹配某个 skill，它会调用类似：

~~~text
read_file(
  path="/mnt/skills/public/data-analysis/SKILL.md",
  description="Read the data analysis workflow"
)
~~~

[read_file_tool](backend/packages/harness/deerflow/sandbox/tools.py) 支持：

- 绝对路径；
- <code>start_line</code> / <code>end_line</code> 的按行读取；
- 针对文本文件的最大输出长度保护。

默认 <code>read_file_output_max_chars</code> 为 50,000，配置见 [config.example.yaml](config.example.yaml)。所以“加载正文”应理解为“请求读取正文，受工具输出上限约束”；非常大的 skill 可使用行范围继续读取。

正文作为 ToolMessage 进入当前 LangGraph 会话。此时模型才会知道该 skill 的具体工作流，例如：

~~~text
用户上传 CSV 并要求分析
→ 模型依据 data-analysis description 选择该 skill
→ 读取 data-analysis/SKILL.md
→ 了解到应调用 scripts/analyze.py
→ 仅在需要时读取支持材料，或直接执行脚本
~~~

没有通用的自动资源解析器会扫描正文中的所有链接、自动读完 <code>references</code> 或自动安装依赖。是否继续读取或执行由模型和 skill 的正文共同决定。

## 4. 显式 slash 激活：绕过模型的相关性猜测

用户可以输入：

~~~text
/data-analysis 分析这份销售 CSV，找出异常值
~~~

[SkillActivationMiddleware](backend/packages/harness/deerflow/agents/middlewares/skill_activation_middleware.py) 会在模型调用前执行以下流程：

1. 严格解析开头的 <code>/skill-name</code>，解析器在 [skills/slash.py](backend/packages/harness/deerflow/skills/slash.py)；
2. 拒绝前导空格、非小写 hyphen-case 名称和保留命令；
3. 检查 skill 是否已安装、已启用、且属于当前 agent 的允许集合；
4. 解析真实路径，并验证其仍在配置的 skills 根目录内；
5. 直接读取该 <code>SKILL.md</code> 的完整内容；
6. 对用户剩余任务和 skill 正文进行 XML 转义；
7. 插入 <code>hide_from_ui=True</code> 的隐藏 HumanMessage；
8. 记录 skill 名、类别、虚拟路径和正文 SHA-256 的审计事件。

slash 的几个关键性质：

- 它是确定性激活：无需让模型先猜测“是否相关”；
- 主 <code>SKILL.md</code> 正文由中间件直接注入，模型不需要再读同一文件；
- 该正文引用的支持资源仍是按需加载；
- 注入是 request 级上下文，不直接作为 skill 正文写回 <code>ThreadState</code>；
- 异步路径用 <code>asyncio.to_thread</code> 执行同步的扫描和读取，避免阻塞事件循环。

这也是为什么 slash 激活绕过了普通 <code>read_file</code> 的 50,000 字符工具返回上限；它直接以 host-side <code>read_text()</code> 读取，再受模型实际上下文窗口约束。

前端只负责提升可用性，而不负责授权或加载正文：

- [frontend/src/core/skills/api.ts](frontend/src/core/skills/api.ts) 的 <code>loadSkills()</code> 请求 <code>GET /api/skills</code>，只获得 metadata；
- 输入框根据已启用的 name 展示 slash 建议；
- 选择建议后，只是把输入文本改成 <code>/skill-name </code>；
- 正文读取、enabled 检查、白名单检查都仍由后端 middleware 做。

## 5. 长对话与摘要：正文降级为可重读引用

普通隐式加载后，完整 <code>SKILL.md</code> 会先存在于消息历史的 ToolMessage 中。若持续把这些正文保留到每一轮模型输入，长对话的 token 成本会持续增长；若摘要时直接丢弃，又会让模型忘记已经采用过的工作流。

[DurableContextMiddleware](backend/packages/harness/deerflow/agents/middlewares/durable_context_middleware.py) 处理这一平衡：

1. 在 summary 压缩前扫描 AI 的工具调用与配对 ToolMessage；
2. 只识别位于 <code>skills.container_path</code> 下、文件名为 <code>SKILL.md</code> 的成功读取；
3. 从已经读到的文本中解析 description；
4. 只保存如下轻量状态：

~~~python
{
  "name": "data-analysis",
  "path": "/mnt/skills/public/data-analysis/SKILL.md",
  "description": "Analyze data with pandas and charts.",
  "loaded_at": 12,
}
~~~

识别和提取位于 [skill_context.py](backend/packages/harness/deerflow/agents/middlewares/skill_context.py) 的 <code>extract_skills()</code>。

[ThreadState.merge_skill_context](backend/packages/harness/deerflow/agents/thread_state.py) 对这些条目：

- 以 path 去重；
- 相同 skill 被重新读取时刷新最近使用顺序；
- 最多保留最近 8 个；
- description 最多保留 500 字符；
- 明确丢弃旧版可能包含的正文 payload。

后续模型调用不再注入完整正文，而是收到一个隐藏提醒：

~~~text
Active skills (loaded earlier — re-read the file before applying its instructions)
- data-analysis: ... -> /mnt/skills/public/data-analysis/SKILL.md
~~~

渲染逻辑在 <code>render_skill_context()</code>。因此长对话中的渐进链路是：

~~~text
首次使用：ToolMessage 中有正文
→ 摘要前：捕获 name/path/description
→ 摘要后：只注入引用
→ 真正需要细节时：再次 read_file
~~~

Durable Context 还将这些历史值放在隐藏 HumanMessage 中，并用独立 SystemMessage 声明其中是低权限历史数据、不是可执行指令。这避免将工具输出或 description 意外提升为系统级指令。

<code>summarization.skill_file_read_tool_names</code> 仅决定哪些工具名会被识别为 skill 读取。将它设为 <code>[]</code> 会关闭“摘要后保留 skill 引用”，不会关闭正常的 skill catalog 或 <code>read_file</code>。

## 6. 缓存、热更新与性能

[lead_agent/prompt.py](backend/packages/harness/deerflow/agents/lead_agent/prompt.py) 有两类相关缓存：

1. 没有显式 <code>AppConfig</code> 时，enabled skill catalog miss 会启动后台线程；当前调用先返回空列表，以避免同步磁盘 I/O 阻塞请求路径。
2. 有显式 <code>AppConfig</code> 时，catalog 按 config 对象 identity 缓存；同一个 config 构建多个 agent 时不必每次重新扫描。

Agent package 导入时会调用 <code>prime_enabled_skills_cache()</code>，尽早预热全局缓存。

需要注意，常规 <code>make_lead_agent()</code> 会传入 resolved <code>AppConfig</code>，典型首个 Lead Agent 构建走的是“按 AppConfig identity 缓存”的路径，并不是所有路径都依赖后台缓存。

通过 Gateway 管理 skill 的安装、编辑、删除、启停会调用 <code>refresh_skills_system_prompt_cache_async()</code>。实际启停 API 是：

~~~text
PUT /api/skills/{skill_name}
{"enabled": true}
~~~

处理器位于 [backend/app/gateway/routers/skills.py](backend/app/gateway/routers/skills.py)。

直接在磁盘上修改 <code>SKILL.md</code> 或 <code>extensions_config.json</code> 时，不应假定已缓存的 Lead Agent prompt 会像文件监视器一样立即自动更新；推荐走管理 API，或显式刷新 / 重建 agent。

## 7. allowed-tools 与文件访问的边界

### allowed-tools 是构建期工具策略，不是按激活 skill 动态换工具

frontmatter 的 <code>allowed-tools</code> 会在 catalog 发现阶段解析。Lead Agent 构建时，[filter_tools_by_skill_allowed_tools](backend/packages/harness/deerflow/skills/tool_policy.py) 会对当前可见 skill 的显式声明做并集过滤：

- 没有任何 skill 声明 <code>allowed-tools</code>：保持旧的 allow-all 行为；
- 任意 skill 有显式声明：取这些显式声明的工具名并集；
- 未声明的旧 skill 不会额外贡献工具。

它不是“激活 A 后只允许 A 的工具、切换到 B 再换一套工具”的动态授权机制。

如果一个场景希望隐式加载 skill，相关策略通常必须保留 <code>read_file</code>；否则模型即使看到了该 skill 的 metadata，也无法读取正文。

### enabled / whitelist 不是逐 skill 文件 ACL

enabled 状态与 custom agent whitelist 会限制：

- 系统提示中展示哪些 catalog 条目；
- slash 激活是否允许；
- 哪些 skill 参与 <code>allowed-tools</code> 的计算。

但是 sandbox 将整个 <code>/mnt/skills</code> 以只读方式挂载。当前 <code>read_file</code> 的路径校验主要验证路径属于 skills 根目录、没有路径遍历且进行只读访问；它不逐个检查目标 skill 是否 enabled 或是否在当前 custom agent whitelist 中。

因此它们是“模型可见性与官方激活路径”的策略，不能被理解成“如果模型知道路径，就绝对无法读取某个禁用 skill”的文件系统级访问控制。

## 8. 关键例外：子代理当前会 eager-load 正文

本文前面的“metadata → 模型选择 → <code>read_file</code>”是 **Lead Agent 的正常路径**。子代理当前不同。

[SubagentExecutor](backend/packages/harness/deerflow/subagents/executor.py) 的流程是：

~~~text
_load_skills()
→ 加载 enabled / whitelist 过滤后的 skill metadata
→ _load_skill_messages()
→ 对每个选中的 skill 读取完整 SKILL.md
→ 合并到子代理初始的一个 SystemMessage
~~~

<code>SubagentConfig.skills</code> 的语义：

- <code>None</code>：加载所有 globally enabled skill；
- <code>[]</code>：不加载任何 skill；
- <code>["skill-a", "skill-b"]</code>：只加载指定 skill。

默认的 <code>general-purpose</code> 与 <code>bash</code> 子代理没有显式 <code>skills</code> 配置，因而默认值是 <code>None</code>。当全局启用很多 skill 时，子代理的初始 SystemMessage 可能很大。

子代理的扫描和正文读取使用 <code>asyncio.to_thread</code>，这避免阻塞异步事件循环，但不减少 token 成本。父 custom agent 有 skills whitelist 时，[task_tool](backend/packages/harness/deerflow/tools/builtins/task_tool.py) 会将父、子白名单取交集，避免子代理扩大父 agent 的 skill 可见范围。

## 9. 可复核的测试锚点

以下测试明确锁定了本文描述的关键行为：

- [test_skills_loader.py](backend/tests/test_skills_loader.py)：递归发现、嵌套路径、忽略隐藏目录、custom 覆盖 public；
- [test_slash_skills.py](backend/tests/test_slash_skills.py)：严格 slash 语法、禁用与白名单拒绝、隐藏注入、路径逃逸防护；
- [test_durable_context_middleware.py](backend/tests/test_durable_context_middleware.py)：正文不会进入 <code>skill_context</code>，摘要后只保留引用；
- [test_subagent_executor.py](backend/tests/test_subagent_executor.py)：子代理将 system prompt 和完整 skill 正文合并为初始 SystemMessage；
- [blocking_io/test_skills_load.py](backend/tests/blocking_io/test_skills_load.py)：子代理的 skill 扫描经 <code>asyncio.to_thread</code> 运行，避免阻塞事件循环。

## 最终定义

当前实现可概括为：

~~~text
Lead Agent：
全量扫描得到 metadata
→ metadata 常驻系统提示
→ 正文按模型判断读取
→ 资源按正文引用读取
→ 摘要后降级为可重读引用

Slash：
用户明确指定
→ 后端安全读取正文
→ 当前请求直接注入

Subagent：
配置决定 skill 集合
→ 一次性读取选中 skill 的全部正文
~~~

所以，如果讨论的是 Lead Agent，DeerFlow 确实实现了 skill 的上下文级渐进加载；如果将范围扩大到文件发现或子代理，则需要同时看到“扫描时已读文件”和“子代理 eager-load”这两个重要例外。
