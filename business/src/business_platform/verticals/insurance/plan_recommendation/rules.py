"""保险方案推荐 v15 的确定性计算、引用校验和快照规则。

AI 负责提出业务判断，本模块负责把这些判断变成可信结果：生成稳定 ID、冻结快照、核对
成员和产品引用、计算保费、判断预算、比较正式档案与保单数据，并阻止已确认事实被任务
内修改。把这些规则集中在一个模块，可以保证 objective、subjective 和最终装配使用同一
套金额口径；如果各 Handler 各写一遍，最容易出现一边按新增保费判断预算、另一边按
“已有＋新增”判断预算的隐蔽分叉。
"""

from __future__ import annotations

import calendar
import json
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from hashlib import sha256
from typing import NoReturn

from pydantic import BaseModel

from business_platform.verticals.insurance.models import (
    CoverageDimension,
    CustomerProfile,
    CustomerProfileFacts,
    CustomerType,
    FamilyMember,
    FocusTopic,
    FocusTopicKind,
    PolicyCategory,
    PolicyStatus,
    Relationship,
)
from business_platform.verticals.insurance.plan_recommendation.models import (
    AdjustedPlanCandidate,
    AdjustedPlanDraft,
    AdjustedPlanValidationResult,
    AdjustedPremiumLine,
    AnnualPremiumBudget,
    BUDGET_TOLERANCE_FACTOR,
    ClaimEvidenceConclusion,
    ClaimScenarioAnalysis,
    ClaimScenarioAnalysisDraft,
    ClaimScenarioCheck,
    ClaimScenarioType,
    ConfirmedCustomerContextSnapshot,
    CoverageAllocation,
    CriticalFieldAssessment,
    CriticalFieldFinding,
    CriticalFieldRule,
    CustomerContextAnswerBatch,
    CustomerContextCompletionState,
    CustomerContextFieldState,
    CustomerTypeAssessment,
    CustomerTypeCandidate,
    DifferenceKind,
    ExistingPolicyAction,
    ExistingPolicyDisposition,
    ExistingPolicyLoadOutput,
    ExistingPolicyPosition,
    ExistingPolicyPositionDraft,
    ExistingPolicyRecord,
    ExistingPolicySnapshot,
    ExistingPremiumLine,
    GenerateProductOffersDraft,
    FieldValueStatus,
    InsurancePlanSnapshot,
    LoadedCustomerContextCandidate,
    NewPremiumLine,
    ObjectivePlanDraft,
    ObjectivePlanProductSelectionDraft,
    PaymentFrequency,
    PlanAssumption,
    PlanAssumptionDraft,
    PlanFieldChange,
    PlanProductLine,
    PlanProductSelectionDraft,
    PolicyProfileDifference,
    PreliminaryInsurabilityAssessment,
    PreliminaryInsurabilityAssessmentDraft,
    PreliminaryInsurabilityFinding,
    PremiumCalculationResult,
    ProductOffer,
    ProductOfferDraft,
    ProductOfferSnapshot,
    ProductOfferSnapshotDraft,
    RiskLevel,
    SnapshotReference,
    SourceExistingPolicySnapshot,
    StoredCustomerProfileSnapshot,
    StructureAdjustmentOption,
    StructureAdjustmentOptions,
    StructureAdjustmentOptionsDraft,
    WorkingCustomerContextSnapshot,
)
from business_platform.verticals.insurance.plan_recommendation.model_context import (
    ClaimScenarioEvidenceBundle,
    ProductAllocationOptionModelContext,
    build_product_allocation_options,
)
from business_platform.workflows import (
    WorkflowExecutionIssue,
    WorkflowHandlerExecutionError,
)

_CENT = Decimal("0.01")
_TEN_THOUSAND = Decimal(10000)


def utc_now() -> datetime:
    """返回带 UTC 时区的当前时间，供所有任务快照统一使用。"""

    return datetime.now(UTC)


def canonical_json(value: object) -> str:
    """把业务对象转换为字段顺序稳定的 JSON。"""

    normalized = (
        value.model_dump(mode="json") if isinstance(value, BaseModel) else value
    )

    def json_default(item: object) -> object:
        if isinstance(item, BaseModel):
            return item.model_dump(mode="json")
        if isinstance(item, Decimal):
            return str(item)
        if isinstance(item, (date, datetime)):
            return item.isoformat()
        raise TypeError(f"unsupported canonical JSON value: {type(item).__name__}")

    return json.dumps(
        normalized,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=json_default,
    )


def fingerprint(value: object) -> str:
    """生成快照比较和恢复使用的稳定 SHA-256 fingerprint。"""

    return sha256(canonical_json(value).encode("utf-8")).hexdigest()


def stable_id(prefix: str, *parts: object) -> str:
    """根据可信业务字段生成稳定、可恢复但不泄露全文的短 ID。"""

    digest = fingerprint(list(parts))[:20]
    return f"{prefix}-{digest}"


def domain_failure(
    *,
    reason_code: str,
    path: str,
    message: str,
    actual_values: tuple[str, ...] = (),
    allowed_values: tuple[str, ...] = (),
    suggestion: str = "",
) -> NoReturn:
    """从最深层业务规则直接产生可持久化的强类型 WorkflowFailure 根因。"""

    raise WorkflowHandlerExecutionError(
        message,
        reason_code=reason_code,
        issues=(
            WorkflowExecutionIssue(
                reason_code=reason_code,
                path=path,
                message=message,
                actual_values=actual_values,
                allowed_values=allowed_values,
                suggestion=suggestion,
            ),
        ),
    )


def snapshot_reference(
    *, kind: str, snapshot_id: str, revision: int, value: object
) -> SnapshotReference:
    """为已校验快照生成统一引用。"""

    return SnapshotReference(
        kind=kind,
        snapshot_id=snapshot_id,
        revision=revision,
        fingerprint=fingerprint(value),
    )


def build_stored_profile_snapshot(
    *, profile: CustomerProfile, profile_version: int, customer_id: str
) -> StoredCustomerProfileSnapshot:
    """把 TaskMemoryContext 中的正式客户档案冻结为 M1 输出。"""

    if profile.customer_id != customer_id:
        domain_failure(
            reason_code="CUSTOMER_PROFILE_SUBJECT_MISMATCH",
            path="/profile/customer_id",
            message="正式客户档案与当前任务客户不一致。",
            actual_values=(profile.customer_id,),
            allowed_values=(customer_id,),
        )
    profile_payload = profile.model_dump(mode="json")
    return StoredCustomerProfileSnapshot(
        snapshot_id=stable_id("profile", customer_id, profile_version, profile_payload),
        revision=1,
        customer_id=customer_id,
        profile_version=profile_version,
        loaded_at=utc_now(),
        profile=profile,
        fingerprint=fingerprint(profile_payload),
    )


def _policy_is_effective(record: object, *, as_of: date) -> bool:
    """不采信 AI 的布尔结论，按状态和日期重新判断保单有效性。"""

    status = record.status
    effective_date = record.effective_date
    coverage_end_date = record.coverage_end_date
    if status is not PolicyStatus.ACTIVE:
        return False
    if effective_date is not None and effective_date > as_of:
        return False
    return coverage_end_date is None or coverage_end_date >= as_of


def normalize_existing_policy_snapshot(
    *,
    source_snapshot: SourceExistingPolicySnapshot,
) -> ExistingPolicyLoadOutput:
    """根据 API 来源快照形成同任务冻结的规范化快照。

    ``source_snapshot`` 已经由领域 Adapter 完成 HTTP 响应映射、主体、日期和成员引用校验。
    本函数只负责内部计算合同：保留 API policy_id，重新判断 ``is_effective``，生成独立的
    normalized snapshot ID 和 fingerprint。把这一步留在确定性规则层，可以保证下游永远不会
    直接采信 API 自带的 ``is_effective`` 布尔值。
    """

    policies: list[ExistingPolicyRecord] = []
    for record in source_snapshot.policies:
        policies.append(
            ExistingPolicyRecord(
                # API 的 policy_id 是当前外部保单系统的稳定身份。来源快照已经检查唯一性，
                # 规范化层直接保留它，后续错误可以精确追溯到同一条来源记录。
                policy_id=record.policy_id,
                policy_number=record.policy_number,
                product_name=record.product_name,
                policy_category=record.policy_category,
                insurer=record.insurer,
                policyholder_member_id=record.policyholder_member_id,
                insured_member_id=record.insured_member_id,
                status=record.status,
                is_effective=_policy_is_effective(
                    record,
                    as_of=source_snapshot.as_of,
                ),
                sum_assured=record.sum_assured,
                first_premium=record.first_premium,
                installment_premium=record.installment_premium,
                annual_premium=record.annual_premium,
                payment_frequency=record.payment_frequency,
                payment_completed=record.payment_completed,
                effective_date=record.effective_date,
                coverage_end_date=record.coverage_end_date,
                payment_end_date=record.payment_end_date,
                next_due_date=record.next_due_date,
                coverage_term=record.coverage_term,
                beneficiary=record.beneficiary,
                allows_top_up=record.allows_top_up,
                claim_status=record.claim_status,
                accumulated_claim_count=record.accumulated_claim_count,
                accumulated_claim_amount=record.accumulated_claim_amount,
            )
        )
    normalized_payload = [item.model_dump(mode="json") for item in policies]
    normalized = ExistingPolicySnapshot(
        snapshot_id=stable_id(
            "policy-snapshot",
            source_snapshot.customer_id,
            source_snapshot.as_of,
            normalized_payload,
        ),
        source_snapshot_id=source_snapshot.snapshot_id,
        customer_id=source_snapshot.customer_id,
        as_of=source_snapshot.as_of,
        policies=tuple(policies),
        fingerprint=fingerprint(normalized_payload),
    )
    return ExistingPolicyLoadOutput(
        source_snapshot=source_snapshot,
        normalized_snapshot=normalized,
    )


def _display_value(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, BaseModel):
        return canonical_json(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value)


