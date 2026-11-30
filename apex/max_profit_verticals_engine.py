"""Wave 35-B research specification, fixed before the first real-data run.

Each input row is stamped at its first observable UTC time. Candle archives
are open-labelled and receive their full bar duration. A decision at close t
executes at the following close and earns its first price return after that
fill. We mark gaps on the next observation and never fill at a missing mark.
Weights are fractions of sleeve capital, with one unit of gross exposure
before any explicit volatility throttle. Each change pays per-leg taker plus
half-spread/slippage. Positive funding is paid by longs on the pre-fill
position. Double-cost stress doubles execution costs only. This is a
fractional-notional study without order-level liquidity or borrow guarantees.
An unobserved settlement on existing exposure incurs a modeled debit of
10 bp hourly or 30 bp daily; this is a gap penalty, not an actual cashflow.

V01: 48h Donchian entry with 48h EMA confirmation; BTC EMA200 regime;
4 ATR stop ratcheted from the best close, 72h trailing volatility sizing.
V02: 24h realized funding signal, equal long bottom and short top deciles;
halve crowded legs beyond 3 trailing standard deviations.
V03: 30d basis z-score (entry magnitude 1.5); stay long spot/short perp
only when the dislocation and annualized excess over costs permit.
V04: short quoted variance exposure when IV exceeds 14d RV by 5 vol points;
exit if 60d realized-vol z-score exceeds 2.5. BVOL alone has no trade price.
V05: material unlock at least 2% of preceding unlocked supply; BTC 30d
filter, pre-event days -7 to -1 only with timestamped schedules; post +2 to +10.
V06/V07: time-series plus cross-sectional 20/60 session momentum and
20-session inverse-vol weights. V07 also gates the perp funding direction.
V08: 168h trailing BTC/ETH betas, sector-relative 48h residual z-score;
pause if 24h residual variance exceeds 3 times its past 168h level.
V09: first six hourly returns after the public listing signal determine a
48h decay position; delisting funding anomalies trade only after notice and
flatten ahead of the posted deadline.
V10: three observed daily depth samples, 0.05 imbalance cutoff, $250k depth
floor, one publication day and 10 day freshness limit. Yield is scenario math.

Development is the first 60% of eligible days, followed by a 10-calendar-day
purge and the remaining holdout. Parameters are fixed. DSR uses daily returns,
firm Sharpe dispersion and registry count plus ten hypotheses. Suite CSCV PBO
ranks the eligible sleeves over common dates, including all losing sleeves.
This module does not open a registered production holdout or authorize capital.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from decimal import Decimal, localcontext
from hashlib import sha256
from itertools import combinations
import json
import math
from pathlib import Path
import re
from typing import Callable

import numpy as np
import pandas as pd

from apex.backtest.metrics import deflated_sharpe, probabilistic_sharpe
from apex.trials import REGISTRY_TRIALS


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
PERP_COST = Decimal("0.00105")  # 4.5 bp taker + 6 bp spread/slippage
BINANCE_PERP_COST = Decimal("0.00110")  # 5 + 6 bp
SPOT_COST = Decimal("0.00120")  # 10 + 2 bp
ETF_COST = Decimal("0.00065")  # 4.5 + 2 bp modeled
HIP3_COST = Decimal("0.00120")  # 9 + 3 bp
VARIANCE_COST = Decimal("0.00300")  # quoted variance fixture, 20 + 10 bp
MIN_DAYS = 60
PURGE_DAYS = 10
FIRM_VAR_SR = .91 ** 2 / 365
GROUPS = {
    "ADA": "L1", "APT": "L1", "ATOM": "L1", "AVAX": "L1", "DOT": "L1",
    "NEAR": "L1", "SOL": "L1", "SUI": "L1", "SEI": "L1", "TIA": "L1",
    "INJ": "L1", "TRX": "L1", "XLM": "L1", "AAVE": "DEFI", "CRV": "DEFI",
    "JUP": "DEFI", "UNI": "DEFI", "ENA": "DEFI", "ONDO": "DEFI", "LINK": "DEFI",
    "ARB": "L2", "OP": "L2", "STRK": "L2", "STX": "L2", "POL": "L2",
}
VERTICALS = (
    ("V01_INTRADAY_1H_TREND_BREAKOUT", "Hourly trend breakout", "trend"),
    ("V02_FUNDING_EXTREME_DISPERSION_CARRY", "Funding dispersion carry", "carry"),
    ("V03_SPOT_PERP_BASIS_MEAN_REVERSION", "Spot/perp basis reversion", "relative_value"),
    ("V04_BVOL_VARIANCE_RISK_PREMIUM", "BVOL variance risk premium", "volatility"),
    ("V05_TOKEN_UNLOCK_OVERHANG_AND_REBOUND", "Token unlock overhang and rebound", "event"),
    ("V06_GLOBAL_MACRO_ETF_MULTI_ASSET_TREND", "Global macro ETF trend", "trend"),
    ("V07_TRADFI_XYZ_HIP3_AND_GOLD_MOMENTUM", "TradFi and gold momentum", "trend"),
    ("V08_ECOSYSTEM_RESIDUAL_STATARB_PAIRS", "Ecosystem residual pairs", "relative_value"),
    ("V09_LISTING_DELISTING_EVENT_ALPHA", "Listing and delisting events", "event"),
    ("V10_L2_DEPTH_IMBALANCE_AND_YIELD_ROTATOR", "L2 depth imbalance", "liquidity"),
)


@dataclass
class Market:
    close: pd.DataFrame
    signal: Callable[..., pd.DataFrame]
    inputs: dict[str, pd.DataFrame] = field(default_factory=dict)
    funding: pd.DataFrame | None = None
    costs: dict[str, Decimal] = field(default_factory=dict)
    interval: str = "D"
    cohorts: pd.DataFrame | None = None
    required_legs: tuple[tuple[str, ...], ...] = ()
    atomic_book: bool = False


@dataclass
class Sleeve:
    markets: list[Market]
    datasets: list[str]
    description: str
    details: dict = field(default_factory=dict)
    coverage: dict = field(default_factory=dict)
    diagnostic: Market | None = None


@dataclass
class Execution:
    net: pd.Series
    stress: pd.Series
    fills: pd.Series
    turnover: pd.DataFrame
    funded_bars_missing: int
    unpriced_event_exits: int


def _finite(frame):
    return frame.where(np.isfinite(frame))


def _read(path: Path, columns: tuple[str, ...], until: pd.Timestamp,
          delay: pd.Timedelta = pd.Timedelta(0)) -> pd.DataFrame:
    """Read just the needed fields and strip identifiers before the math."""
    if not path.is_file():
        return pd.DataFrame(columns=columns, index=pd.DatetimeIndex([]), dtype=float)
    try:
        if path.suffix == ".csv":
            frame = pd.read_csv(path, usecols=lambda c: c in (*columns, "t", "time"))
        else:
            frame = pd.read_parquet(path)
    except (OSError, ValueError, ImportError):
        return pd.DataFrame(columns=columns, index=pd.DatetimeIndex([]), dtype=float)
    time = next((frame[name] for name in ("t", "time", "calc_time") if name in frame), frame.index)
    if pd.api.types.is_numeric_dtype(time):
        return pd.DataFrame(columns=columns, index=pd.DatetimeIndex([]), dtype=float)
    time = pd.DatetimeIndex(pd.to_datetime(time, utc=True, errors="coerce")).tz_convert(None)
    result = frame.reindex(columns=columns).apply(pd.to_numeric, errors="coerce")
    positive = [key for key in columns if key in {"close", "high", "low", "open", "iv"}]
    result[positive] = result[positive].where(result[positive] > 0)
    result.index = time + delay
    result = result.loc[result.index.notna() & (result.index <= until)]
    return _finite(result).loc[lambda x: ~x.index.duplicated(keep="last")].sort_index()


def _combine_frames(frames: list[pd.DataFrame]) -> pd.DataFrame:
    if not frames:
        return pd.DataFrame(index=pd.DatetimeIndex([]))
    data = pd.concat(frames).sort_index(kind="stable")
    return data.loc[~data.index.duplicated(keep="last")]


def _panel(series: dict[str, pd.Series], index: pd.DatetimeIndex | None = None) -> pd.DataFrame:
    if not series:
        return pd.DataFrame(index=index if index is not None else pd.DatetimeIndex([]))
    frame = pd.DataFrame(series).sort_index()
    return frame if index is None else frame.reindex(index)


def _grid(frame: pd.DataFrame, interval: str) -> pd.DataFrame:
    if frame.empty:
        return frame
    return frame.reindex(pd.date_range(frame.index.min(), frame.index.max(), freq=interval))


def _daily_close(close: pd.DataFrame, hourly: bool = True) -> pd.DataFrame:
    if close.empty:
        return close
    if not hourly:
        return close
    # An exact midnight close avoids using an incomplete UTC day.
    return close.loc[close.index == close.index.normalize()]


def _gross(weights: pd.DataFrame) -> pd.DataFrame:
    weights = _finite(weights).fillna(0)
    return weights.div(weights.abs().sum(axis=1).replace(0, 1), axis=0)


def _returns(close: pd.DataFrame) -> pd.DataFrame:
    return _finite(close.pct_change(fill_method=None))


def _zscore(value: pd.DataFrame, window: int) -> pd.DataFrame:
    past = value.shift().rolling(window)
    return value.sub(past.mean()).div(past.std().replace(0, np.nan))


def _hourly_funding(
    series: dict[str, pd.Series], index: pd.DatetimeIndex, hourly_symbols: set[str]
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Use receipt-side ceil for forecast availability and venue hour for cash."""
    cash, forecast = {}, {}
    for symbol, prints in series.items():
        prints = prints.dropna()
        prints = prints.loc[~prints.index.floor("h").duplicated(keep="last")]
        paid = prints.groupby(prints.index.floor("h")).last().reindex(index)
        known = prints.groupby(prints.index.ceil("h")).sum().reindex(index)
        cadence = 1 if symbol in hourly_symbols else 8
        forecast[symbol] = known.rolling(24, min_periods=1).sum().where(
            known.rolling(24, min_periods=1).count() >= (20 if cadence == 1 else 2)
        ).where(known.ffill(limit=cadence + 1).notna())
        if cadence == 1:
            cash[symbol] = paid
        else:
            # Between observed Binance settlements no transfer occurs. Refuse
            # stale coverage after nine hours, including after archive ends.
            cash[symbol] = paid.fillna(0).where(paid.ffill(limit=8).notna())
    return _panel(forecast, index), _panel(cash, index)


