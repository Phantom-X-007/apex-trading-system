"""The Rust core (rust/apex-core, module apex_core) when it is built, the existing Python when it is not. Research only: nothing
here sends an order, holds a key or opens a connection.

Why a bridge: the maker studies spend their hours in Python loops (xyz_mm ran 12 hours on 2026-11-19 and still timed out at 3 h
the run before). The Rust kernels are line-for-line ports that give the same floats, fill for fill (tests/test_core_bridge.py), so a
study's verdict does not depend on which one ran. Every function here falls back to the Python it replaces whenever the module is
missing, is switched off (APEX_RUST_CORE=0), or meets a case the Python would raise on, so nothing in APEX needs the module.

python -m apex.core_bridge            whether the module is built, and its version
python -m apex.core_bridge bench      Python against Rust on one synthetic day of tape (fill simulator and depth feature)

Pieces with no Python original (the L2 book replay and the matching-engine prototype) raise RustCoreMissing without the module.
"""
from __future__ import annotations

import json
import operator
import os
import re
import sys
import time
from decimal import Context, Decimal, ROUND_DOWN, ROUND_HALF_EVEN, ROUND_HALF_UP, localcontext
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import numpy as np
import pandas as pd

try:                                                  # built by apex/rust_build.py (the research job rust_build)
    import apex_core as _core
except ImportError:                                   # not built: every caller below uses the Python
    _core = None

SWITCH = "APEX_RUST_CORE"                             # "0" forces the Python paths
BUILD_HINT = "the Rust core is not built: queue the research job rust_build (python -m apex.rust_build)"


class RustCoreMissing(RuntimeError):
    pass


def available() -> bool:
    return _core is not None and os.environ.get(SWITCH, "1") != "0"


def version() -> Optional[str]:
    return _core.version() if _core is not None else None


def _need() -> None:
    if not available():
        raise RustCoreMissing(BUILD_HINT)


def _f8(x) -> bytes:
    return np.ascontiguousarray(np.asarray(x, dtype=float), dtype="<f8").tobytes()


def _i8(x) -> bytes:
    return np.ascontiguousarray(np.asarray(x, dtype=np.int64), dtype="<i8").tobytes()


def _sides(x) -> bytes:
    """"B" (a buyer, a bid) +1, "A" -1, anything else 0."""
    s = np.asarray(x, dtype=object)
    return np.where(s == "B", 1, np.where(s == "A", -1, 0)).astype(np.int8).tobytes()


def _flags(x) -> bytes:
    return np.asarray(x, dtype=bool).astype(np.uint8).tobytes()


def _ints(col: pd.Series) -> bool:
    return col.dtype.kind in "iu"


def _nums(*cols: pd.Series) -> bool:
    return all(c.dtype.kind in "iuf" for c in cols)


# ------------------------------------------------------------------------------------------------ Hyperliquid rounding
def _ccxt_price(px: float, sz_decimals: int, spot: bool) -> str:
    """ccxt 4.5 hyperliquid.price_to_precision without a market object (the code every APEX order path calls)."""
    from ccxt.base.decimal_to_precision import DECIMAL_PLACES, NO_PADDING, ROUND, SIGNIFICANT_DIGITS, decimal_to_precision, number_to_string
    sig = max(5, len(number_to_string(px).split(".")[0]))
    result = decimal_to_precision(px, ROUND, sig, SIGNIFICANT_DIGITS, NO_PADDING)
    return decimal_to_precision(result, ROUND, (8 if spot else 6) - sz_decimals, DECIMAL_PLACES, NO_PADDING)


def price_to_precision(px: float, sz_decimals: int, spot: bool = False) -> str:
    """The price as Hyperliquid takes it: 5 significant figures (integers always allowed), at most 6 - szDecimals decimals for
    perps, 8 - szDecimals for spot, halves away from zero, as ccxt rounds it."""
    if available():
        return _core.price_to_precision(float(px), int(sz_decimals), bool(spot))
    return _ccxt_price(float(px), int(sz_decimals), bool(spot))