def reconcile_profile_and_policies(
    *,
    profile_snapshot: StoredCustomerProfileSnapshot,
    policy_snapshot: ExistingPolicySnapshot,
) -> LoadedCustomerContextCandidate:
    """逐保单比较正式档案和存量保单来源，并明确外部保单优先。"""

    if profile_snapshot.customer_id != policy_snapshot.customer_id:
        domain_failure(
            reason_code="LOADED_CONTEXT_SUBJECT_MISMATCH",
            path="/customer_id",
            message="正式档案快照和存量保单快照不属于同一客户。",
        )
    profile_policies = {
        item.id: item for item in (profile_snapshot.profile.policies or [])
    }
    source_by_number = {item.policy_number: item for item in policy_snapshot.policies}
    differences: list[PolicyProfileDifference] = []

    for policy_key, profile_policy in sorted(profile_policies.items()):
        source_policy = source_by_number.get(policy_key)
        if source_policy is None:
            differences.append(
                PolicyProfileDifference(
                    difference_id=stable_id(
                        "policy-difference", policy_key, "only-profile"
                    ),
                    kind=DifferenceKind.ONLY_IN_PROFILE,
                    policy_key=policy_key,
                    field_path="/policies",
                    profile_value=policy_key,
                    policy_source_value=None,
                    explanation=(
                        "正式档案记录了这份保单，但本次存量保单来源没有返回；方案计算"
                        "不采用档案中的该记录。"
                    ),
                )
            )
            continue
        fields = (
            ("category", profile_policy.category, source_policy.policy_category),
            ("status", profile_policy.status, source_policy.status),
            ("sum_assured", profile_policy.sum_assured, source_policy.sum_assured),
            (
                "annual_premium",
                profile_policy.annual_premium,
                source_policy.annual_premium,
            ),
            (
                "effective_date",
                profile_policy.effective_date,
                source_policy.effective_date,
            ),
            (
                "expiry_date",
                profile_policy.expiry_date,
                source_policy.coverage_end_date,
            ),
        )
        for field_name, profile_value, source_value in fields:
            if _display_value(profile_value) == _display_value(source_value):
                continue
            differences.append(
                PolicyProfileDifference(
                    difference_id=stable_id(
                        "policy-difference",
                        policy_key,
                        field_name,
                        profile_value,
                        source_value,
                    ),
                    kind=DifferenceKind.FIELD_MISMATCH,
                    policy_key=policy_key,
                    field_path=f"/policies/{policy_key}/{field_name}",
                    profile_value=_display_value(profile_value),
                    policy_source_value=_display_value(source_value),
                    explanation=(
                        "两份数据在该字段不一致；本次方案计算采用存量保单来源的值。"
                    ),
                )
            )

    for policy_number in sorted(set(source_by_number) - set(profile_policies)):
        differences.append(
            PolicyProfileDifference(
                difference_id=stable_id(
                    "policy-difference", policy_number, "only-source"
                ),
                kind=DifferenceKind.ONLY_IN_POLICY_SOURCE,
                policy_key=policy_number,
                field_path="/policies",
                profile_value=None,
                policy_source_value=policy_number,
                explanation=(
                    "本次存量保单来源返回了这份保单，但正式档案没有记录；方案计算采用"
                    "该存量保单。"
                ),
            )
        )

    lines = [
        f"客户：{profile_snapshot.profile.household_name}",
        f"正式档案版本：{profile_snapshot.profile_version}",
        f"存量保单数量：{len(policy_snapshot.policies)}",
        "计算规则：正式档案 policies 与存量保单不一致时，以本次存量保单快照为准。",
    ]
    if differences:
        lines.append("需要确认的差异：")
        lines.extend(
            f"- {item.policy_key} {item.field_path}：档案={item.profile_value or '无'}；"
            f"保单来源={item.policy_source_value or '无'}。"
            for item in differences
        )
    else:
        lines.append("未发现影响本次计算的保单差异。")
    return LoadedCustomerContextCandidate(
        stored_profile_snapshot=profile_snapshot,
        existing_policy_snapshot=policy_snapshot,
        differences=tuple(differences),
        display_text="\n".join(lines),
    )


def initial_customer_context_state(
    *,
    loaded: LoadedCustomerContextCandidate,
    customer_type_candidates: tuple[CustomerTypeCandidate, ...],
    recommended_customer_type: CustomerType,
    proposed_focus_topic: FocusTopic,
) -> CustomerContextCompletionState:
    """根据正式档案和首轮 AI 建议建立 M5 的任务内工作状态。"""

    profile = CustomerProfileFacts.model_validate(
        loaded.stored_profile_snapshot.profile.model_dump(
            mode="json", exclude={"field_evidence"}
        )
    )
    recommended = next(
        (
            item.customer_type
            for item in customer_type_candidates
            if item.customer_type.primary_type
            == recommended_customer_type.primary_type
        ),
        None,
    )
    if recommended is None:
        domain_failure(
            reason_code="CUSTOMER_TYPE_RECOMMENDATION_INVALID",
            path="/recommended_customer_type",
            message="推荐客户类型不在当前候选列表中。",
        )
    formal_type = profile.customer_type
    if formal_type is not None:
        candidates = (
            customer_type_candidates
            if any(
                item.customer_type.primary_type == formal_type.primary_type
                for item in customer_type_candidates
            )
            else (
                CustomerTypeCandidate(
                    customer_type=formal_type,
                    confidence=Decimal(1),
                    reasoning="正式客户档案已保存该客户类型。",
                ),
                *customer_type_candidates[:2],
            )
        )
        selected = formal_type
        confirmed = True
        confidence = Decimal(1)
        reasoning = "采用正式客户档案中已经确认的客户类型。"
    else:
        candidates = customer_type_candidates
        selected = recommended
        confirmed = False
        selected_candidate = next(
            item for item in candidates if item.customer_type == selected
        )
        confidence = selected_candidate.confidence
        reasoning = selected_candidate.reasoning

    formal_focus = profile.focus_topic
    focus = formal_focus or proposed_focus_topic
    budget = (
        AnnualPremiumBudget(
            maximum_amount=profile.financial.annual_premium_budget,
            salesperson_statement="来自正式档案的年度保费预算，等待本次任务确认。",
        )
        if profile.financial.annual_premium_budget is not None
        and profile.financial.annual_premium_budget > 0
        else None
    )
    return CustomerContextCompletionState(
        profile=profile,
        field_states=build_field_states(profile=profile),
        customer_type_assessment=CustomerTypeAssessment(
            selected_type=selected,
            candidates=candidates[:3],
            confidence=confidence,
            confirmed=confirmed,
            reasoning=reasoning,
        ),
        focus_topic=focus,
        # 正式档案的 focus_topic 可能属于上一次咨询，不能自动视为本次已确认。
        focus_topic_confirmed=False,
        annual_budget=budget,
        annual_budget_confirmed=False,
        completed_rounds=0,
    )


def _explicit_updates(model: BaseModel) -> dict[str, object]:
    """只返回回答中真正提交的字段，避免默认 None 覆盖旧事实。"""

    return {
        name: getattr(model, name)
        for name in model.model_fields_set
        if name not in {"member_id"} and getattr(model, name) is not None
    }


def _merge_member_update(
    members: list[FamilyMember], *, update: BaseModel
) -> list[FamilyMember]:
    member_id = str(update.member_id)
    existing_index = next(
        (index for index, item in enumerate(members) if item.id == member_id), None
    )
    changes = _explicit_updates(update)
    if existing_index is None:
        if changes.get("name") is None or changes.get("relationship") is None:
            domain_failure(
                reason_code="NEW_TASK_MEMBER_IDENTITY_INCOMPLETE",
                path=f"/member_updates/{member_id}",
                message="在任务快照中新增成员时必须同时提供姓名和关系。",
                suggestion="补充 name 和 relationship。",
            )
        members.append(FamilyMember(id=member_id, **changes))
        return members

    current = members[existing_index]
    protected = {"name", "relationship"}
    for field_name, value in changes.items():
        current_value = getattr(current, field_name)
        if field_name in protected and current_value != value:
            domain_failure(
                reason_code="CUSTOMER_CONTEXT_PROTECTED_FIELD_MUTATION",
                path=f"/profile/members/{member_id}/{field_name}",
                message="客户信息补全不能修改已加载的成员身份事实。",
                actual_values=(str(value),),
                allowed_values=(str(current_value),),
            )
        if current_value is not None and value is not None and current_value != value:
            domain_failure(
                reason_code="CUSTOMER_CONTEXT_PROTECTED_FIELD_MUTATION",
                path=f"/profile/members/{member_id}/{field_name}",
                message="客户信息补全只能填写缺失值，不能静默覆盖已加载事实。",
                actual_values=(str(value),),
                allowed_values=(str(current_value),),
                suggestion="如原事实有误，请结束本任务并通过正式档案流程处理。",
            )
    members[existing_index] = current.model_copy(update=changes)
    return members


def apply_customer_context_answer(
    *, state: CustomerContextCompletionState, answer: CustomerContextAnswerBatch
) -> CustomerContextCompletionState:
    """把一批销售人员回答合并进任务快照，并保护已加载事实。"""

    expected_round = state.completed_rounds + 1
    if answer.round_number != expected_round:
        domain_failure(
            reason_code="CUSTOMER_CONTEXT_ANSWER_ROUND_MISMATCH",
            path="/customer_context_answer/round_number",
            message="客户信息回答轮次与当前待答轮次不一致。",
            actual_values=(str(answer.round_number),),
            allowed_values=(str(expected_round),),
        )
    members = list(state.profile.members)
    for member_update in answer.member_updates:
        members = _merge_member_update(members, update=member_update)

    financial = state.profile.financial
    if answer.financial_update is not None:
        changes = _explicit_updates(answer.financial_update)
        for field_name, value in changes.items():
            current_value = getattr(financial, field_name)
            if (
                current_value is not None
                and value is not None
                and current_value != value
            ):
                domain_failure(
                    reason_code="CUSTOMER_CONTEXT_PROTECTED_FIELD_MUTATION",
                    path=f"/profile/financial/{field_name}",
                    message="客户信息补全不能覆盖正式档案中已经存在的财务事实。",
                    actual_values=(str(value),),
                    allowed_values=(str(current_value),),
                )
        financial = financial.model_copy(update=changes)

    coverage_needs = state.profile.coverage_needs
    if answer.coverage_needs is not None:
        if coverage_needs is not None and coverage_needs != answer.coverage_needs:
            domain_failure(
                reason_code="CUSTOMER_CONTEXT_PROTECTED_FIELD_MUTATION",
                path="/profile/coverage_needs",
                message="客户信息补全不能覆盖正式档案中已经存在的保障需求。",
            )
        coverage_needs = answer.coverage_needs

    customer_type_assessment = state.customer_type_assessment
    if answer.customer_type is not None:
        candidates = customer_type_assessment.candidates
        if not any(item.customer_type == answer.customer_type for item in candidates):
            candidates = (
                CustomerTypeCandidate(
                    customer_type=answer.customer_type,
                    confidence=Decimal(1)
                    if answer.confirm_customer_type
                    else Decimal("0.5"),
                    reasoning="销售人员在当前回答中补充的客户类型。",
                ),
                *candidates[:2],
            )
        customer_type_assessment = CustomerTypeAssessment(
            selected_type=answer.customer_type,
            candidates=candidates,
            confidence=(
                Decimal(1)
                if answer.confirm_customer_type
                else customer_type_assessment.confidence
            ),
            confirmed=answer.confirm_customer_type,
            reasoning=(
                "销售人员已确认本次任务使用的客户主类型。"
                if answer.confirm_customer_type
                else "销售人员提供了候选类型，但尚未确认。"
            ),
        )

    focus_topic = answer.focus_topic or state.focus_topic
    focus_confirmed = (
        answer.confirm_focus_topic
        if answer.focus_topic is not None
        else state.focus_topic_confirmed
    )
    annual_budget = answer.annual_budget or state.annual_budget
    budget_confirmed = (
        answer.confirm_annual_budget
        if answer.annual_budget is not None
        else state.annual_budget_confirmed
    )
    profile = state.profile.model_copy(
        update={
            "members": members,
            "financial": financial,
            "coverage_needs": coverage_needs,
            "customer_type": customer_type_assessment.selected_type,
            "focus_topic": focus_topic,
        }
    )
    return state.model_copy(
        update={
            "profile": profile,
            "field_states": build_field_states(
                profile=profile,
                answered_member_ids={item.member_id for item in answer.member_updates},
                customer_type_confirmed=customer_type_assessment.confirmed,
                focus_topic_confirmed=focus_confirmed,
                budget_confirmed=budget_confirmed,
                annual_budget=annual_budget,
            ),
            "customer_type_assessment": customer_type_assessment,
            "focus_topic": focus_topic,
            "focus_topic_confirmed": focus_confirmed,
            "annual_budget": annual_budget,
            "annual_budget_confirmed": budget_confirmed,
            "completed_rounds": answer.round_number,
            "last_applied_answer_round": answer.round_number,
        }
    )


