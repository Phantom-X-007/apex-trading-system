"""APEX Autonomous Quant Research Alpha-Factory & Strategy Graveyard Gatekeeper.

Automated Renaissance/Citadel-grade offline validation lab enforcing every quant
engineering mandate of `docs/GROUND_TRUTH.md` (§0, §1.1, §2, §5, §6) across 9 gates:

1. Lookahead Shuffling Invariance Gate (`gate_lookahead_invariance`):
   Scrambles all future bars/features strictly beyond `t_cut` across structured and
   randomized interior cutoffs; enforces bit-for-bit invariance (`max_abs_diff == 0.0`).
2. Causal Arrival-Latency Stress Gate (`gate_arrival_latency`):
   Re-simulates signal execution across `[0, 1, 2, 5]` bars and `[0ms, 50ms, 250ms, 1000ms]`
   arrival delays; computes alpha half-life and Sharpe decay elasticity.
3. Execution Realism & Cost-Elasticity Stress Gate (`gate_cost_elasticity`):
   Re-simulates across `1.0x, 1.5x, 2.0x, 3.0x` spread + taker/maker fee + adverse funding
   multipliers and solves the exact closed-form breakeven cost multiplier (`cost_breakeven_x`).
4. Purged Walk-Forward & Combinatorial Purged Cross-Validation (`gate_cpcv_pbo`):
   Enforces strict purge + embargo windows preventing label overlap leakage and computes
   Probability of Backtest Overfitting (PBO) from the logit rank distribution across all
   `(N choose K)` splits.
5. Deflated Sharpe Ratio & Multiple-Testing Haircut (`gate_deflated_sharpe`):
   Bailey & López de Prado (2014) DSR incorporating skewness, excess kurtosis, sample
   length `T`, and honest cumulative `n_trials` including all prior graveyard trials.
6. Regime Robustness Gate (`gate_regime_robustness`):
   Evaluates Calm-Bull, Trend-Vol, Crash-Stress, and Chop/Mean-Revert regimes and rejects
   >85% single-regime or single-outlier-week PnL concentration unless explicitly tagged as
   a verified tail-hedge sleeve.
7. Orthogonality & Marginal Portfolio Sharpe Gate (`gate_orthogonality`):
   Measures Pearson correlation, sleeve correlations, downside tail correlation, and
   verifies positive marginal portfolio Sharpe (`delta_portfolio_sharpe > 0`).
8. Parameter Stability / Cliff-Sensitivity Gate (`gate_parameter_stability`):
   Perturbs numeric parameters by ±15% neighborhood and checks `min_neighbor_sharpe / base_sharpe`.
9. Cryptographic Graveyard & Promotion Certificate Ledger (`AlphaFactory`, `verify_graveyard_ledger`):
   Seals every verdict (`PROMOTE_TO_PAPER` | `ITERATE` | `GRAVEYARD`) into a deterministic
   SHA-256 hash-chained ledger preventing silent trial-count amnesia.

Strictly offline, pure Python (stdlib + numpy/scipy/pandas), read-only with respect to
`apex/trials.py` and `docs/HL_EDGE.md`, zero network calls, zero order signing.
Formal specification: `docs/pending/ALPHA_FACTORY_SPEC.md`.
"""
from __future__ import annotations

import copy
import hashlib
import inspect
import itertools
import json
import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

import numpy as np
import pandas as pd
from scipy import stats

try:
    from apex.trials import REGISTRY_TRIALS as _REGISTRY_TRIALS
except Exception:  # pragma: no cover - standalone file-load fallback
    _REGISTRY_TRIALS = 320

# Read-only firm constants from docs/GROUND_TRUTH.md §5 (NEVER mutated by this module).
REGISTRY_TRIALS: int = int(_REGISTRY_TRIALS)
FIRM_SR_SD: float = 0.91
EULER_GAMMA: float = 0.5772156649015329
SCHEMA_VERSION: str = "1.0.0"
GENESIS_HASH: str = "0" * 64

VERDICT_PROMOTE_TO_PAPER: str = "PROMOTE_TO_PAPER"
VERDICT_ITERATE: str = "ITERATE"
VERDICT_GRAVEYARD: str = "GRAVEYARD"

REGIME_CALM_BULL: str = "CALM_BULL"
REGIME_TREND_VOL: str = "TREND_VOL"
REGIME_CRASH_STRESS: str = "CRASH_STRESS"
REGIME_CHOP_MEAN_REVERT: str = "CHOP_MEAN_REVERT"
ALL_REGIMES: Tuple[str, ...] = (
    REGIME_CALM_BULL,
    REGIME_TREND_VOL,
    REGIME_CRASH_STRESS,
    REGIME_CHOP_MEAN_REVERT,
)

_OHLC_COLUMNS = frozenset({"open", "high", "low", "close", "o", "h", "l", "c"})
_COST_BREAKEVEN_CAP: float = 100.0
_HALF_LIFE_CAP: float = 100.0
_PF_CAP: float = 1e6
_MAX_CPCV_COMBINATIONS: int = 2000


# --------------------------------------------------------------------------- Dataclasses
@dataclass(frozen=True)
class AlphaFactoryConfig:
    """Configuration thresholds and market conventions for the 9-gate Alpha-Factory."""

    # General & execution timing conventions (docs/GROUND_TRUTH.md §1.1, §2, §5)
    periods_per_year: float = 365.0
    bar_duration_ms: Optional[float] = None
    max_abs_position: float = 1.0
    base_execution_lag: int = 1
    seed: int = 42

    # Gate 1: Lookahead Shuffling Invariance
    lookahead_cutoffs: Optional[Tuple[int, ...]] = None
    lookahead_n_random_cuts: int = 3

    # Gate 2: Causal Arrival-Latency Stress
    latency_bar_lags: Tuple[int, ...] = (0, 1, 2, 5)
    latency_ms_grid: Tuple[float, ...] = (0.0, 50.0, 250.0, 1000.0)
    ms_adverse_selection_coeff: float = 0.02
    min_lag1_sharpe: float = 0.0
    min_alpha_half_life_bars: float = 1.0
    max_latency_decay_elasticity: float = 0.60
    graveyard_half_life_bars: float = 0.5

    # Gate 3: Execution Realism & Cost-Elasticity Stress (Hyperliquid perp base tier)
    half_spread_bp: float = 2.0
    taker_fee_bp: float = 4.5
    maker_fee_bp: float = 1.5
    maker_fill_ratio: float = 0.0
    cost_multipliers: Tuple[float, ...] = (1.0, 1.5, 2.0, 3.0)
    min_net_sharpe: float = 0.75
    min_2x_cost_sharpe: float = 0.0
    min_cost_breakeven_x: float = 2.0
    graveyard_cost_breakeven_x: float = 1.5
    min_profit_factor: float = 1.2
    max_drawdown: float = 0.25
    graveyard_max_drawdown: float = 0.50
    min_rebalance_delta: float = 0.0

    # Gate 4: Purged Walk-Forward & CPCV / PBO
    wf_n_folds: int = 5
    wf_min_train_frac: float = 0.30
    cpcv_n_splits: int = 6
    cpcv_n_test_splits: int = 2
    purge_bars: int = 5
    embargo_bars: int = 5
    cpcv_auto_peers: int = 15
    max_pbo_promote: float = 0.25
    max_pbo_graveyard: float = 0.50
    min_wf_oos_sharpe: float = 0.30
    min_wf_positive_fold_frac: float = 0.60

    # Gate 5: Deflated Sharpe Ratio & Multiple-Testing Haircut
    base_n_trials: int = REGISTRY_TRIALS
    firm_sr_sd_annual: float = FIRM_SR_SD
    min_obs: int = 120
    min_psr: float = 0.95
    min_dsr: float = 0.90
    graveyard_dsr_threshold: float = 0.50
    graveyard_dsr_min_trials: int = 50

    # Gate 6: Regime Robustness
    regime_window: int = 20
    max_single_regime_pnl_share: float = 0.85
    max_single_week_pnl_share: float = 0.85
    min_positive_regimes: int = 2
    min_regime_bars_for_check: int = 10

    # Gate 7: Orthogonality & Marginal Portfolio Sharpe
    max_portfolio_correlation: float = 0.60
    max_sleeve_correlation: float = 0.75
    max_tail_correlation: float = 0.70
    tail_quantile: float = 0.15
    marginal_allocation_weight: float = 0.10
    min_delta_portfolio_sharpe: float = 0.0

    # Gate 8: Parameter Stability / Cliff-Sensitivity
    param_perturbation_pct: float = 0.15
    min_param_stability_ratio: float = 0.60

    # Gate 9: Cryptographic Graveyard Ledger (None -> in-memory only)
    ledger_path: Optional[str] = None

    def __post_init__(self) -> None:
        if not math.isfinite(self.periods_per_year) or self.periods_per_year <= 0.0:
            raise ValueError("periods_per_year must be finite and > 0")
        if not math.isfinite(self.max_abs_position) or self.max_abs_position <= 0.0:
            raise ValueError("max_abs_position must be finite and > 0")
        if isinstance(self.base_execution_lag, bool) or self.base_execution_lag < 0:
            raise ValueError("base_execution_lag must be a non-negative integer")
        if not (0.0 <= self.maker_fill_ratio <= 1.0):
            raise ValueError("maker_fill_ratio must lie in [0.0, 1.0]")
        if self.half_spread_bp < 0.0 or self.taker_fee_bp < 0.0 or self.maker_fee_bp < 0.0:
            raise ValueError("Fee and spread basis points must be non-negative")
        if self.base_n_trials < 0:
            raise ValueError("base_n_trials must be >= 0")
        if not (0.0 < self.param_perturbation_pct < 1.0):
            raise ValueError("param_perturbation_pct must be in (0, 1)")
        if not (0.0 < self.tail_quantile < 0.5):
            raise ValueError("tail_quantile must be in (0, 0.5)")
        if self.purge_bars < 0 or self.embargo_bars < 0:
            raise ValueError("purge_bars and embargo_bars must be >= 0")

    def blended_one_way_cost_bp(self) -> float:
        blended_fee = (
            self.maker_fill_ratio * self.maker_fee_bp
            + (1.0 - self.maker_fill_ratio) * self.taker_fee_bp
        )
        return float(self.half_spread_bp + blended_fee)


@dataclass(frozen=True)
class AlphaCandidate:
    """Candidate alpha submitted to the 9-gate Alpha-Factory."""

    name: str
    signal_fn: Callable[..., Any]
    params: Dict[str, Any] = field(default_factory=dict)
    param_bounds: Dict[str, Tuple[Optional[float], Optional[float]]] = field(default_factory=dict)
    n_trials: int = 1
    is_tail_hedge: bool = False
    description: str = ""
    candidate_id: Optional[str] = None
    peer_returns_matrix: Optional[Any] = None
    tags: Tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("AlphaCandidate.name must be a non-empty string")
        if not callable(self.signal_fn):
            raise TypeError("AlphaCandidate.signal_fn must be callable")
        if isinstance(self.n_trials, bool) or not isinstance(self.n_trials, (int, np.integer)) or int(self.n_trials) < 1:
            raise ValueError(f"AlphaCandidate.n_trials must be a positive integer >= 1, got {self.n_trials!r}")


@dataclass(frozen=True)
class AlphaFactoryVerdict:
    """Tamper-evident 9-gate verdict and cryptographic promotion/graveyard certificate."""

    schema_version: str
    candidate_id: str
    strategy_name: str
    verdict: str
    passed_all_gates: bool
    hard_failures: Tuple[str, ...]
    soft_failures: Tuple[str, ...]
    failure_reasons: Tuple[str, ...]
    gate_statuses: Dict[str, bool]
    summary: Dict[str, Any]
    gates: Dict[str, Dict[str, Any]]
    trial_accounting: Dict[str, Any]
    governance: Dict[str, Any]
    params: Dict[str, Any]
    is_tail_hedge: bool
    ledger_index: int
    prev_hash: str
    certificate_hash: str

    def to_dict(self) -> Dict[str, Any]:
        return to_json_safe(
            {
                "schema_version": self.schema_version,
                "candidate_id": self.candidate_id,
                "strategy_name": self.strategy_name,
                "verdict": self.verdict,
                "passed_all_gates": self.passed_all_gates,
                "hard_failures": list(self.hard_failures),
                "soft_failures": list(self.soft_failures),
                "failure_reasons": list(self.failure_reasons),
                "gate_statuses": self.gate_statuses,
                "summary": self.summary,
                "gates": self.gates,
                "trial_accounting": self.trial_accounting,
                "governance": self.governance,
                "params": self.params,
                "is_tail_hedge": self.is_tail_hedge,
                "ledger_index": self.ledger_index,
                "prev_hash": self.prev_hash,
                "certificate_hash": self.certificate_hash,
            }
        )

    def to_json(self, *, indent: Optional[int] = None) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, allow_nan=False, indent=indent)


# --------------------------------------------------------------------------- JSON / Math Helpers
def _safe_float(value: Any, fallback: float = 0.0) -> float:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return float(fallback)
    return f if math.isfinite(f) else float(fallback)


