"""One Hyperliquid request budget shared by every APEX process on this machine.

The venue allows 1,200 weight a minute per IP on its REST API (info and exchange together). Each loop paced itself as if it had the
whole of that: the ledger (1.1 s, about 1,150 a minute), hl_shadow (1.5 s), the xyz refresh (1.3 s), the paper tick's burst, wallet_book
and the Control Center's desk rebuilds. Run together they went past it, and a 429 then landed on whichever request came next, a limit
check as easily as a backfill. Here they draw from one token bucket kept in a small file under a file lock, so the processes see one budget.

  acquire(weight, priority)   before each request. priority="trade" is for mainnet and testnet orders and the limit reads: it never waits
                              and may overdraw. No trading path calls it yet (stack_exec, mainnet, the testnet loop and the app are
                              unmetered): until they do, their traffic is protected only by the CAPACITY - PER_MIN = 200 a minute this
                              bucket never hands out. Research and backfill callers ("research", the default) keep RESERVE spare for
                              trade and wait, or with block=False yield (return False) so the caller can come back later.
  charge(weight)              after a response, for the weight the venue adds per item returned (candles, funding rows, fills).
  info_weight(body), items_weight(body, n), exchange_weight(n)
                              Hyperliquid's published request weights (docs: API > Rate limits and user limits).

Faults: priority="trade" fails OPEN (a broken or locked budget file never blocks a limit check or an order). Research fails SLOW: it
waits the request's share of the minute budget and goes on, so a broken file paces it as if it were alone. Only lock contention is waited
out; any other fault with the file (no lock support, a permission or disk error) marks it broken for BROKEN_HOLD_S, without retrying.
APEX_RATELIMIT=off turns the bucket off (every call returns at once); APEX_RATELIMIT_DIR moves its files.
"""
from __future__ import annotations

import errno
import json
import math
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

from .fsutil import replace_retry

DIR = Path(os.environ.get("APEX_RATELIMIT_DIR") or Path(__file__).resolve().parents[1] / "state" / "ratelimit")
CAPACITY = 1200.0             # Hyperliquid: 1,200 weight a minute per IP, REST info and exchange requests together
PER_MIN = 1000.0              # what this bucket refills a minute: 200 left over for callers not yet metered (stack_exec, mainnet, the app)
RESERVE = 300.0               # research and backfill never take the bucket below this: it is kept for priority="trade"
DEBT_FLOOR = -CAPACITY        # trade may overdraw this far; research then waits until the bucket is back over RESERVE
MAX_WAIT_S = 300.0            # a research caller that has waited this long goes ahead (fail slow, never stuck)
LOCK_WAIT_S = {"trade": 0.25, "research": 5.0}      # how long a caller waits for the file lock before treating the file as broken
SLEEP_CAP_S = 5.0             # longest single sleep while waiting, so a refill or a released lock is seen soon
BROKEN_HOLD_S = 60.0          # a budget file that failed other than by contention is not tried again for this long

# Request weights, as published. Info requests: 2 for these, 60 for userRole, 20 for every other documented type. Some info types add
# weight per items returned: 1 per 20 items, and for candleSnapshot 1 per 60. Exchange requests: 1 + floor(batch length / 40).
INFO_2 = frozenset({"l2Book", "allMids", "clearinghouseState", "orderStatus", "spotClearinghouseState", "exchangeStatus"})
INFO_60 = frozenset({"userRole"})
INFO_DEFAULT = 20
PER_ITEMS = {"candleSnapshot": 60, "recentTrades": 20, "historicalOrders": 20, "userFills": 20, "userFillsByTime": 20, "fundingHistory": 20,
             "userFunding": 20, "nonUserFundingUpdates": 20, "twapHistory": 20, "userTwapSliceFills": 20, "userTwapSliceFillsByTime": 20,
             "delegatorHistory": 20, "delegatorRewards": 20, "validatorStats": 20}

_THREADS = threading.Lock()
_BROKEN: dict = {}            # lock file -> time.monotonic() until which its file counts as broken


class Broken(Exception):
    """The budget file could not be locked, read or written in time."""


def info_weight(body: Optional[dict]) -> int:
    kind = (body or {}).get("type")
    return 2 if kind in INFO_2 else 60 if kind in INFO_60 else INFO_DEFAULT


def items_weight(body: Optional[dict], n: int) -> int:
    per = PER_ITEMS.get((body or {}).get("type"))
    return int(math.ceil(n / per)) if per and n > 0 else 0


def exchange_weight(n_actions: int = 1) -> int:
    return 1 + max(0, int(n_actions)) // 40


def bucket_for(url: str) -> str:
    return "testnet" if "testnet" in (url or "") else "mainnet"


def off() -> bool:
    return os.environ.get("APEX_RATELIMIT", "").strip().lower() in ("off", "0", "no", "false")


def _paths(bucket: str):
    d = Path(DIR)
    return d / f"hl_{bucket}.json", d / f"hl_{bucket}.lock"


CONTENDED = {errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES, getattr(errno, "EDEADLOCK", errno.EDEADLK), errno.EDEADLK}


def _lock(f, wait_s: float) -> None:
    """Waits out another holder (flock: EWOULDBLOCK/EAGAIN; msvcrt: EACCES/EDEADLOCK) up to wait_s. Any other error is a broken file at once."""
    deadline = time.monotonic() + wait_s
    while True:
        try:
            if os.name == "nt":
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError as e:
            if e.errno not in CONTENDED:
                raise Broken(f"budget file cannot be locked: {e.strerror or type(e).__name__}") from e
            if time.monotonic() >= deadline:
                raise Broken("budget file locked")
            time.sleep(0.01)


