"""Test REPORTS — read which tests passed/failed from the standard XML files test runners write.

Text output differs per runner (pytest, vitest, xUnit, JUnit, go…); report files don't:
  junit  — JUnit XML: Maven Surefire, Gradle, pytest --junitxml, vitest/jest junit reporters, go-junit-report
  trx    — Visual Studio TRX: `dotnet test --logger trx` (built in, no extra package)
A test id is "path/to/File > title" — the same shape the ratchet already uses (lessons L16, L21) —
so "which old test broke" works for every language. Zero tokens: plain XML parsing.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def clear(repo: Path, pattern: str) -> None:
    """Delete old report files first — a stale report would lie about this run."""
    for p in repo.glob(pattern):
        p.unlink(missing_ok=True)


def parse(repo: Path, pattern: str, fmt: str, files: list[str]) -> tuple[int, int, list[str]] | None:
    """(passed, failed, failing ids) from every report matching `pattern`, or None if no report exists
    (e.g. the build failed before tests ran — the caller then falls back to the text output)."""
    paths = sorted(repo.glob(pattern))
    if not paths:
        return None
    passed = failed = 0
    failing: list[str] = []
    for p in paths:
        try:
            root = ET.parse(p).getroot()
        except (ET.ParseError, OSError):
            continue
        rows = _trx(root) if fmt == "trx" else _junit(root)
        for cls, name, ok in rows:
            if ok is None:
                continue  # skipped
            if ok:
                passed += 1
            else:
                failed += 1
                failing.append(f"{_file_for(cls, files)} > {name}")
    return passed, failed, list(dict.fromkeys(failing))


def _junit(root):
    for tc in root.iter():
        if _local(tc.tag) != "testcase":
            continue
        kids = {_local(k.tag) for k in tc}
        ok = None if "skipped" in kids else not ({"failure", "error"} & kids)
        yield (tc.get("file") or tc.get("classname") or ""), _title(tc.get("name", "")), ok


def _trx(root):
    # TRX: <UnitTestResult testName="Ns.Class.Method(args)" outcome="Passed|Failed|NotExecuted"/>
    defs = {}
    for el in root.iter():
        if _local(el.tag) == "UnitTest":
            tm = next((k for k in el if _local(k.tag) == "TestMethod"), None)
            if tm is not None:
                defs[el.get("id")] = (tm.get("className", ""), tm.get("name", ""))
    for el in root.iter():
        if _local(el.tag) != "UnitTestResult":
            continue
        cls, name = defs.get(el.get("testId"), ("", el.get("testName", "")))
        out = el.get("outcome", "")
        ok = True if out == "Passed" else (None if out in ("NotExecuted", "Inconclusive") else False)
        if not cls and "." in name:
            cls, name = name.rsplit(".", 1) if "(" not in name else name.split("(")[0].rsplit(".", 1)
        yield cls, _title(name), ok


def _title(name: str) -> str:
    """Method/test name without data-row arguments: Add(a: 1, b: 2) → Add, test_x[1] → test_x."""
    name = name.rsplit(".", 1)[-1] if "(" not in name else name.split("(")[0].rsplit(".", 1)[-1]
    return re.sub(r"\[.*\]$", "", name).strip()


def _file_for(cls: str, files: list[str]) -> str:
    """Map a class name (com.acme.CartTest / Shop.Tests.CartTests / tests.test_cart) to its tracked file,
    so the ratchet can look the test up in the baseline version of that file."""
    if not cls:
        return "?"
    norm = cls.replace("\\", "/")
    if norm in files:
        return norm
    for cand in (norm.replace(".", "/"), norm.split(".")[-1].split("+")[0].split("$")[0]):
        hits = [f for f in files if Path(f).stem == Path(cand).name or f.rsplit(".", 1)[0].endswith(cand)]
        if hits:
            return sorted(hits, key=len)[0]
    return norm
