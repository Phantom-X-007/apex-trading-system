"""Tells the owner when the armed mainnet loop goes quiet, from a process that is not that loop (lane L3, 2026-11-17; HL_EDGE section 78).

Why
  The pilot's stops (10 % from the peak, a 3 % day) run inside `python -m apex.live.mainnet --loop` on the owner's PC. If that loop dies,
  hangs or cannot reach the exchange, nothing on the PC closes the real positions, and the loop's own alerts stop with it.

What it watches
  state/mainnet/book/last_watch.json, which stack_exec.run writes after every limit check the loop completes: every 5 minutes, and at the
  start of each hourly pass. With state/mainnet/ARMED in place and no check completed for more than QUIET_MIN (12) minutes the owner is
  told once, by the path every other alert takes (hl_status.popup: the ntfy topic and the screen). A reminder follows an hour later and
  then at doubling gaps up to every six hours, and one all-clear when a check completes again. Nothing is sent while mainnet is not armed.
  Under HALT the loop does not check limits by design (mainnet.one_pass returns first), so the watch is paused and counts again from the
  moment HALT is lifted.

Where it runs
  Its own loop, started by the keepalive task, looking every minute:    python -m apex.live.quiet_alert --loop
  The hourly tick calls backstop(): while this loop is not running it makes the same check itself and says once that the watcher is down.

When the whole PC is off
  Nothing on the PC can say so. With "deadman": true in state/app/alerts.json (off by default) the loop keeps ONE delayed message waiting
  on the ntfy server while mainnet is armed: published with X-Delay to <topic>/apex-deadman every DEADMAN_EVERY_MIN minutes, each one
  replacing the last, so it is only ever delivered if the replacements stop for DEADMAN_AFTER_MIN minutes. On disarm it is deleted. This
  is ntfy's own documented dead man's switch (docs.ntfy.sh/publish, "Scheduled delivery", read 2026-11-17: a message published with the
  same sequence id replaces a scheduled one; DELETE /<topic>/<sequence_id> cancels it; delays from 10 seconds to 3 days). ntfy.sh allows
  250 messages a day, so the refresh is every 15 minutes (96 a day), not every minute as the documentation's example does.

  python -m apex.live.quiet_alert --once     one check, printed. It sends the alert if one is due; it never schedules the dead-man message
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import time
from pathlib import Path
from typing import Callable, Optional

import pandas as pd

from .. import alert_config
from ..compact import _try_lock, _unlock

ROOT = Path(__file__).resolve().parents[2]
MAINNET = ROOT / "state" / "mainnet"
ARMED = MAINNET / "ARMED"
HALT = MAINNET / "HALT"
WATCH = MAINNET / "book" / "last_watch.json"      # the loop's sign of life: written after every completed limit check
HELD = MAINNET / "held.json"                      # the loop's own note that it is holding (account unreadable, testnet twin unhealthy)
STATE = MAINNET / "quiet_alert.json"


def _err(e: BaseException) -> str:
    """What went wrong, without the exception's text. A failed request's message carries its URL, and the URL of an alert is the
    owner's private ntfy topic: it was being written to this module's state file and logs (security review, 2026-11-18)."""
    code = getattr(getattr(e, "response", None), "status_code", None)
    return type(e).__name__ + (f" (HTTP {code})" if isinstance(code, int) else "")


def armed_elsewhere(env=os.environ) -> Optional[str]:
    """The machine ARMED was made on when that is not this one, else None: mainnet.armed_elsewhere's rule, kept here so the watcher
    does not import the trading module (tests/test_quiet_alert.py checks the two agree). Watching another machine's ARMED alarmed
    for ever on a copy of its state, and with the dead-man on its refresh replaced the real machine's message under the same id, so
    that one could never fire (review, 2026-11-18). An unreadable ARMED counts as this machine's: better a false alarm than none."""
    try:
        host = str((json.loads(ARMED.read_text(encoding="utf-8")) or {}).get("host") or "").strip()
    except (OSError, ValueError, AttributeError):
        return None
    here = str(env.get("APEX_HOST_ID") or "").strip() or socket.gethostname()
    return host if host and host != here else None
LOCK = ROOT / "state" / "locks" / "quiet_alert.lock"

