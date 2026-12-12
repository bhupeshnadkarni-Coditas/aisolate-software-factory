"""SETTINGS — the factory's configuration on the dashboard (Settings tab).

factory.yaml stays the source of truth (comments, history in git). What the operator changes on the screen goes to
factory.local.yaml (gitignored), which load_config applies LAST — after factory.yaml and after a --profile — so a
switch flipped on the screen is what the NEXT run uses. A running run keeps the settings it started with.

Only the settings listed in SCHEMA can be changed here, each validated by type; everything else is shown read-only
(providers, models, roles, packs), with secrets never sent to the page (keys are counted, account ids masked).
"""
from __future__ import annotations

import copy
import re

import yaml

from .config import LOCAL, ROOT, local_overrides

B, I, F, E, T, C = "bool", "int", "float", "enum", "text", "clock"

# (key path, label, type, help, impact, choices/min-max)
SCHEMA: list[dict] = [
    {"group": "Requirements clarity", "id": "clarity", "intro":
        "How the factory gets clarity before it builds (Story 34). Code facts are checked by code; real product choices "
        "are asked on one card with a recommended answer; nobody answering = the recommendations.",
     "items": [
        ("questions.enabled", "Ask the operator", B, "Show high-impact questions on the dashboard before building.", "Idle ≤ wait time; 0 tokens while waiting"),
        ("questions.check_code_facts", "Check code facts in the code", B, "“Sunset exports X”, “file Y exists” verified against the repo and the library — never asked.", "0 tokens; one Analyst re-run only if a fact is wrong"),
        ("questions.max", "Questions per feature", I, "Most questions on one card (most important first).", "", (0, 6)),
        ("questions.wait_min", "Wait for answers (min)", F, "One timer for the whole card; then the recommended options.", "Worst-case idle per card", (0.1, 10)),
        ("questions.first_feature_only", "Backlog: only feature 1 may ask", B, "Later features use their recommended options.", ""),
        ("questions.skip_after_backlog_review", "Skip feature questions after the backlog review", B, "One review up front instead of a card per feature.", ""),
        ("questions.at_backlog", "Review the backlog before feature 1", B, "Requirements document: feature split + assumptions + questions on one card.", "0 extra calls (same backlog call)"),
        ("questions.backlog_max", "Backlog questions", I, "", "", (0, 8)),
        ("questions.backlog_wait_min", "Backlog review wait (min)", F, "", "Idle once per document", (0.1, 15)),
     ]},
    {"group": "Efficiency switches", "id": "efficiency", "intro":
        "The Story 33 levers. Bakeoff 20261211 compared Arm A (all off, the old factory) with Arm B (the four "
        "Story 33 switches on). Saturday = factory.yaml as committed.",
     "presets": True,
     "items": [
        ("efficiency.import_checks", "Import checks", B, "Tester and coder imports checked against the package's real exports (L43, L46).", "0 tokens; saves rejected attempts"),
        ("efficiency.placeholder_ratchet", "Placeholder ratchet", B, "A template placeholder test the feature replaces is not “broken” (L43).", "0 tokens"),
        ("efficiency.guide_diet", "Guide diet", B, "Sunset component guides trimmed to import, props and first example (L46).", "Fewer prompt tokens"),
        ("efficiency.endpoint_room", "Endpoint room", B, "Don't hand Aider an endpoint whose per-minute limit can't fit ~2 calls (L46).", "0 tokens"),
        ("efficiency.literal_tests", "Literal tests", B, "Analyst and Tester no stricter than the request (L51).", "+~300 tokens per run"),
        ("efficiency.export_list", "Export list", B, "Coder is told the library's real component names (L51).", "+~450 tokens per coder call"),
        ("efficiency.small_task_first", "Small task first", B, "Small tasks start with wholefile (cheaper) (L51).", "0 tokens to decide"),
        ("efficiency.type_autofix", "Type auto-fix", E, "Repair Sunset name/prop type errors in code (L53). shadow = only record evidence.", "0 tokens; 1–4 type checks per rejection", ["off", "shadow", "on"]),
        ("efficiency.run_memory", "Run memory", B, "Carry a gate's exact finding into later attempts of this run (L52).", "~50–400 prompt tokens per attempt"),
     ]},
    {"group": "Quality gates", "id": "gates", "intro": "Plain-code checks before any commit.", "items": [
        ("gates.require_new_tests", "Passing tests must go up", B, "", ""),
        ("gates.type_check", "Type-check gate", B, "New type errors reject an attempt (L48).", "1 type check per attempt"),
        ("gates.max_files_changed", "Max files changed per task", I, "", "", (1, 100)),
        ("gates.allow_new_top_dirs", "Allow new top-level folders", B, "", ""),
        ("arbiter.enabled", "Arbiter", B, "When the same acceptance tests fail twice: is the test or the code wrong? Repairs, never waives.", "~2 calls, only when stuck"),
        ("arbiter.max_tests", "Arbiter: tests per ruling", I, "", "", (1, 20)),
        ("ui.always", "Always run the UI check", B, "Otherwise only when the Analyst marks a UI change.", "Vision tokens per screenshot"),
        ("ui.checks.tap_target_px", "Tap target (px)", I, "Apple 44 / Android 48 / WCAG 24.", "", (16, 64)),
        ("ui.checks.min_font_px", "Smallest font (px)", I, "", "", (8, 20)),
     ]},
    {"group": "Budgets & limits", "id": "budgets", "intro": "The factory must never hang or loop forever.", "items": [
        ("budgets.run_wall_clock_min", "Run time limit (min)", I, "Hard stop; the report is always written.", "", (5, 600)),
        ("budgets.max_run_tokens", "Tokens per run", I, "Past this: stop building, final check, deliver what is green.", "", (10000, 5000000)),
        ("budgets.max_task_tokens", "Tokens per task", I, "", "", (5000, 2000000)),
        ("budgets.max_tasks", "Tasks per feature", I, "", "", (1, 12)),
        ("budgets.max_features", "Features per document", I, "", "", (1, 20)),
        ("budgets.task_attempts", "Attempts per task", I, "", "", (1, 8)),
        ("budgets.fixup_attempts", "Final-check fix-ups", I, "", "", (0, 6)),
        ("budgets.review_attempts", "Review fix rounds", I, "", "", (0, 4)),
        ("budgets.ui_attempts", "UI fix rounds", I, "", "", (0, 4)),
        ("budgets.llm_timeout_s", "One model call timeout (s)", I, "", "", (10, 600)),
        ("budgets.llm_wait_s", "Wait when all providers rest (s)", I, "", "", (0, 1800)),
        ("budgets.tester_max_tokens", "Tester reply cap (tokens)", I, "", "", (2000, 64000)),
     ]},
    {"group": "Workers & roles", "id": "workers", "intro": "Which coding agents run, and which model tier each role uses.", "items": [
        ("worker", "Coder chain", E, "Tried in order until one passes the gates. mini-swe is opt-in (3.5M tokens for 1 success).", "",
         ["aider, wholefile, aider", "wholefile, aider, wholefile", "aider, wholefile", "wholefile", "aider"]),
        ("small_task.chain", "Small-task chain", E, "Used when Small task first is on.", "",
         ["wholefile, aider, wholefile", "aider, wholefile, aider", "wholefile"]),
        ("roles.analyst", "Analyst model tier", E, "", "", ["default", "review", "fast"]),
        ("roles.planner", "Planner model tier", E, "", "", ["default", "review", "fast"]),
        ("roles.coder", "Coder model tier", E, "", "", ["default", "review"]),
        ("roles.tester", "Tester model tier", E, "A different family from the coder = a second pair of eyes.", "", ["review", "default"]),
        ("roles.reviewer", "Reviewer model tier", E, "", "", ["review", "default"]),
        ("roles.arbiter", "Arbiter model tier", E, "", "", ["review", "default"]),
        ("scout.ai_summary", "AI architecture summary", B, "One short call per run; worth it on a large unfamiliar codebase.", "+2–4k tokens per run"),
     ]},
    {"group": "Competition clock & timings", "id": "timings", "intro":
        "The day's schedule shown as header chips, and when the dashboard alerts. The entry whose label contains "
        "“freeze” drives the Stop & deliver alerts. Other timings: run time limit (Budgets), decision card timer "
        "(Requirements clarity).",
     "items": [
        ("dashboard.clock", "Schedule (local time → label)", C, "Header chips with a countdown.", ""),
        ("dashboard.warn_before_min", "Notice before each entry (min)", I, "Amber notice this long before.", "", (1, 180)),
        ("dashboard.stop_before_min", "Stop & deliver before the freeze (min)", I, "Red “press Stop & deliver NOW”. A coding attempt can take 5–15 min to finish.", "", (1, 120)),
        ("dashboard.urgent_before_min", "Red this close to any entry (min)", I, "", "", (0, 60)),
        ("dashboard.stale_min", "“No update” alarm after (min)", I, "Red alert when the factory has been silent this long.", "", (2, 120)),
        ("status.interval_min", "Status heartbeat (min)", I, "How often the organiser status is written / pushed.", "", (1, 60)),
        ("dashboard.refresh_s", "Dashboard refresh (s)", I, "", "", (1, 60)),
     ]},
    {"group": "Delivery & status", "id": "delivery", "intro": "Where the work ends (GitHub, no deploy) and who hears about it.", "items": [
        ("delivery.mode", "Delivery", E, "none = local commits only; github = branch, push, PR, merge gate.", "", ["none", "github"]),
        ("delivery.merge", "Merge", E, "", "", ["squash_when_green", "never"]),
        ("delivery.wait_for_ci", "Wait for CI", B, "", ""),
        ("delivery.push_each_commit", "Push every commit", B, "", ""),
        ("delivery.changelog", "CHANGELOG entry", B, "", ""),
        ("delivery.new_repo.create", "New project → new GitHub repo", B, "", ""),
        ("delivery.new_repo.visibility", "New repo visibility", E, "", "", ["private", "public"]),
        ("status.team", "Team name", T, "Shown on the dashboard and every status.", ""),
     ]},
]

