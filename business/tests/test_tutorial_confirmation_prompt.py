import pytest
from pydantic import ValidationError

from business_platform.verticals.tutorial.workflow import (
    ClarityReviewResult,
    StyleReviewResult,
    _store_llm_output_for_article_confirmation,
)
from business_platform.workflows import SkillExecutionContext


def test_confirm_article_prompt_renders_both_typed_reviews_completely() -> None:
    clarity_review = ClarityReviewResult(
        overall_assessment="文章主线明确，但关键术语仍需解释。",
        structure_assessment="开头、主体和结尾层次清楚。",
        reasoning_assessment="第二节的结论缺少一个支撑例子。",
        comprehensibility_assessment="初学者可能不理解模型推理这个术语。",
        writing_requirements_assessment="文章面向初学者，但术语解释仍不充分。",
        meets_writing_requirements=False,
        needs_revision=True,
        issues=(
            {
                "category": "comprehensibility",
                "location": "第二节第一段",
                "problem": "模型推理没有定义。",
                "suggestion": "首次出现时增加一句通俗定义。",
            },
        ),
    )
    style_review = StyleReviewResult(
        overall_assessment="整体语气轻松，但有两个长句影响阅读节奏。",
        language_assessment="用词准确，没有明显病句。",
        rhythm_assessment="第三节首句过长。",
        tone_assessment="语气符合面向初学者的要求。",
        readability_assessment="拆分长句后会更易读。",
        writing_requirements_assessment="语气要求已经满足。",
        meets_writing_requirements=True,
        needs_revision=True,
        issues=(
            {
                "category": "rhythm",
                "location": "第三节第一句",
                "problem": "一句话承载三个并列观点。",
                "suggestion": "拆成两句话并保留原有含义。",
            },
        ),
    )
    article = "# 待发布文章\n\n这是完整正文。"
    context = SkillExecutionContext.model_construct(
        input_data={"writing_requirements": "面向初学者，语气轻松。"},
        dependency_outputs={
            "review-clarity": clarity_review.model_dump(mode="json"),
            "review-style": style_review.model_dump(mode="json"),
        },
        prepared_input={"article": article},
    )

    result = _store_llm_output_for_article_confirmation(context)

    assert result.post_accept_confirmation_request is not None
    prompt = result.post_accept_confirmation_request.prompt
    assert "===== tutorial-review-clarity 结构化审阅开始 =====" in prompt
    assert "===== tutorial-review-clarity 结构化审阅结束 =====" in prompt
    assert "===== tutorial-review-style 结构化审阅开始 =====" in prompt
    assert "===== tutorial-review-style 结构化审阅结束 =====" in prompt
    assert "总体评价：文章主线明确，但关键术语仍需解释。" in prompt
    assert "可理解性评价：初学者可能不理解模型推理这个术语。" in prompt
    assert "问题：模型推理没有定义。" in prompt
    assert "建议：首次出现时增加一句通俗定义。" in prompt
    assert "节奏评价：第三节首句过长。" in prompt
    assert "问题：一句话承载三个并列观点。" in prompt
    assert "建议：拆成两句话并保留原有含义。" in prompt
    assert (
        prompt.index("文章主线明确")
        < prompt.index("整体语气轻松")
        < prompt.index(article)
    )
    assert result.output["review_clarity"] == clarity_review.model_dump(mode="json")
    assert result.output["review_style"] == style_review.model_dump(mode="json")


@pytest.mark.parametrize("review_model", [ClarityReviewResult, StyleReviewResult])
def test_typed_review_result_rejects_legacy_generic_content(review_model: type) -> None:
    with pytest.raises(ValidationError):
        review_model.model_validate(
            {"content": "# 一篇重写后的文章\n\n旧合同会把这段正文误当成审阅结果。"}
        )
