"""
THE INVESTIGATOR: an LLM in a loop with tools (the "ReAct" pattern: Reason + Act).

    incident alerts ─► LLM thinks ─► calls a tool ─► we run it ─► result goes back to the LLM
                          ▲                                              │
                          └──────────────── repeat (max N steps) ◄───────┘
                          ...until the LLM calls submit_diagnosis(...)

The final answer is STRUCTURED (fixed fields, fixed choices), not free text,
so a program can check it against the answer key in Step 9.
"""
import asyncio
import json
import logging
import os
import time
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from llm import LLM
from tools import TOOL_SCHEMAS, Toolbox

log = logging.getLogger("incident-agent.investigator")

MAX_STEPS = 12          # max LLM calls per investigation (protects free-tier quotas)
KEEP_FULL_RESULTS = 4   # older tool results get shortened to save tokens

SERVICES = ["gateway", "orders", "payments", "postgres", "redis", "unknown"]
CATEGORIES = {
    "service_down": "one of OUR services (gateway/orders/payments) is stopped or crashed",
    "dependency_down": "postgres or redis is stopped",
    "dependency_unresponsive": "postgres or redis is running but hangs / does not answer",
    "lock_contention": "database queries are blocked by locks held by another session",
    "bad_config": "a service was (re)deployed with a wrong setting",
    "external_dependency_latency": "an external API used by one of our services became slow",
    "resource_exhaustion": "a pool/CPU/memory limit is too small for normal traffic",
    "unknown": "not enough evidence",
}

SUBMIT_SCHEMA = {"type": "function", "function": {
    "name": "submit_diagnosis",
    "description": "Submit your final root-cause diagnosis. Call this exactly once, when you are done.",
    "parameters": {"type": "object", "properties": {
        "root_cause_service": {"type": "string", "enum": SERVICES,
                               "description": "The component that is actually broken (not the one showing symptoms)."},
        "root_cause_category": {"type": "string", "enum": list(CATEGORIES),
                                "description": "; ".join(f"{k} = {v}" for k, v in CATEGORIES.items())},
        "summary": {"type": "string", "description": "2-3 sentences: what broke, how it caused the symptoms."},
        "evidence": {"type": "array", "items": {"type": "string"},
                     "description": "Concrete facts you observed (numbers, log lines, check results)."},
        "ruled_out": {"type": "array", "items": {"type": "string"},
                      "description": "Other hypotheses you rejected, and why."},
        "confidence": {"type": "number", "description": "0.0 to 1.0"},
        "suggested_fix": {"type": "string", "description": "The first action an on-call engineer should take."},
        "references": {"type": "array", "items": {"type": "string"},
                       "description": "ids of the runbooks/postmortems you used (from search_knowledge), if any."}},
        "required": ["root_cause_service", "root_cause_category", "summary", "evidence", "confidence",
                     "suggested_fix"]}}}

SYSTEM_PROMPT = """You are an expert on-call Site Reliability Engineer investigating a live production incident.
You can only see the system through your tools. All tools are read-only. All times are UTC.

SYSTEM ARCHITECTURE ("ShopLite" online shop):
  loadgen (fake customers, 5 req/s) -> gateway -> orders -> payments
  - gateway: public API. Calls orders with a timeout (normally 3 s). 5xx here = customers see errors.
  - orders: saves orders in postgres via a connection pool (5 connections, 2 s wait timeout -> "PoolTimeout"),
    then calls payments (2 s timeout).
  - payments: calls an external bank API (normally 20-80 ms), uses redis (1 s timeout) to avoid double charges.
  - postgres and redis are infrastructure. They are not scraped by Prometheus (no `up` metric);
    check them with check_dependency and their logs.
  - Every service logs its configuration in a "... service started" log line when it starts.

HOW TO INVESTIGATE:
1. Start with service_overview. Read the runbooks and past incidents included with the incident: they
   list the likely causes, the checks that tell them apart, and the CORRECT configuration values.
   They are hints, not proof: verify with tools. Use search_knowledge only for a different symptom.
2. Form 2-3 hypotheses. Remember failures PROPAGATE UPSTREAM: the service that shows errors is often
   a victim. Follow the chain to the DEEPEST component that is actually broken.
3. Gather evidence that DISTINGUISHES your hypotheses. Similar symptoms can have different causes:
   - PoolTimeout can mean the database is down, OR queries are blocked/slow, OR the pool is too small.
   - Connection errors to a service can mean that service is down, OR the caller is misconfigured
     (e.g. a wrong URL after a deploy).
   - Timeouts can mean the callee is slow, OR the caller's timeout setting is too low.
   - A service that restarted recently (low uptime) may have been deployed with bad config:
     read its startup log line (search_logs with contains="started").
4. Verify the suspected component itself (is it up? does check_dependency say it is healthy?).
5. Call submit_diagnosis with concrete evidence. Be efficient: you have at most {max_steps} steps.
6. STOP EARLY on false alarms: if service_overview shows every service healthy (up, ~0% errors) and the
   alerts are already resolved, it was probably a short blip such as a restart or deploy. Do not keep
   searching logs; submit after at most 2 more checks, with low confidence. Free-tier LLM quota is limited.
"""


