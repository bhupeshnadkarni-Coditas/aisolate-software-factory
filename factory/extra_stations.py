"""EXTRA STATIONS (Story 36, L58) — agents declared in factory.yaml, not coded.

A researcher, prioritizer, domain expert, security reviewer… is one entry under `extra_stations:` plus a
prompt file, and its name placed in `pipeline:` where it should run (after `scout`):

    extra_stations:
      researcher:
        prompt: prompts/extra/researcher.md   # what this agent does (plain words)
        model: default                        # model group: default | review | fast | vision
        to: [brief, coder]                    # who reads its note (brief = analyst, planner, tester)
        files: [docs/domain-glossary.md]      # optional reference documents it may read
        max_tokens: 2000                      # room for hidden reasoning; the note itself is max_words
    pipeline: [scout, researcher, checkout, baseline, analyst, ...]

The station sees what exists at its point in the line (request, codebase brief, criteria, plan, earlier
notes, its files) and writes ONE short note. The note is advice, never a requirement: later agents get it
under a heading that says so. A failed extra station is skipped — it never stops the run.
Cost: one model call per feature where it is listed (~1.5-3k tokens); none when it is not in `pipeline:`.
"""
from __future__ import annotations

from pathlib import Path

from .config import ROOT

GUARD = ("\n\n---\nRules for every extra station: your note is ADVICE for the team that builds this, not a "
         "requirement. Never add features, screens or rules the client did not ask for, and never narrow "
         "what the client asked for. Mark anything you are unsure of as \"(assumption)\". You cannot browse the "
         "web: use only what you are given and what you reliably know. Plain bullet points, at most {words} "
         "words, no code.")
NOTE_CAP = 2500     # characters of one note that later agents see
FILE_CAP = 6000     # characters of one reference file the station reads
TARGETS = {"brief", "coder"}


def specs(cfg: dict) -> dict:
    return {k: v for k, v in (cfg.get("extra_stations") or {}).items() if isinstance(v, dict)}


def problems(cfg: dict, builtin: set) -> list[str]:
    """Configuration mistakes, found before the run starts (so a typo never wastes a run)."""
    out, sp = [], specs(cfg)
    line = list(cfg.get("pipeline") or [])
    for name in line:
        if name not in builtin and name not in sp:
            out.append(f"unknown station {name!r} in pipeline (built in: {', '.join(sorted(builtin))}; "
                       f"declared under extra_stations: {', '.join(sp) or 'none'})")
    for name, s in sp.items():
        if name in builtin:
            out.append(f"extra station {name!r} has the name of a built-in station — pick another name")
        if name not in line:
            continue
        if "scout" in line and line.index(name) < line.index("scout"):
            out.append(f"extra station {name!r} must come after scout (it reads the codebase brief)")
        p = s.get("prompt")
        if not p or not (ROOT / p).is_file():
            out.append(f"extra station {name!r}: prompt file {p!r} not found")
        bad = set(s.get("to") or []) - TARGETS
        if bad:
            out.append(f"extra station {name!r}: 'to' may only list {sorted(TARGETS)}, not {sorted(bad)}")
    return out


def _read(ctx, rel: str) -> str:
    for base in (ctx.repo, ROOT):
        f = (base / rel)
        if f.is_file():
            return f.read_text(encoding="utf-8", errors="replace")[:FILE_CAP]
    return ""


def _inputs(ctx, s: dict) -> str:
    parts = [f"# Client request\n{ctx.request}"]
    crit = (ctx.req or {}).get("criteria") or []
    if crit:
        parts.append("# Acceptance criteria (already agreed)\n" + "\n".join(f"- {c['id']}: {c['text']}" for c in crit))
    if ctx.tasks:
        parts.append("# Plan (already made)\n" + "\n".join(f"{t['id']}. {t['title']} — {t.get('description', '')}"
                                                       for t in ctx.tasks))
    for rel in s.get("files") or []:
        txt = _read(ctx, rel)
        parts.append(f"# Reference document: {rel}\n{txt}" if txt else f"# Reference document: {rel}\n(not found)")
    if ctx.brief is not None:   # includes notes from earlier extra stations
        parts.append(ctx.brief.to_markdown(int(s.get("brief_lines", 60))))
    return "\n\n".join(parts)


def run(ctx, name: str) -> None:
    """Run one declared station: one model call, one note, never fatal."""
    s = specs(ctx.cfg)[name]
    ctx.run.event(name, f"extra station: {s.get('title') or name} is reading the request and the codebase")
    ctx.cfg.setdefault("roles", {}).setdefault(name, s.get("model", "default"))  # tokens show up as this role
    words = int(s.get("max_words", 200))
    try:
        system = (ROOT / s["prompt"]).read_text(encoding="utf-8") + GUARD.format(words=words)
        msgs = [{"role": "system", "content": system}, {"role": "user", "content": _inputs(ctx, s)}]
        limit = int(s.get("max_tokens", 2000))   # thinking models spend much of this on hidden reasoning (L58)
        note = ctx.gw.chat(name, msgs, max_tokens=limit).strip()
        if not note:   # all of it went on thinking: one retry with twice the room
            ctx.run.event(name, f"empty reply (the model used its {limit} tokens thinking) — one retry with {2 * limit}")
            note = ctx.gw.chat(name, msgs, max_tokens=2 * limit).strip()
    except Exception as e:   # an optional agent must never stop the factory
        ctx.run.event(name, f"extra station skipped ({str(e)[:100]}) — the run continues without its note")
        return
    if not note:
        ctx.run.event(name, "extra station returned nothing — skipped")
        return
    note = note[:NOTE_CAP]
    to = list(s.get("to") or ["brief", "coder"])
    entry = {"name": name, "title": s.get("title") or name.replace("_", " "), "text": note, "to": to}
    if "brief" in to and ctx.brief is not None:
        ctx.brief.notes.append(entry)
    ctx.run.state.setdefault("extra_notes", []).append(entry)
    (ctx.run.dir / f"notes-{name}.md").write_text(f"# {entry['title']}\n\n{note}\n", encoding="utf-8")
    ctx.run.handoff(name, "request + codebase brief" + (" + criteria" if (ctx.req or {}).get("criteria") else "")
                    + (" + plan" if ctx.tasks else "") + "".join(f" + {f}" for f in s.get("files") or []),
                    note, f"Declared in factory.yaml (extra_stations.{name}); read by: {', '.join(to)}. Advice, not requirements.")
    ctx.run.event(name, f"note written ({len(note.split())} words) → {', '.join(to)}")


def coder_text(ctx) -> str:
    """Notes addressed to the coder, for its task text."""
    out = [f"\n# Advice from the {n['title']} (not requirements; the request and criteria decide)\n{n['text']}\n"
           for n in ctx.run.state.get("extra_notes") or [] if "coder" in n.get("to", [])]
    return "".join(out)
