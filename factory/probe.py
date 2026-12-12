"""`factory doctor --model NAME [--provider P]`: does a model FIT the factory, not just answer? (Saturday kit)

A few hundred tokens per model. Checks, against the `probe:` block in factory.yaml (measured run needs):
  1. reachable: the provider lists the model; its context window (from the listing, else model_info)
  2. answers JSON correctly, and how long the first token takes (busy free-tier queues)
  3. hidden "thinking" overhead: output tokens spent on the reply "OK" (GLM: 140 → 2 with thinking off)
  4. rate limits: from the provider's x-ratelimit-* response headers when it sends them, else `limits:`
Then a verdict per need and the YAML to paste (model_info / model_params / limits). Changes nothing.
"""
from __future__ import annotations

import re
import time

from openai import OpenAI

from .config import provider_headers

DEFAULTS = {"run_tokens": 75000, "largest_call": 18000, "min_context": 32000, "runs_needed": 3,
            "max_ok_tokens": 20, "max_first_token_s": 20, "min_rpm": 10}


def _limits_from_headers(h: dict, units: dict | None = None) -> dict:
    """Normalise the many x-ratelimit-* spellings → {rpm, rps, tpm, tpd, tpmonth, remaining_*}. A bare
    'requests'/'tokens' header means per minute unless `units` says otherwise (Groq: requests = per DAY)."""
    units = units or {}
    out: dict[str, float] = {}
    for k, v in h.items():
        k = k.lower()
        if "ratelimit" not in k:
            continue
        try:
            n = float(str(v).split(",")[0].split(";")[0])
        except ValueError:
            continue
        rem = "remaining" in k
        unit = ("tpmonth" if "month" in k else "tpd" if re.search(r"day|24h", k) else
                "tpm" if re.search(r"minute|tokens$|tokens-?min", k) else "tps" if "second" in k else "tpm")
        if re.search(r"req", k):
            unit = "rps" if "second" in k else "rpd" if re.search(r"day|24h", k) else "rpm"
            if re.search(r"requests$", k) and units.get("requests"):
                unit = units["requests"]
        elif re.search(r"tokens$", k) and units.get("tokens"):
            unit = units["tokens"]
        elif "token" not in k:
            continue
        out[("remaining_" if rem else "") + unit] = n
    return out


def _context(client: OpenAI, model: str, cfg: dict) -> tuple[int | None, bool]:
    """(context window, listed?) — the provider's listing when it says, else model_info."""
    try:
        for m in client.models.list().data:
            if m.id == model:
                d = m.model_dump() if hasattr(m, "model_dump") else {}
                ctx = d.get("max_context_length") or d.get("context_length") or d.get("context_window")
                info = (cfg.get("model_info") or {}).get(model) or {}
                return ctx or info.get("context"), True
        return None, False
    except Exception:
        return ((cfg.get("model_info") or {}).get(model) or {}).get("context"), True   # no listing offered


