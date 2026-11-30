"""Wave 37-A: Shizu-Plus low-turnover structural price-action and session-gap alpha lab.

Research specification, fixed BEFORE the first real-data run. No parameter below was
chosen or changed after seeing a real-data result. Offline research only: it places no
orders, imports nothing from ``apex.live`` and authorizes no capital.

Why this exists. Shizu's two D1 reframings (``SHIZU_D1_WICK_CONT`` and
``SHIZU_D1_EFFICIENT_TREND_5D``, Wave 24) were interesting because they trade a few
times a month, so a taker fee is a small share of the edge. High-churn hourly rules bled
out in Wave 35-B. This lab pushes the same idea one level further with six low-turnover
rules and reports every one of them honestly, including the ones that fail.

Clocks and fills (GROUND_TRUTH 2, 6). Every frame is indexed by BAR CLOSE time in naive
UTC. A D1 bar opens at 00:00 and is usable only from the next 00:00. A decision made at
the close of bar t is filled at that same close, pays a taker fee plus spread/slippage
of at least 8 bp per side, and earns the first price return AFTER the fill. The cost
includes at least 3 bp of slippage for the minutes between a bar closing and an order
landing. There is no maker fill, no mid fill and no fill at a price that is not observed.
Positions are fractions of sleeve capital and are not re-weighted for price drift. Funding
is charged from observed settlements; a long pays a positive rate. A held leg whose
funding is unobserved is debited 10 bp per day and counted, and a new position needs funding
observed on the decision day.

Stress tests, run on every sleeve: 2x execution cost; 1-day execution lag (the same
decisions filled one full day later); and both together. SP04 is an 8-hour event trade, so
its lag gate is a 4-hour delay and the literal 24-hour delay is reported beside it.

Never-Tighten-Winners ATR stop (Wave 34 convention). A position's stop distance is
``k x ATR14`` measured at entry or at any later bar, whichever is widest: the distance is
a running maximum, so a quiet market or a growing profit can never choke a winner. The
stop level moves only in the profit direction, measured from the best close since entry.
A close beyond the stop exits at that close. ``k = 4`` for every sleeve.

Sizing. Each new position risks 2.0% of sleeve capital to its initial stop distance,
capped at 35% of capital per name and 2.0 of gross exposure; an entry that would break
the gross cap is refused. Size is frozen at entry, so a held position creates no turnover.

Strategies (all fixed; ATR14 is the 14-bar mean true range):

SP01 D1 wick absorption continuation. Shizu's rule: a bar pierces the prior 20-bar low
(or high) and closes back inside the prior 20-bar range. Shizu trades the continuation of
the absorbed break (short after an absorbed low break, long after an absorbed high break).
Upgrades: the piercing wick must be at least half of the bar's range, the bar range must be
at least the prior ATR14, and when volume is observed (15 of the last 20 bars non-zero)
volume must be at least its trailing 20-bar median. Hold 5 bars, re-armed by a same-side
event. Universe: 20 liquid crypto perps plus PAXG gold.

SP02 Kaufman efficiency multi-horizon trend. ER_n = (C_t - C_{t-n}) / sum|dC| over n bars.
Horizon n is "efficient" when |ER_n| >= theta_n with theta = 0.80 / 0.65 / 0.55 for
n = 5 / 10 / 20 (theta_20 is Shizu's 0.55). Vote = efficient longs minus efficient shorts.
Enter at |vote| >= 2, exit when the vote no longer supports the side or the stop is hit.
Noisy chop produces no vote, so no position and no fee.

SP03 NR7 volatility-squeeze expansion. Setup bar: narrowest range of the last 7 bars and
ATR7 / ATR30 <= 0.70. Within the next 3 bars, a CLOSE beyond the setup bar's high (or low)
on a bar whose range is at least the prior ATR14 enters in that direction. Exit only by the
4 ATR never-tighten stop, or after 120 bars.

SP04 weekend gap and Monday reopen. Extends the registered ``weekend_fade`` rule (HL_EDGE
cluster 62). Move = log(price Sun 20:00 / price Sat 00:00 UTC). If |move| >= 1%, trade
against it from Sunday 20:00 to Monday 04:00, one unit of capital per weekend split by
inverse 30-day volatility, charged the doubled weekend-book slippage. Venues: Binance BTC,
ETH, PAXG and 21 alts (hourly), Binance TradFi perps (hourly), and xyz builder perps (4h,
development window only, see below).

SP05 funding crowding times wick exhaustion. z = trailing-90-day z-score of the 3-day mean
Hyperliquid funding (the day itself is excluded from its own baseline). When z >= 1.75 AND an
upper-wick exhaustion bar (upper wick at least half the range, close below the midpoint,
range at least the prior ATR14) occurred in the last 2 bars, go short; mirror at z <= -1.75.
Exit 7 bars after the last qualifying bar, when |z| falls to 0.5, or at the stop.

SP06 cross-sectional efficiency momentum, market neutral. Score = ER20 x RAM60, where
ER20 = |C_t - C_{t-20}| / path (in [0, 1]) and RAM60 = 60-bar return / (60-bar daily stdev x
sqrt 60). Long the top quartile, short the bottom quartile; a name stays in until it falls
inside the 40th to 60th percentile band (the turnover deadband). Slot size 10% of capital.
A BTC hedge cancels the book's rolling 90-day beta and is re-set only when it drifts 0.05.
At least 12 eligible names are required, otherwise the book is flat.

Combined portfolio. At each calendar-month start, sleeves with at least 252 days of history
and a positive Sharpe on data ending 10 days before that month are held at equal weight for the
month (cash if none). Every weight uses only data that existed at the time, so the whole
span is out-of-sample by construction. The equal-weight baseline holds every available sleeve.

Statistics. Development = first 60% of each sleeve's eligible days, then a 10-day purge, then
the remaining out-of-sample days. DSR deflates by ``REGISTRY_TRIALS + 6`` trials with the firm
Sharpe dispersion. PBO is CSCV (8 time blocks, all 70 splits) across the sleeves on common
days. Controls: the sleeve's own positions circularly shifted in time (24 shifts) for D1 sleeves,
random direction per weekend (24 seeds) for SP04. A sleeve must beat its control's 95th
percentile Sharpe to rank above BORDERLINE_SHADOW.

Sealed data. Shizu's parent study sealed 2026-09-01 to 2026-11-22; xyz builder markets sealed
2026-07-01 to 2026-11-06 (hl_xyz.py). Every loader drops any bar closing after 2026-09-01 and
any xyz bar closing after 2026-07-01 at the file boundary, so no sealed row reaches a
computation. This module opens no registered holdout. Its development/out-of-sample split is
descriptive and every parameter above is fixed.

Floats are used for research statistics only. Costs and reported summary figures use
``decimal.Decimal``. Non-finite values fail closed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, localcontext
from hashlib import sha256
from itertools import combinations
import json
import math
from pathlib import Path
from typing import Callable

import numpy as np
import pandas as pd

from apex.backtest.metrics import deflated_sharpe, probabilistic_sharpe
from apex.trials import REGISTRY_TRIALS

SCHEMA = "apex.shizu_plus_alpha_lab.v1"
PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
LOCAL = "LOCAL_REAL_PARQUET"
FIXTURE = "CI_DETERMINISTIC_BENCHMARK"

HOUR = pd.Timedelta(hours=1)
DAY = pd.Timedelta(days=1)
ZERO = Decimal("0")
ONE = Decimal("1")
BPS = Decimal("10000")

NEW_HYPOTHESES = 6
DSR_TRIALS = REGISTRY_TRIALS + NEW_HYPOTHESES
FIRM_VAR_SR = 0.91 ** 2 / 365

# Sealed windows: nothing closing after these instants is ever used.
SEALED_START = pd.Timestamp("2026-09-01")
XYZ_SEALED_START = pd.Timestamp("2026-07-01")

# Costs per side, as exact fractions of notional.
TAKER_FEE = Decimal("0.0005")          # 5.0 bp taker
HIP3_TAKER_FEE = Decimal("0.0009")     # 9.0 bp standard builder-market taker (GROUND_TRUTH 1.1)
SLIP_MAJOR = Decimal("0.0003")         # 3 bp spread/slippage, six largest perps
SLIP_ALT = Decimal("0.0006")           # 6 bp spread/slippage
SLIP_WEEKEND_MAJOR = Decimal("0.0006")  # doubled: a weekend book is thin
SLIP_WEEKEND_ALT = Decimal("0.0012")
COST_MAJOR = TAKER_FEE + SLIP_MAJOR
COST_ALT = TAKER_FEE + SLIP_ALT
COST_WEEKEND_MAJOR = TAKER_FEE + SLIP_WEEKEND_MAJOR
COST_WEEKEND_ALT = TAKER_FEE + SLIP_WEEKEND_ALT
COST_WEEKEND_XYZ = HIP3_TAKER_FEE + SLIP_WEEKEND_MAJOR
MAJORS = frozenset({"BTC", "ETH", "SOL", "BNB", "XRP", "DOGE"})
CRYPTO_UNIVERSE = (
    "BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "ADA", "AVAX", "LINK", "DOT",
    "LTC", "BCH", "ATOM", "TRX", "FIL", "UNI", "AAVE", "NEAR", "ARB", "OP",
)
GOLD = "PAXG"

# Fixed strategy parameters (see the module docstring).
ATR_N = 14
STOP_K = 4.0
RISK_PER_TRADE = 0.02
NAME_CAP = 0.35
GROSS_CAP = 2.0
MISSING_FUNDING_DEBIT = 0.001
BREAK_N = 20
WICK_FRAC = 0.5
RANGE_X = 1.0
VOLUME_WINDOW = 20
VOLUME_OBSERVED = 15
SP01_HOLD = 5
ER_WINDOWS = (5, 10, 20)
ER_THRESHOLDS = (0.80, 0.65, 0.55)
ER_ENTER_VOTES = 2
NR_N = 7
SQUEEZE_RATIO = 0.70
SETUP_WINDOW = 3
SP03_MAX_HOLD = 120
WEEKEND_THRESHOLD = 0.01
SATURDAY_HOUR = 120  # hour of week (Monday 00:00 = 0) at which the weekend reference price is struck
WEEKEND_ENTRY_H, WEEKEND_MID_H, WEEKEND_EXIT_H = 44, 48, 52  # hours after Saturday 00:00 UTC
XYZ_MIN_USD_VOLUME = 1_000_000.0
FUNDING_Z = 1.75
FUNDING_Z_WINDOW = 90
FUNDING_SMOOTH = 3
FUNDING_CONFIRM = 2
SP05_HOLD = 7
FUNDING_Z_EXIT = 0.5
XS_ER_N, XS_MOM_N, BETA_N = 20, 60, 90
XS_ENTER_HI, XS_EXIT_HI, XS_ENTER_LO, XS_EXIT_LO = 0.75, 0.60, 0.25, 0.40
XS_SLOT = 0.10
XS_MIN_NAMES = 12
HEDGE_BAND = 0.05
MIN_DAYS = 150
MIN_OOS_DAYS = 45
PURGE_DAYS = 10
WF_MIN_HISTORY = 252
CONTROL_RUNS = 24

STRATEGIES = (
    ("SP01_D1_WICK_ABSORPTION_CONT", "D1 wick absorption continuation", "price_action"),
    ("SP02_KAUFMAN_ER_MULTI_HORIZON_TREND", "Kaufman efficiency multi-horizon trend", "trend"),
    ("SP03_NR7_VOL_SQUEEZE_EXPANSION", "NR7 volatility squeeze expansion", "breakout"),
    ("SP04_MULTI_ASSET_WEEKEND_AND_SESSION_GAP", "Weekend gap and Monday reopen", "session_gap"),
    ("SP05_FUNDING_CROWDING_X_WICK_EXHAUSTION", "Funding crowding times wick exhaustion", "contrarian_carry"),
    ("SP06_XS_EFFICIENCY_MOMENTUM_NEUTRAL", "Cross-sectional efficiency momentum, market neutral", "market_neutral"),
)
VERDICTS = (
    "INSUFFICIENT_REAL_BARS", "FAIL_NEGATIVE_OR_COST_DRAG", "FAIL_STRESS_FRAGILE",
    "BORDERLINE_SHADOW", "PROMISING_POSITIVE_OOS", "PASS_STRONG_ALPHA",
)


class ShizuPlusError(ValueError):
    """Raised when an input would force the lab to guess instead of fail closed."""


@dataclass
class Market:
    close: pd.DataFrame
    signal: Callable[..., pd.DataFrame]
    inputs: dict[str, pd.DataFrame] = field(default_factory=dict)
    funding: pd.DataFrame | None = None
    costs: dict[str, float] = field(default_factory=dict)
    missing_debit: float = MISSING_FUNDING_DEBIT
    variants: dict[str, "Market"] = field(default_factory=dict)
    warmup: int = 0
    min_names: int = 1
    control: str = "shift"


@dataclass
class Sleeve:
    market: Market
    datasets: list[str]
    description: str
    details: dict = field(default_factory=dict)
    lag_gate: str = "lag_1d"


@dataclass
class Execution:
    raw: pd.Series
    cost: pd.Series
    fills: pd.Series
    weight: pd.DataFrame
    before: pd.DataFrame
    returns: pd.DataFrame
    funding: pd.DataFrame | None
    funded_missing: int

    @property
    def net(self) -> pd.Series:
        return self.raw - self.cost

    @property
    def stress(self) -> pd.Series:
        return self.raw - 2 * self.cost


@dataclass
class DailyData:
    open: pd.DataFrame
    high: pd.DataFrame
    low: pd.DataFrame
    close: pd.DataFrame
    volume: pd.DataFrame
    funding: pd.DataFrame
    funding_hl: pd.DataFrame
    costs: dict[str, float]
    datasets: list[str]
    funding_source_days: dict[str, int] = field(default_factory=dict)


@dataclass
class Instrument:
    price: pd.Series
    prints: pd.Series | None
    usd_volume: pd.Series | None
    cost: float
    dataset: str


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _finite(frame):
    return frame.where(np.isfinite(frame))


def _empty(columns=()):
    return pd.DataFrame(columns=list(columns), index=pd.DatetimeIndex([]), dtype=float)


def _stamps(frame: pd.DataFrame):
    """Observation labels as naive UTC, or None when the file has no usable clock."""
    raw = frame.index
    for name in ("t", "time", "open_time", "calc_time"):
        if name in frame:
            raw = frame[name]
            break
    if pd.api.types.is_numeric_dtype(raw):
        return None  # a bare number has no stated unit: refuse rather than guess
    try:
        return pd.DatetimeIndex(pd.to_datetime(raw, utc=True, errors="coerce")).tz_convert(None)
    except (TypeError, ValueError):
        return None


def _load(path: Path) -> pd.DataFrame | None:
    if not path.is_file():
        return None
    try:
        return pd.read_csv(path) if path.suffix == ".csv" else pd.read_parquet(path)
    except (OSError, ValueError, ImportError):
        return None


def _clip(frame: pd.DataFrame, labels: pd.DatetimeIndex, delay, until: pd.Timestamp) -> pd.DataFrame:
    """Re-stamp by bar close, drop bars not yet closed or sealed, de-duplicate and sort."""
    out = frame.copy()
    out.index = labels + delay
    out = out.loc[out.index.notna() & (out.index <= until)]
    return out.loc[~out.index.duplicated(keep="last")].sort_index()


def _read(path: Path, columns: tuple[str, ...], until: pd.Timestamp, delay=pd.Timedelta(0)) -> pd.DataFrame:
    """Read only the needed numeric columns; any non-finite value becomes a gap."""
    frame = _load(path)
    if frame is None:
        return _empty(columns)
    labels = _stamps(frame)
    if labels is None:
        return _empty(columns)
    values = frame.reindex(columns=columns).apply(pd.to_numeric, errors="coerce")
    values.index = labels
    values = values.loc[values.index.notna()]
    return _finite(_clip(values, values.index, delay, until))


def _read_ohlcv(path: Path, until: pd.Timestamp, delay) -> pd.DataFrame:
    """OHLCV with a hard consistency check: an impossible bar becomes a gap, not a guess."""
    cols = ("open", "high", "low", "close", "volume")
    frame = _load(path)
    if frame is None:
        return _empty(cols)
    labels = _stamps(frame)
    if labels is None:
        return _empty(cols)
    frame = frame.rename(columns={"o": "open", "h": "high", "l": "low", "c": "close", "v": "volume"})
    values = frame.reindex(columns=cols).apply(pd.to_numeric, errors="coerce")
    px = values[["open", "high", "low", "close"]]
    body_hi, body_lo = px[["open", "close"]].max(axis=1), px[["open", "close"]].min(axis=1)
    sane = (
        np.isfinite(px).all(axis=1) & (px > 0).all(axis=1) & (px["high"] >= px["low"])
        & (px["high"] >= body_hi * (1 - 1e-9)) & (px["low"] <= body_lo * (1 + 1e-9))
    )
    values.loc[~sane, ["open", "high", "low", "close"]] = np.nan
    values["volume"] = values["volume"].where(np.isfinite(values["volume"]) & (values["volume"] >= 0), 0.0)
    values.index = labels
    values = values.loc[values.index.notna()]
    return _clip(values, values.index, delay, until)


def _combine(frames: list[pd.DataFrame]) -> pd.DataFrame:
    frames = [f for f in frames if len(f)]
    if not frames:
        return pd.DataFrame(index=pd.DatetimeIndex([]), columns=["rate"], dtype=float)
    data = pd.concat(frames).sort_index(kind="stable")
    return data.loc[~data.index.duplicated(keep="last")]


def _daily_cash(prints: pd.Series, minimum: int) -> pd.Series:
    """Daily funding, labelled by the day's close. A day with too few prints is a gap."""
    prints = prints.dropna()
    if prints.empty:
        return pd.Series(dtype=float)
    prints = prints.loc[~prints.index.floor("h").duplicated(keep="last")]
    day = (prints.index.floor("h") - pd.Timedelta(nanoseconds=1)).normalize() + DAY
    groups = prints.groupby(day)
    return groups.sum().where(groups.count() >= minimum)


