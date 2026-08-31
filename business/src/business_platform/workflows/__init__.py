"""领域无关持久化工作流运行时的公开 API 与源码导航。

应用层应优先从本模块导入定义、引擎、注册表与 Repository，而不要依赖内部文件的
布局。``__all__`` 明确列出这一稳定入口：它既便于 IDE 发现可用能力，也让
``from business_platform.workflows import *`` 只暴露工作流契约而非实现细节。下面的
文件地图描述的是当前内部实现分工，不表示所有内部类和函数都是稳定公共 API。

模块职责地图
============

``models.py``
    定义整个运行时共享的不可变数据契约和状态枚举，包括 ``TaskDefinition``、
    ``WorkflowStep``、``TaskInstance``、步骤执行状态、LLM Agent 决策、Dispatch 决策、
    Convergence/Evaluator/Loop、根预算、人机交互、Skill 输入输出上下文以及父子工作流
    引用。这个模块描述“数据长什么样”，
    不负责调度、执行 Handler 或访问数据库；其它模块应尽量围绕这些显式模型协作，
    避免以松散字典传递关键状态。

``pipeline.py``
    提供声明式 Pipeline DSL。开发者使用 ``workflow().step()``、``parallel()``、
    ``serial()``、``fan_out()``、``dispatch()`` 和 ``subworkflow()`` 描述构建期拓扑，
    最后由 ``build()`` 编译为 ``models.py`` 中既有的 ``TaskDefinition`` /
    ``WorkflowStep``。它只负责静态 DAG 的可读构建、阶段展开和依赖校验，不是新的
    运行时、任务实例或持久化层。

``catalog.py``
    负责应用启动期的静态装配。它把一张 ``TaskDefinition``、该工作流局部可见的
    ``SkillBinding`` / ``DispatchBinding`` / ``SubworkflowInputMapperBinding`` /
    ``EvaluatorBinding`` 以及模型工厂组合成独立 ``WorkflowAgent``、
    ``WorkflowToolScope`` 和最终可复用的 ``WorkflowEngine``。Catalog 同时验证 Skill、
    Dispatch、Mapper、Evaluator、Convergence 正式结果、SideEffect 上限和子工作流引用，
    并在首次创建 Engine 后冻结；
    它不保存运行中的 ``TaskInstance``，也不允许用户或 LLM 动态注册能力。

``agent.py``
    实现每张工作流定义专属的逻辑 LLM Agent 和局部 Tool scope。对于普通 Skill，
    它只向模型绑定当前 DAG 节点唯一允许的 Tool schema；该 Schema 由
    ``SkillDefinition.input_model`` 自动生成。模型准备结构化参数或 ``InputRequest``
    后，可信服务端使用原始 Pydantic Model 执行 Validator，再复核 Tool 名和 Skill
    版本。对于需要 LLM 的 Dispatch 与 Subworkflow handoff，它分别准备受白名单约束的决定
    和受 child ``TaskDefinition.input_model`` 约束的输入。Subworkflow 也可改用工作流局部
    注册的确定性 Mapper，此时完全不调用模型。父子工作流拥有独立 Prompt、消息历史和
    Tool scope，不共享逻辑 Agent；底层模型 provider 连接可以由宿主复用。若只保存生成后
    的 JSON Schema 而不保留 Model，自定义 Validator 和默认值将无法执行。

``execution.py``
    定义单个 Skill step 的可替换执行边界。默认 ``AgentStepExecutor`` 在受控并发槽位
    内完成“LLM 参数准备 → 服务端校验 → Python Handler 调用”，并应用
    ``SkillDefinition.agent_timeout_seconds`` 与
    ``SkillDefinition.handler_timeout_seconds`` 两个独立预算、同步 Handler 线程卸载和
    超时语义。它不决定哪些 DAG 节点已经就绪，也不直接提交任务状态；这些仍由
    ``WorkflowEngine`` 负责。

``evaluation.py``
    定义 Rule、AI、Human、External 和 Composite Evaluator 共用的调用与等待协议，并
    负责从模型响应中归一化可计量用量。Evaluator 只接收只读 ``EvaluationContext``，
    不能自行保存任务、提交 Candidate 或改变 Loop；状态迁移仍由 ``WorkflowEngine``
    完成。若缺少这一窄接口，AI、人工和外部评价会各自发明控制字段，无法共享
    Candidate revision、lease 和恢复语义。

``engine.py``
    是运行时的主要应用服务与公开操作入口，负责 start、advance、交互响应、暂停、
    恢复、取消、任务树查询和焦点操作。它解析冻结定义、寻找就绪节点、认领执行 lease、
    按波次调度 Skill / Dispatch / Subworkflow、推进 Node/Workflow Convergence、创建独立
    ``WORKFLOW_RUN``、持久化 Candidate、执行 External 回调围栏，并在失败或取消时协调
    后代任务。Engine 负责跨模块编排，但把具体状态归约、派发、子任务、Handler 和
    Evaluator 实现分别委托给其它协作者。

``control.py``
    集中实现单个任务内部的确定性状态操作，包括计算直接依赖输出、判断就绪步骤、
    维护 Input/Confirmation/Review/Selection 交互、取消过期交互，以及根据全部步骤状态归约
    ``TaskStatus``。把这些纯状态规则从 Engine 中分离，可避免调度代码直接散落修改
    ``TaskInstance``，也便于不同入口复用一致的状态机语义。

``dispatching.py``
    实现受控 Dispatch 的 Rule 评估、LLM 决定归约和人工选择流程。它按
    ``DispatchSelector`` 决定是否运行启动期注册的 Python Rule、是否调用 LLM；两者都
    使用时，LLM 只能看到 Rule 允许的候选。随后依据 ``DispatchConfirmation`` 自动选择、
    生成 ``WAITING_SELECTION`` 或报告歧义。选中的 Skill 或 Subworkflow 会被投影为本次
    执行使用的固定步骤目标；Dispatch 不能创建定义中未声明的任意目标。

``orchestration.py``
    管理显式父子任务树，包括创建 child ``TaskInstance``、写入谱系和父步骤关联、
    对账 child 终态、把成功输出投影回父步骤，以及传播暂停、取消和失败。子工作流是
    独立、可持久化任务，不是在 Handler 中递归调用 Python 函数；跨边界只传递经
    schema 校验的业务 handoff 和受控谱系元数据。

``registry.py``
    提供进程内的定义、Skill Handler、Dispatch Rule、Subworkflow Input Mapper 和 Workflow
    局部 Evaluator 查找表。``DefinitionRegistry`` 按 workflow_namespace、任务名和精确版本
    恢复静态 DAG，并验证命名空间依赖、跨定义子工作流引用与嵌套环；
    ``SkillRegistry`` 将版本化 ``SkillDefinition`` 绑定到同步或异步 Handler；
    ``DispatchRuleRegistry`` 保存只允许筛选既有候选的规则；
    ``SubworkflowInputMapperRegistry`` 保存只负责组装 child 业务输入的确定性函数；
    ``EvaluatorRegistry`` 绑定 Rule/AI/Human/External/Composite 的版本化实现。Registry 是
    启动期/运行期查找结构，不是任务状态数据库，也不应成为跨 Workflow 的隐式全局 Tool 表。

``repository.py``
    定义任务与任务焦点的存储协议、分页和乐观并发契约，并提供内存实现。Repository
    负责按 owner 与 task_domain 的交集隔离读取、CAS revision 更新、批量任务树提交、
    execution/evaluation lease 续约与 fenced commit、Supervisor/Run 原子附着、创建期
    谱系冻结以及测试/本地运行所需的内存存储；它不解释 DAG、调用 LLM 或决定业务
    状态迁移。

``persistence.py``
    提供 Repository 协议的 SQL 实现以及工作流任务、事件和焦点对应的数据行模型。
    它负责数据库序列化、查询、事务、乐观锁和持久化事件，不应包含 Agent Prompt、
    DAG 调度或领域 Handler 逻辑。数据库迁移文件位于
    ``business_platform.persistence.migrations``，不由本模块动态创建生产表结构。

``effects.py``
    定义外部副作用账本、幂等标识、执行意图、结果记录和补偿计划。写入外部系统的
    Handler 可通过 ``SkillEffectLedger`` 将 effect 与 task、step、iteration、execution
    token 和请求指纹关联；同一 iteration effect 身份若改变外部操作等级或请求意图会
    被拒绝复用。账本记录和补偿描述不会自动撤销
    已发生的业务操作；真正的补偿执行仍由受控应用逻辑完成。

``memory.py``
    定义根任务持久化的 ``TaskMemoryContext`` 和启动期只读
    ``TaskMemoryCoordinator``。它把 ``SubjectMemoryCatalog`` 的全部模块快照接入
    ``TaskInstance``，但不提供正式记忆写入；child 与 Workflow Run 通过根任务读取，
    不复制大块快照。

``errors.py``
    集中定义跨模块共享的工作流异常，使调用方能够区分非法状态转换、并发冲突、配置
    错误和普通 Handler 失败。具体模块仍可抛出更贴近 Python/Pydantic/数据库语义的
    异常，但需要被多个运行时组件识别的错误应在这里统一定义。

``__init__.py``
    即当前文件，是应用层使用的稳定聚合入口。它通过显式 import 和 ``__all__`` 重导出
    建模、Pipeline、Catalog、Engine、Repository 与执行策略等公共契约；新增内部辅助
    函数不应仅为了方便就暴露在这里，只有确实需要由领域代码或宿主依赖的能力才进入
    公共边界。

推荐阅读路径
============

首次了解代码时，可以按以下顺序阅读：

1. ``models.py``：先理解定义、实例、步骤、Loop、状态和交互契约。
2. ``pipeline.py``：理解领域代码如何把可读 DSL 编译为静态 DAG。
3. ``evaluation.py``、``catalog.py`` 与 ``registry.py``：理解 Evaluator、Handler、Dispatch
   和独立 Agent 如何装配。
4. ``agent.py`` 与 ``execution.py``：理解 LLM Tool Call 如何转为受检参数并调用 Handler。
5. ``engine.py`` 与 ``control.py``：理解 DAG、Node/Workflow Loop、交互和恢复。
6. ``dispatching.py`` 与 ``orchestration.py``：理解受控派发、父子任务树和正式结果回写。
7. ``repository.py``、``persistence.py`` 与 ``effects.py``：理解 lease、CAS、存储和外部操作。

更完整的状态机、持久化、安全边界和调用示例请阅读同目录 ``README.md`` 与
``TECHNICAL_GUIDE.md``；从一次用户 Query 追踪 Gateway、Lead Agent 和工作流协作时，
请阅读 ``QUERY_PROCESSING_GUIDE.md``。
"""

