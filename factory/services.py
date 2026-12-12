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


def up(ctx) -> None:
    svc = ctx.cfg.get("services") or {}
    PLAIN_ENV.update({k: str(v) for k, v in (svc.get("env") or {}).items()})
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


def setup(ctx) -> None:
    """target.setup_cmd (install dependencies, create and seed the database) after the services are up."""
    cmd = (ctx.cfg.get("target") or {}).get("setup_cmd") or ""
    if not cmd:
        return
    ctx.run.event("services", f"setting up the repo: {cmd}")
    r = run(cmd, ctx.repo, timeout=1200)
    if not r.ok:
        raise RuntimeError(f"setup failed ({cmd}): {tail(r.output, 8)}")
    ctx.run.event("services", "setup done")


def down(ctx) -> None:
    svc = ctx.cfg.get("services") or {}
    if getattr(ctx, "services_started", False) and svc.get("down"):
        r = run(svc["down"], ctx.repo, timeout=180)
        ctx.run.event("services", f"services stopped ({'ok' if r.ok else 'failed: ' + r.output[-120:]})")
