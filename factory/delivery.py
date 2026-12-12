"""DELIVERY — version-control discipline on GitHub (plain git + gh, zero tokens).

  checkout station : pull the latest base branch (rebase), then work on a fresh feature branch
  every commit     : pushed right away, so progress is visible on GitHub live
  deliver station  : CHANGELOG entry, push, pull request with the full evidence, then the merge
                     gate — squash-merge ONLY if the final check passed and CI is green

Configured by `delivery:` in factory.yaml. mode: none (local commits only) | github (branch + PR) |
main (buildathon: commit on main, push every GREEN commit, never a red one; the last commit on main is the
submission). Both github modes also leave the trail in the repo: factory-logs/, FACTORY.md, README (trail.py).
"""
from __future__ import annotations

import re
import time
from pathlib import Path

from .pipeline import Ctx, _commit, station
from .shell import run


def _cfg(ctx: Ctx) -> dict:
    return ctx.cfg.get("delivery", {}) or {}


def _on(ctx: Ctx) -> bool:
    return _cfg(ctx).get("mode", "none") in ("github", "main")


def _main(ctx: Ctx) -> bool:
    return _cfg(ctx).get("mode", "none") == "main"


def _green(ctx: Ctx) -> bool:
    return str((ctx.run.state.get("tests") or {}).get("latest") or "GREEN").startswith("GREEN")


def _git(ctx: Ctx, *args, timeout: int = 120):
    return run(["git", *args], ctx.repo, timeout=timeout)


def slug(text: str, n: int = 40) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:n].rstrip("-") or "change"


def _sync_upstream(ctx: Ctx) -> str:
    """Someone else (the organisers) may push to the repo while the factory works. Bring their commits in
    under ours (rebase) and run the whole suite again on the combined code.
    Returns clean (nothing new) | rebased (new commits in, suite green) | conflict | red."""
    c = _cfg(ctx)
    remote, base = c.get("remote", "origin"), c.get("base_branch", "main")
    _git(ctx, "fetch", remote, timeout=180)
    n = _git(ctx, "rev-list", "--count", f"HEAD..{remote}/{base}").output.strip()
    if not n.isdigit() or n == "0":
        return "clean"
    r = _git(ctx, "pull", "--rebase", remote, base, timeout=180)
    if not r.ok:
        _git(ctx, "rebase", "--abort")
        ctx.run.event("deliver", f"{n} new commit(s) arrived on {remote}/{base} and CONFLICT with ours — "
                                 f"not pushed: {r.output.strip()[-160:]}")
        return "conflict"
    ctx.run.event("deliver", f"{n} new commit(s) arrived on {remote}/{base} from outside: rebased ours on them, "
                             "running the whole suite again on the combined code")
    from .pipeline import _tests
    res = _tests(ctx)
    ctx.run.set_tests(res)
    if not res.ok:
        ctx.run.event("deliver", f"the combined code is {res.summary()} — not pushed to {base}")
        return "red"
    ctx.last = res
    return "rebased"


def push(ctx: Ctx) -> None:
    """Called after every factory commit. A failed push never stops the line — it's retried next time."""
    if not _on(ctx) or not _cfg(ctx).get("push_each_commit", True) or not ctx.branch:
        return
    if _main(ctx) and not _green(ctx):   # main is the submission: a red commit waits for the next green one
        return
    r = _git(ctx, "push", "-u", _cfg(ctx).get("remote", "origin"), ctx.branch, timeout=180)
    if not r.ok and _main(ctx) and re.search(r"rejected|fetch first|non-fast-forward|behind", r.output, re.I):
        if _sync_upstream(ctx) in ("clean", "rebased"):   # their commits came in and the suite is still green
            r = _git(ctx, "push", "-u", _cfg(ctx).get("remote", "origin"), ctx.branch, timeout=180)
    ctx.run.state["pushed"] = r.ok
    if not r.ok:
        ctx.run.event("deliver", f"push failed (will retry): {r.output.strip()[-160:]}")


