"""
EVALUATION (Step 10): how good is the AI, really? Numbers, not vibes.

For each fault:
  1. make sure the shop is healthy
  2. break it (the same fault code as the chaos tool)
  3. wait for the incident to open                      -> did the alerts catch it? how fast?
  4. investigate the SAME incident twice:               -> a PAIRED ablation
       with the knowledge base (runbooks + postmortems) and without it
  5. heal the shop and write the answer key
  6. score each answer: right service? right category?

The normal workflow is paused meanwhile, so each incident is not investigated a third time.

Usage (stack running, from the project folder, Docker on PATH):
    python eval/run_eval.py                                   # all 8 faults, both conditions
    python eval/run_eval.py --faults db_table_lock,redis_hang  # just these
    python eval/run_eval.py --conditions with_kb               # skip the ablation (saves quota)
    python eval/run_eval.py --run-id 20261202-1000             # continue an earlier run (skips done faults)

Free tiers: a full run is ~16 investigations (roughly 100-250k tokens). If you hit daily limits, run
a few faults per day with the same --run-id: results are merged.

Results: eval/results/<run-id>.md (commit it: it is your proof) and agent/data/eval/ (the UI's tab).
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "chaos"))
import chaos  # noqa: E402  (the same faults and answer key as the chaos tool)

AGENT = os.getenv("AGENT_URL", "http://localhost:8080")
DATA_DIR = ROOT / "agent" / "data" / "eval"      # the UI reads summaries from here
REPORT_DIR = ROOT / "eval" / "results"           # markdown reports to commit
CONDITIONS = ("with_kb", "without_kb")


def http(method: str, path: str, body: dict | None = None, timeout: int = 30) -> dict | list:
    req = urllib.request.Request(f"{AGENT}{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def ts(iso: str) -> float:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def clock_skew() -> float:
    """Seconds the agent container's clock is ahead of this laptop's clock (Docker on Windows can drift).
    Times measured on both sides are corrected with it."""
    t0 = time.time()
    container_now = ts(http("GET", "/api/time")["now"])
    return container_now - (t0 + time.time()) / 2


def open_incidents() -> list[dict]:
    return [i for i in http("GET", "/incidents") if i["status"] == "open"]


def wait_until_no_open_incident(timeout_s: int = 150) -> None:
    """A new fault must start a NEW incident, so wait until Alertmanager resolved the previous one
    (normally 1-2 min). We only get here when the shop is healthy, so anything still open after
    that is a leftover (e.g. Alertmanager restarted and never sent "resolved"): close it."""
    deadline = time.time() + timeout_s
    while open_incidents() and time.time() < deadline:
        print("  waiting for the previous incident to resolve...")
        time.sleep(15)
    for inc in open_incidents():  # still open: close it so it cannot swallow the next fault's alerts
        http("POST", f"/api/incidents/{inc['id']}/close")
        print(f"  closed leftover incident {inc['id']}")


def wait_for_incident(after_container_ts: float, timeout_s: int = 300) -> dict | None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        fresh = [i for i in http("GET", "/incidents") if ts(i["opened_at"]) >= after_container_ts - 5]
        if fresh:
            return min(fresh, key=lambda i: i["opened_at"])
        time.sleep(5)
    return None


def investigate(incident_id: str, use_knowledge: bool) -> dict:
    for attempt in (1, 2):
        try:
            res = http("POST", f"/api/eval/investigate?incident_id={incident_id}&use_knowledge={str(use_knowledge).lower()}",
                       timeout=900)
        except urllib.error.URLError as e:
            res = {"error": f"request failed: {e}"}
        if not (res.get("error") and "providers" in str(res["error"]) and attempt == 1):
            return res
        print("  all LLM providers busy (rate limit); waiting 70 s and trying once more")
        time.sleep(70)
    return res


def score(answer: dict | None, fault: chaos.Fault) -> dict:
    d = (answer or {}).get("diagnosis") or {}
    service_ok = d.get("root_cause_service") == fault.root_cause_service
    category_ok = d.get("root_cause_category") == fault.root_cause_category
    return {"service_ok": service_ok, "category_ok": category_ok, "correct": service_ok and category_ok}


def run_fault(fault: chaos.Fault, conditions: list[str]) -> dict:
    if not chaos.shop_health()[0]:
        print("  shop not healthy: healing first")
        chaos.recover_all()
        chaos.wait_until_healthy()
    wait_until_no_open_incident()
    skew = clock_skew()
    print(f"  injecting {fault.name} (container clock is {skew:+.1f} s vs this laptop)")
    injected = time.time()
    fault.inject()
    row = {"fault": fault.name, "expected_service": fault.root_cause_service,
           "expected_category": fault.root_cause_category,
           "injected_at": datetime.fromtimestamp(injected, timezone.utc).isoformat(timespec="seconds")}
    try:
        incident = wait_for_incident(injected + skew)
        row["detected"] = incident is not None
        if incident:
            row["incident_id"] = incident["id"]
            row["time_to_detect_s"] = round(ts(incident["opened_at"]) - (injected + skew), 1)
            print(f"  incident {incident['id']} opened {row['time_to_detect_s']} s after the fault")
            time.sleep(20)  # like the workflow: let related alerts arrive first
            for cond in conditions:
                res = investigate(incident["id"], use_knowledge=(cond == "with_kb"))
                res.update(score(res, fault))
                row[cond] = res
                d = res.get("diagnosis") or {}
                print(f"  {cond:<11} {'OK  ' if res['correct'] else 'MISS'} -> "
                      f"{d.get('root_cause_service')} / {d.get('root_cause_category')} "
                      f"({res.get('llm_calls')} LLM calls, {res.get('tokens')} tokens, {res.get('seconds')} s)"
                      + (f"  error: {res['error']}" if res.get("error") else ""))
        else:
            print("  no incident opened within 5 min: the alerts missed this fault")
    finally:
        fault.recover()
        recovered = time.time()
        row["recovery_s"] = chaos.wait_until_healthy()
    with chaos.GROUND_TRUTH.open("a", encoding="utf-8") as f:  # same answer-key format as the chaos tool
        f.write(json.dumps({
            "incident_id": f"inc-{datetime.fromtimestamp(injected, timezone.utc):%Y%m%d-%H%M%S}-{fault.name}",
            "fault": fault.name, "root_cause_service": fault.root_cause_service,
            "root_cause_category": fault.root_cause_category, "root_cause_description": fault.description,
            "injected_at": row["injected_at"],
            "recovered_at": datetime.fromtimestamp(recovered, timezone.utc).isoformat(timespec="seconds"),
            "seconds_to_healthy_after_recovery": row["recovery_s"], "source": "eval"}) + "\n")
    return row


# ---------------------------------------------------------------- summary
def summarize(run_id: str, rows: list[dict]) -> dict:
    def mean(xs):
        xs = [x for x in xs if x is not None]
        return round(sum(xs) / len(xs), 1) if xs else None

    conditions = {}
    for cond in CONDITIONS:
        runs = [r[cond] for r in rows if cond in r]
        if runs:
            conditions[cond] = {
                "runs": len(runs), "correct": sum(r["correct"] for r in runs),
                "accuracy_pct": round(100 * sum(r["correct"] for r in runs) / len(runs)),
                "service_accuracy_pct": round(100 * sum(r["service_ok"] for r in runs) / len(runs)),
                "avg_llm_calls": mean([r.get("llm_calls") for r in runs]),
                "avg_tokens": mean([r.get("tokens") for r in runs]),
                "avg_investigation_s": mean([r.get("seconds") for r in runs]),
                "errors": sum(1 for r in runs if r.get("error")),
            }
    return {"run_id": run_id, "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "faults": len(rows), "detected": sum(1 for r in rows if r.get("detected")),
            "avg_time_to_detect_s": mean([r.get("time_to_detect_s") for r in rows]),
            "conditions": conditions, "rows": rows}


def markdown(s: dict) -> str:
    c = s["conditions"]
    label = {"with_kb": "With knowledge base", "without_kb": "Without (ablation)"}
    cols = [k for k in CONDITIONS if k in c]
    out = [f"# Evaluation run {s['run_id']}", "",
           f"{s['faults']} faults injected; {s['detected']} detected by the alerts "
           f"(on average {s['avg_time_to_detect_s']} s after the fault). Each detected incident was investigated "
           "by the same agent with and without its knowledge base (a paired ablation).", "",
           "| Metric | " + " | ".join(label[k] for k in cols) + " |", "|---" * (len(cols) + 1) + "|"]
    rows = [("Correct root cause (service + category)", lambda x: f"{x['correct']}/{x['runs']} ({x['accuracy_pct']}%)"),
            ("Correct service", lambda x: f"{x['service_accuracy_pct']}%"),
            ("Avg LLM calls", lambda x: str(x["avg_llm_calls"])), ("Avg tokens", lambda x: str(x["avg_tokens"])),
            ("Avg investigation time (s)", lambda x: str(x["avg_investigation_s"])),
            ("Runs with errors", lambda x: str(x["errors"]))]
    out += [f"| {name} | " + " | ".join(fn(c[k]) for k in cols) + " |" for name, fn in rows]
    out += ["", "## Per fault", "", "| Fault | Expected | Detected after | " + " | ".join(label[k] for k in cols) + " |",
            "|---|---|---|" + "---|" * len(cols)]
    for r in s["rows"]:
        cells = []
        for k in cols:
            x = r.get(k)
            if not x:
                cells.append("-")
                continue
            d = x.get("diagnosis") or {}
            cells.append(f"{'✅' if x['correct'] else '❌'} {d.get('root_cause_service')} / {d.get('root_cause_category')} "
                         f"({x.get('llm_calls')} calls, {x.get('tokens')} tok)" if d else f"❌ no answer ({x.get('error')})")
        detect = f"{r['time_to_detect_s']} s" if r.get("detected") else "missed"
        out.append(f"| {r['fault']} | {r['expected_service']} / {r['expected_category']} | {detect} | " + " | ".join(cells) + " |")
    return "\n".join(out) + "\n"


def main() -> None:
    p = argparse.ArgumentParser(description="Score the AI agent against injected faults.")
    p.add_argument("--faults", default=",".join(chaos.FAULTS), help="comma-separated (default: all 8)")
    p.add_argument("--conditions", default=",".join(CONDITIONS), help="with_kb,without_kb (default: both)")
    p.add_argument("--run-id", default=datetime.now().strftime("%Y%m%d-%H%M"))
    args = p.parse_args()
    faults = [chaos.FAULTS[f.strip()] for f in args.faults.split(",") if f.strip()]
    conditions = [c.strip() for c in args.conditions.split(",") if c.strip() in CONDITIONS]

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    rows_file = DATA_DIR / f"{args.run_id}.jsonl"
    rows = [json.loads(l) for l in rows_file.read_text().splitlines() if l.strip()] if rows_file.exists() else []
    done = {r["fault"] for r in rows}

    http("POST", "/api/settings", {"auto_investigate": False})
    print(f"Evaluation run {args.run_id}: automatic investigations paused")
    try:
        for n, fault in enumerate(faults, 1):
            if fault.name in done:
                print(f"[{n}/{len(faults)}] {fault.name}: already done in this run, skipping")
                continue
            print(f"[{n}/{len(faults)}] {fault.name} (expected: {fault.root_cause_service} / {fault.root_cause_category})")
            row = run_fault(fault, conditions)
            rows.append(row)
            with rows_file.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row) + "\n")
    finally:
        http("POST", "/api/settings", {"auto_investigate": True})
        print("automatic investigations resumed")

    summary = summarize(args.run_id, rows)
    (DATA_DIR / f"{args.run_id}-summary.json").write_text(json.dumps(summary, indent=2))
    report = REPORT_DIR / f"{args.run_id}.md"
    report.write_text(markdown(summary), encoding="utf-8")
    print("\n" + markdown(summary))
    print(f"Report: {report}  (commit it)   UI: http://localhost:8080 -> Evaluation tab")


if __name__ == "__main__":
    main()
