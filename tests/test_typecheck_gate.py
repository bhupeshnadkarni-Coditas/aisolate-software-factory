"""Type check gate (L48): new type errors reject an attempt; baseline errors and protected files don't."""
from factory import typecheck as T

RAW = """src/pages/Expenses.tsx(17,3): error TS2305: Module '"@acme/sunset-ui"' has no exported member 'List'.
src/pages/Home.tsx(164,24): error TS2322: Type '"error"' is not assignable to type '"default" | "destructive"'.
src/pages/factory-acceptance.test.tsx(3,22): error TS2307: Cannot find module '../lib/expenses'.
"""


def _parsed():
    return [f"{m['file']}: {m['code']}: {m['msg']}" for m in T.TS_ERR.finditer(RAW)]


def test_parses_tsc_errors():
    errs = _parsed()
    assert len(errs) == 3 and errs[0].startswith("src/pages/Expenses.tsx: TS2305")


def test_only_new_errors_outside_protected_files_count():
    errs = _parsed()
    baseline = {errs[1]}                                   # already broken before the factory touched it
    fresh = T.new_errors(errs, baseline, ["src/pages/factory-acceptance.test.tsx"])
    assert fresh == [errs[0]]                              # the invented component, nothing else


def test_feedback_keeps_line_numbers():
    lines = T.with_lines(RAW, [_parsed()[0]])
    assert lines == ["src/pages/Expenses.tsx(17,3): TS2305: Module '\"@acme/sunset-ui\"' has no exported member 'List'."]


def test_off_switch_and_python_repos(tmp_path):
    assert T.check_cmd({"gates": {"type_check": False}}, tmp_path) == ""
    assert T.check_cmd({"target": {}}, tmp_path) == ""   # no tsconfig → nothing to check
    assert T.check_cmd({"target": {"check_cmd": "mypy ."}}, tmp_path) == "mypy ."


def test_protected_file_errors_match_package_relative_paths():
    """tsc inside apps/api reports test/x.ts; the protected list says apps/api/test/x.ts (12 Dec)."""
    from factory.typecheck import new_errors
    errs = ["test/factory-acceptance.test.ts: TS18046: 'tank' is of type 'unknown'.",
            "src/db/schema-autoplan.ts: TS2554: Expected 2 arguments, but got 1."]
    out = new_errors(errs, set(), ["apps/api/test/factory-acceptance.test.ts"])
    assert out == ["src/db/schema-autoplan.ts: TS2554: Expected 2 arguments, but got 1."]


def test_pnpm_prefix_is_stripped_from_error_paths(tmp_path, monkeypatch):
    """12 Dec run 5: `pnpm -r typecheck` prefixes lines with 'apps/api typecheck: ', which hid the Tester's
    protected test file from the gate and every coder attempt was rejected for the Tester's errors."""
    from factory import typecheck
    out = ("apps/api typecheck$ tsc --noEmit\n"
           "apps/api typecheck: test/factory-acceptance.test.ts(205,86): error TS2345: Argument of type 'Role'.\n"
           "apps/api typecheck: src/lib/planning.ts(3,1): error TS2322: bad.\n")
    class R: ok = False; output = out
    monkeypatch.setattr(typecheck, "run", lambda *a, **k: R())
    ok, errs, _ = typecheck.errors(tmp_path, "pnpm typecheck")
    assert errs[0].startswith("test/factory-acceptance.test.ts: TS2345")
    fresh = typecheck.new_errors(errs, set(), ["apps/api/test/factory-acceptance.test.ts"])
    assert fresh == ["src/lib/planning.ts: TS2322: bad."]
    assert typecheck.with_lines(out, fresh) == ["src/lib/planning.ts(3,1): TS2322: bad."]   # the coder's feedback
