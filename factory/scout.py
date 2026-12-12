"""SCOUT — reverse-engineers the codebase with plain code (zero tokens).

Produces codebase_brief.md: languages, layout, public API (functions/classes/exports),
where tests live, the test command, and an example test to imitate. Every AI role gets
this brief instead of raw code, so they "know the code" cheaply.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from . import gitops

LANG = {".py": "Python", ".ts": "TypeScript", ".tsx": "TypeScript/React", ".js": "JavaScript",
        ".jsx": "JavaScript/React", ".java": "Java", ".go": "Go", ".rb": "Ruby", ".cs": "C#",
        ".php": "PHP", ".rs": "Rust", ".kt": "Kotlin"}
SIG = {  # public signatures per language (good-enough "repo map" without parsers)
    ".py": re.compile(r"^(class \w+[^:]*|    def (?!_)\w+\(.*?\)|def (?!_)\w+\(.*?\))", re.M),
    ".ts": re.compile(r"^export (?:default )?(?:async )?(?:function|class|const|interface|type) \w+[^{=]*", re.M),
    ".go": re.compile(r"^func (?:\([^)]*\) )?[A-Z]\w*\(.*?\)", re.M),
    ".java": re.compile(r"^\s*public [^=;{]*\(.*?\)", re.M),
}
SIG[".tsx"] = SIG[".js"] = SIG[".jsx"] = SIG[".ts"]
TEST_HINT = re.compile(r"(^|/)(tests?|__tests__|spec)/|(^|/)test_[^/]+$|[._](test|spec)\.\w+$")


@dataclass
class Brief:
    languages: list[str]
    files: list[str]
    test_files: list[str]
    api: dict[str, list[str]] = field(default_factory=dict)
    example_test: str = ""
    example_test_path: str = ""
    readme: str = ""
    uses_sunset: bool = False
    stack: str = ""                                   # stack pack name (stacks/*.yaml), if one matched
    conventions: str = ""                             # the pack's one-line test/code conventions
    acceptance_stems: dict = field(default_factory=dict)
    summary: str = ""                                 # optional AI architecture summary (scout.ai_summary)
    accept_tag: str = ""                              # per-run tag for acceptance test file names (L25)
    test_packages: list = field(default_factory=list)  # workspace packages that have tests (apps/api, apps/web…)

    def package_of(self, path: str) -> str:
        """The workspace package a file belongs to ('' outside a multi-package workspace)."""
        return next((p for p in sorted(self.test_packages, key=len, reverse=True) if path.startswith(p + "/")), "")
    notes: list = field(default_factory=list)         # notes from extra stations (Story 36) — advice, not requirements

    def acceptance_paths(self) -> tuple[str, str]:
        """Where the Tester's visible and held-out files go, named like the repo's own tests, with a per-run tag
        (feature id or run time) so features never overwrite each other's acceptance tests (lesson L25)."""
        ex = self.example_test_path or "tests/test_example.py"
        p = Path(ex)
        name = p.name
        tag = self.accept_tag
        d = p.parent.as_posix()
        join = lambda a, b: (f"{d}/{a}" if d != "." else a, f"{d}/{b}" if d != "." else b)  # noqa: E731
        if self.acceptance_stems:  # stack pack naming: FactoryAcceptanceTests.cs, factory_acceptance_test.go…
            return join(*(_tagged(self.acceptance_stems[k], tag) + p.suffix for k in ("visible", "heldout")))
        sep = f"_{tag.lower()}" if tag else ""
        if name.startswith("test_"):
            return join(f"test_factory_acceptance{sep}{p.suffix}", f"test_factory_heldout{sep}{p.suffix}")
        m = re.match(r"^.+?((?:\.test|\.spec)\.\w+)$", name)   # foo.test.ts / foo.spec.js
        suf = m.group(1) if m else ".test" + p.suffix
        sep = sep.replace("_", "-")
        return join(f"factory-acceptance{sep}{suf}", f"factory-heldout{sep}{suf}")

    def to_markdown(self, max_api_lines: int = 160) -> str:
        api_lines = []
        for f, sigs in self.api.items():
            api_lines.append(f"- `{f}`")
            api_lines += [f"    - `{s.strip()}`" for s in sigs[:25]]
            if len(api_lines) > max_api_lines:
                api_lines.append("- … (truncated)")
                break
        src = [f for f in self.files if f not in self.test_files]
        return "\n".join([
            "# Codebase brief", "",
            f"**Languages:** {', '.join(self.languages) or 'unknown'}"
            + (f"  ·  **Stack:** {self.stack}" if self.stack else "")
            + ("  ·  **UI library:** Sunset UI (every screen uses it; its components can't be restyled)" if self.uses_sunset else ""), "",
            *([f"**Conventions:** {self.conventions}", ""] if self.conventions else []),
            *(["## Architecture summary", self.summary, ""] if self.summary else []),
            *[x for n in self.notes for x in (f"## Advice from the {n['title']} (not requirements — the client's "
                                              "request decides)", n["text"], "")],
            f"## Source files ({len(src)})", *[f"- {f}" for f in src[:80]],
            *(["- …"] if len(src) > 80 else []), "",
            f"## Test files ({len(self.test_files)})", *[f"- {f}" for f in self.test_files[:40]], "",
            "## Public API (signatures only)", *api_lines, "",
            "## README (start)", self.readme[:4000],   # long enough for a sign-in table (12 Dec: creds at ~1,500)
        ])