def probe(cfg: dict, model: str, provider: str | None = None) -> int:
    need = {**DEFAULTS, **(cfg.get("probe") or {})}
    provs = [p for p in cfg["providers"] if (provider is None or p["name"] == provider) and p.get("api_key")]
    if not provs:
        print(f"no provider with a key{f' named {provider}' if provider else ''} — add its key to .env")
        return 1
    found = False
    for p in provs:
        client = OpenAI(base_url=p["base_url"], api_key=p["api_key"], timeout=cfg["budgets"]["llm_timeout_s"],
                        max_retries=0, default_headers=provider_headers(cfg, p["name"]) or None)
        ctx, listed = _context(client, model, cfg)
        if not listed:
            if provider:
                print(f"== {p['name']}: does not list {model}")
            continue
        found = True
        print(f"\n== {model} on {p['name']}")
        extra = dict((cfg.get("model_params") or {}).get(model) or {})
        verdict: list[tuple[bool | None, str]] = []
        tokens = 0
        # 2. JSON + latency (raw response → headers)
        hdr: dict = {}
        try:
            t0 = time.time()
            raw = client.chat.completions.with_raw_response.create(
                model=model, temperature=0.2, **extra,
                messages=[{"role": "user", "content": 'Return ONLY this JSON with the sum filled in: {"answer": <17+25>}'}])
            hdr = dict(raw.headers)
            r = raw.parse()
            text = r.choices[0].message.content or ""
            tokens += (r.usage.total_tokens if r.usage else 0)
            ok = bool(re.search(r'"answer"\s*:\s*42\b', text))
            verdict.append((ok, f"JSON answer {'correct' if ok else 'WRONG: ' + text[:80]!r} in {time.time() - t0:.1f}s"))
        except Exception as e:
            msg = str(e).splitlines()[0][:200]
            hint = (" → this key has no API plan (Mistral 12 Dec: its free tier covers the Vibe app, not the API); "
                    "use another provider or a paid/organiser key") if "402" in msg else (
                    " → rate-limited right now: probe again in a minute" if "429" in msg else "")
            print(f"   FAIL  {msg}{hint}")
            continue
        # 3. thinking overhead
        try:
            r = client.chat.completions.create(model=model, temperature=0, **extra,
                                               messages=[{"role": "user", "content": "Reply with exactly: OK"}])
            out_t = r.usage.completion_tokens if r.usage else None
            tokens += (r.usage.total_tokens if r.usage else 0)
            ok = out_t is not None and out_t <= need["max_ok_tokens"]
            verdict.append((ok, f"'OK' cost {out_t} output tokens" + ("" if ok else
                            " — hidden thinking: add a model_params entry to switch it off (or lower reasoning)")))
        except Exception as e:
            verdict.append((None, f"thinking check failed: {str(e)[:100]}"))
        # first token (streamed)
        from .cli import first_token_seconds
        ft = first_token_seconds(client, model)
        tokens += 400 if ft is not None else 0   # upper bound of that call
        verdict.append((ft is not None and ft <= need["max_first_token_s"],
                        f"first token {'timeout' if ft is None else f'{ft:.1f}s'}"))
        # 1. context
        verdict.append((None if ctx is None else ctx >= need["min_context"],
                        f"context {ctx if ctx else 'unknown (not listed; set model_info)'} "
                        f"(need ≥ {need['min_context']})"))
        # 4. limits
        lim = _limits_from_headers(hdr, (need.get("header_units") or {}).get(p["name"]))
        conf = (cfg.get("limits") or {}).get(p["name"]) or {}
        src = " + ".join(x for x, y in (("factory.yaml limits (win)", conf), ("provider headers", lim)) if y) or "unknown"
        L = {**lim, **conf}   # hand-checked limits beat headers, whose meaning varies by provider
        rpm = L.get("rpm") or (L["rps"] * 60 if L.get("rps") else None)
        tpm, tpd = L.get("tpm"), L.get("tpd")
        verdict.append((None if tpm is None else tpm >= need["largest_call"],
                        f"tokens/minute {int(tpm) if tpm else 'unknown'} (largest call ≈ {need['largest_call']})"))
        verdict.append((None if rpm is None else rpm >= need["min_rpm"],
                        f"requests/minute {int(rpm) if rpm else 'unknown'} (want ≥ {need['min_rpm']})"))
        if tpd:
            runs = tpd / need["run_tokens"]
            verdict.append((runs >= need["runs_needed"], f"tokens/day {int(tpd)} ≈ {runs:.1f} runs "
                                                         f"(a run ≈ {need['run_tokens']}; want ≥ {need['runs_needed']})"))
        elif L.get("tpmonth"):
            verdict.append((True, f"tokens/month {int(L['tpmonth'])} ≈ {L['tpmonth'] / need['run_tokens']:.0f} runs"))
        else:
            verdict.append((None, "daily token cap unknown — watch the quota table on the dashboard"))
        for ok, msg in verdict:
            print(f"   {'PASS' if ok else '????' if ok is None else 'FAIL'}  {msg}")
        print(f"   limits from: {src}" + (f" {lim}" if lim else ""))
        print(f"   probe used ≈ {tokens} tokens")
        snippet = []
        if ctx and model not in (cfg.get("model_info") or {}):
            snippet.append(f"model_info:\n  {model}: {{context: {ctx}, max_output: 8192}}")
        if lim and not conf:
            keep = {k: int(v) for k, v in lim.items() if not k.startswith("remaining") and k in ("rpm", "tpm", "rpd", "tpd")}
            if L.get("rps") and "rpm" not in keep:
                keep["rpm"] = int(L["rps"] * 60)
            if keep:
                snippet.append(f"limits:\n  {p['name']}: {keep}")
        if snippet:
            print("   paste into the profile:\n     " + "\n     ".join("\n".join(snippet).splitlines()))
        bad = [m for ok, m in verdict if ok is False]
        print(f"   VERDICT: {'fits the factory ✅' if not bad else 'tune before use ⚠ — ' + '; '.join(bad)[:200]}")
    if not found:
        print(f"no configured provider lists {model} (try `factory doctor --list-models`)")
        return 1
    return 0
