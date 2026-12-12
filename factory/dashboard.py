"""DASHBOARD — the control screen (`factory dashboard`). Reads the run files the factory already writes,
so it adds zero tokens and zero time to the factory. Python standard library only.

  GET  /                 the page (factory/web/dashboard.html)
  GET  /api/state        everything the page shows, incl. computed "what do I need to do?" advice
  GET  /file?p=<path>    a file under runs/ (screenshots, verification.md, review.md…)
  POST /api/control      {"action": "pause" | "resume" | "stop" | "unstop"}
  POST /api/answer       {"id": "...", "answer": "..."}   answer the factory's question
  POST /api/change       {"text": "..."}                  hand a client change to the running factory
  GET  /api/settings     the configuration (Settings tab); POST /api/settings changes factory.local.yaml
"""
from __future__ import annotations

import json
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import control
from .config import ROOT, load_config

RUNS = ROOT / "runs"
PAGE = Path(__file__).parent / "web" / "dashboard.html"
STATIONS = ["scout", "baseline", "analyst", "planner", "tester", "build", "ui_check", "review", "final", "deliver"]
ALIAS = {"commit": "build", "rollback": "build", "test": "build", "change": "build", "verify": "final",
         "question": "analyst", "operator": None, "services": "baseline", "checkout": "scout", "done": "deliver"}


def _cfg(profile: str | None) -> dict:
    cfg = load_config()
    if profile:
        import yaml

        def merge(a, b):
            for k, v in b.items():
                a[k] = merge(a.get(k, {}), v) if isinstance(v, dict) and isinstance(a.get(k), dict) else v
            return a
        merge(cfg, yaml.safe_load(Path(profile).read_text(encoding="utf-8")) or {})
        from .config import apply_local
        apply_local(cfg)
    return cfg


def _jsonl(path: Path, last: int | None = None) -> list[dict]:
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    out = []
    for ln in lines[-last:] if last else lines:
        try:
            out.append(json.loads(ln))
        except ValueError:
            pass
    return out


def _latest_run(run_id: str | None) -> Path | None:
    if run_id and (RUNS / run_id / "state.json").exists():
        return RUNS / run_id
    runs = [p for p in RUNS.glob("20*-*") if (p / "state.json").exists()]
    return max(runs, key=lambda p: (p / "state.json").stat().st_mtime) if runs else None


def _llm_health(calls: list[dict]) -> dict:
    now = time.time()
    prov: dict[str, dict] = {}
    for c in calls:
        name = c.get("provider")
        if not name:
            continue
        p = prov.setdefault(name, {"calls": 0, "errors": 0, "rate_limits_10m": 0, "errors_10m": 0,
                                   "circuit_open_until": 0, "last_ok": "", "latency": []})
        try:
            age = now - datetime.fromisoformat(c.get("ts", "")).timestamp()
        except ValueError:
            age = 1e9
        if "event" in c and "circuit open" in c["event"]:
            secs = int("".join(ch for ch in c["event"].split("for")[-1] if ch.isdigit()) or 300)
            p["circuit_open_until"] = max(p["circuit_open_until"], now - age + secs)
        elif "error" in c:
            p["errors"] += 1
            if age < 600:
                p["errors_10m"] += 1
                if "429" in c["error"] or "rate" in c["error"].lower():
                    p["rate_limits_10m"] += 1
        elif "prompt_tokens" in c or "calls" in c:
            p["calls"] += 1
            p["last_ok"] = c.get("ts", "")[11:19]
            if c.get("latency_s"):
                p["latency"].append(c["latency_s"])
    for p in prov.values():
        lat = p.pop("latency")
        p["avg_latency_s"] = round(sum(lat[-20:]) / len(lat[-20:]), 1) if lat else None
        p["cooling_down_s"] = max(0, int(p.pop("circuit_open_until") - now))
    return prov