def build_field_states(
    *,
    profile: CustomerProfileFacts,
    answered_member_ids: set[str] | None = None,
    customer_type_confirmed: bool | None = None,
    focus_topic_confirmed: bool | None = None,
    budget_confirmed: bool | None = None,
    annual_budget: AnnualPremiumBudget | None = None,
) -> tuple[CustomerContextFieldState, ...]:
    """为关键字段生成可审核的来源状态，不复制整份 field_evidence。"""

    answered = answered_member_ids or set()
    states: list[CustomerContextFieldState] = []
    for member in profile.members:
        for field_name in (
            "relationship",
            "age",
            "gender",
            "occupation",
            "occupation_risk_class",
            "health_summary",
        ):
            value = getattr(member, field_name)
            states.append(
                CustomerContextFieldState(
                    field_path=f"/profile/members/{member.id}/{field_name}",
                    status=(
                        FieldValueStatus.CONFIRMED
                        if value is not None
                        else FieldValueStatus.MISSING
                    ),
                    source=(
                        "salesperson_answer"
                        if member.id in answered
                        else "formal_profile"
                    ),
                    confirmed=value is not None,
                )
            )
    for path, value, confirmed in (
        ("/customer_type", profile.customer_type, customer_type_confirmed),
        ("/focus_topic", profile.focus_topic, focus_topic_confirmed),
        (
            "/annual_budget",
            annual_budget or profile.financial.annual_premium_budget,
            budget_confirmed,
        ),
    ):
        states.append(
            CustomerContextFieldState(
                field_path=path,
                status=(
                    FieldValueStatus.CONFIRMED
                    if value is not None and bool(confirmed)
                    else FieldValueStatus.MISSING
                ),
                source=("salesperson_answer" if confirmed else "formal_profile"),
                confirmed=bool(value is not None and confirmed),
            )
        )
    return tuple(states)


def critical_field_rules() -> tuple[CriticalFieldRule, ...]:
    """返回 v12 第一版关键字段目录；它不改变 CustomerProfile 必填性。"""

    return (
        CriticalFieldRule(
            field_path="/profile/members",
            risk_level=RiskLevel.HIGH,
            required_when="本次任务必须至少确定一名拟保障成员",
            can_infer=False,
            requires_confirmation=True,
            reason="没有拟保障成员就无法判断可投性、责任或报价。",
        ),
        CriticalFieldRule(
            field_path="/customer_type",
            risk_level=RiskLevel.HIGH,
            required_when="执行 M01 客户判型",
            can_infer=True,
            requires_confirmation=True,
            reason="客户类型会影响方案解释角度，但不能反向生成客户事实。",
        ),
        CriticalFieldRule(
            field_path="/focus_topic",
            risk_level=RiskLevel.HIGH,
            required_when="执行 S01 主题锁定",
            can_infer=True,
            requires_confirmation=True,
            reason="本次咨询主题决定方案优先顺序。",
        ),
        CriticalFieldRule(
            field_path="/annual_budget",
            risk_level=RiskLevel.HIGH,
            required_when="执行 S02 保费水温和 G06",
            can_infer=False,
            requires_confirmation=True,
            reason="预算直接决定方案是否可以继续收敛。",
        ),
        CriticalFieldRule(
            field_path="/profile/financial/annual_income",
            risk_level=RiskLevel.HIGH,
            required_when="主题涉及身故责任、教育、养老、财富或综合保障",
            can_infer=False,
            requires_confirmation=True,
            reason="较大责任和保额需要收入基础。",
        ),
        CriticalFieldRule(
            field_path="/profile/financial/liabilities",
            risk_level=RiskLevel.HIGH,
            required_when="主题涉及身故责任或综合家庭责任",
            can_infer=False,
            requires_confirmation=True,
            reason="未知负债会使身故责任和缺口明显失真。",
        ),
        CriticalFieldRule(
            field_path="/communication_preference",
            risk_level=RiskLevel.LOW,
            required_when="生成销售沟通话术",
            can_infer=True,
            requires_confirmation=False,
            reason="只影响表达方式，不改变金额、可投性或合同结构。",
        ),
    )


def assess_critical_fields(
    state: CustomerContextCompletionState,
) -> CriticalFieldAssessment:
    """按当前场景判断高风险缺失和可以留作假设的低风险细节。"""

    findings: list[CriticalFieldFinding] = []
    unresolved: list[str] = []
    rules = {item.field_path: item for item in critical_field_rules()}

    def record(path: str, present: bool, reason: str) -> None:
        rule = rules.get(path)
        risk = rule.risk_level if rule is not None else RiskLevel.HIGH
        status = FieldValueStatus.CONFIRMED if present else FieldValueStatus.MISSING
        findings.append(
            CriticalFieldFinding(
                field_path=path,
                risk_level=risk,
                status=status,
                reason=reason,
            )
        )
        if risk is RiskLevel.HIGH and not present:
            unresolved.append(path)

    members = state.profile.members
    record(
        "/profile/members",
        bool(members),
        "至少要有一名拟保障成员。",
    )
    insured_candidates = [
        item
        for item in members
        if item.relationship is Relationship.SELF or item.economic_pillar
    ] or members[:1]
    for member in insured_candidates:
        for field_name, label in (
            ("age", "年龄"),
            ("gender", "性别"),
            ("occupation", "职业"),
            ("occupation_risk_class", "职业风险等级"),
            ("health_summary", "基础健康情况"),
        ):
            path = f"/profile/members/{member.id}/{field_name}"
            present = getattr(member, field_name) is not None
            record(path, present, f"拟保障成员的{label}会影响初步可投性和产品选择。")

    record(
        "/customer_type",
        state.customer_type_assessment.confirmed,
        "M01 客户主类型需要在当前任务中确认。",
    )
    record(
        "/focus_topic",
        state.focus_topic_confirmed,
        "S01 本次咨询主题需要确认。",
    )
    record(
        "/annual_budget",
        state.annual_budget is not None and state.annual_budget_confirmed,
        "S02 年度保费上限需要确认。",
    )

    topic = state.focus_topic.primary_topic
    income_topics = {
        FocusTopicKind.COMPREHENSIVE_PROTECTION,
        FocusTopicKind.DEATH_RESPONSIBILITY,
        FocusTopicKind.CHILD_EDUCATION,
        FocusTopicKind.RETIREMENT,
        FocusTopicKind.WEALTH_MANAGEMENT,
        FocusTopicKind.LEGACY_PLANNING,
    }
    if topic in income_topics:
        record(
            "/profile/financial/annual_income",
            state.profile.financial.annual_income is not None,
            "当前主题需要收入基础来判断责任和保额。",
        )
    if topic in {
        FocusTopicKind.COMPREHENSIVE_PROTECTION,
        FocusTopicKind.DEATH_RESPONSIBILITY,
    }:
        record(
            "/profile/financial/liabilities",
            state.profile.financial.liabilities is not None,
            "身故责任需要区分已确认无负债和负债尚未知。",
        )
    if topic is FocusTopicKind.CHILD_EDUCATION:
        child = next(
            (item for item in members if item.relationship is Relationship.CHILD), None
        )
        record(
            "/profile/members[relationship=child]",
            child is not None and child.age is not None,
            "教育主题至少需要一名子女及其年龄阶段。",
        )

    low_path = "/communication_preference"
    findings.append(
        CriticalFieldFinding(
            field_path=low_path,
            risk_level=RiskLevel.LOW,
            status=FieldValueStatus.ASSUMED,
            reason="沟通偏好不改变方案硬边界，可在话术中采用中性表达。",
        )
    )
    return CriticalFieldAssessment(
        findings=tuple(findings),
        unresolved_high_risk_paths=tuple(dict.fromkeys(unresolved)),
        assumed_low_risk_paths=(low_path,),
    )


def formalize_assumptions(
    *, drafts: tuple[PlanAssumptionDraft, ...], source_step_id: str
) -> tuple[PlanAssumption, ...]:
    """给低风险假设生成稳定 ID，并按内容去重。"""

    result: list[PlanAssumption] = []
    seen: set[tuple[str, str]] = set()
    for item in drafts:
        key = (item.field_path, item.assumption)
        if key in seen:
            continue
        seen.add(key)
        result.append(
            PlanAssumption(
                **item.model_dump(),
                assumption_id=stable_id(
                    "assumption", source_step_id, item.field_path, item.assumption
                ),
                source_step_id=source_step_id,
            )
        )
    return tuple(result)


def formalize_customer_context_assumptions(
    *, drafts: tuple[PlanAssumptionDraft, ...], source_step_id: str
) -> tuple[PlanAssumption, ...]:
    """只允许 M5 把低风险补充写进假设账本。

    方案和话术可以保存多种设计假设，但客户事实补全阶段不能用一句“这是 AI 假设”绕过
    三轮高风险资料收集。第一版关键字段目录中只有沟通偏好是明确允许推断的低风险项；
    年龄、健康、职业、收入、负债、客户类型、主题和预算都必须走确认流程。
    """

    allowed_paths = {
        item.field_path
        for item in critical_field_rules()
        if item.risk_level is RiskLevel.LOW and item.can_infer
    }
    return formalize_assumptions(
        drafts=tuple(item for item in drafts if item.field_path in allowed_paths),
        source_step_id=source_step_id,
    )


def build_working_customer_snapshot(
    *, state: CustomerContextCompletionState
) -> WorkingCustomerContextSnapshot:
    """在 M5 成功边界冻结任务内客户档案，不触碰正式数据库。"""

    payload = {
        "profile": state.profile.model_dump(mode="json"),
        "field_states": [item.model_dump(mode="json") for item in state.field_states],
    }
    return WorkingCustomerContextSnapshot(
        snapshot_id=stable_id("working-context", payload),
        revision=max(1, state.completed_rounds + 1),
        customer_id=state.profile.customer_id,
        profile=state.profile,
        field_states=state.field_states,
        fingerprint=fingerprint(payload),
    )


def protected_context_fingerprint(value: object) -> str:
    """冻结阶段四禁止修改的客户事实、主题和预算。"""

    if isinstance(value, ConfirmedCustomerContextSnapshot):
        payload = {
            "customer_id": value.working_customer_context.customer_id,
            "profile": value.working_customer_context.profile.model_dump(mode="json"),
            "customer_type": value.customer_type_assessment.selected_type.model_dump(
                mode="json"
            ),
            "focus_topic": value.focus_topic.model_dump(mode="json"),
            "annual_budget": value.annual_budget.model_dump(mode="json"),
        }
        return fingerprint(payload)
    return fingerprint(value)


def _add_months(value: date, months: int) -> date:
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _frequency_months(frequency: PaymentFrequency) -> int | None:
    return {
        PaymentFrequency.MONTHLY: 1,
        PaymentFrequency.QUARTERLY: 3,
        PaymentFrequency.SEMIANNUAL: 6,
        PaymentFrequency.ANNUAL: 12,
        PaymentFrequency.SINGLE: None,
        PaymentFrequency.UNKNOWN: None,
    }[frequency]


