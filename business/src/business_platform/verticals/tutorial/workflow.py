"""一个面向初学者的 ``business_platform`` 工作流示例。

这个文件故意不接入 HTTP 路由、数据库或真实业务系统。它只使用内存 Repository，
因此可以作为阅读 ``business_platform`` 各模块关系的最小入口：

* ``verticals`` 放置具体业务领域；本例是假想的“文章写作”领域。
* ``workflows`` 定义、注册并推进可恢复的 DAG；这是本文件的重点。
* ``subject_memory`` 适合保存作者偏好、目标读者等长期事实。真实领域通常会先从它读取
  这些资料，再把资料放到 ``WorkflowEngine.start(..., input_data=...)`` 的输入中。
* ``persistence`` 为 SQL 运行提供 Repository 和迁移；本例以
  ``InMemoryTaskRepository`` 代替它，便于学习。
* ``integrations.deerflow`` 会把对话、HTTP 或 Tool 调用转换为本文件展示的
  ``start``、``advance``、``respond_to_interaction`` 等工作流操作。

运行本文件只会打印静态 DAG 和阅读指南，不会执行真实业务，也不会写入数据库：

    cd backend
    uv run python ../business/src/business_platform/verticals/tutorial/workflow.py

想真正创建可推进的内存引擎时，调用 ``create_tutorial_engine()`` 即可。
测试说明在 ``TEST_CONVERSATION_GUIDE`` 中；它是人工对话演练说明，而不是测试代码。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from business_platform.verticals.tutorial.constants import (
    ARCHIVE_TASK_NAME,
    EDITORIAL_REVIEW_TASK_NAME,
    TUTORIAL_TASK_NAME,
    TUTORIAL_VERSION,
    TUTORIAL_WORKFLOW_NAMESPACE,
)
from business_platform.workflows import (
    ConfirmationRequest,
    DispatchConfirmation,
    DispatchDefinition,
    DispatchRuleContext,
    DispatchRuleResult,
    DispatchSelector,
    InMemoryTaskRepository,
    InputRequest,
    SkillCandidate,
    SkillDefinition,
    SkillExecutionContext,
    SkillExecutionResult,
    SkillNeedsInput,
    StepAgentAction,
    StepAgentMode,
    StepStatus,
    SubworkflowHandoffMode,
    SubworkflowInputMapperContext,
    SubworkflowInputMapperResult,
    TaskDefinition,
    TaskRegistration,
    TaskStatus,
    WorkflowAgentDefinition,
    WorkflowCatalog,
    WorkflowEngine,
    WorkflowModelFactory,
    bind_dispatch,
    bind_skill,
    bind_subworkflow_input_mapper,
    dispatch,
    node,
    skill,
    subworkflow,
    workflow,
)

# 这些上限同时进入 Provider 可见的 Tool Schema 和服务端 Pydantic 校验。数值与垂直服务
# 现有边界保持一致：主题 2,000 字符、写作要求 10,000 字符、一般研究/审阅文本 20,000
# 字符、最终文章 100,000 字符。它们不是要求模型写满，而是防止一个节点无限生成正文，
# 直到 Provider 截断出损坏 Tool JSON。确需超过 100,000 字符的业务不能继续放宽单次
# Tool Call，应拆成分块生成并由 Python 确定性组装。
_TUTORIAL_TOPIC_MAX_LENGTH = 2_000
_TUTORIAL_REQUIREMENTS_MAX_LENGTH = 10_000
_TUTORIAL_SUPPORTING_TEXT_MAX_LENGTH = 20_000
_TUTORIAL_ARTICLE_MAX_LENGTH = 100_000
_TUTORIAL_REVIEW_FIELD_MAX_LENGTH = 4_000
_TUTORIAL_REVIEW_MAX_ISSUES = 12

# Mapper 名称属于父 Workflow Definition 的持久化调用合同，必须在版本内保持稳定。
# 编辑审阅与归档虽然都生成 ``ArticleHandoffTaskInput``，但它们读取不同的依赖节点；分成
# 两个名称可以让 Catalog 独立检查每条调用边，也避免以后修改其中一条时意外改变另一条。
_EDITORIAL_REVIEW_HANDOFF_MAPPER = "tutorial-editorial-review-handoff"
_ARCHIVE_ARTICLE_HANDOFF_MAPPER = "tutorial-archive-article-handoff"


class ArticleTaskInput(BaseModel):
    """文章根任务跨对话轮次积累的业务事实。

    ``topic`` 在 Model 层允许暂时缺省，使宿主可以先创建任务，再由
    ``collect-topic`` 产生必答的 ``InputRequest``。``writing_requirements`` 也允许
    缺省，但它是可选业务信息：没有该字段时工作流仍能继续，有值时后续步骤必须使用。
    ``TaskDefinition.normalize_input()`` 使用 ``exclude_unset=True``，因此宿主没有提交
    的可选字段不会被自动写成 ``None``，`WorkflowAgent` 可以区分“用户没有提供”和
    “输入中确实存在该字段”。

    `ArticleTaskInput` 是根任务启动参数和后续 `input_patch` 的共同运行时契约，并由
    `TaskDefinition` 投影为 schema。若没有这个 Model，不同对话轮次可能用不同字段名
    或不同类型表达同一事实，`collect-topic` 与后续写作步骤也就无法可靠共享输入。
    """

    model_config = ConfigDict(extra="forbid")

    topic: str | None = Field(
        default=None,
        min_length=1,
        max_length=_TUTORIAL_TOPIC_MAX_LENGTH,
        description="用户希望撰写文章的主题。",
    )
    writing_requirements: str | None = Field(
        default=None,
        min_length=1,
        max_length=_TUTORIAL_REQUIREMENTS_MAX_LENGTH,
        description=(
            "用户对文章篇幅、语气、受众、结构或格式等方面的可选写作要求；"
            "没有提供时不得阻塞任务。"
        ),
    )
    needs_editor_review: bool | None = Field(
        default=None,
        description="是否优先建议编辑审阅分支。",
    )


class ArticleHandoffTaskInput(BaseModel):
    """编辑和归档 child 在创建时必须收到的显式父子交接数据。

    与 `ArticleTaskInput` 不同，`topic` 和 `article` 在这里必须有值；父 Workflow 的
    handoff Mapper 无法取得这些必需字段时，必须明确请求补充资料或按依赖损坏失败，
    不能创建缺少文章正文的 child `TaskInstance`。`writing_requirements` 保持可选：父任务
    已经收集到要求时通过 handoff 显式传递，没有收集到时 child 仍可执行，且不得自行
    虚构要求。

    `ArticleHandoffTaskInput` 让编辑审阅和归档 child 只依赖父任务明确交接的数据，而不
    读取父 `WorkflowAgent` 的消息历史。若没有这个 Model，child 无法在创建前验证文章
    和可选写作要求的边界，也可能把父对话中未经确认的内容误当成业务事实。
    """

    model_config = ConfigDict(extra="forbid")

    topic: str = Field(
        min_length=1,
        max_length=_TUTORIAL_TOPIC_MAX_LENGTH,
        description="父任务已经确认的文章主题。",
    )
    article: str = Field(
        min_length=1,
        max_length=_TUTORIAL_ARTICLE_MAX_LENGTH,
        description="父任务交接的完整 Markdown 文章。",
    )
    writing_requirements: str | None = Field(
        default=None,
        min_length=1,
        max_length=_TUTORIAL_REQUIREMENTS_MAX_LENGTH,
        description=(
            "父任务已经收集的可选写作要求；没有提供时可省略，child 不得自行补写。"
        ),
    )


class TextOutputInput(BaseModel):
    """研究、简报、审阅和归档等通用文本 Skill 的业务参数。"""

    model_config = ConfigDict(extra="forbid")

    content: str = Field(
        min_length=1,
        max_length=_TUTORIAL_SUPPORTING_TEXT_MAX_LENGTH,
        description="当前写作步骤产出的完整文本，不得只返回占位符或执行说明。",
    )


class OutlineInput(BaseModel):
    """文章大纲 Skill 的结构化业务参数。"""

    model_config = ConfigDict(extra="forbid")

    outline: str = Field(
        min_length=1,
        max_length=_TUTORIAL_SUPPORTING_TEXT_MAX_LENGTH,
        description="文章标题与层级分明的详细大纲。",
    )


class ArticleOutputInput(BaseModel):
    """草稿、成稿和最终交付 Skill 共享的文章参数。"""

    model_config = ConfigDict(extra="forbid")

    article: str = Field(
        min_length=1,
        max_length=_TUTORIAL_ARTICLE_MAX_LENGTH,
        description="可直接阅读的完整 Markdown 文章。",
    )


class EditorialFeedbackInput(BaseModel):
    """编辑审阅 child 唯一 Skill 的结构化意见参数。"""

    model_config = ConfigDict(extra="forbid")

    feedback: str = Field(
        min_length=1,
        max_length=_TUTORIAL_SUPPORTING_TEXT_MAX_LENGTH,
        description="针对文章的具体编辑意见与可执行修改建议。",
    )


class ClarityReviewIssue(BaseModel):
    """`tutorial-review-clarity` 发现的一项可定位问题。

    该 Model 不与风格审阅共用。两个维度当前都需要位置、问题和建议，但它们允许的
    `category` 不同；分开定义可以让 Tool Schema 直接阻止风格问题混入清晰度结果，也为
    后续某一维度独立增加字段保留清楚的演进边界。
    """

    model_config = ConfigDict(extra="forbid")

    category: Literal[
        "structure",
        "reasoning",
        "comprehensibility",
        "requirement_compliance",
    ] = Field(description="问题所属的清晰度审阅维度。")
    location: str = Field(
        min_length=1,
        max_length=_TUTORIAL_REVIEW_FIELD_MAX_LENGTH,
        description="问题在文章中的标题、段落、句子或“全文”等明确位置。",
    )
    problem: str = Field(
        min_length=1,
        max_length=_TUTORIAL_REVIEW_FIELD_MAX_LENGTH,
        description="当前位置在结构、论证、可理解性或要求落实方面的具体问题。",
    )
    suggestion: str = Field(
        min_length=1,
        max_length=_TUTORIAL_REVIEW_FIELD_MAX_LENGTH,
        description="针对该问题可以直接执行的修改建议。",
    )


class ClarityReviewResult(BaseModel):
    """结构、论证与可理解性审阅的专用强类型结果。

    如果没有本 Model，模型只需把任意字符串塞进 `content` 就能通过校验，重写后的文章、
    普通说明和真正审阅意见在 Runtime 看来没有区别。`ClarityReviewResult` 把每个必须判断
    的维度和最终修订结论直接写进 Schema，下游可以按字段消费，而不必重新理解自由文本。
    """

    model_config = ConfigDict(extra="forbid")

    overall_assessment: str = Field(
        min_length=1,
        max_length=_TUTORIAL_REVIEW_FIELD_MAX_LENGTH,
        description="只从清晰度维度给出的总体评价，不得改写或续写文章正文。",
    )
    structure_assessment: str = Field(
        min_length=1,
        max_length=_TUTORIAL_REVIEW_FIELD_MAX_LENGTH,
        description="对文章层次、段落顺序、开头与结尾衔接的评价。",
    )
    reasoning_assessment: str = Field(
        min_length=1,
        max_length=_TUTORIAL_REVIEW_FIELD_MAX_LENGTH,
        description="对观点依据、论证连贯性和例子支撑作用的评价。",
    )
    comprehensibility_assessment: str = Field(
        min_length=1,
        max_length=_TUTORIAL_REVIEW_FIELD_MAX_LENGTH,
        description="对目标读者能否理解术语、句意和逻辑关系的评价。",
    )
    writing_requirements_assessment: str = Field(
        min_length=1,
        max_length=_TUTORIAL_REVIEW_FIELD_MAX_LENGTH,
        description=(
            "核对用户明确提供的 writing_requirements；没有明确要求时只说明未提供，"
            "不得自行编造要求。"
        ),
    )
    meets_writing_requirements: bool | None = Field(
        description=(
            "文章是否满足用户明确提供的 writing_requirements；没有明确要求时必须为 null。"
        )
    )
    needs_revision: bool = Field(description="从清晰度维度判断文章是否需要修改。")
    issues: tuple[ClarityReviewIssue, ...] = Field(
        max_length=_TUTORIAL_REVIEW_MAX_ISSUES,
        description=(
            "具体问题列表；没有问题时提交空数组，不得用一篇重写文章代替问题和建议。"
        ),
    )


class StyleReviewIssue(BaseModel):
    """`tutorial-review-style` 发现的一项可定位问题。"""

    model_config = ConfigDict(extra="forbid")

    category: Literal[
        "language",
        "rhythm",
        "tone",
        "readability",
        "requirement_compliance",
    ] = Field(description="问题所属的风格审阅维度。")
    location: str = Field(
        min_length=1,
        max_length=_TUTORIAL_REVIEW_FIELD_MAX_LENGTH,
        description="问题在文章中的标题、段落、句子或“全文”等明确位置。",
    )
    problem: str = Field(
        min_length=1,
        max_length=_TUTORIAL_REVIEW_FIELD_MAX_LENGTH,
        description="当前位置在语言、节奏、语气、可读性或要求落实方面的具体问题。",
    )
    suggestion: str = Field(
        min_length=1,
        max_length=_TUTORIAL_REVIEW_FIELD_MAX_LENGTH,
        description="针对该问题可以直接执行的修改建议。",
    )


class StyleReviewResult(BaseModel):
    """语言、节奏、语气与可读性审阅的专用强类型结果。

    `StyleReviewResult` 与 `ClarityReviewResult` 分开生成独立 Tool Schema。这样模型在
    `review-style` 步骤看不到结构、论证等另一维度字段，也不能再用含义宽泛的 `content`
    把整篇重写文章伪装成风格审阅成功结果。
    """

    model_config = ConfigDict(extra="forbid")

    overall_assessment: str = Field(
        min_length=1,
        max_length=_TUTORIAL_REVIEW_FIELD_MAX_LENGTH,
        description="只从风格维度给出的总体评价，不得改写或续写文章正文。",
    )
    language_assessment: str = Field(
        min_length=1,
        max_length=_TUTORIAL_REVIEW_FIELD_MAX_LENGTH,
        description="对措辞准确性、重复表达、病句和语言自然程度的评价。",
    )
    rhythm_assessment: str = Field(
        min_length=1,
        max_length=_TUTORIAL_REVIEW_FIELD_MAX_LENGTH,
        description="对长短句搭配、段落节奏和阅读停顿的评价。",
    )
    tone_assessment: str = Field(
        min_length=1,
        max_length=_TUTORIAL_REVIEW_FIELD_MAX_LENGTH,
        description="对文章语气与主题、目标读者和明确写作要求是否一致的评价。",
    )
    readability_assessment: str = Field(
        min_length=1,
        max_length=_TUTORIAL_REVIEW_FIELD_MAX_LENGTH,
        description="对整体阅读流畅度、表达密度和阅读负担的评价。",
    )
    writing_requirements_assessment: str = Field(
        min_length=1,
        max_length=_TUTORIAL_REVIEW_FIELD_MAX_LENGTH,
        description=(
            "核对用户明确提供的 writing_requirements；没有明确要求时只说明未提供，"
            "不得自行编造要求。"
        ),
    )
    meets_writing_requirements: bool | None = Field(
        description=(
            "文章是否满足用户明确提供的 writing_requirements；没有明确要求时必须为 null。"
        )
    )
    needs_revision: bool = Field(description="从风格维度判断文章是否需要修改。")
    issues: tuple[StyleReviewIssue, ...] = Field(
        max_length=_TUTORIAL_REVIEW_MAX_ISSUES,
        description=(
            "具体问题列表；没有问题时提交空数组，不得用一篇重写文章代替问题和建议。"
        ),
    )


class EmptySkillInput(BaseModel):
    """直接节点不接收外部业务参数时使用的封闭空契约。

    `StepAgentMode.DISABLED` 会让 `WorkflowAgent.execute_step_directly()` 以空对象校验
    当前 `SkillDefinition.input_model`，然后直接调用固定 Handler。`extra="forbid"`
    保证这个空对象不能携带伪造参数；真正的业务事实只能来自
    `SkillExecutionContext.input_data` 或 `dependency_outputs`。如果没有这个 Model，
    直接节点就无法同时满足 Skill 注册表“每项能力必须有明确输入 Schema”的约束。
    """

    model_config = ConfigDict(extra="forbid")


class CollectedTopicOutput(BaseModel):
    """主题收集步骤正式完成时写入任务快照的结果。"""

    model_config = ConfigDict(extra="forbid")

    topic: str = Field(
        min_length=1,
        max_length=_TUTORIAL_TOPIC_MAX_LENGTH,
    )
    writing_requirements: str | None = Field(
        default=None,
        min_length=1,
        max_length=_TUTORIAL_REQUIREMENTS_MAX_LENGTH,
    )


class AnalysisTextLengths(BaseModel):
    """两项研究文本及其确定性合并长度。"""

    model_config = ConfigDict(extra="forbid")

    research_audience: int = Field(alias="research-audience", ge=0)
    research_angle: int = Field(alias="research-angle", ge=0)
    combined: int = Field(ge=0)


class AnalysisTextLengthOutput(BaseModel):
    """长度统计步骤的正式输出外壳。"""

    model_config = ConfigDict(extra="forbid")

    analysis_text_lengths: AnalysisTextLengths


class WritingBriefOutput(BaseModel):
    """用户确认时展示、下游大纲也实际消费的唯一写作简报。"""

    model_config = ConfigDict(extra="forbid")

    content: str = Field(
        min_length=1,
        max_length=_TUTORIAL_SUPPORTING_TEXT_MAX_LENGTH,
    )
    topic: str = Field(
        min_length=1,
        max_length=_TUTORIAL_TOPIC_MAX_LENGTH,
    )
    writing_requirements: str | None = Field(
        default=None,
        min_length=1,
        max_length=_TUTORIAL_REQUIREMENTS_MAX_LENGTH,
    )
    research_audience: str = Field(
        min_length=1,
        max_length=_TUTORIAL_SUPPORTING_TEXT_MAX_LENGTH,
    )
    research_angle: str = Field(
        min_length=1,
        max_length=_TUTORIAL_SUPPORTING_TEXT_MAX_LENGTH,
    )
    analysis_text_lengths: AnalysisTextLengths


class ArticleConfirmationOutput(BaseModel):
    """文章确认屏障保存的文章、写作要求和两份结构化评审。"""

    model_config = ConfigDict(extra="forbid")

    article: str = Field(
        min_length=1,
        max_length=_TUTORIAL_ARTICLE_MAX_LENGTH,
    )
    writing_requirements: str | None = Field(
        default=None,
        min_length=1,
        max_length=_TUTORIAL_REQUIREMENTS_MAX_LENGTH,
    )
    review_clarity: ClarityReviewResult
    review_style: StyleReviewResult


def _build_article_handoff_result(
    context: SubworkflowInputMapperContext,
    *,
    article: str,
    decision_reason: str,
) -> SubworkflowInputMapperResult:
    """把父业务输入和一份受检文章确定性组装为 child handoff。

    主题与可选 ``writing_requirements`` 的权威来源始终是父任务业务输入，文章正文则由
    调用方从当前调用边的固定依赖 Model 中取得。本函数只组装
    ``ArticleHandoffTaskInput``，不会填写 owner、subject、parent 或 root 等任务树字段；
    那些身份仍由 ``TaskTreeOrchestrator`` 在 child 业务输入校验后统一注入。

    如果主题确实缺失，Mapper 明确返回 ``REQUEST_INPUT``，让现有 Interaction 状态机收集
    用户事实。依赖输出缺失或结构错误不会走到本函数，而会由具体 Mapper 抛出异常并形成
    ``WorkflowFailure``；这两类情况不能都伪装成“请用户补资料”。
    """

    parent_input = ArticleTaskInput.model_validate(context.input_data)
    if parent_input.topic is None:
        return SubworkflowInputMapperResult(
            action=StepAgentAction.REQUEST_INPUT,
            input_requests=(
                InputRequest(
                    path="/topic",
                    prompt="请补充这篇文章的明确主题。",
                    reason="创建文章子流程前必须知道父任务已经确认的主题。",
                    sensitive=False,
                ),
            ),
            decision_reason="父任务业务输入中仍缺少 child 必需的文章主题。",
        )

    raw_child_input: dict[str, object] = {
        "topic": parent_input.topic,
        "article": article,
    }
    # ``TaskDefinition.normalize_input()`` 会保留“字段未提交”和“显式提交 null”的区别。
    # Mapper 同样只在父业务输入中实际出现该键时交接它，避免把未提供的可选要求改写成
    # 一份看似由用户明确提交的 null。
    if "writing_requirements" in context.input_data:
        raw_child_input["writing_requirements"] = parent_input.writing_requirements
    child_input = ArticleHandoffTaskInput.model_validate(raw_child_input).model_dump(
        mode="json",
        exclude_unset=True,
    )
    return SubworkflowInputMapperResult(
        action=StepAgentAction.EXECUTE,
        child_input=child_input,
        decision_reason=decision_reason,
    )


def _map_editorial_review_handoff(
    context: SubworkflowInputMapperContext,
) -> SubworkflowInputMapperResult:
    """从 ``draft-article`` 原样提取初稿，创建编辑审阅 child 输入。

    ``choose-channel`` 的 Dispatch 只负责选中一路，不负责重新生成文章。这个 Mapper 使用
    ``ArticleOutputInput`` 复核固定依赖，再把正文与父任务主题、可选要求组合起来；因此
    选择编辑审阅分支不会产生第二次 LLM handoff，也不会让模型改写刚展示给用户的初稿。
    """

    draft_output = context.dependency_outputs.get("draft-article")
    if draft_output is None:
        raise ValueError("editorial review handoff requires draft-article output")
    draft = ArticleOutputInput.model_validate(draft_output)
    return _build_article_handoff_result(
        context,
        article=draft.article,
        decision_reason="已从固定 draft-article 输出和父业务输入组装编辑审阅 handoff。",
    )


def _map_archive_article_handoff(
    context: SubworkflowInputMapperContext,
) -> SubworkflowInputMapperResult:
    """从 ``confirm-article`` 原样提取已确认文章，创建归档 child 输入。

    归档必须使用用户确认屏障保存的正式文章，不能退回较早的草稿，也不能让 LLM 再次
    生成一篇正文。``ArticleConfirmationOutput`` 的完整校验同时确认审阅结果和文章外壳
    没有损坏；Mapper 只取其中的 ``article``，归档 child 需要的主题和可选要求继续来自
    父任务业务输入。
    """

    confirmation_output = context.dependency_outputs.get("confirm-article")
    if confirmation_output is None:
        raise ValueError("archive handoff requires confirm-article output")
    confirmation = ArticleConfirmationOutput.model_validate(confirmation_output)
    return _build_article_handoff_result(
        context,
        article=confirmation.article,
        decision_reason="已从固定 confirm-article 输出和父业务输入组装归档 handoff。",
    )


def _tutorial_agent(*, system_prompt: str) -> WorkflowAgentDefinition:
    """构造教程各 Workflow 独立使用的 Agent 配置。

    三个定义即使共享相同的演示模型提供商，也各自在 ``WorkflowCatalog`` 中得到一个
    ``WorkflowAgent``、独立 ``TaskInstance.agent_messages`` 与 Tool scope。这里把 Prompt
    放入定义本身，使任务恢复时能够审计其采用的业务 Agent 契约，而不是读取全局可变
    文本。
    """

    return WorkflowAgentDefinition(
        system_prompt=system_prompt, prompt_version=TUTORIAL_VERSION
    )


def _store_llm_output(context: SkillExecutionContext) -> SkillExecutionResult:
    """将当前唯一已绑定 LLM Tool 的受检参数保存为步骤输出。

    本教程不再使用模拟业务结果：文章研究、大纲、草稿、审阅和成稿都由
    ``WorkflowAgent`` 绑定当前 Skill 的 Tool schema 后生成，并已写在
    ``context.prepared_input``。这个极薄的 Handler 仅适配 Engine 的持久化结果协议，
    不再产生、改写或伪造任何业务内容。
    """

    return SkillCandidate(output=context.prepared_input)


def _collect_topic(context: SkillExecutionContext) -> SkillExecutionResult:
    """确定性检查并投影文章主题，不调用 LLM 推断缺失事实。

    `ArticleTaskInput` 已在任务创建和每次 `input_patch` 合并后完成类型校验，因此
    `context.input_data` 是这里唯一可信的用户事实来源。主题缺失时，Handler 返回
    `InputRequest`，由 `WorkflowEngine` 统一创建持久化交互并进入 `WAITING_INPUT`；
    主题存在时则原样输出，同时保留用户明确提交的可选 `writing_requirements`。

    这个 Handler 与 `StepAgentMode.DISABLED` 配合，避免为了判断一个字段是否存在而调用
    模型，也避免模型根据无关文本编造 `topic`。如果把检查继续留在 Prompt 中，Provider
    未返回 Tool Call 时会变成协议错误，而不是稳定、可恢复的补充输入状态。
    """

    topic = context.input_data.get("topic")
    if not topic:
        return SkillNeedsInput(
            requests=(
                InputRequest(
                    path="/topic",
                    prompt=(
                        "请告诉我希望写作的文章主题；如有篇幅、语气、受众、结构或"
                        "格式要求，也可以一并说明。"
                    ),
                    reason="后续研究与写作步骤必须先获得明确的文章主题。",
                    sensitive=False,
                ),
            )
        )

    return SkillCandidate(
        output={
            "topic": topic,
            "writing_requirements": context.input_data.get("writing_requirements"),
        }
    )


def _measure_analysis_text_length(
    context: SkillExecutionContext,
) -> SkillExecutionResult:
    """用 Python ``len()`` 分别及合并统计 research 输出，绝不让 LLM 计算长度。

    此 Handler 不读取 LLM 的 ``prepared_input``，而是按稳定的上游步骤 ID 分别从
    两个已完成输出中提取 ``content`` 字段。随后用 ``len()`` 分别计算两段文本长度，
    并计算以两个换行符连接后的合并文本长度。这样计算结果可复现、精确，且不受模型
    估算、格式或语言能力影响。
    """

    analysis_texts: dict[str, str] = {}
    for step_id in ("research-audience", "research-angle"):
        output = context.dependency_outputs.get(step_id)
        if output is None:
            raise ValueError(f"missing analysis output from {step_id}")
        content = output.get("content")
        if not isinstance(content, str):
            raise ValueError(f"{step_id} must output a string content field")
        analysis_texts[step_id] = content
    combined_text = "\n\n".join(analysis_texts.values())
    return SkillCandidate(
        output={
            "analysis_text_lengths": {
                "research-audience": len(analysis_texts["research-audience"]),
                "research-angle": len(analysis_texts["research-angle"]),
                "combined": len(combined_text),
            }
        }
    )


def _required_dependency_text(
    dependency_outputs: Mapping[str, Mapping[str, object]],
    *,
    step_id: str,
    field: str,
) -> str:
    """从一个已完成依赖中读取必需文本，供确定性交互 prompt 组装使用。

    `WorkflowAgent` 会把依赖输出提供给 LLM，但用户确认文本属于可信 Handler 的职责，
    不能再次要求模型“概括一下上游内容”。本辅助函数由写作简报、渠道选择和发布确认
    共用：它按稳定 `step_id`/`field` 读取原始结果并拒绝缺失、错误类型或空文本。没有
    这道检查，交互 prompt 可能悄悄显示空占位，用户却仍能批准或选择后续动作。
    """

    output = dependency_outputs.get(step_id)
    if not isinstance(output, Mapping):
        raise ValueError(f"missing dependency output from {step_id}")
    value = output.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{step_id} must output a non-empty string {field} field")
    return value


def _writing_requirements_for_display(context: SkillExecutionContext) -> str:
    """把可选 `writing_requirements` 转成明确、不可误解的用户展示文本。"""

    writing_requirements = context.input_data.get("writing_requirements")
    if writing_requirements is None:
        return "未提供额外写作要求。"
    if not isinstance(writing_requirements, str) or not writing_requirements.strip():
        raise ValueError("writing_requirements must be a non-empty string when present")
    return writing_requirements


def _requirements_result_for_display(value: bool | None) -> str:
    """把三态写作要求结论转换成稳定展示文字。"""

    if value is None:
        return "未提供明确写作要求，不作符合性布尔判断"
    return "符合" if value else "不符合"


def _render_clarity_review(review: ClarityReviewResult) -> str:
    """按固定顺序完整渲染 `ClarityReviewResult`。

    模型负责提出审阅判断，Python 只负责展示，不总结或选择性省略字段。如果直接让
    `confirm-article` 的模型重新整理结构化结果，它可能只保留总评而丢掉问题清单；固定渲染
    让用户看到的内容与持久化审阅结果一一对应。
    """

    lines = [
        f"总体评价：{review.overall_assessment}",
        f"结构评价：{review.structure_assessment}",
        f"论证评价：{review.reasoning_assessment}",
        f"可理解性评价：{review.comprehensibility_assessment}",
        f"写作要求核对：{review.writing_requirements_assessment}",
        "写作要求符合结论："
        + _requirements_result_for_display(review.meets_writing_requirements),
        f"是否需要修改：{'是' if review.needs_revision else '否'}",
        "具体问题与建议：",
    ]
    category_labels = {
        "structure": "结构",
        "reasoning": "论证",
        "comprehensibility": "可理解性",
        "requirement_compliance": "写作要求落实",
    }
    if not review.issues:
        lines.append("- 未发现需要单独列出的清晰度问题。")
    for index, issue in enumerate(review.issues, start=1):
        lines.extend(
            (
                f"{index}. [{category_labels[issue.category]}] 位置：{issue.location}",
                f"   问题：{issue.problem}",
                f"   建议：{issue.suggestion}",
            )
        )
    return "\n".join(lines)


def _render_style_review(review: StyleReviewResult) -> str:
    """按固定顺序完整渲染 `StyleReviewResult`。"""

    lines = [
        f"总体评价：{review.overall_assessment}",
        f"语言评价：{review.language_assessment}",
        f"节奏评价：{review.rhythm_assessment}",
        f"语气评价：{review.tone_assessment}",
        f"可读性评价：{review.readability_assessment}",
        f"写作要求核对：{review.writing_requirements_assessment}",
        "写作要求符合结论："
        + _requirements_result_for_display(review.meets_writing_requirements),
        f"是否需要修改：{'是' if review.needs_revision else '否'}",
        "具体问题与建议：",
    ]
    category_labels = {
        "language": "语言",
        "rhythm": "节奏",
        "tone": "语气",
        "readability": "可读性",
        "requirement_compliance": "写作要求落实",
    }
    if not review.issues:
        lines.append("- 未发现需要单独列出的风格问题。")
    for index, issue in enumerate(review.issues, start=1):
        lines.extend(
            (
                f"{index}. [{category_labels[issue.category]}] 位置：{issue.location}",
                f"   问题：{issue.problem}",
                f"   建议：{issue.suggestion}",
            )
        )
    return "\n".join(lines)


def _store_llm_output_for_article_confirmation(
    context: SkillExecutionContext,
) -> SkillExecutionResult:
    """完整展示双维度结构化评审、待发布文章和写作要求，再设置确认屏障。

    当前 `confirm-article` 仍是 `ConfirmationRequest`，不是 Dispatch。批准表示用户同意
    DAG 继续执行 `archive-article`，归档完成后再由 `finish-article` 交付发布稿；拒绝
    沿用 Engine 的确认拒绝失败语义。该 Handler 只负责组合已经受检的模型文章、任务
    输入和两个 review 输出，不重新生成或改写审阅内容。若没有这个专用 Handler，通用
    `_store_llm_output` 无法保证用户在归档前看到两项结构化评审的全部字段。

    `ConfirmationRequest.prompt` 最终还会由外层 Lead Agent 转成用户回复，因此展示
    约束必须写在 prompt 本身，并把两份确定性渲染文本放在待发布文章之前。这样 Lead Agent
    不能再用“文章已通过评审”等结论替代具体维度和问题清单。
    """

    article = context.prepared_input.get("article")
    if not isinstance(article, str) or not article.strip():
        raise ValueError("confirm-article requires a non-empty prepared article")
    writing_requirements = _writing_requirements_for_display(context)
    clarity_payload = context.dependency_outputs.get("review-clarity")
    if not isinstance(clarity_payload, Mapping):
        raise ValueError("missing structured review output from review-clarity")
    clarity_review = ClarityReviewResult.model_validate(clarity_payload)
    style_payload = context.dependency_outputs.get("review-style")
    if not isinstance(style_payload, Mapping):
        raise ValueError("missing structured review output from review-style")
    style_review = StyleReviewResult.model_validate(style_payload)
    clarity_display = _render_clarity_review(clarity_review)
    style_display = _render_style_review(style_review)

    return SkillCandidate(
        output={
            **context.prepared_input,
            "writing_requirements": context.input_data.get("writing_requirements"),
            "review_clarity": clarity_review.model_dump(mode="json"),
            "review_style": style_review.model_dump(mode="json"),
        },
        post_accept_confirmation_request=ConfirmationRequest(
            prompt=(
                "展示要求（必须遵守）：以下确认内容必须完整展示给用户。必须先逐字"
                "复制 tutorial-review-clarity 和 tutorial-review-style 的结构化审阅"
                "展示文本，不得总结、压缩、改写、截断或省略任何字段，也不得用"
                "“文章已通过评审”或其他结论替代具体维度与问题清单；两个开始/结束"
                "标记及其间的全部文本都必须"
                "出现在最终回复中。\n\n"
                "===== tutorial-review-clarity 结构化审阅开始 =====\n"
                f"{clarity_display}\n"
                "===== tutorial-review-clarity 结构化审阅结束 =====\n\n"
                "===== tutorial-review-style 结构化审阅开始 =====\n"
                f"{style_display}\n"
                "===== tutorial-review-style 结构化审阅结束 =====\n\n"
                "待发布文章：\n"
                f"{article}\n\n"
                "writing_requirements：\n"
                f"{writing_requirements}\n\n"
                "是否确认先归档、再发布？"
            ),
            risk=(
                "确认后将先创建独立归档子任务；归档完成后，Workflow 才会整理并交付"
                "最终发布文章。"
            ),
        ),
    )


def _build_writing_brief_confirmation(
    context: SkillExecutionContext,
) -> SkillExecutionResult:
    """确定性组装四字段写作简报，并在 draft 阶段前创建人工确认屏障。

    这个 Handler 是 `confirm-writing-brief` 的业务展示边界。它与
    `StepAgentMode.DISABLED`、`EmptySkillInput` 配合，不接收也不生成任何 LLM
    `prepared_input`；主题和写作要求来自受 `ArticleTaskInput` 校验的 `input_data`，
    两项分析全文来自 research 节点的 `dependency_outputs`，字数则来自
    `measure-analysis-text-length` 的 Python `len()` 统计。这样既能让四个字段共同
    构成唯一的写作简报，也能保证 research 原文不会在确认阶段被总结、压缩或改写。

    如果没有这个确定性 Handler，而是继续让 `WorkflowAgent` 生成一段新的
    `prepared_input.content`，用户看到的将是模型二次整理后的摘要，无法保证包含两项
    research 的全部文本，也无法保证括号内字数与展示正文一一对应。
    """

    statistics = context.dependency_outputs.get("measure-analysis-text-length", {}).get(
        "analysis_text_lengths"
    )
    if not isinstance(statistics, dict) or any(
        not isinstance(statistics.get(key), int)
        for key in ("research-audience", "research-angle", "combined")
    ):
        raise ValueError("missing deterministic analysis text length statistics")

    # `topic` 是四字段写作简报的第一项。虽然 `collect-topic` 已经确保缺少主题时任务会
    # 停在 `WAITING_INPUT`，这里仍在最终展示边界校验类型和内容，避免损坏的恢复数据
    # 生成一个可以被用户误确认的空主题简报。校验后直接使用原文，不做清理或改写。
    topic = context.input_data.get("topic")
    if not isinstance(topic, str) or not topic.strip():
        raise ValueError("confirm-writing-brief requires a non-empty topic")

    writing_requirements = _writing_requirements_for_display(context)
    audience_research = _required_dependency_text(
        context.dependency_outputs,
        step_id="research-audience",
        field="content",
    )
    angle_research = _required_dependency_text(
        context.dependency_outputs,
        step_id="research-angle",
        field="content",
    )

    # `brief` 既是用户可见的写作简报正文，也是本步骤写入 output 的 `content`。下游
    # `draft-outline` 因而读取到与用户实际确认完全一致的四字段内容，不会读取另一份
    # 隐藏的 LLM 摘要。两个 research 字符串通过 f-string 原样嵌入，既不切片也不调用
    # 文本处理函数；标题中的字数直接引用已经验证的确定性统计结果。
    brief = (
        "主题：\n"
        f"{topic}\n\n"
        "写作要求：\n"
        f"{writing_requirements}\n\n"
        f"目标读者分析（{statistics['research-audience']}字）：\n"
        f"{audience_research}\n\n"
        f"写作角度分析（{statistics['research-angle']}字）：\n"
        f"{angle_research}"
    )

    # `ConfirmationRequest.prompt` 会先作为 Tool JSON 交给 Lead Agent，再由 Lead Agent
    # 生成最终用户消息；它并不是绕过模型的直接 UI 渲染。虽然上面的字段标题已经带有
    # 实际字数，模型仍可能在重新排版时删除括号。因此 prompt 在同一可信 Handler 中
    # 再明确列出必须原样保留的两个完整标题，使生成阶段和展示阶段都能看到约束。若只
    # 修改 Skill description，当前步骤使用 `StepAgentMode.DISABLED`，该说明不会经过
    # WorkflowAgent，也无法约束外层 Lead Agent 的最终回复。
    return SkillCandidate(
        output={
            "content": brief,
            "topic": topic,
            "writing_requirements": context.input_data.get("writing_requirements"),
            "research_audience": audience_research,
            "research_angle": angle_research,
            "analysis_text_lengths": statistics,
        },
        post_accept_confirmation_request=ConfirmationRequest(
            prompt=(
                "写作简报：\n"
                f"{brief}\n\n"
                "展示约束（必须遵守）：向用户展示本写作简报时，必须原样保留完整标题"
                f"“目标读者分析（{statistics['research-audience']}字）”和"
                f"“写作角度分析（{statistics['research-angle']}字）”；不得省略、"
                "改写或移动这两个括号内的字数统计，也不得用不含字数的新标题替换"
                "它们。\n\n"
                "是否以此简报继续撰写？"
            ),
            risk="确认后，后续大纲和初稿将以这份简报作为写作依据。",
        ),
    )


def _filter_channels(context: DispatchRuleContext) -> DispatchRuleResult:
    """筛选渠道候选，并用已完成 draft 结果构造本次动态选择 prompt。

    Rule 总是允许两个定义期候选，并根据输入推荐其中一个；同时从
    `DispatchRuleContext.dependency_outputs` 读取大纲和初稿，放进
    `DispatchRuleResult.confirmation_prompt`。`DispatchCoordinator` 只把该字段作为
    `DispatchSelectionRequest.prompt` 展示，不会从文章正文解析候选或执行分支。主 DAG
    设置了 `confirmation=ALWAYS`，所以 Rule 与 LLM 的推荐和完整草稿只帮助用户判断，
    最终仍由用户提交白名单内的候选 ID。
    """

    outline = _required_dependency_text(
        context.dependency_outputs,
        step_id="draft-outline",
        field="outline",
    )
    article = _required_dependency_text(
        context.dependency_outputs,
        step_id="draft-article",
        field="article",
    )
    wants_editor_review = bool(context.input_data.get("needs_editor_review"))
    return DispatchRuleResult(
        allowed_candidate_ids=("publish", "editor-review"),
        recommended_candidate_id=(
            "editor-review" if wants_editor_review else "publish"
        ),
        reason="用户要求编辑审阅时推荐审阅分支；否则推荐直接整理成稿。",
        confirmation_prompt=(
            "文章标题与详细大纲（draft-outline）：\n"
            f"{outline}\n\n"
            "完整的 Markdown 文章初稿（draft-article）：\n"
            f"{article}\n\n"
            "请选择直接整理为成稿，或交给编辑审阅后再继续。"
        ),
    )


def build_tutorial_definition() -> TaskDefinition:
    """用 ``WorkflowPipeline`` 构建一张涵盖全部常用 DAG 结构的静态图。

    结构概览（箭头表示 ``after`` 产生的依赖）：

    ``step`` → ``parallel`` → ``step`` → ``step`` → ``serial`` → ``dispatch``
    → ``fan_out`` → ``step`` → ``subworkflow`` → ``step``

    每一个阶段名（例如 ``research``）只在构建期存在。Pipeline 会把
    ``after="research"`` 展开成该阶段所有具体步骤 ID，运行时只使用稳定的步骤 ID。
    """

    definition = (
        workflow(
            name=TUTORIAL_TASK_NAME,
            workflow_namespace=TUTORIAL_WORKFLOW_NAMESPACE,
            version=TUTORIAL_VERSION,
            description="教学用：从主题到可发布文章的完整 Pipeline DAG。",
            agent=_tutorial_agent(
                system_prompt="你负责文章写作主流程。仅基于当前任务输入、依赖输出和本任务的"
                "历史 Tool 调用准备当前 LLM 步骤的唯一 Tool 参数。collect-topic 已由"
                "确定性 Handler 校验并输出 topic 与可选 writing_requirements；不得"
                "重新推断或改写这些事实。若后续当前步骤仍缺少安全执行所需的信息，必须"
                "通过唯一 Tool 返回 REQUEST_INPUT，不得编造 arguments。若 "
                "writing_requirements 已提供，必须在适用的写作步骤中忠实遵循；若没有，"
                "不得自行虚构要求。每个写作步骤必须产出描述所要求的实际内容，不得返回"
                "占位文本、执行计划或调用其它工作流的能力，也不得改变 DAG。"
            ),
            input_model=ArticleTaskInput,
        )
        # 1. ``step``：确定性输入收集节点。`StepAgentMode.DISABLED` 保证这里完全不
        #    调用 LLM；`_collect_topic` 只检查受检任务输入，并通过 `InputRequest`
        #    复用 Engine 的等待输入状态机。
        .step(
            step_id="collect-topic",
            target=skill(
                name="tutorial-collect-article-topic", version=TUTORIAL_VERSION
            ),
            description=(
                "直接检查 task.input_data 中是否已有文章主题。缺少 topic 时由 Python "
                "Handler 返回 /topic 的 InputRequest；存在时原样输出 topic 与用户已经"
                "提供的可选 writing_requirements，不进行任何模型推断。"
            ),
            agent_mode=StepAgentMode.DISABLED,
        )
        # 2. ``parallel``：同一阶段内的两个 ``node(...)`` 共享相同依赖，可被引擎
        #    并行调度。每个节点都拥有明确、稳定的步骤 ID 和说明。
        .parallel(
            "research",
            node(
                node_id="research-audience",
                target=skill(
                    name="tutorial-research-audience", version=TUTORIAL_VERSION
                ),
                description=(
                    "显式节点：分析主题的目标读者、需求与知识门槛；若提供了 "
                    "writing_requirements，分析必须与其保持一致。"
                ),
            ),
            node(
                node_id="research-angle",
                target=skill(name="tutorial-research-angle", version=TUTORIAL_VERSION),
                description=(
                    "显式节点：确定有价值的写作角度与核心论点，并遵循已提供的 "
                    "writing_requirements。"
                ),
            ),
            after="collect-topic",
        )
        # 3. 确定性计算步骤：`StepAgentMode.DISABLED` 让节点直接读取两个 research
        #    输出，并用 Python `len()` 统计每段文本和合并文本的长度；结果会成为下一
        #    步可见的依赖输出。
        .step(
            step_id="measure-analysis-text-length",
            target=skill(
                name="tutorial-measure-analysis-text-length",
                version=TUTORIAL_VERSION,
            ),
            after="research",
            description="用 Python len() 分别统计两个 research 分析文本及其合并文本的字符长度。",
            agent_mode=StepAgentMode.DISABLED,
        )
        # 4. `WAITING_CONFIRMATION`：并行研究结束并完成长度统计后，由确定性 Handler
        #    把主题、写作要求、目标读者分析全文和写作角度分析全文组装成写作简报。
        #    `StepAgentMode.DISABLED` 保证本步骤不会再调用 LLM 总结或压缩 research
        #    输出；用户确认完成后，才允许进入串行的大纲和初稿步骤。
        .step(
            step_id="confirm-writing-brief",
            target=skill(
                name="tutorial-confirm-writing-brief", version=TUTORIAL_VERSION
            ),
            after=("research", "measure-analysis-text-length"),
            description=(
                "确定性组装由主题、写作要求、目标读者分析全文和写作角度分析全文构成的"
                "写作简报；两项分析分别在标题括号内展示 analysis_text_lengths 的对应"
                "字数，然后等待用户确认。"
            ),
            agent_mode=StepAgentMode.DISABLED,
        )
        # 5. ``serial``：第一个节点依赖已确认的写作简报，后续节点依赖前一个。
        #    本阶段故意包含两个 ``node(...)``：第二个节点只会在第一个节点完成后执行。
        .serial(
            "draft",
            node(
                node_id="draft-outline",
                target=skill(name="tutorial-create-outline", version=TUTORIAL_VERSION),
                description=(
                    "结合研究结果生成文章标题与详细大纲；存在 "
                    "writing_requirements 时必须逐项落实。"
                ),
            ),
            node(
                node_id="draft-article",
                target=skill(name="tutorial-write-draft", version=TUTORIAL_VERSION),
                description=(
                    "根据大纲撰写完整的 Markdown 文章初稿，并遵循已提供的 "
                    "writing_requirements。"
                ),
            ),
            after="confirm-writing-brief",
        )
        # 6. ``dispatch``：草稿完成后，用户在可直接润色和交给编辑审阅之间选择。它是
        #    ``WAITING_SELECTION`` 的示例，并确保 serial() 与 fan_out() 之间存在一次
        #    明确的人机交互。
        .dispatch(
            step_id="choose-channel",
            candidates={
                "publish": skill(
                    name="tutorial-publish-article", version=TUTORIAL_VERSION
                ),
                "editor-review": subworkflow(
                    workflow_namespace=TUTORIAL_WORKFLOW_NAMESPACE,
                    task_name=EDITORIAL_REVIEW_TASK_NAME,
                    definition_version=TUTORIAL_VERSION,
                    handoff_mode=SubworkflowHandoffMode.MAPPER,
                    mapper_name=_EDITORIAL_REVIEW_HANDOFF_MAPPER,
                ),
            },
            selector=DispatchSelector.RULE_AND_LLM,
            confirmation=DispatchConfirmation.ALWAYS,
            rule_name="tutorial-filter-channels",
            selector_prompt=(
                "结合当前主题、写作要求、大纲和初稿，在合法候选中给出你的独立建议。"
            ),
            confirmation_prompt="请选择直接整理为成稿，或交给编辑审阅后再继续。",
            after="draft",
            description=(
                "Rule 筛选可发布与编辑审阅候选，并在动态 confirmation_prompt 中分别完整"
                "展示 draft-outline 大纲和 draft-article 初稿，用户最终确认或改选。"
            ),
        )
        # 7. ``fan_out``：在定义加载时把一个固定集合展开为并行节点，而不是在运行时
        #    动态改图。items/key/id_for 必须稳定，才能安全恢复历史任务。
        .fan_out(
            stage="review",
            items=("clarity", "style"),
            key=lambda focus: focus,
            target=lambda focus: skill(
                name=f"tutorial-review-{focus}", version=TUTORIAL_VERSION
            ),
            after="choose-channel",
            id_for=lambda focus: f"review-{focus}",
            description=lambda focus: f"从{focus}维度审阅文章初稿并提出具体修改建议。",
        )
        # 8. 先设置人工确认屏障。`after` 显式包含 draft、choose-channel 和 review，
        #    不只是为了满足拓扑顺序，还让当前 `WorkflowAgent` 在准备待发布文章时直接
        #    看到大纲、初稿、所选渠道结果和两项 review 输出。若只依赖 review，文章和
        #    Dispatch 结果只能从消息历史间接恢复，业务交接边界会变得不清晰。
        .step(
            step_id="confirm-article",
            target=skill(name="tutorial-confirm-article", version=TUTORIAL_VERSION),
            after=("draft", "choose-channel", "review"),
            description=(
                "综合初稿、渠道结果、tutorial-review-clarity、"
                "tutorial-review-style 和 writing_requirements 准备待发布文章；"
                "Handler 必须分别按 ClarityReviewResult 和 StyleReviewResult 复核依赖"
                "输出，再由 Python 按固定字段顺序完整渲染，不得总结、压缩、改写、"
                "截断、省略或用“文章已通过评审”等结论替代，然后展示文章并询问"
                "是否确认先归档、再发布。"
            ),
        )
        # 9. 用户批准 `confirm-article` 后再显式创建独立、可持久化的归档子任务。父
        #    确定性 Mapper 从确认步骤的结构化 output 取得完整文章并按 child
        #    `ArticleHandoffTaskInput` 交接，不调用 LLM；未经确认时本节点不会启动。
        .subworkflow(
            step_id="archive-article",
            workflow_namespace=TUTORIAL_WORKFLOW_NAMESPACE,
            task_name=ARCHIVE_TASK_NAME,
            definition_version=TUTORIAL_VERSION,
            handoff_mode=SubworkflowHandoffMode.MAPPER,
            mapper_name=_ARCHIVE_ARTICLE_HANDOFF_MAPPER,
            after="confirm-article",
            description=(
                "用户确认后，把主题、已确认的待发布文章和 writing_requirements 显式"
                "交给独立子流程生成归档摘要。"
            ),
        )
        # 10. 最终交付同时直接依赖确认文章和归档结果。虽然 archive-article 已经依赖
        #     confirm-article，保留这条直接边仍能让 `dependency_outputs` 明确携带文章，
        #     避免 `finish-article` 从 Agent 历史或归档摘要反向猜测正文。
        .step(
            step_id="finish-article",
            target=skill(name="tutorial-finish-article", version=TUTORIAL_VERSION),
            after=("confirm-article", "archive-article"),
            description=(
                "确认且归档完成后，整理并交付符合 writing_requirements 的最终文章。"
            ),
        )
        .build()
    )
    return definition


def build_editorial_review_definition() -> TaskDefinition:
    """定义 Dispatch 候选会启动的编辑审阅子工作流。

    该定义独立持久化，父任务只等待其终态。父 Workflow 的确定性 Mapper 必须通过受
    schema 约束的 handoff 显式交接主题、文章和已经收集的可选 `writing_requirements`，子任务不会
    读取父 Agent 的消息历史。这样既能让 child 按用户要求审阅，又不会把父对话中未经
    schema 验证的内容泄漏到 child；如果没有这个独立定义，编辑审阅将无法形成可恢复、
    可审计的 `TaskInstance`。
    """

    definition = (
        workflow(
            name=EDITORIAL_REVIEW_TASK_NAME,
            workflow_namespace=TUTORIAL_WORKFLOW_NAMESPACE,
            version=TUTORIAL_VERSION,
            agent=_tutorial_agent(
                system_prompt="你负责文章编辑审阅子流程。仅基于父任务显式交接的主题、"
                "文章和可选 writing_requirements，通过当前唯一 Tool 产出具体、可执行"
                "的编辑意见；存在 writing_requirements 时必须据此检查文章，缺少时不得"
                "自行虚构要求。不能读取或改写父 Agent 的消息、工具调用或状态。"
            ),
            input_model=ArticleHandoffTaskInput,
        )
        .step(
            step_id="editorial-feedback",
            target=skill(name="tutorial-editorial-feedback", version=TUTORIAL_VERSION),
        )
        .build()
    )
    return definition


def build_archive_definition() -> TaskDefinition:
    """定义主流程显式调用的归档跟进子工作流。

    它展示即使没有 Dispatch，主 DAG 也能通过 ``subworkflow`` 创建独立、可恢复的子
    任务，用于隔离归档、审批或异步处理等责任。父 Workflow 的确定性 Mapper 通过
    `ArticleHandoffTaskInput` 交接主题、文章和可选 `writing_requirements`；没有这项
    显式 handoff，归档 child 就只能依赖父消息历史，无法获得稳定、可验证的业务输入。
    """

    definition = (
        workflow(
            name=ARCHIVE_TASK_NAME,
            workflow_namespace=TUTORIAL_WORKFLOW_NAMESPACE,
            version=TUTORIAL_VERSION,
            agent=_tutorial_agent(
                system_prompt="你负责文章归档子流程。只基于父任务显式交接的主题、文章和"
                "可选 writing_requirements，通过当前唯一 Tool 写出准确的归档摘要；"
                "提供了 writing_requirements 时在摘要中如实记录，缺少时不得虚构。父"
                "流程的消息历史和其它 Tools 均不在你的可见范围内。"
            ),
            input_model=ArticleHandoffTaskInput,
        )
        .step(
            step_id="archive-article",
            target=skill(name="tutorial-archive-article", version=TUTORIAL_VERSION),
        )
        .build()
    )
    return definition


def _skill_binding(
    *,
    name: str,
    description: str,
    handler: Callable[[SkillExecutionContext], SkillExecutionResult],
    input_model: type[BaseModel],
    output_model: type[BaseModel],
):
    """减少教学示例中重复的 ``SkillDefinition`` 样板。

    所有教学 Skill 使用 ``TUTORIAL_VERSION``，并显式携带 ``input_model``。该 Model
    同时生成当前唯一 LLM Tool 的 arguments Schema，并在可信服务端执行 Pydantic
    Validator；Handler 只接收规范化后的 ``prepared_input``，不会再次解析模型自由文本。
    如果这里仍接收手写字典，业务类型和 Tool Schema 会重新出现两份真相来源。

    写作类 Skill 将真实内容的生成交给当前 Step 唯一已绑定的 LLM Tool，Handler 仅把
    ``prepared_input`` 适配为 Engine 的结构化输出。长度统计是确定性例外：它绑定
    ``EmptySkillInput``，再从依赖输出调用 Python ``len()``，不让 LLM 估算数值。
    """

    return bind_skill(
        definition=SkillDefinition(
            name=name,
            version=TUTORIAL_VERSION,
            description=description,
            input_model=input_model,
            output_model=output_model,
        ),
        handler=handler,
    )


def build_tutorial_catalog() -> WorkflowCatalog:
    """在应用启动期把定义、Skill Handler 和 Dispatch Rule 装配为静态目录。

    ``WorkflowCatalog`` 会在 ``create_engine`` 时验证每个步骤引用的 Skill、Rule 和
    子工作流都存在；以后 Catalog 被封存，运行中的对话不能修改 DAG。
    """

    main_registration = TaskRegistration(
        definition=build_tutorial_definition(),
        skills=(
            _skill_binding(
                name="tutorial-collect-article-topic",
                description=(
                    "确定性检查任务输入中的文章主题。topic 缺失时由 Python Handler 返回"
                    "唯一的 /topic InputRequest；存在时原样输出 topic 与用户已经提交的"
                    "可选 writing_requirements。该 Skill 由直接节点执行，不接收模型参数。"
                ),
                handler=_collect_topic,
                input_model=EmptySkillInput,
                output_model=CollectedTopicOutput,
            ),
            _skill_binding(
                name="tutorial-research-audience",
                description=(
                    "分析文章主题的目标读者、读者最关心的问题、应使用的语言风格和必要"
                    "背景；若提供了 writing_requirements，分析必须与其中的受众、语气、"
                    "篇幅、结构和格式约束一致。在 skill_input.content 中给出具体研究结论。"
                ),
                handler=_store_llm_output,
                input_model=TextOutputInput,
                output_model=TextOutputInput,
            ),
            _skill_binding(
                name="tutorial-research-angle",
                description=(
                    "为文章主题提出有价值的写作角度、核心论点和需要避免的空泛表述；"
                    "存在 writing_requirements 时不得提出与其冲突的方向。在 "
                    "skill_input.content 中给出具体研究结论。"
                ),
                handler=_store_llm_output,
                input_model=TextOutputInput,
                output_model=TextOutputInput,
            ),
            _skill_binding(
                name="tutorial-measure-analysis-text-length",
                description=(
                    "这是一个不调用 LLM 的确定性统计步骤。Python Handler 使用 len()"
                    "分别统计 research-audience、research-angle 的 content，以及以两个"
                    "换行符连接后的合并文本；该 Skill 不接收模型参数。"
                ),
                handler=_measure_analysis_text_length,
                input_model=EmptySkillInput,
                output_model=AnalysisTextLengthOutput,
            ),
            _skill_binding(
                name="tutorial-confirm-writing-brief",
                description=(
                    "这是一个不调用 LLM 的确定性确认步骤。Python Handler 直接使用"
                    " input_data 中的 topic 和 writing_requirements、"
                    "research-audience 与 research-angle 的全部 content，以及 "
                    "analysis_text_lengths 对应字数，组装四字段写作简报并等待用户确认；"
                    "该 Skill 不接收模型参数。"
                ),
                handler=_build_writing_brief_confirmation,
                input_model=EmptySkillInput,
                output_model=WritingBriefOutput,
            ),
            _skill_binding(
                name="tutorial-create-outline",
                description=(
                    "综合主题、前序研究和已提供的 writing_requirements，生成一个有标题、"
                    "层级和段落要点的详细文章大纲；存在要求时必须在大纲中落实。在 "
                    "skill_input.outline 中返回完整大纲。"
                ),
                handler=_store_llm_output,
                input_model=OutlineInput,
                output_model=OutlineInput,
            ),
            _skill_binding(
                name="tutorial-write-draft",
                description=(
                    "根据主题、研究、大纲和已提供的 writing_requirements 撰写完整、连贯、"
                    "可阅读的 Markdown 文章初稿；没有要求时按当前上下文正常写作，不得"
                    "虚构要求。在 skill_input.article 中返回文章正文，不要返回摘要或"
                    "占位文本。"
                ),
                handler=_store_llm_output,
                input_model=ArticleOutputInput,
                output_model=ArticleOutputInput,
            ),
            _skill_binding(
                name="tutorial-review-clarity",
                description=(
                    "只审阅文章初稿的结构、论证与可理解性，不得重写、续写或返回文章"
                    "正文。必须在 skill_input 中分别填写 overall_assessment、"
                    "structure_assessment、reasoning_assessment、"
                    "comprehensibility_assessment、writing_requirements_assessment、"
                    "meets_writing_requirements、needs_revision 和 issues。issues 的每项"
                    "必须用允许的清晰度 category，并明确 location、problem、suggestion；"
                    "没有具体问题时提交空数组。没有 writing_requirements 时，"
                    "meets_writing_requirements 必须为 null，不得自行编造要求。"
                ),
                handler=_store_llm_output,
                input_model=ClarityReviewResult,
                output_model=ClarityReviewResult,
            ),
            _skill_binding(
                name="tutorial-review-style",
                description=(
                    "只审阅文章初稿的语言、节奏、语气与可读性，不得重写、续写或返回"
                    "文章正文。必须在 skill_input 中分别填写 overall_assessment、"
                    "language_assessment、rhythm_assessment、tone_assessment、"
                    "readability_assessment、writing_requirements_assessment、"
                    "meets_writing_requirements、needs_revision 和 issues。issues 的每项"
                    "必须用允许的风格 category，并明确 location、problem、suggestion；"
                    "没有具体问题时提交空数组。没有 writing_requirements 时，"
                    "meets_writing_requirements 必须为 null，不得自行编造要求。"
                ),
                handler=_store_llm_output,
                input_model=StyleReviewResult,
                output_model=StyleReviewResult,
            ),
            _skill_binding(
                name="tutorial-publish-article",
                description=(
                    "综合初稿与全部审阅意见，产出符合已提供 writing_requirements、可直接"
                    "发布的最终 Markdown 文章。在 skill_input.article 中返回完整成稿。"
                ),
                handler=_store_llm_output,
                input_model=ArticleOutputInput,
                output_model=ArticleOutputInput,
            ),
            _skill_binding(
                name="tutorial-confirm-article",
                description=(
                    "综合 draft-outline、draft-article、渠道处理结果、"
                    "tutorial-review-clarity、tutorial-review-style 和已提供的 "
                    "writing_requirements，整理待发布的完整文章。在 skill_input.article"
                    " 中返回完整成稿；Handler 随后会再次按两个专用 Result Model 校验"
                    "审阅输出，并在确认 prompt 中按固定字段顺序完整展示，不得总结、"
                    "压缩、改写、截断、省略或仅输出“文章已通过评审”等结论，再展示"
                    "文章和写作要求，并询问是否确认先归档、再发布。"
                ),
                handler=_store_llm_output_for_article_confirmation,
                input_model=ArticleOutputInput,
                output_model=ArticleConfirmationOutput,
            ),
            _skill_binding(
                name="tutorial-finish-article",
                description=(
                    "用户确认且归档子任务完成后，结合已确认文章与归档结果，返回符合"
                    " writing_requirements 的最终可交付完整 Markdown 文章。在 "
                    "skill_input.article 中返回完整成稿。"
                ),
                handler=_store_llm_output,
                input_model=ArticleOutputInput,
                output_model=ArticleOutputInput,
            ),
        ),
        dispatches=(
            bind_dispatch(name="tutorial-filter-channels", rule=_filter_channels),
        ),
        subworkflow_mappers=(
            bind_subworkflow_input_mapper(
                _EDITORIAL_REVIEW_HANDOFF_MAPPER,
                _map_editorial_review_handoff,
            ),
            bind_subworkflow_input_mapper(
                _ARCHIVE_ARTICLE_HANDOFF_MAPPER,
                _map_archive_article_handoff,
            ),
        ),
    )
    editorial_review_registration = TaskRegistration(
        definition=build_editorial_review_definition(),
        skills=(
            _skill_binding(
                name="tutorial-editorial-feedback",
                description=(
                    "根据父任务交接的文章和可选 writing_requirements，给出完整、具体且"
                    "可执行的编辑审阅意见；存在要求时必须检查文章是否满足，缺少时不得"
                    "虚构。在 skill_input.feedback 中返回审阅意见。"
                ),
                handler=_store_llm_output,
                input_model=EditorialFeedbackInput,
                output_model=EditorialFeedbackInput,
            ),
        ),
    )
    archive_registration = TaskRegistration(
        definition=build_archive_definition(),
        skills=(
            _skill_binding(
                name="tutorial-archive-article",
                description=(
                    "根据父任务交接的主题、文章和可选 writing_requirements，生成准确、"
                    "简洁的归档摘要；提供了要求时如实记录，缺少时不得虚构。在 "
                    "skill_input.content 中返回摘要。"
                ),
                handler=_store_llm_output,
                input_model=TextOutputInput,
                output_model=TextOutputInput,
            ),
        ),
    )
    return WorkflowCatalog(
        registrations=(
            main_registration,
            editorial_review_registration,
            archive_registration,
        )
    )


def create_tutorial_engine(model_factory: WorkflowModelFactory) -> WorkflowEngine:
    """返回一个全新的、纯内存教学引擎。

    生产代码通常在 ``integrations.deerflow`` 中传入 SQL Repository、DeerFlow 模型工厂，
    并将 task ID 与 owner/thread/subject 关联；这里仍要求调用者显式传入
    ``model_factory``，从而避免教程退化为不经 LLM 的旧执行路径。
    """

    return build_tutorial_catalog().create_engine(
        repository=InMemoryTaskRepository(), model_factory=model_factory
    )


def build_dispatch_policy_recipes() -> dict[str, DispatchDefinition]:
    """展示 Selector 与 Confirmation 可以怎样独立组合。

    这些对象只用于教学说明，不会在同一个 Dispatch 中同时生效。每个例子都显式填写
    ``selector`` 和 ``confirmation``，让初学者看出“系统怎样形成结论”和“是否交给用户
    最终选择”是两件不同的事。如果仍按旧来源枚举组织示例，`CONSENSUS`、歧义和
    `ALWAYS` 下的用户改选就会被错误地理解成四种互斥节点类型。
    """

    candidates = {
        "publish": skill(
            name="tutorial-publish-article",
            version=TUTORIAL_VERSION,
        ),
        "editor-review": subworkflow(
            workflow_namespace=TUTORIAL_WORKFLOW_NAMESPACE,
            task_name=EDITORIAL_REVIEW_TASK_NAME,
            definition_version=TUTORIAL_VERSION,
            handoff_mode=SubworkflowHandoffMode.MAPPER,
            mapper_name=_EDITORIAL_REVIEW_HANDOFF_MAPPER,
        ),
    }
    return {
        "rule_always": dispatch(
            candidates=candidates,
            selector=DispatchSelector.RULE,
            confirmation=DispatchConfirmation.ALWAYS,
            rule_name="tutorial-filter-channels",
        ),
        "rule_never": dispatch(
            candidates=candidates,
            selector=DispatchSelector.RULE,
            confirmation=DispatchConfirmation.NEVER,
            rule_name="tutorial-filter-channels",
        ),
        "llm_always": dispatch(
            candidates=candidates,
            selector=DispatchSelector.LLM,
            confirmation=DispatchConfirmation.ALWAYS,
        ),
        "llm_never": dispatch(
            candidates=candidates,
            selector=DispatchSelector.LLM,
            confirmation=DispatchConfirmation.NEVER,
        ),
        "rule_and_llm_when_ambiguous": dispatch(
            candidates=candidates,
            selector=DispatchSelector.RULE_AND_LLM,
            confirmation=DispatchConfirmation.WHEN_AMBIGUOUS,
            rule_name="tutorial-filter-channels",
            selector_prompt="在 Rule 允许的候选中给出独立建议。",
        ),
    }


# 下面两张表直接使用真实枚举值，避免初学者把说明文字误当成运行时常量。不要为了
# 演示而手动篡改任务快照的 status；应使用 Engine 的 start/advance/suspend/resume/cancel
# 等 API 让状态自然流转。
TASK_STATUS_GUIDE: dict[TaskStatus, str] = {
    TaskStatus.READY: (
        "任务可以继续推进：它可能刚由 start() 创建、刚由 resume() 恢复，或本轮执行达到波次上限。下一次 advance() 会继续调度当前已就绪的步骤。"
    ),
    TaskStatus.RUNNING: (
        "至少一个步骤已被 worker 认领，Handler 正在执行。通常是短暂中间状态；调用方应读取任务快照，而不是并发重复调用 advance()。"
    ),
    TaskStatus.WAITING_INPUT: (
        "某个 Skill 的 Agent 仍缺少事实，已生成 InputRequest。先读取 pending_interactions，再用实际等待任务的 task_id 和 interaction_id 精确提交答案。"
    ),
    TaskStatus.WAITING_CONFIRMATION: (
        "某个 Skill 已生成暂存结果，正在等待用户批准或拒绝。批准后该步骤完成并提交输出；拒绝后该步骤和任务失败。"
    ),
    TaskStatus.WAITING_SELECTION: (
        "Dispatch 已展示允许的候选分支，正在等待用户选择或改选。选定后会执行对应的 Skill，或创建对应的 child TaskInstance。"
    ),
    TaskStatus.WAITING_CHILD: (
        "父步骤已创建 child TaskInstance，正在等待它结束。child 成功后父步骤继续；child 失败或取消会使父步骤失败。child 的交互必须直接回答给 child。"
    ),
    TaskStatus.SUSPENDED: (
        "任务由 suspend() 显式暂停，暂时不会调度新步骤。必须先 resume() 才能继续；resume() 只恢复指定任务，不会自动恢复 child TaskInstance。"
    ),
    TaskStatus.BLOCKED: (
        "没有可推进步骤，也没有输入、确认、选择或 child 等明确等待原因。正常合法 DAG 不应常见；应检查定义、依赖关系、外部条件和步骤快照。"
    ),
    TaskStatus.COMPLETED: (
        "所有步骤都已成功结束（COMPLETED 或 SKIPPED），任务输出已稳定。这是终态；后续 advance() 只会返回快照，如需重新办理应 start() 新任务。"
    ),
    TaskStatus.CANCELLED: (
        "任务由 cancel() 终止，未结束的 child TaskInstance 和待答交互也会被取消。已经发生的外部副作用不会自动回滚，应检查 effect ledger。"
    ),
    TaskStatus.FAILED: (
        "Skill 异常、确认被拒绝、Dispatch 决策失败或必要 child TaskInstance 失败时进入终态。系统不会自动重试；应查看 error、步骤状态和 effect ledger 后再处理。"
    ),
}

STEP_STATUS_GUIDE: dict[StepStatus, str] = {
    StepStatus.PENDING: (
        "步骤尚未执行：正在等待它依赖的步骤全部成功结束（COMPLETED 或 SKIPPED）。条件满足后，下一次 advance() 会调度它。"
    ),
    StepStatus.RUNNING: (
        "步骤已被某个 worker 认领，Handler 正在执行。此时不应重复触发；正常完成后会进入完成或等待人工交互等后续状态。"
    ),
    StepStatus.WAITING_INPUT: (
        "Agent 或 Handler 还缺少信息，已提出一个或多个 InputRequest。用户需要逐项回答；全部回答后，步骤会回到 PENDING 并再次执行。"
    ),
    StepStatus.WAITING_CONFIRMATION: (
        "Handler 已得出暂存结果，但需要用户批准。批准后步骤完成；拒绝后步骤失败。"
    ),
    StepStatus.WAITING_SELECTION: (
        "Dispatch 已给出允许的候选分支，正在等待用户选择。选定后会继续执行对应的 Skill，或创建对应的 child TaskInstance。"
    ),
    StepStatus.WAITING_CHILD: (
        "SUBWORKFLOW 已创建 child TaskInstance，父步骤正在等待它结束。child 成功则父步骤完成；child 失败或被取消则父步骤失败。"
    ),
    StepStatus.COMPLETED: "步骤已成功结束，结果已可供依赖它的后续步骤使用。",
    StepStatus.FAILED: (
        "步骤无法继续，例如 Handler 异常、确认被拒绝、Dispatch 决策失败，或 child TaskInstance 失败/取消；通常会使整个任务失败。"
    ),
    StepStatus.SKIPPED: (
        "步骤被上层明确判定为无需执行，但仍按成功结束处理，因此后续依赖步骤可以继续。"
    ),
}


TEST_CONVERSATION_GUIDE = """
人工对话演练说明（不是自动化测试代码）
========================================

