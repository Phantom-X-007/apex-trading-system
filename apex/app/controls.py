"""The Control Center's controls. Each one writes an operator file the system already reads, nothing more.

Runner flags (state/hl_core_exec/<runner>[/testnet]/):
    HALT      the runner sends no orders at all (risk review holds with operator_paused). Its own drawdown and
              day-loss flattens still fire. Remove it to resume.
    FLATTEN   the runner closes everything: the 5-minute watch fires a cycle within minutes, the hourly pass at latest.
              Stays flat while the file exists.
Testnet copy (state/testnet/):
    gear.txt  1..5, read every pass. FORCE makes the next pass trade to targets now (then the loop deletes it).
    RESTART   keepalive stops and restarts the testnet copy and the watch at its next run (every 15 min), never mid-pass.
    runner.txt  which stack runner the testnet copy follows; takes effect on restart, with the runner's handover.
    REFUSED   written by the copy when the account or URL is not what it left; it holds until the owner deletes it.
Paper books with a command inbox (state/fund, state/crypto_book): one JSON command in control/commands/, executed by
apex.live.control on the next hourly cycle and moved to commands/done/ with its result.

Every call is appended to state/app/audit.jsonl, refused ones included. Danger-level actions need the confirmation
phrase the page asks for, checked here as well as in the page.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from . import data as D

AUDIT = D.APP / "audit.jsonl"
JOBS_DIR = D.APP / "jobs"
SAFE, CAUTION, DANGER = "safe", "caution", "danger"
BOOK_CMDS = {"pause", "resume", "size_multiplier", "disable_strategy", "enable_strategy", "disable_symbol", "enable_symbol",
             "circuit_level", "circuit_reset", "flatten_all"}
BOOK_STRATEGIES = ("xs_carry", "xs_mom", "ts_trend")
_SYMBOL = re.compile(r"^[A-Za-z0-9:#._\-]{1,24}$")
_lock = threading.Lock()


class Refusal(ValueError):
    pass


def _atomic_write(p: Path, body: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + f".{secrets.token_hex(4)}.tmp")       # never matches a reader's *.json glob
    try:
        tmp.write_text(body, encoding="utf-8")
        os.replace(tmp, p)
    except BaseException:
        try:                                                           # a full disk leaves a 0-byte .tmp behind: never keep it
            tmp.unlink()
        except OSError:
            pass
        raise


KILL_FLAGS = frozenset({"HALT", "FLATTEN"})                           # every loop checks only that these exist, never what they say


def _create_empty(p: Path) -> None:
    """W62 H-2: a full disk cannot take the note, but an empty file needs no data block: create it (create-only, never truncates)."""
    try:
        os.close(os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:                                            # someone else set it meanwhile: it is set
        pass


def _flag(p: Path, on: bool, note: str) -> dict:
    before = p.exists()
    if on and not before:
        try:
            _atomic_write(p, f"{D.iso_now()}Z {note}\n")
        except OSError:
            if p.name not in KILL_FLAGS:
                raise
            _create_empty(p)                                           # a risk reduction is never blocked by a full disk
        if not p.exists():                                             # never report a HALT/FLATTEN that is not on disk
            raise OSError(f"{p.name} was not created")
    elif not on and before:
        p.unlink()
    return {"file": str(p.relative_to(D.ROOT) if p.is_relative_to(D.ROOT) else p), "before": before, "after": p.exists()}


def audit(entry: dict) -> None:
    D.APP.mkdir(parents=True, exist_ok=True)
    Path(AUDIT).parent.mkdir(parents=True, exist_ok=True)
    with _lock, open(AUDIT, "a", encoding="utf-8") as f:
        f.write(json.dumps({"t": D.iso_now() + "Z", **entry}, default=str) + "\n")


def audit_tail(n: int = 300) -> List[dict]:
    return list(reversed(D.tail_jsonl(AUDIT, n)))


# ------------------------------------------------------------------------------------------------ the actions
def _runner(params: dict) -> Path:
    name = str(params.get("target", ""))
    try:
        return D.runner_dir(name)
    except KeyError as e:
        raise Refusal(str(e))


def _bool(params: dict) -> bool:
    v = params.get("value")
    if isinstance(v, bool):
        return v
    raise Refusal("value must be true or false")


def a_runner_halt(p: dict) -> dict:
    d = _runner(p)
    return _flag(d / "HALT", _bool(p), "operator halt from the Control Center")


def a_runner_flatten(p: dict) -> dict:
    d = _runner(p)
    return _flag(d / "FLATTEN", _bool(p), "operator flatten from the Control Center")


GEAR_MIN, GEAR_MAX = 1.0, 5.0


def _finite(v: Any, what: str) -> float:
    """A finite number from the page: never a bool (float(True) is 1.0), never NaN or Inf ('nan', 'inf' and 1e309 all parse)."""
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        raise Refusal(f"{what} must be a number")
    try:
        x = float(v)
    except (TypeError, ValueError, OverflowError):
        raise Refusal(f"{what} must be a number")
    if not math.isfinite(x):
        raise Refusal(f"{what} must be a finite number")
    return x


def _read_gear(path: Path) -> Optional[float]:
    """A gear read from a state file, or None when it is missing, unparsable, non-finite or outside 1..5. The glide used to step from
    whatever parsed, so 'inf' or 'nan' in gear.txt was written back as 'inf'/'nan', and an out-of-range target walked the gear past 5."""
    try:
        g = float(D._first_line(path) or "")
    except (TypeError, ValueError, OverflowError):
        return None
    return g if math.isfinite(g) and GEAR_MIN <= g <= GEAR_MAX else None


def a_testnet_gear(p: dict) -> dict:
    g = _finite(p.get("value"), "gear")
    if not GEAR_MIN <= g <= GEAR_MAX:
        raise Refusal("gear must be between 1 and 5 (the copy reads anything else as 1)")
    path = D.TESTNET / "gear.txt"
    before = D._first_line(path)
    _atomic_write(path, f"{g:g}\n")
    (D.TESTNET / GEAR_TARGET).unlink(missing_ok=True)             # setting it outright ends any glide
    return {"file": "state/testnet/gear.txt", "before": before, "after": f"{g:g}", "note": "read on the next pass; FORCE trades to it now"}


GEAR_TARGET = "gear_target.txt"
GEAR_GLIDE = "gear_glide.json"
GLIDE_STEP = 1.0
GLIDE_EVERY_MIN = 50.0


def _glide_step(now: dt.datetime, target: float) -> Optional[dict]:
    if isinstance(target, bool) or not isinstance(target, (int, float)) or not math.isfinite(target) or not GEAR_MIN <= target <= GEAR_MAX:
        return None                                               # fail closed: no step toward a target the copy would not accept
    path = D.TESTNET / "gear.txt"
    cur = _read_gear(path) or GEAR_MIN                            # the copy reads anything outside 1..5 as 1
    if abs(cur - target) < 1e-9:
        return None
    nxt = min(GEAR_MAX, max(GEAR_MIN, cur + max(-GLIDE_STEP, min(GLIDE_STEP, target - cur))))
    if not math.isfinite(nxt):
        return None
    _atomic_write(path, f"{nxt:g}\n")
    _flag(D.TESTNET / "FORCE", True, f"gear glide step to {nxt:g}x")       # a new gear is traded only by a pass that trades: the next hourly one
    rec = {"at": now.isoformat(), "from": cur, "to": nxt, "target": target}
    _atomic_write(D.TESTNET / GEAR_GLIDE, json.dumps(rec))
    audit({"action": "testnet.gear_glide.step", "ok": True, "result": rec})
    return rec


def a_testnet_gear_glide(p: dict) -> dict:
    """Move the gear to a target one step an hour, so each pass trades a fifth of the book or less and stays near the top of thin testnet
    books (2026-11-17: a single jump from 5x would sweep them). The first step is taken now; the app takes the rest (gear_glide_tick)."""
    g = _finite(p.get("value"), "the gear target")
    if not GEAR_MIN <= g <= GEAR_MAX:
        raise Refusal("the gear target must be between 1 and 5")
    _atomic_write(D.TESTNET / GEAR_TARGET, f"{g:g}\n")
    wait = D.glide_wait()
    at_target = abs((_read_gear(D.TESTNET / "gear.txt") or GEAR_MIN) - g) < 1e-9
    if wait and not at_target:                                    # an earlier step is still untraded: this glide's first step follows that pass
        return {"file": "state/testnet/gear.txt", "note": f"moving to {g:g}x, one step after each ok pass; the first step waits: {wait}"}
    step = _glide_step(dt.datetime.now(dt.timezone.utc), g)
    if step is None:
        (D.TESTNET / GEAR_TARGET).unlink(missing_ok=True)
        return {"file": "state/testnet/gear.txt", "note": f"already at {g:g}x"}
    return {"file": "state/testnet/gear.txt", "before": f"{step['from']:g}", "after": f"{step['to']:g}", "note": f"moving to {g:g}x, one step an hour"}


def gear_glide_tick(now: Optional[dt.datetime] = None) -> Optional[dict]:
    """Called by the app every few seconds: takes the next step toward the target between :30 and :50, once the hour's pass is done and
    well before the next, not within GLIDE_EVERY_MIN of the last step, and only once the testnet copy has completed an ok pass at the
    current gear since that step (D.glide_wait): a pass that fell back to paper traded nothing, so the gear stays where it is until one
    does. Clears the target on arrival."""
    tp = D.TESTNET / GEAR_TARGET
    if not tp.exists():
        return None
    now = now or dt.datetime.now(dt.timezone.utc)
    target = _read_gear(tp)
    if target is None:                                            # unparsable, NaN/Inf or outside 1..5: drop it rather than step toward it
        tp.unlink(missing_ok=True)
        return None
    cur = _read_gear(D.TESTNET / "gear.txt") or GEAR_MIN
    if abs(cur - target) < 1e-9:
        tp.unlink(missing_ok=True)
        return None
    if not 30 <= now.minute <= 50:
        return None
    last = D.jload(D.TESTNET / GEAR_GLIDE).get("at")
    if last:
        try:
            if (now - dt.datetime.fromisoformat(last)).total_seconds() < GLIDE_EVERY_MIN * 60:
                return None
        except ValueError:
            pass
    if D.glide_wait():                                            # the last step has not been traded: no second step on top of it
        return None
    step = _glide_step(now, target)
    if step and abs(step["to"] - target) < 1e-9:
        tp.unlink(missing_ok=True)
    return step


def a_testnet_force(p: dict) -> dict:
    return _flag(D.TESTNET / "FORCE", True, "one pass to targets, from the Control Center")


def a_testnet_leverage_auto(p: dict) -> dict:
    """The owner's switch: while on, the testnet copy may lower one market's cross leverage when the testnet refuses to grow a position past
    the size that leverage allows. The testnet signer sends no leverage change without it (apex.live.testnet_check.LEVERAGE_SWITCH)."""
    if not isinstance(p.get("value"), bool):
        raise Refusal("value must be true or false")
    return _flag(D.TESTNET / "LEVERAGE_AUTO", p["value"], "the testnet copy may lower leverage at a size limit, from the Control Center")


def a_testnet_restart(p: dict) -> dict:
    return _flag(D.TESTNET / "RESTART", True, "restart requested from the Control Center")


def a_testnet_reset(p: dict) -> dict:
    """The owner's reset of the testnet account's performance count (2026-11-18: resets had been hand edits of desk.json). Reads the
    account now and writes state/app/desk.json in one atomic replace: the count, win rate, every period and the full-stack view start
    from this instant at the balance and marks read now; the previous reset is kept in previous_resets. It closes nothing and changes
    no trading state (risk.json, the strategies' records, the loops). Refused when the balance cannot be read."""
    from . import trading as T
    try:
        rec = T.reset_record()
    except ValueError as e:
        raise Refusal(str(e))
    _atomic_write(D.APP / "desk.json", json.dumps(rec, indent=1, default=str))
    D.CACHE.clear()                                       # every page shows the new count at once
    return {"since": rec.get("testnet_since"), "baseline_equity": rec.get("testnet_baseline_equity"),
            "positions_at_marks": len(rec.get("testnet_baseline_positions") or {}), "simulated_legs": rec.get("testnet_baseline_shadow_note")}


def a_testnet_cancel_flag(p: dict) -> dict:
    which = str(p.get("value", ""))
    if which not in ("FORCE", "RESTART"):
        raise Refusal("value must be FORCE or RESTART")
    return _flag(D.TESTNET / which, False, "")


def a_testnet_runner(p: dict) -> dict:
    v = str(p.get("value", "")).strip()
    if v not in D.TESTNET_RUNNERS:
        raise Refusal(f"runner must be one of {', '.join(D.TESTNET_RUNNERS)}")
    path = D.TESTNET / "runner.txt"
    before = D._first_line(path)
    if before == v:
        return {"file": "state/testnet/runner.txt", "before": before, "after": v, "note": "unchanged"}
    if before:
        backup = D.TESTNET / f"runner.txt.bak_{time.strftime('%Y%m%d%H%M%S', time.gmtime())}"
        _atomic_write(backup, before + "\n")
    _atomic_write(path, v + "\n")
    return {"file": "state/testnet/runner.txt", "before": before, "after": v,
            "note": "takes effect when the copy restarts (request RESTART); the new runner takes the account over via its handover"}


def a_testnet_clear_refused(p: dict) -> dict:
    name = str(p.get("target", ""))
    if name not in D.TESTNET_RUNNERS:
        raise Refusal("target must be a testnet runner")
    path = D.EXEC / name / D.TESTNET_SUB / "REFUSED"
    if not path.exists():
        raise Refusal("no REFUSED file for that runner")
    reason = path.read_text(encoding="utf-8", errors="replace")[:600]
    keep = path.with_name(f"REFUSED.cleared_{time.strftime('%Y%m%d%H%M%S', time.gmtime())}")
    os.replace(path, keep)                                  # kept beside it, so the reason is never lost
    return {"file": str(path.relative_to(D.ROOT)), "before": True, "after": False, "kept_as": keep.name, "reason": D.redact(reason)}


_seq = {"last": 0}


def _inbox_name() -> str:
    """apex.live.control runs the inbox in sorted file-name order, so names must sort in the order the commands were sent,
    even several within one second: nanosecond time, forced strictly increasing."""
    with _lock:
        n = max(time.time_ns(), _seq["last"] + 1)
        _seq["last"] = n
    return f"{time.strftime('%Y%m%dT%H%M%S', time.gmtime(n / 1e9))}.{n % 1_000_000_000:09d}-app.json"


def a_book_command(p: dict) -> dict:
    book = str(p.get("target", ""))
    if book not in D.BOOKS:
        raise Refusal(f"book must be one of {', '.join(D.BOOKS)}")
    cmd = p.get("value")
    if not isinstance(cmd, dict) or cmd.get("cmd") not in BOOK_CMDS:
        raise Refusal(f"command must be one of {', '.join(sorted(BOOK_CMDS))}")
    name, clean = cmd["cmd"], {"cmd": cmd["cmd"]}
    if name == "size_multiplier":
        v = _finite(cmd.get("value"), "size_multiplier")
        if not 0.0 <= v <= 2.0:
            raise Refusal("size_multiplier must be within 0..2")
        clean["value"] = v
    elif name in ("disable_strategy", "enable_strategy"):
        if cmd.get("strategy") not in BOOK_STRATEGIES:
            raise Refusal(f"strategy must be one of {', '.join(BOOK_STRATEGIES)}")
        clean["strategy"] = cmd["strategy"]
    elif name in ("disable_symbol", "enable_symbol"):
        s = str(cmd.get("symbol", "")).strip()
        if not _SYMBOL.match(s):
            raise Refusal("symbol looks wrong")
        clean["symbol"] = s
    elif name == "circuit_level":
        lvl = cmd.get("level")
        if lvl is not None:
            if isinstance(lvl, bool):                             # int(True) is 1
                raise Refusal("level must be 0..5 or null")
            try:
                n = int(lvl)                                      # int(inf) raises OverflowError, int(nan) ValueError
            except (TypeError, ValueError, OverflowError):
                raise Refusal("level must be 0..5 or null")
            if isinstance(lvl, float) and lvl != n:               # 2.7 was silently truncated to 2
                raise Refusal("level must be 0..5 or null")
            lvl = n
            if lvl not in range(6):
                raise Refusal("level must be 0..5 or null")
        clean["level"] = lvl
    elif name == "flatten_all":
        clean["reason"] = "operator flatten from the Control Center"
    inbox = D.BOOKS[book] / "control" / "commands"
    fname = _inbox_name()
    _atomic_write(inbox / fname, json.dumps(clean))
    return {"file": str((inbox / fname).relative_to(D.ROOT)), "command": clean, "note": "executed by the book on its next hourly cycle"}


# ------------------------------------------------------------------------------------------------ jobs
def _python() -> str:
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe" and (exe.parent / "python.exe").exists():
        return str(exe.parent / "python.exe")
    return str(exe)


def _ps(*args: str) -> List[str]:
    return ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", *args]


JOBS: Dict[str, dict] = {
    "hl_status": {"title": "Full status check", "level": SAFE, "desc": "python -m apex.hl_status: every health line, read-only.",
                  "cmd": lambda: [_python(), "-m", "apex.hl_status"]},
    "dashboard": {"title": "Rebuild static dashboard", "level": SAFE, "desc": "python -m apex.dashboard writes reports/dashboard.html.",
                  "cmd": lambda: [_python(), "-m", "apex.dashboard"]},
    "daily_report": {"title": "Daily evidence report", "level": SAFE, "desc": "python -m apex.daily_report writes reports/daily_<day>.md.",
                     "cmd": lambda: [_python(), "-m", "apex.daily_report"]},
    "scoreboard": {"title": "Paper scoreboard", "level": SAFE, "desc": "python -m apex.hl_scoreboard: every forward book in one table.",
                   "cmd": lambda: [_python(), "-m", "apex.hl_scoreboard"]},
    "ops_audit": {"title": "Runtime and tape audit", "level": SAFE, "desc": "python -m apex.ops_audit --out reports/ops_latest.json (read-only).",
                  "cmd": lambda: [_python(), "-m", "apex.ops_audit", "--out", "reports/ops_latest.json"]},
    "ledger_offline": {"title": "Verify forward ledger (offline)", "level": SAFE, "desc": "python -m apex.fund.ledger_verify: hash chain and inputs, no network.",
                       "cmd": lambda: [_python(), "-m", "apex.fund.ledger_verify"]},
    "track_record": {"title": "Build the track record pack", "level": SAFE,
                     "desc": "python -m apex.fund.track_record: one printable page for outside investors, every figure from ledger_verify on state/ledger, with the hashes to check it against. Writes state/app/track_record.html and .json. Read-only, no network.",
                     "cmd": lambda: [_python(), "-m", "apex.fund.track_record"]},
    "grand_main_shadow_tick": {"title": "Tick Wave 20 Grand Main paper shadow", "level": SAFE,
                               "desc": "Run one realistic paper-only forward tick of the Wave 20 Grand Super-Stack (zero live orders)",
                               "cmd": lambda: [_python(), "-B", "-m", "apex.fund.grand_main_live_shadow", "--root", str(D.ROOT)],
                               "invalidate_a2_cache": True},
    "verify_controls": {"title": "Verify every control (sandbox)", "level": SAFE,
                        "desc": "Copies the live state into state/app/verify_sandbox and drives every control there through this server; the system's own watch, executor and command inbox then read the results. Live state is only read.",
                        "cmd": lambda: [_python(), str(D.ROOT / "scripts" / "verify_control_center.py")]},
    "stack_omni_pass": {"title": "Run a stack_omni paper pass now", "level": CAUTION,
                        "desc": "One forced paper pass of stack_omni (all 13 stack_best sleeves + the Hyperliquid legs of every family in the live-edge paper book + Grand Main tilts + 3.0x carry combined). Paper only.",
                        "cmd": lambda: [_python(), "-c", "import json, os; os.environ.pop('APEX_STACK_TESTNET', None); from apex.live import stack_exec as se; "
                                        "lock = se.state_lock(); lock.__enter__(); r = se.run(force=True, **{'state': se.STATE, **se.runner_args('stack_omni')}); "
                                        "print(json.dumps({k: r.get(k) for k in ('status', 'trigger', 'failed', 'equity', 'notes')}, default=str))"]},
    "stack_all_pass": {"title": "Run a stack_all paper pass now", "level": CAUTION,
                       "desc": "One paper pass of the combined stack (the hourly tick does this at :06). Paper only: the testnet copy runs only from its own loop.",
                       "cmd": lambda: [_python(), "-c", "import json, os; os.environ.pop('APEX_STACK_TESTNET', None); from apex.live import stack_exec as se; print(json.dumps(se.hourly(everything=True, env={}), default=str))"]},
    "stack_best_pass": {"title": "Run a stack_best paper pass now", "level": CAUTION,
                        "desc": "One paper pass of stack_best, the stack the testnet account copies (the hourly tick does this at :06). Paper only: the testnet copy runs only from its own loop.",
                        "cmd": lambda: [_python(), "-c", "import json, os; os.environ.pop('APEX_STACK_TESTNET', None); from apex.live import stack_exec as se; print(json.dumps(se.hourly(best=True, env={}), default=str))"]},
    "stack_dyn_pass": {"title": "Trade the stack_dyn paper book to its targets now", "level": CAUTION,
                       "desc": "One forced paper pass of stack_dyn, the dynamic stack: it trades to today's shares now instead of waiting for a trigger. Paper only: the testnet copy runs only from its own loop.",
                       "cmd": lambda: [_python(), "-c", "import json, os; os.environ.pop('APEX_STACK_TESTNET', None); from apex.live import stack_exec as se; "
                                       "lock = se.state_lock(); lock.__enter__(); r = se.run(force=True, **{'state': se.STATE, **se.runner_args('stack_dyn')}); "
                                       "print(json.dumps({k: r.get(k) for k in ('status', 'trigger', 'failed', 'equity', 'notes')}, default=str))"]},
    "stack_combo_pass": {"title": "Trade the stack_combo paper book to its targets now", "level": CAUTION,
                         "desc": "One forced paper pass of stack_combo (half stack_best fixed, half stack_dyn governed), the book the testnet account runs. Paper only.",
                         "cmd": lambda: [_python(), "-c", "import json, os; os.environ.pop('APEX_STACK_TESTNET', None); from apex.live import stack_exec as se; "
                                         "lock = se.state_lock(); lock.__enter__(); r = se.run(force=True, **{'state': se.STATE, **se.runner_args('stack_combo')}); "
                                         "print(json.dumps({k: r.get(k) for k in ('status', 'trigger', 'failed', 'equity', 'notes')}, default=str))"]},
    "mainnet_check": {"title": "Check mainnet readiness", "level": SAFE,
                      "desc": "python -m apex.live.mainnet --check: reads the mainnet account publicly (no key) and lists what is green and what is not.",
                      "cmd": lambda: [_python(), "-m", "apex.live.mainnet", "--check"]},
    "mainnet_dry_run": {"title": "Mainnet dry run", "level": SAFE,
                        "desc": "What the first live pass would send at the cap, on a paper copy at real prices with the owner-approved shares. Nothing is signed.",
                        "cmd": lambda: [_python(), "-m", "apex.live.mainnet", "--dry-run"]},
    "twin_tape_read": {"title": "Re-run the order-book twin test", "level": SAFE,
                       "desc": "python -m apex.twin_tape: the twin-listing arb on every recorded hour of the order book so far, at real prices. Writes reports/twin_tape_258.md. Research only.",
                       "cmd": lambda: [_python(), "-m", "apex.twin_tape"]},
    "flow_mm_read": {"title": "Run the flow-gated market-making test", "level": SAFE,
                     "desc": "python -m apex.flow_mm: Avellaneda-Stoikov quotes with and without an informed-flow gate on every recorded day of the order book (docs/HL_EDGE.md section 97). Writes reports/flow_mm.json. Research only, sends nothing.",
                     "cmd": lambda: [_python(), "-m", "apex.flow_mm"]},
    "perp_ohlcv_fetch": {"title": "Download daily bars for the factor test", "level": SAFE,
                         "desc": "python -m apex.data.perp_ohlcv: daily open, high, low, close and volume of every Binance perp in data/perp_universe.txt from data.binance.vision, into data/universe_ohlcv (skips what is there). Research data only.",
                         "cmd": lambda: [_python(), "-m", "apex.data.perp_ohlcv"]},
    "factor_zoo_read": {"title": "Run the factor-library test", "level": SAFE,
                        "desc": "python -m apex.factor_zoo: 438 published factor formulas on the Binance perp universe, development years only (docs/HL_EDGE.md section 98). Writes reports/factor_zoo.json. About 30 to 40 minutes. Research only.",
                        "cmd": lambda: [_python(), "-m", "apex.factor_zoo"]},
    "research_queue": {"title": "Run the queued research studies", "level": SAFE,
                       "desc": "python -m apex.research_jobs: runs, one after another, the studies listed in state/app/research_queue.txt from the fixed list in apex/research_jobs.py (docs/HL_EDGE.md sections 97 to 99). Logs to reports/research. Research only, sends nothing.",
                       "cmd": lambda: [_python(), "-m", "apex.research_jobs"]},
    "statarb_now": {"title": "Score the stat-arb books now", "level": SAFE, "desc": "Scores the stat-arb and order-book twin books now and refreshes today's spreads (the hourly tick does this every 4 hours).",
                    "cmd": lambda: [_python(), "-c", "import json; from apex.fund import statarb_shadow as s; from apex import hl_xyz as x; import pandas as pd; n=pd.Timestamp.now(tz='UTC').tz_localize(None); print(json.dumps(s.score(x.load(n), n)['books'], default=str))"]},
    "git_status": {"title": "Show what is not committed", "level": SAFE, "desc": "git status and the last commits: what is on this branch and what is not yet saved to it.",
                   "cmd": lambda: ["cmd.exe", "/c", "git status -sb && git log --oneline -5"] if sys.platform == "win32" else ["sh", "-c", "git status -sb && git log --oneline -5"]},
    "git_push": {"title": "Push this branch to GitHub", "level": CAUTION, "desc": "git push origin HEAD, never forced: sends the commits on the current branch to GitHub with this PC's git login. Uncommitted files are not sent.",
                 "cmd": lambda: ["git", "push", "origin", "HEAD"]},
    "tests_app": {"title": "Control Center tests", "level": SAFE, "desc": "python -m pytest -q tests/test_app.py (offline fixtures).",
                  "cmd": lambda: [_python(), "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_app.py"]},
    "qr_support": {"title": "Install QR support", "level": CAUTION,
                   "desc": "python -m pip install --only-binary :all: -c requirements.lock segno: a small pure-Python QR code library from PyPI as a wheel, so the Phones page shows a code to scan for each link.",
                   "cmd": lambda: [_python(), "-m", "pip", "install", "--only-binary", ":all:", "-c", str(D.ROOT / "requirements.lock"), "segno"]},
    "optional_engines": {"title": "Install NautilusTrader and QuantLib (trial packages)", "level": CAUTION,
                         "desc": "python -m pip install --only-binary :all: -c requirements.lock -r requirements-optional.txt: NautilusTrader 1.231.0 (about 113 MB) and QuantLib 1.44 from PyPI as ready-made Windows wheels, for the Nautilus trial (docs/NAUTILUS_TRIAL.md) and apex/options_ql.py. The lock keeps every package APEX already pins where it is; nothing that runs today imports these.",
                         "cmd": lambda: [_python(), "-m", "pip", "install", "--only-binary", ":all:", "-c", str(D.ROOT / "requirements.lock"), "-r", str(D.ROOT / "requirements-optional.txt")]},
    "tests_all": {"title": "Full test suite", "level": SAFE, "desc": "python -m pytest -q (about 30 to 40 minutes, offline fixtures).",
                  "cmd": lambda: [_python(), "-m", "pytest", "-q", "-p", "no:cacheprovider"]},
    "keepalive": {"title": "Run keepalive now", "level": CAUTION, "windows": True,
                  "desc": "scripts\\keepalive.ps1: starts any session loop that is down. A pending RESTART is carried out by the scheduled keepalive task (every 15 minutes), since the loops run in that task's own Windows session.",
                  "cmd": lambda: _ps("-File", str(D.ROOT / "scripts" / "keepalive.ps1"))},
    "shortcut": {"title": "Add desktop shortcut", "level": SAFE, "windows": True, "desc": "Puts an 'APEX Control Center' shortcut on your desktop.",
                 "cmd": lambda: _ps("-Command", _shortcut_ps())},
}
_RUNNING: Dict[str, subprocess.Popen] = {}
# Audit Y05 / system.md section 5: heavy research/test jobs contend with the hourly trading tick (HH:05-HH:30 UTC).
HEAVY_JOBS = frozenset({"tests_all", "factor_zoo_read", "research_queue", "perp_ohlcv_fetch", "twin_tape_read", "flow_mm_read"})
HEAVY_TICK_WINDOW_MIN = (5, 30)
_REAPED_JOB_FILES: set = set()


def _in_heavy_tick_window(now: Optional[dt.datetime] = None) -> bool:
    """True during the hourly trading tick window (HH:05-HH:30 UTC) unless explicitly overridden."""
    if os.environ.get("APEX_ALLOW_HEAVY_DURING_TICK", "").strip().lower() in ("1", "true", "yes"):
        return False
    t = now or dt.datetime.now(dt.timezone.utc)
    lo, hi = HEAVY_TICK_WINDOW_MIN
    return lo <= t.minute < hi


def _shortcut_ps() -> str:
    target = str(D.ROOT / "APEX Control Center.bat").replace("'", "''")
    root = str(D.ROOT).replace("'", "''")
    icon = str(D.ROOT / "apex" / "app" / "static" / "icons" / "apex.ico").replace("'", "''")
    return ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Desktop')+'\\APEX Control Center.lnk');"
            f"$s.TargetPath='{target}';$s.WorkingDirectory='{root}';$s.WindowStyle=7;$s.Description='APEX Control Center';$s.IconLocation='{icon},0';$s.Save();"
            "Write-Output ('Shortcut created: '+$s.FullName)")


