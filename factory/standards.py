"""Standards packs — 'every rule needs three answers: what it is, where it's written, who checks it'.

A pack (standards/*.yaml) says when it applies, what the coder should read, which linter
enforces it (exact, zero tokens) and what the AI reviewer should judge. Listed under
`standards:` in factory.yaml; a pack that doesn't apply to the target repo costs nothing.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from .config import ROOT
from .shell import run

FACTORY_ESLINT = ".factory-eslint.config.mjs"   # written into the repo, hidden via .git/info/exclude


@dataclass
class Pack:
    name: str
    raw: dict
    diet: bool = False   # efficiency.guide_diet: send each guide's API, not its first N raw characters (L46)

    def coder_text(self, repo: Path, max_chars: int = 6000) -> str:
        """Short rules for the coder (not the 800 KB full guide)."""
        out = []
        for rel in (self.raw.get("coder_docs", {}) or {}).get("inline", []):
            p = _doc(repo, rel)
            if p.exists():
                text = p.read_text(encoding="utf-8", errors="replace")
                m = re.search(r"## The rules, in one line each\n(.*?)(?:\n## |\Z)", text, re.S)
                out.append(m.group(1).strip() if m else text)
        return ("\n".join(out))[:max_chars]

    def component_docs(self, repo: Path, files: list[str], request: str) -> str:
        """Guides for the components this task touches (lesson L17): imported by the task's files,
        or named in the request. Long type unions collapsed; capped per doc and in count."""
        cd = self.raw.get("coder_docs", {}) or {}
        pattern, pkg = cd.get("per_component"), self.raw.get("package", "")
        if not pattern or not pkg:
            return ""
        names: list[str] = []
        for f in files:
            p = repo / f
            if p.exists():
                for block in re.findall(r"import\s*\{([^}]*)\}\s*from\s*['\"]" + re.escape(pkg) + r"['\"]",
                                        p.read_text(encoding="utf-8", errors="replace")):
                    names += [n.strip().split(" as ")[0] for n in block.split(",") if n.strip()]
        words = set(re.findall(r"[a-z]+", request.lower()))
        mentioned = [n for n in re.findall(r"\b([A-Z][a-z]+(?:[A-Z][a-z]+)*)\b", request) if _find_doc(repo, pattern, n, cd.get('templates_dir', ''))]

        def score(n: str) -> float:  # named in the request > name words in the request > own guide beats a sub-part
            own = (_find_doc(repo, pattern, n, cd.get('templates_dir', '')) or "").endswith(f"/{_kebab(n)}.md")
            parts = _kebab(n).split("-")  # tie → the more specific component (PageHeader over Page)
            return (10 if n in mentioned else 0) + len(set(parts) & words) + (0.5 if own else 0) + 0.1 * len(parts)
        ordered = sorted(dict.fromkeys(mentioned + names), key=lambda n: -score(n))
        out, seen = [], set()
        for n in ordered:
            doc = _find_doc(repo, pattern, n, cd.get('templates_dir', ''))
            if not doc or doc in seen:
                continue
            seen.add(doc)
            text = re.sub(r"`string \\\| number \\\| bigint \\\| boolean \\\| ReactElement[^`]*`", "`ReactNode`",
                          _nm(repo, doc).read_text(encoding="utf-8", errors="replace"))
            if self.diet:
                text = diet_guide(text)
            out.append(f"### {n} ({doc.split('/')[-1]})\n{text[:cd.get('max_chars_per_doc', 6000)]}")
            if len(out) >= cd.get("max_component_docs", 2):
                break
        return "\n\n".join(out)

    def topic_docs(self, repo: Path, request: str, for_tester: bool = False) -> str:
        """Docs for the topics the request touches (e.g. sign-in vs HR data) — nothing else (tokens)."""
        cd = self.raw.get("coder_docs", {}) or {}
        cap = cd.get("max_chars_per_doc", 6000)
        rels: list[str] = list(cd.get("tester_always", [])) if for_tester else []
        for topic in cd.get("topics", []) or []:
            if _mentions(request, topic.get("when", [])):
                rels += topic.get("tester_docs" if for_tester else "docs", [])
        out = []
        for rel in dict.fromkeys(rels):
            p = _doc(repo, rel)
            if p.exists():
                fence = "```" if p.suffix in (".ts", ".tsx", ".js", ".mjs", ".py") else ""
                body = p.read_text(encoding="utf-8", errors="replace")[:cap]
                out.append(f"### {p.name}\n{fence}{p.suffix[1:] if fence else ''}\n{body}\n{fence}" if fence else f"### {p.name}\n{body}")
        return "\n\n".join(out)

    def reviewer_text(self, repo: Path, max_chars: int = 14000) -> str:
        out = [f"## Standards pack: {self.name}"]
        for rel in (self.raw.get("coder_docs", {}) or {}).get("always", []):
            p = _doc(repo, rel)
            if p.exists():
                out.append(p.read_text(encoding="utf-8", errors="replace"))
        out.append("### Review checklist\n" + "\n".join(f"- {c}" for c in self.raw.get("review", [])))
        return "\n\n".join(out)[:max_chars]

    def lint(self, repo: Path, files: list[str]) -> tuple[list[str], list[str]]:
        """Run the pack's linter on changed files. Returns (errors, warnings) as readable lines."""
        lint = self.raw.get("lint") or {}
        targets = [f for f in files if f.endswith((".tsx", ".jsx", ".ts", ".js")) and (repo / f).exists()]
        if not lint or not targets:
            return [], []
        cfg_file = repo / FACTORY_ESLINT
        cfg_file.write_text(lint["eslint_config"], encoding="utf-8")
        excl = repo / ".git" / "info" / "exclude"
        if FACTORY_ESLINT not in (excl.read_text(encoding="utf-8") if excl.exists() else ""):
            with excl.open("a", encoding="utf-8") as f:
                f.write(f"\n{FACTORY_ESLINT}\n")
        # shell string (not a list): on Windows `npx` is a .cmd script that needs the shell
        r = run(f'npx --no-install eslint -c {FACTORY_ESLINT} --format json '
                + " ".join(f'"{t}"' for t in targets), repo, timeout=300)
        try:
            data = json.loads(r.output[r.output.find("["): r.output.rfind("]") + 1])
        except Exception:   # a linter that can't run (e.g. from a workspace root) reports, it never blocks
            return [], ([f"{self.name}: linter could not run: {r.output.strip()[-300:]}"] if r.code not in (0, 1) else [])
        errors, warnings = [], []
        for f in data:
            if not isinstance(f, dict) or "filePath" not in f:   # 12 Dec: a stray "[...]" in eslint's output is not a result list
                continue
            try:
                rel = Path(f["filePath"]).resolve().relative_to(repo.resolve()).as_posix()
            except ValueError:
                rel = str(f["filePath"])
            for m in f.get("messages", []):
                if not m.get("ruleId") and "File ignored" in (m.get("message") or ""):
                    continue   # the pack's lint config simply doesn't cover this file type — not a finding (L50)
                line = f"{rel}:{m.get('line')} [{m.get('ruleId')}] {m.get('message')}"
                (errors if m.get("severity") == 2 else warnings).append(line)
        return errors, warnings


