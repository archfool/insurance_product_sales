"""具备服务端所有者隔离的模型可见保险 Tool。

这些 Tool 刻意不暴露 ``owner_id`` 参数。所有权从 ``ToolRuntime`` 解析，
因此 LLM 无法通过伪造标识符读取或修改其他保险代理人的客户数据。
"""

from __future__ import annotations

import json
import logging
from typing import Any

from deerflow.runtime.user_context import resolve_runtime_user_id
from deerflow.tools.types import Runtime
from langchain_core.tools import tool

from business_platform.integrations.deerflow.runtime import (
    get_insurance_service,
    get_tutorial_service,
)
from business_platform.integrations.deerflow.workflow_tools import (
    WorkflowTaskAction,
    execute_workflow_action,
)
from business_platform.subject_memory import (
    MemoryModuleNotRegisteredError,
    MemoryUpdateSource,
)
from business_platform.verticals.insurance.models import CustomerProfile
from business_platform.verticals.insurance.plan_recommendation import (
    PLAN_RECOMMENDATION_PROFILE_REVIEW_STEP_ID,
    PLAN_RECOMMENDATION_TASK_NAME,
)
from business_platform.verticals.tutorial.constants import TUTORIAL_TASK_CODE
from business_platform.workflows import (
    InteractionKind,
    TaskInstance,
    TaskStatus,
    WorkflowInteraction,
    WorkflowStateError,
)

logger = logging.getLogger(__name__)


def _json(value: Any) -> str:
    """以稳定、可读的 JSON 格式序列化 Tool 返回值。

    Tool 协议以字符串返回结果，因此此函数统一处理 Pydantic 模型和普通 Python
    对象。模型使用 JSON 模式导出，保证日期、枚举等字段可被下游模型和审计日志
    可靠解析；无法直接序列化的值最终转换为字符串，以避免工具结果因展示字段而
    中断。
    """

    def default(item: Any) -> Any:
        """为 JSON 编码器处理领域模型与少量不可原生序列化的值。"""

        if hasattr(item, "model_dump"):
            return item.model_dump(mode="json")
        return str(item)

    return json.dumps(value, ensure_ascii=False, indent=2, default=default)


def _module_unavailable(exc: MemoryModuleNotRegisteredError) -> str:
    """把可选记忆模块缺失转换为 Agent 可以继续处理的稳定 Tool 结果。

    Agent Tool 不应把 ``MemoryModuleNotRegisteredError`` 作为未捕获 Python 异常泄露给
    LLM。返回结构化错误后，模型可以说明当前部署未启用该能力，同时不会把“模块未关联”
    误判为“客户记录不存在”。
    """

    return _json(
        {
            "error": "subject memory module is unavailable",
            "memory_type": exc.memory_type,
        }
    )


async def _active_plan_profile_reviews(
    *,
    owner_id: str,
    thread_id: str | None,
    customer_id: str,
) -> tuple[WorkflowInteraction, ...]:
    """查找当前会话中同一客户正在等待回答的方案档案 Review。

    `insurance_update_customer_profile` 与 `insurance_plan_recommendation` 都是
    `Lead Agent` 可见 Tool。前者更新正式客户档案，后者在阶段 1 维护尚未归档的任务内
    草稿；如果两者在同一 Review 期间同时写同一客户，`archive-profile` 必然拿旧
    `base_profile_version` 与新数据库版本比较并失败。本函数通过
    `WorkflowTaskService.get_focused_interactions()` 读取当前 thread 的真实持久化焦点；
    若任务尚未显式 focus，则使用 `WorkflowTaskService.list_tasks()` 按同一 thread 回退
    查找。两条路径都只识别同一客户、同一方案任务和 `review-profile-draft` 的待答
    Review。

    焦点优先意味着：只要焦点中存在匹配 Review，就不会再选择同 thread 的其它任务；
    没有匹配焦点时才列出全部候选，调用方可以在恰好一个候选时提供 revise 引导，在
    多个候选时要求 `Lead Agent` 先显式 focus。这样既不让 start 隐式覆盖现有焦点，也
    不会因“尚未 focus”漏掉正在展示给用户的真实任务。

    没有 `thread_id` 时无法安全判断当前自然语言属于哪一个任务，因此返回空元组，
    继续保留独立档案更新 Tool 的原有用途；不能在缺少会话范围时猜测并阻断其它正常
    更新。函数只读取状态，不替用户回答 Review，也不修改任务或客户档案。
    """

    if not thread_id:
        return ()
    service = get_insurance_service()

    async def matches(interaction: WorkflowInteraction) -> bool:
        """校验交互确实属于同一客户的方案档案 Review。"""

        if (
            interaction.kind is not InteractionKind.REVIEW
            or interaction.step_id != PLAN_RECOMMENDATION_PROFILE_REVIEW_STEP_ID
        ):
            return False
        task = await service.tasks.get_task(
            interaction.task_id,
            owner_id=owner_id,
        )
        if task is None or task.task_name != PLAN_RECOMMENDATION_TASK_NAME:
            return False
        task_customer_id = str(
            task.subject_id or task.input_data.get("customer_id") or ""
        ).strip()
        return task_customer_id == customer_id

    focused_interactions = await service.tasks.get_focused_interactions(
        owner_id=owner_id,
        scope_id=thread_id,
    )
    focused_matches: list[WorkflowInteraction] = []
    for interaction in focused_interactions:
        if await matches(interaction):
            focused_matches.append(interaction)
    if focused_matches:
        return tuple(focused_matches)

    candidates: dict[str, WorkflowInteraction] = {}
    tasks = await service.tasks.list_tasks(
        owner_id=owner_id,
        thread_id=thread_id,
    )
    for task in tasks:
        if task.task_name != PLAN_RECOMMENDATION_TASK_NAME:
            continue
        task_customer_id = str(
            task.subject_id or task.input_data.get("customer_id") or ""
        ).strip()
        if task_customer_id != customer_id:
            continue
        interactions = await service.tasks.get_pending_interactions(
            task.id,
            owner_id=owner_id,
        )
        for interaction in interactions:
            if await matches(interaction):
                candidates[interaction.id] = interaction
    return tuple(
        sorted(
            candidates.values(),
            key=lambda item: (
                item.created_at,
                item.task_id,
                item.id,
            ),
        )
    )


