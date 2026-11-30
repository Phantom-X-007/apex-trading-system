"""IC Markets MT5 DEMO TradFi desk: V1 ROC-reset, S1-S3 session desk and cfd_triple_swap. Demo only. Paper and shadow only.

Owner decision 2026-11-28 (docs/APEX_MASTER_STRATEGY.md, section 14C decision 2): MT5 demo trading is allowed on an IC Markets DEMO
account for V1, the session desk and cfd_triple_swap. A LIVE MT5 account stays read-only: no order instruction is ever built for it.
Registrations (every constant below is theirs): docs/pending/roc_reset_v1.md, docs/pending/cfd_triple_swap_mt5_demo.md.
Companion: apex/mt5_demo_desks.py is the broker-observation replay and carry sizer; this module is the unified desk: one hard demo
gate, three pure causal scorers, a local real-data backtest and one canonical snapshot. It shares no state with that module.

What this module can and cannot do
  * It imports no MetaTrader5, ccxt, socket, subprocess or HTTP client and never touches APEX_MT5_ALLOW_LIVE. It has no transport:
    build_demo_order_instruction() returns a data record (transport "NONE") after validate_mt5_demo_account() has accepted the account.
  * validate_mt5_demo_account() fails closed. Anything not exactly a demo account (missing, ambiguous, live, real, contest, a server
    name that lacks "demo" or carries "live"/"real", a conflicting flag) raises Mt5LiveAccountBlockedError.
  * A risk reduction on any account is the broker adapter's pass-through (apex/execution/brokers.py: close() and modify_sl() are never
    blocked). This module cannot hold a position, so it never has one to reduce.

Math and conventions
  * Daily bars carry a UTC calendar date. A value at bar t uses bars up to and including t's close. The decision is at the close, the
    fill is at the next bar's open (V1) or the cash boundary quote (S1/S2). Nothing here reads a later bar.
  * All money, price, lot and swap arithmetic is exact Decimal (50 digits). The module has no float anywhere, and the snapshot refuses one.
  * V1 (long only): ROC50 = C/C[50]-1; PEAK = max(ROC50, 60 bars); MA200; MA200 rising vs 20 bars ago; ATR20 = mean true range;
    k = std(ROC50, 252 rows, >=126 values)/SIGMA_REF so every threshold is in the instrument's own ROC units. Eight fixed cells:
    peak {10%,20%} x reset band {2%,5%} x trail {3 ATR, none}. Entry: flat, close > MA200, MA200 rising, PEAK >= peak*k, |ROC50| <= band*k.
    Exit: close < MA200, ROC50 <= -10%*k at entry, 63 sessions held, or close < running max close - 3 ATR (trail cells).
    Protective broker stop = entry reference - 3 ATR20 rounded DOWN to the tick; lots = floor_to_step(risk / loss per lot to that stop).
  * S1/S2/S3: S1 holds the cash overnight (prior close to open) and prices the CFD overnight financing swap and the spread drag.
    S2 ranks symbols by the trailing 252 paired overnight returns ending the PRIOR session, longs the top quartile overnight, and shorts the
    same names intraday only where their trailing intraday return is negative. S3 is the MT5 analogue of the session split: Tokyo, London
    and US windows (DST-aware clocks) on 24-hour gold, a window is traded only while its trailing mean clears its round-trip cost with t>=2.
  * cfd_triple_swap: at the Wednesday 17:00 New York rollover (21:00 UTC in US daylight time, 22:00 UTC in standard time) a side is a
    candidate only if multiplier x signed swap strictly exceeds the modelled round trip (spread + 1 bp slippage each side + commission)
    plus an adverse-move buffer; an explicit delta-neutral pair hedge is evaluated with both legs charged.

Real data: the local ETF daily bars (SPY, QQQ, GLD, SLV, FXE, FXY inverted) stand in for US500, USTEC, XAUUSD, XAGUSD, EURUSD, USDJPY.
They are proxies, not MT5 CFD history. Every row on or after the sealed date is skipped unread; nothing sealed is opened here.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import random
import re
import sys
import time
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from decimal import ROUND_CEILING, ROUND_FLOOR, Context, Decimal, localcontext
from functools import wraps
from itertools import product
from pathlib import Path
from typing import Any, Callable, Iterable, Optional
from zoneinfo import ZoneInfo

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
MT5_DEMO_ONLY: bool = True
MT5_LIVE_EXECUTION_BLOCKED: bool = True

SCHEMA = "apex.mt5_demo_desk.v1"
NAME = "mt5_demo_desk"
REGISTRATIONS = ("docs/pending/roc_reset_v1.md", "docs/pending/cfd_triple_swap_mt5_demo.md")
PRESET_PATH = "mt5/sets/APEX_Demo_ROC_Session_TripleSwap.set"

D = Decimal
ZERO, ONE = D(0), D(1)
BP = D("0.0001")
_CTX = Context(prec=50)
NY = ZoneInfo("America/New_York")

# ------------------------------------------------------------------------------------------------ preset (mirrored by the .set file)
MAGIC_NUMBER: int = 22041
MAX_RISK_PER_TRADE_PCT = D("0.50")
MAX_DAILY_LOSS_PCT = D("2.00")
MAX_DRAWDOWN_PCT = D("8.00")
LOT_STEP = D("0.01")

# ------------------------------------------------------------------------------------------------ the registered constants
ROC_N, PEAK_N, MA_N, SLOPE_N, ATR_N = 50, 60, 200, 20, 20
SIGMA_YEAR, SIGMA_MIN, VOL_N = 252, 126, 90
STOP_ROC, MAX_HOLD = D("0.10"), 63
TARGET_VOL, WEIGHT_CAP = D("0.10"), D("0.50")
ATR_STOP_MULT = D(3)
V1_GRID: tuple[tuple[Decimal, Decimal, Optional[Decimal]], ...] = tuple(
    product((D("0.10"), D("0.20")), (D("0.02"), D("0.05")), (D(3), None)))
READY_BAR = 219                                    # first bar index with every V1 input defined (170 ROC values by then, over SIGMA_MIN)
assert READY_BAR - ROC_N + 1 >= SIGMA_MIN and READY_BAR == MA_N + SLOPE_N - 1
S2_LOOKBACK = 252
S3_LOOKBACK, S3_MIN_OBS, S3_T_MIN, S3_MIN_BARS = 120, 60, D(2), 3
SIDE_COST_BP = D("10")                             # registered ETF stand-in per side (roc_reset ETF_SIDE_BP); replace with the broker's own
ETF_FUNDING = D("0.10")                            # roc_reset ETF_FUNDING, a year on long notional
SOFR_PLUS_MARKUP = D("0.055")                      # registered research scenario: 3% + 2.5%
CASH_SESSION_HOURS = D("6.5")
TRIPLE_SLIPPAGE_BP, TRIPLE_ADVERSE_FLOOR_BP = D(1), D(5)
TRIPLE_QUOTE_MAX_AGE = timedelta(seconds=30)
TRIPLE_TERMS_MAX_AGE = timedelta(days=1)
TRIPLE_ENTRY_WINDOW = timedelta(minutes=15)
TRIPLE_MAX_LOT_PER_LEG = D("0.25")
TRIPLE_STOP_BP = D(50)
TRIPLE_HEDGE_RESIDUAL = D("0.05")
TRIPLE_BUFFER_HISTORY = 8
DEV_SHARPE_BAR, MIN_TRADES, MAX_DD_BAR = D("0.75"), 100, D("0.25")
CONTROL_DRAWS, SEED = 100, 20261129

V1_SYMBOLS = ("US500", "USTEC", "DE40", "XAUUSD", "XAGUSD", "EURUSD", "USDJPY", "GBPUSD")
SESSION_SYMBOLS = ("US500", "USTEC", "US30", "XAUUSD", "XAGUSD")
_G8 = frozenset({"AUD", "CAD", "CHF", "EUR", "GBP", "JPY", "NZD", "USD"})
FX_SYMBOLS = frozenset(a + b for a, b in product(sorted(_G8), repeat=2) if a != b)
CARRY_SYMBOLS = FX_SYMBOLS | frozenset(SESSION_SYMBOLS) | {"DE40"}
METAL_PAIR = ("XAUUSD", "XAGUSD")

# ETF proxies: (MT5 symbol, ETF file stem, inverted). FXY holds yen, so 1/FXY is dollar-yen. No DE40, GBP or US30 ETF exists locally.
PROXIES = (("US500", "SPY", False), ("USTEC", "QQQ", False), ("XAUUSD", "GLD", False),
           ("XAGUSD", "SLV", False), ("EURUSD", "FXE", False), ("USDJPY", "FXY", True))
UNMAPPED = (("DE40", "no local DE40 or Germany ETF bars"), ("GBPUSD", "no local GBP ETF bars"), ("US30", "no local DIA bars"))
SESSION_PROXY_SYMBOLS = ("US500", "USTEC", "XAUUSD", "XAGUSD")
ETF_SEAL_FROM = date(2019, 1, 1)                   # roc_reset ETF holdout 2019-01-01..2026-09-30: never read here
HOURLY_SEAL_FROM = date(2025, 1, 1)                # roc_reset crypto holdout start; the same seal for the gold hourly file
BAR_RANGE_TOL = D("0.005")                         # roc_reset.clean_bars: a close/open >0.5% outside its own range is no bar

SESSION_WINDOWS = (("US", "America/New_York", dtime(9, 30), dtime(16, 0)),
                   ("LONDON", "Europe/London", dtime(8, 0), dtime(16, 30)),
                   ("TOKYO", "Asia/Tokyo", dtime(9, 0), dtime(15, 30)))   # first match wins on an overlap


class Mt5DemoDeskError(ValueError):
    """Base: an input is missing, malformed or out of time."""


class Mt5LiveAccountBlockedError(Mt5DemoDeskError):
    """The account is not provably an MT5 demo account: no order instruction may exist for it."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code


def _exact(function: Callable) -> Callable:
    @wraps(function)
    def run(*args, **kwargs):
        with localcontext(_CTX):
            return function(*args, **kwargs)
    return run


# ------------------------------------------------------------------------------------------------ small exact helpers
def _num(value: Any, name: str, *, positive: bool = False, minimum: Optional[Decimal] = None) -> Decimal:
    if type(value) is not Decimal or not value.is_finite() or value.adjusted() > 15 or value.as_tuple().exponent < -30:
        raise Mt5DemoDeskError(f"{name} must be a bounded finite Decimal")
    if positive and value <= ZERO:
        raise Mt5DemoDeskError(f"{name} must be positive")
    if minimum is not None and value < minimum:
        raise Mt5DemoDeskError(f"{name} is below {minimum}")
    return value


def _utc(value: Any, name: str = "time") -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise Mt5DemoDeskError(f"{name} needs an explicit time zone")
    return value.astimezone(UTC)


def round_to_tick(price: Decimal, tick: Decimal, rounding: str) -> Decimal:
    """Round to the venue tick, ROUND_FLOOR or ROUND_CEILING (a stop rounds away from price, so risk is never understated)."""
    return (price / tick).to_integral_value(rounding=rounding) * tick