PRESETS = {
    "arm_a": {"label": "Arm A · old factory (every efficiency switch off)",
              "set": {"efficiency": {k: False for k in ("import_checks", "placeholder_ratchet", "guide_diet", "endpoint_room",
                                                        "literal_tests", "export_list", "small_task_first", "run_memory")}
                      | {"type_autofix": "off"}}},
    "arm_b": {"label": "Arm B · the four Story 33 switches on",
              "set": {"efficiency": {"import_checks": True, "placeholder_ratchet": True, "guide_diet": True, "endpoint_room": True,
                                     "literal_tests": False, "export_list": False, "small_task_first": False,
                                     "run_memory": False, "type_autofix": "off"}}},
    "saturday": {"label": "Saturday · as committed in factory.yaml (recommended)", "set": None},   # drop efficiency overrides
}


def _get(d: dict, path: str):
    for k in path.split("."):
        if not isinstance(d, dict) or k not in d:
            return None
        d = d[k]
    return d


def _set(d: dict, path: str, value) -> None:
    ks = path.split(".")
    for k in ks[:-1]:
        d = d.setdefault(k, {})
    d[ks[-1]] = value


def _drop(d: dict, path: str) -> None:
    ks = path.split(".")
    stack = [d]
    for k in ks[:-1]:
        if not isinstance(stack[-1].get(k), dict):
            return
        stack.append(stack[-1][k])
    stack[-1].pop(ks[-1], None)
    for i in range(len(ks) - 2, -1, -1):            # remove emptied parents
        if not stack[i + 1]:
            stack[i].pop(ks[i], None)


