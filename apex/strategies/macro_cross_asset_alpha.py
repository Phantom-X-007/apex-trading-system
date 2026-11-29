"""Institutional Cross-Asset Macro / HIP-3 TradFi Session Spillover & Crypto Breadth Rotation Engine (Edge #6).

Pre-registration & full mathematical specification: `docs/pending/STRAT_MACRO_CROSS_ASSET_ALPHA.md`.
Follows `docs/GROUND_TRUTH.md` (§0, §1.1, §2, §4, §5, §6): pure causal signal and simulation
functions separated from I/O, zero network calls, zero file I/O, zero key/wallet/signing access,
closed-bar naive UTC causality, and strictly JSON-safe summary outputs.

Three Orthogonal Macro / Cross-Asset Sleeves
--------------------------------------------
1. 24/7 Crypto <-> TradFi Session Spillover (`xyz:SP500`, `xyz:NVDA`, `xyz:GOLD`, `BTC`, `ETH`):
   - Deterministic UTC session clock (`WEEKEND_CRYPTO_ONLY`, `ASIA`, `LONDON`, `NY_RTH`, `AFTER_HOURS`).
   - Accumulates causal off-hours crypto lead returns relative to HIP-3 TradFi proxies; freezes new
     HIP-3 entries during thin weekend/after-hours sessions when equity oracles are stale; deploys
     dollar-neutral spillover positions across HIP-3 equities vs. safe-haven `xyz:GOLD` at `LONDON`
     and `NY_RTH` opens when rolling equity-crypto correlation is positive.
2. Cross-Asset Risk-On / Risk-Off Macro Regime Filter (`BTC` vs. `xyz:SP500` vs. `xyz:GOLD`):
   - Computes strictly causal rolling equity-crypto correlation, Gold safe-haven bid ratio
     `(GOLD_t/GOLD_{t-Ls}) / (SP500_t/SP500_{t-Ls})`, risk-asset trend, and short/long realized
     volatility expansion ratio.
   - Emits `macro_score in [-1, 1]`, `regime in {RISK_ON, NEUTRAL, RISK_OFF}`, and smooth monotone
     `risk_scale in [0.25, 1.0]` to dampen gross and altcoin beta exposure during Risk-Off shocks.
3. Causal Altcoin Breadth & BTC-Dominance Rotation (Funding-Crowding Gated):
   - Computes strictly causal rolling advance-decline breadth + altcoin-vs-BTC outperformance thrust
     and relative-strength momentum vs. `BTC`, rotating between breadth leaders and defensive majors.
   - Enforces a dual funding-crowding brake (alpha suppression + upper weight bound tightening to 0.0
     above `funding_hard_cap`) so hyper-crowded positive-funding tops are never chased long.
   - Exact convex Dykstra projection onto `{1^T w = 0, |beta^T w| <= risk_scale * max_net_beta}`
     intersected with asymmetric funding-brake box caps inside `[-max_coin, +max_coin]` (`0.05`
     mainnet cap) and `||w||_1 <= risk_scale * max_gross` (`2.0` mainnet cap).

Execution & Venue Accounting (`docs/GROUND_TRUTH.md` §1.1)
----------------------------------------------------------
- Weights decided at bar `t` close are executed at bar `t + 1` (`signal_lag = 0` -> shift 1).
- Hyperliquid crypto perps: `4.5 bp` taker / `1.5 bp` maker + `2.0 bp` (top-10) / `6.0 bp` (other) slip.
- HIP-3 TradFi (`xyz:*`): `0.9 bp` taker / `0.3 bp` maker (growth mode) vs. `9.0 bp` / `3.0 bp` (standard),
  plus `1.0 bp` base slip widened `3.0x` during `WEEKEND_CRYPTO_ONLY` / `AFTER_HOURS`.
- Funding sign convention: long pays `rate * notional` when positive (`funding_pnl = -held * funding`).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import math
from typing import Any, Dict, List, Literal, Mapping, Optional, Sequence, Tuple, Union

import numpy as np
import pandas as pd

# ------------------------------------------------------------------------------------------------ Constants
SESSION_WEEKEND: str = "WEEKEND_CRYPTO_ONLY"
SESSION_ASIA: str = "ASIA"
SESSION_LONDON: str = "LONDON"
SESSION_NY_RTH: str = "NY_RTH"
SESSION_AFTER_HOURS: str = "AFTER_HOURS"

ALL_SESSIONS: Tuple[str, ...] = (
    SESSION_WEEKEND,
    SESSION_ASIA,
    SESSION_LONDON,
    SESSION_NY_RTH,
    SESSION_AFTER_HOURS,
)
OFFHOURS_SESSIONS: Tuple[str, ...] = (SESSION_WEEKEND, SESSION_AFTER_HOURS)

REGIME_RISK_ON: str = "RISK_ON"
REGIME_NEUTRAL: str = "NEUTRAL"
REGIME_RISK_OFF: str = "RISK_OFF"

# Venue fee & slippage schedules per docs/GROUND_TRUTH.md §1.1
BP_DIVISOR: float = 10_000.0

HL_PERP_TAKER_BP: float = 4.5
HL_PERP_MAKER_BP: float = 1.5
HL_SLIP_LARGE_BP: float = 2.0
HL_SLIP_SMALL_BP: float = 6.0

HIP3_GROWTH_TAKER_BP: float = 0.9
HIP3_GROWTH_MAKER_BP: float = 0.3
HIP3_STANDARD_TAKER_BP: float = 9.0
HIP3_STANDARD_MAKER_BP: float = 3.0
HIP3_SLIP_TOP10_BP: float = 1.0
HIP3_SLIP_TOP30_BP: float = 3.0
HIP3_SLIP_REST_BP: float = 8.0
HIP3_OFFHOURS_SLIP_MULT: float = 3.0

HIP3_PREFIXES: Tuple[str, ...] = ("xyz:", "io:", "para:")

# Mainnet pilot risk envelope per docs/GROUND_TRUTH.md §4
DEFAULT_MAX_COIN: float = 0.05
DEFAULT_MAX_GROSS: float = 2.0
DEFAULT_RISK_SCALE_MIN: float = 0.25
DEFAULT_RISK_SCALE_MAX: float = 1.0

DEFAULT_LIQUID_MAJORS: Tuple[str, ...] = (
    "BTC",
    "ETH",
    "SOL",
    "HYPE",
    "BNB",
    "XRP",
    "DOGE",
    "ADA",
    "AVAX",
    "LINK",
)
DEFAULT_ROTATION_MAJORS: Tuple[str, ...] = ("BTC", "ETH")


# ------------------------------------------------------------------------------------------------ Configuration
@dataclass(frozen=True)
class MacroCrossAssetConfig:
    """Immutable configuration for Edge #6 cross-asset macro, spillover, and breadth rotation."""

    # Universe & symbol resolution
    btc_col: str = "BTC"
    eth_col: str = "ETH"
    sp500_col: str = "xyz:SP500"
    gold_col: str = "xyz:GOLD"
    nvda_col: str = "xyz:NVDA"
    liquid_majors: Tuple[str, ...] = DEFAULT_LIQUID_MAJORS
    rotation_majors: Tuple[str, ...] = DEFAULT_ROTATION_MAJORS

    # Portfolio risk caps (GROUND_TRUTH.md §4 mainnet pilot limits)
    max_coin: float = DEFAULT_MAX_COIN
    max_gross: float = DEFAULT_MAX_GROSS
    max_net_beta: float = 0.20
    dollar_neutral: bool = True

    # Sleeve 2: Cross-asset macro regime filter
    macro_window: int = 48
    macro_short_window: Optional[int] = None
    risk_on_threshold: float = 0.20
    risk_off_threshold: float = -0.20

    # Sleeve 1: 24/7 Crypto <-> HIP-3 TradFi session spillover
    enable_spillover_sleeve: bool = True
    spillover_gross_budget: float = 0.30
    spillover_window: int = 48
    spillover_z_threshold: float = 0.75
    spillover_corr_min: float = 0.10
    spillover_offhours_freeze: bool = True

    # Sleeve 3: Causal altcoin breadth & BTC-dominance rotation
    enable_breadth_sleeve: bool = True
    breadth_gross_budget: float = 1.70
    mom_window: int = 24
    vol_window: int = 24
    breadth_window: int = 24
    breadth_smooth: int = 6
    funding_window: int = 6
    funding_lag: int = 0
    funding_crowd_threshold: float = 0.0001
    funding_hard_cap: float = 0.0003
    enable_short_crowd_brake: bool = True
    auto_macro_from_prices: bool = True

    # Execution cost & venue tier parameters (GROUND_TRUTH.md §1.1)
    hip3_fee_tier: Literal["growth", "standard"] = "growth"
    execution_mode: Literal["taker", "maker"] = "taker"
    crypto_taker_bp: float = HL_PERP_TAKER_BP
    crypto_maker_bp: float = HL_PERP_MAKER_BP
    hip3_growth_taker_bp: float = HIP3_GROWTH_TAKER_BP
    hip3_growth_maker_bp: float = HIP3_GROWTH_MAKER_BP
    hip3_standard_taker_bp: float = HIP3_STANDARD_TAKER_BP
    hip3_standard_maker_bp: float = HIP3_STANDARD_MAKER_BP
    crypto_slip_large_bp: float = HL_SLIP_LARGE_BP
    crypto_slip_small_bp: float = HL_SLIP_SMALL_BP
    hip3_slip_bp: float = HIP3_SLIP_TOP10_BP
    hip3_offhours_slip_mult: float = HIP3_OFFHOURS_SLIP_MULT
    cost_mult: float = 1.0
    signal_lag: int = 0
    bars_per_year: float = 8760.0

    def __post_init__(self) -> None:
        if not (math.isfinite(self.max_coin) and self.max_coin > 0.0):
            raise ValueError(f"max_coin must be finite positive, got {self.max_coin!r}")
        if not (math.isfinite(self.max_gross) and self.max_gross > 0.0):
            raise ValueError(f"max_gross must be finite positive, got {self.max_gross!r}")
        if not (math.isfinite(self.max_net_beta) and self.max_net_beta >= 0.0):
            raise ValueError(f"max_net_beta must be finite non-negative, got {self.max_net_beta!r}")
        if int(self.macro_window) < 4:
            raise ValueError(f"macro_window must be >= 4, got {self.macro_window!r}")
        if self.macro_short_window is not None and not (2 <= int(self.macro_short_window) < int(self.macro_window)):
            raise ValueError(
                f"macro_short_window must be in [2, macro_window), got {self.macro_short_window!r}"
            )
        if not (-1.0 < self.risk_off_threshold < self.risk_on_threshold < 1.0):
            raise ValueError("Require -1 < risk_off_threshold < risk_on_threshold < 1")
        if int(self.spillover_window) < 4:
            raise ValueError(f"spillover_window must be >= 4, got {self.spillover_window!r}")
        if int(self.mom_window) < 2 or int(self.vol_window) < 4 or int(self.breadth_window) < 2:
            raise ValueError("mom_window (>=2), vol_window (>=4), breadth_window (>=2) invalid")
        if int(self.breadth_smooth) < 1 or int(self.funding_window) < 1:
            raise ValueError("breadth_smooth and funding_window must be >= 1")
        if int(self.funding_lag) < 0:
            raise ValueError(f"funding_lag must be >= 0, got {self.funding_lag!r}")
        if not (0.0 < self.funding_crowd_threshold < self.funding_hard_cap):
            raise ValueError("Require 0 < funding_crowd_threshold < funding_hard_cap")
        if self.hip3_fee_tier not in ("growth", "standard"):
            raise ValueError(f"hip3_fee_tier must be 'growth' or 'standard', got {self.hip3_fee_tier!r}")
        if self.execution_mode not in ("taker", "maker"):
            raise ValueError(f"execution_mode must be 'taker' or 'maker', got {self.execution_mode!r}")
        if not (math.isfinite(self.cost_mult) and self.cost_mult >= 0.0):
            raise ValueError(f"cost_mult must be finite non-negative, got {self.cost_mult!r}")
        if int(self.signal_lag) < 0:
            raise ValueError(f"signal_lag must be >= 0, got {self.signal_lag!r}")
        if not (math.isfinite(self.bars_per_year) and self.bars_per_year > 0.0):
            raise ValueError(f"bars_per_year must be finite positive, got {self.bars_per_year!r}")
        if self.spillover_gross_budget < 0.0 or self.breadth_gross_budget < 0.0:
            raise ValueError("sleeve gross budgets must be non-negative")
        if self.hip3_offhours_slip_mult < 1.0:
            raise ValueError("hip3_offhours_slip_mult must be >= 1.0")

    @property
    def crypto_fee_bp(self) -> float:
        return self.crypto_taker_bp if self.execution_mode == "taker" else self.crypto_maker_bp

    @property
    def hip3_fee_bp(self) -> float:
        if self.hip3_fee_tier == "growth":
            return self.hip3_growth_taker_bp if self.execution_mode == "taker" else self.hip3_growth_maker_bp
        return self.hip3_standard_taker_bp if self.execution_mode == "taker" else self.hip3_standard_maker_bp


