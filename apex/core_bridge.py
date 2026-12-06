"""The Rust core (rust/apex-core, module apex_core) when it is built, the existing Python when it is not. Research only: nothing
here sends an order, holds a key or opens a connection.

Why a bridge: the maker studies spend their hours in Python loops (xyz_mm ran 12 hours on 2026-11-19 and still timed out at 3 h
the run before). The Rust kernels are line-for-line ports that give the same floats, fill for fill (tests/test_core_bridge.py), so a
study's verdict does not depend on which one ran. The bridge defaults to Python fallback when the native module is missing,
disabled (APEX_RUST_CORE=0), or raises. Every kernel family (speed stack, Solana AMM, multi-chain AMM, fleet, stage) honors
APEX_RUST_CORE=strict. Speed-stack decisions, DLMM quotes and cycle borrows also accept require_rust=True. A loaded build must also
pass a known-answer self-test per kernel before it decides (see "build self-test" below).

python -m apex.core_bridge            whether the module is built, and its version
python -m apex.core_bridge status     which engine decides each speed-stack kernel (Meme Shield, Jito EV, ALO maker price) and each
                                      Solana AMM kernel (CLMM, DLMM, CPMM quotes, cycle prescreen, cycle borrow), and why
python -m apex.core_bridge bench      Python against Rust on one synthetic day of tape (fill simulator and depth feature)

Pieces with no Python original (the L2 book replay and the matching-engine prototype) raise RustCoreMissing without the module.

The speed-stack kernels (fast_meme_shield_eval, fast_jito_ev_lamports, fast_hl_alo_maker_price) are integer decisions with an exact
Python twin of each: the Rust runs only when the build registers the kernel and carries the Python's thresholds; every answer is the
same either way. They fail closed and send nothing.

The Solana AMM kernels (fast_clmm_multi_tick_quote, fast_dlmm_bin_quote, fast_cpmm_quote, fast_cycle_fee_prescreen,
fast_optimal_cycle_borrow) follow the same rule with their own contract (solana_amm_contract): exact integer quotes and a cycle's
best flash borrow, bit for bit the same from the Rust and from the plain-int Python twin. They quote; they send nothing.

The fleet kernels (fast_erc4626_pendle_quote, fast_pga_nash_tip_wei, fast_hypercore_evm_arb_quote) follow the same rule with
their own contract (fleet_kernels_contract): OpenZeppelin ERC-4626 previews with Pendle PT yield and Pyth/Chainlink lag edge, a
Priority Gas Auction Tullock-Nash tip, and a HyperCore vs HyperEVM basis pricer. They decide nothing and send nothing.

The stage kernels (fast_sor_optimal_split, fast_center_book_netting, fast_options_bs_svi_greeks, fast_clmm_univ3_range_math,
fast_pred_dutch_book_kelly) follow the same rule with their own contract (stage_kernels_contract): a smart-order-router split,
center-book netting, Black-Scholes on an SVI smile (deterministic float, bit-identical twin), Uniswap V3/V4 range math and a
prediction-market Dutch book with fractional Kelly. They price and size; they send nothing.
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


# ------------------------------------------------------------------------------------------------ kernel routes, resolved once
# Every kernel family below (speed stack, Solana AMM, multi-chain AMM, fleet, stage) decides per kernel whether the Rust or the Python
# twin answers. That answer depends only on the module object (_core), whether APEX_RUST_CORE is "0", and the family's contract
# rules, so it is resolved once and kept in _ROUTES. A hit costs one env read and one dict lookup instead of the getattr, the
# rules tuple and the contract compare on every call (W61 P11). The entry is re-resolved when _core is a different object or the
# switch flips, and the whole cache is dropped whenever any attribute of this module is written or deleted (a test swapping _core,
# a rule constant changed: see _BridgeModule), so the route is always the one the uncached check would give. Each write also bumps
# _ROUTES_GEN; a resolve that a write overtook (read the generation, resolve, store, re-check) leaves nothing cached.
_ROUTES: Dict[Tuple[str, str], tuple] = {}            # (family, kernel) -> (_core resolved for, switched off, route, default route)
_ROUTES_GEN = [0]                                     # bumped on every module attribute write/delete (_BridgeModule)
# Kernels whose non-strict wrapper default is the Python twin even when the Rust may decide. EMPTY: measured (W61 P11,
# apex/latency_bench.py) the twin is faster for jito_ev (1.56 against 1.89 us), meme_shield (1.93 / 2.13) and cpmm_quote
# (2.98 / 3.34), but a twin default makes hot_path_status() report "python" for them, which fails the readiness gates that require
# the 13 native kernels (apex/pre_account_readiness_verifier.py, apex/zero_cap_4chain_deployment_harness.py). The twin default is
# deferred to a PR that also updates those consumers. When non-empty: strict mode (APEX_RUST_CORE=strict, require_rust=True) still
# runs the Rust, _speed_route/_amm_route still hand out the compiled function, and hot_path_status() reports TWIN_FASTER_REASON.
TWIN_FASTER: frozenset = frozenset()
TWIN_FASTER_REASON = "python: the exact twin is measured faster than the Rust call (W61 P11); strict mode still runs the Rust"


class _BridgeModule(type(sys)):
    """This module's own type: writing or deleting any of its attributes drops the resolved kernel routes."""

    def __setattr__(self, name, value):
        super().__setattr__(name, value)
        _ROUTES_GEN[0] += 1
        _ROUTES.clear()

    def __delattr__(self, name):
        super().__delattr__(name)
        _ROUTES_GEN[0] += 1
        _ROUTES.clear()


sys.modules[__name__].__class__ = _BridgeModule


def _resolve_route(core, off: bool, kernels: Dict[str, str], kernel: str, matches):
    """(the compiled function, "rust") when the Rust may decide, else (None, why the Python decides): the uncached check, in its
    original order (built, switched on, the kernel registered, the family's contract the same text)."""
    if core is None:
        return None, "python: the Rust core is not built"
    if off:
        return None, f"python: switched off ({SWITCH}=0)"
    fn = getattr(core, kernels[kernel], None)
    if fn is None:
        return None, "python: this build does not register the kernel"
    if not matches(core):
        return None, "python: this build's rules differ from the Python's (stale wheel, or a rule changed here)"
    return fn, "rust"


def _route(family: str, kernel: str, switch: Optional[str], kernels: Dict[str, str], matches, default: bool = False):
    """_resolve_route for one kernel, from _ROUTES when it was resolved for this same _core and switch state. default=True gives
    the route a non-strict wrapper takes: the same, except the twin for a TWIN_FASTER kernel."""
    key = (family, kernel)
    gen = _ROUTES_GEN[0]                              # read before _core: a write after this point invalidates what we resolve
    core, off = _core, switch == "0"
    hit = _ROUTES.get(key)
    if hit is None or hit[0] is not core or hit[1] is not off:
        route = _resolve_route(core, off, kernels, kernel, matches)
        if route[0] is not None and isinstance(core, type(sys)) and not _self_test_passes(family, kernel, kernels[kernel], route[0]):
            route = (None, SELF_TEST_REASON)          # a loaded build that answers its known-answer vector differently (R-232)
        preferred = (None, TWIN_FASTER_REASON) if route[0] is not None and key in TWIN_FASTER else route
        hit = _ROUTES[key] = (core, off, route, preferred)
        if _ROUTES_GEN[0] != gen:                     # a module write raced this resolve: answer this call, cache nothing
            _ROUTES.pop(key, None)
    return hit[3] if default else hit[2]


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


def _notional_units(text: str, what: str) -> int:
    """Decimal text as exact units of 10^-8, refused (ValueError) exactly where fixed.rs Price/Qty::parse refuses it (not finite
    decimal text, over 36 figures or an exponent beyond +-400, more than 8 decimals, beyond i64), and when negative (W67 R-238)."""
    sign, digits, exponent = _parse_decimal_text(text).as_tuple()
    mant, shift = int("".join(map(str, digits))) * (-1 if sign else 1), exponent + 8
    if shift > 30:                                    # to_units: out of range even for a zero mantissa
        raise ValueError(f"{what} is out of range")
    if shift < 0 and mant % 10 ** -shift:
        raise ValueError(f"{what} has more than 8 decimals")
    units = mant * 10 ** shift if shift >= 0 else mant // 10 ** -shift
    if not _I64_MIN <= units <= _I64_MAX:
        raise ValueError(f"{what} is out of range")
    if units < 0:
        raise ValueError(f"{what} must not be negative")
    return units


def notional_ok(px: str, sz: str, min_usd: int = 10) -> bool:
    """price * size >= the venue's $10 minimum, exactly (decimal strings, as the venue sends and takes them). The Rust and the
    Python refuse the same inputs (W67 R-238): both are checked here first (_notional_units: not finite decimal text, more than 8
    decimals, negative, beyond the 64-bit fixed point; min_usd beyond i64), so each engine only answers what both accept."""
    px_text, sz_text, floor = str(px), str(sz), int(min_usd)
    px_units, sz_units = _notional_units(px_text, "price"), _notional_units(sz_text, "size")
    if not _I64_MIN <= floor <= _I64_MAX:
        raise ValueError("min_usd is out of range")
    native = getattr(_core, "notional_ok", None) if available() else None
    if native is not None:
        try:
            return bool(native(px_text, sz_text, floor))
        except Exception as exc:
            if os.environ.get(SWITCH) == "strict":
                raise
            _log_native_fallback("notional_ok", exc)
    return px_units * sz_units >= floor * 10 ** 16    # hl.rs notional_ok: units of 10^-8 on both sides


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
    """(the compiled function, "rust") when the Rust may decide, else (None, why the Python decides), resolved once (_route)."""
    return _route("speed", kernel, os.environ.get(SWITCH), SPEED_STACK_KERNELS, _contract_matches)


def _speed_native(kernel: str, require_rust: bool):
    switch = os.environ.get(SWITCH)                   # read once: it decides both strict mode and the route
    strict = _amm_flag(require_rust, "require_rust") or switch == "strict"
    fn, reason = _route("speed", kernel, switch, SPEED_STACK_KERNELS, _contract_matches, not strict)
    if strict and fn is None:
        raise RustCoreMissing(f"{SPEED_STACK_KERNELS[kernel]}: {reason.removeprefix('python: ')}")
    return fn, strict


def _log_native_fallback(name: str, exc: Exception) -> None:
    import logging

    logging.getLogger(__name__).warning("%s failed in Rust; using Python", name, exc_info=exc)


def _log_speed_fallback(kernel: str, exc: Exception) -> None:
    _log_native_fallback(SPEED_STACK_KERNELS[kernel], exc)


def _safe_version() -> Optional[str]:
    try:
        return version()
    except Exception:
        return None


def hot_path_status() -> Dict[str, object]:
    """Which engine decides each speed-stack kernel right now, and why not the Rust where it is not; the Solana AMM, multi-chain
    AMM, fleet and stage kernels likewise, under "solana_amm", "multichain_amm", "fleet_kernels" and "stage_kernels". Reports
    facts, decides nothing."""
    switch = os.environ.get(SWITCH)
    routes = {k: _route("speed", k, switch, SPEED_STACK_KERNELS, _contract_matches, switch != "strict") for k in SPEED_STACK_KERNELS}
    return {
        "rust_built": _core is not None,
        "rust_enabled": os.environ.get(SWITCH, "1") != "0",
        "rust_version": _safe_version(),
        "kernels": {k: ("rust" if r[0] is not None else "python") for k, r in routes.items()},
        "reasons": {k: r[1] for k, r in routes.items()},
        "contract": speed_stack_contract(),
        "solana_amm": _solana_amm_status(),
        "multichain_amm": _multichain_amm_status(),
        "fleet_kernels": _fleet_kernels_status(),
        "stage_kernels": _stage_kernels_status(),
    }


def _solana_amm_status() -> Dict[str, object]:
    """The same report for the Solana AMM kernels (Wave 27), checked against their own contract."""
    switch = os.environ.get(SWITCH)
    routes = {k: _route("solana_amm", k, switch, SOLANA_AMM_KERNELS, _amm_contract_matches, switch != "strict")
              for k in SOLANA_AMM_KERNELS}
    return {
        "kernels": {k: ("rust" if r[0] is not None else "python") for k, r in routes.items()},
        "reasons": {k: r[1] for k, r in routes.items()},
        "contract": solana_amm_contract(),
    }


def _multichain_amm_status() -> Dict[str, object]:
    """The same report for the unified multi-chain AMM kernels (Wave 28-E), checked against their own contract."""
    routes = {k: _mc_route(k) for k in MULTICHAIN_AMM_KERNELS}
    return {
        "kernels": {k: ("rust" if r[0] is not None else "python") for k, r in routes.items()},
        "reasons": {k: r[1] for k, r in routes.items()},
        "contract": multichain_amm_contract(),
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
                          liquidity_usd_cents, tax_bps, honeypot_flag, wash_flag, *, require_rust=False) -> Tuple[bool, int]:
    """Meme Shield's instant hard rejections: (passed, fail_bitmask), FAIL_* bits, passed exactly when the mask is 0 and every
    failing check listed. Shares are basis points of supply, liquidity is whole US cents. Fails closed: a flag that is not a bool, an
    amount that is not an int in range (u32 for the bps, u64 for the cents), or a share above 100 % returns (False, ...) with
    FAIL_INVALID_INPUT set (alone, for a value of the wrong type or range). Strict mode raises on native failure or unavailability."""
    fn, strict = _speed_native("meme_shield", require_rust)
    flags = (mint_auth_revoked, freeze_auth_revoked, lp_burned_or_locked, honeypot_flag, wash_flag)
    amounts = (_as_int(top10_bps, 0, _U32_MAX), _as_int(dev_hold_bps, 0, _U32_MAX), _as_int(bundler_bps, 0, _U32_MAX),
               _as_int(liquidity_usd_cents, 0, _U64_MAX), _as_int(tax_bps, 0, _U32_MAX))
    if not all(map(_is_flag, flags)) or None in amounts:
        return False, FAIL_INVALID_INPUT
    mint_ok, freeze_ok, lp_ok, honeypot, wash = map(bool, flags)
    top10, dev, bundler, liquidity, tax = amounts
    if fn is not None:
        try:
            passed, mask = fn(mint_ok, freeze_ok, lp_ok, top10, dev, bundler, liquidity, tax, honeypot, wash)
            return bool(passed), int(mask)
        except Exception as exc:
            if strict:
                raise
            _log_speed_fallback("meme_shield", exc)
    return _meme_shield_py(mint_ok, freeze_ok, lp_ok, top10, dev, bundler, liquidity, tax, honeypot, wash)


def fast_jito_ev_lamports(gross_edge_lamports, jito_tip_lamports, priority_fee_lamports, base_fee_lamports, min_net_lamports,
                          *, require_rust=False) -> Tuple[bool, int]:
    """A Jito bundle's (passed, net): net = gross - tip - priority - base in exact integer lamports, passed when it is strictly above
    min_net_lamports. Invalid or overflowing inputs return (False, JITO_EV_INVALID). Strict mode raises on native failure or
    unavailability."""
    fn, strict = _speed_native("jito_ev", require_rust)
    gross, tip, prio, base, floor = (_as_int(x, -(1 << 127), _I128_MAX) for x in
                                     (gross_edge_lamports, jito_tip_lamports, priority_fee_lamports, base_fee_lamports, min_net_lamports))
    if None in (gross, tip, prio, base, floor) or min(tip, prio, base, floor) < 0:
        return False, JITO_EV_INVALID
    if fn is not None:
        try:
            passed, net = fn(gross, tip, prio, base, floor)
            return bool(passed), int(net)
        except Exception as exc:
            if strict:
                raise
            _log_speed_fallback("jito_ev", exc)
    return _jito_ev_py(gross, tip, prio, base, floor)


def _jito_ev_py(gross: int, tip: int, prio: int, base: int, floor: int) -> Tuple[bool, int]:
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


def fast_hl_alo_maker_price(best_bid, best_ask, is_buy, tick, sig_figs, max_decimals, *, require_rust=False) -> str:
    """The post-only (ALO) price for a maker order, as exact decimal text. A buy joins the best bid and a sell the best ask, moved
    only as far as the venue's rules need: a multiple of `tick`, at most `max_decimals` decimals (6 - szDecimals for a perp, 8 - for
    spot), at most `sig_figs` figures (5; a whole number is always allowed). A buy moves down and a sell up, away from the spread, so
    neither can cross, and the price is the closest valid one: the largest at or below the bid, the smallest at or above the ask. Prices are decimal text (or Decimal / int), exact to 8 decimals. Raises ValueError for a book it cannot quote
    (locked, crossed, not positive), text that is not a finite exact decimal, or parameters out of range; never rounds an input."""
    fn, strict = _speed_native("hl_alo", require_rust)
    if not _is_flag(is_buy):
        raise ValueError("is_buy must be a bool")
    sig, dec = _as_int(sig_figs, 0, _U32_MAX), _as_int(max_decimals, 0, _U32_MAX)
    if sig is None or dec is None:
        raise ValueError("sig_figs and max_decimals must be ints")
    texts = [str(v) if isinstance(v, (Decimal, int)) and not _is_flag(v) else v for v in (best_bid, best_ask, tick)]
    native_refusal = None
    if fn is not None and all(isinstance(t, str) for t in texts):
        try:
            return fn(texts[0], texts[1], bool(is_buy), texts[2], sig, dec)
        except Exception as exc:
            if strict:
                raise
            if isinstance(exc, ValueError):
                native_refusal = exc
            else:
                _log_speed_fallback("hl_alo", exc)
    price = _hl_alo_py(texts[0], texts[1], bool(is_buy), texts[2], sig, dec)
    if native_refusal is not None:
        _log_speed_fallback("hl_alo", native_refusal)
    return price


def _hl_alo_py(bid, ask, is_buy: bool, tick, sig: int, dec: int) -> str:
    """The ALO twin on the kernel's own arguments (decimal text in, decimal text out)."""
    units = (_price_units(bid, "best bid"), _price_units(ask, "best ask"))
    return _units_text(_alo_units_py(*units, is_buy, _price_units(tick, "tick"), sig, dec))


# ------------------------------------------------------------------------------------------------ Solana AMM kernels (Wave 27)
# Exact integer quotes on the three pool shapes an on-chain cycle crosses (concentrated liquidity, Meteora DLMM bins, constant
# product), a fee-adjusted cycle prescreen and the flash borrow that maximises a cycle's net, each with a Rust kernel
# (rust/apex-core/src/solana_amm.rs) and the Python below as its bit-for-bit twin: the same integers, the same refusals. As with the
# speed stack, the Rust decides only when the build registers the kernel and its whole contract (solana_amm_contract) is the text
# built from the numbers here; tests/test_wave27_rust_solana_amm.py reads solana_amm.rs and fails on any drift.
# Token amounts are u64; sqrt prices, bin prices (Q64.64) and liquidity u128; liquidity deltas i128. Outputs round down, required
# inputs and every fee (pool, Token-2022, flash) round up. Every refusal is a ValueError. Nothing here sends a transaction.
Q64_SHIFT = 64                                        # Q64.64 fixed point: a price p is p * 2^64
MIN_SQRT_PRICE_X64 = 4_295_048_016                    # CLMM sqrt-price range: Raydium CLMM's bounds, which contain Orca Whirlpool's
MAX_SQRT_PRICE_X64 = 79_226_673_521_066_979_257_578_248_091
CLMM_FEE_DENOM = 1_000_000                            # CLMM fee rates are parts per million
DLMM_FEE_PRECISION = 1_000_000_000                    # Meteora DLMM fee rates are parts per 10^9 ...
DLMM_MAX_FEE_RATE = 100_000_000                       # ... capped at 10 %
DLMM_BASIS_POINT_MAX = 10_000
DLMM_VARIABLE_FEE_SCALE = 100_000_000_000             # variable fee = ceil(control * (va * bin_step)^2 / this)
DLMM_MAX_BASE_FEE_POWER = 9
TRANSFER_FEE_BPS_DENOM = 10_000                       # Token-2022: ceil(amount * bps / 10^4), at most the mint's maximum
FLASH_REFERRAL_BPS_DENOM = 10_000                     # a flash lender's referral share: ceil(protocol_fee * bps / 10^4) on top (Kamino)
MAX_TICKS = 1_024                                     # most initialised ticks, or bins, one quote takes
MAX_BINS = 1_024
MIN_HOPS = 2                                          # a cycle has two to four hops
MAX_HOPS = 4
GOLDEN_NUM = 618_033_988_749                          # 1/phi to twelve digits: the golden-section probe step
GOLDEN_DEN = 1_000_000_000_000
SEARCH_BRUTE_WIDTH = 4                                # at or below this width the search tries every borrow left
CLOSED_FORM_Q = 32                                    # fixed-point bits of the closed-form borrow's virtual reserves
SOLANA_AMM_CONTRACT_VERSION = 1                       # solana_amm.rs CONTRACT_VERSION: bumped with any change to a kernel's rules
_AMM_CONTRACT_FIELDS = ("Q64_SHIFT", "MIN_SQRT_PRICE_X64", "MAX_SQRT_PRICE_X64", "CLMM_FEE_DENOM", "DLMM_FEE_PRECISION", "DLMM_MAX_FEE_RATE",
                        "DLMM_BASIS_POINT_MAX", "DLMM_VARIABLE_FEE_SCALE", "TRANSFER_FEE_BPS_DENOM", "FLASH_REFERRAL_BPS_DENOM", "MAX_TICKS",
                        "MAX_BINS", "MIN_HOPS", "MAX_HOPS", "GOLDEN_NUM", "GOLDEN_DEN", "SEARCH_BRUTE_WIDTH",
                        "CLOSED_FORM_Q")                                              # solana_amm.rs `contract()`, in its order
SOLANA_AMM_KERNELS = {"clmm_quote": "solana_clmm_quote", "dlmm_quote": "solana_dlmm_quote", "cpmm_quote": "solana_cpmm_quote",
                      "cycle_prescreen": "solana_cycle_prescreen", "cycle_borrow": "solana_optimal_cycle_borrow"}
_U16_MAX, _U128_MAX = (1 << 16) - 1, (1 << 128) - 1
_I32_MIN, _I32_MAX, _I64_MIN, _I128_MIN = -(1 << 31), (1 << 31) - 1, -(1 << 63), -(1 << 127)
_CPMM_FIELDS = ("amount_in_pool", "fee", "amount_out", "amount_out_net")
_CLMM_FIELDS = ("amount_in_pool", "amount_in_used", "fee", "amount_out", "amount_out_net", "sqrt_price_end_x64", "liquidity_end",
                "ticks_crossed", "exhausted")
