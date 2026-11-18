"""The hourly Hyperliquid work on its own, for a server: paper scoring, the order runner and the health checks.

python scripts/hl_tick.py          one pass
python scripts/hl_tick.py --loop   one pass now, then each hour at HH:06:30

Paper unless APEX_HL_CORE_TESTNET=1, which adds the testnet. There is no mainnet path. One step failing never stops the others or the loop.
The one step that concerns the real-money loop, mainnet_quiet, reads state files and can only send the owner an alert.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import traceback
from pathlib import Path
from typing import Callable, Dict

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
SCORING_LIMIT_S = 45 * 60    # a normal pass takes about 15 minutes. This leaves room for it and still reaches the next hour's limits on time


def seconds_to_next(now: pd.Timestamp, minute: int = 6, second: int = 30) -> float:
    at = now.floor("h") + pd.Timedelta(minutes=minute, seconds=second)
    if at <= now:
        at += pd.Timedelta(hours=1)
    return (at - now).total_seconds()


def hl_limits():
    from apex.live import hl_core_exec as hx
    return hx.hourly(limits_only=True)


def limited(code: str, limit_s: float = SCORING_LIMIT_S) -> str:
    """Runs code in its own process and kills it at the limit. A thread could not be killed, and a hung score would stop every later hour's limits."""
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=limit_s)
    if r.returncode:
        raise RuntimeError(r.stderr[-800:])
    return r.stdout.strip()


def stack_limits():
    from apex.live import stack_exec
    return stack_exec.hourly(limits_only=True)


def stack_c_limits():
    from apex.live import stack_exec
    return stack_exec.hourly(limits_only=True, capped=True)


def unlocks():
    from apex.data import unlocks as u
    if not u.stale():
        return "not_due"
    return limited("from apex.data import unlocks; unlocks.download()", 20 * 60)


def stack_n_limits():
    from apex.live import stack_exec
    return stack_exec.hourly(limits_only=True, netted=True)


def stack_max_limits():
    from apex.live import stack_exec
    return stack_exec.hourly(limits_only=True, maxed=True)


def stack_max_1k_limits():
    from apex.live import stack_exec
    return stack_exec.hourly(limits_only=True, max1k=True)


def stack_lab_limits():
    from apex.live import stack_exec
    return stack_exec.hourly(limits_only=True, lab=True)


# stack_best, stack_dyn and stack_combo ran in fund_tick only, so on a server they never ran and the pilot's testnet twin (stack_combo)
# went stale within two hours: arming refused, and an armed loop held to its stops (found 2026-11-17, deploy/README.md).
def stack_best_limits():
    from apex.live import stack_exec
    return stack_exec.hourly(limits_only=True, best=True)


def stack_dyn_limits():
    from apex.live import stack_exec
    return stack_exec.hourly(limits_only=True, dyn=True)


def stack_combo_limits():
    from apex.live import stack_exec
    return stack_exec.hourly(limits_only=True, combo=True)


def mainnet_quiet():
    """As in fund_tick: the backstop of the watcher of the armed real-money loop (apex/live/quiet_alert.py), which has its own loop. While
    that loop is not running the same check is made here once an hour. Reads state files only; nothing is sent unless the account is armed."""
    from apex.live import quiet_alert
    return quiet_alert.backstop()


def stack_best():
    from apex.live import stack_exec
    return stack_exec.hourly(best=True)             # stack_all plus the owner's three forward picks (HL_EDGE section 76)


def stack_dyn():
    from apex.live import stack_exec
    return stack_exec.hourly(dyn=True)              # every sleeve, governed shares (HL_EDGE section 77)


def stack_combo():
    from apex.live import stack_exec
    return stack_exec.hourly(combo=True)            # half stack_best fixed, half stack_dyn governed (HL_EDGE section 80); the pilot's twin


def profit_lock():
    """Paper only, after stack_combo's pass: reads that book's files, writes its own, trades nothing (apex/profit_lock.py)."""
    from apex import profit_lock as pl
    return pl.tick()


def latency():
    """One line an hour in state/app/latency.jsonl: how long this machine takes to reach Hyperliquid (apex/app/latency_log.py). Public reads only."""
    return limited("import json; from apex.app import latency_log; print(json.dumps(latency_log.record(), default=str))", 150)


def stack_lab():
    from apex.live import stack_exec
    return stack_exec.hourly(lab=True)               # paper (testnet copy only if APEX_STACK_TESTNET names it): full_stack_c plus the strategy lab's five rules


def stack_max():
    from apex.live import stack_exec
    return stack_exec.hourly(maxed=True)            # paper, as above. The macro sleeve is scored by fund_tick, so on a server without it that sleeve adds nothing


def stack_max_1k():
    from apex.live import stack_exec
    return stack_exec.hourly(max1k=True)            # paper twin of the $1,000 testnet copy: stack_max concentrated at a fixed $1,000 (HL_EDGE section 69)


def hl_books():
    from apex.fund import hl_shadow
    if not hl_shadow.due():
        return "not_due"
    return limited("import json; from apex.fund import hl_shadow; print(json.dumps(hl_shadow.run(), default=str))")


def hl_core_exec():
    from apex.live import hl_core_exec as hx
    return hx.hourly()


def stack():
    from apex.live import stack_exec
    return stack_exec.hourly()


def stack_c():
    from apex.live import stack_exec
    return stack_exec.hourly(capped=True)


