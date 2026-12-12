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
    install = {"pnpm": "pnpm install --frozen-lockfile || pnpm install",    # a stale lockfile must not end the run
               "yarn": "yarn install --frozen-lockfile || yarn install",
               "npm": "npm ci || npm install" if (repo / "package-lock.json").exists() else "npm install"}[pm]
    db = first("db:setup", "db:reset", "setup:db", "reset:db")
    steps = [install]
    if db:
        steps.append(runs(db))
    else:
        mig = first("db:migrate", "db:push", "migrate")
        seed = first("db:seed", "seed")
        steps += [runs(x) for x in (mig, seed) if x]
        if not (mig or seed) and pm == "pnpm":   # db scripts inside a workspace package (e.g. apps/api)
            for n, pj, _d in _pkgs(repo):
                sc = pj.get("scripts") or {}
                ps = next((x for x in ("db:setup", "db:reset") if x in sc), None)
                if ps:
                    steps.append(f"pnpm --filter {n} {ps}")
                    break
                found = [x for x in (next((m for m in ("db:migrate", "db:push", "migrate") if m in sc), None),
                                     next((m for m in ("db:seed", "seed") if m in sc), None)) if x]
                if found:
                    steps += [f"pnpm --filter {n} {x}" for x in found]
                    break
    out["setup_cmd"] = " && ".join(steps)
    out["services_up"] = "docker compose up -d --wait" if any((repo / c).exists() for c in COMPOSE) else ""
    out["serve_cmd"], out["serve_url"] = _serve(repo, pm, s)
    out["e2e_cmd"] = _e2e(repo, pm, s)
    return out


def _pkgs(repo: Path) -> list[tuple[str, dict, Path]]:
    from .preflight import workspace_dirs
    out = []
    for d in workspace_dirs(repo)[1:]:
        try:
            pj = json.loads((d / "package.json").read_text(encoding="utf-8"))
            out.append((pj.get("name") or d.name, pj, d))
        except (OSError, ValueError):
            pass
    return out


def _port(d: Path) -> int:
    for f in ("vite.config.ts", "vite.config.mts", "vite.config.js", "vite.config.mjs"):
        p = d / f
        if p.exists():
            m = re.search(r"\bport\s*:\s*(\d{2,5})", p.read_text(encoding="utf-8", errors="replace"))
            return int(m.group(1)) if m else 5173
    return 0


def _serve(repo: Path, pm: str, s: dict) -> tuple[str, str]:
    """How to run the app for the UI check: the repo's `dev` script (web + API), on the Vite port."""
    web = next(((n, pj, d) for n, pj, d in _pkgs(repo) if _port(d)), None)
    port = _port(repo) or (_port(web[2]) if web else 0)
    if not port:
        return "", ""
    if "dev" in s:
        cmd = f"{pm} run dev"
    elif pm == "pnpm" and sum(1 for _, pj, _ in _pkgs(repo) if "dev" in (pj.get("scripts") or {})) > 1:
        cmd = "pnpm -r --parallel --if-present dev"      # the whole app: API and web together
    elif web and "dev" in (web[1].get("scripts") or {}):
        cmd = f"pnpm --filter {web[0]} dev" if pm == "pnpm" else f"{pm} run dev --prefix {web[2].relative_to(repo).as_posix()}"
    else:
        return "", ""
    return cmd, f"http://localhost:{port}"


def _e2e(repo: Path, pm: str, s: dict) -> str:
    """The repo's own browser tests (Playwright), if it has them."""
    for name in ("test:e2e", "e2e", "test:ui", "playwright"):
        if name in s:
            return f"{pm} run {name}"
    for n, pj, d in _pkgs(repo):
        sc = pj.get("scripts") or {}
        for name in ("test:e2e", "e2e"):
            if name in sc:
                return f"pnpm --filter {n} {name}" if pm == "pnpm" else f"{pm} run {name} --prefix {d.relative_to(repo).as_posix()}"
    if any(repo.glob("playwright.config.*")):
        return "npx playwright test --reporter=line"
    return ""


def apply(cfg: dict, repo: Path) -> list[str]:
    """Fill every "auto" value from the repo. Returns what was decided (for the run log)."""
    found, said = detect(repo), []
    t = cfg.setdefault("target", {})
    for k in ("test_cmd", "check_cmd", "build_cmd", "lint_cmd", "setup_cmd", "serve_cmd", "serve_url", "e2e_cmd"):
        if str(t.get(k, "")).strip() == "auto":
            t[k] = found.get(k, "")
            said.append(f"{k} = {t[k] or '(none)'}")
    svc = cfg.setdefault("services", {})
    if str(svc.get("up", "")).strip() == "auto":
        svc["up"] = found.get("services_up", "")
        said.append(f"services.up = {svc['up'] or '(none)'}")
    return said