_DLMM_FIELDS = ("amount_in_pool", "amount_in_used", "fee", "amount_out", "amount_out_net", "active_id_end", "bins_used", "exhausted",
                "volatility_accumulator_end")
_PRESCREEN_FIELDS = ("passed", "product_q64")
_BORROW_FIELDS = ("borrow", "amount_out", "flash_fee", "profit", "evaluations", "closed_form_borrow")
_amm_contract_seen: list = [None, None, False]        # [the module last checked, the rule values it was checked against, whether they matched]


def solana_amm_contract() -> str:
    """Every rule the Solana AMM kernels and these twins must share, as one line: the text solana_amm.rs `contract()` builds from its
    own constants, read from this module's live values (so changing a rule here retires any build compiled with the old one)."""
    values = globals()
    return f"solana_amm/{SOLANA_AMM_CONTRACT_VERSION}" + "".join(f";{name}={values[name]}" for name in _AMM_CONTRACT_FIELDS)


def _amm_contract_matches(core) -> bool:
    rules = (SOLANA_AMM_CONTRACT_VERSION, *map(globals().__getitem__, _AMM_CONTRACT_FIELDS))
    if _amm_contract_seen[0] is core and _amm_contract_seen[1] == rules:
        return _amm_contract_seen[2]
    try:
        contract = getattr(core, "solana_amm_contract", None)
        ok = contract is not None and contract() == solana_amm_contract()
    except Exception:
        ok = False
    _amm_contract_seen[:] = [core, rules, ok]
    return ok


def _amm_route(kernel: str):
    """(the compiled function, "rust") when the Rust may decide, else (None, why the Python decides), resolved once (_route)."""
    return _route("solana_amm", kernel, os.environ.get(SWITCH), SOLANA_AMM_KERNELS, _amm_contract_matches)


def _dlmm_fee_power_supported(core) -> bool:
    try:
        capability = getattr(core, "solana_dlmm_fee_power_max", None)
        max_power = capability() if callable(capability) else None
        return type(max_power) is int and max_power == DLMM_MAX_BASE_FEE_POWER
    except Exception:
        return False


def _amm_call(kernel: str, fields: Tuple[str, ...], twin, *args, require_rust=False, dlmm_pools=()) -> Dict[str, object]:
    switch = os.environ.get(SWITCH)
    strict = _amm_flag(require_rust, "require_rust") or switch == "strict"
    fn, reason = _route("solana_amm", kernel, switch, SOLANA_AMM_KERNELS, _amm_contract_matches, not strict)
    if fn is not None and any(strict or len(pool) == 20 for pool in dlmm_pools) and not _dlmm_fee_power_supported(_core):
        fn, reason = None, "python: this build does not support DLMM fee power"
    name = SOLANA_AMM_KERNELS[kernel]
    if strict and fn is None:
        raise RustCoreMissing(f"{name}: {reason.removeprefix('python: ')}")
    native_refusal = None
    if fn is not None:
        try:
            return dict(zip(fields, fn(*args)))
        except Exception as exc:
            if strict:
                raise
            if isinstance(exc, ValueError):
                native_refusal = exc
            else:
                _log_native_fallback(name, exc)
    result = dict(zip(fields, twin(*args)))
    if native_refusal is not None:
        _log_native_fallback(name, native_refusal)
    return result


def _native_call(family: str, kernels: Dict[str, str], matches, kernel: str, twin, args: tuple, require_rust=False):
    """One multi-chain, fleet or stage kernel call under _amm_call's rules (W67 R-232): strict mode (APEX_RUST_CORE=strict or
    require_rust=True) raises RustCoreMissing without a route and lets a native error through; otherwise a native error is logged
    and the twin answers (a native ValueError is logged only when the twin then accepts what the build refused)."""
    switch = os.environ.get(SWITCH)
    strict = _amm_flag(require_rust, "require_rust") or switch == "strict"
    fn, reason = _route(family, kernel, switch, kernels, matches, not strict)
    name = kernels[kernel]
    if strict and fn is None:
        raise RustCoreMissing(f"{name}: {reason.removeprefix('python: ')}")
    native_refusal = None
    if fn is not None:
        try:
            return fn(*args)
        except Exception as exc:
            if strict:
                raise
            if isinstance(exc, ValueError):
                native_refusal = exc
            else:
                _log_native_fallback(name, exc)
    result = twin(*args)
    if native_refusal is not None:
        _log_native_fallback(name, native_refusal)
    return result


# the inputs: exact ints of the Rust types, bools, and tuples (a bool is not an int here, and neither is a float)
def _amm_int(value, what: str, lo: int, hi: int) -> int:
    v = _as_int(value, lo, hi)
    if v is None:
        raise ValueError(f"{what} must be an int from {lo} to {hi}")
    return v


def _amm_flag(value, what: str) -> bool:
    if not _is_flag(value):
        raise ValueError(f"{what} must be a bool")
    return bool(value)


def _amm_items(value, what: str, n: Optional[int] = None, max_len: Optional[int] = None) -> tuple:
    """A tuple or a list (nothing else: not bytes, a numpy array or a range), of exactly n items or at most max_len, its length
    checked before any item is read."""
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{what} must be a tuple or list")
    if n is not None and len(value) != n:
        raise ValueError(f"{what} has {n} fields")
    if max_len is not None and len(value) > max_len:
        raise ValueError(f"{what}: {len(value)} items, at most {max_len}")
    return tuple(value)


def _amm_transfer(in_bps, in_max, out_bps, out_max) -> tuple:
    return (_amm_int(in_bps, "transfer_fee_in_bps", 0, _U16_MAX), _amm_int(in_max, "transfer_fee_in_max", 0, _U64_MAX),
            _amm_int(out_bps, "transfer_fee_out_bps", 0, _U16_MAX), _amm_int(out_max, "transfer_fee_out_max", 0, _U64_MAX))


def _cpmm_pool(reserve_in, reserve_out, fee_num, fee_den, *, fee_on_output=False, transfer_fee_in_bps=0, transfer_fee_in_max=_U64_MAX,
               transfer_fee_out_bps=0, transfer_fee_out_max=_U64_MAX) -> tuple:
    """The CPMM pool tuple the kernels take, its types checked (the kernels check its values)."""
    return (_amm_int(reserve_in, "reserve_in", 0, _U64_MAX), _amm_int(reserve_out, "reserve_out", 0, _U64_MAX),
            _amm_int(fee_num, "fee_num", 0, _U64_MAX), _amm_int(fee_den, "fee_den", 0, _U64_MAX), _amm_flag(fee_on_output, "fee_on_output"),
            *_amm_transfer(transfer_fee_in_bps, transfer_fee_in_max, transfer_fee_out_bps, transfer_fee_out_max))


def _clmm_pool(sqrt_price_x64, liquidity, ticks, a_to_b, fee_ppm, sqrt_price_limit_x64, *, segment_fee_ppm=(), transfer_fee_in_bps=0,
               transfer_fee_in_max=_U64_MAX, transfer_fee_out_bps=0, transfer_fee_out_max=_U64_MAX) -> tuple:
    ticks = tuple((_amm_int(t[0], "tick sqrt_price_x64", 0, _U128_MAX), _amm_int(t[1], "tick liquidity_net", _I128_MIN, _I128_MAX))
                  for t in (_amm_items(t, "a tick", 2) for t in _amm_items(ticks, "ticks", max_len=MAX_TICKS)))
    segments = tuple(_amm_int(f, "segment fee_ppm", 0, _U32_MAX) for f in _amm_items(segment_fee_ppm, "segment_fee_ppm", max_len=MAX_TICKS + 1))
    return (_amm_int(sqrt_price_x64, "sqrt_price_x64", 0, _U128_MAX), _amm_int(liquidity, "liquidity", 0, _U128_MAX), ticks,
            _amm_flag(a_to_b, "a_to_b"), _amm_int(fee_ppm, "fee_ppm", 0, _U32_MAX),
            _amm_int(sqrt_price_limit_x64, "sqrt_price_limit_x64", 0, _U128_MAX), segments,
            *_amm_transfer(transfer_fee_in_bps, transfer_fee_in_max, transfer_fee_out_bps, transfer_fee_out_max))


def _dlmm_pool(active_id, bin_step, bins, swap_for_y, clock_unix_ts, *, base_factor, filter_period, decay_period, reduction_factor,
               variable_fee_control, max_volatility_accumulator, volatility_accumulator, volatility_reference, index_reference,
               last_update_timestamp, transfer_fee_in_bps=0, transfer_fee_in_max=_U64_MAX, transfer_fee_out_bps=0,
               transfer_fee_out_max=_U64_MAX, base_fee_power_factor=0) -> tuple:
    power = _amm_int(base_fee_power_factor, "base_fee_power_factor", 0, DLMM_MAX_BASE_FEE_POWER)
    bins = tuple((_amm_int(b[0], "bin_id", _I32_MIN, _I32_MAX), _amm_int(b[1], "bin price_x64", 0, _U128_MAX),
                  _amm_int(b[2], "bin reserve_x", 0, _U64_MAX), _amm_int(b[3], "bin reserve_y", 0, _U64_MAX))
                 for b in (_amm_items(b, "a bin", 4) for b in _amm_items(bins, "bins", max_len=MAX_BINS)))
    pool = (_amm_int(active_id, "active_id", _I32_MIN, _I32_MAX), _amm_int(bin_step, "bin_step", 0, _U16_MAX), bins,
            _amm_flag(swap_for_y, "swap_for_y"), _amm_int(clock_unix_ts, "clock_unix_ts", _I64_MIN, _I64_MAX),
            _amm_int(base_factor, "base_factor", 0, _U16_MAX), _amm_int(filter_period, "filter_period", 0, _U16_MAX),
            _amm_int(decay_period, "decay_period", 0, _U16_MAX), _amm_int(reduction_factor, "reduction_factor", 0, _U16_MAX),
            _amm_int(variable_fee_control, "variable_fee_control", 0, _U32_MAX),
            _amm_int(max_volatility_accumulator, "max_volatility_accumulator", 0, _U32_MAX),
            _amm_int(volatility_accumulator, "volatility_accumulator", 0, _U32_MAX),
            _amm_int(volatility_reference, "volatility_reference", 0, _U32_MAX), _amm_int(index_reference, "index_reference", _I32_MIN, _I32_MAX),
            _amm_int(last_update_timestamp, "last_update_timestamp", _I64_MIN, _I64_MAX),
            *_amm_transfer(transfer_fee_in_bps, transfer_fee_in_max, transfer_fee_out_bps, transfer_fee_out_max))
    return pool + (power,) if power else pool  # Keep the 19-field form for legacy wheels.


