# 教学指导工作流服务化与 DeerFlow 集成：工作进度和交接

## 一、工作目标

把现有文章写作教学工作流从单文件示例提升为可以随 DeerFlow Gateway 启动、由 Lead
Agent Tool 操作的独立垂直服务。

本次已经确认的最终结构为：

```text
business/src/business_platform/verticals/tutorial/
├── __init__.py
├── constants.py
├── service.py
└── workflow.py
```

其中，原
`business/src/business_platform/verticals/workflow_tutorial.py`
将移动并重命名为
`business/src/business_platform/verticals/tutorial/workflow.py`。
本次不保留旧模块导入入口或其它前后版本兼容代码。

## 二、已确认的设计

- 新服务命名为 `TutorialService`。
- `TutorialService` 使用 `"tutorial"` 作为 `task_domain`，并通过现有
  `build_tutorial_catalog()` 创建 `WorkflowEngine`。
- `TutorialService.memory_catalog` 固定为空的 `SubjectMemoryCatalog`；构造函数不接受
  `memory_modules`，任务输入也不注入记忆快照。
- 新 Tool 命名为 `tutorial_guidance_task`，使用
  `@tool(parse_docstring=True)` 和详细 Args docstring。
- `tutorial_guidance_task(action="start")` 必须同时收到 `task_code="10086"`；其它编码
  返回结构化错误。Lead Agent 只有在用户明确说出“启动编码为 10086 的教学指导任务”
  或语义等价且包含完整编码的请求时才能启动任务，避免被普通写作请求误触发。
- Tool 支持与 `insurance_coverage_review` 相同的
  `start/status/interactions/respond/focus/focused_interactions/advance/suspend/resume/cancel`
  操作。
- `start` 可以接收可选的 `topic` 和 `writing_requirements`。没有 `topic` 时，工作流
  自然停在 `/topic` 的 `InputRequest`；没有 `writing_requirements` 时不得阻塞。
- 现有 `InsuranceGatewayExtension` 将直接重命名为 `BusinessGatewayExtension`，在同一
  Gateway 生命周期内初始化和清理 `InsuranceService`、`TutorialService`；不保留旧类名。
- 教学服务不增加 HTTP Router，只通过 Lead Agent Tool 操作。
- Tool 同时登记到 `config.example.yaml` 和当前本地 `config.yaml`。
- 不新增测试文件或测试函数；完成后使用现有格式、静态检查、导入和启动验证。

## 三、实施步骤

### 步骤 1：建立本进度与交接文档

状态：**已完成**

完成情况：

- 已记录工作目标、目录结构、服务边界、固定任务编码、Tool Action 和 Gateway 生命周期
  装配方案。
- 已明确禁止新增测试代码和旧模块兼容入口。
- 尚未移动或修改业务代码。

### 步骤 2：建立 `tutorial` 垂直包并移动工作流

状态：**已完成**

计划内容：

- 新建 `verticals/tutorial/__init__.py` 和 `constants.py`。
- 把 `workflow_tutorial.py` 移动并重命名为 `tutorial/workflow.py`。
- 将工作流常量改为从 `constants.py` 导入，避免 `service.py` 重复定义命名空间、
  `task_domain`、任务名和固定版本。
- 更新模块级中文说明、运行命令和所有仓库内旧路径引用。

完成情况：

- 已建立 `verticals/tutorial/` 包。
- 已把原 `workflow_tutorial.py` 移动并重命名为 `tutorial/workflow.py`，保留版本 `"3"`
  和可选 `writing_requirements` 的全部既有实现。
- 已新增 `constants.py`，集中定义 `workflow_namespace`、`task_domain`、三个任务名、
  工作流版本和固定启动编码。
- 已让 `workflow.py` 从 `constants.py` 导入稳定标识，删除文件内重复常量。
- 已更新 `workflow.py` 模块说明中的直接运行命令。
- 仓库其它文档的旧路径将在步骤 6 集中更新。

### 步骤 3：实现 `TutorialService`

状态：**已完成**

计划内容：

- 新建 `tutorial/service.py`。
- 使用 `build_tutorial_catalog()`、`WorkflowTaskService` 和宿主注入的 Repository/
  `WorkflowModelFactory` 构建服务。
