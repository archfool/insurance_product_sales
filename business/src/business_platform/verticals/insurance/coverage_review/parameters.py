"""保障检视确定性计算使用的版本化 DRAFT 参数。

本模块负责定义六个保障维度共享的公式参数快照，并提供当前尚待业务审核的默认参数。
`InsuranceService` 在创建保障检视任务时冻结 `CoverageReviewParameters`，
`CalculationSkillInput` 随后把这份快照交给 `WorkflowAgent` 做 Pydantic 校验和
canonical JSON 规范化，最终由 calculator 读取并执行确定性公式。

如果没有本模块，公式参数会散落在 Handler 或 calculator 中，历史任务便无法准确记录
自己使用过的计算口径；如果这里允许无序集合产生不稳定 JSON，同一份合法参数又可能在
`WorkflowAgent` 的二次规范化围栏中被误判为不同输入。因此，领域对象继续保留不可变
集合语义，同时由 `ScenarioParameters` 明确控制跨 Workflow JSON 边界时的稳定表示。
"""

from __future__ import annotations

from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, field_serializer

from business_platform.verticals.insurance.models import MedicalResponsibility


class ParameterStatus(StrEnum):
    """保障检视参数的业务审核状态。"""

    DRAFT = "draft"
    APPROVED = "approved"


class ScenarioParameters(BaseModel):
    """单个保障场景使用的不可变公式参数集合。

    每个字段均是软件参数而非客户事实；冻结模型可确保任务启动后记录的参数快照
    不会被后续代码意外修改，从而保持历史结果可复现。

    `medical_target_responsibilities` 使用 `frozenset`，因为医疗责任在公式中的业务
    含义是“成员集合”而不是有先后次序的步骤。`SkillDefinition.normalize_input()`
    会通过 `model_dump(mode="json")` 把本模型投影到
    `StepAgentDecision.arguments`，`WorkflowAgent` 随后还会再次规范化并严格比较
    JSON。为使这两次投影得到同一结果，本类负责把无序集合稳定地序列化为按枚举值排序
    的数组；如果缺少这项边界处理，Python hash seed 或输入插入顺序就可能改变数组
    顺序，使合法 Tool Call 在 Handler 执行前被错误拒绝。
    """

    model_config = ConfigDict(frozen=True)

    life_replacement_years: int
    liquid_asset_deduction_ratio: Decimal
    accident_death_credit_ratio: Decimal
    critical_treatment_cost: Decimal
    critical_income_loss_years: int
    accident_income_multiple: Decimal
    accident_medical_target: Decimal
    retirement_replacement_rate: Decimal
    emergency_months: int
    medical_target_responsibilities: frozenset[MedicalResponsibility]

    @field_serializer("medical_target_responsibilities", when_used="json")
    def serialize_medical_target_responsibilities(
        self,
        responsibilities: frozenset[MedicalResponsibility],
    ) -> list[str]:
        """为 canonical JSON 输出稳定排序后的医疗责任值。

        `when_used="json"` 保证该 serializer 只作用于 JSON 边界：
        `ScenarioParameters` 在 Python 运行时仍然持有 `frozenset`，calculator 可以继续
        使用集合语义；只有 `SkillDefinition.normalize_input()`、任务持久化等调用
        `model_dump(mode="json")` 的路径会得到字符串数组。

        排序键直接使用 `MedicalResponsibility.value`，不读取 `frozenset` 的迭代顺序。
        因而无论 Provider 传入数组的排列、进程 hash seed 或 Pydantic 规范化次数如何，
        同一责任集合都具有唯一 JSON 表示，并能通过
        `WorkflowAgent.validate_execution_decision()` 的严格 canonical 比较。
        """

        return sorted(responsibility.value for responsibility in responsibilities)


class CoverageReviewParameters(BaseModel):
    """一次保障检视所引用的版本化多场景参数快照。

    ``version`` 和 ``status`` 必须随任务输入持久化。参数从 DRAFT 变为 APPROVED 或
    调整数值时，应发布新版本而非就地修改旧版本，以便解释历史报告的计算依据。
    """

    model_config = ConfigDict(frozen=True)

    version: str
    status: ParameterStatus
    scenarios: dict[str, ScenarioParameters]
    notes: tuple[str, ...]


def build_draft_parameters() -> CoverageReviewParameters:
    """返回等待业务审核的明确软件默认参数。

    这些值被刻意集中管理并带版本。公式代码不会嵌入所谓“行业数值”，因此后续
    替换只属于数据变更，同时历史任务结果仍然可以复现。
    """

    # 三档场景从保守到全面递增，用于展示同一客户事实下假设变化对目标的影响。它们
    # 不是产品套餐，也不应被解释为对客户的自动推荐。
    return CoverageReviewParameters(
        version="draft-2026-07-07",
        status=ParameterStatus.DRAFT,
        scenarios={
            "conservative": ScenarioParameters(
                life_replacement_years=10,
                liquid_asset_deduction_ratio=Decimal("0.50"),
                accident_death_credit_ratio=Decimal("0.50"),
                critical_treatment_cost=Decimal("300000"),
                critical_income_loss_years=3,
                accident_income_multiple=Decimal("5"),
                accident_medical_target=Decimal("30000"),
                retirement_replacement_rate=Decimal("0.60"),
                emergency_months=3,
                medical_target_responsibilities=frozenset(
                    {
                        MedicalResponsibility.SOCIAL_BASIC,
                        MedicalResponsibility.LARGE_HOSPITALIZATION,
                    }
                ),
            ),
            "baseline": ScenarioParameters(
                life_replacement_years=15,
                liquid_asset_deduction_ratio=Decimal("0.70"),
                accident_death_credit_ratio=Decimal("0.75"),
                critical_treatment_cost=Decimal("400000"),
                critical_income_loss_years=4,
                accident_income_multiple=Decimal("8"),
                accident_medical_target=Decimal("50000"),
                retirement_replacement_rate=Decimal("0.70"),
                emergency_months=6,
                medical_target_responsibilities=frozenset(
                    {
                        MedicalResponsibility.SOCIAL_BASIC,
                        MedicalResponsibility.LARGE_HOSPITALIZATION,
                        MedicalResponsibility.SPECIAL_OUTPATIENT,
                    }
                ),
            ),
            "comprehensive": ScenarioParameters(
                life_replacement_years=20,
                liquid_asset_deduction_ratio=Decimal("1.00"),
                accident_death_credit_ratio=Decimal("1.00"),
                critical_treatment_cost=Decimal("500000"),
                critical_income_loss_years=5,
                accident_income_multiple=Decimal("10"),
                accident_medical_target=Decimal("100000"),
                retirement_replacement_rate=Decimal("0.80"),
                emergency_months=9,
                medical_target_responsibilities=frozenset(
                    {
                        MedicalResponsibility.SOCIAL_BASIC,
                        MedicalResponsibility.LARGE_HOSPITALIZATION,
                        MedicalResponsibility.SPECIAL_OUTPATIENT,
                        MedicalResponsibility.PRIVATE_HOSPITAL,
                        MedicalResponsibility.GENERAL_OUTPATIENT,
                    }
                ),
            ),
        },
        notes=(
            "全部参数为待业务审核的 DRAFT 软件占位值，不代表行业标准。",
            "客户事实不会由这些参数填充；事实缺失时对应维度不可计算并触发追问。",
        ),
    )
