"""FACTORY FLOOR — reports the factory to the organisers' big screen (reporting guide, 12 Dec).

POST <floor.url> with "Authorization: Bearer <token>", small JSON, at most 30 a minute:
  pipeline            at the start of a job: our stage names, in order
  heartbeat           every 60 s, and straight away when the stage or status changes
  human_intervention  each time a person answered, paused, stopped or sent a change (running total)
  done                once, when the job is finished (compulsory: the finish time is the first done)

It runs on a timer OUTSIDE the agent loop (a thread in the dashboard and in `factory run`; a lock file lets
exactly one of them send). It reads only files: runs/control/job.json (written by `factory run`), the latest
run's state.json / events.jsonl / llm_calls.jsonl, runs/control/question.json and the pause flag.
Every send is caught: a report can never crash the factory (5 s timeout). Zero tokens.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from .config import ROOT

RUNS = ROOT / "runs"


class _Ctl:
    """Paths inside the control folder, resolved at use time so they follow control.CONTROL (tests move it)."""
    def __truediv__(self, name):
        from . import control
        return control.CONTROL / name

    def mkdir(self, **kw):
        from . import control
        control.CONTROL.mkdir(**kw)


CTL = _Ctl()


def _path(name: str) -> Path:
    return CTL / name
STATUSES = ("working", "blocked", "waiting_on_human", "done")
# station events that are part of another stage on the screen
ALIAS = {"commit": "build", "rollback": "build", "test": "build", "change": "build", "verify": "final",
         "question": "analyst", "arbiter": "final", "services": "baseline", "checkout": "scout", "done": "deliver"}


# ── job and interventions (written by the factory and the operator levers) ───────────────────────────────
def _read(p: Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _job_file() -> Path:
    """FLOOR_JOB_FILE lets a rehearsal keep its job away from the live reporter (default job.json)."""
    return _path(os.environ.get("FLOOR_JOB_FILE") or "job.json")


def job() -> dict:
    return _read(_job_file(), {})


def job_start(label: str, stages: list[str], repo: str = "") -> dict:
    """`factory run` calls this once per job (a request, a document, or a GitHub issue)."""
    CTL.mkdir(parents=True, exist_ok=True)
    old = job()
    if old and not old.get("finished"):   # the last job never ended: this start is a restart by a person
        note_intervention("restart", f"factory restarted after: {old.get('label', '')[:80]}")
    j = {"id": time.strftime("%Y%m%d-%H%M%S"), "started": time.time(), "label": label[:200],
         "stages": stages, "repo": repo, "finished": None, "outcome": None, "message": "", "done_sent": False}
    _job_file().write_text(json.dumps(j, indent=2), encoding="utf-8")
    return j


def job_end(outcome: str, message: str) -> None:
    j = job()
    if not j:
        return
    j.update(finished=time.time(), outcome=outcome, message=message[:300])
    _job_file().write_text(json.dumps(j, indent=2), encoding="utf-8")


def note_intervention(kind: str, message: str) -> None:
    """Honest running total of times a person typed, approved or fixed something (the guide: 'we check')."""
    try:
        CTL.mkdir(parents=True, exist_ok=True)
        with _path("interventions.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.time(), "kind": kind, "message": message[:200]}) + "\n")
    except OSError:
        pass


COUNT_FROM = "00:00"   # floor.count_from: practice before the reveal is not an intervention on the problem


def _day() -> float:
    """The running total counts every job since floor.count_from today (e.g. the 14:00 reveal)."""
    t = time.localtime()
    hh, mm = (int(x) for x in (COUNT_FROM or "00:00").split(":")[:2])
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, hh, mm, 0, 0, 0, -1))


def interventions(since: float | None = None) -> list[dict]:
    since = _day() if since is None else since
    try:
        rows = [json.loads(x) for x in _path("interventions.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    except (OSError, ValueError):
        return []
    return [r for r in rows if r.get("ts", 0) >= since]


# ── what to report ───────────────────────────────────────────────────────────────────────────────────────
def stages_for(cfg: dict) -> list[str]:
    from .pipeline import DEFAULT_PIPELINE
    line = [s for s in (cfg.get("pipeline") or DEFAULT_PIPELINE) if s != "checkout"]
    out = []
    for s in ["intake", *line]:
        s = s[:30]
        if s not in out:
            out.append(s)
    return out[:20]


def _runs_since(t0: float) -> list[Path]:
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(t0 - 2))
    out = []
    for p in RUNS.glob("*"):
        name = p.name.removeprefix("backlog-")
        if p.is_dir() and re.match(r"^\d{8}-\d{6}$", name) and name >= stamp:
            out.append(p)
    return sorted(out, key=lambda p: p.name.removeprefix("backlog-"))


def _usage(dirs: list[Path], cfg: dict) -> dict:
    by: dict[str, list[int]] = {}
    calls = 0
    for d in dirs:
        try:
            lines = (d / "llm_calls.jsonl").read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for ln in lines:
            try:
                c = json.loads(ln)
            except ValueError:
                continue
            if "prompt_tokens" not in c:
                continue
            calls += 1
            m = by.setdefault(c.get("model", "?"), [0, 0])
            m[0] += int(c.get("prompt_tokens") or 0)
            m[1] += int(c.get("completion_tokens") or 0)
    price = cfg.get("pricing") or {}
    rows = []
    for model, (i, o) in sorted(by.items()):
        pin, pout = price.get(model) or price.get("default") or [0, 0]
        rows.append({"model": model, "input_tokens": i, "output_tokens": o,
                     "cost_usd": round((i * pin + o * pout) / 1e6, 4)})
    return {"llm_calls": calls, "by_model": rows}


def _links(cfg: dict, repo_link: str = "") -> dict:
    """Up to 5 URLs on the tile: the problem repo being worked on (repo) and the factory's own public repo."""
    f = cfg.get("floor") or {}
    out = {}
    if repo_link:
        out["repo"] = repo_link
    from .config import expand
    fac = expand(str(f.get("factory_repo") or "")).strip()   # "${FACTORY_REPO_URL}" comes from .env
    if fac and "${" not in fac and fac.startswith("http"):
        out["factory"] = fac
        out.setdefault("repo", fac)   # before a job: the tile's repo link is the factory itself
    return out