前提：宿主（例如 integrations.deerflow 的 Tool 或 HTTP 路由）创建本示例的引擎和
根任务。它应把每一轮对话内容转换为 input_patch、Dispatch 选择或 interaction response。

第 1 轮：用户说“帮我写一篇文章。”
  - 宿主启动 tutorial-write-article，但不提供 topic。
  - collect-topic 是 `StepAgentMode.DISABLED` 直接节点，不调用 LLM。确定性 Handler
    发现 topic 缺失后返回路径为 /topic 的 InputRequest；根任务和该步骤都进入
    WAITING_INPUT。提问可以邀请用户按需说明写作要求，但 writing_requirements 是
    可选字段，不会产生单独的必答 InputRequest。

第 2 轮：用户说“请写一篇关于可持续城市交通的科普文章，面向中学生，控制在
1500 字以内，语气轻松。”
  - 宿主把 topic 和 writing_requirements 合并为输入后推进任务。若用户只提供 topic，
    宿主也可以不提交 writing_requirements；该可选字段缺失不会阻塞 collect-topic。
  - collect-topic 再次由直接 Handler 执行，将 topic 原样写入输出；有
    writing_requirements 时一并原样写入，没有时写入 null，且不会自行推断要求。
  - 需要生成内容的写作 Skill 通过唯一已绑定 LLM Tool 生成受 schema 约束的内容，
    极薄 Handler 仅把这些已验证参数保存为步骤输出；research 的两个节点并行完成。
    已提供的 writing_requirements 会成为研究、大纲、初稿和后续审阅的约束。
  - measure-analysis-text-length 分别读取两个 research 输出，并用 Python ``len()``
    计算各自长度及以两个换行符连接后的合并文本长度；该节点同样使用
    `StepAgentMode.DISABLED`，完全不调用 LLM。
  - confirm-writing-brief 同样使用 `StepAgentMode.DISABLED`，不调用 LLM。它的
    ConfirmationRequest 以“写作简报”为容器，依次展示主题、写作要求、目标读者分析
    和写作角度分析四个字段；两项分析分别原样展示 research-audience.content 和
    research-angle.content 的全部文本，不做总结、压缩或改写，并在各自标题的括号中
    标注 analysis_text_lengths 对应的精确字数。任务随后进入
    WAITING_CONFIRMATION；此交互位于 parallel() 与 serial() 之间。