def floor_to_step(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).to_integral_value(rounding=ROUND_FLOOR) * step


def price_to_pips(distance: Decimal, pip_size: Decimal) -> Decimal:
    return distance / pip_size


def swap_points_to_usd_per_lot(points: Decimal, *, point: Decimal, contract_size: Decimal, usd_per_quote: Decimal) -> Decimal:
    """SYMBOL_SWAP_MODE_POINTS: signed swap points x point x contract size x USD per quote unit = signed USD per lot per multiplier day."""
    return points * point * contract_size * usd_per_quote


def _mean(xs: Sequence[Decimal]) -> Decimal:
    return sum(xs, ZERO) / len(xs)


def _sd(xs: Sequence[Decimal]) -> Decimal:
    m = _mean(xs)
    return (sum(((x - m) ** 2 for x in xs), ZERO) / (len(xs) - 1)).sqrt()


def _r12(x: Decimal) -> Decimal:
    return x.quantize(D("1e-12"))


def _r8(x: Optional[Decimal]) -> Optional[Decimal]:
    return None if x is None else x.quantize(D("1e-8"))


# ------------------------------------------------------------------------------------------------ canonical wire form (zero float)
def _wire(value: Any) -> Any:
    if isinstance(value, bool) or value is None or isinstance(value, (int, str)):
        return value
    if isinstance(value, float):
        raise TypeError("float refused: the desk wire form is exact (Decimal, int, str)")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise TypeError("non-finite Decimal refused")
        if not value:
            return "0"
        text = format(value, "f")
        return text.rstrip("0").rstrip(".") if "." in text else text
    if isinstance(value, datetime):
        return _utc(value).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(k): _wire(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_wire(v) for v in value]
    raise TypeError(f"unsupported type in the desk wire form: {type(value).__name__}")


def _canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False, ensure_ascii=True)


def _digest(obj: Any) -> str:
    return hashlib.sha256(_canonical(_wire(obj)).encode("ascii")).hexdigest()


def _has_float(obj: Any) -> bool:
    if isinstance(obj, float):
        return True
    if isinstance(obj, Mapping):
        return any(_has_float(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_has_float(v) for v in obj)
    return False


# ================================================================================================ 1. HARD DEMO-ONLY GATE
_MISSING = object()
_SERVER_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9 ._-]{0,62}[A-Za-z0-9])?", re.ASCII)
_IC_DEMO_RE = re.compile(r"IC ?Markets(?:SC|EU|AU|Global)?[ -]Demo[0-9]*", re.ASCII | re.IGNORECASE)
_BLOCKED_SERVER_TOKENS = ("live", "real", "contest", "prod")
_CONTRARY_FLAGS = ("is_live", "is_real", "live", "real", "is_contest", "contest")


@dataclass(frozen=True)
class Mt5DemoAccount:
    """What the gate proved and nothing else: no login, no balance, no secret."""
    trade_mode: str
    server: str
    ic_markets: bool


def _field(info: Any, name: str) -> Any:
    if isinstance(info, Mapping):
        return info.get(name, _MISSING)
    return getattr(info, name, _MISSING)


def validate_mt5_demo_account(account_info: Any, *, require_ic_markets: bool = False) -> Mt5DemoAccount:
    """The one gate. Passes only an account that says DEMO three independent ways: trade_mode exactly "DEMO" (or the raw MT5 enum int 0,
    never a bool or float), is_demo exactly True, and an ASCII server name that contains "demo" and no live/real/contest/prod token.
    A conflicting live/real flag, a missing field, padding, control characters or look-alike letters all refuse. There is no override:
    APEX_MT5_ALLOW_LIVE is not read here."""
    if account_info is None or isinstance(account_info, (str, bytes, int, float, list, tuple, set)):
        raise Mt5LiveAccountBlockedError("MT5_ACCOUNT_MISSING", "an account descriptor is required")
    mode = _field(account_info, "trade_mode")
    if not ((type(mode) is str and mode == "DEMO") or (type(mode) is int and mode == 0)):
        raise Mt5LiveAccountBlockedError("MT5_NOT_DEMO_MODE", f"trade_mode must be exactly DEMO (got {type(mode).__name__})")
    if _field(account_info, "is_demo") is not True:
        raise Mt5LiveAccountBlockedError("MT5_IS_DEMO_FLAG", "is_demo must be exactly True")
    for flag in _CONTRARY_FLAGS:
        seen = _field(account_info, flag)
        if seen is not _MISSING and seen is not False:
            raise Mt5LiveAccountBlockedError("MT5_CONFLICTING_FLAG", f"{flag} contradicts a demo account")
    server = _field(account_info, "server")
    if type(server) is not str or _SERVER_RE.fullmatch(server) is None:
        raise Mt5LiveAccountBlockedError("MT5_SERVER_INVALID", "server must be a plain ASCII server name")
    lowered = server.lower()
    if "demo" not in lowered:
        raise Mt5LiveAccountBlockedError("MT5_SERVER_NOT_DEMO", "server name does not say demo")
    for token in _BLOCKED_SERVER_TOKENS:
        if token in lowered:
            raise Mt5LiveAccountBlockedError("MT5_SERVER_LIVE_TOKEN", f"server name carries '{token}'")
    ic = _IC_DEMO_RE.fullmatch(server) is not None
    if require_ic_markets and not ic:
        raise Mt5LiveAccountBlockedError("MT5_SERVER_NOT_IC_MARKETS", "owner approval covers an IC Markets demo server only")
    return Mt5DemoAccount("DEMO", server, ic)


def is_mt5_demo_account(account_info: Any, *, require_ic_markets: bool = False) -> bool:
    """validate_mt5_demo_account as a bool. Any failure, of any kind, is False."""
    try:
        validate_mt5_demo_account(account_info, require_ic_markets=require_ic_markets)
    except Exception:  # noqa: BLE001 - the answer to "is this provably a demo account" is False on every error
        return False
    return True


@_exact
def evaluate_desk_risk_gate(*, equity_usd: Decimal, day_start_equity_usd: Decimal, peak_equity_usd: Decimal, halted: bool = False,
                            max_daily_loss_pct: Decimal = MAX_DAILY_LOSS_PCT, max_drawdown_pct: Decimal = MAX_DRAWDOWN_PCT) -> dict:
    """New entries only: blocked at the daily-loss or drawdown cap or on HALT. Risk reductions are never blocked."""
    if type(halted) is not bool:
        raise Mt5DemoDeskError("halted must be a strict bool (an unreadable HALT marker blocks)")
    eq = _num(equity_usd, "equity", positive=True)
    day0 = _num(day_start_equity_usd, "day-start equity", positive=True)
    peak = _num(peak_equity_usd, "peak equity", positive=True)
    loss_pct = max(ZERO, (day0 - eq) / day0 * 100)
    dd_pct = max(ZERO, (peak - eq) / peak * 100)
    reasons = [r for r, hit in (("HALT", halted), ("DAILY_LOSS_CAP", loss_pct >= max_daily_loss_pct),
                                ("DRAWDOWN_CAP", dd_pct >= max_drawdown_pct)) if hit]
    return {"allowed_new_entries": not reasons, "reasons": reasons, "daily_loss_pct": loss_pct, "drawdown_pct": dd_pct,
            "risk_reductions_allowed": True}


# ------------------------------------------------------------------------------------------------ contract, sizing, order record
@dataclass(frozen=True)
class Mt5Contract:
    """Terminal-exported symbol facts. Never typed from memory: export them (docs/MT5_DEMO_GOLIVE_RUNBOOK.md step 3)."""
    symbol: str
    contract_size: Decimal
    tick_size: Decimal
    pip_size: Decimal
    usd_per_quote: Decimal
    lot_min: Decimal = LOT_STEP
    lot_step: Decimal = LOT_STEP
    lot_max: Decimal = D(100)
    commission_usd_per_side: Decimal = ZERO


def _check_contract(c: Any, universe: Iterable[str]) -> None:
    if not isinstance(c, Mt5Contract) or c.symbol not in set(universe):
        raise Mt5DemoDeskError("unsupported contract for this strategy")
    for name in ("contract_size", "tick_size", "pip_size", "usd_per_quote", "lot_min", "lot_step", "lot_max"):
        _num(getattr(c, name), name, positive=True)
    _num(c.commission_usd_per_side, "commission", minimum=ZERO)
    if c.lot_min % c.lot_step or c.lot_max % c.lot_step or c.lot_max < c.lot_min:
        raise Mt5DemoDeskError("lot bounds must lie on the lot step")


@_exact
def size_mt5_lots(contract: Mt5Contract, *, equity_usd: Decimal, risk_pct: Decimal, entry_price: Decimal, stop_price: Decimal,
                  spread_price: Decimal = ZERO) -> Decimal:
    """Lots so that the loss at the stop (price distance + spread, converted to USD, plus the round-trip commission) stays within
    risk_pct of equity. Floored to the lot step; 0 when even the minimum lot would exceed the budget. Never rounds up."""
    _num(equity_usd, "equity", positive=True)
    _num(risk_pct, "risk pct", positive=True)
    _num(spread_price, "spread", minimum=ZERO)
    distance = abs(_num(entry_price, "entry", positive=True) - _num(stop_price, "stop", positive=True))
    if distance <= ZERO:
        raise Mt5DemoDeskError("stop equals entry")
    per_lot = (distance + spread_price) * contract.contract_size * contract.usd_per_quote + 2 * contract.commission_usd_per_side
    lots = min(floor_to_step(equity_usd * risk_pct / 100 / per_lot, contract.lot_step), contract.lot_max)
    return lots if lots >= contract.lot_min else ZERO


@_exact
def build_demo_order_instruction(account_info: Any, *, strategy: str, decision_day: date, symbol: str, side: str, lots: Decimal,
                                 entry_reference: Decimal, stop_price: Decimal, contract: Mt5Contract, risk_state: Mapping) -> dict:
    """A DATA RECORD for a demo entry, gated three ways: the demo account (IC Markets server), the risk gate and a mandatory protective
    stop. Nothing is sent: transport is "NONE" and this module has no code path that could send. The client id is deterministic
    (sha256 of strategy|day|symbol|side), so a retry of the same decision is the same id."""
    acct = validate_mt5_demo_account(account_info, require_ic_markets=True)
    if strategy not in ("V1_ROC_RESET", "S1_S3_SESSION", "CFD_TRIPLE_SWAP"):
        raise Mt5DemoDeskError("unknown strategy")
    if side not in ("BUY", "SELL") or type(decision_day) is not date or not isinstance(symbol, str) or symbol not in CARRY_SYMBOLS | set(V1_SYMBOLS):
        raise Mt5DemoDeskError("invalid side, day or symbol")
    if not isinstance(contract, Mt5Contract) or contract.symbol != symbol:
        raise Mt5DemoDeskError("contract does not match the symbol")
    if not isinstance(risk_state, Mapping) or risk_state.get("allowed_new_entries") is not True:
        raise Mt5DemoDeskError("risk gate absent or closed: no new entry")
    _num(lots, "lots", positive=True)
    if lots % contract.lot_step or not contract.lot_min <= lots <= contract.lot_max:
        raise Mt5DemoDeskError("lots are off the lot step or outside the contract bounds")
    entry, stop = _num(entry_reference, "entry", positive=True), _num(stop_price, "stop", positive=True)
    if (side == "BUY" and stop >= entry) or (side == "SELL" and stop <= entry) or stop % contract.tick_size:
        raise Mt5DemoDeskError("a protective stop on the correct side and on the tick is mandatory")
    cid = hashlib.sha256(f"{strategy}|{decision_day.isoformat()}|{symbol}|{side}".encode("ascii")).hexdigest()[:24]
    return {"strategy": strategy, "decision_day": decision_day, "symbol": symbol, "side": side, "lots": lots,
            "entry_reference": entry, "protective_stop": stop, "magic": MAGIC_NUMBER, "client_id": cid, "comment": f"APEXD-{cid[:12]}",
            "demo_account_verified": True, "ic_markets_demo": acct.ic_markets, "transport": "NONE", "live_order_capable": False}