_JOB_ENV_STRIP_EXACT = frozenset({
    "HL_TESTNET_KEY", "HL_TESTNET_ADDRESS", "APEX_STACK_TESTNET",
    "HL_MAINNET_AGENT_KEY", "HL_MAINNET_ADDRESS",
})
_JOB_ENV_STRIP_SUBSTR = (
    "KEY", "SECRET", "TOKEN", "PASSWORD", "PASSWD", "CREDENTIAL", "AUTH",
    "ALERT_URL", "HEARTBEAT_URL",
)


def _is_sensitive_env(name: str) -> bool:
    u = name.upper()
    return u in _JOB_ENV_STRIP_EXACT or any(s in u for s in _JOB_ENV_STRIP_SUBSTR)


def _job_env() -> dict:
    """Subprocess environment for Control Center jobs (Audit H-01): strip wallet/API/auth/alert secrets while preserving OS and Python vars."""
    env = {k: v for k, v in os.environ.items() if not _is_sensitive_env(k)}
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _alive(pid) -> bool:
    """A job's process is still running (a reused PID belonging to something else does not count)."""
    try:
        import psutil
        return bool(pid) and any(n in psutil.Process(int(pid)).name().lower() for n in ("python", "powershell"))
    except Exception:
        return False


def _reap_stale_job_files(files: List[Path], active_pid: Optional[int]) -> None:
    """Audit system.md section 5: older job metadata files used to stay 'running' forever once superseded or ended."""
    for fp in files:
        key = str(fp)
        if key in _REAPED_JOB_FILES:
            continue
        rec = D.jload(fp)
        if not isinstance(rec, dict) or rec.get("status") != "running":
            _REAPED_JOB_FILES.add(key)
            continue
        pid = rec.get("pid")
        if active_pid is not None and pid == active_pid:
            continue
        if not _alive(pid):
            rec.update(status="done", code=None, ended="ended or superseded (process not running)")
            _atomic_write(fp, json.dumps(rec))
            _REAPED_JOB_FILES.add(key)


