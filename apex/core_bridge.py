"""The Rust core (rust/apex-core, module apex_core) when it is built, the existing Python when it is not. Research only: nothing
here sends an order, holds a key or opens a connection.

Why a bridge: the maker studies spend their hours in Python loops (xyz_mm ran 12 hours on 2026-11-19 and still timed out at 3 h
the run before). The Rust kernels are line-for-line ports that give the same floats, fill for fill (tests/test_core_bridge.py), so a
study's verdict does not depend on which one ran. Every function here falls back to the Python it replaces whenever the module is
missing, is switched off (APEX_RUST_CORE=0), or meets a case the Python would raise on, so nothing in APEX needs the module.

python -m apex.core_bridge            whether the module is built, and its version
python -m apex.core_bridge status     which engine decides each speed-stack kernel (Meme Shield, Jito EV, ALO maker price), and why
python -m apex.core_bridge bench      Python against Rust on one synthetic day of tape (fill simulator and depth feature)

Pieces with no Python original (the L2 book replay and the matching-engine prototype) raise RustCoreMissing without the module.

The speed-stack kernels (fast_meme_shield_eval, fast_jito_ev_lamports, fast_hl_alo_maker_price) are integer decisions with an exact
Python twin of each: the Rust runs only when the build registers the kernel and carries the Python's thresholds; every answer is the
same either way. They fail closed and send nothing.
"""
from __future__ import annotations

import json
import math
import operator
import os
import re
import sys
import time
from decimal import Context, Decimal, ROUND_DOWN, ROUND_HALF_EVEN, ROUND_HALF_UP, localcontext
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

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


# ------------------------------------------------------------------------------------------------ speed stack (Wave 26-F)
# Three hot-path decisions, each with a Rust kernel (rust/apex-core/src/speed_stack.rs) and the Python below as its exact twin: the
# same integers, the same refusals, the same text. The Rust runs only when the build has the kernel AND its whole contract (the
# version, every threshold and bit below, the Jito refusal value and the ALO precision limits) is the same text as speed_stack_contract()
# builds from the numbers here, so a stale or different wheel can never decide differently from this file. The names and values
# below are the Rust constants' own; tests/test_wave26f_rust_speed_stack_bridge.py reads speed_stack.rs and fails on any drift.
MAX_TOP10_BPS = 3_000                                 # Meme Shield: top-10 holders over 30 % of supply
MAX_DEV_HOLD_BPS = 2_000                              # deployer and cluster over 20 %
MAX_BUNDLER_BPS = 1_000                               # same-block bundle buys over 10 %
MIN_LIQUIDITY_USD_CENTS = 100_000                     # $1,000 of real liquidity (this kernel's default; the strategy table has none)
MAX_TAX_BPS = 500                                     # a 5 % transfer tax (likewise)
BPS_DENOM = 10_000                                    # a share or tax above 100 % is a bad reading
FAIL_MINT_AUTHORITY_LIVE = 1 << 0
FAIL_FREEZE_AUTHORITY_LIVE = 1 << 1
FAIL_LP_UNSECURED = 1 << 2
FAIL_TOP10_CONCENTRATION = 1 << 3
FAIL_DEV_HOLD = 1 << 4
FAIL_BUNDLER_SHARE = 1 << 5
FAIL_LIQUIDITY_LOW = 1 << 6
FAIL_TAX_HIGH = 1 << 7
FAIL_HONEYPOT = 1 << 8
FAIL_WASH = 1 << 9
FAIL_INVALID_INPUT = 1 << 31
JITO_EV_INVALID = -(1 << 127)                         # the net reported with a refusal: no real net can take it
MAX_SIG_FIGS = 36
MAX_PRICE_DECIMALS = 8
SPEED_STACK_CONTRACT_VERSION = 2                      # speed_stack.rs CONTRACT_VERSION: bumped with any change to a kernel's rules
_CONTRACT_FIELDS = ("MAX_TOP10_BPS", "MAX_DEV_HOLD_BPS", "MAX_BUNDLER_BPS", "MIN_LIQUIDITY_USD_CENTS", "MAX_TAX_BPS", "BPS_DENOM",
                    "FAIL_MINT_AUTHORITY_LIVE", "FAIL_FREEZE_AUTHORITY_LIVE", "FAIL_LP_UNSECURED", "FAIL_TOP10_CONCENTRATION", "FAIL_DEV_HOLD",
                    "FAIL_BUNDLER_SHARE", "FAIL_LIQUIDITY_LOW", "FAIL_TAX_HIGH", "FAIL_HONEYPOT", "FAIL_WASH", "FAIL_INVALID_INPUT",
                    "JITO_EV_INVALID", "MAX_SIG_FIGS", "MAX_PRICE_DECIMALS")        # speed_stack.rs `contract()`, in its order
