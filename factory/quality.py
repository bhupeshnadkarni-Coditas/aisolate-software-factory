"""Quality stations: UI_CHECK (test any kind of feature) and REVIEW (second pair of eyes).

Both follow the same shape: plain-code checks first (exact, free), one AI judgement second,
and if there are blockers, ONE fix round through the coder under the usual gates.
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path

from . import gitops
from .config import ROOT
from . import journeys
from .pipeline import Ctx, _attempt, _commit, _task_text, station
from .shell import tail

UI_DIR = ROOT / "factory" / "ui"


# ── helpers ──────────────────────────────────────────────────────────────────
def _changed_since_base(ctx: Ctx) -> list[str]:
    out = gitops.run(["git", "diff", "--name-only", ctx.base_sha, "HEAD"], ctx.repo).output
    return [f for f in out.splitlines() if f.strip()]


def _fix_round(ctx: Ctx, label: str, problems: list[str], recheck) -> bool:
    """Send blockers back to the coder once (or budgets.<label>_attempts times). True if fixed."""
    from . import control
    for k in range(1, ctx.cfg["budgets"].get(f"{label}_attempts", 1) + 1):
        if control.checkpoint(ctx.run, f"before the {label} fix round"):
            ctx.run.event("operator", f"stop & deliver — skipping the {label} fix round")
            return False
        green = gitops.head(ctx.repo)
        feedback = f"The {label} found problems that must be fixed:\n- " + "\n- ".join(problems[:20])
        text = _task_text(ctx, {"title": f"Fix the {label} findings", "description": "Fix exactly these issues; "
                                "change nothing else.", "files": []}, 1, 1)
        res, gate_problems, att = _attempt(ctx, text, [ctx.visible_test], feedback, label, k, ctx.chain[0])
        if gate_problems:
            att["result"] = f"rejected: {'; '.join(gate_problems)[:200]}"
            gitops.reset_to(ctx.repo, green)
            if ctx.last is not None:
                ctx.run.set_tests(ctx.last)
            ctx.run.event("rollback", f"{label} fix {k}: rolled back ({'; '.join(gate_problems)[:120]})")
            continue
        remaining = recheck()
        if remaining:
            att["result"] = f"still {len(remaining)} {label} problem(s)"
            gitops.reset_to(ctx.repo, green)
            if ctx.last is not None:
                ctx.run.set_tests(ctx.last)
            problems = remaining
            ctx.run.event("rollback", f"{label} fix {k}: {len(remaining)} problem(s) remain — rolled back")
            continue
        sha = _commit(ctx, f"refactor: address {label} findings (factory)")
        ctx.last = res
        att["result"] = f"{res.summary()} → committed {sha[:8]}"
        ctx.run.event("commit", f"{label} findings fixed → committed {sha[:8]}")
        return True
    return False


# ── REVIEW ───────────────────────────────────────────────────────────────────
def _lint(ctx: Ctx, files: list[str]) -> tuple[list[str], list[str]]:
    errors, warnings = [], []
    for pack in ctx.packs:
        e, w = pack.lint(ctx.repo, files)
        errors += e
        warnings += w
    lint_cmd = ctx.cfg["target"].get("lint_cmd")
    if lint_cmd:
        r = gitops.run(lint_cmd, ctx.repo)
        if not r.ok:
            errors.append(f"lint command `{lint_cmd}` failed:\n{tail(r.output, 30)}")
    return errors, warnings


def _ai_review(ctx: Ctx) -> list[dict]:
    diff = gitops.diff(ctx.repo, ctx.base_sha)
    crit = "\n".join(f"- {c['id']}: {c['text']}" for c in ctx.req["criteria"])
    standards = "\n\n".join(p.reviewer_text(ctx.repo) for p in ctx.packs) or "(no standards pack applies)"
    prompt = (ROOT / "prompts" / "reviewer.md").read_text(encoding="utf-8")
    try:
        out = ctx.gw.chat_json("reviewer", [
            {"role": "system", "content": prompt},
            {"role": "user", "content": f"# Acceptance criteria\n{crit}\n\n# Standards\n{standards}\n\n"
                                        f"# The change (git diff)\n```diff\n{diff[:16000]}\n```"}])
        return [i for i in out.get("issues", []) if isinstance(i, dict)]
    except Exception as e:
        ctx.run.event("review", f"AI review unavailable ({str(e)[:80]}) — lint results only")
        return []


@station
def st_review(ctx: Ctx):
    files = _changed_since_base(ctx)
    ctx.run.set_task(len(ctx.tasks), len(ctx.tasks), "review")
    ctx.run.event("review", f"linting {len(files)} changed file(s): "
                  + (", ".join(p.name for p in ctx.packs) or "no standards packs") + " + repo lint")
    errors, warnings = _lint(ctx, files)
    ctx.run.event("review", f"lint: {len(errors)} error(s), {len(warnings)} warning(s); asking the reviewer")
    issues = _ai_review(ctx)
    blockers = errors + [f"{i.get('file', '')}: {i.get('message', '')}" for i in issues if i.get("severity") == "blocker"]
    minors = warnings + [f"{i.get('file', '')}: {i.get('message', '')}" for i in issues if i.get("severity") != "blocker"]
    report = "\n".join(["# Review", "", "## Blockers", *(f"- {b}" for b in blockers or ["none"]),
                        "", "## Minor", *(f"- {m}" for m in minors or ["none"])])
    (ctx.run.dir / "review.md").write_text(report + "\n", encoding="utf-8")
    fixed = True
    if blockers:
        ctx.run.stuck(f"review: {blockers[0][:90]}")
        fixed = _fix_round(ctx, "review", blockers,
                           lambda: _lint(ctx, _changed_since_base(ctx))[0])  # recheck = lint errors only
    ctx.run.state["review"] = {"blockers": len(blockers), "minor": len(minors), "fixed": fixed}
    ctx.run.handoff("review", f"diff of {len(files)} files + criteria + standards packs {[p.name for p in ctx.packs]}",
                    report, "Different instructions from the coder; linters decide what they can, AI judges the rest.")
    ctx.run.stuck("nothing")
    ctx.run.event("review", f"{len(blockers)} blocker(s){' fixed' if blockers and fixed else ''}, {len(minors)} minor")


# ── UI CHECK ─────────────────────────────────────────────────────────────────
def _serve(ctx: Ctx):
    cmd, url = ctx.cfg["target"].get("serve_cmd"), ctx.cfg["target"].get("serve_url")
    if not cmd or not url:
        return None
    log = ctx.run.dir / "serve.log"
    fh = log.open("w", encoding="utf-8")
    # its own process group, so stopping it stops the whole tree (pnpm → vite/tsx) on Linux and macOS too
    proc = subprocess.Popen(cmd, cwd=ctx.repo, shell=True, stdout=fh, stderr=subprocess.STDOUT,
                            **({} if os.name == "nt" else {"start_new_session": True}))
    for _ in range(90):
        try:
            urllib.request.urlopen(url, timeout=2)
            return proc
        except Exception:
            if proc.poll() is not None:  # build/serve died — no point waiting 3 minutes
                break
            time.sleep(2)
    _stop(proc)
    fh.close()
    ctx.serve_error = tail(log.read_text(encoding="utf-8", errors="replace"), 30)
    return None


def _stop(proc):
    if proc is None:
        return
    if os.name == "nt":  # kill the whole tree (npm → node → vite)
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
    else:
        import signal
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)   # the shell AND everything it started
            proc.wait(timeout=10)
        except Exception:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                proc.kill()


DEFAULT_VIEWPORTS = {"phone": {"width": 390, "height": 844, "touch": True, "scale": 2},
                     "tablet": {"width": 768, "height": 1024, "touch": True, "vision": False},
                     "desktop": {"width": 1440, "height": 900}}


def _shoot(ctx: Ctx, routes: list[str], tag: str) -> list[dict]:
    ui = ctx.cfg.get("ui", {})
    out = ctx.run.dir / "ui" / tag
    out.mkdir(parents=True, exist_ok=True)
    conf = out / "shoot.json"   # screen sizes + measurement limits come from config, not the script
    conf.write_text(json.dumps({"viewports": ui.get("viewports") or DEFAULT_VIEWPORTS,
                                "checks": {k: v for k, v in (ui.get("checks") or {}).items() if k != "block"}}),
                    encoding="utf-8")
    r = subprocess.run(["node", str(UI_DIR / "shoot.mjs"), ctx.cfg["target"]["serve_url"], str(out), str(conf),
                        *routes], cwd=UI_DIR, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=900)
    line = next((ln for ln in reversed(r.stdout.splitlines()) if ln.startswith("{")), "")
    return json.loads(line)["results"] if line else []


def _vision(ctx: Ctx, shots: list[dict]) -> list[dict]:
    crit = "\n".join(f"- {c['id']}: {c['text']}" for c in ctx.req["criteria"])
    content = [{"type": "text", "text": f"Acceptance criteria:\n{crit}\n\nScreenshots follow (each labelled route · screen size)."}]
    for s in [x for x in shots if x.get("vision", True)][:4]:   # tablet etc. are measured, not sent (tokens)
        try:
            b64 = base64.b64encode(Path(s["screenshot"]).read_bytes()).decode()
        except OSError:
            continue
        content += [{"type": "text", "text": f"{s['route']} · {s['viewport']}"},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}]
    prompt = (ROOT / "prompts" / "ui_reviewer.md").read_text(encoding="utf-8")
    try:
        out = ctx.gw.chat_json("ui_reviewer", [{"role": "system", "content": prompt},
                                               {"role": "user", "content": content}],
                               max_tokens=4000)  # reasoning VL model: needs room to think before answering
        return [i for i in out.get("issues", []) if isinstance(i, dict)]
    except Exception as e:
        ctx.run.event("ui_check", f"vision review unavailable ({str(e)[:80]}) — automated checks only")
        return []


def _ui_problems(ctx: Ctx, shots: list[dict]) -> tuple[list[str], list[str]]:
    ui = ctx.cfg.get("ui", {})
    block_impacts = set(ui.get("axe_block_impacts", ["critical", "serious"]))
    known = set(ui.get("axe_known", []))
    lim = ui.get("checks") or {}
    block = set(lim.get("block", ["offscreen"]))
    blockers, minors = [], []
    for s in shots:
        where = f"{s['route']} ({s['viewport']})"
        if s.get("status") and s["status"] >= 400:
            blockers.append(f"{where}: page returned HTTP {s['status']}")
        if s.get("overflowX", 0) > 0:
            blockers.append(f"{where}: page scrolls sideways by {s['overflowX']}px")
        lay = s.get("layout") or {}
        for kind, items, msg, touch_only in (
                ("tap_target", lay.get("smallTargets"), f"tap targets smaller than {lim.get('tap_target_px', 44)}px", True),
                ("offscreen", lay.get("offscreen"), "controls pushed off-screen", False),
                ("overlap", lay.get("overlaps"), "controls overlap each other", False),
                ("small_text", lay.get("smallText"), f"text smaller than {lim.get('min_font_px', 12)}px", False),
                ("input_zoom", lay.get("smallInputs"), f"form fields under {lim.get('input_font_px', 16)}px "
                                                        "(phones zoom in when tapped)", True)):
            if items and (s.get("touch") or not touch_only):
                line = f"{where}: {msg}: {'; '.join(items[:6])}" + (f" (+{len(items) - 6} more)" if len(items) > 6 else "")
                (blockers if kind in block else minors).append(line)
        for e in s.get("consoleErrors", [])[:3]:
            blockers.append(f"{where}: browser console error: {e}")
        for v in s.get("axe", []):
            line = f"{where}: accessibility [{v['id']}] {v['help']} ({v['count']} element(s))"
            (blockers if v.get("impact") in block_impacts and v["id"] not in known else minors).append(line)
    return blockers, minors


@station
def st_ui_check(ctx: Ctx):
    ui = ctx.cfg.get("ui", {})
    if not (ctx.req.get("is_ui") or ui.get("always")):
        ctx.run.event("ui_check", "not a UI change — skipped")
        return
    if ctx.last is not None and not ctx.last.ok and not getattr(ctx, "ui_final", False):
        ctx.ui_deferred = True  # lesson L14: never browser-test half-built code
        ctx.run.event("ui_check", f"tests not green yet ({ctx.last.summary()}) — UI check deferred to the final check")
        return
    ctx.run.set_task(len(ctx.tasks), len(ctx.tasks), "UI check")
    routes = list(dict.fromkeys((ui.get("routes") or []) + (ctx.req.get("ui_routes") or []) or ["/"]))
    e2e = ctx.cfg["target"].get("e2e_cmd")
    t = ctx.cfg["target"]
    if not (t.get("serve_cmd") and t.get("serve_url")) and not e2e:
        ctx.run.event("ui_check", "no way to start the app (serve_cmd/serve_url) and no browser tests — UI check skipped")
        return

    def check() -> tuple[list[str], list[str], list[dict]]:
        from .services import reseed
        reseed(ctx)   # start from the seed data, not what the test suite left in the database
        proc = _serve(ctx)
        if proc is None:
            # not a code problem the coder can fix: a broken build is caught by the final check (build_cmd).
            # Report it, never send the coder to "fix" it (rehearsal 12 Dec: an attempt wasted on this).
            note = (f"UI check could not start the app (`{t.get('serve_cmd')}` → {t.get('serve_url')}): "
                    f"{(getattr(ctx, 'serve_error', '') or 'no output')[-300:]}")
            b = []
            if e2e:
                r = gitops.run(e2e, ctx.repo, timeout=900)
                if not r.ok:
                    b.append(f"end-to-end journeys fail (`{e2e}`):\n{tail(r.output, 25)}")
            return b, [note], []
        tag = f"check-{int(time.time())}"
        jres, jnote = [], ""
        try:
            shots = _shoot(ctx, routes, tag)
            if journeys.mode(ctx.cfg) != "off":   # step 7: click through the app like a person
                jres, jnote = journeys.check(ctx, routes, ctx.run.dir / "ui" / tag / "journeys")
        finally:
            _stop(proc)
        b, m = _ui_problems(ctx, shots)
        ctx.journey_results, ctx.journey_note = jres, jnote
        if jres or jnote:
            m = m + [f"click-through journeys: {journeys.summary(jres) if jres else jnote}"]
        if journeys.mode(ctx.cfg) == "gate":   # only a failed EXPECTATION blocks, never "could not run" (L57)
            b = b + [f"journey {r['id']} ({r.get('criterion')}) fails: {r.get('error', '')[:200]}"
                     for r in jres if r["status"] == "failed"]
        if e2e:
            r = gitops.run(e2e, ctx.repo, timeout=900)
            if not r.ok:
                b.append(f"end-to-end journeys fail (`{e2e}`):\n{tail(r.output, 25)}")
        return b, m, shots

    ctx.run.event("ui_check", f"opening {routes} at {', '.join(ui.get('viewports') or DEFAULT_VIEWPORTS)}: screenshots, layout measurements, accessibility"
                  + (", e2e journeys" if e2e else ""))
    blockers, minors, shots = check()
    vision = _vision(ctx, shots) if shots else []
    blockers += [f"{i.get('viewport', '')}: {i.get('message', '')} (visual review)" for i in vision if i.get("severity") == "blocker"]
    minors += [f"{i.get('viewport', '')}: {i.get('message', '')} (visual review)" for i in vision if i.get("severity") != "blocker"]
    if ui.get("report_only"):   # an unknown app: existing findings must not send the coder on fix rounds
        minors, blockers = [f"(report only) {b}" for b in blockers] + minors, []
    fixed = True
    if blockers:
        ctx.run.stuck(f"UI: {blockers[0][:90]}")
        fixed = _fix_round(ctx, "ui", blockers, lambda: check()[0])  # recheck = automated checks
    jres = getattr(ctx, "journey_results", []) or []
    jpart = (["", "## Click-through journeys (a person's path in a real browser)",
              f"Mode: {journeys.mode(ctx.cfg)}. {journeys.summary(jres) if jres else getattr(ctx, 'journey_note', '')}",
              *journeys.lines(jres)] if (jres or getattr(ctx, "journey_note", "")) else [])
    report = "\n".join(["# UI check", "", f"Routes: {routes}", "", "## Blockers", *(f"- {b}" for b in blockers or ["none"]),
                        "", "## Minor", *(f"- {m}" for m in minors or ["none"]), *jpart, "", "## Screenshots",
                        *(f"- {s['route']} {s['viewport']}: {s['screenshot']}" for s in shots)])
    (ctx.run.dir / "ui_check.md").write_text(report + "\n", encoding="utf-8")
    ctx.run.state["ui"] = {"routes": routes, "blockers": len(blockers), "minor": len(minors), "fixed": fixed,
                           "screenshots": [s["screenshot"] for s in shots]}
    if jres:
        ctx.run.state["journeys"] = [{k: r.get(k) for k in ("id", "criterion", "title", "status", "error", "screenshot")}
                                     for r in jres]
        ctx.run.event("ui_check", f"click-through journeys: {journeys.summary(jres)}")
    ctx.run.handoff("ui_check", f"routes {routes}, criteria, running app", report,
                    "Checked like a user at every configured screen size: measured tap targets, overflow, overlap, text size, accessibility, visual review.")
    ctx.run.stuck("nothing")
    ctx.run.event("ui_check", f"{len(blockers)} blocker(s){' fixed' if blockers and fixed else ''}, {len(minors)} minor")
