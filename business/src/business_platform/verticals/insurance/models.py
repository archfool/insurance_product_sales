"""保险客户档案领域模型。

当业务事实确实可能未知时，字段允许为空。空集合具有不同语义：用户或权威接口
已确认不存在相应记录。计算器必须保留这一区别。
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _StrictInsuranceProfileModel(BaseModel):
    """客户档案所有模型可见嵌套对象共用的封闭边界。

    顶层 ``CustomerProfileFacts`` 即使设置了 ``extra="forbid"``，也不会自动约束
    ``members``、``financial``、``policies`` 内部对象。若这些嵌套 Model 仍采用 Pydantic
    默认的 ``extra="ignore"``，模型把 ``annual_premium`` 拼错后会被静默丢弃，整份档案
    却看似校验成功。统一基类让任意层级的未知字段都在 Handler 执行前形成可修正错误。
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Gender(StrEnum):
    """家庭成员的性别信息；未披露与未知值必须区别于具体性别。"""

    MALE = "male"
    FEMALE = "female"
    OTHER = "other"
    UNDISCLOSED = "undisclosed"


class Relationship(StrEnum):
    """家庭成员相对于客户主体的关系，用于识别子女、父母和经济责任。"""

    SELF = "self"
    SPOUSE = "spouse"
    CHILD = "child"
    PARENT = "parent"
    OTHER = "other"


class IncomeStability(StrEnum):
    """家庭收入稳定性分类，供后续风险评估或方案解释使用。"""

    STABLE = "stable"
    VARIABLE = "variable"
    SINGLE_INCOME = "single_income"
    BUSINESS_OWNER = "business_owner"


class HealthcarePreference(StrEnum):
    """成员就医服务偏好，不等同于已拥有的医疗保障责任。"""

    PUBLIC = "public"
    PRIVATE = "private"
    OVERSEAS = "overseas"


class PolicyCategory(StrEnum):
    """现有商业保单的责任类别，用于将保额归入相应保障维度。"""

    LIFE_TERM = "life_term"
    LIFE_WHOLE = "life_whole"
    CRITICAL_ILLNESS = "critical_illness"
    MEDICAL = "medical"
    ACCIDENT = "accident"
    ANNUITY = "annuity"
    INCREMENTAL_LIFE = "incremental_life"


class PolicyStatus(StrEnum):
    """保单在测算基准日的业务状态；未知状态不得视为有效保障。"""

    ACTIVE = "active"
    LAPSED = "lapsed"
    EXPIRED = "expired"
    UNKNOWN = "unknown"


class MedicalResponsibility(StrEnum):
    """医疗保障可识别的责任层级，而非单一的保额金额。"""

    SOCIAL_BASIC = "social_basic"
    LARGE_HOSPITALIZATION = "large_hospitalization"
    SPECIAL_OUTPATIENT = "special_outpatient"
    PRIVATE_HOSPITAL = "private_hospital"
    INTERNATIONAL = "international"
    GENERAL_OUTPATIENT = "general_outpatient"


class FactSource(StrEnum):
    """已写入正式客户档案的事实来源类型。"""

    USER_EXPLICIT = "user_explicit"
    AUTHORITATIVE_API = "authoritative_api"
    MODEL_INFERENCE_CONFIRMED = "model_inference_confirmed"


class CustomerPrimaryType(StrEnum):
    """客户判型使用的主类型。

    一位客户在现实中可能同时符合多个类型，但 v12 方案推荐只使用一个
    ``primary_type`` 作为本次分析的主要观察角度。这个枚举不是互斥的统计分类，也
    不能据此反向推断年龄、收入、健康或家庭成员等客户事实。
    """

    FAMILY_WITH_CHILDREN = "family_with_children"
    NEWLY_MARRIED_COUPLE = "newly_married_couple"
    BUSINESS_OWNER = "business_owner"
    HIGH_NET_WORTH_FAMILY = "high_net_worth_family"
    EXISTING_CUSTOMER_TOP_UP = "existing_customer_top_up"
    SINGLE_EARLY_CAREER = "single_early_career"
    PRE_RETIREMENT_FAMILY = "pre_retirement_family"
    OTHER = "other"


