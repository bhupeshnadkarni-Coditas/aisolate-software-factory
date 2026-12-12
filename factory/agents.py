"""The thinking roles: ANALYST, PLANNER, TESTER. Each is ONE bounded model call with its own
prompt file, and code validates the output. If a model fails or replies nonsense, each role
has a safe fallback, so the line never stops here.
"""
from __future__ import annotations

from .config import ROOT
from .scout import Brief
from .workers.wholefile import FILE_RE


def _prompt(name: str, **fmt) -> str:
    text = (ROOT / "prompts" / f"{name}.md").read_text(encoding="utf-8")
    for k, v in fmt.items():
        text = text.replace("{" + k + "}", str(v))
    return text


def analyst(gw, request: str, brief: Brief, rules: str = "") -> tuple[dict, str]:
    """Request → numbered acceptance criteria. Returns (requirements, note)."""
    try:
        req = gw.chat_json("analyst", [
            {"role": "system", "content": _prompt("analyst") + rules},
            {"role": "user", "content": f"# Request\n{request}\n\n{brief.to_markdown(60)}"}])
        crit = [c for c in req.get("criteria", []) if isinstance(c, dict) and c.get("text")]
        if not crit:
            raise ValueError("no criteria")
        for i, c in enumerate(crit, 1):
            c["id"] = c.get("id") or f"AC{i}"
        req["criteria"] = crit
        req.setdefault("is_ui", False)
        return req, "ok"
    except Exception as e:  # fallback: the request itself is the one criterion
        return {"summary": request.splitlines()[0], "criteria": [{"id": "AC1", "text": request}],
                "is_ui": False, "assumptions": []}, f"fallback ({e})"


def analyst_change(gw, request: str, change: str, req: dict, brief: Brief) -> tuple[dict, str]:
    """Current criteria + client change → updated criteria marked unchanged/changed/new/removed (Story 10)."""
    crit = "\n".join(f"- {c['id']}: {c['text']}" for c in req["criteria"])
    try:
        out = gw.chat_json("analyst", [
            {"role": "system", "content": _prompt("analyst_change")},
            {"role": "user", "content": f"# Original request\n{request}\n\n# Current acceptance criteria\n{crit}\n\n"
                                        f"# CHANGE from the client\n{change}\n\n{brief.to_markdown(40)}"}])
        crit2 = [c for c in out.get("criteria", []) if isinstance(c, dict) and c.get("text") and c.get("id")]
        if not crit2:
            raise ValueError("no criteria")
        for c in crit2:
            c["change"] = c.get("change") if c.get("change") in ("unchanged", "changed", "new", "removed") else "changed"
        out["criteria"] = crit2
        out.setdefault("is_ui", req.get("is_ui", False))
        out["ui_routes"] = list(dict.fromkeys((req.get("ui_routes") or []) + (out.get("ui_routes") or [])))
        return out, "ok"
    except Exception as e:  # fallback: keep everything, add the change as one new criterion
        n = len(req["criteria"]) + 1
        return {**req, "criteria": [{**c, "change": "unchanged"} for c in req["criteria"]]
                + [{"id": f"AC{n}", "text": change.strip()[:500], "change": "new"}],
                "impact": "Change added as one new criterion (analyst unavailable)."}, f"fallback ({e})"


def planner(gw, request: str, req: dict, brief: Brief, max_tasks: int, done: str = "",
            rules: str = "") -> tuple[list[dict], str]:
    """Criteria → 1..max_tasks small ordered tasks. Returns (tasks, note). `done` = work already committed
    (re-planning after a change: plan only what is still missing)."""
    crit = "\n".join(f"- {c['id']}: {c['text']}" for c in req["criteria"])
    already = (f"\n\n# ALREADY DONE (committed — do not plan these again; plan only the remaining work)\n{done}"
               if done else "")
    if rules:   # skills packs that shape the work (e.g. Potato: a server/ token step) — plan for them (L50)
        already += f"\n\n# Team rules the plan must respect (plan a task for every part they require)\n{rules}"
    try:
        plan = gw.chat_json("planner", [
            {"role": "system", "content": _prompt("planner", max_tasks=max_tasks)},
            {"role": "user", "content": f"# Request\n{request}\n\n# Acceptance criteria\n{crit}{already}\n\n{brief.to_markdown()}"}])
        tasks = [t for t in plan.get("tasks", []) if isinstance(t, dict) and t.get("title")][:max_tasks]
        if not tasks:
            raise ValueError("no tasks")
        for i, t in enumerate(tasks, 1):
            t["id"] = i
            t.setdefault("description", t["title"])
            t.setdefault("files", [])
            t.setdefault("criteria", [])
        return tasks, "ok"
    except Exception as e:  # fallback: one task = the whole request
        return [{"id": 1, "title": req.get("summary", "Implement the request")[:80], "description": request,
                 "files": [], "criteria": [c["id"] for c in req["criteria"]]}], f"fallback ({e})"