def _tagged(stem: str, tag: str) -> str:
    """Insert a tag where the test runner still recognises the file: before a trailing _test (Go) or
    Test/Tests (JUnit, xUnit discovery), else at the end."""
    if not tag:
        return stem
    if stem.endswith("_test"):
        return f"{stem[:-5]}_{tag.lower()}_test"
    m = re.match(r"^(.*?)(Tests?)$", stem)
    if m:
        return f"{m.group(1)}{tag.upper()}{m.group(2)}"
    return f"{stem}_{tag.lower()}"


def scout(repo: Path, stack=None) -> Brief:
    files = [f for f in gitops.tracked_files(repo) if not f.startswith((".", "node_modules/", "factory-logs/"))]   # our own logs are not code
    exts = Counter(Path(f).suffix for f in files)
    languages = [LANG[e] for e, _ in exts.most_common() if e in LANG]
    hint = re.compile(stack.test_hint) if stack and stack.test_hint else TEST_HINT
    sig = dict(SIG)
    if stack and stack.signature:  # the pack's API pattern wins for its own file types
        for ext in stack.extensions:
            sig[ext] = re.compile(stack.signature, re.M)
    tests = [f for f in files if (hint.search(f) or TEST_HINT.search(f)) and Path(f).suffix in LANG]
    api: dict[str, list[str]] = {}
    for f in files:
        rx = sig.get(Path(f).suffix)
        if not rx or f in tests:
            continue
        try:
            text = (repo / f).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        sigs = rx.findall(text)
        sigs = [s if isinstance(s, str) else s[0] for s in sigs]
        if sigs:
            api[f] = sigs
    example = ""
    example_path = ""
    if tests:  # a mid-sized test file is the best style example
        example_path = sorted(tests, key=lambda t: abs((repo / t).stat().st_size - 3000))[0]
        example = "\n".join((repo / example_path).read_text(encoding="utf-8", errors="replace").splitlines()[:80])
    readme = next(((repo / r).read_text(encoding="utf-8", errors="replace")
                   for r in ("README.md", "README.rst", "README.txt", "README") if (repo / r).exists()), "")
    from .preflight import workspace_dirs
    pkgs = sorted({d.relative_to(repo).as_posix() for d in workspace_dirs(repo)[1:]
                   if any(t.startswith(d.relative_to(repo).as_posix() + "/") for t in tests)})
    from .standards import sunset_package
    sunset = bool(sunset_package(repo)) if (repo / "package.json").exists() else False
    return Brief(languages, files, tests, api, example, example_path, readme, sunset,
                 stack.name if stack else "", stack.notes if stack else "", dict(stack.acceptance) if stack else {},
                 test_packages=pkgs if len(pkgs) > 1 else [])
