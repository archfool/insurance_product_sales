"""协调可插拔主体记忆模块、外部数据适配器与保障检视工作流。

本模块是保险领域的应用层编排边界：``InsuranceService`` 在启动时接收零个、一个或
任意多个 ``SubjectMemoryModule``，用 ``SubjectMemoryCatalog`` 冻结模块集合，并在任务
启动或继续推进前为指定客户读取全部模块快照。``WorkflowAgent`` 因而能看到本次服务
明确关联的所有记忆，而不是只看到写死的客户档案。

``InsuranceService`` 不负责 HTTP 身份解析、模型 Tool 参数处理或具体记忆的写入校验；
这些职责分别留在宿主集成层、工作流 Agent 和各 ``SubjectMemoryModule`` 中。若没有
这一编排边界，HTTP Route、Agent Tool 和后台任务就必须各自聚合模块，容易产生不同
入口向 LLM 暴露不同记忆集合的错误。
"""

from __future__ import annotations

from collections.abc import Iterable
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
from business_platform.verticals.insurance.coverage_review import (
    COVERAGE_REVIEW_TASK_NAME,
    build_coverage_review_task_registration,
    build_draft_parameters,
)
from business_platform.verticals.insurance.constants import (
    INSURANCE_TASK_DOMAIN,
    INSURANCE_WORKFLOW_NAMESPACE,
    INSURANCE_WORKFLOW_NAMESPACE_DEPENDENCIES,
)
from business_platform.verticals.insurance.profile import (
    CUSTOMER_PROFILE_MEMORY_TYPE,
    CustomerProfileMemoryModule,
)
from business_platform.verticals.insurance.plan_recommendation import (
    PLAN_RECOMMENDATION_TASK_NAME,
    build_plan_recommendation_task_registrations,
)
from business_platform.workflows import (
    ExternalEffectLedger,
    InteractionKind,
    TaskFocusRepository,
    TaskInstance,
    TaskRepository,
    WorkflowCatalog,
    WorkflowInteractionResponse,
    WorkflowModelFactory,
    WorkflowTaskService,
)


