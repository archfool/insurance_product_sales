# `confirm-writing-brief` 展示字段改造：工作进度与交接

## 一、工作目的

本次工作要修改
`business/src/business_platform/verticals/tutorial/workflow.py`
中的文章写作教程 Workflow，使
`business_platform.verticals.tutorial.workflow.build_tutorial_definition()`
定义的 `confirm-writing-brief` 步骤在等待用户确认时，明确展示以下业务字段：

1. 主题；
2. 写作要求；
3. 目标读者分析：完整使用 `research-audience` 生成的全部 `content`，不得总结、
   改写、截断或压缩，并在字段标题后的括号中注明
   `analysis_text_lengths["research-audience"]` 统计出的字数；
4. 写作角度分析：完整使用 `research-angle` 生成的全部 `content`，不得总结、
   改写、截断或压缩，并在字段标题后的括号中注明
   `analysis_text_lengths["research-angle"]` 统计出的字数。

如果不做本次改造，当前确认提示缺少独立的“主题”字段，并且两项研究文本的字数只在
末尾的统计列表中展示，用户不能在阅读每项完整分析时直接看到该项对应的确定性字数。

## 二、用户约束与实施边界

- 必须持续更新本文档，详细记录目的、计划、已完成工作和剩余工作，以便任务中断后由
  其他人继续。
- 不新增或修改测试代码。
- 不运行测试。
- 不增加前后版本兼容代码，直接修改当前 Workflow 定义及其展示契约。
- 新增或修改的关键注释使用详细中文；注释中提及的类、方法、属性、字段和步骤 ID
  等代码实体保留原本的英文表述。
- 用户未指定、且会改变最终展示内容或交互语义的方案，必须先向用户确认，再修改业务
  代码。
- 当前工作树已有大量未提交改动，本次只修改目标业务文件和本文档，不回滚、覆盖或
  整理无关改动。

## 三、现状与待确认设计

### 已确认的当前实现

- `_store_llm_output_for_brief_confirmation()` 已从 `context.input_data` 读取
  `writing_requirements`，并通过 `_writing_requirements_for_display()` 生成用户可见
  文本。
- 该 Handler 已直接读取 `research-audience.content` 和 `research-angle.content`，
  因而可以原样展示完整研究文本，不需要也不应让 LLM 再次总结。
- `measure-analysis-text-length` 已通过 Python `len()` 生成
  `analysis_text_lengths`，其中包含 `research-audience`、`research-angle` 和
  `combined` 三个整数。
- 当前 `ConfirmationRequest.prompt` 会展示写作要求、两项完整研究文本、LLM 生成的
  写作简报，以及末尾独立的三个长度统计；但是没有展示独立的主题字段，两项分析标题
  后也没有就地注明各自字数。

### 已确认的设计选择

用户列出了四个“需要展示”的字段，但没有明确说明现有额外内容是否继续展示：

- 现有“写作简报”是否保留；
- 现有独立的 `analysis_text_lengths` 列表及其中的 `combined` 是否保留。

用户已经确认：这四个字段都作为“写作简报”的组成部分。因此本次不会再把 LLM 生成的
摘要作为另一份写作简报正文，也不会在四个字段之外重复展示独立的
`analysis_text_lengths` 列表。`combined` 统计仍可作为步骤的结构化审计数据保留，但
不属于用户指定的写作简报展示字段。

为了从执行机制上保证两项 research 全文不被总结或压缩，`confirm-writing-brief` 将
改为 `StepAgentMode.DISABLED` 确定性直接步骤：Handler 直接读取受检任务输入、两个
research 输出和 Python 长度统计，组装写作简报并创建 `ConfirmationRequest`。如果
仍让 LLM 生成 `prepared_input.content`，就会产生一份不属于四字段简报的额外摘要，
也无法从机制上保证展示文本不被模型改写。

## 四、实施步骤与状态

