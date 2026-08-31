"""把外部存量保单 HTTP 响应转换为 Workflow 可以使用的来源快照。

本模块位于公共 HTTP 通信层和保险方案 Workflow 之间。``AsyncJsonHttpClient`` 只知道怎样
发送 JSON、控制超时和解析响应；本模块才知道 ``customer_id``、``as_of``、成员 ID 和保单字段
分别代表什么。把这层单独保留下来，可以在真实 API 字段发生变化时只修改一个适配器，而不让
HTTP 响应结构直接渗入 ``WorkflowStep``、Handler 或后续方案计算。

``HttpExistingPolicySnapshotSource`` 不自动重试，也不把异常伪装成“客户没有保单”。一次读取
成功后，返回值会由 Workflow Runtime 作为 Step 结果保存到 ``TaskRepository``；本模块本身不写
正式保单数据库或客户档案数据库。
"""

from __future__ import annotations

import logging
from datetime import date
from decimal import Decimal
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from business_platform.configuration import ExistingPolicyApiConfig
from business_platform.integrations.http import (
    AsyncJsonHttpClient,
    JsonHttpError,
    JsonHttpInvalidResponseError,
    JsonHttpRequestEncodingError,
    JsonHttpResponseTooLargeError,
    JsonHttpStatusError,
    JsonHttpUnavailableError,
)
from business_platform.observability.json_logging import (
    exception_diagnostic,
    json_log,
)
from business_platform.verticals.insurance.models import PolicyCategory, PolicyStatus
from business_platform.verticals.insurance.plan_recommendation.models import (
    PaymentFrequency,
    SourceExistingPolicyRecord,
    SourceExistingPolicySnapshot,
)
from business_platform.verticals.insurance.plan_recommendation.rules import (
    fingerprint,
    utc_now,
)

logger = logging.getLogger(__name__)


class _ExistingPolicyApiModel(BaseModel):
    """当前 API 映射使用的宽进、强类型 Model。

    ``extra="ignore"`` 是有意为之：Mock 和未来真实接口可以携带客户姓名、家庭成员等当前
    Workflow 不使用的字段。这里仍会严格校验所有实际进入方案计算的字段，避免无关字段扩展
    迫使业务代码同步改版。
    """

    model_config = ConfigDict(extra="ignore", frozen=True)


