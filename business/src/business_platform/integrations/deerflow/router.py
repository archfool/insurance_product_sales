"""客户档案、主体记忆与保障检视工作流的认证 HTTP API。

所有端点均以 DeerFlow Gateway 认证中间件解析出的用户作为资源所有者，绝不从
请求体、路径参数或查询参数中接受用户标识。路由层只负责 HTTP 输入输出、认证
边界和领域异常转换；客户档案的版本控制、Draft 确认与工作流状态迁移均由
保险领域服务处理。
"""

from __future__ import annotations

from typing import Any

from deerflow.runtime.user_context import get_effective_user_id
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError

from business_platform.integrations.deerflow.runtime import get_insurance_service
from business_platform.subject_memory import (
    DeletedSubjectMemoryDocument,
    MemoryConflictError,
    MemoryModuleNotRegisteredError,
    MemoryUpdateSource,
)
from business_platform.verticals.insurance.customer_profile_service import (
    CustomerProfileRecord,
    CustomerProfileWriteBlockedError,
    CustomerProfileWriteContext,
    CustomerProfileWritePurpose,
)
from business_platform.verticals.insurance.models import CoverageNeeds, CustomerProfile
from business_platform.verticals.insurance.plan_recommendation import (
    AnnualPremiumBudget,
)
from business_platform.workflows import (
    ReviewResponse,
    TaskInstance,
    WorkflowInteraction,
    WorkflowInteractionResponse,
    WorkflowStateError,
    WorkflowTaskFocus,
)

router = APIRouter(prefix="/api/insurance", tags=["insurance"])


class ProfileEnvelope(BaseModel):
    """成功读取或创建客户档案时返回的统一响应。

    ``version`` 是乐观锁版本号。客户端后续修改档案时必须将其作为
    ``expected_version`` 提交，以防止覆盖其他请求已写入的内容。
    """

    profile: CustomerProfile
    version: int


class ProfileUpdateRequest(BaseModel):
    """客户档案的完整文档更新请求。

    客户端必须先读取完整档案和 ``version``，修改需要改变的业务内容后，把完整
    ``CustomerProfile`` 与 ``expected_version`` 一并提交。领域层会自动计算内部审计
    差异；HTTP 不再暴露 JSON Pointer Patch。本入口只接受用户明确提交的修改。模型推断
    必须进入垂直服务的 Draft + Confirmation 流程，不能经 HTTP 参数冒充明确事实。

    ``task_id`` 只用于“正式更新成功后继续同一保障检视”。领域服务会验证该任务属于
    当前 owner、确实是保障检视且绑定同一个 customer；不提供时只更新档案，不会猜测
    需要刷新哪一个任务。
    """

    expected_version: int = Field(ge=1)
    profile: CustomerProfile
    reason: str = ""
    thread_id: str | None = None
    task_id: str | None = None


class ProfileUpdateResponse(BaseModel):
    """用户明确提交完整客户档案后的响应。"""

    record: CustomerProfileRecord
    # 请求携带 coverage review task_id 且明确事实成功提交时，返回已刷新并继续推进的任务。
    task: TaskInstance | None = None


class ProfileDeleteRequest(BaseModel):
    """按乐观锁版本逻辑删除整份客户档案的请求。"""

    expected_version: int = Field(ge=1)
    reason: str = Field(min_length=1)
    thread_id: str | None = None


class StartCoverageReviewRequest(BaseModel):
    """创建保障检视根任务时可选的会话上下文。

    ``thread_id`` 仅用于将根任务关联至 DeerFlow 对话线程。子任务只能由工作流中
    已声明的 ``SUBWORKFLOW`` 步骤创建，HTTP 调用方不能指定父任务来构造调用边。
    """

    thread_id: str | None = None


class StartPlanRecommendationRequest(BaseModel):
    """为已经明确且已有正式档案的客户创建方案推荐任务。

    HTTP 没有 ServiceAgent 的启动前 Input 对话，因此 ``customer_id`` 必须在请求中非空。
    ``InsuranceService`` 会在创建 Task 前核对当前 owner 能读取正式档案。八维需求和年度
    预算仍是可选业务输入，并继续经过领域 Task Schema 和阶段 1 Review；路由层不会直接
    写客户档案。
    """

    customer_id: str = Field(min_length=1)
    coverage_needs: CoverageNeeds | None = None
    premium_budget: AnnualPremiumBudget | None = None
    thread_id: str | None = None


class TaskActionRequest(BaseModel):
    """改变任务运行状态时记录的可选业务原因。

    当前用于暂停和取消操作，原因会交给领域服务保存，以便后续审计或向用户展示。
    """

    reason: str = ""