def _tutorial_pending_interaction_payload(
    interaction: WorkflowInteraction,
) -> dict[str, Any]:
    """把一项当前待答交互投影为 Lead Agent 所需的最小可操作对象。

    `WorkflowInteraction` 在持久化快照中还承担历史审计职责，但 Lead Agent 回答当前
    问题只需要定位键、交互类别和对应请求的展示字段。这里按 `InteractionKind` 明确
    选择字段，避免把完整 `TaskInstance.interactions`、步骤 output 或 Agent 消息重新
    注入模型上下文。若没有这层投影，模型会同时看到已经 `RESOLVED` 的历史 ID 和当前
    `pending_interactions`，更容易把用户回答重复投递给旧记录。
    """

    base: dict[str, Any] = {
        "task_id": interaction.task_id,
        "step_id": interaction.step_id,
        "interaction_id": interaction.id,
        "kind": interaction.kind.value,
    }
    if interaction.kind is InteractionKind.INPUT:
        request = interaction.input_request
        if request is None:
            raise ValueError(
                f"input interaction is missing InputRequest: {interaction.id}"
            )
        return {
            **base,
            "path": request.path,
            "prompt": request.prompt,
            "reason": request.reason,
            "sensitive": request.sensitive,
        }
    if interaction.kind is InteractionKind.CONFIRMATION:
        request = interaction.confirmation_request
        if request is None:
            raise ValueError(
                "confirmation interaction is missing ConfirmationRequest: "
                f"{interaction.id}"
            )
        return {
            **base,
            "prompt": request.prompt,
            "risk": request.risk,
        }
    if interaction.kind is InteractionKind.REVIEW:
        request = interaction.review_request
        if request is None:
            raise ValueError(
                f"review interaction is missing ReviewRequest: {interaction.id}"
            )
        return {
            **base,
            "prompt": request.prompt,
            "risk": request.risk,
            "candidate_revision": request.candidate_revision,
            "allowed_decisions": ["accept", "revise", "reject"],
        }

    request = interaction.selection_request
    if request is None:
        raise ValueError(
            f"selection interaction is missing RouterSelectionRequest: {interaction.id}"
        )
    return {
        **base,
        "prompt": request.prompt,
        # 用户回答 Router 只需提交候选 ID。Skill/Subworkflow 的内部目标引用属于
        # `RouterDefinition` 和持久化审计，不应为了展示再次暴露给 Lead Agent。
        "candidates": [
            {
                "candidate_id": candidate.id,
                "description": candidate.description,
            }
            for candidate in request.candidates
        ],
        "recommended_candidate_id": request.recommended_candidate_id,
        "reason": request.reason,
    }


def _tutorial_waiting_instruction(status: TaskStatus) -> str:
    """返回与当前等待类别匹配的唯一下一步说明，避免模型自行猜测 response 字段。"""

    if status is TaskStatus.WAITING_INPUT:
        return (
            "请向用户展示 interaction.prompt 并等待回答；下一轮必须使用该项实际 "
            "task_id 和 interaction_id，通过 respond 提交使用真实任务字段名的 "
            "input_patch。"
        )
    if status is TaskStatus.WAITING_CONFIRMATION:
        return (
            "最终回复必须从第一个字符到最后一个字符逐字展示 interaction.prompt，"
            "不得总结、压缩、改写标题、重新组织 Markdown、截断或省略任何字段。"
            "如果 step_id 是 confirm-writing-brief，必须原样输出“目标读者分析"
            "（N字）”和“写作角度分析（N字）”两个标题中的实际字数，不得删除括号及"
            "字数。如果 step_id 是 confirm-article，必须原样输出 "
            "tutorial-review-clarity 和 tutorial-review-style 两个开始/结束标记及"
            "标记之间的全部原始评审文本，绝不能用“文章已通过评审”或其他结论替代。"
            "随后完整展示 risk 并等待明确确认；下一轮必须使用该项实际 task_id 和 "
            "interaction_id，通过 respond 提交 approved。"
        )
    if status is TaskStatus.WAITING_REVIEW:
        return (
            "请向用户完整展示 interaction.prompt 和 risk 并等待决定；下一轮必须使用"
            "该项真实 task_id、interaction_id 和 candidate_revision，通过 respond 提交 "
            "review。接受时 decision=accept 且 instructions 为空；修改时 "
            "decision=revise 并提供非空 instructions；彻底拒绝时 decision=reject 且 "
            "instructions 为空。"
        )
    return (
        "请向用户完整展示 interaction.prompt、candidates、推荐项和理由并等待选择；"
        "下一轮必须使用该项实际 task_id 和 interaction_id，通过 respond 提交 "
        "selected_candidate_id。"
    )


def _tutorial_action_result(result: Any) -> str:
    """把教学 Tool 的等待状态与失败结果投影为精简、可操作的摘要。

    `TaskInstance` 包含完整步骤、Agent 消息和全部交互审计记录，直接返回会占用大量
    Tool 输出预算。`WAITING_INPUT`、`WAITING_CONFIRMATION` 和
    `WAITING_SELECTION` 现在统一只暴露 `pending_interactions` 中 Lead Agent 展示问题
    和下一轮精确提交所需的字段；已解决历史不会进入模型上下文。失败路径仍保留根错误
    和失败步骤，完成等非等待状态继续返回原有结果。

    这里不推进任务、不替用户回答，也不调用普通写作能力兜底。精简投影中的
    `interaction_id` 来自持久化的 `WorkflowInteraction`，不能根据问题文本或数组下标
    猜测；如果缺少这个字段，下一轮回答就可能被投递给错误的任务或步骤。
    """

    waiting_statuses = {
        TaskStatus.WAITING_INPUT,
        TaskStatus.WAITING_CONFIRMATION,
        TaskStatus.WAITING_REVIEW,
        TaskStatus.WAITING_SELECTION,
    }
    if isinstance(result, TaskInstance) and result.status in waiting_statuses:
        interactions = [
            _tutorial_pending_interaction_payload(interaction)
            for interaction in result.pending_interactions
        ]
        return _json(
            {
                "status": result.status.value,
                "task_id": result.id,
                "interactions": interactions,
                "instruction": _tutorial_waiting_instruction(result.status),
            }
        )

    if isinstance(result, TaskInstance) and result.status is TaskStatus.FAILED:
        failed_steps = [
            {
                "step_id": step_id,
                "error": state.error or "步骤失败，但没有记录更具体的错误。",
            }
            for step_id, state in result.steps.items()
            if state.status.value == "failed"
        ]
        return _json(
            {
                "status": "failed",
                "task_id": result.id,
                "error": result.error or "教学指导任务失败，但没有记录更具体的错误。",
                "failed_steps": failed_steps,
                "user_feedback_required": True,
                "instruction": (
                    "请向用户明确说明 error 和 failed_steps 中的真实失败原因。"
                    "不要绕过该 Workflow 自行生成文章，也不要把错误改写成笼统的"
                    "“系统故障”。"
                ),
            }
        )
    if isinstance(result, dict) and result.get("error"):
        return _json(
            {
                **result,
                "status": "error",
                "user_feedback_required": True,
                "instruction": "请向用户明确反馈 error 字段，不要声称任务已经成功。",
            }
        )
    return _json(result)