def _window_sums(prints: pd.Series, left: pd.DatetimeIndex, right: pd.DatetimeIndex):
    """Sum and count of settlements in (left, right]; a print stamped within 1 s after a
    boundary belongs to the window before it (exchange stamps carry millisecond jitter)."""
    if prints is None or prints.empty:
        size = len(left)
        return np.full(size, np.nan), np.zeros(size, dtype=int)
    stamp = prints.index.values
    cum = np.concatenate([[0.0], np.cumsum(prints.to_numpy(dtype=float))])
    one = np.timedelta64(1, "s")
    lo = np.searchsorted(stamp, left.values + one, side="right")
    hi = np.searchsorted(stamp, right.values + one, side="right")
    return cum[hi] - cum[lo], hi - lo


def _atr(high, low, close, n=ATR_N):
    prev = close.shift()
    tr = np.maximum(high - low, np.maximum((high - prev).abs(), (low - prev).abs()))
    return tr.rolling(n).mean()


def _wick_fractions(open_, high, low, close):
    rng = (high - low).where(high > low)
    lower = (np.minimum(open_, close) - low) / rng
    upper = (high - np.maximum(open_, close)) / rng
    return lower, upper, rng


# ---------------------------------------------------------------------------
# Execution engine
# ---------------------------------------------------------------------------

def _execute(close, targets, funding, costs, missing_debit=MISSING_FUNDING_DEBIT, lag=0) -> Execution:
    """Bar-close fills. ``targets`` row t is the position held after the fill at close t."""
    marks = _finite(close).where(close > 0)
    wanted = _finite(targets.reindex_like(marks)).fillna(0)
    if lag:
        wanted = wanted.shift(lag, fill_value=0)
    tradable = marks.notna()
    # A leg with no observed mark cannot be traded: it keeps its previous position.
    weight = wanted.where(tradable).ffill().fillna(0)
    before = weight.shift(1, fill_value=0)
    traded = (weight - before).abs().where(tradable, 0)
    returns = _finite(marks.ffill().pct_change(fill_method=None)).fillna(0)
    raw = (before * returns).sum(axis=1)
    missing = 0
    cash = None
    if funding is not None:
        cash = _finite(funding.reindex(index=marks.index, columns=marks.columns))
        gap = cash.isna()
        missing = int((before.ne(0) & gap).to_numpy().sum())
        raw = raw - (before * cash.fillna(0)).sum(axis=1)
        raw = raw - before.abs().where(gap, 0).sum(axis=1) * missing_debit
    rate = pd.Series({key: float(value) for key, value in costs.items()}, dtype=float).reindex(traded.columns)
    if rate.isna().any() or (rate < 0).any():
        raise ShizuPlusError("every traded leg needs an explicit non-negative cost")
    cost = traded.mul(rate).sum(axis=1)
    return Execution(raw, cost, traded.gt(1e-10).sum(axis=1), weight, before, returns, cash, missing)


