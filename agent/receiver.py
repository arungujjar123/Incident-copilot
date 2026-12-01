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
"""
import json
import logging
import os
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from temporalio.client import Client
from temporalio.common import WorkflowIDReusePolicy

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("incident-agent")

DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
DATA_FILE = DATA_DIR / "incidents.json"
TEMPORAL_ADDRESS = os.getenv("TEMPORAL_ADDRESS", "temporal:7233")
AUTO_INVESTIGATE = os.getenv("AUTO_INVESTIGATE", "true") == "true"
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
    return incidents


@app.get("/incidents/{incident_id}/status")
async def incident_status(incident_id: str):
    handle = (await get_temporal()).get_workflow_handle(incident_id)
    return await handle.query("status")


@app.post("/incidents/{incident_id}/{decision}")
async def decide(incident_id: str, decision: str, by: str = "on-call"):
    if decision not in ("approve", "reject"):
        raise HTTPException(404, "use /approve or /reject")
    handle = (await get_temporal()).get_workflow_handle(incident_id)
    await handle.signal("approve", args=[decision, by])  # a SIGNAL: a message into the running workflow
    log.info("%s: human decision %r by %s", incident_id, decision, by)
    return {"incident_id": incident_id, "decision": decision}


@app.post("/alerts")
async def receive_alerts(request: Request):
    payload = await request.json()
    group_key = payload["groupKey"]
    new_incident_id = None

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
                "description": a["annotations"].get("description"),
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
        if new_incident_id and AUTO_INVESTIGATE:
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
