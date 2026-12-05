"""full_stack on paper: the three best books at full size at once, as orders. Rules are in docs/HL_EDGE.md section 11, cluster 69.

There is no mainnet path here. This is a paper venue with real prices and real funding rates, to show the whole book can be run: the daily carry, the hedge, and the weekend trade going on and off at its hours.
The evidence for the book stays its scored record in state/fund/hl_shadow/full_stack_daily.parquet. These fills are simulated at a flat cost.
For real fills, APEX_STACK_TESTNET=<runner> also runs that one runner on the Hyperliquid testnet, beside its paper book: apex/live/stack_testnet.py. Unset, nothing but paper runs.

python -m apex.live.stack_exec
"""
from __future__ import annotations

import argparse
import errno
import inspect
import json
import logging
import math
import os
import re
import socket
import time
from contextlib import contextmanager
from decimal import Context, Decimal, localcontext
from numbers import Real
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Tuple, Union

import numpy as np
import pandas as pd
import requests

from .. import hl_xyz as x
from ..desk.execution import BOOK_SKIP, NOT_OPENABLE, TIER_SKIP, VENUE_SKIP, PaperVenue, is_venue_skip
from ..desk.risk import RiskLimits
from ..fund import close_timing
from . import hl_core_exec as hx

STATE = Path("state/hl_core_exec/stack")
STATE_C = Path("state/hl_core_exec/stack_c")     # full_stack_c: carry on 100 coins with no coin past 5 % of capital
TARGETS_C = Path("state/fund/hl_shadow/stack_c_targets.json")
STATE_N = Path("state/hl_core_exec/stack_n")     # full_stack_n: carry and unlocks as one netted book, 5 % a coin
TARGETS_N = Path("state/fund/hl_shadow/stack_n_targets.json")
LIMITS = RiskLimits(max_gross=4.0, max_coin=1.25, max_turnover=4.5, max_data_age_h=48.0)
# full_stack_max (cluster 138): full_stack_c's capped carry, the HYPE hedge and the fade, plus trend, ML and the macro book at 1.0 each.
# The scored book is built on the uncapped carry. Here the carry is capped, as any real money must be. Paper only, to see whether it fits an account.
STATE_MAX = Path("state/hl_core_exec/stack_max")
SLEEVES_MAX = (("trend", Path("state/fund/hl_shadow/trend_targets.json")), ("ml", Path("state/fund/hl_shadow/ml_targets.json")))
MACRO = Path("state/fund/macro_shadow/summary.json")
MACRO_AGE_H = 96.0             # ETF closes stop at weekends, and the scored book holds the last ones through them
LIMITS_MAX = RiskLimits(max_gross=6.0, max_coin=1.25, max_turnover=6.0, max_data_age_h=48.0)
# stack_lab: full_stack_c plus the strategy lab's five rebuilt estate rules (cluster 225) as one sleeve at 1.0 of capital, from apex/fund/estate_shadow.
# Paper only. The lab's forward verdict is in the estate shadow; this shows the stacked book can be run as orders and what its margin is.
STATE_LAB = Path("state/hl_core_exec/stack_lab")
MAX_DD = 0.25
MAX_DAY_LOSS = 0.08            # the worst backtest day was about half of this
MAX_ORDER_FRAC = 1.5           # the hedge alone is one times equity
HYPE_UNITS = 1.0
PERP_LEV, HYPE_LEV, HYPE_LTV = 5.0, 10.0, 0.65
EMERGENCY_RATE = 0.004         # 0.40%/h emergency exit against a held weekend leg (owner approved 2026-11-26; HL native perps cap at +/-0.50%/h while xyz: HIP-3 cap is unverified, so 0.40%/h provides a tighter protective exit)
MAX_ACCRUE_H = 24.0            # a long gap is charged at most this, as the rates in it are not known
PAPER_EQUITY = 10_000.0
# Most builder markets take isolated margin only, and portfolio margin nets cross positions alone, so those legs need their own cash.
# At each market's top leverage, mostly 10x, a leg is gone after about a 5 % move: 16 of 436 isolated fade legs moved that far against
# the book on 4-hour closes from 2025-10 to 2026-11, and 2 moved past the 17 % that 3x allows. docs/HL_EDGE.md section 37.
ISO_LEV = 3.0
ISOLATED = ("noCross", "strictIsolated")
MODES = Path("state/hl_core_exec/margin_modes.json")
MODES_STALE_H = 24.0
# Book-level net direction of the added sleeves (trend, ML, macro, bayes_band and the fade), not the carry or the hedge, in stack_max and stack_lab.
# reports/stress_238.md: stack_max's net crypto -0.19 and net xyz +0.25, mirrored through 2020-03-12, lose 9.5-15 % in a day and trip the 8 % day kill.
NET_CRYPTO_CAP, NET_XYZ_CAP = 0.10, 0.10
# The weekend fade is sized at entry so a move this far against every leg costs at most this share of equity (stress_238 finding 6), then held at that size to the exit.
FADE_STRESS_MOVE, FADE_STRESS_LOSS = 0.15, 0.04
# Weekend fade size ramp, owner decision 2026-11-28 (docs/APEX_MASTER_STRATEGY.md section 14C item 3, section 15 Track 0 #3): the share of the
# fade's scored size (hl_xyz.fade_from_prices' legs, one times capital) entered from the weekend of FADE_RAMP_START_SUNDAY. The signal is unchanged.
# Step 0 is the size run before, about 7 %: stress scale x0.267, then the 0.10 net builder cap shared with the sleeves (stack_max, 2026-11-15).
# Up: 1->2 at 6 traded forward weekends, cumulative net P&L > 0 and none below -2 % of sleeve capital at scored size; 2->3 when the latest 12
# traded weekends meet the xyz_shadow bar (Sharpe > 0.5, total > 0) with drawdown < 10 %, and 3 holds only while they do, else back to 2.
# Down one step, never below 0, on two traded weekends in a row below -2 % or a drawdown past 10 %. Step 0 stays: going back up is the owner's.
# The record: fade_ramp_state.json where present, else the forward record from the bar store (fade_forward_record, fade_forward's arithmetic).
# The ramp sets the entry's size before the registered limits, which all still bind: the 0.10 net builder cap (registered in docs/HL_EDGE.md), fit_margin,
# the day and drawdown limits, HALT/FLATTEN and the funding emergency exit. So a one-way fade in a net-capped runner (stack_max, stack_core)
# stays inside NET_XYZ_CAP: its full 25 % needs the owner's sign-off on a revised NET_XYZ_CAP. Steps 2-3 pass the stress bound by the owner's decision.
FADE_RAMP_STEPS = (0.07, 0.25, 0.50, 1.00)
FADE_RAMP_DEFAULT_STEP = 1
FADE_RAMP_START_SUNDAY = "2026-11-29"
FADE_RAMP_STEP2_MIN_WEEKENDS, FADE_RAMP_STEP3_MIN_WEEKENDS = 6, 12
FADE_RAMP_BAD_WEEKEND_LIMIT = Decimal("-0.02")
FADE_RAMP_MAX_DD = Decimal("0.10")
FADE_RAMP_MIN_SHARPE = Decimal("0.5")
FADE_RAMP = "fade_ramp_state.json"    # {"weekends": [{"sunday": "YYYY-MM-DD", "pnl": net at scored size, "traded": bool}, ...], "max_step": hold}
FADE_RAMP_STEPS_DEC = tuple(Decimal(str(v)) for v in FADE_RAMP_STEPS)     # the same shares, exact: 0.07, 0.25, 0.5, 1.0 (Wave 49 S1-1)
# Funding stop, for every held perp leg but the HYPE hedge (registered 2026-11-10, before its backtest was looked at; owner's spec after INIT short paid
# about -0.22 %/h in a squeeze). Rule: a held leg whose mainnet funding against its side is >= FUNDING_STOP_RATE an hour for FUNDING_STOP_PRINTS
# consecutive hourly prints is cut to 0 and held out ("funding-stopped") until funding against that side has stayed below FUNDING_STOP_RELEASE
# for FUNDING_STOP_RELEASE_H hours. Candidates registered: 0.05 %, 0.1 % and 0.2 % an hour. The choice: help (net >= 0) on both halves of the
# backtest, else the most conservative candidate neutral within noise. Carry holds the side that receives funding, so it should rarely fire there.
# Result (HL hourly funding where the repo has it, the panel's daily funding / 24 elsewhere; cut and re-entry at the daily close, so late):
# no candidate helped on both halves of the stack_max proxy (2025-12 to 2026-09): 0.05 % +0.01 % in all (t 0.02), 0.1 % -0.02 % (t -0.04),
# 0.2 % -0.28 % (t -1.37, negative on both halves). Squeezes kept running: the price given up matched or beat the funding saved.
# 0.1 % is chosen as the most conservative candidate neutral within noise; it is also the one that helped on both halves of stack_max's base
# (carry and unlocks netted, 2023-06 to 2026-09, +0.25 %). It is a guard against a runaway rate, not a source of return.
FUNDING_STOP_CANDIDATES = (0.0005, 0.001, 0.002)
FUNDING_STOP_RATE = 0.001
FUNDING_STOP_PRINTS = 2
FUNDING_STOP_RELEASE = FUNDING_STOP_RATE / 2
FUNDING_STOP_RELEASE_H = 24.0
FUNDING_STOP = "funding_stop.json"
FUNDING_STOP_PREFIX = "funding stop"
MARGIN_PREFIX = "margin use"
EMERGENCY_PREFIX = "funding emergency on"
# One writer of the stack runners' state at a time: the hourly pass (hourly(), stack_testnet.one_pass) and the fast watch share this file.
# The lock is the OS's on LOCK.os.lock (state_lock): released with the holder's process, in whichever container (deploy/compose.yml's tick, watch
# and app share state/ but not PIDs). LOCK names its holder ("<pid> <time taken> <host id>") and its modification time is refreshed
# (refresh_lock) at each phase and each order or batch, for diagnosis and for a token left by the code before the OS lock, which is judged
# as that code judged it. The file's age alone used to decide, so a live pass past 30 minutes lost the lock (review, 2026-11-18).
LOCK = Path("state/hl_core_exec/.lock")
LOCK_STALE_S = 30 * 60        # a token from before the OS lock whose heartbeat is this old: its holder hung, and the lock is taken over
LOCK_WAIT_S = 10 * 60         # the hourly pass waits this long for a fast-watch pass to finish; the fast watch does not wait
_HELD: Dict[str, str] = {}    # this process's locks: {path: token}, for refresh_lock


DISK_FULL = tuple(e for e in (errno.ENOSPC, getattr(errno, "EDQUOT", None), errno.EFBIG) if e is not None)


class Locked(RuntimeError):
    """Another pass holds the runners' state."""


def host_id() -> str:
    """Where this process's PIDs mean something: the host name, and on Linux the PID namespace's inode (two containers on one host share
    neither). No spaces, so it is the lock token's third field."""
    out = socket.gethostname() or "host"
    try:
        out += f":{os.stat('/proc/self/ns/pid').st_ino}"
    except OSError:                                         # not Linux, or /proc unreadable: the host name alone
        pass
    return out.replace(" ", "_")


def pid_alive(pid: int, since: Optional[float] = None) -> bool:
    """Whether process pid is running. since: when it took the lock; a process started after that is another one under a reused PID.
    psutil where installed (the ops extra); otherwise OpenProcess on Windows (os.kill would end the process there) and signal 0 on POSIX.
    Anything that cannot be told counts as alive, so the heartbeat's age decides."""
    if pid <= 0:
        return False
    try:
        import psutil
    except ImportError:
        psutil = None
    if psutil is not None:
        try:
            p = psutil.Process(pid)
            if not p.is_running() or p.status() == psutil.STATUS_ZOMBIE:
                return False
            return since is None or p.create_time() <= since + 1.0
        except psutil.NoSuchProcess:
            return False
        except Exception:                                   # AccessDenied and the rest: it exists, or cannot be told
            return True
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.argtypes, k32.OpenProcess.restype = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD), wintypes.HANDLE
            k32.GetExitCodeProcess.argtypes, k32.GetExitCodeProcess.restype = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)), wintypes.BOOL
            k32.CloseHandle.argtypes, k32.CloseHandle.restype = (wintypes.HANDLE,), wintypes.BOOL
            h = k32.OpenProcess(0x1000, False, int(pid))      # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return ctypes.get_last_error() == 5           # ERROR_ACCESS_DENIED: it exists; anything else (87): no such process
            try:
                code = wintypes.DWORD()
                if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                    return True
                return code.value == 259                      # STILL_ACTIVE
            finally:
                k32.CloseHandle(h)
        except Exception:
            return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:                                         # PermissionError: another user's live process
        return True
    return True


def _lock_free(p: Path, held_by: str) -> bool:
    """Asked only by the holder of the OS lock (state_lock): may the token file it finds be replaced? A token naming a host ("<pid> <time>
    <host>") was written by an OS-lock holder, and that lock is free now, so its holder is gone. A token without one (the code before the
    OS lock, which took the file alone) keeps that rule: free once its holder's process is gone or its heartbeat is LOCK_STALE_S old."""
    parts = held_by.split()
    if len(parts) != 2:
        return True
    try:
        if time.time() - p.stat().st_mtime > LOCK_STALE_S:
            return True
        return not pid_alive(int(parts[0]), float(parts[1]))
    except (ValueError, OSError):                           # unreadable: the OS lock is the answer
        return True


def _os_lock(fd: int) -> bool:
    """Takes the OS's exclusive lock on the open lock file without waiting. Released by _os_unlock, or by the OS when the process dies."""
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:                                         # held by another process (or another open of it in this one)
        return False


def _os_unlock(fd: int) -> None:
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


def _read(p: Path) -> Optional[str]:
    try:
        return p.read_text(encoding="utf-8")
    except OSError:
        return None


def refresh_lock() -> None:
    """The heartbeat: touches every state lock this process holds, so a long pass is not taken for a dead one. Never raises."""
    for path, token in list(_HELD.items()):
        try:
            p = Path(path)
            if p.read_text(encoding="utf-8") == token:
                os.utime(p, None)
        except OSError:
            pass


@contextmanager
def state_lock(wait_s: Optional[float] = None, path: Optional[Path] = None, pause: Callable = time.sleep, degrade_token: bool = False):
    """Holds LOCK for the block, waiting up to wait_s (LOCK_WAIT_S) for it. Not re-entrant: a holder must call run(), not hourly().
    The lock itself is the OS's (flock on POSIX, msvcrt.locking on Windows) on <LOCK>.os.lock (a .lock name, so backups and checks that skip *.lock skip it), a file that is never removed: the OS lets it go
    when the holder's process dies, in any container sharing the folder, so no PID has to be judged and no file raced over. LOCK, the token
    file ("<pid> <time> <host>"), is still written while held and removed after, for the keepalive's restart check and for diagnosis.
    degrade_token (the mainnet loop, R-016): a token that cannot be written for want of space (ENOSPC, EDQUOT, EFBIG) does not hold the
    pass up: the OS lock is held all the same, so no second holder can enter, and the block runs at once. The block is given False then
    (True when the token was written), so its caller can run close-only. Every other caller, and every other error, is as before."""
    p = Path(path or LOCK)
    wait_s = LOCK_WAIT_S if wait_s is None else wait_s
    p.parent.mkdir(parents=True, exist_ok=True)
    token = f"{os.getpid()} {time.time():.6f} {host_id()}"
    token_ok = True
    end = time.time() + wait_s
    fd = os.open(p.with_name(p.name + ".os.lock"), os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o644)
    try:
        while True:
            held_by = None
            if _os_lock(fd):
                held_by = _read(p)
                if held_by is None or _lock_free(p, held_by):
                    try:
                        p.write_text(token, encoding="utf-8")
                        break
                    except OSError as e:                    # Windows: a reader has it open this moment; tried again after the pause
                        if degrade_token and e.errno in DISK_FULL:
                            token_ok = False                # held under the OS lock alone (see the docstring)
                            break
                        held_by = f"(token file not writable: {type(e).__name__})"
                _os_unlock(fd)                              # a holder from before the OS lock is still alive: wait for it
            held_by = held_by or _read(p) or "another process"
            if time.time() >= end:
                raise Locked(f"{p} is held by {held_by}")
            pause(1.0)
        _HELD[str(p)] = token
        try:
            yield token_ok
        finally:
            _HELD.pop(str(p), None)
            try:
                if p.read_text(encoding="utf-8") == token:
                    p.unlink()
            except OSError:
                pass
            _os_unlock(fd)
    finally:
        os.close(fd)


def all_mids(post: Callable = requests.post) -> Dict[str, float]:
    """The main venue's prices must arrive. Builder market prices only add to them, so losing them holds the fade's legs and nothing else."""
    out = hx.mainnet_mids(post)
    try:
        r = post(hx.HL_MAINNET_INFO, json={"type": "allMids", "dex": "xyz"}, timeout=15)
        r.raise_for_status()
        out.update({k: float(v) for k, v in r.json().items() if k.startswith("xyz:")})
    except (requests.RequestException, ValueError):
        pass
    return out


def _rate(c: dict) -> Optional[float]:
    """A market's funding from its asset context, or None when the venue gave none: unknown, never 0."""
    v = c.get("funding")
    if isinstance(v, bool):
        return None
    try:
        rate = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return rate if math.isfinite(rate) else None


def hourly_rates(post: Callable = requests.post) -> Dict[str, float]:
    """Each market's current funding rate per hour. A market the venue gave no rate for is left out, so the funding stop and the
    emergency check see it as unknown (they hold it) rather than as a rate of 0."""
    out: Dict[str, float] = {}
    for body in ({"type": "metaAndAssetCtxs"}, {"type": "metaAndAssetCtxs", "dex": "xyz"}):
        r = post(hx.HL_MAINNET_INFO, json=body, timeout=15)
        r.raise_for_status()
        meta, ctx = r.json()
        out.update({u["name"]: v for u, c in zip(meta["universe"], ctx) if (v := _rate(c)) is not None})
    return out


_LIVE_RATES = hourly_rates          # the live read, before any test replaces the name: a venue given it charges settled funding
H_MS = 3_600_000
FUNDING_PAGE = 500                  # fundingHistory answers at most this many rows a request
SETTLE_TIMEOUT_S = 5.0              # one fundingHistory read
SETTLE_BUDGET_S = 20.0              # a pass's funding reads stop here; the coins left stay owed to the next pass
_DOWN = "__down__"
_SETTLED: Dict[str, dict] = {}      # coin -> {"from", "hour", "rows"} or {"failed": hour}; _DOWN -> {"failed": hour}: one read a coin an hour


class SettledUnavailable(requests.RequestException):
    """No settled funding read this hour: an earlier read in it failed, for this coin or for the venue."""


