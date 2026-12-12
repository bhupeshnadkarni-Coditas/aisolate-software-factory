"""ARBITER — when the same acceptance tests keep failing, decide whether the TEST or the CODE is wrong.

Lessons L13, L20, L27: three times a correct feature failed on a wrong acceptance test (asserting things the
client never asked for, or global state shared with other tests). The arbiter REPAIRS such tests — it never
waives them: a different-model role judges each failing test against the client's criterion (never against the
code), the Tester rewrites only the disputed tests from the stated reason, and the suite runs again. Code still
decides. Still red → the code is wrong and the normal path continues.

Cost: ~2 model calls (arbiter + tester repair), only when stuck, at most once per run.
"""
from __future__ import annotations

import re
from pathlib import Path

from .gates import _split_test_id, failing_of
from .shell import tail

ACCEPT_RX = re.compile(r"(?i)(factory[-_ ]?acceptance|factory[-_ ]?heldout)")
TEST_START = re.compile(r"^\s*(?:it|test)\s*\(|^\s*def test_|^\s*\[(?:Fact|Theory|Test)|^\s*@Test|^\s*func Test|"
                        r"^\s*describe\s*\(", re.M)


def acceptance_failures(*runs) -> list[str]:
    out = []
    for r in runs:
        if r is not None:
            out += [n for n in failing_of(r) if ACCEPT_RX.search(n)]
    return list(dict.fromkeys(out))


def test_body(text: str, title: str, max_lines: int = 45) -> str:
    """The test's source, found by its title (or method name), up to the next test."""
    if not title:
        return ""
    lines = text.splitlines()
    key = title.split("(")[0].strip()[:80]
    idx = next((i for i, ln in enumerate(lines) if key and key in ln), None)
    if idx is None:
        return ""
    start = idx
    while start > 0 and idx - start < 3 and lines[start - 1].strip().startswith(("[", "@")):
        start -= 1
    out = [lines[start]]
    for ln in lines[start + 1:start + max_lines]:
        if TEST_START.match(ln):
            break
        out.append(ln)
    return "\n".join(out)


DETAIL = re.compile(r"(?i)expected|actual|assert|received|error|exception|toBe|toEqual")


def failure_message(output: str, title: str, n: int = 18) -> str:
    """The most informative mention of the test in the output (the one followed by Expected/Actual/assert…),
    not merely the last one (summaries list names without details)."""
    key = title.split("(")[0].strip()[:60]
    hits = [m.start() for m in re.finditer(re.escape(key), output)] if key else []
    best = ""
    for h in hits:
        seg = "\n".join(output[h:h + 2500].splitlines()[:n])
        if len(DETAIL.findall(seg)) > len(DETAIL.findall(best)):
            best = seg
    return best or ("\n".join(output[hits[0]:hits[0] + 2500].splitlines()[:n]) if hits else "")


def same_ids(text_before: str, text_after: str) -> bool:
    """A repair may rewrite tests but never drop a criterion's coverage."""
    ids = lambda t: set(m.upper() for m in re.findall(r"(?i)\bac[-_ ]?\d+", t))  # noqa: E731
    return ids(text_before) <= ids(text_after)


def judge(gw, prompt: str, request: str, criteria: list[dict], cases: list[dict]) -> list[dict]:
    crit = "\n".join(f"- {c['id']}: {c['text']}" for c in criteria)
    body = "\n\n".join(f"## Test id: {c['id']}\n```\n{c['body'] or '(source not found)'}\n```\n"
                       f"Failure:\n```\n{c['message'] or '(no message captured)'}\n```" for c in cases)
    out = gw.chat_json("arbiter", [
        {"role": "system", "content": prompt},
        {"role": "user", "content": f"# Client request\n{request}\n\n# Acceptance criteria\n{crit}\n\n# Failing tests\n{body}"}])
    return [v for v in out.get("verdicts", []) if isinstance(v, dict) and v.get("test")]


def repair(gw, tester_prompt: str, request: str, criteria: list[dict], path: str, text: str,
           disputed: list[dict]) -> str | None:
    """The Tester rewrites ONLY the disputed tests in one file (from the reason, not the failure output)."""
    from .agents import FILE_RE
    from .workers.wholefile import NO_TOOLS
    crit = "\n".join(f"- {c['id']}: {c['text']}" for c in criteria)
    fix = "\n".join(f"- {d['test']}: {d['reason']}" for d in disputed)
    reply = gw.chat("tester", [
        {"role": "system", "content": tester_prompt + NO_TOOLS},
        {"role": "user", "content":
            f"# Request\n{request}\n\n# Acceptance criteria\n{crit}\n\n# Your test file `{path}`\n```\n{text}\n```\n\n"
            f"# These tests were judged WRONG against the criteria — rewrite ONLY them so they check exactly what "
            f"the criterion says (keep their names; keep every other test unchanged):\n{fix}\n\n"
            f"Reply with the complete corrected file only:\n=== FILE: {path} ===\n<entire file>\n=== END FILE ==="}],
        max_tokens=int(gw.cfg["budgets"].get("tester_max_tokens", 16000)))
    files = {p.strip().strip("`"): b.rstrip() + "\n" for p, b in FILE_RE.findall(reply)}
    new = files.get(path) or next((b for p, b in files.items() if p.endswith(Path(path).name)), None)
    if not new or not same_ids(text, new):
        return None
    return new


def cases_for(ids: list[str], texts: dict[str, str], outputs: str, cap: int) -> list[dict]:
    """Failing id → which acceptance file (visible / held-out) it lives in, its source and failure message."""
    out = []
    ids = sorted(ids, key=lambda i: "heldout" in i.lower())   # the visible tests first (they block the coder)
    for i in ids[:cap]:
        _, title = _split_test_id(i)
        title = title or i.rsplit(">", 1)[-1].strip()
        where = next((p for p, t in texts.items() if test_body(t, title)), None)
        out.append({"id": i, "file": where, "body": test_body(texts.get(where, ""), title) if where else "",
                    "message": failure_message(outputs, title) or tail(outputs, 12)[:800]})
    return out