def _insurance_plan_pending_interaction_payload(
    interaction: WorkflowInteraction,
) -> dict[str, Any]:
    """把方案推荐的一项待答交互转换为最小、可精确提交的 Tool 结果。

    `WorkflowInteraction` 既保存当前展示请求，也承担历史审计和幂等回答定位职责；
    `Lead Agent` 不需要接收完整 `TaskInstance` 才能向用户展示问题。此函数刻意把
    `task_id`、`step_id`、`interaction_id` 和 `kind` 放在可能很长的 `prompt` 之前。
    这样即使未来某个方案正文再次触发 `ToolOutputBudgetMiddleware` 外置，模型上下文
    的头部预览仍能保留 Engine 接受回答所需的真实定位键。

    如果没有这一投影，档案、保额分配和保费试算的 Review 内容会与步骤输出、Agent
    历史及已解决交互重复序列化；真实 `interaction_id` 可能落在被省略的中段，最终
    诱使模型根据 `step_id` 或问题语义猜测一个无效标识。
    """

    locator: dict[str, Any] = {
        "task_id": interaction.task_id,
        "step_id": interaction.step_id,
        "interaction_id": interaction.id,
        "kind": interaction.kind.value,
    }
    if interaction.kind is InteractionKind.INPUT:
        request = interaction.input_request
        if request is None:
            # `WorkflowInteraction` 的 Pydantic 校验通常会阻止这种不一致快照。这里仍
            # 显式失败，避免向 `Lead Agent` 返回一个缺少 prompt、却看似可回答的对象。
            raise ValueError(
                f"input interaction is missing InputRequest: {interaction.id}"
            )
        return {
            **locator,
            "path": request.path,
            "prompt": request.prompt,
            "reason": request.reason,
            "sensitive": request.sensitive,
        }
    if interaction.kind is InteractionKind.CONFIRMATION:
        request = interaction.confirmation_request
        if request is None:
            raise ValueError(
                "confirmation interaction is missing ConfirmationRequest: "
                f"{interaction.id}"
            )
        return {
            **locator,
            "prompt": request.prompt,
            "risk": request.risk,
        }
    if interaction.kind is InteractionKind.REVIEW:
        request = interaction.review_request
        if request is None:
            raise ValueError(
                f"review interaction is missing ReviewRequest: {interaction.id}"
            )
        return {
            **locator,
            # `candidate_revision` 与 `interaction_id` 共同防止旧页面、旧消息或并行
            # Agent 把过期 Review 决定应用到已经重新生成的候选方案。
            "candidate_revision": request.candidate_revision,
            "allowed_decisions": ["accept", "revise", "reject"],
            "prompt": request.prompt,
            "risk": request.risk,
        }

    request = interaction.selection_request
    if request is None:
        raise ValueError(
            f"selection interaction is missing RouterSelectionRequest: {interaction.id}"
        )
    return {
        **locator,
        # Router 的内部 Skill/Subworkflow 目标不属于用户回答协议。只暴露稳定候选 ID
        # 和说明，可以让 `Lead Agent` 展示白名单，同时阻止它自行构造执行目标。
        "candidates": [
            {
                "candidate_id": candidate.id,
                "description": candidate.description,
            }
            for candidate in request.candidates
        ],
        "recommended_candidate_id": request.recommended_candidate_id,
        "reason": request.reason,
        "prompt": request.prompt,
    }


def _insurance_plan_waiting_instruction(status: TaskStatus) -> str:
    """给方案推荐等待状态生成唯一、与交互类别一致的下一轮操作说明。

    `insurance_plan_recommendation` 的 docstring 负责解释完整业务流程，本函数只约束
    当前一步如何展示和回答。两层配合可以让 `Lead Agent` 理解业务，同时不必从自然
    语言 prompt 反推 `WorkflowInteractionResponse` 的字段。
    """

    if status is TaskStatus.WAITING_INPUT:
        return (
            "请完整展示每项 interaction.prompt 并等待用户回答；下一轮必须使用该项"
            "真实 task_id 和 interaction_id，通过 respond 提交 input_patch。"
            "input_patch 的键必须是任务字段名，不能使用 interaction.path。"
        )
    if status is TaskStatus.WAITING_CONFIRMATION:
        return (
            "请完整展示每项 interaction.prompt 和 risk 并等待用户明确批准或拒绝；"
            "下一轮必须使用该项真实 task_id 和 interaction_id，通过 respond 提交 "
            "approved。"
        )
    if status is TaskStatus.WAITING_REVIEW:
        return (
            "请完整展示每项 interaction.prompt 和 risk 并等待用户接受或提出修改；"
            "下一轮必须原样使用该项真实 task_id、interaction_id 和 candidate_revision，"
            "通过 respond 提交 review。decision=accept 或 reject 时 instructions 必须"
            "为空；decision=revise 时必须提供具体修改意见。若 interaction.step_id 为 "
            "review-profile-draft，用户提出的档案修改只能提交 revise，禁止调用 "
            "insurance_update_customer_profile 直接写正式档案；修改意见只能包含用户"
            "明确指定的字段，不得自动联动其它保障目标。"
        )
    return (
        "请完整展示每项 interaction.prompt、candidates、推荐项和理由并等待选择；"
        "下一轮必须使用该项真实 task_id 和 interaction_id，通过 respond 提交 "
        "selected_candidate_id。"
    )


def _insurance_plan_interactions_instruction(
    interactions: tuple[WorkflowInteraction, ...],
) -> str:
    """说明 `interactions` 查询结果的使用方式，不创造新的交互状态。

    树级查询可能同时返回不同 child `TaskInstance` 的多项请求，因此不能使用查询时的
    根 `task_id` 覆盖每项自带的 `task_id`。该说明只引用持久化投影中的真实定位字段，
    也不选择应该先回答哪一项，避免 Tool 适配层越过 Workflow 的并发语义。
    """

    if not interactions:
        return (
            "当前任务树没有待答交互。请调用 status 读取任务状态；不要自行构造 "
            "interaction_id，也不要在没有待答项时调用 respond。"
        )
    return (
        "请按每项 kind 展示完整请求并等待用户回答。respond 必须逐项使用该项自身的"
        "真实 task_id 和 interaction_id，不能用根任务 ID 替代 child task_id，也不能"
        "根据 step_id、prompt 或数组下标构造标识。input 提交 input_patch；"
        "confirmation 提交 approved；review 原样携带 candidate_revision 并提交 "
        "review；selection 提交 selected_candidate_id。"
    )


