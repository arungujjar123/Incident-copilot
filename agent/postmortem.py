"""
POSTMORTEM WRITER (Step 8): turns a finished incident into a blameless postmortem draft.

Design rule: CODE WRITES THE FACTS, THE LLM WRITES THE PROSE.
  - Timeline, durations, alerts, evidence, decisions: copied from our records by code.
    An LLM must never invent a time or a number in an incident report.
  - Summary, impact, what went well/wrong, action items: written by the LLM, which only
    gets the facts above and is told to use nothing else (grounding).
  - If every LLM provider is down, we still produce a facts-only draft (graceful degradation).

Drafts go to agent/data/postmortems/. A human reviews them and PUBLISHES good ones into
knowledge/postmortems/, where the RAG search (Step 7) finds them next time: the agent learns.

Regenerate a draft by hand:
    docker compose exec incident-worker python postmortem.py --incident inc-20261201-093413
"""
import argparse
import json
import logging
import os
from collections import Counter
from datetime import datetime
from pathlib import Path

from llm import LLM, AllProvidersFailed

log = logging.getLogger("incident-agent.postmortem")
DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))

POSTMORTEM_SCHEMA = {"type": "function", "function": {
    "name": "submit_postmortem",
    "description": "Submit the narrative parts of a blameless postmortem.",
    "parameters": {"type": "object", "properties": {
        "title": {"type": "string", "description": "Short title, e.g. 'Checkout errors from a locked orders table'"},
        "summary": {"type": "string", "description": "3-4 sentences: what happened, impact, cause, how it was fixed."},
        "impact": {"type": "string", "description": "Who/what was affected and for how long, using ONLY the given numbers."},
        "root_cause": {"type": "string", "description": "The technical root cause and how it led to the symptoms."},
        "what_went_well": {"type": "array", "items": {"type": "string"}},
        "what_went_wrong": {"type": "array", "items": {"type": "string"}},
        "action_items": {"type": "array", "items": {"type": "object", "properties": {
            "action": {"type": "string"}, "owner": {"type": "string"},
            "priority": {"type": "string", "enum": ["P1", "P2", "P3"]}},
            "required": ["action", "owner", "priority"]}}},
        "required": ["title", "summary", "impact", "root_cause", "what_went_well", "what_went_wrong", "action_items"]}}}

SYSTEM = """You write BLAMELESS incident postmortems for an SRE team (focus on systems and processes, never on
blaming people). You get the FACTS of one incident as JSON. Use ONLY these facts: do not invent times,
numbers, people or events. If something is unknown, say so. In particular, do NOT claim who fixed the
incident or how (for example "the team redeployed") unless the facts say so: use the "how_recovered" fact.
Call submit_postmortem exactly once."""


def _t(iso: str | None) -> datetime | None:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")) if iso else None


def _minutes(a: datetime | None, b: datetime | None) -> float | None:
    return round((b - a).total_seconds() / 60, 1) if a and b else None


def build_facts(incident: dict, result: dict) -> dict:
    """Collect everything we KNOW about the incident from our own records."""
    alerts = sorted(incident["alerts"].values(), key=lambda a: a["starts_at"])
    tl = result.get("timeline", {})
    inv = result.get("investigation") or {}
    first_alert = _t(alerts[0]["starts_at"]) if alerts else None
    events = [(a["starts_at"], f"Alert {a['name']} started: {a.get('description')}") for a in alerts]
    events += [(incident["opened_at"], "Incident opened; durable investigation workflow started")]
    for key, text in [("investigation_started", "AI investigation started"),
                      ("diagnosed", "AI diagnosis submitted"),
                      ("approval_requested", "Fix proposed, waiting for human approval"),
                      ("decided", "Human decision received"),
                      ("remediated", "Approved fix executed"),
                      ("recovered", "Health checks passing: service recovered")]:
        if tl.get(key):
            events.append((tl[key], text))
    if incident.get("resolved_at"):
        events.append((incident["resolved_at"], "Alertmanager: all alerts resolved"))
    rem, rec = result.get("remediation") or {}, result.get("recovery") or {}
    if rem.get("outcome"):
        how = f"the agent's fix, approved by {rem.get('decided_by')}: {rem['outcome']}"
    elif rec.get("recovered"):
        how = ("recovered WITHOUT any action by the agent: the fix happened outside the agent "
               "(unknown: e.g. a manual rollback, or the cause went away). Not recorded here.")
    else:
        how = "not recovered within the monitoring window"
    events.sort(key=lambda e: _t(e[0]))  # mixed "Z" / "+00:00" formats: sort by real time
    return {
        "incident_id": incident["id"],
        "alerts": [{"name": a["name"], "severity": a.get("severity"), "kind": a.get("kind"),
                    "started": a["starts_at"], "description": a.get("description")} for a in alerts],
        "timeline": [{"time_utc": t, "event": e} for t, e in events],
        "durations_minutes": {
            "alert_to_diagnosis": _minutes(first_alert, _t(tl.get("diagnosed"))),
            "alert_to_recovery": _minutes(first_alert, _t(tl.get("recovered"))),
            "waiting_for_human_approval": _minutes(_t(tl.get("approval_requested")), _t(tl.get("decided"))),
        },
        "diagnosis": inv.get("diagnosis"),
        "investigation": {"llm_calls": inv.get("llm_calls"), "tokens": inv.get("tokens_total"),
                          "providers": sorted({s["provider"] for s in inv.get("steps", [])}),
                          "tools_used": dict(Counter(c["tool"] for s in inv.get("steps", [])
                                                     for c in s["tool_calls"] if c["tool"] != "submit_diagnosis")),
                          "error": inv.get("error")},
        "remediation": result.get("remediation"),
        "recovery": result.get("recovery"),
        "how_recovered": how,
    }


