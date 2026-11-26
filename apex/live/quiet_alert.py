"""Tells the owner when the armed mainnet loop goes quiet, from a process that is not that loop (lane L3, 2026-11-17; HL_EDGE section 78).

Why
  The pilot's stops (10 % from the peak, a 3 % day) run inside `python -m apex.live.mainnet --loop` on the owner's PC. If that loop dies,
  hangs or cannot reach the exchange, nothing on the PC closes the real positions, and the loop's own alerts stop with it.

What it watches
  state/mainnet/alive.json, which mainnet.one_pass writes at the end of every pass that completed: every 5 minutes. (Until lane G's
  audit it was book/last_watch.json, which stack_exec.run writes before the pass trades, so a pass that crashed after its orders looked
  alive.) With state/mainnet/ARMED in place and no check completed for more than QUIET_MIN (12) minutes the owner is
  told once, by the path every other alert takes (hl_status.popup: the ntfy topic and the screen). A reminder follows an hour later and
  then at doubling gaps up to every six hours, and one all-clear when a check completes again. Nothing is sent while mainnet is not armed.
  Under HALT the watch goes on (audit Y01, 2026-11-21): since 2026-11-18 the loop checks its limits under HALT and writes alive.json every
  pass, and HALT leaves the positions open. (Until then this watch paused under HALT, from when HALT meant no limit check at all.)

Where it runs
  Its own loop, started by the keepalive task, looking every minute:    python -m apex.live.quiet_alert --loop
  The hourly tick calls backstop(): while this loop is not running it makes the same check itself and says once that the watcher is down.

The other loops (lane E1, 2026-11-18)
  The hourly tick and the testnet loop each write state/app/beat_<source>.json (alert_config.beat) as they run. This loop tells the owner
  once when one has been quiet for LOOP_QUIET_H, and once when it is back ("the hourly tick is running again after 3 h 12 m"), armed or
  not. After this PC slept, each loop gets LOOP_QUIET_H from the wake before it counts as quiet.

When the whole PC is off
  Nothing on the PC can say so. Whenever a phone topic is set (unless "deadman": false in state/app/alerts.json; until lane E1 it was off
  unless true, and only while mainnet was armed) the loop keeps ONE delayed message waiting on the ntfy server: published with X-Delay to
  <topic>/apex-deadman every DEADMAN_EVERY_MIN minutes, each one replacing the last, so it is only ever delivered if the replacements stop
  for DEADMAN_AFTER_MIN minutes. When the refreshes resume after one was delivered the owner hears "PC back online after 3 h 12 m".
  Switched off, it is deleted. While this loop is not running the hourly tick keeps one of its own (<topic>/apex-deadman-tick, delivered
  after TICK_DEADMAN_AFTER_MIN without a tick), which the loop deletes when it runs again. This is ntfy's own documented dead man's switch (docs.ntfy.sh/publish, "Scheduled delivery", read 2026-11-17: a message published with the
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

from .. import alert_config, singleton
from ..compact import _try_lock, _unlock

ROOT = Path(__file__).resolve().parents[2]
MAINNET = ROOT / "state" / "mainnet"
ARMED = MAINNET / "ARMED"
HALT = MAINNET / "HALT"
WATCH = MAINNET / "alive.json"                    # the loop's sign of life: written by mainnet.one_pass at the END of every completed pass
                                                  # (book/last_watch.json, which stack_exec writes before trading, looked alive after a crash)
HELD = MAINNET / "held.json"                      # the loop's own note that it is holding (account unreadable, testnet twin unhealthy)
STATE = MAINNET / "quiet_alert.json"
FALLBACK_STATE = ROOT / "state" / "app" / "quiet_alert.json"  # used if state/mainnet is mounted read-only (Y07)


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
LOCK: Optional[Path] = None      # None: the main checkout's state/locks/quiet_alert.lock (singleton.shared_root), from every worktree


def lock_path() -> Path:
    """LOCK when set (tests), else the path `apex.singleton held quiet_alert` reads. A worktree whose .git file is broken raises SharedRootError."""
    return Path(LOCK) if LOCK is not None else singleton.shared_root(ROOT) / "state" / "locks" / "quiet_alert.lock"

QUIET_MIN = 12.0                 # the loop watches every 5 minutes and a pass may wait 10 for the runners' lock (stack_exec.LOCK_WAIT_S)
REMIND_MIN = 60.0                # the first reminder; each later gap doubles, up to REMIND_MAX_MIN
REMIND_MAX_MIN = 360.0
RETRY_MIN = 5.0                  # after an alert or a dead-man call that failed: not every minute
CHECK_S = 60.0
# ntfy.sh's free limit is 250 messages a day for everything the PC sends. 96 refreshes leave 154 for real alerts. The delay is two
# refreshes and five minutes, so one refresh lost to the network does not raise a false alarm.
DEADMAN_EVERY_MIN = 15.0
DEADMAN_AFTER_MIN = 35.0
TICK_DEADMAN_AFTER_MIN = 150.0   # the tick's own: it runs hourly, so two missed hours and a half
LOOP_QUIET_H = 2.5               # the hourly tick and the testnet loop each beat once an hour
WAKE_GAP_MIN = 10.0              # a gap this long since this loop's last look: the PC slept, and the other loops get LOOP_QUIET_H from the wake
LOOPS = {"tick": "the hourly tick (the APEX fund task: paper scoring, the runners' hourly limits, the health alerts)",
         "testnet": "the testnet loop (python -m apex.live.stack_testnet --loop)"}
BEATS: Optional[Path] = None     # where the beat files are; None: alert_config.BEATS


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


def _fallback_state_path() -> Optional[Path]:
    env = os.environ.get("APEX_QUIET_ALERT_STATE", "").strip()
    if env:
        return Path(env)
    return FALLBACK_STATE


def _load_state() -> dict:
    """Read quiet_alert state from STATE, or from FALLBACK_STATE when STATE is absent or older on a read-only mount."""
    env = os.environ.get("APEX_QUIET_ALERT_STATE", "").strip()
    if env:
        return _load(Path(env)) or _load(STATE)
    primary = _load(STATE)
    fb_path = _fallback_state_path()
    same_tree = fb_path is not None and (fb_path.parent == STATE.parent or fb_path.parent.parent == STATE.parent.parent)
    if fb_path and fb_path != STATE and same_tree:
        fb = _load(fb_path)
        if fb:
            tp, tf = _ts(primary.get("checked")), _ts(fb.get("checked"))
            if not primary or (tf is not None and (tp is None or tf > tp)):
                return fb
    return primary


def _save_state(d: dict) -> None:
    """Persist quiet_alert state to STATE; fall back to FALLBACK_STATE if state/mainnet is mounted read-only (Y07).
    Prevents a read-only mount from losing episode.alerted and spamming ntfy every minute."""
    env = os.environ.get("APEX_QUIET_ALERT_STATE", "").strip()
    if env:
        _save(Path(env), d)
        return
    try:
        _save(STATE, d)
    except OSError:
        fb = _fallback_state_path()
        if fb is None or fb == STATE:
            raise
        _save(fb, d)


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


_SHOWN: set = set()             # messages (by kind) this process has shown on the screen: a retry goes to the phone only


def _popup(text: str) -> None:
    """hl_status.popup, strict: with a phone topic set a message counts as sent only once the phone took it (lane E1), so a message the
    screen showed is retried for the phone after RETRY_MIN, without showing it on the screen again."""
    from ..hl_status import AlertFailed, _kind, popup
    k = _kind(text)[:80]
    try:
        popup(text, screen=k not in _SHOWN, strict=True)
    except AlertFailed as e:
        if (getattr(e, "channels", None) or {}).get("screen") == "sent":
            _SHOWN.add(k)
        raise
    _SHOWN.discard(k)


def _span(minutes: float) -> str:
    """3 h 12 m, or 41 m."""
    m = int(round(max(minutes, 0.0)))
    return f"{m // 60} h {m % 60} m" if m >= 60 else f"{m} m"


def _gap(sent: int) -> float:
    """Minutes to wait after the sent-th message of an episode before the next reminder: 60, 120, 240, then 360."""
    return min(REMIND_MIN * 2 ** max(sent - 1, 0), REMIND_MAX_MIN)


# ------------------------------------------------------------------------------------------------ one copy of the loop
def hold() -> Optional[int]:
    """This loop's lock, taken the way apex.singleton takes a loop's (an operating-system lock that goes with the process) and at the
    path it would use, so `apex.singleton held quiet_alert` sees it once that module lists the name. The descriptor, or None when
    another copy holds it."""
    lock = lock_path()                               # SharedRootError propagates: the loop does not start on a lonely lock
    lock.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        _try_lock(fd)
    except OSError:
        os.close(fd)
        return None
    return fd


def running() -> bool:
    """True while a quiet_alert loop holds the lock. Taking and dropping a free lock changes nothing. A lock that cannot be found
    (SharedRootError) reads as not running, so the hourly backstop checks itself: a second alert, never a silent watcher."""
    try:
        fd = hold()
    except singleton.SharedRootError:
        return False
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
    st = _load_state()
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
    else:
        # HALT does not pause the watch (audit Y01, 2026-11-21): since 2026-11-18 the loop checks its limits under HALT and writes alive.json
        # every pass (mainnet.one_pass), and HALT leaves every position open. A HALT is written by the loop itself on a foreign fill or a
        # damaged risk.json, the hours something is wrong: a loop that dies then must be reported like any other.
        halted = HALT.exists()
        seen = _ts(st.get("armed_seen")) or now
        watch = _ts(_load(WATCH).get("ran"))
        beat = max(t for t in (_ts(_load(ARMED).get("at")) or seen, watch, _ts(st.get("halt_seen"))) if t is not None)
        age = _mins(now, beat)
        out.update(armed_seen=seen.isoformat(timespec="seconds"), halt_seen=st.get("halt_seen"), last_watch=watch.isoformat(timespec="seconds") if watch is not None else None,
                   quiet_min=round(age, 1))
        if age <= QUIET_MIN:
            out["status"] = "halted" if halted else "ok"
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
                text = (f"APEX MAINNET LOOP IS QUIET: armed{' and HALTED (positions stay open under HALT)' if halted else ''}, and no limit check "
                        f"has completed for {age:.0f} min "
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
    awake = _ts(st.get("awake_since"))
    last_look = _ts(st.get("checked"))
    if last_look is None or awake is None or _mins(now, last_look) > WAKE_GAP_MIN:
        awake = now                                  # first look, or the PC slept: the other loops count from now
    out["awake_since"] = awake.isoformat(timespec="seconds")
    out["loops"] = _loops(st.get("loops") if isinstance(st.get("loops"), dict) else {}, now, awake, send)
    prev_tdm = st.get("tick_deadman") if isinstance(st.get("tick_deadman"), dict) else {}
    if host == "tick":
        out["tick_deadman"] = _tick_deadman(prev_tdm, now, is_armed, send, post, delete)
    elif host == "loop":
        out["tick_deadman"] = _cancel_tick_deadman(prev_tdm, now, delete)
    else:
        out["tick_deadman"] = prev_tdm
    prev_dm = st.get("deadman") if isinstance(st.get("deadman"), dict) else {}
    if deadman and away:                             # neither refreshed nor cancelled: both act on the one message id the arming machine keeps alive, and a copied
        out["deadman"] = {**prev_dm, "status": f"left alone: mainnet was armed on {away!r}, not this machine"}     # state file can say one of ours is still waiting
    else:
        out["deadman"] = _deadman(prev_dm, now, is_armed, send, post, delete) if deadman else st.get("deadman") or {}
    _save_state(out)
    return out


def backstop(now: Optional[pd.Timestamp] = None, notify: Optional[Callable[[str], None]] = None, is_running: Callable[[], bool] = running,
             post: Optional[Callable] = None, delete: Optional[Callable] = None) -> dict:
    """For the hourly tick: the same check, only while the watcher's own loop is not running, and then the tick's own dead-man message
    (TICK_DEADMAN_ID, delivered if no tick replaces it for TICK_DEADMAN_AFTER_MIN). Never schedules the loop's dead-man message."""
    if is_running():
        return {"status": "watched", "by": "the quiet_alert loop"}
    r = check(now, notify, deadman=False, post=post, delete=delete, host="tick")
    return {k: r.get(k) for k in ("status", "quiet_min", "last_watch", "error", "watcher_down_told", "tick_deadman")}