def _insurance_plan_action_result(
    result: Any,
    *,
    action: WorkflowTaskAction,
) -> str:
    """把方案推荐 Workflow 结果压缩成 `Lead Agent` 当前轮真正需要的协议。

    等待状态只投影 `pending_interactions`，避免完整 `TaskInstance` 中重复的客户档案、
    步骤输出、消息历史和交互审计耗尽 Tool 输出预算。`interactions` 与
    `focused_interactions` 返回的是 `WorkflowInteraction` 元组，不会经过任务状态
    分支，因此这里也为两个读取 Action 显式生成同样的最小交互对象。若缺少后一分支，
    Agent 在出错后重新查询虽然能拿到真实记录，仍可能因为大 prompt 排在 ID 之前而
    无法可靠恢复。

    已完成等非等待状态仍返回完整结果，确保最终保险方案正文不被本次根因修复裁剪。
    `FAILED` 是例外：失败任务不会再产生可继续使用的业务输出，只保留真实错误与失败
    步骤可以减少误报成功的风险。
    """

    waiting_statuses = {
        TaskStatus.WAITING_INPUT,
        TaskStatus.WAITING_CONFIRMATION,
        TaskStatus.WAITING_REVIEW,
        TaskStatus.WAITING_SELECTION,
    }
    if isinstance(result, TaskInstance) and result.status in waiting_statuses:
        return _json(
            {
                "status": result.status.value,
                "task_id": result.id,
                "interactions": [
                    _insurance_plan_pending_interaction_payload(interaction)
                    for interaction in result.pending_interactions
                ],
                "instruction": _insurance_plan_waiting_instruction(result.status),
            }
        )

    if isinstance(result, TaskInstance) and result.status is TaskStatus.FAILED:
        failed_steps = [
            {
                "step_id": step_id,
                "error": state.error or "步骤失败，但没有记录更具体的错误。",
            }
            for step_id, state in result.steps.items()
            if state.status.value == "failed"
        ]
        return _json(
            {
                "status": "failed",
                "task_id": result.id,
                "error": result.error or "方案推荐任务失败，但没有记录更具体的错误。",
                "failed_steps": failed_steps,
                "user_feedback_required": True,
                "instruction": (
                    "请向用户明确说明 error 和 failed_steps 中的真实失败原因。失败任务"
                    "不能继续 respond 或 advance；是否修正输入后启动新任务必须由用户"
                    "决定，不要绕过 Workflow 自行生成保险方案。"
                ),
            }
        )

    if action in {"interactions", "focused_interactions"} and isinstance(result, tuple):
        # `WorkflowTaskOperations` 的两个交互读取接口都声明返回 tuple。仅在对应 Action
        # 下识别该类型，避免未来其它 Action 合法返回 tuple 时被误当成交互列表。
        interactions = tuple(
            interaction
            for interaction in result
            if isinstance(interaction, WorkflowInteraction)
        )
        if len(interactions) != len(result):
            raise TypeError("workflow interactions result contains an invalid item")
        return _json(
            {
                "interactions": [
                    _insurance_plan_pending_interaction_payload(interaction)
                    for interaction in interactions
                ],
                "instruction": _insurance_plan_interactions_instruction(interactions),
            }
        )

    # 参数校验类错误由 `execute_workflow_action()` 返回 dict；保持其结构化内容，不把
    # error 包装成成功状态。其余非等待任务沿用完整 JSON，避免改变最终结果协议。
    return _json(result)


def _insurance_plan_state_error_result(
    exc: WorkflowStateError,
    *,
    action: WorkflowTaskAction,
    task_id: str | None,
    interaction_id: str | None,
) -> str:
    """把预期的 Workflow 状态冲突转换为可恢复、但绝不放宽校验的 Tool 错误。

    `WorkflowStateError` 表示调用参数与持久化任务状态不一致，例如提交了不存在、已经
    解决或已经被新 revision 替换的 `interaction_id`。Engine 必须继续抛出该异常来
    保护 owner、任务、步骤和交互的精确绑定；这里只改变 `Lead Agent` 看到的错误协议，
    不把错误 ID 映射到 prompt 相似的交互，也不自动重放用户回答。

    如果没有该边界，LangChain 的通用 Tool 错误中间件只能返回调试型异常文本，模型
    可能再次使用原参数重试或笼统回复“系统故障”。结构化恢复指令会要求它重新读取
    当前持久化交互，从源头取得新的真实 ID。
    """

    if action == "respond":
        instruction = (
            "本次回答发生状态冲突，不能根据旧快照判断回答是否已经生效。请使用当前 "
            "task_id 调用 interactions，重新读取当前 pending interactions；如果该项"
            "仍待回答，再只使用返回项自身的真实 task_id、interaction_id 和 "
            "candidate_revision 提交用户原回答。禁止根据 step_id、prompt、错误中的"
            "旧值或数组下标猜测 interaction_id。"
        )
    else:
        instruction = (
            "本次操作发生状态冲突，不能根据旧快照判断任务是否已经变化。请先调用 "
            "status 读取当前任务状态，并在需要用户回答时调用 interactions 获取"
            "持久化的真实 task_id、interaction_id 和 candidate_revision；不要根据"
            "旧快照猜测下一步。"
        )
    return _json(
        {
            "status": "error",
            "error_type": "WorkflowStateError",
            "error": str(exc) or "workflow state is incompatible with the action",
            "attempted_action": action,
            "task_id": task_id,
            "interaction_id": interaction_id,
            "recoverable": True,
            "instruction": instruction,
        }
    )


@tool(parse_docstring=True)
async def insurance_create_customer_profile(
    profile: CustomerProfile, runtime: Runtime
) -> str:
    """为当前已认证保险代理人从零创建一份客户家庭档案。

    仅在客户不存在、且资料来自用户明确陈述时使用。客户 ID 与家庭名称为必填项；
    未知事实保持为空，不要把模型推断或保障检视结论写入档案。所有权从运行时
    上下文解析，不接受模型提供的代理人或用户 ID；成功结果包含初始乐观锁版本，
    后续更新必须使用该版本。

    Args:
        profile: 要创建的完整 CustomerProfile；至少提供 customer_id 和 household_name，其他字段仅填写已明确确认的事实。
    """

    owner_id = resolve_runtime_user_id(runtime)
    thread_id = runtime.context.get("thread_id") if runtime.context else None
    try:
        created, version = await get_insurance_service().customer_profiles.create(
            owner_id=owner_id,
            profile=profile,
            thread_id=thread_id,
        )
    except MemoryModuleNotRegisteredError as exc:
        return _module_unavailable(exc)
    return _json({"status": "created", "profile": created, "version": version})


@tool(parse_docstring=True)
async def insurance_get_customer_profile(customer_id: str, runtime: Runtime) -> str:
    """读取已认证保险代理人名下的客户档案及其当前版本。

    返回内容始终受运行时身份隔离；未找到档案时返回结构化错误而不是尝试访问
    其他代理人的同名客户。读取结果中的版本号可直接用于后续更新的
    ``expected_version`` 参数。

    Args:
        customer_id: 用户选择的客户或家庭标识符。
    """

    owner_id = resolve_runtime_user_id(runtime)
    try:
        result = await get_insurance_service().customer_profiles.get(
            owner_id=owner_id, customer_id=customer_id
        )
    except MemoryModuleNotRegisteredError as exc:
        return _module_unavailable(exc)
    if result is None:
        return _json(
            {"error": "customer profile not found", "customer_id": customer_id}
        )
    profile, version = result
    return _json({"profile": profile, "version": version})


