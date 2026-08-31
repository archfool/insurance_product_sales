"""垂直服务与 ``ServiceCapability`` 的启动期装配目录。

``ServiceCatalog`` 与 ``WorkflowCatalog`` 作用相似，但职责层级不同：Workflow Catalog
验证 DAG、Node Skill 和 Evaluator；Service Catalog 验证一个垂直服务能选择哪些完整
Handler 或 Workflow。每个 ``ServiceRegistration`` 都携带自己的 Capability Handler、
availability 实现和路由规则，目录不会建立跨服务的全局 Tool 表。

Catalog 只保存静态 Python 绑定，不保存 ``ServiceInvocation``。首次由运行时使用后目录
会冻结，避免请求执行过程中替换 Handler 或改变 Tool Schema；运行状态统一交给
``ServiceRepository``。
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any, Protocol, Self

from pydantic import BaseModel

from business_platform.observability.json_logging import json_log
from business_platform.services.models import (
    CapabilityExecutorKind,
    CapabilityExposure,
    ServiceCapabilityDefinition,
    ServiceCapabilityExecutionResult,
    ServiceCapabilityRun,
    ServiceCapabilityTarget,
    ServiceCapabilityTargetCandidate,
    ServiceCapabilityToolCall,
    ServiceExecutionPhase,
    ServiceFocus,
    ServiceInteraction,
    ServiceInvocation,
    ServiceRequest,
    ServiceRoutingRuleResult,
    ServiceSideEffectState,
    TargetPolicyDecision,
    VerticalServiceDefinition,
    WorkflowCapabilityState,
)


logger = logging.getLogger(__name__)


class CapabilityExecutionReporter(Protocol):
    """Handler 向 Runtime 上报准确执行阶段的受控入口。

    Runtime 能准确知道何时进入 Handler，却无法从外部判断 Handler 内部何时已经创建
    Workflow Task 或提交了用户回答。Handler 在这些明确边界调用本协议后，Runtime 才能
    及时把非敏感 Task ID、``phase`` 和副作用进度写入 ``ServiceCapabilityAttempt``。
    Reporter 由 Runtime 注入，模型不能提供，Handler 也不能借此直接修改其它服务状态。
    """

    async def __call__(
        self,
        *,
        phase: ServiceExecutionPhase,
        side_effect_state: ServiceSideEffectState,
        workflow_task_id: str | None = None,
    ) -> None: ...


class WorkflowCapabilityStateProbe(Protocol):
    """从真实 Workflow Repository 读取 Primary Task 的只读探针。"""

    async def __call__(
        self,
        *,
        owner_id: str,
        workflow_task_id: str,
    ) -> WorkflowCapabilityState: ...


@dataclass(frozen=True, slots=True)
class ServiceCapabilityContext:
    """实际 Handler 或 Workflow Adapter 收到的可信执行上下文。

    owner、service、invocation、run 都由运行时从 Repository 读取，不能由 LLM 提供。
    ``input_data`` 已经通过当前 ``ServiceCapabilityDefinition.input_model`` 完整校验。
    Handler 只能返回 ``ServiceCapabilityExecutionResult``，不能直接改写 Repository；
    状态提交仍由统一执行器完成。
    """

    definition: ServiceCapabilityDefinition
    invocation: ServiceInvocation
    run: ServiceCapabilityRun
    request: ServiceRequest
    input_data: dict[str, Any]
    report_execution: CapabilityExecutionReporter


@dataclass(frozen=True, slots=True)
class ServiceAvailabilityContext:
    """availability 代码可读取的当前服务状态投影。"""

    definition: ServiceCapabilityDefinition
    invocation: ServiceInvocation | None
    recent_runs: tuple[ServiceCapabilityRun, ...]
    request: ServiceRequest


@dataclass(frozen=True, slots=True)
class ServiceCapabilityModelSchemaContext:
    """模型侧 Capability Schema 投影器可读取的只读上下文。

    没有模型输入转换器时，``full_input_schema`` 由权威 ``input_model`` 生成；配置转换器
    后，它由专门的 ``model_input_model`` 生成。投影器只能据此删除当前状态不可能使用的
    分支、收紧真实候选，不能增加模型输入合同不接受的字段。投影结果只交给模型；Runtime
    随后仍会先校验模型输入、执行确定性转换，再使用权威 ``input_model`` 复核，因此动态
    收窄不会获得额外执行权限。
    """

    service_definition: VerticalServiceDefinition
    definition: ServiceCapabilityDefinition
    request: ServiceRequest
    focus: ServiceFocus | None
    invocations: tuple[ServiceInvocation, ...]
    recent_runs: tuple[ServiceCapabilityRun, ...]
    pending_interactions: tuple[ServiceInteraction, ...]
    full_input_schema: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ServiceCapabilityModelInputPathMapping:
    """模型输入路径与权威 Capability 输入路径之间的一条前缀映射。

    模型可能只看到 ``operation.member_updates``，而权威对象中的同一数据位于
    ``command.response.answer.value.member_updates``。当权威 ``input_model`` 返回字段
    错误时，Runtime 必须把它映射回模型真正见过的路径，否则下一轮模型无法按提示修正。

    路径使用不带公共 ``capability_input`` 外壳的字段片段。数组下标使用非负整数，其它
    片段使用非空字符串。转换结果可以声明多条映射，Runtime 总是选择权威前缀最长的一条，
    使较具体的回答路径覆盖较宽的 ``operation → command`` 映射。
    """

    model_prefix: tuple[str | int, ...]
    capability_prefix: tuple[str | int, ...]

    def __post_init__(self) -> None:
        for field_name, path in (
            ("model_prefix", self.model_prefix),
            ("capability_prefix", self.capability_prefix),
        ):
            if not isinstance(path, tuple):
                raise TypeError(f"{field_name} must be a tuple")
            for part in path:
                if isinstance(part, bool) or not isinstance(part, (str, int)):
                    raise TypeError(f"{field_name} parts must be strings or integers")
                if isinstance(part, str) and not part:
                    raise ValueError(f"{field_name} string parts must not be empty")
                if isinstance(part, int) and part < 0:
                    raise ValueError(f"{field_name} indexes must not be negative")


@dataclass(frozen=True, slots=True)
class ServiceCapabilityModelInputConversion:
    """领域转换器交给公共 Runtime 的完整确定性结果。

    ``capability_input`` 是即将交给权威 ``ServiceCapabilityDefinition.input_model`` 的
    完整对象。``path_mappings`` 只帮助把可修正错误投影回模型侧路径，绝不能改变数据；
    ``runtime_controlled_paths`` 标记由可信状态注入的 Action、ID 和固定类型字段。若这些
    路径校验失败，错误属于转换器或系统状态，而不是模型参数错误，Runtime 必须失败关闭。

    如果没有这个封闭结果，领域代码很容易只返回一份任意字典，公共层便无法判断哪些字段
    来自模型、哪些字段由系统注入，也无法安全生成下一轮修正消息。
    """

    capability_input: dict[str, Any]
    path_mappings: tuple[ServiceCapabilityModelInputPathMapping, ...] = ()
    runtime_controlled_paths: tuple[tuple[str | int, ...], ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.capability_input, dict):
            raise TypeError("capability_input conversion result must be an object")
        if any(not isinstance(key, str) for key in self.capability_input):
            raise TypeError("capability_input root keys must be strings")
        if not isinstance(self.path_mappings, tuple) or any(
            not isinstance(item, ServiceCapabilityModelInputPathMapping)
            for item in self.path_mappings
        ):
            raise TypeError(
                "path_mappings must be a tuple of "
                "ServiceCapabilityModelInputPathMapping"
            )
        if not isinstance(self.runtime_controlled_paths, tuple) or any(
            not isinstance(path, tuple) for path in self.runtime_controlled_paths
        ):
            raise TypeError("runtime_controlled_paths must be a tuple of tuple paths")
        capability_prefixes = [item.capability_prefix for item in self.path_mappings]
        if len(capability_prefixes) != len(set(capability_prefixes)):
            raise ValueError("path mappings must use unique capability prefixes")
        if len(self.runtime_controlled_paths) != len(
            set(self.runtime_controlled_paths)
        ):
            raise ValueError("runtime controlled paths must be unique")
        for path in self.runtime_controlled_paths:
            if not path:
                # 空路径会把整个权威输入都标记成 Runtime 字段。这样一来，任何后置校验
                # 错误都会被归为系统错误，模型真实填写的业务字段也失去修正机会。
                raise ValueError("runtime controlled paths must not use the root path")
            ServiceCapabilityModelInputPathMapping(
                model_prefix=(),
                capability_prefix=path,
            )

    @staticmethod
    def _starts_with(
        path: tuple[str | int, ...],
        prefix: tuple[str | int, ...],
    ) -> bool:
        return len(path) >= len(prefix) and path[: len(prefix)] == prefix

    def is_runtime_controlled(self, path: tuple[str | int, ...]) -> bool:
        """判断权威错误路径是否位于 Runtime 注入字段之下。"""

        return any(
            self._starts_with(path, prefix)
            for prefix in self.runtime_controlled_paths
        )

    def model_path_for(
        self,
        capability_path: tuple[str | int, ...],
    ) -> tuple[str | int, ...] | None:
        """按最长权威前缀把一个错误路径映射回模型输入。"""

        matches = [
            item
            for item in self.path_mappings
            if self._starts_with(capability_path, item.capability_prefix)
        ]
        if not matches:
            return None
        mapping = max(matches, key=lambda item: len(item.capability_prefix))
        suffix = capability_path[len(mapping.capability_prefix) :]
        return (*mapping.model_prefix, *suffix)


@dataclass(frozen=True, slots=True)
class ServiceCapabilityModelInputContext:
    """领域模型输入转换器能够读取的完整只读上下文。

    Runtime 在创建 ``ServiceCapabilityAttempt`` 后重新加载这些状态，再把已经通过
    ``model_input_model`` 校验的 ``model_input`` 放入上下文。领域转换器可以据此绑定真实
    Continuation、Interaction 或 Run，但不能访问 Repository、调用 Handler 或执行外部
    操作。公共层随后还会使用权威 ``input_model`` 和最新 TargetPolicy 复核转换结果。

    如果转换器只收到模型字典，它只能继续要求模型猜 ID；如果直接把 Repository 交给
    转换器，又会让一个本应纯粹的结构转换步骤产生读取时序和副作用边界。因此本上下文提供
    一份由 Runtime 统一加载、可审计的状态快照。
    """

    service_definition: VerticalServiceDefinition
    definition: ServiceCapabilityDefinition
    request: ServiceRequest
    focus: ServiceFocus | None
    invocations: tuple[ServiceInvocation, ...]
    recent_runs: tuple[ServiceCapabilityRun, ...]
    pending_interactions: tuple[ServiceInteraction, ...]
    selected_invocation: ServiceInvocation | None
    model_input: BaseModel


@dataclass(frozen=True, slots=True)
class ServiceCapabilityTargetContext:
    """目标策略可读取的当前持久化服务状态。

    ``call`` 已经过公共外壳和 Capability ``input_model`` 校验；``invocations`` 与
    ``recent_runs`` 则由 Runtime 在真正执行前重新读取。策略只做只读判断，不能调用
    Handler、修改 Repository 或执行外部操作。这样策略拒绝模型选择后，ServiceAgent
    才能确定此前没有产生业务副作用，并安全地进行有界协议修正。
    """

    service_definition: VerticalServiceDefinition
    definition: ServiceCapabilityDefinition
    request: ServiceRequest
    call: ServiceCapabilityToolCall
    selected_invocation: ServiceInvocation | None
    invocations: tuple[ServiceInvocation, ...]
    recent_runs: tuple[ServiceCapabilityRun, ...]
    # 该值由 ``subject_resolver`` 从已校验业务输入确定。选择新主体的 Action 应返回非空
    # 值；不重新选择主体的后续 Action 可以是 None，再由 TargetPolicy 从真实旧实例回传
    # 原主体。TargetPolicy 不能重新解析用户原话或相信模型提交的目标字段。
    resolved_subject_id: str | None


@dataclass(frozen=True, slots=True)
class ServiceCapabilitySubjectContext:
    """领域主体解析器收到的最小可信输入。

    ``capability_input`` 已通过当前 ``ServiceCapabilityDefinition.input_model``。解析器只应
    确定主体 ID，不得访问 Repository、执行外部操作或修改输入。把这一职责做成通用装配点
    后，每个垂直服务只需说明“主体字段在哪里”，公共 Runtime 就能统一建立防串线屏障。
    """

    definition: ServiceCapabilityDefinition
    capability_input: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ServiceCapabilityConfirmationContext:
    """人工确认文案构造器能够读取的可信、已校验业务上下文。

    通用 Runtime 只能说“某项写操作即将执行”，无法把客户档案草稿、删除目标或其它领域
    内容用人能看懂的方式完整展示。如果用户没有看到真正要确认的数据，Confirmation 只剩
    一个形式上的“是/否”按钮，不能证明模型补全的内容已被审核。

    ``capability_input`` 已通过当前 Capability 的完整 ``input_model`` 校验；构造器只负责
    展示，不能修改输入、执行 Handler 或写 Repository。最终确认仍由 Runtime 对完整输入
    进行指纹匹配和一次性消费。
    """

    service_definition: VerticalServiceDefinition
    definition: ServiceCapabilityDefinition
    request: ServiceRequest
    invocation: ServiceInvocation
    capability_input: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ServiceRoutingContext:
    """确定性路由规则可读取的只读服务上下文。

    规则可以 PASS、SELECT 或 BLOCK，但不能直接执行能力或保存状态。第一版领域服务默认
    不注册规则；保留该上下文可以在以后增加明确编码、权限或合规识别时无需改动
    ``ServiceAgent`` 协议。
    """

    definition: VerticalServiceDefinition
    request: ServiceRequest
    focus: ServiceFocus | None
    invocations: tuple[ServiceInvocation, ...]
    recent_runs: tuple[ServiceCapabilityRun, ...]
    pending_interactions: tuple[ServiceInteraction, ...]


CapabilityHandler = Callable[
    [ServiceCapabilityContext],
    ServiceCapabilityExecutionResult | Awaitable[ServiceCapabilityExecutionResult],
]
CapabilityAvailabilityHandler = Callable[
    [ServiceAvailabilityContext], bool | Awaitable[bool]
]
ServiceCapabilityTargetPolicy = Callable[
    [ServiceCapabilityTargetContext],
    TargetPolicyDecision | Awaitable[TargetPolicyDecision],
]
ServiceCapabilitySubjectResolver = Callable[
    [ServiceCapabilitySubjectContext], str | None
]
ServiceCapabilityModelSchemaProjector = Callable[
    [ServiceCapabilityModelSchemaContext],
    dict[str, Any] | None,
]
ServiceCapabilityModelInputAdapter = Callable[
    [ServiceCapabilityModelInputContext],
    ServiceCapabilityModelInputConversion,
]
ServiceCapabilityConfirmationPromptBuilder = Callable[
    [ServiceCapabilityConfirmationContext], str
]
ServiceRoutingRule = Callable[
    [ServiceRoutingContext],
    ServiceRoutingRuleResult | Awaitable[ServiceRoutingRuleResult],
]


@dataclass(frozen=True, slots=True)
class ServiceCapabilityBinding:
    """一项 Capability Definition 与执行、目标和模型输入实现的绑定。

    ``model_input_schema_projector`` 只减少模型首次选择时看到的无关分支。例如已经确定要
    回答客户信息补全时，可以只展示 ``respond_customer_context``。没有这项投影，复杂联合
    Schema 会让模型在很多当前不可能执行的 Action 之间猜测。

    ``model_input_model`` 与 ``model_input_adapter`` 用于模型协议比权威 Capability 输入
    更浅的场景。两者必须成对配置：前者定义模型实际填写的封闭对象，后者把该对象和可信
    Runtime 状态转换成完整权威输入。投影器、模型输入校验和转换器都不能代替 Handler 前
    的 ``ServiceCapabilityDefinition.input_model`` 复核。
    """

    definition: ServiceCapabilityDefinition
    handler: CapabilityHandler
    availability: CapabilityAvailabilityHandler | None = None
    subject_resolver: ServiceCapabilitySubjectResolver | None = None
    target_policy: ServiceCapabilityTargetPolicy | None = None
    workflow_state_probe: WorkflowCapabilityStateProbe | None = None
    model_input_model: type[BaseModel] | None = None
    model_input_adapter: ServiceCapabilityModelInputAdapter | None = None
    model_input_schema_projector: ServiceCapabilityModelSchemaProjector | None = None
    confirmation_prompt_builder: ServiceCapabilityConfirmationPromptBuilder | None = (
        None
    )

    def __post_init__(self) -> None:
        if self.definition.availability_rule is None and self.availability is not None:
            raise ValueError(
                "capability binding provides availability but definition has no "
                "availability_rule"
            )
        if self.definition.availability_rule is not None and self.availability is None:
            raise ValueError(
                "capability definition names availability_rule but binding provides none"
            )
        if (
            self.definition.subject_resolver is None
            and self.subject_resolver is not None
        ):
            raise ValueError(
                "capability binding provides subject_resolver but definition has no "
                "subject_resolver name"
            )
        if (
            self.definition.subject_resolver is not None
            and self.subject_resolver is None
        ):
            raise ValueError(
                "capability definition names subject_resolver but binding provides none"
            )
        if self.definition.target_policy is None and self.target_policy is not None:
            raise ValueError(
                "capability binding provides target_policy but definition has no "
                "target_policy name"
            )
        if self.definition.target_policy is not None and self.target_policy is None:
            raise ValueError(
                "capability definition names target_policy but binding provides none"
            )
        if (
            self.definition.executor_kind is CapabilityExecutorKind.WORKFLOW
            and self.definition.is_primary
            and self.workflow_state_probe is None
        ):
            # Primary Run 会跨很多用户轮次长期存在。没有 Probe 时，Handler 抛异常后
            # Runtime 无法判断真实 Task 是否已经推进，只能错误终结长期 Run。
            raise ValueError(
                "primary workflow capability requires workflow_state_probe"
            )
        if (
            self.definition.executor_kind is not CapabilityExecutorKind.WORKFLOW
            and self.workflow_state_probe is not None
        ):
            raise ValueError("non-workflow capability cannot bind workflow_state_probe")
        if (
            self.confirmation_prompt_builder is not None
            and not self.definition.requires_confirmation
        ):
            raise ValueError(
                "confirmation prompt builder requires a confirmation capability"
            )
        if (self.model_input_model is None) != (self.model_input_adapter is None):
            raise ValueError(
                "model_input_model and model_input_adapter must be configured together"
            )
        if self.model_input_model is not None:
            if not isinstance(self.model_input_model, type) or not issubclass(
                self.model_input_model, BaseModel
            ):
                raise TypeError("model_input_model must be a BaseModel subclass")
            if self.model_input_model.model_json_schema().get("type") != "object":
                raise ValueError("model_input_model must define a JSON object")

    @property
    def has_model_input_adapter(self) -> bool:
        """说明本 Capability 是否使用独立的模型输入合同。"""

        return self.model_input_model is not None

    def model_input_json_schema(self) -> dict[str, Any]:
        """返回本 Capability 真正交给模型填写的基础 Schema。

        没有配置转换器的存量 Capability 使用权威 ``input_model`` 的身份投影；配置转换器
        后只返回专门的浅层 Model。这里不提供“浅层失败后再尝试权威旧结构”的回退，因此
        已接入的 Capability 是明确的断代模型协议。
        """

        if self.model_input_model is None:
            return self.definition.input_json_schema()
        return self.model_input_model.model_json_schema()


@dataclass(frozen=True, slots=True)
class ServiceRoutingRuleBinding:
    """一条有稳定名称的服务局部确定性路由规则。"""

    name: str
    rule: ServiceRoutingRule

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("service routing rule name must not be empty")


@dataclass(frozen=True, slots=True)
class ServiceRegistration:
    """一个垂直服务交给应用装配层的完整静态注册项。"""

    definition: VerticalServiceDefinition
    capabilities: tuple[ServiceCapabilityBinding, ...]
    routing_rules: tuple[ServiceRoutingRuleBinding, ...] = ()

    def __post_init__(self) -> None:
        definition_keys = {item.key for item in self.definition.capabilities}
        binding_keys = [item.definition.key for item in self.capabilities]
        if len(binding_keys) != len(set(binding_keys)):
            raise ValueError("service registration has duplicate capability bindings")
        if set(binding_keys) != definition_keys:
            missing = sorted(definition_keys.difference(binding_keys))
            extra = sorted(set(binding_keys).difference(definition_keys))
            raise ValueError(
                f"service capability bindings do not match definition; "
                f"missing={missing}, extra={extra}"
            )
        rule_names = [item.name for item in self.routing_rules]
        if len(rule_names) != len(set(rule_names)):
            raise ValueError("service registration has duplicate routing rule names")


def bind_service_capability(
    definition: ServiceCapabilityDefinition,
    handler: CapabilityHandler,
    *,
    availability: CapabilityAvailabilityHandler | None = None,
    subject_resolver: ServiceCapabilitySubjectResolver | None = None,
    target_policy: ServiceCapabilityTargetPolicy | None = None,
    workflow_state_probe: WorkflowCapabilityStateProbe | None = None,
    model_input_model: type[BaseModel] | None = None,
    model_input_adapter: ServiceCapabilityModelInputAdapter | None = None,
    model_input_schema_projector: ServiceCapabilityModelSchemaProjector | None = None,
    confirmation_prompt_builder: ServiceCapabilityConfirmationPromptBuilder
    | None = None,
) -> ServiceCapabilityBinding:
    """创建一项能力绑定；不会立即执行或暴露给任何 Agent。"""

    return ServiceCapabilityBinding(
        definition=definition,
        handler=handler,
        availability=availability,
        subject_resolver=subject_resolver,
        target_policy=target_policy,
        workflow_state_probe=workflow_state_probe,
        model_input_model=model_input_model,
        model_input_adapter=model_input_adapter,
        model_input_schema_projector=model_input_schema_projector,
        confirmation_prompt_builder=confirmation_prompt_builder,
    )


def bind_service_routing_rule(
    name: str,
    rule: ServiceRoutingRule,
) -> ServiceRoutingRuleBinding:
    """创建一条服务局部规则绑定。"""

    return ServiceRoutingRuleBinding(name=name, rule=rule)


def service_registration(
    definition: VerticalServiceDefinition,
    *capabilities: ServiceCapabilityBinding,
    routing_rules: Iterable[ServiceRoutingRuleBinding] = (),
) -> ServiceRegistration:
    """用声明式写法构造一个完整服务注册项。"""

    return ServiceRegistration(
        definition=definition,
        capabilities=tuple(capabilities),
        routing_rules=tuple(routing_rules),
    )


class ServiceCatalog:
    """收集并冻结多个相互隔离的 ``ServiceRegistration``。

    一个 ``service_id`` 在当前进程只允许一个活动版本。项目明确不恢复旧运行版本，
    因此不在 Catalog 内保留多版本兼容选择；旧数据库也不会通过默认值映射到新定义。
    """

    def __init__(self, registrations: Iterable[ServiceRegistration] = ()) -> None:
        self._registrations: dict[str, ServiceRegistration] = {}
        self._sealed = False
        for registration in registrations:
            self.register(registration)

    def register(self, registration: ServiceRegistration) -> Self:
        """加入一项服务注册，并拒绝同 ID 覆盖。"""

        if self._sealed:
            raise RuntimeError("service catalog is sealed")
        service_id = registration.definition.service_id
        if service_id in self._registrations:
            raise ValueError(f"vertical service already registered: {service_id}")
        self._registrations[service_id] = registration
        return self

    def seal(self) -> None:
        """审计模型可见输入与成功输出合同后冻结目录。

        Pydantic 能保证“运行时可校验”，却不自动保证 Schema 对模型足够明确。例如
        ``Any`` 会投影成空 ``{}``，裸 ``dict`` 会允许任意键值；它们都可能让 Tool Call
        第一次生成时没有可遵循的结构。这里在服务启动前递归拒绝这些宽松节点和未关闭
        的 object，避免错误拖到真实对话才暴露。正式输出虽然不是模型生成的 Tool 参数，
        但会继续进入 ServiceAgent、Adapter 和 Lead Agent 上下文；因此也要拒绝任意
        ``Any``、裸 ``dict`` 和开放对象。类型化 map 仍然允许，它必须通过非空的
        ``additionalProperties`` Schema 明确约束值类型。
        """

        errors: list[str] = []
        for registration in self._registrations.values():
            for binding in registration.capabilities:
                # 权威输入始终需要是封闭合同；如果 Capability 另外声明了浅层模型输入，
                # 后者也必须独立通过同样审计。只审计浅层合同会让转换后的开放字典绕过
                # Runtime，反过来只审计权威合同又会让模型实际看到 Any 或裸 dict。
                schema = binding.definition.input_json_schema()
                errors.extend(
                    audit_model_visible_schema(
                        schema,
                        contract=(
                            f"{registration.definition.service_id}:"
                            f"{binding.definition.capability_id}@"
                            f"{binding.definition.version} input"
                        ),
                    )
                )
                if binding.has_model_input_adapter:
                    errors.extend(
                        audit_model_visible_schema(
                            binding.model_input_json_schema(),
                            contract=(
                                f"{registration.definition.service_id}:"
                                f"{binding.definition.capability_id}@"
                                f"{binding.definition.version} model input"
                            ),
                        )
                    )
                errors.extend(
                    audit_model_visible_schema(
                        binding.definition.output_json_schema(),
                        contract=(
                            f"{registration.definition.service_id}:"
                            f"{binding.definition.capability_id}@"
                            f"{binding.definition.version} output"
                        ),
                    )
                )
        if errors:
            raise ValueError(
                "service capability model contract schema audit failed: "
                + "; ".join(errors)
            )

        self._sealed = True

    def get(self, service_id: str) -> ServiceRegistration:
        """按精确 ``service_id`` 返回当前活动注册项。"""

        try:
            return self._registrations[service_id]
        except KeyError as exc:
            raise KeyError(f"vertical service is not registered: {service_id}") from exc

    def registrations(self) -> tuple[ServiceRegistration, ...]:
        """按注册顺序返回服务目录快照。"""

        return tuple(self._registrations.values())

    def capability(
        self,
        *,
        service_id: str,
        capability_id: str,
    ) -> ServiceCapabilityBinding:
        """在指定服务局部范围内解析能力，绝不跨服务回退。"""

        registration = self.get(service_id)
        try:
            return next(
                item
                for item in registration.capabilities
                if item.definition.capability_id == capability_id
            )
        except StopIteration as exc:
            raise KeyError(
                f"service capability is not registered: {service_id}:{capability_id}"
            ) from exc

    async def available_capabilities(
        self,
        *,
        registration: ServiceRegistration,
        invocation: ServiceInvocation | None,
        recent_runs: tuple[ServiceCapabilityRun, ...],
        request: ServiceRequest,
        for_agent: bool,
    ) -> tuple[ServiceCapabilityBinding, ...]:
        """执行确定性 exposure、主体和 availability 过滤。

        过滤发生在 Tool Schema 绑定前。不可用能力不会先交给模型再期待它自觉不选；
        即使模型伪造一个未绑定 Tool 名，运行时仍会在第二道校验中拒绝。

        这里必须区分两种主体来源：一种是 ``ServiceRequest`` 或既有
        ``ServiceInvocation`` 已经绑定的主体；另一种是 Capability 在模型生成业务参数后，
        通过 ``subject_resolver`` 从强类型输入中确定的主体。后者在本阶段尚无参数可解析，
        因此只能检查解析器是否已经装配，不能因为当前没有预绑定主体就提前隐藏 Tool。
        真正的非空和一致性校验仍由 Runtime 在 Handler、Confirmation 和租约之前完成。
        """

        available: list[ServiceCapabilityBinding] = []
        filter_diagnostics: list[dict[str, Any]] = []
        for binding in registration.capabilities:
            definition = binding.definition
            if for_agent and definition.exposure not in {
                CapabilityExposure.AGENT,
                CapabilityExposure.AGENT_AND_INTERNAL,
            }:
                filter_diagnostics.append(
                    {
                        "capability_id": definition.capability_id,
                        "capability_version": definition.version,
                        "result": "filtered",
                        "reason_code": "not_exposed_to_agent",
                    }
                )
                continue
            if not for_agent and definition.exposure not in {
                CapabilityExposure.INTERNAL,
                CapabilityExposure.AGENT_AND_INTERNAL,
            }:
                filter_diagnostics.append(
                    {
                        "capability_id": definition.capability_id,
                        "capability_version": definition.version,
                        "result": "filtered",
                        "reason_code": "not_exposed_to_internal_call",
                    }
                )
                continue
            effective_subject = (
                invocation.subject_id if invocation is not None else request.subject_id
            )
            # ``subject_resolver`` 只能在模型提交并通过 ``input_model`` 校验后运行。
            # 如果这里仍要求预先存在 ``effective_subject``，主体写在业务输入里的 create/read
            # Tool 会全部被隐藏，ServiceAgent 也就永远没有机会生成包含 customer_id 的参数。
            # 只有既没有预绑定主体、也没有解析器的 Capability 才应在此阶段被过滤。
            can_resolve_subject_from_input = binding.subject_resolver is not None
            if (
                definition.requires_subject
                and not effective_subject
                and not can_resolve_subject_from_input
            ):
                filter_diagnostics.append(
                    {
                        "capability_id": definition.capability_id,
                        "capability_version": definition.version,
                        "result": "filtered",
                        "reason_code": "missing_prebound_subject_and_subject_resolver",
                        "requires_subject": True,
                        "has_prebound_subject": False,
                        "has_subject_resolver": False,
                    }
                )
                continue
            if invocation is None and not definition.can_create_invocation:
                filter_diagnostics.append(
                    {
                        "capability_id": definition.capability_id,
                        "capability_version": definition.version,
                        "result": "filtered",
                        "reason_code": "invocation_required_but_missing",
                    }
                )
                continue
            if binding.availability is not None:
                result = binding.availability(
                    ServiceAvailabilityContext(
                        definition=definition,
                        invocation=invocation,
                        recent_runs=recent_runs,
                        request=request,
                    )
                )
                if inspect.isawaitable(result):
                    result = await result
                if not result:
                    filter_diagnostics.append(
                        {
                            "capability_id": definition.capability_id,
                            "capability_version": definition.version,
                            "result": "filtered",
                            "reason_code": "availability_rule_rejected",
                            "availability_rule": definition.availability_rule,
                        }
                    )
                    continue
            available.append(binding)
            filter_diagnostics.append(
                {
                    "capability_id": definition.capability_id,
                    "capability_version": definition.version,
                    "result": "available",
                    "requires_subject": definition.requires_subject,
                    "has_prebound_subject": bool(effective_subject),
                    "has_subject_resolver": can_resolve_subject_from_input,
                }
            )
        if registration.capabilities and not available:
            # “全部被过滤”不是 Python 异常，却会让 ServiceAgent 直接进入系统 InputRequest。
            # 若没有这条日志，开发者只能看到一段“没有可执行操作”的用户文案，无法判断
            # 究竟是 exposure、主体、实例状态还是领域 availability 拒绝了能力。
            logger.warning(
                json_log(
                    "service_capabilities_all_filtered",
                    service_id=registration.definition.service_id,
                    service_version=registration.definition.version,
                    request=request.model_dump(mode="python"),
                    for_agent=for_agent,
                    invocation=(
                        invocation.model_dump(mode="python")
                        if invocation is not None
                        else None
                    ),
                    recent_runs=[
                        item.model_dump(mode="python") for item in recent_runs
                    ],
                    capability_decisions=filter_diagnostics,
                )
            )
        return tuple(available)


def audit_model_visible_schema(
    schema: dict[str, Any],
    *,
    contract: str,
) -> list[str]:
    """递归检查一个模型可见 Pydantic Schema 是否存在开放数据空间。

    输入由模型生成，成功输出则由模型继续消费；两者都属于“模型可见合同”。本函数不会
    禁止类型化 map，只拒绝模型或 Handler 可以任意塞入未知结构的对象。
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
        schema_type = value.get("type")
        if schema_type == "object":
            additional = value.get("additionalProperties")
            properties = value.get("properties")
            if isinstance(properties, dict):
                # 有命名属性的业务对象必须明确关闭未知字段。类型化 map 没有
                # ``properties``，而是用一个非空 Schema 约束 additionalProperties。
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
                # 这些关键字的值是“名称 -> Schema”的容器，本身不是一个 Schema。
                # 例如关闭未知字段的空输入模型会合法地产生 ``properties: {}``；若把
                # 这个容器误当成 ``Any``，Catalog 会错误拒绝一个完全封闭的空对象。
                # 真正需要审计的是容器里的每个字段/定义 Schema。
                if isinstance(item, dict):
                    for name, child_schema in item.items():
                        visit(child_schema, f"{path}/{key}/{name}")
                continue
            if key == "discriminator":
                # discriminator.mapping 保存的是分支名到 ``$ref`` 字符串的索引，不是
                # 模型需要生成的业务值，也不能按 Schema 节点递归检查。
                continue
            visit(item, f"{path}/{key}")

    if schema.get("type") != "object":
        errors.append(f"{contract} root must be a JSON object")
    visit(schema, "$")
    return errors


