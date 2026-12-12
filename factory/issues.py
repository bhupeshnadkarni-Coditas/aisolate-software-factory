"""ISSUES — new stories that arrive during the run as GitHub issues in the problem repo (slides: "Pick up new
issues"; 15 points for new stories).

A new open issue (created after issues.since, not seen before) becomes its own feature request: the factory
comments that it picked it up, builds it like any request, and its final commit says "Closes #N" when it ships.
Picked up (1) by `factory run` before it ends a job, and (2) by the dashboard when the factory is idle, which
starts `factory run --issue N` by itself. Plain gh + git, zero tokens.
"""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

from .config import ROOT

SEEN = ROOT / "runs" / "control" / "issues_seen.json"


def remotes(repo: Path) -> list[str]:
    """owner/name of every GitHub remote: the fork (origin) and, in a fork clone, the original (upstream).
    New stories may be filed on either; gh needs --repo when a clone has both."""
    import re
    try:
        out = subprocess.run(["git", "remote", "-v"], cwd=repo, capture_output=True, text=True, timeout=20).stdout
    except Exception:
        return []
    found = []
    for m in re.finditer(r"github\.com[:/]([\w.-]+/[\w.-]+?)(?:\.git)?\s", out):
        if m.group(1) not in found:
            found.append(m.group(1))
    return found


def _gh(repo: Path, *args, timeout: int = 60) -> tuple[bool, str]:
    try:
        r = subprocess.run(["gh", *args], cwd=repo, capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace")
        return r.returncode == 0, (r.stdout or "") + (r.stderr or "")
    except Exception as e:
        return False, str(e)


def _since(cfg: dict) -> float:
    v = str((cfg.get("issues") or {}).get("since") or "job")
    if v == "job":   # issues opened after the current/last job started (works on any day, e.g. a judge's re-run)
        from .floor import job
        return float(job().get("started") or time.time()) - 3600   # an hour's margin: opened just before Start
    hh, mm = (int(x) for x in str((cfg.get("issues") or {}).get("since") or "00:00").split(":")[:2])
    t = time.localtime()
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, hh, mm, 0, 0, 0, -1))


def _seen() -> dict:
    try:
        return json.loads(SEEN.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def mark_seen(repo: Path, number: int, full: str | None = None) -> None:
    s = _seen()
    key = str(repo.resolve())
    s[key] = sorted(set(s.get(key, [])) | {f"{full or ''}#{int(number)}"})
    SEEN.parent.mkdir(parents=True, exist_ok=True)
    SEEN.write_text(json.dumps(s, indent=2), encoding="utf-8")


def _created(iso: str) -> float:
    try:
        import calendar
        return calendar.timegm(time.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S"))   # GitHub times are UTC
    except (ValueError, TypeError):
        return time.time()


def new_issues(cfg: dict, repo: Path) -> list[dict]:
    """Open issues created after issues.since that the factory has not picked up yet, oldest first."""
    if not (cfg.get("issues") or {}).get("enabled", True):
        return []
    rows = []
    for full in remotes(repo) or [None]:
        ok, out = _gh(repo, "issue", "list", "--state", "open", "--limit", "100",
                      "--json", "number,title,body,createdAt,labels", *(["--repo", full] if full else []))
        if not ok:
            continue
        try:
            for i in json.loads(out[out.index("["):]):
                i["repo"] = full
                rows.append(i)
        except ValueError:
            continue
    done = set(_seen().get(str(repo.resolve()), []))
    t0 = _since(cfg)
    fresh = [i for i in rows if _key(i) not in done and _created(i.get("createdAt", "")) >= t0]
    return sorted(fresh, key=lambda i: (i.get("repo") or "", i["number"]))


def _key(issue: dict) -> str:
    return f"{issue.get('repo') or ''}#{issue['number']}"


def get(repo: Path, number: int) -> dict | None:
    for full in remotes(repo) or [None]:
        ok, out = _gh(repo, "issue", "view", str(number), "--json", "number,title,body", *(["--repo", full] if full else []))
        if ok:
            try:
                d = json.loads(out[out.index("{"):])
                d["repo"] = full
                return d
            except ValueError:
                pass
    return None


def request_text(issue: dict) -> str:
    return (f"New story from GitHub issue #{issue['number']}: {issue['title'].strip()}\n\n"
            f"{(issue.get('body') or '').strip()}").strip()


def comment(repo: Path, number: int, text: str, full: str | None = None) -> None:
    _gh(repo, "issue", "comment", str(number), "--body", text, *(["--repo", full] if full else []))
