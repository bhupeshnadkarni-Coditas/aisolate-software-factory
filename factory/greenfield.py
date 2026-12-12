"""GREENFIELD — start from a requirements document instead of a codebase.

  read_document   : .md / .txt / .pdf / .docx → plain text (no AI)
  scaffold        : new repo from a template in templates/projects/<name> (tests, lint, CI already
                    wired — cheaper and safer than letting a model invent a project structure)
  plan_backlog    : ONE AI call splits the document into small, ordered, self-contained features
  run_backlog     : builds the features one by one; each is a full factory run (own branch / PR)
"""
from __future__ import annotations

import copy
import json
import shutil
import time
from pathlib import Path

import yaml

from .config import ROOT

RUNS_DIR = ROOT / "runs"
from .llm import Gateway
from .shell import run

TEMPLATES = ROOT / "templates" / "projects"


def read_document(path: str | Path) -> str:
    p = Path(path)
    suffix = p.suffix.lower()
    if suffix == ".pdf":
        from pypdf import PdfReader
        return "\n\n".join((pg.extract_text() or "") for pg in PdfReader(str(p)).pages)
    if suffix == ".docx":
        import docx
        d = docx.Document(str(p))
        parts = [para.text for para in d.paragraphs]
        for t in d.tables:  # requirements often live in tables
            parts += [" | ".join(c.text.strip() for c in row.cells) for row in t.rows]
        return "\n".join(parts)
    return p.read_text(encoding="utf-8", errors="replace")


def scaffold(cfg: dict, template: str, dest: Path) -> dict:
    """Create a new project from a template; returns the template manifest (applied to cfg)."""
    src = TEMPLATES / template
    if not (src / "template.yaml").exists():
        raise RuntimeError(f"unknown template {template!r} (available: {', '.join(p.name for p in TEMPLATES.iterdir())})")
    if dest.exists() and any(dest.iterdir()):
        raise RuntimeError(f"{dest} is not empty — refusing to scaffold over existing work")
    manifest = yaml.safe_load((src / "template.yaml").read_text(encoding="utf-8"))
    shutil.copytree(src, dest, dirs_exist_ok=True, ignore=shutil.ignore_patterns("template.yaml", "node_modules", "bin", "obj", ".factory-results"))
    git = lambda *a: run(["git", *a], dest)  # noqa: E731
    git("init", "-q", "-b", "main")
    if manifest.get("setup_cmd"):
        for attempt in range(1, 4):   # venue Wi-Fi: a dropped connection (ECONNRESET) must not end the day (L29)
            r = run(manifest["setup_cmd"], dest, timeout=900)
            if r.ok:
                break
            print(f"[scaffold] setup attempt {attempt} failed: {r.output.strip().splitlines()[-1][:120] if r.output.strip() else ''}",
                  flush=True)
            time.sleep(10 * attempt)
        else:
            raise RuntimeError(f"template setup failed after 3 attempts: {r.output[-300:]}")
    git("add", "-A")
    git("-c", "user.name=software-factory", "-c", "user.email=factory@localhost",
        "commit", "-q", "-m", f"chore: scaffold from template {template}")
    apply_manifest(cfg, manifest)
    publish_repo(cfg, dest)
    return manifest