class CustomerTrait(StrEnum):
    """客户判型可以同时保留的辅助特征。

    ``CustomerTrait`` 只帮助销售人员理解主类型为什么可能不够完整。当前
    ``CustomerType.secondary_traits`` 暂未启用，因此这里只保留类型定义，供未来恢复字段
    时使用；恢复后也不能直接用它们决定产品、保额或预算。
    """

    YOUNG_CHILDREN = "young_children"
    MULTIGENERATIONAL_RESPONSIBILITY = "multigenerational_responsibility"
    SINGLE_INCOME = "single_income"
    VARIABLE_INCOME = "variable_income"
    HIGH_DEBT = "high_debt"
    HIGH_INCOME = "high_income"
    HEALTH_CONCERN = "health_concern"
    RETIREMENT_NEAR = "retirement_near"
    EXISTING_COVERAGE_GAP = "existing_coverage_gap"


class CustomerType(_StrictInsuranceProfileModel):
    """客户判型结果的正式数据结构。

    当前业务只使用 ``primary_type`` 作为单一主类型；``secondary_traits`` 暂时不用，
    相关字段和校验先保留为注释，后续需要启用时再重新评估候选比较和唯一性规则。
    客户判型只是分类结果，不会自动补写客户档案中的其它字段。
    """

    primary_type: CustomerPrimaryType

    # 暂不启用：当前方案推荐的候选比较、去重和 Handler 逻辑只需要 primary_type。
    # 保留以下定义，后续真正使用 secondary_traits 时再恢复，并同步检查相关唯一性规则。
    # secondary_traits: tuple[CustomerTrait, ...] = ()
    #
    # @model_validator(mode="after")
    # def validate_unique_traits(self) -> CustomerType:
    #     """避免同一个辅助特征被重复保存并造成展示或比较歧义。"""
    #
    #     if len(self.secondary_traits) != len(set(self.secondary_traits)):
    #         raise ValueError("customer secondary traits must be unique")
    #     return self


class FocusTopicKind(StrEnum):
    """一次保险咨询可以锁定的稳定主题。"""

    COMPREHENSIVE_PROTECTION = "comprehensive_protection"
    CRITICAL_ILLNESS = "critical_illness"
    MEDICAL = "medical"
    ACCIDENT = "accident"
    DEATH_RESPONSIBILITY = "death_responsibility"
    CHILD_EDUCATION = "child_education"
    RETIREMENT = "retirement"
    WEALTH_MANAGEMENT = "wealth_management"
    LEGACY_PLANNING = "legacy_planning"
    POLICY_TOP_UP = "policy_top_up"
    OTHER = "other"


class FocusTopic(_StrictInsuranceProfileModel):
    """一次咨询的核心主题、辅助主题和销售人员说明。

    正式 ``CustomerProfile`` 可以保存该字段，以支持以后由用户明确发起的写回操作；
    保险方案推荐 v12 使用的是任务内快照，不会自动更新这里的正式值。
    """

    primary_topic: FocusTopicKind
    supporting_topics: tuple[FocusTopicKind, ...] = ()
    salesperson_statement: str | None = Field(default=None, max_length=2_000)

    @model_validator(mode="after")
    def validate_topics(self) -> FocusTopic:
        """辅助主题必须唯一，也不能重复本次核心主题。"""

        if len(self.supporting_topics) != len(set(self.supporting_topics)):
            raise ValueError("focus supporting topics must be unique")
        if self.primary_topic in self.supporting_topics:
            raise ValueError("primary focus topic must not repeat as supporting topic")
        return self


class CoverageDimension(StrEnum):
    """家庭汇总保障需求使用的八个固定业务维度。

    ``CoverageDimension`` 为工作流输出、档案展示和后续产品映射提供同一组稳定标识。
    如果各模块直接使用中文标题或临时字符串，字段重命名后就无法可靠关联客户档案、
    保额分配表与理赔说明；固定枚举可以避免这种跨模块漂移。
    """

    DISEASE = "disease"
    MEDICAL = "medical"
    DISABILITY = "disability"
    LONG_TERM_CARE = "long_term_care"
    DEATH = "death"
    WEALTH_MANAGEMENT = "wealth_management"
    RETIREMENT_SAVINGS = "retirement_savings"
    LEGACY_RESERVE = "legacy_reserve"


