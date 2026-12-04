"""APEX Wave 44-D (Pure Lane A): Real-Data Cross-Desk Coupled Alpha Discovery Lab (strictly pre-holdout).

Master Strategy section 8 / 14 ("creative couplings: when a sleeve fails alone, before giving up"). The standalone
engines (SP02 Kaufman ER trend, Wave 41-A purged triple-barrier meta-labeler, the online Mahalanobis turbulence /
absorption-ratio regime filter, data/depth liquidity skew, data/funding carry crowding, Ledoit-Wolf HRP) were each
tested alone. This lab asks one narrow question five times: does COMBINING two causal signals improve out-of-sample
risk-adjusted performance over the solo baseline? It reports the answer exactly, PASS or FAIL. Nothing here promotes
anything: ``promotion_claim`` is always ``"NONE"``; ``PAPER_SHADOW_ONLY = True``; no order path exists.

Math spec (fixed before the first run; nothing below was tuned on the dev-OOS window)
----------------------------------------------------------------------------------
Clock. Daily UTC bars labelled by open. A decision at the close of day D uses only data with label <= D and earns day
D+1's return and funding (GROUND_TRUTH section 2). The 1-bar-late stress earns D+2 instead. Funding settlements are
summed per UTC day with ``bucket = floor(ts - 1 s)``, i.e. the 00:00 settlement belongs to the day it CLOSES (a new
entrant does not collect the settlement at its entry instant; GROUND_TRUTH 2, hl_xyz.py:154-156). Days with fewer than
3 settlements are unknown. Snapshot series with an unstated publication time (data/depth every 5 days, data/metrics
open interest) are as-of FORWARD-FILLED then lagged one extra day, and are unknown when older than their staleness
limit. Unknown means "gate fails closed", never "gate passes".

Windows. Build/train ``<= 2023-12-31``; dev-OOS ``2024-01-01 .. 2024-12-31``; the Binance-record family holdout starts
``2025-01-01`` and is never read: every parquet read passes one choke point that refuses sealed path parts
(``m1_oos``, ``y2026``, ``mainnet``, ``testnet``, ``.git``) and cuts rows after ``2024-12-31 23:59:59`` before any
computation. Every sleeve is evaluated from a FLAT start at 2024-01-01 so solo and coupled pay the same entry costs.

Costs (Hyperliquid, GROUND_TRUTH 1.1): 4.5 bp taker + 2.0 bp slippage = 6.5 bp per side = 13 bp round trip, charged on
|change in weight|. No mid fills. Carry is two legs (perp + spot hedge) so it pays 2 x 6.5 bp per side. Stress runs:
2x cost, and one bar late. Directional perp sleeves also pay realized funding: the real Binance daily funding where the
lake has it, otherwise the venue baseline 0.01 percent per 8 h (0.0003 per day). Carry earns realized funding only.

Pre-registered couplings (CL01..CL05; solo baseline vs coupled)
  SP02 trend: Kaufman efficiency ratio ER_H = |c_t - c_(t-H)| / sum_(H bars)|dc| at H in {10, 20, 40}; score
    s = mean_H sign(c_t - c_(t-H)) * ER_H; side = sign(s) when |s| >= 0.15; the 12 most liquid names (trailing 30-day
    mean dollar volume, >= 120 prior bars); inverse EWMA-vol (span 30) weights each divided by the sum over the whole
    universe so gross <= 1.
  CL01 trend x turbulence: weights x {CALM 1, ELEVATED 1, TURBULENT 0.5, CRISIS 0} from the Wave 41-A shrunk
    Mahalanobis turbulence + absorption-ratio regime of 9 majors.
  CL02 trend x purged meta-labeler: Wave 41-A triple-barrier labels (pt 2 sigma, sl 1 sigma, 10 bars, 13 bp), purged
    K-fold calibration, AFML uniqueness weights, fitted ONCE on build-window entry events whose label horizon ends
    before the window (embargo 2 bars), frozen, applied to every dev-OOS entry event; bet = clip(2 P(win) - 1, 0, 1).
  CL03 carry x cap/crowding: short-perp / long-spot on the 5 highest trailing-7-day funding names (>= 0.0003 per day),
    weekly rebalance, solo vs gated by (a) hourly-equivalent funding below 5 percent of the HL 0.50 percent per hour
    cap and (b) open-interest / dollar-volume ratio below 1.5 x its own trailing 60-day median.
  CL04 cross-sectional momentum x depth skew: long top / short bottom 20 percent by 20-day return (skip 1) of the 60
    most liquid names, 5-day rebalance, 0.5 gross per side; coupled keeps only names with a known depth snapshot, depth5
    above the bottom tercile of the day, longs with skew5 >= 0.05 and shorts with skew5 <= 0.30.
  CL05 coupled HRP book: Ledoit-Wolf HRP (Wave 41-A) over CL01..CL04 using only dev-OOS returns observed so far
    (equal weight for 40 days, then trailing <= 60 days, weekly, weights in [0.05, 0.60]) vs the equal-weight book of
    the three solo baselines. Reallocation is charged at 6.5 bp per side on the sleeve gross exposure.

Pass bar (every item, per coupling, dev-OOS only): net annualised Sharpe >= 0.75; >= 30 trades (entries); coupled
Sharpe strictly above the solo baseline; Sharpe > 0 at 2x cost and > 0 one bar late (GROUND_TRUTH 5); and a Sharpe above
all 30 seeded random-side draws (empirical p <= 0.05). Even a full pass is a CANDIDATE for a pre-registered holdout
look, never a promotion. DSR is reported against ``apex.trials.REGISTRY_TRIALS`` (read only) and again with the 5
couplings added.

Causality proof. For every coupling, replacing every input row at or after a cut inside dev-OOS with independent random
data leaves the pre-cut decision weights, signals and returns bit-identical (``prefix_sha256``), and a deliberate leaky
variant of the same coupling must change them (negative control caught); a proof with no prefix activity is vacuous
and fails.

Wire. Exact ``Decimal`` strings only (no raw floats), viewer safe, SHA-256 sealed.
"""
from __future__ import annotations

import dataclasses
import hashlib
import hmac
import math
import os
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from statistics import NormalDist
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from apex import holdout_guard as HG
from apex.ensemble.frontier_meta_ensemble import compute_hrp_weights
from apex.features.frontier_feature_store import (
    _assert_viewer_safe,
    _digest_array,
    _fd,
    _iso_utc,
    _main_checkout_of,
    _normalize_now_ms,
    _repo_root,
    _to_json_clean,
    compute_snapshot_sha256,
    extract_regime_state_features,
)
from apex.ml.causal_meta_labeler import CausalMetaLabeler, triple_barrier_labels
from apex.trials import REGISTRY_TRIALS

# ---------------------------------------------------------------------------
# Constitutional flags & identity
# ---------------------------------------------------------------------------
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.coupled_alpha_discovery_lab.v1"
WAVE: str = "44-D"
PROMOTION_CLAIM: str = "NONE"

ORIGIN_REAL: str = "REAL_DATA_PRE_HOLDOUT"
ORIGIN_SYNTHETIC: str = "SYNTHETIC_FALLBACK"

# ---------------------------------------------------------------------------
# Windows & sealed paths
# ---------------------------------------------------------------------------
BUILD_END: pd.Timestamp = pd.Timestamp("2023-12-31")
OOS_START: pd.Timestamp = pd.Timestamp("2024-01-01")
DEV_END: pd.Timestamp = pd.Timestamp("2024-12-31 23:59:59")
HOLDOUT_FROM: str = "2025-01-01"
FORBIDDEN_PATH_PARTS: frozenset = frozenset({"m1_oos", "y2026", "mainnet", "testnet", ".git"})
# Every read is also checked against the sealed DATE windows (apex/holdout_guard.py). The development cut above sits before each
# window, so the check never fires on the registered design; a cut moved into a window raises instead of reading it.
HOLDOUT_GUARD_PURPOSE: str = "coupled_alpha_discovery_lab"

# ---------------------------------------------------------------------------
# Costs (Hyperliquid) & pass bar
# ---------------------------------------------------------------------------
TAKER_FEE_BP: float = 4.5
MAKER_FEE_BP: float = 1.5
SLIPPAGE_BP: float = 2.0
COST_SIDE_BP: float = TAKER_FEE_BP + SLIPPAGE_BP          # 6.5 bp per side
ROUND_TRIP_TAKER_BP: float = 2.0 * COST_SIDE_BP           # 13 bp
COST_STRESS_MULT: float = 2.0
BASELINE_FUNDING_DAILY: float = 0.0003                    # HL baseline 0.01 percent per 8 h

SHARPE_MIN: float = 0.75
MIN_TRADES: int = 30
CONTROL_DRAWS: int = 30
CONTROL_P_MAX: float = 0.05
ANN_DAYS: float = 365.0
CONTROL_SEED: int = 440_004
PROOF_SEED: int = 440_404

# ---------------------------------------------------------------------------
# Pre-registered parameters (module constants; never fitted)
# ---------------------------------------------------------------------------
ELIG_MIN_HISTORY: int = 120
ER_HORIZONS: Tuple[int, ...] = (10, 20, 40)
TREND_ENTRY_THR: float = 0.15
TREND_TOP_N: int = 12
VOL_SPAN: int = 30
REGIME_MAJORS: Tuple[str, ...] = ("BTC", "ETH", "BNB", "SOL", "XRP", "ADA", "DOGE", "LINK", "LTC")
REGIME_SCALE: Tuple[float, ...] = (1.0, 1.0, 0.5, 0.0)   # CALM, ELEVATED, TURBULENT, CRISIS

TB_PT: float = 2.0
TB_SL: float = 1.0
TB_HOLD: int = 10
TB_COST_BP: float = ROUND_TRIP_TAKER_BP
META_EMBARGO: int = 2
META_MIN_TRAIN_EVENTS: int = 40

CARRY_LOOKBACK: int = 7
CARRY_MIN_OBS: int = 5
CARRY_MIN_DAILY: float = 0.0003
CARRY_TOP_K: int = 5
CARRY_REBAL: int = 7
HL_FUNDING_CAP_HOURLY: float = 0.005
CAP_PROX_FRAC: float = 0.05
CROWD_WINDOW: int = 60
CROWD_MIN_OBS: int = 40
CROWD_RATIO: float = 1.5
OI_MAX_AGE_DAYS: int = 3

XS_TOP_N: int = 60
XS_LOOKBACK: int = 20
XS_SKIP: int = 1
XS_QUANTILE: float = 0.20
XS_REBAL: int = 5
XS_MIN_NAMES: int = 5
DEPTH_RANK_MIN: float = 1.0 / 3.0
SKEW_LONG_MIN: float = 0.05
SKEW_SHORT_MAX: float = 0.30
DEPTH_MAX_AGE_DAYS: int = 10
EXTRA_LAG_DAYS: int = 1

HRP_WARMUP: int = 40
HRP_WINDOW: int = 60
HRP_REBAL: int = 7
HRP_MIN_W: Decimal = Decimal("0.050000")
HRP_MAX_W: Decimal = Decimal("0.600000")

MIN_COINS: int = 6
MIN_BUILD_ROWS: int = 200
MIN_OOS_ROWS: int = 60

COUPLING_IDS: Tuple[str, ...] = (
    "CL01_TREND_X_REGIME_TURBULENCE",
    "CL02_TREND_X_PURGED_META_LABELER",
    "CL03_CARRY_X_CROWDING_AND_CAP_GUARD",
    "CL04_TREND_X_DEPTH_LIQUIDITY_SKEW",
    "CL05_COUPLED_HRP_COMBINED_BOOK",
)
COUPLING_TITLES: Dict[str, str] = {
    COUPLING_IDS[0]: "SP02 Kaufman ER trend gated by shrunk Mahalanobis turbulence and absorption ratio",
    COUPLING_IDS[1]: "SP02 trend filtered by the frozen purged triple-barrier meta-labeler (bet = clip(2p-1, 0, 1))",
    COUPLING_IDS[2]: "Cross-sectional funding carry gated by HL cap proximity and OI/volume crowding",
    COUPLING_IDS[3]: "Cross-sectional momentum gated by depth, depth-rank and book-skew regime",
    COUPLING_IDS[4]: "Ledoit-Wolf HRP book over CL01..CL04 vs the equal-weight book of the solo baselines",
}
SOLO_NAMES: Dict[str, str] = {
    COUPLING_IDS[0]: "SP02_TREND_SOLO",
    COUPLING_IDS[1]: "SP02_TREND_SOLO",
    COUPLING_IDS[2]: "FUNDING_CARRY_SOLO",
    COUPLING_IDS[3]: "XS_MOMENTUM_SOLO",
    COUPLING_IDS[4]: "EQUAL_WEIGHT_SOLO_BOOK",
}

