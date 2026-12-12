"""Load the factory profile (factory.yaml) and secrets (.env).

Everything problem-specific comes through here, so the rest of the engine never
hard-codes a model name, command or path.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
LOCAL = ROOT / "factory.local.yaml"   # Settings changed on the dashboard (Settings tab); gitignored; applied LAST


def load_config(path: str | Path = ROOT / "factory.yaml") -> dict:
    load_dotenv(ROOT / ".env")  # API keys live only in .env / the environment
    cfg = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    apply_local(cfg)
    return resolve_keys(cfg)


def deep_merge(a: dict, b: dict) -> dict:
    for k, v in (b or {}).items():
        a[k] = deep_merge(a.get(k, {}), v) if isinstance(v, dict) and isinstance(a.get(k), dict) else v
    return a


def local_overrides() -> dict:
    try:
        return yaml.safe_load(LOCAL.read_text(encoding="utf-8")) or {} if LOCAL.exists() else {}
    except (OSError, yaml.YAMLError):
        return {}


def apply_local(cfg: dict) -> dict:
    """Dashboard settings win over factory.yaml AND over a --profile (call again after layering a profile)."""
    local = local_overrides()
    deep_merge(cfg, local)
    clock = (local.get("dashboard") or {}).get("clock")
    if isinstance(clock, dict):            # the clock is REPLACED, not merged (removing an entry must stick)
        cfg.setdefault("dashboard", {})["clock"] = clock
    return cfg


def resolve_keys(cfg: dict) -> dict:
    """Look up API keys for every provider (call again after layering a profile). Model names may come
    from .env too: models.<tier>.<provider>: "${NVIDIA_MODEL_DEFAULT:-nvidia/...}"."""
    cfg["models"] = expand(cfg.get("models") or {})
    for p in cfg["providers"]:
        p["base_url"] = expand(p["base_url"])   # e.g. Cloudflare: .../accounts/${CLOUDFLARE_ACCOUNT_ID}/ai/v1
        if "/accounts//" in p["base_url"]:
            p["api_keys"], p["api_key"] = [], ""    # a needed value (account id) is missing → provider off
            continue
        # api_key_env may be one name or a list (several keys → rotate on rate limits)
        names = p["api_key_env"] if isinstance(p["api_key_env"], list) else [p["api_key_env"]]
        p["api_keys"] = [os.environ[n] for n in names if os.environ.get(n)]
        p["api_key"] = p["api_keys"][0] if p["api_keys"] else ""
    return cfg


def model_for(cfg: dict, role: str, provider: str) -> str | None:
    """Which model a role uses on a given provider (None = provider has no model for it)."""
    tier = cfg["roles"].get(role, "default")
    return cfg["models"].get(tier, {}).get(provider)


def expand(value):
    """${NAME} → the environment variable (from .env), so tokens never sit in factory.yaml."""
    if isinstance(value, str):
        # ${NAME} or ${NAME:-default}: values (model names, account ids) can live in .env
        return re.sub(r"\$\{(\w+)(?::-([^}]*))?\}", lambda m: os.environ.get(m.group(1)) or (m.group(2) or ""), value)
    if isinstance(value, dict):
        return {k: expand(v) for k, v in value.items()}
    if isinstance(value, list):
        return [expand(v) for v in value]
    return value


def provider_headers(cfg: dict, provider: str) -> dict:
    """Extra HTTP headers a provider wants on every call (team id, recorder tags…) — gap A."""
    p = next((p for p in cfg.get("providers", []) if p["name"] == provider), {})
    return {str(k): str(v) for k, v in expand(p.get("headers") or {}).items() if str(v)}


def model_info(cfg: dict, model: str) -> dict:
    """Context window / max output per model (external workers need it; unknown → defaults)."""
    mi = cfg.get("model_info") or {}
    return {"context": 131072, "max_output": 8192, **(mi.get("default") or {}), **(mi.get(model) or {})}


def lever(cfg: dict, name: str) -> bool:
    """A Story 33 efficiency switch (factory.yaml `efficiency:`). Absent = off = the old behaviour."""
    return bool((cfg.get("efficiency") or {}).get(name, False))