_KNOWLEDGE_STEP = '1. Start with service_overview. Read the runbooks and past incidents included with the incident: they\n   list the likely causes, the checks that tell them apart, and the CORRECT configuration values.\n   They are hints, not proof: verify with tools. Use search_knowledge only for a different symptom.\n'  # prompt step 1, replaced in the no-knowledge ablation


def _compact(messages: list[dict]) -> None:
    """Context management: keep only the last few tool results in full; shorten older ones."""
    tool_msgs = [m for m in messages if m["role"] == "tool"]
    for m in tool_msgs[:-KEEP_FULL_RESULTS]:
        if len(m["content"]) > 400:
            m["content"] = m["content"][:400] + " ...[older result shortened to save tokens]"


def _incident_prompt(incident: dict, start: datetime, end: datetime) -> str:
    lines = [f"INCIDENT {incident['id']}. Investigation window: {start:%H:%M:%S} to {end:%H:%M:%S} UTC.",
             "Alerts:"]
    for a in incident["alerts"].values():
        lines.append(f"- [{a['status'].upper()}] {a['name']} ({a.get('kind')}, {a.get('severity')}) "
                     f"since {a['starts_at'][11:19]}: {a.get('description')}")
    lines.append("Find the root cause.")
    return "\n".join(lines)