def settled_funding(coin: str, start_ms: int, end_ms: int, post: Callable = requests.post,
                    timeout: float = SETTLE_TIMEOUT_S) -> Optional[List[Tuple[int, float]]]:
    """Mainnet's settled hourly rates for coin with start_ms < time <= end_ms, as (time ms, rate). None when the shared request budget is
    short (the read yields). A failed read raises, and is remembered for the rest of the clock hour: a dropped connection, a timeout, a 429
    or a 5xx for the venue (every coin waits for the next hour), any other fault for that coin. One read a coin an hour serves every book."""
    from .. import ratelimit
    hour = end_ms // H_MS
    for key in (_DOWN, coin):
        if (_SETTLED.get(key) or {}).get("failed") == hour:
            raise SettledUnavailable(f"{'the venue' if key == _DOWN else coin}: an earlier read failed this hour")
    cached = _SETTLED.get(coin)
    if not (cached and "rows" in cached and cached["from"] <= start_ms and cached["hour"] == hour):
        rows: List[Tuple[int, float]] = []
        t = start_ms + 1
        try:
            while t <= end_ms:
                body = {"type": "fundingHistory", "coin": coin, "startTime": t, "endTime": end_ms}
                if not ratelimit.acquire(ratelimit.info_weight(body), "research", block=False):
                    return None
                r = post(hx.HL_MAINNET_INFO, json=body, timeout=timeout)
                r.raise_for_status()
                page = r.json()
                ratelimit.charge_items(body, page)
                rows += [(int(x["time"]), float(x["fundingRate"])) for x in page]
                if len(page) < FUNDING_PAGE or int(page[-1]["time"]) + 1 <= t:
                    break
                t = int(page[-1]["time"]) + 1
        except (requests.ConnectionError, requests.Timeout):
            _SETTLED[_DOWN] = {"failed": hour}
            raise
        except requests.HTTPError as e:
            code = getattr(e.response, "status_code", None)
            _SETTLED[_DOWN if code is None or code == 429 or code >= 500 else coin] = {"failed": hour}
            raise
        except (requests.RequestException, ValueError, KeyError, TypeError):
            _SETTLED[coin] = {"failed": hour}
            raise
        cached = _SETTLED[coin] = {"from": start_ms, "hour": hour, "rows": rows}
    return [(t, f) for t, f in cached["rows"] if start_ms < t <= end_ms]


def _ms(iso: str) -> int:
    return int(pd.Timestamp(iso).timestamp() * 1000)


def settle_after(venue, now: pd.Timestamp, rec: dict) -> dict:
    """A scheduled pass's settled funding charge, once its limit check and cycle are done: the paper venue's, or a testnet copy's shadow's.
    Owed coins are named in rec's notes."""
    settle = getattr(venue, "charge_settled", None) or getattr(getattr(venue, "shadow", None), "charge_settled", None)
    note = settle(now) if settle is not None else None
    if note:
        rec.setdefault("notes", []).append(note)
    return rec


class FundedPaperVenue(PaperVenue):
    """PaperVenue with funding, which the older runner leaves out. A long pays a positive rate and a short collects it.

    Given the live rates read (hourly_rates, as every runner is), funding is charged from each coin's settled rates (fundingHistory), as
    FundVenue.settle_funding does, by charge_settled(), which run() calls once a scheduled pass has traded. account() reads nothing: it is
    called before the limit check, and a limit pass must never wait on funding reads. It records the size held (state funding_book), so
    each settlement is charged at the size held when it settled, a coin closed while its hours were owed included.
    history_fn(coin, start_ms, end_ms) -> [(time ms, rate)] or None (not now) replaces the read.
    Given any other rates_fn (a test, a what-if), that rate stands for every hour since the last charge, capped at MAX_ACCRUE_H, charged in
    account() as before. Either way a coin with no rate, no mark or no answer is not charged 0: its hours stay owed (state funding_owed)."""

    def __init__(self, state_dir: Path, mids_fn: Callable, rates_fn: Callable, now: pd.Timestamp, equity: float = PAPER_EQUITY,
                 history_fn: Optional[Callable] = None, cost_fn: Optional[Callable[[str], float]] = None):
        super().__init__(state_dir, mids_fn, equity=equity, cost_fn=cost_fn)
        self.rates_fn, self.now = rates_fn, now
        self.history_fn = history_fn if history_fn is not None else (settled_funding if rates_fn is _LIVE_RATES else None)

    # ---------------------------------------------------------------------------------------- settled funding (the live venue)
    def _snapshot(self) -> None:
        """The size and mark of every coin held now, or held since its last charged settlement. A later look in the same pass replaces it."""
        at = self.now.isoformat()
        first = "funding_book" not in self.s
        book = self.s.setdefault("funding_book", {})
        through = self.s.setdefault("funded_through", {})
        for c in sorted(set(self.s["qty"]) | set(book)):
            q = float(self.s["qty"].get(c) or 0.0)
            seg = book.get(c) or []
            if not seg and not q:
                continue
            px = self.s["px"].get(c) or (seg[-1][2] if seg else None)
            if not seg and first and self.s.get("funded_at"):        # a book from before the size record: held as now since its last charge
                seg = [[self.s["funded_at"], q, px]]
                through.setdefault(c, self.s["funded_at"])
                if self.s["funded_at"] != at:
                    self.s.setdefault("funding_approx", []).append(c)
            if seg and seg[-1][0] == at:
                seg[-1] = [at, q, px]
            elif not (seg and seg[-1][1] == q == 0.0):
                seg.append([at, q, px])
            book[c] = seg

    def charge_settled(self, now: Optional[pd.Timestamp] = None, budget_s: float = SETTLE_BUDGET_S, clock: Callable = time.monotonic) -> Optional[str]:
        """Charges each coin's settlements since the last one charged, at the size and mark held when each settled. Reads stop at the first
        failure or yield, or past budget_s: the coins left stay owed, with no read. Returns a note when any are owed."""
        if self.history_fn is None:
            return None
        if now is not None:
            self.now = now
        self._snapshot()
        book, through = self.s["funding_book"], self.s["funded_through"]
        now_ms, t0 = int(self.now.timestamp() * 1000), clock()
        paid, owed, stop = 0.0, {}, None
        for c in sorted(book):
            seg = [(_ms(t), float(q), p) for t, q, p in book[c]]
            if c not in through:
                held = [t for t, q, _ in seg if q]
                if not held:
                    continue
                through[c] = pd.Timestamp(held[0], unit="ms").isoformat()
            start = _ms(through[c])
            live = [s for s in seg if s[0] > start]
            carry = [s for s in seg if s[0] <= start][-1:]
            sizes = carry + live
            if not any(q for _, q, _ in sizes) or now_ms // H_MS * H_MS <= start:     # nothing held, or no hour has settled since
                continue
            if any(q and not p for _, q, p in sizes):              # no mark to price it at: owed, and no read spent on it
                owed[c] = through[c]
                continue
            if stop is None and clock() - t0 > budget_s:
                stop = "time budget"
            if stop is not None:
                owed[c] = through[c]
                continue
            try:
                rows = self.history_fn(c, start, now_ms)
            except (requests.RequestException, ValueError, KeyError, TypeError) as e:
                rows, stop = None, f"{type(e).__name__}"
            if rows is None:
                stop = stop or "request budget"
                owed[c] = through[c]
                continue
            for t, f in rows:
                before = [s for s in sizes if s[0] < t]
                _, q, p = before[-1] if before else sizes[0]
                paid += q * float(p) * f
            if rows:
                through[c] = pd.Timestamp(max(t for t, _ in rows), unit="ms").isoformat()
        for c in list(book):                                       # keep the sizes the next charge needs: from the last one charged on
            if c not in through:
                continue
            x = _ms(through[c])
            seg = book[c]
            keep = [s for s in seg if _ms(s[0]) <= x][-1:] + [s for s in seg if _ms(s[0]) > x]
            if c not in owed and not any(s[1] for s in keep) and not self.s["qty"].get(c):
                book.pop(c)
                through.pop(c)
            else:
                book[c] = keep
        self.s["equity"] -= paid
        self.s["funding_paid"] = float(self.s.get("funding_paid", 0.0)) + paid
        self.s["funding_owed"] = owed
        self._save()
        return f"funding owed for {len(owed)} coin(s), charged next pass ({stop or 'no mark'})" if owed else None

    # ---------------------------------------------------------------------------------------- a caller's own rates (rate x hours)
    def _charge_funding(self, last: pd.Timestamp) -> None:
        held = {c: q for c, q in self.s["qty"].items() if q}
        through = {c: v for c, v in (self.s.get("funded_through") or {}).items() if c in held}
        start = {c: pd.Timestamp(through.get(c, last)) for c in held}
        px = None
        paid, owed = 0.0, {}
        try:
            rates = self.rates_fn()
        except (requests.RequestException, ValueError, KeyError):    # the hours stay owed, and the next look charges them
            return
        for c, q in held.items():
            hours = min((self.now - start[c]) / pd.Timedelta(hours=1), MAX_ACCRUE_H)
            if hours <= 0:
                continue
            m = self.s["px"].get(c)
            if m is None:
                px = self.mids() if px is None else px
                m = px.get(c)
            rate = rates.get(c)
            if rate is None or not m:
                owed[c] = start[c].isoformat()
                continue
            paid += q * m * float(rate) * hours
            through[c] = self.now.isoformat()
        through.update(owed)
        self.s["equity"] -= paid
        self.s["funding_paid"] = float(self.s.get("funding_paid", 0.0)) + paid
        self.s["funded_through"] = through
        self.s["funding_owed"] = owed
        self.s["funded_at"] = self.now.isoformat()

    def account(self):
        if self.history_fn is not None:
            if self.s["qty"] or self.s.get("funding_book"):
                self._snapshot()                                   # sizes only: no read before the limit check
            self.s["funded_at"] = self.now.isoformat()
            return super().account()
        last = self.s.get("funded_at")
        if not self.s["qty"]:
            self.s["funded_at"] = self.now.isoformat()
            self.s.pop("funded_through", None)
            self.s.pop("funding_owed", None)
        elif last:
            if self.now > pd.Timestamp(last):                 # once a pass: owed hours wait for the next one, not the next look in this pass
                self._charge_funding(pd.Timestamp(last))
        else:
            self.s["funded_at"] = self.now.isoformat()
        return super().account()


def weekend_of(now: pd.Timestamp) -> Tuple[pd.Timestamp, bool, bool]:
    """(this weekend's Sunday, may a fade be entered now, should one be held now). A missed entry is not chased past 22:00 UTC, when the first markets reopen."""
    s = now.floor("D") - pd.Timedelta(days=(now.dayofweek + 1) % 7)
    start = s + 20 * x.HOUR
    return s, start <= now < s + 22 * x.HOUR, start <= now < s + 28 * x.HOUR


def fade_targets(state: Path, now: pd.Timestamp, mids: Dict[str, float], loader: Callable = x.load, held: Optional[set] = None,
                 shape: Optional[Callable[[Dict[str, float]], Dict[str, float]]] = None, ramp_cap=None) -> Tuple[Dict[str, float], str]:
    """Positions are set once per weekend at entry and held to the exit, as the rule says, whatever the prices do in between.
    ramp_cap: the owner's fade_ramp_step (fade_ramp_cap); None changes nothing.
    held: the weekend legs open now. Past the entry window a leg that was chosen but never opened, because that cycle was held or failed, is not opened late.
    shape: applied once to the entry's stress-sized legs before they are saved (stack_max_1k's concentration); None changes nothing.
    A ramped entry is locked only once a cycle has committed it (approved and traded: commit_fade), never on positions, which a sleeve in the
    same market can hold either way. Until then (a HALT held it, or the cycle failed) it is sized again inside the window from its saved pre-cap
    entry legs at the ramp's share now, never above the share it was set at, and the net caps bind it again; past the window it is not entered."""
    s, can_enter, hold = weekend_of(now)
    if not hold:
        return {}, ""
    p = Path(state) / "fade_legs.json"
    saved = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    if saved.get("sunday") == str(s.date()):
        legs = {c: float(w) for c, w in saved["targets"].items()}
        if _fade_uncommitted(saved, now):
            if not can_enter:                               # past the window: never entered, and its open legs (if any) are exits
                return {}, f"weekend of {s.date()}: the entry was never committed (held or failed), so no fade this weekend"
            step, scale, why = fade_ramp_scale(state, now, forward=lambda: fade_forward_record(loader(now), s), owner_cap=ramp_cap)
            k = scale if step > FADE_RAMP_DEFAULT_STEP else min(scale, float(saved.get("stress_scale", 1.0)))
            k0 = saved.get("entry_scale")
            f = min(1.0, k / float(k0)) if isinstance(k0, (int, float)) and not isinstance(k0, bool) and k0 > 0 else 0.0
            entry = {c: round(float(w) * f, 5) for c, w in (saved.get("entry_targets") or legs).items() if c in legs}
            hx._save(p, {**saved, "targets": entry, "entry_targets": entry, "entry_scale": round(min(k, float(k0 or 0.0)), 6), "ramp_step": step,
                         "ramp_scale": scale, "ramp_reason": why, "sized": False})
            return entry, f"weekend of {s.date()}: entry not committed yet, sized again at ramp step {step} ({why})"
        late = sorted(c for c in legs if c not in held) if held is not None and not can_enter else []
        if late:
            return {c: w for c, w in legs.items() if c not in late}, f"weekend of {s.date()}: {len(late)} leg(s) not opened in the entry window are not chased"
        return legs, ""
    if not can_enter:
        return {}, f"weekend of {s.date()}: entry missed, so no fade this weekend"
    d = loader(now)
    if s - 28 * x.HOUR not in d["H4"].index or s - pd.Timedelta(days=2) not in d["Q"].index:
        return {}, f"weekend of {s.date()}: Friday's data has not been refreshed, so no fade this weekend"
    legs = x.fade_from_prices(d, s, pd.Series(mids))
    raw = {c: float(r["side"] * r["w"]) for c, r in legs.iterrows()}
    stress = k = fade_stress_scale(raw)
    ramp: dict = {}
    if fade_ramped(now):                                    # the owner's ramp sets the share of scored size; before it, the prior sizing
        step, scale, why = fade_ramp_scale(state, now, forward=lambda: fade_forward_record(d, s), owner_cap=ramp_cap)
        k = scale if step > FADE_RAMP_DEFAULT_STEP else min(scale, stress)
        ramp = {"ramp_step": step, "ramp_scale": scale, "entry_scale": round(k, 6), "ramp_reason": why, "committed": False}
    targets = {c: round(w * k, 5) for c, w in raw.items()}
    if shape is not None:
        targets = {c: round(w, 5) for c, w in shape(targets).items()}
    if ramp:
        ramp["entry_targets"] = dict(targets)               # before the net caps and the margin fit: what an unfilled entry is sized again from
    bad = legs.attrs.get("bad_mids") or {}
    hx._save(p, {"sunday": str(s.date()), "targets": targets, "stress_scale": round(stress, 4), **ramp, "sized": False, **({"bad_mids": bad} if bad else {})})
    notes = (["bad mids left out of the fade: " + ", ".join(f"{c} ({w})" for c, w in bad.items())] if bad else []) + \
        ([f"fade at ramp step {ramp['ramp_step']}, {ramp['ramp_scale']:.0%} of scored size ({ramp['ramp_reason']})"] if ramp else [])
    return targets, (f"weekend of {s.date()}: " + "; ".join(notes)) if notes else ""


def _fade_uncommitted(saved: Mapping[str, object], now: pd.Timestamp) -> bool:
    """A ramped weekend's entry that no cycle has committed: saved by fade_targets (it carries entry_scale) or sized by fix_fade, and not
    committed: True. Only a record from before the ramp's fields existed (no entry_scale, no flag) keeps the old lock."""
    return fade_ramped(now) and (saved.get("committed") is False or ("entry_scale" in saved and saved.get("committed") is not True))


def fade_entry_traded(rec: Mapping[str, object], legs: Mapping[str, float]) -> bool:
    """Whether a cycle committed a fade entry (legs: its signed weights): approved and "traded", no order-gate error, the orders and fills
    paired, no order in one of the fade's markets refused or unconfirmed (a venue skip is not a refusal), and at least one opening order
    (reduce_only False) on a leg's own side filled with a quantity the venue confirmed (finite, not zero). A sleeve's close or opposite add in
    a fade market proves nothing; a HALT, an excluded market, a gate fault or fills that all failed or skipped commit nothing."""
    legs = {c: w for c, w in dict(legs).items() if _finite_emergency_value(w) and w}
    orders, fills = rec.get("orders") or [], rec.get("fills") or []
    if not legs or not rec.get("approved") or rec.get("status") != "traded" or (rec.get("gate") or {}).get("error") or len(orders) != len(fills):
        return False
    mine = [(o, f) for o, f in zip(orders, fills) if isinstance(o, Mapping) and isinstance(f, Mapping) and o.get("coin") in legs]
    if any(not f.get("ok") and not is_venue_skip(f) for _, f in mine):
        return False
    return any(f.get("ok") and o.get("reduce_only") is False and _finite_emergency_value(o.get("side")) and o["side"] * legs[o["coin"]] > 0
               and _finite_emergency_value(f.get("filled_qty")) and f["filled_qty"] != 0 for o, f in mine)


def fade_stress_scale(legs: Dict[str, float], move: float = FADE_STRESS_MOVE, loss: float = FADE_STRESS_LOSS) -> float:
    """The scale at which a move against every leg at once costs at most loss of equity."""
    gross = sum(abs(w) for w in legs.values())
    return min(1.0, loss / (move * gross)) if gross > 0 else 1.0


def fade_ramped(now: pd.Timestamp) -> bool:
    """This weekend's fade is sized by the owner's ramp (from FADE_RAMP_START_SUNDAY)."""
    return weekend_of(now)[0] >= pd.Timestamp(FADE_RAMP_START_SUNDAY)


RampRec = Tuple[pd.Timestamp, Decimal, bool]                # (Sunday, net return on sleeve capital at scored size, traded)


