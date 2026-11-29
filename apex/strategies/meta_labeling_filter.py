"""Institutional Meta-Labeling, Triple-Barrier Labeling & Purged Online Trade-Filter / Bet-Sizing Engine.

Implements Marcos Lopez de Prado's *Advances in Financial Machine Learning* (AFML Ch. 3, 7 & 10)
strictly offline and causally for APEX.

Pre-registration & full mathematical specification: `docs/pending/STRAT_META_LABELING_FILTER.md`.
Follows `docs/GROUND_TRUTH.md` (§0, §1.1, §2, §4, §5, §6): pure causal signal/labeling/ML functions
separated from I/O, zero network calls, zero file I/O, zero key/wallet/signing access, closed-bar
naive UTC causality, deterministic pure-NumPy solvers, and strictly RFC-8259 JSON-safe outputs.

Core Components
---------------
1. Dynamic Triple-Barrier Labeling (`compute_triple_barrier_labels`):
   - Volatility-scaled profit-take (`+pt_mult * sigma_t`), stop-loss (`-sl_mult * sigma_t`), and
     vertical time-expiration (`max_hold_bars`) barriers on signed directional primary signals.
   - Records exact `entry_idx`, `exit_idx`, `entry_bar`, `exit_bar` (resolution timestamp),
     `barrier_hit` (`PT` / `SL` / `TIME`), `gross_return`, `cost`, `net_return`, and binary
     meta-label `label = 1 if net_return > 0 else 0`.
2. Strict Barrier-Resolution Purging & Embargoing (`select_purged_training_events`):
   - At prediction bar `t`, training includes ONLY non-truncated historical events satisfying
     `exit_idx + embargo_bars <= t`. Open trades whose barrier resolves after `t` are strictly
     excluded, preventing the classic financial ML label-overlap lookahead leak.
3. Pure-NumPy Calibrated L2-Regularized Logistic Classifier (`fit_l2_logistic`,
   `predict_proba_l2_logistic`):
   - Deterministic L2-regularized Newton-Raphson / IRLS with Armijo backtracking line search.
   - Feature standardization & missing-value imputation are fit strictly on the training fold and
     folded algebraically into `(coef, intercept)` so regularization is scale-invariant while
     leaving the intercept unpenalized for honest probability calibration.
4. Smooth Bet-Sizing Function (`meta_probability_to_size`):
   - Maps calibrated out-of-sample `p_hat` into `[0.0, 1.0]` via a thresholded fractional-Kelly /
     power confidence ramp (`0.0` for `p_hat <= min_prob`, smooth ramp up to `1.0` at `max_prob`).
5. Causal Online Meta-Filter & Head-to-Head Evaluator (`apply_causal_meta_filter`):
   - Bar-by-bar purged+embargoed refitting, out-of-sample `p_hat`, Brier score, precision/recall,
     and apples-to-apples Primary Unfiltered vs Meta-Filtered Sharpe, Profit Factor, Max Drawdown,
     and Trade Count over a bar-by-bar mark-to-market triple-barrier execution book.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Dict, List, Literal, Mapping, Optional, Sequence, Tuple, Union

import numpy as np
import pandas as pd

# ------------------------------------------------------------------------------------------------ Constants
BARRIER_PT: str = "PT"
BARRIER_SL: str = "SL"
BARRIER_TIME: str = "TIME"
VALID_BARRIERS: Tuple[str, ...] = (BARRIER_PT, BARRIER_SL, BARRIER_TIME)

BP_DIVISOR: float = 10_000.0
DEFAULT_ROUNDTRIP_COST_BP: float = 12.0
PROFIT_FACTOR_CAP: float = 999.0

_STD_EPS: float = 1e-12
_HESSIAN_JITTER: float = 1e-9
_PROB_CLIP_EPS: float = 1e-7


# ------------------------------------------------------------------------------------------------ Dataclasses
@dataclass(frozen=True)
class TripleBarrierEvent:
    """Single primary-signal trade event labeled by dynamic volatility-scaled triple barriers."""

    entry_idx: int
    exit_idx: int
    entry_bar: Any
    exit_bar: Any
    side: int
    signal_strength: float
    entry_price: float
    exit_price: float
    sigma: float
    pt_threshold: Optional[float]
    sl_threshold: Optional[float]
    gross_return: float
    cost: float
    net_return: float
    label: int
    barrier_hit: str
    hold_bars: int
    truncated: bool = False

    def to_dict(self) -> Dict[str, Any]:
        """Return a strictly RFC-8259 JSON-safe dictionary representation."""
        return {
            "entry_idx": int(self.entry_idx),
            "exit_idx": int(self.exit_idx),
            "entry_bar": _json_bar_label(self.entry_bar),
            "exit_bar": _json_bar_label(self.exit_bar),
            "side": int(self.side),
            "signal_strength": _safe_float(self.signal_strength),
            "entry_price": _safe_float(self.entry_price),
            "exit_price": _safe_float(self.exit_price),
            "sigma": _safe_float(self.sigma),
            "pt_threshold": None if self.pt_threshold is None else _safe_float(self.pt_threshold),
            "sl_threshold": None if self.sl_threshold is None else _safe_float(self.sl_threshold),
            "gross_return": _safe_float(self.gross_return),
            "cost": _safe_float(self.cost),
            "net_return": _safe_float(self.net_return),
            "label": int(self.label),
            "barrier_hit": str(self.barrier_hit),
            "hold_bars": int(self.hold_bars),
            "truncated": bool(self.truncated),
        }


@dataclass(frozen=True)
class MetaFilterConfig:
    """Immutable configuration for causal triple-barrier meta-labeling and online bet sizing."""

    # Triple-barrier parameters
    pt_mult: float = 2.0
    sl_mult: float = 1.5
    max_hold_bars: int = 24
    roundtrip_cost_bp: float = DEFAULT_ROUNDTRIP_COST_BP
    signal_threshold: float = 0.0

    # Causal volatility parameters (used when `vol_series` is omitted)
    vol_window: int = 24
    vol_min_periods: int = 8
    min_vol: float = 1e-4

    # Purging, embargoing & L2 logistic meta-model parameters
    embargo_bars: int = 1
    min_train_events: int = 30
    train_window_events: Optional[int] = None
    refit_every_bars: int = 1
    l2_reg: float = 1.0
    max_iter: int = 30
    tol: float = 1e-8

    # Smooth bet-sizing parameters
    min_prob: float = 0.52
    max_prob: float = 0.80
    power: float = 1.0
    sizing_method: Literal["power", "smoothstep"] = "power"
    warmup_mode: Literal["abstain", "passthrough"] = "abstain"

    # Performance annualization (default 8760 = 24/7 hourly crypto bars)
    bars_per_year: float = 8760.0

    def __post_init__(self) -> None:
        if not (math.isfinite(self.pt_mult) and self.pt_mult >= 0.0):
            raise ValueError(f"pt_mult must be finite and >= 0.0, got {self.pt_mult!r}")
        if not (math.isfinite(self.sl_mult) and self.sl_mult >= 0.0):
            raise ValueError(f"sl_mult must be finite and >= 0.0, got {self.sl_mult!r}")
        if isinstance(self.max_hold_bars, bool) or int(self.max_hold_bars) < 1:
            raise ValueError(f"max_hold_bars must be an integer >= 1, got {self.max_hold_bars!r}")
        if not (math.isfinite(self.roundtrip_cost_bp) and self.roundtrip_cost_bp >= 0.0):
            raise ValueError(f"roundtrip_cost_bp must be finite and >= 0.0, got {self.roundtrip_cost_bp!r}")
        if not (math.isfinite(self.signal_threshold) and self.signal_threshold >= 0.0):
            raise ValueError(f"signal_threshold must be finite and >= 0.0, got {self.signal_threshold!r}")
        if isinstance(self.vol_window, bool) or int(self.vol_window) < 2:
            raise ValueError(f"vol_window must be an integer >= 2, got {self.vol_window!r}")
        if isinstance(self.vol_min_periods, bool) or not (2 <= int(self.vol_min_periods) <= int(self.vol_window)):
            raise ValueError(
                f"vol_min_periods must be in [2, vol_window], got {self.vol_min_periods!r} vs {self.vol_window!r}"
            )
        if not (math.isfinite(self.min_vol) and self.min_vol > 0.0):
            raise ValueError(f"min_vol must be finite and > 0.0, got {self.min_vol!r}")
        if isinstance(self.embargo_bars, bool) or int(self.embargo_bars) < 0:
            raise ValueError(f"embargo_bars must be an integer >= 0, got {self.embargo_bars!r}")
        if isinstance(self.min_train_events, bool) or int(self.min_train_events) < 4:
            raise ValueError(f"min_train_events must be an integer >= 4, got {self.min_train_events!r}")
        if self.train_window_events is not None:
            if isinstance(self.train_window_events, bool) or int(self.train_window_events) < int(self.min_train_events):
                raise ValueError(
                    f"train_window_events must be >= min_train_events ({self.min_train_events}), "
                    f"got {self.train_window_events!r}"
                )
        if isinstance(self.refit_every_bars, bool) or int(self.refit_every_bars) < 1:
            raise ValueError(f"refit_every_bars must be an integer >= 1, got {self.refit_every_bars!r}")
        if not (math.isfinite(self.l2_reg) and self.l2_reg >= 0.0):
            raise ValueError(f"l2_reg must be finite and >= 0.0, got {self.l2_reg!r}")
        if isinstance(self.max_iter, bool) or int(self.max_iter) < 1:
            raise ValueError(f"max_iter must be an integer >= 1, got {self.max_iter!r}")
        if not (math.isfinite(self.tol) and self.tol > 0.0):
            raise ValueError(f"tol must be finite and > 0.0, got {self.tol!r}")
        if not (
            math.isfinite(self.min_prob)
            and math.isfinite(self.max_prob)
            and 0.0 <= self.min_prob < self.max_prob <= 1.0
        ):
            raise ValueError(
                f"Require 0.0 <= min_prob < max_prob <= 1.0, got min_prob={self.min_prob!r}, max_prob={self.max_prob!r}"
            )
        if not (math.isfinite(self.power) and self.power > 0.0):
            raise ValueError(f"power must be finite and > 0.0, got {self.power!r}")
        if self.sizing_method not in ("power", "smoothstep"):
            raise ValueError(f"sizing_method must be 'power' or 'smoothstep', got {self.sizing_method!r}")
        if self.warmup_mode not in ("abstain", "passthrough"):
            raise ValueError(f"warmup_mode must be 'abstain' or 'passthrough', got {self.warmup_mode!r}")
        if not (math.isfinite(self.bars_per_year) and self.bars_per_year > 0.0):
            raise ValueError(f"bars_per_year must be finite and > 0.0, got {self.bars_per_year!r}")

    def to_dict(self) -> Dict[str, Any]:
        """Return a strictly JSON-safe dictionary of configuration values."""
        return {
            "pt_mult": float(self.pt_mult),
            "sl_mult": float(self.sl_mult),
            "max_hold_bars": int(self.max_hold_bars),
            "roundtrip_cost_bp": float(self.roundtrip_cost_bp),
            "signal_threshold": float(self.signal_threshold),
            "vol_window": int(self.vol_window),
            "vol_min_periods": int(self.vol_min_periods),
            "min_vol": float(self.min_vol),
            "embargo_bars": int(self.embargo_bars),
            "min_train_events": int(self.min_train_events),
            "train_window_events": None if self.train_window_events is None else int(self.train_window_events),
            "refit_every_bars": int(self.refit_every_bars),
            "l2_reg": float(self.l2_reg),
            "max_iter": int(self.max_iter),
            "tol": float(self.tol),
            "min_prob": float(self.min_prob),
            "max_prob": float(self.max_prob),
            "power": float(self.power),
            "sizing_method": str(self.sizing_method),
            "warmup_mode": str(self.warmup_mode),
            "bars_per_year": float(self.bars_per_year),
        }


@dataclass(frozen=True)
class _LogisticFitResult:
    """Internal fitted L2-logistic parameters in both raw and training-standardized coordinates."""

    coef: np.ndarray
    intercept: float
    std_coef: np.ndarray
    std_intercept: float
    mean: np.ndarray
    std: np.ndarray
    active_mask: np.ndarray
    n_iter: int
    converged: bool
    n_samples: int
    pos_rate: float


def _resolve_config(config: Optional[Union[MetaFilterConfig, Mapping[str, Any]]]) -> MetaFilterConfig:
    if config is None:
        return MetaFilterConfig()
    if isinstance(config, MetaFilterConfig):
        return config
    if isinstance(config, Mapping):
        return MetaFilterConfig(**dict(config))
    raise TypeError(f"config must be MetaFilterConfig, Mapping, or None, got {type(config).__name__}")


# ------------------------------------------------------------------------------------------------ Internal Helpers
def _assert_monotonic_index(idx: pd.Index, name: str) -> None:
    if len(idx) > 1 and not idx.is_monotonic_increasing:
        raise ValueError(f"{name} index must be monotonic increasing for strict causal evaluation")


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        f = float(val)
    except (TypeError, ValueError):
        return float(default)
    return f if math.isfinite(f) else float(default)


def _json_bar_label(label: Any) -> Union[str, int, float, None]:
    if label is None:
        return None
    if isinstance(label, pd.Timestamp):
        return None if pd.isna(label) else label.isoformat()
    if isinstance(label, np.datetime64):
        ts = pd.Timestamp(label)
        return None if pd.isna(ts) else ts.isoformat()
    if isinstance(label, (bool, np.bool_)):
        return bool(label)
    if isinstance(label, (int, np.integer)):
        return int(label)
    if isinstance(label, (float, np.floating)):
        f = float(label)
        return f if math.isfinite(f) else None
    return str(label)


def _sanitize_json(obj: Any) -> Any:
    """Recursively sanitize nested structures into strict RFC-8259 JSON-safe primitives."""
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, np.bool_):
        return bool(obj)
    if isinstance(obj, (int, np.integer)):
        return int(obj)
    if isinstance(obj, (float, np.floating)):
        f = float(obj)
        return f if math.isfinite(f) else None
    if isinstance(obj, (pd.Timestamp, np.datetime64)):
        return _json_bar_label(obj)
    if isinstance(obj, str):
        return obj
    if isinstance(obj, TripleBarrierEvent):
        return obj.to_dict()
    if isinstance(obj, MetaFilterConfig):
        return obj.to_dict()
    if isinstance(obj, np.ndarray):
        return [_sanitize_json(v) for v in obj.tolist()]
    if isinstance(obj, Mapping):
        return {str(k): _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(v) for v in obj]
    return str(obj)


def _sigmoid(logits: np.ndarray) -> np.ndarray:
    """Overflow-free elementwise logistic sigmoid."""
    z = np.asarray(logits, dtype=np.float64)
    pos = z >= 0.0
    out = np.empty_like(z, dtype=np.float64)
    # Positive branch: 1 / (1 + exp(-z)) avoids overflow for large z
    out[pos] = 1.0 / (1.0 + np.exp(-z[pos]))
    # Negative branch: exp(z) / (1 + exp(z)) avoids overflow for very negative z
    exp_neg = np.exp(z[~pos])
    out[~pos] = exp_neg / (1.0 + exp_neg)
    return out


def _softplus(logits: np.ndarray) -> np.ndarray:
    """Overflow-free elementwise softplus ln(1 + exp(z))."""
    z = np.asarray(logits, dtype=np.float64)
    return np.maximum(z, 0.0) + np.log1p(np.exp(-np.abs(z)))


# ------------------------------------------------------------------------------------------------ 1. Causal Volatility
def compute_causal_volatility(
    close_series: pd.Series,
    window: int = 24,
    min_periods: int = 8,
    min_vol: float = 1e-4,
) -> pd.Series:
    """Compute strictly causal trailing log-return standard deviation (bar t uses closes <= t).

    Returns `NaN` prior to `min_periods` finite returns and floors finite values at `min_vol`.
    """
    if not isinstance(close_series, pd.Series):
        raise TypeError(f"close_series must be a pandas Series, got {type(close_series).__name__}")
    _assert_monotonic_index(close_series.index, "close_series")
    if isinstance(window, bool) or int(window) < 2:
        raise ValueError(f"window must be an integer >= 2, got {window!r}")
    if isinstance(min_periods, bool) or not (2 <= int(min_periods) <= int(window)):
        raise ValueError(f"min_periods must be in [2, window], got {min_periods!r}")
    if not (math.isfinite(min_vol) and min_vol > 0.0):
        raise ValueError(f"min_vol must be finite and > 0.0, got {min_vol!r}")

    n = len(close_series)
    if n == 0:
        return pd.Series(dtype=np.float64, index=close_series.index, name="vol")

    prices = close_series.to_numpy(dtype=np.float64)
    log_rets = np.full(n, np.nan, dtype=np.float64)
    if n >= 2:
        prev = prices[:-1]
        curr = prices[1:]
        ok = np.isfinite(prev) & np.isfinite(curr) & (prev > 0.0) & (curr > 0.0)
        safe_ratio = np.where(ok, curr / np.where(ok, prev, 1.0), 1.0)
        log_rets[1:] = np.where(ok, np.log(safe_ratio), np.nan)

    vol = np.full(n, np.nan, dtype=np.float64)
    win = int(window)
    mp = int(min_periods)
    for t in range(1, n):
        start = max(1, t - win + 1)
        seg = log_rets[start : t + 1]
        finite_seg = seg[np.isfinite(seg)]
        if len(finite_seg) >= mp:
            sd = float(np.std(finite_seg, ddof=1))
            if math.isfinite(sd):
                vol[t] = max(sd, float(min_vol))
    return pd.Series(vol, index=close_series.index, name="vol", dtype=np.float64)


# ------------------------------------------------------------------------------------------------ 2. Triple-Barrier Labeling
def compute_triple_barrier_labels(
    close_series: pd.Series,
    primary_signals: pd.Series,
    vol_series: pd.Series,
    pt_mult: float = 2.0,
    sl_mult: float = 1.5,
    max_hold_bars: int = 24,
    roundtrip_cost_bp: float = DEFAULT_ROUNDTRIP_COST_BP,
    *,
    signal_threshold: float = 0.0,
    min_vol: float = 1e-6,
) -> List[TripleBarrierEvent]:
    """Scan dynamic volatility-scaled triple barriers (PT / SL / TIME) on primary directional signals.

    Parameters
    ----------
    close_series : pd.Series
        Monotonic time-indexed close prices (positive finite floats).
    primary_signals : pd.Series
        Signed primary strategy proposals aligned to `close_series.index` (`> 0` long, `< 0` short,
        `|s| <= signal_threshold` ignored).
    vol_series : pd.Series
        Strictly causal volatility scale `sigma_t` aligned to `close_series.index`.
    pt_mult : float
        Upper profit-take barrier multiplier (`+pt_mult * sigma_t`). Set `0.0` to disable PT.
    sl_mult : float
        Lower stop-loss barrier multiplier (`-sl_mult * sigma_t`). Set `0.0` to disable SL.
    max_hold_bars : int
        Vertical time-expiration horizon in bars (`>= 1`).
    roundtrip_cost_bp : float
        All-in roundtrip fee + slippage deduction in basis points (`cost = bp / 10_000`).
    signal_threshold : float
        Minimum absolute primary signal magnitude required to open an event.
    min_vol : float
        Positive lower floor applied to finite positive volatility values.

    Returns
    -------
    List[TripleBarrierEvent]
        Chronologically ordered events with exact `entry_idx`, `exit_idx`, `entry_bar`, `exit_bar`,
        `barrier_hit` (`PT` / `SL` / `TIME`), `net_return`, `label in {0, 1}`, and `truncated` flag.
    """
    if not isinstance(close_series, pd.Series):
        raise TypeError(f"close_series must be a pandas Series, got {type(close_series).__name__}")
    if not isinstance(primary_signals, pd.Series):
        raise TypeError(f"primary_signals must be a pandas Series, got {type(primary_signals).__name__}")
    if not isinstance(vol_series, pd.Series):
        raise TypeError(f"vol_series must be a pandas Series, got {type(vol_series).__name__}")

    _assert_monotonic_index(close_series.index, "close_series")
    if not close_series.index.equals(primary_signals.index):
        raise ValueError("primary_signals index must exactly match close_series index")
    if not close_series.index.equals(vol_series.index):
        raise ValueError("vol_series index must exactly match close_series index")

    if not (math.isfinite(pt_mult) and pt_mult >= 0.0):
        raise ValueError(f"pt_mult must be finite and >= 0.0, got {pt_mult!r}")
    if not (math.isfinite(sl_mult) and sl_mult >= 0.0):
        raise ValueError(f"sl_mult must be finite and >= 0.0, got {sl_mult!r}")
    if isinstance(max_hold_bars, bool) or int(max_hold_bars) < 1:
        raise ValueError(f"max_hold_bars must be an integer >= 1, got {max_hold_bars!r}")
    if not (math.isfinite(roundtrip_cost_bp) and roundtrip_cost_bp >= 0.0):
        raise ValueError(f"roundtrip_cost_bp must be finite and >= 0.0, got {roundtrip_cost_bp!r}")
    if not (math.isfinite(signal_threshold) and signal_threshold >= 0.0):
        raise ValueError(f"signal_threshold must be finite and >= 0.0, got {signal_threshold!r}")
    if not (math.isfinite(min_vol) and min_vol > 0.0):
        raise ValueError(f"min_vol must be finite and > 0.0, got {min_vol!r}")

    n = len(close_series)
    if n < 2:
        return []

    idx = close_series.index
    closes = close_series.to_numpy(dtype=np.float64)
    sigs = primary_signals.to_numpy(dtype=np.float64)
    vols = vol_series.to_numpy(dtype=np.float64)

    horizon = int(max_hold_bars)
    cost = float(roundtrip_cost_bp) / BP_DIVISOR
    pt_m = float(pt_mult)
    sl_m = float(sl_mult)
    sig_thr = float(signal_threshold)
    vol_floor = float(min_vol)

    events: List[TripleBarrierEvent] = []
    for i in range(n - 1):
        sig = sigs[i]
        if not math.isfinite(sig) or abs(sig) <= sig_thr:
            continue
        entry_px = closes[i]
        raw_vol = vols[i]
        if not (math.isfinite(entry_px) and entry_px > 0.0):
            continue
        if not (math.isfinite(raw_vol) and raw_vol > 0.0):
            continue

        side = 1 if sig > 0.0 else -1
        sigma = max(float(raw_vol), vol_floor)
        pt_thr: Optional[float] = (pt_m * sigma) if pt_m > 0.0 else None
        sl_thr: Optional[float] = (-sl_m * sigma) if sl_m > 0.0 else None

        max_k = min(i + horizon, n - 1)
        hit_type: Optional[str] = None
        exit_idx: int = -1
        exit_px: float = math.nan
        gross_ret: float = math.nan
        last_valid_k: int = -1
        last_valid_px: float = math.nan
        last_valid_ret: float = math.nan

        for k in range(i + 1, max_k + 1):
            px_k = closes[k]
            if not (math.isfinite(px_k) and px_k > 0.0):
                continue
            r_k = float(side) * (px_k / entry_px - 1.0)
            last_valid_k = k
            last_valid_px = px_k
            last_valid_ret = r_k

            if pt_thr is not None and r_k >= pt_thr:
                hit_type = BARRIER_PT
                exit_idx = k
                exit_px = px_k
                gross_ret = r_k
                break
            if sl_thr is not None and r_k <= sl_thr:
                hit_type = BARRIER_SL
                exit_idx = k
                exit_px = px_k
                gross_ret = r_k
                break

        if hit_type is None:
            if last_valid_k < 0:
                continue
            hit_type = BARRIER_TIME
            exit_idx = last_valid_k
            exit_px = last_valid_px
            gross_ret = last_valid_ret
            truncated = (i + horizon > n - 1) or (last_valid_k < i + horizon)
        else:
            truncated = False

        net_ret = gross_ret - cost
        label = 1 if net_ret > 0.0 else 0

        events.append(
            TripleBarrierEvent(
                entry_idx=i,
                exit_idx=exit_idx,
                entry_bar=idx[i],
                exit_bar=idx[exit_idx],
                side=side,
                signal_strength=abs(float(sig)),
                entry_price=float(entry_px),
                exit_price=float(exit_px),
                sigma=sigma,
                pt_threshold=pt_thr,
                sl_threshold=sl_thr,
                gross_return=float(gross_ret),
                cost=cost,
                net_return=float(net_ret),
                label=label,
                barrier_hit=hit_type,
                hold_bars=int(exit_idx - i),
                truncated=bool(truncated),
            )
        )

    return events


# ------------------------------------------------------------------------------------------------ 3. Purging & Embargoing
def select_purged_training_events(
    events: Sequence[TripleBarrierEvent],
    current_idx: int,
    embargo_bars: int = 1,
    max_events: Optional[int] = None,
) -> List[TripleBarrierEvent]:
    """Enforce the strict barrier-resolution purging & embargoing law at prediction bar `current_idx`.

    An event is eligible for training at `current_idx` IF AND ONLY IF:
      1. It resolved legitimately (`not ev.truncated`), AND
      2. Its barrier resolution plus embargo cleared on or before `current_idx`:
         `ev.exit_idx + embargo_bars <= current_idx`.

    When `max_events` is provided, retains the `max_events` most recently resolved eligible events
    (by `(exit_idx, entry_idx)`) and returns them sorted deterministically by `(entry_idx, exit_idx)`.
    """
    if isinstance(current_idx, bool) or int(current_idx) < 0:
        raise ValueError(f"current_idx must be an integer >= 0, got {current_idx!r}")
    if isinstance(embargo_bars, bool) or int(embargo_bars) < 0:
        raise ValueError(f"embargo_bars must be an integer >= 0, got {embargo_bars!r}")
    if max_events is not None and (isinstance(max_events, bool) or int(max_events) < 1):
        raise ValueError(f"max_events must be None or an integer >= 1, got {max_events!r}")

    cur = int(current_idx)
    emb = int(embargo_bars)
    eligible = [ev for ev in events if (not ev.truncated) and (ev.exit_idx + emb <= cur)]
    if max_events is not None and len(eligible) > int(max_events):
        eligible.sort(key=lambda ev: (ev.exit_idx, ev.entry_idx))
        eligible = eligible[-int(max_events) :]
    eligible.sort(key=lambda ev: (ev.entry_idx, ev.exit_idx))
    return eligible


# ------------------------------------------------------------------------------------------------ 4. Pure-NumPy L2 Logistic
def _as_2d_float_array(X: Any) -> np.ndarray:
    arr = np.asarray(X, dtype=np.float64)
    if arr.ndim == 1:
        arr = arr.reshape(-1, 1)
    elif arr.ndim != 2:
        raise ValueError(f"X must be 1D or 2D, got {arr.ndim}D array")
    return arr


def _fit_l2_logistic_internal(
    X: Any,
    y: Any,
    l2_reg: float = 1.0,
    max_iter: int = 30,
    tol: float = 1e-8,
    sample_weight: Optional[Any] = None,
) -> _LogisticFitResult:
    """Deterministic L2-regularized Newton-Raphson / IRLS logistic regression in pure NumPy.

    Feature standardization and missing-value imputation are fit strictly on the training fold `X`
    (zero leakage), regularization penalizes standardized feature slopes only (preserving intercept
    base-rate calibration), and parameters are algebraically back-transformed to raw coordinates.
    """
    if not (math.isfinite(l2_reg) and l2_reg >= 0.0):
        raise ValueError(f"l2_reg must be finite and >= 0.0, got {l2_reg!r}")
    if isinstance(max_iter, bool) or int(max_iter) < 1:
        raise ValueError(f"max_iter must be an integer >= 1, got {max_iter!r}")
    if not (math.isfinite(tol) and tol > 0.0):
        raise ValueError(f"tol must be finite and > 0.0, got {tol!r}")

    X_arr = _as_2d_float_array(X)
    y_arr = np.asarray(y, dtype=np.float64).reshape(-1)
    n_samples, n_features = X_arr.shape
    if n_samples == 0:
        raise ValueError("X must contain at least one training sample")
    if n_features == 0:
        raise ValueError("X must contain at least one feature column")
    if len(y_arr) != n_samples:
        raise ValueError(f"Length mismatch: X has {n_samples} rows but y has {len(y_arr)} entries")
    if not np.all(np.isfinite(y_arr)) or not np.all((y_arr == 0.0) | (y_arr == 1.0)):
        raise ValueError("y must contain binary finite labels strictly in {0, 1}")

    if sample_weight is None:
        w = np.ones(n_samples, dtype=np.float64)
    else:
        w = np.asarray(sample_weight, dtype=np.float64).reshape(-1)
        if len(w) != n_samples:
            raise ValueError(f"sample_weight length {len(w)} != n_samples {n_samples}")
        if not np.all(np.isfinite(w)) or np.any(w < 0.0) or float(np.sum(w)) <= 0.0:
            raise ValueError("sample_weight must be finite, non-negative, and have strictly positive sum")

    # Strictly training-fold imputation & standardization
    mu = np.zeros(n_features, dtype=np.float64)
    sd = np.ones(n_features, dtype=np.float64)
    active = np.zeros(n_features, dtype=bool)
    X_std = np.zeros((n_samples, n_features), dtype=np.float64)

    for j in range(n_features):
        col = X_arr[:, j]
        fin = np.isfinite(col)
        if not np.any(fin):
            mu[j] = 0.0
            sd[j] = 1.0
            active[j] = False
            continue
        col_mean = float(np.mean(col[fin]))
        mu[j] = col_mean
        imp = np.where(fin, col, col_mean)
        col_std = float(np.std(imp, ddof=0))
        if math.isfinite(col_std) and col_std > _STD_EPS:
            sd[j] = col_std
            active[j] = True
            X_std[:, j] = (imp - col_mean) / col_std
        else:
            sd[j] = 1.0
            active[j] = False

    w_sum = float(np.sum(w))
    w_pos = float(np.dot(w, y_arr))
    pos_rate = w_pos / w_sum

    # Degenerate single-class training fold: zero slopes + finite Jeffreys Beta(0.5, 0.5) intercept
    if w_pos <= 0.0 or w_pos >= w_sum:
        p_cal = (w_pos + 0.5) / (w_sum + 1.0)
        b_std = float(math.log(p_cal / (1.0 - p_cal)))
        zero_vec = np.zeros(n_features, dtype=np.float64)
        return _LogisticFitResult(
            coef=zero_vec.copy(),
            intercept=b_std,
            std_coef=zero_vec.copy(),
            std_intercept=b_std,
            mean=mu,
            std=sd,
            active_mask=active,
            n_iter=0,
            converged=True,
            n_samples=n_samples,
            pos_rate=pos_rate,
        )

    # Augmented design matrix Z = [1, X_std] (intercept unpenalized, slopes L2-penalized)
    Z = np.empty((n_samples, n_features + 1), dtype=np.float64)
    Z[:, 0] = 1.0
    Z[:, 1:] = X_std

    reg_vec = np.empty(n_features + 1, dtype=np.float64)
    reg_vec[0] = 0.0
    reg_vec[1:] = float(l2_reg)

    theta = np.zeros(n_features + 1, dtype=np.float64)
    p0 = min(1.0 - 1e-4, max(1e-4, pos_rate))
    theta[0] = math.log(p0 / (1.0 - p0))

    def _objective(th: np.ndarray) -> float:
        eta_val = Z @ th
        loss = float(np.dot(w, _softplus(eta_val) - y_arr * eta_val))
        pen = 0.5 * float(np.dot(reg_vec, th * th))
        return loss + pen

    converged = False
    iters_run = 0
    obj_curr = _objective(theta)
    max_it = int(max_iter)
    tol_f = float(tol)

    for it in range(1, max_it + 1):
        iters_run = it
        eta = Z @ theta
        probs = _sigmoid(eta)
        grad = Z.T @ (w * (probs - y_arr)) + reg_vec * theta
        # Force inactive (constant) columns to exact zero gradient & step
        grad[1:][~active] = 0.0

        irls_w = w * np.maximum(probs * (1.0 - probs), 1e-12)
        H = (Z.T * irls_w) @ Z
        H[np.diag_indices(n_features + 1)] += reg_vec + _HESSIAN_JITTER

        try:
            step = np.linalg.solve(H, -grad)
        except np.linalg.LinAlgError:
            step, _, _, _ = np.linalg.lstsq(H, -grad, rcond=None)
        step[1:][~active] = 0.0

        directional_deriv = float(np.dot(grad, step))
        if directional_deriv >= 0.0:
            # Numerical safeguard: fall back to steepest descent if Hessian rounding lost descent
            step = -grad
            directional_deriv = -float(np.dot(grad, grad))
            if directional_deriv == 0.0:
                converged = True
                break

        # Armijo backtracking line search guarantees monotonic decrease & global convergence
        alpha = 1.0
        accepted = False
        for _ in range(25):
            cand = theta + alpha * step
            cand_obj = _objective(cand)
            if math.isfinite(cand_obj) and cand_obj <= obj_curr + 1e-4 * alpha * directional_deriv:
                theta = cand
                obj_curr = cand_obj
                accepted = True
                break
            alpha *= 0.5

        if not accepted:
            break

        step_norm = float(np.max(np.abs(alpha * step)))
        grad_norm = float(np.max(np.abs(grad)))
        if step_norm < tol_f and grad_norm < 10.0 * tol_f:
            converged = True
            break

    std_intercept = float(theta[0])
    std_coef = np.where(active, theta[1:], 0.0)

    raw_coef = np.where(active, std_coef / sd, 0.0)
    raw_intercept = float(std_intercept - float(np.dot(mu, raw_coef)))

    return _LogisticFitResult(
        coef=raw_coef.astype(np.float64, copy=False),
        intercept=raw_intercept,
        std_coef=std_coef.astype(np.float64, copy=False),
        std_intercept=std_intercept,
        mean=mu,
        std=sd,
        active_mask=active,
        n_iter=iters_run,
        converged=converged,
        n_samples=n_samples,
        pos_rate=pos_rate,
    )


def fit_l2_logistic(
    X: Any,
    y: Any,
    l2_reg: float = 1.0,
    max_iter: int = 30,
    *,
    tol: float = 1e-8,
    sample_weight: Optional[Any] = None,
) -> Tuple[np.ndarray, float]:
    """Fit pure-NumPy deterministic L2-regularized logistic regression with training-fold standardization.

    Returns `(coef, intercept)` expressed in raw input feature coordinates so callers can pass
    them directly to `predict_proba_l2_logistic(X_new, coef, intercept)` while preserving exact
    scale-invariant L2 regularization fit strictly on the training fold `X`.
    """
    fit = _fit_l2_logistic_internal(
        X=X,
        y=y,
        l2_reg=l2_reg,
        max_iter=max_iter,
        tol=tol,
        sample_weight=sample_weight,
    )
    return fit.coef, fit.intercept


def predict_proba_l2_logistic(
    X: Any,
    coef: Any,
    intercept: float,
    *,
    feature_means: Optional[Any] = None,
) -> np.ndarray:
    """Predict calibrated binary probabilities `P(y = 1 | X)` from `(coef, intercept)`.

    Accepts 2D `(n_samples, n_features)` array/DataFrame or 1D `(n_features,)` single-sample vector
    (or 1D `(n_samples,)` when `len(coef) == 1`). Non-finite entries in `X` are replaced with
    `feature_means` if supplied else `0.0`.
    """
    coef_arr = np.asarray(coef, dtype=np.float64).reshape(-1)
    n_features = len(coef_arr)
    if n_features == 0:
        raise ValueError("coef must be non-empty")
    if not np.all(np.isfinite(coef_arr)):
        raise ValueError("coef must contain only finite values")
    b = float(intercept)
    if not math.isfinite(b):
        raise ValueError(f"intercept must be finite, got {intercept!r}")

    X_raw = np.asarray(X, dtype=np.float64)
    if X_raw.ndim == 1:
        if len(X_raw) == n_features:
            X_2d = X_raw.reshape(1, n_features)
        elif n_features == 1:
            X_2d = X_raw.reshape(-1, 1)
        else:
            raise ValueError(f"1D input length {len(X_raw)} does not match n_features={n_features}")
    elif X_raw.ndim == 2:
        if X_raw.shape[1] != n_features:
            raise ValueError(f"X has {X_raw.shape[1]} columns, expected {n_features}")
        X_2d = X_raw
    else:
        raise ValueError(f"X must be 1D or 2D, got {X_raw.ndim}D")

    if X_2d.shape[0] == 0:
        return np.empty(0, dtype=np.float64)

    if not np.all(np.isfinite(X_2d)):
        if feature_means is not None:
            fill = np.asarray(feature_means, dtype=np.float64).reshape(1, n_features)
            fill = np.where(np.isfinite(fill), fill, 0.0)
        else:
            fill = np.zeros((1, n_features), dtype=np.float64)
        X_clean = np.where(np.isfinite(X_2d), X_2d, fill)
    else:
        X_clean = X_2d

    logits = X_clean @ coef_arr + b
    return _sigmoid(logits)


def _predict_proba_from_fit(X_row: np.ndarray, fit: _LogisticFitResult) -> float:
    """Predict scalar probability using training-fold standardized coordinates directly.

    Algebraically identical to `predict_proba_l2_logistic(X_row, fit.coef, fit.intercept)` while
    avoiding floating-point cancellation on features with very large mean offsets and safely
    imputing missing entries with strictly training-fold column means (`fit.mean`).
    """
    x = np.asarray(X_row, dtype=np.float64).reshape(-1)
    imp = np.where(np.isfinite(x), x, fit.mean)
    z_vec = np.where(fit.active_mask, (imp - fit.mean) / fit.std, 0.0)
    logit = float(np.dot(z_vec, fit.std_coef) + fit.std_intercept)
    return float(_sigmoid(np.array([logit], dtype=np.float64))[0])


# ------------------------------------------------------------------------------------------------ 5. Smooth Bet Sizing
def meta_probability_to_size(
    p_hat: Union[float, int, np.floating, np.ndarray, pd.Series, Sequence[float]],
    min_prob: float = 0.52,
    max_prob: float = 0.80,
    power: float = 1.0,
    *,
    method: Literal["power", "smoothstep"] = "power",
) -> Union[float, np.ndarray, pd.Series]:
    """Map calibrated meta-probability `p_hat` into a smooth bet-sizing scalar in `[0.0, 1.0]`.

    - `p_hat <= min_prob` (or non-finite): `0.0` (refuse negative-EV / low-confidence signal).
    - `p_hat >= max_prob`: `1.0` (full conviction cap).
    - `min_prob < p_hat < max_prob`: smooth ramp `((p_hat - min_prob) / (max_prob - min_prob)) ** power`
      (linear fractional-Kelly ramp when `power == 1.0`; optional C^1 cubic smoothstep).
    """
    if not (math.isfinite(min_prob) and math.isfinite(max_prob) and 0.0 <= min_prob < max_prob <= 1.0):
        raise ValueError(f"Require 0.0 <= min_prob < max_prob <= 1.0, got min_prob={min_prob!r}, max_prob={max_prob!r}")
    if not (math.isfinite(power) and power > 0.0):
        raise ValueError(f"power must be finite and > 0.0, got {power!r}")
    if method not in ("power", "smoothstep"):
        raise ValueError(f"method must be 'power' or 'smoothstep', got {method!r}")

    span = float(max_prob - min_prob)
    pwr = float(power)
    p_lo = float(min_prob)

    def _transform(arr: np.ndarray) -> np.ndarray:
        vals = np.asarray(arr, dtype=np.float64)
        fin = np.isfinite(vals)
        safe = np.where(fin, vals, 0.0)
        u = np.clip((safe - p_lo) / span, 0.0, 1.0)
        if method == "smoothstep":
            u = u * u * (3.0 - 2.0 * u)
        sized = np.where(u > 0.0, np.power(u, pwr), 0.0)
        return np.where(fin, np.clip(sized, 0.0, 1.0), 0.0)

    if isinstance(p_hat, (int, float, np.integer, np.floating)) and not isinstance(p_hat, bool):
        return float(_transform(np.array([float(p_hat)], dtype=np.float64))[0])
    if isinstance(p_hat, pd.Series):
        return pd.Series(_transform(p_hat.to_numpy(dtype=np.float64)), index=p_hat.index, name="meta_size", dtype=np.float64)
    return _transform(np.asarray(p_hat, dtype=np.float64))


# ------------------------------------------------------------------------------------------------ 6. Book Simulator & Metrics
def _simulate_triple_barrier_book(
    closes: np.ndarray,
    signed_signals: np.ndarray,
    vols: np.ndarray,
    *,
    pt_mult: float,
    sl_mult: float,
    max_hold_bars: int,
    roundtrip_cost_bp: float,
    signal_threshold: float,
    min_vol: float,
    bars_per_year: float,
    start_idx: int = 0,
) -> Dict[str, Any]:
    """Strictly causal bar-by-bar mark-to-market triple-barrier trade execution simulator.

    Positions are opened at bar `t` close when flat and `abs(signed_signals[t]) > signal_threshold`,
    begin accruing MTM return on bar `t + 1` (paying `0.5 * cost` on entry activation and `0.5 * cost`
    on exit), and exit at the exact first-passage `PT`, `SL`, or `TIME` barrier.
    """
    n = len(closes)
    pos_series = np.zeros(n, dtype=np.float64)
    bar_ret = np.zeros(n, dtype=np.float64)
    equity = np.ones(n, dtype=np.float64)

    cost_rt = float(roundtrip_cost_bp) / BP_DIVISOR
    half_cost = 0.5 * cost_rt

    # Active trade state (single non-overlapping sequential position book)
    in_trade = False
    t_entry = -1
    side = 0
    size = 0.0
    entry_px = 0.0
    last_valid_px = 0.0
    pt_thr: Optional[float] = None
    sl_thr: Optional[float] = None

    trade_net_pnls: List[float] = []
    trade_unit_net_rets: List[float] = []
    trade_sizes: List[float] = []

    for t in range(start_idx, n):
        px = closes[t]
        px_ok = math.isfinite(px) and px > 0.0

        # Step 1: Realize MTM return and check barrier exits for an already-open trade (entered <= t - 1)
        if in_trade:
            pos_series[t] = float(side) * size
            r_step = 0.0
            if t == t_entry + 1:
                r_step -= half_cost * size
            if px_ok:
                r_step += float(side) * size * ((px - last_valid_px) / entry_px)
                last_valid_px = px
                gross_since_entry = float(side) * (px / entry_px - 1.0)
                hit_pt = (pt_thr is not None) and (gross_since_entry >= pt_thr)
                hit_sl = (sl_thr is not None) and (gross_since_entry <= sl_thr)
                hit_time = (t - t_entry) >= max_hold_bars
                hit_end = (t == n - 1)
                if hit_pt or hit_sl or hit_time or hit_end:
                    r_step -= half_cost * size
                    unit_net = gross_since_entry - cost_rt
                    trade_net_pnls.append(float(size * unit_net))
                    trade_unit_net_rets.append(float(unit_net))
                    trade_sizes.append(float(size))
                    in_trade = False
            elif t == n - 1:
                # Close out at last valid mark on terminal bar if terminal bar close is invalid
                r_step -= half_cost * size
                gross_since_entry = float(side) * (last_valid_px / entry_px - 1.0)
                unit_net = gross_since_entry - cost_rt
                trade_net_pnls.append(float(size * unit_net))
                trade_unit_net_rets.append(float(unit_net))
                trade_sizes.append(float(size))
                in_trade = False

            bar_ret[t] = r_step

        # Update compounded equity strictly causally
        if t > start_idx:
            equity[t] = max(1e-12, equity[t - 1] * (1.0 + bar_ret[t]))
        else:
            equity[t] = max(1e-12, 1.0 + bar_ret[t])

        # Step 2: If flat (and not on final bar with no future bar to hold), check new entry at bar `t` close
        if (not in_trade) and (t < n - 1) and px_ok:
            sig = signed_signals[t]
            raw_v = vols[t]
            if math.isfinite(sig) and abs(sig) > signal_threshold and math.isfinite(raw_v) and raw_v > 0.0:
                sigma = max(float(raw_v), min_vol)
                in_trade = True
                t_entry = t
                side = 1 if sig > 0.0 else -1
                size = abs(float(sig))
                entry_px = float(px)
                last_valid_px = float(px)
                pt_thr = (pt_mult * sigma) if pt_mult > 0.0 else None
                sl_thr = (-sl_mult * sigma) if sl_mult > 0.0 else None

    # Compute strictly finite JSON-safe summary statistics over [start_idx .. n - 1]
    eval_rets = bar_ret[start_idx:]
    eval_eq = equity[start_idx:]
    eval_pos = pos_series[start_idx:]
    n_eval = len(eval_rets)

    if n_eval >= 2:
        mean_r = float(np.mean(eval_rets))
        std_r = float(np.std(eval_rets, ddof=1))
        sharpe = float((mean_r / std_r) * math.sqrt(bars_per_year)) if std_r > 1e-12 else 0.0
    else:
        sharpe = 0.0

    if n_eval >= 1:
        peaks = np.maximum.accumulate(eval_eq)
        dd = np.maximum(0.0, 1.0 - eval_eq / np.maximum(peaks, 1e-12))
        max_dd = float(np.max(dd))
        total_ret = float(eval_eq[-1] - 1.0)
        avg_exposure = float(np.mean(np.abs(eval_pos)))
    else:
        max_dd = 0.0
        total_ret = 0.0
        avg_exposure = 0.0

    n_trades = len(trade_net_pnls)
    if n_trades > 0:
        pnl_arr = np.asarray(trade_net_pnls, dtype=np.float64)
        gross_wins = float(np.sum(pnl_arr[pnl_arr > 0.0]))
        gross_losses = float(np.abs(np.sum(pnl_arr[pnl_arr < 0.0])))
        if gross_losses > 1e-12:
            profit_factor = min(PROFIT_FACTOR_CAP, gross_wins / gross_losses)
        elif gross_wins > 1e-12:
            profit_factor = PROFIT_FACTOR_CAP
        else:
            profit_factor = 0.0
        win_rate = float(np.mean(pnl_arr > 0.0))
        avg_trade_net_ret = float(np.mean(pnl_arr))
        avg_trade_size = float(np.mean(trade_sizes))
    else:
        profit_factor = 0.0
        win_rate = 0.0
        avg_trade_net_ret = 0.0
        avg_trade_size = 0.0

    metrics = {
        "sharpe": _safe_float(sharpe),
        "profit_factor": _safe_float(profit_factor),
        "max_drawdown": _safe_float(max_dd),
        "trade_count": int(n_trades),
        "win_rate": _safe_float(win_rate),
        "total_return": _safe_float(total_ret),
        "avg_trade_net_return": _safe_float(avg_trade_net_ret),
        "avg_trade_size": _safe_float(avg_trade_size),
        "avg_exposure": _safe_float(avg_exposure),
    }

    return {
        "metrics": metrics,
        "position": pos_series,
        "bar_return": bar_ret,
        "equity": equity,
        "trade_net_pnls": trade_net_pnls,
    }


def _compute_classification_metrics(
    events: Sequence[TripleBarrierEvent],
    p_hat_arr: np.ndarray,
    meta_size_arr: np.ndarray,
    min_prob: float,
) -> Dict[str, Any]:
    """Compute strictly out-of-sample probability calibration & classification metrics."""
    oos_probs: List[float] = []
    oos_labels: List[int] = []
    oos_accepted: List[bool] = []
    barrier_counts = {BARRIER_PT: 0, BARRIER_SL: 0, BARRIER_TIME: 0}

    for ev in events:
        if ev.truncated:
            continue
        p = p_hat_arr[ev.entry_idx]
        if not math.isfinite(p):
            continue
        oos_probs.append(float(p))
        oos_labels.append(int(ev.label))
        oos_accepted.append(bool(meta_size_arr[ev.entry_idx] > 0.0))
        if ev.barrier_hit in barrier_counts:
            barrier_counts[ev.barrier_hit] += 1

    n_oos = len(oos_labels)
    if n_oos == 0:
        return {
            "n_oos_events": 0,
            "base_rate": 0.0,
            "mean_p_hat": 0.0,
            "brier_score": 0.0,
            "brier_climatology": 0.0,
            "brier_skill_score": 0.0,
            "log_loss": 0.0,
            "threshold": float(min_prob),
            "precision": 0.0,
            "recall": 0.0,
            "f1": 0.0,
            "accuracy": 0.0,
            "pass_rate": 0.0,
            "tp": 0,
            "fp": 0,
            "tn": 0,
            "fn": 0,
            "barrier_counts": barrier_counts,
        }

    p_vec = np.asarray(oos_probs, dtype=np.float64)
    y_vec = np.asarray(oos_labels, dtype=np.float64)
    pred_pos = p_vec >= float(min_prob)
    true_pos = y_vec == 1.0

    tp = int(np.sum(pred_pos & true_pos))
    fp = int(np.sum(pred_pos & (~true_pos)))
    tn = int(np.sum((~pred_pos) & (~true_pos)))
    fn = int(np.sum((~pred_pos) & true_pos))

    base_rate = float(np.mean(y_vec))
    mean_p = float(np.mean(p_vec))
    brier = float(np.mean((p_vec - y_vec) ** 2))
    clim = float(base_rate * (1.0 - base_rate))
    bss = float(1.0 - (brier / clim)) if clim > 1e-12 else 0.0

    p_clip = np.clip(p_vec, _PROB_CLIP_EPS, 1.0 - _PROB_CLIP_EPS)
    log_loss = float(-np.mean(y_vec * np.log(p_clip) + (1.0 - y_vec) * np.log(1.0 - p_clip)))

    precision = float(tp / (tp + fp)) if (tp + fp) > 0 else 0.0
    recall = float(tp / (tp + fn)) if (tp + fn) > 0 else 0.0
    f1 = float(2.0 * precision * recall / (precision + recall)) if (precision + recall) > 0.0 else 0.0
    accuracy = float((tp + tn) / n_oos)
    pass_rate = float(np.mean(oos_accepted))

    return {
        "n_oos_events": int(n_oos),
        "base_rate": _safe_float(base_rate),
        "mean_p_hat": _safe_float(mean_p),
        "brier_score": _safe_float(brier),
        "brier_climatology": _safe_float(clim),
        "brier_skill_score": _safe_float(bss),
        "log_loss": _safe_float(log_loss),
        "threshold": float(min_prob),
        "precision": _safe_float(precision),
        "recall": _safe_float(recall),
        "f1": _safe_float(f1),
        "accuracy": _safe_float(accuracy),
        "pass_rate": _safe_float(pass_rate),
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "barrier_counts": barrier_counts,
    }


# ------------------------------------------------------------------------------------------------ 7. Main Causal Meta-Filter
def apply_causal_meta_filter(
    close_series: pd.Series,
    primary_signals: pd.Series,
    features_df: pd.DataFrame,
    config: Optional[Union[MetaFilterConfig, Mapping[str, Any]]] = None,
    *,
    vol_series: Optional[pd.Series] = None,
) -> Dict[str, Any]:
    """Run strictly causal bar-by-bar purged+embargoed online meta-labeling and bet sizing.

    At every bar `t`, the L2-regularized logistic meta-classifier is trained EXCLUSIVELY on
    non-truncated historical triple-barrier events whose resolution plus embargo cleared by `t`:
        `ev.exit_idx + config.embargo_bars <= t`.

    Any historical trade that opened before `t` but has not yet hit its PT/SL/TIME barrier by `t`
    is strictly excluded from the training fold, guaranteeing zero label-overlap lookahead.
    """
    if not isinstance(close_series, pd.Series):
        raise TypeError(f"close_series must be a pandas Series, got {type(close_series).__name__}")
    if not isinstance(primary_signals, pd.Series):
        raise TypeError(f"primary_signals must be a pandas Series, got {type(primary_signals).__name__}")
    if not isinstance(features_df, pd.DataFrame):
        raise TypeError(f"features_df must be a pandas DataFrame, got {type(features_df).__name__}")

    cfg = _resolve_config(config)
    _assert_monotonic_index(close_series.index, "close_series")
    if not close_series.index.equals(primary_signals.index):
        raise ValueError("primary_signals index must exactly match close_series index")
    if not close_series.index.equals(features_df.index):
        raise ValueError("features_df index must exactly match close_series index")
    if features_df.shape[1] == 0:
        raise ValueError("features_df must contain at least one feature column")

    if vol_series is None:
        vol = compute_causal_volatility(
            close_series,
            window=cfg.vol_window,
            min_periods=cfg.vol_min_periods,
            min_vol=cfg.min_vol,
        )
    else:
        if not isinstance(vol_series, pd.Series):
            raise TypeError(f"vol_series must be a pandas Series or None, got {type(vol_series).__name__}")
        if not close_series.index.equals(vol_series.index):
            raise ValueError("vol_series index must exactly match close_series index")
        vol = vol_series.astype(np.float64)

    idx = close_series.index
    n = len(close_series)
    feature_names = [str(c) for c in features_df.columns]
    X_all = features_df.to_numpy(dtype=np.float64)
    closes = close_series.to_numpy(dtype=np.float64)
    sigs = primary_signals.to_numpy(dtype=np.float64)
    vols = vol.to_numpy(dtype=np.float64)

    # Step 1: Compute triple-barrier events (each event records its exact resolution bar `exit_idx`)
    events = compute_triple_barrier_labels(
        close_series=close_series,
        primary_signals=primary_signals,
        vol_series=vol,
        pt_mult=cfg.pt_mult,
        sl_mult=cfg.sl_mult,
        max_hold_bars=cfg.max_hold_bars,
        roundtrip_cost_bp=cfg.roundtrip_cost_bp,
        signal_threshold=cfg.signal_threshold,
        min_vol=cfg.min_vol,
    )

    # Step 2: Sort legitimately resolved events by earliest bar they clear embargo (`exit_idx + embargo_bars`)
    embargo = int(cfg.embargo_bars)
    resolved_sorted = [ev for ev in events if not ev.truncated]
    resolved_sorted.sort(key=lambda ev: (ev.exit_idx + embargo, ev.entry_idx))

    # Step 3: Strictly causal bar-by-bar purged+embargoed walk-forward loop
    p_hat_arr = np.full(n, np.nan, dtype=np.float64)
    meta_size_arr = np.zeros(n, dtype=np.float64)
    sized_sig_arr = np.zeros(n, dtype=np.float64)
    n_train_arr = np.zeros(n, dtype=np.int64)
    oos_active_arr = np.zeros(n, dtype=bool)

    ptr = 0
    n_resolved = len(resolved_sorted)
    last_fit_ptr = -1
    last_fit_bar = -cfg.refit_every_bars
    refit_count = 0
    first_oos_idx = -1
    current_fit: Optional[_LogisticFitResult] = None
    max_purging_violation = 0

    for t in range(n):
        while ptr < n_resolved and (resolved_sorted[ptr].exit_idx + embargo <= t):
            ptr += 1

        n_train_arr[t] = ptr
        if ptr >= cfg.min_train_events:
            if first_oos_idx < 0:
                first_oos_idx = t
            oos_active_arr[t] = True

            need_refit = (current_fit is None) or (
                ptr > last_fit_ptr and (t - last_fit_bar) >= cfg.refit_every_bars
            )
            if need_refit:
                if cfg.train_window_events is not None and ptr > cfg.train_window_events:
                    eligible_slice = resolved_sorted[ptr - cfg.train_window_events : ptr]
                else:
                    eligible_slice = resolved_sorted[:ptr]

                # Deterministic chronological order by (entry_idx, exit_idx)
                train_events = sorted(eligible_slice, key=lambda ev: (ev.entry_idx, ev.exit_idx))
                # Hard causal invariant verification inside the training loop
                for ev in train_events:
                    violation = (ev.exit_idx + embargo) - t
                    if violation > max_purging_violation:
                        max_purging_violation = violation

                train_indices = [ev.entry_idx for ev in train_events]
                X_train = X_all[train_indices]
                y_train = np.array([ev.label for ev in train_events], dtype=np.float64)

                current_fit = _fit_l2_logistic_internal(
                    X_train,
                    y_train,
                    l2_reg=cfg.l2_reg,
                    max_iter=cfg.max_iter,
                    tol=cfg.tol,
                )
                last_fit_ptr = ptr
                last_fit_bar = t
                refit_count += 1

            p_t = _predict_proba_from_fit(X_all[t], current_fit)
            p_hat_arr[t] = p_t
            size_t = float(
                meta_probability_to_size(
                    p_t,
                    min_prob=cfg.min_prob,
                    max_prob=cfg.max_prob,
                    power=cfg.power,
                    method=cfg.sizing_method,
                )
            )
        else:
            size_t = 1.0 if cfg.warmup_mode == "passthrough" else 0.0

        meta_size_arr[t] = size_t
        sig_t = sigs[t]
        if math.isfinite(sig_t) and abs(sig_t) > cfg.signal_threshold:
            sized_sig_arr[t] = float(sig_t) * size_t
        else:
            sized_sig_arr[t] = 0.0

    # Step 4: Bar-by-bar MTM triple-barrier simulation (full timeline + apples-to-apples OOS comparison)
    full_primary = _simulate_triple_barrier_book(
        closes,
        sigs,
        vols,
        pt_mult=cfg.pt_mult,
        sl_mult=cfg.sl_mult,
        max_hold_bars=cfg.max_hold_bars,
        roundtrip_cost_bp=cfg.roundtrip_cost_bp,
        signal_threshold=cfg.signal_threshold,
        min_vol=cfg.min_vol,
        bars_per_year=cfg.bars_per_year,
        start_idx=0,
    )
    full_meta = _simulate_triple_barrier_book(
        closes,
        sized_sig_arr,
        vols,
        pt_mult=cfg.pt_mult,
        sl_mult=cfg.sl_mult,
        max_hold_bars=cfg.max_hold_bars,
        roundtrip_cost_bp=cfg.roundtrip_cost_bp,
        signal_threshold=cfg.signal_threshold,
        min_vol=cfg.min_vol,
        bars_per_year=cfg.bars_per_year,
        start_idx=0,
    )

    if first_oos_idx >= 0:
        oos_primary = _simulate_triple_barrier_book(
            closes,
            sigs,
            vols,
            pt_mult=cfg.pt_mult,
            sl_mult=cfg.sl_mult,
            max_hold_bars=cfg.max_hold_bars,
            roundtrip_cost_bp=cfg.roundtrip_cost_bp,
            signal_threshold=cfg.signal_threshold,
            min_vol=cfg.min_vol,
            bars_per_year=cfg.bars_per_year,
            start_idx=first_oos_idx,
        )
        oos_meta = _simulate_triple_barrier_book(
            closes,
            sized_sig_arr,
            vols,
            pt_mult=cfg.pt_mult,
            sl_mult=cfg.sl_mult,
            max_hold_bars=cfg.max_hold_bars,
            roundtrip_cost_bp=cfg.roundtrip_cost_bp,
            signal_threshold=cfg.signal_threshold,
            min_vol=cfg.min_vol,
            bars_per_year=cfg.bars_per_year,
            start_idx=first_oos_idx,
        )
        prim_m = oos_primary["metrics"]
        meta_m = oos_meta["metrics"]
        oos_bars = int(n - first_oos_idx)
    else:
        prim_m = full_primary["metrics"]
        meta_m = full_meta["metrics"]
        oos_bars = 0

    trade_red_ratio = (
        float(1.0 - (meta_m["trade_count"] / prim_m["trade_count"])) if prim_m["trade_count"] > 0 else 0.0
    )
    comparison: Dict[str, Any] = {
        "oos_start_idx": int(first_oos_idx),
        "oos_bars": int(oos_bars),
        "primary_unfiltered": prim_m,
        "meta_filtered": meta_m,
        "delta": {
            "sharpe_delta": _safe_float(meta_m["sharpe"] - prim_m["sharpe"]),
            "profit_factor_delta": _safe_float(meta_m["profit_factor"] - prim_m["profit_factor"]),
            "max_drawdown_reduction": _safe_float(prim_m["max_drawdown"] - meta_m["max_drawdown"]),
            "trade_count_delta": int(meta_m["trade_count"] - prim_m["trade_count"]),
            "trade_reduction_ratio": _safe_float(trade_red_ratio),
        },
        "full_sample": {
            "primary_unfiltered": full_primary["metrics"],
            "meta_filtered": full_meta["metrics"],
        },
    }

    # Step 5: Out-of-sample classification & calibration diagnostics
    classification = _compute_classification_metrics(events, p_hat_arr, meta_size_arr, cfg.min_prob)

    # Step 6: Assemble Series, DataFrame, model state & consolidated JSON-safe summary
    p_hat_series = pd.Series(p_hat_arr, index=idx, name="p_hat", dtype=np.float64)
    meta_size_series = pd.Series(meta_size_arr, index=idx, name="meta_size", dtype=np.float64)
    sized_signals_series = pd.Series(sized_sig_arr, index=idx, name="sized_signal", dtype=np.float64)

    timeseries = pd.DataFrame(
        {
            "close": closes,
            "primary_signal": sigs,
            "vol": vols,
            "p_hat": p_hat_arr,
            "meta_size": meta_size_arr,
            "sized_signal": sized_sig_arr,
            "n_train_events": n_train_arr,
            "oos_active": oos_active_arr,
            "primary_position": full_primary["position"],
            "meta_position": full_meta["position"],
            "primary_net_return": full_primary["bar_return"],
            "meta_net_return": full_meta["bar_return"],
            "primary_equity": full_primary["equity"],
            "meta_equity": full_meta["equity"],
        },
        index=idx,
    )

    if current_fit is not None:
        model_state: Dict[str, Any] = {
            "fitted": True,
            "feature_names": feature_names,
            "coef": [_safe_float(v) for v in current_fit.coef.tolist()],
            "intercept": _safe_float(current_fit.intercept),
            "std_coef": [_safe_float(v) for v in current_fit.std_coef.tolist()],
            "std_intercept": _safe_float(current_fit.std_intercept),
            "n_train_events": int(current_fit.n_samples),
            "train_pos_rate": _safe_float(current_fit.pos_rate),
            "n_iter": int(current_fit.n_iter),
            "converged": bool(current_fit.converged),
            "refit_count": int(refit_count),
        }
    else:
        model_state = {
            "fitted": False,
            "feature_names": feature_names,
            "coef": [0.0 for _ in feature_names],
            "intercept": 0.0,
            "std_coef": [0.0 for _ in feature_names],
            "std_intercept": 0.0,
            "n_train_events": 0,
            "train_pos_rate": 0.0,
            "n_iter": 0,
            "converged": False,
            "refit_count": 0,
        }

    summary: Dict[str, Any] = {
        "n_bars": int(n),
        "n_total_events": int(len(events)),
        "n_resolved_events": int(n_resolved),
        "n_truncated_events": int(len(events) - n_resolved),
        "oos_start_idx": int(first_oos_idx),
        "oos_bars": int(oos_bars),
        "refit_count": int(refit_count),
        "max_purging_violation": int(max_purging_violation),
        "brier_score": classification["brier_score"],
        "precision": classification["precision"],
        "recall": classification["recall"],
        "classification": classification,
        "comparison": comparison,
        "model_state": model_state,
        "config": cfg.to_dict(),
    }

    return {
        "sized_signals": sized_signals_series,
        "p_hat": p_hat_series,
        "meta_size": meta_size_series,
        "events": events,
        "timeseries": timeseries,
        "brier_score": classification["brier_score"],
        "precision": classification["precision"],
        "recall": classification["recall"],
        "classification": classification,
        "comparison": comparison,
        "model_state": model_state,
        "summary": summary,
    }


def result_to_json_dict(
    result: Mapping[str, Any],
    *,
    include_timeseries: bool = False,
    include_events: bool = False,
) -> Dict[str, Any]:
    """Convert `apply_causal_meta_filter` output into a strictly RFC-8259 JSON-serializable dict.

    Guarantees zero `NaN`, `Infinity`, `-Infinity`, or NumPy scalar leakage (`json.dumps(..., allow_nan=False)`).
    """
    out: Dict[str, Any] = {
        "brier_score": _sanitize_json(result.get("brier_score", 0.0)),
        "precision": _sanitize_json(result.get("precision", 0.0)),
        "recall": _sanitize_json(result.get("recall", 0.0)),
        "classification": _sanitize_json(result.get("classification", {})),
        "comparison": _sanitize_json(result.get("comparison", {})),
        "model_state": _sanitize_json(result.get("model_state", {})),
        "summary": _sanitize_json(result.get("summary", {})),
    }
    if include_events and "events" in result:
        out["events"] = [ev.to_dict() if isinstance(ev, TripleBarrierEvent) else _sanitize_json(ev) for ev in result["events"]]
    if include_timeseries and "timeseries" in result and isinstance(result["timeseries"], pd.DataFrame):
        ts_df = result["timeseries"]
        records: List[Dict[str, Any]] = []
        cols = list(ts_df.columns)
        for bar_label, row_vals in zip(ts_df.index, ts_df.itertuples(index=False, name=None)):
            rec: Dict[str, Any] = {"bar": _json_bar_label(bar_label)}
            for col_name, val in zip(cols, row_vals):
                rec[str(col_name)] = _sanitize_json(val)
            records.append(rec)
        out["timeseries"] = records
    return out


# ------------------------------------------------------------------------------------------------ 8. Wave 30-C Opt-In Hooks
_VALID_MESH_ACTION_MODES = frozenset({"NORMAL", "REDUCE_ONLY", "HALT", "FLATTEN"})


def _logit_clipped(p: np.ndarray) -> np.ndarray:
    p_clip = np.clip(np.asarray(p, dtype=np.float64), _PROB_CLIP_EPS, 1.0 - _PROB_CLIP_EPS)
    return np.log(p_clip / (1.0 - p_clip))


def calibrate_meta_probabilities_oos(
    historical_raw_probs: Sequence[float],
    historical_labels: Sequence[int],
    *,
    candidate_probs_by_asset: Mapping[str, float],
    min_events: int = 10,
    min_prob: float = 0.52,
    max_prob: float = 0.80,
    power: float = 1.0,
    sizing_method: Literal["power", "smoothstep"] = "power",
    shrinkage_prior: float = 0.50,
    l2_reg: float = 1.0,
) -> Dict[str, Any]:
    """Opt-in Wave 30-C hook: strictly causal OOS Platt/L2 probability calibration & bet sizing.

    Calibrates candidate asset probabilities strictly from resolved historical `(raw_prob, label)`
    events that have already cleared barrier resolution + embargo before `now_ms`.
    When fewer than `min_events` resolved outcomes exist, shrinks candidate probabilities
    conservatively toward `shrinkage_prior` (default 0.50) so uncalibrated noise is cut cleanly.
    """
    if isinstance(min_events, bool) or int(min_events) < 2:
        raise ValueError(f"min_events must be an integer >= 2, got {min_events!r}")
    if not (math.isfinite(shrinkage_prior) and 0.0 < shrinkage_prior < 1.0):
        raise ValueError(f"shrinkage_prior must be finite in (0, 1), got {shrinkage_prior!r}")
    if not (math.isfinite(l2_reg) and l2_reg >= 0.0):
        raise ValueError(f"l2_reg must be finite and >= 0.0, got {l2_reg!r}")
    if not (math.isfinite(min_prob) and math.isfinite(max_prob) and 0.0 <= min_prob < max_prob <= 1.0):
        raise ValueError(f"Require 0.0 <= min_prob < max_prob <= 1.0, got ({min_prob!r}, {max_prob!r})")
    if not (math.isfinite(power) and power > 0.0):
        raise ValueError(f"power must be finite and > 0.0, got {power!r}")
    if sizing_method not in ("power", "smoothstep"):
        raise ValueError(f"sizing_method must be 'power' or 'smoothstep', got {sizing_method!r}")
    if not isinstance(candidate_probs_by_asset, Mapping):
        raise TypeError("candidate_probs_by_asset must be a Mapping")

    hist_p = np.asarray(list(historical_raw_probs), dtype=np.float64).reshape(-1)
    hist_y = np.asarray(list(historical_labels), dtype=np.float64).reshape(-1)
    if len(hist_p) != len(hist_y):
        raise ValueError(f"Length mismatch: historical_raw_probs ({len(hist_p)}) != historical_labels ({len(hist_y)})")
    if len(hist_p) > 0:
        if not np.all(np.isfinite(hist_p)) or np.any((hist_p < 0.0) | (hist_p > 1.0)):
            raise ValueError("historical_raw_probs must be finite and in [0, 1]")
        if not np.all(np.isfinite(hist_y)) or not np.all((hist_y == 0.0) | (hist_y == 1.0)):
            raise ValueError("historical_labels must be binary finite labels strictly in {0, 1}")

    clean_candidates: Dict[str, float] = {}
    for asset, raw_val in sorted(candidate_probs_by_asset.items()):
        if isinstance(raw_val, bool):
            raise ValueError(f"candidate probability for {asset!r} must not be bool")
        val = float(raw_val)
        if not math.isfinite(val) or val < 0.0 or val > 1.0:
            raise ValueError(f"candidate probability for {asset!r} must be finite in [0, 1], got {raw_val!r}")
        clean_candidates[str(asset)] = val

    n_hist = int(len(hist_p))
    if n_hist > 0:
        base_rate = float(np.mean(hist_y))
        brier_raw = float(np.mean((hist_p - hist_y) ** 2))
        pred_pos = hist_p >= float(min_prob)
        n_pos_pred = int(np.sum(pred_pos))
        empirical_precision = float(np.mean(hist_y[pred_pos])) if n_pos_pred > 0 else base_rate
    else:
        base_rate = float(shrinkage_prior)
        brier_raw = 0.25
        empirical_precision = float(shrinkage_prior)

    calibrated: Dict[str, float] = {}
    sizes: Dict[str, float] = {}
    passed: Dict[str, bool] = {}

    if n_hist >= int(min_events):
        # Strictly causal Platt-style L2 logistic recalibration on historical logit(p) -> y.
        x_hist = _logit_clipped(hist_p).reshape(-1, 1)
        fit = _fit_l2_logistic_internal(x_hist, hist_y, l2_reg=float(l2_reg))
        cal_hist = np.array([_predict_proba_from_fit(x_hist[i], fit) for i in range(n_hist)], dtype=np.float64)
        brier_cal = float(np.mean((cal_hist - hist_y) ** 2))
        # Enforce non-negative monotonic slope: if uninformative/inverted history yields negative slope, shrink to base_rate.
        monotonic = bool(float(fit.coef[0]) >= 0.0)
        method_used = "platt_l2_logistic" if monotonic else "base_rate_fallback_negative_slope"
        for asset, p_raw in clean_candidates.items():
            if monotonic:
                x_row = _logit_clipped(np.array([p_raw], dtype=np.float64))
                p_cal = float(_predict_proba_from_fit(x_row, fit))
            else:
                p_cal = float(base_rate)
            p_cal = float(min(1.0 - _PROB_CLIP_EPS, max(_PROB_CLIP_EPS, p_cal)))
            sz = float(meta_probability_to_size(p_cal, min_prob=min_prob, max_prob=max_prob, power=power, method=sizing_method))
            calibrated[asset] = _safe_float(p_cal)
            sizes[asset] = _safe_float(sz)
            passed[asset] = bool(sz > 0.0)
    else:
        # Warm-up conservative shrinkage toward prior (default 0.50 -> cuts low-conviction noise).
        weight = float(n_hist) / float(min_events)
        method_used = "conservative_prior_shrinkage"
        brier_cal = brier_raw
        for asset, p_raw in clean_candidates.items():
            p_cal = float(shrinkage_prior + weight * (p_raw - shrinkage_prior))
            p_cal = float(min(1.0 - _PROB_CLIP_EPS, max(_PROB_CLIP_EPS, p_cal)))
            sz = float(meta_probability_to_size(p_cal, min_prob=min_prob, max_prob=max_prob, power=power, method=sizing_method))
            calibrated[asset] = _safe_float(p_cal)
            sizes[asset] = _safe_float(sz)
            passed[asset] = bool(sz > 0.0)

    filtered_assets = [a for a, ok in sorted(passed.items()) if not ok]
    return _sanitize_json({
        "n_train_events": n_hist,
        "min_events_required": int(min_events),
        "calibration_method": method_used,
        "base_rate": _safe_float(base_rate),
        "empirical_precision": _safe_float(empirical_precision),
        "oos_brier_score": _safe_float(brier_cal),
        "raw_brier_score": _safe_float(brier_raw),
        "calibrated_probs": calibrated,
        "meta_sizes": sizes,
        "conviction_passed": passed,
        "filtered_assets": filtered_assets,
        "filtered_count": len(filtered_assets),
    })


def apply_meta_sizing_to_cross_section(
    alpha_by_asset: Mapping[str, float],
    calibrated_probs_by_asset: Mapping[str, float],
    *,
    min_prob: float = 0.52,
    max_prob: float = 0.80,
    power: float = 1.0,
    sizing_method: Literal["power", "smoothstep"] = "power",
    current_weights_by_asset: Optional[Mapping[str, float]] = None,
    action_mode: str = "NORMAL",
    reduce_only_assets: Sequence[str] = (),
) -> Dict[str, Any]:
    """Opt-in Wave 30-C hook: size cross-sectional alpha by calibrated probability with risk-reduction immunity.

    Low-conviction new entries (`p_hat <= min_prob`) are cut cleanly to `0.0`, while risk reductions,
    `reduce_only_assets`, `HALT`, and `FLATTEN` are strictly exempt from meta-labeling suppression.
    """
    if action_mode not in _VALID_MESH_ACTION_MODES:
        raise ValueError(f"Unsupported action_mode: {action_mode!r}")
    if not isinstance(alpha_by_asset, Mapping) or not isinstance(calibrated_probs_by_asset, Mapping):
        raise TypeError("alpha_by_asset and calibrated_probs_by_asset must be Mappings")

    curr_map = current_weights_by_asset or {}
    ro_set = {str(a) for a in reduce_only_assets}

    sized_alpha: Dict[str, float] = {}
    meta_sizes: Dict[str, float] = {}
    exempt_assets: List[str] = []
    cut_assets: List[str] = []

    for asset in sorted(set(alpha_by_asset.keys()) | set(curr_map.keys())):
        raw_alpha = alpha_by_asset.get(asset, 0.0)
        if isinstance(raw_alpha, bool) or not math.isfinite(float(raw_alpha)):
            raise ValueError(f"alpha_by_asset[{asset!r}] must be finite")
        a_val = float(raw_alpha)
        cur_w = float(curr_map.get(asset, 0.0))
        if not math.isfinite(cur_w):
            raise ValueError(f"current_weights_by_asset[{asset!r}] must be finite")

        if action_mode == "FLATTEN":
            sized_alpha[asset] = 0.0
            meta_sizes[asset] = 1.0 if cur_w != 0.0 else 0.0
            if cur_w != 0.0:
                exempt_assets.append(asset)
            continue

        is_reducing = (cur_w != 0.0) and (a_val * cur_w < 0.0)
        is_ro = (asset in ro_set) or is_reducing

        if is_ro:
            # Risk reductions are NEVER suppressed by low meta-probability.
            sized_alpha[asset] = a_val if is_reducing else 0.0
            meta_sizes[asset] = 1.0
            exempt_assets.append(asset)
            continue

        if action_mode in ("REDUCE_ONLY", "HALT"):
            sized_alpha[asset] = 0.0
            meta_sizes[asset] = 0.0
            cut_assets.append(asset)
            continue

        p_raw = calibrated_probs_by_asset.get(asset, 0.0)
        if isinstance(p_raw, bool) or not math.isfinite(float(p_raw)):
            sz = 0.0
        else:
            sz = float(meta_probability_to_size(float(p_raw), min_prob=min_prob, max_prob=max_prob, power=power, method=sizing_method))

        meta_sizes[asset] = _safe_float(sz)
        sized_alpha[asset] = _safe_float(a_val * sz)
        if sz <= 0.0 and a_val != 0.0:
            cut_assets.append(asset)

    return _sanitize_json({
        "action_mode": action_mode,
        "reduce_only_exempt": True,
        "meta_sizes": meta_sizes,
        "sized_alpha": sized_alpha,
        "exempt_assets": exempt_assets,
        "cut_low_conviction_assets": cut_assets,
    })
