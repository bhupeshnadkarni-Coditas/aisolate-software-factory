"""Git safety net: every green step is a commit; every red step is rolled back."""
from __future__ import annotations

from pathlib import Path

from .shell import run

AUTHOR = ["-c", "user.name=software-factory", "-c", "user.email=factory@localhost"]


def head(repo: Path) -> str:
    return run(["git", "rev-parse", "HEAD"], repo).output.strip()


def is_clean(repo: Path) -> bool:
    return run(["git", "status", "--porcelain"], repo).output.strip() == ""


def commit(repo: Path, message: str) -> str:
    run(["git", "add", "-A"], repo)
    run(["git", *AUTHOR, "commit", "-q", "-m", message], repo)
    return head(repo)


def reset_to(repo: Path, sha: str) -> None:
    run(["git", "reset", "-q", "--hard", sha], repo)
    run(["git", "clean", "-qfd"], repo)


def diff(repo: Path, base: str) -> str:
    return run(["git", "diff", base], repo).output


def changed_files(repo: Path) -> list[str]:
    out = run(["git", "status", "--porcelain"], repo).output
    return [line[3:].strip() for line in out.splitlines() if line.strip()]


def tracked_files(repo: Path) -> list[str]:
    return run(["git", "ls-files"], repo).output.split()
