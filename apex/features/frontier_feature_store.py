"""APEX Wave 41-A (Pure Lane A): Unified Multi-Domain Causal Feature Store.

Provides pure, strictly causal feature extractors across all seven institutional
quantitative feature families, backed by read-only loaders for APEX's local
``data/`` lake (resolving the main checkout cleanly from git worktrees and
supporting ``APEX_DATA_DIR`` overrides while strictly excluding sealed holdouts):

  1. Price / Volatility Structure:
     Close-to-Close, Parkinson, and Garman-Klass realized volatility,
     normalized vol-of-vol, Kaufman Efficiency Ratio, multi-horizon ROC,
     and directional/variance-ratio trend persistence.
  2. Microstructure & Orderbook (``data/depth``, ``data/m1``):
     L2 orderbook imbalance, microprice skew, causal Kyle's lambda illiquidity
     proxy, and volume-clock spike ratio.
  3. Derivatives & Carry (``data/funding``, ``data/funding_raw``, ``data/metrics``, ``data/oi``):
     Annualized funding z-score, venue funding-cap proximity (HL 0.5%/h cap),
     OI-to-volume crowding ratio, and annualized cross-venue funding dispersion.
  4. Options & Tail Risk (``data/binance_bvol``, ``data/bvol``):
     BVOL-vs-realized volatility risk premium (VRP) spread & ratio,
     implied/realized vol term-structure slope, and tail-vol z-score.
  5. Events & Supply (``data/unlocks``, ``data/notices``, ``data/listing_long``):
     Strictly causal unlock overhang / trailing dilution ratio and
     point-in-time listing-age exponential decay factor.
  6. Session & Cross-Asset (``data/etf``, ``data/etf_live``, ``data/xyz``):
     UTC session bucket (Asia / Europe / US / Overnight), cyclical hour
     encoding, causal rolling BTC beta, out-of-sample residualized alpha,
     and macro cross-asset beta.
  7. Regime State:
     Online shrunk Mahalanobis turbulence index (Kritzman & Li 2010),
     online Kritzman Absorption Ratio & standardized shift (Kritzman et al. 2011),
     and deterministic causal regime label.

Constitutional invariants:
  * ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``; zero ``apex.live`` imports.
  * Every feature at index ``t`` depends strictly on observations ``<= t``; verified
    mechanically by ``verify_feature_store_causality`` via ``prefix_sha256`` lookahead
    shuffling plus a deliberate leaky negative control that MUST fail.
  * Sealed holdout boundary strictly enforced: ``data/m1_oos`` is refused/excluded and
    Binance development loaders cap strictly at ``BINANCE_DEV_END`` (``2024-12-31``).
  * Wire snapshots emit exact ``Decimal`` strings only (zero raw floats) and are
    sealed with ``snapshot_sha256``.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import time
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_EVEN
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from apex import holdout_guard as HG

# ---------------------------------------------------------------------------
# Constitutional flags, schema & holdout discipline
# ---------------------------------------------------------------------------
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.frontier_feature_store.v1"
WAVE: str = "41-A"

# Sealed holdout boundaries (docs/GROUND_TRUTH.md section 5)
BINANCE_DEV_END: pd.Timestamp = pd.Timestamp("2024-12-31 23:59:59")
VOL_DEV_END: pd.Timestamp = pd.Timestamp("2025-06-30 23:59:59")
XYZ_DEV_END: pd.Timestamp = pd.Timestamp("2026-06-30 23:59:59")
STUDY_END: pd.Timestamp = pd.Timestamp("2026-08-31 23:59:59")
SEALED_FROM: str = "2026-09-01"

# Hyperliquid funding cap measured binding at 0.5%/hour (docs/GROUND_TRUTH.md section 1.1)
HL_HOURLY_FUNDING_CAP: float = 0.005
BINANCE_8H_FUNDING_CAP: float = 0.0075

SEALED_DATA_SUBDIRS: frozenset[str] = frozenset({"m1_oos"})
# Every pre-holdout read is also checked against the sealed DATE windows (apex/holdout_guard.py): the cuts above sit before each window,
# so this never fires on the registered design; a later dev_end that reached a window would raise instead of reading it.
HOLDOUT_GUARD_PURPOSE: str = "frontier_feature_store"
_FORBIDDEN_PATH_PARTS: frozenset[str] = frozenset({"mainnet", "testnet", ".git", "m1_oos"})

UTC_SESSION_BUCKETS: Tuple[str, ...] = ("Asia", "Europe", "US", "Overnight")
REGIME_STATES: Tuple[str, ...] = ("CALM", "ELEVATED", "TURBULENT", "CRISIS")

FEATURE_FAMILIES: Dict[str, Tuple[str, ...]] = {
    "price_volatility": (
        "rv_cc_14",
        "rv_cc_30",
        "rv_parkinson_14",
        "rv_garman_klass_14",
        "vol_of_vol_14",
        "kaufman_er_14",
        "kaufman_er_30",
        "roc_5",
        "roc_20",
        "roc_60",
        "trend_persistence_20",
        "variance_ratio_5_20",
    ),
    "microstructure_orderbook": (
        "l2_imbalance",
        "microprice_skew",
        "kyle_lambda",
        "volume_clock_spike",
    ),
    "derivatives_carry": (
        "funding_annualized",
        "funding_zscore",
        "funding_cap_proximity",
        "oi_to_volume_crowding",
        "oi_change_zscore",
        "cross_venue_funding_dispersion",
    ),
    "options_tail_risk": (
        "bvol_iv_ann",
        "vrp_spread",
        "vrp_ratio",
        "vol_term_structure_slope",
        "tail_vol_zscore",
    ),
    "events_supply": (
        "unlock_overhang_ratio",
        "unlock_dilution_30d",
        "listing_age_days",
        "listing_age_decay",
    ),
    "session_cross_asset": (
        "utc_session_code",
        "session_asia",
        "session_europe",
        "session_us",
        "session_overnight",
        "utc_hour_sin",
        "utc_hour_cos",
        "btc_beta",
        "btc_residual_alpha",
        "btc_residual_alpha_cum20",
        "macro_beta",
        "macro_corr",
    ),
    "regime_state": (
        "mahalanobis_turbulence",
        "turbulence_zscore",
        "absorption_ratio",
        "absorption_ratio_shift",
        "regime_state_code",
    ),
}

# Explicit mapping of local data/ lake domains consumed by the feature store
# (excludes sealed holdout directory data/m1_oos).
DATA_LAKE_DOMAIN_SPECS: Tuple[Tuple[str, str, str], ...] = (
    ("data/universe_ohlcv", "universe_ohlcv", "price_volatility"),
    ("data/hl/d1", "hl/d1", "price_volatility"),
    ("data/live_hl", "live_hl", "price_volatility"),
    ("data/h1_fresh", "h1_fresh", "price_volatility"),
    ("data/depth", "depth", "microstructure_orderbook"),
    ("data/m1", "m1", "microstructure_orderbook"),
    ("data/funding", "funding", "derivatives_carry"),
    ("data/funding_raw", "funding_raw", "derivatives_carry"),
    ("data/metrics", "metrics", "derivatives_carry"),
    ("data/binance_spot", "binance_spot", "derivatives_carry"),
    ("data/binance_bvol", "binance_bvol", "options_tail_risk"),
    ("data/unlocks", "unlocks", "events_supply"),
    ("data/notices", "notices", "events_supply"),
    ("data/listing_long", "listing_long", "events_supply"),
    ("data/futures_delist", "futures_delist", "events_supply"),
    ("data/etf", "etf", "session_cross_asset"),
    ("data/etf_live", "etf_live", "session_cross_asset"),
    ("data/xyz", "xyz", "session_cross_asset"),
    ("data/binance_tradfi", "binance_tradfi", "session_cross_asset"),
    ("data/llama", "llama", "regime_state"),
)

_QUANT6 = Decimal("0.000001")
_QUANT2 = Decimal("0.01")
_ZERO = Decimal("0")
_EPS = 1e-12


class FeatureStoreInputError(ValueError):
    """Fail-closed exception raised on non-finite, out-of-range, or forbidden inputs."""


# ---------------------------------------------------------------------------
# Exact Decimal, canonical JSON, SHA-256 sealing & viewer safety
# ---------------------------------------------------------------------------
_URL_RE = re.compile(r"""(?:https?|wss?|ftp)://[^\s<>"'`\\)\]}]+""", re.IGNORECASE)
_HEX64_RE = re.compile(r"\b0x[0-9a-fA-F]{64}\b")
_EVM_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]{40}\b")
_PEM_RE = re.compile(r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE KEY-----")
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE)
_API_TOKEN_RE = re.compile(
    r"(?:\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b|\bgh[pousr]_[A-Za-z0-9]{16,}\b|\bAKIA[0-9A-Z]{16}\b)"
)
_WIN_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_])[A-Za-z]:(?:\\\\|\\|/)[^\s"'<>|]+""")
_UNC_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_])\\\\[A-Za-z0-9._-]+\\[^\s"'<>|]+""")
_UNIX_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_/])/(?:Users|home|root|var|tmp|etc|opt|srv|mnt)/[^\s"'<>|]+""")