class InsuranceService:
    """供 HTTP Route、Agent Tool 和后台任务使用的保险应用服务。

    所有者解析保留在本类之外，使授权边界清晰且易于测试：每个方法都要求传入
    已认证的所有者 ID，并把它同时传递给客户档案与任务 Repository。

    ``memory_catalog`` 是服务启动时关联的完整记忆能力集合。空目录是合法配置；
    此时保障检视仍会创建任务并向 LLM 暴露空的 ``memory_modules``。客户档案专用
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
                生成保障检视快照前调用它的 ``fetch_profile_patch``，由适配器负责外部
                鉴权、传输和字段映射。真实实现应由接入外部系统的宿主注入；当前
                DeerFlow 启动代码没有注入该参数，因此默认使用不访问网络、只返回空
                Patch 的 ``MockCustomerDataAdapter``，不会凭空补造客户事实。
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
        registrations = [build_coverage_review_task_registration()]
        if isinstance(profile_module, CustomerProfileMemoryModule):
            # 方案推荐必须直接读写真实客户档案，因此只有本次启动确实关联了
            # CustomerProfileMemoryModule 时才注册其 Workflow。零模块部署仍可运行
            # 保障检视，但启动方案推荐会通过 customer_profiles 明确报告模块不可用；
            # 绝不能为了让定义看似存在而临时创建内存 Repository 或使用 mock_data。
            # V8 把“保额分配→保费试算”提取为独立 Workflow Convergence 子 Workflow。
            # 两份 TaskRegistration 必须同时加入同一个 WorkflowCatalog：主定义需要解析
            # 子定义，子定义又必须拥有自己隔离的 Skill/Evaluator Registry。这里使用
            # extend 而不是保留旧的单注册包装，避免新代码看似只注册主 DAG、实际在
            # Catalog 装配时才发现子 Workflow 缺失。
            registrations.extend(
                build_plan_recommendation_task_registrations(profile_module)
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
        )
        self._data_adapter = data_adapter or MockCustomerDataAdapter()

    async def start_plan_recommendation(
        self,
        *,
        owner_id: str,
        customer_id: str | None = None,
        thread_id: str | None = None,
        coverage_needs: dict[str, Any] | None = None,
        premium_budget: dict[str, Any] | None = None,
    ) -> TaskInstance:
        """启动保险方案推荐，并立即推进到档案 Review 或缺失资料请求。

        ``customer_id`` 可以为空或错误：工作流会产生精确 ``InputRequest``，且不会
        自动创建客户。为了让任务列表尽可能按主体筛选，本方法只在真实档案确实存在于
        当前 owner 下时才把编码写入 ``TaskInstance.subject_id``；未提供或错误编码不会
        被当成已验证主体元数据。客户随后在交互中纠正编码时，权威值保存在任务输入，
        原先为空的 subject_id 不会被伪造更新。

        ``coverage_needs`` 只在档案字段为空时作为阶段 1 草稿补充；``premium_budget``
        则允许调用方在启动时一并提供阶段 2 输入。两者均会先经过
        ``PlanRecommendationTaskInput`` 校验，不会由本服务直接写表。
        """

        profiles = self.customer_profiles
        normalized_customer_id = (
            customer_id.strip()
            if isinstance(customer_id, str) and customer_id.strip()
            else None
        )
        subject_id: str | None = None
        if normalized_customer_id is not None:
            found = await profiles.get(
                owner_id=owner_id,
                customer_id=normalized_customer_id,
            )
            if found is not None:
                subject_id = normalized_customer_id

        input_data: dict[str, Any] = {}
        if normalized_customer_id is not None:
            input_data["customer_id"] = normalized_customer_id
        if coverage_needs is not None:
            input_data["coverage_needs"] = coverage_needs
        if premium_budget is not None:
            input_data["premium_budget"] = premium_budget

        task = await self.tasks.start_task(
            workflow_namespace=INSURANCE_WORKFLOW_NAMESPACE,
            task_name=PLAN_RECOMMENDATION_TASK_NAME,
            owner_id=owner_id,
            subject_id=subject_id,
            thread_id=thread_id,
            input_data=input_data,
        )
        return await self.tasks.advance_task(task.id, owner_id=owner_id)

    @property
    def customer_profiles(self) -> CustomerProfileMemoryModule:
        """返回当前服务关联的 ``CustomerProfileMemoryModule``。

        客户档案是可删除模块，因此不能在 ``__init__`` 中无条件创建或长期保存一个
        ``profiles`` 属性。Profile 专用 HTTP Route 和 Agent Tool 每次通过本属性查询
        ``memory_catalog``；目录未关联该模块时，``require`` 会抛出
        ``MemoryModuleNotRegisteredError``，宿主随后将其转换为清晰的模块不可用响应。
        """

        module = self.memory_catalog.require(CUSTOMER_PROFILE_MEMORY_TYPE)
        if not isinstance(module, CustomerProfileMemoryModule):
            # 同一 ``memory_type`` 只能注册一次。若宿主错误地用不兼容实现占用了客户
            # 档案类型，继续调用 create/update 会绕过本领域规则，因此必须立即拒绝。
            raise TypeError(
                "customer profile memory type must use CustomerProfileMemoryModule"
            )
        return module

    async def _memory_snapshot_payload(
        self, *, owner_id: str, customer_id: str
    ) -> dict[str, dict[str, Any]]:
        """读取全部关联模块，并转换为可持久化和可发送给 LLM 的 JSON 快照。

        ``SubjectMemoryCatalog.snapshot_all`` 返回经过各模块 Schema 校验的 Pydantic
        对象；这里统一使用 JSON 模式导出，确保 ``TaskRepository`` 的内存和 SQL 实现
        获得完全相同的数据形状。返回字典以 ``memory_type`` 为键，使未来模块可以在
        不修改 ``InsuranceService`` 的情况下加入或移除。
        """

        snapshots = await self.memory_catalog.snapshot_all(
            owner_id=owner_id,
            subject_id=customer_id,
        )
        return {
            memory_type: snapshot.model_dump(mode="json")
            for memory_type, snapshot in snapshots.items()
        }

    async def start_coverage_review(
        self,
        *,
        owner_id: str,
        customer_id: str,
        thread_id: str | None = None,
    ) -> TaskInstance:
        """基于当前全部记忆模块启动保障检视，并推进到本轮稳定状态。

        方法会读取服务启动时关联的每一个 ``SubjectMemoryModule``。模块有客户数据时
        快照包含版本和完整数据；尚无数据时仍包含 ``available=False`` 和模块说明；
        一个模块都未关联时则保存空字典。随后这些快照和当前评估参数一起固化到任务
        输入，并立即调用 ``advance`` 执行所有当前可达的 DAG 步骤。
        """
        # ``CustomerDataAdapter`` 只服务于客户档案。该模块未关联时不得调用 Adapter，
        # 否则一个已被启动配置删除的能力仍会通过旁路执行。当前 Mock 不返回任何变更；
        # 真实 Adapter 应在生成快照前通过 ``CustomerProfileMemoryModule`` 提交
        # ``AUTHORITATIVE_API`` 来源的 Patch。
        if self.memory_catalog.get(CUSTOMER_PROFILE_MEMORY_TYPE) is not None:
            await self._data_adapter.fetch_profile_patch(
                owner_id=owner_id, customer_id=customer_id
            )
        memory_modules = await self._memory_snapshot_payload(
            owner_id=owner_id,
            customer_id=customer_id,
        )
        parameters = build_draft_parameters()
        task = await self.tasks.start_task(
            workflow_namespace=INSURANCE_WORKFLOW_NAMESPACE,
            task_name=COVERAGE_REVIEW_TASK_NAME,
            owner_id=owner_id,
            subject_id=customer_id,
            thread_id=thread_id,
            input_data={
                "subject_id": customer_id,
                "memory_modules": memory_modules,
                "parameters": parameters.model_dump(mode="json"),
            },
        )
        return await self.tasks.advance_task(task.id, owner_id=owner_id)

    async def advance_task(self, task_id: str, *, owner_id: str) -> TaskInstance:
        """按任务定义推进保险任务；保障检视会刷新记忆，方案推荐直接恢复。

        保障检视先按所有者读取绑定客户的全部最新记忆模块；若其当前等待输入，会把
        完整模块快照作为精确交互答复提交。方案推荐的客户档案读写已经封装在固定
        Handler 中，且普通用户回答必须绑定 interaction_id，因此这里只调用通用
        ``WorkflowTaskService.advance_task``，不能注入 ``memory_modules``。如果两个任务
        共用保障检视的刷新逻辑，方案推荐的封闭 Task Schema 会拒绝额外字段，也可能把
        未经阶段 1 Review 的档案快照绕进任务输入。
        """
        task = await self.tasks.get_task(task_id, owner_id=owner_id)
        if task is None:
            raise KeyError(f"task not found: {task_id}")
        if task.task_name == PLAN_RECOMMENDATION_TASK_NAME:
            return await self.tasks.advance_task(task_id, owner_id=owner_id)
        if task.subject_id is None:
            raise ValueError("coverage-review task has no bound customer")
        memory_snapshot = {
            "memory_modules": await self._memory_snapshot_payload(
                owner_id=owner_id,
                customer_id=task.subject_id,
            ),
        }
        interactions = await self.tasks.get_pending_interactions(
            task_id,
            owner_id=owner_id,
            # 这里仅恢复调用方指定的保障检视任务。子流程拥有独立的资料需求，
            # 必须由其自身 task_id 调用 respond_to_interaction() 明确回答。
            include_task_tree=False,
        )
        responses = {
            interaction.id: WorkflowInteractionResponse(input_patch=memory_snapshot)
            for interaction in interactions
            if interaction.kind is InteractionKind.INPUT
        }
        return await self.tasks.advance_task(
            task_id,
            owner_id=owner_id,
            interaction_responses=responses or None,
        )

    async def update_profile_and_advance(
        self,
        *,
        owner_id: str,
        task_id: str,
        customer_id: str,
        expected_version: int,
        patch: dict[str, Any],
        inferred: bool,
        reason: str = "",
        thread_id: str | None = None,
    ) -> tuple[TaskInstance | None, Any]:
        """更新客户档案，并在更新获接受后继续关联的保障检视任务。

        用户明确提供的事实会立即写入档案并推进任务；模型推断的事实会先创建待确认
        Candidate，此时返回 (None, candidate)，不会提前推进工作流。只有档案更新
        实际生效后，才返回更新后的任务和档案版本信息。
        """
        source = (
            MemoryUpdateSource.MODEL_INFERENCE
            if inferred
            else MemoryUpdateSource.USER_EXPLICIT
        )
        profile, version, candidate = await self.customer_profiles.update(
            owner_id=owner_id,
            customer_id=customer_id,
            expected_version=expected_version,
            patch=patch,
            source=source,
            reason=reason,
            thread_id=thread_id,
            task_id=task_id,
        )
        if candidate is not None:
            # 候选仍未进入正式档案，使用旧快照继续任务会把未经确认的推断带入报告，
            # 因而必须在此返回而不能调用 advance_task。
            return None, candidate
        return await self.advance_task(task_id, owner_id=owner_id), {
            "profile": profile,
            "version": version,
        }