# the twins: exact int arithmetic, line for line with solana_amm.rs
def _ceil_div(a: int, d: int) -> int:
    return -(-a // d)


def _transfer_fee(amount: int, bps: int, max_fee: int) -> int:
    """Token-2022's fee on a transfer of `amount`: ceil(amount * bps / 10^4), at most the mint's maximum, none at 0 bps."""
    if bps == 0 or amount == 0:
        return 0
    return min(_ceil_div(amount * bps, TRANSFER_FEE_BPS_DENOM), max_fee)


def _check_transfer(in_bps: int, out_bps: int) -> None:
    if in_bps > TRANSFER_FEE_BPS_DENOM or out_bps > TRANSFER_FEE_BPS_DENOM:
        raise ValueError("a transfer fee above 100 %")


def _cpmm_check(pool) -> None:
    reserve_in, reserve_out, fee_num, fee_den, _, in_bps, _, out_bps, _ = pool
    if reserve_in == 0 or reserve_out == 0:
        raise ValueError("zero liquidity where input remains")
    if fee_den == 0 or fee_num >= fee_den:
        raise ValueError("the pool fee must be below 100 % (fee_num < fee_den)")
    _check_transfer(in_bps, out_bps)


def _cpmm_run(amount: int, pool) -> tuple:
    reserve_in, reserve_out, fee_num, fee_den, on_output, in_bps, in_max, out_bps, out_max = pool
    pool_in = amount - _transfer_fee(amount, in_bps, in_max)
    if on_output:
        gross = reserve_out * pool_in // (reserve_in + pool_in)
        fee = _ceil_div(gross * fee_num, fee_den)
        out = gross - fee
    else:
        fee = _ceil_div(pool_in * fee_num, fee_den)
        after = pool_in - fee
        out = reserve_out * after // (reserve_in + after)
    return pool_in, fee, out, out - _transfer_fee(out, out_bps, out_max)


def _cpmm_quote_py(amount: int, pool) -> tuple:
    _cpmm_check(pool)
    return _cpmm_run(amount, pool)


def _sqrt_in_range(v: int) -> bool:
    return MIN_SQRT_PRICE_X64 <= v <= MAX_SQRT_PRICE_X64


def _clmm_check(pool) -> None:
    sqrt_price, _, ticks, a_to_b, fee_ppm, limit, segment_fees, in_bps, _, out_bps, _ = pool
    if not _sqrt_in_range(sqrt_price):
        raise ValueError("sqrt price out of range")
    if not _sqrt_in_range(limit) or (limit >= sqrt_price if a_to_b else limit <= sqrt_price):
        raise ValueError("the price limit must lie in range, beyond the current price in the swap's direction")
    if fee_ppm >= CLMM_FEE_DENOM:
        raise ValueError("fee_ppm must be below 1,000,000")
    if len(ticks) > MAX_TICKS:
        raise ValueError("too many ticks")
    prev = sqrt_price
    for i, (tick_price, _) in enumerate(ticks):
        if not _sqrt_in_range(tick_price):
            raise ValueError("tick sqrt price out of range")
        if not ((tick_price <= prev if i == 0 else tick_price < prev) if a_to_b else tick_price > prev):
            raise ValueError("ticks must run strictly in the swap's direction from the current price")
        prev = tick_price
    if segment_fees and len(segment_fees) != len(ticks) + 1:
        raise ValueError("segment_fee_ppm needs one fee per stretch (len(ticks) + 1), or none")
    if any(f >= CLMM_FEE_DENOM for f in segment_fees):
        raise ValueError("segment fee_ppm must be below 1,000,000")
    _check_transfer(in_bps, out_bps)


def _delta_a(lo: int, hi: int, liquidity: int, up: bool) -> int:
    """Token A between two sqrt prices: L * (hi - lo) * 2^64 / (lo * hi), rounded as asked."""
    num, den = liquidity * (hi - lo) << Q64_SHIFT, lo * hi
    return _ceil_div(num, den) if up else num // den


def _delta_b(lo: int, hi: int, liquidity: int, up: bool) -> int:
    """Token B between two sqrt prices: L * (hi - lo) / 2^64, rounded as asked."""
    num = liquidity * (hi - lo)
    return _ceil_div(num, 1 << Q64_SHIFT) if up else num >> Q64_SHIFT


def _clmm_step(s: int, target: int, liquidity: int, remaining: int, fee_ppm: int, a_to_b: bool) -> tuple:
    """solana_amm.rs `clmm_step`: (next sqrt price, amount in, amount out, fee)."""
    less_fee = remaining * (CLMM_FEE_DENOM - fee_ppm) // CLMM_FEE_DENOM
    to_target = _delta_a(target, s, liquidity, True) if a_to_b else _delta_b(s, target, liquidity, True)
    reached = to_target <= less_fee
    if reached:
        nxt = target
    elif a_to_b:                                      # ceil(L s 2^64 / (L 2^64 + amount s)), as s - floor(amount s^2 / (L 2^64 + amount s))
        nxt = s - less_fee * s * s // ((liquidity << Q64_SHIFT) + less_fee * s)
    else:
        nxt = s + (less_fee << Q64_SHIFT) // liquidity
    if not min(s, target) <= nxt <= max(s, target):
        raise ValueError("internal: a proved invariant failed")
    if reached:
        amount_in = to_target
    else:
        amount_in = _delta_a(nxt, s, liquidity, True) if a_to_b else _delta_b(s, nxt, liquidity, True)
    if amount_in > remaining:
        raise ValueError("internal: a proved invariant failed")
    amount_out = _delta_b(nxt, s, liquidity, False) if a_to_b else _delta_a(s, nxt, liquidity, False)
    if amount_out > _U64_MAX:
        raise ValueError("overflow: a value does not fit its integer type")
    fee = remaining - amount_in if nxt != target else _ceil_div(amount_in * fee_ppm, CLMM_FEE_DENOM - fee_ppm)
    if amount_in + fee > remaining:
        raise ValueError("internal: a proved invariant failed")
    return nxt, amount_in, amount_out, fee


def _clmm_run(amount: int, pool) -> tuple:
    s, liquidity, ticks, a_to_b, fee_ppm, limit, segment_fees, in_bps, in_max, out_bps, out_max = pool
    pool_in = amount - _transfer_fee(amount, in_bps, in_max)
    remaining, used, fee, out, i = pool_in, 0, 0, 0, 0
    while remaining > 0 and s != limit:
        tick = ticks[i] if i < len(ticks) and (ticks[i][0] >= limit if a_to_b else ticks[i][0] <= limit) else None
        target = limit if tick is None else tick[0]
        if target != s and liquidity == 0:               # a stretch with no liquidity: crossed for free if a tick ahead restores some
            if tick is None:
                raise ValueError("zero liquidity where input remains")
            s = target
        elif target != s:
            nxt, step_in, step_out, step_fee = _clmm_step(s, target, liquidity, remaining, segment_fees[i] if segment_fees else fee_ppm, a_to_b)
            remaining -= step_in + step_fee
            used += step_in + step_fee
            fee += step_fee
            out += step_out
            if out > _U64_MAX:
                raise ValueError("overflow: a value does not fit its integer type")
            s = nxt
        if tick is not None and s == target:
            liquidity = liquidity - tick[1] if a_to_b else liquidity + tick[1]
            if not 0 <= liquidity <= _U128_MAX:
                raise ValueError("crossing a tick drives liquidity out of range")
            i += 1
    return pool_in, used, fee, out, out - _transfer_fee(out, out_bps, out_max), s, liquidity, i, remaining > 0


def _clmm_quote_py(amount: int, pool) -> tuple:
    _clmm_check(pool)
    return _clmm_run(amount, pool)


def _dlmm_ready(pool) -> Tuple[int, int, int]:
    """Check a DLMM pool and return its updated references and validated base fee power."""
    if len(pool) not in (19, 20):
        raise ValueError("a DLMM pool has 19 or 20 fields")
    (active_id, bin_step, bins, swap_for_y, clock, _, filter_period, decay_period, reduction_factor, _, _, va, vr, ir, last_update,
     in_bps, _, out_bps, _, *fee_power) = pool
    power = fee_power[0] if fee_power else 0
    power = _as_int(power, 0, DLMM_MAX_BASE_FEE_POWER) if isinstance(power, int) else None
    if power is None:
        raise ValueError("base_fee_power_factor must be at most 9")
    if bin_step == 0:
        raise ValueError("bin_step must be positive")
    if reduction_factor > DLMM_BASIS_POINT_MAX:
        raise ValueError("reduction_factor above 10,000")
    if len(bins) > MAX_BINS:
        raise ValueError("too many bins")
    prev = None
    for bin_id, price, _, _ in bins:
        if price == 0:
            raise ValueError("a bin price must be positive")
        if prev is None:
            ordered = bin_id <= active_id if swap_for_y else bin_id >= active_id
        elif swap_for_y:
            ordered = bin_id < prev[0] and price < prev[1]
        else:
            ordered = bin_id > prev[0] and price > prev[1]
        if not ordered:
            raise ValueError("bins must run strictly in the swap's direction from the active bin")
        prev = (bin_id, price)
    _check_transfer(in_bps, out_bps)
    elapsed = clock - last_update
    if not 0 <= elapsed <= _I64_MAX:
        raise ValueError("the clock is before the pool's last update")
    if elapsed >= filter_period:
        ir = active_id
        if elapsed < decay_period:
            if va * reduction_factor > _U32_MAX:
                raise ValueError("the decayed volatility reference overflows a u32")
            vr = va * reduction_factor // DLMM_BASIS_POINT_MAX
        else:
            vr = 0
    return ir, vr, power


def _dlmm_fee_rate(va: int, bin_step: int, base_factor: int, control: int, base_fee_power_factor: int = 0) -> int:
    variable = _ceil_div(control * (va * bin_step) ** 2, DLMM_VARIABLE_FEE_SCALE) if control > 0 else 0
    return min(base_factor * bin_step * 10 * 10 ** base_fee_power_factor + variable, DLMM_MAX_FEE_RATE)


def _dlmm_bin_swap(remaining: int, price: int, reserve_out: int, rate: int, swap_for_y: bool) -> Tuple[int, int, int]:
    """solana_amm.rs `dlmm_bin_swap`: (input used, fee, output)."""
    max_in = _ceil_div(reserve_out << Q64_SHIFT, price) if swap_for_y else _ceil_div(reserve_out * price, 1 << Q64_SHIFT)
    if max_in > _U64_MAX:
        raise ValueError("overflow: a value does not fit its integer type")
    max_fee = _ceil_div(max_in * rate, DLMM_FEE_PRECISION - rate)
    if max_in + max_fee > _U64_MAX:
        raise ValueError("overflow: a value does not fit its integer type")
    if remaining >= max_in + max_fee:
        return max_in + max_fee, max_fee, reserve_out
    fee = _ceil_div(remaining * rate, DLMM_FEE_PRECISION)
    after = remaining - fee
    out = after * price >> Q64_SHIFT if swap_for_y else (after << Q64_SHIFT) // price
    if out > _U64_MAX:
        raise ValueError("overflow: a value does not fit its integer type")
    return remaining, fee, min(out, reserve_out)


def _dlmm_run(amount: int, pool, refs: Tuple[int, int, int]) -> tuple:
    (active_id, bin_step, bins, swap_for_y, _, base_factor, _, _, _, control, max_va, va, _, _, _, in_bps, in_max, out_bps, out_max,
     *_) = pool
    ir, vr, power = refs
    pool_in = amount - _transfer_fee(amount, in_bps, in_max)
    remaining, used, fee, out, bins_used, active_end, va_end = pool_in, 0, 0, 0, 0, active_id, va
    if remaining > 0:
        for bin_id, price, reserve_x, reserve_y in bins:
            va_end = min(vr + abs(ir - bin_id) * DLMM_BASIS_POINT_MAX, max_va)
            active_end = bin_id
            reserve_out = reserve_y if swap_for_y else reserve_x
            if reserve_out > 0:
                rate = _dlmm_fee_rate(va_end, bin_step, base_factor, control, power)
                u, f, o = _dlmm_bin_swap(remaining, price, reserve_out, rate, swap_for_y)
                remaining -= u
                used += u
                fee += f
                bins_used += 1
                out += o
                if out > _U64_MAX:
                    raise ValueError("overflow: a value does not fit its integer type")
            if remaining == 0:
                break
    return pool_in, used, fee, out, out - _transfer_fee(out, out_bps, out_max), active_end, bins_used, remaining > 0, va_end


def _dlmm_quote_py(amount: int, pool) -> tuple:
    return _dlmm_run(amount, pool, _dlmm_ready(pool))


def _prescreen_py(hops) -> Tuple[bool, int]:
    if not MIN_HOPS <= len(hops) <= MAX_HOPS:
        raise ValueError("a cycle has 2 to 4 hops")
    for price, fee_num, fee_den in hops:
        if price == 0:
            raise ValueError("a hop price must be positive")
        if fee_den == 0 or fee_num >= fee_den:
            raise ValueError("a hop fee must be below 100 % (fee_num < fee_den)")
    one = 1 << Q64_SHIFT
    acc = one
    for price, fee_num, fee_den in hops:
        acc = acc * price >> Q64_SHIFT
        if acc > _U128_MAX:
            raise ValueError("overflow: a value does not fit its integer type")
        acc = acc * (fee_den - fee_num) // fee_den
    return acc > one, acc


def _hop_ready(hop):
    """A checked hop and a function from an input amount to what it delivers (None when it refuses or cannot fill in full)."""
    kind, pool = hop
    if kind == "cpmm":
        _cpmm_check(pool)
        return lambda x: _cpmm_run(x, pool)[3]
    if kind == "clmm":
        _clmm_check(pool)
        run = _clmm_run
    elif kind == "dlmm":
        refs = _dlmm_ready(pool)
        run = lambda x, p: _dlmm_run(x, p, refs)          # noqa: E731
    else:
        raise ValueError("a hop's kind is cpmm, clmm or dlmm")

    def deliver(x: int) -> Optional[int]:
        try:
            q = run(x, pool)
        except ValueError:
            return None
        return None if q[-2 if kind == "dlmm" else -1] else q[4]
    return deliver


def _cpmm_mobius(pool) -> Optional[Tuple[int, int, int]]:
    """out(x) = alpha x / (beta + gamma x) for a constant-product hop without transfer fees (solana_amm.rs `cpmm_mobius`)."""
    reserve_in, reserve_out, fee_num, fee_den, on_output, in_bps, _, out_bps, _ = pool
    if in_bps or out_bps or fee_den > _U32_MAX:
        return None
    g = fee_den - fee_num
    return g * reserve_out, fee_den * reserve_in, fee_den if on_output else g


def _flash_fee(borrow: int, num: int, den: int, referral_bps: int) -> int:
    """Kamino's flash-loan fee (solana_amm.rs `flash_fee`): ceil(borrow * num / den), plus a referral share ceil(fee * bps / 10^4)."""
    protocol = _ceil_div(borrow * num, den)
    return protocol + _ceil_div(protocol * referral_bps, FLASH_REFERRAL_BPS_DENOM)


def _closed_form_borrow(hops, flash_fee_num: int, flash_fee_den: int, referral_bps: int) -> Optional[int]:
    """solana_amm.rs `closed_form_borrow`: the virtual-pool optimum of two constant-product hops, in Q32, else None."""
    if len(hops) != 2 or any(kind != "cpmm" for kind, _ in hops):
        return None
    m1, m2 = _cpmm_mobius(hops[0][1]), _cpmm_mobius(hops[1][1])
    if m1 is None or m2 is None:
        return None
    (a1, b1, c1), (a2, b2, c2) = m1, m2
    big_a, big_b, big_c = a1 * a2, b1 * b2, b2 * c1 + c2 * a1
    rin, rout = (big_b << CLOSED_FORM_Q) // big_c, (big_a << CLOSED_FORM_Q) // big_c
    n, d = flash_fee_num * (FLASH_REFERRAL_BPS_DENOM + referral_bps), flash_fee_den * FLASH_REFERRAL_BPS_DENOM
    root = math.isqrt(rin * rout // (d + n) * d)
    return (root - rin) >> CLOSED_FORM_Q if root > rin else 0


def _optimal_borrow_py(hops, flash_fee_num: int, flash_fee_den: int, referral_bps: int, borrow_min: int, borrow_max: int) -> tuple:
    """solana_amm.rs `optimal_cycle_borrow`, step for step (the same probes, the same count of evaluations)."""
    if not MIN_HOPS <= len(hops) <= MAX_HOPS:
        raise ValueError("a cycle has 2 to 4 hops")
    if flash_fee_den == 0 or flash_fee_num > flash_fee_den:
        raise ValueError("the flash fee must be at most 100 % (flash_fee_num <= flash_fee_den)")
    if referral_bps > FLASH_REFERRAL_BPS_DENOM:
        raise ValueError("a referral share above 100 %")
    if borrow_min > borrow_max:
        raise ValueError("borrow_min above borrow_max")
    deliver = [_hop_ready(h) for h in hops]
    evaluations = 0

    def price(x: int):
        nonlocal evaluations
        evaluations += 1
        amount = x
        for hop in deliver:
            amount = hop(amount)
            if amount is None:
                return None
        fee = _flash_fee(x, flash_fee_num, flash_fee_den, referral_bps)
        return amount - x - fee, amount, fee

    def better(p, q) -> bool:
        return p is not None and (q is None or p[0] > q[0])

    def central(r: int, lo: int, hi: int) -> bool:           # a kept probe in the middle half of [lo, hi] may be reused
        return 4 * (r - lo) >= hi - lo and 4 * (r - lo) <= 3 * (hi - lo)

    step = lambda w: max(w * GOLDEN_NUM // GOLDEN_DEN, w // 2 + 1)       # noqa: E731
    a, b = borrow_min, borrow_max
    if b - a > SEARCH_BRUTE_WIDTH:                       # solana_amm.rs: a drifted kept probe re-seeds both, so every step cuts to 3/4
        x1, x2 = b - step(b - a), a + step(b - a)
        f1, f2 = price(x1), price(x2)
        while b - a > SEARCH_BRUTE_WIDTH:
            if better(f2, f1):
                a, x1, f1 = x1, x2, f2
                if b - a <= SEARCH_BRUTE_WIDTH:
                    break
                x2 = a + step(b - a)
                if not (x1 < x2 and central(x1, a, b)):
                    x1 = b - step(b - a)
                    f1 = price(x1)
                f2 = price(x2)
            else:
                b, x2, f2 = x2, x1, f1
                if b - a <= SEARCH_BRUTE_WIDTH:
                    break
                x1 = b - step(b - a)
                if not (x1 < x2 and central(x2, a, b)):
                    x2 = a + step(b - a)
                    f2 = price(x2)
                f1 = price(x1)
    closed = _closed_form_borrow(hops, flash_fee_num, flash_fee_den, referral_bps)
    closed = None if closed is None else min(max(closed, borrow_min), borrow_max)
    best = None

    def consider(x: int) -> None:
        nonlocal best
        r = price(x)
        if r is not None and (best is None or r[0] > best[1][0] or (r[0] == best[1][0] and x < best[0])):
            best = (x, r)

    for x in range(a, b + 1):                            # at most SEARCH_BRUTE_WIDTH + 1 borrows, never a list of them
        consider(x)
    if closed is not None:
        consider(closed)
    if best is None:
        raise ValueError("no borrow in the range can be filled in full")
    borrow, (profit, out, fee) = best
    return borrow, out, fee, profit, evaluations, closed


# the bridge functions
def fast_cpmm_quote(amount_in, reserve_in, reserve_out, fee_num, fee_den, *, fee_on_output=False, transfer_fee_in_bps=0,
                    transfer_fee_in_max=_U64_MAX, transfer_fee_out_bps=0, transfer_fee_out_max=_U64_MAX) -> Dict[str, int]:
    """An exact-input swap through a constant-product pool (Raydium AMM v4 / CPMM, PumpSwap): the pool fee fee_num / fee_den is
    rounded up and taken from the input, or from the output with fee_on_output (PumpSwap's sell side); out = floor(R_out x /
    (R_in + x)). A Token-2022 transfer fee (bps, capped at the mint's maximum, rounded up) comes off the input first and off the
    output last. Returns amount_in_pool, fee, amount_out, amount_out_net. Raises ValueError for an empty reserve, a fee of 100 % or
    more, or a value that is not an int of its type (u64 amounts, u16 bps)."""
    amount = _amm_int(amount_in, "amount_in", 0, _U64_MAX)
    pool = _cpmm_pool(reserve_in, reserve_out, fee_num, fee_den, fee_on_output=fee_on_output, transfer_fee_in_bps=transfer_fee_in_bps,
                      transfer_fee_in_max=transfer_fee_in_max, transfer_fee_out_bps=transfer_fee_out_bps, transfer_fee_out_max=transfer_fee_out_max)
    return _amm_call("cpmm_quote", _CPMM_FIELDS, _cpmm_quote_py, amount, pool)


def fast_clmm_multi_tick_quote(amount_in, sqrt_price_x64, liquidity, ticks, a_to_b, fee_ppm, sqrt_price_limit_x64, *, segment_fee_ppm=(),
                               transfer_fee_in_bps=0, transfer_fee_in_max=_U64_MAX, transfer_fee_out_bps=0,
                               transfer_fee_out_max=_U64_MAX) -> Dict[str, object]:
    """An exact-input swap through a concentrated-liquidity pool (Orca Whirlpool, Raydium CLMM), Q64.64 sqrt prices. `ticks` are
    (sqrt_price_x64, liquidity_net) for every initialised tick between the current price and sqrt_price_limit_x64, nearest first,
    strictly in the swap's direction (a_to_b sells token A and lowers the price). The fee for the stretch before the k-th crossing
    is segment_fee_ppm[k] when given (an adaptive-fee schedule, len(ticks) + 1 entries), else fee_ppm; it is taken as the protocol
    takes it (rounded up). Reaching the limit with input left returns the partial fill with exhausted=True. Raises ValueError for a
    price or limit out of range, ticks out of order, a fee of 100 % or more, zero liquidity where input remains, a crossing that
    drives liquidity out of range, or an overflow."""
    amount = _amm_int(amount_in, "amount_in", 0, _U64_MAX)
    pool = _clmm_pool(sqrt_price_x64, liquidity, ticks, a_to_b, fee_ppm, sqrt_price_limit_x64, segment_fee_ppm=segment_fee_ppm,
                      transfer_fee_in_bps=transfer_fee_in_bps, transfer_fee_in_max=transfer_fee_in_max,
                      transfer_fee_out_bps=transfer_fee_out_bps, transfer_fee_out_max=transfer_fee_out_max)
    return _amm_call("clmm_quote", _CLMM_FIELDS, _clmm_quote_py, amount, pool)


def fast_dlmm_bin_quote(amount_in, active_id, bin_step, bins, swap_for_y, clock_unix_ts, *, base_factor, filter_period, decay_period,
                        reduction_factor, variable_fee_control, max_volatility_accumulator, volatility_accumulator, volatility_reference,
                        index_reference, last_update_timestamp, transfer_fee_in_bps=0, transfer_fee_in_max=_U64_MAX,
                        transfer_fee_out_bps=0, transfer_fee_out_max=_U64_MAX, base_fee_power_factor=0, require_rust=False) -> Dict[str, object]:
    """An exact-input swap through a Meteora DLMM pool. `bins` are (bin_id, price_x64 (Y per X, Q64.64), reserve_x, reserve_y),
    walked from the active bin downward when swap_for_y (ids and prices strictly falling), upward otherwise; a bin not listed is
    empty. Each bin is charged base_factor * bin_step * 10 * 10**base_fee_power_factor plus the variable fee of its volatility
    accumulator (parts per 10^9, at most 10 %). The optional base fee power is an integer from 0 through 9, defaulting to 0.
    The pool's references are updated against the supplied slot clock. Spending every bin with input left returns the partial fill with
    exhausted=True. Raises ValueError for bins out of order, a clock before the pool's last update, a bin whose capacity overflows a
    u64, or a value that is not an int of its type. Strict mode requires a native DLMM kernel with fee power support."""
    amount = _amm_int(amount_in, "amount_in", 0, _U64_MAX)
    pool = _dlmm_pool(active_id, bin_step, bins, swap_for_y, clock_unix_ts, base_factor=base_factor, filter_period=filter_period,
                      decay_period=decay_period, reduction_factor=reduction_factor, variable_fee_control=variable_fee_control,
                      max_volatility_accumulator=max_volatility_accumulator, volatility_accumulator=volatility_accumulator,
                      volatility_reference=volatility_reference, index_reference=index_reference,
                      last_update_timestamp=last_update_timestamp, transfer_fee_in_bps=transfer_fee_in_bps,
                      transfer_fee_in_max=transfer_fee_in_max, transfer_fee_out_bps=transfer_fee_out_bps,
                      transfer_fee_out_max=transfer_fee_out_max, base_fee_power_factor=base_fee_power_factor)
    return _amm_call("dlmm_quote", _DLMM_FIELDS, _dlmm_quote_py, amount, pool, require_rust=require_rust, dlmm_pools=(pool,))


def fast_cycle_fee_prescreen(hops) -> Dict[str, object]:
    """Whether a 2-4 hop cycle can pay before any size is tried: hops are (spot price as Q64.64 output per input, fee_num, fee_den),
    and the product of every price and every (1 - fee) is taken in Q64.64, rounded down at each step, so it never overstates the
    cycle. Returns passed (the product is strictly above one) and product_q64. Raises ValueError for a zero price, a fee of 100 % or
    more, fewer than 2 or more than 4 hops, or a product beyond u128."""
    rows = tuple(_amm_items(h, "a prescreen hop", 3) for h in _amm_items(hops, "hops", max_len=MAX_HOPS))
    canon = tuple((_amm_int(p, "price_q64", 0, _U128_MAX), _amm_int(n, "fee_num", 0, _U64_MAX), _amm_int(d, "fee_den", 0, _U64_MAX)) for p, n, d in rows)
    return _amm_call("cycle_prescreen", _PRESCREEN_FIELDS, _prescreen_py, canon)


_HOP_BUILDERS = {"cpmm": _cpmm_pool, "clmm": _clmm_pool, "dlmm": _dlmm_pool}


def _hop(spec) -> tuple:
    if not isinstance(spec, dict) or spec.get("kind") not in _HOP_BUILDERS:
        raise ValueError("a hop is a dict with kind 'cpmm', 'clmm' or 'dlmm' and that pool's arguments")
    args = {k: v for k, v in spec.items() if k != "kind"}
    try:
        return spec["kind"], _HOP_BUILDERS[spec["kind"]](**args)
    except TypeError as e:                            # a missing or unknown argument
        raise ValueError(f"a {spec['kind']} hop: {e}") from None


def fast_optimal_cycle_borrow(hops, flash_fee_num, flash_fee_den, borrow_max, *, borrow_min=0, flash_referral_bps=0,
                              require_rust=False) -> Dict[str, object]:
    """The flash borrow in [borrow_min, borrow_max] that maximises a 2-4 hop cycle's exact net, out - borrow - flash_fee, with
    Kamino's flash fee: ceil(borrow * flash_fee_num / flash_fee_den) plus a referral share ceil(fee * flash_referral_bps / 10^4),
    both rounded up (give the reserve's rate, e.g. flashLoanFeeSf over 2^60; no rate is assumed, so there is no default). Each
    hop is a dict: kind 'cpmm' | 'clmm' | 'dlmm' and the arguments of fast_cpmm_quote / fast_clmm_multi_tick_quote /
    fast_dlmm_bin_quote after amount_in; each hop's delivered amount (after Token-2022 fees) is the next hop's input. Every borrow tried
    is priced end to end through the exact quotes; one a hop refuses or cannot fill in full is infeasible. The search is a discrete
    golden section (exact for a unimodal net, within rounding noise otherwise) beside the closed form for two constant-product hops
    without transfer fees (closed_form_borrow, else None). Returns borrow, amount_out, flash_fee, profit, evaluations,
    closed_form_borrow and profitable (profit > 0). Raises ValueError for an invalid hop, a flash fee above 100 %, an empty range, or a
    range with no feasible borrow. Strict mode requires native fee power support for any DLMM hop."""
    canon = tuple(_hop(h) for h in _amm_items(hops, "hops", max_len=MAX_HOPS))
    args = (canon, _amm_int(flash_fee_num, "flash_fee_num", 0, _U64_MAX), _amm_int(flash_fee_den, "flash_fee_den", 0, _U64_MAX),
            _amm_int(flash_referral_bps, "flash_referral_bps", 0, _U16_MAX), _amm_int(borrow_min, "borrow_min", 0, _U64_MAX),
            _amm_int(borrow_max, "borrow_max", 0, _U64_MAX))
    dlmm_pools = (pool for kind, pool in canon if kind == "dlmm")
    out = _amm_call("cycle_borrow", _BORROW_FIELDS, _optimal_borrow_py, *args, require_rust=require_rust, dlmm_pools=dlmm_pools)
    out["profitable"] = out["profit"] > 0
    return out


# ------------------------------------------------------------------------------------------------ Multi-Chain AMM kernels (Wave 28-E)
# Exact integer quotes for HyperEVM / EVM (Uniswap V3/V4 & Algebra Q96, Curve StableSwap-NG, WOOFi WooPPV2 sPMM v2) and Sui
# (DeepBook V3 CLOB), plus the unified 2-4 hop mixed multi-chain cycle optimal flash-borrow solver. Each kernel has a compiled
# Rust implementation (rust/apex-core/src/multichain_amm.rs) and the exact plain-int Python twin below; Rust is dispatched only
# when registered AND its contract() matches multichain_amm_contract() verbatim. All contract constants are strictly isolated
# in the MC_* namespace (zero shared constants with Solana AMM). Nothing here sends a transaction or reads a clock.
MC_Q64_SHIFT = 64
MC_Q96_SHIFT = 96
MC_MIN_SQRT_PRICE_X96 = 4_295_128_739
MC_MAX_SQRT_PRICE_X96 = 170_141_183_460_469_231_731_687_303_715_884_105_727
MC_FEE_PPM_DENOM = 1_000_000
MC_MIN_COINS = 2
MC_MAX_COINS = 4
MC_CURVE_A_PRECISION = 100
MC_CURVE_MAX_A_PRECISE = 100_000_000
MC_CURVE_MAX_ITERATIONS = 255
MC_CURVE_MAX_OFFPEG_MULTIPLIER_PPM = 100_000_000
MC_WOOFI_SCALE = 1_000_000_000_000_000_000
MC_WOOFI_FEE_RATE_DENOM = 100_000
MC_MAX_TICKS = 1_024
MC_MAX_LEVELS = 1_024
MC_MIN_HOPS = 2
MC_MAX_HOPS = 4
MC_GOLDEN_NUM = 618_033_988_749
MC_GOLDEN_DEN = 1_000_000_000_000
MC_SEARCH_BRUTE_WIDTH = 4
MULTICHAIN_AMM_CONTRACT_VERSION = 2
_MC_CONTRACT_FIELDS = (
    "MC_Q64_SHIFT", "MC_Q96_SHIFT", "MC_MIN_SQRT_PRICE_X96", "MC_MAX_SQRT_PRICE_X96", "MC_FEE_PPM_DENOM",
    "MC_MIN_COINS", "MC_MAX_COINS", "MC_CURVE_A_PRECISION", "MC_CURVE_MAX_A_PRECISE", "MC_CURVE_MAX_ITERATIONS",
    "MC_CURVE_MAX_OFFPEG_MULTIPLIER_PPM", "MC_WOOFI_SCALE", "MC_WOOFI_FEE_RATE_DENOM",
    "MC_MAX_TICKS", "MC_MAX_LEVELS", "MC_MIN_HOPS", "MC_MAX_HOPS",
    "MC_GOLDEN_NUM", "MC_GOLDEN_DEN", "MC_SEARCH_BRUTE_WIDTH",
)
MULTICHAIN_AMM_KERNELS = {
    "evm_v3_v4": "mc_evm_v3_v4_quote",
    "curve_stableswap": "mc_curve_stableswap_quote",
    "woofi_pmm": "mc_woofi_pmm_quote",
    "sui_deepbook_clob": "mc_sui_deepbook_clob_quote",
    "cycle_borrow": "mc_optimal_multichain_cycle_borrow",
}
_U256_MAX = (1 << 256) - 1
_U512_MAX = (1 << 512) - 1
_MC_EVM_FIELDS = ("amount_in_used", "fee", "hook_fee", "amount_out", "sqrt_price_end_x96", "liquidity_end", "ticks_crossed", "exhausted")
_MC_CURVE_FIELDS = ("amount_out", "fee", "effective_fee_ppm", "d_invariant", "iterations_d", "iterations_y")
_MC_WOOFI_FIELDS = ("quote_notional", "fee", "amount_out", "gamma_e18", "effective_factor_e18")
_MC_DEEPBOOK_FIELDS = ("amount_in_used", "fee", "amount_out", "levels_used", "last_price_q64", "exhausted")
_MC_BORROW_FIELDS = ("borrow", "amount_out", "flash_fee", "profit", "evaluations")
_mc_contract_seen: list = [None, None, False]


def multichain_amm_contract() -> str:
    """Every rule the multi-chain AMM Rust kernels and Python twins must share, as one line (multichain_amm.rs `contract()`)."""
    values = globals()
    return f"multichain_amm/{MULTICHAIN_AMM_CONTRACT_VERSION}" + "".join(f";{name}={values[name]}" for name in _MC_CONTRACT_FIELDS)


def _mc_contract_matches(core) -> bool:
    rules = (MULTICHAIN_AMM_CONTRACT_VERSION, *map(globals().__getitem__, _MC_CONTRACT_FIELDS))
    if _mc_contract_seen[0] is core and _mc_contract_seen[1] == rules:
        return _mc_contract_seen[2]
    try:
        contract = getattr(core, "multichain_amm_contract", None)
        ok = contract is not None and contract() == multichain_amm_contract()
    except Exception:
        ok = False
    _mc_contract_seen[:] = [core, rules, ok]
    return ok


def _mc_route(kernel: str):
    """(the compiled function, "rust") when the Rust may decide, else (None, why the Python decides), resolved once (_route)."""
    return _route("multichain_amm", kernel, os.environ.get(SWITCH), MULTICHAIN_AMM_KERNELS, _mc_contract_matches)


def _mc_call(kernel: str, fields: Tuple[str, ...], twin, *args, require_rust=False) -> Dict[str, object]:
    return dict(zip(fields, _native_call("multichain_amm", MULTICHAIN_AMM_KERNELS, _mc_contract_matches, kernel, twin, args,
                                         require_rust)))


def _mc_items(value, what: str, n: Optional[int] = None, max_len: Optional[int] = None):
    """Exact tuple or list check (rejects subclasses such as LiarList) with O(1) length bound checked before reading items."""
    if type(value) not in (list, tuple):
        raise ValueError(f"{what} must be an exact tuple or list")
    if n is not None and len(value) != n:
        raise ValueError(f"{what} has {n} fields")
    if max_len is not None and len(value) > max_len:
        raise ValueError(f"{what}: {len(value)} items, at most {max_len}")
    return value


# canonical pool tuple builders (O(1) max_len checked before any item is read; strict exact tuple/list; bool/numpy.bool_ rejected)
def _mc_evm_pool(sqrt_price_x96, liquidity, ticks, zero_for_one, fee_ppm, sqrt_price_limit_x96, *, hook_fee_ppm=0) -> tuple:
    canon_ticks = tuple(
        (_amm_int(t[0], "tick sqrt_price_x96", 0, _U128_MAX), _amm_int(t[1], "tick liquidity_net", _I128_MIN, _I128_MAX))
        for t in (_mc_items(t, "a tick", 2) for t in _mc_items(ticks, "ticks", max_len=MC_MAX_TICKS))
    )
    return (
        _amm_int(sqrt_price_x96, "sqrt_price_x96", 0, _U128_MAX),
        _amm_int(liquidity, "liquidity", 0, _U128_MAX),
        canon_ticks,
        _amm_flag(zero_for_one, "zero_for_one"),
        _amm_int(fee_ppm, "fee_ppm", 0, _U32_MAX),
        _amm_int(hook_fee_ppm, "hook_fee_ppm", 0, _U32_MAX),
        _amm_int(sqrt_price_limit_x96, "sqrt_price_limit_x96", 0, _U128_MAX),
    )


def _mc_curve_pool(balances, coin_in, coin_out, a_precise, fee_ppm, *, offpeg_fee_multiplier_ppm=0, precision_multipliers=None,
                   max_iterations=MC_CURVE_MAX_ITERATIONS) -> tuple:
    bal_items = _mc_items(balances, "balances", max_len=MC_MAX_COINS)
    canon_bals = tuple(_amm_int(b, "balance", 0, _U128_MAX) for b in bal_items)
    if precision_multipliers is None:
        canon_muls = (1,) * len(canon_bals)
    else:
        mul_items = _mc_items(precision_multipliers, "precision_multipliers", max_len=MC_MAX_COINS)
        canon_muls = tuple(_amm_int(m, "precision_multiplier", 0, _U128_MAX) for m in mul_items)
    return (
        canon_bals,
        canon_muls,
        _amm_int(coin_in, "coin_in", 0, _U32_MAX),
        _amm_int(coin_out, "coin_out", 0, _U32_MAX),
        _amm_int(a_precise, "a_precise", 0, _U64_MAX),
        _amm_int(fee_ppm, "fee_ppm", 0, _U32_MAX),
        _amm_int(offpeg_fee_multiplier_ppm, "offpeg_fee_multiplier_ppm", 0, _U32_MAX),
        _amm_int(max_iterations, "max_iterations", 0, _U32_MAX),
    )


def _mc_woofi_pool(oracle_price_e18, spread_e18, coeff_e18, max_gamma_e18, max_notional_swap, base_reserve, quote_reserve,
                   fee_rate_1e5, sell_base, clock_unix_ts, oracle_timestamp, max_oracle_age_secs) -> tuple:
    return (
        _amm_int(oracle_price_e18, "oracle_price_e18", 0, _U128_MAX),
        _amm_int(spread_e18, "spread_e18", 0, _U128_MAX),
        _amm_int(coeff_e18, "coeff_e18", 0, _U128_MAX),
        _amm_int(max_gamma_e18, "max_gamma_e18", 0, _U128_MAX),
        _amm_int(max_notional_swap, "max_notional_swap", 0, _U128_MAX),
        _amm_int(base_reserve, "base_reserve", 0, _U128_MAX),
        _amm_int(quote_reserve, "quote_reserve", 0, _U128_MAX),
        _amm_int(fee_rate_1e5, "fee_rate_1e5", 0, _U32_MAX),
        _amm_flag(sell_base, "sell_base"),
        _amm_int(clock_unix_ts, "clock_unix_ts", _I64_MIN, _I64_MAX),
        _amm_int(oracle_timestamp, "oracle_timestamp", _I64_MIN, _I64_MAX),
        _amm_int(max_oracle_age_secs, "max_oracle_age_secs", 0, _U64_MAX),
    )


def _mc_deepbook_pool(levels, sell_base, taker_fee_ppm, *, lot_size=1, min_size=1) -> tuple:
    canon_levels = tuple(
        (_amm_int(l[0], "level price_q64", 0, _U128_MAX), _amm_int(l[1], "level qty", 0, _U128_MAX))
        for l in (_mc_items(l, "a level", 2) for l in _mc_items(levels, "levels", max_len=MC_MAX_LEVELS))
    )
    return (
        canon_levels,
        _amm_flag(sell_base, "sell_base"),
        _amm_int(taker_fee_ppm, "taker_fee_ppm", 0, _U32_MAX),
        _amm_int(lot_size, "lot_size", 0, _U128_MAX),
        _amm_int(min_size, "min_size", 0, _U128_MAX),
    )


# exact plain-int Python twins (line for line with multichain_amm.rs)
def _mc_sqrt_x96_in_range(v: int) -> bool:
    return MC_MIN_SQRT_PRICE_X96 <= v <= MC_MAX_SQRT_PRICE_X96


def _mc_evm_v3_v4_check(pool) -> int:
    s, _, ticks, zero_for_one, fee_ppm, hook_fee_ppm, limit = pool
    if not _mc_sqrt_x96_in_range(s):
        raise ValueError("sqrt_price_x96 out of range")
    if not _mc_sqrt_x96_in_range(limit) or (limit >= s if zero_for_one else limit <= s):
        raise ValueError("sqrt_price_limit_x96 must lie in range, beyond sqrt_price_x96 in the swap's direction")
    total_fee = fee_ppm + hook_fee_ppm
    if total_fee >= MC_FEE_PPM_DENOM:
        raise ValueError("total fee (fee_ppm + hook_fee_ppm) must be below 1,000,000")
    if len(ticks) > MC_MAX_TICKS:
        raise ValueError("too many ticks")
    prev = s
    for i, (tick_px, _) in enumerate(ticks):
        if not _mc_sqrt_x96_in_range(tick_px):
            raise ValueError("tick sqrt_price_x96 out of range")
        if not ((tick_px <= prev if i == 0 else tick_px < prev) if zero_for_one else tick_px > prev):
            raise ValueError("ticks must run strictly in the swap's direction from sqrt_price_x96")
        prev = tick_px
    return total_fee


def _mc_delta_0_x96(lo: int, hi: int, liquidity: int, up: bool) -> Optional[int]:
    if lo == hi:
        return 0
    num, den = (liquidity * (hi - lo)) << MC_Q96_SHIFT, lo * hi
    q = _ceil_div(num, den) if up else num // den
    return None if q > _U128_MAX else q


def _mc_delta_1_x96(lo: int, hi: int, liquidity: int, up: bool) -> Optional[int]:
    if lo == hi:
        return 0
    num = liquidity * (hi - lo)
    q = _ceil_div(num, 1 << MC_Q96_SHIFT) if up else num >> MC_Q96_SHIFT
    return None if q > _U128_MAX else q


def _mc_next_sqrt_x96(s: int, liquidity: int, amount: int, zero_for_one: bool) -> Optional[int]:
    if amount == 0:
        return s
    if zero_for_one:
        q = _ceil_div((liquidity * s) << MC_Q96_SHIFT, (liquidity << MC_Q96_SHIFT) + amount * s)
    else:
        q = s + ((amount << MC_Q96_SHIFT) // liquidity)
    return None if q > _U128_MAX else q


def _mc_evm_step(s: int, target: int, liquidity: int, remaining: int, total_fee_ppm: int, hook_fee_ppm: int, zero_for_one: bool) -> tuple:
    less_fee = remaining * (MC_FEE_PPM_DENOM - total_fee_ppm) // MC_FEE_PPM_DENOM
    to_target = _mc_delta_0_x96(target, s, liquidity, True) if zero_for_one else _mc_delta_1_x96(s, target, liquidity, True)
    reached = to_target is not None and to_target <= less_fee
    if reached:
        nxt = target
    else:
        nxt = _mc_next_sqrt_x96(s, liquidity, less_fee, zero_for_one)
        if nxt is None:
            raise ValueError("internal: a proved invariant failed")
    if not min(s, target) <= nxt <= max(s, target):
        raise ValueError("internal: a proved invariant failed")
    if reached:
        amount_in = to_target
    else:
        amount_in = _mc_delta_0_x96(nxt, s, liquidity, True) if zero_for_one else _mc_delta_1_x96(s, nxt, liquidity, True)
        if amount_in is None:
            raise ValueError("internal: a proved invariant failed")
    if amount_in > remaining:
        raise ValueError("internal: a proved invariant failed")
    amount_out = _mc_delta_1_x96(nxt, s, liquidity, False) if zero_for_one else _mc_delta_0_x96(s, nxt, liquidity, False)
    if amount_out is None:
        raise ValueError("overflow: a value does not fit its integer type")
    if nxt != target:
        fee = remaining - amount_in
    else:
        fee = _ceil_div(amount_in * total_fee_ppm, MC_FEE_PPM_DENOM - total_fee_ppm)
        if fee > _U128_MAX:
            raise ValueError("internal: a proved invariant failed")
    if amount_in + fee > remaining:
        raise ValueError("internal: a proved invariant failed")
    hook_fee = 0 if (hook_fee_ppm == 0 or fee == 0) else min(_ceil_div(fee * hook_fee_ppm, total_fee_ppm), fee)
    return nxt, amount_in, amount_out, fee, hook_fee


def _mc_evm_v3_v4_run(amount: int, pool, total_fee_ppm: int) -> tuple:
    s, liquidity, ticks, zero_for_one, _, hook_fee_ppm, limit = pool
    remaining, used, fee, hook_fee, out, i = amount, 0, 0, 0, 0, 0
    while remaining > 0 and s != limit:
        tick = ticks[i] if i < len(ticks) and (ticks[i][0] >= limit if zero_for_one else ticks[i][0] <= limit) else None
        target = limit if tick is None else tick[0]
        if target != s and liquidity == 0:
            if tick is None:
                raise ValueError("zero liquidity where input remains")
            s = target
        elif target != s:
            nxt, step_in, step_out, step_fee, step_hook = _mc_evm_step(
                s, target, liquidity, remaining, total_fee_ppm, hook_fee_ppm, zero_for_one
            )
            remaining -= step_in + step_fee
            used += step_in + step_fee
            fee += step_fee
            hook_fee += step_hook
            out += step_out
            if out > _U128_MAX:
                raise ValueError("overflow: a value does not fit its integer type")
            s = nxt
        if tick is not None and s == target:
            liquidity = liquidity - tick[1] if zero_for_one else liquidity + tick[1]
            if not 0 <= liquidity <= _U128_MAX:
                raise ValueError("crossing a tick drives liquidity out of range")
            i += 1
    return used, fee, hook_fee, out, s, liquidity, i, remaining > 0


def _mc_evm_v3_v4_quote_py(amount: int, pool) -> tuple:
    return _mc_evm_v3_v4_run(amount, pool, _mc_evm_v3_v4_check(pool))


def _mc_curve_get_d(xp: tuple, a_precise: int, max_iterations: int) -> Tuple[int, int]:
    """Exact Curve StableSwap-NG Vyper `get_D`: original coin order `D_P = D_P * D // x`, then `D_P //= N^N`, A_PRECISION=100."""
    n = len(xp)
    n_pow_n = 4 if n == 2 else (27 if n == 3 else 256)
    ann = a_precise * n
    s = sum(xp)
    if s > _U128_MAX:
        raise ValueError("overflow: a value does not fit its integer type")
    d = s
    ann_s_div = (ann * s) // MC_CURVE_A_PRECISION
    ann_minus_ap = ann - MC_CURVE_A_PRECISION
    for it in range(1, max_iterations + 1):
        d_p = d
        for x in xp:
            d_p = (d_p * d) // x
            if d_p > _U256_MAX:
                raise ValueError("overflow: a value does not fit its integer type")
        d_p //= n_pow_n
        d_prev = d
        n_dp = d_p * n
        num_left = ann_s_div + n_dp
        t1_mul = d * ann_minus_ap
        t2 = d_p * (n + 1)
        if n_dp > _U256_MAX or num_left > _U256_MAX or t1_mul > _U256_MAX or t2 > _U256_MAX:
            raise ValueError("overflow: a value does not fit its integer type")
        den = (t1_mul // MC_CURVE_A_PRECISION) + t2
        if den > _U256_MAX:
            raise ValueError("overflow: a value does not fit its integer type")
        if den == 0:
            raise ValueError("internal: a proved invariant failed")
        d = (num_left * d) // den
        if d > _U256_MAX:
            raise ValueError("overflow: a value does not fit its integer type")
        if abs(d - d_prev) <= 1:
            if d > _U128_MAX:
                raise ValueError("overflow: a value does not fit its integer type")
            return d, it
    raise ValueError("newton solver failed to converge within max_iterations")


def _mc_curve_get_y(i: int, j: int, x_new: int, xp: tuple, a_precise: int, d: int, max_iterations: int) -> Tuple[int, int]:
    """Curve StableSwap-NG `get_y` in original coin order with A_PRECISION=100 and ceil-rounded c (0 over-quotes vs NG)."""
    n = len(xp)
    ann = a_precise * n
    s_prime = 0
    c = d
    for k, x in enumerate(xp):
        if k == j:
            continue
        xk = x_new if k == i else x
        s_prime += xk
        if s_prime > _U256_MAX:
            raise ValueError("overflow: a value does not fit its integer type")
        c = _ceil_div(c * d, xk * n)
        if c > _U256_MAX:
            raise ValueError("overflow: a value does not fit its integer type")
    d_ap = d * MC_CURVE_A_PRECISION
    c = _ceil_div(c * d_ap, ann * n)
    if c > _U256_MAX:
        raise ValueError("overflow: a value does not fit its integer type")
    b = s_prime + (d_ap // ann)
    if b > _U256_MAX:
        raise ValueError("overflow: a value does not fit its integer type")
    y = d
    for it in range(1, max_iterations + 1):
        y_prev = y
        num = y * y + c
        two_y_b = 2 * y + b
        if num > _U512_MAX or two_y_b > _U256_MAX:
            raise ValueError("overflow: a value does not fit its integer type")
        den = two_y_b - d
        if den <= 0:
            raise ValueError("newton solver failed to converge within max_iterations")
        y = num // den
        if y > _U256_MAX:
            raise ValueError("overflow: a value does not fit its integer type")
        if abs(y - y_prev) <= 1:
            if y > _U128_MAX:
                raise ValueError("overflow: a value does not fit its integer type")
            return y, it
    raise ValueError("newton solver failed to converge within max_iterations")


def _mc_curve_dynamic_fee_ppm(xpi: int, xpj: int, base_fee_ppm: int, offpeg_multiplier_ppm: int) -> int:
    if offpeg_multiplier_ppm <= MC_FEE_PPM_DENOM or base_fee_ppm == 0:
        return base_fee_ppm
    s_xy = xpi + xpj
    if s_xy == 0:
        return base_fee_ppm
    if s_xy > _U256_MAX:
        raise ValueError("overflow: a value does not fit its integer type")
    term = (4 * xpi * xpj * (offpeg_multiplier_ppm - MC_FEE_PPM_DENOM)) // (s_xy * s_xy)
    denom = term + MC_FEE_PPM_DENOM
    dyn_fee = _ceil_div(offpeg_multiplier_ppm * base_fee_ppm, denom)
    if dyn_fee >= MC_FEE_PPM_DENOM:
        raise ValueError("effective dynamic fee reaches or exceeds 100 %")
    return dyn_fee


def _mc_curve_ready(pool) -> Tuple[tuple, int, int]:
    balances, muls, coin_in, coin_out, a_precise, fee_ppm, offpeg, max_iter = pool
    n = len(balances)
    if not MC_MIN_COINS <= n <= MC_MAX_COINS:
        raise ValueError("Curve StableSwap-NG requires 2 to 4 coins")
    if len(muls) != n:
        raise ValueError("precision_multipliers length must match balances length")
    if coin_in >= n or coin_out >= n or coin_in == coin_out:
        raise ValueError("coin_in and coin_out must be distinct valid coin indices")
    if a_precise == 0 or a_precise > MC_CURVE_MAX_A_PRECISE or a_precise * n < MC_CURVE_A_PRECISION:
        raise ValueError("a_precise must be in 1..=MC_CURVE_MAX_A_PRECISE with a_precise * n >= MC_CURVE_A_PRECISION")
    if fee_ppm >= MC_FEE_PPM_DENOM:
        raise ValueError("fee_ppm must be below 1,000,000")
    if offpeg > MC_CURVE_MAX_OFFPEG_MULTIPLIER_PPM:
        raise ValueError("offpeg_fee_multiplier_ppm exceeds maximum")
    if not 1 <= max_iter <= MC_CURVE_MAX_ITERATIONS:
        raise ValueError("max_iterations must be between 1 and 255")
    xp = []
    for b, m in zip(balances, muls):
        if m == 0:
            raise ValueError("precision_multipliers must be positive")
        if b == 0:
            raise ValueError("zero liquidity where input remains")
        scaled = b * m
        if scaled > _U128_MAX:
            raise ValueError("overflow: a value does not fit its integer type")
        xp.append(scaled)
    xp_t = tuple(xp)
    d_inv, it_d = _mc_curve_get_d(xp_t, a_precise, max_iter)
    return xp_t, d_inv, it_d


def _mc_curve_run(amount: int, pool, ready: Tuple[tuple, int, int]) -> tuple:
    _, muls, coin_in, coin_out, a_precise, fee_ppm, offpeg, max_iter = pool
    xp, d_inv, it_d = ready
    if amount == 0:
        eff_fee = _mc_curve_dynamic_fee_ppm(xp[coin_in], xp[coin_out], fee_ppm, offpeg)
        return 0, 0, eff_fee, d_inv, it_d, 0
    dx_scaled = amount * muls[coin_in]
    if dx_scaled > _U128_MAX or xp[coin_in] + dx_scaled > _U128_MAX:
        raise ValueError("overflow: a value does not fit its integer type")
    x_new = xp[coin_in] + dx_scaled
    y, it_y = _mc_curve_get_y(coin_in, coin_out, x_new, xp, a_precise, d_inv, max_iter)
    dy_scaled = xp[coin_out] - y - 1 if xp[coin_out] > y + 1 else 0
    xpi = xp[coin_in] + (dx_scaled // 2)
    xpj = min(xp[coin_out], y) + (abs(xp[coin_out] - y) // 2)
    eff_fee = _mc_curve_dynamic_fee_ppm(xpi, xpj, fee_ppm, offpeg)
    dy_gross_native = dy_scaled // muls[coin_out]
    fee = _ceil_div(dy_gross_native * eff_fee, MC_FEE_PPM_DENOM)
    if fee > _U128_MAX:
        raise ValueError("overflow: a value does not fit its integer type")
    return max(0, dy_gross_native - fee), fee, eff_fee, d_inv, it_d, it_y


def _mc_curve_stableswap_quote_py(amount: int, pool) -> tuple:
    return _mc_curve_run(amount, pool, _mc_curve_ready(pool))


def _mc_woofi_check(pool) -> None:
    (
        oracle_px, spread_e18, coeff_e18, max_gamma_e18, max_notional_swap,
        base_r, quote_r, fee_rate_1e5, _, clock_ts, oracle_ts, max_age,
    ) = pool
    if oracle_px == 0:
        raise ValueError("oracle_price_e18 must be positive")
    if spread_e18 >= MC_WOOFI_SCALE:
        raise ValueError("spread_e18 must be below 1e18")
    if coeff_e18 > MC_WOOFI_SCALE:
        raise ValueError("coeff_e18 must be at most 1e18")
    if max_gamma_e18 == 0 or max_gamma_e18 >= MC_WOOFI_SCALE:
        raise ValueError("max_gamma_e18 must be between 1 and 1e18 - 1")
    if max_notional_swap == 0:
        raise ValueError("max_notional_swap must be positive")
    if fee_rate_1e5 >= MC_WOOFI_FEE_RATE_DENOM:
        raise ValueError("fee_rate_1e5 must be below 100,000")
    if base_r == 0 or quote_r == 0:
        raise ValueError("zero liquidity where input remains")
    elapsed = clock_ts - oracle_ts
    if not 0 <= elapsed <= _I64_MAX:
        raise ValueError("clock_unix_ts is before oracle_timestamp")
    if elapsed > max_age:
        raise ValueError("stale oracle: elapsed time exceeds max_oracle_age_secs")


def _mc_woofi_run(amount: int, pool) -> tuple:
    (
        oracle_px, spread_e18, coeff_e18, max_gamma_e18, max_notional_swap,
        base_r, quote_r, fee_rate_1e5, sell_base, _, _, _,
    ) = pool
    if amount == 0:
        return 0, 0, 0, 0, MC_WOOFI_SCALE - spread_e18
    if sell_base:
        quote_notional = (amount * oracle_px) // MC_WOOFI_SCALE
        if quote_notional > _U128_MAX:
            raise ValueError("overflow: a value does not fit its integer type")
        if quote_notional > max_notional_swap:
            raise ValueError("notional cap exceeded: quote notional exceeds max_notional_swap")
        gamma_e18 = _ceil_div(coeff_e18 * quote_notional, MC_WOOFI_SCALE)
        if gamma_e18 > _U128_MAX:
            raise ValueError("overflow: a value does not fit its integer type")
        if gamma_e18 > max_gamma_e18:
            raise ValueError("max gamma exceeded: sPMM gamma exceeds max_gamma_e18")
        total_drag = spread_e18 + gamma_e18
        if total_drag >= MC_WOOFI_SCALE:
            raise ValueError("excessive impact: spread plus gamma reaches or exceeds 100 %")
        factor_e18 = MC_WOOFI_SCALE - total_drag
        quote_gross = (quote_notional * factor_e18) // MC_WOOFI_SCALE
        if quote_gross > _U128_MAX:
            raise ValueError("overflow: a value does not fit its integer type")
        if quote_gross > quote_r:
            raise ValueError("insufficient reserve: quote exceeds pool inventory")
        fee = _ceil_div(quote_gross * fee_rate_1e5, MC_WOOFI_FEE_RATE_DENOM)
        if fee > _U128_MAX:
            raise ValueError("overflow: a value does not fit its integer type")
        return quote_notional, fee, quote_gross - fee, gamma_e18, factor_e18
    fee = _ceil_div(amount * fee_rate_1e5, MC_WOOFI_FEE_RATE_DENOM)
    if fee > _U128_MAX:
        raise ValueError("overflow: a value does not fit its integer type")
    quote_notional = amount - fee
    if quote_notional == 0:
        return 0, fee, 0, 0, MC_WOOFI_SCALE - spread_e18
    if quote_notional > max_notional_swap:
        raise ValueError("notional cap exceeded: quote notional exceeds max_notional_swap")
    gamma_e18 = _ceil_div(coeff_e18 * quote_notional, MC_WOOFI_SCALE)
    if gamma_e18 > _U128_MAX:
        raise ValueError("overflow: a value does not fit its integer type")
    if gamma_e18 > max_gamma_e18:
        raise ValueError("max gamma exceeded: sPMM gamma exceeds max_gamma_e18")
    total_drag = spread_e18 + gamma_e18
    if total_drag >= MC_WOOFI_SCALE:
        raise ValueError("excessive impact: spread plus gamma reaches or exceeds 100 %")
    factor_e18 = MC_WOOFI_SCALE - total_drag
    base_gross = (quote_notional * MC_WOOFI_SCALE) // oracle_px
    if base_gross > _U128_MAX:
        raise ValueError("overflow: a value does not fit its integer type")
    amount_out = (base_gross * factor_e18) // MC_WOOFI_SCALE
    if amount_out > _U128_MAX:
        raise ValueError("overflow: a value does not fit its integer type")
    if amount_out > base_r:
        raise ValueError("insufficient reserve: quote exceeds pool inventory")
    return quote_notional, fee, amount_out, gamma_e18, factor_e18


def _mc_woofi_pmm_quote_py(amount: int, pool) -> tuple:
    _mc_woofi_check(pool)
    return _mc_woofi_run(amount, pool)


def _mc_deepbook_check(pool) -> None:
    levels, sell_base, taker_fee_ppm, lot_size, min_size = pool
    if taker_fee_ppm >= MC_FEE_PPM_DENOM:
        raise ValueError("taker_fee_ppm must be below 1,000,000")
    if lot_size == 0:
        raise ValueError("lot_size must be positive")
    if min_size == 0 or min_size < lot_size or min_size % lot_size != 0:
        raise ValueError("min_size must be a positive multiple of lot_size")
    if len(levels) > MC_MAX_LEVELS:
        raise ValueError("too many book levels")
    prev = None
    for price, qty in levels:
        if price == 0:
            raise ValueError("level price_q64 must be positive")
        if qty == 0 or qty % lot_size != 0:
            raise ValueError("level qty must be a positive multiple of lot_size")
        if prev is not None:
            ordered = price < prev if sell_base else price > prev
            if not ordered:
                raise ValueError("levels must be strictly monotonic in price for the swap direction")
        prev = price


def _mc_deepbook_run(amount: int, pool) -> tuple:
    levels, sell_base, fee_rate, lot_size, min_size = pool
    one = 1 << MC_Q64_SHIFT
    if amount == 0:
        return 0, 0, 0, 0, 0, False
    if sell_base:
        total_raw_fee = _ceil_div(amount * fee_rate, MC_FEE_PPM_DENOM)
        if total_raw_fee > _U128_MAX:
            raise ValueError("overflow: a value does not fit its integer type")
        total_raw_base = amount - total_raw_fee
        if (total_raw_base // lot_size) * lot_size < min_size:
            raise ValueError("below min_size: order cannot fill DeepBook V3 minimum base size")
    remaining, used, fee, out, levels_used, last_price, base_filled_total = amount, 0, 0, 0, 0, 0, 0
    stopped_on_partial = False
    for price, qty in levels:
        max_in_net = qty if sell_base else _ceil_div(qty * price, one)
        if max_in_net > _U128_MAX:
            raise ValueError("overflow: a value does not fit its integer type")
        max_fee = _ceil_div(max_in_net * fee_rate, MC_FEE_PPM_DENOM - fee_rate)
        if max_fee > _U128_MAX or max_in_net + max_fee > _U128_MAX:
            raise ValueError("overflow: a value does not fit its integer type")
        with_fee = max_in_net + max_fee
        if remaining >= with_fee:
            step_out = (qty * price) >> MC_Q64_SHIFT if sell_base else qty
            if step_out > _U128_MAX:
                raise ValueError("overflow: a value does not fit its integer type")
            remaining -= with_fee
            used += with_fee
            fee += max_fee
            out += step_out
            base_filled_total += qty
            if out > _U128_MAX or base_filled_total > _U128_MAX:
                raise ValueError("overflow: a value does not fit its integer type")
            levels_used += 1
            last_price = price
            if remaining == 0:
                break
        else:
            raw_fee = _ceil_div(remaining * fee_rate, MC_FEE_PPM_DENOM)
            if raw_fee > _U128_MAX:
                raise ValueError("overflow: a value does not fit its integer type")
            net_in = remaining - raw_fee
            if sell_base:
                raw_base = min(net_in, qty)
            else:
                q_base = (net_in << MC_Q64_SHIFT) // price
                if q_base > _U128_MAX:
                    raise ValueError("overflow: a value does not fit its integer type")
                raw_base = min(q_base, qty)
            base_filled = (raw_base // lot_size) * lot_size
            stopped_on_partial = True
            if base_filled == 0:
                break
            req_net = base_filled if sell_base else _ceil_div(base_filled * price, one)
            if req_net > _U128_MAX:
                raise ValueError("overflow: a value does not fit its integer type")
            step_fee = _ceil_div(req_net * fee_rate, MC_FEE_PPM_DENOM - fee_rate)
            if step_fee > _U128_MAX or req_net + step_fee > _U128_MAX:
                raise ValueError("overflow: a value does not fit its integer type")
            step_used = req_net + step_fee
            if step_used > remaining:
                raise ValueError("internal: a proved invariant failed")
            step_out = (base_filled * price) >> MC_Q64_SHIFT if sell_base else base_filled
            if step_out > _U128_MAX:
                raise ValueError("overflow: a value does not fit its integer type")
            remaining -= step_used
            used += step_used
            fee += step_fee
            out += step_out
            base_filled_total += base_filled
            if out > _U128_MAX or base_filled_total > _U128_MAX:
                raise ValueError("overflow: a value does not fit its integer type")
            levels_used += 1
            last_price = price
            break
    book_exhausted = (not stopped_on_partial) and remaining > 0
    if base_filled_total < min_size and (not book_exhausted or not sell_base):
        raise ValueError("DeepBook fill below min_size")
    return used, fee, out, levels_used, last_price, book_exhausted


def _mc_sui_deepbook_clob_quote_py(amount: int, pool) -> tuple:
    _mc_deepbook_check(pool)
    return _mc_deepbook_run(amount, pool)


def _mc_hop_ready(hop):
    kind, pool = hop
    if kind == "evm_v3_v4":
        total_fee = _mc_evm_v3_v4_check(pool)

        def deliver(x: int) -> Optional[int]:
            try:
                q = _mc_evm_v3_v4_run(x, pool, total_fee)
            except ValueError:
                return None
            return None if q[7] else q[3]
        return deliver
    if kind == "curve_stableswap":
        ready = _mc_curve_ready(pool)

        def deliver(x: int) -> Optional[int]:
            try:
                return _mc_curve_run(x, pool, ready)[0]
            except ValueError:
                return None
        return deliver
    if kind == "woofi_pmm":
        _mc_woofi_check(pool)

        def deliver(x: int) -> Optional[int]:
            try:
                return _mc_woofi_run(x, pool)[2]
            except ValueError:
                return None
        return deliver
    if kind == "sui_deepbook_clob":
        _mc_deepbook_check(pool)

        def deliver(x: int) -> Optional[int]:
            try:
                q = _mc_deepbook_run(x, pool)
            except ValueError:
                return None
            return None if q[5] else q[2]
        return deliver
    raise ValueError("a hop's kind is evm_v3_v4, curve_stableswap, woofi_pmm or sui_deepbook_clob")


def _mc_optimal_borrow_py(hops, flash_fee_num: int, flash_fee_den: int, borrow_min: int, borrow_max: int) -> tuple:
    """multichain_amm.rs `optimal_multichain_cycle_borrow`, step for step (exact same probes and evaluation count)."""
    if not MC_MIN_HOPS <= len(hops) <= MC_MAX_HOPS:
        raise ValueError("a cycle has 2 to 4 hops")
    if flash_fee_den == 0 or flash_fee_num > flash_fee_den:
        raise ValueError("the flash fee must be at most 100 % (flash_fee_num <= flash_fee_den)")
    if borrow_min > borrow_max:
        raise ValueError("borrow_min above borrow_max")
    deliver = [_mc_hop_ready(h) for h in hops]
    evaluations = 0

    def price(x: int):
        nonlocal evaluations
        evaluations += 1
        amount = x
        for hop in deliver:
            amount = hop(amount)
            if amount is None:
                return None
        fee = _ceil_div(x * flash_fee_num, flash_fee_den)
        cost = x + fee
        if cost > _U128_MAX:
            return None
        profit = amount - cost
        if not -_I128_MAX <= profit <= _I128_MAX:
            return None
        return profit, amount, fee

    def better(p, q) -> bool:
        return p is not None and (q is None or p[0] > q[0])

    def central(r: int, lo: int, hi: int) -> bool:
        return 4 * (r - lo) >= hi - lo and 4 * (r - lo) <= 3 * (hi - lo)

    step = lambda w: max(w * MC_GOLDEN_NUM // MC_GOLDEN_DEN, w // 2 + 1)    # noqa: E731
    a, b = borrow_min, borrow_max
    if b - a > MC_SEARCH_BRUTE_WIDTH:
        x1, x2 = b - step(b - a), a + step(b - a)
        f1, f2 = price(x1), price(x2)
        while b - a > MC_SEARCH_BRUTE_WIDTH:
            if better(f2, f1):
                a, x1, f1 = x1, x2, f2
                if b - a <= MC_SEARCH_BRUTE_WIDTH:
                    break
                x2 = a + step(b - a)
                if not (x1 < x2 and central(x1, a, b)):
                    x1 = b - step(b - a)
                    f1 = price(x1)
                f2 = price(x2)
            else:
                b, x2, f2 = x2, x1, f1
                if b - a <= MC_SEARCH_BRUTE_WIDTH:
                    break
                x1 = b - step(b - a)
                if not (x1 < x2 and central(x2, a, b)):
                    x2 = a + step(b - a)
                    f2 = price(x2)
                f1 = price(x1)
    best = None
    for x in range(a, b + 1):
        r = price(x)
        if r is not None and (best is None or r[0] > best[1][0] or (r[0] == best[1][0] and x < best[0])):
            best = (x, r)
    if best is None:
        raise ValueError("no borrow in the range can be filled in full")
    borrow, (profit, out, fee) = best
    return borrow, out, fee, profit, evaluations


# public multi-chain bridge wrappers
def fast_evm_v3_v4_quote(amount_in, sqrt_price_x96, liquidity, ticks, zero_for_one, fee_ppm, sqrt_price_limit_x96, *,
                         hook_fee_ppm=0) -> Dict[str, object]:
    """Exact-input Q64.96 (sqrtPriceX96) multi-tick quote for EVM/HyperEVM Uniswap V3/V4 and Algebra pools.

    CALLER CONTRACT: Callers MUST supply the complete sorted list of ALL initialized ticks between `sqrt_price_x96`
    and `sqrt_price_limit_x96` in the swap direction (nearest first; one at `sqrt_price_x96` may lead a `zero_for_one`
    list). Omitting an intermediate initialized tick causes liquidity over that stretch to be mispriced. Zero-liquidity
    gaps before a listed tick are crossed for free; an empty tail with input remaining is refused fail-closed.
    """
    amount = _amm_int(amount_in, "amount_in", 0, _U128_MAX)
    pool = _mc_evm_pool(sqrt_price_x96, liquidity, ticks, zero_for_one, fee_ppm, sqrt_price_limit_x96, hook_fee_ppm=hook_fee_ppm)
    return _mc_call("evm_v3_v4", _MC_EVM_FIELDS, _mc_evm_v3_v4_quote_py, amount, pool)


def fast_curve_stableswap_quote(amount_in, balances, coin_in, coin_out, a_precise, fee_ppm, *, offpeg_fee_multiplier_ppm=0,
                                precision_multipliers=None, max_iterations=MC_CURVE_MAX_ITERATIONS) -> Dict[str, object]:
    """Exact-input Curve StableSwap-NG quote (n_coins 2..=4) using explicit `a_precise` (`A * A_PRECISION`, `A_PRECISION=100`),
    original coin order `D_P / N^N` Newton-Raphson invariant `D` & `get_y` bounded by `max_iterations <= 255`, fail-closed
    non-convergence, `fee_ppm` rounded up, and dynamic `offpeg_fee_multiplier_ppm`."""
    amount = _amm_int(amount_in, "amount_in", 0, _U128_MAX)
    pool = _mc_curve_pool(
        balances, coin_in, coin_out, a_precise, fee_ppm,
        offpeg_fee_multiplier_ppm=offpeg_fee_multiplier_ppm,
        precision_multipliers=precision_multipliers,
        max_iterations=max_iterations,
    )
    return _mc_call("curve_stableswap", _MC_CURVE_FIELDS, _mc_curve_stableswap_quote_py, amount, pool)


def fast_woofi_pmm_quote(amount_in, oracle_price_e18, spread_e18, coeff_e18, max_gamma_e18, max_notional_swap, base_reserve,
                         quote_reserve, fee_rate_1e5, sell_base, clock_unix_ts, oracle_timestamp,
                         max_oracle_age_secs) -> Dict[str, object]:
    """Exact-input WOOFi WooPPV2 sPMM v2 fixed-point quote (1e18 scale, 1e5 quote-leg fee, explicit clock).

    PARAMETER UNITS & BOUNDS (matching on-chain `WooPPV2.sol`):
      - `oracle_price_e18`: quote per base scaled by `1e18` (`> 0`).
      - `spread_e18`: half-spread `s` scaled by `1e18` (`0 <= spread_e18 < 1e18`; 10 bps = `1_000_000_000_000_000`).
      - `coeff_e18`: slippage coefficient `k` scaled by `1e18` (`0 <= coeff_e18 <= 1e18`); slippage is
        `gamma_e18 = ceil(coeff_e18 * quote_notional / 1e18)` (NO division by `quote_reserve`).
      - `max_gamma_e18`: fail-closed ceiling on `gamma_e18` (`1 <= max_gamma_e18 < 1e18`).
      - `max_notional_swap`: fail-closed ceiling on quote-side notional in raw quote units (`> 0`).
      - `base_reserve`, `quote_reserve`: pool inventory in raw token units (`> 0`).
      - `fee_rate_1e5`: quote-leg fee in parts per `100_000` (`0 <= fee_rate_1e5 < 100_000`), rounded UP on gross quote
        output (`sell_base=True`) or quote input (`sell_base=False`).
      - `clock_unix_ts`, `oracle_timestamp`, `max_oracle_age_secs`: deterministic freshness guard (fails closed on skew/stale).
    """
    amount = _amm_int(amount_in, "amount_in", 0, _U128_MAX)
    pool = _mc_woofi_pool(
        oracle_price_e18, spread_e18, coeff_e18, max_gamma_e18, max_notional_swap, base_reserve, quote_reserve,
        fee_rate_1e5, sell_base, clock_unix_ts, oracle_timestamp, max_oracle_age_secs,
    )
    return _mc_call("woofi_pmm", _MC_WOOFI_FIELDS, _mc_woofi_pmm_quote_py, amount, pool)


def fast_sui_deepbook_clob_quote(amount_in, levels, sell_base, taker_fee_ppm, *, lot_size=1, min_size=1) -> Dict[str, object]:
    """Exact-input Sui DeepBook V3 / CLOB level-walking quote across strictly monotonic `(price_q64, qty)` book levels
    with exact `lot_size` partial-fill flooring, fail-closed `min_size` enforcement, `taker_fee_ppm` rounded up, and
    partial-fill `exhausted` flag when the book is consumed."""
    amount = _amm_int(amount_in, "amount_in", 0, _U128_MAX)
    pool = _mc_deepbook_pool(levels, sell_base, taker_fee_ppm, lot_size=lot_size, min_size=min_size)
    return _mc_call("sui_deepbook_clob", _MC_DEEPBOOK_FIELDS, _mc_sui_deepbook_clob_quote_py, amount, pool)


_MC_HOP_BUILDERS = {
    "evm_v3_v4": _mc_evm_pool,
    "curve_stableswap": _mc_curve_pool,
    "woofi_pmm": _mc_woofi_pool,
    "sui_deepbook_clob": _mc_deepbook_pool,
}


def _mc_hop(spec) -> tuple:
    if not isinstance(spec, dict):
        raise ValueError("a hop is a dict with kind 'evm_v3_v4', 'curve_stableswap', 'woofi_pmm' or 'sui_deepbook_clob'")
    kind = spec.get("kind")
    if type(kind) is not str or kind not in _MC_HOP_BUILDERS:
        raise ValueError("a hop is a dict with kind 'evm_v3_v4', 'curve_stableswap', 'woofi_pmm' or 'sui_deepbook_clob'")
    args = {k: v for k, v in spec.items() if k != "kind"}
    try:
        return kind, _MC_HOP_BUILDERS[kind](**args)
    except TypeError as e:
        raise ValueError(f"a {kind} hop: {e}") from None


def fast_optimal_multichain_cycle_borrow(hops, flash_fee_num, flash_fee_den, borrow_max, *, borrow_min=0) -> Dict[str, object]:
    """Optimal flash borrow in [borrow_min, borrow_max] across a 2-4 hop mixed multi-chain cycle (evm_v3_v4, curve_stableswap,
    woofi_pmm, sui_deepbook_clob) with exact flash-loan fee ceil(borrow * flash_fee_num / flash_fee_den) (no silent default)
    and PR #320's middle-half re-seeded golden-section search."""
    canon = tuple(_mc_hop(h) for h in _mc_items(hops, "hops", max_len=MC_MAX_HOPS))
    args = (
        canon,
        _amm_int(flash_fee_num, "flash_fee_num", 0, _U64_MAX),
        _amm_int(flash_fee_den, "flash_fee_den", 0, _U64_MAX),
        _amm_int(borrow_min, "borrow_min", 0, _U64_MAX),
        _amm_int(borrow_max, "borrow_max", 0, _U64_MAX),
    )
    out = _mc_call("cycle_borrow", _MC_BORROW_FIELDS, _mc_optimal_borrow_py, *args)
    out["profitable"] = out["profit"] > 0
    return out


# ------------------------------------------------------------------------------------------------ fleet kernels (Wave 49 S2-B)
# Exact integer decision kernels for the 11-bot fleet's EVM keepers: OpenZeppelin ERC-4626 previews (+ Pendle PT implied APR and
# a Pyth vs Chainlink oracle-lag edge), a Priority Gas Auction Tullock-Nash tip, and a HyperCore vs HyperEVM two-leg basis
# pricer. Each kernel has a compiled Rust implementation (rust/apex-core/src/fleet_kernels.rs), the plain-int Python twin below
# and a JS BigInt twin (rust/apex-napi/fleet_twins.mjs); Rust is dispatched only when registered AND its contract() matches
# fleet_kernels_contract() verbatim. Every clock reading is an argument. Nothing here sends a transaction.
FK_BPS_DENOM = 10_000
FK_PPM_DENOM = 1_000_000
FK_E18 = 1_000_000_000_000_000_000
FK_USD_E6 = 1_000_000
FK_NOTIONAL_DIVISOR = 1_000_000_000_000_000_000_000_000_000_000   # size_e18 * px_e18 / 1e30 = USD e6
FK_SECONDS_PER_YEAR = 31_536_000                                  # Pendle annualises over 365 days
FK_ERC4626_MAX_DECIMALS_OFFSET = 18
FK_PGA_MAX_COMPETITORS = 10_000
FK_PGA_MODEL_TULLOCK = 1                                          # the PGA rule: Tullock lottery contest, symmetric pure NE
FLEET_KERNELS_CONTRACT_VERSION = 1
_FK_CONTRACT_FIELDS = (
    "FK_BPS_DENOM", "FK_PPM_DENOM", "FK_E18", "FK_USD_E6", "FK_NOTIONAL_DIVISOR", "FK_SECONDS_PER_YEAR",
    "FK_ERC4626_MAX_DECIMALS_OFFSET", "FK_PGA_MAX_COMPETITORS", "FK_PGA_MODEL_TULLOCK",
)
FLEET_KERNELS = {
    "erc4626_pendle": "mc_erc4626_pendle_quote",
    "pga_nash_tip": "mc_pga_nash_tip_wei",
    "hypercore_evm_arb": "mc_hypercore_evm_arb_quote",
}
_FK_VAULT_FIELDS = ("preview_deposit", "preview_mint", "preview_withdraw", "preview_redeem", "assets_per_share_e18")
_FK_PENDLE_FIELDS = ("pt_to_asset_e18", "seconds_to_expiry", "discount_to_par_e18", "discount_to_par_bps", "implied_apr_bps",
                     "yield_spread_bps")
_FK_ORACLE_FIELDS = ("gap_bps", "conf_adjusted_gap_bps", "edge_bps", "direction", "fast_age_secs", "slow_age_secs", "edge_ok")
_FK_PGA_FIELDS = ("tip_wei", "net_ev_wei", "should_bid", "prize_wei", "nash_tip_wei", "tip_cap_wei", "win_prob_bps", "capped")
_FK_ARB_FIELDS = ("buy_px_e18", "sell_px_e18", "buy_notional_usd_e6", "sell_notional_usd_e6", "fees_usd_e6", "gas_usd_e6",
                  "gross_pnl_usd_e6", "net_ev_usd_e6", "basis_bps", "edge_bps", "profitable")
_FK_OVERFLOW = "overflow: a value does not fit its integer type"
_fk_contract_seen: list = [None, None, False]


def fleet_kernels_contract() -> str:
    """Every rule the fleet Rust kernels and the Python/JS twins must share, as one line (fleet_kernels.rs `contract()`)."""
    values = globals()
    return f"fleet_kernels/{FLEET_KERNELS_CONTRACT_VERSION}" + "".join(f";{name}={values[name]}" for name in _FK_CONTRACT_FIELDS)


def _fk_contract_matches(core) -> bool:
    rules = (FLEET_KERNELS_CONTRACT_VERSION, *map(globals().__getitem__, _FK_CONTRACT_FIELDS))
    if _fk_contract_seen[0] is core and _fk_contract_seen[1] == rules:
        return _fk_contract_seen[2]
    try:
        contract = getattr(core, "fleet_kernels_contract", None)
        ok = contract is not None and contract() == fleet_kernels_contract()
    except Exception:
        ok = False
    _fk_contract_seen[:] = [core, rules, ok]
    return ok


def _fk_route(kernel: str):
    """(the compiled function, "rust") when the Rust may decide, else (None, why the Python decides), resolved once (_route)."""
    return _route("fleet_kernels", kernel, os.environ.get(SWITCH), FLEET_KERNELS, _fk_contract_matches)


def _fleet_kernels_status() -> Dict[str, object]:
    """The same report for the fleet kernels (Wave 49 S2-B), checked against their own contract."""
    routes = {k: _fk_route(k) for k in FLEET_KERNELS}
    return {
        "kernels": {k: ("rust" if r[0] is not None else "python") for k, r in routes.items()},
        "reasons": {k: r[1] for k, r in routes.items()},
        "contract": fleet_kernels_contract(),
    }


def _fk_call(kernel: str, twin, *args, require_rust=False) -> tuple:
    return tuple(_native_call("fleet_kernels", FLEET_KERNELS, _fk_contract_matches, kernel, twin, args, require_rust))


# exact plain-int Python twins (line for line with fleet_kernels.rs)
def _fk_floor(a: int, b: int, d: int) -> int:
    q = a * b // d
    if q > _U128_MAX:
        raise ValueError(_FK_OVERFLOW)
    return q


def _fk_ceil(a: int, b: int, d: int) -> int:
    q = -(-(a * b) // d)
    if q > _U128_MAX:
        raise ValueError(_FK_OVERFLOW)
    return q


def _fk_pos(mag: int) -> int:
    if mag > _I128_MAX:
        raise ValueError(_FK_OVERFLOW)
    return mag


def _fk_neg(mag: int) -> int:
    if mag > 1 << 127:
        raise ValueError(_FK_OVERFLOW)
    return -mag


def _fk_signed(negative: bool, mag: int) -> int:
    return _fk_neg(mag) if negative else _fk_pos(mag)


def _fk_i128(v: int) -> int:
    if not _I128_MIN <= v <= _I128_MAX:
        raise ValueError(_FK_OVERFLOW)
    return v


def _fk_age(ts: int, now: int, max_age: int, future: str, stale: str) -> int:
    if ts > now:
        raise ValueError(future)
    a = now - ts
    if a > max_age:
        raise ValueError(f"stale: {stale}")
    return a


def _fk_pendle_py(p: tuple) -> tuple:
    pt, sy, expiry, now, reference = p
    if pt == 0:
        raise ValueError("pt_to_sy_rate_e18 must be positive")
    if sy == 0:
        raise ValueError("sy_exchange_rate_e18 must be positive")
    if now >= expiry:
        raise ValueError("expired: the Pendle market is at or past expiry")
    tte = expiry - now
    x = _fk_floor(pt, sy, FK_E18)
    if x == 0:
        raise ValueError("pt_to_asset rate floors to zero")
    if x > _I128_MAX:
        raise ValueError(_FK_OVERFLOW)
    negative = x > FK_E18
    mag = x - FK_E18 if negative else FK_E18 - x
    discount_e18 = _fk_signed(negative, mag)
    discount_bps = _fk_signed(negative, mag // (FK_E18 // FK_BPS_DENOM))
    implied = _fk_signed(negative, _fk_floor(mag, FK_BPS_DENOM * FK_SECONDS_PER_YEAR, x) // tte)
    return x, tte, discount_e18, discount_bps, implied, _fk_i128(implied - reference)


def _fk_oracle_py(o: tuple) -> tuple:
    fast, conf, fast_ts, slow, slow_ts, now, max_fast, max_slow, cost, min_edge = o
    if fast == 0 or slow == 0:
        raise ValueError("oracle prices must be positive")
    if conf >= fast:
        raise ValueError("fast_conf_e18 must be below fast_price_e18")
    if cost > FK_BPS_DENOM:
        raise ValueError("cost_bps must be at most 10000")
    if min_edge > FK_BPS_DENOM:
        raise ValueError("min_edge_bps must be at most 10000")
    fast_age = _fk_age(fast_ts, now, max_fast, "fast_publish_ts is after now_ts (clock skew)",
                       "fast oracle (Pyth) is older than max_fast_age_secs")
    slow_age = _fk_age(slow_ts, now, max_slow, "slow_updated_ts is after now_ts (clock skew)",
                       "slow oracle (Chainlink) is older than max_slow_age_secs")
    direction = (fast > slow) - (fast < slow)
    gap = abs(fast - slow)
    gap_bps = _fk_floor(gap, FK_BPS_DENOM, slow)
    conf_adj = _fk_floor(max(gap - conf, 0), FK_BPS_DENOM, slow)
    edge = _fk_pos(conf_adj) - cost
    return gap_bps, conf_adj, edge, direction, fast_age, slow_age, direction != 0 and edge > 0 and edge >= min_edge


def _fk_erc4626_pendle_py(vault: tuple, pendle: Optional[tuple], oracle: Optional[tuple]) -> tuple:
    total_assets, total_supply, offset, assets_in, shares_in = vault
    if offset > FK_ERC4626_MAX_DECIMALS_OFFSET:
        raise ValueError("decimals_offset must be at most 18")
    va = total_assets + 1
    if va > _U128_MAX:
        raise ValueError(_FK_OVERFLOW)
    vs = total_supply + 10 ** offset
    if vs > _U128_MAX:
        raise ValueError(_FK_OVERFLOW)
    preview = (
        _fk_floor(assets_in, vs, va),
        _fk_ceil(shares_in, va, vs),
        _fk_ceil(assets_in, vs, va),
        _fk_floor(shares_in, va, vs),
        _fk_floor(FK_E18, va, vs),
    )
    p_out = None if pendle is None else _fk_pendle_py(pendle)
    o_out = None if oracle is None else _fk_oracle_py(oracle)
    return (*preview, p_out, o_out)


def _fk_pga_py(gross: int, gas: int, n: int, p: int, share: int) -> tuple:
    if gross > _I128_MAX:
        raise ValueError("gross_ev_wei must be at most 2^127 - 1")
    if gas > _I128_MAX:
        raise ValueError("base_gas_cost_wei must be at most 2^127 - 1")
    if n > FK_PGA_MAX_COMPETITORS:
        raise ValueError("competitor_count must be at most 10000")
    if p > FK_BPS_DENOM:
        raise ValueError("inclusion_prob_bps must be at most 10000")
    if share > FK_BPS_DENOM:
        raise ValueError("max_tip_share_bps must be at most 10000")
    tip_cap = _fk_floor(gross, share, FK_BPS_DENOM)
    if gross <= gas:
        return 0, _fk_neg(_fk_ceil(gas - gross, p, FK_BPS_DENOM)), False, 0, 0, tip_cap, 0, False
    prize = _fk_floor(gross - gas, p, FK_BPS_DENOM)
    k = n + 1
    nash = _fk_floor(prize, k - 1, k * k)
    tip = min(nash, tip_cap)
    rivals = (k - 1) * nash
    den = tip + rivals
    if rivals > _U128_MAX or den > _U128_MAX:
        raise ValueError(_FK_OVERFLOW)
    if den == 0:
        win_value, win_bps = prize // k, FK_BPS_DENOM // k
    else:
        win_value, win_bps = _fk_floor(prize, tip, den), _fk_floor(FK_BPS_DENOM, tip, den)
    net = _fk_pos(win_value) - _fk_pos(tip)
    should_bid = net > 0
    return (tip if should_bid else 0), net, should_bid, prize, nash, tip_cap, win_bps, tip < nash


def _fk_arb_py(a: tuple) -> tuple:
    (size, core_px, evm_px, buy_on_evm, core_fee, evm_fee, slip, gas_wei, hype_px, min_profit, now_ms, core_ms, evm_ms, hype_ms,
     max_age) = a
    for value, what in ((size, "size_e18"), (core_px, "core_px_e18"), (evm_px, "evm_px_e18"), (hype_px, "hype_px_e18")):
        if value == 0:
            raise ValueError(f"{what} must be positive")
    if core_fee >= FK_PPM_DENOM or evm_fee >= FK_PPM_DENOM:
        raise ValueError("fees must be below 1000000 ppm")
    if slip >= FK_BPS_DENOM:
        raise ValueError("slippage_bps must be below 10000")
    if min_profit > _I128_MAX:
        raise ValueError("min_profit_usd_e6 must be at most 2^127 - 1")
    _fk_age(core_ms, now_ms, max_age, "core_quote_ms is after now_ms (clock skew)", "HyperCore quote is older than max_quote_age_ms")
    _fk_age(evm_ms, now_ms, max_age, "evm_quote_ms is after now_ms (clock skew)", "HyperEVM quote is older than max_quote_age_ms")
    _fk_age(hype_ms, now_ms, max_age, "hype_px_ms is after now_ms (clock skew)", "HYPE price is older than max_quote_age_ms")
    buy_raw, sell_raw, buy_fee_ppm, sell_fee_ppm = (
        (evm_px, core_px, evm_fee, core_fee) if buy_on_evm else (core_px, evm_px, core_fee, evm_fee))
    buy_px = _fk_ceil(buy_raw, FK_BPS_DENOM + slip, FK_BPS_DENOM)
    sell_px = _fk_floor(sell_raw, FK_BPS_DENOM - slip, FK_BPS_DENOM)
    buy_notional = _fk_ceil(size, buy_px, FK_NOTIONAL_DIVISOR)
    sell_notional = _fk_floor(size, sell_px, FK_NOTIONAL_DIVISOR)
    fees = _fk_ceil(buy_notional, buy_fee_ppm, FK_PPM_DENOM) + _fk_ceil(sell_notional, sell_fee_ppm, FK_PPM_DENOM)
    if fees > _U128_MAX:
        raise ValueError(_FK_OVERFLOW)
    gas_usd = _fk_ceil(gas_wei, hype_px, FK_NOTIONAL_DIVISOR)
    gross = _fk_pos(sell_notional) - _fk_pos(buy_notional)
    if fees + gas_usd > _U128_MAX:
        raise ValueError(_FK_OVERFLOW)
    net = _fk_i128(gross - _fk_pos(fees + gas_usd))
    if sell_raw >= buy_raw:
        basis = _fk_pos(_fk_floor(sell_raw - buy_raw, FK_BPS_DENOM, buy_raw))
    else:
        basis = _fk_neg(_fk_ceil(buy_raw - sell_raw, FK_BPS_DENOM, buy_raw))
    if net >= 0:
        edge = _fk_pos(_fk_floor(net, FK_BPS_DENOM, buy_notional))
    else:
        edge = _fk_neg(_fk_ceil(-net, FK_BPS_DENOM, buy_notional))
    return (buy_px, sell_px, buy_notional, sell_notional, fees, gas_usd, gross, net, basis, edge,
            net > 0 and net >= min_profit)


def _fk_section(value, what: str, required: Tuple[str, ...], optional: Dict[str, int]) -> dict:
    """A dict section with exactly the known keys: every required key present, unknown keys refused (a typo never defaults)."""
    if not isinstance(value, dict):
        raise ValueError(f"{what} must be a dict")
    unknown = sorted(set(value) - set(required) - set(optional))
    if unknown:
        raise ValueError(f"{what}: unknown field(s) {', '.join(map(str, unknown))}")
    missing = [k for k in required if k not in value]
    if missing:
        raise ValueError(f"{what}: missing required field(s) {', '.join(missing)}")
    return {**optional, **value}


# public fleet bridge wrappers
def fast_erc4626_pendle_quote(total_assets, total_supply, *, decimals_offset=0, assets_in=0, shares_in=0, pendle=None,
                              oracle=None) -> Dict[str, object]:
    """OpenZeppelin ERC-4626 (v4.9 / v5) previews with virtual shares (totalSupply + 10^decimals_offset, totalAssets + 1):
    previewDeposit & previewRedeem round down, previewMint & previewWithdraw round up, plus `assets_per_share_e18`.

    `pendle` (optional dict): pt_to_sy_rate_e18, sy_exchange_rate_e18 (assets per SY, 1e18), expiry_ts, now_ts,
    reference_apr_bps=0 -> PT price in assets, discount to par, simple (non-compounded) implied APR to expiry and its spread
    over the reference, signed values rounded toward zero; refused at or after expiry.

    `oracle` (optional dict): fast_price_e18 (Pyth), fast_conf_e18=0, fast_publish_ts, slow_price_e18 (Chainlink),
    slow_updated_ts, now_ts, max_fast_age_secs, max_slow_age_secs, cost_bps=0, min_edge_bps -> gap bps vs the slow oracle,
    confidence-adjusted gap, edge net of cost, direction (+1 the slow oracle should rise), ages and `edge_ok`. A stale or
    future-dated reading is refused. Any section's refusal refuses the call (ValueError)."""
    vault = (
        _amm_int(total_assets, "total_assets", 0, _U128_MAX),
        _amm_int(total_supply, "total_supply", 0, _U128_MAX),
        _amm_int(decimals_offset, "decimals_offset", 0, _U32_MAX),
        _amm_int(assets_in, "assets_in", 0, _U128_MAX),
        _amm_int(shares_in, "shares_in", 0, _U128_MAX),
    )
    p_tuple = None
    if pendle is not None:
        p = _fk_section(pendle, "pendle", ("pt_to_sy_rate_e18", "sy_exchange_rate_e18", "expiry_ts", "now_ts"),
                        {"reference_apr_bps": 0})
        p_tuple = (
            _amm_int(p["pt_to_sy_rate_e18"], "pt_to_sy_rate_e18", 0, _U128_MAX),
            _amm_int(p["sy_exchange_rate_e18"], "sy_exchange_rate_e18", 0, _U128_MAX),
            _amm_int(p["expiry_ts"], "expiry_ts", _I64_MIN, _I64_MAX),
            _amm_int(p["now_ts"], "now_ts", _I64_MIN, _I64_MAX),
            _amm_int(p["reference_apr_bps"], "reference_apr_bps", _I64_MIN, _I64_MAX),
        )
    o_tuple = None
    if oracle is not None:
        o = _fk_section(oracle, "oracle", ("fast_price_e18", "fast_publish_ts", "slow_price_e18", "slow_updated_ts", "now_ts",
                                            "max_fast_age_secs", "max_slow_age_secs", "min_edge_bps"),
                        {"fast_conf_e18": 0, "cost_bps": 0})
        o_tuple = (
            _amm_int(o["fast_price_e18"], "fast_price_e18", 0, _U128_MAX),
            _amm_int(o["fast_conf_e18"], "fast_conf_e18", 0, _U128_MAX),
            _amm_int(o["fast_publish_ts"], "fast_publish_ts", _I64_MIN, _I64_MAX),
            _amm_int(o["slow_price_e18"], "slow_price_e18", 0, _U128_MAX),
            _amm_int(o["slow_updated_ts"], "slow_updated_ts", _I64_MIN, _I64_MAX),
            _amm_int(o["now_ts"], "now_ts", _I64_MIN, _I64_MAX),
            _amm_int(o["max_fast_age_secs"], "max_fast_age_secs", 0, _U64_MAX),
            _amm_int(o["max_slow_age_secs"], "max_slow_age_secs", 0, _U64_MAX),
            _amm_int(o["cost_bps"], "cost_bps", 0, _U32_MAX),
            _amm_int(o["min_edge_bps"], "min_edge_bps", 0, _U32_MAX),
        )
    r = _fk_call("erc4626_pendle", _fk_erc4626_pendle_py, vault, p_tuple, o_tuple)
    out: Dict[str, object] = dict(zip(_FK_VAULT_FIELDS, r[:5]))
    out["pendle"] = None if r[5] is None else dict(zip(_FK_PENDLE_FIELDS, r[5]))
    out["oracle"] = None if r[6] is None else dict(zip(_FK_ORACLE_FIELDS, r[6]))
    return out


def fast_pga_nash_tip_wei(gross_ev_wei, base_gas_cost_wei, competitor_count, inclusion_prob_bps,
                          max_tip_share_bps) -> Dict[str, object]:
    """Priority Gas Auction tip from the symmetric pure-strategy Nash equilibrium of a Tullock lottery contest among
    k = competitor_count + 1 searchers: prize E = floor((gross - base gas) * inclusion_prob_bps / 1e4), every rival tips
    floor(E * (k - 1) / k^2), our tip is that capped at floor(gross * max_tip_share_bps / 1e4), and the expected net EV is
    floor(E * tip / (tip + (k - 1) * nash)) - tip. Fails closed: `should_bid` False and `tip_wei` 0 on zero or negative EV."""
    args = (
        _amm_int(gross_ev_wei, "gross_ev_wei", 0, _U128_MAX),
        _amm_int(base_gas_cost_wei, "base_gas_cost_wei", 0, _U128_MAX),
        _amm_int(competitor_count, "competitor_count", 0, _U32_MAX),
        _amm_int(inclusion_prob_bps, "inclusion_prob_bps", 0, _U32_MAX),
        _amm_int(max_tip_share_bps, "max_tip_share_bps", 0, _U32_MAX),
    )
    return dict(zip(_FK_PGA_FIELDS, _fk_call("pga_nash_tip", _fk_pga_py, *args)))


def fast_hypercore_evm_arb_quote(*, size_e18, core_px_e18, evm_px_e18, buy_on_evm, core_fee_ppm, slippage_bps, gas_cost_wei,
                                 hype_px_e18, now_ms, core_quote_ms, evm_quote_ms, hype_px_ms, max_quote_age_ms, evm_fee_ppm=0,
                                 min_profit_usd_e6=0) -> Dict[str, object]:
    """HyperCore perp/spot vs HyperEVM pool two-leg basis net EV in USD e6 (prices USD per whole base unit at 1e18, size at
    1e18). Buy leg ceil(px * (1e4 + slippage) / 1e4), sell leg floor(px * (1e4 - slippage) / 1e4); per-leg taker fees in ppm
    rounded up (HyperCore 4.5 bps = 450 ppm); HyperEVM gas wei converted at hype_px_e18 and rounded up; `profitable` needs
    net > 0 and net >= min_profit_usd_e6. Every *_ms timestamp is on ONE clock; a future-dated or stale input is refused."""
    arb = (
        _amm_int(size_e18, "size_e18", 0, _U128_MAX),
        _amm_int(core_px_e18, "core_px_e18", 0, _U128_MAX),
        _amm_int(evm_px_e18, "evm_px_e18", 0, _U128_MAX),
        _amm_flag(buy_on_evm, "buy_on_evm"),
        _amm_int(core_fee_ppm, "core_fee_ppm", 0, _U32_MAX),
        _amm_int(evm_fee_ppm, "evm_fee_ppm", 0, _U32_MAX),
        _amm_int(slippage_bps, "slippage_bps", 0, _U32_MAX),
        _amm_int(gas_cost_wei, "gas_cost_wei", 0, _U128_MAX),
        _amm_int(hype_px_e18, "hype_px_e18", 0, _U128_MAX),
        _amm_int(min_profit_usd_e6, "min_profit_usd_e6", 0, _U128_MAX),
        _amm_int(now_ms, "now_ms", _I64_MIN, _I64_MAX),
        _amm_int(core_quote_ms, "core_quote_ms", _I64_MIN, _I64_MAX),
        _amm_int(evm_quote_ms, "evm_quote_ms", _I64_MIN, _I64_MAX),
        _amm_int(hype_px_ms, "hype_px_ms", _I64_MIN, _I64_MAX),
        _amm_int(max_quote_age_ms, "max_quote_age_ms", 0, _U64_MAX),
    )
    return dict(zip(_FK_ARB_FIELDS, _fk_call("hypercore_evm_arb", _fk_arb_py, arb)))


# ------------------------------------------------------------------------------------------------ stage kernels (Wave 60 PR-B6)
# Five exact decision kernels for Stages 2-7: a smart-order-router split, center-book netting, Black-Scholes on an SVI smile,
# Uniswap V3/V4 range math and a prediction-market Dutch book with fractional Kelly. Each has a compiled Rust implementation
# (rust/apex-core/src/stage_kernels.rs) and the plain Python twin below, line for line; Rust is dispatched only when registered
# AND its contract() matches stage_kernels_contract() verbatim. The option kernel is f64 but built from IEEE +, -, *, / and
# sqrt only (its own exp, ln and normal CDF), so both engines give the same bits. They price and size; they send nothing.
SK_BPS_DENOM = 10_000
SK_PX_SCALE = 100_000_000                                         # Kernel 1 and 2 prices and quantities at 1e8
SK_MICRO = 1_000_000                                              # Kernel 5 prices, fees, fractions and USD at 1e6
SK_E18 = 1_000_000_000_000_000_000
SK_Q96 = 1 << 96
SK_MAX_VENUES = 64
SK_MAX_INTENTS = 4_096
SK_MIN_OUTCOMES = 2
SK_MAX_OUTCOMES = 64
SK_MAX_TROVES = 1_024
SK_CL_MAX_TICK = 443_636                                          # |tick| where sqrtPriceX96 still fits u128
SK_DAYS_PER_YEAR = 365
SK_MAX_HORIZON_DAYS = 36_500
SK_ATOM_MAX_SOLVERS = 10_000
SK_OPT_MAX_PRICE = 1_000_000_000_000                              # option spot and strike within [1e-12, 1e12]
SK_OPT_MAX_YEARS = 100
SK_OPT_MAX_ABS_RATE = 1
SK_OPT_MAX_SVI = 100
SK_OPT_NCDF_HART_WEST = 1                                         # the normal CDF rule: Hart 1968 as published by West 2005
SK_NET_REDUCTION_FIRST = 1                                        # netting rule: a risk reduction crosses internally first
SK_FELIX_MAX_MCR_BP = 100_000
STAGE_KERNELS_CONTRACT_VERSION = 2                                # 2: SOR margin headroom counts notional + taker fee
_SK_CONTRACT_FIELDS = (
    "SK_BPS_DENOM", "SK_PX_SCALE", "SK_MICRO", "SK_E18", "SK_Q96", "SK_MAX_VENUES", "SK_MAX_INTENTS", "SK_MIN_OUTCOMES",
    "SK_MAX_OUTCOMES", "SK_MAX_TROVES", "SK_CL_MAX_TICK", "SK_DAYS_PER_YEAR", "SK_MAX_HORIZON_DAYS", "SK_ATOM_MAX_SOLVERS",
    "SK_OPT_MAX_PRICE", "SK_OPT_MAX_YEARS", "SK_OPT_MAX_ABS_RATE", "SK_OPT_MAX_SVI", "SK_OPT_NCDF_HART_WEST", "SK_NET_REDUCTION_FIRST",
    "SK_FELIX_MAX_MCR_BP",
)
STAGE_KERNELS = {
    "sor_split": "sk_sor_optimal_split",
    "netting": "sk_center_book_netting_fast",
    "options_svi": "sk_options_bs_svi_greeks",
    "clmm_range": "sk_clmm_univ3_range_math",
    "dutch_kelly": "sk_pred_dutch_book_kelly",
}
_SK_SOR_FIELDS = ("fills", "filled_qty", "residual_qty", "gross_notional", "total_fees", "all_in_notional", "vwap_px", "all_in_px",
                  "venues_used")
_SK_FILL_FIELDS = ("venue_id", "qty", "notional", "fee")
_SK_NET_FIELDS = ("assets", "attributions", "gross_qty", "net_abs_qty", "cancelled_internal", "savings_bps")
_SK_ASSET_FIELDS = ("asset_idx", "net_residual", "gross_qty", "buy_qty", "sell_qty", "cancelled_internal", "savings_bps", "intents")
_SK_ATTR_FIELDS = ("pod_id", "asset_idx", "exec_qty", "internal_qty")
_SK_OPT_FIELDS = ("forward", "log_moneyness", "total_variance", "iv", "price", "delta", "gamma", "vega", "theta", "rv_price",
                  "vrp_edge_bp")
_SK_CL_FIELDS = ("sqrt_price_lower_x96", "sqrt_price_upper_x96", "sqrt_price_current_x96", "sqrt_price_spot_x96", "liquidity",
                 "amount0_used", "amount1_used", "amount0_spot", "amount1_spot", "value_entry_token1", "value_pos_spot_token1",
                 "value_hodl_spot_token1", "il_bp", "il_drag_bp", "gas_amort_bp", "net_ev_apr_bp", "in_range_spot")
_SK_DUTCH_FIELDS = ("sum_all_in", "is_dutch_book", "arb_edge_bp", "shares", "leg_costs", "total_cost", "guaranteed_profit",
                    "profit_bp")
_SK_KELLY_FIELDS = ("edge", "full_frac", "frac", "capped", "stake", "shares", "expected_profit")
_SK_OVERFLOW = "overflow: a value does not fit its integer type"
_sk_contract_seen: list = [None, None, False]


def stage_kernels_contract() -> str:
    """Every rule the stage Rust kernels and the Python/JS twins must share, as one line (stage_kernels.rs `contract()`)."""
    values = globals()
    return f"stage_kernels/{STAGE_KERNELS_CONTRACT_VERSION}" + "".join(f";{name}={values[name]}" for name in _SK_CONTRACT_FIELDS)


def _sk_contract_matches(core) -> bool:
    rules = (STAGE_KERNELS_CONTRACT_VERSION, *map(globals().__getitem__, _SK_CONTRACT_FIELDS))
    if _sk_contract_seen[0] is core and _sk_contract_seen[1] == rules:
        return _sk_contract_seen[2]
    try:
        contract = getattr(core, "stage_kernels_contract", None)
        ok = contract is not None and contract() == stage_kernels_contract()
    except Exception:
        ok = False
    _sk_contract_seen[:] = [core, rules, ok]
    return ok


def _sk_route(kernel: str):
    """(the compiled function, "rust") when the Rust may decide, else (None, why the Python decides), resolved once (_route)."""
    return _route("stage_kernels", kernel, os.environ.get(SWITCH), STAGE_KERNELS, _sk_contract_matches)


def _stage_kernels_status() -> Dict[str, object]:
    """The same report for the stage kernels (Wave 60 PR-B6), checked against their own contract."""
    routes = {k: _sk_route(k) for k in STAGE_KERNELS}
    return {
        "kernels": {k: ("rust" if r[0] is not None else "python") for k, r in routes.items()},
        "reasons": {k: r[1] for k, r in routes.items()},
        "contract": stage_kernels_contract(),
    }


def _sk_call(kernel: str, twin, *args, require_rust=False):
    return _native_call("stage_kernels", STAGE_KERNELS, _sk_contract_matches, kernel, twin, args, require_rust)


# exact Python twins (line for line with stage_kernels.rs)
def _sk_fit(v: int) -> int:
    if v > _U128_MAX:
        raise ValueError(_SK_OVERFLOW)
    return v


def _sk_floor(a: int, b: int, d: int) -> int:
    return _sk_fit(a * b // d)


def _sk_ceil(a: int, b: int, d: int) -> int:
    return _sk_fit(-(-(a * b) // d))


def _sk_add(a: int, b: int) -> int:
    return _sk_fit(a + b)


def _sk_pos(mag: int) -> int:
    if mag > _I128_MAX:
        raise ValueError(_SK_OVERFLOW)
    return mag


def _sk_neg(mag: int) -> int:
    if mag > 1 << 127:
        raise ValueError(_SK_OVERFLOW)
    return -mag


def _sk_diff(a: int, b: int) -> int:
    return _sk_pos(a - b) if a >= b else _sk_neg(b - a)


def _sk_i128(v: int) -> int:
    if not _I128_MIN <= v <= _I128_MAX:
        raise ValueError(_SK_OVERFLOW)
    return v


def _sk_sor_py(is_buy: bool, total: int, venues: tuple) -> tuple:
    if total == 0:
        raise ValueError("total_qty must be positive")
    if not venues:
        raise ValueError("at least one venue is required")
    if len(venues) > SK_MAX_VENUES:
        raise ValueError("at most 64 venues")
    for i, v in enumerate(venues):
        if v[1] == 0:
            raise ValueError("best_px must be positive")
        if v[3] >= SK_BPS_DENOM:
            raise ValueError("taker_fee_bp must be below 10000")
        if any(w[0] == v[0] for w in venues[:i]):
            raise ValueError("duplicate venue_id")

    def key(i: int) -> tuple:
        vid, px, _depth, fee, _cap, _head = venues[i]
        return (px * (SK_BPS_DENOM + fee), vid) if is_buy else (-(px * (SK_BPS_DENOM - fee)), vid)

    fills = [(v[0], 0, 0, 0) for v in venues]
    remaining = total
    for i in sorted(range(len(venues)), key=key):
        if remaining == 0:
            break
        vid, px, depth, fee, cap, head = venues[i]
        head_notional = head * SK_BPS_DENOM // (SK_BPS_DENOM + fee)  # notional + ceil fee <= head for any notional up to here
        take = min(remaining, depth, min(min(cap, head_notional) * SK_PX_SCALE // px, _U128_MAX))
        if take == 0:
            continue
        notional = _sk_ceil(take, px, SK_PX_SCALE) if is_buy else _sk_floor(take, px, SK_PX_SCALE)
        fills[i] = (vid, take, notional, _sk_ceil(notional, fee, SK_BPS_DENOM))
        remaining -= take
    gross = fees = used = 0
    for _vid, qty, notional, f in fills:
        gross = _sk_add(gross, notional)
        fees = _sk_add(fees, f)
        used += qty > 0
    all_in = _sk_add(gross, fees) if is_buy else gross - fees
    filled = total - remaining

    def per_unit(n: int) -> int:
        if filled == 0:
            return 0
        return _sk_ceil(n, SK_PX_SCALE, filled) if is_buy else _sk_floor(n, SK_PX_SCALE, filled)

    return fills, filled, remaining, gross, fees, all_in, per_unit(gross), per_unit(all_in), used


def _sk_pro_rata(capacity: int, tier: list, total: int) -> list:
    shares, rems, given = [], [], 0
    for pos, (_i, mag) in enumerate(tier):
        q, r = divmod(capacity * mag, total)
        shares.append(_sk_fit(q))
        rems.append((r, pos))
        given = _sk_add(given, q)
    leftover = capacity - given
    rems.sort(key=lambda x: (-x[0], tier[x[1]][0]))
    for _r, pos in rems:
        if leftover == 0:
            break
        shares[pos] += 1
        leftover -= 1
    return shares


def _sk_netting_py(intents: tuple) -> tuple:
    if not intents:
        raise ValueError("at least one intent is required")
    if len(intents) > SK_MAX_INTENTS:
        raise ValueError("at most 4096 intents")
    by_asset: Dict[int, list] = {}
    for i, (_pod, asset, q, _red) in enumerate(intents):
        if q == 0:
            raise ValueError("signed_qty must be non-zero")
        acc = by_asset.setdefault(asset, [0, 0, []])
        if q > 0:
            acc[0] = _sk_add(acc[0], q)
        else:
            acc[1] = _sk_add(acc[1], -q)
        acc[2].append(i)
    internal = [0] * len(intents)
    assets = []
    gross_t = net_t = cancelled_t = 0
    for asset in sorted(by_asset):
        buy, sell, members = by_asset[asset]
        gross = _sk_add(buy, sell)
        net = _sk_diff(buy, sell)
        cancelled = gross - abs(net)
        savings = _sk_floor(cancelled, SK_BPS_DENOM, gross)
        gross_t = _sk_add(gross_t, gross)
        net_t = _sk_add(net_t, abs(net))
        cancelled_t = _sk_add(cancelled_t, cancelled)
        if net == 0:
            for i in members:
                internal[i] = abs(intents[i][2])
        else:
            dominant_buy = net > 0
            capacity = min(buy, sell)
            for i in members:
                if (intents[i][2] > 0) != dominant_buy:
                    internal[i] = abs(intents[i][2])
            for want_reduction in (True, False):
                tier = [(i, abs(intents[i][2])) for i in members
                        if (intents[i][2] > 0) == dominant_buy and intents[i][3] == want_reduction]
                if not tier:
                    continue
                tier_total = 0
                for _i, m in tier:
                    tier_total = _sk_add(tier_total, m)
                if capacity >= tier_total:
                    for i, m in tier:
                        internal[i] = m
                    capacity -= tier_total
                else:
                    for (i, _m), share in zip(tier, _sk_pro_rata(capacity, tier, tier_total)):
                        internal[i] = share
                    capacity = 0
        assets.append((asset, net, gross, buy, sell, cancelled, savings, len(members)))
    attributions = []
    for i, (pod, asset, q, _red) in enumerate(intents):
        mag = abs(q)
        if q > 0:
            attributions.append((pod, asset, _sk_pos(mag - internal[i]), _sk_pos(internal[i])))
        else:
            attributions.append((pod, asset, _sk_neg(mag - internal[i]), _sk_neg(internal[i])))
    return assets, attributions, gross_t, net_t, cancelled_t, _sk_floor(cancelled_t, SK_BPS_DENOM, gross_t)


# Deterministic float primitives: the same IEEE +, -, *, / and sqrt, in the same order, as stage_kernels.rs (never libm).
_SK_LN2_HI = 0.6931471803691238                                  # fdlibm's split of ln 2 (32 trailing zero bits in HI)
_SK_LN2_LO = 1.9082149292705877e-10
_SK_LOG2E = 1.4426950408889634                                    # f64::consts::LOG2_E
_SK_SQRT2 = 1.4142135623730951                                    # f64::consts::SQRT_2
_SK_INV_SQRT_2PI = 0.3989422804014327
_SK_MIN_POSITIVE = sys.float_info.min
_SK_EXP_COEF = (1.0 / 6227020800.0, 1.0 / 479001600.0, 1.0 / 39916800.0, 1.0 / 3628800.0, 1.0 / 362880.0, 1.0 / 40320.0,
                1.0 / 5040.0, 1.0 / 720.0, 1.0 / 120.0, 1.0 / 24.0, 1.0 / 6.0, 1.0 / 2.0, 1.0, 1.0)
_SK_LN_COEF = (1.0 / 25.0, 1.0 / 23.0, 1.0 / 21.0, 1.0 / 19.0, 1.0 / 17.0, 1.0 / 15.0, 1.0 / 13.0, 1.0 / 11.0, 1.0 / 9.0,
               1.0 / 7.0, 1.0 / 5.0, 1.0 / 3.0, 1.0)


def _sk_exp(x: float) -> float:
    if x != x:
        return x
    if x > 709.0:
        return math.inf
    if x < -708.0:
        return 0.0
    k = math.floor(x * _SK_LOG2E + 0.5)
    kf = float(k)
    r = (x - kf * _SK_LN2_HI) - kf * _SK_LN2_LO
    p = _SK_EXP_COEF[0]
    for c in _SK_EXP_COEF[1:]:
        p = p * r + c
    return p * math.ldexp(1.0, k)


def _sk_ln(x: float) -> float:
    if not (x >= _SK_MIN_POSITIVE and x < math.inf):
        return math.nan
    m, e = math.frexp(x)
    m, e = m * 2.0, e - 1                             # m in [1, 2), as the Rust reads it from the bits
    if m > _SK_SQRT2:
        m *= 0.5
        e += 1
    z = (m - 1.0) / (m + 1.0)
    s = z * z
    p = _SK_LN_COEF[0]
    for c in _SK_LN_COEF[1:]:
        p = p * s + c
    ef = float(e)
    return ef * _SK_LN2_HI + (ef * _SK_LN2_LO + 2.0 * z * p)


def _sk_ncdf(x: float) -> float:
    xa = abs(x)
    if xa > 37.0:
        c = 0.0
    else:
        e = _sk_exp(-(xa * xa) * 0.5)
        if xa < 7.07106781186547:
            n = 3.52624965998911e-02 * xa + 0.700383064443688
            n = n * xa + 6.37396220353165
            n = n * xa + 33.912866078383
            n = n * xa + 112.079291497871
            n = n * xa + 221.213596169931
            n = n * xa + 220.206867912376
            d = 8.83883476483184e-02 * xa + 1.75566716318264
            d = d * xa + 16.064177579207
            d = d * xa + 86.7807322029461
            d = d * xa + 296.564248779674
            d = d * xa + 637.333633378831
            d = d * xa + 793.826512519948
            d = d * xa + 440.413735824752
            c = e * n / d
        else:
            b = xa + 0.65
            b = xa + 4.0 / b
            b = xa + 3.0 / b
            b = xa + 2.0 / b
            b = xa + 1.0 / b
            c = e / b / 2.506628274631
    return 1.0 - c if x > 0.0 else c


def _sk_bs_price(spot: float, strike: float, df: float, d1: float, d2: float, is_call: bool) -> float:
    if is_call:
        p = spot * _sk_ncdf(d1) - strike * df * _sk_ncdf(d2)
    else:
        p = strike * df * _sk_ncdf(-d2) - spot * _sk_ncdf(-d1)
    return p if p > 0.0 else 0.0


def _sk_options_py(spot: float, strike: float, t: float, rate: float, is_call: bool, svi: tuple, rv: float) -> tuple:
    a, b, rho, m, sigma = svi
    if not all(math.isfinite(v) for v in (spot, strike, t, rate, a, b, rho, m, sigma, rv)):
        raise ValueError("non-finite: every option input must be finite")
    max_px, max_svi = float(SK_OPT_MAX_PRICE), float(SK_OPT_MAX_SVI)
    if not (1e-12 <= spot <= max_px):
        raise ValueError("spot must be within [1e-12, 1e12]")
    if not (1e-12 <= strike <= max_px):
        raise ValueError("strike must be within [1e-12, 1e12]")
    if not (0.0 < t <= float(SK_OPT_MAX_YEARS)):
        raise ValueError("t_years must be in (0, 100]")
    if not abs(rate) <= float(SK_OPT_MAX_ABS_RATE):
        raise ValueError("rate must be within [-1, 1]")
    if not (0.0 <= b <= max_svi):
        raise ValueError("svi b must be in [0, 100]")
    if not abs(rho) < 1.0:
        raise ValueError("svi rho must satisfy |rho| < 1")
    if not (0.0 < sigma <= max_svi):
        raise ValueError("svi sigma must be in (0, 100]")
    if not abs(a) <= max_svi:
        raise ValueError("svi a must be within [-100, 100]")
    if not abs(m) <= max_svi:
        raise ValueError("svi m must be within [-100, 100]")
    if not (0.0 <= rv <= max_svi):
        raise ValueError("realized_vol must be in [0, 100]")
    rt = rate * t
    df = _sk_exp(-rt)
    forward = spot * _sk_exp(rt)
    k = _sk_ln(strike / forward)
    km = k - m
    w = a + b * (rho * km + math.sqrt(km * km + sigma * sigma))
    if not (w > 0.0 and math.isfinite(w)):
        raise ValueError("SVI total variance must be positive")
    sw = math.sqrt(w)
    st = math.sqrt(t)
    iv = math.sqrt(w / t)
    d1 = (-k + 0.5 * w) / sw
    d2 = d1 - sw
    price = _sk_bs_price(spot, strike, df, d1, d2, is_call)
    pdf = _sk_exp(-0.5 * d1 * d1) * _SK_INV_SQRT_2PI
    nd1 = _sk_ncdf(d1)
    delta = nd1 if is_call else nd1 - 1.0
    gamma = pdf / (spot * sw)
    vega = spot * pdf * st
    common = -(spot * pdf * iv) / (2.0 * st)
    theta = common - rate * strike * df * _sk_ncdf(d2) if is_call else common + rate * strike * df * _sk_ncdf(-d2)
    wr = rv * rv * t
    if wr > 0.0:
        swr = math.sqrt(wr)
        d1r = (-k + 0.5 * wr) / swr
        rv_price = _sk_bs_price(spot, strike, df, d1r, d1r - swr, is_call)
    else:
        x = spot - strike * df if is_call else strike * df - spot
        rv_price = x if x > 0.0 else 0.0
    vrp = (price - rv_price) / spot * 10000.0
    out = (forward, k, w, iv, price, delta, gamma, vega, theta, rv_price, vrp)
    if not all(math.isfinite(v) for v in out):
        raise ValueError("non-finite: an option output is not finite")
    return out


_SK_TICK_RATIO_Q128 = (
    0xfffcb933bd6fad37aa2d162d1a594001, 0xfff97272373d413259a46990580e213a, 0xfff2e50f5f656932ef12357cf3c7fdcc,
    0xffe5caca7e10e4e61c3624eaa0941cd0, 0xffcb9843d60f6159c9db58835c926644, 0xff973b41fa98c081472e6896dfb254c0,
    0xff2ea16466c96a3843ec78b326b52861, 0xfe5dee046a99a2a811c461f1969c3053, 0xfcbe86c7900a88aedcffc83b479aa3a4,
    0xf987a7253ac413176f2b074cf7815e54, 0xf3392b0822b70005940c7a398e4b70f3, 0xe7159475a2c29b7443b29c7fa6e889d9,
    0xd097f3bdfd2022b8845ad8f792aa5825, 0xa9f746462d870fdf8a65dc1f90e061e5, 0x70d869a156d2a1b890bb3df62baf32f7,
    0x31be135f97d08fd981231505542fcfa6, 0x9aa508b5b7a84e1c677de54f3e99bc9, 0x5d6af8dedb81196699c329225ee604,
    0x2216e584f5fa1ea926041bedfe98,
)


def _sk_sqrt_at_tick(tick: int) -> int:
    """Uniswap V3 TickMath.getSqrtRatioAtTick, exactly, for |tick| <= SK_CL_MAX_TICK."""
    if not -SK_CL_MAX_TICK <= tick <= SK_CL_MAX_TICK:
        raise ValueError("tick must be within +-443636")
    a = abs(tick)
    ratio = _SK_TICK_RATIO_Q128[0] if a & 1 else 1 << 128
    for i in range(1, len(_SK_TICK_RATIO_Q128)):
        if a & (1 << i):
            ratio = (ratio * _SK_TICK_RATIO_Q128[i]) >> 128
    if tick > 0:
        ratio = ((1 << 256) - 1) // ratio
    return _sk_fit((ratio >> 32) + (1 if ratio & 0xFFFFFFFF else 0))


def _sk_liq_for_amounts(sp: int, a: int, b: int, amount0: int, amount1: int) -> int:
    liq0 = lambda lo, hi: _sk_fit(amount0 * ((lo * hi) >> 96) // (hi - lo))          # noqa: E731
    liq1 = lambda lo, hi: _sk_fit((amount1 << 96) // (hi - lo))                       # noqa: E731
    if sp <= a:
        return liq0(a, b)
    if sp < b:
        l0 = liq0(sp, b)
        return min(l0, liq1(a, sp))
    return liq1(a, b)


def _sk_amounts_for_liq(sp: int, a: int, b: int, liq: int) -> Tuple[int, int]:
    amt0 = lambda lo, hi: _sk_fit(((liq << 96) * (hi - lo) // hi) // lo)            # noqa: E731
    amt1 = lambda lo, hi: _sk_fit((liq * (hi - lo)) >> 96)                           # noqa: E731
    if sp <= a:
        return amt0(a, b), 0
    if sp < b:
        return amt0(sp, b), amt1(a, sp)
    return 0, amt1(a, b)


def _sk_amounts_mint(sp: int, a: int, b: int, liq: int) -> Tuple[int, int]:
    """What Pool.mint charges for L at sp: SqrtPriceMath.getAmount0Delta / getAmount1Delta with roundUp = true."""
    cdiv = lambda n, d: -(-n // d)                                                    # noqa: E731
    amt0 = lambda lo, hi: _sk_fit(cdiv(cdiv((liq << 96) * (hi - lo), hi), lo))         # noqa: E731
    amt1 = lambda lo, hi: _sk_fit(cdiv(liq * (hi - lo), SK_Q96))                       # noqa: E731
    if sp <= a:
        return amt0(a, b), 0
    if sp < b:
        return amt0(sp, b), amt1(a, sp)
    return 0, amt1(a, b)


def _sk_value_token1(amount0: int, sp: int) -> int:
    return _sk_fit((amount0 * sp * sp) >> 192)


def _sk_signed_ceil(num: int, mult: int, den: int) -> int:
    return _sk_pos(_sk_ceil(num, mult, den)) if num >= 0 else _sk_neg(_sk_floor(-num, mult, den))


def _sk_clmm_py(p: tuple) -> tuple:
    amount0, amount1, lo, hi, cur, spot, fee_apr, gas, horizon = p
    sa, sb, sc, ss = (_sk_sqrt_at_tick(t) for t in (lo, hi, cur, spot))
    if lo >= hi:
        raise ValueError("tick_lower must be below tick_upper")
    if amount0 == 0 and amount1 == 0:
        raise ValueError("amount0 and amount1 are both zero")
    if horizon == 0 or horizon > SK_MAX_HORIZON_DAYS:
        raise ValueError("horizon_days must be in 1..=36500")
    liq = _sk_liq_for_amounts(sc, sa, sb, amount0, amount1)
    if liq == 0:
        raise ValueError("liquidity floors to zero")
    u0, u1 = _sk_amounts_mint(sc, sa, sb, liq)
    s0, s1 = _sk_amounts_for_liq(ss, sa, sb, liq)
    value_entry = _sk_add(_sk_value_token1(u0, sc), u1)
    value_pos = _sk_add(_sk_value_token1(s0, ss), s1)
    value_hodl = _sk_add(_sk_value_token1(u0, ss), u1)
    if value_entry == 0 or value_hodl == 0:
        raise ValueError("position value floors to zero")
    il = _sk_signed_ceil(_sk_diff(value_hodl, value_pos), SK_BPS_DENOM, value_hodl)
    drag = _sk_signed_ceil(il, SK_DAYS_PER_YEAR, horizon)
    gas_bp = _sk_pos(-(-_sk_ceil(gas, SK_BPS_DENOM * SK_DAYS_PER_YEAR, value_entry) // horizon))
    net = _sk_i128(_sk_i128(fee_apr - drag) - gas_bp)
    return ((sa, sb, sc, ss), (liq, u0, u1, s0, s1), (value_entry, value_pos, value_hodl), (il, drag, gas_bp, net),
            lo <= spot < hi)


def _sk_kelly_py(k: tuple) -> tuple:
    p_model, p_mkt, fee, max_frac, mult, bankroll = k
    if p_model > SK_MICRO:
        raise ValueError("p_model must be at most 1000000 micro")
    if p_mkt == 0 or p_mkt >= SK_MICRO:
        raise ValueError("p_mkt must be in 1..=999999 micro")
    all_in = p_mkt + fee
    if all_in >= SK_MICRO:
        raise ValueError("p_mkt + fee must be below 1000000 micro")
    if max_frac > SK_MICRO:
        raise ValueError("max_frac must be at most 1000000 micro")
    if mult > SK_MICRO:
        raise ValueError("kelly_mult must be at most 1000000 micro")
    edge = p_model - all_in
    full = _sk_floor(edge, SK_MICRO, SK_MICRO - all_in) if edge > 0 else 0
    scaled = _sk_floor(full, mult, SK_MICRO)
    frac = min(scaled, max_frac)
    stake = _sk_floor(bankroll, frac, SK_MICRO)
    shares = _sk_floor(stake, SK_MICRO, all_in)
    payoff = _sk_floor(shares, p_model, SK_MICRO)
    return edge, full, frac, scaled > max_frac, stake, shares, _sk_diff(payoff, stake)


def _sk_dutch_py(asks: tuple, fees: tuple, budget: int, kelly: Optional[tuple]) -> tuple:
    if len(asks) != len(fees):
        raise ValueError("asks and fees must have the same length")
    if not SK_MIN_OUTCOMES <= len(asks) <= SK_MAX_OUTCOMES:
        raise ValueError("a market has 2 to 64 outcomes")
    all_in = []
    for ask, fee in zip(asks, fees):
        if ask == 0 or ask >= SK_MICRO:
            raise ValueError("every ask must be in 1..=999999 micro")
        if fee >= SK_MICRO:
            raise ValueError("every fee must be below 1000000 micro")
        all_in.append(ask + fee)
    total = sum(all_in)
    n = len(asks)
    is_dutch = total < SK_MICRO
    edge = _sk_floor(SK_MICRO - total, SK_BPS_DENOM, total) if is_dutch else 0
    shares = _sk_floor(budget - n, SK_MICRO, total) if is_dutch and budget > n else 0
    legs = []
    cost = 0
    for c in all_in:
        legs.append(_sk_ceil(shares, c, SK_MICRO))
        cost = _sk_add(cost, legs[-1])
    profit = _sk_diff(shares, cost)
    if cost == 0:
        profit_bp = 0
    elif profit >= 0:
        profit_bp = _sk_pos(_sk_floor(profit, SK_BPS_DENOM, cost))
    else:
        profit_bp = _sk_neg(_sk_ceil(-profit, SK_BPS_DENOM, cost))
    return total, is_dutch, edge, shares, legs, cost, profit, profit_bp, None if kelly is None else _sk_kelly_py(kelly)


def _sk_real(value, what: str) -> float:
    """A float for the option kernel: a bool, a string or a Decimal is refused; NaN and Inf pass here and the kernel refuses them."""
    if _is_flag(value) or not isinstance(value, (int, float, np.integer, np.floating)):
        raise ValueError(f"{what} must be a float")
    return float(value)


# public stage bridge wrappers
def fast_sor_optimal_split(total_qty, venues, *, is_buy=True) -> Dict[str, object]:
    """Greedy all-in cost-minimising split of `total_qty` (base at 1e8) across `venues`: dicts with venue_id, best_px (1e8),
    depth_qty (1e8), taker_fee_bp, max_notional_cap=u128 max, margin_headroom=u128 max (quote at 1e8), or 6-tuples in that order.
    Cheapest all-in price first (px * (1e4 + fee) buying, px * (1e4 - fee) selling, the highest first), ties to the lower id;
    each venue takes at most its depth and floor(min(cap, floor(headroom * 1e4 / (1e4 + fee))) * 1e8 / px), so the notional
    alone stays within max_notional_cap and notional + taker fee within margin_headroom (both sides; contract stage_kernels/2).
    Notional rounds against us, fees up. Returns
    per-venue fills in input order, filled and residual quantity, gross, fees, all-in notional, VWAP and all-in price."""
    vs = []
    for row in _amm_items(venues, "venues", max_len=SK_MAX_VENUES + 1):
        if isinstance(row, dict):
            v = _fk_section(row, "venue", ("venue_id", "best_px", "depth_qty", "taker_fee_bp"),
                            {"max_notional_cap": _U128_MAX, "margin_headroom": _U128_MAX})
            row = (v["venue_id"], v["best_px"], v["depth_qty"], v["taker_fee_bp"], v["max_notional_cap"], v["margin_headroom"])
        f = _amm_items(row, "a venue", n=6)
        vs.append((
            _amm_int(f[0], "venue_id", 0, _U32_MAX), _amm_int(f[1], "best_px", 0, _U128_MAX), _amm_int(f[2], "depth_qty", 0, _U128_MAX),
            _amm_int(f[3], "taker_fee_bp", 0, _U32_MAX), _amm_int(f[4], "max_notional_cap", 0, _U128_MAX),
            _amm_int(f[5], "margin_headroom", 0, _U128_MAX),
        ))
    r = _sk_call("sor_split", _sk_sor_py, _amm_flag(is_buy, "is_buy"), _amm_int(total_qty, "total_qty", 0, _U128_MAX), tuple(vs))
    out: Dict[str, object] = dict(zip(_SK_SOR_FIELDS, r))
    out["fills"] = [dict(zip(_SK_FILL_FIELDS, f)) for f in r[0]]
    return out


def fast_center_book_netting(intents) -> Dict[str, object]:
    """Nets multi-pod signed intents (dicts pod_id, asset_idx, signed_qty (1e8, non-zero), is_reduction=False, or 4-tuples) per
    asset: net residual (what still goes to a venue), gross, cancelled internally and savings bps, conserving
    sum(signed) == net and sum(|signed|) == |net| + cancelled. Each intent's attribution splits it into exec_qty + internal_qty:
    the minority side crosses in full, the majority side crosses reductions first, then pro rata by size (largest remainder)."""
    xs = []
    for row in _amm_items(intents, "intents", max_len=SK_MAX_INTENTS + 1):
        if isinstance(row, dict):
            v = _fk_section(row, "intent", ("pod_id", "asset_idx", "signed_qty"), {"is_reduction": False})
            row = (v["pod_id"], v["asset_idx"], v["signed_qty"], v["is_reduction"])
        f = _amm_items(row, "an intent", n=4)
        xs.append((_amm_int(f[0], "pod_id", 0, _U32_MAX), _amm_int(f[1], "asset_idx", 0, _U32_MAX),
                   _amm_int(f[2], "signed_qty", _I128_MIN, _I128_MAX), _amm_flag(f[3], "is_reduction")))
    r = _sk_call("netting", _sk_netting_py, tuple(xs))
    out: Dict[str, object] = dict(zip(_SK_NET_FIELDS, r))
    out["assets"] = [dict(zip(_SK_ASSET_FIELDS, a)) for a in r[0]]
    out["attributions"] = [dict(zip(_SK_ATTR_FIELDS, a)) for a in r[1]]
    return out


def fast_options_bs_svi_greeks(*, spot, strike, t_years, svi, is_call=True, rate=0.0, realized_vol=0.0) -> Dict[str, object]:
    """Black-Scholes at the SVI-implied vol: k = ln(K / F), F = S e^(rT), w = a + b (rho (k - m) + sqrt((k - m)^2 + sigma^2)),
    iv = sqrt(w / T). `svi` is a dict (a, b, rho, m, sigma) or a 5-tuple. Returns forward, log_moneyness, total_variance, iv,
    price, delta, gamma, vega (per 1.00 vol), theta (per year), rv_price (the price at `realized_vol`) and vrp_edge_bp
    ((price - rv_price) / spot * 1e4). Refuses T <= 0, S or K outside [1e-12, 1e12], b < 0, |rho| >= 1, sigma <= 0, w <= 0
    and any NaN or Inf in or out (ValueError)."""
    if isinstance(svi, dict):
        s = _fk_section(svi, "svi", ("a", "b", "rho", "m", "sigma"), {})
        svi = (s["a"], s["b"], s["rho"], s["m"], s["sigma"])
    sv = tuple(_sk_real(x, f"svi {name}") for x, name in zip(_amm_items(svi, "svi", n=5), ("a", "b", "rho", "m", "sigma")))
    args = (_sk_real(spot, "spot"), _sk_real(strike, "strike"), _sk_real(t_years, "t_years"), _sk_real(rate, "rate"),
            _amm_flag(is_call, "is_call"), sv, _sk_real(realized_vol, "realized_vol"))
    return dict(zip(_SK_OPT_FIELDS, _sk_call("options_svi", _sk_options_py, *args)))


def fast_clmm_univ3_range_math(*, amount0, amount1, tick_lower, tick_upper, tick_current, tick_spot=None, fee_apr_bp=0,
                               gas_cost_token1=0, horizon_days=365) -> Dict[str, object]:
    """Uniswap V3/V4 position math, exactly: getSqrtRatioAtTick for every tick (|tick| <= 443636), L from (amount0, amount1) at
    tick_current (getLiquidityForAmounts), what Pool.mint charges for L (rounded up, never above the offer), what burning L
    returns at tick_spot (default: tick_current; rounded down), value in
    raw token1, impermanent loss vs HODL (il_bp, rounded up), il_drag_bp = il_bp * 365 / horizon_days, gas_amort_bp =
    gas * 1e4 * 365 / (value_entry * horizon_days) (both rounded up) and net_ev_apr_bp = fee_apr_bp - il_drag - gas_amort."""
    p = (
        _amm_int(amount0, "amount0", 0, _U128_MAX), _amm_int(amount1, "amount1", 0, _U128_MAX),
        _amm_int(tick_lower, "tick_lower", _I32_MIN, _I32_MAX), _amm_int(tick_upper, "tick_upper", _I32_MIN, _I32_MAX),
        _amm_int(tick_current, "tick_current", _I32_MIN, _I32_MAX),
        _amm_int(tick_current if tick_spot is None else tick_spot, "tick_spot", _I32_MIN, _I32_MAX),
        _amm_int(fee_apr_bp, "fee_apr_bp", 0, _U32_MAX), _amm_int(gas_cost_token1, "gas_cost_token1", 0, _U128_MAX),
        _amm_int(horizon_days, "horizon_days", 0, _U32_MAX),
    )
    sqrts, amounts, values, bps, in_range = _sk_call("clmm_range", _sk_clmm_py, p)
    return dict(zip(_SK_CL_FIELDS, (*sqrts, *amounts, *values, *bps, in_range)))


def fast_pred_dutch_book_kelly(asks, fees, *, budget_micro=0, kelly=None) -> Dict[str, object]:
    """Prediction-market Dutch book in exact micro-units (1e6 = $1 / certainty): S = sum(ask_i + fee_i); when S < 1e6 the arb
    edge is floor((1e6 - S) * 1e4 / S) bps and an equal-payout basket of floor((budget - n) * 1e6 / S) micro-shares per outcome
    costs ceil(shares * (ask_i + fee_i) / 1e6) per leg (never more than the budget). `kelly` (optional dict): p_model, p_mkt,
    max_frac, bankroll (micro-USD), fee=0, kelly_mult=1e6 -> full Kelly (p - c) / (1 - c) for all-in c = p_mkt + fee, scaled by
    kelly_mult, capped at max_frac, stake, micro-shares and expected profit."""
    a = tuple(_amm_int(x, "ask", 0, _U64_MAX) for x in _amm_items(asks, "asks", max_len=SK_MAX_OUTCOMES + 1))
    f = tuple(_amm_int(x, "fee", 0, _U64_MAX) for x in _amm_items(fees, "fees", max_len=SK_MAX_OUTCOMES + 1))
    k = None
    if kelly is not None:
        s = _fk_section(kelly, "kelly", ("p_model", "p_mkt", "max_frac", "bankroll"), {"fee": 0, "kelly_mult": SK_MICRO})
        k = (_amm_int(s["p_model"], "p_model", 0, _U32_MAX), _amm_int(s["p_mkt"], "p_mkt", 0, _U32_MAX),
             _amm_int(s["fee"], "fee", 0, _U32_MAX), _amm_int(s["max_frac"], "max_frac", 0, _U32_MAX),
             _amm_int(s["kelly_mult"], "kelly_mult", 0, _U32_MAX), _amm_int(s["bankroll"], "bankroll", 0, _U128_MAX))
    r = _sk_call("dutch_kelly", _sk_dutch_py, a, f, _amm_int(budget_micro, "budget_micro", 0, _U128_MAX), k)
    out: Dict[str, object] = dict(zip(_SK_DUTCH_FIELDS, r[:8]))
    out["leg_costs"] = list(r[4])
    out["kelly"] = None if r[8] is None else dict(zip(_SK_KELLY_FIELDS, r[8]))
    return out


# ------------------------------------------------------------------------------------------------ build self-test (W67 R-232)
# A family's contract text holds its constants and version, not its arithmetic: a stale or rebuilt wheel whose logic changed without
# a contract bump would answer differently while its route still said "rust" (SPEED-4). So before a loaded build decides a kernel,
# _route runs the kernel once on the known-answer vector below and requires the twin's answer, as plain typed data (lists and tuples
# alike). A different answer, or a raise (a PyO3 panic included) where the twin answers, retires that kernel for that build: the twin
# answers, strict mode raises RustCoreMissing with SELF_TEST_REASON, and the warning is logged. The result is kept with the route, so
# it runs once per build, switch state and module write. Only a module is self-tested (what `import apex_core` gives); the dispatch
# tests hand the bridge plain objects whose kernels answer sentinels on purpose, to show which engine ran.
SELF_TEST_REASON = "python: this build fails its known-answer self-test against the Python twin (stale build, same contract)"
_ST_Q64, _ST_Q96 = 1 << 64, 1 << 96
_ST_DLMM = dict(base_factor=10_000, filter_period=30, decay_period=600, reduction_factor=5_000, variable_fee_control=40_000,
                max_volatility_accumulator=350_000, volatility_accumulator=20_000, volatility_reference=10_000, index_reference=0,
                last_update_timestamp=990)
# (family, kernel) -> (the Python twin, bound here at import as this file ships it; a function giving the exact arguments the
# wrapper hands the compiled kernel, built when the self-test runs). One vector per kernel of the five families.
_SELF_TEST_CASES = {
    ("speed", "meme_shield"): (_meme_shield_py, lambda: (True, False, True, 3_001, 2_000, 1_001, 99_999, 501, False, True)),
    ("speed", "jito_ev"): (_jito_ev_py, lambda: (1_000_000, 120_000, 30_000, 5_000, 800_000)),
    ("speed", "hl_alo"): (_hl_alo_py, lambda: ("97123.45", "97127.5", False, "0.5", 5, 1)),
    ("solana_amm", "cpmm_quote"): (_cpmm_quote_py, lambda: (10**9, _cpmm_pool(
        5 * 10**12, 7 * 10**12, 25, 10_000, transfer_fee_in_bps=30, transfer_fee_in_max=10**6))),
    ("solana_amm", "clmm_quote"): (_clmm_quote_py, lambda: (10**12, _clmm_pool(
        _ST_Q64, 10**12, ((_ST_Q64 - _ST_Q64 // 1_000, 10**11),), True, 3_000, MIN_SQRT_PRICE_X64))),
    ("solana_amm", "dlmm_quote"): (_dlmm_quote_py, lambda: (3 * 10**9, _dlmm_pool(
        0, 10, ((0, _ST_Q64, 0, 2 * 10**9), (-1, _ST_Q64 - _ST_Q64 // 1_000, 0, 2 * 10**9)), True, 1_000, **_ST_DLMM))),
    ("solana_amm", "cycle_prescreen"): (_prescreen_py, lambda: (
        ((_ST_Q64 * 103 // 100, 25, 10_000), (_ST_Q64 * 99 // 100, 30, 10_000)),)),
    ("solana_amm", "cycle_borrow"): (_optimal_borrow_py, lambda: (
        (("cpmm", _cpmm_pool(10**12, 11 * 10**11, 25, 10_000)), ("cpmm", _cpmm_pool(10**12, 10**12, 30, 10_000))),
        9, 10_000, 0, 0, 10**11)),
    ("multichain_amm", "evm_v3_v4"): (_mc_evm_v3_v4_quote_py, lambda: (10**18, _mc_evm_pool(
        _ST_Q96, 10**21, ((_ST_Q96 + _ST_Q96 // 1_000, -10**20),), False, 3_000, MC_MAX_SQRT_PRICE_X96, hook_fee_ppm=100))),
    ("multichain_amm", "curve_stableswap"): (_mc_curve_stableswap_quote_py, lambda: (10**8, _mc_curve_pool(
        (10**9, 2 * 10**9), 0, 1, 20_000, 400, offpeg_fee_multiplier_ppm=20_000_000))),
    ("multichain_amm", "woofi_pmm"): (_mc_woofi_pmm_quote_py, lambda: (1_000 * FK_E18, _mc_woofi_pool(
        2 * FK_E18, FK_E18 // 1_000, 500_000_000_000, FK_E18 // 10, 100_000 * FK_E18, 100_000 * FK_E18, 1_000_000 * FK_E18,
        25, True, 1_010, 1_000, 30))),
    ("multichain_amm", "sui_deepbook_clob"): (_mc_sui_deepbook_clob_quote_py, lambda: (2_500, _mc_deepbook_pool(
        ((_ST_Q64 * 2, 1_000), (_ST_Q64 * 19 // 10, 2_000)), True, 2_500, lot_size=10, min_size=10))),
    ("multichain_amm", "cycle_borrow"): (_mc_optimal_borrow_py, lambda: (
        (("sui_deepbook_clob", _mc_deepbook_pool(((_ST_Q64 * 11 // 10, 10**12),), True, 0)),
         ("curve_stableswap", _mc_curve_pool((10**12, 10**12), 0, 1, 20_000, 400))), 9, 10_000, 0, 10**6)),
    ("fleet_kernels", "erc4626_pendle"): (_fk_erc4626_pendle_py, lambda: (
        (1_000_000, 999_000, 3, 12_345, 12_345), (95 * FK_E18 // 100, FK_E18, 15_768_000, 0, 800),
        (2 * FK_E18 + FK_E18 // 100, FK_E18 // 10_000, 1_000, 2 * FK_E18, 990, 1_001, 5, 60, 3, 10))),
    ("fleet_kernels", "pga_nash_tip"): (_fk_pga_py, lambda: (FK_E18, FK_E18 // 100, 3, 9_000, 9_000)),
    ("fleet_kernels", "hypercore_evm_arb"): (_fk_arb_py, lambda: ((
        1_000 * FK_E18, 25 * FK_E18 + FK_E18 // 10, 25 * FK_E18, True, 450, 300, 5, 6 * 10**14, 25 * FK_E18, 5_000_000,
        1_700_000_000_500, 1_700_000_000_400, 1_700_000_000_300, 1_700_000_000_000, 1_000),)),
    ("stage_kernels", "sor_split"): (_sk_sor_py, lambda: (True, 3 * 10**8, (
        (1, 10**10, 10**8, 5, _U128_MAX, _U128_MAX), (2, 10**10 + 10**6, 2 * 10**8, 2, _U128_MAX, 2 * 10**18)))),
    ("stage_kernels", "netting"): (_sk_netting_py, lambda: (
        ((1, 5, 10, False), (2, 5, -4, True), (3, 5, 6, True), (4, 2, -7, False), (5, 2, 7, False)),)),
    ("stage_kernels", "options_svi"): (_sk_options_py, lambda: (100.0, 95.0, 0.5, 0.03, False, (0.04, 0.1, -0.3, 0.0, 0.1), 0.25)),
    ("stage_kernels", "clmm_range"): (_sk_clmm_py, lambda: ((FK_E18, FK_E18, -600, 600, 0, 488, 2_000, FK_E18 // 100, 30),)),
    ("stage_kernels", "dutch_kelly"): (_sk_dutch_py, lambda: (
        (480_000, 490_000), (5_000, 5_000), 10**9, (600_000, 500_000, 10_000, 100_000, 250_000, 10**9))),
}


def _plain(x):
    """An answer as typed plain data, lists and tuples alike all the way down (a compiled kernel may hand back either)."""
    return tuple(map(_plain, x)) if isinstance(x, (list, tuple)) else (type(x).__name__, x)


def _known_answer(f, args: tuple) -> tuple:
    try:
        return "ok", _plain(f(*args))
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as exc:                      # a Rust panic reaches Python as PyO3's PanicException, a BaseException
        return "raised", type(exc).__name__


def _self_test_passes(family: str, kernel: str, name: str, fn) -> bool:
    """Whether the compiled kernel gives its known-answer vector the twin's answer (a vector the twin refuses fails too)."""
    try:
        twin, make_args = _SELF_TEST_CASES[(family, kernel)]
        args = make_args()
        want = _known_answer(twin, args)
    except Exception:                                 # no vector for this kernel, or one the rules here can no longer build
        want = ("raised", "no vector")
    got = _known_answer(fn, args) if want[0] == "ok" else want
    if want[0] == "ok" and got == want:
        return True
    import logging

    logging.getLogger(__name__).warning("%s: the build's known-answer self-test gave %r, the Python twin %r; using Python",
                                        name, got, want)
    return False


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