@tool(parse_docstring=True)
async def insurance_update_customer_profile(
    customer_id: str,
    expected_version: int,
    patch: dict[str, Any],
    inferred: bool,
    reason: str,
    runtime: Runtime,
    task_id: str | None = None,
) -> str:
    """更新明确事实，或暂存模型推断的客户事实。

    使用类似 ``/financial/annual_income`` 的 JSON Pointer 路径。如果值是模型
    推断而非用户明确陈述，必须设置 ``inferred``；推断变更会等待人工接受。执行
    更新前必须先读取档案并传入当时的版本号；版本冲突应重新读取档案后再决定如何
    处理，不能盲目重试并覆盖新事实。

    如果当前 DeerFlow thread 已聚焦一个正在等待 ``review-profile-draft`` 的方案推荐
    任务，或同 thread 中存在尚未 focus 的同客户档案 Review，不得使用本 Tool 更新
    档案。用户的修改必须通过
    ``insurance_plan_recommendation(action="respond")`` 提交
    ``ReviewDecision.REVISE``，保持变更只存在于任务草稿，直至用户接受后由
    ``archive-profile`` 一次归档。即使模型误调用本 Tool，服务端也会拒绝写库并返回
    当前 Review 的真实定位字段；多个候选时必须先显式 focus，不得猜测或绕过结果重试
    本 Tool。

    如果这次修改是在回答保障检视的缺失资料问题，应同时传入该保障检视的真实
    ``task_id``。明确事实写入成功后，服务会显式刷新根任务的 ``memory_context``、取消
    旧资料请求并继续推进；不传 ``task_id`` 时只更新正式档案，不会猜测或批量刷新任务。
    模型推断仍只创建候选，确认前不会刷新任务。

    Args:
        customer_id: 已绑定的客户或家庭 ID。
        expected_version: Agent 先前读取的客户档案版本。
        patch: JSON Pointer 路径到替换值的映射。
        inferred: 该值是否由模型推断，而不是来自明确事实。
        reason: 描述来源话语或推断依据的简短来源说明。
        task_id: 可选的保障检视任务 ID；仅在本次更新需要刷新并继续该任务时传入。
    """

    owner_id = resolve_runtime_user_id(runtime)
    thread_id = runtime.context.get("thread_id") if runtime.context else None
    active_reviews = await _active_plan_profile_reviews(
        owner_id=owner_id,
        thread_id=thread_id,
        customer_id=customer_id,
    )
    if len(active_reviews) > 1:
        candidates: list[dict[str, Any]] = []
        for active_review in active_reviews:
            review_request = active_review.review_request
            if review_request is None:
                # `WorkflowInteraction` 的 Validator 已保证 REVIEW 必须携带
                # `review_request`。多候选路径同样 fail-closed，不能因为一条损坏记录
                # 就忽略所有活动 Review 并继续写正式档案。
                raise ValueError(
                    "active profile review interaction is missing review_request"
                )
            candidates.append(
                {
                    "task_id": active_review.task_id,
                    "interaction_id": active_review.id,
                    "candidate_revision": review_request.candidate_revision,
                }
            )
        return _json(
            {
                "status": "blocked_by_ambiguous_profile_reviews",
                "customer_id": customer_id,
                "candidates": candidates,
                "required_tool": "insurance_plan_recommendation",
                "required_action": "focus",
                "instruction": (
                    "当前 thread 中有多个同一客户的方案档案 Review，本次没有写入正式"
                    "档案。请让用户明确选择任务，再使用 insurance_plan_recommendation "
                    "的 focus Action 设置焦点；不得猜测候选或重试 "
                    "insurance_update_customer_profile。"
                ),
            }
        )
    if active_reviews:
        active_review = active_reviews[0]
        review_request = active_review.review_request
        if review_request is None:
            # `WorkflowInteraction` 的 Validator 已保证 REVIEW 必须携带
            # `review_request`。这里仍 fail-closed，避免损坏的持久化记录让独立 Tool
            # 绕过正在进行的档案 Review 并写入正式档案。
            raise ValueError(
                "active profile review interaction is missing review_request"
            )
        return _json(
            {
                "status": "blocked_by_active_profile_review",
                "customer_id": customer_id,
                # `attempted_patch` 只用于说明被阻断的调用内容，不能直接当作用户明确
                # 修改重放。它由误选 Tool 的模型构造，可能已混入收入联动保障目标等
                # 推断字段；若把它自动包装成 revise，就会绕过“只改用户点名字段”的
                # 新边界。
                "attempted_patch": patch,
                "task_id": active_review.task_id,
                "interaction_id": active_review.id,
                "candidate_revision": review_request.candidate_revision,
                "required_tool": "insurance_plan_recommendation",
                "required_action": "respond",
                "required_response": {
                    "review": {
                        "decision": "revise",
                        "candidate_revision": review_request.candidate_revision,
                        "instructions": (
                            "请根据当前用户原话重新填写具体修改意见，只包含用户明确"
                            "点名的档案字段和值，不复制 attempted_patch 中的模型推断，"
                            "也不进行任何派生调整。"
                        ),
                    }
                },
                "instruction": (
                    "当前客户正在方案推荐的档案 Review 中，本次没有写入正式档案。"
                    "请使用上述真实定位字段调用 insurance_plan_recommendation；"
                    "禁止重试 insurance_update_customer_profile。"
                ),
            }
        )
    source = (
        MemoryUpdateSource.MODEL_INFERENCE
        if inferred
        else MemoryUpdateSource.USER_EXPLICIT
    )
    try:
        service = get_insurance_service()
        if task_id is not None:
            task, result = await service.update_profile_and_advance(
                owner_id=owner_id,
                task_id=task_id,
                customer_id=customer_id,
                expected_version=expected_version,
                patch=patch,
                inferred=inferred,
                reason=reason,
                thread_id=thread_id,
            )
            if task is None:
                return _json({"status": "pending_confirmation", "candidate": result})
            return _json(
                {
                    "status": "updated_and_advanced",
                    "profile": result["profile"],
                    "version": result["version"],
                    "task": task,
                }
            )
        (
            profile,
            version,
            candidate,
        ) = await service.customer_profiles.update(
            owner_id=owner_id,
            customer_id=customer_id,
            expected_version=expected_version,
            patch=patch,
            source=source,
            reason=reason,
            thread_id=thread_id,
            task_id=None,
        )
    except MemoryModuleNotRegisteredError as exc:
        return _module_unavailable(exc)
    if candidate is not None:
        return _json({"status": "pending_confirmation", "candidate": candidate})
    return _json({"status": "updated", "profile": profile, "version": version})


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
    """控制可恢复的保险保障检视任务。

    任务不会接管对话。使用 interactions 查看当前任务树的待答项；每项包含实际
    等待 task_id 和稳定 interaction_id。收到用户回答后，使用 respond 提交一个
    input_patch、approved 或 selected_candidate_id。focus/focused_interactions 用于在
    当前 DeerFlow thread 中切换和读取任务焦点。除 ``start`` 外，所有操作都会按
    运行时身份校验任务所有权；不得根据猜测的任务 ID 操作其他会话或其他代理人的
    任务。

    Args:
        action: 要执行的生命周期、交互或焦点操作，只能取下列值：
            - ``start``：为 ``customer_id`` 创建新的保障检视任务，并立即推进当前
              已具备执行条件的步骤。仅此操作需要 ``customer_id``，不需要
              ``task_id``。
            - ``status``：只读取 ``task_id`` 对应任务的当前快照、状态和待补资料，
              不改变任务状态，也不会执行后续工作流步骤。
            - ``interactions``：只读取 ``task_id`` 当前等待用户回答的交互项。必须
              从返回结果中取得 ``interaction_id``，再用于 ``respond``；不要根据
              问题文本或列表下标猜测交互项。
            - ``respond``：向 ``task_id`` 内的 ``interaction_id`` 提交用户回答。
              必须同时提供 ``interaction_id`` 和 ``response``；``response`` 只能
              包含 ``input_patch``、``approved``、``selected_candidate_id`` 三者之一。
            - ``focus``：将当前 DeerFlow 对话线程的任务焦点切换到 ``task_id``。
              此操作只更新导航焦点，不推进任务；需要运行时存在当前线程。
            - ``focused_interactions``：读取当前 DeerFlow 对话线程焦点任务的待答
              交互项。不需要 ``task_id``，但需要运行时存在当前线程。
            - ``advance``：使用任务已经冻结的记忆上下文继续推进 ``task_id``。普通推进
              不会悄悄读取外部最新档案；正式档案提交成功时由领域更新入口显式刷新。
              任务可能完成，也可能再次停在等待用户输入或确认的位置。
            - ``suspend``：暂停 ``task_id`` 并保留当前进度和待答项。可通过
              ``reason`` 记录面向用户展示的暂停原因。
            - ``resume``：恢复已暂停的 ``task_id``，只解除暂停状态，不自动推进；
              如需继续执行，应在恢复后再调用 ``advance``。
            - ``cancel``：取消 ``task_id``，将其置为终态并保留可选的 ``reason``
              供展示或审计。
        customer_id: 仅启动新保障检视时必需。
        task_id: 除 start 和 focused_interactions 外的大多数操作必需。
        interaction_id: 仅 respond 操作必需，必须来自 interactions 的返回值。
        response: 仅 respond 操作必需，且只含 input_patch、approved、selected_candidate_id 之一。
        reason: 暂停或取消时可选的用户可见原因。
    """

    service = get_insurance_service()
    owner_id = resolve_runtime_user_id(runtime)
    thread_id = runtime.context.get("thread_id") if runtime.context else None

    if action == "start" and not customer_id:
        return _json({"error": "customer_id is required for start"})

    async def start_handler() -> TaskInstance:
        """保留保障检视的客户主体、记忆快照和初始参数构造规则。"""

        assert customer_id is not None
        return await service.start_coverage_review(
            owner_id=owner_id,
            customer_id=customer_id,
            thread_id=thread_id,
        )

    async def advance_handler(selected_task_id: str) -> TaskInstance:
        """使用任务已冻结的主体记忆推进；普通 advance 不刷新外部资料。"""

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


