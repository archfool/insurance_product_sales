"""持久化、可恢复工作流的类型契约。

本模块将工作流的两类数据明确分开：``TaskDefinition``、``WorkflowStep`` 与
``SkillDefinition`` 是加载时确定的版本化配置；``TaskInstance`` 与
``StepExecution`` 则是可随执行推进并写入 Repository 的运行时快照。运行时状态
刻意不包含活动协程、锁、数据库 Session 或模型客户端，因此一个对话轮次结束后，
另一进程或后续轮次仍可从持久化快照恢复任务。

``TaskInstance``、``StepExecution``、交互和决策模型同时也是内存与 SQL Repository
之间的序列化契约，字段名称、枚举值和默认值会进入持久化 payload。Definition 则是
启动期、进程内的版本化 Python 契约：其中的 ``input_model`` 保存 Model 类本身，不能
直接作为 JSON payload 持久化；需要审计或发送给 LLM 时应调用 ``input_json_schema()``
取得可序列化投影。本次 Convergence 改造采用断代契约：新代码只读取按本文件当前字段
创建的任务快照，不转换旧 Review payload，也不恢复旧版本运行中的任务。
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal
from uuid import NAMESPACE_URL, uuid4, uuid5

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from business_platform.workflows.memory import TaskMemoryContext


def utc_now() -> datetime:
    """返回供所有工作流后端使用的、带 UTC 时区信息的当前时间。

    使用统一的时区感知时间可避免内存实现与 SQLite/PostgreSQL 在序列化、排序和
    审计事件时间线上产生本地时区差异。
    """

    return datetime.now(UTC)


def _validate_object_input_model(
    input_model: type[BaseModel],
    *,
    contract_name: str,
    reserved_properties: frozenset[str] = frozenset(),
) -> type[BaseModel]:
    """确认输入 Model 能生成与工作流字典协议一致的 object Schema。

    ``StepAgentDecision.skill_input``、``SubworkflowHandoffDecision.child_input`` 和
    ``TaskInstance.input_data`` 都明确使用 JSON object。Pydantic 的 ``RootModel`` 也
    继承 ``BaseModel``，但可能生成 array、string 等根类型；若允许它进入 Definition，
    LLM Tool Schema 与运行时字典字段会在第一次调用时才发生冲突。

    在 Definition 构造期调用 ``model_json_schema()`` 还能尽早发现无法投影为 JSON
    Schema 的自定义类型。没有这项加载期检查，应用可能成功注册整个 Catalog，却在某个
    低频步骤首次绑定 Tool 时才失败。``reserved_properties`` 还用于禁止业务 Task Model
    声明 Engine 专属字段；否则业务 Validator 与可信谱系注入会争夺同一个 JSON key。
    """

    if input_model is BaseModel:
        raise ValueError(f"{contract_name} input_model must be a BaseModel subclass")
    schema = input_model.model_json_schema()
    if schema.get("type") != "object":
        raise ValueError(f"{contract_name} input_model must define a JSON object")
    declared_reserved_properties = reserved_properties.intersection(
        schema.get("properties", {})
    )
    if declared_reserved_properties:
        readable = ", ".join(sorted(declared_reserved_properties))
        raise ValueError(
            f"{contract_name} input_model declares reserved properties: {readable}"
        )
    return input_model


class TaskStatus(StrEnum):
    """持久化 ``TaskInstance`` 对外可见的汇总生命周期。

    ``WorkflowEngine`` 根据各 ``StepExecution`` 的状态计算大多数值。``WAITING_*``
    可能表示等待用户、外部 Evaluator 或 child ``TaskInstance``；``SUSPENDED`` 则是
    调用方显式设置的可恢复暂停，不是自动汇总结果。

    ``COMPLETED``、``CANCELLED`` 和 ``FAILED`` 是终态；对终态任务调用
    ``WorkflowEngine.advance`` 不会再次执行 Skill。
    """

    # ``WorkflowEngine.start()`` 新建 ``TaskInstance``，或 ``WorkflowEngine.resume()``
    # 恢复暂停任务后进入的初始可推进状态。它表示下一次 ``advance()`` 可以调度就绪
    # ``WorkflowStep``，但不表示已有 Handler 正在执行。
    READY = "ready"
    # ``WorkflowEngine`` 已将至少一个 ``StepExecution`` 持久化为 RUNNING，worker 正在
    # 调用 Handler。通常是短暂中间状态；调用方应读取快照而不是并发重复 ``advance()``。
    RUNNING = "running"
    # Candidate 已经持久化，Evaluator 正在独立执行。把这个阶段公开出来，可以让调用方
    # 区分“业务 Handler 仍在运行”和“业务结果已生成、正在做质量判断”。
    EVALUATING = "evaluating"
    # ExternalEvaluator 的请求已经持久化，Engine 正在等待外部评价结果。该状态不会由
    # 普通 InputRequest 或 HumanEvaluator 使用，外部回调到达后才会继续推进。
    WAITING_EXTERNAL_EVALUATION = "waiting_external_evaluation"
    # 某个 Skill 返回 ``InputRequest``，缺少事实而不能安全继续。调用方应读取
    # ``pending_interactions``，再用实际等待 ``TaskInstance`` 的 ``task_id`` 和
    # ``interaction_id`` 提交 ``WorkflowInteractionResponse``。
    WAITING_INPUT = "waiting_input"
    # 某个 Skill 返回 ``ConfirmationRequest``，已经产生暂存 ``output`` 但正在等待批准
    # 或拒绝。批准后结果进入 ``output_data``；拒绝后对应 ``StepExecution`` 和任务失败。
    WAITING_CONFIRMATION = "waiting_confirmation"
    # HumanEvaluator 已展示当前 Candidate，正在等待用户接受、修改或拒绝。修改只会让
    # 当前 Loop 进入下一轮，不会跳转到任意其它步骤。
    WAITING_REVIEW = "waiting_review"
    # Dispatch 已展示白名单候选，正在等待用户选择或改选。调用方只能提交持久化候选
    # 集合中的 ID；选择后才会执行对应 Skill 或创建 child ``TaskInstance``。
    WAITING_SELECTION = "waiting_selection"
    # 父 ``WorkflowStep`` 已创建 child ``TaskInstance``，正在等待它完成、失败或等待
    # 人机交互的结果回写。若 child 需要回答，必须使用 child 自身的 ``task_id`` 提交。
    WAITING_CHILD = "waiting_child"
    # 调用方通过 ``WorkflowEngine.suspend()`` 显式暂停的状态。直接 ``advance()`` 会被
    # 拒绝；需要先 ``WorkflowEngine.resume()``，再按需恢复 child ``TaskInstance``。
    SUSPENDED = "suspended"
    # 没有可推进 ``WorkflowStep``，也没有更具体等待原因的诊断状态。正常合法 DAG
    # 不应常见；调用方应检查 ``TaskDefinition``、外部条件和 ``StepExecution`` 快照。
    BLOCKED = "blocked"
    # 所有 ``StepExecution`` 都已 COMPLETED 或 SKIPPED，``output_data`` 已稳定。这是
    # 终态；后续 ``advance()`` 只返回快照，如需重新办理应 ``start()`` 新任务。
    COMPLETED = "completed"
    # 调用方通过 ``WorkflowEngine.cancel()`` 放弃任务后的终态。未终态 child
    # ``TaskInstance`` 和待答交互会被取消，但不会自动回滚已发生的外部副作用；调用方
    # 应检查 effect ledger 并按领域规则安排补偿。
    CANCELLED = "cancelled"
    # Handler 异常、确认被拒绝、必要 child ``TaskInstance`` 失败或运行恢复失败导致的
    # 终态。``WorkflowEngine`` 不会自动重放或重试；调用方应查看 ``error`` 和 effect
    # ledger 和各 ``StepExecution``，修复后通常 ``start()`` 新任务。
    FAILED = "failed"

    @property
    def terminal(self) -> bool:
        """当前状态是否不可再通过正常工作流操作继续推进。"""

        return self in {type(self).COMPLETED, type(self).CANCELLED, type(self).FAILED}


class StepStatus(StrEnum):
    """单个 ``WorkflowStep`` 的生命周期。

    ``PENDING`` 会在直接依赖成功结束后进入就绪队列；``RUNNING`` 会先持久化再调用
    Handler，以便进程中断后仍能恢复。所有等待状态都保留 ``StepExecution`` 的暂存
    数据，等待后续 ``WorkflowEngine.advance()`` 或精确交互回答继续流转。

    ``SKIPPED`` 与 ``COMPLETED`` 都被 ``TaskStatus`` 汇总为成功结束，可以解锁依赖
    当前 ``WorkflowStep`` 的后续节点。
    """

    # ``WorkflowStep`` 尚未执行：正在等待直接依赖全部 COMPLETED 或 SKIPPED。条件满足
    # 后，下一次 ``WorkflowEngine.advance()`` 会调度它。
    PENDING = "pending"
    # 某个 worker 已认领本次尝试，Handler 正在执行。此时不应重复触发；正常完成后会
    # 进入 COMPLETED 或某个等待状态。
    RUNNING = "running"
    # 当前 Node 的 Candidate 已经生成，Evaluator 正在评价；Candidate 尚未进入
    # TaskInstance.output_data，因此依赖本 Node 的后续步骤仍不能开始。
    EVALUATING = "evaluating"
    # ExternalEvaluator 尚未回传当前 Candidate 的评价。恢复任务时必须继续等待同一个
    # evaluation_id，不能重新发送请求或接受旧 Candidate 的迟到结果。
    WAITING_EXTERNAL_EVALUATION = "waiting_external_evaluation"
    # Handler 缺少信息并提出一个或多个 ``InputRequest``。用户逐项回答后，全部关联
    # 交互解决时当前 ``WorkflowStep`` 回到 PENDING 并再次执行。
    WAITING_INPUT = "waiting_input"
    # Handler 已产生暂存结果，但需要 ``ConfirmationRequest``。批准后 COMPLETED；拒绝
    # 后 FAILED，且不会重新调用 Handler。
    WAITING_CONFIRMATION = "waiting_confirmation"
    # HumanEvaluator 已为当前 Node Candidate 创建 ``ReviewRequest``。接受后继续提交，
    # 修改后只重做当前 Node，拒绝后失败。
    WAITING_REVIEW = "waiting_review"
    # Dispatch 已给出允许的候选分支，等待用户选择。选择后会执行对应 Skill，或创建对应
    # child ``TaskInstance``。
    WAITING_SELECTION = "waiting_selection"
    # SUBWORKFLOW 已创建 ``child_task_id``，父 ``WorkflowStep`` 正等待 child
    # ``TaskInstance`` 结束；child 成功则本步骤 COMPLETED，失败或取消则 FAILED。
    WAITING_CHILD = "waiting_child"
    # 当前 ``WorkflowStep`` 已成功结束，结果可供依赖它的后续 ``WorkflowStep`` 使用。
    COMPLETED = "completed"
    # 当前 ``WorkflowStep`` 无法继续，例如 Handler 异常、确认被拒绝、Dispatch 决策失败，
    # 或 child ``TaskInstance`` 失败/取消；通常会使 ``TaskInstance`` 失败。
    FAILED = "failed"
    # 上层执行器明确判定当前 ``WorkflowStep`` 无需执行，但仍按成功结束处理，因此后续
    # 依赖节点可以继续。
    SKIPPED = "skipped"


class SideEffectLevel(StrEnum):
    """Skill 对外部世界影响程度的机器可读声明。

    该枚举是供 Guardrail、审计和执行策略读取的元数据，不会自行授予工具权限或
    阻止 Handler 执行。值从无副作用、只读到写入和不可逆操作，调用方可据此采用
    更严格的确认或授权规则。
    """

    # 纯计算或仅处理任务快照，不访问外部系统。
    NONE = "none"
    # 查询外部系统但不改变其业务状态。
    READ = "read"
    # 会创建、更新或删除外部系统中的业务数据；是否可撤销需由领域补偿策略决定。
    WRITE = "write"
    # 会触发无法由系统可靠撤销的动作，例如发送通知、扣费或提交不可逆指令。
    IRREVERSIBLE = "irreversible"


class TaskExecutionKind(StrEnum):
    """说明一个 ``TaskInstance`` 在 Workflow Convergence 中承担的职责。

    普通 Workflow 仍由 ``DIRECT`` 实例直接执行 DAG；配置 Workflow Convergence 后，
    对外任务是 ``CONVERGENCE_SUPERVISOR``，每一轮 DAG 则使用独立的
    ``WORKFLOW_RUN``。如果没有这层区分，Supervisor 会把自己再次识别为需要收敛的
    Workflow，形成递归创建；或者只能清空同一份 ``steps``，覆盖已经结束的旧轮次。
    ``WorkflowSupervisor``、Repository 和任务列表会共同使用该字段决定推进、关联与
    展示方式。
    """

    DIRECT = "direct"
    CONVERGENCE_SUPERVISOR = "convergence_supervisor"
    WORKFLOW_RUN = "workflow_run"


class InputRequest(BaseModel):
    """步骤无法安全继续时，向下一轮对话暴露的结构化补充信息请求。

    该模型冻结后可作为持久化状态的一部分安全复用。实际答案由调用方合并到
    ``TaskInstance.input_data``，而不是回写到本对象；``WorkflowEngine`` 会把等待中
    ``StepExecution`` 的请求
    投影为任务级 ``pending_inputs``，供 UI 或主 Agent 一次性展示。

    `path` 只是定位和去重缺失事实的类 JSON Pointer，例如 `/topic`；它不是
    `WorkflowInteractionResponse.input_patch` 的字典键。回答时必须按照
    `TaskDefinition.input_model` 的真实对象结构提交 `{"topic": "AI"}`，不能提交
    `{"/topic": "AI"}`。如果混用两种格式，根任务的 Pydantic Model 会把带斜杠的键
    判定为未声明字段。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    # 缺失事实在 input_data 中的稳定定位路径；同一路径的并行请求会去重，格式通常
    # 采用 JSON Pointer 风格，但由领域层自行约定。它只用于定位，不可直接复制为
    # `input_patch` 的键。
    path: str = Field(
        description=(
            "用于标识缺失值的类 JSON Pointer 路径；回答时不得直接作为 "
            "input_patch 的字段名"
        )
    )
    # 供 UI/Agent 原样或经过本地化后展示给用户的追问文本。
    prompt: str = Field(description="向用户展示的追问")
    # ``reason`` 面向审计、Agent 推理或 UI 的辅助说明，不替代用户可见的问题。
    reason: str = Field(description="工作流无法安全继续执行的原因")
    # 标记为敏感时，客户端可使用密码框、脱敏日志或更严格的展示策略。
    sensitive: bool = Field(default=False, description="客户端是否应遮蔽该答案")


class ConfirmationRequest(BaseModel):
    """步骤已产生暂存输出、但提交为完成前需要人工确认的屏障。

    与 ``InputRequest`` 不同，它不要求补充数据；确认通过时 ``WorkflowEngine`` 会将
    该 ``StepExecution`` 已有的
    ``output`` 写入 ``TaskInstance.output_data``，拒绝时则把对应
    ``StepExecution`` 标记为失败。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    # 说明待批准操作或暂存结果的用户可见文本。
    prompt: str
    # 可选的风险、影响范围、外部副作用或撤销成本说明，辅助用户作出判断。
    risk: str = ""


class ReviewDecision(StrEnum):
    """用户通过 ``HumanEvaluator`` 对当前 Candidate 作出的决定。

    ``REVISE`` 只表示当前 Candidate 质量还不够，需要把明确意见交给下一轮 Producer；
    它不再携带跳转目标，也不会重置某一段 DAG。``REJECT`` 则明确结束当前 Loop 并将其
    判为失败。保留三个不同值可以避免把“请修改”和“彻底拒绝”混成同一个布尔值。
    """

    ACCEPT = "accept"
    REVISE = "revise"
    REJECT = "reject"


class ReviewRequest(BaseModel):
    """``HumanEvaluator`` 向用户展示的 Candidate 审核请求。

    本模型只负责人机交互，不再决定 Loop 如何跳转。``HumanEvaluator`` 根据当前
    Candidate 和评价上下文生成 ``prompt``，``LoopController`` 写入
    ``candidate_revision``。用户回答必须原样带回这个版本号，才能拒绝旧页面或旧消息
    对新 Candidate 的迟到操作。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    prompt: str = Field(min_length=1)
    risk: str = ""
    candidate_revision: int = Field(
        ge=1,
        description="LoopController 分配的 Candidate revision。",
    )


class ReviewResponse(BaseModel):
    """用户对 ``ReviewRequest`` 的结构化答复。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    decision: ReviewDecision
    candidate_revision: int = Field(ge=1)
    instructions: str = ""

    @model_validator(mode="after")
    def validate_decision(self) -> ReviewResponse:
        """要求 ``REVISE`` 携带意见，并禁止终结决定夹带不会执行的指令。"""

        instructions = self.instructions.strip()
        if self.decision is ReviewDecision.REVISE and not instructions:
            raise ValueError("revise review response requires instructions")
        if (
            self.decision in {ReviewDecision.ACCEPT, ReviewDecision.REJECT}
            and instructions
        ):
            raise ValueError(
                "accept or reject review response must not include instructions"
            )
        return self


class EvaluatorKind(StrEnum):
    """Evaluator 的实现类别；具体 Python 实现由启动期 Registry 绑定。"""

    RULE = "rule"
    AI = "ai"
    HUMAN = "human"
    EXTERNAL = "external"
    COMPOSITE = "composite"


class EvaluatorRef(BaseModel):
    """在一个 Workflow 自己的 Evaluator Registry 中精确引用一个 Evaluator。"""

    model_config = ConfigDict(frozen=True)

    name: str = Field(min_length=1)
    version: str = Field(default="1", min_length=1)

    @property
    def key(self) -> tuple[str, str]:
        """返回 Registry 查找使用的稳定键。"""

        return (self.name, self.version)


class EvaluationRubric(BaseModel):
    """AI Evaluator 可以使用的一项稳定评分维度。

    ``system_prompt`` 可以解释业务标准，却不能约束模型最终写入 ``scores[*].rubric`` 的
    名称。若没有本合同，模型可能在不同轮次使用 completeness、complete、完整性三个键，
    持久化分数便无法比较。``AIEvaluator`` 会把这些 ID 写入本轮 Tool Schema 的 enum，
    并在服务端再次复核；非 AI Evaluator 不使用该配置。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(
        min_length=1,
        pattern=r"^[a-zA-Z][a-zA-Z0-9_.-]*$",
        description="跨版本统计和比较使用的稳定英文维度 ID。",
    )
    description: str = Field(
        min_length=1,
        description="用通俗语言说明这一维度要检查什么以及高分代表什么。",
    )
    required: bool = Field(
        default=True,
        description="是否要求每次 AI 评价都返回这一维度的分数。",
    )