class InteractionResponseRequest(BaseModel):
    """针对单个统一工作流交互的精确回答。

    四个字段互斥，分别对应填写输入补丁、批准/拒绝确认、Review 接受/修改、选择
    候选分支。实际的“恰好提供一种回答”约束由领域模型统一校验，避免 HTTP 层与
    其它调用入口的校验规则发生漂移。
    """

    input_patch: dict[str, Any] | None = None
    approved: bool | None = None
    review: ReviewResponse | None = None
    selected_candidate_id: str | None = None

    def to_domain(self) -> WorkflowInteractionResponse:
        """转换为领域响应对象，并复用其“恰好一种回答”校验规则。"""

        return WorkflowInteractionResponse.model_validate(
            self.model_dump(exclude_none=True)
        )


class TaskFocusRequest(BaseModel):
    """将当前认证用户指定宿主会话的导航焦点切换到某个任务。

    ``scope_id`` 由宿主会话或前端页面提供，用于在同一用户的多个界面范围之间
    隔离当前任务焦点，不能是空字符串。
    """

    scope_id: str = Field(min_length=1)


async def _owner_id(request: Request) -> str:
    """从 Gateway 中间件提供的身份解析资源所有者，绝不信任请求数据。

    该值被传递给每一次领域服务调用，作为客户档案、候选记忆和任务的强制租户
    边界。无法解析认证用户时，为兼容嵌入式开发模式，回退到 DeerFlow 当前有效
    用户 bucket。
    """

    # DeerFlow 的 AuthMiddleware 会在认证通过后把用户放入 request.state。
    # 适配器不反向导入 app.gateway.deps：这使保险包只依赖稳定的 Request 状态
    # 契约，并把上游 Gateway 的认证实现细节留在宿主侧。没有认证中间件的嵌入式
    # 开发模式继续落到 DeerFlow 的有效默认 Bucket。
    user = getattr(getattr(request, "state", None), "user", None)
    user_id = getattr(user, "id", None)
    return str(user_id) if user_id is not None else get_effective_user_id()


def _domain_error(exc: Exception) -> HTTPException:
    """把预期领域异常转换为稳定的 HTTP 语义，同时避免泄露内部信息。

    未关联的可选模块映射为 503，资源不存在映射为 404，版本冲突或非法状态转换
    映射为 409，参数与模型校验失败映射为 422。未识别异常统一返回通用 500 文案，
    避免把数据库或运行时细节暴露给调用方。
    """

    if isinstance(exc, MemoryModuleNotRegisteredError):
        return HTTPException(
            status_code=503,
            detail=(f"subject memory module is unavailable: {exc.memory_type}"),
        )
    if isinstance(exc, KeyError):
        return HTTPException(status_code=404, detail=str(exc).strip("'"))
    if isinstance(exc, (MemoryConflictError, WorkflowStateError)):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, CustomerProfileWriteBlockedError):
        return HTTPException(
            status_code=409,
            detail={
                "error": "customer profile write is blocked by active plan review",
                "customer_id": exc.customer_id,
                "reviews": [item.model_dump(mode="json") for item in exc.reviews],
            },
        )
    if isinstance(exc, (ValueError, ValidationError)):
        return HTTPException(status_code=422, detail=str(exc))
    return HTTPException(status_code=500, detail="insurance domain operation failed")


@router.post("/customers", response_model=ProfileEnvelope, status_code=201)
async def create_customer_profile(
    body: CustomerProfile, request: Request
) -> ProfileEnvelope:
    """为当前认证用户创建客户档案，并返回初始乐观锁版本号。"""

    service = get_insurance_service()
    try:
        owner_id = await _owner_id(request)
        record = await service.customer_profiles.create_profile(
            owner_id=owner_id,
            profile=body,
            source=MemoryUpdateSource.USER_EXPLICIT,
            context=CustomerProfileWriteContext(
                owner_id=owner_id,
                purpose=CustomerProfileWritePurpose.USER_SERVICE,
            ),
        )
        return ProfileEnvelope(profile=record.profile, version=record.version)
    except Exception as exc:
        raise _domain_error(exc) from exc


@router.get("/customers/{customer_id}", response_model=ProfileEnvelope)
async def get_customer_profile(customer_id: str, request: Request) -> ProfileEnvelope:
    """读取当前认证用户拥有的客户档案；不存在或无权访问时返回 404。"""

    try:
        result = await get_insurance_service().customer_profiles.read_profile(
            owner_id=await _owner_id(request),
            customer_id=customer_id,
        )
    except Exception as exc:
        raise _domain_error(exc) from exc
    if result is None:
        raise HTTPException(status_code=404, detail="customer profile not found")
    return ProfileEnvelope(profile=result.profile, version=result.version)