def amount_to_precision(sz: float, sz_decimals: int, reduce_only: bool = False) -> str:
    """szDecimals places, halves away from zero as ccxt does; a reduce-only size is cut toward zero, so it never grows."""
    if available():
        return _core.amount_to_precision(float(sz), int(sz_decimals), bool(reduce_only))
    from ccxt.base.decimal_to_precision import DECIMAL_PLACES, NO_PADDING, ROUND, TRUNCATE, decimal_to_precision
    out = decimal_to_precision(float(sz), TRUNCATE if reduce_only else ROUND, int(sz_decimals), DECIMAL_PLACES, NO_PADDING)
    return "0" if out in ("-0", "") else out


_DECIMAL_TEXT = re.compile(r"[^\S\x1c-\x1f]*([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)[^\S\x1c-\x1f]*")
# Dec allows a 36-digit coefficient and exponents from -400 to 400. Aligning
# two such values for subtraction can require 836 digits.
_DECIMAL_CONTEXT = Context(prec=836, rounding=ROUND_HALF_EVEN, Emin=-9999, Emax=9999, clamp=0, traps=[])


def _parse_decimal_text(text: str) -> Decimal:
    match = _DECIMAL_TEXT.fullmatch(text)
    if match is None:
        raise ValueError("expected finite decimal text")
    value = Decimal(match[1], context=_DECIMAL_CONTEXT.copy())
    _, digits, exponent = value.as_tuple()
    if not value.is_finite() or len(digits) > 36 or not -400 <= exponent <= 400:
        raise ValueError("decimal text out of range")
    return value


def _size_decimals(sz_decimals: int) -> int:
    places = operator.index(sz_decimals)
    if not 0 <= places <= 8:
        raise ValueError("sz_decimals must be between 0 and 8")
    return places


def _plain_decimal(value: Decimal) -> str:
    if value.is_zero():
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def price_to_precision_str(px: str, sz_decimals: int, spot: bool = False) -> str:
    """Round exact decimal text to Hyperliquid's price precision."""
    places = _size_decimals(sz_decimals)
    if available() and hasattr(_core, "price_to_precision_str"):
        return _core.price_to_precision_str(px, places, bool(spot))
    price = _parse_decimal_text(px)
    if price <= 0:
        raise ValueError("price must be positive")
    with localcontext(_DECIMAL_CONTEXT):
        price = price.quantize(Decimal((0, (1,), min(0, price.adjusted() - 4))), rounding=ROUND_HALF_UP)
        tick = Decimal((0, (1,), places - (8 if spot else 6)))
        return _plain_decimal(price.quantize(tick, rounding=ROUND_HALF_UP))


def amount_to_precision_str(sz: str, sz_decimals: int, reduce_only: bool = False) -> str:
    """Round exact size text, cutting toward zero for reduce-only orders."""
    places = _size_decimals(sz_decimals)
    if available() and hasattr(_core, "amount_to_precision_str"):
        return _core.amount_to_precision_str(sz, places, bool(reduce_only))
    size = _parse_decimal_text(sz)
    with localcontext(_DECIMAL_CONTEXT):
        lot = Decimal((0, (1,), -places))
        return _plain_decimal(size.quantize(lot, rounding=ROUND_DOWN if reduce_only else ROUND_HALF_UP))


def margin_distance_sigma(mark: str, liq: str, sigma_1d: str, is_short: bool = True) -> str:
    """Return signed liquidation distance in daily sigma units, rounded once to 28 significant digits (ties to even)."""
    if available() and hasattr(_core, "margin_distance_sigma"):
        return _core.margin_distance_sigma(mark, liq, sigma_1d, bool(is_short))
    mark_px, liq_px, sigma = map(_parse_decimal_text, (mark, liq, sigma_1d))
    if min(mark_px, liq_px, sigma) <= 0:
        raise ValueError("mark, liquidation price and daily sigma must be positive")
    with localcontext(_DECIMAL_CONTEXT) as ctx:
        distance = liq_px - mark_px if is_short else mark_px - liq_px
        denominator = mark_px * sigma
        ctx.prec = 28
        return _plain_decimal(distance / denominator)


