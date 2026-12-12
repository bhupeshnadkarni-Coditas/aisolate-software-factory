"""Aider as the coder: strong repo map (understands big codebases cheaply) + targeted edits.

Runs `aider --message ...` headless. The edit format is configurable: `whole` is the most
forgiving for weak models; `diff` is cheaper on big files for stronger ones.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import time

import json

from ..config import ROOT, model_info, provider_headers
from .external import NO_BROWSER, ExternalWorker

ERROR_HINTS = ("APIConnectionError", "Timeout", "RateLimitError", "ServiceUnavailable",
               "InternalServerError", "litellm.", "AuthenticationError", "NotFoundError")


def _k(num: str) -> int:
    num = num.lower().replace(",", "")
    return int(float(num[:-1]) * 1000) if num.endswith("k") else int(float(num))


class AiderWorker(ExternalWorker):
    name = "aider"

    def invoke(self, task, provider, base_url, key, model, focus) -> dict:
        exe = shutil.which("aider")
        if not exe:
            return {"note": "aider not installed (uv tool install --python 3.12 aider-chat)"}
        o = self.opts
        # a slow endpoint (e.g. a shared GPU at ~15 tokens/s) gets its own, longer limit: providers[].timeout_s
        ptime = next((int(p.get("timeout_s") or 0) for p in self.cfg.get("providers", []) if p.get("name") == provider), 0)
        call_s = max(int(self.cfg["budgets"]["llm_timeout_s"]), ptime)
        run_s = max(int(o.get("timeout_s", 900)), ptime + 120)
        cmd = [exe, "--model", f"openai/{model}", "--openai-api-base", base_url,
               "--edit-format", o.get("edit_format", "whole"), "--map-tokens", str(o.get("map_tokens", 1024)),
               "--timeout", str(call_s),
               "--yes-always", "--no-auto-commits", "--no-dirty-commits", "--no-gitignore",
               "--no-check-update", "--no-analytics", "--no-show-model-warnings", "--no-pretty",
               "--no-stream", "--no-fancy-input", "--no-detect-urls", "--no-suggest-shell-commands",
               "--model-metadata-file", str(self._metadata(model)),
               *(["--model-settings-file", str(s)] if (s := self._settings(provider, model)) else []),
               "--read", str(self.rules_file()), "--message", task, *focus]
        env = os.environ | NO_BROWSER | {"OPENAI_API_KEY": key, "PYTHONIOENCODING": "utf-8",
                                         "AIDER_CHECK_UPDATE": "false"}
        t0 = time.time()
        try:
            p = subprocess.run(cmd, cwd=self.repo, env=env, capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=run_s, stdin=subprocess.DEVNULL)
            out = p.stdout + p.stderr
        except subprocess.TimeoutExpired as e:   # count what it spent before the timeout (Story 33)
            part = "".join(x.decode("utf-8", "replace") if isinstance(x, bytes) else (x or "")
                           for x in (e.stdout, e.stderr))
            return {"note": f"aider timed out after {e.timeout}s", "endpoint_failed": True,
                    "seconds": time.time() - t0, **self._usage(part)}
        return {**self._usage(out), "seconds": time.time() - t0, "note": out[-600:],
                "endpoint_failed": len(re.findall(r"Tokens: ", out)) == 0 and any(h in out for h in ERROR_HINTS)}

    @staticmethod
    def _usage(out: str) -> dict:
        return {"prompt_tokens": sum(_k(a) for a in re.findall(r"Tokens: ([\d.,]+k?) sent", out)),
                "completion_tokens": sum(_k(b) for b in re.findall(r"sent, ([\d.,]+k?) received", out)),
                "calls": len(re.findall(r"Tokens: ", out))}

    def _metadata(self, model: str):
        """Tell Aider the model's real context window. Unknown models look like '0 tokens' to Aider: it then
        reports 'exhausted context window', gives up the attempt and offers a help page (L32)."""
        mi = model_info(self.cfg, model)
        f = ROOT / "runs" / ".aider-model-metadata.json"
        f.parent.mkdir(exist_ok=True)
        f.write_text(json.dumps({f"openai/{model}": {
            "max_input_tokens": mi["context"], "max_tokens": mi["max_output"], "max_output_tokens": mi["max_output"],
            "input_cost_per_token": 0, "output_cost_per_token": 0, "litellm_provider": "openai", "mode": "chat"}}),
            encoding="utf-8")
        return f

    def _settings(self, provider: str, model: str):
        """Provider headers (gap A) for Aider's calls, via a model-settings file."""
        h = provider_headers(self.cfg, provider)
        if not h:
            return None
        import yaml
        f = ROOT / "runs" / ".aider-model-settings.yml"
        f.write_text(yaml.safe_dump([{"name": f"openai/{model}", "extra_params": {"extra_headers": h}}]),
                     encoding="utf-8")
        return f

    def rules_file(self):
        """Aider reads the coder rules as a read-only 'convention' file (kept out of the repo)."""
        from ..config import ROOT
        return ROOT / "prompts" / "coder.md"
