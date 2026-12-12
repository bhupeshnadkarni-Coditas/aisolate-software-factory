"""AUTODETECT — the job brings the repo; the factory works out how to install, test, type-check and build it.

The factory's configuration is frozen before a problem is known, so nothing repo-specific may need a config
edit. A target value of "auto" (target.test_cmd / check_cmd / build_cmd / lint_cmd / setup_cmd, services.up)
is filled from the repo itself, and `--repo` may be a GitHub URL: the factory clones it (private repos work
with `gh auth login` or a GITHUB_TOKEN) or pulls the latest main if it is already there. Zero tokens.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from .config import ROOT
from .shell import run

COMPOSE = ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml")


def is_url(spec: str) -> bool:
    """https://github.com/o/r, git@github.com:o/r, or o/r (when no such local folder exists)."""
    spec = spec or ""
    if re.match(r"^(https://|git@|ssh://)", spec):
        return True
    return bool(re.match(r"^[\w.-]+/[\w.-]+$", spec)) and not spec.startswith(("playground/", "runs/", "./", "../")) \
        and not (ROOT / spec).exists() and not Path(spec).exists()


def resolve_repo(spec: str) -> Path:
    """A local folder, or a GitHub URL / owner/name: cloned into playground/<name>, or updated if present."""
    if not is_url(spec):
        p = Path(spec)
        return p if p.is_absolute() else (ROOT / p)
    name = re.sub(r"\.git$", "", spec.rstrip("/").split("/")[-1].split(":")[-1])
    dest = ROOT / "playground" / name
    if (dest / ".git").exists():
        run(["git", "fetch", "origin"], dest, timeout=300)
        head = run(["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"], dest).output.strip() or "origin/main"
        run(["git", "checkout", head.split("/", 1)[-1]], dest)
        run(["git", "pull", "--ff-only"], dest, timeout=300)
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    r = run(["gh", "repo", "clone", spec, str(dest)], ROOT, timeout=600)
    if not r.ok:
        url = spec if ("://" in spec or spec.startswith("git@")) else f"https://github.com/{spec}.git"
        r = run(["git", "clone", url, str(dest)], ROOT, timeout=600)
    if not r.ok:
        raise RuntimeError(f"could not clone {spec}: {r.output.strip()[-300:]} — is `gh auth login` done?")
    return dest


def _scripts(repo: Path) -> dict:
    try:
        return json.loads((repo / "package.json").read_text(encoding="utf-8")).get("scripts") or {}
    except (OSError, ValueError):
        return {}


def package_manager(repo: Path) -> str:
    if (repo / "pnpm-lock.yaml").exists() or (repo / "pnpm-workspace.yaml").exists():
        return "pnpm"
    if (repo / "yarn.lock").exists():
        return "yarn"
    return "npm"


def detect(repo: Path) -> dict:
    """Commands for a JavaScript/TypeScript repo, from its own package.json scripts and lock file."""
    if not (repo / "package.json").exists():
        return {}
    pm, s = package_manager(repo), _scripts(repo)
    runs = (lambda name: f"{pm} run {name}")
    each = (lambda name: f"pnpm -r --if-present {name}") if pm == "pnpm" else (lambda name: "")
    first = lambda *names: next((n for n in names if n in s), None)   # noqa: E731
    out = {"test_cmd": f"{pm} test" if "test" in s else each("test") or f"{pm} test"}
    t = first("typecheck", "type-check", "check-types", "types", "tsc")
    out["check_cmd"] = runs(t) if t else each("typecheck")
    out["build_cmd"] = runs("build") if "build" in s else each("build")
    out["lint_cmd"] = runs("lint") if "lint" in s else each("lint")
    install = {"pnpm": "pnpm install --frozen-lockfile", "yarn": "yarn install --frozen-lockfile",
               "npm": "npm ci" if (repo / "package-lock.json").exists() else "npm install"}[pm]
    db = first("db:setup", "db:reset", "setup:db", "reset:db")
    steps = [install]
    if db:
        steps.append(runs(db))
    else:
        mig = first("db:migrate", "db:push", "migrate")
        seed = first("db:seed", "seed")
        steps += [runs(x) for x in (mig, seed) if x]
    out["setup_cmd"] = " && ".join(steps)
    out["services_up"] = "docker compose up -d --wait" if any((repo / c).exists() for c in COMPOSE) else ""
    return out


def apply(cfg: dict, repo: Path) -> list[str]:
    """Fill every "auto" value from the repo. Returns what was decided (for the run log)."""
    found, said = detect(repo), []
    t = cfg.setdefault("target", {})
    for k in ("test_cmd", "check_cmd", "build_cmd", "lint_cmd", "setup_cmd"):
        if str(t.get(k, "")).strip() == "auto":
            t[k] = found.get(k, "")
            said.append(f"{k} = {t[k] or '(none)'}")
    svc = cfg.setdefault("services", {})
    if str(svc.get("up", "")).strip() == "auto":
        svc["up"] = found.get("services_up", "")
        said.append(f"services.up = {svc['up'] or '(none)'}")
    return said