def _repo_link(cfg: dict) -> str:
    try:
        repo = (ROOT / (job().get("repo") or cfg["target"]["repo"])).resolve()
        url = subprocess.run(["git", "remote", "get-url", "origin"], cwd=repo, capture_output=True, text=True,
                             timeout=10).stdout.strip()
    except Exception:
        return ""
    url = re.sub(r"^https://[^@/]+@", "https://", url)               # never send credentials
    m = re.match(r"^git@github\.com:(.+?)(?:\.git)?$", url)
    if m:
        url = f"https://github.com/{m.group(1)}"
    return url.removesuffix(".git") if url.startswith("https://") else ""


def snapshot(cfg: dict) -> dict | None:
    """The heartbeat for the current job, or None when no job has started."""
    j = job()
    if not j:
        return None
    stages = j.get("stages") or stages_for(cfg)
    dirs = _runs_since(j["started"])
    runs = [d for d in dirs if not d.name.startswith("backlog-") and (d / "state.json").exists()]
    st = _read(runs[-1] / "state.json", {}) if runs else {}
    ev = []
    if runs:
        try:
            ev = [json.loads(x) for x in (runs[-1] / "events.jsonl").read_text(encoding="utf-8").splitlines()[-30:]]
        except (OSError, ValueError):
            ev = []
    raw = ALIAS.get(st.get("station"), st.get("station")) if st else "intake"
    lower = [s.lower() for s in stages]
    stage = raw if raw and raw.lower() in lower else None
    if stage is None:   # an event name that is not a stage (operator, error…): the last stage that was
        for e in reversed(ev):
            s = ALIAS.get(e.get("station"), e.get("station"))
            if s and s.lower() in lower:
                stage = s
                break
    stage = stage or stages[0]
    q = (CTL / "question.json").exists()
    last_ev = max((d / "events.jsonl").stat().st_mtime for d in runs) if runs else j["started"]
    if j.get("finished"):
        status = "blocked" if str(j.get("outcome", "")).startswith("error") else "done"
    elif q or (CTL / "pause").exists():
        status = "waiting_on_human"
    elif time.time() - last_ev > 600:
        status = "blocked"   # nothing has happened for 10 minutes
    else:
        status = "working"
    now = ""
    if q:
        qd = _read(CTL / "question.json", {})
        n = len(qd.get("questions") or [1])
        now = f"Waiting for a person to answer {n} question(s) on the dashboard (recommended options in under 2 min)"
    elif j.get("finished"):
        now = j.get("message") or f"Finished: {j.get('outcome')}"
    elif ev:
        e = ev[-1]
        now = f"{e.get('station', '')}: {e.get('message', '')}"
    else:
        now = f"Starting: {j.get('label', '')}"
    t = st.get("tests") or {}
    passed, total = int(t.get("passed") or 0), int(t.get("total") or 0)
    plan = st.get("plan") or []
    hb = {"type": "heartbeat", "stage": stage, "status": status, "now": now[:200],
          "progress": {"done": sum(1 for p in plan if p.get("done")), "total": len(plan)},
          "tests": {"passed": passed, "failed": max(0, total - passed)},
          "agents_active": 1 if status == "working" else 0,
          "human_interventions": len(interventions()),
          "usage": _usage(dirs, cfg)}
    links = _links(cfg, _repo_link(cfg))
    if links:
        hb["links"] = links
    return hb


# ── sending ──────────────────────────────────────────────────────────────────────────────────────────────
def _conf(cfg: dict) -> tuple[str, str]:
    from .config import expand
    f = cfg.get("floor") or {}
    url = expand(f.get("url") or "").strip()
    tok = os.environ.get(f.get("token_env") or "FLOOR_TOKEN", "")
    return url, tok


