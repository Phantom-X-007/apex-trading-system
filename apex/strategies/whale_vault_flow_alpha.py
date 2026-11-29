"""Strictly Causal On-Chain Whale / Smart-Money Hyperliquid Vault Flow Alpha
& Leveraged Liquidation-Cluster Magnet Engine (`whale_vault_flow_alpha`).

Pure Python stdlib + numpy + pandas only; ZERO disk I/O, ZERO network, ZERO keys/signing,
and 100% JSON-safe summary/cluster outputs. Implements the formal pre-registration spec in
`docs/pending/STRAT_WHALE_VAULT_FLOW_ALPHA.md` under `docs/GROUND_TRUTH.md` (§0, §1.1, §2, §4, §5, §6).

Mathematical Summary
--------------------
1. Survivor-Bias-Free Causal Wallet Skill Scoring (`score_wallets_causal`):
   - Strictly filters closed trades to `exit_ts <= as_of_ts` (and `avail_ts <= as_of_ts` when present).
   - Rejects HFT / market-maker / HLP wash-churn wallets via holding-period (`median_hold_h < min_median_hold_h`),
     churn-rate (`trades_per_day > max_churn_trades_per_day`), explicit MM/HLP tag, and minimum closed-trade
     count (`n_closed_trades >= min_closed_trades`) hurdles.
   - Scores eligible wallets with trade-level expanding EWMA Sharpe, capped finite profit factor, and
     empirical-Bayes sample-size shrinkage `n / (n + shrinkage_k)`, producing a deterministic `top_decile` mask.

2. Leveraged Liquidation-Cluster Magnet Map (`compute_liquidation_clusters`):
   - Estimates isolated/cross liquidation prices across leverage tiers `(5x, 10x, 20x, 50x)` with
     maintenance margin `mmr(L) = min(0.5 / L, 0.025)`.
   - Enforces the strict mark-side survival invariant: every estimated long liquidation cluster lies
     strictly BELOW `mark_price` and every short liquidation cluster lies strictly ABOVE `mark_price`.
   - Bins estimated liquidation USD into `bin_pct` mark-relative bands, returning top magnet levels,
     nearest cluster distances (bp), long/short liquidation imbalance ratio, gravity-weighted net magnet pull,
     and stop-hunt exhaustion bands ready for both strategy overlays and APEX Terminal charts.

3. Smart-Money Conviction vs. Retail Funding Divergence (`generate_whale_flow_weights_causal`):
   - Sweeps bar-by-bar strictly causally (`<= t`), enforcing ingestion latency `effective_avail_ts <= t`
     and causal `tid` replay deduplication.
   - Reconstructs wallet open positions and closed trades incrementally, re-scores Smart-Money wallets
     causally, and aggregates exponentially decayed skill-weighted directional flow across Top-Decile wallets.
   - Amplifies conviction when Smart-Money accumulates AGAINST crowded retail funding (positive funding =
     longs pay shorts) and dampens late chasing into already-crowded funding.
   - Projects weights onto an exact dollar-neutral (`sum(w) == 0`), mainnet-pilot-bounded box
     (`max_coin = 0.05`, `max_gross = 2.0`).

4. Deterministic Lagged Backtester (`simulate_whale_flow_portfolio`):
   - Applies `weights(t)` on bar `t + 1` (with optional `delay_bars` stress), charging Hyperliquid perp taker
     fees (`4.5 bp`), slippage (`2.0 bp` large / `6.0 bp` small), half-spread (zero mid fills), hourly funding
     settlement (`-held * funding`), and causal `100 bp` delisting exit penalty, returning a JSON-safe summary.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, replace
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

import numpy as np
import pandas as pd

# Hyperliquid venue, friction, and risk constants (docs/GROUND_TRUTH.md §1.1 & §4)
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False

PERP_TAKER_BP: float = 4.5
PERP_MAKER_BP: float = 1.5
SLIP_LARGE_BP: float = 2.0
SLIP_SMALL_BP: float = 6.0
DEFAULT_SPREAD_BP: float = 2.0
DELIST_PENALTY_BP: float = 100.0
HL_FUNDING_FLOOR_1H: float = 0.0000125  # 0.00125 %/h = 10.95 %/yr
HL_FUNDING_CAP_1H: float = 0.04         # 4.0 %/h venue cap
HOURS_PER_YEAR: float = 8760.0
EULER_GAMMA: float = 0.5772156649015329
KNOWN_HLP_VAULT_ADDRESSES = frozenset({"0xdfc24b077bc1425ad1dea75bcb6f8158e10df303"})
MAX_FINITE_PF: float = 10.0
MAX_FINITE_BT_PF: float = 999.0

# Wave 29-B G2 On-Chain Thermal Camera + M3/M9 Smart-Wallet Hit-Rate Decay Constants
G2_VALID_WALLET_ROLES = frozenset({"TEAM", "VC", "FOUNDATION", "TREASURY"})
G2_UNLOCK_MIN_INFLOW_USD: float = 500_000.0
G2_UNLOCK_MIN_VOL_RATIO: float = 0.05
G2_UNLOCK_NEAR_HOURS: float = 168.0
G2_UNLOCK_IMMINENT_HOURS: float = 24.0
G2_UNLOCK_MIN_SUPPLY_PCT: float = 0.02
G2_UNLOCK_MAX_AGE_MS: int = 24 * 3_600_000
M3_M9_MIN_HIT_RATE: float = 0.45
M3_M9_DEFAULT_DECAY_HALFLIFE_DAYS: float = 14.0
M3_M9_MAX_WALLET_STALENESS_DAYS: float = 7.0
M3_M9_KOL_TIER_MULT: float = 1.15
WHALE_RISK_REDUCTION_INTENTS = frozenset({"REDUCE_ONLY", "HALT", "FLATTEN"})

# Standard APEX portfolio gates (apex/portfolio.py:26)
PORTFOLIO_GATES: Dict[str, float] = {
    "profit_factor": 1.2,
    "psr": 0.95,
    "dsr": 0.90,
    "mc_mdd_p95": 0.25,
    "min_trades": 100,
}

WALLET_SCORE_COLUMNS: Tuple[str, ...] = (
    "n_closed_trades",
    "median_hold_h",
    "trades_per_day",
    "ewma_sharpe",
    "profit_factor",
    "win_rate",
    "total_pnl_usd",
    "median_notional_usd",
    "skill_score",
    "eligible",
    "is_hft_or_mm",
    "top_decile",
    "reject_reason",
)


@dataclass(frozen=True)
class WhaleFlowConfig:
    """Pre-registered parameters for the Whale / Vault Flow Alpha & Liquidation-Cluster Magnet Engine."""

    # Causal wallet skill scoring
    min_closed_trades: int = 10
    min_median_hold_h: float = 2.0
    max_churn_trades_per_day: float = 40.0
    ewma_halflife_trades: float = 15.0
    top_decile_frac: float = 0.10
    min_skill_score: float = 0.0
    shrinkage_k: float = 10.0

    # Ingestion latency & smart-money flow aggregation
    ingestion_lag_h: float = 1.0
    flow_window_h: float = 24.0
    flow_halflife_h: float = 12.0
    wallet_flow_clip: float = 3.0
    position_blend: float = 0.20
    min_wallet_scale_usd: float = 1000.0

    # Smart-money vs. retail crowded funding divergence
    funding_lookback_bars: int = 168
    funding_min_periods: int = 12
    funding_eps: float = 2.5e-5
    funding_scale_1h: float = 5.0e-5
    divergence_boost: float = 0.75
    crowded_dampen: float = 0.40
    crowded_floor: float = 0.50

    # Liquidation-cluster magnet overlay
    magnet_overlay_weight: float = 0.15
    leverage_tiers: Tuple[float, ...] = (5.0, 10.0, 20.0, 50.0)
    liq_bin_pct: float = 0.01
    liq_margin_mode: str = "isolated"
    cross_margin_buffer: float = 0.25

    # Dollar-neutral bounded portfolio construction (mainnet pilot limits: GROUND_TRUTH.md §4)
    dollar_neutral: bool = True
    vol_lookback_bars: int = 168
    vol_min_periods: int = 12
    vol_floor_1h: float = 1e-4
    per_coin_vol_target: float = 0.025
    conviction_gain: float = 1.0
    max_coin: float = 0.05
    max_gross: float = 2.0

    # Hyperliquid backtest friction & stress controls (GROUND_TRUTH.md §1.1)
    fee_bp: float = PERP_TAKER_BP
    slippage_bp: float = SLIP_LARGE_BP
    spread_bp: float = DEFAULT_SPREAD_BP
    delist_penalty_bp: float = DELIST_PENALTY_BP
    delay_bars: int = 0
    cost_mult: float = 1.0
    n_trials: int = 1
    var_sr_trials: float = 0.0
    bootstrap_seed: int = 20261122


@dataclass(frozen=True)
class WhaleFlowSignals:
    """Detailed causal outputs from the whale/vault flow signal generator."""

    weights: pd.DataFrame
    raw_flow: pd.DataFrame
    divergence_mult: pd.DataFrame
    conviction: pd.DataFrame
    magnet_pull: pd.DataFrame
    active_smart_wallets: pd.Series
    latest_wallet_scores: pd.DataFrame
    latest_liquidation_clusters: Dict[str, Any]

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)


@dataclass(frozen=True)
class WhaleFlowBacktestResult:
    """Deterministic lagged backtest output with JSON-safe summary and diagnostics."""

    summary: Dict[str, Any]
    ledger: pd.DataFrame
    weights: pd.DataFrame
    held: pd.DataFrame
    signals: WhaleFlowSignals
    diagnostics: Dict[str, Any]

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)

    def to_json_dict(self) -> Dict[str, Any]:
        """Return a 100% JSON-safe summary and diagnostics payload (no NaN/Inf)."""
        return {
            "summary": _json_safe(self.summary),
            "diagnostics": _json_safe(self.diagnostics),
        }


# -------------------------------------------------------------------------------------- Pure Helpers
def _finite(val: Any, default: float = 0.0) -> float:
    try:
        x = float(val)
    except (TypeError, ValueError):
        return float(default)
    return x if math.isfinite(x) else float(default)


def _json_safe(obj: Any) -> Any:
    """Recursively convert numpy/pandas/numeric values into strictly finite JSON-safe primitives."""
    if obj is None or isinstance(obj, (bool, str)):
        return obj
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    if isinstance(obj, (int, np.integer)):
        return int(obj)
    if isinstance(obj, (float, np.floating)):
        x = float(obj)
        return x if math.isfinite(x) else 0.0
    if isinstance(obj, pd.Timestamp):
        return obj.isoformat()
    if isinstance(obj, Mapping):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    return str(obj)


def _resolve_config(config: Optional[Union[WhaleFlowConfig, Mapping[str, Any]]]) -> WhaleFlowConfig:
    if config is None:
        return WhaleFlowConfig()
    if isinstance(config, WhaleFlowConfig):
        cfg = config
    elif isinstance(config, Mapping):
        valid_fields = set(WhaleFlowConfig.__dataclass_fields__.keys())
        unknown = set(config.keys()) - valid_fields
        if unknown:
            raise ValueError(f"Unknown WhaleFlowConfig field(s): {sorted(unknown)}")
        coerced = dict(config)
        if "leverage_tiers" in coerced and coerced["leverage_tiers"] is not None:
            coerced["leverage_tiers"] = tuple(float(x) for x in coerced["leverage_tiers"])
        cfg = WhaleFlowConfig(**coerced)
    else:
        raise TypeError(f"config must be WhaleFlowConfig, dict, or None; got {type(config).__name__}")

    if cfg.max_coin <= 0.0 or cfg.max_gross <= 0.0:
        raise ValueError("max_coin and max_gross must be strictly positive")
    if cfg.delay_bars < 0:
        raise ValueError(f"delay_bars must be >= 0; got {cfg.delay_bars}")
    if cfg.cost_mult < 0.0:
        raise ValueError(f"cost_mult must be >= 0.0; got {cfg.cost_mult}")
    if cfg.ingestion_lag_h < 0.0:
        raise ValueError(f"ingestion_lag_h must be >= 0.0; got {cfg.ingestion_lag_h}")
    if cfg.liq_bin_pct <= 0.0:
        raise ValueError(f"liq_bin_pct must be > 0.0; got {cfg.liq_bin_pct}")
    if cfg.liq_margin_mode not in {"isolated", "cross"}:
        raise ValueError(f"liq_margin_mode must be 'isolated' or 'cross'; got {cfg.liq_margin_mode!r}")
    return cfg


def _to_utc_naive_ts(val: Any) -> pd.Timestamp:
    """Convert Timestamp, datetime, ISO string, or epoch ms/s to naive UTC pd.Timestamp."""
    if isinstance(val, pd.Timestamp):
        ts = val
    elif isinstance(val, (int, float, np.integer, np.floating)):
        fv = float(val)
        if not math.isfinite(fv):
            return pd.NaT
        unit = "ms" if abs(fv) >= 1e11 else "s"
        ts = pd.Timestamp(fv, unit=unit)
    else:
        ts = pd.Timestamp(val)
    if pd.isna(ts):
        return pd.NaT
    if ts.tzinfo is not None:
        ts = ts.tz_convert("UTC").tz_localize(None)
    return ts


def _to_utc_naive_series(s: pd.Series) -> pd.Series:
    """Vectorized conversion of timestamp-like Series (including epoch ms/s) to naive UTC datetime64."""
    if len(s) == 0:
        return pd.Series(pd.DatetimeIndex([]), index=s.index)
    if pd.api.types.is_numeric_dtype(s):
        vals = pd.to_numeric(s, errors="coerce")
        finite = vals.dropna()
        unit = "ms" if (len(finite) > 0 and float(finite.abs().median()) >= 1e11) else "s"
        dt = pd.to_datetime(vals, unit=unit, errors="coerce", utc=True)
        return dt.dt.tz_localize(None)
    dt = pd.to_datetime(s, errors="coerce", utc=True)
    return dt.dt.tz_localize(None)


def _to_utc_naive_index(idx: pd.Index) -> pd.DatetimeIndex:
    if len(idx) == 0:
        return pd.DatetimeIndex([])
    dt = pd.to_datetime(idx, utc=True)
    return dt.tz_localize(None)


def _parse_side_sign(val: Any) -> int:
    if isinstance(val, (int, float, np.integer, np.floating)):
        fv = float(val)
        if not math.isfinite(fv) or fv == 0.0:
            return 0
        return 1 if fv > 0.0 else -1
    s = str(val).strip().lower()
    if s in {"b", "buy", "long", "bid", "+1", "1", "open long", "close short"}:
        return 1
    if s in {"a", "s", "sell", "short", "ask", "-1", "open short", "close long"}:
        return -1
    return 0


def _pick_col(df: pd.DataFrame, candidates: Sequence[str]) -> Optional[str]:
    for c in candidates:
        if c in df.columns:
            return c
    return None


def _series_to_bool_array(s: pd.Series) -> np.ndarray:
    """Convert a potentially object-typed Series with NaNs to bool ndarray without pandas downcasting warnings."""
    return np.fromiter(
        (bool(v) if (v is not None and not pd.isna(v)) else False for v in s.to_numpy()),
        dtype=bool,
        count=len(s),
    )


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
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


# -------------------------------------------------------------------------------------- 1. Causal Wallet Skill Scoring
def _empty_wallet_scores() -> pd.DataFrame:
    df = pd.DataFrame(columns=list(WALLET_SCORE_COLUMNS))
    df.index = pd.Index([], name="wallet", dtype=object)
    return df


def _score_wallet_records_dict(
    wallet_records: Mapping[str, List[Tuple[int, int, float, float, float, float, bool]]],
    *,
    min_closed_trades: int = 10,
    min_median_hold_h: float = 2.0,
    max_churn_trades_per_day: float = 40.0,
    ewma_halflife_trades: float = 15.0,
    top_decile_frac: float = 0.10,
    min_skill_score: float = 0.0,
    shrinkage_k: float = 10.0,
) -> pd.DataFrame:
    """Core deterministic scorer on pre-filtered causal records:
    each record = (exit_ns, entry_ns, hold_h, ret, pnl_usd, notional_usd, is_mm_tag).
    """
    if not wallet_records:
        return _empty_wallet_scores()

    hl = max(1.0, float(ewma_halflife_trades))
    decay = 2.0 ** (-1.0 / hl)
    rows: List[Dict[str, Any]] = []

    for wallet in sorted(wallet_records.keys()):
        recs = wallet_records[wallet]
        if not recs:
            continue
        # Deterministic chronological sort strictly by exit_ts, then entry_ts, then values
        recs_sorted = sorted(recs, key=lambda r: (r[0], r[1], r[4], r[5]))
        n = len(recs_sorted)

        exit_ns = np.fromiter((r[0] for r in recs_sorted), dtype=np.int64, count=n)
        entry_ns = np.fromiter((r[1] for r in recs_sorted), dtype=np.int64, count=n)
        holds = np.fromiter((r[2] for r in recs_sorted), dtype=np.float64, count=n)
        rets = np.fromiter((r[3] for r in recs_sorted), dtype=np.float64, count=n)
        pnls = np.fromiter((r[4] for r in recs_sorted), dtype=np.float64, count=n)
        notionals = np.fromiter((r[5] for r in recs_sorted), dtype=np.float64, count=n)
        tagged_mm = (
            wallet.strip().lower() in KNOWN_HLP_VAULT_ADDRESSES
            or any(r[6] for r in recs_sorted)
        )

        # Holding period (hours)
        finite_holds = holds[np.isfinite(holds) & (holds >= 0.0)]
        median_hold_h = float(np.median(finite_holds)) if len(finite_holds) > 0 else float("nan")

        # Active span in days (floor at 1 hour so intraday HFT bursts yield realistic high churn)
        span_entry_days = float(exit_ns[-1] - int(np.min(entry_ns))) / (86400.0 * 1e9)
        span_exit_days = float(exit_ns[-1] - exit_ns[0]) / (86400.0 * 1e9)
        hold_span_days = (median_hold_h / 24.0) if math.isfinite(median_hold_h) else 0.0
        active_span_days = max(span_entry_days, span_exit_days, hold_span_days, 1.0 / 24.0)
        trades_per_day = float(n) / active_span_days

        # Trade-level expanding EWMA Sharpe (frequency-invariant)
        exponents = np.arange(n - 1, -1, -1, dtype=np.float64)
        w_raw = np.power(decay, exponents)
        w = w_raw / float(np.sum(w_raw))
        ewma_mean = float(np.sum(w * rets))
        w_sq_sum = float(np.sum(w * w))
        ewma_var = float(np.sum(w * (rets - ewma_mean) ** 2)) / max(1.0 - w_sq_sum, 1e-6)
        ewma_sd = math.sqrt(max(ewma_var, 0.0))
        ewma_sharpe = ewma_mean / (ewma_sd + 1e-4)

        # Finite capped profit factor
        gross_win = float(np.sum(rets[rets > 0.0]))
        gross_loss = float(np.sum(-rets[rets < 0.0]))
        if gross_loss > 1e-12:
            profit_factor = min(MAX_FINITE_PF, max(0.0, gross_win / gross_loss))
        elif gross_win > 1e-12:
            profit_factor = MAX_FINITE_PF
        else:
            profit_factor = 0.0

        win_rate = float(np.mean(rets > 0.0))
        total_pnl_usd = float(np.sum(pnls))
        pos_notional = notionals[np.isfinite(notionals) & (notionals > 0.0)]
        median_notional_usd = float(np.median(pos_notional)) if len(pos_notional) > 0 else 0.0

        # Eligibility & HFT/MM/HLP wash-churn rejection
        reasons: List[str] = []
        low_hold = (not math.isfinite(median_hold_h)) or (median_hold_h < float(min_median_hold_h))
        high_churn = (not math.isfinite(trades_per_day)) or (trades_per_day > float(max_churn_trades_per_day))
        is_hft_or_mm = bool(low_hold or high_churn or tagged_mm)
        if n < int(min_closed_trades):
            reasons.append("insufficient_trades")
        if low_hold:
            reasons.append("low_hold_time")
        if high_churn:
            reasons.append("high_churn")
        if tagged_mm:
            reasons.append("mm_hlp_tag")

        eligible = bool((n >= int(min_closed_trades)) and (not is_hft_or_mm))
        if eligible:
            shrink = float(n) / (float(n) + max(0.0, float(shrinkage_k)))
            clipped_sr = max(-5.0, min(5.0, ewma_sharpe))
            log_pf = math.log(max(profit_factor, 1e-3))
            skill_score = shrink * (0.65 * clipped_sr + 0.35 * log_pf)
        else:
            skill_score = 0.0

        rows.append(
            {
                "wallet": wallet,
                "n_closed_trades": int(n),
                "median_hold_h": _finite(median_hold_h, 0.0),
                "trades_per_day": _finite(trades_per_day, 0.0),
                "ewma_sharpe": _finite(ewma_sharpe, 0.0),
                "profit_factor": _finite(profit_factor, 0.0),
                "win_rate": _finite(win_rate, 0.0),
                "total_pnl_usd": _finite(total_pnl_usd, 0.0),
                "median_notional_usd": _finite(median_notional_usd, 0.0),
                "skill_score": _finite(skill_score, 0.0),
                "eligible": eligible,
                "is_hft_or_mm": is_hft_or_mm,
                "top_decile": False,
                "reject_reason": "|".join(reasons),
            }
        )

    if not rows:
        return _empty_wallet_scores()

    out = pd.DataFrame(rows)
    # Deterministic sort: eligible first, highest skill_score first, wallet asc tie-breaker
    out = out.sort_values(
        by=["eligible", "skill_score", "wallet"],
        ascending=[False, False, True],
        kind="mergesort",
    ).set_index("wallet")

    # Assign causal Top-Decile Smart-Money mask among eligible wallets with positive skill
    elig_idx = out.index[out["eligible"]]
    n_elig = len(elig_idx)
    if n_elig > 0 and float(top_decile_frac) > 0.0:
        n_top = max(1, int(math.ceil(float(top_decile_frac) * n_elig)))
        candidates = elig_idx[:n_top]
        qualified = [w for w in candidates if float(out.at[w, "skill_score"]) > float(min_skill_score)]
        if qualified:
            out.loc[qualified, "top_decile"] = True

    return out[list(WALLET_SCORE_COLUMNS)]


def score_wallets_causal(
    wallet_trades_df: pd.DataFrame,
    as_of_ts: Any,
    min_closed_trades: int = 10,
    min_median_hold_h: float = 2.0,
    max_churn_trades_per_day: float = 40.0,
    *,
    ewma_halflife_trades: float = 15.0,
    top_decile_frac: float = 0.10,
    min_skill_score: float = 0.0,
    shrinkage_k: float = 10.0,
) -> pd.DataFrame:
    """Score wallets strictly causally on closed trades with `exit_ts <= as_of_ts`.

    Guarantees:
      - Zero lookahead: any closed trade with `exit_ts > as_of_ts` (or `avail_ts > as_of_ts`
        when `avail_ts` is supplied) is strictly invisible.
      - Zero survivorship / future-selection bias: wallets appearing only after `as_of_ts`
        are absent from the returned table.
      - Excludes HFT / market-maker / HLP wash-churn wallets via `min_median_hold_h`,
        `max_churn_trades_per_day`, and optional `is_mm_or_hlp` / `wallet_type` tags.
      - Deterministic, finite, JSON-safe columns and `top_decile` boolean mask.
    """
    if wallet_trades_df is None or len(wallet_trades_df) == 0:
        return _empty_wallet_scores()

    cutoff = _to_utc_naive_ts(as_of_ts)
    if pd.isna(cutoff):
        raise ValueError(f"Invalid as_of_ts: {as_of_ts!r}")

    wallet_col = _pick_col(wallet_trades_df, ("wallet", "address", "trader"))
    exit_col = _pick_col(wallet_trades_df, ("exit_ts", "close_ts", "ts", "time"))
    if wallet_col is None or exit_col is None:
        raise ValueError("wallet_trades_df must contain 'wallet' (or 'address') and 'exit_ts' columns")

    entry_col = _pick_col(wallet_trades_df, ("entry_ts", "open_ts"))
    avail_col = _pick_col(wallet_trades_df, ("avail_ts", "recv_ts", "ingested_ts"))
    hold_col = _pick_col(wallet_trades_df, ("hold_h", "holding_hours", "hold_hours"))
    ret_col = _pick_col(wallet_trades_df, ("return_pct", "trade_ret", "ret"))
    pnl_col = _pick_col(wallet_trades_df, ("pnl_usd", "closed_pnl", "pnl"))
    notional_col = _pick_col(wallet_trades_df, ("notional_usd", "notional", "entry_notional_usd"))
    mm_col = _pick_col(wallet_trades_df, ("is_mm_or_hlp", "is_hlp", "is_mm"))
    wtype_col = _pick_col(wallet_trades_df, ("wallet_type", "role", "tag"))

    exit_ts = _to_utc_naive_series(wallet_trades_df[exit_col])
    mask = exit_ts.notna() & (exit_ts <= cutoff)

    if avail_col is not None:
        avail_ts = _to_utc_naive_series(wallet_trades_df[avail_col])
        mask = mask & avail_ts.notna() & (avail_ts <= cutoff)

    if entry_col is not None:
        entry_ts = _to_utc_naive_series(wallet_trades_df[entry_col])
        valid_entry = entry_ts.isna() | (entry_ts <= exit_ts)
        mask = mask & valid_entry
    else:
        entry_ts = None

    if not bool(mask.any()):
        return _empty_wallet_scores()

    sub = wallet_trades_df.loc[mask]
    exit_sub = exit_ts.loc[mask]
    entry_sub = entry_ts.loc[mask] if entry_ts is not None else exit_sub

    wallets = sub[wallet_col].astype(str).to_numpy()
    exit_ns_arr = exit_sub.astype("int64").to_numpy()
    entry_filled = entry_sub.fillna(exit_sub)
    entry_ns_arr = entry_filled.astype("int64").to_numpy()

    if hold_col is not None:
        hold_vals = pd.to_numeric(sub[hold_col], errors="coerce").to_numpy(dtype=float)
    else:
        hold_vals = np.full(len(sub), np.nan, dtype=float)
    computed_hold = (exit_ns_arr - entry_ns_arr).astype(np.float64) / (3600.0 * 1e9)
    has_explicit_entry = (entry_ts is not None)
    if has_explicit_entry:
        entry_present = entry_sub.notna().to_numpy()
        hold_arr = np.where(
            np.isfinite(hold_vals) & (hold_vals >= 0.0),
            hold_vals,
            np.where(entry_present & (computed_hold >= 0.0), computed_hold, np.nan),
        )
    else:
        hold_arr = np.where(np.isfinite(hold_vals) & (hold_vals >= 0.0), hold_vals, np.nan)

    pnl_arr = (
        pd.to_numeric(sub[pnl_col], errors="coerce").fillna(0.0).to_numpy(dtype=float)
        if pnl_col is not None
        else np.zeros(len(sub), dtype=float)
    )
    notional_arr = (
        pd.to_numeric(sub[notional_col], errors="coerce").abs().to_numpy(dtype=float)
        if notional_col is not None
        else np.full(len(sub), np.nan, dtype=float)
    )
    if ret_col is not None:
        ret_raw = pd.to_numeric(sub[ret_col], errors="coerce").to_numpy(dtype=float)
    else:
        ret_raw = np.full(len(sub), np.nan, dtype=float)

    # Fallback return derivation strictly from causal row data (no cross-wallet future scale)
    with np.errstate(divide="ignore", invalid="ignore"):
        derived_ret = np.where(
            np.isfinite(notional_arr) & (notional_arr > 0.0),
            pnl_arr / notional_arr,
            np.nan,
        )
    ret_arr = np.where(np.isfinite(ret_raw), ret_raw, derived_ret)

    # If still NaN (only pnl_usd provided with no notional/return_pct), scale per-wallet causally later
    mm_arr = np.zeros(len(sub), dtype=bool)
    if mm_col is not None:
        mm_arr |= _series_to_bool_array(sub[mm_col])
    if wtype_col is not None:
        wt_low = sub[wtype_col].fillna("").astype(str).str.strip().str.lower()
        mm_arr |= wt_low.isin({"mm", "hft", "hlp", "market_maker", "wash"}).to_numpy()

    wallet_records: Dict[str, List[Tuple[int, int, float, float, float, float, bool]]] = {}
    for i in range(len(sub)):
        w_id = wallets[i]
        r_i = float(ret_arr[i])
        p_i = float(pnl_arr[i])
        n_i = float(notional_arr[i]) if math.isfinite(float(notional_arr[i])) else 0.0
        h_i = float(hold_arr[i])
        if not math.isfinite(r_i):
            r_i = math.copysign(min(abs(p_i) / 1000.0, 5.0), p_i) if p_i != 0.0 else 0.0
        wallet_records.setdefault(w_id, []).append(
            (int(exit_ns_arr[i]), int(entry_ns_arr[i]), h_i, r_i, p_i, n_i, bool(mm_arr[i]))
        )

    return _score_wallet_records_dict(
        wallet_records,
        min_closed_trades=min_closed_trades,
        min_median_hold_h=min_median_hold_h,
        max_churn_trades_per_day=max_churn_trades_per_day,
        ewma_halflife_trades=ewma_halflife_trades,
        top_decile_frac=top_decile_frac,
        min_skill_score=min_skill_score,
        shrinkage_k=shrinkage_k,
    )


# -------------------------------------------------------------------------------------- 2. Leveraged Liquidation-Cluster Magnet Map
def _tier_liq_offset(leverage: float, margin_mode: str, cross_margin_buffer: float) -> float:
    """Hyperliquid isolated/cross liquidation fractional distance from entry price."""
    lev = float(leverage)
    if not (math.isfinite(lev) and lev > 1.0):
        raise ValueError(f"Each leverage tier must be finite and > 1.0; got {leverage!r}")
    mmr = min(0.5 / lev, 0.025)
    base_offset = max(1e-6, (1.0 / lev) - mmr)
    if margin_mode == "cross":
        return min(0.95, base_offset * (1.0 + max(0.0, float(cross_margin_buffer))))
    return min(0.95, base_offset)


def _normalize_open_positions(
    open_positions: Union[pd.DataFrame, Iterable[Mapping[str, Any]], None],
) -> List[Dict[str, Any]]:
    """Accept DataFrame or iterable of dicts and normalize into clean position rows."""
    if open_positions is None:
        return []
    if isinstance(open_positions, pd.DataFrame):
        if open_positions.empty:
            return []
        raw_rows = open_positions.to_dict(orient="records")
    else:
        raw_rows = [dict(r) for r in open_positions]

    out: List[Dict[str, Any]] = []
    for row in raw_rows:
        coin = row.get("coin") or row.get("symbol")
        if coin is None:
            continue
        coin_s = str(coin)
        entry_val = row.get("entry_price")
        if entry_val is None:
            entry_val = row.get("entry_px")
        if entry_val is None:
            entry_val = row.get("avg_entry_px")
        entry_px = _finite(entry_val, 0.0)
        if entry_px <= 0.0:
            continue

        # Resolve signed direction and USD notional / base size
        side_raw = row.get("side")
        side_sign = _parse_side_sign(side_raw) if side_raw is not None else 0

        notional_raw = row.get("notional_usd")
        if notional_raw is None:
            notional_raw = row.get("notional")
        size_raw = row.get("size")
        if size_raw is None:
            size_raw = row.get("sz")
        if size_raw is None:
            size_raw = row.get("pos_sz")

        notional_usd: Optional[float] = None
        base_size: Optional[float] = None
        if notional_raw is not None:
            nv = _finite(notional_raw, 0.0)
            if side_sign == 0 and nv != 0.0:
                side_sign = 1 if nv > 0.0 else -1
            notional_usd = abs(nv)
        if size_raw is not None:
            sv = _finite(size_raw, 0.0)
            if side_sign == 0 and sv != 0.0:
                side_sign = 1 if sv > 0.0 else -1
            base_size = abs(sv)

        if side_sign == 0:
            continue
        if (notional_usd is None or notional_usd <= 0.0) and (base_size is None or base_size <= 0.0):
            continue

        lev_raw = row.get("leverage")
        explicit_lev = _finite(lev_raw, 0.0) if lev_raw is not None else 0.0
        row_margin = row.get("margin_mode")
        out.append(
            {
                "coin": coin_s,
                "side": int(side_sign),
                "entry_price": float(entry_px),
                "notional_usd": notional_usd,
                "base_size": base_size,
                "leverage": explicit_lev if explicit_lev > 1.0 else None,
                "margin_mode": str(row_margin).strip().lower() if row_margin in {"isolated", "cross"} else None,
            }
        )
    return out


def compute_liquidation_clusters(
    open_positions: Union[pd.DataFrame, Iterable[Mapping[str, Any]], None],
    mark_prices: Union[Mapping[str, float], pd.Series],
    leverage_tiers: Sequence[float] = (5.0, 10.0, 20.0, 50.0),
    bin_pct: float = 0.01,
    *,
    tier_weights: Optional[Sequence[float]] = None,
    margin_mode: str = "isolated",
    cross_margin_buffer: float = 0.25,
    top_n_magnets: int = 5,
    gravity_scale_pct: float = 0.05,
) -> Dict[str, Any]:
    """Compute binned long & short estimated liquidation USD clusters above and below mark price.

    Strict Invariants:
      - Every estimated long liquidation cluster lies STRICTLY BELOW `mark_price` (`price_mid < mark_price`).
      - Every estimated short liquidation cluster lies STRICTLY ABOVE `mark_price` (`price_mid > mark_price`).
      - Output dictionary is 100% JSON-safe (strictly finite floats, no NaN/Inf), ready for both
        strategy overlays and APEX Terminal chart widgets.

    Returns:
      Dict with keys:
        - `coins`: mapping `coin -> {mark_price, bin_pct, long_clusters, short_clusters,
          top_magnets, top_long_magnet, top_short_magnet, nearest_long_cluster_bp,
          nearest_short_cluster_bp, nearest_cluster_distance_bp, total_long_liq_usd,
          total_short_liq_usd, liq_imbalance_ratio, long_to_short_ratio, net_magnet_pull,
          stop_hunt_exhaustion_bands}`
        - `summary`: portfolio-level aggregate totals and overall `liq_imbalance_ratio`.
    """
    bp = float(bin_pct)
    if not (math.isfinite(bp) and bp > 0.0):
        raise ValueError(f"bin_pct must be finite and > 0; got {bin_pct!r}")
    if margin_mode not in {"isolated", "cross"}:
        raise ValueError(f"margin_mode must be 'isolated' or 'cross'; got {margin_mode!r}")

    tiers = tuple(float(x) for x in leverage_tiers)
    if len(tiers) == 0:
        raise ValueError("leverage_tiers must contain at least one leverage tier > 1.0")
    for lev in tiers:
        _tier_liq_offset(lev, margin_mode, cross_margin_buffer)

    if tier_weights is not None:
        tw = [float(x) for x in tier_weights]
        if len(tw) != len(tiers) or any((not math.isfinite(x) or x < 0.0) for x in tw) or sum(tw) <= 0.0:
            raise ValueError("tier_weights must match leverage_tiers length with non-negative finite sum > 0")
        tw_sum = sum(tw)
        base_tw = tuple(x / tw_sum for x in tw)
    else:
        base_tw = tuple(1.0 / len(tiers) for _ in tiers)

    marks_map: Dict[str, float] = {}
    if isinstance(mark_prices, pd.Series):
        for k, v in mark_prices.items():
            fv = _finite(v, 0.0)
            if fv > 0.0:
                marks_map[str(k)] = fv
    elif isinstance(mark_prices, Mapping):
        for k, v in mark_prices.items():
            fv = _finite(v, 0.0)
            if fv > 0.0:
                marks_map[str(k)] = fv
    else:
        raise TypeError(f"mark_prices must be a dict/Mapping or pandas Series; got {type(mark_prices).__name__}")

    positions = _normalize_open_positions(open_positions)
    pos_by_coin: Dict[str, List[Dict[str, Any]]] = {}
    for pos in positions:
        if pos["coin"] in marks_map:
            pos_by_coin.setdefault(pos["coin"], []).append(pos)

    d_scale = max(1e-4, float(gravity_scale_pct))
    coins_out: Dict[str, Any] = {}
    grand_long_usd = 0.0
    grand_short_usd = 0.0

    for coin in sorted(marks_map.keys()):
        mark = marks_map[coin]
        long_bins: Dict[int, Dict[str, Any]] = {}
        short_bins: Dict[int, Dict[str, Any]] = {}

        for pos in pos_by_coin.get(coin, ()):
            side = pos["side"]
            entry_px = pos["entry_price"]
            pos_usd = (
                float(pos["notional_usd"])
                if (pos["notional_usd"] is not None and pos["notional_usd"] > 0.0)
                else float(pos["base_size"]) * mark
            )
            if not (math.isfinite(pos_usd) and pos_usd > 0.0):
                continue
            mode = pos["margin_mode"] or margin_mode

            if pos["leverage"] is not None:
                cand_tiers = ((float(pos["leverage"]), 1.0),)
            else:
                cand_tiers = tuple(zip(tiers, base_tw))

            surviving: List[Tuple[float, float, float]] = []
            for lev, w_t in cand_tiers:
                off = _tier_liq_offset(lev, mode, cross_margin_buffer)
                liq_px = entry_px * (1.0 - off) if side > 0 else entry_px * (1.0 + off)
                if side > 0:
                    if 0.0 < liq_px < mark * (1.0 - 1e-9):
                        surviving.append((lev, w_t, liq_px))
                else:
                    if liq_px > mark * (1.0 + 1e-9):
                        surviving.append((lev, w_t, liq_px))

            # Under cross margin, an open deeply-underwater position still carries a surviving buffer
            # strictly on its mark-side rather than being dropped.
            if not surviving and mode == "cross":
                fallback_off = max(bp, 0.02)
                fb_px = mark * (1.0 - fallback_off) if side > 0 else mark * (1.0 + fallback_off)
                surviving.append((float(min(tiers)), 1.0, fb_px))

            if not surviving:
                continue

            surv_w_sum = sum(w_t for _, w_t, _ in surviving)
            if surv_w_sum <= 0.0:
                continue

            for lev, w_t, liq_px in surviving:
                alloc_usd = pos_usd * (w_t / surv_w_sum)
                if side > 0:
                    dist_frac = (mark - liq_px) / mark
                    k_bin = int(math.floor(max(0.0, dist_frac - 1e-12) / bp))
                    target_bins = long_bins
                else:
                    dist_frac = (liq_px - mark) / mark
                    k_bin = int(math.floor(max(0.0, dist_frac - 1e-12) / bp))
                    target_bins = short_bins

                entry = target_bins.get(k_bin)
                if entry is None:
                    entry = {"liq_usd": 0.0, "tier_usd": {}}
                    target_bins[k_bin] = entry
                entry["liq_usd"] += alloc_usd
                t_key = f"{lev:g}x"
                entry["tier_usd"][t_key] = entry["tier_usd"].get(t_key, 0.0) + alloc_usd

        def _materialize_bins(bin_map: Dict[int, Dict[str, Any]], side_label: str) -> List[Dict[str, Any]]:
            items: List[Dict[str, Any]] = []
            for k_bin in sorted(bin_map.keys()):
                rec = bin_map[k_bin]
                usd = float(rec["liq_usd"])
                if usd <= 0.0:
                    continue
                if side_label == "long":
                    price_high = mark * max(0.0, 1.0 - k_bin * bp)
                    price_low = mark * max(0.0, 1.0 - (k_bin + 1) * bp)
                    price_mid = 0.5 * (price_low + price_high)
                    # Guarantee strict < mark_price even under float rounding
                    if price_mid >= mark:
                        price_mid = mark * (1.0 - 0.5 * bp)
                    dist_pct = (mark - price_mid) / mark
                    signed_bp = -dist_pct * 10_000.0
                else:
                    price_low = mark * (1.0 + k_bin * bp)
                    price_high = mark * (1.0 + (k_bin + 1) * bp)
                    price_mid = 0.5 * (price_low + price_high)
                    if price_mid <= mark:
                        price_mid = mark * (1.0 + 0.5 * bp)
                    dist_pct = (price_mid - mark) / mark
                    signed_bp = dist_pct * 10_000.0

                dist_bp = dist_pct * 10_000.0
                gravity = usd / (1.0 + (dist_pct / d_scale) ** 2)
                items.append(
                    {
                        "bin_index": int(k_bin),
                        "side": side_label,
                        "price_low": round(price_low, 8),
                        "price_mid": round(price_mid, 8),
                        "price_high": round(price_high, 8),
                        "distance_bp": round(dist_bp, 2),
                        "signed_distance_bp": round(signed_bp, 2),
                        "liq_usd": round(usd, 2),
                        "gravity_score": round(gravity, 4),
                        "leverage_breakdown": {k: round(v, 2) for k, v in sorted(rec["tier_usd"].items())},
                    }
                )
            return items

        long_clusters = _materialize_bins(long_bins, "long")
        short_clusters = _materialize_bins(short_bins, "short")

        total_long_usd = float(sum(c["liq_usd"] for c in long_clusters))
        total_short_usd = float(sum(c["liq_usd"] for c in short_clusters))
        grand_long_usd += total_long_usd
        grand_short_usd += total_short_usd

        denom_usd = total_long_usd + total_short_usd
        liq_imbalance_ratio = (
            (total_short_usd - total_long_usd) / denom_usd if denom_usd > 0.0 else 0.0
        )
        if total_short_usd > 0.0:
            long_to_short_ratio = min(100.0, total_long_usd / total_short_usd)
        elif total_long_usd > 0.0:
            long_to_short_ratio = 100.0
        else:
            long_to_short_ratio = 0.0

        grav_long = float(sum(c["gravity_score"] for c in long_clusters))
        grav_short = float(sum(c["gravity_score"] for c in short_clusters))
        grav_denom = grav_long + grav_short
        net_magnet_pull = (grav_short - grav_long) / grav_denom if grav_denom > 0.0 else 0.0

        nearest_long_bp = float(long_clusters[0]["distance_bp"]) if long_clusters else None
        nearest_short_bp = float(short_clusters[0]["distance_bp"]) if short_clusters else None
        nearest_candidates = [x for x in (nearest_long_bp, nearest_short_bp) if x is not None]
        nearest_cluster_bp = float(min(nearest_candidates)) if nearest_candidates else None

        all_clusters = long_clusters + short_clusters
        all_clusters_ranked = sorted(
            all_clusters,
            key=lambda c: (-c["gravity_score"], -c["liq_usd"], c["distance_bp"], c["side"]),
        )
        top_magnets = all_clusters_ranked[: max(1, int(top_n_magnets))]
        top_long = (
            max(long_clusters, key=lambda c: (c["gravity_score"], c["liq_usd"], -c["distance_bp"]))
            if long_clusters
            else None
        )
        top_short = (
            max(short_clusters, key=lambda c: (c["gravity_score"], c["liq_usd"], -c["distance_bp"]))
            if short_clusters
            else None
        )

        # Stop-hunt exhaustion bands: outer edge immediately past each side's densest magnet pool
        lower_exh_px = float(top_long["price_low"]) if top_long is not None else None
        upper_exh_px = float(top_short["price_high"]) if top_short is not None else None
        lower_exh_bp = (
            round(((mark - lower_exh_px) / mark) * 10_000.0, 2) if lower_exh_px is not None else None
        )
        upper_exh_bp = (
            round(((upper_exh_px - mark) / mark) * 10_000.0, 2) if upper_exh_px is not None else None
        )

        coins_out[coin] = {
            "mark_price": round(mark, 8),
            "bin_pct": bp,
            "long_clusters": long_clusters,
            "short_clusters": short_clusters,
            "top_magnets": top_magnets,
            "top_long_magnet": top_long,
            "top_short_magnet": top_short,
            "nearest_long_cluster_bp": nearest_long_bp,
            "nearest_short_cluster_bp": nearest_short_bp,
            "nearest_cluster_distance_bp": nearest_cluster_bp,
            "total_long_liq_usd": round(total_long_usd, 2),
            "total_short_liq_usd": round(total_short_usd, 2),
            "liq_imbalance_ratio": round(liq_imbalance_ratio, 6),
            "long_to_short_ratio": round(long_to_short_ratio, 6),
            "net_magnet_pull": round(net_magnet_pull, 6),
            "stop_hunt_exhaustion_bands": {
                "lower_exhaustion_px": lower_exh_px,
                "upper_exhaustion_px": upper_exh_px,
                "lower_exhaustion_bp": lower_exh_bp,
                "upper_exhaustion_bp": upper_exh_bp,
            },
        }

    grand_denom = grand_long_usd + grand_short_usd
    grand_imb = (grand_short_usd - grand_long_usd) / grand_denom if grand_denom > 0.0 else 0.0

    return _json_safe(
        {
            "coins": coins_out,
            "summary": {
                "n_coins": len(coins_out),
                "total_long_liq_usd": round(grand_long_usd, 2),
                "total_short_liq_usd": round(grand_short_usd, 2),
                "liq_imbalance_ratio": round(grand_imb, 6),
                "leverage_tiers": list(tiers),
                "bin_pct": bp,
                "margin_mode": margin_mode,
            },
        }
    )


# -------------------------------------------------------------------------------------- 3. Causal Fill Ingestion & Signal Engine
def _prepare_causal_fills(
    wallet_fills_df: Optional[pd.DataFrame],
    *,
    ingestion_lag_h: float,
) -> List[Tuple[int, int, str, str, float, float, float, Optional[float], bool, Optional[str]]]:
    """Normalize raw Hyperliquid wallet fills into deterministically sorted causal events.

    Tuple layout:
      (avail_ns, ts_ns, wallet, coin, signed_sz, px, fee_usd, explicit_closed_pnl, is_mm_tag, tid)
    """
    if wallet_fills_df is None or len(wallet_fills_df) == 0:
        return []

    wallet_col = _pick_col(wallet_fills_df, ("wallet", "address", "trader"))
    coin_col = _pick_col(wallet_fills_df, ("coin", "symbol"))
    ts_col = _pick_col(wallet_fills_df, ("ts", "fill_ts", "time", "timestamp"))
    sz_col = _pick_col(wallet_fills_df, ("sz", "size", "qty", "signed_sz"))
    px_col = _pick_col(wallet_fills_df, ("px", "price", "fill_px"))
    if any(c is None for c in (wallet_col, coin_col, ts_col, sz_col, px_col)):
        raise ValueError(
            "wallet_fills_df must contain wallet/address, coin/symbol, ts/time, sz/size, and px/price columns"
        )

    side_col = _pick_col(wallet_fills_df, ("side", "dir"))
    avail_col = _pick_col(wallet_fills_df, ("avail_ts", "recv_ts", "ingested_ts"))
    fee_col = _pick_col(wallet_fills_df, ("fee_usd", "fee"))
    cpnl_col = _pick_col(wallet_fills_df, ("closed_pnl", "closedPnl", "pnl_usd"))
    mm_col = _pick_col(wallet_fills_df, ("is_mm_or_hlp", "is_hlp", "is_mm"))
    wtype_col = _pick_col(wallet_fills_df, ("wallet_type", "role", "tag"))
    tid_col = _pick_col(wallet_fills_df, ("tid", "fill_id", "hash"))

    ts_ser = _to_utc_naive_series(wallet_fills_df[ts_col])
    if avail_col is not None:
        avail_raw = _to_utc_naive_series(wallet_fills_df[avail_col])
        # Never allow avail_ts before the fill's own event timestamp ts
        avail_ser = avail_raw.where(avail_raw >= ts_ser, ts_ser)
    else:
        avail_ser = ts_ser + pd.Timedelta(hours=float(ingestion_lag_h))

    wallets = wallet_fills_df[wallet_col].astype(str).to_numpy()
    coins = wallet_fills_df[coin_col].astype(str).to_numpy()
    sz_vals = pd.to_numeric(wallet_fills_df[sz_col], errors="coerce").to_numpy(dtype=float)
    px_vals = pd.to_numeric(wallet_fills_df[px_col], errors="coerce").to_numpy(dtype=float)
    side_vals = wallet_fills_df[side_col].to_numpy() if side_col is not None else None
    fee_vals = (
        pd.to_numeric(wallet_fills_df[fee_col], errors="coerce").fillna(0.0).to_numpy(dtype=float)
        if fee_col is not None
        else np.zeros(len(wallet_fills_df), dtype=float)
    )
    cpnl_vals = (
        pd.to_numeric(wallet_fills_df[cpnl_col], errors="coerce").to_numpy(dtype=float)
        if cpnl_col is not None
        else np.full(len(wallet_fills_df), np.nan, dtype=float)
    )
    mm_vals = np.zeros(len(wallet_fills_df), dtype=bool)
    if mm_col is not None:
        mm_vals |= _series_to_bool_array(wallet_fills_df[mm_col])
    if wtype_col is not None:
        wt_low = wallet_fills_df[wtype_col].fillna("").astype(str).str.strip().str.lower()
        mm_vals |= wt_low.isin({"mm", "hft", "hlp", "market_maker", "wash"}).to_numpy()
    tid_vals = wallet_fills_df[tid_col].to_numpy() if tid_col is not None else None

    ts_valid = ts_ser.notna().to_numpy()
    avail_valid = avail_ser.notna().to_numpy()
    ts_ns_arr = ts_ser.fillna(pd.Timestamp(0)).astype("int64").to_numpy()
    avail_ns_arr = avail_ser.fillna(pd.Timestamp(0)).astype("int64").to_numpy()

    events: List[Tuple[int, int, str, str, float, float, float, Optional[float], bool, Optional[str]]] = []
    for i in range(len(wallet_fills_df)):
        if not (ts_valid[i] and avail_valid[i]):
            continue
        sz = float(sz_vals[i])
        px = float(px_vals[i])
        if not (math.isfinite(sz) and sz != 0.0 and math.isfinite(px) and px > 0.0):
            continue
        if side_vals is not None:
            sgn = _parse_side_sign(side_vals[i])
            if sgn == 0:
                sgn = 1 if sz > 0.0 else -1
            signed_sz = float(sgn) * abs(sz)
        else:
            signed_sz = sz

        fee_i = max(0.0, _finite(fee_vals[i], 0.0))
        cp_raw = float(cpnl_vals[i])
        explicit_cpnl = cp_raw if math.isfinite(cp_raw) else None
        tid_i: Optional[str] = None
        if tid_vals is not None and not pd.isna(tid_vals[i]):
            tid_s = str(tid_vals[i]).strip()
            if tid_s:
                tid_i = tid_s
        events.append(
            (
                int(avail_ns_arr[i]),
                int(ts_ns_arr[i]),
                wallets[i],
                coins[i],
                signed_sz,
                px,
                fee_i,
                explicit_cpnl,
                bool(mm_vals[i]),
                tid_i,
            )
        )

    # Deterministic total order invariant to input row shuffling
    events.sort(key=lambda e: (e[0], e[1], e[2], e[3], e[4], e[5], e[9] or ""))
    return events


def _apply_fill_to_ledger(
    pos_state: Dict[Tuple[str, str], Tuple[float, float, int]],
    closed_records: Dict[str, List[Tuple[int, int, float, float, float, float, bool]]],
    event: Tuple[int, int, str, str, float, float, float, Optional[float], bool, Optional[str]],
) -> bool:
    """Incrementally update (wallet, coin) position ledger from one causal fill.

    Returns True if a closed trade was realized on this fill.
    """
    _, ts_ns, wallet, coin, signed_sz, px, fee_usd, explicit_cpnl, is_mm_tag, _ = event
    key = (wallet, coin)
    cur_sz, avg_px, open_ns = pos_state.get(key, (0.0, 0.0, ts_ns))
    closed_any = False

    if abs(cur_sz) <= 1e-12 or (cur_sz > 0.0 and signed_sz > 0.0) or (cur_sz < 0.0 and signed_sz < 0.0):
        # Opening or adding to existing direction
        abs_cur = abs(cur_sz)
        abs_add = abs(signed_sz)
        new_abs = abs_cur + abs_add
        new_avg = ((abs_cur * avg_px) + (abs_add * px)) / new_abs if new_abs > 0.0 else px
        new_open_ns = ts_ns if abs_cur <= 1e-12 else open_ns
        pos_state[key] = (cur_sz + signed_sz, new_avg, new_open_ns)
        return False

    # Reducing, closing, or flipping an existing position
    abs_cur = abs(cur_sz)
    abs_fill = abs(signed_sz)
    closed_qty = min(abs_cur, abs_fill)
    pos_sign = 1.0 if cur_sz > 0.0 else -1.0
    closed_notional = closed_qty * avg_px
    fee_alloc = fee_usd * (closed_qty / abs_fill) if abs_fill > 0.0 else 0.0

    if explicit_cpnl is not None:
        realized_pnl = explicit_cpnl
    else:
        realized_pnl = pos_sign * closed_qty * (px - avg_px) - fee_alloc

    trade_ret = realized_pnl / closed_notional if closed_notional > 1e-12 else 0.0
    hold_h = max(0.0, float(ts_ns - open_ns) / (3600.0 * 1e9))
    closed_records.setdefault(wallet, []).append(
        (ts_ns, open_ns, hold_h, trade_ret, realized_pnl, closed_notional, is_mm_tag)
    )
    closed_any = True

    rem_sz = cur_sz + signed_sz
    if abs(rem_sz) <= 1e-12:
        pos_state.pop(key, None)
    elif (rem_sz > 0.0) == (cur_sz > 0.0):
        # Partial close: retain original average entry price & open timestamp
        pos_state[key] = (rem_sz, avg_px, open_ns)
    else:
        # Flipped through zero: new residual leg starts at this fill's price & timestamp
        pos_state[key] = (rem_sz, px, ts_ns)

    return closed_any


def reconstruct_closed_trades_causal(
    wallet_fills_df: Optional[pd.DataFrame],
    as_of_ts: Optional[Any] = None,
    *,
    ingestion_lag_h: float = 0.0,
) -> pd.DataFrame:
    """Reconstruct strictly causal closed trades from raw wallet fills up to `as_of_ts`."""
    cols = ["wallet", "entry_ts", "exit_ts", "hold_h", "return_pct", "pnl_usd", "notional_usd", "is_mm_or_hlp"]
    events = _prepare_causal_fills(wallet_fills_df, ingestion_lag_h=ingestion_lag_h)
    if not events:
        return pd.DataFrame(columns=cols)

    cutoff_ns: Optional[int] = None
    if as_of_ts is not None:
        c_ts = _to_utc_naive_ts(as_of_ts)
        if pd.isna(c_ts):
            raise ValueError(f"Invalid as_of_ts: {as_of_ts!r}")
        cutoff_ns = int(c_ts.value)

    pos_state: Dict[Tuple[str, str], Tuple[float, float, int]] = {}
    closed_records: Dict[str, List[Tuple[int, int, float, float, float, float, bool]]] = {}
    seen_tids: set[str] = set()

    for ev in events:
        avail_ns, _, _, _, _, _, _, _, _, tid = ev
        if cutoff_ns is not None and avail_ns > cutoff_ns:
            break
        if tid is not None:
            if tid in seen_tids:
                continue
            seen_tids.add(tid)
        _apply_fill_to_ledger(pos_state, closed_records, ev)

    rows: List[Dict[str, Any]] = []
    for wallet in sorted(closed_records.keys()):
        for exit_ns, entry_ns, hold_h, ret, pnl_usd, notional_usd, is_mm in closed_records[wallet]:
            rows.append(
                {
                    "wallet": wallet,
                    "entry_ts": pd.Timestamp(entry_ns),
                    "exit_ts": pd.Timestamp(exit_ns),
                    "hold_h": hold_h,
                    "return_pct": ret,
                    "pnl_usd": pnl_usd,
                    "notional_usd": notional_usd,
                    "is_mm_or_hlp": is_mm,
                }
            )
    if not rows:
        return pd.DataFrame(columns=cols)
    return pd.DataFrame(rows).sort_values(["exit_ts", "wallet"]).reset_index(drop=True)


def _project_bounded_weights(
    raw_u: np.ndarray,
    alive: np.ndarray,
    *,
    dollar_neutral: bool,
    max_coin: float,
    max_gross: float,
) -> np.ndarray:
    """Project raw coin scores onto bounded `[ -max_coin, +max_coin ]` with `gross <= max_gross`
    and exact dollar neutrality (`sum == 0`) when `dollar_neutral=True`.
    """
    n = len(raw_u)
    out = np.zeros(n, dtype=float)
    alive_idx = np.flatnonzero(alive)
    if len(alive_idx) == 0:
        return out

    u = np.where(alive & np.isfinite(raw_u), raw_u, 0.0)
    if not np.any(np.abs(u) > 1e-15):
        return out

    if dollar_neutral:
        if len(alive_idx) < 2:
            # Cannot be dollar-neutral on a single alive asset without staying flat
            return out
        mean_alive = float(np.mean(u[alive_idx]))
        u_dm = np.zeros(n, dtype=float)
        u_dm[alive_idx] = u[alive_idx] - mean_alive
        w_pos = np.minimum(np.maximum(u_dm, 0.0), max_coin)
        w_neg = np.minimum(np.maximum(-u_dm, 0.0), max_coin)
        long_sum = float(np.sum(w_pos))
        short_sum = float(np.sum(w_neg))
        budget = min(long_sum, short_sum, 0.5 * max_gross)
        if budget <= 1e-15:
            return out
        out = w_pos * (budget / long_sum) - w_neg * (budget / short_sum)
        return out

    # Non-dollar-neutral directional mode (still strictly capped at max_coin & max_gross)
    w_cap = np.clip(u, -max_coin, max_coin)
    gross = float(np.sum(np.abs(w_cap)))
    if gross > max_gross and gross > 0.0:
        w_cap = w_cap * (max_gross / gross)
    return w_cap


def generate_whale_flow_signals_causal(
    prices_df: pd.DataFrame,
    wallet_fills_df: Optional[pd.DataFrame],
    funding_df: Optional[pd.DataFrame] = None,
    config: Optional[Union[WhaleFlowConfig, Mapping[str, Any]]] = None,
) -> WhaleFlowSignals:
    """Strictly causal bar-by-bar Smart-Money whale/vault flow signal and weight generator.

    Causality guarantees:
      - At every bar `t`, consumes ONLY wallet fills with `effective_avail_ts <= t` (and `ts <= t`).
      - Scores wallets strictly on closed trades realized `<= t` via `score_wallets_causal` rules.
      - Uses strictly lagged trailing windows `[t - W .. t - 1]` for funding baselines and causal
        trailing windows `<= t` for volatility budgets.
      - Enforces exact dollar neutrality (`sum(w) == 0` when `dollar_neutral=True` and >= 2 alive coins)
        and strict mainnet pilot exposure caps (`|w_i| <= max_coin`, `sum(|w_i|) <= max_gross`).
    """
    if not isinstance(prices_df, pd.DataFrame):
        raise TypeError(f"prices_df must be a pandas DataFrame; got {type(prices_df).__name__}")

    cfg = _resolve_config(config)
    orig_index = prices_df.index
    coins = list(prices_df.columns)
    n_bars, n_coins = prices_df.shape

    if n_bars == 0 or n_coins == 0:
        empty_f = pd.DataFrame(index=orig_index, columns=coins, dtype=float)
        return WhaleFlowSignals(
            weights=empty_f,
            raw_flow=empty_f.copy(),
            divergence_mult=pd.DataFrame(1.0, index=orig_index, columns=coins, dtype=float),
            conviction=empty_f.copy(),
            magnet_pull=empty_f.copy(),
            active_smart_wallets=pd.Series(0, index=orig_index, dtype=int),
            latest_wallet_scores=_empty_wallet_scores(),
            latest_liquidation_clusters=compute_liquidation_clusters([], {}),
        )

    bar_index_utc = _to_utc_naive_index(orig_index)
    if not bar_index_utc.is_monotonic_increasing:
        raise ValueError("prices_df index must be monotonically increasing in time")
    bar_ns = bar_index_utc.astype("int64").to_numpy()
    coin_to_idx = {str(c): j for j, c in enumerate(coins)}

    px_df = prices_df.astype(float, copy=False)
    px_arr = px_df.to_numpy(dtype=float)
    alive_arr = np.isfinite(px_arr) & (px_arr > 0.0)

    # Strictly causal trailing volatility budget per coin (<= t)
    p_pos = px_df.where(px_df > 0.0)
    log_ret = np.log(p_pos).diff()
    vol_1h = log_ret.rolling(cfg.vol_lookback_bars, min_periods=max(2, cfg.vol_min_periods)).std(ddof=1)
    vol_arr = vol_1h.to_numpy(dtype=float)
    default_ann_vol = 0.70  # neutral fallback during early warmup before vol_min_periods
    ann_vol = np.where(
        np.isfinite(vol_arr) & (vol_arr >= 0.0),
        np.maximum(vol_arr, cfg.vol_floor_1h) * math.sqrt(HOURS_PER_YEAR),
        default_ann_vol,
    )
    vol_budget_arr = np.minimum(cfg.max_coin, cfg.per_coin_vol_target / ann_vol)

    # Strictly causal funding crowding panel C_fund in [-1, +1]
    if funding_df is not None and len(funding_df) > 0:
        f_aligned = funding_df.astype(float, copy=False).reindex(index=orig_index, columns=coins)
        f_prev = f_aligned.shift(1)
        f_mu = f_prev.rolling(cfg.funding_lookback_bars, min_periods=max(2, cfg.funding_min_periods)).mean()
        f_sd = f_prev.rolling(cfg.funding_lookback_bars, min_periods=max(2, cfg.funding_min_periods)).std(ddof=1)
        f_z = (f_aligned - f_mu) / (f_sd + cfg.funding_eps)
        f_z_arr = f_z.to_numpy(dtype=float)
        f_raw_arr = f_aligned.to_numpy(dtype=float)
        has_funding = True
    else:
        f_z_arr = np.zeros((n_bars, n_coins), dtype=float)
        f_raw_arr = np.zeros((n_bars, n_coins), dtype=float)
        has_funding = False

    # Prepare sorted causal fill stream
    events = _prepare_causal_fills(wallet_fills_df, ingestion_lag_h=cfg.ingestion_lag_h)
    n_events = len(events)
    fill_ptr = 0

    # Incremental causal states (updated strictly for fills with avail_ns <= bar_ns[t])
    pos_state: Dict[Tuple[str, str], Tuple[float, float, int]] = {}
    closed_records: Dict[str, List[Tuple[int, int, float, float, float, float, bool]]] = {}
    # Rolling recent flow events per wallet: list of (ts_ns, coin_idx, signed_usd)
    recent_flows: Dict[str, List[Tuple[int, int, float]]] = {}
    seen_tids: set[str] = set()

    current_scores = _empty_wallet_scores()
    smart_weights: Dict[str, float] = {}
    wallet_scales: Dict[str, float] = {}

    flow_window_ns = int(round(max(0.0, cfg.flow_window_h) * 3600.0 * 1e9))
    flow_hl_h = max(1e-6, float(cfg.flow_halflife_h))

    weights_arr = np.zeros((n_bars, n_coins), dtype=float)
    raw_flow_arr = np.zeros((n_bars, n_coins), dtype=float)
    div_mult_arr = np.ones((n_bars, n_coins), dtype=float)
    conviction_arr = np.zeros((n_bars, n_coins), dtype=float)
    magnet_pull_arr = np.zeros((n_bars, n_coins), dtype=float)
    active_smart_arr = np.zeros(n_bars, dtype=int)

    for t in range(n_bars):
        t_ns = int(bar_ns[t])
        closed_new_trade = False

        # 1. Consume strictly causal fills with effective_avail_ts <= bar_t
        while fill_ptr < n_events and events[fill_ptr][0] <= t_ns:
            ev = events[fill_ptr]
            fill_ptr += 1
            _, ev_ts_ns, wallet, coin, signed_sz, px, _, _, _, tid = ev
            if tid is not None:
                if tid in seen_tids:
                    continue
                seen_tids.add(tid)

            if _apply_fill_to_ledger(pos_state, closed_records, ev):
                closed_new_trade = True

            c_idx = coin_to_idx.get(coin)
            if c_idx is not None:
                recent_flows.setdefault(wallet, []).append((ev_ts_ns, c_idx, signed_sz * px))

        # 2. Re-score wallets strictly causally whenever any new closed trade arrived <= t
        if closed_new_trade:
            current_scores = _score_wallet_records_dict(
                closed_records,
                min_closed_trades=cfg.min_closed_trades,
                min_median_hold_h=cfg.min_median_hold_h,
                max_churn_trades_per_day=cfg.max_churn_trades_per_day,
                ewma_halflife_trades=cfg.ewma_halflife_trades,
                top_decile_frac=cfg.top_decile_frac,
                min_skill_score=cfg.min_skill_score,
                shrinkage_k=cfg.shrinkage_k,
            )
            smart_weights = {}
            wallet_scales = {}
            if not current_scores.empty:
                top_df = current_scores.loc[current_scores["top_decile"]]
                for w_id, row in top_df.iterrows():
                    s_val = float(row["skill_score"])
                    if s_val > 0.0:
                        smart_weights[str(w_id)] = s_val
                        wallet_scales[str(w_id)] = max(
                            float(cfg.min_wallet_scale_usd),
                            float(row["median_notional_usd"]),
                        )

        active_smart_arr[t] = len(smart_weights)
        if not smart_weights:
            continue

        # 3. Aggregate skill-weighted causal flow & inventory across Top-Decile Smart-Money wallets
        window_start_ns = t_ns - flow_window_ns
        skill_total = float(sum(smart_weights.values()))
        coin_flow_num = np.zeros(n_coins, dtype=float)
        alpha_inv = max(0.0, min(1.0, float(cfg.position_blend)))

        for w_id, w_skill in smart_weights.items():
            w_scale = wallet_scales[w_id]
            w_flows = recent_flows.get(w_id)
            per_coin_flow = np.zeros(n_coins, dtype=float)
            if w_flows:
                # Prune expired flow events strictly older than window_start_ns
                kept: List[Tuple[int, int, float]] = []
                for ev_ts_ns, c_idx, signed_usd in w_flows:
                    if ev_ts_ns >= window_start_ns:
                        kept.append((ev_ts_ns, c_idx, signed_usd))
                        age_h = max(0.0, float(t_ns - ev_ts_ns) / (3600.0 * 1e9))
                        decay_w = 2.0 ** (-age_h / flow_hl_h)
                        per_coin_flow[c_idx] += decay_w * signed_usd
                recent_flows[w_id] = kept

            norm_flow = np.clip(per_coin_flow / w_scale, -cfg.wallet_flow_clip, cfg.wallet_flow_clip)

            if alpha_inv > 0.0:
                per_coin_inv = np.zeros(n_coins, dtype=float)
                for j, c_name in enumerate(coins):
                    if not alive_arr[t, j]:
                        continue
                    st = pos_state.get((w_id, str(c_name)))
                    if st is not None:
                        per_coin_inv[j] = st[0] * px_arr[t, j]
                norm_inv = np.clip(per_coin_inv / w_scale, -cfg.wallet_flow_clip, cfg.wallet_flow_clip)
                blended = (1.0 - alpha_inv) * norm_flow + alpha_inv * norm_inv
            else:
                blended = norm_flow

            coin_flow_num += w_skill * blended

        f_smart = np.where(alive_arr[t], coin_flow_num / max(skill_total, 1e-12), 0.0)
        raw_flow_arr[t] = f_smart

        if not np.any(np.abs(f_smart) > 1e-12):
            continue

        # 4. Smart-Money vs. Retail Crowded Funding Divergence Amplifier
        div_mult = np.ones(n_coins, dtype=float)
        if has_funding:
            for j in range(n_coins):
                if not alive_arr[t, j] or abs(f_smart[j]) <= 1e-12:
                    continue
                f_raw = f_raw_arr[t, j]
                if not math.isfinite(f_raw):
                    continue
                fz = f_z_arr[t, j]
                z_term = math.tanh(fz / 2.0) if math.isfinite(fz) else math.tanh(f_raw / max(cfg.funding_scale_1h, 1e-9))
                raw_term = math.tanh(f_raw / max(cfg.funding_scale_1h, 1e-9))
                crowd = max(-1.0, min(1.0, 0.5 * z_term + 0.5 * raw_term))
                # Positive funding = retail longs crowded; negative = retail shorts crowded.
                # Divergence > 0 when Smart-Money trades AGAINST crowded retail funding!
                flow_sign = 1.0 if f_smart[j] > 0.0 else -1.0
                divergence = -flow_sign * crowd
                if divergence >= 0.0:
                    div_mult[j] = 1.0 + cfg.divergence_boost * divergence
                else:
                    div_mult[j] = max(cfg.crowded_floor, 1.0 + cfg.crowded_dampen * divergence)

        div_mult_arr[t] = div_mult

        # 5. Optional strictly causal Liquidation-Cluster Magnet Overlay on active coins
        pull_vec = np.zeros(n_coins, dtype=float)
        if cfg.magnet_overlay_weight > 0.0 and pos_state:
            active_coins_t = {str(coins[j]): float(px_arr[t, j]) for j in range(n_coins) if alive_arr[t, j] and abs(f_smart[j]) > 1e-12}
            if active_coins_t:
                open_rows_t: List[Dict[str, Any]] = []
                for (_, c_name), (sz_val, avg_px, _) in pos_state.items():
                    if c_name in active_coins_t and abs(sz_val) > 1e-12 and avg_px > 0.0:
                        open_rows_t.append(
                            {
                                "coin": c_name,
                                "size": sz_val,
                                "entry_price": avg_px,
                            }
                        )
                if open_rows_t:
                    liq_res = compute_liquidation_clusters(
                        open_rows_t,
                        active_coins_t,
                        leverage_tiers=cfg.leverage_tiers,
                        bin_pct=cfg.liq_bin_pct,
                        margin_mode=cfg.liq_margin_mode,
                        cross_margin_buffer=cfg.cross_margin_buffer,
                    )
                    for c_name, c_info in liq_res["coins"].items():
                        pull_vec[coin_to_idx[c_name]] = float(c_info["net_magnet_pull"])

        magnet_pull_arr[t] = pull_vec

        # 6. Combine conviction & project onto dollar-neutral bounded mainnet-pilot box
        conv = f_smart * div_mult + np.where(np.abs(f_smart) > 1e-12, cfg.magnet_overlay_weight * pull_vec, 0.0)
        conviction_arr[t] = conv
        raw_u = np.tanh(0.5 * conv * cfg.conviction_gain) * vol_budget_arr[t]
        weights_arr[t] = _project_bounded_weights(
            raw_u,
            alive_arr[t],
            dollar_neutral=cfg.dollar_neutral,
            max_coin=cfg.max_coin,
            max_gross=cfg.max_gross,
        )

    # Final-bar liquidation cluster snapshot (ready for APEX Terminal charts)
    last_marks = {
        str(coins[j]): float(px_arr[-1, j])
        for j in range(n_coins)
        if alive_arr[-1, j]
    }
    last_open_rows = [
        {"coin": c_name, "size": sz_val, "entry_price": avg_px}
        for (_, c_name), (sz_val, avg_px, _) in pos_state.items()
        if c_name in last_marks and abs(sz_val) > 1e-12 and avg_px > 0.0
    ]
    latest_clusters = compute_liquidation_clusters(
        last_open_rows,
        last_marks,
        leverage_tiers=cfg.leverage_tiers,
        bin_pct=cfg.liq_bin_pct,
        margin_mode=cfg.liq_margin_mode,
        cross_margin_buffer=cfg.cross_margin_buffer,
    )

    return WhaleFlowSignals(
        weights=pd.DataFrame(weights_arr, index=orig_index, columns=coins, dtype=float),
        raw_flow=pd.DataFrame(raw_flow_arr, index=orig_index, columns=coins, dtype=float),
        divergence_mult=pd.DataFrame(div_mult_arr, index=orig_index, columns=coins, dtype=float),
        conviction=pd.DataFrame(conviction_arr, index=orig_index, columns=coins, dtype=float),
        magnet_pull=pd.DataFrame(magnet_pull_arr, index=orig_index, columns=coins, dtype=float),
        active_smart_wallets=pd.Series(active_smart_arr, index=orig_index, name="active_smart_wallets", dtype=int),
        latest_wallet_scores=current_scores,
        latest_liquidation_clusters=latest_clusters,
    )


def generate_whale_flow_weights_causal(
    prices_df: pd.DataFrame,
    wallet_fills_df: Optional[pd.DataFrame],
    funding_df: Optional[pd.DataFrame] = None,
    config: Optional[Union[WhaleFlowConfig, Mapping[str, Any]]] = None,
) -> pd.DataFrame:
    """Strictly causal bar-by-bar dollar-neutral bounded portfolio weights (`<= t` only).

    Enforces ingestion latency (`avail_ts <= t`), HFT/MM rejection, Smart-Money vs. crowded
    funding divergence amplification, and mainnet pilot caps (`max_coin=0.05`, `max_gross=2.0`).
    """
    return generate_whale_flow_signals_causal(
        prices_df=prices_df,
        wallet_fills_df=wallet_fills_df,
        funding_df=funding_df,
        config=config,
    ).weights


# -------------------------------------------------------------------------------------- 4. Deterministic Lagged Backtester & Null Control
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
    n_boot: int = 300,
    seed: int = 20261122,
) -> float:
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
    if held.empty:
        return 0
    arr = held.to_numpy(dtype=float)
    sgn = np.where(np.abs(arr) > 1e-12, np.sign(arr), 0.0)
    prev = np.vstack([np.zeros((1, sgn.shape[1])), sgn[:-1]])
    return int(np.sum((sgn != 0.0) & (sgn != prev)))


def _summarize_portfolio(
    ledger: pd.DataFrame,
    held: pd.DataFrame,
    weights: pd.DataFrame,
    cfg: WhaleFlowConfig,
) -> Dict[str, Any]:
    r = ledger["net"].dropna()
    n_bars = len(r)
    max_coin_w = float(weights.abs().max().max()) if not weights.empty else 0.0
    max_abs_net = float(weights.sum(axis=1).abs().max()) if not weights.empty else 0.0
    if n_bars < 2:
        return _json_safe(
            {
                "bars": int(n_bars),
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
                "max_abs_net": round(max_abs_net, 8),
                "max_coin_weight": round(max_coin_w, 8),
                "ann_turnover": 0.0,
                "total_price_pnl": 0.0,
                "total_funding_pnl": 0.0,
                "total_fee_cost": 0.0,
                "total_slippage_cost": 0.0,
                "total_spread_cost": 0.0,
                "total_delist_cost": 0.0,
                "total_cost": 0.0,
                "cost_mult": float(cfg.cost_mult),
                "delay_bars": int(cfg.delay_bars),
                "passes_portfolio_gates": False,
            }
        )

    sd_h = float(r.std(ddof=1))
    sharpe_1h = float(r.mean()) / sd_h * math.sqrt(HOURS_PER_YEAR) if sd_h > 0.0 else 0.0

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
    if neg_sum > 1e-12:
        profit_factor = min(MAX_FINITE_BT_PF, pos_sum / neg_sum)
    elif pos_sum > 1e-12:
        profit_factor = MAX_FINITE_BT_PF
    else:
        profit_factor = 0.0

    trades = _count_discrete_trades(held)
    psr = _probabilistic_sharpe_ratio(metric_stream, sr_benchmark=0.0)
    dsr_bench = _expected_max_sharpe(int(cfg.n_trials), float(cfg.var_sr_trials))
    dsr = _probabilistic_sharpe_ratio(metric_stream, sr_benchmark=dsr_bench)
    mc_mdd_p95 = _block_bootstrap_mdd_p95(metric_stream, block_len=blk_len, seed=cfg.bootstrap_seed)

    passes_gates = bool(
        profit_factor > PORTFOLIO_GATES["profit_factor"]
        and psr > PORTFOLIO_GATES["psr"]
        and dsr > PORTFOLIO_GATES["dsr"]
        and mc_mdd_p95 < PORTFOLIO_GATES["mc_mdd_p95"]
        and trades >= PORTFOLIO_GATES["min_trades"]
    )

    return _json_safe(
        {
            "bars": int(n_bars),
            "days": int(len(r_daily)),
            "sharpe_1h": round(sharpe_1h, 4),
            "sharpe": round(sharpe_daily, 4),
            "ann_return": round(ann_ret, 5),
            "total_return": round(total_ret, 5),
            "max_dd": round(max_dd, 5),
            "profit_factor": round(profit_factor, 4),
            "trades": int(trades),
            "psr": round(psr, 4),
            "dsr": round(dsr, 4),
            "mc_mdd_p95": round(mc_mdd_p95, 5),
            "avg_gross": round(float(ledger["gross_exposure"].mean()), 4),
            "max_gross": round(float(ledger["gross_exposure"].max()), 4),
            "max_abs_net": round(max_abs_net, 8),
            "max_coin_weight": round(max_coin_w, 8),
            "ann_turnover": round(float(ledger["turnover"].mean()) * HOURS_PER_YEAR, 2),
            "total_price_pnl": round(float(ledger["price_pnl"].sum()), 6),
            "total_funding_pnl": round(float(ledger["funding_pnl"].sum()), 6),
            "total_fee_cost": round(float(ledger["fee_cost"].sum()), 6),
            "total_slippage_cost": round(float(ledger["slippage_cost"].sum()), 6),
            "total_spread_cost": round(float(ledger["spread_cost"].sum()), 6),
            "total_delist_cost": round(float(ledger["delist_cost"].sum()), 6),
            "total_cost": round(float(ledger["cost"].sum()), 6),
            "cost_mult": float(cfg.cost_mult),
            "delay_bars": int(cfg.delay_bars),
            "passes_portfolio_gates": passes_gates,
        }
    )


def simulate_whale_flow_portfolio(
    prices_df: pd.DataFrame,
    wallet_fills_df: Optional[pd.DataFrame],
    funding_df: Optional[pd.DataFrame] = None,
    config: Optional[Union[WhaleFlowConfig, Mapping[str, Any]]] = None,
) -> WhaleFlowBacktestResult:
    """Deterministic lagged portfolio simulator (`weights(t)` applied on bar `t + 1`).

    Charges realistic Hyperliquid frictions:
      - Taker fee (`4.5 bp` default, `PERP_TAKER_BP`),
      - Slippage (`2.0 bp` default, `SLIP_LARGE_BP`),
      - Half-spread (`0.5 * spread_bp`, zero mid fills),
      - Hourly funding settlement (`-held * funding`, longs pay positive rate; entry bar excluded),
      - Causal delisting exit penalty (`100 bp` if a held coin disappears).
    """
    cfg = _resolve_config(config)
    sig = generate_whale_flow_signals_causal(
        prices_df=prices_df,
        wallet_fills_df=wallet_fills_df,
        funding_df=funding_df,
        config=cfg,
    )
    w_sig = sig.weights
    p = prices_df.astype(float, copy=False)

    if p.empty:
        empty_ledger = pd.DataFrame(
            columns=[
                "price_pnl",
                "funding_pnl",
                "fee_cost",
                "slippage_cost",
                "spread_cost",
                "delist_cost",
                "cost",
                "gross_pnl",
                "net",
                "equity",
                "gross_exposure",
                "net_exposure",
                "turnover",
                "active_positions",
            ],
            index=p.index,
            dtype=float,
        )
        summary = _summarize_portfolio(empty_ledger, w_sig, w_sig, cfg)
        diagnostics = _json_safe(
            {
                "n_scored_wallets": 0,
                "n_eligible_wallets": 0,
                "n_top_decile_wallets": 0,
                "latest_smart_wallets": [],
                "latest_liquidation_clusters": sig.latest_liquidation_clusters,
                "config": asdict(cfg),
            }
        )
        return WhaleFlowBacktestResult(
            summary=summary,
            ledger=empty_ledger,
            weights=w_sig,
            held=w_sig.copy(),
            signals=sig,
            diagnostics=diagnostics,
        )

    # Execution delay (delay_bars=0 => weights(t) executed at bar t close, held across bar t+1)
    if cfg.delay_bars > 0:
        w_exec = w_sig.shift(int(cfg.delay_bars)).fillna(0.0)
    else:
        w_exec = w_sig.copy()

    alive = p.notna() & (p > 0.0)
    w_exec = w_exec.where(alive, 0.0)

    # Strictly lagged holding: weights(t) applied on bar t+1
    held = w_exec.shift(1).fillna(0.0)
    turnover_mat = w_exec.diff().abs().fillna(w_exec.abs())

    # Price return PnL over bar t (close[t-1] -> close[t])
    ret = p.where(alive).pct_change(fill_method=None).fillna(0.0)
    price_pnl = (held * ret).sum(axis=1)

    # Hourly funding PnL: longs pay positive funding, shorts receive; entry bar excluded
    if funding_df is not None and len(funding_df) > 0:
        f_aligned = funding_df.astype(float, copy=False).reindex(index=p.index, columns=p.columns).fillna(0.0)
    else:
        f_aligned = pd.DataFrame(0.0, index=p.index, columns=p.columns, dtype=float)
    funding_pnl = (-held * f_aligned).sum(axis=1)

    # Venue fees, slippage, half-spread (zero mid fills), and causal delisting penalty
    cm = float(cfg.cost_mult) * 1e-4
    fee_cost = (turnover_mat * float(cfg.fee_bp) * cm).sum(axis=1)
    slippage_cost = (turnover_mat * float(cfg.slippage_bp) * cm).sum(axis=1)
    spread_cost = (turnover_mat * (0.5 * max(0.0, float(cfg.spread_bp))) * cm).sum(axis=1)

    delisted_now = (held.abs() > 0.0) & (~alive)
    delist_cost = (held.abs().where(delisted_now, 0.0) * float(cfg.delist_penalty_bp) * cm).sum(axis=1)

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

    summary = _summarize_portfolio(ledger, held, w_sig, cfg)
    latest_scores = sig.latest_wallet_scores
    top_wallets = (
        [str(w) for w in latest_scores.index[latest_scores["top_decile"]].tolist()]
        if not latest_scores.empty
        else []
    )
    diagnostics = _json_safe(
        {
            "n_scored_wallets": int(len(latest_scores)),
            "n_eligible_wallets": int(latest_scores["eligible"].sum()) if not latest_scores.empty else 0,
            "n_top_decile_wallets": len(top_wallets),
            "latest_smart_wallets": top_wallets,
            "latest_liquidation_clusters": sig.latest_liquidation_clusters,
            "config": asdict(cfg),
        }
    )

    return WhaleFlowBacktestResult(
        summary=summary,
        ledger=ledger,
        weights=w_sig,
        held=held,
        signals=sig,
        diagnostics=diagnostics,
    )


def shuffled_label_null_control(
    prices_df: pd.DataFrame,
    wallet_fills_df: Optional[pd.DataFrame],
    funding_df: Optional[pd.DataFrame] = None,
    config: Optional[Union[WhaleFlowConfig, Mapping[str, Any]]] = None,
    *,
    n_draws: int = 30,
    seed: int = 20261122,
) -> Dict[str, Any]:
    """Deterministic shuffled-label null control (`docs/GROUND_TRUTH.md` §5 & §6.5).

    Preserves causal held positions and trading friction while permuting the time alignment of
    forward returns and funding settlements. Any true alpha collapses to zero (or negative after costs).
    """
    if n_draws < 1:
        raise ValueError("n_draws must be >= 1")
    cfg = _resolve_config(config)
    base = simulate_whale_flow_portfolio(prices_df, wallet_fills_df, funding_df=funding_df, config=cfg)
    p = prices_df.astype(float, copy=False)
    alive = p.notna() & (p > 0.0)
    ret = p.where(alive).pct_change(fill_method=None).fillna(0.0).to_numpy(dtype=float)
    if funding_df is not None and len(funding_df) > 0:
        fund = funding_df.astype(float, copy=False).reindex(index=p.index, columns=p.columns).fillna(0.0).to_numpy(dtype=float)
    else:
        fund = np.zeros_like(ret)
    held_arr = base.held.to_numpy(dtype=float)
    cost = base.ledger["cost"].to_numpy(dtype=float)
    n_bars = len(p)

    rng = np.random.default_rng(seed)
    sharpes: List[float] = []
    for _ in range(int(n_draws)):
        perm = rng.permutation(n_bars)
        net_draw = np.sum(held_arr * ret[perm] - held_arr * fund[perm], axis=1) - cost
        sd = float(np.std(net_draw, ddof=1)) if n_bars >= 2 else 0.0
        sr = float(np.mean(net_draw)) / sd * math.sqrt(HOURS_PER_YEAR) if sd > 0.0 else 0.0
        sharpes.append(sr)

    arr = np.asarray(sharpes, dtype=float)
    return _json_safe(
        {
            "n_draws": int(n_draws),
            "mean_sharpe": round(float(np.mean(arr)), 4),
            "median_sharpe": round(float(np.median(arr)), 4),
            "std_sharpe": round(float(np.std(arr, ddof=1)) if len(arr) > 1 else 0.0, 4),
            "max_sharpe": round(float(np.max(arr)), 4),
            "sharpes": [round(float(x), 4) for x in arr],
        }
    )


# -------------------------------------------------------------------------------------- 5. Wave 29-B Opt-In Cross-Fusion
#   - G2 On-Chain Thermal Camera (team/VC CEX inflows, unlock shock timing, cold-roof confluence)
#   - M3/M9 Smart-Wallet Hit-Rate Decay Weighting (follow-delay & recency/hit-rate decay)
def _assert_whale_paper_shadow_only(*, live: bool = False) -> None:
    if live is not False:
        raise PermissionError(
            "Fail-closed: whale_vault_flow_alpha is strictly PAPER_SHADOW_ONLY "
            "(LIVE_ORDER_CAPABLE=False); live=True is unconditionally prohibited."
        )


def _require_finite_num(value: Any, name: str, *, allow_zero: bool = True, allow_negative: bool = True) -> float:
    """Strict numeric parser supporting int/float/Decimal/str; fails closed on bool/None/NaN/Inf."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite real number, got {value!r}")
    if hasattr(value, "is_finite") and callable(value.is_finite):
        if not value.is_finite():
            raise ValueError(f"{name} must be finite (NaN/Inf rejected), got {value!r}")
        out = float(value)
    elif isinstance(value, str):
        s = value.strip()
        if not s:
            raise ValueError(f"{name} cannot be empty string")
        try:
            out = float(s)
        except ValueError as exc:
            raise ValueError(f"{name} is not numeric: {value!r}") from exc
    elif isinstance(value, (int, float, np.integer, np.floating)):
        out = float(value)
    else:
        raise ValueError(f"{name} has unsupported type {type(value).__name__}")
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if not allow_negative and out < 0.0:
        raise ValueError(f"{name} must be non-negative, got {out!r}")
    if not allow_zero and out == 0.0:
        raise ValueError(f"{name} must be non-zero, got 0.0")
    return 0.0 if abs(out) < 1e-18 else out


