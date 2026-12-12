"""The run's memory and voice.

  runs/<id>/state.json      — live snapshot (dashboard reads this)
  runs/<id>/events.jsonl    — append-only log of everything that happened (audit trail)
  runs/<id>/status.md       — the organisers' status block + details, rewritten on every event
  runs/<id>/status_log.md   — every heartbeat status block, appended (proves it kept reporting)
  runs/<id>/handoffs/       — one note per station: what it received, what it produced, why
  runs/<id>/llm_calls.jsonl — every model call with tokens (written by the gateway)
  runs/STATUS.md            — always the latest status of the latest run (fixed path for judges)

Status is built from data by a template, never by an AI: honest numbers, zero tokens.
A heartbeat thread rewrites it every few minutes even while a model call hangs.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from .config import ROOT


class Run:
    def __init__(self, request: str, repo: Path, cfg: dict | None = None):
        self.cfg = cfg or {}
        self.id = time.strftime("%Y%m%d-%H%M%S")
        self.dir = ROOT / "runs" / self.id
        (self.dir / "handoffs").mkdir(parents=True, exist_ok=True)
        self.t0 = time.time()
        self.gateway = None  # attached by the pipeline so status can show live tokens/cost
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._handoff_n = 0
        st = self.cfg.get("status", {})
        self.state = {
            "run_id": self.id, "team": st.get("team", "software-factory"),
            "request": request, "repo": str(repo),
            "station": "starting", "outcome": None,
            "started": time.strftime("%Y-%m-%d %H:%M:%S"),
            "task": {"n": 0, "of": 0, "name": ""},
            "tests": {"baseline": None, "latest": None, "passed": 0, "total": 0},
            "commits": 0, "stuck_on": "nothing", "attempts": [], "criteria": [], "plan": [],
            "tokens": {}, "tokens_by_role": {}, "cost_usd": 0.0, "elapsed_s": 0, "worker": None,
            "feature": cfg.get("status", {}).get("backlog", ""),
        }

    # ── recording ───────────────────────────────────────────────────────────
    def event(self, station: str, message: str, **data) -> None:
        with self._lock:
            self.state["station"] = station
            rec = {"ts": time.strftime("%H:%M:%S"), "station": station, "message": message, **data}
            with (self.dir / "events.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec) + "\n")
            tok = self._tokens()
            print(f"[{rec['ts']}] {station:<9} {message}   "
                  f"(tokens: {tok.get('prompt_tokens', 0) + tok.get('completion_tokens', 0):,})", flush=True)
            self.save()

    def handoff(self, station: str, received: str, produced: str, why: str) -> None:
        """'Every handoff is written down. You can see who did what, and why.'"""
        with self._lock:
            self._handoff_n += 1
            path = self.dir / "handoffs" / f"{self._handoff_n:02d}-{station}.md"
            path.write_text(f"# {station}\n\n## Received\n{received}\n\n## Produced\n{produced}\n\n"
                            f"## Why\n{why}\n", encoding="utf-8")

    def set_task(self, n: int, of: int, name: str) -> None:
        self.state["task"] = {"n": n, "of": of, "name": name}

    def set_tests(self, res, label: str = "latest") -> None:
        self.state["tests"][label] = res.summary()
        self.state["tests"]["passed"] = res.passed
        self.state["tests"]["total"] = res.passed + res.failed

    def stuck(self, why: str = "nothing") -> None:
        self.state["stuck_on"] = why

    def save(self) -> None:
        with self._lock:
            self.state["tokens"] = self._tokens()
            if self.gateway:
                self.state["tokens_by_role"] = dict(self.gateway.by_role)
                self.state["cost_usd"] = self.gateway.cost_usd()
            self.state["elapsed_s"] = round(time.time() - self.t0)
            (self.dir / "state.json").write_text(json.dumps(self.state, indent=2), encoding="utf-8")
            report = self.status_report()
            (self.dir / "status.md").write_text(report, encoding="utf-8")
            (ROOT / "runs" / "STATUS.md").write_text(report, encoding="utf-8")

    def push_status(self, block: str | None = None, final: bool = False) -> None:
        """Gap C: send the status to wherever the organisers want it (Slack / Teams / any URL), in the
        background — a slow or broken endpoint never delays the factory. Config: status.push."""
        targets = (self.cfg.get("status") or {}).get("push") or []
        if not targets:
            return
        from .status_push import send
        block = block or self.status_block()
        snap = {k: self.state.get(k) for k in ("team", "run_id", "station", "task", "tests", "commits",
                                                 "cost_usd", "stuck_on", "outcome", "feature")}
        snap["tokens"] = sum(self._tokens().get(k, 0) for k in ("prompt_tokens", "completion_tokens"))
        snap["final"] = final
        threading.Thread(target=send, args=(targets, block, snap, self.dir), daemon=True).start()

    def _tokens(self) -> dict:
        return dict(self.gateway.totals) if self.gateway else {}

    # ── heartbeat: report every few minutes without being asked ────────────
    def start_heartbeat(self) -> None:
        every = max(15, int(float(self.cfg.get("status", {}).get("interval_min", 5)) * 60))

        def beat():
            while not self._stop.wait(every):
                with self._lock:
                    self.save()
                    block = self.status_block()
                    with (self.dir / "status_log.md").open("a", encoding="utf-8") as f:
                        f.write(block + "\n\n")
                print("\n" + block + "\n", flush=True)
                self.push_status(block)

        threading.Thread(target=beat, daemon=True, name="status-heartbeat").start()

    def stop_heartbeat(self) -> None:
        self._stop.set()

    # ── the organisers' status shape (same for every team) ─────────────────
    def status_block(self) -> str:
        s, t = self.state, self.state["task"]
        tok = s["tokens"]
        total_tok = tok.get("prompt_tokens", 0) + tok.get("completion_tokens", 0)
        task = f"{t['n']} of {t['of']} · {t['name']}" if t["of"] else "planning"
        tests = (f"{s['tests']['passed']} of {s['tests']['total']} passing"
                 if s["tests"]["total"] else "not run yet")
        backlog = self.cfg.get("status", {}).get("backlog")
        return "\n".join([
            f"# status · team {s['team']} · {time.strftime('%H:%M')}",
            *([f"feature:   {backlog}"] if backlog else []),
            f"task:      {task}",
            f"station:   {s['station']}",
            f"tests:     {tests}",
            f"commits:   {s['commits']} so far",
            f"cost:      ${s['cost_usd']:.2f} so far · {total_tok:,} tokens",
            f"stuck on:  {s['stuck_on']}",
        ])

    def status_report(self) -> str:
        s = self.state
        by_role = ", ".join(f"{r} {n:,}" for r, n in sorted(s["tokens_by_role"].items(), key=lambda x: -x[1]))
        lines = [
            "```", self.status_block(), "```", "",
            f"**Run** {s['run_id']} · **outcome** {s['outcome'] or 'in progress'} · "
            f"**elapsed** {s['elapsed_s'] // 60}m {s['elapsed_s'] % 60}s · **worker** {s['worker']}", "",
            "## Request", s["request"], "",
            "## Acceptance criteria",
            *([f"- **{c['id']}** {c['text']}" for c in s["criteria"]] or ["- (not yet analysed)"]), "",
            "## Plan",
            *([f"- [{'x' if p.get('done') else ' '}] {p['id']}. {p['title']}" + (f" · {p['tokens']:,} tokens" if p.get("tokens") else "")
               for p in s["plan"]] or ["- (not yet planned)"]), "",
            "## Tests",
            f"- Baseline (before any change): {s['tests']['baseline'] or 'not run yet'}",
            f"- Latest: {s['tests']['latest'] or 'not run yet'}", "",
            "## Attempts",
            *[f"- task {a.get('task', '-')} #{a['n']} ({a.get('worker', '')}): {a['result']}" for a in s["attempts"]], "",
            "## Cost",
            f"- ${s['cost_usd']:.4f} · tokens by role: {by_role or 'none yet'}",
        ]
        return "\n".join(lines) + "\n"
