"""Buildathon delivery: work on main, push only green commits, leave the trail (factory-logs/, FACTORY.md, README)
in the repo with secrets scrubbed. Real git against a local bare remote. Offline, zero tokens."""
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

from factory import delivery, trail


def git(cwd, *a):
    return subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


class Run:
    def __init__(self, d: Path):
        self.id, self.dir, self.events = "20261212-140501", d, []
        self.state = {"run_id": self.id, "outcome": None, "commits": 0, "started": "2026-12-12 14:05:01",
                      "tests": {"baseline": "GREEN (5 passed, 0 failed)", "latest": "GREEN (5 passed, 0 failed)"},
                      "criteria": [{"id": "AC1", "text": "A voyage can be created"}],
                      "verification": [{"id": "AC1", "status": "proven", "evidence": ["api.test.ts"]}],
                      "elapsed_s": 600}

    def event(self, st, msg):
        self.events.append((st, msg))


def _setup(tmp_path, monkeypatch):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    repo = tmp_path / "repo"
    subprocess.run(["git", "clone", "-q", str(remote), str(repo)], check=True)
    for k, v in (("user.name", "t"), ("user.email", "t@example.com")):
        git(repo, "config", k, v)
    (repo / "README.md").write_text("# App\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "init")
    git(repo, "push", "-q", "origin", "main")
    rd = tmp_path / "rundir"
    (rd / "prompts").mkdir(parents=True)
    monkeypatch.setenv("SOME_API_KEY", "supersecretvalue-1234567890")
    (rd / "events.jsonl").write_text(json.dumps({"ts": "14:06", "station": "rollback", "message": "attempt 1 failed"}) + "\n")
    (rd / "llm_calls.jsonl").write_text(json.dumps({"model": "qwen-coder", "prompt_tokens": 100, "completion_tokens": 20}) + "\n")
    fake_npm = "npm_" + "abcdefghijklmnopqrstuvwxyz12"   # built here so no token-shaped string sits in the file
    (rd / "prompts" / "coder-1.md").write_text("key supersecretvalue-1234567890 and " + fake_npm)
    run = Run(rd)
    ctx = SimpleNamespace(cfg={"delivery": {"mode": "main", "base_branch": "main", "changelog": False}, "target": {}},
                          run=run, repo=repo, request="Add voyages\nwith details", req={"summary": "Add voyages"},
                          branch="")
    return remote, repo, ctx


def test_main_mode_pushes_green_only_and_leaves_the_trail(tmp_path, monkeypatch):
    from factory.pipeline import _commit
    remote, repo, ctx = _setup(tmp_path, monkeypatch)
    delivery.st_checkout(ctx)
    assert ctx.branch == "main"
    (repo / "api.ts").write_text("export const a = 1\n")
    ctx.run.state["tests"]["latest"] = "RED (5 passed, 2 failed)"            # the Tester's red commit
    _commit(ctx, "test: acceptance tests (factory)")
    assert git(repo, "rev-parse", "HEAD") != git(remote, "rev-parse", "main")  # not pushed while red
    ctx.run.state["tests"]["latest"] = "GREEN (7 passed, 0 failed)"
    (repo / "api.ts").write_text("export const a = 2\n")
    sha = _commit(ctx, "feat: voyages (factory task 1/1)")
    assert git(remote, "rev-parse", "main") == sha                           # green → pushed, red one with it
    ctx.run.state["outcome"] = "success"
    delivery.st_deliver(ctx)
    assert git(remote, "rev-parse", "main") == git(repo, "rev-parse", "HEAD")
    logs = repo / "factory-logs" / ctx.run.id
    assert (logs / "events.jsonl").exists() and (logs / "summary.md").exists()
    prompt = (logs / "prompts" / "coder-1.md").read_text()
    assert "supersecretvalue" not in prompt and "npm_abc" not in prompt and "[redacted]" in prompt
    fm = (repo / "FACTORY.md").read_text(encoding="utf-8")
    assert "How the factory works" in fm and "Add voyages" in fm and "AC1" in fm and "attempt 1 failed" in fm
    readme = (repo / "README.md").read_text(encoding="utf-8")
    assert readme.startswith("# App") and readme.count(trail.START) == 1
    trail.update_readme(repo)                                                  # rerun replaces, never duplicates
    assert (repo / "README.md").read_text(encoding="utf-8").count(trail.START) == 1


def test_scrub_catches_tokens_by_shape():
    s = trail.scrub("Authorization: Bearer abcdef123456789 " + "ghp_" + "a" * 36 + " //npm.x/:_auth" + "Token=xyz", [])
    assert "abcdef123456789" not in s and "ghp_" not in s and "xyz" not in s


def test_default_branch_is_detected_when_it_is_not_main(tmp_path, monkeypatch):
    """The judges look at the repo's default branch. base_branch: auto follows it (here: master)."""
    remote = tmp_path / "r.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(remote)], check=True)
    repo = tmp_path / "w"
    subprocess.run(["git", "clone", "-q", str(remote), str(repo)], check=True)
    for k, v in (("user.name", "t"), ("user.email", "t@example.com")):
        git(repo, "config", k, v)
    (repo / "a.txt").write_text("a\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "init")
    git(repo, "push", "-q", "origin", "master")
    run = Run(tmp_path / "rd")
    ctx = SimpleNamespace(cfg={"delivery": {"mode": "main", "base_branch": "auto"}}, run=run, repo=repo,
                          request="x", req={}, branch="")
    delivery.st_checkout(ctx)
    assert ctx.branch == "master" and ctx.cfg["delivery"]["base_branch"] == "master"
    assert any("default branch of the repo: master" in m for _, m in run.events)


def test_existing_tests_are_protected_from_the_coder(tmp_path):
    from factory.gates import scope_problems
    probs = scope_problems.__wrapped__ if hasattr(scope_problems, "__wrapped__") else None
    assert probs is None   # plain function
    # a changed existing test file is a scope problem when it is in the protected list
    import factory.gates as g
    import subprocess as sp
    repo = tmp_path / "p"
    repo.mkdir()
    sp.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "tests").mkdir()
    (repo / "tests" / "old.test.ts").write_text("it('a', () => {})\n")
    sp.run(["git", "add", "-A"], cwd=repo, check=True)
    sp.run(["git", "-c", "user.name=t", "-c", "user.email=t@e.com", "commit", "-qm", "i"], cwd=repo, check=True)
    (repo / "tests" / "old.test.ts").write_text("it('a', () => { expect(1).toBe(1) })\n")
    out = g.scope_problems(repo, ["tests/old.test.ts"], {"target": {}, "gates": {}}, ["tests/old.test.ts"])
    assert any("old.test.ts" in p for p in out)


def test_registry_token_comes_from_the_users_npmrc(tmp_path, monkeypatch):
    from pathlib import Path
    from factory import services
    home = tmp_path / "home"
    home.mkdir()
    (home / ".npmrc").write_text("//npm.example.com/:_auth" + "Token=" + "npm_" + "x" * 30 + "\n")   # split: not key-shaped in source
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "package.json").write_text("{}")
    (repo / ".npmrc").write_text("@acme:registry=https://npm.example.com/\n//npm.example.com/:_auth" + "Token=${ACME_TOKEN}\n")
    monkeypatch.delenv("ACME_TOKEN", raising=False)
    assert services._registry_tokens(repo) == ["ACME_TOKEN"]
    import os
    assert os.environ["ACME_TOKEN"].startswith("npm_")