def notional_ok(px: str, sz: str, min_usd: int = 10) -> bool:
    """price * size >= the venue's $10 minimum, exactly (decimal strings, as the venue sends and takes them)."""
    if available():
        return _core.notional_ok(str(px), str(sz), int(min_usd))
    return Decimal(str(px)) * abs(Decimal(str(sz))) >= Decimal(int(min_usd))


# ------------------------------------------------------------------------------------------------ flow_mm (HL_EDGE 97, xyz_mm 102)
def depth_imbalance(book: pd.DataFrame, ts: np.ndarray) -> np.ndarray:
    """flow_mm._depth_imbalance: the same floats, without the per-snapshot pandas loop (most of a coin-day's time in xyz_mm)."""
    from . import flow_mm as F
    if (not available() or book is None or not len(book) or not _ints(book["time"]) or not _nums(book["px"], book["sz"])
            or np.asarray(ts).dtype.kind not in "iu"):
        return F._depth_imbalance(book, ts)
    out = _core.depth_imbalance(_i8(book["time"]), _sides(book["side"]), _f8(book["px"]), _f8(book["sz"]), _i8(ts), 60_000)
    return np.frombuffer(out, dtype="<f8").astype(float)


def flow_mm_simulate(snap: pd.DataFrame, trades: pd.DataFrame, pred: Optional[np.ndarray], threshold: float, rng: np.random.Generator,
                     maker_bp: float = None, taker_bp: float = None, variants: Sequence[str] = None, return_fills: bool = False):
    """flow_mm.simulate, same arguments, same result (and the same draws from rng). return_fills adds {variant: [(step, side, px)]}."""
    from . import flow_mm as F
    variants = F.VARIANTS if variants is None else variants
    usable = (available() and len(snap) > 0 and {"time", "px", "sz", "side"} <= set(trades.columns)
              and (not len(trades) or (_ints(trades["time"]) and _nums(trades["px"], trades["sz"]))))
    if not usable:
        res = F.simulate(snap, trades, pred, threshold, rng, maker_bp, taker_bp, variants)
        return (res, None) if return_fills else res
    state = rng.bit_generator.state                   # restored if the kernel hands back to the Python, which draws again
    tr = trades.sort_values("time")                   # the Python's own sort, so equal times keep its order
    T = snap["time"].to_numpy(np.int64)
    p = np.zeros(len(T)) if pred is None else np.asarray(pred, float)
    pull_bid, pull_ask = (p < -threshold), (p > threshold)
    rate = (pull_bid.mean() + pull_ask.mean()) / 2 if pred is not None else 0.0
    rnd_bid, rnd_ask = rng.random(len(T)) < rate, rng.random(len(T)) < rate
    arrays = [_i8(T)] + [_f8(snap[c].to_numpy(float)) for c in ("mid", "bid", "ask", "bid_sz", "ask_sz", "sigma", "fwd")]
    arrays += [_i8(tr["time"].to_numpy(np.int64)), _f8(tr["px"].to_numpy(float)), _f8(tr["sz"].to_numpy(float)), _sides(tr["side"].to_numpy()),
               _f8(p if pred is not None else np.zeros(0)), _flags(rnd_bid), _flags(rnd_ask)]
    params = (int(F.STEP_S * 1000), float(F.ORDER_USD), float(F.MAX_UNITS), float(F.GAMMA), float(F.KAPPA), float(F.TAU_S),
              float(F.MAKER_BP if maker_bp is None else maker_bp), float(F.TAKER_BP if taker_bp is None else taker_bp))
    try:
        rows = _core.flow_mm_simulate(arrays, pred is not None, float(threshold), params, [str(v) for v in variants])
    except ArithmeticError:
        rng.bit_generator.state = state
        res = F.simulate(snap, trades, pred, threshold, rng, maker_bp, taker_bp, variants)
        return (res, None) if return_fills else res
    out, fills = {}, {}
    for name, pnl, fees, notional, n_fill, markout, pnl_bp, end_units, log in rows:
        out[name] = {"pnl": pnl, "fees": fees, "notional": notional, "fills": n_fill, "markout_30s_bp": markout,
                     "pnl_bp": pnl_bp, "end_units": end_units}
        fills[name] = [(int(k), int(s), float(x)) for k, s, x in log]
    return (out, fills) if return_fills else out