def _fd(value: Any, places: int = 6) -> Optional[Decimal]:
    """Convert a finite research float to an exact quantized Decimal; non-finite -> None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        return value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_EVEN)
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return Decimal(repr(f)).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_EVEN)


def _decimal_str(value: Decimal) -> str:
    if not value.is_finite():
        raise FeatureStoreInputError("Non-finite Decimal in wire output")
    text = format(value, "f")
    return "0" if text.lstrip("-").strip("0.") == "" else text


def _to_json_clean(obj: Any) -> Any:
    if obj is None or isinstance(obj, (bool, str)):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, Decimal):
        return _decimal_str(obj)
    if isinstance(obj, float):
        raise TypeError("Raw floats are forbidden in wire JSON; convert to Decimal first")
    if isinstance(obj, Mapping):
        return {str(k): _to_json_clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_json_clean(v) for v in obj]
    raise TypeError(f"Unsupported type for canonical JSON: {type(obj).__name__}")


def canonical_json(obj: Any) -> str:
    """Deterministic ASCII JSON with sorted keys, zero floats, and allow_nan=False."""
    return json.dumps(
        _to_json_clean(obj),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def compute_snapshot_sha256(snapshot: Mapping[str, Any]) -> str:
    body = {k: v for k, v in snapshot.items() if k != "snapshot_sha256"}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def _assert_viewer_safe(payload: Mapping[str, Any]) -> None:
    raw = canonical_json(payload)
    if _URL_RE.search(raw):
        raise ValueError("Viewer safety violation: URL in snapshot")
    if _HEX64_RE.search(raw) or _EVM_ADDR_RE.search(raw):
        raise ValueError("Viewer safety violation: hex64/0x address in snapshot")
    if _PEM_RE.search(raw) or _API_TOKEN_RE.search(raw) or _BEARER_RE.search(raw):
        raise ValueError("Viewer safety violation: credential token in snapshot")
    if _WIN_PATH_RE.search(raw) or _UNC_PATH_RE.search(raw) or _UNIX_PATH_RE.search(raw):
        raise ValueError("Viewer safety violation: OS host path in snapshot")


def _normalize_now_ms(now_ms: Optional[int]) -> int:
    if now_ms is None:
        return time.time_ns() // 1_000_000
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise FeatureStoreInputError("now_ms must be a non-negative integer epoch ms")
    return now_ms


def _iso_utc(now_ms: int) -> str:
    return datetime.fromtimestamp(now_ms // 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Fail-closed numeric array validators
# ---------------------------------------------------------------------------
def _require_1d_finite(
    arr: Any,
    name: str,
    *,
    strictly_positive: bool = False,
    non_negative: bool = False,
    expected_len: Optional[int] = None,
) -> np.ndarray:
    a = np.asarray(arr, dtype=np.float64)
    if a.ndim != 1 or a.size == 0:
        raise FeatureStoreInputError(f"{name}: must be a non-empty 1D numeric array")
    if expected_len is not None and a.size != expected_len:
        raise FeatureStoreInputError(f"{name}: length {a.size} != expected {expected_len}")
    if not np.all(np.isfinite(a)):
        raise FeatureStoreInputError(f"{name}: contains NaN or Inf (fail closed)")
    if strictly_positive and np.any(a <= 0.0):
        raise FeatureStoreInputError(f"{name}: must be strictly > 0")
    if non_negative and np.any(a < 0.0):
        raise FeatureStoreInputError(f"{name}: must be >= 0")
    return a


def _require_2d_finite(arr: Any, name: str, *, min_rows: int = 2, min_cols: int = 1) -> np.ndarray:
    a = np.asarray(arr, dtype=np.float64)
    if a.ndim != 2 or a.shape[0] < min_rows or a.shape[1] < min_cols:
        raise FeatureStoreInputError(f"{name}: must be a 2D array with shape >= ({min_rows}, {min_cols})")
    if not np.all(np.isfinite(a)):
        raise FeatureStoreInputError(f"{name}: contains NaN or Inf (fail closed)")
    return a


def _validate_window(window: int, name: str = "window", min_val: int = 2) -> int:
    if isinstance(window, bool) or not isinstance(window, (int, np.integer)) or int(window) < min_val:
        raise FeatureStoreInputError(f"{name}: must be an integer >= {min_val}")
    return int(window)


def _normalize_timestamps(timestamps: Any, n: int) -> pd.DatetimeIndex:
    if isinstance(timestamps, pd.DatetimeIndex):
        idx = timestamps
    else:
        arr = np.asarray(timestamps)
        if arr.ndim != 1 or arr.size != n:
            raise FeatureStoreInputError(f"timestamps: length mismatch (got {arr.size}, expected {n})")
        if np.issubdtype(arr.dtype, np.integer) or np.issubdtype(arr.dtype, np.floating):
            if not np.all(np.isfinite(arr.astype(np.float64))):
                raise FeatureStoreInputError("timestamps: contains NaN/Inf")
            # Detect ms vs s epoch cleanly
            med = float(np.median(arr))
            unit = "ms" if med > 1e11 else "s"
            idx = pd.to_datetime(arr, unit=unit, utc=False)
        else:
            idx = pd.to_datetime(arr, utc=False)
    if len(idx) != n or idx.isna().any():
        raise FeatureStoreInputError("timestamps: invalid or missing timestamps")
    if idx.tz is not None:
        idx = idx.tz_convert("UTC").tz_localize(None)
    return idx


# ---------------------------------------------------------------------------
# Causal rolling primitives (strictly t uses 0..t, zero future reads)
# ---------------------------------------------------------------------------
def _rolling_mean_causal(x: np.ndarray, window: int) -> np.ndarray:
    n = x.size
    out = np.full(n, np.nan, dtype=np.float64)
    if n < window:
        return out
    cs = np.concatenate(([0.0], np.cumsum(x, dtype=np.float64)))
    out[window - 1:] = (cs[window:] - cs[:-window]) / float(window)
    return out


def _rolling_std_causal(x: np.ndarray, window: int, ddof: int = 1) -> np.ndarray:
    n = x.size
    out = np.full(n, np.nan, dtype=np.float64)
    if n < window:
        return out
    for i in range(window - 1, n):
        seg = x[i - window + 1:i + 1]
        if np.all(np.isfinite(seg)):
            out[i] = float(np.std(seg, ddof=ddof))
    return out


def _rolling_zscore_causal(x: np.ndarray, window: int) -> np.ndarray:
    n = x.size
    out = np.full(n, np.nan, dtype=np.float64)
    for i in range(window - 1, n):
        seg = x[i - window + 1:i + 1]
        if not np.all(np.isfinite(seg)):
            continue
        mu = float(np.mean(seg))
        sd = float(np.std(seg, ddof=1))
        if sd > _EPS:
            out[i] = (x[i] - mu) / sd
        else:
            out[i] = 0.0
    return out


def _ewma_causal(x: np.ndarray, span: int) -> np.ndarray:
    n = x.size
    out = np.full(n, np.nan, dtype=np.float64)
    alpha = 2.0 / (float(span) + 1.0)
    prev = np.nan
    for i in range(n):
        v = x[i]
        if not math.isfinite(v):
            out[i] = prev
            continue
        prev = v if not math.isfinite(prev) else alpha * v + (1.0 - alpha) * prev
        out[i] = prev
    return out


# ---------------------------------------------------------------------------
# Family 1: Price / Volatility Structure
# ---------------------------------------------------------------------------
def extract_price_volatility_features(
    open_px: Any,
    high_px: Any,
    low_px: Any,
    close_px: Any,
    *,
    periods_per_year: float = 365.0,
    short_window: int = 14,
    long_window: int = 30,
) -> Dict[str, np.ndarray]:
    """Pure causal Family 1 extractor: realized vol (CC/Parkinson/GK), vol-of-vol, Kaufman ER, ROC, trend persistence."""
    o = _require_1d_finite(open_px, "open_px", strictly_positive=True)
    n = o.size
    h = _require_1d_finite(high_px, "high_px", strictly_positive=True, expected_len=n)
    l = _require_1d_finite(low_px, "low_px", strictly_positive=True, expected_len=n)
    c = _require_1d_finite(close_px, "close_px", strictly_positive=True, expected_len=n)
    if np.any(h < l):
        raise FeatureStoreInputError("OHLC violation: high_px < low_px")
    if not math.isfinite(periods_per_year) or periods_per_year <= 0.0:
        raise FeatureStoreInputError("periods_per_year must be finite and > 0")
    sw = _validate_window(short_window, "short_window", 2)
    lw = _validate_window(long_window, "long_window", 3)

    ann = math.sqrt(float(periods_per_year))
    log_c = np.log(c)
    log_ret = np.empty(n, dtype=np.float64)
    log_ret[0] = np.nan
    log_ret[1:] = np.diff(log_c)

    # 1. Close-to-Close realized vol (short & long)
    rv_cc_14 = _rolling_std_causal(log_ret, sw, ddof=1) * ann
    rv_cc_30 = _rolling_std_causal(log_ret, lw, ddof=1) * ann

    # 2. Parkinson range volatility
    log_hl = np.log(h / l)
    park_var = (log_hl ** 2) / (4.0 * math.log(2.0))
    rv_parkinson_14 = np.sqrt(np.maximum(_rolling_mean_causal(park_var, sw), 0.0)) * ann

    # 3. Garman-Klass OHLC volatility
    log_co = np.log(c / o)
    gk_bar = 0.5 * (log_hl ** 2) - (2.0 * math.log(2.0) - 1.0) * (log_co ** 2)
    rv_garman_klass_14 = np.sqrt(np.maximum(_rolling_mean_causal(gk_bar, sw), 0.0)) * ann

    # 4. Normalized Vol-of-Vol over trailing short_window of GK vol
    vol_of_vol_14 = np.full(n, np.nan, dtype=np.float64)
    for i in range(2 * sw - 2, n):
        seg = rv_garman_klass_14[i - sw + 1:i + 1]
        if np.all(np.isfinite(seg)):
            mu = float(np.mean(seg))
            sd = float(np.std(seg, ddof=1))
            vol_of_vol_14[i] = sd / max(mu, _EPS)

    # 5. Kaufman Efficiency Ratio (short & long)
    abs_dc = np.zeros(n, dtype=np.float64)
    abs_dc[1:] = np.abs(np.diff(c))

    def _kaufman_er(w: int) -> np.ndarray:
        out = np.full(n, np.nan, dtype=np.float64)
        for i in range(w, n):
            path = float(np.sum(abs_dc[i - w + 1:i + 1]))
            net = abs(c[i] - c[i - w])
            out[i] = net / path if path > _EPS else 0.0
        return out

    kaufman_er_14 = _kaufman_er(sw)
    kaufman_er_30 = _kaufman_er(lw)

    # 6. Multi-horizon ROC (5, 20, 60)
    def _roc(horizon: int) -> np.ndarray:
        out = np.full(n, np.nan, dtype=np.float64)
        if n > horizon:
            out[horizon:] = c[horizon:] / c[:-horizon] - 1.0
        return out

    roc_5 = _roc(5)
    roc_20 = _roc(20)
    roc_60 = _roc(60)

    # 7. Trend persistence (signed directional persistence & variance ratio VR(5) over 20 bars)
    sign_ret = np.zeros(n, dtype=np.float64)
    sign_ret[1:] = np.sign(np.diff(c))
    trend_persistence_20 = _rolling_mean_causal(sign_ret, 20)

    variance_ratio_5_20 = np.full(n, np.nan, dtype=np.float64)
    k_vr = 5
    w_vr = 20
    for i in range(w_vr + k_vr, n):
        r1 = log_ret[i - w_vr + 1:i + 1]
        rk = log_c[i - w_vr + 1:i + 1] - log_c[i - w_vr + 1 - k_vr:i + 1 - k_vr]
        v1 = float(np.var(r1, ddof=1))
        vk = float(np.var(rk, ddof=1))
        if v1 > _EPS:
            variance_ratio_5_20[i] = vk / (float(k_vr) * v1)
        else:
            variance_ratio_5_20[i] = 1.0

    return {
        "rv_cc_14": rv_cc_14,
        "rv_cc_30": rv_cc_30,
        "rv_parkinson_14": rv_parkinson_14,
        "rv_garman_klass_14": rv_garman_klass_14,
        "vol_of_vol_14": vol_of_vol_14,
        "kaufman_er_14": kaufman_er_14,
        "kaufman_er_30": kaufman_er_30,
        "roc_5": roc_5,
        "roc_20": roc_20,
        "roc_60": roc_60,
        "trend_persistence_20": trend_persistence_20,
        "variance_ratio_5_20": variance_ratio_5_20,
    }


# ---------------------------------------------------------------------------
# Family 2: Microstructure & Orderbook (data/depth, data/m1, L2 quotes)
# ---------------------------------------------------------------------------
def extract_microstructure_features(
    close_px: Any,
    dollar_volume: Any,
    *,
    high_px: Any = None,
    low_px: Any = None,
    bid_px: Any = None,
    ask_px: Any = None,
    bid_sz: Any = None,
    ask_sz: Any = None,
    depth1: Any = None,
    depth5: Any = None,
    skew5: Any = None,
    taker_buy_qvol: Any = None,
    window: int = 20,
) -> Dict[str, np.ndarray]:
    """Pure causal Family 2 extractor: L2 imbalance, microprice skew, Kyle's lambda, volume-clock spike."""
    c = _require_1d_finite(close_px, "close_px", strictly_positive=True)
    n = c.size
    qvol = _require_1d_finite(dollar_volume, "dollar_volume", non_negative=True, expected_len=n)
    w = _validate_window(window, "window", 3)

    log_ret = np.zeros(n, dtype=np.float64)
    log_ret[1:] = np.diff(np.log(c))

    # 1. L2 imbalance & 2. Microprice skew
    if bid_sz is not None and ask_sz is not None:
        bsz = _require_1d_finite(bid_sz, "bid_sz", non_negative=True, expected_len=n)
        asz = _require_1d_finite(ask_sz, "ask_sz", non_negative=True, expected_len=n)
        tot = bsz + asz
        l2_imbalance = np.where(tot > _EPS, (bsz - asz) / np.maximum(tot, _EPS), 0.0)
        if bid_px is not None and ask_px is not None:
            bpx = _require_1d_finite(bid_px, "bid_px", strictly_positive=True, expected_len=n)
            apx = _require_1d_finite(ask_px, "ask_px", strictly_positive=True, expected_len=n)
            if np.any(apx < bpx):
                raise FeatureStoreInputError("L2 violation: ask_px < bid_px")
            mid = 0.5 * (bpx + apx)
            spread = np.maximum(apx - bpx, _EPS)
            micro = np.where(tot > _EPS, (bpx * asz + apx * bsz) / np.maximum(tot, _EPS), mid)
            microprice_skew = np.clip((micro - mid) / spread, -1.0, 1.0)
        else:
            microprice_skew = 0.5 * l2_imbalance
    else:
        # Lake mode: data/depth (depth1, depth5, skew5) + data/m1 (taker_buy_qvol)
        tb_imb = np.zeros(n, dtype=np.float64)
        has_tb = taker_buy_qvol is not None
        if has_tb:
            tbq = _require_1d_finite(taker_buy_qvol, "taker_buy_qvol", non_negative=True, expected_len=n)
            tb_imb = np.where(qvol > _EPS, np.clip((2.0 * tbq - qvol) / np.maximum(qvol, _EPS), -1.0, 1.0), 0.0)

        if skew5 is not None:
            sk = _require_1d_finite(skew5, "skew5", expected_len=n)
            l2_imbalance = np.clip(sk, -1.0, 1.0)
            if depth1 is not None and depth5 is not None:
                d1 = _require_1d_finite(depth1, "depth1", non_negative=True, expected_len=n)
                d5 = _require_1d_finite(depth5, "depth5", non_negative=True, expected_len=n)
                conc = np.where(d5 > _EPS, np.clip(d1 / np.maximum(d5, _EPS), 0.0, 1.0), 0.5)
                microprice_skew = np.clip(l2_imbalance * (0.5 + 0.5 * conc) + (0.25 * tb_imb if has_tb else 0.0), -1.0, 1.0)
            else:
                microprice_skew = np.clip(0.5 * l2_imbalance + (0.25 * tb_imb if has_tb else 0.0), -1.0, 1.0)
        elif has_tb:
            l2_imbalance = tb_imb
            if high_px is not None and low_px is not None:
                h = _require_1d_finite(high_px, "high_px", strictly_positive=True, expected_len=n)
                l = _require_1d_finite(low_px, "low_px", strictly_positive=True, expected_len=n)
                rng = np.maximum(h - l, _EPS)
                clv = np.clip(((c - l) - (h - c)) / rng, -1.0, 1.0)
                microprice_skew = np.clip(0.5 * tb_imb + 0.5 * clv, -1.0, 1.0)
            else:
                microprice_skew = 0.5 * tb_imb
        else:
            # Pure OHLCV fallback
            if high_px is not None and low_px is not None:
                h = _require_1d_finite(high_px, "high_px", strictly_positive=True, expected_len=n)
                l = _require_1d_finite(low_px, "low_px", strictly_positive=True, expected_len=n)
                rng = np.maximum(h - l, _EPS)
                clv = np.clip(((c - l) - (h - c)) / rng, -1.0, 1.0)
                l2_imbalance = clv
                microprice_skew = 0.5 * clv
            else:
                l2_imbalance = np.sign(log_ret)
                microprice_skew = 0.5 * l2_imbalance

    # 3. Causal Kyle's lambda illiquidity proxy (price impact per $1M signed flow / depth-normalized)
    if taker_buy_qvol is not None:
        tbq_arr = np.asarray(taker_buy_qvol, dtype=np.float64)
        signed_flow_m = (2.0 * tbq_arr - qvol) / 1e6
    else:
        signed_flow_m = np.sign(log_ret) * (qvol / 1e6)

    kyle_lambda = np.full(n, np.nan, dtype=np.float64)
    depth_scale = None
    if depth1 is not None:
        depth_scale = np.maximum(_require_1d_finite(depth1, "depth1", non_negative=True, expected_len=n) / 1e6, 1e-6)
    for i in range(w, n):
        r_seg = log_ret[i - w + 1:i + 1]
        f_seg = signed_flow_m[i - w + 1:i + 1]
        f_c = f_seg - float(np.mean(f_seg))
        r_c = r_seg - float(np.mean(r_seg))
        denom = float(np.dot(f_c, f_c))
        if denom > _EPS:
            slope = float(np.dot(f_c, r_c)) / denom
            kyle_lambda[i] = max(slope, 0.0)
        else:
            amihud = float(np.mean(np.abs(r_seg) / np.maximum(qvol[i - w + 1:i + 1] / 1e6, 1e-6)))
            kyle_lambda[i] = amihud
        if depth_scale is not None and depth_scale[i] > 0.0 and kyle_lambda[i] == 0.0:
            kyle_lambda[i] = float(np.mean(np.abs(r_seg))) / depth_scale[i]

    # 4. Volume-clock spike ratio: qvol[t] / trailing median(qvol[t-w..t-1])
    volume_clock_spike = np.full(n, np.nan, dtype=np.float64)
    for i in range(w, n):
        prev_med = float(np.median(qvol[i - w:i]))
        volume_clock_spike[i] = qvol[i] / max(prev_med, 1.0)

    return {
        "l2_imbalance": l2_imbalance,
        "microprice_skew": microprice_skew,
        "kyle_lambda": kyle_lambda,
        "volume_clock_spike": volume_clock_spike,
    }