def sunset_package(repo: Path) -> str:
    """The Sunset UI package's real name, read from the target repo (any workspace package.json), else
    SUNSET_PACKAGE from .env. Kept out of the factory's own files: packs say {{SUNSET_PACKAGE}}."""
    import os
    from .preflight import workspace_dirs
    for d in workspace_dirs(repo):
        pj = d / "package.json"
        if pj.exists():
            m = re.search(r'"(@[a-z0-9][\w.-]*/sunset-ui)"', pj.read_text(encoding="utf-8", errors="replace"))
            if m:
                return m.group(1)
    uses = any("sunset-ui" in (d / "package.json").read_text(encoding="utf-8", errors="replace")
               for d in workspace_dirs(repo) if (d / "package.json").exists())
    return os.environ.get("SUNSET_PACKAGE", "") if uses else ""


def load_packs(cfg: dict, repo: Path, request: str = "") -> list[Pack]:
    packs = []
    for rel in cfg.get("standards", []) or []:
        p = (ROOT / rel)
        if not p.exists():
            continue
        text = p.read_text(encoding="utf-8")
        if "{{SUNSET_PACKAGE}}" in text or "{{SUNSET_SCOPE}}" in text:
            pkg = sunset_package(repo)
            if not pkg:
                continue            # the repo does not use Sunset (or its name is unknown): pack off
            text = text.replace("{{SUNSET_PACKAGE}}", pkg).replace("{{SUNSET_SCOPE}}", pkg.split("/")[0])
        raw = yaml.safe_load(text)
        words = (raw.get("applies_when") or {}).get("request_mentions")
        if words and not _mentions(request, words):   # e.g. Potato: only when sign-in / HR data is asked for
            continue
        cond = (raw.get("applies_when") or {}).get("file_contains")
        if cond:
            from .preflight import workspace_dirs   # a workspace: apps/web/package.json counts too
            hits = [f for d in workspace_dirs(repo) for f in d.glob(cond["glob"]) if "node_modules" not in f.parts]
            if not any(cond["text"] in f.read_text(encoding="utf-8", errors="replace") for f in hits):
                continue
        from .config import lever
        packs.append(Pack(raw.get("name", p.stem), raw, diet=lever(cfg, "guide_diet")))
    return packs


