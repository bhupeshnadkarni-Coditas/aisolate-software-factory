"""Import checks: zero tokens, plain code (efficiency.import_checks).

A test file that imports a package the project does not have can NEVER pass, whatever the coder does,
and the coder may not edit it (it is protected). Run 20261210-210915 burned five coder attempts on
`import { SunsetProvider } from "scope/sunset"` (the package is `@scope/sunset-ui`) (L43).
The same check runs on the coder's changed files: a name the library does not export is reported
exactly ("Tabel is not exported — did you mean Table?") before any test runs (L46).

Order: (1) a near-miss package name is rewritten in code when exactly one declared package matches and
it exports every imported name; (2) only what is still broken goes to the Tester's repair call.
Relative imports ("../pages/Expenses") are left alone: a test may import a module the coder has not
written yet. That is a normal RED (L24). Covered: JavaScript/TypeScript. Other stacks: nothing flagged.
"""
from __future__ import annotations

import difflib
import json
import re
from functools import lru_cache
from pathlib import Path

JS_EXT = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts"}
_SPEC = re.compile(r"""(?:\bfrom\s*|\bimport\s*|\brequire\s*\(\s*|\bimport\s*\(\s*|\bvi\.mock\s*\(\s*|\bjest\.mock\s*\(\s*)["']([^"'\n]+)["']""")
_NAMED = re.compile(r"""\bimport\s+(?:type\s+)?(?:[\w$]+\s*,\s*)?\{([^}]*)\}\s*from\s*["']([^"'\n]+)["']""")
_BUILTIN_PREFIX = ("node:", "bun:", "virtual:", "/", ".", "~/", "@/", "#")
_NODE_BUILTINS = {"assert", "buffer", "child_process", "crypto", "events", "fs", "http", "https", "os", "path",
                  "process", "stream", "url", "util", "zlib", "timers", "worker_threads", "readline"}


def _package_of(spec: str) -> str:
    parts = spec.split("/")
    return "/".join(parts[:2]) if spec.startswith("@") else parts[0]


def workspace_dirs(repo: Path) -> list[Path]:
    """The repo root plus every package of a workspace (pnpm/npm/yarn: apps/web, apps/api, packages/x…)."""
    out = [repo]
    for pj in list(repo.glob("*/package.json")) + list(repo.glob("*/*/package.json")):
        if "node_modules" not in pj.parts and not any(p.startswith(".") for p in pj.relative_to(repo).parts):
            out.append(pj.parent)
    return out


def package_root(repo: Path, pkg: str) -> Path:
    """Where an installed package lives: the root node_modules, or a workspace package's own (pnpm)."""
    for d in workspace_dirs(repo):
        p = d / "node_modules" / pkg
        if p.exists():
            return p
    return repo / "node_modules" / pkg


def installed_js_packages(repo: Path) -> set[str]:
    names: set[str] = set()
    for d in workspace_dirs(repo):
        pj = d / "package.json"
        if not pj.exists():
            continue
        try:
            data = json.loads(pj.read_text(encoding="utf-8"))
            names.add(data.get("name") or "")   # workspace packages import each other by name
            for k in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
                names |= set((data.get(k) or {}).keys())
        except ValueError:
            pass
    names.discard("")
    return names


def _known(repo: Path, pkg: str, declared: set[str]) -> bool:
    return pkg in declared or package_root(repo, pkg).exists() or pkg in _NODE_BUILTINS