# ---------------------------------------------------------------------------
# Family 3: Derivatives & Carry (data/funding, data/oi / data/metrics)
# ---------------------------------------------------------------------------
def annualize_funding_rate(rate: Any, interval_hours: float = 1.0) -> np.ndarray:
    """Annualize venue funding on its own settlement clock (GROUND_TRUTH.md section 1.2)."""
    r = _require_1d_finite(rate, "funding_rate")
    if not math.isfinite(interval_hours) or interval_hours <= 0.0 or 24.0 % interval_hours != 0.0:
        raise FeatureStoreInputError("interval_hours must be positive and divide 24")
    return r * (24.0 / float(interval_hours)) * 365.0


def extract_derivatives_carry_features(
    funding_rate: Any,
    open_interest_usd: Any,
    dollar_volume: Any,
    *,
    interval_hours: float = 1.0,
    funding_cap_per_interval: float = HL_HOURLY_FUNDING_CAP,
    alt_funding_rate: Any = None,
    alt_interval_hours: float = 8.0,
    window: int = 30,
) -> Dict[str, np.ndarray]:
    """Pure causal Family 3 extractor: funding z-score, cap proximity, OI-to-volume crowding, cross-venue dispersion."""
    fr = _require_1d_finite(funding_rate, "funding_rate")
    n = fr.size
    oi = _require_1d_finite(open_interest_usd, "open_interest_usd", non_negative=True, expected_len=n)
    qvol = _require_1d_finite(dollar_volume, "dollar_volume", non_negative=True, expected_len=n)
    w = _validate_window(window, "window", 3)
    if not math.isfinite(funding_cap_per_interval) or funding_cap_per_interval <= 0.0:
        raise FeatureStoreInputError("funding_cap_per_interval must be finite and > 0")

    funding_annualized = annualize_funding_rate(fr, interval_hours=interval_hours)
    funding_zscore = _rolling_zscore_causal(funding_annualized, w)
    funding_cap_proximity = np.abs(fr) / float(funding_cap_per_interval)

    qvol_ema = _ewma_causal(qvol, span=w)
    oi_to_volume_crowding = oi / np.maximum(qvol_ema, 1.0)

    oi_pct_chg = np.zeros(n, dtype=np.float64)
    oi_pct_chg[1:] = (oi[1:] - oi[:-1]) / np.maximum(oi[:-1], 1.0)
    oi_change_zscore = _rolling_zscore_causal(oi_pct_chg, w)

    if alt_funding_rate is not None:
        alt_fr = _require_1d_finite(alt_funding_rate, "alt_funding_rate", expected_len=n)
        alt_ann = annualize_funding_rate(alt_fr, interval_hours=alt_interval_hours)
        cross_venue_funding_dispersion = funding_annualized - alt_ann
    else:
        cross_venue_funding_dispersion = np.zeros(n, dtype=np.float64)

    return {
        "funding_annualized": funding_annualized,
        "funding_zscore": funding_zscore,
        "funding_cap_proximity": funding_cap_proximity,
        "oi_to_volume_crowding": oi_to_volume_crowding,
        "oi_change_zscore": oi_change_zscore,
        "cross_venue_funding_dispersion": cross_venue_funding_dispersion,
    }