def _require_epoch_ms(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, np.integer)):
        raise ValueError(f"{name} must be an integer UTC epoch ms, got {value!r}")
    iv = int(value)
    if iv <= 0:
        raise ValueError(f"{name} must be strictly positive, got {iv}")
    return iv


def score_g2_thermal_unlock_overlay(
    unlock_events: Sequence[Mapping[str, Any]],
    *,
    decision_ts_ms: int,
    max_age_ms: int = G2_UNLOCK_MAX_AGE_MS,
    min_inflow_usd: Any = G2_UNLOCK_MIN_INFLOW_USD,
    min_vol_ratio: Any = G2_UNLOCK_MIN_VOL_RATIO,
    near_hours: Any = G2_UNLOCK_NEAR_HOURS,
    imminent_hours: Any = G2_UNLOCK_IMMINENT_HOURS,
    min_supply_pct: Any = G2_UNLOCK_MIN_SUPPLY_PCT,
    reduce_only: bool = False,
    order_intent: str = "ENTRY",
    live: bool = False,
) -> Dict[str, Any]:
    """Opt-in Wave 29-B G2 on-chain thermal camera overlay (team/VC CEX inflows & unlock shock timing).

    Connects `apex/ground_truth/thermal_and_onchain.py` Stream (a) & Coupling #12 (`G2 x M5`):
      - Enforces strict point-in-time causality (`event_ts_ms <= decision_ts_ms`).
      - Quarantines stale events (`decision_ts_ms - event_ts_ms > max_age_ms`).
      - Flags active team/VC/foundation/treasury exchange inflows and imminent unlock shocks
        (`hours_to_unlock <= 24h / 72h / 168h`), vetoing new LONG whale-copy entries into active
        insider distribution and scoring high-conviction short pressure.
      - Risk reductions (`reduce_only=True` or `order_intent in {"REDUCE_ONLY", "HALT", "FLATTEN"}`)
        are NEVER blocked.
    """
    _assert_whale_paper_shadow_only(live=live)
    if not isinstance(reduce_only, bool):
        raise ValueError(f"reduce_only must be bool, got {reduce_only!r}")
    intent = str(order_intent or "ENTRY").strip().upper()
    risk_red = bool(reduce_only or intent in WHALE_RISK_REDUCTION_INTENTS)

    dec_ts = _require_epoch_ms(decision_ts_ms, "decision_ts_ms")
    if isinstance(max_age_ms, bool) or not isinstance(max_age_ms, int) or max_age_ms < 0:
        raise ValueError(f"max_age_ms must be non-negative int, got {max_age_ms!r}")
    min_inflow = _require_finite_num(min_inflow_usd, "min_inflow_usd", allow_zero=False, allow_negative=False)
    min_vr = _require_finite_num(min_vol_ratio, "min_vol_ratio", allow_zero=False, allow_negative=False)
    near_h = _require_finite_num(near_hours, "near_hours", allow_zero=False, allow_negative=False)
    imm_h = _require_finite_num(imminent_hours, "imminent_hours", allow_zero=False, allow_negative=False)
    min_sup = _require_finite_num(min_supply_pct, "min_supply_pct", allow_zero=False, allow_negative=False)

    grouped: Dict[str, List[Dict[str, Any]]] = {}
    stale_ids: List[str] = []
    seen_ids: set[str] = set()

    for idx, raw in enumerate(unlock_events):
        if not isinstance(raw, Mapping):
            raise TypeError(f"unlock_events[{idx}] must be a Mapping")
        ev_id = str(raw.get("event_id") or f"g2_{idx}").strip()
        if ev_id in seen_ids:
            raise ValueError(f"Duplicate G2 unlock event_id: {ev_id!r}")
        seen_ids.add(ev_id)

        ev_ts = _require_epoch_ms(raw.get("event_ts_ms"), f"unlock_events[{idx}].event_ts_ms")
        if ev_ts > dec_ts:
            raise ValueError(
                f"POINT_IN_TIME_VIOLATION: future G2 event {ev_id!r} event_ts_ms={ev_ts} > decision_ts_ms={dec_ts}"
            )
        if dec_ts - ev_ts > max_age_ms:
            stale_ids.append(ev_id)
            continue

        coin = str(raw.get("coin") or raw.get("token") or "").strip().upper()
        if not coin:
            raise ValueError(f"unlock_events[{idx}] missing coin/token")
        role = str(raw.get("wallet_role") or "TEAM").strip().upper()
        if role not in G2_VALID_WALLET_ROLES:
            raise ValueError(f"unlock_events[{idx}].wallet_role must be in {sorted(G2_VALID_WALLET_ROLES)}, got {role!r}")

        inflow = _require_finite_num(raw.get("inflow_usd"), f"unlock_events[{idx}].inflow_usd", allow_negative=False)
        vol = _require_finite_num(raw.get("daily_volume_usd"), f"unlock_events[{idx}].daily_volume_usd", allow_zero=False, allow_negative=False)
        mcap = _require_finite_num(raw.get("circulating_mcap_usd"), f"unlock_events[{idx}].circulating_mcap_usd", allow_zero=False, allow_negative=False)
        sup_pct = _require_finite_num(raw.get("upcoming_unlock_pct_supply", 0.0), f"unlock_events[{idx}].upcoming_unlock_pct_supply", allow_negative=False)
        hrs_unlock = _require_finite_num(raw.get("hours_to_unlock", 9999.0), f"unlock_events[{idx}].hours_to_unlock", allow_negative=False)
        rev_drop = (
            _require_finite_num(raw["defi_revenue_drop_pct"], f"unlock_events[{idx}].defi_revenue_drop_pct")
            if raw.get("defi_revenue_drop_pct") is not None
            else 0.0
        )
        px_7d = (
            _require_finite_num(raw["price_7d_return_pct"], f"unlock_events[{idx}].price_7d_return_pct")
            if raw.get("price_7d_return_pct") is not None
            else 0.0
        )
        grouped.setdefault(coin, []).append(
            {
                "event_id": ev_id,
                "wallet_role": role,
                "inflow_usd": inflow,
                "daily_volume_usd": vol,
                "circulating_mcap_usd": mcap,
                "upcoming_unlock_pct_supply": sup_pct,
                "hours_to_unlock": hrs_unlock,
                "defi_revenue_drop_pct": rev_drop,
                "price_7d_return_pct": px_7d,
                "event_ts_ms": ev_ts,
            }
        )

    per_coin: Dict[str, Dict[str, Any]] = {}
    for coin in sorted(grouped.keys()):
        evs = grouped[coin]
        total_inflow = sum(e["inflow_usd"] for e in evs)
        ref_vol = max(e["daily_volume_usd"] for e in evs)
        ref_mcap = max(e["circulating_mcap_usd"] for e in evs)
        min_hrs = min(e["hours_to_unlock"] for e in evs)
        max_sup = max(e["upcoming_unlock_pct_supply"] for e in evs)
        worst_rev_drop = min(e["defi_revenue_drop_pct"] for e in evs)
        max_px_7d = max(e["price_7d_return_pct"] for e in evs)

        vol_ratio = total_inflow / ref_vol
        mcap_ratio = total_inflow / ref_mcap
        inflow_triggered = bool(total_inflow >= min_inflow and vol_ratio >= min_vr)
        unlock_shock = bool(0.0 < min_hrs <= near_h and max_sup >= min_sup)
        imminent_unlock = bool(0.0 < min_hrs <= imm_h and max_sup >= min_sup)
        cold_roof_confluence = bool(worst_rev_drop <= -0.25 and max_px_7d >= 0.15)

        if imminent_unlock:
            timing_mult = 1.50
            timing_band = "IMMINENT_24H"
        elif 0.0 < min_hrs <= 72.0 and max_sup >= min_sup:
            timing_mult = 1.25
            timing_band = "NEAR_72H"
        elif unlock_shock:
            timing_mult = 1.00
            timing_band = "WINDOW_168H"
        else:
            timing_mult = 0.50
            timing_band = "DISTANT"

        base_intensity = min(1.0, (vol_ratio / max(min_vr, 1e-6)) * 0.45 + (max_sup / max(min_sup, 1e-6)) * 0.35)
        if cold_roof_confluence:
            base_intensity = min(1.0, base_intensity + 0.25)
        short_pressure = min(1.0, base_intensity * timing_mult) if (inflow_triggered or unlock_shock) else 0.0
        long_entry_veto = bool((inflow_triggered or unlock_shock) and not risk_red)
        high_conv_short = bool(inflow_triggered and (unlock_shock or cold_roof_confluence))

        per_coin[coin] = {
            "coin": coin,
            "event_count": len(evs),
            "roles": sorted({e["wallet_role"] for e in evs}),
            "total_inflow_usd": round(total_inflow, 2),
            "inflow_to_daily_vol_ratio": round(vol_ratio, 6),
            "inflow_to_mcap_ratio": round(mcap_ratio, 6),
            "min_hours_to_unlock": round(min_hrs, 2),
            "max_upcoming_unlock_pct_supply": round(max_sup, 6),
            "unlock_timing_band": timing_band,
            "inflow_triggered": inflow_triggered,
            "unlock_shock_triggered": unlock_shock,
            "imminent_unlock_24h": imminent_unlock,
            "cold_roof_confluence_c12": cold_roof_confluence,
            "short_pressure_score": round(short_pressure, 6),
            "g2_short_bias": round(-short_pressure, 6),
            "long_entry_veto": long_entry_veto,
            "high_conviction_short": high_conv_short,
            "risk_reduction_bypass": bool(risk_red),
        }

    return _json_safe(
        {
            "execution_mode": EXECUTION_MODE,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "decision_ts_ms": int(dec_ts),
            "order_intent": intent,
            "reduce_only": bool(risk_red),
            "fresh_coin_count": len(per_coin),
            "stale_event_ids": sorted(stale_ids),
            "coins": per_coin,
        }
    )