def _resolve_config(config: Optional[Union[MacroCrossAssetConfig, Mapping[str, Any]]]) -> MacroCrossAssetConfig:
    if config is None:
        return MacroCrossAssetConfig()
    if isinstance(config, MacroCrossAssetConfig):
        return config
    if isinstance(config, Mapping):
        kwargs = dict(config)
        for tuple_field in ("liquid_majors", "rotation_majors"):
            if tuple_field in kwargs and not isinstance(kwargs[tuple_field], tuple):
                kwargs[tuple_field] = tuple(kwargs[tuple_field])
        return MacroCrossAssetConfig(**kwargs)
    raise TypeError(f"config must be MacroCrossAssetConfig, Mapping, or None, got {type(config).__name__}")


# ------------------------------------------------------------------------------------------------ UTC Session Clock
def is_hip3_symbol(symbol: str) -> bool:
    """Return True if `symbol` belongs to a Hyperliquid HIP-3 builder dex (`xyz:`, `io:`, `para:`)."""
    s = str(symbol).lower()
    return any(s.startswith(pref) for pref in HIP3_PREFIXES)


def _to_naive_utc_datetime(ts_utc: Any) -> datetime:
    """Normalize supported timestamp types deterministically to a naive UTC `datetime`."""
    if isinstance(ts_utc, pd.Timestamp):
        if pd.isna(ts_utc):
            raise ValueError("ts_utc cannot be NaT")
        ts = ts_utc.tz_convert("UTC").tz_localize(None) if ts_utc.tzinfo is not None else ts_utc
        return ts.to_pydatetime()
    if isinstance(ts_utc, datetime):
        if ts_utc.tzinfo is not None:
            return ts_utc.astimezone(timezone.utc).replace(tzinfo=None)
        return ts_utc
    if isinstance(ts_utc, np.datetime64):
        ts = pd.Timestamp(ts_utc)
        if pd.isna(ts):
            raise ValueError("ts_utc cannot be NaT")
        return ts.to_pydatetime()
    if isinstance(ts_utc, str):
        ts = pd.Timestamp(ts_utc)
        if pd.isna(ts):
            raise ValueError(f"Cannot parse ts_utc={ts_utc!r}")
        ts = ts.tz_convert("UTC").tz_localize(None) if ts.tzinfo is not None else ts
        return ts.to_pydatetime()
    if isinstance(ts_utc, (int, float, np.integer, np.floating)) and not isinstance(ts_utc, bool):
        val = float(ts_utc)
        if not math.isfinite(val):
            raise ValueError(f"Numeric ts_utc must be finite, got {ts_utc!r}")
        # Heuristic: values >= 1e11 represent epoch milliseconds (years >= 1973 in ms)
        sec = val / 1000.0 if abs(val) >= 1e11 else val
        return datetime.fromtimestamp(sec, tz=timezone.utc).replace(tzinfo=None)
    raise TypeError(f"Unsupported timestamp type for classify_utc_session: {type(ts_utc).__name__}")


def classify_utc_session(ts_utc: Any) -> str:
    """Deterministically classify a UTC timestamp into one of five global macro/crypto sessions.

    UTC partition (naive UTC per `docs/GROUND_TRUTH.md`; tz-aware inputs converted to UTC):
      - `WEEKEND_CRYPTO_ONLY`: Saturday 00:00 through Sunday 23:59:59 UTC (`weekday in {5, 6}`).
      - `ASIA`:                Mon-Fri [00:00, 07:00) UTC.
      - `LONDON`:              Mon-Fri [07:00, 13:30) UTC.
      - `NY_RTH`:              Mon-Fri [13:30, 20:00) UTC (exact EDT 09:30-16:00 ET core hours).
      - `AFTER_HOURS`:         Mon-Fri [20:00, 24:00) UTC.
    """
    dt = _to_naive_utc_datetime(ts_utc)
    if dt.weekday() >= 5:
        return SESSION_WEEKEND
    minutes = dt.hour * 60 + dt.minute + (dt.second / 60.0)
    if minutes < 7 * 60:
        return SESSION_ASIA
    if minutes < 13 * 60 + 30:
        return SESSION_LONDON
    if minutes < 20 * 60:
        return SESSION_NY_RTH
    return SESSION_AFTER_HOURS


def classify_utc_sessions(index: pd.Index) -> pd.Series:
    """Vectorized deterministic session classification over a timestamp index."""
    tags = [classify_utc_session(ts) for ts in index]
    return pd.Series(tags, index=index, name="session", dtype="object")


# ------------------------------------------------------------------------------------------------ Internal Math Helpers
def _assert_monotonic_index(idx: pd.Index, name: str) -> None:
    if len(idx) > 1 and not idx.is_monotonic_increasing:
        raise ValueError(f"{name} index must be monotonic increasing for strict causal evaluation")


def _safe_log_returns(series: pd.Series) -> np.ndarray:
    """Strictly causal log returns ln(P_t / P_{t-1}); non-positive or non-finite prices -> NaN."""
    vals = series.to_numpy(dtype=float)
    n = len(vals)
    out = np.full(n, np.nan, dtype=float)
    if n < 2:
        return out
    prev = vals[:-1]
    curr = vals[1:]
    ok = np.isfinite(prev) & np.isfinite(curr) & (prev > 0.0) & (curr > 0.0)
    out[1:] = np.where(ok, np.log(np.where(ok, curr / np.where(ok, prev, 1.0), 1.0)), np.nan)
    return out


def _safe_simple_returns_matrix(prices_df: pd.DataFrame) -> np.ndarray:
    """Strictly causal simple returns (P_t / P_{t-1} - 1); non-positive or non-finite -> NaN."""
    vals = prices_df.to_numpy(dtype=float)
    n_rows, n_cols = vals.shape
    out = np.full((n_rows, n_cols), np.nan, dtype=float)
    if n_rows < 2 or n_cols == 0:
        return out
    prev = vals[:-1]
    curr = vals[1:]
    ok = np.isfinite(prev) & np.isfinite(curr) & (prev > 0.0) & (curr > 0.0)
    safe_prev = np.where(ok, prev, 1.0)
    out[1:] = np.where(ok, (curr / safe_prev) - 1.0, np.nan)
    return out


def _zscore_1d(vals: np.ndarray, clip_z: float = 4.0) -> np.ndarray:
    """Deterministic cross-sectional z-score with zero-variance & non-finite protection."""
    n = len(vals)
    if n < 2:
        return np.zeros(n, dtype=float)
    finite = np.isfinite(vals)
    if int(finite.sum()) < 2:
        return np.zeros(n, dtype=float)
    sub = vals[finite]
    mu = float(np.mean(sub))
    sd = float(np.std(sub, ddof=0))
    if not math.isfinite(sd) or sd <= 1e-12:
        return np.zeros(n, dtype=float)
    out = np.zeros(n, dtype=float)
    out[finite] = np.clip((sub - mu) / sd, -clip_z, clip_z)
    return out


def _sample_corr_1d(x: np.ndarray, y: np.ndarray) -> float:
    """Deterministic Pearson correlation over jointly finite pairs, returning 0.0 on constant series."""
    mask = np.isfinite(x) & np.isfinite(y)
    if int(mask.sum()) < 3:
        return float("nan")
    xm = x[mask]
    ym = y[mask]
    xc = xm - float(np.mean(xm))
    yc = ym - float(np.mean(ym))
    vx = float(np.dot(xc, xc))
    vy = float(np.dot(yc, yc))
    if vx <= 1e-24 or vy <= 1e-24:
        return 0.0
    rho = float(np.dot(xc, yc) / math.sqrt(vx * vy))
    return max(-1.0, min(1.0, rho))


def _resolve_col_name(columns: Sequence[str], preferred: str, aliases: Sequence[str]) -> Optional[str]:
    col_set = set(columns)
    if preferred in col_set:
        return preferred
    for alias in aliases:
        if alias in col_set:
            return alias
    lower_map = {str(c).lower(): str(c) for c in columns}
    for cand in (preferred, *aliases):
        hit = lower_map.get(cand.lower())
        if hit is not None:
            return hit
    return None


