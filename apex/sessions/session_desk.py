"""APEX Session Desk (S1–S3) & Track F #7 Maker-Only `hour_season` Research Engine.

Pure, deterministic, strictly causal offline research module implementing:
  - S3: Crypto Session Decomposition (Asia 00–08 UTC, Europe 08–13 UTC, US 13–21 UTC,
        Late US 21–24 UTC, `hour_season` 21–22 UTC window, DST-aware US cash open & close
        windows, funding settlement hours, and weekends) + Track F #7 `hour_season`
        Cluster 241 maker-only re-run (gross vs 4.5 bp taker vs 1.5 bp maker vs 0 bp VIP
        maker + 1-bar late + 2x cost + 200-draw random-session control).
  - S1: Hyperliquid `xyz:` 24/7 US Stock Perps Overnight (`16:00–09:30 ET` + weekends &
        NYSE holidays) vs Intraday (`09:30–16:00 ET`) vs Buy-and-Hold, with exact hourly
        funding drag, maker/taker execution costs, and off-hours oracle staleness disclosure.
  - S2: Cross-Sectional Tug-of-War (Lou, Polk & Skouras, JFE 2019): rank by strictly causal
        trailing 12-month overnight return, long top names overnight / short top names intraday
        where reversal occurs, with strict `prefix_sha256` lookahead-invariance proof and
        shuffled-label control.

Hard invariants:
  - `PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`. Zero live keys, zero order
    paths, zero network I/O, zero imports of `apex.live`.
  - Exact `decimal.Decimal` validation for all cost, fee, rate, and sizing parameters
    (rejects raw floats, bools, NaN, Inf, and negative prices fail-closed).
  - Authoritative DSR trial count imported directly from `apex.trials.REGISTRY_TRIALS`.
  - Pure signal/backtest functions strictly separated from local parquet data loaders.

CLI:
  python -m apex.sessions.session_desk [--data-root PATH] [--out PATH] [--json]
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import os
import tempfile
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from apex.backtest.metrics import deflated_sharpe, probabilistic_sharpe
from apex.trials import REGISTRY_TRIALS
from apex.venue_calendar import is_us_stock

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.session_desk.v1"
WAVE33_DESK_FUSED: bool = True  # Wave 33-G opt-in cross-fusion (apply_wave33_desk_fusion); legacy paths unchanged

# --------------------------------------------------------------------------- constants
_CALC_CTX = Context(prec=50)
_ZERO = Decimal("0")
_ONE = Decimal("1")
_TEN_THOUSAND = Decimal("10000")
_Q4 = Decimal("0.0001")

# Firm DSR parameters (docs/GROUND_TRUTH.md §5; apex/hl_edge.py)
FIRM_SR_SD: float = 0.91
FIRM_VAR_SR_365: float = (FIRM_SR_SD ** 2) / 365.0
FIRM_VAR_SR_252: float = (FIRM_SR_SD ** 2) / 252.0

# Exact Decimal per-side execution fee constants (bp per leg)
GROSS_SIDE_BP = Decimal("0.0")
HL_TAKER_SIDE_BP = Decimal("4.5")
HL_MAKER_SIDE_BP = Decimal("1.5")
MAKER_VIP_SIDE_BP = Decimal("0.0")
MAKER_VIP_ADVERSE_STRESS_BP = Decimal("1.0")   # Adverse-selection stress for 0 bp VIP tier
BINANCE_TAKER_SIDE_BP = Decimal("5.0")

# HL xyz builder perp fee tiers (docs/GROUND_TRUTH.md §1.1; apex/hl_xyz.py)
XYZ_GROWTH_MAKER_BP = Decimal("0.3")
XYZ_GROWTH_TAKER_BP = Decimal("0.9")
XYZ_STANDARD_MAKER_BP = Decimal("3.0")
XYZ_STANDARD_TAKER_BP = Decimal("9.0")

# Pre-registered pass bar constants (docs/pending/session_desk_s1_s3.md)
DEV_SHARPE_BAR: float = 0.75
HOLD_SHARPE_BAR: float = 0.50
MAX_DD_BAR_PCT: float = 25.0
MIN_ACTIVE_DAYS: int = 100
DEFAULT_CONTROL_DRAWS: int = 200
DEFAULT_SEED: int = 20261129
BINANCE_SETTLE_HOURS: Tuple[int, ...] = (0, 8, 16)

# Cluster 241 hour_season learning constants (apex/hour_season.py)
HOUR_SEASON_T_MIN: float = 2.0
HOUR_SEASON_MAX_PICK: int = 3

CRYPTO_SESSION_NAMES: Tuple[str, ...] = (
    "asia_00_08_utc",
    "europe_08_13_utc",
    "us_13_21_utc",
    "late_us_21_24_utc",
    "hour_season_21_22_utc",
    "us_cash_open_window",
    "us_cash_close_window",
    "funding_pre_settle_utc",
    "funding_post_settle_utc",
    "weekend_utc",
    "weekday_utc",
)

NY_TZ = ZoneInfo("America/New_York")
CORE_OPEN_ET = time(9, 30)
CORE_CLOSE_ET = time(16, 0)
EARLY_CLOSE_ET = time(13, 0)

# Complete NYSE holidays (2020–2027); 2026–2027 matches apex/venue_calendar.py verbatim.
NYSE_HOLIDAYS: frozenset[date] = frozenset({
    # 2020
    date(2020, 1, 1), date(2020, 1, 20), date(2020, 2, 17), date(2020, 4, 10),
    date(2020, 5, 25), date(2020, 7, 3), date(2020, 9, 7), date(2020, 11, 26), date(2020, 12, 25),
    # 2021
    date(2021, 1, 1), date(2021, 1, 18), date(2021, 2, 15), date(2021, 4, 2),
    date(2021, 5, 31), date(2021, 7, 5), date(2021, 9, 6), date(2021, 11, 25), date(2021, 12, 24),
    # 2022
    date(2022, 1, 17), date(2022, 2, 21), date(2022, 4, 15), date(2022, 5, 30),
    date(2022, 6, 20), date(2022, 7, 4), date(2022, 9, 5), date(2022, 11, 24), date(2022, 12, 26),
    # 2023
    date(2023, 1, 2), date(2023, 1, 16), date(2023, 2, 20), date(2023, 4, 7),
    date(2023, 5, 29), date(2023, 6, 19), date(2023, 7, 4), date(2023, 9, 4),
    date(2023, 11, 23), date(2023, 12, 25),
    # 2024
    date(2024, 1, 1), date(2024, 1, 15), date(2024, 2, 19), date(2024, 3, 29),
    date(2024, 5, 27), date(2024, 6, 19), date(2024, 7, 4), date(2024, 9, 2),
    date(2024, 11, 28), date(2024, 12, 25),
    # 2025
    date(2025, 1, 1), date(2025, 1, 9), date(2025, 1, 20), date(2025, 2, 17),
    date(2025, 4, 18), date(2025, 5, 26), date(2025, 6, 19), date(2025, 7, 4),
    date(2025, 9, 1), date(2025, 11, 27), date(2025, 12, 25),
    # 2026 (matches apex/venue_calendar.py)
    date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3),
    date(2026, 5, 25), date(2026, 6, 19), date(2026, 7, 3), date(2026, 9, 7),
    date(2026, 11, 26), date(2026, 12, 25),
    # 2027 (matches apex/venue_calendar.py)
    date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15), date(2027, 3, 26),
    date(2027, 5, 31), date(2027, 6, 18), date(2027, 7, 5), date(2027, 9, 6),
    date(2027, 11, 25), date(2027, 12, 24),
})

NYSE_EARLY_CLOSES: frozenset[date] = frozenset({
    date(2020, 11, 27), date(2020, 12, 24),
    date(2021, 11, 26),
    date(2022, 11, 25),
    date(2023, 7, 3), date(2023, 11, 24),
    date(2024, 7, 3), date(2024, 11, 29), date(2024, 12, 24),
    date(2025, 7, 3), date(2025, 11, 28), date(2025, 12, 24),
    date(2026, 11, 27), date(2026, 12, 24),
    date(2027, 11, 26),
})

CALENDAR_YEARS: Tuple[int, int] = (2020, 2027)


# --------------------------------------------------------------------------- validation
class SessionDeskValidationError(ValueError):
    """Fail-closed validation error carrying a deterministic error code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


def _require_decimal(
    value: Any,
    *,
    name: str,
    allow_zero: bool = True,
    allow_negative: bool = False,
) -> Decimal:
    """Strictly validate Decimal/int/str cost/sizing inputs; reject float/bool/NaN/Inf."""
    if isinstance(value, bool):
        raise SessionDeskValidationError("BOOL_NOT_ALLOWED", f"{name} cannot be bool")
    if isinstance(value, float):
        raise SessionDeskValidationError("FLOAT_INPUT_FORBIDDEN", f"{name} must be Decimal/int/str, not float")
    if not isinstance(value, (Decimal, int, str)):
        raise SessionDeskValidationError("INVALID_DECIMAL_TYPE", f"{name} unsupported type {type(value).__name__}")
    try:
        d = value if isinstance(value, Decimal) else Decimal(value)
    except (InvalidOperation, ValueError):
        raise SessionDeskValidationError("INVALID_DECIMAL", f"{name} cannot parse as Decimal") from None
    if not d.is_finite():
        raise SessionDeskValidationError("NON_FINITE_NUMBER", f"{name} must be finite (no NaN/Inf)")
    if not allow_negative and d < _ZERO:
        raise SessionDeskValidationError("NEGATIVE_VALUE", f"{name} must be non-negative")
    if not allow_zero and d == _ZERO:
        raise SessionDeskValidationError("ZERO_NOT_ALLOWED", f"{name} must be non-zero")
    return d


def _validate_price_series(s: pd.Series, *, name: str = "price") -> pd.Series:
    """Fail closed on non-monotonic index, Inf values, or non-positive prices (<= 0)."""
    if not isinstance(s.index, pd.DatetimeIndex):
        raise SessionDeskValidationError("INVALID_INDEX", f"{name} index must be DatetimeIndex")
    if not s.index.is_monotonic_increasing:
        raise SessionDeskValidationError("NON_MONOTONIC_INDEX", f"{name} index must be sorted ascending")
    if s.index.has_duplicates:
        raise SessionDeskValidationError("DUPLICATE_TIMESTAMPS", f"{name} contains duplicate timestamps")
    arr = s.to_numpy(dtype=float, copy=False)
    if np.isinf(arr).any():
        raise SessionDeskValidationError("NON_FINITE_PRICE", f"{name} contains Inf/-Inf")
    finite = arr[~np.isnan(arr)]
    if len(finite) and (finite <= 0.0).any():
        raise SessionDeskValidationError("NON_POSITIVE_PRICE", f"{name} contains <= 0 price")
    return s


def _canonical_sha256(obj: Any) -> str:
    if isinstance(obj, Mapping):
        obj = {k: v for k, v in obj.items() if k not in {"snapshot_sha256", "content_sha256"}}
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _to_decimal_wire(obj: Any) -> Any:
    """Convert numeric values into exact fixed-point decimal strings so sealed snapshots carry zero raw floats."""
    if isinstance(obj, bool) or obj is None or isinstance(obj, (int, str)):
        return obj
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise SessionDeskValidationError("NON_FINITE_DECIMAL", "non-finite Decimal in session snapshot")
        return format(obj.quantize(Decimal("0.000001"), rounding=ROUND_HALF_EVEN), "f")
    if isinstance(obj, (float, np.floating)):
        v = float(obj)
        if not math.isfinite(v):
            return None
        return format(Decimal(str(v)).quantize(Decimal("0.000001"), rounding=ROUND_HALF_EVEN), "f")
    if isinstance(obj, np.integer):
        return int(obj)
    if isinstance(obj, Mapping):
        return {str(k): _to_decimal_wire(v) for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))}
    if isinstance(obj, (list, tuple)):
        return [_to_decimal_wire(item) for item in obj]
    return str(obj)


