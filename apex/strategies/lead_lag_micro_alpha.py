"""Cross-Exchange Price-Discovery Lead-Lag Micro-Alpha & Colocation Latency Threshold Simulator.

Why (docs/pending/STRAT_LEAD_LAG_MICRO_ALPHA.md; docs/GROUND_TRUTH.md §0, §1, §3, §5, §6):
  - Price discovery across perpetual venues (e.g., Binance USD-M leading Hyperliquid, Bybit,
    OKX, Intafaced, or Tier-2 CCXT venues) occurs asynchronously on irregular millisecond
    tick streams. Synchronous binning introduces Epps-effect downward bias and smears
    sub-second lead-lag structure.
  - This module provides four strictly causal, pure-computation components:
      1. `hayashi_yoshida_lag_profile`: exact asynchronous Hayashi-Yoshida (2005) /
         Hoffmann-Rosenbaum-Yoshida (2013) cross-covariance & cross-correlation lag profile
         plus HRY Lead-Lag Ratio in O(n_X log n_Y) without synchronous-binning bias.
      2. `compute_price_discovery_share`: causal bivariate VECM Gonzalo-Granger Component
         Share and closed-form Hasbrouck (1995) Information Share bounds & midpoint.
      3. `detect_lead_lag_signal_causal`: strictly causal (`recv_ms <= now_recv_ms`)
         dislocation detector outputting taker direction (`LONG_FOLLOWER`, `SHORT_FOLLOWER`,
         `FLAT`), dislocation bps, and an asymmetric Defensive Maker Lead-Lag Quote-Pull
         signal for Intafaced House MM / passive market makers.
      4. `simulate_latency_frontier`: deterministic replay modeling Market-Data Reception
         Latency (`md_delay_ms`) + Order-Flight RTT (`rtt_ms`) + Matching Engine Latency
         (`match_ms`), executing every order strictly against the actual follower L2
         orderbook standing at `arrival_ms = decision_recv_ms + rtt_ms/2 + match_ms`
         (NEVER at decision-time prices or mid), charging exact taker fees + spread
         crossing + L2 depth impact + exit cost, and solving for the exact Breakeven
         Latency Threshold (`max_viable_rtt_ms`) separating Tokyo VPS colocation (~5-15 ms)
         from residential PCs (~120-250 ms).

Pure causal Python (stdlib + numpy only). ZERO network calls, ZERO disk I/O, ZERO signing.
"""
from __future__ import annotations

import bisect
from dataclasses import dataclass
import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple, Union

import numpy as np

PAPER_SHADOW_ONLY: bool = True
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
WAVE33_INFRA_UPGRADED: bool = True

# ---------------------------------------------------------------------------
# Venue microstructure constants (docs/GROUND_TRUTH.md §1.1, §1.2)
# ---------------------------------------------------------------------------

BP_DIVISOR = 10_000.0
MIN_ORDER_USD = 10.0  # GROUND_TRUTH.md §1.1: $10 Hyperliquid minimum order notional

DEFAULT_HL_TAKER_FEE_BP = 4.5  # Hyperliquid perp base taker fee (bp)
DEFAULT_HL_MAKER_FEE_BP = 1.5  # Hyperliquid perp base maker fee (bp)
DEFAULT_INTAFACED_MAKER_FEE_BP = 0.0
DEFAULT_MAX_SLIPPAGE_BP = 50.0  # 0.5% IOC band (MAX_SLIPPAGE = "0.005")
DEFAULT_THIN_BOOK_PENALTY_BP = 10.0

DEFAULT_LAG_GRID_MS: Tuple[int, ...] = (-500, -200, -100, -50, 0, 50, 100, 200, 500)
DEFAULT_RTT_GRID_MS: Tuple[int, ...] = (2, 10, 25, 50, 100, 200)

TOKYO_VPS_RTT_BAND_MS: Tuple[float, float] = (5.0, 15.0)
RESIDENTIAL_PC_RTT_BAND_MS: Tuple[float, float] = (120.0, 250.0)

_EPS = 1e-12
_MAX_LLR_FINITE = 1_000_000.0


# ---------------------------------------------------------------------------
# JSON-safety & numeric helpers
# ---------------------------------------------------------------------------


def _is_finite_pos(x: Any) -> bool:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return False
    return math.isfinite(v) and v > 0.0


def _safe_float(x: Any, default: float = 0.0) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(v):
        return float(default)
    return float(v)


def _safe_int(x: Any, default: int = 0) -> int:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return int(default)
    if not math.isfinite(v):
        return int(default)
    return int(round(v))


# ---------------------------------------------------------------------------
# Immutable market data & configuration dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TickEvent:
    """Single asynchronous tick event with explicit exchange and receipt clocks.

    Clock domains (GROUND_TRUTH.md §0.2):
      - `event_ms`: exchange event timestamp (epoch UTC ms).
      - `recv_ms`: local reception timestamp (epoch UTC ms); governs causal visibility.
    """

    event_ms: int
    recv_ms: int
    price: float
    size: float = 0.0
    side: int = 0  # +1 buy aggressor, -1 sell aggressor, 0 quote/mid/unknown
    venue: str = ""
    symbol: str = ""
    tid: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "event_ms": int(self.event_ms),
            "recv_ms": int(self.recv_ms),
            "price": _safe_float(self.price),
            "size": _safe_float(self.size),
            "side": int(self.side),
            "venue": str(self.venue),
            "symbol": str(self.symbol),
            "tid": None if self.tid is None else int(self.tid),
        }


@dataclass(frozen=True)
class BookSnapshot:
    """Multi-level L2 orderbook snapshot with explicit exchange and receipt clocks.

    Levels are tuples of `(price, size)` in base asset units:
      - `bids`: ordered highest-to-lowest price (best bid at index 0).
      - `asks`: ordered lowest-to-highest price (best ask at index 0).
    """

    event_ms: int
    recv_ms: int
    bids: Tuple[Tuple[float, float], ...]
    asks: Tuple[Tuple[float, float], ...]
    venue: str = ""
    symbol: str = ""

    @property
    def is_valid(self) -> bool:
        if not self.bids or not self.asks:
            return False
        prev_bid = math.inf
        for px, sz in self.bids:
            if not (_is_finite_pos(px) and _is_finite_pos(sz)):
                return False
            px_f = float(px)
            if px_f > prev_bid + _EPS:
                return False
            prev_bid = px_f
        prev_ask = -math.inf
        for px, sz in self.asks:
            if not (_is_finite_pos(px) and _is_finite_pos(sz)):
                return False
            px_f = float(px)
            if px_f < prev_ask - _EPS:
                return False
            prev_ask = px_f
        return float(self.bids[0][0]) < float(self.asks[0][0])

    @property
    def best_bid(self) -> float:
        return float(self.bids[0][0]) if self.bids else 0.0

    @property
    def best_ask(self) -> float:
        return float(self.asks[0][0]) if self.asks else 0.0

    @property
    def best_bid_sz(self) -> float:
        return float(self.bids[0][1]) if self.bids else 0.0

    @property
    def best_ask_sz(self) -> float:
        return float(self.asks[0][1]) if self.asks else 0.0

    @property
    def mid(self) -> float:
        if not self.bids or not self.asks:
            return 0.0
        return 0.5 * (float(self.bids[0][0]) + float(self.asks[0][0]))

    @property
    def spread(self) -> float:
        if not self.bids or not self.asks:
            return 0.0
        return float(self.asks[0][0]) - float(self.bids[0][0])

    @property
    def spread_bp(self) -> float:
        m = self.mid
        if m <= 0.0:
            return 0.0
        return (self.spread / m) * BP_DIVISOR

    @property
    def half_spread_bp(self) -> float:
        return 0.5 * self.spread_bp

    def to_dict(self) -> Dict[str, Any]:
        return {
            "event_ms": int(self.event_ms),
            "recv_ms": int(self.recv_ms),
            "bids": [[_safe_float(px), _safe_float(sz)] for px, sz in self.bids],
            "asks": [[_safe_float(px), _safe_float(sz)] for px, sz in self.asks],
            "venue": str(self.venue),
            "symbol": str(self.symbol),
        }


@dataclass(frozen=True)
class LatencyFrontierConfig:
    """Configuration for deterministic colocation latency frontier replay."""

    threshold_bp: float = 8.0
    max_quote_age_ms: float = 500.0
    md_delay_ms: float = 0.0
    match_ms: float = 0.0
    hold_ms: float = 500.0
    cooldown_ms: float = 200.0
    max_slippage_bp: float = DEFAULT_MAX_SLIPPAGE_BP
    exit_taker_fee_bp: Optional[float] = None  # Defaults to `taker_fee_bp`
    thin_book_penalty_bp: float = DEFAULT_THIN_BOOK_PENALTY_BP
    basis_offset_bp: float = 0.0
    maker_pull_threshold_bp: Optional[float] = None
    leader_window_ms: float = 500.0
    couple_md_delay_to_rtt: bool = False
    require_cross_touch: bool = True
    min_order_usd: float = MIN_ORDER_USD
    include_trades: bool = True

    @classmethod
    def from_obj(
        cls, config: Optional[Union["LatencyFrontierConfig", Mapping[str, Any]]]
    ) -> "LatencyFrontierConfig":
        if config is None:
            return cls()
        if isinstance(config, cls):
            return config
        if isinstance(config, Mapping):
            valid_fields = set(cls.__dataclass_fields__.keys())
            unknown = set(config.keys()) - valid_fields
            if unknown:
                raise ValueError(f"Unknown LatencyFrontierConfig keys: {sorted(unknown)}")
            return cls(**dict(config))
        raise TypeError(f"Unsupported config type: {type(config).__name__}")


# ---------------------------------------------------------------------------
# Internal tick-series preparation (strict replay dedup & positive intervals)
# ---------------------------------------------------------------------------


