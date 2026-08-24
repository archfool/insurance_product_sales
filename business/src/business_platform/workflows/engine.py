"""以确定性、可恢复的执行波次推进持久化工作流任务。

工作流的运行状态始终保存到 :class:`TaskRepository`，而不是保存在 Python
调用栈或一轮 LangGraph Run 中。普通 ``SKILL`` 节点在同一波次并行执行；
``SUBWORKFLOW`` 节点则原子地附着一个独立子任务。子任务的完成、失败和等待状态
会投影回父步骤，因此一个任务树可以跨进程、跨对话轮次继续推进。

每条 Subworkflow 调用边还会显式选择确定性 ``MAPPER`` 或受控 ``LLM`` handoff。Engine
负责把两种来源归一为同一 ``SubworkflowHandoffDecision``、用 child Model 复核并进入同一
创建/恢复状态机；Mapper 不产生模型消息或用量，失败时也不会自动回退到 LLM。
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from collections.abc import Iterable, Mapping
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Any
from uuid import uuid4

from business_platform.observability.json_logging import exception_diagnostic, json_log
from business_platform.workflows.agent import (
    WorkflowAgent,
    WorkflowAgentRegistry,
    WorkflowStepExecution,
)
from business_platform.workflows.control import TaskStateController
from business_platform.workflows.dispatching import DispatchCoordinator
from business_platform.workflows.effects import (
    ExternalEffectLedger,
    ExternalEffectRecord,
    InMemoryExternalEffectLedger,
    SkillEffectLedger,
)
from business_platform.workflows.errors import (
    WorkflowAgentPreparationTimeoutError,
    WorkflowAgentProtocolError,
    WorkflowExecutionIssue,
    WorkflowHandlerExecutionError,
    WorkflowStateError,
)
from business_platform.workflows.evaluation import (
    AIEvaluatorInvocationError,
    AIEvaluatorProtocolError,
    CompositeEvaluatorExecutionError,
    EvaluationDispatch,
    composite_component_evaluation_id,
    sum_execution_usages,
)
from business_platform.workflows.execution import (
    AgentStepExecutor,
    ExecutionPolicy,
    WorkflowStepExecutor,
)
from business_platform.workflows.memory import (
    TaskMemoryContext,
    TaskMemoryCoordinator,
)
from business_platform.workflows.models import (
    ConvergencePolicy,
    EvaluationContext,
    EvaluationOutcome,
    EvaluationVerdict,
    EvaluatorErrorAction,
    EvaluatorKind,
    ExecutionUsage,
    ExhaustedAction,
    ExternalEvaluationRequest,
    InteractionStatus,
    IterationFeedback,
    IterationRecord,
    IterationStatus,
    LoopExecution,
    LoopScope,
    LoopStatus,
    ReviewDecision,
    SideEffectLevel,
    SkillCandidate,
    SkillExecutionContext,
    SkillNeedsInput,
    StepAgentAction,
    StepAgentDecision,
    StepAgentMode,
    StepStatus,
    SubworkflowCallDefinition,
    SubworkflowHandoffDecision,
    SubworkflowHandoffMode,
    SubworkflowHandoffSource,
    SubworkflowInputMapperContext,
    TaskDefinition,
    TaskExecutionKind,
    TaskInstance,
    TaskStatus,
    WorkflowAgentMessage,
    WorkflowFailure,
    WorkflowFailureIssue,
    WorkflowInteraction,
    WorkflowInteractionResponse,
    WorkflowStep,
    WorkflowStepKind,
    WorkflowTaskFocus,
    utc_now,
    workflow_step_idempotency_key,
)
from business_platform.workflows.orchestration import TaskTreeOrchestrator
from business_platform.workflows.registry import (
    DefinitionRegistry,
    EvaluatorRegistryCollection,
)
from business_platform.workflows.repository import (
    EvaluationLease,
    EvaluationLeaseHeartbeat,
    ExecutionLease,
    ExecutionLeaseHeartbeat,
    InMemoryTaskFocusRepository,
    TaskConflictError,
    TaskFocusRepository,
    TaskListCursor,
    TaskListPage,
    TaskRepository,
)

logger = logging.getLogger(__name__)


def _log_step_failure(
    *,
    task: TaskInstance,
    step: WorkflowStep,
    stage: str,
    error: BaseException,
    execution_id: str | None,
    state_step_id: str | None = None,
    handler_context: SkillExecutionContext | None = None,
) -> WorkflowFailure:
    """记录可还原现场的 Engine 失败事件，并返回可持久化根因。

    `WorkflowAgent` 负责记录模型响应和协议修复细节；`WorkflowEngine` 掌握最终
    `TaskInstance`、持久化步骤尝试和 execution lease，因此只有这里能可靠说明失败最终
    落在哪个任务与步骤。Dispatch 展开的临时 Skill 可能与持久化 `state_step_id` 表达
    不同的执行目标，所以日志同时保留两者，避免排障时把 Dispatch 候选误认为独立 DAG
    节点。

    本项目采用“诊断完整性优先”。当 Handler 已经开始后，日志必须保存完整、已校验的
    ``SkillExecutionContext`` 和 traceback，才能判断是模型值、依赖快照还是 Handler
    业务规则导致失败。任务快照只保存体积受控的 ``WorkflowFailure``；完整输入不会被
    当成下一轮模型修正参数，也不会触发 Handler 自动重放。
    """

    message = str(error) or type(error).__name__
    persisted_message = message[:100_000]
    state_id = state_step_id or step.id
    state = task.steps[state_id]
    raw_issues = (
        error.issues if isinstance(error, WorkflowHandlerExecutionError) else ()
    )
    issues = tuple(
        WorkflowFailureIssue(
            reason_code=issue.reason_code,
            path=issue.path,
            message=issue.message,
            actual_values=issue.actual_values,
            allowed_values=issue.allowed_values,
            suggestion=issue.suggestion,
        )
        for issue in raw_issues
        if isinstance(issue, WorkflowExecutionIssue)
    )
    reason_code = (
        error.reason_code
        if isinstance(error, WorkflowHandlerExecutionError)
        else f"workflow_{stage}_failed"
    )
    failure = WorkflowFailure(
        stage=stage,
        reason_code=reason_code,
        task_id=task.id,
        workflow_namespace=task.workflow_namespace,
        workflow_name=task.task_name,
        workflow_version=task.definition_version,
        step_id=state_id,
        invoked_step_id=step.id,
        step_kind=step.kind,
        agent_mode=step.agent_mode,
        step_attempt=state.attempts,
        iteration_number=(
            max(1, state.loop.current_iteration) if state.loop is not None else 1
        ),
        execution_id=execution_id,
        error_type=type(error).__name__,
        message=persisted_message,
        message_truncated=len(message) > len(persisted_message),
        issues=issues,
    )
    # `WorkflowAgentPreparationTimeoutError` 由模型协议层携带最近一次首因。完整模型
    # messages、Tool Schema 和原始 arguments 已由 WorkflowAgent 专用日志保存；Engine
    # 这里继续记录其尝试计数，同时把本层拥有的完整异常对象放进同一个 JSON。
    preparation_timeout = (
        error if isinstance(error, WorkflowAgentPreparationTimeoutError) else None
    )
    last_protocol_error = (
        preparation_timeout.last_protocol_error
        if preparation_timeout is not None
        else None
    )
    last_protocol_error_text = (
        str(last_protocol_error) if last_protocol_error is not None else ""
    )
    logger.error(
        json_log(
            "workflow_engine_step_failure",
            task_id=task.id,
            workflow_namespace=task.workflow_namespace,
            workflow_name=task.task_name,
            workflow_version=task.definition_version,
            step_id=state_id,
            invoked_step_id=step.id,
            step_kind=step.kind.value,
            agent_mode=(step.agent_mode.value if step.agent_mode is not None else None),
            step_attempt=state.attempts,
            execution_id=execution_id,
            stage=stage,
            failure=failure.model_dump(mode="json"),
            exception=exception_diagnostic(error),
            handler_context=(
                handler_context.model_dump(mode="json")
                if handler_context is not None
                else None
            ),
            validated_skill_input=(
                handler_context.prepared_input if handler_context is not None else None
            ),
            protocol_attempt=(
                preparation_timeout.protocol_attempt
                if preparation_timeout is not None
                else None
            ),
            maximum_protocol_attempts=(
                preparation_timeout.maximum_protocol_attempts
                if preparation_timeout is not None
                else None
            ),
            consecutive_tool_json_errors=(
                preparation_timeout.consecutive_tool_json_errors
                if preparation_timeout is not None
                else None
            ),
            last_protocol_error={
                "type": (
                    type(last_protocol_error).__name__
                    if last_protocol_error is not None
                    else None
                ),
                "length": (
                    len(last_protocol_error_text)
                    if last_protocol_error is not None
                    else None
                ),
            },
        )
    )
    return failure


def _log_task_failure(
    *,
    task: TaskInstance,
    stage: str,
    reason_code: str,
    error: BaseException,
    loop: LoopExecution | None = None,
    step: WorkflowStep | None = None,
    diagnostic_context: Mapping[str, Any] | None = None,
) -> WorkflowFailure:
    """记录没有普通 Handler execution lease 的任务级失败。

    ``_log_step_failure`` 负责 Skill、Dispatch、Subworkflow 创建等具体 DAG Step；但
    Workflow Convergence 还会在 Supervisor 上执行结果合同校验、Evaluator 和 Human
    prompt builder。这些操作失败时没有真实 ``WorkflowStep``，不能为了复用旧函数伪造
    Step ID。否则上层虽然能看到错误，却会被一个根本不存在的节点误导。

    本函数与 ``_log_step_failure`` 使用同一个 ``WorkflowFailure`` 持久化合同，并打印
    独立的 ``workflow_engine_task_failure``。日志按项目“诊断完整性优先”要求保存完整
    Task 快照和调用方提供的 Candidate、Run、Policy 等现场；持久化根因仍只保存体积受控
    的身份和异常摘要。父任务后续只能复制返回对象，不能重建新的 failure_id。
    """

    normalized_stage = stage.strip()
    normalized_reason_code = reason_code.strip()
    if not normalized_stage:
        raise ValueError("workflow task failure stage must not be empty")
    if not normalized_reason_code:
        raise ValueError("workflow task failure reason_code must not be empty")
    message = str(error) or type(error).__name__
    persisted_message = message[:100_000]
    state = task.steps.get(step.id) if step is not None else None
    failure = WorkflowFailure(
        stage=normalized_stage,
        reason_code=normalized_reason_code,
        task_id=task.id,
        workflow_namespace=task.workflow_namespace,
        workflow_name=task.task_name,
        workflow_version=task.definition_version,
        step_id=step.id if step is not None else None,
        invoked_step_id=step.id if step is not None else None,
        step_kind=step.kind if step is not None else None,
        agent_mode=step.agent_mode if step is not None else None,
        step_attempt=state.attempts if state is not None else 0,
        iteration_number=max(
            1,
            (
                loop.current_iteration
                if loop is not None
                else task.workflow_iteration or 1
            ),
        ),
        execution_id=state.execution_id if state is not None else None,
        error_type=type(error).__name__,
        message=persisted_message,
        message_truncated=len(message) > len(persisted_message),
    )
    logger.error(
        json_log(
            "workflow_engine_task_failure",
            task_id=task.id,
            workflow_namespace=task.workflow_namespace,
            workflow_name=task.task_name,
            workflow_version=task.definition_version,
            execution_kind=task.execution_kind.value,
            stage=normalized_stage,
            reason_code=normalized_reason_code,
            failure=failure.model_dump(mode="json"),
            exception=exception_diagnostic(error),
            loop=(loop.model_dump(mode="json") if loop is not None else None),
            step=(step.model_dump(mode="json") if step is not None else None),
            task_snapshot=task.model_dump(mode="json"),
            diagnostic_context=dict(diagnostic_context or {}),
        )
    )
    return failure


@dataclass(frozen=True, slots=True)
class _AdvanceOutcome:
    """一次单任务推进的内部结果。

    子任务 ID 由外层迭代队列继续处理，刻意不在这里递归调用 ``advance``，从而
    让任意有限层级的定义不会消耗 Python 调用栈。
    """

    task: TaskInstance
    created_child_ids: tuple[str, ...] = ()


@dataclass(slots=True)
class _LeaseHeartbeatState:
    """同一波 Handler 与其后台心跳之间共享的最新持久化快照。"""

    task: TaskInstance
    lost: bool = False


@dataclass(slots=True)
class _EvaluationHeartbeatState:
    """Evaluator 调用与后台续租共享的最新任务快照。

    Handler 和 Evaluator 使用两套独立 lease。若把二者共用一个结构，恢复代码很容易
    拿 ``execution_id`` 去围栏评价，或让 AI 评价的长调用错误续约某个已经结束的
    Handler。本对象只在一次内存调用中存在；真正可恢复的身份保存在
    ``LoopExecution.evaluation_id`` 和 Repository 中。
    """

    task: TaskInstance
    lost: bool = False


class _LoopBudgetExhausted(RuntimeError):
    """开始下一轮前发现局部或根 Loop 预算已经用尽。"""


class WorkflowEngine:
    """以有界、持久化波次推进版本固定的任务 DAG 与其子任务树。

    ``max_subworkflow_depth`` 防止异常配置或未来运行时扩图无限增加任务树；
    ``max_task_transitions`` 则限制一次 ``advance`` 在父子任务之间传播的次数。
    静态定义还会在装配期拒绝跨定义环，因此两道限制是运行时保险丝，而非正常
    控制流。
    """

    def __init__(
        self,
        *,
        definitions: list,
        agents: WorkflowAgentRegistry,
        evaluators: EvaluatorRegistryCollection,
        repository: TaskRepository,
        focus_repository: TaskFocusRepository | None = None,
        effect_ledger: ExternalEffectLedger | None = None,
        namespace_dependencies: Mapping[str, Iterable[str]] | None = None,
        execution_policy: ExecutionPolicy | None = None,
        executor: WorkflowStepExecutor | None = None,
        max_subworkflow_depth: int = 16,
        max_task_transitions: int = 128,
    ) -> None:
        if max_subworkflow_depth < 1:
            raise ValueError("max_subworkflow_depth must be at least 1")
        if max_task_transitions < 1:
            raise ValueError("max_task_transitions must be at least 1")
        # DefinitionRegistry 同时验证精确三元组引用、Workflow 命名空间调用方向和
        # 跨定义环。若 Engine 绕过这项校验，公共 Workflow 与垂直 Workflow 的依赖
        # 边界只能在执行期碰运气，错误配置可能在任务已经持久化后才暴露。
        self._definitions = DefinitionRegistry(
            definitions,
            namespace_dependencies=namespace_dependencies,
        )
        # AgentRegistry 是 Skill/Dispatch 可见范围的唯一入口。Engine 不能保存一张全局
        # SkillRegistry，否则同一进程中的父、子或并列工作流又会相互解析 Handler。
        self._agents = agents
        # Evaluator 与 WorkflowAgent 一样按 TaskDefinition 的精确三元组隔离。Engine
        # 只保存 Collection，不保存进程级 Rule/Prompt 表；否则一个 Workflow 可能在
        # 没有声明能力的情况下调用另一个 Workflow 的人工审核或外部评价器。
        self._evaluators = evaluators
        for definition in definitions:
            self._agents.get(
                definition.workflow_namespace,
                definition.name,
                definition.version,
            )
            self._evaluators.get(
                definition.workflow_namespace,
                definition.name,
                definition.version,
            )
        self._control = TaskStateController()
        # Engine 只负责拓扑、租约与持久化围栏。默认执行器在一个受限并发槽位中完成
        # “LLM 预处理 + 当前 scope Handler 调用”；自定义执行器也必须接收 Agent，
        # 不能绕过 scope 直接拿全局 Handler。
        self._execution_policy = execution_policy or ExecutionPolicy()
        self._executor = executor or AgentStepExecutor(policy=self._execution_policy)
        self._repository = repository
        self._tree = TaskTreeOrchestrator(
            repository=repository,
            definitions=self._definitions,
            control=self._control,
            max_subworkflow_depth=max_subworkflow_depth,
        )
        # 焦点不参与 DAG 的 CAS 快照，也不允许影响执行。未注入持久化后端时仍提供
        # 本地开发可用的实现；生产宿主应注入 SqlTaskFocusRepository。
        self._focus_repository = focus_repository or InMemoryTaskFocusRepository()
        # 外部副作用账本与 task 状态快照分离：它记录 provider-facing intent 和
        # 补偿状态，而 Engine 永远不自动重放或执行补偿。
        self._effect_ledger = effect_ledger or InMemoryExternalEffectLedger()
        # 记忆目录按 task_domain 在应用启动期注册。Engine 只保存只读 Coordinator，
        # 不知道保险、医疗等具体模块，也不提供正式记忆写入入口。使用映射而不是单个
        # 全局对象，可防止同一 Engine 被多个垂直 WorkflowTaskService 复用时串用目录。
        self._memory_coordinators: dict[str, TaskMemoryCoordinator] = {}
        self._max_task_transitions = max_task_transitions

    def register_memory_coordinator(
        self,
        *,
        task_domain: str,
        coordinator: TaskMemoryCoordinator,
    ) -> None:
        """在服务启动期为一个 ``task_domain`` 注册唯一的任务记忆协调组件。

        该方法由 ``WorkflowTaskService`` 构造过程调用，不是运行时热更新接口。同一领域
        重复注册会被拒绝，避免部分任务使用旧目录、部分任务使用新目录。目录本身已经
        由 ``SubjectMemoryCatalog`` 冻结；注册完成后，带主体的根任务只在创建前自动
        采集一次记忆。Workflow 节点不能补写或更换 ``subject_id``，否则同一任务的前后
        节点可能读取不同业务目标。
        """

        normalized_domain = task_domain.strip()
        if not normalized_domain:
            raise ValueError("task_domain must not be empty")
        if not isinstance(coordinator, TaskMemoryCoordinator):
            raise TypeError("coordinator must be TaskMemoryCoordinator")
        if normalized_domain in self._memory_coordinators:
            raise ValueError(
                f"task memory coordinator already registered: {normalized_domain}"
            )
        self._memory_coordinators[normalized_domain] = coordinator

    async def _capture_memory_context(
        self,
        *,
        task_domain: str,
        owner_id: str,
        subject_id: str,
    ) -> TaskMemoryContext | None:
        """使用当前领域目录采集快照；未装配记忆能力时明确返回 ``None``。"""

        coordinator = self._memory_coordinators.get(task_domain)
        if coordinator is None:
            return None
        return await coordinator.capture(owner_id=owner_id, subject_id=subject_id)

    async def _memory_context_for_task(
        self,
        task: TaskInstance,
    ) -> TaskMemoryContext | None:
        """读取当前任务树根实例冻结的记忆，不向 child 或 Run 复制持久化数据。

        根任务直接返回自己的 ``memory_context``。Subworkflow child 与 WORKFLOW_RUN 只
        保存 ``root_task_id``，执行到 Handler、Rule 或 Agent 前再按 owner/task_domain
        读取根任务。Repository 的隔离条件仍然完整生效，不能用一个已知 root ID 跨
        owner 或跨领域取得记忆。
        """

        root_id = task.root_task_id or task.id
        if root_id == task.id:
            return (
                task.memory_context.model_copy(deep=True)
                if task.memory_context is not None
                else None
            )
        root = await self._load_required(
            root_id,
            task.owner_id,
            task.task_domain,
        )
        if root.root_task_id != root.id:
            raise WorkflowStateError(
                f"task tree root has invalid root_task_id: {root.id}"
            )
        return (
            root.memory_context.model_copy(deep=True)
            if root.memory_context is not None
            else None
        )

    async def start(
        self,
        *,
        workflow_namespace: str,
        task_domain: str,
        task_name: str,
        owner_id: str,
        subject_id: str | None = None,
        thread_id: str | None = None,
        input_data: dict[str, Any] | None = None,
        definition_version: str | None = None,
    ) -> TaskInstance:
        """创建并持久化一个尚未执行的根任务。

        使用时机：当业务层已经确定任务名称、所有者和初始事实，准备开始一条新的
        工作流时调用。``input_data`` 应是本次任务启动时可信的输入快照；若需要在
        已有工作流中派生子任务，应在定义中声明 ``SUBWORKFLOW``，而不是调用本方法。

        执行内容：引擎按 ``workflow_namespace``、``task_name`` 和可选的
        ``definition_version`` 查找已验证的 DAG，先由 ``TaskDefinition.input_model``
        校验并规范化 ``input_data``，再为每个步骤建立 ``PENDING`` 状态，并把
        ``task_domain``、所有者、主体、会话和输入快照一并写入 Repository。该方法只
        创建根任务，不调用任何 Skill，也不创建子工作流；受管子任务只能在
        ``advance`` 执行到 ``SUBWORKFLOW`` 步骤时经由 ``attach_children`` 原子创建，
        因此其父步骤、根任务、领域和深度信息不会被伪造。

        结果与后续：返回已持久化的 ``READY`` 任务快照。调用方通常应立即使用返回
        的 ``task.id`` 调用 ``advance``，将当前可执行步骤推进到完成或某个等待状态；
        若只需稍后执行，可以安全保存该 ID 并在后续进程或对话轮次继续推进。
        """

        # 先确认任务定义真实存在，再访问任何主体记忆模块。无效任务名或版本不能借启动
        # 请求触发与该任务无关的 Repository 读取。
        definition = self._definitions.get(
            workflow_namespace,
            task_name,
            definition_version,
        )
        normalized_subject_id = None
        if subject_id is not None:
            normalized_subject_id = subject_id.strip()
            if not normalized_subject_id:
                raise ValueError("subject_id must not be empty")
        # 先读取全部模块，再创建 TaskInstance。这样 Repository 中不会出现一个已经绑定
        # subject_id、却因为模块读取失败而缺少可信记忆上下文的半成品根任务。未装配目录
        # 的领域仍可正常创建无记忆任务，显式空目录则会保存 modules={} 的上下文。
        memory_context = (
            await self._capture_memory_context(
                task_domain=task_domain,
                owner_id=owner_id,
                subject_id=normalized_subject_id,
            )
            if normalized_subject_id is not None
            else None
        )
        task = TaskInstance.from_definition(
            definition,
            task_domain=task_domain,
            owner_id=owner_id,
            subject_id=normalized_subject_id,
            memory_context=memory_context,
            thread_id=thread_id,
            input_data=input_data,
        )
        return await self._repository.create(task)

    async def refresh_memory_context(
        self,
        task_id: str,
        *,
        owner_id: str,
        task_domain: str,
    ) -> TaskInstance:
        """在领域正式记忆提交成功后，显式重采集根任务记忆上下文。

        普通 ``advance`` 从不调用本方法。它只供已经完成领域校验、用户确认和正式写入
        的应用代码使用，例如客户明确补充档案后继续同一份保障检视。刷新会产生新的
        ``TaskInstance.revision``；SQL Repository 的追加事件仍保留旧 revision 的完整
        ``memory_context``，因此审计时可以还原每个步骤当时使用的资料版本。

        第一版只允许刷新实际处于 ``WAITING_INPUT`` 的纯只读根任务：定义中的每个节点
        都必须是没有 Node Convergence 的普通 Skill，且 ``side_effect`` 只能是
        ``NONE`` 或 ``READ``。Engine 会取消旧 INPUT 交互，并把整张 DAG 恢复为
        ``PENDING``，确保已经完成的上游节点和其它并行节点也基于同一版新记忆重算。
        如果只重跑等待节点，最终结果可能混用刷新前后的事实。

        Subworkflow child、WORKFLOW_RUN、Dispatch、带 Loop 或外部写入的任务不能在原 ID
        上安全重跑：它们可能拥有独立血缘、评价历史或已经发生的外部操作。此类流程应
        启动新任务，而不是让公共层猜测如何回滚。这里也不会伪造 ``input_patch`` 或把
        系统记忆塞回业务输入；若新资料仍不足，重新执行的 Handler 会生成新的精确请求。
        """

        selected = await self._load_required(task_id, owner_id, task_domain)
        root_id = selected.root_task_id or selected.id
        if root_id != selected.id:
            raise WorkflowStateError(
                "memory context refresh only supports the root task"
            )
        root = selected
        if root.subject_id is None:
            raise WorkflowStateError("memory context refresh requires a bound subject")
        if root.status.terminal or selected.status.terminal:
            raise WorkflowStateError(
                "a terminal task cannot refresh its memory context"
            )
        waiting_states = [
            state
            for state in selected.steps.values()
            if state.status is StepStatus.WAITING_INPUT
        ]
        if not waiting_states:
            raise WorkflowStateError(
                "memory context refresh requires the actual task waiting for input"
            )
        if selected.execution_kind is not TaskExecutionKind.DIRECT:
            raise WorkflowStateError(
                "memory context refresh only supports a direct workflow task"
            )
        definition = self._definitions.get(
            selected.workflow_namespace,
            selected.task_name,
            selected.definition_version,
        )
        agent = self._agents.get(
            selected.workflow_namespace,
            selected.task_name,
            selected.definition_version,
        )
        for step in definition.steps:
            if step.kind is not WorkflowStepKind.SKILL or step.convergence is not None:
                raise WorkflowStateError(
                    "memory context refresh requires plain skill steps without loops"
                )
            skill_definition = agent.skill_definition(
                step.skill or "",
                step.skill_version,
            )
            if skill_definition.side_effect not in {
                SideEffectLevel.NONE,
                SideEffectLevel.READ,
            }:
                raise WorkflowStateError(
                    "memory context refresh cannot rerun a workflow with write effects"
                )
        context = await self._capture_memory_context(
            task_domain=root.task_domain,
            owner_id=root.owner_id,
            subject_id=root.subject_id,
        )
        if context is None:
            raise WorkflowStateError(
                f"task domain has no registered memory catalog: {root.task_domain}"
            )
        root.memory_context = context

        # 正式记忆提交并不等于用户回答了某个 input_data 字段，因此旧交互只能取消，
        # 不能标记为 RESOLVED 或保存虚假的回答指纹。整张纯只读 DAG 都恢复为 PENDING：
        # 已完成步骤同样可能读取过旧记忆，只重做 WAITING_INPUT 节点会产生混合版本结果。
        for state in selected.steps.values():
            self._control.cancel_step_interactions(
                selected,
                state,
                reason="formal subject memory was refreshed",
            )
            state.status = StepStatus.PENDING
            state.input_requests = ()
            # output 同时可能是已完成 Candidate 或未完成 continuation_state；两者都基于
            # 旧记忆。业务 input_data 仍完整保留，因此清空步骤结果不会丢掉已经正式回答
            # 的业务字段，只会要求 Handler/Agent 从新的可信事实重新计算。
            state.output = {}
            state.agent_decision = None
            state.subworkflow_handoff_decision = None
            state.confirmation_request = None
            state.dispatch_decision = None
            state.selection_request = None
            state.child_task_id = None
            state.child_task_status = None
            state.error = None
            state.execution_id = None
            state.idempotency_key = None
            state.lease_expires_at = None
            state.last_heartbeat_at = None
            state.attempt_started_at = None
            state.updated_at = utc_now()
        selected.output_data = {}
        selected.result_data = {}
        selected.result_confirmation_request = None
        selected.error = None
        self._control.refresh_summary_status(selected)
        # ``refresh_summary_status`` 把“全部步骤均为 PENDING、但当前方法尚未调度”归约为
        # BLOCKED；对显式重启入口而言，这一稳定状态应对外表示为 READY，告诉调用方下一
        # 次 advance 可以从 DAG 开头认领节点。后续真正无法推进时仍由 Engine 重新归约。
        if selected.status is TaskStatus.BLOCKED:
            selected.status = TaskStatus.READY

        return await self._save(root)

    async def get(
        self, task_id: str, *, owner_id: str, task_domain: str
    ) -> TaskInstance | None:
        """按所有者与任务领域读取一个任务。

        ``task_domain`` 是必选过滤条件而不是返回后的内存断言；Repository 必须在读取
        权威快照前同时应用它与 ``owner_id``。不存在、所有者不匹配和领域不匹配均返回
        ``None``，避免调用方使用已知 ID 探测其它垂直领域任务。
        """

        return await self._repository.get(
            task_id,
            owner_id=owner_id,
            task_domain=task_domain,
        )

    async def list(
        self,
        *,
        owner_id: str,
        task_domain: str,
        subject_id: str | None = None,
        thread_id: str | None = None,
    ) -> list[TaskInstance]:
        """列出某一所有者和任务领域的任务，可按主体与线程继续筛选。"""

        return await self._repository.list(
            owner_id=owner_id,
            task_domain=task_domain,
            subject_id=subject_id,
            thread_id=thread_id,
        )

    async def list_page(
        self,
        *,
        owner_id: str,
        task_domain: str,
        subject_id: str | None = None,
        thread_id: str | None = None,
        page_size: int = 50,
        cursor: TaskListCursor | None = None,
    ) -> TaskListPage:
        """以稳定 seek cursor 分页列出某一 owner 的任务，不加载完整结果集。"""

        return await self._repository.list_page(
            owner_id=owner_id,
            task_domain=task_domain,
            subject_id=subject_id,
            thread_id=thread_id,
            page_size=page_size,
            cursor=cursor,
        )

    async def get_external_effects(
        self, task_id: str, *, owner_id: str, task_domain: str
    ) -> tuple[ExternalEffectRecord, ...]:
        """读取任务的独立外部副作用账本，不改变工作流状态。"""

        await self._load_required(task_id, owner_id, task_domain)
        return await self._effect_ledger.list_for_task(
            owner_id=owner_id,
            task_id=task_id,
        )

    async def get_pending_external_evaluations(
        self,
        task_id: str,
        *,
        owner_id: str,
        task_domain: str,
        include_task_tree: bool = True,
    ) -> tuple[ExternalEvaluationRequest, ...]:
        """读取当前任务或受管任务树中等待外部回调的评价请求。

        ExternalEvaluator 的网络、队列、认证和签名由宿主 Adapter 负责；Engine 只提供
        已经持久化且带 ``evaluation_id + candidate_revision`` 围栏的请求。默认遍历整棵
        业务任务树，是因为真正等待的对象可能是 Subworkflow Supervisor 或它的内部
        WORKFLOW_RUN。返回的每个 ``ExternalEvaluationRequest.task_id`` 都是提交结果时
        应使用的实际任务 ID，调用方不能用根 ID 替代。

        本方法只读，不会重新发送请求，也不会刷新 lease。已结束、已经回调或状态与请求
        不一致的 Loop 不会被当成 Pending 返回。
        """

        selected = await self._repository.get(
            task_id,
            owner_id=owner_id,
            task_domain=task_domain,
        )
        if selected is None:
            return ()
        tasks = (
            await self.get_task_tree(
                task_id,
                owner_id=owner_id,
                task_domain=task_domain,
            )
            if include_task_tree
            else (selected,)
        )
        pending: list[ExternalEvaluationRequest] = []
        for task in tasks:
            loops = [
                *(
                    state.loop
                    for state in task.steps.values()
                    if state.loop is not None
                ),
                *([task.workflow_loop] if task.workflow_loop is not None else []),
            ]
            for loop in loops:
                request = loop.pending_external_request
                if (
                    loop.status is LoopStatus.WAITING_EXTERNAL_EVALUATION
                    and request is not None
                ):
                    pending.append(request)
        return tuple(
            sorted(
                pending,
                key=lambda item: (
                    item.created_at,
                    item.task_id,
                    item.loop_id,
                    item.evaluation_id,
                ),
            )
        )

    async def submit_external_evaluation(
        self,
        task_id: str,
        *,
        owner_id: str,
        task_domain: str,
        outcome: EvaluationOutcome,
        max_waves: int = 32,
        max_task_transitions: int | None = None,
    ) -> TaskInstance:
        """提交 ExternalEvaluator 的结构化结果并继续推进任务。

        这是核心服务接口，不假设 HTTP、签名或某一种消息队列。宿主 Adapter 在完成自己
        的认证后调用它；Engine 再核对 ``evaluation_id``、Evaluator 引用和
        ``candidate_revision``。迟到的旧 Candidate、错误 Composite 子项和不同内容的
        重复回调都会被拒绝；完全相同且已经持久化的回调则幂等返回当前快照。
        """

        task = await self._load_required(task_id, owner_id, task_domain)
        match: tuple[WorkflowStep | None, LoopExecution] | None = None
        if (
            task.workflow_loop is not None
            and task.workflow_loop.pending_external_request is not None
            and task.workflow_loop.pending_external_request.evaluation_id
            == outcome.evaluation_id
        ):
            match = (None, task.workflow_loop)
        if match is None:
            definition = self._definitions.get(
                task.workflow_namespace,
                task.task_name,
                task.definition_version,
            )
            by_id = {step.id: step for step in definition.steps}
            for step_id, state in task.steps.items():
                if (
                    state.loop is not None
                    and state.loop.pending_external_request is not None
                    and state.loop.pending_external_request.evaluation_id
                    == outcome.evaluation_id
                ):
                    match = (by_id[step_id], state.loop)
                    break
        if match is None:
            if self._contains_evaluation_outcome(task, outcome):
                return task
            raise WorkflowStateError(
                "external evaluation does not match a pending request: "
                f"{outcome.evaluation_id}"
            )
        step, loop = match
        request = loop.pending_external_request
        assert request is not None
        if loop.status is not LoopStatus.WAITING_EXTERNAL_EVALUATION:
            raise WorkflowStateError("loop is not waiting for external evaluation")
        mismatched = []
        if outcome.evaluator != request.evaluator:
            mismatched.append("evaluator")
        if outcome.candidate_revision != request.candidate_revision:
            mismatched.append("candidate_revision")
        if loop.candidate_hash != request.candidate_hash:
            mismatched.append("candidate_hash")
        if mismatched:
            raise WorkflowStateError(
                "external evaluation does not match pending request fields: "
                + ", ".join(mismatched)
            )
        _definition, _resolved_step, policy = self._loop_policy(task, loop)
        registry = self._evaluators.get(
            task.workflow_namespace,
            task.task_name,
            task.definition_version,
        )
        main = registry.get(policy.evaluator)
        composite_component = (
            main.kind is EvaluatorKind.COMPOSITE and loop.evaluator_cursor > 0
        )
        if composite_component:
            index = loop.evaluator_cursor - 1
            if (
                index >= len(main.evaluators)
                or main.evaluators[index] != outcome.evaluator
            ):
                raise WorkflowStateError(
                    "external evaluation does not match the active composite component"
                )
            expected_id = composite_component_evaluation_id(
                loop.evaluation_id or "",
                index,
            )
            if outcome.evaluation_id != expected_id:
                raise WorkflowStateError(
                    "external evaluation has an invalid composite component id"
                )
            task = await self._account_evaluation_outcomes(
                task,
                step=step,
                loop=loop,
                outcomes=(outcome,),
                source="external evaluator callback",
            )
            loop.partial_evaluations = (*loop.partial_evaluations, outcome)
            loop.pending_external_request = None
            loop.status = LoopStatus.CANDIDATE_READY
            loop.updated_at = utc_now()
            self._current_iteration_record(
                loop
            ).status = IterationStatus.CANDIDATE_READY
            if step is not None:
                task.steps[step.id].status = StepStatus.EVALUATING
            self._control.refresh_summary_status(task)
        else:
            if outcome.evaluation_id != request.evaluation_id:
                raise WorkflowStateError(
                    "external evaluation_id does not match pending request"
                )
            task = await self._account_evaluation_outcomes(
                task,
                step=step,
                loop=loop,
                outcomes=(outcome,),
                source="external evaluator callback",
            )
            loop.pending_external_request = None
            await self._apply_evaluation_dispatch(
                task,
                step=step,
                policy=policy,
                loop=loop,
                dispatch=EvaluationDispatch(outcome=outcome),
            )
        task = await self._save(task)
        if task.status.terminal:
            if task.status is TaskStatus.FAILED:
                return await self._fail_and_cancel_descendants(task)
            return task
        return await self.advance(
            task.id,
            owner_id=owner_id,
            task_domain=task_domain,
            max_waves=max_waves,
            max_task_transitions=max_task_transitions,
        )

    @classmethod
    def _contains_evaluation_outcome(
        cls,
        task: TaskInstance,
        expected: EvaluationOutcome,
    ) -> bool:
        """判断完全相同的 External 回调是否已经进入持久化审计。"""

        def contains(outcome: EvaluationOutcome | None) -> bool:
            if outcome is None:
                return False
            return outcome == expected or any(
                contains(component) for component in outcome.component_outcomes
            )

        loops = [
            *(state.loop for state in task.steps.values() if state.loop is not None),
            *([task.workflow_loop] if task.workflow_loop is not None else []),
        ]
        return any(
            contains(record.evaluation)
            or any(partial == expected for partial in loop.partial_evaluations)
            for loop in loops
            for record in loop.iterations
        )

    async def begin_effect_compensation(
        self,
        task_id: str,
        *,
        owner_id: str,
        task_domain: str,
        step_id: str,
        iteration_number: int,
        effect_name: str,
    ) -> ExternalEffectRecord:
        """显式记录补偿 intent；调用方随后自行使用返回的稳定 key 调用提供方。"""

        await self._load_required(task_id, owner_id, task_domain)
        return await self._effect_ledger.begin_compensation(
            owner_id=owner_id,
            task_id=task_id,
            step_id=step_id,
            iteration_number=iteration_number,
            effect_name=effect_name,
        )

    async def complete_effect_compensation(
        self,
        task_id: str,
        *,
        owner_id: str,
        task_domain: str,
        step_id: str,
        iteration_number: int,
        effect_name: str,
        succeeded: bool,
        external_reference: str | None = None,
        error: str = "",
    ) -> ExternalEffectRecord:
        """记录由领域代码实际执行的补偿结果；Engine 从不替调用方调用提供方。"""

        await self._load_required(task_id, owner_id, task_domain)
        return await self._effect_ledger.complete_compensation(
            owner_id=owner_id,
            task_id=task_id,
            step_id=step_id,
            iteration_number=iteration_number,
            effect_name=effect_name,
            succeeded=succeeded,
            external_reference=external_reference,
            error=error,
        )

    async def get_task_tree(
        self, task_id: str, *, owner_id: str, task_domain: str
    ) -> tuple[TaskInstance, ...]:
        """返回包含指定任务的受管任务树，根任务排在第一位。

        任务树包含 ``SUBWORKFLOW`` 创建的业务调用边，也包含 Workflow Convergence 的
        Supervisor/Run 血缘。传入任意普通 child、Supervisor 或 ``WORKFLOW_RUN`` ID
        时都会先定位根任务，再返回该根下的全部受管记录；不存在或无权访问时返回空
        元组。该查询结果可直接用于展示树状进度、每轮 Run 和父级状态传播。
        """

        selected = await self._repository.get(
            task_id,
            owner_id=owner_id,
            task_domain=task_domain,
        )
        if selected is None:
            return ()
        tasks = await self._repository.list_tree(
            selected.root_task_id or selected.id,
            owner_id=owner_id,
            task_domain=task_domain,
        )
        by_id = {task.id: task for task in tasks}
        root = by_id.get(selected.root_task_id or selected.id, selected)
        return tuple(TaskTreeOrchestrator.managed_subtree_from_snapshot(root, tasks))

    async def set_focus(
        self,
        task_id: str,
        *,
        owner_id: str,
        task_domain: str,
        scope_id: str,
    ) -> WorkflowTaskFocus:
        """将一个 owner 在宿主会话范围内的焦点切换到指定任务。

        该操作只验证任务所有权并保存导航状态；它不调用 ``advance``，也不要求目标
        一定正等待交互，因此 UI 可以先切换查看父任务、再切到真正等待的 child。
        """

        await self._load_required(task_id, owner_id, task_domain)
        return await self._focus_repository.set(
            WorkflowTaskFocus(
                owner_id=owner_id,
                task_domain=task_domain,
                scope_id=scope_id,
                task_id=task_id,
            )
        )

    async def get_focus(
        self, *, owner_id: str, task_domain: str, scope_id: str
    ) -> WorkflowTaskFocus | None:
        """读取领域内会话焦点；任务被外部清理时自动移除悬挂指针。"""

        focus = await self._focus_repository.get(
            owner_id=owner_id,
            task_domain=task_domain,
            scope_id=scope_id,
        )
        if focus is None:
            return None
        if (
            await self._repository.get(
                focus.task_id,
                owner_id=owner_id,
                task_domain=task_domain,
            )
            is not None
        ):
            return focus
        await self._focus_repository.clear(
            owner_id=owner_id,
            task_domain=task_domain,
            scope_id=scope_id,
        )
        return None

    async def clear_focus(
        self, *, owner_id: str, task_domain: str, scope_id: str
    ) -> None:
        """清除指定任务领域与宿主会话的焦点，不影响任务生命周期。"""

        await self._focus_repository.clear(
            owner_id=owner_id,
            task_domain=task_domain,
            scope_id=scope_id,
        )

    async def get_pending_interactions(
        self,
        task_id: str,
        *,
        owner_id: str,
        task_domain: str,
        include_task_tree: bool = True,
    ) -> tuple[WorkflowInteraction, ...]:
        """读取可展示的统一交互投影，默认覆盖受管任务树。

        传入根或 child ID 均可；默认会定位根并返回树中每个实际等待任务的交互。这样
        Agent/UI 能先展示总览，再以交互记录自带的 ``task_id`` 精确投递下一轮回答。
        读取不改变持久化状态。交互记录在步骤进入等待状态时已持久化，返回值按
        创建时间、任务、步骤和交互 ID 排序，使界面与调用方在并发读取时获得稳定
        的展示顺序。
        """

        selected = await self._repository.get(
            task_id,
            owner_id=owner_id,
            task_domain=task_domain,
        )
        if selected is None:
            return ()
        tasks = (
            await self.get_task_tree(
                task_id,
                owner_id=owner_id,
                task_domain=task_domain,
            )
            if include_task_tree
            else (selected,)
        )
        interactions = [
            interaction
            for task in tasks
            for interaction in self._control.pending_interactions_for(task)
        ]
        return tuple(
            sorted(
                interactions,
                # Workflow Review/Confirmation 没有普通 step_id。排序键统一投影为空串，
                # 避免同一时间的 Node 与 Workflow 交互比较 ``str`` 和 ``None``。
                key=lambda item: (
                    item.created_at,
                    item.task_id,
                    item.step_id or "",
                    item.id,
                ),
            )
        )

    async def get_focused_interactions(
        self, *, owner_id: str, task_domain: str, scope_id: str
    ) -> tuple[WorkflowInteraction, ...]:
        """按当前焦点读取树级待交互项；未选择焦点时返回空元组。"""

        focus = await self.get_focus(
            owner_id=owner_id,
            task_domain=task_domain,
            scope_id=scope_id,
        )
        if focus is None:
            return ()
        return await self.get_pending_interactions(
            focus.task_id,
            owner_id=owner_id,
            task_domain=task_domain,
            include_task_tree=True,
        )

    async def _load_required(
        self, task_id: str, owner_id: str, task_domain: str
    ) -> TaskInstance:
        """在 owner 与 task_domain 双重隔离范围内读取必需任务。"""

        task = await self._repository.get(
            task_id,
            owner_id=owner_id,
            task_domain=task_domain,
        )
        if task is None:
            raise KeyError(f"task not found: {task_id}")
        return task

    async def _save(self, task: TaskInstance) -> TaskInstance:
        """更新时间并以该快照 revision 执行一次 CAS 保存。"""

        task.updated_at = utc_now()
        return await self._repository.save(task, expected_revision=task.revision)

    async def _save_many(self, tasks: list[TaskInstance]) -> tuple[TaskInstance, ...]:
        """一次原子 CAS 中保存多项已改变的任务快照。"""

        for task in tasks:
            task.updated_at = utc_now()
        return await self._repository.save_many(tuple(tasks))

    def _apply_interaction_responses(
        self,
        task: TaskInstance,
        responses: dict[str, WorkflowInteractionResponse],
    ) -> bool:
        """精确消费交互答复，并将其归约为当前任务快照。

        Dispatch 的候选白名单属于当前 ``TaskDefinition`` 的 ``WorkflowToolScope``。
        因此即使输入交互和 Dispatch 选择都由通用控制器处理，真正校验选择时仍必须先
        依据任务快照解析其专属 ``WorkflowAgent``；不能使用进程级 Dispatch 表兜底。

        返回值表示是否实际应用了至少一项新回答。全部都是完全相同的幂等重放时返回
        `False`，让 `_advance_one()` 直接返回当前权威快照，不再次调度 DAG。
        """

        agent = self._agents.get(
            task.workflow_namespace,
            task.task_name,
            task.definition_version,
        )
        definition = self._definitions.get(
            task.workflow_namespace,
            task.task_name,
            task.definition_version,
        )
        dispatch = DispatchCoordinator(
            dispatches=agent.dispatches,
            control=self._control,
        )
        applied = self._control.apply_interaction_responses(
            task,
            responses,
            definition=definition,
            # Dispatch 的选择校验和决策写入由协调器统一负责；控制器只处理交互
            # 生命周期，避免两处代码分别修改同一 Dispatch 步骤状态。
            apply_dispatch_selections=dispatch.apply_selections,
            # Human Review 和 Convergence 接受后的 Confirmation 会改变
            # LoopExecution、IterationRecord 与正式结果。Controller 只验证交互身份并
            # 保存回答指纹，真正的 Loop 归约必须回到 Engine，避免旧的物理节点回退
            # 逻辑重新混入通用交互层。
            apply_loop_interaction=self._apply_loop_interaction_response,
        )
        if applied:
            steps_by_id = {step.id: step for step in definition.steps}
            for interaction_id, response in responses.items():
                interaction = task.interactions.get(interaction_id)
                if (
                    interaction is None
                    or interaction.kind.value != "confirmation"
                    or response.approved is not False
                    or interaction.loop_id is not None
                    or interaction.step_id is None
                ):
                    continue
                state = task.steps.get(interaction.step_id)
                step = steps_by_id.get(interaction.step_id)
                if (
                    state is None
                    or step is None
                    or state.loop is not None
                    or state.status is not StepStatus.FAILED
                    or state.failure is not None
                ):
                    continue
                failure = _log_task_failure(
                    task=task,
                    step=step,
                    stage="human_confirmation_decision",
                    reason_code="workflow_confirmation_rejected",
                    error=WorkflowStateError(
                        task.error
                        or f"step {interaction.step_id} confirmation was rejected"
                    ),
                    diagnostic_context={
                        "interaction": interaction.model_dump(mode="json"),
                        "response": response.model_dump(mode="json"),
                        "step_output": deepcopy(state.output),
                    },
                )
                state.failure = failure
                if task.failure is None:
                    task.failure = failure
        return applied

    @staticmethod
    def _current_iteration_record(loop: LoopExecution) -> IterationRecord:
        """取得当前轮次的审计记录，并拒绝损坏的持久化快照。

        ``LoopExecution.current_iteration`` 与 ``iterations`` 必须同步增加。Engine 不会
        在恢复时猜测缺失记录并静默补齐，因为那会掩盖 Candidate 究竟属于哪一轮，
        也会让根预算预留无法与审计记录对齐。
        """

        if loop.current_iteration < 1 or not loop.iterations:
            raise WorkflowStateError(
                f"loop {loop.loop_id} has no active iteration record"
            )
        record = loop.iterations[-1]
        if record.iteration_number != loop.current_iteration:
            raise WorkflowStateError(
                f"loop {loop.loop_id} iteration record does not match current iteration"
            )
        return record

    @staticmethod
    def _candidate_hash(candidate: dict[str, Any]) -> str:
        """用规范 JSON 计算 Candidate 围栏哈希，不受字典插入顺序影响。"""

        payload = json.dumps(
            candidate,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        return sha256(payload.encode("utf-8")).hexdigest()

    @staticmethod
    def _add_usage(left: ExecutionUsage, right: ExecutionUsage) -> ExecutionUsage:
        """累计两段用量，并保留“是否完整报告”的严格含义。"""

        def neutral(value: ExecutionUsage) -> bool:
            # 默认零值表示当前聚合器尚未收到任何需计量的模型调用。把它直接交给
            # `sum_execution_usages()` 会因 reported=False 污染后续真实 AI 用量。
            return (
                value.input_tokens == 0
                and value.output_tokens == 0
                and value.total_tokens == 0
                and value.cost == 0
                and not value.tokens_reported
                and not value.cost_reported
            )

        if neutral(left):
            return right.model_copy(deep=True)
        if neutral(right):
            return left.model_copy(deep=True)
        return sum_execution_usages((left, right))

    @classmethod
    def _workflow_step_usage(
        cls,
        execution: WorkflowStepExecution,
    ) -> ExecutionUsage:
        """合并 WorkflowAgent 响应和 Handler 主动报告的模型用量。"""

        usage = ExecutionUsage()
        for message in execution.messages:
            if message.role == "assistant":
                usage = cls._add_usage(usage, message.usage)
        usage = cls._add_usage(usage, execution.result.usage)
        return usage

    @classmethod
    def _record_agent_message_usage(
        cls,
        state: Any,
        messages: tuple[Any, ...],
    ) -> ExecutionUsage:
        """把 Dispatch/Subworkflow Agent 的响应用量写入步骤及当前 Node iteration。

        返回同一份聚合值，是为了让调用方继续把它计入根 ``LoopBudgetState``。局部
        ``StepExecution``、``LoopExecution`` 和根预算必须使用同一份值；若各自重新
        遍历消息，后续修改消息投影时很容易出现局部有记录、根预算却漏记的情况。
        """

        usage = ExecutionUsage()
        for message in messages:
            if message.role == "assistant":
                usage = cls._add_usage(usage, message.usage)
        state.usage = cls._add_usage(state.usage, usage)
        if state.loop is None:
            return usage
        record = cls._current_iteration_record(state.loop)
        record.usage = cls._add_usage(record.usage, usage)
        state.loop.usage = cls._add_usage(state.loop.usage, usage)
        return usage

    @staticmethod
    def _usage_declares_model_call(usage: ExecutionUsage) -> bool:
        """判断 Handler 是否通过 ``ExecutionUsage`` 声明了框架外模型调用。

        ``StepAgentMode.DISABLED`` 的纯规则 Handler 默认返回全零且两个 reported 标记
        都为 False，这表示“没有声明模型调用”，不能在配置 token/cost 上限后把所有
        纯 Python Handler 都误判为漏报。只要出现非零数值或任一 reported 标记，就表示
        Handler 主动进入计量协议，Engine 会按预算要求检查报告是否完整。
        """

        return (
            usage.input_tokens != 0
            or usage.output_tokens != 0
            or usage.total_tokens != 0
            or usage.cost != 0
            or usage.tokens_reported
            or usage.cost_reported
        )

    async def _account_failed_producer_usage(
        self,
        task: TaskInstance,
        *,
        step: WorkflowStep,
        state: Any,
        error: BaseException,
        source: str,
    ) -> TaskInstance:
        """累计 Producer 失败前已经完成的 WorkflowAgent 模型用量。

        协议失败/准备超时由类型化异常直接携带 ``ExecutionUsage``；Handler 失败或超时
        则由默认 ``AgentStepExecutor`` 附上已经完成的 decision、messages 和 Agent
        用量。Handler 自己尚未返回的内部模型调用仍没有可信数值，Engine 不会从错误
        字符串、attempt 次数或默认零值猜测。Node Loop 的当前 iteration 与
        ``StepExecution`` 同时记录，随后再写根预算。
        """

        usage = getattr(error, "usage", None)
        failure_messages = getattr(error, "workflow_agent_messages", None)
        failure_decision = getattr(error, "workflow_agent_decision", None)
        if (
            isinstance(failure_messages, tuple)
            and all(
                isinstance(message, WorkflowAgentMessage)
                for message in failure_messages
            )
            and isinstance(failure_decision, StepAgentDecision)
        ):
            # Agent 已经完成受控决定后，Handler 才失败或超时。虽然没有成功的
            # WorkflowStepExecution，决定和消息仍是完整审计事实，必须随失败快照保存；
            # 这些属性只由默认 AgentStepExecutor 用它刚得到的可信对象写入。
            state.agent_decision = failure_decision
            task.agent_messages = (*task.agent_messages, *failure_messages)
        if not isinstance(usage, ExecutionUsage):
            return task
        state.usage = self._add_usage(state.usage, usage)
        if state.loop is not None:
            record = self._current_iteration_record(state.loop)
            record.usage = self._add_usage(record.usage, usage)
            state.loop.usage = self._add_usage(state.loop.usage, usage)
        return await self._account_producer_usage(
            task,
            step=step,
            usage=usage,
            source=source,
            managed_model_call=True,
        )

    @staticmethod
    def _require_reported_usage(
        usage: ExecutionUsage,
        *,
        max_model_tokens: int | None,
        max_cost: Any | None,
        source: str,
        managed_model_call: bool,
    ) -> None:
        """启用计量上限时，拒绝把已知模型调用的未知用量当成零。"""

        if not managed_model_call:
            return
        if max_model_tokens is not None and not usage.tokens_reported:
            raise WorkflowStateError(
                f"{source} did not report token usage required by loop budget"
            )
        if max_cost is not None and not usage.cost_reported:
            raise WorkflowStateError(
                f"{source} did not report cost required by loop budget"
            )

    def _validate_local_usage_reporting(
        self,
        task: TaskInstance,
        *,
        step: WorkflowStep | None,
        usage: ExecutionUsage,
        source: str,
        managed_model_call: bool,
    ) -> None:
        """同时检查当前 Node Loop 和外层 Workflow Run 的局部计量契约。"""

        policies: list[ConvergencePolicy] = []
        if step is not None and step.convergence is not None:
            policies.append(step.convergence)
        if task.execution_kind is TaskExecutionKind.WORKFLOW_RUN:
            definition = self._definitions.get(
                task.workflow_namespace,
                task.task_name,
                task.definition_version,
            )
            if definition.convergence is not None:
                policies.append(definition.convergence)
        for policy in policies:
            self._require_reported_usage(
                usage,
                max_model_tokens=policy.max_model_tokens,
                max_cost=policy.max_cost,
                source=source,
                managed_model_call=managed_model_call,
            )

    async def _account_producer_usage(
        self,
        task: TaskInstance,
        *,
        step: WorkflowStep,
        usage: ExecutionUsage,
        source: str,
        managed_model_call: bool,
    ) -> TaskInstance:
        """检查 Producer 的局部/根报告契约，并始终保存已经知道的真实数值。

        token 或 cost 的 reported 标记缺失时，当前执行最终要按契约错误失败；但响应中
        已经能读到的其它数值仍然是真实消耗，不能随错误一起丢弃。因此本方法先收集
        报告错误，再用 ``managed_model_call=False`` 写入根累计值，最后重新抛出错误。
        """

        reporting_error: WorkflowStateError | None = None
        try:
            self._validate_local_usage_reporting(
                task,
                step=step,
                usage=usage,
                source=source,
                managed_model_call=managed_model_call,
            )
        except WorkflowStateError as exc:
            reporting_error = exc

        root_id = task.root_task_id or task.id
        root = (
            task
            if root_id == task.id
            else await self._load_required(
                root_id,
                task.owner_id,
                task.task_domain,
            )
        )
        root_definition = self._definitions.get(
            root.workflow_namespace,
            root.task_name,
            root.definition_version,
        )
        try:
            self._require_reported_usage(
                usage,
                max_model_tokens=root_definition.loop_budget.max_model_tokens,
                max_cost=root_definition.loop_budget.max_cost,
                source=source,
                managed_model_call=managed_model_call,
            )
        except WorkflowStateError as exc:
            reporting_error = reporting_error or exc

        task = await self._charge_root_usage(
            task,
            usage=usage,
            source=source,
            # 局部和根的严格 reported 检查已经在上面执行；这里即使检查失败，也要把
            # 能确认的数值写入累计状态。
            managed_model_call=False,
        )
        if reporting_error is not None:
            raise reporting_error
        return task

    async def _charge_root_usage(
        self,
        task: TaskInstance,
        *,
        usage: ExecutionUsage,
        source: str,
        managed_model_call: bool,
    ) -> TaskInstance:
        """把一次唯一模型调用用量累计到根任务，必要时单独 CAS 保存根快照。

        当前 task 就是 root 时只修改同一个内存对象，随后由 Handler/Evaluator 的围栏提交
        一起落库。嵌套 child 或 WORKFLOW_RUN 的 root 在另一条记录中时，先保存根用量再
        提交当前结果；后者若失租，保守计费仍保留，不会让崩溃路径绕过总预算。
        """

        root_id = task.root_task_id or task.id

        def apply_to_root(root: TaskInstance) -> bool:
            """在一份权威 root 快照中检查报告契约并累加本次唯一用量。"""

            root_definition = self._definitions.get(
                root.workflow_namespace,
                root.task_name,
                root.definition_version,
            )
            budget = root_definition.loop_budget
            self._require_reported_usage(
                usage,
                max_model_tokens=budget.max_model_tokens,
                max_cost=budget.max_cost,
                source=source,
                managed_model_call=managed_model_call,
            )
            if not self._usage_declares_model_call(usage):
                # Rule/Human/纯 Python Handler 的默认全零值不代表一次待累计调用。仍然先
                # 执行上面的严格检查，使配置了上限的已知 AI 未报告用量能够失败；没有
                # 上限时则无需为零值制造 root revision。
                return False
            budget_state = root.loop_budget_state
            if budget_state is None:
                raise WorkflowStateError(
                    f"root task {root.id} has no loop_budget_state"
                )
            budget_state.usage = self._add_usage(budget_state.usage, usage)
            budget_state.updated_at = utc_now()
            return True

        if root_id == task.id:
            # 当前执行结果与 root 是同一行时，用量和 lease 围栏结果必须由后续同一次
            # commit 提交。此处若先普通 save，会主动改变 revision，反而让合法 lease
            # 提交失效。
            apply_to_root(task)
            return task

        # 同一根任务下的多个 child 可以并行完成模型调用。它们会竞争 root 快照的 CAS；
        # CAS 失败只表示另一个 child 先写入，不能把本次已经发生的真实用量丢掉。每次
        # 冲突都重新读取权威累计值，再只加本次 usage。重试次数复用 Engine 已有的任务
        # 转换保险丝，避免持久化层持续高冲突时无界等待。
        for _attempt in range(self._max_task_transitions):
            root = await self._load_required(
                root_id,
                task.owner_id,
                task.task_domain,
            )
            changed = apply_to_root(root)
            if not changed:
                return task
            try:
                await self._save(root)
            except TaskConflictError:
                continue
            return task
        raise TaskConflictError(
            f"root loop usage could not be saved after "
            f"{self._max_task_transitions} CAS attempt(s)"
        )

    async def _task_execution_usage(
        self,
        task: TaskInstance,
        *,
        visited: set[str] | None = None,
    ) -> ExecutionUsage:
        """确定性汇总一个已完成 Task 及其业务 child 的实际执行用量。

        ``WORKFLOW_RUN`` 没有单独的总用量字段。普通 Step 读取
        ``StepExecution.usage``；Node Convergence 改读 ``LoopExecution.usage``，因为
        后者还包含 Evaluator 和所有历史 iteration。普通 Subworkflow 再递归加入 child
        的用量；Node Convergence 的 child 已在 Candidate 提升时加入自己的 Loop，不能
        再递归一次。``CONVERGENCE_SUPERVISOR`` 已把每个 Run 用量加入
        ``workflow_loop``，因此直接读取该值即可，不能再遍历内部 Run 造成双计。
        """

        seen = visited if visited is not None else set()
        if task.id in seen:
            raise WorkflowStateError(f"task usage graph contains a cycle at {task.id}")
        seen.add(task.id)
        try:
            if task.execution_kind is TaskExecutionKind.CONVERGENCE_SUPERVISOR:
                if task.workflow_loop is None:
                    raise WorkflowStateError(
                        f"convergence supervisor {task.id} has no workflow_loop"
                    )
                return task.workflow_loop.usage.model_copy(deep=True)

            total = ExecutionUsage()
            for step_id, state in task.steps.items():
                if state.loop is not None:
                    total = self._add_usage(total, state.loop.usage)
                    continue
                total = self._add_usage(total, state.usage)
                if state.child_task_id is None:
                    continue
                child = await self._repository.get(
                    state.child_task_id,
                    owner_id=task.owner_id,
                    task_domain=task.task_domain,
                )
                if child is None:
                    raise WorkflowStateError(
                        f"step {step_id} usage child is unavailable: "
                        f"{state.child_task_id}"
                    )
                if child.status is not TaskStatus.COMPLETED:
                    raise WorkflowStateError(
                        f"step {step_id} usage child is not completed: "
                        f"{child.status.value}"
                    )
                total = self._add_usage(
                    total,
                    await self._task_execution_usage(child, visited=seen),
                )
            return total
        finally:
            seen.remove(task.id)

    def _new_dispatch_outcomes(
        self,
        task: TaskInstance,
        *,
        policy: ConvergencePolicy,
        loop: LoopExecution,
        dispatch: EvaluationDispatch,
    ) -> tuple[EvaluationOutcome, ...]:
        """找出本次 Registry 调用中新完成、尚未计量的 Evaluator 子结果。

        普通 Evaluator 最多返回一个 ``outcome``。Composite 的最终 outcome 会再次包含
        所有历史 ``component_outcomes``，而等待 Human/External 时则把已完成前缀放在
        ``partial_outcomes``。这里只按调用前已经持久化的前缀长度取新增部分，避免恢复
        后把同一个 AI 子评价重复加入局部和根预算。
        """

        registry = self._evaluators.get(
            task.workflow_namespace,
            task.task_name,
            task.definition_version,
        )
        main = registry.get(policy.evaluator)
        if main.kind is not EvaluatorKind.COMPOSITE:
            return (dispatch.outcome,) if dispatch.outcome is not None else ()
        completed = (
            dispatch.outcome.component_outcomes
            if dispatch.outcome is not None
            else dispatch.partial_outcomes
        )
        return self._new_composite_outcomes(loop=loop, completed=completed)

    @staticmethod
    def _new_composite_outcomes(
        *,
        loop: LoopExecution,
        completed: tuple[EvaluationOutcome, ...],
    ) -> tuple[EvaluationOutcome, ...]:
        """从 Composite 已完成前缀中切出本次尚未计量的子结果。

        正常 ``EvaluationDispatch`` 与 ``CompositeEvaluatorExecutionError`` 都可能携带
        一段已完成前缀。两条路径必须使用同一套严格比较；否则异常路径可能重复累计
        已持久化的 AI 用量，或接受一个偷偷改写历史子结果的 Registry 实现。
        """

        persisted_count = len(loop.partial_evaluations)
        if persisted_count > len(completed):
            raise WorkflowStateError(
                "composite evaluator returned fewer outcomes than its persisted cursor"
            )
        if tuple(completed[:persisted_count]) != loop.partial_evaluations:
            raise WorkflowStateError(
                "composite evaluator changed its persisted partial outcome prefix"
            )
        return tuple(completed[persisted_count:])

    async def _account_evaluation_outcomes(
        self,
        task: TaskInstance,
        *,
        step: WorkflowStep | None,
        loop: LoopExecution,
        outcomes: tuple[EvaluationOutcome, ...],
        source: str,
    ) -> TaskInstance:
        """把一组首次完成的 Evaluator 结果计入局部 Loop 与根预算。

        Composite 在等待边界会分多次返回。每个新增子结果先按其真实 ``EvaluatorKind``
        检查：AI 必须在启用 token/cost 上限时完整报告，Rule/Human 是框架已知的零用量，
        External 则只累计回调主动报告的数值。全部检查通过后一次性加总并写入，避免某个
        后续子项报告不合法时留下“只记了一半”的局部快照。
        """

        if not outcomes:
            return task
        registry = self._evaluators.get(
            task.workflow_namespace,
            task.task_name,
            task.definition_version,
        )
        aggregate = ExecutionUsage()
        reporting_error: WorkflowStateError | None = None
        for outcome in outcomes:
            definition = registry.get(outcome.evaluator)
            managed_model_call = definition.kind is EvaluatorKind.AI
            item_source = (
                f"{source} {outcome.evaluator.name}@{outcome.evaluator.version}"
            )
            try:
                self._validate_local_usage_reporting(
                    task,
                    step=step,
                    usage=outcome.usage,
                    source=item_source,
                    managed_model_call=managed_model_call,
                )
            except WorkflowStateError as exc:
                reporting_error = reporting_error or exc
            # 每个 AI 子项已经单独完成报告校验。聚合值还可能包含允许不报告的
            # External 零值，因此写根预算时不应再次把整组误判成一个 AI 调用。
            root_id = task.root_task_id or task.id
            root = (
                task
                if root_id == task.id
                else await self._load_required(
                    root_id,
                    task.owner_id,
                    task.task_domain,
                )
            )
            root_definition = self._definitions.get(
                root.workflow_namespace,
                root.task_name,
                root.definition_version,
            )
            try:
                self._require_reported_usage(
                    outcome.usage,
                    max_model_tokens=root_definition.loop_budget.max_model_tokens,
                    max_cost=root_definition.loop_budget.max_cost,
                    source=item_source,
                    managed_model_call=managed_model_call,
                )
            except WorkflowStateError as exc:
                reporting_error = reporting_error or exc
            aggregate = self._add_usage(aggregate, outcome.usage)

        record = self._current_iteration_record(loop)
        record.usage = self._add_usage(record.usage, aggregate)
        loop.usage = self._add_usage(loop.usage, aggregate)
        task = await self._charge_root_usage(
            task,
            usage=aggregate,
            source=source,
            # 上面已经按每个真实子 Evaluator 检查过 reported 标记。
            managed_model_call=False,
        )
        if reporting_error is not None:
            raise reporting_error
        return task

    async def _account_evaluator_error_usage(
        self,
        task: TaskInstance,
        *,
        step: WorkflowStep | None,
        loop: LoopExecution,
        error: BaseException,
    ) -> TaskInstance:
        """保存 AI Evaluator 在协议或后续 Provider 失败前的已知用量。"""

        if not isinstance(
            error,
            (AIEvaluatorProtocolError, AIEvaluatorInvocationError),
        ):
            return task
        source = "AI evaluator failure after completed model response"
        reporting_error: WorkflowStateError | None = None
        try:
            self._validate_local_usage_reporting(
                task,
                step=step,
                usage=error.usage,
                source=source,
                managed_model_call=True,
            )
        except WorkflowStateError as exc:
            reporting_error = exc
        root_id = task.root_task_id or task.id
        root = (
            task
            if root_id == task.id
            else await self._load_required(
                root_id,
                task.owner_id,
                task.task_domain,
            )
        )
        root_definition = self._definitions.get(
            root.workflow_namespace,
            root.task_name,
            root.definition_version,
        )
        try:
            self._require_reported_usage(
                error.usage,
                max_model_tokens=root_definition.loop_budget.max_model_tokens,
                max_cost=root_definition.loop_budget.max_cost,
                source=source,
                managed_model_call=True,
            )
        except WorkflowStateError as exc:
            reporting_error = reporting_error or exc
        record = self._current_iteration_record(loop)
        record.usage = self._add_usage(record.usage, error.usage)
        loop.usage = self._add_usage(loop.usage, error.usage)
        try:
            task = await self._charge_root_usage(
                task,
                usage=error.usage,
                source=source,
                # 上面的严格检查即使失败，也要先保存能够读取到的真实数值。
                managed_model_call=False,
            )
        except WorkflowStateError as exc:
            reporting_error = reporting_error or exc
        if reporting_error is not None:
            raise reporting_error
        return task

    @staticmethod
    def _finish_iteration(
        record: IterationRecord,
        *,
        status: IterationStatus,
        now: datetime | None = None,
    ) -> None:
        """结束当前 iteration；旧记录随后只用于审计，不再被下一轮覆盖。"""

        record.status = status
        record.completed_at = now or utc_now()

    @staticmethod
    def _clear_evaluation_claim(loop: LoopExecution) -> None:
        """清除只在 Evaluator 执行期间有效的 lease，不清除审计 evaluation_id。"""

        loop.evaluation_lease_expires_at = None
        loop.evaluation_last_heartbeat_at = None

    def _loop_policy(
        self,
        task: TaskInstance,
        loop: LoopExecution,
    ) -> tuple[TaskDefinition, WorkflowStep | None, ConvergencePolicy]:
        """从任务冻结版本解析一个 Loop 的静态策略和可选 Node。"""

        definition = self._definitions.get(
            task.workflow_namespace,
            task.task_name,
            task.definition_version,
        )
        if loop.scope is LoopScope.WORKFLOW:
            if definition.convergence is None:
                raise WorkflowStateError(
                    f"workflow loop {loop.loop_id} has no convergence policy"
                )
            return definition, None, definition.convergence
        if loop.step_id is None:
            raise WorkflowStateError(f"node loop {loop.loop_id} has no step_id")
        step = next(
            (
                candidate
                for candidate in definition.steps
                if candidate.id == loop.step_id
            ),
            None,
        )
        if step is None or step.convergence is None:
            raise WorkflowStateError(
                f"node loop {loop.loop_id} has no matching convergence step"
            )
        return definition, step, step.convergence

    def _pending_human_identity(
        self,
        *,
        task: TaskInstance,
        loop: LoopExecution,
        policy: ConvergencePolicy,
    ) -> tuple[Any, str, bool]:
        """还原当前 HumanEvaluator 的引用、评价 ID 及是否属于 Composite。

        ``LoopExecution`` 不保存可执行 callable，只保存主 Evaluator 的游标和部分结果。
        对 Composite 来说，等待项固定是 ``evaluator_cursor - 1``；对直接 HumanEvaluator
        来说就是主引用；其它情况都是 ``escalation_evaluator``。这个确定性推导让恢复
        进程无需把 Python 对象塞进持久化数据，也不会把人工升级误接回 Composite 游标。
        """

        registry = self._evaluators.get(
            task.workflow_namespace,
            task.task_name,
            task.definition_version,
        )
        main = registry.get(policy.evaluator)
        if main.kind is EvaluatorKind.COMPOSITE and loop.evaluator_cursor > 0:
            index = loop.evaluator_cursor - 1
            if index >= len(main.evaluators):
                raise WorkflowStateError(
                    f"loop {loop.loop_id} has an invalid composite evaluator cursor"
                )
            if loop.evaluation_id is None:
                raise WorkflowStateError(
                    f"loop {loop.loop_id} has no root evaluation_id"
                )
            return (
                main.evaluators[index],
                composite_component_evaluation_id(loop.evaluation_id, index),
                True,
            )
        if main.kind is EvaluatorKind.HUMAN:
            if loop.evaluation_id is None:
                raise WorkflowStateError(f"loop {loop.loop_id} has no evaluation_id")
            return policy.evaluator, loop.evaluation_id, False
        if policy.escalation_evaluator is None:
            raise WorkflowStateError(
                f"loop {loop.loop_id} is waiting for human without escalation_evaluator"
            )
        if loop.evaluation_id is None:
            raise WorkflowStateError(
                f"loop {loop.loop_id} has no evaluation_id for human escalation"
            )
        return policy.escalation_evaluator, loop.evaluation_id, False

    def _apply_loop_interaction_response(
        self,
        task: TaskInstance,
        interaction: WorkflowInteraction,
        response: WorkflowInteractionResponse,
    ) -> None:
        """把 Human Review 或接受后的 Confirmation 归约到当前 Loop。

        本方法由 ``TaskStateController`` 在交互身份和 Candidate revision 校验通过后
        同步调用。它不保存 Repository；外层 ``_advance_one()`` 会把交互指纹与 Loop
        变化放进同一次 CAS。若这里抛错，Controller 不会提前把交互标成已解决。
        """

        if interaction.loop_id is not None:
            loop = self._control.loop_for_interaction(task, interaction)
        elif interaction.step_id is not None:
            state = task.steps.get(interaction.step_id)
            loop = state.loop if state is not None else None
            if loop is None:
                raise WorkflowStateError(
                    f"step confirmation has no active loop: {interaction.id}"
                )
        else:
            raise WorkflowStateError(
                f"loop interaction has no resolvable identity: {interaction.id}"
            )
        _definition, step, policy = self._loop_policy(task, loop)
        step_id = step.id if step is not None else None

        if interaction.kind.value == "confirmation":
            if response.approved is None:
                raise WorkflowStateError("loop confirmation requires approved")
            if loop.status is not LoopStatus.WAITING_CONFIRMATION:
                raise WorkflowStateError(
                    f"loop {loop.loop_id} is not waiting for confirmation"
                )
            record = self._current_iteration_record(loop)
            now = utc_now()
            if response.approved:
                self._finish_iteration(
                    record,
                    status=IterationStatus.ACCEPTED,
                    now=now,
                )
                loop.status = LoopStatus.ACCEPTED
                loop.completed_at = now
                loop.accepted_candidate = deepcopy(loop.current_candidate)
                if step_id is None:
                    task.result_data = deepcopy(loop.accepted_candidate)
                    task.result_confirmation_request = None
                else:
                    state = task.steps[step_id]
                    state.status = StepStatus.COMPLETED
                    state.output = deepcopy(loop.accepted_candidate)
                    state.confirmation_request = None
                    state.updated_at = now
                    task.output_data[step_id] = deepcopy(loop.accepted_candidate)
            else:
                self._finish_iteration(
                    record,
                    status=IterationStatus.FAILED,
                    now=now,
                )
                loop.status = LoopStatus.FAILED
                loop.completed_at = now
                if step_id is None:
                    task.result_confirmation_request = None
                    task.error = "user rejected workflow result confirmation"
                else:
                    state = task.steps[step_id]
                    state.status = StepStatus.FAILED
                    state.confirmation_request = None
                    state.error = "user rejected confirmation"
                    state.updated_at = now
                    task.error = f"step {step_id} confirmation was rejected"
                # 用户拒绝是明确的业务终止，不是 Python 崩溃；但 TaskStatus 仍会变成
                # FAILED。若不形成 WorkflowFailure，父 Subworkflow 只能看到“child
                # failed”，无法向用户解释是其本人拒绝了哪一版 Candidate。
                failure = _log_task_failure(
                    task=task,
                    step=step,
                    loop=loop,
                    stage="human_confirmation_decision",
                    reason_code="workflow_confirmation_rejected",
                    error=WorkflowStateError(task.error or "confirmation was rejected"),
                    diagnostic_context={
                        "interaction": interaction.model_dump(mode="json"),
                        "response": response.model_dump(mode="json"),
                        "candidate": deepcopy(loop.current_candidate),
                        "candidate_revision": loop.candidate_revision,
                    },
                )
                task.failure = failure
                if step_id is not None:
                    task.steps[step_id].failure = failure
            loop.updated_at = now
            self._control.refresh_summary_status(task)
            return

        if response.review is None:
            raise WorkflowStateError("loop review requires review response")
        if loop.status is not LoopStatus.WAITING_REVIEW:
            raise WorkflowStateError(f"loop {loop.loop_id} is not waiting for review")
        review = response.review
        # 预算耗尽后的人工处理只能决定“接受最后结果”或“结束失败”。允许 REVISE 会
        # 绕过已经命中的局部/根上限。本次采用断代协议，持久化快照必须直接包含
        # LoopExecution.exhaustion_reason，不读取旧对象或使用 getattr 兼容兜底。
        if (
            review.decision is ReviewDecision.REVISE
            and loop.exhaustion_reason is not None
        ):
            raise WorkflowStateError(
                "an exhausted loop review can only accept or reject the last candidate"
            )

        evaluator, evaluation_id, composite_component = self._pending_human_identity(
            task=task,
            loop=loop,
            policy=policy,
        )
        verdict = {
            ReviewDecision.ACCEPT: EvaluationVerdict.ACCEPT,
            ReviewDecision.REVISE: EvaluationVerdict.ITERATE,
            ReviewDecision.REJECT: EvaluationVerdict.FAIL,
        }[review.decision]
        prior = self._current_iteration_record(loop).evaluation
        human_outcome = EvaluationOutcome(
            evaluation_id=evaluation_id,
            evaluator=evaluator,
            verdict=verdict,
            reason=(
                "用户接受了当前 Candidate"
                if verdict is EvaluationVerdict.ACCEPT
                else "用户要求按审核意见修改当前 Candidate"
                if verdict is EvaluationVerdict.ITERATE
                else "用户拒绝了当前 Candidate"
            ),
            instructions=review.instructions,
            candidate_revision=loop.candidate_revision,
            # 人工升级会覆盖主 Evaluator 的 NEEDS_HUMAN 结论作为最终决定，因此把原
            # 结论放进 component_outcomes，既保留来源，又不把它误当成 Composite 游标。
            component_outcomes=(prior,)
            if prior is not None and not composite_component
            else (),
        )
        if composite_component:
            loop.partial_evaluations = (
                *loop.partial_evaluations,
                human_outcome,
            )
            loop.status = LoopStatus.CANDIDATE_READY
            loop.updated_at = utc_now()
            record = self._current_iteration_record(loop)
            record.status = IterationStatus.CANDIDATE_READY
            if step_id is not None:
                task.steps[step_id].status = StepStatus.EVALUATING
            self._control.refresh_summary_status(task)
            return
        self._reduce_final_outcome(
            task=task,
            step=step,
            policy=policy,
            loop=loop,
            outcome=human_outcome,
        )

    def _reduce_final_outcome(
        self,
        *,
        task: TaskInstance,
        step: WorkflowStep | None,
        policy: ConvergencePolicy,
        loop: LoopExecution,
        outcome: EvaluationOutcome,
    ) -> None:
        """归约一个已确定的最终评价；NEEDS_HUMAN 由异步分支先转换为交互。

        该方法只修改内存快照，因此 AI、Rule、External 回调和 Human 回答可以共用同一
        套 ACCEPT/ITERATE/FAIL 规则。把这些迁移各写一份，会很容易出现人工修改保留
        Dispatch 决策、AI 修改却清空决策之类的不一致。
        """

        if outcome.candidate_revision != loop.candidate_revision:
            raise WorkflowStateError("evaluation outcome targets a stale candidate")
        if outcome.verdict is EvaluationVerdict.NEEDS_HUMAN:
            raise WorkflowStateError(
                "needs_human outcome must be converted to a review interaction"
            )
        record = self._current_iteration_record(loop)
        record.evaluation = outcome
        # Evaluator 用量在 Registry dispatch 或 External callback 首次进入 Engine 时已经
        # 按新增子结果计量。这里不能再加最终 Composite 的总 usage，否则此前跨
        # Human/External 等待保存的 partial outcomes 会被重复计算。
        loop.evaluator_cursor = 0
        loop.partial_evaluations = ()
        loop.pending_external_request = None
        self._clear_evaluation_claim(loop)
        now = utc_now()
        step_id = step.id if step is not None else None

        if outcome.verdict is EvaluationVerdict.ACCEPT:
            loop.accepted_candidate = deepcopy(loop.current_candidate)
            confirmation = loop.post_accept_confirmation_request
            defer_workflow_confirmation = False
            if (
                confirmation is not None
                and step_id is not None
                and task.execution_kind is TaskExecutionKind.WORKFLOW_RUN
            ):
                definition = self._definitions.get(
                    task.workflow_namespace,
                    task.task_name,
                    task.definition_version,
                )
                defer_workflow_confirmation = definition.result_step_id == step_id
                if defer_workflow_confirmation:
                    # Node Evaluator 已接受，但外层 Workflow Evaluator 还没有运行。先把
                    # Confirmation 屏障交给 Supervisor，当前 Run 的结果步骤按已完成提交。
                    task.result_confirmation_request = confirmation
                    confirmation = None
            if confirmation is not None:
                loop.status = LoopStatus.WAITING_CONFIRMATION
                record.status = IterationStatus.WAITING_CONFIRMATION
                if step_id is None:
                    task.result_confirmation_request = confirmation
                    self._control.replace_workflow_confirmation_interaction(task)
                else:
                    state = task.steps[step_id]
                    state.status = StepStatus.WAITING_CONFIRMATION
                    state.confirmation_request = confirmation
                    state.input_requests = ()
                    self._control.replace_step_interactions(task, step_id)
                loop.updated_at = now
                self._control.refresh_summary_status(task)
                return
            self._finish_iteration(
                record,
                status=IterationStatus.ACCEPTED,
                now=now,
            )
            loop.status = LoopStatus.ACCEPTED
            loop.completed_at = now
            if step_id is None:
                task.result_data = deepcopy(loop.accepted_candidate)
                task.result_confirmation_request = None
            else:
                state = task.steps[step_id]
                self._control.cancel_step_interactions(
                    task,
                    state,
                    reason="node candidate was accepted",
                )
                state.status = StepStatus.COMPLETED
                state.output = deepcopy(loop.accepted_candidate)
                state.input_requests = ()
                state.confirmation_request = None
                state.error = None
                state.updated_at = now
                task.output_data[step_id] = deepcopy(loop.accepted_candidate)
            loop.updated_at = now
            self._control.refresh_summary_status(task)
            return

        if outcome.verdict is EvaluationVerdict.FAIL:
            self._finish_iteration(
                record,
                status=IterationStatus.FAILED,
                now=now,
            )
            loop.status = LoopStatus.FAILED
            loop.completed_at = now
            loop.updated_at = now
            task.error = f"candidate evaluation failed: {outcome.reason}"
            failure = _log_task_failure(
                task=task,
                step=step,
                loop=loop,
                stage="evaluator_decision",
                reason_code="workflow_candidate_evaluation_failed",
                error=WorkflowStateError(task.error),
                diagnostic_context={
                    "policy": policy.model_dump(mode="json"),
                    "evaluation_outcome": outcome.model_dump(mode="json"),
                    "candidate": deepcopy(loop.current_candidate),
                    "candidate_revision": loop.candidate_revision,
                    "task_input_data": deepcopy(task.input_data),
                    "dependency_outputs": (
                        self._control.dependency_outputs(task, step)
                        if step is not None
                        else {}
                    ),
                },
            )
            task.failure = failure
            if step_id is not None:
                state = task.steps[step_id]
                self._control.cancel_step_interactions(
                    task,
                    state,
                    reason="node candidate evaluation failed",
                )
                state.status = StepStatus.FAILED
                state.error = outcome.reason
                state.failure = failure
                state.updated_at = now
                task.output_data.pop(step_id, None)
            self._control.refresh_summary_status(task)
            return

        feedback = IterationFeedback(
            loop_id=loop.loop_id,
            iteration_number=loop.current_iteration,
            candidate_revision=loop.candidate_revision,
            reason=outcome.reason,
            instructions=outcome.instructions,
            issues=outcome.issues,
            previous_candidate=deepcopy(loop.current_candidate),
        )
        record.feedback = feedback
        loop.latest_feedback = feedback
        self._finish_iteration(
            record,
            status=IterationStatus.REJECTED,
            now=now,
        )
        self._update_no_progress(loop, outcome)
        loop.status = LoopStatus.ITERATING
        loop.updated_at = now
        loop.pending_external_request = None
        if step_id is not None:
            state = task.steps[step_id]
            self._control.cancel_step_interactions(
                task,
                state,
                reason="a newer node iteration will replace this candidate",
            )
            state.status = StepStatus.PENDING
            state.output = {}
            state.input_requests = ()
            state.confirmation_request = None
            state.child_task_id = None
            state.child_task_status = None
            # 新的 Node iteration 必须重新读取依赖输出和反馈形成 handoff；只保留
            # Dispatch 已冻结的目标，不能复用上一轮 child_input。
            state.subworkflow_handoff_decision = None
            state.execution_id = None
            state.idempotency_key = None
            state.error = None
            state.updated_at = now
            task.output_data.pop(step_id, None)
            # DispatchDecision 明确不清空：Dispatch 在第一轮已经从静态白名单中冻结目标，
            # 后续 iteration 只重做该目标，不会再次询问用户或让模型改选分支。
        self._control.refresh_summary_status(task)

    @staticmethod
    def _update_no_progress(loop: LoopExecution, outcome: EvaluationOutcome) -> None:
        """根据连续评价签名更新停滞计数；没有显式签名时使用 Candidate 哈希。"""

        signature = outcome.progress_signature or loop.candidate_hash
        previous_signature: str | None = None
        if len(loop.iterations) >= 2:
            previous = loop.iterations[-2]
            if previous.evaluation is not None:
                previous_signature = (
                    previous.evaluation.progress_signature or previous.candidate_hash
                )
        loop.no_progress_count = (
            loop.no_progress_count + 1
            if signature is not None and signature == previous_signature
            else 0
        )

    async def _fail_and_cancel_descendants(self, task: TaskInstance) -> TaskInstance:
        """委托树级失败传播，并把已成功的可补偿 effect 标为人工待处理。"""

        subtree = tuple(await self._tree.managed_subtree(task))
        stored = await self._tree.fail_and_cancel_descendants(task)
        await self._require_compensation_for_tasks(
            subtree,
            reason=stored.error or "workflow task failed",
        )
        return stored

    def _definition_for_running_step(self, task: TaskInstance, step: WorkflowStep):
        """取得已持久化 RUNNING 步骤实际调用的 Skill 定义。

        普通 Skill 直接使用工作流步骤引用；Dispatch 成功选择 Skill 后，状态仍挂在
        Dispatch 步骤上，因此必须从冻结的 ``dispatch_decision`` 还原它当时选中的精确
        目标。其它步骤类型不会由引擎写入 RUNNING。
        """

        invoked_step: WorkflowStep | None = None
        if step.kind is WorkflowStepKind.SKILL:
            invoked_step = step
        elif (
            step.kind is WorkflowStepKind.DISPATCH
            and (state := task.steps[step.id]).dispatch_decision is not None
            and state.dispatch_decision.selected_candidate is not None
            and state.dispatch_decision.selected_candidate.is_skill
        ):
            invoked_step = DispatchCoordinator.dispatch_skill_step(
                step, state.dispatch_decision.selected_candidate
            )
        if invoked_step is None:
            return None
        # 只能从持有该 TaskDefinition 的 Agent scope 解析超时和副作用声明。恢复期
        # 也遵守这条边界，避免历史 RUNNING 步骤意外使用另一个 workflow 的同名 Skill。
        agent = self._agents.get(
            task.workflow_namespace,
            task.task_name,
            task.definition_version,
        )
        return agent.skill_definition(
            invoked_step.skill or "", invoked_step.skill_version
        )

    async def _recover_expired_running_steps(
        self, task: TaskInstance, definition
    ) -> bool:
        """收敛失联或超时的 RUNNING 步骤，且绝不自动重放。

        当前 worker 的 lease 仍有效时，另一个进程只观察并返回该运行快照；只有
        lease 已过期、声明的单次执行时限已过，或恢复所需的精确 Skill 定义不可用时
        才会把步骤失败化。原 Handler 即使随后完成也会因 fencing token 失效而无法
        写回结果。
        """

        now = utc_now()
        recovered = False
        for step in definition.steps:
            state = task.steps[step.id]
            if state.status is not StepStatus.RUNNING:
                continue
            try:
                skill_definition = self._definition_for_running_step(task, step)
            except KeyError as exc:
                failure = _log_step_failure(
                    task=task,
                    step=step,
                    stage="running_step_recovery",
                    error=exc,
                    execution_id=state.execution_id,
                )
                self._mark_running_step_failed(
                    state,
                    error=f"running skill definition is unavailable: {exc}",
                    now=now,
                )
                state.failure = failure
                self._mark_node_producer_failed(
                    task,
                    step_id=step.id,
                    error=state.error or "running skill definition is unavailable",
                )
                task.error = f"step {step.id} cannot recover: {exc}"
                task.failure = failure
                if state.execution_id is not None:
                    await self._effect_ledger.mark_execution_unknown(
                        owner_id=task.owner_id,
                        task_id=task.id,
                        step_id=step.id,
                        iteration_number=self._step_iteration_number(state),
                        execution_id=state.execution_id,
                        reason=state.error,
                    )
                recovered = True
                continue
            if skill_definition is None:
                invalid_running_state = WorkflowStateError(
                    "running state is invalid for this workflow step"
                )
                failure = _log_step_failure(
                    task=task,
                    step=step,
                    stage="running_step_recovery",
                    error=invalid_running_state,
                    execution_id=state.execution_id,
                )
                self._mark_running_step_failed(
                    state,
                    error=str(invalid_running_state),
                    now=now,
                )
                state.failure = failure
                self._mark_node_producer_failed(
                    task,
                    step_id=step.id,
                    error=state.error or "invalid running state",
                )
                task.error = f"step {step.id} has an invalid running state"
                task.failure = failure
                if state.execution_id is not None:
                    await self._effect_ledger.mark_execution_unknown(
                        owner_id=task.owner_id,
                        task_id=task.id,
                        step_id=step.id,
                        iteration_number=self._step_iteration_number(state),
                        execution_id=state.execution_id,
                        reason=state.error,
                    )
                recovered = True
                continue
            # 所有当前任务快照都遵循 UTC 时区约定，因此直接使用持久化时间计算
            # 恢复窗口；若存储层写入不合约的值，应由存储层校验而非引擎猜测修复。
            #
            # REQUIRED 节点的模型准备和 Handler 拥有两个真正独立的顺序预算，最坏运行
            # 窗口是两者之和；DISABLED 节点没有模型阶段，只计算 Handler。恢复扫描无法
            # 从持久化 RUNNING 快照精确知道进程崩溃前停在哪个阶段，因此必须使用完整
            # 上界。若仍沿用旧的单一 60 秒窗口，`allocate-coverage` 合法使用 300 秒模型
            # 预算时会被另一进程提前标记失败，破坏 execution lease 围栏。
            started_at = (
                state.attempt_started_at or state.started_at or state.updated_at
            )
            # 普通 Skill 直接读取定义节点的 `agent_mode`。Dispatch 自身按新契约必须保存
            # `agent_mode=None`，但它选中 Skill 后会通过
            # `DispatchCoordinator.dispatch_skill_step()` 投影成 REQUIRED Skill；
            # 恢复窗口必须按实际调用目标计算，不能因为持久化外壳是 Dispatch 就漏掉
            # 模型准备预算。
            # 否则模型仍在合法的 `agent_timeout_seconds` 内工作时，另一进程可能提前把
            # RUNNING 节点判定为超时并使 execution fence 失效。
            uses_agent_preparation = (
                step.kind is WorkflowStepKind.DISPATCH
                or step.agent_mode is StepAgentMode.REQUIRED
            )
            recoverable_execution_seconds = skill_definition.handler_timeout_seconds + (
                skill_definition.agent_timeout_seconds
                if uses_agent_preparation
                else 0.0
            )
            deadline = started_at + timedelta(seconds=recoverable_execution_seconds)
            lease_expired = (
                state.lease_expires_at is not None and state.lease_expires_at <= now
            )
            timed_out = now >= deadline
            if not lease_expired and not timed_out:
                continue
            if lease_expired:
                error = (
                    f"execution lease for {skill_definition.name}@{skill_definition.version} "
                    "expired before recovery"
                )
                task_error = f"step {step.id} execution lease expired before recovery"
            else:
                error = (
                    f"skill {skill_definition.name}@{skill_definition.version} exceeded "
                    f"its {recoverable_execution_seconds:g}s recoverable execution "
                    "window before recovery"
                )
                task_error = f"step {step.id} timed out before recovery"
            recovery_error = WorkflowStateError(error)
            failure = _log_step_failure(
                task=task,
                step=step,
                stage="running_step_recovery",
                error=recovery_error,
                execution_id=state.execution_id,
            )
            self._mark_running_step_failed(state, error=error, now=now)
            state.failure = failure
            self._mark_node_producer_failed(
                task,
                step_id=step.id,
                error=error,
            )
            task.error = task_error
            task.failure = failure
            if state.execution_id is not None:
                await self._effect_ledger.mark_execution_unknown(
                    owner_id=task.owner_id,
                    task_id=task.id,
                    step_id=step.id,
                    iteration_number=self._step_iteration_number(state),
                    execution_id=state.execution_id,
                    reason=error,
                )
            recovered = True
        return recovered

    @staticmethod
    def _mark_running_step_failed(
        state,
        *,
        error: str,
        now: datetime,
    ) -> None:
        """结束一个当前 lease，不丢失最后的 execution/idempotency 审计关联。"""

        state.status = StepStatus.FAILED
        state.error = error
        state.lease_expires_at = None
        state.last_heartbeat_at = None
        state.updated_at = now

    @staticmethod
    def _clear_execution_lease(state) -> None:
        """在 Handler 结果已被围栏提交前，移除仅 RUNNING 有意义的租约字段。"""

        state.lease_expires_at = None
        state.last_heartbeat_at = None

    async def _mark_execution_effects_unknown(
        self,
        task: TaskInstance,
        *,
        owner_id: str,
        leases: tuple[ExecutionLease, ...],
        reason: str,
    ) -> None:
        """保留失联/异常执行的不确定外部结果，供人工或 provider 对账。"""

        await asyncio.gather(
            *(
                self._effect_ledger.mark_execution_unknown(
                    owner_id=owner_id,
                    task_id=task.id,
                    step_id=lease.step_id,
                    iteration_number=self._step_iteration_number(
                        task.steps[lease.step_id]
                    ),
                    execution_id=lease.execution_id,
                    reason=reason,
                )
                for lease in leases
            )
        )

    async def _require_compensation_for_tasks(
        self,
        tasks: tuple[TaskInstance, ...],
        *,
        reason: str,
    ) -> None:
        """将已成功且声明补偿方案的 effect 标为待人工处理。"""

        await asyncio.gather(
            *(
                self._effect_ledger.require_compensation(
                    owner_id=task.owner_id,
                    task_id=task.id,
                    reason=reason,
                )
                for task in tasks
            )
        )

    @staticmethod
    def _has_running_steps(task: TaskInstance) -> bool:
        """是否仍存在其它 worker 已认领、当前调用不得触碰的步骤。"""

        return any(state.status is StepStatus.RUNNING for state in task.steps.values())

    @staticmethod
    def _step_iteration_number(state: Any) -> int:
        """返回 effect/idempotency 使用的质量轮次，非循环节点固定为第一轮。"""

        return max(state.loop.current_iteration, 1) if state.loop is not None else 1

    @staticmethod
    def _producer_iteration_feedback(
        task: TaskInstance,
        step: WorkflowStep,
    ) -> IterationFeedback | None:
        """返回当前 Producer 按静态策略获准看到的最近一层反馈。

        Node Loop 的反馈比外层 Workflow Loop 更贴近当前 Producer，因此在当前
        ``WorkflowStep.convergence`` 开启 ``pass_feedback_to_producer`` 时优先返回局部
        ``LoopExecution.latest_feedback``。如果局部开关关闭或 Node 尚无反馈，则回退到
        ``TaskInstance.workflow_feedback``；该字段只会由开启同一开关的
        ``WorkflowSupervisor`` 写入新 ``WORKFLOW_RUN``，所以回退不会绕过外层策略。

        本方法只决定生产侧投影，不清空持久化 Loop。Evaluator 仍直接从权威
        ``LoopExecution`` 读取完整反馈，停滞判断和审计也不受影响。
        """

        state = task.steps[step.id]
        policy = step.convergence
        if (
            policy is not None
            and policy.pass_feedback_to_producer
            and state.loop is not None
            and state.loop.latest_feedback is not None
        ):
            return state.loop.latest_feedback
        return task.workflow_feedback

    def _producer_task_snapshot(
        self,
        task: TaskInstance,
        step: WorkflowStep,
        *,
        consumer: str = "skill_execution",
    ) -> TaskInstance:
        """构造不会从完整任务副本绕过反馈开关的 Producer 只读快照。

        ``SkillExecutionContext`` 会把一份完整 ``TaskInstance`` 交给 Handler。若只把显式
        ``iteration_feedback`` 设为 ``None``，Handler 仍能沿
        ``task.steps[step.id].loop`` 读到 ``latest_feedback``、历史 ``feedback``、
        ``EvaluationOutcome.reason`` 和作为 ``previous_candidate`` 来源的旧 Candidate，
        开关就只对普通 WorkflowAgent 有效。Human Review 的已解决请求也可能在 prompt 中
        展示同一 Candidate。这里仅在局部 Node 策略关闭时，从深拷贝中移除这些生产改进
        材料；Repository 中的权威任务、Candidate、交互、usage、轮次和状态完全不变。

        Workflow Loop 不需要在这里额外裁剪：关闭外层开关时，Supervisor 创建
        ``WORKFLOW_RUN`` 就不会写入 ``workflow_feedback``，而 Run 也不持有 Supervisor 的
        ``LoopExecution``。如果 Node 开关关闭但外层开关开启，快照仍保留已经获准传递的
        ``workflow_feedback``。
        """

        # 先统一移除编排层保留字段，再按 Node Convergence 策略裁剪反馈。这样 Handler
        # 与 WorkflowAgent 都只拿到业务输入，但完整 Task 仍由 Engine 保存并用于审计。
        snapshot = self._tree.business_task_snapshot(
            task,
            consumer=consumer,
        )
        policy = step.convergence
        if policy is None or policy.pass_feedback_to_producer:
            return snapshot
        loop = snapshot.steps[step.id].loop
        if loop is None:
            return snapshot
        loop.latest_feedback = None
        loop.current_candidate = {}
        loop.candidate_hash = None
        loop.accepted_candidate = {}
        loop.partial_evaluations = ()
        for record in loop.iterations:
            record.candidate = {}
            record.candidate_hash = None
            record.feedback = None
            record.evaluation = None
        # REVIEW 回答正文不会复制进 WorkflowInteraction，但请求 prompt 本身通常会展示
        # Candidate。已解决记录仍留在 Repository 的权威 task 中；Producer 副本无需用它
        # 恢复状态，因此按当前 loop_id 一并隐藏，避免从另一条审计路径重新取得旧结果。
        snapshot.interactions = {
            interaction_id: interaction
            for interaction_id, interaction in snapshot.interactions.items()
            if interaction.loop_id != loop.loop_id
        }
        snapshot.pending_interactions = tuple(
            interaction
            for interaction in snapshot.pending_interactions
            if interaction.loop_id != loop.loop_id
        )
        return snapshot

    @staticmethod
    def _validate_frozen_subworkflow_handoff(
        *,
        decision: SubworkflowHandoffDecision,
        call: SubworkflowCallDefinition,
        child_definition: TaskDefinition,
    ) -> None:
        """确认同一 iteration 中可复用的 EXECUTE handoff 仍符合冻结调用边。

        正常情况下，Decision 与 child 创建会在同一次父子原子提交中落库；本检查主要保护
        进程恢复、人工修复或可替换 Repository 返回的中间快照。只要来源、Mapper 名称、
        child 精确版本或规范化输入有一项不一致，就拒绝重新解释历史 Decision。否则运行时
        可能把旧 Mapper 的结果送往新 child，或者在恢复时悄悄补默认值，审计值与实际创建
        输入便会分叉。
        """

        if decision.action is not StepAgentAction.EXECUTE:
            raise WorkflowStateError(
                "only an execute subworkflow handoff decision can be reused"
            )
        target = call.target
        if (
            decision.workflow_namespace,
            decision.task_name,
            decision.definition_version,
        ) != target.key:
            raise WorkflowStateError(
                "persisted subworkflow handoff target does not match the call definition"
            )
        expected_source = (
            SubworkflowHandoffSource.MAPPER
            if call.handoff.mode is SubworkflowHandoffMode.MAPPER
            else SubworkflowHandoffSource.LLM
        )
        if decision.source is not expected_source:
            raise WorkflowStateError(
                "persisted subworkflow handoff source does not match the call definition"
            )
        if (
            expected_source is SubworkflowHandoffSource.MAPPER
            and decision.mapper_name != call.handoff.mapper_name
        ):
            raise WorkflowStateError(
                "persisted subworkflow handoff mapper does not match the call definition"
            )
        normalized = child_definition.normalize_input(decision.child_input)
        if normalized != decision.child_input:
            raise WorkflowStateError(
                "persisted subworkflow handoff input is not the canonical child input"
            )

    async def _prepare_subworkflow_handoff(
        self,
        task: TaskInstance,
        *,
        step: WorkflowStep,
        call: SubworkflowCallDefinition,
        child_definition: TaskDefinition,
        agent: WorkflowAgent,
        memory_context: TaskMemoryContext | None,
    ) -> tuple[TaskInstance, SubworkflowHandoffDecision]:
        """按调用边选择 Mapper 或 LLM，并归一成唯一可持久化 Decision。

        ``MAPPER`` 和 ``LLM`` 只在“怎样准备输入”这一段分流：两者都必须提交
        ``SubworkflowHandoffDecision``，都由 child 的原始 Pydantic Model 校验，后续等待
        Input、创建 child、父子谱系和 Convergence 逻辑完全共用。Mapper 路径不会创建
        ``WorkflowAgentMessage``、不会写 ``ExecutionUsage``，也绝不会在异常时退回 LLM。

        同一 Node iteration 中已经持久化的 ``EXECUTE`` Decision 可以直接复用；
        ``REQUEST_INPUT`` 在用户补充资料后必须重新运行 preparation，才能读取合并后的最新
        业务输入。Node Convergence 开始新 iteration 时会清除此字段，Workflow Convergence
        则创建全新的 ``WORKFLOW_RUN``，两者都会自然重新执行 handoff。
        """

        state = task.steps[step.id]
        if step.subworkflow != call:
            raise WorkflowStateError(
                "runtime subworkflow step does not match its selected call definition"
            )
        if child_definition.key != call.target.key:
            raise WorkflowStateError(
                "resolved child definition does not match the subworkflow call target"
            )
        existing = state.subworkflow_handoff_decision
        if existing is not None and existing.action is StepAgentAction.EXECUTE:
            self._validate_frozen_subworkflow_handoff(
                decision=existing,
                call=call,
                child_definition=child_definition,
            )
            return task, existing

        # WAITING_INPUT 的旧 Decision 只表示上一轮确实询问过什么；回答记录已经保存在
        # WorkflowInteraction。重新 preparation 前清空当前槽，避免新 Mapper/LLM 失败后
        # 仍把旧请求误展示成这一次的有效决定。
        state.subworkflow_handoff_decision = None
        dependency_outputs = self._control.dependency_outputs(task, step)
        if call.handoff.mode is SubworkflowHandoffMode.MAPPER:
            mapper_name = call.handoff.mapper_name
            assert mapper_name is not None
            producer_task = self._producer_task_snapshot(
                task,
                step,
                consumer=f"subworkflow_mapper:{step.id}",
            )
            mapper_result = await agent.subworkflow_mappers.invoke(
                mapper_name,
                SubworkflowInputMapperContext(
                    task=producer_task,
                    memory_context=(
                        memory_context.model_copy(deep=True)
                        if memory_context is not None
                        else None
                    ),
                    step=step.model_copy(deep=True),
                    call=call.model_copy(deep=True),
                    input_data=deepcopy(producer_task.input_data),
                    dependency_outputs=deepcopy(dependency_outputs),
                    iteration_feedback=deepcopy(
                        self._producer_iteration_feedback(task, step)
                    ),
                ),
            )
            child_input = (
                child_definition.normalize_input(mapper_result.child_input)
                if mapper_result.action is StepAgentAction.EXECUTE
                else {}
            )
            decision = SubworkflowHandoffDecision(
                source=SubworkflowHandoffSource.MAPPER,
                action=mapper_result.action,
                workflow_namespace=call.target.workflow_namespace,
                task_name=call.target.task_name,
                definition_version=call.target.definition_version,
                child_input=child_input,
                input_requests=mapper_result.input_requests,
                decision_reason=mapper_result.decision_reason,
                mapper_name=mapper_name,
            )
        else:
            business_input_data = self._tree.business_input_snapshot(
                task,
                consumer=f"subworkflow:{step.id}",
            )
            decision, messages = await agent.prepare_subworkflow(
                task=task,
                business_input_data=business_input_data,
                memory_context=memory_context,
                step=step,
                child_definition=child_definition,
                dependency_outputs=dependency_outputs,
            )
            # 模型决定已经完整通过 Tool 与 child Model 校验；即使用量报告随后不符合
            # 上限协议而令步骤失败，这份真实决定仍应随失败快照保留用于审计。
            state.subworkflow_handoff_decision = decision
            task.agent_messages = (*task.agent_messages, *messages)
            agent_usage = self._record_agent_message_usage(state, messages)
            task = await self._account_producer_usage(
                task,
                step=step,
                usage=agent_usage,
                source=f"subworkflow handoff agent for step {step.id}",
                managed_model_call=True,
            )

        if decision.action is StepAgentAction.EXECUTE:
            self._validate_frozen_subworkflow_handoff(
                decision=decision,
                call=call,
                child_definition=child_definition,
            )
        state.subworkflow_handoff_decision = decision
        return task, decision

    async def _execute_skill_wave(
        self,
        task: TaskInstance,
        *,
        owner_id: str,
        agent: WorkflowAgent,
        contexts: list[SkillExecutionContext],
        leases: tuple[ExecutionLease, ...],
    ) -> tuple[TaskInstance, list[WorkflowStepExecution | BaseException], bool]:
        """运行一波 Skill，并把心跳与最终结果提交严格串行化。

        心跳每次都会得到一个更新后的 task revision；最终结果只能基于该最新快照
        调用 ``commit_execution_outcome``。续约失败或其中任一 token 不在返回集合中
        均视为失租，结果会被调用方丢弃。
        """

        stop = asyncio.Event()
        heartbeat_state = _LeaseHeartbeatState(task=task)
        expected_leases = {(lease.step_id, lease.execution_id) for lease in leases}

        async def heartbeat_loop() -> None:
            while True:
                try:
                    await asyncio.wait_for(
                        stop.wait(),
                        timeout=self._execution_policy.heartbeat_interval_seconds,
                    )
                    return
                except TimeoutError:
                    now = utc_now()
                    try:
                        renewal = await self._repository.renew_execution_leases(
                            task.id,
                            owner_id=owner_id,
                            task_domain=task.task_domain,
                            heartbeats=tuple(
                                ExecutionLeaseHeartbeat(
                                    step_id=lease.step_id,
                                    execution_id=lease.execution_id,
                                    heartbeat_at=now,
                                    lease_expires_at=now
                                    + timedelta(
                                        seconds=self._execution_policy.lease_seconds
                                    ),
                                )
                                for lease in leases
                            ),
                        )
                    except Exception:
                        # 数据库错误、取消/暂停竞争或任何无法确认的续约结果都采用
                        # fail-closed 语义：不再允许这个 worker 提交晚到结果。
                        heartbeat_state.lost = True
                        return
                    if (
                        renewal is None
                        or {
                            (lease.step_id, lease.execution_id)
                            for lease in renewal.renewed_leases
                        }
                        != expected_leases
                    ):
                        heartbeat_state.lost = True
                        return
                    heartbeat_state.task = renewal.task

        heartbeat_task = asyncio.create_task(heartbeat_loop())
        try:
            results = await asyncio.gather(
                *(self._executor.execute(agent, context) for context in contexts),
                return_exceptions=True,
            )
        finally:
            stop.set()
            # 等待正在进行的续约完成，避免它在结果围栏提交之后写入过期 RUNNING
            # 快照；外层取消时仍让原始 CancelledError 继续向上传播。
            with suppress(asyncio.CancelledError):
                await heartbeat_task
        return heartbeat_state.task, results, heartbeat_state.lost

    async def _reserve_iteration(
        self,
        task: TaskInstance,
        *,
        loop: LoopExecution,
        policy: ConvergencePolicy,
    ) -> TaskInstance:
        """在 Body 开始前预留局部轮次和整棵任务树的根预算。

        根预算先落库、Handler/Workflow Run 后启动。若进程在两者之间退出，这一轮仍会
        保守计入总次数；这种少用一轮的代价远小于崩溃恢复时重复执行 WRITE 或
        IRREVERSIBLE 操作。相同 ``loop_id:iteration_number`` 是幂等预留键，不会因同一
        快照被恢复两次而重复计数。
        """

        next_iteration = loop.current_iteration + 1
        if next_iteration > policy.max_iterations:
            raise _LoopBudgetExhausted(
                f"local max_iterations={policy.max_iterations} was reached"
            )
        if loop.no_progress_count >= policy.no_progress_limit:
            raise _LoopBudgetExhausted(
                f"no_progress_limit={policy.no_progress_limit} was reached"
            )
        now = utc_now()
        if (
            policy.max_elapsed_seconds is not None
            and (now - loop.started_at).total_seconds() >= policy.max_elapsed_seconds
        ):
            raise _LoopBudgetExhausted(
                f"local max_elapsed_seconds={policy.max_elapsed_seconds:g} was reached"
            )
        if (
            policy.max_model_tokens is not None
            and loop.usage.total_tokens >= policy.max_model_tokens
        ):
            raise _LoopBudgetExhausted(
                f"local max_model_tokens={policy.max_model_tokens} was reached"
            )
        if policy.max_cost is not None and loop.usage.cost >= policy.max_cost:
            raise _LoopBudgetExhausted(f"local max_cost={policy.max_cost} was reached")

        reservation = f"{loop.loop_id}:{next_iteration}"
        root_id = task.root_task_id or task.id

        def reserve_on_root(root: TaskInstance) -> bool:
            """在一份 root 快照中预留本轮，返回是否实际改变了快照。"""

            root_definition = self._definitions.get(
                root.workflow_namespace,
                root.task_name,
                root.definition_version,
            )
            budget = root_definition.loop_budget
            state = root.loop_budget_state
            if state is None:
                raise WorkflowStateError(
                    f"root task {root.id} has no loop_budget_state"
                )
            if reservation in state.iteration_reservations:
                return False
            if state.total_iterations >= budget.max_total_iterations:
                raise _LoopBudgetExhausted(
                    "root max_total_iterations="
                    f"{budget.max_total_iterations} was reached"
                )
            if (
                budget.max_elapsed_seconds is not None
                and (now - state.started_at).total_seconds()
                >= budget.max_elapsed_seconds
            ):
                raise _LoopBudgetExhausted(
                    "root max_elapsed_seconds="
                    f"{budget.max_elapsed_seconds:g} was reached"
                )
            if (
                budget.max_model_tokens is not None
                and state.usage.total_tokens >= budget.max_model_tokens
            ):
                raise _LoopBudgetExhausted(
                    f"root max_model_tokens={budget.max_model_tokens} was reached"
                )
            if budget.max_cost is not None and state.usage.cost >= budget.max_cost:
                raise _LoopBudgetExhausted(
                    f"root max_cost={budget.max_cost} was reached"
                )
            state.iteration_reservations = (
                *state.iteration_reservations,
                reservation,
            )
            state.total_iterations += 1
            state.updated_at = now
            return True

        if root_id == task.id:
            reserve_on_root(task)
        else:
            # 并行 child 可能同时预留不同 Loop。CAS 输者重新读取 root 后再次检查总
            # 上限并追加自己的唯一 reservation；不能把一次普通 revision 冲突误报成
            # 业务失败，也不能基于旧计数让两个 child 同时越过 max_total_iterations。
            for _attempt in range(self._max_task_transitions):
                root = await self._load_required(
                    root_id,
                    task.owner_id,
                    task.task_domain,
                )
                changed = reserve_on_root(root)
                if not changed:
                    break
                try:
                    await self._save(root)
                except TaskConflictError:
                    continue
                break
            else:
                raise TaskConflictError(
                    f"root loop iteration reservation could not be saved after "
                    f"{self._max_task_transitions} CAS attempt(s)"
                )

        loop.current_iteration = next_iteration
        loop.status = LoopStatus.RUNNING_BODY
        loop.current_candidate = {}
        loop.candidate_hash = None
        loop.post_accept_confirmation_request = None
        loop.evaluation_id = None
        loop.evaluator_cursor = 0
        loop.partial_evaluations = ()
        loop.pending_external_request = None
        self._clear_evaluation_claim(loop)
        loop.updated_at = now
        loop.iterations = (
            *loop.iterations,
            IterationRecord(iteration_number=next_iteration, started_at=now),
        )
        return task

    async def _apply_loop_exhaustion(
        self,
        task: TaskInstance,
        *,
        step: WorkflowStep | None,
        policy: ConvergencePolicy,
        loop: LoopExecution,
        reason: str,
    ) -> None:
        """把“无法开始下一轮”归约为静态 on_exhausted 策略。

        ``exhaustion_reason`` 与 WAITING_REVIEW 可以同时存在：前者说明预算已经封顶，
        后者说明仍等待人决定最后 Candidate。这样用户能接受或拒绝，但 REVISE 会在交互
        callback 中被明确拒绝，不可能借人工路径绕过局部或根预算。
        """

        loop.exhaustion_reason = reason
        loop.updated_at = utc_now()
        has_candidate = loop.candidate_revision >= 1 and bool(loop.iterations)
        if not has_candidate:
            # 第一个 iteration 尚未开始就被另一个嵌套 Loop 用尽根预算时，没有可供人工
            # 审核或 ACCEPT_LAST 的对象。此时只能安全失败，不能伪造空 Candidate。
            await self._fail_exhausted_loop(
                task,
                step=step,
                loop=loop,
                reason=f"{reason}; no candidate is available",
            )
            return
        if policy.on_exhausted is ExhaustedAction.ACCEPT_LAST:
            self._accept_last_candidate(task, step=step, loop=loop)
            return
        if policy.on_exhausted is ExhaustedAction.FAIL:
            await self._fail_exhausted_loop(
                task,
                step=step,
                loop=loop,
                reason=reason,
            )
            return
        if loop.evaluation_id is None:
            loop.evaluation_id = str(uuid4())
        business_task = self._tree.business_task_snapshot(
            task,
            consumer="loop_exhaustion_evaluation",
        )
        context = EvaluationContext(
            task=business_task,
            memory_context=await self._memory_context_for_task(task),
            step=step.model_copy(deep=True) if step is not None else None,
            loop=loop.model_copy(deep=True),
            candidate=deepcopy(loop.current_candidate),
            candidate_revision=loop.candidate_revision,
            iteration_feedback=loop.latest_feedback,
            input_data=deepcopy(business_task.input_data),
            dependency_outputs=(
                self._control.dependency_outputs(task, step) if step is not None else {}
            ),
            evaluation_id=loop.evaluation_id,
        )
        try:
            await self._wait_for_human(
                task,
                step=step,
                policy=policy,
                loop=loop,
                context=context,
            )
        except Exception as exc:
            await self._fail_exhausted_loop(
                task,
                step=step,
                loop=loop,
                reason=(
                    f"{reason}; exhausted-loop HumanEvaluator failed: "
                    f"{type(exc).__name__}: {exc}"
                ),
            )

    async def _fail_exhausted_loop(
        self,
        task: TaskInstance,
        *,
        step: WorkflowStep | None,
        loop: LoopExecution,
        reason: str,
    ) -> None:
        """将耗尽且不能继续的 Loop 结束为可诊断失败。"""

        now = utc_now()
        loop.exhaustion_reason = reason
        loop.status = LoopStatus.EXHAUSTED
        loop.completed_at = now
        loop.updated_at = now
        self._clear_evaluation_claim(loop)
        loop.pending_external_request = None
        if loop.iterations:
            record = loop.iterations[-1]
            if record.status not in {
                IterationStatus.ACCEPTED,
                IterationStatus.FAILED,
                IterationStatus.CANCELLED,
            }:
                self._finish_iteration(
                    record,
                    status=IterationStatus.FAILED,
                    now=now,
                )
        task.error = f"loop exhausted: {reason}"
        failure = _log_task_failure(
            task=task,
            step=step,
            loop=loop,
            stage="loop_exhaustion",
            reason_code="workflow_loop_exhausted",
            error=WorkflowStateError(task.error),
            diagnostic_context={
                "exhaustion_reason": reason,
                "candidate": deepcopy(loop.current_candidate),
                "accepted_candidate": deepcopy(loop.accepted_candidate),
                "iterations": tuple(
                    record.model_dump(mode="json") for record in loop.iterations
                ),
                "task_input_data": deepcopy(task.input_data),
                "dependency_outputs": (
                    self._control.dependency_outputs(task, step)
                    if step is not None
                    else {}
                ),
            },
        )
        task.failure = failure
        if step is not None:
            state = task.steps[step.id]
            state.status = StepStatus.FAILED
            state.error = task.error
            state.failure = failure
            state.updated_at = now
            task.output_data.pop(step.id, None)
        self._control.cancel_loop_interactions(task, loop.loop_id, reason=reason)
        self._control.refresh_summary_status(task)

    def _accept_last_candidate(
        self,
        task: TaskInstance,
        *,
        step: WorkflowStep | None,
        loop: LoopExecution,
    ) -> None:
        """显式采用预算耗尽时的最后 Candidate，并保留耗尽原因审计。"""

        record = self._current_iteration_record(loop)
        now = utc_now()
        loop.accepted_candidate = deepcopy(loop.current_candidate)
        confirmation = loop.post_accept_confirmation_request
        if (
            confirmation is not None
            and step is not None
            and task.execution_kind is TaskExecutionKind.WORKFLOW_RUN
        ):
            definition = self._definitions.get(
                task.workflow_namespace,
                task.task_name,
                task.definition_version,
            )
            if definition.result_step_id == step.id:
                task.result_confirmation_request = confirmation
                confirmation = None
        if confirmation is not None:
            loop.status = LoopStatus.WAITING_CONFIRMATION
            record.status = IterationStatus.WAITING_CONFIRMATION
            if step is None:
                task.result_confirmation_request = confirmation
                self._control.replace_workflow_confirmation_interaction(task)
            else:
                state = task.steps[step.id]
                state.status = StepStatus.WAITING_CONFIRMATION
                state.confirmation_request = confirmation
                self._control.replace_step_interactions(task, step.id)
            self._control.refresh_summary_status(task)
            return
        self._finish_iteration(record, status=IterationStatus.ACCEPTED, now=now)
        loop.status = LoopStatus.ACCEPTED
        loop.completed_at = now
        loop.updated_at = now
        if step is None:
            task.result_data = deepcopy(loop.accepted_candidate)
            task.result_confirmation_request = None
        else:
            state = task.steps[step.id]
            state.status = StepStatus.COMPLETED
            state.output = deepcopy(loop.accepted_candidate)
            state.confirmation_request = None
            state.updated_at = now
            task.output_data[step.id] = deepcopy(loop.accepted_candidate)
        self._control.refresh_summary_status(task)

    async def _ensure_node_iteration(
        self,
        task: TaskInstance,
        step: WorkflowStep,
    ) -> TaskInstance:
        """为一个即将执行的 Convergence Node 创建或继续当前 iteration。"""

        policy = step.convergence
        if policy is None:
            return task
        state = task.steps[step.id]
        if state.loop is None:
            state.loop = LoopExecution(scope=LoopScope.NODE, step_id=step.id)
        loop = state.loop
        if loop.status in {LoopStatus.IDLE, LoopStatus.ITERATING}:
            task = await self._reserve_iteration(task, loop=loop, policy=policy)
        if loop.status is not LoopStatus.RUNNING_BODY:
            raise WorkflowStateError(
                f"node loop {loop.loop_id} cannot run body from {loop.status.value}"
            )
        return task

    def _promote_node_candidate(
        self,
        task: TaskInstance,
        *,
        step: WorkflowStep,
        candidate: dict[str, Any],
        confirmation_request: Any | None,
        usage: ExecutionUsage,
        body_execution_id: str | None = None,
        child_task_id: str | None = None,
    ) -> None:
        """把 Node Body 的返回值提升为尚未提交的 Candidate。

        Candidate 只进入 ``LoopExecution`` 和 ``StepExecution.output``。在 Evaluator 接受
        前绝不能写入 ``TaskInstance.output_data``，否则下游步骤可能在评价尚未结束时
        读取并继续执行，之后 ITERATE 已无法收回那些行为。
        """

        state = task.steps[step.id]
        loop = state.loop
        if loop is None or loop.status is not LoopStatus.RUNNING_BODY:
            raise WorkflowStateError(
                f"step {step.id} produced a candidate without a running node loop"
            )
        record = self._current_iteration_record(loop)
        if body_execution_id is not None:
            record.body_execution_id = body_execution_id
        if child_task_id is not None:
            record.child_task_id = child_task_id
        normalized = deepcopy(candidate)
        candidate_hash = self._candidate_hash(normalized)
        loop.candidate_revision += 1
        loop.current_candidate = normalized
        loop.candidate_hash = candidate_hash
        loop.post_accept_confirmation_request = confirmation_request
        loop.status = LoopStatus.CANDIDATE_READY
        loop.evaluation_id = None
        loop.evaluator_cursor = 0
        loop.partial_evaluations = ()
        loop.pending_external_request = None
        loop.usage = self._add_usage(loop.usage, usage)
        loop.updated_at = utc_now()
        record.candidate_revision = loop.candidate_revision
        record.candidate = deepcopy(normalized)
        record.candidate_hash = candidate_hash
        record.usage = self._add_usage(record.usage, usage)
        record.status = IterationStatus.CANDIDATE_READY
        state.status = StepStatus.EVALUATING
        state.output = deepcopy(normalized)
        state.input_requests = ()
        state.confirmation_request = None
        state.error = None
        state.updated_at = utc_now()
        task.output_data.pop(step.id, None)

    def _mark_node_producer_failed(
        self,
        task: TaskInstance,
        *,
        step_id: str,
        error: str,
    ) -> None:
        """让 Producer 异常直接结束 Node Loop，而不是被误当成质量 ITERATE。"""

        state = task.steps[step_id]
        loop = state.loop
        if loop is None or loop.status in {
            LoopStatus.ACCEPTED,
            LoopStatus.FAILED,
            LoopStatus.EXHAUSTED,
            LoopStatus.CANCELLED,
        }:
            return
        now = utc_now()
        if loop.iterations:
            record = self._current_iteration_record(loop)
            self._finish_iteration(
                record,
                status=IterationStatus.FAILED,
                now=now,
            )
        loop.status = LoopStatus.FAILED
        loop.completed_at = now
        loop.updated_at = now
        self._clear_evaluation_claim(loop)
        loop.pending_external_request = None
        self._control.cancel_loop_interactions(task, loop.loop_id, reason=error)

    async def _execute_evaluator(
        self,
        task: TaskInstance,
        *,
        owner_id: str,
        step: WorkflowStep | None,
        policy: ConvergencePolicy,
        loop: LoopExecution,
    ) -> tuple[
        TaskInstance,
        EvaluationDispatch | Exception,
        bool,
        EvaluationLease,
    ]:
        """在独立 EvaluationLease 下调用 Registry，并持续续约围栏。"""

        evaluation_id = loop.evaluation_id or str(uuid4())
        now = utc_now()
        loop.evaluation_id = evaluation_id
        loop.status = LoopStatus.EVALUATING
        loop.evaluation_last_heartbeat_at = now
        loop.evaluation_lease_expires_at = now + timedelta(
            seconds=self._execution_policy.lease_seconds
        )
        loop.updated_at = now
        record = self._current_iteration_record(loop)
        record.status = IterationStatus.EVALUATING
        if step is not None:
            task.steps[step.id].status = StepStatus.EVALUATING
        self._control.refresh_summary_status(task)
        task = await self._save(task)
        lease = EvaluationLease(
            step_id=step.id if step is not None else None,
            loop_id=loop.loop_id,
            evaluation_id=evaluation_id,
            candidate_revision=loop.candidate_revision,
        )
        stored_loop = (
            task.steps[step.id].loop if step is not None else task.workflow_loop
        )
        assert stored_loop is not None
        business_task = self._tree.business_task_snapshot(
            task,
            consumer="evaluator",
        )
        context = EvaluationContext(
            task=business_task,
            memory_context=await self._memory_context_for_task(task),
            step=step.model_copy(deep=True) if step is not None else None,
            loop=stored_loop.model_copy(deep=True),
            candidate=deepcopy(stored_loop.current_candidate),
            candidate_revision=stored_loop.candidate_revision,
            iteration_feedback=stored_loop.latest_feedback,
            input_data=deepcopy(business_task.input_data),
            dependency_outputs=(
                self._control.dependency_outputs(task, step) if step is not None else {}
            ),
            evaluation_id=evaluation_id,
        )
        registry = self._evaluators.get(
            task.workflow_namespace,
            task.task_name,
            task.definition_version,
        )
        heartbeat_state = _EvaluationHeartbeatState(task=task)
        stop = asyncio.Event()

        async def heartbeat_loop() -> None:
            while True:
                try:
                    await asyncio.wait_for(
                        stop.wait(),
                        timeout=self._execution_policy.heartbeat_interval_seconds,
                    )
                    return
                except TimeoutError:
                    heartbeat_at = utc_now()
                    try:
                        renewal = await self._repository.renew_evaluation_lease(
                            task.id,
                            owner_id=owner_id,
                            task_domain=task.task_domain,
                            heartbeat=EvaluationLeaseHeartbeat(
                                step_id=lease.step_id,
                                loop_id=lease.loop_id,
                                evaluation_id=lease.evaluation_id,
                                candidate_revision=lease.candidate_revision,
                                heartbeat_at=heartbeat_at,
                                lease_expires_at=heartbeat_at
                                + timedelta(
                                    seconds=self._execution_policy.lease_seconds
                                ),
                            ),
                        )
                    except Exception:
                        heartbeat_state.lost = True
                        return
                    if renewal is None or renewal.renewed_lease != lease:
                        heartbeat_state.lost = True
                        return
                    heartbeat_state.task = renewal.task

        heartbeat_task = asyncio.create_task(heartbeat_loop())
        try:
            try:
                dispatch: EvaluationDispatch | Exception = await registry.evaluate(
                    policy.evaluator,
                    context,
                    cursor=stored_loop.evaluator_cursor,
                    partial_outcomes=stored_loop.partial_evaluations,
                )
            except Exception as exc:
                dispatch = exc
        finally:
            stop.set()
            with suppress(asyncio.CancelledError):
                await heartbeat_task
        return heartbeat_state.task, dispatch, heartbeat_state.lost, lease

    async def _wait_for_human(
        self,
        task: TaskInstance,
        *,
        step: WorkflowStep | None,
        policy: ConvergencePolicy,
        loop: LoopExecution,
        context: EvaluationContext,
    ) -> None:
        """调用明确声明的 HumanEvaluator，并持久化唯一 Review 交互。"""

        if policy.escalation_evaluator is None:
            raise WorkflowStateError(f"loop {loop.loop_id} has no escalation_evaluator")
        registry = self._evaluators.get(
            task.workflow_namespace,
            task.task_name,
            task.definition_version,
        )
        dispatch = await registry.evaluate(policy.escalation_evaluator, context)
        if dispatch.review_request is None:
            raise WorkflowStateError(
                "escalation_evaluator must produce a human ReviewRequest"
            )
        loop.evaluator_cursor = 0
        loop.partial_evaluations = ()
        loop.pending_external_request = None
        self._clear_evaluation_claim(loop)
        loop.status = LoopStatus.WAITING_REVIEW
        loop.updated_at = utc_now()
        record = self._current_iteration_record(loop)
        record.status = IterationStatus.WAITING_REVIEW
        if step is not None:
            task.steps[step.id].status = StepStatus.WAITING_REVIEW
        self._control.replace_loop_review_interaction(
            task,
            review_request=dispatch.review_request,
            step_id=step.id if step is not None else None,
        )
        self._control.refresh_summary_status(task)

    async def _apply_evaluation_dispatch(
        self,
        task: TaskInstance,
        *,
        step: WorkflowStep | None,
        policy: ConvergencePolicy,
        loop: LoopExecution,
        dispatch: EvaluationDispatch,
    ) -> None:
        """把 Registry 三分支结果转换为 Loop 状态或最终评价。"""

        loop.evaluator_cursor = dispatch.next_cursor
        loop.partial_evaluations = dispatch.partial_outcomes
        if dispatch.review_request is not None:
            self._clear_evaluation_claim(loop)
            loop.status = LoopStatus.WAITING_REVIEW
            loop.updated_at = utc_now()
            self._current_iteration_record(loop).status = IterationStatus.WAITING_REVIEW
            if step is not None:
                task.steps[step.id].status = StepStatus.WAITING_REVIEW
            self._control.replace_loop_review_interaction(
                task,
                review_request=dispatch.review_request,
                step_id=step.id if step is not None else None,
            )
            self._control.refresh_summary_status(task)
            return
        if dispatch.external_request is not None:
            self._clear_evaluation_claim(loop)
            loop.pending_external_request = dispatch.external_request
            loop.status = LoopStatus.WAITING_EXTERNAL_EVALUATION
            loop.updated_at = utc_now()
            self._current_iteration_record(
                loop
            ).status = IterationStatus.WAITING_EXTERNAL_EVALUATION
            if step is not None:
                task.steps[step.id].status = StepStatus.WAITING_EXTERNAL_EVALUATION
            self._control.refresh_summary_status(task)
            return
        outcome = dispatch.outcome
        if outcome is None:
            raise WorkflowStateError("evaluator dispatch has no result")
        if outcome.verdict is EvaluationVerdict.NEEDS_HUMAN:
            record = self._current_iteration_record(loop)
            record.evaluation = outcome
            loop.evaluator_cursor = 0
            loop.partial_evaluations = ()
            business_task = self._tree.business_task_snapshot(
                task,
                consumer="evaluator_escalation",
            )
            context = EvaluationContext(
                task=business_task,
                memory_context=await self._memory_context_for_task(task),
                step=step.model_copy(deep=True) if step is not None else None,
                loop=loop.model_copy(deep=True),
                candidate=deepcopy(loop.current_candidate),
                candidate_revision=loop.candidate_revision,
                iteration_feedback=loop.latest_feedback,
                input_data=deepcopy(business_task.input_data),
                dependency_outputs=(
                    self._control.dependency_outputs(task, step)
                    if step is not None
                    else {}
                ),
                evaluation_id=loop.evaluation_id or outcome.evaluation_id,
            )
            await self._wait_for_human(
                task,
                step=step,
                policy=policy,
                loop=loop,
                context=context,
            )
            return
        self._reduce_final_outcome(
            task=task,
            step=step,
            policy=policy,
            loop=loop,
            outcome=outcome,
        )

    async def _apply_evaluator_error(
        self,
        task: TaskInstance,
        *,
        step: WorkflowStep | None,
        policy: ConvergencePolicy,
        loop: LoopExecution,
        error: BaseException,
    ) -> None:
        """按静态策略处理 Evaluator 异常；不会重新执行 Evaluator。"""

        initial_error = error
        self._clear_evaluation_claim(loop)
        if policy.on_evaluator_error is EvaluatorErrorAction.NEEDS_HUMAN:
            if loop.evaluation_id is None:
                loop.evaluation_id = str(uuid4())
            business_task = self._tree.business_task_snapshot(
                task,
                consumer="evaluator_error_escalation",
            )
            context = EvaluationContext(
                task=business_task,
                memory_context=await self._memory_context_for_task(task),
                step=step.model_copy(deep=True) if step is not None else None,
                loop=loop.model_copy(deep=True),
                candidate=deepcopy(loop.current_candidate),
                candidate_revision=loop.candidate_revision,
                iteration_feedback=loop.latest_feedback,
                input_data=deepcopy(business_task.input_data),
                dependency_outputs=(
                    self._control.dependency_outputs(task, step)
                    if step is not None
                    else {}
                ),
                evaluation_id=loop.evaluation_id,
            )
            try:
                await self._wait_for_human(
                    task,
                    step=step,
                    policy=policy,
                    loop=loop,
                    context=context,
                )
            except Exception as escalation_error:
                error = escalation_error
            else:
                return
        now = utc_now()
        record = self._current_iteration_record(loop)
        self._finish_iteration(record, status=IterationStatus.FAILED, now=now)
        loop.status = LoopStatus.FAILED
        loop.completed_at = now
        loop.updated_at = now
        task.error = f"evaluator failed: {type(error).__name__}: {error}"
        # ``ConvergencePolicy`` 只保存 EvaluatorRef。排查 AI Prompt、Human prompt builder
        # 或 Composite 子项失败时，还必须知道当时实际装配的 EvaluatorDefinition。
        # Definition 解析本身不应覆盖原始异常；若 Registry 快照也损坏，就把第二个问题
        # 作为诊断字段记录，仍以最初的 Evaluator 异常作为 WorkflowFailure 根因。
        evaluator_definitions: dict[str, Any]
        try:
            registry = self._evaluators.get(
                task.workflow_namespace,
                task.task_name,
                task.definition_version,
            )
            evaluator_definitions = {
                "primary": registry.get(policy.evaluator).model_dump(mode="json"),
                "escalation": (
                    registry.get(policy.escalation_evaluator).model_dump(mode="json")
                    if policy.escalation_evaluator is not None
                    else None
                ),
            }
        except Exception as definition_error:
            evaluator_definitions = {
                "definition_resolution_error": exception_diagnostic(definition_error)
            }
        failure = _log_task_failure(
            task=task,
            step=step,
            loop=loop,
            stage="evaluator_execution",
            reason_code="workflow_evaluator_failed",
            error=error,
            diagnostic_context={
                "policy": policy.model_dump(mode="json"),
                "evaluator_definitions": evaluator_definitions,
                "candidate": deepcopy(loop.current_candidate),
                "candidate_revision": loop.candidate_revision,
                "task_input_data": deepcopy(task.input_data),
                "dependency_outputs": (
                    self._control.dependency_outputs(task, step)
                    if step is not None
                    else {}
                ),
                "initial_evaluator_exception": exception_diagnostic(initial_error),
                "final_evaluator_exception": exception_diagnostic(error),
            },
        )
        task.failure = failure
        if step is not None:
            state = task.steps[step.id]
            state.status = StepStatus.FAILED
            state.error = task.error
            state.failure = failure
            state.updated_at = now
        self._control.refresh_summary_status(task)

    async def _advance_one_evaluation(
        self,
        task: TaskInstance,
        *,
        owner_id: str,
        step: WorkflowStep | None,
        policy: ConvergencePolicy,
        loop: LoopExecution,
    ) -> TaskInstance:
        """认领并完成一次当前 Candidate 的评价提交。"""

        now = utc_now()
        if loop.status is LoopStatus.EVALUATING:
            expiry = loop.evaluation_lease_expires_at
            if expiry is not None and expiry > now:
                # 另一个 worker 仍持有租约，本次只观察，不重放 Evaluator。
                return task
            await self._apply_evaluator_error(
                task,
                step=step,
                policy=policy,
                loop=loop,
                error=WorkflowStateError("evaluation lease expired before recovery"),
            )
            return await self._save(task)
        if loop.status is not LoopStatus.CANDIDATE_READY:
            return task
        task, dispatch, lost, lease = await self._execute_evaluator(
            task,
            owner_id=owner_id,
            step=step,
            policy=policy,
            loop=loop,
        )
        if lost:
            current = await self._repository.get(
                task.id,
                owner_id=owner_id,
                task_domain=task.task_domain,
            )
            return current or task
        stored_loop = (
            task.steps[step.id].loop if step is not None else task.workflow_loop
        )
        if stored_loop is None:
            raise WorkflowStateError("evaluation result has no active loop")
        if isinstance(dispatch, Exception):
            evaluation_error: BaseException = dispatch
            accounting_errors: list[BaseException] = []
            if isinstance(dispatch, CompositeEvaluatorExecutionError):
                # Registry 在同一次 Composite 调用中可能先完成若干子评价，再在后续子项
                # 失败。先把新增前缀按正常结果计量并保存在 Loop 中，再处理真正 cause；
                # 这样 on_evaluator_error 转人工或失败都不会让已发生的模型消耗消失。
                try:
                    task = await self._account_evaluation_outcomes(
                        task,
                        step=step,
                        loop=stored_loop,
                        outcomes=self._new_composite_outcomes(
                            loop=stored_loop,
                            completed=dispatch.partial_outcomes,
                        ),
                        source="composite evaluator partial outcomes before failure",
                    )
                except Exception as partial_usage_error:
                    accounting_errors.append(partial_usage_error)
                stored_loop.partial_evaluations = dispatch.partial_outcomes
                stored_loop.evaluator_cursor = len(dispatch.partial_outcomes)
                evaluation_error = dispatch.cause
            try:
                task = await self._account_evaluator_error_usage(
                    task,
                    step=step,
                    loop=stored_loop,
                    error=evaluation_error,
                )
            except Exception as usage_error:
                # 用量报告不完整本身就是 Evaluator 执行契约错误。已知的 token/cost 已由
                # 计量方法先保存到当前快照，下面再按静态 on_evaluator_error 归约。
                accounting_errors.append(usage_error)
            if accounting_errors:
                details = "; ".join(
                    f"{type(item).__name__}: {item}" for item in accounting_errors
                )
                evaluation_error = WorkflowStateError(
                    f"{type(evaluation_error).__name__}: {evaluation_error}; "
                    f"usage accounting: {details}"
                )
            await self._apply_evaluator_error(
                task,
                step=step,
                policy=policy,
                loop=stored_loop,
                error=evaluation_error,
            )
        else:
            try:
                task = await self._account_evaluation_outcomes(
                    task,
                    step=step,
                    loop=stored_loop,
                    outcomes=self._new_dispatch_outcomes(
                        task,
                        policy=policy,
                        loop=stored_loop,
                        dispatch=dispatch,
                    ),
                    source="evaluator dispatch",
                )
            except Exception as usage_error:
                await self._apply_evaluator_error(
                    task,
                    step=step,
                    policy=policy,
                    loop=stored_loop,
                    error=usage_error,
                )
            else:
                try:
                    await self._apply_evaluation_dispatch(
                        task,
                        step=step,
                        policy=policy,
                        loop=stored_loop,
                        dispatch=dispatch,
                    )
                except Exception as dispatch_error:
                    # Registry 已经完成评价以后，Human prompt builder、NEEDS_HUMAN
                    # 升级或最终归约仍可能失败。这些异常不再越过 Engine 变成没有
                    # WorkflowFailure 的 Service 错误，而是走同一 Evaluator 失败链。
                    await self._apply_evaluator_error(
                        task,
                        step=step,
                        policy=policy,
                        loop=stored_loop,
                        error=dispatch_error,
                    )
        task.updated_at = utc_now()
        committed = await self._repository.commit_evaluation_outcome(
            task,
            lease=lease,
        )
        if committed is None:
            current = await self._repository.get(
                task.id,
                owner_id=owner_id,
                task_domain=task.task_domain,
            )
            return current or task
        return committed

    async def _advance_supervisor(
        self,
        task: TaskInstance,
        *,
        owner_id: str,
        interaction_responses: dict[str, WorkflowInteractionResponse] | None,
    ) -> _AdvanceOutcome:
        """推进一个逻辑 WorkflowSupervisor，而不是在它身上执行 DAG。

        每个 iteration 都创建独立 ``WORKFLOW_RUN``。旧 Run 的步骤、消息和副作用记录
        保持原样；Supervisor 只保存正式 Candidate、评价与最终 ``result_data``。若把
        Supervisor 当普通 Task 清空 ``steps`` 重跑，历史轮次会消失，恢复时也无法判断
        哪个 Run 对应当前 Candidate。
        """

        definition = self._definitions.get(
            task.workflow_namespace,
            task.task_name,
            task.definition_version,
        )
        policy = definition.convergence
        loop = task.workflow_loop
        if policy is None or loop is None:
            raise WorkflowStateError(
                "convergence supervisor has no workflow convergence definition"
            )
        if interaction_responses:
            trusted_parent_metadata = self._tree.trusted_parent_metadata(task)
            applied = self._apply_interaction_responses(task, interaction_responses)
            if not applied:
                self._control.refresh_summary_status(task)
                return _AdvanceOutcome(task)
            task.input_data = self._tree.normalize_task_input(
                definition,
                task.input_data,
                trusted_parent_metadata=trusted_parent_metadata,
            )
            loop = task.workflow_loop
            assert loop is not None
        self._control.refresh_summary_status(task)
        if task.status.terminal:
            stored = await self._save(task)
            if stored.status is TaskStatus.FAILED:
                return _AdvanceOutcome(await self._fail_and_cancel_descendants(stored))
            return _AdvanceOutcome(stored)
        if loop.status in {
            LoopStatus.WAITING_REVIEW,
            LoopStatus.WAITING_EXTERNAL_EVALUATION,
            LoopStatus.WAITING_CONFIRMATION,
        }:
            # 有新交互时，callback 可能已经把 WAITING 状态改成 ITERATING/ACCEPTED；只有
            # 仍然等待时才保存并返回，不会在没有回答的情况下重新调用 Evaluator。
            return _AdvanceOutcome(
                await self._save(task) if interaction_responses else task
            )
        if loop.status in {LoopStatus.CANDIDATE_READY, LoopStatus.EVALUATING}:
            task = await self._advance_one_evaluation(
                task,
                owner_id=owner_id,
                step=None,
                policy=policy,
                loop=loop,
            )
            loop = task.workflow_loop
            assert loop is not None
            if task.status is TaskStatus.FAILED:
                return _AdvanceOutcome(await self._fail_and_cancel_descendants(task))
            if loop.status in {
                LoopStatus.ACCEPTED,
                LoopStatus.WAITING_REVIEW,
                LoopStatus.WAITING_EXTERNAL_EVALUATION,
                LoopStatus.WAITING_CONFIRMATION,
                LoopStatus.EVALUATING,
            }:
                return _AdvanceOutcome(task)

        if loop.status is LoopStatus.RUNNING_BODY:
            record = self._current_iteration_record(loop)
            if record.child_task_id is None:
                error = WorkflowStateError(
                    f"workflow loop {loop.loop_id} has no current WORKFLOW_RUN"
                )
                now = utc_now()
                self._finish_iteration(
                    record,
                    status=IterationStatus.FAILED,
                    now=now,
                )
                loop.status = LoopStatus.FAILED
                loop.completed_at = now
                loop.updated_at = now
                task.error = str(error)
                task.failure = _log_task_failure(
                    task=task,
                    loop=loop,
                    stage="workflow_supervisor_state",
                    reason_code="workflow_run_identity_missing",
                    error=error,
                    diagnostic_context={
                        "iteration_record": record.model_dump(mode="json"),
                        "workflow_definition": {
                            "workflow_namespace": definition.workflow_namespace,
                            "name": definition.name,
                            "version": definition.version,
                            "result_step_id": definition.result_step_id,
                            "result_model": (
                                definition.result_model.__name__
                                if definition.result_model is not None
                                else None
                            ),
                            "convergence": (
                                definition.convergence.model_dump(mode="json")
                                if definition.convergence is not None
                                else None
                            ),
                        },
                    },
                )
                self._control.refresh_summary_status(task)
                stored = await self._save(task)
                return _AdvanceOutcome(await self._fail_and_cancel_descendants(stored))
            run = await self._repository.get(
                record.child_task_id,
                owner_id=task.owner_id,
                task_domain=task.task_domain,
            )
            if run is None:
                error = WorkflowStateError(
                    f"workflow run is unavailable: {record.child_task_id}"
                )
                now = utc_now()
                self._finish_iteration(
                    record,
                    status=IterationStatus.FAILED,
                    now=now,
                )
                loop.status = LoopStatus.FAILED
                loop.completed_at = now
                loop.updated_at = now
                task.error = str(error)
                task.failure = _log_task_failure(
                    task=task,
                    loop=loop,
                    stage="workflow_supervisor_state",
                    reason_code="workflow_run_unavailable",
                    error=error,
                    diagnostic_context={
                        "missing_workflow_run_id": record.child_task_id,
                        "iteration_record": record.model_dump(mode="json"),
                        "workflow_definition": {
                            "workflow_namespace": definition.workflow_namespace,
                            "name": definition.name,
                            "version": definition.version,
                            "result_step_id": definition.result_step_id,
                            "result_model": (
                                definition.result_model.__name__
                                if definition.result_model is not None
                                else None
                            ),
                            "convergence": (
                                definition.convergence.model_dump(mode="json")
                                if definition.convergence is not None
                                else None
                            ),
                        },
                    },
                )
                self._control.refresh_summary_status(task)
                stored = await self._save(task)
                return _AdvanceOutcome(await self._fail_and_cancel_descendants(stored))
            if (
                run.execution_kind is not TaskExecutionKind.WORKFLOW_RUN
                or run.supervisor_task_id != task.id
                or run.workflow_iteration != record.iteration_number
                or run.id != record.child_task_id
            ):
                # Repository 的唯一索引阻止正常创建路径产生错配；Engine 仍在每次恢复时
                # 复核，防止损坏快照把另一轮或另一 Supervisor 的结果冒充当前 Candidate。
                error = WorkflowStateError(
                    "workflow run identity does not match the active iteration record"
                )
                now = utc_now()
                self._finish_iteration(
                    record,
                    status=IterationStatus.FAILED,
                    now=now,
                )
                loop.status = LoopStatus.FAILED
                loop.completed_at = now
                loop.updated_at = now
                task.error = str(error)
                task.failure = _log_task_failure(
                    task=task,
                    loop=loop,
                    stage="workflow_supervisor_state",
                    reason_code="workflow_run_identity_mismatch",
                    error=error,
                    diagnostic_context={
                        "iteration_record": record.model_dump(mode="json"),
                        "workflow_run": run.model_dump(mode="json"),
                        "expected": {
                            "execution_kind": TaskExecutionKind.WORKFLOW_RUN.value,
                            "supervisor_task_id": task.id,
                            "workflow_iteration": record.iteration_number,
                            "workflow_run_id": record.child_task_id,
                        },
                    },
                )
                self._control.refresh_summary_status(task)
                stored = await self._save(task)
                return _AdvanceOutcome(await self._fail_and_cancel_descendants(stored))
            if not run.status.terminal:
                # 恢复时只有 READY/BLOCKED Run 需要重新加入执行队列。已经等待 Input、
                # child、确认或有效 lease 的 Run 必须保持稳定；若仍反复让 Supervisor 与
                # Run 互相入队，会在没有任何状态变化时耗尽 max_task_transitions。
                runnable = run.status in {TaskStatus.READY, TaskStatus.BLOCKED}
                return _AdvanceOutcome(task, (run.id,) if runnable else ())
            if run.status is not TaskStatus.COMPLETED:
                now = utc_now()
                self._finish_iteration(
                    record,
                    status=IterationStatus.FAILED,
                    now=now,
                )
                loop.status = LoopStatus.FAILED
                loop.completed_at = now
                loop.updated_at = now
                task.error = (
                    f"workflow run {run.id} ended as {run.status.value}: "
                    f"{run.error or 'producer did not complete'}"
                )
                # Workflow Convergence 的 Supervisor 不是根因发生地。正常情况下直接复制
                # WORKFLOW_RUN 的 WorkflowFailure；但历史上仍可能存在只写 run.error 的
                # 终态路径。发现这种不变量破坏时必须生成一次带完整 Run 快照的兜底根因，
                # 不能继续把 None 传播到 Service。
                task.failure = (
                    deepcopy(run.failure)
                    if run.failure is not None
                    else _log_task_failure(
                        task=run,
                        loop=run.workflow_loop,
                        stage="workflow_run_terminal_state",
                        reason_code="workflow_run_terminal_without_detail",
                        error=WorkflowStateError(
                            f"workflow run {run.id} ended as {run.status.value} "
                            f"without WorkflowFailure: "
                            f"{run.error or 'producer did not provide an error'}"
                        ),
                        diagnostic_context={
                            "supervisor_task": task.model_dump(mode="json"),
                            "iteration_record": record.model_dump(mode="json"),
                            "workflow_run": run.model_dump(mode="json"),
                        },
                    )
                )
                self._control.refresh_summary_status(task)
                stored = await self._save(task)
                return _AdvanceOutcome(await self._fail_and_cancel_descendants(stored))
            assert definition.result_step_id is not None
            try:
                if definition.result_step_id not in run.output_data:
                    raise WorkflowStateError(
                        "workflow run did not produce result_step_id output"
                    )
                candidate = definition.normalize_result(
                    run.output_data[definition.result_step_id]
                )
            except Exception as exc:
                now = utc_now()
                self._finish_iteration(
                    record,
                    status=IterationStatus.FAILED,
                    now=now,
                )
                loop.status = LoopStatus.FAILED
                loop.completed_at = now
                loop.updated_at = now
                task.error = (
                    f"workflow result contract failed: {type(exc).__name__}: {exc}"
                )
                task.failure = _log_task_failure(
                    task=task,
                    loop=loop,
                    stage="workflow_result_contract",
                    reason_code="workflow_result_contract_failed",
                    error=exc,
                    diagnostic_context={
                        "result_step_id": definition.result_step_id,
                        "result_model": (
                            definition.result_model.__name__
                            if definition.result_model is not None
                            else None
                        ),
                        "result_schema": (
                            definition.result_model.model_json_schema()
                            if definition.result_model is not None
                            else None
                        ),
                        "workflow_run": run.model_dump(mode="json"),
                        "workflow_run_output_data": deepcopy(run.output_data),
                        "iteration_record": record.model_dump(mode="json"),
                    },
                )
                self._control.refresh_summary_status(task)
                stored = await self._save(task)
                return _AdvanceOutcome(await self._fail_and_cancel_descendants(stored))
            # WORKFLOW_RUN 内的普通 Step、Node Loop 和业务 Subworkflow 已分别把真实
            # 模型调用计入根预算。Supervisor 此处只把这一轮 Producer 的确定性总量加入
            # 自己的局部 Loop，供 max_model_tokens/max_cost 决定能否开启下一轮；不能再
            # 写根预算，否则同一批调用会被计算两次。
            try:
                run_usage = await self._task_execution_usage(run)
            except Exception as exc:
                # Usage 汇总会递归检查 WORKFLOW_RUN 的 Step、Node Loop 和 Subworkflow
                # child。缺失 child、未完成 child 或损坏的用量快照都属于 Supervisor
                # 接受 Candidate 前的硬失败，不能直接把异常抛到 Service 边界并丢失
                # WorkflowFailure。完整 Run/Candidate/Iteration 现场保存在同一条 JSON
                # 日志中，便于判断是任务树断裂还是某个模型调用没有报告用量。
                now = utc_now()
                self._finish_iteration(
                    record,
                    status=IterationStatus.FAILED,
                    now=now,
                )
                loop.status = LoopStatus.FAILED
                loop.completed_at = now
                loop.updated_at = now
                task.error = (
                    f"workflow run usage accounting failed: {type(exc).__name__}: {exc}"
                )
                task.failure = _log_task_failure(
                    task=task,
                    loop=loop,
                    stage="workflow_usage_accounting",
                    reason_code="workflow_run_usage_accounting_failed",
                    error=exc,
                    diagnostic_context={
                        "workflow_run": run.model_dump(mode="json"),
                        "normalized_candidate": deepcopy(candidate),
                        "iteration_record": record.model_dump(mode="json"),
                    },
                )
                self._control.refresh_summary_status(task)
                stored = await self._save(task)
                return _AdvanceOutcome(await self._fail_and_cancel_descendants(stored))
            record.usage = self._add_usage(record.usage, run_usage)
            loop.usage = self._add_usage(loop.usage, run_usage)
            candidate_hash = self._candidate_hash(candidate)
            loop.candidate_revision += 1
            loop.current_candidate = deepcopy(candidate)
            loop.candidate_hash = candidate_hash
            loop.post_accept_confirmation_request = run.result_confirmation_request
            loop.status = LoopStatus.CANDIDATE_READY
            loop.evaluation_id = None
            loop.evaluator_cursor = 0
            loop.partial_evaluations = ()
            loop.pending_external_request = None
            loop.updated_at = utc_now()
            record.candidate_revision = loop.candidate_revision
            record.candidate = deepcopy(candidate)
            record.candidate_hash = candidate_hash
            record.status = IterationStatus.CANDIDATE_READY
            task = await self._save(task)
            loop = task.workflow_loop
            assert loop is not None
            task = await self._advance_one_evaluation(
                task,
                owner_id=owner_id,
                step=None,
                policy=policy,
                loop=loop,
            )
            loop = task.workflow_loop
            assert loop is not None
            if task.status is TaskStatus.FAILED:
                return _AdvanceOutcome(await self._fail_and_cancel_descendants(task))
            if loop.status is not LoopStatus.ITERATING:
                return _AdvanceOutcome(task)

        if loop.status not in {LoopStatus.IDLE, LoopStatus.ITERATING}:
            return _AdvanceOutcome(task)
        try:
            task = await self._reserve_iteration(task, loop=loop, policy=policy)
        except _LoopBudgetExhausted as exc:
            await self._apply_loop_exhaustion(
                task,
                step=None,
                policy=policy,
                loop=loop,
                reason=str(exc),
            )
            stored = await self._save(task)
            if stored.status is TaskStatus.FAILED:
                return _AdvanceOutcome(await self._fail_and_cancel_descendants(stored))
            return _AdvanceOutcome(stored)
        loop = task.workflow_loop
        assert loop is not None
        # Supervisor 若本身是 Subworkflow child，input_data 中含可信父谱系。WORKFLOW_RUN
        # 不是那条业务父子边，必须只复制业务字段；否则 trusted_parent_metadata 会把它
        # 当成伪造 parent 的根任务并拒绝后续 Input。
        # WORKFLOW_RUN 是同一 Supervisor 下的新一轮业务运行，不是父任务的 child。
        # 只复制业务输入，统一由 TaskTreeOrchestrator 校验并移除 child 谱系字段，避免
        # 领域模型或新 Run 的 trusted_parent_metadata 把内部字段当成用户数据。
        run_input = self._tree.business_input_snapshot(
            task,
            consumer="workflow_run_creation",
        )
        run = TaskInstance.from_definition(
            definition,
            task_domain=task.task_domain,
            owner_id=task.owner_id,
            subject_id=task.subject_id,
            thread_id=task.thread_id,
            root_task_id=task.root_task_id,
            depth=task.depth,
            input_data=run_input,
            execution_kind=TaskExecutionKind.WORKFLOW_RUN,
            supervisor_task_id=task.id,
            workflow_iteration=loop.current_iteration,
            # Feedback 始终保存在 Supervisor 的 LoopExecution；这里仅决定新 Run 的
            # Producer 是否可见。关闭后不把 feedback 复制进 WORKFLOW_RUN，Run 内普通
            # Handler、WorkflowAgent、Dispatch 和 Subworkflow handoff 就都不会收到外层
            # 修改原因，但 Supervisor 后续评价和审计仍使用原始持久化记录。
            workflow_feedback=(
                loop.latest_feedback if policy.pass_feedback_to_producer else None
            ),
        )
        record = self._current_iteration_record(loop)
        record.child_task_id = run.id
        loop.status = LoopStatus.RUNNING_BODY
        loop.updated_at = utc_now()
        self._control.refresh_summary_status(task)
        task.updated_at = utc_now()
        task, stored_run = await self._repository.attach_workflow_run(
            task,
            expected_revision=task.revision,
            run=run,
        )
        return _AdvanceOutcome(task, (stored_run.id,))

    async def _advance_node_evaluations(
        self,
        task: TaskInstance,
        *,
        owner_id: str,
        definition: TaskDefinition,
    ) -> TaskInstance:
        """提升已完成 child Candidate，并推进当前任务中待评价的 Node Loop。"""

        for step in definition.steps:
            policy = step.convergence
            if policy is None:
                continue
            state = task.steps[step.id]
            loop = state.loop
            if (
                loop is not None
                and loop.status is LoopStatus.RUNNING_BODY
                and state.status is StepStatus.WAITING_CHILD
                and state.child_task_status is TaskStatus.COMPLETED
                and state.child_task_id is not None
            ):
                child = await self._repository.get(
                    state.child_task_id,
                    owner_id=task.owner_id,
                    task_domain=task.task_domain,
                )
                if child is None or child.status is not TaskStatus.COMPLETED:
                    raise WorkflowStateError(
                        f"node loop child is not available for usage aggregation: "
                        f"{state.child_task_id}"
                    )
                # Subworkflow 内部已经逐次写过根预算；这里只把 child 的实际总量并入
                # 当前 Node Loop 的局部预算。每个历史 child 只会在所属 iteration 从
                # WAITING_CHILD 提升一次，因此不会因后续 reconcile 重复累计。
                child_usage = await self._task_execution_usage(child)
                self._promote_node_candidate(
                    task,
                    step=step,
                    candidate=state.output,
                    confirmation_request=None,
                    usage=child_usage,
                    child_task_id=state.child_task_id,
                )
            loop = state.loop
            if loop is None or loop.status not in {
                LoopStatus.CANDIDATE_READY,
                LoopStatus.EVALUATING,
            }:
                continue
            task = await self._advance_one_evaluation(
                task,
                owner_id=owner_id,
                step=step,
                policy=policy,
                loop=loop,
            )
            if task.status is TaskStatus.FAILED:
                return task
        return task

    async def _advance_one(
        self,
        task_id: str,
        *,
        owner_id: str,
        task_domain: str,
        interaction_responses: dict[str, WorkflowInteractionResponse] | None,
        max_waves: int,
        require_active: bool,
    ) -> _AdvanceOutcome:
        """推进单个任务；由外层队列负责推进新建子任务和回写父任务。"""

        task = await self._load_required(task_id, owner_id, task_domain)
        # 终态、暂停和 Supervisor 分支都可能需要定义来校验 Loop 或回写 child；因此
        # 必须在这些分支之前按任务冻结版本解析，不能只在普通 DAG 路径中读取。
        definition = self._definitions.get(
            task.workflow_namespace,
            task.task_name,
            task.definition_version,
        )
        if task.status.terminal:
            if interaction_responses:
                # `respond_to_interaction()` 的预检查与这里的第二次读取之间，另一个调用
                # 可能刚好把任务推进到终态。终态不能像普通 status/advance 那样直接
                # 忽略携带的回答：完全相同的已解决回答应幂等成功，不同回答、未知 ID
                # 或损坏快照必须继续由 `TaskStateController` 拒绝。
                applied_new_response = self._apply_interaction_responses(
                    task, interaction_responses
                )
                if applied_new_response:
                    # 合法终态快照不应包含仍可消费的 PENDING 交互。控制器只修改了本次
                    # 内存副本，抛错后不会保存，从而避免异常数据重新打开终态任务。
                    raise WorkflowStateError(
                        f"terminal task cannot accept a new interaction response: {task.id}"
                    )
            return _AdvanceOutcome(task)
        if task.status is TaskStatus.SUSPENDED:
            if interaction_responses:
                # 暂停可能发生在第一次回答成功之后、客户端重试之前。已解决的完全相同
                # 回答仍应返回当前 SUSPENDED 快照；真正的新回答不能借幂等入口绕过
                # resume。若控制器识别到新转换，下面保持原有 suspended 错误且不保存
                # 这个内存副本。
                applied_new_response = self._apply_interaction_responses(
                    task, interaction_responses
                )
                if not applied_new_response:
                    return _AdvanceOutcome(task)
            if require_active:
                raise WorkflowStateError(
                    "suspended task must be resumed before it can advance"
                )
            # 内部父级回写不会解除用户暂停：child 正常完成时只更新父步骤快照，
            # 父任务仍保持 SUSPENDED，等待显式 resume。例外是 child 失败或直接
            # 取消；此时“必要子任务失败”优先于暂停，父步骤和父任务必须失败。
            before = task.model_copy(deep=True)
            await self._tree.reconcile_children(task, definition)
            self._control.refresh_summary_status(task)
            if task.status is TaskStatus.FAILED:
                return _AdvanceOutcome(await self._fail_and_cancel_descendants(task))
            task.status = TaskStatus.SUSPENDED
            task.pending_inputs = ()
            task.pending_interactions = ()
            if task != before:
                return _AdvanceOutcome(await self._save(task))
            return _AdvanceOutcome(task)

        # 任务始终按创建时冻结的定义版本恢复。必须在任何状态写回前解析定义，
        # 这样 RUNNING 步骤的超时回收会使用该次执行实际声明的时限，而不会受
        # 后续发布的同名定义影响。
        if task.execution_kind is TaskExecutionKind.CONVERGENCE_SUPERVISOR:
            return await self._advance_supervisor(
                task,
                owner_id=owner_id,
                interaction_responses=interaction_responses,
            )
        # 一个任务从创建到恢复始终解析同一个 WorkflowAgent。该 Agent 内封装的模型、
        # Prompt、历史消息和 Tool scope 都以 definition key 隔离，父子任务不会共享。
        agent = self._agents.get(
            task.workflow_namespace,
            task.task_name,
            task.definition_version,
        )
        dispatch = DispatchCoordinator(
            dispatches=agent.dispatches,
            control=self._control,
        )
        await self._recover_expired_running_steps(task, definition)
        self._control.refresh_summary_status(task)
        if task.status is TaskStatus.FAILED:
            return _AdvanceOutcome(await self._fail_and_cancel_descendants(task))
        # 另一个实例已经持有仍有效的 lease 时，本次调用只返回当前快照。绝不能
        # 对该任务继续保存、重试或再认领同一 PENDING 步骤，否则会让持有者的
        # heartbeat/finalize 因 revision 冲突而失效。
        if self._has_running_steps(task):
            return _AdvanceOutcome(task)

        if interaction_responses:
            # ``__workflow_parent__`` 属于 Engine 注入的可信谱系，不是业务输入。必须在
            # ``_apply_interaction_responses`` 深度合并用户补丁前冻结并核验原值；若在
            # 合并后才读取，补丁就可能伪造父任务、父步骤、根任务或深度。
            trusted_parent_metadata = self._tree.trusted_parent_metadata(task)
            applied_new_response = self._apply_interaction_responses(
                task, interaction_responses
            )
            if not applied_new_response:
                # 完全相同的回答重放已经在 `TaskStateController` 中完成指纹校验。这里
                # 必须直接返回读取到的权威快照，不能把任务临时写成 RUNNING、递增
                # revision 或继续调度下游步骤；否则“幂等成功”仍会产生额外状态变化。
                self._control.refresh_summary_status(task)
                return _AdvanceOutcome(task)
            # ``TaskStateController`` 只负责把某项精确交互的 ``input_patch`` 合并到任务
            # 快照；字段类型、跨字段 Validator 和额外字段策略属于当前定义的
            # ``TaskDefinition.input_model``。这里在任何新 Step 或 Handler 执行前重新
            # 校验完整业务输入，同时由 ``TaskTreeOrchestrator`` 隔离 child 的可信谱系
            # 元数据。没有这道边界，用户补充资料会成为绕过根任务和 handoff 校验的入口。
            task.input_data = self._tree.normalize_task_input(
                definition,
                task.input_data,
                trusted_parent_metadata=trusted_parent_metadata,
            )

        await self._tree.reconcile_children(task, definition)
        self._control.refresh_summary_status(task)
        if task.status is TaskStatus.FAILED:
            return _AdvanceOutcome(await self._fail_and_cancel_descendants(task))

        task = await self._advance_node_evaluations(
            task,
            owner_id=owner_id,
            definition=definition,
        )
        self._control.refresh_summary_status(task)
        if task.status is TaskStatus.FAILED:
            return _AdvanceOutcome(await self._fail_and_cancel_descendants(task))
        if task.status in {
            TaskStatus.EVALUATING,
            TaskStatus.WAITING_EXTERNAL_EVALUATION,
            TaskStatus.WAITING_REVIEW,
            TaskStatus.WAITING_CONFIRMATION,
        }:
            return _AdvanceOutcome(task)
        if task.status is TaskStatus.COMPLETED:
            # `_advance_one_evaluation()` 已经通过 EvaluationLease 提交了接受结果；这里
            # 不能再普通 save，否则会制造一次没有业务变化的 revision。
            return _AdvanceOutcome(task)

        # 第一条 CAS 边界在任一外部 Handler 或子任务创建前发生。
        task.status = TaskStatus.RUNNING
        task.pending_inputs = ()
        task.pending_selections = ()
        task.pending_interactions = ()
        task = await self._save(task)
        attempted: set[str] = set()
        created_child_ids: list[str] = []
        wave_budget_exhausted = True

        for _wave in range(max_waves):
            ready = self._control.ready_steps(task, definition, attempted)
            if not ready:
                wave_budget_exhausted = False
                break
            # 每一波都重新解析根记忆。根任务只返回创建时冻结的快照；child 和
            # WORKFLOW_RUN 则按 root_task_id 读取同一份根快照，不会在普通推进中刷新，
            # 更不会让某个 Handler 改写任务主体。
            memory_context = await self._memory_context_for_task(task)

            # Node Convergence 的 iteration 必须在 Dispatch Agent、Subworkflow handoff
            # Agent 或 Handler 接触模型/外部系统之前持久化。Input 与 Selection 等待只会
            # 继续这同一轮，因此恢复后不会重复占用根预算。
            started_node_iteration = False
            exhausted_node_iteration = False
            for step in ready:
                if step.convergence is None:
                    continue
                loop = task.steps[step.id].loop
                if loop is None or loop.status in {
                    LoopStatus.IDLE,
                    LoopStatus.ITERATING,
                }:
                    try:
                        task = await self._ensure_node_iteration(task, step)
                    except _LoopBudgetExhausted as exc:
                        active_loop = task.steps[step.id].loop
                        if active_loop is None:
                            # `_ensure_node_iteration()` 在检查预算前会建立 LoopExecution；
                            # 缺失表示快照在同一调用中被异常篡改，不能伪造耗尽状态。
                            raise WorkflowStateError(
                                f"step {step.id} lost its loop during budget handling"
                            ) from exc
                        await self._apply_loop_exhaustion(
                            task,
                            step=step,
                            policy=step.convergence,
                            loop=active_loop,
                            reason=str(exc),
                        )
                        exhausted_node_iteration = True
                        break
                    started_node_iteration = True
            if started_node_iteration or exhausted_node_iteration:
                self._control.refresh_summary_status(task)
                task = await self._save(task)
            if exhausted_node_iteration:
                if task.status is TaskStatus.FAILED:
                    return _AdvanceOutcome(
                        await self._fail_and_cancel_descendants(task),
                        tuple(created_child_ids),
                    )
                if task.status in {
                    TaskStatus.WAITING_REVIEW,
                    TaskStatus.WAITING_CONFIRMATION,
                }:
                    return _AdvanceOutcome(task, tuple(created_child_ids))
                # ACCEPT_LAST 可能已经完成当前 Node 并解锁下游。重新计算 ready，不能
                # 继续使用耗尽前保存的列表再次执行同一节点。
                continue

            skill_steps: list[tuple[WorkflowStep, WorkflowStep]] = [
                (step, step) for step in ready if step.kind is WorkflowStepKind.SKILL
            ]
            subworkflow_steps: list[tuple[WorkflowStep, SubworkflowCallDefinition]] = [
                (step, step.subworkflow)
                for step in ready
                if step.kind is WorkflowStepKind.SUBWORKFLOW
                and step.subworkflow is not None
            ]
            for step in (
                step for step in ready if step.kind is WorkflowStepKind.DISPATCH
            ):
                state = task.steps[step.id]
                try:
                    if (
                        state.dispatch_decision is not None
                        and state.dispatch_decision.selected_candidate is not None
                    ):
                        # Node Convergence 的下一轮继续使用第一轮冻结的选择，不重复执行
                        # Rule 或 LLM，也不再次打扰用户。Workflow Convergence 会创建新的
                        # WORKFLOW_RUN，因此新 Run 仍会自然得到一次全新的 Dispatch。
                        candidate = state.dispatch_decision.selected_candidate
                    else:
                        business_input_data = self._tree.business_input_snapshot(
                            task,
                            consumer=f"dispatch:{step.id}",
                        )
                        rule_evaluation = await dispatch.evaluate_rule(
                            task,
                            step,
                            memory_context=memory_context,
                            business_input_data=business_input_data,
                        )
                        llm_decision = None
                        if step.dispatch is None:
                            raise WorkflowStateError(
                                f"dispatch step {step.id} has no definition"
                            )
                        if step.dispatch.selector.uses_llm:
                            # Rule 已经先完成硬过滤。`prepare_dispatch()` 的 Tool enum 只
                            # 使用 `allowed_candidates`，因此模型从请求层到服务端复核层
                            # 都不能选择 Rule 排除的目标。RULE 路径完全跳过本分支。
                            llm_decision, messages = await agent.prepare_dispatch(
                                task=task,
                                business_input_data=business_input_data,
                                memory_context=memory_context,
                                step=step,
                                allowed_candidates=(rule_evaluation.allowed_candidates),
                                rule_recommended_candidate_id=(
                                    rule_evaluation.rule_recommended_candidate_id
                                ),
                                rule_reason=rule_evaluation.rule_reason,
                                dependency_outputs=(
                                    self._control.dependency_outputs(task, step)
                                ),
                            )
                            state.agent_decision = llm_decision
                            task.agent_messages = (*task.agent_messages, *messages)
                            agent_usage = self._record_agent_message_usage(
                                state,
                                messages,
                            )
                            task = await self._account_producer_usage(
                                task,
                                step=step,
                                usage=agent_usage,
                                source=f"dispatch agent for step {step.id}",
                                managed_model_call=True,
                            )
                        else:
                            # RULE 是真正的纯规则选择：没有 AIMessage、ToolMessage、
                            # agent usage 或伪造的 DispatchLlmDecision。
                            state.agent_decision = None
                        candidate = dispatch.resolve(
                            task,
                            step,
                            rule_evaluation=rule_evaluation,
                            llm_decision=llm_decision,
                        )
                except Exception as exc:
                    try:
                        task = await self._account_failed_producer_usage(
                            task,
                            step=step,
                            state=state,
                            error=exc,
                            source=f"failed dispatch selector for step {step.id}",
                        )
                    except Exception as usage_error:
                        exc = WorkflowStateError(
                            f"{type(exc).__name__}: {exc}; usage accounting: "
                            f"{type(usage_error).__name__}: {usage_error}"
                        )
                    failure = _log_step_failure(
                        task=task,
                        step=step,
                        stage="dispatch",
                        error=exc,
                        execution_id=state.execution_id,
                    )
                    state.status = StepStatus.FAILED
                    state.error = f"{type(exc).__name__}: {exc}"
                    state.failure = failure
                    self._mark_node_producer_failed(
                        task,
                        step_id=step.id,
                        error=state.error,
                    )
                    state.updated_at = utc_now()
                    task.error = f"dispatch {step.id} failed: {exc}"
                    task.failure = failure
                    self._control.refresh_summary_status(task)
                    return _AdvanceOutcome(
                        await self._fail_and_cancel_descendants(task)
                    )
                attempted.add(step.id)
                if candidate is None:
                    continue
                if state.dispatch_decision is None:
                    raise RuntimeError(
                        f"dispatch {step.id} selected a candidate without a decision"
                    )
                if candidate.is_skill:
                    skill_steps.append(
                        (
                            step,
                            DispatchCoordinator.dispatch_skill_step(step, candidate),
                        )
                    )
                else:
                    assert candidate.subworkflow is not None
                    subworkflow_steps.append(
                        (
                            DispatchCoordinator.dispatch_subworkflow_step(
                                step,
                                candidate,
                            ),
                            candidate.subworkflow,
                        )
                    )
            # 同一波的所有实际 Handler 都先写入一个独立 execution token 与初始
            # lease，再统一持久化。CAS 输者会在此边界失败，因此绝不会调用 Handler。
            contexts: list[SkillExecutionContext] = []
            leases: list[ExecutionLease] = []
            for state_step, invoked_step in skill_steps:
                state = task.steps[state_step.id]
                self._control.cancel_step_interactions(
                    task, state, reason="step started a new skill attempt"
                )
                claim_at = utc_now()
                idempotency_key = workflow_step_idempotency_key(
                    task_id=task.id,
                    step_id=state_step.id,
                    iteration_number=self._step_iteration_number(state),
                )
                if (
                    state.idempotency_key is not None
                    and state.idempotency_key != idempotency_key
                ):
                    raise WorkflowStateError(
                        f"step {state_step.id} has an invalid persisted idempotency key"
                    )
                state.status = StepStatus.RUNNING
                state.attempts += 1
                # 新尝试开始时清除该步骤上一次未提交成功的局部失败投影。终态 FAILED
                # 任务不会走到这里，因此不会抹掉已经持久化并向上传播的根因。
                state.failure = None
                state.execution_id = str(uuid4())
                state.idempotency_key = idempotency_key
                state.attempt_started_at = claim_at
                state.started_at = state.started_at or claim_at
                state.last_heartbeat_at = claim_at
                state.lease_expires_at = claim_at + timedelta(
                    seconds=self._execution_policy.lease_seconds
                )
                state.updated_at = claim_at
                attempted.add(state_step.id)
                leases.append(
                    ExecutionLease(
                        step_id=state_step.id,
                        execution_id=state.execution_id,
                    )
                )

            for (state_step, invoked_step), lease in zip(
                skill_steps, leases, strict=True
            ):
                state = task.steps[state_step.id]
                skill_definition = agent.skill_definition(
                    invoked_step.skill or "",
                    invoked_step.skill_version,
                )
                producer_task = self._producer_task_snapshot(task, state_step)
                contexts.append(
                    SkillExecutionContext(
                        # Handler 能读取完整 task 快照，因此这里与显式
                        # iteration_feedback 使用同一策略。Node 关闭反馈投影时，辅助方法
                        # 只从这份深拷贝删除局部评价文字，不改持久化 task。
                        task=producer_task,
                        memory_context=(
                            memory_context.model_copy(deep=True)
                            if memory_context is not None
                            else None
                        ),
                        step=invoked_step,
                        input_data=deepcopy(producer_task.input_data),
                        dependency_outputs=self._control.dependency_outputs(
                            task, state_step
                        ),
                        # 每层 ConvergencePolicy 只控制自己产生的反馈。局部 Node 关闭时
                        # 仍允许回退到外层已经获准写入 WORKFLOW_RUN 的 workflow_feedback；
                        # Input 回答后继续当前 iteration，仍采用同一投影结果。
                        iteration_feedback=self._producer_iteration_feedback(
                            task,
                            state_step,
                        ),
                        iteration_number=self._step_iteration_number(state),
                        execution_id=lease.execution_id,
                        idempotency_key=task.steps[state_step.id].idempotency_key or "",
                        effect_ledger=SkillEffectLedger(
                            self._effect_ledger,
                            owner_id=owner_id,
                            task_id=task.id,
                            step_id=state_step.id,
                            iteration_number=self._step_iteration_number(state),
                            execution_id=lease.execution_id,
                            side_effect=skill_definition.side_effect,
                        ),
                    )
                )

            children: list[TaskInstance] = []
            active_subworkflow_step: WorkflowStep | None = None
            try:
                for step, call in subworkflow_steps:
                    active_subworkflow_step = step
                    state = task.steps[step.id]
                    target = call.target
                    child_definition = self._definitions.get(
                        target.workflow_namespace,
                        target.task_name,
                        target.definition_version,
                    )
                    task, decision = await self._prepare_subworkflow_handoff(
                        task,
                        step=step,
                        call=call,
                        child_definition=child_definition,
                        agent=agent,
                        memory_context=memory_context,
                    )
                    state = task.steps[step.id]
                    attempted.add(step.id)
                    if decision.action is not StepAgentAction.EXECUTE:
                        self._control.cancel_step_interactions(
                            task,
                            state,
                            reason="subworkflow handoff requested additional input",
                        )
                        state.status = StepStatus.WAITING_INPUT
                        state.attempts += 1
                        state.input_requests = decision.input_requests
                        state.confirmation_request = None
                        state.error = None
                        state.updated_at = utc_now()
                        self._control.replace_step_interactions(task, step.id)
                        continue
                    # 子任务由编排器根据父任务冻结的定义与步骤引用构造，并在后续
                    # attach_children 中与父步骤 WAITING_CHILD 状态同一事务提交。传入的
                    # input_data 是 Mapper 或 Agent 按 child Schema 形成的显式 handoff，
                    # 不复制父任务的 Agent history、Tool scope 或完整 input_data。
                    child = self._tree.new_child_task(
                        task,
                        step,
                        subworkflow=target,
                        input_data=decision.child_input,
                        parent_iteration=(
                            state.loop.current_iteration
                            if state.loop is not None
                            else None
                        ),
                    )
                    self._control.cancel_step_interactions(
                        task, state, reason="step started a child workflow"
                    )
                    state.status = StepStatus.WAITING_CHILD
                    state.attempts += 1
                    state.started_at = state.started_at or utc_now()
                    state.updated_at = utc_now()
                    state.child_task_id = child.id
                    state.child_task_status = child.status
                    state.input_requests = ()
                    state.confirmation_request = None
                    state.error = None
                    state.failure = None
                    if state.loop is not None:
                        self._current_iteration_record(
                            state.loop
                        ).child_task_id = child.id
                    children.append(child)
            except Exception as exc:
                if active_subworkflow_step is not None:
                    failed_state = task.steps[active_subworkflow_step.id]
                    try:
                        task = await self._account_failed_producer_usage(
                            task,
                            step=active_subworkflow_step,
                            state=failed_state,
                            error=exc,
                            source=(
                                "failed subworkflow handoff for step "
                                f"{active_subworkflow_step.id}"
                            ),
                        )
                    except Exception as usage_error:
                        exc = WorkflowStateError(
                            f"{type(exc).__name__}: {exc}; usage accounting: "
                            f"{type(usage_error).__name__}: {usage_error}"
                        )
                # Mapper/模型错误、child Schema 拒绝或深度保护都属于本节点的受控执行
                # 失败；不会从 Mapper 回退到 LLM，也不启动同波尚未调用的 Skill，避免在
                # 已知无法完成的父任务下继续产生无必要的外部副作用。
                for step, _call in subworkflow_steps:
                    state = task.steps[step.id]
                    if state.child_task_id is None:
                        failure = _log_step_failure(
                            task=task,
                            step=step,
                            stage="subworkflow_creation",
                            error=exc,
                            execution_id=state.execution_id,
                        )
                        self._control.cancel_step_interactions(
                            task, state, reason="subworkflow creation failed"
                        )
                        state.status = StepStatus.FAILED
                        state.error = str(exc)
                        state.failure = failure
                        self._mark_node_producer_failed(
                            task,
                            step_id=step.id,
                            error=state.error,
                        )
                        state.updated_at = utc_now()
                        if task.failure is None:
                            task.failure = failure
                task.error = str(exc)
                self._control.refresh_summary_status(task)
                return _AdvanceOutcome(await self._fail_and_cancel_descendants(task))

            if children:
                # 一次原子提交同时让父步骤进入 WAITING_CHILD 并创建所有同波子
                # 任务；不会留下孤儿或悬挂的 child ID。
                self._control.refresh_summary_status(task)
                task.updated_at = utc_now()
                task, stored_children = await self._repository.attach_children(
                    task,
                    expected_revision=task.revision,
                    children=tuple(children),
                )
                created_child_ids.extend(child.id for child in stored_children)
            elif skill_steps:
                # 没有子任务时沿用普通 Skill 的“先持久化 RUNNING，再调用”语义。
                task = await self._save(task)

            if not skill_steps:
                continue

            task, results, lease_lost = await self._execute_skill_wave(
                task,
                owner_id=owner_id,
                agent=agent,
                contexts=contexts,
                leases=tuple(leases),
            )
            if lease_lost:
                # 不写入 Handler 的结果：可能已被 cancel、过期回收或其它 worker 的
                # 围栏更新取代。当前调用只交还权威快照，下一次 advance 会在必要时
                # 以过期语义将遗留 RUNNING 收敛为 FAILED。
                await self._mark_execution_effects_unknown(
                    task,
                    owner_id=owner_id,
                    leases=tuple(leases),
                    reason="execution lease was lost before handler result commit",
                )
                current = await self._repository.get(
                    task.id,
                    owner_id=owner_id,
                    task_domain=task.task_domain,
                )
                return _AdvanceOutcome(
                    current or task,
                    tuple(created_child_ids),
                )
            for (step, invoked_step), context, result in zip(
                skill_steps,
                contexts,
                results,
                strict=True,
            ):
                state = task.steps[step.id]
                # `_clear_execution_lease()` 会按安全约束清除持久化 token；日志必须先冻结
                # 本轮 ID，才能把 Handler/协议失败与启动、心跳和 effect ledger 对齐。
                execution_id = state.execution_id
                state.updated_at = utc_now()
                self._clear_execution_lease(state)
                if isinstance(result, BaseException):
                    failure_error = result
                    try:
                        task = await self._account_failed_producer_usage(
                            task,
                            step=step,
                            state=state,
                            error=failure_error,
                            source=f"failed producer for step {step.id}",
                        )
                    except Exception as usage_error:
                        failure_error = WorkflowStateError(
                            f"{type(result).__name__}: {result}; usage accounting: "
                            f"{type(usage_error).__name__}: {usage_error}"
                        )
                    await self._mark_execution_effects_unknown(
                        task,
                        owner_id=owner_id,
                        leases=(
                            ExecutionLease(
                                step_id=step.id,
                                execution_id=execution_id or "",
                            ),
                        ),
                        reason=(f"{type(failure_error).__name__}: {failure_error}"),
                    )
                    failure = _log_step_failure(
                        task=task,
                        step=invoked_step,
                        state_step_id=step.id,
                        stage="skill_execution",
                        error=failure_error,
                        execution_id=execution_id,
                        handler_context=context,
                    )
                    self._control.cancel_step_interactions(
                        task, state, reason="skill execution failed"
                    )
                    state.status = StepStatus.FAILED
                    state.error = f"{type(failure_error).__name__}: {failure_error}"
                    state.failure = failure
                    self._mark_node_producer_failed(
                        task,
                        step_id=step.id,
                        error=state.error,
                    )
                    task.error = f"step {step.id} failed: {failure_error}"
                    task.failure = failure
                    continue
                # `WorkflowStepExecution` 是可替换执行器与 Engine 之间的提交协议。
                # Engine 必须根据版本化 `agent_mode` 独立复核形状：LLM 节点必须有
                # `StepAgentDecision`，直接节点则不得伪造决定或消息。若仅相信默认
                # `AgentStepExecutor`，远程 Worker 或自定义执行器就可能污染审计记录。
                try:
                    if invoked_step.agent_mode is StepAgentMode.REQUIRED:
                        if result.decision is None:
                            raise WorkflowAgentProtocolError(
                                f"LLM workflow step {invoked_step.id!r} returned "
                                "no agent decision"
                            )
                        agent.validate_execution_decision(
                            step=invoked_step,
                            decision=result.decision,
                        )
                    elif invoked_step.agent_mode is StepAgentMode.DISABLED:
                        if result.decision is not None or result.messages:
                            raise ValueError(
                                f"direct workflow step {invoked_step.id!r} must not "
                                "contain an agent decision or agent messages"
                            )
                    else:
                        raise ValueError(
                            f"unsupported workflow step agent mode: "
                            f"{invoked_step.agent_mode!r}"
                        )
                    execution_usage = self._workflow_step_usage(result)
                    managed_model_call = (
                        invoked_step.agent_mode is StepAgentMode.REQUIRED
                        or self._usage_declares_model_call(result.result.usage)
                    )
                    # 执行器已经返回一份形状合法的结果，模型/Handler 调用也已经真实
                    # 发生。先把消息和已知用量写入当前快照，再检查预算报告完整性；即使
                    # reported 标记缺失导致下面失败，审计与局部 Loop 也不能把消耗抹掉。
                    state.agent_decision = result.decision
                    task.agent_messages = (*task.agent_messages, *result.messages)
                    state.usage = self._add_usage(state.usage, execution_usage)
                    if state.loop is not None:
                        record = self._current_iteration_record(state.loop)
                        record.usage = self._add_usage(
                            record.usage,
                            execution_usage,
                        )
                        state.loop.usage = self._add_usage(
                            state.loop.usage,
                            execution_usage,
                        )
                    task = await self._account_producer_usage(
                        task,
                        step=step,
                        usage=execution_usage,
                        source=f"producer for step {step.id}",
                        managed_model_call=managed_model_call,
                    )
                except Exception as exc:
                    failure = _log_step_failure(
                        task=task,
                        step=invoked_step,
                        state_step_id=step.id,
                        stage="execution_contract",
                        error=exc,
                        execution_id=execution_id,
                        handler_context=context,
                    )
                    self._control.cancel_step_interactions(
                        task,
                        state,
                        reason="workflow step execution contract was rejected",
                    )
                    state.status = StepStatus.FAILED
                    state.error = f"{type(exc).__name__}: {exc}"
                    state.failure = failure
                    self._mark_node_producer_failed(
                        task,
                        step_id=step.id,
                        error=state.error,
                    )
                    task.error = (
                        f"step {step.id} execution contract was rejected: {exc}"
                    )
                    task.failure = failure
                    continue
                # 只追加该 TaskInstance 自己的 Agent 消息。child 任务的消息会保存在
                # child.agent_messages，父步骤只在完成时接收 child 的结构化 output。
                # 直接节点的 messages 已被上面的契约检查限制为空，因此不会制造一条
                # 看似经过 LLM 的虚假审计历史。
                # StepExecution.usage 是 Workflow Run 完成后确定性汇总 Producer 用量的
                # 来源，也记录 Input continuation 之前已经发生的模型调用。该字段由核心
                # Model 与本 Engine 同一断代契约提供，不读取旧快照。
                if (
                    result.decision is not None
                    and result.decision.action is StepAgentAction.SKIP
                ):
                    # `WorkflowAgent` 只有在 `invoked_step.allow_skip=True` 且模型通过
                    # 唯一 Tool 显式返回 SKIP 时才会生成该决定。此处仍以 Engine 持有的
                    # 版本化 DAG
                    # 作为最终授权边界：若替换执行器伪造 `SKIP`，上面的
                    # `validate_execution_decision()` 虽能校验 Tool scope，却不能替代
                    # 步骤可跳过策略，所以提交前必须再次检查定义。
                    if not invoked_step.allow_skip:
                        failure = _log_step_failure(
                            task=task,
                            step=invoked_step,
                            state_step_id=step.id,
                            stage="skip_authorization",
                            error=WorkflowAgentProtocolError(
                                f"required workflow step {step.id!r} cannot be skipped"
                            ),
                            execution_id=execution_id,
                            handler_context=context,
                        )
                        self._control.cancel_step_interactions(
                            task,
                            state,
                            reason="required workflow step cannot be skipped",
                        )
                        state.status = StepStatus.FAILED
                        state.error = (
                            f"required workflow step {step.id!r} cannot be skipped"
                        )
                        state.failure = failure
                        self._mark_node_producer_failed(
                            task,
                            step_id=step.id,
                            error=state.error,
                        )
                        task.error = f"step {step.id} failed: {state.error}"
                        task.failure = failure
                        continue
                    self._control.cancel_step_interactions(
                        task,
                        state,
                        reason="optional workflow step was skipped",
                    )
                    state.status = StepStatus.SKIPPED
                    state.output = {}
                    state.error = None
                    state.input_requests = ()
                    state.confirmation_request = None
                    if state.loop is not None:
                        record = self._current_iteration_record(state.loop)
                        self._finish_iteration(
                            record,
                            status=IterationStatus.CANCELLED,
                        )
                        state.loop.status = LoopStatus.CANCELLED
                        state.loop.completed_at = utc_now()
                        state.loop.updated_at = utc_now()
                    # SKIPPED 表示 Handler 从未运行，不得在任务级输出中留下一个看似
                    # 成功的空对象。下游通过 dependency_statuses 和 StepExecution.status
                    # 明确区分“已执行但输出为空”与“未执行”。
                    task.output_data.pop(step.id, None)
                    continue
                state.error = None
                if isinstance(result.result, SkillNeedsInput):
                    # Input 只暂停当前 iteration，不会增加 current_iteration，也不清除
                    # DispatchDecision/IterationFeedback。continuation_state 保存 Handler 已经
                    # 完成的局部工作，下一次只需补充缺失信息。
                    state.status = StepStatus.WAITING_INPUT
                    state.input_requests = result.result.requests
                    state.confirmation_request = None
                    state.output = deepcopy(result.result.continuation_state)
                    task.output_data.pop(step.id, None)
                    self._control.replace_step_interactions(task, step.id)
                    continue
                if not isinstance(result.result, SkillCandidate):
                    raise WorkflowStateError(
                        f"step {step.id} returned an unsupported skill result"
                    )
                candidate = result.result
                if step.convergence is not None:
                    self._promote_node_candidate(
                        task,
                        step=step,
                        candidate=candidate.output,
                        confirmation_request=(
                            candidate.post_accept_confirmation_request
                        ),
                        # Producer 用量已经在执行契约通过后写入当前 iteration；Candidate
                        # 提升这里只改变状态和结果身份，不能再加一次。
                        usage=ExecutionUsage(),
                        body_execution_id=execution_id,
                    )
                    continue
                state.output = deepcopy(candidate.output)
                state.input_requests = ()
                confirmation = candidate.post_accept_confirmation_request
                defer_workflow_confirmation = (
                    confirmation is not None
                    and task.execution_kind is TaskExecutionKind.WORKFLOW_RUN
                    and definition.result_step_id == step.id
                )
                if defer_workflow_confirmation:
                    # Workflow Convergence 固定“先 Workflow Evaluator、接受后再确认”。Run
                    # 必须先完成并把屏障交给 Supervisor，不能在 result_step_id 上提前
                    # 创建 Node Confirmation。
                    task.result_confirmation_request = confirmation
                    confirmation = None
                if confirmation is not None:
                    state.status = StepStatus.WAITING_CONFIRMATION
                    state.confirmation_request = confirmation
                    self._control.replace_step_interactions(task, step.id)
                    continue
                self._control.cancel_step_interactions(
                    task, state, reason="skill completed"
                )
                state.status = StepStatus.COMPLETED
                state.confirmation_request = None
                task.output_data[step.id] = deepcopy(candidate.output)

            self._control.refresh_summary_status(task)
            task.updated_at = utc_now()
            committed = await self._repository.commit_execution_outcome(
                task,
                leases=tuple(leases),
            )
            if committed is None:
                # 最后一次心跳之后到提交前仍可能刚好失租。条件提交未命中时不得用
                # 普通 save 重试，否则晚到的线程可覆盖超时/取消后的状态。
                current = await self._repository.get(
                    task.id,
                    owner_id=owner_id,
                    task_domain=task.task_domain,
                )
                return _AdvanceOutcome(
                    current or task,
                    tuple(created_child_ids),
                )
            task = committed
            task = await self._advance_node_evaluations(
                task,
                owner_id=owner_id,
                definition=definition,
            )
            # Evaluator 返回 ITERATE 后，当前 Node 已回到 PENDING。技术 attempted 只用于
            # 防止同一轮波次重复认领，不应阻止新的质量 iteration，因此允许下一波在
            # max_waves 范围内继续。DispatchDecision 仍保存在状态中，不会重新选分支。
            for step in definition.steps:
                state = task.steps[step.id]
                if (
                    state.status is StepStatus.PENDING
                    and state.loop is not None
                    and state.loop.status is LoopStatus.ITERATING
                ):
                    attempted.discard(step.id)
            if task.status is TaskStatus.FAILED:
                return _AdvanceOutcome(
                    await self._fail_and_cancel_descendants(task),
                    tuple(created_child_ids),
                )
            if task.status in {
                TaskStatus.WAITING_CONFIRMATION,
                TaskStatus.WAITING_REVIEW,
                TaskStatus.WAITING_EXTERNAL_EVALUATION,
                TaskStatus.EVALUATING,
                TaskStatus.WAITING_SELECTION,
                TaskStatus.COMPLETED,
            }:
                return _AdvanceOutcome(task, tuple(created_child_ids))

        self._control.refresh_summary_status(task)
        if wave_budget_exhausted and task.status is TaskStatus.BLOCKED:
            # 波次预算只是一次调用的工作量上限；仍有可调度 PENDING 步骤时，任务
            # 应明确表示“下一次 advance 可以继续”，而不是诊断性的 BLOCKED。
            task.status = TaskStatus.READY
        if task.status is TaskStatus.FAILED:
            return _AdvanceOutcome(
                await self._fail_and_cancel_descendants(task),
                tuple(created_child_ids),
            )
        return _AdvanceOutcome(await self._save(task), tuple(created_child_ids))

    async def advance(
        self,
        task_id: str,
        *,
        owner_id: str,
        task_domain: str,
        interaction_responses: dict[str, WorkflowInteractionResponse] | None = None,
        max_waves: int = 32,
        max_task_transitions: int | None = None,
    ) -> TaskInstance:
        """将任务推进到下一个可持久化的稳定状态，并传播受管父子任务结果。

        使用时机：根任务创建后、用户回答一项 ``WorkflowInteraction`` 后、收到可用
        的 Dispatch 选择后，或需要观察子任务完成结果时调用。目标任务若处于
        ``SUSPENDED``，必须先调用 ``resume``；若已经是终态，本方法只返回当前快照。
        用户答案只能通过
        ``interaction_responses={interaction_id: WorkflowInteractionResponse(...)}``
        提交。每项答复绑定一个持久化 ``interaction_id``，因此同一任务中的输入、
        确认和路由选择不会互相误消费；子任务答案必须使用子任务自身的 ID 提交。

        执行内容：引擎先在 ``owner_id`` 与 ``task_domain`` 的交集范围内读取目标快照，
        回收已经失联或超时的运行中步骤，精确消费本次交互答复，并同步直属子任务的
        状态。随后它以 CAS 和执行 lease 为边界按波次认领所有就绪步骤：同波 Skill
        并行执行，``SUBWORKFLOW`` 步骤与其子任务在同一原子提交中附着。外层使用
        持久化任务 ID 队列继续推进新建子任务，并在子任务状态改变后回写相应父步骤；
        单次传播量受 ``max_waves`` 和 ``max_task_transitions`` 限制。

        结果与后续：返回目标任务的最新权威快照。它可能已经 ``COMPLETED``、
        ``FAILED`` 或 ``CANCELLED``，也可能稳定在 ``WAITING_INPUT``、
        ``WAITING_CONFIRMATION``、``WAITING_SELECTION``、``WAITING_CHILD`` 或
        ``READY``。对于等待交互的结果，调用方应先读取
        ``get_pending_interactions``，再以返回的交互 ID 调用本方法或
        ``respond_to_interaction``；``READY`` 表示可在之后再次调用本方法继续推进。
        """

        if max_waves < 1:
            raise ValueError("max_waves must be at least 1")
        limit = (
            self._max_task_transitions
            if max_task_transitions is None
            else max_task_transitions
        )
        if limit < 1:
            raise ValueError("max_task_transitions must be at least 1")

        pending = deque([task_id])
        queued = {task_id}
        transitions = 0
        target_result: TaskInstance | None = None
        target_action_delivered = False
        while pending:
            if transitions >= limit:
                raise WorkflowStateError(
                    f"maximum task transitions reached ({limit}); continue the task in a later advance call"
                )
            current_id = pending.popleft()
            queued.remove(current_id)
            is_target = current_id == task_id
            # 同一根任务会在子任务创建或结束后再次入队。交互答复只能在首次处理
            # 目标任务时消费一次；父步骤回写时重复消费会破坏交互审计和幂等语义。
            deliver_target_action = is_target and not target_action_delivered
            outcome = await self._advance_one(
                current_id,
                owner_id=owner_id,
                task_domain=task_domain,
                interaction_responses=interaction_responses
                if deliver_target_action
                else None,
                max_waves=max_waves,
                require_active=deliver_target_action,
            )
            transitions += 1
            if is_target:
                target_result = outcome.task
                target_action_delivered = True

            for child_id in outcome.created_child_ids:
                if child_id not in queued:
                    pending.append(child_id)
                    queued.add(child_id)
            # WORKFLOW_RUN 不使用业务 parent_task_id/parent_step_id；它结束后必须沿独立
            # supervisor_task_id 回写 Candidate。漏掉这条队列边会让 Supervisor 永久停在
            # RUNNING_BODY，即使 Run 已经完成也只能等下一次外部 advance 才发现。
            if outcome.task.supervisor_task_id is not None:
                supervisor_id = outcome.task.supervisor_task_id
                if supervisor_id not in queued:
                    pending.append(supervisor_id)
                    queued.add(supervisor_id)
            # 仅当父任务和父步骤都存在时才沿受管调用边回写。父步骤是区分任务树
            # 与一般任务关联的必要条件，也使子任务结果能精确投影回对应步骤。
            if (
                outcome.task.parent_task_id is not None
                and outcome.task.parent_step_id is not None
            ):
                parent_id = outcome.task.parent_task_id
                if parent_id not in queued:
                    pending.append(parent_id)
                    queued.add(parent_id)

        if target_result is None:
            # 队列至少含初始 task_id；此处仅作为静态分析与异常防御。
            raise RuntimeError("advance finished without processing the target task")
        return target_result

    async def respond_to_interaction(
        self,
        task_id: str,
        *,
        owner_id: str,
        task_domain: str,
        interaction_id: str,
        response: WorkflowInteractionResponse,
        max_waves: int = 32,
        max_task_transitions: int | None = None,
    ) -> TaskInstance:
        """以稳定交互 ID 回答一项跨轮请求，并继续推进该任务。

        使用时机：UI、Agent 或领域服务通过 ``get_pending_interactions`` 获得一项
        ``WorkflowInteraction`` 后调用。它适用于填写输入、批准/拒绝确认和选择
        Dispatch 候选，不适用于直接修改任务快照或替代 ``suspend``、``resume``、
        ``cancel`` 等生命周期操作。

        执行内容：本方法将单个 ``interaction_id`` 和 ``response`` 封装为
        ``advance(interaction_responses=...)`` 的一次精确投递，由 ``advance`` 校验
        任务所有者、交互类别、待答状态和步骤前置条件，然后执行正常的波次调度。首次
        成功回答会保存规范化指纹；完全相同的顺序重放直接返回当前快照，并发重放若在
        CAS 边界冲突则重读一次权威快照再比较指纹。相同 ID 的不同回答仍明确失败。

        结果与后续：返回答复被消费后的目标任务快照。若同一步骤仍有其他待答交互，
        任务会继续等待；若所有前置条件均满足，则 Handler 或后续 DAG 步骤会在本次
        推进中继续执行。调用方应根据返回状态再次展示交互、继续 ``advance``，或
        结束本轮任务处理。幂等重放不会重复执行 Handler、Dispatch 或下游步骤。
        """

        # 在进入完整 DAG 推进前先读取一次权威记录，可以让顺序到达的重复 Tool Call
        # 直接返回，而不必经历 RUNNING/CAS 边界。该预检查不是授权捷径：
        # `_load_required()` 仍同时校验 owner_id 与 task_domain，只有已保存指纹完全相同
        # 才视为成功；不同回答仍交给状态机返回冲突。
        current = await self._load_required(task_id, owner_id, task_domain)
        interaction = current.interactions.get(interaction_id)
        if interaction is None or interaction.task_id != current.id:
            raise WorkflowStateError(
                f"interaction is unavailable for task {current.id}: {interaction_id}"
            )
        if interaction.status is InteractionStatus.RESOLVED:
            if self._control.is_exact_resolved_replay(interaction, response):
                self._control.refresh_summary_status(current)
                return current
            if interaction.resolved_response_fingerprint is None:
                raise WorkflowStateError(
                    "resolved interaction has no response fingerprint and cannot "
                    f"be replayed: {interaction_id}"
                )
            raise WorkflowStateError(
                f"interaction response conflicts with resolved response: {interaction_id}"
            )
        if interaction.status is not InteractionStatus.PENDING:
            raise WorkflowStateError(f"interaction is not pending: {interaction_id}")

        try:
            return await self.advance(
                task_id,
                owner_id=owner_id,
                task_domain=task_domain,
                interaction_responses={interaction_id: response},
                max_waves=max_waves,
                max_task_transitions=max_task_transitions,
            )
        except TaskConflictError:
            # 同一 AIMessage 中的两个 Tool Call 可能都在预检查时看到 PENDING。第一个
            # 调用通过 CAS 保存回答后，第二个调用会在保存边界收到 TaskConflictError。
            # 此时只重读一次最新快照并比较持久化指纹：若第一个调用提交的是完全相同
            # 回答，第二个调用获得幂等成功；若是其它并发变更或不同回答，保留原冲突。
            latest = await self._load_required(task_id, owner_id, task_domain)
            latest_interaction = latest.interactions.get(interaction_id)
            if (
                latest_interaction is not None
                and self._control.is_exact_resolved_replay(latest_interaction, response)
            ):
                self._control.refresh_summary_status(latest)
                return latest
            raise

    async def suspend(
        self,
        task_id: str,
        *,
        owner_id: str,
        task_domain: str,
        reason: str = "",
    ) -> TaskInstance:
        """原子暂停一个任务及其所有未终态的受管子任务。

        使用时机：用户希望暂时离开当前任务、等待外部条件或切换处理优先级，但
        仍计划稍后继续时调用。它不能用于终态任务；如果任务不再需要，应调用
        ``cancel``，而不是暂停后遗忘。

        执行内容：引擎读取目标所在的受管任务树，将其中每个未终态快照统一标为
        ``SUSPENDED``，清空任务级待展示交互投影，并记录目标提供的暂停原因以及
        子任务由哪个祖先触发暂停。该操作不启动任何新的 Skill，不删除步骤、输入
        或持久化交互审计记录，也不自动补偿已经发生的外部副作用。

        结果与后续：返回目标任务已保存的 ``SUSPENDED`` 快照。之后对该目标直接
        调用 ``advance`` 会被拒绝；需要先调用 ``resume``。``resume`` 只恢复指定
        任务，因此若整棵树都要继续，调用方必须按业务需要显式恢复相应的子任务，
        再调用 ``advance`` 重建等待投影或继续执行。
        """

        task = await self._load_required(task_id, owner_id, task_domain)
        if task.status.terminal:
            raise WorkflowStateError("terminal task cannot be suspended")
        subtree = await self._tree.managed_subtree(task)
        to_save: list[TaskInstance] = []
        for item in subtree:
            if item.status.terminal:
                continue
            item.status = TaskStatus.SUSPENDED
            item.pending_inputs = ()
            item.pending_selections = ()
            item.pending_interactions = ()
            item.suspension_reason = (
                reason
                if item.id == task.id
                else f"suspended by ancestor task {task.id}"
            )
            to_save.append(item)
        stored = await self._save_many(to_save)
        return next(item for item in stored if item.id == task.id)

    async def resume(
        self, task_id: str, *, owner_id: str, task_domain: str
    ) -> TaskInstance:
        """解除一个指定任务的暂停，使其重新具备被推进的资格。

        使用时机：仅当任务当前为 ``SUSPENDED``，且调用方确认可以继续处理时调用。
        暂停传播到子任务后，本方法不会自动恢复它们；这样可以让业务层先恢复父任务
        查看状态，再决定哪些子任务仍应继续。

        执行内容：引擎在所有者范围内读取任务，校验其确为 ``SUSPENDED``，将该任务
        的汇总状态改为 ``READY``，清除暂停原因，并通过 CAS 保存。它不会执行 Skill、
        消费交互答复或重试任何步骤。

        结果与后续：返回已保存的 ``READY`` 快照。调用方随后应调用 ``advance``：
        引擎会重新汇总步骤状态，恢复为需要的等待状态、同步已完成子任务，或继续
        调度就绪步骤。若有子任务仍暂停，须对其分别调用本方法后才能继续执行。
        """

        task = await self._load_required(task_id, owner_id, task_domain)
        if task.status is not TaskStatus.SUSPENDED:
            raise WorkflowStateError("only a suspended task can be resumed")
        task.status = TaskStatus.READY
        task.suspension_reason = None
        return await self._save(task)

    async def cancel(
        self,
        task_id: str,
        *,
        owner_id: str,
        task_domain: str,
        reason: str = "",
    ) -> TaskInstance:
        """永久取消一个任务及其全部未终态的受管子任务。

        使用时机：用户明确放弃任务、业务前置条件不再成立，或需要终止整棵任务树
        时调用。对已经处于终态的任务调用是幂等的，会直接返回现有快照；如果只是
        暂时停止处理，应使用 ``suspend``，以便之后还能恢复。

        执行内容：引擎遍历目标所在的受管任务树，取消每个未终态步骤仍待答的交互，
        将任务写为 ``CANCELLED`` 并保存取消原因，然后把已成功且声明补偿方案的
        外部 effect 标记为需要人工处理。它不会替调用方撤销已经发送给外部提供方的
        请求，也不会自动执行补偿。当直接取消一个子任务时，引擎还会沿父任务队列
        回写，使依赖该子任务的父步骤和必要祖先按失败语义收敛。

        结果与后续：返回目标任务的 ``CANCELLED`` 快照；受管后代也不再可推进，待答
        交互会显示为已取消。调用方应根据 effect 账本安排人工或领域层补偿，并停止
        对该任务调用 ``advance``、``resume`` 或提交新的交互答复；若需要重新办理，
        应调用 ``start`` 创建一个全新的根任务。
        """

        task = await self._load_required(task_id, owner_id, task_domain)
        if task.status.terminal:
            return task
        subtree = await self._tree.managed_subtree(task)
        to_save: list[TaskInstance] = []
        for item in subtree:
            if item.status.terminal:
                continue
            now = utc_now()
            for state in item.steps.values():
                self._control.cancel_step_interactions(
                    item,
                    state,
                    reason=reason or f"cancelled by ancestor task {task.id}",
                )
                if state.loop is not None:
                    self._cancel_loop(
                        item,
                        state.loop,
                        reason=reason or f"cancelled by ancestor task {task.id}",
                        now=now,
                    )
            if item.workflow_loop is not None:
                self._cancel_loop(
                    item,
                    item.workflow_loop,
                    reason=reason or f"cancelled by ancestor task {task.id}",
                    now=now,
                )
            item.status = TaskStatus.CANCELLED
            item.pending_inputs = ()
            item.pending_selections = ()
            item.pending_interactions = ()
            item.error = reason or f"cancelled by ancestor task {task.id}"
            to_save.append(item)
        stored = await self._save_many(to_save)
        cancelled = next(item for item in stored if item.id == task.id)
        await self._require_compensation_for_tasks(
            stored,
            reason=reason or f"cancelled by ancestor task {task.id}",
        )

        # 直接取消子任务时，其父步骤必须转为失败，并取消该父任务的其余子分支。
        # 使用同一无递归队列的推进路径完成这项投影；目标已终态，因此不会运行
        # 任何新的 Skill。
        if (
            cancelled.parent_task_id is not None
            and cancelled.parent_step_id is not None
        ):
            pending = deque([cancelled.parent_task_id])
            seen: set[str] = set()
            transitions = 0
            while pending:
                if transitions >= self._max_task_transitions:
                    raise WorkflowStateError(
                        "maximum task transitions reached while propagating cancellation"
                    )
                parent_id = pending.popleft()
                if parent_id in seen:
                    continue
                seen.add(parent_id)
                outcome = await self._advance_one(
                    parent_id,
                    owner_id=owner_id,
                    task_domain=task_domain,
                    interaction_responses=None,
                    max_waves=1,
                    require_active=False,
                )
                transitions += 1
                if (
                    outcome.task.parent_task_id is not None
                    and outcome.task.parent_step_id is not None
                ):
                    pending.append(outcome.task.parent_task_id)
        return cancelled

    def _cancel_loop(
        self,
        task: TaskInstance,
        loop: LoopExecution,
        *,
        reason: str,
        now: datetime,
    ) -> None:
        """取消一个尚未终结的 Loop，并让所有迟到评价失去写回资格。"""

        if loop.status in {
            LoopStatus.ACCEPTED,
            LoopStatus.FAILED,
            LoopStatus.EXHAUSTED,
            LoopStatus.CANCELLED,
        }:
            return
        loop.status = LoopStatus.CANCELLED
        loop.evaluation_id = None
        loop.evaluation_lease_expires_at = None
        loop.evaluation_last_heartbeat_at = None
        loop.pending_external_request = None
        loop.completed_at = now
        loop.updated_at = now
        if loop.iterations:
            record = loop.iterations[-1]
            if record.status not in {
                IterationStatus.ACCEPTED,
                IterationStatus.REJECTED,
                IterationStatus.FAILED,
                IterationStatus.CANCELLED,
            }:
                self._finish_iteration(
                    record,
                    status=IterationStatus.CANCELLED,
                    now=now,
                )
        self._control.cancel_loop_interactions(task, loop.loop_id, reason=reason)
