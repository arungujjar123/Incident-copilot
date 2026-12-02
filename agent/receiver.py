"""
INCIDENT RECEIVER: the agent's "ears".

Alertmanager calls POST /alerts (a "webhook") whenever an incident starts,
changes, or is resolved. Since Step 6 the receiver does NOT investigate itself:
it starts a durable Temporal workflow (see workflows.py) and forwards events to it.

    POST /alerts                     <- Alertmanager webhook
    GET  /incidents                  <- all incidents + their results
    GET  /incidents/{id}/status      <- what the workflow is doing right now
    POST /incidents/{id}/approve     <- human approves the proposed fix
    POST /incidents/{id}/reject      <- human rejects it
    GET  /incidents/{id}/postmortem          <- read the postmortem draft (Step 8)
    POST /incidents/{id}/postmortem/publish  <- human reviewed it: add it to the knowledge base
    GET  /                           <- the Incident Copilot console (UI, Step 9)
    GET  /api/...                    <- small JSON APIs used by the UI
"""
import json
import logging
import os
import re
import threading
import urllib.parse
import urllib.request
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from temporalio.client import Client
from temporalio.common import WorkflowIDReusePolicy

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("incident-agent")

DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
DATA_FILE = DATA_DIR / "incidents.json"
KNOWLEDGE_DIR = Path(os.getenv("KNOWLEDGE_DIR", "/knowledge"))
TEMPORAL_ADDRESS = os.getenv("TEMPORAL_ADDRESS", "temporal:7233")
AUTO_INVESTIGATE = os.getenv("AUTO_INVESTIGATE", "true") == "true"   # default; can be paused at runtime
SETTINGS_FILE = DATA_DIR / "settings.json"


def auto_investigate() -> bool:
    """Start a workflow for each new incident? The evaluation (Step 10) pauses this while it runs,
    so the same incident is not investigated twice (free-tier LLM quota is limited)."""
    try:
        return json.loads(SETTINGS_FILE.read_text()).get("auto_investigate", AUTO_INVESTIGATE)
    except (OSError, ValueError):
        return AUTO_INVESTIGATE
STALE_AFTER = timedelta(minutes=30)  # an "open" incident with no news for 30 min is closed as stale
_lock = threading.Lock()             # two webhook calls must not write the file at the same time
temporal: Client | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global temporal
    try:
        temporal = await Client.connect(TEMPORAL_ADDRESS)
        log.info("connected to Temporal at %s", TEMPORAL_ADDRESS)
    except Exception as e:  # noqa: BLE001  keep receiving alerts even if Temporal is down
        log.error("cannot connect to Temporal (%s); will retry on the next incident", e)
    yield


app = FastAPI(title="incident-agent", lifespan=lifespan)


def load() -> dict:
    return json.loads(DATA_FILE.read_text()) if DATA_FILE.exists() else {}


def save(incidents: dict) -> None:
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = DATA_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(incidents, indent=2))
    tmp.replace(DATA_FILE)  # atomic: a crash never leaves a half-written file


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def is_stale(incident: dict) -> bool:
    last = datetime.fromisoformat(incident.get("updated_at", incident["opened_at"]).replace("Z", "+00:00"))
    return datetime.now(timezone.utc) - last > STALE_AFTER


async def get_temporal() -> Client:
    global temporal
    if temporal is None:
        temporal = await Client.connect(TEMPORAL_ADDRESS)
    return temporal


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/incidents")
async def list_incidents():
    incidents = list(load().values())
    for inc in incidents:  # attach what the worker produced (diagnosis, remediation, recovery)
        result_file = DATA_DIR / "results" / f"{inc['id']}.json"
        if result_file.exists():
            result = json.loads(result_file.read_text())
            inc["diagnosis"] = (result.get("investigation") or {}).get("diagnosis")
            inc["remediation"] = result.get("remediation")
            inc["recovery"] = result.get("recovery")
            inc["postmortem"] = result.get("postmortem")
            inc["triage"] = result.get("triage")
    return incidents


