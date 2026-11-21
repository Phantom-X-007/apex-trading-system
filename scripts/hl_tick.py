"""The hourly Hyperliquid work on its own, for a server: paper scoring, the order runner and the health checks.

python scripts/hl_tick.py          one pass
python scripts/hl_tick.py --loop   one pass now, then each hour at HH:06:30

Paper unless APEX_HL_CORE_TESTNET=1, which adds the testnet. There is no mainnet path. One step failing never stops the others or the loop.
The one step that concerns the real-money loop, mainnet_quiet, reads state files and can only send the owner an alert. The readiness step
refreshes the Go live checklist as fund_tick does: it reads and signs nothing.
A failed step is recorded in state/fund/health.json (failed_steps), as fund_tick records it, so apex.hl_status alerts on it; each pass also
writes state/fund/hl_tick.json (when, and which steps failed), which the container's healthcheck reads (deploy/compose.yml).
"""
from __future__ import annotations

import argparse
import inspect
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
HEALTH = ROOT / "state" / "fund" / "health.json"      # fund_tick's health file: apex.hl_status reads failed_steps from it (step_lines)
LAST_PASS = ROOT / "state" / "fund" / "hl_tick.json"  # this loop's own last pass, for the healthcheck
LOCK = ROOT / "state" / "fund" / "hl_tick.lock"       # Audit Y12: single-instance lock so overlapping server ticks never collide
LOCK_STALE_S = 55 * 60
PASS_DEADLINE_S = 50 * 60                             # Audit Y12: overall pass deadline leaving room for next hour's limits
ESTATE_BUDGET_S = 120       # the estate step's reads stop here (as fund_tick's): it runs before the stack passes
SCORING_LIMIT_S = 45 * 60    # a normal pass takes about 15 minutes. This leaves room for it and still reaches the next hour's limits on time


def acquire_lock(lock_path: Path = LOCK, stale_s: float = LOCK_STALE_S) -> bool:
    """Audit Y12: non-blocking atomic lock file with stale-lock recovery (matching fund_tick.py)."""
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()} {_now_iso()}".encode("utf-8"))
            os.close(fd)
            return True
        except FileExistsError:
            try:
                if time.time() - lock_path.stat().st_mtime > stale_s:
                    lock_path.unlink(missing_ok=True)
                    continue
            except OSError:
                continue
            return False
    return False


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


def _max1k_live() -> bool:
    """stack_max_1k retired 2026-11-20: runs only while the testnet copy runs it (scripts/fund_tick.max1k_live)."""
    try:
        return Path("state/testnet/runner.txt").read_text(encoding="utf-8").strip() == "stack_max_1k"
    except OSError:
        return False


def stack_max_1k_limits():
    from apex.live import stack_exec
    if not _max1k_live():
        return {"status": "retired"}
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


def stack_core_limits():
    from apex.live import stack_exec
    return stack_exec.hourly(limits_only=True, core=True)


def stack_core():
    from apex.live import stack_exec
    return stack_exec.hourly(core=True)              # carry at 3x, the hedge, the fade and bayes_band at 0.25 (HL_EDGE 109)


def stack_lab():
    from apex.live import stack_exec
    return stack_exec.hourly(lab=True)               # paper (testnet copy only if APEX_STACK_TESTNET names it): full_stack_c plus the strategy lab's five rules


def stack_max():
    from apex.live import stack_exec
    return stack_exec.hourly(maxed=True)            # paper, as above. The macro sleeve is scored by fund_tick, so on a server without it that sleeve adds nothing