SYNTHETIC_COINS: Tuple[str, ...] = (
    "BTC", "ETH", "BNB", "SOL", "XRP", "ADA", "DOGE", "LINK", "LTC", "AVAX",
    "DOT", "UNI", "ATOM", "NEAR", "APT", "OP", "INJ", "TRX", "AAVE", "FIL",
)


class CoupledLabInputError(ValueError):
    """Fail-closed: sealed path, non-finite, empty, malformed or non-causal input."""


# ---------------------------------------------------------------------------
# Panel container & validation
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Panel:
    """Daily cross-asset panel, shape (T, N). NaN means "not observed"; Inf is never allowed."""

    origin: str
    dates: pd.DatetimeIndex
    coins: Tuple[str, ...]
    close: np.ndarray
    high: np.ndarray
    low: np.ndarray
    qvol: np.ndarray
    funding: np.ndarray       # realized daily funding (sum of settlements), NaN unknown
    oi_usd: np.ndarray        # as-of, extra-lagged, staleness-limited
    depth1: np.ndarray
    depth5: np.ndarray
    skew5: np.ndarray
    oos_start: int
    sources: Tuple[str, ...]
    load_report: Mapping[str, int]


_PANEL_FLOAT_FIELDS = ("close", "high", "low", "qvol", "funding", "oi_usd", "depth1", "depth5", "skew5")


def validate_panel(panel: Panel) -> None:
    """Fail closed on empty, mis-shaped, infinite, non-positive-price or non-daily panels."""
    if not isinstance(panel, Panel):
        raise CoupledLabInputError("panel must be a Panel")
    c = np.asarray(panel.close)
    if c.ndim != 2 or c.shape[0] == 0 or c.shape[1] == 0:
        raise CoupledLabInputError("panel is empty (close must be a non-empty 2D array)")
    t_len, n = c.shape
    if len(panel.coins) != n or len(set(panel.coins)) != n or len(panel.dates) != t_len:
        raise CoupledLabInputError("panel coins/dates do not match the array shape")
    for name in _PANEL_FLOAT_FIELDS:
        a = np.asarray(getattr(panel, name))
        if a.shape != (t_len, n):
            raise CoupledLabInputError(f"panel.{name}: shape mismatch")
        if np.any(np.isinf(a)):
            raise CoupledLabInputError(f"panel.{name}: contains Inf (fail closed)")
    for name in ("close", "high", "low"):
        a = np.asarray(getattr(panel, name))
        if np.any(a[np.isfinite(a)] <= 0.0):
            raise CoupledLabInputError(f"panel.{name}: non-positive price (fail closed)")
    q = np.asarray(panel.qvol)
    if np.any(q[np.isfinite(q)] < 0.0):
        raise CoupledLabInputError("panel.qvol: negative volume (fail closed)")
    if not np.any(np.isfinite(c)):
        raise CoupledLabInputError("panel.close has no finite value (empty input)")
    if int(np.sum(np.any(np.isfinite(c), axis=0))) < MIN_COINS:
        raise CoupledLabInputError(f"panel needs at least {MIN_COINS} coins with data")
    if t_len > 1:
        steps = np.diff(panel.dates.values.astype("datetime64[D]").astype(np.int64))
        if not np.all(steps == 1):
            raise CoupledLabInputError("panel dates must be consecutive daily bars")
    if not (MIN_BUILD_ROWS <= int(panel.oos_start) <= t_len - MIN_OOS_ROWS):
        raise CoupledLabInputError("panel needs a build window and a dev-OOS window of usable length")
    if pd.Timestamp(panel.dates[-1]) > DEV_END:
        raise CoupledLabInputError("panel extends past the dev window end (holdout rows refused)")


# ---------------------------------------------------------------------------
# Data discovery & the single read choke point
# ---------------------------------------------------------------------------
def _assert_allowed_path(path: Path) -> None:
    hit = {part.lower() for part in path.parts} & FORBIDDEN_PATH_PARTS
    if hit:
        raise CoupledLabInputError(f"Refused sealed/forbidden path component: {sorted(hit)}")


def resolve_lab_data_dir(data_dir: Any = None, *, offline_only: bool = False) -> Optional[Path]:
    """Worktree-safe local data/ discovery. An explicit missing directory means offline; it never falls back."""
    if offline_only:
        return None
    if data_dir is not None:
        if isinstance(data_dir, str) and not data_dir.strip():
            return None
        p = Path(data_dir)
        _assert_allowed_path(p)
        try:
            return p if p.is_dir() and not p.is_symlink() else None
        except OSError:
            return None
    candidates: List[Path] = []
    env_val = os.environ.get("APEX_DATA_DIR")
    if env_val and env_val.strip():
        p_env = Path(env_val.strip())
        _assert_allowed_path(p_env)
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


class _LoadCounter:
    """Per-load audit counters (kept off the wire so a poisoned lake yields an identical snapshot)."""

    def __init__(self) -> None:
        self.files_read = 0
        self.rows_read = 0
        self.rows_discarded_after_cutoff = 0
        self.non_positive_price_dropped = 0


def _read_pre_holdout(
    base: Path,
    rel: Sequence[str],
    counter: _LoadCounter,
    *,
    columns: Optional[Sequence[str]] = None,
    purpose: str = HOLDOUT_GUARD_PURPOSE,
) -> Optional[pd.DataFrame]:
    """The ONLY parquet read in this module: refuses sealed parts, drops every row after 2024-12-31 23:59:59, then checks what is left
    against the sealed date windows under ``purpose`` (the reading module)."""
    for seg in rel:
        for part in str(seg).replace("\\", "/").split("/"):
            if part.lower() in FORBIDDEN_PATH_PARTS or part == "..":
                raise CoupledLabInputError(f"Refused sealed/forbidden sub-path: {seg}")
    path = base.joinpath(*rel)
    _assert_allowed_path(path)
    try:
        if not path.is_file() or path.is_symlink():
            return None
    except OSError:
        return None
    df = pd.read_parquet(path, columns=list(columns) if columns is not None else None)
    if not isinstance(df.index, pd.DatetimeIndex):
        return None
    if df.index.tz is not None:
        df.index = df.index.tz_convert("UTC").tz_localize(None)
    counter.files_read += 1
    counter.rows_read += int(len(df))
    df = df.sort_index()
    keep = df.index <= DEV_END
    counter.rows_discarded_after_cutoff += int((~keep).sum())
    df = df.loc[keep]
    df = df.loc[~df.index.duplicated(keep="last")]
    if len(df) and df.index.max() > DEV_END:  # pragma: no cover - defensive
        raise CoupledLabInputError("holdout row survived the read choke point")
    return HG.guard_read(df, purpose, path, root=base)


def _asof_lagged(raw: np.ndarray, *, limit: int) -> np.ndarray:
    """Forward-fill an observation matrix up to ``limit`` days, then lag it ``EXTRA_LAG_DAYS`` (publication safety)."""
    df = pd.DataFrame(raw).ffill(limit=limit).shift(EXTRA_LAG_DAYS)
    return df.to_numpy(dtype=np.float64)


def _fail_if_inf(arr: np.ndarray, what: str) -> None:
    if np.any(np.isinf(arr)):
        raise CoupledLabInputError(f"{what}: contains Inf (fail closed)")


def _daily_funding(base: Path, coin: str, counter: _LoadCounter) -> Optional[pd.Series]:
    frames: List[pd.Series] = []
    for rel in (
        ("funding_early", f"{coin}.parquet"),
        ("funding", f"binance_{coin}USDT_2022.parquet"),
        ("funding", f"binance_{coin}USDT.parquet"),
    ):
        df = _read_pre_holdout(base, rel, counter, columns=("rate",))
        if df is not None and len(df) and "rate" in df.columns:
            frames.append(df["rate"].astype(np.float64))
    if not frames:
        return None
    s = pd.concat(frames)
    _fail_if_inf(s.to_numpy(), f"funding {coin}")
    s = s.dropna()
    minute = s.index.round("min")
    s = pd.Series(s.to_numpy(), index=minute)
    s = s.loc[~s.index.duplicated(keep="first")].sort_index()
    bucket = (s.index - pd.Timedelta(seconds=1)).floor("D")
    grouped = s.groupby(bucket)
    total = grouped.sum()
    count = grouped.count()
    total = total.where(count >= 3)
    return total


def load_real_panel(base: Optional[Path]) -> Optional[Panel]:
    """Assemble the real pre-holdout daily panel from the local lake; None when the lake lacks the needed domains."""
    if base is None:
        return None
    uni = base / "universe_ohlcv"
    try:
        if not uni.is_dir() or uni.is_symlink():
            return None
        files = sorted(e.name for e in os.scandir(uni) if e.is_file() and e.name.endswith("USDT.parquet"))
    except OSError:
        return None
    counter = _LoadCounter()
    series: Dict[str, pd.DataFrame] = {}
    for fn in files:
        coin = fn[: -len("USDT.parquet")]
        if not coin:
            continue
        df = _read_pre_holdout(base, ("universe_ohlcv", fn), counter, columns=("close", "high", "low", "qvol"))
        if df is None or len(df) < ELIG_MIN_HISTORY + 1 or not {"close", "high", "low", "qvol"} <= set(df.columns):
            continue
        for col in ("close", "high", "low", "qvol"):
            _fail_if_inf(df[col].to_numpy(dtype=np.float64), f"universe_ohlcv {coin}.{col}")
        series[coin] = df
    if len(series) < MIN_COINS:
        return None

    coins = tuple(sorted(series))
    start = min(df.index[0] for df in series.values()).normalize()
    end = min(max(df.index[-1] for df in series.values()), DEV_END).normalize()
    dates = pd.date_range(start, end, freq="D")
    t_len, n = len(dates), len(coins)
    oos_start = int(dates.searchsorted(OOS_START))
    if oos_start < MIN_BUILD_ROWS or t_len - oos_start < MIN_OOS_ROWS:
        return None

    def _blank() -> np.ndarray:
        return np.full((t_len, n), np.nan, dtype=np.float64)

    close, high, low, qvol = _blank(), _blank(), _blank(), _blank()
    for j, coin in enumerate(coins):
        frame = series[coin].reindex(dates)
        for arr, col in ((close, "close"), (high, "high"), (low, "low"), (qvol, "qvol")):
            arr[:, j] = frame[col].to_numpy(dtype=np.float64)
    for arr in (close, high, low):
        bad = np.isfinite(arr) & (arr <= 0.0)
        counter.non_positive_price_dropped += int(bad.sum())
        arr[bad] = np.nan
    qvol[np.isfinite(qvol) & (qvol < 0.0)] = np.nan

    funding, oi_raw = _blank(), _blank()
    d1_raw, d5_raw, sk_raw = _blank(), _blank(), _blank()
    sources = ["universe_ohlcv"]
    n_fund = n_oi = n_depth = 0
    for j, coin in enumerate(coins):
        f_daily = _daily_funding(base, coin, counter)
        if f_daily is not None:
            funding[:, j] = f_daily.reindex(dates).to_numpy(dtype=np.float64)
            n_fund += int(np.any(np.isfinite(funding[:, j])))
        mdf = _read_pre_holdout(base, ("metrics", f"{coin}USDT_1h.parquet"), counter, columns=("oi_usd",))
        if mdf is not None and len(mdf) and "oi_usd" in mdf.columns:
            oi = mdf["oi_usd"].astype(np.float64).dropna()
            _fail_if_inf(oi.to_numpy(), f"metrics {coin}")
            oi = oi.loc[oi > 0.0]
            if len(oi):
                last = oi.groupby(oi.index.floor("D")).last()
                oi_raw[:, j] = last.reindex(dates).to_numpy(dtype=np.float64)
                n_oi += 1
        ddf = _read_pre_holdout(base, ("depth", f"{coin}USDT.parquet"), counter, columns=("depth1", "depth5", "skew5"))
        if ddf is not None and len(ddf) and {"depth1", "depth5", "skew5"} <= set(ddf.columns):
            for col in ("depth1", "depth5", "skew5"):
                _fail_if_inf(ddf[col].to_numpy(dtype=np.float64), f"depth {coin}.{col}")
            snap = ddf.groupby(ddf.index.floor("D")).last().reindex(dates)
            d1 = snap["depth1"].to_numpy(dtype=np.float64)
            d5 = snap["depth5"].to_numpy(dtype=np.float64)
            ok = np.isfinite(d1) & np.isfinite(d5) & (d1 > 0.0) & (d5 > 0.0) & np.isfinite(snap["skew5"].to_numpy(dtype=np.float64))
            d1_raw[ok, j] = d1[ok]
            d5_raw[ok, j] = d5[ok]
            sk_raw[ok, j] = snap["skew5"].to_numpy(dtype=np.float64)[ok]
            n_depth += int(ok.any())
    if n_fund:
        sources.append("funding")
    if n_oi:
        sources.append("metrics")
    if n_depth:
        sources.append("depth")

    panel = Panel(
        origin=ORIGIN_REAL,
        dates=dates,
        coins=coins,
        close=close,
        high=high,
        low=low,
        qvol=qvol,
        funding=funding,
        oi_usd=_asof_lagged(oi_raw, limit=OI_MAX_AGE_DAYS),
        depth1=_asof_lagged(d1_raw, limit=DEPTH_MAX_AGE_DAYS),
        depth5=_asof_lagged(d5_raw, limit=DEPTH_MAX_AGE_DAYS),
        skew5=_asof_lagged(sk_raw, limit=DEPTH_MAX_AGE_DAYS),
        oos_start=oos_start,
        sources=tuple(sources),
        load_report={
            "files_read": counter.files_read,
            "rows_read": counter.rows_read,
            "rows_discarded_after_cutoff": counter.rows_discarded_after_cutoff,
            "non_positive_price_dropped": counter.non_positive_price_dropped,
            "coins_with_funding": n_fund,
            "coins_with_oi": n_oi,
            "coins_with_depth": n_depth,
        },
    )
    validate_panel(panel)
    return panel