# `insurance_plan_recommendation` 是 `Lead Agent` 与保险方案推荐业务 Workflow 之间的
# 模型可见适配边界。`@tool(parse_docstring=True)` 会把下面的 docstring 和参数 Schema
# 一并交给 LangChain，再由模型据此判断是否调用该 Tool；因此 docstring 不只是开发文档，
# 还直接决定自然语言请求能否进入受控任务。若缺少这个边界，`Lead Agent` 只能根据通用
# 模型知识生成一次性文本，无法取得真实 `task_id`、持久化待答交互或执行 Review。
#
# Tool 本身不复制 Workflow 业务规则：`InsuranceService` 负责选择并启动保险领域任务，
# `execute_workflow_action()` 负责通用生命周期及交互分发，`ToolRuntime` 提供受宿主控制的
# owner 和 thread 上下文。三者分工可以阻止模型伪造 owner，也避免 Tool、HTTP Route 和
# Workflow Engine 对同一 action 产生不同语义。
@tool(parse_docstring=True)
async def insurance_plan_recommendation(
    action: WorkflowTaskAction,
    runtime: Runtime,
    customer_id: str | None = None,
    coverage_needs: dict[str, Any] | None = None,
    premium_budget: dict[str, Any] | None = None,
    task_id: str | None = None,
    interaction_id: str | None = None,
    response: dict[str, Any] | None = None,
    reason: str = "",
) -> str:
    """启动、查询并推进需要用户参与确认的保险方案推荐任务。

    “保险方案推荐”根据客户的家庭结构与责任、收入负债、健康状况、已有保障、八维
    保障需求和可持续保费预算，为客户制定与其风险和经济能力相匹配的保险配置方案。
    不同客户承担的家庭责任、面临的风险以及缴费能力不同，不能套用同一套产品组合；
    进入本任务可以系统地补足保障缺口，并降低保障不足、重复投保和保费负担过重的
    风险。用户明确要求“保险方案推荐”“制定保险配置方案”或表达同等意图时，应使用
    本 Tool 启动受控 Workflow，不要绕过 Workflow 直接生成一份普通文本方案。

    任务按固定业务顺序执行：首先定位并完整确认真实客户档案，结合家庭情况、收入
    负债、健康、已有保单和八维保障需求分析保障缺口；然后收集客户能够长期承担的
    年度保费区间；再确定总保额并把保额分配到家庭成员、保障维度、险种和保障责任；
    随后组合具体险种和中国平安产品，完成多方案保费试算；最后核验并说明投保条件、
    健康告知、核保风险、理赔条件和理赔规则，形成一套客户看得懂、买得起且保障目标
    明确的完整方案。当前产品、保费和条款内容由 Workflow Model 使用既有知识生成，
    不联网，也不查询产品库、费率库或条款库。

    这是可恢复的多轮业务任务，不是一次 Tool Call 内自动完成的文本生成。客户编码
    为空、错误或无权访问时，任务会停在 INPUT 交互并继续询问，绝不自动创建客户；
    档案缺少八维保障需求时，也会暂停并要求一次性补齐。完整档案必须经过 Review；
    档案被接受并归档后，任务继续收集年度预算。保额分配和具体产品保费试算也分别
    必须经过 Review。任何等待状态都必须向用户展示当前 ``pending_interactions`` 中
    的 prompt 和必要的 risk，等待用户明确回答；不得替用户接受、修改或猜测答案。

    调用 ``start`` 后必须保存返回的真实 ``task_id``。需要重新读取待答项时使用
    ``interactions``，并从结果中取得实际等待任务的 ``task_id``、稳定
    ``interaction_id`` 和当前 ``candidate_revision``；不能根据问题文本、步骤名或数组
    下标自行构造这些标识。收到用户回答后才调用 ``respond``：INPUT 使用
    ``response.input_patch``；普通确认使用 ``response.approved``；方案 Review 使用
    ``response.review``；候选选择使用 ``response.selected_candidate_id``。

    Review 的 ``candidate_revision`` 必须原样使用当前 ReviewRequest 的值，不能提交
    旧版本。``decision=accept`` 或 ``decision=reject`` 时 ``instructions`` 必须为空；
    ``decision=revise`` 时必须填写具体修改意见。Node Convergence 的 revise 只创建当前
    Node 的下一轮；多 Node 质量迭代由独立 Subworkflow 的 Workflow Convergence 创建
    新 Run，不再清空某段 DAG。各策略的 ``max_iterations`` 包含第一版 Candidate。

    当当前交互的 ``step_id`` 是 ``review-profile-draft`` 时，用户提出的档案修改属于
    本任务草稿，必须使用本 Tool 的 ``respond`` + ``review.decision=revise`` 提交；
    不得调用 ``insurance_update_customer_profile`` 提前修改正式档案。修改意见只能
    包含用户明确要求的字段，例如用户只修改年收入时不得自动调整身故、伤残或其它保障
    目标；这些派生调整应由后续保额分配阶段形成方案建议。

    Review 修改示例：
    ``{"review": {"decision": "revise", "candidate_revision": 1,
    "instructions": "降低家庭经济支柱的年缴保费"}}``。

    Args:
        action: 要执行的工作流操作。start 创建新任务；status 查询任务；interactions
            读取指定任务树的待答交互；respond 提交用户回答；focus 切换当前会话的
            任务焦点；focused_interactions 读取焦点任务的待答交互；advance 推进可
            继续执行的任务；suspend、resume 和 cancel 控制任务生命周期。
        customer_id: start 时可选的已有客户编码。已从当前对话明确获知客户编码时应
            传入；为空、错误或无权访问时，工作流会暂停并向用户继续询问。
        coverage_needs: start 时可选的家庭八维保障需求。仅在真实档案的
            coverage_needs 为空时作为阶段 1 待确认草稿补充；疾病、医疗、伤残、
            护理、身故、财富管理、养老储蓄和传承储备每维金额单位均为人民币元。
        premium_budget: start 时可选的年度保费区间，字段为 currency、
            minimum_amount、maximum_amount 和 includes_existing_policy_premiums；
            未提供时会在档案 Review 接受后通过 INPUT 交互收集。
        task_id: 除 start 和 focused_interactions 外，其余任务操作所需的真实任务
            标识；必须来自先前 Tool 返回值，不得自行构造。
        interaction_id: 仅 respond 时必需；必须来自 interactions 或
            focused_interactions 返回的当前待答交互。
        response: 仅 respond 时必需；必须与当前交互类型一致，且只能提供
            input_patch、approved、review 或 selected_candidate_id 之一。
        reason: suspend 或 cancel 时可选的用户可见原因；其它 action 不使用。
    """

    # `owner_id` 不属于模型可见参数，而是由宿主通过 `ToolRuntime` 解析。若允许模型
    # 直接传入 owner，客户编码就可能被用来跨用户读取或修改保险档案。
    service = get_insurance_service()
    owner_id = resolve_runtime_user_id(runtime)
    thread_id = runtime.context.get("thread_id") if runtime.context else None

    async def start_handler() -> TaskInstance:
        """把可选启动输入交给方案推荐 Task Schema 和真实档案读取节点。

        `start_handler` 只负责领域专属的启动参数；任务定义、档案读取、缺失输入请求和
        Review 屏障仍由 `InsuranceService` 与 Workflow Engine 执行。这样公共
        `execute_workflow_action()` 无需理解 customer_id 或 coverage_needs。
        """

        return await service.start_plan_recommendation(
            owner_id=owner_id,
            customer_id=customer_id,
            coverage_needs=coverage_needs,
            premium_budget=premium_budget,
            thread_id=thread_id,
        )

    async def advance_handler(selected_task_id: str) -> TaskInstance:
        """推进已存在的方案任务，但不绕过任何等待用户回答的交互屏障。

        Workflow Engine 根据持久化状态决定哪些步骤可运行；本回调不能替用户回答
        INPUT 或 Review，也不能直接调用具体步骤 Handler，否则 interaction_id、
        revision 和乐观锁保护都会失效。
        """

        return await service.tasks.advance_task(
            selected_task_id,
            owner_id=owner_id,
        )

    # 生命周期 action 与交互 action 统一交给公共 dispatcher 校验。保险 Tool 只提供
    # start/advance 两个领域回调，确保它和其它业务 Tool 共享同一套 task_id、
    # interaction_id、幂等回答及 owner 隔离语义。
    try:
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
    except MemoryModuleNotRegisteredError as exc:
        return _module_unavailable(exc)
    except WorkflowStateError as exc:
        # 状态冲突需要保留完整服务端日志，便于审计错误 ID 和并发时序；模型侧则接收
        # 上面的稳定恢复协议。只捕获 `WorkflowStateError`，数据库、网络和编程错误仍
        # 交给现有 `ToolErrorHandlingMiddleware`，避免把基础设施故障伪装成可恢复交互。
        logger.warning(
            "insurance plan recommendation workflow state conflict: "
            "action=%s task_id=%s interaction_id=%s",
            action,
            task_id,
            interaction_id,
            exc_info=True,
        )
        return _insurance_plan_state_error_result(
            exc,
            action=action,
            task_id=task_id,
            interaction_id=interaction_id,
        )
    return _insurance_plan_action_result(result, action=action)


