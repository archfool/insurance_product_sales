"""保障检视任务的静态 DAG、可插拔记忆输入与 LLM Skill 契约。

工作流接收 ``InsuranceService`` 固化的全部 ``SubjectMemoryModuleSnapshot`` 和参数
快照，先并行整理已知事实，再扇出计算六个保障维度，最后并行生成客户版和内部版
报告。每个步骤都由 ``WorkflowAgent`` 为当前 ``SkillDefinition.input_model`` 生成唯一
Tool Schema，并将通过原始 Pydantic Model 运行时校验和规范化的参数写入
``SkillExecutionContext.prepared_input``。

收集与报告步骤直接把 LLM 生成的结构化内容持久化；六维分析则继续调用
``calculator.py`` 中的确定性公式。``CustomerProfileMemoryModule`` 是可选模块：
快照存在时计算器继续使用强类型 ``CustomerProfile``；模块未关联或尚无数据时，每个
维度返回 ``UNAVAILABLE``，报告步骤仍根据其它记忆生成有限报告。这样既让需要归纳、
解释与写作的内容由 LLM 负责，又不会让模型在缺少计算输入时编造保险金额。

若没有本模块，``InsuranceService`` 虽能聚合任意记忆，却无法把快照组织成可恢复的
检视 DAG，也无法约束 LLM 只能在当前步骤的 Model 契约内工作。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    WithJsonSchema,
    model_validator,
)

from business_platform.subject_memory import SubjectMemoryModuleSnapshot
from business_platform.verticals.insurance.coverage_review.calculator import (
    calculate_coverage_review,
)
from business_platform.verticals.insurance.coverage_review.models import (
    CoverageDimension,
    DimensionAssessment,
    DimensionStatus,
)
from business_platform.verticals.insurance.coverage_review.parameters import (
    CoverageReviewParameters,
)
from business_platform.verticals.insurance.models import CustomerProfile
from business_platform.verticals.insurance.profile import (
    CUSTOMER_PROFILE_MEMORY_TYPE,
)
from business_platform.workflows import (
    InputRequest,
    SideEffectLevel,
    SkillBinding,
    SkillCandidate,
    SkillDefinition,
    SkillExecutionContext,
    SkillExecutionResult,
    SkillNeedsInput,
    TaskDefinition,
    TaskRegistration,
    WorkflowAgentDefinition,
    bind_skill,
    skill,
    task_registration,
    workflow,
)
from business_platform.verticals.insurance.constants import (
    INSURANCE_WORKFLOW_NAMESPACE,
)

COVERAGE_REVIEW_TASK_NAME = "insurance-coverage-review"
# 名称和版本会随任务持久化，用于恢复历史 DAG。调整步骤拓扑、Skill 语义或输入
# input_model 时应发布新版本，而不是改写本版本的稳定节点标识。
# 本版本把根任务输入从固定 profile/profile_version 改为可为空的 memory_modules，
# Skill 的可信入参和缺失模块语义都已改变。按本次需求不注册旧版本，也不解析旧输入。
COVERAGE_REVIEW_TASK_VERSION = "4"
COVERAGE_REVIEW_SKILL_VERSION = "4"

_DIMENSION_LABELS = {
    CoverageDimension.LIFE: "寿险",
    CoverageDimension.CRITICAL_ILLNESS: "重疾",
    CoverageDimension.MEDICAL: "医疗",
    CoverageDimension.ACCIDENT: "意外",
    CoverageDimension.RETIREMENT: "养老",
    CoverageDimension.EMERGENCY_RESERVE: "应急储备",
}


class _ClosedInputModel(BaseModel):
    """本模块所有 Task/Skill 输入 Model 的封闭字段基类。

    ``extra="forbid"`` 对应旧手写 Schema 的 ``additionalProperties: false``。没有这个
    共同基类时，新 Model 很容易遗漏额外字段策略，使 LLM 可以提交未声明内容，而 Handler
    或报告通道又无法判断这些字段是否具有业务效力。
    """

    model_config = ConfigDict(extra="forbid")


def _require_unique_strings(values: list[str]) -> list[str]:
    """拒绝重复字符串，同时保留 LLM 返回的原始顺序供报告和审计使用。"""

    if len(values) != len(set(values)):
        raise ValueError("list values must be unique")
    return values


_NonEmptyString = Annotated[str, Field(min_length=1)]
_UniqueNonEmptyStrings = Annotated[
    list[_NonEmptyString],
    Field(json_schema_extra={"uniqueItems": True}),
    AfterValidator(_require_unique_strings),
]


class CoverageReviewTaskInput(_ClosedInputModel):
    """保障检视根任务冻结的完整主体记忆与参数快照。

    ``subject_id`` 让没有客户档案模块时的报告仍能稳定标识客户；``memory_modules``
    包含服务启动时关联的全部模块，允许为空，并以 ``memory_type`` 为键保存
    ``SubjectMemoryModuleSnapshot``。``InsuranceService`` 在 ``WorkflowEngine.start``
    前生成这些快照，本 Model 会在 ``TaskInstance`` 创建前再次验证完整嵌套结构。

    若继续使用固定 ``profile`` 字段，每增加一种记忆都必须修改根任务 Schema，模块
    目录便失去意义；若完全取消本 Model，格式损坏或 scope 不完整的模块快照又可能先
    被持久化，直到后续并行节点才分别失败。
    """

    subject_id: str = Field(min_length=1)
    memory_modules: dict[str, SubjectMemoryModuleSnapshot] = Field(
        description=(
            "服务启动时关联的全部主体记忆模块快照；键必须与快照中的 memory_type 相同。"
        ),
    )
    parameters: CoverageReviewParameters

    @model_validator(mode="after")
    def validate_memory_module_keys(self) -> CoverageReviewTaskInput:
        """拒绝字典键与 ``SubjectMemoryModuleSnapshot.memory_type`` 不一致的输入。"""

        mismatched = [
            memory_type
            for memory_type, snapshot in self.memory_modules.items()
            if memory_type != snapshot.memory_type
        ]
        if mismatched:
            raise ValueError(
                "memory module keys must match snapshot memory_type: "
                + ", ".join(mismatched)
            )
        return self


class CalculationSkillInput(_ClosedInputModel):
    """六维确定性计算 Skill 接收的完整不可变任务快照。

    LLM 必须把 ``subject_id``、``memory_modules`` 和 ``parameters`` 原样放入 Tool
    arguments；Handler 会把它们与 ``SkillExecutionContext.input_data`` 再次比较，
    防止模型改写可信快照。``WithJsonSchema`` 只把 LLM 可见的嵌套投影压缩为普通
    object，服务端仍使用原始 Pydantic Model 完整校验。

    ``task_id``、``owner_id``、lease 和 effect ledger 不在本 Model 中，只能由
    ``WorkflowEngine`` 可信地注入 ``SkillExecutionContext``。若计算 Skill 只接收
    ``CustomerProfile``，其它模块虽然出现在根任务中，却无法形成统一、可审计的
    计算输入边界。
    """

    subject_id: str = Field(min_length=1)
    memory_modules: Annotated[
        dict[str, SubjectMemoryModuleSnapshot],
        WithJsonSchema({"type": "object"}),
    ]
    parameters: Annotated[CoverageReviewParameters, WithJsonSchema({"type": "object"})]


class GeneralFactsSkillInput(_ClosedInputModel):
    """全部记忆中的客户基本事实整理 Tool 参数，也是该步骤的持久化输出。"""

    household_name: str = Field(
        min_length=1,
        description="记忆中明确存在的家庭名称；未知时填写“未提供”，不得推断。",
    )
    members_summary: str = Field(
        min_length=1,
        description="仅根据全部可用记忆整理成员、关系与责任；没有相关资料时必须明确说明未知。",
    )
    missing_facts: _UniqueNonEmptyStrings = Field(
        description="影响保障检视的已知缺失字段路径；没有时返回空数组。"
    )


class FinancialFactsSkillInput(_ClosedInputModel):
    """全部记忆中的财务事实整理 Tool 参数，也是该步骤的持久化输出。"""

    financial_summary: str = Field(
        min_length=1,
        description="仅根据全部可用记忆整理收入、支出、资产、负债和预算；不得补造数值。",
    )
    missing_facts: _UniqueNonEmptyStrings = Field(
        description="影响保障检视的已知缺失财务字段路径；没有时返回空数组。"
    )


class PolicyFactsSkillInput(_ClosedInputModel):
    """全部记忆中的保单事实整理 Tool 参数，保留未知与明确没有的差异。"""

    policies_summary: str = Field(
        min_length=1,
        description="仅根据全部可用记忆整理保单、责任与状态；未知时必须说明尚未收集。",
    )
    policies_known: bool = Field(
        description="客户是否已明确提供现有保单清单；false 不等于没有保单。"
    )
    missing_facts: _UniqueNonEmptyStrings = Field(
        description="影响保单核验的已知缺失字段路径；没有时返回空数组。"
    )


class CustomerReportSkillInput(_ClosedInputModel):
    """客户可见报告 Tool 的参数和持久化输出边界。

    该 Model 刻意不声明内部诊断字段。若与 ``InternalReportSkillInput`` 合并为一个宽松
    Model，LLM 可能在客户通道生成内部置信度或诊断信息，造成信息隔离失效。
    """

    customer_id: str = Field(
        min_length=1,
        description="当前任务 input_data.subject_id 中的客户 ID，必须原样引用。",
    )
    report_type: Literal["customer"]
    markdown: str = Field(
        min_length=1,
        description="面向客户的完整 Markdown 保障检视报告，必须包含 DRAFT 免责声明，不得包含内部诊断或心理画像。",
    )
    structured_dimensions: dict[str, dict[str, Any]] = Field(
        description="按保障维度整理的客户可见结构化结论，只能引用分析步骤的已完成输出。"
    )
    disclaimer: str = Field(
        min_length=1,
        description="说明 DRAFT 参数、现有资料边界及非销售用途的完整免责声明。",
    )


class InternalReportSkillInput(_ClosedInputModel):
    """仅供代理人或运营复核的内部报告 Tool 参数和输出边界。"""

    customer_id: str = Field(
        min_length=1,
        description="当前任务 input_data.subject_id 中的客户 ID，必须原样引用。",
    )
    report_type: Literal["internal"]
    markdown: str = Field(
        min_length=1,
        description="仅供代理人或运营人员复核的完整 Markdown 诊断报告，必须标明不可外发。",
    )
    confidence_notes: list[_NonEmptyString] = Field(
        description="基于全部 memory_modules 的 available 状态、字段来源和分析输出形成的可信度说明。"
    )
    missing_facts: _UniqueNonEmptyStrings = Field(
        description="全部未完成维度所需的客户事实路径。"
    )
    draft_parameters: list[_NonEmptyString] = Field(
        description="本次检视所用 DRAFT 参数及其适用边界。"
    )


def _validated_calculation_input(
    context: SkillExecutionContext,
) -> CalculationSkillInput:
    """校验 LLM 传递的是 ``TaskInstance`` 中未经改写的完整模块快照。

    ``WorkflowAgent`` 已经使用 ``CalculationSkillInput`` 校验 Tool arguments，但
    Pydantic 只能证明形状正确，不能证明 LLM 没有把某个金额改成另一个同样合法的金额。
    因此本函数把规范化后的 ``prepared_input`` 与可信的 ``context.input_data`` 比较。
    只有 ``subject_id``、``memory_modules`` 和 ``parameters`` 完全一致时，确定性
    calculator 才会接触这些值。

    若没有这次等值复核，“全部模块暴露给 LLM”会意外变成“允许 LLM 改写模块后再
    计算”，从而破坏版本化快照的审计意义。
    """

    prepared = CalculationSkillInput.model_validate(context.prepared_input)
    trusted = CoverageReviewTaskInput.model_validate(context.input_data)
    if prepared.model_dump(mode="json") != trusted.model_dump(mode="json"):
        raise ValueError(
            "calculation skill input must exactly match the trusted task snapshot"
        )
    return prepared


def _profile_snapshot(
    calculation_input: CalculationSkillInput,
) -> SubjectMemoryModuleSnapshot | None:
    """返回可用的客户档案模块快照；模块缺失或暂无数据时返回 ``None``。"""

    snapshot = calculation_input.memory_modules.get(CUSTOMER_PROFILE_MEMORY_TYPE)
    return snapshot if snapshot is not None and snapshot.available else None


def _profile(
    calculation_input: CalculationSkillInput,
) -> tuple[CustomerProfile, int] | None:
    """从可选模块快照恢复确定性 calculator 所需的强类型客户档案。

    ``CustomerProfileMemoryModule`` 在生成快照时已经校验过一次 Schema；此处再次恢复
    ``CustomerProfile`` 是为了取得领域方法，并保护 Handler 不受被篡改的持久化任务
    数据影响。模块未关联或 ``available=False`` 是合法状态，不在这里抛出异常。
    """

    snapshot = _profile_snapshot(calculation_input)
    if snapshot is None:
        return None
    # ``SubjectMemoryModuleSnapshot`` 的一致性校验保证可用快照同时具有 version 和 data。
    assert snapshot.version is not None
    assert snapshot.data is not None
    return CustomerProfile.model_validate(snapshot.data), snapshot.version


def _parameters(
    calculation_input: CalculationSkillInput,
) -> CoverageReviewParameters:
    """从已经与可信任务快照比对的输入恢复本次检视参数。"""

    return CoverageReviewParameters.model_validate(calculation_input.parameters)


def _store_llm_output(context: SkillExecutionContext) -> SkillExecutionResult:
    """保存当前唯一已绑定 LLM Tool 生成并校验过的步骤结果。

    ``WorkflowAgent`` 在调用本函数前，已经把当前步骤唯一可见的 Tool 绑定到 LLM，
    并使用 ``SkillDefinition.input_model`` 执行 Pydantic 运行时校验。因此这里不能再次
    生成、润色或拼接业务内容，只负责把规范化后的 ``prepared_input`` 适配为
    ``WorkflowEngine`` 所需的 ``SkillExecutionResult``。收集和报告 Skill 共同使用该
    函数，保证所有自然语言结果的唯一来源都是受 Model 契约约束的 LLM Tool，而不是
    藏在 Python Handler 中的旧实现。

    若没有这个极薄的适配层，LLM 虽能产生合法 Tool Call，却无法进入 Engine 的持久化
    输出协议，后续依赖步骤也就读不到本步骤的结果。
    """

    return SkillCandidate(output=context.prepared_input)


def _question_for_path(path: str, label: str) -> str:
    """将机器可读的 JSON Pointer 缺失路径转为面向用户的补充资料问题。"""

    readable = path.rsplit("/", 1)[-1].replace("_", " ")
    return f"为了继续{label}检视，请补充：{readable}（字段 {path}）。"


def _dimension_handler(
    dimension: CoverageDimension,
) -> Callable[[SkillExecutionContext], SkillExecutionResult]:
    """为一个保障维度生成使用确定性公式的无状态 Skill Handler。

    ``WorkflowAgent`` 仅负责通过已绑定 Tool 选择当前步骤并传递经 Pydantic 校验的输入
    快照；``calculator.py`` 才是金额、保单有效性和资料完整性判断的唯一来源。计算器
    报告关键事实缺失时，Handler 会将其转为 ``InputRequest``，由 ``WorkflowEngine``
    暂停相应节点并在后续对话精确恢复。这样 LLM 不能把未知事实补零或自行改写公式。

    该闭包让六个 ``CoverageDimension`` 共享同一套受控调用路径，同时每个绑定仍持有
    固定的维度值。若为每个维度分别复制 Handler，后续修改等待输入或计算调用规则时
    很容易出现不一致，进而导致相同客户资料在不同风险维度得到不同状态机语义。
    """

    def handler(context: SkillExecutionContext) -> SkillExecutionResult:
        calculation_input = _validated_calculation_input(context)
        profile_and_version = _profile(calculation_input)
        if profile_and_version is None:
            snapshot = calculation_input.memory_modules.get(
                CUSTOMER_PROFILE_MEMORY_TYPE
            )
            reason = (
                "CustomerProfileMemoryModule 未关联到当前 InsuranceService。"
                if snapshot is None
                else "CustomerProfileMemoryModule 已关联，但当前客户尚无可用数据。"
            )
            # 客户档案模块是可选能力。缺少模块或数据时不能生成 InputRequest：模块是否
            # 关联只能在下一次服务启动时决定，普通交互回答无法凭空创建模块。将维度标记
            # 为 UNAVAILABLE 后，报告步骤仍可使用其它 memory_modules 生成有限报告。
            assessment = DimensionAssessment(
                dimension=dimension,
                status=DimensionStatus.UNAVAILABLE,
                missing_facts=(f"/memory_modules/{CUSTOMER_PROFILE_MEMORY_TYPE}",),
                notes=(
                    reason,
                    "未执行确定性保障金额计算，现有其它记忆只用于资料边界说明。",
                ),
            )
            return SkillCandidate(
                output={"assessment": assessment.model_dump(mode="json")}
            )

        profile, profile_version = profile_and_version
        result = calculate_coverage_review(
            profile,
            _parameters(calculation_input),
            profile_version=profile_version,
        )
        assessment = result.dimensions[dimension]
        if assessment.status is DimensionStatus.UNAVAILABLE:
            requests = tuple(
                InputRequest(
                    path=path,
                    prompt=_question_for_path(path, _DIMENSION_LABELS[dimension]),
                    reason=f"{_DIMENSION_LABELS[dimension]}维度缺少不可由参数替代的客户事实",
                    sensitive="health" in path or "medical" in path,
                )
                for path in assessment.missing_facts
            )
            return SkillNeedsInput(
                requests=requests,
                # 当前 assessment 只解释为什么暂停，并不是已经完成的正式维度结果。
                # Engine 会把 continuation_state 暂存在 StepExecution.output，绝不会
                # 投影到 TaskInstance.output_data；用户补齐事实后仍在同一 iteration
                # 重新计算，避免下游把 UNAVAILABLE 当成已接受结果。
                continuation_state={
                    "assessment": assessment.model_dump(mode="json")
                },
            )
        return SkillCandidate(
            output={"assessment": assessment.model_dump(mode="json")}
        )

    return handler


def build_coverage_review_skill_bindings() -> tuple[SkillBinding, ...]:
    """声明保障检视的全部 LLM Tool 契约与确定性计算 Handler。

    收集与报告绑定的 ``input_model`` 同时生成 Tool arguments Schema，并作为步骤输出
    的运行时 Validator；``_store_llm_output`` 不修改已经规范化的结果。分析绑定使用
    ``CalculationSkillInput`` 把同一份可信业务快照交给 ``calculator.py``。这些名称、
    版本和 Model 是 DAG 与 LLM 之间的版本化契约，不能把客户报告和内部报告合并成宽松
    Model，否则可能突破信息隔离边界。
    """

    return (
        bind_skill(
            SkillDefinition(
                name="insurance-collect-general",
                version=COVERAGE_REVIEW_SKILL_VERSION,
                description=(
                    "直接根据当前任务全部 memory_modules 整理客户名称、成员责任和缺失事实。模块集合为空或没有相关资料时也必须执行，并明确填写“未提供”；不得补造或回写事实。"
                ),
                input_model=GeneralFactsSkillInput,
                side_effect=SideEffectLevel.NONE,
            ),
            _store_llm_output,
        ),
        bind_skill(
            SkillDefinition(
                name="insurance-collect-financial",
                version=COVERAGE_REVIEW_SKILL_VERSION,
                description=(
                    "直接根据当前任务全部 memory_modules 整理收入、支出、资产、负债和预算。模块集合为空或没有相关资料时也必须执行；未知数值必须说明未知。"
                ),
                input_model=FinancialFactsSkillInput,
                side_effect=SideEffectLevel.NONE,
            ),
            _store_llm_output,
        ),
        bind_skill(
            SkillDefinition(
                name="insurance-collect-policies",
                version=COVERAGE_REVIEW_SKILL_VERSION,
                description=(
                    "直接根据当前任务全部 memory_modules 整理现有保单、责任与状态。模块集合为空或没有保单资料时也必须执行；尚未收集保单不等于没有保单。"
                ),
                input_model=PolicyFactsSkillInput,
                side_effect=SideEffectLevel.NONE,
            ),
            _store_llm_output,
        ),
        *(
            bind_skill(
                SkillDefinition(
                    name=f"insurance-analyze-{dimension.value}",
                    version=COVERAGE_REVIEW_SKILL_VERSION,
                    description=(
                        f"将当前任务中不可变的 subject_id、memory_modules 和 parameters 原样放入 arguments。Handler 只在可用 CustomerProfileMemoryModule 快照存在时调用 calculator.py 计算{_DIMENSION_LABELS[dimension]}；否则返回 UNAVAILABLE。不得自行计算、改写模块或猜测缺失事实。"
                    ),
                    input_model=CalculationSkillInput,
                    side_effect=SideEffectLevel.NONE,
                ),
                _dimension_handler(dimension),
            )
            for dimension in CoverageDimension
        ),
        bind_skill(
            SkillDefinition(
                name="insurance-generate-customer-report",
                version=COVERAGE_REVIEW_SKILL_VERSION,
                description=(
                    "根据当前任务全部 memory_modules、DRAFT 参数和已完成维度的 dependency_outputs 生成客户可见报告。即使模块为空或维度均为 UNAVAILABLE 也必须生成资料不足的有限报告；必须保留 DRAFT 免责声明，绝不输出内部诊断、字段置信度或心理画像。"
                ),
                input_model=CustomerReportSkillInput,
                side_effect=SideEffectLevel.NONE,
            ),
            _store_llm_output,
        ),
        bind_skill(
            SkillDefinition(
                name="insurance-generate-internal-report",
                version=COVERAGE_REVIEW_SKILL_VERSION,
                description=(
                    "根据当前任务全部 memory_modules、DRAFT 参数和已完成维度的 dependency_outputs 生成内部报告。即使模块为空或维度均为 UNAVAILABLE 也必须生成资料不足的有限报告；必须标明不可外发，并如实列出缺失模块、资料置信度和缺失事实。"
                ),
                input_model=InternalReportSkillInput,
                side_effect=SideEffectLevel.NONE,
            ),
            _store_llm_output,
        ),
    )


def build_coverage_review_task_definition() -> TaskDefinition:
    """以声明式流水线编译可恢复的第 4 版保障检视静态 DAG。

    ``collect`` 阶段的三个只读节点可并行；``analyze`` 在定义加载时按六个固定维度
    展开，保证步骤 ID 可持久化；所有分析完成后，客户版与内部版报告并行生成。
    运行时不会根据客户数据改变图拓扑，只会暂停或恢复既有节点。旧版本未注册到当前
    Catalog，已存在的历史任务不会被本实现兼容恢复。
    """

    return (
        workflow(
            COVERAGE_REVIEW_TASK_NAME,
            workflow_namespace=INSURANCE_WORKFLOW_NAMESPACE,
            version=COVERAGE_REVIEW_TASK_VERSION,
            description="使用全部已关联主体记忆并行分析六个维度的家庭保障检视。",
            agent=WorkflowAgentDefinition(
                system_prompt=(
                    "你负责保险家庭保障检视工作流。每次只调用当前 DAG 步骤唯一已绑定"
                    "的 Tool，并严格使用 arguments Schema 输出结果。subject_id、"
                    "memory_modules、parameters 和依赖输出都是只读事实，不得篡改、"
                    "补造或回写。memory_modules 包含服务启动时关联的全部记忆；"
                    "available=false 表示模块已关联但该客户暂无数据。收集步骤必须忠实"
                    "整理所有可用模块；分析步骤必须使用 execute 并原样传递 subject_id、"
                    "memory_modules 和 parameters，由 Handler 决定执行 calculator.py 或"
                    "返回 UNAVAILABLE；报告步骤必须只引用任务快照和已完成分析结果。"
                    "不能仅因模块未关联、available=false 或模块集合为空而 request_input，"
                    "此时必须 execute 并生成资料不足的有限输出。"
                ),
                prompt_version=COVERAGE_REVIEW_TASK_VERSION,
            ),
            input_model=CoverageReviewTaskInput,
        )
        .parallel(
            "collect",
            general=skill(
                "insurance-collect-general", version=COVERAGE_REVIEW_SKILL_VERSION
            ),
            financial=skill(
                "insurance-collect-financial", version=COVERAGE_REVIEW_SKILL_VERSION
            ),
            policies=skill(
                "insurance-collect-policies", version=COVERAGE_REVIEW_SKILL_VERSION
            ),
        )
        .fan_out(
            "analyze",
            items=CoverageDimension,
            key=lambda dimension: dimension.value,
            target=lambda dimension: skill(
                f"insurance-analyze-{dimension.value}",
                version=COVERAGE_REVIEW_SKILL_VERSION,
            ),
            after="collect",
        )
        .parallel(
            "reports",
            after="analyze",
            id_for=lambda report_type: f"{report_type}-report",
            customer=skill(
                "insurance-generate-customer-report",
                version=COVERAGE_REVIEW_SKILL_VERSION,
            ),
            internal=skill(
                "insurance-generate-internal-report",
                version=COVERAGE_REVIEW_SKILL_VERSION,
            ),
        )
        .build()
    )


def build_coverage_review_task_registration() -> TaskRegistration:
    """返回可直接加入 ``WorkflowCatalog`` 的完整任务注册项。

    注册项把 DAG 定义和该 DAG 引用的全部 Skill 绑定成一个不可分割单元，防止宿主
    仅注册定义却遗漏某个 Handler，或将同名但语义不同的 Skill 混入任务。
    """

    return task_registration(
        build_coverage_review_task_definition(),
        *build_coverage_review_skill_bindings(),
    )