def _extract_clean_series(
    ticks: Sequence[TickEvent],
    clock: str = "event_ms",
) -> Tuple[np.ndarray, np.ndarray]:
    """Extract strictly increasing timestamps (ms) and log-prices from ticks.

    - Deduplicates non-None `tid` in arrival order (GROUND_TRUTH.md §3).
    - Drops non-finite or non-positive prices.
    - Coalesces same-millisecond prints to the terminal print so every
      Hayashi-Yoshida interval `(t[i-1], t[i]]` has strictly positive length.
    """
    if clock not in ("event_ms", "recv_ms"):
        raise ValueError(f"clock must be 'event_ms' or 'recv_ms', got {clock!r}")

    seen_tids: Set[int] = set()
    rows: List[Tuple[int, int, float]] = []
    for idx, tick in enumerate(ticks):
        if tick.tid is not None:
            tid_int = int(tick.tid)
            if tid_int in seen_tids:
                continue
            seen_tids.add(tid_int)
        if not _is_finite_pos(tick.price):
            continue
        ts_val = int(tick.event_ms) if clock == "event_ms" else int(tick.recv_ms)
        rows.append((ts_val, idx, float(tick.price)))

    if not rows:
        return np.empty(0, dtype=np.int64), np.empty(0, dtype=np.float64)

    rows.sort(key=lambda item: (item[0], item[1]))

    ts_list: List[int] = []
    px_list: List[float] = []
    for ts_val, _, px in rows:
        if ts_list and ts_val == ts_list[-1]:
            px_list[-1] = px
        else:
            ts_list.append(ts_val)
            px_list.append(px)

    ts_arr = np.asarray(ts_list, dtype=np.int64)
    log_px = np.log(np.asarray(px_list, dtype=np.float64))
    return ts_arr, log_px


# ---------------------------------------------------------------------------
# 1. Exact Asynchronous Hayashi-Yoshida Lag-Profile Estimator
# ---------------------------------------------------------------------------


def hayashi_yoshida_lag_profile(
    leader_ticks: Sequence[TickEvent],
    follower_ticks: Sequence[TickEvent],
    lag_grid_ms: Sequence[int] = DEFAULT_LAG_GRID_MS,
    *,
    clock: str = "event_ms",
    min_overlap_pairs: int = 5,
    direction_corr_floor: float = 0.05,
) -> Dict[str, Any]:
    """Compute exact asynchronous Hayashi-Yoshida cross-correlation across lags.

    Sign convention:
      - `lag_ms > 0`: Leader moves FIRST and Follower reacts `lag_ms` later
        (`(t^X_{i-1} + lag_ms, t^X_i + lag_ms]` overlaps `(t^Y_{j-1}, t^Y_j]`).
      - `lag_ms < 0`: Follower moves FIRST and Leader reacts `|lag_ms|` later.
      - `lag_ms == 0`: Synchronous co-movement.

    Uses exact binary-search prefix sums in O(n_X log n_Y) per lag — algebraically
    identical to the full O(n_X * n_Y) Hayashi-Yoshida double sum with zero
    Epps-effect synchronous-binning bias.
    """
    lags_clean = sorted({int(lag) for lag in lag_grid_ms})
    if not lags_clean:
        raise ValueError("lag_grid_ms must contain at least one lag")

    t_x, lp_x = _extract_clean_series(leader_ticks, clock=clock)
    t_y, lp_y = _extract_clean_series(follower_ticks, clock=clock)

    n_rx = max(0, len(t_x) - 1)
    n_ry = max(0, len(t_y) - 1)

    if n_rx == 0 or n_ry == 0:
        empty_profile = [
            {
                "lag_ms": int(lag),
                "hy_cov": 0.0,
                "hy_corr": 0.0,
                "raw_corr": 0.0,
                "overlap_pairs": 0,
            }
            for lag in lags_clean
        ]
        return {
            "peak_lag_ms": 0,
            "peak_corr": 0.0,
            "peak_raw_corr": 0.0,
            "peak_cov": 0.0,
            "zero_lag_corr": 0.0,
            "direction": "INCONCLUSIVE",
            "lead_lag_ratio": 1.0,
            "leader_hy_share": 0.5,
            "profile": empty_profile,
            "n_leader_returns": int(n_rx),
            "n_follower_returns": int(n_ry),
            "clock": str(clock),
            "valid": False,
        }

    r_x = np.diff(lp_x)
    r_y = np.diff(lp_y)
    var_x = float(np.dot(r_x, r_x))
    var_y = float(np.dot(r_y, r_y))
    denom = math.sqrt(var_x * var_y) if (var_x > _EPS and var_y > _EPS) else 0.0

    prefix_y = np.empty(n_ry + 1, dtype=np.float64)
    prefix_y[0] = 0.0
    np.cumsum(r_y, out=prefix_y[1:])

    x_start = t_x[:-1]
    x_end = t_x[1:]

    def _eval_single_lag(lag_ms: int) -> Tuple[float, float, float, int]:
        if denom <= _EPS:
            return 0.0, 0.0, 0.0, 0
        a = x_start + lag_ms
        b = x_end + lag_ms
        # Follower interval j = (t_y[j], t_y[j+1]] overlaps (a, b] iff:
        #   t_y[j+1] > a  =>  j >= searchsorted(t_y, a, side='right') - 1
        #   t_y[j]   < b  =>  j <  searchsorted(t_y, b, side='left')
        j_start = np.maximum(0, np.searchsorted(t_y, a, side="right") - 1)
        j_end_excl = np.minimum(n_ry, np.searchsorted(t_y, b, side="left"))
        counts = np.maximum(0, j_end_excl - j_start)
        overlap_pairs = int(np.sum(counts))
        if overlap_pairs == 0:
            return 0.0, 0.0, 0.0, 0
        mask = j_end_excl > j_start
        matched_y = prefix_y[j_end_excl[mask]] - prefix_y[j_start[mask]]
        hy_cov = float(np.dot(r_x[mask], matched_y))
        raw_corr = hy_cov / denom
        hy_corr = float(np.clip(raw_corr, -1.0, 1.0))
        return hy_cov, hy_corr, raw_corr, overlap_pairs

    profile: List[Dict[str, Any]] = []
    pos_sq = 0.0
    neg_sq = 0.0

    best_entry: Optional[Dict[str, Any]] = None
    best_abs_cov = -1.0
    zero_lag_corr: Optional[float] = None

    for lag in lags_clean:
        hy_cov, hy_corr, raw_corr, overlap_pairs = _eval_single_lag(lag)
        entry = {
            "lag_ms": int(lag),
            "hy_cov": _safe_float(hy_cov),
            "hy_corr": _safe_float(hy_corr),
            "raw_corr": _safe_float(raw_corr),
            "overlap_pairs": int(overlap_pairs),
        }
        profile.append(entry)
        if lag == 0:
            zero_lag_corr = entry["hy_corr"]
        if lag > 0 and overlap_pairs >= min_overlap_pairs:
            pos_sq += hy_cov * hy_cov
        elif lag < 0 and overlap_pairs >= min_overlap_pairs:
            neg_sq += hy_cov * hy_cov

        if overlap_pairs >= min_overlap_pairs:
            abs_cov = abs(hy_cov)
            if abs_cov > best_abs_cov + _EPS or (
                abs(abs_cov - best_abs_cov) <= _EPS
                and best_entry is not None
                and abs(lag) < abs(best_entry["lag_ms"])
            ):
                best_abs_cov = abs_cov
                best_entry = entry

    if zero_lag_corr is None:
        _, z_corr, _, _ = _eval_single_lag(0)
        zero_lag_corr = _safe_float(z_corr)

    if best_entry is None or denom <= _EPS:
        return {
            "peak_lag_ms": 0,
            "peak_corr": 0.0,
            "peak_raw_corr": 0.0,
            "peak_cov": 0.0,
            "zero_lag_corr": _safe_float(zero_lag_corr),
            "direction": "INCONCLUSIVE",
            "lead_lag_ratio": 1.0,
            "leader_hy_share": 0.5,
            "profile": profile,
            "n_leader_returns": int(n_rx),
            "n_follower_returns": int(n_ry),
            "clock": str(clock),
            "valid": False,
        }

    peak_lag_ms = int(best_entry["lag_ms"])
    peak_corr = _safe_float(best_entry["hy_corr"])
    peak_raw_corr = _safe_float(best_entry["raw_corr"])
    peak_cov = _safe_float(best_entry["hy_cov"])

    if peak_corr < float(direction_corr_floor):
        direction = "INCONCLUSIVE"
    elif peak_lag_ms > 0:
        direction = "LEADER_LEADS"
    elif peak_lag_ms < 0:
        direction = "FOLLOWER_LEADS"
    else:
        direction = "SYNCHRONOUS"

    total_sq = pos_sq + neg_sq
    if total_sq <= _EPS:
        llr = 1.0
        leader_hy_share = 0.5
    else:
        leader_hy_share = float(np.clip(pos_sq / total_sq, 0.0, 1.0))
        if neg_sq <= _EPS:
            llr = _MAX_LLR_FINITE
        else:
            llr = float(min(_MAX_LLR_FINITE, pos_sq / neg_sq))

    return {
        "peak_lag_ms": peak_lag_ms,
        "peak_corr": peak_corr,
        "peak_raw_corr": peak_raw_corr,
        "peak_cov": peak_cov,
        "zero_lag_corr": _safe_float(zero_lag_corr),
        "direction": direction,
        "lead_lag_ratio": _safe_float(llr, 1.0),
        "leader_hy_share": _safe_float(leader_hy_share, 0.5),
        "profile": profile,
        "n_leader_returns": int(n_rx),
        "n_follower_returns": int(n_ry),
        "clock": str(clock),
        "valid": True,
    }


# ---------------------------------------------------------------------------
# 2. Hasbrouck Information Share & Gonzalo-Granger Component Share (VECM)
# ---------------------------------------------------------------------------


