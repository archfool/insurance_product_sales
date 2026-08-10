from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from business_platform.integrations.deerflow import tools
from business_platform.verticals.insurance.plan_recommendation import (
    PLAN_RECOMMENDATION_PROFILE_REVIEW_STEP_ID,
    PLAN_RECOMMENDATION_TASK_NAME,
)
from business_platform.workflows import InteractionKind


@pytest.mark.asyncio
async def test_active_plan_profile_reviews_returns_matching_focused_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    interaction = SimpleNamespace(
        id="interaction-1",
        kind=InteractionKind.REVIEW,
        step_id=PLAN_RECOMMENDATION_PROFILE_REVIEW_STEP_ID,
        task_id="task-1",
    )
    task = SimpleNamespace(
        task_name=PLAN_RECOMMENDATION_TASK_NAME,
        subject_id="customer-1",
        input_data={},
    )
    task_service = SimpleNamespace(
        get_focused_interactions=AsyncMock(return_value=(interaction,)),
        get_task=AsyncMock(return_value=task),
        list_tasks=AsyncMock(),
    )
    monkeypatch.setattr(
        tools,
        "get_insurance_service",
        lambda: SimpleNamespace(tasks=task_service),
    )

    result = await tools._active_plan_profile_reviews(
        owner_id="owner-1",
        thread_id="thread-1",
        customer_id="customer-1",
    )

    assert result == (interaction,)
    task_service.list_tasks.assert_not_awaited()