SPEED_STACK_KERNELS = {"meme_shield": "eval_meme_shield_bitmask", "jito_ev": "eval_jito_ev_lamports", "hl_alo": "hl_alo_maker_price_str"}
_I64_DIGITS = 19                                      # digits of the largest price the fixed point holds
_U32_MAX, _U64_MAX, _I64_MAX, _I128_MAX = (1 << 32) - 1, (1 << 64) - 1, (1 << 63) - 1, (1 << 127) - 1
_contract_seen: list = [None, None, False]            # [the module last checked, the rule values it was checked against, whether they matched]


def speed_stack_contract() -> str:
    """Every rule the Rust kernels and these twins must share, as one line: the text speed_stack.rs `contract()` builds from its own
    constants. Read from this module's live values, so changing a rule here (a threshold, a bit, a precision limit) makes any build
    compiled with the old rule a mismatch."""
    values = globals()
    return f"speed_stack/{SPEED_STACK_CONTRACT_VERSION}" + "".join(f";{name}={values[name]}" for name in _CONTRACT_FIELDS)


def _contract_matches(core) -> bool:
    rules = (SPEED_STACK_CONTRACT_VERSION, *map(globals().__getitem__, _CONTRACT_FIELDS))
    if _contract_seen[0] is core and _contract_seen[1] == rules:
        return _contract_seen[2]
    try:
        contract = getattr(core, "speed_stack_contract", None)
        ok = contract is not None and contract() == speed_stack_contract()
    except Exception:
        ok = False
    _contract_seen[:] = [core, rules, ok]
    return ok


def _speed_route(kernel: str):
    """(the compiled function, "rust") when the Rust may decide, else (None, why the Python decides)."""
    if _core is None:
        return None, "python: the Rust core is not built"
    if os.environ.get(SWITCH, "1") == "0":
        return None, f"python: switched off ({SWITCH}=0)"
    fn = getattr(_core, SPEED_STACK_KERNELS[kernel], None)
    if fn is None:
        return None, "python: this build does not register the kernel"
    if not _contract_matches(_core):
        return None, "python: this build's rules differ from the Python's (stale wheel, or a rule changed here)"
    return fn, "rust"


def _safe_version() -> Optional[str]:
    try:
        return version()
    except Exception:
        return None


def hot_path_status() -> Dict[str, object]:
    """Which engine decides each speed-stack kernel right now, and why not the Rust where it is not. Reports facts, decides nothing."""
    routes = {k: _speed_route(k) for k in SPEED_STACK_KERNELS}
    return {
        "rust_built": _core is not None,
        "rust_enabled": os.environ.get(SWITCH, "1") != "0",
        "rust_version": _safe_version(),
        "kernels": {k: ("rust" if r[0] is not None else "python") for k, r in routes.items()},
        "reasons": {k: r[1] for k, r in routes.items()},
        "contract": speed_stack_contract(),
    }


def _is_flag(x) -> bool:
    return isinstance(x, (bool, np.bool_))


def _as_int(x, lo: int, hi: int) -> Optional[int]:
    """An int within [lo, hi], or None. A bool is not a number here, and neither is a float: an amount is exact or it is refused. Anything
    that will not hand over a plain int without raising (a broken __index__, an int subclass with hostile comparisons) is refused too:
    the callers that promise never to raise rely on this."""
    if _is_flag(x):
        return None
    try:
        v = int.__index__(operator.index(x))              # an exact int, whatever operator.index handed back
        return v if lo <= v <= hi else None
    except Exception:
        return None


def _meme_shield_py(mint_ok, freeze_ok, lp_ok, top10, dev, bundler, liquidity, tax, honeypot, wash) -> Tuple[bool, int]:
    mask = ((0 if mint_ok else FAIL_MINT_AUTHORITY_LIVE) | (0 if freeze_ok else FAIL_FREEZE_AUTHORITY_LIVE) | (0 if lp_ok else FAIL_LP_UNSECURED)
            | (FAIL_TOP10_CONCENTRATION if top10 > MAX_TOP10_BPS else 0) | (FAIL_DEV_HOLD if dev > MAX_DEV_HOLD_BPS else 0)
            | (FAIL_BUNDLER_SHARE if bundler > MAX_BUNDLER_BPS else 0) | (FAIL_LIQUIDITY_LOW if liquidity < MIN_LIQUIDITY_USD_CENTS else 0)
            | (FAIL_TAX_HIGH if tax > MAX_TAX_BPS else 0) | (FAIL_HONEYPOT if honeypot else 0) | (FAIL_WASH if wash else 0)
            | (FAIL_INVALID_INPUT if max(top10, dev, bundler, tax) > BPS_DENOM else 0))
    return mask == 0, mask