def _unlock(f) -> None:
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass                                          # closing the file releases it anyway


@contextmanager
def _state(bucket: str, wait_s: float) -> Iterator[dict]:
    """The bucket as {"tokens", "at"} (wall clock, shared by processes), refilled to now, under the lock; saved on a clean exit."""
    data, lock = _paths(bucket)
    if _BROKEN.get(str(lock), 0.0) > time.monotonic():
        raise Broken("budget file broken a moment ago")
    if not _THREADS.acquire(timeout=wait_s):
        raise Broken("budget busy in this process")
    try:
        try:
            data.parent.mkdir(parents=True, exist_ok=True)
            f = open(lock, "a+b")
        except OSError as e:
            _BROKEN[str(lock)] = time.monotonic() + BROKEN_HOLD_S
            raise Broken(f"budget file: {type(e).__name__}") from e
        try:
            try:
                _lock(f, wait_s)
            except Broken as e:
                if not isinstance(e.__cause__, OSError):
                    raise                                     # contention: the file is fine
                _BROKEN[str(lock)] = time.monotonic() + BROKEN_HOLD_S
                raise
            try:
                now = time.time()
                try:
                    s = json.loads(data.read_text(encoding="utf-8"))
                    tokens, at = float(s["tokens"]), float(s["at"])
                    if not (math.isfinite(tokens) and math.isfinite(at)):
                        raise ValueError("not finite")
                except FileNotFoundError:
                    tokens, at = CAPACITY, now
                except (ValueError, KeyError, TypeError):    # a torn or edited file starts again at the reserve, not full
                    tokens, at = RESERVE, now
                tokens, at = min(max(tokens, DEBT_FLOOR), CAPACITY), min(at, now)      # a hand-edited or skewed file stays in range
                st = {"tokens": min(CAPACITY, tokens + (now - at) * PER_MIN / 60.0), "at": now}
                yield st
                tmp = data.with_suffix(f".{os.getpid()}.tmp")
                tmp.write_text(json.dumps({"tokens": round(st["tokens"], 3), "at": st["at"]}, allow_nan=False), encoding="utf-8")
                replace_retry(tmp, data, tries=10)
            except OSError as e:
                _BROKEN[str(lock)] = time.monotonic() + BROKEN_HOLD_S
                raise Broken(f"budget file: {type(e).__name__}") from e
            finally:
                _unlock(f)
        finally:
            f.close()
    finally:
        _THREADS.release()


def _alone_s(weight: float) -> float:
    """This request's share of the minute budget: the pace a caller keeps when it cannot see the others."""
    return weight * 60.0 / PER_MIN


def acquire(weight: float, priority: str = "research", bucket: str = "mainnet", block: bool = True, max_wait: float = MAX_WAIT_S,
            sleep=None) -> bool:
    """Takes `weight` from the shared budget before a request. True: go ahead. False: research only, when block=False and the budget is
    short (yield: try later), or when it waited max_wait (it goes ahead anyway, the caller may). priority="trade" always returns True at once."""
    trade = priority == "trade"
    try:
        w = float("nan") if isinstance(weight, bool) else float(weight)
    except (TypeError, ValueError, OverflowError):
        w = float("nan")
    if not math.isfinite(w):
        return trade
    if w <= 0 or off():
        return True
    weight = w
    sleep = sleep or time.sleep
    need = min(weight, CAPACITY - RESERVE)          # a request larger than the spare budget still gets through once it is all there
    deadline = time.monotonic() + max_wait
    while True:
        try:
            with _state(bucket, LOCK_WAIT_S["trade" if trade else "research"]) as st:
                if trade:
                    st["tokens"] = max(st["tokens"] - weight, DEBT_FLOOR)
                    return True
                if st["tokens"] - need >= RESERVE:
                    st["tokens"] -= weight
                    return True
                short = RESERVE + need - st["tokens"]
        except Broken:
            if trade:
                return True                                 # fail open: the budget file never stops a limit check or an order
            sleep(_alone_s(weight))                         # fail slow: pace as if alone
            return True
        if not block:
            return False
        left = deadline - time.monotonic()
        if not (left > 0):
            return False
        sleep(min(short * 60.0 / PER_MIN, SLEEP_CAP_S, left))


def charge(weight: float, priority: str = "research", bucket: str = "mainnet") -> None:
    """Records weight already spent (the per-item weight the venue counts after it answers). Never waits; a broken file is ignored."""
    try:
        w = float("nan") if isinstance(weight, bool) else float(weight)
    except (TypeError, ValueError, OverflowError):
        return
    if not math.isfinite(w) or w <= 0 or off():
        return
    try:
        with _state(bucket, LOCK_WAIT_S["trade"]) as st:
            st["tokens"] = max(st["tokens"] - w, DEBT_FLOOR)
    except Broken:
        pass


def charge_items(body: Optional[dict], payload: Any, priority: str = "research", bucket: str = "mainnet") -> None:
    """charge() for a parsed info answer: the items it returned, where the type is counted per item."""
    if (body or {}).get("type") in PER_ITEMS and isinstance(payload, list):
        charge(items_weight(body, len(payload)), priority, bucket)


def level(bucket: str = "mainnet") -> Optional[float]:
    """The budget left now, or None when the file cannot be read. For status displays."""
    try:
        with _state(bucket, LOCK_WAIT_S["trade"]) as st:
            return float(st["tokens"])
    except Broken:
        return None
