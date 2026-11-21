"""When the day's targets are built and traded (audit 2026-11-21, S02 and Y06). NEEDS OWNER GO: off unless the owner's file SWITCH exists.

Research decides at day D's close, 00:00 UTC of D+1, and fills there (GROUND_TRUTH section 2; HL_EDGE 119, 132). Live today runs two
20-hour clocks in a row: hl_shadow rebuilds the targets 20 h after its last start, a time of day that drifts about 4 h a day, and each
runner trades the file only when 20 h have passed since its last full trade. A day's targets reached the books 1 to 35 h after the close.

With SWITCH present:
- hl_shadow.due: the targets are rebuilt at the first tick after the close (REBUILD_AFTER), and every tick after it until a build has
  finished, instead of 20 h after the last start (Y06).
- stack_exec.run and hl_core_exec.run: a runner's daily trade is a targets file whose as_of it has not yet traded in full, at the next
  pass, instead of 20 h since its last full trade (S02). One trade a day per as_of, as the research rebalances, and a pass that does not
  do its job is tried again the next hour, as today.
- the testnet copy's loop (HH:20) and the mainnet pilot's full pass (HH:25) wait while the day's rebuild is still running, to HH:50 at
  most, so they trade the new file in the same hour instead of the next. They still make one pass an hour.
Without it every one of these behaves exactly as before."""
from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Optional

import pandas as pd

SWITCH = Path("state/fund/TARGETS_AT_CLOSE")        # the owner's switch: an empty file. Absent, nothing here changes anything
REBUILD_AFTER = pd.Timedelta(0)                       # the day's rebuild may start this long after 00:00 UTC
REBUILDING = "rebuilding.json"                        # in hl_shadow's folder while a build runs, with the switch on only
REBUILD_FRESH = pd.Timedelta(minutes=45)              # an older mark is a build that died: nobody waits for it
WAIT_UNTIL_MIN = 50                                   # a loop's pass waits for a running rebuild at most to HH:50, so the hour still gets its pass
WAIT_STEP_S = 30.0


def on(switch: Optional[Path] = None) -> bool:
    return Path(switch or SWITCH).exists()


def _naive(now: pd.Timestamp) -> pd.Timestamp:
    now = pd.Timestamp(now)
    return now.tz_convert("UTC").tz_localize(None) if now.tzinfo else now


def anchor(now: pd.Timestamp) -> pd.Timestamp:
    """The latest time at or before now at which a day's rebuild may start: the last close plus REBUILD_AFTER."""
    now = _naive(now)
    a = now.normalize() + REBUILD_AFTER
    return a if now >= a else a - pd.Timedelta(days=1)


def rebuild_due(ran: pd.Timestamp, now: pd.Timestamp) -> bool:
    """ran: the start of the last finished build (summary.json "ran"). Due when that start is before the last anchor."""
    return _naive(ran) < anchor(now)


def traded_as_of(last: dict, as_of) -> Optional[str]:
    """The as_of a runner last traded in full (last_run.json "as_of_traded"). Before the switch first wrote it: the file's as_of if the
    last full trade came after that day's close, so turning the switch on does not trade the day's targets a second time."""
    if "as_of_traded" in last:
        return last["as_of_traded"]
    try:
        if as_of is not None and last.get("last_traded") and pd.Timestamp(last["last_traded"]) >= pd.Timestamp(as_of) + pd.Timedelta(days=1):
            return str(as_of)
    except (ValueError, TypeError):
        pass
    return None


@contextmanager
def building(state: Path, now: pd.Timestamp):
    """hl_shadow.run's mark that a build is running, with the switch on only: the loops wait for it rather than trade the old file."""
    if not on():
        yield
        return
    p = Path(state) / REBUILDING
    try:
        p.write_text(json.dumps({"started": _naive(now).isoformat(timespec="seconds"), "pid": os.getpid()}), encoding="utf-8")
    except OSError:                                    # a mark that cannot be written only means a loop does not wait
        pass
    try:
        yield
    finally:
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass


def _rebuilding(state: Path, now: pd.Timestamp) -> bool:
    try:
        started = pd.Timestamp(json.loads((Path(state) / REBUILDING).read_text(encoding="utf-8"))["started"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return pd.Timedelta(0) <= now - started < REBUILD_FRESH


def targets_pending(now: pd.Timestamp, state: Optional[Path] = None) -> bool:
    """With the switch on: the day's rebuild has not finished, and a tick is building it now (its mark is fresh) or this is the close's hour
    (the tick may not have reached the step yet). Never at or after HH:WAIT_UNTIL_MIN. Off: always False."""
    try:
        if not on():
            return False
        from . import hl_shadow
        now = _naive(now)
        state = Path(state or hl_shadow.STATE)
        if now.minute >= WAIT_UNTIL_MIN:
            return False
        a = anchor(now)
        if not (_rebuilding(state, now) or a <= now < a + pd.Timedelta(hours=1)):
            return False
        return bool(hl_shadow.due(state, now))
    except Exception:                                  # called outside the loops' own guards: no reason here may hold or end a pass
        return False


def wait_for_targets(clock: Callable[[], pd.Timestamp] = lambda: pd.Timestamp.now(tz="UTC"), sleep: Callable[[float], None] = time.sleep,
                     state: Optional[Path] = None) -> float:
    """Sleeps while targets_pending; returns the seconds waited. Off: returns 0 at once, having read nothing but the switch."""
    waited = 0.0
    while targets_pending(clock(), state):
        sleep(WAIT_STEP_S)
        waited += WAIT_STEP_S
    return waited
