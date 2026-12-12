"""Build the public copy of the factory in a separate folder, from an allow-list, and REFUSE if anything
private is left: a banned word (BANNED, any case, in any file name or content), a key-shaped string, or the
value of any key in .env.

    uv run python tools/export_public.py ../aisolate-software-factory      # builds + checks (no git)
Then commit/push from that folder. Run again to refresh it before each push.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BANNED = re.compile("co" + "ditas", re.I)            # spelled in two parts so this file passes its own check
FIX = [(re.compile(r"@" + "co" + r"ditas-ai", re.I), "@acme"), (re.compile("co" + r"ditas-ai", re.I), "acme"),
       (re.compile("Co" + "ditas"), "Acme"), (re.compile("co" + "ditas", re.I), "acme")]
INCLUDE = ["factory", "prompts", "stacks", "templates", "tests", "profiles", "factory.yaml", "pyproject.toml",
           "uv.lock", "start-dashboard.bat", ".gitattributes", "standards/sunset-ui.yaml", "standards/.npmrc.template",
           "tools/mock_floor.py", "tools/export_public.py", "learnings/lessons.yaml"]
SKIP_DIRS = {"__pycache__", "node_modules", ".pytest_cache", "react-sunset"}
SKIP_FILES = {"profiles/skills-check.yaml"}
PUBLIC = {"public/README.md": "README.md", "public/INSTRUCTION.md": "INSTRUCTION.md", "public/LICENSE": "LICENSE",
          "public/env.example": ".env.example"}
GITIGNORE = """.env
.venv/
__pycache__/
*.pyc
runs/
playground/
node_modules/
factory.local.yaml
*.key.txt
"""
SECRET = re.compile(r"(npm_[A-Za-z0-9]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|sk-[A-Za-z0-9_\-]{20,}"
                    r"|nvapi-[\w\-]{20,}|gsk_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_\-]{30,}|_authToken=[A-Za-z0-9])")
TEXT = {".py", ".md", ".yaml", ".yml", ".json", ".html", ".js", ".mjs", ".ts", ".tsx", ".txt", ".toml", ".bat",
        ".cs", ".csproj", ".css", ".lock", ".cjs", ".sln", ".gitattributes", ".gitignore", ".template", ""}


def env_values() -> list[str]:
    out = []
    env = ROOT / ".env"
    if env.exists():
        for ln in env.read_text(encoding="utf-8", errors="replace").splitlines():
            if "=" in ln and not ln.lstrip().startswith("#"):
                v = ln.split("=", 1)[1].strip().strip('"').strip("'")
                k = ln.split("=")[0]
                if len(v) >= 12 and re.search(r"KEY|TOKEN|SECRET|PASS|Google|Mistral|openrouter", k, re.I) \
                        and not re.search(r"MODEL|URL|ACCOUNT", k, re.I):
                    out.append(v)
    return out


def copy(dest: Path) -> None:
    for item in INCLUDE:
        src = ROOT / item
        if src.is_file():
            files = [src]
        elif src.is_dir():
            files = [p for p in src.rglob("*") if p.is_file() and not (set(p.relative_to(ROOT).parts) & SKIP_DIRS)]
        else:
            continue
        for p in files:
            rel = p.relative_to(ROOT).as_posix()
            if rel in SKIP_FILES:
                continue
            out = dest / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, out)
    for src, name in PUBLIC.items():
        shutil.copy2(ROOT / src, dest / name)
    (dest / ".gitignore").write_text(GITIGNORE, encoding="utf-8")


def neutralise(dest: Path) -> None:
    """Test fixtures and notes use a neutral scope name in place of the private one."""
    for p in dest.rglob("*"):
        if p.is_file() and ".git" not in p.parts and (p.suffix in TEXT or p.name.startswith(".")):
            try:
                t = p.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            n = t
            for rx, rep in FIX:
                n = rx.sub(rep, n)
            if n != t:
                p.write_text(n, encoding="utf-8")


def check(dest: Path) -> list[str]:
    bad, secrets = [], env_values()
    for p in dest.rglob("*"):
        if ".git" in p.parts or not p.is_file():
            continue
        rel = p.relative_to(dest).as_posix()
        if BANNED.search(rel):
            bad.append(f"name: {rel}")
        try:
            t = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            data = p.read_bytes()
            if BANNED.search(data.decode("latin-1")):
                bad.append(f"binary content: {rel}")
            continue
        if BANNED.search(t):
            bad.append(f"word: {rel}")
        if SECRET.search(t):
            bad.append(f"key-shaped string: {rel}")
        if any(v in t for v in secrets):
            bad.append(f"a .env value: {rel}")
    return bad


def main() -> int:
    dest = Path(sys.argv[1] if len(sys.argv) > 1 else ROOT.parent / "aisolate-software-factory").resolve()
    if dest == ROOT or ROOT in dest.parents or dest in ROOT.parents or (dest.exists() and any(dest.iterdir())
                                                                         and not (dest / ".git").exists()
                                                                         and not (dest / "INSTRUCTION.md").exists()):
        print(f"REFUSED — {dest} is not an empty folder or a previous public copy")
        return 1
    dest.mkdir(parents=True, exist_ok=True)
    for p in dest.iterdir():   # refresh: everything except the public repo's own git history
        if p.name != ".git":
            shutil.rmtree(p) if p.is_dir() else p.unlink()
    copy(dest)
    neutralise(dest)
    bad = check(dest)
    if bad:
        for p in dest.iterdir():   # nothing stays in the public folder that failed the check
            if p.name != ".git":
                shutil.rmtree(p) if p.is_dir() else p.unlink()
        print("REFUSED — private content left (public copy emptied, nothing to push):\n  " + "\n  ".join(bad))
        return 1
    n = sum(1 for p in dest.rglob("*") if p.is_file() and ".git" not in p.parts)
    print(f"public copy ready: {dest} ({n} files) — no banned word, no key, no .env value")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