def synthetic_panel(seed: int = 4404) -> Panel:
    """Deterministic offline fixture (regime-switching factor model). Plumbing only; never real evidence."""
    rng = np.random.default_rng(seed)
    dates = pd.date_range("2023-01-01", "2024-12-31", freq="D")
    t_len = len(dates)
    coins = SYNTHETIC_COINS
    n = len(coins)
    state = np.zeros(t_len, dtype=np.int64)
    for t in range(1, t_len):
        state[t] = state[t - 1] if rng.random() < 0.97 else 1 - state[t - 1]
    vol = np.where(state == 0, 0.018, 0.045)
    common = np.zeros(t_len)
    for t in range(1, t_len):
        common[t] = 0.10 * common[t - 1] + rng.normal(0.0004, 1.0) * vol[t]
    beta = rng.uniform(0.8, 1.4, size=n)
    drift = np.zeros((t_len, n))
    for t in range(1, t_len):
        drift[t] = 0.96 * drift[t - 1] + rng.normal(0.0, 0.0012, size=n)
    ret = beta[None, :] * common[:, None] + drift + rng.normal(0.0, 0.016, size=(t_len, n))
    close = 100.0 * np.exp(np.cumsum(ret, axis=0))
    spread_up = np.abs(rng.normal(0.010, 0.006, size=(t_len, n)))
    spread_dn = np.abs(rng.normal(0.010, 0.006, size=(t_len, n)))
    high = close * (1.0 + spread_up)
    low = close * np.maximum(1.0 - spread_dn, 0.5)
    size = np.exp(rng.normal(math.log(1.5e8), 0.8, size=n))
    qvol = size[None, :] * np.exp(rng.normal(0.0, 0.3, size=(t_len, n)))
    lag_ret = np.vstack([np.zeros((1, n)), ret[:-1]])
    funding = np.clip(BASELINE_FUNDING_DAILY + 0.05 * lag_ret + rng.normal(0.0, 0.0002, size=(t_len, n)), -0.003, 0.004)
    oi_raw = qvol * 6.0 * np.exp(np.cumsum(rng.normal(0.0, 0.03, size=(t_len, n)), axis=0) * 0.2)
    d1_raw = np.full((t_len, n), np.nan)
    d5_raw = np.full((t_len, n), np.nan)
    sk_raw = np.full((t_len, n), np.nan)
    snaps = np.arange(0, t_len, 5)
    d1_raw[snaps] = qvol[snaps] * 0.01 * np.exp(rng.normal(0.0, 0.3, size=(snaps.size, n)))
    d5_raw[snaps] = d1_raw[snaps] * 3.5
    sk_raw[snaps] = rng.normal(0.16, 0.10, size=(snaps.size, n))
    panel = Panel(
        origin=ORIGIN_SYNTHETIC,
        dates=dates,
        coins=coins,
        close=close,
        high=high,
        low=low,
        qvol=qvol,
        funding=funding,
        oi_usd=_asof_lagged(oi_raw, limit=OI_MAX_AGE_DAYS),
        depth1=_asof_lagged(d1_raw, limit=DEPTH_MAX_AGE_DAYS),
        depth5=_asof_lagged(d5_raw, limit=DEPTH_MAX_AGE_DAYS),
        skew5=_asof_lagged(sk_raw, limit=DEPTH_MAX_AGE_DAYS),
        oos_start=int(dates.searchsorted(OOS_START)),
        sources=("synthetic_fixture",),
        load_report={
            "files_read": 0, "rows_read": 0, "rows_discarded_after_cutoff": 0, "non_positive_price_dropped": 0,
            "coins_with_funding": n, "coins_with_oi": n, "coins_with_depth": n,
        },
    )
    validate_panel(panel)
    return panel


# ---------------------------------------------------------------------------
# Causal feature primitives
# ---------------------------------------------------------------------------
def _rolling_nanmean(x: np.ndarray, window: int, min_count: int) -> np.ndarray:
    """Trailing mean over ``window`` rows including the current one; NaN below ``min_count`` finite values."""
    t_len, n = x.shape
    out = np.full((t_len, n), np.nan, dtype=np.float64)
    if t_len < window:
        return out
    fin = np.isfinite(x)
    cs = np.vstack([np.zeros((1, n)), np.cumsum(np.where(fin, x, 0.0), axis=0)])
    cm = np.vstack([np.zeros((1, n)), np.cumsum(fin.astype(np.float64), axis=0)])
    s = cs[window:] - cs[:-window]
    m = cm[window:] - cm[:-window]
    out[window - 1:] = np.where(m >= min_count, s / np.maximum(m, 1.0), np.nan)
    return out


def _ewma_vol(ret: np.ndarray, span: int, min_obs: int) -> np.ndarray:
    t_len, n = ret.shape
    lam = 1.0 - 2.0 / (span + 1.0)
    m2 = np.zeros(n)
    cnt = np.zeros(n, dtype=np.int64)
    out = np.full((t_len, n), np.nan, dtype=np.float64)
    for t in range(t_len):
        r = ret[t]
        ok = np.isfinite(r)
        first = ok & (cnt == 0)
        upd = ok & (cnt > 0)
        sq = np.where(ok, r * r, 0.0)
        m2 = np.where(first, sq, m2)
        m2 = np.where(upd, lam * m2 + (1.0 - lam) * sq, m2)
        cnt = cnt + ok
        out[t] = np.where(cnt >= min_obs, np.sqrt(m2), np.nan)
    return out


def _shift_rows(x: np.ndarray, k: int) -> np.ndarray:
    out = np.full_like(x, np.nan, dtype=np.float64)
    if k < x.shape[0]:
        out[k:] = x[: x.shape[0] - k]
    return out


class Derived:
    """Every causal quantity the couplings use, computed once per panel. Row t uses only rows <= t."""

    def __init__(self, panel: Panel) -> None:
        self.p = panel
        c = panel.close
        t_len, n = c.shape
        self.fin = np.isfinite(c)
        self.n_hist = np.cumsum(self.fin, axis=0)
        ret = np.full((t_len, n), np.nan, dtype=np.float64)
        with np.errstate(divide="ignore", invalid="ignore"):
            ret[1:] = c[1:] / c[:-1] - 1.0
        ret[~np.isfinite(ret)] = np.nan
        self.ret_raw = ret
        self.ret0 = np.nan_to_num(ret, nan=0.0)
        self.adv30 = _rolling_nanmean(panel.qvol, 30, 20)
        self.vol = _ewma_vol(ret, VOL_SPAN, 20)
        self.rv10 = pd.DataFrame(ret).rolling(10, min_periods=8).std().to_numpy(dtype=np.float64)

        dfc = pd.DataFrame(c)
        absd = dfc.diff().abs()
        self.er: Dict[int, np.ndarray] = {}
        comps: List[np.ndarray] = []
        for h in ER_HORIZONS:
            path = absd.rolling(h, min_periods=h).sum().to_numpy(dtype=np.float64)
            net = (dfc - dfc.shift(h)).to_numpy(dtype=np.float64)
            known = np.isfinite(path) & np.isfinite(net)
            er = np.where(known, np.where(path > 0.0, np.abs(net) / np.where(path > 0.0, path, 1.0), 0.0), np.nan)
            self.er[h] = er
            comps.append(np.sign(net) * er)
        self.trend_score = np.mean(np.stack(comps), axis=0)

        reg_cols = self._regime_columns()
        logret = np.zeros((t_len, len(reg_cols)), dtype=np.float64)
        with np.errstate(divide="ignore", invalid="ignore"):
            lr = np.log(c[1:, reg_cols] / c[:-1, reg_cols])
        logret[1:] = np.where(np.isfinite(lr), lr, 0.0)
        feats = extract_regime_state_features(logret)
        self.turb_z = feats["turbulence_zscore"]
        self.ar_shift = feats["absorption_ratio_shift"]
        self.reg_code = np.nan_to_num(feats["regime_state_code"], nan=0.0).astype(np.int64)
        self.reg_scale = np.array(REGIME_SCALE, dtype=np.float64)[np.clip(self.reg_code, 0, 3)]
        self.regime_coin_count = len(reg_cols)

        self.fund_acct = np.where(np.isfinite(panel.funding), panel.funding, BASELINE_FUNDING_DAILY)
        self.fund_carry = np.nan_to_num(panel.funding, nan=0.0)
        self.f7 = _rolling_nanmean(panel.funding, CARRY_LOOKBACK, CARRY_MIN_OBS)
        self._top_cache: Dict[int, np.ndarray] = {}
        self._carry_cache: Optional[Dict[str, np.ndarray]] = None

    def _regime_columns(self) -> List[int]:
        idx = {c: j for j, c in enumerate(self.p.coins)}
        # Membership is decided from the first ELIG_MIN_HISTORY rows only (listing structure), never the suffix.
        row = min(ELIG_MIN_HISTORY, self.p.close.shape[0] - 1)
        head = np.isfinite(self.p.close[: row + 1])
        cols = [idx[c] for c in REGIME_MAJORS if c in idx and bool(head[:, idx[c]].all())]
        if len(cols) >= 3:
            return cols
        alive = [j for j in range(self.p.close.shape[1]) if bool(head[:, j].all())]
        if len(alive) < 3:
            raise CoupledLabInputError("panel has fewer than 3 coins for the regime filter")
        return alive[:6]

    def top_mask(self, n_top: int) -> np.ndarray:
        """Causal liquidity universe: top-N by trailing 30-day mean dollar volume among names with >= 120 prior bars."""
        if n_top in self._top_cache:
            return self._top_cache[n_top]
        ok = self.fin & (self.n_hist >= ELIG_MIN_HISTORY) & np.isfinite(self.adv30)
        score = np.where(ok, self.adv30, -np.inf)
        n = score.shape[1]
        k = min(n_top, n)
        idx = np.argpartition(-score, kth=k - 1, axis=1)[:, :k]
        mask = np.zeros_like(ok)
        np.put_along_axis(mask, idx, True, axis=1)
        mask &= ok
        self._top_cache[n_top] = mask
        return mask