@router.put("/customers/{customer_id}", response_model=ProfileUpdateResponse)
async def update_customer_profile(
    customer_id: str,
    body: ProfileUpdateRequest,
    request: Request,
) -> ProfileUpdateResponse:
    """按版本号提交用户明确提供的完整客户档案。

    传入的版本号落后于当前档案时，领域服务会报告 409，客户端应先重新读取后
    再基于最新版本提交修改。
    """

    owner_id = await _owner_id(request)
    try:
        service = get_insurance_service()
        if body.task_id is not None:
            task, result = await service.update_profile_and_advance(
                owner_id=owner_id,
                task_id=body.task_id,
                customer_id=customer_id,
                expected_version=body.expected_version,
                profile=body.profile,
                reason=body.reason,
                thread_id=body.thread_id,
            )
            return ProfileUpdateResponse(
                record=CustomerProfileRecord(
                    profile=result["profile"],
                    version=result["version"],
                ),
                task=task,
            )
        result = await service.customer_profiles.update_profile(
            owner_id=owner_id,
            customer_id=customer_id,
            expected_version=body.expected_version,
            profile=body.profile,
            source=MemoryUpdateSource.USER_EXPLICIT,
            reason=body.reason,
            context=CustomerProfileWriteContext(
                owner_id=owner_id,
                purpose=CustomerProfileWritePurpose.USER_SERVICE,
                thread_id=body.thread_id,
                task_id=body.task_id,
            ),
        )
        return ProfileUpdateResponse(record=result)
    except Exception as exc:
        raise _domain_error(exc) from exc


@router.delete(
    "/customers/{customer_id}",
    response_model=DeletedSubjectMemoryDocument,
)
async def delete_customer_profile(
    customer_id: str,
    body: ProfileDeleteRequest,
    request: Request,
) -> DeletedSubjectMemoryDocument:
    """按版本逻辑删除整份客户档案，并保留最后快照和 revision 审计。"""

    owner_id = await _owner_id(request)
    try:
        return await get_insurance_service().customer_profiles.delete_profile(
            owner_id=owner_id,
            customer_id=customer_id,
            expected_version=body.expected_version,
            reason=body.reason,
            context=CustomerProfileWriteContext(
                owner_id=owner_id,
                purpose=CustomerProfileWritePurpose.USER_SERVICE,
                thread_id=body.thread_id,
            ),
        )
    except Exception as exc:
        raise _domain_error(exc) from exc


@router.post(
    "/customers/{customer_id}/coverage-reviews",
    response_model=TaskInstance,
    status_code=201,
)
async def start_coverage_review(
    customer_id: str,
    body: StartCoverageReviewRequest,
    request: Request,
) -> TaskInstance:
    """为指定客户创建独立的保障检视根任务。"""

    try:
        return await get_insurance_service().start_coverage_review(
            owner_id=await _owner_id(request),
            customer_id=customer_id,
            thread_id=body.thread_id,
        )
    except Exception as exc:
        raise _domain_error(exc) from exc


@router.post(
    "/plan-recommendations",
    response_model=TaskInstance,
    status_code=201,
)
async def start_plan_recommendation(
    body: StartPlanRecommendationRequest,
    request: Request,
) -> TaskInstance:
    """为当前 owner 可访问的正式客户档案创建保险方案推荐任务。"""

    try:
        return await get_insurance_service().start_plan_recommendation(
            owner_id=await _owner_id(request),
            customer_id=body.customer_id,
            coverage_needs=body.coverage_needs,
            premium_budget=body.premium_budget,
            thread_id=body.thread_id,
        )
    except Exception as exc:
        raise _domain_error(exc) from exc


@router.get("/tasks/{task_id}", response_model=TaskInstance)
async def get_insurance_task(task_id: str, request: Request) -> TaskInstance:
    """读取当前认证用户可访问的单个保险工作流任务。"""

    task = await get_insurance_service().tasks.get_task(
        task_id, owner_id=await _owner_id(request)
    )
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    return task


@router.get(
    "/tasks/{task_id}/interactions",
    response_model=list[WorkflowInteraction],
)
async def get_insurance_task_interactions(
    task_id: str, request: Request
) -> list[WorkflowInteraction]:
    """读取指定任务树中等待回答的交互；每项均含实际子任务 ID。

    客户端应使用返回的稳定交互 ID 提交回答，而不是根据展示顺序或文案推断目标。
    """

    return list(
        await get_insurance_service().tasks.get_pending_interactions(
            task_id,
            owner_id=await _owner_id(request),
        )
    )


