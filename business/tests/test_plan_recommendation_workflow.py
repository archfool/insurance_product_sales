from business_platform.verticals.insurance.plan_recommendation.workflow import (
    build_plan_recommendation_task_definition,
    build_plan_recommendation_task_registrations,
)
from business_platform.workflows.catalog import WorkflowCatalog
from business_platform.workflows.repository import InMemoryTaskRepository


def test_plan_recommendation_uses_host_default_model() -> None:
    definition = build_plan_recommendation_task_definition()

    assert definition.agent.model_name is None


def test_plan_recommendation_catalog_accepts_loaded_context_escalation() -> None:
    """M4 的规则 Evaluator 必须有可解析的 Human 升级入口。"""

    WorkflowCatalog(build_plan_recommendation_task_registrations()).create_engine(
        InMemoryTaskRepository(),
        model_factory=lambda _definition: None,
    )
