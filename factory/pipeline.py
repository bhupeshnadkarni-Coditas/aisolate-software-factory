"""The FOREMAN — plain code that runs the assembly line. No AI makes a control decision here.

Stations run in the order given by `pipeline:` in factory.yaml (default below). Each station is
a plain function registered with @station; adding one = one function + one line in config.

  scout     map the codebase (code, 0 tokens)            → codebase_brief.md
  baseline  run the tests before touching anything        → what "not worse" means
  analyst   request → numbered acceptance criteria (AI)  → requirements.json
  planner   criteria → 1..N small tasks (AI)             → plan.json
  tester    ticket → visible + HELD-OUT tests (AI)        → tests the coder can't edit / can't see
  build     per task: code → gates → commit (AI + code)   → one commit per green task
  final     everything green incl. held-out? else fix-up  → outcome
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import agents, control, gitops, services
from .config import ROOT
from .arbiter import acceptance_failures, cases_for, judge, repair
from .gates import (failing_test_names, final_problems, ratchet_problems, regressions, scope_problems,
                    secret_problems, _split_test_id, failing_of)
from .llm import Gateway
from .scout import Brief, scout
from .shell import TestResult, detect_test_cmd, resolve_cmd, run_tests, tail
from .shell import run as run_cmd
from . import extra_stations
from .stacks import detect_stack
from .standards import load_packs
from .state import Run
from .workers import make_worker
from .workers.external import hide_litter

DEFAULT_PIPELINE = ["scout", "checkout", "baseline", "analyst", "planner", "tester", "build", "ui_check",
                    "review", "final", "deliver"]
STATIONS: dict = {}


def station(fn):
    STATIONS[fn.__name__.removeprefix("st_")] = fn
    return fn


@dataclass
class Ctx:
    cfg: dict
    run: Run
    gw: Gateway
    repo: Path
    request: str
    test_cmd: str = ""
    brief: Brief | None = None
    req: dict = field(default_factory=lambda: {"criteria": []})
    tasks: list[dict] = field(default_factory=list)
    base_sha: str = ""
    green_sha: str = ""           # the last commit made while the whole suite was green (main never goes past it)
    baseline_files: list[str] = field(default_factory=list)
    original: TestResult | None = None   # before ANY change
    last: TestResult | None = None       # at the last green commit (the ratchet)
    visible_test: str = ""
    heldout: tuple[str, str] | None = None   # (path, content) — never in the repo while coding
    protected: list[str] = field(default_factory=list)
    deadline: float = 0.0
    packs: list = field(default_factory=list)   # standards packs that apply to this repo
    branch: str = ""                             # feature branch (delivery mode github)
    baseline_failing: set = field(default_factory=set)
    stack: object = None          # stack pack (stacks/*.yaml) — test report, naming, API pattern
    check_cmd: str = ""           # type check gate (L48): e.g. tsc --noEmit
    check_baseline: set = field(default_factory=set)
    test_report: dict | None = None

    small: bool = False           # every planned task is small → small_task.chain (efficiency.small_task_first)

    @property
    def chain(self) -> list[str]:
        if self.small:
            return list(self.cfg["small_task"]["chain"])
        w = self.cfg.get("worker", "wholefile")
        return w if isinstance(w, list) else [w]


def run_factory(cfg: dict, request: str) -> Run:
    repo = (ROOT / cfg["target"]["repo"]).resolve()
    from .autodetect import apply as autodetect
    decided = autodetect(cfg, repo)   # "auto" commands come from the repo itself (config is frozen at the reveal)
    run = Run(request, repo, cfg)
    if decided:
        run.event("scout", "worked out from the repo: " + "; ".join(decided))
    gw = Gateway(cfg, run.dir / "llm_calls.jsonl")
    run.gateway = gw
    ctx = Ctx(cfg, run, gw, repo, request,
              deadline=time.time() + 60 * cfg["budgets"].get("run_wall_clock_min", 90))
    run.state["worker"] = ctx.chain
    line = list(cfg.get("pipeline") or DEFAULT_PIPELINE)
    run.state["pipeline"] = line   # the dashboard draws this run's own stations (extra ones included)
    run.start_heartbeat()
    try:
        bad = extra_stations.problems({**cfg, "pipeline": line}, set(STATIONS))
        if bad:   # checked before any model call, so a typo never wastes a run
            raise RuntimeError("; ".join(bad))
        for name in line:
            if name in STATIONS:
                STATIONS[name](ctx)
            else:   # declared in factory.yaml under extra_stations (Story 36)
                extra_stations.run(ctx, name)
    except Exception as e:  # the factory must ALWAYS end with a report
        import traceback
        run.state["outcome"] = run.state["outcome"] or f"error: {e}"
        run.stuck(f"error: {str(e)[:120]}")
        run.event("error", f"factory stopped: {e}")
        _write(run.dir / "traceback.txt", traceback.format_exc())
        try:   # the trail and the attempt branch still matter to the judges (12 Dec: two crashed runs lost both)
            if "deliver" in STATIONS and ctx.branch is not None and run.state.get("tests"):
                run.state["tests"]["latest"] = "RED (crashed)"   # never push a crashed HEAD to main
                STATIONS["deliver"](ctx)
        except Exception as e2:
            run.event("deliver", f"delivery after the crash failed too: {str(e2)[:120]}")
    finally:
        try:
            services.down(ctx)
        except Exception as e:
            print(f"(services teardown failed: {e})")
        run.stop_heartbeat()
        run.event("done", f"outcome = {run.state['outcome']}")
        run.push_status(final=True)   # the organisers also get the final status (gap C)
        try:  # feedback loop: record the facts of this run (zero tokens)
            from .learn import retro
            retro(run)
        except Exception as e:  # learning must never break delivery
            print(f"(retro skipped: {e})")
    return run


def _tokens(ctx: Ctx) -> int:
    t = ctx.gw.totals
    return t["prompt_tokens"] + t["completion_tokens"]


def _commit(ctx: Ctx, message: str) -> str:
    sha = gitops.commit(ctx.repo, message)
    ctx.run.state["commits"] += 1
    if str((ctx.run.state.get("tests") or {}).get("latest") or "GREEN").startswith("GREEN"):
        ctx.green_sha = sha       # same notion as the push guard: a commit made while the suite was green
    from .delivery import push  # push after every green commit (no-op when delivery mode is none)
    push(ctx)
    return sha


def _tests(ctx: Ctx):
    return run_tests(ctx.test_cmd, ctx.repo, report=ctx.test_report)


def _write(path: Path, data) -> None:
    path.write_text(json.dumps(data, indent=2) if not isinstance(data, str) else data, encoding="utf-8")


# ── stations ─────────────────────────────────────────────────────────────────
@station
def st_scout(ctx: Ctx):
    ctx.run.event("scout", "mapping the codebase (no AI)")
    ctx.stack = detect_stack(ctx.cfg, ctx.repo)
    ctx.brief = scout(ctx.repo, ctx.stack)
    vis0, _ = ctx.brief.acceptance_paths()          # plain name unless it is already taken (L25)
    if (ctx.repo / vis0).exists():
        st = ctx.cfg.get("status") or {}
        ctx.brief.accept_tag = st.get("feature_id") or ("r" + ctx.run.id[-6:])
    cmd = ctx.cfg["target"].get("test_cmd") or (ctx.stack.test_cmd if ctx.stack else "") or detect_test_cmd(ctx.repo)
    ctx.test_cmd = resolve_cmd(cmd, ctx.repo)
    # report file (JUnit XML / TRX): exact per-test results for any language; text parsing is the fallback
    rep = ctx.cfg["target"].get("test_report") or (ctx.stack.report if ctx.stack else None)
    ctx.test_report = rep or None
    ctx.run.state["test_cmd"] = ctx.test_cmd
    ctx.packs = load_packs(ctx.cfg, ctx.repo, ctx.request)
    for pk in ctx.packs:   # a pack may need a new folder its rules require (Potato: server/ for the token step)
        extra = (pk.raw.get("allows") or {}).get("new_top_dirs") or []
        if extra:
            gl = ctx.cfg.setdefault("gates", {})
            gl["allowed_new_top_dirs"] = sorted(set(gl.get("allowed_new_top_dirs") or []) | set(extra))
    if (ctx.cfg.get("scout") or {}).get("ai_summary"):  # opt-in: one short call (~2-4k tokens), once per run
        try:
            ctx.brief.summary = ctx.gw.chat("reporter", [
                {"role": "system", "content": "Summarise this codebase for engineers who will change it: purpose, "
                 "main modules and how they connect, where data/state lives, conventions to follow. "
                 "At most 12 short bullet points. No code."},
                {"role": "user", "content": ctx.brief.to_markdown(120)}], max_tokens=700).strip()
        except Exception as e:
            ctx.run.event("scout", f"AI summary skipped ({str(e)[:80]}) — the code scan is enough")
    md = ctx.brief.to_markdown()
    _write(ctx.run.dir / "codebase_brief.md", md)
    b = ctx.brief
    ctx.run.handoff("scout", f"repo {ctx.repo}", f"codebase_brief.md: {', '.join(b.languages)}; "
                    f"{len(b.files)} files, {len(b.test_files)} test files, API of {len(b.api)} files; "
                    f"test command `{ctx.test_cmd}`", "Every later role reads this brief instead of raw code.")
    ctx.run.event("scout", f"{', '.join(b.languages) or '?'} · {len(b.files)} files · {len(b.test_files)} test files"
                  + (" · Sunset UI" if b.uses_sunset else "")
                  + (f" · standards: {', '.join(p.name for p in ctx.packs)}" if ctx.packs else ""))


@station
def st_baseline(ctx: Ctx):
    hide_litter(ctx.repo, ctx.stack.litter if ctx.stack else [])  # test caches / build outputs are never "changes"
    if not gitops.is_clean(ctx.repo):
        raise RuntimeError(f"target repo has uncommitted changes: {ctx.repo}")
    ctx.base_sha = gitops.head(ctx.repo)
    ctx.baseline_files = gitops.tracked_files(ctx.repo)
    if (ctx.cfg.get("gates") or {}).get("protect_existing_tests", True) and ctx.brief:
        # "existing tests must not be broken or gamed": the coder may add tests, never edit or delete these
        for t in ctx.brief.test_files:
            if t not in ctx.protected:
                ctx.protected.append(t)
        if ctx.brief.test_files:
            ctx.run.event("baseline", f"{len(ctx.brief.test_files)} existing test file(s) protected from edits")
    services.up(ctx)  # database / cache the tests need (config `services:`), started once per run
    ctx.run.event("baseline", f"running tests before any change: {ctx.test_cmd}")
    ctx.original = ctx.last = _tests(ctx)
    ctx.baseline_failing = set(failing_of(ctx.original))   # identity, not just counts (L16)
    stale = sorted({_split_test_id(n)[0] for n in ctx.baseline_failing
                    if re.search(r"(?i)factory[-_]?(acceptance|heldout)", n) and (ctx.repo / _split_test_id(n)[0]).is_file()})
    if stale:   # an unfinished earlier attempt's unmet acceptance tests (shipped features' tests pass) (L39)
        (ctx.run.dir / "parked").mkdir(exist_ok=True)
        for f in stale:
            _write(ctx.run.dir / "parked" / Path(f).name, (ctx.repo / f).read_text(encoding="utf-8", errors="replace"))
            (ctx.repo / f).unlink()
        _commit(ctx, "test: park an unfinished earlier attempt's unmet acceptance tests (factory)")
        ctx.base_sha = gitops.head(ctx.repo)
        ctx.baseline_files = gitops.tracked_files(ctx.repo)
        ctx.original = ctx.last = _tests(ctx)
        ctx.baseline_failing = set(failing_of(ctx.original))
        ctx.run.event("baseline", f"parked {', '.join(stale)} (unmet tests from an earlier attempt) → {ctx.original.summary()}")
    ctx.run.set_tests(ctx.original, "baseline")
    ctx.green_sha = ctx.base_sha if ctx.original.ok else ""   # nothing is "green" if the repo starts red
    ctx.run.event("baseline", f"baseline is {ctx.original.summary()}")
    from . import typecheck
    ctx.check_cmd = typecheck.check_cmd(ctx.cfg, ctx.repo)
    if ctx.check_cmd:   # L47: code must compile, not just pass tests; existing errors are never blamed on us
        ok, errs, raw = typecheck.errors(ctx.repo, ctx.check_cmd)
        if not ok:
            ctx.run.event("baseline", f"type check unavailable ({raw.strip().splitlines()[-1][:100] if raw.strip() else 'no output'}) — gate off")
            ctx.check_cmd = ""
        else:
            ctx.check_baseline = set(errs)
            ctx.run.event("baseline", f"type check `{ctx.check_cmd}`: {len(errs)} existing error(s) (not blamed)")


@station
def st_analyst(ctx: Ctx):
    ctx.run.event("analyst", "turning the request into acceptance criteria")
    rules = _literal_rules(ctx, "analyst")
    ctx.req, note = agents.analyst(ctx.gw, ctx.request, ctx.brief, rules)
    _clarify(ctx, rules)
    ctx.run.state["criteria"] = ctx.req["criteria"]
    _write(ctx.run.dir / "requirements.v1.json", ctx.req)
    ctx.run.handoff("analyst", "client request + codebase brief",
                    "\n".join(f"- {c['id']}: {c['text']}" for c in ctx.req["criteria"]),
                    f"Testable criteria let the Tester and Verifier prove the result. ({note})")
    ctx.run.event("analyst", f"{len(ctx.req['criteria'])} acceptance criteria ({note})")


def _clarify(ctx: Ctx, rules: str) -> None:
    """Story 34 (L54): requirements clarity. (1) code-fact assumptions are checked by code (0 tokens);
    (2) high-impact product questions go to the operator on ONE card with ONE timer (recommended option +
    alternatives); (3) ONE Analyst re-run carries both the corrected facts and the answers that changed
    something. Nobody answering = the recommended options; nothing ever blocks longer than questions.wait_min."""
    from . import clarify
    qcfg = ctx.cfg.get("questions") or {}
    st = ctx.cfg.get("status") or {}
    A = clarify.norm_assumptions(ctx.req.get("assumptions"))
    Q = clarify.norm_questions(ctx.req.get("questions"), int(qcfg.get("max", 4)))
    pkgs = [pk.raw.get("package") for pk in ctx.packs if pk.raw.get("package")]
    if qcfg.get("check_code_facts", True):
        clarify.check_code_facts(A, ctx.repo, ctx.brief.files if ctx.brief else [], pkgs)
    wrong = [dict(a) for a in A if a["status"] == "wrong"]
    if wrong:
        ctx.run.event("analyst", f"{len(wrong)} code assumption(s) contradicted by the code (checked, 0 tokens): "
                      + "; ".join(a["evidence"][:90] for a in wrong[:3]))
    first = st.get("backlog", "").startswith("feature 1 ") if st.get("feature_id") else True
    may_ask = (qcfg.get("enabled", True) and Q
               and not (st.get("feature_id") and qcfg.get("first_feature_only", True) and not first)
               and not (st.get("backlog_reviewed") and qcfg.get("skip_after_backlog_review", True)))
    log, clar = [], []
    if may_ask:
        got = clarify.ask(ctx.run, Q, A, int(float(qcfg.get("wait_min", 2)) * 60), "analyst",
                          st.get("backlog", "") or "Before building this feature")
        log, clar = clarify.decisions(Q, A, got)
    else:
        log = [{"id": q["id"], "header": q["header"], "question": q["question"], "answer": clarify.recommended(q),
                "recommended": clarify.recommended(q), "source": "default",
                "outcome": "assumed (questions off for this feature)"} for q in Q]
    if clar:
        ctx.request += "\n\n# Clarifications from the client\n" + "\n".join(clar)
    if clar or wrong:   # ONE re-run for both (the first pass's questions were already asked)
        first = ctx.req
        ctx.req, note = agents.analyst(ctx.gw, ctx.request, ctx.brief, rules + clarify.corrections(A))
        if note.startswith("fallback"):   # never trade a good first pass for "the request is one criterion"
            ctx.req = first
            ctx.run.event("analyst", f"re-run failed ({note[:80]}) — keeping the first criteria; answers are in the request")
        A2 = clarify.norm_assumptions(ctx.req.get("assumptions"))
        if qcfg.get("check_code_facts", True):
            clarify.check_code_facts(A2, ctx.repo, ctx.brief.files if ctx.brief else [], pkgs)
            for a in A2:          # no second re-run: say it plainly instead of "corrected"
                if a["status"] == "wrong":
                    a["status"] = "contradicted"
        for a in A:   # keep what the operator changed visible
            if a["status"] == "changed by you":
                A2.append({**a, "id": f"A{len(A2) + 1}"})
        A = A2
        ctx.run.event("analyst", "criteria updated with "
                      + " and ".join(x for x in (f"{len(clar)} answer(s)" if clar else "",
                                                 f"{len(wrong)} corrected fact(s)" if wrong else "") if x) + f" ({note})")
    ctx.req.pop("questions", None)
    ctx.req["assumptions"] = [a["text"] for a in A]
    c = {"assumptions": A, "decisions": log, "corrected": wrong, "questions": Q}
    ctx.run.state["clarify"] = c
    clarify.save(ctx.run.dir, c)
    s = clarify.summary(c)
    ctx.run.event("analyst", f"clarity: asked {s['asked']} · answered {s['answered']} · defaulted {s['defaulted']} · "
                  f"code facts checked {s['facts_checked']} · corrected {s['facts_corrected']} · still assumed {s['assumed']}")


@station
def st_planner(ctx: Ctx):
    ctx.run.event("planner", "splitting the work into small tasks")
    rules = "\n".join(r for pk in ctx.packs if pk.name != "sunset-ui" and (r := pk.coder_text(ctx.repo)))
    ctx.tasks, note = agents.planner(ctx.gw, ctx.request, ctx.req, ctx.brief,
                                     ctx.cfg["budgets"].get("max_tasks", 4), rules=rules)
    _sync_plan(ctx)
    ctx.small = _all_tasks_small(ctx)
    if ctx.small:
        ctx.run.state["worker"] = ctx.chain
        ctx.run.event("planner", f"small task(s) → coder chain {ctx.chain} (efficiency.small_task_first)")
    ctx.run.handoff("planner", "criteria + brief",
                    "\n".join(f"{t['id']}. {t['title']} — files {t['files']} — serves {t['criteria']}" for t in ctx.tasks),
                    f"Small tasks = small diffs = each one testable and committed separately. ({note})")
    ctx.run.event("planner", f"{len(ctx.tasks)} task(s) ({note})")


def _all_tasks_small(ctx: Ctx) -> bool:
    """Bakeoff 20261211: on a one-file feature every wholefile attempt was kept at ~6–8k tokens, while an Aider
    fix-up cost 14–18k. Small = each task names ≤ small_task.max_files source files totalling ≤ max_chars now
    (new files count 0). A task naming no source file (planner fallback) is not small. Off when the lever is off, the chain is unset, or the operator forced --worker."""
    from .config import lever
    st = ctx.cfg.get("small_task") or {}
    if not (lever(ctx.cfg, "small_task_first") and st.get("chain") and ctx.tasks) or ctx.cfg.get("worker_forced"):
        return False
    for t in ctx.tasks:
        src = [f for f in t.get("files", []) if not re.search(r"(^|[./_-])(test|tests|spec)([./_-]|$)", f)]
        size = sum((ctx.repo / f).stat().st_size for f in src if (ctx.repo / f).is_file())
        if not src or len(src) > int(st.get("max_files", 2)) or size > int(st.get("max_chars", 20000)):
            return False
    return True


@station
def st_tester(ctx: Ctx):
    ctx.run.event("tester", "writing acceptance tests from the ticket (not from code)")
    extra = _tester_extra(ctx)
    if extra:   # audit trail: the skills knowledge the Tester was given
        (ctx.run.dir / "prompts").mkdir(exist_ok=True)
        (ctx.run.dir / "prompts" / "tester-skills.md").write_text(extra, encoding="utf-8")
    files, note = agents.tester(ctx.gw, ctx.request, ctx.req, ctx.brief, extra, _literal_rules(ctx, "tester"))
    vis, held = ctx.brief.acceptance_paths()
    files = _preflight_tests(ctx, files)
    vocab = _judge_checks(ctx)
    if vocab:   # L56: report only — the scorecard showed a pattern in the source is not proof (23 false alarms)
        from .testlint import lint
        flagged = {f"{Path(f).name} > {t}": w[0] for f, txt in files.items() for t, w in lint(txt, vocab).items()}
        ctx.run.state["test_lint"] = flagged
        if flagged:
            ctx.run.event("tester", f"judge check: {len(flagged)} test(s) may ask for more than the request "
                                    f"(report only; the Arbiter uses this): {'; '.join(list(flagged)[:3])[:180]}")
    if vis not in files:
        ctx.run.event("tester", f"no usable tests ({note}) — coder will write its own tests")
        return
    (ctx.repo / vis).parent.mkdir(parents=True, exist_ok=True)
    (ctx.repo / vis).write_text(files[vis], encoding="utf-8")
    res = _tests(ctx)
    if res.passed < ctx.original.passed:  # tests broke collection of the existing suite → discard
        gitops.reset_to(ctx.repo, ctx.base_sha)
        ctx.run.event("tester", f"tests broke the existing suite ({res.summary()}) — discarded")
        return
    ctx.visible_test, ctx.last = vis, res
    ctx.run.set_tests(res)   # BEFORE the commit: the push guard reads it (a red test commit must not reach main)
    sha = _commit(ctx, "test: acceptance tests from the ticket (factory Tester)")
    ctx.protected.append(vis)
    if held in files:
        ctx.heldout = (held, files[held])
        sealed = ctx.run.dir / "heldout"   # kept in the run folder (audit trail), NOT in the repo
        sealed.mkdir(exist_ok=True)
        _write(sealed / Path(held).name, files[held])
    ctx.run.handoff("tester", "request + criteria + example test (no implementation)",
                    f"visible: {vis} (committed {sha[:8]}, protected)\nheld-out: "
                    f"{held if ctx.heldout else 'none'} (kept outside the repo until the final check)",
                    "Tests from the ticket, by a different agent, so nobody marks their own homework.")
    ctx.run.event("tester", f"visible tests committed {sha[:8]} → now {res.summary()}"
                  + (" · held-out tests sealed" if ctx.heldout else ""))


def _literal_rules(ctx: Ctx, role: str) -> str:
    """efficiency.literal_tests: criteria and tests no stricter than the request (prompts/<role>_literal.md,
    ~100–150 tokens per call). Bakeoff 20261211: 5 of 6 runs ended 'partial' while 4 of those builds met the
    request exactly. In all 6 the ANALYST had already narrowed "page title" to document.title / <title>; the
    Tester then also demanded a heading role for the total, and scroll containers."""
    from .config import lever
    p = ROOT / "prompts" / f"{role}_literal.md"
    return p.read_text(encoding="utf-8") if lever(ctx.cfg, "literal_tests") and p.exists() else ""


def _preflight_tests(ctx: Ctx, files: dict[str, str]) -> dict[str, str]:
    """Zero-token check that the Tester's files can load (L43, efficiency.import_checks). A file importing a
    package the project does not have (or a name it does not export) can never pass and the coder may not
    touch it, so every coder attempt on it is wasted. (1) a near-miss package name is fixed in code;
    (2) one Tester repair call for what is still broken; (3) else the file is dropped (no visible file →
    the coder writes its own tests; no held-out file → said plainly in the status)."""
    from .config import lever
    from .preflight import autofix, installed_js_packages, problems
    if not lever(ctx.cfg, "import_checks"):
        return files
    files = dict(files)
    for path in list(files):
        fixed, notes = autofix(ctx.repo, path, files[path])
        if notes:
            files[path] = fixed
            ctx.run.event("tester", f"pre-flight: fixed imports in {path} in code ({'; '.join(notes)}) — 0 tokens")
        bad = problems(ctx.repo, path, files[path])
        if not bad:
            continue
        ctx.run.event("tester", f"pre-flight: {path} cannot load — {'; '.join(bad)[:200]} — asking the Tester to fix it")
        repaired = agents.tester_fix_imports(ctx.gw, ctx.request, ctx.req, path, files[path],
                                             bad, sorted(installed_js_packages(ctx.repo)))
        if repaired and not problems(ctx.repo, path, repaired):
            files[path] = repaired
            ctx.run.event("tester", f"pre-flight: {path} imports fixed by the Tester")
        else:
            files.pop(path)
            ctx.run.event("tester", f"pre-flight: {path} still cannot load — dropped"
                          + (" (NO held-out check for this feature)" if "held" in path.lower() else ""))
    return files


def _tester_extra(ctx: Ctx) -> str:
    """Skills-pack knowledge the Tester needs to write realistic tests (API shapes, how to stub) — no code."""
    parts = [pk.topic_docs(ctx.repo, ctx.request, for_tester=True) for pk in ctx.packs]
    return "\n\n".join(x for x in parts if x)


def _task_text(ctx: Ctx, t: dict, n: int, of: int) -> str:
    crit = "\n".join(f"- {c['id']}: {c['text']}" for c in ctx.req["criteria"])
    text = (f"# Feature request (from the client)\n{ctx.request}\n\n# Acceptance criteria\n{crit}\n\n"
            f"# YOUR TASK ({n} of {of}): {t['title']}\n{t['description']}\n"
            f"Likely files: {', '.join(t['files']) or 'decide from the codebase'}\n")
    pkg = ctx.brief.package_of(ctx.visible_test) if ctx.visible_test and ctx.brief else ""
    if pkg:   # a multi-package workspace: the Tester's file covers one package only
        others = [p for p in ctx.brief.test_packages if p != pkg]
        text += (f"\nThe Tester's tests run in `{pkg}` only. For criteria that `{pkg}` cannot show "
                 f"(e.g. UI behaviour in {', '.join(others)}), add tests in a NEW test file in that package, next to "
                 "its existing tests and in their style, each test name starting with the criterion id (\"AC3: …\"). "
                 "Never edit an existing test file: those are protected and the attempt is rejected.\n")
    if ctx.visible_test:
        text += (f"\nThe Tester wrote acceptance tests in `{ctx.visible_test}`. Do NOT modify that file. "
                 "Write code that makes them pass (some may only pass after later tasks).\n")
    else:
        text += ("\nAdd tests that prove the new behaviour, in a NEW test file beside the existing tests (never edit an "
                 "existing test file: they are protected). Start each new test's name with the acceptance criterion id "
                 "it proves (e.g. test_ac2_…, \"AC2: …\").\n")
    if (ctx.req or {}).get("is_ui"):  # one line, only for UI work — the UI check measures all of this
        c = ctx.cfg.get("ui", {}).get("checks") or {}
        text += (f"\nResponsive: must work on phone, tablet and desktop — buttons/links at least "
                 f"{c.get('tap_target_px', 44)}px tall and wide on touch screens, no fixed widths, "
                 f"stack to one column on phones, form fields {c.get('input_font_px', 16)}px text, nothing off-screen.\n")
    if ctx.stack and ctx.stack.notes:
        text += f"\nConventions ({ctx.stack.name}): {ctx.stack.notes}\n"
    text += extra_stations.coder_text(ctx)   # advice from extra stations addressed to the coder (Story 36)
    spare = ctx.cfg.get("gates", {}).get("replaceable_tests") or []
    if spare:  # L22: scaffold placeholder tests may be rewritten when the feature replaces that screen
        text += (f"\nPlaceholder tests from the project template ({', '.join(spare)}) may be updated "
                 "to match the new behaviour if your change replaces what they check.\n")
    for pack in ctx.packs:  # team standards the coder must follow (short form; linters enforce)
        rules = pack.coder_text(ctx.repo)
        if rules:
            text += f"\n# Team standards: {pack.name} (enforced by lint)\n{rules}\n"
        docs = pack.component_docs(ctx.repo, t.get("files", []), f"{ctx.request}\n{t.get('description', '')}")
        if docs:
            text += f"\n# Component guides ({pack.name}) — use these APIs exactly\n{docs}\n"
        fams = _families(ctx, pack)
        if fams:
            text += (f"\n# Components {pack.raw['package']} exports (families; sub-parts share the prefix, e.g. "
                     f"Card → CardHeader; icon components ending in Icon are not listed). Import no other name.\n{', '.join(fams)}\n")
        topics = pack.topic_docs(ctx.repo, ctx.request)
        if topics:
            text += f"\n# {pack.name} — how this is done here (follow it; reference code is tested)\n{topics}\n"
    return text


def _families(ctx: Ctx, pack) -> list[str]:
    """efficiency.export_list: the real component names for a pack that names its package (zero tokens to build,
    ~450 tokens per coder call for Sunset). Empty when off, or when the package's exports can't be read."""
    from .config import lever
    from .preflight import component_families
    pkg = pack.raw.get("package", "")
    if not (lever(ctx.cfg, "export_list") and pkg):
        return []
    return component_families(ctx.repo, pkg, (pack.raw.get("coder_docs") or {}).get("families_exclude", ""))


def new_test_files(ctx: Ctx) -> list[str]:
    """Test files that did not exist at baseline (written by the Tester or the coder in this run)."""
    added = gitops.run(["git", "diff", "--name-only", "--diff-filter=A", ctx.base_sha], ctx.repo).output.split()
    untracked = gitops.run(["git", "ls-files", "--others", "--exclude-standard"], ctx.repo).output.split()
    return added + untracked


def _prompt_parts(task_text: str, feedback: str, repo: Path, focus: list[str]) -> dict:
    """Characters per part of what the coder is sent (Story 33: size the context diet before cutting it)."""
    parts, name = {}, "preamble"
    for line in task_text.splitlines(keepends=True):
        if line.startswith("# "):
            name = re.sub(r"\W+", "_", line[2:].split("(")[0].split(":")[0].strip().lower())[:30] or "section"
        parts[name] = parts.get(name, 0) + len(line)
    parts["feedback"] = len(feedback)
    parts["focus_files"] = sum((repo / f).stat().st_size for f in focus if (repo / f).is_file())
    return parts


# ── In-run memory (efficiency.run_memory, OFF by default; L52) ───────────────────────────────────────────
# A gate's exact finding ("no exported member 'Typography'") is fed back only to the NEXT attempt of the same
# task; a later task, fix-up or review round starts without it and can repeat the mistake. With the lever on,
# the specific findings (type errors, missing exports) are carried into every later attempt of THIS run.
# Zero extra model calls, never across runs, never touches tests or gates. The added prompt text is counted
# as "learning tokens" (estimate: chars / 4) on its own line, so it can be reported apart from the work.
_SPECIFIC = re.compile(r"TS\d+:|does not export|which this project does not have|has no exported member")


def _remember(ctx: Ctx, problems: list[str]) -> None:
    from .config import lever
    if not lever(ctx.cfg, "run_memory"):
        return
    mem = ctx.run.state.setdefault("run_memory", [])
    for p in problems:
        if _SPECIFIC.search(p):
            key = re.sub(r"^\S+\(\d+,\d+\):\s*", "", p.strip())[:200]   # same error at another position = same lesson
            if key not in mem:
                mem.append(key)
    cap = int((ctx.cfg.get("learning") or {}).get("run_memory_max", 8))
    del mem[:-cap]


def _with_run_memory(ctx: Ctx, feedback: str) -> tuple[str, dict]:
    from .config import lever
    mem = [m for m in ctx.run.state.get("run_memory", []) if m not in feedback]
    if not (lever(ctx.cfg, "run_memory") and mem):
        return feedback, {}
    add = "\n\nEarlier in this run these were rejected. Do not repeat them:\n- " + "\n- ".join(mem)
    est = len(add) // 4
    ctx.run.state["learning_tokens"] = ctx.run.state.get("learning_tokens", 0) + est
    ctx.run.event("learning", f"carried {len(mem)} earlier rejection(s) into this attempt (~{est} tokens, est.)")
    return (feedback + add).strip(), {"items": len(mem), "tokens_est": est}


def _attempt(ctx: Ctx, task_text: str, focus: list[str], feedback: str, label: str, n: int, wname: str):
    """One coder attempt + all gates. Returns (TestResult | None, problems)."""
    worker = make_worker({**ctx.cfg, "worker": wname}, ctx.gw, ctx.repo)
    ctx.run.event("build", f"{label} attempt {n}: {wname} is coding")
    focus = [f for f in focus if f and (ctx.repo / f).is_file()]   # L26
    if n == 1:   # audit trail: exactly what the coder was told (skills packs, guides, rules) — zero tokens
        try:
            (ctx.run.dir / "prompts").mkdir(exist_ok=True)
            stem = re.sub(r"[^\w-]+", "-", label).strip("-")
            (ctx.run.dir / "prompts" / f"{stem}.md").write_text(task_text, encoding="utf-8")
        except OSError:
            pass
    feedback, learned = _with_run_memory(ctx, feedback)
    t0 = dict(ctx.gw.totals)
    from .llm import LLMError
    try:
        work = worker.run(task_text, feedback, focus)
    except LLMError as e:   # every provider busy/down: this attempt fails, the run goes on (L49)
        from .workers.base import WorkResult
        work = WorkResult([], f"no model available right now ({str(e).splitlines()[0][:120]})")
    t1 = ctx.gw.totals
    att = {"task": label, "n": n, "worker": wname, "files": work.files_changed, "result": "",
           "tokens": {"in": t1["prompt_tokens"] - t0["prompt_tokens"],
                      "out": t1["completion_tokens"] - t0["completion_tokens"],
                      "calls": t1["calls"] - t0["calls"]},
           "prompt_chars": _prompt_parts(task_text, feedback, ctx.repo, focus)}
    if learned:
        att["learned"] = learned
    ctx.run.state["attempts"].append(att)
    if not work.files_changed:
        att["result"] = "no edits produced"
        return None, [f"no edits were produced ({work.note[:200]})"], att
    res, problems = _gates(ctx, work.files_changed, label, n)
    if problems:
        _remember(ctx, problems)
        _save_rejected(ctx, label, n, wname, problems, res)
    return res, problems, att


def _gates(ctx: Ctx, changed: list[str], label: str, n: int, _fixing: bool = False):
    from .config import lever
    problems = scope_problems(ctx.repo, ctx.baseline_files, ctx.cfg, ctx.protected) or secret_problems(ctx.repo)
    if problems:
        return None, problems
    if lever(ctx.cfg, "import_checks"):   # zero tokens: a name the library doesn't export, before any test (L46)
        from .preflight import problems as import_problems_of
        bad = [f"{f} {m}" for f in changed if (ctx.repo / f).is_file()
               for m in import_problems_of(ctx.repo, f, (ctx.repo / f).read_text(encoding="utf-8", errors="replace"))]
        if bad:
            return _autofixed(ctx, changed, label, n, bad, _fixing)
    if ctx.check_cmd:   # L47: zero tokens — NEW type errors reject the attempt before any test runs
        from . import typecheck
        ok, errs, raw = typecheck.errors(ctx.repo, ctx.check_cmd)
        fresh = typecheck.new_errors(errs, ctx.check_baseline, ctx.protected) if ok else []
        if fresh:
            return _autofixed(ctx, changed, label, n,
                              [f"the code does not compile — {len(fresh)} new type error(s). Use only components, "
                               "props and values that exist (see the component guides); fix exactly these:"]
                              + typecheck.with_lines(raw, fresh), _fixing)
    ctx.run.event("test", f"{label} attempt {n}: changed {changed}; running tests")
    res = _tests(ctx)
    ctx.run.set_tests(res)
    broken = regressions(res, ctx.baseline_failing, ctx.repo, ctx.base_sha)
    spare = set(ctx.cfg.get("gates", {}).get("replaceable_tests") or [])   # template placeholders (L22)
    replaced = []
    if lever(ctx.cfg, "placeholder_ratchet"):   # L43
        was_failing = set(failing_of(ctx.last)) if ctx.last is not None and not ctx.last.ok else set()
        replaced = [b for b in broken if _split_test_id(b)[0] in spare and b not in was_failing]
    broken = [b for b in broken if _split_test_id(b)[0] not in spare]
    return res, ratchet_problems(res, ctx.last, broken, replaced)


def _autofix_mode(ctx: Ctx) -> str:
    v = (ctx.cfg.get("efficiency") or {}).get("type_autofix", "off")
    return {True: "on", False: "off"}.get(v, str(v or "off").lower())


def _autofixed(ctx: Ctx, changed: list[str], label: str, n: int, problems: list[str], fixing: bool):
    """efficiency.type_autofix (L53): before rejecting for an import/type error, repair it in code (factory/typefix.py)
    and run EVERY gate again. on = keep it if all gates pass; shadow = record what would have happened, put the
    coder's files back, reject as usual. 0 tokens either way; costs a few type checks + one test run."""
    mode = _autofix_mode(ctx)
    if fixing or mode not in ("on", "shadow"):
        return None, problems
    from . import typecheck, typefix
    files = [f for f in changed if (ctx.repo / f).is_file()]
    originals = {f: (ctx.repo / f).read_bytes() for f in files}
    packs = [(p.raw["package"], ((p.raw.get("autofix") or {}).get("aliases") or {}),
              ((p.raw.get("autofix") or {}).get("member_aliases") or {})) for p in ctx.packs if p.raw.get("package")]

    def fresh():
        if not ctx.check_cmd:
            return "", []
        ok, errs, raw = typecheck.errors(ctx.repo, ctx.check_cmd)
        return raw, (typecheck.new_errors(errs, ctx.check_baseline, ctx.protected) if ok else [])
    try:
        notes = typefix.repair(ctx.repo, files, packs, fresh)
    except Exception as e:   # a fixer bug must never cost the run: reject as usual
        notes = []
        ctx.run.event("autofix", f"auto-fix skipped ({str(e)[:100]})")
    res, left = (_gates(ctx, changed, label, n, _fixing=True) if notes else (None, problems))
    att = (ctx.run.state.get("attempts") or [{}])[-1]
    spent = (att.get("tokens") or {}).get("in", 0) + (att.get("tokens") or {}).get("out", 0)
    kept = bool(notes) and not left
    # rescued_tokens = what the repaired attempt cost (no longer wasted). The tokens actually SAVED are the retry it
    # makes unnecessary — unknown here (none if this was the task's last attempt), so it is not claimed.
    ctx.run.state.setdefault("autofix", []).append({"mode": mode, "attempt": f"{label} {n}", "fixes": notes[:12],
                                                     "passed_all_gates": kept, "rescued_tokens": spent if kept else 0})
    if mode == "on" and kept:
        ctx.run.event("autofix", f"auto-fix: {len(notes)} fix(es) in code, all gates pass — attempt kept "
                                 f"({spent:,} tokens no longer wasted; no retry needed) ({'; '.join(notes)[:160]})")
        return res, left
    for f, b in originals.items():   # put the coder's files back: shadow, or a repair that did not pass
        (ctx.repo / f).write_bytes(b)
    if notes:
        verdict = (f"WOULD have passed every gate (a {spent:,}-token attempt rescued; no retry needed)" if kept
                   else f"would still be rejected ({(left or ['?'])[0][:90]})")
        ctx.run.event("autofix", f"auto-fix ({mode}): {len(notes)} fix(es) in code → {verdict}")
    return None, problems