def annualize_existing_policy(policy: object, *, as_of: date) -> ExistingPremiumLine:
    """计算一份存量保单未来十二个月仍需承担的保费。"""

    policy_id = str(policy.policy_id)
    if not bool(policy.is_effective):
        return ExistingPremiumLine(
            policy_id=policy_id,
            included=False,
            annualized_amount=Decimal(0),
            calculation_basis="保单在测算日无效，不计入未来年度负担。",
        )
    if bool(policy.payment_completed):
        return ExistingPremiumLine(
            policy_id=policy_id,
            included=False,
            annualized_amount=Decimal(0),
            calculation_basis="保单已经完成全部缴费，不计入未来年度负担。",
        )
    payment_end_date = policy.payment_end_date
    if payment_end_date is not None and payment_end_date < as_of:
        return ExistingPremiumLine(
            policy_id=policy_id,
            included=False,
            annualized_amount=Decimal(0),
            calculation_basis="缴费期已在测算日前结束。",
        )

    frequency = policy.payment_frequency
    installment = policy.installment_premium
    annual = policy.annual_premium
    next_due = policy.next_due_date
    one_year_end = _add_months(as_of, 12)
    if frequency is PaymentFrequency.SINGLE:
        amount = installment or policy.first_premium or annual
        if amount is None:
            domain_failure(
                reason_code="PREMIUM_CALCULATION_INPUT_INVALID",
                path=f"/existing_policies/{policy_id}/premium",
                message="未完成趸缴的保单缺少本次应缴金额。",
            )
        if next_due is not None and not (as_of <= next_due <= one_year_end):
            amount = Decimal(0)
        return ExistingPremiumLine(
            policy_id=policy_id,
            included=amount > 0,
            annualized_amount=amount.quantize(_CENT, rounding=ROUND_HALF_UP),
            calculation_basis="未完成趸缴在未来十二个月内只计实际一次应缴金额。",
        )

    interval_months = _frequency_months(frequency)
    if interval_months is None:
        domain_failure(
            reason_code="PREMIUM_CALCULATION_INPUT_INVALID",
            path=f"/existing_policies/{policy_id}/payment_frequency",
            message="有效且仍需缴费的保单缺少可识别缴费频率。",
        )
    installments_per_year = 12 // interval_months
    if installment is None:
        if annual is None:
            domain_failure(
                reason_code="PREMIUM_CALCULATION_INPUT_INVALID",
                path=f"/existing_policies/{policy_id}/premium",
                message="有效且仍需缴费的保单缺少期缴或年缴保费。",
            )
        installment = annual / Decimal(installments_per_year)

    due = next_due or as_of
    count = 0
    # 统计区间采用 [as_of, as_of + 12 个月)。如果把右端点也算进去，恰好在测算日
    # 到期的月缴保单会被数成 13 期，年缴保单也会被数成 2 期。
    while due < one_year_end and (payment_end_date is None or due <= payment_end_date):
        if due >= as_of:
            count += 1
        due = _add_months(due, interval_months)
    amount = (installment * Decimal(count)).quantize(_CENT, rounding=ROUND_HALF_UP)
    return ExistingPremiumLine(
        policy_id=policy_id,
        included=count > 0,
        annualized_amount=amount,
        calculation_basis=(
            f"按 {frequency.value} 缴费频率计算未来十二个月实际 {count} 期。"
        ),
    )


def existing_future_premium_lines(
    snapshot: ExistingPolicySnapshot,
) -> tuple[ExistingPremiumLine, ...]:
    return tuple(
        annualize_existing_policy(item, as_of=snapshot.as_of)
        for item in snapshot.policies
    )


def _coverage_dimension_for_policy(category: PolicyCategory) -> CoverageDimension:
    return {
        PolicyCategory.CRITICAL_ILLNESS: CoverageDimension.DISEASE,
        PolicyCategory.MEDICAL: CoverageDimension.MEDICAL,
        PolicyCategory.ACCIDENT: CoverageDimension.DISABILITY,
        PolicyCategory.LIFE_TERM: CoverageDimension.DEATH,
        PolicyCategory.LIFE_WHOLE: CoverageDimension.DEATH,
        PolicyCategory.ANNUITY: CoverageDimension.RETIREMENT_SAVINGS,
        PolicyCategory.INCREMENTAL_LIFE: CoverageDimension.LEGACY_RESERVE,
    }[category]


def existing_coverage_by_member_dimension(
    snapshot: ExistingPolicySnapshot,
) -> dict[tuple[str, CoverageDimension], Decimal]:
    result: dict[tuple[str, CoverageDimension], Decimal] = {}
    for policy in snapshot.policies:
        if not policy.is_effective or policy.sum_assured is None:
            continue
        key = (
            policy.insured_member_id,
            _coverage_dimension_for_policy(policy.policy_category),
        )
        result[key] = result.get(key, Decimal(0)) + policy.sum_assured
    return result


def build_existing_policy_position(
    *, snapshot: ExistingPolicySnapshot, draft: ExistingPolicyPositionDraft
) -> ExistingPolicyPosition:
    """把 O1 判断与确定性 KEEP 动作、保障和保费合计装配在一起。"""

    by_id = {item.policy_id: item for item in snapshot.policies}
    judgment_by_id = {item.policy_id: item for item in draft.policy_judgments}
    unknown = sorted(set(judgment_by_id) - set(by_id))
    if unknown:
        domain_failure(
            reason_code="UNKNOWN_EXISTING_POLICY_REFERENCE",
            path="/policy_judgments/policy_id",
            message="存量处置引用了当前快照中不存在的保单。",
            actual_values=tuple(unknown),
            allowed_values=tuple(sorted(by_id)),
        )
    premium_lines = existing_future_premium_lines(snapshot)
    dispositions = tuple(
        ExistingPolicyDisposition(
            policy_id=policy.policy_id,
            observations=(
                judgment_by_id[policy.policy_id].observations
                if policy.policy_id in judgment_by_id
                else ()
            ),
            unknown_items=(
                judgment_by_id[policy.policy_id].unknown_items
                if policy.policy_id in judgment_by_id
                else ()
            ),
        )
        for policy in snapshot.policies
    )
    return ExistingPolicyPosition(
        dispositions=dispositions,
        active_sum_assured=sum(
            (
                item.sum_assured or Decimal(0)
                for item in snapshot.policies
                if item.is_effective
            ),
            Decimal(0),
        ),
        future_annualized_premium=sum(
            (item.annualized_amount for item in premium_lines), Decimal(0)
        ),
        coverage_gap_observations=draft.coverage_gap_observations,
        overlap_or_excess_risks=draft.overlap_or_excess_risks,
        unknown_items=draft.unknown_items,
    )


def formalize_preliminary_insurability(
    *,
    draft: PreliminaryInsurabilityAssessmentDraft,
    profile: CustomerProfileFacts,
) -> PreliminaryInsurabilityAssessment:
    """核对 O2 成员引用，并固定“初步可投性判断”的边界。"""

    member_ids = {item.id for item in profile.members}
    findings: list[PreliminaryInsurabilityFinding] = []
    for item in draft.findings:
        if item.member_id not in member_ids:
            domain_failure(
                reason_code="UNKNOWN_INSURABILITY_MEMBER_REFERENCE",
                path="/findings/member_id",
                message="初步可投性判断引用了未知家庭成员。",
                actual_values=(item.member_id,),
                allowed_values=tuple(sorted(member_ids)),
            )
        findings.append(
            PreliminaryInsurabilityFinding(
                **item.model_dump(),
                finding_id=stable_id(
                    "insurability",
                    item.member_id,
                    item.coverage_dimension.value,
                    item.known_facts,
                    item.unknown_items,
                ),
            )
        )
    return PreliminaryInsurabilityAssessment(
        findings=tuple(findings),
        overall_summary=draft.overall_summary,
    )


def build_product_offer_snapshot(
    *,
    draft: ProductOfferSnapshotDraft,
    as_of: date,
    previous_snapshot: ProductOfferSnapshot | None,
) -> ProductOfferSnapshot:
    """首个 Run 生成一次产品快照；后续 Run 只能按 fingerprint 原样复用。"""

    if draft.action == "reuse":
        if previous_snapshot is None:
            domain_failure(
                reason_code="PRODUCT_SNAPSHOT_REUSE_SOURCE_MISSING",
                path="/source_snapshot_id",
                message="当前 Run 要求复用产品快照，但上一版 Candidate 不存在。",
            )
        if (
            draft.source_snapshot_id != previous_snapshot.snapshot_id
            or draft.source_fingerprint != previous_snapshot.fingerprint
        ):
            domain_failure(
                reason_code="PRODUCT_SNAPSHOT_REUSE_MISMATCH",
                path="/source_snapshot_id",
                message="复用请求与上一版冻结产品快照不一致。",
                actual_values=(
                    draft.source_snapshot_id,
                    draft.source_fingerprint,
                ),
                allowed_values=(
                    previous_snapshot.snapshot_id,
                    previous_snapshot.fingerprint,
                ),
            )
        return previous_snapshot
    if previous_snapshot is not None:
        domain_failure(
            reason_code="PRODUCT_SNAPSHOT_REGENERATION_FORBIDDEN",
            path="/action",
            message="同一根任务后续客观方案 Run 只能复用首次产品快照。",
            actual_values=(draft.action,),
            allowed_values=("reuse",),
        )
    offers = tuple(
        ProductOffer(
            **item.model_dump(),
            offer_id=stable_id(
                "offer",
                item.insurer,
                item.product_name,
                item.product_category.value,
                item.coverage_terms,
                item.payment_term_years,
            ),
        )
        for item in draft.offers
    )
    payload = [item.model_dump(mode="json") for item in offers]
    return ProductOfferSnapshot(
        snapshot_id=stable_id("product-snapshot", as_of, payload),
        as_of=as_of,
        offers=offers,
        generation_basis=draft.generation_basis,
        fingerprint=fingerprint(payload),
    )


