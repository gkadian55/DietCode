# Week 1: Architecture and API Contracts

**Status:** Ready for partner review; not yet frozen
**Contract version:** `1.0.0-draft.3`

This document records the current architecture, the proposed process boundaries, and the first shared JSON/SSE contracts for the local worker and cloud gateway. Week 1 is complete only after both contributors review these decisions and agree to the contract.

## 1. Current architecture observed in the repository

| Component | Current responsibility | Current implementation |
| --- | --- | --- |
| Electron main process | Starts the Python server, owns the desktop window, and exposes a small IPC bridge. | `electron/main.cjs`, `electron/preload.cjs` |
| React renderer | DAG editor, execution settings, Clerk UI, provider requests, and project history. | `src/`, Zustand store |
| Local persistence | Projects, DAG snapshots, and run records in browser-origin IndexedDB. | Dexie in `src/storage/dietCodeDb.js` |
| Python FastAPI server | Planning, execution, Clerk token verification, Neon billing, Stripe webhooks, and provider/catalog access. | `engine/server.py`, `engine/executor.py` |
| Cloud database | User balances, execution logs, and payment transactions. | Neon via `engine/database.py` and `engine/models/billing.py` |

The current frontend sends an execution graph shaped like `{ task_id: { prompt, model, depends_on } }` to `POST /api/execute`. That endpoint waits for the graph to finish and returns a result map and billing summary. It does not currently stream task events over SSE.

### Gaps that matter before shipping

- Electron starts the same Python server that imports Neon database configuration and contains Clerk, Stripe, and OpenRouter responsibilities. That local server is not yet safe to ship as a standalone desktop worker.
- `engine/database.py` loads `DATABASE_URL` when imported. This means local engine startup currently depends on cloud database configuration.
- The local Python process currently verifies Clerk tokens and performs billing-related work. These responsibilities need to move behind the deployed cloud gateway.
- `BrowserWindow` currently sets `webSecurity: false`; production architecture must restore web security and use a restrictive Content Security Policy.
- The OpenRouter catalog currently contains approved model IDs and input/output token prices in memory. It does not yet contain all the capability, cache-price, batch-price, reliability, or local-availability data proposed for the optimizer.
- Dexie data is local to the browser origin/device; it is not a cloud-synced project store.
- The current execution endpoint is request/response, not resumable or event-streamed.

These are findings from the repository, not blame or assumptions about completed work. We will address them in the relevant implementation phases.

## 2. Proposed process and data boundaries

```text
React renderer
  |-- narrow, validated IPC --> Electron main
  |                              |-- choose repository folder
  |                              |-- start/stop local worker
  |                              |-- expose approved filesystem operations
  |
  |-- loopback HTTP/SSE -------> Local Python worker
  |                              |-- repository indexing and local files
  |                              |-- DAG planning/orchestration
  |                              |-- Ollama and deterministic tools
  |                              |-- local project/run data coordination
  |
  |-- HTTPS + Clerk JWT -------> Cloud API gateway
                                 |-- verifies Clerk JWT
                                 |-- Neon balances and billing ledger
                                 |-- Stripe checkout and webhooks
                                 |-- OpenRouter proxy and cloud catalog
```

### Ownership rules

1. **Electron main owns desktop capabilities.** The renderer must not receive unrestricted Node.js or filesystem access.
2. **The local worker owns local computation.** Repository contents, Tree-sitter indexes, local tool output, and Ollama calls stay on the device.
3. **The cloud gateway owns secrets and money.** OpenRouter, Stripe, Clerk secret keys, and Neon credentials must never ship in the desktop app or local worker.
4. **The renderer owns presentation, not authority.** A client-provided model price, user ID, or balance is never authoritative for billing.
5. **Local project persistence remains local by default.** Full prompts, source files, diffs, and generated output are not uploaded to Neon. The cloud receives only the task/context required for a cloud request and billing metadata. For retry recovery only, the gateway temporarily stores the generated task response in an encrypted idempotency cache for at most 24 hours; it does not cache prompts or repository contents.
6. **Cross-boundary messages are versioned contracts.** Local and cloud components may evolve independently only while they remain compatible with the agreed contract.

