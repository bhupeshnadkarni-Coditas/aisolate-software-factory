"""CLARIFY — how the factory gets requirements clarity (Story 34, L54).

Evidence (30 runs before this story): the Analyst wrote 102 assumptions and asked 2 questions. The guesses were
baked into the criteria, so the tests "proved" them, and nobody saw them (not on the dashboard, not in the PR).

Now every assumption is sorted into one of three kinds and handled the cheapest correct way:
  code      a fact about the codebase or a library ("Sunset exports Badge", "src/pages/Home.tsx exists")
            → checked BY CODE against the package's real exports and the repo files. 0 tokens.
              A definite "wrong" feeds a correction back to the Analyst (one re-run, shared with the answers).
  product   a behaviour choice the request does not settle ("dates as YYYY-MM-DD")
            → high impact: asked, Claude-Code style (recommended option + alternatives + consequence + "Other")
            → low impact: shown on the dashboard and in the PR; the operator can change it any time.
  cosmetic  wording/style no test would check → shown, never asked.

All questions are asked in ONE batch with ONE timer; nobody answering = the recommended options (the factory
never stops for a person). Everything is recorded as a decision log: run state, clarifications.md, the PR.
"""
from __future__ import annotations

import difflib
import json
import re
from pathlib import Path

KINDS = ("code", "product", "cosmetic")


# ── normalise (lenient: free models reply in many shapes; never let this break the Analyst) ──────────────
def norm_assumptions(raw) -> list[dict]:
    out = []
    for i, a in enumerate(raw or [], 1):
        if isinstance(a, str):
            a = {"text": a}
        if not isinstance(a, dict) or not str(a.get("text", "")).strip():
            continue
        kind = str(a.get("kind", "")).lower()
        out.append({
            "id": f"A{i}", "text": str(a["text"]).strip()[:400],
            "kind": kind if kind in KINDS else _guess_kind(str(a["text"])),
            "impact": "high" if str(a.get("impact", "")).lower() == "high" else "low",
            "names": [str(n) for n in (a.get("names") or []) if isinstance(n, (str, int))][:8],
            "files": [str(f) for f in (a.get("files") or []) if isinstance(f, str)][:8],
            "status": a.get("status") or "assumed", "evidence": a.get("evidence", ""),
        })
    return out


def _guess_kind(text: str) -> str:
    """Older runs wrote plain strings: a rough guess, only used for display."""
    t = text.lower()
    if re.search(r"\b(already|existing|exports?|provides|contains|is served at|src/|\.tsx?|\.py)\b", t):
        return "code"
    return "product"


def norm_questions(raw, limit: int = 4) -> list[dict]:
    out = []
    for q in raw or []:
        if isinstance(q, str):
            q = {"question": q}
        if not isinstance(q, dict) or not str(q.get("question", "")).strip():
            continue
        opts = []
        for o in q.get("options") or []:
            if isinstance(o, str) and o.strip():
                opts.append({"label": o.strip()[:120], "consequence": ""})
            elif isinstance(o, dict) and str(o.get("label", "")).strip():
                opts.append({"label": str(o["label"]).strip()[:120], "consequence": str(o.get("consequence", "")).strip()[:200]})
        default = str(q.get("default", "")).strip()
        rec = q.get("recommended")
        if not isinstance(rec, int) or not 0 <= rec < len(opts):
            rec = next((i for i, o in enumerate(opts) if default and o["label"].lower() == default.lower()), None)
        if rec is None:                       # the default is not among the options: it becomes option 1
            if default or not opts:
                opts.insert(0, {"label": (default or "Proceed with the factory's best guess")[:120], "consequence": ""})
            rec = 0
        opts = opts[:4]
        out.append({"id": f"Q{len(out) + 1}", "header": _short(str(q.get("header", "")).strip()) or f"Question {len(out) + 1}",
                    "question": str(q["question"]).strip()[:300], "why": str(q.get("why", "")).strip()[:200],
                    "options": opts, "recommended": min(rec, len(opts) - 1),
                    "features": [str(f) for f in (q.get("features") or []) if isinstance(f, str)]})
        if len(out) >= limit:
            break
    return out


def _short(h: str, n: int = 24) -> str:
    """Card header: whole words only (a cut 'Discount stackin' reads as a typo)."""
    if len(h) <= n:
        return h
    return (h[:n].rsplit(" ", 1)[0] or h[:n]).rstrip(" -/·") + "…"


def recommended(q: dict) -> str:
    return q["options"][q["recommended"]]["label"] if q.get("options") else ""