async def run_investigation_loop(incident: dict, start: datetime, end: datetime,
                                 call_llm, call_tool, on_step=None, use_knowledge: bool = True) -> dict:
    """The ReAct loop, written ONCE and used in two ways:
      - investigate() below calls the LLM and tools directly (quick manual runs).
      - the Temporal workflow (Step 6) passes functions that run each LLM call and each tool
        call as a durable ACTIVITY, so a crash resumes from the last finished step.
    This function must stay deterministic: no clocks, no random, no I/O of its own.

    call_llm(messages, tools) -> dict (LLMReply fields)    call_tool(name, args) -> str
    """
    # RETRIEVE FIRST (pipeline RAG): models do not always follow "search the knowledge base", so we
    # always search once ourselves with the alert text and hand the results over with the incident.
    # The search_knowledge tool stays available for follow-up searches (agentic RAG).
    # Query = the CAUSE alerts (specific: "orders -> payments ConnectError") if there are any; the symptom
    # alerts ("customers are getting errors") match almost every document and would drown the signal.
    alerts = list(incident["alerts"].values())
    specific = [a for a in alerts if a.get("kind") == "cause"] or alerts
    kb_query = " ".join(dict.fromkeys(  # summaries + descriptions, duplicates removed, order kept
        f"{a.get('summary') or ''} {a.get('description') or ''}" for a in specific))[:300]
    system = SYSTEM_PROMPT.replace("{max_steps}", str(MAX_STEPS))
    user = _incident_prompt(incident, start, end)
    tool_schemas = TOOL_SCHEMAS
    knowledge = None
    if use_knowledge:
        knowledge = await call_tool("search_knowledge", {"query": kb_query, "limit": 3})
        if on_step:
            on_step(0, "auto", "search_knowledge", {"query": kb_query}, knowledge)
        user += ("\n\nRELEVANT RUNBOOKS AND PAST INCIDENTS (retrieved automatically; hints, verify them):\n"
                 + knowledge)
    else:
        # Ablation (Step 10): the SAME agent without its memory. No runbooks in the prompt, no search tool.
        system = system.replace(_KNOWLEDGE_STEP, "1. Start with service_overview.")
        tool_schemas = [t for t in TOOL_SCHEMAS if t["function"]["name"] != "search_knowledge"]
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    record = {"incident_id": incident["id"], "window": [start.isoformat(), end.isoformat()],
              "use_knowledge": use_knowledge,
              "knowledge_prefetch": {"query": kb_query, "result": knowledge} if use_knowledge else None,
              "steps": [], "diagnosis": None, "error": None}

    for step in range(1, MAX_STEPS + 1):
        last_step = step == MAX_STEPS
        tools = [SUBMIT_SCHEMA] if last_step else tool_schemas + [SUBMIT_SCHEMA]
        if last_step:
            messages.append({"role": "user", "content": "Step limit reached. Call submit_diagnosis NOW "
                                                        "with your best answer (lower confidence if unsure)."})
        _compact(messages)
        try:
            reply = await call_llm(messages, tools)
        except Exception as e:  # noqa: BLE001  (AllProvidersFailed, or a failed Temporal activity)
            record["error"] = f"all LLM providers failed: {e}"
            break
        messages.append(reply["message"])
        step_log = {"step": step, "provider": reply["provider"], "model": reply["model"],
                    "llm_seconds": reply["seconds"], "tokens_in": reply["input_tokens"],
                    "tokens_out": reply["output_tokens"], "fallbacks": reply["failures"],
                    "thought": (reply["message"].get("content") or "")[:500], "tool_calls": []}
        record["steps"].append(step_log)

        calls = reply["message"].get("tool_calls") or []
        if not calls:  # the model only talked; push it to act
            messages.append({"role": "user", "content": "Use a tool to gather evidence, or call submit_diagnosis."})
            continue

        for call in calls:
            name = call["function"]["name"]
            try:
                args = json.loads(call["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args, result = {}, "ERROR: arguments were not valid JSON. Try again."
            else:
                if name == "submit_diagnosis":
                    record["diagnosis"] = args
                    result = "Diagnosis received."
                else:
                    result = await call_tool(name, args)
            step_log["tool_calls"].append({"tool": name, "args": args, "result": result})
            messages.append({"role": "tool", "tool_call_id": call.get("id", name), "name": name, "content": result})
            if on_step:
                on_step(step, reply["provider"], name, args, result)

        if record["diagnosis"]:
            break

    record["llm_calls"] = len(record["steps"])
    record["tokens_total"] = sum(s["tokens_in"] + s["tokens_out"] for s in record["steps"])
    if not record["diagnosis"] and not record["error"]:
        record["error"] = "no diagnosis submitted"
    return record


def run_tool(name: str, args: dict, start: datetime, end: datetime) -> str:
    """Run one tool by name. Errors become text, so a bad tool call never kills the investigation."""
    toolbox = Toolbox(start, end)
    functions = {"service_overview": toolbox.service_overview, "query_metrics": toolbox.query_metrics,
                 "search_logs": toolbox.search_logs, "get_traces": toolbox.get_traces,
                 "check_dependency": toolbox.check_dependency, "search_knowledge": toolbox.search_knowledge}
    if name not in functions:
        return f"ERROR: unknown tool {name}"
    try:
        return functions[name](**args)
    except Exception as e:  # noqa: BLE001
        return f"ERROR running {name}: {type(e).__name__}: {e}"


def investigate(incident: dict, start: datetime, end: datetime, use_knowledge: bool = True) -> dict:
    """Quick, NON-durable investigation (used by investigate.py and the evaluation): calls the LLM and
    tools directly. use_knowledge=False runs the agent WITHOUT runbooks (for the ablation in Step 10)."""
    llm = LLM()

    async def call_llm(messages, tools):
        return asdict(llm.chat(messages, tools))

    async def call_tool(name, args):
        return run_tool(name, args, start, end)

    def on_step(step, provider, name, args, result):
        log.info("  step %d [%s] %s(%s) -> %d chars", step, provider, name, json.dumps(args)[:120], len(result))

    t0 = time.time()
    record = asyncio.run(run_investigation_loop(incident, start, end, call_llm, call_tool, on_step,
                                                use_knowledge=use_knowledge))
    record["seconds"] = round(time.time() - t0, 1)
    return record


# ---------------------------------------------------------------- helpers used by receiver.py and investigate.py
def window_for(incident: dict, now: datetime | None = None) -> tuple[datetime, datetime]:
    """Look from 5 min before the first alert until now (or until 3 min after the incident opened, if resolved).
    A Temporal workflow passes `now=workflow.now()`, because workflows must not read the real clock."""
    first = min(datetime.fromisoformat(a["starts_at"].replace("Z", "+00:00")) for a in incident["alerts"].values())
    opened = datetime.fromisoformat(incident["opened_at"].replace("Z", "+00:00"))
    now = now or datetime.now(timezone.utc)
    end = now if incident["status"] == "open" else opened + timedelta(minutes=3)
    return first - timedelta(minutes=5), end


def save_record(record: dict) -> Path:
    folder = Path(os.getenv("DATA_DIR", "/data")) / "investigations"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{record['incident_id']}_{datetime.now(timezone.utc):%H%M%S}.json"
    path.write_text(json.dumps(record, indent=2))
    return path


def format_diagnosis(record: dict) -> str:
    d = record.get("diagnosis")
    if not d:
        return f"NO DIAGNOSIS ({record.get('error')})"
    providers = sorted({s["provider"] for s in record["steps"]})
    lines = [f"ROOT CAUSE: {d['root_cause_service']} / {d['root_cause_category']} "
             f"(confidence {d.get('confidence')})",
             f"SUMMARY:    {d.get('summary')}",
             "EVIDENCE:"] + [f"  - {e}" for e in d.get("evidence", [])]
    if d.get("ruled_out"):
        lines += ["RULED OUT:"] + [f"  - {r}" for r in d["ruled_out"]]
    if d.get("references"):
        lines += ["REFERENCES:"] + [f"  - {r}" for r in d["references"]]
    lines += [f"FIX:        {d.get('suggested_fix')}",
              f"({record['llm_calls']} LLM calls, {record['tokens_total']} tokens, {record['seconds']} s, "
              f"providers: {', '.join(providers)})"]
    return "\n".join(lines)