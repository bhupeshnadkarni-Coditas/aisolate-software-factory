"""The contract every coding worker follows, so the foreman doesn't care which one is plugged in."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class WorkResult:
    files_changed: list[str] = field(default_factory=list)
    note: str = ""


class Worker:
    def run(self, task: str, feedback: str = "") -> WorkResult:  # pragma: no cover
        """Edit the repo to accomplish `task`. `feedback` = test output from the last failed attempt."""
        raise NotImplementedError
