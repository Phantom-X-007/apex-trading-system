"""Liquidation Cascade & OI/Funding Reflexivity Strategy Engine (`liquidation_cascade`).

Pure causal research & signal module (stdlib + numpy + pandas only; ZERO network, ZERO I/O,
ZERO wallet/key access). Implements the pre-registered specification in
`docs/pending/STRAT_LIQUIDATION_CASCADE.md` and adheres to `docs/GROUND_TRUTH.md` (§1.1, §2, §4, §5, §6).

Mathematical Specification Summary
----------------------------------
Clock & Units:
  - Hourly closed bars indexed by naive UTC bar open `t` (bar closes at `t + 1h`).
  - `close`: closing price (> 0). Missing/delisted values are NaN or <= 0.
  - `oi`: base-asset contract Open Interest (> 0, matching Hyperliquid `ctx.oi`). Never pass
    USD notional OI directly, because pure price drops would fabricate fake OI contractions.
  - `funding_1h`: hourly funding rate settled at `t + 1h` (positive => longs pay, shorts receive).
  - `volume`: hourly traded volume (>= 0; log-z-score is scale-invariant).
  - `spread_bp` (optional): observed top-of-book bid-ask spread in bp at `t + 1h`.

Strictly Causal Crowding & Flush State (`compute_crowding_state`):
  Baseline moments (mean, std) use the strictly lagged trailing window `[t - W, ..., t - 1]` so an
  extreme liquidation bar cannot contaminate its own z-score denominator:
    r_t           = ln(P_t / P_{t-1})
    price_shock_z = (r_t - mean_prev(r)) / (std_prev(r) + 1e-4)
    oi_change     = ln(OI_t / OI_{t-1})
    oi_drop       = -oi_change                              (>0 = forced liquidation contraction)
    oi_buildup_z  = (ln(OI_t) - mean_prev(ln OI)) / (std_prev(ln OI) + 1e-3)
    oi_drop_z     = (oi_drop - mean_prev(oi_drop)) / (std_prev(oi_drop) + 1e-3)
    funding_z     = (f_t - mean_prev(f)) / (std_prev(f) + 2.5e-5)
    volume_spike_z= (ln(V_t) - mean_prev(ln V)) / (std_prev(ln V) + 1e-2)

Regime Classification & Hard Toxicity Veto (`cascade_signals`):
  Regimes in:
    {'CROWDED_LONG', 'CROWDED_SHORT', 'LONG_FLUSH_REBOUND',
     'SHORT_SQUEEZE_FADE', 'TOXIC_CONTINUATION', 'NEUTRAL'}
  - TOXIC_CONTINUATION (Priority 1): Sharp price shock while OI is RISING (or unflushed extreme shock).
    Strictly vetoes contrarian targets to 0.0 (refuses to catch falling knives while OI rises) and
    immediately cancels any active rebound hold.
  - LONG_FLUSH_REBOUND / SHORT_SQUEEZE_FADE (Priority 2-3): Mechanical forced-liquidation flush
    (sharp price shock + forced OI drop + volume surge + pre-flush crowding), gated by bid-ask spread
    normalization when `spread_bp` is supplied, decaying causally over `rebound_hold_bars`.
  - CROWDED_LONG / CROWDED_SHORT (Priority 4): Elevated OI buildup + extreme funding -> light
    contrarian carry lean (`crowding_lean_mult`), subject to momentum/toxicity and spread guards.
  - Sizing: Inverse annualized volatility, strictly capped at `max_coin = 0.05` and `max_gross = 2.0`.

Execution & Cost Model (`backtest_liquidation_cascade`):
  - Closed-bar execution: signal at bar `t` close enters at `t + delay_bars` close (`held = w_exec.shift(1)`).
  - Hourly funding settlement: `-held * funding_1h` (only settlements strictly after entry up to exit).
  - Realistic friction: 4.5 bp perp taker fee + dynamic cascade-widened slippage
    `base_slip_bp * (1 + shock_mult)` + half-spread (observed or `0.5 * base_spread_bp * (1 + shock_mult)`),
    scaled by `cost_mult` (`2.0` for 2x-cost stress), plus 100 bp causal delisting exit penalty.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Any, Dict, List, Optional, Tuple, Union

import numpy as np
import pandas as pd

PAPER_SHADOW_ONLY: bool = True
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
WAVE33_INFRA_UPGRADED: bool = True
PROHIBITS_PRICE_PUSHING: bool = True
NEVER_FADES_CASCADE: bool = True

# Venue & friction constants (docs/GROUND_TRUTH.md §1.1 & §4)
PERP_TAKER_BP: float = 4.5
PERP_MAKER_BP: float = 1.5
SLIP_LARGE_BP: float = 2.0
SLIP_SMALL_BP: float = 6.0
DEFAULT_BASE_SLIP_BP: float = 4.0
DEFAULT_BASE_SPREAD_BP: float = 2.0
DELIST_PENALTY_BP: float = 100.0
HL_FUNDING_FLOOR_1H: float = 0.0000125   # 0.00125 %/h = 10.95 %/yr
HL_FUNDING_CAP_1H: float = 0.04          # 4.0 %/h venue cap
HOURS_PER_YEAR: float = 8760.0
EULER_GAMMA: float = 0.5772156649015329

# Standard APEX portfolio gates (apex/portfolio.py:26)
PORTFOLIO_GATES: Dict[str, float] = {
    "profit_factor": 1.2,
    "psr": 0.95,
    "dsr": 0.90,
    "mc_mdd_p95": 0.25,
    "min_trades": 100,
}

# Regime labels
REGIME_CROWDED_LONG: str = "CROWDED_LONG"
REGIME_CROWDED_SHORT: str = "CROWDED_SHORT"
REGIME_LONG_FLUSH_REBOUND: str = "LONG_FLUSH_REBOUND"
REGIME_SHORT_SQUEEZE_FADE: str = "SHORT_SQUEEZE_FADE"
REGIME_TOXIC_CONTINUATION: str = "TOXIC_CONTINUATION"
REGIME_NEUTRAL: str = "NEUTRAL"

VALID_REGIMES = frozenset({
    REGIME_CROWDED_LONG,
    REGIME_CROWDED_SHORT,
    REGIME_LONG_FLUSH_REBOUND,
    REGIME_SHORT_SQUEEZE_FADE,
    REGIME_TOXIC_CONTINUATION,
    REGIME_NEUTRAL,
})

FrameLike = Union[pd.DataFrame, pd.Series]


@dataclass(frozen=True)
class CascadeConfig:
    """Pre-registered parameters for the Liquidation Cascade & OI/Funding Reflexivity engine."""

    lookback: int = 168                  # 7 days of hourly bars
    min_periods: Optional[int] = None    # defaults to min(lookback, max(12, lookback // 4))
    crowd_memory: int = 12               # pre-flush crowding lookback (hours, strictly <= t-1)
    z_crowd_oi: float = 1.5              # OI buildup z-score threshold for crowding
    z_crowd_fund: float = 1.5            # funding z-score threshold for crowding
    min_funding_crowd_1h: float = 2.5e-5 # 2x HL floor (prevents false crowding at resting floor)
    z_price_shock: float = 2.0           # price return shock z-score threshold
    z_oi_drop: float = 2.0               # OI contraction z-score threshold for forced flush
    z_vol_spike: float = 1.5             # log-volume spike z-score threshold for flush sweep
    z_toxic_oi_rise: float = 0.5         # OI expansion threshold (-oi_drop_z) for toxic veto
    rebound_hold_bars: int = 6           # causal linear-decay hold horizon after flush (hours)
    crowding_lean_mult: float = 0.30     # conservative carry lean weight during CROWDED_* regimes
    max_entry_spread_bp: float = 25.0    # absolute bid-ask spread cap (bp) for entry
    max_spread_ratio: float = 2.5        # max spread / trailing median spread ratio for entry
    per_coin_vol_target: float = 0.025   # annualized vol budget per coin (2.5% -> ~15% across 36 coins)
    vol_floor_1h: float = 1e-4           # hourly volatility floor for inverse-vol scaling
    max_coin: float = 0.05               # strict mainnet pilot per-coin cap (5% of equity)
    max_gross: float = 2.0               # strict mainnet pilot gross exposure cap (2.0x equity)
    eps_ret: float = 1e-4
    eps_oi: float = 1e-3
    eps_oi_chg: float = 1e-3
    eps_funding: float = 2.5e-5
    eps_volume: float = 1e-2

    def resolved_min_periods(self) -> int:
        if self.min_periods is not None:
            return max(2, min(int(self.min_periods), int(self.lookback)))
        return max(2, min(int(self.lookback), max(12, int(self.lookback) // 4)))


@dataclass(frozen=True)
class CascadeSignals:
    """Outputs from `cascade_signals`: regimes, bounded target weights, vetoes, and causal state."""

    regimes: pd.DataFrame
    weights: pd.DataFrame
    raw_signal: pd.DataFrame
    toxicity_veto: pd.DataFrame
    spread_veto: pd.DataFrame
    state: Dict[str, pd.DataFrame]

    def __getitem__(self, key: str):
        return getattr(self, key)


@dataclass(frozen=True)
class CascadeBacktestResult:
    """Full causal backtest output: hourly PnL ledger, executed weights, regimes, and gate metrics."""

    ledger: pd.DataFrame
    weights: pd.DataFrame
    held: pd.DataFrame
    regimes: pd.DataFrame
    summary: Dict[str, float | int | bool]
    signals: CascadeSignals


# -------------------------------------------------------------------------------------- Pure math helpers
def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
    """Deterministic inverse standard normal CDF via monotonic bisection (zero scipy dependency)."""
    if not (0.0 < p < 1.0):
        raise ValueError(f"p must lie strictly inside (0, 1); got {p}")
    lo, hi = -10.0, 10.0
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        if _norm_cdf(mid) < p:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def _to_frame(x: FrameLike, default_col: str = "ASSET") -> pd.DataFrame:
    if isinstance(x, pd.DataFrame):
        return x.astype(float, copy=False)
    if isinstance(x, pd.Series):
        name = str(x.name) if x.name is not None else default_col
        return x.to_frame(name=name).astype(float, copy=False)
    raise TypeError(f"Expected pandas DataFrame or Series, got {type(x).__name__}")


def _align_panels(
    close: FrameLike,
    oi: FrameLike,
    funding_1h: FrameLike,
    volume: FrameLike,
    spread_bp: Optional[FrameLike] = None,
) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, Optional[pd.DataFrame]]:
    p = _to_frame(close)
    o = _to_frame(oi, default_col=str(p.columns[0]) if len(p.columns) else "ASSET").reindex(
        index=p.index, columns=p.columns
    )
    f = _to_frame(funding_1h, default_col=str(p.columns[0]) if len(p.columns) else "ASSET").reindex(
        index=p.index, columns=p.columns
    )
    v = _to_frame(volume, default_col=str(p.columns[0]) if len(p.columns) else "ASSET").reindex(
        index=p.index, columns=p.columns
    )
    s = (
        _to_frame(spread_bp, default_col=str(p.columns[0]) if len(p.columns) else "ASSET").reindex(
            index=p.index, columns=p.columns
        )
        if spread_bp is not None
        else None
    )
    return p, o, f, v, s


def _lagged_zscore(df: pd.DataFrame, lookback: int, min_periods: int, eps: float) -> pd.DataFrame:
    """Strictly causal z-score standardized against lagged trailing moments [t - lookback .. t - 1]."""
    prev = df.shift(1)
    mu = prev.rolling(lookback, min_periods=min_periods).mean()
    sd = prev.rolling(lookback, min_periods=min_periods).std(ddof=1)
    return (df - mu) / (sd + float(eps))


# -------------------------------------------------------------------------------------- Crowding & Flush State
def compute_crowding_state(
    close: FrameLike,
    oi: FrameLike,
    funding_1h: FrameLike,
    volume: FrameLike,
    lookback: int = 168,
    *,
    min_periods: Optional[int] = None,
    crowd_memory: int = 12,
    eps_ret: float = 1e-4,
    eps_oi: float = 1e-3,
    eps_oi_chg: float = 1e-3,
    eps_funding: float = 2.5e-5,
    eps_volume: float = 1e-2,
) -> Dict[str, pd.DataFrame]:
    """Compute strictly causal crowding and liquidation-flush z-scores per bar and coin.

    All rolling baselines use strictly lagged trailing windows `[t - lookback, ..., t - 1]` so
    extreme shock bars do not self-contaminate their variance denominators, and mutating any
    bar strictly after `t` leaves every output at `<= t` bit-for-bit invariant.
    """
    if lookback < 2:
        raise ValueError(f"lookback must be >= 2; got {lookback}")
    p, o, f, v, _ = _align_panels(close, oi, funding_1h, volume)
    min_p = (
        max(2, min(int(min_periods), int(lookback)))
        if min_periods is not None
        else max(2, min(int(lookback), max(12, int(lookback) // 4)))
    )
    mem = max(1, int(crowd_memory))

    # 1. Log price returns & shock z-score
    p_pos = p.where(p > 0.0)
    log_p = np.log(p_pos)
    log_ret = log_p.diff()
    vol_1h = log_ret.shift(1).rolling(lookback, min_periods=min_p).std(ddof=1)
    size_vol_1h = log_ret.rolling(lookback, min_periods=min_p).std(ddof=1)
    price_shock_z = _lagged_zscore(log_ret, lookback, min_p, eps_ret)

    # 2. Open Interest buildup & forced liquidation contraction z-scores
    o_pos = o.where(o > 0.0)
    log_oi = np.log(o_pos)
    oi_change = log_oi.diff()
    oi_drop = -oi_change  # positive when OI collapses (forced liquidation)
    oi_buildup_z = _lagged_zscore(log_oi, lookback, min_p, eps_oi)
    oi_drop_z = _lagged_zscore(oi_drop, lookback, min_p, eps_oi_chg)

    # 3. Funding extremity z-score
    funding_z = _lagged_zscore(f, lookback, min_p, eps_funding)

    # 4. Scale-invariant log-volume spike z-score
    v_pos = v.where(v > 0.0)
    log_vol = np.log(v_pos)
    volume_spike_z = _lagged_zscore(log_vol, lookback, min_p, eps_volume)

    # 5. Composite liquidation flush intensity (requires OI drop + directional shock + volume surge)
    oi_drop_pos = oi_drop_z.clip(lower=0.0)
    neg_px_pos = (-price_shock_z).clip(lower=0.0)
    pos_px_pos = price_shock_z.clip(lower=0.0)
    vol_boost = (1.0 + 0.25 * volume_spike_z.clip(lower=0.0, upper=6.0)).where(volume_spike_z > 0.0, 0.0)

    long_flush_intensity = np.sqrt(oi_drop_pos * neg_px_pos) * vol_boost
    short_flush_intensity = np.sqrt(oi_drop_pos * pos_px_pos) * vol_boost
    flush_intensity = long_flush_intensity - short_flush_intensity

    # 6. Pre-flush crowding state strictly before current bar ([t - crowd_memory, ..., t - 1])
    pre_oi_buildup_z = oi_buildup_z.shift(1).rolling(mem, min_periods=1).max()
    pre_funding_pos_z = funding_z.shift(1).rolling(mem, min_periods=1).max()
    pre_funding_neg_z = funding_z.shift(1).rolling(mem, min_periods=1).min()
    pre_funding_pos_raw = f.shift(1).rolling(mem, min_periods=1).max()
    pre_funding_neg_raw = f.shift(1).rolling(mem, min_periods=1).min()

    return {
        "log_ret": log_ret,
        "vol_1h": vol_1h,
        "size_vol_1h": size_vol_1h,
        "oi_change": oi_change,
        "oi_buildup_z": oi_buildup_z,
        "oi_drop_z": oi_drop_z,
        "funding_z": funding_z,
        "price_shock_z": price_shock_z,
        "volume_spike_z": volume_spike_z,
        "long_flush_intensity": long_flush_intensity,
        "short_flush_intensity": short_flush_intensity,
        "flush_intensity": flush_intensity,
        "pre_oi_buildup_z": pre_oi_buildup_z,
        "pre_funding_pos_z": pre_funding_pos_z,
        "pre_funding_neg_z": pre_funding_neg_z,
        "pre_funding_pos_raw": pre_funding_pos_raw,
        "pre_funding_neg_raw": pre_funding_neg_raw,
    }


# -------------------------------------------------------------------------------------- Regime Classifier & Weights
def cascade_signals(
    close: FrameLike,
    oi: FrameLike,
    funding_1h: FrameLike,
    volume: FrameLike,
    spread_bp: Optional[FrameLike] = None,
    *,
    cfg: Optional[CascadeConfig] = None,
    lookback: Optional[int] = None,
    max_coin: Optional[float] = None,
    max_gross: Optional[float] = None,
) -> CascadeSignals:
    """Classify liquidation/crowding regimes and compute strictly causal vol-scaled target weights.

    Enforces:
      - Hard toxicity veto: refuses to catch falling knives (or fade breakouts) while OI is rising.
      - Spread normalization gate (when `spread_bp` is supplied): defers rebound entry until
        top-of-book spread normalizes within `rebound_hold_bars`.
      - Mainnet pilot exposure limits: `|w[t, i]| <= max_coin` (default 0.05) and
        `sum_i |w[t, i]| <= max_gross` (default 2.0).
    """
    c = cfg or CascadeConfig()
    overrides = {}
    if lookback is not None:
        overrides["lookback"] = int(lookback)
    if max_coin is not None:
        overrides["max_coin"] = float(max_coin)
    if max_gross is not None:
        overrides["max_gross"] = float(max_gross)
    if overrides:
        c = replace(c, **overrides)

    if c.max_coin <= 0.0 or c.max_gross <= 0.0:
        raise ValueError("max_coin and max_gross must be strictly positive")

    p, o, f, v, s = _align_panels(close, oi, funding_1h, volume, spread_bp)
    min_p = c.resolved_min_periods()
    state = compute_crowding_state(
        p,
        o,
        f,
        v,
        lookback=c.lookback,
        min_periods=min_p,
        crowd_memory=c.crowd_memory,
        eps_ret=c.eps_ret,
        eps_oi=c.eps_oi,
        eps_oi_chg=c.eps_oi_chg,
        eps_funding=c.eps_funding,
        eps_volume=c.eps_volume,
    )

    n_bars, n_coins = p.shape
    if n_bars == 0 or n_coins == 0:
        empty_f = pd.DataFrame(index=p.index, columns=p.columns, dtype=float)
        empty_b = pd.DataFrame(index=p.index, columns=p.columns, dtype=bool)
        empty_s = pd.DataFrame(index=p.index, columns=p.columns, dtype=object)
        return CascadeSignals(
            regimes=empty_s,
            weights=empty_f,
            raw_signal=empty_f,
            toxicity_veto=empty_b,
            spread_veto=empty_b,
            state=state,
        )

    # Strictly causal spread-normalization gate (only active when spread_bp is provided)
    if s is not None:
        spread_med = s.shift(1).rolling(c.lookback, min_periods=min_p).median().clip(lower=1.0)
        # During early warmup before spread_med is available, fall back to absolute ceiling only
        spread_ratio = s / spread_med
        spread_blown_df = (
            s.isna()
            | (s < 0.0)
            | (s > c.max_entry_spread_bp)
            | (spread_ratio.notna() & (spread_ratio > c.max_spread_ratio))
        )
        spread_blown_arr = spread_blown_df.to_numpy(dtype=bool)
    else:
        spread_blown_arr = np.zeros((n_bars, n_coins), dtype=bool)

    # Extract numpy views for deterministic, strictly forward causal state transitions
    p_arr = p.to_numpy(dtype=float)
    o_arr = o.to_numpy(dtype=float)
    f_arr = f.to_numpy(dtype=float)
    pz_arr = state["price_shock_z"].to_numpy(dtype=float)
    odz_arr = state["oi_drop_z"].to_numpy(dtype=float)
    obz_arr = state["oi_buildup_z"].to_numpy(dtype=float)
    fz_arr = state["funding_z"].to_numpy(dtype=float)
    vz_arr = state["volume_spike_z"].to_numpy(dtype=float)
    oichg_arr = state["oi_change"].to_numpy(dtype=float)
    lfi_arr = state["long_flush_intensity"].to_numpy(dtype=float)
    sfi_arr = state["short_flush_intensity"].to_numpy(dtype=float)
    pre_obz_arr = state["pre_oi_buildup_z"].to_numpy(dtype=float)
    pre_fpz_arr = state["pre_funding_pos_z"].to_numpy(dtype=float)
    pre_fnz_arr = state["pre_funding_neg_z"].to_numpy(dtype=float)
    pre_fpr_arr = state["pre_funding_pos_raw"].to_numpy(dtype=float)
    pre_fnr_arr = state["pre_funding_neg_raw"].to_numpy(dtype=float)
    vol_arr = state["size_vol_1h"].to_numpy(dtype=float)

    regimes_arr = np.full((n_bars, n_coins), REGIME_NEUTRAL, dtype=object)
    raw_sig_arr = np.zeros((n_bars, n_coins), dtype=float)
    tox_veto_arr = np.zeros((n_bars, n_coins), dtype=bool)
    spr_veto_arr = np.zeros((n_bars, n_coins), dtype=bool)

    hold_h = max(1, int(c.rebound_hold_bars))

    for j in range(n_coins):
        active_dir = 0
        active_age = 0
        active_conv = 0.0

        for t in range(n_bars):
            px = p_arr[t, j]
            oi_val = o_arr[t, j]
            pz = pz_arr[t, j]
            odz = odz_arr[t, j]
            vz = vz_arr[t, j]
            oi_chg = oichg_arr[t, j]

            # 0. Invalid / missing / warmup guard
            if not (
                math.isfinite(px)
                and px > 0.0
                and math.isfinite(oi_val)
                and oi_val > 0.0
                and math.isfinite(pz)
                and math.isfinite(odz)
                and math.isfinite(oi_chg)
            ):
                active_dir = 0
                active_age = 0
                active_conv = 0.0
                regimes_arr[t, j] = REGIME_NEUTRAL
                raw_sig_arr[t, j] = 0.0
                continue

            obz = obz_arr[t, j] if math.isfinite(obz_arr[t, j]) else 0.0
            fz = fz_arr[t, j] if math.isfinite(fz_arr[t, j]) else 0.0
            f_raw = f_arr[t, j] if math.isfinite(f_arr[t, j]) else 0.0
            vz_clean = vz if math.isfinite(vz) else 0.0
            lfi = lfi_arr[t, j] if math.isfinite(lfi_arr[t, j]) else 0.0
            sfi = sfi_arr[t, j] if math.isfinite(sfi_arr[t, j]) else 0.0
            pre_obz = pre_obz_arr[t, j] if math.isfinite(pre_obz_arr[t, j]) else 0.0
            pre_fpz = pre_fpz_arr[t, j] if math.isfinite(pre_fpz_arr[t, j]) else 0.0
            pre_fnz = pre_fnz_arr[t, j] if math.isfinite(pre_fnz_arr[t, j]) else 0.0
            pre_fpr = pre_fpr_arr[t, j] if math.isfinite(pre_fpr_arr[t, j]) else 0.0
            pre_fnr = pre_fnr_arr[t, j] if math.isfinite(pre_fnr_arr[t, j]) else 0.0
            spr_blown = bool(spread_blown_arr[t, j])

            # 1. PRIORITY 1 — TOXIC_CONTINUATION (Hard Toxicity Veto)
            # Rising OI during a sharp crash or breakout = informed directional flow, NOT liquidation flush!
            # When an active rebound/fade is already open, only ADVERSE-direction shocks trigger toxic exit
            # (a favorable snapback in our trade's direction is the expected post-flush reversion, not toxicity).
            rising_oi = (oi_chg > 0.0) or (odz <= -c.z_toxic_oi_rise)
            if active_dir == 1:
                is_toxic = (
                    (pz <= -c.z_price_shock and rising_oi)
                    or (pz <= -1.5 * c.z_price_shock and odz < 0.5 * c.z_oi_drop)
                    or (pz <= -1.0 and oi_chg > 0.0)
                )
            elif active_dir == -1:
                is_toxic = (
                    (pz >= c.z_price_shock and rising_oi)
                    or (pz >= 1.5 * c.z_price_shock and odz < 0.5 * c.z_oi_drop)
                    or (pz >= 1.0 and oi_chg > 0.0)
                )
            else:
                is_crash_toxic = (pz <= -c.z_price_shock) and rising_oi
                is_breakout_toxic = (pz >= c.z_price_shock) and rising_oi
                is_unflushed_extreme = (abs(pz) >= 1.5 * c.z_price_shock) and (odz < 0.5 * c.z_oi_drop)
                is_toxic = is_crash_toxic or is_breakout_toxic or is_unflushed_extreme

            if is_toxic:
                active_dir = 0
                active_age = 0
                active_conv = 0.0
                regimes_arr[t, j] = REGIME_TOXIC_CONTINUATION
                tox_veto_arr[t, j] = True
                raw_sig_arr[t, j] = 0.0
                continue

            # 2. PRIORITY 2 & 3 — Mechanical Liquidation Flush Onset (LONG_FLUSH_REBOUND / SHORT_SQUEEZE_FADE)
            pre_long_crowded = (
                (pre_obz >= c.z_crowd_oi and (pre_fpz >= c.z_crowd_fund or pre_fpr >= c.min_funding_crowd_1h))
                or (odz >= 1.5 * c.z_oi_drop and pre_obz >= 0.5 * c.z_crowd_oi and pre_fpr > 0.0)
            )
            pre_short_crowded = (
                (pre_obz >= c.z_crowd_oi and (pre_fnz <= -c.z_crowd_fund or pre_fnr <= -c.min_funding_crowd_1h))
                or (odz >= 1.5 * c.z_oi_drop and pre_obz >= 0.5 * c.z_crowd_oi and pre_fnr < 0.0)
            )

            is_long_flush = (
                pz <= -c.z_price_shock
                and odz >= c.z_oi_drop
                and oi_chg < 0.0
                and vz_clean >= c.z_vol_spike
                and pre_long_crowded
            )
            is_short_flush = (
                pz >= c.z_price_shock
                and odz >= c.z_oi_drop
                and oi_chg < 0.0
                and vz_clean >= c.z_vol_spike
                and pre_short_crowded
            )

            if is_long_flush:
                active_dir = 1
                active_age = 0
                active_conv = min(1.0, max(0.25, lfi / 4.0))
            elif is_short_flush:
                active_dir = -1
                active_age = 0
                active_conv = min(1.0, max(0.25, sfi / 4.0))
            elif active_dir != 0:
                active_age += 1
                if active_age >= hold_h:
                    active_dir = 0
                    active_age = 0
                    active_conv = 0.0

            if active_dir != 0:
                regimes_arr[t, j] = REGIME_LONG_FLUSH_REBOUND if active_dir > 0 else REGIME_SHORT_SQUEEZE_FADE
                if spr_blown:
                    spr_veto_arr[t, j] = True
                    raw_sig_arr[t, j] = 0.0
                else:
                    decay = 1.0 - (float(active_age) / float(hold_h))
                    raw_sig_arr[t, j] = float(active_dir) * active_conv * decay
                continue

            # 3. PRIORITY 4 — Pre-Cascade Crowding Regimes (CROWDED_LONG / CROWDED_SHORT)
            is_crowded_long = (
                obz >= c.z_crowd_oi and fz >= c.z_crowd_fund and f_raw >= c.min_funding_crowd_1h
            )
            is_crowded_short = (
                obz >= c.z_crowd_oi and fz <= -c.z_crowd_fund and f_raw <= -c.min_funding_crowd_1h
            )

            if is_crowded_long:
                regimes_arr[t, j] = REGIME_CROWDED_LONG
                if oi_chg > 0.0 and pz >= 1.5:
                    # Do not short into active rising-OI upward momentum
                    tox_veto_arr[t, j] = True
                    raw_sig_arr[t, j] = 0.0
                elif spr_blown:
                    spr_veto_arr[t, j] = True
                    raw_sig_arr[t, j] = 0.0
                else:
                    conv = min(1.0, max(0.25, (obz + fz) / 6.0))
                    raw_sig_arr[t, j] = -c.crowding_lean_mult * conv
            elif is_crowded_short:
                regimes_arr[t, j] = REGIME_CROWDED_SHORT
                if oi_chg > 0.0 and pz <= -1.5:
                    # Never buy a falling knife while OI is rising
                    tox_veto_arr[t, j] = True
                    raw_sig_arr[t, j] = 0.0
                elif spr_blown:
                    spr_veto_arr[t, j] = True
                    raw_sig_arr[t, j] = 0.0
                else:
                    conv = min(1.0, max(0.25, (obz + abs(fz)) / 6.0))
                    raw_sig_arr[t, j] = c.crowding_lean_mult * conv
            else:
                regimes_arr[t, j] = REGIME_NEUTRAL
                raw_sig_arr[t, j] = 0.0

    # Volatility-scaled bounded target weights (strictly causal, capped at max_coin & max_gross)
    ann_vol = np.where(
        np.isfinite(vol_arr) & (vol_arr >= 0.0),
        np.maximum(vol_arr, c.vol_floor_1h) * math.sqrt(HOURS_PER_YEAR),
        np.nan,
    )
    with np.errstate(divide="ignore", invalid="ignore"):
        w_uncapped = np.where(np.isfinite(ann_vol) & (ann_vol > 0.0), raw_sig_arr * (c.per_coin_vol_target / ann_vol), 0.0)

    # Belt-and-suspenders hard toxicity veto & alive price guard
    alive = np.isfinite(p_arr) & (p_arr > 0.0)
    w_capped = np.where(alive & (~tox_veto_arr), np.clip(w_uncapped, -c.max_coin, c.max_coin), 0.0)

    # Row-wise gross exposure cap (preserves per-coin cap since scale factor <= 1.0)
    row_gross = np.sum(np.abs(w_capped), axis=1, keepdims=True)
    scale = np.where(row_gross > c.max_gross, c.max_gross / np.where(row_gross > 0.0, row_gross, 1.0), 1.0)
    w_final = w_capped * scale

    return CascadeSignals(
        regimes=pd.DataFrame(regimes_arr, index=p.index, columns=p.columns),
        weights=pd.DataFrame(w_final, index=p.index, columns=p.columns, dtype=float),
        raw_signal=pd.DataFrame(raw_sig_arr, index=p.index, columns=p.columns, dtype=float),
        toxicity_veto=pd.DataFrame(tox_veto_arr, index=p.index, columns=p.columns, dtype=bool),
        spread_veto=pd.DataFrame(spr_veto_arr, index=p.index, columns=p.columns, dtype=bool),
        state=state,
    )


# -------------------------------------------------------------------------------------- Dynamic Cost & Backtest Engine
def compute_cascade_shock_multiplier(
    state: Dict[str, pd.DataFrame],
    *,
    alpha_px: float = 0.5,
    alpha_oi: float = 0.5,
    max_shock_mult: float = 5.0,
) -> pd.DataFrame:
    """Strictly causal cascade slippage/spread multiplier (>= 0).

    At a 3-sigma price & OI liquidation shock (`|price_shock_z| = 3`, `oi_drop_z = 3`),
    `shock_mult = 2.0`, widening slippage and synthetic spread by `1 + shock_mult = 3.0x`.
    """
    px_excess = (state["price_shock_z"].abs() - 1.0).clip(lower=0.0).fillna(0.0)
    oi_excess = (state["oi_drop_z"] - 1.0).clip(lower=0.0).fillna(0.0)
    return (float(alpha_px) * px_excess + float(alpha_oi) * oi_excess).clip(lower=0.0, upper=float(max_shock_mult))


def _probabilistic_sharpe_ratio(r: pd.Series, sr_benchmark: float = 0.0) -> float:
    n = len(r)
    if n < 10:
        return 0.0
    arr = r.to_numpy(dtype=float)
    sd = float(np.std(arr, ddof=1))
    if not (math.isfinite(sd) and sd > 0.0):
        return 0.0
    mu = float(np.mean(arr))
    sr = mu / sd
    z = (arr - mu) / sd
    g3 = float(np.mean(z ** 3))
    g4 = float(np.mean(z ** 4))
    denom_sq = max(1.0 - g3 * sr + ((g4 - 1.0) / 4.0) * (sr ** 2), 1e-12)
    return float(_norm_cdf((sr - sr_benchmark) * math.sqrt(n - 1.0) / math.sqrt(denom_sq)))


def _expected_max_sharpe(n_trials: int, var_sr: float) -> float:
    if n_trials <= 1 or var_sr <= 0.0:
        return 0.0
    z1 = _norm_ppf(1.0 - 1.0 / float(n_trials))
    z2 = _norm_ppf(1.0 - 1.0 / (float(n_trials) * math.e))
    return math.sqrt(var_sr) * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)


def _block_bootstrap_mdd_p95(
    r: pd.Series,
    *,
    block_len: int = 24,
    n_boot: int = 400,
    seed: int = 20261122,
) -> float:
    """Deterministic stationary-style block bootstrap 95th-percentile max drawdown."""
    arr = r.dropna().to_numpy(dtype=float)
    n = len(arr)
    if n < 2:
        return 0.0
    blk = max(1, min(int(block_len), n))
    n_blocks = int(math.ceil(n / blk))
    rng = np.random.default_rng(seed)
    max_start = max(1, n - blk + 1)
    mdds = np.empty(n_boot, dtype=float)
    for b in range(n_boot):
        starts = rng.integers(0, max_start, size=n_blocks)
        sample = np.concatenate([arr[s : s + blk] for s in starts])[:n]
        eq = np.cumprod(1.0 + np.clip(sample, -0.99, 10.0))
        peak = np.maximum.accumulate(np.maximum(eq, 1e-12))
        mdds[b] = float(np.max(1.0 - eq / peak))
    return float(np.percentile(mdds, 95))


def _count_discrete_trades(held: pd.DataFrame) -> int:
    """Count discrete position entries or direction flips across all coins."""
    if held.empty:
        return 0
    arr = held.to_numpy(dtype=float)
    sgn = np.where(np.abs(arr) > 1e-12, np.sign(arr), 0.0)
    prev = np.vstack([np.zeros((1, sgn.shape[1])), sgn[:-1]])
    entries = (sgn != 0.0) & (sgn != prev)
    return int(np.sum(entries))


def summarize_backtest(
    ledger: pd.DataFrame,
    held: pd.DataFrame,
    *,
    n_trials: int = 1,
    var_sr_trials: float = 0.0,
    bootstrap_seed: int = 20261122,
) -> Dict[str, float | int | bool]:
    """Compute hourly & daily Sharpe, drawdown, profit factor, PSR, DSR, bootstrap MDD, and gate checks."""
    r = ledger["net"].dropna()
    n_h = len(r)
    if n_h < 2:
        return {
            "hours": n_h,
            "days": 0,
            "sharpe_1h": 0.0,
            "sharpe": 0.0,
            "ann_return": 0.0,
            "total_return": 0.0,
            "max_dd": 0.0,
            "profit_factor": 0.0,
            "trades": 0,
            "psr": 0.0,
            "dsr": 0.0,
            "mc_mdd_p95": 0.0,
            "avg_gross": 0.0,
            "max_gross": 0.0,
            "ann_turnover": 0.0,
            "total_price_pnl": 0.0,
            "total_funding_pnl": 0.0,
            "total_cost": 0.0,
            "passes_portfolio_gates": False,
        }

    sd_h = float(r.std(ddof=1))
    sharpe_1h = float(r.mean()) / sd_h * math.sqrt(HOURS_PER_YEAR) if sd_h > 0.0 else 0.0

    # Daily-resampled returns when DatetimeIndex spans multiple days (APEX standard: sqrt(365))
    if isinstance(ledger.index, pd.DatetimeIndex):
        eq_daily = ledger["equity"].resample("1D").last().dropna()
        r_daily = eq_daily.pct_change().dropna()
    else:
        r_daily = pd.Series(dtype=float)

    if len(r_daily) >= 2:
        sd_d = float(r_daily.std(ddof=1))
        sharpe_daily = float(r_daily.mean()) / sd_d * math.sqrt(365.0) if sd_d > 0.0 else 0.0
        metric_stream = r_daily
        blk_len = 5
    else:
        sharpe_daily = sharpe_1h
        metric_stream = r
        blk_len = 24

    eq = ledger["equity"].to_numpy(dtype=float)
    peak = np.maximum.accumulate(np.maximum(eq, 1e-12))
    max_dd = float(np.max(1.0 - eq / peak)) if len(eq) else 0.0
    total_ret = float(eq[-1] - 1.0) if len(eq) else 0.0
    ann_ret = float(r.mean()) * HOURS_PER_YEAR

    pos_sum = float(r[r > 0.0].sum())
    neg_sum = float((-r[r < 0.0]).sum())
    profit_factor = pos_sum / neg_sum if neg_sum > 0.0 else (float("inf") if pos_sum > 0.0 else 0.0)

    trades = _count_discrete_trades(held)
    psr = _probabilistic_sharpe_ratio(metric_stream, sr_benchmark=0.0)
    dsr_bench = _expected_max_sharpe(int(n_trials), float(var_sr_trials))
    dsr = _probabilistic_sharpe_ratio(metric_stream, sr_benchmark=dsr_bench)
    mc_mdd_p95 = _block_bootstrap_mdd_p95(metric_stream, block_len=blk_len, seed=bootstrap_seed)

    passes_gates = bool(
        profit_factor > PORTFOLIO_GATES["profit_factor"]
        and psr > PORTFOLIO_GATES["psr"]
        and dsr > PORTFOLIO_GATES["dsr"]
        and mc_mdd_p95 < PORTFOLIO_GATES["mc_mdd_p95"]
        and trades >= PORTFOLIO_GATES["min_trades"]
    )

    return {
        "hours": int(n_h),
        "days": int(len(r_daily)),
        "sharpe_1h": round(sharpe_1h, 4),
        "sharpe": round(sharpe_daily, 4),
        "ann_return": round(ann_ret, 5),
        "total_return": round(total_ret, 5),
        "max_dd": round(max_dd, 5),
        "profit_factor": round(profit_factor, 4) if math.isfinite(profit_factor) else float("inf"),
        "trades": int(trades),
        "psr": round(psr, 4),
        "dsr": round(dsr, 4),
        "mc_mdd_p95": round(mc_mdd_p95, 5),
        "avg_gross": round(float(ledger["gross_exposure"].mean()), 4),
        "max_gross": round(float(ledger["gross_exposure"].max()), 4),
        "ann_turnover": round(float(ledger["turnover"].mean()) * HOURS_PER_YEAR, 2),
        "total_price_pnl": round(float(ledger["price_pnl"].sum()), 6),
        "total_funding_pnl": round(float(ledger["funding_pnl"].sum()), 6),
        "total_cost": round(float(ledger["cost"].sum()), 6),
        "passes_portfolio_gates": passes_gates,
    }


def backtest_liquidation_cascade(
    close: FrameLike,
    oi: FrameLike,
    funding_1h: FrameLike,
    volume: FrameLike,
    spread_bp: Optional[FrameLike] = None,
    *,
    cfg: Optional[CascadeConfig] = None,
    fee_bp: float = PERP_TAKER_BP,
    base_slip_bp: Optional[float] = DEFAULT_BASE_SLIP_BP,
    base_spread_bp: float = DEFAULT_BASE_SPREAD_BP,
    delay_bars: int = 0,
    cost_mult: float = 1.0,
    delist_penalty_bp: float = DELIST_PENALTY_BP,
    alpha_px: float = 0.5,
    alpha_oi: float = 0.5,
    max_shock_mult: float = 5.0,
    n_trials: int = 1,
    var_sr_trials: float = 0.0,
    bootstrap_seed: int = 20261122,
) -> CascadeBacktestResult:
    """Strictly causal hourly backtest with realistic cascade execution frictions.

    Features:
      - Hourly funding settlement: `-held * funding_1h` (long pays positive rate; entry bar excluded).
      - Dynamic cascade-widened slippage: `base_slip_bp * (1 + shock_mult)` per side (or volume-tiered
        2 bp top-10 / 6 bp others if `base_slip_bp=None`).
      - Half-spread cost: `0.5 * spread_bp` if provided, else `0.5 * base_spread_bp * (1 + shock_mult)`.
      - Perp taker fee: `4.5 bp` default (`PERP_TAKER_BP`).
      - 1-bar execution delay stress mode: `delay_bars=1`.
      - 2x-cost stress mode: `cost_mult=2.0`.
    """
    if delay_bars < 0:
        raise ValueError(f"delay_bars must be >= 0; got {delay_bars}")
    if cost_mult < 0.0:
        raise ValueError(f"cost_mult must be >= 0.0; got {cost_mult}")

    p, o, f, v, s = _align_panels(close, oi, funding_1h, volume, spread_bp)
    sig = cascade_signals(p, o, f, v, spread_bp=s, cfg=cfg)
    w_sig = sig.weights

    # 1. Execution delay stress (d=0: execute at bar t close; d=1: execute 1 bar later)
    if delay_bars > 0:
        w_exec = w_sig.shift(int(delay_bars)).fillna(0.0)
    else:
        w_exec = w_sig.copy()

    # Enforce causal alive-price guard at execution time (cannot hold/open on a missing/delisted bar)
    alive = p.notna() & (p > 0.0)
    w_exec = w_exec.where(alive, 0.0)

    # Position held across hour t ([t, t + 1h)) was established at bar t - 1's close
    held = w_exec.shift(1).fillna(0.0)
    turnover_mat = w_exec.diff().abs().fillna(w_exec.abs())

    # 2. Price return PnL over hour t (close[t-1] -> close[t])
    ret = p.where(alive).pct_change(fill_method=None).fillna(0.0)
    price_pnl = (held * ret).sum(axis=1)

    # 3. Hourly funding PnL (long pays positive rate; entry bar settlement is not paid)
    f_clean = f.fillna(0.0)
    funding_pnl = (-held * f_clean).sum(axis=1)

    # 4. Dynamic cascade slippage & half-spread costs at execution bar t
    shock_mult = compute_cascade_shock_multiplier(
        sig.state, alpha_px=alpha_px, alpha_oi=alpha_oi, max_shock_mult=max_shock_mult
    )

    if base_slip_bp is None:
        # Volume-tiered slippage matching docs/GROUND_TRUTH.md §1.1 (2 bp top-10, 6 bp others)
        c_lb = (cfg or CascadeConfig()).lookback
        v_trail = v.rolling(c_lb, min_periods=max(2, c_lb // 4)).mean()
        v_rank = v_trail.rank(axis=1, ascending=False, method="first")
        base_slip_df = pd.DataFrame(
            np.where(v_rank.to_numpy() <= 10.0, SLIP_LARGE_BP, SLIP_SMALL_BP),
            index=p.index,
            columns=p.columns,
        )
    else:
        base_slip_df = pd.DataFrame(float(base_slip_bp), index=p.index, columns=p.columns)

    slip_bp_mat = base_slip_df * (1.0 + shock_mult)
    if s is not None:
        half_spread_bp_mat = 0.5 * s.clip(lower=0.0).fillna(float(base_spread_bp) * (1.0 + shock_mult))
    else:
        half_spread_bp_mat = 0.5 * float(base_spread_bp) * (1.0 + shock_mult)

    cm = float(cost_mult) * 1e-4
    fee_cost = (turnover_mat * float(fee_bp) * cm).sum(axis=1)
    slippage_cost = (turnover_mat * slip_bp_mat * cm).sum(axis=1)
    spread_cost = (turnover_mat * half_spread_bp_mat * cm).sum(axis=1)

    # Causal delisting exit penalty: held into bar t, price disappeared at bar t
    delisted_now = (held.abs() > 0.0) & (~alive)
    delist_cost = (held.abs().where(delisted_now, 0.0) * float(delist_penalty_bp) * cm).sum(axis=1)

    total_cost = fee_cost + slippage_cost + spread_cost + delist_cost
    gross_pnl = price_pnl + funding_pnl
    net = gross_pnl - total_cost
    equity = (1.0 + net.clip(lower=-0.99)).cumprod()

    ledger = pd.DataFrame(
        {
            "price_pnl": price_pnl,
            "funding_pnl": funding_pnl,
            "fee_cost": fee_cost,
            "slippage_cost": slippage_cost,
            "spread_cost": spread_cost,
            "delist_cost": delist_cost,
            "cost": total_cost,
            "gross_pnl": gross_pnl,
            "net": net,
            "equity": equity,
            "gross_exposure": held.abs().sum(axis=1),
            "net_exposure": held.sum(axis=1),
            "turnover": turnover_mat.sum(axis=1),
            "active_positions": (held.abs() > 1e-12).sum(axis=1).astype(int),
        },
        index=p.index,
    )

    summary = summarize_backtest(
        ledger, held, n_trials=n_trials, var_sr_trials=var_sr_trials, bootstrap_seed=bootstrap_seed
    )
    return CascadeBacktestResult(
        ledger=ledger,
        weights=w_sig,
        held=held,
        regimes=sig.regimes,
        summary=summary,
        signals=sig,
    )


# -------------------------------------------------------------------------------------- Shuffled-Label Null Control
def shuffled_return_null_control(
    close: FrameLike,
    oi: FrameLike,
    funding_1h: FrameLike,
    volume: FrameLike,
    spread_bp: Optional[FrameLike] = None,
    *,
    n_draws: int = 20,
    seed: int = 20261122,
    mode: str = "label_shuffle",
    **backtest_kwargs,
) -> Dict[str, object]:
    """Deterministic shuffled-label null control (`docs/GROUND_TRUTH.md` §5 & §6.5).

    Modes:
      - `'label_shuffle'`: Preserves the exact causal held weights & costs, and randomly permutes
        the time index of forward hourly returns and funding settlements (`(ret, funding_1h)`).
        Destroys signal-to-future alignment while holding exposure and friction identical.
      - `'full_pipeline'`: Permutes hourly log-returns, rebuilds synthetic price paths from the
        shuffled returns (and independently permutes funding/OI changes), then runs the full
        `backtest_liquidation_cascade` end-to-end. Any hidden lookahead bug would produce a high
        Sharpe here; a genuinely causal engine yields near-zero / negative Sharpe.
    """
    if n_draws < 1:
        raise ValueError("n_draws must be >= 1")
    p, o, f, v, s = _align_panels(close, oi, funding_1h, volume, spread_bp)
    rng = np.random.default_rng(seed)
    sharpes = []

    if mode == "label_shuffle":
        base = backtest_liquidation_cascade(p, o, f, v, spread_bp=s, **backtest_kwargs)
        held = base.held
        alive = p.notna() & (p > 0.0)
        ret = p.where(alive).pct_change(fill_method=None).fillna(0.0).to_numpy(dtype=float)
        fund = f.fillna(0.0).to_numpy(dtype=float)
        cost = base.ledger["cost"].to_numpy(dtype=float)
        held_arr = held.to_numpy(dtype=float)
        n_bars = len(p)

        for _ in range(n_draws):
            perm = rng.permutation(n_bars)
            net_draw = np.sum(held_arr * ret[perm] - held_arr * fund[perm], axis=1) - cost
            sd = float(np.std(net_draw, ddof=1)) if n_bars >= 2 else 0.0
            sr = float(np.mean(net_draw)) / sd * math.sqrt(HOURS_PER_YEAR) if sd > 0.0 else 0.0
            sharpes.append(sr)
    elif mode == "full_pipeline":
        p_pos = p.where(p > 0.0)
        log_ret = np.log(p_pos).diff().fillna(0.0).to_numpy(dtype=float)
        p0 = p_pos.iloc[0].fillna(100.0).to_numpy(dtype=float)
        o_pos = o.where(o > 0.0)
        oi_dlog = np.log(o_pos).diff().fillna(0.0).to_numpy(dtype=float)
        o0 = o_pos.iloc[0].fillna(1000.0).to_numpy(dtype=float)
        f_arr = f.fillna(0.0).to_numpy(dtype=float)
        v_arr = v.fillna(0.0).to_numpy(dtype=float)
        n_bars = len(p)

        for _ in range(n_draws):
            perm_r = rng.permutation(n_bars)
            perm_o = rng.permutation(n_bars)
            perm_f = rng.permutation(n_bars)
            perm_v = rng.permutation(n_bars)
            p_shuf = pd.DataFrame(p0 * np.exp(np.cumsum(log_ret[perm_r], axis=0)), index=p.index, columns=p.columns)
            o_shuf = pd.DataFrame(o0 * np.exp(np.cumsum(oi_dlog[perm_o], axis=0)), index=p.index, columns=p.columns)
            f_shuf = pd.DataFrame(f_arr[perm_f], index=p.index, columns=p.columns)
            v_shuf = pd.DataFrame(v_arr[perm_v], index=p.index, columns=p.columns)
            res = backtest_liquidation_cascade(p_shuf, o_shuf, f_shuf, v_shuf, spread_bp=s, **backtest_kwargs)
            sharpes.append(float(res.summary["sharpe_1h"]))
    else:
        raise ValueError(f"Unknown null-control mode: {mode!r}")

    arr = np.asarray(sharpes, dtype=float)
    return {
        "mode": mode,
        "n_draws": int(n_draws),
        "mean_sharpe": round(float(np.mean(arr)), 4),
        "median_sharpe": round(float(np.median(arr)), 4),
        "std_sharpe": round(float(np.std(arr, ddof=1)) if len(arr) > 1 else 0.0, 4),
        "max_sharpe": round(float(np.max(arr)), 4),
        "sharpes": [round(float(x), 4) for x in arr],
    }


# ---------------------------------------------------------------------------
# Wave 33-D: Native Institutional Infrastructure Overlay
#   O2 "Cascades Continue" Inverse C244 Confirmation +
#   Weekend-Fade Cascade Veto Export + O4 Manipulation Veto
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


def _w33_rat_sub(a: Tuple[int, int], b: Tuple[int, int]) -> Tuple[int, int]:
    return _w33_rat_norm(a[0] * b[1] - b[0] * a[1], a[1] * b[1])


def _w33_rat_mul(a: Tuple[int, int], b: Tuple[int, int]) -> Tuple[int, int]:
    return _w33_rat_norm(a[0] * b[0], a[1] * b[1])


def _w33_rat_div(a: Tuple[int, int], b: Tuple[int, int]) -> Tuple[int, int]:
    return _w33_rat_norm(a[0] * b[1], a[1] * b[0])


def _w33_rat_cmp(a: Tuple[int, int], b: Tuple[int, int]) -> int:
    lhs = a[0] * b[1]
    rhs = b[0] * a[1]
    return -1 if lhs < rhs else (1 if lhs > rhs else 0)


def _w33_rat_str(r: Tuple[int, int], places: int = 6) -> str:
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


def export_weekend_fade_cascade_veto(
    *,
    coin: str,
    cascade_direction: int,
    cluster_notional_usd: str,
    momentum_pct: str,
    o2_active: bool,
) -> Dict[str, Any]:
    """Export machine-readable O2 cascade veto contract for the Weekend-Fade desk."""
    return {
        "coin": str(coin).strip().upper(),
        "veto_weekend_fade": bool(o2_active and cascade_direction != 0),
        "cascade_direction": int(cascade_direction),
        "blocked_fade_direction": int(-cascade_direction) if (o2_active and cascade_direction != 0) else 0,
        "cluster_notional_usd": str(cluster_notional_usd),
        "momentum_pct": str(momentum_pct),
        "rule": "O2_VETO_ON_WEEKEND_FADE_INVERSE_C244",
    }


def apply_wave33_infra_overlay(
    *,
    coin: str = "BTC",
    proposed_direction: int = -1,
    mark_px: Any = "60000",
    prev_mark_px: Any = "60300",
    dense_cluster_side: Optional[str] = "LONG",
    cluster_distance_pct: Optional[Any] = "0.015",
    cluster_notional_usd: Any = "2500000",
    cluster_oi_share: Any = "0.015",
    cluster_depth_ratio: Any = "2.5",
    min_cluster_notional_usd: Any = "1000000",
    min_cluster_oi_share: Any = "0.005",
    min_cluster_depth_ratio: Any = "1.5",
    min_momentum_pct: Any = "0.002",
    base_notional_usd: Any = "10000",
    o4_manipulation_veto: bool = False,
    o4_manipulation_score: Any = "0",
    telemetry_ts_ms: Optional[int] = None,
    now_ms: Optional[int] = None,
    max_age_ms: int = 60_000,
    reduce_only: bool = False,
    order_intent: str = "ENTRY",
    live: bool = False,
) -> Dict[str, Any]:
    """Wave 33-D native infrastructure overlay for `liquidation_cascade`.

    Enforces:
      - O2 "cascades continue" (inverse C244): refuses any contrarian fade opposing an
        active dense liquidation cluster cascade (`C244_CASCADE_FADE_PROHIBITED`)
      - Exports structured `weekend_fade_veto` contract blocking Weekend-Fade against O2 flows
      - Hard Line 1 compliance (`PROHIBITS_PRICE_PUSHING=True`, `NEVER_FADES_CASCADE=True`)
      - O4 manipulation radar veto & unconditional risk-reduction immunity
    """
    if live is not False:
        raise PermissionError("PAPER_SHADOW_ONLY: liquidation_cascade refuses live=True")
    if not isinstance(reduce_only, bool) or not isinstance(o4_manipulation_veto, bool):
        raise ValueError("reduce_only and o4_manipulation_veto must be bool")
    sym = str(coin or "").strip().upper()
    if not sym:
        raise ValueError("coin must be a non-empty string")
    if isinstance(proposed_direction, bool) or proposed_direction not in (-1, 0, 1):
        raise ValueError(f"proposed_direction must be -1, 0, or 1, got {proposed_direction!r}")

    mark_r = _w33_parse_rat(mark_px, "mark_px", allow_negative=False, allow_zero=False)
    prev_r = _w33_parse_rat(prev_mark_px, "prev_mark_px", allow_negative=False, allow_zero=False)
    cl_ntl_r = _w33_parse_rat(cluster_notional_usd, "cluster_notional_usd", allow_negative=False)
    cl_oi_r = _w33_parse_rat(cluster_oi_share, "cluster_oi_share", allow_negative=False)
    cl_dep_r = _w33_parse_rat(cluster_depth_ratio, "cluster_depth_ratio", allow_negative=False)
    min_ntl_r = _w33_parse_rat(min_cluster_notional_usd, "min_cluster_notional_usd", allow_negative=False)
    min_oi_r = _w33_parse_rat(min_cluster_oi_share, "min_cluster_oi_share", allow_negative=False)
    min_dep_r = _w33_parse_rat(min_cluster_depth_ratio, "min_cluster_depth_ratio", allow_negative=False)
    min_mom_r = _w33_parse_rat(min_momentum_pct, "min_momentum_pct", allow_negative=False)
    dist_r = None if cluster_distance_pct is None else _w33_parse_rat(cluster_distance_pct, "cluster_distance_pct", allow_negative=False)
    notional_r = _w33_parse_rat(base_notional_usd, "base_notional_usd", allow_negative=False)
    o4_r = _w33_parse_rat(o4_manipulation_score, "o4_manipulation_score", allow_negative=False)
    if _w33_rat_cmp(o4_r, (1, 1)) > 0:
        raise ValueError("o4_manipulation_score must lie in [0, 1]")

    cl_side = None if dense_cluster_side is None else str(dense_cluster_side).strip().upper()
    if cl_side is not None and cl_side not in ("LONG", "SHORT"):
        raise ValueError(f"dense_cluster_side must be 'LONG', 'SHORT', or None, got {dense_cluster_side!r}")

    is_fresh, age_ms, clock_status = _w33_check_clock(telemetry_ts_ms, now_ms, max_age_ms)
    intent = str(order_intent or "ENTRY").strip().upper()
    risk_red = bool(reduce_only or intent in _W33_RISK_REDUCTION_INTENTS)

    mom_r = _w33_rat_div(_w33_rat_sub(mark_r, prev_r), prev_r)
    in_magnet_band = bool(
        dist_r is not None
        and _w33_rat_cmp(dist_r, (1, 1_000)) >= 0
        and _w33_rat_cmp(dist_r, (5, 100)) <= 0
    )
    is_dense = bool(
        cl_side is not None
        and in_magnet_band
        and _w33_rat_cmp(cl_ntl_r, min_ntl_r) >= 0
        and _w33_rat_cmp(cl_oi_r, min_oi_r) >= 0
        and _w33_rat_cmp(cl_dep_r, min_dep_r) >= 0
    )

    cascade_dir = 0
    if is_dense:
        neg_min_mom = (-min_mom_r[0], min_mom_r[1])
        if cl_side == "LONG" and _w33_rat_cmp(mom_r, neg_min_mom) <= 0:
            cascade_dir = -1
        elif cl_side == "SHORT" and _w33_rat_cmp(mom_r, min_mom_r) >= 0:
            cascade_dir = 1

    o2_active = cascade_dir != 0
    o2_confirmed = bool(o2_active and proposed_direction == cascade_dir)
    is_c244_fade = bool(o2_active and proposed_direction == -cascade_dir)
    o4_triggered = bool(o4_manipulation_veto or _w33_rat_cmp(o4_r, (70, 100)) >= 0)

    raw_vetoes: List[str] = []
    if not is_fresh:
        raw_vetoes.append(clock_status)
    if o4_triggered:
        raw_vetoes.append("O4_MANIPULATION_SELF_DEFENCE")
    if is_c244_fade:
        raw_vetoes.append("C244_CASCADE_FADE_PROHIBITED")

    if risk_red:
        allowed = True
        eff_mult_r = (1, 1)
        veto_reasons: List[str] = []
        bypassed_vetoes = list(raw_vetoes)
        action = f"ALLOW_{intent}"
    else:
        allowed = len(raw_vetoes) == 0
        eff_mult_r = (1, 1) if allowed else (0, 1)
        veto_reasons = list(raw_vetoes)
        bypassed_vetoes = []
        action = "ALLOW_O2_CASCADE_FOLLOW" if (allowed and o2_confirmed) else ("ALLOW_NEUTRAL" if allowed else "BLOCKED_ENTRY")

    eff_notional_r = _w33_rat_mul(notional_r, eff_mult_r)
    mom_str = _w33_rat_str(mom_r, 6)
    cl_ntl_str = _w33_rat_str(cl_ntl_r, 2)
    wf_veto = export_weekend_fade_cascade_veto(
        coin=sym,
        cascade_direction=cascade_dir,
        cluster_notional_usd=cl_ntl_str,
        momentum_pct=mom_str,
        o2_active=o2_active,
    )

    return {
        "strategy": "liquidation_cascade",
        "wave33_infra_upgraded": WAVE33_INFRA_UPGRADED,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "prohibits_price_pushing": PROHIBITS_PRICE_PUSHING,
        "never_fades_cascade": NEVER_FADES_CASCADE,
        "coin": sym,
        "proposed_direction": int(proposed_direction),
        "order_intent": intent,
        "reduce_only": risk_red,
        "risk_reduction_bypass": risk_red,
        "allowed": allowed,
        "action": action,
        "momentum_pct": mom_str,
        "cluster_is_dense": is_dense,
        "o2_cascade_active": o2_active,
        "o2_cascade_direction": int(cascade_dir),
        "o2_cascade_follow_confirmed": o2_confirmed,
        "c244_fade_blocked": is_c244_fade and not risk_red,
        "weekend_fade_veto": wf_veto,
        "o4_veto_active": o4_triggered,
        "effective_size_mult": _w33_rat_str(eff_mult_r, 4),
        "base_notional_usd": _w33_rat_str(notional_r, 4),
        "effective_notional_usd": _w33_rat_str(eff_notional_r, 4),
        "telemetry_fresh": is_fresh,
        "telemetry_age_ms": age_ms,
        "clock_status": clock_status,
        "veto_reasons": veto_reasons,
        "bypassed_vetoes": bypassed_vetoes,
    }
