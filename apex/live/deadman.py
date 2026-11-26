"""Hyperliquid `scheduleCancel` dead-man's switch with hard `exch_stops` mutual-exclusion interlock.

Why the interlock is mandatory
  Hyperliquid's `scheduleCancel` cancels ALL open orders on the account when its deadline passes —
  including resting reduce-only protective stop-loss orders (`exch_stops.py`). Enabling both at once
  would wipe out the account's disaster stop-losses during the exact host outage `exch_stops` exists
  to protect against.

Protocol invariants enforced here (and inside `mainnet.make_exchange`'s signer):
  1. Strict opt-in: `schedule_cancel` defaults to `False` and is only on as JSON `True`.
  2. Hard mutual exclusion: refused whenever `exch_stops` is enabled (`exch_stops.switched_on(cfg)`).
  3. Minimum lead time: Hyperliquid requires `time >= now_ms + 5_000` (`MIN_LEAD_MS`).
  4. UTC daily trigger budget: Hyperliquid limits triggers to `10` per UTC day (resets 00:00 UTC);
     we enforce a durable local ceiling of `MAX_DAILY_TRIGGERS = 8` before refusing further arms.
  5. No vault/sub-account actions and no unexpected payload keys.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Tuple

from ..fsutil import read_json_safe, write_durable
from . import exch_stops as xs

MIN_LEAD_MS = 5_000
DEFAULT_LEAD_MS = 360_000          # 6 min (> 5-min fast loop cadence)
MAX_LEAD_MS = 24 * 3600 * 1000     # 24h upper sanity bound
HL_DAILY_TRIGGER_LIMIT = 10        # Hyperliquid protocol hard limit per UTC day
MAX_DAILY_TRIGGERS = 8             # local safety ceiling leaving 2 triggers of headroom
STATE_FILE = "deadman.json"


def switched_on(cfg: Any) -> bool:
    """True only when `cfg['schedule_cancel']` is strictly the boolean `True`."""
    return isinstance(cfg, Mapping) and cfg.get("schedule_cancel") is True


def interlock_refusal(cfg: Any) -> Optional[str]:
    """Return a refusal reason if `exch_stops` is enabled, else None."""
    if xs.switched_on(cfg):
        return (
            "scheduleCancel while exch_stops is enabled "
            "(HL scheduleCancel cancels all open orders including resting protective stops)"
        )
    return None


def schedule_cancel_refusal(
    action: Any,
    cfg: Any,
    *,
    request: Optional[Mapping[str, Any]] = None,
    now_ms: Optional[int] = None,
) -> Optional[str]:
    """Signer-level validation for a Hyperliquid `scheduleCancel` action.

    Returns a non-empty refusal reason whenever the action must be rejected, or None when valid.
    """
    if not isinstance(action, Mapping) or action.get("type") != "scheduleCancel":
        return "a malformed scheduleCancel action"
    if isinstance(request, Mapping) and request.get("vaultAddress"):
        return "a scheduleCancel action for a vault or sub-account"
    extra_keys = set(action.keys()) - {"type", "time"}
    if extra_keys:
        return f"a scheduleCancel action with unexpected fields ({', '.join(sorted(extra_keys))})"
    why_lock = interlock_refusal(cfg)
    if why_lock:
        return why_lock
    if not switched_on(cfg):
        return "a scheduleCancel action while schedule_cancel is off"
    if "time" in action and action["time"] is not None:
        t = action["time"]
        if isinstance(t, bool) or not isinstance(t, int):
            return "a scheduleCancel action whose time is not an integer epoch-ms"
        now = int(time.time() * 1000) if now_ms is None else int(now_ms)
        if t < now + MIN_LEAD_MS:
            return f"a scheduleCancel time less than {MIN_LEAD_MS} ms in the future"
        if t > now + MAX_LEAD_MS:
            return f"a scheduleCancel time more than {MAX_LEAD_MS} ms in the future"
    return None


def build_arm_action(now_ms: int, lead_ms: int = DEFAULT_LEAD_MS) -> dict:
    if isinstance(lead_ms, bool) or not isinstance(lead_ms, int):
        raise ValueError("lead_ms must be an integer")
    if lead_ms < MIN_LEAD_MS or lead_ms > MAX_LEAD_MS:
        raise ValueError(f"lead_ms must be between {MIN_LEAD_MS} and {MAX_LEAD_MS}")
    return {"type": "scheduleCancel", "time": int(now_ms) + int(lead_ms)}


def build_clear_action() -> dict:
    return {"type": "scheduleCancel"}


def utc_day(epoch_ms: int) -> str:
    return datetime.fromtimestamp(int(epoch_ms) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def load_state(path: Path) -> dict:
    raw = read_json_safe(Path(path), default={})
    return dict(raw) if isinstance(raw, dict) else {}


def save_state(path: Path, state: Mapping[str, Any]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    write_durable(p, dict(state))


def record_trigger_if_expired(path: Path, *, now_ms: Optional[int] = None) -> dict:
    """If a previously armed deadline passed without being cleared, count it against that UTC day's budget."""
    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    st = load_state(path)
    armed_until = st.get("armed_until_ms")
    if isinstance(armed_until, int) and not isinstance(armed_until, bool) and now >= armed_until:
        day = utc_day(armed_until)
        counts = dict(st.get("daily_triggers") or {})
        counts[day] = int(counts.get(day, 0)) + 1
        # Keep only recent 14 UTC days so the state file never grows unbounded.
        recent_days = sorted(counts.keys())[-14:]
        st["daily_triggers"] = {d: int(counts[d]) for d in recent_days}
        st["armed_until_ms"] = None
        st["last_expired_ms"] = armed_until
        save_state(path, st)
    return st