def compute_m3_m9_hit_rate_decay_weights(
    wallet_metrics: Union[pd.DataFrame, Sequence[Mapping[str, Any]]],
    *,
    decision_ts_ms: int,
    decay_halflife_days: Any = M3_M9_DEFAULT_DECAY_HALFLIFE_DAYS,
    min_hit_rate: Any = M3_M9_MIN_HIT_RATE,
    max_staleness_days: Any = M3_M9_MAX_WALLET_STALENESS_DAYS,
    kol_tier_mult: Any = M3_M9_KOL_TIER_MULT,
    live: bool = False,
) -> Dict[str, Any]:
    """Opt-in Wave 29-B M3/M9 smart-wallet hit-rate decay weighting.

    Connects `apex/meme_desk/copy_grad_rot.py` (M3 smart-wallet / M9 KOL copy) and
    `apex/wallet_vetting_unified.py`:
      - Enforces strict point-in-time causality (`last_trade_ts_ms <= decision_ts_ms`).
      - Hard-excludes factory deployers, bundlers, circular wash-traders, HFT/MM/HLP wallets,
        wallets failing follow-delay survivability, stale wallets (`> max_staleness_days`),
        and wallets with negative 30d/90d net PnL or below-floor hit rate.
      - Applies exponential recency decay (`2 ** (-age_days / decay_halflife_days)`) AND
        hit-rate momentum decay (`hit_rate_30d / max(hit_rate_90d, 0.25)`) so decaying
        wallets smoothly lose copy weight before dragging down performance.
    """
    _assert_whale_paper_shadow_only(live=live)
    dec_ts = _require_epoch_ms(decision_ts_ms, "decision_ts_ms")
    hl_days = _require_finite_num(decay_halflife_days, "decay_halflife_days", allow_zero=False, allow_negative=False)
    min_hr = _require_finite_num(min_hit_rate, "min_hit_rate", allow_negative=False)
    if min_hr >= 1.0:
        raise ValueError(f"min_hit_rate must be < 1.0, got {min_hr!r}")
    max_stale_d = _require_finite_num(max_staleness_days, "max_staleness_days", allow_zero=False, allow_negative=False)
    kol_mult = _require_finite_num(kol_tier_mult, "kol_tier_mult", allow_zero=False, allow_negative=False)

    if isinstance(wallet_metrics, pd.DataFrame):
        rows = wallet_metrics.reset_index().to_dict(orient="records")
    else:
        rows = [dict(r) for r in wallet_metrics]

    raw_weights: Dict[str, float] = {}
    per_wallet: Dict[str, Dict[str, Any]] = {}
    excluded: Dict[str, List[str]] = {}

    for idx, row in enumerate(rows):
        wallet = str(row.get("wallet") or row.get("address") or "").strip()
        if not wallet:
            raise ValueError(f"wallet_metrics[{idx}] missing wallet identifier")

        last_ts = _require_epoch_ms(row.get("last_trade_ts_ms"), f"wallet[{wallet}].last_trade_ts_ms")
        if last_ts > dec_ts:
            raise ValueError(
                f"POINT_IN_TIME_VIOLATION: wallet {wallet!r} last_trade_ts_ms={last_ts} > decision_ts_ms={dec_ts}"
            )
        hr_30 = _require_finite_num(row.get("hit_rate_30d", row.get("win_rate")), f"wallet[{wallet}].hit_rate_30d", allow_negative=False)
        hr_90 = _require_finite_num(row.get("hit_rate_90d", hr_30), f"wallet[{wallet}].hit_rate_90d", allow_negative=False)
        if hr_30 > 1.0 or hr_90 > 1.0:
            raise ValueError(f"wallet[{wallet}] hit rates must lie in [0, 1]")
        net_30 = _require_finite_num(row.get("net_30d", row.get("total_pnl_usd", 0.0)), f"wallet[{wallet}].net_30d")
        net_90 = _require_finite_num(row.get("net_90d", net_30), f"wallet[{wallet}].net_90d")

        is_factory = bool(row.get("is_factory", False))
        is_bundler = bool(row.get("is_bundler", False))
        is_wash = bool(row.get("is_wash", False))
        is_mm = bool(row.get("is_hft_or_mm", False)) or (wallet.lower() in KNOWN_HLP_VAULT_ADDRESSES)
        follow_ok = bool(row.get("follow_delay_ok", True))
        is_kol = bool(row.get("is_kol", False))

        age_days = float(dec_ts - last_ts) / 86_400_000.0
        reasons: List[str] = []
        if is_factory:
            reasons.append("FACTORY_BLACKLIST")
        if is_bundler:
            reasons.append("BUNDLER_EXCLUDED")
        if is_wash:
            reasons.append("WASH_EXCLUDED")
        if is_mm:
            reasons.append("HFT_MM_HLP_EXCLUDED")
        if not follow_ok:
            reasons.append("FOLLOW_DELAY_FAILED")
        if age_days > max_stale_d:
            reasons.append("STALE_WALLET_EXCEEDED_ROTATION")
        if net_30 <= 0.0 or net_90 <= 0.0:
            reasons.append("NON_POSITIVE_PNL")
        if hr_30 < min_hr:
            reasons.append("HIT_RATE_BELOW_FLOOR")

        recency_decay = 2.0 ** (-age_days / hl_days)
        hr_momentum = max(0.25, min(1.50, hr_30 / max(hr_90, 0.25)))
        tier = "M9_KOL" if is_kol else "M3_SMART"
        tier_mult = kol_mult if is_kol else 1.0

        if reasons:
            excluded[wallet] = reasons
            w_raw = 0.0
        else:
            edge_hr = max(0.0, hr_30 - min_hr)
            w_raw = edge_hr * recency_decay * hr_momentum * tier_mult
            if w_raw > 0.0:
                raw_weights[wallet] = w_raw
            else:
                excluded[wallet] = ["ZERO_EDGE_WEIGHT"]

        per_wallet[wallet] = {
            "wallet": wallet,
            "tier": tier,
            "age_days": round(age_days, 4),
            "hit_rate_30d": round(hr_30, 6),
            "hit_rate_90d": round(hr_90, 6),
            "recency_decay": round(recency_decay, 6),
            "hit_rate_momentum": round(hr_momentum, 6),
            "raw_weight": round(w_raw, 6),
            "normalized_weight": 0.0,
            "eligible": len(reasons) == 0 and w_raw > 0.0,
            "exclude_reasons": reasons,
        }

    tot_raw = sum(raw_weights.values())
    norm_weights: Dict[str, float] = {}
    if tot_raw > 0.0:
        for w in sorted(raw_weights.keys()):
            nw = raw_weights[w] / tot_raw
            norm_weights[w] = round(nw, 8)
            per_wallet[w]["normalized_weight"] = round(nw, 8)
        hhi = sum((v * v) for v in norm_weights.values())
        eff_n = (1.0 / hhi) if hhi > 0.0 else 0.0
        # Portfolio decay scale tracks mean recency * momentum across active wallets in [0, 1]
        active_decays = [
            min(1.0, per_wallet[w]["recency_decay"] * min(1.0, per_wallet[w]["hit_rate_momentum"]))
            for w in norm_weights
        ]
        portfolio_decay_scale = sum(active_decays) / len(active_decays)
    else:
        eff_n = 0.0
        portfolio_decay_scale = 0.0

    return _json_safe(
        {
            "execution_mode": EXECUTION_MODE,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "decision_ts_ms": int(dec_ts),
            "active_wallet_count": len(norm_weights),
            "excluded_wallet_count": len(excluded),
            "effective_wallet_count": round(eff_n, 4),
            "portfolio_decay_scale": round(max(0.0, min(1.0, portfolio_decay_scale)), 6),
            "weights": norm_weights,
            "excluded_wallets": excluded,
            "per_wallet": per_wallet,
        }
    )