# ------------------------------------------------------------------------------------------------ the other loops' beats
def _loops(prev: dict, now: pd.Timestamp, awake: pd.Timestamp, send: Callable[[str], bool]) -> dict:
    """One alert when the hourly tick or the testnet loop has been quiet for LOOP_QUIET_H, one all-clear when it beats again. Only a
    loop that has ever beaten (its beat file exists) is watched. Never raises."""
    out = {}
    for src, what in LOOPS.items():
        p = dict(prev.get(src) or {}) if isinstance(prev.get(src), dict) else {}
        try:
            seen = _ts(alert_config.last_beat(src, BEATS))
            if seen is None:
                continue
            age = _mins(now, max(seen, awake))
            if age > LOOP_QUIET_H * 60:
                p.setdefault("since", seen.isoformat(timespec="seconds"))
                if not p.get("alerted") and send(f"APEX: {what} has not run for {_span(_mins(now, seen))} (last at {seen:%Y-%m-%d %H:%M} UTC). "
                                                 "Its alerts and checks are not running. Open the Control Center and restart it, or restart the PC."):
                    p["alerted"] = now.isoformat(timespec="seconds")
                out[src] = p
            elif p.get("alerted"):
                if not send(f"APEX: {what.split(' (')[0]} is running again after {_span(_mins(seen, _ts(p.get('since')) or seen))}."):
                    out[src] = p                     # the all-clear is still owed
        except Exception:
            if p:
                out[src] = p
    return out


