"""Authenticated per-task cloud execution boundary.

The router is deliberately dependency-injected: local engine startup does not
load Clerk, OpenRouter, or Neon configuration. A deployed gateway supplies
those adapters when constructing the router.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Awaitable, Callable, Literal, Protocol

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger(__name__)

SCHEMA_VERSION = "1.0"
DEFAULT_MAX_OUTPUT_TOKENS = 2048
CHARS_PER_ESTIMATED_TOKEN = 4
MIN_BILLABLE_RESERVATION = Decimal("0.000001")


class CloudTaskRequest(BaseModel):
    """Validated request body for one cloud-bound DAG task."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field(pattern=r"^1\.0$")
    run_id: str = Field(min_length=1, max_length=128)
    task_id: str = Field(min_length=1, max_length=128)
    idempotency_key: str = Field(min_length=1, max_length=255)
    model: str = Field(min_length=1, max_length=255)
    prompt: str = Field(min_length=1, max_length=200_000)


class TaskBilling(BaseModel):
    model_config = ConfigDict(extra="forbid")

    estimated_cost_usd: float = Field(ge=0)
    charged_cost_usd: float = Field(ge=0)
    remaining_balance_usd: float | None = Field(ge=0)
    warning: str | None = None


class CloudTaskResult(BaseModel):
    """Cloud task result and authoritative gateway billing details."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = "1.0"
    run_id: str
    task_id: str
    status: Literal["completed", "failed", "blocked"]
    execution_mode: Literal["live", "failed", "blocked"]
    text: str
    prompt_tokens: int = Field(ge=0)
    completion_tokens: int = Field(ge=0)
    total_tokens: int = Field(ge=0)
    model: str | None
    routed_model: str | None
    provider: Literal["openrouter"] | None
    provider_request_id: str | None
    error_category: str | None
    error: str | None
    ollama_failure: bool = False
    billing: TaskBilling


class AccountBalanceResponse(BaseModel):
    balance_usd: Decimal = Field(ge=0)
    currency: Literal["USD"] = "USD"


class CloudTaskUsageRecord(BaseModel):
    """Persisted usage summary; never includes prompt or generated text."""

    record_id: int = Field(ge=1)
    run_id: str
    task_id: str
    status: Literal["completed", "failed", "blocked"]
    model_key: str
    routed_model: str | None
    provider: Literal["openrouter"] | None
    prompt_tokens: int = Field(ge=0)
    completion_tokens: int = Field(ge=0)
    total_tokens: int = Field(ge=0)
    estimated_cost_usd: Decimal = Field(ge=0)
    charged_cost_usd: Decimal = Field(ge=0)
    remaining_balance_usd: Decimal | None = Field(default=None, ge=0)
    provider_request_id: str | None
    error_category: str | None
    created_at: datetime


class UsageHistoryResponse(BaseModel):
    items: list[CloudTaskUsageRecord]
    next_cursor: int | None = Field(default=None, ge=1)


@dataclass(frozen=True)
class AuthenticatedPrincipal:
    """Identity returned by the configured JWT verifier."""

    user_id: str
    email: str | None = None


@dataclass(frozen=True)
class ApprovedCloudModel:
    """Server-owned model identity and USD pricing."""

    key: str
    provider_model_id: str
    input_usd_per_million: Decimal
    output_usd_per_million: Decimal


@dataclass(frozen=True)
class ProviderCompletion:
    """Normalized provider output; token usage must come from the provider."""

    text: str
    prompt_tokens: int
    completion_tokens: int
    request_id: str | None


class InvalidCloudToken(Exception):
    """The supplied bearer token failed verification."""


class ModelCatalogUnavailable(Exception):
    """An approved model could not be priced from the live catalog."""


class TokenVerifier(Protocol):
    async def verify(self, token: str) -> AuthenticatedPrincipal: ...


class ModelCatalog(Protocol):
    async def get_approved(self, model_key: str) -> ApprovedCloudModel | None: ...


class CreditLedger(Protocol):
    async def get_balance(
        self,
        user_id: str,
        *,
        email: str | None = None,
    ) -> Decimal: ...

    async def reserve(
        self,
        user_id: str,
        amount_usd: Decimal,
        *,
        email: str | None = None,
    ) -> bool: ...

    async def settle(
        self,
        user_id: str,
        reserved_usd: Decimal,
        actual_usd: Decimal,
        *,
        email: str | None = None,
    ) -> tuple[Decimal, Decimal, bool]:
        """Return charged, remaining balance, and whether the full cost was charged."""
        ...

    async def release(
        self,
        user_id: str,
        reserved_usd: Decimal,
        *,
        email: str | None = None,
    ) -> None: ...


class CloudProvider(Protocol):
    async def complete(
        self,
        *,
        model_id: str,
        prompt: str,
        max_output_tokens: int,
        idempotency_key: str,
    ) -> ProviderCompletion: ...


class IdempotencyStore(Protocol):
    async def execute_once(
        self,
        *,
        user_id: str,
        idempotency_key: str,
        request_fingerprint: str,
        operation: Callable[[], Awaitable[CloudTaskResult]],
    ) -> CloudTaskResult: ...


class UsageStore(Protocol):
    async def record_task(
        self,
        *,
        user_id: str,
        idempotency_key: str,
        request_fingerprint: str,
        request: CloudTaskRequest,
        result: CloudTaskResult,
    ) -> None: ...

    async def list_recent(
        self,
        *,
        user_id: str,
        limit: int,
        before_record_id: int | None,
    ) -> tuple[list[CloudTaskUsageRecord], int | None]: ...


@dataclass(frozen=True)
class CloudTaskDependencies:
    token_verifier: TokenVerifier
    model_catalog: ModelCatalog
    credit_ledger: CreditLedger
    provider: CloudProvider
    idempotency_store: IdempotencyStore
    usage_store: UsageStore


def create_cloud_task_router(dependencies: CloudTaskDependencies) -> APIRouter:
    """Create the cloud task and account endpoints with supplied adapters."""
    router = APIRouter(tags=["cloud-task-gateway"])

    async def authenticate(
        authorization: str | None = Header(default=None),
    ) -> AuthenticatedPrincipal:
        scheme, separator, token = (authorization or "").partition(" ")
        if not separator or scheme.lower() != "bearer" or not token.strip():
            raise HTTPException(status_code=401, detail="Authentication required")
        try:
            principal = await dependencies.token_verifier.verify(token.strip())
        except InvalidCloudToken as exc:
            logger.info("Cloud task authentication rejected")
            raise HTTPException(
                status_code=401,
                detail="Invalid authentication token",
            ) from exc
        except Exception:
            logger.error("Cloud task token verification service failed")
            raise HTTPException(
                status_code=503,
                detail="Authentication service unavailable",
            ) from exc
        if not principal.user_id:
            raise HTTPException(status_code=401, detail="Invalid authentication token")
        return principal

    @router.post("/v1/cloud/tasks", response_model=CloudTaskResult)
    async def execute_cloud_task(
        request: CloudTaskRequest,
        principal: AuthenticatedPrincipal = Depends(authenticate),
    ) -> CloudTaskResult:
        try:
            model = await dependencies.model_catalog.get_approved(request.model)
        except ModelCatalogUnavailable as exc:
            raise HTTPException(
                status_code=503,
                detail="Approved model catalog is temporarily unavailable",
            ) from exc
        if model is None:
            raise HTTPException(status_code=422, detail="Model is not approved or unavailable")
        if (
            not model.input_usd_per_million.is_finite()
            or not model.output_usd_per_million.is_finite()
            or model.input_usd_per_million < 0
            or model.output_usd_per_million < 0
        ):
            raise HTTPException(status_code=503, detail="Model pricing is unavailable")

        fingerprint = _request_fingerprint(request, model)
        try:
            result = await dependencies.idempotency_store.execute_once(
                user_id=principal.user_id,
                idempotency_key=request.idempotency_key,
                request_fingerprint=fingerprint,
                operation=lambda: _execute_once(
                    request=request,
                    principal=principal,
                    model=model,
                    dependencies=dependencies,
                ),
            )
        except HTTPException:
            raise
        except Exception as exc:
            logger.error(
                "Cloud task gateway failed for run=%s task=%s",
                request.run_id,
                request.task_id,
            )
            raise HTTPException(
                status_code=502,
                detail="Cloud task execution failed",
            ) from exc
        try:
            await dependencies.usage_store.record_task(
                user_id=principal.user_id,
                idempotency_key=request.idempotency_key,
                request_fingerprint=fingerprint,
                request=request,
                result=result,
            )
        except Exception as exc:
            logger.exception(
                "Could not persist usage record for run=%s task=%s",
                request.run_id,
                request.task_id,
            )
            raise HTTPException(
                status_code=503,
                detail=(
                    "Task result is saved; retry with the same idempotency key "
                    "to finish recording usage."
                ),
            ) from exc
        return result

    @router.get("/v1/account/balance", response_model=AccountBalanceResponse)
    async def get_account_balance(
        principal: AuthenticatedPrincipal = Depends(authenticate),
    ) -> AccountBalanceResponse:
        try:
            balance = await dependencies.credit_ledger.get_balance(
                principal.user_id,
                email=principal.email,
            )
        except Exception as exc:
            logger.exception("Could not retrieve account balance")
            raise HTTPException(
                status_code=503,
                detail="Account balance is temporarily unavailable",
            ) from exc
        return AccountBalanceResponse(balance_usd=balance)

    @router.get("/v1/account/usage", response_model=UsageHistoryResponse)
    async def get_account_usage(
        principal: AuthenticatedPrincipal = Depends(authenticate),
        limit: int = Query(default=50, ge=1, le=100),
        cursor: int | None = Query(default=None, ge=1),
    ) -> UsageHistoryResponse:
        try:
            records, next_cursor = await dependencies.usage_store.list_recent(
                user_id=principal.user_id,
                limit=limit,
                before_record_id=cursor,
            )
        except Exception as exc:
            logger.exception("Could not retrieve account usage history")
            raise HTTPException(
                status_code=503,
                detail="Usage history is temporarily unavailable",
            ) from exc
        return UsageHistoryResponse(items=records, next_cursor=next_cursor)

    return router


async def _execute_once(
    *,
    request: CloudTaskRequest,
    principal: AuthenticatedPrincipal,
    model: ApprovedCloudModel,
    dependencies: CloudTaskDependencies,
) -> CloudTaskResult:
    estimated_prompt_tokens = max(
        1,
        math.ceil(len(request.prompt) / CHARS_PER_ESTIMATED_TOKEN),
    )
    estimate = _calculate_cost(
        model,
        estimated_prompt_tokens,
        DEFAULT_MAX_OUTPUT_TOKENS,
    )
    if estimate > 0:
        estimate = max(estimate, MIN_BILLABLE_RESERVATION)

    if not await dependencies.credit_ledger.reserve(
        principal.user_id,
        estimate,
        email=principal.email,
    ):
        return _blocked_result(request, estimate)

    try:
        try:
            completion = await dependencies.provider.complete(
                model_id=model.provider_model_id,
                prompt=request.prompt,
                max_output_tokens=DEFAULT_MAX_OUTPUT_TOKENS,
                idempotency_key=request.idempotency_key,
            )
        except asyncio.CancelledError:
            await dependencies.credit_ledger.release(
                principal.user_id,
                estimate,
                email=principal.email,
            )
            raise
        except Exception:
            logger.warning(
                "Cloud provider request failed for run=%s task=%s",
                request.run_id,
                request.task_id,
            )
            await dependencies.credit_ledger.release(
                principal.user_id,
                estimate,
                email=principal.email,
            )
            return _failed_result(
                request,
                model,
                estimate,
                error_category="provider_error",
                error="Cloud provider request failed.",
            )
        if completion.prompt_tokens < 0 or completion.completion_tokens < 0:
            await dependencies.credit_ledger.release(
                principal.user_id,
                estimate,
                email=principal.email,
            )
            return _failed_result(
                request,
                model,
                estimate,
                error_category="invalid_provider_usage",
                error="Cloud provider returned invalid token usage.",
            )
        actual_cost = _calculate_cost(
            model,
            completion.prompt_tokens,
            completion.completion_tokens,
        )
        charged, remaining, fully_charged = await dependencies.credit_ledger.settle(
            principal.user_id,
            estimate,
            actual_cost,
            email=principal.email,
        )
        return CloudTaskResult(
            run_id=request.run_id,
            task_id=request.task_id,
            status="completed",
            execution_mode="live",
            text=completion.text,
            prompt_tokens=completion.prompt_tokens,
            completion_tokens=completion.completion_tokens,
            total_tokens=completion.prompt_tokens + completion.completion_tokens,
            model=request.model,
            routed_model=model.provider_model_id,
            provider="openrouter",
            provider_request_id=completion.request_id,
            error_category=None,
            error=None,
            billing={
                "estimated_cost_usd": float(estimate),
                "charged_cost_usd": float(charged),
                "remaining_balance_usd": float(remaining),
                "warning": (
                    "Actual usage exceeded the reserved estimate; only the "
                    "reserved amount was charged."
                    if not fully_charged
                    else None
                ),
            },
        )
    except asyncio.CancelledError:
        raise


def _blocked_result(
    request: CloudTaskRequest,
    estimate: Decimal,
) -> CloudTaskResult:
    return CloudTaskResult(
        run_id=request.run_id,
        task_id=request.task_id,
        status="blocked",
        execution_mode="blocked",
        text="",
        prompt_tokens=0,
        completion_tokens=0,
        total_tokens=0,
        model=request.model,
        routed_model=None,
        provider=None,
        provider_request_id=None,
        error_category="insufficient_funds",
        error="Task blocked before provider call because available credits are insufficient.",
        billing={
            "estimated_cost_usd": float(estimate),
            "charged_cost_usd": 0.0,
            "remaining_balance_usd": None,
        },
    )


def _failed_result(
    request: CloudTaskRequest,
    model: ApprovedCloudModel,
    estimate: Decimal,
    *,
    error_category: str,
    error: str,
) -> CloudTaskResult:
    return CloudTaskResult(
        run_id=request.run_id,
        task_id=request.task_id,
        status="failed",
        execution_mode="failed",
        text="",
        prompt_tokens=0,
        completion_tokens=0,
        total_tokens=0,
        model=request.model,
        routed_model=model.provider_model_id,
        provider="openrouter",
        provider_request_id=None,
        error_category=error_category,
        error=error,
        billing={
            "estimated_cost_usd": float(estimate),
            "charged_cost_usd": 0.0,
            "remaining_balance_usd": None,
        },
    )


def _calculate_cost(
    model: ApprovedCloudModel,
    prompt_tokens: int,
    completion_tokens: int,
) -> Decimal:
    raw_cost = (
        Decimal(prompt_tokens) * model.input_usd_per_million
        + Decimal(completion_tokens) * model.output_usd_per_million
    ) / Decimal("1000000")
    return raw_cost.quantize(Decimal("0.000001"))


def _request_fingerprint(
    request: CloudTaskRequest,
    model: ApprovedCloudModel,
) -> str:
    canonical = json.dumps(
        {
            "schema_version": request.schema_version,
            "run_id": request.run_id,
            "task_id": request.task_id,
            "model": model.key,
            "provider_model_id": model.provider_model_id,
            "prompt": request.prompt,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()
