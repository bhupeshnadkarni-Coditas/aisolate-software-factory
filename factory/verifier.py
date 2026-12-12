"""VERIFIER — proves each acceptance criterion with evidence: criterion → the tests that check it → result.

Plain code, zero tokens. The Tester starts every test name with its criterion id (AC2: …, test_ac2_…),
so the mapping is a text search over the acceptance test files; the result comes from the final test run
(failing test ids). A criterion with no test is reported as UNPROVEN — honestly, never as passed.
"""
from __future__ import annotations

import re
from pathlib import Path

from .gates import failing_of


def _id_rx(cid: str) -> re.Pattern:
    m = re.match(r"^([A-Za-z]+)[-_ ]?0*(\d+)$", cid.strip())
    if not m:
        return re.compile(re.escape(cid), re.I)
    return re.compile(rf"(?<![A-Za-z0-9]){m.group(1)}[-_ ]?0*{m.group(2)}(?![0-9])", re.I)


def verify(criteria: list[dict], test_texts: dict[str, str], final_runs: list) -> list[dict]:
    """criteria + {test file: content} + final TestResults → one row per criterion."""
    failing = [n for r in final_runs if r is not None for n in failing_of(r)]
    ran_ok = any(r is not None and (r.passed or r.failed) for r in final_runs)
    # a test FILE that failed to load/collect proves nothing (vitest "FAIL path" with no test name, pytest
    # "ERROR path", compile errors) — its criteria must not show as proven (L41)
    unloaded = set()
    for r in final_runs:
        if r is not None and not r.ok:
            unloaded |= set(re.findall(r"(?m)^\s*(?:FAIL|ERROR)\s+([^\s>]+\.\w+)\s*(?:\[[^\]]*\])?\s*$", r.output))
    unloaded_names = {Path(u).name for u in unloaded}
    rows = []
    for c in criteria:
        rx = _id_rx(c["id"])
        hits = {f: len(rx.findall(t)) for f, t in test_texts.items() if rx.search(t)}
        bad = list(dict.fromkeys(n for n in failing if rx.search(n)))
        dead = [f for f in hits if Path(f).name in unloaded_names]
        if not hits:
            status = "unproven"
        elif dead and len(dead) == len(hits):
            status, bad = "failing", [f"{Path(f).name} did not load — its tests never ran" for f in dead]
        elif bad:
            status = "failing"
        elif ran_ok:
            status = "proven"
        else:
            status = "not run"
        rows.append({"id": c["id"], "text": c["text"], "status": status,
                     "evidence": [f"{Path(f).name} ({n})" for f, n in hits.items()], "failing": bad[:5]})
    return rows


ICON = {"proven": "✅", "failing": "❌", "unproven": "⚠️", "not run": "…"}


def to_markdown(rows: list[dict]) -> str:
    done = sum(r["status"] == "proven" for r in rows)
    out = [f"# Verification — {done} of {len(rows)} criteria proven by passing tests", "",
           "| | Criterion | Evidence (tests referencing it) |", "|---|---|---|"]
    for r in rows:
        ev = ", ".join(r["evidence"]) or "no test references this criterion"
        if r["failing"]:
            ev += " — failing: " + "; ".join(r["failing"])
        out.append(f"| {ICON[r['status']]} | **{r['id']}** {r['text'][:120]} | {ev} |")
    return "\n".join(out) + "\n"
