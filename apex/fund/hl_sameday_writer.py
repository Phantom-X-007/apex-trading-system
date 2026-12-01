"""Pure Lane A intraday same-day carry target writer (`carry_sameday`, HL_EDGE #137).

Builds ``state/fund/hl_shadow/hl_core_sameday_targets.json`` in the exact schema
read by ``apex.live.mainnet.carry_targets`` and ``apex.live.hl_core_exec`` /
``apex.live.stack_exec``, replacing the day-late Binance premium archive lag
(``shift(1)``) with causal same-day Binance funding (``lag = 0``, ~24h fresher).

Posture & invariants
--------------------
- Strictly ``PAPER_SHADOW_ONLY = True`` and ``LIVE_ORDER_CAPABLE = False``.
- Pure signal/weight computation functions are completely separated from I/O
  (``docs/GROUND_TRUTH.md`` §0 & §6), use exact ``decimal.Decimal`` math for
  portfolio weights/scaling/gross/hedge sizing, and never import ``apex.live``,
  ``apex.desk.execution``, keys, or network clients.
- Strictly causal: computing targets at UTC timestamp ``T`` uses ONLY daily
  bars with ``bar_close_utc = bar_open_utc + 24h <= T`` and ``predictedFundings``
  reads with ``read_at <= T`` and ``settle <= T`` (mechanically proven via
  ``run_causal_prefix_proof`` lookahead-shuffling ``prefix_sha256``).
- Fail-closed on missing, stale (``> 48h``), future-dated, unsorted, duplicate,
  non-positive price, negative volume, ``NaN``/``Inf``, or under-populated
  inputs, and refuses writing anywhere under ``state/mainnet/``.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import math
import os
import tempfile
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

import numpy as np
import pandas as pd

# --------------------------------------------------------------------------- module posture (Lane A)
PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
SCHEMA = "apex.hl_core_sameday_targets.v1"

DEFAULT_OUTPUT_PATH = Path("state/fund/hl_shadow/hl_core_sameday_targets.json")
DEFAULT_LIVE_ROOT = Path("data/hl/live")
DEFAULT_VENUES_ROOT = Path("data/venues/funding/hyperliquid")
DEFAULT_CARRY_DAILY_PATH = Path("state/fund/hl_shadow/carry_daily.parquet")

# --------------------------------------------------------------------------- carry constants (HL_EDGE #137 / hl_shadow)
TOP = 50
FLOOR_USD = Decimal("500000")
RISK_UNIT = Decimal("0.01")
MIN_NAMES = 15
SIGNAL_WINDOW_DAYS = 7
SIGNAL_MIN_PERIODS = 5
SAMEDAY_MIN_RECORDED_DAYS = 7
ADV_WINDOW_DAYS = 30
ADV_MIN_PERIODS = 10
VOL_WINDOW_DAYS = 30
VOL_MIN_PERIODS = 10
SCALE_LOOKBACK_DAYS = 90
SCALE_MIN_LIVE_DAYS = 30
TARGET_VOL = Decimal("0.10")
SLEEVE_SCALE_FALLBACK = Decimal("3.46")
SLEEVE_SCALE_MAX = Decimal("25.0")
CORE_CAPITAL = Decimal("1.5")
HYPE_ENTER_ANN = Decimal("0.055")
HYPE_LEAVE_ANN = Decimal("0.0")
HYPE_LOOKBACK_HOURS = 24 * 7
MAX_LEAD_H = Decimal("2")
BINANCE_DEFAULT_INTERVAL_H = 8
DEFAULT_MAX_DATA_AGE_H = Decimal("48")

MONDAY_DAYS: Tuple[int, ...] = (0,)
SEVEN_TRANCHE_DAYS: Tuple[int, ...] = (0, 1, 2, 3, 4, 5, 6)

WEIGHT_QUANT = Decimal("0.00001")
GROSS_QUANT = Decimal("0.0001")
STAT_QUANT = Decimal("0.000001")
_MAX_ABS_DEC = Decimal("1e15")
PRED_COLS = ["read_at", "coin", "rate", "settle", "interval_h"]


# =========================================================================== pure exact helpers
def to_finite_decimal(val: object, field: str = "value") -> Decimal:
    """Convert a numeric value to an exact finite Decimal; fail closed on bool/None/NaN/Inf/overflow."""
    if isinstance(val, bool) or val is None:
        raise ValueError(f"invalid {field}: {val!r}")
    if isinstance(val, Decimal):
        d = val
    elif isinstance(val, (int, np.integer)):
        d = Decimal(int(val))
    elif isinstance(val, (float, np.floating)):
        xf = float(val)
        if not math.isfinite(xf):
            raise ValueError(f"non-finite {field}: {val!r}")
        d = Decimal(repr(xf))
    elif isinstance(val, str):
        s = val.strip()
        if not s:
            raise ValueError(f"empty {field}")
        try:
            d = Decimal(s)
        except InvalidOperation:
            raise ValueError(f"malformed {field}: {val!r}") from None
    else:
        raise ValueError(f"unsupported type for {field}: {type(val).__name__}")
    if not d.is_finite():
        raise ValueError(f"non-finite {field}: {val!r}")
    if d.copy_abs() > _MAX_ABS_DEC:
        raise ValueError(f"out-of-range {field}: {val!r}")
    return d


def _quantize_dec(d: Decimal, quantum: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = 50
        q = d.quantize(quantum, rounding=ROUND_HALF_EVEN)
    return Decimal(0).quantize(quantum) if q == 0 else q


def _dec_str(d: Decimal, quantum: Decimal = STAT_QUANT) -> str:
    return format(_quantize_dec(d, quantum), "f")


def parse_utc_naive(ts: object, field: str = "timestamp") -> pd.Timestamp:
    """Parse a timestamp into a naive UTC pd.Timestamp; fail closed on NaT/None/malformed."""
    if ts is None or isinstance(ts, bool):
        raise ValueError(f"missing {field}")
    try:
        t = pd.Timestamp(ts)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid {field}: {ts!r}") from exc
    if pd.isna(t):
        raise ValueError(f"NaT {field}")
    if t.tzinfo is not None:
        t = t.tz_convert("UTC").tz_localize(None)
    return t


def _iso_utc(ts: pd.Timestamp) -> str:
    t = parse_utc_naive(ts, "timestamp")
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_datetime_index(index: pd.Index, name: str) -> pd.DatetimeIndex:
    if not isinstance(index, pd.DatetimeIndex):
        raise TypeError(f"{name}: index must be a DatetimeIndex")
    if index.tz is not None:
        idx = index.tz_convert("UTC").tz_localize(None)
    else:
        idx = index
    if idx.isna().any():
        raise ValueError(f"{name}: index contains NaT")
    if not idx.is_monotonic_increasing:
        raise ValueError(f"{name}: index is not sorted")
    if idx.has_duplicates:
        raise ValueError(f"{name}: index has duplicate timestamps")
    return idx


def validate_daily_frame(
    df: pd.DataFrame,
    name: str,
    *,
    allow_nan: bool = True,
    require_positive: bool = False,
    require_nonnegative: bool = False,
) -> pd.DataFrame:
    """Fail-closed validation and canonical column ordering for a daily numeric DataFrame."""
    if not isinstance(df, pd.DataFrame):
        raise TypeError(f"{name}: expected DataFrame, got {type(df).__name__}")
    if df.columns.has_duplicates:
        raise ValueError(f"{name}: duplicate column names")
    idx = _normalize_datetime_index(df.index, name)
    cols = sorted(str(c) for c in df.columns)
    out = df.copy()
    out.index = idx
    out.columns = [str(c) for c in out.columns]
    out = out.reindex(columns=cols)
    try:
        arr = out.to_numpy(dtype=np.float64)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name}: non-numeric values present") from exc
    if np.isinf(arr).any():
        raise ValueError(f"{name}: infinite value detected")
    if not allow_nan and np.isnan(arr).any():
        raise ValueError(f"{name}: NaN value detected")
    finite = arr[np.isfinite(arr)]
    if require_positive and (finite <= 0.0).any():
        raise ValueError(f"{name}: non-positive value detected")
    if require_nonnegative and (finite < 0.0).any():
        raise ValueError(f"{name}: negative value detected")
    return out


def filter_causal_daily(df: pd.DataFrame, as_of_utc: pd.Timestamp, name: str = "frame") -> pd.DataFrame:
    """Keep ONLY closed daily bars whose close (bar_open_utc + 24h) is <= as_of_utc."""
    cutoff = parse_utc_naive(as_of_utc, "as_of_utc")
    idx = _normalize_datetime_index(df.index, name)
    closed_mask = (idx + pd.Timedelta(days=1)) <= cutoff
    return df.loc[closed_mask]


def data_age_hours_decimal(as_of_date: str, as_of_utc: pd.Timestamp) -> Decimal:
    """Exact Decimal hours elapsed since the daily bar's UTC close (as_of + 1 day)."""
    t = parse_utc_naive(as_of_utc, "as_of_utc")
    bar_close = parse_utc_naive(as_of_date, "as_of") + pd.Timedelta(days=1)
    delta_us = int((t - bar_close).total_seconds() * 1_000_000)
    with localcontext() as ctx:
        ctx.prec = 28
        return Decimal(delta_us) / Decimal(3_600_000_000)


