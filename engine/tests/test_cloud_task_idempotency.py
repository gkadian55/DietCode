import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path

from cryptography.fernet import Fernet
from fastapi import HTTPException

from engine.gateway.cloud_tasks import CloudTaskResult
from engine.gateway.idempotency import SQLiteIdempotencyStore


class SQLiteIdempotencyStoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temp_dir.name) / "idempotency.sqlite3"
        self.store = SQLiteIdempotencyStore(
            self.database_path,
            Fernet.generate_key(),
            retention_seconds=24 * 60 * 60,
        )
        self.result = CloudTaskResult(
            run_id="run-1",
            task_id="task-1",
            status="completed",
            execution_mode="live",
            text="Sensitive generated output",
            prompt_tokens=4,
            completion_tokens=5,
            total_tokens=9,
            model="gpt-4o-mini",
            routed_model="openai/gpt-4o-mini",
            provider="openrouter",
            provider_request_id="request-1",
            error_category=None,
            error=None,
            ollama_failure=False,
            billing={
                "estimated_cost_usd": 0.1,
                "charged_cost_usd": 0.08,
                "remaining_balance_usd": 1.0,
            },
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    async def test_result_is_encrypted_and_reused_for_same_request(self):
        operation_calls = 0

        async def operation():
            nonlocal operation_calls
            operation_calls += 1
            return self.result

        first = await self.store.execute_once(
            user_id="user-1",
            idempotency_key="run-1:task-1:attempt-1",
            request_fingerprint="fingerprint-1",
            operation=operation,
        )
        second = await self.store.execute_once(
            user_id="user-1",
            idempotency_key="run-1:task-1:attempt-1",
            request_fingerprint="fingerprint-1",
            operation=operation,
        )

        self.assertEqual(first, second)
        self.assertEqual(operation_calls, 1)
        connection = sqlite3.connect(self.database_path)
        try:
            encrypted_result = connection.execute(
                "SELECT encrypted_result FROM cloud_task_idempotency"
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertNotIn(b"Sensitive generated output", encrypted_result)

    async def test_same_key_with_different_request_is_rejected(self):
        async def operation():
            return self.result

        await self.store.execute_once(
            user_id="user-1",
            idempotency_key="same-key",
            request_fingerprint="fingerprint-1",
            operation=operation,
        )

        with self.assertRaises(HTTPException) as raised:
            await self.store.execute_once(
                user_id="user-1",
                idempotency_key="same-key",
                request_fingerprint="different-fingerprint",
                operation=operation,
            )
        self.assertEqual(raised.exception.status_code, 409)

    async def test_concurrent_duplicate_requests_only_execute_once(self):
        operation_calls = 0

        async def operation():
            nonlocal operation_calls
            operation_calls += 1
            await asyncio.sleep(0.05)
            return self.result

        async def invoke():
            return await self.store.execute_once(
                user_id="user-1",
                idempotency_key="concurrent-key",
                request_fingerprint="fingerprint-1",
                operation=operation,
            )

        first, second = await asyncio.gather(invoke(), invoke())
        self.assertEqual(first, second)
        self.assertEqual(operation_calls, 1)

    async def test_expired_records_are_purged(self):
        short_lived_store = SQLiteIdempotencyStore(
            Path(self.temp_dir.name) / "short-lived.sqlite3",
            Fernet.generate_key(),
            retention_seconds=1,
        )

        async def operation():
            return self.result

        await short_lived_store.execute_once(
            user_id="user-1",
            idempotency_key="expiring-key",
            request_fingerprint="fingerprint-1",
            operation=operation,
        )
        await asyncio.sleep(1.05)
        self.assertEqual(short_lived_store.purge_expired(), 1)


if __name__ == "__main__":
    unittest.main()
