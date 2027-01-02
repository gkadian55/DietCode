import unittest
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import FastAPI
from fastapi.testclient import TestClient

from engine.gateway.cloud_tasks import (
    ApprovedCloudModel,
    AuthenticatedPrincipal,
    CloudTaskUsageRecord,
    CloudTaskDependencies,
    ProviderCompletion,
    ModelCatalogUnavailable,
    create_cloud_task_router,
)


MODEL = ApprovedCloudModel(
    key="gpt-4o-mini",
    provider_model_id="openai/gpt-4o-mini",
    input_usd_per_million=Decimal("0.15"),
    output_usd_per_million=Decimal("0.60"),
)


class FakeTokenVerifier:
    async def verify(self, token):
        if token != "valid-session-token":
            from engine.gateway.cloud_tasks import InvalidCloudToken

            raise InvalidCloudToken()
        return AuthenticatedPrincipal(user_id="user-1")


class FakeCatalog:
    async def get_approved(self, model_key):
        return MODEL if model_key == MODEL.key else None


class FakeLedger:
    def __init__(self, balance=Decimal("1.0")):
        self.balance = balance
        self.reservations = []
        self.settlements = []
        self.releases = []

    async def get_balance(self, user_id, *, email=None):
        return self.balance

    async def reserve(self, user_id, amount_usd, *, email=None):
        self.reservations.append((user_id, amount_usd))
        if self.balance < amount_usd:
            return False
        self.balance -= amount_usd
        return True

    async def settle(self, user_id, reserved_usd, actual_usd, *, email=None):
        self.settlements.append((user_id, reserved_usd, actual_usd))
        if actual_usd <= reserved_usd:
            self.balance += reserved_usd - actual_usd
            charged = actual_usd
            fully_charged = True
        else:
            charged = reserved_usd
            fully_charged = False
        return charged, self.balance, fully_charged

    async def release(self, user_id, reserved_usd, *, email=None):
        self.releases.append((user_id, reserved_usd))
        self.balance += reserved_usd


class FakeProvider:
    def __init__(self, completion=None, error=None):
        self.completion = completion or ProviderCompletion(
            text="Generated result",
            prompt_tokens=100,
            completion_tokens=40,
            request_id="provider-request-1",
        )
        self.error = error
        self.calls = []

    async def complete(self, *, model_id, prompt, max_output_tokens, idempotency_key):
        self.calls.append((model_id, prompt, max_output_tokens, idempotency_key))
        if self.error:
            raise self.error
        return self.completion


class FakeIdempotencyStore:
    """Test fake; production must use a durable, encrypted implementation."""

    def __init__(self):
        self.results = {}
        self.calls = []

    async def execute_once(
        self,
        *,
        user_id,
        idempotency_key,
        request_fingerprint,
        operation,
    ):
        key = (user_id, idempotency_key)
        if key in self.results:
            fingerprint, result = self.results[key]
            if fingerprint != request_fingerprint:
                from fastapi import HTTPException

                raise HTTPException(
                    status_code=409,
                    detail="Idempotency key was already used for a different request",
                )
            return result
        self.calls.append(key)
        result = await operation()
        self.results[key] = (request_fingerprint, result)
        return result