def _invalidate_a2_cache() -> None:
    try:
        from . import apex2_data as A2
        A2._cache.clear()
    except Exception:
        pass


def _job_last(jid: str) -> Tuple[List[Path], dict, dict]:
    """A job's metadata files (oldest first), its newest record as stored, and that record as it stands now (a 'running' record whose
    process has ended reads as done). Reads only: nothing is written (W63 E7)."""
    p = _RUNNING.get(jid)
    files = sorted(JOBS_DIR.glob(f"*-{jid}.json"))
    stored = D.jload(files[-1]) if files else {}
    meta = dict(stored)
    if meta.get("status") == "running":
        if p is not None and p.poll() is not None:
            meta.update(status="done", code=p.returncode, ended=D.iso_now() + "Z")
        elif p is None and not _alive(meta.get("pid")):         # started by an earlier run of the app, now finished
            meta.update(status="done", code=None, ended="unknown (the app restarted while it ran)")
    return files, stored, meta


def reap_job_files() -> None:
    """Write down what jobs_state() only derives: superseded records and finished 'running' records become 'done' on disk. Called from
    the owner's job.run POST (a_job_run), never from a GET (W63 E7: GET /api/controls used to rewrite these files for any link)."""
    for jid, spec in JOBS.items():
        p = _RUNNING.get(jid)
        running_now = p is not None and p.poll() is None
        files, stored, meta = _job_last(jid)
        if len(files) > 1:
            _reap_stale_job_files(files[:-1], p.pid if running_now else None)
        if files and stored.get("status") == "running" and meta.get("status") == "done":
            _atomic_write(files[-1], json.dumps(meta))
            if spec.get("invalidate_a2_cache"):
                _invalidate_a2_cache()


