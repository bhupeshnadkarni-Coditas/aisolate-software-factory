"""Factory Floor reporting (organisers' guide): pipeline → heartbeats → human_intervention → done, every message
accepted by a stand-in server that checks the guide's rules. Offline, zero tokens."""
import importlib.util
import json
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from factory import floor

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def server():
    spec = importlib.util.spec_from_file_location("mock_floor", ROOT / "tools" / "mock_floor.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    got = []

    class H(m.H):
        def reply(self, code, obj):
            got.append(code)
            super().reply(code, obj)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1], got, m.STATE
    srv.shutdown()


@pytest.fixture
def paths(tmp_path, monkeypatch):
    from factory import control
    runs = tmp_path / "runs"
    ctl = runs / "control"
    monkeypatch.setattr(floor, "RUNS", runs)
    monkeypatch.setattr(control, "CONTROL", ctl)
    return runs, ctl


def _run(runs: Path, name: str, station: str, passed=3, total=4, plan=None):
    d = runs / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "state.json").write_text(json.dumps({"station": station, "tests": {"passed": passed, "total": total},
                                              "plan": plan or [{"id": 1, "done": True}, {"id": 2, "done": False}]}))
    (d / "events.jsonl").write_text(json.dumps({"station": station, "message": "writing the voyage API"}) + "\n")
    (d / "llm_calls.jsonl").write_text("\n".join(json.dumps(c) for c in [
        {"role": "coder", "model": "qwen-coder", "prompt_tokens": 1000, "completion_tokens": 200},
        {"role": "tester", "model": "gpt-oss", "prompt_tokens": 500, "completion_tokens": 100},
        {"role": "coder", "model": "qwen-coder", "prompt_tokens": 10, "completion_tokens": 5},
        {"provider": "x", "event": "circuit open"}]))
    return d


def test_a_whole_job_is_reported_and_every_message_is_accepted(server, paths, monkeypatch):
    port, codes, state = server
    runs, ctl = paths
    monkeypatch.setenv("FLOOR_URL", f"http://127.0.0.1:{port}/v1/events")
    monkeypatch.setenv("FLOOR_TOKEN", "test-token")
    cfg = {"floor": {"url": "${FLOOR_URL}", "token_env": "FLOOR_TOKEN"}, "target": {"repo": "."},
           "pipeline": ["scout", "checkout", "baseline", "analyst", "planner", "tester", "build", "review", "final", "deliver"]}
    rep = floor.Reporter(cfg)
    rep.tick()
    assert state["status"] == "done"                      # no job yet: idle = done (organisers), a job sends working at once
    codes.clear()
    j = floor.job_start("Add the voyage API", floor.stages_for(cfg))
    assert j["stages"][0] == "intake" and "checkout" not in j["stages"]
    rep.tick()                                            # pipeline + first heartbeat
    assert state["stages"] == j["stages"] and state["status"] == "working"
    _run(runs, j["id"], "commit")                         # 'commit' is part of the build stage on the screen
    hb = floor.snapshot(cfg)
    assert hb["stage"] == "build" and hb["tests"] == {"passed": 3, "failed": 1}
    assert hb["progress"] == {"done": 1, "total": 2} and hb["now"].startswith("commit: writing")
    assert hb["usage"]["llm_calls"] == 3
    assert {m["model"]: m["input_tokens"] for m in hb["usage"]["by_model"]} == {"gpt-oss": 500, "qwen-coder": 1010}
    rep.last = 0
    rep.tick()
    assert state["stage"] == "build"
    (ctl / "question.json").write_text(json.dumps({"questions": [{"id": "Q1"}, {"id": "Q2"}]}))
    rep.last = 0
    rep.tick()
    assert state["status"] == "waiting_on_human"
    (ctl / "question.json").unlink()
    floor.note_intervention("answer", "answered 2 question(s)")
    rep.tick()
    assert floor.snapshot(cfg)["human_interventions"] == 1
    floor.job_end("success", "Voyage API shipped, 4/4 tests passing")
    rep.tick()
    assert state["status"] == "done" and state["done_at"]
    assert floor.job()["done_sent"] is True
    n = len(codes)
    rep.last = 0
    rep.tick()                                            # done is sent once; later beats say done, never working
    assert state["done_at"] and state["status"] == "done" and len(codes) == n + 1
    assert set(codes) == {202}, codes                     # every message passed the guide's checks