def _ramp_records(records, before: Optional[pd.Timestamp] = None) -> List[RampRec]:
    """The forward weekends (Sunday on or after the ramp's start, and before `before`), in order. Raises on anything else: a Sunday not written
    YYYY-MM-DD, not a Sunday or given twice; a pnl that is not an exact finite number within +/-1 of at most 28 significant digits (bool, NaN,
    Inf, text; checked with copy_abs, which never rounds); a traded flag that is not a bool (it defaults to True); a weekend not traded with a
    pnl other than 0."""
    if not isinstance(records, (list, tuple)):
        raise ValueError("the weekend record is not a list")
    out: Dict[pd.Timestamp, Tuple[Decimal, bool]] = {}
    for r in records:
        day, v, traded = r["sunday"], r["pnl"], r.get("traded", True)
        if not isinstance(day, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) or pd.Timestamp(day).dayofweek != 6 or pd.Timestamp(day) in out:
            raise ValueError(f"sunday {day!r} is not one Sunday written YYYY-MM-DD")
        if isinstance(v, bool) or not isinstance(v, (int, float, str, Decimal)):
            raise ValueError(f"pnl {v!r} is not a number")
        d = v if isinstance(v, Decimal) else Decimal(str(v))   # str of a float is its shortest form, so -0.02 is Decimal("-0.02") exactly
        if (not d.is_finite() or d.copy_abs() > 1 or len(d.as_tuple().digits) > 28 or not isinstance(traded, bool)
                or (not traded and d != 0)):
            raise ValueError(f"pnl {v!r} (traded {traded!r}) is not a weekend's return")
        out[pd.Timestamp(day)] = (d, traded)
    start = pd.Timestamp(FADE_RAMP_START_SUNDAY)
    return sorted((s, v, t) for s, (v, t) in out.items() if s >= start and (before is None or s < before))


def _ramp_stats(recs: List[RampRec]) -> Tuple[Decimal, Decimal, Decimal, Decimal]:
    """(Sharpe, total, max drawdown, drawdown now) on xyz_shadow's basis: each weekend's return on its day and every other day of the span at
    zero, Sharpe = mean / sd (ddof 1) * sqrt(365); total and drawdowns on the compounded record, from a peak of at least 1. 50 digits."""
    with localcontext() as ctx:
        ctx.prec = 50
        r = [v for _, v, _ in recs]
        n = (recs[-1][0] - recs[0][0]).days + 1
        mean = sum(r, Decimal(0)) / n
        ss = sum(((v - mean) ** 2 for v in r), Decimal(0)) + (n - len(r)) * mean ** 2
        sd = (ss / (n - 1)).sqrt() if n > 1 else Decimal(0)
        eq, peak, dd = Decimal(1), Decimal(1), Decimal(0)
        for v in r:
            eq *= 1 + v
            peak = max(peak, eq)
            dd = max(dd, 1 - eq / peak)
        return (mean / sd * Decimal(365).sqrt() if sd > 0 else Decimal(0)), eq - 1, dd, 1 - eq / peak


def _ramp_next(step: int, recs: List[RampRec]) -> Tuple[int, str]:
    """One move of the ramp after the latest weekend of recs, with `step` in force through it: a step down first, then a step up. A weekend
    that did not trade moves nothing. Counts, runs and the 12-weekend window are of traded weekends; the window keeps its calendar span."""
    if not recs or not recs[-1][2]:
        return step, "no forward weekend yet" if not recs else f"held at step {step}: the weekend of {recs[-1][0].date()} did not trade"
    with localcontext() as ctx:
        ctx.prec = 50
        t = [v for _, v, tr in recs if tr]
        dd_now = _ramp_stats(recs)[3]
        if (len(t) >= 2 and t[-1] < FADE_RAMP_BAD_WEEKEND_LIMIT and t[-2] < FADE_RAMP_BAD_WEEKEND_LIMIT) or dd_now > FADE_RAMP_MAX_DD:
            return max(0, step - 1), f"two traded weekends in a row below {FADE_RAMP_BAD_WEEKEND_LIMIT} or drawdown {dd_now:.4f} past {FADE_RAMP_MAX_DD}: down one step"
        if step == 1 and len(t) >= FADE_RAMP_STEP2_MIN_WEEKENDS and sum(t, Decimal(0)) > 0 and min(t) >= FADE_RAMP_BAD_WEEKEND_LIMIT:
            return 2, f"{len(t)} traded weekends, net {sum(t, Decimal(0))}, worst {min(t)}: up to step 2"
        if step >= 2:                                       # promoted to 3 and held at 3 on the same latest 12 traded weekends, never the lifetime
            ok, sharpe, total, dd = len(t) >= FADE_RAMP_STEP3_MIN_WEEKENDS, Decimal(0), Decimal(0), Decimal(1)
            if ok:
                first = [i for i, r in enumerate(recs) if r[2]][-FADE_RAMP_STEP3_MIN_WEEKENDS]
                sharpe, total, dd, _ = _ramp_stats(recs[first:])
                ok = sharpe > FADE_RAMP_MIN_SHARPE and total > 0 and dd < FADE_RAMP_MAX_DD
            if ok != (step == 3):
                return (3 if ok else 2), (f"last {FADE_RAMP_STEP3_MIN_WEEKENDS} traded weekends: Sharpe {sharpe:.3f}, total {total:.4f}, drawdown "
                                          f"{dd:.4f}: {'up to step 3' if ok else 'back to step 2'}")
    return step, f"held at step {step} after {len(t)} traded forward weekend(s)"


def evaluate_fade_ramp_step(current_step: int, history_records) -> Tuple[int, str]:
    """The owner's ramp after the latest forward weekend in history_records, with current_step in force through it. Pure and deterministic.
    A step outside 0-3, or any malformed, missing, NaN or Inf record, is step 0: a bad input never reads as a larger step."""
    if isinstance(current_step, bool) or not isinstance(current_step, int) or not 0 <= current_step < len(FADE_RAMP_STEPS):
        return 0, f"step {current_step!r} is not a ramp step: step 0"
    try:
        recs = _ramp_records(history_records)
    except Exception as e:                                  # fail closed, whatever the record holds
        return 0, f"weekend record unreadable ({type(e).__name__}: {str(e)[:80]}): step 0"
    return _ramp_next(current_step, recs)


def fade_ramp_multiplier(step) -> Decimal:
    """The exact share of the fade's scored size at a ramp step. Anything not a step 0-3 (bool, float, NaN, text, out of range) is step 0's."""
    if isinstance(step, bool) or not isinstance(step, int) or not 0 <= step < len(FADE_RAMP_STEPS_DEC):
        return FADE_RAMP_STEPS_DEC[0]
    return FADE_RAMP_STEPS_DEC[step]


def fade_ramp_cap(value) -> int:
    """The owner's fade_ramp_step (mainnet config.json, set by hand): the highest step the ramp may run at, never a step it has not earned.
    Absent (None): the record alone decides, up to 3. Anything else not an int 0-3 (bool, float, NaN, text) holds it at 0: a bad setting
    never reads as a larger fade."""
    top = len(FADE_RAMP_STEPS) - 1
    if value is None:
        return top
    return value if not isinstance(value, bool) and isinstance(value, int) and 0 <= value <= top else 0


def fade_forward_record(d: Mapping[str, object], before: pd.Timestamp) -> List[dict]:
    """The fade's forward weekends before `before`, at scored size, from the bar store: fade_forward.run_book(d, fade_forward.weekend,
    FADE_RAMP_START_SUNDAY) rebuilt from hl_xyz alone (fade_forward imports research modules the live graph must not); one that traded nothing
    (complete bars, no leg) is a 0 with traded False. tests/test_weekend_fade_ramp.py holds this equal to fade_forward's own. Every weekend
    before `before` is final by then, so where fade_forward would wait (a stamp missing from the builder markets' bars, Friday's figures
    missing, their newest bar short of STOP_CONFIRM_H past the exit, or a liquid market with bars either side of a stamp but none at it) this
    raises, as it does for a builder-market file the loader could not read or a store with no builder market: the ramp is then step 0, and a
    losing weekend is never dropped from the record. Completeness is read on the xyz: markets' own rows, never on another dex's (io:, para:)."""
    H4 = d["H4"]
    C = H4[[c for c in H4.columns if str(c).startswith("xyz:")]]
    weekends = pd.date_range(FADE_RAMP_START_SUNDAY, before - pd.Timedelta(days=1), freq="W-SUN")
    if not len(weekends):
        return []
    torn = sorted(str(p) for p in (d.get("unreadable") or []) if Path(str(p)).name.startswith("xyz_"))
    if torn or not C.shape[1]:
        raise ValueError(f"builder-market bars unreadable ({', '.join(torn[:3])})" if torn else "no builder market in the bar store")
    ci = C.dropna(how="all").index                          # the builder markets' own bars
    med = x.median_usd(d["Q"])
    vol, slip, fee, out = np.log(d["P"]).diff().rolling(30, min_periods=10).std(), x.slip_bp(med), x.fee_bp(d["growth"], C.columns), []
    for s in weekends:
        ref, info, exit_, fri = s - 28 * x.HOUR, s + 16 * x.HOUR, s + 24 * x.HOUR, s - pd.Timedelta(days=2)   # in at info, as fade_forward.stamps
        if not (all(t in ci for t in (ref, info, exit_)) and fri in med.index and len(ci) and ci.max() >= exit_ + x.STOP_CONFIRM_H * x.HOUR):
            raise ValueError(f"the weekend of {s.date()} is not complete in the bar store")
        liquid = med.loc[fri].reindex(C.columns).ge(x.MIN_USD) & vol.loc[fri].reindex(C.columns).gt(0)
        holes = [c for t in (ref, info, exit_) for c in C.columns[(C.loc[t].isna() & C[C.index < t].notna().any() & C[C.index > t].notna().any()
                                                                   & liquid).to_numpy()]]
        if holes:
            raise ValueError(f"the weekend of {s.date()} has no bar for {', '.join(sorted(set(holes))[:5])} at a stamp")
        got = x.fade_event(C, d["H"], med, vol, slip, fee, ref, info, info, exit_, fri, delist_exit=True, live=d.get("live"))
        out.append({"sunday": str(s.date()), "pnl": float(got[0]) if got is not None else 0.0, "traded": got is not None})
    return out


def _no_json_constant(name: str):
    raise ValueError(f"{name} is not a weekend's return")


def _no_duplicate_keys(pairs: List[Tuple[str, object]]) -> dict:
    """json's object hook: a key given twice ({"max_step": 0, "max_step": 3}) is not read as the last one; the record is unreadable."""
    out: dict = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"{k!r} given twice")
        out[k] = v
    return out


def fade_ramp_scale(state: Path, now: pd.Timestamp, forward: Optional[Callable[[], list]] = None, owner_cap=None) -> Tuple[int, float, str]:
    """(step, share of scored size, why) for this weekend's entry. Before FADE_RAMP_START_SUNDAY: step 0. The record is fade_ramp_state.json
    where it exists (read as it stands with exact decimals, never from its .bak, and it must hold a "weekends" list), else the forward record
    `forward` gives (fade_forward_record at entry); with neither, step 1, the owner's start. Only weekends before this one count, replayed from
    step 1 one weekend at a time, max_step holding the step at every move. Anything unreadable, malformed, NaN or Inf is step 0, as is a
    record that is gone while its .bak is not (history existed): never a larger step. owner_cap: config fade_ramp_step (fade_ramp_cap), a
    second hold on max_step's terms: it only ever lowers the step."""
    s = weekend_of(now)[0]
    if s < pd.Timestamp(FADE_RAMP_START_SUNDAY):
        return 0, FADE_RAMP_STEPS[0], f"before the ramp's first Sunday {FADE_RAMP_START_SUNDAY}: step 0"
    p, top = Path(state) / FADE_RAMP, len(FADE_RAMP_STEPS) - 1
    try:
        if p.exists():
            d = json.loads(p.read_text(encoding="utf-8"), parse_float=Decimal, parse_constant=_no_json_constant, object_pairs_hook=_no_duplicate_keys)
            if not isinstance(d, dict) or not isinstance(d.get("weekends"), list):
                raise ValueError("no weekends list")
            cap, weekends, src = d.get("max_step", top), d["weekends"], FADE_RAMP
        elif p.with_name(p.name + ".bak").exists():
            raise ValueError("the record is gone but its .bak is not")
        else:
            cap, weekends, src = top, (forward() if forward is not None else []), "forward record"
        if isinstance(cap, bool) or not isinstance(cap, int) or not 0 <= cap <= top:
            raise ValueError(f"max_step {cap!r} is not a ramp step")
        cap = min(cap, fade_ramp_cap(owner_cap))
        recs = _ramp_records(weekends, before=s)
        step = min(FADE_RAMP_DEFAULT_STEP, cap)
        why = f"no forward weekend yet: step {step}, the owner's start"
        for i in range(len(recs)):
            step, why = _ramp_next(step, recs[:i + 1])
            step = min(step, cap)                           # a demotion counts from the step actually run, never from one max_step held off
    except Exception as e:                                  # fail closed to step 0
        return 0, FADE_RAMP_STEPS[0], f"ramp record unreadable ({type(e).__name__}: {str(e)[:80]}): step 0"
    return step, FADE_RAMP_STEPS[step], f"{src}: {why}" + (f" (max_step {cap})" if cap < top else "")


def fade_sized(state: Path, now: pd.Timestamp) -> bool:
    """This weekend's fade has had its size set at entry, so nothing may resize it until the exit. A ramped entry is locked only once a cycle
    has committed it (commit_fade); until then the net caps bind it again."""
    s, _, hold = weekend_of(now)
    saved = hx._load(Path(state) / "fade_legs.json")
    return bool(hold and saved.get("sunday") == str(s.date()) and saved.get("sized") and not _fade_uncommitted(saved, now))


def fix_fade(state: Path, now: pd.Timestamp, fade: Dict[str, float]) -> None:
    """Writes the fade's entry size, after the net caps and the margin fit, as the size held to the exit. A ramped entry is not yet committed."""
    p = Path(state) / "fade_legs.json"
    saved = hx._load(p)
    if saved.get("sunday") == str(weekend_of(now)[0].date()):
        saved["targets"] = {c: round(w, 5) for c, w in fade.items() if round(w, 5)}
        saved["sized"] = True
        if "entry_scale" in saved:
            saved["committed"] = False
        hx._save(p, saved)


def commit_fade(state: Path, now: pd.Timestamp) -> None:
    """After a cycle that was approved and traded with this entry's size: the size is locked to the exit."""
    p = Path(state) / "fade_legs.json"
    saved = hx._load(p)
    if saved.get("sunday") == str(weekend_of(now)[0].date()) and saved.get("committed") is False:
        saved["committed"] = True
        hx._save(p, saved)


def limit_fade(state: Path, now: pd.Timestamp, venue, equity: float, want: Dict[str, float]) -> Dict[str, float]:
    """A limit pass's builder legs outside the added sleeves: this weekend's fixed fade where it is held, and any other builder position as it stands.
    An uncommitted ramped entry gives no legs: a sleeve's position in one of its markets is that sleeve's, not the fade's."""
    s, _, hold = weekend_of(now)
    saved = hx._load(Path(state) / "fade_legs.json")
    legs = saved.get("targets", {}) if hold and saved.get("sunday") == str(s.date()) and not _fade_uncommitted(saved, now) else {}
    mids, out = venue.mids(), {}
    for c, q in venue.account()[1].items():
        if not c.startswith("xyz:"):
            continue
        if c in legs:
            out[c] = float(legs[c])
        elif c not in want:
            out[c] = q * mids.get(c, 0.0) / equity
    return out


def _cap_scale(fixed: float, free: float, cap: float) -> float:
    """The largest k in [0, 1] with |fixed + k * free| <= cap; 0 when even that cannot reach it."""
    tot = fixed + free
    if abs(tot) <= cap + 1e-12 or free == 0:
        return 1.0
    return min(1.0, max(0.0, ((cap if tot > 0 else -cap) - fixed) / free))


def net_caps(extra: Dict[str, float], fade: Dict[str, float], fade_fixed: bool = False, caps: Tuple[float, float] = (NET_CRYPTO_CAP, NET_XYZ_CAP)) -> Tuple[Dict[str, float], Dict[str, float], Dict[str, float]]:
    """The added sleeves and the fade cut in proportion until their net crypto and net builder-market exposure are each within the cap of equity.
    A fade whose size is fixed for the weekend is counted but not cut; the sleeves take the whole cut then."""
    e, f, k = dict(extra), dict(fade), {}
    for name, cap, inside in (("crypto", caps[0], lambda c: not c.startswith("xyz:")), ("xyz", caps[1], lambda c: c.startswith("xyz:"))):
        fz = sum(w for c, w in fade.items() if inside(c))
        free = sum(w for c, w in extra.items() if inside(c)) + (0.0 if fade_fixed else fz)
        k[name] = _cap_scale(fz if fade_fixed else 0.0, free, cap)
        for c in extra:
            if inside(c):
                e[c] = extra[c] * k[name]
        for c in fade:
            if inside(c) and not fade_fixed:
                f[c] = fade[c] * k[name]
    return e, f, k


def _finite_emergency_value(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, Real):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def paying(w: Optional[float], rate: Optional[float]) -> bool:
    """A position of this sign pays funding at the emergency rate or more. A long pays a positive rate, and a short pays a negative one."""
    if not _finite_emergency_value(w) or not _finite_emergency_value(rate) or w == 0:
        return False
    return bool(rate >= EMERGENCY_RATE if w > 0 else rate <= -EMERGENCY_RATE)


def _warn_bad_emergency_rates(legs: Iterable[str], rates: Mapping[str, float], notes: Optional[List[str]]) -> None:
    bad = sorted(c for c in legs if not _finite_emergency_value(rates.get(c)))
    if bad:
        note = f"weekend funding emergency: missing or invalid rates for {', '.join(bad)}"
        logging.getLogger(__name__).warning(note)
        if notes is not None:
            notes.append(note)


def emergency_legs(state: Path, venue, held: set, rates: Dict[str, float], *, notes: Optional[List[str]] = None) -> List[str]:
    """For a limit pass given rates (the fast watch reads them): held weekend legs paying at the emergency rate, dropped from this weekend's
    saved legs as emergency_exits drops them, so the hourly pass does not open them again."""
    pos = venue.account()[1]
    legs = sorted(c for c in held if pos.get(c))
    _warn_bad_emergency_rates(legs, rates, notes)
    hot = [c for c in legs if paying(pos[c], rates.get(c))]
    p = Path(state) / "fade_legs.json"
    saved = hx._load(p)
    if hot and saved.get("targets"):
        saved["targets"] = {c: w for c, w in saved["targets"].items() if c not in hot}
        hx._save(p, saved)
    return hot


def emergency_exits(state: Path, fade: Dict[str, float], rates: Dict[str, float], *, notes: Optional[List[str]] = None) -> Tuple[Dict[str, float], list]:
    """A weekend leg paying funding at the emergency rate is dropped for the rest of the weekend. A position long pays a positive rate, and a short pays a negative one."""
    _warn_bad_emergency_rates((c for c, w in fade.items() if w), rates, notes)
    out = [c for c, w in fade.items() if paying(w, rates.get(c))]
    if not out:
        return fade, []
    kept = {c: w for c, w in fade.items() if c not in out}
    p = Path(state) / "fade_legs.json"
    saved = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    if saved:
        saved["targets"] = kept
        hx._save(p, saved)
    return kept, out