- 创建并公开空的 `SubjectMemoryCatalog`。
- 实现 `start_tutorial()` 和 `advance_task()`，并正确处理可选 `topic`、
  `writing_requirements` 与 `thread_id`。
- 通过详细中文注释说明服务、空记忆目录和 `WorkflowTaskService` 的协作关系。

完成情况：

- 已新增 `tutorial/service.py` 并实现 `TutorialService`。
- 已通过 `build_tutorial_catalog()` 创建独立 `WorkflowEngine`，并用
  `WorkflowTaskService` 固定 `"tutorial"` 任务领域。
- 已固定创建 `SubjectMemoryCatalog(())`，构造函数没有暴露 `memory_modules`。
- 已实现 `start_tutorial()`：只写入调用方实际提供的 `topic` 和
  `writing_requirements`，随后推进到当前稳定状态。
- 已实现不刷新记忆的 `advance_task()`。
- 已从 `tutorial/__init__.py` 导出 `TutorialService` 和稳定常量。
- 已添加详细中文模块、类、构造函数和方法注释，说明各组件职责、缺失时的风险及协作
  方式。

### 步骤 4：把 `TutorialService` 接入 DeerFlow 生命周期

状态：**已完成**

计划内容：

- 在 `integrations/deerflow/runtime.py` 增加独立的 `ServiceHandle[TutorialService]`。
- 增加 `initialize_tutorial_service()`、`get_tutorial_service()` 和
  `reset_tutorial_service()`。
- 把 Extension 重命名为 `BusinessGatewayExtension`。
- Gateway/embedded 启动时初始化两个服务，关闭时反向清理两个服务。
- 更新 `integrations/deerflow/__init__.py` 的公开导出，不保留旧类名。

完成情况：

- 已在 `runtime.py` 增加独立的 `_tutorial_service_handle`。
- 已实现 `initialize_tutorial_service()`、`get_tutorial_service()` 和
  `reset_tutorial_service()`；公共 persistence 工厂创建的记忆 Repository 不会注入
  `TutorialService`。
- 已把 `InsuranceGatewayExtension` 直接重命名为 `BusinessGatewayExtension`，没有保留
  旧类名。
- `startup()` 和 `initialize_embedded()` 现在返回两个已初始化服务；若
  `TutorialService` 初始化失败，会立即清理先安装的 `InsuranceService`。
- `shutdown()` 和 `reset_embedded()` 会按反向顺序清理两个独立 `ServiceHandle`。
- 已更新 `integrations/deerflow/__init__.py` 的模块说明和公开导出。

### 步骤 5：实现低误触发的 Lead Agent Tool

状态：**已完成**

计划内容：

- 在 `integrations/deerflow/tools.py` 增加 `tutorial_guidance_task`。
- 使用 `@tool(parse_docstring=True)` 和详细 docstring 描述精确触发条件、全部 Action
  及参数。
- `start` 时校验 `task_code == "10086"`，并把可选文章输入交给
  `TutorialService.start_tutorial()`。
- 通过 `execute_workflow_action()` 复用所有者隔离、交互和生命周期分发。

完成情况：

- 已新增 `tutorial_guidance_task`，并采用 `@tool(parse_docstring=True)`。
- 已在 Tool docstring 首段和 Args 中明确：只有用户主动说出完整编码 10086 时才能
  start；普通写作或教学请求不得触发，也不得猜测编码。
- 已支持与保险任务 Tool 一致的全部 Workflow Action。
- 已在调用 `TutorialService` 前执行可信服务端编码比较；错误编码只返回结构化错误，
  不会创建任务。
- 已把可选 `topic`、`writing_requirements` 和可信 Runtime 中的 owner/thread 传给
  `TutorialService`。
- 已通过 `execute_workflow_action()` 复用任务所有者隔离、交互、焦点和生命周期操作。

### 步骤 6：登记 Tool 并同步文档路径

状态：**已完成**

计划内容：

- 在 `config.example.yaml` 和当前本地 `config.yaml` 登记
  `tutorial_guidance_task`，使用独立 `tutorial` Tool group。