def _save_rejected(ctx: Ctx, label: str, n: int, wname: str, problems: list[str], res) -> None:
    """Keep the evidence of every rejected attempt (diff + why + test tail) so the regression bucket can be
    explained afterwards, not guessed at (Story 33). Zero tokens; never breaks the run."""
    try:
        gitops.run(["git", "add", "-A"], ctx.repo)
        diff = gitops.run(["git", "diff", "--cached", "--no-color"], ctx.repo).output
        d = ctx.run.dir / "rejected"
        d.mkdir(exist_ok=True)
        stem = re.sub(r"[^\w-]+", "-", f"{label}-{n}-{wname}").strip("-")
        (d / f"{stem}.diff").write_text(diff, encoding="utf-8")
        (d / f"{stem}.txt").write_text("\n".join(problems) + "\n\n" + (tail(res.output) if res is not None else ""),
                                      encoding="utf-8")
    except Exception as e:  # evidence is nice to have, never a reason to stop
        ctx.run.event("build", f"(could not save rejected attempt: {e})")


@station
def st_build(ctx: Ctx):
    if not ctx.tasks:
        ctx.tasks = [{"id": 1, "title": "Implement the request", "description": ctx.request, "files": [], "criteria": []}]
    for t in ctx.tasks:
        t.setdefault("status", "todo")
    _sync_plan(ctx)
    while True:
        _check_changes(ctx)   # Story 10: a client change is applied between tasks, never mid-task
        t = next((t for t in ctx.tasks if t["status"] == "todo"), None)
        if t is None:
            return
        if control.checkpoint(ctx.run, f"before task {t['id']}"):   # operator: stop & deliver
            for x in ctx.tasks:
                if x["status"] == "todo":
                    x["status"] = "skipped"
            _sync_plan(ctx)
            ctx.run.event("operator", "stop & deliver — no new tasks; going to the final check and delivery")
            return
        _build_task(ctx, t)
        _sync_plan(ctx)