第 3 轮：用户说“确认这个写作方向。”
  - 宿主批准写作简报的 ConfirmationRequest；draft 中的两个 node 依次生成大纲和初稿。
  - choose-channel 使用 `RULE_AND_LLM`：Rule 用 `confirmation_prompt` 分别完整展示
    draft-outline 的文章标题与详细大纲，以及 draft-article 的完整 Markdown 初稿，
    LLM 只在 Rule 允许的候选中给出独立建议。因为 `confirmation=ALWAYS`，任务进入
    WAITING_SELECTION；此交互位于 serial() 与 fan_out() 之间。

第 4 轮：用户说“请选择交给编辑审阅。”
  - 宿主把 editor-review 作为 Dispatch 选择提交。最终选择来源是 USER。
  - Dispatch 启动 editorial-review 子任务；父任务会经历 WAITING_CHILD。确定性 Mapper
    通过受 schema 约束的 handoff 显式交接主题、文章和已经提供的可选
    writing_requirements，子 Agent 按这些要求生成编辑意见；没有写作要求时不得虚构。
  - 子任务完成后，review fan-out 的两个节点并行审阅。
  - confirm-article 综合草稿、渠道结果和两个 review 输出生成待发布文章，并在
    ConfirmationRequest 中先用明确的开始/结束标记展示 ClarityReviewResult 与
    StyleReviewResult 的全部字段和问题清单。展示文本由 Python 确定性渲染，不做总结、
    压缩、改写、截断或省略，也不能用“文章已通过评审”等结论替代；随后完整展示文章和
    writing_requirements，询问是否确认先归档、再发布。根任务进入
    WAITING_CONFIRMATION，此时尚未创建归档 child。

