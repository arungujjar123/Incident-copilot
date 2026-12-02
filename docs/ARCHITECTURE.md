# Architecture and design decisions

This document explains how Incident Copilot is built and, more importantly, why each choice was made.
The README has the overview and quick start.

## 1. The system under test

A small online shop, written for this project so every failure mode is understood:

| Service | Role | What can break |
|---|---|---|
| `gateway` | Public API, calls `orders` (3 s timeout) | Timeout misconfigured after a deploy |
| `orders` | Saves orders in Postgres through a 5-connection pool (2 s wait), then calls `payments` (2 s timeout) | Pool exhaustion, wrong `PAYMENTS_URL` after a deploy |
| `payments` | Calls an external "bank" (20-80 ms), uses Redis for idempotency (1 s timeout) | Redis down or frozen, slow bank |
| `postgres`, `redis` | Infrastructure | Stopped, frozen, a table lock held by a batch job |
| `loadgen` | 5 checkouts per second | Gives a steady baseline, so a change is visible |

Every service logs structured JSON (with `trace_id`), exposes Prometheus metrics (requests, latency histogram,
dependency errors by type, pool gauges) and sends OpenTelemetry traces. Every service logs its configuration in a
"service started" line, because after a bad deploy that line is the clue.

## 2. Observability and alerting

- **Metrics:** Prometheus scrapes every 5 s. **Logs:** Alloy discovers containers through the Docker socket every 5 s
  and ships them to Loki (5 s, not the 1 min default: a short-lived redeployed container was being missed).
  **Traces:** OTLP to Jaeger.
- **Alert rules** are split into symptom alerts (what users feel: error rate, latency) and cause alerts (a
  dependency failing, a service down, the pool exhausted). Each has a `for:` duration to avoid noise; `ServiceDown`
  needs 1 min, so a normal restart does not page anyone.
- **Alertmanager** groups all alerts into one incident (`group_by: []`), so the agent investigates once per problem,
  not once per alert.

## 3. The receiver (`agent/receiver.py`)

The webhook turns alert groups into incidents: it deduplicates by alert fingerprint, ignores stale resolved alerts
from a previous group, keeps each alert's first description (the value when it fired), closes stale incidents, and
opens a new incident when alerts start after the previous incident's workflow has finished. It starts one Temporal
workflow per incident, with **workflow id = incident id**, so a duplicate webhook can never start a second
investigation. It also serves the console and its small JSON APIs.

## 4. The durable workflow (`agent/workflows.py`)

```mermaid
stateDiagram-v2
    [*] --> Collecting: incident opened
    Collecting --> Triage: durable timer (20 s)
    Triage --> Done: shop already healthy (short blip, no LLM quota spent)
    Triage --> Investigating: still broken
    Investigating --> WaitingForApproval: diagnosis has a safe automated fix
    Investigating --> MonitoringRecovery: no safe fix (suggested next step only)
    WaitingForApproval --> Remediating: approve signal
    WaitingForApproval --> MonitoringRecovery: reject signal or 1 h timeout
    Remediating --> MonitoringRecovery
    MonitoringRecovery --> WritingPostmortem: 2 healthy checks in a row (or 20 min)
    WritingPostmortem --> Done
```

**Why Temporal.** An investigation makes 5-12 LLM calls and may wait an hour for a human. Without durable execution
a crash loses that work and repeats paid or rate-limited calls. Temporal records every event; after a crash a new
worker replays the history with the saved results and continues from the next step.

**Workflow vs activity.** Workflow code must be deterministic (no clock, no network, no randomness), so every side
effect is an activity: each LLM call (`llm_step`), each tool call (`tool_step`), health checks, the approved fix, file
writes and the postmortem. The ReAct loop (`run_investigation_loop`) is written once and takes two functions,
`call_llm` and `call_tool`: the workflow passes functions that run activities, the evaluation passes direct calls.

**Two levels of resilience for LLM calls.** Inside one activity, `llm.py` falls back across providers and uses a
circuit breaker. If every provider is rate-limited, the activity raises an error with `next_retry_delay` set to when
the first provider's cooldown ends, so Temporal waits exactly that long (durably) instead of using up its retries.

**Human in the loop.** The workflow only automates fixes that are safe and idempotent (today: ending database sessions
that block others for more than 30 s). It waits for an `approve`/`reject` signal with a durable 1 h timeout. A
`progress` query exposes the agent's live steps to the console.

