"""Step 7 — click-through journeys: planned once, run in the UI check, report-only unless 'gate', and never
able to stop the factory. The browser runner is faked here (a live run is in the epic). Offline, zero tokens."""
import json
from pathlib import Path
from types import SimpleNamespace

from factory import journeys


def _ctx(tmp_path, out):
    class GW:
        calls = 0

        def chat_json(self, role, msgs, **kw):
            GW.calls += 1
            assert role == "tester" and "Notes (2)" in msgs[1]["content"]          # it saw the page
            return out
    return SimpleNamespace(cfg={"target": {"serve_url": "http://x"}, "ui": {"max_journeys": 2}}, gw=GW(),
                           brief=None, request="Delete notes", req={"criteria": [{"id": "AC1", "text": "Delete works"}]}), GW


def test_planned_once_run_each_time_and_reported(tmp_path, monkeypatch):
    plans = {"journeys": [{"id": "J1", "criterion": "AC1", "title": "delete", "steps": [{"goto": "/"}]},
                          {"id": "J2", "criterion": "AC1", "title": "x", "steps": [{"goto": "/"}]},
                          {"id": "J3", "steps": [{"goto": "/"}]}, {"bad": 1}]}
    ctx, GW = _ctx(tmp_path, plans)
    monkeypatch.setattr(journeys, "inventory", lambda base, routes: [{"route": "/", "aria": 'heading "Notes (2)"'}])
    ran = []
    monkeypatch.setattr(journeys, "run", lambda base, js, out: ran.append(len(js)) or [
        {"id": "J1", "criterion": "AC1", "title": "delete", "status": "passed"},
        {"id": "J2", "criterion": "AC1", "title": "x", "status": "could_not_run", "failed_step": 1,
         "step": {"click": {"role": "button", "name": "Archive"}}, "error": "timeout", "screenshot": "a/J2.png"}])
    res, note = journeys.check(ctx, ["/"], tmp_path)
    res2, _ = journeys.check(ctx, ["/"], tmp_path)
    assert GW.calls == 1 and ran == [2, 2] and note == ""                 # capped at max_journeys, planned once
    assert journeys.summary(res) == "1 passed, 0 failed, 1 could not run"
    text = "\n".join(journeys.lines(res))
    assert "✅ **J1**" in text and "could not run" in text and "J2.png" in text


def test_a_broken_browser_never_stops_the_factory(tmp_path, monkeypatch):
    ctx, _ = _ctx(tmp_path, {"journeys": []})
    monkeypatch.setattr(journeys, "inventory", lambda *a: (_ for _ in ()).throw(RuntimeError("node missing")))
    res, note = journeys.check(ctx, ["/"], tmp_path)
    assert res == [] and "skipped" in note and ctx.journeys == []


def test_modes():
    assert journeys.mode({}) == "report" and journeys.mode({"ui": {"journeys": "gate"}}) == "gate"
    assert journeys.mode({"ui": {"journeys": "nonsense"}}) == "report" and journeys.mode({"ui": {"journeys": "off"}}) == "off"