def build_local_product_offer_snapshot(*, as_of: date) -> ProductOfferSnapshot:
    """从 V15 临时本地目录确定性生成中国平安产品快照。

    当前目录只用于跑通方案流程，不代表真实产品、正式报价、承保结论或续保承诺。O3
    不再让模型生成产品字段；首次 Run 和后续 Run 都由 Python 产生/复用同一份快照，
    这样 O4 只能从可信的 offer_id 白名单中选择产品。
    """

    temporary_note = "V15 临时本地目录，仅用于流程演示，不代表正式报价或承保结论。"
    offers = (
        ProductOfferDraft(
            product_name="平安重疾保障（临时目录）",
            product_category=PolicyCategory.CRITICAL_ILLNESS,
            coverage_dimensions=(CoverageDimension.DISEASE,),
            configurable_responsibilities=("重大疾病一次性给付", "轻症豁免"),
            minimum_insured_age=0,
            maximum_insured_age=65,
            accepted_occupation_risk_classes=(1, 2, 3, 4, 5, 6),
            minimum_sum_assured=Decimal("100000"),
            maximum_sum_assured=Decimal("5000000"),
            annual_premium_per_10000=Decimal("360"),
            coverage_terms=("终身",),
            payment_term_years=(10, 20, 30),
            payment_frequencies=(PaymentFrequency.ANNUAL,),
            available_riders=("轻症豁免",),
            preliminary_eligibility_notes=(temporary_note,),
        ),
        ProductOfferDraft(
            product_name="平安长期医疗（临时目录）",
            product_category=PolicyCategory.MEDICAL,
            coverage_dimensions=(CoverageDimension.MEDICAL,),
            configurable_responsibilities=("住院医疗", "一般医疗", "特定疾病医疗"),
            minimum_insured_age=0,
            maximum_insured_age=65,
            accepted_occupation_risk_classes=(1, 2, 3, 4, 5, 6),
            minimum_sum_assured=Decimal("100000"),
            maximum_sum_assured=Decimal("10000000"),
            annual_premium_per_10000=Decimal("8"),
            coverage_terms=("一年期",),
            payment_term_years=(1,),
            payment_frequencies=(PaymentFrequency.ANNUAL,),
            preliminary_eligibility_notes=(temporary_note,),
        ),
        ProductOfferDraft(
            product_name="少儿重疾保障（临时目录）",
            product_category=PolicyCategory.CRITICAL_ILLNESS,
            coverage_dimensions=(CoverageDimension.DISEASE,),
            configurable_responsibilities=("少儿重大疾病一次性给付", "轻症豁免"),
            minimum_insured_age=0,
            maximum_insured_age=25,
            accepted_occupation_risk_classes=(),
            minimum_sum_assured=Decimal("100000"),
            maximum_sum_assured=Decimal("3000000"),
            annual_premium_per_10000=Decimal("180"),
            coverage_terms=("终身",),
            payment_term_years=(10, 20, 30),
            payment_frequencies=(PaymentFrequency.ANNUAL,),
            available_riders=("轻症豁免",),
            preliminary_eligibility_notes=(temporary_note,),
        ),
        ProductOfferDraft(
            product_name="少儿医疗保障（临时目录）",
            product_category=PolicyCategory.MEDICAL,
            coverage_dimensions=(CoverageDimension.MEDICAL,),
            configurable_responsibilities=("住院医疗", "一般医疗"),
            minimum_insured_age=0,
            maximum_insured_age=17,
            accepted_occupation_risk_classes=(),
            minimum_sum_assured=Decimal("10000"),
            maximum_sum_assured=Decimal("2000000"),
            annual_premium_per_10000=Decimal("12"),
            coverage_terms=("一年期",),
            payment_term_years=(1,),
            payment_frequencies=(PaymentFrequency.ANNUAL,),
            preliminary_eligibility_notes=(temporary_note,),
        ),
        ProductOfferDraft(
            product_name="平安定期寿险（临时目录）",
            product_category=PolicyCategory.LIFE_TERM,
            coverage_dimensions=(CoverageDimension.DEATH,),
            configurable_responsibilities=("身故保险金",),
            minimum_insured_age=18,
            maximum_insured_age=60,
            accepted_occupation_risk_classes=(1, 2, 3, 4),
            minimum_sum_assured=Decimal("100000"),
            maximum_sum_assured=Decimal("10000000"),
            annual_premium_per_10000=Decimal("80"),
            coverage_terms=("10年", "20年", "30年"),
            payment_term_years=(10, 20, 30),
            payment_frequencies=(PaymentFrequency.ANNUAL,),
            preliminary_eligibility_notes=(temporary_note,),
        ),
        ProductOfferDraft(
            product_name="平安综合意外保障（临时目录）",
            product_category=PolicyCategory.ACCIDENT,
            coverage_dimensions=(CoverageDimension.DISABILITY, CoverageDimension.DEATH),
            configurable_responsibilities=("意外身故", "意外伤残"),
            minimum_insured_age=18,
            maximum_insured_age=65,
            accepted_occupation_risk_classes=(1, 2, 3, 4, 5),
            minimum_sum_assured=Decimal("100000"),
            maximum_sum_assured=Decimal("5000000"),
            annual_premium_per_10000=Decimal("30"),
            coverage_terms=("一年期",),
            payment_term_years=(1,),
            payment_frequencies=(PaymentFrequency.ANNUAL,),
            preliminary_eligibility_notes=(temporary_note,),
        ),
    )
    return build_product_offer_snapshot(
        draft=GenerateProductOffersDraft(
            action="generate",
            offers=offers,
            generation_basis=(
                "V15 本地临时产品目录；首次快照由 Python 确定性生成，"
                "不代表真实产品、报价、承保或续保承诺。"
            ),
        ),
        as_of=as_of,
        previous_snapshot=None,
    )


def _target_amount_for_allocation(
    *,
    profile: CustomerProfileFacts,
    dimension: CoverageDimension,
    draft_amount: Decimal,
) -> Decimal:
    if profile.coverage_needs is None:
        return draft_amount
    return max(
        draft_amount,
        profile.coverage_needs.by_dimension()[dimension].target_amount,
    )


def _plan_revision_from_feedback(previous_plan: InsurancePlanSnapshot | None) -> int:
    return 1 if previous_plan is None else previous_plan.revision + 1


def _resolve_objective_product_selections(
    *,
    selections: tuple[ObjectivePlanProductSelectionDraft, ...],
    product_snapshot: ProductOfferSnapshot,
    members: Mapping[str, FamilyMember],
    allocations_by_key: Mapping[str, CoverageAllocation],
) -> tuple[PlanProductSelectionDraft, ...]:
    """把 O4 选项 ID 确定性解析为内部产品和保额分配引用。

    这里按 `insured_member_id + coverage_dimension` 查找 allocation，而不是按产品拆分查找。
    因此多个 `product_selection` 共同承担同一保障维度时，可以得到同一个 allocation 引用。
    同一成员和维度如果出现多个候选，说明 Draft 已经违反唯一关系；本函数必须失败关闭，
    不能擅自挑选或合并，因为 Handler 无法可靠判断金额、责任和来源应当怎样处理。
    """

    options_by_id: dict[str, ProductAllocationOptionModelContext] = {
        item.option_id: item for item in build_product_allocation_options(product_snapshot)
    }
    resolved: list[PlanProductSelectionDraft] = []
    for index, selection in enumerate(selections):
        option = options_by_id.get(selection.product_option_id)
        if option is None:
            domain_failure(
                reason_code="UNKNOWN_PRODUCT_ALLOCATION_OPTION",
                path=f"/product_selections/{index}/product_option_id",
                message="方案选择了本次冻结产品快照没有生成的产品分配选项。",
                actual_values=(selection.product_option_id,),
                allowed_values=tuple(sorted(options_by_id)),
                suggestion="只能从 node_context.product_allocation_options 中选择 option_id。",
            )
        if selection.insured_member_id not in members:
            domain_failure(
                reason_code="UNKNOWN_PLAN_MEMBER_REFERENCE",
                path=f"/product_selections/{index}/insured_member_id",
                message="产品分配选项引用了未知被保险人。",
                actual_values=(selection.insured_member_id,),
                allowed_values=tuple(sorted(members)),
            )

        allocation_keys: list[str] = []
        for dimension in option.coverage_dimensions:
            matching_keys = tuple(
                item.allocation_key
                for item in allocations_by_key.values()
                if item.member_id == selection.insured_member_id
                and item.coverage_dimension is dimension
            )
            if not matching_keys:
                domain_failure(
                    reason_code="PRODUCT_ALLOCATION_OPTION_TARGET_MISSING",
                    path=f"/product_selections/{index}/product_option_id",
                    message="产品分配选项要求的保障维度没有对应的同一被保险人保额分配。",
                    actual_values=(dimension.value,),
                    allowed_values=tuple(
                        sorted(
                            item.coverage_dimension.value
                            for item in allocations_by_key.values()
                            if item.member_id == selection.insured_member_id
                        )
                    ),
                    suggestion="为该被保险人补充对应维度的 coverage_allocations，或选择其他 option_id。",
                )
            if len(matching_keys) > 1:
                domain_failure(
                    reason_code="AMBIGUOUS_PRODUCT_ALLOCATION_OPTION_TARGET",
                    path=f"/product_selections/{index}/product_option_id",
                    message="产品分配选项对应的被保险人保障维度不唯一。",
                    actual_values=(f"{dimension.value}:{','.join(matching_keys)}",),
                    suggestion="每个被保险人的每个保障维度只能保留一个 coverage_allocation。",
                )
            allocation_keys.append(matching_keys[0])

        resolved.append(
            PlanProductSelectionDraft(
                offer_id=option.offer_id,
                insured_member_id=selection.insured_member_id,
                policyholder_member_id=selection.policyholder_member_id,
                allocation_keys=tuple(allocation_keys),
                insured_amount=selection.insured_amount,
                coverage_term=selection.coverage_term,
                payment_term_years=selection.payment_term_years,
                payment_frequency=selection.payment_frequency,
                responsibilities=selection.responsibilities,
                beneficiary_arrangement=selection.beneficiary_arrangement,
                waiver_selected=selection.waiver_selected,
                selected_riders=selection.selected_riders,
                rationale=selection.rationale,
            )
        )
    return tuple(resolved)


def _validate_plan_product_allocation_links(
    *,
    plan_lines: tuple[PlanProductLine, ...],
    allocations_by_id: Mapping[str, CoverageAllocation],
) -> frozenset[str]:
    """校验正式产品行到保额分配的结构关系，并返回已关联的 allocation ID。

    `assemble_plan` 会同时装配 `coverage_allocations` 和 `PlanProductLine`。这里的
    `PlanProductLine.allocation_ids` 是正式方案中唯一的产品到 allocation 关系来源，
    因此必须在快照生成前确认每个 ID、被保险人和保障维度都能闭合。这个函数只负责
    “产品引用了什么”这一侧的安全校验；allocation 没有产品承接仍然是允许继续的业务
    告警，由调用方写入 `validation_warnings`。如果没有这个边界，错误的成员或维度会
    先进入 `InsurancePlanSnapshot`，随后可能在 S1 的模型上下文投影阶段才暴露，导致
    错误位置远离真正产生问题的 O4/S3 装配节点。
    """

    linked_allocation_ids: set[str] = set()
    for line_index, line in enumerate(plan_lines):
        if len(line.allocation_ids) != len(set(line.allocation_ids)):
            domain_failure(
                reason_code="DUPLICATE_PLAN_ALLOCATION_REFERENCE",
                path=f"/products/{line_index}/allocation_ids",
                message="同一产品行重复引用了同一条保额分配。",
                actual_values=line.allocation_ids,
                suggestion="每条产品行对同一 allocation 只能引用一次。",
            )
        if len(line.coverage_dimensions) != len(set(line.coverage_dimensions)):
            domain_failure(
                reason_code="DUPLICATE_PLAN_COVERAGE_DIMENSION",
                path=f"/products/{line_index}/coverage_dimensions",
                message="同一产品行重复声明了保障维度。",
                actual_values=tuple(item.value for item in line.coverage_dimensions),
                suggestion="每条产品行只保留一次实际承担的 coverage dimension。",
            )

        referenced_allocations: list[CoverageAllocation] = []
        for allocation_id in line.allocation_ids:
            allocation = allocations_by_id.get(allocation_id)
            if allocation is None:
                domain_failure(
                    reason_code="UNKNOWN_ALLOCATION_REFERENCE",
                    path=f"/products/{line_index}/allocation_ids",
                    message="正式产品行引用了不存在的保额分配。",
                    actual_values=(allocation_id,),
                    allowed_values=tuple(sorted(allocations_by_id)),
                    suggestion="只能引用当前方案 coverage_allocations 已生成的 allocation ID。",
                )
            if allocation.member_id != line.insured_member_id:
                domain_failure(
                    reason_code="PLAN_PRODUCT_ALLOCATION_MEMBER_MISMATCH",
                    path=f"/products/{line_index}/allocation_ids",
                    message="产品行和保额分配属于不同的被保险人，不能建立关联。",
                    actual_values=(line.insured_member_id, allocation.member_id),
                    suggestion="产品行只能关联同一 insured_member_id 的 coverage allocation。",
                )
            referenced_allocations.append(allocation)

        referenced_dimensions = tuple(
            dict.fromkeys(
                item.coverage_dimension for item in referenced_allocations
            )
        )
        if set(referenced_dimensions) != set(line.coverage_dimensions):
            domain_failure(
                reason_code="PLAN_PRODUCT_ALLOCATION_DIMENSION_MISMATCH",
                path=f"/products/{line_index}/coverage_dimensions",
                message="产品行声明的保障维度与其引用的保额分配不一致。",
                actual_values=tuple(item.value for item in line.coverage_dimensions),
                allowed_values=tuple(item.value for item in referenced_dimensions),
                suggestion="产品行的 coverage_dimensions 必须与 allocation_ids 对应的维度集合完全一致。",
            )
        linked_allocation_ids.update(line.allocation_ids)

    return frozenset(linked_allocation_ids)