@app.get("/incidents/{incident_id}/postmortem", response_class=PlainTextResponse)
async def read_postmortem(incident_id: str):
    path = DATA_DIR / "postmortems" / f"{incident_id}.md"
    if not path.exists():
        raise HTTPException(404, "no postmortem draft yet (it is written after the incident recovers)")
    return path.read_text(encoding="utf-8")


@app.post("/incidents/{incident_id}/postmortem/publish")
async def publish_postmortem(incident_id: str, by: str = "on-call", force: bool = False):
    """Only REVIEWED postmortems enter the knowledge base. If the agent learned from its own
    unchecked drafts, one wrong diagnosis could mislead every future investigation."""
    draft = DATA_DIR / "postmortems" / f"{incident_id}.md"
    if not draft.exists():
        raise HTTPException(404, "no postmortem draft for this incident")
    text = draft.read_text(encoding="utf-8")
    flagged = [line for line in text.splitlines() if "⚠️ Review:" in line]
    if flagged and not force:
        # The code fact-check found claims that contradict our records. A human must fix them first.
        raise HTTPException(409, {"error": "the draft still has review flags: edit the file, fix or delete "
                                           "these lines, then publish again (or add ?force=true)",
                                  "file": f"agent/data/postmortems/{incident_id}.md", "flagged_lines": flagged})
    lines = [f"> Status: PUBLISHED, reviewed by {by}." if line.startswith("> Status: DRAFT") else line
             for line in text.splitlines()]
    target = KNOWLEDGE_DIR / "postmortems" / f"{incident_id.removeprefix('inc-')[:8]}-{incident_id}.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    log.info("%s: postmortem published to the knowledge base by %s (%s)", incident_id, by, target.name)
    return {"published": f"knowledge/postmortems/{target.name}"}


@app.get("/incidents/{incident_id}/status")
async def incident_status(incident_id: str):
    handle = (await get_temporal()).get_workflow_handle(incident_id)
    try:
        return await handle.query("status", rpc_timeout=timedelta(seconds=5))  # don't hang if no worker answers
    except Exception as e:  # noqa: BLE001
        # A query makes a worker REPLAY the workflow with the CURRENT code. That fails when no worker is
        # running, or when the workflow code changed after this workflow ran (non-determinism).
        # The Temporal server still knows the overall status without any replay.
        desc = await handle.describe()
        return {"workflow_status": desc.status.name if desc.status else "UNKNOWN",
                "note": f"live query unavailable ({type(e).__name__}); showing the Temporal server's status"}


@app.post("/incidents/{incident_id}/{decision}")
async def decide(incident_id: str, decision: str, by: str = "on-call"):
    if decision not in ("approve", "reject"):
        raise HTTPException(404, "use /approve or /reject")
    handle = (await get_temporal()).get_workflow_handle(incident_id)
    await handle.signal("approve", args=[decision, by])  # a SIGNAL: a message into the running workflow
    log.info("%s: human decision %r by %s", incident_id, decision, by)
    return {"incident_id": incident_id, "decision": decision}


def parse_time(value: str) -> datetime:
    """Alertmanager times like 2026-12-01T17:52:28.727906545Z (Python accepts at most 6 decimals)."""
    value = re.sub(r"(\.\d{6})\d+", r"\1", value).replace("Z", "+00:00")
    return datetime.fromisoformat(value)


async def workflow_closed_at(incident_id: str) -> datetime | None:
    """When the incident's workflow finished (None while it is still running, or if unknown)."""
    try:
        return (await (await get_temporal()).get_workflow_handle(incident_id).describe()).close_time
    except Exception:  # noqa: BLE001
        return None