def _tick_deadman(dm: dict, now: pd.Timestamp, is_armed: bool, send: Callable[[str], bool], post: Optional[Callable], delete: Optional[Callable]) -> dict:
    """The hourly tick's own delayed message, refreshed each hour while the quiet_alert loop is not running. Never raises."""
    url = alert_config.deadman_url(seq=alert_config.tick_deadman_id())
    if not url:
        return {"status": "off"}
    sent = _ts(dm.get("sent"))
    stamp = now.isoformat(timespec="seconds")
    try:
        if post is None:
            import requests
            post = requests.post
        text = (f"APEX has stopped reporting: this PC, or its internet, went quiet after {now:%H:%M} UTC (no hourly tick since). Alerts from "
                "the PC cannot reach you meanwhile." + (" Mainnet is ARMED: check the account on app.hyperliquid.xyz." if is_armed else
                                                         " Check the PC is on and online."))
        hdrs = {"Title": "APEX", "Tags": "warning", "X-Delay": f"{TICK_DEADMAN_AFTER_MIN:.0f}m", **alert_config.ntfy_headers()}
        post(url, data=text.encode("utf-8"), headers=hdrs, timeout=15).raise_for_status()
        out = {"status": "scheduled", "sent": stamp}
        owed = dm.get("owed")
        if sent is not None and _mins(now, sent) > TICK_DEADMAN_AFTER_MIN:
            owed = f"APEX: PC back online after {_span(_mins(now, sent))} (the hourly tick is running again)."
        if owed and not send(owed):
            out["owed"] = owed
        return out
    except Exception as e:
        return {**dm, "tried": stamp, "error": _err(e)}