def assemble_plan(
    *,
    draft: object,
    source: str,
    context: ConfirmedCustomerContextSnapshot,
    policies: ExistingPolicySnapshot,
    product_snapshot: ProductOfferSnapshot,
    existing_position: ExistingPolicyPosition,
    previous_plan: InsurancePlanSnapshot | None,
    source_step_id: str,
) -> InsurancePlanSnapshot:
    """把 objective/subjective Draft 装配成包含产品、成员、金额和引用的完整方案。

    `assemble_plan` 是模型 Draft 进入正式 `InsurancePlanSnapshot` 前的确定性装配边界：
    它负责把 allocation、产品、成员和金额重新绑定，并在任何后续保费计算或保存前拒绝
    重复 `allocation_key`。这里不能自动丢弃重复项，因为重复项可能携带不同的金额、责任
    或 `rationale`；如果静默选择其中一条，后续模块就无法知道采用了哪一条业务事实。
    """

    if not isinstance(draft, (ObjectivePlanDraft, AdjustedPlanDraft)):
        raise TypeError("assemble_plan requires an objective or adjusted plan draft")
    profile = context.working_customer_context.profile
    members = {item.id: item for item in profile.members}
    offers = {item.offer_id: item for item in product_snapshot.offers}
    allocations_by_key: dict[str, CoverageAllocation] = {}
    existing = existing_coverage_by_member_dimension(policies)
    warnings: list[str] = []
    for allocation_index, item in enumerate(draft.coverage_allocations):
        if item.allocation_key in allocations_by_key:
            domain_failure(
                reason_code="DUPLICATE_COVERAGE_ALLOCATION_KEY",
                path=f"/coverage_allocations/{allocation_index}/allocation_key",
                message="方案包含重复的保额分配键。",
                actual_values=(item.allocation_key,),
                suggestion=(
                    "同一份 Draft 中 allocation_key 只能出现一次。请删除当前重复的"
                    " coverage_allocations 项；如果要修正已有记录，请替换原记录，不要"
                    "追加第二条。"
                ),
            )
        member = members.get(item.member_id)
        if member is None:
            domain_failure(
                reason_code="UNKNOWN_PLAN_MEMBER_REFERENCE",
                path="/coverage_allocations/member_id",
                message="保额分配引用了未知家庭成员。",
                actual_values=(item.member_id,),
                allowed_values=tuple(sorted(members)),
            )
        target_amount = _target_amount_for_allocation(
            profile=profile,
            dimension=item.coverage_dimension,
            draft_amount=item.target_amount,
        )
        existing_amount = existing.get(
            (item.member_id, item.coverage_dimension), Decimal(0)
        )
        gap = max(target_amount - existing_amount, Decimal(0))
        if item.planned_new_amount > gap:
            warnings.append(
                f"{member.name} 的 {item.coverage_dimension.value} 计划新增金额超过当前缺口。"
            )
        allocation_id = stable_id(
            "allocation",
            source,
            item.allocation_key,
            item.member_id,
            item.coverage_dimension.value,
        )
        allocations_by_key[item.allocation_key] = CoverageAllocation(
            allocation_id=allocation_id,
            allocation_key=item.allocation_key,
            member_id=item.member_id,
            member_name=member.name,
            coverage_dimension=item.coverage_dimension,
            target_amount=target_amount,
            existing_amount=existing_amount,
            gap_amount=gap,
            planned_new_amount=item.planned_new_amount,
            responsibility=item.responsibility,
            rationale=item.rationale,
        )

    plan_lines: list[PlanProductLine] = []
    plan_line_ids: set[str] = set()
    product_selections = (
        _resolve_objective_product_selections(
            selections=draft.product_selections,
            product_snapshot=product_snapshot,
            members=members,
            allocations_by_key=allocations_by_key,
        )
        if isinstance(draft, ObjectivePlanDraft)
        else draft.product_selections
    )
    for selection in product_selections:
        offer = offers.get(selection.offer_id)
        if offer is None:
            domain_failure(
                reason_code="UNKNOWN_PRODUCT_OFFER_REFERENCE",
                path="/product_selections/offer_id",
                message="方案引用了冻结产品快照之外的产品。",
                actual_values=(selection.offer_id,),
                allowed_values=tuple(sorted(offers)),
            )
        insured = members.get(selection.insured_member_id)
        policyholder = members.get(selection.policyholder_member_id)
        if insured is None or policyholder is None:
            domain_failure(
                reason_code="UNKNOWN_PLAN_MEMBER_REFERENCE",
                path="/product_selections",
                message="产品选择引用了未知投保人或被保险人。",
                actual_values=(
                    selection.policyholder_member_id,
                    selection.insured_member_id,
                ),
                allowed_values=tuple(sorted(members)),
            )
        missing_allocations = tuple(
            key for key in selection.allocation_keys if key not in allocations_by_key
        )
        if missing_allocations:
            domain_failure(
                reason_code="UNKNOWN_ALLOCATION_REFERENCE",
                path="/product_selections/allocation_keys",
                message="产品选择引用了不存在的保额分配。",
                actual_values=missing_allocations,
                allowed_values=tuple(sorted(allocations_by_key)),
            )
        if selection.coverage_term not in offer.coverage_terms:
            domain_failure(
                reason_code="PRODUCT_OPTION_NOT_AVAILABLE",
                path="/product_selections/coverage_term",
                message="所选保障期不在该产品快照的可选范围内。",
                actual_values=(selection.coverage_term,),
                allowed_values=offer.coverage_terms,
            )
        if selection.payment_term_years not in offer.payment_term_years:
            domain_failure(
                reason_code="PRODUCT_OPTION_NOT_AVAILABLE",
                path="/product_selections/payment_term_years",
                message="所选缴费期不在该产品快照的可选范围内。",
                actual_values=(str(selection.payment_term_years),),
                allowed_values=tuple(str(item) for item in offer.payment_term_years),
            )
        if selection.payment_frequency not in offer.payment_frequencies:
            domain_failure(
                reason_code="PRODUCT_OPTION_NOT_AVAILABLE",
                path="/product_selections/payment_frequency",
                message="所选缴费频率不在该产品快照的可选范围内。",
                actual_values=(selection.payment_frequency.value,),
                allowed_values=tuple(item.value for item in offer.payment_frequencies),
            )
        unsupported_dimensions = tuple(
            sorted(
                {
                    allocations_by_key[key].coverage_dimension.value
                    for key in selection.allocation_keys
                    if allocations_by_key[key].coverage_dimension
                    not in offer.coverage_dimensions
                }
            )
        )
        if unsupported_dimensions:
            domain_failure(
                reason_code="PRODUCT_COVERAGE_DIMENSION_NOT_AVAILABLE",
                path="/product_selections/allocation_keys",
                message="产品承担了其冻结快照没有列明的保障维度。",
                actual_values=unsupported_dimensions,
                allowed_values=tuple(item.value for item in offer.coverage_dimensions),
            )
        unknown_responsibilities = tuple(
            item
            for item in selection.responsibilities
            if item not in offer.configurable_responsibilities
        )
        if unknown_responsibilities:
            domain_failure(
                reason_code="PRODUCT_RESPONSIBILITY_NOT_AVAILABLE",
                path="/product_selections/responsibilities",
                message="方案选择了冻结产品快照中没有列明的责任。",
                actual_values=unknown_responsibilities,
                allowed_values=offer.configurable_responsibilities,
            )
        unknown_riders = tuple(
            item
            for item in selection.selected_riders
            if item not in offer.available_riders
        )
        if unknown_riders:
            domain_failure(
                reason_code="PRODUCT_RIDER_NOT_AVAILABLE",
                path="/product_selections/selected_riders",
                message="方案选择了冻结产品快照中没有列明的附加险。",
                actual_values=unknown_riders,
                allowed_values=offer.available_riders,
            )
        if not (
            offer.minimum_sum_assured
            <= selection.insured_amount
            <= offer.maximum_sum_assured
        ):
            domain_failure(
                reason_code="PRODUCT_INSURED_AMOUNT_OUT_OF_RANGE",
                path="/product_selections/insured_amount",
                message="所选保额超出产品快照允许范围。",
                actual_values=(str(selection.insured_amount),),
                allowed_values=(
                    str(offer.minimum_sum_assured),
                    str(offer.maximum_sum_assured),
                ),
            )
        if insured.age is None:
            domain_failure(
                reason_code="CRITICAL_CUSTOMER_CONTEXT_INCOMPLETE",
                path=f"/profile/members/{insured.id}/age",
                message="被保险人年龄缺失，无法使用产品价格基础。",
            )
        if not (offer.minimum_insured_age <= insured.age <= offer.maximum_insured_age):
            warnings.append(
                f"{insured.name} 的年龄不在 {offer.product_name} 当前快照的初步年龄范围内。"
            )
        if (
            insured.occupation_risk_class is not None
            and offer.accepted_occupation_risk_classes
            and insured.occupation_risk_class
            not in offer.accepted_occupation_risk_classes
        ):
            warnings.append(
                f"{insured.name} 的职业风险等级可能不符合 {offer.product_name} 的初步范围。"
            )
        premium = (
            selection.insured_amount / _TEN_THOUSAND * offer.annual_premium_per_10000
        ).quantize(_CENT, rounding=ROUND_HALF_UP)
        allocation_ids = tuple(
            allocations_by_key[key].allocation_id for key in selection.allocation_keys
        )
        dimensions = tuple(
            dict.fromkeys(
                allocations_by_key[key].coverage_dimension
                for key in selection.allocation_keys
            )
        )
        line_id = stable_id(
            "plan-line",
            source,
            offer.offer_id,
            insured.id,
            selection.allocation_keys,
            selection.insured_amount,
            selection.coverage_term,
            selection.payment_term_years,
        )
        if line_id in plan_line_ids:
            domain_failure(
                reason_code="DUPLICATE_PLAN_PRODUCT_SELECTION",
                path="/product_selections",
                message="方案重复选择了完全相同的产品、成员、保额和期限组合。",
                actual_values=(line_id,),
            )
        plan_line_ids.add(line_id)
        plan_lines.append(
            PlanProductLine(
                plan_line_id=line_id,
                offer_id=offer.offer_id,
                insurer=offer.insurer,
                product_name=offer.product_name,
                product_category=offer.product_category,
                insured_member_id=insured.id,
                insured_member_name=insured.name,
                policyholder_member_id=policyholder.id,
                policyholder_member_name=policyholder.name,
                allocation_ids=allocation_ids,
                coverage_dimensions=dimensions,
                insured_amount=selection.insured_amount,
                annualized_premium=premium,
                coverage_term=selection.coverage_term,
                payment_term_years=selection.payment_term_years,
                payment_frequency=selection.payment_frequency,
                responsibilities=selection.responsibilities,
                beneficiary_arrangement=selection.beneficiary_arrangement,
                waiver_selected=selection.waiver_selected,
                selected_riders=selection.selected_riders,
                rationale=selection.rationale,
            )
        )
    allocations_by_id = {
        item.allocation_id: item for item in allocations_by_key.values()
    }
    # 先确认产品到 allocation 的引用安全，再检查反方向的覆盖情况。反方向没有产品
    # 不代表数据不能继续：它可能是当前没有产品承接的需求，必须保留并展示 warning，
    # 不能为了让两个数组长度相等而自动删除 coverage allocation。
    linked_allocation_ids = _validate_plan_product_allocation_links(
        plan_lines=tuple(plan_lines),
        allocations_by_id=allocations_by_id,
    )
    for allocation in allocations_by_key.values():
        if allocation.allocation_id not in linked_allocation_ids:
            warnings.append(
                f"{allocation.member_name} 的 {allocation.coverage_dimension.value} "
                "保额分配没有关联任何产品。"
            )
    assumptions = formalize_assumptions(
        drafts=draft.assumptions, source_step_id=source_step_id
    )
    plan_payload = {
        "source": source,
        "context": context.confirmed_context_id,
        "products": [item.model_dump(mode="json") for item in plan_lines],
        "allocations": [
            item.model_dump(mode="json") for item in allocations_by_key.values()
        ],
    }
    revision = _plan_revision_from_feedback(previous_plan)
    plan_id = stable_id(
        "insurance-plan", source, context.confirmed_context_id, plan_payload
    )
    plan_fingerprint = fingerprint({**plan_payload, "revision": revision})
    return InsurancePlanSnapshot(
        plan_id=plan_id,
        revision=revision,
        source=source,
        as_of=product_snapshot.as_of,
        customer_context_id=context.confirmed_context_id,
        product_snapshot_id=product_snapshot.snapshot_id,
        product_snapshot_revision=product_snapshot.revision,
        coverage_allocations=tuple(allocations_by_key.values()),
        products=tuple(plan_lines),
        existing_policy_actions=existing_position.dispositions,
        total_planned_new_coverage=sum(
            (item.planned_new_amount for item in allocations_by_key.values()),
            Decimal(0),
        ),
        total_new_annualized_premium=sum(
            (item.annualized_premium for item in plan_lines), Decimal(0)
        ),
        design_summary=(
            draft.adjustment_summary
            if isinstance(draft, AdjustedPlanDraft)
            else draft.design_summary
        ),
        assumptions=assumptions,
        validation_warnings=tuple(dict.fromkeys(warnings)),
        fingerprint=plan_fingerprint,
    )


