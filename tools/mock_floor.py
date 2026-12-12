"""A stand-in for the organisers' Factory Floor server, checking messages the way the reporting guide says.

    uv run python tools/mock_floor.py [port]        # default 8787; prints every message it accepts or rejects
    FLOOR_URL=http://localhost:8787/v1/events  FLOOR_TOKEN=test  (in .env) to point the factory at it
Replies like the real one: 202 accepted, 400 with a problems list, 401 no token, 429 over 30 a minute.
"""
import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STATE = {"stages": [], "stage": None, "status": None, "times": [], "done_at": None}
TYPES = {"heartbeat", "pipeline", "stage_change", "human_intervention", "artifact", "done"}


def check(ev: dict) -> list[str]:
    p = []
    if ev.get("type") not in TYPES:
        p.append(f"type must be one of {sorted(TYPES)}")
    st = ev.get("stages")
    if st is not None:
        if not (isinstance(st, list) and 1 <= len(st) <= 20) or len(set(map(str.lower, st))) != len(st) \
                or any(len(x) > 30 for x in st):
            p.append("stages: 1 to 20 names, each up to 30 characters, no repeats")
    stages = [s.lower() for s in (st or STATE["stages"])]
    if ev.get("stage") is not None and ev["stage"].lower() not in stages:
        p.append(f"stage {ev['stage']!r} is not in your stages")
    if ev.get("status") is not None and ev["status"] not in ("working", "blocked", "waiting_on_human", "done"):
        p.append("status must be working, blocked, waiting_on_human or done")
    if len(str(ev.get("now", ""))) > 200:
        p.append("now: max 200 characters")
    if len(ev.get("links") or {}) > 5:
        p.append("links: up to 5")
    return p


class H(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n)
        if not self.headers.get("Authorization", "").startswith("Bearer ") or self.headers["Authorization"] == "Bearer ":
            return self.reply(401, {"error": "token missing or wrong"})
        now = time.time()
        STATE["times"] = [t for t in STATE["times"] if now - t < 60] + [now]
        if len(STATE["times"]) > 30:
            return self.reply(429, {"error": "too many messages"})
        if n > 32 * 1024:
            return self.reply(400, {"problems": ["body over 32 KB"]})
        try:
            ev = json.loads(raw)
        except ValueError:
            return self.reply(400, {"problems": ["not JSON"]})
        probs = check(ev)
        if probs:
            print(time.strftime("%H:%M:%S"), "REJECTED", ev.get("type"), probs, flush=True)
            return self.reply(400, {"problems": probs})
        if ev.get("stages"):
            STATE["stages"] = ev["stages"]
        STATE["stage"] = ev.get("stage", STATE["stage"])
        STATE["status"] = "done" if ev["type"] == "done" else ev.get("status", STATE["status"])
        if ev["type"] == "done" and not STATE["done_at"]:
            STATE["done_at"] = time.strftime("%H:%M:%S")
        if STATE["status"] == "working" and ev["type"] != "done":
            STATE["done_at"] = None
        print(time.strftime("%H:%M:%S"), "202", json.dumps(ev)[:400], flush=True)
        self.reply(202, {"stage": STATE["stage"], "status": STATE["status"], "stages": STATE["stages"],
                         "finished": STATE["done_at"]})

    def reply(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8787
    print(f"mock Factory Floor on http://localhost:{port}/v1/events", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