def to_json_safe(obj: Any) -> Any:
    """Recursively coerce arbitrary Python/NumPy/Pandas structures into strict JSON primitives."""
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    if isinstance(obj, (int, np.integer)):
        return int(obj)
    if isinstance(obj, (float, np.floating)):
        return _safe_float(float(obj), 0.0)
    if isinstance(obj, str):
        return obj
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, pd.Timestamp):
        return obj.isoformat()
    if isinstance(obj, Mapping):
        return {str(k): to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [to_json_safe(v) for v in obj]
    if isinstance(obj, np.ndarray):
        return [to_json_safe(v) for v in obj.tolist()]
    if isinstance(obj, pd.Series):
        return [to_json_safe(v) for v in obj.to_numpy().tolist()]
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return to_json_safe(obj.to_dict())
    return str(obj)


def _canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    safe = to_json_safe(payload)
    return json.dumps(safe, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _compute_certificate_hash(record_without_hash: Mapping[str, Any]) -> str:
    payload = {k: v for k, v in record_without_hash.items() if k != "certificate_hash"}
    return hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()


def _validate_market_df(market_df: pd.DataFrame) -> pd.DataFrame:
    if not isinstance(market_df, pd.DataFrame):
        raise TypeError(f"market_df must be a pandas.DataFrame, got {type(market_df).__name__}")
    if len(market_df) < 10:
        raise ValueError(f"market_df must have at least 10 bars, got {len(market_df)}")
    if "close" not in market_df.columns:
        raise ValueError("market_df must contain a 'close' column")
    close = market_df["close"].to_numpy(dtype=float)
    if not np.isfinite(close).all() or np.any(close <= 0.0):
        raise ValueError("market_df['close'] must contain strictly positive finite prices")
    return market_df.copy(deep=True)


def _infer_bar_duration_ms(market_df: pd.DataFrame, config: AlphaFactoryConfig) -> float:
    if config.bar_duration_ms is not None:
        if not math.isfinite(config.bar_duration_ms) or config.bar_duration_ms <= 0.0:
            raise ValueError("bar_duration_ms must be positive and finite")
        return float(config.bar_duration_ms)
    if isinstance(market_df.index, pd.DatetimeIndex) and len(market_df) >= 2:
        diffs = np.diff(market_df.index.asi8) / 1e6  # ns -> ms
        pos = diffs[diffs > 0.0]
        if len(pos) > 0:
            return float(np.median(pos))
    # Fallback inferred from periods_per_year
    return float((365.0 * 86_400_000.0) / config.periods_per_year)


def _invoke_signal_fn(
    signal_fn: Callable[..., Any],
    market_df: pd.DataFrame,
    params: Mapping[str, Any],
) -> np.ndarray:
    """Invoke a candidate signal function on a deep copy and normalize to 1D float64 array."""
    df_copy = market_df.copy(deep=True)
    params_copy = copy.deepcopy(dict(params))

    sig = inspect.signature(signal_fn)
    pos_params = [
        p
        for p in sig.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())

    if len(pos_params) >= 2 or has_var_pos:
        raw = signal_fn(df_copy, params_copy)
    elif len(pos_params) == 1 and not has_var_kw:
        raw = signal_fn(df_copy)
    elif has_var_kw:
        raw = signal_fn(df_copy, **params_copy)
    else:
        raw = signal_fn(df_copy)

    if isinstance(raw, pd.DataFrame):
        if raw.shape[1] != 1:
            raise ValueError(f"signal_fn returned DataFrame with {raw.shape[1]} columns; expected 1")
        arr = raw.iloc[:, 0].to_numpy(dtype=float)
    elif isinstance(raw, pd.Series):
        arr = raw.to_numpy(dtype=float)
    else:
        arr = np.asarray(raw, dtype=float)

    if arr.ndim != 1 or len(arr) != len(market_df):
        raise ValueError(
            f"signal_fn must return a 1D array of length {len(market_df)}, got shape {arr.shape}"
        )
    return arr.astype(np.float64, copy=True)


def _signal_to_positions(raw_signal: np.ndarray, config: AlphaFactoryConfig) -> np.ndarray:
    pos = np.where(np.isfinite(raw_signal), raw_signal, 0.0)
    pos = np.clip(pos, -config.max_abs_position, config.max_abs_position)
    if config.min_rebalance_delta > 0.0 and len(pos) > 0:
        out = np.empty_like(pos)
        cur = 0.0
        thr = float(config.min_rebalance_delta)
        for i in range(len(pos)):
            if abs(pos[i] - cur) >= thr or pos[i] == 0.0:
                cur = float(pos[i])
            out[i] = cur
        return out
    return pos


def _extract_asset_returns_and_funding(market_df: pd.DataFrame) -> Tuple[np.ndarray, np.ndarray]:
    close = market_df["close"].to_numpy(dtype=float)
    asset_ret = np.zeros(len(close), dtype=float)
    asset_ret[1:] = close[1:] / close[:-1] - 1.0
    if "funding_rate" in market_df.columns:
        funding = np.where(
            np.isfinite(market_df["funding_rate"].to_numpy(dtype=float)),
            market_df["funding_rate"].to_numpy(dtype=float),
            0.0,
        )
    elif "funding" in market_df.columns:
        funding = np.where(
            np.isfinite(market_df["funding"].to_numpy(dtype=float)),
            market_df["funding"].to_numpy(dtype=float),
            0.0,
        )
    else:
        funding = np.zeros(len(close), dtype=float)
    return asset_ret, funding


def _shift_positions(positions: np.ndarray, total_lag: int) -> np.ndarray:
    n = len(positions)
    out = np.zeros(n, dtype=float)
    if total_lag <= 0:
        out[:] = positions
    elif total_lag < n:
        out[total_lag:] = positions[:-total_lag]
    return out


def _simulate_strategy(
    positions: np.ndarray,
    asset_returns: np.ndarray,
    funding_rates: np.ndarray,
    config: AlphaFactoryConfig,
    *,
    extra_bar_lag: int = 0,
    fractional_bar_lag: Optional[float] = None,
    cost_mult: float = 1.0,
    extra_adverse_slip_dec: float = 0.0,
) -> Dict[str, Any]:
    """Causal bar-level PnL, turnover, spread/fee, and funding simulator."""
    n = len(asset_returns)
    if fractional_bar_lag is not None:
        total_lag_f = float(config.base_execution_lag) + float(fractional_bar_lag)
        lo_lag = int(math.floor(total_lag_f))
        alpha = total_lag_f - lo_lag
        w_lo = _shift_positions(positions, lo_lag)
        if alpha > 1e-12:
            w_hi = _shift_positions(positions, lo_lag + 1)
            held = (1.0 - alpha) * w_lo + alpha * w_hi
        else:
            held = w_lo
    else:
        held = _shift_positions(positions, int(config.base_execution_lag) + int(extra_bar_lag))

    prev_held = np.empty(n, dtype=float)
    prev_held[0] = 0.0
    prev_held[1:] = held[:-1]
    turnover = np.abs(held - prev_held)

    # Funding sign convention (GROUND_TRUTH.md §1.1): long pays positive rate, short receives.
    funding_pnl = -held * funding_rates
    funding_gain = np.maximum(funding_pnl, 0.0)
    funding_cost = np.maximum(-funding_pnl, 0.0)

    one_way_cost_dec = config.blended_one_way_cost_bp() * 1e-4
    gross_plus_carry = held * asset_returns + funding_gain
    unit_cost_drag = turnover * one_way_cost_dec + funding_cost
    adverse_drag = turnover * max(0.0, float(extra_adverse_slip_dec))
    net_returns = gross_plus_carry - float(cost_mult) * unit_cost_drag - adverse_drag

    return {
        "held": held,
        "turnover": turnover,
        "gross_returns": held * asset_returns + funding_pnl,
        "gross_plus_carry": gross_plus_carry,
        "unit_cost_drag": unit_cost_drag,
        "net_returns": net_returns,
    }


def _annualized_sharpe(returns: np.ndarray, periods_per_year: float) -> float:
    if len(returns) < 2:
        return 0.0
    sd = float(np.std(returns, ddof=1))
    if not math.isfinite(sd) or sd <= 1e-15:
        return 0.0
    return _safe_float((float(np.mean(returns)) / sd) * math.sqrt(periods_per_year))


def _per_period_sharpe_cols(mat: np.ndarray) -> np.ndarray:
    means = np.mean(mat, axis=0)
    stds = np.std(mat, axis=0, ddof=1)
    out = np.zeros(mat.shape[1], dtype=float)
    valid = np.isfinite(stds) & (stds > 1e-15)
    out[valid] = means[valid] / stds[valid]
    return out


def _profit_factor_and_max_dd(returns: np.ndarray) -> Tuple[float, float]:
    gains = float(np.sum(returns[returns > 0.0]))
    losses = float(-np.sum(returns[returns < 0.0]))
    if losses > 1e-15:
        pf = min(gains / losses, _PF_CAP)
    elif gains > 1e-15:
        pf = _PF_CAP
    else:
        pf = 0.0
    wealth = np.cumprod(np.maximum(1.0 + returns, 0.0))
    peak = np.maximum(np.maximum.accumulate(wealth), 1.0)
    mdd = float(np.max(1.0 - wealth / peak)) if len(wealth) > 0 else 0.0
    return _safe_float(pf), _safe_float(np.clip(mdd, 0.0, 1.0))


def _safe_pearson(x: np.ndarray, y: np.ndarray) -> float:
    if len(x) < 3 or len(y) < 3:
        return 0.0
    sx = float(np.std(x, ddof=1))
    sy = float(np.std(y, ddof=1))
    if not math.isfinite(sx) or not math.isfinite(sy) or sx <= 1e-15 or sy <= 1e-15:
        return 0.0
    val = float(np.corrcoef(x, y)[0, 1])
    return _safe_float(np.clip(val, -1.0, 1.0)) if math.isfinite(val) else 0.0


def _safe_spearman(x: np.ndarray, y: np.ndarray) -> float:
    if len(x) < 2 or len(y) < 2:
        return 0.0
    if float(np.std(x)) <= 1e-15 or float(np.std(y)) <= 1e-15:
        return 0.0
    res = stats.spearmanr(x, y)
    val = float(res.statistic)
    return _safe_float(np.clip(val, -1.0, 1.0)) if math.isfinite(val) else 0.0


# --------------------------------------------------------------------------- Gate 1: Lookahead Shuffling
def _make_non_identity_perm(tail_len: int, rng: np.random.Generator) -> np.ndarray:
    perm = rng.permutation(tail_len)
    if tail_len >= 2 and np.array_equal(perm, np.arange(tail_len)):
        perm = np.roll(perm, 1)
    return perm


def _scramble_dataframe_after(
    market_df: pd.DataFrame,
    cutoff: int,
    rng: np.random.Generator,
) -> pd.DataFrame:
    """Scramble all rows strictly after `cutoff` while keeping `iloc[:cutoff + 1]` bit-for-bit intact."""
    n = len(market_df)
    tail_len = n - 1 - cutoff
    perm = _make_non_identity_perm(tail_len, rng)

    out = market_df.copy(deep=True)
    lower_cols = {str(c).lower() for c in out.columns}
    has_ohlc = len(lower_cols & _OHLC_COLUMNS) >= 2
    shared_ohlc_factors: Optional[np.ndarray] = None
    if has_ohlc:
        factors = rng.uniform(0.55, 1.75, size=tail_len)
        shared_ohlc_factors = np.where(
            np.abs(factors - 1.0) < 0.15,
            np.where(factors >= 1.0, 1.35, 0.70),
            factors,
        )

    for col in out.columns:
        ser = out[col]
        arr = ser.to_numpy(copy=True)
        tail = arr[cutoff + 1 :][perm].copy()

        if np.issubdtype(arr.dtype, np.bool_):
            tail = ~tail
            arr[cutoff + 1 :] = tail
            out[col] = pd.Series(arr, index=out.index, dtype=ser.dtype)
            continue

        if np.issubdtype(arr.dtype, np.integer):
            offsets = rng.integers(1, 7, size=tail_len, dtype=arr.dtype)
            if np.all(arr > 0):
                tail = tail + offsets
            else:
                signs = rng.choice(np.array([-1, 1], dtype=arr.dtype), size=tail_len)
                tail = tail + signs * offsets
            arr[cutoff + 1 :] = tail
            out[col] = pd.Series(arr, index=out.index, dtype=ser.dtype)
            continue

        if np.issubdtype(arr.dtype, np.floating):
            full_f = arr.astype(np.float64, copy=False)
            tail_f = tail.astype(np.float64, copy=True)
            fin_full = np.isfinite(full_f)
            fin_tail = np.isfinite(tail_f)
            if np.any(fin_tail):
                strictly_pos = bool(np.any(fin_full) and np.all(full_f[fin_full] > 0.0))
                if strictly_pos:
                    if has_ohlc and str(col).lower() in _OHLC_COLUMNS and shared_ohlc_factors is not None:
                        col_factors = shared_ohlc_factors
                    else:
                        col_factors = rng.uniform(0.55, 1.75, size=tail_len)
                        col_factors = np.where(
                            np.abs(col_factors - 1.0) < 0.15,
                            np.where(col_factors >= 1.0, 1.35, 0.70),
                            col_factors,
                        )
                    tail_f = np.where(fin_tail, tail_f * col_factors, tail_f)
                else:
                    scale = float(np.std(full_f[fin_full])) if np.any(fin_full) else 1.0
                    if not math.isfinite(scale) or scale < 1e-8:
                        scale = 1.0
                    col_factors = rng.uniform(0.55, 1.65, size=tail_len)
                    shift = rng.normal(0.0, 0.5 * scale, size=tail_len)
                    shift = np.where(
                        np.abs(shift) < 0.05 * scale,
                        np.where(shift >= 0.0, 0.25 * scale, -0.25 * scale),
                        shift,
                    )
                    tail_f = np.where(fin_tail, tail_f * col_factors + shift, tail_f)
            arr[cutoff + 1 :] = tail_f.astype(arr.dtype, copy=False)
            out[col] = pd.Series(arr, index=out.index, dtype=ser.dtype)
            continue

        # Non-numeric columns (categorical/object): preserve permutation
        arr[cutoff + 1 :] = tail
        out[col] = pd.Series(arr, index=out.index, dtype=ser.dtype)

    return out


def gate_lookahead_invariance(
    signal_fn: Callable[..., Any],
    market_df: pd.DataFrame,
    params: Optional[Mapping[str, Any]] = None,
    config: Optional[AlphaFactoryConfig] = None,
) -> Dict[str, Any]:
    """Gate 1: Multi-cut bit-for-bit lookahead shuffling invariance & determinism audit."""
    cfg = config or AlphaFactoryConfig()
    df = _validate_market_df(market_df)
    p = dict(params or {})
    n = len(df)

    # 1. Exact determinism check on unperturbed input
    orig_1 = _invoke_signal_fn(signal_fn, df, p)
    orig_2 = _invoke_signal_fn(signal_fn, df, p)
    det_eq = (orig_1 == orig_2) | (np.isnan(orig_1) & np.isnan(orig_2))
    deterministic = bool(np.all(det_eq))

    # 2. Build deterministic structured + randomized interior audit cuts
    rng = np.random.default_rng(int(cfg.seed) + 101)
    if cfg.lookahead_cutoffs is not None:
        cutoffs = sorted({int(c) for c in cfg.lookahead_cutoffs if 0 <= int(c) <= n - 2})
        if not cutoffs:
            raise ValueError(f"lookahead_cutoffs yielded no valid cutoffs in [0, {n - 2}]")
    else:
        structured = [max(1, n // 4), max(1, n // 2), min(n - 2, (3 * n) // 4)]
        lo = max(1, int(0.15 * n))
        hi = min(n - 2, int(0.85 * n))
        rand_cuts: List[int] = []
        if hi > lo and cfg.lookahead_n_random_cuts > 0:
            choices = np.arange(lo, hi + 1)
            k_draw = min(int(cfg.lookahead_n_random_cuts), len(choices))
            rand_cuts = [int(x) for x in rng.choice(choices, size=k_draw, replace=False)]
        cutoffs = sorted({min(max(c, 0), n - 2) for c in (structured + rand_cuts)})

    cutoff_details: List[Dict[str, Any]] = []
    worst_abs_diff = 0.0
    first_failing_cutoff: Optional[int] = None
    first_mismatch_index: Optional[int] = None
    any_nan_mismatch = False

    for t_cut in cutoffs:
        scram_df = _scramble_dataframe_after(df, t_cut, rng)
        scram_sig = _invoke_signal_fn(signal_fn, scram_df, p)

        a_pre = orig_1[: t_cut + 1]
        b_pre = scram_sig[: t_cut + 1]
        equal_pre = (a_pre == b_pre) | (np.isnan(a_pre) & np.isnan(b_pre))
        mismatch_mask = ~equal_pre
        passed_c = bool(not np.any(mismatch_mask))

        first_idx: Optional[int] = None
        max_diff_c = 0.0
        nan_mm_c = False
        n_mm_c = int(np.sum(mismatch_mask))
        if not passed_c:
            first_idx = int(np.flatnonzero(mismatch_mask)[0])
            nan_mm_c = bool(np.any(np.isnan(a_pre) ^ np.isnan(b_pre)))
            both_fin = np.isfinite(a_pre) & np.isfinite(b_pre) & mismatch_mask
            if np.any(both_fin):
                max_diff_c = float(np.max(np.abs(a_pre[both_fin] - b_pre[both_fin])))
            if first_failing_cutoff is None:
                first_failing_cutoff = int(t_cut)
            if first_mismatch_index is None or first_idx < first_mismatch_index:
                first_mismatch_index = first_idx
            if max_diff_c > worst_abs_diff:
                worst_abs_diff = max_diff_c
            any_nan_mismatch = any_nan_mismatch or nan_mm_c

        cutoff_details.append(
            {
                "t_cut": int(t_cut),
                "passed": passed_c,
                "first_mismatch_index": first_idx,
                "n_mismatched_bars": n_mm_c,
                "max_abs_diff": _safe_float(max_diff_c),
                "has_nan_mismatch": nan_mm_c,
            }
        )

    n_passed = sum(1 for item in cutoff_details if item["passed"])
    n_failed = len(cutoff_details) - n_passed
    passed = bool(deterministic and n_failed == 0 and worst_abs_diff == 0.0 and not any_nan_mismatch)

    return {
        "gate": "lookahead_invariance",
        "passed": passed,
        "deterministic": deterministic,
        "cutoffs_tested": [int(c) for c in cutoffs],
        "n_cutoffs_passed": int(n_passed),
        "n_cutoffs_failed": int(n_failed),
        "first_failing_cutoff": first_failing_cutoff,
        "first_mismatch_index": first_mismatch_index,
        "max_abs_diff": _safe_float(worst_abs_diff),
        "has_nan_mismatch": bool(any_nan_mismatch),
        "cutoff_details": cutoff_details,
    }


# --------------------------------------------------------------------------- Gate 2: Arrival-Latency Stress
def _compute_half_life(lags: Sequence[int], sharpes: Sequence[float]) -> float:
    if not lags or sharpes[0] <= 0.0:
        return 0.0
    s0 = float(sharpes[0])
    target = 0.5 * s0
    for i in range(len(lags) - 1):
        s_lo = float(sharpes[i])
        s_hi = float(sharpes[i + 1])
        d_lo = float(lags[i])
        d_hi = float(lags[i + 1])
        if s_lo >= target > s_hi:
            denom = s_lo - s_hi
            if denom <= 1e-15:
                return d_lo
            return _safe_float(d_lo + (d_hi - d_lo) * (s_lo - target) / denom)
    # Still >= 50% at largest tested bar lag -> exponential extrapolation capped at _HALF_LIFE_CAP
    d_max = float(lags[-1])
    s_last = float(sharpes[-1])
    if d_max <= 0.0 or s_last >= s0:
        return _HALF_LIFE_CAP
    if s_last <= 0.0:
        return 0.0
    decay_rate = math.log(s0 / s_last) / d_max
    if decay_rate <= 1e-6:
        return _HALF_LIFE_CAP
    return _safe_float(min(math.log(2.0) / decay_rate, _HALF_LIFE_CAP))


def gate_arrival_latency(
    positions: np.ndarray,
    market_df: pd.DataFrame,
    config: Optional[AlphaFactoryConfig] = None,
) -> Dict[str, Any]:
    """Gate 2: Causal arrival-latency stress across bar lags & millisecond delays."""
    cfg = config or AlphaFactoryConfig()
    asset_returns, funding_rates = _extract_asset_returns_and_funding(market_df)
    bar_ms = _infer_bar_duration_ms(market_df, cfg)
    bar_vol = float(np.std(asset_returns, ddof=1)) if len(asset_returns) >= 2 else 0.0

    sorted_bar_lags = tuple(sorted({int(d) for d in cfg.latency_bar_lags}))
    if 0 not in sorted_bar_lags:
        sorted_bar_lags = (0,) + sorted_bar_lags

    bar_sharpes: Dict[str, float] = {}
    bar_returns_mean: Dict[str, float] = {}
    lag_sharpe_seq: List[float] = []
    for d in sorted_bar_lags:
        sim = _simulate_strategy(positions, asset_returns, funding_rates, cfg, extra_bar_lag=d, cost_mult=1.0)
        sr = _annualized_sharpe(sim["net_returns"], cfg.periods_per_year)
        bar_sharpes[str(d)] = sr
        bar_returns_mean[str(d)] = _safe_float(float(np.mean(sim["net_returns"])))
        lag_sharpe_seq.append(sr)

    sorted_ms = tuple(sorted({float(ms) for ms in cfg.latency_ms_grid}))
    if 0.0 not in sorted_ms:
        sorted_ms = (0.0,) + sorted_ms

    ms_sharpes: Dict[str, float] = {}
    for ms in sorted_ms:
        frac_lag = ms / bar_ms if bar_ms > 0.0 else 0.0
        adv_slip = cfg.ms_adverse_selection_coeff * bar_vol * math.sqrt(max(ms, 0.0) / 1000.0)
        sim_ms = _simulate_strategy(
            positions,
            asset_returns,
            funding_rates,
            cfg,
            fractional_bar_lag=frac_lag,
            cost_mult=1.0,
            extra_adverse_slip_dec=adv_slip,
        )
        key = f"{int(ms)}ms" if float(ms).is_integer() else f"{ms:g}ms"
        ms_sharpes[key] = _annualized_sharpe(sim_ms["net_returns"], cfg.periods_per_year)

    s0 = bar_sharpes["0"]
    s1 = bar_sharpes.get("1", lag_sharpe_seq[1] if len(lag_sharpe_seq) > 1 else s0)
    s_1000ms = ms_sharpes.get("1000ms", list(ms_sharpes.values())[-1])

    half_life = _compute_half_life(sorted_bar_lags, lag_sharpe_seq)
    if s0 > 1e-12:
        elasticity = _safe_float((s0 - s1) / s0)
        lag1_retention = _safe_float(s1 / s0)
    else:
        elasticity = 1.0
        lag1_retention = 0.0

    passed = bool(
        s0 > 0.0
        and s1 > cfg.min_lag1_sharpe
        and s_1000ms > 0.0
        and half_life >= cfg.min_alpha_half_life_bars
        and elasticity <= cfg.max_latency_decay_elasticity
    )

    return {
        "gate": "arrival_latency",
        "passed": passed,
        "bar_duration_ms": _safe_float(bar_ms),
        "sharpe_by_bar_lag": bar_sharpes,
        "mean_net_return_by_bar_lag": bar_returns_mean,
        "sharpe_by_ms_latency": ms_sharpes,
        "lag0_sharpe": _safe_float(s0),
        "lag1_sharpe": _safe_float(s1),
        "ms1000_sharpe": _safe_float(s_1000ms),
        "alpha_half_life_bars": _safe_float(half_life),
        "sharpe_decay_elasticity": _safe_float(elasticity),
        "lag1_retention_ratio": _safe_float(lag1_retention),
    }


# --------------------------------------------------------------------------- Gate 3: Cost Elasticity Stress
def gate_cost_elasticity(
    positions: np.ndarray,
    market_df: pd.DataFrame,
    config: Optional[AlphaFactoryConfig] = None,
) -> Dict[str, Any]:
    """Gate 3: Execution realism across 1.0x/1.5x/2.0x/3.0x cost multipliers + exact breakeven."""
    cfg = config or AlphaFactoryConfig()
    asset_returns, funding_rates = _extract_asset_returns_and_funding(market_df)

    mults = tuple(sorted({float(m) for m in cfg.cost_multipliers}))
    if 1.0 not in mults:
        mults = tuple(sorted(set(mults) | {1.0}))
    if 2.0 not in mults:
        mults = tuple(sorted(set(mults) | {2.0}))

    base_sim = _simulate_strategy(positions, asset_returns, funding_rates, cfg, extra_bar_lag=0, cost_mult=1.0)
    mean_gross_plus_carry = float(np.mean(base_sim["gross_plus_carry"]))
    mean_unit_cost_drag = float(np.mean(base_sim["unit_cost_drag"]))

    if mean_gross_plus_carry <= 0.0:
        cost_breakeven_x = 0.0
    elif mean_unit_cost_drag <= 1e-15:
        cost_breakeven_x = _COST_BREAKEVEN_CAP
    else:
        cost_breakeven_x = _safe_float(min(mean_gross_plus_carry / mean_unit_cost_drag, _COST_BREAKEVEN_CAP))

    stress_table: Dict[str, Dict[str, float]] = {}
    for m in mults:
        sim_m = _simulate_strategy(positions, asset_returns, funding_rates, cfg, extra_bar_lag=0, cost_mult=m)
        net_m = sim_m["net_returns"]
        sr_m = _annualized_sharpe(net_m, cfg.periods_per_year)
        pf_m, mdd_m = _profit_factor_and_max_dd(net_m)
        key = f"{m:.1f}x"
        stress_table[key] = {
            "multiplier": _safe_float(m),
            "net_sharpe": _safe_float(sr_m),
            "total_return": _safe_float(float(np.prod(np.maximum(1.0 + net_m, 0.0)) - 1.0)),
            "mean_bar_return": _safe_float(float(np.mean(net_m))),
            "annualized_cost_drag": _safe_float(m * mean_unit_cost_drag * cfg.periods_per_year),
            "profit_factor": _safe_float(pf_m),
            "max_drawdown": _safe_float(mdd_m),
        }

    s1x = stress_table["1.0x"]["net_sharpe"]
    s2x = stress_table["2.0x"]["net_sharpe"]
    pf1x = stress_table["1.0x"]["profit_factor"]
    mdd1x = stress_table["1.0x"]["max_drawdown"]
    gross_sharpe = _annualized_sharpe(base_sim["gross_returns"], cfg.periods_per_year)
    cost_elasticity = _safe_float((s1x - s2x) / s1x) if s1x > 1e-12 else 1.0
    mean_turnover = _safe_float(float(np.mean(base_sim["turnover"])))

    passed = bool(
        s1x >= cfg.min_net_sharpe
        and s2x > cfg.min_2x_cost_sharpe
        and cost_breakeven_x >= cfg.min_cost_breakeven_x
        and pf1x >= cfg.min_profit_factor
        and mdd1x < cfg.max_drawdown
    )

    return {
        "gate": "cost_elasticity",
        "passed": passed,
        "one_way_cost_bp": _safe_float(cfg.blended_one_way_cost_bp()),
        "gross_sharpe": _safe_float(gross_sharpe),
        "net_sharpe_1x": _safe_float(s1x),
        "net_sharpe_2x": _safe_float(s2x),
        "profit_factor_1x": _safe_float(pf1x),
        "max_drawdown_1x": _safe_float(mdd1x),
        "cost_breakeven_x": _safe_float(cost_breakeven_x),
        "cost_sharpe_elasticity": _safe_float(cost_elasticity),
        "mean_bar_turnover": mean_turnover,
        "annualized_turnover": _safe_float(mean_turnover * cfg.periods_per_year),
        "stress_curve": stress_table,
    }


# --------------------------------------------------------------------------- Gate 4: Purged WF & CPCV / PBO
def _build_auto_cpcv_matrix(
    net_returns: np.ndarray,
    n_peers: int,
    seed: int,
) -> np.ndarray:
    """Build deterministic block-Rademacher null peers preserving volatility & autocorrelation."""
    n = len(net_returns)
    rng = np.random.default_rng(int(seed) + 404)
    block_len = max(5, min(15, n // 20))
    n_blocks = int(math.ceil(n / block_len))
    cols = [net_returns.astype(float, copy=True)]
    for _ in range(max(1, int(n_peers))):
        signs = rng.choice(np.array([-1.0, 1.0]), size=n_blocks)
        expanded = np.repeat(signs, block_len)[:n]
        shift = int(rng.integers(1, max(2, n - 1)))
        peer = np.roll(net_returns, shift) * expanded
        cols.append(peer)
    return np.column_stack(cols)


def _normalize_peer_matrix(
    net_returns: np.ndarray,
    peer_returns_matrix: Optional[Any],
    cfg: AlphaFactoryConfig,
) -> Tuple[np.ndarray, str]:
    n = len(net_returns)
    if peer_returns_matrix is None:
        return _build_auto_cpcv_matrix(net_returns, cfg.cpcv_auto_peers, cfg.seed), "auto_rademacher_peers"

    mat = np.asarray(peer_returns_matrix, dtype=float)
    if mat.ndim != 2 or mat.shape[0] != n or mat.shape[1] < 2:
        raise ValueError(
            f"peer_returns_matrix must have shape ({n}, M>=2), got {mat.shape}"
        )
    if not np.isfinite(mat).all():
        raise ValueError("peer_returns_matrix must contain only finite values")

    # Ensure candidate return stream participates in the CPCV competition if not already present
    col_diffs = np.max(np.abs(mat - net_returns[:, None]), axis=0)
    if float(np.min(col_diffs)) > 1e-10:
        mat = np.column_stack([net_returns, mat])
    return mat, "supplied_peer_matrix"


def gate_cpcv_pbo(
    net_returns: np.ndarray,
    peer_returns_matrix: Optional[Any] = None,
    config: Optional[AlphaFactoryConfig] = None,
) -> Dict[str, Any]:
    """Gate 4: Purged Expanding Walk-Forward + Combinatorial Purged CV (CPCV) & PBO."""
    cfg = config or AlphaFactoryConfig()
    r = np.asarray(net_returns, dtype=float)
    n = len(r)
    if n < 20:
        raise ValueError(f"Need at least 20 observations for CPCV/WF, got {n}")

    # 1. Purged Expanding Walk-Forward Validation
    wf_folds: List[Dict[str, Any]] = []
    first_test = max(cfg.purge_bars + 5, int(n * cfg.wf_min_train_frac))
    edges = np.linspace(first_test, n, cfg.wf_n_folds + 1).astype(int)
    for k in range(cfg.wf_n_folds):
        t0, t1 = int(edges[k]), int(edges[k + 1])
        if t1 - t0 < 2:
            continue
        train_end = max(0, t0 - cfg.purge_bars)
        if train_end < 5:
            continue
        is_sr = _annualized_sharpe(r[:train_end], cfg.periods_per_year)
        oos_sr = _annualized_sharpe(r[t0:t1], cfg.periods_per_year)
        wf_folds.append(
            {
                "fold": int(k),
                "train_range": [0, int(train_end - 1)],
                "purged_bars": int(t0 - train_end),
                "test_range": [t0, int(t1 - 1)],
                "is_sharpe": _safe_float(is_sr),
                "oos_sharpe": _safe_float(oos_sr),
            }
        )

    wf_is_mean = float(np.mean([f["is_sharpe"] for f in wf_folds])) if wf_folds else 0.0
    wf_oos_mean = float(np.mean([f["oos_sharpe"] for f in wf_folds])) if wf_folds else 0.0
    wf_eff = _safe_float(wf_oos_mean / wf_is_mean) if wf_is_mean > 1e-12 else 0.0
    wf_pos_frac = float(np.mean([f["oos_sharpe"] > 0.0 for f in wf_folds])) if wf_folds else 0.0

    # 2. Combinatorial Purged Cross-Validation (CPCV) & PBO
    mat, matrix_source = _normalize_peer_matrix(r, peer_returns_matrix, cfg)
    n_obs, n_candidates = mat.shape
    s_int = int(cfg.cpcv_n_splits)
    k_int = int(cfg.cpcv_n_test_splits)
    p_int = int(cfg.purge_bars)
    e_int = int(cfg.embargo_bars)

    if s_int < 2 or not (1 <= k_int < s_int):
        raise ValueError(f"Invalid CPCV splits: n_splits={s_int}, n_test_splits={k_int}")
    n_combos = math.comb(s_int, k_int)
    if n_combos > _MAX_CPCV_COMBINATIONS:
        raise ValueError(f"C({s_int}, {k_int})={n_combos} exceeds max {_MAX_CPCV_COMBINATIONS}")

    blocks = np.array_split(np.arange(n_obs), s_int)
    lambdas: List[float] = []
    omegas: List[float] = []
    cross_rank_corrs: List[float] = []
    oos_winner_scores: List[float] = []
    purged_counts: List[int] = []
    min_purge_gap = n_obs
    min_embargo_gap = n_obs

    for test_groups in itertools.combinations(range(s_int), k_int):
        test_idx = np.concatenate([blocks[g] for g in test_groups])
        train_mask = np.ones(n_obs, dtype=bool)
        train_mask[test_idx] = False

        excluded_mask = np.zeros(n_obs, dtype=bool)
        for g in test_groups:
            blk = blocks[g]
            b_start = int(blk[0])
            b_end = int(blk[-1])
            if p_int > 0 and b_start > 0:
                excluded_mask[max(0, b_start - p_int) : b_start] = True
            if e_int > 0 and b_end + 1 < n_obs:
                excluded_mask[b_end + 1 : min(n_obs, b_end + 1 + e_int)] = True

        excluded_mask[test_idx] = False
        train_mask &= ~excluded_mask
        is_idx = np.flatnonzero(train_mask)
        oos_idx = np.sort(test_idx)

        if len(is_idx) < 2 or len(oos_idx) < 2:
            raise ValueError(
                f"Purge ({p_int}) + embargo ({e_int}) left insufficient bars: IS={len(is_idx)}, OOS={len(oos_idx)}"
            )

        # Verify strict purge/embargo boundary gap for auditability
        for g in test_groups:
            blk = blocks[g]
            b_start, b_end = int(blk[0]), int(blk[-1])
            before = is_idx[is_idx < b_start]
            if len(before) > 0:
                min_purge_gap = min(min_purge_gap, b_start - int(before[-1]) - 1)
            after = is_idx[is_idx > b_end]
            if len(after) > 0:
                min_embargo_gap = min(min_embargo_gap, int(after[0]) - b_end - 1)

        is_scores = _per_period_sharpe_cols(mat[is_idx])
        oos_scores = _per_period_sharpe_cols(mat[oos_idx])
        best_idx = int(np.argmax(is_scores))
        best_oos = float(oos_scores[best_idx])

        n_below = int(np.sum(oos_scores < best_oos))
        n_tied = int(np.sum(oos_scores == best_oos))
        rank = n_below + 0.5 * (n_tied - 1)
        omega = (rank + 1.0) / (n_candidates + 1.0)
        lam = math.log(omega / (1.0 - omega))

        lambdas.append(lam)
        omegas.append(omega)
        cross_rank_corrs.append(_safe_spearman(is_scores, oos_scores))
        oos_winner_scores.append(best_oos)
        purged_counts.append(int(np.sum(excluded_mask)))

    lam_arr = np.asarray(lambdas, dtype=float)
    pbo = float(np.mean(lam_arr <= 0.0))
    q10, q25, q50, q75, q90 = np.percentile(lam_arr, [10, 25, 50, 75, 90])

    passed = bool(
        pbo <= cfg.max_pbo_promote
        and wf_oos_mean >= cfg.min_wf_oos_sharpe
        and wf_pos_frac >= cfg.min_wf_positive_fold_frac
    )

    return {
        "gate": "cpcv_pbo",
        "passed": passed,
        "pbo": _safe_float(pbo),
        "matrix_source": matrix_source,
        "n_candidates": int(n_candidates),
        "n_splits": s_int,
        "n_test_splits": k_int,
        "n_combinations": int(len(lambdas)),
        "purge_bars": p_int,
        "embargo_bars": e_int,
        "min_observed_purge_gap": int(min_purge_gap if min_purge_gap < n_obs else p_int),
        "min_observed_embargo_gap": int(min_embargo_gap if min_embargo_gap < n_obs else e_int),
        "mean_purged_embargoed_bars": _safe_float(float(np.mean(purged_counts))),
        "logit_distribution": {
            "mean": _safe_float(float(np.mean(lam_arr))),
            "median": _safe_float(float(q50)),
            "std": _safe_float(float(np.std(lam_arr, ddof=1))) if len(lam_arr) > 1 else 0.0,
            "min": _safe_float(float(np.min(lam_arr))),
            "max": _safe_float(float(np.max(lam_arr))),
            "p10": _safe_float(float(q10)),
            "p25": _safe_float(float(q25)),
            "p75": _safe_float(float(q75)),
            "p90": _safe_float(float(q90)),
        },
        "mean_oos_relative_rank": _safe_float(float(np.mean(omegas))),
        "is_oos_rank_corr": _safe_float(float(np.mean(cross_rank_corrs))),
        "p_oos_loss": _safe_float(float(np.mean(np.asarray(oos_winner_scores) < 0.0))),
        "wf_is_sharpe_mean": _safe_float(wf_is_mean),
        "wf_oos_sharpe_mean": _safe_float(wf_oos_mean),
        "wf_efficiency": _safe_float(wf_eff),
        "wf_positive_fold_frac": _safe_float(wf_pos_frac),
        "wf_folds": wf_folds,
    }


# --------------------------------------------------------------------------- Gate 5: Deflated Sharpe Ratio
def _expected_max_sharpe_per_period(n_trials: int, var_sr_per_period: float) -> float:
    if n_trials <= 1 or var_sr_per_period <= 0.0:
        return 0.0
    z1 = float(stats.norm.ppf(1.0 - 1.0 / n_trials))
    z2 = float(stats.norm.ppf(1.0 - 1.0 / (n_trials * math.e)))
    return float(math.sqrt(var_sr_per_period) * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2))


def gate_deflated_sharpe(
    net_returns: np.ndarray,
    effective_n_trials: int,
    *,
    peer_returns_matrix: Optional[Any] = None,
    config: Optional[AlphaFactoryConfig] = None,
) -> Dict[str, Any]:
    """Gate 5: Bailey & López de Prado (2014) Deflated Sharpe Ratio & multiple-testing haircut."""
    cfg = config or AlphaFactoryConfig()
    r = np.asarray(net_returns, dtype=float)
    n_obs = int(len(r))
    n_trials_int = max(1, int(effective_n_trials))
    ppy = float(cfg.periods_per_year)

    empirical_sr_sd_ann = 0.0
    if peer_returns_matrix is not None:
        mat = np.asarray(peer_returns_matrix, dtype=float)
        if mat.ndim == 2 and mat.shape[1] >= 2 and np.isfinite(mat).all():
            col_sr_ann = _per_period_sharpe_cols(mat) * math.sqrt(ppy)
            emp_sd = float(np.std(col_sr_ann, ddof=1))
            if math.isfinite(emp_sd) and emp_sd > 0.0:
                empirical_sr_sd_ann = emp_sd

    effective_sr_sd_ann = max(float(cfg.firm_sr_sd_annual), empirical_sr_sd_ann)
    var_sr_per = (effective_sr_sd_ann ** 2) / ppy
    sr_star_per = _expected_max_sharpe_per_period(n_trials_int, var_sr_per)
    sr_star_ann = float(sr_star_per * math.sqrt(ppy))

    sd = float(np.std(r, ddof=1)) if n_obs >= 2 else 0.0
    if n_obs < 3 or not math.isfinite(sd) or sd <= 1e-15:
        return {
            "gate": "deflated_sharpe",
            "passed": False,
            "n_obs": n_obs,
            "effective_n_trials": n_trials_int,
            "raw_sharpe": 0.0,
            "sr_per_period": 0.0,
            "sr_star": _safe_float(sr_star_ann),
            "sr_star_per_period": _safe_float(sr_star_per),
            "sharpe_after_haircut": _safe_float(-sr_star_ann),
            "haircut_pct": 1.0,
            "psr": 0.0,
            "dsr": 0.0,
            "dsr_z_score": 0.0,
            "skewness": 0.0,
            "excess_kurtosis": 0.0,
            "sr_se_per_period": 0.0,
            "firm_sr_sd_annual": _safe_float(cfg.firm_sr_sd_annual),
            "empirical_trial_sr_sd_annual": _safe_float(empirical_sr_sd_ann),
            "effective_sr_sd_annual": _safe_float(effective_sr_sd_ann),
        }

    sr_per = float(np.mean(r)) / sd
    raw_sr_ann = float(sr_per * math.sqrt(ppy))
    skewness = _safe_float(float(stats.skew(r, bias=True)))
    excess_kurtosis = _safe_float(float(stats.kurtosis(r, fisher=True, bias=True)))

    var_factor = max(1.0 - skewness * sr_per + ((excess_kurtosis + 2.0) / 4.0) * (sr_per ** 2), 1e-12)
    sr_se_per = float(math.sqrt(var_factor / (n_obs - 1)))

    psr_z = sr_per / sr_se_per
    dsr_z = (sr_per - sr_star_per) / sr_se_per
    psr = float(np.clip(stats.norm.cdf(psr_z), 0.0, 1.0))
    dsr = float(np.clip(stats.norm.cdf(dsr_z), 0.0, 1.0))
    haircut_pct = _safe_float(sr_star_ann / raw_sr_ann) if raw_sr_ann > 1e-12 else 1.0

    passed = bool(n_obs >= cfg.min_obs and psr >= cfg.min_psr and dsr >= cfg.min_dsr)

    return {
        "gate": "deflated_sharpe",
        "passed": passed,
        "n_obs": n_obs,
        "effective_n_trials": n_trials_int,
        "raw_sharpe": _safe_float(raw_sr_ann),
        "sr_per_period": _safe_float(sr_per),
        "sr_star": _safe_float(sr_star_ann),
        "sr_star_per_period": _safe_float(sr_star_per),
        "sharpe_after_haircut": _safe_float(raw_sr_ann - sr_star_ann),
        "haircut_pct": haircut_pct,
        "psr": _safe_float(psr),
        "dsr": _safe_float(dsr),
        "dsr_z_score": _safe_float(dsr_z),
        "skewness": skewness,
        "excess_kurtosis": excess_kurtosis,
        "sr_se_per_period": _safe_float(sr_se_per),
        "firm_sr_sd_annual": _safe_float(cfg.firm_sr_sd_annual),
        "empirical_trial_sr_sd_annual": _safe_float(empirical_sr_sd_ann),
        "effective_sr_sd_annual": _safe_float(effective_sr_sd_ann),
    }


# --------------------------------------------------------------------------- Gate 6: Regime Robustness
def _classify_market_regimes(market_df: pd.DataFrame, window: int) -> np.ndarray:
    """Classify each bar into Calm-Bull, Trend-Vol, Crash-Stress, or Chop/Mean-Revert."""
    close = market_df["close"].to_numpy(dtype=float)
    n = len(close)
    w = max(5, min(int(window), max(5, n // 4)))

    ret = np.zeros(n, dtype=float)
    ret[1:] = close[1:] / close[:-1] - 1.0

    ret_s = pd.Series(ret)
    close_s = pd.Series(close)
    vol = ret_s.rolling(w, min_periods=2).std(ddof=1).bfill().fillna(0.0).to_numpy(dtype=float)

    mom = np.zeros(n, dtype=float)
    abs_path = np.abs(np.diff(close, prepend=close[0]))
    er = np.zeros(n, dtype=float)
    for t in range(n):
        lo = max(0, t - w)
        mom[t] = close[t] / close[lo] - 1.0
        denom = float(np.sum(abs_path[lo + 1 : t + 1])) + 1e-12
        er[t] = abs(close[t] - close[lo]) / denom

    peak_w = max(w * 3, 60)
    roll_peak = close_s.rolling(peak_w, min_periods=1).max().to_numpy(dtype=float)
    dd = 1.0 - close / np.maximum(roll_peak, 1e-12)

    vol_50 = float(np.percentile(vol, 50))
    vol_75 = float(np.percentile(vol, 75))
    dd_85 = max(0.06, float(np.percentile(dd, 85)))
    ret_05 = float(np.percentile(ret, 5))
    er_50 = float(np.percentile(er, 50))

    labels = np.full(n, REGIME_CHOP_MEAN_REVERT, dtype=object)
    sqrt_w = math.sqrt(float(w))
    for t in range(n):
        is_crash = (
            (dd[t] >= dd_85 and mom[t] < 0.0)
            or (ret[t] <= ret_05 and vol[t] >= vol_75 and ret[t] < 0.0)
            or (vol[t] > 1e-12 and mom[t] <= -1.5 * vol[t] * sqrt_w)
        )
        if is_crash:
            labels[t] = REGIME_CRASH_STRESS
        elif mom[t] > 0.0 and vol[t] <= vol_50:
            labels[t] = REGIME_CALM_BULL
        elif vol[t] > vol_50 and (er[t] >= er_50 or abs(mom[t]) >= 0.75 * vol[t] * sqrt_w):
            labels[t] = REGIME_TREND_VOL
        else:
            labels[t] = REGIME_CHOP_MEAN_REVERT
    return labels


def _assign_week_buckets(market_df: pd.DataFrame, config: AlphaFactoryConfig) -> np.ndarray:
    n = len(market_df)
    if isinstance(market_df.index, pd.DatetimeIndex):
        t0 = market_df.index[0]
        elapsed_sec = (market_df.index - t0).total_seconds().to_numpy(dtype=float)
        return np.floor(elapsed_sec / (7.0 * 86_400.0)).astype(int)
    bar_ms = _infer_bar_duration_ms(market_df, config)
    bars_per_week = max(1, min(max(1, n // 4), int(round((7.0 * 86_400_000.0) / max(bar_ms, 1.0)))))
    return (np.arange(n) // bars_per_week).astype(int)


def gate_regime_robustness(
    net_returns: np.ndarray,
    market_df: pd.DataFrame,
    *,
    is_tail_hedge: bool = False,
    config: Optional[AlphaFactoryConfig] = None,
) -> Dict[str, Any]:
    """Gate 6: Multi-regime performance & single-regime / single-outlier-week concentration audit."""
    cfg = config or AlphaFactoryConfig()
    r = np.asarray(net_returns, dtype=float)
    labels = _classify_market_regimes(market_df, cfg.regime_window)
    total_pnl = float(np.sum(r))

    regimes_out: Dict[str, Dict[str, Any]] = {}
    max_regime_share = 0.0
    dominant_regime = REGIME_CHOP_MEAN_REVERT
    n_positive_regimes = 0
    n_populated_regimes = 0

    for reg in ALL_REGIMES:
        mask = labels == reg
        n_bars = int(np.sum(mask))
        sub = r[mask]
        reg_pnl = float(np.sum(sub)) if n_bars > 0 else 0.0
        reg_share = (reg_pnl / total_pnl) if total_pnl > 1e-12 else (1.0 if reg_pnl > 0.0 else 0.0)
        reg_sr = _annualized_sharpe(sub, cfg.periods_per_year) if n_bars >= 3 else 0.0
        hit_rate = float(np.mean(sub > 0.0)) if n_bars > 0 else 0.0
        regimes_out[reg] = {
            "n_bars": n_bars,
            "total_pnl": _safe_float(reg_pnl),
            "pnl_share": _safe_float(reg_share),
            "sharpe": _safe_float(reg_sr),
            "hit_rate": _safe_float(hit_rate),
        }
        if n_bars >= cfg.min_regime_bars_for_check:
            n_populated_regimes += 1
            if reg_pnl > 0.0:
                n_positive_regimes += 1
        if total_pnl > 1e-12 and reg_share > max_regime_share:
            max_regime_share = reg_share
            dominant_regime = reg

    week_ids = _assign_week_buckets(market_df, cfg)
    unique_weeks = np.unique(week_ids)
    max_week_share = 0.0
    dominant_week = "W000"
    if total_pnl > 1e-12:
        for wk in unique_weeks:
            wk_pnl = float(np.sum(r[week_ids == wk]))
            share = wk_pnl / total_pnl
            if share > max_week_share:
                max_week_share = share
                dominant_week = f"W{int(wk):03d}"
    else:
        max_regime_share = 1.0
        max_week_share = 1.0

    crash_pnl = regimes_out[REGIME_CRASH_STRESS]["total_pnl"]
    req_pos_regimes = min(cfg.min_positive_regimes, max(1, n_populated_regimes))

    if total_pnl <= 0.0:
        passed = False
        exemption_applied = False
    elif is_tail_hedge:
        # Tail-hedge sleeve is exempt from 85% concentration caps ONLY if it genuinely earns in CRASH_STRESS
        passed = bool(crash_pnl > 0.0)
        exemption_applied = passed
    else:
        exemption_applied = False
        passed = bool(
            max_regime_share <= cfg.max_single_regime_pnl_share
            and max_week_share <= cfg.max_single_week_pnl_share
            and n_positive_regimes >= req_pos_regimes
        )

    return {
        "gate": "regime_robustness",
        "passed": passed,
        "total_net_pnl": _safe_float(total_pnl),
        "is_tail_hedge": bool(is_tail_hedge),
        "tail_hedge_exemption_applied": bool(exemption_applied),
        "max_regime_pnl_share": _safe_float(max_regime_share),
        "dominant_regime": dominant_regime,
        "max_week_pnl_share": _safe_float(max_week_share),
        "dominant_week": dominant_week,
        "n_weeks_evaluated": int(len(unique_weeks)),
        "n_populated_regimes": int(n_populated_regimes),
        "n_positive_regimes": int(n_positive_regimes),
        "regimes": regimes_out,
    }


# --------------------------------------------------------------------------- Gate 7: Orthogonality & Marginal Sharpe
def _normalize_portfolio_sleeves(
    portfolio_returns: Optional[Any],
    asset_returns: np.ndarray,
) -> Dict[str, np.ndarray]:
    n = len(asset_returns)
    if portfolio_returns is None:
        return {"market_benchmark": asset_returns.astype(float, copy=True)}

    if isinstance(portfolio_returns, Mapping):
        if len(portfolio_returns) == 0:
            return {"market_benchmark": asset_returns.astype(float, copy=True)}
        sleeves: Dict[str, np.ndarray] = {}
        for k, v in portfolio_returns.items():
            arr = np.asarray(v, dtype=float)
            if arr.ndim != 1 or len(arr) != n:
                raise ValueError(f"Sleeve {k!r} must be 1D of length {n}, got shape {arr.shape}")
            if not np.isfinite(arr).all():
                raise ValueError(f"Sleeve {k!r} must contain only finite values")
            sleeves[str(k)] = arr
        return sleeves

    if isinstance(portfolio_returns, pd.DataFrame):
        if len(portfolio_returns) != n or portfolio_returns.shape[1] == 0:
            raise ValueError(f"portfolio_returns DataFrame must have {n} rows and >=1 columns")
        sleeves = {}
        for col in portfolio_returns.columns:
            arr = portfolio_returns[col].to_numpy(dtype=float)
            if not np.isfinite(arr).all():
                raise ValueError(f"portfolio_returns[{col!r}] must contain only finite values")
            sleeves[str(col)] = arr
        return sleeves

    arr = np.asarray(portfolio_returns, dtype=float)
    if arr.ndim == 1:
        if len(arr) != n:
            raise ValueError(f"portfolio_returns must have length {n}, got {len(arr)}")
        if not np.isfinite(arr).all():
            raise ValueError("portfolio_returns must contain only finite values")
        return {"existing_portfolio": arr}
    if arr.ndim == 2:
        if arr.shape[0] != n or arr.shape[1] < 1:
            raise ValueError(f"portfolio_returns 2D must have shape ({n}, >=1), got {arr.shape}")
        if not np.isfinite(arr).all():
            raise ValueError("portfolio_returns must contain only finite values")
        return {f"sleeve_{i}": arr[:, i] for i in range(arr.shape[1])}
    raise ValueError(f"Unsupported portfolio_returns dimensionality: {arr.ndim}")


def gate_orthogonality(
    net_returns: np.ndarray,
    market_df: pd.DataFrame,
    portfolio_returns: Optional[Any] = None,
    config: Optional[AlphaFactoryConfig] = None,
) -> Dict[str, Any]:
    """Gate 7: Portfolio/sleeve correlation, downside tail correlation & marginal Sharpe contribution."""
    cfg = config or AlphaFactoryConfig()
    cand = np.asarray(net_returns, dtype=float)
    asset_returns, _ = _extract_asset_returns_and_funding(market_df)
    sleeves = _normalize_portfolio_sleeves(portfolio_returns, asset_returns)

    sleeve_mat = np.column_stack([sleeves[k] for k in sorted(sleeves.keys())])
    port = np.mean(sleeve_mat, axis=1)

    sleeve_corrs = {k: _safe_pearson(cand, sleeves[k]) for k in sorted(sleeves.keys())}
    port_corr = _safe_pearson(cand, port)
    max_abs_sleeve_corr = max((abs(v) for v in sleeve_corrs.values()), default=0.0)

    # Downside tail correlation on worst `tail_quantile` fraction of existing portfolio bars
    n = len(port)
    k_tail = min(n, max(10, int(math.floor(cfg.tail_quantile * n))))
    tail_idx = np.argsort(port)[:k_tail]
    tail_corr = _safe_pearson(cand[tail_idx], port[tail_idx])
    tail_cond_mean_cand = _safe_float(float(np.mean(cand[tail_idx]))) if len(tail_idx) > 0 else 0.0

    ppy = float(cfg.periods_per_year)
    cand_sr = _annualized_sharpe(cand, ppy)
    port_sr = _annualized_sharpe(port, ppy)

    w = float(cfg.marginal_allocation_weight)
    port_sd = float(np.std(port, ddof=1)) if n >= 2 else 0.0
    cand_sd = float(np.std(cand, ddof=1)) if n >= 2 else 0.0
    if port_sd > 1e-15 and cand_sd > 1e-15:
        cand_vol_matched = cand * (port_sd / cand_sd)
    else:
        cand_vol_matched = cand

    blended_vol_matched = (1.0 - w) * port + w * cand_vol_matched
    blended_raw = (1.0 - w) * port + w * cand
    blended_sr = _annualized_sharpe(blended_vol_matched, ppy)
    blended_raw_sr = _annualized_sharpe(blended_raw, ppy)

    delta_sr = _safe_float(blended_sr - port_sr)
    delta_sr_raw = _safe_float(blended_raw_sr - port_sr)
    analytical_edge = _safe_float(cand_sr - port_corr * port_sr)

    passed = bool(
        abs(port_corr) <= cfg.max_portfolio_correlation
        and max_abs_sleeve_corr <= cfg.max_sleeve_correlation
        and tail_corr <= cfg.max_tail_correlation
        and delta_sr > cfg.min_delta_portfolio_sharpe
    )

    return {
        "gate": "orthogonality",
        "passed": passed,
        "portfolio_correlation": _safe_float(port_corr),
        "max_abs_sleeve_correlation": _safe_float(max_abs_sleeve_corr),
        "sleeve_correlations": sleeve_corrs,
        "tail_correlation": _safe_float(tail_corr),
        "tail_n_obs": int(len(tail_idx)),
        "tail_cond_mean_candidate": tail_cond_mean_cand,
        "candidate_sharpe": _safe_float(cand_sr),
        "existing_portfolio_sharpe": _safe_float(port_sr),
        "blended_portfolio_sharpe": _safe_float(blended_sr),
        "delta_portfolio_sharpe": delta_sr,
        "delta_portfolio_sharpe_raw": delta_sr_raw,
        "analytical_marginal_edge": analytical_edge,
        "allocation_weight": _safe_float(w),
    }


# --------------------------------------------------------------------------- Gate 8: Parameter Stability
def _perturb_scalar(
    key: str,
    val: Union[int, float],
    direction: int,
    pct: float,
    bounds: Mapping[str, Tuple[Optional[float], Optional[float]]],
) -> Union[int, float]:
    lo_b, hi_b = bounds.get(key, (None, None))
    is_int = isinstance(val, (int, np.integer)) and not isinstance(val, bool)
    factor = 1.0 + direction * pct

    if is_int:
        iv = int(val)
        if iv == 0:
            cand = int(direction)
        else:
            raw = int(round(iv * factor))
            if raw == iv:
                raw = iv + direction
            cand = raw
        if iv >= 1 and lo_b is None:
            cand = max(1, cand)
        if lo_b is not None:
            cand = max(int(math.ceil(lo_b)), cand)
        if hi_b is not None:
            cand = min(int(math.floor(hi_b)), cand)
        return int(cand)

    fv = float(val)
    cand_f = (direction * pct) if abs(fv) <= 1e-15 else (fv * factor)
    if lo_b is not None:
        cand_f = max(float(lo_b), cand_f)
    if hi_b is not None:
        cand_f = min(float(hi_b), cand_f)
    return float(cand_f)


def gate_parameter_stability(
    signal_fn: Callable[..., Any],
    market_df: pd.DataFrame,
    params: Optional[Mapping[str, Any]] = None,
    *,
    param_bounds: Optional[Mapping[str, Tuple[Optional[float], Optional[float]]]] = None,
    base_sharpe: Optional[float] = None,
    config: Optional[AlphaFactoryConfig] = None,
) -> Dict[str, Any]:
    """Gate 8: ±15% parameter neighborhood perturbation & cliff-sensitivity check."""
    cfg = config or AlphaFactoryConfig()
    df = _validate_market_df(market_df)
    base_params = dict(params or {})
    bounds = dict(param_bounds or {})
    asset_returns, funding_rates = _extract_asset_returns_and_funding(df)

    if base_sharpe is None:
        base_sig = _invoke_signal_fn(signal_fn, df, base_params)
        base_pos = _signal_to_positions(base_sig, cfg)
        base_sim = _simulate_strategy(base_pos, asset_returns, funding_rates, cfg, extra_bar_lag=0, cost_mult=1.0)
        base_sr = _annualized_sharpe(base_sim["net_returns"], cfg.periods_per_year)
    else:
        base_sr = float(base_sharpe)

    numeric_keys = [
        k
        for k, v in sorted(base_params.items())
        if isinstance(v, (int, float, np.integer, np.floating)) and not isinstance(v, bool)
    ]

    if not numeric_keys:
        passed = bool(base_sr > 0.0)
        return {
            "gate": "parameter_stability",
            "passed": passed,
            "parameter_free": True,
            "perturbation_pct": _safe_float(cfg.param_perturbation_pct),
            "base_sharpe": _safe_float(base_sr),
            "n_neighbors": 0,
            "min_neighbor_sharpe": _safe_float(base_sr),
            "median_neighbor_sharpe": _safe_float(base_sr),
            "mean_neighbor_sharpe": _safe_float(base_sr),
            "stability_ratio": 1.0 if base_sr > 0.0 else 0.0,
            "cliff_drop_pct": 0.0 if base_sr > 0.0 else 1.0,
            "positive_neighbor_frac": 1.0 if base_sr > 0.0 else 0.0,
            "neighbors": [],
        }

    neighbor_specs: List[Tuple[str, Dict[str, Any]]] = []
    pct = float(cfg.param_perturbation_pct)
    for k in numeric_keys:
        for direction, tag in ((-1, "-"), (1, "+")):
            p_new = dict(base_params)
            new_val = _perturb_scalar(k, base_params[k], direction, pct, bounds)
            if new_val == base_params[k]:
                continue
            p_new[k] = new_val
            neighbor_specs.append((f"{k}:{tag}{int(round(pct * 100))}%", p_new))

    if len(numeric_keys) >= 2:
        for direction, tag in ((-1, "all-"), (1, "all+")):
            p_new = dict(base_params)
            changed = False
            for k in numeric_keys:
                new_val = _perturb_scalar(k, base_params[k], direction, pct, bounds)
                if new_val != base_params[k]:
                    changed = True
                p_new[k] = new_val
            if changed:
                neighbor_specs.append((f"{tag}{int(round(pct * 100))}%", p_new))

    neighbor_results: List[Dict[str, Any]] = []
    neighbor_sharpes: List[float] = []
    for label, p_nb in neighbor_specs:
        try:
            sig_nb = _invoke_signal_fn(signal_fn, df, p_nb)
            pos_nb = _signal_to_positions(sig_nb, cfg)
            sim_nb = _simulate_strategy(pos_nb, asset_returns, funding_rates, cfg, extra_bar_lag=0, cost_mult=1.0)
            sr_nb = _annualized_sharpe(sim_nb["net_returns"], cfg.periods_per_year)
            err = None
        except Exception as exc:  # Domain cliff / invalid neighbor parameter
            sr_nb = 0.0
            err = f"{type(exc).__name__}: {exc}"
        neighbor_sharpes.append(sr_nb)
        neighbor_results.append(
            {
                "perturbation": label,
                "params": to_json_safe(p_nb),
                "net_sharpe": _safe_float(sr_nb),
                "error": err,
            }
        )

    if not neighbor_sharpes:
        min_nb = base_sr
        med_nb = base_sr
        mean_nb = base_sr
        pos_frac = 1.0 if base_sr > 0.0 else 0.0
    else:
        arr_nb = np.asarray(neighbor_sharpes, dtype=float)
        min_nb = float(np.min(arr_nb))
        med_nb = float(np.median(arr_nb))
        mean_nb = float(np.mean(arr_nb))
        pos_frac = float(np.mean(arr_nb > 0.0))

    stability_ratio = _safe_float(min_nb / base_sr) if base_sr > 1e-12 else 0.0
    cliff_drop = _safe_float(1.0 - stability_ratio) if base_sr > 1e-12 else 1.0

    passed = bool(
        base_sr > 0.0
        and min_nb > 0.0
        and stability_ratio >= cfg.min_param_stability_ratio
    )

    return {
        "gate": "parameter_stability",
        "passed": passed,
        "parameter_free": False,
        "perturbation_pct": _safe_float(pct),
        "base_sharpe": _safe_float(base_sr),
        "n_neighbors": int(len(neighbor_results)),
        "min_neighbor_sharpe": _safe_float(min_nb),
        "median_neighbor_sharpe": _safe_float(med_nb),
        "mean_neighbor_sharpe": _safe_float(mean_nb),
        "stability_ratio": stability_ratio,
        "cliff_drop_pct": cliff_drop,
        "positive_neighbor_frac": _safe_float(pos_frac),
        "neighbors": neighbor_results,
    }


# --------------------------------------------------------------------------- Gate 9: Cryptographic Graveyard Ledger
def _load_ledger_entries_from_path(ledger_path: Union[str, Path]) -> List[Dict[str, Any]]:
    path = Path(ledger_path)
    if not path.exists():
        return []
    entries: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line_no, raw_line in enumerate(fh, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                rec = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Corrupt JSON in graveyard ledger {path} at line {line_no}: {exc}") from exc
            if not isinstance(rec, dict):
                raise ValueError(f"Expected JSON object in graveyard ledger {path} at line {line_no}")
            entries.append(rec)
    return entries


def verify_graveyard_ledger(
    source: Union["AlphaFactory", Sequence[Union[AlphaFactoryVerdict, Mapping[str, Any]]], str, Path],
) -> Dict[str, Any]:
    """Verify the entire SHA-256 hash chain of an Alpha-Factory graveyard ledger."""
    if isinstance(source, AlphaFactory):
        records = source.entries
    elif isinstance(source, (str, Path)):
        records = _load_ledger_entries_from_path(source)
    else:
        records = [
            item.to_dict() if isinstance(item, AlphaFactoryVerdict) else dict(item)
            for item in source
        ]

    expected_prev = GENESIS_HASH
    tampered_indices: List[int] = []
    errors: List[str] = []

    for idx, rec in enumerate(records):
        rec_idx = rec.get("ledger_index")
        if rec_idx != idx:
            tampered_indices.append(idx)
            errors.append(f"Entry {idx}: ledger_index mismatch (got {rec_idx!r}, expected {idx}).")
            continue
        prev_h = rec.get("prev_hash")
        if prev_h != expected_prev:
            tampered_indices.append(idx)
            errors.append(f"Entry {idx}: prev_hash link broken (got {prev_h!r}, expected {expected_prev!r}).")
            continue
        stored_hash = rec.get("certificate_hash")
        recomputed = _compute_certificate_hash(rec)
        if stored_hash != recomputed:
            tampered_indices.append(idx)
            errors.append(
                f"Entry {idx}: certificate_hash mismatch (stored {stored_hash!r} != computed {recomputed!r})."
            )
            continue
        expected_prev = stored_hash

    return {
        "valid": len(tampered_indices) == 0,
        "n_entries": int(len(records)),
        "head_hash": expected_prev,
        "tampered_indices": tampered_indices,
        "errors": errors,
    }


def _append_ledger_entry_durable(path: Path, record: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(to_json_safe(record), sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())


def _deterministic_candidate_id(name: str, params: Mapping[str, Any], ledger_index: int) -> str:
    payload = {"name": name.strip(), "params": to_json_safe(params), "ledger_index": int(ledger_index)}
    digest = hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()[:16]
    slug = "".join(ch.lower() if ch.isalnum() else "_" for ch in name.strip()).strip("_")[:24] or "alpha"
    return f"{slug}_{digest}"


# --------------------------------------------------------------------------- AlphaFactory Orchestrator
class AlphaFactory:
    """Stateful 9-gate quant research Alpha-Factory & tamper-evident Strategy Graveyard."""

    def __init__(
        self,
        config: Optional[AlphaFactoryConfig] = None,
        *,
        ledger_path: Optional[Union[str, Path]] = None,
    ) -> None:
        self.config: AlphaFactoryConfig = config or AlphaFactoryConfig()
        resolved_path = ledger_path if ledger_path is not None else self.config.ledger_path
        self._ledger_path: Optional[Path] = Path(resolved_path) if resolved_path is not None else None
        self._entries: List[Dict[str, Any]] = []
        self._cumulative_ledger_trials: int = 0
        self._head_hash: str = GENESIS_HASH

        if self._ledger_path is not None and self._ledger_path.exists():
            loaded = _load_ledger_entries_from_path(self._ledger_path)
            check = verify_graveyard_ledger(loaded)
            if not check["valid"]:
                raise ValueError(
                    f"Refusing to load tampered graveyard ledger {self._ledger_path}: {check['errors']}"
                )
            self._entries = loaded
            self._head_hash = str(check["head_hash"])
            self._cumulative_ledger_trials = sum(
                int(rec.get("trial_accounting", {}).get("candidate_trials", 1))
                for rec in loaded
            )

    @property
    def ledger_path(self) -> Optional[Path]:
        return self._ledger_path

    @property
    def cumulative_trials(self) -> int:
        return int(self.config.base_n_trials + self._cumulative_ledger_trials)

    @property
    def entries(self) -> List[Dict[str, Any]]:
        return copy.deepcopy(self._entries)

    def verify_ledger(self) -> Dict[str, Any]:
        return verify_graveyard_ledger(self._entries)

    def summary(self) -> Dict[str, Any]:
        return graveyard_registry_summary(self)

    def evaluate(
        self,
        candidate: AlphaCandidate,
        market_df: pd.DataFrame,
        *,
        portfolio_returns: Optional[Any] = None,
        peer_returns_matrix: Optional[Any] = None,
    ) -> AlphaFactoryVerdict:
        """Evaluate a candidate alpha through all 9 gates and seal its certificate in the ledger."""
        if not isinstance(candidate, AlphaCandidate):
            raise TypeError(f"candidate must be an AlphaCandidate, got {type(candidate).__name__}")
        cfg = self.config
        df = _validate_market_df(market_df)
        asset_returns, funding_rates = _extract_asset_returns_and_funding(df)

        prior_ledger_trials = int(self._cumulative_ledger_trials)
        candidate_trials = int(candidate.n_trials)
        effective_n_trials = max(1, int(cfg.base_n_trials) + prior_ledger_trials + candidate_trials)
        effective_peer_matrix = (
            peer_returns_matrix if peer_returns_matrix is not None else candidate.peer_returns_matrix
        )

        # Gate 1: Lookahead Shuffling Invariance
        g1 = gate_lookahead_invariance(candidate.signal_fn, df, candidate.params, cfg)

        # Compute base positions & baseline net return series once
        raw_sig = _invoke_signal_fn(candidate.signal_fn, df, candidate.params)
        positions = _signal_to_positions(raw_sig, cfg)
        base_sim = _simulate_strategy(positions, asset_returns, funding_rates, cfg, extra_bar_lag=0, cost_mult=1.0)
        net_returns_1x = base_sim["net_returns"]

        # Gate 2: Causal Arrival-Latency Stress
        g2 = gate_arrival_latency(positions, df, cfg)

        # Gate 3: Execution Realism & Cost-Elasticity Stress
        g3 = gate_cost_elasticity(positions, df, cfg)

        # Gate 4: Purged Walk-Forward & CPCV / PBO
        g4 = gate_cpcv_pbo(net_returns_1x, peer_returns_matrix=effective_peer_matrix, config=cfg)

        # Gate 5: Deflated Sharpe Ratio & Multiple-Testing Haircut
        g5 = gate_deflated_sharpe(
            net_returns_1x,
            effective_n_trials=effective_n_trials,
            peer_returns_matrix=effective_peer_matrix,
            config=cfg,
        )

        # Gate 6: Regime Robustness
        g6 = gate_regime_robustness(net_returns_1x, df, is_tail_hedge=candidate.is_tail_hedge, config=cfg)

        # Gate 7: Orthogonality & Marginal Portfolio Sharpe
        g7 = gate_orthogonality(net_returns_1x, df, portfolio_returns=portfolio_returns, config=cfg)

        # Gate 8: Parameter Stability / Cliff-Sensitivity
        g8 = gate_parameter_stability(
            candidate.signal_fn,
            df,
            candidate.params,
            param_bounds=candidate.param_bounds,
            base_sharpe=g3["net_sharpe_1x"],
            config=cfg,
        )

        # Classify hard (GRAVEYARD) vs soft (ITERATE) failures across Gates 1..8
        hard_failures: List[str] = []
        soft_failures: List[str] = []

        # Gate 1 checks -> any failure is immediate GRAVEYARD
        if not g1["passed"]:
            if not g1["deterministic"]:
                hard_failures.append("Gate 1 (lookahead_invariance): signal_fn is non-deterministic across identical inputs.")
            if g1["n_cutoffs_failed"] > 0:
                hard_failures.append(
                    f"Gate 1 (lookahead_invariance): future data leaked into t <= t_cut on "
                    f"{g1['n_cutoffs_failed']}/{len(g1['cutoffs_tested'])} cutoffs "
                    f"(first_failing_cutoff={g1['first_failing_cutoff']}, "
                    f"first_mismatch_index={g1['first_mismatch_index']}, "
                    f"max_abs_diff={g1['max_abs_diff']:.6g})."
                )

        # Gate 2 checks
        if g2["lag0_sharpe"] <= 0.0:
            hard_failures.append(f"Gate 2 (arrival_latency): lag-0 net Sharpe is non-positive ({g2['lag0_sharpe']:.3f}).")
        if g2["lag1_sharpe"] <= cfg.min_lag1_sharpe:
            hard_failures.append(
                f"Gate 2 (arrival_latency): +1-bar delayed net Sharpe collapsed ({g2['lag1_sharpe']:.3f} <= {cfg.min_lag1_sharpe:.3f})."
            )
        if g2["ms1000_sharpe"] <= 0.0:
            hard_failures.append(f"Gate 2 (arrival_latency): 1000ms delayed net Sharpe is non-positive ({g2['ms1000_sharpe']:.3f}).")
        if g2["alpha_half_life_bars"] < cfg.graveyard_half_life_bars:
            hard_failures.append(
                f"Gate 2 (arrival_latency): alpha half-life collapsed ({g2['alpha_half_life_bars']:.2f} < {cfg.graveyard_half_life_bars:.2f} bars)."
            )
        elif g2["alpha_half_life_bars"] < cfg.min_alpha_half_life_bars:
            soft_failures.append(
                f"Gate 2 (arrival_latency): alpha half-life below promotion bar ({g2['alpha_half_life_bars']:.2f} < {cfg.min_alpha_half_life_bars:.2f} bars)."
            )
        if g2["lag0_sharpe"] > 0.0 and g2["sharpe_decay_elasticity"] > cfg.max_latency_decay_elasticity:
            soft_failures.append(
                f"Gate 2 (arrival_latency): Sharpe decay elasticity too steep ({g2['sharpe_decay_elasticity']:.3f} > {cfg.max_latency_decay_elasticity:.3f})."
            )

        # Gate 3 checks
        if g3["net_sharpe_1x"] <= 0.0:
            hard_failures.append(f"Gate 3 (cost_elasticity): 1.0x net Sharpe is non-positive ({g3['net_sharpe_1x']:.3f}).")
        elif g3["net_sharpe_1x"] < cfg.min_net_sharpe:
            soft_failures.append(
                f"Gate 3 (cost_elasticity): 1.0x net Sharpe below development bar ({g3['net_sharpe_1x']:.3f} < {cfg.min_net_sharpe:.2f})."
            )
        if g3["net_sharpe_2x"] <= cfg.min_2x_cost_sharpe:
            hard_failures.append(
                f"Gate 3 (cost_elasticity): 2.0x stressed cost net Sharpe failed ({g3['net_sharpe_2x']:.3f} <= {cfg.min_2x_cost_sharpe:.2f})."
            )
        if g3["cost_breakeven_x"] < cfg.graveyard_cost_breakeven_x:
            hard_failures.append(
                f"Gate 3 (cost_elasticity): breakeven cost multiplier below survival floor ({g3['cost_breakeven_x']:.2f}x < {cfg.graveyard_cost_breakeven_x:.2f}x)."
            )
        elif g3["cost_breakeven_x"] < cfg.min_cost_breakeven_x:
            soft_failures.append(
                f"Gate 3 (cost_elasticity): breakeven cost multiplier below 2.0x bar ({g3['cost_breakeven_x']:.2f}x < {cfg.min_cost_breakeven_x:.2f}x)."
            )
        if g3["profit_factor_1x"] <= 1.0:
            hard_failures.append(f"Gate 3 (cost_elasticity): profit factor <= 1.0 ({g3['profit_factor_1x']:.3f}).")
        elif g3["profit_factor_1x"] < cfg.min_profit_factor:
            soft_failures.append(
                f"Gate 3 (cost_elasticity): profit factor below gate ({g3['profit_factor_1x']:.3f} < {cfg.min_profit_factor:.2f})."
            )
        if g3["max_drawdown_1x"] >= cfg.graveyard_max_drawdown:
            hard_failures.append(
                f"Gate 3 (cost_elasticity): max drawdown breached ruin ceiling ({g3['max_drawdown_1x']:.1%} >= {cfg.graveyard_max_drawdown:.1%})."
            )
        elif g3["max_drawdown_1x"] >= cfg.max_drawdown:
            soft_failures.append(
                f"Gate 3 (cost_elasticity): max drawdown exceeded promotion gate ({g3['max_drawdown_1x']:.1%} >= {cfg.max_drawdown:.1%})."
            )

        # Gate 4 checks
        if g4["pbo"] >= cfg.max_pbo_graveyard:
            hard_failures.append(
                f"Gate 4 (cpcv_pbo): severe backtest overfitting detected (PBO={g4['pbo']:.3f} >= {cfg.max_pbo_graveyard:.2f})."
            )
        elif g4["pbo"] > cfg.max_pbo_promote:
            soft_failures.append(
                f"Gate 4 (cpcv_pbo): PBO above promotion threshold (PBO={g4['pbo']:.3f} > {cfg.max_pbo_promote:.2f})."
            )
        if g4["wf_oos_sharpe_mean"] <= 0.0:
            hard_failures.append(
                f"Gate 4 (cpcv_pbo): purged walk-forward mean OOS Sharpe is non-positive ({g4['wf_oos_sharpe_mean']:.3f})."
            )
        elif g4["wf_oos_sharpe_mean"] < cfg.min_wf_oos_sharpe:
            soft_failures.append(
                f"Gate 4 (cpcv_pbo): purged walk-forward mean OOS Sharpe below bar ({g4['wf_oos_sharpe_mean']:.3f} < {cfg.min_wf_oos_sharpe:.2f})."
            )
        if g4["wf_positive_fold_frac"] < cfg.min_wf_positive_fold_frac:
            soft_failures.append(
                f"Gate 4 (cpcv_pbo): positive WF fold fraction below bar ({g4['wf_positive_fold_frac']:.2f} < {cfg.min_wf_positive_fold_frac:.2f})."
            )

        # Gate 5 checks
        if g5["n_obs"] < cfg.min_obs:
            soft_failures.append(f"Gate 5 (deflated_sharpe): insufficient sample length ({g5['n_obs']} < {cfg.min_obs}).")
        if g5["dsr"] < cfg.graveyard_dsr_threshold and effective_n_trials >= cfg.graveyard_dsr_min_trials:
            hard_failures.append(
                f"Gate 5 (deflated_sharpe): DSR collapsed under N={effective_n_trials} cumulative trials "
                f"(DSR={g5['dsr']:.4f} < {cfg.graveyard_dsr_threshold:.2f}, hurdle SR*={g5['sr_star']:.2f})."
            )
        elif g5["dsr"] < cfg.min_dsr:
            soft_failures.append(
                f"Gate 5 (deflated_sharpe): DSR below promotion bar at N={effective_n_trials} trials "
                f"(DSR={g5['dsr']:.4f} < {cfg.min_dsr:.2f}, hurdle SR*={g5['sr_star']:.2f})."
            )
        if g5["psr"] < cfg.min_psr:
            soft_failures.append(
                f"Gate 5 (deflated_sharpe): PSR below promotion bar ({g5['psr']:.4f} < {cfg.min_psr:.2f})."
            )

        # Gate 6 checks
        if g6["total_net_pnl"] <= 0.0:
            hard_failures.append(f"Gate 6 (regime_robustness): total net PnL is non-positive ({g6['total_net_pnl']:.6f}).")
        elif not g6["passed"]:
            if candidate.is_tail_hedge:
                soft_failures.append(
                    "Gate 6 (regime_robustness): tagged as tail_hedge but failed to produce positive PnL in CRASH_STRESS."
                )
            else:
                if g6["max_regime_pnl_share"] > cfg.max_single_regime_pnl_share:
                    soft_failures.append(
                        f"Gate 6 (regime_robustness): single regime {g6['dominant_regime']} accounts for "
                        f"{g6['max_regime_pnl_share']:.1%} > {cfg.max_single_regime_pnl_share:.0%} of total PnL."
                    )
                if g6["max_week_pnl_share"] > cfg.max_single_week_pnl_share:
                    soft_failures.append(
                        f"Gate 6 (regime_robustness): single outlier week {g6['dominant_week']} accounts for "
                        f"{g6['max_week_pnl_share']:.1%} > {cfg.max_single_week_pnl_share:.0%} of total PnL."
                    )
                req_pos = min(cfg.min_positive_regimes, max(1, g6["n_populated_regimes"]))
                if g6["n_positive_regimes"] < req_pos:
                    soft_failures.append(
                        f"Gate 6 (regime_robustness): only {g6['n_positive_regimes']}/{g6['n_populated_regimes']} "
                        f"populated regimes positive (need >= {req_pos})."
                    )

        # Gate 7 checks
        if not g7["passed"]:
            if abs(g7["portfolio_correlation"]) > cfg.max_portfolio_correlation:
                soft_failures.append(
                    f"Gate 7 (orthogonality): |portfolio_corr|={abs(g7['portfolio_correlation']):.3f} > {cfg.max_portfolio_correlation:.2f}."
                )
            if g7["max_abs_sleeve_correlation"] > cfg.max_sleeve_correlation:
                soft_failures.append(
                    f"Gate 7 (orthogonality): max_abs_sleeve_corr={g7['max_abs_sleeve_correlation']:.3f} > {cfg.max_sleeve_correlation:.2f}."
                )
            if g7["tail_correlation"] > cfg.max_tail_correlation:
                soft_failures.append(
                    f"Gate 7 (orthogonality): downside tail correlation {g7['tail_correlation']:.3f} > {cfg.max_tail_correlation:.2f}."
                )
            if g7["delta_portfolio_sharpe"] <= cfg.min_delta_portfolio_sharpe:
                soft_failures.append(
                    f"Gate 7 (orthogonality): marginal portfolio Sharpe contribution is non-positive "
                    f"(delta_sharpe={g7['delta_portfolio_sharpe']:.4f} <= {cfg.min_delta_portfolio_sharpe:.4f})."
                )

        # Gate 8 checks
        if not g8["passed"]:
            if not g8["parameter_free"] and g8["min_neighbor_sharpe"] <= 0.0:
                hard_failures.append(
                    f"Gate 8 (parameter_stability): ±{int(round(cfg.param_perturbation_pct * 100))}% cliff collapse "
                    f"(min_neighbor_sharpe={g8['min_neighbor_sharpe']:.3f} <= 0.0)."
                )
            else:
                soft_failures.append(
                    f"Gate 8 (parameter_stability): stability ratio {g8['stability_ratio']:.3f} < {cfg.min_param_stability_ratio:.2f}."
                )

        # Gate 9: Verdict state machine & tamper-evident ledger seal
        if hard_failures:
            verdict_str = VERDICT_GRAVEYARD
        elif soft_failures:
            verdict_str = VERDICT_ITERATE
        else:
            verdict_str = VERDICT_PROMOTE_TO_PAPER

        ledger_index = len(self._entries)
        prev_hash = self._head_hash
        candidate_id = candidate.candidate_id or _deterministic_candidate_id(
            candidate.name, candidate.params, ledger_index
        )
        cumulative_trials_after = int(cfg.base_n_trials) + prior_ledger_trials + candidate_trials

        g9 = {
            "gate": "graveyard_ledger",
            "passed": True,
            "ledger_index": int(ledger_index),
            "prev_hash": prev_hash,
            "persisted_to_disk": self._ledger_path is not None,
            "ledger_path": str(self._ledger_path) if self._ledger_path is not None else None,
            "cumulative_trials_logged": int(cumulative_trials_after),
        }

        gate_statuses = {
            "lookahead_invariance": bool(g1["passed"]),
            "arrival_latency": bool(g2["passed"]),
            "cost_elasticity": bool(g3["passed"]),
            "cpcv_pbo": bool(g4["passed"]),
            "deflated_sharpe": bool(g5["passed"]),
            "regime_robustness": bool(g6["passed"]),
            "orthogonality": bool(g7["passed"]),
            "parameter_stability": bool(g8["passed"]),
            "graveyard_ledger": bool(g9["passed"]),
        }

        passed_all = bool(verdict_str == VERDICT_PROMOTE_TO_PAPER and all(gate_statuses.values()))
        failure_reasons = list(hard_failures) + list(soft_failures)

        next_action = (
            "Eligible for human review, docs/pending/<strategy>.md registration in HL_EDGE.md, "
            "and unfunded paper/shadow forward run. NEVER authorizes live capital."
            if verdict_str == VERDICT_PROMOTE_TO_PAPER
            else (
                "Permanently logged to Strategy Graveyard; do NOT retry or silently reset n_trials."
                if verdict_str == VERDICT_GRAVEYARD
                else "Keep in offline research sandbox; resolve all soft blockers before re-screening."
            )
        )

        trial_accounting = {
            "registry_trials_readonly": int(REGISTRY_TRIALS),
            "base_n_trials": int(cfg.base_n_trials),
            "prior_ledger_trials": int(prior_ledger_trials),
            "candidate_trials": int(candidate_trials),
            "effective_n_trials": int(effective_n_trials),
            "cumulative_trials_after": int(cumulative_trials_after),
        }

        governance = {
            "read_only_registry": True,
            "auto_registered": False,
            "live_capital_authorized": False,
            "holdout_opened": False,
            "next_human_action": next_action,
        }

        summary = {
            "n_obs": int(g5["n_obs"]),
            "gross_sharpe": g3["gross_sharpe"],
            "net_sharpe_1x": g3["net_sharpe_1x"],
            "net_sharpe_2x": g3["net_sharpe_2x"],
            "lag1_sharpe": g2["lag1_sharpe"],
            "alpha_half_life_bars": g2["alpha_half_life_bars"],
            "cost_breakeven_x": g3["cost_breakeven_x"],
            "profit_factor_1x": g3["profit_factor_1x"],
            "max_drawdown_1x": g3["max_drawdown_1x"],
            "pbo": g4["pbo"],
            "wf_oos_sharpe_mean": g4["wf_oos_sharpe_mean"],
            "psr": g5["psr"],
            "dsr": g5["dsr"],
            "sr_star": g5["sr_star"],
            "max_regime_pnl_share": g6["max_regime_pnl_share"],
            "max_week_pnl_share": g6["max_week_pnl_share"],
            "portfolio_correlation": g7["portfolio_correlation"],
            "tail_correlation": g7["tail_correlation"],
            "delta_portfolio_sharpe": g7["delta_portfolio_sharpe"],
            "param_stability_ratio": g8["stability_ratio"],
            "effective_n_trials": int(effective_n_trials),
        }

        gates_payload = {
            "lookahead_invariance": g1,
            "arrival_latency": g2,
            "cost_elasticity": g3,
            "cpcv_pbo": g4,
            "deflated_sharpe": g5,
            "regime_robustness": g6,
            "orthogonality": g7,
            "parameter_stability": g8,
            "graveyard_ledger": g9,
        }

        unsigned_record = to_json_safe(
            {
                "schema_version": SCHEMA_VERSION,
                "candidate_id": candidate_id,
                "strategy_name": candidate.name.strip(),
                "verdict": verdict_str,
                "passed_all_gates": passed_all,
                "hard_failures": hard_failures,
                "soft_failures": soft_failures,
                "failure_reasons": failure_reasons,
                "gate_statuses": gate_statuses,
                "summary": summary,
                "gates": gates_payload,
                "trial_accounting": trial_accounting,
                "governance": governance,
                "params": candidate.params,
                "is_tail_hedge": bool(candidate.is_tail_hedge),
                "ledger_index": int(ledger_index),
                "prev_hash": prev_hash,
            }
        )
        cert_hash = _compute_certificate_hash(unsigned_record)
        signed_record = dict(unsigned_record)
        signed_record["certificate_hash"] = cert_hash

        # Seal to disk (if configured) and advance in-memory ledger state
        if self._ledger_path is not None:
            _append_ledger_entry_durable(self._ledger_path, signed_record)
        self._entries.append(signed_record)
        self._head_hash = cert_hash
        self._cumulative_ledger_trials += candidate_trials

        return AlphaFactoryVerdict(
            schema_version=SCHEMA_VERSION,
            candidate_id=candidate_id,
            strategy_name=candidate.name.strip(),
            verdict=verdict_str,
            passed_all_gates=passed_all,
            hard_failures=tuple(hard_failures),
            soft_failures=tuple(soft_failures),
            failure_reasons=tuple(failure_reasons),
            gate_statuses=gate_statuses,
            summary=to_json_safe(summary),
            gates=to_json_safe(gates_payload),
            trial_accounting=to_json_safe(trial_accounting),
            governance=to_json_safe(governance),
            params=to_json_safe(candidate.params),
            is_tail_hedge=bool(candidate.is_tail_hedge),
            ledger_index=int(ledger_index),
            prev_hash=prev_hash,
            certificate_hash=cert_hash,
        )

    def batch_screen(
        self,
        candidates: Sequence[AlphaCandidate],
        market_df: pd.DataFrame,
        *,
        portfolio_returns: Optional[Any] = None,
    ) -> List[AlphaFactoryVerdict]:
        """Sequentially screen a batch of candidates with honest cumulative trial accounting."""
        verdicts: List[AlphaFactoryVerdict] = []
        for cand in candidates:
            verdicts.append(
                self.evaluate(cand, market_df, portfolio_returns=portfolio_returns)
            )
        return verdicts


# --------------------------------------------------------------------------- Top-Level Convenience API
def evaluate_alpha_candidate(
    candidate: AlphaCandidate,
    market_df: pd.DataFrame,
    *,
    portfolio_returns: Optional[Any] = None,
    peer_returns_matrix: Optional[Any] = None,
    config: Optional[AlphaFactoryConfig] = None,
    ledger_path: Optional[Union[str, Path]] = None,
) -> AlphaFactoryVerdict:
    """Evaluate a single `AlphaCandidate` through all 9 Alpha-Factory gates."""
    factory = AlphaFactory(config=config, ledger_path=ledger_path)
    return factory.evaluate(
        candidate,
        market_df,
        portfolio_returns=portfolio_returns,
        peer_returns_matrix=peer_returns_matrix,
    )


def batch_screen_candidates(
    candidates: Sequence[AlphaCandidate],
    market_df: pd.DataFrame,
    *,
    portfolio_returns: Optional[Any] = None,
    config: Optional[AlphaFactoryConfig] = None,
    ledger_path: Optional[Union[str, Path]] = None,
) -> Tuple[List[AlphaFactoryVerdict], Dict[str, Any]]:
    """Screen a batch of candidates with honest cumulative `n_trials` & return `(verdicts, summary)`."""
    factory = AlphaFactory(config=config, ledger_path=ledger_path)
    verdicts = factory.batch_screen(candidates, market_df, portfolio_returns=portfolio_returns)
    return verdicts, graveyard_registry_summary(factory)


def graveyard_registry_summary(
    source: Union[AlphaFactory, Sequence[Union[AlphaFactoryVerdict, Mapping[str, Any]]], str, Path],
) -> Dict[str, Any]:
    """Produce a JSON-safe audit summary of all promoted, iterate, and graveyard strategies."""
    if isinstance(source, AlphaFactory):
        records = source.entries
        base_trials = int(source.config.base_n_trials)
        ledger_path_str = str(source.ledger_path) if source.ledger_path is not None else None
    elif isinstance(source, (str, Path)):
        records = _load_ledger_entries_from_path(source)
        base_trials = int(records[0].get("trial_accounting", {}).get("base_n_trials", REGISTRY_TRIALS)) if records else int(REGISTRY_TRIALS)
        ledger_path_str = str(source)
    else:
        records = [
            item.to_dict() if isinstance(item, AlphaFactoryVerdict) else dict(item)
            for item in source
        ]
        base_trials = int(records[0].get("trial_accounting", {}).get("base_n_trials", REGISTRY_TRIALS)) if records else int(REGISTRY_TRIALS)
        ledger_path_str = None

    integrity = verify_graveyard_ledger(records)
    verdict_counts = {
        VERDICT_PROMOTE_TO_PAPER: 0,
        VERDICT_ITERATE: 0,
        VERDICT_GRAVEYARD: 0,
    }
    gate_failure_counts: Dict[str, int] = {
        "lookahead_invariance": 0,
        "arrival_latency": 0,
        "cost_elasticity": 0,
        "cpcv_pbo": 0,
        "deflated_sharpe": 0,
        "regime_robustness": 0,
        "orthogonality": 0,
        "parameter_stability": 0,
        "graveyard_ledger": 0,
    }

    promoted_names: List[str] = []
    iterate_names: List[str] = []
    graveyard_names: List[str] = []
    ledger_trials_burned = 0

    for rec in records:
        v = str(rec.get("verdict", VERDICT_GRAVEYARD))
        verdict_counts[v] = verdict_counts.get(v, 0) + 1
        sname = str(rec.get("strategy_name", "unnamed"))
        if v == VERDICT_PROMOTE_TO_PAPER:
            promoted_names.append(sname)
        elif v == VERDICT_ITERATE:
            iterate_names.append(sname)
        else:
            graveyard_names.append(sname)

        ledger_trials_burned += int(rec.get("trial_accounting", {}).get("candidate_trials", 1))
        for g_name, g_ok in rec.get("gate_statuses", {}).items():
            if not bool(g_ok):
                gate_failure_counts[g_name] = gate_failure_counts.get(g_name, 0) + 1

    n_total = len(records)
    promotion_rate = float(verdict_counts[VERDICT_PROMOTE_TO_PAPER] / n_total) if n_total > 0 else 0.0
    graveyard_rate = float(verdict_counts[VERDICT_GRAVEYARD] / n_total) if n_total > 0 else 0.0

    return to_json_safe(
        {
            "schema_version": SCHEMA_VERSION,
            "ledger_path": ledger_path_str,
            "ledger_integrity_valid": bool(integrity["valid"]),
            "head_hash": str(integrity["head_hash"]),
            "tampered_indices": list(integrity["tampered_indices"]),
            "total_screened": int(n_total),
            "verdict_counts": verdict_counts,
            "promotion_rate": _safe_float(promotion_rate),
            "graveyard_rate": _safe_float(graveyard_rate),
            "registry_trials_readonly": int(REGISTRY_TRIALS),
            "base_n_trials": int(base_trials),
            "ledger_trials_burned": int(ledger_trials_burned),
            "cumulative_trials_total": int(base_trials + ledger_trials_burned),
            "gate_failure_counts": gate_failure_counts,
            "promoted_strategies": promoted_names,
            "iterate_strategies": iterate_names,
            "graveyard_strategies": graveyard_names,
        }
    )


def render_verdict_markdown(verdict: Union[AlphaFactoryVerdict, Mapping[str, Any]]) -> str:
    """Render a deterministic human-readable Markdown certificate for an `AlphaFactoryVerdict`."""
    d = verdict.to_dict() if isinstance(verdict, AlphaFactoryVerdict) else dict(verdict)
    s = d.get("summary", {})
    ta = d.get("trial_accounting", {})
    gs = d.get("gate_statuses", {})
    lines = [
        f"# APEX Alpha-Factory Certificate: `{d.get('strategy_name', 'unnamed')}`",
        "",
        f"- **Verdict:** `{d.get('verdict')}`",
        f"- **Candidate ID:** `{d.get('candidate_id')}`",
        f"- **Certificate SHA-256:** `{d.get('certificate_hash')}`",
        f"- **Prev Ledger Hash:** `{d.get('prev_hash')}` (index `{d.get('ledger_index')}`)",
        f"- **Cumulative Trials (Honest):** `{ta.get('effective_n_trials')}` "
        f"(registry read-only `{ta.get('registry_trials_readonly')}`, prior ledger `{ta.get('prior_ledger_trials')}`, candidate `{ta.get('candidate_trials')}`)",
        "",
        "## 9-Gate Audit Summary",
        "",
        "| Gate | Status | Key Metric |",
        "|---|---|---|",
        f"| 1. Lookahead Invariance | {'PASS' if gs.get('lookahead_invariance') else 'FAIL'} | max_diff={d.get('gates', {}).get('lookahead_invariance', {}).get('max_abs_diff', 0.0):.6g} |",
        f"| 2. Arrival Latency | {'PASS' if gs.get('arrival_latency') else 'FAIL'} | lag1_SR={s.get('lag1_sharpe', 0.0):.2f}, half_life={s.get('alpha_half_life_bars', 0.0):.2f} bars |",
        f"| 3. Cost Elasticity | {'PASS' if gs.get('cost_elasticity') else 'FAIL'} | SR_1x={s.get('net_sharpe_1x', 0.0):.2f}, SR_2x={s.get('net_sharpe_2x', 0.0):.2f}, breakeven={s.get('cost_breakeven_x', 0.0):.2f}x |",
        f"| 4. Purged WF & CPCV/PBO | {'PASS' if gs.get('cpcv_pbo') else 'FAIL'} | PBO={s.get('pbo', 0.0):.3f}, WF_OOS_SR={s.get('wf_oos_sharpe_mean', 0.0):.2f} |",
        f"| 5. Deflated Sharpe (DSR) | {'PASS' if gs.get('deflated_sharpe') else 'FAIL'} | DSR={s.get('dsr', 0.0):.4f}, PSR={s.get('psr', 0.0):.4f}, SR*={s.get('sr_star', 0.0):.2f} |",
        f"| 6. Regime Robustness | {'PASS' if gs.get('regime_robustness') else 'FAIL'} | max_regime={s.get('max_regime_pnl_share', 0.0):.1%}, max_week={s.get('max_week_pnl_share', 0.0):.1%} |",
        f"| 7. Orthogonality | {'PASS' if gs.get('orthogonality') else 'FAIL'} | corr={s.get('portfolio_correlation', 0.0):.2f}, tail_corr={s.get('tail_correlation', 0.0):.2f}, dSR={s.get('delta_portfolio_sharpe', 0.0):+.3f} |",
        f"| 8. Parameter Stability | {'PASS' if gs.get('parameter_stability') else 'FAIL'} | stability_ratio={s.get('param_stability_ratio', 0.0):.2f} |",
        f"| 9. Graveyard Ledger | {'PASS' if gs.get('graveyard_ledger') else 'FAIL'} | SHA-256 chain sealed |",
        "",
        "## Failure Reasons",
        "",
    ]
    reasons = d.get("failure_reasons", [])
    if not reasons:
        lines.append("- None. All 9 research gates cleared (human review required before shadow registration; no live capital authorized).")
    else:
        for r in reasons:
            lines.append(f"- {r}")
    return "\n".join(lines) + "\n"


__all__ = [
    "ALL_REGIMES",
    "AlphaCandidate",
    "AlphaFactory",
    "AlphaFactoryConfig",
    "AlphaFactoryVerdict",
    "EULER_GAMMA",
    "FIRM_SR_SD",
    "GENESIS_HASH",
    "REGIME_CALM_BULL",
    "REGIME_CHOP_MEAN_REVERT",
    "REGIME_CRASH_STRESS",
    "REGIME_TREND_VOL",
    "REGISTRY_TRIALS",
    "SCHEMA_VERSION",
    "VERDICT_GRAVEYARD",
    "VERDICT_ITERATE",
    "VERDICT_PROMOTE_TO_PAPER",
    "batch_screen_candidates",
    "evaluate_alpha_candidate",
    "gate_arrival_latency",
    "gate_cost_elasticity",
    "gate_cpcv_pbo",
    "gate_deflated_sharpe",
    "gate_lookahead_invariance",
    "gate_orthogonality",
    "gate_parameter_stability",
    "gate_regime_robustness",
    "graveyard_registry_summary",
    "render_verdict_markdown",
    "to_json_safe",
    "verify_graveyard_ledger",
]
