"""
ACTIVITIES: every step that touches the outside world (LLM API, Prometheus, Loki,
the database, files). Temporal records each activity's RESULT in the workflow's
history. After a crash, finished activities are NOT run again: their saved
results are replayed. Unfinished ones are retried.

Activities can be slow, can fail and can be retried. Workflows cannot do any I/O
themselves; they only decide WHICH activity to run next.
"""
import json
import os
import time
import urllib.parse
import urllib.request
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg
from temporalio import activity
from temporalio.exceptions import ApplicationError

from investigator import run_tool, save_record
from postmortem import generate, save_draft
from llm import LLM, AllProvidersFailed

DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", "http://prometheus:9090")
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://shop:shop@postgres:5432/shop")

_llm: LLM | None = None  # one client per worker process, so the circuit breaker remembers failures


@activity.defn
def load_incident(incident_id: str) -> dict:
    return json.loads((DATA_DIR / "incidents.json").read_text())[incident_id]


@activity.defn
def llm_step(messages: list[dict], tools: list[dict]) -> dict:
    """ONE LLM call (with the provider fallback from Step 5 inside)."""
    global _llm
    if _llm is None:
        _llm = LLM()
    activity.logger.info("LLM call (%d messages)", len(messages))
    try:
        return asdict(_llm.chat(messages, tools))
    except AllProvidersFailed as e:
        # Every provider is rate-limited or down. Tell Temporal WHEN to try again: right after the
        # first provider's cooldown ends. Temporal then waits durably (even across restarts),
        # instead of burning its retries while every provider is still cooling down.
        wait_s = max(5.0, min(p.cooldown_until for p in _llm.providers) - time.time() + 1)
        activity.logger.warning("all LLM providers unavailable, retrying in %.0f s", wait_s)
        raise ApplicationError(str(e), type="AllProvidersFailed",
                               next_retry_delay=timedelta(seconds=wait_s)) from e


@activity.defn
def tool_step(name: str, args: dict, window: list[str]) -> str:
    """ONE tool call (read-only)."""
    start, end = (datetime.fromisoformat(t) for t in window)
    result = run_tool(name, args, start, end)
    activity.logger.info("tool %s(%s) -> %d chars", name, json.dumps(args)[:100], len(result))
    return result


@activity.defn
def save_result(incident_id: str, result: dict) -> str:
    """The worker writes its OWN file per incident (the receiver owns incidents.json)."""
    folder = DATA_DIR / "results"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{incident_id}.json").write_text(json.dumps(result, indent=2))
    if result.get("investigation"):
        return str(save_record(result["investigation"]))
    return ""


@activity.defn
def check_health() -> dict:
    """Is the shop healthy again? Same rule as the chaos tool: traffic flows, gateway 5xx < 0.1/s."""
    def value(query: str) -> float:
        url = f"{PROMETHEUS_URL}/api/v1/query?" + urllib.parse.urlencode({"query": query})
        with urllib.request.urlopen(url, timeout=10) as resp:
            result = json.load(resp)["data"]["result"]
        return float(result[0]["value"][1]) if result else 0.0
    rps = value('sum(rate(http_requests_total{job="gateway"}[30s]))')
    errors = value('sum(rate(http_requests_total{job="gateway", status=~"5.."}[30s]))')
    return {"healthy": rps > 1 and errors < 0.1, "requests_per_s": round(rps, 2), "errors_per_s": round(errors, 2),
            "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


@activity.defn
def terminate_blocking_sessions() -> str:
    """REMEDIATION (needs human approval): end database sessions that block others for > 30 s.
    Idempotent: running it twice is harmless (the second run finds nothing to end)."""
    with psycopg.connect(DATABASE_URL, connect_timeout=5, autocommit=True) as conn:
        rows = conn.execute("""
            SELECT pid, application_name, pg_terminate_backend(pid)
            FROM pg_stat_activity
            WHERE pid IN (SELECT unnest(pg_blocking_pids(pid)) FROM pg_stat_activity)
              AND now() - xact_start > interval '30 seconds'""").fetchall()
    if not rows:
        return "No blocking sessions found (nothing to do)."
    return "Terminated: " + ", ".join(f"pid {pid} ({app or 'no app name'})" for pid, app, _ in rows)


@activity.defn
def write_postmortem(incident_id: str, result: dict) -> dict:
    """Step 8: write the postmortem draft (facts by code, prose by the LLM)."""
    incident = load_incident(incident_id)  # fresh copy: includes when Alertmanager resolved it
    markdown, by_llm = generate(incident, result)
    path = save_draft(incident_id, markdown)
    activity.logger.info("postmortem draft written: %s (narrative by LLM: %s)", path, by_llm)
    return {"path": str(path), "narrative_by_llm": by_llm}


ALL_ACTIVITIES = [load_incident, llm_step, tool_step, save_result, check_health, terminate_blocking_sessions,
                  write_postmortem]
