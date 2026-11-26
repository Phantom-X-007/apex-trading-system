"""The mainnet loop's return after a reboot, a crash or a closed window, under HALT (audit Y13, 2026-11-21). OFF unless the owner sets
"restart_on_boot": true in state/mainnet/config.json.

Why
  An update restart, a blue screen or a power cut ends `python -m apex.live.mainnet --loop` on the PC, and nothing started it again (by
  design until now: scripts/keepalive.ps1 never named the real-money loop). The positions stayed open with no 10 % / 3 % limit check,
  no FLATTEN reader and no stop sync until the owner was back at the PC (docs/audit/parts/system.md Y13). The server already restarts its
  loop (deploy/compose.yml restart: always, deploy/mainnet_start.py's pin); this is the PC's half.

What
  restart_due()   for keepalive.ps1, which asks every run (startup + 2 min, then every 15). Due only with the switch on, ARMED on this
                  machine under a usable name, the launcher in place, the PC not handed over to the server, and the loop not running
                  (its OS lock, then its command line in this checkout, as keepalive's Running looks at every other loop). keepalive then
                  checks no launcher process is already up and runs the owner's launcher state/mainnet/run.ps1 hidden (never read here
                  or there) with RESTART_ENV set. The look at the loop is here so that keepalive.ps1 never names the real-money loop
                  (tests/test_service_topology.py, the owner's invariant): it runs this module and the launcher, nothing else.
  on_restart()    at the loop's start, before its first pass: when RESTART_ENV is set and mainnet is armed, HALT is written (if it is
                  not there) and the owner told once per HALT. The loop then runs as it does under HALT today: the limits are checked
                  every 5 minutes, a trip or FLATTEN still closes, the exchange stops stay; nothing new opens until the owner lifts HALT.
                  The quiet-loop watch keeps counting under HALT (audit Y01), so a restarted loop that dies again is told.

Why HALT and not disarmed: a disarmed loop ends at once and manages nothing, which is the dead loop this fixes. Arming stays the owner's
act; nothing here arms. To keep the loop stopped with the switch on, disarm (closing its window is no longer enough).
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Callable, Mapping, Optional, Tuple

import pandas as pd

from .. import singleton
from . import mainnet as mn

SWITCH = "restart_on_boot"
RESTART_ENV = "APEX_MAINNET_RESTARTED"     # set by keepalive.ps1 for the launcher it starts, inherited by the loop
HANDED_OVER = Path("state/HANDED_OVER.json")


def switched_on(cfg: Optional[dict] = None) -> bool:
    cfg = cfg if cfg is not None else mn.config()
    return cfg.get(SWITCH) is True                   # only a real true: "yes" or 1 is off


def _same(a: Optional[Path], b: Path) -> bool:
    return a is not None and os.path.normcase(str(a)) == os.path.normcase(str(b))


def _shared_or_none(cwd: Path) -> Optional[Path]:
    """The main checkout a process's folder belongs to. A broken one is None: that loop's own lock raises SharedRootError and it never trades."""
    try:
        return singleton.shared_root(cwd).resolve()
    except singleton.SharedRootError:
        return None


def loop_running(root: Optional[Path] = None) -> Optional[str]:
    """Why the mainnet loop counts as running, or None. Its OS lock first (the loop takes it at its first line); then, for the seconds
    before that, a python whose command line runs the loop from this checkout. A process whose folder cannot be read raises: unknown is
    not "not running" (main exits 2 and keepalive starts nothing), as keepalive's Running refuses a duplicate launch. The default root is
    singleton.shared_root(): from a linked worktree it is the main checkout's lock the loop takes (a broken .git file raises
    SharedRootError, so main exits 2), and a loop starting from any worktree of that checkout counts too. An explicit root is used as given."""
    explicit = root is not None
    root = (Path(root) if explicit else singleton.shared_root()).resolve()
    if singleton.held("mainnet", root if explicit else None):
        return "its loop holds state/locks/mainnet.lock"
    import psutil
    for p in psutil.process_iter(["pid", "cmdline"]):
        cmd = p.info.get("cmdline") or []
        if "apex.live.mainnet" not in cmd or "--loop" not in cmd:
            continue
        try:
            cwd = Path(p.cwd()).resolve()
        except psutil.NoSuchProcess:
            continue
        if _same(cwd, root) or (not explicit and _same(_shared_or_none(cwd), root)):
            return f"its loop is starting (PID {p.info['pid']})"
    return None


def restart_due(env: Mapping[str, str] = os.environ, cfg: Optional[dict] = None,
                running: Optional[Callable[[], Optional[str]]] = None) -> Tuple[bool, str]:
    """(due, why) for keepalive.ps1. The switch first: with it off nothing else is looked at, the loop's lock included."""
    if not switched_on(cfg):
        return False, f"{SWITCH} is off in state/mainnet/config.json"
    if HANDED_OVER.exists():
        return False, "handed over to the server (state/HANDED_OVER.json)"
    if not mn.ARMED.exists():
        return False, "mainnet is not armed"
    hp = mn.host_problem(env)
    if hp:
        return False, hp
    away = mn.armed_elsewhere(env=env)
    if away:
        return False, f"armed on {away!r}, not this machine"
    if not mn.LAUNCHER.exists():
        return False, "no launcher at state/mainnet/run.ps1"
    up = (running or loop_running)()
    if up:
        return False, up
    return True, "armed on this machine and its loop is not running"