def _run_trades(close, atr, enter, *, hold=None, keep=None, eligible=None, k=STOP_K):
    """Position state machine with the never-tighten ATR stop. All inputs are causal rows.

    ``enter`` is +1/-1/0 per name per close. ``keep`` (optional) is a signed support score:
    the position exits when ``keep * side <= 0``. ``hold`` exits after that many bars.
    """
    px = close.to_numpy(dtype=float)
    av = atr.reindex_like(close).to_numpy(dtype=float)
    ev = enter.reindex_like(close).fillna(0).to_numpy(dtype=float)
    ok_entry = (
        eligible.reindex_like(close).fillna(0).to_numpy(dtype=float) > 0
        if eligible is not None else np.ones_like(px, dtype=bool)
    )
    support = keep.reindex_like(close).fillna(0).to_numpy(dtype=float) if keep is not None else None
    rows, cols = px.shape
    out = np.zeros((rows, cols))
    side = np.zeros(cols)
    size = np.zeros(cols)
    age = np.zeros(cols)
    best = np.zeros(cols)
    dist = np.zeros(cols)
    stop = np.zeros(cols)
    for t in range(rows):
        price, width = px[t], av[t]
        ok = np.isfinite(price) & np.isfinite(width) & (width > 0)
        held = (side != 0) & ok
        dist = np.where(held, np.maximum(dist, k * width), dist)
        best = np.where(held, np.where(side > 0, np.maximum(best, price), np.minimum(best, price)), best)
        candidate = best - side * dist
        stop = np.where(held, np.where(side > 0, np.maximum(stop, candidate), np.minimum(stop, candidate)), stop)
        age = np.where(held, age + 1, age)
        leave = held & ((price - stop) * side <= 0)
        if hold is not None:
            leave |= held & (age >= hold)
        if support is not None:
            leave |= held & (support[t] * side <= 0)
        side = np.where(leave, 0.0, side)
        want = (ev[t] != 0) & ok & ok_entry[t]
        same = want & (side == ev[t])
        age = np.where(same, 0, age)
        for i in np.flatnonzero(want & (side != ev[t])):
            side[i] = 0.0  # an opposite event closes the old position first
            first_stop = k * width[i]
            qty = min(NAME_CAP, RISK_PER_TRADE * price[i] / first_stop)
            if np.abs(side * size).sum() + qty > GROSS_CAP:
                continue  # fail closed: refuse the entry rather than breach the cap
            side[i], size[i], age[i] = ev[t, i], qty, 0.0
            best[i], dist[i], stop[i] = price[i], first_stop, price[i] - ev[t, i] * first_stop
        out[t] = side * size
    return pd.DataFrame(out, index=close.index, columns=close.columns)


# ---------------------------------------------------------------------------
# Signals. Each is a pure function of closed bars: row t uses data at or before t.
# ---------------------------------------------------------------------------

def sp01_wick_absorption(close, open, high, low, volume, eligible):
    prior_high = high.shift().rolling(BREAK_N).max()
    prior_low = low.shift().rolling(BREAK_N).min()
    inside = (close > prior_low) & (close < prior_high)
    absorbed_low = inside & (low < prior_low) & ~(high > prior_high)
    absorbed_high = inside & (high > prior_high) & ~(low < prior_low)
    lower, upper, rng = _wick_fractions(open, high, low, close)
    atr = _atr(high, low, close)
    wide = rng >= RANGE_X * atr.shift()
    observed = (volume > 0).astype(float).rolling(VOLUME_WINDOW).sum() >= VOLUME_OBSERVED
    volume_ok = ~observed | (volume >= volume.shift().rolling(VOLUME_WINDOW).median())
    confirmed = wide & volume_ok
    short = absorbed_low & (lower >= WICK_FRAC) & confirmed
    long = absorbed_high & (upper >= WICK_FRAC) & confirmed
    enter = long.astype(float) - short.astype(float)
    return _run_trades(close, atr, enter, hold=SP01_HOLD, eligible=eligible)


def sp02_efficiency_trend(close, high, low, eligible):
    vote = close * 0
    for n, theta in zip(ER_WINDOWS, ER_THRESHOLDS):
        path = close.diff().abs().rolling(n).sum()
        er = close.diff(n) / path.where(path > 0)
        vote = vote + (er >= theta).astype(float) - (er <= -theta).astype(float)
    atr = _atr(high, low, close)
    enter = np.sign(vote.where(vote.abs() >= ER_ENTER_VOTES, 0))
    return _run_trades(close, atr, enter, keep=vote, eligible=eligible)


def sp03_nr7_squeeze(close, high, low, eligible):
    rng = high - low
    prev = close.shift()
    tr = np.maximum(rng, np.maximum((high - prev).abs(), (low - prev).abs()))
    narrow = rng <= rng.rolling(NR_N).min()
    squeeze = tr.rolling(NR_N).mean() <= SQUEEZE_RATIO * tr.rolling(30).mean()
    setup = narrow & squeeze
    # The setup bar's levels are usable from the next bar for SETUP_WINDOW bars.
    level_high = high.where(setup).ffill(limit=SETUP_WINDOW - 1).shift()
    level_low = low.where(setup).ffill(limit=SETUP_WINDOW - 1).shift()
    atr = _atr(high, low, close)
    wide = rng >= RANGE_X * atr.shift()
    up = (close > level_high) & wide
    down = (close < level_low) & wide
    enter = up.astype(float) - down.astype(float)
    return _run_trades(close, atr, enter, hold=SP03_MAX_HOLD, eligible=eligible)


def sp05_funding_wick(close, open, high, low, funding_hl, eligible):
    smooth = funding_hl.rolling(FUNDING_SMOOTH, min_periods=FUNDING_SMOOTH).mean()
    base = smooth.shift().rolling(FUNDING_Z_WINDOW, min_periods=60)
    z = (smooth - base.mean()) / base.std().where(base.std() > 0)
    lower, upper, rng = _wick_fractions(open, high, low, close)
    atr = _atr(high, low, close)
    wide = rng >= RANGE_X * atr.shift()
    mid = (high + low) / 2
    bearish = (upper >= WICK_FRAC) & (close < mid) & wide
    bullish = (lower >= WICK_FRAC) & (close > mid) & wide
    recent_bear = bearish.astype(float).rolling(FUNDING_CONFIRM).max() > 0
    recent_bull = bullish.astype(float).rolling(FUNDING_CONFIRM).max() > 0
    short = (z >= FUNDING_Z) & recent_bear
    long = (z <= -FUNDING_Z) & recent_bull
    enter = long.astype(float) - short.astype(float)
    support = -np.sign(z.where(z.abs() > FUNDING_Z_EXIT, 0))
    return _run_trades(close, atr, enter, hold=SP05_HOLD, keep=support, eligible=eligible)


def sp06_xs_efficiency(close, eligible):
    path = close.diff().abs().rolling(XS_ER_N).sum()
    er = close.diff(XS_ER_N).abs() / path.where(path > 0)
    returns = close.pct_change(fill_method=None)
    ram = (close / close.shift(XS_MOM_N) - 1) / (returns.rolling(XS_MOM_N).std() * math.sqrt(XS_MOM_N))
    live = eligible.reindex_like(close).fillna(0) > 0
    beta = pd.DataFrame(0.0, index=close.index, columns=close.columns)
    if "BTC" in close:
        btc = returns["BTC"]
        beta = returns.rolling(BETA_N).cov(btc).div(btc.rolling(BETA_N).var().where(lambda v: v > 0), axis=0).shift()
    # A name without a measurable BTC beta cannot be hedged, so it cannot be traded: fail closed.
    score = (er * ram).where(live & beta.notna())
    rank = score.rank(axis=1, pct=True)
    count = score.notna().sum(axis=1)
    ranks, counts, betas = rank.to_numpy(), count.to_numpy(), beta.fillna(0).to_numpy()
    rows, cols = ranks.shape
    out = np.zeros((rows, cols))
    long = np.zeros(cols, dtype=bool)
    short = np.zeros(cols, dtype=bool)
    hedge = 0.0
    btc_at = list(close.columns).index("BTC") if "BTC" in close else None
    for t in range(rows):
        r = ranks[t]
        if counts[t] < XS_MIN_NAMES:
            long[:] = False
            short[:] = False
        else:
            valid = np.isfinite(r)
            long = valid & ((r >= XS_ENTER_HI) | (long & (r >= XS_EXIT_HI)))
            short = valid & ((r <= XS_ENTER_LO) | (short & (r <= XS_EXIT_LO)))
        w = XS_SLOT * (long.astype(float) - short.astype(float))
        if btc_at is not None and (long.any() or short.any()):
            target = float(np.clip(-(w * betas[t]).sum(), -0.5, 0.5))
            if abs(target - hedge) >= HEDGE_BAND:
                hedge = target
            w[btc_at] += hedge
        else:
            hedge = 0.0
        out[t] = w
    return pd.DataFrame(out, index=close.index, columns=close.columns)


def sp04_weekend_fade(close, ref, signal_px, vol30, eligible, phase):
    """Rows come in (entry, mid, exit) triples per weekend; only entry rows read prices."""
    move = np.log(signal_px / ref)
    live = phase.eq(0) & eligible.gt(0) & move.abs().ge(WEEKEND_THRESHOLD) & vol30.gt(0)
    direction = (-np.sign(move)).where(live, 0.0)
    raw = (direction / vol30.where(vol30 > 0)).where(live, 0.0)
    gross = raw.abs().sum(axis=1).replace(0, np.nan)
    entry = raw.div(gross, axis=0).fillna(0.0)
    hold = entry.shift(1, fill_value=0.0).where(phase.eq(1), 0.0)
    return entry.where(phase.eq(0), 0.0) + hold


# ---------------------------------------------------------------------------
# Real-data loading (sealed windows are dropped at the file boundary)
# ---------------------------------------------------------------------------