def funding_stop_update(state: Path, now: pd.Timestamp, pos: Dict[str, float], rates: Optional[Dict[str, float]], skip: set = frozenset(),
                        rate: Optional[float] = None) -> Tuple[Dict[str, dict], List[str]]:
    """Records this hour's funding print against each held perp leg and applies the funding stop. Returns (every stopped coin, those newly stopped).
    pos: what the venue holds (its sign is the side). skip: legs that keep their own rule (this weekend's fade). The HYPE hedge is never stopped.
    An hour's print is the latest rate read in it; the fast watch and the hourly pass both record, so two reads in one hour are one print.
    rates are mainnet's, a share an hour. None (a failed read) changes nothing."""
    p = Path(state) / FUNDING_STOP
    s = hx._load(p)
    stopped: Dict[str, dict] = dict(s.get("stopped") or {})
    if rates is None:
        return stopped, []
    from . import oms_switches as sw
    if rate is None and sw.FUNDING_STOP_BY_LEVERAGE:        # the fast watch: the threshold the last hourly pass set from its carry lever
        try:
            kept = float(s.get("rate"))
            rate = kept if math.isfinite(kept) and 0 < kept <= FUNDING_STOP_RATE else None
        except (TypeError, ValueError):
            rate = None
    t = FUNDING_STOP_RATE if rate is None else rate
    release = FUNDING_STOP_RELEASE if rate is None else rate / 2
    hour = now.floor("h")
    prints: Dict[str, dict] = {}
    new: List[str] = []
    for c, q in sorted(pos.items()):
        if c == hx.HEDGE_COIN or c in skip or c in stopped or not q or c not in rates:
            continue
        side = 1 if q > 0 else -1
        old = (s.get("prints") or {}).get(c) or {}
        hrs = {h: v for h, v in (old.get("hours") or {}).items() if pd.Timestamp(h) >= hour - pd.Timedelta(hours=FUNDING_STOP_PRINTS)} if old.get("side") == side else {}
        hrs[hour.isoformat()] = side * float(rates[c])
        prints[c] = {"side": side, "hours": hrs}
        recent = [hrs.get((hour - pd.Timedelta(hours=k)).isoformat()) for k in range(FUNDING_STOP_PRINTS)]
        if all(v is not None and v >= t for v in recent):
            stopped[c] = {"side": side, "since": now.isoformat(), "rate": float(rates[c]), "calm_since": None}
            new.append(c)
            prints.pop(c)
    for c, st in list(stopped.items()):
        if c in new or c not in rates:
            continue
        against = int(st["side"]) * float(rates[c])
        if against >= release:
            st["calm_since"] = None
        elif not st.get("calm_since"):
            st["calm_since"] = now.isoformat()
        elif now - pd.Timestamp(st["calm_since"]) >= pd.Timedelta(hours=FUNDING_STOP_RELEASE_H):
            stopped.pop(c)
            s.setdefault("released", []).append({"coin": c, "at": now.isoformat(), "since": st.get("since")})
        st["last_rate"] = float(rates[c])
    p.parent.mkdir(parents=True, exist_ok=True)
    hx._save(p, {"ran": now.isoformat(), "rate": t, "release": release, "stopped": stopped, "prints": prints, "released": (s.get("released") or [])[-20:]})
    return stopped, new


def funding_stop_rate(carry_mult: Optional[float]) -> Optional[float]:
    """The funding stop's threshold for a book whose carry runs at carry_mult (oms_switches.FUNDING_STOP_BY_LEVERAGE): FUNDING_STOP_RATE over
    the multiplier, never above it. None (the rule's own FUNDING_STOP_RATE) when the switch is off or the multiplier is unknown."""
    from . import oms_switches as sw
    if not sw.FUNDING_STOP_BY_LEVERAGE or carry_mult is None:
        return None
    try:
        k = float(carry_mult)
    except (TypeError, ValueError):
        return None
    return FUNDING_STOP_RATE / k if math.isfinite(k) and k > 1.0 else FUNDING_STOP_RATE


def funding_stopped(state: Path) -> Dict[str, dict]:
    return hx._load(Path(state) / FUNDING_STOP).get("stopped") or {}


def stop_note(c: str, st: dict) -> str:
    return f"{FUNDING_STOP_PREFIX}: {c} at {float(st.get('rate', 0.0)) * 100:.2f} %/h"


def drop_stopped(legs: Dict[str, float], stopped) -> Dict[str, float]:
    """Wanted weights with each funding-stopped coin at 0. The HYPE hedge is never stopped."""
    return {c: (0.0 if c in stopped and c != hx.HEDGE_COIN else w) for c, w in legs.items()}


def stack_targets(t: dict, fade: Dict[str, float], extra: Optional[Dict[str, float]] = None) -> dict:
    """hl_core's file holds half of capital in the carry book and a third in the hedge. Here each gets the whole of it, and the fade comes on top, with any added sleeves."""
    perps = {c: 2.0 * float(w) for c, w in t["binance_sleeve_perps"].items()}
    for c, w in list(fade.items()) + list((extra or {}).items()):
        perps[c] = perps.get(c, 0.0) + w
    hedge = HYPE_UNITS if float(t["hype_sleeve"]["spot_HYPE"]) > 0 else 0.0
    return {"as_of": t["as_of"], "binance_sleeve_perps": perps, "hype_sleeve": {"spot_HYPE": hedge, "perp_HYPE": -hedge}}


def _center_book_key_ok(key) -> bool:
    """A symbol or sleeve key: a non-empty str with no stray leading or trailing whitespace."""
    return isinstance(key, str) and bool(key) and key == key.strip()


def _center_book_weights(weights: Mapping, field: str) -> Dict[str, Decimal]:
    if not isinstance(weights, Mapping) or not all(_center_book_key_ok(key) for key in weights):
        raise ValueError(f"invalid Center Book {field} mapping")
    out = {}
    for key, value in sorted(weights.items()):
        weight = hx._to_finite_decimal(value)
        if weight is None:
            raise ValueError(f"invalid Center Book {field} for {key}")
        out[key] = weight if weight else Decimal(0)
    return out


def net_sleeve_deltas_center_book(sleeve_deltas_by_symbol: Mapping[str, Mapping[str, Decimal]], *,
                                 halt_active: bool = False, flatten_active: bool = False,
                                 reduce_only_symbols: Optional[Iterable[str]] = None,
                                 current_positions: Optional[Mapping[str, Decimal]] = None) -> dict:
    """Compute the conserved sleeve net and the routable delta separately.

    Gross, crossed, and fee savings describe the proposed cross. On a protected
    symbol, only deltas against the held position can route, capped at flat.
    A protected symbol needs a position snapshot before its target can be built.
    All position and delta inputs use the same units.
    """
    if not isinstance(sleeve_deltas_by_symbol, Mapping) or not all(_center_book_key_ok(coin) for coin in sleeve_deltas_by_symbol):
        raise ValueError("invalid Center Book symbol mapping")
    if isinstance(reduce_only_symbols, (str, bytes, bytearray, Mapping)) or (
            reduce_only_symbols is not None and not isinstance(reduce_only_symbols, Iterable)):
        raise ValueError("reduce_only_symbols must be a collection of symbols")
    try:
        reduce_only = set(reduce_only_symbols) if reduce_only_symbols is not None else set()
    except TypeError:
        raise ValueError("invalid Center Book reduce-only symbol") from None
    if not all(_center_book_key_ok(coin) for coin in reduce_only):
        raise ValueError("invalid Center Book reduce-only symbol")
    positions = {} if current_positions is None else _center_book_weights(current_positions, "positions")
    book = {}
    for coin, raw in sorted(sleeve_deltas_by_symbol.items()):
        sleeves = _center_book_weights(raw, f"{coin} sleeve deltas")
        position = positions.get(coin, Decimal(0))
        values = [position, *sleeves.values()]
        # Cover the entire exponent span, summation carry, and the division by two.
        low = min(0, *(value.as_tuple().exponent for value in values))
        high = max(0, *(value.adjusted() for value in values))
        precision = max(28, high - low + len(str(len(values))) + 4)
        if precision > 1024:
            raise ValueError(f"out-of-range Center Book precision for {coin}")

        priority = halt_active or flatten_active or coin in reduce_only
        with localcontext(Context(prec=precision)):
            gross = sum((value.copy_abs() for value in sleeves.values()), Decimal(0))
            net = sum(sleeves.values(), Decimal(0))
            saved = gross - net.copy_abs()
            crossed = saved / 2
            fee_reduction = saved * 100 / gross if gross else Decimal(0)
            routed = net
            if priority:
                if current_positions is None:
                    routed = None
                elif position > 0:
                    routed = max(-position, sum((d for d in sleeves.values() if d < 0), Decimal(0)))
                elif position < 0:
                    routed = min(-position, sum((d for d in sleeves.values() if d > 0), Decimal(0)))
                else:
                    routed = Decimal(0)
            book[coin] = {
                "sleeve_deltas": sleeves,
                "gross_abs_delta": gross,
                "net_external_delta": net,
                "internal_crossed_abs": crossed,
                "external_fee_reduction_pct": fee_reduction,
                "risk_reduction_priority": priority,
                "netting_refused": priority and (routed != net or crossed != 0),
                "external_order_delta": routed,
                "external_target": position + routed if current_positions is not None else None,
            }
    return book


def center_book_targets(sleeve_deltas_by_symbol: Mapping[str, Mapping[str, Decimal]],
                        current_positions: Mapping[str, Decimal], *,
                        halt_active: bool = False, flatten_active: bool = False,
                        reduce_only_symbols: Optional[Iterable[str]] = None) -> dict:
    """Opt-in target builder for already risk-sized sleeve weight deltas.

    Positions absent from the deltas retain their current weight. The returned
    targets can be passed through the stack's normal execution limits.
    """
    positions = _center_book_weights(current_positions, "positions")
    book = net_sleeve_deltas_center_book(sleeve_deltas_by_symbol, halt_active=halt_active, flatten_active=flatten_active,
                                        reduce_only_symbols=reduce_only_symbols, current_positions=positions)
    targets = {**positions, **{coin: row["external_target"] for coin, row in book.items()}}
    return {"external_targets": dict(sorted(targets.items())), "center_book": book}


def margin_modes(path: Path = MODES, now: Optional[pd.Timestamp] = None, post: Callable = requests.post) -> Dict[str, dict]:
    """Each market's margin mode, top leverage and whether it is delisted, from the venue once a day. A failed read keeps the last one."""
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    old = hx._load(path)
    if old.get("ran") and (now - pd.Timestamp(old["ran"])) < pd.Timedelta(hours=MODES_STALE_H):
        return old.get("markets", {})
    try:
        out: Dict[str, dict] = {}
        for body in ({"type": "meta"}, {"type": "meta", "dex": "xyz"}):
            r = post(hx.HL_MAINNET_INFO, json=body, timeout=15)
            r.raise_for_status()
            for u in r.json()["universe"]:
                out[u["name"]] = {"mode": u.get("marginMode") or "cross", "lev": int(u.get("maxLeverage") or 1), "delisted": bool(u.get("isDelisted"))}
    except (requests.RequestException, ValueError, KeyError):
        return old.get("markets", {})
    try:                                                    # a day's cache: a full disk must not stop the pass (R-016)
        hx._save(path, {"ran": now.isoformat(), "markets": out})
    except OSError:
        pass
    return out


RATES = Path("state/hl_core_exec/usdc_rates.json")


def usdc_rates(path: Path = RATES, now: Optional[pd.Timestamp] = None, post: Callable = requests.post) -> Dict[str, float]:
    """The venue's USDC supply and borrow rates a year, once a day. Under portfolio margin idle USDC is lent at the supply rate. A failed read keeps the last one."""
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    old = hx._load(path)
    if old.get("ran") and (now - pd.Timestamp(old["ran"])) < pd.Timedelta(hours=MODES_STALE_H):
        return {k: old[k] for k in ("supply", "borrow") if k in old}
    try:
        r = post(hx.HL_MAINNET_INFO, json={"type": "borrowLendReserveState", "token": 0}, timeout=15)
        r.raise_for_status()
        j = r.json()
        out = {"supply": float(j["supplyYearlyRate"]), "borrow": float(j["borrowYearlyRate"])}
    except (requests.RequestException, ValueError, KeyError):
        return {k: old[k] for k in ("supply", "borrow") if k in old}
    hx._save(path, {"ran": now.isoformat(), **out})
    return out


def idle_cash(targets: dict, modes: Optional[Dict[str, dict]] = None) -> float:
    """Equity left as USDC after the HYPE spot and the isolated legs' cash. Negative is borrowed. Cross margin is left in it, as the venue says idle USDC under
    portfolio margin is lent while it backs positions; whether margin in use also earns is not confirmed."""
    return 1.0 - float(targets["hype_sleeve"]["spot_HYPE"]) - isolated_cash(targets, modes)


def isolated(coin: str, modes: Optional[Dict[str, dict]]) -> bool:
    """A market taking isolated margin only. A builder market the venue has not described counts as one, which is the safer guess."""
    m = (modes or {}).get(coin)
    return m["mode"] in ISOLATED if m else coin.startswith("xyz:")


def isolated_cash(targets: dict, modes: Optional[Dict[str, dict]] = None) -> float:
    """Cash, as a share of equity, that isolated legs lock up at ISO_LEV. Nothing else can use it."""
    return sum(abs(w) for c, w in targets["binance_sleeve_perps"].items() if isolated(c, modes)) / ISO_LEV


def perp_lev(coin: str, modes: Optional[Dict[str, dict]] = None) -> float:
    """PERP_LEV, or the market's own top leverage where the venue allows less (lane H M2). Used only by margin_use(coin_lev=True), a
    figure shown beside the decision's (last_run margin_use_coinlev): fitting and the hourly watch on it wait for the owner's go."""
    try:
        top = float(((modes or {}).get(coin) or {}).get("lev") or 0.0)
    except (TypeError, ValueError):
        top = 0.0
    return min(PERP_LEV, top) if top >= 1.0 else PERP_LEV


def margin_use(targets: dict, modes: Optional[Dict[str, dict]] = None, coin_lev: bool = False) -> float:
    """Margin the book needs over what its HYPE could back, at assumed leverage. Above 1 it would not fit. Isolated legs cannot rest on the HYPE, so their cash
    has to be borrowed against it, and they count in full at ISO_LEV. The venue's real answer needs an account.
    coin_lev: each cross leg at perp_lev instead of PERP_LEV, for the diagnostic only (pending the owner's go; never the fit or the watch)."""
    perps = targets["binance_sleeve_perps"]
    hedge = float(targets["hype_sleeve"]["spot_HYPE"])
    lev = (lambda c: perp_lev(c, modes)) if coin_lev else (lambda c: PERP_LEV)
    need = sum(abs(w) / lev(c) for c, w in perps.items() if not isolated(c, modes)) + isolated_cash(targets, modes) + hedge / HYPE_LEV
    room = hedge * HYPE_LTV
    return need / room if room > 0 else (float("inf") if need > 0 else 0.0)


MARGIN_CAP = 0.90             # the share of what the HYPE can back that a stack may use. The model is not an account, so a tenth is kept spare
# stack_max's fit at rest. At 0.86 it reached 0.98-1.14 when HYPE fell 40-50 % (reports/stress_238.md finding 4); MARGIN_CAP stays the hard line the hourly watch enforces.
MARGIN_TARGET = 0.80          # owner, 2026-11-09: 0.70 left the added sleeves at 2-36 %. The hourly watch still cuts back to 0.85 past MARGIN_CAP 0.90
MARGIN_REFIT_ROOM = 0.05      # a book the watch cuts goes at least this far under the cap, so fees and drift do not trip it again the next hour


def held_margin_use(venue, spot, px: float, modes: Optional[Dict[str, dict]] = None) -> float:
    """margin_use of the book as held now, at this hour's prices. The room moves with the HYPE spot's value; the sleeves and isolated cash do not."""
    if not px or spot.holding() <= 0:
        return 0.0
    eq = hx._equity(venue, spot, px)
    if eq <= 0:
        return 0.0                                          # the halt deals with this
    mids = venue.mids()
    hedge = spot.holding() * px / eq
    perps = {c: q * mids.get(c, 0.0) / eq for c, q in venue.account()[1].items()}
    perps[hx.HEDGE_COIN] = perps.get(hx.HEDGE_COIN, 0.0) + hedge        # the hedge's short counts at HYPE_LEV, not as a sleeve leg
    return margin_use({"binance_sleeve_perps": {c: w for c, w in perps.items() if abs(w) > 1e-12}, "hype_sleeve": {"spot_HYPE": hedge}}, modes)


def fit_margin(base: dict, fade: Dict[str, float], extra: Dict[str, float], modes: Optional[Dict[str, dict]] = None, cap: float = MARGIN_CAP,
               start: Optional[Dict[str, float]] = None, fixed: tuple = (), hedge_held: Optional[float] = None,
               order: Tuple[str, ...] = ("fade", "extra", "carry"), floors: Optional[Dict[str, float]] = None) -> Tuple[dict, Dict[str, float]]:
    """Targets that fit within cap of what the book's HYPE can back, and the scale kept on each part. Cut in order of the evidence behind each part:
    the weekend fade first, then the added sleeves, then the carry. The hedge is never cut, as it is what backs the rest. Margin use rises with each
    scale, so each is found by bisection. With no hedge the book rests on cash, which this model does not cover, so nothing is cut.
    start: scales to begin from, which are only ever cut further. fixed: parts that may not be cut, such as a weekend fade already sized at entry.
    hedge_held: the HYPE spot as a share of equity now, when it is less than the target's: the fit is measured on it, as buying back after a fall needs cash.
    order: which part is cut first. stack_max cuts its added sleeves before the fade, which is already stress-sized to 4 % at a 15 % move.
    floors: the lowest scale a part's FIRST place in order may cut it to; a later place in order may cut it further. stack_dyn puts the carry
    first with a floor of 1/its multiplier, so a levered carry gives up its extra lever before any other sleeve loses anything (section 77)."""
    k = {"fade": 1.0, "extra": 1.0, "carry": 1.0, **(start or {})}

    def build(kk):
        t = stack_targets({**base, "binance_sleeve_perps": {c: w * kk["carry"] for c, w in base["binance_sleeve_perps"].items()}},
                          {c: w * kk["fade"] for c, w in fade.items()}, {c: w * kk["extra"] for c, w in extra.items()})
        h = float(t["hype_sleeve"]["spot_HYPE"])
        return t, margin_use(t if hedge_held is None else {**t, "hype_sleeve": {"spot_HYPE": min(h, max(hedge_held, 0.0))}}, modes)
    t, use = build(k)
    if use <= cap or float(t["hype_sleeve"]["spot_HYPE"]) <= 0:
        return t, k
    seen = set()
    for part in order:
        if part in fixed:
            continue
        floor = min(float((floors or {}).get(part, 0.0)), k[part]) if part not in seen else 0.0
        seen.add(part)
        if build({**k, part: floor})[1] > cap:
            k[part] = floor
            continue
        lo, hi = floor, k[part]
        for _ in range(30):
            mid = (lo + hi) / 2
            lo, hi = (mid, hi) if build({**k, part: mid})[1] <= cap else (lo, mid)
        k[part] = lo
        break
    return build(k)[0], k