- 更新 `business/README.md`、`skills/public/business-workflow-tutorial/SKILL.md` 和
  已有写作要求进度文档中的旧路径与运行命令。
- 更新受本次服务化直接影响的集成模块说明。

完成情况：

- 已在 `config.example.yaml` 和当前本地 `config.yaml` 登记
  `tutorial_guidance_task`，并使用独立 `tutorial` group。
- 已在 `config.example.yaml` 注明只有明确编码 10086 的启动请求才应触发该 Tool。
- 已更新 `business/README.md`，说明 `TutorialService`、空记忆目录、Tool 编码门槛和
  `BusinessGatewayExtension` 的双服务生命周期。
- 已更新 `skills/public/business-workflow-tutorial/SKILL.md` 的权威文件路径、运行命令
  和生产服务装配说明。
- 已更新 `verticals/__init__.py` 的模块引用。
- 已更新上一项写作要求工作交接文档中的文件路径和验证命令。
- 已更新 `QUERY_PROCESSING_GUIDE.md` 中的 Extension 类名和双服务启动顺序，避免文档继续
  引用已删除的 `InsuranceGatewayExtension`。

### 步骤 7：格式化、静态检查和启动验证

状态：**已完成**

计划内容：

- 运行 Ruff 格式检查和静态检查。
- 验证旧模块路径已经消失，新模块可以导入。
- 验证 `TutorialService.memory_catalog` 为空、两个服务均能被 Gateway embedded
  生命周期初始化。
- 验证 Tool schema 与 `task_code="10086"` 的错误分支。
- 检查最终差异，不覆盖工作区其它未提交修改。
- 不新增或修改测试代码来适配本次变更。

完成情况：

- 首次 `ruff format --check` 发现移动后的 `tutorial/workflow.py` 需要重新格式化；已使用
  仓库现有 Ruff 对该文件执行格式化。
- 再次运行以下检查均已通过：

  - `ruff format --check`：涉及的 9 个 Python 文件全部已格式化。
  - `ruff check`：涉及的 9 个 Python 文件没有静态检查错误。
  - `git diff --check`：没有补丁空白或格式错误。

- 已使用 PyYAML 解析 `config.example.yaml` 和当前 `config.yaml`，两个配置文件均合法。
- 已验证以下新导入均成功：

  - `business_platform.verticals.tutorial.TutorialService`
  - `business_platform.verticals.tutorial.workflow.build_tutorial_catalog`
  - `business_platform.integrations.deerflow.BusinessGatewayExtension`
  - `business_platform.integrations.deerflow.tools.tutorial_guidance_task`

- 已直接运行新路径下的 `tutorial/workflow.py`，成功打印
  `tutorial-write-article@3` 的完整 DAG 和人工对话演练说明。
- 已运行 `BusinessGatewayExtension.initialize_embedded()`：

  - 同时取得 `InsuranceService` 和 `TutorialService`。
  - `TutorialService.tasks.task_domain` 为 `"tutorial"`。
  - `TutorialService.memory_catalog.memory_types` 为 `()`，确认没有任何记忆模块。
  - `reset_embedded()` 成功清理两个服务句柄。

- 已检查模型可见的 `tutorial_guidance_task.tool_call_schema`：

  - `action` 是唯一全局必填参数。
  - schema 包含 `task_code`、`topic`、`writing_requirements` 和全部任务操作参数。
  - Tool 描述中包含编码 10086 的明确触发约束。

- 已在不初始化服务的情况下调用错误编码分支，得到稳定结构化错误，证明编码校验发生在
  `get_tutorial_service()` 和任务创建之前。
- 已确认旧文件
  `business/src/business_platform/verticals/workflow_tutorial.py`
  不存在；除本进度文档中用于描述迁移历史的文字外，当前代码和使用文档均不再引用旧
  Python 模块路径或 `InsuranceGatewayExtension`。
- 验证期间只观察到第三方 LangGraph 的既有 `LangChainPendingDeprecationWarning`；
  它不由本次代码触发，也不影响导入或生命周期结果。
- 遵照要求，没有新增或修改测试文件、测试函数。

## 四、当前进度摘要