def stack_n():
    from apex.live import stack_exec
    return stack_exec.hourly(netted=True)


def ledger():
    """After the targets and the weekend legs are set for the hour: the forward ledger fixes what the books hold before it earns."""
    return limited("import json; from apex.fund import ledger; print(json.dumps(ledger.run(), default=str))", 15 * 60)


def hl_xyz():
    from apex.fund import xyz_shadow
    if not xyz_shadow.due():
        return "not_due"
    return limited("import json; from apex.fund import xyz_shadow; print(json.dumps(xyz_shadow.tick(), default=str))")


def xyz_orb():
    """Forward research only, after xyz refresh; never the diagnostic replay/backfill."""
    return limited("import json; from apex import xyz_orb as orb, hl_xyz; print(json.dumps(orb.tick(funding_fetch=hl_xyz._funding), default=str))", 10 * 60)


def estate():
    """Rules brought over from the owner's other projects, scored forward on their venue. docs/ESTATE_LEDGER.md."""
    from apex.fund import estate_shadow
    if not estate_shadow.due():
        return "not_due"
    return limited("import json; from apex.fund import estate_shadow; print(json.dumps(estate_shadow.run(), default=str)[-600:])", 10 * 60)


def hl_outcomes():
    return limited("import json; from apex import hl_outcomes; print(json.dumps(hl_outcomes.tick(), default=str))", 10 * 60)


def outcome_taker():
    """After the outcome snapshot: the taker-flow paper book (apex/outcome_taker.py, HL_EDGE section 70). Reads hl_outcomes' records only; counts out."""
    return limited("import json; from apex import outcome_taker as ot; print(json.dumps({'record': ot.record(), 'settle': ot.settle()}))", 10 * 60)


def tape_lab():
    """Fixed signals from the recorded tape, scored forward (apex/tape_lab.py). Reads only; on a server without the recorder it finds no hours."""
    return limited("import json; from apex import tape_lab; print(json.dumps(tape_lab.tick(), default=str))", 20 * 60)


def fwd_desk():
    """Wallet positions recorded each hour, the learner and the forward scores (apex/fwd_desk.py). Public reads only; no orders, no keys."""
    return limited("import json; from apex import fwd_desk; print(json.dumps(fwd_desk.tick(), default=str))", 45 * 60)


def execution_audit():
    """Derived execution attribution only; cached tape replay, no orders or keys."""
    return limited("from apex.live import execution_audit as ea; print(ea.status_line(ea.update()))", 10 * 60)


def hl_health():
    from apex.hl_status import alert
    return alert()


STEPS: Dict[str, Callable] = {"hl_limits": hl_limits, "stack_limits": stack_limits, "stack_c_limits": stack_c_limits, "stack_n_limits": stack_n_limits, "stack_max_limits": stack_max_limits, "stack_max_1k_limits": stack_max_1k_limits, "stack_best_limits": stack_best_limits, "stack_dyn_limits": stack_dyn_limits, "stack_combo_limits": stack_combo_limits, "stack_lab_limits": stack_lab_limits, "mainnet_quiet": mainnet_quiet, "unlocks": unlocks, "hl_books": hl_books, "hl_core_exec": hl_core_exec, "stack": stack, "stack_c": stack_c, "stack_n": stack_n, "stack_max": stack_max, "stack_max_1k": stack_max_1k, "stack_best": stack_best, "stack_dyn": stack_dyn, "stack_combo": stack_combo, "profit_lock": profit_lock, "stack_lab": stack_lab, "ledger": ledger, "hl_xyz": hl_xyz, "xyz_orb": xyz_orb, "estate": estate, "hl_outcomes": hl_outcomes, "outcome_taker": outcome_taker, "tape_lab": tape_lab, "fwd_desk": fwd_desk, "execution_audit": execution_audit, "latency": latency, "hl_health": hl_health}


def once(steps: Dict[str, Callable] = STEPS) -> Dict[str, bool]:
    done = {}
    print(f"--- {pd.Timestamp.now(tz='UTC').isoformat()} hl tick", flush=True)
    for label, fn in steps.items():
        try:
            print(label, json.dumps(fn(), default=str)[:800], flush=True)
            done[label] = True
        except Exception:                  # a venue or data fault in one step must not stop the limit checks in the next
            print(label, "failed", flush=True)
            traceback.print_exc()
            done[label] = False
    return done


def heartbeat(url: str = "", get: Callable = None) -> str:
    """A dead-man signal to an outside check such as healthchecks.io, which tells the owner when the pings stop. The alerts in hl_health run on
    this server, so they cannot say that the server itself has stopped. Sent after every pass, whatever its steps did: step faults are hl_health's to report."""
    from apex.alert_config import heartbeat_url
    url = (url or heartbeat_url()).strip()
    if not url:
        return "off"
    try:
        if get is None:
            import requests
            get = requests.get
        get(url, timeout=10).raise_for_status()
        return "sent"
    except Exception as e:                 # a failed ping must never stop the loop; the outside check then alerts, which is right
        return f"failed: {type(e).__name__}"


if __name__ == "__main__":
    os.chdir(ROOT)
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("--loop", action="store_true")
    x = a.parse_args()
    if not x.loop:
        ok = all(once().values())
        print("heartbeat", heartbeat(), flush=True)
        sys.exit(0 if ok else 1)
    while True:
        once()
        print("heartbeat", heartbeat(), flush=True)
        time.sleep(seconds_to_next(pd.Timestamp.now(tz="UTC")))