# ================================================================================================ 2. V1 ROC-RESET
@dataclass(frozen=True)
class Mt5Bar:
    day: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


def validate_bars(bars: Sequence[Mt5Bar]) -> Sequence[Mt5Bar]:
    prev = None
    for b in bars:
        if not isinstance(b, Mt5Bar) or type(b.day) is not date:
            raise Mt5DemoDeskError("bars must be Mt5Bar rows with a date")
        for name in ("open", "high", "low", "close"):
            _num(getattr(b, name), name, positive=True)
        if b.high < max(b.open, b.close) or b.low > min(b.open, b.close):
            raise Mt5DemoDeskError(f"bar {b.day} range excludes its open or close")
        if prev is not None and b.day <= prev:
            raise Mt5DemoDeskError("bars must be strictly increasing by date")
        prev = b.day
    return bars


def _sigma_ref() -> Decimal:
    """SIGMA_REF = 0.16 * sqrt(50/252): an equity index's 50-session return sd at 16% annual volatility (registration)."""
    with localcontext(_CTX):
        return D("0.16") * (D(50) / D(252)).sqrt()


@_exact
def roc_reset_features(bars: Sequence[Mt5Bar]) -> list[Optional[dict]]:
    """Per bar: None until READY_BAR, then every V1 input computed from bars up to and including that bar (causal by construction:
    prefix sums and sliding windows only move forward)."""
    validate_bars(bars)
    n = len(bars)
    ref = _sigma_ref()
    C = [b.close for b in bars]
    roc: list[Optional[Decimal]] = [None] * n
    pc, ptr = [ZERO], [ZERO]
    win_roc: deque = deque(maxlen=SIGMA_YEAR)
    win_ret: deque = deque(maxlen=VOL_N)
    s1 = s2 = r1 = r2 = ZERO
    out: list[Optional[dict]] = [None] * n
    for i, b in enumerate(bars):
        pc.append(pc[-1] + b.close)
        if i >= 1:
            prev = C[i - 1]
            tr = max(b.high - b.low, abs(b.high - prev), abs(b.low - prev))
            ret = C[i] / prev - ONE
            if len(win_ret) == VOL_N:
                old = win_ret[0]
                r1 -= old
                r2 -= old * old
            win_ret.append(ret)
            r1 += ret
            r2 += ret * ret
        else:
            tr = ZERO
        ptr.append(ptr[-1] + tr)
        if i >= ROC_N:
            v = C[i] / C[i - ROC_N] - ONE
            roc[i] = v
            if len(win_roc) == SIGMA_YEAR:
                old = win_roc[0]
                s1 -= old
                s2 -= old * old
            win_roc.append(v)
            s1 += v
            s2 += v * v
        if i < READY_BAR:
            continue
        m = len(win_roc)
        var = (s2 - s1 * s1 / m) / (m - 1)
        sigma = max(var, ZERO).sqrt()
        mv = len(win_ret)
        vvar = (r2 - r1 * r1 / mv) / (mv - 1)
        ma = (pc[i + 1] - pc[i + 1 - MA_N]) / MA_N
        ma_prev = (pc[i + 1 - SLOPE_N] - pc[i + 1 - SLOPE_N - MA_N]) / MA_N
        out[i] = {"close": C[i], "roc": roc[i], "peak": max(roc[i - PEAK_N + 1:i + 1]), "ma": ma, "rising": ma > ma_prev,
                  "atr": (ptr[i + 1] - ptr[i + 1 - ATR_N]) / ATR_N, "k": sigma / ref,
                  "annual_vol": max(vvar, ZERO).sqrt() * D(252).sqrt()}
    return out


def _cell_fires(f: Mapping, cell: tuple) -> bool:
    peak_min, band, _trail = cell
    k = f["k"]
    return bool(k > ZERO and f["annual_vol"] > ZERO and f["rising"] and f["close"] > f["ma"]
                and f["peak"] >= peak_min * k and abs(f["roc"]) <= band * k)


def _decision_row(bar: Mt5Bar, f: Optional[Mapping]) -> dict:
    if f is None:
        return {"day": bar.day, "ready": False}
    fires = [_cell_fires(f, c) for c in V1_GRID]
    return {"day": bar.day, "ready": True, "close": _r12(f["close"]), "roc": _r12(f["roc"]), "peak": _r12(f["peak"]), "ma": _r12(f["ma"]),
            "rising": f["rising"], "atr": _r12(f["atr"]), "k": _r12(f["k"]), "annual_vol": _r12(f["annual_vol"]),
            "cells": [int(x) for x in fires], "cells_firing": sum(fires)}


@_exact
def roc_reset_decisions(bars: Sequence[Mt5Bar]) -> list[dict]:
    """One decision row per bar, each a function of bars[:i+1] only: the series the causality proof hashes."""
    feats = roc_reset_features(bars)
    return [_decision_row(b, f) for b, f in zip(bars, feats)]


@_exact
def score_mt5_roc_reset(bars: Sequence[Mt5Bar], contract: Optional[Mt5Contract] = None, *, equity_usd: Optional[Decimal] = None,
                        risk_pct: Decimal = MAX_RISK_PER_TRADE_PCT, atr_stop_mult: Decimal = ATR_STOP_MULT,
                        spread_price: Decimal = ZERO) -> dict:
    """V1 at the close of the last bar. ENTER_LONG when at least one of the eight cells fires; the blend is equal-weight over the eight
    cells, so risk scales with cells_firing/8. With a contract and equity the ATR stop and exact lots are attached."""
    if contract is not None:
        _check_contract(contract, V1_SYMBOLS)
    if not bars:
        raise Mt5DemoDeskError("no bars")
    feats = roc_reset_features(bars)
    f, last = feats[-1], bars[-1]
    row = _decision_row(last, f)
    out: dict = {"strategy": "V1_ROC_RESET", "as_of_day": last.day, "ready": row["ready"], "decision": "WARMUP", "long_only": True,
                 "cells_firing": 0, "cells": [], "features": None, "sizing": None}
    if f is None:
        return out
    out.update(cells_firing=row["cells_firing"], features={k: row[k] for k in ("close", "roc", "peak", "ma", "rising", "atr", "k", "annual_vol")},
               cells=[{"peak_min": c[0], "reset_band": c[1], "trail_atr": c[2], "fires": bool(x)} for c, x in zip(V1_GRID, row["cells"])])
    out["decision"] = "ENTER_LONG" if row["cells_firing"] else "NO_ENTRY"
    if not row["cells_firing"] or contract is None or equity_usd is None:
        return out
    _num(atr_stop_mult, "atr stop multiple", positive=True)
    weight = D(row["cells_firing"]) / D(len(V1_GRID))
    entry = f["close"]
    stop = round_to_tick(entry - atr_stop_mult * f["atr"], contract.tick_size, ROUND_FLOOR)
    if stop <= ZERO:
        out["sizing"] = {"status": "STOP_NOT_POSITIVE", "lots": ZERO}
        return out
    lots = size_mt5_lots(contract, equity_usd=equity_usd, risk_pct=risk_pct * weight, entry_price=entry, stop_price=stop,
                         spread_price=spread_price)
    out["sizing"] = {"status": "OK" if lots else "BELOW_MIN_LOT", "entry_reference": entry, "stop_price": stop, "stop_distance": entry - stop,
                     "stop_distance_pips": price_to_pips(entry - stop, contract.pip_size), "atr_stop_mult": atr_stop_mult,
                     "weight": weight, "risk_pct_applied": risk_pct * weight, "lots": lots,
                     "risk_usd_at_stop": lots * ((entry - stop + spread_price) * contract.contract_size * contract.usd_per_quote
                                                 + 2 * contract.commission_usd_per_side)}
    return out


@dataclass
class _Spell:
    symbol: str
    cell: int
    decision: int
    fill: int
    exit_fill: int
    weight: Decimal
    reason: str


def _cell_spells(symbol: str, bars: Sequence[Mt5Bar], feats: Sequence[Optional[dict]], ci: int, universe: int, delay: int) -> list[_Spell]:
    """One cell's state machine on one instrument. Decisions at bar closes; the fill is the open of bar t+1+delay. A spell whose exit fill
    falls past the data is marked at the last close ("open_at_end"), paying the exit cost, rather than dropped."""
    trail = V1_GRID[ci][2]
    last = len(bars) - 1
    spells: list[_Spell] = []
    t = None
    scaled_stop = weight = peak_close = ZERO
    for i in range(READY_BAR, last + 1):
        f = feats[i]
        if t is None:
            if _cell_fires(f, V1_GRID[ci]):
                t, scaled_stop, peak_close = i, STOP_ROC * f["k"], ZERO
                weight = min(WEIGHT_CAP, TARGET_VOL / f["annual_vol"]) / universe
            continue
        peak_close = max(peak_close, f["close"])
        reason = None
        if f["close"] < f["ma"]:
            reason = "below_ma200"
        elif f["roc"] <= -scaled_stop:
            reason = "roc_stop"
        elif i - t >= MAX_HOLD:
            reason = "max_hold"
        elif trail is not None and f["close"] < peak_close - trail * f["atr"]:
            reason = "trail_atr"
        if reason:
            fill, ex = t + 1 + delay, i + 1 + delay
            if fill < last and ex > fill:
                spells.append(_Spell(symbol, ci, t, fill, ex, weight, reason) if ex <= last
                              else _Spell(symbol, ci, t, fill, last, weight, "open_at_end"))
            t = None
    if t is not None and t + 1 + delay < last:                    # still open when the data ends
        spells.append(_Spell(symbol, ci, t, t + 1 + delay, last, weight, "open_at_end"))
    return spells