def _mtime(p: Path) -> Optional[str]:
    try:
        return str(Path(p).stat().st_mtime)
    except OSError:
        return None


def on_restart(env: Mapping[str, str] = os.environ, now: Optional[pd.Timestamp] = None, cfg: Optional[dict] = None,
               tell: Optional[Callable[[str, str, str], None]] = None) -> bool:
    """At the loop's start. True when keepalive started it (RESTART_ENV, which keepalive sets only after restart_due found the switch on)
    and mainnet is still armed: HALT is then in place and the owner has been told (once per HALT, so a loop restarted every 15 minutes
    does not repeat it). The switch is not read again here: turned off in the seconds between keepalive's check and this start, the loop
    keepalive already started would otherwise trade unhalted (review, 2026-11-21). Disarmed meanwhile: nothing is written (the loop ends)."""
    if not str(env.get(RESTART_ENV) or "").strip() or not mn.ARMED.exists():
        return False
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    if not mn.HALT.exists():
        mn.HALT.parent.mkdir(parents=True, exist_ok=True)
        mn.HALT.write_text(f"{now.isoformat(timespec='seconds')}Z the mainnet loop was restarted by keepalive (a reboot, a crash or a closed "
                           "window): nothing new opens until the owner lifts HALT\n", encoding="utf-8")
    (tell or mn._tell_once)(
        "restarted", _mtime(mn.HALT) or now.isoformat(),
        f"APEX MAINNET LOOP RESTARTED by keepalive at {now:%H:%M} UTC (after a reboot, a crash or a closed window). It came back under "
        "HALT: the 10 % and 3 % limits, FLATTEN and the exchange stops run; nothing new opens. Lift HALT in the app to trade again, or "
        "disarm to keep it stopped.")
    return True


def main(argv=None) -> int:
    a = argparse.ArgumentParser(description="Whether keepalive should restart the armed mainnet loop (audit Y13). Reads files and the "
                                            "process list; sends nothing.")
    a.add_argument("what", choices=("due",))
    a.parse_args(argv)
    try:
        due, why = restart_due()
    except Exception as e:                           # 2, not 1: keepalive logs it, so a broken check is not read as "not due" in silence
        print(f"error: {type(e).__name__}: {str(e)[:200]}")
        return 2
    print(("due: " if due else "not due: ") + why)
    return 0 if due else 1


if __name__ == "__main__":
    sys.exit(main())