class EvaluatorDefinition(BaseModel):
    """Evaluator 的版本化静态说明。

    该类只保存可以审计的配置，不保存 Rule、Human 或 External 的 Python callable；这些
    实现由 Evaluator Registry 在启动时绑定。这样持久化数据不会意外序列化函数或模型
    客户端，AI 的模型与 Prompt 版本又能稳定记录。若没有 ``EvaluatorDefinition``，
    ``ConvergencePolicy`` 只能直接持有任意 callable，Catalog 无法检查 Human 升级路径、
    Composite 子项和恢复时所需的精确版本。
    """

    model_config = ConfigDict(frozen=True)

    name: str = Field(min_length=1)
    version: str = Field(default="1", min_length=1)
    kind: EvaluatorKind
    description: str = ""
    # 以下四项仅由 AI Evaluator 的运行器读取。model_name=None 表示使用宿主默认模型。
    model_name: str | None = None
    system_prompt: str | None = None
    prompt_version: str = Field(default="1", min_length=1)
    max_protocol_attempts: int = Field(default=3, ge=1)
    evaluation_rubrics: tuple[EvaluationRubric, ...] = ()
    # CompositeEvaluator 按声明顺序执行这些子 Evaluator；聚合优先级固定为
    # FAIL > ITERATE > NEEDS_HUMAN > ACCEPT，不开放可变策略，避免同一评价历史被不同
    # 进程解释成不同最终结果。
    evaluators: tuple[EvaluatorRef, ...] = ()

    @model_validator(mode="after")
    def validate_kind_configuration(self) -> EvaluatorDefinition:
        """拒绝缺少专属配置或把专属配置放错类别的定义。"""

        if self.kind is EvaluatorKind.AI:
            if self.system_prompt is None or not self.system_prompt.strip():
                raise ValueError("ai evaluator requires system_prompt")
            if self.evaluators:
                raise ValueError("ai evaluator must not declare child evaluators")
            if not self.evaluation_rubrics:
                raise ValueError("ai evaluator requires evaluation_rubrics")
            rubric_ids = [item.id for item in self.evaluation_rubrics]
            if len(rubric_ids) != len(set(rubric_ids)):
                raise ValueError("ai evaluator rubric ids must be unique")
            return self
        if (
            self.system_prompt is not None
            or self.model_name is not None
            or self.evaluation_rubrics
        ):
            raise ValueError("only ai evaluator may declare model configuration")
        if self.kind is EvaluatorKind.COMPOSITE:
            if not self.evaluators:
                raise ValueError("composite evaluator requires child evaluators")
            if len({item.key for item in self.evaluators}) != len(self.evaluators):
                raise ValueError("composite evaluator child references must be unique")
            if any(item.key == self.key for item in self.evaluators):
                raise ValueError("composite evaluator must not reference itself")
        elif self.evaluators:
            raise ValueError("only composite evaluator may declare child evaluators")
        return self

    @property
    def key(self) -> tuple[str, str]:
        """返回 Registry 注册和查找使用的稳定键。"""

        return (self.name, self.version)

    @property
    def ref(self) -> EvaluatorRef:
        """生成可安全放入 ``ConvergencePolicy`` 的精确引用。"""

        return EvaluatorRef(name=self.name, version=self.version)


class EvaluationVerdict(StrEnum):
    """Evaluator 对一版 Candidate 作出的结构化结论。"""

    ACCEPT = "accept"
    ITERATE = "iterate"
    NEEDS_HUMAN = "needs_human"
    FAIL = "fail"


class EvaluationIssueSeverity(StrEnum):
    """一个 ``EvaluationIssue`` 对 Candidate 的影响程度。"""

    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class EvaluationIssue(BaseModel):
    """Evaluator 发现的一项可展示、可供下一轮处理的具体问题。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    code: str = Field(min_length=1)
    message: str = Field(min_length=1)
    path: str | None = None
    severity: EvaluationIssueSeverity | None = None
    suggestion: str | None = None


class ExecutionUsage(BaseModel):
    """一次 Producer 或 Evaluator 执行报告的模型用量。

    ``ExecutionUsage`` 只承担统计和预算判断，不负责向用户收费。Rule 与 Human 通常都
    是零用量；AI 和 External 可以报告 token 与成本。统一模型能让 Node Loop、Workflow
    Loop 和根任务预算使用同一套加总方式。如果没有它，嵌套循环只能各自看局部次数，
    无法限制整棵任务树的模型消耗。
    """

    model_config = ConfigDict(frozen=True)

    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    cost: Decimal = Field(default=Decimal("0"), ge=0)
    currency: str = Field(default="USD", min_length=3, max_length=3)
    # 数值为 0 既可能表示“确实没有使用”，也可能表示 Provider 没有报告。两个显式标记
    # 让启用 token/cost 上限的运行时拒绝未知值，而不是误把未知消耗当作零。
    tokens_reported: bool = False
    cost_reported: bool = False

    @model_validator(mode="after")
    def validate_token_breakdown(self) -> ExecutionUsage:
        """如果同时报告分项和总量，拒绝小于已知分项之和的总量。"""

        known = self.input_tokens + self.output_tokens
        if self.total_tokens < known:
            raise ValueError("total_tokens must include input_tokens and output_tokens")
        return self


class EvaluationOutcome(BaseModel):
    """一次 Evaluator 执行后持久化的完整结论与来源。

    ``LoopController`` 只读取这个模型推进状态，不解析自由文本，也不允许 Evaluator
    直接修改任务。``component_outcomes`` 保存 CompositeEvaluator 的子结果，恢复任务时
    就不必重复执行已经完成的子 Evaluator；没有这份明细，进程中断后可能再次调用外部
    或 AI 评价并产生不一致结果。
    """

    model_config = ConfigDict(frozen=True)

    evaluation_id: str = Field(min_length=1)
    evaluator: EvaluatorRef
    verdict: EvaluationVerdict
    reason: str = Field(min_length=1)
    instructions: str = ""
    issues: tuple[EvaluationIssue, ...] = ()
    scores: dict[str, float] = Field(default_factory=dict)
    confidence: float | None = Field(default=None, ge=0, le=1)
    progress_signature: str | None = None
    candidate_revision: int = Field(ge=1)
    model_name: str | None = None
    prompt_version: str | None = None
    usage: ExecutionUsage = Field(default_factory=ExecutionUsage)
    component_outcomes: tuple[EvaluationOutcome, ...] = ()
    evaluated_at: datetime = Field(default_factory=utc_now)

    @model_validator(mode="after")
    def validate_iteration_guidance(self) -> EvaluationOutcome:
        """保证 ``ITERATE`` 至少给下一轮一项可执行依据。"""

        if (
            self.verdict is EvaluationVerdict.ITERATE
            and not self.instructions.strip()
            and not self.issues
        ):
            raise ValueError("iterate evaluation requires instructions or issues")
        return self


class ExhaustedAction(StrEnum):
    """局部或根 Loop 预算耗尽后的受控处理方式。"""

    FAIL = "fail"
    NEEDS_HUMAN = "needs_human"
    ACCEPT_LAST = "accept_last"


class EvaluatorErrorAction(StrEnum):
    """Evaluator 执行异常后的处理方式；本次不把它当作技术重试。"""

    FAIL = "fail"
    NEEDS_HUMAN = "needs_human"


class ConvergencePolicy(BaseModel):
    """声明一个 Node 或整个 Workflow 如何反复生成并评价 Candidate。

    ``ConvergencePolicy`` 只描述质量循环，不改变 DAG，也不接受运行时跳转目标。
    ``WorkflowStep.convergence`` 让当前 Node 自己重做，``TaskDefinition.convergence``
    则由 ``WorkflowSupervisor`` 创建新的独立 Workflow Run。若没有该模型，人工、规则、
    AI 与 External 的判断只能分别嵌入 Handler，无法共享预算、审计和恢复语义。
    """

    model_config = ConfigDict(frozen=True)

    evaluator: EvaluatorRef
    # 主 Evaluator 返回 NEEDS_HUMAN，或耗尽/异常策略要求人工判断时，使用该引用生成
    # ReviewRequest；它必须在 Catalog 中解析为 Human Evaluator。
    escalation_evaluator: EvaluatorRef | None = None
    # 是否把本层 Loop 上一轮生成的 IterationFeedback 提供给下一轮 Producer。默认 True
    # 让 WorkflowAgent、Dispatch/Subworkflow Agent 和普通 Handler 能按未接受原因继续改进；
    # False 只关闭这条“生产侧投影”，不会删除 IterationRecord.feedback、
    # LoopExecution.latest_feedback 或 EvaluationOutcome，也不会阻止 Evaluator 读取历史
    # 反馈。Node 与 Workflow 各自使用自己的 ConvergencePolicy，因此一层关闭不会覆盖
    # 另一层明确允许的反馈。
    pass_feedback_to_producer: bool = True
    # 必填且包含第一版 Candidate。定义作者必须主动决定上限，框架不猜默认轮数。
    max_iterations: int = Field(ge=1)
    max_elapsed_seconds: float | None = Field(default=None, gt=0)
    max_model_tokens: int | None = Field(default=None, ge=1)
    max_cost: Decimal | None = Field(default=None, gt=0)
    no_progress_limit: int = Field(default=2, ge=1)
    max_side_effect_level: SideEffectLevel = SideEffectLevel.READ
    on_exhausted: ExhaustedAction = ExhaustedAction.NEEDS_HUMAN
    on_evaluator_error: EvaluatorErrorAction = EvaluatorErrorAction.NEEDS_HUMAN

    @model_validator(mode="after")
    def validate_escalation_path(self) -> ConvergencePolicy:
        """需要转人工的静态策略必须明确指定 Human Evaluator。"""

        needs_human = (
            self.on_exhausted is ExhaustedAction.NEEDS_HUMAN
            or self.on_evaluator_error is EvaluatorErrorAction.NEEDS_HUMAN
        )
        if needs_human and self.escalation_evaluator is None:
            raise ValueError(
                "convergence policy that may escalate requires escalation_evaluator"
            )
        return self


class LoopBudget(BaseModel):
    """根任务对整棵嵌套 Loop 共用的安全上限。"""

    model_config = ConfigDict(frozen=True)

    max_total_iterations: int = Field(default=64, ge=1)
    max_elapsed_seconds: float | None = Field(default=None, gt=0)
    max_model_tokens: int | None = Field(default=None, ge=1)
    max_cost: Decimal | None = Field(default=None, gt=0)


class LoopBudgetState(BaseModel):
    """根任务持久化的实际 Loop 消耗和幂等预留。

    Engine 在开始一轮前先把 ``loop_id:iteration_number`` 放进
    ``iteration_reservations``，再增加 ``total_iterations``。即使进程随后崩溃，该轮也
    会保守计入预算，不会因为重复恢复而突破上限。没有预留键，仅保存一个计数会让“已
    扣预算但尚未执行”和“完全没有扣预算”在恢复时无法区分。
    """

    started_at: datetime = Field(default_factory=utc_now)
    iteration_reservations: tuple[str, ...] = ()
    total_iterations: int = Field(default=0, ge=0)
    usage: ExecutionUsage = Field(default_factory=ExecutionUsage)
    updated_at: datetime = Field(default_factory=utc_now)

    @model_validator(mode="after")
    def validate_reservations(self) -> LoopBudgetState:
        """保证每次计数都有唯一、可恢复的预留键。"""

        if len(set(self.iteration_reservations)) != len(self.iteration_reservations):
            raise ValueError("loop iteration reservation keys must be unique")
        if self.total_iterations != len(self.iteration_reservations):
            raise ValueError(
                "total_iterations must equal the number of iteration reservations"
            )
        return self


class LoopScope(StrEnum):
    """Loop 重新执行当前 Node，还是创建新的完整 Workflow Run。"""

    NODE = "node"
    WORKFLOW = "workflow"


class LoopStatus(StrEnum):
    """``LoopExecution`` 的可恢复细粒度生命周期。"""

    IDLE = "idle"
    RUNNING_BODY = "running_body"
    CANDIDATE_READY = "candidate_ready"
    EVALUATING = "evaluating"
    WAITING_EXTERNAL_EVALUATION = "waiting_external_evaluation"
    WAITING_REVIEW = "waiting_review"
    WAITING_CONFIRMATION = "waiting_confirmation"
    ITERATING = "iterating"
    ACCEPTED = "accepted"
    FAILED = "failed"
    EXHAUSTED = "exhausted"
    CANCELLED = "cancelled"


class IterationStatus(StrEnum):
    """一条 ``IterationRecord`` 从 Body 开始到结束的状态。"""

    RUNNING = "running"
    CANDIDATE_READY = "candidate_ready"
    EVALUATING = "evaluating"
    WAITING_EXTERNAL_EVALUATION = "waiting_external_evaluation"
    WAITING_REVIEW = "waiting_review"
    WAITING_CONFIRMATION = "waiting_confirmation"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    FAILED = "failed"
    CANCELLED = "cancelled"


class IterationFeedback(BaseModel):
    """上一版 Candidate 交给下一轮 Producer 的完整改进依据。

    该模型替代旧 ``RevisionFeedback``。它不包含跳转目标，因为 Loop 的范围已经由
    ``LoopScope`` 固定；``previous_candidate`` 与结构化问题一起持久化，保证多轮修改
    不会因 Agent 消息裁剪而退回最初版本。
    """

    model_config = ConfigDict(frozen=True)

    loop_id: str = Field(min_length=1)
    iteration_number: int = Field(ge=1)
    candidate_revision: int = Field(ge=1)
    reason: str = Field(min_length=1)
    instructions: str = ""
    issues: tuple[EvaluationIssue, ...] = ()
    previous_candidate: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)


class ExternalEvaluationRequest(BaseModel):
    """已发给 ExternalEvaluator、等待回调的不可变请求快照。

    ``evaluation_id`` 与 ``candidate_revision`` 共同构成围栏。外部系统即使稍后重复回调，
    Engine 也只能接受当前 Loop 正在等待的同一请求，不能把旧 Candidate 的结果写到新
    一轮。该模型只定义核心服务接口，不假设 HTTP 鉴权或签名方式。
    """

    model_config = ConfigDict(frozen=True)

    evaluation_id: str = Field(min_length=1)
    evaluator: EvaluatorRef
    task_id: str = Field(min_length=1)
    loop_id: str = Field(min_length=1)
    scope: LoopScope
    step_id: str | None = None
    iteration_number: int = Field(ge=1)
    candidate_revision: int = Field(ge=1)
    candidate: dict[str, Any]
    candidate_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    created_at: datetime = Field(default_factory=utc_now)
    expires_at: datetime | None = None

    @model_validator(mode="after")
    def validate_scope(self) -> ExternalEvaluationRequest:
        """Node 请求必须指明 step，Workflow 请求则不能伪造 step。"""

        if self.scope is LoopScope.NODE and self.step_id is None:
            raise ValueError("node external evaluation request requires step_id")
        if self.scope is LoopScope.WORKFLOW and self.step_id is not None:
            raise ValueError(
                "workflow external evaluation request must not have step_id"
            )
        return self


class IterationRecord(BaseModel):
    """一个质量 iteration 的 Candidate、评价和执行来源审计记录。"""

    iteration_number: int = Field(ge=1)
    candidate_revision: int = Field(default=0, ge=0)
    status: IterationStatus = IterationStatus.RUNNING
    body_execution_id: str | None = None
    child_task_id: str | None = None
    candidate: dict[str, Any] = Field(default_factory=dict)
    candidate_hash: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    evaluation: EvaluationOutcome | None = None
    feedback: IterationFeedback | None = None
    usage: ExecutionUsage = Field(default_factory=ExecutionUsage)
    started_at: datetime = Field(default_factory=utc_now)
    completed_at: datetime | None = None

    @model_validator(mode="after")
    def validate_execution_source(self) -> IterationRecord:
        """同一轮不能同时声称由 Node Body 和 child Workflow Run 产生。"""

        if self.body_execution_id is not None and self.child_task_id is not None:
            raise ValueError(
                "iteration record must not have both body_execution_id and child_task_id"
            )
        return self


class LoopExecution(BaseModel):
    """一个 Node Loop 或 Workflow Loop 的完整可恢复状态。

    ``LoopExecution`` 是 ``LoopController``、Evaluator 和 Repository 之间的核心持久化
    契约。Candidate 在接受前只保存在这里，不能写入正式输出；每个旧 iteration 也作为
    ``IterationRecord`` 保留，而不是清空步骤再执行。缺少该模型会让进程恢复时不知道
    正在等外部评价、等人工还是准备下一轮，并可能重复提交 Candidate 或外部操作。
    """

    loop_id: str = Field(default_factory=lambda: str(uuid4()))
    scope: LoopScope
    step_id: str | None = None
    status: LoopStatus = LoopStatus.IDLE
    current_iteration: int = Field(default=0, ge=0)
    candidate_revision: int = Field(default=0, ge=0)
    current_candidate: dict[str, Any] = Field(default_factory=dict)
    candidate_hash: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    accepted_candidate: dict[str, Any] = Field(default_factory=dict)
    post_accept_confirmation_request: ConfirmationRequest | None = None
    iterations: tuple[IterationRecord, ...] = ()
    latest_feedback: IterationFeedback | None = None
    evaluation_id: str | None = None
    evaluation_lease_expires_at: datetime | None = None
    evaluation_last_heartbeat_at: datetime | None = None
    pending_external_request: ExternalEvaluationRequest | None = None
    no_progress_count: int = Field(default=0, ge=0)
    usage: ExecutionUsage = Field(default_factory=ExecutionUsage)
    # 非空表示当前 Loop 已因局部轮次、根预算、时间、token、cost 或无进展上限耗尽。
    # Engine 转入 HumanEvaluator 后仍保留该原因，并据此拒绝 REVISE，避免人工回答绕过
    # 已经生效的硬预算继续创建 iteration。若只把耗尽原因写进瞬时异常，进程恢复后便
    # 无法区分“普通质量审核”和“最后结果裁决”，审计记录也会丢失真正的停止原因。
    exhaustion_reason: str | None = None
    # CompositeEvaluator 每完成一个子项就推进 cursor 并保存 partial_evaluations；崩溃恢复
    # 后只执行剩余子项，已经完成的 Rule/AI/External 不会被重复调用。
    evaluator_cursor: int = Field(default=0, ge=0)
    partial_evaluations: tuple[EvaluationOutcome, ...] = ()
    started_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    completed_at: datetime | None = None

    @model_validator(mode="after")
    def validate_scope(self) -> LoopExecution:
        """Node Loop 必须绑定 step；Workflow Loop 不得伪造一个普通 step。"""

        if self.scope is LoopScope.NODE and self.step_id is None:
            raise ValueError("node loop requires step_id")
        if self.scope is LoopScope.WORKFLOW and self.step_id is not None:
            raise ValueError("workflow loop must not have step_id")
        return self


class StepAgentAction(StrEnum):
    """``WorkflowAgent`` 对一个已就绪 ``WorkflowStep`` 作出的受控决定。

    ``WorkflowEngine`` 已经负责判断 DAG 依赖、租约和任务状态，因此 Agent 不能通过
    此枚举跳转到任意步骤。它只负责判断当前步骤的业务信息是否充分：信息充分时准备
    参数并执行当前唯一允许的 Skill；信息不足时生成 ``InputRequest`` 并停止本轮；
    只有定义明确设置 ``WorkflowStep.allow_skip=True`` 时，模型才能通过当前唯一 Tool
    显式提交 ``SKIP``；只有 ``WorkflowStep.allow_request_input=True`` 时，模型才能
    提交 ``REQUEST_INPUT``。若没有这些受控权限，LLM 的自由文本会直接影响状态机分支，
    既不可审计，也无法在恢复任务时稳定重放。
    """

    # 当前步骤已有足够业务事实；Engine 可以使用 ``arguments`` 调用其固定 Skill。
    EXECUTE = "execute"
    # 当前步骤缺少必要事实；Engine 应转为 WAITING_INPUT，而不是调用 Handler。
    REQUEST_INPUT = "request_input"
    # 当前步骤按定义允许跳过，且模型判定输入与本步骤无关；Engine 不调用 Handler，
    # 而是把步骤记为 SKIPPED。必需步骤绝不能产生这个 Action。
    SKIP = "skip"


class WorkflowAgentMessage(BaseModel):
    """一个 ``TaskInstance`` 专属逻辑 Agent 的可持久化对话记录。

    每个任务实例只有自己的 ``agent_messages``；父子任务不会共享这份记录。跨工作流
    信息只能通过输入快照、子任务 handoff 和子任务输出显式传递，从而避免父 Agent 的
    工具调用、推理上下文或不可信用户文本污染子 Agent。若不保存最小消息记录，下一轮
    LLM 调用会丢失此前的结构化决策，无法在长任务中保持一致的业务语境。

    assistant 消息必须把 ``content`` 与 ``tool_calls`` 分开保存。若把两者再编码成一
    段 JSON 字符串，恢复时只能创建普通文本 ``AIMessage``，模型会看到“文本中描述了
    Tool Call”，而不是 Provider 认可的原生 Tool Call；后续节点便可能模仿这种错误
    格式。该模型是持久化 payload 的新契约，不读取或转换旧的文本摘要结构。
    """

    model_config = ConfigDict(frozen=True)

    # 仅保存用户侧任务快照和 Agent 响应；系统提示由定义版本在调用时重建。
    role: Literal["user", "assistant"]
    # 与 LangChain `AIMessage.content` 对齐。大多数 Provider 返回字符串，也允许返回
    # 结构化 content blocks；两者都原样持久化，不能把 blocks 再包进 JSON 文本。
    content: str | list[str | dict[str, Any]]
    # LangChain 已规范化的原生 Tool Call。user 消息必须显式保存空 tuple；assistant
    # 消息必须恰好包含一次已通过协议校验、且带非空 `id` 的调用。
    # `WorkflowAgent._history_messages()` 会使用这个 `id` 合成紧随 `AIMessage` 的
    # `ToolMessage.tool_call_id`；如果不在持久化边界保证它存在，后续节点就无法构造
    # Provider 接受的完整 Tool Calling 消息对。字段无默认值是有意为之：旧任务中只有
    # content 摘要的消息不能被静默当成新协议恢复。
    tool_calls: tuple[dict[str, Any], ...]
    # 记录所属步骤，方便审计、裁剪历史和排查某次 LLM 决策的来源。
    step_id: str
    # 该消息产生时对应的步骤尝试次数；重试可与历史尝试区分。
    attempt: int = Field(ge=0)
    # assistant 消息保存本次模型响应的标准用量；user 消息使用零值。Engine 据此把
    # WorkflowAgent 的消耗计入根 LoopBudget，而无需重新解析 Provider 私有元数据。
    usage: ExecutionUsage = Field(default_factory=ExecutionUsage)
    created_at: datetime = Field(default_factory=utc_now)

    @model_validator(mode="after")
    def validate_native_tool_calls(self) -> WorkflowAgentMessage:
        """保证持久化角色与原生 Tool Call 结构保持一致。"""

        if self.role == "user":
            if self.tool_calls:
                raise ValueError(
                    "user workflow agent message cannot contain tool_calls"
                )
            return self
        if len(self.tool_calls) != 1:
            raise ValueError(
                "assistant workflow agent message requires exactly one tool_call"
            )
        tool_call = self.tool_calls[0]
        if not isinstance(tool_call.get("name"), str) or not tool_call["name"]:
            raise ValueError("workflow agent message tool_call requires a name")
        if not isinstance(tool_call.get("args"), dict):
            raise ValueError("workflow agent message tool_call args must be an object")
        # 每个 Provider Tool Call 的 `id` 是 assistant 调用与后续 `ToolMessage` 结果
        # 之间唯一可信的关联键。这里选择严格拒绝缺失值，而不是生成替代 ID；否则回放
        # 虽然表面满足消息格式，却无法证明合成结果响应的是原始 Tool Call。
        if not isinstance(tool_call.get("id"), str) or not tool_call["id"]:
            raise ValueError("workflow agent message tool_call requires an id")
        return self


class StepAgentDecision(BaseModel):
    """``WorkflowAgent`` 对当前步骤生成的、必须由 Engine 再次校验的决定。

    ``tool_name`` 与 ``skill_name`` / ``skill_version`` 共同记录当前步骤唯一允许的受控
    Tool。``EXECUTE``、``REQUEST_INPUT`` 和被定义允许的 ``SKIP`` 都表示模型实际调用
    了它；零 Tool Call 永远是协议错误。Engine 会验证这些字段与当前
    ``WorkflowStep`` 完全一致，再决定注入 ``SkillExecutionContext.prepared_input``、
    等待输入或跳过步骤。
    这使 LLM 能从自然语言和任务快照构造业务入参，却不能伪造 task ID、owner、依赖
    输出、租约或执行其他工作流的 Handler。
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    action: StepAgentAction
    tool_name: str = Field(min_length=1)
    skill_name: str = Field(min_length=1)
    skill_version: str = Field(min_length=1)
    # 仅包含当前 Skill 的业务参数；可信运行时上下文由 Engine 单独注入。
    skill_input: dict[str, Any] = Field(default_factory=dict)
    # action 为 REQUEST_INPUT 时必须非空；action 为 EXECUTE 或 SKIP 时必须为空。
    input_requests: tuple[InputRequest, ...] = ()
    # 可展示、可审计的简短业务理由，不作为可执行指令使用。
    decision_reason: str = ""
    # Agent 定义中的模型和 Prompt 版本，用于恢复、审计与灰度排查。
    model_name: str | None = None
    prompt_version: str = "1"

    @model_validator(mode="after")
    def validate_action_payload(self) -> StepAgentDecision:
        if self.action is StepAgentAction.REQUEST_INPUT and not self.input_requests:
            raise ValueError("request_input decision requires input_requests")
        if self.action in {StepAgentAction.EXECUTE, StepAgentAction.SKIP}:
            if self.input_requests:
                raise ValueError(
                    f"{self.action.value} decision must not include input_requests"
                )
        if self.action in {StepAgentAction.REQUEST_INPUT, StepAgentAction.SKIP}:
            if self.skill_input:
                raise ValueError(
                    f"{self.action.value} decision must not include skill_input"
                )
        return self


