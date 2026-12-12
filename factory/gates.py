"""Quality gates — plain-code checks a change must pass before it may be committed.

"Tests pass" is necessary but not sufficient. The bake-off on TinyDB showed why:
  * Aider passed every test — but added no tests (request said to).
  * mini-swe-agent passed every test — but vendored pytest into the repo (523 files).
Each gate returns a list of problems; any problem = reject, roll back, and tell the coder why.
"When a check fails, the work goes back. It never goes forward."
"""
from __future__ import annotations

import re
from fnmatch import fnmatch
from pathlib import Path

from .shell import TestResult, run


def all_changed(repo: Path) -> list[str]:
    out = run(["git", "status", "--porcelain", "--untracked-files=all"], repo).output
    return [ln[3:].strip().strip('"') for ln in out.splitlines() if ln.strip()]


# ── 1. scope: right size and shape (cheap, before tests) ─────────────────────
def scope_problems(repo: Path, baseline_files: list[str], cfg: dict, protected: list[str] = ()) -> list[str]:
    g, problems = cfg.get("gates", {}), []
    changed = all_changed(repo)
    limit = g.get("max_files_changed", 15)
    if len(changed) > limit:
        problems.append(f"changed {len(changed)} files (limit {limit}) — keep the change focused; "
                        "never install packages or copy libraries into the repo")
    if not g.get("allow_new_top_dirs", False):
        known = {f.split("/")[0] for f in baseline_files}
        allowed = set(g.get("allowed_new_top_dirs") or [])   # e.g. "server" for Potato's token step (L49)
        new_dirs = sorted({c.split("/")[0] for c in changed if "/" in c} - known - allowed)
        if new_dirs:
            problems.append(f"created new top-level folders {new_dirs} — put code in the existing structure")
    pats = list(cfg["target"].get("protected_paths", []) or []) + list(protected)
    hit = sorted({c for c in changed for p in pats if fnmatch(c, p)})
    if hit:
        problems.append(f"modified protected files {hit} — these are the Tester's acceptance tests "
                        "or protected paths; change the code, not the tests")
    return problems