class FakeUsageStore:
    def __init__(self):
        self.records = []
        self.keys = set()
        self.error = False

    async def record_task(
        self,
        *,
        user_id,
        idempotency_key,
        request_fingerprint,
        request,
        result,
    ):
        if self.error:
            raise RuntimeError("usage database unavailable")
        unique_key = (user_id, idempotency_key, request_fingerprint)
        if unique_key in self.keys:
            return
        self.keys.add(unique_key)
        self.records.append(
            (
                user_id,
                CloudTaskUsageRecord(
                    record_id=len(self.records) + 1,
                    run_id=request.run_id,
                    task_id=request.task_id,
                    status=result.status,
                    model_key=request.model,
                    routed_model=result.routed_model,
                    provider=result.provider,
                    prompt_tokens=result.prompt_tokens,
                    completion_tokens=result.completion_tokens,
                    total_tokens=result.total_tokens,
                    estimated_cost_usd=Decimal(
                        str(result.billing.estimated_cost_usd)
                    ),
                    charged_cost_usd=Decimal(
                        str(result.billing.charged_cost_usd)
                    ),
                    remaining_balance_usd=(
                        Decimal(str(result.billing.remaining_balance_usd))
                        if result.billing.remaining_balance_usd is not None
                        else None
                    ),
                    provider_request_id=result.provider_request_id,
                    error_category=result.error_category,
                    created_at=datetime.now(timezone.utc),
                ),
            )
        )

    async def list_recent(self, *, user_id, limit, before_record_id):
        rows = [
            record
            for record_user_id, record in self.records
            if record_user_id == user_id
            and (before_record_id is None or record.record_id < before_record_id)
        ]
        rows.sort(key=lambda item: item.record_id, reverse=True)
        page = rows[:limit]
        next_cursor = page[-1].record_id if len(rows) > limit else None
        return page, next_cursor