# What a non-owner is shown of a job's last run: whether and when it ran and its exit code. Never its log path or process id (W63 E7).
JOB_LAST_VIEWER_KEYS = ("status", "started", "ended", "code")


def jobs_state(role: str = "viewer") -> List[dict]:
    """The job catalogue, read only (W63 E7: no file is written, no cache cleared). The owner gets each job's full last record; any
    other role (the default, so an unknown caller fails closed) gets JOB_LAST_VIEWER_KEYS only."""
    owner = role == "owner"
    out = []
    for jid, spec in JOBS.items():
        p = _RUNNING.get(jid)
        running_now = p is not None and p.poll() is None
        _, _, meta = _job_last(jid)
        last = (meta if owner else {k: meta[k] for k in JOB_LAST_VIEWER_KEYS if k in meta}) or None
        out.append({"id": jid, "title": spec["title"], "level": spec["level"], "desc": spec["desc"],
                    "available": not spec.get("windows") or sys.platform == "win32",
                    "heavy": jid in HEAVY_JOBS,
                    "running": running_now, "last": last})
    return out


def a_job_run(p: dict) -> dict:
    jid = str(p.get("target", ""))
    spec = JOBS.get(jid)
    if not spec:
        raise Refusal(f"unknown job {jid!r}")
    if spec.get("windows") and sys.platform != "win32":
        raise Refusal("this job runs on the Windows PC only")
    if jid in HEAVY_JOBS and not p.get("force") and _in_heavy_tick_window():
        raise Refusal("heavy jobs wait until :30 UTC so they do not contend with the hourly trading tick (HH:05-HH:30 UTC)")
    cur = _RUNNING.get(jid)
    if cur is not None and cur.poll() is None:
        raise Refusal("already running")
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    reap_job_files()                                     # the write-down jobs_state() no longer does on a GET (W63 E7)
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    log = JOBS_DIR / f"{stamp}-{jid}.log"
    cmd = spec["cmd"]()
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if jid in HEAVY_JOBS and sys.platform == "win32":
        flags |= getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x00004000)
    fh = open(log, "wb")
    try:
        proc = subprocess.Popen(cmd, cwd=str(D.ROOT), stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=_job_env(), creationflags=flags)
    finally:
        fh.close()
    _RUNNING[jid] = proc
    if spec.get("invalidate_a2_cache"):
        def _watch_done(pr: subprocess.Popen) -> None:
            try:
                pr.wait()
            finally:
                _invalidate_a2_cache()
        threading.Thread(target=_watch_done, args=(proc,), daemon=True, name=f"job-done-{jid}").start()
    rel_log = str(log.relative_to(D.ROOT) if log.is_relative_to(D.ROOT) else log).replace("\\", "/")
    meta = {"job": jid, "status": "running", "pid": proc.pid, "started": D.iso_now() + "Z", "log": rel_log}
    _atomic_write(JOBS_DIR / f"{stamp}-{jid}.json", json.dumps(meta))
    return meta