class DispatchLlmDecision(BaseModel):
    """``WorkflowAgent`` 为一个使用 LLM 的 ``DISPATCH`` 节点生成的受控决定。

    本模型只保存模型通过唯一 Tool 返回的候选和理由，不负责执行目标，也不代表用户已经
    确认。``DispatchCoordinator`` 会把它与 Rule 的确定性结果合并，再按照
    ``DispatchConfirmation`` 决定自动执行、等待用户选择或报告歧义。如果缺少这个窄
    契约，模型自由文本就可能被误当成可执行分支，Rule 的硬过滤也无法得到服务端复核。
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    candidate_id: str = Field(min_length=1)
    decision_reason: str = ""
    model_name: str | None = None
    prompt_version: str = "1"


class SubworkflowHandoffMode(StrEnum):
    """声明一条 Subworkflow 调用边怎样准备 child 业务输入。

    ``MAPPER`` 调用工作流局部注册的确定性 Python Mapper；``LLM`` 才进入
    ``WorkflowAgent.prepare_subworkflow()`` 的唯一 Tool 协议。该选择属于父 Workflow
    到 child Workflow 的调用边，而不属于 child 本身：同一个 child 被不同父步骤调用时，
    完全可以使用不同的数据来源和准备方式。

    如果没有这个显式枚举，运行时只能继续默认调用 LLM，或者根据是否恰好绑定 Mapper
    猜测行为；前者浪费模型调用，后者又会让 Definition 无法准确审计和恢复。
    """

    MAPPER = "mapper"
    LLM = "llm"


class SubworkflowHandoffSource(StrEnum):
    """记录一份已持久化 Subworkflow handoff 决定的真实来源。"""

    MAPPER = "mapper"
    LLM = "llm"


def _validate_subworkflow_handoff_action_payload(
    *,
    action: StepAgentAction,
    child_input: dict[str, Any],
    input_requests: tuple[InputRequest, ...],
) -> None:
    """统一复核 Mapper 临时结果和最终 handoff 决定的 Action 分支。

    ``StepAgentAction`` 同时服务普通 Skill，因此还包含 ``SKIP``。Subworkflow 不能消失，
    只能提交完整 child 输入或明确请求资料。把校验集中在一个函数中，可以防止 Mapper
    Result 与持久化 Decision 对同一字段组合给出不同答案。
    """

    if action not in {StepAgentAction.EXECUTE, StepAgentAction.REQUEST_INPUT}:
        raise ValueError("subworkflow handoff only supports execute or request_input")
    if action is StepAgentAction.REQUEST_INPUT and not input_requests:
        raise ValueError("subworkflow request_input requires input_requests")
    if action is StepAgentAction.EXECUTE and input_requests:
        raise ValueError("subworkflow execute must not include input_requests")
    if action is StepAgentAction.REQUEST_INPUT and child_input:
        raise ValueError("subworkflow request_input must not include child_input")


class SubworkflowInputMapperResult(BaseModel):
    """确定性 Input Mapper 返回给 Runtime 的最小、封闭结果。

    Mapper 只负责根据可信 Context 形成 child 业务输入，或者明确说明还缺哪些用户事实；
    它不能填写 child 身份、模型信息、父子谱系或最终来源。``WorkflowEngine`` 会使用 child
    ``TaskDefinition.input_model`` 重新校验 ``child_input``，再包装成
    ``SubworkflowHandoffDecision``。若直接让 Mapper 返回最终 Decision，领域函数就可以
    伪造 Runtime 已知字段，Mapper 和 LLM 也会形成两套不一致的可信边界。
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    action: StepAgentAction
    child_input: dict[str, Any] = Field(default_factory=dict)
    input_requests: tuple[InputRequest, ...] = ()
    decision_reason: str = Field(min_length=1)

    @model_validator(mode="after")
    def validate_action_payload(self) -> SubworkflowInputMapperResult:
        if not self.decision_reason.strip():
            raise ValueError("subworkflow mapper decision_reason must not be blank")
        _validate_subworkflow_handoff_action_payload(
            action=self.action,
            child_input=self.child_input,
            input_requests=self.input_requests,
        )
        return self


