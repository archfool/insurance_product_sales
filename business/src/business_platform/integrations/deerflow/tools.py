"""具备服务端身份隔离的模型可见业务 Tool。

正式垂直服务 Tool 都不暴露 ``owner_id``、内部 action 或运行实例标识。所有者与会话
来自 DeerFlow ``Runtime``，Lead Agent 只选择服务并传递用户原话。具体 Capability、
Workflow Run 和 Interaction 由服务内部 ``ServiceAgent`` 与可信 Runtime 决定。

``insurance_coverage_review`` 是已经没有产品配置入口的历史保障检视 Tool。为方便阅读
旧实现暂时保留，但不再纳入常规 Tool 可靠性改造；新入口不得继续复制它的扁平参数协议。
"""

from __future__ import annotations

import json
from typing import Any

from deerflow.runtime.user_context import resolve_runtime_user_id
from deerflow.tools.types import Runtime
from langchain_core.messages import ToolMessage
from langchain_core.tools import tool

from business_platform.integrations.deerflow.runtime import get_insurance_service
from business_platform.integrations.deerflow.service_tools import (
    execute_vertical_service_tool,
    vertical_service_tool_validation_error,
)
from business_platform.integrations.deerflow.workflow_tools import (
    WorkflowTaskAction,
    execute_workflow_action,
)
from business_platform.verticals.insurance.customer_profile_service import (
    INSURANCE_CUSTOMER_PROFILE_SERVICE_ID,
)
from business_platform.verticals.insurance.plan_service import (
    INSURANCE_PLAN_SERVICE_ID,
)
from business_platform.verticals.tutorial.vertical_service import (
    TUTORIAL_GUIDANCE_SERVICE_ID,
)
from business_platform.workflows import TaskInstance


def _json(value: Any) -> str:
    """以稳定、可读的 JSON 格式序列化历史 Tool 返回值。

    本函数只服务于已停用入口 ``insurance_coverage_review``。正式垂直服务通过
    ``execute_vertical_service_tool`` 返回带可信 artifact 的普通 ``ToolMessage``。
    """

    def default(item: Any) -> Any:
        if hasattr(item, "model_dump"):
            return item.model_dump(mode="json")
        return str(item)

    return json.dumps(value, ensure_ascii=False, indent=2, default=default)


@tool(parse_docstring=True)
async def insurance_coverage_review(
    action: WorkflowTaskAction,
    runtime: Runtime,
    customer_id: str | None = None,
    task_id: str | None = None,
    interaction_id: str | None = None,
    response: dict[str, Any] | None = None,
    reason: str = "",
) -> str:
    """控制已无产品入口的历史保险保障检视任务。

    该函数仅为阅读和清理旧模块保留，当前配置不会把它挂载给 Lead Agent。后续常规 Tool
    可靠性工作不要继续优化或复制本函数；只有删除历史模块或修复安全问题时再单独处理。

    Args:
        action: 历史任务生命周期或交互操作。
        customer_id: 历史 start 操作使用的客户 ID。
        task_id: 历史任务 ID。
        interaction_id: 历史待答交互 ID。
        response: 历史交互回答字典。
        reason: 历史暂停或取消原因。
    """

    service = get_insurance_service()
    owner_id = resolve_runtime_user_id(runtime)
    thread_id = runtime.context.get("thread_id") if runtime.context else None

    if action == "start" and not customer_id:
        return _json({"error": "customer_id is required for start"})

    async def start_handler() -> TaskInstance:
        assert customer_id is not None
        return await service.start_coverage_review(
            owner_id=owner_id,
            customer_id=customer_id,
            thread_id=thread_id,
        )

    async def advance_handler(selected_task_id: str) -> TaskInstance:
        return await service.advance_task(selected_task_id, owner_id=owner_id)

    result = await execute_workflow_action(
        action=action,
        operations=service.tasks,
        owner_id=owner_id,
        scope_id=thread_id,
        task_id=task_id,
        interaction_id=interaction_id,
        response=response,
        reason=reason,
        start_handler=start_handler,
        advance_handler=advance_handler,
    )
    return _json(result)


