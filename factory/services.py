"""SERVICES — start what the tests need (a database, a cache, a queue…) before the baseline, stop it at the end.

Config only, zero tokens:
  services:
    up: docker compose up -d --wait          # run in the target repo
    ready_cmd: ""                            # optional: retried until it exits 0
    ready_timeout_s: 120
    down: docker compose down -v
    env: {DATABASE_URL: postgresql://app:app@localhost:5432/app}   # given to tests and coders
"""
from __future__ import annotations

import time

from .shell import PLAIN_ENV, run, tail


def _registry_tokens(repo) -> list[str]:
    """A project .npmrc may say //host/:_authToken=${VAR}. If VAR is not set, take the token for that host from
    the user's ~/.npmrc so install works. Values never leave the process environment."""
    import os
    import re
    from pathlib import Path
    from .preflight import workspace_dirs
    home = Path.home() / ".npmrc"
    mine = home.read_text(encoding="utf-8", errors="replace") if home.exists() else ""
    done = []
    for d in workspace_dirs(repo):
        f = d / ".npmrc"
        if not f.exists():
            continue
        for host, var in re.findall(r"^//([^/\s]+)/:_authToken=\$\{(\w+)\}", f.read_text(encoding="utf-8", errors="replace"), re.M):
            if os.environ.get(var):
                continue
            m = re.search(rf"^//{re.escape(host)}/:_authToken=(\S+)", mine, re.M)
            if m and not m.group(1).startswith("${"):
                os.environ[var] = PLAIN_ENV[var] = m.group(1)
                done.append(var)
    return done


def up(ctx) -> None:
    svc = ctx.cfg.get("services") or {}
    PLAIN_ENV.update({k: str(v) for k, v in (svc.get("env") or {}).items()})
    made = _env_files(ctx.repo)            # before docker compose and install: both may read .env
    if made:
        ctx.run.event("services", f"created {', '.join(made)} from .env.example")
    toks = _registry_tokens(ctx.repo)
    if toks:
        ctx.run.event("services", f"registry token(s) {', '.join(toks)} taken from ~/.npmrc for this run")
    if not svc.get("up"):
        setup(ctx)
        return
    ctx.run.event("services", f"starting services: {svc['up']}")
    r = run(svc["up"], ctx.repo, timeout=int(svc.get("ready_timeout_s", 120)) + 300)
    if not r.ok:
        raise RuntimeError(f"services did not start ({svc['up']}): {tail(r.output, 8)}"
                           + ("  — is Docker Desktop running?" if "docker" in svc["up"] else ""))
    ctx.services_started = True
    if svc.get("ready_cmd"):
        deadline = time.time() + int(svc.get("ready_timeout_s", 120))
        while not run(svc["ready_cmd"], ctx.repo, timeout=30).ok:
            if time.time() > deadline:
                raise RuntimeError(f"services not ready after {svc.get('ready_timeout_s', 120)}s ({svc['ready_cmd']})")
            time.sleep(3)
    ctx.run.event("services", "services ready")
    setup(ctx)


def _env_files(repo) -> list[str]:
    """.env.example → .env (root and each workspace package) when missing; kept out of commits locally."""
    import shutil
    from .preflight import workspace_dirs
    made = []
    for d in workspace_dirs(repo):
        ex, env = d / ".env.example", d / ".env"
        if ex.exists() and not env.exists():
            shutil.copy(ex, env)
            made.append(env.relative_to(repo).as_posix())
    if made:
        excl = repo / ".git" / "info" / "exclude"
        have = excl.read_text(encoding="utf-8") if excl.exists() else ""
        if ".env" not in have.split():
            excl.parent.mkdir(parents=True, exist_ok=True)
            with excl.open("a", encoding="utf-8") as f:
                f.write("\n.env\n")
    return made


def reseed(ctx) -> None:
    """Re-run the database steps of setup_cmd (not the install), so a browser check starts from the seed data
    and not from whatever the test suite left behind. Never fatal."""
    steps = [s.strip() for s in ((ctx.cfg.get("target") or {}).get("setup_cmd") or "").split("&&") if s.strip()][1:]
    for step in steps:
        r = run(step, ctx.repo, timeout=600)
        if not r.ok:
            ctx.run.event("services", f"reseed step failed (continuing): {step}: {tail(r.output, 2)}")
            return


def setup(ctx) -> None:
    """target.setup_cmd (install, then database setup/seed) after the services are up. Only a failed first
    step (the install) stops the run; a database step that fails is logged and the baseline still runs."""
    cmd = (ctx.cfg.get("target") or {}).get("setup_cmd") or ""
    if not cmd:
        return
    steps = [s.strip() for s in cmd.split("&&") if s.strip()]
    for i, step in enumerate(steps):
        ctx.run.event("services", f"setting up the repo: {step}")
        r = run(step, ctx.repo, timeout=1200)
        if not r.ok:
            if i == 0:
                raise RuntimeError(f"setup failed ({step}): {tail(r.output, 8)}"
                                   + ("  — is the registry token in ~/.npmrc?" if "401" in r.output or "403" in r.output else ""))
            ctx.run.event("services", f"setup step failed, continuing: {step}: {tail(r.output, 3)}")
    ctx.run.event("services", "setup done")


def down(ctx) -> None:
    svc = ctx.cfg.get("services") or {}
    if getattr(ctx, "services_started", False) and svc.get("down"):
        r = run(svc["down"], ctx.repo, timeout=180)
        ctx.run.event("services", f"services stopped ({'ok' if r.ok else 'failed: ' + r.output[-120:]})")