def _items():
    for g in SCHEMA:
        for it in g["items"]:
            yield g, it


def _display(v):
    return ", ".join(map(str, v)) if isinstance(v, list) else v


def view(profile: str | None = None) -> dict:
    """Everything the Settings tab shows. Values = what the NEXT run will use (factory.yaml + profile + local)."""
    from .dashboard import _cfg
    cfg = _cfg(profile)
    base = yaml.safe_load((ROOT / "factory.yaml").read_text(encoding="utf-8")) or {}
    local = local_overrides()
    groups = []
    for g in SCHEMA:
        rows = []
        for path, label, typ, help_, impact, *extra in g["items"]:
            rows.append({"key": path, "label": label, "type": typ, "help": help_, "impact": impact,
                         "value": _display(_get(cfg, path)), "file_value": _display(_get(base, path)),
                         "changed": _get(local, path) is not None,
                         **({"choices": extra[0]} if typ == E else {"min": extra[0][0], "max": extra[0][1]} if extra else {})})
        groups.append({"group": g["group"], "id": g["id"], "intro": g.get("intro", ""), "rows": rows,
                       "presets": [{"id": k, "label": v["label"]} for k, v in PRESETS.items()] if g.get("presets") else []})
    return {"groups": groups, "readonly": _readonly(cfg), "local_file": LOCAL.name, "profile": profile or "",
            "overrides": len(list(_flat(local)))}


