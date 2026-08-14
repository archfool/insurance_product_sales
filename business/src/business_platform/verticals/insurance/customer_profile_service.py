"""客户档案的应用服务、最小读写端口和垂直服务能力注册。

``CustomerProfileMemoryModule`` 只解决“怎样把一份完整 ``CustomerProfile`` 安全写进
主体记忆”；它不知道当前调用来自 Lead Agent、HTTP、保险方案归档还是权威系统同步。
本模块在记忆模块外再增加一层应用服务，用 ``CustomerProfileWritePolicy`` 统一检查这些
调用来源，并把创建、读取、整文档更新、逻辑删除和 Draft 生命周期注册为同一个垂直服务
内部的能力。

Lead Agent 最终只看到一个“客户档案服务” Tool。具体使用读取、创建、更新还是删除，
由该服务自己的 ``ServiceAgent`` 判断；其它垂直服务则可以依赖
``CustomerProfileReader`` / ``CustomerProfileWriter``，不必反向依赖 DeerFlow Tool。
如果没有这一层，HTTP、Workflow 和模型 Tool 会分别直接操作记忆模块，活动 Review 的
写保护、完整文档规则和来源审计很容易只在某一个入口生效。
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from enum import StrEnum
from hashlib import sha256
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from business_platform.services import (
    CapabilityCompletionPolicy,
    CapabilityConcurrencyMode,
    CapabilityExecutorKind,
    CapabilityExposure,
    CapabilityRunStatus,
    ResolvedTargetDecision,
    ServiceAgentDefinition,
    ServiceAvailabilityContext,
    ServiceCapabilityContext,
    ServiceCapabilityConfirmationContext,
    ServiceCapabilityDefinition,
    ServiceCapabilityExecutionResult,
    ServiceCapabilityFollowUpConfirmation,
    ServiceCapabilityRun,
    ServiceCapabilitySubjectContext,
    ServiceCapabilityTarget,
    ServiceCapabilityTargetCandidate,
    ServiceCapabilityTargetContext,
    ServiceExposure,
    ServiceInteractionContinuation,
    ServiceInvocation,
    ServiceInvocationStatus,
    TargetPolicyDecision,
    TargetReasonCode,
    TargetRejectedDecision,
    TargetSelectionDecision,
    VerticalServiceDefinition,
    bind_service_capability,
    service_registration,
)
from business_platform.subject_memory import (
    DeletedSubjectMemoryDocument,
    MemoryUpdateSource,
    SubjectMemoryDraftOperation,
    SubjectMemoryDraftStatus,
    TypedSubjectMemoryDraft,
    TypedSubjectMemoryDocument,
)
from business_platform.verticals.insurance.models import (
    CustomerProfile,
    CustomerProfileFacts,
)
from business_platform.verticals.insurance.profile import CustomerProfileMemoryModule
from business_platform.workflows import SideEffectLevel

INSURANCE_CUSTOMER_PROFILE_SERVICE_ID = "insurance.customer-profile"
INSURANCE_CUSTOMER_PROFILE_SERVICE_VERSION = "9"

_CREATE_CAPABILITY_ID = "insurance.customer-profile.create"
_READ_CAPABILITY_ID = "insurance.customer-profile.read"
_UPDATE_CAPABILITY_ID = "insurance.customer-profile.update"
_DELETE_CAPABILITY_ID = "insurance.customer-profile.delete"
_COMMIT_DRAFT_CAPABILITY_ID = "insurance.customer-profile.commit-draft"
_DISCARD_DRAFT_CAPABILITY_ID = "insurance.customer-profile.discard-draft"
_CAPABILITY_VERSION = "9"
_CUSTOMER_PROFILE_SUBJECT_RESOLVER = "customer-profile-input-subject-v1"
_CUSTOMER_PROFILE_TARGET_POLICY = "customer-profile-subject-target-v1"
_NO_ACTIVE_DRAFT_AVAILABILITY = "customer-profile-no-active-draft-v1"
_ACTIVE_DRAFT_AVAILABILITY = "customer-profile-active-draft-v1"


class CustomerProfileWritePurpose(StrEnum):
    """说明一次客户档案写入为什么发生。

    该字段由可信 Python 调用方构造，不进入 ServiceAgent 的 Tool 参数。它把普通客户档案
    办理、方案 Review 接受后的归档和外部权威同步区分开，使写入策略可以允许真正的
    Workflow 归档，同时阻止一个独立更新请求绕过尚未完成的档案 Review。
    """

    USER_SERVICE = "user_service"
    WORKFLOW_REVIEW_COMMIT = "workflow_review_commit"
    AUTHORITATIVE_SYNC = "authoritative_sync"


class CustomerProfileWriteOperation(StrEnum):
    """供 ``CustomerProfileWritePolicy`` 判断的文档级写操作。"""

    CREATE = "create"
    UPDATE = "update"
    DELETE = "delete"
    CREATE_DRAFT = "create_draft"
    REVISE_DRAFT = "revise_draft"
    COMMIT_DRAFT = "commit_draft"
    DISCARD_DRAFT = "discard_draft"


class CustomerProfileWriteContext(BaseModel):
    """一次客户档案写入的可信来源上下文。

    ``owner_id``、``thread_id`` 和 ``task_id`` 都来自宿主 Runtime 或已持久化 Workflow，
    不能让模型自行填写。``CustomerProfileService`` 会复核这里的 ``owner_id`` 与方法
    参数一致，避免调用方把一个任务的授权上下文拿去写另一个所有者的数据。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    owner_id: str = Field(min_length=1)
    purpose: CustomerProfileWritePurpose
    thread_id: str | None = None
    task_id: str | None = None


class CustomerProfileWritePolicy(ABC):
    """所有客户档案写入口共用的权限与流程边界。

    策略只决定“此时能不能执行这项文档级操作”，不负责持久化、Schema 校验或版本控制；
    后三者仍由 ``CustomerProfileMemoryModule`` 和 ``SubjectMemoryRepository`` 完成。
    将策略做成注入接口后，客户档案服务不需要知道保险方案 DAG 的步骤 ID，其它宿主也
    可以换成自己的授权实现。
    """

    @abstractmethod
    async def authorize(
        self,
        *,
        operation: CustomerProfileWriteOperation,
        customer_id: str,
        context: CustomerProfileWriteContext,
    ) -> None:
        """允许时正常返回，拒绝时抛出带明确原因的领域异常。"""

        ...


class AllowCustomerProfileWritePolicy(CustomerProfileWritePolicy):
    """没有额外业务流程限制时使用的显式允许策略。

    该默认实现不是鉴权替代品。``owner_id`` 仍由 Repository 强制隔离，调用方也必须
    提供可信 ``CustomerProfileWriteContext``；本类只表示当前宿主没有额外的 Workflow
    Review 写入禁区。
    """

    async def authorize(
        self,
        *,
        operation: CustomerProfileWriteOperation,
        customer_id: str,
        context: CustomerProfileWriteContext,
    ) -> None:
        del operation, customer_id, context