# ---------------------------------------------------------------------------
# Family 4: Options & Tail Risk (data/binance_bvol / data/bvol)
# ---------------------------------------------------------------------------
def extract_options_tail_features(
    bvol_iv: Any,
    realized_vol_short: Any,
    realized_vol_long: Any,
    *,
    iv_short: Any = None,
    iv_long: Any = None,
    iv_is_percent: bool = True,
    window: int = 30,
) -> Dict[str, np.ndarray]:
    """Pure causal Family 4 extractor: BVOL-vs-realized VRP spread/ratio, vol term-structure slope, tail-vol z-score."""
    iv_raw = _require_1d_finite(bvol_iv, "bvol_iv", strictly_positive=True)
    n = iv_raw.size
    rv_s = np.asarray(realized_vol_short, dtype=np.float64)
    rv_l = np.asarray(realized_vol_long, dtype=np.float64)
    if rv_s.ndim != 1 or rv_s.size != n or rv_l.ndim != 1 or rv_l.size != n:
        raise FeatureStoreInputError("realized_vol_short and realized_vol_long must match bvol_iv length")
    if np.any(np.isinf(rv_s)) or np.any(np.isinf(rv_l)):
        raise FeatureStoreInputError("realized_vol arrays must not contain Inf")
    w = _validate_window(window, "window", 5)

    scale = 0.01 if iv_is_percent else 1.0
    bvol_iv_ann = iv_raw * scale

    vrp_spread = np.where(np.isfinite(rv_l), bvol_iv_ann - rv_l, np.nan)
    vrp_ratio = np.where(np.isfinite(rv_l), bvol_iv_ann / np.maximum(rv_l, 1e-4), np.nan)

    if iv_short is not None and iv_long is not None:
        ivs = _require_1d_finite(iv_short, "iv_short", strictly_positive=True, expected_len=n) * scale
        ivl = _require_1d_finite(iv_long, "iv_long", strictly_positive=True, expected_len=n) * scale
        vol_term_structure_slope = ivl - ivs
    else:
        # Causal term-structure slope: anchor(30) - fast(7) implied vol (negative = vol backwardation / stress)
        iv_fast = _ewma_causal(bvol_iv_ann, span=7)
        iv_slow = _ewma_causal(bvol_iv_ann, span=w)
        vol_term_structure_slope = iv_slow - iv_fast

    tail_vol_zscore = _rolling_zscore_causal(bvol_iv_ann, w)

    return {
        "bvol_iv_ann": bvol_iv_ann,
        "vrp_spread": vrp_spread,
        "vrp_ratio": vrp_ratio,
        "vol_term_structure_slope": vol_term_structure_slope,
        "tail_vol_zscore": tail_vol_zscore,
    }


# ---------------------------------------------------------------------------
# Family 5: Events & Supply (data/unlocks, data/notices, data/listing_long)
# ---------------------------------------------------------------------------
def extract_events_supply_features(
    timestamps: Any,
    *,
    unlocked_supply: Any = None,
    known_upcoming_unlock: Any = None,
    adv_qty: Any = None,
    listing_release_ts: Optional[Any] = None,
    unlock_window: int = 30,
    listing_half_life_days: float = 30.0,
) -> Dict[str, np.ndarray]:
    """Pure causal Family 5 extractor: unlock overhang ratio, trailing unlock dilution, listing-age decay."""
    idx = _normalize_timestamps(timestamps, len(timestamps))
    n = len(idx)
    uw = _validate_window(unlock_window, "unlock_window", 2)
    if not math.isfinite(listing_half_life_days) or listing_half_life_days <= 0.0:
        raise FeatureStoreInputError("listing_half_life_days must be finite and > 0")

    unlock_dilution_30d = np.zeros(n, dtype=np.float64)
    unlock_overhang_ratio = np.zeros(n, dtype=np.float64)

    adv_arr: Optional[np.ndarray] = None
    if adv_qty is not None:
        adv_arr = _require_1d_finite(adv_qty, "adv_qty", non_negative=True, expected_len=n)

    if unlocked_supply is not None:
        unl = _require_1d_finite(unlocked_supply, "unlocked_supply", non_negative=True, expected_len=n)
        for i in range(uw, n):
            prev = unl[i - uw]
            delta = max(unl[i] - prev, 0.0)
            unlock_dilution_30d[i] = delta / max(prev, 1.0)
            if adv_arr is not None:
                unlock_overhang_ratio[i] = delta / max(float(uw) * adv_arr[i], 1.0)
            else:
                unlock_overhang_ratio[i] = unlock_dilution_30d[i]

    if known_upcoming_unlock is not None:
        # Strictly point-in-time announced upcoming unlock schedule stamped at bar t
        kup = _require_1d_finite(known_upcoming_unlock, "known_upcoming_unlock", non_negative=True, expected_len=n)
        if adv_arr is not None:
            unlock_overhang_ratio = kup / np.maximum(adv_arr, 1.0)
        else:
            unlock_overhang_ratio = kup

    # Strictly causal listing age: future listing dates (> idx[i]) are invisible at idx[i].
    listing_age_days = np.full(n, 365.0, dtype=np.float64)
    if listing_release_ts is not None:
        rel_ts = pd.Timestamp(listing_release_ts)
        if rel_ts.tzinfo is not None:
            rel_ts = rel_ts.tz_convert("UTC").tz_localize(None)
        for i, ts in enumerate(idx):
            if ts >= rel_ts:
                listing_age_days[i] = max(0.0, (ts - rel_ts).total_seconds() / 86400.0)
            else:
                listing_age_days[i] = 365.0
    else:
        # Fallback: age elapsed since first observed timestamp in the series (strictly causal)
        t0 = idx[0]
        for i, ts in enumerate(idx):
            listing_age_days[i] = max(0.0, (ts - t0).total_seconds() / 86400.0)

    decay_k = math.log(2.0) / float(listing_half_life_days)
    listing_age_decay = np.exp(-decay_k * listing_age_days)

    return {
        "unlock_overhang_ratio": unlock_overhang_ratio,
        "unlock_dilution_30d": unlock_dilution_30d,
        "listing_age_days": listing_age_days,
        "listing_age_decay": listing_age_decay,
    }


# ---------------------------------------------------------------------------
# Family 6: Session & Cross-Asset (data/etf, data/xyz)
# ---------------------------------------------------------------------------
def utc_session_bucket_for_hour(hour: int) -> Tuple[str, int]:
    """Map UTC hour [0..23] to (bucket_name, code): Asia(0), Europe(1), US(2), Overnight(3)."""
    if hour < 0 or hour > 23:
        raise FeatureStoreInputError(f"UTC hour out of range: {hour}")
    if hour < 8:
        return "Asia", 0
    if hour < 13:
        return "Europe", 1
    if hour < 21:
        return "US", 2
    return "Overnight", 3


def extract_session_cross_asset_features(
    timestamps: Any,
    asset_close: Any,
    btc_close: Any,
    *,
    macro_close: Any = None,
    beta_window: int = 30,
) -> Dict[str, np.ndarray]:
    """Pure causal Family 6 extractor: UTC session bucket, rolling BTC beta, residualized alpha, macro beta."""
    ac = _require_1d_finite(asset_close, "asset_close", strictly_positive=True)
    n = ac.size
    bc = _require_1d_finite(btc_close, "btc_close", strictly_positive=True, expected_len=n)
    idx = _normalize_timestamps(timestamps, n)
    bw = _validate_window(beta_window, "beta_window", 5)

    hours = idx.hour.to_numpy(dtype=np.int64)
    session_code = np.empty(n, dtype=np.float64)
    s_asia = np.zeros(n, dtype=np.float64)
    s_eu = np.zeros(n, dtype=np.float64)
    s_us = np.zeros(n, dtype=np.float64)
    s_ov = np.zeros(n, dtype=np.float64)
    for i, h in enumerate(hours):
        _, code = utc_session_bucket_for_hour(int(h))
        session_code[i] = float(code)
        if code == 0:
            s_asia[i] = 1.0
        elif code == 1:
            s_eu[i] = 1.0
        elif code == 2:
            s_us[i] = 1.0
        else:
            s_ov[i] = 1.0

    utc_hour_sin = np.sin(2.0 * math.pi * hours / 24.0)
    utc_hour_cos = np.cos(2.0 * math.pi * hours / 24.0)

    r_asset = np.zeros(n, dtype=np.float64)
    r_btc = np.zeros(n, dtype=np.float64)
    r_asset[1:] = np.diff(np.log(ac))
    r_btc[1:] = np.diff(np.log(bc))

    btc_beta = np.full(n, np.nan, dtype=np.float64)
    btc_residual_alpha = np.full(n, np.nan, dtype=np.float64)
    for i in range(bw, n):
        xa = r_asset[i - bw + 1:i + 1]
        xb = r_btc[i - bw + 1:i + 1]
        xb_c = xb - float(np.mean(xb))
        xa_c = xa - float(np.mean(xa))
        vb = float(np.dot(xb_c, xb_c))
        btc_beta[i] = float(np.dot(xb_c, xa_c)) / vb if vb > _EPS else 0.0
        # Strictly out-of-sample residual alpha using lagged beta[i - 1]
        if i > bw and math.isfinite(btc_beta[i - 1]):
            btc_residual_alpha[i] = r_asset[i] - btc_beta[i - 1] * r_btc[i]

    btc_residual_alpha_cum20 = np.full(n, np.nan, dtype=np.float64)
    for i in range(bw + 20, n):
        seg = btc_residual_alpha[i - 19:i + 1]
        if np.all(np.isfinite(seg)):
            btc_residual_alpha_cum20[i] = float(np.sum(seg))

    macro_beta = np.zeros(n, dtype=np.float64)
    macro_corr = np.zeros(n, dtype=np.float64)
    if macro_close is not None:
        mc = _require_1d_finite(macro_close, "macro_close", strictly_positive=True, expected_len=n)
        r_macro = np.zeros(n, dtype=np.float64)
        r_macro[1:] = np.diff(np.log(mc))
        macro_beta = np.full(n, np.nan, dtype=np.float64)
        macro_corr = np.full(n, np.nan, dtype=np.float64)
        for i in range(bw, n):
            xa = r_asset[i - bw + 1:i + 1]
            xm = r_macro[i - bw + 1:i + 1]
            xm_c = xm - float(np.mean(xm))
            xa_c = xa - float(np.mean(xa))
            vm = float(np.dot(xm_c, xm_c))
            va = float(np.dot(xa_c, xa_c))
            if vm > _EPS:
                macro_beta[i] = float(np.dot(xm_c, xa_c)) / vm
            else:
                macro_beta[i] = 0.0
            if vm > _EPS and va > _EPS:
                macro_corr[i] = float(np.dot(xm_c, xa_c)) / math.sqrt(vm * va)
            else:
                macro_corr[i] = 0.0

    return {
        "utc_session_code": session_code,
        "session_asia": s_asia,
        "session_europe": s_eu,
        "session_us": s_us,
        "session_overnight": s_ov,
        "utc_hour_sin": utc_hour_sin,
        "utc_hour_cos": utc_hour_cos,
        "btc_beta": btc_beta,
        "btc_residual_alpha": btc_residual_alpha,
        "btc_residual_alpha_cum20": btc_residual_alpha_cum20,
        "macro_beta": macro_beta,
        "macro_corr": macro_corr,
    }