def _funding_panels(root: Path, coins, index: pd.DatetimeIndex, until: pd.Timestamp):
    """Daily funding per coin: Hyperliquid where observed, a Binance proxy elsewhere."""
    anywhere, hl_only = {}, {}
    source_days = {"hyperliquid": 0, "binance_proxy": 0}
    for coin in coins:
        hl_paths = (
            root / "funding" / f"hyperliquid_{coin}.parquet", root / "live_hl" / f"{coin}_funding.parquet",
            root / "hl" / "funding_recent" / f"{coin}.parquet", root / "live_estate" / f"{coin}_funding.parquet",
        )
        bn_paths = (
            root / "funding_early" / f"{coin}.parquet", root / "funding" / f"binance_{coin}USDT_2022.parquet",
            root / "funding" / f"binance_{coin}USDT.parquet", root / "funding_raw" / f"{coin}USDT.parquet",
        )
        hl = _daily_cash(_combine([_read(p, ("rate",), until) for p in hl_paths])["rate"], 20).reindex(index)
        bn = _daily_cash(_combine([_read(p, ("rate",), until) for p in bn_paths])["rate"], 2).reindex(index)
        hl_only[coin] = hl
        anywhere[coin] = hl.combine_first(bn)
        source_days["hyperliquid"] += int(hl.notna().sum())
        source_days["binance_proxy"] += int((hl.isna() & bn.notna()).sum())
    return pd.DataFrame(anywhere, index=index), pd.DataFrame(hl_only, index=index), source_days


def _cost_for(coin: str) -> float:
    return float(COST_MAJOR if coin in MAJORS else COST_ALT)


def _load_daily(root: Path, until: pd.Timestamp) -> DailyData | None:
    frames = {}
    for coin in (*CRYPTO_UNIVERSE, GOLD):
        data = _read_ohlcv(root / "hl" / "d1" / f"{coin}.parquet", until, DAY)
        if data["close"].notna().any():
            frames[coin] = data
    if len(frames) < 3 or "BTC" not in frames:
        return None
    first = min(f.index[0] for f in frames.values())
    last = max(f.index[-1] for f in frames.values())
    index = pd.date_range(first, last, freq="D")
    panel = {key: pd.DataFrame({c: f[key] for c, f in frames.items()}).reindex(index)
             for key in ("open", "high", "low", "close", "volume")}
    funding, funding_hl, source_days = _funding_panels(root, list(frames), index, until)
    return DailyData(
        panel["open"], panel["high"], panel["low"], panel["close"], panel["volume"], funding, funding_hl,
        {c: _cost_for(c) for c in frames},
        ["hl_d1", "funding", "funding_early", "funding_raw", "live_hl", "hl_funding_recent", "live_estate"],
        source_days,
    )


def _hourly_csv(path: Path, until: pd.Timestamp) -> pd.Series:
    data = _read(path, ("close",), until, HOUR)
    return data["close"].dropna()


def _usd_volume(frame: pd.DataFrame) -> pd.Series:
    usd = (frame["volume"] * frame["close"]).where(np.isfinite(frame["volume"] * frame["close"]))
    day = (frame.index - pd.Timedelta(nanoseconds=1)).normalize()
    return usd.groupby(day).sum(min_count=1)


def _load_instruments(root: Path, until: pd.Timestamp) -> tuple[dict[str, Instrument], dict]:
    """Hourly or 4h price histories for the weekend sleeve. Prices are indexed by close."""
    out: dict[str, Instrument] = {}
    info = {"xyz_sealed_bars_dropped": 0}

    def funding(*paths):
        return _combine([_read(p, ("rate",), until) for p in paths])["rate"].dropna()

    for coin in ("BTC", "ETH"):
        price = _hourly_csv(root / f"{coin}USDT_H1.csv", until)
        if len(price) > 24 * 14:
            prints = funding(root / "funding_early" / f"{coin}.parquet", root / "funding_raw" / f"{coin}USDT.parquet",
                             root / "funding" / f"binance_{coin}USDT.parquet")
            out[f"BIN:{coin}"] = Instrument(price, prints, None, float(COST_WEEKEND_MAJOR), "binance_h1")
    price = _hourly_csv(root / "PAXGUSDT_H1.csv", until)
    if len(price) > 24 * 14:
        out["BIN:PAXG"] = Instrument(price, funding(root / "funding_raw" / "PAXGUSDT.parquet"), None,
                                     float(COST_WEEKEND_ALT), "binance_h1")
    fresh_dir = root / "h1_fresh"
    for path in sorted(fresh_dir.glob("*.parquet")) if fresh_dir.is_dir() else ():
        coin = path.stem
        price = _read(path, ("close",), until, HOUR)["close"].dropna()
        if len(price) > 24 * 14:
            prints = funding(root / "funding" / f"binance_{coin}USDT.parquet", root / "funding_raw" / f"{coin}USDT.parquet")
            out[f"BIN:{coin}"] = Instrument(price, prints, None, float(COST_WEEKEND_ALT), "h1_fresh")
    tradfi_dir = root / "binance_tradfi"
    for path in sorted(tradfi_dir.glob("*USDT.parquet")) if tradfi_dir.is_dir() else ():
        name = path.stem.removesuffix("USDT")
        price = _read(path, ("close",), until, HOUR)["close"].dropna()
        if len(price) > 24 * 14:
            out[f"TRADFI:{name}"] = Instrument(price, funding(root / "funding_raw" / f"{name}USDT.parquet"), None,
                                               float(COST_WEEKEND_ALT), "binance_tradfi")
    xyz_dir = root / "hl" / "xyz" / "h4"
    for path in sorted(xyz_dir.glob("xyz_*.parquet")) if xyz_dir.is_dir() else ():
        name = path.stem.removeprefix("xyz_")
        raw = _read_ohlcv(path, until, pd.Timedelta(hours=4))
        kept = raw.loc[raw.index <= XYZ_SEALED_START]
        info["xyz_sealed_bars_dropped"] += int(len(raw) - len(kept))
        price = kept["close"].dropna()
        if len(price) > 6 * 14:
            prints = funding(root / "hl" / "xyz" / "funding" / f"xyz_{name}.parquet")
            prints = prints.loc[prints.index <= XYZ_SEALED_START]
            out[f"XYZ:{name}"] = Instrument(price, prints, _usd_volume(kept), float(COST_WEEKEND_XYZ), "hl_xyz_h4_dev")
    return out, info


# ---------------------------------------------------------------------------
# Weekend event tables (SP04)
# ---------------------------------------------------------------------------

def _weekend_tables(instruments: dict[str, Instrument], lag_hours: int):
    """Build the compact (entry, mid, exit) grid. ``lag_hours`` delays every fill by that much;
    the signal still reads the unshifted Sunday 20:00 and Saturday 00:00 prices."""
    columns = list(instruments)
    frames: dict[str, dict[str, pd.Series]] = {k: {} for k in
                                               ("close", "ref", "signal_px", "vol30", "eligible", "funding")}
    for name, ins in instruments.items():
        s = ins.price
        saturdays = pd.date_range(s.index[0].ceil("D"), s.index[-1], freq="D")
        saturdays = saturdays[saturdays.dayofweek == 5]
        if not len(saturdays):
            continue
        at = lambda hours: saturdays + pd.Timedelta(hours=hours)
        entry, mid, exit_ = at(WEEKEND_ENTRY_H + lag_hours), at(WEEKEND_MID_H + lag_hours), at(WEEKEND_EXIT_H + lag_hours)
        marks = s.index
        midnight = s.loc[(marks.hour == 0) & (marks.minute == 0)]
        vol = midnight.pct_change(fill_method=None).rolling(30, min_periods=20).std()
        vol30 = vol.reindex(saturdays, method="ffill")
        _, recent = _window_sums(ins.prints, saturdays - DAY, saturdays)
        _, around = _window_sums(ins.prints, saturdays - 2 * DAY, exit_ + 2 * DAY)
        covered = (recent > 0) if ins.prints is not None and len(ins.prints) else np.zeros(len(saturdays), bool)
        liquid = np.ones(len(saturdays), dtype=bool)
        if ins.usd_volume is not None:
            median = ins.usd_volume.rolling(30, min_periods=20).median()
            liquid = (median.reindex(saturdays - DAY).to_numpy() >= XYZ_MIN_USD_VOLUME)
        ok = pd.Series(covered & liquid & np.isfinite(vol30.to_numpy()), index=saturdays)
        sums_a, count_a = _window_sums(ins.prints, entry, mid)
        sums_b, count_b = _window_sums(ins.prints, mid, exit_)
        seen = around > 0
        rows = pd.DatetimeIndex(np.concatenate([entry.values, mid.values, exit_.values]))
        order = np.argsort(rows.values, kind="stable")
        px = np.concatenate([s.reindex(entry).to_numpy(), s.reindex(mid).to_numpy(), s.reindex(exit_).to_numpy()])
        cash = np.concatenate([np.full(len(entry), np.nan), np.where(seen, sums_a, np.nan), np.where(seen, sums_b, np.nan)])
        ref = s.reindex(saturdays).to_numpy()
        sig = s.reindex(at(WEEKEND_ENTRY_H)).to_numpy()
        triple = lambda a: np.concatenate([a, np.full(2 * len(a), np.nan)])
        for key, values in (("close", px), ("funding", cash), ("ref", triple(ref)), ("signal_px", triple(sig)),
                            ("vol30", triple(vol30.to_numpy())), ("eligible", triple(ok.to_numpy().astype(float)))):
            frames[key][name] = pd.Series(values[order], index=rows[order])
    union = sorted(set().union(*[set(s.index) for s in frames["close"].values()])) if frames["close"] else []
    index = pd.DatetimeIndex(union)
    table = {k: pd.DataFrame({c: v[c] for c in columns if c in v}, index=index).reindex(columns=columns)
             for k, v in frames.items()}
    # Each weekend contributes exactly three consecutive rows; label them 0, 1, 2.
    # Offset from the entry instant inside the week (Monday 00:00 is hour 0; Saturday 00:00 is hour 120).
    offset = ((index.dayofweek * 24 + index.hour) - (SATURDAY_HOUR + WEEKEND_ENTRY_H + lag_hours)) % 168
    code = pd.Series(np.select([offset == 0, offset == (WEEKEND_MID_H - WEEKEND_ENTRY_H),
                                offset == (WEEKEND_EXIT_H - WEEKEND_ENTRY_H)], [0.0, 1.0, 2.0], np.nan), index=index)
    table["phase"] = pd.DataFrame({c: code for c in columns}, index=index)
    return table


