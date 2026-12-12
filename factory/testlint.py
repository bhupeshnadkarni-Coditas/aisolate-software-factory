"""JUDGE CHECKS — keep the factory's own tests and verdicts honest, in code, at zero tokens (Story 35, L55/L56).

Scorecard 20261211 (docs/bakeoffs/scorecard-expense-20261211.md): 19% of the Tester's tests failed builds that
met the request, and every Arbiter miss blamed the code for such a test. The patterns were mechanical:
a heading role for plain text, cells required to be NAMED "amount", data-testid, scope="col", CSS and layout
measured in jsdom (which has no layout), all-row counts that include the header row.

  lint(text, request)          → {test title: [reasons]}   flag tests that ask for what the request never said
  override(verdicts, bodies, request) → a code_wrong verdict on a test that lint() flags becomes test_wrong
                                 (efficiency.judge_checks). Scorecard: test_wrong verdicts were right 16/16,
                                 code_wrong only 5/12 — the misses were all over-asking tests.
  role_inventory(output)       → "Rendered page: table 1, row 4, cell 12, …" from Testing Library's role dump,
                                 so the Arbiter sees what IS on the page. Its failure excerpt was cut at ~600
                                 characters before the table (S1: "only a header is rendered" — wrong).
  strip_ansi(text)             → no terminal colour codes in what a model is sent (they cost tokens).

Measured and dropped (docs/bakeoffs/judges-expense-20261211.md): lint at Tester time as a filter (23 false
alarms for 16 catches — a pattern in the source does not mean the test fails a correct build), loosen-and-retry
(3 of 24 fixed), a regex check of the Arbiter's reason (0 of 7).

JS/TS (Testing Library) only; any other language passes through untouched.
"""
from __future__ import annotations

import re

TEST_START = re.compile(r"^\s*(?:test|it)(?:\.\w+)?\(\s*([\"'`])(.*?)\1", re.M)
_STRUCT_ROLES = "cell|row|columnheader|rowheader|gridcell|table|rowgroup"
_LANDMARKS = {"main": "main", "banner": "banner", "navigation": "navigation", "region": "region",
              "status": "status", "contentinfo": "footer", "complementary": "sidebar", "article": "article"}
_LAYOUT = r"getBoundingClientRect|getComputedStyle|offset(?:Width|Height|Top|Left)|scroll(?:Width|Height)|client(?:Width|Height)|innerWidth"


def blocks(text: str) -> list[tuple[str, int, int]]:
    """(title, start, end) of each top-level-or-nested test(...) call, end = after its closing parenthesis."""
    out = []
    for m in TEST_START.finditer(text):
        end = _close(text, text.index("(", m.start()))
        if end:
            out.append((m.group(2), m.start(), end))
    return out


def _close(text: str, i: int) -> int | None:
    """Index after the parenthesis matching text[i] == '(' — skips strings, template literals and comments."""
    depth, j, n = 0, i, len(text)
    while j < n:
        c = text[j]
        if c in "\"'`":
            k = j + 1
            while k < n and text[k] != c:
                k += 2 if text[k] == "\\" else 1
            j = k + 1
            continue
        if text.startswith("//", j):
            j = text.find("\n", j) if text.find("\n", j) >= 0 else n
            continue
        if text.startswith("/*", j):
            j = (text.find("*/", j) + 2) if text.find("*/", j) >= 0 else n
            continue
        if c == "/" and re.match(r"[(,=:!&|?{};\s]", text[j - 1] if j else " ") and not text.startswith("/ ", j):
            k = j + 1            # a regex literal: skip to its closing slash (not inside [...])
            in_cls = False
            while k < n and text[k] != "\n":
                if text[k] == "\\":
                    k += 2
                    continue
                if text[k] == "[":
                    in_cls = True
                elif text[k] == "]":
                    in_cls = False
                elif text[k] == "/" and not in_cls:
                    break
                k += 1
            if k < n and text[k] == "/":
                j = k + 1
                continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    return None


def _sentence_with(request: str, phrase: str) -> str:
    phrase = phrase.strip().lower()
    for s in re.split(r"(?<=[.!?\n])\s+", request):
        if phrase and phrase in s.lower():
            return s.lower()
    return ""


def _name_text(arg: str) -> str:
    """The literal text inside a name: /…/ or "…" option (regex escapes removed)."""
    m = re.search(r"name\s*:\s*(/((?:\\.|[^/])+)/\w*|([\"'`])(.*?)\3)", arg)
    if not m:
        return ""
    raw = m.group(2) if m.group(2) is not None else m.group(4) or ""
    return re.sub(r"\\(.)", r"\1", re.sub(r"[\^$]|\\s[*+?]?|\.\*|\(\?:|\)", " ", raw)).strip()


