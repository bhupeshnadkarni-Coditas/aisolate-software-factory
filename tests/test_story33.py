"""Story 33 — fewer wasted coder attempts. Pre-flight (L43) and the placeholder-aware ratchet."""
import subprocess
from pathlib import Path

import pytest

from factory.gates import ratchet_problems
from factory.pipeline import _prompt_parts
from factory.preflight import unresolved_imports
from factory.shell import TestResult

ROOT = Path(__file__).resolve().parents[1]
PLAY = ROOT / "playground"


def _show(repo: str, sha: str, path: str) -> str:
    r = subprocess.run(["git", "-C", str(PLAY / repo), "show", f"{sha}:{path}"], capture_output=True, text=True,
                       encoding="utf-8")
    if r.returncode:
        pytest.skip(f"{repo}@{sha} not available")
    return r.stdout


# ── pre-flight on every Tester file the factory has committed (replay of real history) ──
ACC = "src/pages/factory-acceptance.test.tsx"
GOOD = [("expense-app", "bd31b69", ACC), ("expense-app", "f75a303", ACC),   # f75a303 imports a page not yet written
        ("expense-app5", "23b4327", ACC), ("expense-app5", "aedfbb5", "src/pages/factory-acceptance-f1.test.tsx"),
        ("expense-app6", "f2c85e6", ACC), ("expense-app6", "254ca6f", ACC), ("sunset-app-src", "71cad06", ACC)]


@pytest.mark.parametrize("repo,sha,path", GOOD)
def test_preflight_passes_loadable_tester_files(repo, sha, path):
    assert unresolved_imports(PLAY / repo, path, _show(repo, sha, path)) == []


def test_preflight_catches_run_210915():
    text = _show("expense-app6", "18ae782", ACC)
    assert unresolved_imports(PLAY / "expense-app6", ACC, text) == ["acme"]


def test_preflight_ignores_relative_builtin_and_other_stacks(tmp_path):
    (tmp_path / "package.json").write_text('{"devDependencies": {"vitest": "1"}}')
    js = 'import x from "./x"; import fs from "node:fs"; import p from "path"; import {a} from "vitest/config";'
    assert unresolved_imports(tmp_path, "a.test.ts", js) == []
    assert unresolved_imports(tmp_path, "a.test.ts", 'import z from "left-pad"') == ["left-pad"]
    assert unresolved_imports(tmp_path, "test_a.py", "import nothere") == []   # Python: not covered, never flags


# ── ratchet: the template placeholder test (Home.test.tsx) ──
PH = "src/pages/Home.test.tsx > renders the home page"


def _r(p, f):
    return TestResult(ok=f == 0, passed=p, failed=f, output="")


def test_210915_no_progress_still_rejected_but_with_the_real_reason():
    # tester commit: placeholder passes, acceptance file RED. Attempt: placeholder fails, nothing new passes.
    probs = ratchet_problems(_r(0, 1), _r(1, 1), broken=[], replaced=[PH])
    assert len(probs) == 1
    assert "no other test newly passes" in probs[0] and "something that worked" not in probs[0]


def test_placeholder_replaced_with_progress_is_accepted():
    # placeholder fails (expected), 6 of 8 acceptance tests now pass: real progress
    assert ratchet_problems(_r(6, 3), _r(1, 8), broken=[], replaced=[PH]) == []


def test_placeholder_replaced_but_other_test_lost_is_rejected():
    # placeholder fails AND another test is lost, one new pass: net nothing gained → still rejected
    assert ratchet_problems(_r(2, 3), _r(3, 1), broken=[], replaced=[PH])


def test_real_regression_unchanged():
    probs = ratchet_problems(_r(5, 1), _r(6, 0), broken=["src/x.test.ts > keeps title"])
    assert any("previously passing tests now FAIL" in p for p in probs)
    assert any("fewer tests pass" in p for p in probs)


def test_old_behaviour_without_placeholders_unchanged():
    assert ratchet_problems(_r(0, 1), _r(1, 1)) == ["fewer tests pass than before this task (0 < 1) — "
                                                    "something that worked is now broken"]
    assert ratchet_problems(_r(0, 0), _r(1, 0)) == ["the test suite no longer runs (collection/compile error) — see output"]