def _spell_daily(bars: Sequence[Mt5Bar], sp: _Spell, side_cost: Decimal, financing: Decimal) -> list[tuple[date, Decimal]]:
    """Daily return of one unit held from the open of sp.fill to the open of sp.exit_fill (the last close when open at the end)."""
    c = side_cost * BP
    out: list[tuple[date, Decimal]] = []
    p_in = bars[sp.fill].open * (ONE + c)
    last_close_exit = sp.reason == "open_at_end"
    for j in range(sp.fill, sp.exit_fill + 1):
        day = bars[j].day
        if j == sp.fill:
            r = bars[j].close / p_in - ONE
        elif j == sp.exit_fill:
            px = bars[j].close if last_close_exit else bars[j].open
            r = px * (ONE - c) / bars[j - 1].close - ONE
        else:
            r = bars[j].close / bars[j - 1].close - ONE
        if j > sp.fill:
            r -= financing * D((day - bars[j - 1].day).days) / 365
        out.append((day, r))
        if j == sp.exit_fill and last_close_exit:
            break
    return out


def _stats(returns: Sequence[Decimal]) -> dict:
    n = len(returns)
    if n < 3:
        return {"days": n, "mean_daily_bp": None, "sharpe": None, "total_return": None, "max_drawdown": None}
    m, s = _mean(returns), _sd(returns)
    eq = peak = ONE
    dd = ZERO
    for r in returns:
        eq *= ONE + r
        peak = max(peak, eq)
        dd = max(dd, (peak - eq) / peak)
    return {"days": n, "mean_daily_bp": _r8(m / BP), "sharpe": _r8(m / s * D(252).sqrt()) if s > ZERO else None,
            "total_return": _r8(eq - ONE), "max_drawdown": _r8(dd)}


@_exact
def backtest_roc_reset(histories: Mapping[str, Sequence[Mt5Bar]], *, side_cost_bp: Decimal = SIDE_COST_BP,
                       financing_annual: Decimal = ETF_FUNDING, delay: int = 0,
                       features: Optional[Mapping[str, Sequence[Optional[dict]]]] = None) -> dict:
    """The eight-cell equal blend over the supplied (already sealed-truncated) bars. Fixed weight per spell, fills at the next open,
    costs per side, financing on long notional per calendar day held. Diagnostic only: no control, DSR or PBO here."""
    if not histories or delay not in (0, 1):
        raise Mt5DemoDeskError("need histories and a 0 or 1 bar fill delay")
    _num(side_cost_bp, "side cost", minimum=ZERO)
    _num(financing_annual, "financing", minimum=ZERO)
    feats = features if features is not None else {s: roc_reset_features(b) for s, b in histories.items()}
    universe = len(histories)
    daily: dict[date, Decimal] = {}
    trades = 0
    by_cell = [0] * len(V1_GRID)
    reasons: dict[str, int] = {}
    first = None
    for s, bars in sorted(histories.items()):
        if len(bars) > READY_BAR:
            first = bars[READY_BAR].day if first is None else min(first, bars[READY_BAR].day)
        for ci in range(len(V1_GRID)):
            for sp in _cell_spells(s, bars, feats[s], ci, universe, delay):
                trades += 1
                by_cell[ci] += 1
                reasons[sp.reason] = reasons.get(sp.reason, 0) + 1
                w = sp.weight / len(V1_GRID)
                for day, r in _spell_daily(bars, sp, side_cost_bp, financing_annual):
                    daily[day] = daily.get(day, ZERO) + w * r
    days = sorted({b.day for bars in histories.values() for b in bars if first is not None and b.day >= first})
    series = [daily.get(d, ZERO) for d in days]
    hold = _buy_and_hold(histories, days)
    return {"trades": trades, "trades_by_cell": by_cell, "exit_reasons": dict(sorted(reasons.items())), "eval_from": first,
            "blend": _stats(series), "buy_and_hold_equal_weight": _stats(hold)}


def _buy_and_hold(histories: Mapping[str, Sequence[Mt5Bar]], days: Sequence[date]) -> list[Decimal]:
    rets: dict[str, dict[date, Decimal]] = {}
    for s, bars in histories.items():
        rets[s] = {bars[i].day: bars[i].close / bars[i - 1].close - ONE for i in range(1, len(bars))}
    out = []
    for d in days:
        xs = [r[d] for r in rets.values() if d in r]
        out.append(_mean(xs) if xs else ZERO)
    return out


# ================================================================================================ 3. S1-S3 SESSION DESK
@dataclass(frozen=True)
class SessionDay:
    """One cash session: the open and close prices. swap_bp, when given, is the broker's actual overnight credit(+)/debit(-) on a long
    from the PRIOR close to this open, in bp of notional; it replaces the model rate."""
    day: date
    open: Decimal
    close: Decimal
    swap_bp: Optional[Decimal] = None


def _validate_sessions(rows: Sequence[SessionDay]) -> None:
    prev = None
    for r in rows:
        if not isinstance(r, SessionDay) or type(r.day) is not date:
            raise Mt5DemoDeskError("session rows must be SessionDay")
        _num(r.open, "open", positive=True)
        _num(r.close, "close", positive=True)
        if r.swap_bp is not None:
            _num(r.swap_bp, "swap bp")
        if prev is not None and r.day <= prev:
            raise Mt5DemoDeskError("session rows must be strictly increasing by date")
        prev = r.day


class _Window:
    """The trailing S2_LOOKBACK paired (overnight, intraday, financing) returns with running sums and compounded products, so a day costs O(1).
    Products divide the leaving return back out at 50 digits; the op sequence depends only on the past, so a prefix is reproduced bit for bit."""
    __slots__ = ("q", "on_prod", "id_prod", "on_sum", "fin_sum")

    def __init__(self) -> None:
        self.clear()

    def clear(self) -> None:
        self.q: deque = deque()
        self.on_prod = self.id_prod = ONE
        self.on_sum = self.fin_sum = ZERO

    def full(self) -> bool:
        return len(self.q) == S2_LOOKBACK

    def push(self, on: Decimal, idr: Decimal, fin: Decimal) -> None:
        if self.full():
            a, b, c = self.q.popleft()
            self.on_prod /= ONE + a
            self.id_prod /= ONE + b
            self.on_sum -= a
            self.fin_sum -= c
        self.q.append((on, idr, fin))
        self.on_prod *= ONE + on
        self.id_prod *= ONE + idr
        self.on_sum += on
        self.fin_sum += fin

    def read(self) -> tuple[Decimal, Decimal, Decimal, Decimal]:
        """(compounded overnight, compounded intraday, mean overnight bp, mean financing bp)."""
        n = D(len(self.q))
        return self.on_prod - ONE, self.id_prod - ONE, self.on_sum / n / BP, self.fin_sum / n / BP