### 步骤 1：审计当前 Handler、DAG 定义和相关说明

状态：**已完成**

已经做：

- 已定位 `confirm-writing-brief` 的 DAG 定义、Skill binding 和专用 Handler
  `_store_llm_output_for_brief_confirmation()`。
- 已确认主题来自受检的 `context.input_data["topic"]`，两项研究全文来自稳定的
  `dependency_outputs`，字数来自 `measure-analysis-text-length`。
- 已确认当前缺口和需要用户决定的额外展示内容。
- 已确认仓库中已有未提交改动，本次不能覆盖这些改动。

还要做：

- 无。

### 步骤 2：确认额外展示内容的处理方式

状态：**已完成**

要做：

- 确认是否只展示用户指定的四个字段和确认问题，删除现有“写作简报”及独立
  `analysis_text_lengths` 列表；
- 或者保留现有“写作简报”和独立统计列表，同时新增主题，并把两项长度就地写入对应
  分析标题。

已经做：

- 已把选择的影响和不能自行决定的原因记录在本文档中。
- 用户已确认四个字段共同构成“写作简报”，不是在现有 LLM 摘要之外追加四个松散
  字段。
- 已确定删除用户可见的独立统计列表；`research-audience` 和 `research-angle` 的
  字数分别就地写入对应标题，`combined` 只保留在结构化 output 中供审计。
- 已确定将 `confirm-writing-brief` 改为 `StepAgentMode.DISABLED`，由 Handler
  确定性组装四字段简报，避免任何 LLM 总结、压缩或改写。

还要做：

- 无。

### 步骤 3：修改 `confirm-writing-brief` 的确定性展示逻辑

状态：**已完成**

计划：

- 从 `context.input_data` 读取并验证 `topic`，不通过 LLM 推断或改写。
- 继续通过 `_required_dependency_text()` 原样读取两个 research 节点的全部
  `content`。
- 使用已经验证的 `analysis_text_lengths`，在“目标读者分析”和“写作角度分析”字段
  标题的括号中分别注明字数。
- 按步骤 2 的用户答复，使用四个字段构成唯一写作简报，不保留额外的 LLM 摘要或独立
  统计列表。
- 更新结构化 output，使主题及确认时展示的业务事实可以被审计。
- 将该步骤改为 `StepAgentMode.DISABLED`，并让 Skill 使用 `EmptySkillInput`，确保
  写作简报展示过程不调用 LLM。
- 添加详细中文注释，说明 `context.input_data`、`dependency_outputs`、
  `analysis_text_lengths` 和 `ConfirmationRequest` 的职责与协作关系，以及缺少这些
  确定性组合会导致的后果。

还要做：

- 无。

已经做：

- 已将专用 Handler 从 `_store_llm_output_for_brief_confirmation()` 改为
  `_build_writing_brief_confirmation()`；新名称直接表达它负责确定性构造简报，而不是
  保存 LLM 输出。
- 已从 `context.input_data` 读取并验证 `topic`，校验后原样展示，不通过 LLM 推断或
  改写。
- 已继续使用 `_writing_requirements_for_display()` 处理可选
  `writing_requirements`；未提供要求时显示明确说明，已提供时原样显示。
- 已通过 `_required_dependency_text()` 分别读取 `research-audience.content` 和
  `research-angle.content`，并将两个字符串原样嵌入简报，没有切片、摘要、压缩或二次
  文本处理。
- 已把用户可见内容组装为唯一的“写作简报”，内部依次包含：
  - 主题；
  - 写作要求；
  - `目标读者分析（{analysis_text_lengths["research-audience"]}字）`；
  - `写作角度分析（{analysis_text_lengths["research-angle"]}字）`。
- 已删除用户可见的额外 LLM 简报正文和独立 `analysis_text_lengths` 列表；
  `combined` 仍保留在结构化 output 的完整统计字典中，供审计使用。