class CoverageNeedAmounts(_StrictInsuranceProfileModel):
    """一个家庭保障维度的现有、目标和缺口金额。

    三个金额均以人民币“元”为数据库和领域模型的唯一计量单位；“万元”只是展示换算，
    不能写回本模型，否则同一字段会出现两套单位。``measurement_basis`` 记录该金额
    代表的业务口径，例如“重疾一次性给付总额”或“年度医疗费用报销限额”。八个维度的
    金额不能脱离各自口径直接相加，因此该说明是方案生成时不可省略的上下文。

    如果没有本模型，调用方可以把任意手填的 ``gap_amount`` 与已有、目标金额同时
    写入档案，后续方案推荐便会基于互相矛盾的缺口分配保额。模型校验会在创建、读取
    和更新客户档案时统一阻止这种不一致。
    """

    existing_amount: Decimal = Field(
        ge=0,
        description="当前家庭在本维度已有的有效保障金额，单位为人民币元。",
    )
    target_amount: Decimal = Field(
        ge=0,
        description="当前家庭在本维度建议达到的目标保障金额，单位为人民币元。",
    )
    gap_amount: Decimal = Field(
        ge=0,
        description="目标保障扣除现有保障后的非负缺口，单位为人民币元。",
    )
    measurement_basis: str = Field(
        min_length=1,
        description="说明本维度金额代表的一次性给付、年度限额或资金储备等计量口径。",
    )

    @model_validator(mode="after")
    def validate_gap(self) -> CoverageNeedAmounts:
        """强制保障缺口等于 ``max(target_amount - existing_amount, 0)``。"""

        expected_gap = max(
            self.target_amount - self.existing_amount,
            Decimal("0"),
        )
        if self.gap_amount != expected_gap:
            raise ValueError(
                "gap_amount must equal max(target_amount - existing_amount, 0)"
            )
        return self

    def amounts_in_ten_thousand_yuan(self) -> dict[str, Decimal]:
        """返回仅供展示使用的“万元”金额，不改变档案中的人民币元原值。"""

        unit = Decimal("10000")
        return {
            "existing_amount": self.existing_amount / unit,
            "target_amount": self.target_amount / unit,
            "gap_amount": self.gap_amount / unit,
        }


class CoverageNeeds(_StrictInsuranceProfileModel):
    """客户家庭在八个保障维度上的完整汇总需求。

    ``CustomerProfile.coverage_needs`` 本身允许为 ``None``，表示尚未完成保障需求录入；
    一旦存在，则本模型的八个必填字段保证不能只提供其中几项。方案推荐工作流据此可以
    明确区分“资料尚未补齐”和“八维金额均已确认”，而不需要猜测缺失维度是否等于零。

    该结构是家庭汇总，不按成员重复保存。成员级已有保单仍由
    ``InsurancePolicy.insured_member_id`` 表达；方案推荐在保额分配阶段结合家庭责任，
    再把这里的总体缺口分配到具体成员、险种和保障责任。
    """

    disease: CoverageNeedAmounts
    medical: CoverageNeedAmounts
    disability: CoverageNeedAmounts
    long_term_care: CoverageNeedAmounts
    death: CoverageNeedAmounts
    wealth_management: CoverageNeedAmounts
    retirement_savings: CoverageNeedAmounts
    legacy_reserve: CoverageNeedAmounts

    def by_dimension(self) -> dict[CoverageDimension, CoverageNeedAmounts]:
        """按稳定枚举返回八维映射，供工作流统一遍历并生成表格。"""

        return {
            CoverageDimension.DISEASE: self.disease,
            CoverageDimension.MEDICAL: self.medical,
            CoverageDimension.DISABILITY: self.disability,
            CoverageDimension.LONG_TERM_CARE: self.long_term_care,
            CoverageDimension.DEATH: self.death,
            CoverageDimension.WEALTH_MANAGEMENT: self.wealth_management,
            CoverageDimension.RETIREMENT_SAVINGS: self.retirement_savings,
            CoverageDimension.LEGACY_RESERVE: self.legacy_reserve,
        }