# ── measurement ──
def test_prompt_parts(tmp_path):
    (tmp_path / "a.ts").write_text("x" * 100)
    text = "# Feature request (from the client)\nabc\n# Acceptance criteria\n- AC1: x\n# YOUR TASK (1 of 1): t\nd\n"
    parts = _prompt_parts(text, "fb", tmp_path, ["a.ts"])
    assert set(parts) >= {"feature_request", "acceptance_criteria", "your_task", "feedback", "focus_files"}
    assert parts["focus_files"] == 100 and parts["feedback"] == 2


# ── pre-flight wiring in the Tester station (stubbed Tester: zero tokens) ──
class _Run:
    def __init__(self):
        self.events = []

    def event(self, station, msg):
        self.events.append(msg)


class _Ctx:
    def __init__(self, repo):
        self.repo, self.run, self.gw, self.request, self.req = repo, _Run(), None, "r", {"criteria": []}
        self.cfg = {"efficiency": {"import_checks": True}}


@pytest.mark.parametrize("reply,kept", [('import { A } from "@acme/sunset-ui";\n// AC1', True),
                                        ('import { A } from "acme/sunset";\n// AC1', False), (None, False)])
def test_preflight_station_repairs_or_drops(tmp_path, monkeypatch, reply, kept):
    from factory import agents, pipeline
    (tmp_path / "package.json").write_text('{"dependencies": {"@acme/sunset-ui": "1"}}')
    monkeypatch.setattr(agents, "tester_fix_imports", lambda *a, **k: reply)
    ctx = _Ctx(tmp_path)
    good = 'import { render } from "@acme/sunset-ui"\n'
    files = {"v.test.tsx": 'import { A } from "acme/sunset";\n// AC1', "h.test.tsx": good}
    out = pipeline._preflight_tests(ctx, files)
    assert out["h.test.tsx"] == good                     # loadable file untouched
    assert ("v.test.tsx" in out) == kept
    assert any("pre-flight" in e for e in ctx.run.events)


def test_lever_off_leaves_tester_files_alone(tmp_path):
    from factory import pipeline
    (tmp_path / "package.json").write_text('{"dependencies": {}}')
    ctx = _Ctx(tmp_path)
    ctx.cfg = {}
    files = {"v.test.tsx": 'import x from "nope"'}
    assert pipeline._preflight_tests(ctx, files) == files and ctx.run.events == []


# ── L46: real package exports (expense-app7 has @acme/sunset-ui installed) ──
APP = PLAY / "expense-app7"


def _need_app():
    if not (APP / "node_modules" / "@acme" / "sunset-ui").exists():
        pytest.skip("expense-app7 with Sunset installed not available")


def test_missing_export_is_named_with_a_suggestion():
    _need_app()
    from factory.preflight import problems
    msgs = problems(APP, "src/x.tsx", 'import { Tabel, Button } from "@acme/sunset-ui"')
    assert msgs == ["imports Tabel (from @acme/sunset-ui; did you mean Table?), which that package does not export"]
    assert problems(APP, "src/x.tsx", 'import { Table, TableCell, SunsetProvider } from "@acme/sunset-ui"') == []


def test_autofix_rewrites_run_210915_in_code():
    _need_app()
    from factory.preflight import autofix, problems
    text = _show("expense-app6", "18ae782", ACC)
    fixed, notes = autofix(APP, ACC, text)
    assert notes == ["acme/sunset → @acme/sunset-ui"]
    assert problems(APP, ACC, fixed) == [] and 'from "@acme/sunset-ui"' in fixed and "acme/sunset\"" not in fixed


def test_autofix_refuses_when_names_do_not_exist():
    _need_app()
    from factory.preflight import autofix
    text = 'import { NotAThing } from "acme/sunset"'
    assert autofix(APP, "a.test.tsx", text) == (text, [])


# ── L46: guide diet keeps the API ──
def test_guide_diet_keeps_api_and_drops_extra_examples():
    _need_app()
    from factory.standards import diet_guide
    raw = (APP / "node_modules/@acme/sunset-ui/agents/components/button.md").read_text(encoding="utf-8")
    out = diet_guide(raw)
    assert len(out) < len(raw) / 2
    assert 'from "@acme/sunset-ui"' in out and "#### Button" in out and "## Requirements" in out
    assert "## Sizes" not in out and "Plus " not in out and "---\nname:" not in out


