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
from datetime import UTC, date, datetime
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
    CustomerProfileService,
    CustomerProfileWriteContext,
    CustomerProfileWritePurpose,
)
from business_platform.verticals.insurance.models import CustomerProfile
from business_platform.verticals.insurance.plan_recommendation import (
    PLAN_RECOMMENDATION_TASK_NAME,
    build_plan_recommendation_task_registrations,
)
from business_platform.verticals.insurance.plan_recommendation.existing_policy_api import (
    ExistingPolicySnapshotSource,
)
from business_platform.verticals.insurance.profile import (
    CUSTOMER_PROFILE_MEMORY_TYPE,
    CustomerProfileMemoryModule,
)
from business_platform.workflows import (
    ExternalEffectLedger,
    TaskFocusRepository,
    TaskInstance,
    TaskRepository,
    TaskStatus,
    WorkflowCatalog,
    WorkflowModelFactory,
    WorkflowTaskService,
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
        existing_policy_source: ExistingPolicySnapshotSource,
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
            existing_policy_source:
                ``load-existing-policy-snapshot`` 使用的唯一存量保单来源。Gateway 会注入
                按 ``config.yaml`` 装配的 ``HttpExistingPolicySnapshotSource``。这个参数
                没有默认值；缺少来源时不能回退到 AI、Mock Provider 或空保单。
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
            CustomerProfileService(profile_module)
            if isinstance(profile_module, CustomerProfileMemoryModule)
            else None
        )
        registrations = [build_coverage_review_task_registration()]
        if self._customer_profiles is not None:
            # 方案推荐必须读取正式客户档案，因此只有本次启动确实关联了
            # CustomerProfileMemoryModule 时才注册其 Workflow。零模块部署仍可运行
            # 保障检视，但启动方案推荐会通过 customer_profiles 明确报告模块不可用；
            # 绝不能为了让定义看似存在而临时创建内存 Repository 或使用 mock_data。
            # v15 把五个业务阶段拆成一份主 Workflow 和两份 child Workflow。三份
            # TaskRegistration 必须一起加入同一个 WorkflowCatalog，否则主流程走到
            # Subworkflow Step 时才会发现目标定义不存在。客户档案通过根任务冻结的
            # TaskMemoryContext 读取，Workflow 不持有 CustomerProfileService，更不会
            # 把本次补全结果写回正式档案。
            registrations.extend(
                build_plan_recommendation_task_registrations(existing_policy_source)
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
        initial_request_text: str,
        thread_id: str | None = None,
        as_of: date | None = None,
        on_task_created: Callable[[TaskInstance], Awaitable[None]] | None = None,
    ) -> TaskInstance:
        """为已存在正式客户档案的主体启动 v15 保险方案，并推进到稳定状态。

        ``customer_id`` 是创建期身份，不能留空后再由 Workflow 节点补写。本方法处在
        创建 ``TaskInstance`` 之前，会再次按 ``owner_id + customer_id`` 读取正式档案，
        并核对正文身份。TargetPolicy 已经为正常对话做过同样的领域检查；这里的第二次
        读取用于尽量缩小“策略检查通过后、Task 创建前档案被并发删除或替换”的时间窗口。
        如果检查失败，本方法在没有创建 Workflow Task 的情况下抛错，绝不换用旧焦点或
        另一个客户继续。

        ``initial_request_text`` 必须使用本轮可信 ``ServiceRequest.user_request``，不能
        让模型在 ``StartPlanCommand`` 中重复改写用户原话。``as_of`` 默认取应用服务真正
        创建任务时的服务器日期，确保保单剩余缴费年限、年度保费和方案结论都使用同一
        日期基线。阶段二的补充资料只能通过后续 Workflow Input 回答进入任务快照。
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

        normalized_request = initial_request_text.strip()
        if not normalized_request:
            raise ValueError("insurance plan initial_request_text must not be empty")
        input_data: dict[str, Any] = {
            "customer_id": normalized_customer_id,
            "initial_request_text": normalized_request,
            "as_of": (as_of or datetime.now(UTC).astimezone().date()).isoformat(),
        }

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
        ``MemoryModuleNotRegisteredError``；已关联时，所有业务调用都经过统一的
        ``CustomerProfileService`` 应用边界，而不是直接操作底层 Module。v15 方案推荐
        不再注入旧版档案 Review 专用写策略，因为本流程不会把任务快照写回正式档案。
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