class SubworkflowHandoffDecision(BaseModel):
    """Mapper 或 LLM 准备完成后的统一、可恢复 Subworkflow handoff 快照。

    ``source`` 决定审计元数据的合法形状：Mapper 必须保存精确 ``mapper_name``，LLM 必须
    保存 Prompt 版本。两种来源最后都提交相同的 Action、child 身份和已规范化业务输入，
    因此 ``WorkflowEngine`` 后半段不需要维护两套 child 创建状态机。

    该模型不保存父子谱系字段。``TaskTreeOrchestrator`` 会在 child 的业务
    ``input_model`` 校验完成后注入那些运行时受控值，Mapper 和 LLM 都没有伪造入口。
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    source: SubworkflowHandoffSource
    action: StepAgentAction
    workflow_namespace: str = Field(min_length=1)
    task_name: str = Field(min_length=1)
    definition_version: str = Field(min_length=1)
    child_input: dict[str, Any] = Field(default_factory=dict)
    input_requests: tuple[InputRequest, ...] = ()
    decision_reason: str = Field(min_length=1)
    mapper_name: str | None = Field(default=None, min_length=1)
    model_name: str | None = None
    prompt_version: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def validate_handoff(self) -> SubworkflowHandoffDecision:
        if not self.decision_reason.strip():
            raise ValueError("subworkflow handoff decision_reason must not be blank")
        _validate_subworkflow_handoff_action_payload(
            action=self.action,
            child_input=self.child_input,
            input_requests=self.input_requests,
        )
        if self.source is SubworkflowHandoffSource.MAPPER:
            if self.mapper_name is None:
                raise ValueError("mapper subworkflow handoff requires mapper_name")
            if self.model_name is not None or self.prompt_version is not None:
                raise ValueError(
                    "mapper subworkflow handoff must not carry LLM metadata"
                )
        else:
            if self.mapper_name is not None:
                raise ValueError("LLM subworkflow handoff must not carry mapper_name")
            if self.prompt_version is None:
                raise ValueError("LLM subworkflow handoff requires prompt_version")
        return self


class SkillDefinition(BaseModel):
    """可执行 Skill 的机器可读契约。

    ``input_model`` 是当前 Skill 业务参数的唯一真相来源。业务模块使用 Pydantic
    ``BaseModel`` 声明字段、约束、默认值和自定义 Validator；``WorkflowAgent`` 在绑定
    LLM Tool 时调用 ``input_json_schema()`` 生成提供商可读的 JSON Schema，并在 Handler
    执行前调用 ``normalize_input()`` 做真实的 Pydantic 运行时校验。

    如果没有 ``input_model``，框架只能依赖模型提供商“尽力遵守”Tool schema，无法执行
    ``field_validator``、``model_validator``、默认值填充或类型归一化。因此本版本不再
    接受手写 ``input_schema``；无参数 Skill 也必须显式声明禁止额外字段的空 Model。

    ``description`` 与使用 LangChain ``@tool`` 时函数 docstring 的用途相近：两者
    都可向 LLM 说明 Tool 的能力。在本工作流中，Agent 会显式把
    ``description`` 放入生成的 Tool schema；而 handler 的 Python docstring 只供
    开发者阅读，不会被自动提取或发送给 LLM。两者不能完全等同：使用
    ``@tool(parse_docstring=True)`` 时，LangChain 还可从 docstring 推导参数说明；
    本工作流则以 ``input_model`` 字段上的 ``Field.description`` 承担该职责。

    因此 ``description`` 是函数级 Tool docstring 在本架构中的显式替代品，也是
    可版本化、可审计的模型可见契约；handler docstring 仍适合记录实现细节、业务
    原因和维护说明。内部实现的注释改动不会意外改变 LLM 所看到的 Tool 描述。

    ``name`` 与 ``version`` 组成不可重复的注册表键。``frozen=True`` 防止配置对象
    的字段被重新赋值；Python Model 类只保存在启动期定义和进程内 Registry 中，不会
    写进 ``TaskInstance`` 的持久化 payload。
    """

    model_config = ConfigDict(frozen=True)

    # 在 SkillRegistry 中注册和查询 Handler 的稳定业务名称；与 version 共同决定
    # 精确绑定，不能依赖版本字符串的大小比较。
    name: str = Field(min_length=1)
    # 与 name 共同构成精确注册键；运行中的任务必须仍能解析该版本。
    version: str = Field(min_length=1)
    # 面向定义作者、审计和 Agent 的能力说明，不参与调用分派。
    description: str = ""
    # 当前 Skill 业务参数的 Pydantic Model 类；它既生成 LLM Tool arguments Schema，
    # 也在可信服务端执行完整运行时校验。
    input_model: type[BaseModel]
    # Handler 成功返回 ``SkillCandidate`` 时用于校验完整 output 的 Pydantic Model。
    # 仍在维护的 Workflow 必须显式配置；None 只留给已经退役、没有产品 Tool 入口的
    # ``insurance_coverage_review`` 历史模块。之所以没有在公共类型上强制必填，是为了
    # 遵守“退役模块停止常规修改”的边界，并不表示新增 Skill 可以省略输出合同。
    output_model: type[BaseModel] | None = None
    # Handler 对外部系统可能造成的影响等级，用于审计、确认和 effect ledger 策略。
    side_effect: SideEffectLevel = SideEffectLevel.NONE
    # `WorkflowAgent.prepare_step()` 连同全部 Tool 协议修复调用共享的总预算。该预算只
    # 适用于 `StepAgentMode.REQUIRED`；直接节点不调用模型，也不会虚耗这段时间。它必须
    # 与 `handler_timeout_seconds` 分开，否则慢模型会提前吃掉 Handler 的执行时限，
    # Handler 尚未开始时又会被误报成 Skill 执行超时。
    agent_timeout_seconds: float = Field(default=180.0, gt=0)
    # 参数准备完成后，服务端校验和实际 Python Handler 阶段可使用的独立预算。
    # `StepAgentMode.DISABLED` 只使用这个字段。同步 Handler 即使在线程池中被 asyncio
    # 超时取消也可能继续运行，因此外部 I/O 仍应声明更短的自身时限并保持幂等。
    handler_timeout_seconds: float = Field(default=120.0, gt=0)

    @property
    def key(self) -> tuple[str, str]:
        """返回注册和精确查找使用的 ``(名称, 版本)`` 复合键。"""

        return (self.name, self.version)

    @field_validator("input_model")
    @classmethod
    def validate_input_model(cls, input_model: type[BaseModel]) -> type[BaseModel]:
        """拒绝抽象 ``BaseModel`` 本身以及非 object 的根 Model。

        允许无参数 Skill 并不意味着使用宽松 Schema；业务模块应定义一个
        ``extra="forbid"`` 的空 Model。这样 LLM 只能提交空对象，不能借无参数步骤注入
        未声明字段。``_validate_object_input_model()`` 还会拒绝 array/string
        ``RootModel``，因为 Skill 参数的持久化协议固定为 JSON object。
        """

        return _validate_object_input_model(input_model, contract_name="skill")

    @field_validator("output_model")
    @classmethod
    def validate_output_model(
        cls, output_model: type[BaseModel] | None
    ) -> type[BaseModel] | None:
        """确认正式输出同样是可持久化的 JSON object Model。

        ``SkillCandidate.output`` 的持久化协议固定为 object，不能接受 array/string 根
        Model。这里与 ``input_model`` 共用加载期检查，使错误尽量在 Catalog 装配阶段
        暴露，而不是等 Handler 已经执行完、甚至完成外部写入后才发现结果无法保存。
        """

        if output_model is None:
            return None
        return _validate_object_input_model(output_model, contract_name="skill output")

    def input_json_schema(self) -> dict[str, Any]:
        """为当前 LLM Tool 生成 ``input_model`` 对应的 JSON Schema。

        模型提供商只接收这个可序列化投影；可信服务端仍保留原始 Python Model 类并执行
        Pydantic 校验。两者来自同一契约，可避免手写 Schema 与 Python 业务类型分叉。
        """

        return self.input_model.model_json_schema()

    def normalize_input(self, value: dict[str, Any]) -> dict[str, Any]:
        """校验并规范化 LLM 为当前 Skill 生成的业务参数。

        Skill 参数会把 Pydantic 默认值写入返回结果，因为 Handler 应接收一次完整、确定
        的调用参数。JSON 兼容结果随后进入 ``StepAgentDecision.skill_input`` 和
        ``SkillExecutionContext.prepared_input``。
        """

        validated = self.input_model.model_validate(value)
        return validated.model_dump(mode="json")

    def normalize_output(self, value: dict[str, Any]) -> dict[str, Any]:
        """在 Candidate 进入 Engine 前校验并规范化 Handler 的完整业务输出。

        输出校验发生在 Handler 已经返回之后，因此失败属于 Handler 输出协议错误，
        绝不能被解释成模型输入错误并自动重放 Handler。对 WRITE Skill 尤其重要：外部
        写入可能已经完成，错误地自动重跑会制造重复副作用。``output_model=None`` 只为
        退役历史模块保留；仍在维护的注册项由 Catalog 审计负责禁止该空值。
        """

        if self.output_model is None:
            return value
        validated = self.output_model.model_validate(value)
        # 正式输出是跨步骤和持久化的 wire contract；若 Model 使用 alias 表达历史上已
        # 明确的 JSON key（例如含连字符的统计名称），必须写出 alias，而不是悄悄改成
        # Python 属性名。输入与输出方向因此各自保留自己的显式序列化语义。
        return validated.model_dump(mode="json", by_alias=True)


class WorkflowStepKind(StrEnum):
    """``WorkflowStep`` 的可执行目标类型。

    ``SKILL`` 保持既有的 Python Handler 调用路径；``DISPATCH`` 从静态白名单中选择
    一个目标；``SUBWORKFLOW`` 将创建一项独立、可持久化的 child ``TaskInstance``，
    而不是在 Handler 内隐式递归调用 ``WorkflowEngine``。
    """

    # 直接调用一个版本固定的 Skill Handler。
    SKILL = "skill"
    # 原子创建并推进一个独立、可持久化的子工作流任务。
    SUBWORKFLOW = "subworkflow"
    # 从声明白名单中选出一个固定目标并派发执行；它不会一次选择多个分支。
    DISPATCH = "dispatch"


class StepAgentMode(StrEnum):
    """声明一个 ``WorkflowStep`` 是否需要 LLM Agent 参与参数准备。

    ``WorkflowStepKind`` 决定节点最终执行的是 Skill、Dispatch 还是 Subworkflow；
    ``StepAgentMode`` 只控制普通 Skill 在调用固定 Handler 前是否经过
    ``WorkflowAgent``。把这项选择保存进版本化 DAG，可以让恢复任务、审计记录和执行器
    使用同一份确定性契约；如果只在 Handler 内临时判断，运行时就无法区分“模型本应
    返回决定但失败”和“该节点设计上从未调用模型”。

    Dispatch 是否调用模型由 ``DispatchSelector`` 决定，Subworkflow 则使用自己的
    handoff 协议；二者都不能填写 ``agent_mode``。如果继续给所有节点保存一个默认
    ``REQUIRED``，Rule-only Dispatch 的审计记录就会错误地声称本节点使用过 Agent。
    """

    # 当前 Skill 必须由 WorkflowAgent 调用唯一 Tool，生成结构化执行决定。
    REQUIRED = "required"
    # 当前 Skill 完全跳过 LLM，直接使用受控上下文调用固定 Python Handler。
    DISABLED = "disabled"


class SubworkflowRef(BaseModel):
    """一个命名空间与版本都固定的子工作流定义引用。

    ``workflow_namespace``、``task_name`` 和 ``definition_version`` 共同组成
    ``DefinitionRegistry`` 的精确键。若引用不携带命名空间，不同垂直领域就必须在整个
    进程内协调所有 Workflow 名称，公共 Workflow 也可能因为与垂直领域同名而被错误
    解析。该模型只描述“调用哪个定义”，不会决定 child ``TaskInstance.task_domain``；
    运行时任务领域始终由根任务确定并沿任务树继承。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    # 被调用 Workflow 定义所在的注册命名空间，例如 ``common`` 或 ``insurance``。
    workflow_namespace: str = Field(min_length=1)
    # 被调用子工作流在 DefinitionRegistry 中的稳定名称。
    task_name: str = Field(min_length=1)
    # 子工作流的精确版本，避免父任务恢复时被同名最新定义静默替换。
    definition_version: str = Field(default="1", min_length=1)

    @property
    def key(self) -> tuple[str, str, str]:
        """返回与 ``DefinitionRegistry`` 一致的精确引用键。"""

        return (
            self.workflow_namespace,
            self.task_name,
            self.definition_version,
        )


class SubworkflowHandoffDefinition(BaseModel):
    """一条 Subworkflow 调用边使用的显式 input preparation 策略。

    ``mode`` 没有默认值，Definition 作者必须主动选择确定性 Mapper 或 LLM。使用 Mapper
    时只能填写 ``mapper_name``；使用 LLM 时只能填写可选 ``handoff_prompt``。这项互斥
    校验可以阻止“配置了 Mapper，但运行时仍悄悄调用 LLM”一类隐式组合，也为未来单独
    设计受限的混合模式保留清楚边界。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: SubworkflowHandoffMode
    mapper_name: str | None = Field(default=None, min_length=1)
    handoff_prompt: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def validate_configuration(self) -> SubworkflowHandoffDefinition:
        if self.mapper_name is not None and not self.mapper_name.strip():
            raise ValueError("subworkflow handoff mapper_name must not be blank")
        if self.handoff_prompt is not None and not self.handoff_prompt.strip():
            raise ValueError("subworkflow handoff_prompt must not be blank")
        if self.mode is SubworkflowHandoffMode.MAPPER:
            if self.mapper_name is None:
                raise ValueError("mapper subworkflow handoff requires mapper_name")
            if self.handoff_prompt is not None:
                raise ValueError(
                    "mapper subworkflow handoff must not declare handoff_prompt"
                )
        elif self.mapper_name is not None:
            raise ValueError("LLM subworkflow handoff must not declare mapper_name")
        return self


class SubworkflowCallDefinition(BaseModel):
    """把固定 child 引用与当前父调用边的 handoff 策略组合起来。

    ``SubworkflowRef`` 只回答“调用哪个 child”，``SubworkflowHandoffDefinition`` 只回答
    “怎样形成 child 输入”。二者必须在父 DAG 的同一调用边上冻结，才能让直接
    Subworkflow Step 和 Dispatch 的 Subworkflow 候选共享一套恢复、审计与启动期校验。

    如果把 handoff 策略放进 child ``TaskDefinition``，同一个 child 就无法由不同父步骤
    使用不同 Mapper；如果仍只持久化裸 ``SubworkflowRef``，恢复时又无法知道历史任务
    原本是否应调用 LLM。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    target: SubworkflowRef
    handoff: SubworkflowHandoffDefinition

    @property
    def key(self) -> tuple[str, str, str]:
        """返回固定 child 定义键，供 Registry 和 Catalog 统一解析。"""

        return self.target.key


class DispatchSelector(StrEnum):
    """声明 ``DISPATCH`` 用什么方式形成单一候选结论。

    该枚举只决定选择阶段，不改变被选中 Skill 或 Subworkflow 自己是否使用模型。
    ``RULE_AND_LLM`` 中 Rule 先形成硬性合法集合，LLM 只能在该集合里选择；两者不能
    交换顺序，否则 LLM 可能先看到并推荐一个实际上不允许执行的目标。
    """

    RULE = "rule"
    LLM = "llm"
    RULE_AND_LLM = "rule_and_llm"

    @property
    def uses_rule(self) -> bool:
        """当前 Selector 是否必须调用已注册的 Python Rule。"""

        return self in {type(self).RULE, type(self).RULE_AND_LLM}

    @property
    def uses_llm(self) -> bool:
        """当前 Selector 是否必须调用 ``WorkflowAgent``。"""

        return self in {type(self).LLM, type(self).RULE_AND_LLM}


class DispatchConfirmation(StrEnum):
    """声明 Selector 完成后何时需要用户做最终选择。

    本策略只控制分支选择，不代替写操作授权或领域 Confirmation。把二者混在一起会让
    一个看似普通的派发确认意外成为高风险写入的唯一保护层。
    """

    ALWAYS = "always"
    WHEN_AMBIGUOUS = "when_ambiguous"
    NEVER = "never"


class DispatchResolutionStatus(StrEnum):
    """记录 Selector 是否已经形成唯一结论。"""

    RESOLVED = "resolved"
    AMBIGUOUS = "ambiguous"


class DispatchCandidate(BaseModel):
    """受控 Dispatch 可以选择的一个版本固定目标。

    候选必须是一个已注册 Python Skill 或一个已发布子工作流；它不能携带 Handler、
    Python 表达式或运行时生成的 DAG。``id`` 是 Rule、LLM 建议和用户选择共享的
    稳定标识，精确目标则完整保存在持久化决策中以便审计和恢复。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    # 在当前 Dispatch 白名单内唯一的候选标识，也是 Rule、LLM 和用户提交的值。
    id: str = Field(min_length=1)
    # 供 UI/Agent 解释该分支用途的可展示说明。
    description: str = ""
    # Skill 目标的名称；与 subworkflow 二选一。
    skill: str | None = None
    # skill 非空时所引用的精确 Skill 版本；对子工作流候选不生效。
    skill_version: str = Field(default="1", min_length=1)
    # 子工作流调用目标和 handoff 策略；与 skill 二选一。
    subworkflow: SubworkflowCallDefinition | None = None

    @model_validator(mode="after")
    def validate_target(self) -> DispatchCandidate:
        if self.skill is not None and self.subworkflow is not None:
            raise ValueError("dispatch candidate must declare exactly one target")
        if self.skill is not None:
            if not self.skill.strip():
                raise ValueError("dispatch skill candidate requires a skill")
            return self
        if self.subworkflow is None:
            raise ValueError("dispatch candidate requires a skill or subworkflow")
        return self

    @property
    def is_skill(self) -> bool:
        """候选是否是一个 Python Skill 目标。"""

        return self.skill is not None


class DispatchDefinition(BaseModel):
    """声明一个只会选出一路的受控 Dispatch。

    ``selector`` 和 ``confirmation`` 都没有默认值，定义作者必须分别说明“系统怎样形成
    建议”和“何时交给用户决定”。如果继续使用旧的 ``rule + require_confirmation``
    隐式组合，运行时无法判断 Rule-only 是否应该跳过 LLM，也无法区分歧义确认和始终
    确认。``WorkflowCatalog`` 负责绑定 Rule，``DispatchCoordinator`` 负责运行归约，
    ``WorkflowEngine`` 最后执行唯一目标。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    # 声明期固定的候选白名单，Rule、LLM 或用户都不能跳出该集合。
    candidates: tuple[DispatchCandidate, ...] = Field(min_length=1)
    # 必填的选择方式；不设置默认值可以阻止新定义无意中调用 LLM。
    selector: DispatchSelector
    # 必填的人工确认策略，与 selector 保持正交。
    confirmation: DispatchConfirmation
    # 启动时注册的 Python Rule 名称；只有使用 Rule 的 selector 才允许填写。
    rule_name: str | None = Field(default=None, min_length=1)
    # 只提供给包含 LLM 的 Selector 的补充说明；Rule-only 不允许保存无效配置。
    selector_prompt: str | None = Field(default=None, min_length=1)
    # 需要用户选择时显示的默认问题；动态 Rule 可以为本次运行覆盖它。
    confirmation_prompt: str = Field(
        default="请选择下一步处理方式",
        min_length=1,
    )

    @model_validator(mode="after")
    def validate_configuration(self) -> DispatchDefinition:
        """同时校验候选唯一性和 Selector 对 Rule/Prompt 的要求。"""

        ids = [candidate.id for candidate in self.candidates]
        if len(ids) != len(set(ids)):
            raise ValueError("dispatch candidate ids must be unique")
        if self.selector.uses_rule and self.rule_name is None:
            raise ValueError("rule-based dispatch selector requires rule_name")
        if not self.selector.uses_rule and self.rule_name is not None:
            raise ValueError("llm dispatch selector must not declare rule_name")
        if self.selector is DispatchSelector.RULE and self.selector_prompt is not None:
            raise ValueError("rule-only dispatch must not declare selector_prompt")
        return self


class DispatchDecisionSource(StrEnum):
    """最终选中候选的来源，供审计与 UI 解释。"""

    # 最终选择直接来自已注册 Rule 的确定性结果。
    RULE = "rule"
    # 最终选择来自通过 Rule 白名单校验的 LLM/Agent 建议。
    LLM = "llm"
    # Rule 和 LLM 对同一候选形成一致意见。
    CONSENSUS = "consensus"
    # 最终选择由用户回答 WorkflowInteraction 明确提交。
    USER = "user"
    # ``WorkflowEngine`` 在无需确认且唯一合法候选时自动确定。
    AUTO = "auto"