**Versioning.** Changing workflow code changes how running workflows replay. The project handles this pragmatically
(finish or terminate running workflows before upgrading; the status API falls back to the server's view). Production
would use Temporal's patching / worker versioning.

## 5. The agent (`agent/investigator.py`, `agent/tools.py`)

- **ReAct loop**, at most 12 LLM calls. The final answer is a `submit_diagnosis` tool call with a fixed schema:
  service, category (8 fixed values), summary, evidence, ruled-out hypotheses, confidence, suggested fix, references.
  Fixed values make it scorable.
- **Read-only tools with small outputs.** Logs are grouped ("x150 database insert failed (PoolTimeout)"), metrics are
  sampled, traces are shown as compact span trees, and every result is capped. The Postgres check uses a read-only
  session. All tools look at a time window fixed by code, not by the model.
- **The prompt teaches reasoning, not answers.** It describes the architecture and general SRE heuristics (failures
  propagate upstream; PoolTimeout can mean down, locked or too small; a connection error can mean the callee is down
  or the caller is misconfigured; check startup config after a restart), never the list of injected faults.
- **Context management:** older tool results are shortened to save tokens on free tiers.

## 6. Knowledge and RAG (`agent/knowledge.py`, `knowledge/`)

- Runbooks and postmortems are Markdown, chunked by `##` section (timeline tables are skipped: they repeat alert text
  word for word and outranked useful sections).
- **Hybrid search:** BM25 (exact terms such as `PoolTimeout`) and embeddings (meaning), merged with Reciprocal Rank
  Fusion. Embeddings are cached by content hash; without an embedding API the search falls back to BM25.
- **Pipeline + agentic RAG:** the investigator always retrieves once with the cause alerts as the query before the
  first LLM call (a model skipped the "search first" instruction in a live run); the `search_knowledge` tool remains
  for follow-up searches.
- **Learning loop:** only human-reviewed postmortems are published into `knowledge/postmortems/`, so one wrong
  diagnosis cannot poison future investigations.

## 7. Postmortems (`agent/postmortem.py`)

Facts by code, prose by the LLM:

| Part | Written by |
|---|---|
| Timeline (alerts, triggering restart, first error, workflow stages) | Code, from records and the agent's raw log results |
| Durations, detection lag, measured peak impact (error %, p95, failed requests) | Code + Prometheus |
| How it recovered (agent fix vs outside action) | Code |
| Summary, impact text, root cause text, what went well/wrong, action items | LLM, given only the facts |
| Fact-check of claims about alerts | Code: flags "add an alert" / "no alert existed" sentences that an existing rule covers |

A draft with review flags cannot be published until a human fixes it.

## 8. Chaos and evaluation (`chaos/`, `eval/`)

| Fault | True cause | Look-alike of |
|---|---|---|
| `postgres_down` | postgres / dependency_down | `db_table_lock` (both: PoolTimeout, pool empty) |
| `db_table_lock` | postgres / lock_contention | `postgres_down` |
| `redis_down` | redis / dependency_down | `redis_hang` (ConnectionError vs TimeoutError) |
| `redis_hang` | redis / dependency_unresponsive | `redis_down` |
| `payments_down` | payments / service_down | `bad_config_deploy` (both: orders cannot reach payments) |
| `bad_config_deploy` | orders / bad_config | `payments_down` |
| `gateway_timeout_misconfig` | gateway / bad_config | a genuinely slow `orders` |
| `slow_bank_api` | payments / external_dependency_latency | a timeout misconfiguration |

Every injection writes the true cause to `chaos/ground_truth/incidents.jsonl`, which the agent never sees.
`eval/run_eval.py` injects each fault, waits for the incident (correcting for clock skew between the laptop and the
containers), investigates the same incident with and without the knowledge base (a paired ablation, with the normal
workflow paused so incidents are not investigated twice), heals the shop, and scores service and category.

## 9. LLM providers (`agent/llm.py`)

Gemini, Groq, OpenRouter and Ollama all accept the OpenAI chat format, so one client talks to all of them; only the
base URL, key and model change. Provider quirks are handled per call (Gemini's thought signatures on tool calls,
fields other providers reject). The order is configurable in `.env` (`LLM_PROVIDERS=gemini,groq`).
