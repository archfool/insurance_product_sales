"""声明式、编译期工作流流水线 DSL。

DSL 是 Domain-Specific Language（领域专用语言）。这里不是引入一门新的编程语言，
而是一组用 Python API 描述工作流拓扑的专用写法：开发者通过 ``workflow(...).step()``、
``parallel()``、``serial()``、``fan_out()``、``dispatch()`` 和 ``subworkflow()`` 表达
接近业务流程图的 DAG，最后由 ``build()`` 编译为普通的 ``TaskDefinition`` 与
``WorkflowStep``。

``WorkflowPipeline`` 只是创建静态 ``TaskDefinition`` / ``WorkflowStep`` 的便利层，
不是新的运行时或持久化模型。这样开发者可以按阶段描述串行、并行和扇出拓扑，
而 ``WorkflowEngine`` 仍只接收现有的、版本化的 DAG。

阶段名仅在定义构建期间使用：``after="collect"`` 会展开为该阶段中的全部稳定
步骤 ID。已发布任务的步骤 ID 仍是持久化恢复契约，因此 DSL 从不在运行时重新生成
或修改它们。

``description`` 有三种不同的作用域，不能混淆：

* ``SkillDefinition.description`` 是 Skill 的能力说明；``WorkflowAgent`` 将它放入
  当前唯一已绑定 Tool 的 schema，供 LLM 理解该 Tool 及其参数。
* 本模块的 ``node``、``step``、``subworkflow``、``dispatch`` 与 ``fan_out`` 的
  ``description`` 会编译为 ``WorkflowStep.description``。节点需要 LLM 时，它作为
  ``active_step.description`` 进入请求上下文；所有模式都可用于配置审阅和 UI 展示。
  它不生成 Tool schema，也不让模型在多个 Skill 中选择，因为每轮可调用 Tool 已由
  DAG 节点固定。
* ``workflow`` / ``WorkflowPipeline`` 的 ``description`` 只编译为
  ``TaskDefinition.description``，用于任务总体说明和审计；它目前不会自动进入 Agent
  的 system prompt 或 Tool schema。工作流级模型指令应写入
  ``WorkflowAgentDefinition.system_prompt``。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Self, TypeVar

from pydantic import BaseModel

from business_platform.workflows.models import (
    ConvergencePolicy,
    DispatchCandidate,
    DispatchConfirmation,
    DispatchDefinition,
    DispatchSelector,
    LoopBudget,
    StepAgentMode,
    SubworkflowCallDefinition,
    SubworkflowHandoffDefinition,
    SubworkflowHandoffMode,
    SubworkflowRef,
    TaskDefinition,
    WorkflowAgentDefinition,
    WorkflowStep,
    WorkflowStepKind,
)


class WorkflowPipelineError(ValueError):
    """声明式流水线无法编译为确定性静态 DAG 时抛出。"""


@dataclass(frozen=True, slots=True)
class SkillRef:
    """流水线节点引用的精确业务 Skill 版本。"""

    name: str
    version: str = "1"

    def __post_init__(self) -> None:
        """校验 Skill 引用能作为稳定的版本化目标。

        此校验会在 ``skill``、``node`` 的字符串目标转换，以及
        ``dispatch_candidate`` 中创建引用时自动执行；随后 ``_workflow_step`` 会将
        该引用编译为 ``WorkflowStep`` 的 ``skill`` 和 ``skill_version`` 字段。
        """
        if not self.name.strip():
            raise WorkflowPipelineError("skill name must not be empty")
        if not self.version.strip():
            raise WorkflowPipelineError("skill version must not be empty")


@dataclass(frozen=True, slots=True)
class PipelineNode:
    """一个显式命名的流水线节点。

    ``target`` 可以是 ``SkillRef``、``SubworkflowCallDefinition`` 或
    ``DispatchDefinition``。
    ``description``、``allow_skip``、``allow_request_input``、``agent_mode`` 和
    ``convergence`` 会被
    ``_workflow_step`` 原样编译为 ``WorkflowStep`` 的同名字段；它们分别声明节点
    说明、显式跳过权限、WorkflowAgent 是否可以主动补问、当前 Skill 是否需要 LLM Agent，
    以及是否对当前 Node 的 Candidate 进行质量循环。

    ``PipelineNode`` 只存在于 Pipeline DSL 的构建期：``_append_stage`` 先为它解析
    ``after`` 和串行关系，再由 ``_workflow_step`` 将它编译为一个 ``WorkflowStep``。
    因而两者都拥有稳定的 ``id`` 和 ``description``，但本类以联合 ``target`` 表示
    尚未展开的目标，且不保存依赖；编译后的 ``WorkflowStep`` 则保存明确的 ``kind``、
    目标字段和 ``depends_on``，成为可版本化、可执行的 DAG 契约。
    """

    id: str
    target: WorkflowTarget
    # 当前 DAG 节点的任务说明；执行时进入 LLM 的 active_step 上下文，不进入 Tool schema。
    description: str = ""
    # 是否允许 REQUIRED Agent 通过唯一 Tool 显式返回 SKIP。Dispatch/Subworkflow 和
    # DISABLED Skill 都不支持该选项。
    allow_skip: bool = False
    # 是否允许 REQUIRED Agent 在 Handler 前主动返回 REQUEST_INPUT。设为 False 时，
    # WorkflowAgent 的 Tool Schema 只保留当前节点真正允许的其它动作；Handler 自己返回
    # SkillNeedsInput 的确定性业务逻辑不受影响。
    allow_request_input: bool = True
    # 只有普通 Skill 可以填写；None 会在编译 Skill 时明确归一为 REQUIRED。
    agent_mode: StepAgentMode | None = None
    # 可选 Node Convergence。Skill、Subworkflow 与 Dispatch 都可以使用；运行时只重做
    # 当前 Node，不会把多个 Node 隐式组成循环区域。
    convergence: ConvergencePolicy | None = None

    def __post_init__(self) -> None:
        """校验节点 ID 可作为 DAG 中唯一且可持久化的步骤标识。

        ``node`` 负责创建该对象，``step``、``parallel``、``serial`` 和
        ``fan_out`` 均会使用它；``_append_stage`` 随后负责检查跨阶段的重复 ID。
        """
        if not self.id.strip():
            raise WorkflowPipelineError("pipeline node id must not be empty")
        if self.agent_mode is not None and not isinstance(self.target, SkillRef):
            raise WorkflowPipelineError(
                "only skill pipeline nodes may declare agent_mode"
            )
        if not self.allow_request_input and not isinstance(self.target, SkillRef):
            raise WorkflowPipelineError(
                "only skill pipeline nodes may restrict agent request_input"
            )
        if self.agent_mode is StepAgentMode.DISABLED and self.allow_skip:
            raise WorkflowPipelineError(
                "direct pipeline nodes may not allow agent skip"
            )
        if (
            self.agent_mode is StepAgentMode.DISABLED
            and not self.allow_request_input
        ):
            raise WorkflowPipelineError(
                "direct pipeline nodes may not configure agent request_input"
            )


WorkflowTarget = SkillRef | SubworkflowCallDefinition | DispatchDefinition
WorkflowTargetReference = WorkflowTarget | str
FanOutItem = TypeVar("FanOutItem")


def skill(
    name: str,  # Skill 的稳定名称。
    version: str = "1",  # Skill 的精确版本号。
) -> SkillRef:
    """创建带精确版本的 Skill 引用。

    该辅助函数用于让 ``node``、``WorkflowPipeline.step``、``parallel``、
    ``serial`` 和 ``dispatch_candidate`` 显式引用一个 Skill；最终由
    ``_workflow_step`` 编译为 ``WorkflowStepKind.SKILL`` 步骤。
    """

    return SkillRef(name=name, version=version)


def subworkflow(
    workflow_namespace: str,  # 被引用子工作流定义所在的命名空间。
    task_name: str,  # 被引用子工作流的稳定任务名称。
    definition_version: str = "1",  # 被引用子工作流定义的精确版本号。
    *,
    handoff_mode: SubworkflowHandoffMode,  # 必填：确定性 Mapper 或 LLM handoff。
    mapper_name: str | None = None,  # MAPPER 模式绑定的 Workflow 局部 Mapper 名称。
    handoff_prompt: str | None = None,  # LLM 模式可见的本次交接补充说明。
) -> SubworkflowCallDefinition:
    """创建固定 child 引用和显式 handoff 策略组成的调用定义。

    返回值可传给 ``node``、``WorkflowPipeline.step`` 或 ``dispatch_candidate``；
    ``_workflow_step`` 会将其编译为 ``WorkflowStepKind.SUBWORKFLOW``，供执行器创建
    并等待相应的独立子任务。``workflow_namespace`` 不能从当前 Workflow 隐式继承：
    显式值既能表达对 ``common`` 公共 Workflow 的依赖，也能让
    ``WorkflowCatalog`` 在启动期校验调用方向；若只保存 ``task_name``，同名定义会
    失去稳定解析边界。

    ``handoff_mode`` 同样要求显式填写。没有默认模式可以避免旧调用在升级后悄悄继续
    使用 LLM，也避免 Catalog 根据是否绑定 Mapper 猜测 Definition 原意。
    """

    return SubworkflowCallDefinition(
        target=SubworkflowRef(
            workflow_namespace=workflow_namespace,
            task_name=task_name,
            definition_version=definition_version,
        ),
        handoff=SubworkflowHandoffDefinition(
            mode=handoff_mode,
            mapper_name=mapper_name,
            handoff_prompt=handoff_prompt,
        ),
    )


def dispatch_candidate(
    candidate_id: str,  # Dispatch 内候选分支的唯一标识。
    target: SkillRef
    | SubworkflowCallDefinition
    | str,  # 固定 Skill 或 Subworkflow 调用。
    *,
    # 候选分支说明；需要 LLM 时进入模型上下文，也可展示给用户，不是 Skill Tool 说明。
    description: str = "",
) -> DispatchCandidate:
    """创建一个只指向固定 Skill 或子工作流版本的 Dispatch 候选。

    ``dispatch`` 会遍历候选映射并调用本函数，以构建 ``DispatchDefinition``；该定义
    再由 ``WorkflowPipeline.dispatch`` 或 ``node`` 放入流水线。``description`` 保存为
    ``DispatchCandidate.description``：包含 LLM 的 Selector 会把它随候选列表传给模型，
    需要人工选择时也会随 ``DispatchSelectionRequest`` 展示；它不替代被选中 Skill 的
    ``SkillDefinition.description``。这里通过 ``_coerce_target`` 统一字符串快捷写法，
    并明确禁止 Dispatch 嵌套 Dispatch。没有这层限制，单目标派发会变成难以审计的递归
    决策树，恢复时也无法直接定位真正目标。
    """

    resolved = _coerce_target(target)
    if isinstance(resolved, DispatchDefinition):
        raise WorkflowPipelineError("dispatch candidate cannot target another dispatch")
    if isinstance(resolved, SkillRef):
        return DispatchCandidate(
            id=candidate_id,
            description=description,
            skill=resolved.name,
            skill_version=resolved.version,
        )
    return DispatchCandidate(
        id=candidate_id, description=description, subworkflow=resolved
    )


def dispatch(
    *,
    candidates: Mapping[
        str, SkillRef | SubworkflowCallDefinition | str
    ],  # 候选 ID 到目标的白名单映射。
    selector: DispatchSelector,  # 必填：使用 Rule、LLM，还是两者共同选择。
    confirmation: DispatchConfirmation,  # 必填：始终确认、仅歧义确认或从不确认。
    rule_name: str | None = None,  # 使用 Rule 的 Selector 所绑定的确定性规则名称。
    selector_prompt: str | None = None,  # 只提供给 LLM Selector 的补充说明。
    confirmation_prompt: str = "请选择下一步处理方式",  # 请求用户选择时展示的问题。
) -> DispatchDefinition:
    """以显式白名单和两项正交策略创建 Dispatch 定义。

    本函数逐个调用 ``dispatch_candidate`` 固化候选目标；返回值可交给
    ``WorkflowPipeline.dispatch`` 或 ``node``。之后 ``step`` 与 ``_append_stage`` 会把
    它接入 DAG，``_workflow_step`` 则将其编译为 ``WorkflowStepKind.DISPATCH``。
    ``selector`` 与 ``confirmation`` 都要求调用方显式填写，避免定义升级后因为默认值
    变化而悄悄增加模型调用或跳过人工选择。
    """

    return DispatchDefinition(
        candidates=tuple(
            dispatch_candidate(candidate_id, target)
            for candidate_id, target in candidates.items()
        ),
        selector=selector,
        confirmation=confirmation,
        rule_name=rule_name,
        selector_prompt=selector_prompt,
        confirmation_prompt=confirmation_prompt,
    )


def node(
    node_id: str,  # 流水线节点的稳定唯一 ID。
    target: WorkflowTargetReference,  # 节点执行的 Skill、子工作流或 Dispatch 目标。
    *,
    description: str = "",  # 当前节点任务说明；编译为 WorkflowStep.description，进入执行请求的 active_step 上下文，不进入 Tool schema。
    allow_skip: bool = False,  # 仅 REQUIRED 普通 Skill 可设为 True；模型必须通过唯一 Tool 显式返回 SKIP。
    allow_request_input: bool = True,  # 仅 REQUIRED 普通 Skill 使用；False 会从模型 Tool Schema 移除 request_input。
    agent_mode: StepAgentMode
    | None = None,  # 只适用于普通 Skill；None 编译为 Skill 的 REQUIRED，非 Skill 保持不适用。
    convergence: ConvergencePolicy
    | None = None,  # 可选 Node Convergence；适用于 Skill、Subworkflow 和 Dispatch。
) -> PipelineNode:
    """创建一个带稳定 ID 的显式流水线节点。

    该节点可传给 ``parallel`` 或 ``serial``；``step`` 和 ``fan_out`` 也会在内部用
    本函数创建同类对象。``description`` 会沿 ``PipelineNode`` → ``WorkflowStep``
    保留；执行时它帮助 LLM 理解当前节点的业务目的，并供 UI/审计展示，但当前节点的
    唯一 Tool 仍由 ``target`` 固定。``allow_skip``、``allow_request_input``、
    ``agent_mode`` 和 ``convergence`` 必须由 Workflow 作者主动声明，不能从
    ``description`` 的自然语言推断。缺少 ``allow_request_input`` 的机械边界时，纯审核
    节点即使在说明中写了“不要提问”，模型仍能合法选择 request_input。
    ``_coerce_target`` 将字符串快捷写法标准化，随后
    ``_append_stage`` 和 ``_workflow_step`` 分别负责接图和编译。
    """

    return PipelineNode(
        id=node_id,
        target=_coerce_target(target),
        description=description,
        allow_skip=allow_skip,
        allow_request_input=allow_request_input,
        agent_mode=agent_mode,
        convergence=convergence,
    )


class WorkflowPipeline:
    """按阶段构建静态、版本化任务 DAG。

    该 Builder 的所有依赖必须指向已经声明的步骤或阶段；这使定义顺序本身就是
    可读的流水线，并能在应用启动期尽早报告拼写或拓扑错误。最终的环检测仍由
    ``TaskDefinition`` 完成。
    """

    def __init__(
        self,
        name: str,  # 工作流的稳定名称。
        *,
        workflow_namespace: str,  # Workflow 定义所在的注册命名空间。
        version: str = "1",  # 工作流定义的精确版本号。
        description: str = "",  # 任务总体说明；仅编译为 TaskDefinition.description，不自动进入 Agent system prompt 或 Tool schema。
        requires_subject: bool = False,  # 是否要求所有 TaskInstance 在创建时已经具有公共 subject_id；不代表必须存在某种领域文档。
        agent: WorkflowAgentDefinition,  # 执行该工作流的 Agent 配置。
        input_model: type[
            BaseModel
        ],  # 工作流输入的 Pydantic Model；同时服务于根任务、交互补丁和 subworkflow handoff。
        convergence: ConvergencePolicy
        | None = None,  # 可选 Workflow Convergence；由 WorkflowSupervisor 管理独立 Run。
        result_step_id: str | None = None,  # Workflow Convergence 的唯一正式结果节点。
        result_model: type[BaseModel] | None = None,  # 正式结果的 Pydantic 校验契约。
        loop_budget: LoopBudget
        | None = None,  # 根任务整棵嵌套 Loop 的共享预算；None 使用 LoopBudget 默认值。
    ) -> None:
        """初始化一个尚未编译的工作流 DAG 构建器。

        ``workflow`` 是创建此对象的推荐入口；``step``、``subworkflow``、``dispatch``、
        ``parallel``、``serial`` 和 ``fan_out`` 会逐步填充内部步骤与阶段索引，最后由
        ``build`` 输出 ``TaskDefinition``。``description`` 只描述整个任务并保存到
        ``TaskDefinition.description``；若要给 LLM 设置全局业务指令，应配置
        ``agent.system_prompt``。``input_model`` 不只是生成 JSON Schema 的方便写法：
        ``TaskDefinition`` 会保留这个 Model 类，并在所有任务输入入口执行其 Validator。
        如果 Pipeline 不携带它，根任务和 child handoff 就可能采用不同的数据契约。
        """
        if not workflow_namespace.strip():
            raise WorkflowPipelineError("workflow namespace must not be empty")
        if not name.strip():
            raise WorkflowPipelineError("workflow name must not be empty")
        if not version.strip():
            raise WorkflowPipelineError("workflow version must not be empty")
        self._workflow_namespace = workflow_namespace
        self._name = name
        self._version = version
        self._description = description
        # Builder 必须把主体要求编译进 ``TaskDefinition``。如果只在某个 Service 的
        # 启动代码里临时检查，Subworkflow 或内部调用仍可能绕过约束并创建无主体任务。
        self._requires_subject = requires_subject
        # Agent 配置与 DAG 一起编译进 TaskDefinition。这样恢复历史任务时仍能解析到
        # 相同版本的 Prompt 契约和 Tool scope，而不是读取进程级可变默认值。
        self._agent = agent
        self._input_model = input_model
        self._convergence = convergence
        self._result_step_id = result_step_id
        self._result_model = result_model
        self._loop_budget = loop_budget or LoopBudget()
        self._steps: list[WorkflowStep] = []
        self._step_ids: set[str] = set()
        self._stages: dict[str, tuple[str, ...]] = {}

    def step(
        self,
        step_id: str,  # 新步骤的稳定唯一 ID。
        target: WorkflowTargetReference,  # 步骤执行的 Skill、子工作流或 Dispatch 目标。
        *,
        after: str | Iterable[str] | None = None,  # 该步骤依赖的既有步骤或阶段名称。
        description: str = "",  # 当前步骤任务说明；编译为 WorkflowStep.description，执行时进入 active_step 上下文，不影响 Tool 绑定或 Skill 选择。
        allow_skip: bool = False,  # 仅 REQUIRED 普通 Skill 可开启；通过 Tool 显式返回 SKIP。
        allow_request_input: bool = True,  # 仅 REQUIRED 普通 Skill 使用；False 会禁止 WorkflowAgent 在 Handler 前补问。
        agent_mode: StepAgentMode
        | None = None,  # 只适用于普通 Skill；None 会编译为 REQUIRED。
        convergence: ConvergencePolicy
        | None = None,  # 可选 Node Convergence；Candidate 接受前不会解锁下游。
    ) -> Self:
        """追加一个单节点阶段，可依赖已声明的节点或阶段。

        本方法先用 ``node`` 标准化目标，再委托 ``_append_stage`` 解析 ``after``、
        校验 ID 并编译步骤。``description`` 将进入该节点的 ``active_step`` 上下文，
        以帮助 LLM 构造当前固定 Tool 的参数或请求输入；它不会替代
        ``SkillDefinition.description``，也不会扩展 Tool scope。``allow_skip``、
        ``allow_request_input``、``agent_mode`` 与 ``convergence`` 都属于 DAG 契约：
        前两个字段分别授权 REQUIRED Agent 显式跳过或补问，中间字段决定当前 Skill 是否
        调用 LLM，最后一个字段固定当前 Node 的 Evaluator、预算和耗尽处理。
        ``subworkflow`` 和 ``dispatch`` 是它的专用快捷封装，``build`` 会收集这里加入的步骤。
        """

        return self._append_stage(
            stage=None,
            nodes=(
                node(
                    step_id,
                    target,
                    description=description,
                    allow_skip=allow_skip,
                    allow_request_input=allow_request_input,
                    agent_mode=agent_mode,
                    convergence=convergence,
                ),
            ),
            after=after,
            serial=False,
        )

    def subworkflow(
        self,
        step_id: str,  # 新子工作流步骤的稳定唯一 ID。
        workflow_namespace: str,  # 被调用子工作流定义所在的命名空间。
        task_name: str,  # 被调用子工作流的稳定任务名称。
        *,
        definition_version: str = "1",  # 被调用子工作流定义的精确版本号。
        handoff_mode: SubworkflowHandoffMode,  # 必填：Mapper 或 LLM。
        mapper_name: str | None = None,  # MAPPER 模式绑定的局部 Mapper 名称。
        handoff_prompt: str | None = None,  # LLM 模式可见的补充说明。
        after: str | Iterable[str] | None = None,  # 该步骤依赖的既有步骤或阶段名称。
        description: str = "",  # 子工作流节点说明；LLM 模式进入 handoff 上下文，Mapper 模式供审计阅读。
        convergence: ConvergencePolicy
        | None = None,  # 对 child 的正式结果做父级 Node Convergence；ITERATE 时创建新 child。
    ) -> Self:
        """追加一个调用并等待独立子工作流的步骤。

        本方法调用模块级 ``subworkflow``，把精确 ``SubworkflowRef`` 与
        ``SubworkflowHandoffDefinition`` 一起冻结，再交给 ``step`` 完成依赖解析与接图。
        ``description`` 由 ``step`` 编译为父节点的 ``WorkflowStep.description``；LLM
        模式会把它作为当前 handoff 上下文，Mapper 模式则只供配置审阅和日志说明。
        它不会自动复制为 child workflow 的 system prompt 或 Tool description。
        """

        return self.step(
            step_id,
            subworkflow(
                workflow_namespace,
                task_name,
                definition_version,
                handoff_mode=handoff_mode,
                mapper_name=mapper_name,
                handoff_prompt=handoff_prompt,
            ),
            after=after,
            description=description,
            convergence=convergence,
        )

    def dispatch(
        self,
        step_id: str,  # 新 Dispatch 步骤的稳定唯一 ID。
        *,
        candidates: Mapping[
            str, SkillRef | SubworkflowCallDefinition | str
        ],  # 候选 ID 到目标的白名单映射。
        selector: DispatchSelector,  # 必填：Rule、LLM 或 Rule 与 LLM 共同选择。
        confirmation: DispatchConfirmation,  # 必填：人工选择策略。
        rule_name: str | None = None,  # 使用 Rule 时绑定的规则名称。
        selector_prompt: str | None = None,  # 只发送给 LLM Selector 的补充说明。
        confirmation_prompt: str = "请选择下一步处理方式",  # 用户选择时展示的问题。
        after: str | Iterable[str] | None = None,  # 该步骤依赖的既有步骤或阶段名称。
        description: str = "",  # Dispatch 节点说明；进入选择上下文，不描述候选 Skill Tool。
        convergence: ConvergencePolicy
        | None = None,  # 对已选定分支的 Candidate 做 Node Convergence；后续轮次不重新选择。
    ) -> Self:
        """追加一个从固定白名单中只选择一路的受控 Dispatch 步骤。

        本方法先调用模块级 ``dispatch`` 将候选白名单编译为 ``DispatchDefinition``，
        再交给 ``step`` 接入 DAG。包含 LLM 的 Selector 会把 ``description`` 随当前
        Dispatch 节点传给模型，帮助它在既有候选中提出建议；候选用途应写在
        ``dispatch_candidate.description``，被选中 Skill 的能力应写在
        ``SkillDefinition.description``。随后
        ``_workflow_step`` 生成 Dispatch 步骤，运行时只派发一个已声明目标。
        """

        return self.step(
            step_id,
            dispatch(
                candidates=candidates,
                selector=selector,
                confirmation=confirmation,
                rule_name=rule_name,
                selector_prompt=selector_prompt,
                confirmation_prompt=confirmation_prompt,
            ),
            after=after,
            description=description,
            convergence=convergence,
        )

    def parallel(
        self,
        stage: str,  # 新并行阶段的唯一名称。
        *nodes: PipelineNode,  # 显式声明的并行节点。
        after: str | Iterable[str] | None = None,  # 该阶段依赖的既有步骤或阶段名称。
        id_for: Callable[[str], str]
        | None = None,  # 根据关键字别名生成稳定节点 ID 的函数。
        **targets: WorkflowTargetReference,  # 别名到目标的快捷并行节点声明。
    ) -> Self:
        """追加同一依赖集合上的并行节点。

        除了显式 ``node(...)`` 外，也支持用关键字快速声明：
        ``parallel("collect", general="collect-general")`` 默认生成
        ``collect-general`` 这个稳定节点 ID。 ``id_for`` 可用于保留已有任务的
        自定义 ID 规则。

        显式节点由 ``node`` 创建；关键字节点由本方法结合 ``_default_stage_id`` 创建。
        两类节点都会交给 ``_append_stage``，并以 ``serial=False`` 保持相同的上游依赖；
        可使用 ``after`` 引用 ``step``、``serial``、``parallel`` 或 ``fan_out`` 已声明的
        步骤/阶段。
        """

        generated = tuple(
            node(
                id_for(alias)
                if id_for is not None
                else _default_stage_id(stage, alias),
                target,
            )
            for alias, target in targets.items()
        )
        return self._append_stage(
            stage=stage, nodes=(*nodes, *generated), after=after, serial=False
        )

    def serial(
        self,
        stage: str,  # 新串行阶段的唯一名称。
        *nodes: PipelineNode,  # 显式声明的串行节点。
        after: str | Iterable[str] | None = None,  # 该阶段依赖的既有步骤或阶段名称。
        id_for: Callable[[str], str]
        | None = None,  # 根据关键字别名生成稳定节点 ID 的函数。
        **targets: WorkflowTargetReference,  # 别名到目标的快捷串行节点声明。
    ) -> Self:
        """追加顺序执行的节点；第一个节点依赖 ``after``，其余依赖前一个节点。

        显式节点由 ``node`` 创建，关键字节点由 ``_default_stage_id`` 生成稳定 ID；
        本方法将二者交给 ``_append_stage(serial=True)``，由后者为同一阶段内的相邻
        节点建立依赖。与 ``parallel`` 一样，``after`` 可引用此前已声明的步骤或阶段。
        """

        generated = tuple(
            node(
                id_for(alias)
                if id_for is not None
                else _default_stage_id(stage, alias),
                target,
            )
            for alias, target in targets.items()
        )
        return self._append_stage(
            stage=stage, nodes=(*nodes, *generated), after=after, serial=True
        )

    def fan_out(
        self,
        stage: str,  # 新扇出阶段的唯一名称。
        *,
        items: Iterable[FanOutItem],  # 定义加载时可枚举的扇出源项。
        key: Callable[[FanOutItem], str],  # 从源项生成稳定键的函数。
        target: Callable[
            [FanOutItem], WorkflowTargetReference
        ],  # 从源项解析步骤目标的函数。
        after: str | Iterable[str] | None = None,  # 该阶段依赖的既有步骤或阶段名称。
        id_for: Callable[[FanOutItem], str]
        | None = None,  # 从源项生成稳定步骤 ID 的可选函数。
        description: Callable[[FanOutItem], str]
        | None = None,  # 为每个展开节点生成任务说明；各值编译为 WorkflowStep.description，进入相应 active_step 上下文，不进入 Tool schema。
        convergence: ConvergencePolicy
        | None = None,  # 本次展开的全部 Node 共享同一份 ConvergencePolicy。
    ) -> Self:
        """为固定集合展开同一阶段的并行节点。

        ``items`` 必须在定义加载时可枚举；它不是运行时动态扩图。 ``key`` 和
        ``id_for`` 的输出会成为持久化步骤 ID，因此调用方应提供稳定值，而不是使用
        随机数、时间或用户输入。

        对每个源项，本方法调用 ``key``、``target`` 和可选的 ``id_for``/``description``，
        再通过 ``node`` 创建 ``PipelineNode``；每项 ``description(item)`` 都会成为
        对应 ``WorkflowStep`` 的 ``active_step.description``，用于解释该次展开的具体
        业务目的，而非描述其 Skill Tool。最后调用 ``_append_stage`` 以并行方式接入 DAG。
        它与 ``parallel`` 都创建并行阶段，但仅本方法根据固定集合自动展开。
        ``convergence`` 会作为同一份不可变 ``ConvergencePolicy`` 交给所有展开节点；
        如果每项需要不同策略，应改用显式 ``node(...)`` 声明。
        """

        expanded: list[PipelineNode] = []
        for item in items:
            item_key = key(item)
            if not item_key.strip():
                raise WorkflowPipelineError(
                    f"fan-out key for stage {stage!r} must not be empty"
                )
            step_id = id_for(item) if id_for is not None else f"{stage}-{item_key}"
            expanded.append(
                node(
                    step_id,
                    target(item),
                    description=description(item) if description is not None else "",
                    convergence=convergence,
                )
            )
        return self._append_stage(
            stage=stage, nodes=tuple(expanded), after=after, serial=False
        )

    def build(self) -> TaskDefinition:
        """将当前流水线快照编译为静态、版本化的 ``TaskDefinition``。

        该方法收集此前通过 ``step``、``subworkflow``、``dispatch``、``parallel``、
        ``serial`` 和 ``fan_out`` 加入的 ``WorkflowStep``，供任务注册表和
        ``WorkflowEngine`` 使用；``TaskDefinition`` 还会承担最终的 DAG 环检测。
        """

        return TaskDefinition(
            workflow_namespace=self._workflow_namespace,
            name=self._name,
            version=self._version,
            description=self._description,
            requires_subject=self._requires_subject,
            agent=self._agent,
            input_model=self._input_model,
            steps=tuple(self._steps),
            convergence=self._convergence,
            result_step_id=self._result_step_id,
            result_model=self._result_model,
            loop_budget=self._loop_budget,
        )

    def _append_stage(
        self,
        *,
        stage: str | None,  # 新阶段名称；单步骤追加时为 None。
        nodes: tuple[PipelineNode, ...],  # 需要加入该阶段的已解析节点。
        after: str | Iterable[str] | None,  # 新阶段依赖的既有步骤或阶段名称。
        serial: bool,  # 是否令阶段内节点按声明顺序串行依赖。
    ) -> Self:
        """校验并追加一个已经标准化的阶段，维护步骤和阶段索引。

        这是 ``step``、``parallel``、``serial`` 和 ``fan_out`` 共同使用的接图核心：
        它调用 ``_validate_stage_name``、``_resolve_dependencies`` 和 ``_workflow_step``，
        并分别处理阶段唯一性、依赖展开、步骤唯一性及串行边的建立。
        """
        if stage is not None:
            self._validate_stage_name(stage)
            if stage in self._stages:
                raise WorkflowPipelineError(f"pipeline stage already exists: {stage!r}")
        if not nodes:
            label = stage if stage is not None else "single step"
            raise WorkflowPipelineError(
                f"pipeline {label!r} must contain at least one node"
            )

        dependencies = self._resolve_dependencies(after)
        stage_ids: list[str] = []
        for pipeline_node in nodes:
            if pipeline_node.id in self._step_ids:
                raise WorkflowPipelineError(
                    f"pipeline node id already exists: {pipeline_node.id!r}"
                )
            node_dependencies = tuple(dependencies)
            if serial and stage_ids:
                node_dependencies = (stage_ids[-1],)
            self._steps.append(
                self._workflow_step(
                    pipeline_node,
                    depends_on=node_dependencies,
                )
            )
            self._step_ids.add(pipeline_node.id)
            stage_ids.append(pipeline_node.id)

        if stage is not None:
            self._stages[stage] = tuple(stage_ids)
        return self

    def _resolve_dependencies(
        self,
        after: str | Iterable[str] | None,  # 要展开的步骤或阶段依赖引用。
    ) -> tuple[str, ...]:
        """将步骤 ID 或阶段名解析为去重后的直接步骤依赖。

        此方法由 ``_append_stage`` 调用：阶段引用会展开为 ``_stages`` 中的全部步骤 ID，
        单步骤引用则直接保留。输入先由 ``_as_references`` 统一为元组；未知或尚未声明的
        引用会在这里失败，从而保证定义顺序和 DAG 拓扑一致。
        """
        dependencies: list[str] = []
        for reference in _as_references(after):
            if reference in self._stages:
                dependencies.extend(self._stages[reference])
            elif reference in self._step_ids:
                dependencies.append(reference)
            else:
                raise WorkflowPipelineError(
                    f"pipeline dependency {reference!r} must reference an earlier step or stage"
                )
        return tuple(dict.fromkeys(dependencies))

    @staticmethod
    def _validate_stage_name(
        stage: str,  # 待校验的阶段名称。
    ) -> None:
        """确保阶段名非空，避免无法索引或引用的阶段。

        仅由 ``_append_stage`` 在登记 ``parallel``、``serial`` 或 ``fan_out`` 阶段前调用；
        合法名称随后作为 ``_stages`` 的键，供 ``_resolve_dependencies`` 展开 ``after``。
        """
        if not stage.strip():
            raise WorkflowPipelineError("pipeline stage name must not be empty")

    @staticmethod
    def _workflow_step(
        pipeline_node: PipelineNode,  # 待编译为持久化定义的流水线节点。
        *,
        depends_on: tuple[str, ...],  # 编译后步骤的直接依赖步骤 ID。
    ) -> WorkflowStep:
        """将 ``PipelineNode`` 的目标编译为持久化 ``WorkflowStep``。

        ``_append_stage`` 在已解析依赖后调用本方法。它依据 ``SkillRef``、
        ``SubworkflowCallDefinition`` 或 ``DispatchDefinition`` 选择对应的
        ``WorkflowStepKind``；
        ``build`` 随后将生成的步骤汇总进 ``TaskDefinition``，供工作流执行器使用。
        """

        target = pipeline_node.target
        if isinstance(target, SkillRef):
            return WorkflowStep(
                id=pipeline_node.id,
                kind=WorkflowStepKind.SKILL,
                skill=target.name,
                skill_version=target.version,
                depends_on=depends_on,
                description=pipeline_node.description,
                allow_skip=pipeline_node.allow_skip,
                allow_request_input=pipeline_node.allow_request_input,
                agent_mode=pipeline_node.agent_mode or StepAgentMode.REQUIRED,
                convergence=pipeline_node.convergence,
            )
        if isinstance(target, SubworkflowCallDefinition):
            return WorkflowStep(
                id=pipeline_node.id,
                kind=WorkflowStepKind.SUBWORKFLOW,
                subworkflow=target,
                depends_on=depends_on,
                description=pipeline_node.description,
                allow_skip=pipeline_node.allow_skip,
                agent_mode=None,
                convergence=pipeline_node.convergence,
            )
        return WorkflowStep(
            id=pipeline_node.id,
            kind=WorkflowStepKind.DISPATCH,
            dispatch=target,
            depends_on=depends_on,
            description=pipeline_node.description,
            allow_skip=pipeline_node.allow_skip,
            agent_mode=None,
            convergence=pipeline_node.convergence,
        )


def workflow(
    name: str,  # 工作流的稳定名称。
    *,
    workflow_namespace: str,  # Workflow 定义所在的注册命名空间。
    version: str = "1",  # 工作流定义的精确版本号。
    description: str = "",  # 任务总体说明；仅编译为 TaskDefinition.description，不自动进入 Agent system prompt 或 Tool schema。
    requires_subject: bool = False,  # 是否要求任务在创建时具有公共 subject_id；领域文档存在性仍由具体服务检查。
    agent: WorkflowAgentDefinition,  # 执行该工作流的 Agent 配置。
    input_model: type[
        BaseModel
    ],  # 工作流输入的 Pydantic Model；定义会保留类并在运行时校验。
    convergence: ConvergencePolicy
    | None = None,  # 可选 Workflow Convergence；非空时必须同时声明 result_step_id/result_model。
    result_step_id: str | None = None,  # 唯一正式结果来源，必须是终点 Node。
    result_model: type[BaseModel] | None = None,  # 正式结果的 Pydantic Model。
    loop_budget: LoopBudget
    | None = None,  # 根任务共享 Loop 预算；None 使用默认 64 iteration 上限。
) -> WorkflowPipeline:
    """创建声明式工作流流水线的便捷入口。

    本函数仅封装 ``WorkflowPipeline`` 构造；调用方随后使用其 ``step``、``parallel``、
    ``serial``、``fan_out``、``subworkflow`` 或 ``dispatch`` 描述拓扑，并以 ``build`` 取得
    可注册和执行的 ``TaskDefinition``。``workflow_namespace`` 会成为定义精确键的一部分，
    使公共与垂直领域可以拥有互不冲突的名称空间；它不会自动成为运行实例的
    ``task_domain``。``description`` 仅描述整个任务并保存到
    ``TaskDefinition.description``；它不像 ``SkillDefinition.description`` 一样进入
    LLM Tool schema，也不像节点 ``description`` 一样进入某次执行的 ``active_step``。
    若要设置工作流级 LLM 指令，请使用 ``agent.system_prompt``。``input_model`` 会成为
    ``TaskDefinition.input_model``，并统一校验根任务、交互补丁和 subworkflow handoff；
    它不是只供文档展示的类型提示。
    """

    return WorkflowPipeline(
        name,
        workflow_namespace=workflow_namespace,
        version=version,
        description=description,
        requires_subject=requires_subject,
        agent=agent,
        input_model=input_model,
        convergence=convergence,
        result_step_id=result_step_id,
        result_model=result_model,
        loop_budget=loop_budget,
    )


def _coerce_target(
    value: WorkflowTargetReference,  # 待标准化为显式工作流目标的引用。
) -> WorkflowTarget:
    """将字符串快捷写法标准化为显式工作流目标。

    ``node`` 和 ``dispatch_candidate`` 均调用本函数：已有的 ``SkillRef``、
    ``SubworkflowCallDefinition`` 或 ``DispatchDefinition`` 会原样保留，字符串则转换为
    默认版本的 ``SkillRef``。裸 ``SubworkflowRef`` 不再属于合法调用目标，因为它缺少
    必填 handoff 策略。
    """
    return (
        value
        if isinstance(
            value,
            (SkillRef, SubworkflowCallDefinition, DispatchDefinition),
        )
        else SkillRef(name=value)
    )


def _default_stage_id(
    stage: str,  # 所属阶段名称。
    alias: str,  # 关键字快捷声明中使用的节点别名。
) -> str:
    """从阶段名和关键字别名生成默认的稳定步骤 ID。

    ``parallel`` 和 ``serial`` 在调用方以 ``**targets`` 快捷声明节点且未提供 ``id_for``
    时使用本函数；生成的 ID 会交给 ``node``，并由 ``_append_stage`` 登记为 DAG 步骤。
    """
    return f"{stage}-{alias.replace('_', '-')}"


def _as_references(
    after: str | Iterable[str] | None,  # 单个或多个步骤/阶段依赖引用。
) -> tuple[str, ...]:
    """把可选的单个或多个依赖引用统一为元组。

    仅由 ``_resolve_dependencies`` 调用，后者再根据 ``_stages`` 和 ``_step_ids`` 解析
    每个引用；将字符串单独处理可避免把其字符逐一误认为依赖名称。
    """
    if after is None:
        return ()
    if isinstance(after, str):
        return (after,)
    return tuple(after)