# ---------------------------------------------------------------------------
# Family 7: Regime State (Online Mahalanobis Turbulence & Absorption Ratio)
# ---------------------------------------------------------------------------
def _regime_code_from_scores(turb_z: float, ar_shift: float) -> Tuple[str, int]:
    if not math.isfinite(turb_z):
        return "CALM", 0
    ars = ar_shift if math.isfinite(ar_shift) else 0.0
    if turb_z >= 3.0:
        return "CRISIS", 3
    if turb_z >= 2.0 or ars >= 1.5:
        return "TURBULENT", 2
    if turb_z >= 1.0 or ars >= 1.0:
        return "ELEVATED", 1
    return "CALM", 0


def extract_regime_state_features(
    returns_matrix: Any,
    *,
    window: int = 60,
    zscore_window: int = 30,
    shrinkage: float = 0.20,
    top_eig_fraction: float = 0.20,
) -> Dict[str, np.ndarray]:
    """Pure causal Family 7 extractor: online Mahalanobis turbulence & Kritzman absorption ratio."""
    R = _require_2d_finite(returns_matrix, "returns_matrix", min_rows=5, min_cols=1)
    n, k = R.shape
    w = _validate_window(window, "window", 4)
    zw = _validate_window(zscore_window, "zscore_window", 4)
    if not math.isfinite(shrinkage) or not (0.0 <= shrinkage <= 1.0):
        raise FeatureStoreInputError("shrinkage must be in [0, 1]")
    if not math.isfinite(top_eig_fraction) or not (0.0 < top_eig_fraction <= 1.0):
        raise FeatureStoreInputError("top_eig_fraction must be in (0, 1]")

    turb = np.full(n, np.nan, dtype=np.float64)
    ar = np.full(n, np.nan, dtype=np.float64)
    n_top = max(1, int(math.ceil(top_eig_fraction * k)))
    if k > 1:
        n_top = min(n_top, k - 1)
    eye = np.eye(k, dtype=np.float64)

    for i in range(w, n):
        # Strictly past window [i - w .. i - 1] for out-of-sample Mahalanobis turbulence of row i
        hist = R[i - w:i]
        mu = np.mean(hist, axis=0)
        centered = hist - mu
        cov = (centered.T @ centered) / float(w - 1)
        avg_var = float(np.trace(cov)) / float(k)
        shrunk = (1.0 - shrinkage) * cov + shrinkage * avg_var * eye + 1e-10 * eye
        diff = R[i] - mu
        solved = np.linalg.solve(shrunk, diff)
        turb[i] = max(float(np.dot(diff, solved)) / float(k), 0.0)

        # Absorption ratio on trailing causal covariance [i - w + 1 .. i]
        cur_win = R[i - w + 1:i + 1]
        c_cur = cur_win - np.mean(cur_win, axis=0)
        cov_cur = (c_cur.T @ c_cur) / float(w - 1)
        cov_cur = 0.5 * (cov_cur + cov_cur.T)
        eigs = np.maximum(np.linalg.eigvalsh(cov_cur), 0.0)
        tot_var = float(np.sum(eigs))
        if tot_var > _EPS:
            top_var = float(np.sum(eigs[-n_top:]))
            ar[i] = top_var / tot_var
        else:
            ar[i] = 1.0

    turbulence_zscore = _rolling_zscore_causal(turb, zw)
    absorption_ratio_shift = _rolling_zscore_causal(ar, zw)
    regime_state_code = np.zeros(n, dtype=np.float64)
    for i in range(n):
        _, code = _regime_code_from_scores(turbulence_zscore[i], absorption_ratio_shift[i])
        regime_state_code[i] = float(code)

    return {
        "mahalanobis_turbulence": turb,
        "turbulence_zscore": turbulence_zscore,
        "absorption_ratio": ar,
        "absorption_ratio_shift": absorption_ratio_shift,
        "regime_state_code": regime_state_code,
    }


# ---------------------------------------------------------------------------
# Unified Multi-Domain Feature Matrix Builder
# ---------------------------------------------------------------------------
def build_unified_feature_matrix(
    *,
    timestamps: Any,
    open_px: Any,
    high_px: Any,
    low_px: Any,
    close_px: Any,
    dollar_volume: Any,
    btc_close: Any,
    returns_matrix: Any,
    funding_rate: Any,
    open_interest_usd: Any,
    bvol_iv: Any,
    alt_funding_rate: Any = None,
    bid_px: Any = None,
    ask_px: Any = None,
    bid_sz: Any = None,
    ask_sz: Any = None,
    depth1: Any = None,
    depth5: Any = None,
    skew5: Any = None,
    taker_buy_qvol: Any = None,
    unlocked_supply: Any = None,
    known_upcoming_unlock: Any = None,
    adv_qty: Any = None,
    listing_release_ts: Optional[Any] = None,
    macro_close: Any = None,
    funding_interval_hours: float = 1.0,
    alt_funding_interval_hours: float = 8.0,
    funding_cap_per_interval: float = HL_HOURLY_FUNDING_CAP,
    iv_is_percent: bool = True,
    periods_per_year: float = 365.0,
    regime_window: int = 40,
    regime_zscore_window: int = 20,
) -> pd.DataFrame:
    """Assemble all 7 strictly causal feature families onto one aligned DataFrame."""
    c = _require_1d_finite(close_px, "close_px", strictly_positive=True)
    idx = _normalize_timestamps(timestamps, c.size)

    f1 = extract_price_volatility_features(
        open_px, high_px, low_px, c, periods_per_year=periods_per_year
    )
    f2 = extract_microstructure_features(
        c,
        dollar_volume,
        high_px=high_px,
        low_px=low_px,
        bid_px=bid_px,
        ask_px=ask_px,
        bid_sz=bid_sz,
        ask_sz=ask_sz,
        depth1=depth1,
        depth5=depth5,
        skew5=skew5,
        taker_buy_qvol=taker_buy_qvol,
    )
    f3 = extract_derivatives_carry_features(
        funding_rate,
        open_interest_usd,
        dollar_volume,
        interval_hours=funding_interval_hours,
        funding_cap_per_interval=funding_cap_per_interval,
        alt_funding_rate=alt_funding_rate,
        alt_interval_hours=alt_funding_interval_hours,
    )
    f4 = extract_options_tail_features(
        bvol_iv,
        f1["rv_cc_14"],
        f1["rv_cc_30"],
        iv_is_percent=iv_is_percent,
    )
    f5 = extract_events_supply_features(
        idx,
        unlocked_supply=unlocked_supply,
        known_upcoming_unlock=known_upcoming_unlock,
        adv_qty=adv_qty,
        listing_release_ts=listing_release_ts,
    )
    f6 = extract_session_cross_asset_features(
        idx,
        c,
        btc_close,
        macro_close=macro_close,
    )
    f7 = extract_regime_state_features(
        returns_matrix,
        window=regime_window,
        zscore_window=regime_zscore_window,
    )

    merged: Dict[str, np.ndarray] = {}
    for fam in (f1, f2, f3, f4, f5, f6, f7):
        merged.update(fam)
    return pd.DataFrame(merged, index=idx)


# ---------------------------------------------------------------------------
# Strict prefix_sha256 lookahead-shuffling proof + leaky negative control
# ---------------------------------------------------------------------------
def _digest_array(a: Any) -> str:
    arr = np.asarray(a, dtype=np.float64)
    finite = np.isfinite(arr)
    z = np.where(finite, arr, 0.0)
    z = np.where(z == 0.0, 0.0, z)
    h = hashlib.sha256()
    h.update(np.ascontiguousarray(finite).tobytes())
    h.update(np.ascontiguousarray(z, dtype="<f8").tobytes())
    h.update(str(arr.shape).encode("ascii"))
    return h.hexdigest()


def _mutate_suffix(arr: np.ndarray, cut: int, seed: int, *, preserve_positive: bool = False) -> np.ndarray:
    """Deterministically permute and perturb rows >= cut while keeping row cut guaranteed changed."""
    out = np.array(arr, dtype=np.float64, copy=True)
    if out.shape[0] <= cut + 1:
        return out
    rng = np.random.default_rng(seed)
    cols = out.reshape(out.shape[0], -1)
    for j in range(cols.shape[1]):
        tail = cols[cut:, j].copy()
        finite = np.flatnonzero(np.isfinite(tail))
        if finite.size < 2:
            continue
        vals = rng.permutation(tail[finite])
        if np.ptp(vals) == 0.0:
            vals = vals * 1.29 + (0.05 if preserve_positive else 1.0)
        elif vals[0] == tail[finite][0]:
            diff_idx = np.flatnonzero(vals != vals[0])
            if diff_idx.size > 0:
                k = int(diff_idx[0])
                vals[0], vals[k] = vals[k], vals[0]
        if preserve_positive:
            vals = np.maximum(vals, 1e-6)
        tail[finite] = vals
        cols[cut:, j] = tail
    return cols.reshape(out.shape)


def _leaky_global_zscore_feature(close_px: np.ndarray) -> np.ndarray:
    """Deliberate leaky negative control: uses full-sample mean/std and shift(-1) return."""
    c = np.asarray(close_px, dtype=np.float64)
    fwd = np.concatenate((c[1:] / c[:-1] - 1.0, [0.0]))
    mu = float(np.mean(fwd))
    sd = max(float(np.std(fwd)), _EPS)
    return (fwd - mu) / sd