def publish_repo(cfg: dict, dest: Path) -> str:
    """A brand-new project gets its own GitHub repo, so delivery can branch, push and open PRs (organiser ask:
    show pull/push/branch/PR practice). Only when delivery.mode is github AND delivery.new_repo.create is true.

    delivery:
      new_repo: {create: true, owner: my-org-or-user, visibility: private, name: "",  # "" = folder name
                 secrets: {SUNSET_NPM_TOKEN: "${SUNSET_NPM_TOKEN}"}}                # CI secrets from .env
    """
    from .config import expand
    d = cfg.get("delivery") or {}
    nr = d.get("new_repo") or {}
    if d.get("mode") != "github" or not nr.get("create"):
        return ""
    name = nr.get("name") or dest.name
    full = f"{nr['owner']}/{name}" if nr.get("owner") else name
    vis = "--public" if nr.get("visibility") == "public" else "--private"
    r = run(["gh", "repo", "create", full, vis, "--source", str(dest), "--remote", d.get("remote", "origin"),
             "--push", "--description", "Built by the Aisolate software factory"], dest, timeout=180)
    if not r.ok:   # never end the run over this: keep building, commits stay local
        print(f"[scaffold] WARNING: could not create GitHub repo {full} ({r.output.strip()[-200:]}) — "
              "continuing with local commits (delivery.mode → none)", flush=True)
        cfg["delivery"]["mode"] = "none"
        return ""
    url = next((ln for ln in r.output.split() if ln.startswith("https://github.com/")), full)
    print(f"[scaffold] GitHub repo created: {url}", flush=True)
    for key, val in expand(nr.get("secrets") or {}).items():
        if not val:
            print(f"[scaffold] secret {key} skipped — not set in .env", flush=True)
            continue
        s = run(["gh", "secret", "set", key, "--repo", full, "--body", val], dest, timeout=60)
        print(f"[scaffold] CI secret {key}: {'set' if s.ok else 'FAILED ' + s.output.strip()[-120:]}", flush=True)
    return url


def apply_manifest(cfg: dict, manifest: dict) -> None:
    for section in ("target", "ui", "gates"):
        cfg.setdefault(section, {}).update(manifest.get(section, {}) or {})


def plan_backlog(cfg: dict, text: str, log_dir: Path) -> dict:
    gw = Gateway(cfg, log_dir / "llm_calls.jsonl")
    n = cfg["budgets"].get("max_features", 6)
    nq = int((cfg.get("questions") or {}).get("backlog_max", 5))
    prompt = (ROOT / "prompts" / "backlog.md").read_text(encoding="utf-8").replace("{max_features}", str(n)) \
        .replace("{max_questions}", str(nq))
    try:
        out = gw.chat_json("analyst", [{"role": "system", "content": prompt},
                                       {"role": "user", "content": f"# Requirements document\n{text[:60000]}"}])
        feats = [f for f in out.get("features", []) if isinstance(f, dict) and f.get("request")][:n]
        if not feats:
            raise ValueError("no features")
        for i, f in enumerate(feats, 1):
            f["id"] = f.get("id") or f"F{i}"
            f.setdefault("title", f["request"].splitlines()[0][:60])
        out["features"] = feats
    except Exception as e:  # fallback: the whole document is one feature
        out = {"product": "", "stack": "", "deferred": [], "note": f"fallback ({e})",
               "features": [{"id": "F1", "title": "Build the requirements", "request": text[:20000]}]}
    out["tokens"] = dict(gw.totals)
    return out