def exported_names(repo: Path, pkg: str) -> frozenset[str] | None:
    """Names the package's main type entry exports (None = can't tell: never flag names then)."""
    root = package_root(repo, pkg)
    try:
        meta = json.loads((root / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    exp = meta.get("exports")
    dot = exp.get(".") if isinstance(exp, dict) else None
    types = (dot.get("types") if isinstance(dot, dict) else None) or meta.get("types") or meta.get("typings")
    if not types or not (root / types).is_file():
        return None
    return _exports_in(str((root / types).resolve()), (root / types).stat().st_mtime)


@lru_cache(maxsize=32)
def _exports_in(path: str, _mtime: float) -> frozenset[str]:
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    if re.search(r"export\s*\*", text):   # re-exports another module wholesale: the list can't be known here
        return frozenset()                 # empty = "can't tell" → names are never flagged (no false alarms)
    names = set()
    for block in re.findall(r"export\s+(?:type\s+)?\{([^}]*)\}", text):
        block = re.sub(r"//[^\n]*", "", block)   # fastify.d.ts annotates its export list with // comments (12 Dec)
        for part in block.split(","):
            part = part.strip().removeprefix("type ").strip()
            if part:
                names.add(part.split(" as ")[-1].strip())
    names |= set(re.findall(r"export\s+(?:declare\s+)?(?:const|let|var|function|class|interface|type|enum)\s+([\w$]+)", text))
    return frozenset(n for n in names if n)


_TYPE_SUFFIX = r"(Props|Type|Types|Variant|Size|Options|Context|Api|Config|Tone|Sequence|State|Value)$"


def component_families(repo: Path, pkg: str, exclude: str = "") -> list[str]:
    """The package's component families, compact: PascalCase exports that are not types and not a sub-part of
    another export (Card, not CardHeader). Zero tokens to build; ~450 tokens for Sunset's 122 families.
    The coder kept guessing names that do not exist (`Heading`, `TextField`, `List`; L46, bakeoff 20261211);
    a rejected attempt cost 14–18k. `exclude` = regex of names to leave out (e.g. icon sets)."""
    names = exported_names(repo, pkg) or frozenset()
    comps = sorted(n for n in names if re.match(r"[A-Z][a-z]", n) and not re.search(_TYPE_SUFFIX, n)
                   and not (exclude and re.search(exclude, n)))
    return [n for n in comps if not any(n != p and n.startswith(p) for p in comps)]


def _named_imports(text: str) -> list[tuple[str, list[str]]]:
    out = []
    for block, spec in _NAMED.findall(text):
        names = [p.strip().removeprefix("type ").strip().split(" as ")[0].strip() for p in block.split(",")]
        out.append((spec, [n for n in names if n]))
    return out


def unresolved_imports(repo: Path, path: str, text: str) -> list[str]:
    """Third-party packages `text` imports that the project neither declares nor has installed."""
    if Path(path).suffix not in JS_EXT or not (repo / "package.json").exists():
        return []
    declared = installed_js_packages(repo)
    return sorted({_package_of(s) for s in _SPEC.findall(text)
                   if not s.startswith(_BUILTIN_PREFIX) and not _known(repo, _package_of(s), declared)})


def missing_names(repo: Path, path: str, text: str) -> list[str]:
    """'X (from pkg)' for named imports the (installed) package does not export, with a suggestion."""
    if Path(path).suffix not in JS_EXT:
        return []
    out = []
    for spec, names in _named_imports(text):
        if spec.startswith(_BUILTIN_PREFIX) or spec != _package_of(spec):   # subpaths: can't tell, don't flag
            continue
        exports = exported_names(repo, spec)
        if not exports:
            continue
        for n in names:
            if n not in exports:
                near = difflib.get_close_matches(n, list(exports), n=1, cutoff=0.6)
                out.append(f"{n} (from {spec}{'; did you mean ' + near[0] + '?' if near else ''})")
    return out


def problems(repo: Path, path: str, text: str) -> list[str]:
    """Everything that stops the file from loading: unknown packages and names a package doesn't export."""
    msgs = [f"imports package {p}, which this project does not have" for p in unresolved_imports(repo, path, text)]
    msgs += [f"imports {m}, which that package does not export" for m in missing_names(repo, path, text)]
    return msgs


def autofix(repo: Path, path: str, text: str) -> tuple[str, list[str]]:
    """Rewrite a near-miss import path ("scope/sunset" → "@scope/sunset-ui") when exactly one
    declared package is a close match to the WHOLE path AND it exports every name imported from it. Zero tokens."""
    if Path(path).suffix not in JS_EXT or not (repo / "package.json").exists():
        return text, []
    declared = installed_js_packages(repo)
    norm = lambda s: re.sub(r"[^a-z0-9]", "", s.lower())  # noqa: E731
    notes = []
    bad_specs = sorted({s for s in _SPEC.findall(text)
                        if not s.startswith(_BUILTIN_PREFIX) and not _known(repo, _package_of(s), declared)})
    for bad in bad_specs:
        nb = norm(bad)
        cands = [d for d in sorted(declared) if nb and (nb in norm(d) or norm(d) in nb
                                                        or difflib.SequenceMatcher(None, nb, norm(d)).ratio() >= 0.8)]
        if len(cands) != 1:
            continue
        good = cands[0]
        wanted = [n for spec, names in _named_imports(text) if spec == bad for n in names]
        exports = exported_names(repo, good)
        if wanted and (not exports or any(n not in exports for n in wanted)):
            continue
        text = re.sub(r"""(["'])""" + re.escape(bad) + r"""\1""", lambda m: f"{m.group(1)}{good}{m.group(1)}", text)
        notes.append(f"{bad} → {good}")
    return text, notes


def import_problems(repo: Path, files: dict[str, str]) -> dict[str, list[str]]:
    """{path: [missing packages]} for every file with an unresolvable third-party import."""
    return {p: m for p, t in files.items() if (m := unresolved_imports(repo, p, t))}
