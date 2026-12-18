# Incident Copilot

**An AI on-call engineer.** When production breaks, it reads the alerts, investigates metrics, logs, traces and the
databases with read-only tools, checks the team's runbooks and past postmortems, names the root cause with evidence,
proposes a safe fix and applies it only after a human approves, confirms recovery, and writes the blameless
postmortem. The investigation runs as a durable Temporal workflow, so it survives crashes without repeating LLM calls,
and it is scored against an answer key of injected faults.

![Incident Copilot console](docs/screenshots/console.png)

## What happens during an incident

```mermaid
sequenceDiagram
    participant Shop as Shop (microservices)
    participant Prom as Prometheus + Alertmanager
    participant Rec as incident-agent (receiver + console)
    participant WF as Temporal workflow (incident-worker)
    participant LLM as LLM (Gemini / Groq fallback)
    participant Human as On-call human
    Shop->>Prom: errors, latency, pool exhausted
    Prom->>Rec: webhook: grouped alerts = 1 incident
    Rec->>WF: start workflow (id = incident id)
    WF->>WF: triage: still broken? (skip short blips, save quota)
    WF->>WF: retrieve runbooks + past postmortems (hybrid search)
    loop ReAct, max 12 steps (each step = durable activity)
        WF->>LLM: incident + evidence so far
        LLM-->>WF: call a read-only tool
        WF->>Shop: query metrics / logs / traces / live DB check
    end
    LLM-->>WF: structured diagnosis (service, category, evidence, ruled out, references)
    WF->>Human: proposes a safe fix (e.g. end the blocking DB session)
    Human-->>WF: approve (signal, can wait up to 1 h)
    WF->>Shop: apply the fix, then health checks until recovered
    WF->>WF: postmortem draft (facts by code, prose by LLM, fact-checked)
    Human-->>Rec: review + publish to the knowledge base (the agent learns)
```

## Architecture

```mermaid
flowchart TB
    CH["chaos lab + eval runner (your laptop)"] -. "inject faults" .-> GW
    subgraph shop["1 · Shop: the system under test"]
        direction LR
        LG[loadgen] --> GW[gateway] --> OR[orders] --> PA[payments]
        OR --> PG[(postgres)]
        PA --> RD[(redis)]
    end
    subgraph obs["2 · Observability"]
        direction LR
        PR[Prometheus] --> AM[Alertmanager]
        LK[Loki + Alloy]
        JG[Jaeger]
    end
    subgraph agent["3 · AI agent"]
        direction LR
        RC["incident-agent<br/>receiver + console"] --> TP[(Temporal)]
        TP <--> WK["incident-worker<br/>workflow + activities"]
        WK --> KB[["knowledge base<br/>runbooks + postmortems"]]
        WK --> LLM["LLM fallback chain<br/>Gemini / Groq / Ollama"]
    end
    shop == "metrics · logs · traces" ==> obs
    AM == "webhook" ==> RC
    WK -. "read-only tools" .-> obs
```

More detail and the reasoning behind each decision: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).
A step-by-step walkthrough of the whole project in Hinglish: [docs/PROJECT_HINGLISH.md](docs/PROJECT_HINGLISH.md); the order to read the code in: [docs/STUDY_PLAN.md](docs/STUDY_PLAN.md).

## What makes it more than a chatbot

| Capability | How |
|---|---|
| **Agent with tools** | ReAct loop over 6 read-only tools: service overview, PromQL, grouped log search (Loki), trace trees (Jaeger), live Postgres/Redis checks (including lock holders from `pg_stat_activity`), knowledge search. The diagnosis is structured (a tool schema with fixed categories), so it can be scored. |
| **Durable execution** | Every LLM call and tool call is a Temporal activity. Kill the worker mid-investigation: a new worker replays the history and continues without repeating finished LLM calls. Durable timers and signals let it wait an hour for approval. |
| **Human in the loop** | Only safe, idempotent fixes are automated, and only after an `approve` signal. Everything else is a suggested next step. |
| **RAG** | Runbooks and postmortems chunked by section, BM25 + embeddings merged with Reciprocal Rank Fusion, citations by chunk id. Retrieval runs automatically before the first LLM call (pipeline RAG) and is also a tool (agentic RAG). |
| **Postmortems that do not invent facts** | Code builds the timeline, durations and measured peak impact from records and Prometheus; the LLM writes only the prose from those facts; a code fact-check flags claims that contradict the alert rules, and flagged drafts cannot be published. Reviewed postmortems feed the knowledge base. |
| **Free-tier friendly** | OpenAI-compatible fallback chain (Gemini → Groq → Ollama), circuit breaker, rate-limit-aware retries (`next_retry_delay`), triage that skips short blips, context compaction. |
| **Measured, not claimed** | 8 chaos faults with an answer key, including look-alike pairs (database down vs table lock, service down vs bad deploy). `eval/run_eval.py` scores accuracy, detection time and token cost, with a paired ablation with and without the knowledge base. |