# ── L46: endpoint room ──
def test_endpoint_room_lever(tmp_path):
    from factory.workers.external import ExternalWorker
    w = ExternalWorker.__new__(ExternalWorker)
    w.repo, w.rules, w.opts = tmp_path, "r" * 700, {"map_tokens": 1024}
    w.cfg = {}
    assert w.room_needed("t" * 15000, "", []) == 8000            # lever off: the old flat estimate
    w.cfg = {"efficiency": {"endpoint_room": True}}
    assert w.room_needed("t" * 15000, "", []) > 8000             # a real Sunset task can't fit Groq's 8k/min twice


# ── Bakeoff 20261211 levers: small_task_first, export_list, literal_tests (L51) ──
def _small_ctx(tmp_path, cfg, tasks):
    from factory.pipeline import Ctx
    ctx = Ctx.__new__(Ctx)
    ctx.cfg, ctx.repo, ctx.tasks, ctx.small = cfg, tmp_path, tasks, False
    return ctx


SMALL = {"efficiency": {"small_task_first": True}, "worker": ["aider", "wholefile", "aider"],
         "small_task": {"chain": ["wholefile", "aider", "wholefile"], "max_files": 2, "max_chars": 100}}


def test_small_tasks_get_the_small_chain(tmp_path):
    from factory.pipeline import _all_tasks_small
    (tmp_path / "Home.tsx").write_text("x" * 50)
    ctx = _small_ctx(tmp_path, SMALL, [{"files": ["Home.tsx", "src/Home.test.tsx", "New.tsx"]}])
    ctx.small = _all_tasks_small(ctx)
    assert ctx.small and ctx.chain == ["wholefile", "aider", "wholefile"]


@pytest.mark.parametrize("change", ["big_file", "many_files", "lever_off", "forced", "no_tasks", "no_files"])
def test_normal_chain_otherwise(tmp_path, change):
    import copy
    from factory.pipeline import _all_tasks_small
    cfg = copy.deepcopy(SMALL)
    (tmp_path / "Home.tsx").write_text("x" * (500 if change == "big_file" else 50))
    tasks = [{"files": ["Home.tsx"] + (["a.ts", "b.ts"] if change == "many_files" else [])}]
    if change == "lever_off":
        cfg["efficiency"] = {}
    if change == "forced":
        cfg["worker_forced"] = True
    if change == "no_files":
        tasks = [{"files": ["src/Home.test.tsx"]}]          # planner fallback / tests only: size unknown
    ctx = _small_ctx(tmp_path, cfg, [] if change == "no_tasks" else tasks)
    ctx.small = _all_tasks_small(ctx)
    assert not ctx.small and ctx.chain == ["aider", "wholefile", "aider"]


def test_component_families_are_compact_and_real():
    _need_app()
    from factory.preflight import component_families, exported_names
    pkg = "@acme/sunset-ui"
    fams = component_families(APP, pkg, "Icon$")
    names = exported_names(APP, pkg)
    assert set(fams) <= names and {"Table", "Card", "Text", "Stack"} <= set(fams)
    assert "Heading" not in fams and "TableCell" not in fams and not any(f.endswith("Icon") for f in fams)
    assert len(", ".join(fams)) < 2500          # ~450 tokens, not the 456-name export list


def test_export_list_lever_gates_the_coder_section(tmp_path):
    from factory import pipeline

    class P:
        raw = {"package": "@x/ui"}
    ctx = _small_ctx(tmp_path, {}, [])
    assert pipeline._families(ctx, P()) == []
    ctx.cfg = {"efficiency": {"export_list": True}}
    assert pipeline._families(ctx, P()) == []   # package not installed → can't tell → nothing added


def test_literal_tests_rules_only_when_on(tmp_path):
    from factory import pipeline
    ctx = _small_ctx(tmp_path, {}, [])
    assert pipeline._literal_rules(ctx, "tester") == pipeline._literal_rules(ctx, "analyst") == ""
    ctx.cfg = {"efficiency": {"literal_tests": True}}
    assert "accept either" in pipeline._literal_rules(ctx, "tester")
    assert "page title" in pipeline._literal_rules(ctx, "analyst")