def _daily_funding(
    series: dict[str, pd.Series], index: pd.DatetimeIndex, minimum: int
) -> pd.DataFrame:
    out = {}
    for symbol, prints in series.items():
        prints = prints.dropna()
        prints = prints.loc[~prints.index.floor("h").duplicated(keep="last")]
        # The interval ends at midnight. Allow sub-second exchange jitter.
        day = (prints.index.floor("h") - pd.Timedelta(nanoseconds=1)).normalize() + DAY
        groups = prints.groupby(day)
        out[symbol] = groups.sum().where(groups.count() >= minimum).reindex(index)
    return _panel(out, index)


def _execute(
    prices: pd.DataFrame, targets: pd.DataFrame, funding: pd.DataFrame | None,
    costs: dict[str, Decimal], interval: str,
    cohorts: pd.DataFrame | None = None, required_legs: tuple[tuple[str, ...], ...] = (),
    atomic_book: bool = False,
) -> Execution:
    marks = _finite(prices).where(prices > 0)
    wanted = _finite(targets.reindex_like(marks)).fillna(0).shift(fill_value=0)
    tradable = marks.notna()
    # Incomplete paired fills are forbidden. An existing pair still marks
    # to market on any leg whose price is observable.
    for legs in required_legs:
        columns = list(legs)
        tradable[columns] = np.broadcast_to(
            tradable[columns].all(axis=1).to_numpy()[:, None], (len(marks), len(columns))
        )
    if cohorts is not None:
        same_event = cohorts.eq(cohorts.shift())
        wanted = wanted.where(same_event, 0)
    if atomic_book:
        # A stale constituent cannot turn a coordinated rebalance naked.
        prior = np.zeros(len(wanted.columns))
        weights = np.empty(wanted.shape)
        for i, (desired, valid) in enumerate(zip(wanted.to_numpy(), tradable.to_numpy())):
            if valid[desired != prior].all():
                prior = desired
            weights[i] = prior
        weight = pd.DataFrame(weights, index=wanted.index, columns=wanted.columns)
    else:
        weight = wanted.where(tradable).ffill().fillna(0)
    unpriced = 0
    if cohorts is not None:
        # Packed slots represent distinct instruments. A missing exit mark at
        # the event boundary cannot become exposure to the next instrument.
        weight = weight.where(cohorts.notna(), 0)
        unpriced_exit = weight.shift(fill_value=0).abs().where(~same_event, 0)
        unpriced = int(unpriced_exit.gt(0).to_numpy().sum())
    before = weight.shift(fill_value=0)
    traded = (weight - before).abs().where(tradable, 0)
    asset_returns = _returns(marks.ffill()).fillna(0)
    if cohorts is not None:
        # Never recognize a return between unrelated event/contract cohorts.
        asset_returns = asset_returns.where(same_event, 0)
    raw = (before * asset_returns).sum(axis=1)
    if cohorts is not None:
        # Charge a full allocation loss to unresolved event exits and expose
        # their count. No future price can repair an unobserved exit.
        raw -= unpriced_exit.sum(axis=1)
        traded = traded.where(unpriced_exit.eq(0), 0)
    missing = 0
    if funding is not None:
        observed = _finite(funding.reindex(index=marks.index))
        held = before.reindex(columns=observed.columns)
        missing = int((held.ne(0) & observed.isna()).to_numpy().sum())
        raw -= (held * observed.fillna(0)).sum(axis=1)
        # Debit unobserved settlements on carry-over exposure and disclose
        # them. A sleeve with any such gaps cannot earn a positive verdict.
        missing_debit = .001 if interval == "h" else .003
        raw -= held.abs().where(observed.isna(), 0).sum(axis=1) * missing_debit
    cost_rates = pd.Series({key: float(value) for key, value in costs.items()}, dtype=float)
    cost = traded.mul(cost_rates.reindex(traded.columns)).sum(axis=1)
    return Execution(
        raw - cost, raw - 2 * cost, traded.gt(1e-10).sum(axis=1), traded,
        missing, unpriced,
    )


def _trend(close, high, low, btc, eligible=None):
    if close.empty or not len(btc.columns):
        return close * 0
    prev = close.shift()
    tr = np.maximum(high - low, np.maximum((high - prev).abs(), (low - prev).abs()))
    atr = tr.rolling(24).mean()
    upper = high.shift().rolling(48).max()
    lower = low.shift().rolling(48).min()
    ema = close.ewm(span=48, min_periods=48, adjust=False).mean()
    benchmark = btc.iloc[:, 0]
    regime = np.sign(benchmark - benchmark.ewm(span=200, min_periods=200, adjust=False).mean())
    breakout = (
        (close.gt(upper) & close.gt(ema)).mul(regime.eq(1), axis=0).astype(float)
        - (close.lt(lower) & close.lt(ema)).mul(regime.eq(-1), axis=0).astype(float)
    )
    prices, risk = close.to_numpy(), atr.to_numpy() * 4
    entry, regimes = breakout.to_numpy(), regime.to_numpy()
    direction = np.zeros_like(prices)
    state = np.zeros(prices.shape[1])
    stop = np.full(prices.shape[1], np.nan)
    for i, (px, width) in enumerate(zip(prices, risk)):
        valid = np.isfinite(px) & np.isfinite(width) & np.isfinite(regimes[i])
        exit_trade = (state != 0) & (
            ~valid | (state != regimes[i]) | ((px - stop) * state <= 0)
        )
        enter = (state == 0) & valid & (entry[i] != 0)
        state[exit_trade] = 0
        state[enter] = entry[i, enter]
        candidate = px - state * width
        stop[enter] = candidate[enter]
        stop = np.where(state > 0, np.maximum(stop, candidate), np.minimum(stop, candidate))
        direction[i] = state
    vol = _returns(close).rolling(72).std() * math.sqrt(365 * 24)
    scaled = pd.DataFrame(direction, index=close.index, columns=close.columns)
    if eligible is not None:
        scaled = scaled.where(eligible.gt(0))
    inverse = _gross(scaled.div(vol.replace(0, np.nan)))
    realized = (vol * inverse.abs()).sum(axis=1)
    return inverse.mul(.25 / realized.clip(lower=.25), axis=0)


def _carry(close, forecast):
    f = forecast.reindex_like(close).where(close.notna())
    count = f.notna().sum(axis=1)
    decile = np.ceil(count / 10).clip(lower=1)
    low = f.rank(axis=1, ascending=True, method="first").le(decile, axis=0)
    high = f.rank(axis=1, ascending=False, method="first").le(decile, axis=0)
    distinct = f.max(axis=1).gt(f.min(axis=1)) & count.ge(4)
    crowded = _zscore(f, 168).abs().gt(3) & (low | high)
    # A common throttle preserves equal long/short gross dollars.
    throttle = 1 - .5 * crowded.any(axis=1)
    return _gross((low.astype(float) - high).mul(distinct, axis=0)).mul(throttle, axis=0)


