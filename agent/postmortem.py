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
import re
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

from llm import LLM, AllProvidersFailed

log = logging.getLogger("incident-agent.postmortem")
DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", "http://prometheus:9090")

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
numbers, people or events. If something is unknown, say so. Rules:
- RECOVERY: describe how the incident ended ONLY with the "how_recovered" fact, the same way in every
  section. If it says the fix happened outside the agent, do NOT write "recovered automatically",
  "self-healed" or "without manual intervention": the cause of recovery is unknown, say that.
- IMPACT: use "durations_minutes.impact" and "impact_started_utc" for how long users were affected
  (impact can start before the first alert; "detection_lag" is that gap), and "peak_impact" for how bad
  it was. Alert descriptions are only snapshots at the moment each alert fired.
- ACTION ITEMS: every rule in "existing_alert_rules" ALREADY EXISTS (and the ones in "alerts" fired).
  Never propose creating them again and never claim they were missing: DependencyErrors already covers
  EVERY service -> dependency pair. You may propose TUNING them if the detection lag justifies it.
Call submit_postmortem exactly once."""

# The alert rules that exist (observability/alert_rules.yml), with words that describe what each covers.
# Used twice: given to the LLM as a fact, and to fact-check its action items afterwards.
EXISTING_ALERT_RULES = {
    "GatewayHighErrorRate": ("more than 5% of gateway requests fail (5xx)", ["gateway error", "5xx", "checkout error"]),
    "GatewayHighLatency": ("gateway p95 latency above 1 s", ["latency", "slow"]),
    "ServiceDown": ("a service cannot be scraped (up == 0) for 1 min", ["service down", "is down", "unreachable", "crash"]),
    "DependencyErrors": ("errors from ANY service to ANY dependency (orders->payments, orders->postgres, "
                         "payments->redis, gateway->orders), per pair", ["dependency", "error rate", "error-rate", "timeout"]),
    "DBPoolExhausted": ("orders has no free database connection", ["pool", "connection"]),
}


def existing_alerts_covering(text: str) -> list[str]:
    """Code fact-check: which existing alert rules a 'create an alert' / 'no alert existed' sentence duplicates."""
    t = re.sub(r"[\u2010-\u2015]", "-", text.lower())  # unicode hyphens -> "-"
    if "alert" not in t or not re.search(r"\b(add|create|introduce|new|set up|no alert|missing|lacked|without)\b", t):
        return []
    return [name for name, (_, words) in EXISTING_ALERT_RULES.items()
            if name.lower() in t or any(w in t for w in words)]


def _flag(text: str) -> str:
    dupes = existing_alerts_covering(text)
    return f"{text} **[⚠️ Review: already covered by the existing alert {', '.join(dupes)}]**" if dupes else text


# One group line of a search_logs result: "- [orders] x120 15:11:56..15:12:49 ERROR payments service timed out"
LOG_GROUP = re.compile(r"^- \[(?P<svc>[\w-]+)\] x(?P<n>\d+) (?P<first>\d\d:\d\d:\d\d)\.\.(?P<last>\d\d:\d\d:\d\d) "
                       r"(?P<level>[A-Z]+) (?P<msg>.*)$")
LOOKBACK = timedelta(minutes=15)  # log events further before the first alert belong to something else


def _t(iso: str | None) -> datetime | None:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")) if iso else None


def _minutes(a: datetime | None, b: datetime | None) -> float | None:
    return round((b - a).total_seconds() / 60, 1) if a and b else None


def log_events(inv: dict, anchor: datetime | None) -> list[tuple[str, str, bool]]:
    """Facts from the RAW search_logs results the agent saw (not from the LLM's own words):
    service restarts and the first ERROR of each kind. Returns (iso_time, event, is_error)."""
    if anchor is None:
        return []
    found: dict[tuple, tuple[datetime, str, bool]] = {}
    for step in inv.get("steps", []):
        for call in step["tool_calls"]:
            if call["tool"] != "search_logs" or not isinstance(call.get("result"), str):
                continue
            for line in call["result"].splitlines():
                m = LOG_GROUP.match(line.strip())
                if not m:
                    continue
                svc, msg, level = m["svc"], m["msg"].strip(), m["level"]

                def at(hms: str) -> datetime:
                    h, mi, s = map(int, hms.split(":"))
                    t = anchor.replace(hour=h, minute=mi, second=s, microsecond=0)
                    return t - timedelta(days=1) if t > anchor + timedelta(hours=1) else t  # before midnight

                first, last = at(m["first"]), at(m["last"])
                # A "started" group can hold several restarts (normal startup AND the bad deploy).
                # The one that matters is the LAST start before the first alert: the triggering deploy.
                when = last if ("started" in msg.lower() and last <= anchor) else first
                if not (anchor - LOOKBACK <= when <= anchor + timedelta(hours=1)):
                    continue
                if level in ("ERROR", "CRITICAL"):
                    key, text, is_err = (svc, msg), f"First ERROR log in {svc}: \"{msg}\" (x{m['n']} in the search)", True
                elif "started" in msg.lower():
                    key, text, is_err = (svc, "started"), f"Log: {svc} service (re)started (latest start before the alerts)", False
                else:
                    continue
                if key not in found or when < found[key][0]:
                    found[key] = (when, text, is_err)
    return [(w.isoformat(), text, err) for w, text, err in found.values()]


def build_facts(incident: dict, result: dict) -> dict:
    """Collect everything we KNOW about the incident from our own records."""
    alerts = sorted(incident["alerts"].values(), key=lambda a: _t(a["starts_at"]))
    tl = result.get("timeline", {})
    inv = result.get("investigation") or {}
    first_alert = _t(alerts[0]["starts_at"]) if alerts else None
    logs = log_events(inv, first_alert)
    first_error = min((_t(t) for t, _, err in logs if err), default=None)
    impact_start = min(x for x in (first_alert, first_error) if x) if (first_alert or first_error) else None
    first_desc = lambda a: a.get("first_description") or a.get("description")  # value when it FIRED
    events = [(a["starts_at"], f"Alert {a['name']} started: {first_desc(a)}") for a in alerts]
    events += [(t, e) for t, e, _ in logs]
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
                    "started": a["starts_at"], "description_when_fired": first_desc(a)} for a in alerts],
        "timeline": [{"time_utc": t, "event": e} for t, e in events],
        "impact_started_utc": impact_start.isoformat() if impact_start else None,
        "durations_minutes": {
            "impact": _minutes(impact_start, _t(tl.get("recovered"))),
            "detection_lag": _minutes(first_error, first_alert) if first_error and first_alert and first_error < first_alert else 0.0,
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
        "existing_alert_rules": {name: what for name, (what, _) in EXISTING_ALERT_RULES.items()},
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


def peak_impact(start: datetime | None, end: datetime | None) -> dict | None:
    """MEASURED impact from Prometheus over the impact window (facts by code, not by the LLM)."""
    if not start or not end or end <= start:
        return None
    secs = max(60, int((end - start).total_seconds()))

    def value(query: str) -> float | None:
        url = f"{PROMETHEUS_URL}/api/v1/query?" + urllib.parse.urlencode({"query": query, "time": end.timestamp()})
        with urllib.request.urlopen(url, timeout=10) as resp:
            result = json.load(resp)["data"]["result"]
        v = float(result[0]["value"][1]) if result else None
        return v if v is None or v == v else None  # drop NaN

    gw = 'job="gateway"'
    try:
        err = value(f'max_over_time((sum(rate(http_requests_total{{{gw},status=~"5.."}}[1m])) '
                    f'/ sum(rate(http_requests_total{{{gw}}}[1m])))[{secs}s:15s])')
        p95 = value(f'max_over_time(histogram_quantile(0.95, sum by (le) '
                    f'(rate(http_request_duration_seconds_bucket{{{gw}}}[1m])))[{secs}s:15s])')
        failed = value(f'sum(increase(http_requests_total{{{gw},status=~"5.."}}[{secs}s]))')
        total = value(f'sum(increase(http_requests_total{{{gw}}}[{secs}s]))')
    except Exception as e:  # noqa: BLE001  Prometheus down: the postmortem still gets written
        log.warning("could not measure peak impact (%s)", e)
        return None
    return {"peak_gateway_error_rate_pct": round(100 * err, 1) if err is not None else None,
            "peak_gateway_p95_latency_s": round(p95, 2) if p95 is not None else None,
            "failed_requests": round(failed) if failed is not None else None,
            "total_requests": round(total) if total is not None else None}


def _peak_line(p: dict | None) -> str:
    if not p:
        return "- Peak impact: not measured (Prometheus unavailable)."
    return (f"- Peak impact (measured): up to {p['peak_gateway_error_rate_pct']}% of gateway requests failing, "
            f"p95 latency up to {p['peak_gateway_p95_latency_s']} s; {p['failed_requests']} of "
            f"{p['total_requests']} requests failed during the impact window.")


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
              _peak_line(facts.get("peak_impact")),
              f"- User impact: {dur['impact']} min (from the first error or alert to recovery); "
              f"detection lag (first error log to first alert): {dur['detection_lag']} min.",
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
    lines += ["", "## What went wrong"] + [f"- {_flag(x)}" for x in s.get("what_went_wrong", ["-"])]
    lines += ["", "## Action items", "| Priority | Action | Owner |", "|---|---|---|"]
    lines += [f"| {a['priority']} | {_flag(a['action'])} | {a['owner']} |" for a in s.get("action_items", [])]
    return "\n".join(lines) + "\n"


def generate(incident: dict, result: dict) -> tuple[str, bool]:
    """Returns (markdown, narrative_written_by_llm)."""
    facts = build_facts(incident, result)
    impact_end = _t((result.get("timeline") or {}).get("recovered")) or _t(incident.get("resolved_at"))
    facts["peak_impact"] = peak_impact(_t(facts["impact_started_utc"]), impact_end)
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