def fast_meme_shield_eval(mint_auth_revoked, freeze_auth_revoked, lp_burned_or_locked, top10_bps, dev_hold_bps, bundler_bps,
                          liquidity_usd_cents, tax_bps, honeypot_flag, wash_flag) -> Tuple[bool, int]:
    """Meme Shield's instant hard rejections: (passed, fail_bitmask), FAIL_* bits, passed exactly when the mask is 0 and every
    failing check listed. Shares are basis points of supply, liquidity is whole US cents. Fails closed: a flag that is not a bool, an
    amount that is not an int in range (u32 for the bps, u64 for the cents), or a share above 100 % returns (False, ...) with
    FAIL_INVALID_INPUT set (alone, for a value of the wrong type or range, as nothing else can be trusted then); it never raises."""
    flags = (mint_auth_revoked, freeze_auth_revoked, lp_burned_or_locked, honeypot_flag, wash_flag)
    amounts = (_as_int(top10_bps, 0, _U32_MAX), _as_int(dev_hold_bps, 0, _U32_MAX), _as_int(bundler_bps, 0, _U32_MAX),
               _as_int(liquidity_usd_cents, 0, _U64_MAX), _as_int(tax_bps, 0, _U32_MAX))
    if not all(map(_is_flag, flags)) or None in amounts:
        return False, FAIL_INVALID_INPUT
    mint_ok, freeze_ok, lp_ok, honeypot, wash = map(bool, flags)
    top10, dev, bundler, liquidity, tax = amounts
    fn, _ = _speed_route("meme_shield")
    if fn is not None:
        try:
            passed, mask = fn(mint_ok, freeze_ok, lp_ok, top10, dev, bundler, liquidity, tax, honeypot, wash)
            return bool(passed), int(mask)
        except Exception:
            pass                                      # the Python decides
    return _meme_shield_py(mint_ok, freeze_ok, lp_ok, top10, dev, bundler, liquidity, tax, honeypot, wash)


def fast_jito_ev_lamports(gross_edge_lamports, jito_tip_lamports, priority_fee_lamports, base_fee_lamports, min_net_lamports) -> Tuple[bool, int]:
    """A Jito bundle's (passed, net): net = gross - tip - priority - base in exact integer lamports, passed when it is strictly above
    min_net_lamports. The gross edge may be negative; the costs and the floor may not. Fails closed (never raises): a negative cost
    or floor, a value that is not an int or does not fit a signed 128-bit integer, or a net that does, returns (False, JITO_EV_INVALID)."""
    gross, tip, prio, base, floor = (_as_int(x, -(1 << 127), _I128_MAX) for x in
                                     (gross_edge_lamports, jito_tip_lamports, priority_fee_lamports, base_fee_lamports, min_net_lamports))
    if None in (gross, tip, prio, base, floor) or min(tip, prio, base, floor) < 0:
        return False, JITO_EV_INVALID
    fn, _ = _speed_route("jito_ev")
    if fn is not None:
        try:
            passed, net = fn(gross, tip, prio, base, floor)
            return bool(passed), int(net)
        except Exception:
            pass
    net = gross - tip - prio - base
    if net <= JITO_EV_INVALID:
        return False, JITO_EV_INVALID
    return net > floor, net


def _price_units(value, what: str) -> int:
    """Exact decimal text as units of 10^-8, positive, in a signed 64-bit integer (hl.rs / fixed.rs `Price::parse`)."""
    if isinstance(value, (Decimal, int)) and not _is_flag(value):
        value = str(value)
    if not isinstance(value, str):
        raise ValueError(f"{what} must be decimal text")
    number = _parse_decimal_text(value)
    with localcontext(_DECIMAL_CONTEXT):
        scaled = number.scaleb(MAX_PRICE_DECIMALS)
        if scaled != scaled.to_integral_value():
            raise ValueError(f"{what} has more than {MAX_PRICE_DECIMALS} decimals")
        units = int(scaled)
    if units <= 0:
        raise ValueError(f"{what} must be positive")
    if units > _I64_MAX:
        raise ValueError(f"{what} is out of range")
    return units