def _basis(close, carry):
    spot = close.filter(like="S:").rename(columns=lambda c: c[2:])
    perp = close.filter(like="P:").rename(columns=lambda c: c[2:])
    basis = perp.div(spot) - 1
    signal = _zscore(basis, 30)
    annual_edge = basis * (365 / 30) + carry.reindex_like(basis) * 365
    annual_hurdle = float(4 * (SPOT_COST + PERP_COST)) * (365 / 30)
    desired = (
        ((signal.ge(1.5) & basis.gt(0)) | basis.gt(annual_hurdle * 30 / 365))
        & annual_edge.gt(annual_hurdle) & carry.reindex_like(basis).notna()
    )
    leg = desired.astype(float)
    return _gross(pd.concat([leg.add_prefix("S:"), -leg.add_prefix("P:")], axis=1)).reindex_like(close)


def _variance_score(spot, iv):
    realized = np.log(spot).diff().pow(2).rolling(14).mean().pow(.5) * math.sqrt(365)
    return (iv.reindex_like(realized) / 100 - realized).where(_zscore(realized, 60).le(2.5))


def _variance(close, spot, iv):
    spread = _variance_score(spot, iv).reindex_like(close)
    return _gross(-spread.gt(.05).astype(float).where(close.notna()))


def _variance_diagnostic(close, iv):
    return _variance_score(close, iv)


def _unlocks(close, supply, btc, announced, eligible=None):
    reg = btc.iloc[:, 0].div(btc.iloc[:, 0].rolling(30).mean()) - 1
    supply = supply.reindex_like(close)
    past = supply.shift()
    cliff = (supply - past).div(past.where(past > 0)).ge(.02)
    post = cliff.shift(2, fill_value=False).rolling(9, min_periods=1).max().gt(0)
    pre = announced.reindex_like(close).gt(0)
    targets = (
        (post.mul(reg.gt(0), axis=0).astype(float) - pre.mul(reg.le(0), axis=0))
        .where(close.notna())
    )
    if eligible is not None:
        targets = targets.where(eligible.gt(0))
    return _gross(targets)


def _momentum(close, rate, cash_only):
    # An instrument's own trading sessions define its lookbacks.
    def strength(prices):
        fast = prices.pct_change(20, fill_method=None)
        slow = prices.pct_change(60, fill_method=None)
        risk = prices.pct_change(fill_method=None).rolling(20).std()
        return (.5 * fast + .5 * slow).div(risk.where(risk > 0))

    score = close.apply(lambda col: strength(col.dropna()).reindex(col.index))
    rank = score.rank(axis=1, pct=True)
    long = (score > 0) & (rank >= .55)
    short = (score < 0) & (rank <= .45)
    daily_rate = rate.reindex_like(close)
    is_cash = cash_only.reindex_like(close).gt(0)
    funding_long = is_cash | daily_rate.le(.00075)
    funding_short = ~is_cash & daily_rate.ge(-.00075)
    weights = (long & funding_long).astype(float) - (short & funding_short)
    vol = close.apply(
        lambda col: col.dropna().pct_change(fill_method=None).rolling(20).std().reindex(col.index)
    )
    return _gross(weights.div(vol.where(vol > 0)))


def _residual(close, eligible=None):
    if not {"BTC", "ETH"}.issubset(close):
        return close * 0
    returns = _returns(close)
    b, e = returns["BTC"], returns["ETH"]
    rb, re = returns.rolling(168).cov(b), returns.rolling(168).cov(e)
    vb, ve, be = b.rolling(168).var(), e.rolling(168).var(), b.rolling(168).cov(e)
    determinant = (vb * ve - be ** 2).where(lambda x: x > 1e-14)
    beta_b = rb.mul(ve, axis=0).sub(re.mul(be, axis=0)).div(determinant, axis=0)
    beta_e = re.mul(vb, axis=0).sub(rb.mul(be, axis=0)).div(determinant, axis=0)
    residual = returns - beta_b.shift().mul(b, axis=0) - beta_e.shift().mul(e, axis=0)
    residual = residual.drop(columns=["BTC", "ETH"])
    short_var = residual.rolling(24).var()
    calm = short_var.le(3 * residual.shift(24).rolling(168).var())
    score = _zscore(residual.rolling(12).sum(), 48).where(calm)
    if eligible is not None:
        score = score.where(eligible.reindex_like(score).gt(0))
        hedges_available = eligible[["BTC", "ETH"]].gt(0).all(axis=1)
        score = score.where(hedges_available, axis=0)
    weight = score * 0
    for sector in sorted(set(GROUPS.values())):
        members = [col for col in score if GROUPS.get(col) == sector]
        if len(members) < 2:
            continue
        aligned = score[members].where(close[members].notna())
        peer_relative = aligned.sub(aligned.mean(axis=1), axis=0)
        # Center after thresholding to keep both sides within each sector.
        extreme = peer_relative.where(peer_relative.abs().ge(1), 0).where(aligned.notna())
        weight[members] = -extreme.sub(extreme.mean(axis=1), axis=0)
    weight = weight.fillna(0)
    weight["BTC"] = -(weight * beta_b[weight.columns]).sum(axis=1)
    alts = weight.columns.drop("BTC")
    weight["ETH"] = -(weight[alts] * beta_e[alts]).sum(axis=1)
    return _gross(weight).reindex_like(close)


def _events(close, listing_age, delist_hours, forecast):
    change = close.pct_change(6, fill_method=None)
    listing = listing_age.reindex_like(close)
    entry = np.sign(change).where(listing.eq(6)).ffill(limit=41)
    momentum = entry.where(listing.ge(6) & listing.le(47))
    # Spot cannot be sold short in the cash listing arm.
    spot_columns = [col for col in close if col.startswith("S:")]
    momentum[spot_columns] = momentum[spot_columns].clip(lower=0)
    perp_columns = [col for col in close if col.startswith("P:")]
    momentum[perp_columns] = momentum[perp_columns].where(forecast[perp_columns].notna())
    countdown = delist_hours.reindex_like(close)
    f = forecast.reindex_like(close)
    anomaly = np.sign(-f).where(f.abs().ge(.0005) & countdown.ge(3) & countdown.le(72))
    return _gross(anomaly.combine_first(momentum).where(close.notna()))


def _depth(close, skew, funding):
    weight = skew.reindex_like(close).where(skew.reindex_like(close).abs().ge(.05))
    return _gross(weight.where(close.notna() & funding.reindex_like(close).notna()))

def _load_family(root, folder, pattern, suffix, columns, until, delay, names=None):
    result = {}
    for path in sorted((root / folder).glob(pattern)):
        symbol = path.stem.removesuffix(suffix)
        if names is None or symbol in names:
            data = _read(path, columns, until, delay)
            if not data.dropna(how="all").empty:
                result[symbol] = data
    return result


def _fields(source, key):
    return {symbol: frame[key].dropna() for symbol, frame in source.items() if key in frame}


def _funding_sources(root, until, live, fresh):
    hl = {}
    for symbol in live:
        paths = (root / "funding" / f"hyperliquid_{symbol}.parquet",
                 root / "live_hl" / f"{symbol}_funding.parquet")
        rows = [_read(p, ("rate",), until) for p in paths]
        hl[symbol] = _combine_frames(rows)["rate"]
    bn = {}
    for symbol in fresh:
        base = f"binance_{symbol}USDT"
        paths = [root / "funding" / f"{base}{suffix}.parquet" for suffix in ("_2022", "")]
        paths.append(root / "funding_raw" / f"{symbol}USDT.parquet")
        rows = [_read(path, ("rate",), until) for path in paths]
        bn[symbol] = _combine_frames(rows)["rate"]
    return hl, bn


def _binance_benchmarks(root, until):
    markets = {}
    for symbol in ("BTC", "ETH"):
        ticker = f"{symbol}USDT"
        paths = sorted((root / "listing_long" / "h1" / "perp" / ticker).glob("*.parquet"))
        paths.insert(0, root / "h1_btc_early" / f"{ticker}.parquet")
        prices = [_read(path, ("close",), until, HOUR) for path in paths]
        close = _combine_frames(prices)["close"].dropna()
        if not close.empty:
            markets[symbol] = close.to_frame()
    return markets


def _hourly_sleeves(live, fresh, hl, bn, benchmarks):
    trend, carry, residual = [], [], []
    for source, rates, anchors, fee, is_hl in (
        (live, hl, {k: live[k] for k in ("BTC", "ETH") if k in live}, PERP_COST, True),
        (fresh, bn, benchmarks, BINANCE_PERP_COST, False),
    ):
        if not source:
            continue
        close = _grid(_panel(_fields(source, "close")), "h")
        if close.empty:
            continue
        cost = dict.fromkeys(close.columns, fee)
        forecast, cash = _hourly_funding(rates, close.index, set(rates) if is_hl else set())
        btc = _panel(_fields({k: v for k, v in anchors.items() if k == "BTC"}, "close"), close.index)
        # HL stores close-only bars. Its close-to-close true range is a proxy.
        high = _panel(_fields(source, "high"), close.index).reindex_like(close).combine_first(close)
        low = _panel(_fields(source, "low"), close.index).reindex_like(close).combine_first(close)
        eligible = forecast.reindex_like(close).notna()
        trend.append(Market(close, _trend, {"high": high, "low": low, "btc": btc, "eligible": eligible},
                            cash, cost, "h"))
        carry.append(Market(close, _carry, {"forecast": forecast}, cash, cost, "h", atomic_book=True))

        legs = {k: v for k, v in source.items() if k in GROUPS}
        legs.update(anchors)
        rs_prices = _panel(_fields(legs, "close"), close.index)
        if {"BTC", "ETH"}.issubset(rs_prices):
            rs_cash = cash.reindex(columns=rs_prices.columns)
            rs_eligible = forecast.reindex_like(rs_prices).notna()
            residual.append(Market(rs_prices, _residual, {"eligible": rs_eligible}, funding=rs_cash,
                                   costs=dict.fromkeys(rs_prices, fee), interval="h", atomic_book=True))
    return trend, carry, residual