# ── 2. secrets: no passwords or keys in code (a scanner in the pipeline) ─────
SECRET_PATTERNS = [
    ("AWS access key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("private key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
    ("API key (sk-/gsk_/nvapi-/ghp_)", re.compile(r"\b(?:sk-[A-Za-z0-9_-]{20,}|gsk_[A-Za-z0-9]{20,}|nvapi-[A-Za-z0-9_-]{20,}|gh[pous]_[A-Za-z0-9]{30,})")),
    ("Slack token", re.compile(r"\bxox[abpr]-[A-Za-z0-9-]{10,}")),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
]
GENERIC = re.compile(r"(?i)\b(api[_-]?key|secret|token|passw(?:or)?d)\b\s*[:=]\s*['\"][^'\"\s]{12,}['\"]")
TESTISH = re.compile(r"(^|/)(tests?|__tests__|spec)/|test_|\.test\.|\.spec\.")


def secret_problems(repo: Path) -> list[str]:
    """Scan only ADDED lines of the pending change."""
    run(["git", "add", "-A"], repo)
    diff = run(["git", "diff", "--cached", "-U0", "--no-color"], repo).output
    problems, current = [], ""
    for line in diff.splitlines():
        if line.startswith("+++ b/"):
            current = line[6:]
        elif line.startswith("+") and not line.startswith("+++"):
            for name, rx in SECRET_PATTERNS:
                if rx.search(line):
                    problems.append(f"possible {name} in {current}")
            if not TESTISH.search(current) and GENERIC.search(line):
                problems.append(f"hard-coded credential in {current} — read it from configuration/env instead")
    return sorted(set(problems))


# ── 3. ratchet: each task may not lose ground ────────────────────────────────
def ratchet_problems(res: TestResult, prev: TestResult, broken: list[str] | None = None,
                     replaced: list[str] | None = None) -> list[str]:
    """`replaced`: template placeholder tests (gates.replaceable_tests) that passed before and fail now. That is
    expected when the feature replaces that screen, so they are not counted as lost ground (L43). The change
    must still make at least one other test newly pass, or it has not delivered anything yet."""
    if res.passed == 0 and res.failed == 0 and prev.passed > 0:
        return ["the test suite no longer runs (collection/compile error) — see output"]
    problems = []
    if broken:
        problems.append(f"previously passing tests now FAIL: {', '.join(broken[:5])} — something that worked is "
                        "broken; keep existing behaviour (titles, names, roles) intact")
    passed, failed = res.passed, res.failed
    if replaced:
        r = len(replaced)
        if res.passed + r <= prev.passed:   # nothing newly passes: say what is really missing (L43)
            problems.append(f"the template placeholder test(s) {', '.join(replaced[:3])} now fail, which is expected "
                            f"when the feature replaces that screen — but no other test newly passes "
                            f"({res.passed} pass now, {prev.passed} before): the feature is not delivered yet; "
                            "make the failing acceptance tests pass (see the test output)")
            return problems
        passed, failed = res.passed + r, res.failed - r
    if passed < prev.passed:
        problems.append(f"fewer tests pass than before this task ({passed} < {prev.passed}) — "
                        "something that worked is now broken")
    # More failures are fine when more tests also PASS: a test file that could not load (its module did not
    # exist yet) starts running and some of its tests are still pending later tasks (lesson L24).
    # Old tests are protected by identity above, not by this count.
    if failed > prev.failed and passed <= prev.passed:
        problems.append(f"more tests fail than before this task ({failed} > {prev.failed}) and none newly pass")
    return problems


# ── 4. final: everything green, held-out tests included, and tests were added ──
def new_failures(res: TestResult, baseline_failing: set[str]) -> list[str] | None:
    """Failing tests that were NOT already failing when this run started. None = can't tell (no test ids,
    e.g. a compile error) — treat as failing."""
    ids = failing_of(res)
    if not ids:
        return None
    return [i for i in ids if i not in baseline_failing]


def final_problems(res: TestResult, heldout: TestResult | None, original: TestResult, cfg: dict,
                   baseline_failing: set[str] | None = None) -> list[str]:
    """Done = no NEW failures (tests already failing at the start don't count against this feature — the
    repo never ends worse than it started, L34), held-out checks pass, and new tests prove the feature."""
    problems = []
    if not res.ok:
        nf = new_failures(res, baseline_failing or set())
        if nf is None or nf:
            problems.append(f"test suite is not green ({len(nf) if nf else res.failed} failing"
                            + (f", {res.failed - len(nf)} already failing at the start)" if nf else ")"))
    if res.passed < original.passed:
        problems.append(f"fewer tests pass than at the start ({res.passed} < {original.passed})")
    if cfg.get("gates", {}).get("require_new_tests", True) and res.passed <= original.passed:
        problems.append("no new passing tests compared to the start — the feature is not proven")
    if heldout is not None and not heldout.ok:
        hf = new_failures(heldout, baseline_failing or set())
        if hf is None or hf:
            problems.append(f"{len(hf) if hf else (heldout.failed or 'some')} held-out acceptance checks fail")
    return problems


def failing_test_names(output: str, limit: int = 200) -> list[str]:
    """Failing test ids from common runners: pytest "FAILED path::name", vitest "FAIL path > suite > name",
    jest "● suite › name". Also used for held-out failures (names only, never the test code)."""
    names = re.findall(r"(?m)^(?:FAILED|ERROR)\s+(\S+)", output)                   # pytest
    names += [n.strip() for n in re.findall(r"(?m)^\s*FAIL\s+(\S+\s+>.+?)\s*$", output)]  # vitest
    names += [n.strip() for n in re.findall(r"(?m)^\s*●\s+(.+›.+?)\s*$", output)]       # jest
    names += re.findall(r"(?m)^\s*--- FAIL: (\S+)", output)                           # go test -v
    return list(dict.fromkeys(names))[:limit]


def failing_of(res: TestResult) -> list[str]:
    """Failing test ids: from the report file when there was one, else parsed from the text output."""
    return res.failing if res.failing is not None else failing_test_names(res.output)


def regressions(res: TestResult, baseline_failing: set[str], repo: Path, base_sha: str) -> list[str]:
    """Tests that EXISTED and passed before the factory touched the repo, but fail now (lessons L16, L21).
    Counts can hide this (9 new passing tests mask 1 broken old one). A test is "old" only if its
    name appears in the baseline version of its file — new tests in old files don't count."""
    if res.ok:
        return []
    out, cache = [], {}
    for name in failing_of(res):
        if name in baseline_failing:
            continue
        file, title = _split_test_id(name)
        if file not in cache:
            r = run(["git", "show", f"{base_sha}:{file}"], repo)
            cache[file] = r.output if r.ok else ""
        if cache[file] and title and title in cache[file]:
            out.append(name)
    return out


def _split_test_id(name: str) -> tuple[str, str]:
    """pytest 'tests/x.py::Class::test_a[1]' / vitest 'src/x.test.tsx > suite > title'."""
    if "::" in name:
        file, rest = name.split("::", 1)
        return file, re.sub(r"\[.*\]$", "", rest.split("::")[-1])
    if " > " in name:
        parts = name.split(" > ")
        return parts[0].strip(), parts[-1].strip()
    return name, ""