def run_backlog(cfg: dict, doc_path: str, template: str | None = None, new_project: str | None = None):
    from .pipeline import run_factory
    stamp = time.strftime("%Y%m%d-%H%M%S")
    bdir = ROOT / "runs" / f"backlog-{stamp}"
    bdir.mkdir(parents=True, exist_ok=True)
    text = read_document(doc_path)
    (bdir / "requirements.txt").write_text(text, encoding="utf-8")
    print(f"[backlog] read {len(text):,} characters from {doc_path}", flush=True)
    if new_project:
        dest = (ROOT / new_project).resolve()
        dest.mkdir(parents=True, exist_ok=True)
        print(f"[backlog] scaffolding {dest} from template {template}", flush=True)
        scaffold(cfg, template or "react-sunset", dest)
        cfg["target"]["repo"] = str(dest)
    elif template:  # existing repo built from a known template: reuse its commands
        apply_manifest(cfg, yaml.safe_load((TEMPLATES / template / "template.yaml").read_text(encoding="utf-8")))
    backlog, earlier = None, {}
    if "start_feature" in (cfg.get("backlog") or {}):   # explicit restart: reuse the SAME feature split
        for old in sorted(RUNS_DIR.glob("backlog-*"), key=lambda p: p.stat().st_mtime, reverse=True):
            if old != bdir and (old / "requirements.txt").exists() and (old / "backlog.json").exists() \
                    and (old / "requirements.txt").read_text(encoding="utf-8") == text:
                backlog = json.loads((old / "backlog.json").read_text(encoding="utf-8"))
                prev = json.loads((old / "progress.json").read_text(encoding="utf-8")) if (old / "progress.json").exists() else {}
                earlier = {f["id"]: f for f in prev.get("features", [])}
                print(f"[backlog] restart: reusing the feature split from {old.name}", flush=True)
                break
    if backlog is None:
        backlog = plan_backlog(cfg, text, bdir)
    (bdir / "backlog.json").write_text(json.dumps(backlog, indent=2), encoding="utf-8")
    feats = backlog["features"]
    print(f"[backlog] {len(feats)} feature(s): " + "; ".join(f"{f['id']} {f['title']}" for f in feats), flush=True)
    _progress(bdir, feats, [])                          # the dashboard shows the split before anything is asked
    review_backlog(cfg, backlog, bdir)
    if backlog.get("clarify", {}).get("asked"):
        cfg.setdefault("status", {})["backlog_reviewed"] = True
    rows = []
    start = int((cfg.get("backlog") or {}).get("start_feature", 1))
    from . import control
    for i, f in enumerate(feats, 1):
        if i < start:   # restart: show what the earlier attempt achieved, not just "skipped"
            e = earlier.get(f["id"], {})
            done = e.get("status") if e.get("status") not in (None, "waiting", "running") else ""
            rows.append({"id": f["id"], "title": f["title"],
                         "outcome": f"{done} (earlier run)" if done else "skipped (restart from a later feature)",
                         "run": e.get("run", ""), "tokens": e.get("tokens", 0), "pr": e.get("pr", "")})
            continue
        if control.flag("stop"):
            rows.append({"id": f["id"], "title": f["title"], "outcome": "not started (operator stop & deliver)",
                         "run": "", "tokens": 0, "pr": ""})
            _progress(bdir, feats, rows)
            continue
        _progress(bdir, feats, rows, running=i)
        print(f"\n[backlog] ===== feature {i}/{len(feats)}: {f['id']} {f['title']} =====", flush=True)
        fcfg = copy.deepcopy(cfg)
        fcfg.setdefault("status", {})["backlog"] = f"feature {i} of {len(feats)} · {f['title']}"
        fcfg["status"]["feature_id"] = str(f["id"])
        r = run_factory(fcfg, f["request"])
        tok = r.state.get("tokens", {})
        rows.append({"id": f["id"], "title": f["title"], "outcome": r.state.get("outcome"), "run": r.id,
                     "tokens": tok.get("prompt_tokens", 0) + tok.get("completion_tokens", 0),
                     "pr": r.state.get("pr", "")})
        _write_summary(bdir, backlog, rows)
        _progress(bdir, feats, rows)
    _write_summary(bdir, backlog, rows)
    return bdir, rows