@router.post(
    "/tasks/{task_id}/interactions/{interaction_id}",
    response_model=TaskInstance,
)
async def respond_to_insurance_task_interaction(
    task_id: str,
    interaction_id: str,
    body: InteractionResponseRequest,
    request: Request,
) -> TaskInstance:
    """按稳定交互 ID 精确回答追问、确认或路由选择，并返回更新后的任务。"""

    try:
        return await get_insurance_service().tasks.respond_to_interaction(
            owner_id=await _owner_id(request),
            task_id=task_id,
            interaction_id=interaction_id,
            response=body.to_domain(),
        )
    except Exception as exc:
        raise _domain_error(exc) from exc


@router.post("/tasks/{task_id}/focus", response_model=WorkflowTaskFocus)
async def focus_insurance_task(
    task_id: str,
    body: TaskFocusRequest,
    request: Request,
) -> WorkflowTaskFocus:
    """把指定任务设为一个宿主会话范围内的导航焦点。

    任务所有权和可达性由领域服务验证，避免用户把焦点指向其他用户的任务。
    """

    try:
        return await get_insurance_service().tasks.focus_task(
            owner_id=await _owner_id(request),
            scope_id=body.scope_id,
            task_id=task_id,
        )
    except Exception as exc:
        raise _domain_error(exc) from exc


@router.get("/task-focus/{scope_id}", response_model=WorkflowTaskFocus)
async def get_insurance_task_focus(
    scope_id: str, request: Request
) -> WorkflowTaskFocus:
    """读取当前认证用户在指定宿主会话范围内的任务焦点。"""

    focus = await get_insurance_service().tasks.get_task_focus(
        owner_id=await _owner_id(request),
        scope_id=scope_id,
    )
    if focus is None:
        raise HTTPException(status_code=404, detail="task focus not found")
    return focus


@router.get(
    "/task-focus/{scope_id}/interactions",
    response_model=list[WorkflowInteraction],
)
async def get_focused_insurance_interactions(
    scope_id: str, request: Request
) -> list[WorkflowInteraction]:
    """读取当前焦点任务树中的全部待答交互，供会话界面统一呈现。"""

    return list(
        await get_insurance_service().tasks.get_focused_interactions(
            owner_id=await _owner_id(request),
            scope_id=scope_id,
        )
    )


@router.get("/customers/{customer_id}/tasks", response_model=list[TaskInstance])
async def list_customer_tasks(customer_id: str, request: Request) -> list[TaskInstance]:
    """列出当前认证用户指定客户关联的所有保险任务。"""

    return await get_insurance_service().tasks.list_tasks(
        owner_id=await _owner_id(request),
        subject_id=customer_id,
    )


@router.post("/tasks/{task_id}/advance", response_model=TaskInstance)
async def advance_insurance_task(task_id: str, request: Request) -> TaskInstance:
    """请求领域服务推进任务到下一可达状态。"""

    try:
        return await get_insurance_service().advance_task(
            task_id, owner_id=await _owner_id(request)
        )
    except Exception as exc:
        raise _domain_error(exc) from exc


@router.post("/tasks/{task_id}/suspend", response_model=TaskInstance)
async def suspend_insurance_task(
    task_id: str,
    body: TaskActionRequest,
    request: Request,
) -> TaskInstance:
    """暂停正在执行的任务，并记录调用方提供的可选原因。"""

    try:
        return await get_insurance_service().tasks.suspend_task(
            task_id,
            owner_id=await _owner_id(request),
            reason=body.reason,
        )
    except Exception as exc:
        raise _domain_error(exc) from exc


@router.post("/tasks/{task_id}/resume", response_model=TaskInstance)
async def resume_insurance_task(task_id: str, request: Request) -> TaskInstance:
    """恢复已暂停且满足领域状态机条件的任务。"""

    try:
        return await get_insurance_service().tasks.resume_task(
            task_id, owner_id=await _owner_id(request)
        )
    except Exception as exc:
        raise _domain_error(exc) from exc


@router.post("/tasks/{task_id}/cancel", response_model=TaskInstance)
async def cancel_insurance_task(
    task_id: str,
    body: TaskActionRequest,
    request: Request,
) -> TaskInstance:
    """取消任务，并记录调用方提供的可选原因。"""

    try:
        return await get_insurance_service().tasks.cancel_task(
            task_id,
            owner_id=await _owner_id(request),
            reason=body.reason,
        )
    except Exception as exc:
        raise _domain_error(exc) from exc
