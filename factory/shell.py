"""Run commands (tests, git, linters) with a timeout — plain code, no AI involved."""
from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass
class CmdResult:
    code: int
    output: str

    @property
    def ok(self) -> bool:
        return self.code == 0


# Plain, non-interactive output from every tool (colour codes break result parsing).
PLAIN_ENV = {**os.environ, "CI": "1", "NO_COLOR": "1", "FORCE_COLOR": "0", "PYTHONIOENCODING": "utf-8"}


def run(cmd: str | list[str], cwd: Path, timeout: int = 600) -> CmdResult:
    try:
        p = subprocess.run(cmd, cwd=cwd, shell=isinstance(cmd, str), capture_output=True, env=PLAIN_ENV,
                           text=True, encoding="utf-8", errors="replace", timeout=timeout)
        return CmdResult(p.returncode, (p.stdout or "") + (p.stderr or ""))
    except subprocess.TimeoutExpired:
        return CmdResult(124, f"TIMEOUT after {timeout}s: {cmd}")


# ── tests ───────────────────────────────────────────────────────────────────
@dataclass
class TestResult:
    ok: bool
    passed: int
    failed: int
    output: str
    failing: list | None = None   # ids from a test REPORT file when the stack has one (factory/reports.py)

    def summary(self) -> str:
        return f"{'GREEN' if self.ok else 'RED'} ({self.passed} passed, {self.failed} failed)"


def detect_test_cmd(repo: Path) -> str:
    """Best-effort guess when factory.yaml leaves test_cmd blank."""
    if (repo / "package.json").exists():   # pnpm workspace (pnpm-lock.yaml) → pnpm; else npm
        return "pnpm -r --if-present test" if (repo / "pnpm-lock.yaml").exists() else "npm test --silent"
    pp = repo / "pyproject.toml"
    if pp.exists():  # install the project itself (src/ layouts) with its test extras if declared (L19)
        text = pp.read_text(encoding="utf-8", errors="replace")
        m = re.search(r"(?m)^\s*(?:optional-dependencies\.)?(tests?|testing|dev)\s*=\s*\[", text)
        if "[project]" in text and m:
            return f'uv run --no-project --with-editable ".[{m.group(1)}]" --with pytest python -m pytest -q --continue-on-collection-errors'
        if "[project]" in text:
            return "uv run --no-project --with-editable . --with pytest python -m pytest -q --continue-on-collection-errors"
    if pp.exists() or (repo / "tests").exists() or list(repo.glob("test_*.py")):
        return "uv run --no-project --with pytest python -m pytest -q --continue-on-collection-errors"
    if (repo / "go.mod").exists():
        return "go test ./..."
    if (repo / "pom.xml").exists():
        return "mvn -q test"
    raise RuntimeError("could not detect a test command — set target.test_cmd in factory.yaml")


PNPM_PREFIX = re.compile(r"(?m)^(?:[\w@.\-]+/)*[\w@.\-]+ [\w:.\-]+: (?=\S| )")


def run_tests(cmd: str, repo: Path, timeout: int = 900, report: dict | None = None) -> TestResult:
    """Run the suite. The exit code is the truth for green/red. Counts and failing test ids come from the
    stack's report file (JUnit XML / TRX) when it has one, else from the runner's text output."""
    if report and report.get("path"):
        from . import reports
        reports.clear(repo, report["path"])
    r = run(cmd, repo, timeout)
    # `pnpm -r` / workspaces prefix every line with "<package dir> <script>: " — strip it so test names,
    # FAIL lines and the summary parse the same as a single package's output
    r.output = PNPM_PREFIX.sub("", r.output)
    if report and report.get("path"):
        from . import gitops, reports
        got = reports.parse(repo, report["path"], report.get("format", "junit"), gitops.tracked_files(repo))
        if got:
            passed, failed, failing = got
            return TestResult(r.ok, passed, failed, r.output, failing)
    # Count passes/failures from common runners (pytest, jest, go, mocha…); exit code is the truth.
    # vitest/jest print "Test Files ..." AND "Tests ..." lines — count only the per-test line then.
    tests_lines = "\n".join(re.findall(r"(?m)^\s*Tests:?\s.*$", r.output))
    text = tests_lines or r.output
    passed = sum(int(n) for n in re.findall(r"(\d+) (?:passed|passing)", text))
    failed = sum(int(n) for n in re.findall(r"(\d+) (?:failed|failing|errors?)\b", text))
    if not r.ok and tests_lines and not failed:  # vitest/jest: a test FILE failed to load (L24) — count it
        files = re.search(r"(?m)^\s*Test (?:Files|Suites):?\s.*?(\d+) failed", r.output)
        failed = int(files.group(1)) if files else 0
    if not passed and not failed:  # go test -v
        passed = len(re.findall(r"(?m)^\s*--- PASS: ", r.output))
        failed = len(re.findall(r"(?m)^\s*--- FAIL: ", r.output))
    return TestResult(r.ok, passed, failed, r.output)


def resolve_cmd(cmd: str, repo: Path) -> str:
    """Stack-pack placeholders: {mvnw} / {gradlew} → the repo's wrapper if present, else the global tool."""
    for key, tool in (("mvnw", "mvn"), ("gradlew", "gradle")):
        if "{" + key + "}" in cmd:
            if (repo / key).exists() or (repo / f"{key}.bat").exists() or (repo / f"{key}.cmd").exists():
                use = key if os.name == "nt" else f"./{key}"
            else:
                use = tool
            cmd = cmd.replace("{" + key + "}", use)
    return cmd


def tail(text: str, lines: int = 60) -> str:
    """Trim long test output to what a model needs: the end, where failures are summarised."""
    return "\n".join(text.strip().splitlines()[-lines:])
