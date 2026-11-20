"""The APEX 2.0 systems in one read for the new Control Center (/api/apex2). Read-only: files and tables, no exchange call.

venues: every venue profile (apex/venue_profiles.py) with what is unverified, and whether its market is open now (apex/venue_calendar.py).
liquidation: mainnet's last liquidation watch (state/mainnet/liq_watch.json, written at each account read; absent until mainnet runs).
clone_groups: books whose daily returns move together (apex/clone_guard.py) over the shadow books' daily files, cached for an hour.
runners, trials: the one runner list and the firm-wide trial count.
"""
from __future__ import annotations

import json
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict

LIQ = Path("state/mainnet/liq_watch.json")
SHADOW = Path("state/fund/hl_shadow")
_cache: Dict[str, tuple] = {}


def _read(p: Path) -> dict:
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except Exception:
        return {}


def venues(now: datetime = None) -> list:
    from .. import venue_calendar as vc, venue_profiles as vp
    now = now or datetime.now(timezone.utc)
    out = []
    for name, p in vp.PROFILES.items():
        d = asdict(p)
        d.pop("verified", None)
        d["unverified"] = vp.unverified(name)
        try:
            d["now"] = vc.status(name, "", now)
        except (KeyError, ValueError):
            d["now"] = None
        out.append(d)
    return out


def clone_groups(folder: Path = SHADOW, ttl_s: float = 3600.0) -> dict:
    hit = _cache.get("clones")
    if hit and time.time() - hit[0] < ttl_s:
        return hit[1]
    from .. import clone_guard as cg
    try:
        g, short = cg.groups(cg._load(Path(folder)))
        res = {"threshold": cg.THRESHOLD, "window_days": cg.WINDOW, "groups": g, "too_little_history": short, "source": str(folder),
               "at": datetime.now(timezone.utc).isoformat()}
    except Exception as e:                                   # a missing or unreadable folder: say so, never a made-up answer
        res = {"error": f"{type(e).__name__}: {str(e)[:160]}", "source": str(folder)}
    _cache["clones"] = (time.time(), res)
    return res


def page() -> dict:
    from .. import runner_names as rn
    from ..trials import REGISTRY_TRIALS
    liq = _read(LIQ)
    return {"at": datetime.now(timezone.utc).isoformat(), "venues": venues(),
            "liquidation": liq or None, "clone_groups": clone_groups(),
            "runners": {"stack": list(rn.STACK_RUNNERS), "paper": list(rn.PAPER_RUNNERS)}, "trials": REGISTRY_TRIALS}