def _spot_and_basis(root, until, daily_hl, hl_rates):
    symbols = set(daily_hl.columns) | {"BTC", "ETH"}
    spot = _panel(_fields(
        _load_family(root, "binance_spot", "*USDT.parquet", "USDT", ("close",), until, DAY, symbols),
        "close",
    ))
    common = spot.columns.intersection(daily_hl.columns)
    overlap = spot.index.intersection(daily_hl.dropna(how="all").index)
    paired_spot = spot.reindex(overlap)[common]
    paired_perp = daily_hl.reindex(overlap)[common]
    prices = _grid(pd.concat([paired_spot.add_prefix("S:"), paired_perp.add_prefix("P:")], axis=1), "D")
    actual = _daily_funding({k: v for k, v in hl_rates.items() if k in common}, prices.index, 22)
    # 00:00+ jitter settles the just-ended interval but is observable after it.
    known = actual.shift(1)
    costs = {col: SPOT_COST if col.startswith("S:") else PERP_COST for col in prices}
    pairs = tuple((f"S:{c}", f"P:{c}") for c in common)
    return spot, Market(prices, _basis, {"carry": known}, actual.add_prefix("P:"), costs,
                        required_legs=pairs)


def _pre_unlocks(root, symbols, index, until):
    """Only a timestamped, immutable notice can authorize a pre-cliff signal."""
    flags = pd.DataFrame(False, index=index, columns=symbols)
    for symbol in symbols:
        source = root / "unlocks" / "announcements" / f"{symbol}.parquet"
        if not source.is_file():
            continue
        try:
            events = pd.read_parquet(source, columns=["announced_at", "unlock_at", "fraction"])
        except (OSError, ValueError, ImportError):
            continue
        events["announced_at"] = pd.to_datetime(events["announced_at"], utc=True, errors="coerce").dt.tz_convert(None)
        events["unlock_at"] = pd.to_datetime(events["unlock_at"], utc=True, errors="coerce").dt.tz_convert(None)
        events["fraction"] = pd.to_numeric(events["fraction"], errors="coerce")
        known = events.loc[(events.announced_at <= until) & np.isfinite(events.fraction) & events.fraction.ge(.02)]
        for event in known.itertuples():
            left = max(event.announced_at, event.unlock_at.normalize() - 7 * DAY)
            right = event.unlock_at.normalize() - DAY
            flags.loc[(index >= left) & (index <= right), symbol] = True
    return flags.astype(float)


def _unlock_market(root, until, daily_hl, hl_rates):
    source = _load_family(root, "unlocks", "*.parquet", "", ("unlocked",), until, DAY)
    supply = _panel(_fields(source, "unlocked"))
    binance = _load_family(root, "universe", "*USDT.parquet", "USDT", ("close", "funding"),
                           until, DAY, set(supply.columns) | {"BTC"}) if source else {}
    candidates = _panel(_fields(binance, "close"))
    matched = set()
    pre_days = 0
    markets = []
    for daily, fee in ((daily_hl, PERP_COST), (candidates, BINANCE_PERP_COST)):
        names = daily.columns.intersection(supply.columns)
        prices = _grid(daily[names].dropna(how="all"), "D")
        if "BTC" not in daily or prices.empty:
            continue
        btc = daily[["BTC"]].reindex(prices.index)
        if fee == PERP_COST:
            cash = _daily_funding({k: hl_rates[k] for k in names if k in hl_rates}, prices.index, 22)
        else:
            recorded = _panel(_fields(binance, "funding"), prices.index).reindex(columns=names)
            raw = {k: _read(root / "funding_raw" / f"{k}USDT.parquet", ("rate",), until)["rate"]
                   for k in names}
            cash = _daily_funding(raw, prices.index, 1).where(recorded.notna())
        flags = _pre_unlocks(root, names, prices.index, until)
        inputs = {"supply": supply.reindex(prices.index), "btc": btc, "announced": flags,
                  "eligible": cash.shift(1).notna()}
        markets.append(Market(prices, _unlocks, inputs, cash, dict.fromkeys(prices, fee)))
        matched.update(names)
        pre_days += int(flags.any(axis=1).sum())
    return markets, {
        "point_in_time_pre_signal_venue_days": pre_days,
        "overlapping_unlock_symbols": len(matched),
        "unlock_schedules_loaded": len(source),
    }


def _momentum_market(close, cash, fee, cash_symbols):
    cash_only = pd.DataFrame(
        np.broadcast_to(close.columns.isin(cash_symbols), close.shape),
        index=close.index, columns=close.columns,
    )
    return Market(close, _momentum, {"rate": cash.shift(1) if cash is not None else close * np.nan,
                                    "cash_only": cash_only},
                  cash, fee)


def _macro_market(root, until):
    base = _load_family(root, "etf", "*_D1.csv", "_D1", ("close",), until, DAY)
    extension = _load_family(root, "etf_live", "*_D1.csv", "_D1", ("close",), until, DAY)
    extension.update(_load_family(root, "etf_live", "*_D1.parquet", "_D1", ("close",), until, DAY))
    assets = {k: _combine_frames([v, extension[k]]) if k in extension else v for k, v in base.items()}
    assets.update({k: v for k, v in extension.items() if k not in base})
    close = _panel(_fields(assets, "close"))
    return _momentum_market(close, None, dict.fromkeys(close, ETF_COST), set(close))


def _tradfi_market(root, until):
    xy = _load_family(root, "xyz", "xyz_*_1d.parquet", "_1d", ("close",), until, DAY)
    xy_close = _panel({k: f["close"].dropna() for k, f in xy.items()})
    raw = {k: _read(root / "xyz" / f"{k}_funding.parquet", ("rate",), until)["rate"] for k in xy}
    bn = _load_family(root, "binance_tradfi", "*USDT.parquet", "USDT", ("close",), until, HOUR)
    # Use the last actual close in each day after the day closes. This also
    # handles instruments that stop before the UTC boundary.
    bn_close = _panel({f"BN:{k}": f["close"].resample("D", closed="right", label="right").last().dropna()
                       for k, f in bn.items()})
    bn_rates = {f"BN:{k}": _read(root / "funding_raw" / f"{k}USDT.parquet", ("rate",), until)["rate"]
                for k in bn}
    paxg = _read(root / "live_paxg" / "PAXG_5m.parquet", ("close",), until, pd.Timedelta(minutes=5))
    gold = paxg.loc[paxg.index == paxg.index.normalize(), ["close"]].rename(columns={"close": "PAXG"})
    gold_history = _read(root / "hl" / "d1" / "PAXG.parquet", ("c",), until, DAY).rename(columns={"c": "PAXG"})
    gold = _combine_frames([gold_history, gold])
    gold_paths = (root / "hl" / "funding_recent" / "PAXG.parquet",
                  root / "live_estate" / "PAXG_funding.parquet")
    raw["PAXG"] = _combine_frames([_read(p, ("rate",), until) for p in gold_paths])["rate"]
    close = _grid(pd.concat([xy_close, bn_close, gold], axis=1), "D").loc[:until]
    actual = pd.concat([_daily_funding(raw, close.index, 20), _daily_funding(bn_rates, close.index, 2)], axis=1)
    costs = dict.fromkeys(xy_close, HIP3_COST) | dict.fromkeys(bn_close, BINANCE_PERP_COST) | {"PAXG": PERP_COST}
    return _momentum_market(close, actual, costs, set())


def _listing_notices(root, until):
    source = root / "notices" / "listings.parquet"
    try:
        rows = pd.read_parquet(source, columns=["released", "arm", "coin"])
    except (OSError, ValueError, ImportError):
        return []
    rows["released"] = pd.to_datetime(rows["released"], utc=True, errors="coerce").dt.tz_convert(None)
    rows = rows.loc[rows.released.le(until) & rows.arm.isin(["perp", "spot"])]
    rows = rows.sort_values("released").drop_duplicates(["arm", "coin"])
    return [(r.arm, r.coin + "USDT", r.released, None)
            for r in rows.itertuples()
            if isinstance(r.coin, str) and re.fullmatch("[A-Z0-9]{1,24}", r.coin)]