def compute_price_discovery_share(
    leader_ticks: Sequence[TickEvent],
    follower_ticks: Sequence[TickEvent],
    *,
    grid_ms: int = 100,
    vecm_lags: int = 2,
    clock: str = "event_ms",
    max_grid_points: int = 50_000,
) -> Dict[str, Any]:
    """Compute Hasbrouck (1995) Information Share & Gonzalo-Granger Component Share.

    Strictly causal previous-tick interpolation onto a regular grid of spacing `grid_ms`
    over the common overlapping span `[max(t0_X, t0_Y), min(tn_X, tn_Y)]`.
    """
    if grid_ms <= 0:
        raise ValueError("grid_ms must be positive")
    if vecm_lags < 0:
        raise ValueError("vecm_lags must be non-negative")

    t_x, lp_x = _extract_clean_series(leader_ticks, clock=clock)
    t_y, lp_y = _extract_clean_series(follower_ticks, clock=clock)

    invalid_out: Dict[str, Any] = {
        "valid": False,
        "leader_is_mid": 0.5,
        "leader_is_lower": 0.5,
        "leader_is_upper": 0.5,
        "follower_is_mid": 0.5,
        "follower_is_lower": 0.5,
        "follower_is_upper": 0.5,
        "leader_component_share": 0.5,
        "follower_component_share": 0.5,
        "alpha_leader": 0.0,
        "alpha_follower": 0.0,
        "innovation_corr": 0.0,
        "dominant_venue": "INCONCLUSIVE",
        "n_grid_obs": 0,
        "grid_ms": int(grid_ms),
        "vecm_lags": int(vecm_lags),
        "clock": str(clock),
    }

    if len(t_x) < 3 or len(t_y) < 3:
        return invalid_out

    t_start = int(max(t_x[0], t_y[0]))
    t_end = int(min(t_x[-1], t_y[-1]))
    if t_end <= t_start:
        return invalid_out

    n_grid = int((t_end - t_start) // int(grid_ms)) + 1
    min_required = max(16, int(vecm_lags) + 8)
    if n_grid < min_required:
        return invalid_out
    if n_grid > int(max_grid_points):
        # Downsample grid step deterministically if span is extremely wide
        step_ms = int(math.ceil((t_end - t_start) / float(max_grid_points - 1)))
        grid = np.arange(t_start, t_end + 1, step_ms, dtype=np.int64)
        eff_grid_ms = step_ms
    else:
        grid = np.arange(t_start, t_end + 1, int(grid_ms), dtype=np.int64)
        eff_grid_ms = int(grid_ms)

    # Strictly causal previous-tick sampling: last tick with ts <= grid[k]
    idx_x = np.searchsorted(t_x, grid, side="right") - 1
    idx_y = np.searchsorted(t_y, grid, side="right") - 1
    if np.any(idx_x < 0) or np.any(idx_y < 0):
        return invalid_out

    p1 = lp_x[idx_x]
    p2 = lp_y[idx_y]
    dp1 = np.diff(p1)
    dp2 = np.diff(p2)
    z = p1[:-1] - p2[:-1]  # lagged spread z_{t-1} aligned with dp_t

    k = int(vecm_lags)
    t_eff = len(dp1) - k
    if t_eff < max(10, 2 * k + 4):
        return invalid_out

    y_mat = np.column_stack([dp1[k:], dp2[k:]])
    cols = [np.ones(t_eff, dtype=np.float64), z[k:]]
    for lag in range(1, k + 1):
        cols.append(dp1[k - lag : len(dp1) - lag])
        cols.append(dp2[k - lag : len(dp2) - lag])
    x_mat = np.column_stack(cols)

    coef, _, _, _ = np.linalg.lstsq(x_mat, y_mat, rcond=None)
    alpha_1 = float(coef[1, 0])
    alpha_2 = float(coef[1, 1])

    denom_alpha = alpha_2 - alpha_1
    if not math.isfinite(denom_alpha) or denom_alpha <= _EPS:
        return invalid_out

    psi_1 = alpha_2 / denom_alpha
    psi_2 = -alpha_1 / denom_alpha

    resid = y_mat - x_mat @ coef
    dof = max(1, t_eff - x_mat.shape[1])
    omega = (resid.T @ resid) / float(dof)

    var_1 = max(0.0, float(omega[0, 0]))
    var_2 = max(0.0, float(omega[1, 1]))
    std_1 = math.sqrt(var_1)
    std_2 = math.sqrt(var_2)

    if std_1 <= _EPS and std_2 <= _EPS:
        return invalid_out

    if std_1 > _EPS and std_2 > _EPS:
        rho = float(np.clip(float(omega[0, 1]) / (std_1 * std_2), -0.999999, 0.999999))
    else:
        rho = 0.0

    perm_var = (
        (psi_1 * std_1) ** 2
        + 2.0 * rho * psi_1 * psi_2 * std_1 * std_2
        + (psi_2 * std_2) ** 2
    )
    if not math.isfinite(perm_var) or perm_var <= _EPS:
        return invalid_out

    one_minus_rho2 = max(0.0, 1.0 - rho * rho)
    is1_upper = float(np.clip(((psi_1 * std_1 + psi_2 * rho * std_2) ** 2) / perm_var, 0.0, 1.0))
    is1_lower = float(np.clip(((psi_1 * std_1) ** 2 * one_minus_rho2) / perm_var, 0.0, 1.0))
    is2_upper = float(np.clip(((psi_2 * std_2 + psi_1 * rho * std_1) ** 2) / perm_var, 0.0, 1.0))
    is2_lower = float(np.clip(((psi_2 * std_2) ** 2 * one_minus_rho2) / perm_var, 0.0, 1.0))

    # Guard against ordering inversion if numerical rounding occurs
    is1_lo, is1_hi = min(is1_lower, is1_upper), max(is1_lower, is1_upper)
    is2_lo, is2_hi = min(is2_lower, is2_upper), max(is2_lower, is2_upper)

    is1_mid = float(np.clip(0.5 * (is1_lo + is1_hi), 0.0, 1.0))
    is2_mid = float(np.clip(1.0 - is1_mid, 0.0, 1.0))

    cs_leader = float(np.clip(psi_1, 0.0, 1.0))
    cs_follower = float(np.clip(1.0 - cs_leader, 0.0, 1.0))

    if is1_mid >= 0.55:
        dominant = "LEADER"
    elif is2_mid >= 0.55:
        dominant = "FOLLOWER"
    else:
        dominant = "SHARED"

    return {
        "valid": True,
        "leader_is_mid": _safe_float(is1_mid, 0.5),
        "leader_is_lower": _safe_float(is1_lo, 0.5),
        "leader_is_upper": _safe_float(is1_hi, 0.5),
        "follower_is_mid": _safe_float(is2_mid, 0.5),
        "follower_is_lower": _safe_float(is2_lo, 0.5),
        "follower_is_upper": _safe_float(is2_hi, 0.5),
        "leader_component_share": _safe_float(cs_leader, 0.5),
        "follower_component_share": _safe_float(cs_follower, 0.5),
        "alpha_leader": _safe_float(alpha_1),
        "alpha_follower": _safe_float(alpha_2),
        "innovation_corr": _safe_float(rho),
        "dominant_venue": dominant,
        "n_grid_obs": int(len(grid)),
        "grid_ms": int(eff_grid_ms),
        "vecm_lags": int(k),
        "clock": str(clock),
    }


# ---------------------------------------------------------------------------
# 3. Realistic L2 Orderbook Depth-Walking Execution (NEVER Mid)
# ---------------------------------------------------------------------------


def walk_l2_book(
    book: Optional[BookSnapshot],
    side: int,
    *,
    target_usd: Optional[float] = None,
    target_qty: Optional[float] = None,
    limit_px: Optional[float] = None,
    min_order_usd: float = MIN_ORDER_USD,
    thin_book_penalty_bp: Optional[float] = None,
) -> Dict[str, Any]:
    """Execute a buy (`side=+1`, walks asks) or sell (`side=-1`, walks bids) on L2 depth.

    Never fills at mid. Enforces IOC `limit_px`, `$10` minimum notional, partial fills,
    and optional thin-book liquidation penalty for mandatory exits.
    """
    if side not in (1, -1):
        raise ValueError(f"side must be +1 or -1, got {side!r}")
    if (target_usd is None) == (target_qty is None):
        raise ValueError("Specify exactly one of target_usd or target_qty")

    if book is None or not book.is_valid:
        return {
            "filled": False,
            "is_partial": False,
            "filled_qty": 0.0,
            "filled_usd": 0.0,
            "fill_ratio": 0.0,
            "vwap": 0.0,
            "touch_px": 0.0,
            "book_mid": 0.0,
            "impact_vs_touch_bp": 0.0,
            "levels_consumed": 0,
            "reject_reason": "invalid_book",
        }

    levels = book.asks if side > 0 else book.bids
    touch_px = book.best_ask if side > 0 else book.best_bid
    book_mid = book.mid

    if target_usd is not None:
        req_usd = float(target_usd)
        if not math.isfinite(req_usd) or req_usd < float(min_order_usd):
            return {
                "filled": False,
                "is_partial": False,
                "filled_qty": 0.0,
                "filled_usd": 0.0,
                "fill_ratio": 0.0,
                "vwap": 0.0,
                "touch_px": _safe_float(touch_px),
                "book_mid": _safe_float(book_mid),
                "impact_vs_touch_bp": 0.0,
                "levels_consumed": 0,
                "reject_reason": "below_min_order",
            }
        rem_usd = req_usd
        filled_qty = 0.0
        filled_usd = 0.0
        levels_used = 0
        for px, sz in levels:
            px_f = float(px)
            sz_f = float(sz)
            if limit_px is not None:
                if side > 0 and px_f > float(limit_px) + _EPS:
                    break
                if side < 0 and px_f < float(limit_px) - _EPS:
                    break
            lvl_usd = px_f * sz_f
            if lvl_usd <= _EPS:
                continue
            take_usd = min(rem_usd, lvl_usd)
            take_qty = take_usd / px_f
            filled_qty += take_qty
            filled_usd += take_usd
            rem_usd -= take_usd
            levels_used += 1
            if rem_usd <= 1e-9:
                rem_usd = 0.0
                break

        if filled_usd < float(min_order_usd) or filled_qty <= _EPS:
            reason = "iocCancelRejected" if limit_px is not None else "marketOrderNoLiquidityRejected"
            return {
                "filled": False,
                "is_partial": False,
                "filled_qty": 0.0,
                "filled_usd": 0.0,
                "fill_ratio": 0.0,
                "vwap": 0.0,
                "touch_px": _safe_float(touch_px),
                "book_mid": _safe_float(book_mid),
                "impact_vs_touch_bp": 0.0,
                "levels_consumed": 0,
                "reject_reason": reason,
            }

        vwap = filled_usd / filled_qty
        fill_ratio = float(np.clip(filled_usd / req_usd, 0.0, 1.0))
        is_partial = fill_ratio < 1.0 - 1e-9
        impact_bp = side * ((vwap / touch_px) - 1.0) * BP_DIVISOR
        return {
            "filled": True,
            "is_partial": bool(is_partial),
            "filled_qty": _safe_float(filled_qty),
            "filled_usd": _safe_float(filled_usd),
            "fill_ratio": _safe_float(fill_ratio),
            "vwap": _safe_float(vwap),
            "touch_px": _safe_float(touch_px),
            "book_mid": _safe_float(book_mid),
            "impact_vs_touch_bp": _safe_float(impact_bp),
            "levels_consumed": int(levels_used),
            "reject_reason": None,
        }

    # Exact base-quantity walk (used for position exits)
    req_qty = float(target_qty)
    if not math.isfinite(req_qty) or req_qty <= _EPS:
        return {
            "filled": False,
            "is_partial": False,
            "filled_qty": 0.0,
            "filled_usd": 0.0,
            "fill_ratio": 0.0,
            "vwap": 0.0,
            "touch_px": _safe_float(touch_px),
            "book_mid": _safe_float(book_mid),
            "impact_vs_touch_bp": 0.0,
            "levels_consumed": 0,
            "reject_reason": "invalid_qty",
        }

    rem_qty = req_qty
    filled_qty = 0.0
    filled_usd = 0.0
    levels_used = 0
    worst_px = touch_px

    for px, sz in levels:
        px_f = float(px)
        sz_f = float(sz)
        if limit_px is not None:
            if side > 0 and px_f > float(limit_px) + _EPS:
                break
            if side < 0 and px_f < float(limit_px) - _EPS:
                break
        take_qty = min(rem_qty, sz_f)
        if take_qty <= _EPS:
            continue
        filled_qty += take_qty
        filled_usd += take_qty * px_f
        rem_qty -= take_qty
        worst_px = px_f
        levels_used += 1
        if rem_qty <= 1e-12:
            rem_qty = 0.0
            break

    # Mandatory close spillover penalty when L2 depth is exhausted
    if rem_qty > 1e-12 and thin_book_penalty_bp is not None and limit_px is None:
        pen = max(0.0, float(thin_book_penalty_bp)) / BP_DIVISOR
        spill_px = worst_px * (1.0 + pen) if side > 0 else max(_EPS, worst_px * (1.0 - pen))
        filled_qty += rem_qty
        filled_usd += rem_qty * spill_px
        rem_qty = 0.0
        levels_used += 1

    if filled_qty <= _EPS:
        reason = "iocCancelRejected" if limit_px is not None else "marketOrderNoLiquidityRejected"
        return {
            "filled": False,
            "is_partial": False,
            "filled_qty": 0.0,
            "filled_usd": 0.0,
            "fill_ratio": 0.0,
            "vwap": 0.0,
            "touch_px": _safe_float(touch_px),
            "book_mid": _safe_float(book_mid),
            "impact_vs_touch_bp": 0.0,
            "levels_consumed": 0,
            "reject_reason": reason,
        }

    vwap = filled_usd / filled_qty
    fill_ratio = float(np.clip(filled_qty / req_qty, 0.0, 1.0))
    is_partial = fill_ratio < 1.0 - 1e-9
    impact_bp = side * ((vwap / touch_px) - 1.0) * BP_DIVISOR
    return {
        "filled": True,
        "is_partial": bool(is_partial),
        "filled_qty": _safe_float(filled_qty),
        "filled_usd": _safe_float(filled_usd),
        "fill_ratio": _safe_float(fill_ratio),
        "vwap": _safe_float(vwap),
        "touch_px": _safe_float(touch_px),
        "book_mid": _safe_float(book_mid),
        "impact_vs_touch_bp": _safe_float(impact_bp),
        "levels_consumed": int(levels_used),
        "reject_reason": None,
    }


# ---------------------------------------------------------------------------
# 4. Strictly Causal Lead-Lag Signal & Defensive Maker Quote-Pull
# ---------------------------------------------------------------------------


def detect_lead_lag_signal_causal(
    leader_events: Sequence[TickEvent],
    follower_book: Optional[BookSnapshot],
    now_recv_ms: int,
    threshold_bp: float = 8.0,
    max_quote_age_ms: float = 500.0,
    *,
    basis_offset_bp: float = 0.0,
    maker_pull_threshold_bp: Optional[float] = None,
    leader_window_ms: float = 500.0,
    require_cross_touch: bool = True,
) -> Dict[str, Any]:
    """Strictly causal cross-exchange lead-lag detector & defensive maker quote-pull.

    Causality guarantee (GROUND_TRUTH.md §0.2, §6.1):
      - Inspects ONLY leader events with `event.recv_ms <= now_recv_ms`.
      - Rejects `follower_book` if `follower_book.recv_ms > now_recv_ms` or invalid.
      - Enforces strict quote freshness `max(now_recv_ms - event_ms, now_recv_ms - recv_ms) <= max_quote_age_ms`.
      - Fails safe on stale/invalid books: taker signal is `"FLAT"`, defensive maker
        pulls both sides (`maker_quote_pull = True`, `pull_side = "BOTH"`).
    """
    now_ms = int(now_recv_ms)
    thresh_bp = max(0.0, float(threshold_bp))
    max_age_ms = max(0.0, float(max_quote_age_ms))
    pull_thresh_bp = (
        max(0.0, float(maker_pull_threshold_bp))
        if maker_pull_threshold_bp is not None
        else 0.5 * thresh_bp
    )
    window_ms = max(0.0, float(leader_window_ms))

    # 1. Strictly filter leader events with recv_ms <= now_recv_ms (tid-deduped)
    seen_tids: Set[int] = set()
    causal_leader: List[Tuple[int, int, TickEvent]] = []
    for idx, ev in enumerate(leader_events):
        if int(ev.recv_ms) > now_ms:
            continue
        if ev.tid is not None:
            tid_int = int(ev.tid)
            if tid_int in seen_tids:
                continue
            seen_tids.add(tid_int)
        if not _is_finite_pos(ev.price):
            continue
        causal_leader.append((int(ev.recv_ms), idx, ev))

    causal_leader.sort(key=lambda item: (item[0], item[1]))
    n_causal = len(causal_leader)

    def _fail_safe_result(
        reason: str,
        *,
        is_stale: bool,
        leader_px: Optional[float] = None,
        leader_age: Optional[float] = None,
        follower_age: Optional[float] = None,
    ) -> Dict[str, Any]:
        fb_valid = (
            follower_book is not None
            and int(follower_book.recv_ms) <= now_ms
            and follower_book.is_valid
        )
        return {
            "now_recv_ms": now_ms,
            "direction": "FLAT",
            "dislocation_bp": 0.0,
            "executable_edge_bp": 0.0,
            "leader_impulse_bp": 0.0,
            "leader_price": None if leader_px is None else _safe_float(leader_px),
            "implied_follower_fair": None,
            "follower_mid": _safe_float(follower_book.mid) if fb_valid else None,
            "follower_bid": _safe_float(follower_book.best_bid) if fb_valid else None,
            "follower_ask": _safe_float(follower_book.best_ask) if fb_valid else None,
            "follower_spread_bp": _safe_float(follower_book.spread_bp) if fb_valid else 0.0,
            "leader_age_ms": None if leader_age is None else _safe_float(leader_age),
            "follower_age_ms": None if follower_age is None else _safe_float(follower_age),
            "n_causal_leader_events": int(n_causal),
            "valid": False,
            "is_stale": bool(is_stale),
            "signal_reason": str(reason),
            "maker_quote_pull": True,
            "pull_side": "BOTH",
            "pull_reason": str(reason),
            "maker_defense": {
                "quote_pull": True,
                "pull_side": "BOTH",
                "pull_reason": str(reason),
                "reservation_skew_bp": 0.0,
                "recommended_spread_mult": 2.0,
                "toxicity_score": 1.0,
            },
        }

    if n_causal == 0:
        f_age = (
            float(max(now_ms - int(follower_book.event_ms), now_ms - int(follower_book.recv_ms)))
            if follower_book is not None and int(follower_book.recv_ms) <= now_ms
            else None
        )
        return _fail_safe_result("no_causal_leader_events", is_stale=True, follower_age=f_age)

    latest_leader = causal_leader[-1][2]
    leader_px = float(latest_leader.price)
    leader_age_ms = float(
        max(now_ms - int(latest_leader.event_ms), now_ms - int(latest_leader.recv_ms))
    )

    if follower_book is None or int(follower_book.recv_ms) > now_ms or not follower_book.is_valid:
        return _fail_safe_result(
            "invalid_or_future_follower_book",
            is_stale=True,
            leader_px=leader_px,
            leader_age=leader_age_ms,
        )

    follower_age_ms = float(
        max(now_ms - int(follower_book.event_ms), now_ms - int(follower_book.recv_ms))
    )

    if leader_age_ms > max_age_ms:
        return _fail_safe_result(
            "stale_leader_quote",
            is_stale=True,
            leader_px=leader_px,
            leader_age=leader_age_ms,
            follower_age=follower_age_ms,
        )

    if follower_age_ms > max_age_ms:
        return _fail_safe_result(
            "stale_follower_book",
            is_stale=True,
            leader_px=leader_px,
            leader_age=leader_age_ms,
            follower_age=follower_age_ms,
        )

    # 2. Compute recent causal leader impulse strictly over [now_ms - window_ms, now_ms]
    win_start = now_ms - window_ms
    anchor_px = leader_px
    for r_ms, _, ev in causal_leader:
        if r_ms >= win_start:
            anchor_px = float(ev.price)
            break
    leader_impulse_bp = ((leader_px - anchor_px) / anchor_px) * BP_DIVISOR if anchor_px > 0.0 else 0.0

    # 3. Compute basis-adjusted implied fair price and follower dislocations
    implied_fair = leader_px * (1.0 - float(basis_offset_bp) / BP_DIVISOR)
    f_mid = follower_book.mid
    f_bid = follower_book.best_bid
    f_ask = follower_book.best_ask
    f_spread_bp = follower_book.spread_bp

    dislocation_bp = ((implied_fair - f_mid) / f_mid) * BP_DIVISOR
    long_edge_bp = ((implied_fair - f_ask) / f_ask) * BP_DIVISOR
    short_edge_bp = ((f_bid - implied_fair) / f_bid) * BP_DIVISOR

    # 4. Directional taker decision
    direction = "FLAT"
    signal_reason = "below_threshold"
    executable_edge_bp = long_edge_bp if dislocation_bp >= 0.0 else short_edge_bp

    if dislocation_bp >= thresh_bp:
        if (not require_cross_touch) or long_edge_bp > 0.0:
            direction = "LONG_FOLLOWER"
            signal_reason = "leader_above_follower_threshold"
            executable_edge_bp = long_edge_bp
        else:
            signal_reason = "inside_follower_spread"
            executable_edge_bp = long_edge_bp
    elif dislocation_bp <= -thresh_bp:
        if (not require_cross_touch) or short_edge_bp > 0.0:
            direction = "SHORT_FOLLOWER"
            signal_reason = "leader_below_follower_threshold"
            executable_edge_bp = short_edge_bp
        else:
            signal_reason = "inside_follower_spread"
            executable_edge_bp = short_edge_bp

    # 5. Defensive Maker Lead-Lag Quote-Pull Signal (Intafaced House MM)
    abs_disloc = abs(dislocation_bp)
    extreme_thresh = max(2.0 * thresh_bp, 2.0 * pull_thresh_bp)
    denom_tox = max(thresh_bp, pull_thresh_bp, 1.0)
    toxicity_score = float(np.clip(max(abs_disloc, abs(leader_impulse_bp)) / denom_tox, 0.0, 1.0))

    maker_quote_pull = False
    pull_side = "NONE"
    pull_reason = "none"
    reservation_skew_bp = dislocation_bp
    spread_mult = 1.0 + 0.5 * toxicity_score

    if extreme_thresh > 0.0 and abs_disloc >= extreme_thresh:
        maker_quote_pull = True
        pull_side = "BOTH"
        pull_reason = "extreme_leader_dislocation"
        spread_mult = 2.0
    elif dislocation_bp >= pull_thresh_bp or (
        leader_impulse_bp >= pull_thresh_bp and dislocation_bp > 0.0
    ):
        maker_quote_pull = True
        pull_side = "ASK"
        pull_reason = "leader_jump_up_ask_toxic"
    elif dislocation_bp <= -pull_thresh_bp or (
        leader_impulse_bp <= -pull_thresh_bp and dislocation_bp < 0.0
    ):
        maker_quote_pull = True
        pull_side = "BID"
        pull_reason = "leader_drop_down_bid_toxic"

    return {
        "now_recv_ms": now_ms,
        "direction": direction,
        "dislocation_bp": _safe_float(dislocation_bp),
        "executable_edge_bp": _safe_float(executable_edge_bp),
        "leader_impulse_bp": _safe_float(leader_impulse_bp),
        "leader_price": _safe_float(leader_px),
        "implied_follower_fair": _safe_float(implied_fair),
        "follower_mid": _safe_float(f_mid),
        "follower_bid": _safe_float(f_bid),
        "follower_ask": _safe_float(f_ask),
        "follower_spread_bp": _safe_float(f_spread_bp),
        "leader_age_ms": _safe_float(leader_age_ms),
        "follower_age_ms": _safe_float(follower_age_ms),
        "n_causal_leader_events": int(n_causal),
        "valid": True,
        "is_stale": False,
        "signal_reason": signal_reason,
        "maker_quote_pull": bool(maker_quote_pull),
        "pull_side": pull_side,
        "pull_reason": pull_reason,
        "maker_defense": {
            "quote_pull": bool(maker_quote_pull),
            "pull_side": pull_side,
            "pull_reason": pull_reason,
            "reservation_skew_bp": _safe_float(reservation_skew_bp),
            "recommended_spread_mult": _safe_float(spread_mult, 1.0),
            "toxicity_score": _safe_float(toxicity_score),
        },
    }


def evaluate_lead_lag_stream_causal(
    leader_events: Sequence[TickEvent],
    follower_books: Sequence[BookSnapshot],
    *,
    threshold_bp: float = 8.0,
    max_quote_age_ms: float = 500.0,
    basis_offset_bp: float = 0.0,
    maker_pull_threshold_bp: Optional[float] = None,
    leader_window_ms: float = 500.0,
    require_cross_touch: bool = True,
) -> List[Dict[str, Any]]:
    """Evaluate `detect_lead_lag_signal_causal` sequentially at every leader receipt time.

    Strictly causal O((N_L + N_F) log N_F): at each leader event's `recv_ms`, passes only
    the leader prefix up to that event and the latest follower book with `recv_ms <= now_recv_ms`.
    """
    sorted_leader = sorted(
        enumerate(leader_events), key=lambda item: (int(item[1].recv_ms), item[0])
    )
    sorted_books_by_recv = sorted(
        enumerate(follower_books), key=lambda item: (int(item[1].recv_ms), item[0])
    )
    book_recv_list = [int(b.recv_ms) for _, b in sorted_books_by_recv]
    books_only = [b for _, b in sorted_books_by_recv]

    results: List[Dict[str, Any]] = []
    prefix_events: List[TickEvent] = []
    n_leader = len(sorted_leader)
    i = 0
    while i < n_leader:
        now_ms = int(sorted_leader[i][1].recv_ms)
        # Include all leader events received at the exact same millisecond
        while i < n_leader and int(sorted_leader[i][1].recv_ms) == now_ms:
            prefix_events.append(sorted_leader[i][1])
            i += 1
        b_idx = bisect.bisect_right(book_recv_list, now_ms) - 1
        f_book = books_only[b_idx] if b_idx >= 0 else None
        sig = detect_lead_lag_signal_causal(
            prefix_events,
            f_book,
            now_recv_ms=now_ms,
            threshold_bp=threshold_bp,
            max_quote_age_ms=max_quote_age_ms,
            basis_offset_bp=basis_offset_bp,
            maker_pull_threshold_bp=maker_pull_threshold_bp,
            leader_window_ms=leader_window_ms,
            require_cross_touch=require_cross_touch,
        )
        results.append(sig)
    return results


# ---------------------------------------------------------------------------
# 5. Colocation Latency Frontier Simulator
# ---------------------------------------------------------------------------


def _solve_breakeven_rtt(
    frontier_rows: Sequence[Mapping[str, Any]],
) -> Tuple[float, bool, str]:
    """Compute piecewise-linear Breakeven Latency Threshold (`max_viable_rtt_ms`).

    Returns `(max_viable_rtt_ms, capped_at_grid_max, colocation_verdict)`.
    """
    if not frontier_rows:
        return 0.0, False, "unviable_after_fees"

    rtts = [float(row["rtt_ms"]) for row in frontier_rows]
    pnls = [float(row["net_pnl_usd"]) for row in frontier_rows]

    first_pos_idx: Optional[int] = None
    for idx, pnl in enumerate(pnls):
        if pnl > 0.0:
            first_pos_idx = idx
            break

    if first_pos_idx is None:
        return 0.0, False, "unviable_after_fees"

    max_viable = rtts[-1]
    capped = True
    for idx in range(first_pos_idx, len(rtts) - 1):
        p0, p1 = pnls[idx], pnls[idx + 1]
        if p0 > 0.0 and p1 <= 0.0:
            r0, r1 = rtts[idx], rtts[idx + 1]
            denom = p0 - p1
            frac = p0 / denom if denom > _EPS else 0.0
            max_viable = r0 + (r1 - r0) * frac
            capped = False
            break

    if max_viable <= 0.0:
        verdict = "unviable_after_fees"
    elif max_viable <= 25.0:
        verdict = "colocation_only_tokyo_vps"
    elif max_viable <= 120.0:
        verdict = "regional_vps_required"
    else:
        verdict = "viable_at_high_latency"

    return _safe_float(max_viable), bool(capped), verdict


def _simulate_single_rtt(
    leader_tape: Sequence[TickEvent],
    follower_books: Sequence[BookSnapshot],
    rtt_ms: float,
    taker_fee_bp: float,
    trade_usd: float,
    cfg: LatencyFrontierConfig,
) -> Dict[str, Any]:
    """Run deterministic causal replay at a single RTT point on the latency frontier."""
    half_rtt = 0.5 * float(rtt_ms)
    extra_md_delay = float(cfg.md_delay_ms) + (half_rtt if cfg.couple_md_delay_to_rtt else 0.0)
    match_ms = max(0.0, float(cfg.match_ms))
    hold_ms = max(0.0, float(cfg.hold_ms))
    cooldown_ms = max(0.0, float(cfg.cooldown_ms))
    entry_fee_bp = max(0.0, float(taker_fee_bp))
    exit_fee_bp = (
        entry_fee_bp if cfg.exit_taker_fee_bp is None else max(0.0, float(cfg.exit_taker_fee_bp))
    )

    # Shift perceived reception timestamps by incremental `extra_md_delay` without touching `event_ms`
    def _shift_tick(ev: TickEvent) -> TickEvent:
        if extra_md_delay == 0.0:
            return ev
        return TickEvent(
            event_ms=int(ev.event_ms),
            recv_ms=int(round(ev.recv_ms + extra_md_delay)),
            price=float(ev.price),
            size=float(ev.size),
            side=int(ev.side),
            venue=ev.venue,
            symbol=ev.symbol,
            tid=ev.tid,
        )

    def _shift_book(bk: BookSnapshot) -> BookSnapshot:
        if extra_md_delay == 0.0:
            return bk
        return BookSnapshot(
            event_ms=int(bk.event_ms),
            recv_ms=int(round(bk.recv_ms + extra_md_delay)),
            bids=bk.bids,
            asks=bk.asks,
            venue=bk.venue,
            symbol=bk.symbol,
        )

    # Sort leader tape by effective local receipt time (causal evaluation order)
    shifted_leader = sorted(
        ((idx, _shift_tick(ev)) for idx, ev in enumerate(leader_tape)),
        key=lambda item: (int(item[1].recv_ms), item[0]),
    )

    # Two distinct book indices — NEVER mixing clock domains (GROUND_TRUTH.md §0.2):
    #   1. Decision view: books sorted by effective `recv_ms` (what the bot has seen).
    #   2. Matching-engine view: original books sorted by `event_ms` (true exchange LOB at arrival).
    books_by_recv = sorted(
        ((idx, _shift_book(bk)) for idx, bk in enumerate(follower_books)),
        key=lambda item: (int(item[1].recv_ms), item[0]),
    )
    recv_times = [int(bk.recv_ms) for _, bk in books_by_recv]
    recv_books = [bk for _, bk in books_by_recv]

    books_by_event = sorted(
        ((idx, bk) for idx, bk in enumerate(follower_books)),
        key=lambda item: (int(item[1].event_ms), item[0]),
    )
    event_times = [int(bk.event_ms) for _, bk in books_by_event]
    event_books = [bk for _, bk in books_by_event]

    prefix_leader: List[TickEvent] = []
    next_allowed_decision_ms = -math.inf

    signals_triggered = 0
    orders_attempted = 0
    orders_filled = 0
    orders_rejected = 0
    partial_fills = 0
    maker_pull_alerts = 0
    maker_pull_bid = 0
    maker_pull_ask = 0
    maker_pull_both = 0

    total_gross_pnl_usd = 0.0
    total_fees_usd = 0.0
    total_net_pnl_usd = 0.0
    total_notional_usd = 0.0
    total_fill_ratio = 0.0
    total_slippage_vs_decision_bp = 0.0
    wins = 0

    trades: List[Dict[str, Any]] = []
    decision_trace: List[Dict[str, Any]] = []

    n_leader = len(shifted_leader)
    cursor = 0
    while cursor < n_leader:
        decision_recv_ms = int(shifted_leader[cursor][1].recv_ms)
        while cursor < n_leader and int(shifted_leader[cursor][1].recv_ms) == decision_recv_ms:
            prefix_leader.append(shifted_leader[cursor][1])
            cursor += 1

        # Strictly causal decision-time follower book (recv_ms <= decision_recv_ms)
        r_idx = bisect.bisect_right(recv_times, decision_recv_ms) - 1
        decision_book = recv_books[r_idx] if r_idx >= 0 else None

        sig = detect_lead_lag_signal_causal(
            prefix_leader,
            decision_book,
            now_recv_ms=decision_recv_ms,
            threshold_bp=cfg.threshold_bp,
            max_quote_age_ms=cfg.max_quote_age_ms,
            basis_offset_bp=cfg.basis_offset_bp,
            maker_pull_threshold_bp=cfg.maker_pull_threshold_bp,
            leader_window_ms=cfg.leader_window_ms,
            require_cross_touch=cfg.require_cross_touch,
        )

        if sig["maker_quote_pull"]:
            maker_pull_alerts += 1
            ps = sig["pull_side"]
            if ps == "BID":
                maker_pull_bid += 1
            elif ps == "ASK":
                maker_pull_ask += 1
            elif ps == "BOTH":
                maker_pull_both += 1

        direction = sig["direction"]
        dispatched = False
        if direction in ("LONG_FOLLOWER", "SHORT_FOLLOWER"):
            signals_triggered += 1
            if float(decision_recv_ms) >= next_allowed_decision_ms:
                dispatched = True
                orders_attempted += 1
                side = +1 if direction == "LONG_FOLLOWER" else -1
                decision_touch = decision_book.best_ask if side > 0 else decision_book.best_bid
                decision_mid = decision_book.mid

                # IOC limit anchored to decision-time opposing touch (GROUND_TRUTH.md §1.1)
                slip_frac = max(0.0, float(cfg.max_slippage_bp)) / BP_DIVISOR
                limit_px = (
                    decision_touch * (1.0 + slip_frac)
                    if side > 0
                    else max(_EPS, decision_touch * (1.0 - slip_frac))
                )

                # Order arrives at follower matching engine strictly at arrival_ms
                entry_arrival_ms = float(decision_recv_ms) + half_rtt + match_ms
                e_idx = bisect.bisect_right(event_times, entry_arrival_ms) - 1
                arrival_book = event_books[e_idx] if e_idx >= 0 else None

                entry_fill = walk_l2_book(
                    arrival_book,
                    side=side,
                    target_usd=float(trade_usd),
                    limit_px=limit_px,
                    min_order_usd=cfg.min_order_usd,
                )

                if not entry_fill["filled"]:
                    orders_rejected += 1
                    # Still enforce cooldown on attempted dispatch to prevent spam
                    next_allowed_decision_ms = entry_arrival_ms + cooldown_ms
                    if cfg.include_trades:
                        trades.append(
                            {
                                "decision_recv_ms": int(decision_recv_ms),
                                "entry_arrival_ms": _safe_float(entry_arrival_ms),
                                "exit_arrival_ms": None,
                                "direction": direction,
                                "side": int(side),
                                "dislocation_bp": _safe_float(sig["dislocation_bp"]),
                                "decision_touch_px": _safe_float(decision_touch),
                                "decision_mid_px": _safe_float(decision_mid),
                                "filled": False,
                                "is_partial": False,
                                "fill_ratio": 0.0,
                                "filled_qty": 0.0,
                                "filled_usd": 0.0,
                                "entry_vwap": 0.0,
                                "exit_vwap": 0.0,
                                "entry_book_event_ms": (
                                    None if arrival_book is None else int(arrival_book.event_ms)
                                ),
                                "exit_book_event_ms": None,
                                "slippage_vs_decision_touch_bp": 0.0,
                                "gross_pnl_usd": 0.0,
                                "fees_usd": 0.0,
                                "net_pnl_usd": 0.0,
                                "net_pnl_bp": 0.0,
                                "reject_reason": entry_fill["reject_reason"],
                            }
                        )
                else:
                    orders_filled += 1
                    if entry_fill["is_partial"]:
                        partial_fills += 1

                    filled_qty = float(entry_fill["filled_qty"])
                    filled_usd = float(entry_fill["filled_usd"])
                    entry_vwap = float(entry_fill["vwap"])
                    fill_ratio = float(entry_fill["fill_ratio"])

                    # Exit decision after hold_ms, arriving at matching engine after one-way flight + match
                    exit_decision_ms = entry_arrival_ms + hold_ms
                    exit_arrival_ms = exit_decision_ms + half_rtt + match_ms
                    x_idx = bisect.bisect_right(event_times, exit_arrival_ms) - 1
                    exit_book = event_books[x_idx] if x_idx >= 0 else arrival_book

                    exit_fill = walk_l2_book(
                        exit_book,
                        side=-side,
                        target_qty=filled_qty,
                        limit_px=None,
                        thin_book_penalty_bp=cfg.thin_book_penalty_bp,
                    )
                    exit_vwap = float(exit_fill["vwap"])
                    exit_usd = filled_qty * exit_vwap

                    gross_pnl_usd = side * filled_qty * (exit_vwap - entry_vwap)
                    entry_fee_usd = filled_usd * (entry_fee_bp / BP_DIVISOR)
                    exit_fee_usd = exit_usd * (exit_fee_bp / BP_DIVISOR)
                    fees_usd = entry_fee_usd + exit_fee_usd
                    net_pnl_usd = gross_pnl_usd - fees_usd
                    net_pnl_bp = (net_pnl_usd / filled_usd) * BP_DIVISOR if filled_usd > _EPS else 0.0
                    slip_vs_dec_bp = side * ((entry_vwap / decision_touch) - 1.0) * BP_DIVISOR

                    total_gross_pnl_usd += gross_pnl_usd
                    total_fees_usd += fees_usd
                    total_net_pnl_usd += net_pnl_usd
                    total_notional_usd += filled_usd
                    total_fill_ratio += fill_ratio
                    total_slippage_vs_decision_bp += slip_vs_dec_bp
                    if net_pnl_usd > 0.0:
                        wins += 1

                    # Cooldown depends strictly on deterministic schedule timestamps (zero future price leakage)
                    next_allowed_decision_ms = exit_arrival_ms + cooldown_ms

                    if cfg.include_trades:
                        trades.append(
                            {
                                "decision_recv_ms": int(decision_recv_ms),
                                "entry_arrival_ms": _safe_float(entry_arrival_ms),
                                "exit_arrival_ms": _safe_float(exit_arrival_ms),
                                "direction": direction,
                                "side": int(side),
                                "dislocation_bp": _safe_float(sig["dislocation_bp"]),
                                "decision_touch_px": _safe_float(decision_touch),
                                "decision_mid_px": _safe_float(decision_mid),
                                "filled": True,
                                "is_partial": bool(entry_fill["is_partial"]),
                                "fill_ratio": _safe_float(fill_ratio),
                                "filled_qty": _safe_float(filled_qty),
                                "filled_usd": _safe_float(filled_usd),
                                "entry_vwap": _safe_float(entry_vwap),
                                "exit_vwap": _safe_float(exit_vwap),
                                "entry_book_event_ms": int(arrival_book.event_ms),
                                "exit_book_event_ms": (
                                    None if exit_book is None else int(exit_book.event_ms)
                                ),
                                "slippage_vs_decision_touch_bp": _safe_float(slip_vs_dec_bp),
                                "gross_pnl_usd": _safe_float(gross_pnl_usd),
                                "fees_usd": _safe_float(fees_usd),
                                "net_pnl_usd": _safe_float(net_pnl_usd),
                                "net_pnl_bp": _safe_float(net_pnl_bp),
                                "reject_reason": None,
                            }
                        )

        decision_trace.append(
            {
                "decision_recv_ms": int(decision_recv_ms),
                "direction": direction,
                "dislocation_bp": _safe_float(sig["dislocation_bp"]),
                "dispatched": bool(dispatched),
                "maker_quote_pull": bool(sig["maker_quote_pull"]),
                "pull_side": sig["pull_side"],
            }
        )

    fill_rate = (orders_filled / float(orders_attempted)) if orders_attempted > 0 else 0.0
    avg_fill_ratio = (total_fill_ratio / float(orders_filled)) if orders_filled > 0 else 0.0
    win_rate = (wins / float(orders_filled)) if orders_filled > 0 else 0.0
    avg_net_pnl_bp = (
        (total_net_pnl_usd / total_notional_usd) * BP_DIVISOR if total_notional_usd > _EPS else 0.0
    )
    avg_slippage_bp = (
        total_slippage_vs_decision_bp / float(orders_filled) if orders_filled > 0 else 0.0
    )

    result: Dict[str, Any] = {
        "rtt_ms": _safe_float(rtt_ms),
        "one_way_flight_ms": _safe_float(half_rtt),
        "effective_md_delay_ms": _safe_float(extra_md_delay),
        "match_ms": _safe_float(match_ms),
        "total_action_latency_ms": _safe_float(extra_md_delay + half_rtt + match_ms),
        "signals_triggered": int(signals_triggered),
        "orders_attempted": int(orders_attempted),
        "orders_filled": int(orders_filled),
        "orders_rejected": int(orders_rejected),
        "partial_fills": int(partial_fills),
        "fill_rate": _safe_float(fill_rate),
        "avg_fill_ratio": _safe_float(avg_fill_ratio),
        "win_rate": _safe_float(win_rate),
        "gross_pnl_usd": _safe_float(total_gross_pnl_usd),
        "fees_usd": _safe_float(total_fees_usd),
        "net_pnl_usd": _safe_float(total_net_pnl_usd),
        "avg_net_pnl_bp": _safe_float(avg_net_pnl_bp),
        "avg_slippage_vs_decision_touch_bp": _safe_float(avg_slippage_bp),
        "total_notional_usd": _safe_float(total_notional_usd),
        "maker_pull_summary": {
            "total_alerts": int(maker_pull_alerts),
            "pull_bid_count": int(maker_pull_bid),
            "pull_ask_count": int(maker_pull_ask),
            "pull_both_count": int(maker_pull_both),
        },
        "decision_trace": decision_trace,
    }
    if cfg.include_trades:
        result["trades"] = trades
    return result


def simulate_latency_frontier(
    leader_tape: Sequence[TickEvent],
    follower_books: Sequence[BookSnapshot],
    rtt_grid_ms: Sequence[Union[int, float]] = DEFAULT_RTT_GRID_MS,
    taker_fee_bp: float = DEFAULT_HL_TAKER_FEE_BP,
    trade_usd: float = 5000.0,
    config: Optional[Union[LatencyFrontierConfig, Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Deterministic Colocation Latency Frontier replay across an RTT grid.

    Executes every triggered signal strictly at `arrival_ms = decision_recv_ms + rtt_ms/2 + match_ms`
    against the follower L2 orderbook standing at `arrival_ms` (never at decision-time price or mid),
    deducts exact entry/exit taker fees + spread crossing + L2 depth impact, and solves for the
    exact Breakeven Latency Threshold (`max_viable_rtt_ms`).
    """
    cfg = LatencyFrontierConfig.from_obj(config)
    sorted_rtts = sorted({_safe_float(r) for r in rtt_grid_ms if float(r) >= 0.0})
    if not sorted_rtts:
        raise ValueError("rtt_grid_ms must contain at least one non-negative RTT value")

    frontier: List[Dict[str, Any]] = []
    for rtt in sorted_rtts:
        row = _simulate_single_rtt(
            leader_tape=leader_tape,
            follower_books=follower_books,
            rtt_ms=rtt,
            taker_fee_bp=float(taker_fee_bp),
            trade_usd=float(trade_usd),
            cfg=cfg,
        )
        frontier.append(row)

    max_viable_rtt_ms, capped, verdict = _solve_breakeven_rtt(frontier)

    # Check monotonic decay across grid (within tiny floating tolerance)
    pnls = [row["net_pnl_usd"] for row in frontier]
    is_monotonic_non_increasing = all(
        pnls[i] >= pnls[i + 1] - 1e-9 for i in range(len(pnls) - 1)
    )

    tokyo_viable = bool(max_viable_rtt_ms >= TOKYO_VPS_RTT_BAND_MS[1])
    residential_viable = bool(max_viable_rtt_ms >= RESIDENTIAL_PC_RTT_BAND_MS[0])

    return {
        "rtt_grid_ms": [float(r) for r in sorted_rtts],
        "taker_fee_bp": _safe_float(taker_fee_bp),
        "exit_taker_fee_bp": _safe_float(
            taker_fee_bp if cfg.exit_taker_fee_bp is None else cfg.exit_taker_fee_bp
        ),
        "trade_usd": _safe_float(trade_usd),
        "md_delay_ms": _safe_float(cfg.md_delay_ms),
        "match_ms": _safe_float(cfg.match_ms),
        "hold_ms": _safe_float(cfg.hold_ms),
        "threshold_bp": _safe_float(cfg.threshold_bp),
        "max_quote_age_ms": _safe_float(cfg.max_quote_age_ms),
        "max_viable_rtt_ms": _safe_float(max_viable_rtt_ms),
        "breakeven_capped_at_grid_max": bool(capped),
        "colocation_verdict": verdict,
        "tokyo_vps_viable": tokyo_viable,
        "residential_pc_viable": residential_viable,
        "tokyo_vps_rtt_band_ms": [float(TOKYO_VPS_RTT_BAND_MS[0]), float(TOKYO_VPS_RTT_BAND_MS[1])],
        "residential_pc_rtt_band_ms": [
            float(RESIDENTIAL_PC_RTT_BAND_MS[0]),
            float(RESIDENTIAL_PC_RTT_BAND_MS[1]),
        ],
        "pnl_monotonic_non_increasing": bool(is_monotonic_non_increasing),
        "frontier": frontier,
    }


# ---------------------------------------------------------------------------
# Wave 33-D: Native Institutional Infrastructure Overlay
#   HL Cancel-Priority ALO Free-Cancel Option + HIP-3 Growth Mode 90% Fee-Cut
#   Net Breakeven Flip + VPIN Toxicity Guard
# ---------------------------------------------------------------------------

_W33_RISK_REDUCTION_INTENTS = frozenset({
    "REDUCE_ONLY",
    "HALT",
    "FLATTEN",
    "EMERGENCY_CLOSE",
    "STOP_EXIT",
    "CLOSE",
    "DELEVER",
    "RISK_REDUCTION",
})


def _w33_rat_norm(num: int, den: int) -> Tuple[int, int]:
    if den == 0:
        raise ValueError("Zero denominator in exact rational arithmetic")
    if den < 0:
        num, den = -num, -den
    if num == 0:
        return 0, 1
    g = math.gcd(abs(num), den)
    return num // g, den // g


def _w33_parse_dec_str(raw: str, name: str) -> Tuple[int, int]:
    s = raw.strip()
    if not s:
        raise ValueError(f"{name} cannot be empty")
    if s.lower() in ("nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"):
        raise ValueError(f"{name} must be finite, got {raw!r}")
    sign = -1 if s[0] == "-" else 1
    if s[0] in "+-":
        s = s[1:]
    if not s:
        raise ValueError(f"{name} is not a valid decimal: {raw!r}")
    exp = 0
    if "e" in s or "E" in s:
        idx = s.lower().find("e")
        mant, exp_s = s[:idx], s[idx + 1 :]
        try:
            exp = int(exp_s)
        except ValueError as exc:
            raise ValueError(f"{name} has invalid exponent: {raw!r}") from exc
    else:
        mant = s
    if mant.count(".") > 1:
        raise ValueError(f"{name} is not a valid decimal: {raw!r}")
    int_p, frac_p = mant.split(".", 1) if "." in mant else (mant, "")
    digits = int_p + frac_p
    if not digits or not digits.isdigit():
        raise ValueError(f"{name} is not a valid decimal: {raw!r}")
    scale_exp = exp - len(frac_p)
    num = sign * int(digits)
    if scale_exp >= 0:
        return _w33_rat_norm(num * (10**scale_exp), 1)
    return _w33_rat_norm(num, 10 ** (-scale_exp))


def _w33_parse_rat(
    value: Any,
    name: str,
    *,
    allow_negative: bool = False,
    allow_zero: bool = True,
) -> Tuple[int, int]:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite numeric value, got {value!r}")
    if isinstance(value, (int, np.integer)):
        num, den = int(value), 1
    elif hasattr(value, "is_finite") and hasattr(value, "as_integer_ratio"):
        if not value.is_finite():
            raise ValueError(f"{name} must be finite, got {value!r}")
        num, den = value.as_integer_ratio()
    elif isinstance(value, str):
        num, den = _w33_parse_dec_str(value, name)
    elif isinstance(value, (float, np.floating)):
        fv = float(value)
        if not math.isfinite(fv):
            raise ValueError(f"{name} must be finite, got {value!r}")
        num, den = _w33_parse_dec_str(repr(fv), name)
    else:
        raise ValueError(f"{name} has unsupported numeric type {type(value).__name__}")
    num, den = _w33_rat_norm(num, den)
    if not allow_negative and num < 0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    if not allow_zero and num == 0:
        raise ValueError(f"{name} must be non-zero, got {value!r}")
    return num, den


def _w33_rat_add(a: Tuple[int, int], b: Tuple[int, int]) -> Tuple[int, int]:
    return _w33_rat_norm(a[0] * b[1] + b[0] * a[1], a[1] * b[1])


def _w33_rat_sub(a: Tuple[int, int], b: Tuple[int, int]) -> Tuple[int, int]:
    return _w33_rat_norm(a[0] * b[1] - b[0] * a[1], a[1] * b[1])


def _w33_rat_mul(a: Tuple[int, int], b: Tuple[int, int]) -> Tuple[int, int]:
    return _w33_rat_norm(a[0] * b[0], a[1] * b[1])


def _w33_rat_cmp(a: Tuple[int, int], b: Tuple[int, int]) -> int:
    lhs = a[0] * b[1]
    rhs = b[0] * a[1]
    return -1 if lhs < rhs else (1 if lhs > rhs else 0)


def _w33_rat_str(r: Tuple[int, int], places: int = 4) -> str:
    num, den = r
    neg = num < 0
    abs_n = abs(num)
    scale = 10**places
    q, rem = divmod(abs_n * scale, den)
    if 2 * rem > den or (2 * rem == den and (q % 2 == 1)):
        q += 1
    if q == 0:
        return "0"
    whole, frac = divmod(q, scale)
    prefix = "-" if neg else ""
    if places == 0 or frac == 0:
        return f"{prefix}{whole}"
    return f"{prefix}{whole}.{str(frac).rjust(places, '0').rstrip('0')}"


def _w33_check_clock(
    telemetry_ts_ms: Optional[int],
    now_ms: Optional[int],
    max_age_ms: int,
) -> Tuple[bool, Optional[int], str]:
    if isinstance(max_age_ms, bool) or not isinstance(max_age_ms, int) or max_age_ms < 0:
        raise ValueError(f"max_age_ms must be non-negative int, got {max_age_ms!r}")
    if telemetry_ts_ms is None and now_ms is None:
        return True, None, "CLOCK_NOT_SUPPLIED"
    if telemetry_ts_ms is None or now_ms is None:
        return False, None, "INCOMPLETE_TELEMETRY_CLOCK"
    if isinstance(telemetry_ts_ms, bool) or not isinstance(telemetry_ts_ms, int) or telemetry_ts_ms < 0:
        raise ValueError(f"telemetry_ts_ms must be non-negative int, got {telemetry_ts_ms!r}")
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise ValueError(f"now_ms must be non-negative int, got {now_ms!r}")
    age_ms = now_ms - telemetry_ts_ms
    if age_ms < 0:
        return False, age_ms, "FUTURE_TELEMETRY_FAIL_CLOSED"
    if age_ms > max_age_ms:
        return False, age_ms, "STALE_TELEMETRY_FAIL_CLOSED"
    return True, age_ms, "FRESH"


def apply_wave33_infra_overlay(
    *,
    gross_dislocation_bps: Any,
    quoted_half_spread_bps: Any = "1.5",
    base_notional_usd: Any = "10000",
    tokyo_rtt_ms: Any = "8.0",
    post_only_alo: bool = True,
    cancel_priority_shield_frac: Any = "0.75",
    raw_toxic_adverse_bps: Any = "5.5",
    inventory_hedge_cost_bps: Any = "1.0",
    is_hip3_market: bool = True,
    hip3_growth_mode_enabled: bool = True,
    use_maker: bool = True,
    vpin_score: Any = "0.35",
    vpin_warn_threshold: Any = "0.65",
    vpin_halt_threshold: Any = "0.80",
    min_net_bps: Any = "0.5",
    telemetry_ts_ms: Optional[int] = None,
    now_ms: Optional[int] = None,
    max_age_ms: int = 5_000,
    reduce_only: bool = False,
    order_intent: str = "ENTRY",
    live: bool = False,
) -> Dict[str, Any]:
    """Wave 33-D native infrastructure overlay for `lead_lag_micro_alpha`.

    Enforces:
      - HL same-block Cancel-Priority ALO free-cancel option (RTT <= 40 ms)
      - HIP-3 Growth Mode 90% fee-cut (0.3/0.9 bp vs 3.0/9.0 bp) net breakeven flip tracking
      - VPIN order-flow toxicity guard (throttle at >= 0.65, hard quote-pull veto at >= 0.80)
      - Unconditional risk-reduction immunity (`reduce_only`, `HALT`, `FLATTEN`)
    """
    if live is not False:
        raise PermissionError("PAPER_SHADOW_ONLY: lead_lag_micro_alpha refuses live=True")
    for bval, bname in (
        (reduce_only, "reduce_only"),
        (post_only_alo, "post_only_alo"),
        (is_hip3_market, "is_hip3_market"),
        (hip3_growth_mode_enabled, "hip3_growth_mode_enabled"),
        (use_maker, "use_maker"),
    ):
        if not isinstance(bval, bool):
            raise ValueError(f"{bname} must be bool, got {bval!r}")

    disloc_r = _w33_parse_rat(gross_dislocation_bps, "gross_dislocation_bps", allow_negative=False)
    half_spd_r = _w33_parse_rat(quoted_half_spread_bps, "quoted_half_spread_bps", allow_negative=False)
    notional_r = _w33_parse_rat(base_notional_usd, "base_notional_usd", allow_negative=False)
    rtt_r = _w33_parse_rat(tokyo_rtt_ms, "tokyo_rtt_ms", allow_negative=False, allow_zero=False)
    shield_r = _w33_parse_rat(cancel_priority_shield_frac, "cancel_priority_shield_frac", allow_negative=False)
    if _w33_rat_cmp(shield_r, (9, 10)) > 0:
        raise ValueError("cancel_priority_shield_frac must be <= 0.90")
    toxic_r = _w33_parse_rat(raw_toxic_adverse_bps, "raw_toxic_adverse_bps", allow_negative=False)
    inv_r = _w33_parse_rat(inventory_hedge_cost_bps, "inventory_hedge_cost_bps", allow_negative=False)
    vpin_r = _w33_parse_rat(vpin_score, "vpin_score", allow_negative=False)
    vpin_warn_r = _w33_parse_rat(vpin_warn_threshold, "vpin_warn_threshold", allow_negative=False)
    vpin_halt_r = _w33_parse_rat(vpin_halt_threshold, "vpin_halt_threshold", allow_negative=False)
    if _w33_rat_cmp(vpin_r, (1, 1)) > 0 or _w33_rat_cmp(vpin_halt_r, (1, 1)) > 0:
        raise ValueError("VPIN score and thresholds must lie in [0, 1]")
    if _w33_rat_cmp(vpin_warn_r, vpin_halt_r) > 0:
        raise ValueError("vpin_warn_threshold cannot exceed vpin_halt_threshold")
    hurdle_r = _w33_parse_rat(min_net_bps, "min_net_bps", allow_negative=False)

    is_fresh, age_ms, clock_status = _w33_check_clock(telemetry_ts_ms, now_ms, max_age_ms)
    intent = str(order_intent or "ENTRY").strip().upper()
    risk_red = bool(reduce_only or intent in _W33_RISK_REDUCTION_INTENTS)

    rtt_within_window = _w33_rat_cmp(rtt_r, (40, 1)) <= 0
    cancel_priority_active = bool(post_only_alo and rtt_within_window)
    eff_shield_r = shield_r if cancel_priority_active else (0, 1)
    residual_adverse_r = _w33_rat_mul(toxic_r, _w33_rat_sub((1, 1), eff_shield_r))

    # Fee schedules: exact rational bps (per side -> x2 round-trip)
    if is_hip3_market:
        std_side_r = (3, 1) if use_maker else (9, 1)
        eff_side_r = ((3, 10) if use_maker else (9, 10)) if hip3_growth_mode_enabled else std_side_r
    else:
        std_side_r = (3, 2) if use_maker else (9, 2)
        eff_side_r = std_side_r

    std_rt_fee_r = _w33_rat_mul((2, 1), std_side_r)
    eff_rt_fee_r = _w33_rat_mul((2, 1), eff_side_r)
    fee_cut_savings_rt_r = _w33_rat_sub(std_rt_fee_r, eff_rt_fee_r)

    gross_total_r = _w33_rat_add(disloc_r, half_spd_r if use_maker else (0, 1))
    std_cost_r = _w33_rat_add(_w33_rat_add(std_rt_fee_r, residual_adverse_r), inv_r)
    eff_cost_r = _w33_rat_add(_w33_rat_add(eff_rt_fee_r, residual_adverse_r), inv_r)
    std_net_r = _w33_rat_sub(gross_total_r, std_cost_r)
    eff_net_r = _w33_rat_sub(gross_total_r, eff_cost_r)
    breakeven_flipped = bool(
        is_hip3_market and hip3_growth_mode_enabled and std_net_r[0] <= 0 and eff_net_r[0] > 0
    )

    if _w33_rat_cmp(vpin_r, vpin_halt_r) >= 0:
        vpin_regime = "TOXIC_HALT"
        vpin_mult_r = (0, 1)
        quote_pull = True
    elif _w33_rat_cmp(vpin_r, vpin_warn_r) >= 0:
        vpin_regime = "ELEVATED_TOXICITY"
        vpin_mult_r = (2, 5)
        quote_pull = False
    else:
        vpin_regime = "BENIGN"
        vpin_mult_r = (1, 1)
        quote_pull = False

    raw_vetoes: List[str] = []
    if not is_fresh:
        raw_vetoes.append(clock_status)
    if post_only_alo and not rtt_within_window:
        raw_vetoes.append("CANCEL_PRIORITY_RTT_EXCEEDED")
    if vpin_regime == "TOXIC_HALT":
        raw_vetoes.append("VPIN_TOXICITY_HARD_VETO")
    if _w33_rat_cmp(eff_net_r, hurdle_r) < 0:
        raw_vetoes.append("LEAD_LAG_NET_EDGE_BELOW_HURDLE")

    if risk_red:
        allowed = True
        eff_mult_r = (1, 1)
        veto_reasons: List[str] = []
        bypassed_vetoes = list(raw_vetoes)
        action = f"ALLOW_{intent}"
    else:
        allowed = len(raw_vetoes) == 0
        eff_mult_r = vpin_mult_r if allowed else (0, 1)
        veto_reasons = list(raw_vetoes)
        bypassed_vetoes = []
        action = "ALLOW_CANCEL_PRIORITY_MICRO_ALPHA" if allowed else "BLOCKED_ENTRY"

    eff_notional_r = _w33_rat_mul(notional_r, eff_mult_r)

    return {
        "strategy": "lead_lag_micro_alpha",
        "wave33_infra_upgraded": WAVE33_INFRA_UPGRADED,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "order_intent": intent,
        "reduce_only": risk_red,
        "risk_reduction_bypass": risk_red,
        "allowed": allowed,
        "action": action,
        "cancel_priority_active": cancel_priority_active,
        "tokyo_rtt_ms": _w33_rat_str(rtt_r, 4),
        "is_hip3_market": is_hip3_market,
        "hip3_growth_mode_enabled": hip3_growth_mode_enabled,
        "standard_rt_fee_bps": _w33_rat_str(std_rt_fee_r, 4),
        "effective_rt_fee_bps": _w33_rat_str(eff_rt_fee_r, 4),
        "fee_cut_savings_rt_bps": _w33_rat_str(fee_cut_savings_rt_r, 4),
        "residual_adverse_bps": _w33_rat_str(residual_adverse_r, 4),
        "standard_net_edge_bps": _w33_rat_str(std_net_r, 4),
        "effective_net_edge_bps": _w33_rat_str(eff_net_r, 4),
        "growth_mode_breakeven_flipped": breakeven_flipped,
        "vpin_score": _w33_rat_str(vpin_r, 4),
        "vpin_regime": vpin_regime,
        "quote_pull_recommended": quote_pull and not risk_red,
        "effective_size_mult": _w33_rat_str(eff_mult_r, 4),
        "base_notional_usd": _w33_rat_str(notional_r, 4),
        "effective_notional_usd": _w33_rat_str(eff_notional_r, 4),
        "telemetry_fresh": is_fresh,
        "telemetry_age_ms": age_ms,
        "clock_status": clock_status,
        "veto_reasons": veto_reasons,
        "bypassed_vetoes": bypassed_vetoes,
    }


__all__ = [
    "PAPER_SHADOW_ONLY",
    "EXECUTION_MODE",
    "LIVE_ORDER_CAPABLE",
    "live_order_capable",
    "WAVE33_INFRA_UPGRADED",
    "apply_wave33_infra_overlay",
    "BP_DIVISOR",
    "DEFAULT_HL_MAKER_FEE_BP",
    "DEFAULT_HL_TAKER_FEE_BP",
    "DEFAULT_INTAFACED_MAKER_FEE_BP",
    "DEFAULT_LAG_GRID_MS",
    "DEFAULT_MAX_SLIPPAGE_BP",
    "DEFAULT_RTT_GRID_MS",
    "DEFAULT_THIN_BOOK_PENALTY_BP",
    "MIN_ORDER_USD",
    "RESIDENTIAL_PC_RTT_BAND_MS",
    "TOKYO_VPS_RTT_BAND_MS",
    "BookSnapshot",
    "LatencyFrontierConfig",
    "TickEvent",
    "compute_price_discovery_share",
    "detect_lead_lag_signal_causal",
    "evaluate_lead_lag_stream_causal",
    "hayashi_yoshida_lag_profile",
    "simulate_latency_frontier",
    "walk_l2_book",
]
