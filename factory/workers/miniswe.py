"""mini-swe-agent as the coder: explores with bash, edits, runs things itself, then submits.

Runs in its own uv-tool Python (no dependency clashes with the factory) via miniswe_runner.py.
Text-based mode = no tool-calling API, so it tolerates any OpenAI-compatible open model.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

from ..config import provider_headers
from .external import NO_BROWSER, ExternalWorker

RUNNER = Path(__file__).with_name("miniswe_runner.py")


def _tool_python() -> Path | None:
    try:
        d = subprocess.run(["uv", "tool", "dir"], capture_output=True, text=True).stdout.strip()
    except FileNotFoundError:
        return None
    for rel in ("Scripts/python.exe", "bin/python"):
        p = Path(d) / "mini-swe-agent" / rel
        if p.exists():
            return p
    return None


class MiniSweWorker(ExternalWorker):
    name = "miniswe"

    def invoke(self, task, provider, base_url, key, model, focus) -> dict:
        py = _tool_python()
        if not py:
            return {"note": "mini-swe-agent not installed (uv tool install --python 3.12 mini-swe-agent)"}
        o, run_dir = self.opts, Path(self.gw.log_path).parent if self.gw.log_path else self.repo
        job = {"task": task + (f"\n\nStart by looking at: {', '.join(focus)}" if focus else ""),
               "repo": str(self.repo), "model": model, "base_url": base_url,
               "step_limit": o.get("step_limit", 40), "wall_time_s": o.get("wall_time_s", 900),
               "cmd_timeout_s": o.get("cmd_timeout_s", 180), "max_tokens": o.get("max_tokens", 150000),
               "call_timeout_s": self.cfg["budgets"]["llm_timeout_s"],
               "trajectory_path": str(run_dir / f"trajectory-{int(time.time())}.json"),
               "extra_rules": self.rules, "headers": provider_headers(self.cfg, provider)}
        env = os.environ | NO_BROWSER | {"FACTORY_WORKER_KEY": key, "PYTHONIOENCODING": "utf-8"}
        t0 = time.time()
        try:
            p = subprocess.run([str(py), "-I", str(RUNNER)], input=json.dumps(job), env=env, capture_output=True,
                               text=True, encoding="utf-8", errors="replace", timeout=job["wall_time_s"] + 120)
        except subprocess.TimeoutExpired:
            return {"note": "mini-swe-agent exceeded wall time", "seconds": time.time() - t0}
        lines = [ln for ln in p.stdout.splitlines() if ln.startswith("{")]
        if not lines:
            return {"note": (p.stdout + p.stderr)[-600:], "endpoint_failed": True, "seconds": time.time() - t0}
        res = json.loads(lines[-1])
        res["note"] = f"exit={res.get('exit_status')} steps={res.get('calls')} {res.get('error', '')}"
        # An agent that crashed on its very first call means the endpoint is the problem.
        res["endpoint_failed"] = bool(res.get("error")) and res.get("calls", 0) <= 1
        return res