def _delist_notices(root, until):
    from apex.futures_delist import notice_events

    def article(code):
        if not isinstance(code, str) or not re.fullmatch("[a-f0-9]{32}", code):
            return None
        body = root / "notices" / "bodies" / f"{code}.json"
        return body.read_text(encoding="utf-8") if body.is_file() else None

    archive = root / "listing_long" / "h1" / "perp"
    try:
        rows = json.loads((root / "notices" / "futures_delist_rows.json").read_text(encoding="utf-8"))
        columns = sorted(p.name for p in archive.iterdir() if p.is_dir())
        parsed, _ = notice_events(rows, article, columns)
    except (OSError, ValueError, KeyError, TypeError):
        return []
    relevant = parsed.loc[parsed.released.le(until)].dropna(subset=["delist_at", "sym"])
    relevant = relevant.sort_values("released").drop_duplicates(["sym", "delist_at"])
    return [("perp", r.sym, r.released, r.delist_at) for r in relevant.itertuples()]


def _month_frames(folder, first, last, columns, until, delay):
    return _combine_frames([
        _read(folder / f"{month}.parquet", columns, until, delay)
        for month in pd.period_range(first, last, freq="M")
    ])


def _event_windows(root, until):
    notices = _listing_notices(root, until) + _delist_notices(root, until)
    windows = {"spot": [], "perp": []}
    observed = {"spot": 0, "perp": 0}
    accepted = set()
    listing_count = delisting_count = 0
    for kind, symbol, release, deadline in sorted(notices):
        first = release.floor("h") + HOUR
        if deadline is None:
            last = min(first + 97 * HOUR, until.floor("h"))
        else:
            first = max(first, deadline.floor("h") - 72 * HOUR)
            last = min(deadline.floor("h") - HOUR, until.floor("h"))
        if last < first or not re.fullmatch("[A-Z0-9]{1,28}USDT", symbol):
            continue
        folder = root / "listing_long" / "h1" / kind / symbol
        data = _month_frames(folder, first - DAY, last, ("close",), until, HOUR)["close"].dropna()
        if deadline is None:
            # Momentum begins at the first print after the public notice.
            # The local cache can establish the notice, but not every listing's
            # initial exchange print independently of the notice.
            after = data.loc[first:first + 48 * HOUR]
            if after.empty:
                continue
            first = after.index[0]
            last = min(first + 49 * HOUR, last)
        index = pd.date_range(first, last, freq="h")
        prices = data.reindex(index)
        observed[kind] += int(prices.count())
        if not len(index) or prices.dropna().empty:
            continue
        forecast = funding = pd.Series(index=index, dtype=float)
        if kind == "perp":
            rate_folder = root / "futures_delist" / "funding" / symbol
            prints = _month_frames(rate_folder, first - 2 * DAY, last, ("rate",), until, pd.Timedelta(0))["rate"]
            if prints.dropna().empty:
                prints = _read(root / "funding_raw" / f"{symbol}.parquet", ("rate",), until)["rate"]
            rate_index = pd.date_range(first - 2 * DAY, last, freq="h")
            expected, actual = _hourly_funding({symbol: prints}, rate_index, set())
            forecast = expected[symbol].reindex(index)
            funding = actual[symbol].reindex(index)
        age = pd.Series(np.arange(len(index), dtype=float), index=index) if deadline is None else prices * np.nan
        # At t a countdown of three hours permits a fill two hours ahead.
        countdown = pd.Series((deadline - index) / HOUR, index=index) if deadline is not None else prices * np.nan
        windows[kind].append(pd.DataFrame({
            "close": prices, "listing_age": age, "delist_hours": countdown,
            "forecast": forecast, "funding": funding,
        }))
        accepted.add((kind, symbol))
        listing_count += deadline is None
        delisting_count += deadline is not None
    info = {
        "listing_notice_count": listing_count, "delisting_notice_count": delisting_count,
        "archive_price_bars": sum(observed.values()), "event_market_count": len(accepted),
    }
    return windows, info


def _pack_events(windows, kind):
    slots: list[list[pd.DataFrame]] = []
    for event_id, frame in enumerate(sorted(windows, key=lambda x: x.index[0])):
        frame = frame.assign(cohort=float(event_id))
        for slot in slots:
            if slot[-1].index[-1] + HOUR < frame.index[0]:
                slot.append(frame)
                break
        else:
            slots.append([frame])
    return {f"{'S' if kind == 'spot' else 'P'}:{i}": pd.concat(slot) for i, slot in enumerate(slots)}


def _event_signal(close, listing_age, delist_hours, forecast, cohort):
    weights = _events(close, listing_age, delist_hours, forecast)
    # Scheduled wind-down leaves a close on which a flat target can execute.
    return weights.where(listing_age.lt(47) | delist_hours.ge(3), 0).where(cohort.notna(), 0)


def _event_markets(windows):
    markets = []
    for kind, events in windows.items():
        if not events:
            continue
        packs = _pack_events(events, kind)
        close = _grid(_panel(_fields(packs, "close")), "h")
        cohort = _panel(_fields(packs, "cohort"), close.index)
        inputs = {k: _panel(_fields(packs, k), close.index)
                  for k in ("listing_age", "delist_hours", "forecast")}
        inputs["cohort"] = cohort
        funding = _panel(_fields(packs, "funding"), close.index) if kind == "perp" else None
        fee = SPOT_COST if kind == "spot" else BINANCE_PERP_COST
        markets.append(Market(close, _event_signal, inputs, funding,
                              dict.fromkeys(close, fee), "h", cohort))
    return markets


def _depth_market(root, until):
    rows = _load_family(root, "depth", "*USDT.parquet", "", ("skew5", "depth5"), until, DAY)
    depth = _panel(_fields(rows, "skew5"))
    info = {
        "daily_depth_observations": int(depth.count().sum()),
        "unique_depth_dates": len(depth),
        "depth_symbols_observed": int(depth.count().gt(0).sum()),
        "depth_sample_start_utc": _iso(depth.index.min() - DAY) if len(depth) else None,
        "depth_sample_end_utc": _iso(depth.index.max() - DAY) if len(depth) else None,
        "intraday_snapshot_count": None,
    }
    source = _load_family(root, "universe", "*USDT.parquet", "", ("close", "funding"), until, DAY, set(rows))
    close = _grid(_panel(_fields(source, "close")), "D")
    rates = _panel(_fields(source, "funding"), close.index)
    raw_rates = {key: _read(root / "funding_raw" / f"{key}.parquet", ("rate",), until)["rate"]
                 for key in close}
    cash = _daily_funding(raw_rates, close.index, 1).where(rates.notna())
    observations = {}
    for key in close:
        row = rows[key]
        valid = row["skew5"].between(-1, 1) & row["depth5"].ge(250_000)
        observed = row["skew5"].where(valid).rolling(3).mean()
        observed.index = observed.index + DAY
        observations[key] = observed.reindex(close.index).ffill(limit=10)
    signal = _panel(observations, close.index)
    return Market(close, _depth, {"skew": signal, "funding": rates},
                  cash, dict.fromkeys(close, BINANCE_PERP_COST)), info, depth


def _iso(stamp):
    return None if pd.isna(stamp) else stamp.isoformat(timespec="seconds") + "Z"


def _structural_yield():
    scenarios = (
        ("Collateral lending", "0.0400", "0.0040"),
        ("Pendle fixed-rate principal token", "0.0700", "0.0120"),
        ("sUSDe", "0.0800", "0.0200"),
        ("HLP with modeled delta hedge", "0.1000", "0.0450"),
    )
    return {
        "verdict": "SUBSYSTEM_STRUCTURAL",
        "data_origin": "ILLUSTRATIVE_ASSUMPTIONS",
        "modeled_net_delta": "0",
        "scenarios": [
            {"source": name, "assumed_gross_apr_pct": str(Decimal(gross) * 100),
             "assumed_hedge_and_fee_drag_pct": str(Decimal(drag) * 100),
             "modeled_net_apr_pct": str((Decimal(gross) - Decimal(drag)) * 100)}
            for name, gross, drag in scenarios
        ],
        "rotation_rule": "Rank eligible routes by net APR after modeled drag, then retain the highest.",
        "scenario_top_route": "sUSDe",
        "model_assumptions": "Constant rates and perfectly hedged mark delta. No historical yields or risk-adjusted trading statistics.",
    }

def _variance_market(root, until, spot):
    iv = _panel(_fields(_load_family(root, "binance_bvol", "*.parquet", "", ("iv",),
                                    until, DAY, {"BTC", "ETH"}), "iv"))
    quote = _panel(_fields(_load_family(root, "binance_bvol", "*_variance.parquet", "_variance",
                                       ("close",), until, DAY, {"BTC", "ETH"}), "close"))
    market, iv = _make_variance_market(spot, iv, quote)
    benchmark = spot.reindex(index=iv.index, columns=iv.columns)
    diagnostic = Market(benchmark, _variance_diagnostic, {"iv": iv})
    spread = _variance_score(benchmark, iv)
    details = {
        "executable_variance_quotes": int(market.close.count().sum()),
        "iv_marks": int(iv.count().sum()),
        "iv_rv_observations_outside_circuit_breaker": int(spread.count().sum()),
        "iv_rv_observations_above_entry_threshold": int(spread.gt(.05).to_numpy().sum()),
    }
    return market, iv, details, diagnostic