class DispatchRecommendation(BaseModel):
    """人工选择界面可独立展示的一条 Rule 或 LLM 推荐。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source: DispatchDecisionSource
    candidate_id: str = Field(min_length=1)
    reason: str = ""

    @model_validator(mode="after")
    def validate_source(self) -> DispatchRecommendation:
        if self.source not in {
            DispatchDecisionSource.RULE,
            DispatchDecisionSource.LLM,
        }:
            raise ValueError("dispatch recommendation source must be rule or llm")
        return self


class DispatchDecision(BaseModel):
    """一次 Dispatch 运行的完整、可恢复决定快照。

    本模型同时保存 Selector 输入信号、归约结果和最终选择。Selector 已经运行但等待用户
    时，``resolved_candidate_id`` 可能有值而 ``selected_candidate_id`` 仍为空；恢复时
    必须继续等待同一个 Interaction，不能重新调用 Rule 或 LLM。
    """

    model_config = ConfigDict(extra="forbid")

    selector: DispatchSelector
    confirmation: DispatchConfirmation

    # 当前任务事实经过 Rule 筛选后仍允许执行的完整候选对象快照。
    allowed_candidates: tuple[DispatchCandidate, ...] = Field(min_length=1)
    # 实际参与筛选的 Rule 名称；未配置 Rule 时为空。
    rule_name: str | None = None
    # Rule 给出的筛选或推荐理由，供审计和 UI 解释。
    rule_reason: str = ""
    # LLM/Agent 最初建议的候选 ID；即使不被接受也会保留以便审计。
    llm_candidate_id: str | None = None
    # LLM/Agent 生成该建议时附带的理由。
    llm_reason: str = ""
    # 产生建议的 WorkflowAgent 模型配置，便于 Dispatch 后续执行 Skill 时回放建议来源。
    llm_model_name: str | None = None
    # 产生建议的 Prompt 契约版本；Prompt 演进后可据此审计旧任务的决策环境。
    llm_prompt_version: str | None = None
    # Rule 在合法集合中推荐的候选；Rule 仅过滤、不推荐时为空。
    rule_recommended_candidate_id: str | None = None
    # Selector 是否已经形成唯一结论。
    resolution_status: DispatchResolutionStatus
    # Selector 形成的唯一候选；歧义时为空。
    resolved_candidate_id: str | None = None
    # 唯一结论来自 Rule、LLM、两者共识还是单候选自动归约；歧义时为空。
    resolution_source: DispatchDecisionSource | None = None
    # 面向审计和用户的归约说明；歧义时应清楚说明冲突或缺少推荐。
    resolution_reason: str = ""
    # 已经确定的候选 ID；等待用户选择阶段仍为空。
    selected_candidate_id: str | None = None
    # 与 selected_candidate_id 对应的完整、版本固定候选快照。
    selected_candidate: DispatchCandidate | None = None
    # 记录最终选择来自 Rule、LLM、用户还是自动决策。
    selection_source: DispatchDecisionSource | None = None

    @model_validator(mode="after")
    def validate_resolution(self) -> DispatchDecision:
        """防止歧义状态、唯一结论和最终选择互相矛盾。"""

        ids = [candidate.id for candidate in self.allowed_candidates]
        if len(ids) != len(set(ids)):
            raise ValueError("dispatch decision candidate ids must be unique")
        allowed_ids = set(ids)
        for candidate_id, field_name in (
            (self.rule_recommended_candidate_id, "rule recommendation"),
            (self.llm_candidate_id, "llm decision"),
            (self.resolved_candidate_id, "resolved candidate"),
            (self.selected_candidate_id, "selected candidate"),
        ):
            if candidate_id is not None and candidate_id not in allowed_ids:
                raise ValueError(f"dispatch {field_name} must be allowed")
        if self.resolution_status is DispatchResolutionStatus.RESOLVED:
            if self.resolved_candidate_id is None or self.resolution_source is None:
                raise ValueError("resolved dispatch requires candidate and source")
        elif (
            self.resolved_candidate_id is not None or self.resolution_source is not None
        ):
            raise ValueError("ambiguous dispatch must not carry a resolved candidate")
        if (self.selected_candidate_id is None) != (self.selected_candidate is None):
            raise ValueError("dispatch selected candidate snapshot must be complete")
        if self.selected_candidate is not None:
            if self.selected_candidate.id != self.selected_candidate_id:
                raise ValueError("dispatch selected candidate snapshot does not match")
            if self.selection_source is None:
                raise ValueError("selected dispatch requires selection_source")
        elif self.selection_source is not None:
            raise ValueError("unselected dispatch must not carry selection_source")
        return self


class DispatchSelectionRequest(BaseModel):
    """Dispatch 等待当前用户确认或解决歧义时的持久化展示模型。

    ``recommendations`` 分别保留 Rule 和 LLM 的意见，避免发生冲突时用一段拼接文本
    冒充唯一结论。调用方只能提交 ``candidates`` 中的一个 ID。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    # 引导用户确认或改选的可展示问题文本。
    prompt: str = Field(min_length=1)
    # 用户本次可提交的完整、版本固定候选白名单。
    candidates: tuple[DispatchCandidate, ...] = Field(min_length=1)
    # 推荐优先展示的候选 ID；为空表示没有推荐，不限制用户选择其他合法候选。
    recommended_candidate_id: str | None = None
    # Rule 和 LLM 的原始推荐；可能为空、只有一条或两条冲突意见。
    recommendations: tuple[DispatchRecommendation, ...] = ()
    # Selector 对“为什么需要用户选择”的综合说明。
    reason: str = ""

    @model_validator(mode="after")
    def validate_recommendations(self) -> DispatchSelectionRequest:
        """确保展示层不会推荐不可选择的候选或重复伪造同一来源。"""

        candidate_ids = [candidate.id for candidate in self.candidates]
        if len(candidate_ids) != len(set(candidate_ids)):
            raise ValueError("dispatch selection candidate ids must be unique")
        allowed_ids = set(candidate_ids)
        if (
            self.recommended_candidate_id is not None
            and self.recommended_candidate_id not in allowed_ids
        ):
            raise ValueError("dispatch selection recommendation must be allowed")
        sources = [recommendation.source for recommendation in self.recommendations]
        if len(sources) != len(set(sources)):
            raise ValueError("dispatch selection recommendation sources must be unique")
        if any(
            recommendation.candidate_id not in allowed_ids
            for recommendation in self.recommendations
        ):
            raise ValueError("dispatch selection recommendations must be allowed")
        return self


class InteractionKind(StrEnum):
    """跨轮交互的受控类别。

    这里的类别描述的是调用方应如何回答，而不是具体 UI 控件。审核/批准使用
    ``CONFIRMATION``，Dispatch 的确认或改选使用 ``SELECTION``；未来的外部事件可在
    不破坏该通用读取/投递接口的前提下增加新类别。
    """

    # 请求用户补齐 input_data 中缺少的业务事实。
    INPUT = "input"
    # 请求用户批准或拒绝已经生成的暂存结果或外部动作。
    CONFIRMATION = "confirmation"
    # HumanEvaluator 请求用户接受、修改或拒绝当前 Candidate。
    REVIEW = "review"
    # 请求用户从 Dispatch 持久化候选白名单中选择一个分支。
    SELECTION = "selection"


class InteractionStatus(StrEnum):
    """一个持久化交互记录的生命周期。"""

    # 交互仍可被提交一次合法回答，所属步骤会据此决定是否继续。
    PENDING = "pending"
    # 合法回答已被 `WorkflowEngine` 消费；完全相同的回答可以幂等重放，不同回答不能
    # 覆盖已生效决定。
    RESOLVED = "resolved"
    # 任务/步骤被取消、重试替换或已经结束，交互不再需要也不能再回答。
    CANCELLED = "cancelled"


class WorkflowInteraction(BaseModel):
    """Task 或 Node 向外暴露的一项带稳定 ID 的跨轮交互记录。

    用户答案本身仍写入任务输入或步骤决策，不在本记录中复制可能敏感的原始值；首次
    成功回答只额外保存一个不可逆的规范化指纹，用于判断后续调用是否是完全相同的幂等
    重放。记录因此既能成为 API、Tool 与 UI 共享的展示/审计契约，又不会为了去重再保存
    一份完整 `input_patch`。普通交互的 `id` 在一次 `StepExecution` 尝试中确定生成；
    Review 的 `id` 则由 Loop 和 Candidate revision 确定生成。

    如果没有 `resolved_response_fingerprint`，状态机只能知道交互已经解决，却无法区分
    “同一回答因并行 Tool Call 或网络重试再次到达”和“调用方试图用不同回答覆盖既有
    决定”；前者会产生无意义错误，后者又绝不能被静默接受。
    """

    # 一次步骤尝试内确定性生成的稳定交互 ID，也是提交回答时的唯一定位键。
    id: str = Field(min_length=1)
    # 实际等待回答的任务 ID；树级展示时不得误用根任务 ID 代替它。
    task_id: str = Field(min_length=1)
    # INPUT、SELECTION、普通 Node CONFIRMATION 以及 Node Review 所属步骤。Workflow
    # Review 和 Workflow Candidate 接受后的 CONFIRMATION 都属于 Supervisor，没有普通
    # StepExecution，因此必须为 None，不能伪造一个 result_step_id。
    step_id: str | None = None
    # REVIEW 或 Workflow 级 CONFIRMATION 所属 Loop；普通步骤交互保持为空。
    loop_id: str | None = None
    loop_scope: LoopScope | None = None
    # 决定调用方必须提供输入补丁、批准值还是候选 ID 的交互类别。
    kind: InteractionKind
    # 当前是否仍可回答；解决或取消后的记录保留用于审计。
    status: InteractionStatus = InteractionStatus.PENDING
    # kind 为 INPUT 时唯一非空的用户补充信息请求。
    input_request: InputRequest | None = None
    # kind 为 CONFIRMATION 时唯一非空的批准/拒绝说明。
    confirmation_request: ConfirmationRequest | None = None
    # kind 为 REVIEW 时唯一非空的候选 revision 审阅请求。
    review_request: ReviewRequest | None = None
    # kind 为 SELECTION 时唯一非空的 Dispatch 候选展示请求。
    selection_request: DispatchSelectionRequest | None = None
    # 交互进入待答状态的 UTC 时间，用于稳定排序和超时/审计展示。
    created_at: datetime = Field(default_factory=utc_now)
    # 回答被消费或交互被取消的 UTC 时间；仍待答时为空。
    resolved_at: datetime | None = None
    # 首次成功回答的规范化 SHA-256 指纹。它只用于精确重放比较，不保存回答正文；
    # PENDING/CANCELLED 记录以及尚未由新协议消费的记录保持为 None。
    resolved_response_fingerprint: str | None = Field(
        default=None,
        pattern=r"^[0-9a-f]{64}$",
    )
    # 被取消而非正常回答时的机器可读/可展示原因；正常解决时保持空字符串。
    cancellation_reason: str = ""

    @model_validator(mode="after")
    def validate_request(self) -> WorkflowInteraction:
        """确保类别、唯一请求和已解决回答指纹保持对应。"""

        requests = (
            self.input_request,
            self.confirmation_request,
            self.review_request,
            self.selection_request,
        )
        if sum(request is not None for request in requests) != 1:
            raise ValueError("workflow interaction requires exactly one request")
        if (
            self.resolved_response_fingerprint is not None
            and self.status is not InteractionStatus.RESOLVED
        ):
            raise ValueError(
                "only a resolved workflow interaction may have a response fingerprint"
            )
        if self.kind is InteractionKind.REVIEW:
            if self.review_request is None:
                raise ValueError("review interaction requires review_request")
            if self.loop_id is None or self.loop_scope is None:
                raise ValueError("review interaction requires loop_id and loop_scope")
            if self.loop_scope is LoopScope.NODE and self.step_id is None:
                raise ValueError("node review interaction requires step_id")
            if self.loop_scope is LoopScope.WORKFLOW and self.step_id is not None:
                raise ValueError("workflow review interaction must not have step_id")
            return self
        if (
            self.kind is InteractionKind.CONFIRMATION
            and self.confirmation_request is not None
            and self.step_id is None
        ):
            # Workflow Convergence 的 Candidate 已经被 Evaluator 接受后，确认屏障属于
            # ``CONVERGENCE_SUPERVISOR``，而 Supervisor 不执行 ``result_step_id`` 对应的
            # Step。这里要求 Workflow Loop 身份，既能由 interaction_id 隔离 Candidate
            # revision，也避免为了复用 Node 分支伪造一份不存在的 StepExecution。
            if self.loop_id is None or self.loop_scope is not LoopScope.WORKFLOW:
                raise ValueError(
                    "workflow confirmation interaction requires workflow loop identity"
                )
            return self
        if self.step_id is None:
            raise ValueError(
                "input, selection, or node confirmation interaction requires step_id"
            )
        if self.loop_id is not None or self.loop_scope is not None:
            raise ValueError(
                "only review or workflow confirmation may declare loop identity"
            )
        if self.kind is InteractionKind.INPUT and self.input_request is not None:
            return self
        if (
            self.kind is InteractionKind.CONFIRMATION
            and self.confirmation_request is not None
        ):
            return self
        if (
            self.kind is InteractionKind.SELECTION
            and self.selection_request is not None
        ):
            return self
        raise ValueError("workflow interaction kind does not match its request")


class WorkflowInteractionResponse(BaseModel):
    """对一项 ``WorkflowInteraction`` 的结构化、精确投递答案。

    输入交互接收一个非空 ``input_patch``；确认交互接收 ``approved``；Review 交互
    接收 ``review``；选择交互接收已声明候选的 ``selected_candidate_id``。一个回答
    只能对应一种交互，避免调用方把对一个 child 的答案意外广播给同树其他等待步骤。

    `input_patch` 是合并进 `TaskInstance.input_data` 的普通嵌套对象，字段名必须来自
    当前 `TaskDefinition.input_model`。`InputRequest.path` 中的 `/topic` 只用于定位
    请求，正确回答是 `{"input_patch": {"topic": "AI"}}`，而不是
    `{"input_patch": {"/topic": "AI"}}`。

    第一次成功消费后，`TaskStateController` 会为本 Model 的规范化 JSON 保存不可逆
    指纹。以后相同 `interaction_id` 携带完全相同的 Model 内容属于幂等重放；任何字段
    不同都属于冲突，不能覆盖第一次回答。
    """

    model_config = ConfigDict(frozen=True)

    # 对 INPUT 交互提交的非空增量对象，会按真实字段名深度合并到目标任务 input_data；
    # 不能把 `InputRequest.path` 的类 JSON Pointer 原样用作字典键。
    input_patch: dict[str, Any] | None = Field(
        default=None,
        description=(
            "按 TaskDefinition.input_model 真实字段名组织的输入增量；"
            "不得使用 /topic 之类的 InputRequest.path 作为键"
        ),
    )
    # 对 CONFIRMATION 交互提交的批准结果；True 完成步骤，False 使步骤失败。
    approved: bool | None = None
    # 对 REVIEW 交互提交的接受或修改决定，内含当前候选 revision。
    review: ReviewResponse | None = None
    # 对 SELECTION 交互提交的候选 ID，必须属于该交互保存的候选白名单。
    selected_candidate_id: str | None = None

    @model_validator(mode="after")
    def validate_response(self) -> WorkflowInteractionResponse:
        """拒绝含混或空的统一交互回答。"""

        values = (
            self.input_patch is not None,
            self.approved is not None,
            self.review is not None,
            self.selected_candidate_id is not None,
        )
        if sum(values) != 1:
            raise ValueError("workflow interaction response requires exactly one value")
        if self.input_patch is not None and not self.input_patch:
            raise ValueError(
                "input interaction response requires a non-empty input_patch"
            )
        if (
            self.selected_candidate_id is not None
            and not self.selected_candidate_id.strip()
        ):
            raise ValueError(
                "selection interaction response requires a selected_candidate_id"
            )
        return self


class WorkflowTaskFocus(BaseModel):
    """一个 owner 在某个任务领域与宿主会话范围内主动选中的任务。

    ``scope_id`` 通常是对话 thread ID，也可由宿主映射为其它稳定会话键。焦点不改变
    任务状态、不会触发 Skill，并且可以指向任务树中的任意实际 child，以保证用户
    的下一轮答案能精确投递给真正等待的节点。``task_domain`` 是焦点键的一部分；
    如果缺少它，同一 DeerFlow thread 中后选择的医疗任务会覆盖此前的保险任务焦点，
    ``focused_interactions`` 随后可能把回答投递到错误的垂直领域。
    """

    model_config = ConfigDict(frozen=True)

    # 焦点所属的认证用户；所有焦点读取和写入均以它作为隔离边界。
    owner_id: str = Field(min_length=1)
    # 根任务确定的运行时任务领域；公共 Subworkflow 继承调用方领域而不会改成 common。
    task_domain: str = Field(min_length=1)
    # 宿主会话、前端标签页或对话线程的稳定范围标识。
    scope_id: str = Field(min_length=1)
    # 当前范围中被选中的根或 child ``TaskInstance`` ID，不会改变 ``TaskStatus``。
    task_id: str = Field(min_length=1)
    # 最后一次切换焦点的 UTC 时间，用于并发写入和过期导航诊断。
    updated_at: datetime = Field(default_factory=utc_now)


def workflow_interaction_id(
    *,
    task_id: str,
    kind: InteractionKind,
    step_id: str | None = None,
    attempt: int | None = None,
    loop_id: str | None = None,
    loop_scope: LoopScope | None = None,
    candidate_revision: int | None = None,
    ordinal: int = 0,
) -> str:
    """为普通步骤交互或 Human Review 生成稳定 UUIDv5。

    Review 以及 Workflow Candidate 接受后的 Confirmation 都以
    ``loop_id + loop_scope + candidate_revision`` 为身份，因此 Workflow Convergence
    即使没有 ``step_id`` 也能创建交互；普通交互仍以步骤和 attempt 为身份。两类参数
    不能混用，否则不同生命周期可能生成看似合法但含义冲突的 ID。
    """

    loop_interaction = kind is InteractionKind.REVIEW or (
        kind is InteractionKind.CONFIRMATION and step_id is None
    )
    if loop_interaction:
        if loop_id is None or loop_scope is None or candidate_revision is None:
            raise ValueError(
                "loop interaction id requires loop_id, loop_scope and candidate_revision"
            )
        if candidate_revision < 1:
            raise ValueError("candidate_revision must be positive")
        if (
            kind is InteractionKind.CONFIRMATION
            and loop_scope is not LoopScope.WORKFLOW
        ):
            raise ValueError(
                "task-level confirmation interaction requires workflow loop scope"
            )
        identity = f"loop:{loop_scope.value}:{loop_id}:candidate:{candidate_revision}"
    else:
        if step_id is None or attempt is None:
            raise ValueError("non-review interaction id requires step_id and attempt")
        if attempt < 0:
            raise ValueError("attempt must not be negative")
        if (
            loop_id is not None
            or loop_scope is not None
            or candidate_revision is not None
        ):
            raise ValueError("non-review interaction id must not declare loop identity")
        identity = f"step:{step_id}:attempt:{attempt}"
    return str(
        uuid5(
            NAMESPACE_URL,
            f"business-workflow:{task_id}:{kind.value}:{identity}:{ordinal}",
        )
    )


def workflow_step_idempotency_key(
    *, task_id: str, step_id: str, iteration_number: int
) -> str:
    """为一个 Node 的一个质量 iteration 生成跨技术尝试不变的幂等键。

    ``WorkflowEngine`` 会在首次调度前把这个键写入 ``StepExecution``，并在每次调用
    Handler 时原样传入。同一 iteration 的技术重投继续使用同一个键；Evaluator 要求
    ITERATE 后使用新的 iteration_number，从而允许作者明确放宽 SideEffectLevel 后执行
    新一轮外部操作。它不替代外部系统的原子去重实现。
    """

    if iteration_number < 1:
        raise ValueError("iteration_number must be positive")

    return str(
        uuid5(
            NAMESPACE_URL,
            "business-workflow-idempotency:"
            f"{task_id}:{step_id}:iteration:{iteration_number}",
        )
    )