# =========================================================================== pure prediction aggregation
def _parse_prediction_rows(predictions: Union[pd.DataFrame, Sequence[Mapping[str, object]]]) -> pd.DataFrame:
    """Normalize prediction rows into PRED_COLS; fail closed on non-finite rates."""
    if isinstance(predictions, pd.DataFrame):
        if not len(predictions):
            return pd.DataFrame(columns=PRED_COLS)
        df = predictions.copy()
        rename = {}
        if "symbol" in df.columns and "coin" not in df.columns:
            rename["symbol"] = "coin"
        if "bin_rate" in df.columns and "rate" not in df.columns:
            rename["bin_rate"] = "rate"
        if "bin_next_ms" in df.columns and "settle" not in df.columns:
            rename["bin_next_ms"] = "settle"
        if "bin_interval_h" in df.columns and "interval_h" not in df.columns:
            rename["bin_interval_h"] = "interval_h"
        if rename:
            df = df.rename(columns=rename)
        missing = [c for c in ("read_at", "coin", "rate", "settle") if c not in df.columns]
        if missing:
            raise ValueError(f"predictions missing required columns: {', '.join(missing)}")
        if "interval_h" not in df.columns:
            df["interval_h"] = np.nan
        rows = df[["read_at", "coin", "rate", "settle", "interval_h"]].to_dict("records")
    else:
        rows = list(predictions)

    parsed: List[Tuple[pd.Timestamp, str, Decimal, pd.Timestamp, Optional[int]]] = []
    for i, r in enumerate(rows):
        if not isinstance(r, Mapping):
            raise ValueError(f"prediction row {i}: expected mapping")
        raw_rate = r.get("rate") if "rate" in r else r.get("bin_rate")
        raw_settle = r.get("settle") if "settle" in r else r.get("bin_next_ms")
        raw_coin = r.get("coin") if "coin" in r else r.get("symbol")
        raw_read = r.get("read_at")
        if raw_rate is None or raw_settle is None or raw_coin is None or raw_read is None:
            continue
        if isinstance(raw_rate, float) and math.isnan(raw_rate):
            raise ValueError(f"prediction row {i}: NaN rate")
        rate_d = to_finite_decimal(raw_rate, f"prediction[{i}].rate")
        read_at = parse_utc_naive(raw_read, f"prediction[{i}].read_at")
        if isinstance(raw_settle, (int, np.integer, float, np.floating)) and not isinstance(raw_settle, bool):
            ms = to_finite_decimal(raw_settle, f"prediction[{i}].settle")
            settle = pd.Timestamp(int(ms), unit="ms")
        else:
            settle = parse_utc_naive(raw_settle, f"prediction[{i}].settle")
        coin = str(raw_coin).strip()
        if not coin:
            raise ValueError(f"prediction row {i}: empty coin")
        raw_h = r.get("interval_h") if "interval_h" in r else r.get("bin_interval_h")
        interval_h: Optional[int] = None
        if raw_h is not None and not (isinstance(raw_h, float) and math.isnan(raw_h)):
            hd = to_finite_decimal(raw_h, f"prediction[{i}].interval_h")
            if hd <= 0 or hd != hd.to_integral_value() or 24 % int(hd) != 0:
                raise ValueError(f"prediction row {i}: invalid interval_h {raw_h!r}")
            interval_h = int(hd)
        parsed.append((read_at, coin, rate_d, settle, interval_h))

    if not parsed:
        return pd.DataFrame(columns=PRED_COLS)
    return pd.DataFrame(parsed, columns=PRED_COLS)