def verify_feature_store_causality(
    feature_fn: Callable[[Mapping[str, Any]], pd.DataFrame],
    inputs: Mapping[str, Any],
    *,
    mutable_keys: Sequence[str],
    positive_keys: Iterable[str] = (),
    cut_fracs: Sequence[float] = (0.55, 0.75),
    seed: int = 4101,
    origin: str = "SYNTHETIC",
) -> Dict[str, Any]:
    """Verify bit-identical prefix_sha256 before cut when rows >= cut are mutated, plus leaky negative control."""
    if not mutable_keys:
        raise FeatureStoreInputError("mutable_keys must be non-empty")
    pos_set = set(positive_keys)
    base_df = feature_fn(inputs)
    base_arr = base_df.to_numpy(dtype=np.float64)
    n = base_arr.shape[0]
    if n < 20:
        raise FeatureStoreInputError("Need at least 20 rows for causality proof")

    all_passed = True
    primary_prefix_sha = ""
    primary_shuffled_sha = ""
    primary_cut = max(5, int(n * cut_fracs[0]))
    cuts_checked = 0

    for c_idx, frac in enumerate(cut_fracs):
        cut = max(5, min(n - 2, int(n * frac)))
        mutated = dict(inputs)
        # Keep OHLC invariant high >= max(open, close) >= low if OHLC keys are present together
        for j, k in enumerate(mutable_keys):
            arr = np.asarray(inputs[k], dtype=np.float64)
            mutated[k] = _mutate_suffix(arr, cut, seed + c_idx * 97 + j, preserve_positive=(k in pos_set))
        if {"open_px", "high_px", "low_px", "close_px"}.issubset(mutated):
            o_m = np.asarray(mutated["open_px"], dtype=np.float64)
            h_m = np.asarray(mutated["high_px"], dtype=np.float64)
            l_m = np.asarray(mutated["low_px"], dtype=np.float64)
            c_m = np.asarray(mutated["close_px"], dtype=np.float64)
            mutated["high_px"] = np.maximum.reduce([o_m, h_m, l_m, c_m])
            mutated["low_px"] = np.minimum.reduce([o_m, h_m, l_m, c_m])

        after_df = feature_fn(mutated)
        after_arr = after_df.to_numpy(dtype=np.float64)
        d0 = _digest_array(base_arr[:cut])
        d1 = _digest_array(after_arr[:cut])
        if c_idx == 0:
            primary_cut = cut
            primary_prefix_sha = d0
            primary_shuffled_sha = d1
        if d0 != d1:
            all_passed = False
        cuts_checked += 1

    # Deliberate leaky negative control: MUST fail (prefix digest must change!)
    first_key = mutable_keys[0]
    base_first = np.asarray(inputs[first_key], dtype=np.float64)
    if base_first.ndim > 1:
        base_first = base_first[:, 0]
    mut_first = _mutate_suffix(base_first, primary_cut, seed + 999, preserve_positive=(first_key in pos_set))
    nc_base = _digest_array(_leaky_global_zscore_feature(base_first)[:primary_cut])
    nc_mut = _digest_array(_leaky_global_zscore_feature(mut_first)[:primary_cut])
    negative_control_detected = nc_base != nc_mut

    finite_active = int(np.sum(np.isfinite(base_arr[:primary_cut])))
    vacuous = finite_active == 0

    return {
        "passed": bool(all_passed and negative_control_detected and not vacuous),
        "prefix_rows": int(primary_cut),
        "total_rows": int(n),
        "feature_columns": int(base_arr.shape[1]),
        "prefix_sha256": primary_prefix_sha,
        "shuffled_prefix_sha256": primary_shuffled_sha,
        "cuts_checked": int(cuts_checked),
        "active_finite_cells": finite_active,
        "vacuous": bool(vacuous),
        "negative_control_detected": bool(negative_control_detected),
        "negative_control_base_sha256": nc_base,
        "negative_control_mutated_sha256": nc_mut,
        "inputs_shuffled": sorted(str(k) for k in mutable_keys),
        "proof_input_origin": origin,
    }


# ---------------------------------------------------------------------------
# Worktree-aware local data/ lake discovery & strict sealed-holdout loaders
# ---------------------------------------------------------------------------
def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _main_checkout_of(root: Path) -> Optional[Path]:
    """Resolve main checkout root from a git worktree's ``.git`` pointer file."""
    marker = root / ".git"
    try:
        if marker.is_file():
            text = marker.read_text(encoding="utf-8", errors="replace").strip()
            if text.startswith("gitdir:"):
                gitdir = Path(text.split(":", 1)[1].strip())
                if not gitdir.is_absolute():
                    gitdir = (root / gitdir).resolve()
                if gitdir.parent.name == "worktrees":
                    return gitdir.parent.parent.parent
    except OSError:
        return None
    return None


def _assert_not_forbidden_path(path: Path) -> None:
    parts = {p.lower() for p in path.parts}
    if parts & _FORBIDDEN_PATH_PARTS:
        raise FeatureStoreInputError(f"Refused forbidden/sealed path component: {sorted(parts & _FORBIDDEN_PATH_PARTS)}")


def resolve_data_dir(data_dir: Any = None) -> Optional[Path]:
    """Resolve local read-only ``data/`` directory cleanly across worktrees & APEX_DATA_DIR."""
    if data_dir is not None:
        if isinstance(data_dir, str) and not data_dir.strip():
            return None
        p = Path(data_dir)
        _assert_not_forbidden_path(p)
        try:
            return p if p.is_dir() and not p.is_symlink() else None
        except OSError:
            return None

    candidates: List[Path] = []
    env_val = os.environ.get("APEX_DATA_DIR")
    if env_val and env_val.strip():
        p_env = Path(env_val.strip())
        _assert_not_forbidden_path(p_env)
        candidates.append(p_env)
    root = _repo_root()
    candidates.append(root / "data")
    main_co = _main_checkout_of(root)
    if main_co is not None:
        candidates.append(main_co / "data")

    for cand in candidates:
        try:
            if cand.is_dir() and not cand.is_symlink():
                return cand
        except OSError:
            continue
    return None


def _safe_child_path(base: Path, *parts: str) -> Optional[Path]:
    for part in parts:
        clean = part.replace("\\", "/")
        for seg in clean.split("/"):
            if seg.lower() in _FORBIDDEN_PATH_PARTS or seg == "..":
                raise FeatureStoreInputError(f"Refused sealed/forbidden sub-path: {part}")
    target = base.joinpath(*parts)
    try:
        if target.is_symlink():
            return None
        return target
    except OSError:
        return None


def _count_files_bounded(directory: Path, max_files: int = 12000) -> Tuple[int, bool]:
    count = 0
    truncated = False
    stack = [directory]
    while stack and not truncated:
        cur = stack.pop()
        try:
            entries = list(os.scandir(cur))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                if entry.name.lower() in _FORBIDDEN_PATH_PARTS:
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False):
                    count += 1
                    if count >= max_files:
                        truncated = True
                        break
            except OSError:
                continue
    return count, truncated


def catalog_local_data_lake(data_dir: Any = None) -> Dict[str, Any]:
    """Inventory all 20 non-holdout local data/ domains mapped to the 7 feature families (m1_oos excluded)."""
    base = resolve_data_dir(data_dir)
    domains: List[Dict[str, Any]] = []
    present_count = 0
    total_files = 0
    families_covered: set[str] = set()

    for key, rel, family in DATA_LAKE_DOMAIN_SPECS:
        exists = False
        file_count = 0
        truncated = False
        if base is not None:
            target = _safe_child_path(base, *rel.split("/"))
            if target is not None and target.is_dir():
                file_count, truncated = _count_files_bounded(target)
                exists = file_count > 0
        if exists:
            present_count += 1
            total_files += file_count
            families_covered.add(family)
        domains.append({
            "dataset_key": key,
            "feature_family": family,
            "present": exists,
            "file_count": file_count,
            "file_count_truncated": truncated,
        })

    # Record sealed m1_oos status strictly as excluded without reading inside it
    sealed_present = False
    if base is not None:
        try:
            sealed_present = (base / "m1_oos").is_dir()
        except OSError:
            sealed_present = False

    total_specs = len(DATA_LAKE_DOMAIN_SPECS)
    util_pct = (
        (Decimal(present_count) * Decimal("100") / Decimal(total_specs)).quantize(_QUANT2, rounding=ROUND_HALF_EVEN)
        if total_specs > 0
        else _ZERO.quantize(_QUANT2)
    )
    return {
        "data_dir_available": base is not None,
        "domains_cataloged": total_specs,
        "domains_present": present_count,
        "domain_coverage_pct": util_pct,
        "total_files_indexed": total_files,
        "families_covered": sorted(families_covered),
        "families_covered_count": len(families_covered),
        "sealed_holdouts_excluded": sorted(SEALED_DATA_SUBDIRS),
        "sealed_m1_oos_untouched": True,
        "sealed_m1_oos_detected_on_disk": sealed_present,
        "domains": domains,
    }


def _read_parquet_pre_holdout(
    path: Path,
    end_ts: pd.Timestamp,
    *,
    columns: Optional[Sequence[str]] = None,
) -> Optional[pd.DataFrame]:
    _assert_not_forbidden_path(path)
    if not path.is_file() or path.is_symlink():
        return None
    df = pd.read_parquet(path, columns=list(columns) if columns is not None else None)
    if isinstance(df.index, pd.DatetimeIndex):
        if df.index.tz is not None:
            df.index = df.index.tz_convert("UTC").tz_localize(None)
        df = df.sort_index()
        return HG.guard_read(df.loc[df.index <= end_ts], HOLDOUT_GUARD_PURPOSE, path)
    if "t" in df.columns:
        idx = pd.to_datetime(df["t"], unit="ms", utc=False, errors="coerce")
        df = df.assign(_t=idx).dropna(subset=["_t"]).set_index("_t").sort_index()
        return HG.guard_read(df.loc[df.index <= end_ts], HOLDOUT_GUARD_PURPOSE, path)
    return df