@app.post("/alerts")
async def receive_alerts(request: Request):
    payload = await request.json()
    group_key = payload["groupKey"]
    new_incident_id = None

    # An incident stays "open" here until Alertmanager says resolved (1-2 min later), but its workflow
    # may already be DONE (e.g. triage skipped a short blip). Alerts that started AFTER the workflow
    # finished are a NEW problem: close the old incident so a new one (and a new workflow) starts.
    open_now = next((i for i in load().values() if i["group_key"] == group_key and i["status"] == "open"), None)
    if open_now and auto_investigate():
        closed_at = await workflow_closed_at(open_now["id"])
        if closed_at and any(a["status"] == "firing" and
                             parse_time(a["startsAt"]) > closed_at
                             for a in payload["alerts"]):
            with _lock:
                incidents = load()
                incidents[open_now["id"]]["status"] = "closed_workflow_done"
                save(incidents)
            log.info("INCIDENT %s closed (its workflow already finished); new alerts start a new incident",
                     open_now["id"])

    with _lock:
        incidents = load()
        # Is there already an OPEN incident for this alert group? (deduplication)
        incident = next((i for i in incidents.values()
                         if i["group_key"] == group_key and i["status"] == "open"), None)
        if incident is not None and is_stale(incident):
            incident["status"] = "closed_stale"   # e.g. containers were stopped before it resolved
            log.info("INCIDENT %s closed as stale", incident["id"])
            incident = None

        if incident is None:
            if not any(a["status"] == "firing" for a in payload["alerts"]):
                save(incidents)
                return {"ignored": "nothing firing and no open incident"}
            incident_id = "inc-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            incident = {"id": incident_id, "group_key": group_key, "status": "open",
                        "opened_at": now(), "resolved_at": None, "alerts": {}}
            if not auto_investigate():
                incident["investigation_mode"] = "evaluation"  # paused: eval/run_eval.py investigates it
            incidents[incident_id] = incident
            new_incident_id = incident_id
            log.info("NEW INCIDENT %s", incident_id)

        # Merge alerts by fingerprint (a stable id Alertmanager gives each alert).
        for a in payload["alerts"]:
            known = incident["alerts"].get(a["fingerprint"])
            # Alertmanager keeps sending recently RESOLVED alerts from earlier incidents for a
            # while. If we never saw an alert firing in THIS incident, it is old news: skip it.
            if a["status"] == "resolved" and known is None:
                continue
            incident["alerts"][a["fingerprint"]] = {
                "name": a["labels"]["alertname"],
                "status": a["status"],
                "severity": a["labels"].get("severity"),
                "kind": a["labels"].get("kind"),
                "labels": a["labels"],
                "summary": a["annotations"].get("summary"),
                "description": a["annotations"].get("description"),   # latest value (changes over time)
                # The value when the alert FIRST fired. Later updates show smaller numbers while it recovers.
                "first_description": (known or {}).get("first_description") or a["annotations"].get("description"),
                "starts_at": a["startsAt"],
            }
            if known is None or known["status"] != a["status"]:
                log.info("  %-9s %-22s %s", a["status"].upper(), a["labels"]["alertname"],
                         a["annotations"].get("description", ""))

        incident["updated_at"] = now()
        resolved_now = payload["status"] == "resolved"
        if resolved_now:
            incident["status"] = "resolved"
            incident["resolved_at"] = now()
            log.info("INCIDENT %s RESOLVED", incident["id"])
        save(incidents)

    # Talk to Temporal OUTSIDE the file lock (network calls can be slow).
    try:
        client = await get_temporal()
        if new_incident_id and auto_investigate():
            # Workflow ID = incident ID. Temporal refuses a second workflow with the same ID,
            # so a duplicate webhook can never start a second investigation (deduplication).
            await client.start_workflow("IncidentWorkflow", new_incident_id, id=new_incident_id,
                                        task_queue="incidents",
                                        id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE)
            log.info("started durable workflow %s (open http://localhost:8233 to watch it)", new_incident_id)
        elif resolved_now:
            await client.get_workflow_handle(incident["id"]).signal("alerts_resolved")
    except Exception as e:  # noqa: BLE001  the incident is saved either way
        log.error("Temporal call failed for %s: %s", incident["id"], e)
    return {"incident_id": incident["id"], "status": incident["status"]}