def delisted_legs(targets: dict, modes: Optional[Dict[str, dict]]) -> list:
    return sorted(c for c, w in targets["binance_sleeve_perps"].items() if w and (modes or {}).get(c, {}).get("delisted"))


def max_extras(now: pd.Timestamp, sleeves=SLEEVES_MAX, macro: Path = MACRO, per: Optional[Dict[str, Dict[str, float]]] = None) -> Tuple[Dict[str, float], List[str]]:
    """The sleeves full_stack_max adds, summed per market. A sleeve whose file is missing or stale adds nothing that day, as in its score.
    per: if given, also filled with each sleeve's own legs by name (trend, ml, macro), for stack_max_1k. The sum returned is the same."""
    from ..perp_book import INVERTED, PROXY
    out: Dict[str, float] = {}
    notes: List[str] = []

    def add(legs: Dict[str, float], name: str = "macro"):
        for c, w in legs.items():
            if c and w and abs(float(w)) < 10:                # a weight this large is a damaged file, not a position
                out[c] = out.get(c, 0.0) + float(w)
                if per is not None:
                    s = per.setdefault(name, {})
                    s[c] = s.get(c, 0.0) + float(w)
    for name, path in sleeves:
        try:
            t = hx.read_targets(path)
            age = hx.data_age_hours(t["as_of"], now)
        except (OSError, ValueError, KeyError) as e:
            notes.append(f"{name}: no targets ({type(e).__name__}), adds nothing")
            continue
        if age > LIMITS_MAX.max_data_age_h:
            notes.append(f"{name}: targets {age:.0f} h old, adds nothing")
            continue
        add(t.get("perps", {}), name)
    m = hx._load(Path(macro))
    try:
        age = hx.data_age_hours(m["last_signal_day"], now)
        legs = {PROXY.get(e): (-1.0 if e in INVERTED else 1.0) * float(w) for e, w in m["targets"].items()}
    except (KeyError, ValueError, TypeError) as e:
        notes.append(f"macro: no targets ({type(e).__name__}), adds nothing")
    else:
        if age > MACRO_AGE_H:
            notes.append(f"macro: signal {age:.0f} h old, adds nothing")
        else:
            add(legs)
    return out, notes


MAX_CUT_ORDER = ("extra", "fade", "carry")     # stack_max: the stress-sized fade is kept, the added sleeves give way to it


def _max_all_extras(now: pd.Timestamp) -> Tuple[Dict[str, float], List[str]]:
    """stack_max's added sleeves: trend, ML and macro (cluster 138) plus the bayes_band trend book at STACK_BAND_WEIGHT (cluster 234), summed."""
    from ..fund.estate_shadow import bayes_band_extras
    a, na = max_extras(now)
    b, nb = bayes_band_extras(now, weight=STACK_BAND_WEIGHT)
    out = dict(a)
    for c, w in b.items():
        out[c] = out.get(c, 0.0) + w
    return out, na + nb


# stack_max_1k (docs/HL_EDGE.md section 69, registered 2026-11-13, operations): stack_max's rules with each sleeve concentrated onto the legs a
# $1,000 account can hold, so the testnet copy can track its targets. Paper twin at a fixed rule equity; the testnet copy at its own equity.
STATE_MAX_1K = Path("state/hl_core_exec/stack_max_1k")
STATE_ALL = Path("state/hl_core_exec/stack_all")      # HL_EDGE section 73: stack_max plus the two cluster-235 chassis rules, owner 2026-11-16
STATE_COMBO = Path("state/hl_core_exec/stack_combo")  # HL_EDGE section 80: half stack_best fixed, half stack_dyn governed, one book
STATE_DYN = Path("state/hl_core_exec/stack_dyn")      # HL_EDGE section 77: every sleeve, shares set by apex.live.dynamic each day
STATE_BEST = Path("state/hl_core_exec/stack_best")    # HL_EDGE section 76: stack_all plus the owner's three forward picks, owner 2026-11-16
RULE_EQUITY_1K = 1_000.0
KEEP_MIN_USD = 10.0            # Hyperliquid's minimum order value
KEEP_USD = 20.0                # each kept leg's size at the rule equity: twice the minimum, room for the net caps and the margin fit to cut it
ACCOUNT = "account"            # concentrate_equity for the testnet copy: the book's own equity each cycle
CONCENTRATE_EXEMPT = frozenset({hx.HEDGE_COIN})      # the hedge coin keeps its own handling (stack_testnet.PAPER_ON_TESTNET is the same set)


def concentrate(sleeve_targets: Mapping[str, Mapping[str, float]], equity: float, min_usd: float = KEEP_MIN_USD,
                keep_usd: float = KEEP_USD) -> Dict[str, Dict[str, float]]:
    """Within each sleeve separately: keep its largest legs by |weight| (ties by coin name), dropping the smallest one at a time until every kept
    leg, after the sleeve's gross is rescaled onto the kept legs, is at least keep_usd at equity. The sleeve's gross, each kept leg's sign and the
    kept legs' relative sizes are unchanged. A sleeve that cannot keep one leg at keep_usd is dropped ({}). The hedge coin, zero and non-finite
    weights are not counted: the hedge coin and non-finite weights pass through as they are, zeros are left out. Pure: nothing is read or saved."""
    if keep_usd < min_usd:
        raise ValueError(f"keep_usd {keep_usd} is under the venue minimum {min_usd}")
    out: Dict[str, Dict[str, float]] = {}
    for name, legs in sleeve_targets.items():
        fixed = {c: w for c, w in legs.items() if c in CONCENTRATE_EXEMPT or not math.isfinite(float(w))}
        live = sorted(((c, float(w)) for c, w in legs.items() if c not in fixed and float(w)), key=lambda cw: (-abs(cw[1]), cw[0]))
        gross = sum(abs(w) for _, w in live)
        kept: Dict[str, float] = {}
        if math.isfinite(equity) and equity > 0:
            for n in range(len(live), 0, -1):
                k = gross / sum(abs(w) for _, w in live[:n])
                if abs(live[n - 1][1]) * k * equity >= keep_usd * (1 - 1e-12):
                    kept = {c: w * k for c, w in live[:n]}
                    break
        out[name] = {c: (fixed[c] if c in fixed else kept[c]) for c in legs if c in fixed or c in kept}     # in the sleeve's own order
    return out


def concentrate_carry(base: dict, equity: float) -> dict:
    """The carry targets file concentrated as one sleeve, judged at the weight stack_targets gives it (twice the file's)."""
    kept = concentrate({"carry": {c: 2.0 * float(w) for c, w in base["binance_sleeve_perps"].items()}}, equity)["carry"]
    return {**base, "binance_sleeve_perps": {c: w / 2.0 for c, w in kept.items()}}


def _all_extras(now: pd.Timestamp) -> Tuple[Dict[str, float], List[str]]:
    """stack_all's added sleeves: stack_max's four (trend, ML, macro, bayes_band) plus chassis_robot_breakout and chassis_refined_gold, each at
    estate_shadow.CHASSIS_STACK_WEIGHT, summed per market (HL_EDGE section 73)."""
    from ..fund.estate_shadow import chassis_extras
    a, na = _max_all_extras(now)
    b, nb = chassis_extras(now)
    out = dict(a)
    for c, w in b.items():
        out[c] = out.get(c, 0.0) + w
    return out, na + nb


def _best_extras(now: pd.Timestamp) -> Tuple[Dict[str, float], List[str]]:
    """stack_best's added sleeves: stack_all's six, then the owner's picks from the estate's forward week, superatr_stop_1h, superatr_breadth
    and lab_bayesian_trend, each at estate_shadow.OWNER_PICK_WEIGHT, summed per market (HL_EDGE section 76). Each pick failed its own test:
    they are here on the owner's instruction, not on evidence."""
    from ..fund.estate_shadow import lab_family_extras, superatr_extras
    out, notes = _all_extras(now)
    out = dict(out)
    for fn in (superatr_extras, lab_family_extras):
        b, nb = fn(now)
        for c, w in b.items():
            out[c] = out.get(c, 0.0) + w
        notes = notes + nb
    return out, notes


def max_sleeves(now: pd.Timestamp) -> Tuple[Dict[str, Dict[str, float]], List[str]]:
    """stack_max's added sleeves one by one (trend, ml, macro, bayes_band), as _max_all_extras sums them."""
    from ..fund.estate_shadow import bayes_band_extras
    per: Dict[str, Dict[str, float]] = {}
    _, na = max_extras(now, per=per)
    b, nb = bayes_band_extras(now, weight=STACK_BAND_WEIGHT)
    if b:
        per["bayes_band"] = dict(b)
    return per, na + nb


def _max_1k_extras(now: pd.Timestamp, equity: float = RULE_EQUITY_1K) -> Tuple[Dict[str, float], List[str]]:
    """stack_max_1k's added sleeves: each of stack_max's concentrated at equity, then summed per market in the same order."""
    per, notes = max_sleeves(now)
    kept = concentrate(per, equity)
    out: Dict[str, float] = {}
    for legs in kept.values():
        for c, w in legs.items():
            out[c] = out.get(c, 0.0) + w
    counts = ", ".join(f"{n} {len(kept[n])}/{len(per[n])}" for n in per)
    gone = [n for n in per if per[n] and not kept[n]]
    notes = notes + [f"concentrated at ${equity:,.0f}: sleeves keep {counts}" + (f"; dropped {','.join(gone)}" if gone else "")]
    return out, notes


def build(state: Path, now: pd.Timestamp) -> Tuple[FundedPaperVenue, hx.PaperSpot]:
    return FundedPaperVenue(state, all_mids, hourly_rates, now), hx.PaperSpot(state)


def _rounded(x: float) -> Optional[float]:
    return round(x, 3) if math.isfinite(x) else None


EXIT_BAND = "exit_band.json"


def _book(venue) -> Optional[Tuple[Dict[str, float], Dict[str, float]]]:
    """(each held coin's size, unsigned; its mid) on the venue, or None when it cannot be read."""
    try:                                                    # the positions the watch just read where the venue keeps them: no extra
        held = getattr(venue, "_held", None)                # account read before a flatten's first close (MainnetVenue)
        m, pos = venue.mids(), (dict(held) if isinstance(held, dict) else venue.account()[1])
        return {c: abs(float(q)) for c, q in pos.items() if q}, {c: float(m[c]) for c in pos if m.get(c)}
    except Exception:                                       # requests and ccxt raise many types: no reading, no step
        return None


def exit_band(venue, state: Path, now: pd.Timestamp) -> Optional[str]:
    """The kill switch's exit band (oms_switches.EXIT_BAND): the slippage this flatten pass's closes may pay, set on the venue, or None when
    off or for a venue without the hook (only MainnetVenue has exit_slippage). From the flatten's first pass, each EXIT_BAND_WINDOW_S in which
    less than EXIT_BAND_FILL of what was held at the window's start was closed moves one step along EXIT_BAND_STEPS; it never steps back
    while the flatten lasts. What was closed is counted in size, valued at the window's starting prices, so a fall in price is never taken
    for closing. The record is EXIT_BAND in the book's folder, removed by the first pass that is not a flatten. A record that is there but
    cannot be used gives the widest step: never a narrower band than the flatten may already have reached."""
    from . import oms_switches as sw
    if not sw.EXIT_BAND or not hasattr(venue, "exit_slippage"):
        return None
    p = Path(state) / EXIT_BAND
    steps = tuple(sw.EXIT_BAND_STEPS)
    widest = len(steps) - 1
    try:
        rec = hx._load(p) if p.exists() else {}
    except Exception:                                       # torn with no readable .bak
        rec = None
    def dated(r) -> bool:
        try:
            return isinstance(r, dict) and isinstance(r.get("since"), str) and pd.Timestamp(r["since"]) is not pd.NaT
        except (TypeError, ValueError):
            return False
    if rec is None or (p.exists() and not dated(rec)):
        rec, step = {"since": now.isoformat(), "damaged": True}, widest
    elif not rec:                                           # the flatten's first pass: its clock starts now
        rec, step = {"since": now.isoformat()}, 0
    else:
        try:
            step = max(0, min(int(rec.get("step", 0)), widest))
        except (TypeError, ValueError):
            step = widest
    book = _book(venue)
    try:
        at, qty0, px0 = pd.Timestamp(rec["window_at"]), dict(rec["window_qty"]), dict(rec["window_px"])
        if at.tzinfo is not None:
            at = at.tz_convert(None)
        start = sum(float(q) * float(px0.get(c) or 0.0) for c, q in qty0.items())
    except (KeyError, TypeError, ValueError, AttributeError):   # no window yet, or one that cannot be read: a window starts now
        at, qty0, px0, start = now, None, None, None
    steps_done = rec.get("steps") if isinstance(rec.get("steps"), list) else []
    if qty0 is None and book is not None:
        qty0, px0 = book
    elif book is not None and (not start or now - at >= pd.Timedelta(seconds=sw.EXIT_BAND_WINDOW_S)):
        left = sum(q * float(px0.get(c) or 0.0) for c, q in book[0].items())
        if start and left > (1.0 - sw.EXIT_BAND_FILL) * start and step < widest:     # a window that started unpriced only restarts
            step += 1
            steps_done = steps_done + [{"at": now.isoformat(), "slippage": steps[step], "left": round(left, 2), "window_start": round(start, 2)}]
        at, (qty0, px0) = now, book
    hx._save(p, {**rec, "step": step, "steps": steps_done, "window_at": at.isoformat(), "window_qty": qty0, "window_px": px0, "ran": now.isoformat()})
    venue.exit_slippage = steps[step]
    return steps[step]


def flatten_now(venue, spot, state: Path, now: pd.Timestamp, trigger: str, px: float, limits: RiskLimits, max_dd: float, max_day: float,
                limits_only: bool = False) -> dict:
    """The watch found a tripped limit or an operator FLATTEN while the book holds positions: the flatten cycle, with nothing else built
    first. Getting out must not wait on a sleeve's file, the fade's prices or a funding read (review, 2026-11-18: an extras fault raised
    out of run() and the 25 % drawdown flatten never ran). The last run's other records stand; nothing here counts as a trade."""
    band_fault = None
    try:
        band = exit_band(venue, state, now)
    except Exception as e:                                  # the band's record must never stop a flatten: its widest step, named
        from . import oms_switches as sw
        band, band_fault = (sw.EXIT_BAND_STEPS[-1], f"{type(e).__name__}: {str(e)[:120]}") if hasattr(venue, "exit_slippage") else (None, None)
        if band is not None:
            venue.exit_slippage = band
    try:
        rec = hx.cycle(venue, spot, hx.flat_targets(now), state, now, tag="-limit" if limits_only else "", limits=limits, max_dd=max_dd, max_day=max_day,
                       max_order_frac=MAX_ORDER_FRAC)
    finally:
        if band is not None:
            venue.exit_slippage = None
    refresh_lock()
    rec["trigger"] = trigger
    if band is not None:
        rec.setdefault("notes", []).append(f"exit band: closes may pay up to {float(band):.1%} ({EXIT_BAND} in this book's folder)"
                                           + (f"; its record failed ({band_fault}), so the widest" if band_fault else ""))
    try:                                                    # R-016: the closes have gone; records that cannot be written (a full disk) are named
        st = hx._load(state / "risk.json")                  # in the result, and the next pass works the flatten out again from the account
        if px and not rec.get("failed") and rec["status"] == "flattened":
            st["hedge_ref"] = px
        hx._save(state / "risk.json", st)
        last = {k: v for k, v in hx._load(state / "last_run.json").items() if k not in ("unclosed", "flatten_left")}
        hx._save(state / "last_run.json", {**last, "ran": now.isoformat(), "status": rec["status"], "trigger": trigger, "hedge_gap": rec.get("hedge_gap"),
                                           "failed": rec.get("failed", 0), "notes": rec.get("notes", [])[-3:], "exits_due": {},      # flat: nothing is due
                                           **({"unclosed": rec["unclosed"], "flatten_left": rec.get("flatten_left")} if rec.get("unclosed") else {})})
    except OSError as e:
        rec.setdefault("notes", []).append(f"flatten records not written ({type(e).__name__}: {str(e)[:80]})")
    return rec


def _carry_kw(fn: Callable, equity: Callable[[], float], state: Path) -> dict:
    """The carry hook's current equity and book folder, for a hook that takes them (dynamic.carry_scale and combo_carry): the drawdown
    throttle then compares this pass's equity with the peak in the same book's risk.json. The equity is read (equity()) only when the
    hook's own book (its state default) is this pass's, and a failed read gives none: the throttle then reads the journal, as before,
    and the carry multiplier is kept. Other hooks are called as before."""
    try:
        ps = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return {}
    if "equity" not in ps or "book" not in ps:
        return {}
    own = ps["state"].default if "state" in ps else inspect.Parameter.empty
    same = own not in (inspect.Parameter.empty, None) and os.path.normcase(os.path.abspath(own)) == os.path.normcase(os.path.abspath(state))
    eq = None
    if same:
        try:
            eq = equity()
        except Exception:                                   # requests and ccxt raise many types: no equity, the journal's is used
            eq = None
    return {"equity": eq, "book": state}


HEDGE_DUE_FRAC = 0.10          # mainnet's spot leg: a full pass is due when its spot is this far from its target (design note section 3)


def hedge_due(venue, spot, px: float, share: float, max_coin: float) -> str:
    """Mainnet's spot leg: why a full pass is due now, "" when it is in hand. Its spot more than HEDGE_DUE_FRAC from its target with a buy
    affordable (a build over several passes, a new share) or above it (an unwind), or HYPE net of its spot past the coin cap (the short
    taken by an exchange stop, a leg that did not fill): without this it waited for the day's scheduled pass."""
    eq, pos = venue.account()
    if not px or eq <= 0:
        return ""
    s, want = spot.holding(), share * eq / px
    band = max(hx.BAND * eq, hx.MIN_NOTIONAL)
    off = (s - want) * px
    net = (s + pos.get(hx.HEDGE_COIN, 0.0)) * px / eq
    if off > max(HEDGE_DUE_FRAC * want * px, band) or (-off > max(HEDGE_DUE_FRAC * want * px, band) and spot.free_cash() > band):
        return f"spot leg: {s:.4f} HYPE held against a target of {want:.4f}"
    return f"spot leg: HYPE {net:+.1%} net of its spot, past the {max_coin:.0%} coin cap" if abs(net) > max_coin + hx.BAND else ""


