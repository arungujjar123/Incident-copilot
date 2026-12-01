"""
THE AGENT'S TOOLS: functions the LLM can call to look at the system.

The LLM cannot see anything by itself. It can only ASK for a tool to run
(e.g. "search_logs(service='orders', level='ERROR')"), and we run it and send
back the result as text.

Three design rules:
1. READ-ONLY. No tool can change anything. (A safe agent is a useful agent.)
2. SMALL OUTPUTS. LLMs have a limited context window, and free tiers limit
   tokens per minute. So tools summarize (group logs, sample metrics) instead
   of dumping raw data.
3. FIXED TIME WINDOW. Every tool looks at the incident's time window
   (start..end), chosen by our code, not by the LLM. The same incident can be
   re-investigated later (useful for the evaluation in Step 9).
"""
import json
import os
import socket
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import psycopg

PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", "http://prometheus:9090")
LOKI_URL = os.getenv("LOKI_URL", "http://loki:3100")
JAEGER_URL = os.getenv("JAEGER_URL", "http://jaeger:16686")
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://shop:shop@postgres:5432/shop")
REDIS_HOST = os.getenv("REDIS_HOST", "redis")

SERVICES = ["gateway", "orders", "payments"]
MAX_RESULT_CHARS = 2500  # hard cap on what one tool call sends back to the LLM


def _get_json(base: str, path: str, params: dict) -> dict:
    url = f"{base}{path}?{urllib.parse.urlencode(params)}"
    with urllib.request.urlopen(url, timeout=10) as resp:
        return json.load(resp)