QUIET_MIN = 12.0                 # the loop watches every 5 minutes and a pass may wait 10 for the runners' lock (stack_exec.LOCK_WAIT_S)
REMIND_MIN = 60.0                # the first reminder; each later gap doubles, up to REMIND_MAX_MIN
REMIND_MAX_MIN = 360.0
RETRY_MIN = 5.0                  # after an alert or a dead-man call that failed: not every minute
CHECK_S = 60.0
# ntfy.sh's free limit is 250 messages a day for everything the PC sends. 96 refreshes leave 154 for real alerts. The delay is two
# refreshes and five minutes, so one refresh lost to the network does not raise a false alarm.
DEADMAN_EVERY_MIN = 15.0
DEADMAN_AFTER_MIN = 35.0


def _load(p: Path) -> dict:
    try:
        d = json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _save(p: Path, d: dict) -> None:
    Path(p).parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(p).with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1, default=str), encoding="utf-8")
    for left in (2, 1, 0):                           # Windows refuses the swap while the tick's backstop has the file open to read
        try:
            os.replace(tmp, p)
            return
        except PermissionError:
            if not left:
                raise
            time.sleep(0.05)


def _ts(x) -> Optional[pd.Timestamp]:
    """A stored time as UTC without a zone, which is how the loop writes its own; None for anything unreadable."""
    try:
        t = pd.Timestamp(x)
    except (ValueError, TypeError):
        return None
    if pd.isna(t):
        return None
    return t.tz_convert("UTC").tz_localize(None) if t.tzinfo is not None else t


def _mins(a: pd.Timestamp, b: pd.Timestamp) -> float:
    return float((a - b) / pd.Timedelta(minutes=1))


def _popup(text: str) -> None:
    from ..hl_status import popup
    popup(text)


def _gap(sent: int) -> float:
    """Minutes to wait after the sent-th message of an episode before the next reminder: 60, 120, 240, then 360."""
    return min(REMIND_MIN * 2 ** max(sent - 1, 0), REMIND_MAX_MIN)