## 3. Contract conventions

- JSON schemas live under `contracts/v1/`.
- Every new request, response, and event envelope includes `schema_version: "1.0"`.
- Existing `/api/*` routes remain compatible during migration. New `/v1/*` routes must not silently change the old response shape.
- Identifiers are opaque strings. Clients must not infer meaning from a run, task, reservation, or provider request ID.
- Times use RFC 3339 UTC timestamps.
- Token counts are non-negative integers.
- Prices are USD per one million tokens, represented as non-negative JSON numbers. The billing service must use decimal arithmetic internally.
- `null` means a value is unavailable or not applicable; zero means the measured/known value is zero.
- Secrets are never valid fields in a project, task, result, event, or model-catalog document.

## 4. Execution request and response

The renderer-to-local-worker request schema in `contracts/v1/execution-request.schema.json` carries:

- a client-generated `run_id` for idempotent submission;
- routing mode and limits;
- a DAG keyed by task ID, each with prompt, approved stable model key, and parent task IDs;
- the full task graph. Repository context is intentionally excluded from v1 until its selection and privacy rules are agreed.

The local worker's final response schema in `contracts/v1/execution-result.schema.json` carries:

- terminal run status;
- one result per task, including provider/model, output, token usage, and structured failure information;
- optional billing summary, which is authoritative only when returned by the cloud gateway.

The initial contract deliberately does not include arbitrary local file paths or raw repository contents. Repository access and safe patch application will use a separate local-worker contract in Week 2/3.

The local worker schedules the DAG and calls the cloud gateway once per cloud-bound task. The gateway request/response shapes are defined in `contracts/v1/cloud-task-request.schema.json` and `contracts/v1/cloud-task-result.schema.json`; they carry `run_id`, `task_id`, an idempotency key, stable model key, and only the task prompt/context needed by that provider call. This keeps local DAG scheduling separate from cloud provider execution.

The renderer forwards a fresh Clerk JWT to the local worker for a run; the worker forwards it to the gateway in the authorization header, keeps it in memory only, and never logs or persists it. The gateway validates model keys against its approved catalog and derives its own per-task cost estimate from the prompt and server-side model data; client-provided prices or estimates are never trusted. It atomically reserves before a provider call, settles against actual usage afterward, and blocks new cloud tasks if a reservation fails. Independent tasks already in flight may finish; the run then reports partial results and a low-credit pause. If actual cost exceeds the reservation and the gateway cannot collect the difference, it charges no more than the reserved amount and returns an explicit billing warning, matching the existing billing policy.

The request's `idempotency_key` is stable across transport retries of one task attempt. The gateway caches the encrypted task response and billing outcome for up to 24 hours; an intentional rerun uses a new key. Duplicate requests with the same key must return the cached outcome without calling the provider or charging twice. The cache must not retain the request prompt and must be automatically deleted at expiry.

JSON Schema validates shape, not graph semantics. The receiving service must also reject unknown parent IDs, cycles, empty prompts, and results that do not account for each submitted task.

### Compatibility adapter required during migration

The current endpoint remains unchanged while the new contract is introduced. Its request fields map as follows:

| Current `/api/execute` | Contract v1 |
| --- | --- |
| `request_timeout` | `request_timeout_seconds` |
| `allow_fallback` | `allow_simulation_fallback` |
| no `run_id` | Generate once at the client boundary and preserve across submission retries |
| no `schema_version` | Add `schema_version: "1.0"` at the v1 boundary |

The current response uses `cost_deducted`, `estimated_cost`, and `remaining_balance`; the v1 response uses explicit `_usd` names. The adapter must preserve the existing route’s current behavior and translate its billing fields rather than renaming them in place. Legacy `insufficient_funds` should be represented as a blocked/paused run in v1, with `pause_reason: "low_credits"`; the existing route continues returning its legacy status until clients migrate.

