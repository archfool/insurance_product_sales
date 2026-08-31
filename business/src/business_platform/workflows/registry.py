"""任务定义、Skill Handler、Dispatch Rule、Subworkflow Mapper 和 Evaluator 注册表。

定义注册表负责按名称和版本恢复同一张 DAG；Skill 注册表则把同样版本化的契约绑定
到实际 Python Handler；Subworkflow Mapper 注册表保存父工作流局部的确定性输入组装函数；
Evaluator 注册表为每个 Workflow 隔离质量评价能力。这些都是运行时装配对象，不承担任务
实例的持久化或并发控制，相关职责由 ``TaskRepository`` 和 ``WorkflowEngine`` 完成。
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass

from langchain_core.language_models.chat_models import BaseChatModel
from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError

from business_platform.workflows.errors import (
    SkillOutputProtocolError,
    WorkflowModelContextProjectionError,
)
from business_platform.workflows.evaluation import (
    AIEvaluator,
    CompositeEvaluatorExecutionError,
    EvaluationDispatch,
    ExternalRequestBuilder,
    HumanPromptBuilder,
    RuleEvaluatorHandler,
    aggregate_composite_outcomes,
    composite_component_evaluation_id,
    invoke_external_request_builder,
    invoke_human_prompt_builder,
    invoke_rule_handler,
    validate_outcome_identity,
)
from business_platform.workflows.models import (
    DispatchRuleContext,
    DispatchRuleResult,
    EvaluationContext,
    EvaluationOutcome,
    EvaluationVerdict,
    EvaluatorDefinition,
    EvaluatorKind,
    EvaluatorRef,
    SkillCandidate,
    SkillDefinition,
    SkillExecutionContext,
    SkillExecutionResult,
    SubworkflowInputMapperContext,
    SubworkflowInputMapperResult,
    TaskDefinition,
    WorkflowModelContextProjectionSource,
    WorkflowStepKind,
)

# Handler 可以是同步函数或返回任意 awaitable 的异步函数；SkillRegistry.invoke
# 统一适配两种形式，从而让纯计算型 Skill 无需为了接口而声明 async。
SkillHandler = Callable[
    [SkillExecutionContext], Awaitable[SkillExecutionResult] | SkillExecutionResult
]
DispatchRule = Callable[
    [DispatchRuleContext], Awaitable[DispatchRuleResult] | DispatchRuleResult
]
# Mapper 和 Skill Handler 一样允许同步或异步实现，但它只接收只读的
# ``SubworkflowInputMapperContext``，也只能返回封闭的 ``SubworkflowInputMapperResult``。
# 谱系、owner、subject 和 child Task 身份都不在这个协议中，避免领域 Mapper 越过
# ``WorkflowEngine`` 创建任务的可信边界。
SubworkflowInputMapper = Callable[
    [SubworkflowInputMapperContext],
    Awaitable[SubworkflowInputMapperResult] | SubworkflowInputMapperResult,
]
# ``WorkflowModelContextProjector`` 与 Handler 的边界不同：它只整理模型可见数据，必须
# 同步、确定性且无副作用，也不能返回自由字典。声明为独立 callable 后，Catalog 可以
# 在启动期把 projector 与精确 Skill 版本配对；WorkflowAgent 则能在调用模型前统一执行
# 失败关闭和诊断记录。
WorkflowModelContextProjector = Callable[
    [WorkflowModelContextProjectionSource], BaseModel
]


class DefinitionRegistry:
    """按 ``(workflow_namespace, 任务名称, 版本)`` 查找定义的注册表。

    ``TaskDefinition`` 本身是冻结配置，注册表仍允许在初始化或应用装配阶段继续
    ``register`` 新版本。未显式指定版本时的“最新”是最后一次注册的版本，而非对
    不透明版本字符串进行大小比较；恢复已有任务时应始终传入实例保存的明确版本。

    ``namespace_dependencies`` 描述一个 Workflow 命名空间允许调用的其它命名空间。
    相同命名空间内的调用始终允许；例如 ``{"insurance": {"common"}}`` 允许保险
    Workflow 复用公共 Subworkflow，却不会自动允许 ``common`` 反向依赖保险。若没有
    这项启动期校验，公共层可能在不知情时耦合具体垂直领域，或者一个拼错命名空间的
    引用直到任务执行期才失败。
    """

    def __init__(
        self,
        definitions: Iterable[TaskDefinition] = (),
        *,
        namespace_dependencies: Mapping[str, Iterable[str]] | None = None,
    ) -> None:
        """用定义集合及显式命名空间依赖策略建立精确索引。"""

        # 精确索引服务于任务恢复；名称索引仅服务于启动新任务时的默认版本选择。
        self._definitions: dict[tuple[str, str, str], TaskDefinition] = {}
        self._latest: dict[tuple[str, str], TaskDefinition] = {}
        self._namespace_dependencies = {
            namespace: frozenset(dependencies)
            for namespace, dependencies in (namespace_dependencies or {}).items()
        }
        for definition in definitions:
            self.register(definition)
        validate_subworkflow_references(
            self._definitions.values(),
            namespace_dependencies=self._namespace_dependencies,
        )

    def register(self, definition: TaskDefinition) -> None:
        """注册一个唯一版本的定义，并将其设为该名称的默认版本。

        重复的 ``(workflow_namespace, name, version)`` 会失败而不是覆盖，避免不同
        进程或部署批次静默用新拓扑替换旧任务所依赖的定义。
        """

        if definition.key in self._definitions:
            raise ValueError(f"task definition already registered: {definition.key}")
        self._definitions[definition.key] = definition
        # 版本号是不透明字符串，因此注册顺序决定默认版本；需要可复现性的
        # 调用方始终使用 TaskInstance 中保存的明确版本号。
        self._latest[(definition.workflow_namespace, definition.name)] = definition

    def get(
        self,
        workflow_namespace: str,
        name: str,
        version: str | None = None,
    ) -> TaskDefinition:
        """按精确版本取定义，或在未给版本时返回最后注册的同名定义。

        查找始终要求 ``workflow_namespace``，因此公共和垂直领域可以安全使用相同的
        ``name``。不存在的命名空间、名称或版本统一抛出 ``KeyError``；错误中会标记
        请求的是默认版本还是某个显式版本，方便调用方把配置问题与任务数据问题区分开。
        """

        definition = (
            self._latest.get((workflow_namespace, name))
            if version is None
            else self._definitions.get((workflow_namespace, name, version))
        )
        if definition is None:
            suffix = "latest" if version is None else version
            raise KeyError(
                f"unknown task definition: {workflow_namespace}:{name}@{suffix}"
            )
        return definition


def validate_subworkflow_references(
    definitions: Iterable[TaskDefinition],
    *,
    namespace_dependencies: Mapping[str, Iterable[str]] | None = None,
) -> None:
    """验证 Subworkflow 引用存在、调用方向获准且不会组成嵌套环。

    ``TaskDefinition.validate_graph`` 只处理一张定义内部的步骤依赖；这里将每个
    ``SUBWORKFLOW`` 步骤视为定义版本之间的一条边。所有引用必须固定到精确版本，
    这样恢复任务不会在部署升级后悄然跳到新的默认定义。跨命名空间引用还必须由
    ``namespace_dependencies`` 显式授权；同命名空间引用无需重复声明。
    """

    allowed_dependencies = {
        namespace: frozenset(dependencies)
        for namespace, dependencies in (namespace_dependencies or {}).items()
    }
    by_key = {definition.key: definition for definition in definitions}
    edges: dict[
        tuple[str, str, str],
        list[tuple[str, tuple[str, str, str]]],
    ] = {definition.key: [] for definition in by_key.values()}
    for definition in by_key.values():
        for step in definition.steps:
            references = ()
            if step.kind is WorkflowStepKind.SUBWORKFLOW:
                assert step.subworkflow is not None
                references = ((step.id, step.subworkflow),)
            elif step.kind is WorkflowStepKind.DISPATCH and step.dispatch is not None:
                references = tuple(
                    (f"{step.id}:{candidate.id}", candidate.subworkflow)
                    for candidate in step.dispatch.candidates
                    if candidate.subworkflow is not None
                )
            for reference_id, reference in references:
                assert reference is not None
                target = reference.key
                if target not in by_key:
                    raise ValueError(
                        "subworkflow reference is not registered: "
                        f"{definition.workflow_namespace}:{definition.name}"
                        f"@{definition.version}:{reference_id} -> "
                        f"{target[0]}:{target[1]}@{target[2]}"
                    )
                target_namespace = reference.target.workflow_namespace
                if (
                    target_namespace != definition.workflow_namespace
                    and target_namespace
                    not in allowed_dependencies.get(
                        definition.workflow_namespace, frozenset()
                    )
                ):
                    raise ValueError(
                        "subworkflow namespace dependency is not allowed: "
                        f"{definition.workflow_namespace} -> {target_namespace}"
                    )
                edges[definition.key].append((reference_id, target))

    visiting: list[tuple[str, str, str]] = []
    visited: set[tuple[str, str, str]] = set()

    def visit(key: tuple[str, str, str]) -> None:
        if key in visiting:
            cycle = visiting[visiting.index(key) :] + [key]
            readable = " -> ".join(
                f"{namespace}:{name}@{version}" for namespace, name, version in cycle
            )
            raise ValueError(f"subworkflow definition cycle detected: {readable}")
        if key in visited:
            return
        visiting.append(key)
        for _step_id, target in edges[key]:
            visit(target)
        visiting.pop()
        visited.add(key)

    for key in edges:
        visit(key)


class SkillRegistry:
    """把版本化 Skill 契约绑定到对应的可执行 Handler。

    每个键同时保存携带 ``input_model`` 的 ``SkillDefinition`` 和 Handler，确保
    ``WorkflowStep.skill_version`` 的解析不会意外执行另一个版本的代码。
    ``WorkflowAgent`` 从本 Registry 取得同一个 Definition，先生成 Tool JSON Schema，
    再使用其原始 Pydantic Model 校验参数；``invoke()`` 最后调用配对 Handler。若 Registry
    只保存 Handler 或重新保存一份手写 Schema，模型看到的参数契约就可能与实际执行代码
    不同，版本键也失去隔离意义。

    Registry 不捕获 Handler 异常：``WorkflowEngine`` 在并行波次中负责把异常转换为对应
    步骤的失败状态，并结合 execution lease 决定结果是否仍可提交。
    """

    def __init__(self) -> None:
        """创建尚未绑定任何 Handler 的空注册表。"""

        self._entries: dict[tuple[str, str], tuple[SkillDefinition, SkillHandler]] = {}

    def register(self, definition: SkillDefinition, handler: SkillHandler) -> None:
        """将一个唯一的 Skill 契约与其同步或异步 Handler 绑定。

        同一名称和版本的重复注册会抛出 ``ValueError``，防止应用装配顺序改变时出现
        隐式覆盖。Handler 的调用协议和返回类型在 ``invoke`` 时统一校验。
        """

        if definition.key in self._entries:
            raise ValueError(f"skill already registered: {definition.key}")
        self._entries[definition.key] = (definition, handler)

    def get(
        self, name: str, version: str = "1"
    ) -> tuple[SkillDefinition, SkillHandler]:
        """返回指定版本的契约及 Handler，缺失时抛出带完整键的 ``KeyError``."""

        try:
            return self._entries[(name, version)]
        except KeyError as exc:
            raise KeyError(f"unknown executable skill: {name}@{version}") from exc

    async def invoke(
        self,
        context: SkillExecutionContext,
        *,
        offload_sync: bool = False,
    ) -> SkillExecutionResult:
        """按当前步骤选择 Handler，执行它并规范化同步/异步返回值。

        ``inspect.isawaitable`` 不只支持 ``async def``，也支持自定义 awaitable。只有
        ``SkillExecutionResult``（或其子类）可作为成功结果；其他返回值会抛出
        ``TypeError``，由调用方决定如何记录失败。默认保持既有的事件循环内调用方式；
        执行器传入 ``offload_sync=True`` 时，普通同步 Handler 会在线程池运行，避免其
        阻塞工作流所在的事件循环。
        """

        definition, handler = self.get(context.step.skill, context.step.skill_version)
        is_async_handler = inspect.iscoroutinefunction(
            handler
        ) or inspect.iscoroutinefunction(getattr(handler, "__call__", None))
        if offload_sync and not is_async_handler:
            value = await asyncio.to_thread(handler, context)
        else:
            value = handler(context)
        if inspect.isawaitable(value):
            value = await value
        if not isinstance(value, SkillExecutionResult):
            raise TypeError(
                f"skill {definition.name}@{definition.version} returned {type(value).__name__}, expected SkillExecutionResult"
            )
        if isinstance(value, SkillCandidate) and definition.output_model is not None:
            try:
                normalized_output = definition.normalize_output(value.output)
            except PydanticValidationError as exc:
                # Handler 已经执行完毕；这里只拒绝错误输出，绝不重新调用 Handler。
                # 对外写入步骤尤其不能把结果校验失败误当成可修复输入错误，否则同一
                # 业务写入可能被重复提交。完整 Pydantic 明细保留在异常链和任务日志中。
                raise SkillOutputProtocolError(
                    f"skill {definition.name}@{definition.version} output violates "
                    f"{definition.output_model.__name__}: {exc}"
                ) from exc
            value = value.model_copy(update={"output": normalized_output})
        return value


@dataclass(frozen=True, slots=True)
class _WorkflowModelContextProjectorEntry:
    """Registry 内部保存的投影结果 Model 与唯一实现。

    两者必须在同一条记录中，避免 projector 返回一种结构，而 Catalog 审计或
    ``WorkflowAgent`` 序列化另一种 Schema。本类型不作为领域 API 暴露；领域模块通过
    ``bind_skill`` 声明 Model 和 projector。
    """

    model_context_model: type[BaseModel]
    projector: WorkflowModelContextProjector


class WorkflowModelContextProjectorRegistry:
    """按 Skill 精确版本保存确定性节点模型输入 projector。

    每张 ``TaskDefinition`` 拥有独立 Registry，因此同名 Skill 在另一个 Workflow 中
    绑定的 projector 不会被这里借用。Registry 只执行纯 Python 数据变换，不调用模型、
    Handler、Repository 或外部服务。返回值必须已经是绑定的封闭 Pydantic Model；如果
    实现抛错、错误地返回 awaitable/自由字典，或结果不符合 Model，Registry 会抛出
    ``WorkflowModelContextProjectionError``。这样 ``WorkflowAgent`` 可以在模型调用前
    停止，而不是回退到完整大输入。
    """

    def __init__(self) -> None:
        self._entries: dict[
            tuple[str, str], _WorkflowModelContextProjectorEntry
        ] = {}

    def register(
        self,
        definition: SkillDefinition,
        *,
        model_context_model: type[BaseModel],
        projector: WorkflowModelContextProjector,
    ) -> None:
        """为一个精确 Skill 版本注册唯一的同步 projector。"""

        if definition.key in self._entries:
            raise ValueError(
                "workflow model context projector already registered: "
                f"{definition.key}"
            )
        if not isinstance(model_context_model, type) or not issubclass(
            model_context_model, BaseModel
        ):
            raise TypeError("model_context_model must be a BaseModel subclass")
        if model_context_model is BaseModel:
            raise ValueError("model_context_model must not be BaseModel itself")
        schema = model_context_model.model_json_schema()
        if schema.get("type") != "object":
            raise ValueError("model_context_model must define a JSON object")
        if schema.get("additionalProperties") is not False:
            raise ValueError(
                "model_context_model must forbid undeclared root properties"
            )
        if not callable(projector):
            raise TypeError("workflow model context projector must be callable")
        if inspect.iscoroutinefunction(projector) or inspect.iscoroutinefunction(
            getattr(projector, "__call__", None)
        ):
            raise ValueError(
                "workflow model context projector must be synchronous"
            )
        self._entries[definition.key] = _WorkflowModelContextProjectorEntry(
            model_context_model=model_context_model,
            projector=projector,
        )

    def get_optional(
        self,
        name: str,
        version: str,
    ) -> tuple[type[BaseModel], WorkflowModelContextProjector] | None:
        """返回当前 Workflow 局部绑定；未迁移 Skill 明确返回 None。"""

        entry = self._entries.get((name, version))
        if entry is None:
            return None
        return entry.model_context_model, entry.projector

    def project(
        self,
        name: str,
        version: str,
        source: WorkflowModelContextProjectionSource,
    ) -> BaseModel:
        """同步执行 projector，并把所有错误归入稳定的模型前失败类型。"""

        entry = self._entries.get((name, version))
        if entry is None:
            raise WorkflowModelContextProjectionError(
                f"workflow model context projector is not registered: {name}@{version}",
                reason_code="WORKFLOW_MODEL_CONTEXT_PROJECTOR_NOT_REGISTERED",
            )
        try:
            value = entry.projector(source)
        except Exception as exc:
            raise WorkflowModelContextProjectionError(
                f"workflow model context projector failed for {name}@{version}: "
                f"{type(exc).__name__}: {exc}",
                reason_code="WORKFLOW_MODEL_CONTEXT_PROJECTOR_EXECUTION_FAILED",
            ) from exc
        if inspect.isawaitable(value):
            # async projector 会把一次简单数据整理变成新的超时和副作用边界。关闭原生
            # coroutine 只为避免 Python 发出“从未 await”警告；结果仍立即按配置错误失败。
            close = getattr(value, "close", None)
            if callable(close):
                close()
            raise WorkflowModelContextProjectionError(
                f"workflow model context projector returned awaitable for {name}@{version}",
                reason_code="WORKFLOW_MODEL_CONTEXT_PROJECTOR_RETURNED_AWAITABLE",
            )
        if not isinstance(value, entry.model_context_model):
            raise WorkflowModelContextProjectionError(
                f"workflow model context projector for {name}@{version} returned "
                f"{type(value).__name__}, expected "
                f"{entry.model_context_model.__name__}",
                reason_code="WORKFLOW_MODEL_CONTEXT_PROJECTOR_RETURN_TYPE_INVALID",
            )
        try:
            # 不直接返回 projector 持有的 Model 实例。先展开再重新校验会创建一份由
            # Registry 独占的规范化结果，避免 projector 在返回后仍保留引用并修改内部
            # list/dict，使日志中的视图和实际发送给模型的视图发生时间竞争。
            return entry.model_context_model.model_validate(
                value.model_dump(mode="python")
            )
        except Exception as exc:
            raise WorkflowModelContextProjectionError(
                f"workflow model context projector result violates "
                f"{entry.model_context_model.__name__} for {name}@{version}: {exc}",
                reason_code="WORKFLOW_MODEL_CONTEXT_PROJECTOR_RESULT_INVALID",
            ) from exc


class DispatchRuleRegistry:
    """启动期注册的、只负责筛选 Dispatch 静态候选集的 Python Rule 表。

    Rule 不接收自由目标，也不会注册 Handler。它只能依据 ``DispatchRuleContext`` 返回
    已声明候选的 ID 子集和可选推荐；越界结果由 ``DispatchCoordinator`` 在持久化前
    拒绝。如果没有这张工作流局部注册表，同名 Rule 可能跨 Workflow 被误用，确定性
    Dispatch 也会失去与 Definition 一致的能力边界。
    """

    def __init__(self) -> None:
        self._entries: dict[str, DispatchRule] = {}

    def register(self, name: str, rule: DispatchRule) -> None:
        if not name.strip():
            raise ValueError("dispatch rule name must not be empty")
        if name in self._entries:
            raise ValueError(f"dispatch rule already registered: {name}")
        self._entries[name] = rule

    def get(self, name: str) -> DispatchRule:
        try:
            return self._entries[name]
        except KeyError as exc:
            raise KeyError(f"unknown dispatch rule: {name}") from exc

    async def invoke(
        self,
        name: str,
        context: DispatchRuleContext,
    ) -> DispatchRuleResult:
        """调用绑定 Rule，并拒绝返回非 ``DispatchRuleResult`` 的自由对象。"""

        value = self.get(name)(context)
        if inspect.isawaitable(value):
            value = await value
        if not isinstance(value, DispatchRuleResult):
            raise TypeError(
                f"dispatch rule {name} returned {type(value).__name__}, "
                "expected DispatchRuleResult"
            )
        return value


class SubworkflowInputMapperRegistry:
    """一个父 Workflow 独享的确定性 Subworkflow Input Mapper 表。

    Definition 只保存稳定的 ``mapper_name``，Catalog 在应用启动时把它绑定到当前
    ``TaskRegistration`` 明确声明的 Python 函数。``WorkflowEngine`` 解析 Subworkflow
    调用边时，只能从当前父 Workflow 的本 Registry 查找 Mapper；即使另一个 Workflow
    注册了同名函数，也不能被隐式借用。

    这层隔离很重要：Mapper 能读取父任务的业务输入、依赖输出和迭代反馈，随后形成 child
    输入。如果把它放进进程级全局函数表，定义中一个拼错或漏绑的名字可能在另一张
    Workflow 上“碰巧成功”，既破坏能力闭包，也让恢复任务难以判断当时实际使用了哪个
    实现。Registry 本身不校验 child ``TaskDefinition.input_model``；最终输入规范化由
    ``WorkflowEngine`` 使用被调用 child 的精确版本完成。
    """

    def __init__(self) -> None:
        """创建一个尚未绑定任何 Mapper 的空注册表。"""

        self._entries: dict[str, SubworkflowInputMapper] = {}

    def register(self, name: str, mapper: SubworkflowInputMapper) -> None:
        """绑定一个稳定名称，并拒绝空名称和同一 Workflow 内的覆盖。"""

        if not name.strip():
            raise ValueError("subworkflow input mapper name must not be empty")
        if name in self._entries:
            raise ValueError(f"subworkflow input mapper already registered: {name}")
        self._entries[name] = mapper

    def get(self, name: str) -> SubworkflowInputMapper:
        """返回当前 Workflow 局部 Mapper，缺失时抛出带名称的 ``KeyError``。"""

        try:
            return self._entries[name]
        except KeyError as exc:
            raise KeyError(f"unknown subworkflow input mapper: {name}") from exc

    async def invoke(
        self,
        name: str,
        context: SubworkflowInputMapperContext,
    ) -> SubworkflowInputMapperResult:
        """调用同步或异步 Mapper，并在进入 Engine 前封住自由返回值。

        Mapper 抛出的业务异常原样向上交给 ``WorkflowEngine``，由统一失败路径创建
        ``WorkflowFailure``；这里不把异常改写成 ``REQUEST_INPUT``，也不会退回 LLM。
        只有显式返回 ``SubworkflowInputMapperResult(action=REQUEST_INPUT, ...)`` 才表示
        Mapper 判断确实缺少用户资料。
        """

        value = self.get(name)(context)
        if inspect.isawaitable(value):
            value = await value
        if not isinstance(value, SubworkflowInputMapperResult):
            raise TypeError(
                f"subworkflow input mapper {name} returned "
                f"{type(value).__name__}, expected SubworkflowInputMapperResult"
            )
        return value


@dataclass(frozen=True, slots=True)
class _EvaluatorEntry:
    """``EvaluatorRegistry`` 内部保存的一项已装配实现。

    Definition 与 Python callable/模型客户端必须放在同一条记录中，才能保证
    ``EvaluatorRef`` 解析到的实现与审计版本一致。本类型不对外公开；领域模块使用
    ``EvaluatorBinding`` 声明能力，Catalog 再调用 Registry 完成装配。
    """

    definition: EvaluatorDefinition
    rule_handler: RuleEvaluatorHandler | None = None
    human_prompt_builder: HumanPromptBuilder | None = None
    external_request_builder: ExternalRequestBuilder | None = None
    ai_evaluator: AIEvaluator | None = None


class EvaluatorRegistry:
    """一个 ``TaskDefinition`` 独享的 Evaluator 注册表。

    Registry 同时承担三项职责：按精确 ``name + version`` 解析实现、统一五种 Evaluator
    的调用协议，以及在 Composite 等待后按游标继续执行。它绝不是进程级共享能力表；
    ``WorkflowCatalog`` 会为每个 Workflow 新建一个实例。若改成全局表，一个 Workflow
    可能在没有显式绑定的情况下借用另一个 Workflow 的 Rule、Prompt 或外部请求构造器，
    从而破坏能力隔离和版本审计。

    Registry 不修改 ``TaskInstance``。它把 ``EvaluationDispatch`` 返回给
    ``WorkflowEngine``，由 Engine 在 lease/CAS 保护下持久化结果、等待请求、Composite
    游标和部分结论。
    """

    def __init__(self, definition_key: tuple[str, str, str]) -> None:
        self._definition_key = definition_key
        self._entries: dict[tuple[str, str], _EvaluatorEntry] = {}

    @property
    def definition_key(self) -> tuple[str, str, str]:
        """返回当前 Registry 所属的 Workflow 定义精确键。"""

        return self._definition_key

    def register(
        self,
        definition: EvaluatorDefinition,
        *,
        rule_handler: RuleEvaluatorHandler | None = None,
        human_prompt_builder: HumanPromptBuilder | None = None,
        external_request_builder: ExternalRequestBuilder | None = None,
        model: BaseChatModel | None = None,
    ) -> None:
        """绑定一个唯一版本的 Evaluator，并严格检查实现与 ``kind`` 一致。

        AI 只接收由宿主 ``WorkflowModelFactory`` 创建的模型；Composite 没有额外 callable，
        只引用本 Registry 中的其它 Definition。其它类别恰好需要自己的一个 callable。
        这里拒绝多余实现，避免装配作者以为某个 Handler 会执行，实际却被 ``kind`` 分支
        忽略。
        """

        if definition.key in self._entries:
            raise ValueError(
                f"evaluator already registered in {self._definition_key}: "
                f"{definition.name}@{definition.version}"
            )
        implementations = (
            rule_handler,
            human_prompt_builder,
            external_request_builder,
        )
        ai_evaluator: AIEvaluator | None = None
        if definition.kind is EvaluatorKind.RULE:
            if rule_handler is None or any(implementations[1:]) or model is not None:
                raise ValueError("rule evaluator requires only rule_handler")
        elif definition.kind is EvaluatorKind.HUMAN:
            if (
                human_prompt_builder is None
                or rule_handler is not None
                or external_request_builder is not None
                or model is not None
            ):
                raise ValueError("human evaluator requires only human_prompt_builder")
        elif definition.kind is EvaluatorKind.EXTERNAL:
            if (
                external_request_builder is None
                or rule_handler is not None
                or human_prompt_builder is not None
                or model is not None
            ):
                raise ValueError(
                    "external evaluator requires only external_request_builder"
                )
        elif definition.kind is EvaluatorKind.AI:
            if model is None or any(implementations):
                raise ValueError("ai evaluator requires only a model")
            ai_evaluator = AIEvaluator(definition=definition, model=model)
        elif model is not None or any(implementations):
            raise ValueError("composite evaluator must not bind an implementation")
        self._entries[definition.key] = _EvaluatorEntry(
            definition=definition,
            rule_handler=rule_handler,
            human_prompt_builder=human_prompt_builder,
            external_request_builder=external_request_builder,
            ai_evaluator=ai_evaluator,
        )

    def get(self, reference: EvaluatorRef) -> EvaluatorDefinition:
        """解析当前 Workflow 内的精确 Evaluator Definition。"""

        try:
            return self._entries[reference.key].definition
        except KeyError as exc:
            raise KeyError(
                "unknown evaluator in workflow "
                f"{self._definition_key}: {reference.name}@{reference.version}"
            ) from exc

    def validate_references(self) -> None:
        """在启动期检查 Composite 子引用存在且没有引用环。

        ``EvaluatorDefinition`` 能排除直接自引用；本方法继续发现 A→B→A 等间接环。
        若把检查推迟到运行期，Composite 可能在已经调用多个 AI/External Evaluator 后才
        递归溢出，既浪费用量又留下无法解释的半完成评价。
        """

        missing: list[str] = []
        for entry in self._entries.values():
            for reference in entry.definition.evaluators:
                if reference.key not in self._entries:
                    missing.append(
                        f"{entry.definition.name}@{entry.definition.version} -> "
                        f"{reference.name}@{reference.version}"
                    )
                elif (
                    self._entries[reference.key].definition.kind
                    is EvaluatorKind.COMPOSITE
                ):
                    # 第一版已明确禁止 Composite 直接嵌套 Composite。LoopExecution 只有
                    # 一层整数 evaluator_cursor，内层 Human/External 等待需要另一条游标
                    # 路径；Registry 本身也要拒绝，不能只依赖 Catalog 的外层检查。
                    raise ValueError(
                        "nested composite evaluators are not supported: "
                        f"{entry.definition.name}@{entry.definition.version} -> "
                        f"{reference.name}@{reference.version}"
                    )
        if missing:
            raise ValueError(
                "composite evaluator has unresolved local references: "
                + ", ".join(missing)
            )

        visiting: list[tuple[str, str]] = []
        visited: set[tuple[str, str]] = set()

        def visit(key: tuple[str, str]) -> None:
            if key in visiting:
                cycle = visiting[visiting.index(key) :] + [key]
                readable = " -> ".join(f"{name}@{version}" for name, version in cycle)
                raise ValueError(f"composite evaluator cycle detected: {readable}")
            if key in visited:
                return
            visiting.append(key)
            for reference in self._entries[key].definition.evaluators:
                visit(reference.key)
            visiting.pop()
            visited.add(key)

        for key in self._entries:
            visit(key)

    async def evaluate(
        self,
        reference: EvaluatorRef,
        context: EvaluationContext,
        *,
        cursor: int = 0,
        partial_outcomes: tuple[EvaluationOutcome, ...] = (),
    ) -> EvaluationDispatch:
        """执行一个 Evaluator，或从 Composite 的持久化游标继续。

        Engine 在 Human/External 回答到达后，应先把该回答转换成当前子 Evaluator 的
        ``EvaluationOutcome``，追加到 ``partial_outcomes``，再把上次返回的
        ``next_cursor`` 作为 ``cursor`` 调用本方法。Registry 会核对前缀顺序、Evaluator
        身份、``evaluation_id`` 和 ``candidate_revision``，因此旧回答不能混入新 Candidate。
        """

        entry = self._entry(reference)
        if entry.definition.kind is not EvaluatorKind.COMPOSITE:
            if cursor != 0 or partial_outcomes:
                raise ValueError(
                    "cursor and partial_outcomes are only valid for composite evaluators"
                )
            return await self._evaluate_single(entry, context)
        return await self._evaluate_composite(
            entry,
            context,
            cursor=cursor,
            partial_outcomes=partial_outcomes,
        )

    async def _evaluate_single(
        self,
        entry: _EvaluatorEntry,
        context: EvaluationContext,
    ) -> EvaluationDispatch:
        """执行一个非 Composite Evaluator，并统一校验可信关联字段。"""

        definition = entry.definition
        if definition.kind is EvaluatorKind.RULE:
            assert entry.rule_handler is not None
            outcome = await invoke_rule_handler(entry.rule_handler, context)
            validate_outcome_identity(
                outcome=outcome,
                context=context,
                evaluator=definition.ref,
            )
            return EvaluationDispatch(outcome=outcome)
        if definition.kind is EvaluatorKind.AI:
            assert entry.ai_evaluator is not None
            outcome = await entry.ai_evaluator.evaluate(context)
            validate_outcome_identity(
                outcome=outcome,
                context=context,
                evaluator=definition.ref,
            )
            return EvaluationDispatch(outcome=outcome)
        if definition.kind is EvaluatorKind.HUMAN:
            assert entry.human_prompt_builder is not None
            request = await invoke_human_prompt_builder(
                entry.human_prompt_builder,
                context,
            )
            return EvaluationDispatch(review_request=request)
        if definition.kind is EvaluatorKind.EXTERNAL:
            assert entry.external_request_builder is not None
            request = await invoke_external_request_builder(
                entry.external_request_builder,
                context,
            )
            self._validate_external_request(
                request=request,
                context=context,
                evaluator=definition.ref,
            )
            return EvaluationDispatch(external_request=request)
        raise AssertionError("_evaluate_single received a composite evaluator")

    async def _evaluate_composite(
        self,
        entry: _EvaluatorEntry,
        context: EvaluationContext,
        *,
        cursor: int,
        partial_outcomes: tuple[EvaluationOutcome, ...],
    ) -> EvaluationDispatch:
        """顺序执行 Composite，并在 Human/External 边界返回可持久化恢复点。"""

        children = entry.definition.evaluators
        if cursor > len(children):
            raise ValueError("composite evaluator cursor exceeds child count")
        if len(partial_outcomes) != cursor:
            raise ValueError(
                "composite evaluator partial_outcomes must match the completed cursor"
            )
        outcomes = list(partial_outcomes)
        for index, outcome in enumerate(outcomes):
            expected = children[index]
            component_context = self._component_context(context, index)
            validate_outcome_identity(
                outcome=outcome,
                context=component_context,
                evaluator=expected,
            )
        # FAIL 已经是固定优先级中的最高结论。恢复时如果待答 Human/External 子项刚刚
        # 返回 FAIL，继续调用后面的 AI 或外部系统既不会改变最终结论，也会产生无意义
        # 消耗；因此直接使用已经完成的明细聚合并结束。
        if any(item.verdict is EvaluationVerdict.FAIL for item in outcomes):
            return self._aggregate_composite(entry, context, outcomes)
        for index in range(cursor, len(children)):
            child_ref = children[index]
            child_entry = self._entry(child_ref)
            component_context = self._component_context(context, index)
            # 第一版使用单个整数 cursor 持久化顺序 Composite。Catalog 会拒绝嵌套
            # Composite；这里保留防御性检查，避免绕过 Catalog 手工调用 Registry 时丢失
            # 内层等待游标。
            if child_entry.definition.kind is EvaluatorKind.COMPOSITE:
                raise ValueError("nested composite evaluators are not supported")
            try:
                dispatch = await self._evaluate_single(
                    child_entry,
                    component_context,
                )
            except Exception as exc:
                # 同一次 Composite 调用中已经完成的前缀尚未经过 Engine 的持久化边界。
                # 类型化异常把它交回 Engine 先计量，再按静态 evaluator-error 策略处理
                # 当前失败；不能只抛最后一个异常，让之前的 AI 用量和结果一起消失。
                raise CompositeEvaluatorExecutionError(
                    (
                        f"composite evaluator {entry.definition.name}@"
                        f"{entry.definition.version} failed at component {index} "
                        f"{child_ref.name}@{child_ref.version}: {type(exc).__name__}"
                    ),
                    cause=exc,
                    partial_outcomes=tuple(outcomes),
                ) from exc
            if dispatch.outcome is not None:
                outcomes.append(dispatch.outcome)
                # 同样在新执行的子项返回 FAIL 时立即短路；已经完成的全部子结果仍会写进
                # aggregate.component_outcomes，审计信息不会因短路丢失。
                if dispatch.outcome.verdict is EvaluationVerdict.FAIL:
                    break
                continue
            return EvaluationDispatch(
                review_request=dispatch.review_request,
                external_request=dispatch.external_request,
                next_cursor=index + 1,
                partial_outcomes=tuple(outcomes),
            )
        return self._aggregate_composite(entry, context, outcomes)

    def _aggregate_composite(
        self,
        entry: _EvaluatorEntry,
        context: EvaluationContext,
        outcomes: list[EvaluationOutcome],
    ) -> EvaluationDispatch:
        """把已完成的 Composite 子结果聚合成最终 Dispatch。"""

        usage_kinds = {
            outcome.evaluator.key: self.get(outcome.evaluator).kind.value
            for outcome in outcomes
        }
        aggregate = aggregate_composite_outcomes(
            definition=entry.definition,
            context=context,
            outcomes=tuple(outcomes),
            usage_kinds=usage_kinds,
        )
        return EvaluationDispatch(outcome=aggregate)

    @staticmethod
    def _component_context(
        context: EvaluationContext,
        index: int,
    ) -> EvaluationContext:
        """为一个 Composite 子项复制上下文并写入可恢复的派生评价 ID。"""

        return context.model_copy(
            update={
                "evaluation_id": composite_component_evaluation_id(
                    context.evaluation_id,
                    index,
                )
            }
        )

    def _entry(self, reference: EvaluatorRef) -> _EvaluatorEntry:
        """返回包含 Definition 与实现的内部注册项。"""

        try:
            return self._entries[reference.key]
        except KeyError as exc:
            raise KeyError(
                "unknown evaluator in workflow "
                f"{self._definition_key}: {reference.name}@{reference.version}"
            ) from exc

    @staticmethod
    def _validate_external_request(
        *,
        request: object,
        context: EvaluationContext,
        evaluator: EvaluatorRef,
    ) -> None:
        """逐项核对 External 请求围栏，Builder 不能改写 Engine 选择的身份。"""

        # invoke_external_request_builder 已确认具体类型，这里保留 object 入参是为了避免
        # Registry 再导入仅用于注解的 Model 别名；属性访问仍由上游类型检查保证。
        expected_step_id = context.step.id if context.step is not None else None
        expected = {
            "evaluation_id": context.evaluation_id,
            "evaluator": evaluator,
            "task_id": context.task.id,
            "loop_id": context.loop.loop_id,
            "scope": context.loop.scope,
            "step_id": expected_step_id,
            "iteration_number": context.loop.current_iteration,
            "candidate_revision": context.candidate_revision,
            "candidate": context.candidate,
            "candidate_hash": context.loop.candidate_hash,
        }
        mismatched = [
            name for name, value in expected.items() if getattr(request, name) != value
        ]
        if mismatched:
            raise ValueError(
                "external evaluation request does not match current context fields: "
                + ", ".join(mismatched)
            )


class EvaluatorRegistryCollection:
    """按 ``TaskDefinition.key`` 保存各 Workflow 独立的 ``EvaluatorRegistry``。

    ``WorkflowEngine`` 与 ``WorkflowAgentRegistry`` 一样使用任务快照中的 namespace、name
    和 version 精确查找。Collection 只负责定位，不合并任何 Evaluator；没有它时 Engine
    要么持有一张全局实现表，要么让领域 Handler 自己查找能力，都会绕开 Catalog 的局部
    引用检查。
    """

    def __init__(self) -> None:
        self._entries: dict[tuple[str, str, str], EvaluatorRegistry] = {}

    def register(self, registry: EvaluatorRegistry) -> None:
        """登记一个 Workflow Registry，并拒绝覆盖同一精确定义版本。"""

        if registry.definition_key in self._entries:
            raise ValueError(
                f"evaluator registry already registered: {registry.definition_key}"
            )
        self._entries[registry.definition_key] = registry

    def get(
        self,
        workflow_namespace: str,
        name: str,
        version: str,
    ) -> EvaluatorRegistry:
        """按任务实例保存的精确 Workflow 键取得局部 Registry。"""

        key = (workflow_namespace, name, version)
        try:
            return self._entries[key]
        except KeyError as exc:
            raise KeyError(
                f"unknown evaluator registry: {workflow_namespace}:{name}@{version}"
            ) from exc
