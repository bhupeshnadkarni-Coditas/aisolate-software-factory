"""TYPE CHECK GATE — the code must still compile, not just pass its tests (L48). Zero tokens.

Thursday: three greenfield projects passed their tests but had 1, 5 and 19 TypeScript errors — invented Sunset
components (List, TextField), variants that don't exist ("error" instead of "destructive"), forbidden props
(asChild). Vitest compiles file by file without type-checking, so the app showed a BLANK page while the factory
called it "last green". The type checker catches every one of these in seconds.

How it is used:
- at the baseline: errors that already exist are recorded and never blamed on the factory;
- after each coding attempt (after the import check, before the tests): only NEW errors reject the attempt,
  and the exact lines go back to the coder as feedback;
- errors inside protected files (the Tester's acceptance tests, which may import code not written yet) are
  ignored — the coder cannot edit those files.

Config: target.check_cmd (e.g. "npx --no-install tsc --noEmit -p .") — or auto: a tsconfig.json + an
installed typescript. Turn off with gates.type_check: false.
"""
from __future__ import annotations

import re
from pathlib import Path

from .shell import run

TS_ERR = re.compile(r"^(?P<file>[^\s(][^(]*?)\((?P<line>\d+),(?P<col>\d+)\): error (?P<code>TS\d+): (?P<msg>.*)$", re.M)


def check_cmd(cfg: dict, repo: Path) -> str:
    if not (cfg.get("gates") or {}).get("type_check", True):
        return ""
    cmd = (cfg.get("target") or {}).get("check_cmd", None)
    if cmd is not None:
        return cmd   # "" = explicitly off for this target
    if (repo / "tsconfig.json").exists() and (repo / "node_modules" / "typescript").exists():
        return "npx --no-install tsc --noEmit -p ."
    return ""


def errors(repo: Path, cmd: str, timeout: int = 300) -> tuple[bool, list[str], str]:
    """(ran_ok, ["path: TS2305: message", …], raw output). ran_ok False = the checker itself could not run."""
    r = run(cmd, repo, timeout)
    found = [f"{_file(m['file'])}: {m['code']}: {m['msg'].strip()}" for m in TS_ERR.finditer(r.output)]
    if r.ok or found:
        return True, list(dict.fromkeys(found)), r.output
    return False, [], r.output


def _file(raw: str) -> str:
    """The path in a tsc error line. `pnpm -r` prefixes every line with the package and script
    ("apps/api typecheck: test/x.ts(1,2)"); 12 Dec: that prefix hid the Tester's protected file from the gate."""
    return raw.split(": ")[-1].split("$ ")[-1].strip().replace(chr(92), "/")


def new_errors(current: list[str], baseline: set[str], protected: list[str]) -> list[str]:
    """Errors the coder is blamed for: new since the baseline and not inside a protected file. tsc in a
    workspace package reports paths relative to that package (test/x.ts) while protected paths are relative
    to the repo (apps/api/test/x.ts): match on the tail (12 Dec: every attempt was rejected for the
    Tester's own type errors)."""
    prot = {p.replace("\\", "/") for p in protected or []}

    def protected_file(path: str) -> bool:
        path = path.replace("\\", "/").lstrip("./")
        return path in prot or any(p.endswith("/" + path) for p in prot)
    return [e for e in current if e not in baseline and not protected_file(e.split(": ", 1)[0])]


def with_lines(raw: str, keep: list[str], limit: int = 12) -> list[str]:
    """The kept errors with their line/column, for precise feedback to the coder."""
    want, out = set(keep), []
    for m in TS_ERR.finditer(raw):
        key = f"{m['file'].strip().replace(chr(92), '/')}: {m['code']}: {m['msg'].strip()}"
        if key in want:
            out.append(f"{m['file'].strip()}({m['line']},{m['col']}): {m['code']}: {m['msg'].strip()}"[:300])
        if len(out) >= limit:
            break
    return out