def calculate_premium(
    *,
    policies: ExistingPolicySnapshot,
    plan: InsurancePlanSnapshot,
    budget: AnnualPremiumBudget,
) -> PremiumCalculationResult:
    """按“已有未来年度保费＋新增年度保费”计算 G06 结果。"""

    existing_lines = existing_future_premium_lines(policies)
    new_lines = tuple(
        NewPremiumLine(
            plan_line_id=item.plan_line_id,
            offer_id=item.offer_id,
            insured_member_id=item.insured_member_id,
            annualized_amount=item.annualized_premium,
            calculation_basis="按冻结产品快照的每万元年保费和本方案保额计算。",
        )
        for item in plan.products
    )
    existing_total = sum(
        (item.annualized_amount for item in existing_lines), Decimal(0)
    ).quantize(_CENT, rounding=ROUND_HALF_UP)
    new_total = sum(
        (item.annualized_amount for item in new_lines), Decimal(0)
    ).quantize(_CENT, rounding=ROUND_HALF_UP)
    total = existing_total + new_total
    tolerated = (budget.maximum_amount * BUDGET_TOLERANCE_FACTOR).quantize(
        _CENT, rounding=ROUND_HALF_UP
    )
    over = max(total - budget.maximum_amount, Decimal(0))
    ratio = (
        (over / budget.maximum_amount).quantize(
            Decimal("0.0001"), rounding=ROUND_HALF_UP
        )
        if budget.maximum_amount > 0
        else Decimal(0)
    )
    warnings: list[str] = []
    if total > budget.maximum_amount and total <= tolerated:
        warnings.append(
            f"方案年度总保费超过原预算 {over} 元，但仍在 "
            f"{BUDGET_TOLERANCE_FACTOR} 容忍上限内。"
        )
    return PremiumCalculationResult(
        existing_future_annualized_premium=existing_total,
        candidate_new_annualized_premium=new_total,
        total_annual_premium=total,
        budget_maximum_amount=budget.maximum_amount,
        tolerated_maximum_amount=tolerated,
        over_budget_amount=over,
        over_budget_ratio=ratio,
        existing_lines=existing_lines,
        new_lines=new_lines,
        validation_warnings=tuple(warnings),
    )


def _claim_plan_reference_catalog(plan: InsurancePlanSnapshot) -> set[str]:
    """返回 S4 可以确认仍存在于当前方案中的 ``plan_line_id``。

    V15 的模型不再直接生成 ``offer_id``、责任名或拼接字符串。S1 Handler 已把短
    ``plan_evidence_id`` 解析成唯一 ``plan_line_id``，所以 S4 只需判断该产品行是否仍在
    调整后方案中。责任细节仍保留在证据视图和产品行里，但不会作为脆弱字符串引用参与
    阻断判断。
    """

    return {item.plan_line_id for item in plan.products}


def formalize_claim_scenarios(
    *,
    draft: ClaimScenarioAnalysisDraft,
    evidence_bundle: ClaimScenarioEvidenceBundle,
) -> ClaimScenarioAnalysis:
    """核对固定两情景和短证据 ID，再生成可审计的正式引用。

    模型看到的 ID 与这里的 Mapping 来自同一个 ``ClaimScenarioEvidenceBundle``。明确正面
    或负面结论必须引用当前方案产品；`death` 还必须引用已确认客户事实。这样正式档案
    独有责任只能支持建议或资料不足，无法单独把某项保障说成确定有效或无效。

    这个 Handler 是模型输出进入正式 `ClaimScenarioAnalysis` 前的最后确定性边界。Prompt
    会引导模型保守输出，但不能把 Prompt 当成安全校验；如果没有这里的检查，模型可能在
    健康资料缺失时直接提交 `death` 的强结论，随后被 S4 当成可用于调整方案的正式判断。
    本次只保留 `death` 和 `renewal_failure`，因此这里的遍历集合必须与
    `ClaimScenarioAnalysisDraft`、`ClaimScenarioAnalysis` 和 `ClaimScenarioModelContext`
    同步。
    """

    expected_members = evidence_bundle.subject_member_ids
    checks: dict[ClaimScenarioType, ClaimScenarioCheck] = {}
    draft_checks = (
        (ClaimScenarioType.DEATH, draft.death),
        (ClaimScenarioType.RENEWAL_FAILURE, draft.renewal_failure),
    )
    for scenario_type, item in draft_checks:
        path_prefix = f"/{scenario_type.value}"
        _validate_claim_evidence_ids(
            evidence_ids=item.fact_evidence_ids,
            allowed=evidence_bundle.fact_references,
            path=f"{path_prefix}/fact_evidence_ids",
            reason_code="UNKNOWN_CLAIM_FACT_EVIDENCE_ID",
            label="客户事实",
        )
        _validate_claim_evidence_ids(
            evidence_ids=item.policy_evidence_ids,
            allowed=evidence_bundle.policy_references,
            path=f"{path_prefix}/policy_evidence_ids",
            reason_code="UNKNOWN_CLAIM_POLICY_EVIDENCE_ID",
            label="存量保单",
        )
        _validate_claim_evidence_ids(
            evidence_ids=item.plan_evidence_ids,
            allowed=evidence_bundle.plan_references,
            path=f"{path_prefix}/plan_evidence_ids",
            reason_code="UNKNOWN_CLAIM_PLAN_EVIDENCE_ID",
            label="当前方案",
        )
        _validate_claim_evidence_ids(
            evidence_ids=item.gap_evidence_ids,
            allowed=evidence_bundle.gap_references,
            path=f"{path_prefix}/gap_evidence_ids",
            reason_code="UNKNOWN_CLAIM_GAP_EVIDENCE_ID",
            label="资料缺口",
        )
        is_strong_conclusion = item.evidence_conclusion in {
            ClaimEvidenceConclusion.SUPPORTED_BY_CURRENT_EVIDENCE,
            ClaimEvidenceConclusion.NOT_SUPPORTED_BY_CURRENT_EVIDENCE,
        }
        if is_strong_conclusion and not item.plan_evidence_ids:
            domain_failure(
                reason_code="CLAIM_STRONG_CONCLUSION_REQUIRES_PLAN_EVIDENCE",
                path=f"{path_prefix}/evidence_conclusion",
                message="明确正面或负面结论必须引用当前方案证据。",
                suggestion=(
                    "正式档案独有责任或存量保单资料不足时，改为 partially_supported "
                    "或 evidence_insufficient。"
                ),
            )
        if (
            scenario_type is ClaimScenarioType.RENEWAL_FAILURE
            and item.evidence_conclusion
            is ClaimEvidenceConclusion.SUPPORTED_BY_CURRENT_EVIDENCE
            and not evidence_bundle.model_context.renewal_terms_known
        ):
            # 当前证据明确缺少保证续保、停售后安排和续保审核条款。即使模型引用了某条
            # 方案产品，也不能把产品名称、保障期限或“尚未发生续保失败”推断成续保有
            # 保证。该边界必须由 Handler 拦截，不能只依赖 Prompt 提醒模型自觉遵守。
            domain_failure(
                reason_code="CLAIM_RENEWAL_SUPPORT_REQUIRES_RENEWAL_TERMS",
                path=f"{path_prefix}/evidence_conclusion",
                message="当前证据没有续保条款，不能得出续保失败情景已有明确支持的结论。",
                suggestion=(
                    "改为 partially_supported 或 evidence_insufficient，并引用续保资料"
                    "缺口。"
                ),
            )
        if (
            is_strong_conclusion
            and scenario_type is ClaimScenarioType.DEATH
            and not any(
                evidence_id in evidence_bundle.strong_fact_evidence_ids
                for evidence_id in item.fact_evidence_ids
            )
        ):
            # `strong_fact_evidence_ids` 只收录已确认、非空的 `health_summary`。年龄、性别、
            # 关系、保单金额和产品责任可以帮助模型理解对象，但不能证明客户的健康状况。
            # 这里不把强结论静默改成 `partially_supported`：如果模型同时写了与强结论相
            # 矛盾的 `explanation`，静默降级会留下无法审计的正式结果，所以应直接拒绝本轮
            # 输出，让上层按既有错误边界处理。
            domain_failure(
                reason_code="CLAIM_STRONG_CONCLUSION_REQUIRES_FACT_EVIDENCE",
                path=f"{path_prefix}/evidence_conclusion",
                message="death 的明确结论必须引用已确认且有值的健康事实。",
                suggestion=(
                    "健康资料不足时使用 partially_supported 或 evidence_insufficient；"
                    "如果使用 evidence_insufficient，还必须说明资料缺口。"
                ),
            )
        if item.affects_core_plan and not item.plan_evidence_ids:
            domain_failure(
                reason_code="CLAIM_CORE_PLAN_IMPACT_REQUIRES_PLAN_EVIDENCE",
                path=f"{path_prefix}/affects_core_plan",
                message="标记影响核心方案时必须指出受影响的当前方案产品行。",
            )
        if (
            item.evidence_conclusion
            is ClaimEvidenceConclusion.EVIDENCE_INSUFFICIENT
            and not item.gap_evidence_ids
            and not item.gaps
        ):
            domain_failure(
                reason_code="CLAIM_EVIDENCE_INSUFFICIENT_REQUIRES_GAP",
                path=f"{path_prefix}/gaps",
                message="资料不足结论必须说明缺少什么资料。",
            )
        checks[scenario_type] = ClaimScenarioCheck(
            check_id=stable_id(
                "claim-scenario-check",
                scenario_type.value,
                *expected_members,
                item.evidence_conclusion.value,
                *item.fact_evidence_ids,
                *item.policy_evidence_ids,
                *item.plan_evidence_ids,
                *item.gap_evidence_ids,
            ),
            scenario_type=scenario_type,
            affected_member_ids=expected_members,
            evidence_conclusion=item.evidence_conclusion,
            fact_references=tuple(
                evidence_bundle.fact_references[evidence_id]
                for evidence_id in item.fact_evidence_ids
            ),
            policy_references=tuple(
                evidence_bundle.policy_references[evidence_id]
                for evidence_id in item.policy_evidence_ids
            ),
            plan_references=tuple(
                evidence_bundle.plan_references[evidence_id]
                for evidence_id in item.plan_evidence_ids
            ),
            evidence_gap_references=item.gap_evidence_ids,
            explanation=item.explanation,
            gaps=item.gaps,
            next_actions=item.next_actions,
            affects_core_plan=item.affects_core_plan,
        )
    return ClaimScenarioAnalysis(
        death=checks[ClaimScenarioType.DEATH],
        renewal_failure=checks[ClaimScenarioType.RENEWAL_FAILURE],
        summary=draft.summary,
    )