@_exact
def session_decisions(history: Mapping[str, Sequence[SessionDay]], *, side_cost_bp: Decimal = SIDE_COST_BP,
                      financing_annual: Decimal = SOFR_PLUS_MARKUP) -> list[dict]:
    """One decision per cash day D at D's close, from paired returns that END on the prior session (the rank is fixed before the entry
    quote). S1: a symbol's trailing overnight edge net of financing and the round-trip cost. S2: top quartile long overnight, short intraday
    where the trailing intraday compounded return is negative. A symbol's window is discarded after a data gap (> 5 calendar days)."""
    _num(side_cost_bp, "side cost", minimum=ZERO)
    _num(financing_annual, "financing", minimum=ZERO)
    for rows in history.values():
        _validate_sessions(rows)
    by_day: dict[date, dict[str, tuple[SessionDay, Optional[SessionDay]]]] = {}
    for sym, rows in history.items():
        prev = None
        for r in rows:
            by_day.setdefault(r.day, {})[sym] = (r, prev)
            prev = r
    trailing = {s: _Window() for s in history}
    decisions = []
    for day in sorted(by_day):
        gapped = set()
        for sym, (r, prev) in by_day[day].items():
            if prev is None or (r.day - prev.day).days > 5:           # a gap discards the window BEFORE it is ranked: a stale window never ranks
                trailing[sym].clear()
                gapped.add(sym)
        eligible = {s: trailing[s] for s in by_day[day] if trailing[s].full()}
        ranks, s1 = [], []
        for sym in sorted(eligible):
            on, idr, mean_on_bp, fin_bp = eligible[sym].read()
            ranks.append((sym, on, idr))
            net = mean_on_bp - fin_bp - 2 * side_cost_bp
            s1.append({"symbol": sym, "overnight_gross_bp": _r8(mean_on_bp), "financing_bp": _r8(fin_bp),
                       "round_trip_cost_bp": 2 * side_cost_bp, "overnight_net_bp": _r8(net), "zero_net_round_trip_bp": _r8(mean_on_bp - fin_bp),
                       "signal": "LONG_OVERNIGHT" if net > ZERO else "FLAT"})
        ranks.sort(key=lambda t: (-t[1], t[0]))
        leaders = ranks[:(len(ranks) + 3) // 4] if len(ranks) >= 2 else []
        decisions.append({"day": day, "s1": s1, "s2_ranks": [(s, _r12(a), _r12(b)) for s, a, b in ranks],
                          "s2_long": [t[0] for t in leaders], "s2_short_intraday": [t[0] for t in leaders if t[2] < ZERO]})
        for sym, (r, prev) in by_day[day].items():
            if sym in gapped:
                continue
            on = r.open / prev.close - ONE
            if r.swap_bp is not None:
                fin = -r.swap_bp * BP
            else:
                fin = financing_annual * (D((r.day - prev.day).days) * 24 - CASH_SESSION_HOURS) / (24 * 360)
            trailing[sym].push(on, r.close / r.open - ONE, fin)
    return decisions


@dataclass(frozen=True)
class HourBar:
    start: datetime                                # UTC bar start, tz-aware
    open: Decimal
    close: Decimal


def session_label(start_utc: datetime, bar_minutes: int = 60) -> str:
    """Which window a bar belongs to, by its midpoint on each venue's own DST-aware local clock. US wins an overlap, then London, then Tokyo."""
    mid = _utc(start_utc, "bar start") + timedelta(seconds=bar_minutes * 30)
    for label, zone, opens, closes in SESSION_WINDOWS:
        local = mid.astimezone(ZoneInfo(zone))
        if local.weekday() < 5 and opens <= local.time() < closes:
            return label
    return "OFF"


@_exact
def session_window_decisions(hours: Sequence[HourBar], *, lookback: int = S3_LOOKBACK, t_min: Decimal = S3_T_MIN,
                             side_cost_bp: Decimal = SIDE_COST_BP) -> list[dict]:
    """S3 for 24-hour gold: per (day, window) the compounded window return; a window-day is traded only if the PRIOR window-days' mean
    return clears its round-trip cost and t >= t_min. Each decision reads strictly earlier window-days."""
    prev = None
    groups: dict[tuple[date, str], list[HourBar]] = {}
    for h in hours:
        if not isinstance(h, HourBar):
            raise Mt5DemoDeskError("hours must be HourBar rows")
        _num(h.open, "open", positive=True)
        _num(h.close, "close", positive=True)
        st = _utc(h.start, "bar start")
        if prev is not None and st <= prev:
            raise Mt5DemoDeskError("hourly bars must be strictly increasing")
        prev = st
        label = session_label(st)
        if label != "OFF":
            groups.setdefault((st.date(), label), []).append(h)
    history: dict[str, list[tuple[date, Decimal]]] = {}
    for (d, label), bs in sorted(groups.items()):
        starts = [b.start for b in bs]
        if len(bs) < S3_MIN_BARS or any(b - a != timedelta(hours=1) for a, b in zip(starts, starts[1:])):
            continue
        history.setdefault(label, []).append((d, bs[-1].close / bs[0].open - ONE))
    cost = 2 * side_cost_bp * BP
    out = []
    for label, rows in sorted(history.items()):
        for k, (d, r) in enumerate(rows):
            prior = [x[1] for x in rows[max(0, k - lookback):k]]
            n = len(prior)
            selected, t, m = False, None, None
            if n >= S3_MIN_OBS:
                m, sd = _mean(prior), _sd(prior)
                t = m / (sd / D(n).sqrt()) if sd > ZERO else None
                selected = bool(t is not None and t >= t_min and m > cost)
            out.append({"day": d, "window": label, "prior_n": n, "prior_mean_bp": None if m is None else _r8(m / BP),
                        "t": None if t is None else _r8(t), "selected": selected, "return": _r12(r), "net_if_traded": _r12(r - cost)})
    out.sort(key=lambda x: (x["day"], x["window"]))
    return out


@_exact
def score_mt5_session_drift(daily_history: Mapping[str, Sequence[SessionDay]], *, as_of_day: date, hourly_history: Optional[Sequence[HourBar]] = None,
                            side_cost_bp: Decimal = SIDE_COST_BP, financing_annual: Decimal = SOFR_PLUS_MARKUP) -> dict:
    """The session desk at the close of as_of_day: S1 (overnight net of the CFD financing swap and the spread drag), S2 (tug of war) and,
    when 24-hour gold hours are given, S3 (which Tokyo/London/US window is currently worth trading). Rows after as_of_day are ignored."""
    if type(as_of_day) is not date:
        raise Mt5DemoDeskError("as_of_day must be a date")
    cut = {s: [r for r in rows if r.day <= as_of_day] for s, rows in daily_history.items()}
    decs = [d for d in session_decisions(cut, side_cost_bp=side_cost_bp, financing_annual=financing_annual) if d["day"] <= as_of_day]
    last = decs[-1] if decs else None
    out: dict = {"strategy": "S1_S3_SESSION", "as_of_day": as_of_day, "s1": last["s1"] if last else [],
                 "s2": {"long_overnight": last["s2_long"], "short_intraday": last["s2_short_intraday"]} if last else None,
                 "s2_ranks": last["s2_ranks"] if last else [], "s3": None}
    if hourly_history is not None:
        keep = [h for h in hourly_history if _utc(h.start, "bar start").date() <= as_of_day]
        w = session_window_decisions(keep, side_cost_bp=side_cost_bp)
        latest: dict[str, dict] = {}
        for row in w:
            latest[row["window"]] = row
        out["s3"] = [latest[k] for k in sorted(latest)]
    return out


def _book_stats(daily: Mapping[date, Decimal]) -> dict:
    return _stats([daily[d] for d in sorted(daily)])


@_exact
def backtest_session_desk(history: Mapping[str, Sequence[SessionDay]], hours: Optional[Sequence[HourBar]] = None, *,
                          side_cost_bp: Decimal = SIDE_COST_BP, financing_annual: Decimal = SOFR_PLUS_MARKUP, delay: int = 0) -> dict:
    """S1 (always-long-overnight and the causally gated version), S2, and S3 over the supplied sealed-truncated rows. Costs per side, the
    financing swap on the overnight leg, no financing on a same-day intraday short. delay=1 fills one session late."""
    if delay not in (0, 1):
        raise Mt5DemoDeskError("delay is 0 or 1 sessions")
    decs = session_decisions(history, side_cost_bp=side_cost_bp, financing_annual=financing_annual)
    c = side_cost_bp * BP
    nxt: dict[str, dict[date, tuple[SessionDay, SessionDay]]] = {}
    for sym, rows in history.items():
        nxt[sym] = {rows[i].day: (rows[i], rows[i + 1]) for i in range(len(rows) - 1)}

    def overnight(sym: str, d: date) -> Optional[Decimal]:
        pair = nxt[sym].get(d)
        if pair is None:
            return None
        a, b = pair
        gap = (b.day - a.day).days
        if gap > 5:
            return None
        fin = -b.swap_bp * BP if b.swap_bp is not None else financing_annual * (D(gap) * 24 - CASH_SESSION_HOURS) / (24 * 360)
        return b.open / a.close - ONE - 2 * c - fin

    def intraday_short(sym: str, d: date) -> Optional[Decimal]:
        pair = nxt[sym].get(d)
        return None if pair is None else -(pair[1].close / pair[1].open - ONE) - 2 * c

    gross_on: dict[date, list[Decimal]] = {}
    gated: dict[date, list[Decimal]] = {}
    s2: dict[date, Decimal] = {}
    for i, dec in enumerate(decs):
        if i + delay >= len(decs):
            break
        use = decs[i + delay]["day"]                 # delay=1: the signal of the close D is acted on at the NEXT session's close
        sig = {x["symbol"]: x["signal"] for x in dec["s1"]}
        for sym in history:
            r = overnight(sym, use)
            if r is None:
                continue
            gross_on.setdefault(use, []).append(r)
            if sig.get(sym) == "LONG_OVERNIGHT":
                gated.setdefault(use, []).append(r)
        longs = dec["s2_long"]
        if longs:
            legs = [overnight(s, use) for s in longs]
            shorts = [intraday_short(s, use) for s in dec["s2_short_intraday"]]
            vals = [x for x in legs if x is not None] + [x for x in shorts if x is not None]
            if vals:
                s2[use] = sum(vals, ZERO) / len(longs)
    out = {"s1_always_overnight": _book_stats({d: _mean(v) for d, v in gross_on.items()}),
           "s1_gated_overnight": _book_stats({d: _mean(v) for d, v in gated.items()}),
           "s1_gated_days": len(gated), "s2_tug_of_war": _book_stats(s2), "s2_days": len(s2),
           "s1_breakeven_round_trip_bp": _s1_breakeven(history, financing_annual)}
    out["s3_gold_windows"] = backtest_session_windows(hours, side_cost_bp=side_cost_bp) if hours is not None else None
    return out


def _s1_breakeven(history: Mapping[str, Sequence[SessionDay]], financing_annual: Decimal) -> dict:
    out = {}
    for sym, rows in sorted(history.items()):
        gross, fin, n = ZERO, ZERO, 0
        for a, b in zip(rows, rows[1:]):
            gap = (b.day - a.day).days
            if gap > 5:
                continue
            gross += b.open / a.close - ONE
            fin += -b.swap_bp * BP if b.swap_bp is not None else financing_annual * (D(gap) * 24 - CASH_SESSION_HOURS) / (24 * 360)
            n += 1
        out[sym] = {"nights": n, "overnight_gross_bp": _r8(gross / n / BP) if n else None,
                    "financing_bp": _r8(fin / n / BP) if n else None,
                    "zero_net_round_trip_bp": _r8((gross - fin) / n / BP) if n else None}
    return out


@_exact
def backtest_session_windows(hours: Sequence[HourBar], *, side_cost_bp: Decimal = SIDE_COST_BP, draws: int = CONTROL_DRAWS,
                             seed: int = SEED) -> dict:
    """S3 on gold hours: net of the window round trip when selected, against a seeded control that draws the same number of window-days at random."""
    rows = session_window_decisions(hours, side_cost_bp=side_cost_bp)
    sel = [r for r in rows if r["selected"]]
    by_window: dict[str, dict] = {}
    for w in sorted({r["window"] for r in rows}):
        rw = [r for r in rows if r["window"] == w]
        by_window[w] = {"window_days": len(rw), "mean_bp": _r8(_mean([r["return"] for r in rw]) / BP),
                        "selected_days": sum(1 for r in rw if r["selected"])}
    out: dict = {"window_days": len(rows), "selected_days": len(sel), "by_window": by_window,
                 "mean_net_bp_selected": _r8(_mean([r["net_if_traded"] for r in sel]) / BP) if sel else None,
                 "zero_net_round_trip_bp": {w: _r8(_mean([r["return"] for r in rows if r["window"] == w]) / BP) for w in sorted(by_window)},
                 "control": None}
    if sel:
        rng = random.Random(f"{seed}:s3")
        pool = [r["net_if_traded"] for r in rows if r["prior_n"] >= S3_MIN_OBS]
        obs = _mean([r["net_if_traded"] for r in sel])
        means = sorted(_mean(rng.sample(pool, min(len(sel), len(pool)))) for _ in range(draws))
        p95 = means[(95 * (len(means) - 1)) // 100]
        out["control"] = {"draws": draws, "p95_mean_net_bp": _r8(p95 / BP), "selected_beats_p95": obs > p95}
    return out


# ================================================================================================ 4. cfd_triple_swap
@dataclass(frozen=True)
class CarryObservation:
    """One symbol at one decision: the quote, the rollover terms and their announcement time. Swaps are signed USD per lot per multiplier day."""
    contract: Mt5Contract
    bid: Decimal
    ask: Decimal
    quote_at: datetime
    rollover_at: datetime
    known_at: datetime
    multiplier: int
    swap_long_usd_per_lot: Decimal
    swap_short_usd_per_lot: Decimal


def wednesday_rollover_utc(day: date) -> Optional[datetime]:
    """The 17:00 New York rollover instant on a Wednesday, as UTC (21:00 in US daylight time, 22:00 in standard time); None on any other day."""
    if type(day) is not date or day.weekday() != 2:
        return None
    return datetime.combine(day, dtime(17), NY).astimezone(UTC)


def _fx_relation_ok(long_symbol: str, short_symbol: str) -> bool:
    if long_symbol == short_symbol:
        return False
    if {long_symbol, short_symbol} == set(METAL_PAIR):
        return True
    if long_symbol in FX_SYMBOLS and short_symbol in FX_SYMBOLS:
        return long_symbol[:3] == short_symbol[:3] or long_symbol[3:] == short_symbol[3:]
    return False


def _leg(obs: CarryObservation, side: str, adverse_bp: Decimal, slippage_bp: Decimal) -> dict:
    c = obs.contract
    mid = (obs.bid + obs.ask) / 2
    slip = mid * slippage_bp * BP
    ask_fill = round_to_tick(obs.ask + slip, c.tick_size, ROUND_CEILING)
    bid_fill = round_to_tick(obs.bid - slip, c.tick_size, ROUND_FLOOR)
    units = c.contract_size * c.usd_per_quote
    notional = mid * units
    price_cost = (ask_fill - bid_fill) * units
    commission = 2 * c.commission_usd_per_side
    adverse = notional * adverse_bp * BP
    swap = obs.multiplier * (obs.swap_long_usd_per_lot if side == "long" else obs.swap_short_usd_per_lot)
    return {"symbol": c.symbol, "side": side, "contract": c, "notional_per_lot": notional, "swap_per_lot": swap,
            "price_cost_per_lot": price_cost, "commission_per_lot": commission, "adverse_per_lot": adverse,
            "net_per_lot": swap - price_cost - commission - adverse,
            "loss_at_stop_per_lot": notional * TRIPLE_STOP_BP * BP + price_cost + commission}


def _carry_report(leg: dict, lots: Decimal) -> dict:
    return {"symbol": leg["symbol"], "side": leg["side"], "lots": lots, "notional_usd": lots * leg["notional_per_lot"],
            "swap_usd": lots * leg["swap_per_lot"], "price_cost_usd": lots * leg["price_cost_per_lot"],
            "commission_usd": lots * leg["commission_per_lot"], "adverse_reserve_usd": lots * leg["adverse_per_lot"],
            "net_usd": lots * leg["net_per_lot"], "stop_loss_usd": lots * leg["loss_at_stop_per_lot"]}


def _candidate_id(as_of: datetime, legs: Sequence[dict]) -> str:
    key = "|".join([_utc(as_of).isoformat()] + [f"{x['symbol']}:{x['side']}" for x in legs])
    return hashlib.sha256(key.encode("ascii")).hexdigest()[:24]


@_exact
def score_mt5_triple_swap(observations: Sequence[CarryObservation], *, as_of: datetime, equity_usd: Decimal,
                          hedge_pairs: Sequence[tuple[str, str]] = (), adverse_bp: Decimal = TRIPLE_ADVERSE_FLOOR_BP,
                          slippage_bp: Decimal = TRIPLE_SLIPPAGE_BP, risk_pct: Decimal = MAX_RISK_PER_TRADE_PCT) -> dict:
    """Wednesday rollover carry candidates, best first. A side qualifies only if multiplier x swap strictly exceeds the modelled round trip
    (spread + slippage, commission) plus the adverse-move buffer, in exact Decimal. hedge_pairs are (long_symbol, short_symbol): a
    correlated FX cross sharing a currency, or gold/silver, with both legs charged in full. Out of the entry window or on a non-Wednesday
    rollover the result is an empty, explained list: this evaluator never guesses a multiplier."""
    now = _utc(as_of, "as_of")
    _num(equity_usd, "equity", positive=True)
    _num(adverse_bp, "adverse bp", minimum=ZERO)
    _num(slippage_bp, "slippage bp", minimum=ZERO)
    _num(risk_pct, "risk pct", positive=True)
    seen: dict[str, CarryObservation] = {}
    for o in observations:
        if not isinstance(o, CarryObservation):
            raise Mt5DemoDeskError("observations must be CarryObservation")
        _check_contract(o.contract, CARRY_SYMBOLS)
        if o.contract.symbol in seen:
            raise Mt5DemoDeskError("duplicate symbol observation")
        seen[o.contract.symbol] = o
    base: dict = {"strategy": "CFD_TRIPLE_SWAP", "as_of": now, "adverse_bp": adverse_bp, "candidates": [], "skipped": []}
    legs: dict[str, dict[str, dict]] = {}
    for sym, o in sorted(seen.items()):
        _num(o.bid, "bid", positive=True)
        _num(o.ask, "ask", minimum=o.bid)
        _num(o.swap_long_usd_per_lot, "long swap")
        _num(o.swap_short_usd_per_lot, "short swap")
        if o.bid % o.contract.tick_size or o.ask % o.contract.tick_size:
            raise Mt5DemoDeskError("bid and ask must lie on the tick")
        quote_at, roll, known = _utc(o.quote_at, "quote"), _utc(o.rollover_at, "rollover"), _utc(o.known_at, "terms")
        if not timedelta(0) <= now - quote_at <= TRIPLE_QUOTE_MAX_AGE:
            raise Mt5DemoDeskError(f"{sym}: stale or future quote")
        if not timedelta(0) <= now - known <= TRIPLE_TERMS_MAX_AGE:
            raise Mt5DemoDeskError(f"{sym}: rollover terms stale or announced in the future")
        local = roll.astimezone(NY)
        if local.weekday() >= 5 or local.time() != dtime(17):
            raise Mt5DemoDeskError(f"{sym}: rollover must be 17:00 New York on a weekday")
        if type(o.multiplier) is not int or not 0 <= o.multiplier <= 7:
            raise Mt5DemoDeskError(f"{sym}: multiplier must be an int 0-7")
        if local.weekday() != 2:
            base["skipped"].append({"symbol": sym, "reason": "NOT_WEDNESDAY_ROLLOVER"})
        elif o.multiplier < 2:
            base["skipped"].append({"symbol": sym, "reason": "MULTIPLIER_NOT_ELEVATED"})
        elif not timedelta(0) < roll - now <= TRIPLE_ENTRY_WINDOW:
            base["skipped"].append({"symbol": sym, "reason": "OUTSIDE_15_MIN_ENTRY_WINDOW"})
        else:
            legs[sym] = {"long": _leg(o, "long", adverse_bp, slippage_bp), "short": _leg(o, "short", adverse_bp, slippage_bp)}
    budget = equity_usd * risk_pct / 100
    cands: list[dict] = []
    for sym in sorted(legs):
        for side in ("long", "short"):
            leg = legs[sym][side]
            if leg["net_per_lot"] <= ZERO:
                continue
            c = leg["contract"]
            lots = min(floor_to_step(budget / leg["loss_at_stop_per_lot"], c.lot_step), floor_to_step(min(TRIPLE_MAX_LOT_PER_LEG, c.lot_max), c.lot_step))
            if lots < c.lot_min:
                base["skipped"].append({"symbol": sym, "side": side, "reason": "BELOW_MIN_LOT"})
                continue
            rep = _carry_report(leg, lots)
            cands.append({"id": _candidate_id(now, [leg]), "kind": "SINGLE", "legs": [rep], "net_usd": rep["net_usd"],
                          "stop_loss_usd": rep["stop_loss_usd"], "residual_notional_usd": rep["notional_usd"]})
    for long_symbol, short_symbol in sorted(set(tuple(p) for p in hedge_pairs)):
        if not _fx_relation_ok(long_symbol, short_symbol):
            raise Mt5DemoDeskError("hedge pair must be FX legs sharing a currency, or gold/silver")
        if long_symbol not in seen or short_symbol not in seen:
            raise Mt5DemoDeskError("hedge pair legs must both be observed")
        if long_symbol not in legs or short_symbol not in legs:
            continue
        a, b = legs[long_symbol]["long"], legs[short_symbol]["short"]
        ca, cb = a["contract"], b["contract"]
        usd = min(min(TRIPLE_MAX_LOT_PER_LEG, ca.lot_max) * a["notional_per_lot"], min(TRIPLE_MAX_LOT_PER_LEG, cb.lot_max) * b["notional_per_lot"],
                  budget / (a["loss_at_stop_per_lot"] / a["notional_per_lot"] + b["loss_at_stop_per_lot"] / b["notional_per_lot"]))
        usd = floor_to_step(usd, max(ca.lot_step * a["notional_per_lot"], cb.lot_step * b["notional_per_lot"]))
        la, lb = floor_to_step(usd / a["notional_per_lot"], ca.lot_step), floor_to_step(usd / b["notional_per_lot"], cb.lot_step)
        if la < ca.lot_min or lb < cb.lot_min:
            base["skipped"].append({"symbol": f"{long_symbol}/{short_symbol}", "reason": "BELOW_MIN_LOT"})
            continue
        ra, rb = _carry_report(a, la), _carry_report(b, lb)
        big, small = max(ra["notional_usd"], rb["notional_usd"]), min(ra["notional_usd"], rb["notional_usd"])
        net = ra["net_usd"] + rb["net_usd"]
        if big - small > big * TRIPLE_HEDGE_RESIDUAL or net <= ZERO:
            continue
        cands.append({"id": _candidate_id(now, [a, b]), "kind": "PAIR_HEDGED", "legs": [ra, rb], "net_usd": net,
                      "stop_loss_usd": ra["stop_loss_usd"] + rb["stop_loss_usd"], "residual_notional_usd": big - small})
    cands.sort(key=lambda x: (-x["net_usd"], [(g["symbol"], g["side"]) for g in x["legs"]]))
    base["candidates"] = cands
    return base


@dataclass(frozen=True)
class CarryFrame:
    """One decision time. prior_overnight_move_bp is the adverse move already REALISED across the previous rollover (known at as_of)."""
    as_of: datetime
    observations: tuple[CarryObservation, ...]
    equity_usd: Decimal
    hedge_pairs: tuple[tuple[str, str], ...] = ()
    prior_overnight_move_bp: Optional[Decimal] = None


@_exact
def triple_swap_decisions(frames: Sequence[CarryFrame], *, floor_bp: Decimal = TRIPLE_ADVERSE_FLOOR_BP) -> list[dict]:
    """One decision per frame. The adverse buffer is the larger of the registered floor and the largest realised prior move in the last
    TRIPLE_BUFFER_HISTORY frames up to and including this one: it reads the past only."""
    out, moves = [], []
    last = None
    for fr in frames:
        at = _utc(fr.as_of, "frame time")
        if last is not None and at <= last:
            raise Mt5DemoDeskError("frames must be strictly increasing")
        last = at
        if fr.prior_overnight_move_bp is not None:
            moves.append(_num(fr.prior_overnight_move_bp, "prior move", minimum=ZERO))
        buffer = max([floor_bp] + moves[-TRIPLE_BUFFER_HISTORY:])
        res = score_mt5_triple_swap(fr.observations, as_of=fr.as_of, equity_usd=fr.equity_usd, hedge_pairs=fr.hedge_pairs, adverse_bp=buffer)
        out.append({"as_of": at, "adverse_bp": buffer, "candidates": [(c["id"], c["kind"], _r12(c["net_usd"])) for c in res["candidates"]],
                    "skipped": res["skipped"]})
    return out


# ================================================================================================ 5. CAUSALITY PROOF (prefix_sha256)
def _shuffled_tail(rows: Sequence, cut: int, seed: int) -> tuple[list, list]:
    head, tail = list(rows[:cut + 1]), list(rows[cut + 1:])
    donors = list(tail)
    random.Random(seed).shuffle(donors)
    return head, list(zip(tail, donors))


_K = D("1.37")


def perturb_future_bars(bars: Sequence[Mt5Bar], cut: int, seed: int = SEED) -> list[Mt5Bar]:
    """Every bar after index cut gets another bar's shuffled payload, rescaled (dates kept, OHLC kept self-consistent)."""
    head, pairs = _shuffled_tail(bars, cut, seed)
    return head + [Mt5Bar(b.day, d.open * _K, d.high * _K, d.low * _K, d.close * _K) for b, d in pairs]


def perturb_future_sessions(rows: Sequence[SessionDay], cut: int, seed: int = SEED) -> list[SessionDay]:
    head, pairs = _shuffled_tail(rows, cut, seed)
    return head + [SessionDay(b.day, d.open * _K, d.close * _K, d.swap_bp) for b, d in pairs]


def perturb_future_hours(rows: Sequence[HourBar], cut: int, seed: int = SEED) -> list[HourBar]:
    head, pairs = _shuffled_tail(rows, cut, seed)
    return head + [HourBar(b.start, d.open * _K, d.close * _K) for b, d in pairs]


def perturb_future_frames(frames: Sequence[CarryFrame], cut: int, seed: int = SEED) -> list[CarryFrame]:
    head, pairs = _shuffled_tail(frames, cut, seed)
    return head + [replace(f, prior_overnight_move_bp=(d.prior_overnight_move_bp or ZERO) + D(9)) for f, d in pairs]


def _time_of(x: Any) -> Any:
    """The comparable time of a row or of a decision dict: its day, its as_of, or (an hourly bar) its UTC date."""
    if isinstance(x, Mapping):
        return x["day"] if "day" in x else x["as_of"]
    for attr in ("day", "as_of"):
        if hasattr(x, attr):
            return getattr(x, attr)
    return x.start.date()


def _proof(full: str, truncated: str, shuffled: str, changed: int, **extra: Any) -> dict:
    return {"invariant": bool(changed) and full == truncated == shuffled, "prefix_sha256": full, "truncated_prefix_sha256": truncated,
            "shuffled_prefix_sha256": shuffled, "perturbed_future_rows": changed, **extra}


def prove_prefix_causality(decide: Callable[[Sequence], list], rows: Sequence, cut: int, perturb: Callable[[Sequence, int], list]) -> dict:
    """The lookahead proof for a series scorer. decide(rows) returns decisions (dicts with day or as_of), each meant to read only rows up to
    itself. prefix_sha256 hashes the decisions at or before rows[cut] from (a) the full series, (b) the series physically truncated at the
    cut, (c) the full series with every later row replaced by shuffled, rescaled payloads. All three must match, and (c) must really have
    changed the future or the proof is vacuous and reports invariant False. A scorer that reads a later row breaks (b) or (c)."""
    if not 0 <= cut < len(rows) - 1:
        raise Mt5DemoDeskError("the cut must leave at least one later row")
    cutoff = _time_of(rows[cut])

    def prefix(decisions: list) -> str:
        return _digest([d for d in decisions if _time_of(d) <= cutoff])

    perturbed = perturb(rows, cut)
    changed = sum(1 for a, b in zip(rows[cut + 1:], perturbed[cut + 1:]) if a != b)
    return _proof(prefix(decide(rows)), prefix(decide(list(rows[:cut + 1]))), prefix(decide(perturbed)), changed, cut_index=cut)


def prove_hours_causality(hours: Sequence[HourBar], cut: int) -> dict:
    """A window-day is one decision, so the cut moves back to the last bar of its UTC day: no decision may straddle the cut."""
    while cut > 0 and hours[cut].start.date() == hours[cut + 1].start.date():
        cut -= 1
    return prove_prefix_causality(session_window_decisions, list(hours), cut, perturb_future_hours)


def prove_session_causality(history: Mapping[str, Sequence[SessionDay]], cut_day: date) -> dict:
    """The same proof across a symbol cross-section: truncation and perturbation are by calendar day, per symbol."""
    def prefix(hist: Mapping[str, Sequence[SessionDay]]) -> str:
        return _digest([d for d in session_decisions(hist) if d["day"] <= cut_day])

    shuffled, changed = {}, 0
    for s, rows in history.items():
        idx = max((i for i, r in enumerate(rows) if r.day <= cut_day), default=-1)
        shuffled[s] = perturb_future_sessions(rows, idx)
        changed += sum(1 for a, b in zip(rows[idx + 1:], shuffled[s][idx + 1:]) if a != b)
    return _proof(prefix(history), prefix({s: [r for r in rows if r.day <= cut_day] for s, rows in history.items()}), prefix(shuffled), changed,
                  cut_day=cut_day)


# ================================================================================================ 6. LOCAL REAL DATA (I/O below this line)
def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _main_checkout_data() -> Optional[Path]:
    """A git worktree keeps its data in the main checkout: follow the .git pointer file to it. No subprocess."""
    try:
        pointer = _repo_root() / ".git"
        if pointer.is_file():
            gitdir = Path(pointer.read_text(encoding="utf-8").split("gitdir:", 1)[1].strip())
            return gitdir.parents[1].parent / "data"
    except (OSError, IndexError, ValueError):
        return None
    return None


def resolve_data_dir(explicit: Optional[Path] = None) -> Optional[Path]:
    cands = [Path(explicit)] if explicit is not None else []
    if explicit is None:
        env = os.environ.get("APEX_DATA_DIR")
        if env:
            cands.append(Path(env))
        cands += [Path("data"), _repo_root() / "data"]
        main = _main_checkout_data()
        if main is not None:
            cands.append(main)
    for c in cands:
        if (c / "etf_live").is_dir():
            return c.resolve()
    return None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _clean_row(o: Decimal, h: Decimal, low: Decimal, c: Decimal, vol: Decimal) -> bool:
    """roc_reset.clean_bars' rule: no bar when a price is not positive, the open/close is more than 0.5% outside its own range, or volume is zero."""
    if min(o, h, low, c) <= ZERO or h < low or vol <= ZERO:
        return False
    hi, lo = h * (ONE + BAR_RANGE_TOL), low * (ONE - BAR_RANGE_TOL)
    return not (c > hi or c < lo or o > hi or o < lo)


def load_etf_proxy(data_dir: Path, etf: str, *, inverted: bool = False, seal_from: date = ETF_SEAL_FROM) -> dict:
    """Daily bars of one ETF file with every row on or after seal_from skipped UNREAD (its date is the only thing looked at)."""
    path = data_dir / "etf_live" / f"{etf}_D1.csv"
    bars: list[Mt5Bar] = []
    sealed = dropped = widened = 0
    with localcontext(_CTX), open(path, newline="", encoding="utf-8") as fh:
        for rec in csv.DictReader(fh):
            try:
                day = date.fromisoformat(rec["time"][:10])
            except (KeyError, ValueError):
                dropped += 1
                continue
            if day >= seal_from:
                sealed += 1
                continue
            try:
                o, h, low, c, v = (D(rec[k]) for k in ("open", "high", "low", "close", "volume"))
            except Exception:  # noqa: BLE001 - a malformed row is no bar
                dropped += 1
                continue
            if not all(x.is_finite() for x in (o, h, low, c, v)) or not _clean_row(o, h, low, c, v) or (bars and day <= bars[-1].day):
                dropped += 1
                continue
            if h < max(o, c) or low > min(o, c):                         # inside the 0.5% tolerance: widen the range to hold its own open and close
                h, low, widened = max(h, o, c), min(low, o, c), widened + 1
            if inverted:                                                   # dollar-yen from a yen ETF: 1/price, high and low swap, 12 places
                inv = lambda x: (ONE / x).quantize(D("1e-12"))
                bars.append(Mt5Bar(day, inv(o), inv(low), inv(h), inv(c)))
            else:
                bars.append(Mt5Bar(day, o, h, low, c))
    if bars:
        validate_bars(bars)
    return {"etf": etf, "bars": bars, "sealed_rows_skipped": sealed, "rows_dropped": dropped, "ranges_widened": widened,
            "sha256": _sha256_file(path)}


def load_gold_hours(data_dir: Path, *, seal_from: date = HOURLY_SEAL_FROM) -> Optional[dict]:
    """PAXG hourly (a 24/7 gold token) as the gold-hours stand-in. Rows on or after seal_from are skipped unread; weekends are not session hours."""
    path = data_dir / "PAXGUSDT_H1.csv"
    if not path.is_file():
        return None
    bars: list[HourBar] = []
    sealed = dropped = 0
    with localcontext(_CTX), open(path, newline="", encoding="utf-8") as fh:
        for rec in csv.DictReader(fh):
            try:
                st = datetime.strptime(rec["time"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
            except (KeyError, ValueError):
                dropped += 1
                continue
            if st.date() >= seal_from:
                sealed += 1
                continue
            try:
                o, h, low, c = (D(rec[k]) for k in ("open", "high", "low", "close"))
            except Exception:  # noqa: BLE001
                dropped += 1
                continue
            if not all(x.is_finite() for x in (o, h, low, c)) or min(o, h, low, c) <= ZERO or h < max(o, c) or low > min(o, c) or (bars and st <= bars[-1].start):
                dropped += 1
                continue
            bars.append(HourBar(st, o, c))
    return {"bars": bars, "sealed_rows_skipped": sealed, "rows_dropped": dropped, "sha256": _sha256_file(path)}


def _as_sessions(bars: Sequence[Mt5Bar]) -> list[SessionDay]:
    return [SessionDay(b.day, b.open, b.close) for b in bars]


@_exact
def wednesday_gap_diagnostic(histories: Mapping[str, Sequence[Mt5Bar]]) -> dict:
    """UPPER BOUND ONLY. Wednesday close to Thursday open on the ETF proxies, in bp. The rollover hold is minutes to hours on a near 24-hour
    CFD, which daily ETF bars cannot measure; this is the move if the position were instead held to the next cash open."""
    out = {}
    for sym, bars in sorted(histories.items()):
        moves = [(b.open / a.close - ONE) / BP for a, b in zip(bars, bars[1:]) if a.day.weekday() == 2 and (b.day - a.day).days == 1]
        if len(moves) < 20:
            out[sym] = {"wednesday_nights": len(moves)}
            continue
        moves.sort()
        lo, hi = moves[(5 * (len(moves) - 1)) // 100], moves[(95 * (len(moves) - 1)) // 100]
        out[sym] = {"wednesday_nights": len(moves), "mean_bp": _r8(_mean(moves)), "adverse_for_long_p95_bp": _r8(-lo),
                    "adverse_for_short_p95_bp": _r8(hi),
                    "registered_5bp_reserve_covers_both_p95": bool(-lo <= TRIPLE_ADVERSE_FLOOR_BP and hi <= TRIPLE_ADVERSE_FLOOR_BP)}
    return out


# ------------------------------------------------------------------------------------------------ the causality fixtures and the snapshot
def _synthetic_bars(n: int, seed: int = 7) -> list[Mt5Bar]:
    rng = random.Random(seed)
    px, day, out = D(100), date(2010, 1, 4), []
    while len(out) < n:
        if day.weekday() < 5:
            o = px
            c = o * (ONE + (D(rng.randint(-120, 130)) - D(2)) * BP)
            hi, lo = max(o, c) * (ONE + D(rng.randint(1, 60)) * BP), min(o, c) * (ONE - D(rng.randint(1, 60)) * BP)
            out.append(Mt5Bar(day, o.quantize(D("0.0001")), hi.quantize(D("0.0001")), lo.quantize(D("0.0001")), c.quantize(D("0.0001"))))
            px = c
        day += timedelta(days=1)
    return out


def _gate_status(state_dir: Optional[Path]) -> tuple[dict, Optional[bool]]:
    if state_dir is None:
        return {"status": "NO_ACCOUNT_OBSERVATION", "reason_code": "STATE_DIR_NOT_PROVIDED"}, None
    base = Path(state_dir) / "mt5_demo"
    try:
        halt = (base / "HALT").exists()
    except OSError:
        halt = True                                                      # an unreadable marker blocks
    obs = base / "account.json"
    if not obs.is_file():
        return {"status": "NO_ACCOUNT_OBSERVATION", "reason_code": "NO_ACCOUNT_FILE"}, halt
    try:
        validate_mt5_demo_account(json.loads(obs.read_text(encoding="utf-8")), require_ic_markets=True)
    except Mt5LiveAccountBlockedError as err:
        return {"status": "BLOCKED_NOT_DEMO", "reason_code": err.code}, halt
    except (OSError, ValueError):
        return {"status": "BLOCKED_NOT_DEMO", "reason_code": "MT5_ACCOUNT_UNREADABLE"}, halt
    return {"status": "DEMO_VERIFIED", "reason_code": "OK"}, halt


@_exact
def build_mt5_demo_desk_snapshot(*, data_dir: Optional[Path] = None, state_dir: Optional[Path] = None, now_ms: Optional[int] = None) -> dict:
    """The canonical viewer-safe snapshot: no path, login, server name or secret, no float, sealed rows unread, SHA-256 over the rest.
    Real-data sections are development-window diagnostics on ETF proxies; promotion_claim is always NONE."""
    if now_ms is not None and (type(now_ms) is not int or now_ms < 0):
        raise Mt5DemoDeskError("now_ms must be a non-negative int")
    root = resolve_data_dir(data_dir)
    gate, halt = _gate_status(state_dir)
    doc: dict = {
        "schema": SCHEMA, "name": NAME, "generated_at_ms_pc": time.time_ns() // 1_000_000 if now_ms is None else now_ms,
        "paper_shadow_only": PAPER_SHADOW_ONLY, "live_order_capable": LIVE_ORDER_CAPABLE, "execution_mode": EXECUTION_MODE,
        "mt5_demo_only": MT5_DEMO_ONLY, "mt5_live_execution_blocked": MT5_LIVE_EXECUTION_BLOCKED, "promotion_claim": "NONE",
        "preset": {"path": PRESET_PATH, "demo_only_guard": True, "magic_number": MAGIC_NUMBER, "max_risk_per_trade_pct": MAX_RISK_PER_TRADE_PCT,
                   "max_daily_loss_pct": MAX_DAILY_LOSS_PCT, "max_drawdown_pct": MAX_DRAWDOWN_PCT, "lot_step": LOT_STEP},
        "registrations": list(REGISTRATIONS), "account_gate": gate, "halt_marker_present": halt,
        "universe": {"v1": list(V1_SYMBOLS), "session": list(SESSION_SYMBOLS), "triple_swap": "FX G8 crosses, metals, cash indices (terminal-exported contracts)"},
        "v1_grid": [{"peak_min": c[0], "reset_band": c[1], "trail_atr": c[2]} for c in V1_GRID],
        "sealed": {"etf_daily_from": ETF_SEAL_FROM, "hourly_from": HOURLY_SEAL_FROM},
    }
    if root is None:
        doc["data"] = {"status": "NO_LOCAL_DATA"}
        doc["v1_roc_reset"] = doc["session_desk"] = doc["triple_swap"] = {"status": "NOT_SCORED_NO_LOCAL_DATA"}
        fixture = _synthetic_bars(420)
        doc["sealed"]["rows_read_at_or_after_seal"] = 0
        doc["causality"] = {"source": "SYNTHETIC_FIXTURE", "v1": _v1_proof(fixture, len(fixture) - 150)}
    else:
        loaded = {s: load_etf_proxy(root, etf, inverted=inv) for s, etf, inv in PROXIES}
        hist = {s: v["bars"] for s, v in loaded.items()}
        sess = {s: _as_sessions(hist[s]) for s in SESSION_PROXY_SYMBOLS}
        gold = load_gold_hours(root)
        hours = gold["bars"] if gold else None
        doc["sealed"]["rows_read_at_or_after_seal"] = (sum(1 for bars in hist.values() for b in bars if b.day >= ETF_SEAL_FROM)
                                                       + (sum(1 for h in hours if h.start.date() >= HOURLY_SEAL_FROM) if hours else 0))
        feats = {s: roc_reset_features(b) for s, b in hist.items()}
        doc["data"] = {"status": "LOCAL_REAL_PROXY", "kind": "ETF daily bars, not MT5 CFD history",
                       "proxies": [{"symbol": s, "etf": etf, "inverted": inv, "bars": len(hist[s]), "first": hist[s][0].day, "last": hist[s][-1].day,
                                    "sealed_rows_skipped": loaded[s]["sealed_rows_skipped"], "rows_dropped": loaded[s]["rows_dropped"],
                                    "ranges_widened": loaded[s]["ranges_widened"], "sha256": loaded[s]["sha256"]} for s, etf, inv in PROXIES],
                       "unmapped": [{"symbol": s, "reason": why} for s, why in UNMAPPED],
                       "gold_hours": None if gold is None else {"source": "PAXGUSDT_H1 (24/7 gold token, weekdays only)", "bars": len(hours),
                                                                "sealed_rows_skipped": gold["sealed_rows_skipped"], "sha256": gold["sha256"]}}
        v1 = {"status": "DEV_DIAGNOSTIC_ETF_PROXY", "window": "2007..2018-12-31 (holdout 2019+ sealed, not opened)", "side_cost_bp": SIDE_COST_BP,
              "financing_annual": ETF_FUNDING,
              "base": backtest_roc_reset(hist, features=feats),
              "double_cost": backtest_roc_reset(hist, side_cost_bp=2 * SIDE_COST_BP, financing_annual=2 * ETF_FUNDING, features=feats),
              "one_session_late": backtest_roc_reset(hist, delay=1, features=feats)}
        v1["dev_bar"] = _v1_bar(v1)
        doc["v1_roc_reset"] = v1
        doc["session_desk"] = {"status": "DEV_DIAGNOSTIC_ETF_PROXY", "side_cost_bp": SIDE_COST_BP, "financing_annual": SOFR_PLUS_MARKUP,
                               "base": backtest_session_desk(sess, hours),
                               "double_cost": backtest_session_desk(sess, hours, side_cost_bp=2 * SIDE_COST_BP),
                               "one_session_late": backtest_session_desk(sess, hours, delay=1)}
        doc["triple_swap"] = {"status": "NOT_SCORED_NO_LOCAL_SWAP_LEDGER",
                              "why": "swap terms and rollover quotes come from the demo terminal export; nothing local holds them",
                              "wednesday_gap_upper_bound": wednesday_gap_diagnostic(hist)}
        tail = hist["US500"][-800:]
        proofs = {"source": "REAL_DEV_PROXY", "v1": _v1_proof(tail, 600),
                  "s1_s2": prove_session_causality(sess, sess["US500"][-200].day)}
        if hours:
            proofs["s3"] = prove_hours_causality(hours[-12000:], 9000)
        doc["causality"] = proofs
    doc["causality"]["triple_swap"] = _triple_fixture_proof()
    wired = _wire(doc)
    wired["snapshot_sha256"] = hashlib.sha256(_canonical(wired).encode("ascii")).hexdigest()
    return wired


def _v1_proof(bars: Sequence[Mt5Bar], cut: int) -> dict:
    return prove_prefix_causality(roc_reset_decisions, list(bars), cut, perturb_future_bars)


def _v1_bar(v1: Mapping) -> dict:
    b, dbl, late = v1["base"], v1["double_cost"], v1["one_session_late"]
    sh = lambda x: x["blend"]["sharpe"]
    ok = lambda x: x is not None and x > ZERO
    checks = {"dev_sharpe_gt_0_75": sh(b) is not None and sh(b) > DEV_SHARPE_BAR, "trades_ge_100": b["trades"] >= MIN_TRADES,
              "max_drawdown_lt_25pct": b["blend"]["max_drawdown"] is not None and b["blend"]["max_drawdown"] < MAX_DD_BAR,
              "positive_at_double_cost": ok(sh(dbl)), "positive_one_session_late": ok(sh(late))}
    return {"checks": checks, "dev_bar_passed": all(checks.values()),
            "verdict": "DEV_BAR_PASSED_HOLDOUT_STILL_SEALED" if all(checks.values()) else "DEV_BAR_FAILED",
            "not_run_here": ["spell-matched random-date control", "deflated Sharpe", "PBO", "purged walk-forward", "holdout"]}


def _triple_fixture_proof() -> dict:
    """The causality proof on a deterministic synthetic Wednesday series (frame values are test fixtures, not broker facts)."""
    frames = _synthetic_frames(12)
    return prove_prefix_causality(triple_swap_decisions, frames, 7, perturb_future_frames)


def _synthetic_frames(n: int) -> list[CarryFrame]:
    c = Mt5Contract("EURUSD", D(100000), D("0.00001"), D("0.0001"), ONE)
    out, day = [], date(2026, 1, 7)                                      # a Wednesday
    while len(out) < n:
        roll = wednesday_rollover_utc(day)
        at = roll - timedelta(minutes=5)
        ob = CarryObservation(c, D("1.10000"), D("1.10002"), at - timedelta(seconds=3), roll, at - timedelta(hours=2), 3, D("40.00") + D(len(out)),
                              D("-60.00"))
        out.append(CarryFrame(at, (ob,), D(10000), (), D(2 + len(out) % 3)))
        day += timedelta(days=7)
    return out


def verify_mt5_demo_desk_snapshot(doc: Any) -> bool:
    """True only for an untampered snapshot of this schema that still says demo-only, paper-only and live-blocked, holds no float, and whose
    SHA-256 over everything but itself matches. Any failure, of any kind, is False."""
    try:
        if not isinstance(doc, Mapping) or doc.get("schema") != SCHEMA or _has_float(doc):
            return False
        want = doc.get("snapshot_sha256")
        if type(want) is not str or re.fullmatch(r"[0-9a-f]{64}", want) is None:
            return False
        if (doc.get("mt5_demo_only") is not True or doc.get("mt5_live_execution_blocked") is not True
                or doc.get("paper_shadow_only") is not True or doc.get("live_order_capable") is not False):
            return False
        body = {k: v for k, v in doc.items() if k != "snapshot_sha256"}
        return hashlib.sha256(_canonical(body).encode("ascii")).hexdigest() == want
    except Exception:  # noqa: BLE001 - an unverifiable document is not verified
        return False


# ------------------------------------------------------------------------------------------------ CLI
def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m apex.mt5_demo_desk", description="Demo-only MT5 desk snapshot (no order, no network).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("snapshot", help="build the canonical snapshot")
    s.add_argument("--data-dir")
    s.add_argument("--state-dir")
    s.add_argument("--out", help="write here atomically instead of stdout")
    v = sub.add_parser("verify", help="verify a snapshot file")
    v.add_argument("file")
    a = ap.parse_args(argv)
    if a.cmd == "verify":
        ok = verify_mt5_demo_desk_snapshot(json.loads(Path(a.file).read_text(encoding="utf-8")))
        print("VERIFIED" if ok else "REJECTED")
        return 0 if ok else 1
    doc = build_mt5_demo_desk_snapshot(data_dir=Path(a.data_dir) if a.data_dir else None, state_dir=Path(a.state_dir) if a.state_dir else None)
    text = json.dumps(doc, sort_keys=True, indent=2)
    if a.out:
        out = Path(a.out)
        tmp = out.with_name(out.name + ".tmp")
        tmp.write_text(text + "\n", encoding="utf-8")
        os.replace(tmp, out)
    else:
        sys.stdout.write(text + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