def _backlog(run_id: str | None, run_mtime: float = 0.0) -> dict | None:
    """The requirements document's feature list (+ product, deferred, its clarity review). With no run yet
    (first feature not started), the newest backlog still in progress — so the backlog review is visible."""
    for b in sorted(RUNS.glob("backlog-*"), key=lambda p: p.stat().st_mtime, reverse=True)[:3]:
        pj = b / "progress.json"
        if not pj.exists():
            continue
        try:
            d = json.loads(pj.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        mine = any(f.get("run") == run_id and run_id for f in d["features"])
        active = any(f.get("status") in ("running", "waiting") for f in d["features"]) and time.time() - pj.stat().st_mtime < 6 * 3600
        newer = b.stat().st_mtime > run_mtime or (b / "backlog.json").exists() and (b / "backlog.json").stat().st_mtime > run_mtime
        if mine or (active and (run_id is None or newer or any(f.get("status") == "running" for f in d["features"]))):
            d["dir"] = b.name
            try:
                bj = json.loads((b / "backlog.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                bj = {}
            from .clarify import summary
            d["product"], d["deferred"], d["stack"] = bj.get("product", ""), bj.get("deferred", []), bj.get("stack", "")
            c = bj.get("clarify")
            d["clarify"] = {**c, "summary": summary(c)} if c else None
            d["requests"] = {f["id"]: f.get("request", "") for f in bj.get("features", [])}
            return d
    return None


def _clock(cfg: dict) -> list[dict]:
    now = datetime.now()
    out = []
    for hhmm, label in ((cfg.get("dashboard") or {}).get("clock") or {}).items():
        try:
            h, m = map(int, str(hhmm).split(":"))
        except ValueError:
            continue
        t = now.replace(hour=h, minute=m, second=0, microsecond=0)
        out.append({"at": f"{h:02d}:{m:02d}", "label": label, "in_min": round((t - now).total_seconds() / 60)})
    return out


def _timing(cfg: dict) -> dict:
    """Competition timings (factory.yaml dashboard:, editable on the Settings tab) — nothing hard-coded."""
    d = cfg.get("dashboard") or {}
    g = lambda k, v: float(d.get(k, v) or v)  # noqa: E731
    return {"warn": g("warn_before_min", 25), "stop": g("stop_before_min", 15), "urgent": g("urgent_before_min", 5),
            "stale_s": 60 * g("stale_min", 10)}


def _advice(st: dict, ev: list[dict], llm: dict, live: bool, cfg: dict, ctl: dict, clock: list[dict]) -> list[dict]:
    """Turn raw signals into 'what do I need to do?' — plain rules, zero tokens."""
    a = []
    T = _timing(cfg)
    # key: a stable name for an alert whose wording changes (a countdown), so "acknowledge" sticks (12 Dec)
    add = lambda lvl, msg, act="No action.", key=None: a.append(  # noqa: E731
        {"level": lvl, "msg": msg, "action": act, **({"key": key} if key else {})})
    b = cfg.get("budgets", {})
    tok = st.get("tokens", {})
    total = tok.get("prompt_tokens", 0) + tok.get("completion_tokens", 0)
    L = ctl.get("launch") or {}
    if ctl.get("question"):
        q = ctl["question"]
        if q.get("kind") == "batch":
            add("red", f"The factory needs {len(q.get('questions') or [])} decision(s) before building.",
                "Open the Requirements tab and answer — otherwise it continues with the recommended options.")
        else:
            add("red", f"The factory is asking: {q.get('question', '')}",
                f"Answer it below — otherwise it proceeds with “{q.get('default', '')}”.")
    if L.get("running") and not live:
        add("amber", f"The factory is starting up (since {L.get('started')}): "
            + ("scaffolding the project and splitting the document into features." if L.get("mode") == "document"
               else "scanning the codebase."), "No action — this screen switches to the new run when it begins.")
    if ctl.get("stop"):
        add("amber", "Stop & deliver is ON — no new tasks or features will start.", "Click “Undo stop” to continue normally.")
    if ctl.get("pause"):
        add("amber", "The factory is PAUSED at a safe point.", "Click “Resume” when ready.")
    if st.get("outcome") and not (L.get("running") and not live):
        ok = st["outcome"] == "success"
        add("green" if ok else "amber", f"Run finished: {st['outcome'][:140]}",
            "Open the PR / verification below." if ok else "Check verification and the parked tests; the repo is at the last green commit.")
    elif not live and not L.get("running"):
        add("red", f"No update from the factory for over {T['stale_s'] / 60:g} minutes.",
            "Check the terminal. If it crashed: restart (backlog: --start-feature N). Commits so far are safe.")
    up = [n for n, p in llm.items() if not p["cooling_down_s"]]
    for n, p in llm.items():
        if p["cooling_down_s"]:
            add("amber" if up else "red", f"{n} is cooling down for {p['cooling_down_s'] // 60 + 1} min after timeouts.",
                "No action — other providers are covering." if up else "All providers down: check `factory doctor` / keys.",
                key=f"cooling:{n}")
        elif p["rate_limits_10m"] >= 3:
            add("green", f"{n}: {p['rate_limits_10m']} rate-limit hits in 10 min — keys rotate, next provider takes over.")
    cap = b.get("max_run_tokens")
    if cap and total > 0.8 * cap:
        add("amber", f"Token budget {total:,} of {cap:,} ({100 * total // cap}%).",
            "No action — the factory skips remaining tasks at 100% and delivers what is green.")
    wall = b.get("run_wall_clock_min")
    if wall and st.get("elapsed_s", 0) > 0.8 * wall * 60 and not st.get("outcome"):
        add("amber", f"Run time {st['elapsed_s'] // 60} of {wall} min.", "No action — it wraps up at the limit.")
    stuck = st.get("stuck_on", "nothing")
    rollbacks = sum(1 for e in ev[-12:] if e.get("station") == "rollback")
    if rollbacks >= 4 and not st.get("outcome"):
        add("amber", f"{rollbacks} rollbacks recently — the coder is struggling ({stuck[:80]}).",
            "No action — attempts are capped; the task will be skipped and the repo stays green.")
    for c in clock:
        if 0 <= c["in_min"] <= max(T["warn"], T["stop"]):
            freeze = "freeze" in c["label"].lower()
            add("red" if (c["in_min"] <= T["stop"] and freeze) or c["in_min"] <= T["urgent"] else "amber",
                f"{c['label']} at {c['at']} — in {c['in_min']} min.",
                "Click “Stop & deliver” NOW: the current coding attempt can take 5–15 min to finish, then the final "
                "check and delivery run." if freeze and c["in_min"] <= T["stop"] else
                f"Plan to click “Stop & deliver” {T['stop']:g} min before the freeze." if freeze else "Get ready.",
                key=f"clock:{c['at']}" + (":stop" if freeze and c["in_min"] <= T["stop"] else ""))
    if not a or all(x["level"] == "green" for x in a):
        a.insert(0, {"level": "green", "msg": "Running normally.", "action": "Nothing to do — let it work."})
    order = {"red": 0, "amber": 1, "green": 2}
    return sorted(a, key=lambda x: order[x["level"]])


def _floor(cfg: dict) -> dict | None:
    """The organisers' big screen: when it last ACCEPTED one of our messages (floor.log), and what to say.
    It marks a team STALLED after 3 minutes without a heartbeat."""
    from . import floor
    url, _tok = floor._conf(cfg)
    if not url:
        return None
    try:
        rows = [json.loads(x) for x in floor._path("floor.log").read_text(encoding="utf-8").splitlines()[-40:]]
    except (OSError, ValueError):
        rows = []
    today = time.strftime("%Y-%m-%d ")

    def ts(r):
        try:
            return time.mktime(time.strptime(today + r["ts"], "%Y-%m-%d %H:%M:%S"))
        except (KeyError, ValueError):
            return 0.0
    ok = [r for r in rows if 200 <= int(r.get("code") or 0) < 300]
    last_ok = ts(ok[-1]) if ok else 0.0
    last = rows[-1] if rows else {}
    age = int(time.time() - last_ok) if last_ok else None
    failing = bool(last) and not 200 <= int(last.get("code") or 0) < 300
    if age is not None and age < 90 and not failing:
        level, msg = "green", f"Big screen: heartbeat accepted {age}s ago."
    elif age is None or age >= 150 or (failing and (age is None or age >= 60)):
        level = "red"
        why = (f"its server refused our last message (code {last.get('code')}: {str(last.get('reply', ''))[:80]})"
               if failing else "no heartbeat accepted")
        msg = (f"Big screen: {why}" + (f" — last accepted {age}s ago; the tile turns STALLED at 180s." if age else "."))
    else:
        level, msg = "amber", f"Big screen: heartbeat late — last accepted {age}s ago (STALLED at 180s)."
    return {"level": level, "msg": msg, "age_s": age,
            "last_ok": time.strftime("%H:%M:%S", time.localtime(last_ok)) if last_ok else "", "failing": failing}


def _floor_advice(fl: dict | None) -> list[dict]:
    if not fl or fl["level"] == "green":
        return []
    return [{"level": fl["level"], "msg": fl["msg"], "key": f"floor:{fl['level']}",
             "action": "Keep this dashboard running — it sends the heartbeat. If it was closed, start it again "
                       "(start-dashboard.bat). Check the network; runs/control/floor.log shows every reply."}]


def _stations(st: dict) -> list[str]:
    """The progress strip: built-in stations plus this run's extra stations (Story 36), in pipeline order."""
    line = [x for x in st.get("pipeline") or [] if x not in ALIAS]
    extra = [x for x in line if x not in STATIONS]
    if not extra:
        return STATIONS
    return [x for x in line if x in STATIONS or x in extra]


def state(profile: str | None, run_id: str | None = None) -> dict:
    cfg = _cfg(profile)
    d = _latest_run(run_id)
    ctl = {"pause": control.flag("pause"), "stop": control.flag("stop"), "question": None,
           "inbox": [p.name for p in (RUNS / "inbox").glob("*") if p.is_file()] if (RUNS / "inbox").exists() else []}
    q = control._p("question.json")
    if q.exists():
        try:
            ctl["question"] = json.loads(q.read_text(encoding="utf-8"))
            ctl["question"]["seconds_left"] = max(0, int(ctl["question"]["deadline"] - time.time()))
        except (OSError, ValueError):
            pass
    clock = _clock(cfg)
    ctl["launch"] = _launch_state()
    if not d:
        return {"run": None, "control": ctl, "clock": clock, "options": {**_options(), "profile": (profile or "").replace("\\", "/")}, "runs": [], "backlog": _backlog(None),
                "settings_overrides": _overrides(),
                "team": (cfg.get("status") or {}).get("team", ""),
                "floor": _floor(cfg),
                "advice": _floor_advice(_floor(cfg)) + ([{"level": "red", "msg": f"The factory needs {len(ctl['question'].get('questions') or [1])} "
                             "decision(s) before building.", "action": "Open the Requirements tab and answer."}]
                           if ctl.get("question") else [])   # e.g. the backlog review, before the first run exists
                + [{"level": "green", "msg": "No run yet.", "action": "Start one: uv run factory run …"}]}
    st = json.loads((d / "state.json").read_text(encoding="utf-8"))
    age = time.time() - max((d / f).stat().st_mtime for f in ("state.json", "events.jsonl") if (d / f).exists())
    live = st.get("outcome") is None and age < _timing(cfg)["stale_s"]
    ev = _jsonl(d / "events.jsonl")
    calls = _jsonl(d / "llm_calls.jsonl")
    llm = _llm_health(calls)
    line = _stations(st)
    reached = []
    for e in ev:
        s = ALIAS.get(e.get("station"), e.get("station"))
        if s in line and s not in reached:
            reached.append(s)
    current = ALIAS.get(st.get("station"), st.get("station"))
    shots = sorted((d / "ui").rglob("*.png"), key=lambda p: p.stat().st_mtime)[-6:] if (d / "ui").exists() else []
    tok = st.get("tokens", {})
    total = tok.get("prompt_tokens", 0) + tok.get("completion_tokens", 0)
    by_model: dict[str, int] = {}
    for c in calls:
        if c.get("model") and ("prompt_tokens" in c or "calls" in c):
            by_model[c["model"]] = by_model.get(c["model"], 0) + c.get("prompt_tokens", 0) + c.get("completion_tokens", 0)
    t = st.get("task", {})
    block = "\n".join([
        f"# status · team {st.get('team')} · {time.strftime('%H:%M')}",
        *([f"feature:   {st['feature']}"] if st.get("feature") else []),
        f"task:      {t.get('n')} of {t.get('of')} · {t.get('name')}" if t.get("of") else "task:      planning",
        f"station:   {st.get('station')}",
        f"tests:     {st['tests']['passed']} of {st['tests']['total']} passing" if st["tests"].get("total") else "tests:     not run yet",
        f"commits:   {st.get('commits', 0)} so far",
        f"cost:      ${st.get('cost_usd', 0):.2f} so far · {total:,} tokens",
        f"stuck on:  {st.get('stuck_on')}"])
    files = [f for f in ("verification.md", "review.md", "ui_check.md", "clarifications.md", "codebase_brief.md", "status_log.md")
             if (d / f).exists()] + sorted(p.name for p in d.glob("change-v*.md")) \
        + sorted(p.name for p in d.glob("notes-*.md"))
    return {
        "run": {"id": d.name, "live": live, "age_s": int(age), **{k: st.get(k) for k in (
            "request", "repo", "station", "outcome", "task", "tests", "commits", "stuck_on", "plan", "criteria",
            "tokens_by_role", "cost_usd", "elapsed_s", "worker", "verification", "review", "ui", "pr", "feature",
            "req_version", "test_cmd", "failing_why")}, "tokens_total": total, "current": current, "reached": reached,
            "by_model": by_model, "clarify": _clarify_view(d, st)},
        "budgets": {k: cfg.get("budgets", {}).get(k) for k in ("max_run_tokens", "run_wall_clock_min", "max_task_tokens")},
        "events": ev[-120:], "llm": llm, "backlog": _backlog(d.name, (d / "state.json").stat().st_mtime), "control": ctl, "clock": clock,
        "advice": _floor_advice(_floor(cfg)) + _advice(st, ev, llm, live, cfg, ctl, clock), "status_block": block,
        "floor": _floor(cfg),
        "screenshots": [str(p.relative_to(RUNS)).replace("\\", "/") for p in shots],
        "files": [f"{d.name}/{f}" for f in files], "stations": line,
        "refresh_s": (cfg.get("dashboard") or {}).get("refresh_s", 3),
        "runs": _recent_runs(),
        "quota": _quota(cfg),
        "learning": _learning(cfg, st, ev),
        "options": {**_options(), "profile": (profile or "").replace("\\", "/")},
        "team": (cfg.get("status") or {}).get("team", ""),
        "settings_overrides": _overrides(),
    }


def _overrides() -> int:
    from .config import local_overrides
    from .settings import _flat
    return len(list(_flat(local_overrides())))


def _clarify_view(d: Path, st: dict) -> dict | None:
    try:
        from .clarify import view
        return view(d, st)
    except Exception as e:   # the screen must never die
        return {"error": str(e)[:200]}


def _learning(cfg: dict, st: dict, ev: list) -> dict:
    """Learnings panel (L52): ledger + run history + this run's corrections. Never breaks the screen."""
    try:
        from .learn import overview
        return overview(cfg, st, ev)
    except Exception as e:
        return {"error": str(e)[:200]}


def _quota(cfg: dict) -> list[dict]:
    """Free-tier usage today per provider/key/model, against its limits (runs/.quota.json)."""
    from .quota import Quota
    rows = list(Quota(cfg, RUNS / ".quota.json").summary().values())
    return sorted(rows, key=lambda r: (r["provider"], r["model"], r["key"]))


def _recent_runs(n: int = 10) -> list[dict]:
    out = []
    for p in sorted((p for p in RUNS.glob("20*-*") if (p / "state.json").exists()),
                    key=lambda p: (p / "state.json").stat().st_mtime, reverse=True)[:n]:
        try:
            s = json.loads((p / "state.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        live = s.get("outcome") is None and time.time() - (p / "state.json").stat().st_mtime < 600
        out.append({"id": p.name, "live": live, "outcome": (s.get("outcome") or "")[:40],
                    "what": (s.get("feature") or s.get("request", "")).splitlines()[0][:60] if (s.get("feature") or s.get("request")) else ""})
    return out


# ── start a run from the dashboard ───────────────────────────────────────────
UPLOADS = RUNS / "uploads"
DOC_TYPES = (".md", ".txt", ".pdf", ".docx")


def _options() -> dict:
    """What the 'Start the factory' form can choose from."""
    cfg = load_config()
    return {"profiles": sorted(p.as_posix() for p in Path("profiles").glob("*.yaml")) if Path("profiles").exists()
            else sorted(f"profiles/{p.name}" for p in (ROOT / "profiles").glob("*.yaml")),
            "templates": sorted(p.name for p in (ROOT / "templates" / "projects").iterdir() if (p / "template.yaml").exists()),
            "default_repo": (cfg.get("target") or {}).get("repo", "")}


def _launch_state() -> dict | None:
    f = control.CONTROL / "launch.json"
    if not f.exists():
        return None
    try:
        d = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    log = ROOT / d.get("log", "")
    tail = log.read_text(encoding="utf-8", errors="replace").splitlines()[-6:] if log.exists() else []
    d["tail"] = tail
    d["running"] = _alive(d.get("pid", 0))
    return d


def _alive(pid: int) -> bool:
    if not pid:
        return False
    import os
    import subprocess
    if os.name == "nt":
        r = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True)
        return str(pid) in r.stdout
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def launch(body: dict) -> dict:
    """Save the problem statement (text or uploaded file) and start `factory run` as its own process, so the
    run carries on even if the dashboard is closed. Refuses while another launched run is still going."""
    import base64
    import os
    import re
    import subprocess
    import sys
    prev = _launch_state()
    if prev and prev["running"] and not body.get("force"):
        raise ValueError("a run started from the dashboard is still going — stop it first (or tick 'start anyway')")
    UPLOADS.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    if body.get("issue"):   # a GitHub issue picked up by the factory itself (issues watcher)
        doc = UPLOADS / f"{stamp}-issue-{int(body['issue'])}.md"
        doc.write_text(f"GitHub issue #{int(body['issue'])}\n", encoding="utf-8")
    elif body.get("file_b64"):
        name = re.sub(r"[^\w.\-]+", "_", body.get("file_name") or "problem.md")[-80:]
        if not name.lower().endswith(DOC_TYPES):
            raise ValueError(f"file type not supported — use {', '.join(DOC_TYPES)}")
        doc = UPLOADS / f"{stamp}-{name}"
        doc.write_bytes(base64.b64decode(body["file_b64"]))
    elif str(body.get("text", "")).strip():
        doc = UPLOADS / f"{stamp}-problem.md"
        doc.write_text(str(body["text"]).strip() + "\n", encoding="utf-8")
    else:
        raise ValueError("paste the problem statement or choose a file")
    mode = body.get("mode", "feature")
    args = [sys.executable, "-m", "factory.cli", "run"]
    if body.get("issue"):
        mode = "issue"
        args += ["--issue", str(int(body["issue"]))]
    elif mode == "document":                                   # requirements document → backlog of features
        args += ["--requirements-file", str(doc)]
        if body.get("new_project"):      # a NEW project from a template; with a repo given, the document is built on it
            args += ["--new-project", body["new_project"]]
            if body.get("template"):
                args += ["--template", body["template"]]
    else:                                                    # one feature on an existing codebase
        if doc.suffix.lower() in (".pdf", ".docx"):
            from .greenfield import read_document
            txt = doc.with_suffix(".md")
            txt.write_text(read_document(doc), encoding="utf-8")
            doc = txt
        args += ["--request-file", str(doc)]
    if body.get("repo"):
        args += ["--repo", body["repo"]]
    if body.get("profile"):
        args += ["--profile", body["profile"]]
    log = RUNS / f"launch-{stamp}.log"
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
    # Own process, outside the dashboard's process family: closing or restarting the dashboard (or its
    # terminal) must never kill a run. On Windows, Windows itself creates it (WMI) — no job object, no console.
    pid = _spawn_windows(args, log, env) if os.name == "nt" else 0
    if not pid:
        with log.open("w", encoding="utf-8") as out:
            pid = subprocess.Popen(args, cwd=ROOT, stdout=out, stderr=subprocess.STDOUT, env=env,
                                   start_new_session=True).pid
    proc = type("P", (), {"pid": pid})
    info = {"pid": proc.pid, "started": time.strftime("%H:%M:%S"), "mode": mode, "doc": str(doc.relative_to(ROOT)),
            "log": str(log.relative_to(ROOT)).replace("\\", "/"),
            "cmd": "uv run factory " + " ".join(a if " " not in a else f'"{a}"' for a in args[3:])}
    control.CONTROL.mkdir(parents=True, exist_ok=True)
    (control.CONTROL / "launch.json").write_text(json.dumps(info, indent=2), encoding="utf-8")
    return info


def _spawn_windows(args: list[str], log: Path, env: dict) -> int:
    """Start `args` via WMI Win32_Process.Create: the new process is a child of the WMI service, so it survives
    the dashboard, its terminal and any job object. Returns the pid, or 0 if WMI is unavailable."""
    import base64
    import subprocess
    q = lambda a: f'"{a}"'  # noqa: E731
    sets = "".join(f"set {k}={env[k]}&& " for k in ("PYTHONIOENCODING", "PYTHONUNBUFFERED"))
    inner = f'{sets}{" ".join(q(a) for a in args)} > {q(log)} 2>&1'
    cmdline = f'cmd /s /c "{inner}"'
    ps = ("$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{CommandLine='"
          + cmdline.replace("'", "''") + "'; CurrentDirectory='" + str(ROOT).replace("'", "''") + "'}; "
          "if ($r.ReturnValue -eq 0) { $r.ProcessId } else { 0 }")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand",
                            base64.b64encode(ps.encode("utf-16-le")).decode()],
                           capture_output=True, text=True, timeout=60)
        return int((r.stdout or "0").strip().splitlines()[-1])
    except Exception:
        return 0


class Handler(BaseHTTPRequestHandler):
    profile: str | None = None
    allow_remote_control = False   # another screen may WATCH (--host 0.0.0.0); only this laptop may press buttons

    def log_message(self, *a):  # quiet
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj, default=str).encode(), "application/json")

    def do_GET(self):  # noqa: N802
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        if u.path == "/":
            return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        if u.path == "/help":
            return self._send(200, (PAGE.parent / "help.html").read_bytes(), "text/html; charset=utf-8")
        if u.path == "/api/state":
            try:
                return self._json(state(self.profile, (qs.get("run") or [None])[0]))
            except Exception as e:  # the screen must never die
                return self._json({"error": str(e)}, 500)
        if u.path == "/api/settings":
            try:
                from .settings import view
                return self._json(view(self.profile))
            except Exception as e:
                return self._json({"error": str(e)}, 500)
        if u.path.startswith("/static/"):   # dashboard assets (Sunset fonts) — only files under factory/web
            web = PAGE.parent.resolve()
            f = (web / u.path[len("/static/"):]).resolve()
            if web not in f.parents or not f.is_file():
                return self._send(404, b"not found", "text/plain")
            ctype = {".woff2": "font/woff2", ".css": "text/css; charset=utf-8", ".txt": "text/plain; charset=utf-8",
                     ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                     ".png": "image/png", ".svg": "image/svg+xml"}.get(f.suffix, "application/octet-stream")
            return self._send(200, f.read_bytes(), ctype)
        if u.path == "/file":
            p = (RUNS / (qs.get("p") or [""])[0]).resolve()
            if RUNS.resolve() not in p.parents or not p.is_file():   # only files under runs/
                return self._send(404, b"not found", "text/plain")
            ctype = {".png": "image/png", ".json": "application/json"}.get(p.suffix, "text/plain; charset=utf-8")
            return self._send(200, p.read_bytes(), ctype)
        self._send(404, b"not found", "text/plain")

    def do_POST(self):  # noqa: N802
        origin = self.headers.get("Origin") or ""
        host = self.headers.get("Host") or ""
        if origin and urlparse(origin).netloc != host:   # only the page this server served may press buttons
            return self._json({"error": "cross-origin request refused"}, 403)
        if self.client_address[0] not in ("127.0.0.1", "::1") and not Handler.allow_remote_control:
            return self._json({"error": "controls only from this laptop (start with --allow-remote-control)"}, 403)
        n = int(self.headers.get("Content-Length") or 0)
        if n > 25_000_000:
            return self._json({"error": "file too large (max ~18 MB)"}, 413)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            body = {}
        path = urlparse(self.path).path
        if path == "/api/control":
            act = body.get("action")
            if act in ("pause", "stop"):
                control.set_flag(act, True)
            elif act == "resume":
                control.set_flag("pause", False)
            elif act == "unstop":
                control.set_flag("stop", False)
            else:
                return self._json({"error": "unknown action"}, 400)
            return self._json({"ok": True})
        if path == "/api/answer":
            control.CONTROL.mkdir(parents=True, exist_ok=True)
            ans = {"id": body.get("id"), "answer": str(body.get("answer", ""))[:2000]}
            if isinstance(body.get("answers"), dict) or isinstance(body.get("overrides"), dict):   # Story 34 batch card
                ans = {"id": body.get("id"),
                       "answers": {str(k)[:8]: str(v)[:1000] for k, v in (body.get("answers") or {}).items()},
                       "overrides": {str(k)[:8]: str(v)[:1000] for k, v in (body.get("overrides") or {}).items()}}
            control._p("answer.json").write_text(json.dumps(ans), encoding="utf-8")
            return self._json({"ok": True})
        if path == "/api/settings":
            try:
                from .settings import apply
                return self._json(apply(body))
            except Exception as e:
                return self._json({"error": str(e)}, 400)
        if path == "/api/run":
            try:
                if self.profile and not body.get("profile"):
                    body["profile"] = self.profile   # runs started here use the dashboard's profile
                return self._json({"ok": True, **launch(body)})
            except Exception as e:
                return self._json({"error": str(e)}, 400)
        if path == "/api/change":   # pasted text, or an uploaded file (same intake as a new problem)
            import base64
            import re
            inbox = RUNS / "inbox"
            inbox.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime('%Y%m%d-%H%M%S')
            if body.get("file_b64"):
                name = re.sub(r"[^\w.\-]+", "_", str(body.get("file_name") or "change.md"))[-80:]
                if not name.lower().endswith(DOC_TYPES):
                    return self._json({"error": f"file type not supported — use {', '.join(DOC_TYPES)}"}, 400)
                (inbox / f"{stamp}-{name}").write_bytes(base64.b64decode(body["file_b64"]))
                from .floor import note_intervention
                note_intervention("change", f"operator uploaded a change: {name}")
                return self._json({"ok": True})
            text = str(body.get("text", "")).strip()
            if not text:
                return self._json({"error": "empty change"}, 400)
            (inbox / f"{stamp}-dashboard.md").write_text(text, encoding="utf-8")
            from .floor import note_intervention
            note_intervention("change", f"operator sent a change: {text[:120]}")
            return self._json({"ok": True})
        self._json({"error": "not found"}, 404)