class DispatchRuleResult(BaseModel):
    """启动期注册的 Python Rule 返回的受控候选集合与可选展示提示。

    ``DispatchRuleResult`` 是领域 Rule 与 ``DispatchCoordinator`` 之间的窄接口：Rule
    可以筛选或推荐定义期已经声明的候选，也可以基于受检任务输入和依赖输出生成本次
    ``DispatchSelectionRequest`` 的展示 prompt，但不能创建候选、执行 Handler 或直接
    改变 ``StepExecution``。如果没有可选 ``confirmation_prompt``，运行时只能展示
    ``DispatchDefinition.confirmation_prompt`` 的静态文本，像教程文章大纲、初稿这类运行期结果就无法在
    用户选择前确定性呈现；如果把动态 prompt 交给 LLM suggestion 的自由 `reason`，
    又无法保证字段完整且会混淆 Rule 与模型的职责。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    # Rule 依据当前任务事实筛选后允许继续参与决策的候选 ID 集合。
    allowed_candidate_ids: tuple[str, ...] = Field(min_length=1)
    # Rule 推荐的候选 ID；必须同时属于 allowed_candidate_ids 才会被采用。
    recommended_candidate_id: str | None = None
    # Rule 的业务判断说明，写入 DispatchDecision 供审计、UI 和 Agent 解释。
    reason: str = ""
    # 可选的本次选择提示。`DispatchCoordinator` 只把它投影到
    # `DispatchSelectionRequest.prompt`，不会把其中内容解释为候选 ID 或执行指令；为空时
    # 继续使用版本化 `DispatchDefinition.confirmation_prompt`。该字段让领域 Rule 能
    # 确定性展示运行期依赖输出，同时保持 Dispatch 白名单和状态迁移由通用协调器控制。
    confirmation_prompt: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def validate_candidates(self) -> DispatchRuleResult:
        """在进入 Coordinator 前拒绝重复 ID 和集合外推荐。"""

        if len(self.allowed_candidate_ids) != len(set(self.allowed_candidate_ids)):
            raise ValueError("dispatch rule candidate ids must be unique")
        if (
            self.recommended_candidate_id is not None
            and self.recommended_candidate_id not in self.allowed_candidate_ids
        ):
            raise ValueError("dispatch rule recommendation must be allowed")
        return self


class WorkflowStep(BaseModel):
    """任务 DAG 中声明一个 Skill、Dispatch 或子工作流调用的不可变节点。

    步骤仅描述拓扑和目标，不保存执行结果。依赖目标是否存在、是否重复及是否形成环，
    需要在拥有完整步骤集合的 ``TaskDefinition`` 中统一验证；子工作流的跨定义引用
    和嵌套环由 ``WorkflowEngine`` / ``WorkflowCatalog`` 在装配期验证。

    使用 ``WorkflowPipeline`` 时，本类是 ``PipelineNode`` 的编译产物：Pipeline 先用
    ``PipelineNode.target`` 表示尚未展开的 Skill、子工作流或 Dispatch，再解析阶段和
    ``after`` 依赖，将其转换为本类明确的 ``kind``、目标字段与 ``depends_on``。
    两者共享稳定 ``id`` 和节点 ``description``；但 ``PipelineNode`` 仅用于 DSL
    构建期，本类会保存到 ``TaskDefinition.steps``，并成为运行、持久化和任务恢复所用
    的版本化契约。也可以绕过 Pipeline 直接创建本类。
    """

    model_config = ConfigDict(frozen=True)

    # 同一 TaskDefinition 内唯一的步骤标识，也是运行时 steps 和输出映射的字典键。
    id: str = Field(min_length=1)
    # 决定本节点是直接执行 Skill、创建子工作流，还是先运行 Dispatch 决策。
    kind: WorkflowStepKind = WorkflowStepKind.SKILL
    # kind 为 SKILL 时必填的 Handler 名称；其他节点类型必须为空。
    skill: str | None = None
    # skill 对应的精确版本；SKILL 外的节点类型不使用该字段。
    skill_version: str = Field(default="1", min_length=1)
    # kind 为 SUBWORKFLOW 时必填的 child 引用与 handoff 策略；其他类型必须为空。
    subworkflow: SubworkflowCallDefinition | None = None
    # kind 为 DISPATCH 时必填的受控候选、Selector 和确认策略定义；其他类型必须为空。
    dispatch: DispatchDefinition | None = None
    # 当前步骤开始前必须成功结束的直接前置步骤 ID；声明顺序不影响依赖语义。
    depends_on: tuple[str, ...] = ()
    # 节点业务用途说明，供配置审阅、UI 和 Agent 理解 DAG，不参与运行分派。
    description: str = ""
    # 是否允许 REQUIRED Agent 通过当前唯一 Tool 显式返回 SKIP。默认 False 让每个
    # 步骤保持必需；零 Tool Call 不再承担业务语义，只会被视为模型协议错误。
    allow_skip: bool = False
    # 是否允许 REQUIRED Agent 在调用 Handler 前主动返回 REQUEST_INPUT。默认 True 保留
    # 普通资料收集节点的能力；纯审核、计算或装配节点应显式设为 False，使 Tool Schema
    # 从源头移除补问分支。如果没有这个 Step 级权限，模型可能因为看到非关键空字段而在
    # 错误节点扩大资料收集范围，随后生成多个无法由领域 Service 安全续接的 Interaction。
    # 该字段只约束 WorkflowAgent 的决定，不禁止 Handler 确定性返回 SkillNeedsInput。
    allow_request_input: bool = True
    # 控制普通 Skill 是否在 Handler 前经过 WorkflowAgent。DISABLED 节点没有
    # StepAgentDecision，也不会创建 Agent 消息，但仍保留完整工作流执行边界。
    agent_mode: StepAgentMode | None
    # 可选的 Node Convergence 策略。Skill、Subworkflow 和 Dispatch 都可以产生 Candidate；
    # 配置后 Candidate 先由 Evaluator 接受，才会提交到正式输出并解锁后续节点。
    convergence: ConvergencePolicy | None = None

    @model_validator(mode="after")
    def validate_target(self) -> WorkflowStep:
        """确保每个节点恰好声明一种可执行目标。"""

        if self.kind is WorkflowStepKind.SKILL:
            if self.skill is None or not self.skill.strip():
                raise ValueError("skill workflow step requires skill")
            if self.subworkflow is not None or self.dispatch is not None:
                raise ValueError(
                    "skill workflow step must not declare subworkflow or dispatch"
                )
            if self.agent_mode is None:
                raise ValueError("skill workflow step requires agent_mode")
        elif self.kind is WorkflowStepKind.SUBWORKFLOW:
            if self.subworkflow is None:
                raise ValueError("subworkflow step requires subworkflow reference")
            if self.skill is not None or self.dispatch is not None:
                raise ValueError("subworkflow step must not declare skill or dispatch")
        elif self.dispatch is None:
            raise ValueError("dispatch workflow step requires dispatch definition")
        elif self.skill is not None or self.subworkflow is not None:
            raise ValueError(
                "dispatch workflow step must not declare skill or subworkflow"
            )
        if self.allow_skip and self.kind is not WorkflowStepKind.SKILL:
            # SKIP 只属于普通 Skill 的显式 Agent 决定。Dispatch 和 Subworkflow 决定
            # DAG 分支或 child 生命周期，若允许它们消失，会让拓扑语义不可预测。
            raise ValueError("only skill workflow steps may allow skip")
        if not self.allow_request_input and self.kind is not WorkflowStepKind.SKILL:
            # Dispatch 和 Subworkflow 分别有自己的选择、handoff 和 REQUEST_INPUT 合同；
            # 复用普通 Skill 的开关会让定义作者误以为这里已经限制了其它协议分支。
            raise ValueError(
                "only skill workflow steps may restrict agent request_input"
            )
        if self.kind is not WorkflowStepKind.SKILL and self.agent_mode is not None:
            raise ValueError("only skill workflow steps may declare agent_mode")
        if self.agent_mode is StepAgentMode.DISABLED and self.allow_skip:
            # DISABLED 节点没有 StepAgentDecision，不能伪造一个 SKIP 决定。确定性的
            # 条件分支应由 Dispatch 或独立节点表达，而不是复用 LLM 专属的 allow_skip。
            raise ValueError("direct workflow steps may not allow agent skip")
        if (
            self.agent_mode is StepAgentMode.DISABLED
            and not self.allow_request_input
        ):
            # DISABLED 节点根本不会创建 StepAgentDecision；允许它配置该开关只会制造一个
            # 看似生效、实际无人读取的字段。Handler 是否返回 SkillNeedsInput 仍由自身逻辑
            # 决定，不属于 allow_request_input 的控制范围。
            raise ValueError(
                "direct workflow steps may not configure agent request_input"
            )
        return self


class WorkflowAgentDefinition(BaseModel):
    """一个 ``TaskDefinition`` 专属逻辑 Agent 的版本化配置。

    该配置只描述模型选择和 Prompt 契约；实际 ``BaseChatModel`` 由宿主通过
    ``WorkflowModelFactory`` 在启动期创建。这样工作流核心无需依赖 DeerFlow 的模型
    配置，同时每个工作流仍拥有独立的逻辑 Agent、消息历史和 Tool scope。若把这项配置
    放在进程全局，父子工作流会隐式复用 Prompt 与能力边界，无法实现隔离。
    """

    model_config = ConfigDict(frozen=True)

    # None 表示由宿主选择默认模型；明确名称可让某个工作流使用专门模型。
    model_name: str | None = None
    # 工作流特有的业务指令。通用安全和受控执行约束由 WorkflowAgent 额外附加。
    system_prompt: str = Field(min_length=1)
    # 是否把根任务冻结的 TaskMemoryContext 加入该 WorkflowAgent 的模型请求。记忆仍会
    # 自动持久化；本开关只控制 AI 可见性，默认关闭可防止新模块被无意发送给所有模型。
    # Python Handler 不受该开关影响，它始终通过 SkillExecutionContext.memory_context
    # 读取可信上下文。需要记忆参与推理的 Workflow 必须在定义中明确开启。
    include_memory_context: bool = False
    # Prompt 发生语义变更时递增，用于审计历史任务使用的 Agent 契约。
    prompt_version: str = Field(default="1", min_length=1)
    # 每次模型调用从任务专属历史中读取的最大消息数，限制长期任务的上下文膨胀。
    max_history_messages: int = Field(default=24, ge=0)
    # 一次步骤准备允许的模型协议尝试总数；默认 3 表示首次响应不合法时最多再进行两次
    # 受控修复调用。`max_protocol_attempts` 只覆盖 Handler 尚未开始前的 Tool 协议窗口，
    # 不负责 Provider 网络重试，也绝不重新执行已经接触业务代码或外部副作用的 Handler。
    # 如果没有这一上限，持续返回 malformed arguments 的模型可能让同一步骤无限占用
    # Worker；如果只允许一次修复，偶发的连续 JSON 序列化错误又会过早终止整个 Workflow。
    max_protocol_attempts: int = Field(default=3, ge=1)


class TaskDefinition(BaseModel):
    """在任务启动前完成校验的不可变、版本化工作流 DAG。

    一个 ``TaskInstance`` 只记录 ``workflow_namespace``、名称和定义版本，而不内嵌
    整张图；恢复时 ``WorkflowEngine`` 用这三个值组成的精确键重新解析定义。因此已
    发布版本的拓扑和步骤标识应保持稳定，行为变更通常应创建新版本而不是改写旧版本。

    ``input_model`` 是根任务输入、跨轮 ``input_patch`` 以及 subworkflow handoff 共同
    使用的 Pydantic 契约。没有这份统一 Model 时，根任务启动、用户补充资料以及 Mapper/
    Agent 创建 child 可能采用不同校验规则，使同一个 ``TaskInstance.input_data`` 在不同
    入口具有不同语义。定义只存在于应用启动期和进程内 Registry；Repository 持久化的是
    定义名称、版本和规范化后的 JSON 输入，不会序列化 Python Model 类。
    """

    model_config = ConfigDict(frozen=True)

    # Workflow 定义在 ``DefinitionRegistry`` 中的命名空间。它解决定义定位和跨领域
    # 依赖问题，不是任务实例的查询隔离条件；后者由 ``TaskInstance.task_domain`` 表示。
    workflow_namespace: str = Field(min_length=1)
    # 工作流在 DefinitionRegistry 中的稳定业务名称。
    name: str = Field(min_length=1)
    # 与 name 共同构成不可变定义键；已运行任务据此恢复原始 DAG。
    version: str = Field(min_length=1)
    # 面向配置作者、运维和 Agent 的任务总体说明。
    description: str = ""
    # ``requires_subject`` 只声明这张 DAG 在创建时必须已经知道“正在处理哪个业务目标”。
    # 它不要求 ``subject_id`` 对应某一份 SubjectMemory 文档；客户档案、订单或病历是否
    # 必须存在，仍由具体领域服务在调用 Workflow 前检查。若缺少这个创建期约束，领域
    # 代码很容易先创建无主体任务，再让某个节点补写身份，导致同一任务前后读取不同主体。
    requires_subject: bool = False
    # 每个工作流独立的 LLM Agent 配置；TaskDefinition 因此不再支持无 Agent 的直接步骤执行。
    agent: WorkflowAgentDefinition
    # 整个任务启动、交互补充和 child handoff 都必须满足的 Pydantic Model。
    input_model: type[BaseModel]
    # 按声明顺序保存的完整 DAG 节点集合；依赖和环由 validate_graph 在加载期校验。
    steps: tuple[WorkflowStep, ...] = ()
    # Workflow Convergence 的静态策略。为空时 TaskInstance 直接执行一次 DAG；非空时
    # 对外 TaskInstance 成为 Supervisor，每轮由独立 Workflow Run 执行这份 DAG。
    convergence: ConvergencePolicy | None = None
    # 配置 Workflow Convergence 时，唯一正式 Candidate 来自这个终点 Step。
    result_step_id: str | None = None
    # result_step_id 输出必须满足的 Pydantic 契约。Evaluator 只能看到校验后的投影。
    result_model: type[BaseModel] | None = None
    # 根任务的全部 Node/Workflow Loop 共用该预算；子任务不另起一份独立总预算。
    loop_budget: LoopBudget = Field(default_factory=LoopBudget)

    @field_validator("input_model")
    @classmethod
    def validate_input_model(cls, input_model: type[BaseModel]) -> type[BaseModel]:
        """拒绝抽象 ``BaseModel`` 本身以及非 object 的任务根 Model。"""

        return _validate_object_input_model(
            input_model,
            contract_name="task",
            reserved_properties=frozenset({"__workflow_parent__"}),
        )

    @field_validator("result_model")
    @classmethod
    def validate_result_model(
        cls, result_model: type[BaseModel] | None
    ) -> type[BaseModel] | None:
        """Workflow 正式结果存在时，要求它使用 JSON object Model。"""

        if result_model is None:
            return None
        return _validate_object_input_model(result_model, contract_name="task result")

    def input_json_schema(self) -> dict[str, Any]:
        """生成 LLM handoff Tool 与其它调用方使用的任务输入 JSON Schema。"""

        return self.input_model.model_json_schema()

    def normalize_input(self, value: dict[str, Any]) -> dict[str, Any]:
        """校验任务业务输入，并保留“字段缺失”和“字段采用默认值”的区别。

        ``exclude_unset=True`` 刻意不把未提交的可选字段写进 ``TaskInstance.input_data``。
        工作流可据此判断事实尚未提供并创建 ``InputRequest``；如果自动写入 ``None`` 或
        空集合，领域代码可能把“未知”误判成“用户明确提供了空值”。
        """

        validated = self.input_model.model_validate(value)
        return validated.model_dump(mode="json", exclude_unset=True)

    def result_json_schema(self) -> dict[str, Any]:
        """返回 Workflow Convergence 正式结果的 JSON Schema。"""

        if self.result_model is None:
            raise ValueError("task definition has no result_model")
        return self.result_model.model_json_schema()

    def normalize_result(self, value: dict[str, Any]) -> dict[str, Any]:
        """在调用 Evaluator 前校验并规范化 Workflow 的唯一正式 Candidate。"""

        if self.result_model is None:
            raise ValueError("task definition has no result_model")
        validated = self.result_model.model_validate(value)
        return validated.model_dump(mode="json")

    @model_validator(mode="after")
    def validate_graph(self) -> TaskDefinition:
        """在配置加载期拒绝重复节点、悬空依赖和任意长度的依赖环。

        先执行局部检查以给出针对性错误，再用深度优先遍历发现长度大于一的环。
        这样不合法图不会在运行时因没有就绪步骤而悄然表现为 ``BLOCKED``。
        """

        ids = [step.id for step in self.steps]
        if len(ids) != len(set(ids)):
            raise ValueError("workflow step ids must be unique")

        known = set(ids)
        for step in self.steps:
            unknown = set(step.depends_on) - known
            if unknown:
                raise ValueError(
                    f"step {step.id!r} has unknown dependencies: {sorted(unknown)}"
                )
            if step.id in step.depends_on:
                raise ValueError(f"workflow dependency cycle includes {step.id!r}")

        # ``visiting`` 表示当前 DFS 路径，重新进入它即可识别回边；``visited``
        # 让共享前置节点只检查一次，同时保持按声明顺序的确定性报错位置。
        visiting: set[str] = set()
        visited: set[str] = set()
        dependencies = {step.id: step.depends_on for step in self.steps}

        def visit(step_id: str) -> None:
            """从一个节点沿其依赖边 DFS，检测回到当前路径的边。"""

            if step_id in visiting:
                raise ValueError(f"workflow dependency cycle detected at {step_id!r}")
            if step_id in visited:
                return
            visiting.add(step_id)
            for dependency in dependencies[step_id]:
                visit(dependency)
            visiting.remove(step_id)
            visited.add(step_id)

        for step_id in ids:
            visit(step_id)

        if self.convergence is None:
            if self.result_step_id is not None or self.result_model is not None:
                raise ValueError(
                    "result_step_id and result_model require workflow convergence"
                )
            return self

        if self.result_step_id is None or self.result_model is None:
            raise ValueError(
                "workflow convergence requires result_step_id and result_model"
            )
        result_step = next(
            (step for step in self.steps if step.id == self.result_step_id), None
        )
        if result_step is None:
            raise ValueError(
                f"workflow result_step_id is unknown: {self.result_step_id!r}"
            )
        if any(self.result_step_id in step.depends_on for step in self.steps):
            raise ValueError("workflow result_step_id must identify a terminal step")
        if result_step.allow_skip:
            raise ValueError("workflow result step must not allow skip")
        return self

    @property
    def key(self) -> tuple[str, str, str]:
        """返回定义注册表和任务恢复使用的精确三元组键。"""

        return (self.workflow_namespace, self.name, self.version)


class WorkflowFailureIssue(BaseModel):
    """一次 Workflow 执行失败中的字段级、可持久化问题。

    本模型只保存向上说明错误所需的稳定信息，不保存完整 Handler 输入或 traceback。
    完整现场由 ``workflow_engine_step_failure`` 日志记录；任务快照则保持体积可控，并让
    Supervisor、父 Subworkflow、Service Runtime 和 Lead Agent 都能读取同一份错误结论。
    如果没有该模型，错误经过任务树传播后只能依赖自由文本，调用方无法可靠定位具体
    产品、字段和允许值。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    reason_code: str = Field(min_length=1)
    path: str = Field(min_length=1)
    message: str = Field(min_length=1, max_length=20_000)
    actual_values: tuple[str, ...] = Field(default=(), max_length=1_000)
    allowed_values: tuple[str, ...] = Field(default=(), max_length=10_000)
    suggestion: str = Field(default="", max_length=20_000)