def _sync_plan(ctx: Ctx) -> None:
    for i, t in enumerate(ctx.tasks, 1):
        t["id"] = i
    ctx.run.state["plan"] = [{"id": t["id"], "title": t["title"], "done": t.get("status") == "done",
                              **({"tokens": t["tokens"]} if t.get("tokens") else {}),
                              **({"version": t["version"]} if t.get("version") else {})} for t in ctx.tasks]
    _write(ctx.run.dir / "plan.json", ctx.tasks)


def _build_task(ctx: Ctx, t: dict) -> None:
    tasks = ctx.tasks
    attempts = ctx.cfg["budgets"]["task_attempts"]
    n_of = (t["id"], len(tasks))
    t["status"] = "skipped"   # until proven otherwise
    ctx.run.set_task(*n_of, t["title"])
    if _tokens(ctx) > ctx.cfg["budgets"].get("max_run_tokens", 10**9):
        ctx.run.event("build", f"run token budget reached ({_tokens(ctx):,}) — skipping task {t['id']}")
        return
    if time.time() > ctx.deadline:
        ctx.run.event("build", f"wall-clock budget reached — skipping task {t['id']}")
        return
    text, feedback, green_sha = _task_text(ctx, t, *n_of), "", gitops.head(ctx.repo)
    t0_tokens = _tokens(ctx)
    task_cap = ctx.cfg["budgets"].get("max_task_tokens", 10**9)
    for k in range(1, attempts + 1):
        if _tokens(ctx) - t0_tokens > task_cap:
            ctx.run.event("build", f"task {t['id']} token budget reached ({_tokens(ctx) - t0_tokens:,}) — stop retrying")
            break
        if k > 1 and control.checkpoint(ctx.run, f"before task {t['id']} attempt {k}"):
            ctx.run.event("operator", "stop & deliver — no more attempts on this task")
            break
        wname = ctx.chain[min(k - 1, len(ctx.chain) - 1)]
        res, problems, att = _attempt(ctx, text, t["files"] + [ctx.visible_test], feedback,
                                      f"task {t['id']}/{len(tasks)}", k, wname)
        if not problems and gitops.is_clean(ctx.repo):   # the edit changed nothing: no commit to report
            t["status"], t["tokens"] = "done", _tokens(ctx) - t0_tokens
            att["result"] = "no change needed"
            ctx.run.event("build", f"task {t['id']}/{len(tasks)}: nothing to change — earlier tasks already cover it")
            return
        if not problems:
            sha = _commit(ctx, f"feat: {t['title'][:60]} (factory task {t['id']}/{len(tasks)})")
            ctx.last = res
            att["result"] = f"{res.summary()} → committed {sha[:8]}"
            t["status"], t["tokens"] = "done", _tokens(ctx) - t0_tokens
            ctx.run.stuck("nothing")
            ctx.run.event("commit", f"task {t['id']}/{len(tasks)}: {res.summary()} → committed {sha[:8]}")
            ctx.run.handoff(f"build-task-{t['id']}", f"task: {t['title']}\n{t['description']}",
                            f"{wname} changed {att['files']} → {res.summary()} → commit {sha[:8]}",
                            f"Passed scope, secret and ratchet gates on attempt {k}.")
            return
        att["result"] = f"rejected: {'; '.join(problems)[:200]}"
        feedback = "Your change was rejected:\n- " + "\n- ".join(problems)
        if res is not None and not res.ok:
            feedback += "\n\nTest output:\n" + tail(res.output)
        gitops.reset_to(ctx.repo, green_sha)
        if ctx.last is not None:
            ctx.run.set_tests(ctx.last)   # status shows the repo as it is (last green), not the rejected attempt
        ctx.run.stuck(f"task {t['id']} attempt {k}/{attempts}: {problems[0][:90]}")
        ctx.run.event("rollback", f"task {t['id']} attempt {k}: rolled back ({'; '.join(problems)[:140]})")
    ctx.run.event("build", f"task {t['id']} skipped after {attempts} attempts — repo kept at last green")


