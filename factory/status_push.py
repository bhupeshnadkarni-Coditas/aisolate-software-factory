"""STATUS PUSH (gap C) — post the organiser-shaped status block to Slack, Teams or any URL.

status:
  push:
    - {url: "${SLACK_WEBHOOK_URL}", format: slack}       # Slack incoming webhook
    - {url: "${TEAMS_WEBHOOK_URL}", format: teams}       # Teams incoming webhook / workflow
    - {url: https://status.aifwd.example/api, format: json, headers: {Authorization: "Bearer ${STATUS_TOKEN}"}}
    - {url: https://…, format: text}                     # the block as plain text
Every heartbeat (status.interval_min) and once at the end. Zero tokens. Results → runs/<id>/status_push.log.
"""
from __future__ import annotations

import json
import time
import urllib.request
from pathlib import Path

from .config import expand


def body(fmt: str, block: str, snap: dict) -> tuple[bytes, str]:
    if fmt == "slack":
        return json.dumps({"text": f"```{block}```"}).encode(), "application/json"
    if fmt == "teams":
        return json.dumps({"text": block.replace("\n", "  \n")}).encode(), "application/json"
    if fmt == "json":
        return json.dumps({**snap, "status_text": block}).encode(), "application/json"
    return block.encode(), "text/plain; charset=utf-8"


def send(targets: list[dict], block: str, snap: dict, run_dir: Path | None = None) -> list[str]:
    results = []
    for t in targets:
        t = expand(t)
        url, fmt = t.get("url", ""), t.get("format", "json")
        if not url:
            results.append(f"skipped ({fmt}): no url — is the env variable set in .env?")
            continue
        data, ctype = body(fmt, block, snap)
        req = urllib.request.Request(url, data=data, method="POST",
                                     headers={"Content-Type": ctype, "User-Agent": "software-factory",
                                              **{str(k): str(v) for k, v in (t.get("headers") or {}).items()}})
        try:
            with urllib.request.urlopen(req, timeout=int(t.get("timeout_s", 10))) as r:
                results.append(f"ok {r.status} → {fmt} {url[:60]}")
        except Exception as e:
            results.append(f"FAILED → {fmt} {url[:60]}: {str(e)[:120]}")
    if run_dir:
        with (run_dir / "status_push.log").open("a", encoding="utf-8") as f:
            f.write("".join(f"{time.strftime('%H:%M:%S')} {r}\n" for r in results))
    return results