def _class_step(tick: int, decimals_step: int, sig_figs: int, digits: int) -> int:
    """The step every valid price of exactly `digits` digits (units of 10^-8) is a multiple of (speed_stack.rs `class_step`): the tick,
    the decimals cap and the figures rule, the last being 10^clamp(digits - sig_figs, 0, 8) so that a whole number is always allowed."""
    figures_step = 10 ** min(max(digits - sig_figs, 0), MAX_PRICE_DECIMALS)
    return math.lcm(tick, max(decimals_step, figures_step))


def _alo_units_py(bid: int, ask: int, is_buy: bool, tick: int, sig_figs: int, max_decimals: int) -> int:
    if ask <= bid:
        raise ValueError("best ask is not above best bid: no passive side to post on")
    if not 1 <= sig_figs <= MAX_SIG_FIGS:
        raise ValueError(f"sig_figs must be between 1 and {MAX_SIG_FIGS}")
    if not 0 <= max_decimals <= MAX_PRICE_DECIMALS:
        raise ValueError(f"max_decimals must be between 0 and {MAX_PRICE_DECIMALS}")
    decimals_step = 10 ** (MAX_PRICE_DECIMALS - max_decimals)
    if is_buy:                                            # the largest valid price at or below the bid: its own digit count, then fewer
        for digits in range(len(str(bid)), 0, -1):
            top = min(bid, 10 ** digits - 1)
            q = top - top % _class_step(tick, decimals_step, sig_figs, digits)
            if q >= 10 ** (digits - 1):
                return q
        raise ValueError("snapped price must be positive")
    for digits in range(len(str(ask)), _I64_DIGITS + 1):  # the smallest valid price at or above the ask: its digit count, then more
        bottom = max(ask, 10 ** (digits - 1))
        step = _class_step(tick, decimals_step, sig_figs, digits)
        q = bottom + (-bottom) % step
        if q < 10 ** digits:
            if q > _I64_MAX:
                raise ValueError("snapped price is out of range")
            return q
    raise ValueError("snapped price is out of range")


def _units_text(units: int) -> str:
    whole, frac = divmod(units, 10 ** MAX_PRICE_DECIMALS)
    return str(whole) if not frac else f"{whole}.{frac:0{MAX_PRICE_DECIMALS}d}".rstrip("0")


def fast_hl_alo_maker_price(best_bid, best_ask, is_buy, tick, sig_figs, max_decimals) -> str:
    """The post-only (ALO) price for a maker order, as exact decimal text. A buy joins the best bid and a sell the best ask, moved
    only as far as the venue's rules need: a multiple of `tick`, at most `max_decimals` decimals (6 - szDecimals for a perp, 8 - for
    spot), at most `sig_figs` figures (5; a whole number is always allowed). A buy moves down and a sell up, away from the spread, so
    neither can cross, and the price is the closest valid one: the largest at or below the bid, the smallest at or above the ask. Prices are decimal text (or Decimal / int), exact to 8 decimals. Raises ValueError for a book it cannot quote
    (locked, crossed, not positive), text that is not a finite exact decimal, or parameters out of range; never rounds an input."""
    if not _is_flag(is_buy):
        raise ValueError("is_buy must be a bool")
    sig, dec = _as_int(sig_figs, 0, _U32_MAX), _as_int(max_decimals, 0, _U32_MAX)
    if sig is None or dec is None:
        raise ValueError("sig_figs and max_decimals must be ints")
    texts = [str(v) if isinstance(v, (Decimal, int)) and not _is_flag(v) else v for v in (best_bid, best_ask, tick)]
    fn, _ = _speed_route("hl_alo")
    if fn is not None and all(isinstance(t, str) for t in texts):
        try:
            return fn(texts[0], texts[1], bool(is_buy), texts[2], sig, dec)
        except Exception:
            pass                                      # the Python decides, and raises its own ValueError for a real refusal
    bid, ask, step = _price_units(texts[0], "best bid"), _price_units(texts[1], "best ask"), _price_units(texts[2], "tick")
    return _units_text(_alo_units_py(bid, ask, bool(is_buy), step, sig, dec))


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
    if argv[:1] == ["status"]:
        print(json.dumps(hot_path_status(), indent=1))
        return 0
    print(json.dumps({"built": _core is not None, "in_use": available(), "version": version()}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