def run(state: Optional[Path] = None, now: Optional[pd.Timestamp] = None, force: bool = False, limits_only: bool = False, built=None, targets_path: Path = hx.TARGETS, loader: Callable = x.load,
        extras: Optional[Callable] = None, limits: RiskLimits = LIMITS, margin_target: float = MARGIN_CAP, net_cap: Optional[Tuple[float, float]] = None,
        cut_order: Tuple[str, ...] = ("fade", "extra", "carry"), rates: Optional[Dict[str, float]] = None,
        concentrate_equity: Union[None, float, str] = None, carry_scale: Optional[Callable] = None, hedge: bool = True,
        max_dd: Optional[float] = None, max_day: Optional[float] = None, only_reduce_target: bool = False,
        hedge_share: Optional[float] = None, fade_ramp_step=None) -> dict:
    """hedge: False drops the HYPE spot-and-short hedge (the mainnet pilot, whose plain account cannot use spot HYPE as perp margin; section 78).
    hedge_share: mainnet's spot leg (docs/design/mainnet_spot_leg.md). That share of the book is held as spot HYPE and shorted, whatever the
    targets file says, in every pass but a flatten. The portfolio-margin model (margin_use, fit_margin) is not that account's: it is skipped,
    and the venue's own margin ceiling on the real account governs. None: as before.
    max_dd, max_day: this book's own limits instead of the stack runners' MAX_DD and MAX_DAY_LOSS (the mainnet pilot's 10 % and 3 %).
    carry_scale: stack_dyn only. A function of the hour giving (multiplier, note) for the netted carry-and-unlock leg (HL_EDGE section 77).
    limits_only: act on a limit or a large move and leave trading alone, as in hl_core_exec. It runs before the hour's scoring, which can be slow.
    concentrate_equity: stack_max_1k only. Each sleeve (the carry, the fade at entry, and each added sleeve; extras is then called with equity=)
    is concentrated as if the account's equity were this many dollars, or the book's own equity this cycle when it is ACCOUNT. None: unchanged.
    rates: funding rates an hour, which the fast watch passes to a limit pass. A held weekend leg paying at EMERGENCY_RATE is then closed, as the hourly pass would.
    extras: a function of the hour giving added sleeves' weights and notes, for full_stack_max. Builder markets they hold are not weekend legs.
    margin_target: what fit_margin fits a traded book to; the hourly watch cuts the book back to it whenever the held book passes MARGIN_CAP.
    net_cap: (crypto, xyz) limits on the added sleeves' and the fade's net exposure, as a share of equity.
    only_reduce_target: audit E10 reductions-only pass towards targets (e.g. after a foreign-fill HALT doubled the book): every held perp coin
    may only move closer to target (never open, increase, or flip side).
    fade_ramp_step: the owner's ceiling on the weekend fade's ramp step (fade_ramp_cap; mainnet config). It sizes an entry only, never an exit."""
    state = Path(state or STATE)
    state.mkdir(parents=True, exist_ok=True)
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    venue, spot = built or build(state, now)
    max_dd = MAX_DD if max_dd is None else float(max_dd)
    max_day = MAX_DAY_LOSS if max_day is None else float(max_day)
    trigger, px = hx.watch(venue, spot, state, now, max_dd, max_day)
    stuck = sorted(c for c in venue.account()[1] if not venue.mids().get(c))      # a position with no price cannot be closed or valued
    modes = margin_modes()
    held_use = held_margin_use(venue, spot, px, modes) if hedge_share is None else 0.0
    watch = {"ran": now.isoformat(), "no_price": stuck, "margin_use": round(held_use, 3) if held_use != float("inf") else None}
    closing = bool(trigger) and not trigger.startswith(hx.MOVE_PREFIX)
    try:
        hx._save(state / "last_watch.json", watch)
    except OSError:                                         # R-016: a status view. A flatten goes on without it; any other pass fails as before
        if not closing:
            raise
    refresh_lock()
    if closing:                                             # a tripped limit (drawdown, day loss, the account's own) or an operator FLATTEN: flat
        return flatten_now(venue, spot, state, now, trigger, px, limits, max_dd, max_day, limits_only)     # at once, building no targets
    try:                                                    # no flatten this pass: the next one starts its exit band from 0.5 % again
        (state / EXIT_BAND).unlink(missing_ok=True)
    except OSError:                                         # a file held open: removed by a later pass; never a reason to stop this one
        pass
    margin_hit = not trigger and MARGIN_CAP < held_use < float("inf")
    if margin_hit:                                          # checked every hour, not only when HYPE has moved 25 %
        trigger = f"{MARGIN_PREFIX} {held_use:.2f} over the cap {MARGIN_CAP:.2f}"
    note = ""
    try:
        base = hx.read_targets(targets_path)
    except (OSError, ValueError) as e:                     # JSONDecodeError is a ValueError
        base = None
        note = f"{type(e).__name__}: {str(e)[:200]}"
    if base is not None and not hedge:                     # no spot HYPE and no HYPE short: the hedge is out of this book
        base = {**base, "hype_sleeve": {"spot_HYPE": 0.0, "perp_HYPE": 0.0}}
    carry_note, carry_floor, carry_k = "", None, None
    if base is not None and carry_scale is not None:
        try:
            k, carry_note = carry_scale(now, **_carry_kw(carry_scale, lambda: hx._equity(venue, spot, px) if px else None, state))
            k = float(k) if math.isfinite(float(k)) and float(k) >= 0 else 1.0
            carry_k = k
        except Exception as e:                              # no allocation this hour: the carry leg stays at 1.0, named (and the funding
            k, carry_note = 1.0, f"carry scale unavailable ({type(e).__name__}), at 1.0"     # stop keeps the threshold it last recorded)
        base = {**base, "binance_sleeve_perps": {c: float(w) * k for c, w in base["binance_sleeve_perps"].items()}}
        if k > 1.0:                                         # the lever above 1x is the first thing the margin fit gives up, and only down to 1x
            cut_order = ("carry",) + tuple(p for p in cut_order) + ("carry",)
            carry_floor = {"carry": 1.0 / k}
    moved = bool(trigger and trigger.startswith(hx.MOVE_PREFIX))
    if base is None and (moved or margin_hit or not trigger):
        return {"status": "no_targets", "reason": note}
    conc_eq: Optional[float] = None
    if concentrate_equity is not None:
        conc_eq = (hx._equity(venue, spot, px) if px else venue.account()[0]) if concentrate_equity == ACCOUNT else float(concentrate_equity)
    conc_info: dict = {}
    if base is not None and conc_eq is not None:
        n0 = sum(1 for c, w in base["binance_sleeve_perps"].items() if w and c != hx.HEDGE_COIN)
        base = concentrate_carry(base, conc_eq)
        conc_info = {"equity": round(conc_eq, 2), "carry_legs": [sum(1 for c, w in base["binance_sleeve_perps"].items() if w and c != hx.HEDGE_COIN), n0]}
    # A step that builds the targets (the sleeves, the fade, the funding records) may fail on a file or a read. The pass then holds: nothing
    # new is opened, the fault is journalled and alerted (status "error"), and only the reductions due that do not rest on the failed step
    # go out. One such fault used to raise out of run() and stop that hour's work, the limits pass's included (review, 2026-11-18).
    fault: List[str] = []
    if extras is None:
        want, extra_notes = {}, []
    else:
        try:
            want, extra_notes = extras(now) if conc_eq is None else extras(now, equity=conc_eq)
        except Exception as e:                              # the sleeves stay where they were last applied, so none reads as an exit
            want, extra_notes = dict(hx._load(state / "last_run.json").get("extra_applied") or {}), []
            fault.append(f"added sleeves: {type(e).__name__}: {str(e)[:160]}")
    fade: Dict[str, float] = {}
    builder = {c for c in venue.account()[1] if c.startswith("xyz:")}
    held = builder - set(want)                              # weekend legs: builder positions no added sleeve holds
    pos_now = venue.account()[1]
    fr = rates
    if fr is None and getattr(venue, "rates_fn", None) is not None:
        try:
            fr = venue.rates_fn()
        except (requests.RequestException, ValueError, KeyError) as e:      # the stop's record waits for the next read; nothing is released on no data
            extra_notes = extra_notes + [f"could not read funding for the funding stop: {type(e).__name__}"]
    try:
        stopped, new_stops = funding_stop_update(state, now, pos_now, fr, skip=held, rate=funding_stop_rate(carry_k))
    except Exception as e:                                  # no stop is cut or released on an unread record; nothing opens either (held)
        stopped, new_stops = {}, []
        fault.append(f"funding stop: {type(e).__name__}: {str(e)[:160]}")
    still = sorted(c for c in stopped if c != hx.HEDGE_COIN and pos_now.get(c))      # stopped and not yet cut
    if base is not None and still and not trigger:          # never with no targets file, where a trigger would flatten the whole book
        trigger = "; ".join(stop_note(c, stopped[c]) for c in still)
    if stopped:
        if base is not None:
            base = {**base, "binance_sleeve_perps": drop_stopped(base["binance_sleeve_perps"], stopped)}
        want = drop_stopped(want, stopped)
        older = sorted(c for c in stopped if c not in new_stops)
        extra_notes = extra_notes + [stop_note(c, stopped[c]) for c in new_stops] + ([f"{FUNDING_STOP_PREFIX} holds out {','.join(older)}"] if older else [])
    emergency_notes: List[str] = []
    hot: List[str] = []
    try:
        if limits_only and rates is not None and base is not None:
            hot = emergency_legs(state, venue, held, rates, notes=emergency_notes)
    except Exception as e:
        fault.append(f"funding emergency: {type(e).__name__}: {str(e)[:160]}")
    if hot and not trigger:
        trigger = f"{EMERGENCY_PREFIX} {','.join(hot)}"
    if hedge_share is not None and not trigger and not limits_only and base is not None and px:
        try:
            trigger = hedge_due(venue, spot, px, float(hedge_share), limits.max_coin) or None
        except Exception as e:                              # unread: the schedule decides, as before
            extra_notes = extra_notes + [f"spot leg not checked: {type(e).__name__}"]
    try:
        fade_fixed = limits_only or fade_sized(state, now)
    except Exception as e:                                  # its size record unreadable: nothing may resize the fade
        fade_fixed = True
        fault.append(f"weekend fade: {type(e).__name__}: {str(e)[:160]}")
    if base is not None and not limits_only:
        shape = None if conc_eq is None else (lambda legs: concentrate({"fade": legs}, conc_eq)["fade"])     # stack_max_1k: once, at the fade's entry
        try:
            fade, why = fade_targets(state, now, getattr(venue, "signal_mids", venue.mids)(), loader, builder, shape=shape, ramp_cap=fade_ramp_step)     # a testnet venue's own prices are not the signal's
        except Exception as e:                              # every weekend leg held where it is: none reads as an exit
            fade, why = {c: 0.0 for c in held}, ""
            fault.append(f"weekend fade: {type(e).__name__}: {str(e)[:160]}")
        note = why or note
        if fade:
            try:
                if fr is None:
                    rates_fn = getattr(venue, "rates_fn", None)
                    if rates_fn is None:
                        raise ValueError("this venue has no funding reader")
                    fr = rates_fn()
                fade, closed = emergency_exits(state, fade, fr or {}, notes=emergency_notes)
                if closed:
                    note = f"funding emergency: closed {','.join(closed)} for the rest of the weekend"
            except (requests.RequestException, ValueError, KeyError) as e:      # no rates this hour: the legs stay, and the next look tries again
                note = f"could not read funding for the emergency check: {type(e).__name__}"
                if fr is None:
                    _warn_bad_emergency_rates(held & fade.keys(), {}, emergency_notes)
    if emergency_notes:
        try:
            hx._save(state / "last_watch.json", {**watch, "notes": emergency_notes})
        except OSError as e:
            logging.getLogger(__name__).warning("could not save weekend funding warning to last_watch.json: %s", e)
    fade_due = not limits_only and base is not None and set(fade) - set(want) != held
    last = hx._load(state / "last_run.json")
    applied = last.get("extra_applied") or {}              # a runner that never saved one trades its sleeves now, not at the next schedule
    venue_min = getattr(venue, "min_order_usd", None)      # the testnet copy's minimum order value; paper venues have none, and nothing changes for them
    floor = 0.0
    if venue_min and not limits_only and base is not None and extras is not None and px:
        eq_now = hx._equity(venue, spot, px)
        floor = float(venue_min) / eq_now if eq_now > 0 else 0.0
    extra_due = (not limits_only and base is not None and extras is not None and sleeves_moved(applied, want, floor=floor))
    # A reduce-only order the testnet copy's book could not take (a whole close or a trim the targets want) is tried again the next
    # hour, whatever the schedule says (2026-11-18: MORPHO, AERO, XPL and WLFI closes waited on forced passes while paying testnet funding).
    due_n = exits_due_counts(last)
    exit_due = sorted(c for c in due_n if pos_now.get(c)) if venue_min and not limits_only and base is not None else []
    if exit_due and extra_due:                              # a sleeve's own exit that is due is the retry's, not a reason to trade the book
        extra_due = sleeves_moved({**applied, **{c: want.get(c, 0.0) for c in exit_due}}, want, floor=floor)
    at_close = close_timing.on()                           # audit S02, owner's switch: the day's trade is a new as_of, not 20 h since the last
    new_targets = at_close and not limits_only and base is not None and str(base.get("as_of")) != str(close_timing.traded_as_of(last, base.get("as_of")))
    scheduled = new_targets if at_close else (not limits_only and hx.due(state, now))
    exit_only = bool(only_reduce_target) or (bool(exit_due) and not (force or trigger or fade_due or extra_due or scheduled))     # review of 2026-11-18: reductions only
    if not (force or trigger or fade_due or extra_due or exit_due or scheduled or fault or only_reduce_target):
        watched = {"status": "watched", **({"notes": emergency_notes} if emergency_notes else {})}
        return watched if limits_only else settle_after(venue, now, watched)     # nothing to trade: still charged
    if limits_only:                                        # a resize or limit pass must not close a weekend position it was not asked about
        try:
            fade = limit_fade(state, now, venue, max(hx._equity(venue, spot, px), 1e-9), want)
        except Exception as e:
            fade = {c: 0.0 for c in held}
            fault.append(f"weekend fade: {type(e).__name__}: {str(e)[:160]}")
        fade.update({c: 0.0 for c in hot})
    fit = {"fade": 1.0, "extra": 1.0, "carry": 1.0}
    fade_entry: Dict[str, float] = {}                      # the signed legs this pass sized for the fade's entry (fix_fade); committed only if the cycle opens one
    extra, net_k = dict(want), {}
    reentry_alpha = 1.0
    from . import oms_switches as sw
    try:
        if base is not None and not limits_only and sw.CARRY_NET_CAPS:
            # Guardrail B6: cap carry book net dollar and net alt exposure before fit_margin (stack_targets doubles base perps).
            from ..risk_guardrails import enforce_carry_net_caps
            carry_book = {c: 2.0 * float(w) for c, w in base["binance_sleeve_perps"].items()}
            capped_carry, carry_cap_notes = enforce_carry_net_caps(
                carry_book, max_net_dollar=sw.CARRY_MAX_NET_DOLLAR, max_net_alts=sw.CARRY_MAX_NET_ALTS
            )
            base = {**base, "binance_sleeve_perps": {c: w / 2.0 for c, w in capped_carry.items()}}
            if carry_cap_notes:
                extra_notes = extra_notes + [f"carry net cap: {n}" for n in carry_cap_notes]
        if base is not None and net_cap:
            extra, fade, net_k = net_caps(want, fade, fade_fixed, net_cap)
        if base is None:
            targets = hx.flat_targets(now)
        elif limits_only:                                  # the last scheduled pass's cuts stand, so a limit pass moves nothing it was not asked about
            prev = last.get("margin_fit") or {}
            fit = {"fade": 1.0, "extra": float(prev.get("extra", 1.0)), "carry": float(prev.get("carry", 1.0))}
            targets = stack_targets({**base, "binance_sleeve_perps": {c: w * fit["carry"] for c, w in base["binance_sleeve_perps"].items()}}, fade,
                                    {c: w * fit["extra"] for c, w in extra.items()})
            if margin_hit or margin_use(targets, modes) > MARGIN_CAP + 1e-6:      # the cut is measured on the spot held now, not on the target's
                h = spot.holding() * px / max(hx._equity(venue, spot, px), 1e-9) if px else None
                targets, fit = fit_margin(base, fade, extra, modes, min(margin_target, MARGIN_CAP - MARGIN_REFIT_ROOM), start=fit, fixed=("fade",), hedge_held=h, order=cut_order, floors=carry_floor)
        else:
            targets, fit = fit_margin(base, fade, extra, modes, margin_target, fixed=("fade",) if fade_fixed else (), order=cut_order, floors=carry_floor)
            if fade and not fade_fixed and not fault and not only_reduce_target:      # the entry size, held to the exit
                fix_fade(state, now, {c: w * fit["fade"] for c, w in fade.items()})
                fade_entry = {c: round(w * fit["fade"], 5) for c, w in fade.items() if round(w * fit["fade"], 5)}
        balance = getattr(venue, "balance_real", None)      # the geared testnet copy: its real legs long and short in equal size
        if balance is not None and base is not None:
            targets = balance(targets, modes)
        if sw.STEPPED_REENTRY and base is not None and not limits_only and not exit_only:
            # Guardrail B8: scale cold-start / post-flatten moves inside limits.max_turnover * safety_margin so review never holds flat.
            from ..risk_guardrails import stepped_reentry_weights
            eq_now = hx._equity(venue, spot, px) if px else venue.account()[0]
            if math.isfinite(eq_now) and eq_now > 0 and math.isfinite(limits.max_turnover) and limits.max_turnover > 0:
                mids_now = venue.mids()
                cur_w = {c: q * mids_now.get(c, 0.0) / eq_now for c, q in pos_now.items() if mids_now.get(c)}
                spot_frac = spot.holding() * px / eq_now if px else 0.0
                hedge_short = min(abs(float(targets["hype_sleeve"]["perp_HYPE"])), max(spot_frac, 0.0))
                tgt_w = hx.perp_targets(targets, spot_frac)
                proj = {c: (math.copysign(limits.max_coin, w) if abs(w) > limits.max_coin else w) for c, w in tgt_w.items() if math.isfinite(w)}
                for c in cur_w:
                    proj.setdefault(c, 0.0)
                gross = sum(abs(w) for w in proj.values())
                if gross > limits.max_gross > 0:
                    proj = {c: w * (limits.max_gross / gross) for c, w in proj.items()}
                stepped, reentry_alpha = stepped_reentry_weights(cur_w, proj, limits.max_turnover, safety_margin=sw.STEPPED_REENTRY_MARGIN)
                if reentry_alpha < 1.0:
                    new_perps = dict(stepped)
                    if hedge_short > 0:
                        new_perps[hx.HEDGE_COIN] = new_perps.get(hx.HEDGE_COIN, 0.0) + hedge_short
                    targets = {**targets, "binance_sleeve_perps": new_perps}
                    extra_notes = extra_notes + [f"stepped re-entry: move scaled to {reentry_alpha:.1%} to fit {limits.max_turnover:.2f} turnover cap"]
        built_ok = True
    except Exception as e:                                  # no targets at all: only legs whose target is 0 whatever they say can be cut
        targets, built_ok = hx.flat_targets(now), False
        fault.append(f"targets: {type(e).__name__}: {str(e)[:160]}")
    exits = sorted(held - set(fade)) if not limits_only else hot        # weekend legs due out: closed even if the carry targets are stale
    exits = sorted(set(exits) | set(still))                 # a funding-stopped leg too
    only = sorted(c for c, q in pos_now.items() if q and c != hx.HEDGE_COIN) if only_reduce_target else [c for c in exit_due if c != hx.HEDGE_COIN]
    if fault:                                               # held: the reductions due that do not rest on a failed step, and nothing else
        exit_only = True
        no_fade = any(f.startswith("weekend fade") for f in fault)
        only = sorted(c for c in set(exits) | (set(only) if built_ok else set()) if pos_now.get(c) and not (no_fade and c in held))
        if built_ok and (margin_hit or moved):              # the margin cut or the HYPE resize: every held leg, the hedge too, may come down
            only = sorted(set(only) | {c for c, q in pos_now.items() if q and not (no_fade and c in held)} | {hx.HEDGE_COIN})
    sent = targets if hedge_share is None else {**targets, "hype_sleeve": {"spot_HYPE": float(hedge_share), "perp_HYPE": -float(hedge_share)}}
    rec = hx.cycle(venue, spot, sent, state, now, resize=moved, tag="-limit" if limits_only else ("-fade" if fade_due else ("-exit" if exit_only else "")), limits=limits,
                   max_dd=max_dd, max_day=max_day, max_order_frac=MAX_ORDER_FRAC, exits=exits, only_reduce=only if exit_only else None,
                   fault=(f"TARGETS NOT BUILT, held with reductions only ({','.join(only) or 'none due'}): " + "; ".join(fault))[:600] if fault else None)
    refresh_lock()
    if fade_entry and reentry_alpha >= 1.0 and not exit_only and fade_entry_traded(rec, fade_entry):     # see fade_entry_traded: else nothing commits
        try:
            commit_fade(state, now)
        except OSError as e:                                # not committed: the next pass in the window sizes it again under the caps
            rec.setdefault("notes", []).append(f"weekend fade: entry not recorded as committed ({type(e).__name__})")
    rec["trigger"] = trigger or ("foreign-halt reduce" if only_reduce_target else ("forced" if force else ("fade" if fade_due else ("sleeves" if extra_due else ("exit retry" if exit_due else ("new targets" if new_targets else "schedule"))))))
    if not limits_only:                                    # settled funding: after the limit check and the cycle, never in a limit pass
        settle_after(venue, now, rec)
    left = reduce_skips(rec, getattr(venue, "sent_qty", None)) if venue_min else set()
    if left:
        rec.setdefault("notes", []).append(f"reductions the book could not take in full, tried again next hour: {','.join(sorted(left))}")
    use, cash, gone = margin_use(targets, modes), isolated_cash(targets, modes), delisted_legs(targets, modes)
    idle, rates = idle_cash(targets, modes), usdc_rates()
    cut = [f"{p} at {v:.0%}" for p, v in fit.items() if v < 1.0]
    capped = [f"{p} at {v:.0%}" for p, v in net_k.items() if v < 1.0]
    conc_notes = ([f"concentrated at ${conc_eq:,.0f}: carry keeps {conc_info['carry_legs'][0]} of {conc_info['carry_legs'][1]} legs"]
                  if conc_eq is not None and conc_info else [])
    for n in ([note] if note else []) + ([carry_note] if carry_note else []) + extra_notes + conc_notes + ([f"cut to fit the margin: {', '.join(cut)}"] if cut else []) + ([f"net direction capped: {', '.join(capped)}"] if capped else []):
        rec.setdefault("notes", []).append(n)
    if emergency_notes:
        rec.setdefault("notes", []).extend(emergency_notes)
    st = hx._load(state / "risk.json")
    if px and not rec.get("failed") and rec["status"] in ("traded", "resized", "flattened"):
        st["hedge_ref"] = px
    hx._save(state / "risk.json", st)
    done = hx.did_its_job(rec) and not limits_only and not exit_only and reentry_alpha >= 1.0 - 1e-9
    if fault:                                               # the last scheduled pass's margin cuts stand: the next limit pass starts from them
        fit = {p: float(v) for p, v in (last.get("margin_fit") or fit).items()}
    if exit_only:                                           # the rest of the book did not trade: its records stand; a due exit now done is applied
        kept = dict(last.get("extra_applied") or {})
        for c in exit_due:
            if c in only and c not in left and "orders" in rec:
                if round(want.get(c, 0.0), 5):
                    kept[c] = round(want[c], 5)
                else:
                    kept.pop(c, None)
    if "orders" in rec:                                     # passes each coin has been due; a limit pass does not count an hour
        due_after = {c: (due_n.get(c, 0) + (0 if limits_only else 1)) or 1 for c in sorted(left)}
        if fault:                                           # held back by a fault: still due, as it was
            due_after.update({c: due_n[c] for c in exit_due if c not in only})
    else:
        due_after = due_n
    hx._save(state / "last_run.json", {"ran": now.isoformat(), "status": rec["status"], "trigger": rec["trigger"], "hedge_gap": rec.get("hedge_gap"), "failed": rec.get("failed", 0), "margin_use": round(use, 3) if use != float("inf") else None,
                                       "isolated_cash": round(cash, 3), "delisted_legs": gone, "idle_cash": round(idle, 3), "usdc_rates": rates, "fade_legs": sum(1 for w in fade.values() if abs(w * fit.get("fade", 1.0)) > 1e-9), "margin_fit": {p: round(v, 6) for p, v in fit.items()},
                                       "net_cap": {p: round(v, 3) for p, v in net_k.items()}, "funding_stopped": sorted(stopped), "funding_paid": round(float((getattr(venue, "s", None) or {}).get("funding_paid", 0.0)), 2), "notes": rec.get("notes", [])[-3:],
                                       "last_traded": now.isoformat() if done else last.get("last_traded"),
                                       "extra_applied": (kept if exit_only else applied_extras(rec, want, applied, under_min=bool(venue_min), retry=left) if done
                                                         else last.get("extra_applied", {})),
                                       "exits_due": due_after,
                                       "margin_trigger": MARGIN_CAP,          # the hourly watch cuts past this (0.90); the fit aims at margin_target
                                       "margin_use_coinlev": _rounded(margin_use(targets, modes, coin_lev=True)),     # diagnostic: owner's go pending
                                       **({"unclosed": rec["unclosed"], "flatten_left": rec.get("flatten_left")} if rec.get("unclosed") else {}),
                                       **({"concentrated": conc_info} if conc_eq is not None else {}),
                                       **({"as_of_traded": base.get("as_of") if done and base is not None else close_timing.traded_as_of(last, (base or {}).get("as_of"))} if at_close else {})})
    return rec