# ================================================================ UI (Step 9)
# One page (agent/static/) that shows everything: shop health, incidents, the agent's live steps,
# the diagnosis, the approve button, recovery and the postmortem. These APIs feed it.
STATIC_DIR = Path(__file__).parent / "static"
PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", "http://prometheus:9090")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", include_in_schema=False)
async def ui():
    return FileResponse(STATIC_DIR / "index.html")


def _prom(path: str, params: dict) -> list:
    url = f"{PROMETHEUS_URL}{path}?{urllib.parse.urlencode(params)}"
    with urllib.request.urlopen(url, timeout=5) as resp:
        return json.load(resp)["data"]["result"]


def _value(query: str) -> float | None:
    result = _prom("/api/v1/query", {"query": query})
    v = float(result[0]["value"][1]) if result else None
    return v if v is None or v == v else None  # drop NaN


@app.get("/api/health")
def api_health():
    """Live shop health (a normal `def`: FastAPI runs it in a thread, so blocking calls are fine)."""
    services = []
    for svc in ("gateway", "orders", "payments"):
        rps = _value(f'sum(rate(http_requests_total{{job="{svc}"}}[30s]))') or 0.0
        err = _value(f'sum(rate(http_requests_total{{job="{svc}",status=~"5.."}}[30s]))') or 0.0
        p95 = _value(f'histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{{job="{svc}"}}[1m])))')
        services.append({"name": svc, "up": (_value(f'up{{job="{svc}"}}') or 0) >= 1, "rps": round(rps, 2),
                         "error_pct": round(100 * err / rps, 1) if rps else 0.0,
                         "p95_s": round(p95, 3) if p95 is not None else None})
    gw = services[0]
    return {"healthy": gw["up"] and gw["rps"] > 1 and gw["error_pct"] * gw["rps"] / 100 < 0.1,
            "services": services,
            "db_pool_free": _value("db_pool_available_connections"),
            "db_pool_waiting": _value("db_pool_requests_waiting")}


@app.get("/api/health/history")
def api_health_history(minutes: int = 15):
    """Gateway error % and request rate over the last minutes, for the small chart."""
    end = datetime.now(timezone.utc).timestamp()
    params = {"start": end - 60 * min(minutes, 60), "end": end, "step": 15}
    errors = _prom("/api/v1/query_range", {**params, "query": 'sum(rate(http_requests_total{job="gateway",status=~"5.."}[1m]))'})
    total = _prom("/api/v1/query_range", {**params, "query": 'sum(rate(http_requests_total{job="gateway"}[1m]))'})
    err_by_t = {t: float(v) for t, v in (errors[0]["values"] if errors else [])}
    points = [{"t": t, "rps": round(float(v), 2),
               "error_pct": round(100 * err_by_t.get(t, 0.0) / float(v), 1) if float(v) else 0.0}
              for t, v in (total[0]["values"] if total else [])]
    return {"points": points}


def _steps_from_record(record: dict | None) -> list[dict]:
    """The agent's steps of a FINISHED investigation (from its saved record)."""
    if not record:
        return []
    steps = []
    if record.get("knowledge_prefetch"):
        steps.append({"step": 0, "provider": "auto", "tool": "search_knowledge",
                      "args": {"query": record["knowledge_prefetch"]["query"]},
                      "result": record["knowledge_prefetch"]["result"][:1500]})
    for s in record.get("steps", []):
        for c in s["tool_calls"]:
            steps.append({"step": s["step"], "provider": s["provider"], "tool": c["tool"],
                          "args": c["args"], "result": str(c["result"])[:1500]})
    return steps


