"""Command line entry point.

  factory doctor                 # health-check every provider/model in factory.yaml
  factory doctor --list-models   # also list what each provider offers
  factory doctor --model NAME [--provider P]   # does this model FIT the factory? (limits, thinking, context)
"""
from __future__ import annotations

import argparse
import re
import time

from .config import load_config, model_for
from .llm import Gateway, extract_json


def first_token_seconds(client, model: str, limit: float = 45) -> float | None:
    """Seconds until a streamed reply starts. Exposes busy free-tier queues that a
    plain 'does it answer' check hides (NVIDIA GLM: fine model, ~127s queue)."""
    t0 = time.time()
    try:
        stream = client.with_options(timeout=limit).chat.completions.create(
            model=model, stream=True, max_tokens=400,
            messages=[{"role": "user", "content": "Write a 30-line Python function with docstring."}])
        for _ in stream:
            return time.time() - t0
    except Exception:
        return None
    return None


def _pipeline_ok() -> tuple[bool, str]:
    """Every name in `pipeline:` is a built-in station or declared under extra_stations (Story 36)."""
    from . import extra_stations
    from .pipeline import STATIONS
    cfg = load_config()
    bad = extra_stations.problems(cfg, set(STATIONS))
    on = [n for n in cfg.get("pipeline") or [] if n in extra_stations.specs(cfg)]
    return (not bad, "; ".join(bad) if bad else f"extra agents on: {', '.join(on) or 'none'}")


