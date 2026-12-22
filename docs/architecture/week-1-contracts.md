# Week 1: Architecture and API Contracts

**Status:** Draft for review; not yet frozen
**Contract version:** `1.0.0-draft.1`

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
5. **Local project persistence remains local by default.** Full prompts, source files, diffs, and generated output are not uploaded to Neon. The cloud receives only the task/context required for a cloud request and billing metadata.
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

The request schema in `contracts/v1/execution-request.schema.json` carries:

- a client-generated `run_id` for idempotent submission;
- routing mode and limits;
- a DAG keyed by task ID, each with prompt, approved stable model key, and parent task IDs;
- an optional compact repository context reference or explicitly selected context.

The response schema in `contracts/v1/execution-result.schema.json` carries:

- terminal run status;
- one result per task, including provider/model, output, token usage, and structured failure information;
- optional billing summary, which is authoritative only when returned by the cloud gateway.

The initial contract deliberately does not include arbitrary local file paths or raw repository contents. Repository access and safe patch application will use a separate local-worker contract in Week 2/3.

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

The sequence is scoped to a run and supports reconnecting with `Last-Event-ID`. Events must not contain provider credentials, Clerk tokens, full source repositories, or payment secrets. Resume and cancellation semantics are not considered frozen by this draft; they require a separate state-transition review before implementation.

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

## 7. Decisions still requiring team agreement

Before calling this contract frozen, the two contributors should agree on:

1. Whether `run_id` is created by the renderer or local worker. Draft recommendation: renderer creates it once, and reuses it for retries of the same submission.
2. How the local worker receives a short-lived Clerk session token for cloud calls without storing it.
3. Whether cloud execution is submitted one run at a time or through per-task completion calls coordinated by the local worker.
4. SSE reconnect retention duration and behavior if a client reconnects after events have expired.
5. Whether `paused_low_credits` is a run status or a separate pause reason. Draft recommendation: run status `paused` plus reason `low_credits`.
6. The precise allowlist of stable model keys. The UI currently focuses on Gemini 3.5, while the backend catalog allows several models.
7. The existing business decision remains **0% markup** unless the owner explicitly changes it. The PDF’s proposed markup is not adopted by this contract.

## 8. Week 1 acceptance checklist

- [ ] Both contributors have reviewed the current-state map and ownership rules.
- [ ] Request, response, SSE, and model-catalog schemas parse as valid JSON Schema.
- [ ] The team agrees on the open decisions above or records why a decision is deferred.
- [ ] Contract changes are made in `contracts/v1/` and reviewed before implementation begins.
- [ ] No `.env`, API key, database URL, Clerk secret, or Stripe secret is added to Git.
- [ ] Week 2 work is split into non-overlapping branches with these contracts as the integration boundary.
