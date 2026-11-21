"""Where alerts go, set from the Control Center so the owner never edits environment variables (HL_EDGE section 85).

state/app/alerts.json: {"server": "https://ntfy.sh", "topic": "<long random name>", "heartbeat_url": "...", "daily": true, "deadman": true}.
An environment variable still wins when it is set (APEX_ALERT_URL, APEX_HEARTBEAT_URL), as before.
"deadman" (ON whenever a topic is set, unless it is false; lane E1, 2026-11-18) lets apex/live/quiet_alert.py and the hourly tick keep one
delayed message waiting on the ntfy server, delivered only if this PC stops replacing it: see deadman_url. Until then it was off unless
true and only while mainnet was armed, so with the PC off or offline nothing at all reached the phone for the testnet and paper loops.
"heartbeat_url" (optional, a third-party service such as healthchecks.io, so opt-in): pinged by the hourly tick and by the testnet loop
through beat(); register_heartbeat() checks and saves it.
"""
from __future__ import annotations

import json
import os
import secrets
from pathlib import Path
from typing import Callable, Dict, Optional

ROOT = Path(__file__).resolve().parents[1]
FILE = ROOT / "state" / "app" / "alerts.json"
DEADMAN_ID = "apex-deadman"            # the ntfy sequence id of the one waiting message: a new one under the same id replaces it
TICK_DEADMAN_ID = "apex-deadman-tick"  # the hourly tick's own, kept only while the quiet_alert loop is not running (quiet_alert.backstop)
BEATS = ROOT / "state" / "app"         # beat_<source>.json: when each loop last said it was alive (quiet_alert watches them)


def load(path: Path = None) -> dict:
    """The saved settings; {} when there are none. A damaged file falls back to its .bak (fsutil.read_json_safe). Never raises."""
    from .fsutil import read_json_safe
    try:
        d = read_json_safe(Path(path or FILE), {}, notify=lambda m: None)    # no alert from here: popup itself reads this file
    except OSError:
        return {}
    return d if isinstance(d, dict) else {}


def save(cfg: dict, path: Path = None) -> dict:
    from .fsutil import write_durable
    write_durable(Path(path or FILE), cfg, indent=1)
    return cfg


def alert_url(path: Path = None) -> str:
    env = os.environ.get("APEX_ALERT_URL", "").strip()
    if env:
        return env
    c = load(path)
    return f"{(c.get('server') or 'https://ntfy.sh').rstrip('/')}/{c['topic']}" if c.get("topic") else ""


def heartbeat_url(path: Path = None) -> str:
    return os.environ.get("APEX_HEARTBEAT_URL", "").strip() or str(load(path).get("heartbeat_url") or "").strip()


def ntfy_headers(path: Path = None) -> Dict[str, str]:
    """Audit V08: optional ntfy Bearer access token from APEX_NTFY_TOKEN or state/app/alerts.json['token']."""
    tok = os.environ.get("APEX_NTFY_TOKEN", "").strip() or str(load(path).get("token") or "").strip()
    return {"Authorization": f"Bearer {tok}"} if tok else {}


def deadman_id(path: Path = None) -> str:
    """Audit V08: per-install dead-man sequence id when configured, else the default DEADMAN_ID."""
    val = str(load(path).get("deadman_id") or "").strip()
    return val or DEADMAN_ID


def tick_deadman_id(path: Path = None) -> str:
    """Audit V08: per-install hourly-tick dead-man sequence id when configured, else TICK_DEADMAN_ID."""
    val = str(load(path).get("tick_deadman_id") or "").strip()
    return val or TICK_DEADMAN_ID


def ensure_deadman_ids(cfg: dict) -> dict:
    """Populate unguessable per-install dead-man sequence ids on an alert config (Audit V08)."""
    out = dict(cfg)
    if not str(out.get("deadman_id") or "").strip():
        out["deadman_id"] = "apex-dm-" + secrets.token_hex(8)
    if not str(out.get("tick_deadman_id") or "").strip():
        out["tick_deadman_id"] = "apex-dmt-" + secrets.token_hex(8)
    return out


def deadman_on(path: Path = None) -> bool:
    """The off-machine dead-man is on: a topic is saved and "deadman" is not switched off (false). ON by default since lane E1."""
    c = load(path)
    return bool(c.get("topic")) and c.get("deadman") is not False


def deadman_url(path: Path = None, even_if_off: bool = False, seq: Optional[str] = None) -> str:
    """Where the off-machine dead-man message is scheduled, replaced and cancelled: <server>/<topic>/<seq> (ntfy's documented
    dead man's switch, docs.ntfy.sh/publish "Scheduled delivery", read 2026-11-17). Built only from the ntfy topic saved here, never from
    APEX_ALERT_URL, which may point at something that is not ntfy. Empty when there is no topic or "deadman" is false; even_if_off gives
    the address anyway, to cancel a message scheduled before the switch was turned off."""
    c = load(path)
    if not c.get("topic") or not (even_if_off or c.get("deadman") is not False):
        return ""
    use_seq = seq if seq is not None else (str(c.get("deadman_id") or "").strip() or DEADMAN_ID)
    return f"{(c.get('server') or 'https://ntfy.sh').rstrip('/')}/{c['topic']}/{use_seq}"


def register_heartbeat(url: str, path: Path = None) -> dict:
    """Saves a healthchecks.io-style ping address (the owner's, from the app's alert settings), or removes it when url is empty. Only
    https is taken: the address is a secret of its own (anyone holding it can mark the check alive). Returns the saved settings."""
    url = str(url or "").strip()
    if url and (not url.startswith("https://") or any(ch.isspace() for ch in url)):
        raise ValueError("the heartbeat address must be one https:// address")
    cfg = load(path)
    if url:
        cfg["heartbeat_url"] = url
    else:
        cfg.pop("heartbeat_url", None)
    return save(cfg, path)


def beat_path(source: str, folder: Optional[Path] = None) -> Path:
    return Path(folder or BEATS) / f"beat_{source}.json"


def last_beat(source: str, folder: Optional[Path] = None) -> Optional[str]:
    try:
        return str(json.loads(beat_path(source, folder).read_text(encoding="utf-8")).get("at") or "") or None
    except (OSError, ValueError, AttributeError):
        return None


def beat(source: str, get: Optional[Callable] = None, folder: Optional[Path] = None, url: str = "") -> str:
    """A loop's sign of life: writes state/app/beat_<source>.json (which the quiet_alert loop watches, to say when the loop goes quiet and
    when it is back), then pings the heartbeat address if the owner set one (an outside service that tells the owner when the pings stop;
    none set: the ntfy dead-man covers a PC that is off). "off", "sent" or "failed: <error type>". Never raises: a lost beat must not stop
    the loop, and the outside check alerting on it is then right."""
    import time as _time
    try:
        from .fsutil import write_durable
        write_durable(beat_path(source, folder), {"at": _time.strftime("%Y-%m-%dT%H:%M:%S+00:00", _time.gmtime()), "pid": os.getpid()}, backup=False)
    except Exception:
        pass
    try:
        url = (url or heartbeat_url()).strip()
    except Exception:
        url = ""
    if not url:
        return "off"
    try:
        if get is None:
            import requests
            get = requests.get
        get(url, timeout=10).raise_for_status()
        return "sent"
    except Exception as e:
        return f"failed: {type(e).__name__}"