class ActiveCustomerProfileReview(BaseModel):
    """阻止独立写入的活动方案档案 Review 定位信息。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str
    interaction_id: str
    candidate_revision: int = Field(ge=1)


class CustomerProfileWriteBlockedError(RuntimeError):
    """表示写入会绕过一个仍在进行的客户档案 Review。

    ``reviews`` 保留真实任务和交互 ID，HTTP 可以返回 409，服务 Agent 也可以明确引导
    用户回到原保险方案任务。它不是数据库冲突：调用尚未触碰正式客户档案。
    """

    def __init__(
        self,
        *,
        customer_id: str,
        reviews: tuple[ActiveCustomerProfileReview, ...],
    ) -> None:
        self.customer_id = customer_id
        self.reviews = reviews
        locations = ", ".join(
            f"task={item.task_id}, interaction={item.interaction_id}"
            for item in reviews
        )
        super().__init__(
            "customer profile write is blocked by an active plan profile review: "
            f"{locations}"
        )


class CustomerProfileRecord(BaseModel):
    """客户档案服务对外返回的完整文档与乐观锁版本。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    profile: CustomerProfile
    version: int = Field(ge=1)


class CustomerProfileDraftView(BaseModel):
    """客户档案草稿在 Capability 边界上的强类型投影。

    通用 ``SubjectMemoryDraft`` 使用 JSON 保存任意记忆文档；ServiceAgent 只应看到已经
    通过 ``CustomerProfile`` 校验的正文和后续操作需要的 Draft 身份。系统维护的
    ``field_evidence`` 随草稿持久化，但不要求模型在 create/update Tool 输入中填写。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    draft_id: str = Field(min_length=1)
    customer_id: str = Field(min_length=1)
    draft_scope_id: str = Field(min_length=1)
    operation: SubjectMemoryDraftOperation
    status: SubjectMemoryDraftStatus
    revision: int = Field(ge=1)
    base_document_version: int | None = Field(default=None, ge=1)
    profile: CustomerProfile


class CustomerProfileReader(Protocol):
    """其它服务读取客户档案所需的最小接口。"""

    async def read_profile(
        self, *, owner_id: str, customer_id: str
    ) -> CustomerProfileRecord | None: ...


class CustomerProfileWriter(Protocol):
    """需要归档完整客户档案的 Workflow 所需的最小接口。"""

    async def update_profile(
        self,
        *,
        owner_id: str,
        customer_id: str,
        expected_version: int,
        profile: CustomerProfile,
        source: MemoryUpdateSource,
        context: CustomerProfileWriteContext,
        reason: str = "",
    ) -> CustomerProfileRecord: ...


class CustomerProfileStore(CustomerProfileReader, CustomerProfileWriter, Protocol):
    """同时需要最小读取和写入能力的组件使用的组合端口。"""


def _record(
    document: TypedSubjectMemoryDocument[CustomerProfile],
) -> CustomerProfileRecord:
    """把通用主体记忆结果投影为客户档案领域结果。"""

    return CustomerProfileRecord(profile=document.data, version=document.version)


def _draft_view(
    draft: TypedSubjectMemoryDraft[CustomerProfile],
) -> CustomerProfileDraftView:
    """把通用类型化草稿投影成客户档案服务的封闭输出。"""

    return CustomerProfileDraftView(
        draft_id=draft.id,
        customer_id=draft.subject_id,
        draft_scope_id=draft.draft_scope_id,
        operation=draft.operation,
        status=draft.status,
        revision=draft.revision,
        base_document_version=draft.base_document_version,
        profile=draft.data,
    )


class CustomerProfileService(CustomerProfileStore):
    """客户档案唯一的应用层读写入口。

    所有写方法都先执行 ``CustomerProfileWritePolicy``，再调用只接受完整文档的
    ``CustomerProfileMemoryModule``。调用方不会接触 Repository Patch；内部记忆基类
    会从完整旧、新文档自动计算审计差异并执行乐观锁。若绕过本类直接写 Module，活动
    Review 保护和写入用途审计就会失效，因此 HTTP、ServiceAgent 与方案 Workflow 都应
    注入本类或其最小 ``Reader`` / ``Writer`` 端口。
    """

    def __init__(
        self,
        module: CustomerProfileMemoryModule,
        *,
        write_policy: CustomerProfileWritePolicy | None = None,
    ) -> None:
        if not isinstance(module, CustomerProfileMemoryModule):
            raise TypeError("module must be a CustomerProfileMemoryModule")
        self._module = module
        self._write_policy = write_policy or AllowCustomerProfileWritePolicy()

    @property
    def memory_module(self) -> CustomerProfileMemoryModule:
        """返回只供启动装配和任务快照目录使用的底层 Module。

        正常业务调用不应使用该属性写入；``InsuranceService`` 仅在构造
        ``SubjectMemoryCatalog`` 时保留原 Module，并把本服务交给具体 Workflow。
        """

        return self._module

    @staticmethod
    def _validate_context_owner(
        *, owner_id: str, context: CustomerProfileWriteContext
    ) -> None:
        if context.owner_id != owner_id:
            raise ValueError("write context owner_id does not match request owner_id")

    async def _authorize(
        self,
        *,
        operation: CustomerProfileWriteOperation,
        owner_id: str,
        customer_id: str,
        context: CustomerProfileWriteContext,
    ) -> None:
        self._validate_context_owner(owner_id=owner_id, context=context)
        await self._write_policy.authorize(
            operation=operation,
            customer_id=customer_id,
            context=context,
        )

    async def create_profile(
        self,
        *,
        owner_id: str,
        profile: CustomerProfile,
        source: MemoryUpdateSource,
        context: CustomerProfileWriteContext,
        reason: str = "initial customer profile",
    ) -> CustomerProfileRecord:
        """创建完整客户档案；模型推断不能在没有正式基线时直接建档。"""

        if source not in {
            MemoryUpdateSource.USER_EXPLICIT,
            MemoryUpdateSource.AUTHORITATIVE_API,
            MemoryUpdateSource.MODEL_INFERENCE_CONFIRMED,
        }:
            raise ValueError(
                "customer profile creation requires user, authoritative, or explicitly "
                "confirmed model facts"
            )
        customer_id = profile.customer_id
        await self._authorize(
            operation=CustomerProfileWriteOperation.CREATE,
            owner_id=owner_id,
            customer_id=customer_id,
            context=context,
        )
        created = await self._module.create_document(
            owner_id=owner_id,
            subject_id=customer_id,
            document=profile,
            source=source,
            reason=reason,
            thread_id=context.thread_id,
            task_id=context.task_id,
        )
        return _record(created)

    async def read_profile(
        self, *, owner_id: str, customer_id: str
    ) -> CustomerProfileRecord | None:
        """读取当前活动档案；不存在和不属于当前 owner 都返回 ``None``。"""

        found = await self._module.read_document(
            owner_id=owner_id,
            subject_id=customer_id,
        )
        return _record(found) if found is not None else None

    async def update_profile(
        self,
        *,
        owner_id: str,
        customer_id: str,
        expected_version: int,
        profile: CustomerProfile,
        source: MemoryUpdateSource,
        context: CustomerProfileWriteContext,
        reason: str = "",
    ) -> CustomerProfileRecord:
        """以完整 ``CustomerProfile`` 更新当前版本，不接受字段级 Patch。"""

        if source is MemoryUpdateSource.SYSTEM_DERIVED:
            raise ValueError("derived analysis cannot update customer profile facts")
        await self._authorize(
            operation=CustomerProfileWriteOperation.UPDATE,
            owner_id=owner_id,
            customer_id=customer_id,
            context=context,
        )
        result = await self._module.update_document(
            owner_id=owner_id,
            subject_id=customer_id,
            expected_version=expected_version,
            document=profile,
            source=source,
            reason=reason,
            thread_id=context.thread_id,
            task_id=context.task_id,
        )
        return _record(result)

    async def delete_profile(
        self,
        *,
        owner_id: str,
        customer_id: str,
        expected_version: int,
        context: CustomerProfileWriteContext,
        reason: str,
    ) -> DeletedSubjectMemoryDocument:
        """按版本逻辑删除整份档案；真正的数据清除不是本方法的语义。"""

        await self._authorize(
            operation=CustomerProfileWriteOperation.DELETE,
            owner_id=owner_id,
            customer_id=customer_id,
            context=context,
        )
        return await self._module.delete_document(
            owner_id=owner_id,
            subject_id=customer_id,
            expected_version=expected_version,
            source=MemoryUpdateSource.USER_EXPLICIT,
            reason=reason,
            thread_id=context.thread_id,
            task_id=context.task_id,
        )

    async def create_profile_draft(
        self,
        *,
        owner_id: str,
        profile: CustomerProfile,
        draft_scope_id: str,
        context: CustomerProfileWriteContext,
        reason: str,
    ) -> CustomerProfileDraftView:
        """创建一份 CREATE Draft，不修改正式客户档案。"""

        customer_id = profile.customer_id
        await self._authorize(
            operation=CustomerProfileWriteOperation.CREATE_DRAFT,
            owner_id=owner_id,
            customer_id=customer_id,
            context=context,
        )
        draft = await self._module.create_document_draft(
            owner_id=owner_id,
            subject_id=customer_id,
            draft_scope_id=draft_scope_id,
            document=profile,
            source=MemoryUpdateSource.MODEL_INFERENCE,
            reason=reason,
            thread_id=context.thread_id,
            task_id=context.task_id,
        )
        return _draft_view(draft)

    async def read_active_profile_draft(
        self,
        *,
        owner_id: str,
        customer_id: str,
        draft_scope_id: str,
    ) -> CustomerProfileDraftView | None:
        """只读取精确 ServiceInvocation 工作区下的活动草稿。"""

        draft = await self._module.read_active_document_draft(
            owner_id=owner_id,
            subject_id=customer_id,
            draft_scope_id=draft_scope_id,
        )
        return None if draft is None else _draft_view(draft)

    async def create_update_profile_draft_from_document(
        self,
        *,
        owner_id: str,
        customer_id: str,
        draft_scope_id: str,
        context: CustomerProfileWriteContext,
        reason: str,
    ) -> CustomerProfileDraftView:
        """没有活动草稿时，把正式档案加载为 UPDATE Draft。"""

        await self._authorize(
            operation=CustomerProfileWriteOperation.REVISE_DRAFT,
            owner_id=owner_id,
            customer_id=customer_id,
            context=context,
        )
        draft = await self._module.create_update_draft_from_document(
            owner_id=owner_id,
            subject_id=customer_id,
            draft_scope_id=draft_scope_id,
            source=MemoryUpdateSource.MODEL_INFERENCE,
            reason=reason,
            thread_id=context.thread_id,
            task_id=context.task_id,
        )
        return _draft_view(draft)

    async def replace_profile_draft(
        self,
        draft_id: str,
        *,
        owner_id: str,
        customer_id: str,
        expected_revision: int,
        profile: CustomerProfile,
        context: CustomerProfileWriteContext,
        reason: str,
    ) -> CustomerProfileDraftView:
        """以完整客户档案正文修订 Draft，并增加 revision。"""

        await self._authorize(
            operation=CustomerProfileWriteOperation.REVISE_DRAFT,
            owner_id=owner_id,
            customer_id=customer_id,
            context=context,
        )
        draft = await self._module.replace_document_draft(
            draft_id,
            owner_id=owner_id,
            subject_id=customer_id,
            expected_revision=expected_revision,
            document=profile,
            source=MemoryUpdateSource.MODEL_INFERENCE,
            reason=reason,
            thread_id=context.thread_id,
            task_id=context.task_id,
        )
        return _draft_view(draft)

    async def commit_profile_draft(
        self,
        draft_id: str,
        *,
        owner_id: str,
        customer_id: str,
        expected_revision: int,
        context: CustomerProfileWriteContext,
    ) -> CustomerProfileRecord:
        """提交精确 Draft revision，原子创建或更新正式档案。"""

        await self._authorize(
            operation=CustomerProfileWriteOperation.COMMIT_DRAFT,
            owner_id=owner_id,
            customer_id=customer_id,
            context=context,
        )
        document = await self._module.commit_document_draft(
            draft_id,
            owner_id=owner_id,
            subject_id=customer_id,
            expected_revision=expected_revision,
        )
        return _record(document)

    async def discard_profile_draft(
        self,
        draft_id: str,
        *,
        owner_id: str,
        customer_id: str,
        expected_revision: int,
        context: CustomerProfileWriteContext,
    ) -> CustomerProfileDraftView:
        """放弃精确 Draft revision，不改变正式档案版本。"""

        await self._authorize(
            operation=CustomerProfileWriteOperation.DISCARD_DRAFT,
            owner_id=owner_id,
            customer_id=customer_id,
            context=context,
        )
        draft = await self._module.discard_document_draft(
            draft_id,
            owner_id=owner_id,
            subject_id=customer_id,
            expected_revision=expected_revision,
        )
        return _draft_view(draft)


class CreateCustomerProfileInput(BaseModel):
    """ServiceAgent 创建完整客户档案正文的输入。

    ``profile`` 使用不含 ``field_evidence`` 的 ``CustomerProfileFacts``。这样限制直接进入
    Tool JSON Schema，模型无法合法提交系统维护字段；执行器随后构造空证据的
    ``CustomerProfile``，再由 ``CustomerProfileMemoryModule`` 统一生成初始证据。若这里只
    靠 Prompt 约束，Provider 仍会向模型展示 ``field_evidence``，同一冲突会随机复现。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)
    profile: CustomerProfileFacts