def _make_variance_market(spot, iv, quote):
    close = _grid(quote, "D")
    spot = spot.reindex(index=iv.index, columns=iv.columns)
    return Market(close, _variance, {"spot": spot.reindex(close.index),
                                    "iv": iv.reindex(close.index)},
                  costs=dict.fromkeys(close, VARIANCE_COST)), iv


def _real_sleeves(root, until):
    live = _load_family(root, "live_hl", "*_1h.parquet", "_1h", ("close",), until, HOUR)
    fresh = _load_family(root, "h1_fresh", "*.parquet", "", ("high", "low", "close"), until, HOUR)
    benchmarks = _binance_benchmarks(root, until) if fresh else {}
    hl, bn = _funding_sources(root, until, live, fresh.keys() | benchmarks.keys())
    trend, carry, residual = _hourly_sleeves(live, fresh, hl, bn, benchmarks)
    daily_hl = _daily_close(_panel(_fields(live, "close")))
    spot, basis = _spot_and_basis(root, until, daily_hl, hl)
    variance, iv, variance_info, variance_diagnostic = _variance_market(root, until, spot)
    unlocks, unlock_info = _unlock_market(root, until, daily_hl, hl)
    macro = _macro_market(root, until)
    tradfi = _tradfi_market(root, until)
    events, event_info = _event_windows(root, until)
    depth, depth_info, depth_rows = _depth_market(root, until)
    if not daily_hl.empty:
        anchor = daily_hl["BTC"] if "BTC" in daily_hl else pd.Series(dtype=float)
    else:
        anchor = pd.Series(dtype=float)
    btc = spot.get("BTC", pd.Series(dtype=float)).combine_first(anchor)
    return [
        Sleeve(trend, ["live_hl", "h1_fresh", "listing_long", "h1_btc_early", "funding", "funding_raw"],
               "BTC-regime breakout with a four-ATR close-triggered trail. Hyperliquid true range uses close-only bars."),
        Sleeve(carry, ["live_hl", "funding", "h1_fresh", "funding_raw"],
               "Independent venue books rank funding and retain balanced long and short gross exposure at target formation."),
        Sleeve([basis], ["binance_spot", "live_hl", "funding"],
               "Daily, size-matched long spot and short perp. Basis annualization uses a 30-day convergence assumption."),
        Sleeve([variance], ["binance_bvol", "binance_spot"],
               "BVOL publishes an implied volatility index. Executable or independently marked variance contracts are required for returns.",
               variance_info, _coverage(iv), variance_diagnostic),
        Sleeve(unlocks, ["unlocks", "live_hl", "funding", "universe", "funding_raw"],
               "The local cumulative supply export supports a realized-cliff rebound research proxy. Pre-cliff exposure requires dated public notices.",
               unlock_info),
        Sleeve([macro], ["etf", "etf_live"],
               "Long or cash cross-asset ETF momentum on observed sessions. Price P&L excludes cash distributions."),
        Sleeve([tradfi], ["xyz", "binance_tradfi", "live_paxg", "funding_raw", "hl", "live_estate"],
               "Trend and cross-sectional momentum with observed funding, including Hyperliquid PAXG perp settlements."),
        Sleeve(residual, ["live_hl", "h1_fresh", "listing_long", "h1_btc_early", "funding", "funding_raw"],
               "Sector-relative residual mean reversion with rolling BTC/ETH hedges and a causal variance-break pause."),
        Sleeve(_event_markets(events), ["listing_long", "futures_delist", "notices", "funding_raw"],
               "Momentum begins after public listings. The archive may omit initial launches. Delisting uses time-stamped deadlines and observed funding.",
               event_info, {"bar_count": event_info["archive_price_bars"],
                            "symbols_count": event_info["event_market_count"]}),
        Sleeve([depth], ["depth", "universe", "funding_raw"],
               "Daily Binance perpetual book-depth summaries with publication lag. The archive has no raw intraday snapshot counts.",
               depth_info | {"structural_yield": _structural_yield()}, _coverage(depth_rows)),
    ], btc


