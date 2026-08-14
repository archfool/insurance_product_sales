from types import SimpleNamespace

import pytest

from business_platform.verticals.tutorial.vertical_service import _task_output
from business_platform.workflows import TaskInstance, TaskStatus


class _NoPendingInteractionTasks:
    """只提供 `_task_output()` 所需的最小只读任务接口。"""

    async def get_pending_interactions(
        self,
        task_id: str,
        *,
        owner_id: str,
    ) -> tuple[()]:
        assert task_id == "tutorial-task-1"
        assert owner_id == "owner-1"
        return ()


@pytest.mark.asyncio
async def test_completed_task_projects_only_finish_article_output() -> None:
    """整张 DAG 输出不能被误当成 `ArticleOutputInput`。"""

    task = TaskInstance.model_construct(
        id="tutorial-task-1",
        status=TaskStatus.COMPLETED,
        output_data={
            "collect-topic": {"topic": "人工智能"},
            "review-clarity": {"overall_assessment": "结构清楚"},
            "finish-article": {"article": "# 人工智能\n\n这是最终文章。"},
        },
        steps={},
        error=None,
    )
    service = SimpleNamespace(tasks=_NoPendingInteractionTasks())

    output = await _task_output(service, owner_id="owner-1", task=task)

    assert output.status is TaskStatus.COMPLETED
    assert output.output_data is not None
    assert output.output_data.article == "# 人工智能\n\n这是最终文章。"
    assert output.model_dump(mode="json")["output_data"] == {
        "article": "# 人工智能\n\n这是最终文章。"
    }


@pytest.mark.asyncio
async def test_completed_task_without_finish_article_reports_available_steps() -> None:
    task = TaskInstance.model_construct(
        id="tutorial-task-1",
        status=TaskStatus.COMPLETED,
        output_data={"draft-article": {"article": "只有草稿"}},
        steps={},
        error=None,
    )
    service = SimpleNamespace(tasks=_NoPendingInteractionTasks())

    with pytest.raises(
        ValueError,
        match=(
            "completed tutorial task 'tutorial-task-1' is missing the formal result "
            "step 'finish-article'; available output step ids: draft-article"
        ),
    ):
        await _task_output(service, owner_id="owner-1", task=task)