def send(cfg: dict, event: dict) -> int:
    """One POST. Returns the HTTP code (0 = not sent). Never raises."""
    url, tok = _conf(cfg)
    if not url:
        return 0
    body = json.dumps(event).encode()[:32_000]
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json", "User-Agent": "aisolate-software-factory/1.0",   # Python's default
        **({"Authorization": f"Bearer {tok}"} if tok else {})})                                # UA gets a 403
    code, reply = 0, ""
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            code, reply = r.status, r.read(400).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        code, reply = e.code, e.read(400).decode("utf-8", "replace")
    except Exception as e:   # a report must never crash the factory
        reply = str(e)[:200]
    try:
        with _path("floor.log").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.strftime("%H:%M:%S"), "type": event.get("type"), "stage": event.get("stage"),
                                "status": event.get("status"), "code": code, "reply": reply[:300]}) + "\n")
    except OSError:
        pass
    return code


def _own_lock(me: str) -> bool:
    """Exactly one reporter sends: the dashboard's and the run's threads share this lock."""
    lk = _read(_path("floor.lock"), {})
    if lk.get("owner") not in (None, me) and time.time() - lk.get("ts", 0) < 15:
        return False
    try:
        CTL.mkdir(parents=True, exist_ok=True)
        _path("floor.lock").write_text(json.dumps({"owner": me, "ts": time.time()}), encoding="utf-8")
    except OSError:
        return False
    return True


class Reporter:
    def __init__(self, cfg: dict, every_s: float | None = None):
        self.cfg = cfg
        global COUNT_FROM
        COUNT_FROM = str((cfg.get("floor") or {}).get("count_from") or "00:00")
        self.every = float(every_s or (cfg.get("floor") or {}).get("interval_s", 60))
        self.me = f"{os.getpid()}-{id(self)}"
        self.job_id = None
        self.last = 0.0
        self.last_key = None
        self.seen_human = 0
        self._stop = threading.Event()

    def tick(self) -> None:
        if not _conf(self.cfg)[0] or not _own_lock(self.me):
            return
        j = job()
        if not j:   # no job yet today: the tile shows the factory is up and waiting for one (never 'done')
            if self.job_id != "idle":
                code = send(self.cfg, {"type": "pipeline", "stages": stages_for(self.cfg), "stage": "intake"})
                if not 200 <= code < 300:
                    return            # stages not accepted: try again next tick (heartbeats need them first)
                self.job_id, self.last = "idle", 0.0
            if time.time() - self.last >= self.every:
                idle = str((self.cfg.get("floor") or {}).get("idle_status") or "done")
                idle = idle if idle in ("working", "waiting_on_human", "done") else "done"
                send(self.cfg, {"type": "heartbeat", "stage": "intake", "status": idle,
                                "now": "No job running — ready for the problem statement", "agents_active": 0,
                                **({"links": _links(self.cfg)} if _links(self.cfg) else {}),
                                "human_interventions": len(interventions()), "tests": {"passed": 0, "failed": 0},
                                "usage": {"llm_calls": 0, "by_model": []}})
                self.last = time.time()
            return
        if j["id"] != self.job_id:        # a new job: tell the screen our stages first
            code = send(self.cfg, {"type": "pipeline", "stages": j.get("stages") or stages_for(self.cfg), "stage": "intake"})
            if not 200 <= code < 300:
                return            # not accepted: try again next tick
            self.job_id, self.last_key, self.last = j["id"], None, 0.0   # the new job's first beat goes at once
            self.seen_human = len(interventions())
        hb = snapshot(self.cfg)
        if hb is None:
            return
        humans = interventions()
        for h in humans[self.seen_human:]:
            send(self.cfg, {"type": "human_intervention", "message": f"{h['kind']}: {h['message']}"[:200],
                            "human_interventions": len(humans)})
        self.seen_human = len(humans)
        if hb["status"] == "done" and not j.get("done_sent"):
            msg = j.get("message") or "Finished"
            send(self.cfg, {"type": "done", "message": msg[:200], **({"links": hb["links"]} if "links" in hb else {}),
                            "usage": hb["usage"], "tests": hb["tests"]})
            j["done_sent"] = True
            _job_file().write_text(json.dumps(j, indent=2), encoding="utf-8")
            self.last, self.last_key = time.time(), (hb["stage"], hb["status"])
            return
        key = (hb["stage"], hb["status"])
        if time.time() - self.last >= self.every or (key != self.last_key and time.time() - self.last >= 3):
            send(self.cfg, hb)
            self.last, self.last_key = time.time(), key

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:   # never let reporting take anything down
                pass
            self._stop.wait(3)

    def start(self) -> "Reporter":
        threading.Thread(target=self.run, daemon=True, name="factory-floor").start()
        return self

    def stop(self) -> None:
        self._stop.set()
