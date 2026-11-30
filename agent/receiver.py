"""
INCIDENT RECEIVER: the agent's "ears".

Alertmanager calls POST /alerts (a "webhook") whenever an incident starts,
changes, or is resolved. A NEW incident starts an AI investigation in the
background (Step 5). In Step 6 this becomes the entry point of the durable
(Temporal) workflow.
"""
import asyncio
import json
import logging
import os
import threading
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Request

from investigator import format_diagnosis, investigate, save_record, window_for

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("incident-agent")

DATA_FILE = Path(os.getenv("DATA_DIR", "/data")) / "incidents.json"
_lock = threading.Lock()  # two webhook calls must not write the file at the same time

AUTO_INVESTIGATE = os.getenv("AUTO_INVESTIGATE", "true") == "true"
INVESTIGATE_DELAY_S = int(os.getenv("INVESTIGATE_DELAY_S", "20"))
_running: set[asyncio.Task] = set()  # keep references so running tasks are not garbage-collected

app = FastAPI(title="incident-agent")


def load() -> dict:
    return json.loads(DATA_FILE.read_text()) if DATA_FILE.exists() else {}


def save(incidents: dict) -> None:
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = DATA_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(incidents, indent=2))
    tmp.replace(DATA_FILE)  # atomic: a crash never leaves a half-written file


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/incidents")
async def list_incidents():
    return list(load().values())


@app.post("/alerts")
async def receive_alerts(request: Request):
    payload = await request.json()
    group_key = payload["groupKey"]

    with _lock:
        incidents = load()
        # Is there already an OPEN incident for this alert group? (deduplication)
        incident = next((i for i in incidents.values()
                         if i["group_key"] == group_key and i["status"] == "open"), None)

        if incident is None:
            if not any(a["status"] == "firing" for a in payload["alerts"]):
                return {"ignored": "nothing firing and no open incident"}
            incident_id = "inc-" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            incident = {"id": incident_id, "group_key": group_key, "status": "open",
                        "opened_at": now(), "resolved_at": None, "alerts": {}}
            incidents[incident_id] = incident
            log.info("NEW INCIDENT %s", incident_id)
            if AUTO_INVESTIGATE:
                task = asyncio.create_task(run_investigation(incident_id))
                _running.add(task)
                task.add_done_callback(_running.discard)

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

        if payload["status"] == "resolved":
            incident["status"] = "resolved"
            incident["resolved_at"] = now()
            log.info("INCIDENT %s RESOLVED", incident["id"])

        save(incidents)
    return {"incident_id": incident["id"], "status": incident["status"]}


async def run_investigation(incident_id: str) -> None:
    """Runs in the background, so the webhook can answer Alertmanager immediately.
    NOTE: this is NOT durable. If this container restarts mid-investigation, the work is lost.
    Step 6 fixes exactly that with Temporal."""
    await asyncio.sleep(INVESTIGATE_DELAY_S)  # let related alerts and evidence arrive first
    incident = load()[incident_id]
    start, end = window_for(incident)
    log.info("INVESTIGATING %s (window %s-%s UTC)", incident_id, f"{start:%H:%M:%S}", f"{end:%H:%M:%S}")
    try:
        # investigate() is normal blocking code, so run it in a worker thread.
        record = await asyncio.to_thread(investigate, incident, start, end)
    except Exception as e:  # noqa: BLE001
        log.exception("investigation of %s crashed", incident_id)
        record = {"incident_id": incident_id, "diagnosis": None, "error": f"{type(e).__name__}: {e}"}
    path = save_record(record) if "steps" in record else None
    with _lock:
        incidents = load()
        incidents[incident_id]["diagnosis"] = record.get("diagnosis")
        incidents[incident_id]["investigation_error"] = record.get("error")
        incidents[incident_id]["investigation_file"] = str(path) if path else None
        save(incidents)
    log.info("DIAGNOSIS for %s:\n%s", incident_id,
             format_diagnosis(record) if "steps" in record else record["error"])