def _load_real_dev_bundle(
    data_dir: Optional[Path],
    *,
    symbol: str = "ETH",
    benchmark: str = "BTC",
    dev_end: pd.Timestamp = BINANCE_DEV_END,
) -> Optional[Dict[str, Any]]:
    """Load real strictly pre-holdout (<= 2024-12-31) multi-domain panel from local data/ lake."""
    if data_dir is None:
        return None
    sym_u = symbol.upper()
    ben_u = benchmark.upper()
    ohlcv_path = _safe_child_path(data_dir, "universe_ohlcv", f"{sym_u}USDT.parquet")
    btc_path = _safe_child_path(data_dir, "universe_ohlcv", f"{ben_u}USDT.parquet")
    if ohlcv_path is None or btc_path is None:
        return None
    asset_df = _read_parquet_pre_holdout(ohlcv_path, dev_end)
    btc_df = _read_parquet_pre_holdout(btc_path, dev_end)
    if asset_df is None or btc_df is None or len(asset_df) < 120 or len(btc_df) < 120:
        return None

    # Align on shared pre-holdout daily index (2023-06-20..2024-12-31 where BVOL/depth/funding overlap richly)
    common_idx = asset_df.index.intersection(btc_df.index).sort_values()
    if len(common_idx) > 400:
        # Use up to last 550 pre-holdout days (covers 2023-06..2024-12 across all 7 domains cleanly)
        common_idx = common_idx[-550:]
    asset_df = asset_df.reindex(common_idx).ffill().dropna()
    common_idx = asset_df.index
    btc_df = btc_df.reindex(common_idx).ffill().dropna()
    common_idx = asset_df.index.intersection(btc_df.index)
    asset_df = asset_df.loc[common_idx]
    btc_df = btc_df.loc[common_idx]
    n = len(common_idx)
    if n < 100:
        return None

    sources_used: List[str] = ["data/universe_ohlcv"]

    # Cross-asset panel for Family 7 regime state (BTC, ETH, SOL, BNB if present)
    ret_cols: List[np.ndarray] = []
    for coin in ("BTC", "ETH", "SOL", "BNB"):
        p = _safe_child_path(data_dir, "universe_ohlcv", f"{coin}USDT.parquet")
        cdf = _read_parquet_pre_holdout(p, dev_end) if p is not None else None
        if cdf is not None and "close" in cdf.columns:
            s = cdf["close"].reindex(common_idx).ffill()
            if s.notna().all() and (s > 0).all():
                r = np.zeros(n, dtype=np.float64)
                r[1:] = np.diff(np.log(s.to_numpy(dtype=np.float64)))
                ret_cols.append(r)
    if len(ret_cols) < 2:
        r_a = np.zeros(n, dtype=np.float64)
        r_b = np.zeros(n, dtype=np.float64)
        r_a[1:] = np.diff(np.log(asset_df["close"].to_numpy(dtype=np.float64)))
        r_b[1:] = np.diff(np.log(btc_df["close"].to_numpy(dtype=np.float64)))
        ret_cols = [r_a, r_b]
    returns_matrix = np.column_stack(ret_cols)

    # Family 2: data/depth + data/m1 (pre-holdout <= dev_end ONLY; NEVER data/m1_oos!)
    depth1 = depth5 = skew5 = None
    dp = _safe_child_path(data_dir, "depth", f"{sym_u}USDT.parquet")
    if dp is not None:
        ddf = _read_parquet_pre_holdout(dp, dev_end)
        if ddf is not None and {"depth1", "depth5", "skew5"}.issubset(ddf.columns):
            al = ddf[["depth1", "depth5", "skew5"]].reindex(common_idx, method="ffill")
            if al["skew5"].notna().any():
                # Strictly causal fill for early bars before first snapshot (neutral 0.0 skew, positive depth)
                first_d1 = float(al["depth1"].dropna().iloc[0]) if al["depth1"].notna().any() else 1e6
                first_d5 = float(al["depth5"].dropna().iloc[0]) if al["depth5"].notna().any() else 5e6
                depth1 = al["depth1"].fillna(first_d1).to_numpy(dtype=np.float64)
                depth5 = al["depth5"].fillna(first_d5).to_numpy(dtype=np.float64)
                skew5 = al["skew5"].fillna(0.0).to_numpy(dtype=np.float64)
                sources_used.append("data/depth")

    taker_buy_qvol = None
    m1p = _safe_child_path(data_dir, "m1", f"{sym_u}.parquet")
    if m1p is not None and m1p.is_file():
        m1df = _read_parquet_pre_holdout(m1p, dev_end, columns=("qvol", "tbq"))
        if m1df is not None and len(m1df) > 0 and {"qvol", "tbq"}.issubset(m1df.columns):
            m1_daily = m1df[["qvol", "tbq"]].resample("1D").sum()
            q_day = m1_daily["qvol"].reindex(common_idx)
            tb_day = m1_daily["tbq"].reindex(common_idx)
            fallback_q = asset_df["qvol"].to_numpy(dtype=np.float64)
            # Where 1m tape exists (2024), use real taker-buy quote volume; earlier pre-2024 bars use neutral 0.5*qvol
            ratio = np.where(
                q_day.notna().to_numpy() & (q_day.fillna(0.0).to_numpy() > 0.0),
                np.clip(tb_day.fillna(0.0).to_numpy() / np.maximum(q_day.fillna(1.0).to_numpy(), 1.0), 0.0, 1.0),
                0.5,
            )
            taker_buy_qvol = ratio * fallback_q
            sources_used.append("data/m1")

    # Family 3: data/funding (HL 1h + Binance 8h) + data/metrics (or data/oi)
    hl_fp = _safe_child_path(data_dir, "funding", f"hyperliquid_{sym_u}.parquet")
    bn_fp = _safe_child_path(data_dir, "funding", f"binance_{sym_u}USDT.parquet")
    funding_interval = 8.0
    funding_cap = BINANCE_8H_FUNDING_CAP
    funding_rate = np.full(n, 0.0001, dtype=np.float64)
    alt_funding_rate = None
    alt_interval = 8.0

    bn_daily = None
    if bn_fp is not None:
        bdf = _read_parquet_pre_holdout(bn_fp, dev_end)
        if bdf is not None and "rate" in bdf.columns and len(bdf) > 0:
            bn_daily = bdf["rate"].resample("1D").mean().reindex(common_idx).ffill().fillna(0.0001).to_numpy(dtype=np.float64)
            sources_used.append("data/funding")

    hl_daily = None
    if hl_fp is not None:
        hdf = _read_parquet_pre_holdout(hl_fp, dev_end)
        if hdf is not None and "rate" in hdf.columns and len(hdf) > 0:
            hl_daily = hdf["rate"].resample("1D").mean().reindex(common_idx).ffill().fillna(0.0000125).to_numpy(dtype=np.float64)
            if "data/funding" not in sources_used:
                sources_used.append("data/funding")

    if hl_daily is not None:
        funding_rate = hl_daily
        funding_interval = 1.0
        funding_cap = HL_HOURLY_FUNDING_CAP
        if bn_daily is not None:
            alt_funding_rate = bn_daily
            alt_interval = 8.0
    elif bn_daily is not None:
        funding_rate = bn_daily
        funding_interval = 8.0
        funding_cap = BINANCE_8H_FUNDING_CAP

    oi_usd = np.maximum(asset_df["qvol"].to_numpy(dtype=np.float64), 1.0)
    for oi_sub, oi_name in (("metrics", f"{sym_u}USDT_1h.parquet"), ("oi", f"{sym_u}USDT.parquet")):
        oip = _safe_child_path(data_dir, oi_sub, oi_name)
        if oip is not None:
            oidf = _read_parquet_pre_holdout(oip, dev_end)
            if oidf is not None and len(oidf) > 0:
                col = "oi_usd" if "oi_usd" in oidf.columns else ("oi" if "oi" in oidf.columns else None)
                if col is not None:
                    oi_day = oidf[col].resample("1D").last().reindex(common_idx).ffill()
                    if oi_day.notna().any():
                        oi_usd = oi_day.fillna(float(oi_day.dropna().iloc[0])).clip(lower=0.0).to_numpy(dtype=np.float64)
                        sources_used.append(f"data/{oi_sub}")
                        break

    # Family 4: data/binance_bvol (or data/bvol)
    bvol_iv = np.full(n, 55.0, dtype=np.float64)
    for bv_sub in ("binance_bvol", "bvol"):
        bvp = _safe_child_path(data_dir, bv_sub, f"{sym_u}.parquet")
        if bvp is None or not bvp.is_file():
            bvp = _safe_child_path(data_dir, bv_sub, f"{ben_u}.parquet")
        if bvp is not None:
            bvdf = _read_parquet_pre_holdout(bvp, min(dev_end, VOL_DEV_END))
            if bvdf is not None and "iv" in bvdf.columns and len(bvdf) > 0:
                s_iv = bvdf["iv"].reindex(common_idx).ffill()
                if s_iv.notna().any():
                    bvol_iv = s_iv.fillna(float(s_iv.dropna().iloc[0])).clip(lower=1.0).to_numpy(dtype=np.float64)
                    sources_used.append(f"data/{bv_sub}")
                    break

    # Family 5: data/unlocks + data/notices/listings.parquet
    unlocked_supply = None
    for unl_coin in (sym_u, "ARB"):
        up = _safe_child_path(data_dir, "unlocks", f"{unl_coin}.parquet")
        if up is not None:
            udf = _read_parquet_pre_holdout(up, dev_end)
            if udf is not None and "unlocked" in udf.columns and len(udf) > 0:
                s_u = udf["unlocked"].reindex(common_idx).ffill().fillna(0.0).clip(lower=0.0)
                if float(s_u.max()) > 0.0:
                    unlocked_supply = s_u.to_numpy(dtype=np.float64)
                    sources_used.append("data/unlocks")
                    break

    listing_release_ts = None
    lp = _safe_child_path(data_dir, "notices", "listings.parquet")
    if lp is not None and lp.is_file() and not lp.is_symlink():
        ldf = pd.read_parquet(lp)
        if {"released", "coin"}.issubset(ldf.columns):
            rel_t = pd.to_datetime(ldf["released"], utc=False, errors="coerce")
            if getattr(rel_t.dt, "tz", None) is not None:
                rel_t = rel_t.dt.tz_convert("UTC").tz_localize(None)
            ldf = ldf.assign(_rel=rel_t).dropna(subset=["_rel"])
            ldf = ldf.loc[ldf["_rel"] <= dev_end]
            match = ldf.loc[ldf["coin"].astype(str).str.upper() == sym_u, "_rel"]
            if len(match) > 0:
                listing_release_ts = match.min()
            elif len(ldf) > 0:
                listing_release_ts = ldf["_rel"].min()
            sources_used.append("data/notices")

    # Family 6: data/etf (SPY_D1.csv) + data/xyz (BTC_1d.parquet)
    macro_close = None
    etfp = _safe_child_path(data_dir, "etf", "SPY_D1.csv")
    if etfp is not None and etfp.is_file() and not etfp.is_symlink():
        edf = pd.read_csv(etfp)
        if {"time", "close"}.issubset(edf.columns):
            t_col = pd.to_datetime(edf["time"], utc=False, errors="coerce")
            if getattr(t_col.dt, "tz", None) is not None:
                t_col = t_col.dt.tz_convert("UTC").tz_localize(None)
            edf = edf.assign(_t=t_col).dropna(subset=["_t"]).set_index("_t").sort_index()
            edf = edf.loc[edf.index <= dev_end]
            mc = edf["close"].reindex(common_idx, method="ffill")
            if mc.notna().any():
                macro_close = mc.fillna(float(mc.dropna().iloc[0])).clip(lower=1e-6).to_numpy(dtype=np.float64)
                sources_used.append("data/etf")

    xyzp = _safe_child_path(data_dir, "xyz", "BTC_1d.parquet")
    if xyzp is not None and xyzp.is_file():
        xdf = _read_parquet_pre_holdout(xyzp, min(dev_end, XYZ_DEV_END))
        if xdf is not None and len(xdf) > 0:
            sources_used.append("data/xyz")

    adv_qty = asset_df["volume"].to_numpy(dtype=np.float64) if "volume" in asset_df.columns else (
        asset_df["qvol"].to_numpy(dtype=np.float64) / np.maximum(asset_df["close"].to_numpy(dtype=np.float64), 1e-6)
    )

    return {
        "symbol": sym_u,
        "benchmark": ben_u,
        "dev_end": dev_end.strftime("%Y-%m-%d"),
        "sources_used": sorted(set(sources_used)),
        "inputs": {
            "timestamps": common_idx,
            "open_px": asset_df["open"].to_numpy(dtype=np.float64),
            "high_px": asset_df["high"].to_numpy(dtype=np.float64),
            "low_px": asset_df["low"].to_numpy(dtype=np.float64),
            "close_px": asset_df["close"].to_numpy(dtype=np.float64),
            "dollar_volume": np.maximum(asset_df["qvol"].to_numpy(dtype=np.float64), 0.0),
            "btc_close": btc_df["close"].to_numpy(dtype=np.float64),
            "returns_matrix": returns_matrix,
            "funding_rate": funding_rate,
            "alt_funding_rate": alt_funding_rate,
            "open_interest_usd": oi_usd,
            "bvol_iv": bvol_iv,
            "depth1": depth1,
            "depth5": depth5,
            "skew5": skew5,
            "taker_buy_qvol": taker_buy_qvol,
            "unlocked_supply": unlocked_supply,
            "adv_qty": np.maximum(adv_qty, 0.0),
            "listing_release_ts": listing_release_ts,
            "macro_close": macro_close,
            "funding_interval_hours": funding_interval,
            "alt_funding_interval_hours": alt_interval,
            "funding_cap_per_interval": funding_cap,
        },
    }