def _project_dollar_neutral_beta_bounded_box(
    alpha: np.ndarray,
    betas: np.ndarray,
    lb: np.ndarray,
    ub: np.ndarray,
    target_gross: float,
    max_gross: float,
    max_net_beta: float,
    *,
    dollar_neutral: bool = True,
    max_iters: int = 160,
) -> np.ndarray:
    """Project `alpha` onto `{1^T w = 0, |beta^T w| <= max_net_beta} intersect [lb, ub]` with `||w||_1 <= max_gross`.

    Assumes `lb <= 0 <= ub` elementwise (so `w = 0` is always feasible). Uses exact Euclidean
    Dykstra alternating projection between the linear neutrality/beta-slab set and the asymmetric
    box `[lb, ub]`, followed by slack-preserving water-filling polish and uniform gross/beta
    rescaling so EVERY hard constraint holds simultaneously to machine precision.
    """
    n = len(alpha)
    if n == 0 or max_gross <= 0.0 or target_gross <= 0.0:
        return np.zeros(n, dtype=float)
    lb_c = np.minimum(np.asarray(lb, dtype=float), 0.0)
    ub_c = np.maximum(np.asarray(ub, dtype=float), 0.0)
    if dollar_neutral:
        if n < 2 or float(np.sum(ub_c)) <= 1e-12 or float(np.sum(-lb_c)) <= 1e-12:
            return np.zeros(n, dtype=float)
    elif float(np.sum(ub_c - lb_c)) <= 1e-12:
        return np.zeros(n, dtype=float)

    b = np.asarray(betas, dtype=float)
    b = np.where(np.isfinite(b), b, 1.0)
    b_cent = b - float(np.mean(b)) if dollar_neutral else b
    b_norm_sq = float(np.dot(b_cent, b_cent))
    beta_cap = max(0.0, float(max_net_beta))

    def proj_linear(v: np.ndarray) -> np.ndarray:
        res = v - float(np.mean(v)) if dollar_neutral else v.copy()
        if b_norm_sq > 1e-14:
            cur_b = float(np.dot(b_cent, res))
            if abs(cur_b) > beta_cap:
                tgt_b = max(-beta_cap, min(beta_cap, cur_b))
                res = res - ((cur_b - tgt_b) / b_norm_sq) * b_cent
        return res

    a = np.where(np.isfinite(alpha), np.asarray(alpha, dtype=float), 0.0)
    u = proj_linear(a)
    l1 = float(np.sum(np.abs(u)))
    if not math.isfinite(l1) or l1 <= 1e-12:
        # Fallback if alpha lay orthogonal to the neutral subspace: clip first, then project
        a_clip = np.clip(a, lb_c, ub_c)
        u = proj_linear(a_clip)
        l1 = float(np.sum(np.abs(u)))
        if not math.isfinite(l1) or l1 <= 1e-12:
            return np.zeros(n, dtype=float)

    x = u * (min(float(target_gross), float(max_gross)) / l1)
    p = np.zeros(n, dtype=float)
    q = np.zeros(n, dtype=float)

    for _ in range(max_iters):
        y = proj_linear(x + p)
        p = (x + p) - y
        x_new = np.clip(y + q, lb_c, ub_c)
        q = (y + q) - x_new
        step = float(np.max(np.abs(x_new - x)))
        x = x_new
        if step < 1e-12 and (not dollar_neutral or abs(float(np.sum(x))) < 1e-12):
            break

    w = np.clip(x, lb_c, ub_c)

    # Exact slack-preserving water-filling polish for dollar neutrality inside [lb, ub]
    if dollar_neutral:
        for _ in range(30):
            net = float(np.sum(w))
            if abs(net) <= 1e-12:
                break
            if net > 0.0:
                slack = w - lb_c
                tot_slack = float(np.sum(slack))
                if tot_slack <= 1e-15:
                    w = np.zeros(n, dtype=float)
                    break
                take = np.minimum(slack, net * (slack / tot_slack))
                w = w - take
            else:
                need = -net
                slack = ub_c - w
                tot_slack = float(np.sum(slack))
                if tot_slack <= 1e-15:
                    w = np.zeros(n, dtype=float)
                    break
                give = np.minimum(slack, need * (slack / tot_slack))
                w = w + give
        w = np.clip(w, lb_c, ub_c)

    # Uniform positive scaling strictly preserves 1^T w = 0 and lb <= 0 <= ub bounds
    gross = float(np.sum(np.abs(w)))
    if gross > max_gross and gross > 0.0:
        w = w * (float(max_gross) / gross)

    net_b = abs(float(np.dot(b, w)))
    if net_b > beta_cap + 1e-9:
        if beta_cap > 0.0:
            w = w * (beta_cap / net_b)
        else:
            # Exact beta=0 fallback polish
            w_lin = proj_linear(w)
            scale = 1.0
            for idx_k in range(n):
                if w_lin[idx_k] > ub_c[idx_k] and w_lin[idx_k] > 0.0:
                    scale = min(scale, ub_c[idx_k] / w_lin[idx_k])
                elif w_lin[idx_k] < lb_c[idx_k] and w_lin[idx_k] < 0.0:
                    scale = min(scale, lb_c[idx_k] / w_lin[idx_k])
            w = w_lin * max(0.0, scale)
            gross2 = float(np.sum(np.abs(w)))
            if gross2 > max_gross and gross2 > 0.0:
                w = w * (float(max_gross) / gross2)

    return w


def _enforce_combined_portfolio_caps(
    weights_df: pd.DataFrame,
    max_coin: float,
    max_gross: float,
    dollar_neutral: bool = True,
) -> pd.DataFrame:
    """Ensure combined multi-sleeve weights strictly obey `|w_i| <= max_coin`, `||w||_1 <= max_gross`, and neutrality."""
    arr = weights_df.to_numpy(dtype=float).copy()
    arr = np.where(np.isfinite(arr), arr, 0.0)
    n_rows, n_cols = arr.shape
    if n_rows == 0 or n_cols == 0:
        return pd.DataFrame(arr, index=weights_df.index, columns=weights_df.columns)

    cap = float(max_coin)
    gmax = float(max_gross)
    for i in range(n_rows):
        row = arr[i]
        max_abs = float(np.max(np.abs(row)))
        if max_abs > cap and max_abs > 0.0:
            if dollar_neutral:
                # Uniform scaling preserves exact sum(w) == 0 while respecting max_coin!
                row = row * (cap / max_abs)
            else:
                row = np.clip(row, -cap, cap)
        if dollar_neutral:
            net = float(np.sum(row))
            if abs(net) > 1e-11:
                lb = np.full(n_cols, -cap, dtype=float)
                ub = np.full(n_cols, cap, dtype=float)
                # Preserve zero-capped or inactive entries where possible
                active_mask = np.abs(row) > 1e-15
                if int(active_mask.sum()) >= 2:
                    sub_lb = np.where(active_mask, -cap, 0.0)
                    sub_ub = np.where(active_mask, cap, 0.0)
                    row = _project_dollar_neutral_beta_bounded_box(
                        row,
                        np.ones(n_cols, dtype=float),
                        sub_lb,
                        sub_ub,
                        target_gross=min(gmax, float(np.sum(np.abs(row)))),
                        max_gross=gmax,
                        max_net_beta=1e9,
                        dollar_neutral=True,
                    )
                else:
                    row = np.zeros(n_cols, dtype=float)
        gross = float(np.sum(np.abs(row)))
        if gross > gmax and gross > 0.0:
            row = row * (gmax / gross)
        arr[i] = row

    return pd.DataFrame(arr, index=weights_df.index, columns=weights_df.columns)


