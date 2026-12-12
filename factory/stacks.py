"""STACK PACKS — everything language-specific, as config (stacks/*.yaml). Adding a language = adding a file.

A pack says how to recognise a repo (detect), how to run its tests and where the machine-readable
report lands (test_cmd, report), how its test files are named (test_hint, acceptance), and how to list
its public API for the codebase brief (signature). Python and JavaScript/TypeScript keep their built-in,
proven handling; packs add .NET, Java, Go… and can override anything.

Precedence for the test command: target.test_cmd (profile) > stack pack > built-in detection.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


@dataclass
class Stack:
    name: str
    detect: list[str]
    test_cmd: str = ""
    report: dict = field(default_factory=dict)      # {format: junit|trx, path: glob relative to repo}
    test_hint: str = ""                             # regex: which files are tests
    acceptance: dict = field(default_factory=dict)  # {visible: stem, heldout: stem}
    signature: str = ""                             # regex: public API lines
    extensions: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)  # executables doctor checks for
    notes: str = ""                                 # one line for the coder/tester (e.g. class name = file name)
    litter: list[str] = field(default_factory=list)  # build outputs never counted as changes (bin/, target/…)


def load_stacks(cfg: dict) -> list[Stack]:
    out = []
    for f in cfg.get("stacks") or sorted((ROOT / "stacks").glob("*.yaml")):
        p = ROOT / f if not Path(f).is_absolute() else Path(f)
        d = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        out.append(Stack(**{k: v for k, v in d.items() if k in Stack.__dataclass_fields__}))
    return out


def detect_stack(cfg: dict, repo: Path) -> Stack | None:
    """First pack whose detect globs match the repo (top level or one folder down). A profile can force one
    with target.stack: <name>."""
    stacks = load_stacks(cfg)
    forced = (cfg.get("target") or {}).get("stack")
    if forced:
        return next((s for s in stacks if s.name == forced), None)
    for s in stacks:
        for pat in s.detect:
            if any(repo.glob(pat)) or any(repo.glob(f"*/{pat}")):
                return s
    return None
