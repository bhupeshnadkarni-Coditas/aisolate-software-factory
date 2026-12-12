"""QUOTA — know each free tier's limits and never send a request that is bound to be refused.

Usage is counted per (provider, key, model): requests and tokens in the last minute and today (UTC), and
kept on disk (runs/.quota.json) so daily limits survive across runs. Before a call the gateway asks for a
key with room left; after a call it records the tokens; on a 429 it rests that key+model exactly as long as
the provider says ("try again in 7m12s"). Limits come from config — zero tokens, zero network.

limits:                      # per key (= per account/organisation); a model entry overrides the provider default
  groq:   {rpm: 30, tpm: 8000, rpd: 1000, tpd: 200000}
  nvidia: {rpm: 40}
  groq/openai/gpt-oss-120b: {tpd: 200000}
"""
from __future__ import annotations

import json
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def retry_after_seconds(message: str) -> float | None:
    """'Please try again in 7m12.5s' / 'in 1h2m' / 'in 850ms' / 'retry after 30 seconds' → seconds."""
    m = re.search(r"(?:try again in|retry after|retry-after:?)\s*((?:[\d.]+\s*(?:h|ms|m|s|seconds?|minutes?)\s*)+)", message, re.I)
    if not m:
        return None
    total = 0.0
    for num, unit in re.findall(r"([\d.]+)\s*(ms|h|m|s|seconds?|minutes?)", m.group(1), re.I):
        n = float(num)
        unit = unit.lower()
        total += n / 1000 if unit == "ms" else n * 3600 if unit == "h" else n * 60 if unit.startswith("m") and unit != "ms" else n
    return total


class Quota:
    def __init__(self, cfg: dict, path: Path | None):
        self.limits = cfg.get("limits") or {}
        self.path = path
        self._lock = threading.Lock()
        self.state: dict = {}
        if path and path.exists():
            try:
                self.state = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self.state = {}

    def _limit(self, provider: str, model: str) -> dict:
        return {**(self.limits.get(provider) or {}), **(self.limits.get(f"{provider}/{model}") or {})}

    def _slot(self, provider: str, key: int, model: str) -> dict:
        s = self.state.setdefault(f"{provider}|{key}|{model}", {})
        if s.get("day") != _today():
            s.update(day=_today(), req=0, tok=0)
        s.setdefault("minute", [])
        s["minute"] = [x for x in s["minute"] if time.time() - x[0] < 60]
        return s

    def room(self, provider: str, key: int, model: str, est_tokens: int = 0) -> str:
        """'' if a call fits now, else the reason it would be refused."""
        with self._lock:
            s, lim = self._slot(provider, key, model), self._limit(provider, model)
            if time.time() < s.get("cool_until", 0):
                return f"resting {int(s['cool_until'] - time.time())}s after a rate limit"
            if lim.get("rpd") and s["req"] >= lim["rpd"]:
                return f"daily request limit reached ({s['req']}/{lim['rpd']})"
            if lim.get("tpd") and s["tok"] + est_tokens > lim["tpd"]:
                return f"daily token limit reached ({s['tok']:,}/{lim['tpd']:,})"
            if lim.get("rpm") and len(s["minute"]) >= lim["rpm"]:
                return f"per-minute request limit ({lim['rpm']})"
            if lim.get("tpm") and sum(x[1] for x in s["minute"]) + est_tokens > lim["tpm"]:
                if est_tokens > lim["tpm"]:
                    return f"request (~{est_tokens:,} tokens) is bigger than this key's per-minute limit ({lim['tpm']:,})"
                return f"per-minute token limit ({lim['tpm']:,})"
            return ""

    def rest_left(self, provider: str, key: int, model: str) -> float:
        """Seconds until this key+model may be used again after a rate limit (0 = not resting)."""
        with self._lock:
            return max(0.0, self._slot(provider, key, model).get("cool_until", 0) - time.time())

    def add(self, provider: str, key: int, model: str, tokens: int, requests: int = 1) -> None:
        with self._lock:
            s = self._slot(provider, key, model)
            s["req"] += requests
            s["tok"] += tokens
            s["minute"].append([time.time(), tokens])
            self._save()

    def rest(self, provider: str, key: int, model: str, seconds: float) -> None:
        with self._lock:
            s = self._slot(provider, key, model)
            s["cool_until"] = max(s.get("cool_until", 0), time.time() + seconds)
            self._save()

    def summary(self) -> dict:
        """For the dashboard: today's usage per provider/key/model, with its limits."""
        with self._lock:
            out = {}
            for k, s in self.state.items():
                if s.get("day") != _today():
                    continue
                p, key, model = k.split("|", 2)
                out[k] = {"provider": p, "key": int(key) + 1, "model": model, "requests": s.get("req", 0),
                          "tokens": s.get("tok", 0), "limits": self._limit(p, model),
                          "resting_s": max(0, int(s.get("cool_until", 0) - time.time()))}
            return out

    def _save(self) -> None:
        if self.path:
            try:
                self.path.write_text(json.dumps(self.state), encoding="utf-8")
            except OSError:
                pass


def estimate_tokens(messages: list[dict], max_tokens: int | None) -> int:
    """Rough prompt size (4 chars ≈ 1 token; images ≈ 1,000) + the reply budget, for pre-flight checks."""
    chars, images = 0, 0
    for m in messages:
        c = m.get("content")
        if isinstance(c, str):
            chars += len(c)
        elif isinstance(c, list):
            for part in c:
                if part.get("type") == "text":
                    chars += len(part.get("text", ""))
                else:
                    images += 1
    return chars // 4 + images * 1000 + min(int(max_tokens or 1024), 4096)