INBOX = ROOT / "runs" / "inbox"


def _check_changes(ctx: Ctx) -> bool:
    """Story 10 — change intake. A client change (a file dropped in runs/inbox/, `factory change`, or the
    dashboard) becomes requirements v2: updated criteria, updated acceptance tests, finished tasks kept,
    remaining work re-planned, impact announced. Costs 3 model calls per change (analyst, tester, planner)."""
    files = sorted(p for p in INBOX.glob("*") if p.is_file() and not p.name.startswith(".")) if INBOX.exists() else []
    if not files:
        return False
    import shutil
    from collections import Counter

    from .greenfield import read_document
    text = "\n\n".join(read_document(p).strip() for p in files)
    cdir = ctx.run.dir / "changes"
    cdir.mkdir(exist_ok=True)
    for p in files:
        shutil.move(str(p), cdir / p.name)
    v = ctx.run.state.get("req_version", 1) + 1
    ctx.run.state["req_version"] = v
    ctx.run.event("change", f"change v{v} received from the client: {text.splitlines()[0][:100] if text else ''}")
    ctx.run.stuck(f"applying client change v{v}")
    req2, note = agents.analyst_change(ctx.gw, ctx.request, text, ctx.req, ctx.brief)
    c = ctx.run.state.get("clarify")
    if c is not None:   # the Requirements tab shows the change as a decision; a changed assumption stops reading "assumed"
        c.setdefault("decisions", []).append({"id": f"C{v}", "header": "Change", "question": text.strip()[:300],
                                              "answer": f"applied as requirements v{v}", "recommended": "",
                                              "source": "operator", "outcome": "client change"})
        for a in c.get("assumptions", []):
            if a.get("text") and a["text"] in text:
                a["status"], a["evidence"] = "changed by you", f"requirements v{v}"
        from .clarify import save
        save(ctx.run.dir, c)
    _write(ctx.run.dir / f"requirements.v{v}.json", req2)
    counts = Counter(c["change"] for c in req2["criteria"])
    ctx.request = f"{ctx.request}\n\n# Change v{v} from the client\n{text}"
    ctx.req = {**req2, "criteria": [c for c in req2["criteria"] if c["change"] != "removed"]}
    ctx.run.state["criteria"] = ctx.req["criteria"]
    # acceptance tests follow the new criteria (the Tester again — still from the ticket, not the code)
    files_t, tnote = agents.tester(ctx.gw, ctx.request, ctx.req, ctx.brief, _tester_extra(ctx))
    vis, held = ctx.brief.acceptance_paths()
    tests_msg = f"acceptance tests kept ({tnote})"
    if vis in files_t:
        before = (ctx.repo / vis).read_text(encoding="utf-8") if (ctx.repo / vis).exists() else None
        (ctx.repo / vis).parent.mkdir(parents=True, exist_ok=True)
        (ctx.repo / vis).write_text(files_t[vis], encoding="utf-8")
        res = _tests(ctx)
        if res.passed + res.failed == 0 and ctx.original.passed > 0:   # new tests break the suite → keep old
            if before is None:
                (ctx.repo / vis).unlink()
            else:
                (ctx.repo / vis).write_text(before, encoding="utf-8")
            tests_msg = "updated tests broke the suite — previous acceptance tests kept"
        else:
            ctx.visible_test, ctx.last = vis, res
            ctx.run.set_tests(res)   # before the commit, so a red test commit is not pushed to main
            sha = _commit(ctx, f"test: acceptance tests updated for client change v{v} (factory Tester)")
            if vis not in ctx.protected:
                ctx.protected.append(vis)
            tests_msg = f"acceptance tests updated ({sha[:8]}) → {res.summary()}"
            if held in files_t:
                ctx.heldout = (held, files_t[held])
                (ctx.run.dir / "heldout").mkdir(exist_ok=True)
                _write(ctx.run.dir / "heldout" / f"v{v}-{Path(held).name}", files_t[held])
    # re-plan: finished tasks stay; everything still open is planned again against the new criteria
    done = [t for t in ctx.tasks if t.get("status") == "done"]
    new, pnote = agents.planner(ctx.gw, ctx.request, ctx.req, ctx.brief, ctx.cfg["budgets"].get("max_tasks", 4),
                                done="\n".join(f"- {t['title']}" for t in done))
    for t in new:
        t["status"], t["version"] = "todo", v
    dropped = [t for t in ctx.tasks if t.get("status") == "todo"]
    ctx.tasks = [t for t in ctx.tasks if t.get("status") != "todo"] + new
    _sync_plan(ctx)
    impact = (f"Change v{v}: {counts.get('new', 0)} new, {counts.get('changed', 0)} changed, "
              f"{counts.get('removed', 0)} removed criteria · {len(done)} finished task(s) kept, "
              f"{len(dropped)} open task(s) replaced by {len(new)} new · {tests_msg}")
    (ctx.run.dir / f"change-v{v}.md").write_text(
        f"# Client change v{v}\n\n{text}\n\n## Impact\n{req2.get('impact', '')}\n\n{impact}\n\n## Criteria\n"
        + "\n".join(f"- [{c['change']}] {c['id']}: {c['text']}" for c in req2["criteria"]) + "\n", encoding="utf-8")
    ctx.run.handoff(f"change-v{v}", f"client change + current criteria ({note}; planner {pnote})",
                    impact, req2.get("impact", "") or "Requirements versioned; only the remaining work is re-planned.")
    ctx.run.event("change", impact)
    ctx.run.stuck("nothing")
    return True