# ── code facts: checked by code, 0 tokens ───────────────────────────────────────────────────────────────
def check_code_facts(assumptions: list[dict], repo: Path, files: list[str], packages: list[str]) -> list[dict]:
    """Marks each 'code' assumption confirmed / wrong / unchecked. Only a DEFINITE contradiction is 'wrong':
    a named file that does not exist, or a name the library's real export list lacks AND the repo never uses.
    Can't tell (no export list, free text) = unchecked, never wrong (no false alarms)."""
    from .preflight import exported_names
    exports: set[str] = set()
    known = False
    for pkg in packages:
        names = exported_names(repo, pkg)
        if names:
            exports |= set(names)
            known = True
    src_text = None

    def in_repo(name: str) -> bool:
        nonlocal src_text
        if src_text is None:
            chunks = []
            for f in files[:400]:
                p = repo / f
                if p.suffix in (".ts", ".tsx", ".js", ".jsx", ".py", ".cs", ".java", ".go", ".vue") and p.is_file():
                    try:
                        chunks.append(p.read_text(encoding="utf-8", errors="replace")[:60000])
                    except OSError:
                        pass
            src_text = "\n".join(chunks)
        return re.search(rf"\b{re.escape(name)}\b", src_text) is not None

    for a in assumptions:
        if a["kind"] != "code":
            continue
        bad, good = [], []
        for f in a["files"]:
            f2 = f.strip().lstrip("./")
            if (repo / f2).exists():
                good.append(f"{f2} exists")
            else:
                near = difflib.get_close_matches(f2, files, n=2, cutoff=0.5)
                bad.append(f"{f2} does not exist" + (f" (closest: {', '.join(near)})" if near else ""))
        for n in a["names"]:
            if not re.fullmatch(r"[A-Za-z_$][\w$.]*", n):
                continue
            head = n.split(".")[0]
            if known and head in exports:
                good.append(f"{head} is exported by the library")
            elif in_repo(head):
                good.append(f"{head} is used in the code")
            elif known and head[:1].isupper():
                near = difflib.get_close_matches(head, sorted(exports), n=3, cutoff=0.6)
                bad.append(f"{head} is not exported by the library" + (f" (closest: {', '.join(near)})" if near else ""))
        if bad:
            a["status"], a["evidence"] = "wrong", "; ".join(bad)
        elif good:
            a["status"], a["evidence"] = "confirmed", "; ".join(good)
        else:
            a["status"], a["evidence"] = "unchecked", "nothing checkable named"
    return assumptions


def corrections(assumptions: list[dict]) -> str:
    wrong = [a for a in assumptions if a["status"] == "wrong"]
    if not wrong:
        return ""
    return ("\n\n# Facts checked in the codebase by code (trust these over any guess)\n"
            + "\n".join(f"- You assumed: {a['text']} — WRONG: {a['evidence']}" for a in wrong)
            + "\nRewrite the criteria so they do not depend on the wrong assumption.\n")


# ── asking: one batch, one timer, never blocks longer than wait_s ──────────────────────────────────────
def ask(run, questions: list[dict], assumptions: list[dict], wait_s: int, stage: str, title: str = "") -> dict:
    """Returns {"answers": {qid: (answer, source)}, "overrides": {aid: text}, "source": operator|default}."""
    from . import control
    reviewable = [a for a in assumptions if a["kind"] != "code"]
    got = control.ask_batch(run, {
        "stage": stage, "title": title or "The factory needs a few decisions",
        "questions": questions, "assumptions": reviewable,
        # the single-question readers (CLI, older dashboards, advice line) keep working:
        "question": f"{len(questions)} question(s) before building: " + "; ".join(q["question"][:70] for q in questions),
        "default": "the recommended option for each", "options": [],
    }, wait_s)
    answers, src = {}, got.get("source", "default")
    for q in questions:
        a = str((got.get("answers") or {}).get(q["id"], "")).strip()
        # an operator "accept all" (CLI "ok") is a confirmation, not a timeout
        answers[q["id"]] = (a, "operator") if a else (recommended(q), "operator" if src == "operator" else "default")
    overrides = {k: str(v).strip() for k, v in (got.get("overrides") or {}).items() if str(v).strip()}
    return {"answers": answers, "overrides": overrides, "source": src}