@tool(parse_docstring=True)
async def insurance_customer_profile_service(
    user_request: str,
    runtime: Runtime,
) -> ToolMessage:
    """进入客户档案服务，由服务内部判断具体文档操作。

    本 Tool 统一承接客户档案创建、读取、整文档更新、逻辑删除，以及模型推断 Candidate
    的接受或拒绝。Lead Agent 只判断用户是否在办理客户档案，并把原话完整传入
    ``user_request``；不要自行选择操作，不要构造档案、版本、来源、Candidate ID、
    ServiceInvocation ID 或 Capability ID。

    服务内部 ``ServiceAgent`` 只填写用户事实。创建时会完整展示模型整理出的档案草稿，
    用户明确确认后才以“模型推断且已确认”的来源写入；更新时 Handler 读取当前正式版本、
    复用受控证据并形成待审核 Candidate；删除时 Handler 读取最新版本并在人工确认后执行。
    若同一客户正在保险方案档案 Review 中，领域写入策略会阻止独立写库并返回真实任务定位。

    Args:
        user_request: 用户关于客户档案办理的完整原话，不要改写成内部操作或结构化参数。
    """

    return await execute_vertical_service_tool(
        service_id=INSURANCE_CUSTOMER_PROFILE_SERVICE_ID,
        tool_name="insurance_customer_profile_service",
        user_request=user_request,
        runtime=runtime,
    )


insurance_customer_profile_service.handle_validation_error = (
    vertical_service_tool_validation_error
)


@tool(parse_docstring=True)
async def insurance_plan_service(
    user_request: str,
    runtime: Runtime,
) -> ToolMessage:
    """进入保险方案推荐服务，由服务内部决定启动或继续哪一个任务。

    本 Tool 适用于制定、查看、修改、继续、暂停或取消保险方案，以及回答该服务展示的
    档案审核、预算、保额分配和保费方案问题。Lead Agent 只传用户完整原话；不要选择
    Workflow action，不要构造 task_id、interaction_id、ServiceInvocation ID、Capability
    ID 或 Node ID。

    服务内部 ``ServiceAgent`` 会在多个并存方案实例之间定位目标。无法唯一判断时返回
    持久化的补充或选择交互；Workflow 的 Review、Confirmation、Input 或 Selection 也
    必须完整展示给用户，不能替用户确认或猜测。

    Args:
        user_request: 用户关于保险方案推荐的完整原话，不要改写成内部 action 或 ID。
    """

    return await execute_vertical_service_tool(
        service_id=INSURANCE_PLAN_SERVICE_ID,
        tool_name="insurance_plan_service",
        user_request=user_request,
        runtime=runtime,
    )


insurance_plan_service.handle_validation_error = vertical_service_tool_validation_error


@tool(parse_docstring=True)
async def tutorial_guidance_service(
    user_request: str,
    runtime: Runtime,
) -> ToolMessage:
    """进入编码为 10086 的教学指导服务，由服务内部操作真实 Workflow。

    只有用户明确要求启动、继续、查看、暂停或取消“编码为 10086 的教学指导任务”，或
    正在回答该服务上一轮展示的受控问题时，才调用本 Tool。普通文章写作、润色、大纲、
    教学咨询或没有说出完整编码的启动请求，不得调用本 Tool，也不得替用户补写 10086。

    Lead Agent 只把用户原话完整传入 ``user_request``，不要构造 action、task_code、
    task_id、interaction_id 或回答字典。服务内部 ``ServiceAgent`` 会从强类型命令中选择
    start/respond/status 等操作，``TargetPolicy`` 再从持久化状态定位真实任务和待答项。
    当结果包含 pending_interactions 时，必须完整展示请求原文；ConfirmationRequest 的
    Markdown、字数和评审标记不得总结、改写、截断或省略。

    同一用户可以重复启动、并行执行多个教学任务，也可以临时从一个任务切换到另一个。
    服务实例和 Workflow Run 会分别持久化，不使用 Lead Agent 猜测的 ID 串联上下文。

    Args:
        user_request: 用户关于编码 10086 教学指导任务的完整原话，不要改写或结构化。
    """

    return await execute_vertical_service_tool(
        service_id=TUTORIAL_GUIDANCE_SERVICE_ID,
        tool_name="tutorial_guidance_service",
        user_request=user_request,
        runtime=runtime,
    )


tutorial_guidance_service.handle_validation_error = vertical_service_tool_validation_error