## 5. SSE event envelope

`contracts/v1/execution-event.schema.json` defines an event envelope with a monotonically increasing `sequence`, run ID, timestamp, event type, optional task ID, and typed event data.

Initial event types:

- `run.started`
- `task.queued`
- `task.started`
- `task.progress`
- `task.completed`
- `task.failed`
- `run.paused`
- `run.completed`
- `run.failed`

SSE transport format:

```text
id: <sequence>
event: <type>
data: <JSON matching execution-event.schema.json>

```

The sequence is scoped to a run and supports reconnecting with `Last-Event-ID`. `task.completed` includes the generated task text and token/model metadata so the output UI can update from the stream. Event `data` shapes are constrained by event type in the schema. The local worker persists events on-device for 24 hours; after that, reconnect clients load the final snapshot from local run history rather than silently skipping missing events. Events must not contain provider credentials, Clerk tokens, full source repositories, or payment secrets; failure text must be sanitized before emission. Resume and cancellation semantics are not considered frozen by this draft; they require a separate state-transition review before implementation.

## 6. Model catalog

`contracts/v1/model-catalog.schema.json` establishes a single model identity and pricing shape for approved OpenRouter models and locally detected Ollama models.

The first version includes:

- stable DietCode model key and provider-qualified model ID;
- source/provider and whether it is local;
- input/output and optional cached-input/batch prices;
- context window and optional throughput/reliability measurements;
- task capability scores in the range 0.0–1.0;
- observation timestamp and availability.

The current OpenRouter sync only supplies a subset of these fields. Missing capability values must remain `null`/unknown rather than being invented. Routing must not treat unknown prices as free or unknown capability as a measured score.

## 7. Decisions and review status

The user selected these decisions during Week 1 review:

- The renderer creates `run_id` once and reuses it for retries of the same run.
- The local worker schedules the DAG and makes per-task calls to the cloud gateway.
- Repository-context fields are deferred from v1 until selection/privacy rules are defined.
- `task.completed` SSE events include output text and token/model metadata.
- The renderer forwards a short-lived Clerk JWT for each run; the local worker forwards it in-memory without logging or persisting it.
- Cloud credit reservation and settlement happen atomically per task. If credits run out, no new cloud task starts; already-reserved in-flight tasks can finish and the run retains partial results.
- Event envelopes are retained locally for 24 hours and replayed after worker restarts.
- The gateway retains only encrypted task responses and billing/idempotency outcomes for up to 24 hours to recover lost responses; prompts and repository context are not stored in that cache.
- The approved cloud model catalog is the allowlist source; request schemas do not duplicate the list.

Still required before freeze:

1. Partner reviews and approves the ownership boundaries and all six schemas.

The Week 2 implementation must choose the app-private event-store location and verify automatic expiry/purge after 24 hours; that storage implementation detail does not change the v1 message shapes.

The existing business decision remains **0% markup**. The PDF’s proposed markup is not adopted by this contract.

## 8. Week 1 acceptance checklist

- Contract tests use the repository's `unittest` suite and the test-only JSON Schema validator:
  ```powershell
  python -m pip install -r engine/requirements-test.txt
  python -m unittest engine.tests.test_contract_schemas -v
  ```
- [ ] Both contributors have reviewed the current-state map and ownership rules.
- [x] All six request, response, SSE, and model-catalog schemas pass JSON Schema validation and representative payload tests.
- [x] The user-level choices are recorded; remaining implementation decisions are listed above.
- [ ] Contract changes are made in `contracts/v1/` and reviewed before implementation begins.
- [ ] No `.env`, API key, database URL, Clerk secret, or Stripe secret is added to Git.
- [ ] Week 2 work is split into non-overlapping branches with these contracts as the integration boundary.