class WorkflowFailure(BaseModel):
    """从最初失败位置开始、跨整棵任务树保持不变的结构化失败快照。

    ``WorkflowFailure`` 记录真正失败的 Task、Workflow，以及存在时的步骤和 execution
    lease，而不是当前正在向上汇总的父节点。普通 Skill/Dispatch/Subworkflow 创建错误发生
    在具体 ``WorkflowStep``，所以步骤字段必须填写；Workflow Result Contract、Workflow
    Scope Evaluator 和 Supervisor 状态归约发生在任务级，没有真实 DAG Step，相关字段必须
    保持 ``None``，不能伪造一个 ``__workflow__`` 节点。Workflow Run、Convergence
    Supervisor 和普通 Subworkflow 父任务只能复制该对象，不能重新生成一份只有
    “child failed”的摘要。这样根业务服务即使隔着多层 Workflow，仍能指出最深层的原始
    失败位置。

    ``failure_id`` 用于把 Engine、Service Runtime 和 Adapter 的多条日志关联起来；它不
    参与重试或幂等判断。``issues`` 可以为空，用来表达没有更细领域结构的普通 Python
    异常；领域 Handler 应优先抛出 ``WorkflowHandlerExecutionError`` 填充精确问题。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    failure_id: str = Field(default_factory=lambda: str(uuid4()), min_length=1)
    stage: str = Field(min_length=1)
    reason_code: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    workflow_namespace: str = Field(min_length=1)
    workflow_name: str = Field(min_length=1)
    workflow_version: str = Field(min_length=1)
    step_id: str | None = Field(default=None, min_length=1)
    invoked_step_id: str | None = Field(default=None, min_length=1)
    step_kind: WorkflowStepKind | None = None
    agent_mode: StepAgentMode | None = None
    step_attempt: int = Field(ge=0)
    iteration_number: int = Field(ge=1)
    execution_id: str | None = None
    error_type: str = Field(min_length=1)
    message: str = Field(min_length=1, max_length=100_000)
    message_truncated: bool = False
    issues: tuple[WorkflowFailureIssue, ...] = Field(default=(), max_length=1_000)
    created_at: datetime = Field(default_factory=utc_now)

    @model_validator(mode="after")
    def validate_failure_location(self) -> WorkflowFailure:
        """保证 Step 级身份要么完整出现，要么完整缺席。

        Result Contract 和 Workflow Scope Evaluator 没有真实 Step；普通 Handler 失败则
        必须同时说明持久化 Step、实际调用 Step 和类型；普通 Skill 还必须说明 Agent
        模式，Dispatch/Subworkflow 则必须保持为空。允许只填一部分会让日志查询误以为
        任务级错误属于某个节点，也会让父任务传播出无法解释的位置。
        """

        step_fields = (self.step_id, self.invoked_step_id, self.step_kind)
        has_step = self.step_id is not None
        if has_step != all(value is not None for value in step_fields):
            raise ValueError(
                "workflow failure step identity must be fully present or absent"
            )
        if self.step_kind is WorkflowStepKind.SKILL and self.agent_mode is None:
            raise ValueError("skill workflow failure requires agent_mode")
        if self.step_kind is not WorkflowStepKind.SKILL and self.agent_mode is not None:
            raise ValueError("non-skill workflow failure must not carry agent_mode")
        if not has_step and (self.step_attempt != 0 or self.execution_id is not None):
            raise ValueError(
                "task-level workflow failure cannot carry step attempt or execution ID"
            )
        return self


class StepExecution(BaseModel):
    """单个已配置步骤的可序列化执行状态。

    ``TaskInstance.steps`` 以 ``WorkflowStep.id`` 为键保存该模型。它只记录一次
    工作流运行中该节点的当前/最近状态；完整的版本历史由 SQL Repository 的追加式
    审计事件提供。
    """

    # 当前步骤所处的细粒度生命周期；任务 status 由所有步骤状态汇总得出。
    status: StepStatus = StepStatus.PENDING
    # 已经被实际认领并准备调用 Handler 的次数；等待交互本身不额外增加该计数。
    attempts: int = 0
    # 最近一次成功返回的暂存输出；确认、输入补充或子工作流完成前也可能尚未投影。
    output: dict[str, Any] = Field(default_factory=dict)
    # 本步骤已经提交到任务快照的模型 token 与费用。普通 Step 没有 LoopExecution 可供
    # 保存 usage，WORKFLOW_RUN 的 Supervisor 又必须在重启和 CAS 重投后确定性汇总整轮
    # 消耗，因此不能只在某次 advance() 的局部变量中累加。Node Convergence 的逐轮明细
    # 仍以 LoopExecution/IterationRecord 为准；该字段保存步骤级已提交总量，便于统一读取。
    usage: ExecutionUsage = Field(default_factory=ExecutionUsage)
    # 最近一次普通 Skill 或 Dispatch 的 LLM 预处理决定。Subworkflow 可能完全不调用
    # 模型，因此使用下面独立的 subworkflow_handoff_decision 保存来源中立的交接结果。
    agent_decision: StepAgentDecision | DispatchLlmDecision | None = None
    # Mapper 或 LLM 已经形成的完整 child 输入/补充资料决定。恢复时 EXECUTE 可以复用，
    # REQUEST_INPUT 在用户回答后会根据最新业务输入重新准备。
    subworkflow_handoff_decision: SubworkflowHandoffDecision | None = None
    # WAITING_INPUT 时尚未满足的结构化问题集合；全部解决后 ``WorkflowEngine`` 才重新
    # 调度该 ``WorkflowStep``。
    input_requests: tuple[InputRequest, ...] = ()
    # WAITING_CONFIRMATION 时唯一待批准的请求；得到结果后会被清空。
    confirmation_request: ConfirmationRequest | None = None
    # 配置 WorkflowStep.convergence 时保存 Node Loop 的全部状态。Human Review 请求
    # 统一放在 WorkflowInteraction，Candidate、评价和反馈统一放在该 LoopExecution。
    loop: LoopExecution | None = None
    # DISPATCH 运行后的完整筛选、建议和最终选择快照，恢复时不得重新猜测历史决定。
    dispatch_decision: DispatchDecision | None = None
    # WAITING_SELECTION 时面向用户的候选展示请求；选择完成后通常不再保留。
    selection_request: DispatchSelectionRequest | None = None
    # 与本步骤当前等待状态关联的 WorkflowInteraction.id 集合，用于精确校验回答归属。
    interaction_ids: tuple[str, ...] = ()
    # SUBWORKFLOW 原子创建的直接 child ``TaskInstance`` ID；即使 child 终态也保留用于
    # 审计和树展示。
    child_task_id: str | None = None
    # 最近一次从 child_task_id 读取并投影到父步骤的任务汇总状态。
    child_task_status: TaskStatus | None = None
    # Handler、确认、Dispatch 或 child ``TaskInstance`` 失败时记录的简短诊断信息，不存放
    # 完整异常堆栈。
    error: str | None = None
    # Handler 执行失败或 child 失败时保存的强类型根因。父任务只复制最深层对象，不覆盖
    # 原始 Task/Step 身份；完整 Handler 上下文和 traceback 继续只写受限诊断日志。
    failure: WorkflowFailure | None = None
    # 当前或最近一次执行 lease 的随机围栏标识，用于拒绝失租 worker 的晚到结果。
    execution_id: str | None = None
    # 同一 task/step/iteration 跨技术重投保持不变的外部写去重键；质量迭代开始新一轮
    # 时会生成新键，让显式允许的外部操作可以再次发生。
    idempotency_key: str | None = None
    # 当前执行 lease 的 UTC 截止时间；超过后其他推进可将失联步骤恢复为失败。
    lease_expires_at: datetime | None = None
    # worker 最近一次成功续租的 UTC 时间，用于观测长时 Handler 是否仍存活。
    last_heartbeat_at: datetime | None = None
    # 当前/最近一次 Handler 尝试开始的 UTC 时间，是按单次尝试计算超时的基准。
    attempt_started_at: datetime | None = None
    # 本步骤第一次开始尝试的 UTC 时间，保留其历史起点而不会随重试覆盖。
    started_at: datetime | None = None
    # ``StepExecution`` 最后一次被状态机、结果提交或恢复逻辑更新的 UTC 时间。
    updated_at: datetime = Field(default_factory=utc_now)


class TaskInstance(BaseModel):
    """一个所有者及可选业务主体对应的可持久化 ``TaskInstance`` 运行快照。

    ``TaskInstance`` 绑定 ``TaskDefinition`` 的命名空间、名称和版本，并记录根任务
    决定的 ``task_domain``、所有者以及可选的业务/对话关联。``Repository`` 的所有读取
    必须同时带 ``owner_id`` 与 ``task_domain``；前者隔离租户，后者隔离同一租户下的
    垂直任务能力。``revision`` 则让并发对话轮次采用乐观锁，避免较早读取到的快照
    静默覆盖较新的推进结果。
    """

    # ``TaskInstance`` UUID；仅用于定位，授权始终依赖 owner_id 而非该值本身。
    id: str = Field(default_factory=lambda: str(uuid4()))
    # 创建本任务所使用的 Workflow 定义命名空间；恢复定义时与名称、版本共同使用。
    workflow_namespace: str = Field(min_length=1)
    # 根任务确定的运行时领域。所有受管 child 均继承该值，使整棵树能作为一个隔离单元查询。
    task_domain: str = Field(min_length=1)
    # 启动时选定的工作流定义名称。
    task_name: str = Field(min_length=1)
    # 启动时冻结的定义版本；恢复必须使用它而非同名最新版本。
    definition_version: str = Field(min_length=1)
    # 当前实例是普通 DAG、Workflow Convergence 的逻辑 Supervisor，还是 Supervisor
    # 管理的一轮独立 DAG Run。
    execution_kind: TaskExecutionKind = TaskExecutionKind.DIRECT
    # 任务的租户/资源所有者；Repository 的每次读写都必须用它隔离数据。
    owner_id: str = Field(min_length=1)
    # 可选的领域主体标识，例如客户或订单，用于业务筛选而非 DAG 调度。
    subject_id: str | None = None
    # 根任务绑定主体时由 TaskMemoryCoordinator 自动采集的结构化记忆上下文。字段本身
    # 是新断代持久化契约，因此没有默认值：旧 payload 缺少它时应明确无法恢复，而不是
    # 被静默解释成“该任务没有记忆”。Subworkflow 和 WORKFLOW_RUN 显式保存 None，执行
    # 时由 WorkflowEngine 通过 root_task_id 读取根任务的冻结上下文，不复制大块数据。
    memory_context: TaskMemoryContext | None
    # 可选的宿主对话/会话线程标识，用于导航、列表筛选和 UI 关联。
    thread_id: str | None = None
    # 受管 child ``TaskInstance`` 的直接父 ``TaskInstance`` ID；根任务为空。
    parent_task_id: str | None = None
    # 创建该 child ``TaskInstance`` 的父 ``WorkflowStep`` ID；与 parent_task_id 同时存在时
    # 才构成受管调用边。
    parent_step_id: str | None = None
    # WORKFLOW_RUN 所属 Supervisor。它不是业务 Subworkflow 父子边，因此不会增加 depth。
    supervisor_task_id: str | None = None
    # WORKFLOW_RUN 在所属 Supervisor 中的质量轮次，从 1 开始。
    workflow_iteration: int | None = Field(default=None, ge=1)
    # 当前 child 是父 Node Loop 的哪一轮创建的；普通非循环 Subworkflow 可以为空。
    parent_iteration: int | None = Field(default=None, ge=1)
    # 整棵受管 ``TaskInstance`` 树的根 ID；根任务等于自身，便于跨层查询和传播限制。
    root_task_id: str | None = None
    # 相对根任务的层级，根为 0；用于子工作流深度限制和树形诊断。
    depth: int = Field(default=0, ge=0)
    # 所有步骤汇总得出的对外任务生命周期，或由 suspend/cancel 显式设置。
    status: TaskStatus = TaskStatus.READY
    # 跨对话轮次累积的任务输入事实；精确输入交互会将 patch 深度合并到此处。
    input_data: dict[str, Any] = Field(default_factory=dict)
    # 已成功完成步骤按步骤 ID 投影出的稳定输出，不包含仅暂存或失败步骤的结果。
    output_data: dict[str, Any] = Field(default_factory=dict)
    # Workflow 对外公开的正式结果。Supervisor 只在 Candidate 评价和可选确认都通过后写入；
    # 它与 WORKFLOW_RUN 内部的 output_data 分开，父 Subworkflow 不需要看到整张内部 DAG。
    result_data: dict[str, Any] = Field(default_factory=dict)
    # Workflow Candidate 被 Evaluator 接受后仍需确认时，Supervisor 在这里保存确认屏障。
    result_confirmation_request: ConfirmationRequest | None = None
    # 只有 CONVERGENCE_SUPERVISOR 保存 Workflow Scope 的 LoopExecution。
    workflow_loop: LoopExecution | None = None
    # WORKFLOW_RUN 接收上一轮 Workflow Candidate 的改进意见；第一轮为空。
    workflow_feedback: IterationFeedback | None = None
    # 只在整棵任务树根实例保存共享预算状态，所有 child 和 Workflow Run 通过
    # root_task_id 定位并原子更新它。
    loop_budget_state: LoopBudgetState | None = None
    # 当前 TaskInstance 专属 Agent 的有限消息历史；父子任务不共享此字段。
    agent_messages: tuple[WorkflowAgentMessage, ...] = ()
    # 每个声明步骤的运行时快照，键必须等于 WorkflowStep.id。
    steps: dict[str, StepExecution] = Field(default_factory=dict)
    # 全部跨轮交互审计记录，键等于交互 ID；已解决/取消记录也必须保留。
    interactions: dict[str, WorkflowInteraction] = Field(default_factory=dict)
    # 当前仍待答交互的按时间排序缓存投影，仅供读取展示，不能作为提交来源修改。
    pending_interactions: tuple[WorkflowInteraction, ...] = ()
    # 当前所有 WAITING_INPUT 步骤的去重请求视图，仅供展示，不保存用户答案。
    pending_inputs: tuple[InputRequest, ...] = ()
    # 当前 Dispatch 选择请求的任务级展示视图；精确回答仍必须使用 pending_interactions。
    pending_selections: tuple[DispatchSelectionRequest, ...] = ()
    # 调用 suspend 时记录的业务原因；恢复成功后清空，不等同于失败错误。
    suspension_reason: str | None = None
    # 任务汇总级最近失败诊断，便于调用方展示；详情仍应查看具体步骤和 effect ledger。
    error: str | None = None
    # 整棵受管任务树当前终态失败的最深层结构化根因。Workflow Run、Supervisor 和父
    # Subworkflow 传播时必须保留同一 failure_id，不能用父节点摘要覆盖它。
    failure: WorkflowFailure | None = None
    # Repository 成功保存时递增的乐观锁版本，调用方不可自行推断或修改。
    revision: int = 0
    # ``TaskInstance`` 首次创建并写入存储的 UTC 时间。
    created_at: datetime = Field(default_factory=utc_now)
    # 任务完整快照最近一次成功保存的 UTC 时间。
    updated_at: datetime = Field(default_factory=utc_now)

    @model_validator(mode="after")
    def validate_execution_identity(self) -> TaskInstance:
        """校验 Subworkflow 边与 Supervisor/Run 边没有混用。"""

        if (self.parent_task_id is None) != (self.parent_step_id is None):
            raise ValueError("parent_task_id and parent_step_id must appear together")
        if self.parent_iteration is not None and self.parent_task_id is None:
            raise ValueError("parent_iteration requires a parent task relationship")
        if self.root_task_id is None:
            # 构造根任务时省略 root_task_id 是正常便捷写法；持久化前在这里固定为自身。
            self.root_task_id = self.id
        if self.memory_context is not None:
            if self.root_task_id != self.id:
                raise ValueError("only a root task may persist memory_context")
            if self.subject_id != self.memory_context.subject_id:
                raise ValueError("task subject_id must match memory_context subject_id")
        if self.execution_kind is TaskExecutionKind.WORKFLOW_RUN:
            if self.supervisor_task_id is None or self.workflow_iteration is None:
                raise ValueError(
                    "workflow run requires supervisor_task_id and workflow_iteration"
                )
            if self.workflow_loop is not None:
                raise ValueError("workflow run must not own workflow_loop")
            if self.parent_task_id is not None:
                raise ValueError(
                    "workflow run uses supervisor relationship, not parent task relationship"
                )
        else:
            if (
                self.supervisor_task_id is not None
                or self.workflow_iteration is not None
            ):
                raise ValueError(
                    "only workflow run may declare supervisor relationship"
                )
            if self.workflow_feedback is not None:
                raise ValueError("only workflow run may carry workflow_feedback")
        if self.execution_kind is TaskExecutionKind.CONVERGENCE_SUPERVISOR:
            if self.workflow_loop is None:
                raise ValueError("convergence supervisor requires workflow_loop")
            if self.steps:
                raise ValueError(
                    "convergence supervisor must not execute workflow steps"
                )
        elif self.workflow_loop is not None:
            raise ValueError("only convergence supervisor may own workflow_loop")
        return self

    @classmethod
    def from_definition(
        cls,
        definition: TaskDefinition,
        *,
        task_domain: str,
        owner_id: str,
        subject_id: str | None = None,
        memory_context: TaskMemoryContext | None = None,
        thread_id: str | None = None,
        parent_task_id: str | None = None,
        parent_step_id: str | None = None,
        root_task_id: str | None = None,
        depth: int = 0,
        input_data: dict[str, Any] | None = None,
        task_id: str | None = None,
        execution_kind: TaskExecutionKind | None = None,
        supervisor_task_id: str | None = None,
        workflow_iteration: int | None = None,
        parent_iteration: int | None = None,
        workflow_feedback: IterationFeedback | None = None,
    ) -> TaskInstance:
        """依据已验证 ``TaskDefinition`` 创建尚未执行的 ``READY`` ``TaskInstance``。

        此工厂先用 ``TaskDefinition.input_model`` 校验并规范化业务输入，再把定义的
        ``workflow_namespace`` 与调用方给出的 ``task_domain`` 分别写入实例，最后建立
        每个步骤的 ``PENDING`` 状态。它不会注册、持久化或调用 Handler，这些职责分别
        属于 ``WorkflowEngine.start``、Repository 和 ``WorkflowEngine.advance``。根任务
        由应用服务显式给出 ``task_domain``；child 则由 ``TaskTreeOrchestrator`` 传入父
        任务的同一值，避免公共 Workflow 改变整棵任务树的运行时隔离边界。
        """

        resolved_task_id = task_id or str(uuid4())
        resolved_kind = execution_kind or (
            TaskExecutionKind.CONVERGENCE_SUPERVISOR
            if definition.convergence is not None
            else TaskExecutionKind.DIRECT
        )
        if (
            definition.convergence is None
            and resolved_kind is not TaskExecutionKind.DIRECT
        ):
            raise ValueError(
                "task without workflow convergence must use direct execution"
            )
        if (
            definition.convergence is not None
            and resolved_kind is TaskExecutionKind.DIRECT
        ):
            raise ValueError(
                "task with workflow convergence must use supervisor or workflow run"
            )
        normalized_subject_id: str | None = None
        if subject_id is not None:
            if not isinstance(subject_id, str):
                raise TypeError("subject_id must be a string")
            normalized_subject_id = subject_id.strip()
            if not normalized_subject_id:
                raise ValueError("subject_id must not be empty")
        if definition.requires_subject and normalized_subject_id is None:
            # 所有根任务、Subworkflow child 和 Workflow Convergence Run 最终都经过
            # ``TaskInstance.from_definition``。把检查放在统一工厂，而不是只放在
            # ``WorkflowEngine.start``，可以防止某条内部创建路径漏掉主体约束。
            raise ValueError(
                f"workflow {definition.name!r} requires a subject at task creation"
            )
        normalized_input = definition.normalize_input(input_data or {})
        resolved_root_task_id = root_task_id or resolved_task_id
        owns_root_budget = (
            resolved_root_task_id == resolved_task_id and supervisor_task_id is None
        )
        return cls(
            id=resolved_task_id,
            workflow_namespace=definition.workflow_namespace,
            task_domain=task_domain,
            task_name=definition.name,
            definition_version=definition.version,
            execution_kind=resolved_kind,
            owner_id=owner_id,
            subject_id=normalized_subject_id,
            memory_context=memory_context,
            thread_id=thread_id,
            parent_task_id=parent_task_id,
            parent_step_id=parent_step_id,
            supervisor_task_id=supervisor_task_id,
            workflow_iteration=workflow_iteration,
            parent_iteration=parent_iteration,
            root_task_id=resolved_root_task_id,
            depth=depth,
            input_data=normalized_input,
            steps=(
                {}
                if resolved_kind is TaskExecutionKind.CONVERGENCE_SUPERVISOR
                else {step.id: StepExecution() for step in definition.steps}
            ),
            workflow_loop=(
                LoopExecution(scope=LoopScope.WORKFLOW)
                if resolved_kind is TaskExecutionKind.CONVERGENCE_SUPERVISOR
                else None
            ),
            workflow_feedback=workflow_feedback,
            loop_budget_state=(LoopBudgetState() if owns_root_budget else None),
        )


class EvaluationContext(BaseModel):
    """Evaluator 每次运行时获得的只读 Candidate 与任务快照。

    该模型把 Evaluator 所需数据收在一个窄接口中，不把 ``WorkflowEngine``、Repository
    或状态迁移方法交给 Evaluator。这样 Rule、AI、Human、External 和 Composite 都只能
    返回 ``EvaluationOutcome``，不能自行提交输出或改变 Loop。如果没有这个边界，某个
    Evaluator 可以绕过 Candidate revision 围栏，直接改动活跃任务。
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    task: TaskInstance
    # 根任务冻结的主体记忆。child 和 WORKFLOW_RUN 自身不复制该字段，由 Engine 在执行
    # Evaluator 前通过 root_task_id 读取并投影；没有装配目录或该任务本来不需要主体时为
    # None。需要主体的 Workflow 在 Task 创建前已经完成绑定，不存在节点执行中后绑定。
    memory_context: TaskMemoryContext | None
    step: WorkflowStep | None = None
    loop: LoopExecution
    candidate: dict[str, Any]
    candidate_revision: int = Field(ge=1)
    iteration_feedback: IterationFeedback | None = None
    input_data: dict[str, Any] = Field(default_factory=dict)
    dependency_outputs: dict[str, dict[str, Any]] = Field(default_factory=dict)
    evaluation_id: str = Field(min_length=1)

    @model_validator(mode="after")
    def validate_scope(self) -> EvaluationContext:
        """Node Evaluation 必须有 step，Workflow Evaluation 必须没有 step。"""

        if self.loop.scope is LoopScope.NODE and self.step is None:
            raise ValueError("node evaluation context requires step")
        if self.loop.scope is LoopScope.WORKFLOW and self.step is not None:
            raise ValueError("workflow evaluation context must not have step")
        if self.candidate_revision != self.loop.candidate_revision:
            raise ValueError(
                "evaluation context candidate_revision must match loop candidate_revision"
            )
        return self