class ReadCustomerProfileInput(BaseModel):
    """ServiceAgent 读取客户档案的输入。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    customer_id: str = Field(min_length=1)


class ReadCustomerProfileOutput(BaseModel):
    """明确区分“成功读取”和“当前 owner 下不存在”。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    found: bool
    record: CustomerProfileRecord | None = None

    @model_validator(mode="after")
    def validate_found(self) -> ReadCustomerProfileOutput:
        if self.found != (self.record is not None):
            raise ValueError("found must match whether record is present")
        return self


class UpdateCustomerProfileInput(BaseModel):
    """ServiceAgent 只提交完整业务正文，版本和来源由服务端读取并绑定。

    ``expected_version``、``source``、``reason`` 和 ``field_evidence`` 都不是模型事实。
    旧输入把这些字段交给 ServiceAgent 后，模型既要复制系统状态，又能把自己补全的内容
    声称为 ``user_explicit``。当前合同按断代方案删除这些字段：Handler 紧邻写入前读取
    最新档案，保留系统证据，并把模型生成的完整新文档统一暂存为 Draft。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)
    customer_id: str = Field(min_length=1)
    profile: CustomerProfileFacts

    @model_validator(mode="after")
    def validate_customer_identity(self) -> UpdateCustomerProfileInput:
        if self.profile.customer_id != self.customer_id:
            raise ValueError("profile.customer_id must match customer_id")
        return self


class DeleteCustomerProfileInput(BaseModel):
    """ServiceAgent 请求逻辑删除整份档案的输入。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    customer_id: str = Field(min_length=1)


