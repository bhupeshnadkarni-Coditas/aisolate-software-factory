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
