"""Shared plumbing for workers that are separate programs (Aider, mini-swe-agent).

They make their own model calls, so the foreman lends them an endpoint from the gateway
(respecting fallback order and the circuit breaker) and folds their token usage back into
the meter. If an endpoint fails, the next one is tried — same rules as every other AI call.
"""
from __future__ import annotations

import os

import subprocess
from pathlib import Path

from ..config import ROOT
from .base import Worker, WorkResult

# Files workers leave behind that must never be committed into the target repo.
WORKER_LITTER = [".aider*", "trajectory*.json", "reproduce*.py",
                 # caches created by running tests — never part of a change
                 "__pycache__/", "*.pyc", ".pytest_cache/", ".coverage", ".mypy_cache/", ".ruff_cache/", "*.egg-info/",
                 "*.tsbuildinfo", ".turbo/", ".vite/", "dist/", ".env", ".env.local",
                 "node_modules/", ".next/", "coverage/", "playwright-report/", "test-results/", ".factory-results/",
                 # build caches written by the UI check's build (never part of a change) (L30)
                 "*.tsbuildinfo", ".vite/", ".eslintcache"]


# Workers run with "yes to everything"; Aider then OPENS BROWSER TABS for help pages (token limits, rate
# limits). This "browser" does nothing and reports success, so Python never falls back to a real one.
NO_BROWSER = {"BROWSER": "cmd /c exit 0" if os.name == "nt" else "true"}


def hide_litter(repo: Path, extra: list[str] | None = None) -> None:
    """Add worker scratch files (+ the stack pack's build outputs) to the repo's LOCAL ignore list
    (.git/info/exclude, never committed)."""
    excl = repo / ".git" / "info" / "exclude"
    excl.parent.mkdir(parents=True, exist_ok=True)
    have = excl.read_text(encoding="utf-8").splitlines() if excl.exists() else []
    missing = [p for p in WORKER_LITTER + list(extra or []) if p not in have]
    if missing:
        with excl.open("a", encoding="utf-8") as f:
            f.write("\n".join(["", *missing]) + "\n")


def changed_files(repo: Path) -> list[str]:
    out = subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True).stdout
    return [line[3:].strip().strip('"') for line in out.splitlines() if line.strip()]


class ExternalWorker(Worker):
    name = "external"

    def __init__(self, cfg: dict, gateway, repo: Path):
        self.cfg, self.gw, self.repo = cfg, gateway, repo
        self.opts = cfg.get("workers", {}).get(self.name, {})
        self.rules = (ROOT / "prompts" / "coder.md").read_text(encoding="utf-8")
        hide_litter(repo)

    def task_text(self, task: str, feedback: str) -> str:
        text = f"{task}"
        if feedback:
            text += f"\n\nYour previous attempt FAILED. Test output:\n```\n{feedback}\n```\nFix the cause."
        return text

    def run(self, task: str, feedback: str = "", focus: list[str] | None = None) -> WorkResult:
        notes = []
        for provider, base_url, key, model in list(self.gw.endpoints("coder", self.room_needed(task, feedback, focus or []))):
            res = self.invoke(self.task_text(task, feedback), provider, base_url, key, model, focus or [])
            self.gw.record_external("coder", provider, model, res.get("prompt_tokens", 0),
                                    res.get("completion_tokens", 0), res.get("calls", 0),
                                    res.get("seconds", 0), self.name)
            files = changed_files(self.repo)
            if files:
                return WorkResult(files, res.get("note", ""))
            notes.append(f"{provider}/{model}: {res.get('note', '')[:300]}")
            if res.get("endpoint_failed"):
                self.gw.mark_down(provider, res.get("note", ""), model)
                continue
            break  # model answered but made no edits — a retry with feedback is the foreman's call
        return WorkResult([], " | ".join(notes) or "no healthy endpoint")

    def room_needed(self, task: str, feedback: str, focus: list[str]) -> int:
        """Tokens this worker may send within one minute. Lever off: the old flat 8,000."""
        from ..config import lever
        if not lever(self.cfg, "endpoint_room"):
            return 8000
        chars = len(task) + len(feedback) + len(self.rules)
        chars += sum((self.repo / f).stat().st_size for f in focus if (self.repo / f).is_file())
        one_call = chars // 3 + int(self.opts.get("map_tokens", 0)) + 2000   # + the tool's own system prompt
        return 2 * one_call   # Aider often makes a 2nd call (malformed-edit / lint reflection) in the same minute

    def invoke(self, task, provider, base_url, key, model, focus) -> dict:  # pragma: no cover
        raise NotImplementedError