def a_ack_growth(p: dict) -> dict:
    """Clear a market from the growth-mode watch by hand, as xyz_shadow.watch_growth asks, only when no scored book can trade it."""
    m = str(p.get("target", ""))
    rows = {r["market"]: r for r in D.growth_lost()}
    if m not in rows:
        raise Refusal(f"{m} is not on the growth-mode list")
    if rows[m]["used_by_books"]:
        raise Refusal(f"{m} matters to the books ({rows[m]['why']}): it stays on the list until the books' fees are dealt with")
    seen = D.jload(D.GROWTH)
    seen["lost"] = [x for x in seen.get("lost", []) if x != m]
    seen["on"] = [x for x in seen.get("on", []) if x != m]      # so it is not reported again unless it re-enters growth mode and leaves again
    seen.setdefault("acknowledged", {})[m] = D.iso_now() + "Z"
    _atomic_write(D.GROWTH, json.dumps(seen))
    summ = D.GROWTH.parent / "xyz_summary.json"           # hl_status reads the list from the last scoring run's summary, which xyz_shadow
    s = D.jload(summ)                                     # rewrites only every 20 hours: bring its derived growth_lost field in line now
    if isinstance(s.get("growth_lost"), list) and m in s["growth_lost"]:
        s["growth_lost"] = [x for x in s["growth_lost"] if x != m]
        _atomic_write(summ, json.dumps(s, indent=1))
    D.HEALTH.refresh()
    return {"file": "state/fund/hl_shadow/growth_seen.json", "cleared": m, "why": rows[m]["why"], "note": "cleared; the status check runs again now"}