def _cancel_tick_deadman(dm: dict, now: pd.Timestamp, delete: Optional[Callable]) -> dict:
    """The quiet_alert loop runs again: it keeps its own dead-man message, so the tick's waiting one is deleted. Never raises."""
    sent = _ts(dm.get("sent"))
    if sent is None or _mins(now, sent) > TICK_DEADMAN_AFTER_MIN:
        return {}
    url = alert_config.deadman_url(even_if_off=True, seq=alert_config.tick_deadman_id())
    if not url:
        return {}
    tried = _ts(dm.get("tried"))
    if tried is not None and _mins(now, tried) < RETRY_MIN:
        return dm
    try:
        if delete is None:
            import requests
            delete = requests.delete
        auth = alert_config.ntfy_headers()
        (delete(url, headers=auth, timeout=15) if auth else delete(url, timeout=15)).raise_for_status()
        return {}
    except Exception as e:
        return {**dm, "tried": now.isoformat(timespec="seconds"), "error": _err(e)}


# ------------------------------------------------------------------------------------------------ the off-machine dead-man message
def _deadman(dm: dict, now: pd.Timestamp, is_armed: bool, send: Callable[[str], bool], post: Optional[Callable], delete: Optional[Callable]) -> dict:
    """Keeps one delayed message on the ntfy server while the switch is on (by default whenever a topic is set), armed or not; cancels it
    when switched off. Never raises. A refresh is a replacement under one sequence id and a cancel is a DELETE of that id, so repeating
    either is safe. The all-clear after a delivered message is retried until it is sent ("owed")."""
    url = alert_config.deadman_url()
    sent, tried = _ts(dm.get("sent")), _ts(dm.get("tried"))
    waiting = sent is not None and _mins(now, sent) <= DEADMAN_AFTER_MIN       # a scheduled message not yet delivered
    if tried is not None and _mins(now, tried) < RETRY_MIN:
        return dm
    stamp = now.isoformat(timespec="seconds")
    try:
        if url:
            owed = dm.get("owed")
            if sent is not None and _mins(now, sent) < DEADMAN_EVERY_MIN:
                if owed and send(owed):
                    return {k: v for k, v in dm.items() if k != "owed"}
                return dm
            if post is None:
                import requests
                post = requests.post
            text = (f"APEX has stopped reporting: this PC, or the watcher on it, went quiet after {now:%H:%M} UTC"
                    + (" with mainnet ARMED. Nothing on the PC may be managing the real account: check it on app.hyperliquid.xyz."
                       if is_armed else ". Its loops and alerts cannot reach you while it is off or offline: check the PC is on and online."))
            hdrs = {"Title": "APEX", "Tags": "warning", "X-Delay": f"{DEADMAN_AFTER_MIN:.0f}m", **alert_config.ntfy_headers()}
            post(url, data=text.encode("utf-8"), headers=hdrs, timeout=15).raise_for_status()
            if sent is not None and not waiting:     # the last one was delivered: the PC or this loop was off for longer than the delay
                owed = (f"APEX: PC back online after {_span(_mins(now, sent))} of silence (reporting again after {_mins(now, sent):.0f} min)."
                        + (" Mainnet is still armed: check the account." if is_armed else ""))
            out = {"status": "scheduled", "sent": stamp, "delivers": (now + pd.Timedelta(minutes=DEADMAN_AFTER_MIN)).isoformat(timespec="seconds")}
            if owed and not send(owed):
                out["owed"] = owed
            return out
        if not waiting:
            return {"status": "off"}
        cancel = alert_config.deadman_url(even_if_off=True)
        if not cancel:
            return {"status": "not cancelled: the ntfy topic is gone", "sent": dm.get("sent")}
        if delete is None:
            import requests
            delete = requests.delete
        auth = alert_config.ntfy_headers()
        (delete(cancel, headers=auth, timeout=15) if auth else delete(cancel, timeout=15)).raise_for_status()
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
        lock_path().with_suffix(".pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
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