from business_platform.workflows.agent import (
    WorkflowAgent,
    WorkflowAgentRegistry,
    WorkflowModelFactory,
    WorkflowStepExecution,
    WorkflowToolScope,
)
from business_platform.workflows.catalog import (
    DispatchBinding,
    EvaluatorBinding,
    SkillBinding,
    SubworkflowInputMapperBinding,
    TaskRegistration,
    WorkflowCatalog,
    bind_dispatch,
    bind_evaluator,
    bind_skill,
    bind_subworkflow_input_mapper,
    task_registration,
)
from business_platform.workflows.effects import (
    CompensationPlan,
    CompensationStatus,
    ExternalEffectLedger,
    ExternalEffectRecord,
    ExternalEffectStatus,
    InMemoryExternalEffectLedger,
    SkillEffectLedger,
    SqlExternalEffectLedger,
    WorkflowExternalEffectRow,
    workflow_compensation_idempotency_key,
    workflow_external_effect_id,
    workflow_external_effect_idempotency_key,
)
from business_platform.workflows.engine import WorkflowEngine, WorkflowStateError
from business_platform.workflows.errors import (
    SkillOutputProtocolError,
    WorkflowAgentPreparationTimeoutError,
    WorkflowAgentProtocolError,
    WorkflowExecutionIssue,
    WorkflowHandlerExecutionError,
    WorkflowModelContextProjectionError,
)
from business_platform.workflows.evaluation import (
    AIEvaluatorProtocolError,
    EvaluationDispatch,
    composite_component_evaluation_id,
)
from business_platform.workflows.execution import (
    AgentStepExecutor,
    ExecutionPolicy,
    SkillExecutionTimeoutError,
    WorkflowStepExecutor,
)
from business_platform.workflows.memory import (
    TaskMemoryContext,
    TaskMemoryCoordinator,
)
from business_platform.workflows.models import (
    ConfirmationRequest,
    ConvergencePolicy,
    DispatchCandidate,
    DispatchConfirmation,
    DispatchDecision,
    DispatchDecisionSource,
    DispatchDefinition,
    DispatchLlmDecision,
    DispatchRecommendation,
    DispatchResolutionStatus,
    DispatchRuleContext,
    DispatchRuleResult,
    DispatchSelectionRequest,
    DispatchSelector,
    EvaluationContext,
    EvaluationIssue,
    EvaluationIssueSeverity,
    EvaluationOutcome,
    EvaluationRubric,
    EvaluationVerdict,
    EvaluatorDefinition,
    EvaluatorErrorAction,
    EvaluatorKind,
    EvaluatorRef,
    ExecutionUsage,
    ExhaustedAction,
    ExternalEvaluationRequest,
    InputRequest,
    InteractionKind,
    InteractionStatus,
    IterationFeedback,
    IterationRecord,
    IterationStatus,
    LoopBudget,
    LoopBudgetState,
    LoopExecution,
    LoopScope,
    LoopStatus,
    ReviewDecision,
    ReviewRequest,
    ReviewResponse,
    SideEffectLevel,
    SkillCandidate,
    SkillDefinition,
    SkillExecutionContext,
    SkillExecutionResult,
    SkillNeedsInput,
    StepAgentAction,
    StepAgentDecision,
    StepAgentMode,
    StepExecution,
    StepStatus,
    SubworkflowCallDefinition,
    SubworkflowHandoffDecision,
    SubworkflowHandoffDefinition,
    SubworkflowHandoffMode,
    SubworkflowHandoffSource,
    SubworkflowInputMapperContext,
    SubworkflowInputMapperResult,
    SubworkflowRef,
    TaskDefinition,
    TaskExecutionKind,
    TaskInstance,
    TaskStatus,
    WorkflowAgentDefinition,
    WorkflowAgentMessage,
    WorkflowFailure,
    WorkflowFailureIssue,
    WorkflowInteraction,
    WorkflowInteractionResponse,
    WorkflowModelContextProjectionSource,
    WorkflowStep,
    WorkflowStepKind,
    WorkflowTaskFocus,
    workflow_step_idempotency_key,
)
from business_platform.workflows.persistence import (
    SqlTaskFocusRepository,
    SqlTaskRepository,
    WorkflowTaskEventRow,
    WorkflowTaskRow,
)
from business_platform.workflows.pipeline import (
    PipelineNode,
    SkillRef,
    WorkflowPipeline,
    WorkflowPipelineError,
    dispatch,
    dispatch_candidate,
    node,
    skill,
    subworkflow,
    workflow,
)
from business_platform.workflows.registry import (
    DefinitionRegistry,
    DispatchRuleRegistry,
    EvaluatorRegistry,
    EvaluatorRegistryCollection,
    SkillRegistry,
    SubworkflowInputMapper,
    SubworkflowInputMapperRegistry,
    WorkflowModelContextProjector,
    WorkflowModelContextProjectorRegistry,
)
from business_platform.workflows.repository import (
    EvaluationLease,
    EvaluationLeaseHeartbeat,
    EvaluationLeaseRenewal,
    ExecutionLease,
    ExecutionLeaseHeartbeat,
    ExecutionLeaseRenewal,
    InMemoryTaskFocusRepository,
    InMemoryTaskRepository,
    TaskConflictError,
    TaskFocusRepository,
    TaskListCursor,
    TaskListPage,
    TaskRepository,
)
from business_platform.workflows.service import (
    WorkflowTaskOperations,
    WorkflowTaskService,
)