# ---------------------------------------------------------------------------
# Sleeve construction (decision weights; row t = decided at the close of day t)
# ---------------------------------------------------------------------------
def _trend_book(d: Derived) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    univ = d.top_mask(TREND_TOP_N)
    okv = univ & np.isfinite(d.vol) & (d.vol > 1e-6)
    inv = np.where(okv, 1.0 / np.where(okv, d.vol, 1.0), 0.0)
    slots = inv.sum(axis=1, keepdims=True)
    unit = np.where(slots > 0.0, inv / np.where(slots > 0.0, slots, 1.0), 0.0)
    sc = d.trend_score
    side = np.where(okv & np.isfinite(sc) & (np.abs(sc) >= TREND_ENTRY_THR), np.sign(sc), 0.0)
    return side, unit, okv


def build_trend_solo(d: Derived) -> np.ndarray:
    side, unit, _ = _trend_book(d)
    return side * unit


def build_cl01_trend_regime(d: Derived) -> np.ndarray:
    return build_trend_solo(d) * d.reg_scale[:, None]


def _meta_event_features(d: Derived, rows: np.ndarray, cols: np.ndarray, side: np.ndarray) -> np.ndarray:
    c = d.p.close
    vol = np.maximum(d.vol[rows, cols], 1e-4)
    f7 = d.f7
    r5 = np.where(rows >= 5, c[rows, cols] / c[np.maximum(rows - 5, 0), cols] - 1.0, 0.0)
    mom5 = np.clip(side * r5 / vol, -8.0, 8.0)
    vratio = np.clip(d.rv10[rows, cols] / vol, 0.0, 5.0)
    fund_p = np.clip(side * (np.where(np.isfinite(f7[rows, cols]), f7[rows, cols], BASELINE_FUNDING_DAILY) - BASELINE_FUNDING_DAILY) * 1e3, -20.0, 20.0)
    feats = np.column_stack([
        d.er[ER_HORIZONS[0]][rows, cols],
        d.er[ER_HORIZONS[1]][rows, cols],
        d.er[ER_HORIZONS[2]][rows, cols],
        np.abs(d.trend_score[rows, cols]),
        mom5,
        vratio,
        np.clip(np.nan_to_num(d.turb_z[rows], nan=0.0), -3.0, 6.0),
        fund_p,
    ])
    return np.nan_to_num(feats, nan=0.0, posinf=0.0, neginf=0.0)


def _filled_slice(a: np.ndarray, col: int, end: int) -> np.ndarray:
    s = pd.Series(a[:end, col]).ffill().bfill()
    return s.to_numpy(dtype=np.float64)


def build_cl02_meta_trend(d: Derived, *, leaky: bool = False) -> Tuple[np.ndarray, np.ndarray, Dict[str, Any]]:
    """SP02 trend sized by the frozen build-window meta-labeler. Returns (W, p_win trace, info)."""
    p = d.p
    t_len, n = p.close.shape
    oos = p.oos_start
    side, unit, okv = _trend_book(d)
    prev = np.vstack([np.zeros((1, n)), side[:-1]])
    event = (side != 0.0) & (side != prev) & okv
    train_last = (t_len - 1 - TB_HOLD) if leaky else (oos - 1 - META_EMBARGO - TB_HOLD)
    train_end = t_len if leaky else oos
    rows_all, cols_all = np.nonzero(event)
    tr_sel = rows_all <= train_last
    tr_rows, tr_cols = rows_all[tr_sel], cols_all[tr_sel]

    x_parts: List[np.ndarray] = []
    y_parts: List[np.ndarray] = []
    w_parts: List[np.ndarray] = []
    t0_parts: List[np.ndarray] = []
    t1_parts: List[np.ndarray] = []
    for j in np.unique(tr_cols):
        ev_rows = tr_rows[tr_cols == j]
        if ev_rows.size == 0:
            continue
        c_s = _filled_slice(p.close, int(j), train_end)
        h_s = np.maximum(np.where(np.isfinite(_filled_slice(p.high, int(j), train_end)), _filled_slice(p.high, int(j), train_end), c_s), c_s)
        l_s = np.minimum(np.where(np.isfinite(_filled_slice(p.low, int(j), train_end)), _filled_slice(p.low, int(j), train_end), c_s), c_s)
        tb = triple_barrier_labels(
            c_s, ev_rows, side[ev_rows, j].astype(np.int64), np.maximum(d.vol[:train_end, j], 1e-6),
            high_px=h_s, low_px=l_s, pt_mult=TB_PT, sl_mult=TB_SL, max_holding_bars=TB_HOLD, cost_bps=TB_COST_BP,
        )
        x_parts.append(_meta_event_features(d, ev_rows, np.full(ev_rows.size, j), side[ev_rows, j]))
        y_parts.append(tb.labels.astype(np.float64))
        w_parts.append(tb.uniqueness)
        t0_parts.append(tb.t0.astype(np.float64))
        t1_parts.append(tb.t1.astype(np.float64))

    info: Dict[str, Any] = {
        "n_train_events": 0, "n_pred_events": 0, "train_base_rate": 0.0, "mean_bet": 0.0, "trained": False,
        "oos_p_win_mean": 0.0, "oos_p_win_max": 0.0, "oos_share_p_win_ge_half": 0.0,
    }
    w_out = np.zeros((t_len, n), dtype=np.float64)
    trace = np.full((t_len, n), np.nan, dtype=np.float64)
    if not x_parts:
        return w_out, trace, info
    x_tr = np.vstack(x_parts)
    y_tr = np.concatenate(y_parts)
    info["n_train_events"] = int(y_tr.size)
    info["train_base_rate"] = float(np.mean(y_tr))
    if y_tr.size < META_MIN_TRAIN_EVENTS or np.unique(y_tr).size < 2:
        return w_out, trace, info
    model = CausalMetaLabeler(model_type="blend", calibration="platt", n_stumps=15).fit(
        x_tr, y_tr,
        sample_weight=np.concatenate(w_parts),
        t0=np.concatenate(t0_parts),
        t1=np.concatenate(t1_parts),
        embargo_bars=META_EMBARGO,
    )
    info["trained"] = True

    decision_rows = np.arange(t_len) >= (oos - 1)
    restart = np.zeros_like(event)
    restart[oos - 1] = side[oos - 1] != 0.0
    pred_mask = (event | restart) & decision_rows[:, None] & okv
    pr_rows, pr_cols = np.nonzero(pred_mask)
    if pr_rows.size == 0:
        return w_out, trace, info
    x_pr = _meta_event_features(d, pr_rows, pr_cols, side[pr_rows, pr_cols])
    p_win = model.predict_proba(x_pr)
    bets = np.clip(2.0 * p_win - 1.0, 0.0, 1.0)
    trace[pr_rows, pr_cols] = p_win
    bet_grid = np.full((t_len, n), np.nan, dtype=np.float64)
    bet_grid[pr_rows, pr_cols] = bets
    cur = np.zeros(n)
    for t in range(oos - 1, t_len):
        cur = np.where(side[t] == 0.0, 0.0, cur)
        cur = np.where(np.isfinite(bet_grid[t]), bet_grid[t], cur)
        w_out[t] = side[t] * cur * unit[t]
    info["n_pred_events"] = int(pr_rows.size)
    info["mean_bet"] = float(np.mean(bets))
    info["oos_p_win_mean"] = float(np.mean(p_win))
    info["oos_p_win_max"] = float(np.max(p_win))
    info["oos_share_p_win_ge_half"] = float(np.mean(p_win >= 0.5))
    return w_out, trace, info


def _carry_inputs(d: Derived) -> Dict[str, np.ndarray]:
    if d._carry_cache is not None:
        return d._carry_cache
    p = d.p
    f7 = d.f7
    fmax3 = pd.DataFrame(p.funding).rolling(3, min_periods=2).max().to_numpy(dtype=np.float64)
    ratio = p.oi_usd / np.where(np.isfinite(d.adv30) & (d.adv30 > 0.0), d.adv30, np.nan)
    ratio_med = pd.DataFrame(ratio).rolling(CROWD_WINDOW, min_periods=CROWD_MIN_OBS).median().to_numpy(dtype=np.float64)
    with np.errstate(divide="ignore", invalid="ignore"):
        rel = ratio / ratio_med
    d._carry_cache = {"f7": f7, "fmax3": fmax3, "rel": rel}
    return d._carry_cache


def build_carry(d: Derived, *, gated: bool) -> Tuple[np.ndarray, Dict[str, Any]]:
    """Short-perp / long-spot carry. Positive weights = notional carried (earns realized funding)."""
    p = d.p
    t_len, n = p.close.shape
    oos = p.oos_start
    ci = _carry_inputs(d)
    f7, fmax3, rel = ci["f7"], ci["fmax3"], ci["rel"]
    base_ok = d.fin & (d.n_hist >= ELIG_MIN_HISTORY) & np.isfinite(f7) & (f7 >= CARRY_MIN_DAILY) & np.isfinite(p.oi_usd) & np.isfinite(d.adv30)
    cap_ok = np.isfinite(fmax3) & ((fmax3 / 24.0) < CAP_PROX_FRAC * HL_FUNDING_CAP_HOURLY)
    crowd_ok = np.isfinite(rel) & (rel < CROWD_RATIO)
    w = np.zeros((t_len, n), dtype=np.float64)
    cand_total = 0
    removed_total = 0
    removed_cap = 0
    removed_crowd = 0
    rebal_seen = 0
    for t in range(1, t_len):
        if t % CARRY_REBAL == 0:
            cand = base_ok[t]
            keep = cand.copy()
            if gated:
                keep &= cap_ok[t] & crowd_ok[t]
            if t >= oos - 1:
                rebal_seen += 1
                cand_total += int(cand.sum())
                removed_total += int(cand.sum() - keep.sum())
                removed_cap += int((cand & ~cap_ok[t]).sum()) if gated else 0
                removed_crowd += int((cand & ~crowd_ok[t]).sum()) if gated else 0
            idx = np.flatnonzero(keep)
            if idx.size:
                order = idx[np.argsort(-f7[t, idx], kind="stable")][:CARRY_TOP_K]
                w[t, order] = 1.0 / CARRY_TOP_K
        else:
            w[t] = np.where(d.fin[t], w[t - 1], 0.0)
    info = {
        "rebalances_in_scope": rebal_seen,
        "candidates": cand_total,
        "removed_by_gates": removed_total,
        "removed_by_cap_proximity": removed_cap,
        "removed_by_crowding": removed_crowd,
        "gate_binding_rate": (removed_total / cand_total) if cand_total else 0.0,
    }
    return w, info


