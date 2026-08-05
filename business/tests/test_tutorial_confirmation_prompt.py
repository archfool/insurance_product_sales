from business_platform.integrations.deerflow.tools import _tutorial_waiting_instruction
from business_platform.verticals.tutorial.workflow import (
    _store_llm_output_for_article_confirmation,
)
from business_platform.workflows import SkillExecutionContext, TaskStatus


def test_confirm_article_prompt_preserves_both_original_reviews_verbatim() -> None:
    clarity_review = (
        "清晰度原文第一段：保留完整论证。\n\n"
        "- 问题：术语没有解释。\n"
        "- 建议：增加面向初学者的定义。"
    )
    style_review = (
        "风格原文第一段：不要压缩这句话。\n\n1. 调整长句节奏。\n2. 保留轻松语气。"
    )
    article = "# 待发布文章\n\n这是完整正文。"
    context = SkillExecutionContext.model_construct(
        input_data={"writing_requirements": "面向初学者，语气轻松。"},
        dependency_outputs={
            "review-clarity": {"content": clarity_review},
            "review-style": {"content": style_review},
        },
        prepared_input={"article": article},
    )

    result = _store_llm_output_for_article_confirmation(context)

    assert result.confirmation_request is not None
    prompt = result.confirmation_request.prompt
    assert prompt.count(clarity_review) == 1
    assert prompt.count(style_review) == 1
    assert (
        prompt.index(clarity_review)
        < prompt.index(style_review)
        < prompt.index(article)
    )
    assert "===== tutorial-review-clarity 原始文本开始 =====" in prompt
    assert "===== tutorial-review-clarity 原始文本结束 =====" in prompt
    assert "===== tutorial-review-style 原始文本开始 =====" in prompt
    assert "===== tutorial-review-style 原始文本结束 =====" in prompt
    assert "不得用“文章已通过评审”" in prompt
    assert result.output["review_clarity"] == clarity_review
    assert result.output["review_style"] == style_review


def test_waiting_confirmation_instruction_forbids_summarizing_article_reviews() -> None:
    instruction = _tutorial_waiting_instruction(TaskStatus.WAITING_CONFIRMATION)

    assert "confirm-article" in instruction
    assert "tutorial-review-clarity" in instruction
    assert "tutorial-review-style" in instruction
    assert "标记之间的全部原始评审文本" in instruction
    assert "绝不能用“文章已通过评审”或其他结论替代" in instruction