def _final_check(ctx: Ctx):
    res = _tests(ctx)
    held_res = None
    if ctx.heldout:
        path, content = ctx.heldout
        p = ctx.repo / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        try:
            held_res = _tests(ctx)
        finally:
            p.unlink(missing_ok=True)  # sealed again: the coder never sees it
    bcmd = ctx.cfg["target"].get("build_cmd")
    if bcmd and res.ok:   # "main must work from a fresh clone: install, test, build" — a broken build is not done
        b = run_cmd(resolve_cmd(bcmd, ctx.repo), ctx.repo, timeout=900)
        ctx.run.event("final", f"build `{bcmd}`: {'ok' if b.ok else 'FAILED'}")
        if not b.ok:
            res = TestResult(False, res.passed, res.failed + 1, res.output + "\n\nBUILD FAILED:\n" + tail(b.output, 3000))
    return res, held_res


@station
def st_final(ctx: Ctx):
    ctx.run.set_task(len(ctx.tasks), len(ctx.tasks), "final check")
    max_k = ctx.cfg["budgets"].get("fixup_attempts", 2)
    k, prev_acc, arbitrated = 0, None, False
    while k <= max_k:
        if _check_changes(ctx):   # a change that arrives after the build: build its tasks, then check
            STATIONS["build"](ctx)
            ctx.run.set_task(len(ctx.tasks), len(ctx.tasks), "final check")
        ctx.run.event("final", "final check: full suite + held-out acceptance tests")
        res, held = _final_check(ctx)
        ctx.run.set_tests(held or res)
        problems = final_problems(res, held, ctx.original, ctx.cfg, _waivable(ctx))
        if not problems and getattr(ctx, "ui_deferred", False):
            ctx.ui_deferred, ctx.ui_final, ctx.last = False, True, held or res   # green now → run the UI check
            STATIONS["ui_check"](ctx)
            res, held = _final_check(ctx)   # the UI fix round may have changed code: re-verify
            problems = final_problems(res, held, ctx.original, ctx.cfg, _waivable(ctx))
        if not problems:
            if ctx.heldout:  # promote the held-out tests into the repo — they're real value
                path, content = ctx.heldout
                (ctx.repo / path).write_text(content, encoding="utf-8")
                _commit(ctx, "test: add held-out acceptance tests (factory Tester)")
            ctx.run.state["outcome"] = "success"
            _verify(ctx, [res, held])
            ctx.run.state["diff"] = gitops.diff(ctx.repo, ctx.base_sha)[:20000]
            ctx.run.stuck("nothing")
            ctx.run.event("final", (f"ALL GREEN: {(held or res).summary()}" if (held or res).ok else
                                    f"DONE: no new failures — {(held or res).summary()}, the failing ones were already "
                                    "failing at the start") + " — feature shipped")
            ctx.run.handoff("final", "all task commits + sealed held-out tests",
                            f"full suite {res.summary()}; with held-out {(held or res).summary()}",
                            "Everything green, nothing that worked before is broken, held-out checks pass.")
            return
        ctx.run.stuck(f"final check: {problems[0][:100]}")
        acc = acceptance_failures(res, held)
        if acc and acc == prev_acc and not arbitrated:   # same acceptance tests failing twice: test or code?
            arbitrated = True
            if _arbitrate(ctx, acc, res, held):
                prev_acc = None
                continue                                  # re-check with the repaired tests (no fix-up spent)
        prev_acc = acc
        if k == max_k or time.time() > ctx.deadline:
            break
        if control.checkpoint(ctx.run, "before a fix-up"):
            ctx.run.event("operator", "stop & deliver — skipping fix-ups; delivering the last green commit")
            break
        names = failing_of(held) if held is not None else []
        hidden = [n for n in names if ctx.heldout and Path(ctx.heldout[0]).stem in n]
        feedback = ("The feature is not finished:\n- " + "\n- ".join(problems) +
                    (f"\n\nHeld-out checks failing (names only): {', '.join(hidden)}" if hidden else "") +
                    (f"\n\nThe arbiter confirmed the CODE is wrong here:\n" + "\n".join(ctx.arbiter_hints)
                     if getattr(ctx, "arbiter_hints", None) else "") +
                    (f"\n\nTest output:\n{tail(res.output)}" if not res.ok else ""))
        green = gitops.head(ctx.repo)
        text = _task_text(ctx, {"title": "Finish the feature so every acceptance check passes",
                                "description": "Fix what is still failing.", "files": []}, 1, 1)
        # cheapest-first here too (lesson L12): fix-up k uses chain[k]
        r2, p2, att = _attempt(ctx, text, [ctx.visible_test], feedback, "fix-up", k + 1,
                               ctx.chain[min(k, len(ctx.chain) - 1)])
        if p2:
            att["result"] = f"rejected: {'; '.join(p2)[:200]}"
            gitops.reset_to(ctx.repo, green)
            if ctx.last is not None:
                ctx.run.set_tests(ctx.last)
            ctx.run.event("rollback", f"fix-up {k + 1}: rolled back ({'; '.join(p2)[:140]})")
        else:
            sha = _commit(ctx, "fix: complete feature to pass acceptance checks (factory fix-up)")
            ctx.last = r2
            att["result"] = f"{r2.summary()} → committed {sha[:8]}"
        k += 1
    done = sum(p["done"] for p in ctx.run.state["plan"])
    _failing_why(ctx, res, held)
    _verify(ctx, [res, held])   # before parking: the evidence is the final run with the acceptance tests in
    parked = _park_unmet_tests(ctx)
    ctx.run.state["outcome"] = (f"partial: {done}/{len(ctx.tasks)} tasks committed; final check failing "
                                f"({'; '.join(problems)[:160]}) — repo left at last green commit"
                                + (f"; unmet acceptance tests parked in the run folder" if parked else ""))