def _ts(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%H:%M:%S")


def _clip(text: str, limit: int = MAX_RESULT_CHARS) -> str:
    return text if len(text) <= limit else text[:limit] + f"\n...[truncated, {len(text) - limit} more chars]"


class Toolbox:
    def __init__(self, start: datetime, end: datetime):
        self.start, self.end = start, end
        self.start_s, self.end_s = start.timestamp(), end.timestamp()

    # ------------------------------------------------------------ helpers
    def _prom_instant(self, query: str) -> list:
        data = _get_json(PROMETHEUS_URL, "/api/v1/query", {"query": query, "time": self.end_s})
        if data.get("status") != "success":
            raise RuntimeError(data.get("error", "query failed"))
        return data["data"]["result"]

    def _prom_value(self, query: str, default=None):
        result = self._prom_instant(query)
        return float(result[0]["value"][1]) if result else default

    # ------------------------------------------------------------ tool 1
    def service_overview(self) -> str:
        """Health of every service at the end of the window. The best first call."""
        win = "2m"
        lines = [f"Service health at {_ts(self.end_s)} UTC (rates over the last {win}):",
                 "service   up  req/s  5xx%   p95     uptime"]
        for svc in SERVICES:
            up = self._prom_value(f'up{{job="{svc}"}}', 0)
            rps = self._prom_value(f'sum(rate(http_requests_total{{job="{svc}"}}[{win}]))', 0)
            err = self._prom_value(f'sum(rate(http_requests_total{{job="{svc}",status=~"5.."}}[{win}]))', 0)
            p95 = self._prom_value(f'histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{{job="{svc}"}}[{win}])))')
            start = self._prom_value(f'max_over_time(process_start_time_seconds{{job="{svc}"}}[1h])')
            err_pct = 100 * err / rps if rps else 0.0
            p95_s = f"{p95:.2f}s" if p95 is not None and p95 == p95 else "n/a"  # p95 == p95 filters NaN
            uptime = f"{(self.end_s - start) / 60:.1f} min" if start else "unknown"
            lines.append(f"{svc:<9} {int(up):<3} {rps:<6.1f} {err_pct:<5.0f} {p95_s:<7} {uptime}")

        lines.append("\nFailing calls to dependencies (last 2m):")
        deps = self._prom_instant('sum by (job, dependency, error_type) (increase(dependency_errors_total[2m])) > 0')
        for r in sorted(deps, key=lambda r: -float(r["value"][1])):
            m = r["metric"]
            lines.append(f"  {m['job']} -> {m['dependency']}: {float(r['value'][1]):.0f} errors ({m['error_type']})")
        if not deps:
            lines.append("  none")

        pool = self._prom_value("db_pool_available_connections")
        waiting = self._prom_value("db_pool_requests_waiting")
        lines.append(f"\norders DB pool: {pool} free connections, {waiting} requests waiting")
        return "\n".join(lines)

    # ------------------------------------------------------------ tool 2
    def query_metrics(self, promql: str) -> str:
        """Run any PromQL over the window; return a small sample per series."""
        step = max(15, int((self.end_s - self.start_s) / 12))
        data = _get_json(PROMETHEUS_URL, "/api/v1/query_range",
                         {"query": promql, "start": self.start_s, "end": self.end_s, "step": step})
        if data.get("status") != "success":
            return f"PromQL error: {data.get('error')}"
        series = data["data"]["result"]
        if not series:
            return "No data for this query in the incident window."
        out = []
        for s in series[:10]:
            labels = ",".join(f'{k}="{v}"' for k, v in s["metric"].items())
            points = " ".join(f"{_ts(float(t))}={float(v):.3g}" for t, v in s["values"])
            out.append(f"{{{labels}}}: {points}")
        if len(series) > 10:
            out.append(f"...and {len(series) - 10} more series")
        return _clip("\n".join(out))

    # ------------------------------------------------------------ tool 3
    def search_logs(self, service: str | None = None, level: str | None = None,
                    contains: str | None = None, limit: int = 15) -> str:
        """Search logs and GROUP similar lines (count + first/last time + one example)."""
        selector = [f'service="{service}"'] if service else ['service=~".+"']
        if level:
            selector.append(f'level="{level.upper()}"')
        query = "{" + ",".join(selector) + "}"
        if contains:
            query += " |= " + json.dumps(contains)
        data = _get_json(LOKI_URL, "/loki/api/v1/query_range", {
            "query": query, "start": int(self.start_s * 1e9), "end": int(self.end_s * 1e9),
            "limit": 2000, "direction": "backward"})

        groups: dict[tuple, dict] = {}
        total = 0
        for stream in data["data"]["result"]:
            svc = stream["stream"].get("service", "?")
            for ts_ns, line in stream["values"]:
                if not line.strip():
                    continue  # postgres prints empty lines; they are noise
                total += 1
                t = int(ts_ns) / 1e9
                try:  # our services log JSON
                    j = json.loads(line)
                    key = (svc, j.get("level"), j.get("msg"), j.get("error_type"))
                    example = {k: v for k, v in j.items() if k not in ("ts", "service", "span_id")}
                except (json.JSONDecodeError, AttributeError):  # postgres/redis log plain text
                    key = (svc, None, line[:100], None)
                    example = line[:300]
                g = groups.setdefault(key, {"count": 0, "first": t, "last": t, "example": example})
                g["count"] += 1
                g["first"], g["last"] = min(g["first"], t), max(g["last"], t)

        if not total:
            return f"No log lines match {query} in the window."
        out = [f"{total} lines match {query}. Grouped (most frequent first):"]
        for (svc, lvl, msg, etype), g in sorted(groups.items(), key=lambda kv: -kv[1]["count"])[:limit]:
            out.append(f"- [{svc}] x{g['count']} {_ts(g['first'])}..{_ts(g['last'])} "
                       f"{lvl or ''} {msg} {('(' + etype + ')') if etype else ''}\n    e.g. {json.dumps(g['example'])[:300]}")
        return _clip("\n".join(out))

    # ------------------------------------------------------------ tool 4
    def get_traces(self, service: str = "gateway", errors_only: bool = True, limit: int = 2) -> str:
        """Show a few traces as span trees: which hop failed or was slow."""
        params = {"service": service, "start": int(self.start_s * 1e6), "end": int(self.end_s * 1e6),
                  "limit": max(1, min(limit, 3))}
        if errors_only:
            params["tags"] = json.dumps({"error": "true"})
        traces = _get_json(JAEGER_URL, "/api/traces", params).get("data") or []
        if not traces:
            return f"No {'error ' if errors_only else ''}traces for {service} in the window."
        out = []
        for t in traces:
            procs = t["processes"]
            spans = {s["spanID"]: s for s in t["spans"]}
            children: dict[str, list] = {}
            roots = []
            for s in t["spans"]:
                parent = next((r["spanID"] for r in s.get("references", []) if r["refType"] == "CHILD_OF"), None)
                (children.setdefault(parent, []) if parent in spans else roots).append(s)
            lines = [f"trace {t['traceID'][:16]}:"]

            def walk(span, depth):
                if len(lines) > 25:
                    return
                tags = {tg["key"]: tg["value"] for tg in span.get("tags", [])}
                flag = " ERROR" if tags.get("error") in (True, "true") else ""
                extra = tags.get("http.status_code") or tags.get("db.statement", "")
                lines.append(f"{'  ' * depth}{procs[span['processID']]['serviceName']}: "
                             f"{span['operationName'][:40]} {span['duration'] / 1000:.0f}ms{flag} {str(extra)[:60]}")
                for c in sorted(children.get(span["spanID"], []), key=lambda c: c["startTime"]):
                    if not c["operationName"].endswith(("http send", "http receive")):  # skip noise spans
                        walk(c, depth + 1)

            for r in sorted(roots, key=lambda r: r["startTime"]):
                if not r["operationName"].endswith(("http send", "http receive")):
                    walk(r, 0)
            out.append("\n".join(lines))
        return _clip("\n\n".join(out))

    # ------------------------------------------------------------ tool 5
    def check_dependency(self, name: str) -> str:
        """LIVE check of postgres or redis (right now, not historical)."""
        now = datetime.now(timezone.utc).strftime("%H:%M:%S")
        if name == "redis":
            try:
                with socket.create_connection((REDIS_HOST, 6379), timeout=2) as s:
                    s.settimeout(2)
                    s.sendall(b"PING\r\n")
                    reply = s.recv(64).decode(errors="replace").strip()
                return f"[live check at {now} UTC] redis answered PING with {reply!r}: healthy."
            except socket.timeout:
                return f"[live check at {now} UTC] redis: TCP connect or PING TIMED OUT after 2 s (process may be hung/frozen)."
            except OSError as e:
                return f"[live check at {now} UTC] redis: cannot connect ({type(e).__name__}: {e}) (likely down)."

        if name == "postgres":
            try:
                # Read-only session: even a confused agent cannot change data.
                with psycopg.connect(DATABASE_URL, connect_timeout=3,
                                     options="-c default_transaction_read_only=on -c statement_timeout=3000") as conn:
                    rows = conn.execute("""
                        SELECT pid, application_name, state, wait_event_type,
                               EXTRACT(EPOCH FROM now() - xact_start)::int AS xact_age_s,
                               cardinality(pg_blocking_pids(pid)) AS blocked_by,
                               left(query, 80)
                        FROM pg_stat_activity
                        WHERE datname = current_database() AND pid <> pg_backend_pid()
                          AND (state <> 'idle' OR xact_start IS NOT NULL)
                        ORDER BY xact_start NULLS LAST LIMIT 10""").fetchall()
                    total = conn.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()").fetchone()[0]
                lines = [f"[live check at {now} UTC] postgres is reachable. {total} connections. Active/open transactions:"]
                for pid, app, state, wait, age, blocked_by, q in rows:
                    lines.append(f"  pid={pid} app={app or '-'} state={state} wait={wait or '-'} "
                                 f"xact_age={age}s blocked_by={blocked_by} query={q!r}")
                if not rows:
                    lines.append("  none (database is idle and healthy)")
                return "\n".join(lines)
            except psycopg.OperationalError as e:
                return f"[live check at {now} UTC] postgres: cannot connect: {str(e).strip()[:200]}"

        return "Unknown dependency. Use 'postgres' or 'redis'."

    # ------------------------------------------------------------ tool 6 (Step 7: RAG)
    def search_knowledge(self, query: str, limit: int = 3) -> str:
        """Search our runbooks and past postmortems (hybrid keyword + meaning search)."""
        from knowledge import search_text  # imported here so the tools work even without a knowledge base
        return _clip(search_text(query, limit))


# ---------------------------------------------------------------- tool schemas for the LLM
# The LLM reads these descriptions to decide which tool to call, so they matter a lot.
TOOL_SCHEMAS = [
    {"type": "function", "function": {
        "name": "service_overview",
        "description": "Health table of gateway/orders/payments (up, req/s, 5xx%, p95 latency, process uptime "
                       "= time since last restart/deploy), failing dependency calls, and the orders DB pool. "
                       "Call this FIRST.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "query_metrics",
        "description": "Run a PromQL query over the incident window; returns ~12 samples per series. Metrics: "
                       "up, http_requests_total{job,route,status}, http_request_duration_seconds_bucket{job}, "
                       "dependency_errors_total{job,dependency,error_type}, db_pool_available_connections, "
                       "db_pool_requests_waiting, process_start_time_seconds{job}.",
        "parameters": {"type": "object", "properties": {
            "promql": {"type": "string", "description": "PromQL, e.g. sum by (job) (rate(http_requests_total{status=~\"5..\"}[1m]))"}},
            "required": ["promql"]}}},
    {"type": "function", "function": {
        "name": "search_logs",
        "description": "Search logs in the incident window; similar lines are grouped with counts. Services: "
                       "gateway, orders, payments, loadgen, postgres, redis. Our services log JSON with level "
                       "(INFO/WARNING/ERROR), msg, error_type; postgres/redis log plain text (no level).",
        "parameters": {"type": "object", "properties": {
            "service": {"type": "string", "description": "Container/service name. Omit for all."},
            "level": {"type": "string", "enum": ["INFO", "WARNING", "ERROR"], "description": "Only for gateway/orders/payments."},
            "contains": {"type": "string", "description": "Only lines containing this text, e.g. 'started' for startup config."},
            "limit": {"type": "integer", "description": "Max groups to return (default 15)."}}}}},
    {"type": "function", "function": {
        "name": "get_traces",
        "description": "Show up to 3 distributed traces as span trees (service, operation, duration, errors). "
                       "Use it to see WHICH hop in gateway->orders->payments/postgres/redis failed or was slow.",
        "parameters": {"type": "object", "properties": {
            "service": {"type": "string", "enum": SERVICES},
            "errors_only": {"type": "boolean", "description": "Only failed traces (default true)."},
            "limit": {"type": "integer"}}}}},
    {"type": "function", "function": {
        "name": "check_dependency",
        "description": "LIVE health check (right now) of postgres or redis. For postgres it also lists open "
                       "transactions with their age, application name and whether they block others.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string", "enum": ["postgres", "redis"]}},
            "required": ["name"]}}},
    {"type": "function", "function": {
        "name": "search_knowledge",
        "description": "Search our team's runbooks (how to diagnose and fix known problems, plus the CORRECT "
                       "configuration values) and past incident postmortems. Use the main symptoms as the query, "
                       "e.g. 'orders PoolTimeout postgres reachable' or 'payments redis TimeoutError'. "
                       "Results are hints: always VERIFY them with the other tools.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string"},
            "limit": {"type": "integer", "description": "Number of results (default 3, max 5)."}},
            "required": ["query"]}}},
]