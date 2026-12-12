"""TRAIL — what the judges read in the problem repo: factory-logs/, FACTORY.md and the README section.

"We judge the factory from its trail. No trail, no proof."  At delivery the factory copies the run's logs and
prompts into factory-logs/<run-id>/ (secrets scrubbed), writes a summary of the run, rebuilds FACTORY.md from
every run's summary, and updates its section of the README. Plain code, zero tokens.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
from pathlib import Path

LOG_DIR = "factory-logs"
COPY = ["events.jsonl", "llm_calls.jsonl", "status_log.md", "status.md", "codebase_brief.md", "clarifications.md",
        "clarifications.json", "verification.md", "review.md", "ui_check.md", "plan.json", "status_push.log"]
COPY_GLOBS = ["requirements.v*.json", "change-v*.md", "notes-*.md", "ui/*/journeys/*.json", "ui/*/journeys/*.png"]
COPY_DIRS = ["handoffs", "prompts"]
SECRET = re.compile(r"(npm_[A-Za-z0-9]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|sk-[A-Za-z0-9_\-]{20,}"
                    r"|nvapi-[\w\-]{20,}|gsk_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_\-]{30,}|_authToken=\S+"
                    r"|Bearer\s+[A-Za-z0-9._\-]{12,})")


def _env_secrets() -> list[str]:
    """Literal values of every key/token in the environment (from .env), longest first."""
    vals = [v for k, v in os.environ.items()
            if re.search(r"KEY|TOKEN|SECRET|PASSWORD|Google|Mistral|openrouter", k, re.I) and v and len(v) >= 12
            and not re.search(r"MODEL|URL|ACCOUNT", k, re.I)]
    return sorted(set(vals), key=len, reverse=True)


def scrub(text: str, secrets: list[str] | None = None) -> str:
    for v in secrets if secrets is not None else _env_secrets():
        text = text.replace(v, "[redacted]")
    return SECRET.sub("[redacted]", text)


def copy_logs(run_dir: Path, repo: Path, run_id: str) -> Path:
    dest = repo / LOG_DIR / run_id
    dest.mkdir(parents=True, exist_ok=True)
    secrets = _env_secrets()
    files = [run_dir / n for n in COPY] + [p for g in COPY_GLOBS for p in sorted(run_dir.glob(g))]
    for d in COPY_DIRS:
        if (run_dir / d).is_dir():
            files += sorted(p for p in (run_dir / d).rglob("*") if p.is_file())
    for src in files:
        if not src.is_file():
            continue
        out = dest / src.relative_to(run_dir)
        out.parent.mkdir(parents=True, exist_ok=True)
        if src.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
            shutil.copy(src, out)
            continue
        try:
            out.write_text(scrub(src.read_text(encoding="utf-8", errors="replace"), secrets), encoding="utf-8")
        except OSError:
            shutil.copy(src, out)
    return dest


def _interventions(t0: float, t1: float) -> list[dict]:
    from .floor import _path
    try:
        rows = [json.loads(x) for x in _path("interventions.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    except (OSError, ValueError):
        return []
    return [r for r in rows if t0 <= r.get("ts", 0) <= t1]


def run_summary(ctx) -> str:
    s = ctx.run.state
    from .clarify import pr_lines
    ver = {v["id"]: v for v in s.get("verification") or []}
    crit = [f"- {'✅' if ver.get(c['id'], {}).get('status') == 'proven' else '⚠️'} **{c['id']}** {c['text']}"
            + (f" — {', '.join(ver[c['id']].get('evidence') or [])}" if c["id"] in ver else "")
            for c in s.get("criteria", [])]
    calls = []
    try:
        calls = [json.loads(x) for x in (ctx.run.dir / "llm_calls.jsonl").read_text(encoding="utf-8").splitlines()]
    except (OSError, ValueError):
        pass
    by: dict[str, list[int]] = {}
    for c in calls:
        if "prompt_tokens" in c:
            m = by.setdefault(c.get("model", "?"), [0, 0, 0])
            m[0] += c.get("prompt_tokens") or 0
            m[1] += c.get("completion_tokens") or 0
            m[2] += 1
    ev = []
    try:
        ev = [json.loads(x) for x in (ctx.run.dir / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    except (OSError, ValueError):
        pass
    stuck = [f"- {e['ts']} {e['station']}: {e['message'][:220]}" for e in ev
             if e.get("station") in ("rollback", "arbiter", "error", "operator", "change")
             or "skipped" in e.get("message", "") or "failed" in e.get("message", "").lower()][:25]
    t0 = time.mktime(time.strptime(s["started"], "%Y-%m-%d %H:%M:%S")) if s.get("started") else 0
    people = [f"- {time.strftime('%H:%M', time.localtime(h['ts']))} {h['kind']}: {h['message']}"
              for h in _interventions(t0, time.time())]
    tests = s.get("tests") or {}
    title = (ctx.req or {}).get("summary") or ctx.request.strip().splitlines()[0]
    return "\n".join([
        f"## {title[:100]}", "",
        f"Run `{s.get('run_id', ctx.run.id)}` · outcome **{s.get('outcome')}** · {s.get('elapsed_s', 0) // 60} min · "
        f"{s.get('commits', 0)} commits · tests before: {tests.get('baseline')} · after: {tests.get('latest')}", "",
        "### The request", "> " + ctx.request.strip().replace("\n", "\n> ")[:1500], "",
        "### How it tested its own work",
        "- A **Tester** agent (a different model from the coder) wrote acceptance tests from the ticket before any code;"
        " a second, **held-out** set stayed sealed from the coder and ran only at the final check.",
        "- Every coding attempt ran the **whole** test suite: green → commit; red → rolled back to the last green commit."
        " A test that passed before the run may never fail after it (checked by test name).",
        "- A **Reviewer** agent and the repo's own linter checked the diff; the UI check opened the app at phone, tablet"
        " and desktop size when the change touched the screen; an **Arbiter** judged test-vs-code when a test kept failing.",
        "", "### Acceptance criteria → evidence", *(crit or ["- (none recorded)"]), "",
        *(["### Clicked through in a real browser (journeys, report only)",
           *[f"- {'✅' if j['status'] == 'passed' else '❌' if j['status'] == 'failed' else '⚠️ could not run'} "
             f"{j.get('id')} ({j.get('criterion') or '—'}) {j.get('title') or ''}" for j in s.get("journeys") or []], ""]
          if s.get("journeys") else []),
        *pr_lines(s.get("clarify")),
        "### Where it got stuck", *(stuck or ["- Nowhere worth noting."]), "",
        "### What a person did", *(people or ["- Nothing: no person typed, approved or fixed anything during this run."]), "",
        "### Cost (free / open-weight models)",
        *[f"- `{m}`: {v[2]} calls, {v[0]:,} input + {v[1]:,} output tokens" for m, v in sorted(by.items())], "",
        f"Full logs and every prompt: `{LOG_DIR}/{s.get('run_id', ctx.run.id)}/`.", ""])


HEAD = """# FACTORY.md — how this was built

