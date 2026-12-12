"""Story 34 — requirements clarity (L54): code facts checked by code, one batched question card, decision log,
settings tab. All offline, zero tokens."""
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory import clarify, control


class FakeRun:
    def __init__(self, d):
        self.id, self.dir, self.events, self.state = "r1", Path(d), [], {}

    def event(self, st, msg):
        self.events.append((st, msg))

    def stuck(self, _):
        pass


def test_normalise_is_lenient():
    A = clarify.norm_assumptions(["The list is read-only", {"text": "Sunset exports Badge", "kind": "code", "names": ["Badge"]},
                                  {"nope": 1}, ""])
    assert [a["id"] for a in A] == ["A1", "A2"] and A[1]["kind"] == "code" and A[1]["names"] == ["Badge"]
    Q = clarify.norm_questions([
        {"question": "Live or fixed discount?", "default": "Fixed", "options": ["Live %", "Fixed"]},
        {"question": "Date format?", "default": "YYYY-MM-DD", "options": []},
        {"question": "Header?", "header": "Hdr", "recommended": 1,
         "options": [{"label": "A", "consequence": "x"}, {"label": "B", "consequence": "y"}]},
        "plain string question"], limit=3)
    assert len(Q) == 3
    assert clarify.recommended(Q[0]) == "Fixed"                       # default matched to its option
    assert clarify.recommended(Q[1]) == "YYYY-MM-DD"                  # default not in options → option 1
    assert clarify.recommended(Q[2]) == "B" and Q[2]["header"] == "Hdr"


def _repo(tmp_path):
    pkg = tmp_path / "node_modules" / "@x" / "ui"
    pkg.mkdir(parents=True)
    (pkg / "package.json").write_text(json.dumps({"types": "index.d.ts"}))
    (pkg / "index.d.ts").write_text("export { Button, Badge, TableRow } from './c';\nexport declare const Card: any;\n")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "App.tsx").write_text("export function Home() { return null }\n")
    return tmp_path


def test_code_facts_definite_only(tmp_path):
    repo = _repo(tmp_path)
    A = clarify.norm_assumptions([
        {"text": "Sunset exports Badge", "kind": "code", "names": ["Badge"]},
        {"text": "Sunset exports Heading", "kind": "code", "names": ["Heading"]},
        {"text": "Home is in src/App.tsx", "kind": "code", "names": ["Home"], "files": ["src/App.tsx"]},
        {"text": "Page in src/Pages/Hme.tsx", "kind": "code", "files": ["src/Apps.tsx"]},
        {"text": "Something vague", "kind": "code"},
        {"text": "Dates are YYYY-MM-DD", "kind": "product", "names": ["Nope"]}])
    clarify.check_code_facts(A, repo, ["src/App.tsx"], ["@x/ui"])
    st = [a["status"] for a in A]
    assert st == ["confirmed", "wrong", "confirmed", "wrong", "unchecked", "assumed"]
    assert "closest: src/App.tsx" in A[3]["evidence"]
    assert "Heading" in clarify.corrections(A) and "Apps.tsx" in clarify.corrections(A)
    # no export list known → an unknown name is never "wrong" (no false alarms)
    B = clarify.norm_assumptions([{"text": "X exists", "kind": "code", "names": ["Heading"]}])
    clarify.check_code_facts(B, repo, ["src/App.tsx"], ["@missing/pkg"])
    assert B[0]["status"] == "unchecked"


def test_batch_ask_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(control, "CONTROL", tmp_path / "control")
    Q = clarify.norm_questions([{"question": "Live or fixed?", "default": "Fixed", "options": ["Live %", "Fixed"]},
                                {"question": "Format?", "default": "ISO", "options": ["ISO", "DD/MM"]}])
    A = clarify.norm_assumptions([{"text": "list is read-only", "kind": "product"}])
    run = FakeRun(tmp_path)

    def operator():
        for _ in range(50):
            q = tmp_path / "control" / "question.json"
            if q.exists():
                d = json.loads(q.read_text())
                assert d["kind"] == "batch" and d["question"] and d["default"]   # single-question readers keep working
                (tmp_path / "control" / "answer.json").write_text(json.dumps(
                    {"id": d["id"], "answers": {"Q1": "Live %", "Q2": "ISO"}, "overrides": {"A1": "rows can be deleted"}}))
                return
            time.sleep(0.1)
    threading.Thread(target=operator).start()
    got = clarify.ask(run, Q, A, 10, "analyst")
    log, clar = clarify.decisions(Q, A, got)
    assert [d["outcome"] for d in log] == ["changed by you", "confirmed by you", "changed by you"]
    assert len(clar) == 2 and "Live %" in clar[0] and "rows can be deleted" in clar[1]
    assert not (tmp_path / "control" / "question.json").exists()


def test_batch_timeout_takes_recommendations(tmp_path, monkeypatch):
    monkeypatch.setattr(control, "CONTROL", tmp_path / "control")
    Q = clarify.norm_questions([{"question": "Q?", "default": "B", "options": ["A", "B"]}])
    got = clarify.ask(FakeRun(tmp_path), Q, [], 0, "analyst")
    log, clar = clarify.decisions(Q, [], got)
    assert log[0]["answer"] == "B" and log[0]["source"] == "default" and clar == []


