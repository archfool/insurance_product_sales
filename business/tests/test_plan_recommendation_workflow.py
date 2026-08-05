from business_platform.verticals.insurance.plan_recommendation.workflow import (
    build_plan_recommendation_task_definition,
)


def test_plan_recommendation_uses_host_default_model() -> None:
    definition = build_plan_recommendation_task_definition()

    assert definition.agent.model_name is None