# ------------------------------------------------------------------------------------------------ one copy of the loop
def hold() -> Optional[int]:
    """This loop's lock, taken the way apex.singleton takes a loop's (an operating-system lock that goes with the process) and at the
    path it would use, so `apex.singleton held quiet_alert` sees it once that module lists the name. The descriptor, or None when
    another copy holds it."""
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(LOCK, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        _try_lock(fd)
    except OSError:
        os.close(fd)
        return None
    return fd


def running() -> bool:
    """True while a quiet_alert loop holds the lock. Taking and dropping a free lock changes nothing."""
    fd = hold()
    if fd is None:
        return True
    try:
        _unlock(fd)
    finally:
        os.close(fd)
    return False


# ------------------------------------------------------------------------------------------------ the check
def check(now: Optional[pd.Timestamp] = None, notify: Optional[Callable[[str], None]] = None, deadman: bool = False,
          post: Optional[Callable] = None, delete: Optional[Callable] = None, host: str = "loop") -> dict:
    """One look. Reads three small files, sends at most one message, and saves what it found to state/mainnet/quiet_alert.json.
    deadman: also keep the off-machine message scheduled (the loop only: an hourly caller cannot refresh it in time).
    A message that could not be sent is not recorded as sent and is tried again after RETRY_MIN: a second copy of a warning that real
    positions are unwatched is harmless, a lost one is not."""
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    notify = notify or _popup
    st = _load(STATE)
    ep = st.get("episode") if isinstance(st.get("episode"), dict) else None
    tried = _ts(st.get("tried"))
    may_send = tried is None or _mins(now, tried) >= RETRY_MIN
    out: dict = {"checked": now.isoformat(timespec="seconds"), "host": host, "status": "off", "episode": None, "tried": st.get("tried"), "error": st.get("error")}
    away = armed_elsewhere() if ARMED.exists() else None
    is_armed = ARMED.exists() and not away                   # another machine's ARMED in a copied state folder is not this machine's loop to watch

    def send(text: str) -> bool:
        if not may_send:
            return False
        try:
            notify(text)
        except Exception as e:                       # requests and msg.exe raise many types; the watcher must outlive all of them
            out.update(tried=now.isoformat(timespec="seconds"), error=_err(e))
            return False
        out.update(tried=None, error=None)
        return True

    if not is_armed:
        pass                                         # an open episode ends without a word: the disarm told the owner, and nothing is sent unarmed
    elif HALT.exists():
        out.update(status="halted", episode=ep, armed_seen=st.get("armed_seen") or out["checked"], halt_seen=out["checked"])
    else:
        seen = _ts(st.get("armed_seen")) or now
        watch = _ts(_load(WATCH).get("ran"))
        beat = max(t for t in (_ts(_load(ARMED).get("at")) or seen, watch, _ts(st.get("halt_seen"))) if t is not None)
        age = _mins(now, beat)
        out.update(armed_seen=seen.isoformat(timespec="seconds"), halt_seen=st.get("halt_seen"), last_watch=watch.isoformat(timespec="seconds") if watch is not None else None,
                   quiet_min=round(age, 1))
        if age <= QUIET_MIN:
            out["status"] = "ok"
            if ep and ep.get("alerted"):
                was = _mins(beat, _ts(ep.get("since")) or beat)
                if watch is None or watch != beat:   # the count restarted (HALT lifted, armed again) and no check has completed yet: no all-clear
                    out["episode"] = ep
                elif not send(f"APEX mainnet loop is watching again: a limit check completed at {beat:%H:%M} UTC after {was:.0f} min of silence."):
                    out["episode"] = ep              # the all-clear is still owed
        else:
            out["status"] = "quiet"
            ep = dict(ep) if ep else {"since": beat.isoformat(timespec="seconds"), "alerted": None, "last_sent": None, "sent": 0}
            last = _ts(ep.get("last_sent"))
            if not ep.get("alerted"):
                held = str(_load(HELD).get("why") or "")
                text = (f"APEX MAINNET LOOP IS QUIET: armed, and no limit check has completed for {age:.0f} min "
                        + (f"(last at {watch:%H:%M} UTC). " if watch is not None and watch == beat else f"(none since {beat:%H:%M} UTC). ")
                        + "The 10 % and 3 % stops are not being checked on this PC. "
                        + (f"The loop last said it was holding: {held[:160]}. " if held else "")
                        + "Open the Control Center: restart the mainnet launcher or disarm, and check the account on app.hyperliquid.xyz.")
                if send(text):
                    ep.update(alerted=out["checked"], last_sent=out["checked"], sent=1)
            elif last is not None and _mins(now, last) >= _gap(int(ep.get("sent") or 1)):
                if send(f"APEX mainnet loop is still quiet: {age / 60:.1f} h without a limit check, armed. Reminder {int(ep.get('sent') or 1)}."):
                    ep.update(last_sent=out["checked"], sent=int(ep.get("sent") or 1) + 1)
            out["episode"] = ep
        if host == "tick":
            # Reached only while no quiet_alert loop holds its lock (backstop): the owner hears once that the 12-minute watch is down.
            told = bool(st.get("watcher_down_told"))
            if not told:
                told = send("APEX: mainnet is armed and its quiet-loop watcher is not running, so a silent loop is noticed hourly, not within "
                            f"{QUIET_MIN:.0f} minutes. The keepalive task starts it: python -m apex.live.quiet_alert --loop")
            out["watcher_down_told"] = told
        elif host != "loop" and st.get("watcher_down_told"):
            out["watcher_down_told"] = True          # a look by hand does not make the tick say it again
    prev_dm = st.get("deadman") if isinstance(st.get("deadman"), dict) else {}
    if deadman and away:                             # neither refreshed nor cancelled: both act on the one message id the arming machine keeps alive, and a copied
        out["deadman"] = {**prev_dm, "status": f"left alone: mainnet was armed on {away!r}, not this machine"}     # state file can say one of ours is still waiting
    else:
        out["deadman"] = _deadman(prev_dm, now, is_armed, send, post, delete) if deadman else st.get("deadman") or {}
    _save(STATE, out)
    return out


def backstop(now: Optional[pd.Timestamp] = None, notify: Optional[Callable[[str], None]] = None, is_running: Callable[[], bool] = running) -> dict:
    """For the hourly tick: the same check, only while the watcher's own loop is not running. Never schedules the dead-man message."""
    if is_running():
        return {"status": "watched", "by": "the quiet_alert loop"}
    r = check(now, notify, deadman=False, host="tick")
    return {k: r.get(k) for k in ("status", "quiet_min", "last_watch", "error", "watcher_down_told")}


# ------------------------------------------------------------------------------------------------ the off-machine dead-man message
def _deadman(dm: dict, now: pd.Timestamp, is_armed: bool, send: Callable[[str], bool], post: Optional[Callable], delete: Optional[Callable]) -> dict:
    """Keeps one delayed message on the ntfy server while mainnet is armed and the switch is on; cancels it otherwise. Never raises.
    A refresh is a replacement under one sequence id and a cancel is a DELETE of that id, so repeating either is safe."""
    url = alert_config.deadman_url()
    sent, tried = _ts(dm.get("sent")), _ts(dm.get("tried"))
    waiting = sent is not None and _mins(now, sent) <= DEADMAN_AFTER_MIN       # a scheduled message not yet delivered
    if tried is not None and _mins(now, tried) < RETRY_MIN:
        return dm
    stamp = now.isoformat(timespec="seconds")
    try:
        if is_armed and url:
            if sent is not None and _mins(now, sent) < DEADMAN_EVERY_MIN:
                return dm
            if post is None:
                import requests
                post = requests.post
            text = (f"APEX has stopped reporting: this PC, or the watcher on it, went quiet after {now:%H:%M} UTC with mainnet ARMED. "
                    "Nothing on the PC may be managing the real account: check it on app.hyperliquid.xyz.")
            post(url, data=text.encode("utf-8"), headers={"Title": "APEX", "Tags": "warning", "X-Delay": f"{DEADMAN_AFTER_MIN:.0f}m"}, timeout=15).raise_for_status()
            if sent is not None and not waiting:     # the last one was delivered: the PC or this loop was off for longer than the delay
                send(f"APEX is reporting again after {_mins(now, sent):.0f} min of silence from this PC. Mainnet is still armed: check the account.")
            return {"status": "scheduled", "sent": stamp, "delivers": (now + pd.Timedelta(minutes=DEADMAN_AFTER_MIN)).isoformat(timespec="seconds")}
        if not waiting:
            return {"status": "off"} if not url else {"status": "idle: mainnet is not armed"}
        cancel = alert_config.deadman_url(even_if_off=True)
        if not cancel:
            return {"status": "not cancelled: the ntfy topic is gone", "sent": dm.get("sent")}
        if delete is None:
            import requests
            delete = requests.delete
        delete(cancel, timeout=15).raise_for_status()
        return {"status": "cancelled", "at": stamp}
    except Exception as e:                           # no network call here may stop the watch; the next look after RETRY_MIN tries again
        return {**dm, "tried": stamp, "error": _err(e)}


# ------------------------------------------------------------------------------------------------ the loop
def main(argv=None) -> int:
    a = argparse.ArgumentParser(description="Alerts the owner when the armed mainnet loop goes quiet. Reads state files; signs and trades nothing.")
    g = a.add_mutually_exclusive_group(required=True)
    g.add_argument("--once", action="store_true")
    g.add_argument("--loop", action="store_true")
    args = a.parse_args(argv)
    os.chdir(ROOT)                                   # hl_status.popup logs to logs/ under the working directory
    if args.once:
        print(json.dumps(check(host="once"), indent=1, default=str))
        return 0
    lock = hold()                                    # held for the life of the process
    if lock is None:
        print("another copy of quiet_alert is running (it holds state/locks/quiet_alert.lock); this one exits", flush=True)
        return 3
    try:                                             # who holds it, for the keepalive's restart request; nothing depends on it
        LOCK.with_suffix(".pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
    except OSError as e:
        print(f"pid file not written: {type(e).__name__}", flush=True)
    last = None
    while True:
        try:
            r = check(deadman=True)
            line = (r.get("status"), (r.get("episode") or {}).get("sent"), (r.get("deadman") or {}).get("status"), r.get("error"))
            if line != last:                         # one line when something changes, not one a minute
                print(r["checked"], json.dumps({"status": line[0], "sent": line[1], "deadman": line[2], "error": line[3], "quiet_min": r.get("quiet_min")}), flush=True)
                last = line
        except Exception as e:                       # one bad look must not end the watcher
            print(pd.Timestamp.now(tz="UTC").isoformat(), f"check failed: {_err(e)}", flush=True)
        time.sleep(CHECK_S)


if __name__ == "__main__":
    raise SystemExit(main())
