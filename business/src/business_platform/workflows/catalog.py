"""在应用启动期装配彼此隔离的工作流 Agent、Tool scope 与执行引擎。

本模块把“定义一个任务”和“让任务可以运行”分成明确的几层：

* ``bind_skill`` / ``bind_dispatch`` / ``bind_subworkflow_input_mapper`` /
  ``bind_evaluator``：把声明信息和对应实现配对；
* ``task_registration``：把一张 ``TaskDefinition`` 与它专属的绑定打包为静态注册项；
* ``WorkflowCatalog``：校验多个注册项，为每个工作流分别创建 ``WorkflowAgent``、
  ``WorkflowToolScope``、Dispatch Rule 表、Subworkflow Mapper 表和 Evaluator Registry，最后创建
  ``WorkflowEngine``。

目录不是持久化注册中心，也不允许用户或模型在运行中临时加入任务或替换 Handler。
``TaskRepository`` 保存任务实例状态，``WorkflowEngine`` 负责 DAG 调度，``WorkflowAgent``
负责每个步骤的 LLM 预处理；三者分工明确，避免模型调用、持久化和业务代码彼此耦合。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Self

from pydantic import BaseModel

from business_platform.workflows.agent import (
    WorkflowAgent,
    WorkflowAgentRegistry,
    WorkflowModelFactory,
    WorkflowToolScope,
)
from business_platform.workflows.effects import ExternalEffectLedger
from business_platform.workflows.engine import WorkflowEngine
from business_platform.workflows.evaluation import (
    ExternalRequestBuilder,
    HumanPromptBuilder,
    RuleEvaluatorHandler,
)
from business_platform.workflows.execution import (
    ExecutionPolicy,
    WorkflowStepExecutor,
)
from business_platform.workflows.models import (
    EvaluatorDefinition,
    EvaluatorKind,
    SideEffectLevel,
    SkillDefinition,
    SubworkflowHandoffMode,
    TaskDefinition,
    WorkflowAgentDefinition,
    WorkflowStepKind,
)
from business_platform.workflows.registry import (
    DispatchRule,
    DispatchRuleRegistry,
    EvaluatorRegistry,
    EvaluatorRegistryCollection,
    SkillHandler,
    SkillRegistry,
    SubworkflowInputMapper,
    SubworkflowInputMapperRegistry,
    WorkflowModelContextProjector,
    WorkflowModelContextProjectorRegistry,
)
from business_platform.workflows.repository import TaskFocusRepository, TaskRepository

# `insurance_coverage_review` 已经没有产品 Tool 配置入口，用户要求把它作为只读历史模块，
# 不再为新的公共合同做常规改造。这里的精确例外同时跳过新增的模型输入
# Schema 和 ``output_model`` 审计；它只服务于保留历史代码，不会让任何新 Workflow
# 省略输入、输出合同，也不会把该模块重新暴露为 Lead Tool。
_RETIRED_OUTPUT_CONTRACT_EXEMPTION = (
    "insurance",
    "insurance-coverage-review",
)


@dataclass(frozen=True, slots=True)
class SkillBinding:
    """一个业务 Skill 的声明与实际执行函数。

    ``SkillDefinition`` 说明名称、版本、副作用和 ``input_model``；``handler`` 才是
    实际接收 ``SkillExecutionContext`` 的 Python 函数。Pydantic Model 类属于 Definition
    的版本化进程内契约，``SkillBinding`` 不复制第二份 Schema 或 Validator，从而避免
    Definition、Binding 与 Handler 各自维护不一致的输入规则。

    ``bind_skill`` 只创建数据绑定，不会把 Handler 暴露给 LLM；只有
    ``WorkflowCatalog`` 创建的 ``WorkflowAgent`` 才会把当前工作流自己的 Model 投影为
    受控 Tool schema，并在执行 Handler 前使用原始 Model 做运行时校验。若没有这一层
    分离，模型拿到 Tool schema 的同时也可能绕过 Engine 直接调用 Python 函数。
    """

    definition: SkillDefinition
    handler: SkillHandler
    # 这两个字段共同声明“模型看见什么”。``model_context_model`` 是可审计的封闭结果
    # 合同，``model_context_projector`` 则从公共只读 source 确定性生成该结果。它们不会
    # 改变 Handler 的完整输入；没有绑定的旧 Skill 暂时沿用原始模型输入，便于按业务
    # Workflow 分批迁移。开始迁移的 Skill 必须同时提供两者，绝不允许只写 projector
    # 却没有 Schema，或只有 Schema 却在运行时临时拼字典。
    model_context_model: type[BaseModel] | None = None
    model_context_projector: WorkflowModelContextProjector | None = None

    def __post_init__(self) -> None:
        has_model = self.model_context_model is not None
        has_projector = self.model_context_projector is not None
        if has_model != has_projector:
            raise ValueError(
                "skill model context projection requires both model and projector: "
                f"{self.definition.key}"
            )


@dataclass(frozen=True, slots=True)
class DispatchBinding:
    """将 Dispatch Rule 名称与当前工作流可执行的 Python Rule 配对。

    工作流定义只记录 Rule 名称；目录装配时将本绑定放入该工作流自己的
    ``DispatchRuleRegistry``。Rule 不能引用其它工作流的 Handler，只能在 Dispatch
    已声明的候选集合中筛选或推荐。没有本绑定，Definition 里的字符串名称无法安全地
    解析到当前 Workflow 局部实现，只能退化成容易串用的全局函数表。
    """

    name: str
    rule: DispatchRule

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("dispatch binding name must not be empty")


@dataclass(frozen=True, slots=True)
class SubworkflowInputMapperBinding:
    """将 handoff ``mapper_name`` 与父 Workflow 局部 Python Mapper 配对。

    ``SubworkflowCallDefinition`` 是静态调用边，只保存稳定名称，不能序列化 Python
    callable。本绑定在 Catalog 装配期补上实际实现，并且只进入当前
    ``TaskRegistration`` 的 ``SubworkflowInputMapperRegistry``。如果没有这层显式绑定，
    Runtime 只能使用全局函数表或在执行时动态导入，都会让同名 Mapper 跨 Workflow
    串用，也无法在启动时发现 Definition 写了一个不存在的名称。
    """

    name: str
    mapper: SubworkflowInputMapper

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("subworkflow input mapper binding name must not be empty")


@dataclass(frozen=True, slots=True)
class EvaluatorBinding:
    """一个 Workflow 局部可见的 Evaluator Definition 与实现绑定。

    Rule、Human 和 External 分别绑定自己的 Python callable；AI 的模型由 Catalog 使用
    宿主 ``WorkflowModelFactory`` 创建；Composite 只保存静态子引用，不绑定 callable。
    ``EvaluatorBinding`` 的作用是让领域模块明确声明当前 Workflow 可以使用哪些评价
    能力。若省略这层而直接使用全局 Registry，同名 Evaluator 可能跨 Workflow 被误用，
    Human Prompt、规则和外部请求边界也无法在启动期审查。
    """

    definition: EvaluatorDefinition
    rule_handler: RuleEvaluatorHandler | None = None
    human_prompt_builder: HumanPromptBuilder | None = None
    external_request_builder: ExternalRequestBuilder | None = None

    def __post_init__(self) -> None:
        """保证 Definition 的 ``kind`` 与唯一实现槽严格一致。"""

        rule = self.rule_handler is not None
        human = self.human_prompt_builder is not None
        external = self.external_request_builder is not None
        if self.definition.kind is EvaluatorKind.RULE and (
            not rule or human or external
        ):
            raise ValueError("rule evaluator binding requires only rule_handler")
        if self.definition.kind is EvaluatorKind.HUMAN and (
            rule or not human or external
        ):
            raise ValueError(
                "human evaluator binding requires only human_prompt_builder"
            )
        if self.definition.kind is EvaluatorKind.EXTERNAL and (
            rule or human or not external
        ):
            raise ValueError(
                "external evaluator binding requires only external_request_builder"
            )
        if self.definition.kind in {EvaluatorKind.AI, EvaluatorKind.COMPOSITE} and (
            rule or human or external
        ):
            raise ValueError(
                "ai and composite evaluator bindings must not bind Python callables"
            )


@dataclass(frozen=True, slots=True)
class TaskRegistration:
    """一个工作流模块交给应用装配层的完整、局部能力声明。

    ``definition`` 描述版本化 DAG 与 Agent 配置；``skills``、``dispatches``、
    ``subworkflow_mappers`` 和 ``evaluators`` 则声明该 DAG 唯一可见的 Python/AI 能力。
    创建注册项不会执行、持久化或注册任何内容；只有交给 ``WorkflowCatalog`` 后，它们
    才会组成独立 Tool scope 和 Evaluator Registry。

    同名 Skill 或 Evaluator 即使版本相同，也不能借由其它 ``TaskRegistration`` 隐式
    共享。需要复用时，调用方必须在两个注册项中显式绑定各自认可的实现。这是父子
    Workflow 和并列 Workflow 的能力隔离边界；若省略这一限制，任何定义都可能意外
    解析全局 Handler、规则或 Human Prompt。
    """

    definition: TaskDefinition
    skills: tuple[SkillBinding, ...]
    dispatches: tuple[DispatchBinding, ...] = ()
    subworkflow_mappers: tuple[SubworkflowInputMapperBinding, ...] = ()
    evaluators: tuple[EvaluatorBinding, ...] = ()

    def __post_init__(self) -> None:
        skill_keys = [binding.definition.key for binding in self.skills]
        if len(skill_keys) != len(set(skill_keys)):
            raise ValueError(
                f"task registration has duplicate skill bindings: {self.definition.key}"
            )
        dispatch_names = [binding.name for binding in self.dispatches]
        if len(dispatch_names) != len(set(dispatch_names)):
            raise ValueError(
                "task registration has duplicate dispatch bindings: "
                f"{self.definition.key}"
            )
        mapper_names = [binding.name for binding in self.subworkflow_mappers]
        if len(mapper_names) != len(set(mapper_names)):
            raise ValueError(
                "task registration has duplicate subworkflow input mapper bindings: "
                f"{self.definition.key}"
            )
        evaluator_keys = [binding.definition.key for binding in self.evaluators]
        if len(evaluator_keys) != len(set(evaluator_keys)):
            raise ValueError(
                "task registration has duplicate evaluator bindings: "
                f"{self.definition.key}"
            )


def bind_skill(
    definition: SkillDefinition,
    handler: SkillHandler,
    *,
    model_context_model: type[BaseModel] | None = None,
    model_context_projector: WorkflowModelContextProjector | None = None,
) -> SkillBinding:
    """创建一个可放入 ``task_registration`` 的局部 Skill 绑定。

    它只负责将携带 ``input_model`` 的版本化契约和 Python Handler 配成一对。LLM Tool
    JSON Schema 的生成、Pydantic 运行时校验与可信上下文注入均由后续
    ``WorkflowAgent`` 和 ``WorkflowEngine`` 负责。可选 ``model_context_model`` 只描述
    模型读取的 ``node_context``，不是 Tool 入参 Schema，也不能替代
    ``SkillDefinition.input_model``；两份合同分工明确，不会形成两套可执行参数定义。
    """

    return SkillBinding(
        definition=definition,
        handler=handler,
        model_context_model=model_context_model,
        model_context_projector=model_context_projector,
    )


def bind_dispatch(name: str, rule: DispatchRule) -> DispatchBinding:
    """创建一个可放入 ``task_registration`` 的局部 Dispatch Rule 绑定。"""

    return DispatchBinding(name=name, rule=rule)


def bind_subworkflow_input_mapper(
    name: str,
    mapper: SubworkflowInputMapper,
) -> SubworkflowInputMapperBinding:
    """创建一个父 Workflow 局部可见的确定性 handoff Mapper 绑定。

    该函数只负责声明名称与 callable 的对应关系，不会执行 Mapper，也不会提前猜测 child
    定义。Catalog 会确认每条 ``MAPPER`` 调用边都能解析这个名称；Engine 执行时还会用
    调用边固定的 child ``TaskDefinition.input_model`` 校验最终 ``child_input``。
    """

    return SubworkflowInputMapperBinding(name=name, mapper=mapper)


def bind_evaluator(
    definition: EvaluatorDefinition,
    *,
    rule_handler: RuleEvaluatorHandler | None = None,
    human_prompt_builder: HumanPromptBuilder | None = None,
    external_request_builder: ExternalRequestBuilder | None = None,
) -> EvaluatorBinding:
    """创建一个 Workflow 局部 Evaluator 绑定。

    调用方只填写与 ``EvaluatorDefinition.kind`` 对应的实现参数。AI 不在这里直接接收
    ``BaseChatModel``，否则领域模块会依赖宿主模型配置；Catalog 稍后把 Definition 映射成
    ``WorkflowAgentDefinition`` 并通过同一个 ``WorkflowModelFactory`` 创建模型。
    """

    return EvaluatorBinding(
        definition=definition,
        rule_handler=rule_handler,
        human_prompt_builder=human_prompt_builder,
        external_request_builder=external_request_builder,
    )


def task_registration(
    definition: TaskDefinition,
    *skills: SkillBinding,
    dispatches: Iterable[DispatchBinding] = (),
    subworkflow_mappers: Iterable[SubworkflowInputMapperBinding] = (),
    evaluators: Iterable[EvaluatorBinding] = (),
) -> TaskRegistration:
    """用紧凑的声明式写法创建一个工作流注册项。

    领域模块通常导出本函数的返回值：DAG、LLM Agent 配置和该工作流唯一可见的 Skill/
    Dispatch 绑定都集中在一个地方，应用启动时无需再手工拼接全局注册表。
    """

    return TaskRegistration(
        definition=definition,
        skills=skills,
        dispatches=tuple(dispatches),
        subworkflow_mappers=tuple(subworkflow_mappers),
        evaluators=tuple(evaluators),
    )


class WorkflowCatalog:
    """应用启动期的工作流装配器，负责建立每个 Workflow 独立的 Agent scope。

    Catalog 收集多个 ``TaskRegistration``，但不会把它们的 Skills 合并进一张全局表。
    ``create_engine`` 会为每个注册项创建独立的 ``SkillRegistry``、``DispatchRuleRegistry``、
    ``SubworkflowInputMapperRegistry``、``EvaluatorRegistry``、``WorkflowToolScope`` 和
    ``WorkflowAgent``，再以定义键交给同一个 Engine 调度。
    因此子任务能在同一任务树和同一 Repository 中被推进，却不会看到父任务的 Tools。

    首次创建引擎后目录会冻结。冻结保证同一 Catalog 创建的 Engine 都采用一致的定义、
    Prompt 版本和能力边界；目录自身不保存 ``TaskInstance``，也不负责并发控制或模型
    调用，后两者分别由 Engine 与 Agent/Executor 承担。
    """

    def __init__(
        self,
        registrations: Iterable[TaskRegistration] = (),
        *,
        namespace_dependencies: Mapping[str, Iterable[str]] | None = None,
    ) -> None:
        """收集局部能力注册项，并冻结显式 Workflow 命名空间依赖策略。

        ``namespace_dependencies`` 只描述允许的调用方向，例如
        ``{"insurance": {"common"}}``。相同 ``workflow_namespace`` 内的引用始终允许；
        不同命名空间之间没有声明就会在 ``create_engine`` 阶段失败。将该策略放在
        ``WorkflowCatalog`` 而不是领域 Handler 中，可以让错误在应用启动时暴露，并
        防止公共 Workflow 在运行中反向依赖具体垂直领域。
        """

        self._registrations: list[TaskRegistration] = []
        self._registration_keys: set[tuple[str, str, str]] = set()
        self._namespace_dependencies = {
            namespace: frozenset(dependencies)
            for namespace, dependencies in (namespace_dependencies or {}).items()
        }
        self._sealed = False
        for registration in registrations:
            self.register(registration)

    def register(self, registration: TaskRegistration) -> Self:
        """加入一个工作流注册项，并拒绝同名同版本的定义覆盖。"""

        if self._sealed:
            raise RuntimeError(
                "workflow catalog is sealed after an engine has been created"
            )
        if registration.definition.key in self._registration_keys:
            raise ValueError(
                f"task definition already registered: {registration.definition.key}"
            )
        self._registrations.append(registration)
        self._registration_keys.add(registration.definition.key)
        return self

    def create_engine(
        self,
        repository: TaskRepository,
        *,
        model_factory: WorkflowModelFactory,
        focus_repository: TaskFocusRepository | None = None,
        effect_ledger: ExternalEffectLedger | None = None,
        execution_policy: ExecutionPolicy | None = None,
        executor: WorkflowStepExecutor | None = None,
    ) -> WorkflowEngine:
        """校验局部引用、创建每个工作流自己的 Agent，并返回可复用 Engine。

        ``model_factory`` 会为每张 ``TaskDefinition`` 的 ``WorkflowAgent`` 和每个 AI
        Evaluator 创建独立的逻辑 LLM 实例。物理 provider 连接可以由宿主复用，但
        ``WorkflowAgent`` 只绑定步骤 Tool，``AIEvaluator`` 只绑定一个评价 Tool，两者不会
        互相看到能力。``namespace_dependencies`` 会随定义一起交给
        ``DefinitionRegistry``，使跨命名空间 Subworkflow 在 Engine 可处理请求前完成
        存在性、调用方向和环校验。若调用方只创建共享模型/注册表而不经过本方法，父子
        workflow 的能力隔离将无法得到保证。

        因此，父 Workflow 与 Subworkflow 不共享同一个逻辑 ``WorkflowAgent``：每张定义
        都得到独立的 Agent、``WorkflowToolScope`` 和 ``TaskInstance.agent_messages``。
        子任务仅通过受 schema 约束的 handoff 接收父任务显式交接的数据，不能读取父
        Agent 的消息历史或其它 Tools。``model_factory`` 可以返回复用同一 provider
        连接的模型客户端；这不会改变上述 Agent、历史记录和 Tool scope 的隔离边界。
        """

        self._validate_references()
        agents = WorkflowAgentRegistry()
        evaluator_registries = EvaluatorRegistryCollection()
        for registration in self._registrations:
            skills = SkillRegistry()
            model_context_projectors = WorkflowModelContextProjectorRegistry()
            for binding in registration.skills:
                skills.register(binding.definition, binding.handler)
                if binding.model_context_model is not None:
                    assert binding.model_context_projector is not None
                    model_context_projectors.register(
                        binding.definition,
                        model_context_model=binding.model_context_model,
                        projector=binding.model_context_projector,
                    )
            dispatches = DispatchRuleRegistry()
            for binding in registration.dispatches:
                dispatches.register(binding.name, binding.rule)
            subworkflow_mappers = SubworkflowInputMapperRegistry()
            for binding in registration.subworkflow_mappers:
                subworkflow_mappers.register(binding.name, binding.mapper)
            scope = WorkflowToolScope(
                definition=registration.definition,
                skills=skills,
                dispatches=dispatches,
                subworkflow_mappers=subworkflow_mappers,
                model_context_projectors=model_context_projectors,
            )
            agents.register(
                WorkflowAgent(
                    definition=registration.definition,
                    model=model_factory(registration.definition.agent),
                    scope=scope,
                )
            )
            # Evaluator 与 Skill 一样按 Workflow 隔离。AI Definition 使用现有宿主
            # model_factory 创建独立逻辑模型，但不获得 Workflow Skill Tool scope；
            # AIEvaluator 随后只绑定自己的一个结构化评价 Tool。
            evaluators = EvaluatorRegistry(registration.definition.key)
            for binding in registration.evaluators:
                evaluator_model = None
                if binding.definition.kind is EvaluatorKind.AI:
                    assert binding.definition.system_prompt is not None
                    evaluator_model = model_factory(
                        WorkflowAgentDefinition(
                            model_name=binding.definition.model_name,
                            system_prompt=binding.definition.system_prompt,
                            prompt_version=binding.definition.prompt_version,
                            max_history_messages=0,
                            max_protocol_attempts=(
                                binding.definition.max_protocol_attempts
                            ),
                        )
                    )
                evaluators.register(
                    binding.definition,
                    rule_handler=binding.rule_handler,
                    human_prompt_builder=binding.human_prompt_builder,
                    external_request_builder=binding.external_request_builder,
                    model=evaluator_model,
                )
            evaluators.validate_references()
            evaluator_registries.register(evaluators)

        self._sealed = True
        return WorkflowEngine(
            definitions=[
                registration.definition for registration in self._registrations
            ],
            agents=agents,
            evaluators=evaluator_registries,
            repository=repository,
            focus_repository=focus_repository,
            effect_ledger=effect_ledger,
            namespace_dependencies=self._namespace_dependencies,
            execution_policy=execution_policy,
            executor=executor,
        )

    def _validate_references(self) -> None:
        """验证局部 Skill、Dispatch、Mapper、Evaluator 引用和外部操作上限。

        跨定义的子工作流存在性和循环由 ``WorkflowEngine`` 的 ``DefinitionRegistry`` 校验；
        这里刻意只允许当前注册项中的 Tool/Evaluator，防止“其它 Workflow 恰好注册过”
        成为当前步骤可执行或可评价的理由。SideEffectLevel 则需要递归查看 Subworkflow，
        因为外层 Loop 会重新执行它的整个内部流程。
        """

        missing: list[str] = []
        missing_output_contracts: list[str] = []
        invalid_model_contract_schemas: list[str] = []
        invalid_evaluator_references: list[str] = []
        registrations_by_key = {
            registration.definition.key: registration
            for registration in self._registrations
        }
        for registration in self._registrations:
            definition = registration.definition
            is_retired_output_contract_exemption = (
                definition.workflow_namespace,
                definition.name,
            ) == _RETIRED_OUTPUT_CONTRACT_EXEMPTION
            if not is_retired_output_contract_exemption:
                # ``TaskDefinition.input_model`` 既会接收根任务输入，也会作为父
                # ``WorkflowAgent`` 生成 Subworkflow ``child_input`` 时看到的合同；
                # 因此它和 Skill 输入一样，都必须在装配期排除 Any、裸 dict 和开放对象。
                invalid_model_contract_schemas.extend(
                    _audit_model_visible_schema(
                        definition.input_json_schema(),
                        contract=(
                            f"{definition.workflow_namespace}:{definition.name}@"
                            f"{definition.version} task input"
                        ),
                    )
                )
                if definition.result_model is not None:
                    invalid_model_contract_schemas.extend(
                        _audit_model_visible_schema(
                            definition.result_json_schema(),
                            contract=(
                                f"{definition.workflow_namespace}:{definition.name}@"
                                f"{definition.version} task result"
                            ),
                        )
                    )
                for binding in registration.skills:
                    if binding.definition.output_model is None:
                        missing_output_contracts.append(
                            f"{definition.workflow_namespace}:{definition.name}@"
                            f"{definition.version} -> {binding.definition.name}@"
                            f"{binding.definition.version}"
                        )
                    invalid_model_contract_schemas.extend(
                        _audit_model_visible_schema(
                            binding.definition.input_json_schema(),
                            contract=(
                                f"{definition.workflow_namespace}:{definition.name}@"
                                f"{definition.version} -> {binding.definition.name}@"
                                f"{binding.definition.version} input"
                            ),
                        )
                    )
                    if binding.model_context_model is not None:
                        # projector 的结果会直接成为模型可见 ``node_context``，所以必须
                        # 与 Tool 入参/返回一样在启动期拒绝 Any、开放对象和裸 dict。
                        # 完整 Task 快照仍用于 Handler 和审计，不受这项检查影响。
                        invalid_model_contract_schemas.extend(
                            _audit_model_visible_schema(
                                binding.model_context_model.model_json_schema(),
                                contract=(
                                    f"{definition.workflow_namespace}:"
                                    f"{definition.name}@{definition.version} -> "
                                    f"{binding.definition.name}@"
                                    f"{binding.definition.version} model context"
                                ),
                            )
                        )
                    if binding.definition.output_model is not None:
                        invalid_model_contract_schemas.extend(
                            _audit_model_visible_schema(
                                binding.definition.output_model.model_json_schema(),
                                contract=(
                                    f"{definition.workflow_namespace}:"
                                    f"{definition.name}@{definition.version} -> "
                                    f"{binding.definition.name}@"
                                    f"{binding.definition.version} output"
                                ),
                            )
                        )
            skill_keys = {binding.definition.key for binding in registration.skills}
            dispatch_names = {binding.name for binding in registration.dispatches}
            mapper_names = {
                binding.name for binding in registration.subworkflow_mappers
            }
            evaluators_by_key = {
                binding.definition.key: binding.definition
                for binding in registration.evaluators
            }
            for step in definition.steps:
                if step.kind is WorkflowStepKind.SKILL:
                    if (step.skill, step.skill_version) not in skill_keys:
                        missing.append(
                            f"{definition.name}@{definition.version}:{step.id} -> {step.skill}@{step.skill_version}"
                        )
                elif step.kind is WorkflowStepKind.SUBWORKFLOW:
                    assert step.subworkflow is not None
                    handoff = step.subworkflow.handoff
                    if (
                        handoff.mode is SubworkflowHandoffMode.MAPPER
                        and handoff.mapper_name not in mapper_names
                    ):
                        missing.append(
                            f"{definition.name}@{definition.version}:{step.id} -> "
                            f"subworkflow_mapper:{handoff.mapper_name}"
                        )
                elif (
                    step.kind is WorkflowStepKind.DISPATCH and step.dispatch is not None
                ):
                    if (
                        step.dispatch.rule_name is not None
                        and step.dispatch.rule_name not in dispatch_names
                    ):
                        missing.append(
                            f"{definition.name}@{definition.version}:{step.id} -> "
                            f"dispatch:{step.dispatch.rule_name}"
                        )
                    for candidate in step.dispatch.candidates:
                        if (
                            candidate.skill is not None
                            and (
                                candidate.skill,
                                candidate.skill_version,
                            )
                            not in skill_keys
                        ):
                            missing.append(
                                f"{definition.name}@{definition.version}:{step.id}:{candidate.id} -> {candidate.skill}@{candidate.skill_version}"
                            )
                        if candidate.subworkflow is not None:
                            handoff = candidate.subworkflow.handoff
                            if (
                                handoff.mode is SubworkflowHandoffMode.MAPPER
                                and handoff.mapper_name not in mapper_names
                            ):
                                missing.append(
                                    f"{definition.name}@{definition.version}:{step.id}:"
                                    f"{candidate.id} -> subworkflow_mapper:"
                                    f"{handoff.mapper_name}"
                                )
            policies = [
                ("workflow", definition.convergence),
                *[
                    (f"step:{step.id}", step.convergence)
                    for step in definition.steps
                    if step.convergence is not None
                ],
            ]
            for location, policy in policies:
                if policy is None:
                    continue
                main = evaluators_by_key.get(policy.evaluator.key)
                if main is None:
                    invalid_evaluator_references.append(
                        f"{definition.name}@{definition.version}:{location} -> "
                        f"{policy.evaluator.name}@{policy.evaluator.version}"
                    )
                escalation = policy.escalation_evaluator
                # Rule、AI、External 和 Composite 都可以按统一协议返回 NEEDS_HUMAN。
                # 即使 on_exhausted/on_evaluator_error 都没有选择转人工，主 Evaluator
                # 仍然可能动态要求人工裁决；若这里不强制升级入口，任务会执行到一半才
                # 因缺少 HumanEvaluator 失败。HumanEvaluator 自己就是人工入口，因此
                # 只有它可以在没有 escalation_evaluator 时独立使用。
                if (
                    main is not None
                    and main.kind is not EvaluatorKind.HUMAN
                    and escalation is None
                ):
                    invalid_evaluator_references.append(
                        f"{definition.name}@{definition.version}:{location} -> "
                        "non-human evaluator requires escalation_evaluator for "
                        "NEEDS_HUMAN"
                    )
                if escalation is not None:
                    escalation_definition = evaluators_by_key.get(escalation.key)
                    if escalation_definition is None:
                        invalid_evaluator_references.append(
                            f"{definition.name}@{definition.version}:{location} -> "
                            f"escalation:{escalation.name}@{escalation.version}"
                        )
                    elif escalation_definition.kind is not EvaluatorKind.HUMAN:
                        invalid_evaluator_references.append(
                            f"{definition.name}@{definition.version}:{location} -> "
                            f"escalation evaluator {escalation.name}@"
                            f"{escalation.version} is "
                            f"{escalation_definition.kind.value}, expected human"
                        )
            for binding in registration.evaluators:
                if binding.definition.kind is not EvaluatorKind.COMPOSITE:
                    continue
                for child in binding.definition.evaluators:
                    child_definition = evaluators_by_key.get(child.key)
                    if child_definition is None:
                        invalid_evaluator_references.append(
                            f"{definition.name}@{definition.version}:evaluator:"
                            f"{binding.definition.name}@{binding.definition.version} -> "
                            f"{child.name}@{child.version}"
                        )
                    elif child_definition.kind is EvaluatorKind.COMPOSITE:
                        # 第一版已明确禁止 Composite 直接嵌套 Composite。LoopExecution
                        # 只有一个整数 evaluator_cursor，若放开嵌套就必须另行设计游标
                        # 路径；这里在装配期拒绝，避免运行到内层 Human/External 等待时
                        # 才发现状态无法完整保存。
                        invalid_evaluator_references.append(
                            f"{definition.name}@{definition.version}:evaluator:"
                            f"{binding.definition.name}@{binding.definition.version} -> "
                            f"nested composite {child.name}@{child.version}"
                        )
        if missing:
            raise ValueError(
                "workflow registration has unresolved local references: "
                + ", ".join(missing)
            )
        if missing_output_contracts:
            raise ValueError(
                "maintained workflow skills require output_model: "
                + ", ".join(missing_output_contracts)
            )
        if invalid_model_contract_schemas:
            raise ValueError(
                "workflow model-visible contract schema audit failed: "
                + "; ".join(invalid_model_contract_schemas)
            )
        if invalid_evaluator_references:
            raise ValueError(
                "workflow registration has invalid evaluator references: "
                + ", ".join(invalid_evaluator_references)
            )
        self._validate_convergence_side_effects(registrations_by_key)

    @staticmethod
    def _validate_convergence_side_effects(
        registrations_by_key: Mapping[tuple[str, str, str], TaskRegistration],
    ) -> None:
        """递归检查每个 Loop 可能重复执行的最高 ``SideEffectLevel``。

        Workflow Loop 会重复整张 DAG，Node Loop 会重复当前 Skill、Dispatch 已选目标或整个
        Subworkflow。因此检查不能只看声明 Convergence 的那个表面节点：Dispatch 的全部静态
        候选和 Subworkflow 内部步骤也必须展开。嵌套 Loop 使用外层与内层中更严格的上限。

        该检查只执行用户确认的简单策略：Definition 作者可以通过
        ``max_side_effect_level`` 明确允许 WRITE/IRREVERSIBLE，并自行核对重复风险；框架不
        推断补偿、回滚或业务幂等性。
        """

        rank = {
            SideEffectLevel.NONE: 0,
            SideEffectLevel.READ: 1,
            SideEffectLevel.WRITE: 2,
            SideEffectLevel.IRREVERSIBLE: 3,
        }

        def stricter(
            left: SideEffectLevel | None,
            right: SideEffectLevel | None,
        ) -> SideEffectLevel | None:
            if left is None:
                return right
            if right is None:
                return left
            return left if rank[left] <= rank[right] else right

        violations: set[str] = set()

        def walk_definition(
            definition_key: tuple[str, str, str],
            *,
            inherited_limit: SideEffectLevel | None,
            path: tuple[str, ...],
            active_definitions: tuple[tuple[str, str, str], ...] = (),
        ) -> None:
            # Subworkflow 定义环由 DefinitionRegistry 提供专门错误。这里先截断同一路径
            # 中的重复 Definition，避免副作用检查在专门校验运行前无限递归。
            if definition_key in active_definitions:
                return
            registration = registrations_by_key.get(definition_key)
            # Subworkflow 引用不存在的错误由 DefinitionRegistry 给出完整调用路径。此处
            # 没有目标 Skill 元数据，不能猜测副作用等级。
            if registration is None:
                return
            next_active_definitions = (*active_definitions, definition_key)
            definition = registration.definition
            workflow_limit = stricter(
                inherited_limit,
                (
                    definition.convergence.max_side_effect_level
                    if definition.convergence is not None
                    else None
                ),
            )
            skills = {
                binding.definition.key: binding.definition
                for binding in registration.skills
            }
            for step in definition.steps:
                step_limit = stricter(
                    workflow_limit,
                    (
                        step.convergence.max_side_effect_level
                        if step.convergence is not None
                        else None
                    ),
                )
                step_path = (
                    *path,
                    f"{definition.workflow_namespace}:{definition.name}"
                    f"@{definition.version}:{step.id}",
                )

                def check_skill(skill_key: tuple[str, str], suffix: str = "") -> None:
                    if step_limit is None:
                        return
                    skill = skills.get(skill_key)
                    if skill is None:
                        return
                    if rank[skill.side_effect] > rank[step_limit]:
                        readable_path = (
                            " -> ".join((*step_path, suffix))
                            if suffix
                            else " -> ".join(step_path)
                        )
                        violations.add(
                            f"{readable_path} uses {skill.name}@{skill.version} "
                            f"({skill.side_effect.value}) above allowed "
                            f"{step_limit.value}"
                        )

                if step.kind is WorkflowStepKind.SKILL:
                    check_skill((step.skill or "", step.skill_version))
                elif step.kind is WorkflowStepKind.SUBWORKFLOW:
                    assert step.subworkflow is not None
                    walk_definition(
                        step.subworkflow.target.key,
                        inherited_limit=step_limit,
                        path=step_path,
                        active_definitions=next_active_definitions,
                    )
                elif step.dispatch is not None:
                    for candidate in step.dispatch.candidates:
                        if candidate.skill is not None:
                            check_skill(
                                (candidate.skill, candidate.skill_version),
                                f"candidate:{candidate.id}",
                            )
                        elif candidate.subworkflow is not None:
                            walk_definition(
                                candidate.subworkflow.target.key,
                                inherited_limit=step_limit,
                                path=(*step_path, f"candidate:{candidate.id}"),
                                active_definitions=next_active_definitions,
                            )

        for definition_key in registrations_by_key:
            walk_definition(definition_key, inherited_limit=None, path=())
        if violations:
            raise ValueError(
                "workflow convergence exceeds max_side_effect_level: "
                + ", ".join(sorted(violations))
            )


def _audit_model_visible_schema(
    schema: dict[str, Any],
    *,
    contract: str,
) -> list[str]:
    """递归检查 Workflow 模型需要生成或继续消费的合同 Schema。

    ``BaseModel`` 只能说明对象“可以被 Pydantic 校验”，不能保证模型生成或消费的结构
    足够明确。``Any`` 会投影为空 ``{}``，裸 ``dict`` 会投影为允许任意键值的 object，
    未设置 ``extra="forbid"`` 的普通对象也会默许未知字段。三者都会把本应由代码确定的
    协议边界推回给 LLM 或 Handler 猜测。

    Handler 输出仍由 ``output_model`` 在执行后校验，而且输出失败绝不会重放可能已经
    产生副作用的 Handler。启动期额外检查输出的原因是：成功结果会作为依赖快照进入后续
    ``WorkflowAgent``，因此任意字典和开放对象同样会破坏模型可见合同。
    """

    errors: list[str] = []

    def visit(value: Any, path: str) -> None:
        if isinstance(value, list):
            for index, item in enumerate(value):
                visit(item, f"{path}[{index}]")
            return
        if not isinstance(value, dict):
            return
        if not value:
            errors.append(f"{contract}{path} is an unconstrained Any schema")
            return
        if value.get("type") == "object":
            additional = value.get("additionalProperties")
            properties = value.get("properties")
            if isinstance(properties, dict):
                if additional is not False:
                    errors.append(
                        f"{contract}{path} object must set additionalProperties=false"
                    )
            elif additional in (None, True, {}):
                errors.append(f"{contract}{path} contains an unconstrained dict")
        for key, item in value.items():
            if key in {"title", "description", "default", "examples"}:
                continue
            if key in {"properties", "$defs", "patternProperties", "dependentSchemas"}:
                # 这里的 dict 是名称到 Schema 的索引容器，不是业务 Schema 本身。
                # 封闭的空参数模型会产生合法的 ``properties: {}``，不能把它误报为 Any。
                if isinstance(item, dict):
                    for name, child_schema in item.items():
                        visit(child_schema, f"{path}/{key}/{name}")
                continue
            if key == "discriminator":
                # discriminator.mapping 中保存的是分支到 ``$ref`` 的字符串索引。
                continue
            visit(item, f"{path}/{key}")

    if schema.get("type") != "object":
        errors.append(f"{contract} root must be a JSON object")
    visit(schema, "$")
    return errors
