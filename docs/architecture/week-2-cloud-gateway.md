# Week 2: Cloud task gateway foundation

**Status:** Isolated foundation implemented; deployment adapters and integration remain

## What this slice implements

- `engine/gateway/cloud_tasks.py` defines `POST /v1/cloud/tasks` as a router factory. It accepts one contract-v1 task, verifies a bearer token through an injected verifier, resolves the model through an injected approved catalog, reserves credits through an injected ledger, calls an injected provider, and settles from provider-reported token usage.
- The task service derives its own input estimate from prompt length and reserves room for a fixed 2,048-token output. The client cannot provide pricing, token estimates, or output limits.
- Insufficient credit returns a contract-shaped `blocked` task result without a provider call. Provider failures release the reservation and return a sanitized `failed` result.
- `engine/gateway/idempotency.py` persists task outcomes in SQLite, encrypts result JSON with Fernet, compares request fingerprints, prevents concurrent same-key execution within that store, and expires records after the configured retention.
- `engine/tests/test_cloud_task_gateway.py` and `engine/tests/test_cloud_task_idempotency.py` exercise auth, model allowlisting, server-side pricing, reservation/settlement, blocked tasks, sanitized failures, encrypted caching, key conflicts, concurrent duplicates, and expiry.

## Deliberate boundaries

- The new router is **not mounted** into `engine/server.py`; existing `/api/execute` behavior and the DAG planner are untouched.
- Clerk verification, live OpenRouter/LiteLLM calls, and the production Neon credit-ledger adapter are injected interfaces, not wired implementations yet. The code is not a deployable gateway until these adapters and a deployment entrypoint are supplied.
- The fake adapters in tests are only test doubles. They are not configured by the desktop application.
- SQLite is suitable for the isolated single-host foundation. A multi-instance gateway needs a shared transactional store with equivalent uniqueness, locking, encryption, and expiry guarantees.
- Supply the Fernet key from deployment secret management. Do not generate or commit it in source, and keep the SQLite file in gateway-private storage. Schedule `purge_expired()` so idle expired rows are removed promptly.
- Provider adapters should forward the stable idempotency key when the upstream supports it. A process crash in the interval after a provider completes but before the encrypted result is committed cannot be made exactly-once by a local database alone; test and document upstream retry behavior before production.

## Validation

```powershell
python -m unittest engine.tests.test_cloud_task_gateway engine.tests.test_cloud_task_idempotency -v
```

The next implementation slice is to supply and test concrete cloud adapters in a separate gateway deployment package. Only after that works independently should the local worker call this route.
