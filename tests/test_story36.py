"""Story 36 — extra stations declared in factory.yaml (researcher, prioritizer, …), not coded. Offline, zero tokens."""
from pathlib import Path
from types import SimpleNamespace

from factory import extra_stations as xs
from factory import pipeline
from factory.scout import Brief

BUILTIN = {"scout", "checkout", "baseline", "analyst", "planner", "tester", "build", "ui_check", "review", "final", "deliver"}


class FakeRun:
    def __init__(self, d):
        self.id, self.dir, self.events, self.state, self.handoffs = "r1", Path(d), [], {"outcome": None}, []

    def event(self, st, msg):
        self.events.append((st, msg))

    def handoff(self, *a):
        self.handoffs.append(a)

    def stuck(self, _):
        pass


class FakeGW:
    def __init__(self, reply="- term X means Y\n- watch empty lists", fail=False):
        self.reply, self.fail, self.calls = reply, fail, []

    def chat(self, role, messages, **kw):
        self.calls.append((role, messages, kw))
        if self.fail:
            raise RuntimeError("all providers down")
        return self.reply


def _ctx(tmp_path, cfg, gw):
    return SimpleNamespace(cfg=cfg, run=FakeRun(tmp_path), gw=gw, repo=tmp_path, request="Add a discount code field",
                           brief=Brief(languages=["Python"], files=["app.py"], test_files=[]),
                           req={"criteria": [{"id": "AC1", "text": "A code field is shown"}]}, tasks=[])


def _cfg(**extra):
    return {"roles": {"analyst": "default"},
            "extra_stations": {"researcher": {"prompt": "prompts/extra/researcher.md", "to": ["brief", "coder"], **extra},
                               "prioritizer": {"prompt": "prompts/extra/prioritizer.md", "to": ["brief"], "model": "fast"}},
            "pipeline": ["scout", "researcher", "analyst", "prioritizer", "planner"]}


def test_config_mistakes_are_caught_before_the_run():
    assert xs.problems(_cfg(), BUILTIN) == []
    bad = _cfg()
    bad["pipeline"] = ["researcher", "scout", "reseacher", "analyst"]
    bad["extra_stations"]["review"] = {"prompt": "nope.md"}
    bad["extra_stations"]["researcher"]["to"] = ["brief", "tester"]
    msgs = " | ".join(xs.problems(bad, BUILTIN))
    assert "unknown station 'reseacher'" in msgs
    assert "'researcher' must come after scout" in msgs
    assert "name of a built-in station" in msgs
    assert "'to' may only list" in msgs
    bad2 = _cfg(prompt="prompts/extra/missing.md")
    assert "not found" in " ".join(xs.problems(bad2, BUILTIN))


def test_note_reaches_brief_and_coder_as_advice(tmp_path):
    gw = FakeGW()
    ctx = _ctx(tmp_path, _cfg(files=["ref.md"]), gw)
    (tmp_path / "ref.md").write_text("Glossary: net = after tax", encoding="utf-8")
    xs.run(ctx, "researcher")
    role, msgs, kw = gw.calls[0]
    assert role == "researcher" and ctx.cfg["roles"]["researcher"] == "default"     # own token line, model group
    assert "ADVICE" in msgs[0]["content"] and "200 words" in msgs[0]["content"]       # guard always appended
    user = msgs[1]["content"]
    assert "Add a discount code field" in user and "AC1" in user and "net = after tax" in user and "Codebase brief" in user
    md = ctx.brief.to_markdown()
    assert "Advice from the researcher (not requirements" in md and "watch empty lists" in md
    assert "Advice from the researcher" in xs.coder_text(ctx)
    assert (tmp_path / "notes-researcher.md").exists() and ctx.run.handoffs[0][0] == "researcher"


def test_brief_only_note_is_not_given_to_the_coder(tmp_path):
    ctx = _ctx(tmp_path, _cfg(), FakeGW("- AC1 first"))
    xs.run(ctx, "prioritizer")
    assert "AC1 first" in ctx.brief.to_markdown() and xs.coder_text(ctx) == ""
    assert ctx.cfg["roles"]["prioritizer"] == "fast"


def test_failed_extra_station_never_stops_the_run(tmp_path):
    ctx = _ctx(tmp_path, _cfg(), FakeGW(fail=True))
    xs.run(ctx, "researcher")
    assert ctx.brief.notes == [] and "skipped" in ctx.run.events[-1][1]


def test_pipeline_runs_declared_stations_in_order(tmp_path, monkeypatch):
    order = []

    class Run(FakeRun):
        def __init__(self, request, repo, cfg):
            super().__init__(tmp_path)
            self.gateway = None

        def start_heartbeat(self):
            pass

        def stop_heartbeat(self):
            pass

        def push_status(self, final=False):
            pass

    gw = FakeGW()
    monkeypatch.setattr(pipeline, "Run", Run)
    monkeypatch.setattr(pipeline, "Gateway", lambda cfg, path: gw)
    monkeypatch.setattr(pipeline.services, "down", lambda ctx: None)
    import factory.learn
    monkeypatch.setattr(factory.learn, "retro", lambda run: None)

    def fake(name):
        def st(ctx):
            order.append(name)
            if name == "scout":
                ctx.brief = Brief(languages=[], files=[], test_files=[])
        return st
    for n in ("scout", "analyst", "planner"):
        monkeypatch.setitem(pipeline.STATIONS, n, fake(n))
    cfg = {**_cfg(), "target": {"repo": "."}, "budgets": {}, "worker": "wholefile"}
    run = pipeline.run_factory(cfg, "Add a discount code field")
    assert order == ["scout", "analyst", "planner"]
    assert [c[0] for c in gw.calls] == ["researcher", "prioritizer"]
    assert run.state["pipeline"] == cfg["pipeline"] and len(run.state["extra_notes"]) == 2

    cfg["pipeline"] = ["scout", "reseacher"]          # a typo stops the run before any model call
    gw.calls.clear()
    order.clear()
    run = pipeline.run_factory(cfg, "x")
    assert order == [] and gw.calls == [] and "unknown station 'reseacher'" in run.state["outcome"]


def test_factory_yaml_declares_agents_but_runs_none_by_default():
    from factory.config import load_config
    cfg = load_config()
    assert {"researcher", "prioritizer", "security_reviewer"} <= set(xs.specs(cfg))
    assert xs.problems(cfg, BUILTIN) == []
    assert not set(cfg["pipeline"]) & set(xs.specs(cfg))    # 0 extra tokens unless switched on


def test_dashboard_strip_shows_extra_stations():
    from factory.dashboard import STATIONS, _stations
    assert _stations({}) == STATIONS
    line = _stations({"pipeline": ["scout", "researcher", "checkout", "baseline", "analyst", "planner", "tester",
                                   "build", "ui_check", "review", "final", "deliver"]})
    assert line[:2] == ["scout", "researcher"] and "checkout" not in line


def test_empty_reply_from_a_thinking_model_gets_one_bigger_retry(tmp_path):
    class Seq(FakeGW):
        def chat(self, role, messages, **kw):
            self.calls.append((role, messages, kw))
            return "" if len(self.calls) == 1 else "- AC1 before AC2"
    gw = Seq()
    ctx = _ctx(tmp_path, _cfg(), gw)
    xs.run(ctx, "prioritizer")
    assert [c[2]["max_tokens"] for c in gw.calls] == [2000, 4000]
    assert "AC1 before AC2" in ctx.brief.to_markdown()