@app.get("/api/incidents/{incident_id}")
async def api_incident(incident_id: str):
    """Everything about one incident in one call: alerts, live stage and agent steps, results."""
    incident = load().get(incident_id)
    if incident is None:
        raise HTTPException(404, "unknown incident")
    result_file = DATA_DIR / "results" / f"{incident_id}.json"
    result = json.loads(result_file.read_text()) if result_file.exists() else None
    live, workflow_status = None, None
    try:
        handle = (await get_temporal()).get_workflow_handle(incident_id)
        desc = await handle.describe()
        workflow_status = desc.status.name if desc.status else None
        if workflow_status == "RUNNING":  # ask the running workflow for its live progress
            live = await handle.query("progress", rpc_timeout=timedelta(seconds=3))
    except Exception:  # noqa: BLE001  no workflow, no worker, or Temporal down: show what we have
        pass
    if live:
        stage = live["stage"]
    elif workflow_status == "COMPLETED":
        stage = "skipped_transient" if (result or {}).get("triage", {}).get("investigated") is False else "done"
    else:
        stage = (workflow_status or "unknown").lower()
    return {"incident": incident, "result": result, "workflow_status": workflow_status, "stage": stage,
            "llm_calls_started": live["step"] if live else None,
            "steps": live["steps"] if live else _steps_from_record((result or {}).get("investigation")),
            "postmortem_draft": (DATA_DIR / "postmortems" / f"{incident_id}.md").exists()}


@app.get("/api/knowledge/search")
def api_knowledge_search(q: str, limit: int = 5):
    from knowledge import get_kb  # imported here: only the knowledge page needs it
    results = get_kb().search(q, max(1, min(limit, 10)))
    return {"query": q, "vector_search": get_kb().vectors is not None,
            "results": [{k: r[k] for k in ("id", "kind", "title", "text", "score", "ranks")} for r in results]}


# ================================================================ evaluation (Step 10)
# eval/run_eval.py (on your laptop) breaks the shop, then calls these APIs to investigate the incident
# twice (with and without the knowledge base) and to pause the normal workflow while it measures.
EVAL_DIR = DATA_DIR / "eval"


@app.get("/api/time")
async def api_time():
    """This container's clock. The evaluation compares it with your laptop's clock (they can differ)."""
    return {"now": datetime.now(timezone.utc).isoformat()}


@app.post("/api/settings")
async def api_settings(request: Request):
    body = await request.json()
    current = json.loads(SETTINGS_FILE.read_text()) if SETTINGS_FILE.exists() else {}
    if "auto_investigate" in body:
        current["auto_investigate"] = bool(body["auto_investigate"])
    SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps(current))
    log.info("settings changed: %s", current)
    return current


@app.post("/api/incidents/{incident_id}/close")
async def api_close_incident(incident_id: str):
    """Close an incident by hand (the evaluation uses it so a leftover incident cannot swallow new alerts)."""
    with _lock:
        incidents = load()
        if incident_id not in incidents:
            raise HTTPException(404, "unknown incident")
        incidents[incident_id]["status"] = "closed_manually"
        save(incidents)
    return {"incident_id": incident_id, "status": "closed_manually"}


@app.post("/api/eval/investigate")
def api_eval_investigate(incident_id: str, use_knowledge: bool = True):
    """Run ONE non-durable investigation of a live incident (a normal `def`: runs in a worker thread)."""
    from investigator import investigate, save_record, window_for
    incident = load().get(incident_id)
    if incident is None:
        raise HTTPException(404, "unknown incident")
    start, end = window_for(incident)
    record = investigate(incident, start, end, use_knowledge=use_knowledge)
    path = save_record(record)
    return {"incident_id": incident_id, "use_knowledge": use_knowledge, "diagnosis": record.get("diagnosis"),
            "error": record.get("error"), "llm_calls": record.get("llm_calls"),
            "tokens": record.get("tokens_total"), "seconds": record.get("seconds"),
            "providers": sorted({s["provider"] for s in record.get("steps", [])}), "trace_file": str(path)}


@app.get("/api/eval/latest")
async def api_eval_latest():
    files = sorted(EVAL_DIR.glob("*-summary.json")) if EVAL_DIR.exists() else []
    if not files:
        raise HTTPException(404, "no evaluation yet: run python eval/run_eval.py")
    return json.loads(files[-1].read_text())