class _ExistingPolicyApiRequest(BaseModel):
    """当前接口唯一允许发送的两个业务参数。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    customer_id: str = Field(min_length=1)
    as_of: date


class _ExistingPolicyApiRecord(_ExistingPolicyApiModel):
    """API 中一条会被本 Workflow 使用的保单记录。"""

    policy_id: str = Field(min_length=1)
    policy_number: str = Field(min_length=1)
    product_name: str = Field(min_length=1)
    policy_category: PolicyCategory
    insurer: str = Field(min_length=1)
    policyholder_member_id: str = Field(min_length=1)
    insured_member_id: str = Field(min_length=1)
    policyholder_insured_relationship: str | None = Field(default=None, max_length=200)
    status: PolicyStatus
    is_effective: bool
    sum_assured: Decimal | None = Field(default=None, ge=0)
    first_premium: Decimal | None = Field(default=None, ge=0)
    installment_premium: Decimal | None = Field(default=None, ge=0)
    annual_premium: Decimal | None = Field(default=None, ge=0)
    payment_frequency: PaymentFrequency
    payment_completed: bool
    policy_year: int | None = Field(default=None, ge=1)
    application_date: date | None = None
    effective_date: date | None = None
    coverage_end_date: date | None = None
    payment_end_date: date | None = None
    next_due_date: date | None = None
    coverage_term: str | None = Field(default=None, max_length=200)
    beneficiary: str | None = Field(default=None, max_length=500)
    allows_top_up: bool | None = None
    claim_status: str | None = Field(default=None, max_length=200)
    accumulated_claim_count: int | None = Field(default=None, ge=0)
    accumulated_claim_amount: Decimal | None = Field(default=None, ge=0)


class _ExistingPolicyApiSnapshot(_ExistingPolicyApiModel):
    """API 响应中嵌套的存量保单快照。"""

    snapshot_id: str = Field(min_length=1)
    revision: int = Field(ge=1)
    customer_id: str = Field(min_length=1)
    as_of: date
    policies: tuple[_ExistingPolicyApiRecord, ...]

    @model_validator(mode="after")
    def validate_unique_policy_references(self) -> _ExistingPolicyApiSnapshot:
        """避免后续通过 policy_id 或保单号引用时出现一对多。"""

        policy_ids = [item.policy_id for item in self.policies]
        policy_numbers = [item.policy_number for item in self.policies]
        if len(policy_ids) != len(set(policy_ids)):
            raise ValueError("existing policy API policy_id values must be unique")
        if len(policy_numbers) != len(set(policy_numbers)):
            raise ValueError("existing policy API policy_number values must be unique")
        return self


class _ExistingPolicyApiResponse(_ExistingPolicyApiModel):
    """当前 Workflow 从 API 根对象中实际采用的字段。"""

    customer_id: str = Field(min_length=1)
    existing_policy_snapshot: _ExistingPolicyApiSnapshot


class ExistingPolicySourceError(RuntimeError):
    """领域 Adapter 向 Workflow Handler 报告的稳定失败。

    该异常只携带适合写入 ``WorkflowFailure`` 的短信息。原始响应、完整 Pydantic 错误和堆栈
    会在 Adapter 最接近失败现场的位置写入诊断日志，避免把整份客户保单复制进任务错误正文。
    """

    def __init__(
        self,
        *,
        reason_code: str,
        path: str,
        message: str,
        actual_values: tuple[str, ...] = (),
        allowed_values: tuple[str, ...] = (),
        suggestion: str = "",
    ) -> None:
        super().__init__(message)
        self.reason_code = reason_code
        self.path = path
        self.message = message
        self.actual_values = actual_values
        self.allowed_values = allowed_values
        self.suggestion = suggestion


class ExistingPolicySnapshotSource(Protocol):
    """``load-existing-policy-snapshot`` 所依赖的领域读取协议。

    Workflow 只依赖这个协议，不直接创建 ``httpx`` 客户端，也不读取 ``config.yaml``。宿主在
    启动时注入 ``HttpExistingPolicySnapshotSource``，以后真实接口需要认证或字段转换时仍能
    保持 Workflow DAG 和 Handler 合同不变。
    """

    async def fetch(
        self,
        *,
        customer_id: str,
        as_of: date,
        allowed_member_ids: frozenset[str],
    ) -> SourceExistingPolicySnapshot:
        """读取并校验一份来源快照；失败时抛出 ``ExistingPolicySourceError``。"""


class HttpExistingPolicySnapshotSource:
    """通过配置的 POST JSON API 读取存量保单，并完成最小领域适配。"""

    def __init__(
        self,
        config: ExistingPolicyApiConfig,
        *,
        http_client: AsyncJsonHttpClient | None = None,
    ) -> None:
        self._config = config
        self._http_client = http_client or AsyncJsonHttpClient()

    async def fetch(
        self,
        *,
        customer_id: str,
        as_of: date,
        allowed_member_ids: frozenset[str],
    ) -> SourceExistingPolicySnapshot:
        """调用一次 API；成功返回来源快照，任何失败都不在本方法内重试。"""

        request = _ExistingPolicyApiRequest(customer_id=customer_id, as_of=as_of)
        request_payload = request.model_dump(mode="json")
        endpoint = str(self._config.url)
        try:
            response = await self._http_client.post_json(
                url=endpoint,
                json_body=request_payload,
                timeout_seconds=self._config.timeout_seconds,
            )
        except JsonHttpStatusError as error:
            self._log_http_failure(
                request_payload=request_payload,
                error=error,
                response_body=error.response_body,
                status_code=error.status_code,
            )
            raise self._status_error(error.status_code) from error
        except JsonHttpUnavailableError as error:
            self._log_http_failure(request_payload=request_payload, error=error)
            raise ExistingPolicySourceError(
                reason_code="EXISTING_POLICY_API_UNAVAILABLE",
                path="/existing_policy_api",
                message="存量保单 API 当前不可用或请求超时。",
                suggestion="确认 API 恢复后，由销售人员启动一个新任务。",
            ) from error
        except JsonHttpRequestEncodingError as error:
            self._log_http_failure(request_payload=request_payload, error=error)
            raise ExistingPolicySourceError(
                reason_code="EXISTING_POLICY_API_REQUEST_REJECTED",
                path="/existing_policy_api/request",
                message="存量保单 API 请求无法正确编码。",
                suggestion="核对当前 API 请求映射后启动新任务。",
            ) from error
        except (
            JsonHttpInvalidResponseError,
            JsonHttpResponseTooLargeError,
            JsonHttpError,
        ) as error:
            # 前两个异常单列在 tuple 中是为了让读者一眼看出“非法 JSON”和“响应过大”
            # 的归类；最后的基类负责兜住公共客户端以后新增的确定性响应错误。
            response_body = getattr(error, "response_body", None)
            self._log_http_failure(
                request_payload=request_payload,
                error=error,
                response_body=response_body,
            )
            raise ExistingPolicySourceError(
                reason_code="EXISTING_POLICY_RESPONSE_INVALID",
                path="/existing_policy_api/response",
                message="存量保单 API 返回的响应无法作为保单快照读取。",
                suggestion="核对 API 响应格式后启动新任务。",
            ) from error

        try:
            parsed = _ExistingPolicyApiResponse.model_validate(response.data)
        except ValidationError as error:
            logger.error(
                json_log(
                    "existing_policy_api_response_validation_failed",
                    endpoint=endpoint,
                    request=request_payload,
                    status_code=response.status_code,
                    response_body=response.response_body,
                    response_data=response.data,
                    validation_errors=error.errors(
                        include_url=False,
                        include_context=True,
                        include_input=True,
                    ),
                    exception=exception_diagnostic(error),
                )
            )
            raise ExistingPolicySourceError(
                reason_code="EXISTING_POLICY_RESPONSE_INVALID",
                path="/existing_policy_api/response",
                message="存量保单 API 响应缺少必需字段，或字段类型、日期、金额、枚举不合法。",
                suggestion="核对 API 响应字段后启动新任务。",
            ) from error

        self._validate_subject(
            expected_customer_id=customer_id,
            expected_as_of=as_of,
            parsed=parsed,
            request_payload=request_payload,
            response_body=response.response_body,
        )
        self._validate_member_references(
            allowed_member_ids=allowed_member_ids,
            parsed=parsed,
            request_payload=request_payload,
            response_body=response.response_body,
        )

        source_records = tuple(
            SourceExistingPolicyRecord.model_validate(item.model_dump(mode="python"))
            for item in parsed.existing_policy_snapshot.policies
        )
        source_payload = {
            "snapshot_id": parsed.existing_policy_snapshot.snapshot_id,
            "revision": parsed.existing_policy_snapshot.revision,
            "customer_id": parsed.existing_policy_snapshot.customer_id,
            "as_of": parsed.existing_policy_snapshot.as_of,
            "policies": source_records,
        }
        source_snapshot = SourceExistingPolicySnapshot(
            **source_payload,
            received_at=utc_now(),
            fingerprint=fingerprint(source_payload),
        )
        logger.info(
            json_log(
                "existing_policy_api_snapshot_loaded",
                endpoint=endpoint,
                request=request_payload,
                status_code=response.status_code,
                response_body=response.response_body,
                response_model=parsed.model_dump(mode="json"),
                source_snapshot=source_snapshot.model_dump(mode="json"),
            )
        )
        return source_snapshot

    def _status_error(self, status_code: int) -> ExistingPolicySourceError:
        """把明确 HTTP 状态码映射成工作流稳定错误码。"""

        if status_code == 404:
            return ExistingPolicySourceError(
                reason_code="EXISTING_POLICY_CUSTOMER_NOT_FOUND",
                path="/existing_policy_api/response/status_code",
                message="存量保单 API 明确返回当前客户不存在。",
                actual_values=(str(status_code),),
                suggestion="核对 customer_id 后启动新任务。",
            )
        if 400 <= status_code < 500:
            return ExistingPolicySourceError(
                reason_code="EXISTING_POLICY_API_REQUEST_REJECTED",
                path="/existing_policy_api/response/status_code",
                message="存量保单 API 拒绝了当前请求。",
                actual_values=(str(status_code),),
                suggestion="核对 API 配置和请求合同后启动新任务。",
            )
        return ExistingPolicySourceError(
            reason_code="EXISTING_POLICY_API_UNAVAILABLE",
            path="/existing_policy_api/response/status_code",
            message="存量保单 API 当前无法提供成功响应。",
            actual_values=(str(status_code),),
            suggestion="确认 API 恢复后，由销售人员启动一个新任务。",
        )

    def _validate_subject(
        self,
        *,
        expected_customer_id: str,
        expected_as_of: date,
        parsed: _ExistingPolicyApiResponse,
        request_payload: dict[str, object],
        response_body: str,
    ) -> None:
        """确认根对象、嵌套快照和任务使用同一个客户、同一个基准日。"""

        snapshot = parsed.existing_policy_snapshot
        actual = (parsed.customer_id, snapshot.customer_id, snapshot.as_of.isoformat())
        expected = (
            expected_customer_id,
            expected_customer_id,
            expected_as_of.isoformat(),
        )
        if actual == expected:
            return
        error = ExistingPolicySourceError(
            reason_code="EXISTING_POLICY_SUBJECT_MISMATCH",
            path="/existing_policy_api/response",
            message="存量保单 API 响应中的客户或 as_of 与当前任务不一致。",
            actual_values=actual,
            allowed_values=expected,
            suggestion="修正 API 返回身份和基准日后启动新任务。",
        )
        logger.error(
            json_log(
                "existing_policy_api_subject_mismatch",
                endpoint=str(self._config.url),
                request=request_payload,
                response_body=response_body,
                response_model=parsed.model_dump(mode="json"),
                actual_values=actual,
                expected_values=expected,
                exception=exception_diagnostic(error),
            )
        )
        raise error

    def _validate_member_references(
        self,
        *,
        allowed_member_ids: frozenset[str],
        parsed: _ExistingPolicyApiResponse,
        request_payload: dict[str, object],
        response_body: str,
    ) -> None:
        """只采信正式客户档案中的成员 ID，不采信 API 根对象的 family_members。"""

        invalid_references: list[str] = []
        for policy in parsed.existing_policy_snapshot.policies:
            if policy.policyholder_member_id not in allowed_member_ids:
                invalid_references.append(
                    f"{policy.policy_id}:policyholder_member_id="
                    f"{policy.policyholder_member_id}"
                )
            if policy.insured_member_id not in allowed_member_ids:
                invalid_references.append(
                    f"{policy.policy_id}:insured_member_id={policy.insured_member_id}"
                )
        if not invalid_references:
            return
        error = ExistingPolicySourceError(
            reason_code="EXISTING_POLICY_MEMBER_REFERENCE_INVALID",
            path="/existing_policy_api/response/existing_policy_snapshot/policies/member_id",
            message="存量保单 API 返回了正式客户档案中不存在的投保人或被保险人成员 ID。",
            actual_values=tuple(invalid_references),
            allowed_values=tuple(sorted(allowed_member_ids)),
            suggestion="修正保单系统或正式客户档案的成员 ID 后启动新任务。",
        )
        logger.error(
            json_log(
                "existing_policy_api_member_reference_invalid",
                endpoint=str(self._config.url),
                request=request_payload,
                response_body=response_body,
                response_model=parsed.model_dump(mode="json"),
                invalid_references=invalid_references,
                allowed_member_ids=sorted(allowed_member_ids),
                exception=exception_diagnostic(error),
            )
        )
        raise error

    def _log_http_failure(
        self,
        *,
        request_payload: dict[str, object],
        error: BaseException,
        response_body: str | None = None,
        status_code: int | None = None,
    ) -> None:
        """记录离 HTTP 现场最近的完整诊断，但绝不记录请求 Header。"""

        logger.error(
            json_log(
                "existing_policy_api_http_failed",
                endpoint=str(self._config.url),
                request=request_payload,
                timeout_seconds=self._config.timeout_seconds,
                status_code=status_code,
                response_body=response_body,
                exception=exception_diagnostic(error),
            )
        )


__all__ = [
    "ExistingPolicySnapshotSource",
    "ExistingPolicySourceError",
    "HttpExistingPolicySnapshotSource",
]