def stack_max_1k():
    from apex.live import stack_exec
    if not _max1k_live():
        return {"status": "retired"}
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
    """After the targets and the weekend legs are set for the hour: the forward ledger fixes what the books hold before it earns.
    Only on the primary machine (audit Y03): until the PC is handed over its fund_tick writes the ledger, and a second writer here, on a
    copy of the same chain, would fork the forward record into two time-stamped continuations. The primary switch is the one the
    handover already sets for the owner's messages (APEX_TICK_MESSAGES=1, messages_here); copy state/ledger from the PC again just before
    setting it (deploy/README.md)."""
    if not messages_here():
        return "off: not the primary machine (APEX_TICK_MESSAGES is not 1): the PC writes the ledger until it is handed over"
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
    """Rules brought over from the owner's other projects, scored forward on their venue. docs/ESTATE_LEDGER.md. It runs before the stack
    passes, so its reads stop after ESTATE_BUDGET_S where estate_shadow.run takes a budget (fund_tick does the same, fix/laneF); stored
    bars stand in for the rest. Asked of the signature, so this works with and without that parameter."""
    from apex.fund import estate_shadow
    if not estate_shadow.due():
        return "not_due"
    budget = f"budget_s={ESTATE_BUDGET_S}" if "budget_s" in inspect.signature(estate_shadow.run).parameters else ""
    return limited(f"import json; from apex.fund import estate_shadow; print(json.dumps(estate_shadow.run({budget}), default=str)[-600:])", 10 * 60)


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
    from apex.hl_status import alert, record_clock
    record_clock()                         # the PC clock against Hyperliquid's, for the check in alert(); never raises
    return alert()


# The three steps fund_tick runs on the PC and this loop lacked (found 2026-11-18): without them a server's Go live checklist went stale,
# its owner was never told about strategies waiting for review, and no daily summary reached the phone. The same functions as fund_tick.
def mainnet_readiness():
    from apex.live import mainnet as checklist
    return {"ready": checklist.readiness().get("ready")}       # the Go live checklist stays current; reads only, signs nothing


def messages_here(env=os.environ) -> bool:
    """Whether this machine sends the owner's notices and daily summary. The PC sends them from fund_tick until it is handed over
    (deploy/pc_handover.ps1 disables that task); a server started before the handover would send each a second time, from the same copied
    state. So the server sends them only once deploy/.env says APEX_TICK_MESSAGES=1, set in the same step as the handover (deploy/README.md)."""
    return str(env.get("APEX_TICK_MESSAGES") or "").strip() == "1"


def notices():
    if not messages_here():
        return "off: APEX_TICK_MESSAGES is not 1 (the PC sends them until it is handed over)"
    from apex.app import data
    return {"sent": data.announce()}                           # once each: strategies ready for review, admissions and cuts (HL_EDGE 82)


def daily_summary():
    if not messages_here():
        return "off: APEX_TICK_MESSAGES is not 1 (the PC sends it until it is handed over)"
    from apex.app import daily
    return daily.send_if_due()                                 # once a day after 00:00 UTC when phone alerts are on


# estate before the stack passes (as fund_tick since fix/laneF): their bayes_band, chassis and superatr sleeves read the bars it refreshes,
# and after them they traded an hour late. mainnet_readiness and notices after profit_lock, daily_summary last, as on the PC.
STEPS: Dict[str, Callable] = {"hl_limits": hl_limits, "stack_limits": stack_limits, "stack_c_limits": stack_c_limits, "stack_n_limits": stack_n_limits, "stack_max_limits": stack_max_limits, "stack_max_1k_limits": stack_max_1k_limits, "stack_best_limits": stack_best_limits, "stack_dyn_limits": stack_dyn_limits, "stack_combo_limits": stack_combo_limits, "stack_lab_limits": stack_lab_limits, "stack_core_limits": stack_core_limits, "mainnet_quiet": mainnet_quiet, "unlocks": unlocks, "hl_books": hl_books, "hl_core_exec": hl_core_exec, "estate": estate, "stack": stack, "stack_c": stack_c, "stack_n": stack_n, "stack_max": stack_max, "stack_max_1k": stack_max_1k, "stack_best": stack_best, "stack_dyn": stack_dyn, "stack_combo": stack_combo, "profit_lock": profit_lock, "mainnet_readiness": mainnet_readiness, "notices": notices, "stack_lab": stack_lab, "stack_core": stack_core, "ledger": ledger, "hl_xyz": hl_xyz, "xyz_orb": xyz_orb, "hl_outcomes": hl_outcomes, "outcome_taker": outcome_taker, "tape_lab": tape_lab, "fwd_desk": fwd_desk, "execution_audit": execution_audit, "latency": latency, "hl_health": hl_health, "daily_summary": daily_summary}


def _now_iso() -> str:
    return pd.Timestamp.now(tz="UTC").isoformat(timespec="seconds")


def _write_json(path: Path, rec: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(rec, indent=2), encoding="utf-8")
    tmp.replace(path)