- 已完成：步骤 1 至步骤 7。
- 正在进行：无。
- 还要完成：无。本次确认范围内的目录迁移、服务实现、Gateway 生命周期、Lead Agent
  Tool、配置、文档和验证均已完成。

## 五、交接注意事项

- 当前工作区存在大量用户尚未提交的修改，且本任务涉及的若干文件本身也已有修改。
  后续接手者必须在现有内容上增量编辑，不能重置或覆盖整个文件。
- `workflow.py` 内的 `TUTORIAL_VERSION` 当前为 `"3"`，包含上一项任务加入的可选
  `writing_requirements`。移动文件时必须完整保留这些改动。
- `TutorialService` 与 `InsuranceService` 必须使用独立的 `ServiceHandle` 和独立
  `WorkflowEngine`；两者可以连接同一 SQL 数据库，但不能共享一个未区分领域的服务对象。
- `task_code="10086"` 是 Tool 启动门槛，不是 `TaskDefinition.input_model` 的文章业务
  字段，也不应写入 `ArticleTaskInput`。
- 用户要求不做前后版本兼容，因此旧
  `business_platform.verticals.workflow_tutorial`
  导入路径在移动后应直接失效。
- 正确编码的 `start` 会进入真实 `WorkflowAgent` 模型调用。本次已验证 Catalog、
  Gateway 装配、Tool schema 和错误编码不会创建任务；如需验证真实文章生成质量，应在
  已配置模型提供商的完整服务中明确说“启动编码为 10086 的教学指导任务”，这属于部署
  环境人工验收，不是本次尚未完成的代码工作。

## 六、完成后的交互补丁格式修正

状态：**已完成**

问题现象：

- Lead Agent 读取 `InputRequest.path="/topic"` 后，把路径原样作为
  `response.input_patch` 的键，提交了
  `{"/topic": "AI", "/writing_requirements": "字数200字左右"}`。
- `input_patch` 会直接合并进 `TaskInstance.input_data` 并由 `ArticleTaskInput` 校验；
  带 `/` 的键不是 Model 字段，因此被 Pydantic 以 extra inputs 拒绝。

修正内容：

- 已在 `InputRequest` 和 `WorkflowInteractionResponse` 的中文契约说明中明确：
  `InputRequest.path` 是类 JSON Pointer 定位符，不是 `input_patch` 字段名。
- 已在 `tutorial_guidance_task` 的 `respond` 说明中加入本任务的正确与错误完整示例。
- 已在 `execute_workflow_action()` 增加前置格式检查。收到以 `/` 开头的补丁键时返回
  结构化错误、非法键列表和通用正确形状，不再让异常逃出 Tool。
- 没有自动移除 `/` 或接受旧格式；调用方仍必须按 `TaskDefinition.input_model` 提交
  真实字段名。

验证结果：

- Ruff 格式和静态检查通过。
- 原错误补丁现在得到结构化纠错结果。
- 正确补丁
  `{"topic": "AI", "writing_requirements": "字数200字左右"}`
  已通过 `WorkflowInteractionResponse` 和 `ArticleTaskInput` 校验。
- 没有新增测试代码。

## 七、Tool docstring 导入故障修正

状态：**已完成**

问题现象：

- `tutorial_guidance_task` 使用 `@tool(parse_docstring=True)`，LangChain 会按 Google
  docstring 规则解析 `Args:` 段落并校验参数名。
- 上一项修正把带冒号的 JSON 对象示例写进了 `action` 参数的说明。解析器把
  `{"input_patch"` 误判为一个新的参数名，但函数签名中没有同名参数，因此模块导入阶段
  抛出 `ValueError`，Lead Agent 无法完成初始化。

修正步骤与完成情况：

1. **定位解析边界：已完成。** 已确认故障发生在 Tool schema 创建阶段，而不是
   workflow 执行阶段，也与用户提交的交互内容无关。
2. **调整 docstring：已完成。** 已将字段映射规则移到 `Args:` 之前，并把 `Args:`
   内的 JSON 示例改为不含 JSON 冒号结构的中文说明，避免 Google docstring 解析器把
   示例内容当成参数定义。
3. **保留纠错约束：已完成。** docstring 仍明确要求 `input_patch` 使用
   `ArticleTaskInput` 的真实字段名 `topic`、`writing_requirements`，不能把
   `InputRequest.path` 的 `/topic`、`/writing_requirements` 原样作为键。