def env_checks() -> bool:
    """Everything outside the models that a Saturday run depends on."""
    import os
    import shutil
    import subprocess
    from pathlib import Path

    def sh(cmd: str) -> tuple[bool, str]:
        try:
            p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=60,
                               encoding="utf-8", errors="replace")
            return p.returncode == 0, (p.stdout + p.stderr).strip().splitlines()[-1:] and (p.stdout + p.stderr).strip().splitlines()[-1] or ""
        except Exception as e:
            return False, str(e)

    from .config import ROOT
    checks = [
        ("git installed", lambda: sh("git --version")),
        ("git identity (user.name)", lambda: sh("git config --global user.name")),
        ("node installed", lambda: sh("node --version")),
        ("uv installed", lambda: sh("uv --version")),
        ("GitHub CLI logged in", lambda: sh("gh auth status")),
        ("design-system npm token (Sunset UI)", lambda: sh(f"npm view {os.environ.get('SUNSET_PACKAGE', '')} version") if os.environ.get("SUNSET_PACKAGE") else (True, "not checked (set SUNSET_PACKAGE in .env to check the token)")),
        ("aider installed", lambda: (bool(shutil.which("aider")), shutil.which("aider") or "uv tool install --python 3.12 aider-chat")),
        ("mini-swe-agent installed", lambda: ("mini-swe-agent" in sh("uv tool list")[1] or "mini-swe-agent" in
                                              subprocess.run("uv tool list", shell=True, capture_output=True, text=True).stdout,
                                              "uv tool install --python 3.12 mini-swe-agent")),
        ("UI harness deps (factory/ui/node_modules)", lambda: ((ROOT / "factory/ui/node_modules/playwright").exists(), "cd factory/ui && npm install")),
        ("pipeline + extra stations (factory.yaml)", lambda: _pipeline_ok()),
        ("Playwright Chromium", lambda: (any((Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright").glob("chromium*")),
                                         "npx playwright install chromium")),
    ]
    optional = [  # only needed when the problem uses that stack / a database — reported, never a FAIL
        (".NET SDK (C# stack)", lambda: sh("dotnet --version")),
        ("Java JDK (Maven/Gradle stacks)", lambda: sh("java -version")),
        ("Go (go stack)", lambda: sh("go version")),
        ("Docker engine running (services: databases)", lambda: sh("docker info --format {{.ServerVersion}}")),
    ]
    all_ok = True
    print("== environment")
    for name, fn in checks:
        ok, detail = fn()
        all_ok &= ok
        print(f"   {'PASS' if ok else 'FAIL'}  {name:42s} {'' if ok else '→ ' + str(detail)[:90]}")
    print("== optional (stack-specific)")
    for name, fn in optional:
        ok, detail = fn()
        print(f"   {'PASS' if ok else 'n/a '}  {name:42s} {str(detail)[:60] if ok else '(not available)'}")
    return all_ok


def doctor(list_models: bool) -> int:
    env_ok = env_checks()
    cfg = load_config()
    ok_any = False
    for p in cfg["providers"]:
        shown = re.sub(r"/accounts/[^/]+/", "/accounts/<account-id>/", p["base_url"])   # never print account ids
        print(f"\n== provider: {p['name']}  ({shown})")
        if not p["api_key"]:
            print(f"   SKIP — env var {p['api_key_env']} not set (add it to .env)")
            continue
        # Isolate this provider so we test IT, not the fallback chain.
        solo = {**cfg, "providers": [p], "budgets": {**cfg["budgets"], "llm_retries": 0}}
        gw = Gateway(solo)
        clients = gw.clients[p["name"]]
        print(f"   keys configured: {len(clients)}")
        for i, c in enumerate(clients, 1):  # is every key alive?
            try:
                n = len(c.models.list().data)
                print(f"   key#{i}: OK ({n} models visible)")
            except Exception as e:
                if "405" in str(e) or "404" in str(e):   # some providers (Cloudflare) have no model listing
                    print(f"   key#{i}: listing not offered by this provider — checked by a test call below")
                else:
                    print(f"   key#{i}: FAIL {str(e)[:100]}")
        if list_models:
            try:
                ids = sorted(m.id for m in clients[0].models.list().data)
                if len(ids) > 150:  # OpenRouter lists hundreds — show open coding families only
                    ids = [i for i in ids if any(k in i for k in
                           ("qwen", "deepseek", "glm", "kimi", "llama", "gpt-oss", "mistral", "devstral"))]
                print(f"   models ({len(ids)}):")
                for i in ids:
                    print(f"     - {i}")
            except Exception as e:
                print(f"   could not list models: {e}")
        tested = set()
        for role in cfg["roles"]:
            model = model_for(cfg, role, p["name"])
            if not model or model in tested:
                continue
            tested.add(model)
            t0 = time.time()
            try:
                out = gw.chat_json(role, [{"role": "user", "content":
                    'Return ONLY this JSON with the sum filled in: {"answer": <17+25>}'}])
                good = out.get("answer") == 42
                ok_any |= good
                ttft = first_token_seconds(clients[0], model)
                warn = "  ⚠ slow queue" if ttft is None or ttft > 20 else ""
                print(f"   {'PASS' if good else 'WEIRD'}  {model:45s} {time.time() - t0:5.1f}s  "
                      f"first-token={'timeout' if ttft is None else f'{ttft:.1f}s'}{warn}  json={out}")
            except Exception as e:
                detail = " | ".join(ln.strip() for ln in str(e).splitlines()[1:3])
                print(f"   FAIL  {model:45s} {str(e).splitlines()[0][:60]} {detail[:160]}")
        print(f"   tokens used: {gw.totals}")
    print("\nRESULT:", "at least one provider works ✅" if ok_any else "no working provider ❌",
          "· environment", "ready ✅" if env_ok else "has failures ❌ (see FAIL lines)")
    return 0 if ok_any and env_ok else 1


def main() -> None:
    import sys
    for stream in (sys.stdout, sys.stderr):   # Windows consoles / pipes default to cp1252: ✅ → crash
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(prog="factory")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("doctor", help="check providers and models")
    d.add_argument("--list-models", action="store_true")
    d.add_argument("--model", help="probe one model: limits, thinking overhead, context, latency vs the run's needs")
    d.add_argument("--provider", help="with --model: only this provider")
    d.add_argument("--profile", help="with --model: layer this profile first (its providers/limits/model_params)")
    r = sub.add_parser("run", help="run the factory on a feature request")
    g = r.add_mutually_exclusive_group(required=False)
    g.add_argument("--request", help="feature request text")
    g.add_argument("--request-file", help="file containing the feature request")
    g.add_argument("--requirements-file", help="requirements DOCUMENT (.md/.txt/.pdf/.docx) → backlog of features")
    r.add_argument("--template", help="project template for a new project (react-sunset | python-lib)")
    r.add_argument("--new-project", help="folder for a NEW project scaffolded from --template")
    r.add_argument("--repo", help="override target.repo from factory.yaml")
    r.add_argument("--worker", help="override worker from factory.yaml (wholefile | aider | miniswe)")
    r.add_argument("--profile", help="YAML file layered over factory.yaml (one per target, e.g. profiles/x.yaml)")
    r.add_argument("--start-feature", type=int, help="backlog restart: skip features before N (after a crash)")
    r.add_argument("--issue", type=int, help="build GitHub issue #N of the target repo as a new story")
    ct = sub.add_parser("control", help="operator levers: pause | resume | stop (stop & deliver) | answer")
    ct.add_argument("action", choices=["pause", "resume", "stop", "answer", "status"])
    ct.add_argument("text", nargs="?", help="the answer (for `answer`)")
    db = sub.add_parser("dashboard", help="live control screen in the browser (zero tokens)")
    db.add_argument("--port", type=int, default=5050)
    db.add_argument("--host", default="127.0.0.1", help="0.0.0.0 to show it on another screen on your network")
    db.add_argument("--profile", help="profile used for budgets and the competition clock")
    db.add_argument("--allow-remote-control", action="store_true", help="let other machines press buttons too")
    ch = sub.add_parser("change", help="hand a client CHANGE to the running factory (applied between tasks)")
    gc = ch.add_mutually_exclusive_group(required=True)
    gc.add_argument("--text", help="the change, as text")
    gc.add_argument("--file", help="file with the change (.md/.txt/.pdf/.docx)")
    pt = sub.add_parser("push-test", help="send a test status to every status.push target")
    pt.add_argument("--profile", help="profile layered over factory.yaml")
    lr = sub.add_parser("learn", help="suggest lessons from the run history (changes nothing)")
    lr.add_argument("--backfill", action="store_true", help="record past runs first")
    args = ap.parse_args()
    if args.cmd == "push-test":
        from .dashboard import _cfg
        from .status_push import send
        cfg = _cfg(args.profile)
        st = cfg.get("status") or {}
        if not st.get("push"):
            print("status.push is empty — nothing to test")
            return
        block = f"# status · team {st.get('team')} · test from the software factory\nstuck on:  nothing (test)"
        for r in send(st["push"], block, {"team": st.get("team"), "test": True}):
            print(" ", r)
        return
    if args.cmd == "control":
        import json

        from . import control
        if args.action in ("pause", "stop"):
            control.set_flag(args.action, True)
        elif args.action == "resume":
            control.set_flag("pause", False)
        elif args.action == "answer":
            q = control._p("question.json")
            if not q.exists():
                print("no question is waiting")
                return
            qid = json.loads(q.read_text(encoding="utf-8"))["id"]
            control._p("answer.json").write_text(json.dumps({"id": qid, "answer": args.text or ""}), encoding="utf-8")
        print({n: control.flag(n) for n in ("pause", "stop", "question.json")})
        return
    if args.cmd == "dashboard":
        from .dashboard import Handler, serve
        Handler.allow_remote_control = args.allow_remote_control
        serve(args.host, args.port, args.profile)
        return
    if args.cmd == "change":
        import shutil
        import time
        from pathlib import Path

        from .pipeline import INBOX
        INBOX.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        if args.file:
            dest = INBOX / f"{stamp}-{Path(args.file).name}"
            shutil.copy(args.file, dest)
        else:
            dest = INBOX / f"{stamp}-change.md"
            dest.write_text(args.text, encoding="utf-8")
        from .floor import note_intervention
        note_intervention("change", f"operator sent a change: {dest.name}")
        print(f"change queued: {dest}\nThe running factory picks it up before its next task (or at the final check).")
        return
    if args.cmd == "learn":
        from .learn import backfill, suggest
        if args.backfill:
            print(f"backfilled {backfill()} run(s)")
        print("\nSuggested lessons (review, then record in learnings/lessons.yaml):")
        for s in suggest():
            print(f"  - {s}")
        return
    if args.cmd == "doctor":
        if args.model:
            from .config import apply_local, deep_merge, resolve_keys  # NOT load_config: a local import makes it
            # unbound for the whole of main() and breaks `factory run` (12 Dec)
            from .probe import probe
            cfg = load_config()
            if args.profile:
                import yaml
                cfg = resolve_keys(apply_local(deep_merge(cfg, yaml.safe_load(__import__("pathlib").Path(args.profile).read_text(encoding="utf-8")) or {})))
            raise SystemExit(probe(cfg, args.model, args.provider))
        raise SystemExit(doctor(args.list_models))
    if args.cmd == "run":
        if not (args.request or args.request_file or args.requirements_file or args.issue):
            ap.error("run needs --request, --request-file, --requirements-file or --issue")
        from pathlib import Path

        from .pipeline import run_factory
        cfg = load_config()
        if args.profile:
            import yaml

            def merge(a: dict, b: dict) -> dict:
                for k, v in b.items():
                    a[k] = merge(a.get(k, {}), v) if isinstance(v, dict) and isinstance(a.get(k), dict) else v
                return a
            merge(cfg, yaml.safe_load(__import__("pathlib").Path(args.profile).read_text(encoding="utf-8")) or {})
            from .config import apply_local, resolve_keys
            apply_local(cfg)        # dashboard Settings win over the profile
            resolve_keys(cfg)
        from .config import local_overrides
        if local_overrides():
            from .settings import _flat
            print("note: dashboard Settings override factory.yaml/profile (factory.local.yaml): "
                  + ", ".join(f"{k}={v}" for k, v in _flat(local_overrides())), flush=True)
        from . import control
        stale = control.reset()   # levers and queued changes from an earlier run don't apply to this one
        if stale:
            print(f"note: archived {len(stale)} change(s) left in runs/inbox from an earlier run → runs/inbox/stale/")
        if args.start_feature:
            cfg.setdefault("backlog", {})["start_feature"] = args.start_feature
        if args.repo:   # a folder, or a GitHub URL the factory clones itself (private repos: gh auth)
            from .autodetect import is_url, resolve_repo
            cfg["target"]["repo"] = str(resolve_repo(args.repo)) if is_url(args.repo) else args.repo
            if is_url(args.repo):
                print(f"repo {args.repo} → {cfg['target']['repo']}", flush=True)
        if args.worker:
            cfg["worker"], cfg["worker_forced"] = args.worker, True   # operator's choice beats small_task_first
        from . import floor   # Factory Floor: one job = pipeline → heartbeats → done (reporting guide)
        label = args.requirements_file or args.request_file or (args.request or "")[:120] or f"GitHub issue #{args.issue}"
        floor.job_start(str(label), floor.stages_for(cfg), str(cfg["target"]["repo"]))
        reporter = floor.Reporter(cfg).start()
        try:
            code = _run_job(cfg, args)
        except BaseException as e:
            floor.job_end(f"error: {e}", f"factory stopped: {str(e)[:150]}")
            reporter.tick()
            raise
        reporter.tick()   # sends done now if this process holds the reporting lock (else the dashboard does)
        raise SystemExit(code)


def _issue_runs(cfg: dict, only: int | None = None) -> list[str]:
    """Build GitHub issues as new stories, one run each, until none are left. Returns their outcomes."""
    import copy
    from pathlib import Path

    from . import issues
    from .config import ROOT
    from .pipeline import run_factory
    if (cfg.get("delivery") or {}).get("mode", "none") == "none" and only is None:
        return []
    repo = (ROOT / cfg["target"]["repo"]).resolve() if not Path(cfg["target"]["repo"]).is_absolute() \
        else Path(cfg["target"]["repo"])
    out = []
    for _ in range(20):   # a safety cap: never loop forever on a repo that keeps sprouting issues
        todo = [issues.get(repo, only)] if only else issues.new_issues(cfg, repo)
        todo = [i for i in todo if i]
        if not todo:
            break
        for iss in todo:
            issues.mark_seen(repo, iss["number"], iss.get("repo"))
            say = bool((cfg.get("issues") or {}).get("comment", False))   # comments post as the operator's account
            if say:
                issues.comment(repo, iss["number"], "Picked up by the software factory: building it now.", iss.get("repo"))
            c = copy.deepcopy(cfg)
            c["issue"] = iss["number"]
            print(f"\n=== GitHub issue #{iss['number']}: {iss['title']} ===", flush=True)
            run = run_factory(c, issues.request_text(iss))
            o = str(run.state["outcome"] or "")
            if say:
                issues.comment(repo, iss["number"], f"Factory run `{run.id}`: {o}. Details in FACTORY.md and "
                               f"factory-logs/{run.id}/." + (" Closed by the final commit." if o == "success" else ""), iss.get("repo"))
            out.append("success" if o == "success" else "partial")
        if only:
            break
    return out


def _run_job(cfg: dict, args) -> int:
    """One job: a requirements document (backlog of features) or one request. Ends the Factory Floor job."""
    from pathlib import Path

    from . import floor
    from .pipeline import run_factory
    if args.issue:   # one GitHub issue as a new story, then any others that arrived
        res = _issue_runs(cfg, only=args.issue)
        res += _issue_runs(cfg)
        ok = sum(1 for o in res if o == "success")
        floor.job_end("success" if res and ok == len(res) else "partial", f"{ok}/{len(res)} GitHub issue(s) shipped")
        return 0 if res and ok == len(res) else 1
    if True:
        if args.requirements_file:
            from .greenfield import run_backlog
            bdir, rows = run_backlog(cfg, args.requirements_file, args.template, args.new_project)
            print((bdir / "summary.md").read_text(encoding="utf-8"))
            extra = _issue_runs(cfg)   # stories that arrived as GitHub issues while the backlog ran
            ok = sum(1 for r in rows if r["outcome"] == "success") + sum(1 for o in extra if o == "success")
            n = len(rows) + len(extra)
            floor.job_end("success" if rows and ok == n else "partial", f"{ok}/{n} features shipped")
            return 0 if rows and ok == n else 1
        req = args.request or Path(args.request_file).read_text(encoding="utf-8")
        if args.new_project:   # one request on a NEW project: scaffold first (it was silently ignored before, L46)
            from .config import ROOT
            from .greenfield import scaffold
            dest = (ROOT / args.new_project).resolve()
            dest.mkdir(parents=True, exist_ok=True)
            print(f"scaffolding {dest} from template {args.template or 'react-sunset'}", flush=True)
            scaffold(cfg, args.template or "react-sunset", dest)
            cfg["target"]["repo"] = str(dest)
        elif args.template:    # existing repo built from a known template: reuse its commands
            import yaml
            from .greenfield import TEMPLATES, apply_manifest
            apply_manifest(cfg, yaml.safe_load((TEMPLATES / args.template / "template.yaml").read_text(encoding="utf-8")))
        run = run_factory(cfg, req.strip())
        print(f"\nrun folder: {run.dir}\n")
        print(run.status_report())
        o = str(run.state["outcome"] or "")
        first = "success" if o == "success" else ("error" if o.startswith("error") else "partial")
        extra = _issue_runs(cfg) if first != "error" else []   # new stories that arrived as issues
        if extra:
            outs = [first, *extra]
            ok = sum(1 for x in outs if x == "success")
            floor.job_end("success" if ok == len(outs) else "partial",
                          f"{ok}/{len(outs)} stories shipped (the request + {len(extra)} GitHub issue(s)); "
                          f"details in FACTORY.md")
            return 0 if ok == len(outs) else 1
        t = run.state.get("tests") or {}
        floor.job_end("error" if o.startswith("error") else ("success" if o == "success" else "partial"),
                      f"{(run.state.get('summary') or req.strip().splitlines()[0])[:120]} — {o[:60]}, "
                      f"{t.get('passed', 0)}/{t.get('total', 0)} tests passing")
        return 0 if o == "success" else 1


if __name__ == "__main__":
    main()
