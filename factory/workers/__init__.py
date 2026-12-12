"""Coding workers — interchangeable "hands" that edit the repo. Chosen by `worker:` in factory.yaml.

Registry pattern: adding a new worker = one class + one line here; nothing else changes.
"""
from __future__ import annotations

from .aider_worker import AiderWorker
from .base import Worker, WorkResult
from .miniswe import MiniSweWorker
from .wholefile import WholeFileWorker

REGISTRY = {"wholefile": WholeFileWorker, "aider": AiderWorker, "miniswe": MiniSweWorker}


def make_worker(cfg: dict, gateway, repo) -> Worker:
    kind = cfg.get("worker", "wholefile")
    if kind not in REGISTRY:
        raise ValueError(f"unknown worker {kind!r} (available: {', '.join(REGISTRY)})")
    return REGISTRY[kind](cfg, gateway, repo)


__all__ = ["Worker", "WorkResult", "make_worker", "REGISTRY"]