def write_narrative(facts: dict) -> dict | None:
    """One LLM call (with provider fallback) that fills in the prose. None if no LLM is available."""
    llm = LLM()
    messages = [{"role": "system", "content": SYSTEM},
                {"role": "user", "content": "FACTS:\n" + json.dumps(facts, indent=1)}]
    for _ in range(2):  # a model sometimes answers in plain text first; ask once more
        reply = llm.chat(messages, [POSTMORTEM_SCHEMA])
        for call in reply.message.get("tool_calls") or []:
            if call["function"]["name"] == "submit_postmortem":
                try:
                    return json.loads(call["function"]["arguments"])
                except json.JSONDecodeError:
                    pass  # broken JSON: ask again below
        messages += [reply.message, {"role": "user", "content": "Call submit_postmortem now."}]
    return None


def render(facts: dict, story: dict | None) -> str:
    """Markdown with '## ' sections, so the RAG chunker (Step 7) can split it after publishing."""
    d = facts.get("diagnosis") or {}
    s = story or {}
    date = (facts["timeline"][0]["time_utc"][:10]) if facts["timeline"] else ""
    dur = facts["durations_minutes"]
    lines = [f"# Postmortem: {s.get('title') or d.get('summary', 'Incident')[:80]} ({date})", "",
             f"> Status: DRAFT, generated by incident-copilot for {facts['incident_id']}. "
             "Review and correct before publishing.", ""]
    if story is None:
        lines += ["> Narrative sections unavailable (no LLM provider answered). Facts below are complete.", ""]
    lines += ["## Summary", s.get("summary", "-"), "", "## Impact", s.get("impact", "-"), "",
              "## Root cause",
              f"**{d.get('root_cause_service', 'unknown')} / {d.get('root_cause_category', 'unknown')}** "
              f"(AI confidence {d.get('confidence', '-')}). " + s.get("root_cause", d.get("summary", "")), "",
              "## Timeline (UTC)", "| Time | Event |", "|---|---|"]
    lines += [f"| {e['time_utc'][11:19]} | {e['event']} |" for e in facts["timeline"]]
    inv = facts["investigation"]
    lines += ["", "## Detection and diagnosis",
              f"- Alert to diagnosis: {dur['alert_to_diagnosis']} min; alert to recovery: {dur['alert_to_recovery']} min.",
              f"- AI investigation: {inv['llm_calls']} LLM calls, {inv['tokens']} tokens, providers: "
              f"{', '.join(inv['providers']) or '-'}.",
              "- Tools used: " + (", ".join(f"{t} x{n}" for t, n in inv["tools_used"].items()) or "-") + "."]
    one_line = lambda text: " ".join(str(text).split())  # keep each bullet on one line
    lines += [f"- Evidence: {one_line(e)}" for e in d.get("evidence", [])]
    lines += [f"- Ruled out: {r}" for r in d.get("ruled_out", [])]
    lines += [f"- Knowledge used: {r}" for r in d.get("references", [])]
    rem, rec = facts.get("remediation") or {}, facts.get("recovery") or {}
    lines += ["", "## Resolution"]
    if rem:
        lines += [f"- Proposed fix: {rem.get('proposed')}",
                  f"- Human decision: {rem.get('decision')} (by {rem.get('decided_by')}, "
                  f"waited {dur['waiting_for_human_approval']} min)",
                  f"- Outcome: {rem.get('outcome') or 'not executed'}"]
    else:
        lines += ["- Agent action: none (there is no safe automated fix for this category)."]
    lines += [f"- How it recovered: {facts['how_recovered']}",
              f"- Recovered: {rec.get('recovered')} after {rec.get('checks')} health checks.",
              f"- Suggested next step from the AI: {d.get('suggested_fix', '-')}",
              "", "## What went well"] + [f"- {x}" for x in s.get("what_went_well", ["-"])]
    lines += ["", "## What went wrong"] + [f"- {x}" for x in s.get("what_went_wrong", ["-"])]
    lines += ["", "## Action items", "| Priority | Action | Owner |", "|---|---|---|"]
    lines += [f"| {a['priority']} | {a['action']} | {a['owner']} |" for a in s.get("action_items", [])]
    return "\n".join(lines) + "\n"


def generate(incident: dict, result: dict) -> tuple[str, bool]:
    """Returns (markdown, narrative_written_by_llm)."""
    facts = build_facts(incident, result)
    try:
        story = write_narrative(facts)
    except AllProvidersFailed as e:
        log.warning("no LLM for the postmortem narrative (%s); writing facts only", e)
        story = None
    return render(facts, story), story is not None


def save_draft(incident_id: str, markdown: str) -> Path:
    path = DATA_DIR / "postmortems" / f"{incident_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(markdown, encoding="utf-8")
    return path


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = argparse.ArgumentParser()
    parser.add_argument("--incident", required=True)
    args = parser.parse_args()
    incident = json.loads((DATA_DIR / "incidents.json").read_text())[args.incident]
    result = json.loads((DATA_DIR / "results" / f"{args.incident}.json").read_text())
    md, with_llm = generate(incident, result)
    print(md)
    print(f"saved to {save_draft(args.incident, md)} (narrative by LLM: {with_llm})")