def _watch_issues(profile: str | None) -> None:
    """While the factory is idle (its last job finished, nothing launched), a new GitHub issue in the problem
    repo starts `factory run --issue N` by itself (issues.auto_start). Never raises."""
    from . import floor, issues
    while True:
        time.sleep(60)
        try:
            cfg = _cfg(profile)
            ic = cfg.get("issues") or {}
            if not ic.get("auto_start") or (cfg.get("delivery") or {}).get("mode", "none") == "none":
                continue
            j = floor.job()
            L = _launch_state()
            if not j or not j.get("finished") or (L and L.get("running")):
                continue
            repo = (ROOT / (j.get("repo") or cfg["target"]["repo"])).resolve()   # the repo the last job used
            new = issues.new_issues(cfg, repo)
            if new:
                launch({"issue": new[0]["number"], "repo": str(repo), **({"profile": profile} if profile else {})})
        except Exception:
            pass


def serve(host: str, port: int, profile: str | None) -> None:
    Handler.profile = profile
    srv = None
    for p in range(port, port + 50):   # Windows reserves some port ranges (Hyper-V/WSL): try the next one
        try:
            srv = ThreadingHTTPServer((host, p), Handler)
            port = p
            break
        except OSError:
            continue
    if srv is None:
        raise SystemExit(f"no free port in {port}-{port + 49}; try --port 5050")
    from .floor import Reporter   # Factory Floor heartbeat on a timer outside the agent loop (off without floor.url)
    Reporter(_cfg(profile)).start()
    import threading
    threading.Thread(target=_watch_issues, args=(profile,), daemon=True, name="issues").start()
    print(f"control screen: http://{'localhost' if host in ('127.0.0.1', '0.0.0.0') else host}:{port}  (Ctrl+C to stop)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