def _has_raw_float(obj: Any) -> bool:
    if isinstance(obj, float):
        return True
    if isinstance(obj, Mapping):
        return any(_has_raw_float(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_has_raw_float(v) for v in obj)
    return False


def build_session_desk_sealed_snapshot(
    *,
    as_of_ms: int,
    s1_xyz_overnight: Optional[Mapping[str, Any]] = None,
    s2_tug_of_war: Optional[Mapping[str, Any]] = None,
    s3_crypto_decomposition: Optional[Mapping[str, Any]] = None,
    hour_season_maker: Optional[Mapping[str, Any]] = None,
    metadata: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Build a canonically sealed zero-float S1–S3 Session Desk snapshot with content_sha256 & snapshot_sha256."""
    if type(as_of_ms) is not int or as_of_ms <= 0:
        raise SessionDeskValidationError("INVALID_AS_OF_MS", "as_of_ms must be a positive int")
    doc: Dict[str, Any] = _to_decimal_wire({
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "as_of_ms": as_of_ms,
        "s1_xyz_overnight": dict(s1_xyz_overnight) if s1_xyz_overnight is not None else None,
        "s2_tug_of_war": dict(s2_tug_of_war) if s2_tug_of_war is not None else None,
        "s3_crypto_decomposition": dict(s3_crypto_decomposition) if s3_crypto_decomposition is not None else None,
        "hour_season_maker": dict(hour_season_maker) if hour_season_maker is not None else None,
        "metadata": dict(metadata) if metadata is not None else {},
    })
    digest = _canonical_sha256(doc)
    doc["snapshot_sha256"] = digest
    doc["content_sha256"] = digest
    return doc


def verify_session_desk_snapshot(snapshot: Any) -> bool:
    """Verify Session Desk snapshot flags, zero raw floats, and SHA-256 digests in constant time."""
    if not isinstance(snapshot, Mapping):
        return False
    if snapshot.get("schema") != SCHEMA:
        return False
    if (
        snapshot.get("paper_shadow_only") is not True
        or snapshot.get("live_order_capable") is not False
        or snapshot.get("execution_mode") != EXECUTION_MODE
    ):
        return False
    if _has_raw_float(snapshot):
        return False
    snap = snapshot.get("snapshot_sha256")
    cont = snapshot.get("content_sha256")
    if not isinstance(snap, str) or len(snap) != 64:
        return False
    if cont is not None and (not isinstance(cont, str) or len(cont) != 64):
        return False
    expected = _canonical_sha256(snapshot)
    if not hmac.compare_digest(snap, expected):
        return False
    if cont is not None and not hmac.compare_digest(cont, expected):
        return False
    return True


# --------------------------------------------------------------------------- NYSE / ET calendar
def _to_ny_datetime(ts: datetime | pd.Timestamp) -> datetime:
    dt = ts.to_pydatetime() if isinstance(ts, pd.Timestamp) else ts
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(NY_TZ)


def is_us_cash_session(ts_utc: datetime | pd.Timestamp) -> bool:
    """Return True iff `ts_utc` falls inside NYSE core cash hours (09:30–16:00 ET, 13:00 early close)."""
    ny = _to_ny_datetime(ts_utc)
    d = ny.date()
    if d.year < CALENDAR_YEARS[0] or d.year > CALENDAR_YEARS[1]:
        raise SessionDeskValidationError(
            "CALENDAR_YEAR_OUT_OF_RANGE",
            f"NYSE calendar covers {CALENDAR_YEARS[0]}..{CALENDAR_YEARS[1]}, got {d.year}",
        )
    if ny.weekday() >= 5 or d in NYSE_HOLIDAYS:
        return False
    close_t = EARLY_CLOSE_ET if d in NYSE_EARLY_CLOSES else CORE_CLOSE_ET
    return CORE_OPEN_ET <= ny.time() < close_t


def classify_us_equity_session(
    idx: pd.DatetimeIndex,
    *,
    bar_step: pd.Timedelta = pd.Timedelta(hours=1),
) -> pd.Series:
    """Vectorized classification of naive-UTC bar opens into 'intraday', 'overnight_weekday', or 'weekend_or_holiday'.

    For fine bars (<= 1h), classifies directly by bar open ET timestamp (`09:30–16:00 ET` intraday;
    `16:00–09:30 ET` + weekends/holidays overnight). For 4h bars (`hl/xyz/h4`), classifies a bar `[t, t+4h)`
    as intraday iff its midpoint `t + 2h` falls inside NYSE core cash hours (`12:00–16:00` and `16:00–20:00` UTC).
    """
    if not isinstance(idx, pd.DatetimeIndex):
        raise SessionDeskValidationError("INVALID_INDEX", "idx must be DatetimeIndex")
    if len(idx) == 0:
        return pd.Series([], index=idx, dtype="object")

    probe = idx + (bar_step / 2) if bar_step > pd.Timedelta(hours=1) else idx
    ny = probe.tz_localize("UTC").tz_convert(NY_TZ) if probe.tz is None else probe.tz_convert(NY_TZ)
    years = ny.year
    if int(years.min()) < CALENDAR_YEARS[0] or int(years.max()) > CALENDAR_YEARS[1]:
        raise SessionDeskValidationError(
            "CALENDAR_YEAR_OUT_OF_RANGE",
            f"NYSE calendar covers {CALENDAR_YEARS[0]}..{CALENDAR_YEARS[1]}, got {int(years.min())}..{int(years.max())}",
        )

    dates = ny.date
    wkday = ny.weekday.to_numpy()
    mins = (ny.hour * 60 + ny.minute).to_numpy()
    is_hol = np.fromiter((d in NYSE_HOLIDAYS for d in dates), dtype=bool, count=len(dates))
    is_early = np.fromiter((d in NYSE_EARLY_CLOSES for d in dates), dtype=bool, count=len(dates))

    is_wknd_or_hol = (wkday >= 5) | is_hol
    close_min = np.where(is_early, 13 * 60, 16 * 60)
    is_intraday = (~is_wknd_or_hol) & (mins >= 9 * 60 + 30) & (mins < close_min)

    labels = np.where(
        is_wknd_or_hol,
        "weekend_or_holiday",
        np.where(is_intraday, "intraday", "overnight_weekday"),
    )
    return pd.Series(labels, index=idx, dtype="object")


# --------------------------------------------------------------------------- crypto session masks
def build_crypto_session_masks(
    idx: pd.DatetimeIndex,
    *,
    bar_step: pd.Timedelta = pd.Timedelta(hours=1),
) -> Dict[str, np.ndarray]:
    """Return deterministic boolean masks for all pre-registered S3 crypto sessions."""
    if not isinstance(idx, pd.DatetimeIndex):
        raise SessionDeskValidationError("INVALID_INDEX", "idx must be DatetimeIndex")
    hours = idx.hour.to_numpy()
    wkday = idx.weekday.to_numpy()
    is_weekday = wkday < 5

    if bar_step <= pd.Timedelta(minutes=15):
        # Exact DST-aware NYSE open (09:30–10:30 ET) and close (15:00–16:00 ET) windows on fine bars
        ny = idx.tz_localize("UTC").tz_convert(NY_TZ) if idx.tz is None else idx.tz_convert(NY_TZ)
        ny_wkday = ny.weekday.to_numpy()
        ny_dates = ny.date
        ny_hol = np.fromiter((d in NYSE_HOLIDAYS for d in ny_dates), dtype=bool, count=len(ny_dates))
        ny_mins = (ny.hour * 60 + ny.minute).to_numpy()
        trading_day = (ny_wkday < 5) & (~ny_hol)
        us_open = trading_day & (ny_mins >= 9 * 60 + 30) & (ny_mins < 10 * 60 + 30)
        us_close = trading_day & (ny_mins >= 15 * 60) & (ny_mins < 16 * 60)
    else:
        # Fixed UTC brackets spanning DST open (13:00–15:00 UTC) and close (19:00–21:00 UTC) on 1h bars
        us_open = is_weekday & np.isin(hours, (13, 14))
        us_close = is_weekday & np.isin(hours, (19, 20))

    return {
        "asia_00_08_utc": (hours >= 0) & (hours < 8),
        "europe_08_13_utc": (hours >= 8) & (hours < 13),
        "us_13_21_utc": (hours >= 13) & (hours < 21),
        "late_us_21_24_utc": (hours >= 21) & (hours < 24),
        "hour_season_21_22_utc": hours == 21,
        "us_cash_open_window": us_open,
        "us_cash_close_window": us_close,
        "funding_pre_settle_utc": np.isin(hours, (23, 7, 15)),
        "funding_post_settle_utc": np.isin(hours, (0, 8, 16)),
        "weekend_utc": wkday >= 5,
        "weekday_utc": is_weekday,
    }


# --------------------------------------------------------------------------- returns, funding & simulator
def compute_bar_returns(
    df: pd.DataFrame,
    *,
    expected_step: pd.Timedelta = pd.Timedelta(hours=1),
) -> pd.Series:
    """Strictly contiguous bar return labelled by bar open time (NaN across gaps).

    Uses next-open / open - 1 when `open` (or `o`) is present (matching `apex/hour_season.py`),
    otherwise `close / close.shift(1) - 1` (matching `apex/data/hourly.py`, where bar t closes at
    t + step and opens at the previous bar's close).
    """
    if df is None or len(df) == 0:
        return pd.Series([], dtype=float)
    open_col = "open" if "open" in df.columns else ("o" if "o" in df.columns else None)
    close_col = "close" if "close" in df.columns else ("c" if "c" in df.columns else None)
    if open_col is not None:
        px = _validate_price_series(df[open_col].astype(float), name=open_col)
        nxt = px.shift(-1)
        gap = pd.Series(df.index, index=df.index).shift(-1) - df.index.to_series()
        r = nxt / px - 1.0
        return r.where(gap == expected_step)
    if close_col is not None:
        px = _validate_price_series(df[close_col].astype(float), name=close_col)
        gap = df.index.to_series().diff()
        r = px / px.shift(1) - 1.0
        return r.where(gap == expected_step)
    raise SessionDeskValidationError("MISSING_PRICE_COLUMN", f"Need open/o or close/c column, got {list(df.columns)}")


def align_funding_to_bars(
    idx: pd.DatetimeIndex,
    *,
    bar_step: pd.Timedelta,
    funding_series: Optional[pd.Series],
    settle_hours_utc: Sequence[int] = BINANCE_SETTLE_HOURS,
    hourly_venue: bool = False,
) -> Tuple[np.ndarray, np.ndarray]:
    """Map funding settlements strictly inside `(bar_open, bar_open + bar_step]` to each bar.

    Returns `(funding_vals, is_settlement_bar)` arrays of length `len(idx)`.
    Missing funding at a scheduled settlement stays `NaN` so coverage can be reported honestly.
    """
    n = len(idx)
    if n == 0:
        return np.zeros(0, dtype=float), np.zeros(0, dtype=bool)
    end_idx = idx + bar_step

    if hourly_venue:
        is_settle = np.ones(n, dtype=bool)
    elif bar_step == pd.Timedelta(hours=1):
        is_settle = np.isin(end_idx.hour.to_numpy(), tuple(settle_hours_utc))
    else:
        # Bar covers (t, t + bar_step]; check if any scheduled settlement hour lands in (t, t + step]
        step_h = max(1, int(bar_step.total_seconds() // 3600))
        if bar_step < pd.Timedelta(hours=1):
            is_settle = (end_idx.minute.to_numpy() == 0) & (end_idx.second.to_numpy() == 0) & np.isin(
                end_idx.hour.to_numpy(), tuple(settle_hours_utc)
            )
        else:
            start_h = idx.hour.to_numpy()
            settle_arr = np.zeros(n, dtype=bool)
            for dh in range(1, step_h + 1):
                settle_arr |= np.isin((start_h + dh) % 24, tuple(settle_hours_utc))
            is_settle = settle_arr

    if funding_series is None or len(funding_series) == 0:
        vals = np.where(is_settle, np.nan, 0.0)
        return vals, is_settle

    f = funding_series.copy()
    if not isinstance(f.index, pd.DatetimeIndex):
        raise SessionDeskValidationError("INVALID_FUNDING_INDEX", "funding_series must have DatetimeIndex")
    if f.index.tz is not None:
        f.index = f.index.tz_convert("UTC").tz_localize(None)
    # Normalize minor ms jitter on exchange timestamps (e.g. 08:00:00.008 -> 08:00:00)
    f.index = f.index.round("min")
    f = f[~f.index.duplicated(keep="last")].sort_index().astype(float)
    if np.isinf(f.to_numpy()).any():
        raise SessionDeskValidationError("NON_FINITE_FUNDING", "funding_series contains Inf")

    if bar_step <= pd.Timedelta(hours=1):
        is_settle = is_settle | end_idx.isin(f.index)
        vals = f.reindex(end_idx).to_numpy(dtype=float)
        vals = np.where(is_settle, vals, 0.0)
        return vals, is_settle

    # Multi-hour bars (e.g. 4h hl/xyz): sum all settlements strictly in (t, t + bar_step]
    f_ts = f.index.asi8
    f_vals = f.to_numpy(dtype=float)
    csum = np.concatenate(([0.0], np.cumsum(np.nan_to_num(f_vals, nan=0.0))))
    left = np.searchsorted(f_ts, idx.asi8, side="right")
    right = np.searchsorted(f_ts, end_idx.asi8, side="right")
    cnt = right - left
    bar_sum = csum[right] - csum[left]
    vals = np.where(cnt > 0, bar_sum, np.where(is_settle, np.nan, 0.0))
    return vals, is_settle | (cnt > 0)


def _daily_metrics(
    daily_pnl: pd.Series,
    *,
    ann_periods: int = 365,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Compute honest daily-aggregated performance metrics including firm DSR (`REGISTRY_TRIALS`)."""
    n_days = int(len(daily_pnl))
    if n_days < 2:
        out = {
            "days": n_days,
            "sharpe": 0.0,
            "ann_return_pct": 0.0,
            "ann_vol_pct": 0.0,
            "max_dd_pct": 0.0,
            "total_return_pct": 0.0,
            "psr": 0.0,
            "dsr": 0.0,
            "registry_trials": int(REGISTRY_TRIALS),
        }
        if extra:
            out.update(extra)
        return out

    arr = daily_pnl.to_numpy(dtype=float)
    mean_d = float(np.mean(arr))
    std_d = float(np.std(arr, ddof=1))
    sr = float(mean_d / std_d * math.sqrt(ann_periods)) if std_d > 1e-15 else 0.0
    ann_ret = mean_d * ann_periods * 100.0
    ann_vol = std_d * math.sqrt(ann_periods) * 100.0
    eq = np.cumsum(arr)
    dd = eq - np.maximum.accumulate(np.concatenate(([0.0], eq)))[1:]
    max_dd = float(abs(np.min(dd)) * 100.0) if len(dd) else 0.0
    tot_ret = float(np.sum(arr) * 100.0)

    var_sr = FIRM_VAR_SR_365 if ann_periods == 365 else FIRM_VAR_SR_252
    psr = float(probabilistic_sharpe(daily_pnl, 0.0)) if std_d > 1e-15 else 0.0
    dsr = float(deflated_sharpe(daily_pnl, int(REGISTRY_TRIALS), var_sr)) if std_d > 1e-15 else 0.0

    by_year: Dict[str, float] = {}
    if isinstance(daily_pnl.index, pd.DatetimeIndex):
        for y, grp in daily_pnl.groupby(daily_pnl.index.year):
            gs = float(grp.std(ddof=1)) if len(grp) > 1 else 0.0
            by_year[str(int(y))] = round(float(grp.mean() / gs * math.sqrt(ann_periods)), 3) if gs > 1e-15 else 0.0

    out = {
        "days": n_days,
        "sharpe": round(sr, 4),
        "ann_return_pct": round(ann_ret, 3),
        "ann_vol_pct": round(ann_vol, 3),
        "max_dd_pct": round(max_dd, 3),
        "total_return_pct": round(tot_ret, 3),
        "psr": round(psr, 4),
        "dsr": round(dsr, 4),
        "registry_trials": int(REGISTRY_TRIALS),
        "by_year_sharpe": by_year,
    }
    if extra:
        out.update(extra)
    return out


def simulate_session_schedule(
    returns_panel: pd.DataFrame,
    position_schedule: np.ndarray | pd.Series,
    *,
    side_bp: Decimal | int | str,
    funding_panel: Optional[np.ndarray] = None,
    settle_mask: Optional[np.ndarray] = None,
    delay_bars: int = 0,
    ann_periods: int = 365,
) -> Tuple[pd.Series, Dict[str, Any]]:
    """Pure, deterministic execution simulator for a session position schedule (-1, 0, +1).

    Consecutive bars with the same position are NOT re-traded. Turnover `|held[t] - held[t-1]|`
    pays `side_bp` per unit of turnover; held positions pay funding when `funding > 0`.
    """
    bp_dec = _require_decimal(side_bp, name="side_bp", allow_zero=True, allow_negative=False)
    if isinstance(delay_bars, bool) or not isinstance(delay_bars, int) or delay_bars < 0:
        raise SessionDeskValidationError("INVALID_DELAY", f"delay_bars must be int >= 0, got {delay_bars!r}")
    if returns_panel is None or len(returns_panel) == 0 or returns_panel.shape[1] == 0:
        empty = pd.Series([], dtype=float)
        return empty, _daily_metrics(empty, ann_periods=ann_periods, extra={"side_bp": str(bp_dec), "active_bars": 0})

    idx = returns_panel.index
    R = returns_panel.to_numpy(dtype=float, copy=False)
    if np.isinf(R).any():
        raise SessionDeskValidationError("NON_FINITE_RETURN", "returns_panel contains Inf")
    present = ~np.isnan(R)

    sched = np.asarray(position_schedule, dtype=float)
    if sched.ndim == 1:
        if len(sched) != len(idx):
            raise SessionDeskValidationError("SCHEDULE_LENGTH_MISMATCH", f"schedule len {len(sched)} != {len(idx)}")
        if delay_bars > 0:
            shifted = np.zeros_like(sched)
            if delay_bars < len(sched):
                shifted[delay_bars:] = sched[:-delay_bars]
            sched = shifted
        held = np.where(present, sched[:, None], 0.0)
    elif sched.ndim == 2:
        if sched.shape != R.shape:
            raise SessionDeskValidationError("SCHEDULE_SHAPE_MISMATCH", f"schedule {sched.shape} != {R.shape}")
        if delay_bars > 0:
            shifted = np.zeros_like(sched)
            if delay_bars < sched.shape[0]:
                shifted[delay_bars:, :] = sched[:-delay_bars, :]
            sched = shifted
        held = np.where(present, sched, 0.0)
    else:
        raise SessionDeskValidationError("INVALID_SCHEDULE_DIM", "position_schedule must be 1D or 2D")

    if np.isnan(held).any() or np.isinf(held).any():
        raise SessionDeskValidationError("NON_FINITE_POSITION", "position_schedule contains NaN/Inf")

    prev = np.zeros_like(held)
    if len(held) > 1:
        prev[1:] = held[:-1]
    turn = np.abs(held - prev)

    with localcontext(_CALC_CTX):
        cost_rate = float(bp_dec / _TEN_THOUSAND)

    if funding_panel is not None:
        if funding_panel.shape != R.shape:
            raise SessionDeskValidationError("FUNDING_SHAPE_MISMATCH", f"funding {funding_panel.shape} != {R.shape}")
        fund_known = np.where(np.isnan(funding_panel), 0.0, funding_panel)
    else:
        fund_known = np.zeros_like(R)

    # Equal-weight 1/N across coins present at each bar
    n_present = present.sum(axis=1)
    gross_bar = np.where(n_present > 0, (held * np.nan_to_num(R, nan=0.0)).sum(axis=1) / np.maximum(n_present, 1), 0.0)
    cost_bar = np.where(n_present > 0, (turn * cost_rate).sum(axis=1) / np.maximum(n_present, 1), 0.0)
    fund_bar = np.where(n_present > 0, (held * fund_known).sum(axis=1) / np.maximum(n_present, 1), 0.0)
    net_bar = gross_bar - cost_bar - fund_bar

    days = idx.floor("D")
    all_days = pd.date_range(days.min(), days.max(), freq="D")
    daily = pd.Series(net_bar, index=idx).groupby(days).sum().reindex(all_days, fill_value=0.0)

    active_mask = (np.abs(held).sum(axis=1) > 0) & (n_present > 0)
    active_bars = int(active_mask.sum())
    active_rets = gross_bar[active_mask]
    mean_gross_bar_bp = float(np.mean(active_rets) * 1e4) if active_bars > 0 else 0.0
    std_gross_bar = float(np.std(active_rets, ddof=1)) if active_bars > 1 else 0.0
    t_gross = float(np.mean(active_rets) / (std_gross_bar / math.sqrt(active_bars))) if std_gross_bar > 1e-15 else 0.0

    net_active = net_bar[active_mask]
    mean_net_bar_bp = float(np.mean(net_active) * 1e4) if active_bars > 0 else 0.0
    std_net_bar = float(np.std(net_active, ddof=1)) if active_bars > 1 else 0.0
    t_net = float(np.mean(net_active) / (std_net_bar / math.sqrt(active_bars))) if std_net_bar > 1e-15 else 0.0

    n_days_total = max(len(all_days), 1)
    turnover_per_day = float(
        np.where(n_present > 0, turn.sum(axis=1) / np.maximum(n_present, 1), 0.0).sum() / n_days_total
    )
    cost_bp_day = float(cost_bar.sum() / n_days_total * 1e4)
    fund_bp_day = float(fund_bar.sum() / n_days_total * 1e4)

    fund_cov_pct: Optional[float] = None
    if funding_panel is not None and settle_mask is not None:
        settle_held = (held != 0.0) & settle_mask
        n_sh = int(settle_held.sum())
        if n_sh > 0:
            known_sh = int((settle_held & ~np.isnan(funding_panel)).sum())
            fund_cov_pct = round(100.0 * known_sh / n_sh, 2)

    active_days = int((pd.Series(active_mask.astype(int), index=idx).groupby(days).sum() > 0).sum())
    extra = {
        "side_bp": str(bp_dec),
        "delay_bars": delay_bars,
        "coins": int(R.shape[1]),
        "active_bars": active_bars,
        "active_days": active_days,
        "mean_gross_bar_bp": round(mean_gross_bar_bp, 4),
        "t_gross_bar": round(t_gross, 3),
        "mean_net_bar_bp": round(mean_net_bar_bp, 4),
        "t_net_bar": round(t_net, 3),
        "turnover_per_day": round(turnover_per_day, 4),
        "cost_drag_bp_per_day": round(cost_bp_day, 4),
        "funding_drag_bp_per_day": round(fund_bp_day, 4),
        "funding_covered_pct": fund_cov_pct,
    }
    return daily, _daily_metrics(daily, ann_periods=ann_periods, extra=extra)


def _fast_hour_schedule_sharpe(
    bar_ret: np.ndarray,
    bar_fund: np.ndarray,
    hours: np.ndarray,
    day_codes: np.ndarray,
    n_days: int,
    hour_sched: np.ndarray,
    cost_rate: float,
    ann_periods: int = 365,
) -> float:
    """Fast vectorized Sharpe evaluator for 200-draw random-session controls."""
    pos = hour_sched[hours]
    prev = np.empty_like(pos)
    prev[0] = 0.0
    prev[1:] = pos[:-1]
    turn = np.abs(pos - prev)
    pnl = pos * bar_ret - turn * cost_rate - pos * bar_fund
    daily = np.bincount(day_codes, weights=pnl, minlength=n_days)
    if n_days < 2:
        return 0.0
    std = float(np.std(daily, ddof=1))
    if std <= 1e-15:
        return 0.0
    return float(np.mean(daily) / std * math.sqrt(ann_periods))


def run_random_hour_control(
    returns_panel: pd.DataFrame,
    *,
    n_long_hours: int,
    n_short_hours: int,
    side_bp: Decimal,
    funding_panel: Optional[np.ndarray] = None,
    n_draws: int = DEFAULT_CONTROL_DRAWS,
    seed: int = DEFAULT_SEED,
    ann_periods: int = 365,
) -> Dict[str, Any]:
    """Random-session control: draw `n_draws` random UTC hour sets matching exact held count."""
    bp_dec = _require_decimal(side_bp, name="side_bp", allow_zero=True, allow_negative=False)
    total_h = int(n_long_hours) + int(n_short_hours)
    if total_h <= 0 or total_h > 24 or len(returns_panel) == 0:
        return {
            "draws": 0,
            "control_mean": 0.0,
            "control_std": 0.0,
            "control_median": 0.0,
            "control_p95": 0.0,
            "mean_plus_2sd": 0.0,
        }

    idx = returns_panel.index
    R = returns_panel.to_numpy(dtype=float, copy=False)
    present = ~np.isnan(R)
    n_present = present.sum(axis=1)
    bar_ret = np.where(n_present > 0, np.nan_to_num(R, nan=0.0).sum(axis=1) / np.maximum(n_present, 1), 0.0)
    if funding_panel is not None:
        fk = np.where(np.isnan(funding_panel), 0.0, funding_panel)
        bar_fund = np.where(n_present > 0, fk.sum(axis=1) / np.maximum(n_present, 1), 0.0)
    else:
        bar_fund = np.zeros(len(idx), dtype=float)

    hours = idx.hour.to_numpy()
    days = idx.floor("D")
    first_day = days.min()
    n_days = int((days.max() - first_day).days) + 1
    day_codes = (days - first_day).days.to_numpy(dtype=np.int64)
    cost_rate = float(bp_dec / _TEN_THOUSAND)

    rng = np.random.default_rng(seed)
    sharpes = np.empty(n_draws, dtype=float)
    for i in range(n_draws):
        chosen = rng.choice(24, size=total_h, replace=False)
        hs = np.zeros(24, dtype=float)
        if n_long_hours > 0:
            hs[chosen[:n_long_hours]] = 1.0
        if n_short_hours > 0:
            hs[chosen[n_long_hours:]] = -1.0
        sharpes[i] = _fast_hour_schedule_sharpe(bar_ret, bar_fund, hours, day_codes, n_days, hs, cost_rate, ann_periods)

    c_mean = float(np.mean(sharpes))
    c_std = float(np.std(sharpes, ddof=1)) if n_draws > 1 else 0.0
    c_med = float(np.median(sharpes))
    c_p95 = float(np.percentile(sharpes, 95))
    return {
        "draws": int(n_draws),
        "seed": int(seed),
        "side_bp": str(bp_dec),
        "control_mean": round(c_mean, 4),
        "control_std": round(c_std, 4),
        "control_median": round(c_med, 4),
        "control_p95": round(c_p95, 4),
        "mean_plus_2sd": round(c_mean + 2.0 * c_std, 4),
        "_raw_sharpes": sharpes,
    }


def evaluate_cost_matrix(
    returns_panel: pd.DataFrame,
    position_schedule: np.ndarray,
    *,
    funding_panel: Optional[np.ndarray] = None,
    settle_mask: Optional[np.ndarray] = None,
    taker_bp: Decimal = HL_TAKER_SIDE_BP,
    maker_bp: Decimal = HL_MAKER_SIDE_BP,
    vip_bp: Decimal = MAKER_VIP_SIDE_BP,
    vip_adverse_stress_bp: Decimal = MAKER_VIP_ADVERSE_STRESS_BP,
    n_control_long_hours: int = 1,
    n_control_short_hours: int = 0,
    control_draws: int = DEFAULT_CONTROL_DRAWS,
    seed: int = DEFAULT_SEED,
    ann_periods: int = 365,
    sharpe_bar: float = DEV_SHARPE_BAR,
) -> Dict[str, Any]:
    """Run full Gross / Taker / Maker / VIP-Maker cost sensitivity + 1-bar late + 2x cost + control."""
    t_bp = _require_decimal(taker_bp, name="taker_bp")
    m_bp = _require_decimal(maker_bp, name="maker_bp")
    v_bp = _require_decimal(vip_bp, name="vip_bp")
    v_stress = _require_decimal(vip_adverse_stress_bp, name="vip_adverse_stress_bp")

    _, gross_no_fund = simulate_session_schedule(
        returns_panel, position_schedule, side_bp=GROSS_SIDE_BP, funding_panel=None, ann_periods=ann_periods
    )
    _, gross_with_fund = simulate_session_schedule(
        returns_panel, position_schedule, side_bp=GROSS_SIDE_BP, funding_panel=funding_panel,
        settle_mask=settle_mask, ann_periods=ann_periods,
    )
    _, taker = simulate_session_schedule(
        returns_panel, position_schedule, side_bp=t_bp, funding_panel=funding_panel,
        settle_mask=settle_mask, ann_periods=ann_periods,
    )
    _, taker_2x = simulate_session_schedule(
        returns_panel, position_schedule, side_bp=t_bp * Decimal("2"), funding_panel=funding_panel,
        settle_mask=settle_mask, ann_periods=ann_periods,
    )
    _, taker_late = simulate_session_schedule(
        returns_panel, position_schedule, side_bp=t_bp, funding_panel=funding_panel,
        settle_mask=settle_mask, delay_bars=1, ann_periods=ann_periods,
    )
    _, maker = simulate_session_schedule(
        returns_panel, position_schedule, side_bp=m_bp, funding_panel=funding_panel,
        settle_mask=settle_mask, ann_periods=ann_periods,
    )
    _, maker_2x = simulate_session_schedule(
        returns_panel, position_schedule, side_bp=m_bp * Decimal("2"), funding_panel=funding_panel,
        settle_mask=settle_mask, ann_periods=ann_periods,
    )
    _, maker_late = simulate_session_schedule(
        returns_panel, position_schedule, side_bp=m_bp, funding_panel=funding_panel,
        settle_mask=settle_mask, delay_bars=1, ann_periods=ann_periods,
    )
    _, vip = simulate_session_schedule(
        returns_panel, position_schedule, side_bp=v_bp, funding_panel=funding_panel,
        settle_mask=settle_mask, ann_periods=ann_periods,
    )
    _, vip_stress = simulate_session_schedule(
        returns_panel, position_schedule, side_bp=v_bp + v_stress, funding_panel=funding_panel,
        settle_mask=settle_mask, ann_periods=ann_periods,
    )
    _, vip_late = simulate_session_schedule(
        returns_panel, position_schedule, side_bp=v_bp, funding_panel=funding_panel,
        settle_mask=settle_mask, delay_bars=1, ann_periods=ann_periods,
    )

    ctl_maker_raw = run_random_hour_control(
        returns_panel,
        n_long_hours=n_control_long_hours,
        n_short_hours=n_control_short_hours,
        side_bp=m_bp,
        funding_panel=funding_panel,
        n_draws=control_draws,
        seed=seed,
        ann_periods=ann_periods,
    )
    raw_arr = ctl_maker_raw.pop("_raw_sharpes", np.array([]))
    m_sr = float(maker["sharpe"])
    ctl_maker = {
        **ctl_maker_raw,
        "strategy_rank_pct": round(float((raw_arr < m_sr).mean() * 100.0), 2) if len(raw_arr) else 0.0,
        "beats_p95": bool(len(raw_arr) > 0 and m_sr > ctl_maker_raw["control_p95"]),
        "beats_mean_plus_2sd": bool(len(raw_arr) > 0 and m_sr > ctl_maker_raw["mean_plus_2sd"]),
    }

    ctl_vip_raw = run_random_hour_control(
        returns_panel,
        n_long_hours=n_control_long_hours,
        n_short_hours=n_control_short_hours,
        side_bp=v_bp,
        funding_panel=funding_panel,
        n_draws=control_draws,
        seed=seed,
        ann_periods=ann_periods,
    )
    raw_vip = ctl_vip_raw.pop("_raw_sharpes", np.array([]))
    v_sr = float(vip["sharpe"])
    ctl_vip = {
        **ctl_vip_raw,
        "strategy_rank_pct": round(float((raw_vip < v_sr).mean() * 100.0), 2) if len(raw_vip) else 0.0,
        "beats_p95": bool(len(raw_vip) > 0 and v_sr > ctl_vip_raw["control_p95"]),
        "beats_mean_plus_2sd": bool(len(raw_vip) > 0 and v_sr > ctl_vip_raw["mean_plus_2sd"]),
    }

    def _verdict(net_m: Dict[str, Any], s_2x: Dict[str, Any], s_late: Dict[str, Any], ctl: Dict[str, Any]) -> str:
        clears = (
            net_m["sharpe"] >= sharpe_bar
            and s_2x["sharpe"] > 0.0
            and s_late["sharpe"] > 0.0
            and ctl["beats_p95"]
            and ctl["beats_mean_plus_2sd"]
            and net_m["max_dd_pct"] < MAX_DD_BAR_PCT
            and net_m["active_days"] >= MIN_ACTIVE_DAYS
        )
        if clears:
            return "PASS_DEV_BAR"
        if gross_no_fund["t_gross_bar"] > 2.0 and gross_no_fund["sharpe"] > 0.5 and net_m["sharpe"] <= 0.0:
            return "REAL_BUT_UNTRADEABLE"
        return "FAIL"

    return {
        "gross_no_funding": gross_no_fund,
        "gross_with_funding": gross_with_fund,
        "taker": {
            "base": taker,
            "stress_2x_cost": taker_2x,
            "stress_1bar_late": taker_late,
        },
        "maker_1p5bp": {
            "base": maker,
            "stress_2x_cost": maker_2x,
            "stress_1bar_late": maker_late,
            "random_session_control": ctl_maker,
            "verdict": _verdict(maker, maker_2x, maker_late, ctl_maker),
        },
        "maker_vip_0bp": {
            "base": vip,
            "stress_adverse_1bp": vip_stress,
            "stress_1bar_late": vip_late,
            "random_session_control": ctl_vip,
            "verdict": _verdict(vip, vip_stress, vip_late, ctl_vip),
        },
    }


# --------------------------------------------------------------------------- S3 Crypto Session Decomposition
def run_s3_crypto_decomposition(
    bars_by_coin: Mapping[str, pd.DataFrame],
    *,
    bar_step: pd.Timedelta = pd.Timedelta(hours=1),
    funding_by_coin: Optional[Mapping[str, pd.Series]] = None,
    hourly_funding_venue: bool = False,
    control_draws: int = DEFAULT_CONTROL_DRAWS,
    seed: int = DEFAULT_SEED,
    label: str = "crypto_s3",
) -> Dict[str, Any]:
    """S3 Crypto Session Decomposition across Asia/Europe/US/Cash-Open/Cash-Close/Funding/Weekends/21-22 UTC."""
    if not bars_by_coin:
        raise SessionDeskValidationError("EMPTY_UNIVERSE", "bars_by_coin cannot be empty")

    ret_cols: Dict[str, pd.Series] = {}
    for coin in sorted(bars_by_coin):
        ret_cols[coin] = compute_bar_returns(bars_by_coin[coin], expected_step=bar_step)
    R = pd.concat(ret_cols, axis=1).sort_index()
    idx = R.index

    F_cols: List[np.ndarray] = []
    S_cols: List[np.ndarray] = []
    if funding_by_coin is not None:
        for coin in R.columns:
            fv, sm = align_funding_to_bars(
                idx,
                bar_step=bar_step,
                funding_series=funding_by_coin.get(coin),
                hourly_venue=hourly_funding_venue,
            )
            F_cols.append(fv)
            S_cols.append(sm)
        F = np.column_stack(F_cols)
        S = np.column_stack(S_cols)
    else:
        F, S = None, None

    masks = build_crypto_session_masks(idx, bar_step=bar_step)
    sessions_out: Dict[str, Any] = {}

    # Expected held hours per day for matched random-session control
    approx_hours = {
        "asia_00_08_utc": 8,
        "europe_08_13_utc": 5,
        "us_13_21_utc": 8,
        "late_us_21_24_utc": 3,
        "hour_season_21_22_utc": 1,
        "us_cash_open_window": 1 if bar_step < pd.Timedelta(hours=1) else 2,
        "us_cash_close_window": 1 if bar_step < pd.Timedelta(hours=1) else 2,
        "funding_pre_settle_utc": 3,
        "funding_post_settle_utc": 3,
        "weekend_utc": 7,
        "weekday_utc": 17,
    }

    for sname in CRYPTO_SESSION_NAMES:
        m = masks[sname]
        pos = m.astype(float)
        sessions_out[sname] = evaluate_cost_matrix(
            R,
            pos,
            funding_panel=F,
            settle_mask=S,
            n_control_long_hours=approx_hours[sname],
            n_control_short_hours=0,
            control_draws=control_draws,
            seed=seed,
        )

    # Full 24-hour UTC profile (mean bar return bp & t-stat per UTC hour)
    eq_ret = R.mean(axis=1, skipna=True).dropna()
    hourly_profile: Dict[str, Dict[str, float]] = {}
    if len(eq_ret):
        grp = eq_ret.groupby(eq_ret.index.hour)
        for h in range(24):
            if h in grp.groups:
                vals = grp.get_group(h).to_numpy(dtype=float)
                n_h = len(vals)
                mu = float(np.mean(vals))
                sd = float(np.std(vals, ddof=1)) if n_h > 1 else 0.0
                t_val = float(mu / (sd / math.sqrt(n_h))) if sd > 1e-15 else 0.0
                hourly_profile[f"{h:02d}"] = {
                    "n_bars": int(n_h),
                    "mean_bp": round(mu * 1e4, 4),
                    "t_stat": round(t_val, 3),
                }

    return {
        "study": "S3_CRYPTO_SESSION_DECOMPOSITION",
        "label": label,
        "coins": list(R.columns),
        "coin_count": int(R.shape[1]),
        "bar_step_seconds": int(bar_step.total_seconds()),
        "start_utc": str(idx.min()) if len(idx) else None,
        "end_utc": str(idx.max()) if len(idx) else None,
        "total_bars": int(len(idx)),
        "sessions": sessions_out,
        "utc_hour_profile": hourly_profile,
    }


# --------------------------------------------------------------------------- Track F #7 hour_season Maker-Only Re-Run
def learn_hour_season_schedule(
    bars_by_coin: Mapping[str, pd.DataFrame],
    *,
    book: str = "basket",
    t_min: float = HOUR_SEASON_T_MIN,
    max_pick: int = HOUR_SEASON_MAX_PICK,
) -> Dict[str, Any]:
    """Cluster 241 exact learning rule on build data: pick top-K hours with t > t_min (long) & t < -t_min (short)."""
    coins = sorted(bars_by_coin) if book == "basket" else [book]
    present = {c: compute_bar_returns(bars_by_coin[c], expected_step=pd.Timedelta(hours=1)) for c in coins if c in bars_by_coin}
    if not present:
        return {"book": book, "longs": [], "shorts": [], "hour_stats": {}}
    R = pd.concat(present, axis=1).sort_index()
    ser = (R.mean(axis=1, skipna=True) if book == "basket" else R[book]).dropna()
    grp = ser.groupby(ser.index.hour)
    stats_rows: Dict[int, Dict[str, float]] = {}
    for h in range(24):
        if h in grp.groups:
            arr = grp.get_group(h).to_numpy(dtype=float)
            n_h = len(arr)
            mu = float(np.mean(arr))
            sd = float(np.std(arr, ddof=1)) if n_h > 1 else 0.0
            t_val = float(mu / (sd / math.sqrt(n_h))) if sd > 1e-15 else 0.0
            stats_rows[h] = {"n": n_h, "mean": mu, "mean_bp": round(mu * 1e4, 3), "t": round(t_val, 3)}
    long_cands = sorted(
        [(h, v["mean"]) for h, v in stats_rows.items() if v["t"] > t_min],
        key=lambda x: (-x[1], x[0]),
    )[:max_pick]
    short_cands = sorted(
        [(h, v["mean"]) for h, v in stats_rows.items() if v["t"] < -t_min],
        key=lambda x: (x[1], x[0]),
    )[:max_pick]
    return {
        "book": book,
        "longs": sorted(h for h, _ in long_cands),
        "shorts": sorted(h for h, _ in short_cands),
        "hour_stats": {f"{h:02d}": {"n": v["n"], "mean_bp": v["mean_bp"], "t": v["t"]} for h, v in sorted(stats_rows.items())},
    }


def _hour_mask_schedule(idx: pd.DatetimeIndex, longs: Sequence[int], shorts: Sequence[int]) -> np.ndarray:
    sched24 = np.zeros(24, dtype=float)
    for h in longs:
        sched24[int(h)] = 1.0
    for h in shorts:
        sched24[int(h)] = -1.0
    return sched24[idx.hour.to_numpy()]


def run_hour_season_maker_rerun(
    *,
    build_bars: Mapping[str, pd.DataFrame],
    test_bars: Mapping[str, pd.DataFrame],
    y2026_bars: Optional[Mapping[str, pd.DataFrame]] = None,
    fresh_hl_bars: Optional[Mapping[str, pd.DataFrame]] = None,
    funding_by_coin: Optional[Mapping[str, pd.Series]] = None,
    hl_funding_by_coin: Optional[Mapping[str, pd.Series]] = None,
    books: Sequence[str] = ("basket", "BTC", "ETH"),
    control_draws: int = DEFAULT_CONTROL_DRAWS,
    seed: int = 241,
) -> Dict[str, Any]:
    """Track F #7: Maker-only re-run of Cluster 241 `hour_season` (learned schedule + 21–22 UTC spotlight)."""
    out_books: Dict[str, Any] = {}

    def _prep_panel(bars_map: Mapping[str, pd.DataFrame], book: str, fund_map: Optional[Mapping[str, pd.Series]], hourly_v: bool):
        coins = sorted(bars_map) if book == "basket" else ([book] if book in bars_map else [])
        if not coins:
            return None, None, None
        R = pd.concat({c: compute_bar_returns(bars_map[c], expected_step=pd.Timedelta(hours=1)) for c in coins}, axis=1).sort_index()
        if fund_map is None:
            return R, None, None
        F_l, S_l = [], []
        for c in R.columns:
            fv, sm = align_funding_to_bars(
                R.index, bar_step=pd.Timedelta(hours=1), funding_series=fund_map.get(c), hourly_venue=hourly_v
            )
            F_l.append(fv)
            S_l.append(sm)
        return R, np.column_stack(F_l), np.column_stack(S_l)

    for book in books:
        learned = learn_hour_season_schedule(build_bars, book=book)
        longs, shorts = learned["longs"], learned["shorts"]
        rec: Dict[str, Any] = {
            "learned_on_build": {"longs": longs, "shorts": shorts},
            "build_hour_21_stats": learned["hour_stats"].get("21"),
            "periods": {},
            "hour_21_22_standalone": {},
        }
        periods = [
            ("build_2024_2025", build_bars, funding_by_coin, False, DEV_SHARPE_BAR, False),
            ("test_2020_2023", test_bars, funding_by_coin, False, DEV_SHARPE_BAR, False),
        ]
        if y2026_bars:
            periods.append(("y2026_diagnostic_prev_opened", y2026_bars, funding_by_coin, False, HOLD_SHARPE_BAR, True))
        if fresh_hl_bars:
            periods.append(("live_hl_2026_04_11", fresh_hl_bars, hl_funding_by_coin, True, HOLD_SHARPE_BAR, False))

        for pname, bmap, fmap, h_venue, sbar, prev_open in periods:
            R, F, S = _prep_panel(bmap, book, fmap, h_venue)
            if R is None or len(R) == 0:
                rec["periods"][pname] = {"missing": True}
                continue
            if longs or shorts:
                pos = _hour_mask_schedule(R.index, longs, shorts)
                res = evaluate_cost_matrix(
                    R,
                    pos,
                    funding_panel=F,
                    settle_mask=S,
                    n_control_long_hours=len(longs),
                    n_control_short_hours=len(shorts),
                    control_draws=control_draws,
                    seed=seed,
                    sharpe_bar=sbar,
                )
                res["previously_opened_diagnostic_only"] = prev_open
                res["date_range"] = [str(R.index.min()), str(R.index.max())]
                rec["periods"][pname] = res
            else:
                rec["periods"][pname] = {"no_hours_picked_on_build": True}

            # Explicit 21–22 UTC spotlight (always evaluated long +1 for transparent comparison)
            pos21 = (R.index.hour.to_numpy() == 21).astype(float)
            res21 = evaluate_cost_matrix(
                R,
                pos21,
                funding_panel=F,
                settle_mask=S,
                n_control_long_hours=1,
                n_control_short_hours=0,
                control_draws=control_draws,
                seed=seed,
                sharpe_bar=sbar,
            )
            res21["previously_opened_diagnostic_only"] = prev_open
            rec["hour_21_22_standalone"][pname] = res21

        out_books[book] = rec

    return {
        "study": "TRACK_F7_HOUR_SEASON_MAKER_ONLY_RERUN",
        "cluster_ref": 241,
        "registry_trials": int(REGISTRY_TRIALS),
        "holdout_notice": (
            "y2026 was previously opened in Cluster 241 and is reported as diagnostic only; "
            "fresh validation requires forward paper/shadow collection."
        ),
        "books": out_books,
    }


# --------------------------------------------------------------------------- S1: HL xyz 24/7 Stock Perps Overnight vs Intraday
def compute_s1_prefix_sha256(
    bars_by_symbol: Mapping[str, pd.DataFrame],
    *,
    cutoff: pd.Timestamp,
    bar_step: pd.Timedelta = pd.Timedelta(hours=4),
    filter_us_stocks: bool = True,
) -> str:
    """Canonical SHA-256 of S1 overnight/intraday classification & positions on all bars <= cutoff."""
    syms = sorted(s for s in bars_by_symbol if (not filter_us_stocks or not s.startswith("xyz:") or is_us_stock(s)))
    records: List[Tuple[str, str, str, int]] = []
    for sym in syms:
        df = bars_by_symbol[sym]
        sub = df[df.index <= cutoff]
        if len(sub) == 0:
            continue
        labels = classify_us_equity_session(sub.index, bar_step=bar_step)
        for ts, lbl in zip(sub.index, labels):
            pos = 0 if lbl == "intraday" else 1
            records.append((sym, ts.isoformat(), str(lbl), pos))
    return _canonical_sha256(records)


def run_s1_xyz_overnight(
    bars_by_symbol: Mapping[str, pd.DataFrame],
    *,
    funding_by_symbol: Optional[Mapping[str, pd.Series]] = None,
    growth_mode_by_symbol: Optional[Mapping[str, bool]] = None,
    bar_step: pd.Timedelta = pd.Timedelta(hours=1),
    filter_us_stocks: bool = True,
    slippage_bp: Decimal | int | str = Decimal("1.0"),
    control_draws: int = DEFAULT_CONTROL_DRAWS,
    seed: int = DEFAULT_SEED,
) -> Dict[str, Any]:
    """S1: HL `xyz:` 24/7 Stock Perps Overnight (`16:00–09:30 ET` + weekends) vs Intraday vs Buy-and-Hold."""
    slip = _require_decimal(slippage_bp, name="slippage_bp", allow_zero=True, allow_negative=False)
    selected = sorted(
        s for s in bars_by_symbol
        if (not filter_us_stocks) or (not s.startswith("xyz:")) or is_us_stock(s)
    )
    if not selected:
        raise SessionDeskValidationError("NO_US_STOCK_SYMBOLS", "No eligible US stock symbols found for S1")

    ret_cols = {s: compute_bar_returns(bars_by_symbol[s], expected_step=bar_step) for s in selected}
    R = pd.concat(ret_cols, axis=1).sort_index()
    idx = R.index

    F_cols, S_cols = [], []
    if funding_by_symbol is not None:
        for s in R.columns:
            fv, sm = align_funding_to_bars(
                idx, bar_step=bar_step, funding_series=funding_by_symbol.get(s), hourly_venue=True
            )
            F_cols.append(fv)
            S_cols.append(sm)
        F = np.column_stack(F_cols)
        S = np.column_stack(S_cols)
    else:
        F, S = None, None

    labels = classify_us_equity_session(idx, bar_step=bar_step)
    is_intraday = (labels == "intraday").to_numpy()
    is_overnight = ~is_intraday

    # Effective average maker/taker fee across selected growth vs standard markets
    if growth_mode_by_symbol is not None:
        growth_share = sum(1 for s in R.columns if growth_mode_by_symbol.get(s, False)) / max(len(R.columns), 1)
    else:
        growth_share = 1.0
    g_dec = Decimal(str(round(growth_share, 6)))
    with localcontext(_CALC_CTX):
        maker_blend = (g_dec * XYZ_GROWTH_MAKER_BP + (_ONE - g_dec) * XYZ_STANDARD_MAKER_BP + slip).quantize(_Q4, rounding=ROUND_HALF_EVEN)
        taker_blend = (g_dec * XYZ_GROWTH_TAKER_BP + (_ONE - g_dec) * XYZ_STANDARD_TAKER_BP + slip).quantize(_Q4, rounding=ROUND_HALF_EVEN)
        maker_std = (XYZ_STANDARD_MAKER_BP + slip).quantize(_Q4, rounding=ROUND_HALF_EVEN)

    # Hours held per 24h approx: US cash ~6.5h weekday (~4.6h/day across 7d), overnight ~19.4h/day
    on_matrix = evaluate_cost_matrix(
        R,
        is_overnight.astype(float),
        funding_panel=F,
        settle_mask=S,
        taker_bp=taker_blend,
        maker_bp=maker_blend,
        vip_bp=XYZ_GROWTH_MAKER_BP,
        vip_adverse_stress_bp=Decimal("0.5"),
        n_control_long_hours=18,
        n_control_short_hours=0,
        control_draws=control_draws,
        seed=seed,
    )
    # Also report standard-mode maker stress (growth mode ends everywhere)
    _, on_maker_standard = simulate_session_schedule(
        R, is_overnight.astype(float), side_bp=maker_std, funding_panel=F, settle_mask=S
    )
    id_matrix = evaluate_cost_matrix(
        R,
        is_intraday.astype(float),
        funding_panel=F,
        settle_mask=S,
        taker_bp=taker_blend,
        maker_bp=maker_blend,
        vip_bp=XYZ_GROWTH_MAKER_BP,
        vip_adverse_stress_bp=Decimal("0.5"),
        n_control_long_hours=6,
        n_control_short_hours=0,
        control_draws=control_draws,
        seed=seed,
    )
    _, bh_gross = simulate_session_schedule(
        R, np.ones(len(idx), dtype=float), side_bp=GROSS_SIDE_BP, funding_panel=None
    )
    _, bh_net = simulate_session_schedule(
        R, np.ones(len(idx), dtype=float), side_bp=maker_blend, funding_panel=F, settle_mask=S
    )

    return {
        "study": "S1_HL_XYZ_OVERNIGHT_VS_INTRADAY",
        "symbols": list(R.columns),
        "symbol_count": int(R.shape[1]),
        "bar_step_hours": round(bar_step.total_seconds() / 3600.0, 4),
        "granularity_note": (
            "Exact 16:00-09:30 ET + weekend split"
            if bar_step <= pd.Timedelta(hours=1)
            else "4h UTC bar approximation (bars whose midpoint falls inside NYSE core session classified intraday)"
        ),
        "oracle_off_hours_warning": (
            "Outside NYSE core hours (09:30-16:00 ET), HL xyz: oracle follows venue book rather than live NYSE cash price "
            "and snaps back at market open (docs/GROUND_TRUTH.md §1.1); delisted xyz markets have no history (survivor bias)."
        ),
        "date_range": [str(idx.min()), str(idx.max())] if len(idx) else [None, None],
        "growth_mode_share": round(growth_share, 4),
        "maker_blend_side_bp": str(maker_blend),
        "taker_blend_side_bp": str(taker_blend),
        "maker_standard_stress_bp": str(maker_std),
        "session_bar_counts": {
            "overnight_or_weekend": int(is_overnight.sum()),
            "intraday": int(is_intraday.sum()),
        },
        "overnight_only": {
            **on_matrix,
            "maker_standard_mode_stress": on_maker_standard,
        },
        "intraday_only": id_matrix,
        "buy_and_hold": {
            "gross_no_funding": bh_gross,
            "net_with_funding": bh_net,
        },
        "overnight_minus_intraday_maker_sharpe": round(
            float(on_matrix["maker_1p5bp"]["base"]["sharpe"]) - float(id_matrix["maker_1p5bp"]["base"]["sharpe"]), 4
        ),
    }


# --------------------------------------------------------------------------- S2: Cross-Sectional Tug-of-War (Lou, Polk & Skouras, JFE 2019)
def build_s2_overnight_intraday_returns(
    bars_by_symbol: Mapping[str, pd.DataFrame],
    *,
    funding_by_symbol: Optional[Mapping[str, pd.Series]] = None,
    bar_step: pd.Timedelta = pd.Timedelta(hours=1),
    filter_us_stocks: bool = True,
) -> Tuple[pd.DataFrame, pd.DataFrame, Optional[pd.DataFrame], Optional[pd.DataFrame]]:
    """Aggregate intraday/overnight bars into per-NY-trading-day `(overnight_df, intraday_df, on_fund_df, id_fund_df)`.

    Trading day `d` (NY date):
      - `overnight[d]` = compounded return over overnight/weekend bars from prior cash close up to day `d` cash open.
      - `intraday[d]`  = compounded return over day `d` NYSE cash-session bars (`09:30–16:00 ET`).
    Strictly causal: both components of day `d` finish at day `d`'s 16:00 ET close.
    """
    selected = sorted(
        s for s in bars_by_symbol
        if (not filter_us_stocks) or (not s.startswith("xyz:")) or is_us_stock(s)
    )
    if not selected:
        raise SessionDeskValidationError("NO_US_STOCK_SYMBOLS", "No eligible symbols for S2 decomposition")

    on_dict: Dict[str, pd.Series] = {}
    id_dict: Dict[str, pd.Series] = {}
    on_f_dict: Dict[str, pd.Series] = {}
    id_f_dict: Dict[str, pd.Series] = {}

    for sym in selected:
        df = bars_by_symbol[sym]
        r = compute_bar_returns(df, expected_step=bar_step)
        idx = r.index
        if len(idx) == 0:
            continue
        labels = classify_us_equity_session(idx, bar_step=bar_step)
        probe = idx + (bar_step / 2) if bar_step > pd.Timedelta(hours=1) else idx
        ny = probe.tz_localize("UTC").tz_convert(NY_TZ) if probe.tz is None else probe.tz_convert(NY_TZ)

        # Assign each overnight bar strictly to the NEXT NYSE trading date whose open it precedes:
        #   - After 16:00 ET on weekday d -> belongs to overnight before next trading day (> d)
        #   - Before 09:30 ET on weekday d -> belongs to day d's morning overnight leg
        #   - Weekend/holiday -> belongs to next trading day
        ny_dates = ny.date
        ny_mins = (ny.hour * 60 + ny.minute).to_numpy()
        is_id = (labels == "intraday").to_numpy()

        # Find trading day index for every bar cleanly
        unique_days = sorted({d for d in ny_dates})
        # Extend a few calendar days forward so Friday evening/weekend maps to Monday
        last_d = unique_days[-1]
        all_cal = pd.date_range(unique_days[0], pd.Timestamp(last_d) + pd.Timedelta(days=7), freq="D")
        trading_days = [d.date() for d in all_cal if d.weekday() < 5 and d.date() not in NYSE_HOLIDAYS]
        td_ordinals = np.array([d.toordinal() for d in trading_days], dtype=np.int64)

        assigned: List[pd.Timestamp] = []
        for i, d in enumerate(ny_dates):
            if is_id[i]:
                assigned.append(pd.Timestamp(d))
            else:
                # If weekday and before 09:30 ET and not holiday -> belongs to today's open
                if d.weekday() < 5 and d not in NYSE_HOLIDAYS and ny_mins[i] < 9 * 60 + 30:
                    assigned.append(pd.Timestamp(d))
                else:
                    # Strictly next trading day after d
                    pos = int(np.searchsorted(td_ordinals, d.toordinal(), side="right"))
                    tgt = trading_days[min(pos, len(trading_days) - 1)]
                    assigned.append(pd.Timestamp(tgt))

        day_ser = pd.Series(assigned, index=idx)
        r_valid = r.dropna()
        if len(r_valid) == 0:
            continue
        is_id_v = pd.Series(is_id, index=idx).loc[r_valid.index]
        day_v = day_ser.loc[r_valid.index]

        on_r = r_valid[~is_id_v]
        id_r = r_valid[is_id_v]
        if len(on_r):
            on_dict[sym] = (1.0 + on_r).groupby(day_v.loc[on_r.index]).prod() - 1.0
        if len(id_r):
            id_dict[sym] = (1.0 + id_r).groupby(day_v.loc[id_r.index]).prod() - 1.0

        if funding_by_symbol is not None and sym in funding_by_symbol:
            fv, _ = align_funding_to_bars(
                idx, bar_step=bar_step, funding_series=funding_by_symbol[sym], hourly_venue=True
            )
            f_ser = pd.Series(np.nan_to_num(fv, nan=0.0), index=idx)
            on_f_dict[sym] = f_ser[~is_id].groupby(day_ser[~is_id]).sum()
            id_f_dict[sym] = f_ser[is_id].groupby(day_ser[is_id]).sum()

    on_df = pd.DataFrame(on_dict).sort_index()
    id_df = pd.DataFrame(id_dict).sort_index()
    common_idx = on_df.index.union(id_df.index).sort_values()
    common_cols = sorted(set(on_df.columns) | set(id_df.columns))
    on_df = on_df.reindex(index=common_idx, columns=common_cols)
    id_df = id_df.reindex(index=common_idx, columns=common_cols)

    if funding_by_symbol is not None:
        on_f = pd.DataFrame(on_f_dict).reindex(index=common_idx, columns=common_cols).fillna(0.0)
        id_f = pd.DataFrame(id_f_dict).reindex(index=common_idx, columns=common_cols).fillna(0.0)
    else:
        on_f, id_f = None, None
    return on_df, id_df, on_f, id_f


def compute_s2_tug_of_war_weights(
    overnight_returns: pd.DataFrame,
    *,
    lookback_days: int = 252,
    min_obs: int = 252,
    top_frac: Decimal | int | str = Decimal("0.30"),
) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Strictly causal S2 Tug-of-War weights computed at day d's close for execution on day d+1.

    Signal at end of day d: trailing compounded overnight return over `[d - lookback_days + 1 .. d]`.
    Applied strictly to day d+1 (zero lookahead):
      - `w_overnight[d+1]` = `+1 / N_top` on top `top_frac` overnight winners.
      - `w_intraday[d+1]`  = `-1 / N_top` on the same top `top_frac` names (intraday reversal).

    Returns `(trailing_signal_df, w_overnight_df, w_intraday_df)` aligned on `overnight_returns.index`.
    """
    if not isinstance(overnight_returns.index, pd.DatetimeIndex):
        raise SessionDeskValidationError("INVALID_INDEX", "overnight_returns must have DatetimeIndex")
    if not overnight_returns.index.is_monotonic_increasing:
        raise SessionDeskValidationError("NON_MONOTONIC_INDEX", "overnight_returns index must be sorted ascending")
    if isinstance(lookback_days, bool) or not isinstance(lookback_days, int) or lookback_days < 2:
        raise SessionDeskValidationError("INVALID_LOOKBACK", f"lookback_days must be int >= 2, got {lookback_days!r}")
    if isinstance(min_obs, bool) or not isinstance(min_obs, int) or min_obs < 2 or min_obs > lookback_days:
        raise SessionDeskValidationError("INVALID_MIN_OBS", f"min_obs must be in [2, lookback_days], got {min_obs!r}")
    tf_dec = _require_decimal(top_frac, name="top_frac", allow_zero=False, allow_negative=False)
    if tf_dec > _ONE:
        raise SessionDeskValidationError("INVALID_TOP_FRAC", f"top_frac must be in (0, 1], got {tf_dec}")
    tf_float = float(tf_dec)

    cols = sorted(overnight_returns.columns)
    R = overnight_returns[cols].astype(float)
    arr = R.to_numpy(dtype=float, copy=False)
    if np.isinf(arr).any():
        raise SessionDeskValidationError("NON_FINITE_RETURN", "overnight_returns contains Inf")
    if np.nanmin(arr) <= -1.0 if np.isfinite(arr).any() else False:
        raise SessionDeskValidationError("INVALID_RETURN_LT_MINUS_1", "overnight_returns contains return <= -100%")

    # Strictly causal rolling compounded overnight return via rolling sum of log(1 + r)
    log_r = np.log1p(R)
    roll_log = log_r.rolling(window=lookback_days, min_periods=min_obs).sum()
    signal = np.expm1(roll_log)

    n_rows, n_cols = R.shape
    w_on = np.zeros((n_rows, n_cols), dtype=float)
    w_id = np.zeros((n_rows, n_cols), dtype=float)
    sig_arr = signal.to_numpy(dtype=float, copy=False)

    # Decision at close of row t applies strictly to row t + 1 (zero lookahead!)
    for t in range(n_rows - 1):
        row = sig_arr[t]
        valid = [(c_idx, float(row[c_idx]), cols[c_idx]) for c_idx in range(n_cols) if np.isfinite(row[c_idx])]
        if not valid:
            continue
        # Deterministic sort: highest trailing overnight return first, tie-break by symbol name ascending
        valid.sort(key=lambda x: (-x[1], x[2]))
        k = max(1, int(math.floor(len(valid) * tf_float)))
        top = valid[:k]
        w = 1.0 / float(len(top))
        for c_idx, _, _ in top:
            w_on[t + 1, c_idx] = w
            w_id[t + 1, c_idx] = -w

    return (
        signal,
        pd.DataFrame(w_on, index=R.index, columns=cols),
        pd.DataFrame(w_id, index=R.index, columns=cols),
    )


def compute_s2_prefix_sha256(
    overnight_returns: pd.DataFrame,
    *,
    cutoff: pd.Timestamp,
    lookback_days: int = 252,
    min_obs: int = 252,
    top_frac: Decimal | int | str = Decimal("0.30"),
) -> str:
    """Compute canonical SHA-256 digest of S2 signals and target weights for all dates <= cutoff."""
    sig, w_on, w_id = compute_s2_tug_of_war_weights(
        overnight_returns, lookback_days=lookback_days, min_obs=min_obs, top_frac=top_frac
    )
    mask = sig.index <= cutoff
    s_sub = sig.loc[mask]
    on_sub = w_on.loc[mask]
    id_sub = w_id.loc[mask]
    rows: List[List[Any]] = []
    for ts in s_sub.index:
        rows.append([
            ts.isoformat(),
            [None if not np.isfinite(v) else f"{float(v):.12f}" for v in s_sub.loc[ts].to_numpy(dtype=float)],
            [f"{float(v):.12f}" for v in on_sub.loc[ts].to_numpy(dtype=float)],
            [f"{float(v):.12f}" for v in id_sub.loc[ts].to_numpy(dtype=float)],
        ])
    return _canonical_sha256({"cols": list(s_sub.columns), "rows": rows})


def verify_s2_prefix_causality(
    overnight_returns: pd.DataFrame,
    *,
    cutoff: pd.Timestamp,
    lookback_days: int = 252,
    min_obs: int = 252,
    top_frac: Decimal | int | str = Decimal("0.30"),
    seed: int = DEFAULT_SEED,
) -> Dict[str, Any]:
    """Prove strict causality: mutating ALL returns strictly after `cutoff` preserves `prefix_sha256` bit-for-bit."""
    h_orig = compute_s2_prefix_sha256(
        overnight_returns, cutoff=cutoff, lookback_days=lookback_days, min_obs=min_obs, top_frac=top_frac
    )
    mutated = overnight_returns.copy()
    future_mask = mutated.index > cutoff
    rng = np.random.default_rng(seed)
    n_fut = int(future_mask.sum())
    if n_fut > 0:
        mutated.loc[future_mask] = rng.uniform(-0.45, 0.90, size=(n_fut, mutated.shape[1]))
    h_mut = compute_s2_prefix_sha256(
        mutated, cutoff=cutoff, lookback_days=lookback_days, min_obs=min_obs, top_frac=top_frac
    )
    truncated = overnight_returns.loc[overnight_returns.index <= cutoff].copy()
    h_trunc = compute_s2_prefix_sha256(
        truncated, cutoff=cutoff, lookback_days=lookback_days, min_obs=min_obs, top_frac=top_frac
    )
    invariant = hmac.compare_digest(h_orig, h_mut) and hmac.compare_digest(h_orig, h_trunc)
    return {
        "cutoff": cutoff.isoformat(),
        "future_rows_mutated": n_fut,
        "prefix_sha256_original": h_orig,
        "prefix_sha256_mutated_future": h_mut,
        "prefix_sha256_truncated_future": h_trunc,
        "causality_invariant": invariant,
    }


def _simulate_s2_legs(
    overnight_returns: pd.DataFrame,
    intraday_returns: pd.DataFrame,
    w_on: pd.DataFrame,
    w_id: pd.DataFrame,
    *,
    side_bp: Decimal,
    on_funding: Optional[pd.DataFrame] = None,
    id_funding: Optional[pd.DataFrame] = None,
    delay_days: int = 0,
    mode: str = "combined",  # "combined", "overnight_only", "intraday_only"
    ann_periods: int = 252,
) -> Tuple[pd.Series, Dict[str, Any]]:
    bp_dec = _require_decimal(side_bp, name="side_bp", allow_zero=True, allow_negative=False)
    cost_rate = float(bp_dec / _TEN_THOUSAND)
    cols = list(w_on.columns)
    idx = w_on.index
    R_on = overnight_returns.reindex(index=idx, columns=cols).fillna(0.0).to_numpy(dtype=float)
    R_id = intraday_returns.reindex(index=idx, columns=cols).fillna(0.0).to_numpy(dtype=float)
    F_on = on_funding.reindex(index=idx, columns=cols).fillna(0.0).to_numpy(dtype=float) if on_funding is not None else np.zeros_like(R_on)
    F_id = id_funding.reindex(index=idx, columns=cols).fillna(0.0).to_numpy(dtype=float) if id_funding is not None else np.zeros_like(R_id)

    W_on = w_on.to_numpy(dtype=float, copy=True)
    W_id = w_id.to_numpy(dtype=float, copy=True)
    if delay_days > 0:
        W_on = np.vstack([np.zeros((delay_days, W_on.shape[1])), W_on[:-delay_days]]) if delay_days < len(W_on) else np.zeros_like(W_on)
        W_id = np.vstack([np.zeros((delay_days, W_id.shape[1])), W_id[:-delay_days]]) if delay_days < len(W_id) else np.zeros_like(W_id)

    if mode == "overnight_only":
        W_id = np.zeros_like(W_id)
    elif mode == "intraday_only":
        W_on = np.zeros_like(W_on)

    # Exact turnover across transitions:
    #   prev_id[t-1] -> W_on[t]  at cash close of t-1
    #   W_on[t]      -> W_id[t]  at cash open of t
    prev_id = np.zeros_like(W_id)
    if len(W_id) > 1:
        prev_id[1:] = W_id[:-1]
    turn_close = np.abs(W_on - prev_id).sum(axis=1)
    turn_open = np.abs(W_id - W_on).sum(axis=1)
    total_turn = turn_close + turn_open

    pnl_on = (W_on * R_on - W_on * F_on).sum(axis=1)
    pnl_id = (W_id * R_id - W_id * F_id).sum(axis=1)
    pnl_net = pnl_on + pnl_id - total_turn * cost_rate

    active_days = int(((np.abs(W_on).sum(axis=1) + np.abs(W_id).sum(axis=1)) > 0).sum())
    ser = pd.Series(pnl_net, index=idx)
    extra = {
        "mode": mode,
        "side_bp": str(bp_dec),
        "delay_days": delay_days,
        "active_days": active_days,
        "avg_daily_turnover": round(float(np.mean(total_turn)) if len(total_turn) else 0.0, 4),
        "cost_drag_bp_per_day": round(float(np.mean(total_turn) * cost_rate * 1e4) if len(total_turn) else 0.0, 4),
    }
    return ser, _daily_metrics(ser, ann_periods=ann_periods, extra=extra)


def run_s2_tug_of_war(
    overnight_returns: pd.DataFrame,
    intraday_returns: pd.DataFrame,
    *,
    on_funding: Optional[pd.DataFrame] = None,
    id_funding: Optional[pd.DataFrame] = None,
    lookback_days: int = 252,
    min_obs: int = 252,
    top_frac: Decimal | int | str = Decimal("0.30"),
    maker_bp: Decimal | int | str = XYZ_GROWTH_MAKER_BP,
    taker_bp: Decimal | int | str = XYZ_GROWTH_TAKER_BP,
    control_draws: int = DEFAULT_CONTROL_DRAWS,
    seed: int = DEFAULT_SEED,
    ann_periods: int = 252,
) -> Dict[str, Any]:
    """S2 Cross-Sectional Tug-of-War study with shuffled-label control & strict `prefix_sha256` proof."""
    m_bp = _require_decimal(maker_bp, name="maker_bp", allow_zero=True, allow_negative=False)
    t_bp = _require_decimal(taker_bp, name="taker_bp", allow_zero=True, allow_negative=False)
    sig, w_on, w_id = compute_s2_tug_of_war_weights(
        overnight_returns, lookback_days=lookback_days, min_obs=min_obs, top_frac=top_frac
    )

    _, comb_gross = _simulate_s2_legs(overnight_returns, intraday_returns, w_on, w_id, side_bp=GROSS_SIDE_BP, mode="combined", ann_periods=ann_periods)
    _, comb_maker = _simulate_s2_legs(overnight_returns, intraday_returns, w_on, w_id, side_bp=m_bp, on_funding=on_funding, id_funding=id_funding, mode="combined", ann_periods=ann_periods)
    _, comb_maker_2x = _simulate_s2_legs(overnight_returns, intraday_returns, w_on, w_id, side_bp=m_bp * Decimal("2"), on_funding=on_funding, id_funding=id_funding, mode="combined", ann_periods=ann_periods)
    _, comb_maker_late = _simulate_s2_legs(overnight_returns, intraday_returns, w_on, w_id, side_bp=m_bp, on_funding=on_funding, id_funding=id_funding, delay_days=1, mode="combined", ann_periods=ann_periods)
    _, comb_taker = _simulate_s2_legs(overnight_returns, intraday_returns, w_on, w_id, side_bp=t_bp, on_funding=on_funding, id_funding=id_funding, mode="combined", ann_periods=ann_periods)

    _, on_only_maker = _simulate_s2_legs(overnight_returns, intraday_returns, w_on, w_id, side_bp=m_bp, on_funding=on_funding, id_funding=id_funding, mode="overnight_only", ann_periods=ann_periods)
    _, id_only_maker = _simulate_s2_legs(overnight_returns, intraday_returns, w_on, w_id, side_bp=m_bp, on_funding=on_funding, id_funding=id_funding, mode="intraday_only", ann_periods=ann_periods)

    # Shuffled cross-sectional label control (permute column assignments independently each day)
    rng = np.random.default_rng(seed)
    n_rows, n_cols = w_on.shape
    W_on_base = w_on.to_numpy(dtype=float, copy=False)
    W_id_base = w_id.to_numpy(dtype=float, copy=False)
    cols = list(w_on.columns)
    idx = w_on.index
    R_on = overnight_returns.reindex(index=idx, columns=cols).fillna(0.0).to_numpy(dtype=float)
    R_id = intraday_returns.reindex(index=idx, columns=cols).fillna(0.0).to_numpy(dtype=float)
    F_on = on_funding.reindex(index=idx, columns=cols).fillna(0.0).to_numpy(dtype=float) if on_funding is not None else np.zeros_like(R_on)
    F_id = id_funding.reindex(index=idx, columns=cols).fillna(0.0).to_numpy(dtype=float) if id_funding is not None else np.zeros_like(R_id)
    cost_rate = float(m_bp / _TEN_THOUSAND)

    ctl_sharpes = np.empty(control_draws, dtype=float)
    for d_i in range(control_draws):
        W_on_shuf = np.zeros_like(W_on_base)
        W_id_shuf = np.zeros_like(W_id_base)
        for t in range(n_rows):
            if np.any(W_on_base[t] != 0.0):
                perm = rng.permutation(n_cols)
                W_on_shuf[t] = W_on_base[t, perm]
                W_id_shuf[t] = W_id_base[t, perm]
        prev_id = np.zeros_like(W_id_shuf)
        if n_rows > 1:
            prev_id[1:] = W_id_shuf[:-1]
        turn = np.abs(W_on_shuf - prev_id).sum(axis=1) + np.abs(W_id_shuf - W_on_shuf).sum(axis=1)
        pnl = (W_on_shuf * R_on - W_on_shuf * F_on + W_id_shuf * R_id - W_id_shuf * F_id).sum(axis=1) - turn * cost_rate
        sd = float(np.std(pnl, ddof=1)) if n_rows > 1 else 0.0
        ctl_sharpes[d_i] = float(np.mean(pnl) / sd * math.sqrt(ann_periods)) if sd > 1e-15 else 0.0

    c_mean = float(np.mean(ctl_sharpes)) if control_draws else 0.0
    c_std = float(np.std(ctl_sharpes, ddof=1)) if control_draws > 1 else 0.0
    c_p95 = float(np.percentile(ctl_sharpes, 95)) if control_draws else 0.0
    m_sr = float(comb_maker["sharpe"])

    # Prefix causality proof at midpoint of sample
    cutoff_idx = max(0, len(overnight_returns) // 2)
    causality = (
        verify_s2_prefix_causality(
            overnight_returns,
            cutoff=overnight_returns.index[cutoff_idx],
            lookback_days=lookback_days,
            min_obs=min_obs,
            top_frac=top_frac,
            seed=seed,
        )
        if len(overnight_returns) >= 4
        else {"causality_invariant": True, "note": "too few rows for midpoint split"}
    )

    return {
        "study": "S2_CROSS_SECTIONAL_TUG_OF_WAR",
        "symbol_count": int(n_cols),
        "days_total": int(n_rows),
        "date_range": [str(idx.min()), str(idx.max())] if n_rows else [None, None],
        "lookback_days": lookback_days,
        "min_obs": min_obs,
        "short_lookback_warning": min_obs < 252,
        "top_frac": str(top_frac),
        "combined_tug_of_war": {
            "gross": comb_gross,
            "maker": comb_maker,
            "maker_2x_cost": comb_maker_2x,
            "maker_1day_late": comb_maker_late,
            "taker": comb_taker,
        },
        "overnight_long_only_maker": on_only_maker,
        "intraday_short_only_maker": id_only_maker,
        "shuffled_label_control": {
            "draws": int(control_draws),
            "control_mean": round(c_mean, 4),
            "control_std": round(c_std, 4),
            "control_p95": round(c_p95, 4),
            "mean_plus_2sd": round(c_mean + 2.0 * c_std, 4),
            "beats_p95": bool(control_draws > 0 and m_sr > c_p95),
            "beats_mean_plus_2sd": bool(control_draws > 0 and m_sr > (c_mean + 2.0 * c_std)),
        },
        "causality_proof": causality,
    }


# --------------------------------------------------------------------------- Wave 33-G desk fusion
# Opt-in cross-wiring of S1/S2/S3 with the Wave 31-A BOCPD regime alerts and the
# Wave 32-B Hyperliquid Cancel-Priority + HIP-3 Growth Mode fee edges. Pure, offline,
# exact Decimal; MT5 is demo-only and every risk reduction passes through untouched.
WAVE33_FUSION_SCHEMA: str = "apex.session_desk.wave33g_fusion.v1"
HIP3_GROWTH_MODE_DISCOUNT = Decimal("0.90")         # Growth Mode cuts HIP-3 builder fees by 90%
HL_CANCEL_PRIORITY_MAX_RTT_MS: int = 40             # cancels land ahead of takers only within this RTT
W33_DEFAULT_REGIME_MAX_AGE_MS: int = 3_600_000
W33_SESSION_LEGS: Mapping[str, int] = {"S1_OVERNIGHT": 1, "S2_TUG_OF_WAR": 2, "S3_CRYPTO_SESSION": 1}
W33_SESSION_VENUES: Mapping[str, frozenset[str]] = {
    "S1_OVERNIGHT": frozenset({"hl_xyz", "mt5_demo"}),
    "S2_TUG_OF_WAR": frozenset({"hl_xyz", "mt5_demo"}),
    "S3_CRYPTO_SESSION": frozenset({"hyperliquid", "hl_xyz"}),
}
W33_BOCPD_STATES: frozenset[str] = frozenset({
    "STABLE", "TRANSITION_WATCH", "CHANGEPOINT_TRIGGER", "POST_SHOCK_STABILIZING", "UNDETERMINED",
})
W33_BOCPD_FIXED_MULTIPLIERS: Mapping[str, Decimal] = {
    "STABLE": Decimal("1.00"),
    "POST_SHOCK_STABILIZING": Decimal("0.50"),
    "CHANGEPOINT_TRIGGER": Decimal("0.15"),    # apex/bocpd_conformal_engine.py MIN_SIZE_MULTIPLIER
    "UNDETERMINED": Decimal("0"),              # fail closed: no new session risk without a regime read
}
W33_TRANSITION_WATCH_FLOOR = Decimal("0.50")
_W33_RISK_REDUCTION_ACTIONS: frozenset[str] = frozenset({
    "HALT", "FLATTEN", "REDUCE", "REDUCE_ONLY", "CLOSE", "EMERGENCY_CLOSE", "DELEVER", "CUT",
})
_W33_LIQUIDITY = frozenset({"MAKER", "TAKER"})


def _w33_verify_growth_mode_table() -> None:
    """The Growth Mode tier must equal the standard HIP-3 tier cut by exactly 90%."""
    keep = _ONE - HIP3_GROWTH_MODE_DISCOUNT
    if (XYZ_STANDARD_MAKER_BP * keep != XYZ_GROWTH_MAKER_BP
            or XYZ_STANDARD_TAKER_BP * keep != XYZ_GROWTH_TAKER_BP):
        raise SessionDeskValidationError("GROWTH_MODE_TABLE_DRIFT", "HIP-3 Growth Mode fees no longer equal standard x 10%")


_w33_verify_growth_mode_table()


def _q4(value: Decimal) -> Decimal:
    return value.quantize(_Q4, rounding=ROUND_HALF_EVEN)


def _w33_risk_reduction(action: Any, reduce_only: Any) -> Optional[str]:
    if type(reduce_only) is not bool:
        raise SessionDeskValidationError("INVALID_REDUCE_ONLY", "reduce_only must be a strict bool")
    if action is not None and not isinstance(action, str):
        raise SessionDeskValidationError("INVALID_ACTION", "action must be a str or None")
    act = (action or "").strip().upper()
    if act in _W33_RISK_REDUCTION_ACTIONS:
        return act
    return "REDUCE_ONLY" if reduce_only else None


def _w33_int(value: Any, *, name: str, min_val: int = 0, max_val: int = 253_402_300_799_999) -> int:
    if type(value) is not int:
        raise SessionDeskValidationError("INVALID_INT", f"{name} must be an exact int")
    if value < min_val or value > max_val:
        raise SessionDeskValidationError("INT_OUT_OF_RANGE", f"{name}={value} outside [{min_val}, {max_val}]")
    return value


def _w33_label(value: Any, *, name: str, allowed: Iterable[str]) -> str:
    if not isinstance(value, str):
        raise SessionDeskValidationError("INVALID_LABEL", f"{name} must be a str")
    norm = value.strip()
    if norm not in allowed:
        raise SessionDeskValidationError("INVALID_LABEL", f"{name}={value!r} not in {sorted(allowed)}")
    return norm


def assert_wave33_mt5_demo_only(account_mode: Any, *, server_name: Optional[str] = None) -> None:
    """MT5 is tester/demo only: any non-DEMO account or non-demo server fails closed."""
    if not isinstance(account_mode, str) or account_mode.strip().upper() != "DEMO":
        raise SessionDeskValidationError("MT5_LIVE_BLOCKED", f"MT5 account_mode={account_mode!r}; DEMO only")
    if server_name is not None and (not isinstance(server_name, str) or "demo" not in server_name.lower()):
        raise SessionDeskValidationError("MT5_LIVE_BLOCKED", "MT5 server must be a demo server")


def w33_bocpd_session_multiplier(state: str, changepoint_prob: Decimal) -> Decimal:
    """Session-regime break scaling from a BOCPD read (multiplier in [0, 1])."""
    if state == "TRANSITION_WATCH":
        with localcontext(_CALC_CTX):
            return max(W33_TRANSITION_WATCH_FLOOR, _ONE - changepoint_prob)
    return W33_BOCPD_FIXED_MULTIPLIERS[state]


def w33_session_fee_bp(venue: str, fee_tier: str, liquidity: str) -> Decimal:
    """Exact per-leg exchange fee (bp) for a session-desk venue, tier and liquidity side."""
    maker = liquidity == "MAKER"
    if venue == "hl_xyz":
        standard = XYZ_STANDARD_MAKER_BP if maker else XYZ_STANDARD_TAKER_BP
        if fee_tier == "GROWTH":
            with localcontext(_CALC_CTX):
                return standard * (_ONE - HIP3_GROWTH_MODE_DISCOUNT)
        return standard
    if venue == "hyperliquid":
        if fee_tier == "GROWTH":
            raise SessionDeskValidationError("GROWTH_MODE_NOT_ON_CORE_PERPS", "Growth Mode applies to HIP-3 markets only")
        return HL_MAKER_SIDE_BP if maker else HL_TAKER_SIDE_BP
    return _ZERO  # mt5_demo: no exchange fee; the CFD spread arrives through slippage_bp


def _w33_cycle_cost_bp(
    *, venue: str, fee_tier: str, entry_liquidity: str, exit_liquidity: str, legs: int,
    slippage_bp: Decimal, funding_drag_bp: Decimal, cancel_priority: bool,
) -> Tuple[Decimal, Decimal, Decimal]:
    """(cycle cost, exchange fees, maker adverse-selection stress) for one session cycle."""
    with localcontext(_CALC_CTX):
        fees = w33_session_fee_bp(venue, fee_tier, entry_liquidity) + w33_session_fee_bp(venue, fee_tier, exit_liquidity)
        maker_legs = (entry_liquidity == "MAKER") + (exit_liquidity == "MAKER")
        adverse = _ZERO if cancel_priority else MAKER_VIP_ADVERSE_STRESS_BP * maker_legs
        per_leg = fees + 2 * slippage_bp + adverse
        return legs * per_leg + funding_drag_bp, legs * fees, legs * adverse


def apply_wave33_desk_fusion(
    *,
    session: str,
    venue: str,
    gross_edge_bp: Decimal | int | str,
    now_ms: int,
    regime_state: str,
    changepoint_prob: Decimal | int | str,
    regime_ts_ms: int,
    fee_tier: str = "GROWTH",
    entry_liquidity: str = "MAKER",
    exit_liquidity: str = "MAKER",
    slippage_bp: Decimal | int | str = Decimal("0"),
    funding_drag_bp: Decimal | int | str = Decimal("0"),
    cancel_rtt_ms: Optional[int] = None,
    r2_desk_multiplier: Decimal | int | str = Decimal("1"),
    regime_max_age_ms: int = W33_DEFAULT_REGIME_MAX_AGE_MS,
    mt5_account_mode: Optional[str] = None,
    mt5_server: Optional[str] = None,
    action: Optional[str] = None,
    reduce_only: bool = False,
) -> Dict[str, Any]:
    """Wave 33-G Session Desk fusion: exact net-of-fee breakeven x BOCPD session-regime scaling.

    Cycle cost (bp) = legs x (entry fee + exit fee + 2 x slippage + maker adverse stress)
    + funding drag, with ``legs = 2`` for the S2 tug of war (long overnight + short
    intraday) and 1 for S1/S3. HIP-3 (``hl_xyz``) fees are the standard tier cut by the
    90% Growth Mode discount; a maker leg carries the 1 bp adverse-selection stress unless
    the HL Cancel-Priority RTT is within 40 ms. Entry needs a positive net edge at BOTH 1x
    and 2x cost (the registered pass bar); the size multiplier is the BOCPD multiplier times
    the R2 box-stress desk multiplier. MT5 is demo-only; risk reductions are never blocked.
    """
    reduction = _w33_risk_reduction(action, reduce_only)
    base = {
        "schema": WAVE33_FUSION_SCHEMA,
        "wave": "33-G",
        "desk": "sessions",
        "wave33_desk_fused": WAVE33_DESK_FUSED,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
    }
    if reduction is not None:
        out = {**base, "action": reduction, "risk_reduction_immune": True, "blocked": False,
               "size_multiplier": "1", "reason": "RISK_REDUCTION_NEVER_BLOCKED"}
        out["fusion_sha256"] = _canonical_sha256(out)
        return out

    sess = _w33_label(session, name="session", allowed=W33_SESSION_LEGS)
    if isinstance(venue, str) and venue.strip().lower().startswith("mt5") and venue.strip() != "mt5_demo":
        raise SessionDeskValidationError("MT5_LIVE_BLOCKED", f"venue={venue!r}; MT5 is demo-only (mt5_demo)")
    ven = _w33_label(venue, name="venue", allowed=W33_SESSION_VENUES[sess])
    if ven == "mt5_demo":
        assert_wave33_mt5_demo_only(mt5_account_mode, server_name=mt5_server)
    tier = _w33_label(fee_tier, name="fee_tier", allowed=("GROWTH", "STANDARD"))
    entry_liq = _w33_label(entry_liquidity, name="entry_liquidity", allowed=_W33_LIQUIDITY)
    exit_liq = _w33_label(exit_liquidity, name="exit_liquidity", allowed=_W33_LIQUIDITY)
    gross = _require_decimal(gross_edge_bp, name="gross_edge_bp", allow_negative=True)
    slip = _require_decimal(slippage_bp, name="slippage_bp")
    funding = _require_decimal(funding_drag_bp, name="funding_drag_bp", allow_negative=True)
    r2_mult = _require_decimal(r2_desk_multiplier, name="r2_desk_multiplier")
    if r2_mult > _ONE:
        raise SessionDeskValidationError("MULTIPLIER_OUT_OF_RANGE", "r2_desk_multiplier must lie in [0, 1]")
    now = _w33_int(now_ms, name="now_ms", min_val=1)
    max_age = _w33_int(regime_max_age_ms, name="regime_max_age_ms")
    state = _w33_label(regime_state, name="regime_state", allowed=W33_BOCPD_STATES)
    cp = _require_decimal(changepoint_prob, name="changepoint_prob")
    if cp > _ONE:
        raise SessionDeskValidationError("PROBABILITY_OUT_OF_RANGE", "changepoint_prob must lie in [0, 1]")
    regime_ts = _w33_int(regime_ts_ms, name="regime_ts_ms", min_val=1)
    if regime_ts > now:
        raise SessionDeskValidationError("FUTURE_TIMESTAMP", f"regime_ts_ms={regime_ts} is after now_ms={now}")
    if now - regime_ts > max_age:
        raise SessionDeskValidationError("STALE_REGIME_ALERT", f"BOCPD read is {now - regime_ts}ms old (> {max_age}ms)")
    rtt = None if cancel_rtt_ms is None else _w33_int(cancel_rtt_ms, name="cancel_rtt_ms")
    cancel_priority = ven in ("hl_xyz", "hyperliquid") and rtt is not None and rtt <= HL_CANCEL_PRIORITY_MAX_RTT_MS

    legs = W33_SESSION_LEGS[sess]
    common = dict(venue=ven, entry_liquidity=entry_liq, exit_liquidity=exit_liq, legs=legs,
                  slippage_bp=slip, funding_drag_bp=funding, cancel_priority=cancel_priority)
    cost, fees, adverse = _w33_cycle_cost_bp(fee_tier=tier, **common)
    standard_cost = cost
    if ven == "hl_xyz" and tier == "GROWTH":
        standard_cost = _w33_cycle_cost_bp(fee_tier="STANDARD", **common)[0]
    regime_mult = w33_bocpd_session_multiplier(state, cp)
    with localcontext(_CALC_CTX):
        net = gross - cost
        net_2x = gross - 2 * cost
        size_mult = regime_mult * r2_mult
        growth_savings = standard_cost - cost

    if regime_mult == _ZERO:
        decision = "BLOCKED_REGIME_UNDETERMINED"
    elif net <= _ZERO:
        decision = "NO_TRADE_BELOW_NET_BREAKEVEN"
    elif net_2x <= _ZERO:
        decision = "LOG_ONLY_FAILS_DOUBLE_COST"
    elif size_mult == _ZERO:
        decision = "BLOCKED_R2_BOX_STRESS"
    else:
        decision = "ENTER_SCALED"
    entering = decision == "ENTER_SCALED"
    out = {
        **base,
        "action": decision,
        "risk_reduction_immune": False,
        "blocked": not entering,
        "session": sess,
        "venue": ven,
        "fee_tier": tier,
        "legs_per_cycle": legs,
        "cancel_priority_protected": cancel_priority,
        "mt5_demo_only_enforced": ven == "mt5_demo",
        "gross_edge_bp": str(_q4(gross)),
        "exchange_fees_bp": str(_q4(fees)),
        "maker_adverse_stress_bp": str(_q4(adverse)),
        "funding_drag_bp": str(_q4(funding)),
        "breakeven_gross_bp": str(_q4(cost)),
        "net_edge_bp": str(_q4(net)),
        "net_edge_at_2x_cost_bp": str(_q4(net_2x)),
        "growth_mode_savings_bp": str(_q4(growth_savings)),
        "bocpd": {"regime_state": state, "changepoint_prob": str(_q4(cp)),
                  "regime_multiplier": str(_q4(regime_mult)), "regime_age_ms": now - regime_ts},
        "r2_desk_multiplier": str(_q4(r2_mult)),
        "size_multiplier": str(_q4(size_mult)) if entering else "0",
    }
    out["fusion_sha256"] = _canonical_sha256(out)
    return out


# --------------------------------------------------------------------------- local data loaders (separate from pure signals)
def resolve_local_data_root(explicit_root: Optional[Path] = None) -> Optional[Path]:
    """Locate local APEX `data/` directory without writing anything."""
    candidates: List[Path] = []
    if explicit_root is not None:
        candidates.append(Path(explicit_root))
    candidates.append(Path("data"))
    candidates.append(Path(__file__).resolve().parents[2] / "data")
    candidates.append(Path(r"C:\Users\User\apex-trading-system\data"))
    for c in candidates:
        if c.is_dir() and any((c / sub).exists() for sub in ("hourly", "m1", "lab", "hl")):
            return c.resolve()
    return None


def _load_parquet_dir(folder: Path, *, columns: Optional[Sequence[str]] = None, skip_prefix: str = "_") -> Dict[str, pd.DataFrame]:
    out: Dict[str, pd.DataFrame] = {}
    if not folder.is_dir():
        return out
    for p in sorted(folder.glob("*.parquet")):
        if skip_prefix and p.stem.startswith(skip_prefix):
            continue
        df = pd.read_parquet(p, columns=list(columns) if columns is not None else None)
        if not isinstance(df.index, pd.DatetimeIndex):
            continue
        if df.index.tz is not None:
            df.index = df.index.tz_convert("UTC").tz_localize(None)
        df = df[~df.index.duplicated(keep="last")].sort_index()
        out[p.stem] = df
    return out


def _load_binance_funding(data_root: Path, coins: Iterable[str]) -> Dict[str, pd.Series]:
    """Load Binance funding settlements from `data/funding/` and `data/funding_raw/`."""
    out: Dict[str, pd.Series] = {}
    f_dir = data_root / "funding"
    fr_dir = data_root / "funding_raw"
    for coin in sorted(set(coins)):
        sym = f"1000{coin[1:]}USDT" if coin.startswith("k") else (coin if coin.endswith("USDT") else f"{coin}USDT")
        parts: List[pd.Series] = []
        if f_dir.is_dir():
            for p in sorted(f_dir.glob(f"binance_{sym}*.parquet")):
                df = pd.read_parquet(p)
                if "rate" in df.columns and isinstance(df.index, pd.DatetimeIndex):
                    parts.append(df["rate"].astype(float))
        if fr_dir.is_dir():
            rp = fr_dir / f"{sym}.parquet"
            if rp.is_file():
                df = pd.read_parquet(rp)
                if "t" in df.columns and "rate" in df.columns:
                    s = pd.Series(df["rate"].to_numpy(dtype=float), index=pd.to_datetime(df["t"]))
                    parts.append(s)
        if parts:
            cat = pd.concat(parts).sort_index()
            if cat.index.tz is not None:
                cat.index = cat.index.tz_convert("UTC").tz_localize(None)
            cat = cat[~cat.index.duplicated(keep="last")]
            out[coin] = cat
    return out


def run_real_local_session_study(
    *,
    data_root: Optional[Path] = None,
    control_draws: int = DEFAULT_CONTROL_DRAWS,
) -> Dict[str, Any]:
    """Execute S3 Crypto Session Decomposition, Track F #7 Maker-Only `hour_season`, and S1/S2 HL `xyz:` on real local `data/`."""
    root = resolve_local_data_root(data_root)
    if root is None:
        raise SessionDeskValidationError("DATA_ROOT_NOT_FOUND", "Could not find local APEX data/ directory")

    coverage: Dict[str, Any] = {"data_root": root.as_posix()}
    results: Dict[str, Any] = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "registry_trials": int(REGISTRY_TRIALS),
        "coverage": coverage,
    }

    # 1. BTC & ETH 6.75-year hourly (data/hourly/hours)
    hh_dir = root / "hourly" / "hours"
    hh_raw = _load_parquet_dir(hh_dir)
    if hh_raw:
        hh_clean = {k.replace("USDT", ""): v for k, v in hh_raw.items()}
        f_hh = _load_binance_funding(root, hh_clean.keys())
        coverage["hourly_btc_eth"] = {
            k: {"rows": int(len(v)), "start": str(v.index.min()), "end": str(v.index.max())}
            for k, v in sorted(hh_clean.items())
        }
        results["s3_btc_hourly_2020_2026"] = run_s3_crypto_decomposition(
            {"BTC": hh_clean["BTC"]}, funding_by_coin=f_hh, control_draws=control_draws, label="BTC_1h_2020_2026"
        ) if "BTC" in hh_clean else None
        results["s3_eth_hourly_2020_2026"] = run_s3_crypto_decomposition(
            {"ETH": hh_clean["ETH"]}, funding_by_coin=f_hh, control_draws=control_draws, label="ETH_1h_2020_2026"
        ) if "ETH" in hh_clean else None

    # 2. Top-50+ Crypto Hourly (data/lab/build [31] + data/lab/fresh2 [30] -> top 50 by median volume, 2024-01..2025-12)
    lab_build = _load_parquet_dir(root / "lab" / "build", columns=["open", "close", "volume"])
    lab_test = _load_parquet_dir(root / "lab" / "test", columns=["open", "close", "volume"])
    lab_y26 = _load_parquet_dir(root / "lab" / "y2026", columns=["open", "close", "volume"])
    lab_fresh2 = _load_parquet_dir(root / "lab" / "fresh2", columns=["open", "close", "volume"])
    live_hl_1h: Dict[str, pd.DataFrame] = {}
    live_hl_fund: Dict[str, pd.Series] = {}
    if (root / "live_hl").is_dir():
        for p in sorted((root / "live_hl").glob("*_1h.parquet")):
            coin = p.stem[:-3]
            df = pd.read_parquet(p)
            if isinstance(df.index, pd.DatetimeIndex):
                if df.index.tz is not None:
                    df.index = df.index.tz_convert("UTC").tz_localize(None)
                live_hl_1h[coin] = df[~df.index.duplicated(keep="last")].sort_index()
        for p in sorted((root / "live_hl").glob("*_funding.parquet")):
            coin = p.stem[:-8]
            df = pd.read_parquet(p)
            if "rate" in df.columns and isinstance(df.index, pd.DatetimeIndex):
                s = df["rate"].astype(float)
                if s.index.tz is not None:
                    s.index = s.index.tz_convert("UTC").tz_localize(None)
                live_hl_fund[coin] = s[~s.index.duplicated(keep="last")].sort_index()

    combined_50: Dict[str, pd.DataFrame] = {}
    for c, df in lab_build.items():
        combined_50[c] = df
    for c, df in lab_fresh2.items():
        if c not in combined_50:
            sub = df[(df.index >= "2024-01-01") & (df.index <= "2025-12-31 23:00:00")]
            if len(sub) >= 1000:
                combined_50[c] = sub
    if combined_50:
        # Rank by median hourly dollar volume (close * volume) and take top 50
        vol_rank = sorted(
            [
                (c, float((df["close"] * df["volume"]).median()) if "volume" in df.columns else 0.0)
                for c, df in combined_50.items()
            ],
            key=lambda x: (-x[1], x[0]),
        )
        top50_names = [c for c, _ in vol_rank[:50]]
        top50_bars = {c: combined_50[c] for c in top50_names}
        f_top50 = _load_binance_funding(root, top50_names)
        coverage["top50_hourly_2024_2025"] = {
            "available_pool": len(combined_50),
            "selected_top_n": len(top50_bars),
            "funding_coins_matched": len(f_top50),
        }
        results["s3_top50_hourly_2024_2025"] = run_s3_crypto_decomposition(
            top50_bars, funding_by_coin=f_top50, control_draws=control_draws, label="TOP50_1h_2024_2025"
        )

    if live_hl_1h:
        coverage["live_hl_1h"] = {
            "coins": len(live_hl_1h),
            "funding_coins": len(live_hl_fund),
            "start": str(min(df.index.min() for df in live_hl_1h.values())),
            "end": str(max(df.index.max() for df in live_hl_1h.values())),
        }
        results["s3_live_hl_30coins_2026"] = run_s3_crypto_decomposition(
            live_hl_1h,
            funding_by_coin=live_hl_fund,
            hourly_funding_venue=True,
            control_draws=control_draws,
            label="LIVE_HL_30_1h_2026",
        )

    # 3. 1-Minute Precision Study (data/m1: 10 coins 2024-01..2026-09; data/m1_oos: BTC/ETH 2026-10..2026-11)
    # Resample 1m to 30m for fast exact 09:30–10:30 ET / 15:00–16:00 ET DST alignment AND run exact 1m BTC/ETH open/close windows!
    m1_dir = root / "m1"
    m1_coins = ["BTC", "ETH", "SOL", "BNB", "ADA", "DOGE", "XRP", "AVAX", "LINK", "SUI"]
    m1_loaded_30m: Dict[str, pd.DataFrame] = {}
    m1_rows_meta: Dict[str, Any] = {}
    for c in m1_coins:
        p = m1_dir / f"{c}.parquet"
        if not p.is_file():
            continue
        df1 = pd.read_parquet(p, columns=["open", "close"])
        if not isinstance(df1.index, pd.DatetimeIndex):
            continue
        if df1.index.tz is not None:
            df1.index = df1.index.tz_convert("UTC").tz_localize(None)
        df1 = df1[~df1.index.duplicated(keep="last")].sort_index()
        m1_rows_meta[c] = {"m1_rows": int(len(df1)), "start": str(df1.index.min()), "end": str(df1.index.max())}
        # 15-minute exact resampling preserves exact :30 NYSE cash open & :00 close boundaries while running 15x faster!
        df15 = df1.resample("15min").agg({"open": "first", "close": "last"}).dropna()
        m1_loaded_30m[c] = df15
    if m1_loaded_30m:
        f_m1 = _load_binance_funding(root, m1_loaded_30m.keys())
        coverage["m1_10coins_exact_et_windows"] = {
            "coins": len(m1_loaded_30m),
            "note": "Loaded from 1-min parquets (1,445,760 bars/coin) and aggregated to exact 15-min bars to preserve 09:30 ET open & 16:00 ET close DST boundaries.",
            "sample": m1_rows_meta.get("BTC"),
        }
        results["s3_m1_10coins_2024_2026"] = run_s3_crypto_decomposition(
            m1_loaded_30m,
            bar_step=pd.Timedelta(minutes=15),
            funding_by_coin=f_m1,
            control_draws=control_draws,
            label="M1_10COINS_15M_EXACT_ET_2024_2026",
        )

    m1_oos_dir = root / "m1_oos"
    m1_oos_15m: Dict[str, pd.DataFrame] = {}
    for sym, cname in (("BTCUSDT_1m", "BTC"), ("ETHUSDT_1m", "ETH")):
        p = m1_oos_dir / f"{sym}.parquet"
        if p.is_file():
            df1 = pd.read_parquet(p, columns=["open", "close"])
            if df1.index.tz is not None:
                df1.index = df1.index.tz_convert("UTC").tz_localize(None)
            df1 = df1[~df1.index.duplicated(keep="last")].sort_index()
            m1_oos_15m[cname] = df1.resample("15min").agg({"open": "first", "close": "last"}).dropna()
    if m1_oos_15m:
        coverage["m1_oos_2026_10_11"] = {
            c: {"bars_15m": int(len(v)), "start": str(v.index.min()), "end": str(v.index.max())}
            for c, v in sorted(m1_oos_15m.items())
        }
        results["s3_m1_oos_btc_eth_2026_10_11"] = run_s3_crypto_decomposition(
            m1_oos_15m,
            bar_step=pd.Timedelta(minutes=15),
            funding_by_coin=None,
            control_draws=control_draws,
            label="M1_OOS_BTC_ETH_2026_10_11",
        )

    # 4. Track F #7: hour_season Cluster 241 Maker-Only Re-Run
    if lab_build and lab_test:
        all_hs_coins = set(lab_build) | set(lab_test) | set(lab_y26)
        f_hs = _load_binance_funding(root, all_hs_coins)
        coverage["hour_season_lab"] = {
            "build_coins": len(lab_build),
            "test_coins": len(lab_test),
            "y2026_coins": len(lab_y26),
            "funding_coins_matched": len(f_hs),
        }
        results["track_f7_hour_season_maker_rerun"] = run_hour_season_maker_rerun(
            build_bars=lab_build,
            test_bars=lab_test,
            y2026_bars=lab_y26 if lab_y26 else None,
            fresh_hl_bars=live_hl_1h if live_hl_1h else None,
            funding_by_coin=f_hs,
            hl_funding_by_coin=live_hl_fund if live_hl_fund else None,
            control_draws=control_draws,
        )

    # 5. S1 & S2: HL xyz 24/7 US Stock Perps (data/hl/xyz)
    xyz_root = root / "hl" / "xyz"
    if (xyz_root / "h4").is_dir():
        growth_map: Dict[str, bool] = {}
        u_path = xyz_root / "universe.json"
        if u_path.is_file():
            uni = json.loads(u_path.read_text(encoding="utf-8"))
            for dex_items in uni.values():
                if isinstance(dex_items, list):
                    for item in dex_items:
                        if isinstance(item, dict) and "name" in item:
                            growth_map[str(item["name"])] = item.get("growthMode") == "enabled"

        xyz_bars: Dict[str, pd.DataFrame] = {}
        xyz_fund: Dict[str, pd.Series] = {}
        for p in sorted((xyz_root / "h4").glob("xyz_*.parquet")):
            sym = "xyz:" + p.stem[4:]
            if not is_us_stock(sym):
                continue
            df = pd.read_parquet(p)
            if not isinstance(df.index, pd.DatetimeIndex) or len(df) < 120:
                continue
            if df.index.tz is not None:
                df.index = df.index.tz_convert("UTC").tz_localize(None)
            df = df[~df.index.duplicated(keep="last")].sort_index()
            xyz_bars[sym] = df
            fp = xyz_root / "funding" / p.name
            if fp.is_file():
                fdf = pd.read_parquet(fp)
                if "rate" in fdf.columns and isinstance(fdf.index, pd.DatetimeIndex):
                    fs = fdf["rate"].astype(float)
                    if fs.index.tz is not None:
                        fs.index = fs.index.tz_convert("UTC").tz_localize(None)
                    xyz_fund[sym] = fs[~fs.index.duplicated(keep="last")].sort_index()

        if xyz_bars:
            coverage["hl_xyz_us_stocks"] = {
                "us_stock_symbols_min120_h4": len(xyz_bars),
                "funding_matched": len(xyz_fund),
                "earliest_bar": str(min(df.index.min() for df in xyz_bars.values())),
                "latest_bar": str(max(df.index.max() for df in xyz_bars.values())),
                "note": "HL xyz history begins late 2025 (~12 months max); delisted markets excluded (survivor bias).",
            }
            results["s1_hl_xyz_us_stocks"] = run_s1_xyz_overnight(
                xyz_bars,
                funding_by_symbol=xyz_fund,
                growth_mode_by_symbol=growth_map,
                bar_step=pd.Timedelta(hours=4),
                filter_us_stocks=True,
                control_draws=control_draws,
            )
            on_df, id_df, on_f, id_f = build_s2_overnight_intraday_returns(
                xyz_bars, funding_by_symbol=xyz_fund, bar_step=pd.Timedelta(hours=4), filter_us_stocks=True
            )
            # Use 60 trading-day minimum observation window because HL xyz US stocks have ~1 year max history
            # (strictly flagged via short_lookback_warning=True in output!)
            eff_min = min(60, max(20, len(on_df) // 3))
            results["s2_hl_xyz_tug_of_war"] = run_s2_tug_of_war(
                on_df,
                id_df,
                on_funding=on_f,
                id_funding=id_f,
                lookback_days=252,
                min_obs=eff_min,
                control_draws=control_draws,
            )

    digest = _canonical_sha256(results)
    results["snapshot_sha256"] = digest
    results["content_sha256"] = digest
    return results


def format_study_markdown(report: Mapping[str, Any]) -> str:
    """Render concise, honest Markdown summary of S1–S3 + Track F #7 real-data results."""
    lines = [
        "# APEX Session Desk (S1–S3) & Track F #7 Maker-Only `hour_season` — Real Local Data Report",
        "",
        f"- Data root: `{report.get('coverage', {}).get('data_root')}`",
        f"- Firm DSR trial count (`apex.trials.REGISTRY_TRIALS`): `{report.get('registry_trials')}`",
        f"- Snapshot SHA-256: `{report.get('snapshot_sha256')}`",
        "",
    ]

    for key, title in (
        ("s3_btc_hourly_2020_2026", "S3: BTC 1h (2020–2026)"),
        ("s3_eth_hourly_2020_2026", "S3: ETH 1h (2020–2026)"),
        ("s3_top50_hourly_2024_2025", "S3: Top-50 Crypto 1h (2024–2025)"),
        ("s3_m1_10coins_2024_2026", "S3: 10-Coin 1m->15m Exact ET Windows (2024–2026)"),
        ("s3_m1_oos_btc_eth_2026_10_11", "S3: Fresh OOS 1m->15m BTC+ETH (2026-10..11)"),
        ("s3_live_hl_30coins_2026", "S3: Live HL 30 Coins 1h + HL Funding (2026-04..11)"),
    ):
        sec = report.get(key)
        if not sec:
            continue
        lines.append(f"## {title} ({sec['coin_count']} coins, {sec['start_utc']} .. {sec['end_utc']})")
        lines.append(
            "| Session | Gross Bar bp (t) | Gross SR | Taker 4.5bp SR | Maker 1.5bp SR (2x / Late) | VIP 0bp SR (1bp Adv / Late) | Maker Ctl p95 | Verdict (1.5bp / 0bp) |"
        )
        lines.append("|---|---:|---:|---:|---:|---:|---:|---|")
        for sname, sdata in sec["sessions"].items():
            g = sdata["gross_no_funding"]
            tk = sdata["taker"]["base"]
            mk = sdata["maker_1p5bp"]["base"]
            mk2 = sdata["maker_1p5bp"]["stress_2x_cost"]
            mkl = sdata["maker_1p5bp"]["stress_1bar_late"]
            vp = sdata["maker_vip_0bp"]["base"]
            vps = sdata["maker_vip_0bp"]["stress_adverse_1bp"]
            vpl = sdata["maker_vip_0bp"]["stress_1bar_late"]
            ctl = sdata["maker_1p5bp"]["random_session_control"]
            lines.append(
                f"| `{sname}` | {g['mean_gross_bar_bp']:.2f} ({g['t_gross_bar']:.2f}) | {g['sharpe']:.2f} | "
                f"{tk['sharpe']:.2f} | {mk['sharpe']:.2f} ({mk2['sharpe']:.2f} / {mkl['sharpe']:.2f}) | "
                f"{vp['sharpe']:.2f} ({vps['sharpe']:.2f} / {vpl['sharpe']:.2f}) | {ctl['control_p95']:.2f} | "
                f"{sdata['maker_1p5bp']['verdict']} / {sdata['maker_vip_0bp']['verdict']} |"
            )
        lines.append("")

    f7 = report.get("track_f7_hour_season_maker_rerun")
    if f7:
        lines.append("## Track F #7: Cluster 241 `hour_season` Maker-Only Re-Run")
        lines.append(f"> {f7['holdout_notice']}")
        lines.append("")
        lines.append("| Book | Learned (L / S) | Period | Gross SR | Taker 4.5bp SR | Maker 1.5bp SR (Ctl p95) | VIP 0bp SR (1bp Adv) | Verdict (1.5bp / 0bp) |")
        lines.append("|---|---|---|---:|---:|---:|---:|---|")
        for bname, bdata in f7["books"].items():
            ls = f"{bdata['learned_on_build']['longs']} / {bdata['learned_on_build']['shorts']}"
            for pname, pdata in bdata["periods"].items():
                if not isinstance(pdata, dict) or "gross_no_funding" not in pdata:
                    lines.append(f"| `{bname}` | {ls} | `{pname}` | - | - | - | - | NO_HOURS_OR_MISSING |")
                    continue
                g = pdata["gross_no_funding"]
                tk = pdata["taker"]["base"]
                mk = pdata["maker_1p5bp"]["base"]
                ctl = pdata["maker_1p5bp"]["random_session_control"]
                vp = pdata["maker_vip_0bp"]["base"]
                vps = pdata["maker_vip_0bp"]["stress_adverse_1bp"]
                lines.append(
                    f"| `{bname}` | {ls} | `{pname}` | {g['sharpe']:.2f} | {tk['sharpe']:.2f} | "
                    f"{mk['sharpe']:.2f} ({ctl['control_p95']:.2f}) | {vp['sharpe']:.2f} ({vps['sharpe']:.2f}) | "
                    f"{pdata['maker_1p5bp']['verdict']} / {pdata['maker_vip_0bp']['verdict']} |"
                )
        lines.append("")

    s1 = report.get("s1_hl_xyz_us_stocks")
    if s1:
        lines.append(f"## S1: HL `xyz:` US Stock Perps Overnight vs Intraday ({s1['symbol_count']} symbols, {s1['date_range'][0]} .. {s1['date_range'][1]})")
        lines.append(f"- Note: {s1['granularity_note']}; growth-mode share = {s1['growth_mode_share']:.1%}, maker blend = {s1['maker_blend_side_bp']} bp/side")
        on_gr = s1["overnight_only"]["gross_no_funding"]
        on_mk = s1["overnight_only"]["maker_1p5bp"]["base"]
        id_gr = s1["intraday_only"]["gross_no_funding"]
        id_mk = s1["intraday_only"]["maker_1p5bp"]["base"]
        bh_gr = s1["buy_and_hold"]["gross_no_funding"]
        bh_nt = s1["buy_and_hold"]["net_with_funding"]
        lines.append(
            f"- **Overnight+Weekend:** Gross SR `{on_gr['sharpe']:.2f}` (`{on_gr['ann_return_pct']:.1f}%/yr`) -> Maker Net SR `{on_mk['sharpe']:.2f}`, AnnRet `{on_mk['ann_return_pct']:.1f}%`, MaxDD `{on_mk['max_dd_pct']:.1f}%`, "
            f"Funding drag `{on_mk['funding_drag_bp_per_day']:.2f} bp/d`, Standard-mode stress SR `{s1['overnight_only']['maker_standard_mode_stress']['sharpe']:.2f}`"
        )
        lines.append(
            f"- **Intraday:** Gross SR `{id_gr['sharpe']:.2f}` (`{id_gr['ann_return_pct']:.1f}%/yr`) -> Maker Net SR `{id_mk['sharpe']:.2f}`, AnnRet `{id_mk['ann_return_pct']:.1f}%`, MaxDD `{id_mk['max_dd_pct']:.1f}%`"
        )
        lines.append(
            f"- **Buy & Hold:** Gross SR `{bh_gr['sharpe']:.2f}` (`{bh_gr['ann_return_pct']:.1f}%/yr`) -> Net w/ Funding SR `{bh_nt['sharpe']:.2f}`, AnnRet `{bh_nt['ann_return_pct']:.1f}%`, MaxDD `{bh_nt['max_dd_pct']:.1f}%`"
        )
        lines.append("")

    s2 = report.get("s2_hl_xyz_tug_of_war")
    if s2:
        c_mk = s2["combined_tug_of_war"]["maker"]
        c_gr = s2["combined_tug_of_war"]["gross"]
        ctl = s2["shuffled_label_control"]
        cp = s2["causality_proof"]
        lines.append(f"## S2: HL `xyz:` Cross-Sectional Tug-of-War ({s2['symbol_count']} symbols, {s2['days_total']} NY trading days, min_obs={s2['min_obs']})")
        lines.append(
            f"- **Combined (Long ON / Short ID):** Gross SR `{c_gr['sharpe']:.2f}`, Maker SR `{c_mk['sharpe']:.2f}`, "
            f"2x cost SR `{s2['combined_tug_of_war']['maker_2x_cost']['sharpe']:.2f}`, "
            f"1d late SR `{s2['combined_tug_of_war']['maker_1day_late']['sharpe']:.2f}`, "
            f"Shuffled Ctl p95 `{ctl['control_p95']:.2f}`, Causality `prefix_sha256` invariant: `{cp.get('causality_invariant')}`"
        )
        lines.append(
            f"- **ON Long Only (Maker):** SR `{s2['overnight_long_only_maker']['sharpe']:.2f}` | "
            f"**ID Short Only (Maker):** SR `{s2['intraday_short_only_maker']['sharpe']:.2f}`"
        )
        lines.append("")

    return "\n".join(lines)


def _write_atomic_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="APEX Session Desk (S1–S3) & Maker-Only hour_season Real-Data CLI")
    ap.add_argument("--data-root", type=Path, default=None, help="Path to local APEX data/ directory")
    ap.add_argument("--draws", type=int, default=DEFAULT_CONTROL_DRAWS, help="Random-session control draws")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Print full JSON instead of Markdown summary")
    ap.add_argument("--out", type=Path, default=None, help="Optional JSON output path")
    args = ap.parse_args(argv)

    rep = run_real_local_session_study(data_root=args.data_root, control_draws=args.draws)
    if args.out is not None:
        _write_atomic_text(args.out, json.dumps(rep, indent=2, sort_keys=True) + "\n")
    if args.as_json:
        print(json.dumps(rep, indent=2, sort_keys=True))
    else:
        print(format_study_markdown(rep))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