def decisions(questions: list[dict], assumptions: list[dict], got: dict) -> tuple[list[dict], list[str]]:
    """Decision log + the clarification lines that actually change the build (answers that differ from the
    recommended option, free text, changed assumptions). Answers equal to the recommendation change nothing."""
    log, clar = [], []
    for q in questions:
        ans, src = got["answers"].get(q["id"], (recommended(q), "default"))
        rec = recommended(q)
        same = ans.strip().lower() == rec.strip().lower()
        log.append({"id": q["id"], "header": q["header"], "question": q["question"], "answer": ans,
                    "recommended": rec, "source": src,
                    "outcome": ("confirmed by you" if same else "changed by you") if src == "operator" else "default (no answer in time)"})
        if not same:
            clar.append(f"- {q['question']} → {ans}")
    by_id = {a["id"]: a for a in assumptions}
    for aid, text in got.get("overrides", {}).items():
        a = by_id.get(aid)
        if a and text.strip().lower() != a["text"].strip().lower():
            a["status"], a["evidence"] = "changed by you", text
            log.append({"id": aid, "header": "Assumption", "question": a["text"], "answer": text,
                        "recommended": a["text"], "source": "operator", "outcome": "changed by you"})
            clar.append(f"- Instead of assuming \"{a['text']}\": {text}")
    return log, clar


def summary(c: dict) -> dict:
    """One line of numbers for the dashboard and the PR."""
    A = c.get("assumptions") or []
    D = c.get("decisions") or []
    return {"asked": sum(1 for d in D if d["id"].startswith("Q") and not d["outcome"].startswith("assumed")),
            "answered": sum(1 for d in D if d["source"] == "operator" and d["id"].startswith("Q")),
            "defaulted": sum(1 for d in D if d["source"] == "default"),
            "facts_checked": sum(1 for a in A if a["kind"] == "code" and a["status"] in ("confirmed", "wrong", "contradicted"))
                             + len(c.get("corrected") or []),
            "facts_corrected": len(c.get("corrected") or []),
            "assumed": sum(1 for a in A if a["kind"] != "code" and a["status"] == "assumed")}


def markdown(c: dict) -> str:
    s = summary(c)
    L = ["# Requirements clarity — assumptions and decisions", "",
         f"Asked {s['asked']} · answered {s['answered']} · defaulted {s['defaulted']} · "
         f"code facts checked {s['facts_checked']} (0 tokens) · corrected {s['facts_corrected']} · still assumed {s['assumed']}", ""]
    if c.get("decisions"):
        L += ["## Decisions", "", "| | Question | Answer | How |", "|---|---|---|---|"]
        L += [f"| {d['id']} | {d['question']} | {d['answer']} | {d['outcome']} |" for d in c["decisions"]]
        L.append("")
    if c.get("corrected"):
        L += ["## Code facts the Analyst got wrong (corrected before building)", ""]
        L += [f"- {a['text']} — {a['evidence']}" for a in c["corrected"]]
        L.append("")
    if c.get("assumptions"):
        L += ["## Assumptions", "", "| | Kind | Impact | Assumption | Status |", "|---|---|---|---|---|"]
        L += [f"| {a['id']} | {a['kind']} | {a['impact']} | {a['text']} | {a['status']}"
              + (f" — {a['evidence']}" if a.get("evidence") else "") + " |" for a in c["assumptions"]]
    return "\n".join(L) + "\n"


def pr_lines(c: dict | None) -> list[str]:
    if not c:
        return []
    s = summary(c)
    out = ["### Assumptions & decisions (requirements clarity)",
           f"_Asked {s['asked']} · answered {s['answered']} · defaulted {s['defaulted']} · code facts checked "
           f"{s['facts_checked']} · corrected {s['facts_corrected']}_"]
    out += [f"- **{d['id']}** {d['question']} → **{d['answer']}** ({d['outcome']})" for d in c.get("decisions") or []]
    out += [f"- {a['kind']}: {a['text']}" + (" ⚠️ high impact" if a["impact"] == "high" else "")
            for a in c.get("assumptions") or [] if a["kind"] != "code" and a["status"] == "assumed"]
    return out + [""]


def view(run_dir: Path, st: dict) -> dict | None:
    """What the dashboard shows for a run; older runs (plain-string assumptions) are normalised on read."""
    c = st.get("clarify")
    if c:
        return {**c, "summary": summary(c)}
    f = run_dir / "requirements.v1.json"
    if not f.exists():
        return None
    try:
        r = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    c = {"assumptions": norm_assumptions(r.get("assumptions")), "decisions": [], "corrected": [], "legacy": True}
    return {**c, "summary": summary(c)}


def save(run_dir: Path, c: dict) -> None:
    (run_dir / "clarifications.json").write_text(json.dumps(c, indent=2), encoding="utf-8")
    (run_dir / "clarifications.md").write_text(markdown(c), encoding="utf-8")