@tool(parse_docstring=True)
async def tutorial_guidance_task(
    action: WorkflowTaskAction,
    runtime: Runtime,
    task_code: str | None = None,
    topic: str | None = None,
    writing_requirements: str | None = None,
    task_id: str | None = None,
    interaction_id: str | None = None,
    response: dict[str, Any] | None = None,
    reason: str = "",
) -> str:
    """控制编码为 10086 的可恢复教学指导任务。

    这是一个刻意设置为低触发概率的内部教学入口。只有当用户明确要求“启动编码为
    10086 的教学指导任务”，或使用语义完全等价且明确包含完整编码 10086 的表达时，
    才能使用 start。普通的文章写作、润色、拟大纲、教学咨询或未说出完整编码的请求，
    都不得调用本 Tool，也不得由模型猜测、补全或暗示 task_code。

    任务不会接管对话。启动后应从返回值读取真实 task_id；使用 interactions 查看当前
    任务树的待答项，并从结果读取实际等待 task_id 和 interaction_id。收到用户回答后，
    使用 respond 提交 input_patch、approved 或 selected_candidate_id。除 start 外，
    所有操作都会按 DeerFlow Runtime 中的已认证 owner 校验任务所有权，不能操作其它
    用户或其它垂直领域的任务。

    回答 INPUT 交互时，response 的 input_patch 必须使用 `ArticleTaskInput` 的真实字段
    名。主题字段写作 topic，写作要求字段写作 writing_requirements；两者都不能带前导
    斜杠。`InputRequest.path` 中的 `/topic` 和 `/writing_requirements` 只是缺失事实的
    定位符，不能原样复制为 input_patch 的键。

    如果返回结果的 status 是 waiting_input、waiting_confirmation 或
    waiting_selection，应直接向用户展示 interactions 中当前类别的完整请求内容，并
    保留其中实际等待任务的 task_id 和 interaction_id；用户回答后使用这两个标识执行
    respond。三类等待结果都只包含当前 pending interactions，不包含完整
    `TaskInstance` 或已解决的历史交互，也不能从数组下标自行构造 interaction_id。
    对 waiting_confirmation 必须逐字展示 interaction.prompt，不得重新组织 Markdown；
    confirm-writing-brief prompt 中“目标读者分析（N字）”和“写作角度分析（N字）”
    的实际统计值必须原样输出，不能删除括号、字数或用其它标题替代；
    confirm-article prompt 中 tutorial-review-clarity 和 tutorial-review-style 两个
    开始/结束标记以及标记之间的全部原始评审文本也必须原样输出，不得总结、压缩、
    改写、截断、省略，或用“文章已通过评审”等结论替代。

    如果返回结果的 status 是 failed 或 error，必须向用户说明 error 和 failed_steps
    中的具体原因。不得把真实错误概括成没有细节的“系统故障”，也不得绕过本 Workflow
    直接生成文章或声称任务已经完成。失败任务是终态；是否重新启动新任务必须交由用户
    决定。

    Args:
        action: 要执行的生命周期、交互或焦点操作，只能取下列值：
            - ``start``：仅在用户明确说出编码 10086 时创建新的教学指导任务。必须传
              ``task_code="10086"``，可以同时传入可选的 topic 和
              writing_requirements；没有 topic 时任务会等待用户补充。
            - ``status``：只读取 ``task_id`` 对应教学任务的快照，不推进任务。
            - ``interactions``：读取 ``task_id`` 当前任务树中的待答交互；后续必须使用
              返回的真实 ``interaction_id`` 和实际等待的 ``task_id``。
            - ``respond``：向指定 ``interaction_id`` 提交用户回答；``response`` 只能
              包含 input_patch、approved、selected_candidate_id 三者之一。
              `InputRequest.path` 中的 `/topic` 只是缺失字段定位符，不能复制成
              input_patch 的键。输入补丁必须使用 `ArticleTaskInput` 的真实字段名。
              同一 interaction_id 的完全相同 response 可安全重放；不同 response
              不能覆盖第一次已经生效的回答。
            - ``focus``：把当前 DeerFlow thread 的教学任务焦点切换到 ``task_id``，
              只改变导航焦点，不推进任务。
            - ``focused_interactions``：读取当前 DeerFlow thread 已聚焦教学任务的待答
              交互，不需要 ``task_id``。
            - ``advance``：继续推进 ``task_id``，不会注入任何主体记忆。
            - ``suspend``：暂停 ``task_id`` 并保留进度，可用 ``reason`` 记录原因。
            - ``resume``：恢复已暂停的 ``task_id``，但不自动执行后续步骤。
            - ``cancel``：取消 ``task_id`` 并保留可选 ``reason``。
        task_code: 仅 start 必需，且必须是字符串 ``"10086"``；不得猜测或替用户补全。
        topic: 仅 start 可选；用户已经明确提供的文章主题，不得由模型虚构。
        writing_requirements: 仅 start 可选；用户明确提供的篇幅、语气、受众、结构或格式要求。
        task_id: 除 start 和 focused_interactions 外的大多数操作必需，必须来自先前 Tool 返回值。
        interaction_id: 仅 respond 必需，必须来自 interactions 返回的稳定交互标识。
        response: 仅 respond 必需，且只含 input_patch、approved、selected_candidate_id 之一；input_patch 使用不带前导斜杠的真实任务字段名。
        reason: suspend 或 cancel 时可选的用户可见原因。
    """

    if action == "start" and task_code != TUTORIAL_TASK_CODE:
        # `task_code` 校验必须位于调用 `TutorialService` 之前。Docstring 只影响模型选
        # Tool，不能作为可信服务端授权边界；显式比较可以阻止错误编码创建持久化任务。
        return _tutorial_action_result(
            {
                "error": (
                    "task_code must be exactly 10086 to start the tutorial guidance "
                    "task"
                )
            }
        )

    try:
        service = get_tutorial_service()
        owner_id = resolve_runtime_user_id(runtime)
        thread_id = runtime.context.get("thread_id") if runtime.context else None
    except Exception as exc:
        # 运行时服务尚未初始化或身份上下文无效也属于 Tool 调用失败，必须以与步骤失败
        # 相同的用户可见协议返回，不能在进入公共 dispatcher 前重新泄漏为未捕获异常。
        logger.exception("tutorial guidance tool runtime setup failed")
        return _tutorial_action_result(
            {
                "error": str(exc) or type(exc).__name__,
                "error_type": type(exc).__name__,
            }
        )

    async def start_handler() -> TaskInstance:
        """把通过固定编码校验的可选文章输入交给 `TutorialService`。"""

        return await service.start_tutorial(
            owner_id=owner_id,
            thread_id=thread_id,
            topic=topic,
            writing_requirements=writing_requirements,
        )

    async def advance_handler(selected_task_id: str) -> TaskInstance:
        """推进教学任务；公共 dispatcher 不假设该服务是否需要刷新记忆。"""

        return await service.advance_task(selected_task_id, owner_id=owner_id)

    try:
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
    except Exception as exc:
        # LangChain Tool 中间件虽然也会捕获异常，但其默认消息面向调试，Lead Agent
        # 可能只转述成“技术故障”。教学入口把异常类型和消息转换为稳定结果，使失败
        # 原因仍进入模型上下文。CancelledError 继承 BaseException，不会被这里吞掉，
        # 因此服务关闭和请求取消仍能按宿主生命周期传播。
        logger.exception("tutorial guidance workflow action failed")
        return _tutorial_action_result(
            {
                "error": str(exc) or type(exc).__name__,
                "error_type": type(exc).__name__,
            }
        )
    return _tutorial_action_result(result)