## Results

Run `python eval/run_eval.py` to produce a report in [`eval/results/`](eval/results/); the console's Evaluation tab
shows the latest run. Example single runs observed during development (free tier, Groq `gpt-oss-120b`):

| Fault | Agent's answer | Cost | Notes |
|---|---|---|---|
| Table lock held by a batch job | ✅ `postgres / lock_contention`, confidence 0.97 | 5 LLM calls, ~10k tokens | Detected 50 s after the fault, root cause 2 min 11 s after the fault. Explicitly ruled out "postgres down" because postgres was reachable. |
| `orders` deployed with a typo in `PAYMENTS_URL` | ✅ `orders / bad_config` | 12 LLM calls, ~32k tokens (before automatic runbook retrieval) | Found the typo `payment:8002` in the service's startup log line. |

## Quick start

**Needs:** Docker Desktop, Python 3.11+, and a free API key from [Google AI Studio](https://aistudio.google.com/apikey)
and/or [Groq](https://console.groq.com/keys).

1. Configure the LLM keys: copy `.env.example` to `.env` and put your keys in it (never commit `.env`).
2. Start everything (15 containers):
   ```bash
   docker compose up -d --build
   ```
3. Start the chaos controller in its own terminal (it powers the console's Break buttons):
   ```bash
   python chaos/chaos_server.py
   ```
4. Open **http://localhost:8080**, click **🔒 Database lock** and watch the agent work. Approve its fix when asked,
   then open the postmortem.

Check which models your keys can use with `docker compose exec incident-worker python llm.py`.

| URL | What |
|---|---|
| http://localhost:8080 | Incident Copilot console |
| http://localhost:3000 | Grafana (metrics, logs, traces) |
| http://localhost:8233 | Temporal UI (workflow event history) |
| http://localhost:16686 | Jaeger traces |
| http://localhost:9090/alerts | Prometheus alert rules |

Without the console: `python chaos/chaos.py list`, `python chaos/chaos.py run db_table_lock --duration 300`, and
`python eval/run_eval.py --faults db_table_lock,redis_hang`.

## Project structure

```
services/        the shop: gateway, orders, payments, loadgen (FastAPI, OpenTelemetry, Prometheus metrics)
observability/   Prometheus scrape + alert rules, Alertmanager, Alloy (logs -> Loki), Grafana data sources
agent/
  receiver.py      Alertmanager webhook, incidents, approvals, console APIs
  workflows.py     the durable incident workflow (triage, investigate, approve, recover, postmortem)
  activities.py    every side effect: LLM calls, tool calls, health checks, the approved fix
  investigator.py  the ReAct loop and prompt (shared by the workflow and the evaluation)
  tools.py         the agent's read-only tools
  llm.py           provider fallback chain + circuit breaker
  knowledge.py     chunking, BM25, embeddings, Reciprocal Rank Fusion
  postmortem.py    facts by code, prose by the LLM, fact-check
  static/          the console (plain HTML/CSS/JS)
knowledge/       runbooks and reviewed postmortems (the agent's memory)
chaos/           8 faults with an answer key; chaos_server.py for the console's buttons
eval/            run_eval.py and results/
docs/            architecture, demo script, resume and interview notes
```

## Engineering lessons (bugs found by testing)

- A metrics line placed after a `raise` meant gateway errors were never counted.
- Log shipping missed the startup logs of short-lived redeployed containers until container discovery ran every 5 s, and those logs are the main clue for bad deploys.
- The same fault looks different per environment (Windows Docker Desktop turns a stopped container into timeouts, not connection errors), so the agent must follow evidence rather than memorized patterns.
- Prompt rules are requests, not guarantees: the model skipped "search the runbooks" (fixed with automatic retrieval) and claimed an alert was missing that had in fact fired (fixed with a code fact-check).
- Changing workflow code breaks replay of running workflows (non-determinism), so the status API falls back to the Temporal server's view.
- Alert texts are snapshots: the first postmortems reported the error rate at the end of the incident instead of the peak, so impact is now measured from Prometheus.
- Short "aftershock" incidents during recovery used up the free LLM quota, so triage now skips incidents that are already healthy.

## Limitations

A single-machine Docker Compose demo, a small synthetic system, one automated remediation type, and free-tier LLMs
whose quotas limit how many evaluation runs fit in a day. Production use would need authentication on the console,
Temporal with a real database, worker versioning for safe upgrades, and many more runbooks and fault types.