# ── L52: in-run memory (off by default) + Learnings panel ──
class _MemRun(_Run):
    def __init__(self):
        super().__init__()
        self.state = {}


def _mem_ctx(on=True):
    ctx = _small_ctx(Path("."), {"efficiency": {"run_memory": on}, "learning": {"run_memory_max": 2}}, [])
    ctx.run = _MemRun()
    return ctx


TS = ["the code does not compile — 1 new type error(s). Use only …; fix exactly these:",
      "src/pages/Home.tsx(2,91): TS2305: Module '\"@acme/sunset-ui\"' has no exported member 'Typography'."]


def test_run_memory_off_changes_nothing():
    from factory.pipeline import _remember, _with_run_memory
    ctx = _mem_ctx(on=False)
    _remember(ctx, TS)
    assert _with_run_memory(ctx, "fb") == ("fb", {}) and ctx.run.state == {} and ctx.run.events == []


def test_run_memory_carries_specific_findings_to_later_attempts():
    from factory.pipeline import _remember, _with_run_memory
    ctx = _mem_ctx()
    _remember(ctx, TS)
    _remember(ctx, ["src/App.tsx(9,1): TS2305: Module '\"@acme/sunset-ui\"' has no exported member 'Typography'."])
    assert ctx.run.state["run_memory"] == [TS[1].split(": ", 1)[1]]          # generic line dropped; same error once
    fb, learned = _with_run_memory(ctx, "The review found problems")         # a later fix-up / review attempt
    assert "Typography" in fb and learned["items"] == 1 and ctx.run.state["learning_tokens"] == learned["tokens_est"] > 0
    assert any("carried 1" in e for e in ctx.run.events)
    assert _with_run_memory(ctx, "rejected:\n" + TS[1])[1] == {}             # already in this feedback: not repeated
    for k in range(3):
        _remember(ctx, [f"x.tsx(1,1): TS2305: no exported member 'N{k}'"])
    assert len(ctx.run.state["run_memory"]) == 2                              # capped (prompt size)


def test_learning_overview_reads_ledger_history_and_this_run():
    from factory.learn import overview
    ev = [{"ts": "1", "station": "tester", "message": "pre-flight: fixed imports in a.tsx"},
          {"ts": "2", "station": "build", "message": "task 1 attempt 1: aider is coding"},
          {"ts": "3", "station": "learning", "message": "carried 1 earlier rejection(s)"},
          {"ts": "4", "station": "arbiter", "message": "0 test(s) wrong (0 repaired), 6 code wrong, 0 unclear"},
          {"ts": "5", "station": "arbiter", "message": "2 test(s) wrong (2 repaired), 4 code wrong, 0 unclear"}]
    o = overview({"efficiency": {"run_memory": False, "export_list": True}}, {"learning_tokens": 40}, ev)
    assert o["lessons"]["total"] >= 52 and o["lessons"]["by_status"].get("applied", 0) > 40
    assert [e["ts"] for e in o["this_run"]["corrections"]] == ["1", "3", "5"] and o["this_run"]["learning_tokens"] == 40
    assert o["switches"] == {"run_memory": "off", "export_list": "on"}
    assert overview({"efficiency": {"type_autofix": "off"}}, {}, [])["switches"] == {"type_autofix": "off"}


# ── L53: type auto-fix (off | shadow | on) ──
EXP = frozenset({"Text", "Stack", "Table", "TableRow", "TableHeader", "TableHead", "TableCell", "TableBody"})
AL = {"Heading": "Text", "Typography": "Text"}


def test_rename_missing_uses_alias_and_dedupes_import():
    from factory.typefix import rename_missing
    src = ('import { Text, Heading } from "@acme/sunset-ui"\nconst a = <Heading level={2}>Heading</Heading>;'
           ' const H = MyHeading; const t = "Heading"\n')
    out, notes = rename_missing(src, "@acme/sunset-ui", EXP, AL)
    assert 'import { Text } from "@acme/sunset-ui"' in out and "<Text level={2}>Heading</Text>" in out
    assert "MyHeading" in out and 'const t = "Heading"' in out       # visible text and strings untouched and notes == ["Heading → Text (@acme/sunset-ui has no Heading)"]