def a_health_refresh(p: dict) -> dict:
    D.HEALTH.refresh()
    return {"note": "status check started; the page updates when it finishes"}


# ------------------------------------------------------------------------------------------------ registry and dispatch
def _flag_level(p: dict) -> str:
    return CAUTION if p.get("value") is True else SAFE


def _flatten_level(p: dict) -> str:
    return DANGER if p.get("value") is True else CAUTION


def _book_level(p: dict) -> str:
    c = (p.get("value") or {}).get("cmd") if isinstance(p.get("value"), dict) else None
    return DANGER if c == "flatten_all" else (CAUTION if c in ("pause", "size_multiplier", "disable_strategy", "disable_symbol", "circuit_level") else SAFE)


# ------------------------------------------------------------------------------------------------ mainnet (HL_EDGE section 78)
def _mn():
    from apex.live import mainnet
    return mainnet


def a_mainnet_config(p: dict) -> dict:
    v = p.get("value") or {}
    if not isinstance(v, dict):
        raise Refusal("value must be {address, agent_address, cap_usd}")
    try:
        c = _mn().set_config({k: v[k] for k in ("address", "agent_address", "cap_usd") if k in v and v[k] not in (None, "")})
    except ValueError as e:
        raise Refusal(str(e))
    return {"config": {k: c[k] for k in ("address", "agent_address", "cap_usd", "max_dd", "max_day", "runner")}}


def a_mainnet_arm(p: dict) -> dict:
    try:
        return {"armed": _mn().arm(str(p.get("confirm", "")), by="owner (app)")}
    except ValueError as e:
        raise Refusal(str(e))


def a_mainnet_disarm(p: dict) -> dict:
    return {"disarmed": _mn().disarm("owner (app)")}


def _mn_path(rel: Path) -> Path:
    """mainnet's flag paths are relative to the loop's working folder, the checkout: the app's own may differ. Until 2026-11-18 the
    relative path went to _flag, whose relative_to(D.ROOT) raised ValueError, so the owner's HALT and FLATTEN buttons failed (and setting
    or lifting the flag depended on the app's working folder)."""
    return rel if Path(rel).is_absolute() else D.ROOT / rel


def _strict_bool(v: Any) -> bool:
    """Audit A14: reject non-boolean values (e.g. 'false') instead of Python truthiness."""
    if not isinstance(v, bool):
        raise Refusal("value must be true or false")
    return v


GLOBAL_HALT_LIFT_REFUSED = ("state/paper/GLOBAL_HALT (the fleet-wide phone / fleet kill) is in place and holds the mainnet loop and the "
                            "whole Stage 1 fleet, so Lift HALT is refused here and state/mainnet/HALT is kept. GLOBAL_HALT is lifted only "
                            "on the host: delete state/paper/GLOBAL_HALT there (that un-halts every fleet loop), then lift HALT here.")


def a_mainnet_halt(p: dict) -> dict:
    on = _strict_bool(p.get("value"))
    # W66 (after #665): the loop also holds on the fleet's GLOBAL_HALT. Lifting only state/mainnet/HALT then would report a lift that does
    # not happen, and this panel never removes GLOBAL_HALT (that un-halts the whole Stage 1 fleet). Fail closed: a GLOBAL_HALT path that
    # cannot be looked at counts as present. Setting HALT is never refused.
    if not on and _mn()._flag_present(_mn_path(_mn().GLOBAL_HALT)):
        raise Refusal(GLOBAL_HALT_LIFT_REFUSED)
    return _flag(_mn_path(_mn().HALT), on, "mainnet HALT from the Control Center")


def a_mainnet_flatten(p: dict) -> dict:
    return _flag(_mn_path(_mn().FLATTEN), _strict_bool(p.get("value")), "mainnet FLATTEN from the Control Center")


def a_dynamic_mode(p: dict) -> dict:
    from apex.live import dynamic
    try:
        return {"mode": dynamic.set_mode(str(p.get("value")), by="owner (app)")}
    except ValueError as e:
        raise Refusal(str(e))


def a_dynamic_switch(p: dict) -> dict:
    from apex.live import dynamic
    v = p.get("value")
    v = None if v in (None, "", "none", "auto") else str(v)
    try:
        return {"overrides": dynamic.set_override(str(p.get("target", "")), v)}
    except (KeyError, ValueError) as e:
        raise Refusal(str(e).strip("'\""))


def a_mainnet_approve(p: dict) -> dict:
    from apex.live import dynamic
    name = str(p.get("target", "")).strip()
    try:
        ok = dynamic.approve(name, by="owner (app)")
    except KeyError as e:
        raise Refusal(str(e).strip("'\""))
    return {"approved": name, "now": ok}


def a_phone(p: dict) -> dict:
    """Phone access (HL_EDGE section 83): on and off, and the team's view-only links."""
    from . import remote as R
    what = str(p.get("value", ""))
    try:
        if what == "on":
            return R.enable()
        if what == "off":
            return R.disable()
        if what == "add":
            r = R.add_viewer(str(p.get("target", "")), role=p.get("role", "viewer"), edition=p.get("edition"))
            return {**r, "note": f"view-only link made for {r['name']}"}
        if what == "remove":
            r = R.remove_viewer(str(p.get("target", "")))
            return {**r, "note": "link removed: it stops working at once"}
        if what == "rotate_owner":
            from . import server as S
            return S.rotate_owner_token()
    except (RuntimeError, ValueError, KeyError, FileNotFoundError, subprocess.SubprocessError) as e:
        raise Refusal(str(e).strip("'\""))
    raise Refusal(f"unknown phone action {what!r}")


def a_alerts(p: dict) -> dict:
    """Phone alerts (HL_EDGE section 85): a private ntfy topic, a test message, the daily summary, the offline watchdog."""
    from apex import alert_config as AC
    what, cfg = str(p.get("value", "")), AC.load()
    if what == "setup":
        if cfg.get("topic") and not p.get("target") == "new":
            return {"note": "phone alerts already set up", "topic": cfg["topic"]}
        cfg.update(server="https://ntfy.sh", topic="apex-" + secrets.token_urlsafe(18).replace("_", "x").replace("-", "y").lower(), daily=cfg.get("daily", True))
        AC.save(cfg)
        return {"note": "a private alert topic was made: subscribe to it on your phone", "topic": cfg["topic"]}
    if what == "test":
        if not AC.alert_url():
            raise Refusal("set up phone alerts first")
        import requests
        r = requests.post(AC.alert_url(), data="APEX test: phone alerts work. Real alerts look like this.".encode(), headers={"Title": "APEX", "Tags": "white_check_mark", **AC.ntfy_headers()}, timeout=15)
        if r.status_code >= 300:
            raise Refusal(f"ntfy answered {r.status_code}")
        return {"note": "test sent: it should be on your phone within seconds"}
    if what in ("daily_on", "daily_off"):
        cfg["daily"] = what == "daily_on"
        AC.save(cfg)
        return {"note": "daily summary " + ("on: every morning at 08:00 Bali" if cfg["daily"] else "off")}
    if what == "heartbeat":
        url = str(p.get("target") or "").strip()
        if url and not url.startswith("https://"):
            raise Refusal("the watchdog address must start with https://")
        cfg["heartbeat_url"] = url
        AC.save(cfg)
        return {"note": "offline watchdog " + ("saved: the PC pings it every hour" if url else "removed")}
    raise Refusal(f"unknown alerts action {what!r}")