# The planner's and the venue's reasons for an order the venue could not take at all: too small to send, nothing resting on its book, or
# the position at the size the venue allows for its leverage, or a market the venue will not open in (mainnet: isolated-only, delisted).
# Each is the venue's limit, not a gap the next hour can close.
UNDER_MIN = ("below venue minimum", VENUE_SKIP, BOOK_SKIP, TIER_SKIP, NOT_OPENABLE)


def exits_due_counts(last: dict) -> Dict[str, int]:
    """last_run.json's exits_due: {coin: hourly passes it has been due}. A list (before 2026-11-18's review) reads as one pass each."""
    d = last.get("exits_due") or {}
    if isinstance(d, list):
        return {str(c): 1 for c in d}
    out = {}
    for c, n in (d.items() if isinstance(d, dict) else []):
        try:
            out[str(c)] = max(int(n), 1)
        except (TypeError, ValueError):
            out[str(c)] = 1
    return out


EXIT_DUE_ALERT = 2            # hl_status (and the mainnet loop) tell the owner from a reduction's second hourly pass without a full fill


EXIT_FILLED = 0.99            # a reduction filled at least this share of its size is done: the venue's size rounding is not a part fill


def reduce_skips(rec: dict, sent: Optional[Mapping[str, float]] = None) -> set:
    """Coins with a reduce-only order this cycle sent to the venue that its book could not take (BOOK_SKIP), or that filled less than
    EXIT_FILLED of its size (a thin book's part fill, which the venue reports as a success: review of 2026-11-18). The position the
    targets no longer want is still held, so the next hour tries again. An order under the venue's minimum is not one: no hour can trade it.
    sent: {client id: the size the venue really asked of its book}, in the runner's units (StackTestnetVenue.sent_qty): rounded to the
    market's step and never past the position its book held. A fill is measured against that, not the planner's unrounded size, and an
    order with nothing left to reduce (the paper shadow's leg already closed, real dust beside it: SPX, 2026-11-18) is not a part fill."""
    out = set()
    for o, f in zip(rec.get("orders") or [], rec.get("fills") or []):
        if not (isinstance(o, dict) and isinstance(f, dict) and o.get("reduce_only")):
            continue
        if not f.get("ok") and str(f.get("error") or "").startswith(BOOK_SKIP):
            out.add(o.get("coin"))
        elif f.get("ok"):
            try:
                q = abs(float(o.get("qty")))
                if sent is not None and o.get("cloid") in sent:
                    q = min(q, abs(float(sent[o["cloid"]])))
                if q > 0 and float(f.get("filled_qty")) < EXIT_FILLED * q:
                    out.add(o.get("coin"))
            except (TypeError, ValueError):                 # the venue did not say how much: the next cycle reconciles from positions
                pass
    return out


def applied_extras(rec: dict, want: Dict[str, float], before: Dict[str, float], under_min: bool = False,
                   retry: frozenset = frozenset()) -> Dict[str, float]:
    """The sleeve weights the venue now holds: coins whose order went out, or that needed none. A coin the executioner skipped (no price,
    under the venue minimum, not listed) keeps its earlier record, so sleeves_moved still sees it as due and it is tried again within the hour.
    under_min (the testnet copy only): a coin skipped only because its order was under the venue's minimum counts as applied, since the
    venue cannot trade that gap. Retrying it each hour re-traded the whole book hourly (78 of 78 testnet cycles, 2026-11-09 to 11-12).
    The same holds for a market with nothing on its book and for a position at the venue's size limit (2026-11-17: with the account at
    $203k a skipped MORPHO, AVAX or PUMP kept its old record, so every hour traded the whole book again on thin books, 36 bp a trade,
    where the $1,000 account the day before had traded four times in twenty hours). They are tried again whenever the book next trades.
    retry: coins whose reduce-only order found nothing on its book (reduce_skips). Those are never counted as applied: what the targets
    took off is still held, and it was recorded as done (2026-11-18), so the sleeve trigger never saw it again."""
    skipped = {c for c, why in (rec.get("skipped") or {}).items() if not c.endswith(":clip")       # a clipped order still went out
               and (c in retry or not (under_min and isinstance(why, str) and why.startswith(UNDER_MIN)))} | set(retry)      # retry: part fills too
    out = {c: round(w, 5) for c, w in want.items() if c not in skipped}
    out.update({c: before[c] for c in skipped if c in before})
    return out


SLEEVE_DRIFT = 0.01            # an added sleeve whose wanted weight in a coin moves this much of equity, or flips side, is traded within the hour


def sleeves_moved(applied: Dict[str, float], want: Dict[str, float], drift: float = SLEEVE_DRIFT, floor: float = 0.0) -> bool:
    """The added sleeves decide on 4-hour bars; the carry book re-trades every 20 hours. Without this their signals would reach the venue up to
    a day late, unlike their backtests' next-bar fills.
    floor: a change smaller than this share of equity is ignored, as the venue could not trade it. The testnet copy passes its minimum order
    over its equity ($10 of about $1,000); paper passes 0, which changes nothing."""
    for c in sorted(set(applied) | set(want)):
        a, w = applied.get(c, 0.0), want.get(c, 0.0)
        if abs(w - a) < floor:
            continue
        if abs(w - a) >= drift or (a and w and (a > 0) != (w > 0)):
            return True
        if bool(a) != bool(w) and abs(w - a) >= hx.BAND:     # an entry or exit big enough to be an order: at 0.12 a whole coin is under drift
            return True
    return False


STACK_BAND_WEIGHT = 0.12      # cluster 234's proposed size (about a fifth of the book's risk). At 1.0 it took the margin the weekend fade needs
LAB_FIVE_IN_STACK = False      # the lab's five failed 2026 (cluster 227) and no regime gate rescued them (229): their records run on, they trade nothing


def _lab_extras(now: pd.Timestamp):
    """stack_lab's added sleeve: the Bayesian trend book (clusters 231-232), the one estate rule that held in every period tested.
    The lab's five (cluster 225) join only if LAB_FIVE_IN_STACK is set."""
    from ..fund.estate_shadow import bayes_band_extras, lab_extras
    a, na = lab_extras(now) if LAB_FIVE_IN_STACK else ({}, [])
    b, nb = bayes_band_extras(now, weight=STACK_BAND_WEIGHT)
    out = dict(a)
    for c, w in b.items():
        out[c] = out.get(c, 0.0) + w
    return out, na + nb


def _max_carry(now, state: Path = STATE_MAX, equity=None, book=None):
    """stack_max's carry lever (HL_EDGE section 96 amendment, owner 2026-11-19: keep what was useful from stack_combo): stack_combo's lever, half
    fixed 1x and half governed by core_turbo_30's record, throttled by stack_max's own drawdown."""
    from . import dynamic
    return dynamic.combo_carry(now, state=state, equity=equity, book=book)


# stack_core (HL_EDGE section 109, owner 2026-11-20: "carry 3x + bayes_band"): hl_core's carry targets with the carry leg at 3x (cluster 54's
# core_turbo_30 level, throttled by its rule, x max(0, 1 - drawdown / 25 %)), the HYPE hedge, the weekend fade, and one trend sleeve,
# bayes_band at 0.25. The other trend books moved 0.98-1.00 with it over 9-19 Nov, so they are not added; macro, ML and unlocks are out.
# Amended 2026-11-20 06:00 (owner: "yes 5x on test net max it out"): the carry at 5x on paper and the testnet copy, and no HYPE hedge, so the
# margin fit (which sizes the book against the HYPE the hedge holds) no longer cuts the lever: the book rests on the account's cash, as the
# mainnet pilot's does. The mainnet pilot keeps 3x (mainnet.MAINNET_CORE_CARRY_MULT) and its own 2x gross cap.
STATE_CORE = Path("state/hl_core_exec/stack_core")
CORE_CARRY_MULT = 5.0
CORE_BAND_WEIGHT = 0.25

# stack_omni (Wave 23, explicit owner authorization 2026-11-25 for Hyperliquid Testnet & Paper ONLY; NEVER in mainnet.MAINNET_RUNNERS):
# Combines EVERY active strategy, engine & pillar onto one netted Hyperliquid account:
#   1. Carry + unlocks netted (TARGETS_N) at OMNI_CARRY_MULT (3.0x drawdown-throttled)
#   2. All 13 stack_best sleeves (trend, ML, macro, bayes_band, chassis breakout/gold, superatr_stop_1h, superatr_breadth, lab_bayesian_trend)
#   3. The live-edge paper book (state/paper/live_edge_book/book_state.json): the Hyperliquid legs of every family it holds, no family
#      filter. Ten were named when this was written (Cross-Venue Funding Arb, Oracle-Mark Mean Reversion, Spot-Perp Basis, Extreme Funding
#      Carry, Momentum Breakout, Liquidation Rebound, Factor RV Dispersion, OI Crowding Squeeze, Live Gold PAXG, Vol Tail Overlay); the
#      book's writer has more since. + Wave 20/21 Grand Main Real-PC HL weights.
#   4. Weekend fade + no HYPE hedge drag (100% of testnet cash backs the combined multi-pillar book up to REAL_MARGIN_MAX 80%).
STATE_OMNI = Path("state/hl_core_exec/stack_omni")
LIMITS_OMNI = RiskLimits(max_gross=8.0, max_coin=1.25, max_turnover=8.0, max_data_age_h=48.0)
OMNI_CARRY_MULT = 3.0
OMNI_LIVE_EDGE_BOOK = Path("state/paper/live_edge_book/book_state.json")
OMNI_LIVE_EDGE_MAX_AGE_H = 4.0
OMNI_LIVE_EDGE_SCALE = 0.40
OMNI_LIVE_EDGE_MAX_COIN = 0.14
OMNI_LIVE_EDGE_MAX_GROSS = 1.60
OMNI_GRAND_MAIN_FWD = Path("state/paper/grand_main_stack/forward_shadow_latest.json")
OMNI_NET_CRYPTO_CAP, OMNI_NET_XYZ_CAP = 0.25, 0.15
OMNI_FUTURE_TOL_H = 0.1        # a book stamped more than 6 minutes after now is from a wrong clock: it adds nothing
OMNI_BANDIT_MIN, OMNI_BANDIT_MAX = 0.25, 1.50
# Grand Main tilts: (coin, sleeve-id tokens that name it, multiplier, clamp). The clamp bounds one sleeve's tilt AND the coin's total over all
# sleeves. Tokens are whole words of the sleeve id split on anything not a letter or digit, in this order (first match wins, as authored):
# a substring match tilted SOL for "intent_rfq_solver" / "isolated_fresh_bandit" and ETH for "w7_crypto_6factor_fama_macbeth" (2026-11-25).
OMNI_GM_TILTS = (("PAXG", frozenset({"paxg", "gold"}), 0.25, 0.12), ("BTC", frozenset({"btc"}), 0.20, 0.10),
                 ("ETH", frozenset({"eth"}), 0.20, 0.10), ("SOL", frozenset({"sol"}), 0.20, 0.10))