def test_rename_missing_leaves_unknown_names_alone():
    from factory.typefix import rename_missing
    src = 'import { Gizmo } from "@acme/sunset-ui"\n'
    assert rename_missing(src, "@acme/sunset-ui", EXP, AL) == (src, [])


def test_flatten_members_smoke_run_case():
    from factory.typefix import flatten_members
    src = ('import { Table } from "@acme/sunset-ui"\n<Table><Table.Header><Table.Row>'
           '<Table.HeaderCell>Date</Table.HeaderCell></Table.Row></Table.Header></Table>\n')
    out, notes = flatten_members(src, "@acme/sunset-ui", EXP, {"HeaderCell": "Head"})
    assert "Table." not in out and "<TableHead>Date</TableHead>" in out
    imp = out.split("}")[0].split("{")[1]
    assert {n.strip() for n in imp.split(",")} == {"Table", "TableHead", "TableHeader", "TableRow"}
    assert len(notes) == 3


def test_drop_bad_props_removes_exactly_the_reported_attribute(tmp_path):
    from factory.typefix import drop_bad_props
    (tmp_path / "src").mkdir()
    f = tmp_path / "src" / "Home.tsx"
    f.write_text('<Stack gap="lg">\n      <Text as="p" size="md" style={{ marginBottom: 8 }}>a</Text>\n<Text as="h3">b</Text>\n')
    raw = ("src/Home.tsx(2,30): error TS2322: Type '{ children: string; }' is not assignable to type 'X'.\n"
           "src/Home.tsx(3,7): error TS2322: Type '\"h3\"' is not assignable to type '\"div\" | \"p\"'.\n"
           "src/Home.tsx(1,8): error TS2322: Type 'string' is not assignable to type 'SunsetSpace'.\n")
    fresh = ["src/Home.tsx: TS2322: Type '{ children: string; }' is not assignable to type 'X'.",
             "src/Home.tsx: TS2322: Type '\"h3\"' is not assignable to type '\"div\" | \"p\"'."]   # gap error is old
    notes = drop_bad_props(tmp_path, raw, fresh, ["src/Home.tsx"])
    out = f.read_text().split("\n")
    assert out[0] == '<Stack gap="lg">'                                   # baseline error: not touched
    assert out[1] == '      <Text as="p" size="md">a</Text>' and out[2] == "<Text>b</Text>"
    assert len(notes) == 2


def _af_ctx(tmp_path, mode, gates_after):
    from factory import pipeline
    ctx = _small_ctx(tmp_path, {"efficiency": {"type_autofix": mode}}, [])
    ctx.run, ctx.packs, ctx.check_cmd = _MemRun(), [], ""
    ctx.run.state["attempts"] = [{"tokens": {"in": 9000, "out": 1000}}]
    (tmp_path / "a.tsx").write_text("coder's version")
    return ctx, pipeline


@pytest.mark.parametrize("mode,passes,kept,restored", [("on", True, True, False), ("on", False, False, True),
                                                        ("shadow", True, False, True), ("off", True, False, False)])
def test_autofix_modes(tmp_path, monkeypatch, mode, passes, kept, restored):
    from factory import typefix
    ctx, pipeline = _af_ctx(tmp_path, mode, passes)

    def fake_repair(repo, files, packs, fresh, rounds=3):
        (repo / "a.tsx").write_text("repaired")
        return ["a.tsx: Heading → Text"]
    monkeypatch.setattr(typefix, "repair", fake_repair)
    monkeypatch.setattr(pipeline, "_gates", lambda *a, **k: ("RES", [] if passes else ["still broken"]))
    res, problems = pipeline._autofixed(ctx, ["a.tsx"], "task 1/1", 1, ["type error"], False)
    assert (res == "RES" and problems == []) if kept else (res is None and problems == ["type error"])
    text = (tmp_path / "a.tsx").read_text()
    assert text == ("coder's version" if (restored or mode == "off") else "repaired")
    if mode != "off":
        rec = ctx.run.state["autofix"][-1]
        assert rec["mode"] == mode and rec["passed_all_gates"] == passes
        assert rec["rescued_tokens"] == (10000 if passes else 0)
    else:
        assert "autofix" not in ctx.run.state