4. **验证：已完成。** Ruff 格式检查和静态检查通过；分别使用项目
   `backend/.venv` 环境，以及 PyCharm 调试所显示的 Anaconda Python 配合
   `backend/.venv` 依赖路径完成真实模块导入。两种方式均成功创建
   `tutorial_guidance_task`，其 Tool schema 正常包含 `action`、`response`、
   `topic`、`writing_requirements` 等字段。

剩余工作：

- 无。重启当前 PyCharm 调试进程后即可加载修正后的 Tool 定义。
- 本次修正没有新增测试代码，也没有加入旧 docstring 格式的兼容逻辑。

## 八、必需步骤的 Tool 调用失败反馈修正

状态：**已完成**

目标：

- 教程 Workflow 的每一个步骤都保持必需步骤；模型没有调用当前唯一 Tool 时，步骤必须
  失败，不能自动改成 `SKIPPED`。
- 通用 Workflow 定义提供显式的步骤可跳过配置，供其它业务 Workflow 根据自身要求
  决定；默认不允许跳过，教程不启用该配置。
- `tutorial_guidance_task` 返回失败任务时，把根错误和失败步骤整理成简洁、顶层的结构化
  结果，使 Lead Agent 能直接向用户反馈真实原因，而不是只说“系统错误”或绕过
  Workflow 自行写文章。

实施步骤：

1. **还原现场并确认根因：已完成。** 已从调试 Tool 结果中确认
   `research-audience` 的真实错误为
   `ValueError: workflow agent must return exactly one tool call, got 0`；同波的
   `research-angle` 已正常执行。
2. **扩展步骤定义：已完成。** 为 `WorkflowStep` 和 Pipeline DSL 增加显式的
   `allow_skip` 契约，默认值为 `False`；教程全部步骤保持 `False`。
3. **实现零 Tool Call 状态迁移：已完成。** 仅当当前普通 Skill 明确允许跳过时，把
   零 Tool Call 记录为 `StepStatus.SKIPPED`；必需步骤仍以包含 step ID 和 Tool 名的
   具体错误失败。
4. **实现用户可见失败摘要：已完成。** 为教程 Tool 的失败结果输出根错误及失败步骤，
   并在 Tool 契约中要求 Lead Agent 原样说明失败原因、不得绕过任务直接生成文章。
5. **文档与验证：已完成。** 更新 Workflow 技术说明，执行格式、静态检查和针对性
   运行时校验；不新增测试代码。

完成情况：

- `WorkflowStep`、`PipelineNode`、`node()` 和 `WorkflowPipeline.step()` 已支持
  `allow_skip`，默认值为 `False`。只有普通 Skill 可以开启；Router 和 Subworkflow
  若开启会在定义加载期被拒绝。
- `WorkflowAgent` 对零 Tool Call 的处理已按步骤定义分流：

  - `allow_skip=False`：抛出包含 step ID、唯一 Tool 名和零调用数的明确错误。
  - `allow_skip=True`：生成 `StepAgentAction.SKIP`，不调用 Handler。

- `WorkflowEngine` 在提交前再次核验 `allow_skip`，合法跳过写入
  `StepStatus.SKIPPED`，不向 `output_data` 伪造空业务结果。下游模型请求增加
  `dependency_statuses`，可以明确识别哪些依赖已完成、哪些未执行。
- 教程主流程、编辑审阅 child 和归档 child 当前都没有开启 `allow_skip`，因此根据
  `WorkflowStep.allow_skip=False` 的默认契约保持为必需步骤。按用户后续决定，不再
  增加教程专属的装配期重复检查。
- `tutorial_guidance_task` 的失败路径现在返回精简结构，顶层包含 `task_id`、`error`、
  `failed_steps` 和必须向用户反馈的指令；运行时初始化异常和公共 Action 异常也会转换
  为包含异常类型与消息的结构化结果，同时保留服务端异常日志。
- 已更新 Workflow 的 `README.md`、`TECHNICAL_GUIDE.md` 和
  `QUERY_PROCESSING_GUIDE.md`。