def _synthetic_fallback_inputs(n: int = 160, seed: int = 4107) -> Dict[str, Any]:
    """Deterministic offline fixture inputs used ONLY when local data/ lake is absent (labelled SYNTHETIC)."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2024-01-01", periods=n, freq="1D")
    r_btc = rng.normal(0.0005, 0.025, size=n)
    r_eth = 1.15 * r_btc + rng.normal(0.0002, 0.015, size=n)
    r_sol = 1.35 * r_btc + rng.normal(0.0001, 0.025, size=n)
    btc_close = 40000.0 * np.exp(np.cumsum(r_btc))
    close_px = 2500.0 * np.exp(np.cumsum(r_eth))
    open_px = np.concatenate(([close_px[0]], close_px[:-1]))
    span = np.abs(rng.normal(0.015, 0.008, size=n))
    high_px = np.maximum(open_px, close_px) * (1.0 + span)
    low_px = np.minimum(open_px, close_px) * np.maximum(1.0 - span, 0.5)
    dollar_volume = np.exp(rng.normal(math.log(5e8), 0.35, size=n))
    taker_buy_qvol = dollar_volume * np.clip(0.5 + 0.15 * np.sign(r_eth) + rng.normal(0.0, 0.04, size=n), 0.05, 0.95)
    return {
        "timestamps": idx,
        "open_px": open_px,
        "high_px": high_px,
        "low_px": low_px,
        "close_px": close_px,
        "dollar_volume": dollar_volume,
        "btc_close": btc_close,
        "returns_matrix": np.column_stack([r_btc, r_eth, r_sol]),
        "funding_rate": np.clip(rng.normal(0.00005, 0.00015, size=n), -0.004, 0.004),
        "alt_funding_rate": np.clip(rng.normal(0.00015, 0.0004, size=n), -0.005, 0.005),
        "open_interest_usd": np.exp(rng.normal(math.log(2e9), 0.15, size=n)),
        "bvol_iv": np.clip(55.0 + np.cumsum(rng.normal(0.0, 1.5, size=n)), 25.0, 140.0),
        "depth1": np.exp(rng.normal(math.log(2e7), 0.2, size=n)),
        "depth5": np.exp(rng.normal(math.log(9e7), 0.2, size=n)),
        "skew5": np.clip(rng.normal(0.0, 0.15, size=n), -0.9, 0.9),
        "taker_buy_qvol": taker_buy_qvol,
        "unlocked_supply": 1e9 + np.cumsum(np.maximum(rng.normal(1e6, 2e6, size=n), 0.0)),
        "adv_qty": dollar_volume / close_px,
        "listing_release_ts": pd.Timestamp("2023-09-01"),
        "macro_close": 480.0 * np.exp(np.cumsum(rng.normal(0.0003, 0.009, size=n))),
        "funding_interval_hours": 1.0,
        "alt_funding_interval_hours": 8.0,
        "funding_cap_per_interval": HL_HOURLY_FUNDING_CAP,
    }


def _call_unified_from_dict(inp: Mapping[str, Any]) -> pd.DataFrame:
    return build_unified_feature_matrix(**dict(inp))


def build_feature_store_snapshot(
    *,
    data_dir: Any = None,
    now_ms: Optional[int] = None,
    symbol: str = "ETH",
    benchmark: str = "BTC",
    _preloaded_bundle: Optional[Mapping[str, Any]] = None,
    _preloaded_feat_df: Optional[pd.DataFrame] = None,
) -> Dict[str, Any]:
    """Build exact-Decimal, viewer-safe, SHA-256 sealed snapshot of the 7-family causal feature store."""
    ts_ms = _normalize_now_ms(now_ms)
    resolved_dir = resolve_data_dir(data_dir)
    # Wave 41-F: an unresolvable (empty or missing) directory stays offline; ``""`` never triggers lake discovery.
    lake_catalog = catalog_local_data_lake(resolved_dir if resolved_dir is not None else "")
    bundle = dict(_preloaded_bundle) if _preloaded_bundle is not None else _load_real_dev_bundle(
        resolved_dir, symbol=symbol, benchmark=benchmark
    )

    if bundle is not None:
        origin = "REAL_DATA_PRE_HOLDOUT"
        inputs = bundle["inputs"]
        sources_used = bundle["sources_used"]
        sym_label = bundle["symbol"]
        ben_label = bundle["benchmark"]
    else:
        origin = "SYNTHETIC_FALLBACK"
        inputs = _synthetic_fallback_inputs()
        sources_used = []
        sym_label = symbol.upper()
        ben_label = benchmark.upper()

    feat_df = _preloaded_feat_df if _preloaded_feat_df is not None else _call_unified_from_dict(inputs)

    mutable = [
        k
        for k in (
            "close_px",
            "open_px",
            "high_px",
            "low_px",
            "dollar_volume",
            "btc_close",
            "returns_matrix",
            "funding_rate",
            "open_interest_usd",
            "bvol_iv",
        )
        if inputs.get(k) is not None
    ]
    positive = {"close_px", "open_px", "high_px", "low_px", "dollar_volume", "btc_close", "open_interest_usd", "bvol_iv"}
    proof = verify_feature_store_causality(
        _call_unified_from_dict,
        inputs,
        mutable_keys=mutable,
        positive_keys=positive,
        origin=origin,
    )

    latest_row = feat_df.iloc[-1]
    families_summary: Dict[str, Dict[str, Any]] = {}
    for fam_name, cols in FEATURE_FAMILIES.items():
        present_cols = [c for c in cols if c in feat_df.columns]
        latest_vals: Dict[str, Optional[Decimal]] = {}
        finite_ratios: List[float] = []
        for col in present_cols:
            s = feat_df[col].to_numpy(dtype=np.float64)
            finite_ratios.append(float(np.mean(np.isfinite(s))))
            latest_vals[col] = _fd(latest_row[col], places=6)
        cov_pct = (
            _fd(100.0 * float(np.mean(finite_ratios)), places=2) if finite_ratios else _ZERO.quantize(_QUANT2)
        )
        families_summary[fam_name] = {
            "feature_count": len(present_cols),
            "finite_coverage_pct": cov_pct,
            "latest_values": latest_vals,
        }

    latest_turb_z = float(latest_row["turbulence_zscore"]) if math.isfinite(float(latest_row["turbulence_zscore"])) else 0.0
    latest_ar_shift = (
        float(latest_row["absorption_ratio_shift"]) if math.isfinite(float(latest_row["absorption_ratio_shift"])) else 0.0
    )
    regime_label, _ = _regime_code_from_scores(latest_turb_z, latest_ar_shift)
    latest_sess_code = int(round(float(latest_row["utc_session_code"])))
    latest_sess_label = UTC_SESSION_BUCKETS[max(0, min(3, latest_sess_code))]

    doc: Dict[str, Any] = {
        "schema": SCHEMA,
        "wave": WAVE,
        "generated_at_ms": ts_ms,
        "generated_at_utc": _iso_utc(ts_ms),
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "data_origin": origin,
        "symbol": sym_label,
        "benchmark": ben_label,
        "dev_window_end": BINANCE_DEV_END.strftime("%Y-%m-%d"),
        "sealed_from": SEALED_FROM,
        "rows_computed": int(len(feat_df)),
        "total_features": int(feat_df.shape[1]),
        "family_count": len(FEATURE_FAMILIES),
        "latest_regime_state": regime_label,
        "latest_utc_session": latest_sess_label,
        "sources_loaded": sources_used,
        "families": families_summary,
        "data_lake_catalog": lake_catalog,
        "causality_proof": proof,
    }
    _assert_viewer_safe(doc)
    clean_doc = _to_json_clean(doc)
    clean_doc["snapshot_sha256"] = compute_snapshot_sha256(clean_doc)
    return clean_doc


def verify_feature_store_snapshot(doc: Mapping[str, Any]) -> bool:
    """Verify schema, zero-float wire cleanliness, and constant-time SHA-256 integrity."""
    if not isinstance(doc, Mapping) or doc.get("schema") != SCHEMA:
        return False
    expected = doc.get("snapshot_sha256")
    if not isinstance(expected, str) or len(expected) != 64:
        return False
    try:
        actual = compute_snapshot_sha256(doc)
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(actual, expected)
