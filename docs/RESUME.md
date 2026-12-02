# Resume bullets and interview notes

Replace the `[brackets]` with your own numbers from `eval/results/` before using them. Never claim a number you have
not measured: interviewers ask how you measured it.

## Resume

**Incident Copilot: AI on-call engineer** | Python, LLM agents, Temporal, RAG, Prometheus, Loki, Jaeger, Docker
| [GitHub link] | [demo video link]

- Built an LLM agent that diagnoses production incidents in a 15-container microservice system: ReAct tool use over
  read-only tools (PromQL, Loki logs, Jaeger traces, live Postgres/Redis checks) with a structured, scorable diagnosis.
- Made investigations crash-safe with Temporal: every LLM and tool call is a durable activity, so a killed worker
  resumes without repeating LLM calls; remediation waits for human approval through workflow signals.
- Added hybrid RAG over runbooks and postmortems (BM25 + embeddings, Reciprocal Rank Fusion, citations) and a
  reviewed learning loop that feeds published postmortems back into the knowledge base.
- Built a chaos lab of 8 faults with an answer key, including look-alike failures; the agent identified the exact
  root cause in [X/8] injected incidents ([Y]% with retrieval vs [Z]% without, paired ablation), detecting incidents
  on average [N] s after the fault.
- Generated blameless postmortems where code writes the facts (timeline, measured impact) and the LLM only the prose,
  with a code fact-check that blocks publishing of contradicted claims.
- Ran entirely on free LLM tiers with a provider fallback chain, circuit breaker, rate-limit-aware retries and
  triage that skips short blips.

Short version (one line): *LLM agent on Temporal that diagnoses injected production faults with read-only tools and
hybrid RAG, waits for human approval to fix, and writes fact-checked postmortems; [X/8] correct root causes.*

## Interview questions you should be ready for

**1. Why not just send the logs to an LLM?**
Too much data and the wrong data. A minute of logs is thousands of lines; the context fills up and the model misses
the one line that matters. Tools let the model ask for what it needs, outputs are grouped and capped, and older
results are shortened. It also keeps the agent read-only and auditable: every tool call is logged.

**2. How do you know it works?**
The chaos lab injects 8 faults and records the true cause, which the agent never sees. `eval/run_eval.py` scores the
structured diagnosis (service and category) against it, plus detection time, LLM calls and tokens. The paired ablation
investigates the same incident with and without the knowledge base, which isolates what RAG contributes.

**3. Why Temporal? Wouldn't a queue and retries do?**
An investigation is long-running and stateful: 5-12 LLM calls, then possibly an hour waiting for a human, then
recovery monitoring. Temporal persists the event history, so after a crash the workflow resumes at the next step with
the earlier results replayed, not recomputed. Timers, signals and queries come built in. The cost is determinism:
workflow code cannot read the clock or call the network, which is why every side effect is an activity.

**4. What broke when you changed the workflow code?**
Running workflows replay with the new code; if the sequence of commands changed (for example, adding a triage step
before the first LLM call), replay no longer matches and the workflow gets stuck with a non-determinism error. I hit
this in practice. Options: let workflows finish before deploying, Temporal's patching API, or worker versioning.

**5. How do you stop the agent from doing damage?**
Tools are read-only (the database session is read-only too). The only write action is a narrowly scoped, idempotent
fix, run as a separate activity, and only after an explicit human approval signal. Everything else is a suggestion.

**6. How do you deal with hallucination?**
Structured output with fixed categories; evidence must be cited; the prompt asks for ruled-out hypotheses. For
postmortems, code writes every fact and the LLM only the prose. Even then the LLM once invented a missing alert, so a
code fact-check flags such claims and blocks publishing. Prompt rules are requests, not guarantees.

**7. Explain your RAG design.**
Chunk by Markdown section; BM25 for exact identifiers like `PoolTimeout`; embeddings for meaning; Reciprocal Rank
Fusion to merge without score calibration. The query is built from the cause alerts, not the generic symptoms.
Retrieval happens automatically before the first LLM call because a model skipped the instruction to search; the
search tool stays available for follow-ups. Only reviewed postmortems are added, to avoid poisoning the memory.

**8. How did you handle free-tier rate limits?**
A provider chain over OpenAI-compatible APIs with a circuit breaker; when every provider is cooling down the activity
tells Temporal exactly when to retry (`next_retry_delay`), so retries are not wasted; triage skips incidents that
already recovered, which cut wasted investigations from restart blips.

**9. What was the hardest bug?**
Pick one you can tell well, for example: the postmortem reported a 12% error rate for an incident that peaked at 100%,
because alert descriptions are overwritten on every Alertmanager update. The fix was to keep the first value and to
measure peak impact directly from Prometheus.

**10. What would you do next?**
More fault types and repeated runs for confidence intervals; worker versioning; an LLM-as-judge for postmortem
quality; per-incident cost budgets; authentication and RBAC on the console; Kubernetes deployment.