def triggers_today(state: Mapping[str, Any], *, now_ms: Optional[int] = None) -> int:
    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    counts = state.get("daily_triggers")
    if not isinstance(counts, Mapping):
        return 0
    return int(counts.get(utc_day(now), 0) or 0)


def can_arm(
    cfg: Any,
    state_path: Path,
    *,
    now_ms: Optional[int] = None,
    lead_ms: int = DEFAULT_LEAD_MS,
    max_daily_triggers: int = MAX_DAILY_TRIGGERS,
) -> Tuple[bool, str]:
    """Check every invariant before arming or refreshing Hyperliquid `scheduleCancel`."""
    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    why_lock = interlock_refusal(cfg)
    if why_lock:
        return False, why_lock
    if not switched_on(cfg):
        return False, "schedule_cancel is off"
    if isinstance(lead_ms, bool) or not isinstance(lead_ms, int) or lead_ms < MIN_LEAD_MS or lead_ms > MAX_LEAD_MS:
        return False, f"lead_ms {lead_ms!r} outside [{MIN_LEAD_MS}, {MAX_LEAD_MS}]"
    cap = min(int(max_daily_triggers), HL_DAILY_TRIGGER_LIMIT)
    st = record_trigger_if_expired(state_path, now_ms=now)
    used = triggers_today(st, now_ms=now)
    if used >= cap:
        return False, f"daily scheduleCancel trigger budget exhausted ({used}/{cap} triggers on {utc_day(now)} UTC)"
    return True, ""


def arm_or_refresh(
    ex: Any,
    cfg: Any,
    state_path: Path,
    *,
    now_ms: Optional[int] = None,
    lead_ms: int = DEFAULT_LEAD_MS,
    max_daily_triggers: int = MAX_DAILY_TRIGGERS,
) -> dict:
    """Send a `scheduleCancel` deadline through the guarded mainnet exchange and record it durably."""
    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    ok, reason = can_arm(cfg, state_path, now_ms=now, lead_ms=lead_ms, max_daily_triggers=max_daily_triggers)
    if not ok:
        raise RuntimeError(f"refusing deadman arm: {reason}")
    action = build_arm_action(now, lead_ms=lead_ms)
    ex.privatePostExchange({"action": action})
    st = load_state(state_path)
    st["armed_until_ms"] = action["time"]
    st["last_armed_ms"] = now
    save_state(state_path, st)
    return st


def clear(ex: Any, state_path: Path, *, now_ms: Optional[int] = None) -> dict:
    """Clear an armed `scheduleCancel` deadline cleanly on orderly shutdown/disarm."""
    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    st = record_trigger_if_expired(state_path, now_ms=now)
    ex.privatePostExchange({"action": build_clear_action()})
    st["armed_until_ms"] = None
    st["last_cleared_ms"] = now
    save_state(state_path, st)
    return st
