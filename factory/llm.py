"""The LLM gateway — the ONLY place the factory talks to a model.

Why one door?
  * Fallback: try providers in order (NVIDIA → Groq → …) so one flaky endpoint
    doesn't kill the run.
  * Metering: every call is logged with role, model, tokens and latency, so judges
    (and we) can see exactly what the factory spent.
  * Swapping models on the day is a config change, not a code change.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from openai import OpenAI

from .config import model_for, provider_headers


class LLMError(RuntimeError):
    pass


class Gateway:
    def __init__(self, cfg: dict, log_path: Path | None = None):
        self.cfg = cfg
        self.log_path = log_path
        self.totals = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}
        self.by_model: dict[str, list[int]] = {}   # model -> [prompt_tokens, completion_tokens]
        self.by_role: dict[str, int] = {}          # role  -> total tokens (who spends what)
        self._lock = __import__("threading").Lock()  # heartbeat thread reads totals
        b = cfg["budgets"]
        # One client per (provider, key). Providers with several keys rotate on 429s.
        self.clients = {
            p["name"]: [OpenAI(base_url=p["base_url"], api_key=k, timeout=p.get("timeout_s") or b["llm_timeout_s"], max_retries=0,
                               default_headers=provider_headers(cfg, p["name"]) or None) for k in p["api_keys"]]
            for p in cfg["providers"]
        }
        self.key_idx = {p["name"]: 0 for p in cfg["providers"]}
        from .config import ROOT
        from .quota import Quota
        self.quota = Quota(cfg, ROOT / "runs" / ".quota.json")   # per provider+key+model, survives runs
        # Circuit breaker: a provider that times out is skipped until this time.
        self.down_until: dict[str, float] = {}
        self.cooldown_s = b.get("provider_cooldown_s", 300)

    # ── public API ──────────────────────────────────────────────────────────
    def chat(self, role: str, messages: list[dict], **kw) -> str:
        """Like _chat_once, but when EVERY provider is only temporarily unavailable (a key resting after a
        429, a model benched after a timeout) wait for the first to come back — up to budgets.llm_wait_s —
        instead of failing the run (L49)."""
        try:
            return self._chat_once(role, messages, **kw)
        except LLMError:
            wait = self._soonest_back(role)
            limit = float(self.cfg["budgets"].get("llm_wait_s", 180))
            if wait is None or wait > limit:
                raise
            self._log({"role": role, "event": f"all providers resting — waiting {int(wait) + 2}s, then retrying"})
            time.sleep(wait + 2)
            return self._chat_once(role, messages, **kw)

    def _soonest_back(self, role: str) -> float | None:
        """Seconds until some provider for `role` is usable again, counting only TEMPORARY reasons."""
        now, best = time.time(), None
        for p in self.cfg["providers"]:
            name, model = p["name"], model_for(self.cfg, role, p["name"])
            if not model or not self.clients.get(name):
                continue
            breaker = max(0.0, self.down_until.get(f"{name}|{model}", 0) - now)
            keys = [self.quota.rest_left(name, k, model) for k in range(len(self.clients[name]))]
            usable_keys = [r for k, r in enumerate(keys) if not self._permanently_full(name, k, model)]
            if not usable_keys:
                continue
            t = max(breaker, min(usable_keys))
            best = t if best is None else min(best, t)
        return best

    def _permanently_full(self, name: str, k: int, model: str) -> bool:
        why = self.quota.room(name, k, model, 0)
        return "daily" in why or "bigger than" in why

    def _chat_once(self, role: str, messages: list[dict], **kw) -> str:
        """Send messages for `role`; return the reply text.

        Order of escape hatches: retry → rotate to the provider's next key on a
        rate limit → fall through to the next provider in factory.yaml.
        """
        errors = []
        from .quota import estimate_tokens, retry_after_seconds
        est = estimate_tokens(messages, kw.get("max_tokens"))
        for p in self.cfg["providers"]:
            name, clients = p["name"], self.clients[p["name"]]
            model = model_for(self.cfg, role, name)
            if not model or not clients:
                continue
            if time.time() < self.down_until.get(f"{name}|{model}", 0):   # breaker is per MODEL (L42)
                errors.append(f"{name}/{model}: skipped (circuit open after a recent timeout)")
                continue
            tries = (self.cfg["budgets"]["llm_retries"] + 1) * len(clients)
            for attempt in range(tries):
                if not self._pick_key(name, model, est, errors):   # no key with room: don't send a doomed call
                    break
                try:
                    return self._call(role, name, model, messages, **dict(kw))
                except Exception as e:  # timeout, 429, 5xx, bad gateway…
                    k = self.key_idx[name]
                    errors.append(f"{name}/{model} key#{k + 1} try {attempt + 1}: {str(e)[:150]}")
                    self._log({"role": role, "provider": name, "model": model, "key": k + 1, "error": str(e)[:300]})
                    if _is_timeout(e):
                        # A slow model is likely to stay slow: bench THIS model (not the provider), move on NOW.
                        self.down_until[f"{name}|{model}"] = time.time() + self.cooldown_s
                        self._log({"provider": name, "model": model, "event": f"circuit open for {self.cooldown_s}s"})
                        break
                    if _is_out_of_credit(e):
                        # a paid key with no money left (402 / "insufficient credits"): out for the rest of the
                        # run — every later call goes straight to the next provider, no retries, no waiting
                        self.down_until[f"{name}|{model}"] = time.time() + 6 * 3600
                        self._log({"provider": name, "model": model, "key": k + 1,
                                   "event": "credit exhausted — provider skipped for the rest of the run"})
                        break
                    if _is_rate_limit(e):
                        wait = retry_after_seconds(str(e)) or 60
                        self.quota.rest(name, k, model, wait)   # this key+model rests exactly as long as asked
                        self._log({"provider": name, "model": model, "key": k + 1,
                                   "event": f"key resting {int(wait)}s (rate limit)"})
                        continue                                # _pick_key rotates to a key with room
                    if _is_fatal(e):
                        break  # bad model name / auth / too large — retrying won't help
                    time.sleep(min(2 ** attempt, 8))
        raise LLMError("all providers failed:\n  " + "\n  ".join(errors))

    def _pick_key(self, name: str, model: str, est: int, errors: list) -> bool:
        """Point key_idx at a key of `name` that has quota left for `model` (starting from the current one)."""
        n = len(self.clients[name])
        reasons = []
        for i in range(n):
            k = (self.key_idx[name] + i) % n
            why = self.quota.room(name, k, model, est)
            if not why:
                self.key_idx[name] = k
                return True
            reasons.append(f"key#{k + 1}: {why}")
        errors.append(f"{name}/{model}: no key with room — " + "; ".join(reasons))
        self._log({"provider": name, "model": model, "event": "skipped: " + "; ".join(reasons)[:200]})
        return False

    # ── for external workers (Aider, mini-swe-agent) that make their own calls ──
    def endpoints(self, role: str, est_tokens: int = 8000):
        """Healthy (provider, base_url, api_key, model) options for `role`, in fallback order. `est_tokens`:
        what the external worker will send within a minute (efficiency.endpoint_room: ~2 Aider calls), so
        an endpoint whose per-minute limit can't fit it is skipped up front, not after ~75 s of 413/429 (L46)."""
        for p in self.cfg["providers"]:
            name, model = p["name"], model_for(self.cfg, role, p["name"])
            if not (model and p["api_keys"]) or time.time() < self.down_until.get(f"{name}|{model}", 0):
                continue
            if self._pick_key(name, model, est_tokens, []):   # external workers send big prompts: need real room
                yield name, p["base_url"], p["api_keys"][self.key_idx[name]], model

    def mark_down(self, provider: str, reason: str, model: str | None = None):
        """Bench a slow/broken model (or, without a model, every model of that provider)."""
        until = time.time() + self.cooldown_s
        for p in self.cfg["providers"]:
            if p["name"] == provider:
                for tier in (self.cfg.get("models") or {}).values():
                    m = tier.get(provider)
                    if m and (model is None or m == model):
                        self.down_until[f"{provider}|{m}"] = until
        self._log({"provider": provider, "model": model, "event": f"circuit open for {self.cooldown_s}s",
                   "reason": reason[:200]})

    def record_external(self, role: str, provider: str, model: str, prompt_tokens: int,
                        completion_tokens: int, calls: int, latency_s: float, worker: str):
        """Fold usage reported by an external worker into the same meter and log."""
        self._account(role, model, calls, prompt_tokens, completion_tokens)
        if provider in self.key_idx:
            self.quota.add(provider, self.key_idx[provider], model, prompt_tokens + completion_tokens, max(calls, 1))
        self._log({"role": role, "provider": provider, "model": model, "worker": worker, "calls": calls,
                   "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                   "latency_s": round(latency_s, 2)})

    def chat_json(self, role: str, messages: list[dict], **kw) -> dict:
        """Like chat(), but insists on a JSON object back (retries once with a nudge)."""
        reply = self.chat(role, messages, **kw)
        try:
            return extract_json(reply)
        except ValueError:
            nudge = messages + [{"role": "assistant", "content": reply},
                                {"role": "user", "content": "Reply again with ONLY the valid JSON object, nothing else."}]
            return extract_json(self.chat(role, nudge, **kw))

    # ── internals ───────────────────────────────────────────────────────────
    def _call(self, role, provider, model, messages, **kw) -> str:
        t0 = time.time()
        client = self.clients[provider][self.key_idx[provider]]
        extra = dict((self.cfg.get("model_params") or {}).get(model) or {})   # e.g. reasoning_effort: low
        resp = client.chat.completions.create(
            model=model, messages=messages, temperature=kw.pop("temperature", 0.2), **{**extra, **kw})
        text = resp.choices[0].message.content or ""
        text = re.sub(r"<(think|thought)>.*?</\1>", "", text, flags=re.S)   # reasoning inlined (Gemma 4, Qwen)
        u = resp.usage
        rec = {"role": role, "provider": provider, "model": model,
               "prompt_tokens": getattr(u, "prompt_tokens", 0),
               "completion_tokens": getattr(u, "completion_tokens", 0),
               "latency_s": round(time.time() - t0, 2)}
        self._account(role, model, 1, rec["prompt_tokens"], rec["completion_tokens"])
        self.quota.add(provider, self.key_idx[provider], model, (rec["prompt_tokens"] or 0) + (rec["completion_tokens"] or 0))
        self._log(rec)
        return text

    def _account(self, role, model, calls, pt, ct):
        with self._lock:
            self.totals["calls"] += calls
            self.totals["prompt_tokens"] += pt
            self.totals["completion_tokens"] += ct
            m = self.by_model.setdefault(model, [0, 0])
            m[0] += pt; m[1] += ct
            self.by_role[role] = self.by_role.get(role, 0) + pt + ct

    def cost_usd(self) -> float:
        """Spend so far from the per-model price table in factory.yaml (USD per 1M tokens)."""
        prices = self.cfg.get("pricing", {}) or {}
        default = prices.get("default", [0, 0])
        with self._lock:
            return round(sum(pt * prices.get(m, default)[0] / 1e6 + ct * prices.get(m, default)[1] / 1e6
                             for m, (pt, ct) in self.by_model.items()), 4)

    def _log(self, rec: dict):
        if self.log_path:
            rec["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            with self.log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec) + "\n")


def _status(e: Exception) -> int:
    return getattr(e, "status_code", 0) or 0


def _is_timeout(e: Exception) -> bool:
    return "timed out" in str(e).lower() or "timeout" in type(e).__name__.lower()


def _is_rate_limit(e: Exception) -> bool:
    return _status(e) == 429


def _is_out_of_credit(e: Exception) -> bool:
    s = str(e).lower()
    return _status(e) == 402 or ("insufficient" in s and "credit" in s) or "payment required" in s


def _is_fatal(e: Exception) -> bool:
    return _status(e) in (400, 401, 403, 404, 413)  # 413 = request too large for this provider: retrying never helps


def extract_json(text: str) -> dict:
    """Pull the first JSON object out of a model reply (handles ```json fences and chatter)."""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)  # reasoning models
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    candidate = m.group(1) if m else text[text.find("{"): text.rfind("}") + 1]
    try:
        return json.loads(candidate)
    except Exception as e:
        raise ValueError(f"no valid JSON in reply: {text[:200]!r}") from e