# ------------------------------------------------------------------------------------------------ maker_exec (251)
def _market_arrays(m) -> List[bytes]:
    cached = getattr(m, "_apex_core_arrays", None)
    if cached is not None:
        return cached
    b, t = m.bbo, m.trades
    k = m.book if m.book is not None and len(m.book) else pd.DataFrame({"time": np.zeros(0, np.int64), "side": [], "px": [], "sz": []})
    arrays = [_i8(b["time"]), _f8(b["bid"]), _f8(b["ask"]), _f8(b["bid_sz"]), _f8(b["ask_sz"]),
              _i8(t["time"]) if len(t) else _i8([]), _f8(t["px"]) if len(t) else _f8([]), _f8(t["sz"]) if len(t) else _f8([]),
              _sides(t["side"]) if len(t) else b"", _i8(k["time"]), _sides(k["side"]), _f8(k["px"]), _f8(k["sz"])]
    m._apex_core_arrays = arrays
    return arrays


def _maker_ok(m) -> bool:
    cached = getattr(m, "_apex_core_ok", None)
    if cached is None:
        cached = m._apex_core_ok = _maker_check(m)
    return cached


def _maker_check(m) -> bool:
    k = m.book
    if not (_ints(m.bbo["time"]) and (not len(m.trades) or _ints(m.trades["time"]))):
        return False
    if k is not None and len(k):
        # one row per (time, side, level): with repeats the Python's unstable sort decides the order, which cannot be copied
        return _ints(k["time"]) and not k.duplicated(subset=["time", "side", "level"]).any()
    return True


def maker_simulate(m, t0: int, side: int, qty: float, policy: str) -> Optional[dict]:
    """maker_exec.simulate, same arguments, same row."""
    from . import maker_exec as ME
    if not available() or not _maker_ok(m):
        return ME.simulate(m, t0, side, qty, policy)
    p = ME.POLICIES[policy]
    r = _core.maker_simulate(_market_arrays(m), float(m.tick), int(t0), int(side), float(qty),
                             (bool(p["taker"]), int(p["cross_ms"]), bool(p["inside"])),
                             (int(ME.REQUOTE_MS), int(ME.MAX_BBO_AGE_MS), int(ME.BOOK_MAX_AGE_MS), float(ME.PERP_MAKER_BP), float(ME.PERP_TAKER_BP)))
    if r is None:
        return None
    parts, numpy_kinds, t_fill, passive, crossed, mid0 = r
    # _row adds the parts with sum(), which treats float and numpy float64 differently (3.12+): give each value the Python's type
    typed = [(np.float64(a) if na else a, np.float64(b) if nb else b, f) for (a, b, f), (na, nb) in zip(parts, numpy_kinds)]
    return ME._row(m, policy, side, qty, mid0, t0, typed, t_fill, passive_qty=passive, crossed=crossed)


# ------------------------------------------------------------------------------------------------ Rust only
def replay_book(paths: Sequence[Path], max_gap_ms: int = 30_000) -> dict:
    """The recorded book tape (data/hl/tape/book hours, in order) replayed into one L2 book per coin: gaps and out-of-order
    snapshots marked, and a state hash that is the same for the same files on every machine."""
    _need()
    from .tape_io import csv_bytes
    return json.loads(_core.replay_book([csv_bytes(p) for p in paths], int(max_gap_ms)))


def replay_book_day(root: Path, day: str, max_gap_ms: int = 30_000) -> dict:
    from .tape_io import hour_paths
    return replay_book(hour_paths(root, "book", day), max_gap_ms)


def engine_replay(spec: dict, commands: Sequence[dict], audit: bool = False) -> dict:
    """The matching-engine prototype over a command log ({"seq": n, "op": ...} each). Returns the state hash and every outcome."""
    _need()
    return json.loads(_core.engine_replay(json.dumps(spec), "\n".join(json.dumps(c) for c in commands), bool(audit)))