def test_reporting_never_crashes_and_is_off_without_a_url(paths, monkeypatch):
    monkeypatch.setenv("FLOOR_URL", "http://127.0.0.1:9/v1/events")    # nothing listens there
    cfg = {"floor": {"url": "${FLOOR_URL}"}, "target": {"repo": "."}}
    assert floor.send(cfg, {"type": "heartbeat"}) == 0
    monkeypatch.delenv("FLOOR_URL")
    assert floor.send(cfg, {"type": "heartbeat"}) == 0


def test_crash_is_blocked_not_done_and_a_restart_counts_as_a_person(paths, monkeypatch):
    cfg = {"target": {"repo": "."}}
    floor.job_start("job 1", ["intake", "build"])
    floor.job_end("error: boom", "factory stopped")
    assert floor.snapshot(cfg)["status"] == "blocked"
    floor.job_start("job 2", ["intake", "build"])                  # previous job finished → not a restart
    assert floor.snapshot(cfg)["human_interventions"] == 0
    floor.job_start("job 2 again", ["intake", "build"])            # previous never finished → a person restarted it
    assert floor.snapshot(cfg)["human_interventions"] == 1
    floor.job_end("success", "ok")
    floor.job_start("job 3", ["intake", "build"])                  # a running total for the day, across jobs
    assert floor.snapshot(cfg)["human_interventions"] == 1


def test_one_reporter_sends_at_a_time(paths):
    assert floor._own_lock("a") and not floor._own_lock("b") and floor._own_lock("a")


def test_dashboard_warns_before_the_big_screen_marks_us_stalled(paths, monkeypatch):
    import time as _t
    from factory import dashboard
    runs, ctl = paths
    ctl.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FLOOR_URL", "http://example/v1/events")
    cfg = {"floor": {"url": "${FLOOR_URL}"}}

    def log(age, code=202):
        (ctl / "floor.log").write_text(json.dumps({"ts": _t.strftime("%H:%M:%S", _t.localtime(_t.time() - age)),
                                                   "type": "heartbeat", "code": code, "reply": "x"}) + "\n")
    log(20)
    assert dashboard._floor(cfg)["level"] == "green" and dashboard._floor_advice(dashboard._floor(cfg)) == []
    log(100)
    assert dashboard._floor(cfg)["level"] == "amber"
    log(160)
    f = dashboard._floor(cfg)
    assert f["level"] == "red" and dashboard._floor_advice(f)[0]["key"] == "floor:red"
    log(5, code=403)
    assert dashboard._floor(cfg)["failing"]
    monkeypatch.delenv("FLOOR_URL")
    assert dashboard._floor(cfg) is None


def test_tile_links_come_from_env_and_never_send_a_placeholder(monkeypatch):
    cfg = {"floor": {"factory_repo": "${FACTORY_REPO_URL}"}}
    monkeypatch.delenv("FACTORY_REPO_URL", raising=False)
    assert floor._links(cfg) == {}                                           # unset → no link, no "${...}"
    monkeypatch.setenv("FACTORY_REPO_URL", "https://github.com/x/factory")
    assert floor._links(cfg) == {"repo": "https://github.com/x/factory", "factory": "https://github.com/x/factory"}
    assert floor._links(cfg, "https://github.com/org/app") == {"repo": "https://github.com/org/app",
                                                               "factory": "https://github.com/x/factory"}