def _weekend_market(instruments: dict[str, Instrument], lag_hours: int) -> Market:
    t = _weekend_tables(instruments, lag_hours)
    costs = {name: ins.cost for name, ins in instruments.items()}
    inputs = {k: t[k] for k in ("ref", "signal_px", "vol30", "eligible", "phase")}
    return Market(t["close"], sp04_weekend_fade, inputs, t["funding"], costs,
                  missing_debit=MISSING_FUNDING_DEBIT * 4 / 24, min_names=1, control="sign")


# ---------------------------------------------------------------------------
# Deterministic CI fixture (no edge is planted; this is a harness benchmark, not evidence)
# ---------------------------------------------------------------------------

def _fixture() -> tuple[DailyData, dict[str, Instrument]]:
    rng = np.random.default_rng(3701)
    days, per_day = 1100, 24
    symbols = ["BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "ADA", "AVAX", "LINK", "DOT", "LTC", "BCH", "ATOM", "PAXG"]
    hours = days * per_day
    # Gentle regime drift (about +/-0.2% a day): a benchmark for the harness, with no edge planted.
    segment = np.repeat([.00010, -.00008, .00006, -.00007, .00009, -.00004, .00005, .00002], math.ceil(hours / 8))[:hours]
    vol_regime = np.repeat(rng.choice([.5, 1.0, 1.7], size=days // 20 + 1), 20 * per_day)[:hours]
    market = segment + rng.normal(0, .0045, hours) * vol_regime
    beta = np.linspace(.6, 1.2, len(symbols))
    steps = rng.normal(0, .0065, (hours, len(symbols))) * vol_regime[:, None] + market[:, None] * beta
    steps[:, -1] *= .35
    close = 100 * np.exp(np.cumsum(steps, axis=0))
    start = pd.Timestamp("2022-01-01")
    labels = pd.date_range(start, periods=hours, freq="h")
    closes = pd.DataFrame(close, index=labels + HOUR, columns=symbols)
    paths = close.reshape(days, per_day, len(symbols))
    previous = np.vstack([np.full((1, len(symbols)), 100.0), paths[:-1, -1, :]])
    jitter = 1 + np.abs(rng.normal(0, .0012, paths.shape))
    day_index = pd.date_range(start + DAY, periods=days, freq="D")
    daily = {
        "open": pd.DataFrame(previous, index=day_index, columns=symbols),
        "high": pd.DataFrame((paths * jitter).max(axis=1), index=day_index, columns=symbols),
        "low": pd.DataFrame((paths / jitter).min(axis=1), index=day_index, columns=symbols),
        "close": pd.DataFrame(paths[:, -1, :], index=day_index, columns=symbols),
    }
    for key in ("high",):
        daily[key] = np.maximum(daily[key], np.maximum(daily["open"], daily["close"]))
    daily["low"] = np.minimum(daily["low"], np.minimum(daily["open"], daily["close"]))
    volume = pd.DataFrame(rng.lognormal(10, .5, (days, len(symbols))), index=day_index, columns=symbols)
    drift = np.cumsum(rng.normal(0, 4e-6, (hours, len(symbols))), axis=0) * .02
    hourly_rate = 1.25e-5 + drift + rng.normal(0, 1.5e-5, (hours, len(symbols)))
    rate = pd.DataFrame(hourly_rate, index=labels + HOUR, columns=symbols)
    daily_rate = rate.groupby((rate.index - pd.Timedelta(nanoseconds=1)).normalize() + DAY).sum().reindex(day_index)
    costs = {c: _cost_for(c) for c in symbols}
    data = DailyData(daily["open"], daily["high"], daily["low"], daily["close"], volume, daily_rate, daily_rate.copy(),
                     costs, ["deterministic_fixture"], {"hyperliquid": int(daily_rate.size), "binance_proxy": 0})
    instruments = {}
    for coin in symbols[:8]:
        price = closes[coin]
        instruments[f"BIN:{coin}"] = Instrument(price, rate[coin], None, float(COST_WEEKEND_ALT), "deterministic_fixture")
    return data, instruments


# ---------------------------------------------------------------------------
# Sleeve assembly
# ---------------------------------------------------------------------------

def _daily_sleeves(d: DailyData) -> list[Sleeve]:
    price_ok = d.close.notna() & d.funding.notna()
    hl_ok = d.close.notna() & d.funding_hl.notna()
    base = {"open": d.open, "high": d.high, "low": d.low, "volume": d.volume}
    e = price_ok.astype(float)
    sp01 = Market(d.close, sp01_wick_absorption, {**base, "eligible": e}, d.funding, d.costs, warmup=BREAK_N + ATR_N + 5, min_names=3)
    sp02 = Market(d.close, sp02_efficiency_trend, {"high": d.high, "low": d.low, "eligible": e}, d.funding, d.costs,
                  warmup=ER_WINDOWS[-1] + ATR_N, min_names=3)
    sp03 = Market(d.close, sp03_nr7_squeeze, {"high": d.high, "low": d.low, "eligible": e}, d.funding, d.costs,
                  warmup=30 + ATR_N, min_names=3)
    sp05 = Market(d.close, sp05_funding_wick, {"open": d.open, "high": d.high, "low": d.low, "funding_hl": d.funding_hl,
                                               "eligible": hl_ok.astype(float)}, d.funding, d.costs,
                  warmup=FUNDING_Z_WINDOW + FUNDING_SMOOTH, min_names=3)
    xs_cols = [c for c in d.close if c != GOLD]
    sp06 = Market(d.close[xs_cols], sp06_xs_efficiency, {"eligible": e[xs_cols]}, d.funding[xs_cols],
                  {c: d.costs[c] for c in xs_cols}, warmup=XS_MOM_N + BETA_N, min_names=XS_MIN_NAMES)
    ds = d.datasets
    return [
        Sleeve(sp01, ds, "Shizu wick-absorption continuation with asymmetric-wick, range and volume confirmation; 5-bar hold."),
        Sleeve(sp02, ds, "Holds directional risk only while 2 of 3 Kaufman efficiency horizons agree; chop is skipped."),
        Sleeve(sp03, ds, "Narrow-range-7 plus volatility squeeze, closing breakout, 4 ATR never-tighten trail."),
        None,
        Sleeve(sp05, ["hl_d1", "funding", "live_hl"], "Short crowded-long funding only after an upper-wick exhaustion bar (mirror for longs)."),
        Sleeve(sp06, ds, "Long top / short bottom quartile of efficiency-times-momentum with a turnover deadband and a BTC beta hedge."),
    ]


def _venue_group(name: str) -> str:
    if name in ("BIN:BTC", "BIN:ETH"):
        return "crypto_majors"
    if name == "BIN:PAXG":
        return "gold_token"
    return {"BIN": "crypto_alts", "TRADFI": "tradfi_perps", "XYZ": "xyz_builder_dev_window"}[name.split(":")[0]]


def _venue_breakdown(instruments: dict[str, Instrument]) -> dict:
    """Descriptive split of the pooled weekend sleeve. It is NOT a selected variant and is not
    used by any verdict: the pooled sleeve was specified before any result was seen."""
    groups: dict[str, dict[str, Instrument]] = {}
    for name, ins in instruments.items():
        groups.setdefault(_venue_group(name), {})[name] = ins
    rows = {}
    for group, members in sorted(groups.items()):
        market = _weekend_market(members, 0)
        target = market.signal(market.close, **market.inputs).reindex_like(market.close)
        run = _execute(market.close, target, market.funding, market.costs, market.missing_debit)
        start = _eval_start(market)
        week = pd.Series(run.raw.loc[start:].to_numpy(), index=run.raw.loc[start:].index)
        key = (week.index - pd.Timedelta(hours=WEEKEND_ENTRY_H)).normalize()  # the weekend's Saturday
        gross = week.groupby(key).sum()
        net = (run.raw - run.cost).loc[start:].groupby(key).sum()
        traded = gross[(target.loc[start:] != 0).any(axis=1).groupby(key).any().reindex(gross.index).fillna(False)]
        count = len(traded)
        rows[group] = {
            "instruments": len(members), "weekends_traded": count, "fills": int(run.fills.loc[start:].sum()),
            "gross_mean_per_weekend_pct": _rounded(_dec(traded.mean()) * 100) if count else None,
            "net_mean_per_weekend_pct": _rounded(_dec(net.loc[traded.index].mean()) * 100) if count else None,
            "gross_t_stat": _rounded(traded.mean() / traded.std() * math.sqrt(count)) if count > 2 and traded.std() > 0 else None,
            "cost_total_capital_units": _rounded(_dec(run.cost.loc[start:].sum()), "0.0001"),
        }
    return {"descriptive_post_hoc": True, "used_in_verdict": False,
            "note": "The mechanism needs a closed external session (stocks, commodities). Crypto has none.",
            "groups": rows}


ETF_COST = Decimal("0.00065")  # 4.5 bp commission-equivalent plus 2 bp spread, per side


def _etf_replication(root: Path, until: pd.Timestamp) -> dict | None:
    """SP02 and SP03 rules, unchanged, on liquid ETFs. Descriptive: ETFs are not on the trading venue."""
    folder = root / "etf"
    if not folder.is_dir():
        return None
    frames = {}
    for path in sorted(folder.glob("*_D1.csv")):
        name = path.stem.removesuffix("_D1")
        if name == "IRX":
            continue  # a rate index, not a tradable fund
        data = _read_ohlcv(path, until, DAY)
        if data["close"].notna().sum() > 500:
            frames[name] = data
    if len(frames) < 5:
        return None
    index = pd.date_range(min(f.index[0] for f in frames.values()), max(f.index[-1] for f in frames.values()), freq="D")
    panel = {k: pd.DataFrame({n: f[k] for n, f in frames.items()}).reindex(index) for k in ("high", "low", "close")}
    # ETFs trade on exchange sessions: keep session bars only and let the engine see gaps as missing marks.
    close = panel["close"].dropna(how="all")
    high, low = panel["high"].reindex(close.index), panel["low"].reindex(close.index)
    eligible = close.notna().astype(float)
    costs = {n: float(ETF_COST) for n in close}
    out = {"universe": len(close.columns), "first_bar_utc": _iso(close.index[0]), "last_bar_utc": _iso(close.index[-1]),
           "per_side_cost_bps": str((ETF_COST * BPS).quantize(Decimal("0.1"))), "descriptive": True, "used_in_verdict": False}
    for label, signal in (("sp02_efficiency_trend", sp02_efficiency_trend), ("sp03_nr7_squeeze", sp03_nr7_squeeze)):
        target = signal(close, high, low, eligible).reindex_like(close)
        run = _execute(close, target, None, costs)
        start = close.index[0] + pd.Timedelta(days=60)
        end = (until - pd.Timedelta(nanoseconds=1)).normalize()
        net = _calendar(_daily((run.raw - run.cost).loc[start:]), end)
        two = _calendar(_daily((run.raw - 2 * run.cost).loc[start:]), end)
        lag = _execute(close, target, None, costs, lag=1)
        late = _calendar(_daily((lag.raw - lag.cost).loc[start:]), end)
        ins, oos = _split(net.index)
        out[label] = {
            "full_sharpe": _rounded(_sharpe(net)), "is_sharpe": _rounded(_sharpe(net.loc[ins])),
            "oos_sharpe": _rounded(_sharpe(net.loc[oos])), "cost_stress_2x_sharpe": _rounded(_sharpe(two)),
            "lag_1d_sharpe": _rounded(_sharpe(late)), "trade_count": int(run.fills.loc[start:].sum()),
            "years": _rounded(len(net) / 365.25, "0.1"),
        }
    return out


def _build_sleeves(daily: DailyData, instruments: dict[str, Instrument], datasets: list[str]) -> list[Sleeve]:
    sleeves = _daily_sleeves(daily)
    base = _weekend_market(instruments, 0)
    base.variants = {"lag_4h": _weekend_market(instruments, 4), "lag_1d": _weekend_market(instruments, 24)}
    sleeves[3] = Sleeve(base, datasets, "Fade the Saturday-to-Sunday 20:00 move of at least 1% until Monday 04:00; doubled weekend slippage.",
                        details={"by_venue_group": _venue_breakdown(instruments)}, lag_gate="lag_4h")
    return sleeves


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------

def _digest(data) -> str:
    raw = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return sha256(raw).hexdigest()


def _frame_digest(frame: pd.DataFrame) -> str:
    array = frame.to_numpy(dtype="<f8", copy=True)
    array[array == 0] = 0.0
    digest = sha256(frame.index.asi8.astype("<i8").tobytes())
    digest.update(json.dumps(list(map(str, frame.columns))).encode())
    digest.update(array.tobytes())
    return digest.hexdigest()


def _shuffle_suffix(frame: pd.DataFrame, cut: int, seed: int) -> pd.DataFrame:
    if frame.empty:
        return frame
    out = frame.copy().astype(float)
    values = out.iloc[cut:].to_numpy(copy=True)
    rng = np.random.default_rng(seed)
    for col in range(values.shape[1]):
        finite = np.flatnonzero(np.isfinite(values[:, col]))
        values[finite, col] = rng.permutation(values[finite, col])
        if len(finite) and np.ptp(values[finite, col]) == 0:
            values[finite, col] *= 1.37  # perturb constant inputs too
    out.iloc[cut:] = values
    return out


def _prove(market: Market, target: pd.DataFrame) -> dict:
    """Changing the future must not move any target before it. A leaky decision must be caught."""
    cut = len(target) * 2 // 3
    base = _frame_digest(target.iloc[:cut])
    changed_close = _shuffle_suffix(market.close, cut, 3717)
    changed = {k: _shuffle_suffix(v, cut, 3718 + j) for j, (k, v) in enumerate(market.inputs.items())}
    after = market.signal(changed_close, **changed).reindex_like(target)
    shuffled = _frame_digest(after.iloc[:cut])
    leaky_before = _frame_digest(market.close.shift(-1).iloc[:cut])
    leaky_after = _frame_digest(changed_close.shift(-1).iloc[:cut])
    return {
        "prefix_rows": cut, "prefix_sha256": base, "shuffled_prefix_sha256": shuffled,
        "passed": base == shuffled, "negative_control_detected": leaky_before != leaky_after,
        "negative_control_prefix_sha256": leaky_before, "negative_control_shuffled_prefix_sha256": leaky_after,
    }


def _sharpe(series: pd.Series):
    values = series.dropna()
    risk = values.std()
    if len(values) < 2 or not math.isfinite(risk) or risk <= 0:
        return None
    return float(values.mean() / risk * math.sqrt(365))


def _dec(value) -> Decimal:
    return Decimal(str(value))


def _rounded(value, places="0.000001"):
    if value is None:
        return None
    try:
        number = _dec(value)
    except Exception:
        return None
    return float(number.quantize(Decimal(places))) if number.is_finite() else None


def _iso(stamp):
    return None if stamp is None or pd.isna(stamp) else pd.Timestamp(stamp).isoformat(timespec="seconds") + "Z"


def _path_stats(series: pd.Series) -> dict:
    with localcontext() as ctx:
        ctx.prec = 38
        equity = peak = ONE
        worst = loss = gain = ZERO
        wins = 0
        for value in series:
            change = _dec(value)
            equity = max(ZERO, equity * (ONE + change))
            peak = max(peak, equity)
            worst = max(worst, ONE - equity / peak)
            gain += max(ZERO, change)
            loss -= min(ZERO, change)
            wins += change > 0
        elapsed = max((series.index[-1] - series.index[0]).days + 1, 1)
        annual = equity ** (Decimal(365) / elapsed) - ONE
        return {
            "cagr_pct": _rounded(annual * 100), "max_dd_pct": _rounded(worst * 100),
            "calmar": _rounded(annual / worst) if worst else None,
            "win_rate_pct": _rounded(Decimal(wins) * 100 / len(series)),
            "profit_factor": _rounded(gain / loss) if loss else None,
        }


def _split(index: pd.DatetimeIndex):
    split = int(len(index) * 0.60)
    if split == 0:
        return index[:0], index[:0]
    cutoff = index[split - 1] + PURGE_DAYS * DAY
    return index[:split], index[index > cutoff]


def _daily(series: pd.Series) -> pd.Series:
    if series.empty:
        return pd.Series(index=pd.DatetimeIndex([]), dtype=float)
    date = (series.index - pd.Timedelta(nanoseconds=1)).normalize()
    return (1 + series).groupby(date).prod() - 1


def _calendar(returns: pd.Series, end: pd.Timestamp, start: pd.Timestamp | None = None) -> pd.Series:
    if returns.empty:
        return returns
    first = returns.index[0] if start is None else max(returns.index[0], start.normalize())
    dates = pd.date_range(first, min(returns.index[-1], end), freq="D")
    return returns.reindex(dates, fill_value=0.0)


METRIC_KEYS = (
    "full_sharpe", "is_sharpe", "oos_sharpe", "sortino", "cagr_pct", "max_dd_pct", "calmar",
    "win_rate_pct", "profit_factor", "corr_to_btc", "dsr", "psr",
)


def _metrics(net: pd.Series, btc: pd.Series) -> dict:
    if len(net) < 2:
        return dict.fromkeys(METRIC_KEYS)
    ins, oos = _split(net.index)
    full = _sharpe(net)
    downside = float(np.sqrt(net.clip(upper=0).pow(2).mean()))
    joint = pd.concat([net, btc], axis=1, join="inner").dropna()
    corr = joint.iloc[:, 0].corr(joint.iloc[:, 1]) if len(joint) > 2 and joint.std().gt(0).all() else None
    return {
        "full_sharpe": _rounded(full), "is_sharpe": _rounded(_sharpe(net.loc[ins])),
        "oos_sharpe": _rounded(_sharpe(net.loc[oos])),
        "sortino": _rounded(net.mean() * math.sqrt(365) / downside) if downside > 0 else None,
        **_path_stats(net), "corr_to_btc": _rounded(corr),
        "dsr": _rounded(deflated_sharpe(net, DSR_TRIALS, FIRM_VAR_SR)) if full is not None else None,
        "psr": _rounded(probabilistic_sharpe(net)) if full is not None else None,
        "development_days": len(ins), "oos_days": len(oos), "purge_days": PURGE_DAYS,
        "is_end_utc": _iso(ins[-1]) if len(ins) else None, "oos_start_utc": _iso(oos[0]) if len(oos) else None,
    }


def _control(execution: Execution, market: Market, start: pd.Timestamp) -> dict:
    """Same positions, wrong timing (D1: circular time shift; SP04: random direction)."""
    w = execution.weight.loc[start:].to_numpy()
    returns = execution.returns.loc[start:].to_numpy()
    cash = execution.funding.loc[start:].fillna(0).to_numpy() if execution.funding is not None else 0.0
    rate = np.array([market.costs[c] for c in execution.weight.columns])
    rows = len(w)
    if rows < 20:
        return {"mean_sharpe": None, "p95_sharpe": None, "runs": 0}
    values = []
    for run in range(CONTROL_RUNS):
        if market.control == "sign":
            rng = np.random.default_rng(3730 + run)
            signs = rng.choice([-1.0, 1.0], size=(rows // 3 + 1, w.shape[1])).repeat(3, axis=0)[:rows]
            shifted = w * signs
        else:
            shifted = np.roll(w, int(rows * (0.04 + 0.92 * run / (CONTROL_RUNS - 1))), axis=0)
        held = np.vstack([np.zeros((1, shifted.shape[1])), shifted[:-1]])
        pnl = (held * (returns - cash)).sum(axis=1) - (np.abs(shifted - held) * rate).sum(axis=1)
        series = pd.Series(pnl)
        sr = series.mean() / series.std() * math.sqrt(365) if series.std() > 0 else 0.0
        values.append(sr)
    return {"mean_sharpe": _rounded(np.mean(values)), "p95_sharpe": _rounded(np.percentile(values, 95)), "runs": CONTROL_RUNS}


def _suite_pbo(panel: pd.DataFrame):
    days, count = panel.shape
    if days < 120 or count < 2:
        return None
    blocks = np.array_split(np.arange(days), 8)
    data = panel.to_numpy()
    below = total = 0

    def score(values):
        risk = values.std(axis=0, ddof=1)
        return np.divide(values.mean(axis=0), risk, out=np.zeros(count), where=risk > 0)

    for left in combinations(range(8), 4):
        right = [i for i in range(8) if i not in left]
        first = score(data[np.concatenate([blocks[i] for i in left])])
        last = score(data[np.concatenate([blocks[i] for i in right])])
        winner = int(first.argmax())
        rank = np.count_nonzero(last < last[winner]) + (np.count_nonzero(last == last[winner]) - 1) / 2
        below += (rank + 1) / (count + 1) <= .5
        total += 1
    return {"probability": float(below / total), "combinations": total, "time_blocks": 8,
            "common_days": days, "eligible_configurations": count}


def _verdict(m: dict, enough: bool, fills: int, gap_share: float, proof_ok: bool, control_p95, stress: dict):
    """Honest ladder. Every FAIL carries its reason; nothing is tuned to keep a sleeve alive."""
    if not enough:
        return "INSUFFICIENT_REAL_BARS", ["fewer eligible days than the minimum evidence bar"]
    full, oos, ins = m["full_sharpe"], m["oos_sharpe"], m["is_sharpe"]
    if not proof_ok:
        return "FAIL_NEGATIVE_OR_COST_DRAG", ["causality proof failed or its negative control was not detected"]
    if not fills or full is None or oos is None or min(full, oos) <= 0:
        return "FAIL_NEGATIVE_OR_COST_DRAG", [f"full Sharpe {full} / out-of-sample Sharpe {oos} not both positive after full costs"]
    reasons = [f"{name} Sharpe {value}" for name, value in stress.items() if value is None or value <= 0]
    if reasons:
        return "FAIL_STRESS_FRAGILE", reasons
    beats = control_p95 is None or full > control_p95
    notes = []
    if not beats:
        notes.append("does not beat the 95th percentile of its own timing control")
    if gap_share > 0.01:
        notes.append("more than 1% of held leg-bars had unobserved funding")
    if ins is None or ins <= 0:
        notes.append("development Sharpe not positive")
    if notes:
        return "BORDERLINE_SHADOW", notes
    if (fills >= 100 and oos >= .5 and ins >= .75 and (m["dsr"] or 0) >= .90
            and (m["profit_factor"] or 0) > 1.2):
        return "PASS_STRONG_ALPHA", ["passes every gate including DSR against the firm trial count"]
    if oos >= .5:
        return "PROMISING_POSITIVE_OOS", [f"DSR {m['dsr']} below 0.90 or trade/profit-factor gate not met; forward paper only"]
    return "BORDERLINE_SHADOW", [f"out-of-sample Sharpe {oos} below 0.5"]


def _eval_start(market: Market) -> pd.Timestamp:
    eligible = market.inputs.get("eligible")
    if eligible is None or eligible.empty:
        return market.close.index[0]
    live = eligible.gt(0).sum(axis=1) >= market.min_names
    hits = np.flatnonzero(live.to_numpy())
    if not len(hits):
        return market.close.index[-1] + DAY
    return market.close.index[min(hits[0] + market.warmup, len(market.close) - 1)]


def _zero_before(frame: pd.DataFrame, start: pd.Timestamp) -> pd.DataFrame:
    out = frame.copy()
    out.loc[out.index < start, :] = 0.0
    return out


def _runs(market: Market, target: pd.DataFrame, start: pd.Timestamp) -> dict[str, Execution]:
    """Base run plus the lag stress. Nothing is held before ``start`` so every evaluated position
    pays its own entry cost."""
    target = _zero_before(target, start)
    runs = {"base": _execute(market.close, target, market.funding, market.costs, market.missing_debit)}
    if market.variants:
        for name, variant in market.variants.items():
            aim = variant.signal(variant.close, **variant.inputs).reindex_like(variant.close)
            aim = _zero_before(aim, start)
            runs[name] = _execute(variant.close, aim, variant.funding, variant.costs, variant.missing_debit)
    else:
        runs["lag_1d"] = _execute(market.close, target, market.funding, market.costs, market.missing_debit, lag=1)
    return runs


def _entries(execution: Execution) -> int:
    w, b = execution.weight, execution.before
    new = (w.ne(0) & (b.eq(0) | (np.sign(w) != np.sign(b)))).to_numpy()
    return int(new.sum())


def _summarize(sleeve: Sleeve, meta, origin: str, btc: pd.Series, end: pd.Timestamp):
    ident, name, category = meta
    market = sleeve.market
    target = market.signal(market.close, **market.inputs).reindex_like(market.close)
    proof = _prove(market, target)
    start = _eval_start(market)
    runs = _runs(market, target, start)
    base = runs["base"]

    def series(execution: Execution, factor: int = 1):
        raw = execution.raw - factor * execution.cost
        return _calendar(_daily(raw.loc[start:]), end)

    net = series(base)
    streams = {"base": net, "stress_2x": series(base, 2)}
    for key, execution in runs.items():
        if key != "base":
            streams[key] = series(execution)
            streams[f"{key}_2x"] = series(execution, 2)
    metrics = _metrics(net, btc)
    enough = len(net) >= MIN_DAYS and metrics["oos_days"] >= MIN_OOS_DAYS
    fills = int(base.fills.loc[start:].sum())
    held_bars = int(base.before.loc[start:].ne(0).to_numpy().sum())
    gap_share = base.funded_missing / held_bars if held_bars else 0.0
    control = _control(base, market, start) if len(net) else {"mean_sharpe": None, "p95_sharpe": None, "runs": 0}
    sharpes = {k: _rounded(_sharpe(v)) for k, v in streams.items()}
    gate = sleeve.lag_gate
    stress = {"2x cost": sharpes["stress_2x"], f"{gate}": sharpes.get(gate)}
    verdict, reasons = _verdict(metrics, enough, fills, gap_share, proof["passed"] and proof["negative_control_detected"],
                                control["p95_sharpe"], stress)
    index = market.close.loc[start:].dropna(how="all").index
    held = base.weight.loc[start:]
    turnover = ZERO
    fees = ZERO
    for column, amount in (base.weight.diff().abs().fillna(base.weight.abs()).loc[start:]).sum().items():
        units = _dec(amount)
        turnover += units
        fees += units * _dec(market.costs[column])
    daily_rows = [[d.date().isoformat(), _rounded(_dec(r) * BPS)] for d, r in net.items()]
    row = {
        "strategy_id": ident, "human_name": name, "category": category, "data_provenance": origin,
        "datasets_used": sleeve.datasets,
        "symbols_count": int(market.close.loc[start:].notna().any().sum()),
        "bar_count": int(market.close.loc[start:].count().sum()),
        "start_utc": _iso(index[0]) if len(index) else None, "end_utc": _iso(index[-1]) if len(index) else None,
        **metrics,
        "cost_stress_2x_sharpe": sharpes["stress_2x"], "lag_1d_sharpe": sharpes.get("lag_1d"),
        "stress_2x_lag_1d_sharpe": sharpes.get("lag_1d_2x"), "lag_gate_basis": gate,
        "trade_count": fills, "entries": _entries(base) if len(held) else 0,
        "verdict": verdict, "verdict_reasons": reasons, "pbo": None,
        "control": {"kind": "random_direction_per_weekend" if market.control == "sign" else "positions_circularly_shifted",
                    "mean_sharpe": control["mean_sharpe"], "p95_sharpe": control["p95_sharpe"], "runs": control["runs"],
                    "beats_p95": (control["p95_sharpe"] is not None and metrics["full_sharpe"] is not None
                                  and metrics["full_sharpe"] > control["p95_sharpe"])},
        "plain_english_summary": sleeve.description,
        "costs": {
            "per_side_bps": sorted({str((_dec(c) * BPS).quantize(Decimal("0.1"))) for c in market.costs.values()}),
            "turnover_capital_units": str(turnover.quantize(Decimal("0.00000001"))),
            "execution_cost_capital_units": str(fees.quantize(Decimal("0.00000001"))),
            "missing_funding_leg_bars": base.funded_missing, "missing_funding_share": _rounded(gap_share, "0.000001"),
        },
        "observations": sleeve.details,
        "daily_returns_compact": daily_rows,
    }
    for key in ("lag_4h",):
        if key in sharpes:
            row["lag_4h_sharpe"] = sharpes[key]
    return row, streams, proof, base.fills.loc[start:]


# ---------------------------------------------------------------------------
# Combined portfolio
# ---------------------------------------------------------------------------

def _walk_forward(streams: dict[str, dict[str, pd.Series]], fills: dict[str, pd.Series], end: pd.Timestamp):
    """Monthly re-selection on data that ended PURGE_DAYS before each month."""
    names = list(streams)
    frames = {k: pd.concat({n: streams[n][k] for n in names if k in streams[n]}, axis=1).sort_index()
              for k in set().union(*[set(s) for s in streams.values()])}
    base = frames["base"]
    cal = pd.date_range(base.index.min(), min(end, base.index.max()), freq="D")
    base = base.reindex(cal)
    weights = pd.DataFrame(0.0, index=cal, columns=names)
    log = []
    month_starts = cal[cal.is_month_start]
    first = None
    for i, month in enumerate(month_starts):
        stop = month_starts[i + 1] if i + 1 < len(month_starts) else cal[-1] + pd.Timedelta(days=1)
        train = base.loc[: month - (PURGE_DAYS + 1) * DAY]
        enough = [n for n in names if train[n].count() >= WF_MIN_HISTORY]
        if not enough:
            continue
        first = month if first is None else first
        chosen = [n for n in enough if (_sharpe(train[n]) or 0) > 0]
        if chosen:
            weights.loc[month:stop - DAY, chosen] = 1 / len(chosen)
        log.append({"month": month.strftime("%Y-%m"), "selected": [n.split("_")[0] for n in chosen]})
    if first is None:
        return None
    span = cal[cal >= first]
    out = {}
    for key, frame in frames.items():
        frame = frame.reindex(cal).fillna(0)
        out[key] = (weights.loc[span] * frame.loc[span].reindex(columns=names).fillna(0)).sum(axis=1)
    available = base.loc[span].notna()
    equal = base.loc[span].fillna(0).sum(axis=1) / available.sum(axis=1).replace(0, np.nan)
    daily_fills = pd.concat({n: fills[n].groupby((fills[n].index - pd.Timedelta(nanoseconds=1)).normalize()).sum()
                             for n in names}, axis=1).reindex(span).fillna(0)
    total_fills = int((daily_fills * (weights.loc[span] > 0)).sum().sum())
    return out, equal.fillna(0), total_fills, log


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------

DATA_MARKERS = (
    ("hl", "d1"), ("live_hl",), ("funding",), ("xyz",), ("binance_tradfi",), ("live_paxg",), ("etf",),
    ("h1_fresh",),
)


def _has_real_data(root: Path) -> bool:
    return any(
        (root.joinpath(*parts).is_dir() and next(root.joinpath(*parts).rglob("*.parquet"), None) is not None)
        or (root.joinpath(*parts).is_dir() and next(root.joinpath(*parts).rglob("*.csv"), None) is not None)
        for parts in DATA_MARKERS
    )


def _clean(value):
    if isinstance(value, dict):
        return {str(k): _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    if isinstance(value, (np.floating, float)):
        return float(value) if math.isfinite(value) else None
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.bool_,)):
        return bool(value)
    return value


def _insufficient_row(meta, origin, sleeve_text: str) -> dict:
    ident, name, category = meta
    row = dict.fromkeys(METRIC_KEYS)
    row.update({
        "strategy_id": ident, "human_name": name, "category": category, "data_provenance": origin, "datasets_used": [],
        "symbols_count": 0, "bar_count": 0, "start_utc": None, "end_utc": None, "trade_count": 0, "entries": 0,
        "cost_stress_2x_sharpe": None, "lag_1d_sharpe": None, "stress_2x_lag_1d_sharpe": None, "lag_gate_basis": "lag_1d",
        "verdict": "INSUFFICIENT_REAL_BARS", "verdict_reasons": ["required local data not present"], "pbo": None,
        "control": {"kind": "none", "mean_sharpe": None, "p95_sharpe": None, "runs": 0, "beats_p95": False},
        "plain_english_summary": sleeve_text, "costs": {"per_side_bps": [], "turnover_capital_units": "0",
                                                         "execution_cost_capital_units": "0",
                                                         "missing_funding_leg_bars": 0, "missing_funding_share": 0.0},
        "observations": {}, "daily_returns_compact": [],
    })
    return row


def build_shizu_plus_alpha_snapshot(data_dir: Path | None = None, now_ms: int | None = None) -> dict:
    """Deterministic, JSON-compatible, offline evaluation of the six Shizu-Plus sleeves."""
    root = Path(data_dir) if data_dir is not None else Path(__file__).resolve().parents[1] / "data"
    now = pd.Timestamp(now_ms, unit="ms") if now_ms is not None else pd.Timestamp.now(tz="UTC").tz_convert(None)
    real = _has_real_data(root)
    origin = LOCAL if real else FIXTURE
    until = min(now, SEALED_START) if real else pd.Timestamp.max.normalize()
    end = (until - pd.Timedelta(nanoseconds=1)).normalize() if real else pd.Timestamp.max.normalize()
    info: dict = {}
    if real:
        daily = _load_daily(root, until)
        instruments, info = _load_instruments(root, until)
        if daily is None:
            sleeves, btc_close = None, pd.Series(dtype=float)
        else:
            sleeves = _build_sleeves(daily, instruments, ["binance_h1", "h1_fresh", "binance_tradfi", "hl_xyz_h4_dev", "funding_raw"]) \
                if instruments else _daily_sleeves(daily)
            btc_close = daily.close["BTC"]
            if not instruments:
                sleeves[3] = None
    else:
        daily, instruments = _fixture()
        sleeves = _build_sleeves(daily, instruments, ["deterministic_fixture"])
        btc_close = daily.close["BTC"]
        info = {"xyz_sealed_bars_dropped": 0}
    btc = _daily(btc_close.pct_change(fill_method=None).dropna()) if len(btc_close) else pd.Series(dtype=float)
    if real and len(btc):
        end = min(end, btc.index[-1])
    rows, streams, fills, proofs = [], {}, {}, {}
    for position, meta in enumerate(STRATEGIES):
        sleeve = sleeves[position] if sleeves is not None else None
        if sleeve is None or sleeve.market.close.empty:
            rows.append(_insufficient_row(meta, origin, "Required input files are not present locally."))
            continue
        row, stream, proof, fill = _summarize(sleeve, meta, origin, btc, end)
        rows.append(row)
        proofs[row["strategy_id"]] = proof
        if row["verdict"] != "INSUFFICIENT_REAL_BARS" and row["full_sharpe"] is not None:
            streams[row["strategy_id"]], fills[row["strategy_id"]] = stream, fill
    pbo = None
    if streams:
        aligned = pd.concat({n: s["base"] for n, s in streams.items()}, axis=1, join="inner").dropna()
        pbo = _suite_pbo(aligned)
        if pbo is None and len(streams) > 2:
            majority = pd.concat({n: s["base"] for n, s in streams.items() if n != STRATEGIES[3][0]}, axis=1, join="inner").dropna()
            pbo = _suite_pbo(majority)
            if pbo:
                pbo["scope"] = "daily sleeves only (the weekend sleeve's window is shorter)"
    for row in rows:
        row["pbo"] = _rounded(pbo["probability"]) if pbo and row["strategy_id"] in streams else None
    combined = _combined(streams, fills, btc, end, pbo)
    all_proofs = list(proofs.values())
    scored = [r for r in rows if r["strategy_id"] in streams]
    by_oos = [r for r in scored if r["oos_sharpe"] is not None]
    by_corr = [r for r in scored if r["corr_to_btc"] is not None]
    correlation, correlation_days = None, 0
    if len(streams) > 1:
        joined = pd.concat({n.split("_")[0]: s["base"] for n, s in streams.items()}, axis=1, join="inner")
        matrix = joined.corr()
        correlation = {a: {b: _rounded(matrix.loc[a, b]) for b in matrix} for a in matrix}
        correlation_days = len(joined)
    etf = _etf_replication(root, until) if real else None
    coverage = {
        "daily_universe": list(daily.close.columns) if daily is not None else [],
        "daily_first_bar_utc": _iso(daily.close.index[0]) if daily is not None else None,
        "daily_last_bar_utc": _iso(daily.close.index[-1]) if daily is not None else None,
        "funding_days_by_source": dict(daily.funding_source_days) if daily is not None else {},
        "weekend_instruments": {g: sum(_venue_group(n) == g for n in instruments)
                                for g in sorted({_venue_group(n) for n in instruments})} if instruments else {},
        "datasets_not_used": {
            "live_paxg": "starts 2026-10-22, entirely after the 2026-09-01 sealed cutoff",
            "etf": "session-bar funds are not on the trading venue; used only for the descriptive replication",
        } if real else {},
    }
    snapshot = {
        "schema": SCHEMA, "wave": "37-A", "data_origin": origin, "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE, "execution_mode": EXECUTION_MODE, "viewer_safe": True,
        "strategies": rows, "combined_shizu_plus_portfolio": combined,
        "summary": {
            "counts_by_verdict": {v: sum(r["verdict"] == v for r in rows) for v in VERDICTS if any(r["verdict"] == v for r in rows)},
            "best_oos_strategy": max(by_oos, key=lambda r: r["oos_sharpe"], default={}).get("strategy_id"),
            "most_btc_uncorrelated_strategy": min(by_corr, key=lambda r: abs(r["corr_to_btc"]), default={}).get("strategy_id"),
            "dsr_trials": DSR_TRIALS, "registry_trials": REGISTRY_TRIALS, "new_hypotheses": NEW_HYPOTHESES,
            "pbo_cscv": pbo, "sleeve_correlation": correlation, "sleeve_correlation_common_days": correlation_days,
            "data_coverage": coverage,
            "etf_asset_class_replication": etf,
            "sealed_data_policy": {
                "shizu_sealed_start_utc": _iso(SEALED_START), "xyz_sealed_start_utc": _iso(XYZ_SEALED_START),
                "bars_after_cutoff_used": 0, "xyz_sealed_bars_dropped_at_loader": info.get("xyz_sealed_bars_dropped", 0),
                "registered_holdouts_opened": 0,
            },
            "conventions": {
                "fill": "bar-close fill, taker fee plus spread/slippage of at least 8 bp per side",
                "stresses": ["2x execution cost", "1-day execution lag", "2x cost and 1-day lag"],
                "split": "first 60% development, 10-day purge, remainder out-of-sample",
                "trade_count": "executed leg changes, entries and exits and resizes",
                "stop": "4 ATR never-tighten stop (stop distance is a running maximum)",
            },
            "research_status": "Exploratory evaluation of fixed rules. Passing earns a forward paper run, not capital.",
        },
        "causality_proof": {
            "passed": bool(all_proofs) and all(p["passed"] for p in all_proofs),
            "negative_control_detected": bool(all_proofs) and all(p["negative_control_detected"] for p in all_proofs),
            "prefix_sha256": _digest([p["prefix_sha256"] for p in all_proofs]),
            "shuffled_prefix_sha256": _digest([p["shuffled_prefix_sha256"] for p in all_proofs]),
            "by_strategy": proofs,
        },
    }
    snapshot = _clean(snapshot)
    snapshot["snapshot_sha256"] = _digest(snapshot)
    return snapshot


def _combined(streams, fills, btc, end, pbo) -> dict:
    empty = {"verdict": "INSUFFICIENT_REAL_BARS", "walk_forward": True, "strategy_ids": [], "trade_count": 0}
    if len(streams) < 2:
        return empty
    result = _walk_forward(streams, fills, end)
    if result is None:
        return empty
    out, equal, trades, log = result
    net = out["base"]
    metrics = _metrics(net, btc)
    enough = len(net) >= MIN_DAYS and metrics["oos_days"] >= MIN_OOS_DAYS
    stress = {"2x cost": _rounded(_sharpe(out["stress_2x"])), "lag_1d": _rounded(_sharpe(out.get("lag_1d", net * np.nan)))}
    verdict, reasons = _verdict(metrics, enough, trades, 0.0, True, None, stress)
    baseline = _metrics(equal, btc)
    return {
        **metrics, "walk_forward": True, "strategy_ids": list(streams), "trade_count": trades,
        "cost_stress_2x_sharpe": stress["2x cost"], "lag_1d_sharpe": stress["lag_1d"],
        "stress_2x_lag_1d_sharpe": _rounded(_sharpe(out.get("lag_1d_2x", net * np.nan))),
        "pbo": _rounded(pbo["probability"]) if pbo else None, "verdict": verdict, "verdict_reasons": reasons,
        "span_start_utc": _iso(net.index[0]), "span_end_utc": _iso(net.index[-1]), "common_days": len(net),
        "rule": "Monthly: hold, at equal weight, sleeves with >=252 days of history and positive Sharpe on data ending 10 days earlier.",
        "selection_log": log,
        "equal_weight_baseline": {k: baseline[k] for k in ("full_sharpe", "is_sharpe", "oos_sharpe", "cagr_pct", "max_dd_pct",
                                                           "corr_to_btc", "dsr", "profit_factor")},
        "daily_returns_compact": [[d.date().isoformat(), _rounded(_dec(r) * BPS)] for d, r in net.items()],
    }
