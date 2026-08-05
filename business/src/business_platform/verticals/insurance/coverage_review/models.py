"""保障检视结果与报告 Schema。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, Field


class CoverageDimension(StrEnum):
    """保障检视覆盖的六个相互独立的风险与资金维度。"""

    LIFE = "life"
    CRITICAL_ILLNESS = "critical_illness"
    MEDICAL = "medical"
    ACCIDENT = "accident"
    RETIREMENT = "retirement"
    EMERGENCY_RESERVE = "emergency_reserve"


class DimensionStatus(StrEnum):
    """单个保障维度的计算可用性状态。

    ``UNAVAILABLE`` 表示关键客户事实未知，不能以默认值代替；``PROVISIONAL``
    保留给使用暂定输入但仍可产出结果的未来场景；``COMPLETE`` 表示当前公式所需
    的硬事实齐备，不代表保单条款已经人工核验。
    """

    COMPLETE = "complete"
    PROVISIONAL = "provisional"
    UNAVAILABLE = "unavailable"


class ScenarioAssessment(BaseModel):
    """单一参数场景下的目标、现状、数值缺口与责任缺口。

    金额型维度使用 ``target``、``current``、``gap`` 和 ``surplus``；医疗维度则
    使用责任集合字段表达缺少的具体责任。两种表达共用同一模型，以便报告可以按
    场景统一展示，同时避免把医疗责任错误简化成保额。
    """

    target: Decimal = Decimal("0")
    current: Decimal = Decimal("0")
    gap: Decimal = Decimal("0")
    surplus: Decimal = Decimal("0")
    target_responsibilities: tuple[str, ...] = ()
    current_responsibilities: tuple[str, ...] = ()
    missing_responsibilities: tuple[str, ...] = ()
    explanation: str
    assumptions: tuple[str, ...] = ()


class DimensionAssessment(BaseModel):
    """一个保障维度的完整评估结果及无法计算时所需的补充事实。"""

    dimension: CoverageDimension
    status: DimensionStatus
    scenarios: dict[str, ScenarioAssessment] = Field(default_factory=dict)
    missing_facts: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()


class CoverageReviewResult(BaseModel):
    """基于单份客户档案和参数快照生成的完整六维检视结果。

    ``profile_version`` 与 ``parameter_version`` 共同标识结果的可复现输入。结果对象
    不含任何产品匹配或销售结论，只陈述当前事实、计算假设和各维度的责任空白。
    """

    customer_id: str
    household_name: str
    as_of_date: date
    profile_version: int | None = None
    parameter_version: str
    parameter_status: str
    dimensions: dict[CoverageDimension, DimensionAssessment]
    confidence_notes: tuple[str, ...] = ()
    draft_parameter_notes: tuple[str, ...] = ()