class _BacklogRun:
    """Just enough of a Run for control.ask_batch at backlog stage (there is no feature run yet)."""
    def __init__(self, bdir: Path):
        self.id, self.dir = bdir.name, bdir

    def event(self, station: str, message: str) -> None:
        print(f"[backlog] {message}", flush=True)
        with (self.dir / "events.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.strftime("%H:%M:%S"), "station": station, "message": message}) + "\n")

    def stuck(self, _what: str) -> None:
        pass


def review_backlog(cfg: dict, backlog: dict, bdir: Path) -> None:
    """Story 34 item 4: ONE review before feature 1 — the feature split, the high-impact assumptions and up to
    questions.backlog_max questions on one card. Answers that differ from the recommendation are appended to the
    requests of the features they affect (0 extra tokens here; each feature's Analyst reads them). Saved in
    backlog.json, so a restart (--start-feature) reuses them and never asks again."""
    from . import clarify
    qcfg = cfg.get("questions") or {}
    if backlog.get("clarify"):                           # restart: already reviewed
        return
    A = clarify.norm_assumptions(backlog.get("assumptions"))
    Q = clarify.norm_questions(backlog.get("questions"), int(qcfg.get("backlog_max", 5)))
    for a, raw in zip(A, [x for x in backlog.get("assumptions") or [] if (isinstance(x, str) and x.strip()) or
                                                                        (isinstance(x, dict) and str(x.get("text", "")).strip())]):
        a["features"] = [str(f) for f in (raw.get("features") or [])] if isinstance(raw, dict) else []
    log, clar_by = [], {}
    asked = bool(Q and qcfg.get("enabled", True) and qcfg.get("at_backlog", True))
    if asked:
        got = clarify.ask(_BacklogRun(bdir), Q, A, int(float(qcfg.get("backlog_wait_min", qcfg.get("wait_min", 2))) * 60),
                          "backlog", f"Before building {len(backlog['features'])} features")
        log, _ = clarify.decisions(Q, A, got)
        ids = [f["id"] for f in backlog["features"]]
        for q, d in zip(Q, log):
            if d["outcome"] == "changed by you":
                for fid in [f for f in q.get("features") or [] if f in ids] or ids:
                    clar_by.setdefault(fid, []).append(f"- {q['question']} → {d['answer']}")
        for d in log[len(Q):]:                           # changed assumptions
            a = next((x for x in A if x["id"] == d["id"]), {})
            for fid in [f for f in a.get("features") or [] if f in ids] or ids:
                clar_by.setdefault(fid, []).append(f"- Instead of assuming \"{d['question']}\": {d['answer']}")
    for f in backlog["features"]:
        if clar_by.get(f["id"]):
            f["request"] += "\n\n# Clarifications from the client\n" + "\n".join(clar_by[f["id"]])
    backlog["clarify"] = {"asked": asked, "assumptions": A, "questions": Q, "decisions": log, "corrected": [],
                          "applied_to": sorted(clar_by)}
    (bdir / "backlog.json").write_text(json.dumps(backlog, indent=2), encoding="utf-8")
    if asked:
        s = clarify.summary(backlog["clarify"])
        print(f"[backlog] clarity: asked {s['asked']} · answered {s['answered']} · defaulted {s['defaulted']}"
              + (f" · clarifications added to {', '.join(sorted(clar_by))}" if clar_by else ""), flush=True)


def _progress(bdir: Path, feats: list[dict], rows: list[dict], running: int = 0) -> None:
    """runs/backlog-*/progress.json — what the dashboard shows as the feature list."""
    done = {r["id"]: r for r in rows}
    out = []
    for i, f in enumerate(feats, 1):
        r = done.get(f["id"])
        out.append({"n": i, "id": f["id"], "title": f["title"],
                    "status": "running" if i == running else (r["outcome"] if r else "waiting"),
                    "run": (r or {}).get("run", ""), "tokens": (r or {}).get("tokens", 0), "pr": (r or {}).get("pr", "")})
    (bdir / "progress.json").write_text(json.dumps({"features": out}, indent=2), encoding="utf-8")


def _write_summary(bdir: Path, backlog: dict, rows: list[dict]) -> None:
    total = sum(r["tokens"] for r in rows) + sum((backlog.get("tokens") or {}).get(k, 0)
                                                for k in ("prompt_tokens", "completion_tokens"))
    lines = [f"# Backlog run — {backlog.get('product', '')}", "",
             f"**Features shipped:** {sum(r['outcome'] == 'success' for r in rows)} of {len(backlog['features'])} "
             f"· **tokens:** {total:,}", "",
             "| Feature | Outcome | Tokens | Run | PR |", "|---|---|---|---|---|",
             *[f"| {r['id']} {r['title']} | {r['outcome']} | {r['tokens']:,} | {r['run']} | {r['pr']} |" for r in rows],
             "", "## Deferred (out of scope per the document)",
             *([f"- {d}" for d in backlog.get("deferred", [])] or ["- none"])]
    (bdir / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