def _fixture_sleeves():
    rng = np.random.default_rng(3515)
    hours = pd.date_range("2024-01-01 01:00", periods=24 * 240, freq="h")
    days = hours[hours == hours.normalize()]
    symbols = ["BTC", "ETH", "ARB", "OP", "STRK", "AAVE", "CRV", "UNI", "SOL", "ADA", "NEAR", "AVAX"]
    regime = np.repeat([.0009, -.0008, .0006, -.0005, .0008], len(hours) // 5)
    market = regime + rng.normal(0, .003, len(hours))
    returns = rng.normal(0, .006, (len(hours), len(symbols))) + market[:, None] / 2
    returns[:, 0] = market
    close = pd.DataFrame(100 * np.exp(np.cumsum(returns, axis=0)), index=hours, columns=symbols)
    funding = pd.DataFrame(
        rng.normal(0, .00004, close.shape) + np.linspace(-.0001, .0001, len(symbols)),
        index=hours, columns=symbols,
    )
    btc = close[["BTC"]]
    hourly_cost = dict.fromkeys(close, PERP_COST)
    first = Market(close, _trend, {"high": close * 1.002, "low": close * .998, "btc": btc},
                   funding, hourly_cost, "h")
    second = Market(close, _carry, {"forecast": funding.rolling(24).sum()}, funding, hourly_cost, "h",
                    atomic_book=True)
    daily = close.reindex(days)
    paid = funding.groupby((hours - pd.Timedelta(nanoseconds=1)).normalize() + DAY).sum().reindex(days)
    basis = .012 + .02 * np.sin(np.arange(len(days))[:, None] / 7 + np.arange(len(symbols)))
    spot = daily / (1 + basis)
    paired = pd.concat([spot.add_prefix("S:"), daily.add_prefix("P:")], axis=1)
    pair_costs = dict.fromkeys(spot.add_prefix("S:"), SPOT_COST) | dict.fromkeys(daily.add_prefix("P:"), PERP_COST)
    third = Market(paired, _basis, {"carry": paid.shift(1)}, paid.add_prefix("P:"), pair_costs,
                   required_legs=tuple((f"S:{s}", f"P:{s}") for s in symbols))
    iv = pd.DataFrame(
        80 + 28 * np.sin(np.arange(len(days))[:, None] / 17 + np.arange(2)),
        index=days, columns=["BTC", "ETH"],
    )
    variance_marks = 100 * np.exp(np.cumsum(rng.normal(0, .03, iv.shape), axis=0))
    fourth, _ = _make_variance_market(spot, iv, pd.DataFrame(variance_marks, index=days, columns=iv.columns))
    unlock = daily.copy() * 0
    for i, symbol in enumerate(symbols):
        unlock.loc[days[15 + i::24], symbol] = .05
    supply = (1 + unlock).cumprod()
    announced = pd.concat([unlock.shift(-i, fill_value=0) for i in range(1, 8)]).groupby(level=0).max()
    # Fixture notices are stipulated public at the beginning of each -7d window.
    fifth = Market(daily, _unlocks, {"supply": supply, "btc": daily[["BTC"]], "announced": announced},
                   paid, hourly_cost)
    macro = daily.iloc[:, :8].copy()
    macro.columns = ["SPY", "EEM", "EWJ", "TLT", "GLD", "USO", "CPER", "FXY"]
    sixth = _momentum_market(macro, None, dict.fromkeys(macro, ETF_COST), set(macro))
    tradfi = daily.iloc[:, :6].copy()
    tradfi.columns = ["AAPL", "AMZN", "GOOGL", "CL", "COPPER", "PAXG"]
    tradfi_paid = paid.iloc[:, :5].copy()
    tradfi_paid.columns = tradfi.columns[:5]
    seventh = _momentum_market(tradfi, tradfi_paid, dict.fromkeys(tradfi, HIP3_COST), {"PAXG"})
    eighth = Market(close, _residual, funding=funding, costs=hourly_cost, interval="h", atomic_book=True)
    events = {"spot": [], "perp": []}
    for i, start in enumerate(range(24 * 5, len(hours) - 52, 24 * 6)):
        symbol = symbols[i % len(symbols)]
        px = close[symbol].iloc[start:start + 50]
        age = np.arange(len(px), dtype=float)
        is_delist = i % 2 == 1
        events["perp" if is_delist else "spot"].append(pd.DataFrame({
            "close": px, "listing_age": np.nan if is_delist else age,
            "delist_hours": 51 - age if is_delist else np.nan,
            "forecast": .0008 if is_delist else np.nan,
            "funding": funding[symbol].reindex(px.index),
        }))
    ninth = _event_markets(events)
    skew = pd.DataFrame(
        np.sin(np.arange(len(days))[:, None] / 6 + np.arange(len(symbols))) * .3,
        index=days, columns=symbols,
    )
    tenth = Market(daily, _depth, {"skew": skew, "funding": paid}, paid, hourly_cost)
    models = [[first], [second], [third], [fourth], [fifth], [sixth], [seventh], [eighth], ninth, [tenth]]
    return [
        Sleeve(model, ["deterministic_fixture"], "Deterministic, multi-regime CI evidence.",
               {"structural_yield": _structural_yield()} if i == 9 else {})
        for i, model in enumerate(models)
    ], daily["BTC"]


def _digest(data):
    raw = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return sha256(raw).hexdigest()


def _frame_digest(frame):
    array = frame.to_numpy(dtype="<f8", copy=True)
    array[np.isnan(array)] = np.nan
    array[array == 0] = 0
    digest = sha256(frame.index.asi8.astype("<i8").tobytes())
    digest.update(json.dumps(list(frame.columns)).encode())
    digest.update(array.tobytes())
    return digest.hexdigest()


def _shuffle_suffix(frame, cut, seed):
    if frame.empty:
        return frame
    shuffled = frame.copy()
    values = shuffled.iloc[cut:].to_numpy(copy=True)
    rng = np.random.default_rng(seed)
    for col in range(values.shape[1]):
        finite = np.flatnonzero(np.isfinite(values[:, col]))
        values[finite, col] = rng.permutation(values[finite, col])
        # A deterministic price/feature shock also perturbs constant inputs.
        if len(finite) == 1 or (len(finite) and np.ptp(values[finite, col]) == 0):
            values[finite, col] *= 1.37
    shuffled.iloc[cut:] = values
    return shuffled


def _prove(market, target):
    cut = len(target) * 2 // 3
    base = _frame_digest(target.iloc[:cut])
    changed_close = _shuffle_suffix(market.close, cut, 3517)
    changed_inputs = {
        name: _shuffle_suffix(frame.astype(float), cut, 3518 + j)
        for j, (name, frame) in enumerate(market.inputs.items())
    }
    after = market.signal(changed_close, **changed_inputs)
    shuffled = _frame_digest(after.iloc[:cut])
    # A deliberately leaky centered decision reads the next observable mark.
    leaky_before = _frame_digest(market.close.shift(-1).iloc[:cut])
    leaky_after = _frame_digest(changed_close.shift(-1).iloc[:cut])
    # For sparse inputs, the first future row may be entirely empty.
    if leaky_before == leaky_after:
        valid = np.flatnonzero(market.close.notna().any(axis=1).to_numpy())
        midpoint = len(valid) // 2
        if len(valid) > 1 and valid[midpoint] > 0:
            edge = valid[midpoint]
            shocked = market.close.copy()
            shocked.iloc[edge] *= 1.37
            leaky_before = _frame_digest(market.close.shift(-1).iloc[:edge])
            leaky_after = _frame_digest(shocked.shift(-1).iloc[:edge])
    return {
        "prefix_rows": cut, "prefix_sha256": base, "shuffled_prefix_sha256": shuffled,
        "passed": base == shuffled, "negative_control_detected": leaky_before != leaky_after,
        "negative_control_prefix_sha256": leaky_before,
        "negative_control_shuffled_prefix_sha256": leaky_after,
    }


def _coverage(frame):
    count = frame.count()
    return {"bar_count": int(count.sum()), "symbols_count": int(count.gt(0).sum()),
            "first": frame.index.min(), "last": frame.index.max()}


def _split(index):
    split = int(len(index) * .60)
    if split == 0:
        return index[:0], index[:0]
    cutoff = index[split - 1] + PURGE_DAYS * DAY
    return index[:split], index[index > cutoff]


def _sharpe(series):
    risk = series.std()
    if len(series) < 2 or not math.isfinite(risk) or risk <= 0:
        return None
    return float(series.mean() / risk * math.sqrt(365))


def _dec(value):
    return Decimal(str(value))


def _rounded(value, places="0.000001"):
    if value is None:
        return None
    number = _dec(value)
    return float(number.quantize(Decimal(places))) if number.is_finite() else None


def _decimal_path(series):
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


METRICS = (
    "full_sharpe", "is_sharpe", "oos_sharpe", "sortino", "cagr_pct", "max_dd_pct", "calmar",
    "win_rate_pct", "profit_factor", "cost_stress_2x_sharpe", "corr_to_btc", "dsr", "pbo",
)


def _metrics(net, stressed, btc):
    if net.empty:
        return dict.fromkeys(METRICS), False
    ins, oos = _split(net.index)
    full = _sharpe(net)
    downside = np.sqrt(net.clip(upper=0).pow(2).mean())
    joint = pd.concat([net, btc], axis=1, join="inner").dropna()
    corr = joint.iloc[:, 0].corr(joint.iloc[:, 1]) if len(joint) > 2 and joint.std().gt(0).all() else None
    return {
        "full_sharpe": _rounded(full), "is_sharpe": _rounded(_sharpe(net.loc[ins])),
        "oos_sharpe": _rounded(_sharpe(net.loc[oos])),
        "sortino": _rounded(net.mean() * math.sqrt(365) / downside) if downside > 0 else None,
        **_decimal_path(net), "cost_stress_2x_sharpe": _rounded(_sharpe(stressed)),
        "corr_to_btc": _rounded(corr),
        "dsr": _rounded(deflated_sharpe(net, REGISTRY_TRIALS + len(VERTICALS), FIRM_VAR_SR)) if full is not None else None,
        "pbo": None,
        "development_days": len(ins), "oos_days": len(oos), "purge_days": PURGE_DAYS,
        "is_end_utc": _iso(ins[-1]) if len(ins) else None,
        "oos_start_utc": _iso(oos[0]) if len(oos) else None,
    }, len(net) >= MIN_DAYS and len(oos) >= 14


def _suite_pbo(panel):
    n_days, count = panel.shape
    if n_days < MIN_DAYS or count < 2:
        return None
    blocks = np.array_split(np.arange(n_days), 8)
    data = panel.to_numpy()
    below, total = 0, 0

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
            "common_days": n_days, "eligible_configurations": count}


def _verdict(metrics, enough, fills, missing, proof, baseline):
    if not enough:
        return "INSUFFICIENT_REAL_BARS"
    if not fills or not proof:
        return "FAIL_NEGATIVE_OR_COST_DRAG"
    full = metrics["full_sharpe"]
    oos = metrics["oos_sharpe"]
    stress = metrics["cost_stress_2x_sharpe"]
    if full is None or oos is None or stress is None or min(full, oos, stress) <= 0:
        return "FAIL_NEGATIVE_OR_COST_DRAG"
    if (not missing and fills >= 100 and oos >= .5 and metrics["dsr"] >= .90 and
            metrics["profit_factor"] is not None and metrics["profit_factor"] > 1.2 and
            baseline is not None and baseline <= 0):
        return "PASS_STRONG_ALPHA"
    if not missing and oos >= .5 and metrics["is_sharpe"] is not None and metrics["is_sharpe"] > 0:
        return "PROMISING_POSITIVE_OOS"
    return "BORDERLINE_SHADOW"


def _daily(series, compound=True):
    if series.empty:
        return pd.Series(index=pd.DatetimeIndex([]), dtype=float)
    date = (series.index - pd.Timedelta(nanoseconds=1)).normalize()
    if compound:
        return (1 + series).groupby(date).prod() - 1
    return series.groupby(date).sum()


def _shuffle_control(execution, market):
    # Randomize the occurrence of target rows relative to returns and charge
    # turnover on the resulting placebo positions.
    marks = market.close
    values = _returns(marks.ffill()).fillna(0).to_numpy()
    weights = execution.to_numpy()
    rng = np.random.default_rng(3535)
    permuted = weights[rng.permutation(len(weights))]
    funding = market.funding.reindex_like(marks).fillna(0).to_numpy() if market.funding is not None else 0
    leg_costs = np.array([float(market.costs[c]) for c in marks])
    turnover = np.abs(np.diff(permuted, axis=0, prepend=np.zeros((1, len(leg_costs)))))
    return pd.Series((permuted * (values - funding) - turnover * leg_costs).sum(axis=1), index=marks.index)


def _market_results(market):
    if market.close.empty:
        return None
    target = market.signal(market.close, **market.inputs).reindex_like(market.close)
    proof = _prove(market, target)
    result = _execute(market.close, target, market.funding, market.costs, market.interval,
                      market.cohorts, market.required_legs, market.atomic_book)
    control = _shuffle_control(target.shift(2, fill_value=0), market) if market.cohorts is None else None
    return result, proof, control