def audit_model_schema_projection(
    *,
    full_schema: dict[str, Any],
    projected_schema: dict[str, Any],
    contract: str,
) -> list[str]:
    """检查动态投影仍是封闭、可解析且没有扩大字段集合的输入合同。

    完整的 JSON Schema 语义包含组合、条件和数值约束，通用代码无法安全证明任意两个
    Schema 的数学包含关系。本函数守住当前业务投影真正需要的结构边界：投影只能删除
    root/``$defs`` 中的可选字段或分支、增加 ``const`` 等限制，不能增加新字段、删除完整
    Model 的必填字段、引用不存在的定义，或重新引入 ``Any``/开放对象。最终执行权限仍由
    原始 ``input_model`` 校验和 ``TargetPolicy`` 复核。
    """

    errors = audit_model_visible_schema(projected_schema, contract=contract)
    full_definitions = full_schema.get("$defs", {})
    projected_definitions = projected_schema.get("$defs", {})
    if not isinstance(full_definitions, dict):
        full_definitions = {}
    if not isinstance(projected_definitions, dict):
        projected_definitions = {}

    unknown_definitions = set(projected_definitions) - set(full_definitions)
    if unknown_definitions:
        errors.append(f"{contract} adds unknown $defs {sorted(unknown_definitions)}")

    def compare_object_fields(
        full_value: Any,
        projected_value: Any,
        *,
        path: str,
    ) -> None:
        if not isinstance(full_value, dict) or not isinstance(projected_value, dict):
            return
        full_properties = full_value.get("properties")
        projected_properties = projected_value.get("properties")
        if not isinstance(full_properties, dict) or not isinstance(
            projected_properties, dict
        ):
            return
        unknown_properties = set(projected_properties) - set(full_properties)
        if unknown_properties:
            errors.append(
                f"{contract}{path} adds unknown properties {sorted(unknown_properties)}"
            )
        full_required = {
            str(item)
            for item in full_value.get("required", ())
            if isinstance(item, str)
        }
        projected_required = {
            str(item)
            for item in projected_value.get("required", ())
            if isinstance(item, str)
        }
        missing_required = full_required - projected_required
        if missing_required:
            errors.append(
                f"{contract}{path} drops required fields {sorted(missing_required)}"
            )

    compare_object_fields(full_schema, projected_schema, path="$")
    for name, projected_definition in projected_definitions.items():
        compare_object_fields(
            full_definitions.get(name),
            projected_definition,
            path=f"$/$defs/{name}",
        )

    referenced_definitions: set[str] = set()

    def collect_references(value: Any) -> None:
        if isinstance(value, list):
            for item in value:
                collect_references(item)
            return
        if not isinstance(value, dict):
            return
        reference = value.get("$ref")
        if isinstance(reference, str) and reference.startswith("#/$defs/"):
            referenced_definitions.add(reference.removeprefix("#/$defs/"))
        for item in value.values():
            collect_references(item)

    collect_references(projected_schema)
    unresolved = referenced_definitions - set(projected_definitions)
    if unresolved:
        errors.append(f"{contract} has unresolved $refs {sorted(unresolved)}")
    return errors


__all__ = [
    "CapabilityExecutionReporter",
    "CapabilityAvailabilityHandler",
    "CapabilityHandler",
    "ServiceAvailabilityContext",
    "ServiceCapabilityBinding",
    "ServiceCapabilityContext",
    "ServiceCapabilityModelInputAdapter",
    "ServiceCapabilityModelInputContext",
    "ServiceCapabilityModelInputConversion",
    "ServiceCapabilityModelInputPathMapping",
    "ServiceCapabilityModelSchemaContext",
    "ServiceCapabilityModelSchemaProjector",
    "ServiceCapabilitySubjectContext",
    "ServiceCapabilitySubjectResolver",
    "ServiceCapabilityTarget",
    "ServiceCapabilityTargetCandidate",
    "ServiceCapabilityTargetContext",
    "ServiceCapabilityTargetPolicy",
    "ServiceCatalog",
    "ServiceRegistration",
    "ServiceRoutingContext",
    "ServiceRoutingRule",
    "ServiceRoutingRuleBinding",
    "WorkflowCapabilityStateProbe",
    "audit_model_visible_schema",
    "audit_model_schema_projection",
    "bind_service_capability",
    "bind_service_routing_rule",
    "service_registration",
]