def test_autofix_evidence_reaches_retro_and_panel():
    from factory.learn import _autofix_stats, overview
    recs = [{"mode": "shadow", "passed_all_gates": True, "rescued_tokens": 18200},
            {"mode": "shadow", "passed_all_gates": False, "rescued_tokens": 0}]
    assert _autofix_stats(recs) == {"tries": 2, "would_keep": 1, "rescued_tokens": 18200, "modes": ["shadow"]}
    assert _autofix_stats([]) == {}
    o = overview({}, {"autofix": recs}, [])
    assert o["this_run"]["autofix"]["would_keep"] == 1 and "autofix" in o["history"]


# ── L56 / Story 35: judge checks (off by default) ──
REQ = ("Create the home page with page title 'Expenses'. Display a table with columns: Date, Description, "
       "Category, Amount. Above the table, show the total of all expenses: 'Total: ₹4,090.00'.")


def test_lint_flags_the_scorecard_patterns_and_spares_plain_ones():
    from factory.testlint import lint
    src = '''
test("AC1: title", () => { expect(screen.getByRole("heading", { name: /Expenses/i })).toBeInTheDocument() })
test("AC5: total", () => { expect(screen.getByRole("heading", { name: /Total: ₹4,090\\.00/i })).toBeTruthy() })
test("AC4: amounts", () => { const c = screen.getAllByRole("cell", { name: /amount/i }); expect(c).toHaveLength(3) })
test("AC6: sunset", () => { expect(screen.getByTestId("sunset-container")).toBeTruthy() })
test("AC3: rows", () => { expect(screen.getAllByText(/Team lunch|Cab|Whiteboard/)).toHaveLength(3) })
'''
    flags = lint(src, REQ)
    assert set(flags) == {"AC5: total", "AC4: amounts", "AC6: sunset"}      # the page-title heading is fine
    assert "HEADING" in flags["AC5: total"][0] and "data-testid" in flags["AC6: sunset"][0]


def test_override_only_turns_code_wrong_on_flagged_tests():
    from factory.testlint import override
    bodies = {"a > AC4": 'test("AC4", () => { screen.getAllByRole("cell", { name: /amount/i }) })',
              "a > AC3": 'test("AC3", () => { screen.getAllByText(/Team lunch/) })'}
    v = [{"test": "a > AC4", "verdict": "code_wrong", "reason": "no table"},
         {"test": "a > AC3", "verdict": "code_wrong", "reason": "order wrong"},
         {"test": "a > AC9", "verdict": "test_wrong", "reason": "x"}]
    out = override(v, bodies, REQ)
    assert [x["verdict"] for x in out] == ["test_wrong", "code_wrong", "test_wrong"]
    assert "Arbiter had said code_wrong" in out[0]["reason"] and "override" not in out[1]


def test_role_inventory_and_strip_ansi():
    from factory.testlint import role_inventory, strip_ansi
    dump = ("Unable to find role \x1b[36mcell\x1b[39m\nHere are the accessible roles:\n\n  banner:\n\n  Name \"\":\n  <header />\n"
            "\n  --------------------------------------------------\n  heading:\n\n  Name \"Expenses\":\n  <h1 />\n"
            "\n  --------------------------------------------------\n  table:\n\n  Name \"\":\n  <table />\n"
            "\n  --------------------------------------------------\n  cell:\n\n  Name \"₹3,200.00\":\n  <td />\n\n  Name \"Food\":\n  <td />\n"
            "\nIgnored nodes: comments")
    inv = role_inventory(dump)
    assert "table 1" in inv and "cell 2" in inv and "'Expenses'" in inv
    assert "\x1b" not in strip_ansi(dump) and role_inventory("no dump here") == ""


def test_judge_checks_switch(tmp_path):
    from factory import pipeline
    ctx = _small_ctx(tmp_path, {}, [])
    ctx.request, ctx.req = "R", {"criteria": [{"text": "C1"}]}
    assert pipeline._judge_checks(ctx) == ""
    ctx.cfg = {"efficiency": {"judge_checks": True}}
    assert pipeline._judge_checks(ctx) == "R\nC1"