class FieldEvidence(_StrictInsuranceProfileModel):
    """正式客户档案中单个字段的来源、确认状态与置信信息。

    此模型服务于内部诊断和审计，不直接向客户展示。``confirmed`` 为 ``False`` 或
    ``confidence`` 小于 1 时，保障检视结果会显式提示该字段尚未完全确认，避免将
    推测性信息当作既定事实。
    """

    source: FactSource
    source_reference: str | None = None
    confirmed: bool = True
    confidence: Decimal = Field(default=Decimal("1"), ge=0, le=1)
    observed_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class FamilyMember(_StrictInsuranceProfileModel):
    """家庭成员的身份、收入、健康与退休规划事实。

    多数业务字段允许为 ``None``，表示尚未收集而非数值为零。保障计算器会根据
    各维度所需的最小事实集决定继续计算或发起补充资料请求。
    """

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    relationship: Relationship
    age: int | None = Field(default=None, ge=0, le=120)
    gender: Gender | None = None
    occupation: str | None = None
    occupation_risk_class: int | None = Field(default=None, ge=1, le=6)
    city: str | None = None
    economic_pillar: bool = False
    income_share: Decimal | None = Field(default=None, ge=0, le=1)
    social_insurance_type: str | None = None
    health_summary: str | None = None
    family_medical_history: str | None = None
    healthcare_preference: HealthcarePreference | None = None
    desired_retirement_age: int | None = Field(default=None, ge=40, le=80)
    desired_retirement_monthly_spending: Decimal | None = Field(default=None, ge=0)
    estimated_social_pension_monthly: Decimal | None = Field(default=None, ge=0)
    existing_commercial_retirement_monthly: Decimal | None = Field(default=None, ge=0)


class Liability(_StrictInsuranceProfileModel):
    """家庭需要清偿的一笔负债余额，例如房贷或经营贷。"""

    id: str
    kind: str
    balance: Decimal = Field(ge=0)


class EducationPlan(_StrictInsuranceProfileModel):
    """针对指定子女的教育资金目标，金额为家庭承担的目标责任。"""

    child_member_id: str
    target_amount: Decimal = Field(ge=0)


class ParentSupportPlan(_StrictInsuranceProfileModel):
    """针对指定父母成员的赡养资金目标，金额为家庭承担的目标责任。"""

    parent_member_id: str
    target_amount: Decimal = Field(ge=0)


class FinancialProfile(_StrictInsuranceProfileModel):
    """家庭层面的收入、资产、负债和保费预算事实。

    该模型的数值均按家庭汇总；当计算器需要分配到经济支柱时，会使用成员的
    ``income_share``，从而避免在双收入家庭中重复计入同一笔家庭责任。
    """

    currency: str = Field(default="CNY", min_length=3, max_length=3)
    annual_income: Decimal | None = Field(default=None, ge=0)
    monthly_expenses: Decimal | None = Field(default=None, ge=0)
    # ``None`` 表示未知，``[]`` 表示已明确确认没有负债。两者会导致不同的
    # 计算结果：未知负债必须要求补充资料，不能静默按零处理。
    liabilities: list[Liability] | None = None
    liquid_assets: Decimal | None = Field(default=None, ge=0)
    non_liquid_assets: Decimal | None = Field(default=None, ge=0)
    annual_premium_budget: Decimal | None = Field(default=None, ge=0)
    income_stability: IncomeStability | None = None
    income_structure: str | None = None


class InsurancePolicy(_StrictInsuranceProfileModel):
    """客户已持有的一份商业保单及其可用于测算的责任信息。

    保单是否计入当前保障并非只看保额：必须同时满足状态为有效、尚未生效日期不在
    未来，且未过期。责任未知的字段保持为空，避免以不完整保单制造虚假的充足保障。
    """

    id: str
    insured_member_id: str
    category: PolicyCategory
    status: PolicyStatus = PolicyStatus.UNKNOWN
    sum_assured: Decimal | None = Field(default=None, ge=0)
    accident_medical_limit: Decimal | None = Field(default=None, ge=0)
    annual_retirement_cashflow: Decimal | None = Field(default=None, ge=0)
    medical_responsibilities: set[MedicalResponsibility] = Field(default_factory=set)
    effective_date: date | None = None
    expiry_date: date | None = None
    annual_premium: Decimal | None = Field(default=None, ge=0)
    payment_end_date: date | None = None
    beneficiary: str | None = None

    def is_effective(self, as_of: date) -> bool:
        """以保守规则判断保单能否计入给定测算日的现有保障。

        仅 ``ACTIVE`` 保单可计入；未来生效或已过期的保单一律排除。日期缺失并不
        自动使有效保单失效，但这并不代表条款责任已完整，报告仍需提示人工核验。
        """

        if self.status is not PolicyStatus.ACTIVE:
            return False
        if self.effective_date is not None and self.effective_date > as_of:
            return False
        return self.expiry_date is None or self.expiry_date >= as_of