def _doc(repo: Path, rel: str) -> Path:
    """Pack doc paths: relative to the target repo, or '@factory/...' = inside the factory (skills packs)."""
    if rel.startswith("@factory/"):
        return ROOT / rel[len("@factory/"):]
    return Path(rel) if Path(rel).is_absolute() else _nm(repo, rel)


def _nm(repo: Path, rel: str) -> Path:
    """node_modules/<pkg>/… at the root, or inside a workspace package (pnpm keeps deps per package)."""
    p = repo / rel
    if p.exists() or not rel.startswith("node_modules/"):
        return p
    from .preflight import workspace_dirs
    for d in workspace_dirs(repo)[1:]:
        if (d / rel).exists():
            return d / rel
    return p


def _words(text: str) -> str:
    return " " + re.sub(r"[^a-z0-9]+", " ", text.lower()) + " "


def _mentions(text: str, words: list[str]) -> bool:
    """Whole-word / whole-phrase match (so 'auth' does not match 'author')."""
    t = _words(text)
    return any(_words(w) in t for w in words)


def _kebab(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "-", name).lower()


def _find_doc(repo: Path, pattern: str, name: str, templates_dir: str = "") -> str | None:
    """PageHeader → page-header.md; CardTitle → card-title.md → card.md (sub-parts live in the parent doc).
    Whole-screen templates (AuthSplit → templates/auth-split.md) are looked up too."""
    parts = _kebab(name).split("-")
    for i in range(len(parts), 0, -1):
        rel = pattern.format(name="-".join(parts[:i]))
        if _nm(repo, rel).exists():
            return rel
    if templates_dir:
        rel = templates_dir.rstrip("/") + "/" + _kebab(name) + ".md"
        if _nm(repo, rel).exists():
            return rel
    return None


def diet_guide(text: str, desc_chars: int = 70) -> str:
    """A component guide's API, without the extra examples (efficiency.guide_diet, L46). Keeps: title +
    one-liner, the rule notes, the import line, Requirements, Accessibility, the FIRST example and EVERY
    props table (prop | type | default | first sentence of the description). Drops: front matter, the
    "generated" note, further example sections, "Plus N standard HTML attributes" rows, empty tables."""
    text = re.sub(r"\A---\n.*?\n---\n", "", text, flags=re.S)
    out, section, examples_seen, i = [], "intro", 0, 0
    lines = text.splitlines()
    while i < len(lines):
        ln = lines[i]
        if ln.startswith("> @") and "Generated" in ln:
            i += 1
            continue
        if ln.startswith("#### "):                     # a props table: keep the API, trim the prose
            head, rows, j = ln, [], i + 1
            while j < len(lines) and not lines[j].startswith("#"):
                r = lines[j]
                if r.startswith("|") and not r.startswith("| …") and not r.startswith("|---") and not r.startswith("| Prop"):
                    cells = [c.strip() for c in re.split(r"(?<!\\)\|", r.strip().strip("|"))]
                    if len(cells) >= 4:
                        d = re.split(r"(?<=[.:;])\s", cells[3], maxsplit=1)[0]
                        cells[3] = d if len(d) <= desc_chars else d[:desc_chars].rsplit(" ", 1)[0] + "…"
                        rows.append("| " + " | ".join(cells[:4]) + " |")
                j += 1
            if rows:
                out += [head, "| Prop | Type | Default | Description |", "|---|---|---|---|", *rows, ""]
            i = j
            continue
        if ln.startswith("## "):
            name = ln[3:].strip().lower()
            if name in ("requirements", "accessibility"):
                section = "keep"
            else:
                examples_seen += 1
                section = "keep" if examples_seen == 1 else "drop"
        if section != "drop":
            out.append(ln)
        i += 1
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip() + "\n"
