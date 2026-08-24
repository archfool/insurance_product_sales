"""文章写作教学工作流的应用服务边界。

`TutorialService` 把 `workflow.py` 中的静态 `WorkflowCatalog` 连接到宿主提供的任务
Repository、焦点 Repository、外部副作用台账和 `WorkflowModelFactory`。HTTP、Lead
Agent Tool 或脚本只需要调用本服务，不必了解 `WorkflowEngine` 的装配细节，也不能
绕过固定的 `task_domain` 操作其它垂直领域任务。

教学服务刻意使用空的 `SubjectMemoryCatalog`。文章主题和可选写作要求全部来自当前
`TaskInstance.input_data` 与交互答复，不读取保险客户档案或其它长期主体记忆。如果
没有这个明确的空目录边界，未来集成代码可能误以为教程会继承 `InsuranceService` 的
默认记忆模块，导致无关客户数据进入文章写作 Prompt。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from business_platform.subject_memory import SubjectMemoryCatalog
from business_platform.verticals.tutorial.constants import (
    TUTORIAL_TASK_DOMAIN,
    TUTORIAL_TASK_NAME,
    TUTORIAL_WORKFLOW_NAMESPACE,
)
from business_platform.verticals.tutorial.workflow import build_tutorial_catalog
from business_platform.workflows import (
    ExternalEffectLedger,
    TaskFocusRepository,
    TaskInstance,
    TaskRepository,
    WorkflowModelFactory,
    WorkflowTaskService,
)


class TutorialService:
    """供 Lead Agent Tool 和其它宿主入口使用的教学指导应用服务。

    `TutorialService` 只保留教学领域独有的启动输入规则；通用的任务读取、交互、焦点、
    暂停、恢复和取消能力由 `WorkflowTaskService` 提供。两者使用组合而非继承，使公共
    组件无需知道 `topic`、`writing_requirements` 或教学任务编码。

    如果集成层直接持有裸 `WorkflowEngine`，每次调用都必须重新传入
    `TUTORIAL_TASK_DOMAIN`，遗漏一次就可能绕开领域过滤。通过本服务冻结领域和 Catalog
    后，所有入口都会使用同一组 Workflow 定义、Skill Handler、Dispatch 和模型配置。
    """

    def __init__(
        self,
        *,
        task_repository: TaskRepository,
        task_focus_repository: TaskFocusRepository | None = None,
        effect_ledger: ExternalEffectLedger | None = None,
        workflow_model_factory: WorkflowModelFactory,
    ) -> None:
        """装配教学服务，并固定为空的主体记忆模块目录。

        Args:
            task_repository:
                保存教学 `TaskInstance` 及步骤快照的 Repository。Gateway 集成层根据
                运行模式注入 SQL 或内存实现，服务本身不会静默创建另一套存储。
            task_focus_repository:
                保存当前 DeerFlow thread 聚焦教学任务的导航状态。省略时底层 Engine
                使用进程内实现；生产装配会显式传入与任务 Repository 同模式的实现。
            effect_ledger:
                工作流外部副作用台账。当前教程 Handler 没有真实外部写入，但仍接受宿主
                的统一台账，使 Engine 生命周期和其它垂直服务保持一致。
            workflow_model_factory:
                为 `workflow.py` 中每个 `WorkflowAgentDefinition` 创建独立 Chat Model
                的宿主工厂。领域包只依赖抽象，DeerFlow 具体模型配置保留在集成层。

        `memory_modules` 不出现在构造参数中，因为本服务的业务契约就是零模块。这里仍
        创建 `SubjectMemoryCatalog(())`，让调用方可以明确检查能力集合，并防止以后误把
        “没有定义记忆边界”和“已经确认使用空记忆目录”混为一谈。
        """

        self.memory_catalog = SubjectMemoryCatalog(())
        engine = build_tutorial_catalog().create_engine(
            task_repository,
            model_factory=workflow_model_factory,
            focus_repository=task_focus_repository,
            effect_ledger=effect_ledger,
        )
        # `WorkflowTaskService` 固定运行实例的 `task_domain`。`TutorialService` 负责
        # 构造文章业务输入，而通用生命周期方法通过 `tasks` 委托，避免在 Tool 中复制
        # owner/task_domain 隔离逻辑。
        self.tasks = WorkflowTaskService(
            engine,
            task_domain=TUTORIAL_TASK_DOMAIN,
            memory_catalog=self.memory_catalog,
        )

    async def start_tutorial(
        self,
        *,
        owner_id: str,
        thread_id: str | None = None,
        topic: str | None = None,
        writing_requirements: str | None = None,
        on_task_created: Callable[[TaskInstance], Awaitable[None]] | None = None,
    ) -> TaskInstance:
        """启动教学指导任务，并推进到当前输入能够达到的稳定状态。

        `topic` 和 `writing_requirements` 只在调用方实际提供时写入 `input_data`。
        保留字段缺失状态非常重要：没有 `topic` 时，`collect-topic` 会生成 `/topic`
        的 `InputRequest`；如果提前写成 `None`，根任务 schema 将拒绝输入。没有
        `writing_requirements` 时则正常继续，不会创建额外交互。
        """

        input_data: dict[str, str] = {}
        if topic is not None:
            input_data["topic"] = topic
        if writing_requirements is not None:
            input_data["writing_requirements"] = writing_requirements

        task = await self.tasks.start_task(
            workflow_namespace=TUTORIAL_WORKFLOW_NAMESPACE,
            task_name=TUTORIAL_TASK_NAME,
            owner_id=owner_id,
            thread_id=thread_id,
            input_data=input_data,
        )
        if on_task_created is not None:
            # 垂直服务 Runtime 必须在第一次 ``advance_task`` 前取得真实 Task ID。否则
            # 任务已经创建、推进却因进程中断没有回写 Service Run 时，异常对账无法定位
            # 真实 Workflow，下一次调用便可能误建第二份任务。回调只上报定位信息，不
            # 修改教学输入，也不接管 Workflow 的推进。
            await on_task_created(task)
        return await self.tasks.advance_task(task.id, owner_id=owner_id)

    async def advance_task(self, task_id: str, *, owner_id: str) -> TaskInstance:
        """推进一个既有教学任务，不刷新或注入任何主体记忆。

        教学任务需要的新事实通过 `respond_to_interaction()` 精确提交给实际等待的
        `TaskInstance`。本方法只继续执行已经具备条件的步骤；与
        `InsuranceService.advance_task()` 不同，它没有客户资料 Adapter 或记忆快照需要
        在每次推进前刷新。
        """

        return await self.tasks.advance_task(task_id, owner_id=owner_id)


__all__ = ["TutorialService"]