def tester(gw, request: str, req: dict, brief: Brief, extra: str = "", rules: str = "") -> tuple[dict[str, str], str]:
    """Ticket → {visible_path: content, heldout_path: content}. Never sees an implementation.
    `rules` = extra system-prompt rules (efficiency.literal_tests)."""
    vis, held = brief.acceptance_paths()
    crit = "\n".join(f"- {c['id']}: {c['text']}" for c in req["criteria"])
    user = (f"# Request\n{request}\n\n# Acceptance criteria\n{crit}\n\n"
            f"# Example test from this repository ({brief.example_test_path}) — copy its style and imports\n"
            f"```\n{brief.example_test}\n```\n\n{brief.to_markdown(80)}"
            + (f"\n\n# Skills relevant to this ticket (APIs, how to stub them in tests)\n{extra}" if extra else "")
            + (f"\n\n# Workspace: your test files run INSIDE the package `{brief.package_of(vis)}` "
               f"(packages with tests: {', '.join(brief.test_packages)}). Only test what that package can reach, "
               "the way its example test does; import nothing from other packages. Criteria that only another "
               "package can show (e.g. what a page displays) are tested by the coder in that package."
               if brief.package_of(vis) else ""))
    try:
        from .workers.wholefile import NO_TOOLS, REASK
        cap = int(gw.cfg["budgets"].get("tester_max_tokens", 16000))   # thinking models need room (L31)
        msgs = [{"role": "system", "content": _prompt("tester", visible_path=vis, heldout_path=held) + rules + NO_TOOLS},
                {"role": "user", "content": user}]
        reply = gw.chat("tester", msgs, max_tokens=cap)
        if not FILE_RE.search(reply):   # tried to "explore" with tool calls instead of answering (L33): re-ask once
            reply = gw.chat("tester", msgs + [{"role": "assistant", "content": reply[:2000]},
                                              {"role": "user", "content": REASK}], max_tokens=cap)
        files = {p.strip().strip("`"): b.rstrip() + "\n" for p, b in FILE_RE.findall(reply)}
        out = {}
        for want in (vis, held):  # accept the model's file even if it tweaked the path slightly
            got = files.get(want) or next((b for p, b in files.items() if p.endswith(want.split("/")[-1])), None)
            if got:
                out[want] = got
        if vis not in out and files:  # renamed (e.g. dropped a tag): classify by "held-out" in the name (L28)
            held_like = [b for p, b in files.items() if "held" in p.lower()]
            other = [b for p, b in files.items() if "held" not in p.lower()]
            if other:
                out[vis] = other[0]
            if held_like and held not in out:
                out[held] = held_like[0]
        if vis not in out:
            raise ValueError(f"tester reply had no {vis}"
                             + (" (reply was cut off at the token cap — raise budgets.tester_max_tokens)"
                                if "=== FILE:" in reply and "=== END FILE ===" not in reply else
                                f" (model replied: {reply.strip()[:120]!r})"))
        return out, "ok" if held in out else "ok (no held-out file)"
    except Exception as e:
        return {}, f"skipped ({e})"


def tester_fix_imports(gw, request: str, req: dict, path: str, text: str, missing: list[str],
                       available: list[str]) -> str | None:
    """One repair call when the Tester imported packages this project does not have (pre-flight, L43).
    Returns the corrected file, or None if the reply is unusable or drops a criterion's tests."""
    from .arbiter import same_ids
    from .workers.wholefile import NO_TOOLS
    crit = "\n".join(f"- {c['id']}: {c['text']}" for c in req["criteria"])
    try:
        reply = gw.chat("tester", [
            {"role": "system", "content": _prompt("tester", visible_path=path, heldout_path=path) + NO_TOOLS},
            {"role": "user", "content":
                f"# Request\n{request}\n\n# Acceptance criteria\n{crit}\n\n# Your test file `{path}`\n```\n{text}\n```\n\n"
                f"# This file cannot load:\n" + "".join(f"- {m}\n" for m in missing) +
                f"Packages the project has: {', '.join(available)}\n"
                "Fix ONLY the imports (and the names you use from them) so the file loads. Keep every test, its "
                "name and what it checks unchanged.\n\n"
                f"Reply with the complete corrected file only:\n=== FILE: {path} ===\n<entire file>\n=== END FILE ==="}],
            max_tokens=int(gw.cfg["budgets"].get("tester_max_tokens", 16000)))
    except Exception:
        return None
    files = {p.strip().strip("`"): b.rstrip() + "\n" for p, b in FILE_RE.findall(reply)}
    new = files.get(path) or next((b for p, b in files.items() if p.endswith(path.split("/")[-1])), None)
    return new if new and same_ids(text, new) else None
