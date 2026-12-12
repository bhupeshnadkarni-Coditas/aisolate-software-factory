"""The feedback loop — capture always, apply when the operator decides.

  retro(run)  : after EVERY run (plain code, zero tokens) append the facts to learnings/runs.jsonl:
                tokens per role, attempts, which gate rejected what, provider failures, outcome.
  suggest()   : `factory learn` reads the history and PROPOSES lessons. It never changes config;
                a person reviews and moves a lesson to learnings/lessons.yaml with a status.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

from .config import ROOT

LEARN = ROOT / "learnings"


def retro(run) -> dict:
    return retro_from(run.state, run.dir)


def retro_from(s: dict, run_dir: Path) -> dict:
    gate_reasons = Counter()
    for a in s.get("attempts", []):
        r = a.get("result", "")
        if r.startswith("rejected:") or "rolled back" in r or r == "no edits produced":
            key = re.sub(r"\d+", "N", r.split(":", 1)[-1].strip().split(";")[0])[:90]
            gate_reasons[key] += 1
    provider_errors = Counter()
    calls = run_dir / "llm_calls.jsonl"
    if calls.exists():
        for line in calls.read_text(encoding="utf-8").splitlines():
            rec = json.loads(line)
            if rec.get("error"):
                err = rec["error"]
                kind = ("timeout" if "timed out" in err.lower() else
                        re.search(r"Error code: (\d+)", err).group(1) if re.search(r"Error code: (\d+)", err) else "other")
                provider_errors[f"{rec.get('provider')}/{kind}"] += 1
    tok = s.get("tokens", {})
    fact = {
        "run_id": s["run_id"], "repo": Path(s["repo"]).name, "outcome": (s.get("outcome") or "")[:120],
        "worker": s.get("worker"), "elapsed_s": s.get("elapsed_s"),
        "tokens": tok.get("prompt_tokens", 0) + tok.get("completion_tokens", 0),
        "tokens_by_role": s.get("tokens_by_role", {}), "cost_usd": s.get("cost_usd", 0),
        "tasks": len(s.get("plan", [])), "tasks_done": sum(p.get("done", False) for p in s.get("plan", [])),
        "attempts": len(s.get("attempts", [])), "commits": s.get("commits", 0),
        "gate_rejections": dict(gate_reasons), "provider_errors": dict(provider_errors),
        "review": s.get("review"), "ui": {k: v for k, v in (s.get("ui") or {}).items() if k != "screenshots"},
        "autofix": _autofix_stats(s.get("autofix") or []),
    }
    LEARN.mkdir(exist_ok=True)
    with (LEARN / "runs.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(fact) + "\n")
    return fact


def _autofix_stats(recs: list[dict]) -> dict:
    """Type auto-fix evidence (L53): how many type-error rejections it repaired so that EVERY gate passed."""
    return {"tries": len(recs), "would_keep": sum(bool(r.get("passed_all_gates")) for r in recs),
            "rescued_tokens": sum(r.get("rescued_tokens", 0) for r in recs),
            "modes": sorted({r.get("mode", "?") for r in recs})} if recs else {}


def suggest(last_n: int = 20) -> list[str]:
    path = LEARN / "runs.jsonl"
    if not path.exists():
        return ["no runs recorded yet"]
    runs = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()][-last_n:]
    out = []
    # 1. who spends the tokens
    role_tot, total = Counter(), 0
    for r in runs:
        for role, n in r.get("tokens_by_role", {}).items():
            role_tot[role] += n
        total += r.get("tokens", 0)
    if total:
        role, n = role_tot.most_common(1)[0]
        if n / total > 0.8:
            out.append(f"TOKENS: '{role}' spent {n / total:.0%} of {total:,} tokens over {len(runs)} runs — "
                       "biggest lever is there (cheaper worker first, step caps, smaller context).")
    # 2. success rate and cost per success
    ok = [r for r in runs if r.get("outcome") == "success"]
    if runs:
        out.append(f"OUTCOME: {len(ok)}/{len(runs)} runs succeeded; average tokens per success "
                   f"{(sum(r['tokens'] for r in ok) // max(1, len(ok))):,}.")
    # 3. recurring gate rejections
    gates = Counter()
    for r in runs:
        gates.update(r.get("gate_rejections", {}))
    for reason, n in gates.most_common(3):
        if n >= 2:
            out.append(f"GATE: '{reason}' rejected work {n}× — consider a prompt rule so the coder avoids it up front.")
    # 4. flaky providers
    prov = Counter()
    for r in runs:
        prov.update(r.get("provider_errors", {}))
    for key, n in prov.most_common(3):
        if n >= 3:
            out.append(f"PROVIDER: {key} failed {n}× — move it down the chain or shorten its timeout.")
    # 5. wasted attempts
    wasted = sum(max(0, r.get("attempts", 0) - r.get("tasks", 0)) for r in runs)
    if wasted:
        out.append(f"RETRIES: {wasted} extra attempts beyond one-per-task — check the top gate reasons above.")
    return out


def backfill() -> int:
    """Record past runs that predate the retro (one-off)."""
    seen = set()
    path = LEARN / "runs.jsonl"
    if path.exists():
        seen = {json.loads(x)["run_id"] for x in path.read_text(encoding="utf-8").splitlines() if x.strip()}
    n = 0
    for st in sorted((ROOT / "runs").glob("2*/state.json")):
        s = json.loads(st.read_text(encoding="utf-8"))
        if s.get("run_id") in seen or "tokens_by_role" not in s:
            continue
        retro_from(s, st.parent)
        n += 1
    return n


# ── Dashboard: the Learnings panel (read-only, zero tokens; L52) ─────────────────────────────────────────
_CACHE: dict = {}
CORRECTION_MARKS = re.compile(r"pre-flight|small task\(s\)|carried \d|\([1-9]\d* repaired\)|auto-fix")   # arbiter: only when it fixed a test


def _cached_yaml(path: Path) -> list:
    import yaml
    try:
        m = path.stat().st_mtime
    except OSError:
        return []
    if _CACHE.get(path, (None,))[0] != m:
        text = path.read_text(encoding="utf-8", errors="replace")
        try:
            _CACHE[path] = (m, yaml.safe_load(text) or [])
        except Exception:   # hand-edited ledger with a YAML slip (e.g. L05's leading quote): read it line by line
            _CACHE[path] = (m, _loose_ledger(text))
    return _CACHE[path][1]


def _loose_ledger(text: str) -> list[dict]:
    """`- id:` blocks with their one-line `key: value` fields; folded values (>-) are joined. Never raises."""
    out, cur, key = [], None, None
    for line in text.splitlines():
        m = re.match(r"^- id:\s*(\S+)", line)
        if m:
            cur, key = {"id": m.group(1)}, None
            out.append(cur)
            continue
        m = re.match(r"^  (\w+):\s*(.*)$", line)
        if cur is not None and m:
            key, val = m.group(1), m.group(2).strip()
            cur[key] = "" if val in (">-", ">", "|") else val
        elif cur is not None and key and line.startswith("    "):
            cur[key] = (cur[key] + " " + line.strip()).strip()
    return out


def _short(s: str, n: int = 180) -> str:
    s = " ".join(s.split())
    return s if len(s) <= n else s[:n].rsplit(" ", 1)[0] + " …"


def _status(s) -> str:
    s = str(s or "").lower()
    for k in ("applied", "proposed", "watch", "rejected"):
        if k in s:
            return k
    return "other"


def overview(cfg: dict, st: dict, events: list[dict], last_n: int = 20) -> dict:
    """What the factory has learned (ledger + run history) and the corrections it made in this run."""
    lessons = [x for x in _cached_yaml(LEARN / "lessons.yaml") if isinstance(x, dict) and x.get("id")]
    counts = Counter(_status(x.get("status")) for x in lessons)
    runs = []
    path = LEARN / "runs.jsonl"
    if path.exists():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines()[-last_n:]:
            try:
                runs.append(json.loads(line))
            except ValueError:
                continue
    ok = [r for r in runs if r.get("outcome") == "success"]
    gates, prov = Counter(), Counter()
    for r in runs:
        gates.update(r.get("gate_rejections", {}))
        prov.update(r.get("provider_errors", {}))
    eff = cfg.get("efficiency") or {}
    af = [r.get("autofix") for r in runs if r.get("autofix")]
    return {
        "lessons": {"total": len(lessons), "by_status": dict(counts),
                    "latest": [{"id": x["id"], "area": x.get("area", ""), "status": _status(x.get("status")),
                                "lesson": _short(str(x.get("lesson", "")))} for x in lessons[-6:]][::-1]},
        "history": {"runs": len(runs), "success": len(ok),
                    "tokens_per_success": sum(r.get("tokens", 0) for r in ok) // max(1, len(ok)) if ok else None,
                    "top_gates": gates.most_common(3), "top_provider_errors": prov.most_common(3),
                    "autofix": {"runs": len(af), "tries": sum(a["tries"] for a in af),
                                "would_keep": sum(a["would_keep"] for a in af),
                                "rescued_tokens": sum(a.get("rescued_tokens", 0) for a in af)}},
        "this_run": {"corrections": [e for e in events if e.get("station") == "learning"
                                     or CORRECTION_MARKS.search(e.get("message", ""))][-12:],
                     "learning_tokens": st.get("learning_tokens", 0), "run_memory": st.get("run_memory", []),
                     "autofix": _autofix_stats(st.get("autofix") or [])},
        "switches": {k: (v if isinstance(v, str) else ("on" if v else "off")) for k, v in eff.items()},
    }
