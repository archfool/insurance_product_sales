"""DeerFlow Tool 共用的工作流 Action 校验与分发组件。

垂直领域通常希望向 Lead Agent 暴露一组一致的任务操作：status、interactions、
respond、focus、advance、suspend、resume 和 cancel。如果每个 Tool 都手写一条长
``if/elif`` 链，参数组合校验、结构化错误和生命周期语义会逐渐分叉；更危险的是把
未知 Action 落入最后一个 ``else`` 并误当成 cancel。

``execute_workflow_action`` 集中完成领域无关的参数矩阵和分发，并只依赖
``WorkflowTaskOperations``。领域 Tool 仍拥有自己的名称、中文说明、subject 参数以及
start/advance 回调，因此公共组件不会假设“主体一定是客户”或“推进前一定刷新主体记忆”。
没有这层分离时，复用 Tool 代码往往会把保险概念放进公共基类，或者让其它领域绕开
自己的启动和显式记忆提交规则。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Literal

from business_platform.workflows import (
    TaskInstance,
    WorkflowInteractionResponse,
    WorkflowTaskOperations,
)

WorkflowTaskAction = Literal[
    "start",
    "status",
    "interactions",
    "respond",
    "focus",
    "focused_interactions",
    "advance",
    "suspend",
    "resume",
    "cancel",
]

StartTaskHandler = Callable[[], Awaitable[TaskInstance]]
AdvanceTaskHandler = Callable[[str], Awaitable[TaskInstance]]


async def execute_workflow_action(
    *,
    action: WorkflowTaskAction,
    operations: WorkflowTaskOperations,
    owner_id: str,
    scope_id: str | None,
    task_id: str | None,
    interaction_id: str | None,
    response: dict[str, Any] | None,
    reason: str,
    start_handler: StartTaskHandler,
    advance_handler: AdvanceTaskHandler,
) -> Any:
    """校验一个 Tool Action 的参数组合，并调用领域或公共任务操作。

    ``start_handler`` 与 ``advance_handler`` 由垂直 Tool 提供：前者负责领域主体和初始
    输入，后者负责推进前的领域上下文刷新。其它 Action 直接使用
    ``WorkflowTaskOperations``，从而共享 owner/task_domain 隔离与稳定生命周期语义。
    返回值保持领域对象或结构化错误字典，由调用方统一序列化为 DeerFlow Tool 字符串。

    `respond` 的 `response.input_patch` 是任务输入对象的增量，不是 JSON Pointer Patch。
    `InputRequest.path="/topic"` 只帮助调用方定位缺失事实；提交时应使用
    `{"input_patch": {"topic": "AI"}}`。本函数会在进入 Engine 前拒绝以 `/` 开头的
    Pointer 风格键，并返回可供 Agent 自行纠正的结构化错误，不会静默改写错误输入。

    `respond` 的幂等性由 `WorkflowEngine.respond_to_interaction()` 统一保证：同一个
    `interaction_id` 携带完全相同的受检 `WorkflowInteractionResponse` 可以因并行
    Tool Call 或网络重试再次到达，不会重复推进；不同回答仍是冲突。公共 dispatcher
    只负责参数校验，不能在这里根据原始 dict 自行吞掉重复调用，否则其它 HTTP/领域
    入口将得到不同语义。
    """

    if action == "start":
        return await start_handler()

    if action == "focused_interactions":
        if not scope_id:
            return {"error": "scope_id is required for focused_interactions"}
        return await operations.get_focused_interactions(
            owner_id=owner_id,
            scope_id=scope_id,
        )

    if not task_id:
        return {"error": f"task_id is required for {action}"}

    if action == "status":
        task = await operations.get_task(task_id, owner_id=owner_id)
        return task if task is not None else {"error": "task not found"}

    if action == "interactions":
        return await operations.get_pending_interactions(
            task_id,
            owner_id=owner_id,
        )

    if action == "respond":
        if not interaction_id or response is None:
            return {
                "error": "interaction_id and response are required for respond",
            }
        raw_input_patch = response.get("input_patch")
        if isinstance(raw_input_patch, dict):
            pointer_keys = sorted(
                key
                for key in raw_input_patch
                if isinstance(key, str) and key.startswith("/")
            )
            if pointer_keys:
                # `InputRequest.path` 使用类 JSON Pointer 只是为了展示、定位和去重。
                # `TaskStateController.merge_input()` 合并的却是普通对象；这里明确拒绝
                # 混用格式，既避免 Pydantic 抛出不易理解的 extra-field 异常，也不通过
                # 自动去斜杠产生含混的兼容行为。
                return {
                    "error": (
                        "input_patch must use TaskDefinition.input_model field names; "
                        "do not use InputRequest.path values as keys"
                    ),
                    "invalid_keys": pointer_keys,
                    "example": {
                        "input_patch": {
                            "field_name": "value",
                        }
                    },
                }
        try:
            interaction_response = WorkflowInteractionResponse.model_validate(response)
        except ValueError as exc:
            return {"error": f"invalid interaction response: {exc}"}
        return await operations.respond_to_interaction(
            owner_id=owner_id,
            task_id=task_id,
            interaction_id=interaction_id,
            response=interaction_response,
        )

    if action == "focus":
        if not scope_id:
            return {"error": "scope_id is required for focus"}
        return await operations.focus_task(
            owner_id=owner_id,
            scope_id=scope_id,
            task_id=task_id,
        )

    if action == "advance":
        return await advance_handler(task_id)

    if action == "suspend":
        return await operations.suspend_task(
            task_id,
            owner_id=owner_id,
            reason=reason,
        )

    if action == "resume":
        return await operations.resume_task(task_id, owner_id=owner_id)

    if action == "cancel":
        return await operations.cancel_task(
            task_id,
            owner_id=owner_id,
            reason=reason,
        )

    # ``WorkflowTaskAction`` 已限制公开输入，仍保留显式失败分支，避免以后扩展 Literal
    # 却漏加实现时把新 Action 静默映射到某个破坏性操作。
    raise ValueError(f"unsupported workflow action: {action}")


__all__ = [
    "AdvanceTaskHandler",
    "StartTaskHandler",
    "WorkflowTaskAction",
    "execute_workflow_action",
]