def _flat(d: dict, pre: str = ""):
    for k, v in (d or {}).items():
        if isinstance(v, dict) and f"{pre}{k}" != "dashboard.clock":   # the schedule is one setting
            yield from _flat(v, f"{pre}{k}.")
        else:
            yield f"{pre}{k}", v


def _readonly(cfg: dict) -> dict:
    provs = []
    for p in cfg.get("providers", []):
        url = re.sub(r"/accounts/[^/]+/", "/accounts/•••/", p.get("base_url", ""))
        provs.append({"name": p["name"], "base_url": url, "keys": len(p.get("api_keys") or []),
                      "headers": sorted((p.get("headers") or {}).keys())})
    return {"providers": provs, "models": cfg.get("models", {}), "roles": cfg.get("roles", {}),
            "pipeline": cfg.get("pipeline", []), "standards": cfg.get("standards", []),
            "clock": (cfg.get("dashboard") or {}).get("clock", {}), "limits": cfg.get("limits", {}),
            "target": {k: v for k, v in (cfg.get("target") or {}).items() if isinstance(v, (str, int, float, bool))}}


def _coerce(typ: str, value, spec: list):
    if typ == B:
        if isinstance(value, bool):
            return value
        raise ValueError("expected on/off")
    if typ == C:
        if not isinstance(value, dict) or len(value) > 12:
            raise ValueError("expected up to 12 entries of HH:MM → label")
        out = {}
        for k, v in value.items():
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(k).strip()):
                raise ValueError(f"time {k!r} must be HH:MM (24h)")
            lab = str(v).strip()
            if not lab or len(lab) > 40:
                raise ValueError(f"label for {k} must be 1–40 characters")
            out[str(k).strip()] = lab
        return dict(sorted(out.items()))
    if typ in (I, F):
        n = int(value) if typ == I else float(value)
        lo, hi = spec[0] if spec else (None, None)
        if lo is not None and not lo <= n <= hi:
            raise ValueError(f"must be between {lo} and {hi}")
        return n
    if typ == E:
        if str(value) not in spec[0]:
            raise ValueError(f"must be one of {', '.join(spec[0])}")
        return [x.strip() for x in str(value).split(",")] if "," in str(value) or spec[0][0].count(",") else str(value)
    s = str(value).strip()
    if not s or len(s) > 60 or not re.fullmatch(r"[\w .\-]+", s):
        raise ValueError("letters, digits, spaces, . and - only (max 60)")
    return s


def apply(body: dict) -> dict:
    """{"set": {key: value}} | {"reset": [key, ...]} | {"reset_all": true} | {"preset": id}. Writes factory.local.yaml."""
    local = copy.deepcopy(local_overrides())
    spec = {it[0]: it for _, it in _items()}
    base = yaml.safe_load((ROOT / "factory.yaml").read_text(encoding="utf-8")) or {}
    if body.get("reset_all"):
        local = {}
    for k in body.get("reset") or []:
        if k in spec:
            _drop(local, k)
    if body.get("preset"):
        p = PRESETS.get(body["preset"])
        if not p:
            raise ValueError("unknown preset")
        local.pop("efficiency", None)
        for path, v in _flat(p["set"] or {}):
            _set(local, path, v)
    for k, v in (body.get("set") or {}).items():
        if k not in spec:
            raise ValueError(f"{k} cannot be changed here")
        _, label, typ, *_rest = spec[k]
        try:
            val = _coerce(typ, v, spec[k][5:])
        except (TypeError, ValueError) as e:
            raise ValueError(f"{label}: {e}") from None
        _set(local, k, val)   # always explicit: a profile may differ from factory.yaml, and the screen must win
    if local:
        LOCAL.write_text("# Written by the dashboard Settings tab — applied after factory.yaml and any --profile.\n"
                         "# Delete this file (or press 'Reset all') to go back to factory.yaml.\n"
                         + yaml.safe_dump(local, sort_keys=True, allow_unicode=True), encoding="utf-8")
    else:
        LOCAL.unlink(missing_ok=True)
    return {"ok": True, "overrides": len(list(_flat(local)))}
