"""New stories as GitHub issues: only open issues created after `since`, each once, built as its own run with
"Closes #N". gh is faked. Offline, zero tokens."""
import json
import time
from types import SimpleNamespace

from factory import issues


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def test_new_issues_are_fresh_unseen_and_oldest_first(tmp_path, monkeypatch):
    monkeypatch.setattr(issues, "SEEN", tmp_path / "seen.json")
    now = time.time()
    rows = [{"number": 7, "title": "B", "body": "", "createdAt": _iso(now - 60)},
            {"number": 3, "title": "old", "body": "", "createdAt": _iso(now - 3 * 86400)},
            {"number": 5, "title": "A", "body": "do x", "createdAt": _iso(now - 120)}]
    monkeypatch.setattr(issues, "_gh", lambda repo, *a, **k: (True, json.dumps(rows)))
    monkeypatch.setattr(issues, "remotes", lambda repo: ["me/app"])
    cfg = {"issues": {"since": "00:00"}}
    assert [i["number"] for i in issues.new_issues(cfg, tmp_path)] == [5, 7]   # #3 is from before `since`
    issues.mark_seen(tmp_path, 5, "me/app")
    assert [i["number"] for i in issues.new_issues(cfg, tmp_path)] == [7]
    monkeypatch.setattr(issues, "remotes", lambda repo: ["me/app", "org/app"])      # a fork clone: both repos
    assert [(i["repo"], i["number"]) for i in issues.new_issues(cfg, tmp_path)] == [("me/app", 7), ("org/app", 5), ("org/app", 7)]
    assert issues.new_issues({"issues": {"enabled": False}}, tmp_path) == []
    assert issues.request_text(rows[2]).startswith("New story from GitHub issue #5: A\n\ndo x")


def test_each_issue_becomes_its_own_run_with_closes(tmp_path, monkeypatch):
    from factory import cli, pipeline
    monkeypatch.setattr(issues, "SEEN", tmp_path / "seen.json")
    queue = [[{"number": 9, "title": "Add export", "body": "CSV"}], []]
    monkeypatch.setattr(issues, "new_issues", lambda cfg, repo: queue.pop(0) if queue else [])
    said = []
    monkeypatch.setattr(issues, "comment", lambda repo, n, text, full=None: said.append((n, text)))
    seen_cfg = []

    def fake_run(cfg, req):
        seen_cfg.append((cfg.get("issue"), req))
        return SimpleNamespace(id="r1", state={"outcome": "success"})
    monkeypatch.setattr(pipeline, "run_factory", fake_run)
    out = cli._issue_runs({"delivery": {"mode": "main"}, "target": {"repo": str(tmp_path)}, "issues": {"comment": True}})
    assert out == ["success"] and seen_cfg[0][0] == 9 and "Add export" in seen_cfg[0][1]
    assert said[0][1].startswith("Picked up") and "Closed by the final commit" in said[1][1]
    queue.append([{"number": 10, "title": "Quiet", "body": ""}])
    said.clear()
    cli._issue_runs({"delivery": {"mode": "main"}, "target": {"repo": str(tmp_path)}})
    assert said == []                                                        # comments are off by default
    assert cli._issue_runs({"delivery": {"mode": "none"}, "target": {"repo": str(tmp_path)}}) == []