def build_xs_momentum(d: Derived, *, depth_gated: bool) -> Tuple[np.ndarray, Dict[str, Any]]:
    p = d.p
    t_len, n = p.close.shape
    oos = p.oos_start
    c = p.close
    c_s = _shift_rows(c, XS_SKIP)
    c_l = _shift_rows(c, XS_SKIP + XS_LOOKBACK)
    with np.errstate(divide="ignore", invalid="ignore"):
        mom = c_s / c_l - 1.0
    mom[~np.isfinite(mom)] = np.nan
    univ = d.top_mask(XS_TOP_N) & np.isfinite(mom)
    d5, sk = p.depth5, p.skew5
    known = np.isfinite(d5) & np.isfinite(sk) & np.isfinite(p.depth1)
    w = np.zeros((t_len, n), dtype=np.float64)
    seen = 0
    names_before = 0
    names_after = 0
    for t in range(1, t_len):
        if t % XS_REBAL != 0:
            w[t] = np.where(d.fin[t], w[t - 1], 0.0)
            continue
        u = univ[t].copy()
        long_ok = u.copy()
        short_ok = u.copy()
        before = int(u.sum())
        if depth_gated:
            u &= known[t]
            idx = np.flatnonzero(u)
            if idx.size >= XS_MIN_NAMES:
                order = np.argsort(d5[t, idx], kind="stable")
                rank = np.empty(idx.size)
                rank[order] = np.arange(idx.size)
                pct = rank / max(idx.size - 1, 1)
                deep = np.zeros(n, dtype=bool)
                deep[idx[pct >= DEPTH_RANK_MIN]] = True
                u &= deep
            else:
                u[:] = False
            long_ok = u & (sk[t] >= SKEW_LONG_MIN)
            short_ok = u & (sk[t] <= SKEW_SHORT_MAX)
        if t >= oos - 1:
            seen += 1
            names_before += before
            names_after += int(u.sum())
        if int(u.sum()) < XS_MIN_NAMES:
            continue
        n_side = max(1, int(round(XS_QUANTILE * int(u.sum()))))
        li = np.flatnonzero(long_ok)
        si = np.flatnonzero(short_ok)
        if li.size:
            top = li[np.argsort(-mom[t, li], kind="stable")][:n_side]
            w[t, top] = 0.5 / n_side
        if si.size:
            bot = si[np.argsort(mom[t, si], kind="stable")][:n_side]
            w[t, bot] = np.where(w[t, bot] > 0.0, 0.0, -0.5 / n_side)
    info = {
        "rebalances_in_scope": seen,
        "universe_names_before_gate": names_before,
        "universe_names_after_gate": names_after,
        "gate_binding_rate": (1.0 - names_after / names_before) if names_before else 0.0,
    }
    return w, info


# ---------------------------------------------------------------------------
# Execution accounting
# ---------------------------------------------------------------------------
def sleeve_run(W: np.ndarray, d: Derived, kind: str, *, delay: int = 0, cost_mult: float = 1.0) -> Dict[str, Any]:
    """Net daily returns for decision weights ``W``. Starts flat at dev-OOS; row t earns with W[t-1-delay]."""
    if kind not in ("perp", "carry"):
        raise CoupledLabInputError(f"unknown sleeve kind {kind}")
    t_len, n = W.shape
    oos = d.p.oos_start
    n_oos = t_len - oos
    cols = np.flatnonzero(np.any(W != 0.0, axis=0))
    legs = 2.0 if kind == "carry" else 1.0
    if cols.size == 0:
        z = np.zeros(n_oos)
        return {"net": z, "gross": z.copy(), "trades": 0, "turnover": 0.0, "held": np.zeros((n_oos, 0)), "cols": cols}
    k = 1 + int(delay)
    wc = W[:, cols]
    held = np.zeros_like(wc)
    held[k:] = wc[:-k]
    held[:oos] = 0.0
    prev = np.zeros_like(held)
    prev[1:] = held[:-1]
    turn = np.abs(held - prev).sum(axis=1)
    cost = COST_SIDE_BP * 1e-4 * cost_mult * legs
    if kind == "carry":
        pnl = (held * d.fund_carry[:, cols]).sum(axis=1)
    else:
        pnl = (held * d.ret0[:, cols]).sum(axis=1) - (held * d.fund_acct[:, cols]).sum(axis=1)
    net = (pnl - cost * turn)[oos:]
    sg = np.sign(held)
    psg = np.zeros_like(sg)
    psg[1:] = sg[:-1]
    trades = int(np.sum(((sg != 0.0) & (sg != psg))[oos:]))
    gross = np.abs(held).sum(axis=1)[oos:] * legs
    return {"net": net, "gross": gross, "trades": trades, "turnover": float(np.mean(turn[oos:])), "held": held[oos:], "cols": cols}


def random_side(W: np.ndarray, seed: int) -> np.ndarray:
    """Control: keep every position's size and timing, flip each contiguous same-sign run with probability 1/2."""
    rng = np.random.default_rng(seed)
    out = W.copy()
    sg = np.sign(W)
    prev = np.vstack([np.zeros((1, W.shape[1])), sg[:-1]])
    starts = (sg != 0.0) & (sg != prev)
    seg_id = np.cumsum(starts, axis=0)
    for j in np.flatnonzero(starts.any(axis=0)):
        n_seg = int(seg_id[:, j].max())
        flips = rng.random(n_seg + 1) < 0.5
        factor = np.where(flips[seg_id[:, j]], -1.0, 1.0)
        out[:, j] = W[:, j] * factor
    return out


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------
def _require_finite_returns(r: np.ndarray) -> np.ndarray:
    a = np.asarray(r, dtype=np.float64)
    if a.ndim != 1 or a.size == 0:
        raise CoupledLabInputError("returns must be a non-empty 1D array")
    if not np.all(np.isfinite(a)):
        raise CoupledLabInputError("returns contain NaN or Inf (fail closed)")
    return a


def sharpe_of(r: np.ndarray) -> Optional[float]:
    a = _require_finite_returns(r)
    if a.size < 4:
        return None
    sd = float(np.std(a, ddof=1))
    if sd <= 1e-12:
        return None
    return float(np.mean(a) / sd * math.sqrt(ANN_DAYS))


def _max_drawdown(r: np.ndarray) -> float:
    eq = np.cumprod(1.0 + np.clip(r, -0.999999, None))
    peak = np.maximum.accumulate(np.concatenate(([1.0], eq)))[1:]
    return float(np.max(1.0 - eq / peak)) if eq.size else 0.0


def deflated_sharpe(r: np.ndarray, n_trials: int) -> Optional[float]:
    """Bailey & Lopez de Prado deflated Sharpe probability on per-period returns."""
    a = _require_finite_returns(r)
    n = a.size
    if n < 15:
        return None
    sd = float(np.std(a, ddof=1))
    if sd <= 1e-12:
        return None
    sr = float(np.mean(a) / sd)
    cen = a - np.mean(a)
    m2 = float(np.mean(cen ** 2))
    skew = float(np.mean(cen ** 3) / (m2 ** 1.5)) if m2 > 1e-18 else 0.0
    kurt = float(np.mean(cen ** 4) / (m2 ** 2)) if m2 > 1e-18 else 3.0
    nd = NormalDist()
    gamma = 0.5772156649
    trials = max(2, int(n_trials))
    z_max = (1.0 - gamma) * nd.inv_cdf(1.0 - 1.0 / trials) + gamma * nd.inv_cdf(1.0 - 1.0 / (trials * math.e))
    sr0 = z_max / math.sqrt(n - 1.0)
    denom = 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr
    if denom <= 1e-12:
        return None
    return float(nd.cdf((sr - sr0) * math.sqrt(n - 1.0) / math.sqrt(denom)))


def compute_metrics(run: Mapping[str, Any]) -> Dict[str, Any]:
    r = _require_finite_returns(run["net"])
    gross = np.asarray(run["gross"], dtype=np.float64)
    sd = float(np.std(r, ddof=1)) if r.size > 1 else 0.0
    return {
        "n_days": int(r.size),
        "total_return": float(np.prod(1.0 + np.clip(r, -0.999999, None)) - 1.0),
        "sharpe": sharpe_of(r),
        "ann_vol": sd * math.sqrt(ANN_DAYS),
        "max_drawdown": _max_drawdown(r),
        "trades": int(run["trades"]),
        "mean_gross": float(np.mean(gross)) if gross.size else 0.0,
        "turnover_per_day": float(run["turnover"]),
    }


def _sh(x: Optional[float]) -> float:
    return -math.inf if x is None else float(x)


# ---------------------------------------------------------------------------
# CL05: causal HRP book of the coupled sleeves
# ---------------------------------------------------------------------------
def causal_hrp_allocation(returns: np.ndarray, names: Sequence[str]) -> np.ndarray:
    """Row j = sleeve weights applied on dev-OOS day j, computed from rows < j only."""
    r = np.asarray(returns, dtype=np.float64)
    if r.ndim != 2 or not np.all(np.isfinite(r)):
        raise CoupledLabInputError("sleeve returns must be a finite 2D array")
    n_days, k = r.shape
    alloc = np.full((n_days, k), 1.0 / k, dtype=np.float64)
    cur = np.full(k, 1.0 / k)
    for j in range(HRP_WARMUP, n_days):
        if (j - HRP_WARMUP) % HRP_REBAL == 0:
            lo = max(0, j - HRP_WINDOW)
            res = compute_hrp_weights(r[lo:j], names, min_weight=HRP_MIN_W, max_weight=HRP_MAX_W)
            cur = np.array([float(res.weights[nm]) for nm in names], dtype=np.float64)
        alloc[j] = cur
    return alloc


def book_run(
    runs: Sequence[Mapping[str, Any]],
    names: Sequence[str],
    *,
    delay: int = 0,
    cost_mult: float = 1.0,
    alloc_override: Optional[np.ndarray] = None,
) -> Dict[str, Any]:
    """HRP-allocated book over sleeve runs (each already net of its own costs)."""
    r = np.column_stack([np.asarray(x["net"], dtype=np.float64) for x in runs])
    g = np.column_stack([np.asarray(x["gross"], dtype=np.float64) for x in runs])
    alloc = causal_hrp_allocation(r, names) if alloc_override is None else np.asarray(alloc_override, dtype=np.float64)
    eff = alloc.copy()
    if delay > 0:
        eff[delay:] = alloc[:-delay]
        eff[:delay] = alloc[0]
    prev = np.vstack([eff[0:1], eff[:-1]])
    realloc = COST_SIDE_BP * 1e-4 * cost_mult * (np.abs(eff - prev) * g).sum(axis=1)
    net = (eff * r).sum(axis=1) - realloc
    gross = (eff * g).sum(axis=1)
    return {
        "net": net,
        "gross": gross,
        "trades": int(sum(int(x["trades"]) for x in runs)),
        "turnover": float(np.mean([x["turnover"] for x in runs])),
        "alloc": eff,
    }


