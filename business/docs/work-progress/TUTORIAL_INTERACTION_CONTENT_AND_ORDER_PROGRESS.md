# Tutorial 交互内容与确认/归档顺序改造进度及交接

## 一、工作目的

本次工作要调整
`business_platform.verticals.tutorial.workflow.build_tutorial_definition()` 中三处用户交互
和末段 DAG 顺序，使用户在确认或选择前能看到决定所需的完整业务内容：

1. `confirm-writing-brief` 除了 `writing_requirements`、目标读者分析和写作角度分析，
   还必须展示 `measure-analysis-text-length.analysis_text_lengths` 的三个确定性长度。
2. `choose-channel` 等待用户选择时，必须分别完整展示 `draft-outline.outline` 和
   `draft-article.article`。
3. 主 Workflow 改为先执行 `confirm-article`，再执行 `archive-article`。
4. `confirm-article` 必须展示待发布文章、`writing_requirements`、
   `review-clarity.content` 和 `review-style.content`，并询问用户归档/发布意图。

如果没有这些调整，用户会在缺少研究统计、完整草稿或评审意见的情况下确认后续动作；
而当前“先归档再确认”的顺序也无法在归档前形成明确人工屏障。

## 二、延续的用户约束

- 不新增或修改测试代码。
- 不运行测试、测试脚本或编译测试。
- 不增加前后版本兼容逻辑。
- 新增或修改的关键逻辑使用详细中文注释；注释中的代码实体保留英文标识。
- 当前工作拆分为步骤；每完成一步立即更新本文档。
- 用户没有明确指定、且会改变 DAG 或交互语义的设计选择，必须先确认再写运行代码。
- 工作树已有大量未提交改动，本次只做精确增量补丁，不整理无关改动。

## 三、现状核对

### `confirm-writing-brief`

- `_store_llm_output_for_brief_confirmation()` 已读取并验证
  `analysis_text_lengths`，也把三个长度写进 `ConfirmationRequest.prompt`。
- 但当前 prompt 只显示长度和确认问题；`writing_requirements`、目标读者分析、写作
  角度分析主要依赖 LLM 生成的 `prepared_input.content`，没有由 Handler 逐项确定性
  组装进展示文本。
- 本次应把四类事实和 LLM 简报统一放进用户可见 prompt，并继续使用 Python 统计值。

### `choose-channel`

- `RouterDefinition.prompt` 是定义期静态字符串。
- `RouterCoordinator.resolve()` 创建 `RouterSelectionRequest` 时直接使用静态
  `router.prompt`，因此 `workflow.py` 目前无法把运行时的 outline/article 插入 prompt。
- `_filter_channels()` 能读取 `RouterRuleContext.dependency_outputs`，但其 `reason`
  可能被合法 LLM suggestion 的 `reason` 覆盖，不能保证用户一定看到两个完整产物。
- 要稳定满足需求，需要一个可选、受控的运行时 selection prompt 来源；推荐让
  `RouterRuleResult` 提供可选 `selection_prompt`，由 `RouterCoordinator` 优先用于
  `RouterSelectionRequest.prompt`。只有显式返回该字段的 Rule 受影响，其他 Router
  保持现有静态 prompt。

### `confirm-article` 与 `archive-article`

- 当前顺序是 `review -> archive-article -> confirm-article -> finish-article`。
- `confirm-article` 当前返回 `ConfirmationRequest`，只能表达批准或拒绝；批准后步骤
  完成，拒绝后任务失败。
- `ConfirmationRequest` 不能表达“archive/publish”两个合法候选的二选一。如果按字面
  要求二选一，需要把 `confirm-article` 改成 Router 并把主 DAG 改成分支；这与“交换
  两个步骤次序、先 confirm 再 archive”的顺序链要求存在冲突。

## 四、实施步骤与状态

### 步骤 1：审计现有 DAG、Handler 和交互模型

状态：**已完成**

已经做：

- 已核对三个目标节点、相关 Skill binding、Router Rule、`RouterCoordinator`、
  `ConfirmationRequest` 和人工演练文档。
- 已确认长度统计本身已存在，缺口是用户可见内容的完整确定性组装。
- 已确认 `choose-channel` 的静态 prompt 无法直接展示运行时草稿。
- 已确认“归档/发布二选一”与顺序型 `ConfirmationRequest` 存在语义冲突。

还要做：

- 无。

### 步骤 2：确认 Router 动态展示方案和末段交互语义

状态：**已完成**

需要确认：

1. 是否采用可选 `RouterRuleResult.selection_prompt`，让 `_filter_channels()` 确定性
   组装大纲、初稿和选择问题。
2. `confirm-article` 是保持顺序确认屏障，询问“是否确认先归档、再发布”，还是改成
   真正的“归档/发布”二选一 Router。

已经做：

- 用户已确认采用可选 `RouterRuleResult.selection_prompt`。教程
  `_filter_channels()` 将从受检 `dependency_outputs` 读取 `draft-outline.outline`
  和 `draft-article.article`，确定性组装 `choose-channel` 的用户可见 prompt。
- 用户已确认 `confirm-article` 保持 `ConfirmationRequest` 顺序屏障，不改成 Router。
- 批准后的末段顺序确定为
  `review -> confirm-article -> archive-article -> finish-article`。
- `confirm-article` 的问题文案确定为“是否确认先归档、再发布”；拒绝仍沿用
  `ConfirmationRequest` 的既有失败语义。

还要做：

- 无。

### 步骤 3：实现写作简报与渠道选择展示

状态：**已完成**

计划：

- 强化 `_store_llm_output_for_brief_confirmation()` 的依赖输出验证和 prompt 组装。
- 按步骤 2 的确认实现 `choose-channel` 动态展示。
- 添加详细中文注释。

