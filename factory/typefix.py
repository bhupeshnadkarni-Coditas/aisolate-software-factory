"""TYPE AUTO-FIX — repair a coder's library mistakes in code, before a whole attempt is thrown away (L53). 0 tokens.

Bakeoff + smoke run 20261211: an attempt rejected for ONE type error cost 8–17k tokens to redo. Most were
mechanical:
  - a component the library does not have (`Heading`, `Typography`) → rename via the pack's `autofix.aliases`
    (e.g. Heading → Text), or a near-certain spelling match;
  - a prop the component does not take, or a value outside its allowed set (`style` on Text, `as="h3"`,
    `gap="lg"`) → drop that prop, so the component uses its default.
tsc reports both at an exact line and column. A repaired file must still pass EVERY gate (type check, tests,
ratchet), so a repair that removes something the feature needed is rejected like any other change.

Modes (factory.yaml efficiency.type_autofix): off | shadow | on.
  shadow = repair, run the gates, record whether it WOULD have been kept and the tokens it would have saved,
           then put the coder's files back and reject as usual. Costs time (1–4 type checks + 1 test run per
           type-error rejection), never tokens. The evidence for turning it on.
"""
from __future__ import annotations

import difflib
import re
from pathlib import Path

JSX_SUFFIXES = (".tsx", ".jsx")
_PROP_CODES = {"TS2322", "TS2353", "TS2769"}


def flatten_members(text: str, pkg: str, exported: frozenset[str], member_aliases: dict[str, str]) -> tuple[str, list[str]]:
    """`<Table.Row>` where the library exports `TableRow` (no compound components; smoke run 20261211-094538 lost
    18k tokens on Table.Header / Table.Row / Table.HeaderCell). X must be imported from `pkg`; X+Y must exist,
    else X+member_aliases[Y] (HeaderCell → Head = TableHead). The flat name is added to the import."""
    m = re.search(r"import\s*\{([^}]*)\}\s*from\s*(['\"])" + re.escape(pkg) + r"\2", text)
    if not m:
        return text, []
    imported = {n.split(" as ")[-1].strip() for n in m.group(1).split(",") if n.strip()}
    notes, add = [], []
    for x, y in sorted(set(re.findall(r"</?([A-Z]\w*)\.([A-Z]\w*)", text))):
        if x not in imported:
            continue
        flat = next((c for c in (x + y, x + member_aliases.get(y, "\0")) if c in exported), None)
        if not flat:
            continue
        text = re.sub(rf"(</?){x}\.{y}(?![\w$])", rf"\g<1>{flat}", text)
        add.append(flat)
        notes.append(f"{x}.{y} → {flat}")
    if add:
        names = list(dict.fromkeys([n.strip() for n in m.group(1).split(",") if n.strip()] + add))
        text = text[:m.start()] + f"import {{ {', '.join(names)} }} from {m.group(2)}{pkg}{m.group(2)}" + text[m.end():]
    return text, notes


def rename_missing(text: str, pkg: str, exported: frozenset[str], aliases: dict[str, str]) -> tuple[str, list[str]]:
    """Names imported from `pkg` that it does not export → alias (or a unique ≥0.85 spelling match). The name is
    replaced in the import and as a JSX tag / member (word-bounded); a duplicate import name is dropped."""
    notes = []
    pat = re.compile(r"import\s*\{([^}]*)\}\s*from\s*(['\"])" + re.escape(pkg) + r"\2")
    for m in list(pat.finditer(text)):
        names = [n.strip() for n in m.group(1).split(",") if n.strip()]
        for raw in names:
            name = raw.split(" as ")[0].strip()
            if name in exported:
                continue
            to = aliases.get(name)
            if not to or to not in exported:
                close = difflib.get_close_matches(name, sorted(exported), n=2, cutoff=0.85)
                to = close[0] if len(close) == 1 else None
            if not to:
                continue
            # only the import specifier and JSX tags — never text, strings or other identifiers ("Title" column)
            text = re.sub(rf"(</?){re.escape(name)}(?=[\s>/.])", rf"\g<1>{to}", text)
            text = pat.sub(lambda mm: mm.group(0).replace(mm.group(1), re.sub(
                rf"(?<![\w$]){re.escape(name)}(?![\w$])", to, mm.group(1))), text)
            notes.append(f"{name} → {to} ({pkg} has no {name})")
    if notes:   # `import { Text, Text }` after a rename → keep one
        def dedupe(mm: re.Match) -> str:
            seen = list(dict.fromkeys(n.strip() for n in mm.group(1).split(",") if n.strip()))
            return f"import {{ {', '.join(seen)} }} from {mm.group(2)}{pkg}{mm.group(2)}"
        text = pat.sub(dedupe, text)
    return text, notes


