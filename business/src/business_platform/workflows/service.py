"""面向垂直领域应用服务复用的工作流任务操作组件。

``WorkflowEngine`` 是完整的 DAG 执行器，公开方法必须显式接收 ``task_domain``；
垂直领域不应在每一个 Route、Tool 或业务方法中重复传递字符串常量。
``WorkflowTaskService`` 因此在装配时冻结一个任务领域，并把任务创建、读取、交互、
焦点和生命周期操作统一委托给同一个 ``WorkflowEngine``。使用它可以让保险、医疗等
垂直服务共享稳定任务能力，同时继续在各自服务中保留输入构造、主体记忆刷新和领域
写入规则。若没有这个组件，每个垂直服务都会复制同一组薄包装；其中任一包装漏传
``task_domain``，就可能重新打开跨领域访问边界。

``WorkflowTaskOperations`` 是 DeerFlow Tool dispatcher 等集成层依赖的最小协议。
集成层只需要知道“可以操作任务”，无需导入具体 ``InsuranceService``；测试替身或
其它宿主也可以实现同一协议。该协议不包含领域专属的 start 输入语义，领域 Tool 应
继续显式调用自己的启动方法。
"""

from __future__ import annotations

from typing import Any, Protocol

from business_platform.subject_memory import SubjectMemoryCatalog
from business_platform.workflows.engine import WorkflowEngine
from business_platform.workflows.memory import TaskMemoryCoordinator
from business_platform.workflows.models import (
    EvaluationOutcome,
    ExternalEvaluationRequest,
    TaskInstance,
    WorkflowInteraction,
    WorkflowInteractionResponse,
    WorkflowTaskFocus,
)
from business_platform.workflows.repository import TaskListCursor, TaskListPage


class WorkflowTaskOperations(Protocol):
    """供 Tool、HTTP 适配器依赖的领域无关任务操作协议。"""

    async def get_task(self, task_id: str, *, owner_id: str) -> TaskInstance | None: ...

    async def get_pending_interactions(
        self, task_id: str, *, owner_id: str
    ) -> tuple[WorkflowInteraction, ...]: ...

    async def get_pending_external_evaluations(
        self, task_id: str, *, owner_id: str
    ) -> tuple[ExternalEvaluationRequest, ...]: ...

    async def submit_external_evaluation(
        self,
        *,
        owner_id: str,
        task_id: str,
        outcome: EvaluationOutcome,
    ) -> TaskInstance: ...

    async def respond_to_interaction(
        self,
        *,
        owner_id: str,
        task_id: str,
        interaction_id: str,
        response: WorkflowInteractionResponse,
    ) -> TaskInstance: ...

    async def focus_task(
        self, *, owner_id: str, scope_id: str, task_id: str
    ) -> WorkflowTaskFocus: ...

    async def get_focused_interactions(
        self, *, owner_id: str, scope_id: str
    ) -> tuple[WorkflowInteraction, ...]: ...

    async def suspend_task(
        self, task_id: str, *, owner_id: str, reason: str = ""
    ) -> TaskInstance: ...

    async def resume_task(self, task_id: str, *, owner_id: str) -> TaskInstance: ...

    async def cancel_task(
        self, task_id: str, *, owner_id: str, reason: str = ""
    ) -> TaskInstance: ...