Everything in this change was written, tested, committed and pushed by an autonomous software factory running on
free / open-weight models. No person wrote code, edited files or made commits after the problem was revealed.

## How the factory works

The factory is an assembly line of stations. Plain code runs the line and makes every pass/fail decision;
AI models are called only where something has to be written.

1. **Scout** maps the codebase (languages, files, public API, an example test) — no AI.
2. **Baseline** runs the existing tests first, so "nothing broke" can be checked test by test.
3. **Analyst** turns the request into numbered acceptance criteria and lists its assumptions. Facts about the
   code are checked by code; real product choices are asked on a decision card (with a recommended answer).
4. **Planner** splits the work into small tasks.
5. **Tester** writes acceptance tests from the ticket, not from the code, plus a held-out set the coder never sees.
6. **Builder** codes one task at a time. After each attempt the full suite runs: green → commit and push,
   red → roll back and retry with the error (capped attempts).
7. **UI check** opens the app like a user at phone, tablet and desktop size (measured layout, accessibility).
8. **Reviewer** checks the diff against the repo's linter and standards.
9. **Final check** runs everything again with the held-out tests, plus type check and build; a Verifier maps every
   criterion to the test that proves it.
10. **Deliver** writes this file, the logs in `factory-logs/`, and pushes to `main`.

It reports its stage and status to the organisers' screen every minute, and keeps a decision log: every
assumption it made and every answer a person gave is listed below with the run it belongs to.

"""


def write_factory_md(repo: Path) -> None:
    parts = sorted((repo / LOG_DIR).glob("*/summary.md"))
    body = "\n".join(p.read_text(encoding="utf-8") for p in parts)
    (repo / "FACTORY.md").write_text(HEAD + "# Runs\n\n" + body, encoding="utf-8")


START, END = "<!-- software-factory:start -->", "<!-- software-factory:end -->"


def update_readme(repo: Path) -> None:
    rows = []
    for p in sorted((repo / LOG_DIR).glob("*/summary.md")):
        first = p.read_text(encoding="utf-8").splitlines()[0].removeprefix("## ").strip()
        rows.append(f"- {first} — details in [FACTORY.md](FACTORY.md), logs in `{LOG_DIR}/{p.parent.name}/`")
    block = "\n".join([START, "## Changes made by the software factory", "",
                       *rows, "", "Run the tests as before; the new behaviour has its own tests in the suite.", END])
    p = repo / "README.md"
    old = p.read_text(encoding="utf-8") if p.exists() else ""
    new = re.sub(re.escape(START) + r".*?" + re.escape(END), lambda _m: block, old, flags=re.S) if START in old \
        else old.rstrip() + "\n\n" + block + "\n"
    p.write_text(new, encoding="utf-8")


def write(ctx) -> None:
    """Called by the deliver station: logs, summary, FACTORY.md, README — all in the problem repo."""
    rid = ctx.run.state.get("run_id", ctx.run.id)
    dest = copy_logs(ctx.run.dir, ctx.repo, rid)
    (dest / "summary.md").write_text(scrub(run_summary(ctx)), encoding="utf-8")
    write_factory_md(ctx.repo)
    update_readme(ctx.repo)