def aggregate_predicted_daily_causal(
    predictions: Union[pd.DataFrame, Sequence[Mapping[str, object]]],
    as_of_utc: pd.Timestamp,
    *,
    max_lead_h: Decimal = MAX_LEAD_H,
) -> Tuple[pd.DataFrame, Optional[pd.Timestamp]]:
    """Aggregate recorded Binance predictedFundings into exact closed-day sums at causal cutoff ``as_of_utc``.

    Strictly drops every row with ``read_at > as_of_utc`` or ``settle > as_of_utc``
    and keeps only UTC days whose daily bar has closed (``day + 24h <= as_of_utc``)
    and whose full settlement count (``24 / interval_h``) was observed within
    ``max_lead_h`` before each settlement.
    """
    cutoff = parse_utc_naive(as_of_utc, "as_of_utc")
    lead_d = to_finite_decimal(max_lead_h, "max_lead_h")
    if lead_d <= 0:
        raise ValueError("max_lead_h must be positive")
    lead_td = pd.Timedelta(seconds=float(lead_d * Decimal(3600)))

    pred = _parse_prediction_rows(predictions)
    if not len(pred):
        return pd.DataFrame(), None

    # Strict causal filter: nothing observed or settling after cutoff can ever enter.
    causal = pred[(pred["read_at"] <= cutoff) & (pred["settle"] <= cutoff)]
    if not len(causal):
        return pd.DataFrame(), None

    # Keep last read before each (coin, settle) within max_lead_h.
    valid = causal[(causal["read_at"] < causal["settle"]) & ((causal["settle"] - causal["read_at"]) <= lead_td)]
    if not len(valid):
        return pd.DataFrame(), None

    settled = (
        valid.sort_values(["coin", "settle", "read_at"], kind="mergesort")
        .groupby(["coin", "settle"], as_index=False)
        .last()[PRED_COLS]
    )
    settled["day"] = settled["settle"].dt.floor("D")
    # Keep only closed UTC days (bar_close_utc = day + 24h <= cutoff).
    settled = settled[(settled["day"] + pd.Timedelta(days=1)) <= cutoff]
    if not len(settled):
        return pd.DataFrame(), None
    latest_read = pd.Timestamp(settled["read_at"].max())

    # Infer fallback spacing per coin from strictly causal settlements only.
    spacing: Dict[str, int] = {}
    for coin, grp in settled.groupby("coin"):
        gaps = grp["settle"].drop_duplicates().sort_values().diff().dropna() / pd.Timedelta(hours=1)
        if len(gaps):
            med = float(gaps.median())
            spacing[str(coin)] = int(med) if med > 0 and float(med).is_integer() and 24 % int(med) == 0 else BINANCE_DEFAULT_INTERVAL_H
        else:
            spacing[str(coin)] = BINANCE_DEFAULT_INTERVAL_H

    table: Dict[Tuple[pd.Timestamp, str], float] = {}
    for (coin, day), grp in settled.groupby(["coin", "day"]):
        ih_vals = [int(v) for v in grp["interval_h"].tolist() if v is not None and not (isinstance(v, float) and math.isnan(v))]
        h = ih_vals[-1] if ih_vals else spacing.get(str(coin), BINANCE_DEFAULT_INTERVAL_H)
        need = 24 // h if h > 0 and 24 % h == 0 else None
        if need is not None and len(grp) == need:
            day_sum = sum((to_finite_decimal(r, f"rate[{coin},{day}]") for r in grp["rate"]), Decimal(0))
            table[(pd.Timestamp(day), str(coin))] = float(day_sum)
        else:
            table[(pd.Timestamp(day), str(coin))] = float("nan")

    if not table:
        return pd.DataFrame(), latest_read

    ser = pd.Series(table, dtype=np.float64)
    ser.index = pd.MultiIndex.from_tuples(ser.index, names=["day", "coin"])
    daily = ser.unstack("coin").sort_index()
    daily = daily.reindex(columns=sorted(daily.columns))
    return daily, latest_read


# =========================================================================== pure carry signal & weights
def compute_sameday_signal(
    B: pd.DataFrame,
    *,
    membership: Optional[pd.DataFrame] = None,
    min_recorded_days: int = SAMEDAY_MIN_RECORDED_DAYS,
    window_days: int = SIGNAL_WINDOW_DAYS,
    min_periods: int = SIGNAL_MIN_PERIODS,
) -> pd.DataFrame:
    """HL_EDGE #137 same-day carry signal (lag = 0): minus exact 7-day Binance funding sum through day t.

    Strictly causal: day t uses ONLY rows in [t - window_days + 1 .. t]. No shift(1) lag.
    Blanked before the ``min_recorded_days``-th day with any recorded funding so the book
    never trades on a thin partial week.
    """
    if min_recorded_days < 1 or window_days < 1 or min_periods < 1 or min_periods > window_days:
        raise ValueError("invalid sameday signal window parameters")
    b_clean = validate_daily_frame(B, "binance_funding", allow_nan=True)
    if not len(b_clean) or not len(b_clean.columns):
        return pd.DataFrame(index=b_clean.index, columns=b_clean.columns, dtype=np.float64)

    n_rows, n_cols = b_clean.shape
    vals = b_clean.to_numpy(dtype=np.float64)
    out = np.full((n_rows, n_cols), np.nan, dtype=np.float64)

    # Identify warm-up day causally (count of recorded days up to row i).
    has_any = np.isfinite(vals).any(axis=1)
    recorded_so_far = np.cumsum(has_any.astype(np.int64))

    for i in range(n_rows):
        if recorded_so_far[i] < min_recorded_days:
            continue
        lo = max(0, i - window_days + 1)
        win = vals[lo : i + 1, :]
        for j in range(n_cols):
            col_slice = win[:, j]
            finite = col_slice[np.isfinite(col_slice)]
            if len(finite) >= min_periods:
                total = sum((Decimal(repr(float(x))) for x in finite), Decimal(0))
                out[i, j] = float(-total)

    sig = pd.DataFrame(out, index=b_clean.index, columns=b_clean.columns, dtype=np.float64)
    if membership is not None:
        m_clean = validate_daily_frame(membership.astype(float), "membership", allow_nan=True)
        m_aligned = m_clean.reindex(index=sig.index, columns=sig.columns).fillna(0.0).astype(bool)
        sig = sig.where(m_aligned)
    return sig


def compute_universe_mask(
    V: pd.DataFrame,
    *,
    top: int = TOP,
    floor_usd: Decimal = FLOOR_USD,
) -> pd.DataFrame:
    """Causal 30-day rolling ADV eligibility mask (top N by ADV and ADV >= floor_usd)."""
    if top < 1:
        raise ValueError("top must be >= 1")
    floor_d = to_finite_decimal(floor_usd, "floor_usd")
    if floor_d < 0:
        raise ValueError("floor_usd must be >= 0")
    v_clean = validate_daily_frame(V, "volume", allow_nan=True, require_nonnegative=True)
    adv = v_clean.fillna(0.0).rolling(ADV_WINDOW_DAYS, min_periods=ADV_MIN_PERIODS).mean()
    rk = adv.rank(axis=1, ascending=False)
    return (rk <= int(top)) & (adv >= float(floor_d))