def _omni_bandit_scale(raw) -> Optional[float]:
    """A family's bandit multiplier from the live-edge book, clamped to [OMNI_BANDIT_MIN, OMNI_BANDIT_MAX].
    None (the book gives no scale): 1.0, as for a family the book does not list. Anything that is not a finite number (NaN, +-inf, a bool,
    text): None, and stack_omni DROPS that family's legs for the pass (fail closed). The authored max(0.25, min(1.50, x)) turned NaN into
    1.50, the maximum, since min(1.5, nan) is 1.5; and its `or 1.0` turned the book's 0.0 (a paused bleeder) into 1.0. 0.0 is now the 0.25 floor."""
    if raw is None:
        return 1.0
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    x = float(raw)
    if not math.isfinite(x):
        return None
    return max(OMNI_BANDIT_MIN, min(OMNI_BANDIT_MAX, x))


def _omni_gm_coin(sleeve_id) -> Optional[str]:
    """The coin a Grand Main sleeve id tilts, by whole tokens (OMNI_GM_TILTS), or None."""
    tokens = {t for t in re.split(r"[^0-9a-z]+", str(sleeve_id).lower()) if t}
    for coin, names, _mult, _clamp in OMNI_GM_TILTS:
        if tokens & names:
            return coin
    return None


def _utc_age_hours(ts_raw: str, now: pd.Timestamp) -> float:
    t = pd.Timestamp(ts_raw)
    if t.tzinfo is not None:
        t = t.tz_convert("UTC").tz_localize(None)
    n = pd.Timestamp(now)
    if n.tzinfo is not None:
        n = n.tz_convert("UTC").tz_localize(None)
    return float((n - t).total_seconds() / 3600.0)


def _omni_live_edge_extras(
    now: pd.Timestamp,
    book_path: Path = OMNI_LIVE_EDGE_BOOK,
    gm_path: Path = OMNI_GRAND_MAIN_FWD,
) -> Tuple[Dict[str, float], List[str]]:
    """Translate the fresh live-edge paper book's Hyperliquid positions + Grand Main Real-PC HL weights into bounded perp weights
    (fail-closed on stale, future-dated or malformed input: that part adds nothing and says why in a note).
    The live-edge part has no family filter: every family in state/paper/live_edge_book whose leg is on Hyperliquid counts (ten were named
    when this was written; the book's own count is its by_family list). Each leg: notional / nav x OMNI_LIVE_EDGE_SCALE x the family's bandit
    scale, at most OMNI_LIVE_EDGE_MAX_COIN (0.04 for an unhedged cross-venue arb leg); each coin's sum at most OMNI_LIVE_EDGE_MAX_COIN; the
    sleeve's gross at most OMNI_LIVE_EDGE_MAX_GROSS. A family whose bandit scale is not a finite number is dropped (_omni_bandit_scale)."""
    out: Dict[str, float] = {}
    notes: List[str] = []

    # 1. Live-edge signal book (Arb HL legs, Oracle-Mark, Spot-Perp, Extreme Carry, Momentum, Rebound, RV, OI Squeeze, Gold PAXG, Tail, ...)
    try:
        raw = hx._load(Path(book_path))
        as_of = raw.get("as_of_utc")
        nav = float(raw.get("nav_usd") or 0.0)
        if not Path(book_path).exists():
            notes.append(f"live_edge_10fam: no book at {Path(book_path).as_posix()}, adds nothing")
        elif as_of and math.isfinite(nav) and nav > 0:
            age_h = _utc_age_hours(str(as_of), now)
            if -OMNI_FUTURE_TOL_H <= age_h <= OMNI_LIVE_EDGE_MAX_AGE_H:
                # The book's self-tuning bandit multiplier per family (its writer gives 0.00x..1.75x), clamped to 0.25x..1.50x; None drops it.
                fam_scale_map = {
                    str(f.get("family") or ""): _omni_bandit_scale(f.get("bandit_scale"))
                    for f in (raw.get("by_family") or [])
                    if isinstance(f, dict) and f.get("family")
                }
                dropped = sorted(k for k, v in fam_scale_map.items() if v is None)
                edge_w: Dict[str, float] = {}
                for pos in (raw.get("open_positions") or []):
                    if not isinstance(pos, dict):
                        continue
                    if str(pos.get("venue") or "").lower() != "hyperliquid":
                        continue
                    coin = str(pos.get("coin") or pos.get("symbol") or "").strip().upper()
                    if coin.endswith("-PERP"):
                        coin = coin[:-5]
                    if not coin or coin == hx.HEDGE_COIN:
                        continue
                    side = str(pos.get("side") or "").lower()
                    if side not in ("long", "short"):
                        continue
                    notional = float(pos.get("notional_usd") or 0.0)
                    if not math.isfinite(notional) or notional <= 0:
                        continue
                    vec_name = str(pos.get("vector") or "")
                    b_sc = fam_scale_map.get(vec_name, 1.0)
                    if b_sc is None:                       # non-finite bandit scale: the family is dropped, never sized up
                        continue
                    # Cap single-leg unhedged cross-venue arb legs at 0.04 on HL-only Testnet until CEX leg is wired
                    coin_cap = 0.04 if vec_name == "CROSS_VENUE_FUNDING_ARB" else OMNI_LIVE_EDGE_MAX_COIN
                    w = (notional / nav) * OMNI_LIVE_EDGE_SCALE * b_sc
                    w = min(coin_cap, w)
                    signed_w = w if side == "long" else -w
                    edge_w[coin] = edge_w.get(coin, 0.0) + signed_w
                # Bound per-coin and total live-edge sleeve gross so no signal burst overwhelms the book
                edge_w = {c: max(-OMNI_LIVE_EDGE_MAX_COIN, min(OMNI_LIVE_EDGE_MAX_COIN, v)) for c, v in edge_w.items() if abs(v) >= 0.005}
                gross_e = sum(abs(v) for v in edge_w.values())
                if gross_e > OMNI_LIVE_EDGE_MAX_GROSS > 0:
                    k_e = OMNI_LIVE_EDGE_MAX_GROSS / gross_e
                    edge_w = {c: v * k_e for c, v in edge_w.items()}
                for c, v in edge_w.items():
                    out[c] = out.get(c, 0.0) + v
                if edge_w:
                    notes.append(f"live_edge_10fam: {len(edge_w)} HL legs ({sum(abs(v) for v in edge_w.values()):.2f}x gross)")
                if dropped:
                    notes.append(f"live_edge_10fam: dropped {', '.join(dropped)} (bandit scale not a finite number)")
            elif age_h < -OMNI_FUTURE_TOL_H:
                notes.append(f"live_edge_10fam: dated {-age_h:.1f}h in the future, adds nothing")
            else:
                notes.append(f"live_edge_10fam: stale ({age_h:.1f}h > {OMNI_LIVE_EDGE_MAX_AGE_H}h), adds nothing")
        else:
            notes.append("live_edge_10fam: no as_of_utc or no positive nav_usd, adds nothing")
    except Exception as e:
        notes.append(f"live_edge_10fam: unavailable ({type(e).__name__}), adds nothing")

    # 2. Wave 20/21 Grand Main Real-PC HL pillar overlay (BTC/ETH/SOL/PAXG directional ballast when fresh <= 48h). Each sleeve's tilt and each
    # coin's total over all sleeves are held to the coin's clamp (OMNI_GM_TILTS); sleeves are matched to coins by whole id tokens.
    try:
        gm = hx._load(Path(gm_path))
        gm_as_of = gm.get("as_of_utc")
        gm_age = _utc_age_hours(str(gm_as_of), now) if gm_as_of else float("nan")
        if not Path(gm_path).exists():
            notes.append(f"grand_main_hl: no snapshot at {Path(gm_path).as_posix()}, adds nothing")
        elif not gm_as_of:
            notes.append("grand_main_hl: no as_of_utc, adds nothing")
        elif gm_age < -OMNI_FUTURE_TOL_H:
            notes.append(f"grand_main_hl: dated {-gm_age:.1f}h in the future, adds nothing")
        elif not gm_age <= LIMITS_OMNI.max_data_age_h:              # also NaN (an unparseable stamp)
            notes.append(f"grand_main_hl: stale ({gm_age:.1f}h > {LIMITS_OMNI.max_data_age_h}h), adds nothing")
        else:
            hl_snap = gm.get("hl_only_snapshot") or {}
            # grand_main_live_shadow writes hl_only_snapshot.target_weights. The authored reader asked only for latest_target_weights, a key the
            # producer never wrote, so the overlay never applied (found 2026-11-25). The old key is still read when the new one is absent.
            t_w = None
            if isinstance(hl_snap, dict):
                t_w = hl_snap.get("target_weights")
                if not isinstance(t_w, dict):
                    t_w = hl_snap.get("latest_target_weights")
            if not isinstance(t_w, dict):
                notes.append("grand_main_hl: hl_only_snapshot has no target_weights, adds nothing")
            else:
                clamp = {c: k for c, _n, _m, k in OMNI_GM_TILTS}
                mult = {c: m for c, _n, m, _k in OMNI_GM_TILTS}
                tilt: Dict[str, float] = {}
                gm_added = 0
                for sid, w_raw in t_w.items():
                    if isinstance(w_raw, bool) or not isinstance(w_raw, (int, float)):
                        continue
                    w_val = float(w_raw)
                    if not math.isfinite(w_val) or abs(w_val) < 1e-4:
                        continue
                    coin = _omni_gm_coin(sid)
                    if coin is None:
                        continue
                    tilt[coin] = tilt.get(coin, 0.0) + max(-clamp[coin], min(clamp[coin], w_val * mult[coin]))
                    gm_added += 1
                for c, v in tilt.items():
                    out[c] = out.get(c, 0.0) + max(-clamp[c], min(clamp[c], v))
                if gm_added:
                    notes.append(f"grand_main_hl: {gm_added} Real-PC pillar tilts applied")
                else:
                    notes.append(f"grand_main_hl: none of {len(t_w)} sleeves names a tilted coin (PAXG, BTC, ETH, SOL), adds nothing")
    except Exception as e:
        notes.append(f"grand_main_hl: unavailable ({type(e).__name__}), adds nothing")

    return out, notes


def _omni_extras(now: pd.Timestamp) -> Tuple[Dict[str, float], List[str]]:
    """stack_omni's combined sleeves: ALL 13 stack_best sleeves + the HL legs of every live-edge book family + Grand Main Real-PC HL tilts."""
    out, notes = _best_extras(now)
    out = dict(out)
    live_w, live_notes = _omni_live_edge_extras(now)
    for c, w in live_w.items():
        out[c] = out.get(c, 0.0) + w
    return out, notes + live_notes


def _omni_carry(now, state: Path = STATE_OMNI, equity=None, book=None, mult: Optional[float] = None):
    """stack_omni's netted carry+unlocks lever: OMNI_CARRY_MULT (3.0x), throttled by the book's own drawdown."""
    from . import dynamic
    k = OMNI_CARRY_MULT if mult is None else float(mult)
    t = dynamic.throttle(state, equity if dynamic._same_book(Path(state), book) else None)
    m = k * t
    return m, f"omni carry at {k:.1f}x" + (f", throttled to {m:.2f}x by the drawdown" if t < 1 else "")


def _core_extras(now: pd.Timestamp) -> Tuple[Dict[str, float], List[str]]:
    """stack_core's one added sleeve: bayes_band at CORE_BAND_WEIGHT."""
    from ..fund.estate_shadow import bayes_band_extras
    return bayes_band_extras(now, weight=CORE_BAND_WEIGHT)


def _core_carry(now, state: Path = STATE_CORE, equity=None, book=None, mult: Optional[float] = None):
    """stack_core's carry lever: CORE_CARRY_MULT (or mult), throttled by the book's own drawdown (cluster 54's rule, dynamic.throttle)."""
    from . import dynamic
    k = CORE_CARRY_MULT if mult is None else float(mult)
    t = dynamic.throttle(state, equity if dynamic._same_book(Path(state), book) else None)
    m = k * t
    return m, f"carry at {k:.1f}x" + (f", throttled to {m:.2f}x by the drawdown" if t < 1 else "")


def runner_args(name: str) -> dict:
    """run's arguments for each runner, by the name of its state folder."""
    if name == "stack_omni":
        return dict(state=STATE_OMNI, targets_path=TARGETS_N, extras=_omni_extras, limits=LIMITS_OMNI, margin_target=MARGIN_TARGET,
                    net_cap=(OMNI_NET_CRYPTO_CAP, OMNI_NET_XYZ_CAP), cut_order=MAX_CUT_ORDER, carry_scale=_omni_carry, hedge=False)
    if name == "stack_core":
        return dict(state=STATE_CORE, targets_path=hx.TARGETS, extras=_core_extras, limits=LIMITS_MAX, margin_target=MARGIN_TARGET,
                    net_cap=(NET_CRYPTO_CAP, NET_XYZ_CAP), cut_order=MAX_CUT_ORDER, carry_scale=_core_carry, hedge=False)
    if name == "stack_lab":
        return dict(state=STATE_LAB, targets_path=TARGETS_C, extras=_lab_extras, limits=LIMITS_MAX, net_cap=(NET_CRYPTO_CAP, NET_XYZ_CAP))
    if name == "stack_max":
        # carry and unlocks netted (full_stack_n's targets), the HYPE hedge, the fade, trend, ML, macro and bayes_band: eight parts (2026-11-09, owner)
        return dict(state=STATE_MAX, targets_path=TARGETS_N, extras=_max_all_extras, limits=LIMITS_MAX, margin_target=MARGIN_TARGET,
                    net_cap=(NET_CRYPTO_CAP, NET_XYZ_CAP), cut_order=MAX_CUT_ORDER, carry_scale=_max_carry)
    if name == "stack_all":
        # stack_max's eight parts plus the two chassis rules that passed cluster 235, owner 2026-11-16 (HL_EDGE section 73): same targets, limits, margin target, caps and cut order
        return dict(state=STATE_ALL, targets_path=TARGETS_N, extras=_all_extras, limits=LIMITS_MAX, margin_target=MARGIN_TARGET,
                    net_cap=(NET_CRYPTO_CAP, NET_XYZ_CAP), cut_order=MAX_CUT_ORDER)
    if name == "stack_combo":
        from . import dynamic
        return dict(state=STATE_COMBO, targets_path=TARGETS_N, extras=dynamic.combo_extras, carry_scale=dynamic.combo_carry, limits=LIMITS_MAX,
                    margin_target=MARGIN_TARGET, net_cap=(NET_CRYPTO_CAP, NET_XYZ_CAP), cut_order=MAX_CUT_ORDER)
    if name == "stack_dyn":
        # every sleeve at the day's governed share, the carry leg scaled (HL_EDGE section 77); stack_max's limits, margin target, caps and cut order
        from . import dynamic
        return dict(state=STATE_DYN, targets_path=TARGETS_N, extras=dynamic.dyn_extras, carry_scale=dynamic.carry_scale, limits=LIMITS_MAX,
                    margin_target=MARGIN_TARGET, net_cap=(NET_CRYPTO_CAP, NET_XYZ_CAP), cut_order=MAX_CUT_ORDER)
    if name == "stack_best":
        # stack_all plus the owner's three forward picks (HL_EDGE section 76): same targets, limits, margin target, caps and cut order
        return dict(state=STATE_BEST, targets_path=TARGETS_N, extras=_best_extras, limits=LIMITS_MAX, margin_target=MARGIN_TARGET,
                    net_cap=(NET_CRYPTO_CAP, NET_XYZ_CAP), cut_order=MAX_CUT_ORDER)
    if name == "stack_max_1k":
        # stack_max with each sleeve concentrated as if equity were $1,000 (section 69). The testnet copy concentrates at its own equity instead
        return dict(state=STATE_MAX_1K, targets_path=TARGETS_N, extras=_max_1k_extras, limits=LIMITS_MAX, margin_target=MARGIN_TARGET,
                    net_cap=(NET_CRYPTO_CAP, NET_XYZ_CAP), cut_order=MAX_CUT_ORDER, concentrate_equity=RULE_EQUITY_1K)
    if name == "stack_n":
        return dict(state=STATE_N, targets_path=TARGETS_N)
    if name == "stack_c":
        return dict(state=STATE_C, targets_path=TARGETS_C)
    return {}


SUMMARY = ("status", "trigger", "failed", "equity", "hedge_gap", "reason")


def hourly(limits_only: bool = False, capped: bool = False, netted: bool = False, maxed: bool = False, lab: bool = False, env=None,
           max1k: bool = False, everything: bool = False, best: bool = False, dyn: bool = False, combo: bool = False, core: bool = False, omni: bool = False) -> dict:
    """The paper runner, then, only if APEX_STACK_TESTNET names this runner, its testnet copy. A testnet fault never touches the paper book."""
    from . import stack_testnet
    name = "stack_omni" if omni else "stack_core" if core else "stack_combo" if combo else "stack_dyn" if dyn else "stack_best" if best else "stack_all" if everything else "stack_max_1k" if max1k else "stack_lab" if lab else "stack_max" if maxed else "stack_n" if netted else "stack_c" if capped else "stack"
    kw = runner_args(name)
    # omni builds on _best_extras (trend and ML among its sleeves), so its first start waits for those targets too
    if (maxed or max1k or everything or best or dyn or combo or omni) and not (Path(kw["state"]) / "last_run.json").exists() and not all(p.exists() for _, p in SLEEVES_MAX):
        return {"status": "waiting", "reason": "first start waits for the trend and ML targets, so it does not open part of the book"}
    with state_lock():                                      # waits for a fast-watch pass, so the two never write this state at once
        r = run(limits_only=limits_only, **kw)
        out = {k: r.get(k) for k in SUMMARY}
        if stack_testnet.runner(os.environ if env is None else env) == name:
            try:
                t = stack_testnet.run_testnet(name, {"state": STATE, **kw}, run, limits_only=limits_only, env=os.environ if env is None else env)
                out["testnet"] = {**{k: t.get(k) for k in SUMMARY if t.get(k) is not None}, **(t.get("testnet") or {})}
            except Exception as e:                          # ccxt and requests raise many types; the paper result stands
                out["testnet"] = {"status": "error", "reason": f"TESTNET COPY FAILED, paper only: {type(e).__name__}: {str(e)[:300]}"}
    return out


if __name__ == "__main__":
    a = argparse.ArgumentParser(description="full_stack on a paper venue. No mainnet option; the testnet copy runs only from hourly() with APEX_STACK_TESTNET set.")
    a.add_argument("--force", action="store_true")
    r = run(force=a.parse_args().force)
    print(json.dumps({k: v for k, v in r.items() if k not in ("orders", "fills")}, indent=1, default=str))