def test_cli_plain_answer_accepts_all(tmp_path, monkeypatch):
    monkeypatch.setattr(control, "CONTROL", tmp_path / "control")
    Q = clarify.norm_questions([{"question": "Q?", "default": "B", "options": ["A", "B"]}])

    def op():
        for _ in range(50):
            q = tmp_path / "control" / "question.json"
            if q.exists():
                (tmp_path / "control" / "answer.json").write_text(json.dumps({"id": json.loads(q.read_text())["id"], "answer": "ok"}))
                return
            time.sleep(0.1)
    threading.Thread(target=op).start()
    got = clarify.ask(FakeRun(tmp_path), Q, [], 10, "analyst")
    log, clar = clarify.decisions(Q, [], got)
    assert got["source"] == "operator" and clar == [] and log[0]["answer"] == "B"


def test_analyst_reruns_once_for_answers_and_facts(tmp_path, monkeypatch):
    from factory import agents, pipeline
    repo = _repo(tmp_path)
    calls = []

    def fake_analyst(gw, request, brief, rules=""):
        calls.append((request, rules))
        return ({"criteria": [{"id": "AC1", "text": "x"}],
                 "assumptions": [{"text": "Sunset exports Heading", "kind": "code", "names": ["Heading"]},
                                 {"text": "fixed discount", "kind": "product", "impact": "high"}],
                 "questions": [{"question": "Live or fixed?", "options": [{"label": "Fixed"}, {"label": "Live"}],
                                "recommended": 0}]}, "ok")
    monkeypatch.setattr(agents, "analyst", fake_analyst)
    monkeypatch.setattr(clarify, "ask", lambda run, Q, A, w, stage, title="": {
        "answers": {"Q1": ("Live", "operator")}, "overrides": {}, "source": "operator"})
    run = FakeRun(tmp_path)
    ctx = SimpleNamespace(cfg={"questions": {"enabled": True}, "status": {}}, run=run, gw=None, repo=repo,
                          request="Add a discount", brief=SimpleNamespace(files=["src/App.tsx"]),
                          packs=[SimpleNamespace(raw={"package": "@x/ui"})], req={})
    ctx.req, _ = fake_analyst(None, ctx.request, None)
    calls.clear()
    pipeline._clarify(ctx, "")
    assert len(calls) == 1                                           # ONE re-run for both
    assert "Clarifications from the client" in calls[0][0] and "Live" in calls[0][0]
    assert "Heading" in calls[0][1]                                  # the corrected fact rides in the rules
    c = run.state["clarify"]
    assert c["corrected"] and c["decisions"][0]["outcome"] == "changed by you"
    assert (tmp_path / "clarifications.md").exists() and "questions" not in ctx.req


def test_questions_off_never_asks(tmp_path, monkeypatch):
    from factory import pipeline
    monkeypatch.setattr(clarify, "ask", lambda *a, **k: pytest.fail("must not ask"))
    run = FakeRun(tmp_path)
    ctx = SimpleNamespace(cfg={"questions": {"enabled": False}, "status": {}}, run=run, gw=None, repo=tmp_path,
                          request="r", brief=SimpleNamespace(files=[]), packs=[],
                          req={"criteria": [{"id": "AC1", "text": "x"}],
                               "questions": [{"question": "Q?", "default": "B", "options": ["A", "B"]}]})
    pipeline._clarify(ctx, "")
    assert run.state["clarify"]["decisions"][0]["source"] == "default"


def test_settings_apply_validate_presets(tmp_path, monkeypatch):
    from factory import config, settings
    monkeypatch.setattr(settings, "LOCAL", tmp_path / "factory.local.yaml")
    monkeypatch.setattr(config, "LOCAL", tmp_path / "factory.local.yaml")
    settings.apply({"set": {"efficiency.run_memory": True, "questions.wait_min": 3, "worker": "wholefile"}})
    loc = config.local_overrides()
    assert loc["efficiency"]["run_memory"] is True and loc["worker"] == ["wholefile"] and loc["questions"]["wait_min"] == 3
    with pytest.raises(ValueError):
        settings.apply({"set": {"providers": []}})                  # not in the whitelist
    with pytest.raises(ValueError):
        settings.apply({"set": {"questions.max": 99}})              # out of range
    with pytest.raises(ValueError):
        settings.apply({"set": {"efficiency.type_autofix": "maybe"}})
    settings.apply({"preset": "arm_a"})
    assert config.local_overrides()["efficiency"]["import_checks"] is False
    settings.apply({"preset": "saturday"})
    assert "efficiency" not in config.local_overrides()
    settings.apply({"reset_all": True})
    assert not (tmp_path / "factory.local.yaml").exists()
    cfg = config.deep_merge({"a": {"b": 1, "c": 2}}, {"a": {"b": 5}})
    assert cfg == {"a": {"b": 5, "c": 2}}