def lint(text: str, request: str) -> dict[str, list[str]]:
    """Tests that ask for something the request (+ criteria) never states. Only these patterns — each one
    failed correct builds in the scorecard; anything else is left to the gates and the Arbiter."""
    vocab = request.lower()
    out: dict[str, list[str]] = {}
    for title, a, b in blocks(text):
        body, why = text[a:b], []
        for m in re.finditer(rf"ByRole\(\s*[\"']({_STRUCT_ROLES})[\"']\s*,\s*\{{[^}}]*\bname\s*:", body):
            why.append(f"requires a {m.group(1)} with an accessible NAME the request never gives")
        for m in re.finditer(r"ByRole\(\s*[\"']heading[\"']\s*(,\s*\{[^}]*\})?", body):
            named = _name_text(m.group(1) or "")
            sent = _sentence_with(request, named.split()[0] if named else "")
            if named and sent and not re.search(r"\b(title|heading|header)\b", sent):
                why.append(f"requires '{named[:30]}' to be a HEADING; the request only says to show it")
        for role, word in _LANDMARKS.items():
            if re.search(rf"ByRole\(\s*[\"']{role}[\"']", body) and role not in vocab and word not in vocab:
                why.append(f"requires a '{role}' landmark the request never mentions")
        if re.search(r"ByTestId\(|data-testid", body) and not re.search(r"test.?id", vocab):
            why.append("depends on data-testid (implementation detail)")
        for m in re.finditer(r"toHaveAttribute\(\s*[\"']([\w-]+)[\"']|getAttribute\(\s*[\"']([\w-]+)[\"']", body):
            attr = m.group(1) or m.group(2)
            if attr.lower() not in vocab and not attr.startswith("aria-label"):
                why.append(f"requires the '{attr}' attribute the request never mentions")
        if re.search(_LAYOUT, body):
            why.append("measures layout/CSS in jsdom, which has no layout engine (always 0 / empty)")
        if re.search(r"toHaveClass\(|className|classList|toHaveStyle\(|\.style\.", body):
            why.append("depends on CSS classes or inline styles (implementation detail)")
        if re.search(r"getAllByRole\(\s*[\"']row[\"']\s*\)", body) and re.search(r"toHaveLength\(", body) \
                and not re.search(r"\.slice\(|\.filter\(|rowgroup|within\(", body):
            why.append("counts ALL rows — the header row is a row too")
        if re.search(r"readFileSync|from\s+[\"']fs[\"']|require\([\"']fs[\"']\)", body):
            why.append("reads source files instead of testing behaviour")
        if why:
            out[title] = list(dict.fromkeys(why))
    return out


def drop_tests(text: str, titles: set[str]) -> str:
    """Remove the given tests (by title). Everything else is kept byte for byte."""
    for title, a, b in sorted(blocks(text), key=lambda x: -x[1]):
        if title in titles:
            tail = text[b:]
            text = text[:a] + (tail[1:] if tail.startswith(";") else tail)
    return text


def override(verdicts: list[dict], bodies: dict[str, str], request: str) -> list[dict]:
    """code_wrong + the failing test asks for something the request never states → test_wrong (repair path).
    `bodies` = test id → test source. test_wrong / unclear verdicts are never changed."""
    out = []
    for v in verdicts:
        v = dict(v)
        body = bodies.get(v.get("test", ""), "")
        if v.get("verdict") == "code_wrong" and body:
            why = next(iter(lint(body, request).values()), None)
            if why:
                v["verdict"], v["override"] = "test_wrong", f"judge check: the test {why[0]}"
                v["reason"] = f"{v['override']} (Arbiter had said code_wrong: {v.get('reason', '')[:160]})"
        out.append(v)
    return out


ANSI = re.compile(r"\x1b\[[0-9;]*m")


def strip_ansi(text: str) -> str:
    return ANSI.sub("", text or "")


def role_inventory(output: str) -> str:
    """Count the roles Testing Library listed ("Here are the accessible roles: … table: … row: …") in the
    LARGEST dump in the output, plus heading names. "" when the output has no role dump."""
    text = strip_ansi(output)
    best = ""
    for m in re.finditer(r"Here are the accessible roles:(.*?)(?:\n\s*Ignored nodes|\n\s*❯|\n\s*at |\Z)", text, re.S):
        if len(m.group(1)) > len(best):
            best = m.group(1)
    if not best:
        return ""
    counts, heads = {}, []
    for sec in re.split(r"\n\s*-{10,}\s*\n", best):
        m = re.match(r"\s*([a-z]+):\s*\n", sec)
        if not m:
            continue
        role = m.group(1)
        names = re.findall(r'Name "([^"]*)":', sec)
        counts[role] = len(names) or 1
        if role == "heading":
            heads = [n for n in names if n][:4]
    parts = [f"{r} {n}" for r, n in counts.items()]
    return ("Rendered page (Testing Library roles): " + ", ".join(parts)
            + (f"; headings: {', '.join(repr(h) for h in heads)}" if heads else ""))


# ── Failure reasons for the dashboard (Story 35, display only — never changes an outcome) ──────────────────
# A failing test either could not FIND what it looked for (its guess about how the page is built was wrong, or
# the thing is missing), or found it and the VALUE was wrong, or crashed. Measured on the scorecard before use:
# tools/scorecard/scorecard.py, section "Why tests fail".
FAILURE_KINDS = {
    "not_found": "couldn't find the element it looked for",
    "value": "found it, wrong value",
    "crash": "test or page crashed",
}
_NOT_FOUND = re.compile(r"Unable to find|Found multiple elements|TestingLibraryElementError|"
                        r"Unable to fire|not found in the document|could not find|"
                        r"(?:received )?value must be an HTMLElement|to be in the document.*null|"
                        r"expected null to|expected undefined to", re.I)
_CRASH = re.compile(r"\b(TypeError|ReferenceError|SyntaxError|RangeError|Cannot read propert|is not a function|"
                    r"Failed to (?:load|resolve)|Transform failed)", re.I)

# The only lint rules with no false alarm on the scorecard (judges-expense-20261211.md: 3/0 and 2/0).
RELIABLE_RULES = ("to be a HEADING", "data-testid")


def failure_kind(message: str) -> str:
    """'not_found' | 'value' | 'crash' for a failing test's message ('' when there is no message)."""
    m = strip_ansi(message or "")
    if not m.strip():
        return ""
    if _NOT_FOUND.search(m):
        return "not_found"
    if _CRASH.search(m):
        return "crash"
    return "value"


def reliable_flags(body: str, request: str) -> list[str]:
    """lint() reasons from RELIABLE_RULES only — safe to show as 'likely asks for more than the request'."""
    return [w for ws in lint(body, request).values() for w in ws if any(r in w for r in RELIABLE_RULES)]