class SkillExecutionResult(BaseModel):
    """Skill Handler 正常返回分支的共同基类。

    Handler 只能返回 ``SkillNeedsInput`` 或 ``SkillCandidate``，失败继续通过抛异常表达。
    旧的多个可空字段存在隐含优先级，Handler 同时填入 Input、Confirmation 和 Review 时
    Engine 只能猜应走哪条路；使用明确子类后，每次成功返回只有一种语义。该基类保留
    ``isinstance`` 边界，便于 SkillRegistry 拒绝普通 dict 或其它任意对象。
    """

    model_config = ConfigDict(frozen=True)

    # Handler 内部若自行调用模型，应通过该字段显式报告用量；框架看不到的调用不会猜测。
    usage: ExecutionUsage = Field(default_factory=ExecutionUsage)

    @model_validator(mode="after")
    def reject_direct_base_instance(self) -> SkillExecutionResult:
        """禁止直接实例化没有明确分支语义的基类。"""

        if type(self) is SkillExecutionResult:
            raise ValueError(
                "use SkillNeedsInput or SkillCandidate instead of SkillExecutionResult"
            )
        return self


class SkillNeedsInput(SkillExecutionResult):
    """当前 iteration 缺少业务事实，回答后继续同一 iteration。

    ``continuation_state`` 保存 Handler 已经计算、但尚不能作为正式 Candidate 提交的中间
    状态。Engine 会把它暂存在 ``StepExecution.output``，不会投影到
    ``TaskInstance.output_data``；用户回答后，同一个 Handler 可以继续读取它。若没有
    这个字段，多轮 Input 每次都只能从头计算，像“先补 a、再补 b”的流程也可能丢掉已
    经确认的 a 或并发合并基准。
    """

    kind: Literal["needs_input"] = "needs_input"
    requests: tuple[InputRequest, ...] = Field(min_length=1)
    continuation_state: dict[str, Any] = Field(default_factory=dict)


class SkillCandidate(SkillExecutionResult):
    """Handler 已经产生一版 Candidate，等待评价或直接提交。

    ``post_accept_confirmation_request`` 不会在 Handler 返回后立刻展示。配置
    Convergence 时，Engine 必须先让 Evaluator 接受 Candidate，再创建 Confirmation
    交互；拒绝确认仍使步骤失败，不会启动新的质量 iteration。
    """

    kind: Literal["candidate"] = "candidate"
    output: dict[str, Any] = Field(default_factory=dict)
    post_accept_confirmation_request: ConfirmationRequest | None = None


class SkillExecutionContext(BaseModel):
    """``WorkflowEngine`` 调用一个 Skill Handler 时提供的隔离上下文快照。

    当前模型本身不是冻结对象，但 Handler 应将其视为只读输入：``WorkflowEngine``
    在调度前为
    ``task``、``input_data`` 和 ``dependency_outputs`` 创建深拷贝，直接修改这些值
    不会写回持久化任务。Handler 必须通过 ``SkillNeedsInput`` 或 ``SkillCandidate``
    表达正常返回；失败仍通过异常交给 Engine 现有失败逻辑。
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    # 本波调度开始时的完整任务深拷贝，只读使用，修改不会写回 Repository。
    task: TaskInstance
    # 当前任务树根实例冻结的结构化主体记忆。它与 input_data 分开，Handler 修改本副本
    # 也不会写回正式记忆或根任务；需要写正式数据时仍必须调用具体领域模块。
    memory_context: TaskMemoryContext | None
    # 当前唯一被允许执行的定义节点；Handler 不应自行跳转到其他步骤。
    step: WorkflowStep
    # 调度时复制的跨轮任务输入快照，包含此前已精确回答的业务事实。
    input_data: dict[str, Any]
    # 仅包含当前步骤直接依赖的完成输出，键为依赖步骤 ID。
    dependency_outputs: dict[str, dict[str, Any]]
    # LLM 为当前固定 Skill 构造并经 Engine 校验的业务参数；不包含可信运行时身份或租约。
    prepared_input: dict[str, Any] = Field(default_factory=dict)
    # 生成 prepared_input 的完整受控决定，供 Handler 解释业务理由但不得绕过 Engine 状态机。
    agent_decision: StepAgentDecision | None = None
    # 当前 Producer 获准看到的最近一层改进意见。Node 反馈比外层 Workflow 反馈更具体，
    # 因此在两者都允许传递时优先使用 Node；首次 iteration、没有反馈或对应
    # ConvergencePolicy.pass_feedback_to_producer=False 时可以为 None。它不进入
    # TaskInstance.input_data，因为评价意见不是客户业务事实。
    iteration_feedback: IterationFeedback | None = None
    # 质量 iteration 编号与技术 attempts 分开；Input 回答后重做 Handler 仍保持同一编号。
    iteration_number: int = Field(default=1, ge=1)
    # 本次 lease 的随机执行标识，供日志、effect ledger 和执行结果围栏关联。
    execution_id: str = ""
    # 同一 task/step/iteration 稳定的去重键，外部写操作应使用它抵御技术重投。
    idempotency_key: str = ""
    # 本次调用可用的 effect 账本门面；它是连接 Repository 的运行时 capability，不是
    # 可持久化业务数据。``exclude=True`` 只保证 ``model_dump()`` 等序列化投影不展示
    # 该对象，不代表 Pydantic 深拷贝时会自动跳过它；实际 Handler 上下文必须由
    # ``WorkflowAgent._build_handler_context()`` 保留同一引用。若把 SQL ledger 当作普通
    # 字段深拷贝，会沿 ``async_sessionmaker`` 进入 DBAPI module 并触发 pickle 错误。
    # 缺省为 ``None`` 表示宿主没有为本次执行提供外部 effect 能力。
    effect_ledger: Any | None = Field(default=None, exclude=True, repr=False)


class WorkflowModelContextProjectionSource(BaseModel):
    """节点模型输入投影器可以读取的、没有执行能力的权威快照。

    ``WorkflowModelContextProjectionSource`` 只服务于 REQUIRED Skill 的模型输入整理。
    ``WorkflowAgent`` 会从完整 ``SkillExecutionContext`` 中复制出这里列出的数据，再交给
    当前 Skill 绑定的确定性 projector。projector 可以选择字段、建立短引用和生成汇总，
    但拿不到 ``effect_ledger``、Handler、Repository、模型客户端或其它可执行对象。

    这层公共合同很重要：如果领域 projector 直接接收 ``SkillExecutionContext``，它就能
    无意中依赖租约、执行能力或模型准备结果，模型输入整理会和运行时控制混在一起；如果
    没有 projector，完整 ``input_data``、``dependency_outputs`` 和上一轮 Candidate 又会在
    每个节点重复进入 Prompt。投影结果只改变模型看见什么，Handler 后续仍接收原始完整
    ``SkillExecutionContext``，权威 Task 快照和审计数据不会被删减。

    ``frozen=True`` 禁止替换字段，内部字典也由 ``WorkflowAgent`` 深拷贝后创建。Python
    无法递归冻结任意业务对象，因此 projector 仍必须把它当作只读数据；返回值必须是该
    Skill 声明的封闭 Pydantic Model。projector 一旦失败，运行时会在调用模型前停止，
    不能回退发送完整输入，否则最需要控制 Prompt 的故障路径反而会泄漏大上下文。
    """

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        arbitrary_types_allowed=True,
    )

    # 以下身份字段只用于选择正确的业务投影逻辑和生成稳定证据，不允许 projector 改写
    # Task，也不会作为可执行的 owner/lease 凭据使用。
    workflow_namespace: str = Field(min_length=1)
    task_name: str = Field(min_length=1)
    definition_version: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    root_task_id: str | None = None
    step: WorkflowStep
    # ``input_data``、``dependency_outputs`` 与 ``current_step_output`` 都来自本次调度的
    # 深拷贝。它们是 projector 的权威来源，但不是最终模型可见结构。
    input_data: dict[str, Any]
    dependency_outputs: dict[str, dict[str, Any]]
    dependency_statuses: dict[str, StepStatus]
    current_step_output: dict[str, Any] = Field(default_factory=dict)
    iteration_feedback: IterationFeedback | None = None
    iteration_number: int = Field(default=1, ge=1)
    # 只有 ``WorkflowAgentDefinition.include_memory_context=True`` 时才会提供记忆；关闭时
    # 即使 Handler 能读取根任务记忆，projector 也只能看到 None，避免绕过模型可见性开关。
    memory_context: TaskMemoryContext | None = None


class DispatchRuleContext(BaseModel):
    """Rule 执行时获得的只读任务、依赖输出和白名单候选快照。"""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    # Rule 运行时看到的完整任务快照，应只读，不得直接篡改状态。
    task: TaskInstance
    # 由 Engine 从根任务投影的冻结记忆，供确定性 Rule 使用；不会复制进 child payload。
    memory_context: TaskMemoryContext | None
    # 正在决策的 DISPATCH 定义步骤。
    step: WorkflowStep
    # 当前任务累积输入的隔离快照，供 Rule 按业务事实筛选候选。
    input_data: dict[str, Any]
    # 当前 Dispatch 直接依赖步骤的完成输出快照，键为步骤 ID。
    dependency_outputs: dict[str, dict[str, Any]]
    # 声明期候选白名单的完整快照；Rule 返回值只能从该集合中选择 ID。
    candidates: tuple[DispatchCandidate, ...]


class SubworkflowInputMapperContext(BaseModel):
    """确定性 Input Mapper 在一次 handoff 中可以读取的隔离快照。

    ``WorkflowEngine`` 只用经过公共业务投影的父任务和 ``input_data`` 构造本 Context，
    并深拷贝依赖输出、记忆和反馈。Mapper 可以据此复制、重命名、组合或确定性计算 child
    字段，但不能读取 ``__workflow_parent__`` 等编排保留字段，也不能直接修改 Repository。

    如果只把完整 ``TaskInstance`` 或一个任意字典交给 Mapper，领域代码可能无意中把父子
    谱系、owner 或其它内部状态写进 child 输入；如果完全不提供结构化 Context，每个业务
    Mapper 又会各自发明输入参数，无法由 Registry 和 Engine 统一校验。
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    # 已移除编排保留输入字段的父任务深拷贝，只用于确定性读取。
    task: TaskInstance
    # 根任务冻结的主体记忆副本；Mapper 不得刷新或写回正式记忆。
    memory_context: TaskMemoryContext | None
    # 当前真实父 DAG Step；Dispatch 投影仍保留原 Step ID 和本次固定 call。
    step: WorkflowStep
    # 当前 Subworkflow 调用边冻结的 child 目标与 handoff 策略。
    call: SubworkflowCallDefinition
    # 父任务累积业务输入的深拷贝，不包含 ``__workflow_parent__``。
    input_data: dict[str, Any]
    # 当前父 Step 的直接依赖输出深拷贝，键为依赖 Step ID。
    dependency_outputs: dict[str, dict[str, Any]]
    # 当前 Producer 获准看到的 Node 或 Workflow 改进意见；首次运行时为空。
    iteration_feedback: IterationFeedback | None = None