def equal_weight_book(runs: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    r = np.column_stack([np.asarray(x["net"], dtype=np.float64) for x in runs])
    g = np.column_stack([np.asarray(x["gross"], dtype=np.float64) for x in runs])
    k = r.shape[1]
    return {
        "net": r.mean(axis=1),
        "gross": g.mean(axis=1),
        "trades": int(sum(int(x["trades"]) for x in runs)),
        "turnover": float(np.mean([x["turnover"] for x in runs])),
    }


# ---------------------------------------------------------------------------
# Evaluation of the five couplings
# ---------------------------------------------------------------------------
@dataclass
class SleeveBundle:
    """All sleeve decision weights for one panel (honest or leaky)."""

    weights: Dict[str, np.ndarray]
    kinds: Dict[str, str]
    meta_trace: np.ndarray
    meta_info: Dict[str, Any]
    gate_info: Dict[str, Dict[str, Any]]


def build_sleeves(d: Derived, *, leaky: bool = False, reuse: Optional[SleeveBundle] = None) -> SleeveBundle:
    """Build every solo and coupled decision-weight matrix.

    ``leaky`` injects one deliberate look-ahead per coupling (the negative controls). ``reuse`` (an honest bundle built
    on the same Derived) supplies the unchanged matrices so a leaky build only recomputes what its leak touches.
    """
    if reuse is not None:
        weights = dict(reuse.weights)
        meta_trace, meta_info, gate_info = reuse.meta_trace, dict(reuse.meta_info), dict(reuse.gate_info)
    else:
        solo_trend = build_trend_solo(d)
        cl02, meta_trace, meta_info = build_cl02_meta_trend(d, leaky=False)
        carry_solo, carry_solo_info = build_carry(d, gated=False)
        cl03, cl03_info = build_carry(d, gated=True)
        xs_solo, xs_solo_info = build_xs_momentum(d, depth_gated=False)
        cl04, cl04_info = build_xs_momentum(d, depth_gated=True)
        weights = {
            "SOLO_TREND": solo_trend,
            COUPLING_IDS[0]: build_cl01_trend_regime(d),
            COUPLING_IDS[1]: cl02,
            "SOLO_CARRY": carry_solo,
            COUPLING_IDS[2]: cl03,
            "SOLO_XS": xs_solo,
            COUPLING_IDS[3]: cl04,
        }
        gate_info = {
            COUPLING_IDS[0]: {"gate_binding_rate": _regime_binding_rate(d)},
            COUPLING_IDS[1]: {"gate_binding_rate": _meta_binding_rate(cl02, solo_trend, d.p.oos_start)},
            COUPLING_IDS[2]: cl03_info,
            COUPLING_IDS[3]: cl04_info,
            "SOLO_CARRY": carry_solo_info,
            "SOLO_XS": xs_solo_info,
        }
    kinds = {k: "carry" if k in ("SOLO_CARRY", COUPLING_IDS[2]) else "perp" for k in weights}
    if leaky:
        cl02_leaky, meta_trace, meta_info = build_cl02_meta_trend(d, leaky=True)
        weights[COUPLING_IDS[1]] = cl02_leaky
        # Deliberate leak (generic): scale each weight matrix by the strategy's own FULL-SAMPLE volatility.
        for key in (COUPLING_IDS[0], COUPLING_IDS[2], COUPLING_IDS[3]):
            run = sleeve_run(weights[key], d, kinds[key])
            sd = float(np.std(run["net"], ddof=1)) if run["net"].size > 1 else 0.0
            weights[key] = weights[key] * (0.01 / max(sd, 1e-9))
    return SleeveBundle(weights=weights, kinds=kinds, meta_trace=meta_trace, meta_info=meta_info, gate_info=gate_info)


def _regime_binding_rate(d: Derived) -> float:
    oos = d.p.oos_start
    return float(np.mean(d.reg_scale[oos - 1:] < 1.0))


def _meta_binding_rate(w_meta: np.ndarray, w_solo: np.ndarray, oos: int) -> float:
    solo_active = np.abs(w_solo[oos - 1:]) > 0.0
    if not solo_active.any():
        return 0.0
    cut = solo_active & (np.abs(w_meta[oos - 1:]) < 0.5 * np.abs(w_solo[oos - 1:]))
    return float(cut.sum() / solo_active.sum())


def _runs_for(bundle: SleeveBundle, d: Derived, *, delay: int = 0, cost_mult: float = 1.0) -> Dict[str, Dict[str, Any]]:
    return {k: sleeve_run(w, d, bundle.kinds[k], delay=delay, cost_mult=cost_mult) for k, w in bundle.weights.items()}


def _book_names() -> List[str]:
    return ["CL01", "CL02", "CL03", "CL04"]


def _coupled_runs_list(runs: Mapping[str, Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    return [runs[cid] for cid in COUPLING_IDS[:4]]


def _solo_runs_list(runs: Mapping[str, Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    return [runs["SOLO_TREND"], runs["SOLO_CARRY"], runs["SOLO_XS"]]


def _solo_key(cid: str) -> str:
    return {COUPLING_IDS[0]: "SOLO_TREND", COUPLING_IDS[1]: "SOLO_TREND", COUPLING_IDS[2]: "SOLO_CARRY", COUPLING_IDS[3]: "SOLO_XS"}[cid]


def evaluate_all(d: Derived, bundle: Optional[SleeveBundle] = None) -> Dict[str, Any]:
    """Evaluate CL01..CL05 on dev-OOS with stress and controls. Internal floats; converted at the wire boundary."""
    if bundle is None:
        bundle = build_sleeves(d)
    base = _runs_for(bundle, d)
    late = _runs_for(bundle, d, delay=1)
    dbl = _runs_for(bundle, d, cost_mult=COST_STRESS_MULT)
    out: Dict[str, Any] = {}
    for ci, cid in enumerate(COUPLING_IDS[:4]):
        solo = base[_solo_key(cid)]
        coup = base[cid]
        draws: List[float] = []
        for k in range(CONTROL_DRAWS):
            ctl = sleeve_run(random_side(bundle.weights[cid], CONTROL_SEED + 1000 * ci + k), d, bundle.kinds[cid])
            draws.append(_sh(sharpe_of(ctl["net"])))
        out[cid] = _assemble_result(
            cid, solo, coup, dbl[cid], late[cid], draws, bundle.gate_info.get(cid, {}),
            extra={
                "kind": bundle.kinds[cid],
                **({"meta_labeler": dict(bundle.meta_info)} if cid == COUPLING_IDS[1] else {}),
                **({"basis_risk_modeled": False} if bundle.kinds[cid] == "carry" else {}),
            },
        )
    # CL05: the HRP book of the four coupled sleeves vs the equal-weight book of the three solo baselines
    names = _book_names()
    coupled_book = book_run(_coupled_runs_list(base), names)
    solo_book = equal_weight_book(_solo_runs_list(base))
    dbl_book = book_run(_coupled_runs_list(dbl), names, cost_mult=COST_STRESS_MULT)
    late_book = book_run(_coupled_runs_list(late), names, delay=1)
    draws5: List[float] = []
    for k in range(CONTROL_DRAWS):
        ctl_runs = [
            sleeve_run(random_side(bundle.weights[cid], CONTROL_SEED + 5000 + 100 * ci + k), d, bundle.kinds[cid])
            for ci, cid in enumerate(COUPLING_IDS[:4])
        ]
        draws5.append(_sh(sharpe_of(book_run(ctl_runs, names)["net"])))
    alloc = coupled_book["alloc"]
    tilt = float(np.mean(0.5 * np.abs(alloc - 1.0 / alloc.shape[1]).sum(axis=1)))
    comp_trades = {nm: int(base[cid]["trades"]) for nm, cid in zip(names, COUPLING_IDS[:4])}
    dead = [nm for nm in names if comp_trades[nm] == 0]
    dead_alloc = float(sum(np.mean(alloc[:, names.index(nm)]) for nm in dead))
    out[COUPLING_IDS[4]] = _assemble_result(
        COUPLING_IDS[4], solo_book, coupled_book, dbl_book, late_book, draws5,
        {"gate_binding_rate": tilt},
        extra={
            "kind": "book",
            "mean_allocation": {nm: float(np.mean(alloc[:, i])) for i, nm in enumerate(names)},
            "component_sharpes": {nm: sharpe_of(base[cid]["net"]) for nm, cid in zip(names, COUPLING_IDS[:4])},
            "component_trades": comp_trades,
            "dead_sleeves": dead,
            "dead_allocation": dead_alloc,
            "basis_risk_modeled": False,
        },
    )
    out["_solo_sleeves"] = {k: compute_metrics(base[k]) for k in ("SOLO_TREND", "SOLO_CARRY", "SOLO_XS")}
    return out


def _assemble_result(
    cid: str,
    solo: Mapping[str, Any],
    coup: Mapping[str, Any],
    dbl: Mapping[str, Any],
    late: Mapping[str, Any],
    draws: Sequence[float],
    gate: Mapping[str, Any],
    *,
    extra: Mapping[str, Any],
) -> Dict[str, Any]:
    ms, mc = compute_metrics(solo), compute_metrics(coup)
    m2, ml = compute_metrics(dbl), compute_metrics(late)
    sh_c = _sh(mc["sharpe"])
    draw_arr = np.asarray([x if math.isfinite(x) else -10.0 for x in draws], dtype=np.float64)
    exceed = int(np.sum(draw_arr >= sh_c)) if math.isfinite(sh_c) else len(draws)
    p_value = (1.0 + exceed) / (1.0 + len(draws))
    r = np.asarray(coup["net"], dtype=np.float64)
    bind = float(gate.get("gate_binding_rate", 0.0))
    checks = {
        "sharpe_ge_0_75": bool(math.isfinite(sh_c) and sh_c >= SHARPE_MIN),
        "trades_ge_30": bool(mc["trades"] >= MIN_TRADES),
        "beats_solo_baseline": bool(math.isfinite(sh_c) and ms["sharpe"] is not None and sh_c > float(ms["sharpe"])),
        "positive_at_2x_cost": bool(_sh(m2["sharpe"]) > 0.0),
        "positive_one_bar_late": bool(_sh(ml["sharpe"]) > 0.0),
        "beats_random_side_control": bool(p_value <= CONTROL_P_MAX),
    }
    failed = [k for k, v in checks.items() if not v]
    return {
        "id": cid,
        "solo_name": SOLO_NAMES[cid],
        "solo": ms,
        "coupled": mc,
        "stress_cost_2x": m2,
        "stress_one_bar_late": ml,
        "control": {
            "draws": len(draws),
            "mean_sharpe": float(np.mean(draw_arr)),
            "max_sharpe": float(np.max(draw_arr)),
            "p_value": p_value,
            "mean_le_zero": bool(float(np.mean(draw_arr)) <= 0.0),
        },
        "dsr_registry": deflated_sharpe(r, int(REGISTRY_TRIALS)),
        "dsr_registry_plus_lab": deflated_sharpe(r, int(REGISTRY_TRIALS) + len(COUPLING_IDS)),
        "gate_binding_rate": bind,
        "gate_inert": bool(bind <= 0.0),
        "gate_detail": {k: v for k, v in gate.items() if k != "gate_binding_rate"},
        "pass_bar": checks,
        "failed_checks": failed,
        "pass_bar_cleared": bool(not failed),
        "extra": dict(extra),
    }


# ---------------------------------------------------------------------------
# Causality proof: prefix_sha256 under suffix replacement + deliberate leaky negative controls
# ---------------------------------------------------------------------------
def mutate_panel_suffix(panel: Panel, cut: int, seed: int) -> Panel:
    """Replace every observed value at rows >= cut with independent random data (NaN structure preserved)."""
    if not (0 < cut < panel.close.shape[0] - 1):
        raise CoupledLabInputError("cut must lie strictly inside the panel")
    rng = np.random.default_rng(seed)
    t_len, n = panel.close.shape
    m = t_len - cut
    anchor = np.where(np.isfinite(panel.close[cut - 1]), panel.close[cut - 1], 100.0)
    path = anchor[None, :] * np.exp(np.cumsum(rng.normal(0.0, 0.035, size=(m, n)), axis=0))
    close = panel.close.copy()
    close[cut:] = np.where(np.isfinite(panel.close[cut:]), path, np.nan)
    high = panel.high.copy()
    low = panel.low.copy()
    high[cut:] = np.where(np.isfinite(panel.high[cut:]), close[cut:] * (1.0 + np.abs(rng.normal(0.01, 0.01, size=(m, n)))), np.nan)
    low[cut:] = np.where(np.isfinite(panel.low[cut:]), close[cut:] * np.maximum(1.0 - np.abs(rng.normal(0.01, 0.01, size=(m, n))), 0.3), np.nan)

    def _scale(a: np.ndarray, sigma: float) -> np.ndarray:
        out = a.copy()
        out[cut:] = np.where(np.isfinite(a[cut:]), a[cut:] * np.exp(rng.normal(0.0, sigma, size=(m, n))), np.nan)
        return out

    funding = panel.funding.copy()
    funding[cut:] = np.where(np.isfinite(panel.funding[cut:]), rng.normal(0.0005, 0.002, size=(m, n)), np.nan)
    skew = panel.skew5.copy()
    skew[cut:] = np.where(np.isfinite(panel.skew5[cut:]), rng.uniform(-0.3, 0.6, size=(m, n)), np.nan)
    return dataclasses.replace(
        panel,
        close=close,
        high=high,
        low=low,
        qvol=_scale(panel.qvol, 0.8),
        funding=funding,
        oi_usd=_scale(panel.oi_usd, 0.5),
        depth1=_scale(panel.depth1, 0.8),
        depth5=_scale(panel.depth5, 0.8),
        skew5=skew,
    )


def _artifacts(d: Derived, bundle: SleeveBundle, *, leaky_book_from: Optional[SleeveBundle] = None) -> Dict[str, Dict[str, Any]]:
    """Per coupling: decision weights/allocations, net-return trace, optional signal trace and the run (entry counts).

    ``leaky_book_from`` (an honest bundle) makes CL05 apply a FULL-SAMPLE hindsight HRP to those honest sleeves.
    """
    oos = d.p.oos_start
    t_len = d.p.close.shape[0]
    runs = _runs_for(bundle, d)
    arts: Dict[str, Dict[str, Any]] = {}
    for cid in COUPLING_IDS[:4]:
        net = np.zeros(t_len)
        net[oos:] = runs[cid]["net"]
        arts[cid] = {"w": bundle.weights[cid], "net": net, "aux": bundle.meta_trace if cid == COUPLING_IDS[1] else None, "run": runs[cid]}
    names = _book_names()
    if leaky_book_from is not None:
        comp = _coupled_runs_list(_runs_for(leaky_book_from, d))
        r_mat = np.column_stack([x["net"] for x in comp])
        full = compute_hrp_weights(r_mat, names, min_weight=HRP_MIN_W, max_weight=HRP_MAX_W)
        w_full = np.array([float(full.weights[nm]) for nm in names], dtype=np.float64)
        book = book_run(comp, names, alloc_override=np.tile(w_full, (r_mat.shape[0], 1)))
    else:
        comp = _coupled_runs_list(runs)
        book = book_run(comp, names)
    alloc_full = np.zeros((t_len, 4))
    alloc_full[oos:] = book["alloc"]
    net5 = np.zeros(t_len)
    net5[oos:] = book["net"]
    arts[COUPLING_IDS[4]] = {"w": alloc_full, "net": net5, "aux": None, "run": book, "component_runs": comp}
    return arts


def _prefix_digest(art: Mapping[str, Any], cut: int) -> str:
    h = hashlib.sha256()
    h.update(_digest_array(np.asarray(art["w"])[:cut]).encode("ascii"))
    h.update(_digest_array(np.asarray(art["net"])[:cut]).encode("ascii"))
    aux = art.get("aux")
    if aux is not None:
        h.update(_digest_array(np.asarray(aux)[:cut]).encode("ascii"))
    return h.hexdigest()


def _prefix_activity(art: Mapping[str, Any], cut: int, oos: int) -> Tuple[int, int]:
    """(active decision rows, entries) inside the dev-OOS prefix [oos-1, cut)."""
    w = np.asarray(art["w"])[oos - 1:cut]
    active = int(np.sum(np.any(w != 0.0, axis=1)))
    aux = art.get("aux")
    if aux is not None:
        events = int(np.sum(np.isfinite(np.asarray(aux)[oos - 1:cut])))
        return max(active, events), events
    if "component_runs" in art:
        entries = 0
        for x in art["component_runs"]:
            held = np.asarray(x["held"])[: max(cut - oos, 0)]
            sg = np.sign(held)
            psg = np.vstack([np.zeros((1, sg.shape[1])), sg[:-1]]) if sg.shape[0] else sg
            entries += int(np.sum((sg != 0.0) & (sg != psg)))
        return active, entries
    held = np.asarray(art["run"]["held"])[: max(cut - oos, 0)]
    sg = np.sign(held)
    psg = np.vstack([np.zeros((1, sg.shape[1])), sg[:-1]]) if sg.shape[0] else sg
    return active, int(np.sum((sg != 0.0) & (sg != psg)))


_NEGATIVE_CONTROL_KIND: Dict[str, str] = {
    COUPLING_IDS[0]: "FULL_SAMPLE_OWN_VOLATILITY_SCALING",
    COUPLING_IDS[1]: "META_MODEL_FITTED_ON_FUTURE_AND_OOS_LABELS",
    COUPLING_IDS[2]: "FULL_SAMPLE_OWN_VOLATILITY_SCALING",
    COUPLING_IDS[3]: "FULL_SAMPLE_OWN_VOLATILITY_SCALING",
    COUPLING_IDS[4]: "FULL_SAMPLE_HINDSIGHT_HRP_APPLIED_RETROACTIVELY",
}


def prove_coupled_causality(
    panel: Panel,
    *,
    derived: Optional[Derived] = None,
    bundle: Optional[SleeveBundle] = None,
    cut_frac: float = 0.6,
    seed: int = PROOF_SEED,
) -> Dict[str, Any]:
    """prefix_sha256 lookahead proof for all five couplings plus a leaky negative control each."""
    validate_panel(panel)
    t_len = panel.close.shape[0]
    oos = panel.oos_start
    cut = int(oos + max(30, min(t_len - oos - 20, int((t_len - oos) * cut_frac))))
    d0 = derived if derived is not None else Derived(panel)
    b0 = bundle if bundle is not None else build_sleeves(d0)
    mutated = mutate_panel_suffix(panel, cut, seed)
    d1 = Derived(mutated)
    b1 = build_sleeves(d1)
    honest0, honest1 = _artifacts(d0, b0), _artifacts(d1, b1)
    leak_b0 = build_sleeves(d0, leaky=True, reuse=b0)
    leak_b1 = build_sleeves(d1, leaky=True, reuse=b1)
    leaky0 = _artifacts(d0, leak_b0, leaky_book_from=b0)
    leaky1 = _artifacts(d1, leak_b1, leaky_book_from=b1)
    proofs: Dict[str, Any] = {}
    for cid in COUPLING_IDS:
        a0, a1 = _prefix_digest(honest0[cid], cut), _prefix_digest(honest1[cid], cut)
        n0, n1 = _prefix_digest(leaky0[cid], cut), _prefix_digest(leaky1[cid], cut)
        active, entries = _prefix_activity(honest0[cid], cut, oos)
        vacuous = active == 0 or entries == 0
        caught = n0 != n1
        proofs[cid] = {
            "passed": bool(a0 == a1 and caught and not vacuous),
            "prefix_rows": int(cut),
            "total_rows": int(t_len),
            "active_prefix_rows": int(active),
            "prefix_entries": int(entries),
            "prefix_sha256": a0,
            "shuffled_prefix_sha256": a1,
            "prefix_identical": bool(a0 == a1),
            "vacuous": bool(vacuous),
            "negative_control_kind": _NEGATIVE_CONTROL_KIND[cid],
            "negative_control_detected": bool(caught),
            "negative_control_base_sha256": n0,
            "negative_control_mutated_sha256": n1,
        }
    return {
        "cut_row": int(cut),
        "cut_date": pd.Timestamp(panel.dates[cut]).strftime("%Y-%m-%d"),
        "proofs": proofs,
        "proofs_passed": int(sum(1 for v in proofs.values() if v["passed"])),
        "negative_controls_caught": int(sum(1 for v in proofs.values() if v["negative_control_detected"])),
    }


# ---------------------------------------------------------------------------
# Wire assembly
# ---------------------------------------------------------------------------
def _wire_metrics(m: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "n_days": int(m["n_days"]),
        "total_return": _fd(m["total_return"]),
        "ann_sharpe": _fd(m["sharpe"]),
        "ann_vol": _fd(m["ann_vol"]),
        "max_drawdown": _fd(m["max_drawdown"]),
        "trades": int(m["trades"]),
        "mean_gross_exposure": _fd(m["mean_gross"]),
        "turnover_per_day": _fd(m["turnover_per_day"]),
    }


def _delta(a: Optional[float], b: Optional[float]) -> Optional[Decimal]:
    if a is None or b is None:
        return None
    return _fd(a - b)


def _wire_extra(extra: Mapping[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"kind": extra.get("kind")}
    if "meta_labeler" in extra:
        ml = extra["meta_labeler"]
        out["meta_labeler"] = {
            "trained": bool(ml["trained"]),
            "n_train_events": int(ml["n_train_events"]),
            "n_pred_events": int(ml["n_pred_events"]),
            "train_base_rate": _fd(ml["train_base_rate"]),
            "mean_bet": _fd(ml["mean_bet"]),
            "oos_p_win_mean": _fd(ml["oos_p_win_mean"]),
            "oos_p_win_max": _fd(ml["oos_p_win_max"]),
            "oos_share_p_win_ge_half": _fd(ml["oos_share_p_win_ge_half"]),
        }
    if "mean_allocation" in extra:
        out["mean_allocation"] = {k: _fd(v) for k, v in extra["mean_allocation"].items()}
        out["component_ann_sharpe"] = {k: _fd(v) for k, v in extra["component_sharpes"].items()}
        out["component_trades"] = {k: int(v) for k, v in extra["component_trades"].items()}
        out["zero_trade_sleeves"] = list(extra["dead_sleeves"])
        out["mean_allocation_to_zero_trade_sleeves"] = _fd(extra["dead_allocation"])
    if "basis_risk_modeled" in extra:
        out["basis_risk_modeled"] = bool(extra["basis_risk_modeled"])
    return out


def _coupling_notes(res: Mapping[str, Any]) -> List[str]:
    """Plain-language honesty flags derived only from the measured result (never from a re-run)."""
    ex = res["extra"]
    notes: List[str] = []
    if res["gate_inert"]:
        notes.append("GATE_NEVER_BOUND_COUPLED_EQUALS_SOLO")
    if ex.get("kind") in ("carry", "book"):
        notes.append("CARRY_BASIS_RISK_NOT_MODELED_SHARPE_IS_AN_UPPER_BOUND")
    ml = ex.get("meta_labeler")
    if ml is not None and int(ml["n_pred_events"]) > 0 and float(ml["oos_p_win_max"]) < 0.5:
        notes.append("META_MODEL_NEVER_EXCEEDED_P_WIN_0_5_SO_EVERY_BET_IS_ZERO")
    if ex.get("dead_sleeves"):
        notes.append("ZERO_TRADE_SLEEVE_HELD_AS_CASH_BY_HRP_BOOK_IS_PARTLY_CASH")
    if res["coupled"]["trades"] == 0:
        notes.append("COUPLED_SLEEVE_TOOK_ZERO_TRADES")
    return notes


def _wire_coupling(res: Mapping[str, Any], *, real: bool) -> Dict[str, Any]:
    s, c = res["solo"], res["coupled"]
    cleared = bool(res["pass_bar_cleared"] and real)
    if not real:
        verdict = "SYNTHETIC_PLUMBING_ONLY_NOT_EVIDENCE"
    elif cleared:
        verdict = "DEV_OOS_BAR_CLEARED_CANDIDATE_ONLY"
    elif not res["pass_bar"]["beats_solo_baseline"]:
        verdict = "FAIL_DOES_NOT_BEAT_SOLO"
    else:
        verdict = "FAIL_PASS_BAR"
    detail = {k: (_fd(v) if isinstance(v, float) else int(v)) for k, v in res["gate_detail"].items()}
    return {
        "id": res["id"],
        "title": COUPLING_TITLES[res["id"]],
        "solo_name": res["solo_name"],
        "solo": _wire_metrics(s),
        "coupled": _wire_metrics(c),
        "delta": {
            "ann_sharpe": _delta(c["sharpe"], s["sharpe"]),
            "max_drawdown": _delta(c["max_drawdown"], s["max_drawdown"]),
            "total_return": _delta(c["total_return"], s["total_return"]),
            "trades": int(c["trades"]) - int(s["trades"]),
        },
        "stress": {
            "cost_2x": {k: v for k, v in _wire_metrics(res["stress_cost_2x"]).items() if k in ("ann_sharpe", "total_return", "max_drawdown")},
            "one_bar_late": {k: v for k, v in _wire_metrics(res["stress_one_bar_late"]).items() if k in ("ann_sharpe", "total_return", "max_drawdown")},
        },
        "random_side_control": {
            "draws": int(res["control"]["draws"]),
            "mean_sharpe": _fd(res["control"]["mean_sharpe"]),
            "max_sharpe": _fd(res["control"]["max_sharpe"]),
            "p_value": _fd(res["control"]["p_value"]),
            "mean_le_zero": bool(res["control"]["mean_le_zero"]),
        },
        "dsr": {
            "registry_trials": int(REGISTRY_TRIALS),
            "dsr_registry": _fd(res["dsr_registry"]),
            "trials_with_lab": int(REGISTRY_TRIALS) + len(COUPLING_IDS),
            "dsr_registry_plus_lab": _fd(res["dsr_registry_plus_lab"]),
        },
        "gate": {"binding_rate": _fd(res["gate_binding_rate"]), "inert": bool(res["gate_inert"]), "detail": detail},
        "pass_bar": {k: bool(v) for k, v in res["pass_bar"].items()},
        "failed_checks": list(res["failed_checks"]),
        "pass_bar_cleared": cleared,
        "verdict": verdict,
        "honesty_flags": _coupling_notes(res),
        "detail": _wire_extra(res["extra"]),
    }


def _wire_proofs(proof: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "cut_date": proof["cut_date"],
        "cut_row": int(proof["cut_row"]),
        "per_coupling": {k: dict(v) for k, v in proof["proofs"].items()},
    }


def _pre_registration() -> Dict[str, Any]:
    return {
        "registered_before_first_run": True,
        "parameters_tuned_on_dev_oos": False,
        "windows": {
            "build_end": BUILD_END.strftime("%Y-%m-%d"),
            "dev_oos_start": OOS_START.strftime("%Y-%m-%d"),
            "dev_oos_end": "2024-12-31",
            "holdout_from_never_read": HOLDOUT_FROM,
        },
        "cost_model": {
            "taker_fee_bp": _fd(TAKER_FEE_BP), "maker_fee_bp": _fd(MAKER_FEE_BP), "slippage_bp_per_side": _fd(SLIPPAGE_BP),
            "per_side_bp": _fd(COST_SIDE_BP), "round_trip_taker_bp": _fd(ROUND_TRIP_TAKER_BP),
            "cost_stress_multiplier": _fd(COST_STRESS_MULT), "carry_legs": 2,
            "baseline_funding_per_day": _fd(BASELINE_FUNDING_DAILY),
        },
        "pass_bar": {
            "min_net_ann_sharpe": _fd(SHARPE_MIN), "min_trades": MIN_TRADES, "must_beat_solo": True,
            "positive_at_2x_cost": True, "positive_one_bar_late": True,
            "random_side_control_draws": CONTROL_DRAWS, "control_p_max": _fd(CONTROL_P_MAX),
        },
        "trend": {"er_horizons": list(ER_HORIZONS), "entry_threshold": _fd(TREND_ENTRY_THR), "top_n": TREND_TOP_N, "vol_span": VOL_SPAN},
        "cl01": {"regime_scale": [_fd(x) for x in REGIME_SCALE], "regime_coins": list(REGIME_MAJORS)},
        "cl02": {
            "pt_sigma": _fd(TB_PT), "sl_sigma": _fd(TB_SL), "max_hold_bars": TB_HOLD, "label_cost_bp": _fd(TB_COST_BP),
            "embargo_bars": META_EMBARGO, "min_train_events": META_MIN_TRAIN_EVENTS, "fit": "ONCE_ON_BUILD_WINDOW_FROZEN",
        },
        "cl03": {
            "lookback_days": CARRY_LOOKBACK, "min_funding_per_day": _fd(CARRY_MIN_DAILY), "top_k": CARRY_TOP_K,
            "rebalance_days": CARRY_REBAL, "cap_proximity_fraction": _fd(CAP_PROX_FRAC), "hl_cap_per_hour": _fd(HL_FUNDING_CAP_HOURLY),
            "crowding_ratio": _fd(CROWD_RATIO), "crowding_window_days": CROWD_WINDOW,
        },
        "cl04": {
            "top_n": XS_TOP_N, "lookback_days": XS_LOOKBACK, "skip_days": XS_SKIP, "quantile": _fd(XS_QUANTILE), "rebalance_days": XS_REBAL,
            "depth_rank_min": _fd(DEPTH_RANK_MIN), "skew_long_min": _fd(SKEW_LONG_MIN), "skew_short_max": _fd(SKEW_SHORT_MAX),
            "depth_max_age_days": DEPTH_MAX_AGE_DAYS, "extra_publication_lag_days": EXTRA_LAG_DAYS,
        },
        "cl05": {
            "warmup_days": HRP_WARMUP, "window_days": HRP_WINDOW, "rebalance_days": HRP_REBAL,
            "min_weight": _fd(HRP_MIN_W), "max_weight": _fd(HRP_MAX_W),
        },
    }


_CAVEATS: Tuple[str, ...] = (
    "One development year (2024) read once per run; five couplings plus their solo baselines is a multiple-comparison set, so read DSR, not Sharpe.",
    "Universe is the 2026 listing set: delisted coins are absent, so survivorship bias flatters long-biased sleeves; liquidity ranking is causal but cannot undo it.",
    "Daily bars filled at the close with a 13 bp round-trip taker charge; there is no intrabar path, queue position or partial fill in this lab.",
    "Directional sleeves pay real Binance daily funding where the lake has it and the 0.01 percent per 8 h baseline elsewhere; Binance is a proxy for Hyperliquid funding.",
    "Carry assumes the spot hedge removes price risk (basis P&L zero) and charges two legs per side; negative-funding carry is not traded (no spot borrow on the venue).",
    "Depth is a 5-day snapshot series and open interest a daily last value; both are forward-filled with a staleness limit then lagged one extra day; unknown means the gate fails closed.",
    "CL02 trains only on build-window entry events with fully completed label horizons; the model is frozen before 2024 and never refit.",
    "Random-side control keeps position sizes and timing and flips each run with probability one half; with 30 draws the smallest attainable p-value is 1/31.",
    "A passing row is a candidate for one pre-registered holdout look, not a promotion; nothing here may be registered in HL_EDGE or trials without owner approval.",
)

_DOMAIN_ROLES: Tuple[Tuple[str, str, str], ...] = (
    ("universe_ohlcv", "universe_ohlcv", "USED_ALL_COUPLINGS"),
    ("funding", "funding", "USED_CL02_CL03_CL04_COSTS_AND_CARRY"),
    ("funding_early", "funding_early", "USED_BUILD_WINDOW_FUNDING"),
    ("metrics", "metrics", "USED_CL03_OPEN_INTEREST"),
    ("depth", "depth", "USED_CL04_LIQUIDITY_SKEW"),
    ("h1_fresh", "h1_fresh", "ON_DISK_NOT_USED_SUB_DAILY_NOT_PRE_REGISTERED"),
    ("m1", "m1", "ON_DISK_NOT_USED_SUB_DAILY_NOT_PRE_REGISTERED"),
)


def _provenance(base: Optional[Path], panel: Panel) -> Dict[str, Any]:
    rows: List[Dict[str, Any]] = []
    for key, rel, role in _DOMAIN_ROLES:
        present = False
        if base is not None and panel.origin == ORIGIN_REAL:
            try:
                present = (base / rel).is_dir()
            except OSError:
                present = False
        row: Dict[str, Any] = {"domain": key, "present": bool(present), "role": role if present else "NOT_AVAILABLE"}
        if role.startswith("ON_DISK"):
            row["bytes_read"] = 0
        rows.append(row)
    rows.append({"domain": "m1_oos", "present": None, "role": "SEALED_NEVER_OPENED", "bytes_read": 0})
    rows.append({"domain": "lab_y2026", "present": None, "role": "SEALED_NEVER_OPENED", "bytes_read": 0})
    return {
        "domains": rows,
        "sources_loaded": list(panel.sources),
        "coins_in_panel": len(panel.coins),
        "coins_with_funding": int(panel.load_report.get("coins_with_funding", 0)),
        "coins_with_open_interest": int(panel.load_report.get("coins_with_oi", 0)),
        "coins_with_depth": int(panel.load_report.get("coins_with_depth", 0)),
        "panel_rows": int(panel.close.shape[0]),
        "build_rows": int(panel.oos_start),
        "dev_oos_rows": int(panel.close.shape[0] - panel.oos_start),
        "first_date": pd.Timestamp(panel.dates[0]).strftime("%Y-%m-%d"),
        "last_date": pd.Timestamp(panel.dates[-1]).strftime("%Y-%m-%d"),
    }


def _contains_raw_float(obj: Any) -> bool:
    if isinstance(obj, float):
        return True
    if isinstance(obj, Mapping):
        return any(_contains_raw_float(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_contains_raw_float(v) for v in obj)
    return False


def build_coupled_alpha_lab_snapshot(
    *,
    data_dir: Any = None,
    now_ms: Optional[int] = None,
    offline_only: bool = False,
) -> Dict[str, Any]:
    """Run the five pre-registered couplings and return the sealed ``apex.coupled_alpha_discovery_lab.v1`` snapshot."""
    ts_ms = _normalize_now_ms(now_ms)
    base = resolve_lab_data_dir(data_dir, offline_only=offline_only)
    panel = load_real_panel(base) if base is not None else None
    if panel is None:
        panel = synthetic_panel()
        base = None
    real = panel.origin == ORIGIN_REAL
    d = Derived(panel)
    bundle = build_sleeves(d)
    results = evaluate_all(d, bundle)
    proof = prove_coupled_causality(panel, derived=d, bundle=bundle)

    couplings = {cid: _wire_coupling(results[cid], real=real) for cid in COUPLING_IDS}
    table = []
    for cid in COUPLING_IDS:
        w = couplings[cid]
        table.append({
            "coupling": cid,
            "solo_baseline": w["solo_name"],
            "solo_ann_sharpe": w["solo"]["ann_sharpe"],
            "coupled_ann_sharpe": w["coupled"]["ann_sharpe"],
            "sharpe_delta": w["delta"]["ann_sharpe"],
            "solo_max_drawdown": w["solo"]["max_drawdown"],
            "coupled_max_drawdown": w["coupled"]["max_drawdown"],
            "max_drawdown_delta": w["delta"]["max_drawdown"],
            "solo_trades": w["solo"]["trades"],
            "coupled_trades": w["coupled"]["trades"],
            "sharpe_at_2x_cost": w["stress"]["cost_2x"]["ann_sharpe"],
            "sharpe_one_bar_late": w["stress"]["one_bar_late"]["ann_sharpe"],
            "dsr_registry": w["dsr"]["dsr_registry"],
            "beats_solo": bool(w["pass_bar"]["beats_solo_baseline"]),
            "pass_bar_cleared": bool(w["pass_bar_cleared"]),
            "verdict": w["verdict"],
        })
    cleared = int(sum(1 for c in couplings.values() if c["pass_bar_cleared"]))
    doc: Dict[str, Any] = {
        "schema": SCHEMA,
        "wave": WAVE,
        "generated_at_ms": ts_ms,
        "generated_at_utc": _iso_utc(ts_ms),
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "promotion_claim": PROMOTION_CLAIM,
        "data_origin": panel.origin,
        "evidence_grade": "REAL_DATA_DEV_OOS_ONE_LOOK" if real else "SYNTHETIC_PLUMBING_ONLY",
        "couplings_evaluated": len(COUPLING_IDS),
        "causal_proofs_passed": int(proof["proofs_passed"]),
        "negative_controls_caught": int(proof["negative_controls_caught"]),
        "pass_bar_cleared_count": cleared,
        "solo_baselines_beaten_count": int(sum(1 for c in couplings.values() if c["pass_bar"]["beats_solo_baseline"])) if real else 0,
        "constitutional": {
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "execution_mode": EXECUTION_MODE,
            "sealed_holdouts_respected": True,
            "holdout_from": HOLDOUT_FROM,
            "dev_end": "2024-12-31",
            "registry_trials": int(REGISTRY_TRIALS),
            "registry_files_modified": False,
        },
        "pre_registration": _pre_registration(),
        "data_provenance": _provenance(base, panel),
        "comparison_table": table,
        "couplings": couplings,
        "solo_sleeves": {k: _wire_metrics(v) for k, v in results["_solo_sleeves"].items()},
        "causality": _wire_proofs(proof),
        "caveats": list(_CAVEATS),
    }
    _assert_viewer_safe(doc)
    clean = _to_json_clean(doc)
    clean["snapshot_sha256"] = compute_snapshot_sha256(clean)
    return clean


def verify_coupled_alpha_lab_snapshot(doc: Mapping[str, Any]) -> bool:
    """Schema, constitutional flags, zero raw floats, viewer safety and constant-time SHA-256 check."""
    if not isinstance(doc, Mapping) or doc.get("schema") != SCHEMA:
        return False
    if doc.get("promotion_claim") != PROMOTION_CLAIM or doc.get("live_order_capable") is not False:
        return False
    if doc.get("paper_shadow_only") is not True or doc.get("couplings_evaluated") != len(COUPLING_IDS):
        return False
    if _contains_raw_float(doc):
        return False
    expected = doc.get("snapshot_sha256")
    if not isinstance(expected, str) or len(expected) != 64:
        return False
    try:
        _assert_viewer_safe(doc)
        actual = compute_snapshot_sha256(doc)
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(actual, expected)
