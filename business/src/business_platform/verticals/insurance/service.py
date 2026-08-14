"""协调可插拔主体记忆模块、外部数据适配器与保障检视工作流。

本模块是保险领域的应用层编排边界：``InsuranceService`` 在启动时接收零个、一个或
任意多个 ``SubjectMemoryModule``，用 ``SubjectMemoryCatalog`` 冻结模块集合，再把目录
一次性交给 ``WorkflowTaskService``。公共任务记忆组件会在根任务绑定客户后自动读取
全部模块并随 ``TaskInstance`` 持久化；本服务不再遍历模块或把系统记忆塞进业务输入。

``InsuranceService`` 不负责 HTTP 身份解析、模型 Tool 参数处理或具体记忆的写入校验；
这些职责分别留在宿主集成层、工作流 Agent 和各 ``SubjectMemoryModule`` 中。若没有
这一编排边界，HTTP Route、Agent Tool 和后台任务就必须各自聚合模块，容易产生不同
入口向 LLM 暴露不同记忆集合的错误。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from business_platform.subject_memory import (
    MemoryUpdateSource,
    SubjectMemoryCatalog,
    SubjectMemoryModule,
)
from business_platform.verticals.insurance.adapters import (
    CustomerDataAdapter,
    MockCustomerDataAdapter,
)
from business_platform.verticals.insurance.constants import (
    INSURANCE_TASK_DOMAIN,
    INSURANCE_WORKFLOW_NAMESPACE,
    INSURANCE_WORKFLOW_NAMESPACE_DEPENDENCIES,
)
from business_platform.verticals.insurance.coverage_review import (
    COVERAGE_REVIEW_TASK_NAME,
    COVERAGE_REVIEW_TASK_VERSION,
    build_coverage_review_task_registration,
    build_draft_parameters,
)
from business_platform.verticals.insurance.customer_profile_service import (
    ActiveCustomerProfileReview,
    CustomerProfileService,
    CustomerProfileWriteBlockedError,
    CustomerProfileWriteContext,
    CustomerProfileWriteOperation,
    CustomerProfileWritePolicy,
    CustomerProfileWritePurpose,
)
from business_platform.verticals.insurance.models import CoverageNeeds, CustomerProfile
from business_platform.verticals.insurance.plan_recommendation import (
    AnnualPremiumBudget,
    PLAN_RECOMMENDATION_PROFILE_REVIEW_STEP_ID,
    PLAN_RECOMMENDATION_TASK_NAME,
    PLAN_RECOMMENDATION_TASK_VERSION,
    build_plan_recommendation_task_registrations,
)
from business_platform.verticals.insurance.profile import (
    CUSTOMER_PROFILE_MEMORY_TYPE,
    CustomerProfileMemoryModule,
)
from business_platform.workflows import (
    ExternalEffectLedger,
    InteractionKind,
    TaskFocusRepository,
    TaskInstance,
    TaskRepository,
    TaskStatus,
    WorkflowCatalog,
    WorkflowModelFactory,
    WorkflowTaskService,
)


class PlanReviewCustomerProfileWritePolicy(CustomerProfileWritePolicy):
    """保护方案档案 Review 与正式客户档案之间的写入边界。

    ``review-profile-draft`` 中的修改只是任务草稿。只要同一 owner、同一客户还有这类
    Review 等待回答，普通客户档案服务、HTTP 和权威同步都不能直接改正式文档，否则
    用户最终接受草稿时会遇到版本冲突，甚至误以为刚才审核的就是最新档案。

    唯一例外是 ``archive-profile`` 在 Review 已接受后使用
    ``WORKFLOW_REVIEW_COMMIT`` 归档。该例外必须携带真实 ``task_id``，并再次核对任务
    类型、版本和主体。把规则放在领域服务而不是 DeerFlow Tool 中，可以保证非 Tool
    写入也不能绕过它。
    """

    def __init__(self, task_repository: TaskRepository) -> None:
        self._tasks = task_repository

    async def authorize(
        self,
        *,
        operation: CustomerProfileWriteOperation,
        customer_id: str,
        context: CustomerProfileWriteContext,
    ) -> None:
        if context.purpose is CustomerProfileWritePurpose.WORKFLOW_REVIEW_COMMIT:
            if operation is not CustomerProfileWriteOperation.UPDATE:
                raise ValueError(
                    "workflow profile review commit may only update a complete profile"
                )
            if context.task_id is None:
                raise ValueError("workflow profile review commit requires task_id")
            task = await self._tasks.get(
                context.task_id,
                owner_id=context.owner_id,
                task_domain=INSURANCE_TASK_DOMAIN,
            )
            if (
                task is None
                or task.task_name != PLAN_RECOMMENDATION_TASK_NAME
                or task.definition_version != PLAN_RECOMMENDATION_TASK_VERSION
                or task.subject_id != customer_id
            ):
                raise ValueError(
                    "workflow profile review commit does not match the current plan task"
                )
            return

        # 建立、修订或放弃 Draft 都不会改变正式档案，也不会使方案草稿基线失效，因此
        # 即使存在活动 Review 仍可执行。真正 ``COMMIT_DRAFT`` 会产生正式版本，必须与
        # 普通 CREATE/UPDATE/DELETE 一样受保护。
        if operation in {
            CustomerProfileWriteOperation.CREATE_DRAFT,
            CustomerProfileWriteOperation.REVISE_DRAFT,
            CustomerProfileWriteOperation.DISCARD_DRAFT,
        }:
            return

        tasks = await self._tasks.list(
            owner_id=context.owner_id,
            task_domain=INSURANCE_TASK_DOMAIN,
            subject_id=customer_id,
        )
        reviews: list[ActiveCustomerProfileReview] = []
        for task in tasks:
            if (
                task.task_name != PLAN_RECOMMENDATION_TASK_NAME
                or task.definition_version != PLAN_RECOMMENDATION_TASK_VERSION
            ):
                continue
            for interaction in task.pending_interactions:
                if (
                    interaction.kind is not InteractionKind.REVIEW
                    or interaction.step_id != PLAN_RECOMMENDATION_PROFILE_REVIEW_STEP_ID
                    or interaction.review_request is None
                ):
                    continue
                reviews.append(
                    ActiveCustomerProfileReview(
                        task_id=task.id,
                        interaction_id=interaction.id,
                        candidate_revision=(
                            interaction.review_request.candidate_revision
                        ),
                    )
                )
        if reviews:
            reviews.sort(key=lambda item: (item.task_id, item.interaction_id))
            raise CustomerProfileWriteBlockedError(
                customer_id=customer_id,
                reviews=tuple(reviews),
            )


class InsuranceService:
    """供 HTTP Route、Agent Tool 和后台任务使用的保险应用服务。

    所有者解析保留在本类之外，使授权边界清晰且易于测试：每个方法都要求传入
    已认证的所有者 ID，并把它同时传递给客户档案与任务 Repository。

    ``memory_catalog`` 是服务启动时关联的完整记忆能力集合。空目录是合法配置；
    此时保障检视仍会创建任务，并在 ``memory_context.modules`` 中保存空目录。客户档案专用
    调用通过 ``customer_profiles`` 解析可选模块；未关联
    ``CustomerProfileMemoryModule`` 时会得到明确的模块不可用异常，而不会阻止其它
    记忆模块或保障检视本身工作。
    """

    def __init__(
        self,
        *,
        task_repository: TaskRepository,
        task_focus_repository: TaskFocusRepository | None = None,
        effect_ledger: ExternalEffectLedger | None = None,
        memory_modules: Iterable[SubjectMemoryModule] = (),
        workflow_model_factory: WorkflowModelFactory,
        data_adapter: CustomerDataAdapter | None = None,
    ) -> None:
        """装配保险领域服务依赖，并冻结本次进程可见的记忆模块目录。

        Args:
            task_repository:
                工作流任务的主存储，负责按 ``owner_id`` 隔离并创建、读取和以乐观锁
                更新 ``TaskInstance``，使保障检视可以暂停、恢复和跨请求继续执行。生产
                装配入口 ``initialize_insurance_service`` 根据 Gateway 是否提供
                ``session_factory``，传入 ``SqlTaskRepository`` 或
                ``InMemoryTaskRepository``；测试及其它宿主也可以注入自己的实现。该参数
                没有默认值，因为服务不能在调用方不知情时决定任务是否需要持久化。
            task_focus_repository:
                保存“某个所有者在某个会话中当前聚焦哪一个父/子任务”的导航状态；它
                不参与任务 DAG 的执行快照。Gateway 与 ``task_repository`` 使用相同的
                存储模式，传入 ``SqlTaskFocusRepository`` 或
                ``InMemoryTaskFocusRepository``。省略时 ``WorkflowEngine`` 会创建进程
                内实现，适合测试和本地运行，但焦点不会跨进程或重启保留。
            effect_ledger:
                外部副作用台账，记录工作流调用外部服务前的意图、幂等键、服务商结果
                以及待人工补偿状态；台账只保存事实，不会自行执行或重放外部调用。
                Gateway 根据 ``session_factory`` 注入 ``SqlExternalEffectLedger`` 或
                ``InMemoryExternalEffectLedger``。省略时 Engine 使用进程内台账；需要
                重启后对账或多实例协同时，宿主应显式提供持久化实现。
            memory_modules:
                本次服务启动后允许工作流读取的全部主体记忆模块。DeerFlow 集成层通常
                从 ``memory_module_factories`` 构造这些模块；所有模块共享按运行模式
                选择的 ``SqlSubjectMemoryRepository`` 或
                ``InMemorySubjectMemoryRepository``，默认配置会创建客户档案模块。这里
                会用 ``SubjectMemoryCatalog`` 校验 ``memory_type`` 唯一性并冻结集合；
                默认空集合是合法配置，表示工作流收到空的记忆模块快照。
            workflow_model_factory:
                根据每个 ``WorkflowAgentDefinition`` 创建 LangChain
                ``BaseChatModel`` 的宿主工厂。DeerFlow 集成层传入
                ``create_deerflow_workflow_model``，后者再从 DeerFlow 的模型配置和
                定义中的 ``model_name`` 创建模型；测试或其它宿主可以传入确定性模型替身。该
                工厂让每个任务定义拥有独立 Agent、Prompt 与 Tool scope，同时避免
                业务包反向依赖 DeerFlow 的具体模型配置。
            data_adapter:
                外部客户/保险数据源的领域适配器。在已关联客户档案模块时，服务会在
                生成保障检视快照前调用它的 ``fetch_profile``，由适配器负责外部鉴权、
                传输和完整文档映射。真实实现应由接入外部系统的宿主注入；当前 DeerFlow
                启动代码没有注入该参数，因此默认使用不访问网络、只返回 ``None`` 的
                ``MockCustomerDataAdapter``，不会凭空补造客户事实。
        """
        self.memory_catalog = SubjectMemoryCatalog(memory_modules)
        profile_module = self.memory_catalog.get(CUSTOMER_PROFILE_MEMORY_TYPE)
        if profile_module is not None and not isinstance(
            profile_module, CustomerProfileMemoryModule
        ):
            # 保障检视会把该 ``memory_type`` 的 data 恢复为 ``CustomerProfile`` 并交给
            # 确定性 calculator。若允许不兼容模块占用同一类型，错误会延迟到任务执行期，
            # 甚至可能让 Profile Route 与 LLM 对同一份数据采用不同解释。
            raise TypeError(
                "customer profile memory type must use CustomerProfileMemoryModule"
            )
        self._customer_profiles = (
            CustomerProfileService(
                profile_module,
                write_policy=PlanReviewCustomerProfileWritePolicy(task_repository),
            )
            if isinstance(profile_module, CustomerProfileMemoryModule)
            else None
        )
        registrations = [build_coverage_review_task_registration()]
        if self._customer_profiles is not None:
            # 方案推荐必须直接读写真实客户档案，因此只有本次启动确实关联了
            # CustomerProfileMemoryModule 时才注册其 Workflow。零模块部署仍可运行
            # 保障检视，但启动方案推荐会通过 customer_profiles 明确报告模块不可用；
            # 绝不能为了让定义看似存在而临时创建内存 Repository 或使用 mock_data。
            # V9 延续“保额分配→保费试算”的独立 Workflow Convergence 子 Workflow，
            # 并要求主任务和 child 在创建时已经继承同一主体。
            # 两份 TaskRegistration 必须同时加入同一个 WorkflowCatalog：主定义需要解析
            # 子定义，子定义又必须拥有自己隔离的 Skill/Evaluator Registry。这里使用
            # extend 而不是保留旧的单注册包装，避免新代码看似只注册主 DAG、实际在
            # Catalog 装配时才发现子 Workflow 缺失。
            registrations.extend(
                build_plan_recommendation_task_registrations(self._customer_profiles)
            )
        engine = WorkflowCatalog(
            registrations,
            namespace_dependencies=INSURANCE_WORKFLOW_NAMESPACE_DEPENDENCIES,
        ).create_engine(
            task_repository,
            model_factory=workflow_model_factory,
            focus_repository=task_focus_repository,
            effect_ledger=effect_ledger,
        )
        # ``WorkflowTaskService`` 冻结 insurance task_domain，并统一承接领域无关的
        # 查询、交互、焦点和生命周期操作。``InsuranceService`` 只保留保障检视输入
        # 构造、主体记忆刷新与客户档案规则；若继续让本类逐项代理 ``WorkflowEngine``，
        # 后续垂直领域会复制相同方法，并可能在某个入口漏掉 task_domain 条件。
        self.tasks = WorkflowTaskService(
            engine,
            task_domain=INSURANCE_TASK_DOMAIN,
            memory_catalog=self.memory_catalog,
        )
        self._data_adapter = data_adapter or MockCustomerDataAdapter()

    async def start_plan_recommendation(
        self,
        *,
        owner_id: str,
        customer_id: str,
        thread_id: str | None = None,
        coverage_needs: CoverageNeeds | None = None,
        premium_budget: AnnualPremiumBudget | None = None,
        on_task_created: Callable[[TaskInstance], Awaitable[None]] | None = None,
    ) -> TaskInstance:
        """为已存在正式客户档案的主体启动保险方案，并立即推进到档案 Review。

        ``customer_id`` 是创建期身份，不能留空后再由 Workflow 节点补写。本方法处在
        创建 ``TaskInstance`` 之前，会再次按 ``owner_id + customer_id`` 读取正式档案，
        并核对正文身份。TargetPolicy 已经为正常对话做过同样的领域检查；这里的第二次
        读取用于尽量缩小“策略检查通过后、Task 创建前档案被并发删除或替换”的时间窗口。
        如果检查失败，本方法在没有创建 Workflow Task 的情况下抛错，绝不换用旧焦点或
        另一个客户继续。

        ``coverage_needs`` 只在档案字段为空时作为阶段 1 草稿补充；``premium_budget``
        则允许调用方在启动时一并提供阶段 2 输入。两者均会先经过
        ``PlanRecommendationTaskInput`` 校验，不会由本服务直接写表。
        """

        profiles = self.customer_profiles
        normalized_customer_id = customer_id.strip()
        if not normalized_customer_id:
            raise ValueError("insurance plan customer_id must not be empty")
        found = await profiles.read_profile(
            owner_id=owner_id,
            customer_id=normalized_customer_id,
        )
        if found is None:
            raise ValueError(
                "insurance plan requires an accessible formal customer profile"
            )
        if found.profile.customer_id != normalized_customer_id:
            raise ValueError(
                "customer profile identity does not match insurance plan subject"
            )

        input_data: dict[str, Any] = {"customer_id": normalized_customer_id}
        if coverage_needs is not None:
            input_data["coverage_needs"] = coverage_needs.model_dump(mode="json")
        if premium_budget is not None:
            input_data["premium_budget"] = premium_budget.model_dump(mode="json")

        task = await self.tasks.start_task(
            workflow_namespace=INSURANCE_WORKFLOW_NAMESPACE,
            task_name=PLAN_RECOMMENDATION_TASK_NAME,
            owner_id=owner_id,
            subject_id=normalized_customer_id,
            thread_id=thread_id,
            input_data=input_data,
        )
        if on_task_created is not None:
            # 垂直服务 Runtime 需要在 ``advance_task`` 之前拿到真实 Task ID，才能在进程
            # 中断或推进异常时通过只读 Probe 对账。回调只上报定位信息，不接管 Task。
            await on_task_created(task)
        return await self.tasks.advance_task(task.id, owner_id=owner_id)

    @property
    def customer_profiles(self) -> CustomerProfileService:
        """返回当前服务关联的 ``CustomerProfileService``。

        客户档案是可选模块。未关联时仍通过 ``memory_catalog.require`` 产生统一的
        ``MemoryModuleNotRegisteredError``；已关联时，所有业务调用都得到带写入策略的
        应用服务，而不是可以绕过活动 Review 保护的底层 Module。
        """

        if self._customer_profiles is None:
            self.memory_catalog.require(CUSTOMER_PROFILE_MEMORY_TYPE)
            raise RuntimeError("customer profile service is unavailable")
        return self._customer_profiles

    async def start_coverage_review(
        self,
        *,
        owner_id: str,
        customer_id: str,
        thread_id: str | None = None,
    ) -> TaskInstance:
        """基于当前全部记忆模块启动保障检视，并推进到本轮稳定状态。

        ``WorkflowTaskService.start_task`` 会根据 ``subject_id`` 自动读取服务启动时关联
        的每一个 ``SubjectMemoryModule``，并把结构化结果保存到
        ``TaskInstance.memory_context``。本方法只构造本次评估参数，再立即调用
        ``advance`` 执行所有当前可达的 DAG 步骤。
        """
        # ``CustomerDataAdapter`` 只服务于客户档案。该模块未关联时不得调用 Adapter，
        # 否则一个已被启动配置删除的能力仍会通过旁路执行。真实 Adapter 只返回完整
        # CustomerProfile，下面仍通过 CustomerProfileService 执行来源、Review 写保护、
        # Schema 和乐观锁；不能因为资料来自权威接口就绕过应用服务直接写 Repository。
        if self.memory_catalog.get(CUSTOMER_PROFILE_MEMORY_TYPE) is not None:
            authoritative_profile = await self._data_adapter.fetch_profile(
                owner_id=owner_id, customer_id=customer_id
            )
            if authoritative_profile is not None:
                if authoritative_profile.customer_id != customer_id:
                    raise ValueError(
                        "authoritative customer profile does not match customer_id"
                    )
                current = await self.customer_profiles.read_profile(
                    owner_id=owner_id,
                    customer_id=customer_id,
                )
                write_context = CustomerProfileWriteContext(
                    owner_id=owner_id,
                    purpose=CustomerProfileWritePurpose.AUTHORITATIVE_SYNC,
                    thread_id=thread_id,
                )
                if current is None:
                    await self.customer_profiles.create_profile(
                        owner_id=owner_id,
                        profile=authoritative_profile.model_copy(
                            update={"field_evidence": {}}
                        ),
                        source=MemoryUpdateSource.AUTHORITATIVE_API,
                        context=write_context,
                        reason="authoritative customer data sync",
                    )
                else:
                    synchronized = authoritative_profile.model_copy(
                        update={
                            # ``field_evidence`` 由 CustomerProfileMemoryModule 根据真实
                            # 文档差异维护，外部 Adapter 不能伪造或覆盖这部分系统字段。
                            "field_evidence": current.profile.field_evidence,
                        }
                    )
                    if synchronized != current.profile:
                        await self.customer_profiles.update_profile(
                            owner_id=owner_id,
                            customer_id=customer_id,
                            expected_version=current.version,
                            profile=synchronized,
                            source=MemoryUpdateSource.AUTHORITATIVE_API,
                            context=write_context,
                            reason="authoritative customer data sync",
                        )
        parameters = build_draft_parameters()
        task = await self.tasks.start_task(
            workflow_namespace=INSURANCE_WORKFLOW_NAMESPACE,
            task_name=COVERAGE_REVIEW_TASK_NAME,
            owner_id=owner_id,
            subject_id=customer_id,
            thread_id=thread_id,
            input_data={
                "parameters": parameters.model_dump(mode="json"),
            },
        )
        return await self.tasks.advance_task(task.id, owner_id=owner_id)

    async def advance_task(self, task_id: str, *, owner_id: str) -> TaskInstance:
        """按任务定义推进保险任务，不在普通推进中刷新或注入主体记忆。

        根任务已经持久化冻结的 ``memory_context``，Subworkflow 和 Workflow Run 会在
        执行时通过 ``root_task_id`` 读取。新的业务输入仍必须使用精确
        ``interaction_id`` 回答；正式客户档案确实提交成功时，则由
        ``update_profile_and_advance`` 显式刷新一次任务记忆。
        """

        return await self.tasks.advance_task(task_id, owner_id=owner_id)

    async def update_profile_and_advance(
        self,
        *,
        owner_id: str,
        task_id: str,
        customer_id: str,
        expected_version: int,
        profile: CustomerProfile,
        reason: str = "",
        thread_id: str | None = None,
    ) -> tuple[TaskInstance, Any]:
        """提交用户明确提供的完整客户档案，并继续关联的保障检视任务。

        模型推断必须走 ``SubjectMemoryDraft`` 和受控 Confirmation，不能从这个 HTTP/
        Workflow 便捷入口直接写入或创建旧 Candidate。
        """
        task = await self.tasks.get_task(task_id, owner_id=owner_id)
        if task is None:
            raise KeyError(f"task not found: {task_id}")
        if task.task_name != COVERAGE_REVIEW_TASK_NAME:
            raise ValueError(
                "profile update-and-advance only supports a coverage review task"
            )
        if task.definition_version != COVERAGE_REVIEW_TASK_VERSION:
            # 当前进程只注册 V5，不恢复旧任务。必须在正式档案写入前拒绝旧版本，不能
            # 先提交客户事实，再在 refresh 时才发现对应定义已经按断代策略移除。
            raise ValueError(
                "profile update-and-advance requires the current coverage review version"
            )
        if task.subject_id != customer_id:
            # 不允许“更新客户 A、刷新客户 B 的任务”。即使两个 ID 都属于同一 owner，
            # 这仍会让 TaskMemoryContext 与本次正式写入来源错配。
            raise ValueError(
                "customer_id must match the coverage review task subject_id"
            )
        if task.status is not TaskStatus.WAITING_INPUT:
            # 先在正式档案写入前完成状态检查。否则档案已经提交后才发现任务正在 Review、
            # Confirmation 或执行中，就既无法安全替换其事实基线，也无法回滚刚才的写入。
            raise ValueError(
                "profile update-and-advance requires a coverage review waiting for input"
            )

        update_result = await self.customer_profiles.update_profile(
            owner_id=owner_id,
            customer_id=customer_id,
            expected_version=expected_version,
            profile=profile,
            source=MemoryUpdateSource.USER_EXPLICIT,
            reason=reason,
            context=CustomerProfileWriteContext(
                owner_id=owner_id,
                purpose=CustomerProfileWritePurpose.USER_SERVICE,
                thread_id=thread_id,
                task_id=task_id,
            ),
        )
        # 只有正式档案更新已经成功，才重采集根任务记忆并让这张纯只读 DAG 从头重算。
        # 普通 advance_task 永远不会做这件事，外部并发修改也不会在任务中静默生效。
        await self.tasks.refresh_memory_context(task_id, owner_id=owner_id)
        return await self.advance_task(task_id, owner_id=owner_id), {
            "profile": update_result.profile,
            "version": update_result.version,
        }
