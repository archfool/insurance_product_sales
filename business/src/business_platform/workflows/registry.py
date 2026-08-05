"""任务定义与可执行 Skill Handler 的进程内注册表。

定义注册表负责按名称和版本恢复同一张 DAG；Skill 注册表则把同样版本化的契约绑定
到实际 Python Handler。二者都是运行时装配对象，不承担任务实例的持久化或并发控制，
这些职责由 ``TaskRepository`` 和 ``WorkflowEngine`` 完成。
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable, Iterable, Mapping

from business_platform.workflows.models import (
    RouterRuleContext,
    RouterRuleResult,
    SkillDefinition,
    SkillExecutionContext,
    SkillExecutionResult,
    TaskDefinition,
    WorkflowStepKind,
)

# Handler 可以是同步函数或返回任意 awaitable 的异步函数；SkillRegistry.invoke
# 统一适配两种形式，从而让纯计算型 Skill 无需为了接口而声明 async。
SkillHandler = Callable[
    [SkillExecutionContext], Awaitable[SkillExecutionResult] | SkillExecutionResult
]
RouterRule = Callable[
    [RouterRuleContext], Awaitable[RouterRuleResult] | RouterRuleResult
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
            elif step.kind is WorkflowStepKind.ROUTER and step.router is not None:
                references = tuple(
                    (f"{step.id}:{candidate.id}", candidate.subworkflow)
                    for candidate in step.router.candidates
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
                target_namespace = reference.workflow_namespace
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
        return value


class RouterRuleRegistry:
    """启动期注册的、只负责筛选静态候选集的 Python Rule 表。

    Rule 不接收自由目标，也不会注册 Handler。它只能依据 ``RouterRuleContext`` 返回
    已声明候选的 ID 子集和可选推荐；越界结果由引擎在持久化前拒绝。
    """

    def __init__(self) -> None:
        self._entries: dict[str, RouterRule] = {}

    def register(self, name: str, rule: RouterRule) -> None:
        if not name.strip():
            raise ValueError("router rule name must not be empty")
        if name in self._entries:
            raise ValueError(f"router rule already registered: {name}")
        self._entries[name] = rule

    def get(self, name: str) -> RouterRule:
        try:
            return self._entries[name]
        except KeyError as exc:
            raise KeyError(f"unknown router rule: {name}") from exc

    async def invoke(self, name: str, context: RouterRuleContext) -> RouterRuleResult:
        value = self.get(name)(context)
        if inspect.isawaitable(value):
            value = await value
        if not isinstance(value, RouterRuleResult):
            raise TypeError(
                f"router rule {name} returned {type(value).__name__}, expected RouterRuleResult"
            )
        return value