def _judge_checks(ctx: Ctx) -> str:
    """efficiency.judge_checks (L56, Story 35): the request + criteria text the checks compare against, or "" when off."""
    from .config import lever
    if not lever(ctx.cfg, "judge_checks"):
        return ""
    return ctx.request + "\n" + "\n".join(c.get("text", "") for c in (ctx.req or {}).get("criteria", []))


def _arbitrate(ctx: Ctx, ids: list[str], res, held) -> bool:
    """L13/L20/L27: judge each stuck acceptance test against the client's criterion (never the code); the Tester
    rewrites only those judged wrong; the caller re-runs the suite. Returns True if any test was repaired."""
    acfg = ctx.cfg.get("arbiter") or {}
    if not acfg.get("enabled", True):
        return False
    texts = {}
    if ctx.visible_test and (ctx.repo / ctx.visible_test).exists():
        texts[ctx.visible_test] = (ctx.repo / ctx.visible_test).read_text(encoding="utf-8", errors="replace")
    if ctx.heldout:
        texts[ctx.heldout[0]] = ctx.heldout[1]
    outputs = ((held.output + "\n") if held is not None else "") + res.output
    cases = cases_for(ids, texts, outputs, int(acfg.get("max_tests", 6)))
    checks = _judge_checks(ctx)
    if checks:   # L56: show what IS on the page; no terminal colour codes (they cost tokens)
        from .testlint import role_inventory, strip_ansi
        inv = role_inventory(outputs)
        for c in cases:
            c["message"] = strip_ansi(c["message"]) + (f"\n{inv}" if inv else "")
    ctx.run.event("arbiter", f"{len(ids)} acceptance test(s) still failing after two checks — judging test vs requirement")
    try:
        verdicts = judge(ctx.gw, (ROOT / "prompts" / "arbiter.md").read_text(encoding="utf-8"),
                         ctx.request, ctx.req["criteria"], cases)
    except Exception as e:
        ctx.run.event("arbiter", f"unavailable ({str(e)[:80]}) — continuing with fix-ups")
        return False
    by_id = {c["id"]: c for c in cases}
    if checks:   # L56: code_wrong on a test that asks for what the request never states → test_wrong (repair)
        from .testlint import override
        verdicts = override(verdicts, {c["id"]: c.get("body") or "" for c in cases}, checks)
        for v in verdicts:
            if v.get("override"):
                ctx.run.event("arbiter", f"judge check: {v['test'].split(' > ')[-1][:70]} → test_wrong ({v['override'][13:110]})")
    _write(ctx.run.dir / "arbiter.json", {"cases": cases, "verdicts": verdicts})
    wrong = [v for v in verdicts if v.get("verdict") == "test_wrong" and by_id.get(v["test"], {}).get("file")]
    vis_code = [v for v in verdicts if v.get("verdict") == "code_wrong"
                and by_id.get(v["test"], {}).get("file") == ctx.visible_test]
    ctx.arbiter_hints = [f"- {v['test']}: {v.get('reason', '')}" for v in vis_code]   # held-out stays sealed
    repaired = []
    tprompt = (ROOT / "prompts" / "tester.md").read_text(encoding="utf-8").split("OUTPUT FORMAT")[0]
    (ctx.run.dir / "disputed").mkdir(exist_ok=True)
    for path in dict.fromkeys(by_id[v["test"]]["file"] for v in wrong):
        mine = [v for v in wrong if by_id[v["test"]]["file"] == path]
        _write(ctx.run.dir / "disputed" / Path(path).name, texts[path])           # the original, for the trail
        new = repair(ctx.gw, tprompt, ctx.request, ctx.req["criteria"], path, texts[path], mine)
        if not new:
            ctx.run.event("arbiter", f"repair of {Path(path).name} rejected (missing criteria or no file) — kept")
            continue
        if ctx.heldout and path == ctx.heldout[0]:
            ctx.heldout = (path, new)
            (ctx.run.dir / "heldout").mkdir(exist_ok=True)
            _write(ctx.run.dir / "heldout" / f"repaired-{Path(path).name}", new)
        else:
            (ctx.repo / path).write_text(new, encoding="utf-8")
            _commit(ctx, "test: repair acceptance tests the arbiter judged wrong against the criteria")
        repaired += [v["test"] for v in mine]
    ctx.run.state["arbiter"] = [{"test": v["test"], "verdict": v.get("verdict"), "reason": v.get("reason", ""),
                                 "repaired": v["test"] in repaired} for v in verdicts]
    n = lambda w: sum(v.get("verdict") == w for v in verdicts)  # noqa: E731
    summary = (f"{n('test_wrong')} test(s) wrong ({len(repaired)} repaired), {n('code_wrong')} code wrong, "
               f"{n('unclear')} unclear")
    ctx.run.handoff("arbiter", "client criteria + failing acceptance tests + failure messages (no code)",
                    "\n".join(f"- {v['test']}: {v.get('verdict')} — {v.get('reason', '')}" for v in verdicts),
                    "Repairs tests that ask for more than the client did; never waives a test. Code still decides.")
    ctx.run.event("arbiter", summary)
    return bool(repaired)