def a_portfolio(p: dict) -> dict:
    """Portfolio (HL_EDGE section 86): monitored accounts and saved allocation plans. Nothing here places an order."""
    from . import portfolio as PF
    what, v = str(p.get("value", "")), p.get("target")
    try:
        if what == "add_account":
            v = v or {}
            a = PF.add_account(v.get("name"), v.get("venue"), v.get("address"), v.get("stack"), v.get("cap_usd"))
            return {"note": f"{a['name']} added: monitored, read from the exchange only", "id": a["id"]}
        if what == "remove_account":
            return {**PF.remove_account(str(v)), "note": "account removed from the list"}
        if what == "save_plan":
            pl = PF.save_plan(v or {})
            return {"note": f"plan '{pl['name']}' saved as a draft", "id": pl["id"]}
        if what == "remove_plan":
            return {**PF.remove_plan(str(v)), "note": "plan deleted"}
    except (ValueError, KeyError) as e:
        raise Refusal(str(e).strip("'\""))
    raise Refusal(f"unknown portfolio action {what!r}")


def _a8_lift_phrase(phrase: str, p: dict) -> Optional[str]:
    """Audit A8 (opt-in via APEX_A8_CONFIRM_LIFT=1): require a typed phrase to lift mainnet HALT/FLATTEN while keeping setting instant."""
    if p.get("value"):
        return None
    if os.environ.get("APEX_A8_CONFIRM_LIFT", "").strip().lower() in ("1", "true", "yes"):
        return phrase
    return None


ACTIONS: Dict[str, dict] = {
    "alerts": {"fn": a_alerts, "level": lambda p: SAFE, "confirm": None},
    "portfolio": {"fn": a_portfolio, "level": lambda p: SAFE, "confirm": None},
    "phone": {"fn": a_phone,
              "level": lambda p: DANGER if p.get("value") == "rotate_owner" else (CAUTION if p.get("value") in ("on", "add") else SAFE),
              "confirm": lambda p: "ROTATE OWNER LINK" if p.get("value") == "rotate_owner" else None},
    "runner.halt": {"fn": a_runner_halt, "level": _flag_level, "confirm": None},
    "runner.flatten": {"fn": a_runner_flatten, "level": _flatten_level, "confirm": lambda p: f"FLATTEN {p.get('target')}" if p.get("value") is True else None},
    "testnet.gear": {"fn": a_testnet_gear, "level": lambda p: CAUTION, "confirm": None},
    "testnet.gear_glide": {"fn": a_testnet_gear_glide, "level": lambda p: CAUTION, "confirm": None},
    "testnet.force": {"fn": a_testnet_force, "level": lambda p: CAUTION, "confirm": None},
    "testnet.leverage_auto": {"fn": a_testnet_leverage_auto, "level": _flag_level, "confirm": None},
    "testnet.restart": {"fn": a_testnet_restart, "level": lambda p: CAUTION, "confirm": None},
    "testnet.reset": {"fn": a_testnet_reset, "level": lambda p: DANGER, "confirm": lambda p: "RESET TESTNET"},
    "testnet.cancel_flag": {"fn": a_testnet_cancel_flag, "level": lambda p: SAFE, "confirm": None},
    "testnet.runner": {"fn": a_testnet_runner, "level": lambda p: DANGER, "confirm": lambda p: f"SWITCH {p.get('value')}"},
    "testnet.clear_refused": {"fn": a_testnet_clear_refused, "level": lambda p: DANGER, "confirm": lambda p: f"CLEAR {p.get('target')}"},
    "book.command": {"fn": a_book_command, "level": _book_level,
                     "confirm": lambda p: f"FLATTEN {p.get('target')}" if isinstance(p.get("value"), dict) and p["value"].get("cmd") == "flatten_all" else None},
    "job.run": {"fn": a_job_run, "level": lambda p: JOBS.get(str(p.get("target")), {}).get("level", SAFE), "confirm": None},
    "health.refresh": {"fn": a_health_refresh, "level": lambda p: SAFE, "confirm": None},
    "alert.ack_growth": {"fn": a_ack_growth, "level": lambda p: SAFE, "confirm": None},
    "dynamic.mode": {"fn": a_dynamic_mode, "level": lambda p: CAUTION, "confirm": lambda p: f"MODE {str(p.get('value', '')).upper()}"},
    "dynamic.switch": {"fn": a_dynamic_switch, "level": lambda p: CAUTION if p.get("value") in ("in", "out") else SAFE,
                       "confirm": lambda p: f"SWITCH {p.get('target')} {str(p.get('value')).upper()}" if p.get("value") in ("in", "out") else None},
    "mainnet.config": {"fn": a_mainnet_config, "level": lambda p: CAUTION, "confirm": None},
    "mainnet.arm": {"fn": a_mainnet_arm, "level": lambda p: DANGER, "confirm": lambda p: _mn().arm_phrase()},
    "mainnet.disarm": {"fn": a_mainnet_disarm, "level": lambda p: SAFE, "confirm": None},
    "mainnet.halt": {"fn": a_mainnet_halt, "level": lambda p: SAFE if p.get("value") else CAUTION,
                     "confirm": lambda p: _a8_lift_phrase("LIFT HALT MAINNET", p)},
    "mainnet.flatten": {"fn": a_mainnet_flatten, "level": lambda p: DANGER if p.get("value") else CAUTION,
                        "confirm": lambda p: "FLATTEN MAINNET" if p.get("value") else _a8_lift_phrase("LIFT FLATTEN MAINNET", p)},
    "mainnet.approve": {"fn": a_mainnet_approve, "level": lambda p: DANGER, "confirm": lambda p: f"APPROVE {p.get('target')}"},
}


def catalog(role: str = "viewer") -> dict:
    """GET /api/controls. Side-effect free (W63 E7); job log paths and process ids are the owner's only (jobs_state)."""
    return {"actions": sorted(ACTIONS), "book_commands": sorted(BOOK_CMDS), "strategies": list(BOOK_STRATEGIES), "jobs": jobs_state(role)}


# ------------------------------------------------------------------------------------------------ Telegram emergency halt (Wave 50 S6-B)
TELEGRAM_HALT_ENABLE_ENV = "APEX_TELEGRAM_HALT_ENABLED"
TELEGRAM_HALT_COMMANDS = frozenset({"/halt", "/flatten", "/status"})      # risk reductions and a read; never /arm, /order, /unhalt, config
TELEGRAM_KILL_ONLY_COMMANDS = frozenset({"/halt", "/flatten"})            # all a kill-switch overflow slot answers
_TG_COMMAND = re.compile(r"^(/[a-z0-9_]{1,32})(?:@[A-Za-z0-9_]{3,64})?$", re.IGNORECASE)   # the bridge's token, length capped
_TG_HTTP = {"TELEGRAM_HALT_DISABLED": 503, "BRIDGE_DISARMED": 503, "BRIDGE_UNAVAILABLE": 503, "SERVER_BUSY": 503,
            "REPLAY_STATE_CORRUPT": 503, "REPLAY_PERSIST_ERROR": 503, "INVALID_SECRET_TOKEN": 403, "AUTH_DENIED": 403,
            "COMMAND_NOT_ALLOWED": 403, "STALE_MESSAGE": 403, "FUTURE_MESSAGE": 403, "INVALID_MESSAGE_DATE": 403,
            "REPLAY_UPDATE_ID": 409, "RATE_LIMITED": 429, "HALT_WRITE_FAILED": 500}