def test_dashboard_survives_batch_question(tmp_path, monkeypatch):
    from factory import dashboard
    monkeypatch.setattr(control, "CONTROL", tmp_path)
    (tmp_path / "question.json").write_text(json.dumps({"kind": "batch", "id": "x", "deadline": time.time() + 60,
                                                        "question": "2 question(s)", "default": "recommended",
                                                        "questions": [{"id": "Q1"}, {"id": "Q2"}]}))
    d = dashboard.state(None)
    assert any("2 decision(s)" in a["msg"] for a in d["advice"])


def test_rerun_fallback_keeps_first_pass(tmp_path, monkeypatch):
    from factory import agents, pipeline
    first = {"criteria": [{"id": "AC1", "text": "a"}, {"id": "AC2", "text": "b"}],
             "assumptions": [{"text": "x", "kind": "product"}],
             "questions": [{"question": "Q?", "options": [{"label": "A"}, {"label": "B"}], "recommended": 0}]}
    monkeypatch.setattr(agents, "analyst", lambda *a, **k: ({"criteria": [{"id": "AC1", "text": "whole request"}]}, "fallback (boom)"))
    monkeypatch.setattr(clarify, "ask", lambda *a, **k: {"answers": {"Q1": ("B", "operator")}, "overrides": {}, "source": "operator"})
    run = FakeRun(tmp_path)
    ctx = SimpleNamespace(cfg={"questions": {}, "status": {}}, run=run, gw=None, repo=tmp_path, request="r",
                          brief=SimpleNamespace(files=[]), packs=[], req=first)
    pipeline._clarify(ctx, "")
    assert [c["id"] for c in ctx.req["criteria"]] == ["AC1", "AC2"]          # first pass kept
    assert "B" in ctx.request                                                 # the answer still travels in the request


def test_review_backlog_targets_features_and_never_reasks(tmp_path, monkeypatch):
    from factory import greenfield
    backlog = {"features": [{"id": "F1", "title": "List", "request": "list"}, {"id": "F2", "title": "Export", "request": "export"}],
               "assumptions": [{"text": "CSV only", "kind": "product", "impact": "high", "features": ["F2"]}],
               "questions": [{"question": "Export format?", "features": ["F2"],
                              "options": [{"label": "CSV"}, {"label": "Excel"}], "recommended": 0}]}
    asked = []
    monkeypatch.setattr(clarify, "ask", lambda run, Q, A, w, stage, title="": asked.append(stage) or
                        {"answers": {"Q1": ("Excel", "operator")}, "overrides": {}, "source": "operator"})
    greenfield.review_backlog({"questions": {}}, backlog, tmp_path)
    assert asked == ["backlog"]
    assert "Excel" in backlog["features"][1]["request"] and "Excel" not in backlog["features"][0]["request"]
    saved = json.loads((tmp_path / "backlog.json").read_text())
    assert saved["clarify"]["applied_to"] == ["F2"]
    greenfield.review_backlog({"questions": {}}, saved, tmp_path)               # restart: reuse, never re-ask
    assert asked == ["backlog"]


def test_clock_is_configurable_and_replaced(tmp_path, monkeypatch):
    from factory import config, dashboard, settings
    monkeypatch.setattr(settings, "LOCAL", tmp_path / "factory.local.yaml")
    monkeypatch.setattr(config, "LOCAL", tmp_path / "factory.local.yaml")
    with pytest.raises(ValueError):
        settings.apply({"set": {"dashboard.clock": {"25:00": "bad"}}})
    settings.apply({"set": {"dashboard.clock": {"14:00": "Freeze now", "09:30": "kickoff"}, "dashboard.stop_before_min": 20}})
    cfg = config.apply_local({"dashboard": {"clock": {"10:30": "factory starts", "15:30": "freeze"}}})
    assert list(cfg["dashboard"]["clock"]) == ["09:30", "14:00"]            # replaced, not merged
    T = dashboard._timing(cfg)
    assert T["stop"] == 20 and T["warn"] == 25 and T["stale_s"] == 600
    adv = dashboard._advice({"outcome": "success"}, [], {}, False, cfg, {}, [{"at": "14:00", "label": "Freeze now", "in_min": 18}])
    assert any(a["level"] == "red" and "Stop & deliver" in a["action"] for a in adv)   # 18 ≤ 20 → red


def test_countdown_alert_keeps_one_key_so_acknowledge_sticks():
    """A clock alert's text changes every minute ("in 4 min" → "in 3 min"); its key must not, or the dashboard
    treats each minute as a new alarm and the chime restarts after Acknowledge (12 Dec)."""
    from factory import dashboard
    cfg = {"dashboard": {}}
    keys = [next(a["key"] for a in dashboard._advice({"outcome": "success"}, [], {}, False, cfg, {},
                                                     [{"at": "10:30", "label": "presentation", "in_min": m}])
                 if a["level"] == "red") for m in (4, 3, 1)]
    assert keys == ["clock:10:30"] * 3
    stop = [a for a in dashboard._advice({"outcome": "success"}, [], {}, False, cfg, {},
                                         [{"at": "15:30", "label": "freeze", "in_min": 12}]) if a["level"] == "red"]
    assert stop[0]["key"] == "clock:15:30:stop"     # entering the stop window is new → it alarms once more