def _failing_why(ctx: Ctx, res, held) -> None:
    """Story 35, display only (zero tokens): for each acceptance test still failing, how it failed and what the
    page showed, so a person can judge 'stretch test or real defect' on the dashboard. Never changes the outcome:
    the scorecard showed 'couldn't find element' is as common for real defects as for over-asking tests."""
    from .testlint import FAILURE_KINDS, failure_kind, reliable_flags, role_inventory, strip_ansi
    ids = acceptance_failures(res, held)
    if not ids:
        return
    texts = {}
    if ctx.visible_test and (ctx.repo / ctx.visible_test).exists():
        texts[ctx.visible_test] = (ctx.repo / ctx.visible_test).read_text(encoding="utf-8", errors="replace")
    if ctx.heldout:
        texts[ctx.heldout[0]] = ctx.heldout[1]
    outputs = ((held.output + "\n") if held is not None else "") + res.output
    request = ctx.request + "\n" + "\n".join(c.get("text", "") for c in (ctx.req or {}).get("criteria", []))
    verdict = {a["test"]: a for a in ctx.run.state.get("arbiter") or []}
    rows = []
    for c in cases_for(ids, texts, outputs, int((ctx.cfg.get("arbiter") or {}).get("why_max", 20))):
        msg = strip_ansi(c["message"])
        kind = failure_kind(msg)
        a = verdict.get(c["id"]) or {}
        rows.append({"test": c["id"], "heldout": bool(ctx.heldout and c.get("file") == ctx.heldout[0]),
                     "kind": kind, "label": FAILURE_KINDS.get(kind, ""),
                     "flags": reliable_flags(c.get("body") or "", request),
                     "arbiter": a.get("verdict", ""), "excerpt": " ".join(msg.split())[:300]})
    ctx.run.state["failing_why"] = {"tests": rows, "page": role_inventory(outputs)}
    n = {k: sum(r["kind"] == k for r in rows) for k in FAILURE_KINDS}
    ctx.run.event("verify", f"why tests fail: {n['not_found']} couldn't find an element, {n['value']} wrong value, "
                            f"{n['crash']} crashed; {sum(bool(r['flags']) for r in rows)} likely ask for more "
                            f"than the request (display only)")


