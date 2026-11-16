"""Where alerts go, set from the Control Center so the owner never edits environment variables (HL_EDGE section 85).

state/app/alerts.json: {"server": "https://ntfy.sh", "topic": "<long random name>", "heartbeat_url": "...", "daily": true}.
An environment variable still wins when it is set (APEX_ALERT_URL, APEX_HEARTBEAT_URL), as before.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILE = ROOT / "state" / "app" / "alerts.json"


def load(path: Path = None) -> dict:
    try:
        return json.loads(Path(path or FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save(cfg: dict, path: Path = None) -> dict:
    p = Path(path or FILE)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=1), encoding="utf-8")
    os.replace(tmp, p)
    return cfg


def alert_url(path: Path = None) -> str:
    env = os.environ.get("APEX_ALERT_URL", "").strip()
    if env:
        return env
    c = load(path)
    return f"{(c.get('server') or 'https://ntfy.sh').rstrip('/')}/{c['topic']}" if c.get("topic") else ""


def heartbeat_url(path: Path = None) -> str:
    return os.environ.get("APEX_HEARTBEAT_URL", "").strip() or str(load(path).get("heartbeat_url") or "").strip()