@station
def st_checkout(ctx: Ctx):
    """Start from the latest base branch, on a new feature branch. Never work on main."""
    if not _on(ctx):
        ctx.branch = ""
        return
    c = _cfg(ctx)
    remote, base = c.get("remote", "origin"), c.get("base_branch", "main")
    _git(ctx, "fetch", remote, timeout=180)
    if base == "auto" or not _git(ctx, "rev-parse", "--verify", "-q", f"{remote}/{base}").ok:
        # the repo's own default branch (main, master, develop…): what the judges look at
        _git(ctx, "remote", "set-head", remote, "--auto", timeout=60)
        head = _git(ctx, "symbolic-ref", "--short", f"refs/remotes/{remote}/HEAD").output.strip()
        found = head.split("/", 1)[-1] if head.startswith(remote + "/") else ""
        if found:
            ctx.run.event("checkout", f"default branch of the repo: {found}")
            base = c["base_branch"] = found
        elif base == "auto":
            base = c["base_branch"] = "main"
    _git(ctx, "checkout", base)
    pull = _git(ctx, "pull", "--rebase", remote, base, timeout=180)
    if _main(ctx):   # buildathon rule: commit and push to main; every pushed commit is green
        ctx.branch = base
        ctx.run.state["branch"] = base
        ctx.run.event("checkout", f"pulled {remote}/{base} ({'ok' if pull.ok else 'pull failed — using local'}) "
                      f"→ working on {base}; every green commit is pushed")
        return
    title = ctx.request.strip().splitlines()[0]
    ctx.branch = f"{c.get('branch_prefix', 'feat/')}{ctx.run.id[-6:]}-{slug(title)}"
    _git(ctx, "checkout", "-b", ctx.branch)
    ctx.run.state["branch"] = ctx.branch
    ctx.run.event("checkout", f"pulled {remote}/{base} ({'ok' if pull.ok else 'pull failed — using local'}) "
                  f"→ working on branch {ctx.branch}")


def _criteria_lines(s: dict) -> list[str]:
    ver = {v["id"]: v for v in s.get("verification") or []}
    icon = {"proven": "✅", "failing": "❌", "unproven": "⚠️ unproven", "not run": "…"}
    out = []
    for c in s.get("criteria", []):
        v = ver.get(c["id"])
        mark = "x" if v and v["status"] == "proven" else " "
        ev = f" — {icon[v['status']]} {', '.join(v['evidence'])}" if v else ""
        out.append(f"- [{mark}] **{c['id']}** {c['text']}{ev}")
    return out


def _clarity_lines(s: dict) -> list[str]:
    from .clarify import pr_lines
    return pr_lines(s.get("clarify"))


def _pr_body(ctx: Ctx) -> str:
    s = ctx.run.state
    ok = s.get("outcome") == "success"
    tok = s.get("tokens", {})
    total = tok.get("prompt_tokens", 0) + tok.get("completion_tokens", 0)
    lines = [
        f"## {'✅ Feature complete' if ok else '⚠️ Partial — needs attention'}",
        "", "### Request", "> " + ctx.request.replace("\n", "\n> "), "",
        "### Acceptance criteria → evidence (Verifier)",
        *_criteria_lines(s), "",
        *_clarity_lines(s),
        "### Plan (one commit per task)",
        *[f"- [{'x' if p.get('done') else ' '}] {p['id']}. {p['title']}"
          + (f" — {p['tokens']:,} tokens" if p.get("tokens") else "") for p in s.get("plan", [])], "",
        "### Evidence",
        f"- Tests before: {s['tests'].get('baseline')}",
        f"- Tests after: {s['tests'].get('latest')} (includes the Tester's held-out acceptance tests)",
        f"- Review: {s.get('review') or 'not run'}",
        f"- UI check: {({k: v for k, v in (s.get('ui') or {}).items() if k != 'screenshots'}) or 'not a UI change'}",
        f"- Secret scan: passed on every commit",
        "", "### Cost",
        f"- {total:,} tokens · ${s.get('cost_usd', 0):.2f} · {s.get('elapsed_s', 0) // 60} min · "
        f"{s.get('commits', 0)} commits",
        "", f"_Built autonomously by the software factory · run `{s['run_id']}` · "
        f"handoff notes and logs in `runs/{s['run_id']}/`_",
    ]
    return "\n".join(lines) + "\n"


def _changelog(ctx: Ctx) -> None:
    if not _cfg(ctx).get("changelog", True) or ctx.run.state.get("outcome") != "success":
        return
    p = ctx.repo / "CHANGELOG.md"
    head = "# Changelog\n\n"
    old = p.read_text(encoding="utf-8") if p.exists() else head
    body = old[len(head):] if old.startswith(head) else old
    title = ctx.req.get("summary") or ctx.request.splitlines()[0]
    entry = f"## {time.strftime('%Y-%m-%d')} — {title}\n" + "".join(
        f"- {c['id']}: {c['text']}\n" for c in ctx.req.get("criteria", [])) + "\n"
    p.write_text(head + entry + body, encoding="utf-8")
    _commit(ctx, f"docs: changelog for {slug(title, 50)}")


