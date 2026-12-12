"""JOURNEYS — the app used like a person, in a real browser (step 7; organisers: "our hidden tests click
through the app like a person. Yours should too").

At the UI check, with the app running: (1) read what each page really shows (accessibility tree, zero tokens);
(2) ONE Tester call writes short click-through journeys for the criteria a person can see; (3) a Playwright
runner (factory/ui/journey.mjs) performs them and keeps a screenshot of every miss.

Nothing is added to the problem repo (no spec files, no packages: the repo's own test run stays untouched).
Report-only by default (ui.journeys: report): results go to ui_check.md, the run state, the dashboard and
FACTORY.md. "could_not_run" (an element the journey expected was not there) is not counted as a failure: it
cannot tell a missing feature from a wrong guess about the page (lesson L57). With ui.journeys: gate, a
journey whose expectation fails becomes a UI blocker (one guarded fix round). Off: ui.journeys: off.
Cost: one Tester call per run that has a UI change (~3-6k tokens); the browser part is free.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from .config import ROOT

UI_DIR = ROOT / "factory" / "ui"


def mode(cfg: dict) -> str:
    v = str((cfg.get("ui") or {}).get("journeys", "report")).lower()
    return v if v in ("report", "gate", "off") else "report"


def _node(args: list[str], timeout: int) -> dict:
    r = subprocess.run(["node", str(UI_DIR / "journey.mjs"), *args], cwd=UI_DIR, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout)
    line = next((ln for ln in reversed(r.stdout.splitlines()) if ln.startswith("{")), "")
    if not line:
        raise RuntimeError((r.stderr or r.stdout or "no output").strip()[-300:])
    return json.loads(line)


def inventory(base_url: str, routes: list[str]) -> list[dict]:
    return _node(["inventory", base_url, *routes], timeout=180).get("pages", [])


def plan(ctx, pages: list[dict]) -> list[dict]:
    """One Tester call: criteria + what the pages show → journeys (JSON)."""
    crit = "\n".join(f"- {c['id']}: {c['text']}" for c in ctx.req.get("criteria", []))
    shown = "\n\n".join(f"## Page {p['route']}\n```\n{p.get('aria') or p.get('error', '(could not open)')}\n```"
                        for p in pages)
    n = int((ctx.cfg.get("ui") or {}).get("max_journeys", 4))
    system = (ROOT / "prompts" / "journeys.md").read_text(encoding="utf-8").replace("{max_journeys}", str(n))
    user = (f"# Request\n{ctx.request}\n\n# Acceptance criteria\n{crit}\n\n# What the pages show now\n{shown}\n\n"
            f"{ctx.brief.to_markdown(40) if ctx.brief else ''}")
    out = ctx.gw.chat_json("tester", [{"role": "system", "content": system}, {"role": "user", "content": user}],
                           max_tokens=6000)
    js = [j for j in (out.get("journeys") or []) if isinstance(j, dict) and isinstance(j.get("steps"), list)]
    return js[:n]


def run(base_url: str, journeys: list[dict], out_dir: Path) -> list[dict]:
    out_dir.mkdir(parents=True, exist_ok=True)
    f = out_dir / "journeys.json"
    f.write_text(json.dumps(journeys, indent=2), encoding="utf-8")
    return _node(["run", base_url, str(f), str(out_dir)], timeout=600).get("results", [])


def check(ctx, routes: list[str], out_dir: Path) -> tuple[list[dict], str]:
    """Plan once per run (cached on ctx), run every time. Returns (results, note). Never raises."""
    base = ctx.cfg["target"].get("serve_url")
    try:
        if getattr(ctx, "journeys", None) is None:
            pages = inventory(base, routes)
            (out_dir / "pages.json").parent.mkdir(parents=True, exist_ok=True)
            (out_dir / "pages.json").write_text(json.dumps(pages, indent=2), encoding="utf-8")
            ctx.journeys = plan(ctx, pages)
        if not ctx.journeys:
            return [], "no journeys: nothing in the criteria a person can click through"
        return run(base, ctx.journeys, out_dir), ""
    except Exception as e:   # journeys are evidence; they never stop the factory
        if getattr(ctx, "journeys", None) is None:
            ctx.journeys = []
        return [], f"journeys skipped: {str(e)[:200]}"


def lines(results: list[dict]) -> list[str]:
    icon = {"passed": "✅", "failed": "❌", "could_not_run": "⚠️ could not run"}
    out = []
    for r in results:
        s = f"- {icon.get(r['status'], r['status'])} **{r.get('id')}** ({r.get('criterion') or '—'}) {r.get('title') or ''}"
        if r["status"] != "passed":
            s += f" — step {r.get('failed_step')}: `{json.dumps(r.get('step'))[:120]}` → {r.get('error', '')[:160]}"
            if r.get("screenshot"):
                s += f" · screenshot `{Path(r['screenshot']).name}`"
        out.append(s)
    return out


def summary(results: list[dict]) -> str:
    n = {k: sum(1 for r in results if r["status"] == k) for k in ("passed", "failed", "could_not_run")}
    return f"{n['passed']} passed, {n['failed']} failed, {n['could_not_run']} could not run"