class CustomerProfileFacts(_StrictInsuranceProfileModel):
    """客户档案中可由业务调用方提交的完整事实正文。

    ``customer_id`` 是档案与工作流任务关联的不可变主体标识。模型验证成员引用、
    保单和规划数据的完整性，但不把未知事实补成零或空集合；只有来源明确且确认过
    的资料才应写入本模型。

    本模型有意不包含 ``field_evidence``。它用于客户档案 create Tool 等“提交正文”的
    边界，让 Pydantic 生成的 Tool Schema 从机器层面就不向 LLM 暴露系统维护字段。如果
    create Tool 直接使用 ``CustomerProfile``，Prompt 即使写了“不要填写”，模型仍会看见
    该字段并可能生成它，随后又必然被 ``CustomerProfileMemoryModule`` 拒绝。

    ``CustomerProfile`` 在本模型之上增加持久化审计字段，因此创建正文和正式文档共用
    同一套业务字段、成员引用校验与辅助方法，不会因复制两份 Schema 而逐渐漂移。
    """

    customer_id: str = Field(min_length=1)
    household_name: str = Field(min_length=1)
    marital_status: str | None = None
    education_planning_intent: bool | None = None
    # ``customer_type`` 是正式档案可选事实。方案推荐只在任务快照中判型，除非以后由
    # 用户明确调用客户档案写入能力，否则不会把任务内结果自动写回这里。
    customer_type: CustomerType | None = None
    # ``focus_topic`` 在正式档案中只是一个可选的最近确认主题；v12 每个新任务都会使用
    # 自己的任务内主题，不能把这里的历史值静默当成本次已经确认的主题。
    focus_topic: FocusTopic | None = None
    members: list[FamilyMember] = Field(default_factory=list)
    financial: FinancialProfile = Field(default_factory=FinancialProfile)
    # ``None`` 表示尚未收集现有保障，绝不能强制转换为空列表，否则会制造出
    # 虚假的“完全没有保障”缺口，并诱导报告给出不可靠的建议。
    policies: list[InsurancePolicy] | None = None
    # 家庭级八维保障需求允许整体缺失；一旦提供，CoverageNeeds 会要求八个维度完整，
    # 且每个维度的 gap_amount 必须与已有、目标金额严格一致。
    coverage_needs: CoverageNeeds | None = None
    education_plans: list[EducationPlan] | None = None
    parent_support_plans: list[ParentSupportPlan] | None = None

    @model_validator(mode="after")
    def validate_references(self) -> CustomerProfileFacts:
        """验证家庭成员标识唯一，且所有跨对象引用均指向已知成员。

        此校验在档案创建、局部更新和候选记忆确认时都会执行，确保计算器无需处理
        悬空保单或规划记录。校验失败会阻止不一致数据进入主体记忆。
        """

        member_ids = [member.id for member in self.members]
        if len(member_ids) != len(set(member_ids)):
            raise ValueError("family member ids must be unique")
        known = set(member_ids)
        for policy in self.policies or []:
            if policy.insured_member_id not in known:
                raise ValueError(
                    f"policy {policy.id!r} references unknown member {policy.insured_member_id!r}"
                )
        for plan in self.education_plans or []:
            if plan.child_member_id not in known:
                raise ValueError(
                    f"education plan references unknown member {plan.child_member_id!r}"
                )
        for plan in self.parent_support_plans or []:
            if plan.parent_member_id not in known:
                raise ValueError(
                    f"parent support plan references unknown member {plan.parent_member_id!r}"
                )
        return self

    def member(self, member_id: str) -> FamilyMember:
        """按稳定成员 ID 获取成员；不存在时抛出 ``KeyError``。"""

        try:
            return next(member for member in self.members if member.id == member_id)
        except StopIteration as exc:
            raise KeyError(f"unknown family member: {member_id}") from exc

    def effective_policies(self, as_of: date) -> list[InsurancePolicy]:
        """返回在给定测算日有效的保单，供各保障维度统一复用。"""

        return [policy for policy in self.policies or [] if policy.is_effective(as_of)]


class CustomerProfile(CustomerProfileFacts):
    """持久化到主体记忆中的权威客户档案。

    业务正文继承自 ``CustomerProfileFacts``；``field_evidence`` 只由
    ``CustomerProfileMemoryModule`` 根据可信写入来源和真实文档差异生成。读取和整文档
    更新仍使用本模型，以便完整保留已有审计信息；创建 Tool 则只接收
    ``CustomerProfileFacts``。如果把这两种边界混成一个模型，系统字段会再次出现在模型
    可写 Schema 中，Prompt、Pydantic 和 Handler 的所有权便会互相冲突。
    """

    field_evidence: dict[str, FieldEvidence] = Field(default_factory=dict)
