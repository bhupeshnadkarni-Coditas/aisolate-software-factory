"""Built-in worker: show the model the code, get back COMPLETE files, write them.

Simplest possible edit format — no diffs to mis-apply, no tool calls to mis-format —
so it's the most forgiving choice for weaker open models. Cost: it re-sends whole files,
so it suits small/medium files. Kept as the permanent fallback worker.
"""
from __future__ import annotations

import re
from pathlib import Path

from ..config import ROOT
from ..gitops import tracked_files
from .base import Worker, WorkResult

TEXT_EXT = {".py", ".js", ".ts", ".tsx", ".jsx", ".java", ".go", ".rb", ".rs", ".cs", ".php",
            ".md", ".toml", ".json", ".yaml", ".yml", ".cfg", ".ini", ".html", ".css", ".sql", ".txt"}
# Tolerant parser: header must be on ONE line; trailing " ===" and code fences are optional
# (weaker models drift from the exact format — bake-off crash on TinyDB).
LOCKFILES = {"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "uv.lock", "Cargo.lock"}
NO_TOOLS = ("\n\nYou have NO tools: you cannot read files, run commands or call functions. Everything you need "
            "is in this message. Do not explore or plan out loud — reply directly in the required format.")
REASK = ("You cannot use tools or read files — the code is already in my message above. Reply NOW with only the "
         "complete files, each wrapped in === FILE: path === … === END FILE ===. No other text.")
FILE_RE = re.compile(r"^=== FILE: ([^\n=]+?)\s*(?:===)?[ \t]*\n(?:```[\w-]*\n)?(.*?)\n?(?:```\s*\n)?=== END FILE ===", re.S | re.M)
FORMAT = """
OUTPUT FORMAT — reply with the COMPLETE new content of every file you create or change,
each wrapped exactly like this (no diffs, no "..." placeholders, no other commentary):

=== FILE: relative/path/to/file.py ===
<entire file content>
=== END FILE ==="""


class WholeFileWorker(Worker):
    def __init__(self, cfg: dict, gateway, repo: Path):
        opts = cfg.get("workers", {}).get("wholefile", {})
        self.gw, self.repo, self.budget = gateway, repo, opts.get("context_chars", 60_000)
        self.max_tokens = int((cfg.get("budgets") or {}).get("coder_max_tokens", 32000))   # reasoning models think inside it
        self.system = (ROOT / "prompts" / "coder.md").read_text(encoding="utf-8") + FORMAT

    def _context(self, focus: list[str] | None) -> str:
        """Pack source files into the prompt, focus files first, until the budget is used."""
        files = [f for f in tracked_files(self.repo) if Path(f).suffix in TEXT_EXT and Path(f).name not in LOCKFILES]
        if focus:
            files = [f for f in focus if f in files] + [f for f in files if f not in focus]
        parts, used = [], 0
        for f in files:
            text = (self.repo / f).read_text(encoding="utf-8", errors="replace")
            if used + len(text) > self.budget:
                parts.append(f"(omitted for length: {f})")
                continue
            parts.append(f"=== FILE: {f} ===\n{text}\n=== END FILE ===")
            used += len(text)
        return "\n\n".join(parts)

    def run(self, task: str, feedback: str = "", focus: list[str] | None = None) -> WorkResult:
        user = f"# Feature request\n{task}\n\n# Current codebase\n{self._context(focus)}"
        if feedback:
            user += f"\n\n# Your previous attempt FAILED. Test output:\n```\n{feedback}\n```"
        msgs = [{"role": "system", "content": self.system + NO_TOOLS}, {"role": "user", "content": user}]
        cap = self.max_tokens
        reply = re.sub(r"<think>.*?</think>", "", self.gw.chat("coder", msgs, max_tokens=cap), flags=re.S)
        if not FILE_RE.search(reply):   # agent-trained models try to "explore" with tool calls (L33): re-ask once
            reply = re.sub(r"<think>.*?</think>", "", self.gw.chat("coder", msgs + [
                {"role": "assistant", "content": reply[:2000]}, {"role": "user", "content": REASK}],
                max_tokens=cap), flags=re.S)
        changed = []
        for path, body in FILE_RE.findall(reply):
            path = path.strip().strip("`")
            try:
                target = (self.repo / path).resolve()
                if self.repo.resolve() not in target.parents:  # never write outside the repo
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(body.rstrip() + "\n", encoding="utf-8")
                changed.append(path)
            except OSError:  # garbled path from the model — skip it, never crash the factory
                continue
        return WorkResult(changed, "" if changed else f"no files parsed from reply: {reply[:300]!r}")