def _attr_span(line: str, col: int) -> tuple[int, int] | None:
    """[start, end) of the JSX attribute `name=value` starting at 0-based `col` (value: "…", '…', {…})."""
    m = re.match(r"([A-Za-z_][\w-]*)\s*=\s*", line[col:])
    if not m:
        return None
    i = col + m.end()
    if i >= len(line):
        return None
    if line[i] in "\"'":
        j = line.find(line[i], i + 1)
        return (col, j + 1) if j > 0 else None
    if line[i] == "{":
        depth = 0
        for j in range(i, len(line)):
            depth += {"{": 1, "}": -1}.get(line[j], 0)
            if depth == 0:
                return col, j + 1
    return None


def drop_bad_props(repo: Path, raw: str, fresh: list[str], changed: list[str]) -> list[str]:
    """For each NEW prop-type error in a changed JSX file whose column points at `name=…`, remove that attribute."""
    from .typecheck import TS_ERR
    want = set(fresh)
    edits: dict[str, list[tuple[int, int]]] = {}
    for m in TS_ERR.finditer(raw):
        f = m["file"].strip().replace("\\", "/")
        key = f"{f}: {m['code']}: {m['msg'].strip()}"
        if key in want and m["code"] in _PROP_CODES and f in changed and f.endswith(JSX_SUFFIXES):
            edits.setdefault(f, []).append((int(m["line"]) - 1, int(m["col"]) - 1))
    notes = []
    for f, spots in edits.items():
        p = repo / f
        lines = p.read_text(encoding="utf-8").split("\n")
        for ln, col in sorted(set(spots), reverse=True):   # bottom-right first: earlier positions stay valid
            if ln >= len(lines):
                continue
            span = _attr_span(lines[ln], col)
            if not span:
                continue
            a, b = span
            removed = lines[ln][a:b]
            lines[ln] = (lines[ln][:a].rstrip(" ") + " " + lines[ln][b:].lstrip(" ")).rstrip()
            lines[ln] = re.sub(r"\s+(/?>)", r"\1", lines[ln]) if lines[ln].rstrip().endswith((">", "/>")) else lines[ln]
            notes.append(f"{f}:{ln + 1} dropped {removed[:60]}")
        p.write_text("\n".join(lines), encoding="utf-8")
    return notes


def repair(repo: Path, changed: list[str], packs: list[tuple[str, dict, dict]], typecheck_fresh,
           rounds: int = 3) -> list[str]:
    """Rename missing names, then drop bad props, re-checking types between rounds. Returns what was changed
    (empty = nothing it could fix). `typecheck_fresh()` → (raw output, new errors)."""
    from .preflight import exported_names
    notes: list[str] = []
    jsx = [f for f in changed if f.endswith(JSX_SUFFIXES + (".ts", ".js")) and (repo / f).is_file()]
    for _ in range(rounds):
        step = []
        for f in jsx:
            p = repo / f
            text = p.read_text(encoding="utf-8")
            for pkg, aliases, member_aliases in packs:
                exported = exported_names(repo, pkg)
                if exported:
                    text, n = rename_missing(text, pkg, exported, aliases)
                    text, n2 = flatten_members(text, pkg, exported, member_aliases)
                    step += [f"{f}: {x}" for x in n + n2]
            if step:
                p.write_text(text, encoding="utf-8")
        raw, fresh = typecheck_fresh()
        if not fresh:
            return notes + step
        step += drop_bad_props(repo, raw, fresh, changed)
        if not step:
            return notes
        notes += step
    return notes   # the caller re-runs every gate: errors still left reject the attempt as usual
