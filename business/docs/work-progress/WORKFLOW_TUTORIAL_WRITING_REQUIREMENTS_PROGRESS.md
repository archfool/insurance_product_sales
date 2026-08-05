# `tutorial/workflow.py` 写作要求采集改造：工作进度与交接

## 一、工作目标

修改
`business/src/business_platform/verticals/tutorial/workflow.py`
中的 `collect-topic` 步骤，使文章写作工作流除了收集必需的 `topic`，还能够接收可选的
`writing_requirements`。

本次改造遵循以下已经确认的业务规则：

- `topic` 仍然是必需信息。缺少时，`collect-topic` 必须通过 `REQUEST_INPUT` 请求
  `/topic`。
- `writing_requirements` 是非必需信息。用户没有提供时，`collect-topic` 不得因此阻塞，
  也不得为它单独创建必答的 `InputRequest`。
- 用户提供 `writing_requirements` 时，工作流必须原样保存，并让后续研究、大纲、初稿、
  审阅、成稿及子工作流在适用时遵循该要求。
- 修改后的 schema 直接升级到新的工作流版本，不保留旧 schema、字段别名、默认填充或
  其它前后版本兼容逻辑。
- 不新增测试代码；完成后只运行现有的静态检查或既有验证命令。
- 新增或修改的注释使用中文；注释中出现的类、方法、属性和字段等代码实体保留其英文
  名称。

## 二、实施方案

### 步骤 1：建立工作进度与交接文档

状态：**已完成**

工作内容：

- 记录本次改造目标、已确认的业务规则和不在范围内的事项。
- 把工作拆分为可独立交接的步骤。
- 约定每完成一个步骤就更新本文件，确保任务中断后可以继续。

完成情况：

- 已创建本文件。
- 尚未修改业务代码。

### 步骤 2：升级任务输入和 `collect-topic` 的 schema

状态：**已完成**

计划内容：

- 将 `TUTORIAL_VERSION` 升级为新版本。
- 在 `ArticleTaskInput` 中增加可选的 `writing_requirements`。
- 在 `ArticleTopicInput` 中增加可选的 `writing_requirements`，使
  `collect-topic` 的唯一 Tool 可以保存用户已经提供的写作要求。
- 更新相关中文注释，说明根任务输入模型、Skill 输入模型和
  `WorkflowAgent` 之间的配合关系，以及缺少这些 schema 约束会产生的问题。

完成情况：

- 已将 `TUTORIAL_VERSION` 从 `"2"` 升级为 `"3"`，直接采用新 schema，没有注册或保留
  旧版本定义。
- 已在 `ArticleTaskInput` 中加入可选非空字符串字段 `writing_requirements`。
- 已在 `ArticleTopicInput` 中加入可选非空字符串字段 `writing_requirements`。
- 已补充中文类注释，说明 `ArticleTaskInput`、`ArticleTopicInput`、`TaskDefinition`、
  `WorkflowAgent` 与 `_store_llm_output` 的职责和协作关系。
- `topic` 在 `ArticleTopicInput` 中仍为必填，`writing_requirements` 未加入必填字段。

### 步骤 3：更新 `collect-topic` 行为说明和 Agent Prompt

状态：**已完成**

计划内容：

- 修改主工作流的 `WorkflowAgentDefinition.system_prompt`。
- 修改 `collect-topic` 步骤说明。
- 修改 `tutorial-collect-article-topic` 的 `SkillDefinition.description`。
- 明确只有 `topic` 缺失时才返回 `REQUEST_INPUT`；`writing_requirements` 缺失时继续执行。
- 当用户提供 `writing_requirements` 时，要求 Tool 原样写入该字段。

完成情况：

- 已更新主工作流的 `WorkflowAgentDefinition.system_prompt`：缺少 `topic` 时仍请求
  `/topic`，但 `writing_requirements` 只作为可选提示，不会成为必答项。
- 已更新 `collect-topic` 的步骤说明，明确可选字段不存在时以 `null` 执行。
- 已更新 `tutorial-collect-article-topic` 的 `SkillDefinition.description`，明确
  `arguments.topic` 和 `arguments.writing_requirements` 的写入规则。
- 已明确禁止 Agent 在缺少 `writing_requirements` 时请求、推断或虚构要求。

### 步骤 4：让后续写作步骤和子工作流使用可选写作要求

状态：**已完成**

计划内容：

- 更新研究、写作简报、大纲、初稿、审阅和最终成稿步骤的说明。
- 在 `ArticleHandoffTaskInput` 中增加可选的 `writing_requirements`，使父
  `WorkflowAgent` 可以把已经收集的要求显式交接给编辑审阅和归档子工作流。
- 更新两个子工作流的 Prompt 和相关 Skill 说明：提供了写作要求时遵循，没有提供时
  不得虚构要求。