def note_step(label: str, error: BaseException = None, health: Path = None) -> None:
    """fund_tick.note_step's record, in the same file and shape: failed_steps {step: {at, type, count}} for every step whose last run
    raised, removed when it next succeeds (apex/hl_status.py step_lines reports them). Until 2026-11-18 a failed step here was a traceback
    in the container's log and nothing else. The exception's type only: its text can hold an address or a path."""
    health = HEALTH if health is None else Path(health)
    try:
        h = json.loads(health.read_text(encoding="utf-8")) if health.exists() else {}
        if not isinstance(h, dict):
            h = {}
        failed = h.get("failed_steps") if isinstance(h.get("failed_steps"), dict) else {}
        if error is None:
            if label not in failed:
                return
            failed.pop(label)
        else:
            before = failed.get(label) if isinstance(failed.get(label), dict) else {}
            failed[label] = {"at": _now_iso(), "type": type(error).__name__, "count": int(before.get("count") or 0) + 1}
            from apex.netcause import net_caused
            if net_caused(error):                  # the status page folds these into one "internet" line
                failed[label]["net"] = True
                from apex.netcause import dns_caused
                if dns_caused(error):              # named as the PC's DNS, not the internet
                    failed[label]["dns"] = True
        h["failed_steps"] = failed
        _write_json(health, h)
    except Exception as e:                 # bookkeeping: it must never stop a step or the loop
        print("step record not written:", type(e).__name__, flush=True)


def once(steps: Dict[str, Callable] = STEPS, health: Path = None, last_pass: Path = None, deadline_s: float = None) -> Dict[str, bool]:
    done = {}
    took: Dict[str, float] = {}            # seconds each step took (audit Y02): the only record of where an hour went
    skipped_deadline = []
    started = _now_iso()
    t_pass = time.monotonic()
    print(f"--- {started} hl tick", flush=True)
    for label, fn in steps.items():
        if deadline_s is not None and (time.monotonic() - t_pass) >= deadline_s:
            print(f"{label} skipped: pass deadline {deadline_s:.0f}s exceeded", flush=True)
            done[label] = False
            skipped_deadline.append(label)
            note_step(label, TimeoutError(f"hl_tick pass deadline ({deadline_s:.0f}s) exceeded"), health)
            continue
        t_step = time.monotonic()
        try:
            print(label, json.dumps(fn(), default=str)[:800], flush=True)
            done[label] = True
        except Exception as e:             # a venue or data fault in one step must not stop the limit checks in the next
            print(label, "failed", flush=True)
            traceback.print_exc()
            done[label] = False
            note_step(label, e, health)
            continue
        finally:
            took[label] = round(time.monotonic() - t_step, 1)
        note_step(label, None, health)
    try:
        _write_json(LAST_PASS if last_pass is None else Path(last_pass),
                    {"started": started, "at": _now_iso(), "failed": sorted(k for k, ok in done.items() if not ok),
                     "skipped_deadline": skipped_deadline, "steps_s": took, "total_s": round(time.monotonic() - t_pass, 1)})
    except Exception as e:
        print("last pass not written:", type(e).__name__, flush=True)
    return done


def heartbeat(url: str = "", get: Callable = None) -> str:
    """A dead-man signal to an outside check such as healthchecks.io, which tells the owner when the pings stop. The alerts in hl_health run on
    this server, so they cannot say that the server itself has stopped. Sent after every pass, whatever its steps did: step faults are hl_health's to report."""
    from apex.alert_config import beat
    return beat("tick", get=get, url=url)  # the beat file the quiet_alert loop watches, then the ping; a failed one never stops the loop


if __name__ == "__main__":
    os.chdir(ROOT)
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("--loop", action="store_true")
    x = a.parse_args()
    if not x.loop:
        if not acquire_lock():
            print("another hl_tick pass is already running; skipped", flush=True)
            sys.exit(0)
        try:
            ok = all(once(deadline_s=PASS_DEADLINE_S).values())
            print("heartbeat", heartbeat(), flush=True)
            sys.exit(0 if ok else 1)
        finally:
            LOCK.unlink(missing_ok=True)
    while True:
        if acquire_lock():
            try:
                once(deadline_s=PASS_DEADLINE_S)
                print("heartbeat", heartbeat(), flush=True)
            finally:
                LOCK.unlink(missing_ok=True)
        else:
            print("another hl_tick pass is already running; skipped", flush=True)
        time.sleep(seconds_to_next(pd.Timestamp.now(tz="UTC")))
