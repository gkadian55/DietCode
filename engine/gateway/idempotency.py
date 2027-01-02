"""SQLite-backed encrypted idempotency results for the cloud task gateway."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Awaitable, Callable, Iterator

from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException

from .cloud_tasks import CloudTaskResult


class SQLiteIdempotencyStore:
    """Persist encrypted task results without storing task prompts.

    The encryption key must come from a secret manager or protected
    environment configuration. Never generate a new key at process startup:
    doing so would make existing cached results unreadable.
    """

    def __init__(
        self,
        database_path: str | Path,
        encryption_key: str | bytes,
        *,
        retention_seconds: int = 24 * 60 * 60,
        wait_timeout_seconds: float = 30,
        poll_interval_seconds: float = 0.05,
    ) -> None:
        if retention_seconds < 1:
            raise ValueError("retention_seconds must be positive")
        if wait_timeout_seconds <= 0 or poll_interval_seconds <= 0:
            raise ValueError("idempotency wait and poll intervals must be positive")
        self._database_path = str(database_path)
        key_bytes = encryption_key.encode("ascii") if isinstance(encryption_key, str) else encryption_key
        self._fernet = Fernet(key_bytes)
        self._retention_seconds = retention_seconds
        self._wait_timeout_seconds = wait_timeout_seconds
        self._poll_interval_seconds = poll_interval_seconds
        self._initialize()

    async def execute_once(
        self,
        *,
        user_id: str,
        idempotency_key: str,
        request_fingerprint: str,
        operation: Callable[[], Awaitable[CloudTaskResult]],
    ) -> CloudTaskResult:
        """Run once, or return the encrypted cached result for duplicate requests."""
        deadline = time.monotonic() + self._wait_timeout_seconds
        while True:
            state, cached_payload = self._claim_or_read(
                user_id,
                idempotency_key,
                request_fingerprint,
            )
            if state == "completed":
                return self._decrypt_result(cached_payload)
            if state == "owner":
                break
            if time.monotonic() >= deadline:
                raise HTTPException(
                    status_code=503,
                    detail="A matching task request is still being processed",
                    headers={"Retry-After": "1"},
                )
            await asyncio.sleep(self._poll_interval_seconds)

        try:
            result = await operation()
            encrypted_result = self._fernet.encrypt(
                result.model_dump_json().encode("utf-8")
            )
            self._mark_completed(
                user_id,
                idempotency_key,
                request_fingerprint,
                encrypted_result,
            )
            return result
        except BaseException:
            self._delete_pending(user_id, idempotency_key, request_fingerprint)
            raise

    def purge_expired(self) -> int:
        """Delete expired idempotency records and return the number removed."""
        now = int(time.time())
        with self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM cloud_task_idempotency WHERE expires_at <= ?",
                (now,),
            )
            return cursor.rowcount

    def _initialize(self) -> None:
        path = Path(self._database_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS cloud_task_idempotency (
                    user_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    request_fingerprint TEXT NOT NULL,
                    state TEXT NOT NULL CHECK (state IN ('pending', 'completed')),
                    encrypted_result BLOB,
                    expires_at INTEGER NOT NULL,
                    PRIMARY KEY (user_id, idempotency_key)
                )
                """
            )

    def _claim_or_read(
        self,
        user_id: str,
        idempotency_key: str,
        request_fingerprint: str,
    ) -> tuple[str, bytes | None]:
        now = int(time.time())
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "DELETE FROM cloud_task_idempotency WHERE expires_at <= ?",
                (now,),
            )
            row = connection.execute(
                """
                SELECT request_fingerprint, state, encrypted_result
                FROM cloud_task_idempotency
                WHERE user_id = ? AND idempotency_key = ?
                """,
                (user_id, idempotency_key),
            ).fetchone()
            if row is None:
                connection.execute(
                    """
                    INSERT INTO cloud_task_idempotency
                    (user_id, idempotency_key, request_fingerprint, state, expires_at)
                    VALUES (?, ?, ?, 'pending', ?)
                    """,
                    (
                        user_id,
                        idempotency_key,
                        request_fingerprint,
                        now + self._retention_seconds,
                    ),
                )
                return "owner", None

            stored_fingerprint, state, encrypted_result = row
            if stored_fingerprint != request_fingerprint:
                raise HTTPException(
                    status_code=409,
                    detail="Idempotency key was already used for a different request",
                )
            if state == "completed" and encrypted_result is not None:
                return "completed", bytes(encrypted_result)
            return "pending", None

    def _mark_completed(
        self,
        user_id: str,
        idempotency_key: str,
        request_fingerprint: str,
        encrypted_result: bytes,
    ) -> None:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE cloud_task_idempotency
                SET state = 'completed', encrypted_result = ?
                WHERE user_id = ? AND idempotency_key = ?
                  AND request_fingerprint = ? AND state = 'pending'
                """,
                (
                    encrypted_result,
                    user_id,
                    idempotency_key,
                    request_fingerprint,
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Could not persist idempotent task result")

    def _delete_pending(
        self,
        user_id: str,
        idempotency_key: str,
        request_fingerprint: str,
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                DELETE FROM cloud_task_idempotency
                WHERE user_id = ? AND idempotency_key = ?
                  AND request_fingerprint = ? AND state = 'pending'
                """,
                (user_id, idempotency_key, request_fingerprint),
            )

    def _decrypt_result(self, encrypted_result: bytes) -> CloudTaskResult:
        try:
            payload = self._fernet.decrypt(encrypted_result)
            return CloudTaskResult.model_validate_json(payload)
        except (InvalidToken, ValueError) as exc:
            raise RuntimeError("Cached task result cannot be decrypted or validated") from exc

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self._database_path, timeout=10)
        try:
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()