class CloudTaskGatewayTests(unittest.TestCase):
    def setUp(self):
        self.ledger = FakeLedger()
        self.provider = FakeProvider()
        self.idempotency = FakeIdempotencyStore()
        self.usage = FakeUsageStore()
        self.app = FastAPI()
        self.app.include_router(
            create_cloud_task_router(
                CloudTaskDependencies(
                    token_verifier=FakeTokenVerifier(),
                    model_catalog=FakeCatalog(),
                    credit_ledger=self.ledger,
                    provider=self.provider,
                    idempotency_store=self.idempotency,
                    usage_store=self.usage,
                )
            )
        )
        self.client = TestClient(self.app)
        self.request = {
            "schema_version": "1.0",
            "run_id": "run-1",
            "task_id": "task-1",
            "idempotency_key": "run-1:task-1:attempt-1",
            "model": MODEL.key,
            "prompt": "Write a small unit test.",
        }

    def tearDown(self):
        self.client.close()

    def post_task(self, payload=None, token="valid-session-token"):
        headers = {}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        return self.client.post(
            "/v1/cloud/tasks",
            json=payload or self.request,
            headers=headers,
        )

    def test_requires_valid_bearer_token_before_provider_call(self):
        missing = self.post_task(token=None)
        invalid = self.post_task(token="invalid")

        self.assertEqual(missing.status_code, 401)
        self.assertEqual(invalid.status_code, 401)
        self.assertEqual(self.provider.calls, [])

    def test_rejects_unapproved_model_without_provider_call(self):
        response = self.post_task({**self.request, "model": "unapproved-model"})

        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.provider.calls, [])
        self.assertEqual(self.ledger.reservations, [])

    def test_catalog_outage_is_temporarily_unavailable_not_unapproved(self):
        class OfflineCatalog:
            async def get_approved(self, model_key):
                raise ModelCatalogUnavailable()

        app = FastAPI()
        app.include_router(
            create_cloud_task_router(
                CloudTaskDependencies(
                    token_verifier=FakeTokenVerifier(),
                    model_catalog=OfflineCatalog(),
                    credit_ledger=self.ledger,
                    provider=self.provider,
                    idempotency_store=self.idempotency,
                    usage_store=self.usage,
                )
            )
        )
        with TestClient(app) as client:
            response = client.post(
                "/v1/cloud/tasks",
                json=self.request,
                headers={"Authorization": "Bearer valid-session-token"},
            )

        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.provider.calls, [])

    def test_account_endpoints_are_authenticated_and_return_no_prompt_content(self):
        self.post_task()

        balance = self.client.get(
            "/v1/account/balance",
            headers={"Authorization": "Bearer valid-session-token"},
        )
        history = self.client.get(
            "/v1/account/usage",
            headers={"Authorization": "Bearer valid-session-token"},
        )
        unauthenticated = self.client.get("/v1/account/balance")

        self.assertEqual(balance.status_code, 200)
        self.assertEqual(balance.json()["currency"], "USD")
        self.assertEqual(history.status_code, 200)
        self.assertEqual(len(history.json()["items"]), 1)
        item = history.json()["items"][0]
        self.assertEqual(item["model_key"], MODEL.key)
        self.assertEqual(item["prompt_tokens"], 100)
        self.assertNotIn("prompt", item)
        self.assertNotIn("text", item)
        self.assertEqual(unauthenticated.status_code, 401)

    def test_usage_write_retry_reuses_cached_task_result(self):
        self.usage.error = True
        first = self.post_task()
        self.usage.error = False
        retry = self.post_task()

        self.assertEqual(first.status_code, 503)
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(len(self.provider.calls), 1)
        self.assertEqual(len(self.ledger.settlements), 1)
        self.assertEqual(len(self.usage.records), 1)

    def test_usage_history_cursor_pages_are_stable(self):
        self.post_task()
        second_request = {
            **self.request,
            "task_id": "task-2",
            "idempotency_key": "run-1:task-2:attempt-1",
        }
        self.post_task(second_request)

        first_page = self.client.get(
            "/v1/account/usage?limit=1",
            headers={"Authorization": "Bearer valid-session-token"},
        ).json()
        second_page = self.client.get(
            f"/v1/account/usage?limit=1&cursor={first_page['next_cursor']}",
            headers={"Authorization": "Bearer valid-session-token"},
        ).json()

        self.assertEqual(len(first_page["items"]), 1)
        self.assertIsNotNone(first_page["next_cursor"])
        self.assertEqual(len(second_page["items"]), 1)
        self.assertIsNone(second_page["next_cursor"])
        self.assertNotEqual(
            first_page["items"][0]["task_id"],
            second_page["items"][0]["task_id"],
        )

    def test_uses_server_model_and_actual_provider_usage_for_settlement(self):
        response = self.post_task()

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["text"], "Generated result")
        self.assertEqual(body["prompt_tokens"], 100)
        self.assertEqual(body["completion_tokens"], 40)
        self.assertEqual(body["provider"], "openrouter")
        self.assertEqual(
            self.provider.calls,
            [
                (
                    "openai/gpt-4o-mini",
                    self.request["prompt"],
                    2048,
                    self.request["idempotency_key"],
                )
            ],
        )
        self.assertEqual(len(self.ledger.reservations), 1)
        self.assertEqual(len(self.ledger.settlements), 1)
        self.assertEqual(
            self.ledger.settlements[0][2],
            Decimal("0.000039"),
        )

    def test_insufficient_credit_blocks_provider_and_returns_contract_result(self):
        self.ledger.balance = Decimal("0")

        response = self.post_task()

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "blocked")
        self.assertEqual(body["error_category"], "insufficient_funds")
        self.assertEqual(self.provider.calls, [])
        self.assertEqual(self.ledger.settlements, [])

    def test_provider_failure_releases_reservation_and_returns_failed_result(self):
        self.provider.error = RuntimeError("private upstream error")

        response = self.post_task()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "failed")
        self.assertEqual(response.json()["error"], "Cloud provider request failed.")
        self.assertEqual(len(self.ledger.releases), 1)
        self.assertNotIn("private upstream error", response.text)

    def test_same_idempotency_key_reuses_result_without_second_charge(self):
        first = self.post_task()
        second = self.post_task()

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.json(), second.json())
        self.assertEqual(len(self.provider.calls), 1)
        self.assertEqual(len(self.ledger.reservations), 1)
        self.assertEqual(len(self.ledger.settlements), 1)
        self.assertEqual(len(self.usage.records), 1)

    def test_idempotency_key_cannot_be_reused_for_different_prompt(self):
        self.post_task()
        changed = self.post_task({**self.request, "prompt": "Different prompt"})

        self.assertEqual(changed.status_code, 409)
        self.assertEqual(len(self.provider.calls), 1)

    def test_request_rejects_unknown_client_supplied_price_fields(self):
        response = self.post_task({**self.request, "price": 0})

        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.provider.calls, [])


if __name__ == "__main__":
    unittest.main()