已经做：

- 新增 `_required_dependency_text()`，按稳定 `step_id` 和字段读取必需文本，并拒绝
  缺失、错误类型或空文本，避免用户在内容不完整时仍能确认或选择。
- 新增 `_writing_requirements_for_display()`，明确区分“没有额外写作要求”和非法空
  字符串。
- `_store_llm_output_for_brief_confirmation()` 现在确定性展示：
  `writing_requirements`、`research-audience.content`、
  `research-angle.content`、LLM 写作简报，以及 `analysis_text_lengths` 的
  `research-audience`、`research-angle`、`combined` 三个整数。
- 写作简报步骤的结构化 output 同步保留上述研究事实与统计值，方便审计和下游读取。
- `RouterRuleResult` 已增加可选 `selection_prompt`，并用详细中文注释说明它只控制
  展示，不改变候选白名单或状态。
- `RouterCoordinator.resolve()` 已在 Rule 返回 `selection_prompt` 时优先投影到
  `RouterSelectionRequest.prompt`，未提供时继续使用静态 `RouterDefinition.prompt`。
- `_filter_channels()` 已确定性读取 `draft-outline.outline` 与
  `draft-article.article`，在 `choose-channel` prompt 中分别完整展示后再询问渠道。

还要做：

- 无。

### 步骤 4：调整确认、归档和最终交付顺序

状态：**已完成**

计划：

- 按步骤 2 的确认调整 DAG。
- 为 `confirm-article` 增加专用 Handler，确定性展示文章、写作要求和两项评审意见。
- 确保归档 child handoff 和 `finish-article` 仍能直接读取完整文章。

已经做：

- 新增 `_store_llm_output_for_article_confirmation()`，验证并展示
  `prepared_input.article`、`writing_requirements`、`review-clarity.content` 和
  `review-style.content`。
- `confirm-article` 的 `ConfirmationRequest.prompt` 已明确询问“是否确认先归档、再
  发布”，risk 说明归档 child 完成后才会最终交付。
- `confirm-article` 的结构化 output 同步保存写作要求和两项评审意见，便于审计。
- 主 DAG 已从
  `review -> archive-article -> confirm-article -> finish-article` 改为
  `review -> confirm-article -> archive-article -> finish-article`。
- `confirm-article.after` 显式包含 `draft`、`choose-channel` 和 `review`，使 Agent
  直接看到大纲、初稿、渠道结果和两项评审，不依赖消息历史猜测。
- `archive-article.after` 已改为 `confirm-article`，未经用户批准不会创建归档 child。
- `finish-article.after` 同时包含 `confirm-article` 与 `archive-article`，保证其
  `dependency_outputs` 直接包含已确认完整文章和归档结果。
- `tutorial-confirm-article` 和 `tutorial-finish-article` 的 Skill 描述与 Handler
  绑定已同步新顺序和内容契约。

还要做：

- 无。

### 步骤 5：同步教程说明和架构文档

状态：**已完成**

计划：

- 更新 `workflow.py` 的结构概览、节点注释、Skill 描述和
  `TEST_CONVERSATION_GUIDE`。
- 若扩展通用 Router 契约，同步 workflows 文档和 `backend/AGENTS.md`。

已经做：

- `workflow.py` 的 DAG 结构概览、步骤编号、节点说明和 Skill 描述已同步
  `confirm -> archive -> finish` 顺序及新增展示内容。
- `TEST_CONVERSATION_GUIDE` 已明确：
  - 写作简报确认展示写作要求、两项研究、简报和三个长度；
  - 渠道选择展示完整大纲与完整 Markdown 初稿；
  - 双维度 review 完成后先进入发布前确认；
  - 用户确认后才创建归档 child，归档完成后最终交付。
- `workflows/README.md` 和 `TECHNICAL_GUIDE.md` 已说明
  `RouterRuleResult.selection_prompt` 的用途、默认回退和仅展示安全边界。
- `backend/AGENTS.md` 已同步通用 Router 的动态选择 prompt 架构约束。

还要做：

- 无。

### 步骤 6：静态差异检查与最终交接

状态：**已完成**

计划：

- 人工核对 DAG 依赖、交互内容和日志/文档。
- 执行目标文件 `git diff --check`。
- 确认未修改或运行测试。

已经做：

- 已人工核对 `confirm-writing-brief` prompt 的四类业务内容和三个
  `analysis_text_lengths` 键。
- 已人工核对 `choose-channel` 的动态 prompt 只读取
  `draft-outline.outline`/`draft-article.article`，候选权限仍来自静态白名单。
- 已人工核对末段依赖为
  `review -> confirm-article -> archive-article -> finish-article`，且
  `finish-article` 直接收到确认文章和归档结果。
- 已检索并确认没有残留“先 archive、后 confirm”的旧教程说明或旧
  `after="archive-article"` 依赖。
- 已对七个目标代码/文档文件执行 `git diff --check`，检查通过，没有空白错误。
- 未新增或修改任何测试代码，也没有运行测试、测试脚本、编译测试或 Workflow。

还要做：

- 无。受用户“不做测试”约束，尚未执行真实教学对话；后续运行验证应逐轮观察三个
  `WorkflowInteraction` 的实际展示内容和归档 child 的启动时机。

## 五、当前交接

步骤 1 至步骤 6 均已完成，没有剩余代码或文档工作。后续接手者只需在正常运行环境
执行人工教学对话，确认三个交互 prompt 和归档 child 的实际时序；不能把顺序确认改成
Router 分支，也不能依赖 LLM 自由 reason 来保证完整草稿展示。