- 已把完全相同的四字段简报写入步骤 output 的 `content`，使下游看到的业务内容与用户
  实际确认的内容一致；同时显式保存 `topic`、两项 research 原文、写作要求和完整长度
  统计。
- 已为新 Handler 添加详细中文注释，说明 `ArticleTaskInput`、`input_data`、
  `dependency_outputs`、`StepAgentMode.DISABLED`、`EmptySkillInput` 与
  `ConfirmationRequest` 如何配合，以及如果继续让 LLM 二次整理会产生什么后果。
- 已将 `confirm-writing-brief` 配置为 `StepAgentMode.DISABLED`，并将
  `tutorial-confirm-writing-brief` 的 `input_model` 改为 `EmptySkillInput`，确保确认
  步骤不调用 LLM。

### 步骤 4：同步 Workflow 描述和人工演练说明

状态：**已完成**

计划：

- 更新 `confirm-writing-brief` 的步骤 `description`。
- 更新 `tutorial-confirm-writing-brief` 的 `SkillDefinition.description`。
- 更新 `TEST_CONVERSATION_GUIDE`，准确描述用户可见字段、全文展示规则和括号内字数。
- 不新增或修改任何测试代码。

还要做：

- 无。

已经做：

- 已更新 `build_tutorial_definition()` 中步骤 4 的详细中文注释，说明四字段简报的来源、
  全文展示规则和 `StepAgentMode.DISABLED` 的作用。
- 已更新 `confirm-writing-brief` 的步骤 `description`，明确主题、写作要求和两项
  research 全文共同组成写作简报，字数来自 `analysis_text_lengths`。
- 已更新 `tutorial-confirm-writing-brief` 的 `SkillDefinition.description`，明确该
  Skill 不接收模型参数，全部展示内容由 Python Handler 确定性组装。
- 已更新 `TEST_CONVERSATION_GUIDE` 的人工对话说明，记录四个字段、research 全文直出、
  括号内字数和本步骤不调用 LLM 的行为。
- 没有新增或修改测试代码。

### 步骤 5：静态审阅与最终交接

状态：**已完成**

计划：

- 只通过人工阅读目标差异，核对四个字段、全文直出和字数来源。
- 检查修改文件的差异和工作树状态，确认没有触碰测试代码或无关文件。
- 遵守“不做测试”的要求，不运行测试、Workflow、编译测试或测试性质的验证命令。
- 更新本文档，写明最终已完成内容、剩余事项和交接注意事项。

还要做：

- 无。

已经做：

- 已人工审阅 `_build_writing_brief_confirmation()`，确认用户可见 prompt 只有一份
  “写作简报”，其中四个字段按“主题、写作要求、目标读者分析、写作角度分析”的顺序
  展示。
- 已确认 `research-audience.content` 和 `research-angle.content` 直接通过 f-string
  原样嵌入，没有调用摘要、切片、截断、压缩或其它文本转换逻辑。
- 已确认两个标题括号中的字数分别直接读取
  `analysis_text_lengths["research-audience"]` 和
  `analysis_text_lengths["research-angle"]`，没有重新估算。
- 已确认 `confirm-writing-brief` 使用 `StepAgentMode.DISABLED`，对应 Skill 使用
  `_build_writing_brief_confirmation` 和 `EmptySkillInput`，不存在对旧 Handler 或旧
  LLM 简报格式的兼容分支。
- 已确认目标函数旧名称 `_store_llm_output_for_brief_confirmation` 没有残留引用。
- 已执行仅针对目标业务文件和本文档的 `git diff --check`，检查通过，没有空白错误；
  该命令只检查补丁格式，不运行代码或测试。
- 已查看目标文件和测试目录的工作树状态。仓库原本存在多项测试文件改动，本次没有
  打开编辑、覆盖或整理这些既有改动；本次实际修改范围仅为
  `workflow.py` 和本文档。