_TG = {"config": None, "bridge": None}
_tg_lock = threading.Lock()


def _telegram_bridge(TKB, cfg):
    """One bridge per configuration, so its /status rate limit holds from one request to the next."""
    with _tg_lock:
        if _TG["config"] != cfg:
            _TG.update(config=cfg, bridge=TKB.TelegramKillBridge(cfg))
        return _TG["bridge"]


def _telegram_decide(update: Any, secret_token: Any, root: Path, env: Mapping[str, str], now_s: Optional[int], kill_only: bool) -> dict:
    if env.get(TELEGRAM_HALT_ENABLE_ENV) != "1":           # exactly "1": "true", "yes" or " 1" stay disarmed
        return {"code": "TELEGRAM_HALT_DISABLED", "error": f"disarmed: {TELEGRAM_HALT_ENABLE_ENV} is not 1"}
    from apex.ops import telegram_kill_bridge as TKB
    try:
        cfg = TKB.BridgeConfig.from_env(root, env, require_webhook_secret=True)
        if not cfg.armed:
            return {"code": "BRIDGE_DISARMED", "error": f"disarmed: {cfg.disarmed_reason}"}       # reason codes only, never a value
        bridge = _telegram_bridge(TKB, cfg)
    except Exception as e:                                 # a symlinked state folder or a malformed setting: fail closed
        return {"code": "BRIDGE_UNAVAILABLE", "error": type(e).__name__}
    if not isinstance(secret_token, str) or not secret_token or not bridge.verify_secret_token(secret_token):
        return {"code": "INVALID_SECRET_TOKEN", "error": "the X-Telegram-Bot-Api-Secret-Token header is missing or wrong"}
    msg = update.get("message") if isinstance(update, Mapping) else None
    if isinstance(msg, Mapping):                           # the only shape the bridge acts on: checked here before it can act
        if not bridge.verify_owner_message(msg):
            return {"code": "AUTH_DENIED", "error": "not the owner's chat"}
        words = msg.get("text").split() if isinstance(msg.get("text"), str) else []
        m = _TG_COMMAND.fullmatch(words[0]) if words else None
        cmd = m.group(1).lower() if m else None
        if cmd not in TELEGRAM_HALT_COMMANDS:
            return {"code": "COMMAND_NOT_ALLOWED", "command": cmd,
                    "error": "only /halt, /flatten and /status: nothing here arms, orders, lifts a halt or changes a setting"}
        if kill_only and cmd not in TELEGRAM_KILL_ONLY_COMMANDS:
            return {"code": "SERVER_BUSY", "command": cmd, "error": "server busy: only HALT and FLATTEN get through right now"}
    try:                                                   # freshness, update_id replay and the paper/ops flag writes: the bridge's,
        with _tg_lock:                                     # one at a time: its replay check-and-save and flag writes are not atomic
            r = bridge.handle_update(update, secret_token=secret_token, now_s=now_s)
    except Exception as e:                                 # a flag write failed: said loudly, never reported as a halt that happened
        return {"code": "HALT_WRITE_FAILED", "error": type(e).__name__}
    return {"ok": r.ok, "code": r.code, "command": r.command, "update_id": r.update_id, "written_count": len(r.written_paths),
            "reply_text": r.reply_text}


def telegram_halt(update: Any, secret_token: Any, *, root: Optional[Path] = None, env: Optional[Mapping[str, str]] = None,
                  now_s: Optional[int] = None, kill_only: bool = False, client: str = "") -> Tuple[int, dict]:
    """POST /api/controls/telegram-halt (server.py checks the owner's token first): one Telegram Update, forwarded verbatim by the owner's
    relay, run through apex.ops.telegram_kill_bridge. Ships disarmed. Refused in this order, audited, nothing written:
      1. APEX_TELEGRAM_HALT_ENABLED is not exactly "1" (503 TELEGRAM_HALT_DISABLED);
      2. the bridge is not armed with its bot token, owner chat id and webhook secret, all from the environment (503 BRIDGE_DISARMED);
      3. X-Telegram-Bot-Api-Secret-Token is missing or not TELEGRAM_WEBHOOK_SECRET (hmac.compare_digest; 403 INVALID_SECRET_TOKEN);
      4. the message is not from TELEGRAM_OWNER_CHAT_ID (403 AUTH_DENIED);
      5. the command is not /halt, /flatten or /status (403 COMMAND_NOT_ALLOWED: /arm, /order, /unhalt, /kill_bots, any setting);
    then the bridge refuses a stale or future message (403) and a replayed update_id (409), and writes only HALT and FLATTEN flags under
    state/paper (never ARMED, never an order, never a lift). A repeated HALT under a new update_id is answered 200 and keeps every flag."""
    res = _telegram_decide(update, secret_token, root or D.ROOT, os.environ if env is None else env, now_s, kill_only)
    res = {**res, "ok": res.get("ok") is True, "risk_reducing_only": True, "live_order_capable": False}
    audit({"action": "telegram.halt", **{k: res.get(k) for k in ("ok", "code", "command", "update_id", "written_count")}, "client": client})
    return (200 if res["ok"] else _TG_HTTP.get(res["code"], 400)), res


def execute(action: str, params: dict, client: str = "") -> dict:
    if params is not None and not isinstance(params, dict):       # a list or a string here raised AttributeError and dropped the connection, unaudited
        res = {"ok": False, "error": "params must be an object"}
        audit({"action": str(action)[:80], "params": f"refused: {type(params).__name__}", "client": client, **res})
        return res
    spec = ACTIONS.get(action)
    safe_params = {k: v for k, v in (params or {}).items() if k != "confirm"}
    if action == "alerts" and safe_params.get("value") == "heartbeat" and safe_params.get("target"):
        # Audit A19: keep the offline-watchdog capability URL out of audit.jsonl (same as ntfy topic)
        safe_params = {**safe_params, "target": "(kept out of the audit)"}
    if spec is None:
        res = {"ok": False, "error": f"unknown action {action!r}"}
        audit({"action": action, "params": safe_params, "client": client, **res})
        return res
    level = spec["level"](params or {})
    want = spec["confirm"](params or {}) if spec["confirm"] else None
    if want and str((params or {}).get("confirm", "")).strip() != want:
        res = {"ok": False, "error": f"confirmation phrase required: type {want}", "need_confirm": want, "level": level}
        audit({"action": action, "params": safe_params, "client": client, "level": level, "ok": False, "error": "missing confirmation"})
        return res
    try:
        result = spec["fn"](params or {})
        res = {"ok": True, "result": result, "level": level}
    except Refusal as e:
        res = {"ok": False, "error": str(e), "level": level}
    except OSError as e:                                   # a failed request's text carries its URL, and an alert's URL is the private topic
        res = {"ok": False, "error": type(e).__name__ + (f" (HTTP {e.response.status_code})" if getattr(getattr(e, "response", None), "status_code", None) else ""), "level": level}
    except Exception as e:                                 # Audit A13: unexpected control failures are still audited with their action & error type
        res = {"ok": False, "error": type(e).__name__, "level": level}
    kept = dict(res)
    if isinstance(kept.get("result"), dict) and "topic" in kept["result"]:
        kept["result"] = {**kept["result"], "topic": "(kept out of the audit)"}        # the owner sees it; the audit file never holds it (review, 2026-11-18)
    try:
        audit({"action": action, "params": safe_params, "client": client, **kept})
    except OSError as e:                                   # W62 H-2: a full disk must not turn a HALT that is on disk into an error answer
        res["audit"] = f"not written ({type(e).__name__})"
    return res