# ------------------------------------------------------------------------------------------------ Sleeve 2: Macro Regime Filter
def compute_macro_regime_causal(
    btc_close: pd.Series,
    sp500_close: pd.Series,
    gold_close: pd.Series,
    window: int = 48,
    *,
    short_window: Optional[int] = None,
    risk_on_threshold: float = 0.20,
    risk_off_threshold: float = -0.20,
) -> pd.DataFrame:
    """Strictly causal Cross-Asset Risk-On / Neutral / Risk-Off Macro Regime Filter (`BTC` vs `xyz:SP500` vs `xyz:GOLD`).

    At every bar `t`, reads ONLY prices at indices `<= t` (zero lookahead) and emits:
      - `macro_score`:           bounded Risk-On (+1) / Neutral (0) / Risk-Off (-1) score in `[-1, 1]`.
      - `regime`:                discrete label in `{"RISK_ON", "NEUTRAL", "RISK_OFF"}`.
      - `risk_scale`:            monotone exposure multiplier in `[0.25, 1.0]` (`0.25 + 0.375 * (macro_score + 1)`).
      - `eq_crypto_corr`:        causal rolling Pearson correlation `Corr(r_BTC, r_SP500)` over `[t-window+1, t]`.
      - `gold_safe_haven_ratio`: causal trailing relative ratio `(GOLD_t/GOLD_{t-Ls}) / (SP500_t/SP500_{t-Ls})`.
      - `vol_ratio`:             causal short-to-long realized volatility expansion ratio across SP500 & BTC.
      - `btc_sp500_vol_ratio`:   causal rolling `sigma_BTC / sigma_SP500` cross-asset vol ratio.
      - `haven_component`, `trend_component`, `vol_component`, `contagion_penalty`: causal sub-scores.
    """
    win = int(window)
    if win < 4:
        raise ValueError(f"window must be >= 4, got {window!r}")
    ls = max(4, min(win // 4, win - 1)) if short_window is None else int(short_window)
    if not (2 <= ls < win):
        raise ValueError(f"short_window must be in [2, window), got {ls!r}")
    if not (-1.0 < risk_off_threshold < risk_on_threshold < 1.0):
        raise ValueError("Require -1 < risk_off_threshold < risk_on_threshold < 1")

    _assert_monotonic_index(btc_close.index, "btc_close")
    idx = btc_close.index
    n = len(idx)
    cols_out = [
        "macro_score",
        "regime",
        "risk_scale",
        "eq_crypto_corr",
        "gold_safe_haven_ratio",
        "vol_ratio",
        "btc_sp500_vol_ratio",
        "haven_component",
        "trend_component",
        "vol_component",
        "contagion_penalty",
    ]
    if n == 0:
        return pd.DataFrame(columns=cols_out, index=idx)

    # Strictly causal alignment onto BTC clock (ffill carries ONLY past observations across gaps)
    btc_s = btc_close.astype(float)
    sp_s = sp500_close.reindex(idx).ffill().astype(float)
    gld_s = gold_close.reindex(idx).ffill().astype(float)

    r_btc = _safe_log_returns(btc_s)
    r_sp = _safe_log_returns(sp_s)
    r_gld = _safe_log_returns(gld_s)

    macro_score = np.zeros(n, dtype=float)
    risk_scale = np.full(n, 0.625, dtype=float)  # Exact neutral midpoint for warmup rows
    regime = [REGIME_NEUTRAL] * n
    eq_corr = np.full(n, np.nan, dtype=float)
    gold_ratio = np.full(n, np.nan, dtype=float)
    vol_ratio = np.full(n, np.nan, dtype=float)
    btc_sp_vr = np.full(n, np.nan, dtype=float)
    haven_comp = np.full(n, np.nan, dtype=float)
    trend_comp = np.full(n, np.nan, dtype=float)
    vol_comp = np.full(n, np.nan, dtype=float)
    contagion_pen = np.full(n, np.nan, dtype=float)

    min_obs = max(4, int(math.ceil(0.75 * win)))
    sqrt_ls = math.sqrt(float(ls))

    for i in range(win, n):
        rb_w = r_btc[i - win + 1 : i + 1]
        rs_w = r_sp[i - win + 1 : i + 1]
        rg_w = r_gld[i - win + 1 : i + 1]

        ok_all = np.isfinite(rb_w) & np.isfinite(rs_w) & np.isfinite(rg_w)
        if int(ok_all.sum()) < min_obs:
            continue

        rb_ok = rb_w[ok_all]
        rs_ok = rs_w[ok_all]
        rg_ok = rg_w[ok_all]

        # 1. Rolling equity-crypto correlation
        rho_eq = _sample_corr_1d(rb_ok, rs_ok)
        if not math.isfinite(rho_eq):
            rho_eq = 0.0

        # 2. Gold safe-haven bid ratio & risk-asset vs safe-haven component over short window Ls
        rb_s = rb_w[-ls:]
        rs_s = rs_w[-ls:]
        rg_s = rg_w[-ls:]
        cum_btc = float(np.nansum(rb_s))
        cum_sp = float(np.nansum(rs_s))
        cum_gld = float(np.nansum(rg_s))

        g_ratio = math.exp(max(-10.0, min(10.0, cum_gld - cum_sp)))
        spread_w = rg_ok - rs_ok
        std_spread = float(np.std(spread_w, ddof=1)) if len(spread_w) >= 2 else 0.0
        scale_spread = max(std_spread * sqrt_ls, 0.005)
        s_haven = math.tanh((cum_sp - cum_gld) / (1.5 * scale_spread))

        # 3. Equity & Crypto risk-asset trend component
        std_sp_long = float(np.std(rs_ok, ddof=1)) if len(rs_ok) >= 2 else 0.0
        std_btc_long = float(np.std(rb_ok, ddof=1)) if len(rb_ok) >= 2 else 0.0
        z_sp = cum_sp / max(std_sp_long * sqrt_ls, 0.004)
        z_btc = cum_btc / max(std_btc_long * sqrt_ls, 0.008)
        s_trend = math.tanh((0.55 * z_sp + 0.45 * z_btc) / 1.75)

        # 4. Short-to-long realized volatility expansion ratio & BTC/SP500 vol ratio
        rs_s_fin = rs_s[np.isfinite(rs_s)]
        rb_s_fin = rb_s[np.isfinite(rb_s)]
        std_sp_short = float(np.std(rs_s_fin, ddof=1)) if len(rs_s_fin) >= 2 else std_sp_long
        std_btc_short = float(np.std(rb_s_fin, ddof=1)) if len(rb_s_fin) >= 2 else std_btc_long
        vr_sp = (std_sp_short / std_sp_long) if std_sp_long > 1e-9 else 1.0
        vr_btc = (std_btc_short / std_btc_long) if std_btc_long > 1e-9 else 1.0
        vr = 0.5 * (vr_sp + vr_btc)
        s_vol = -math.tanh((vr - 1.05) / 0.45)

        # 5. Equity-crypto positive-correlation contagion penalty during equity/safe-haven stress
        eq_stress = max(0.0, -min(s_haven, math.tanh(z_sp / 1.5)))
        c_pen = max(0.0, rho_eq) * eq_stress

        raw = 0.45 * s_haven + 0.35 * s_trend + 0.20 * s_vol - 0.35 * c_pen
        score = max(-1.0, min(1.0, raw))
        r_scale = DEFAULT_RISK_SCALE_MIN + 0.375 * (score + 1.0)
        r_scale = max(DEFAULT_RISK_SCALE_MIN, min(DEFAULT_RISK_SCALE_MAX, r_scale))

        macro_score[i] = score
        risk_scale[i] = r_scale
        if score >= risk_on_threshold:
            regime[i] = REGIME_RISK_ON
        elif score <= risk_off_threshold:
            regime[i] = REGIME_RISK_OFF
        else:
            regime[i] = REGIME_NEUTRAL

        eq_corr[i] = rho_eq
        gold_ratio[i] = g_ratio
        vol_ratio[i] = vr
        btc_sp_vr[i] = (std_btc_long / std_sp_long) if std_sp_long > 1e-9 else float("nan")
        haven_comp[i] = s_haven
        trend_comp[i] = s_trend
        vol_comp[i] = s_vol
        contagion_pen[i] = c_pen

    return pd.DataFrame(
        {
            "macro_score": macro_score,
            "regime": regime,
            "risk_scale": risk_scale,
            "eq_crypto_corr": eq_corr,
            "gold_safe_haven_ratio": gold_ratio,
            "vol_ratio": vol_ratio,
            "btc_sp500_vol_ratio": btc_sp_vr,
            "haven_component": haven_comp,
            "trend_component": trend_comp,
            "vol_component": vol_comp,
            "contagion_penalty": contagion_pen,
        },
        index=idx,
    )


# ------------------------------------------------------------------------------------------------ Sleeve 1: Session Spillover
def compute_session_spillover_weights_causal(
    prices_df: pd.DataFrame,
    macro_df: pd.DataFrame,
    macro_regime_df: Optional[pd.DataFrame] = None,
    config: Optional[Union[MacroCrossAssetConfig, Mapping[str, Any]]] = None,
) -> pd.DataFrame:
    """Strictly causal 24/7 Crypto <-> HIP-3 TradFi (`xyz:SP500`, `xyz:NVDA`, `xyz:GOLD`) Session Spillover sleeve.

    Models weekend/overnight crypto (`BTC`/`ETH`) lead-lag price discovery into `LONDON` and `NY_RTH`
    opens while freezing new HIP-3 entries during thin `WEEKEND_CRYPTO_ONLY` and `AFTER_HOURS` windows.
    Emits dollar-neutral HIP-3 target weights bounded by `|w_i| <= max_coin` and `gross <= spillover_gross_budget`.
    """
    cfg = _resolve_config(config)
    _assert_monotonic_index(prices_df.index, "prices_df")
    idx = prices_df.index
    n = len(idx)

    macro_aligned = macro_df.reindex(idx).ffill()
    sp_col = _resolve_col_name(list(macro_aligned.columns), cfg.sp500_col, ("xyz:SP500", "SP500", "SPY"))
    gld_col = _resolve_col_name(list(macro_aligned.columns), cfg.gold_col, ("xyz:GOLD", "GOLD", "PAXG"))
    nvda_col = _resolve_col_name(list(macro_aligned.columns), cfg.nvda_col, ("xyz:NVDA", "NVDA"))

    eq_cols: List[str] = [c for c in (sp_col, nvda_col) if c is not None]
    trade_cols: List[str] = list(eq_cols)
    if gld_col is not None and gld_col not in trade_cols:
        trade_cols.append(gld_col)

    if n == 0 or not eq_cols or gld_col is None or cfg.spillover_gross_budget <= 0.0:
        return pd.DataFrame(0.0, index=idx, columns=trade_cols, dtype=float)

    btc_col = _resolve_col_name(list(prices_df.columns), cfg.btc_col, ("BTC", "BTCUSDT"))
    if btc_col is not None:
        btc_s = prices_df[btc_col].astype(float)
    else:
        btc_col_m = _resolve_col_name(list(macro_aligned.columns), cfg.btc_col, ("BTC", "BTCUSDT"))
        if btc_col_m is None:
            return pd.DataFrame(0.0, index=idx, columns=trade_cols, dtype=float)
        btc_s = macro_aligned[btc_col_m].astype(float)

    eth_col = _resolve_col_name(list(prices_df.columns), cfg.eth_col, ("ETH", "ETHUSDT"))
    if eth_col is not None:
        eth_s = prices_df[eth_col].astype(float)
    else:
        eth_col_m = _resolve_col_name(list(macro_aligned.columns), cfg.eth_col, ("ETH", "ETHUSDT"))
        eth_s = macro_aligned[eth_col_m].astype(float) if eth_col_m is not None else None

    r_btc = _safe_log_returns(btc_s)
    if eth_s is not None:
        r_eth = _safe_log_returns(eth_s)
        both_ok = np.isfinite(r_btc) & np.isfinite(r_eth)
        r_anchor = np.where(both_ok, 0.65 * r_btc + 0.35 * r_eth, r_btc)
    else:
        r_anchor = r_btc

    if macro_regime_df is None:
        macro_regime_df = compute_macro_regime_causal(
            btc_s,
            macro_aligned[sp_col],
            macro_aligned[gld_col],
            window=cfg.macro_window,
            short_window=cfg.macro_short_window,
            risk_on_threshold=cfg.risk_on_threshold,
            risk_off_threshold=cfg.risk_off_threshold,
        )
    else:
        macro_regime_df = macro_regime_df.reindex(idx)

    sessions = classify_utc_sessions(idx).to_numpy()
    eq_corr_arr = macro_regime_df["eq_crypto_corr"].to_numpy(dtype=float)
    risk_scale_arr = macro_regime_df["risk_scale"].fillna(0.625).to_numpy(dtype=float)

    r_eq = {c: _safe_log_returns(macro_aligned[c].astype(float)) for c in eq_cols}
    out = np.zeros((n, len(trade_cols)), dtype=float)
    col_pos = {c: j for j, c in enumerate(trade_cols)}
    gld_pos = col_pos[gld_col]

    win = int(cfg.spillover_window)
    off_anchor_cum = 0.0
    off_eq_cum = {c: 0.0 for c in eq_cols}
    off_bars = 0
    rth_bars = 0
    budget = min(float(cfg.max_gross), float(cfg.spillover_gross_budget))
    cap = float(cfg.max_coin)

    for i in range(n):
        sess = str(sessions[i])
        prev_sess = str(sessions[i - 1]) if i > 0 else ""

        # Strictly causal off-hours accumulator reset upon exiting NY_RTH;
        # continue accumulating returns during NY_RTH so the dislocation decays naturally once caught up
        if sess != SESSION_NY_RTH:
            if prev_sess == SESSION_NY_RTH:
                off_anchor_cum = 0.0
                for c in eq_cols:
                    off_eq_cum[c] = 0.0
                off_bars = 0
            rth_bars = 0
            if math.isfinite(r_anchor[i]):
                off_anchor_cum += float(r_anchor[i])
                off_bars += 1
            for c in eq_cols:
                rv = r_eq[c][i]
                if math.isfinite(rv):
                    off_eq_cum[c] += float(rv)
        else:
            rth_bars += 1
            if math.isfinite(r_anchor[i]):
                off_anchor_cum += float(r_anchor[i])
            for c in eq_cols:
                rv = r_eq[c][i]
                if math.isfinite(rv):
                    off_eq_cum[c] += float(rv)

        if i < win:
            continue
        if cfg.spillover_offhours_freeze and sess in OFFHOURS_SESSIONS:
            # Flat during thin weekend/after-hours sessions when HIP-3 equity oracle is stale
            continue

        rho_eq = float(eq_corr_arr[i]) if math.isfinite(eq_corr_arr[i]) else 0.0
        r_scale = max(DEFAULT_RISK_SCALE_MIN, min(DEFAULT_RISK_SCALE_MAX, float(risk_scale_arr[i])))
        if rho_eq < cfg.spillover_corr_min or off_bars <= 0:
            continue

        if sess == SESSION_NY_RTH:
            sess_mult = max(0.25, 1.0 - 0.12 * max(0, rth_bars - 1))
        elif sess == SESSION_LONDON:
            sess_mult = 0.75
        elif sess == SESSION_ASIA:
            sess_mult = 0.25
        else:
            sess_mult = 0.20

        ra_w = r_anchor[i - win + 1 : i + 1]
        raw_eq_w = np.zeros(len(eq_cols), dtype=float)
        corr_conf = min(1.0, max(0.0, rho_eq / 0.50))

        for j, c in enumerate(eq_cols):
            re_w = r_eq[c][i - win + 1 : i + 1]
            ok = np.isfinite(ra_w) & np.isfinite(re_w)
            if int(ok.sum()) < max(4, win // 2):
                continue
            ra_ok = ra_w[ok]
            re_ok = re_w[ok]
            ra_c = ra_ok - float(np.mean(ra_ok))
            re_c = re_ok - float(np.mean(re_ok))
            var_a = float(np.dot(ra_c, ra_c))
            beta_j = max(0.0, min(2.5, float(np.dot(ra_c, re_c) / var_a))) if var_a > 1e-18 else 0.5
            sig_j = float(np.std(re_ok, ddof=1)) if len(re_ok) >= 2 else 0.0

            disloc = beta_j * off_anchor_cum - off_eq_cum[c]
            denom = max(sig_j * math.sqrt(float(max(1, off_bars))), 0.004)
            z_lead = max(-3.0, min(3.0, disloc / denom))
            if abs(z_lead) < cfg.spillover_z_threshold:
                continue

            sig = math.tanh(z_lead / 1.5) * corr_conf * sess_mult
            # Dampen pro-cyclical long equity spillover in Risk-Off regimes
            if sig > 0.0:
                sig *= r_scale
            raw_eq_w[j] = sig * cap

        if float(np.sum(np.abs(raw_eq_w))) <= 1e-12:
            continue

        row = np.zeros(len(trade_cols), dtype=float)
        for j, c in enumerate(eq_cols):
            row[col_pos[c]] = raw_eq_w[j]
        # Pair net equity spillover leg oppositely against safe-haven xyz:GOLD (dollar neutral)
        row[gld_pos] = -float(np.sum(raw_eq_w))

        # Uniform rescaling strictly preserves dollar neutrality sum(row) == 0
        max_abs = float(np.max(np.abs(row)))
        if max_abs > cap and max_abs > 0.0:
            row = row * (cap / max_abs)
        eff_budget = budget * r_scale
        gross = float(np.sum(np.abs(row)))
        if gross > eff_budget and gross > 0.0:
            row = row * (eff_budget / gross)
        out[i] = row

    return pd.DataFrame(out, index=idx, columns=trade_cols, dtype=float)


# ------------------------------------------------------------------------------------------------ Sleeve 3: Breadth Rotation
def compute_breadth_rotation_weights_causal(
    prices_df: pd.DataFrame,
    funding_df: Optional[pd.DataFrame] = None,
    btc_col: str = "BTC",
    max_coin: float = DEFAULT_MAX_COIN,
    max_gross: float = DEFAULT_MAX_GROSS,
    config: Optional[Union[MacroCrossAssetConfig, Mapping[str, Any]]] = None,
    *,
    macro_risk_scale: Optional[pd.Series] = None,
) -> pd.DataFrame:
    """Strictly causal Altcoin Breadth & BTC-Dominance Rotation weights with funding-crowding brake.

    Uses strictly causal rolling advance-decline breadth thrust + relative-strength momentum vs. `btc_col`,
    gated by:
      1. **Funding-Crowding Brake:** Smoothly decays long alpha and tightens per-coin upper weight cap
         `ub_i -> 0.0` once trailing funding reaches `funding_hard_cap`, strictly refusing to chase
         hyper-crowded positive-funding tops (even after cross-sectional neutrality projection).
      2. **Macro Risk-Off Dampener:** Scales gross exposure and net-beta bound by `macro_risk_scale in [0.25, 1.0]`
         (explicitly passed, or inferred causally from embedded `btc_col`/`xyz:SP500`/`xyz:GOLD` if present).
      3. **Exact Hard Caps & Neutrality:** Enforces `sum_i w_i = 0` (when `dollar_neutral=True`),
         `|beta_t^T w_t| <= risk_scale_t * max_net_beta`, `|w_i| <= max_coin`, `sum_i |w_i| <= risk_scale_t * max_gross`.
    """
    cfg = _resolve_config(config)
    if not (math.isfinite(max_coin) and max_coin > 0.0):
        raise ValueError(f"max_coin must be finite positive, got {max_coin!r}")
    if not (math.isfinite(max_gross) and max_gross > 0.0):
        raise ValueError(f"max_gross must be finite positive, got {max_gross!r}")
    _assert_monotonic_index(prices_df.index, "prices_df")

    idx = prices_df.index
    cols = list(prices_df.columns)
    n_rows, n_cols = prices_df.shape
    out = np.zeros((n_rows, n_cols), dtype=float)
    if n_rows == 0 or n_cols < 2:
        return pd.DataFrame(out, index=idx, columns=cols, dtype=float)

    # Identify tradeable crypto columns (keep HIP-3 TradFi columns in Sleeve 1 unless all cols are HIP-3)
    non_hip3_ids = [j for j, c in enumerate(cols) if not is_hip3_symbol(str(c))]
    crypto_ids = non_hip3_ids if len(non_hip3_ids) >= 2 else list(range(n_cols))

    btc_resolved = _resolve_col_name([cols[j] for j in crypto_ids], btc_col, (btc_col, "BTC", "BTCUSDT"))
    btc_idx = cols.index(btc_resolved) if btc_resolved is not None else None

    # Resolve causal macro risk_scale dampener
    if macro_risk_scale is not None:
        rs_series = macro_risk_scale.reindex(idx).ffill().fillna(1.0).astype(float)
        risk_scale_arr = np.clip(rs_series.to_numpy(dtype=float), DEFAULT_RISK_SCALE_MIN, DEFAULT_RISK_SCALE_MAX)
    elif cfg.auto_macro_from_prices and btc_idx is not None:
        sp_in_p = _resolve_col_name(cols, cfg.sp500_col, ("xyz:SP500", "SP500", "SPY"))
        gld_in_p = _resolve_col_name(cols, cfg.gold_col, ("xyz:GOLD", "GOLD", "PAXG"))
        if sp_in_p is not None and gld_in_p is not None:
            m_df = compute_macro_regime_causal(
                prices_df[cols[btc_idx]],
                prices_df[sp_in_p],
                prices_df[gld_in_p],
                window=cfg.macro_window,
                short_window=cfg.macro_short_window,
                risk_on_threshold=cfg.risk_on_threshold,
                risk_off_threshold=cfg.risk_off_threshold,
            )
            risk_scale_arr = np.clip(
                m_df["risk_scale"].to_numpy(dtype=float),
                DEFAULT_RISK_SCALE_MIN,
                DEFAULT_RISK_SCALE_MAX,
            )
        else:
            risk_scale_arr = np.ones(n_rows, dtype=float)
    else:
        risk_scale_arr = np.ones(n_rows, dtype=float)

    p_arr = prices_df.to_numpy(dtype=float)
    p_valid = np.where(np.isfinite(p_arr) & (p_arr > 0.0), p_arr, np.nan)
    r_arr = _safe_simple_returns_matrix(prices_df)

    # Strictly causal funding alignment + optional publication lag
    if funding_df is not None:
        f_aligned = funding_df.reindex(index=idx, columns=cols).astype(float)
        if int(cfg.funding_lag) > 0:
            f_aligned = f_aligned.shift(int(cfg.funding_lag))
        f_mean_arr = f_aligned.rolling(int(cfg.funding_window), min_periods=1).mean().to_numpy(dtype=float)
    else:
        f_mean_arr = np.full((n_rows, n_cols), np.nan, dtype=float)

    mom_w = int(cfg.mom_window)
    vol_w = int(cfg.vol_window)
    br_w = int(cfg.breadth_window)
    br_sm = int(cfg.breadth_smooth)
    start_i = max(mom_w, vol_w, br_w)

    # Precompute strictly causal bar-by-bar breadth level (uses ONLY prices at t and t - br_w)
    raw_breadth = np.full(n_rows, np.nan, dtype=float)
    alt_ids = [j for j in crypto_ids if j != btc_idx]
    if not alt_ids:
        alt_ids = list(crypto_ids)

    for i in range(br_w, n_rows):
        p_now = p_valid[i, alt_ids]
        p_ago = p_valid[i - br_w, alt_ids]
        ok = np.isfinite(p_now) & np.isfinite(p_ago)
        if int(ok.sum()) < 1:
            continue
        r_alts = (p_now[ok] / p_ago[ok]) - 1.0
        b_adv = float(np.mean(r_alts > 0.0))
        if btc_idx is not None and math.isfinite(p_valid[i, btc_idx]) and math.isfinite(p_valid[i - br_w, btc_idx]):
            r_btc_b = (p_valid[i, btc_idx] / p_valid[i - br_w, btc_idx]) - 1.0
            b_alt = float(np.mean(r_alts > r_btc_b))
        else:
            b_alt = float(np.mean(r_alts > float(np.median(r_alts))))
        raw_breadth[i] = 2.0 * (0.50 * b_adv + 0.50 * b_alt) - 1.0

    # Strictly causal trailing smoothing & breadth thrust
    breadth_level = np.zeros(n_rows, dtype=float)
    breadth_thrust = np.zeros(n_rows, dtype=float)
    for i in range(br_w, n_rows):
        sl = raw_breadth[max(br_w, i - br_sm + 1) : i + 1]
        sl_ok = sl[np.isfinite(sl)]
        if len(sl_ok) > 0:
            breadth_level[i] = float(np.mean(sl_ok))
        prev_lvl = breadth_level[i - br_sm] if i - br_sm >= br_w else breadth_level[i]
        breadth_thrust[i] = max(-1.0, min(1.0, breadth_level[i] + 0.50 * (breadth_level[i] - prev_lvl)))

    major_names = {m.upper() for m in cfg.rotation_majors}
    if btc_resolved is not None:
        major_names.add(btc_resolved.upper())

    f_thresh = float(cfg.funding_crowd_threshold)
    f_hard = float(cfg.funding_hard_cap)
    f_span = max(1e-12, f_hard - f_thresh)
    cap = float(max_coin)
    gmax = float(max_gross)
    sqrt_mom = math.sqrt(float(mom_w))
    min_vol_obs = max(4, int(math.ceil(0.75 * vol_w)))

    for i in range(start_i, n_rows):
        # Extract strictly causal valid crypto columns at bar i
        r_slice = r_arr[i - vol_w + 1 : i + 1, crypto_ids]
        valid_local: List[int] = []
        valid_vols: List[float] = []
        valid_moms: List[float] = []

        for loc_k, col_j in enumerate(crypto_ids):
            if not (math.isfinite(p_valid[i, col_j]) and math.isfinite(p_valid[i - mom_w, col_j])):
                continue
            col_r = r_slice[:, loc_k]
            fin_r = col_r[np.isfinite(col_r)]
            if len(fin_r) < min_vol_obs:
                continue
            sd = float(np.std(fin_r, ddof=1))
            if not math.isfinite(sd) or sd <= 1e-12:
                continue
            valid_local.append(col_j)
            valid_vols.append(sd)
            valid_moms.append((p_valid[i, col_j] / p_valid[i - mom_w, col_j]) - 1.0)

        n_v = len(valid_local)
        if n_v < 2:
            continue

        valid_cols_arr = np.array(valid_local, dtype=int)
        vols = np.array(valid_vols, dtype=float)
        moms = np.array(valid_moms, dtype=float)

        # Causal rolling BTC anchor returns & betas over [i - vol_w + 1, i]
        mat_r = r_arr[i - vol_w + 1 : i + 1, valid_cols_arr]
        mat_r_clean = np.where(np.isfinite(mat_r), mat_r, 0.0)
        if btc_idx is not None and btc_idx in valid_local:
            btc_loc = valid_local.index(btc_idx)
            btc_r_vec = mat_r_clean[:, btc_loc]
            btc_mom = moms[btc_loc]
        elif btc_idx is not None and math.isfinite(p_valid[i, btc_idx]) and math.isfinite(p_valid[i - mom_w, btc_idx]):
            raw_b = r_arr[i - vol_w + 1 : i + 1, btc_idx]
            btc_r_vec = np.where(np.isfinite(raw_b), raw_b, 0.0)
            btc_mom = (p_valid[i, btc_idx] / p_valid[i - mom_w, btc_idx]) - 1.0
        else:
            btc_r_vec = np.mean(mat_r_clean, axis=1)
            btc_mom = float(np.mean(moms))

        btc_c = btc_r_vec - float(np.mean(btc_r_vec))
        var_btc = float(np.dot(btc_c, btc_c))
        if var_btc > 1e-18:
            mat_c = mat_r_clean - np.mean(mat_r_clean, axis=0, keepdims=True)
            covs = np.sum(btc_c[:, None] * mat_c, axis=0)
            betas = np.clip(covs / var_btc, -2.0, 4.0)
        else:
            betas = np.ones(n_v, dtype=float)
        if btc_idx is not None and btc_idx in valid_local:
            betas[valid_local.index(btc_idx)] = 1.0

        # Relative-strength momentum vs BTC
        rs_raw = (moms - btc_mom) / np.maximum(vols * sqrt_mom, 0.005)
        z_rs = _zscore_1d(rs_raw)

        # Breadth thrust & macro risk_scale -> defensive majors-vs-alts rotation blend
        r_scale = float(risk_scale_arr[i])
        b_th = float(breadth_thrust[i])
        psi = max(0.0, min(0.85, 0.50 * (1.0 - b_th) * (1.25 - 0.50 * r_scale)))

        z_beta = _zscore_1d(betas)
        defensive_tilt = np.array(
            [
                1.0 if str(cols[col_j]).upper() in major_names else -0.50 * float(z_beta[k])
                for k, col_j in enumerate(valid_local)
            ],
            dtype=float,
        )
        u_base = (1.0 - psi) * z_rs + psi * (0.50 * z_rs + 0.50 * defensive_tilt)

        # Dual Funding-Crowding Brake: alpha decay + asymmetric box cap tightening
        lb = np.full(n_v, -cap, dtype=float)
        ub = np.full(n_v, cap, dtype=float)
        u_gated = u_base.copy()

        for k, col_j in enumerate(valid_local):
            f_val = float(f_mean_arr[i, col_j])
            if not math.isfinite(f_val):
                continue
            if f_val > f_thresh:
                crowd_mult = max(0.0, min(1.0, (f_hard - f_val) / f_span))
                ub[k] = crowd_mult * cap
                if u_gated[k] > 0.0:
                    u_gated[k] *= crowd_mult
                if f_val >= f_hard:
                    excess = min(2.0, (f_val - f_hard) / max(f_hard, 1e-9))
                    u_gated[k] = min(u_gated[k], 0.0) - 0.75 * excess
            elif cfg.enable_short_crowd_brake and f_val < -f_thresh:
                short_mult = max(0.0, min(1.0, (f_hard + f_val) / f_span))
                lb[k] = -short_mult * cap
                if u_gated[k] < 0.0:
                    u_gated[k] *= short_mult

        raw_alpha = u_gated / np.maximum(vols, 0.005)
        eff_max_gross = gmax * r_scale
        eff_max_beta = float(cfg.max_net_beta) * r_scale
        target_gross = min(eff_max_gross, 0.85 * float(n_v) * cap * r_scale)

        w_bar = _project_dollar_neutral_beta_bounded_box(
            raw_alpha,
            betas,
            lb,
            ub,
            target_gross=target_gross,
            max_gross=eff_max_gross,
            max_net_beta=eff_max_beta,
            dollar_neutral=cfg.dollar_neutral,
        )
        out[i, valid_cols_arr] = w_bar

    return pd.DataFrame(out, index=idx, columns=cols, dtype=float)


# ------------------------------------------------------------------------------------------------ JSON Sanitization
def _sanitize_json_value(val: Any) -> Any:
    """Recursively coerce numpy/pandas scalars to strict RFC-8259 JSON-safe primitives (`NaN`/`Inf` -> `None`)."""
    if val is None or isinstance(val, (bool, str)):
        return val
    if isinstance(val, (np.bool_,)):
        return bool(val)
    if isinstance(val, (int, np.integer)):
        return int(val)
    if isinstance(val, (float, np.floating)):
        f = float(val)
        return f if math.isfinite(f) else None
    if isinstance(val, Mapping):
        return {str(k): _sanitize_json_value(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [_sanitize_json_value(v) for v in val]
    if isinstance(val, np.ndarray):
        return [_sanitize_json_value(v) for v in val.tolist()]
    if isinstance(val, (pd.Timestamp, datetime)):
        return _to_naive_utc_datetime(val).isoformat()
    return str(val)


def result_to_json_dict(result: Mapping[str, Any], include_timeseries: bool = False) -> Dict[str, Any]:
    """Convert a `simulate_macro_cross_asset` output dictionary into a strictly JSON-safe dict."""
    payload: Dict[str, Any] = {
        "summary": _sanitize_json_value(result.get("summary", {})),
        "session_attribution": _sanitize_json_value(result.get("session_attribution", {})),
    }
    if include_timeseries and isinstance(result.get("timeseries"), pd.DataFrame):
        ts_df: pd.DataFrame = result["timeseries"]
        records: List[Dict[str, Any]] = []
        for ts, row in ts_df.iterrows():
            rec = {"timestamp_utc": _sanitize_json_value(ts)}
            for k, v in row.items():
                rec[str(k)] = _sanitize_json_value(v)
            records.append(rec)
        payload["timeseries"] = records
    return payload


# ------------------------------------------------------------------------------------------------ Lagged Backtester
def _safe_sharpe(pnl: np.ndarray, bars_per_year: float) -> float:
    x = pnl[np.isfinite(pnl)]
    if len(x) < 2:
        return 0.0
    sd = float(np.std(x, ddof=1))
    if not math.isfinite(sd) or sd <= 1e-12:
        return 0.0
    return float(np.mean(x) / sd * math.sqrt(float(bars_per_year)))


def _safe_sortino(pnl: np.ndarray, bars_per_year: float) -> float:
    x = pnl[np.isfinite(pnl)]
    if len(x) < 2:
        return 0.0
    downside = x[x < 0.0]
    if len(downside) < 2:
        return 0.0
    dsd = float(np.sqrt(np.mean(downside ** 2)))
    if not math.isfinite(dsd) or dsd <= 1e-12:
        return 0.0
    return float(np.mean(x) / dsd * math.sqrt(float(bars_per_year)))


def simulate_macro_cross_asset(
    prices_df: pd.DataFrame,
    macro_df: pd.DataFrame,
    funding_df: Optional[pd.DataFrame] = None,
    config: Optional[Union[MacroCrossAssetConfig, Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Deterministic lagged multi-sleeve backtester (`weights(t)` executed at `t + 1`).

    Combines:
      - Sleeve 2 (`compute_macro_regime_causal`): Risk-On / Neutral / Risk-Off governor.
      - Sleeve 1 (`compute_session_spillover_weights_causal`): Crypto <-> HIP-3 TradFi session spillover.
      - Sleeve 3 (`compute_breadth_rotation_weights_causal`): Causal breadth & BTC-dominance rotation.

    Models distinct Hyperliquid crypto perp (`4.5 / 1.5 bp`) vs. HIP-3 TradFi growth (`0.9 / 0.3 bp`)
    and standard (`9.0 / 3.0 bp`) fee tiers, tiered spread slippage with off-hours HIP-3 widening,
    signed funding accrual (`funding_pnl = -held * funding`), UTC session attribution, and strictly
    JSON-safe summary statistics.
    """
    cfg = _resolve_config(config)
    _assert_monotonic_index(prices_df.index, "prices_df")
    if len(macro_df) > 1:
        _assert_monotonic_index(macro_df.index, "macro_df")

    idx = prices_df.index
    n_rows = len(idx)

    # Strictly causal alignment of macro_df onto prices_df UTC clock
    macro_aligned = macro_df.reindex(idx).ffill()

    # Resolve macro anchor series (BTC, xyz:SP500, xyz:GOLD)
    btc_col_p = _resolve_col_name(list(prices_df.columns), cfg.btc_col, ("BTC", "BTCUSDT"))
    btc_col_m = _resolve_col_name(list(macro_aligned.columns), cfg.btc_col, ("BTC", "BTCUSDT"))
    sp_col = _resolve_col_name(list(macro_aligned.columns), cfg.sp500_col, ("xyz:SP500", "SP500", "SPY"))
    if sp_col is None:
        sp_col_p = _resolve_col_name(list(prices_df.columns), cfg.sp500_col, ("xyz:SP500", "SP500", "SPY"))
        sp_series = prices_df[sp_col_p].astype(float) if sp_col_p is not None else None
    else:
        sp_series = macro_aligned[sp_col].astype(float)

    gld_col = _resolve_col_name(list(macro_aligned.columns), cfg.gold_col, ("xyz:GOLD", "GOLD", "PAXG"))
    if gld_col is None:
        gld_col_p = _resolve_col_name(list(prices_df.columns), cfg.gold_col, ("xyz:GOLD", "GOLD", "PAXG"))
        gld_series = prices_df[gld_col_p].astype(float) if gld_col_p is not None else None
    else:
        gld_series = macro_aligned[gld_col].astype(float)

    if btc_col_p is not None:
        btc_series = prices_df[btc_col_p].astype(float)
    elif btc_col_m is not None:
        btc_series = macro_aligned[btc_col_m].astype(float)
    else:
        raise ValueError(f"BTC anchor column {cfg.btc_col!r} not found in prices_df or macro_df")

    if sp_series is None or gld_series is None:
        raise ValueError(
            f"Macro series {cfg.sp500_col!r} and {cfg.gold_col!r} must exist in macro_df or prices_df"
        )

    # 1. Sleeve 2: Macro regime filter
    macro_regime = compute_macro_regime_causal(
        btc_series,
        sp_series,
        gld_series,
        window=cfg.macro_window,
        short_window=cfg.macro_short_window,
        risk_on_threshold=cfg.risk_on_threshold,
        risk_off_threshold=cfg.risk_off_threshold,
    )

    # 2. Sleeve 3: Breadth rotation sleeve
    if cfg.enable_breadth_sleeve and cfg.breadth_gross_budget > 0.0:
        w_breadth = compute_breadth_rotation_weights_causal(
            prices_df,
            funding_df=funding_df,
            btc_col=cfg.btc_col,
            max_coin=cfg.max_coin,
            max_gross=min(cfg.max_gross, cfg.breadth_gross_budget),
            config=cfg,
            macro_risk_scale=macro_regime["risk_scale"],
        )
    else:
        w_breadth = pd.DataFrame(0.0, index=idx, columns=prices_df.columns, dtype=float)

    # 3. Sleeve 1: Crypto <-> HIP-3 TradFi session spillover sleeve
    if cfg.enable_spillover_sleeve and cfg.spillover_gross_budget > 0.0:
        w_spillover = compute_session_spillover_weights_causal(
            prices_df,
            macro_aligned,
            macro_regime_df=macro_regime,
            config=cfg,
        )
    else:
        w_spillover = pd.DataFrame(index=idx, dtype=float)

    # Build unified tradeable price panel (deterministic column order, no duplicates)
    all_cols: List[str] = list(prices_df.columns)
    for c in w_spillover.columns:
        if c not in all_cols:
            all_cols.append(c)

    combined_prices = pd.DataFrame(index=idx, columns=all_cols, dtype=float)
    for c in all_cols:
        if c in prices_df.columns:
            combined_prices[c] = prices_df[c].astype(float)
        elif c in macro_aligned.columns:
            combined_prices[c] = macro_aligned[c].astype(float)

    w_raw = (
        w_breadth.reindex(index=idx, columns=all_cols).fillna(0.0)
        + w_spillover.reindex(index=idx, columns=all_cols).fillna(0.0)
    )
    weights = _enforce_combined_portfolio_caps(
        w_raw,
        max_coin=cfg.max_coin,
        max_gross=cfg.max_gross,
        dollar_neutral=cfg.dollar_neutral,
    )

    # Strictly lagged execution: weights(t) decided at bar t close are held during bar t + 1 + signal_lag
    held = weights.shift(1 + int(cfg.signal_lag)).fillna(0.0)
    turnover_df = held.diff().abs().fillna(held.abs())

    # Causal asset returns & signed funding panel
    rets_mat = _safe_simple_returns_matrix(combined_prices)
    rets_mat = np.where(np.isfinite(rets_mat), rets_mat, 0.0)
    if funding_df is not None:
        fund_mat = (
            funding_df.reindex(index=idx, columns=all_cols)
            .fillna(0.0)
            .to_numpy(dtype=float)
        )
        fund_mat = np.where(np.isfinite(fund_mat), fund_mat, 0.0)
    else:
        fund_mat = np.zeros((n_rows, len(all_cols)), dtype=float)

    sessions = classify_utc_sessions(idx)
    sess_arr = sessions.to_numpy()
    offhours_mask = np.isin(sess_arr, OFFHOURS_SESSIONS)

    # Distinct per-asset fee & slippage matrices (crypto vs HIP-3 TradFi)
    liquid_set = {m.upper() for m in cfg.liquid_majors}
    hip3_col_mask = np.array([is_hip3_symbol(c) for c in all_cols], dtype=bool)
    crypto_col_mask = ~hip3_col_mask

    fee_bp_vec = np.where(hip3_col_mask, cfg.hip3_fee_bp, cfg.crypto_fee_bp) * float(cfg.cost_mult)
    base_slip_vec = np.array(
        [
            cfg.hip3_slip_bp
            if is_hip3_symbol(c)
            else (cfg.crypto_slip_large_bp if str(c).upper() in liquid_set else cfg.crypto_slip_small_bp)
            for c in all_cols
        ],
        dtype=float,
    )
    slip_bp_mat = np.broadcast_to(base_slip_vec[None, :], (n_rows, len(all_cols))).copy()
    if np.any(hip3_col_mask) and np.any(offhours_mask):
        slip_bp_mat[np.ix_(offhours_mask, hip3_col_mask)] *= float(cfg.hip3_offhours_slip_mult)
    slip_bp_mat *= float(cfg.cost_mult)

    held_mat = held.to_numpy(dtype=float)
    turn_mat = turnover_df.to_numpy(dtype=float)

    price_pnl = np.sum(held_mat * rets_mat, axis=1)
    # Long pays positive funding, short receives (GROUND_TRUTH.md §1.1)
    funding_pnl = np.sum(-held_mat * fund_mat, axis=1)
    gross_pnl = price_pnl + funding_pnl

    fee_mat = turn_mat * (fee_bp_vec[None, :] / BP_DIVISOR)
    slip_mat = turn_mat * (slip_bp_mat / BP_DIVISOR)

    crypto_fee_cost = np.sum(fee_mat[:, crypto_col_mask], axis=1) if np.any(crypto_col_mask) else np.zeros(n_rows)
    hip3_fee_cost = np.sum(fee_mat[:, hip3_col_mask], axis=1) if np.any(hip3_col_mask) else np.zeros(n_rows)
    fee_cost = crypto_fee_cost + hip3_fee_cost

    crypto_slip_cost = np.sum(slip_mat[:, crypto_col_mask], axis=1) if np.any(crypto_col_mask) else np.zeros(n_rows)
    hip3_slip_cost = np.sum(slip_mat[:, hip3_col_mask], axis=1) if np.any(hip3_col_mask) else np.zeros(n_rows)
    slip_cost = crypto_slip_cost + hip3_slip_cost

    total_cost = fee_cost + slip_cost
    net_pnl = gross_pnl - total_cost

    # Compounded equity & drawdown curve (floor at 1e-6 to avoid negative/NaN equity on extreme synthetic shocks)
    equity = np.ones(n_rows, dtype=float)
    peak = 1.0
    drawdown = np.zeros(n_rows, dtype=float)
    cur_eq = 1.0
    for i in range(n_rows):
        cur_eq = max(1e-6, cur_eq * (1.0 + float(net_pnl[i])))
        equity[i] = cur_eq
        if cur_eq > peak:
            peak = cur_eq
        drawdown[i] = (cur_eq / peak) - 1.0

    gross_exp = np.sum(np.abs(held_mat), axis=1)
    crypto_gross = np.sum(np.abs(held_mat[:, crypto_col_mask]), axis=1) if np.any(crypto_col_mask) else np.zeros(n_rows)
    hip3_gross = np.sum(np.abs(held_mat[:, hip3_col_mask]), axis=1) if np.any(hip3_col_mask) else np.zeros(n_rows)
    net_exp = np.sum(held_mat, axis=1)
    bar_turnover = np.sum(turn_mat, axis=1)
    crypto_turnover = np.sum(turn_mat[:, crypto_col_mask], axis=1) if np.any(crypto_col_mask) else np.zeros(n_rows)
    hip3_turnover = np.sum(turn_mat[:, hip3_col_mask], axis=1) if np.any(hip3_col_mask) else np.zeros(n_rows)

    timeseries = pd.DataFrame(
        {
            "session": sessions,
            "macro_score": macro_regime["macro_score"].to_numpy(dtype=float),
            "macro_regime": macro_regime["regime"].to_numpy(),
            "risk_scale": macro_regime["risk_scale"].to_numpy(dtype=float),
            "price_pnl": price_pnl,
            "funding_pnl": funding_pnl,
            "gross_pnl": gross_pnl,
            "crypto_fee_cost": crypto_fee_cost,
            "hip3_fee_cost": hip3_fee_cost,
            "fee_cost": fee_cost,
            "crypto_slip_cost": crypto_slip_cost,
            "hip3_slip_cost": hip3_slip_cost,
            "slip_cost": slip_cost,
            "total_cost": total_cost,
            "net_pnl": net_pnl,
            "equity": equity,
            "drawdown": drawdown,
            "gross_exposure": gross_exp,
            "crypto_gross": crypto_gross,
            "hip3_gross": hip3_gross,
            "net_exposure": net_exp,
            "turnover": bar_turnover,
            "crypto_turnover": crypto_turnover,
            "hip3_turnover": hip3_turnover,
        },
        index=idx,
    )

    # Per-session attribution across all 5 UTC sessions
    session_attribution: Dict[str, Dict[str, Any]] = {}
    for s_tag in ALL_SESSIONS:
        m = sess_arr == s_tag
        cnt = int(m.sum())
        if cnt == 0:
            session_attribution[s_tag] = {
                "bars": 0,
                "active_bars": 0,
                "price_pnl": 0.0,
                "funding_pnl": 0.0,
                "gross_pnl": 0.0,
                "fee_cost": 0.0,
                "slip_cost": 0.0,
                "total_cost": 0.0,
                "net_pnl": 0.0,
                "avg_gross_exposure": 0.0,
                "turnover": 0.0,
                "hit_rate": 0.0,
            }
            continue
        act_m = m & (gross_exp > 1e-12)
        act_cnt = int(act_m.sum())
        hit = float(np.mean(net_pnl[act_m] > 0.0)) if act_cnt > 0 else 0.0
        session_attribution[s_tag] = {
            "bars": cnt,
            "active_bars": act_cnt,
            "price_pnl": float(np.sum(price_pnl[m])),
            "funding_pnl": float(np.sum(funding_pnl[m])),
            "gross_pnl": float(np.sum(gross_pnl[m])),
            "fee_cost": float(np.sum(fee_cost[m])),
            "slip_cost": float(np.sum(slip_cost[m])),
            "total_cost": float(np.sum(total_cost[m])),
            "net_pnl": float(np.sum(net_pnl[m])),
            "avg_gross_exposure": float(np.mean(gross_exp[m])),
            "turnover": float(np.sum(bar_turnover[m])),
            "hit_rate": hit,
        }

    # Aggregate JSON-safe summary statistics
    active_mask = gross_exp > 1e-12
    n_active = int(active_mask.sum())
    wins = float(np.sum(net_pnl[net_pnl > 0.0]))
    losses = float(-np.sum(net_pnl[net_pnl < 0.0]))
    profit_factor = (wins / losses) if losses > 1e-12 else (float("inf") if wins > 0.0 else 0.0)
    total_return = float(equity[-1] - 1.0) if n_rows > 0 else 0.0
    ann_return = (
        float((equity[-1] ** (cfg.bars_per_year / float(n_rows))) - 1.0)
        if (n_rows > 0 and equity[-1] > 0.0)
        else 0.0
    )
    ann_vol = (
        float(np.std(net_pnl, ddof=1) * math.sqrt(cfg.bars_per_year))
        if n_rows >= 2
        else 0.0
    )
    max_dd = float(abs(np.min(drawdown))) if n_rows > 0 else 0.0
    calmar = (ann_return / max_dd) if max_dd > 1e-12 else 0.0
    rs_vals = macro_regime["risk_scale"].to_numpy(dtype=float)
    reg_vals = macro_regime["regime"].to_numpy()

    raw_summary: Dict[str, Any] = {
        "n_bars": n_rows,
        "active_bars": n_active,
        "bars_per_year": float(cfg.bars_per_year),
        "hip3_fee_tier": cfg.hip3_fee_tier,
        "execution_mode": cfg.execution_mode,
        "crypto_fee_bp": float(cfg.crypto_fee_bp),
        "hip3_fee_bp": float(cfg.hip3_fee_bp),
        "cost_mult": float(cfg.cost_mult),
        "signal_lag": int(cfg.signal_lag),
        "total_return": total_return,
        "ann_return": ann_return,
        "ann_vol": ann_vol,
        "gross_sharpe": _safe_sharpe(gross_pnl, cfg.bars_per_year),
        "net_sharpe": _safe_sharpe(net_pnl, cfg.bars_per_year),
        "sortino": _safe_sortino(net_pnl, cfg.bars_per_year),
        "profit_factor": profit_factor if math.isfinite(profit_factor) else None,
        "max_drawdown": max_dd,
        "calmar": calmar,
        "hit_rate": float(np.mean(net_pnl[active_mask] > 0.0)) if n_active > 0 else 0.0,
        "total_price_pnl": float(np.sum(price_pnl)),
        "total_funding_pnl": float(np.sum(funding_pnl)),
        "total_gross_pnl": float(np.sum(gross_pnl)),
        "crypto_fee_cost": float(np.sum(crypto_fee_cost)),
        "hip3_fee_cost": float(np.sum(hip3_fee_cost)),
        "total_fee_cost": float(np.sum(fee_cost)),
        "crypto_slip_cost": float(np.sum(crypto_slip_cost)),
        "hip3_slip_cost": float(np.sum(hip3_slip_cost)),
        "total_slip_cost": float(np.sum(slip_cost)),
        "total_cost": float(np.sum(total_cost)),
        "total_net_pnl": float(np.sum(net_pnl)),
        "avg_gross_exposure": float(np.mean(gross_exp)) if n_rows > 0 else 0.0,
        "max_gross_exposure": float(np.max(gross_exp)) if n_rows > 0 else 0.0,
        "max_abs_net_exposure": float(np.max(np.abs(net_exp))) if n_rows > 0 else 0.0,
        "max_abs_coin_weight": float(np.max(np.abs(weights.to_numpy(dtype=float)))) if n_rows > 0 and len(all_cols) > 0 else 0.0,
        "total_turnover": float(np.sum(bar_turnover)),
        "crypto_turnover": float(np.sum(crypto_turnover)),
        "hip3_turnover": float(np.sum(hip3_turnover)),
        "avg_turnover_per_bar": float(np.mean(bar_turnover)) if n_rows > 0 else 0.0,
        "avg_risk_scale": float(np.mean(rs_vals)) if n_rows > 0 else 0.625,
        "min_risk_scale": float(np.min(rs_vals)) if n_rows > 0 else 0.625,
        "max_risk_scale": float(np.max(rs_vals)) if n_rows > 0 else 0.625,
        "regime_counts": {
            REGIME_RISK_ON: int(np.sum(reg_vals == REGIME_RISK_ON)),
            REGIME_NEUTRAL: int(np.sum(reg_vals == REGIME_NEUTRAL)),
            REGIME_RISK_OFF: int(np.sum(reg_vals == REGIME_RISK_OFF)),
        },
        "session_attribution": session_attribution,
    }

    return {
        "timeseries": timeseries,
        "weights": weights,
        "held_weights": held,
        "macro_regime": macro_regime,
        "session_attribution": _sanitize_json_value(session_attribution),
        "summary": _sanitize_json_value(raw_summary),
    }


# ------------------------------------------------------------------------------------------------ Wave 30-B Mesh Hooks
_VALID_MESH_ACTION_MODES: Tuple[str, ...] = ("NORMAL", "REDUCE_ONLY", "HALT", "FLATTEN")


def condition_macro_risk_scale_with_mesh(
    macro_regime_df: pd.DataFrame,
    *,
    event_entropy_score: float = 0.0,
    pre_event_tail_alert: bool = False,
    yield_diff_bp: float = 0.0,
    box_stress_mult: float = 1.0,
    action_mode: str = "NORMAL",
    event_entropy_series: Optional[pd.Series] = None,
) -> pd.DataFrame:
    """Opt-in Wave 30-B causal hook: condition macro `risk_scale` with event entropy & rate differentials.

    Strictly causal bar-by-bar transformation (reads ONLY current bar `t`, zero lookahead).
    `REDUCE_ONLY`, `HALT`, and `FLATTEN` always flag `reduce_only_exempt=True` so risk
    reductions are never blocked.
    """
    if action_mode not in _VALID_MESH_ACTION_MODES:
        raise ValueError(f"Unsupported action_mode: {action_mode!r}")
    if not isinstance(pre_event_tail_alert, bool):
        raise ValueError("pre_event_tail_alert must be bool")
    if isinstance(event_entropy_score, bool) or not math.isfinite(float(event_entropy_score)):
        raise ValueError("event_entropy_score must be finite")
    if isinstance(yield_diff_bp, bool) or not math.isfinite(float(yield_diff_bp)):
        raise ValueError("yield_diff_bp must be finite")
    if isinstance(box_stress_mult, bool) or not math.isfinite(float(box_stress_mult)):
        raise ValueError("box_stress_mult must be finite")

    ent_scalar = float(event_entropy_score)
    if not (0.0 <= ent_scalar <= 1.0):
        raise ValueError(f"event_entropy_score must be in [0, 1], got {ent_scalar!r}")
    b_mult = max(0.0, min(1.0, float(box_stress_mult)))
    yd_bp = float(yield_diff_bp)

    if "risk_scale" not in macro_regime_df.columns:
        raise ValueError("macro_regime_df must include 'risk_scale'")
    _assert_monotonic_index(macro_regime_df.index, "macro_regime_df")

    out = macro_regime_df.copy()
    n = len(out)
    if n == 0:
        out["mesh_multiplier"] = pd.Series(dtype=float, index=out.index)
        out["conditioned_risk_scale"] = pd.Series(dtype=float, index=out.index)
        out["mesh_regime"] = pd.Series(dtype="object", index=out.index)
        out["reduce_only_exempt"] = pd.Series(dtype=bool, index=out.index)
        return out

    base_rs = np.clip(
        out["risk_scale"].fillna(0.625).to_numpy(dtype=float),
        DEFAULT_RISK_SCALE_MIN,
        DEFAULT_RISK_SCALE_MAX,
    )
    if event_entropy_series is not None:
        ent_s = event_entropy_series.reindex(out.index).ffill().fillna(ent_scalar).to_numpy(dtype=float)
        if not np.all(np.isfinite(ent_s)):
            raise ValueError("event_entropy_series contains non-finite values")
        ent_arr = np.clip(ent_s, 0.0, 1.0)
    else:
        ent_arr = np.full(n, ent_scalar, dtype=float)

    mult_arr = np.ones(n, dtype=float)
    cond_arr = np.zeros(n, dtype=float)
    reg_labels: List[str] = []

    for i in range(n):
        e_i = float(ent_arr[i])
        alert_i = pre_event_tail_alert or (e_i >= 0.65)
        if action_mode in ("HALT", "FLATTEN"):
            mult_arr[i] = 0.0
            cond_arr[i] = 0.0
            reg_labels.append(f"MESH_{action_mode}")
            continue
        if alert_i:
            ev_damp = 0.50
            carry_tilt = 1.0
            lbl = "MESH_PRE_EVENT_DERISK"
        elif b_mult < 0.999:
            ev_damp = max(0.55, 1.0 - 0.35 * e_i)
            carry_tilt = 1.0
            lbl = "MESH_BOX_STRESS_DERISK"
        else:
            ev_damp = max(0.65, 1.0 - 0.35 * e_i)
            if e_i < 0.45 and yd_bp >= 50.0:
                carry_tilt = 1.0 + min(0.15, yd_bp / 1000.0)
                lbl = "MESH_CALM_HIGH_CARRY"
            elif yd_bp < -100.0:
                carry_tilt = max(0.75, 1.0 + yd_bp / 1000.0)
                lbl = "MESH_ADVERSE_CARRY_DAMPEN"
            else:
                carry_tilt = 1.0
                lbl = "MESH_NORMAL"
        m_i = max(0.0, min(1.15, ev_damp * b_mult * carry_tilt))
        mult_arr[i] = m_i
        cond_arr[i] = max(0.0, min(DEFAULT_RISK_SCALE_MAX, float(base_rs[i]) * m_i))
        reg_labels.append(lbl)

    out["mesh_multiplier"] = mult_arr
    out["conditioned_risk_scale"] = cond_arr
    out["mesh_regime"] = reg_labels
    out["reduce_only_exempt"] = True
    return out


def apply_mesh_conditioning_to_weights(
    weights_df: pd.DataFrame,
    conditioned_scale: Union[float, pd.Series],
    *,
    max_coin: float = DEFAULT_MAX_COIN,
    max_gross: float = DEFAULT_MAX_GROSS,
    dollar_neutral: bool = True,
    current_weights: Optional[pd.DataFrame] = None,
    action_mode: str = "NORMAL",
) -> pd.DataFrame:
    """Opt-in Wave 30-B weight conditioner preserving neutrality, caps, and reduce-only exemptions."""
    if action_mode not in _VALID_MESH_ACTION_MODES:
        raise ValueError(f"Unsupported action_mode: {action_mode!r}")
    _assert_monotonic_index(weights_df.index, "weights_df")
    if len(weights_df) == 0 or weights_df.shape[1] == 0:
        return weights_df.copy()

    if action_mode == "FLATTEN":
        return pd.DataFrame(0.0, index=weights_df.index, columns=weights_df.columns, dtype=float)

    if isinstance(conditioned_scale, pd.Series):
        sc = conditioned_scale.reindex(weights_df.index).ffill().fillna(0.0).to_numpy(dtype=float)
        if not np.all(np.isfinite(sc)):
            raise ValueError("conditioned_scale contains non-finite values")
        sc = np.clip(sc, 0.0, 1.0)
    else:
        if isinstance(conditioned_scale, bool) or not math.isfinite(float(conditioned_scale)):
            raise ValueError("conditioned_scale must be finite")
        sc = np.full(len(weights_df), max(0.0, min(1.0, float(conditioned_scale))), dtype=float)

    w_arr = weights_df.to_numpy(dtype=float) * sc[:, None]
    if action_mode in ("REDUCE_ONLY", "HALT"):
        if current_weights is None:
            w_arr = np.zeros_like(w_arr)
        else:
            cur = current_weights.reindex(index=weights_df.index, columns=weights_df.columns).fillna(0.0).to_numpy(dtype=float)
            if action_mode == "HALT":
                # Risk reductions toward 0 are always permitted; block any risk addition.
                w_arr = np.where(
                    (np.sign(w_arr) == np.sign(cur)) & (np.abs(w_arr) <= np.abs(cur)),
                    w_arr,
                    0.0,
                )
            else:
                w_arr = np.where(
                    (w_arr == 0.0) | ((np.sign(w_arr) == np.sign(cur)) & (np.abs(w_arr) <= np.abs(cur))),
                    w_arr,
                    cur,
                )

    scaled_df = pd.DataFrame(w_arr, index=weights_df.index, columns=weights_df.columns, dtype=float)
    return _enforce_combined_portfolio_caps(
        scaled_df,
        max_coin=max_coin,
        max_gross=max_gross,
        dollar_neutral=dollar_neutral,
    )