验证结果：

- Ruff 格式检查和静态检查通过，`git diff --check` 通过。
- 使用零 Tool Call 模型推进教程任务，任务和 `collect-topic` 均进入 `FAILED`；错误
  明确指出必需步骤、唯一 Tool 名和实际零调用，失败摘要能直接向用户反馈。
- 使用显式 `allow_skip=True` 的最小内存 Workflow 验证：可选步骤进入 `SKIPPED`，
  Handler 没有执行，任务完成且 `output_data` 没有伪造该步骤的结果。
- 使用“可选步骤后接汇总步骤”的内存 Workflow 验证：汇总步骤收到
  `dependency_statuses` 中的 `skipped`，并可正常完成。
- 项目虚拟环境和 PyCharm 所示 Anaconda Python 配合 `backend/.venv` 依赖路径均可
  正常导入 `tutorial_guidance_task`，Tool schema 参数完整。
- 验证仅使用一次性运行脚本，没有新增或修改测试代码。

最终交接说明：

- 调试任务 ID 为 `49724c55-d24f-43a7-84e6-21762e2ccd8e`。调试模式使用内存
  Repository，任务快照保存在外置 Tool 结果文件而非 SQLite。
- 现有 `StepStatus.SKIPPED`、依赖解锁和任务汇总语义已经存在，但引擎当前不会主动生成
  `SKIPPED`。本次只增加由步骤定义约束的生成入口，不能把教程步骤改成可跳过。
- 用户明确要求失败原因反馈给用户，因此不能通过强制 `tool_choice` 掩盖零 Tool Call，
  也不能把教程的零 Tool Call 当成正常完成。
- 本项没有剩余工作。重新启动调试服务后，新创建的教程任务会使用上述必需步骤和失败
  反馈语义；已经进入终态的旧内存任务不能恢复，应由用户明确决定是否重新启动。

后续调整：

- 已按用户要求删除 `_require_every_tutorial_step()` 及三个教程定义对它的调用。
- 通用 `allow_skip` 契约和教程现有步骤的默认 `False` 配置未改变；本次调整没有新增
  测试代码。

## 九、WorkflowAgent LLM 返回内容的 INFO 日志

状态：**已完成**

目标：

- 在 `WorkflowAgent.prepare_step()` 完成 `bound_model.ainvoke(messages)` 后、解析
  `StepAgentDecision` 前记录一条 INFO 日志。
- 日志包含当前 `WorkflowStep.id`、`WorkflowStep.skill`、`bound_model.kwargs` 中全部
  Tool 的 function name，以及 `response.content_blocks` 的类型化摘要。
- text block 记录 text；tool_call block 记录 name 和 args.reason；其它 block 只记录
  type，避免日志提取逻辑臆测未知结构。

实施步骤：

1. **确认变量运行时结构：已完成。** 已确认 `bound_model` 是带 `kwargs.tools` 的
   Runnable binding，`response` 在这一位置已经返回但尚未进入 Tool Call 校验。
2. **实现安全日志提取：已完成。** 增加模块级 logger，替换现有临时空 `print()`，
   对缺失或非 Mapping 字段采用空值，不让诊断日志改变工作流结果。
3. **格式与静态验证：已完成。** 执行 Ruff 和一次性内存 Workflow 日志检查，不新增
   测试代码。

完成情况：

- 已在 `response = await bound_model.ainvoke(messages)` 后增加唯一一条
  `logger.info()`。
- 日志字段包括 `step_id`、`skill`、`tool_function_names` 和 `content_blocks`。
- text block 只附加 text；tool_call block 只附加 name 和 args.reason；未知对象不会
  中断任务，而是记录其 Python 类型名。
- 已用一次性内存 Workflow 验证 INFO 日志同时正确输出 text 和 tool_call：
  Tool function name、Tool Call name 与 reason 均符合模型返回。
- Ruff 格式和静态检查通过；没有新增测试文件或测试函数。

后续重构：

- 状态：**进行中**
- 将 `prepare_step()` 中较长的日志字段提取逻辑迁移为 `WorkflowAgent` 私有静态方法，
  调用点只保留一次方法调用；保持 INFO 级别、字段内容和容错行为不变。