第 5 轮：用户说“确认先归档、再发布。”
  - 宿主批准 ConfirmationRequest；archive-article 随后才创建独立归档 child，父任务
    经历 WAITING_CHILD。
  - 归档完成后，finish-article 同时读取已确认文章和归档结果，生成最终交付文章，根
    任务进入 COMPLETED。

额外状态体验：
  - 在第 2 或第 3 轮后调用 suspend()，可观察 SUSPENDED；调用 resume() 后继续。
  - 重新开始一个独立任务并调用 cancel()，可观察 CANCELLED。
  - 使用返回不合法 Tool 参数的测试模型，可观察 FAILED；不要在生产中这样制造失败。
  - RUNNING 是 Agent/Handler 执行前的短暂持久化状态；BLOCKED 和 SKIPPED 是边界/上层场景，
    应通过状态表理解，不应通过手工篡改持久化快照制造。

Dispatch 策略的单独体验：
  - `rule_always`：Rule 形成建议后始终让用户选择。
  - `rule_never`：Rule 形成唯一结论后自动执行；Rule 无法形成唯一结论时失败。
  - `llm_always`：LLM 通过唯一 Dispatch Tool 选择，然后始终让用户确认或改选。
  - `llm_never`：LLM 通过唯一 Dispatch Tool 选择后自动执行。
  - `rule_and_llm_when_ambiguous`：Rule 先过滤，LLM 再选择；双方冲突时才询问用户。
  - 可用 `build_dispatch_policy_recipes()` 查看以上静态定义。
""".strip()


def print_learning_summary() -> None:
    """打印静态 DAG、全部状态说明和人工对话演练说明。

    函数只检查构建期定义并输出文本，不创建任务、不调用 Handler，也不写入数据库；
    因此可安全作为阅读和演示入口运行。
    """

    definition = build_tutorial_definition()
    print(f"{definition.name}@{definition.version} 的 DAG：")
    for step in definition.steps:
        print(f"- {step.id}: {step.kind.value}; depends_on={step.depends_on}")

    print("\nTaskStatus：")
    for status, explanation in TASK_STATUS_GUIDE.items():
        print(f"- {status.value}: {explanation}")

    print("\nStepStatus：")
    for status, explanation in STEP_STATUS_GUIDE.items():
        print(f"- {status.value}: {explanation}")

    print("\n" + TEST_CONVERSATION_GUIDE)


if __name__ == "__main__":
    print_learning_summary()
