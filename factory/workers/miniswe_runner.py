"""Runs INSIDE mini-swe-agent's own Python (its isolated uv tool venv), launched by miniswe.py.

Reads a JSON job on stdin, runs the agent headless (no interactive UI), prints a JSON result
as the last stdout line. Uses the text-based mode (no tool-calling API) — most robust for
open models — and a Git-Bash environment on Windows because the agent's prompts assume bash.
"""
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

os.environ.setdefault("MSWEA_COST_TRACKING", "ignore_errors")  # open models have no price table
os.environ.setdefault("MSWEA_SILENT_STARTUP", "1")

import yaml  # noqa: E402
from minisweagent.agents.default import DefaultAgent  # noqa: E402
from minisweagent.config import builtin_config_dir  # noqa: E402
from minisweagent.environments.local import LocalEnvironment  # noqa: E402
from minisweagent.models.litellm_textbased_model import LitellmTextbasedModel  # noqa: E402


def find_bash() -> list[str]:
    if os.name != "nt":
        return ["bash", "-c"]
    for c in (r"C:\Program Files\Git\bin\bash.exe", shutil.which("bash") or ""):
        if c and Path(c).exists() and "system32" not in c.lower():  # skip the WSL launcher
            return [c, "-c"]
    raise RuntimeError("Git Bash not found — install Git for Windows")


class BashEnvironment(LocalEnvironment):
    """LocalEnvironment, but every command goes through bash (Git Bash on Windows)."""

    BASH = find_bash()

    def execute(self, action, cwd="", *, timeout=None):
        cmd = action.get("command", "")
        try:
            p = subprocess.run(self.BASH + [cmd], cwd=cwd or self.config.cwd, env=os.environ | self.config.env,
                               capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=timeout or self.config.timeout)
            out = {"output": p.stdout + p.stderr, "returncode": p.returncode, "exception_info": ""}
        except subprocess.TimeoutExpired as e:
            out = {"output": str(e.output or ""), "returncode": -1,
                   "exception_info": f"command timed out after {e.timeout}s"}
        self._check_finished(out)
        return out


class CappedAgent(DefaultAgent):
    """Stops when the attempt has used more than `max_tokens` (free models: tokens ARE the cost)."""

    def __init__(self, *a, max_tokens: int = 0, **kw):
        super().__init__(*a, **kw)
        self.max_tokens, self.used = max_tokens, 0

    def query(self):
        msg = super().query()
        u = (msg.get("extra", {}).get("response") or {}).get("usage") or {}
        self.used += (u.get("prompt_tokens", 0) or 0) + (u.get("completion_tokens", 0) or 0)
        if self.max_tokens and self.used > self.max_tokens:
            from minisweagent.exceptions import LimitsExceeded
            raise LimitsExceeded({"role": "exit", "content": "TokenBudgetExceeded",
                                  "extra": {"exit_status": "TokenBudgetExceeded", "submission": ""}})
        return msg


def main():
    job = json.loads(sys.stdin.read())
    cfg = yaml.safe_load((builtin_config_dir / "mini_textbased.yaml").read_text(encoding="utf-8"))
    agent_cfg = cfg["agent"]
    agent_cfg.pop("mode", None)
    agent_cfg.update(step_limit=job["step_limit"], cost_limit=0, wall_time_limit_seconds=job["wall_time_s"],
                     output_path=Path(job["trajectory_path"]))
    agent_cfg["system_template"] += "\n\n" + job.get("extra_rules", "")
    mcfg = dict(cfg.get("model", {}))
    mcfg.pop("model_name", None)
    mkw = dict(mcfg.pop("model_kwargs", None) or {})
    mkw.update(api_base=job["base_url"], api_key=os.environ["FACTORY_WORKER_KEY"],
               temperature=0.2, timeout=job["call_timeout_s"], num_retries=0)
    if job.get("headers"):   # provider headers (team id, recorder tags) — gap A
        mkw["extra_headers"] = job["headers"]
    model = LitellmTextbasedModel(model_name=f"openai/{job['model']}", cost_tracking="ignore_errors",
                                  model_kwargs=mkw, **mcfg)
    env = BashEnvironment(cwd=job["repo"], timeout=job["cmd_timeout_s"], env=cfg.get("environment", {}).get("env", {}))
    agent = CappedAgent(model, env, max_tokens=job.get("max_tokens", 0), **agent_cfg)
    t0, err = time.time(), ""
    try:
        res = agent.run(job["task"])
    except Exception as e:  # model/network failure → report, let the foreman decide
        res, err = {"exit_status": type(e).__name__}, str(e)[:500]
    pt = ct = 0
    for m in agent.messages:
        u = (m.get("extra", {}).get("response") or {}).get("usage") or {}
        pt += u.get("prompt_tokens", 0) or 0
        ct += u.get("completion_tokens", 0) or 0
    print(json.dumps({"exit_status": res.get("exit_status", ""), "calls": agent.n_calls, "prompt_tokens": pt,
                      "completion_tokens": ct, "seconds": round(time.time() - t0, 1), "error": err}))


if __name__ == "__main__":
    main()