def test_failure_kind_and_reliable_flags():
    from factory.testlint import failure_kind, reliable_flags
    assert failure_kind('TestingLibraryElementError: Unable to find an accessible element with the role "cell"') == "not_found"
    assert failure_kind("Error: expect(received).toBeInTheDocument() received value must be an HTMLElement") == "not_found"
    assert failure_kind("AssertionError: expected [ …(5) ] to have a length of 4 but got 5") == "value"
    assert failure_kind("TypeError: Cannot read properties of undefined (reading 'map')") == "crash"
    assert failure_kind("") == ""
    body = ("it('total', () => {\n  render(<Page />);\n  expect(screen.getByRole('heading', { name: /Total:/ })).toBeVisible();\n"
            "  expect(screen.getByRole('cell', { name: /amount/i })).toBeVisible();\n});\n")
    flags = reliable_flags(body, "Show a total line 'Total: ₹4,090.00' above the table.")
    assert len(flags) == 1 and "HEADING" in flags[0]        # the 'cell NAME' rule is not reliable: not shown


def test_failing_why_is_display_only(tmp_path):
    from factory import pipeline
    from factory.shell import TestResult
    ctx = _small_ctx(tmp_path, {}, [])
    ctx.request, ctx.req = "Show a total line above the table.", {"criteria": []}
    ctx.visible_test, ctx.heldout = "src/pages/factory-acceptance.test.tsx", None
    (tmp_path / "src" / "pages").mkdir(parents=True)
    (tmp_path / ctx.visible_test).write_text(
        "it('AC5: total is a heading', () => {\n  expect(screen.getByRole('heading', { name: /Total/ })).toBeVisible();\n});\n"
        "it('AC3: three rows', () => {\n  expect(rows).toHaveLength(3);\n});\n", encoding="utf-8")
    events = []
    ctx.run = type("R", (), {"state": {"outcome": "partial"}, "event": lambda self, s, m: events.append(m)})()
    out = ("FAIL src/pages/factory-acceptance.test.tsx > AC5: total is a heading\n"
           "TestingLibraryElementError: Unable to find an accessible element with the role \"heading\"\n"
           "FAIL src/pages/factory-acceptance.test.tsx > AC3: three rows\n"
           "AssertionError: expected [ …(4) ] to have a length of 3 but got 4\n")
    ids = ["src/pages/factory-acceptance.test.tsx > AC5: total is a heading",
           "src/pages/factory-acceptance.test.tsx > AC3: three rows"]
    pipeline._failing_why(ctx, TestResult(False, 0, 2, out, ids), None)
    rows = {r["test"].split(" > ")[-1]: r for r in ctx.run.state["failing_why"]["tests"]}
    assert rows["AC5: total is a heading"]["kind"] == "not_found" and rows["AC5: total is a heading"]["flags"]
    assert rows["AC3: three rows"]["kind"] == "value" and not rows["AC3: three rows"]["flags"]
    assert ctx.run.state["outcome"] == "partial" and "display only" in events[-1]


def test_wholefile_worker_reads_its_reply_cap_from_config(tmp_path):
    """12 Dec: a cap read from self.cfg crashed the live run (the worker has no cfg attribute)."""
    from factory.workers.wholefile import WholeFileWorker
    w = WholeFileWorker({"budgets": {"coder_max_tokens": 12345}, "workers": {}}, None, tmp_path)
    assert w.max_tokens == 12345
    assert WholeFileWorker({"workers": {}}, None, tmp_path).max_tokens == 32000


def test_sunset_lint_ignores_non_result_entries(tmp_path, monkeypatch):
    """12 Dec: runs 1, 2 and 7 crashed in the review station with 'string indices must be integers' when the
    eslint output's first '[' .. last ']' slice was not a list of result objects."""
    from factory import standards
    pack = standards.Pack.__new__(standards.Pack)
    pack.name, pack.raw = "sunset", {"lint": {"eslint_config": "export default [];"}}
    (tmp_path / ".git" / "info").mkdir(parents=True)
    class R: code = 1; output = 'warn ["x"] then [{"filePath": "%s", "messages": [{"ruleId": "r", "severity": 2, "line": 1, "message": "bad"}]}, "stray"]' % (tmp_path / "a.ts").as_posix()
    monkeypatch.setattr(standards, "run", lambda *a, **k: R())
    (tmp_path / "a.ts").write_text("x", encoding="utf-8")
    errors, warnings = pack.lint(tmp_path, ["a.ts"])
    assert errors == ["a.ts:1 [r] bad"] and warnings == []