- 遵照用户要求，没有新增或修改测试代码，也没有运行测试、Workflow、编译测试或
  测试性质的验证命令。

## 五、当前工作交接

步骤 1 至步骤 5 均已完成，没有剩余代码或文档工作。`confirm-writing-brief` 已改为
确定性直接步骤，四个字段共同构成唯一的写作简报；两项 research 全文原样展示，字数
分别就地标注。

后续接手者如要进行运行环境验收，可以按 `TEST_CONVERSATION_GUIDE` 执行人工对话并
观察 `ConfirmationRequest.prompt`，但这不属于本次工作范围。本次受“不做测试”约束，
没有进行任何运行验证。后续不得重新引入 LLM 二次简报，也不得对
`research-audience.content` 或 `research-angle.content` 做摘要、压缩或截断。

## 六、Lead Agent 展示字数提示强化

### 目的

运行观察发现，`_build_writing_brief_confirmation()` 生成的
`ConfirmationRequest.prompt` 已包含“目标读者分析（N字）”和“写作角度分析（N字）”，
但 Lead Agent 在把 Tool JSON 转成最终 Markdown 回复时重新组织了标题，删除了两个括号
内字数。最终回复中的“任务已进入确认阶段”“请问你同意这个写作方向吗”等文本并不存在
于 Handler 或 Tool 静态文案，证明丢失发生在模型展示层，而不是长度计算或 Handler
组装层。

### 步骤 6：强化 `ConfirmationRequest.prompt` 和 Tool 展示指令

状态：**已完成**

计划：

- 在 `ConfirmationRequest.prompt` 中明确要求原样保留两个带实际字数的完整标题，
  不得省略、改写或移动括号内统计。
- 强化教学 Tool 对 `WAITING_CONFIRMATION` 的 instruction，要求逐字展示 prompt，
  禁止重新排版时删除两个字数标题。
- 同步 `tutorial_guidance_task()` docstring，使 Lead Agent 在选择 Tool 和生成最终
  回复时都看到相同约束。
- 不改变四字段简报结构，不增加独立的第五个统计字段。
- 不修改 `TUTORIAL_VERSION`；版本是否升级由用户在了解现有任务影响后另行决定。
- 不新增、修改或运行测试。

已经做：

- 已确认当前代码在 `workflow.py` 中分别使用
  `analysis_text_lengths["research-audience"]` 和
  `analysis_text_lengths["research-angle"]` 构造标题。
- 已确认 `_tutorial_pending_interaction_payload()` 会把完整
  `ConfirmationRequest.prompt` 原样放入 Tool JSON。
- 已确认最终用户文本经过 Lead Agent 二次改写，不是 Handler 原文。
- 已在 `ConfirmationRequest.prompt` 中再次写入两个带实际统计值的完整标题，并明确
  禁止 Lead Agent 省略、改写、移动括号内字数或用不含字数的新标题替换。
- 已强化 `_tutorial_waiting_instruction()` 的 `WAITING_CONFIRMATION` 指令，要求逐字
  展示 `interaction.prompt`，禁止总结、压缩或重新组织 Markdown，尤其不能删除两项
  分析的实际字数。
- 已同步 `tutorial_guidance_task()` docstring，使 Tool 选择说明同样强调确认 prompt
  必须逐字展示以及两个字数标题必须原样输出。
- 已添加详细中文注释，说明 `ConfirmationRequest.prompt` 会经过 Lead Agent 生成最终
  消息，而 `StepAgentMode.DISABLED` 的 Skill description 无法约束这个外层展示阶段。
- 没有新增独立统计字段，四字段写作简报结构保持不变。
- 没有修改 `TUTORIAL_VERSION`。
- 已对本轮三个目标文件执行 `git diff --check`，检查通过；没有运行代码或测试。
- 没有新增、修改或运行测试代码；工作树中原有测试改动未被触碰。

还要做：

- 无。
