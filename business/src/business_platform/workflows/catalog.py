"""在应用启动期装配彼此隔离的工作流 Agent、Tool scope 与执行引擎。

本模块把“定义一个任务”和“让任务可以运行”分成明确的几层：

* ``bind_skill`` / ``bind_router``：把声明信息和对应的 Python 可调用对象配对；
* ``task_registration``：把一张 ``TaskDefinition`` 与它专属的绑定打包为静态注册项；
* ``WorkflowCatalog``：校验多个注册项，为每个工作流分别创建 ``WorkflowAgent``、
  ``WorkflowToolScope`` 和 Router Rule 表，最后创建 ``WorkflowEngine``。

目录不是持久化注册中心，也不允许用户或模型在运行中临时加入任务或替换 Handler。
``TaskRepository`` 保存任务实例状态，``WorkflowEngine`` 负责 DAG 调度，``WorkflowAgent``
负责每个步骤的 LLM 预处理；三者分工明确，避免模型调用、持久化和业务代码彼此耦合。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Self

from business_platform.workflows.agent import (
    WorkflowAgent,
    WorkflowAgentRegistry,
    WorkflowModelFactory,
    WorkflowToolScope,
)
from business_platform.workflows.effects import ExternalEffectLedger
from business_platform.workflows.engine import WorkflowEngine
from business_platform.workflows.execution import (
    ExecutionPolicy,
    WorkflowStepExecutor,
)
from business_platform.workflows.models import (
    SideEffectLevel,
    SkillDefinition,
    TaskDefinition,
    WorkflowStepKind,
)
from business_platform.workflows.registry import (
    RouterRule,
    RouterRuleRegistry,
    SkillHandler,
    SkillRegistry,
)
from business_platform.workflows.repository import TaskFocusRepository, TaskRepository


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


@dataclass(frozen=True, slots=True)
class RouterBinding:
    """将 Router Rule 名称与当前工作流可执行的 Python Rule 配对。

    工作流定义只记录 Rule 名称；目录装配时将本绑定放入该工作流自己的
    ``RouterRuleRegistry``。Rule 不能引用其它工作流的 Handler，只能在 Router 已声明
    的候选集合中筛选或推荐。
    """

    name: str
    rule: RouterRule

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("router binding name must not be empty")


@dataclass(frozen=True, slots=True)
class TaskRegistration:
    """一个工作流模块交给应用装配层的完整、局部能力声明。

    ``definition`` 描述版本化 DAG 与 Agent 配置；``skills`` 和 ``routers`` 则声明该 DAG
    唯一可见的 Python 能力。创建注册项不会执行、持久化或注册任何内容；只有交给
    ``WorkflowCatalog`` 后，它们才会组成一个独立 ``WorkflowToolScope``。

    同名 Skill 即使版本相同，也不能借由其它 ``TaskRegistration`` 隐式共享。需要复用时，
    调用方必须在两个注册项中显式绑定各自认可的实现。这是父子 workflow 和并列
    workflow 的 Tool 隔离边界；若省略这一限制，任何定义都可能意外解析全局 Handler。
    """

    definition: TaskDefinition
    skills: tuple[SkillBinding, ...]
    routers: tuple[RouterBinding, ...] = ()

    def __post_init__(self) -> None:
        skill_keys = [binding.definition.key for binding in self.skills]
        if len(skill_keys) != len(set(skill_keys)):
            raise ValueError(
                f"task registration has duplicate skill bindings: {self.definition.key}"
            )
        router_names = [binding.name for binding in self.routers]
        if len(router_names) != len(set(router_names)):
            raise ValueError(
                f"task registration has duplicate router bindings: {self.definition.key}"
            )


def bind_skill(definition: SkillDefinition, handler: SkillHandler) -> SkillBinding:
    """创建一个可放入 ``task_registration`` 的局部 Skill 绑定。

    它只负责将携带 ``input_model`` 的版本化契约和 Python Handler 配成一对。LLM Tool
    JSON Schema 的生成、Pydantic 运行时校验与可信上下文注入均由后续
    ``WorkflowAgent`` 和 ``WorkflowEngine`` 负责；这里不接受额外 Schema 参数，因此
    不会产生与 ``SkillDefinition.input_model`` 冲突的第二份输入定义。
    """

    return SkillBinding(definition=definition, handler=handler)


def bind_router(name: str, rule: RouterRule) -> RouterBinding:
    """创建一个可放入 ``task_registration`` 的局部 Router Rule 绑定。"""

    return RouterBinding(name=name, rule=rule)


def task_registration(
    definition: TaskDefinition,
    *skills: SkillBinding,
    routers: Iterable[RouterBinding] = (),
) -> TaskRegistration:
    """用紧凑的声明式写法创建一个工作流注册项。

    领域模块通常导出本函数的返回值：DAG、LLM Agent 配置和该工作流唯一可见的 Skill/
    Router 绑定都集中在一个地方，应用启动时无需再手工拼接全局注册表。
    """

    return TaskRegistration(
        definition=definition, skills=skills, routers=tuple(routers)
    )


class WorkflowCatalog:
    """应用启动期的工作流装配器，负责建立每个 Workflow 独立的 Agent scope。

    Catalog 收集多个 ``TaskRegistration``，但不会把它们的 Skills 合并进一张全局表。
    ``create_engine`` 会为每个注册项创建独立的 ``SkillRegistry``、``RouterRuleRegistry``、
    ``WorkflowToolScope`` 和 ``WorkflowAgent``，再以定义键交给同一个 Engine 调度。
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

        ``model_factory`` 会为每张 ``TaskDefinition`` 创建一个独立的逻辑 LLM 实例。物理
        provider 连接可以由宿主复用，但每个 ``WorkflowAgent`` 都绑定自己的 Prompt、任务
        消息历史和局部 Tool schema。``namespace_dependencies`` 会随定义一起交给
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
        for registration in self._registrations:
            skills = SkillRegistry()
            for binding in registration.skills:
                skills.register(binding.definition, binding.handler)
            routers = RouterRuleRegistry()
            for binding in registration.routers:
                routers.register(binding.name, binding.rule)
            scope = WorkflowToolScope(
                definition=registration.definition,
                skills=skills,
                routers=routers,
            )
            agents.register(
                WorkflowAgent(
                    definition=registration.definition,
                    model=model_factory(registration.definition.agent),
                    scope=scope,
                )
            )

        self._sealed = True
        return WorkflowEngine(
            definitions=[
                registration.definition for registration in self._registrations
            ],
            agents=agents,
            repository=repository,
            focus_repository=focus_repository,
            effect_ledger=effect_ledger,
            namespace_dependencies=self._namespace_dependencies,
            execution_policy=execution_policy,
            executor=executor,
        )

    def _validate_references(self) -> None:
        """验证每张 DAG 只引用自身注册项中声明的 Skill 和 Router Rule。

        跨定义的子工作流存在性和循环由 ``WorkflowEngine`` 的 ``DefinitionRegistry`` 校验；
        这里刻意只检查当前注册项的局部 Tool scope，防止“其它 workflow 恰好注册过”成为
        当前步骤可执行的理由。
        """

        missing: list[str] = []
        unsafe_feedback_regions: list[str] = []
        for registration in self._registrations:
            definition = registration.definition
            skill_keys = {binding.definition.key for binding in registration.skills}
            skills_by_key = {
                binding.definition.key: binding.definition
                for binding in registration.skills
            }
            router_names = {binding.name for binding in registration.routers}
            for step in definition.steps:
                if step.kind is WorkflowStepKind.SKILL:
                    if (step.skill, step.skill_version) not in skill_keys:
                        missing.append(
                            f"{definition.name}@{definition.version}:{step.id} -> {step.skill}@{step.skill_version}"
                        )
                elif step.kind is WorkflowStepKind.ROUTER and step.router is not None:
                    if (
                        step.router.rule is not None
                        and step.router.rule not in router_names
                    ):
                        missing.append(
                            f"{definition.name}@{definition.version}:{step.id} -> router:{step.router.rule}"
                        )
                    for candidate in step.router.candidates:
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
            # Review revise 会把反馈区间恢复为 PENDING 并重新执行。该区间只能包含
            # 纯计算或只读 Skill；WRITE/IRREVERSIBLE Skill 即使有幂等键，也可能已经
            # 改变真实业务状态，不能通过清空 StepExecution 假装从未发生。Subworkflow
            # 还拥有独立持久化生命周期，也不能被父任务的反馈边回收。
            for source_step in definition.steps:
                if source_step.review_policy is None:
                    continue
                for replay_step_id in definition.feedback_region_step_ids(
                    source_step.id
                ):
                    replay_step = next(
                        step
                        for step in definition.steps
                        if step.id == replay_step_id
                    )
                    if replay_step.kind is WorkflowStepKind.SUBWORKFLOW:
                        unsafe_feedback_regions.append(
                            f"{definition.name}@{definition.version}:"
                            f"{source_step.id} replays subworkflow {replay_step.id}"
                        )
                        continue
                    replay_skill_keys: list[tuple[str, str]] = []
                    if replay_step.kind is WorkflowStepKind.SKILL:
                        replay_skill_keys.append(
                            (
                                replay_step.skill or "",
                                replay_step.skill_version,
                            )
                        )
                    elif replay_step.router is not None:
                        for candidate in replay_step.router.candidates:
                            if candidate.subworkflow is not None:
                                unsafe_feedback_regions.append(
                                    f"{definition.name}@{definition.version}:"
                                    f"{source_step.id} replays router "
                                    f"{replay_step.id} with subworkflow candidate "
                                    f"{candidate.id}"
                                )
                            elif candidate.skill is not None:
                                replay_skill_keys.append(
                                    (candidate.skill, candidate.skill_version)
                                )
                    for skill_key in replay_skill_keys:
                        skill_definition = skills_by_key.get(skill_key)
                        # 缺失绑定会在下面使用现有 missing 错误统一报告；这里不能因为
                        # 查不到元数据就猜测其副作用等级。
                        if skill_definition is None:
                            continue
                        if skill_definition.side_effect in {
                            SideEffectLevel.WRITE,
                            SideEffectLevel.IRREVERSIBLE,
                        }:
                            unsafe_feedback_regions.append(
                                f"{definition.name}@{definition.version}:"
                                f"{source_step.id} replays {replay_step.id} -> "
                                f"{skill_definition.name}@"
                                f"{skill_definition.version} "
                                f"({skill_definition.side_effect.value})"
                            )
        if missing:
            raise ValueError(
                "workflow registration has unresolved local references: "
                + ", ".join(missing)
            )
        if unsafe_feedback_regions:
            raise ValueError(
                "workflow review feedback region contains a non-replayable step: "
                + ", ".join(unsafe_feedback_regions)
            )