def test_the_testers_red_commit_is_not_pushed_to_main(tmp_path, monkeypatch):
    """TDD: the Tester's tests fail by design. That commit must wait for the first green commit (rehearsal 4
    pushed it alone: a freeze at that moment would leave main with failing tests, -10 points)."""
    from factory import pipeline
    from factory.shell import TestResult
    remote, repo, ctx = _setup(tmp_path, monkeypatch)
    delivery.st_checkout(ctx)
    before = git(remote, "rev-parse", "main")
    ctx.original = TestResult(True, 5, 0, "")
    ctx.brief = SimpleNamespace(acceptance_paths=lambda: ("t/factory-acceptance.test.ts", "t/factory-heldout.test.ts"))
    ctx.visible_test, ctx.heldout, ctx.protected, ctx.req, ctx.gw, ctx.packs = "", None, [], {"criteria": []}, None, []
    monkeypatch.setattr(pipeline.agents, "tester", lambda *a, **k: ({"t/factory-acceptance.test.ts": "it('x', () => {})\n"}, "ok"))
    monkeypatch.setattr(pipeline, "_preflight_tests", lambda ctx, files: files)
    monkeypatch.setattr(pipeline, "_judge_checks", lambda ctx: "")
    monkeypatch.setattr(pipeline, "_tests", lambda ctx: TestResult(False, 5, 3, ""))
    monkeypatch.setattr(pipeline, "_tester_extra", lambda ctx: "")
    monkeypatch.setattr(pipeline, "_literal_rules", lambda ctx, role: "")
    ctx.run.handoff = lambda *a: None
    ctx.run.set_tests = lambda res, label="latest": ctx.run.state["tests"].__setitem__(label, res.summary())
    pipeline.st_tester(ctx)
    assert git(repo, "rev-parse", "HEAD") != before          # committed locally
    assert git(remote, "rev-parse", "main") == before         # but NOT pushed: tests are red