def _validate_claim_evidence_ids(
    *,
    evidence_ids: tuple[str, ...],
    allowed: Mapping[str, str],
    path: str,
    reason_code: str,
    label: str,
) -> None:
    """拒绝不在本轮证据目录中的模型短 ID。"""

    unknown = tuple(
        evidence_id for evidence_id in evidence_ids if evidence_id not in allowed
    )
    if unknown:
        domain_failure(
            reason_code=reason_code,
            path=path,
            message=f"理赔情景核验引用了不存在的{label}短 ID。",
            actual_values=unknown,
            allowed_values=tuple(sorted(allowed)),
            suggestion="只选择当前 node_context 证据目录中实际展示的 ID。",
        )


def formalize_structure_options(
    draft: StructureAdjustmentOptionsDraft,
) -> StructureAdjustmentOptions:
    """给 G07 建议生成稳定 ID；不强迫每次输出所有结构维度。"""

    return StructureAdjustmentOptions(
        options=tuple(
            StructureAdjustmentOption(
                **item.model_dump(),
                option_id=stable_id(
                    "structure-option",
                    item.dimension,
                    item.current_setting,
                    item.proposed_setting,
                ),
            )
            for item in draft.options
        ),
        summary=draft.summary,
    )


def plan_changes(
    *, before: InsurancePlanSnapshot, after: InsurancePlanSnapshot
) -> tuple[PlanFieldChange, ...]:
    """生成客观方案与调整方案之间可审核的字段级摘要。"""

    changes: list[PlanFieldChange] = []
    fields = (
        (
            "/coverage_allocations",
            before.coverage_allocations,
            after.coverage_allocations,
        ),
        ("/products", before.products, after.products),
        ("/design_summary", before.design_summary, after.design_summary),
    )
    for path, old, new in fields:
        if old == new:
            continue
        changes.append(
            PlanFieldChange(
                field_path=path,
                before=canonical_json(old),
                after=canonical_json(new),
                reason="根据 G07/G10 建议及销售人员的明确修改意见调整。",
            )
        )
    return tuple(changes)


def build_adjusted_candidate(
    *,
    plan: InsurancePlanSnapshot,
    objective_plan: InsurancePlanSnapshot,
    draft: AdjustedPlanDraft,
    structure_options: StructureAdjustmentOptions,
) -> AdjustedPlanCandidate:
    valid_option_ids = {item.option_id for item in structure_options.options}
    unknown = tuple(
        item
        for item in draft.adopted_structure_option_ids
        if item not in valid_option_ids
    )
    if unknown:
        domain_failure(
            reason_code="UNKNOWN_STRUCTURE_OPTION_REFERENCE",
            path="/adopted_structure_option_ids",
            message="调整方案引用了不存在的 G07 建议。",
            actual_values=unknown,
            allowed_values=tuple(sorted(valid_option_ids)),
        )
    return AdjustedPlanCandidate(
        plan=plan,
        changes=plan_changes(before=objective_plan, after=plan),
        adopted_structure_option_ids=draft.adopted_structure_option_ids,
        unadopted_option_reasons=draft.unadopted_option_reasons,
    )


def build_adjusted_validation(
    *,
    context: ConfirmedCustomerContextSnapshot,
    policies: ExistingPolicySnapshot,
    product_snapshot: ProductOfferSnapshot,
    candidate: AdjustedPlanCandidate,
    preliminary_insurability: PreliminaryInsurabilityAssessment,
    claim_analysis: ClaimScenarioAnalysis,
) -> AdjustedPlanValidationResult:
    """S4 重新计算保费，并集中给 Workflow Evaluator 提供硬边界事实。"""

    plan = candidate.plan
    offer_ids = {item.offer_id for item in product_snapshot.offers}
    product_refs_valid = all(item.offer_id in offer_ids for item in plan.products)
    actions_valid = all(
        item.action is ExistingPolicyAction.KEEP
        for item in plan.existing_policy_actions
    )
    premium = calculate_premium(
        policies=policies,
        plan=plan,
        budget=context.annual_budget,
    )
    blocking: list[str] = []
    warnings: list[str] = list(plan.validation_warnings) + list(
        premium.validation_warnings
    )
    if not product_refs_valid:
        blocking.append("PRODUCT_REFERENCE_INVALID")
    if not actions_valid:
        blocking.append("ADD_ONLY_RULE_VIOLATED")
    current_plan_references = _claim_plan_reference_catalog(plan)
    scenario_checks = claim_analysis.ordered_checks()
    # 只有“当前证据明确不支持 + 确实影响核心方案 + 所指产品行仍在当前方案中”才阻断。
    # 存量保单独有问题、责任资料未知或产品行已经被 S3 替换，都不能靠无限重跑当前方案
    # 解决，应降为 Review 警告并交给销售人员核实。
    deterministic_conflicts = [
        item
        for item in scenario_checks
        if item.evidence_conclusion
        is ClaimEvidenceConclusion.NOT_SUPPORTED_BY_CURRENT_EVIDENCE
        and item.affects_core_plan
        and bool(item.plan_references)
        and all(
            reference in current_plan_references
            for reference in item.plan_references
        )
    ]
    if deterministic_conflicts:
        blocking.extend(
            f"CLAIM_SCENARIO_CONFLICT:{item.check_id}"
            for item in deterministic_conflicts
        )
    warnings.extend(
        item.explanation
        for item in scenario_checks
        if item.evidence_conclusion
        in {
            ClaimEvidenceConclusion.PARTIALLY_SUPPORTED,
            ClaimEvidenceConclusion.EVIDENCE_INSUFFICIENT,
        }
        or (
            item.evidence_conclusion
            is ClaimEvidenceConclusion.NOT_SUPPORTED_BY_CURRENT_EVIDENCE
            and not item.affects_core_plan
        )
    )
    warnings.extend(
        f"G10 核验 {item.check_id} 引用的产品行已在调整方案中改变，"
        "当前降为待销售人员复核事项。"
        for item in scenario_checks
        if item.evidence_conclusion
        is ClaimEvidenceConclusion.NOT_SUPPORTED_BY_CURRENT_EVIDENCE
        and item.affects_core_plan
        and not all(
            reference in current_plan_references
            for reference in item.plan_references
        )
    )
    if premium.total_annual_premium > premium.tolerated_maximum_amount:
        blocking.append("BUDGET_TOLERANCE_EXCEEDED")
    adjusted_lines = tuple(
        AdjustedPremiumLine(
            plan_line_id=item.plan_line_id,
            offer_id=item.offer_id,
            insured_member_id=item.insured_member_id,
            annualized_amount=item.annualized_premium,
            calculation_basis="按冻结产品快照重新计算。",
            product_name=item.product_name,
            insured_member_name=item.insured_member_name,
            responsibilities=item.responsibilities,
            insured_amount=item.insured_amount,
            coverage_term=item.coverage_term,
            payment_term_years=item.payment_term_years,
        )
        for item in plan.products
    )
    return AdjustedPlanValidationResult(
        protected_context_fingerprint_matches=(
            context.protected_context_fingerprint
            == protected_context_fingerprint(context)
        ),
        product_references_valid=product_refs_valid,
        existing_policy_actions_valid=actions_valid,
        preliminary_insurability_recheck=preliminary_insurability,
        claim_scenario_recheck=claim_analysis,
        premium_lines=adjusted_lines,
        existing_future_annualized_premium=(premium.existing_future_annualized_premium),
        adjusted_new_annualized_premium=(premium.candidate_new_annualized_premium),
        total_annual_premium=premium.total_annual_premium,
        budget_maximum_amount=premium.budget_maximum_amount,
        tolerated_maximum_amount=premium.tolerated_maximum_amount,
        over_budget_amount=premium.over_budget_amount,
        over_budget_ratio=premium.over_budget_ratio,
        blocking_issues=tuple(dict.fromkeys(blocking)),
        validation_warnings=tuple(dict.fromkeys(warnings)),
        snapshot_references=(
            snapshot_reference(
                kind="confirmed_customer_context",
                snapshot_id=context.confirmed_context_id,
                revision=context.confirmed_revision,
                value=context,
            ),
            snapshot_reference(
                kind="existing_policy_snapshot",
                snapshot_id=policies.snapshot_id,
                revision=policies.revision,
                value=policies,
            ),
            snapshot_reference(
                kind="product_offer_snapshot",
                snapshot_id=product_snapshot.snapshot_id,
                revision=product_snapshot.revision,
                value=product_snapshot,
            ),
        ),
    )


__all__ = [
    "annualize_existing_policy",
    "apply_customer_context_answer",
    "assemble_plan",
    "assess_critical_fields",
    "build_adjusted_candidate",
    "build_adjusted_validation",
    "build_existing_policy_position",
    "build_field_states",
    "build_local_product_offer_snapshot",
    "build_product_offer_snapshot",
    "build_stored_profile_snapshot",
    "build_working_customer_snapshot",
    "calculate_premium",
    "canonical_json",
    "critical_field_rules",
    "domain_failure",
    "existing_future_premium_lines",
    "fingerprint",
    "formalize_assumptions",
    "formalize_claim_scenarios",
    "formalize_customer_context_assumptions",
    "formalize_preliminary_insurability",
    "formalize_structure_options",
    "initial_customer_context_state",
    "normalize_existing_policy_snapshot",
    "plan_changes",
    "protected_context_fingerprint",
    "reconcile_profile_and_policies",
    "snapshot_reference",
    "stable_id",
    "utc_now",
]