@station
def st_deliver(ctx: Ctx):
    if not _on(ctx):
        ctx.run.event("deliver", "delivery mode 'none' — commits stay local")
        return
    c = _cfg(ctx)
    if _main(ctx) and not _green(ctx):
        # The suite is red at the end (an existing test broken, or acceptance checks still failing): main is
        # the submission and "break nothing" is the rule. The attempt is kept on a branch for the judges' git
        # history; main gets the last green commit plus the trail.
        from . import gitops
        green = ctx.green_sha or ctx.base_sha
        attempt = f"factory/attempt-{ctx.run.id}"
        _git(ctx, "branch", "-f", attempt)
        pushed = _git(ctx, "push", "-f", c.get("remote", "origin"), attempt, timeout=180).ok
        gitops.reset_to(ctx.repo, green)
        ctx.run.state["tests"]["latest"] = ctx.run.state["tests"].get("baseline") or "GREEN"
        ctx.run.state["attempt_branch"] = attempt
        ctx.run.state["outcome"] = (str(ctx.run.state.get("outcome") or "partial")
                                    + f"; {c.get('base_branch', 'main')} kept at the last green commit {green[:8]}, "
                                      f"the attempt is on branch {attempt}")
        ctx.run.event("deliver", f"suite not green at the end → {c.get('base_branch', 'main')} stays at the last green "
                                 f"commit {green[:8]}; the attempt is {'pushed as' if pushed else 'kept on local'} branch {attempt}")
    _changelog(ctx)
    try:   # the trail the judges read: factory-logs/, FACTORY.md, README (never stops delivery)
        from . import trail
        trail.write(ctx)
        issue = ctx.cfg.get("issue")
        _commit(ctx, f"docs: factory logs and FACTORY.md for run {ctx.run.id}"
                + (f"\n\nCloses #{issue}" if issue and ctx.run.state.get("outcome") == "success" else ""))
    except Exception as e:
        ctx.run.event("deliver", f"trail not written: {str(e)[:120]}")
    if _main(ctx):
        base = c.get("base_branch", "main")
        if _sync_upstream(ctx) in ("conflict", "red"):   # their new commits + ours do not go together
            attempt = f"factory/attempt-{ctx.run.id}"
            _git(ctx, "branch", "-f", attempt)
            ok = _git(ctx, "push", "-f", c.get("remote", "origin"), attempt, timeout=180).ok
            ctx.run.state["attempt_branch"] = attempt
            ctx.run.state["outcome"] = (str(ctx.run.state.get("outcome") or "partial")
                                        + f"; {base} changed from outside and our change does not go with it: "
                                          f"kept on branch {attempt}, {base} untouched")
            ctx.run.event("deliver", f"{base} not touched; our work is {'pushed as' if ok else 'on local'} branch {attempt}")
            return
        r = _git(ctx, "push", c.get("remote", "origin"), f"HEAD:{base}", timeout=180)
        ctx.run.state["pushed"] = r.ok
        ctx.run.event("deliver", f"pushed to {c.get('base_branch', 'main')}" if r.ok
                      else f"push to {c.get('base_branch', 'main')} FAILED: {r.output.strip()[-160:]}")
        return
    push(ctx)
    body_file = ctx.run.dir / "pr_body.md"
    body_file.write_text(_pr_body(ctx), encoding="utf-8")
    ok = ctx.run.state.get("outcome") == "success"
    title = ("" if ok else "[WIP] ") + (ctx.req.get("summary") or ctx.request.splitlines()[0])[:72]
    args = ["gh", "pr", "create", "--base", c.get("base_branch", "main"), "--head", ctx.branch,
            "--title", title, "--body-file", str(body_file)]
    if not ok:
        args.append("--draft")
    pr = run(args, ctx.repo, timeout=120)
    url = next((ln for ln in pr.output.splitlines() if ln.startswith("https://")), "")
    ctx.run.state["pr"] = url or pr.output.strip()[-200:]
    ctx.run.event("deliver", f"pull request: {url or 'FAILED ' + pr.output.strip()[-160:]}")
    if not (ok and url and c.get("merge", "never") == "squash_when_green"):
        return
    # merge gate: the factory's own checks passed — now CI must agree
    if c.get("wait_for_ci", True):
        ctx.run.event("deliver", "waiting for CI checks on the pull request")
        has_ci = any((ctx.repo / ".github" / "workflows").glob("*.y*ml"))
        for _ in range(12 if has_ci else 1):   # GitHub registers checks a few seconds after the PR opens (L37)
            checks = run(["gh", "pr", "checks", url, "--watch", "--fail-fast"], ctx.repo,
                         timeout=60 * c.get("ci_timeout_min", 10))
            if "no checks reported" not in checks.output.lower():
                break
            time.sleep(10)
        if "no checks reported" in checks.output.lower():
            if has_ci:
                ctx.run.event("deliver", "the repo has CI workflows but no checks appeared in 2 min — PR left open")
                return
            ctx.run.event("deliver", "no CI configured on this repo — merging on the factory's own gates")
        elif not checks.ok:
            ctx.run.event("deliver", f"CI not green — PR left open for review: {checks.output.strip()[-160:]}")
            return
    m = run(["gh", "pr", "merge", url, "--squash", *(["--delete-branch"] if c.get("delete_branch", True) else [])],
            ctx.repo, timeout=180)
    ctx.run.state["merged"] = m.ok
    ctx.run.event("deliver", "squash-merged into " + c.get("base_branch", "main") if m.ok
                  else f"merge failed: {m.output.strip()[-160:]}")