class DecideCustomerProfileDraftInput(BaseModel):
    """提交或放弃一项客户档案草稿所需的精确定位字段。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    customer_id: str = Field(min_length=1)
    draft_id: str = Field(min_length=1)
    expected_revision: int = Field(ge=1)


def _customer_profile_subject_resolver(
    context: ServiceCapabilitySubjectContext,
) -> str:
    """从每项客户档案业务输入中确定唯一 ``customer_id``。

    该函数只接收已经通过当前 Capability ``input_model`` 的规范化字典。它不读取
    ``ServiceFocus``，也不从用户自然语言二次猜测客户，因此 00001 的完整草稿不可能因为
    当前焦点仍是 00003 而被重新解释为 00003。若新增 Capability 却没有在这里明确声明
    主体路径，启动后的第一次调用会直接暴露代码缺口，而不会退回不安全的焦点选择。
    """

    capability_id = context.definition.capability_id
    if capability_id == _CREATE_CAPABILITY_ID:
        command = CreateCustomerProfileInput.model_validate(context.capability_input)
        return command.profile.customer_id
    if capability_id == _READ_CAPABILITY_ID:
        command = ReadCustomerProfileInput.model_validate(context.capability_input)
        return command.customer_id
    if capability_id == _UPDATE_CAPABILITY_ID:
        command = UpdateCustomerProfileInput.model_validate(context.capability_input)
        return command.customer_id
    if capability_id == _DELETE_CAPABILITY_ID:
        command = DeleteCustomerProfileInput.model_validate(context.capability_input)
        return command.customer_id
    if capability_id in {
        _COMMIT_DRAFT_CAPABILITY_ID,
        _DISCARD_DRAFT_CAPABILITY_ID,
    }:
        command = DecideCustomerProfileDraftInput.model_validate(
            context.capability_input
        )
        return command.customer_id
    raise RuntimeError(
        f"customer profile subject resolver does not support capability {capability_id}"
    )


def _customer_profile_target_state_fingerprint(
    context: ServiceCapabilityTargetContext,
) -> str:
    """为客户档案目标选择生成取得租约后可复核的稳定状态摘要。"""

    payload = {
        "resolved_subject_id": context.resolved_subject_id,
        "selected_invocation_id": (
            context.selected_invocation.id
            if context.selected_invocation is not None
            else None
        ),
        "reply_to_continuation": (
            context.request.reply_to_continuation.model_dump(mode="json")
            if context.request.reply_to_continuation is not None
            else None
        ),
        "invocations": sorted(
            (
                item.id,
                item.subject_id,
                item.status.value,
                item.revision,
            )
            for item in context.invocations
        ),
        "runs": sorted(
            (
                item.id,
                item.invocation_id,
                item.subject_id,
                item.status.value,
                item.revision,
            )
            for item in context.recent_runs
        ),
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return sha256(encoded).hexdigest()


def _customer_profile_target_candidate(
    invocation: ServiceInvocation,
    *,
    recent_runs: tuple[ServiceCapabilityRun, ...],
) -> ServiceCapabilityTargetCandidate:
    """把一个同主体活动实例投影成不含客户档案正文的选择候选。"""

    latest_run = next(
        (item for item in recent_runs if item.invocation_id == invocation.id),
        None,
    )
    return ServiceCapabilityTargetCandidate(
        invocation_id=invocation.id,
        run_id=latest_run.id if latest_run is not None else None,
        subject_id=invocation.subject_id,
        run_status=(
            latest_run.status.value
            if latest_run is not None
            else invocation.status.value
        ),
    )


def _customer_profile_target_policy(
    context: ServiceCapabilityTargetContext,
) -> TargetPolicyDecision:
    """按已校验 ``customer_id`` 确定客户档案 ServiceInvocation。

    这项策略把“理解用户要执行哪种档案操作”和“决定操作属于哪个持久化实例”分开：
    ``ServiceAgent`` 只选择 Capability 并生成强类型业务参数；本策略只相信
    ``resolved_subject_id``、受控 Continuation 和 Repository 快照。旧焦点属于另一位客户时
    会被忽略；同主体没有活动实例时创建新实例；同主体有多个活动实例且没有明确线索时必须
    让用户选择。没有本策略，模型即使正确生成 00001 的档案，也可能把它交给绑定 00003 的
    旧实例，并直到 Handler 已开始后才失败。
    """

    customer_id = context.resolved_subject_id
    fingerprint = _customer_profile_target_state_fingerprint(context)
    if customer_id is None:
        return TargetRejectedDecision(
            reason_code=TargetReasonCode.MISSING_SUBJECT,
            state_fingerprint=fingerprint,
            public_message="客户档案操作缺少可以确定的客户 ID，未执行业务操作。",
            operator_summary=(
                "customer profile subject_resolver returned no resolved_subject_id"
            ),
            allowed_next_actions=("补充客户 ID 后重新提交",),
        )

    active_invocations = tuple(
        item
        for item in context.invocations
        if item.service_id == context.service_definition.service_id
        and item.service_version == context.service_definition.version
        and item.subject_id == customer_id
        and item.status
        in {
            ServiceInvocationStatus.READY,
            ServiceInvocationStatus.ROUTING,
            ServiceInvocationStatus.ACTIVE,
            ServiceInvocationStatus.WAITING_INTERACTION,
        }
    )

    continuation = context.request.reply_to_continuation
    if (
        isinstance(continuation, ServiceInteractionContinuation)
        and continuation.service_invocation_id is not None
    ):
        continued_invocation = next(
            (
                item
                for item in context.invocations
                if item.id == continuation.service_invocation_id
            ),
            None,
        )
        if (
            continued_invocation is None
            or continued_invocation.subject_id != customer_id
        ):
            return TargetRejectedDecision(
                reason_code=(TargetReasonCode.CAPABILITY_SUBJECT_INVOCATION_MISMATCH),
                state_fingerprint=fingerprint,
                public_message=(
                    "本轮正在回答的服务交互与当前客户档案参数不属于同一客户，"
                    "系统已在执行前拒绝。"
                ),
                operator_summary=(
                    "ServiceInteractionContinuation.service_invocation_id does not "
                    "belong to resolved customer_id"
                ),
                allowed_next_actions=("重新展示目标客户的待确认内容",),
            )
        return ResolvedTargetDecision(
            target=ServiceCapabilityTarget(
                subject_id=customer_id,
                invocation_id=continued_invocation.id,
            ),
            reason_code=TargetReasonCode.UNIQUE_ACTIVE_RUN,
            state_fingerprint=fingerprint,
            invocation_revision=continued_invocation.revision,
        )

    selected = context.selected_invocation
    if selected is not None and any(
        item.id == selected.id for item in active_invocations
    ):
        return ResolvedTargetDecision(
            target=ServiceCapabilityTarget(
                subject_id=customer_id,
                invocation_id=selected.id,
            ),
            reason_code=TargetReasonCode.UNIQUE_ACTIVE_RUN,
            state_fingerprint=fingerprint,
            invocation_revision=selected.revision,
        )

    if len(active_invocations) == 1:
        invocation = active_invocations[0]
        return ResolvedTargetDecision(
            target=ServiceCapabilityTarget(
                subject_id=customer_id,
                invocation_id=invocation.id,
            ),
            reason_code=TargetReasonCode.UNIQUE_ACTIVE_RUN,
            state_fingerprint=fingerprint,
            invocation_revision=invocation.revision,
        )
    if not active_invocations:
        return ResolvedTargetDecision(
            target=ServiceCapabilityTarget(
                subject_id=customer_id,
                start_new_invocation=True,
            ),
            reason_code=TargetReasonCode.NEW_INVOCATION_REQUIRED,
            state_fingerprint=fingerprint,
        )

    return TargetSelectionDecision(
        reason_code=TargetReasonCode.USER_SELECTION_REQUIRED,
        state_fingerprint=fingerprint,
        prompt=(
            f"客户 {customer_id} 当前有多个仍在进行的客户档案服务实例。"
            "请选择本次操作要继续哪一个实例。"
        ),
        candidates=tuple(
            _customer_profile_target_candidate(
                item,
                recent_runs=context.recent_runs,
            )
            for item in active_invocations
        ),
    )


def _profile_draft_confirmation_prompt(draft: CustomerProfileDraftView) -> str:
    """从已持久化 Draft revision 渲染完整审核内容。

    Prompt 只是展示；真正提交仍会按 ``draft_id + revision`` 读取 Repository。这样用户
    要求修改后，旧 Confirmation 不会悄悄指向新正文，新 revision 会得到一张新确认。
    """

    rendered = json.dumps(
        draft.profile.model_dump(mode="json"),
        ensure_ascii=False,
        indent=2,
        default=str,
    )
    return (
        f"请审核下面这份客户档案草稿（草稿 {draft.draft_id}，"
        f"版本 {draft.revision}）。\n\n"
        f"{rendered}\n\n"
        "如果内容完整且正确，请明确回复“接受”；如果有任何字段不准确，请直接说明要"
        "修改的字段和值。只有接受当前版本后，这份草稿才会写入正式客户档案。"
    )


def _delete_profile_confirmation_prompt(
    context: ServiceCapabilityConfirmationContext,
) -> str:
    """明确展示逻辑删除的客户 ID 和不可恢复语义。"""

    customer_id = str(context.capability_input.get("customer_id") or "")
    return (
        f"即将逻辑删除客户 {customer_id} 的整份客户档案。删除后普通读取和新任务快照"
        "将不再返回该文档；历史 revision 和最后快照仍用于审计，本操作不提供恢复入口。"
        "请明确确认是否继续。"
    )


def _user_context(context: ServiceCapabilityContext) -> CustomerProfileWriteContext:
    """从可信服务请求构造普通客户档案办理上下文。"""

    return CustomerProfileWriteContext(
        owner_id=context.request.owner_id,
        purpose=CustomerProfileWritePurpose.USER_SERVICE,
        thread_id=context.request.thread_id,
    )


def _ensure_invocation_customer(
    context: ServiceCapabilityContext,
    customer_id: str,
) -> None:
    """Handler 边界保留的最后一道客户身份断言。

    正常情况下，``subject_resolver``、``TargetPolicy`` 和 Runtime 的多道屏障已经保证
    ``ServiceInvocation``、``ServiceCapabilityRun`` 与业务输入完全一致。本函数不再承担
    正常路由，也不能通过修改实例主体来“修好”不一致；它只负责在前面代码以后被错误改动时
    立刻暴露完整身份，避免领域写入继续发生。
    """

    invocation_subject = context.invocation.subject_id
    run_subject = context.run.subject_id
    if invocation_subject != customer_id or run_subject != customer_id:
        raise RuntimeError(
            "customer profile handler subject invariant failed: "
            f"customer_id={customer_id!r}, "
            f"invocation_id={context.invocation.id!r}, "
            f"invocation_subject_id={invocation_subject!r}, "
            f"run_id={context.run.id!r}, run_subject_id={run_subject!r}"
        )


def build_customer_profile_service_registration(service: CustomerProfileService):
    """把客户档案文档级操作注册为一个纯操作型垂直服务。

    本服务没有 Primary Workflow。``ServiceAgent`` 可以在同一次请求中先读取完整档案，
    再根据用户明确修改提交整份新档案；删除由服务运行时统一创建一次性人工确认，
    Handler 只有在确认记录与完整参数完全匹配后才会执行。
    """

    async def no_active_draft_during_continuation(
        context: ServiceAvailabilityContext,
    ) -> bool:
        """用户正在回答 Draft 确认时，隐藏会绕开 Draft 的普通能力。

        普通新请求仍可读取正式档案；只有可信 ``ServiceInteractionContinuation`` 已经把
        本轮绑定到当前实例、且该实例确实存在活动 Draft 时，create/read/delete 才会被
        隐藏。这样旧 Confirmation 被拒绝后，``ServiceAgent`` 只能修订或放弃 Draft，不能
        再次读取尚不存在的正式 CREATE 文档。

        判断基于持久化 Draft 和受控 Continuation，而不是对用户自然语言做关键词匹配。
        如果没有这道 availability，Prompt 即使写明“有 Draft 不要 read”，模型仍能合法
        选择 read，并用 ``found=false`` 错误结束本轮。
        """

        invocation = context.invocation
        continuation = context.request.reply_to_continuation
        if (
            invocation is None
            or invocation.subject_id is None
            or not isinstance(continuation, ServiceInteractionContinuation)
            or continuation.service_invocation_id != invocation.id
        ):
            return True
        draft = await service.read_active_profile_draft(
            owner_id=context.request.owner_id,
            customer_id=invocation.subject_id,
            draft_scope_id=invocation.id,
        )
        return draft is None

    async def active_draft_required(context: ServiceAvailabilityContext) -> bool:
        """只在真实实例存在活动 Draft 时展示 commit-draft/discard-draft。"""

        invocation = context.invocation
        if invocation is None or invocation.subject_id is None:
            return False
        draft = await service.read_active_profile_draft(
            owner_id=context.request.owner_id,
            customer_id=invocation.subject_id,
            draft_scope_id=invocation.id,
        )
        return draft is not None

    create_definition = ServiceCapabilityDefinition(
        capability_id=_CREATE_CAPABILITY_ID,
        version=_CAPABILITY_VERSION,
        description=(
            "创建并持久化完整客户档案 Draft。profile 只填写客户业务字段，不包含 "
            "field_evidence；完成后 Runtime 会创建绑定 draft_id 和 revision 的 Confirmation"
        ),
        input_model=CreateCustomerProfileInput,
        output_model=CustomerProfileDraftView,
        executor_kind=CapabilityExecutorKind.HANDLER,
        exposure=CapabilityExposure.AGENT_AND_INTERNAL,
        side_effect=SideEffectLevel.WRITE,
        concurrency=CapabilityConcurrencyMode.SERIALIZED,
        requires_subject=True,
        subject_resolver=_CUSTOMER_PROFILE_SUBJECT_RESOLVER,
        target_policy=_CUSTOMER_PROFILE_TARGET_POLICY,
        model_selects_target=False,
        availability_rule=_NO_ACTIVE_DRAFT_AVAILABILITY,
        completion_policy=CapabilityCompletionPolicy.RETURN_IMMEDIATELY,
    )
    read_definition = ServiceCapabilityDefinition(
        capability_id=_READ_CAPABILITY_ID,
        version=_CAPABILITY_VERSION,
        description=(
            "只读取当前 owner 下已经提交的正式客户档案和乐观锁版本。用户正在修改待确认 "
            "Draft 时不得调用；CREATE Draft 尚未提交时返回 found=false 是正常现象，不能据此"
            "结束草稿修改请求"
        ),
        input_model=ReadCustomerProfileInput,
        output_model=ReadCustomerProfileOutput,
        executor_kind=CapabilityExecutorKind.HANDLER,
        exposure=CapabilityExposure.AGENT_AND_INTERNAL,
        side_effect=SideEffectLevel.READ,
        concurrency=CapabilityConcurrencyMode.PARALLEL_READ,
        requires_subject=True,
        subject_resolver=_CUSTOMER_PROFILE_SUBJECT_RESOLVER,
        target_policy=_CUSTOMER_PROFILE_TARGET_POLICY,
        model_selects_target=False,
        availability_rule=_NO_ACTIVE_DRAFT_AVAILABILITY,
        completion_policy=(CapabilityCompletionPolicy.CONTINUE_UNTIL_EXPLICIT_FINISH),
    )
    update_definition = ServiceCapabilityDefinition(
        capability_id=_UPDATE_CAPABILITY_ID,
        version=_CAPABILITY_VERSION,
        description=(
            "修订当前 ServiceInvocation 的活动 Draft。用户拒绝旧 Draft Confirmation 并"
            "提出字段修改后必须调用本能力；未提交草稿存在时绝不读取正式档案覆盖它。只有"
            "没有活动 Draft 时，Handler 才从正式档案建立 UPDATE Draft"
        ),
        input_model=UpdateCustomerProfileInput,
        output_model=CustomerProfileDraftView,
        executor_kind=CapabilityExecutorKind.HANDLER,
        exposure=CapabilityExposure.AGENT_AND_INTERNAL,
        side_effect=SideEffectLevel.WRITE,
        concurrency=CapabilityConcurrencyMode.SERIALIZED,
        requires_subject=True,
        subject_resolver=_CUSTOMER_PROFILE_SUBJECT_RESOLVER,
        target_policy=_CUSTOMER_PROFILE_TARGET_POLICY,
        model_selects_target=False,
        completion_policy=CapabilityCompletionPolicy.RETURN_IMMEDIATELY,
    )
    delete_definition = ServiceCapabilityDefinition(
        capability_id=_DELETE_CAPABILITY_ID,
        version=_CAPABILITY_VERSION,
        description=(
            "逻辑删除指定客户的整份档案并保留审计记录；当前版本由 Handler 在确认后读取"
        ),
        input_model=DeleteCustomerProfileInput,
        output_model=DeletedSubjectMemoryDocument,
        executor_kind=CapabilityExecutorKind.HANDLER,
        exposure=CapabilityExposure.AGENT_AND_INTERNAL,
        side_effect=SideEffectLevel.WRITE,
        concurrency=CapabilityConcurrencyMode.SERIALIZED,
        requires_confirmation=True,
        requires_subject=True,
        subject_resolver=_CUSTOMER_PROFILE_SUBJECT_RESOLVER,
        target_policy=_CUSTOMER_PROFILE_TARGET_POLICY,
        model_selects_target=False,
        availability_rule=_NO_ACTIVE_DRAFT_AVAILABILITY,
        completion_policy=CapabilityCompletionPolicy.RETURN_IMMEDIATELY,
    )
    commit_definition = ServiceCapabilityDefinition(
        capability_id=_COMMIT_DRAFT_CAPABILITY_ID,
        version=_CAPABILITY_VERSION,
        description=(
            "只提交用户已经确认的精确客户档案 Draft revision；未批准或已经拒绝的旧 "
            "Confirmation 不得调用。CREATE 创建正式档案，UPDATE 按 "
            "base_document_version 乐观锁更新正式档案"
        ),
        input_model=DecideCustomerProfileDraftInput,
        output_model=CustomerProfileRecord,
        executor_kind=CapabilityExecutorKind.HANDLER,
        exposure=CapabilityExposure.AGENT_AND_INTERNAL,
        side_effect=SideEffectLevel.WRITE,
        concurrency=CapabilityConcurrencyMode.SERIALIZED,
        requires_confirmation=True,
        requires_subject=True,
        subject_resolver=_CUSTOMER_PROFILE_SUBJECT_RESOLVER,
        target_policy=_CUSTOMER_PROFILE_TARGET_POLICY,
        model_selects_target=False,
        can_create_invocation=False,
        availability_rule=_ACTIVE_DRAFT_AVAILABILITY,
        completion_policy=CapabilityCompletionPolicy.RETURN_IMMEDIATELY,
    )
    discard_definition = ServiceCapabilityDefinition(
        capability_id=_DISCARD_DRAFT_CAPABILITY_ID,
        version=_CAPABILITY_VERSION,
        description=(
            "只有用户明确放弃整份办理时才关闭活动 Draft，不修改正式客户档案；用户只是"
            "要求改字段时应调用 update，不能使用本能力"
        ),
        input_model=DecideCustomerProfileDraftInput,
        output_model=CustomerProfileDraftView,
        executor_kind=CapabilityExecutorKind.HANDLER,
        exposure=CapabilityExposure.AGENT_AND_INTERNAL,
        side_effect=SideEffectLevel.WRITE,
        concurrency=CapabilityConcurrencyMode.SERIALIZED,
        requires_subject=True,
        subject_resolver=_CUSTOMER_PROFILE_SUBJECT_RESOLVER,
        target_policy=_CUSTOMER_PROFILE_TARGET_POLICY,
        model_selects_target=False,
        can_create_invocation=False,
        availability_rule=_ACTIVE_DRAFT_AVAILABILITY,
        completion_policy=CapabilityCompletionPolicy.RETURN_IMMEDIATELY,
    )

    definition = VerticalServiceDefinition(
        service_id=INSURANCE_CUSTOMER_PROFILE_SERVICE_ID,
        version=INSURANCE_CUSTOMER_PROFILE_SERVICE_VERSION,
        description=(
            "创建、读取、整文档更新、逻辑删除客户档案，并管理可多轮修订的持久化 Draft。"
            "Lead Agent 只需进入本服务，不需要判断具体文档操作。"
        ),
        exposure=ServiceExposure.LEAD_AND_INTERNAL,
        agent=ServiceAgentDefinition(
            model_name=None,
            prompt_version="insurance-customer-profile-service-agent-v9",
            system_prompt=(
                "你是客户档案服务内部的 ServiceAgent，只能操作当前服务列出的完整文档能力。"
                "Lead Agent 已经把用户原话完整交给你。Runtime 如果只向你提供 "
                "service_resolve_interaction，说明本轮正在回答一个由可信 Continuation 唯一"
                "定位的待答项；你必须先按用户原话解决它，不能尝试普通业务能力。对于 Draft "
                "Confirmation：用户明确接受当前版本时 approved=true；用户要求修改任意字段"
                "或放弃当前版本时 approved=false。旧 Interaction 成功解决后，Runtime 才会"
                "重新提供当前状态真正允许的 Tool。随后判断用户要创建、读取、更新、删除，"
                "还是提交/放弃 Draft；不确定时调用 service_request_user_input。调用 "
                "Capability Tool 时，业务对象必须完整放在 capability_input，选择理由只填写"
                "根字段 selection_reason；不得把 selection_reason 复制进业务对象。create 的 "
                "profile 只提交客户业务正文，Schema 不包含 field_evidence，绝不能自行增加"
                "该字段；初始 field_evidence 由系统持久化边界生成。create 产生的完整草稿会"
                "先持久化为 Draft 并展示给用户确认，确认前绝不会写入正式档案。update 也"
                "只提交完整业务正文。当前实例有活动 Draft 时必须直接修订该 Draft，严禁先"
                "调用 read；正式档案不存在不会阻止 CREATE Draft 继续修订。只有没有活动 "
                "Draft、并且上下文没有完整最新正式档案时，才先调用 read，随后提交完整 "
                "UPDATE Draft。不要"
                "填写 expected_version、source、reason 或 field_evidence，Handler 会读取"
                "保留系统证据并形成新 Draft revision。未被用户要求修改的业务字段必须"
                "保持 read 结果不变，不得构造 JSON Pointer Patch。不得把保障分析结论自动"
                "写回档案，不得编造 customer_id、draft_id 或 revision。用户回复“接受”后，"
                "Runtime 只会保留旧 Confirmation 指向的 commit-draft；必须严格使用其中的 "
                "draft_id 和 expected_revision。用户提出字段修改时，旧 revision 的 "
                "Confirmation 解决为拒绝后必须调用 update；此时不能用 read 返回的 "
                "found=false 调用 service_finish。只有明确说放弃整份草稿时才调用 "
                "discard-draft。公共 "
                "Capability Tool 不会"
                "向你展示 invocation_id、run_id、confirmation_interaction_id 或 "
                "start_new_invocation；这些目标由 Runtime 根据已校验 customer_id、可信 "
                "Continuation 和持久化状态确定，不得在参数里自行增加。删除必须经过系统返回"
                "的 CONFIRMATION，不能替用户批准。"
                "读取后若还要更新，请继续调用 update；若读取已经满足请求，必须调用 "
                "service_finish 并引用最后一个真实 Tool Call。无需执行任何能力时使用 "
                "service_no_action。普通说明文字不能作为成功或结束结论。"
            ),
            max_model_rounds=6,
            max_tool_calls=8,
            max_recent_runs=20,
            timeout_seconds=120,
            strict_tool_schema=False,
        ),
        capabilities=(
            create_definition,
            read_definition,
            update_definition,
            delete_definition,
            commit_definition,
            discard_definition,
        ),
    )

    async def execute_create(
        context: ServiceCapabilityContext,
    ) -> ServiceCapabilityExecutionResult:
        command = CreateCustomerProfileInput.model_validate(context.input_data)
        customer_id = command.profile.customer_id
        _ensure_invocation_customer(context, customer_id)
        # create Tool 只接收 ``CustomerProfileFacts``，这里显式补成空证据的领域文档。
        # ``CustomerProfileMemoryModule`` 会在 Draft 落盘前生成系统维护的 field_evidence；
        # 正式档案此时仍不存在，只有后续 commit-draft 消费精确 Confirmation 后才会创建。
        profile = CustomerProfile.model_validate(
            command.profile.model_dump(mode="python")
        )
        existing_draft = await service.read_active_profile_draft(
            owner_id=context.request.owner_id,
            customer_id=customer_id,
            draft_scope_id=context.invocation.id,
        )
        reason = (
            "ServiceAgent 根据本轮用户请求生成完整客户档案创建草稿："
            + context.request.user_request
        )
        if existing_draft is None:
            result = await service.create_profile_draft(
                owner_id=context.request.owner_id,
                profile=profile,
                draft_scope_id=context.invocation.id,
                context=_user_context(context),
                reason=reason,
            )
        else:
            # Follow-up Interaction 创建失败等极少数中断场景中，Draft 可能已经成功落盘。
            # 同一 ServiceInvocation 再次执行 create 时不能另建第二份草稿：正文相同就复用
            # 当前 revision；正文不同则把它当作该 CREATE Draft 的一次明确修订。
            existing_facts = CustomerProfileFacts.model_validate(
                existing_draft.profile.model_dump(mode="python")
            )
            if existing_facts == command.profile:
                result = existing_draft
            else:
                profile = profile.model_copy(
                    update={"field_evidence": existing_draft.profile.field_evidence}
                )
                result = await service.replace_profile_draft(
                    existing_draft.draft_id,
                    owner_id=context.request.owner_id,
                    customer_id=customer_id,
                    expected_revision=existing_draft.revision,
                    profile=profile,
                    context=_user_context(context),
                    reason=reason,
                )
        deferred_input = DecideCustomerProfileDraftInput(
            customer_id=customer_id,
            draft_id=result.draft_id,
            expected_revision=result.revision,
        )
        return ServiceCapabilityExecutionResult(
            status=CapabilityRunStatus.COMPLETED,
            output_data=result.model_dump(mode="json"),
            subject_id=customer_id,
            follow_up_confirmation=ServiceCapabilityFollowUpConfirmation(
                deferred_capability_id=_COMMIT_DRAFT_CAPABILITY_ID,
                deferred_capability_version=_CAPABILITY_VERSION,
                deferred_capability_input=deferred_input.model_dump(mode="json"),
                prompt=_profile_draft_confirmation_prompt(result),
                reason=(
                    "客户档案 Draft 已持久化；只有用户批准这一精确 revision 后，"
                    "commit-draft 才能写入正式档案"
                ),
            ),
            user_message="客户档案草稿已经保存，正在等待用户审核。",
        )

    async def execute_read(
        context: ServiceCapabilityContext,
    ) -> ServiceCapabilityExecutionResult:
        command = ReadCustomerProfileInput.model_validate(context.input_data)
        _ensure_invocation_customer(context, command.customer_id)
        record = await service.read_profile(
            owner_id=context.request.owner_id,
            customer_id=command.customer_id,
        )
        output = ReadCustomerProfileOutput(
            found=record is not None,
            record=record,
        )
        return ServiceCapabilityExecutionResult(
            status=CapabilityRunStatus.COMPLETED,
            output_data=output.model_dump(mode="json"),
            subject_id=command.customer_id,
            user_message=(
                "已读取完整客户档案和当前版本。"
                if record is not None
                else "当前账号下没有找到该客户档案。"
            ),
        )

    async def execute_update(
        context: ServiceCapabilityContext,
    ) -> ServiceCapabilityExecutionResult:
        command = UpdateCustomerProfileInput.model_validate(context.input_data)
        _ensure_invocation_customer(context, command.customer_id)
        current_draft = await service.read_active_profile_draft(
            owner_id=context.request.owner_id,
            customer_id=command.customer_id,
            draft_scope_id=context.invocation.id,
        )
        if current_draft is None:
            # 只有确实没有活动草稿时才读取正式档案建立 UPDATE Draft。创建流程尚未提交时
            # 正式档案不存在，但活动 CREATE Draft 已经命中上面的分支，不会错误读库。
            current_draft = await service.create_update_profile_draft_from_document(
                owner_id=context.request.owner_id,
                customer_id=command.customer_id,
                draft_scope_id=context.invocation.id,
                context=_user_context(context),
                reason="用户明确要求修改正式客户档案，建立 UPDATE Draft",
            )
        # ServiceAgent 只提交业务正文。field_evidence 从当前 Draft 保留，领域 Module 再根据
        # 完整旧/新文档差异更新证据；模型不能直接维护系统字段。
        profile = CustomerProfile.model_validate(
            {
                **command.profile.model_dump(mode="python"),
                "field_evidence": current_draft.profile.field_evidence,
            }
        )
        result = await service.replace_profile_draft(
            current_draft.draft_id,
            owner_id=context.request.owner_id,
            customer_id=command.customer_id,
            expected_revision=current_draft.revision,
            profile=profile,
            context=_user_context(context),
            reason=(
                "ServiceAgent 根据本轮用户请求生成完整客户档案更新草稿："
                + context.request.user_request
            ),
        )
        deferred_input = DecideCustomerProfileDraftInput(
            customer_id=command.customer_id,
            draft_id=result.draft_id,
            expected_revision=result.revision,
        )
        return ServiceCapabilityExecutionResult(
            status=CapabilityRunStatus.COMPLETED,
            output_data=result.model_dump(mode="json"),
            subject_id=command.customer_id,
            follow_up_confirmation=ServiceCapabilityFollowUpConfirmation(
                deferred_capability_id=_COMMIT_DRAFT_CAPABILITY_ID,
                deferred_capability_version=_CAPABILITY_VERSION,
                deferred_capability_input=deferred_input.model_dump(mode="json"),
                prompt=_profile_draft_confirmation_prompt(result),
                reason=(
                    "客户档案 Draft 已生成新 revision；旧确认不能批准新正文，"
                    "需要用户审核当前精确 revision"
                ),
            ),
            user_message="客户档案草稿已经更新，正在等待用户审核当前版本。",
        )

    async def execute_delete(
        context: ServiceCapabilityContext,
    ) -> ServiceCapabilityExecutionResult:
        command = DeleteCustomerProfileInput.model_validate(context.input_data)
        _ensure_invocation_customer(context, command.customer_id)
        current = await service.read_profile(
            owner_id=context.request.owner_id,
            customer_id=command.customer_id,
        )
        if current is None:
            raise KeyError(f"customer profile not found: {command.customer_id}")
        result = await service.delete_profile(
            owner_id=context.request.owner_id,
            customer_id=command.customer_id,
            expected_version=current.version,
            context=_user_context(context),
            reason="用户已通过受控 Confirmation 确认逻辑删除整份客户档案",
        )
        return ServiceCapabilityExecutionResult(
            status=CapabilityRunStatus.COMPLETED,
            output_data=result.model_dump(mode="json"),
            subject_id=command.customer_id,
            complete_invocation=True,
            user_message="客户档案已经逻辑删除，正式读取将不再返回该文档。",
        )

    async def execute_commit(
        context: ServiceCapabilityContext,
    ) -> ServiceCapabilityExecutionResult:
        command = DecideCustomerProfileDraftInput.model_validate(context.input_data)
        _ensure_invocation_customer(context, command.customer_id)
        result = await service.commit_profile_draft(
            command.draft_id,
            owner_id=context.request.owner_id,
            customer_id=command.customer_id,
            expected_revision=command.expected_revision,
            context=_user_context(context),
        )
        return ServiceCapabilityExecutionResult(
            status=CapabilityRunStatus.COMPLETED,
            output_data=result.model_dump(mode="json"),
            subject_id=command.customer_id,
            complete_invocation=True,
            user_message="客户档案草稿已提交，正式客户档案已经形成新版本。",
        )

    async def execute_discard(
        context: ServiceCapabilityContext,
    ) -> ServiceCapabilityExecutionResult:
        command = DecideCustomerProfileDraftInput.model_validate(context.input_data)
        _ensure_invocation_customer(context, command.customer_id)
        result = await service.discard_profile_draft(
            command.draft_id,
            owner_id=context.request.owner_id,
            customer_id=command.customer_id,
            expected_revision=command.expected_revision,
            context=_user_context(context),
        )
        return ServiceCapabilityExecutionResult(
            status=CapabilityRunStatus.COMPLETED,
            output_data=result.model_dump(mode="json"),
            subject_id=command.customer_id,
            complete_invocation=True,
            user_message="客户档案草稿已放弃，正式客户档案没有改变。",
        )

    return service_registration(
        definition,
        bind_service_capability(
            create_definition,
            execute_create,
            availability=no_active_draft_during_continuation,
            subject_resolver=_customer_profile_subject_resolver,
            target_policy=_customer_profile_target_policy,
        ),
        bind_service_capability(
            read_definition,
            execute_read,
            availability=no_active_draft_during_continuation,
            subject_resolver=_customer_profile_subject_resolver,
            target_policy=_customer_profile_target_policy,
        ),
        bind_service_capability(
            update_definition,
            execute_update,
            subject_resolver=_customer_profile_subject_resolver,
            target_policy=_customer_profile_target_policy,
        ),
        bind_service_capability(
            delete_definition,
            execute_delete,
            availability=no_active_draft_during_continuation,
            subject_resolver=_customer_profile_subject_resolver,
            target_policy=_customer_profile_target_policy,
            confirmation_prompt_builder=_delete_profile_confirmation_prompt,
        ),
        bind_service_capability(
            commit_definition,
            execute_commit,
            availability=active_draft_required,
            subject_resolver=_customer_profile_subject_resolver,
            target_policy=_customer_profile_target_policy,
        ),
        bind_service_capability(
            discard_definition,
            execute_discard,
            availability=active_draft_required,
            subject_resolver=_customer_profile_subject_resolver,
            target_policy=_customer_profile_target_policy,
        ),
    )


__all__ = [
    "ActiveCustomerProfileReview",
    "AllowCustomerProfileWritePolicy",
    "CustomerProfileReader",
    "CustomerProfileRecord",
    "CustomerProfileService",
    "CustomerProfileStore",
    "CustomerProfileDraftView",
    "CustomerProfileWriteBlockedError",
    "CustomerProfileWriteContext",
    "CustomerProfileWriteOperation",
    "CustomerProfileWritePolicy",
    "CustomerProfileWritePurpose",
    "CustomerProfileWriter",
    "INSURANCE_CUSTOMER_PROFILE_SERVICE_ID",
    "INSURANCE_CUSTOMER_PROFILE_SERVICE_VERSION",
    "build_customer_profile_service_registration",
]