- 不添加任何兼容旧字段或旧版本的分支。

完成情况：

- 已在 `ArticleHandoffTaskInput` 中加入可选的 `writing_requirements`，并保留
  `topic`、`article` 的必填约束。
- 已补充 `ArticleHandoffTaskInput` 的中文注释，说明它如何隔离父
  `WorkflowAgent` 历史、约束 child `TaskInstance` handoff，以及缺少该 Model 的风险。
- 已更新研究、写作简报、大纲、初稿、清晰度审阅、风格审阅、发布、确认和最终交付
  Skill 的模型可见说明。
- 已更新编辑审阅和归档子工作流的 Prompt 及 Skill 说明：有要求时遵循或如实记录，
  没有要求时不得虚构。
- 没有增加旧字段映射、旧版本注册或其它兼容分支。

### 步骤 5：同步人工对话演练说明

状态：**已完成**

计划内容：

- 更新 `TEST_CONVERSATION_GUIDE`，说明 `writing_requirements` 的可选语义。
- 在演练示例中展示“提供写作要求”和“省略写作要求”都能继续推进。
- 本步骤只修改现有说明文本，不新增测试代码。

完成情况：

- 已更新第 1 轮说明，明确只为缺失的 `topic` 创建必答 `InputRequest`。
- 已更新第 2 轮示例，使用户同时提供主题、目标读者、篇幅和语气要求。
- 已明确记录仅提供 `topic` 也可继续，以及 `collect-topic` 在可选字段缺失时输出
  `null` 的行为。
- 已更新第 4 轮 handoff 说明，记录编辑 child 如何接收和使用已经提供的可选要求。
- 没有新增测试文件或测试函数。

### 步骤 6：格式化、检查并完成交接

状态：**已完成**

计划内容：

- 运行针对修改文件的格式检查。
- 运行不新增测试代码即可执行的现有验证。
- 检查最终差异，确认没有覆盖工作区中的其它未提交修改。
- 在本文件记录验证结果、已完成事项和剩余事项。

完成情况：

- `business/.venv` 没有安装 `ruff`，首次尝试因此以 “No such file or directory” 结束；
  该失败仅涉及命令位置，没有修改文件。
- 改用仓库现有的 `backend/.venv/bin/ruff` 后，以下检查均通过：

  - `ruff format --check business/src/business_platform/verticals/tutorial/workflow.py`
  - `ruff check business/src/business_platform/verticals/tutorial/workflow.py`

- 已从 `backend` 环境直接运行
  `business/src/business_platform/verticals/tutorial/workflow.py`，脚本成功退出，并打印
  `tutorial-write-article@3` 的完整 DAG 和更新后的人工对话演练说明。
- 已直接检查 Pydantic schema：

  - `ArticleTaskInput` 没有必填字段，允许宿主先创建空根任务。
  - `ArticleTopicInput` 的 `required` 只有 `topic`。
  - `ArticleHandoffTaskInput` 的 `required` 只有 `topic` 和 `article`。
  - 仅传入 `topic` 时，`ArticleTopicInput` 能成功规范化，并把
    `writing_requirements` 设为 `None`。

- `git diff --check` 已通过，没有尾随空格或补丁格式错误。
- 已检查任务涉及文件的状态：只修改
  `business/src/business_platform/verticals/tutorial/workflow.py`，并新增本进度与交接
  文档；工作区其它既有修改未被回滚或覆盖。
- 遵照要求，没有新增测试文件或测试函数。

## 三、当前进度摘要

- 已完成：步骤 1 至步骤 6。
- 正在进行：无。
- 还要完成：无。本次确认范围内的代码、说明、版本升级和验证均已完成。

## 四、交接注意事项

- 当前工作区存在用户尚未提交的其它修改。后续接手者只能修改本任务明确涉及的文件，
  不得回滚、覆盖或整理无关差异。
- `tutorial/workflow.py` 当前使用 Pydantic `input_model` 作为任务输入和 Skill Tool
  参数的单一 schema 来源。后续修改应继续维护这些 Model，不要重新增加手写 JSON
  Schema。
- `writing_requirements` 必须保持可选。不能因为 Tool schema 中出现该字段，就把它加入
  `required`，也不能在缺少时产生 `/writing_requirements` 的 `InputRequest`。
- 用户明确要求不新增测试代码。如果验证发现问题，应修复业务代码或说明既有验证失败，
  不要通过新建测试文件扩大改动范围。
- 如后续需要真实模型端到端验收，可按 `TEST_CONVERSATION_GUIDE` 分别演练“提供
  writing_requirements”和“只提供 topic”两条路径；这属于可选的部署环境验收，不是
  本次尚未完成的工作。