# ------------------------------------------------------------------------------------------------ the synthetic tape and the bench
def synthetic_day(seconds: int = 86_400, seed: int = 0, t0: int = 1_763_000_000_000, px0: float = 100.0, tick: float = 0.01):
    """bbo each second, two trades a second, a 20-level book every 10 s: the recorder's shape, with nothing real in it."""
    rng = np.random.default_rng(seed)
    mid = np.round((px0 + rng.normal(0, 0.02, seconds).cumsum()) / tick) * tick
    t = t0 + np.arange(seconds, dtype=np.int64) * 1000
    bid = np.round(np.round((mid - tick * rng.integers(1, 4, seconds) / 2) / tick) * tick, 2)
    ask = np.round(bid + tick * rng.integers(1, 4, seconds), 2)
    bbo = pd.DataFrame({"time": t, "coin": "X", "bid": bid, "bid_sz": rng.integers(1, 50, seconds).astype(float), "ask": ask,
                        "ask_sz": rng.integers(1, 50, seconds).astype(float)})
    n = seconds * 2
    tt = np.sort(t0 + rng.integers(0, seconds * 1000, n))
    i = np.clip((tt - t0) // 1000, 0, seconds - 1)
    side = np.where(rng.random(n) < 0.5, "B", "A")
    off = np.maximum(rng.integers(-1, 2, n), 0) * tick
    px = np.round(np.where(side == "B", ask[i] + off, bid[i] - off), 2)
    trades = pd.DataFrame({"time": tt, "coin": "X", "side": side, "px": px, "sz": np.round(rng.exponential(5, n), 2), "tid": np.arange(n)})
    k = np.arange(0, seconds, 10)
    lv = np.arange(20)
    rows = []
    for s, base, sgn in (("B", bid[k], -1), ("A", ask[k], 1)):
        rows.append(pd.DataFrame({"time": np.repeat(t[k], 20), "coin": "X", "side": s, "level": np.tile(lv, len(k)),
                                  "px": np.round(np.repeat(base, 20) + sgn * np.tile(lv, len(k)) * tick, 2),
                                  "sz": rng.integers(1, 100, len(k) * 20).astype(float), "n": 1}))
    book = pd.concat(rows).sort_values(["time", "side"], ascending=[True, False], kind="stable").reset_index(drop=True)
    return bbo, trades, book


def bench(seconds: int = 86_400) -> Dict[str, float]:
    """Seconds per synthetic coin-day, Python against Rust, on the same inputs (and a check that the results are identical)."""
    from . import flow_mm as F
    bbo, tr, bk = synthetic_day(seconds)
    snap = F.snapshots(bbo, tr, bk)
    pred = np.random.default_rng(1).normal(0, 1, len(snap))
    out = {"decisions": float(len(snap)), "trades": float(len(tr)), "book_rows": float(len(bk))}
    a = time.perf_counter()
    py_res = F.simulate(snap, tr, pred, 1.0, np.random.default_rng(2))
    out["fill_sim_python_s"] = time.perf_counter() - a
    a = time.perf_counter()
    py_di = F._depth_imbalance(bk, snap["time"].to_numpy())
    out["depth_python_s"] = time.perf_counter() - a
    if available():
        a = time.perf_counter()
        rs_res = flow_mm_simulate(snap, tr, pred, 1.0, np.random.default_rng(2))
        out["fill_sim_rust_s"] = time.perf_counter() - a
        a = time.perf_counter()
        rs_di = depth_imbalance(bk, snap["time"].to_numpy())
        out["depth_rust_s"] = time.perf_counter() - a
        same = json.dumps(py_res, sort_keys=True, default=float) == json.dumps(rs_res, sort_keys=True, default=float)
        out["identical"] = float(same and np.array_equal(py_di, rs_di))
    return out


def main(argv: Optional[Sequence[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["bench"]:
        print(json.dumps(bench(), indent=1))
        return 0
    print(json.dumps({"built": _core is not None, "in_use": available(), "version": version()}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