def apply_g2_and_m3_m9_fusion_causal(
    base_weights_df: pd.DataFrame,
    *,
    g2_events: Sequence[Mapping[str, Any]] = (),
    wallet_metrics_by_bar: Optional[Mapping[int, Sequence[Mapping[str, Any]]]] = None,
    max_coin: float = 0.05,
    max_gross: float = 2.0,
    g2_short_tilt_weight: float = 0.02,
    reduce_only_coins: Iterable[str] = (),
    order_intent: str = "ENTRY",
    live: bool = False,
) -> pd.DataFrame:
    """Strictly causal bar-by-bar overlay fusing G2 thermal inflows & M3/M9 hit-rate decay onto whale flow weights.

    At bar timestamp ``t``, ONLY G2 events with ``event_ts_ms <= t`` and wallet metrics at ``<= t``
    are visible. Modifying or appending events strictly after ``t0`` leaves rows ``<= t0``
    bit-for-bit identical. Risk reductions (`reduce_only_coins` / `HALT` / `FLATTEN`) are NEVER blocked.
    """
    _assert_whale_paper_shadow_only(live=live)
    mc = _require_finite_num(max_coin, "max_coin", allow_zero=False, allow_negative=False)
    mg = _require_finite_num(max_gross, "max_gross", allow_zero=False, allow_negative=False)
    tilt = _require_finite_num(g2_short_tilt_weight, "g2_short_tilt_weight", allow_negative=False)
    intent = str(order_intent or "ENTRY").strip().upper()
    global_risk_red = intent in WHALE_RISK_REDUCTION_INTENTS
    ro_set = {str(c).strip().upper() for c in reduce_only_coins}

    if base_weights_df.empty:
        return base_weights_df.copy()

    out = pd.DataFrame(0.0, index=base_weights_df.index, columns=base_weights_df.columns, dtype=float)
    utc_idx = _to_utc_naive_index(base_weights_df.index)
    bar_ts_ms = (utc_idx.astype("int64") // 1_000_000).tolist()

    for i, ts_ms in enumerate(bar_ts_ms):
        if global_risk_red:
            # HALT / FLATTEN / REDUCE_ONLY: immediately zero all positions, never blocked
            out.iloc[i] = 0.0
            continue

        row_base = base_weights_df.iloc[i]
        # Strictly causal slice: only G2 events with event_ts_ms <= ts_ms
        causal_events = [ev for ev in g2_events if _require_epoch_ms(ev.get("event_ts_ms"), "event_ts_ms") <= ts_ms]
        g2_rep = score_g2_thermal_unlock_overlay(causal_events, decision_ts_ms=ts_ms, live=False)
        g2_coins = g2_rep["coins"]

        decay_scale = 1.0
        if wallet_metrics_by_bar is not None:
            # Strictly causal lookup: latest wallet metrics key <= ts_ms
            past_keys = [k for k in wallet_metrics_by_bar.keys() if int(k) <= ts_ms]
            if past_keys:
                latest_k = max(past_keys)
                m3_rep = compute_m3_m9_hit_rate_decay_weights(
                    wallet_metrics_by_bar[latest_k],
                    decision_ts_ms=ts_ms,
                    live=False,
                )
                decay_scale = float(m3_rep["portfolio_decay_scale"])

        new_row: Dict[str, float] = {}
        for col in base_weights_df.columns:
            coin_u = str(col).strip().upper()
            w_raw = float(row_base[col])
            if not math.isfinite(w_raw):
                w_raw = 0.0
            if coin_u in ro_set:
                new_row[col] = 0.0
                continue
            w = w_raw * decay_scale
            g2_info = g2_coins.get(coin_u)
            if g2_info is not None:
                if g2_info["long_entry_veto"] and w > 0.0:
                    w = 0.0
                if g2_info["high_conviction_short"]:
                    w = min(w, -min(mc, tilt * float(g2_info["short_pressure_score"])))
            new_row[col] = max(-mc, min(mc, w))

        gross = sum(abs(v) for v in new_row.values())
        if gross > mg and gross > 0.0:
            shrink = mg / gross
            for col in new_row:
                new_row[col] *= shrink

        for col in base_weights_df.columns:
            out.iat[i, out.columns.get_loc(col)] = round(new_row[col], 10)

    return out