def _blend(series, shared=False):
    if not series:
        return pd.Series(index=pd.DatetimeIndex([]), dtype=float)
    frame = pd.concat(series, axis=1, join="inner" if shared else "outer").sort_index()
    return frame.fillna(0).mean(axis=1)


def _calendar(returns, end):
    if returns.empty:
        return returns
    dates = pd.date_range(returns.index[0], min(returns.index[-1], end), freq="D")
    return returns.reindex(dates, fill_value=0)


def _summarize(sleeve, metadata, origin, btc, end):
    identifier, name, category = metadata
    parts, stress, controls, proofs = [], [], [], []
    bars = fills = missing = unpriced = 0
    first, last = [], []
    symbols = set()
    turnover = fees = ZERO
    for market in sleeve.markets:
        cutoff = end + DAY if end < pd.Timestamp.max.normalize() else end
        market = replace(
            market, close=market.close.loc[:cutoff],
            inputs={key: frame.loc[:cutoff] for key, frame in market.inputs.items()},
            cohorts=market.cohorts.loc[:cutoff] if market.cohorts is not None else None,
        )
        outcome = _market_results(market)
        if outcome is None:
            continue
        result, proof, control = outcome
        proofs.append(proof)
        index = market.close.dropna(how="all").index
        if len(index):
            first.append(index[0])
            last.append(index[-1])
        available = market.close.count()
        bars += int(available.sum())
        symbols.update(col for col in available[available.gt(0)].index)
        fills += int(result.fills.sum())
        missing += result.funded_bars_missing
        unpriced += result.unpriced_event_exits
        parts.append(_daily(result.net))
        stress.append(_daily(result.stress))
        if control is not None:
            controls.append(_daily(control))
        for key, amount in result.turnover.sum().items():
            units = _dec(amount)
            turnover += units
            fees += units * market.costs[key]
    if not proofs and sleeve.diagnostic is not None and sleeve.diagnostic.close.notna().any().any():
        diagnostic = sleeve.diagnostic
        proofs.append(_prove(diagnostic, diagnostic.signal(diagnostic.close, **diagnostic.inputs)))
    net = _calendar(_blend(parts), end)
    stressed = _calendar(_blend(stress), end)
    metrics, enough = _metrics(net, stressed, btc)
    baseline = _rounded(_sharpe(_calendar(_blend(controls), end)))
    good_proof = bool(proofs) and all(p["passed"] and p["negative_control_detected"] for p in proofs)
    verdict = _verdict(metrics, enough, fills, missing + unpriced, good_proof, baseline)
    coverage = sleeve.coverage
    bar_count = coverage.get("bar_count", bars) if not bars or identifier.startswith("V09") else bars
    count = coverage.get("symbols_count", len(symbols)) if not bars or identifier.startswith("V09") else len(symbols)
    daily_rows = [(date.date().isoformat(), _rounded(ret, "0.0000000001")) for date, ret in net.items()]
    divisor = Decimal(max(len(parts), 1))
    details = {key: value for key, value in sleeve.details.items() if key != "structural_yield"}
    output = {
        "vertical_id": identifier, "human_name": name, "category": category,
        "data_provenance": origin,
        "datasets_used": sleeve.datasets, "symbols_count": count, "bar_count": bar_count,
        "start_utc": _iso(min(first) if first else coverage.get("first", pd.NaT)),
        "end_utc": _iso(max(last) if last else coverage.get("last", pd.NaT)),
        **metrics, "trade_count": fills, "verdict": verdict,
        "plain_english_summary": sleeve.description,
        "daily_returns": daily_rows,
        "daily_returns_compact": [[date, _rounded(_dec(ret) * BPS, "0.000001")] for date, ret in daily_rows],
        "costs": {"turnover_capital_units": str((turnover / divisor).quantize(Decimal("0.00000001"))),
                  "execution_cost_capital_units": str((fees / divisor).quantize(Decimal("0.00000001"))),
                  "per_leg_cost_bps": sorted({str(cost * BPS) for m in sleeve.markets for cost in m.costs.values()}),
                  "missing_funding_leg_bars": missing, "unpriced_event_exits": unpriced},
        "observations": details,
        "shuffled_labels_control_sharpe": baseline,
        "psr": _rounded(probabilistic_sharpe(net)) if enough and metrics["full_sharpe"] is not None else None,
    }
    if "structural_yield" in sleeve.details:
        output["structural_yield"] = sleeve.details["structural_yield"]
    return output, net, stressed, proofs


DATA_FAMILIES = (
    "live_hl", "h1_fresh", "funding", "binance_spot", "binance_bvol", "unlocks",
    "etf", "etf_live", "xyz", "binance_tradfi", "live_paxg", "listing_long", "futures_delist", "depth",
)


def _has_real_data(root):
    return any(next((root / name).rglob(ext), None) is not None
               for name in DATA_FAMILIES for ext in ("*.parquet", "*.csv"))


def build_max_profit_verticals_snapshot(data_dir: Path | None = None, now_ms: int | None = None) -> dict:
    """Build a deterministic, JSON-compatible desk report from offline inputs."""
    root = Path(data_dir) if data_dir is not None else Path(__file__).resolve().parents[1] / "data"
    until = pd.Timestamp(now_ms, unit="ms") if now_ms is not None else pd.Timestamp.now(tz="UTC").tz_convert(None)
    real = _has_real_data(root)
    origin = LOCAL if real else FIXTURE
    sleeves, btc = _real_sleeves(root, until) if real else _fixture_sleeves()
    btc = _daily(btc.pct_change(fill_method=None).dropna())
    rows, net_parts, stress_parts, proofs = [], {}, {}, {}
    end = until.normalize() - DAY if real else pd.Timestamp.max.normalize()
    for sleeve, metadata in zip(sleeves, VERTICALS):
        row, net, stress, proof = _summarize(sleeve, metadata, origin, btc, end)
        rows.append(row)
        proofs[row["vertical_id"]] = proof
        if row["verdict"] != "INSUFFICIENT_REAL_BARS" and row["full_sharpe"] is not None:
            net_parts[row["vertical_id"]] = net
            stress_parts[row["vertical_id"]] = stress
    eligible = [r for r in rows if r["vertical_id"] in net_parts]
    aligned = pd.concat(net_parts, axis=1, join="inner").dropna() if net_parts else pd.DataFrame()
    pbo = _suite_pbo(aligned)
    for row in eligible:
        row["pbo"] = _rounded(pbo["probability"]) if pbo else None
    out_of_sample = [r for r in eligible if r["oos_sharpe"] is not None]
    correlated = [r for r in eligible if r["corr_to_btc"] is not None]
    best = max(out_of_sample, key=lambda r: r["oos_sharpe"], default={})
    diverse = min(correlated, key=lambda r: abs(r["corr_to_btc"]), default={})
    combined = _blend(list(net_parts.values()), shared=True)
    combined_stats, _ = _metrics(combined, _blend(list(stress_parts.values()), shared=True), btc)
    combined_stats["pbo"] = _rounded(pbo["probability"]) if pbo else None
    all_proofs = [proof for results in proofs.values() for proof in results]
    snapshot = {
        "schema": "apex.max_profit_verticals.v1", "target_control_center_version": "21.15.0",
        "data_origin": origin, "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE, "execution_mode": EXECUTION_MODE, "viewer_safe": True,
        "verticals": rows,
        "summary": {
            "counts_by_verdict": {label: sum(r["verdict"] == label for r in rows)
                                  for label in sorted({r["verdict"] for r in rows})},
            "best_oos_vertical": best.get("vertical_id"),
            "most_uncorrelated_vertical": diverse.get("vertical_id"),
            "total_symbols_scanned": sum(r["symbols_count"] for r in rows),
            "total_bars_processed": sum(r["bar_count"] for r in rows),
            "dsr_trials": REGISTRY_TRIALS + len(VERTICALS),
            "pbo_scope": "Cross-sleeve selection on common scored dates; the same statistic applies to each included candidate.",
            "pbo_cscv": pbo,
            "combined_equal_all_verticals": {
                **combined_stats, "vertical_ids": list(net_parts), "common_days": len(combined),
                "weighting": "Fixed equal weight over every measurable sleeve on common dates.",
            },
            "trade_count_definition": "Executed leg changes, including entries, exits and resizes.",
            "win_rate_profit_factor_definition": "Statistics on net daily sleeve returns.",
            "research_status": "Exploratory evaluation of fixed rules. OOS ranking is descriptive.",
        },
        "causality_proof": {
            "passed": bool(all_proofs) and all(p["passed"] for p in all_proofs),
            "negative_control_detected": bool(all_proofs) and all(p["negative_control_detected"] for p in all_proofs),
            "prefix_sha256": _digest([p["prefix_sha256"] for p in all_proofs]),
            "shuffled_prefix_sha256": _digest([p["shuffled_prefix_sha256"] for p in all_proofs]),
            "by_vertical": proofs,
        },
    }
    snapshot["snapshot_sha256"] = _digest(snapshot)
    return snapshot
