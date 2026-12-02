"""
CHAOS CONTROLLER for the UI's "Break" buttons (demo mode).

Why a separate little server ON YOUR LAPTOP? Breaking things needs `docker compose`
(stop containers, redeploy with bad config...). That works from your laptop's terminal,
not from inside a container. So the browser page talks to this tiny server, and the
server runs exactly the same chaos code as `python chaos/chaos.py run ...`
(same faults, same answer key).

Start it in its own terminal, from the project folder:
    python chaos/chaos_server.py
It listens only on 127.0.0.1:8090 (your own laptop), never on the network.

    GET  /status                 faults, the running fault, its log
    POST /run/<fault>?duration=N  break something (one fault at a time)
    POST /recover                end the running fault now, or heal everything
    POST /worker/kill            crash the AI worker (durability demo)
    POST /worker/start           bring the worker back
"""
import json
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import chaos

HOST, PORT = "127.0.0.1", 8090
_state = {"running": None, "last": None}   # what is happening now / what happened last
_lock = threading.Lock()
_stop = threading.Event()


def _run(fault: chaos.Fault, duration: int) -> None:
    entry = {"fault": fault.name, "description": fault.description, "duration": duration,
             "started": time.time(), "ends": time.time() + duration, "log": [], "error": None, "record": None}
    with _lock:
        _state["running"] = entry

    def say(line: str) -> None:
        entry["log"] = (entry["log"] + [line.strip()])[-12:]

    try:
        entry["record"] = chaos.execute(fault, duration, stop=_stop, say=say)
    except BaseException as e:  # noqa: BLE001  (chaos uses sys.exit for docker errors)
        entry["error"] = str(e) or type(e).__name__
        traceback.print_exc()
    finally:
        with _lock:
            _state["running"], _state["last"] = None, entry
        _stop.clear()


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")  # the UI page (localhost:8080) may call us
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self) -> None:  # browser "preflight" check
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()

    def do_GET(self) -> None:
        if self.path in ("/", "/favicon.ico"):  # someone opened this server in a browser
            return self._send(200, {"message": "This is the chaos controller, not the website. "
                                               "Open the console at http://localhost:8080 instead."})
        if self.path.startswith("/status"):
            with _lock:
                running = dict(_state["running"]) if _state["running"] else None
                last = _state["last"]
            if running:
                running["seconds_left"] = max(0, round(running["ends"] - time.time()))
            faults = [{"name": f.name, "service": f.root_cause_service, "category": f.root_cause_category,
                       "description": f.description} for f in chaos.FAULTS.values()]
            return self._send(200, {"faults": faults, "running": running, "last": last})
        self._send(404, {"error": "not found"})

    def do_POST(self) -> None:
        url = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(url.query)
        parts = url.path.strip("/").split("/")
        try:
            if parts[0] == "run" and len(parts) == 2:
                fault = chaos.FAULTS.get(parts[1])
                if fault is None:
                    return self._send(404, {"error": f"unknown fault {parts[1]}"})
                with _lock:
                    if _state["running"]:
                        return self._send(409, {"error": f"{_state['running']['fault']} is still running"})
                duration = max(30, min(900, int(query.get("duration", ["240"])[0])))
                threading.Thread(target=_run, args=(fault, duration), daemon=True).start()
                return self._send(202, {"started": fault.name, "duration": duration})
            if parts == ["recover"]:
                if _state["running"]:
                    _stop.set()  # the running fault heals itself and still writes its answer key
                    return self._send(202, {"recovering": _state["running"]["fault"]})
                threading.Thread(target=chaos.recover_all, daemon=True).start()
                return self._send(202, {"recovering": "everything"})
            if parts == ["worker", "kill"]:
                chaos.compose("kill", "incident-worker")
                return self._send(200, {"worker": "killed"})
            if parts == ["worker", "start"]:
                chaos.compose("start", "incident-worker")
                return self._send(200, {"worker": "started"})
        except BaseException as e:  # noqa: BLE001
            return self._send(500, {"error": str(e) or type(e).__name__})
        self._send(404, {"error": "not found"})

    def log_message(self, fmt, *args) -> None:  # keep the terminal quiet except for real events
        if not self.path.startswith("/status"):
            super().log_message(fmt, *args)


if __name__ == "__main__":
    print(f"Chaos controller on http://{HOST}:{PORT} (the UI's Break buttons use it). Ctrl+C to stop.")
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