def compute_balanced_sides(
    signal: pd.DataFrame,
    elig: pd.DataFrame,
    *,
    min_names: int = MIN_NAMES,
) -> pd.DataFrame:
    """Top-third long (+1), bottom-third short (-1), same count each side, flat below min_names."""
    if min_names < 3:
        raise ValueError("min_names must be >= 3")
    masked = signal.where(elig)
    n = masked.notna().sum(axis=1)
    k = (n // 3).where(n >= int(min_names), 0)
    up = masked.rank(axis=1, ascending=False, method="first")
    down = masked.rank(axis=1, ascending=True, method="first")
    sides = (up.le(k, axis=0).astype(np.float64) - down.le(k, axis=0).astype(np.float64)).where(masked.notna(), 0.0)
    return sides


def compute_carry_weights(
    signal: pd.DataFrame,
    P: pd.DataFrame,
    V: pd.DataFrame,
    *,
    rebalance_days: Tuple[int, ...] = MONDAY_DAYS,
    top: int = TOP,
    floor_usd: Decimal = FLOOR_USD,
    min_names: int = MIN_NAMES,
) -> pd.DataFrame:
    """Pure causal inverse-vol carry weights normalized in exact Decimal per day."""
    if not rebalance_days or any(not isinstance(d, int) or isinstance(d, bool) or d < 0 or d > 6 for d in rebalance_days):
        raise ValueError(f"invalid rebalance_days: {rebalance_days!r}")
    p_clean = validate_daily_frame(P, "prices", allow_nan=True, require_positive=True)
    v_clean = validate_daily_frame(V, "volume", allow_nan=True, require_nonnegative=True)
    s_clean = validate_daily_frame(signal, "signal", allow_nan=True)

    cols = sorted(p_clean.columns)
    idx = p_clean.index
    v_aligned = v_clean.reindex(index=idx, columns=cols)
    s_aligned = s_clean.reindex(index=idx, columns=cols)

    elig = compute_universe_mask(v_aligned, top=top, floor_usd=floor_usd)
    sides = compute_balanced_sides(s_aligned, elig, min_names=min_names)

    log_ret = np.log(p_clean).diff()
    dvol = log_ret.rolling(VOL_WINDOW_DAYS, min_periods=VOL_MIN_PERIODS).std()

    n_rows, n_cols = p_clean.shape
    sides_arr = sides.to_numpy(dtype=np.float64)
    dvol_arr = dvol.to_numpy(dtype=np.float64)
    tgt_arr = np.full((n_rows, n_cols), np.nan, dtype=np.float64)

    with localcontext() as ctx:
        ctx.prec = 50
        for i in range(n_rows):
            raw_row: Dict[int, Decimal] = {}
            risk_sum = Decimal(0)
            for j in range(n_cols):
                sd = sides_arr[i, j]
                dv = dvol_arr[i, j]
                if sd != 0.0 and math.isfinite(dv) and dv > 0.0:
                    dv_d = Decimal(repr(float(dv)))
                    raw_d = Decimal(int(round(sd))) / dv_d
                    raw_row[j] = raw_d
                    risk_sum += raw_d.copy_abs() * dv_d
            if risk_sum > 0:
                tgt_arr[i, :] = 0.0
                for j, raw_d in raw_row.items():
                    tgt_arr[i, j] = float((raw_d / risk_sum) * RISK_UNIT)

    target = pd.DataFrame(tgt_arr, index=idx, columns=cols, dtype=np.float64)
    tranches = [
        target.where(pd.Series(idx.dayofweek == day, index=idx), np.nan).ffill().fillna(0.0)
        for day in rebalance_days
    ]
    w = sum(tranches) / float(len(rebalance_days))
    # Forward causal delisting rule (HL_EDGE 95): zero only when today's price is missing.
    return w.where(p_clean.notna(), 0.0)


def compute_hype_sleeve_on(
    hype_hourly_funding: Optional[pd.Series],
    days_index: pd.DatetimeIndex,
    as_of_utc: pd.Timestamp,
    *,
    enter: Decimal = HYPE_ENTER_ANN,
    leave: Decimal = HYPE_LEAVE_ANN,
) -> bool:
    """Causal HYPE funding-sleeve on/off hysteresis matching ``hl_edge.carry_positions`` in exact Decimal."""
    if hype_hourly_funding is None or not len(hype_hourly_funding) or not len(days_index):
        return False
    if not isinstance(hype_hourly_funding, pd.Series):
        raise TypeError("hype_hourly_funding must be a pandas Series")
    cutoff = parse_utc_naive(as_of_utc, "as_of_utc")
    idx = _normalize_datetime_index(hype_hourly_funding.index, "hype_hourly_funding")
    s = hype_hourly_funding.copy()
    s.index = idx
    s = s.loc[s.index <= cutoff]
    if not len(s):
        return False
    arr = s.to_numpy(dtype=np.float64)
    if np.isinf(arr).any():
        raise ValueError("hype_hourly_funding: infinite value detected")

    # Compute exact rolling 168h annualized mean causally.
    ann_vals: List[Optional[Decimal]] = []
    ann_factor = Decimal(24 * 365)
    window_n = HYPE_LOOKBACK_HOURS
    with localcontext() as ctx:
        ctx.prec = 50
        for i in range(len(arr)):
            if i + 1 < window_n:
                ann_vals.append(None)
                continue
            win = arr[i - window_n + 1 : i + 1]
            if np.isnan(win).any():
                ann_vals.append(None)
                continue
            total = sum((Decimal(repr(float(x))) for x in win), Decimal(0))
            ann_vals.append((total / Decimal(window_n)) * ann_factor)

    ann_index = s.index
    state = False
    for d in days_index:
        cut = min(pd.Timestamp(d) + pd.Timedelta(hours=23), cutoff)
        pos = int(ann_index.searchsorted(cut, side="right")) - 1
        if pos >= 0 and ann_vals[pos] is not None:
            x = ann_vals[pos]
            assert x is not None
            if not state and x >= enter:
                state = True
            elif state and x < leave:
                state = False
    return state


def compute_causal_sleeve_scale(
    carry_net: Optional[pd.Series],
    as_of_utc: pd.Timestamp,
    *,
    fallback: Decimal = SLEEVE_SCALE_FALLBACK,
) -> Tuple[Decimal, str]:
    """Causal 10%-vol scale for the coming day from strictly closed realized sleeve returns."""
    fb = to_finite_decimal(fallback, "fallback_scale")
    if fb <= 0 or fb > SLEEVE_SCALE_MAX:
        raise ValueError(f"invalid fallback scale: {fallback!r}")
    if carry_net is None or not len(carry_net):
        return fb, "fallback_median"
    if not isinstance(carry_net, pd.Series):
        raise TypeError("carry_net must be a pandas Series")
    cutoff = parse_utc_naive(as_of_utc, "as_of_utc")
    idx = _normalize_datetime_index(carry_net.index, "carry_net")
    s = carry_net.copy()
    s.index = idx
    s = s.loc[(s.index + pd.Timedelta(days=1)) <= cutoff]
    arr = s.to_numpy(dtype=np.float64)
    if np.isinf(arr).any():
        raise ValueError("carry_net: infinite value detected")
    finite = arr[np.isfinite(arr)]
    if len(finite) < SCALE_MIN_LIVE_DAYS:
        return fb, "fallback_median"
    tail = finite[-SCALE_LOOKBACK_DAYS:]
    std = float(np.std(tail, ddof=1))
    if not math.isfinite(std) or std <= 0.0:
        return fb, "fallback_median"
    with localcontext() as ctx:
        ctx.prec = 50
        rv = Decimal(repr(std)) * Decimal(365).sqrt()
        scaled = TARGET_VOL / rv
        if scaled > SLEEVE_SCALE_MAX:
            scaled = SLEEVE_SCALE_MAX
    return scaled, "causal_90d_vol"


# =========================================================================== canonical seal & verification
def canonical_content_sha256(doc: Mapping[str, object]) -> str:
    """Deterministic SHA-256 over the canonical compact JSON excluding ``content_sha256``."""
    body = {k: v for k, v in doc.items() if k != "content_sha256"}
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def verify_sameday_targets(doc: object) -> bool:
    """Verify schema, Lane A posture, finite numeric bounds, HYPE hedge symmetry, and SHA-256 seal."""
    if not isinstance(doc, Mapping):
        return False
    if doc.get("schema") != SCHEMA:
        return False
    if doc.get("paper_shadow_only") is not True or doc.get("live_order_capable") is not False:
        return False
    if doc.get("execution_mode") != EXECUTION_MODE:
        return False
    as_of = doc.get("as_of")
    as_of_utc = doc.get("as_of_utc")
    if not isinstance(as_of, str) or not isinstance(as_of_utc, str):
        return False
    try:
        d_as_of = parse_utc_naive(as_of, "as_of")
        t_utc = parse_utc_naive(as_of_utc, "as_of_utc")
    except ValueError:
        return False
    if t_utc < d_as_of + pd.Timedelta(days=1):
        return False
    legs = doc.get("binance_sleeve_perps")
    if not isinstance(legs, Mapping) or not legs:
        return False
    gross_acc = Decimal(0)
    for coin, w in legs.items():
        if not isinstance(coin, str) or not coin.strip() or coin != coin.strip():
            return False
        if isinstance(w, bool) or not isinstance(w, (int, float)):
            return False
        try:
            wd = to_finite_decimal(w, f"weight[{coin}]")
        except ValueError:
            return False
        if wd == 0:
            return False
        gross_acc += wd.copy_abs()
    hype = doc.get("hype_sleeve")
    if not isinstance(hype, Mapping) or "spot_HYPE" not in hype or "perp_HYPE" not in hype:
        return False
    try:
        spot_d = to_finite_decimal(hype["spot_HYPE"], "hype_sleeve.spot_HYPE")
        perp_d = to_finite_decimal(hype["perp_HYPE"], "hype_sleeve.perp_HYPE")
        gross_d = to_finite_decimal(doc.get("binance_sleeve_gross"), "binance_sleeve_gross")
    except ValueError:
        return False
    if isinstance(hype["spot_HYPE"], bool) or isinstance(hype["perp_HYPE"], bool):
        return False
    if spot_d < 0 or perp_d > 0 or (spot_d + perp_d).copy_abs() > Decimal("0.00001"):
        return False
    if (gross_d - _quantize_dec(gross_acc, GROSS_QUANT)).copy_abs() > Decimal("0.0002"):
        return False
    digest = doc.get("content_sha256")
    if not isinstance(digest, str) or len(digest) != 64:
        return False
    try:
        expected = canonical_content_sha256(doc)
    except (TypeError, ValueError):
        return False
    return digest == expected


def build_sameday_targets(
    *,
    P: pd.DataFrame,
    V: pd.DataFrame,
    as_of_utc: object,
    B: Optional[pd.DataFrame] = None,
    predictions: Optional[Union[pd.DataFrame, Sequence[Mapping[str, object]]]] = None,
    membership: Optional[pd.DataFrame] = None,
    hype_hourly_funding: Optional[pd.Series] = None,
    carry_net: Optional[pd.Series] = None,
    rebalance_days: Tuple[int, ...] = MONDAY_DAYS,
    top: int = TOP,
    floor_usd: Decimal = FLOOR_USD,
    min_names: int = MIN_NAMES,
    min_recorded_days: int = SAMEDAY_MIN_RECORDED_DAYS,
    max_data_age_h: Decimal = DEFAULT_MAX_DATA_AGE_H,
    data_source: str = "in_memory",
    phase_a_coverage_hint: Optional[Decimal] = None,
) -> dict:
    """Pure end-to-end builder for ``hl_core_sameday_targets.json`` (fail-closed, strictly causal)."""
    cutoff = parse_utc_naive(as_of_utc, "as_of_utc")
    max_age_d = to_finite_decimal(max_data_age_h, "max_data_age_h")
    if max_age_d <= 0:
        raise ValueError("max_data_age_h must be positive")
    if B is None and predictions is None:
        raise ValueError("either B (daily Binance funding) or predictions must be provided")

    p_valid = validate_daily_frame(P, "prices", allow_nan=True, require_positive=True)
    v_valid = validate_daily_frame(V, "volume", allow_nan=True, require_nonnegative=True)
    p_causal = filter_causal_daily(p_valid, cutoff, "prices")
    v_causal = filter_causal_daily(v_valid, cutoff, "volume")
    if not len(p_causal) or not len(v_causal):
        raise ValueError("no closed daily price/volume bars at or before as_of_utc")

    latest_pred_read: Optional[pd.Timestamp] = None
    if predictions is not None:
        b_from_pred, latest_pred_read = aggregate_predicted_daily_causal(predictions, cutoff)
    else:
        b_from_pred = pd.DataFrame()

    if B is not None:
        b_valid = validate_daily_frame(B, "binance_funding", allow_nan=True)
        b_causal = filter_causal_daily(b_valid, cutoff, "binance_funding")
    else:
        b_causal = b_from_pred

    if B is not None and predictions is not None and len(b_from_pred):
        # Overlay same-day predicted daily sums on top of any historical daily funding frame.
        b_causal = b_from_pred.combine_first(b_causal).sort_index()
        b_causal = filter_causal_daily(b_causal, cutoff, "binance_funding")

    if not len(b_causal) or not len(b_causal.columns):
        raise ValueError("no closed daily Binance funding data at or before as_of_utc")

    as_of_day = pd.Timestamp(p_causal.index[-1])
    as_of_str = as_of_day.strftime("%Y-%m-%d")
    age_h = data_age_hours_decimal(as_of_str, cutoff)
    if age_h < 0 or age_h > max_age_d:
        raise ValueError(f"stale or future daily bar: as_of={as_of_str} is {_dec_str(age_h, GROSS_QUANT)} h old (limit {_dec_str(max_age_d, GROSS_QUANT)} h)")

    m_causal = None
    if membership is not None:
        m_valid = validate_daily_frame(membership.astype(float), "membership", allow_nan=True)
        m_causal = filter_causal_daily(m_valid, cutoff, "membership")

    b_aligned = b_causal.reindex(index=p_causal.index, columns=p_causal.columns)
    signal = compute_sameday_signal(
        b_aligned,
        membership=m_causal,
        min_recorded_days=min_recorded_days,
    )
    elig = compute_universe_mask(
        v_causal.reindex(index=p_causal.index, columns=p_causal.columns),
        top=top,
        floor_usd=floor_usd,
    )
    weights = compute_carry_weights(
        signal,
        p_causal,
        v_causal,
        rebalance_days=rebalance_days,
        top=top,
        floor_usd=floor_usd,
        min_names=min_names,
    )

    latest_w = weights.iloc[-1]
    scale_d, scale_source = compute_causal_sleeve_scale(carry_net, cutoff)
    hype_on = compute_hype_sleeve_on(hype_hourly_funding, p_causal.index, cutoff)

    # Exact Decimal conversion into hl_core_targets.json schema (half capital to carry sleeve).
    half = Decimal("0.5")
    legs_dec: Dict[str, Decimal] = {}
    with localcontext() as ctx:
        ctx.prec = 50
        for coin in sorted(latest_w.index):
            raw_val = float(latest_w[coin])
            if not math.isfinite(raw_val):
                raise ValueError(f"non-finite computed weight for {coin}")
            if raw_val == 0.0:
                continue
            w_dec = _quantize_dec(Decimal(repr(raw_val)) * scale_d * half, WEIGHT_QUANT)
            if w_dec != 0:
                legs_dec[str(coin)] = w_dec

    if not legs_dec:
        raise ValueError("no active carry legs computed at as_of_utc (fail closed)")

    ordered_legs = {
        coin: float(w_d)
        for coin, w_d in sorted(legs_dec.items(), key=lambda kv: (-kv[1], kv[0]))
    }
    gross_d = sum((w_d.copy_abs() for w_d in legs_dec.values()), Decimal(0))
    gross_q = _quantize_dec(gross_d, GROSS_QUANT)

    with localcontext() as ctx:
        ctx.prec = 50
        hedge_d = _quantize_dec(half / CORE_CAPITAL, WEIGHT_QUANT) if hype_on else Decimal("0.00000")

    latest_sig_row = signal.iloc[-1]
    latest_elig_row = elig.iloc[-1]
    cov_hint_str: Optional[str] = None
    if phase_a_coverage_hint is not None:
        cov_d = to_finite_decimal(phase_a_coverage_hint, "phase_a_coverage_hint")
        if cov_d < 0 or cov_d > 1:
            raise ValueError("phase_a_coverage_hint must be in [0, 1]")
        cov_hint_str = _dec_str(cov_d, GROSS_QUANT)

    doc: Dict[str, object] = {
        "schema": SCHEMA,
        "paper_shadow_only": True,
        "live_order_capable": False,
        "execution_mode": EXECUTION_MODE,
        "as_of": as_of_str,
        "as_of_utc": _iso_utc(cutoff),
        "capital": 0,
        "binance_sleeve_perps": ordered_legs,
        "binance_sleeve_gross": float(gross_q),
        "hype_sleeve": {
            "spot_HYPE": float(hedge_d),
            "perp_HYPE": float(-hedge_d),
        },
        "note": "Fractions of capital. Same-day carry signal (HL_EDGE 137, lag=0). Paper/shadow writer only; no orders.",
        "provenance": {
            "signal_family": "carry_sameday",
            "hl_edge_cluster": 137,
            "signal_lag_days": 0,
            "freshness_gain_hours_vs_day_late": 24,
            "rebalance_days": list(rebalance_days),
            "sleeve_scale": _dec_str(scale_d, STAT_QUANT),
            "scale_source": scale_source,
            "hype_on": bool(hype_on),
            "long_count": sum(1 for v in legs_dec.values() if v > 0),
            "short_count": sum(1 for v in legs_dec.values() if v < 0),
            "eligible_count": int(latest_elig_row.sum()),
            "signal_coins_count": int(latest_sig_row.notna().sum()),
            "binance_sleeve_gross_decimal": _dec_str(gross_d, WEIGHT_QUANT),
            "data_source": str(data_source),
            "causal_cutoff_utc": _iso_utc(cutoff),
            "latest_bar_close_utc": _iso_utc(as_of_day + pd.Timedelta(days=1)),
            "latest_prediction_read_utc": _iso_utc(latest_pred_read) if latest_pred_read is not None else None,
            "data_age_hours": _dec_str(age_h, GROSS_QUANT),
            "phase_a_coverage_hint": cov_hint_str,
        },
    }
    doc["content_sha256"] = canonical_content_sha256(doc)
    if not verify_sameday_targets(doc):
        raise RuntimeError("self-verification of sameday targets failed")
    return doc


# =========================================================================== causal lookahead-shuffling proof
def _norm_bytes(a: object) -> bytes:
    arr = np.asarray(a)
    if arr.dtype == bool:
        return np.ascontiguousarray(arr.astype(np.uint8)).tobytes()
    x = np.asarray(arr, dtype=np.float64).copy()
    x[~np.isfinite(x)] = np.nan
    x = np.where(np.isnan(x), np.float64(-1.2345e300), x)
    return np.ascontiguousarray(x).tobytes()


def prefix_sha256(frames: Mapping[str, object], last_row: int) -> str:
    """SHA-256 over every frame's rows [0 .. last_row], keys sorted (GROUND_TRUTH §0)."""
    h = hashlib.sha256()
    for k in sorted(frames):
        h.update(str(k).encode("utf-8"))
        h.update(_norm_bytes(np.asarray(frames[k])[: last_row + 1]))
    return h.hexdigest()


def shuffle_rows_after_cutoff(df: pd.DataFrame, cut_utc: pd.Timestamp, seed: int) -> pd.DataFrame:
    """Permute all daily rows with bar_close_utc > cut_utc (keeping timestamps) to test lookahead leakage."""
    cutoff = parse_utc_naive(cut_utc, "cut_utc")
    idx = _normalize_datetime_index(df.index, "frame")
    out = df.copy()
    out.index = idx
    future_pos = np.flatnonzero((idx + pd.Timedelta(days=1)) > cutoff)
    if len(future_pos) >= 2:
        rng = np.random.default_rng([int(seed), 137])
        perm = rng.permutation(future_pos)
        if np.array_equal(perm, future_pos):
            perm = np.roll(future_pos, 1)
        out.iloc[future_pos] = out.iloc[perm].to_numpy()
    elif len(future_pos) == 1:
        # Single future row: flip finite numeric sign/scale deterministically so full-horizon differs.
        vals = out.iloc[future_pos].to_numpy(dtype=np.float64)
        out.iloc[future_pos] = np.where(np.isfinite(vals), vals * 1.13 + 0.0007, vals)
    return out


def run_causal_prefix_proof(
    *,
    P: pd.DataFrame,
    V: pd.DataFrame,
    cut_utc: object,
    B: Optional[pd.DataFrame] = None,
    predictions: Optional[Union[pd.DataFrame, Sequence[Mapping[str, object]]]] = None,
    membership: Optional[pd.DataFrame] = None,
    hype_hourly_funding: Optional[pd.Series] = None,
    carry_net: Optional[pd.Series] = None,
    rebalance_days: Tuple[int, ...] = MONDAY_DAYS,
    seed: int = 20261201,
    min_recorded_days: int = SAMEDAY_MIN_RECORDED_DAYS,
) -> dict:
    """Prove strict causality at ``cut_utc`` by shuffling/perturbing every observation with ``bar_close_utc > cut_utc``.

    Verifies BOTH:
    1. ``prefix_sha256`` of the full daily signal + weights matrices up to ``cut_utc`` is identical;
    2. ``build_sameday_targets(..., as_of_utc=cut_utc)["content_sha256"]`` is identical;
    3. Full-horizon weights hash across the entire panel DIFFERS (proving future rows actually changed).
    """
    cutoff = parse_utc_naive(cut_utc, "cut_utc")
    p_clean = validate_daily_frame(P, "prices", allow_nan=True, require_positive=True)
    v_clean = validate_daily_frame(V, "volume", allow_nan=True, require_nonnegative=True)
    idx = p_clean.index
    closed_rows = np.flatnonzero((idx + pd.Timedelta(days=1)) <= cutoff)
    if not len(closed_rows) or len(closed_rows) >= len(idx):
        raise ValueError("cut_utc must split the panel into non-empty past and future daily rows")
    cut_row = int(closed_rows[-1])
    end_utc = pd.Timestamp(idx[-1]) + pd.Timedelta(days=1)

    if B is not None:
        b_full = validate_daily_frame(B, "binance_funding", allow_nan=True).reindex(index=idx, columns=p_clean.columns)
    elif predictions is not None:
        b_full, _ = aggregate_predicted_daily_causal(predictions, end_utc)
        b_full = b_full.reindex(index=idx, columns=p_clean.columns)
    else:
        raise ValueError("either B or predictions must be provided")

    def _compute_full(p_df: pd.DataFrame, v_df: pd.DataFrame, b_df: pd.DataFrame) -> Dict[str, np.ndarray]:
        sig = compute_sameday_signal(b_df, membership=membership, min_recorded_days=min_recorded_days)
        wt = compute_carry_weights(sig, p_df, v_df, rebalance_days=rebalance_days)
        return {"signal": sig.to_numpy(), "weights": wt.to_numpy()}

    base_frames = _compute_full(p_clean, v_clean, b_full)
    p_shuf = shuffle_rows_after_cutoff(p_clean, cutoff, seed)
    v_shuf = shuffle_rows_after_cutoff(v_clean, cutoff, seed + 1)
    b_shuf = shuffle_rows_after_cutoff(b_full, cutoff, seed + 2)
    shuf_frames = _compute_full(p_shuf, v_shuf, b_shuf)

    # Also shuffle/perturb future prediction rows if raw predictions were supplied.
    pred_shuf = None
    if predictions is not None:
        pred_df = _parse_prediction_rows(predictions)
        if len(pred_df):
            fut = (pred_df["read_at"] > cutoff) | (pred_df["settle"] > cutoff)
            pred_shuf = pred_df.copy()
            if fut.any():
                rng = np.random.default_rng([int(seed), 999])
                fut_idx = pred_shuf.index[fut].to_numpy()
                perm_rates = pred_shuf.loc[rng.permutation(fut_idx), "rate"].tolist()
                pred_shuf.loc[fut_idx, "rate"] = [r * Decimal("-2.5") + Decimal("0.0003") for r in perm_rates]

    hype_shuf = None
    if hype_hourly_funding is not None and len(hype_hourly_funding):
        hype_shuf = hype_hourly_funding.copy()
        h_idx = _normalize_datetime_index(hype_shuf.index, "hype_hourly_funding")
        hype_shuf.index = h_idx
        hype_shuf.loc[hype_shuf.index > cutoff] = -0.05

    net_shuf = None
    if carry_net is not None and len(carry_net):
        net_shuf = carry_net.copy()
        n_idx = _normalize_datetime_index(net_shuf.index, "carry_net")
        net_shuf.index = n_idx
        net_shuf.loc[(net_shuf.index + pd.Timedelta(days=1)) > cutoff] = 0.25

    t_base = build_sameday_targets(
        P=p_clean,
        V=v_clean,
        B=B,
        predictions=predictions,
        as_of_utc=cutoff,
        membership=membership,
        hype_hourly_funding=hype_hourly_funding,
        carry_net=carry_net,
        rebalance_days=rebalance_days,
        min_recorded_days=min_recorded_days,
    )
    t_shuf = build_sameday_targets(
        P=p_shuf,
        V=v_shuf,
        B=b_shuf if B is not None else None,
        predictions=pred_shuf,
        as_of_utc=cutoff,
        membership=membership,
        hype_hourly_funding=hype_shuf,
        carry_net=net_shuf,
        rebalance_days=rebalance_days,
        min_recorded_days=min_recorded_days,
    )

    pre_base = prefix_sha256(base_frames, cut_row)
    pre_shuf = prefix_sha256(shuf_frames, cut_row)
    full_base = prefix_sha256(base_frames, len(idx) - 1)
    full_shuf = prefix_sha256(shuf_frames, len(idx) - 1)
    target_equal = t_base["content_sha256"] == t_shuf["content_sha256"]
    full_differs = full_base != full_shuf
    return {
        "cut_utc": _iso_utc(cutoff),
        "cut_bar_date": idx[cut_row].strftime("%Y-%m-%d"),
        "prefix_sha256": pre_base,
        "prefix_sha256_shuffled": pre_shuf,
        "target_sha256": t_base["content_sha256"],
        "target_sha256_shuffled": t_shuf["content_sha256"],
        "full_differs": bool(full_differs),
        "ok": bool(pre_base == pre_shuf and target_equal and full_differs),
    }


# =========================================================================== I/O boundary (read-only loaders + atomic writer)
def parse_recorder_jsonl_gz(path: Path) -> pd.DataFrame:
    """Read one ``venue_recorder`` gzipped JSONL day file into PRED_COLS.

    Torn JSON lines are skipped (matching ``paper_ideas._parse_day``), while any
    parsed row carrying a non-finite ``bin_rate`` (NaN/Inf) fails closed.
    """
    rows: List[dict] = []
    try:
        with gzip.open(Path(path), "rt", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                if rec.get("bin_rate") is None or not rec.get("bin_next_ms"):
                    continue
                rate_d = to_finite_decimal(rec["bin_rate"], f"{path.name}:bin_rate")
                rows.append({
                    "read_at": rec.get("read_at"),
                    "coin": str(rec.get("symbol") or "").strip(),
                    "rate": rate_d,
                    "settle": rec.get("bin_next_ms"),
                    "interval_h": rec.get("bin_interval_h"),
                })
    except (EOFError, OSError):
        pass
    return _parse_prediction_rows(rows)


def _read_parquet_optional(path: Path) -> Optional[pd.DataFrame]:
    p = Path(path)
    if not p.is_file():
        return None
    try:
        return pd.read_parquet(p)
    except Exception:
        return None


def _read_universes_readonly(folder: Path, index: pd.DatetimeIndex, columns: Sequence[str]) -> Optional[pd.DataFrame]:
    folder = Path(folder)
    if not folder.is_dir():
        return None
    mask = pd.DataFrame(False, index=index, columns=list(columns))
    found_any = False
    for day in index:
        p = folder / f"{day:%Y-%m-%d}.json"
        if not p.is_file():
            continue
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        coins = rec.get("coins") if isinstance(rec, dict) else None
        if isinstance(coins, list):
            cols = mask.columns.intersection([str(c) for c in coins])
            mask.loc[day, cols] = True
            found_any = True
    return mask if found_any else None


def load_local_sameday_inputs(
    as_of_utc: object,
    *,
    live_root: Path = DEFAULT_LIVE_ROOT,
    venues_root: Path = DEFAULT_VENUES_ROOT,
    carry_daily_path: Optional[Path] = DEFAULT_CARRY_DAILY_PATH,
) -> dict:
    """Read-only loader of local Hyperliquid caches and recorded Binance predictedFundings.

    Never writes to any cache, never performs network I/O, never reads keys.
    """
    cutoff = parse_utc_naive(as_of_utc, "as_of_utc")
    live_root = Path(live_root)
    venues_root = Path(venues_root)
    d1_dir = live_root / "d1"
    if not d1_dir.is_dir():
        raise FileNotFoundError(f"daily candle directory not found: {d1_dir}")

    close: Dict[str, pd.Series] = {}
    vol: Dict[str, pd.Series] = {}
    for p in sorted(d1_dir.glob("*.parquet")):
        df = _read_parquet_optional(p)
        if df is None or not len(df) or "c" not in df.columns or "v" not in df.columns:
            continue
        idx = _normalize_datetime_index(df.index, p.name)
        df = df.copy()
        df.index = idx
        closed = df.loc[(df.index + pd.Timedelta(days=1)) <= cutoff]
        if len(closed):
            close[p.stem] = closed["c"].astype(np.float64)
            vol[p.stem] = (closed["c"] * closed["v"]).astype(np.float64)

    if not close:
        raise ValueError(f"no closed daily candles found under {d1_dir} at or before {_iso_utc(cutoff)}")

    P = pd.concat(close, axis=1).sort_index()
    V = pd.concat(vol, axis=1).sort_index()
    P = P.reindex(columns=sorted(P.columns))
    V = V.reindex(index=P.index, columns=P.columns)
    membership = _read_universes_readonly(live_root / "carry_universes", P.index, P.columns)

    pred_parts: List[pd.DataFrame] = []
    if venues_root.is_dir():
        for f in sorted(venues_root.glob("????-??-??.jsonl.gz")):
            try:
                file_day = pd.Timestamp(f.name[:10])
            except ValueError:
                continue
            if file_day > cutoff.floor("D"):
                continue
            part = parse_recorder_jsonl_gz(f)
            if len(part):
                pred_parts.append(part)
    predictions = pd.concat(pred_parts, ignore_index=True) if pred_parts else pd.DataFrame(columns=PRED_COLS)

    hype_hourly: Optional[pd.Series] = None
    for cand in (live_root / "pairs" / "HYPE_funding.parquet", live_root / "funding" / "HYPE.parquet"):
        hdf = _read_parquet_optional(cand)
        if hdf is not None and len(hdf) and "rate" in hdf.columns:
            hype_hourly = hdf["rate"].astype(np.float64)
            break

    carry_net: Optional[pd.Series] = None
    if carry_daily_path is not None:
        cdf = _read_parquet_optional(Path(carry_daily_path))
        if cdf is not None and len(cdf) and "net" in cdf.columns:
            carry_net = cdf["net"].astype(np.float64)

    return {
        "P": P,
        "V": V,
        "predictions": predictions,
        "membership": membership,
        "hype_hourly_funding": hype_hourly,
        "carry_net": carry_net,
        "data_source": "local_cache",
    }


def build_offline_fixture_inputs(
    as_of_utc: object = "2026-11-18T13:30:00Z",
    *,
    n_coins: int = 24,
    n_days: int = 60,
    future_days: int = 0,
    seed: int = 20261201,
) -> dict:
    """Deterministic zero-network fixture spanning ``n_days`` closed bars up to ``as_of_utc``.

    When ``future_days > 0``, appends ``future_days`` additional days strictly after
    ``as_of_utc`` using an independent RNG stream so past rows up to ``as_of_utc``
    stay bit-for-bit identical (ideal for causal lookahead-shuffling proofs).
    """
    if n_coins < MIN_NAMES:
        raise ValueError(f"n_coins must be >= {MIN_NAMES}")
    if n_days < 45:
        raise ValueError("n_days must be >= 45 for 30d rolling ADV/vol + warm Mondays")
    if future_days < 0:
        raise ValueError("future_days must be >= 0")

    cutoff = parse_utc_naive(as_of_utc, "as_of_utc")
    last_closed_day = cutoff.floor("D") - pd.Timedelta(days=1)
    first_day = last_closed_day - pd.Timedelta(days=n_days - 1)
    past_days = pd.date_range(first_day, last_closed_day, freq="D")
    fut_days = (
        pd.date_range(last_closed_day + pd.Timedelta(days=1), periods=future_days, freq="D")
        if future_days > 0
        else pd.DatetimeIndex([])
    )
    all_days = past_days.append(fut_days)

    base_names = [
        "BTC", "ETH", "SOL", "HYPE", "AVAX", "DOGE", "LINK", "ARB",
        "OP", "SUI", "APT", "ATOM", "AAVE", "UNI", "NEAR", "INJ",
        "TIA", "SEI", "WIF", "ONDO", "ENA", "PENDLE", "JUP", "RENDER",
    ]
    coins = sorted(base_names[:n_coins] if n_coins <= len(base_names) else base_names + [f"COIN{i:02d}" for i in range(n_coins - len(base_names))])

    p_data: Dict[str, np.ndarray] = {}
    v_data: Dict[str, np.ndarray] = {}
    pred_rows: List[dict] = []

    for c_idx, coin in enumerate(coins):
        rng_past = np.random.default_rng([int(seed), c_idx, 0])
        base_px = 10.0 * (1.25 ** (c_idx % 8))
        past_rets = rng_past.normal(0.0005, 0.02 + 0.002 * (c_idx % 5), size=len(past_days))
        past_prices = np.maximum(base_px * np.cumprod(1.0 + np.clip(past_rets, -0.15, 0.15)), 0.1)
        past_vols = np.maximum((2.5e6 + 1.2e6 * (n_coins - c_idx)) * (1.0 + 0.15 * rng_past.normal(size=len(past_days))), 6e5)

        drift = Decimal(c_idx - (n_coins // 2)) * Decimal("0.00004")
        for d in past_days:
            for settle_h in (0, 8, 16):
                settle_ts = d + pd.Timedelta(hours=settle_h)
                read_ts = settle_ts - pd.Timedelta(minutes=30)
                noise = Decimal(repr(round(float(rng_past.normal(0.0, 0.00002)), 8)))
                pred_rows.append({
                    "read_at": read_ts,
                    "coin": coin,
                    "rate": drift + noise,
                    "settle": settle_ts,
                    "interval_h": 8,
                })

        if len(fut_days):
            rng_fut = np.random.default_rng([int(seed), c_idx, 1])
            fut_rets = rng_fut.normal(0.0005, 0.02 + 0.002 * (c_idx % 5), size=len(fut_days))
            fut_prices = np.maximum(float(past_prices[-1]) * np.cumprod(1.0 + np.clip(fut_rets, -0.15, 0.15)), 0.1)
            fut_vols = np.maximum((2.5e6 + 1.2e6 * (n_coins - c_idx)) * (1.0 + 0.15 * rng_fut.normal(size=len(fut_days))), 6e5)
            p_data[coin] = np.concatenate([past_prices, fut_prices])
            v_data[coin] = np.concatenate([past_vols, fut_vols])
            for d in fut_days:
                for settle_h in (0, 8, 16):
                    settle_ts = d + pd.Timedelta(hours=settle_h)
                    read_ts = settle_ts - pd.Timedelta(minutes=30)
                    noise = Decimal(repr(round(float(rng_fut.normal(0.0, 0.00002)), 8)))
                    pred_rows.append({
                        "read_at": read_ts,
                        "coin": coin,
                        "rate": drift + noise,
                        "settle": settle_ts,
                        "interval_h": 8,
                    })
        else:
            p_data[coin] = past_prices
            v_data[coin] = past_vols

    P = pd.DataFrame(p_data, index=all_days, columns=coins, dtype=np.float64)
    V = pd.DataFrame(v_data, index=all_days, columns=coins, dtype=np.float64)
    membership = pd.DataFrame(True, index=all_days, columns=coins)

    # HYPE hourly funding comfortably above 5.5%/yr entry threshold (~10.95%/yr floor).
    hours = pd.date_range(first_day, all_days[-1] + pd.Timedelta(hours=23), freq="h")
    hype_hourly = pd.Series(0.000015, index=hours, dtype=np.float64)

    return {
        "P": P,
        "V": V,
        "predictions": pd.DataFrame(pred_rows, columns=PRED_COLS),
        "membership": membership,
        "hype_hourly_funding": hype_hourly,
        "carry_net": None,
        "data_source": "offline_fixture",
    }


def _refuse_protected_output_path(path: Path) -> None:
    """Lane A safety guard: never write inside state/mainnet/."""
    parts = [p.lower() for p in Path(path).parts]
    for i in range(len(parts) - 1):
        if parts[i] == "state" and parts[i + 1] == "mainnet":
            raise ValueError(f"refused protected output path under state/mainnet/: {path}")


def write_sameday_targets_atomic(
    targets: Mapping[str, object],
    output_path: Path = DEFAULT_OUTPUT_PATH,
) -> Path:
    """Validate and atomically write ``hl_core_sameday_targets.json`` via ``apex.fsutil.replace_retry``."""
    from ..fsutil import replace_retry

    dest = Path(output_path)
    _refuse_protected_output_path(dest)
    if not verify_sameday_targets(targets):
        raise ValueError("refusing to write invalid or unsealed sameday targets payload")

    dest.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(targets, indent=1, allow_nan=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        replace_retry(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return dest
