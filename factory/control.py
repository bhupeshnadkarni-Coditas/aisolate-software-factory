"""CONTROL — the operator's levers, inside the rules ("watch, restart, answer its questions").

Plain files in runs/control/, so the dashboard, the CLI or a person with a text editor can all use them:
  pause          present → the factory waits at its next safe point (between tasks / fix-ups)
  stop           present → "stop & deliver": no new tasks or features; final check, then delivery as usual
  question.json  the factory is asking something (question, default, options, deadline)
  answer.json    the operator's answer to that question (matched by id)
The factory never stops for a question: if nobody answers in time, it proceeds with its stated default.
Zero tokens.
"""
from __future__ import annotations

import json
import time
import uuid

from .config import ROOT

CONTROL = ROOT / "runs" / "control"


def _p(name: str):
    return CONTROL / name


def flag(name: str) -> bool:
    return _p(name).exists()


def set_flag(name: str, on: bool) -> None:
    CONTROL.mkdir(parents=True, exist_ok=True)
    if on != _p(name).exists():   # an operator lever really moved: counts as a human intervention (Factory Floor)
        from .floor import note_intervention
        note_intervention(name if on else f"un{name}", f"operator {'set' if on else 'cleared'} {name}")
    if on:
        _p(name).write_text(time.strftime("%H:%M:%S"), encoding="utf-8")
    else:
        _p(name).unlink(missing_ok=True)


def reset() -> list[str]:
    """At the start of a new `factory run`: forget levers left over from an earlier run, and archive client
    changes still sitting in runs/inbox (they were meant for an earlier run, not this one). Returns them."""
    for n in ("pause", "stop", "question.json", "answer.json"):
        _p(n).unlink(missing_ok=True)
    inbox, moved = ROOT / "runs" / "inbox", []
    if inbox.exists():
        old = inbox / "stale"
        for p in [p for p in inbox.iterdir() if p.is_file()]:
            old.mkdir(exist_ok=True)
            p.replace(old / p.name)
            moved.append(p.name)
    return moved


def checkpoint(run, where: str) -> bool:
    """Call at safe points. Waits while paused; returns True if the operator asked to stop & deliver."""
    if flag("pause") and not flag("stop"):
        run.event("operator", f"paused by the operator ({where}) — waiting for resume")
        run.stuck("paused by the operator")
        while flag("pause") and not flag("stop"):
            time.sleep(2)
        run.stuck("nothing")
        run.event("operator", "resumed by the operator")
    if flag("stop"):
        return True
    return False


def ask_batch(run, batch: dict, wait_s: int = 120) -> dict:
    """Story 34: several questions (+ assumptions to review) on ONE card with ONE timer. Never blocks longer
    than wait_s. answer.json: {"id", "answers": {"Q1": "..."}, "overrides": {"A3": "..."}} — or, from the CLI,
    {"id", "answer": "..."}: "ok"/"accept"/"yes" = take every recommendation, other text = answer to Q1.
    Returns {"answers", "overrides", "source"}."""
    CONTROL.mkdir(parents=True, exist_ok=True)
    qid = uuid.uuid4().hex[:8]
    q = {**batch, "id": qid, "run": getattr(run, "id", ""), "kind": "batch",
         "asked": time.strftime("%H:%M:%S"), "deadline": time.time() + wait_s, "wait_s": wait_s}
    _p("question.json").write_text(json.dumps(q, indent=2), encoding="utf-8")
    n = len(batch.get("questions") or [])
    run.event("question", f"asking the operator {n} question(s) on one card (recommended options in {wait_s // 60} min "
                          f"{wait_s % 60}s if nobody answers)")
    run.stuck(f"waiting for answers to {n} question(s)")
    out = {"answers": {}, "overrides": {}, "source": "default"}
    while time.time() < q["deadline"] and not flag("stop"):
        a = _p("answer.json")
        if a.exists():
            try:
                got = json.loads(a.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                got = {}
            if got.get("id") == qid:
                if isinstance(got.get("answers"), dict) or isinstance(got.get("overrides"), dict):
                    out = {"answers": got.get("answers") or {}, "overrides": got.get("overrides") or {}, "source": "operator"}
                    break
                txt = str(got.get("answer", "")).strip()
                if txt:
                    qs = batch.get("questions") or []
                    if txt.lower() not in ("ok", "accept", "yes", "recommended") and qs:
                        out["answers"] = {qs[0]["id"]: txt}
                    out["source"] = "operator"
                    break
        time.sleep(2)
    _p("question.json").unlink(missing_ok=True)
    _p("answer.json").unlink(missing_ok=True)
    run.stuck("nothing")
    run.event("question", "answers received from the operator" if out["source"] == "operator"
              else "no answer in time — continuing with the recommended options")
    if out["source"] == "operator":
        from .floor import note_intervention
        note_intervention("answer", f"answered {len(out['answers'])} question(s), {len(out['overrides'])} correction(s)")
    return out


def ask(run, question: str, default: str, options: list[str] | None = None, wait_s: int = 180) -> tuple[str, str]:
    """Ask the operator; returns (answer, "operator" | "default"). Never blocks longer than wait_s."""
    CONTROL.mkdir(parents=True, exist_ok=True)
    qid = uuid.uuid4().hex[:8]
    q = {"id": qid, "run": run.id, "question": question, "default": default, "options": options or [],
         "asked": time.strftime("%H:%M:%S"), "deadline": time.time() + wait_s}
    _p("question.json").write_text(json.dumps(q, indent=2), encoding="utf-8")
    run.event("question", f"asking the operator: {question} (default in {wait_s // 60} min: {default})")
    run.stuck(f"waiting for an answer: {question[:80]}")
    answer, source = default, "default"
    while time.time() < q["deadline"] and not flag("stop"):
        a = _p("answer.json")
        if a.exists():
            try:
                got = json.loads(a.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                got = {}
            if got.get("id") == qid and str(got.get("answer", "")).strip():
                answer, source = str(got["answer"]).strip(), "operator"
                break
        time.sleep(2)
    _p("question.json").unlink(missing_ok=True)
    _p("answer.json").unlink(missing_ok=True)
    run.stuck("nothing")
    run.event("question", f"answer ({source}): {answer}")
    if source == "operator":
        from .floor import note_intervention
        note_intervention("answer", answer[:120])
    return answer, source