# 该列表按名称排序并定义星号导入的公开边界，新增公共类型时应继续保持稳定顺序。
__all__ = [
    "AIEvaluatorProtocolError",
    "AgentStepExecutor",
    "CompensationPlan",
    "CompensationStatus",
    "ConfirmationRequest",
    "ConvergencePolicy",
    "DefinitionRegistry",
    "DispatchBinding",
    "DispatchCandidate",
    "DispatchConfirmation",
    "DispatchDecision",
    "DispatchDecisionSource",
    "DispatchDefinition",
    "DispatchLlmDecision",
    "DispatchRecommendation",
    "DispatchResolutionStatus",
    "DispatchRuleContext",
    "DispatchRuleRegistry",
    "DispatchRuleResult",
    "DispatchSelectionRequest",
    "DispatchSelector",
    "EvaluationContext",
    "EvaluationDispatch",
    "EvaluationIssue",
    "EvaluationIssueSeverity",
    "EvaluationLease",
    "EvaluationLeaseHeartbeat",
    "EvaluationLeaseRenewal",
    "EvaluationOutcome",
    "EvaluationRubric",
    "EvaluationVerdict",
    "EvaluatorBinding",
    "EvaluatorDefinition",
    "EvaluatorErrorAction",
    "EvaluatorKind",
    "EvaluatorRef",
    "EvaluatorRegistry",
    "EvaluatorRegistryCollection",
    "ExecutionLease",
    "ExecutionLeaseHeartbeat",
    "ExecutionLeaseRenewal",
    "ExecutionPolicy",
    "ExecutionUsage",
    "ExhaustedAction",
    "ExternalEffectLedger",
    "ExternalEffectRecord",
    "ExternalEffectStatus",
    "ExternalEvaluationRequest",
    "InMemoryExternalEffectLedger",
    "InMemoryTaskFocusRepository",
    "InMemoryTaskRepository",
    "InputRequest",
    "InteractionKind",
    "InteractionStatus",
    "IterationFeedback",
    "IterationRecord",
    "IterationStatus",
    "LoopBudget",
    "LoopBudgetState",
    "LoopExecution",
    "LoopScope",
    "LoopStatus",
    "PipelineNode",
    "ReviewDecision",
    "ReviewRequest",
    "ReviewResponse",
    "SideEffectLevel",
    "SkillBinding",
    "SkillCandidate",
    "SkillDefinition",
    "SkillEffectLedger",
    "SkillExecutionContext",
    "SkillExecutionResult",
    "SkillExecutionTimeoutError",
    "SkillNeedsInput",
    "SkillOutputProtocolError",
    "SkillRef",
    "SkillRegistry",
    "SqlExternalEffectLedger",
    "SqlTaskFocusRepository",
    "SqlTaskRepository",
    "StepAgentAction",
    "StepAgentDecision",
    "StepAgentMode",
    "StepExecution",
    "StepStatus",
    "SubworkflowCallDefinition",
    "SubworkflowHandoffDecision",
    "SubworkflowHandoffDefinition",
    "SubworkflowHandoffMode",
    "SubworkflowHandoffSource",
    "SubworkflowInputMapper",
    "SubworkflowInputMapperBinding",
    "SubworkflowInputMapperContext",
    "SubworkflowInputMapperRegistry",
    "SubworkflowInputMapperResult",
    "SubworkflowRef",
    "TaskConflictError",
    "TaskDefinition",
    "TaskExecutionKind",
    "TaskFocusRepository",
    "TaskInstance",
    "TaskListCursor",
    "TaskListPage",
    "TaskMemoryContext",
    "TaskMemoryCoordinator",
    "TaskRegistration",
    "TaskRepository",
    "TaskStatus",
    "WorkflowAgent",
    "WorkflowAgentDefinition",
    "WorkflowAgentMessage",
    "WorkflowAgentPreparationTimeoutError",
    "WorkflowAgentProtocolError",
    "WorkflowAgentRegistry",
    "WorkflowCatalog",
    "WorkflowEngine",
    "WorkflowExecutionIssue",
    "WorkflowExternalEffectRow",
    "WorkflowFailure",
    "WorkflowFailureIssue",
    "WorkflowHandlerExecutionError",
    "WorkflowInteraction",
    "WorkflowInteractionResponse",
    "WorkflowModelFactory",
    "WorkflowModelContextProjectionError",
    "WorkflowModelContextProjectionSource",
    "WorkflowModelContextProjector",
    "WorkflowModelContextProjectorRegistry",
    "WorkflowPipeline",
    "WorkflowPipelineError",
    "WorkflowStateError",
    "WorkflowStep",
    "WorkflowStepExecution",
    "WorkflowStepExecutor",
    "WorkflowStepKind",
    "WorkflowTaskEventRow",
    "WorkflowTaskFocus",
    "WorkflowTaskOperations",
    "WorkflowTaskRow",
    "WorkflowTaskService",
    "WorkflowToolScope",
    "bind_dispatch",
    "bind_evaluator",
    "bind_skill",
    "bind_subworkflow_input_mapper",
    "composite_component_evaluation_id",
    "dispatch",
    "dispatch_candidate",
    "node",
    "skill",
    "subworkflow",
    "task_registration",
    "workflow",
    "workflow_compensation_idempotency_key",
    "workflow_external_effect_id",
    "workflow_external_effect_idempotency_key",
    "workflow_step_idempotency_key",
]