def _waivable(ctx: Ctx) -> set:
    """Tests already failing at the start don't count against this feature (L34) — EXCEPT the factory's own
    acceptance tests: after a restart, an earlier attempt's unmet acceptance test must still be met (no
    laundering through a restart)."""
    rx = re.compile(r"(?i)(factory[-_]?acceptance|factory[-_]?heldout)")
    return {n for n in ctx.baseline_failing if not rx.search(n)}


def _verify(ctx: Ctx, runs: list) -> None:
    """Story 9: criterion → tests → result table (zero tokens). Goes to verification.md, state and the PR."""
    from .verifier import to_markdown, verify
    texts = {}
    if ctx.visible_test and (ctx.repo / ctx.visible_test).exists():
        texts[ctx.visible_test] = (ctx.repo / ctx.visible_test).read_text(encoding="utf-8", errors="replace")
    if ctx.heldout:
        texts[ctx.heldout[0]] = ctx.heldout[1]
    for f in gitops.run(["git", "diff", "--name-only", ctx.base_sha], ctx.repo).output.split():
        if f not in texts and (ctx.repo / f).exists() and ctx.brief and f in _test_like(ctx, f):
            texts[f] = (ctx.repo / f).read_text(encoding="utf-8", errors="replace")
    rows = verify(ctx.req.get("criteria", []), texts, runs)
    arb = ctx.run.state.get("arbiter") or []
    _write(ctx.run.dir / "verification.md", to_markdown(rows) + ("\n## Arbiter (test or code?)\n" + "\n".join(
        f"- {'🔧 repaired' if a['repaired'] else '·'} **{a['verdict']}** {a['test']} — {a['reason']}" for a in arb)
        + "\n" if arb else ""))
    ctx.run.state["verification"] = [{k: r[k] for k in ("id", "status", "evidence")} for r in rows]
    n = sum(r["status"] == "proven" for r in rows)
    ctx.run.handoff("verifier", "criteria + acceptance tests + final test run", to_markdown(rows),
                    "Every criterion needs a passing test as evidence; unproven ones are reported, not hidden.")
    ctx.run.event("verify", f"{n} of {len(rows)} criteria proven by passing tests"
                  + (f"; unproven: {', '.join(r['id'] for r in rows if r['status'] == 'unproven')}"
                     if any(r["status"] == "unproven" for r in rows) else ""))


def _test_like(ctx: Ctx, f: str) -> list[str]:
    from .scout import TEST_HINT
    import re as _re
    hint = _re.compile(ctx.stack.test_hint) if ctx.stack and ctx.stack.test_hint else TEST_HINT
    return [f] if (hint.search(f) or TEST_HINT.search(f)) else []


def _park_unmet_tests(ctx: Ctx) -> bool:
    """L23/L34: a partial run must not leave failing tests in the repo — the next feature (or run) would start
    RED and could never be proven. Park the Tester's file, and any NEW test file this run added that still
    fails, in the run folder (audit trail) with a normal commit (no reset: pushed branches stay fast-forward).
    Tests that existed at the start are never touched."""
    res = _tests(ctx)
    if res.ok:
        return False
    files = {_split_test_id(n)[0] for n in failing_of(res)}
    if ctx.visible_test:
        files.add(ctx.visible_test)
    added = set(gitops.run(["git", "diff", "--name-only", "--diff-filter=A", ctx.base_sha], ctx.repo).output.split())
    park = sorted(f for f in files if f in added and (ctx.repo / f).is_file())   # NEW test files only
    if not park:
        return False   # failing tests inside old files stay; the next run counts them as "already failing"
    (ctx.run.dir / "parked").mkdir(exist_ok=True)
    for f in park:
        _write(ctx.run.dir / "parked" / Path(f).name, (ctx.repo / f).read_text(encoding="utf-8", errors="replace"))
        (ctx.repo / f).unlink()
    _commit(ctx, "test: park unmet acceptance tests (kept in the factory run folder)")
    after = _tests(ctx)
    ctx.run.set_tests(after)
    ctx.run.event("final", f"parked {', '.join(park)} → suite now {after.summary()}")
    return True


from . import delivery, quality  # noqa: E402,F401  — registers checkout/deliver and ui_check/review