def test_a_red_result_never_reaches_main_the_attempt_goes_to_a_branch(tmp_path, monkeypatch):
    """Rehearsal 5: the footer change broke an existing test; delivery pushed the red HEAD to main (-10).
    Now main gets the last green commit + the trail, and the attempt is kept on factory/attempt-<run>."""
    from factory.pipeline import _commit
    remote, repo, ctx = _setup(tmp_path, monkeypatch)
    delivery.st_checkout(ctx)
    ctx.base_sha = git(repo, "rev-parse", "HEAD")
    ctx.green_sha = ctx.base_sha
    (repo / "api.ts").write_text("export const a = 2\n")
    sha_green = _commit(ctx, "feat: part one (green)")
    ctx.green_sha = sha_green
    (repo / "api.ts").write_text("export const a = 3 // breaks an existing test\n")
    ctx.run.state["tests"]["latest"] = "RED (22 passed, 1 failed)"
    sha_red = _commit(ctx, "feat: part two (red)")
    assert git(remote, "rev-parse", "main") == sha_green                  # the red commit was not pushed
    ctx.run.state["outcome"] = "partial: final check failing"
    delivery.st_deliver(ctx)
    main = git(remote, "rev-parse", "main")
    assert git(repo, "merge-base", "--is-ancestor", sha_green, main) == ""   # main = green + trail
    assert git(remote, "rev-parse", "factory/attempt-" + ctx.run.id) == sha_red   # the work is kept
    assert "attempt is on branch" in ctx.run.state["outcome"]
    assert (repo / "FACTORY.md").exists() and (repo / "api.ts").read_text() == "export const a = 2\n"


def _upstream_commit(tmp_path, remote, text, path="other.txt"):
    """Someone else pushes to the remote's main (the organisers changing the codebase mid-run)."""
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(remote), str(other)], check=True)
    for k, v in (("user.name", "o"), ("user.email", "o@example.com")):
        git(other, "config", k, v)
    (other / path).write_text(text)
    git(other, "add", "-A")
    git(other, "commit", "-qm", "organisers: change")
    git(other, "push", "-q", "origin", "main")
    return git(other, "rev-parse", "HEAD")


def test_upstream_commits_midrun_are_rebased_in_and_retested_before_pushing(tmp_path, monkeypatch):
    from factory import pipeline
    from factory.pipeline import _commit
    from factory.shell import TestResult
    remote, repo, ctx = _setup(tmp_path, monkeypatch)
    delivery.st_checkout(ctx)
    theirs = _upstream_commit(tmp_path, remote, "theirs\n")
    runs = []
    monkeypatch.setattr(pipeline, "_tests", lambda c: runs.append(1) or TestResult(True, 7, 0, ""))
    ctx.run.set_tests = lambda res, label="latest": ctx.run.state["tests"].__setitem__(label, res.summary())
    (repo / "api.ts").write_text("export const a = 1\n")
    ours = _commit(ctx, "feat: ours")                               # push rejected → rebased → retested → pushed
    main = git(remote, "rev-parse", "main")
    assert runs == [1] and ctx.run.state["pushed"]
    assert git(repo, "merge-base", "--is-ancestor", theirs, main) == ""   # their commit is under ours
    assert (repo / "other.txt").read_text() == "theirs\n" and (repo / "api.ts").exists()
    assert any("from outside" in m for _, m in ctx.run.events)


def test_conflicting_upstream_change_keeps_main_untouched(tmp_path, monkeypatch):
    from factory import pipeline
    from factory.pipeline import _commit
    remote, repo, ctx = _setup(tmp_path, monkeypatch)
    delivery.st_checkout(ctx)
    ctx.base_sha = ctx.green_sha = git(repo, "rev-parse", "HEAD")
    (repo / "README.md").write_text("# App\nours\n")
    _commit(ctx, "feat: ours")                                      # pushed (nothing upstream yet)
    theirs = _upstream_commit(tmp_path, remote, "# App\ntheirs\n", path="README.md")   # they rewrite line 2
    (repo / "README.md").write_text("# App\nours again\n")        # so do we, unpushed → a real conflict
    ctx.run.state["outcome"] = "success"
    _commit(ctx, "feat: more")                                      # rejected, rebase conflicts → not pushed
    delivery.st_deliver(ctx)
    assert git(remote, "rev-parse", "main") == theirs               # main exactly as they left it
    assert git(remote, "rev-parse", "factory/attempt-" + ctx.run.id)   # our work kept on the attempt branch
    assert "does not go with it" in ctx.run.state["outcome"]
    assert git(repo, "status", "--porcelain") == ""                 # no half-done rebase left behind