class WorkflowTaskService:
    """把一个 ``WorkflowEngine`` 绑定到固定 ``task_domain`` 的组合式服务。

    本类不继承 ``WorkflowEngine``，也不提供可覆写的模板钩子。垂直服务通过组合持有
    它，并在调用 ``start_task`` 或 ``advance_task`` 前后执行自己的领域逻辑。这样公共
    组件不会逐渐积累 ``before_start``、``refresh_context`` 等只服务少数领域的抽象
    方法，也不会允许集成层绕开冻结的任务领域直接访问底层 Repository。
    """

    def __init__(
        self,
        engine: WorkflowEngine,
        *,
        task_domain: str,
        memory_catalog: SubjectMemoryCatalog | None = None,
    ) -> None:
        """冻结任务领域，并一次性接入当前服务关联的主体记忆目录。

        ``memory_catalog`` 只在应用装配期传入一次。存在目录时，本构造函数创建通用
        ``TaskMemoryCoordinator`` 并注册到 Engine；之后根任务启动或可信 Handler 后绑定
        主体都会自动采集全部模块。具体服务不需要再调用 ``snapshot_all()``、拼装
        ``memory_modules`` 或修改任务数据库结构。

        ``None`` 表示这个任务领域没有声明主体记忆能力；显式
        ``SubjectMemoryCatalog(())`` 则表示领域已经声明能力边界，但当前模块集合为空，
        绑定主体后仍会保存一份 ``modules={}`` 的可审计上下文。
        """

        normalized_task_domain = task_domain.strip()
        if not normalized_task_domain:
            raise ValueError("task_domain must not be empty")
        self._engine = engine
        # 后续所有 Repository scope 与记忆目录查找都必须使用同一个规范化值。若只在
        # 注册 ``TaskMemoryCoordinator`` 时去掉空白，而任务调用仍保留原字符串，就会
        # 出现“目录已经装配但启动任务时找不到目录”的隐蔽分叉。
        self._task_domain = normalized_task_domain
        if memory_catalog is not None:
            self._engine.register_memory_coordinator(
                task_domain=normalized_task_domain,
                coordinator=TaskMemoryCoordinator(memory_catalog),
            )

    @property
    def task_domain(self) -> str:
        """返回装配时冻结的运行时任务领域。"""

        return self._task_domain

    async def start_task(
        self,
        *,
        workflow_namespace: str,
        task_name: str,
        owner_id: str,
        subject_id: str | None = None,
        thread_id: str | None = None,
        input_data: dict[str, Any] | None = None,
        definition_version: str | None = None,
    ) -> TaskInstance:
        """在固定任务领域内创建一个根任务，不替领域层构造业务输入。"""

        return await self._engine.start(
            workflow_namespace=workflow_namespace,
            task_domain=self._task_domain,
            task_name=task_name,
            owner_id=owner_id,
            subject_id=subject_id,
            thread_id=thread_id,
            input_data=input_data,
            definition_version=definition_version,
        )

    async def bind_subject(
        self,
        task_id: str,
        *,
        owner_id: str,
        subject_id: str,
    ) -> TaskInstance:
        """在领域代码确认真实主体后，为根任务一次性绑定并冻结全部记忆。

        本方法不会从任务输入猜测客户、患者或订单字段。若主体由 Workflow Handler
        验证，优先让直接只读 Handler 返回 ``SkillExecutionResult.bind_subject_id``，这样绑定
        与步骤完成可原子提交；本入口只适合在 Workflow 外部已经完成验证、但任务尚未
        开始执行的启动流程。已经运行过的任务不能通过本方法更换事实主体。
        """

        return await self._engine.bind_subject(
            task_id,
            owner_id=owner_id,
            task_domain=self._task_domain,
            subject_id=subject_id,
        )

    async def refresh_memory_context(
        self,
        task_id: str,
        *,
        owner_id: str,
    ) -> TaskInstance:
        """正式记忆提交后重启纯只读、正在等待输入的根任务；普通推进不会调用。"""

        return await self._engine.refresh_memory_context(
            task_id,
            owner_id=owner_id,
            task_domain=self._task_domain,
        )

    async def advance_task(
        self,
        task_id: str,
        *,
        owner_id: str,
        interaction_responses: dict[str, WorkflowInteractionResponse] | None = None,
    ) -> TaskInstance:
        """在固定任务领域内推进任务，可接收领域层构造的精确交互答复。"""

        return await self._engine.advance(
            task_id,
            owner_id=owner_id,
            task_domain=self._task_domain,
            interaction_responses=interaction_responses,
        )

    async def get_task(self, task_id: str, *, owner_id: str) -> TaskInstance | None:
        """读取固定领域内的单个任务；其它领域同 ID 与不存在均返回 None。"""

        return await self._engine.get(
            task_id,
            owner_id=owner_id,
            task_domain=self._task_domain,
        )

    async def list_tasks(
        self,
        *,
        owner_id: str,
        subject_id: str | None = None,
        thread_id: str | None = None,
    ) -> list[TaskInstance]:
        """列出固定领域内的任务，并叠加可选主体与线程筛选。"""

        return await self._engine.list(
            owner_id=owner_id,
            task_domain=self._task_domain,
            subject_id=subject_id,
            thread_id=thread_id,
        )

    async def list_task_page(
        self,
        *,
        owner_id: str,
        subject_id: str | None = None,
        thread_id: str | None = None,
        page_size: int = 50,
        cursor: TaskListCursor | None = None,
    ) -> TaskListPage:
        """分页列出固定领域内的任务，不向调用方暴露 task_domain 参数。"""

        return await self._engine.list_page(
            owner_id=owner_id,
            task_domain=self._task_domain,
            subject_id=subject_id,
            thread_id=thread_id,
            page_size=page_size,
            cursor=cursor,
        )

    async def get_pending_interactions(
        self,
        task_id: str,
        *,
        owner_id: str,
        include_task_tree: bool = True,
    ) -> tuple[WorkflowInteraction, ...]:
        """读取固定领域任务或其受管任务树中的待答交互。"""

        return await self._engine.get_pending_interactions(
            task_id,
            owner_id=owner_id,
            task_domain=self._task_domain,
            include_task_tree=include_task_tree,
        )

    async def get_pending_external_evaluations(
        self,
        task_id: str,
        *,
        owner_id: str,
        include_task_tree: bool = True,
    ) -> tuple[ExternalEvaluationRequest, ...]:
        """读取固定领域任务树中尚未回调的 ExternalEvaluator 请求。

        返回对象已经携带实际等待任务 ID、Evaluator、Candidate revision 和哈希围栏。
        本服务不开放 HTTP endpoint，也不替宿主发送消息；宿主完成自己的认证与传输后，
        再调用 ``submit_external_evaluation`` 提交结构化结果。
        """

        return await self._engine.get_pending_external_evaluations(
            task_id,
            owner_id=owner_id,
            task_domain=self._task_domain,
            include_task_tree=include_task_tree,
        )

    async def submit_external_evaluation(
        self,
        *,
        owner_id: str,
        task_id: str,
        outcome: EvaluationOutcome,
    ) -> TaskInstance:
        """在固定领域提交 ExternalEvaluator 结果，并继续推进实际等待任务。"""

        return await self._engine.submit_external_evaluation(
            task_id,
            owner_id=owner_id,
            task_domain=self._task_domain,
            outcome=outcome,
        )

    async def respond_to_interaction(
        self,
        *,
        owner_id: str,
        task_id: str,
        interaction_id: str,
        response: WorkflowInteractionResponse,
    ) -> TaskInstance:
        """在固定领域内精确回答交互并继续推进对应任务。"""

        return await self._engine.respond_to_interaction(
            task_id,
            owner_id=owner_id,
            task_domain=self._task_domain,
            interaction_id=interaction_id,
            response=response,
        )

    async def focus_task(
        self, *, owner_id: str, scope_id: str, task_id: str
    ) -> WorkflowTaskFocus:
        """在固定领域内设置会话焦点，不影响其它领域的同 scope 焦点。"""

        return await self._engine.set_focus(
            task_id,
            owner_id=owner_id,
            task_domain=self._task_domain,
            scope_id=scope_id,
        )

    async def get_task_focus(
        self, *, owner_id: str, scope_id: str
    ) -> WorkflowTaskFocus | None:
        """读取固定领域的会话焦点。"""

        return await self._engine.get_focus(
            owner_id=owner_id,
            task_domain=self._task_domain,
            scope_id=scope_id,
        )

    async def get_focused_interactions(
        self, *, owner_id: str, scope_id: str
    ) -> tuple[WorkflowInteraction, ...]:
        """读取固定领域当前焦点任务树的待答交互。"""

        return await self._engine.get_focused_interactions(
            owner_id=owner_id,
            task_domain=self._task_domain,
            scope_id=scope_id,
        )

    async def suspend_task(
        self, task_id: str, *, owner_id: str, reason: str = ""
    ) -> TaskInstance:
        """暂停固定领域内的任务树。"""

        return await self._engine.suspend(
            task_id,
            owner_id=owner_id,
            task_domain=self._task_domain,
            reason=reason,
        )

    async def resume_task(self, task_id: str, *, owner_id: str) -> TaskInstance:
        """恢复固定领域内的指定任务。"""

        return await self._engine.resume(
            task_id,
            owner_id=owner_id,
            task_domain=self._task_domain,
        )

    async def cancel_task(
        self, task_id: str, *, owner_id: str, reason: str = ""
    ) -> TaskInstance:
        """取消固定领域内的任务树。"""

        return await self._engine.cancel(
            task_id,
            owner_id=owner_id,
            task_domain=self._task_domain,
            reason=reason,
        )


__all__ = ["WorkflowTaskOperations", "WorkflowTaskService"]
