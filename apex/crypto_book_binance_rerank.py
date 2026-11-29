"""Section 14C B — `crypto_book` Binance-Funding Re-Rank & Real-Data A/B Benchmark.

Pure Lane A research / shadow evaluation module (`PAPER_SHADOW_ONLY = True`,
`LIVE_ORDER_CAPABLE = False`). Zero `apex.live`, network, or key imports.

Background (`docs/APEX_MASTER_STRATEGY.md` Section 14C §B & `docs/HL_EDGE.md` Clusters 42–45):
  `apex/live/crypto_book.py` ranks its cross-sectional carry sleeve (`xs_carry`) on
  Hyperliquid funding, where Cluster 42 (`native_carry`) scored only Sharpe `0.07`.
  Binance USD-M funding carries the cleaner crowding signal (`binance_carry`: 0.69–1.34).
  This module provides:
    1. Exact `decimal.Decimal` causal cross-sectional funding ranker + carry portfolio
       constructor enforcing per-coin, gross, dollar-net, and alt-net caps.
    2. Realistic Hyperliquid execution model (4.5 bp taker + tiered 2/6 bp slippage +
       actual Hyperliquid hourly-summed funding paid/received).
    3. `prefix_sha256` causality invariance proof under future perturbation.
    4. Real local-data A/B benchmark (`--run-local-data`) comparing HL-funding-ranked vs
       Binance-funding-ranked portfolios on the exact overlapping 30-coin universe in
       `data/funding/`, reporting honest Sharpe, CAGR, MaxDD, turnover, t-stat, PSR,
       and DSR (`apex.trials.REGISTRY_TRIALS`).

Pre-registration spec: `docs/pending/crypto_book_binance_rank.md`.

CLI usage:
    python apex/crypto_book_binance_rerank.py --run-local-data
    python -m apex.crypto_book_binance_rerank --run-local-data [--data-dir PATH] [--json]
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

if __package__ in (None, ""):
    _REPO_ROOT = str(Path(__file__).resolve().parent.parent)
    if _REPO_ROOT not in sys.path:
        sys.path.insert(0, _REPO_ROOT)

from apex.trials import REGISTRY_TRIALS

# --------------------------------------------------------------------------- safety flags
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.crypto_book_binance_rerank.v1"
REGISTRATION_DOC: str = "docs/pending/crypto_book_binance_rank.md"

# --------------------------------------------------------------------------- fixed constants
D = Decimal
ZERO = D("0")
ONE = D("1")
TWO = D("2")
TEN_THOUSAND = D("10000")
WEIGHT_QUANT = D("0.00000001")
STAT_QUANT = D("0.000001")
CAP_TOL = D("0.000000000001")

ANNUAL_DAYS: int = 365
EULER_GAMMA: float = 0.5772156649015329
FIRM_SR_SD: float = 0.91  # GROUND_TRUTH.md §5 / hl_edge.FIRM_SR_SD

# Hyperliquid execution cost constants (GROUND_TRUTH.md §1.1)
HL_TAKER_BP: Decimal = D("4.5")
HL_SLIP_LARGE_BP: Decimal = D("2.0")
HL_SLIP_OTHER_BP: Decimal = D("6.0")

# Top-10 liquid majors (GROUND_TRUTH.md §1.1 / hl_edge.py) & non-alt majors
LARGE_LIQUID_COINS: frozenset[str] = frozenset({
    "BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "AVAX", "LINK", "ADA", "SUI",
})
MAJORS_FOR_ALT_NET: frozenset[str] = frozenset({"BTC", "ETH"})

VALID_RANK_SOURCES: frozenset[str] = frozenset({"hl", "binance"})


# --------------------------------------------------------------------------- validation helpers
def _require_decimal(value: object, name: str, *, positive: bool = False, non_negative: bool = False) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, Decimal):
        raise ValueError(f"{name} must be a Decimal, got {type(value).__name__}")
    if not value.is_finite():
        raise ValueError(f"{name} must be finite, got {value}")
    if positive and value <= ZERO:
        raise ValueError(f"{name} must be > 0, got {value}")
    if non_negative and value < ZERO:
        raise ValueError(f"{name} must be >= 0, got {value}")
    return value


def _to_decimal_clean(value: object, name: str) -> Decimal:
    """Convert numeric scalar from parquet/CSV cleanly to finite Decimal, rejecting NaN/Inf/bool."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} cannot be bool or None")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"{name} must be finite")
        return value
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"{name} must be finite")
        try:
            d = Decimal(str(value))
        except InvalidOperation as exc:
            raise ValueError(f"{name} invalid numeric value: {value}") from exc
        if not d.is_finite():
            raise ValueError(f"{name} must be finite")
        return d
    raise ValueError(f"{name} unsupported type {type(value).__name__}")


def _canonical_json(obj: object) -> str:
    def _encode(x: object) -> object:
        if isinstance(x, Decimal):
            if not x.is_finite():
                raise ValueError("non-finite Decimal cannot be hashed")
            return str(x)
        if isinstance(x, dict):
            return {str(k): _encode(v) for k, v in sorted(x.items(), key=lambda kv: str(kv[0]))}
        if isinstance(x, (list, tuple)):
            return [_encode(v) for v in x]
        return x

    return json.dumps(_encode(obj), sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sha256_canonical(obj: object) -> str:
    return hashlib.sha256(_canonical_json(obj).encode("utf-8")).hexdigest()


def _parse_iso_date(ds: str) -> date:
    if not isinstance(ds, str) or len(ds) != 10:
        raise ValueError(f"invalid ISO date string: {ds!r}")
    return date.fromisoformat(ds)


def _norm_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
    """Acklam rational approximation to standard normal inverse CDF (exact to ~1e-9, stdlib-only)."""
    if not (0.0 < p < 1.0):
        raise ValueError(f"probability must be in (0, 1), got {p}")
    a = (
        -3.969683028665376e01,
        2.209460984245205e02,
        -2.759285104469687e02,
        1.383577518672690e02,
        -3.066479806614716e01,
        2.506628277459239e00,
    )
    b = (
        -5.447609879822406e01,
        1.615858368580409e02,
        -1.556989798598866e02,
        6.680131188771972e01,
        -1.328068155288572e01,
    )
    c = (
        -7.784894002430293e-03,
        -3.223964580411365e-01,
        -2.400758277161838e00,
        -2.549732539343734e00,
        4.374664141464968e00,
        2.938163982698783e00,
    )
    d = (
        7.784695709041462e-03,
        3.224671290700398e-01,
        2.445134137142996e00,
        3.754408661907416e00,
    )
    plow = 0.02425
    phigh = 1.0 - plow
    if p < plow:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
        )
    if p <= phigh:
        q = p - 0.5
        r = q * q
        return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / (
            ((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0
        )
    q = math.sqrt(-2.0 * math.log(1.0 - p))
    return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
        (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
    )


def expected_max_sharpe_per_period(n_trials: int, var_sr_per_period: float) -> float:
    """Bailey & Lopez de Prado (2014) E[max SR] in per-period units."""
    if n_trials <= 1 or var_sr_per_period <= 0.0:
        return 0.0
    z1 = _norm_ppf(1.0 - 1.0 / n_trials)
    z2 = _norm_ppf(1.0 - 1.0 / (n_trials * math.e))
    return math.sqrt(var_sr_per_period) * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)


def compute_psr_and_dsr(
    returns: Sequence[Decimal],
    *,
    n_trials: int = REGISTRY_TRIALS,
    firm_sr_sd_ann: float = FIRM_SR_SD,
    periods_per_year: int = ANNUAL_DAYS,
) -> Tuple[Decimal, Decimal]:
    """Return (PSR vs 0, DSR vs E[max SR] at `n_trials`) using exact sample skew/kurtosis."""
    n = len(returns)
    if n < 10:
        return ZERO, ZERO
    vals = [float(r) for r in returns]
    mean = sum(vals) / n
    var = sum((x - mean) ** 2 for x in vals) / (n - 1)
    if var <= 0.0 or not math.isfinite(var):
        return ZERO, ZERO
    sd = math.sqrt(var)
    sr = mean / sd
    # Population central moments for skewness and non-excess kurtosis (matches scipy.stats.skew/kurtosis)
    m2 = sum((x - mean) ** 2 for x in vals) / n
    m3 = sum((x - mean) ** 3 for x in vals) / n
    m4 = sum((x - mean) ** 4 for x in vals) / n
    g3 = m3 / (m2 ** 1.5) if m2 > 0 else 0.0
    g4 = m4 / (m2 ** 2) if m2 > 0 else 3.0
    denom = math.sqrt(max(1.0 - g3 * sr + ((g4 - 1.0) / 4.0) * (sr ** 2), 1e-12))
    psr = _norm_cdf(sr * math.sqrt(n - 1) / denom)
    var_sr_period = (firm_sr_sd_ann ** 2) / float(periods_per_year)
    sr0 = expected_max_sharpe_per_period(n_trials, var_sr_period)
    dsr = _norm_cdf((sr - sr0) * math.sqrt(n - 1) / denom)
    return D(str(round(psr, 6))), D(str(round(dsr, 6)))


# --------------------------------------------------------------------------- configs & schemas
@dataclass(frozen=True)
class CarryRerankConfig:
    """Fixed pre-registered parameters (`docs/pending/crypto_book_binance_rank.md`)."""

    lookback_days: int = 7
    min_signal_days: int = 5
    vol_lookback_days: int = 30
    min_vol_days: int = 15
    min_eligible_coins: int = 6
    quantile: Decimal = D("0.3333333333")
    rebalance_weekday: Optional[int] = 0  # 0 = Monday UTC; None = daily
    target_gross: Decimal = D("1.0")
    max_gross: Decimal = D("2.0")
    max_coin_weight: Decimal = D("0.20")
    max_dollar_net: Decimal = D("0.05")
    max_alt_net: Decimal = D("0.05")
    hl_taker_bp: Decimal = HL_TAKER_BP
    hl_slip_large_bp: Decimal = HL_SLIP_LARGE_BP
    hl_slip_other_bp: Decimal = HL_SLIP_OTHER_BP
    cost_multiplier: Decimal = ONE
    signal_lag_days: int = 0
    require_both_sources: bool = True

    def __post_init__(self) -> None:
        if type(self.lookback_days) is not int or self.lookback_days < 1:
            raise ValueError("lookback_days must be int >= 1")
        if type(self.min_signal_days) is not int or not (1 <= self.min_signal_days <= self.lookback_days):
            raise ValueError("min_signal_days must be in [1, lookback_days]")
        if type(self.vol_lookback_days) is not int or self.vol_lookback_days < 2:
            raise ValueError("vol_lookback_days must be int >= 2")
        if type(self.min_vol_days) is not int or not (2 <= self.min_vol_days <= self.vol_lookback_days):
            raise ValueError("min_vol_days must be in [2, vol_lookback_days]")
        if type(self.min_eligible_coins) is not int or self.min_eligible_coins < 2:
            raise ValueError("min_eligible_coins must be int >= 2")
        q = _require_decimal(self.quantile, "quantile", positive=True)
        if q > D("0.5"):
            raise ValueError("quantile must be <= 0.5")
        if self.rebalance_weekday is not None and (
            type(self.rebalance_weekday) is not int or not (0 <= self.rebalance_weekday <= 6)
        ):
            raise ValueError("rebalance_weekday must be None or int in 0..6")
        tg = _require_decimal(self.target_gross, "target_gross", positive=True)
        mg = _require_decimal(self.max_gross, "max_gross", positive=True)
        if tg > mg:
            raise ValueError("target_gross cannot exceed max_gross")
        _require_decimal(self.max_coin_weight, "max_coin_weight", positive=True)
        _require_decimal(self.max_dollar_net, "max_dollar_net", non_negative=True)
        _require_decimal(self.max_alt_net, "max_alt_net", non_negative=True)
        _require_decimal(self.hl_taker_bp, "hl_taker_bp", non_negative=True)
        _require_decimal(self.hl_slip_large_bp, "hl_slip_large_bp", non_negative=True)
        _require_decimal(self.hl_slip_other_bp, "hl_slip_other_bp", non_negative=True)
        _require_decimal(self.cost_multiplier, "cost_multiplier", non_negative=True)
        if type(self.signal_lag_days) is not int or self.signal_lag_days < 0:
            raise ValueError("signal_lag_days must be int >= 0")


@dataclass(frozen=True)
class DailyCarryPanel:
    """Strictly aligned UTC daily panel of prices and HL/Binance daily funding sums."""

    dates: Tuple[str, ...]
    coins: Tuple[str, ...]
    closes: Mapping[str, Mapping[str, Decimal]]
    hl_funding: Mapping[str, Mapping[str, Decimal]]
    binance_funding: Mapping[str, Mapping[str, Decimal]]

    def __post_init__(self) -> None:
        if not self.dates or not self.coins:
            raise ValueError("DailyCarryPanel requires non-empty dates and coins")
        parsed = [_parse_iso_date(d) for d in self.dates]
        for i in range(1, len(parsed)):
            if parsed[i] <= parsed[i - 1]:
                raise ValueError(f"dates must be strictly monotonic increasing at {self.dates[i]}")
        if len(set(self.coins)) != len(self.coins):
            raise ValueError("duplicate coin symbols in DailyCarryPanel")
        for coin in self.coins:
            for ds, px in self.closes.get(coin, {}).items():
                _require_decimal(px, f"close[{coin}][{ds}]", positive=True)
            for ds, fr in self.hl_funding.get(coin, {}).items():
                _require_decimal(fr, f"hl_funding[{coin}][{ds}]")
            for ds, fr in self.binance_funding.get(coin, {}).items():
                _require_decimal(fr, f"binance_funding[{coin}][{ds}]")


@dataclass(frozen=True)
class DailyDecisionRecord:
    decision_date: str
    eval_date: str
    rebalanced: bool
    eligible_count: int
    weights: Dict[str, Decimal]
    gross: Decimal
    dollar_net: Decimal
    alt_net: Decimal
    turnover: Decimal
    price_pnl: Decimal
    funding_pnl: Decimal
    cost_pnl: Decimal
    net_return: Decimal
    equity_after: Decimal


@dataclass(frozen=True)
class CarryBacktestResult:
    label: str
    rank_source: str
    signal_lag_days: int
    cost_multiplier: Decimal
    start_date: str
    end_date: str
    n_days: int
    active_days: int
    n_rebalances: int
    sharpe: Decimal
    cagr: Decimal
    max_drawdown: Decimal
    calmar: Decimal
    annualized_turnover: Decimal
    t_stat: Decimal
    psr: Decimal
    dsr: Decimal
    registry_trials: int
    total_return: Decimal
    total_price_pnl: Decimal
    total_funding_pnl: Decimal
    total_cost_drag: Decimal
    mean_gross: Decimal
    max_abs_dollar_net: Decimal
    max_abs_alt_net: Decimal
    funding_coverage_pct: Decimal
    daily_returns: Tuple[Tuple[str, Decimal], ...]
    decisions: Tuple[DailyDecisionRecord, ...]
    decisions_sha256: str

    def to_summary_dict(self) -> Dict[str, object]:
        return {
            "label": self.label,
            "rank_source": self.rank_source,
            "signal_lag_days": self.signal_lag_days,
            "cost_multiplier": str(self.cost_multiplier),
            "start_date": self.start_date,
            "end_date": self.end_date,
            "n_days": self.n_days,
            "active_days": self.active_days,
            "n_rebalances": self.n_rebalances,
            "sharpe": str(self.sharpe),
            "cagr": str(self.cagr),
            "max_drawdown": str(self.max_drawdown),
            "calmar": str(self.calmar),
            "annualized_turnover": str(self.annualized_turnover),
            "t_stat": str(self.t_stat),
            "psr": str(self.psr),
            "dsr": str(self.dsr),
            "registry_trials": self.registry_trials,
            "total_return": str(self.total_return),
            "total_price_pnl": str(self.total_price_pnl),
            "total_funding_pnl": str(self.total_funding_pnl),
            "total_cost_drag": str(self.total_cost_drag),
            "mean_gross": str(self.mean_gross),
            "max_abs_dollar_net": str(self.max_abs_dollar_net),
            "max_abs_alt_net": str(self.max_abs_alt_net),
            "funding_coverage_pct": str(self.funding_coverage_pct),
            "decisions_sha256": self.decisions_sha256,
        }


# --------------------------------------------------------------------------- pure signal & portfolio math
def execution_cost_bp(coin: str, config: CarryRerankConfig) -> Decimal:
    """One-way execution cost (taker + tiered slippage) in bps on Hyperliquid."""
    slip = config.hl_slip_large_bp if coin in LARGE_LIQUID_COINS else config.hl_slip_other_bp
    return (config.hl_taker_bp + slip) * config.cost_multiplier


def _decimal_sqrt(x: Decimal) -> Decimal:
    if x < ZERO:
        raise ValueError("sqrt of negative Decimal")
    if x == ZERO:
        return ZERO
    return x.sqrt()


def compute_trailing_funding_signal(
    dates: Sequence[str],
    funding_map: Mapping[str, Decimal],
    end_idx: int,
    *,
    lookback_days: int,
    min_signal_days: int,
) -> Optional[Decimal]:
    """Causal trailing sum of daily funding strictly over [end_idx - lookback_days + 1, end_idx]."""
    if end_idx < 0 or end_idx >= len(dates):
        return None
    start_idx = max(0, end_idx - lookback_days + 1)
    total = ZERO
    count = 0
    for i in range(start_idx, end_idx + 1):
        val = funding_map.get(dates[i])
        if val is not None:
            _require_decimal(val, "funding")
            total += val
            count += 1
    if count < min_signal_days:
        return None
    return total


def compute_trailing_daily_vol(
    dates: Sequence[str],
    closes_map: Mapping[str, Decimal],
    end_idx: int,
    *,
    vol_lookback_days: int,
    min_vol_days: int,
) -> Optional[Decimal]:
    """Causal trailing sample std (ddof=1) of contiguous simple daily returns through `end_idx`."""
    if end_idx < 1 or end_idx >= len(dates):
        return None
    start_idx = max(1, end_idx - vol_lookback_days + 1)
    rets: List[Decimal] = []
    for i in range(start_idx, end_idx + 1):
        prev_d = _parse_iso_date(dates[i - 1])
        curr_d = _parse_iso_date(dates[i])
        if (curr_d - prev_d).days != 1:
            continue
        p0 = closes_map.get(dates[i - 1])
        p1 = closes_map.get(dates[i])
        if p0 is not None and p1 is not None and p0 > ZERO and p1 > ZERO:
            rets.append((p1 - p0) / p0)
    if len(rets) < min_vol_days:
        return None
    n = D(len(rets))
    mean = sum(rets, ZERO) / n
    var = sum(((r - mean) ** 2 for r in rets), ZERO) / (n - ONE)
    if var <= ZERO:
        return None
    return _decimal_sqrt(var)


def enforce_carry_caps(
    raw_weights: Mapping[str, Decimal],
    config: CarryRerankConfig,
) -> Dict[str, Decimal]:
    """Enforce per-coin, alt-net, dollar-net, and gross caps strictly in exact Decimal."""
    w: Dict[str, Decimal] = {}
    for coin in sorted(raw_weights):
        val = _require_decimal(raw_weights[coin], f"weight[{coin}]")
        if val != ZERO:
            w[coin] = val

    if not w:
        return {}

    for _ in range(64):
        # 1. Per-coin cap
        for coin in list(w):
            if w[coin] > config.max_coin_weight:
                w[coin] = config.max_coin_weight
            elif w[coin] < -config.max_coin_weight:
                w[coin] = -config.max_coin_weight

        # 2. Alt-net cap (excluding BTC/ETH) via shrink-only scaling
        alt_pos = sum((v for c, v in w.items() if c not in MAJORS_FOR_ALT_NET and v > ZERO), ZERO)
        alt_neg = sum((-v for c, v in w.items() if c not in MAJORS_FOR_ALT_NET and v < ZERO), ZERO)
        alt_net = alt_pos - alt_neg
        if alt_net > config.max_alt_net and alt_pos > ZERO:
            scale = (alt_neg + config.max_alt_net) / alt_pos
            for c in w:
                if c not in MAJORS_FOR_ALT_NET and w[c] > ZERO:
                    w[c] = w[c] * scale
        elif alt_net < -config.max_alt_net and alt_neg > ZERO:
            scale = (alt_pos + config.max_alt_net) / alt_neg
            for c in w:
                if c not in MAJORS_FOR_ALT_NET and w[c] < ZERO:
                    w[c] = w[c] * scale

        # 3. Dollar-net cap via shrink-only scaling
        tot_pos = sum((v for v in w.values() if v > ZERO), ZERO)
        tot_neg = sum((-v for v in w.values() if v < ZERO), ZERO)
        dollar_net = tot_pos - tot_neg
        if dollar_net > config.max_dollar_net and tot_pos > ZERO:
            scale = (tot_neg + config.max_dollar_net) / tot_pos
            for c in w:
                if w[c] > ZERO:
                    w[c] = w[c] * scale
        elif dollar_net < -config.max_dollar_net and tot_neg > ZERO:
            scale = (tot_pos + config.max_dollar_net) / tot_neg
            for c in w:
                if w[c] < ZERO:
                    w[c] = w[c] * scale

        # 4. Gross cap via shrink-only scaling
        gross = sum((abs(v) for v in w.values()), ZERO)
        if gross > config.max_gross and gross > ZERO:
            scale = config.max_gross / gross
            for c in w:
                w[c] = w[c] * scale

        # Convergence check
        max_coin = max((abs(v) for v in w.values()), default=ZERO)
        cur_gross = sum((abs(v) for v in w.values()), ZERO)
        cur_dnet = abs(sum(w.values(), ZERO))
        cur_anet = abs(sum((v for c, v in w.items() if c not in MAJORS_FOR_ALT_NET), ZERO))
        if (
            max_coin <= config.max_coin_weight + CAP_TOL
            and cur_gross <= config.max_gross + CAP_TOL
            and cur_dnet <= config.max_dollar_net + CAP_TOL
            and cur_anet <= config.max_alt_net + CAP_TOL
        ):
            break

    # Quantize conservatively (truncate toward zero if rounding would nudge past any cap)
    out: Dict[str, Decimal] = {}
    for c in sorted(w):
        q = w[c].quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN)
        if abs(q) > config.max_coin_weight:
            q = config.max_coin_weight if q > ZERO else -config.max_coin_weight
        if q != ZERO:
            out[c] = q

    # Post-quantization safety check: tiny uniform shrink if rounding bumped a cap by 1 ULP
    cur_gross = sum((abs(v) for v in out.values()), ZERO)
    if cur_gross > config.max_gross:
        factor = (config.max_gross - D("0.000001")) / cur_gross
        out = {c: (v * factor).quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN) for c, v in out.items()}
        out = {c: v for c, v in out.items() if v != ZERO}
    return out


def construct_carry_weights(
    signals: Mapping[str, Decimal],
    vols: Mapping[str, Decimal],
    config: CarryRerankConfig = CarryRerankConfig(),
) -> Dict[str, Decimal]:
    """Pure causal cross-sectional carry ranker + constrained inverse-vol constructor."""
    eligible: List[str] = []
    for coin in sorted(set(signals.keys()) & set(vols.keys())):
        sig = _require_decimal(signals[coin], f"signal[{coin}]")
        vol = _require_decimal(vols[coin], f"vol[{coin}]", positive=True)
        if sig.is_finite() and vol > ZERO:
            eligible.append(coin)

    n = len(eligible)
    if n < config.min_eligible_coins:
        return {}

    # Descending funding signal, ties broken deterministically by coin symbol ascending
    ranked = sorted(eligible, key=lambda c: (-signals[c], c))
    k = max(1, min(n // 2, int(D(n) * config.quantile + D("0.000000001"))))
    shorts = ranked[:k]
    longs = ranked[-k:]

    raw_long = {c: ONE / vols[c] for c in longs}
    raw_short = {c: ONE / vols[c] for c in shorts}
    sum_long = sum(raw_long.values(), ZERO)
    sum_short = sum(raw_short.values(), ZERO)
    if sum_long <= ZERO or sum_short <= ZERO:
        return {}

    half_gross = config.target_gross / TWO
    weights: Dict[str, Decimal] = {}
    for c, u in raw_long.items():
        weights[c] = (u / sum_long) * half_gross
    for c, u in raw_short.items():
        weights[c] = -((u / sum_short) * half_gross)

    return enforce_carry_caps(weights, config)


# --------------------------------------------------------------------------- backtest engine
def run_carry_backtest(
    panel: DailyCarryPanel,
    *,
    rank_source: str,
    config: CarryRerankConfig = CarryRerankConfig(),
    label: Optional[str] = None,
) -> CarryBacktestResult:
    """Run exact causal daily carry backtest on `panel` using `rank_source` ('hl' or 'binance')."""
    if rank_source not in VALID_RANK_SOURCES:
        raise ValueError(f"rank_source must be one of {sorted(VALID_RANK_SOURCES)}, got {rank_source!r}")

    dates = panel.dates
    coins = panel.coins
    n_dates = len(dates)
    if n_dates < 2:
        raise ValueError("panel requires at least 2 dates")

    source_map = panel.hl_funding if rank_source == "hl" else panel.binance_funding
    other_map = panel.binance_funding if rank_source == "hl" else panel.hl_funding

    equity = ONE
    peak_equity = ONE
    max_dd = ZERO
    prev_weights: Dict[str, Decimal] = {}
    decisions: List[DailyDecisionRecord] = []
    daily_returns: List[Tuple[str, Decimal]] = []

    total_price_pnl = ZERO
    total_funding_pnl = ZERO
    total_cost_drag = ZERO
    total_turnover = ZERO
    total_gross = ZERO
    max_abs_dollar_net = ZERO
    max_abs_alt_net = ZERO
    n_rebalances = 0
    active_days = 0
    held_leg_days = 0
    covered_funding_leg_days = 0

    for idx in range(n_dates - 1):
        d_str = dates[idx]
        next_d_str = dates[idx + 1]
        d_obj = _parse_iso_date(d_str)
        sig_end_idx = idx - config.signal_lag_days

        is_rebal_day = config.rebalance_weekday is None or d_obj.weekday() == config.rebalance_weekday

        # Build causal eligible universe & signals at close of day `d_str`
        eligible_signals: Dict[str, Decimal] = {}
        eligible_vols: Dict[str, Decimal] = {}
        for coin in coins:
            px_d = panel.closes.get(coin, {}).get(d_str)
            if px_d is None or px_d <= ZERO:
                continue
            vol = compute_trailing_daily_vol(
                dates,
                panel.closes.get(coin, {}),
                idx,
                vol_lookback_days=config.vol_lookback_days,
                min_vol_days=config.min_vol_days,
            )
            if vol is None:
                continue
            sig = compute_trailing_funding_signal(
                dates,
                source_map.get(coin, {}),
                sig_end_idx,
                lookback_days=config.lookback_days,
                min_signal_days=config.min_signal_days,
            )
            if sig is None:
                continue
            if config.require_both_sources:
                other_sig = compute_trailing_funding_signal(
                    dates,
                    other_map.get(coin, {}),
                    sig_end_idx,
                    lookback_days=config.lookback_days,
                    min_signal_days=config.min_signal_days,
                )
                if other_sig is None:
                    continue
            eligible_signals[coin] = sig
            eligible_vols[coin] = vol

        rebalanced = False
        if is_rebal_day:
            new_weights = construct_carry_weights(eligible_signals, eligible_vols, config)
            rebalanced = True
            if new_weights or prev_weights:
                n_rebalances += 1
        else:
            # Hold previous weights for coins still active at close of `d_str`; delisted/missing exit
            held_alive = {
                c: w for c, w in prev_weights.items() if panel.closes.get(c, {}).get(d_str) is not None
            }
            new_weights = enforce_carry_caps(held_alive, config) if held_alive != prev_weights else dict(prev_weights)

        # Compute turnover and realistic HL execution cost at transition into day `next_d_str`
        all_coins = sorted(set(prev_weights.keys()) | set(new_weights.keys()))
        day_turnover = ZERO
        day_cost = ZERO
        for c in all_coins:
            dw = abs(new_weights.get(c, ZERO) - prev_weights.get(c, ZERO))
            if dw > ZERO:
                day_turnover += dw
                day_cost += dw * execution_cost_bp(c, config) / TEN_THOUSAND

        # Evaluate realized price return + Hyperliquid funding over `next_d_str`
        day_price_pnl = ZERO
        day_funding_pnl = ZERO
        forced_exit_cost = ZERO
        post_day_weights: Dict[str, Decimal] = dict(new_weights)
        for c, w in new_weights.items():
            px0 = panel.closes.get(c, {}).get(d_str)
            px1 = panel.closes.get(c, {}).get(next_d_str)
            if px0 is not None and px1 is not None and px0 > ZERO and px1 > ZERO:
                day_price_pnl += w * ((px1 - px0) / px0)
            else:
                # Coin stopped printing on `next_d_str` (e.g., delisting): force flat & pay exit cost
                forced_exit_cost += abs(w) * execution_cost_bp(c, config) / TEN_THOUSAND
                post_day_weights.pop(c, None)

            held_leg_days += 1
            hl_fr = panel.hl_funding.get(c, {}).get(next_d_str)
            if hl_fr is not None:
                covered_funding_leg_days += 1
                # Long pays positive funding; short receives positive funding
                day_funding_pnl -= w * hl_fr

        day_cost_total = day_cost + forced_exit_cost
        day_net = day_price_pnl + day_funding_pnl - day_cost_total
        equity = equity * (ONE + day_net)
        if equity <= ZERO:
            equity = ZERO
        if equity > peak_equity:
            peak_equity = equity
        if peak_equity > ZERO:
            dd = (peak_equity - equity) / peak_equity
            if dd > max_dd:
                max_dd = dd

        gross = sum((abs(v) for v in new_weights.values()), ZERO)
        dollar_net = sum(new_weights.values(), ZERO)
        alt_net = sum((v for c, v in new_weights.items() if c not in MAJORS_FOR_ALT_NET), ZERO)

        if gross > ZERO:
            active_days += 1
        total_price_pnl += day_price_pnl
        total_funding_pnl += day_funding_pnl
        total_cost_drag += day_cost_total
        total_turnover += day_turnover
        total_gross += gross
        if abs(dollar_net) > max_abs_dollar_net:
            max_abs_dollar_net = abs(dollar_net)
        if abs(alt_net) > max_abs_alt_net:
            max_abs_alt_net = abs(alt_net)

        daily_returns.append((next_d_str, day_net))
        decisions.append(
            DailyDecisionRecord(
                decision_date=d_str,
                eval_date=next_d_str,
                rebalanced=rebalanced,
                eligible_count=len(eligible_signals),
                weights=dict(sorted(new_weights.items())),
                gross=gross.quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN),
                dollar_net=dollar_net.quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN),
                alt_net=alt_net.quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN),
                turnover=day_turnover.quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN),
                price_pnl=day_price_pnl.quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN),
                funding_pnl=day_funding_pnl.quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN),
                cost_pnl=day_cost_total.quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN),
                net_return=day_net.quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN),
                equity_after=equity.quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN),
            )
        )
        prev_weights = post_day_weights

    # Compute honest performance statistics over the active span (from first active day onward)
    first_active_idx = next((i for i, rec in enumerate(decisions) if rec.gross > ZERO), None)
    scored_rets = [r for _, r in daily_returns[first_active_idx:]] if first_active_idx is not None else []
    n_scored = len(scored_rets)

    if n_scored >= 2:
        f_rets = [float(r) for r in scored_rets]
        mean_r = sum(f_rets) / n_scored
        var_r = sum((x - mean_r) ** 2 for x in f_rets) / (n_scored - 1)
        sd_r = math.sqrt(var_r) if var_r > 0.0 else 0.0
        sharpe_val = (mean_r / sd_r) * math.sqrt(ANNUAL_DAYS) if sd_r > 0.0 else 0.0
        t_stat_val = (mean_r / (sd_r / math.sqrt(n_scored))) if sd_r > 0.0 else 0.0
        years = n_scored / float(ANNUAL_DAYS)
        cagr_val = (float(equity) ** (1.0 / years) - 1.0) if float(equity) > 0.0 and years > 0.0 else -1.0
        calmar_val = (cagr_val / float(max_dd)) if float(max_dd) > 0.0 else 0.0
        ann_turnover = (float(total_turnover) / n_scored) * ANNUAL_DAYS
        mean_gross_val = total_gross / D(n_scored)
        psr_val, dsr_val = compute_psr_and_dsr(scored_rets, n_trials=REGISTRY_TRIALS)
    else:
        sharpe_val = 0.0
        t_stat_val = 0.0
        cagr_val = 0.0
        calmar_val = 0.0
        ann_turnover = 0.0
        mean_gross_val = ZERO
        psr_val, dsr_val = ZERO, ZERO

    funding_cov = (
        (D(covered_funding_leg_days) * D("100") / D(held_leg_days)).quantize(D("0.01"), rounding=ROUND_HALF_EVEN)
        if held_leg_days > 0
        else D("100.00")
    )

    decisions_digest_payload = [
        {
            "d": rec.decision_date,
            "e": rec.eval_date,
            "w": {c: str(v) for c, v in rec.weights.items()},
            "r": str(rec.net_return),
        }
        for rec in decisions
    ]
    decisions_sha256 = _sha256_canonical(decisions_digest_payload)

    return CarryBacktestResult(
        label=label or f"{rank_source}_lag{config.signal_lag_days}_cost{config.cost_multiplier}x",
        rank_source=rank_source,
        signal_lag_days=config.signal_lag_days,
        cost_multiplier=config.cost_multiplier,
        start_date=decisions[first_active_idx].decision_date if first_active_idx is not None else dates[0],
        end_date=dates[-1],
        n_days=n_scored,
        active_days=active_days,
        n_rebalances=n_rebalances,
        sharpe=D(str(round(sharpe_val, 6))),
        cagr=D(str(round(cagr_val, 6))),
        max_drawdown=max_dd.quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN),
        calmar=D(str(round(calmar_val, 6))),
        annualized_turnover=D(str(round(ann_turnover, 6))),
        t_stat=D(str(round(t_stat_val, 6))),
        psr=psr_val,
        dsr=dsr_val,
        registry_trials=REGISTRY_TRIALS,
        total_return=(equity - ONE).quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN),
        total_price_pnl=total_price_pnl.quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN),
        total_funding_pnl=total_funding_pnl.quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN),
        total_cost_drag=total_cost_drag.quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN),
        mean_gross=mean_gross_val.quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN),
        max_abs_dollar_net=max_abs_dollar_net.quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN),
        max_abs_alt_net=max_abs_alt_net.quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN),
        funding_coverage_pct=funding_cov,
        daily_returns=tuple(daily_returns),
        decisions=tuple(decisions),
        decisions_sha256=decisions_sha256,
    )


# --------------------------------------------------------------------------- causality proof (GROUND_TRUTH §6.5)
def prefix_sha256(result: CarryBacktestResult, cut_date: str) -> str:
    """Canonical SHA-256 over all weights and decision metrics for decision_date <= cut_date."""
    _parse_iso_date(cut_date)
    prefix_rows = [
        {
            "decision_date": rec.decision_date,
            "rebalanced": rec.rebalanced,
            "eligible_count": rec.eligible_count,
            "weights": {c: str(v) for c, v in rec.weights.items()},
            "gross": str(rec.gross),
            "dollar_net": str(rec.dollar_net),
            "alt_net": str(rec.alt_net),
        }
        for rec in result.decisions
        if rec.decision_date <= cut_date
    ]
    return _sha256_canonical(prefix_rows)


def _perturb_panel_after_cut(panel: DailyCarryPanel, cut_date: str) -> DailyCarryPanel:
    """Deterministically reverse and scale all prices & funding strictly after `cut_date`."""
    future_dates = [d for d in panel.dates if d > cut_date]
    if not future_dates:
        raise ValueError(f"cut_date {cut_date} has no strictly later dates to perturb")
    rev_map = dict(zip(future_dates, reversed(future_dates)))

    new_closes: Dict[str, Dict[str, Decimal]] = {}
    new_hl: Dict[str, Dict[str, Decimal]] = {}
    new_bn: Dict[str, Dict[str, Decimal]] = {}

    for coin_idx, coin in enumerate(panel.coins):
        c_orig = panel.closes.get(coin, {})
        h_orig = panel.hl_funding.get(coin, {})
        b_orig = panel.binance_funding.get(coin, {})
        c_new: Dict[str, Decimal] = {}
        h_new: Dict[str, Decimal] = {}
        b_new: Dict[str, Decimal] = {}
        mult = D("1.37") if coin_idx % 2 == 0 else D("0.73")
        f_flip = -D("2.5") if coin_idx % 2 == 0 else D("3.1")
        for d in panel.dates:
            if d <= cut_date:
                if d in c_orig:
                    c_new[d] = c_orig[d]
                if d in h_orig:
                    h_new[d] = h_orig[d]
                if d in b_orig:
                    b_new[d] = b_orig[d]
            else:
                src = rev_map[d]
                if src in c_orig:
                    c_new[d] = (c_orig[src] * mult).quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN)
                if src in h_orig:
                    h_new[d] = ((h_orig[src] * f_flip) + D("0.0005")).quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN)
                if src in b_orig:
                    b_new[d] = ((b_orig[src] * f_flip) - D("0.0007")).quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN)
        new_closes[coin] = c_new
        new_hl[coin] = h_new
        new_bn[coin] = b_new

    return DailyCarryPanel(
        dates=panel.dates,
        coins=panel.coins,
        closes=new_closes,
        hl_funding=new_hl,
        binance_funding=new_bn,
    )


def verify_causality_prefix_sha256(
    panel: DailyCarryPanel,
    *,
    rank_source: str = "binance",
    cut_date: Optional[str] = None,
    config: CarryRerankConfig = CarryRerankConfig(),
) -> Dict[str, object]:
    """Prove zero lookahead: perturbing all data after `cut_date` preserves prefix_sha256 bit-for-bit."""
    if cut_date is None:
        cut_date = panel.dates[len(panel.dates) // 2]
    _parse_iso_date(cut_date)

    base = run_carry_backtest(panel, rank_source=rank_source, config=config)
    perturbed_panel = _perturb_panel_after_cut(panel, cut_date)
    perturbed = run_carry_backtest(perturbed_panel, rank_source=rank_source, config=config)

    h_before = prefix_sha256(base, cut_date)
    h_after = prefix_sha256(perturbed, cut_date)
    prefix_match = hmac.compare_digest(h_before, h_after)
    full_changed = not hmac.compare_digest(base.decisions_sha256, perturbed.decisions_sha256)

    return {
        "ok": bool(prefix_match and full_changed),
        "rank_source": rank_source,
        "cut_date": cut_date,
        "prefix_sha256_before": h_before,
        "prefix_sha256_after": h_after,
        "prefix_identical": prefix_match,
        "full_changed_after_perturbation": full_changed,
    }


# --------------------------------------------------------------------------- A/B comparison & local data loader
def run_ab_benchmark(
    panel: DailyCarryPanel,
    *,
    config: CarryRerankConfig = CarryRerankConfig(),
    cut_date: Optional[str] = None,
) -> Dict[str, object]:
    """Run full HL-funding-ranked vs Binance-funding-ranked A/B benchmark with stresses & causality proof."""
    hl_base = run_carry_backtest(panel, rank_source="hl", config=config, label="hl_funding_rank")
    bn_base = run_carry_backtest(panel, rank_source="binance", config=config, label="binance_funding_rank_sameday")

    cfg_1d_late = CarryRerankConfig(
        **{**config.__dict__, "signal_lag_days": config.signal_lag_days + 1}
    )
    bn_late = run_carry_backtest(panel, rank_source="binance", config=cfg_1d_late, label="binance_funding_rank_1d_late")
    hl_late = run_carry_backtest(panel, rank_source="hl", config=cfg_1d_late, label="hl_funding_rank_1d_late")

    cfg_2x = CarryRerankConfig(
        **{**config.__dict__, "cost_multiplier": config.cost_multiplier * TWO}
    )
    bn_2x = run_carry_backtest(panel, rank_source="binance", config=cfg_2x, label="binance_funding_rank_2x_cost")
    hl_2x = run_carry_backtest(panel, rank_source="hl", config=cfg_2x, label="hl_funding_rank_2x_cost")

    # Paired daily spread (Binance same-day minus HL) over active union dates
    hl_map = dict(hl_base.daily_returns)
    bn_map = dict(bn_base.daily_returns)
    active_dates = sorted({
        rec.eval_date for rec in hl_base.decisions if rec.gross > ZERO
    } | {
        rec.eval_date for rec in bn_base.decisions if rec.gross > ZERO
    })
    spreads = [bn_map[d] - hl_map[d] for d in active_dates if d in hl_map and d in bn_map]
    n_sp = len(spreads)
    if n_sp >= 2:
        f_sp = [float(x) for x in spreads]
        sp_mean = sum(f_sp) / n_sp
        sp_var = sum((x - sp_mean) ** 2 for x in f_sp) / (n_sp - 1)
        sp_sd = math.sqrt(sp_var) if sp_var > 0 else 0.0
        sp_sharpe = (sp_mean / sp_sd) * math.sqrt(ANNUAL_DAYS) if sp_sd > 0 else 0.0
        sp_t = (sp_mean / (sp_sd / math.sqrt(n_sp))) if sp_sd > 0 else 0.0
        sp_ann_bps = sp_mean * ANNUAL_DAYS * 10_000.0
        sp_win_rate = sum(1 for x in spreads if x > ZERO) / n_sp
    else:
        sp_sharpe = 0.0
        sp_t = 0.0
        sp_ann_bps = 0.0
        sp_win_rate = 0.0

    causality_bn = verify_causality_prefix_sha256(panel, rank_source="binance", cut_date=cut_date, config=config)
    causality_hl = verify_causality_prefix_sha256(panel, rank_source="hl", cut_date=cut_date, config=config)

    beats_hl = bn_base.sharpe > hl_base.sharpe
    passes_dev_bar = (
        beats_hl
        and bn_base.sharpe >= D("0.75")
        and bn_late.sharpe > ZERO
        and bn_2x.sharpe > ZERO
        and bn_base.max_drawdown < D("0.25")
        and causality_bn["ok"]
        and causality_hl["ok"]
    )

    payload: Dict[str, object] = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "registration_doc": REGISTRATION_DOC,
        "registry_trials": REGISTRY_TRIALS,
        "universe": {
            "coin_count": len(panel.coins),
            "coins": list(panel.coins),
            "date_start": panel.dates[0],
            "date_end": panel.dates[-1],
            "total_panel_days": len(panel.dates),
        },
        "books": {
            "hl_funding_rank": hl_base.to_summary_dict(),
            "binance_funding_rank_sameday": bn_base.to_summary_dict(),
            "binance_funding_rank_1d_late": bn_late.to_summary_dict(),
            "hl_funding_rank_1d_late": hl_late.to_summary_dict(),
            "binance_funding_rank_2x_cost": bn_2x.to_summary_dict(),
            "hl_funding_rank_2x_cost": hl_2x.to_summary_dict(),
        },
        "ab_delta_binance_minus_hl": {
            "active_overlap_days": n_sp,
            "sharpe_delta": str((bn_base.sharpe - hl_base.sharpe).quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN)),
            "cagr_delta": str((bn_base.cagr - hl_base.cagr).quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN)),
            "max_dd_delta": str((bn_base.max_drawdown - hl_base.max_drawdown).quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN)),
            "spread_annualized_bps": str(D(str(round(sp_ann_bps, 2)))),
            "spread_sharpe": str(D(str(round(sp_sharpe, 6)))),
            "spread_t_stat": str(D(str(round(sp_t, 6)))),
            "daily_win_rate": str(D(str(round(sp_win_rate, 6)))),
            "binance_beats_hl": beats_hl,
        },
        "causality_proofs": {
            "binance_funding_rank": causality_bn,
            "hl_funding_rank": causality_hl,
        },
        "verdict": {
            "recommend_forward_switch": bool(passes_dev_bar),
            "status": "PASS_RECOMMEND_FORWARD_SWITCH" if passes_dev_bar else (
                "OUTPERFORMS_HL_BELOW_FULL_BAR" if beats_hl else "NO_IMPROVEMENT_OVER_HL"
            ),
            "owner_approval_required_for_live_edit": True,
        },
    }
    payload["snapshot_sha256"] = _sha256_canonical(payload)
    return payload


def resolve_local_data_dir(explicit: Optional[Path] = None) -> Path:
    """Locate `data/` containing `funding/` in CWD, repo root, or parent worktree checkout."""
    if explicit is not None:
        p = Path(explicit).resolve()
        if not (p / "funding").is_dir():
            raise FileNotFoundError(f"funding directory not found under {p}")
        return p

    candidates: List[Path] = [
        Path.cwd() / "data",
        Path(__file__).resolve().parent.parent / "data",
    ]

    # If running inside a git worktree, `.git` is a file pointing to `<main_repo>/.git/worktrees/<name>`
    git_marker = Path(__file__).resolve().parent.parent / ".git"
    if git_marker.is_file():
        try:
            text = git_marker.read_text(encoding="utf-8", errors="ignore").strip()
            if text.lower().startswith("gitdir:"):
                gitdir = Path(text.split(":", 1)[1].strip())
                if not gitdir.is_absolute():
                    gitdir = (git_marker.parent / gitdir).resolve()
                # Climb from <main>/.git/worktrees/<id> -> <main>
                if gitdir.parent.name == "worktrees" and gitdir.parent.parent.name == ".git":
                    main_root = gitdir.parent.parent.parent
                    candidates.append(main_root / "data")
        except OSError:
            pass

    for cand in candidates:
        if (cand / "funding").is_dir():
            return cand.resolve()
    raise FileNotFoundError(
        "Could not locate local data/funding directory; pass --data-dir <path-to-data>"
    )


def load_local_funding_panel(data_dir: Optional[Path] = None) -> DailyCarryPanel:
    """Load real local overlapping coins from `data/funding` + HL daily closes (`data/hl/d1`)."""
    import pandas as pd  # local import so pure-Decimal unit tests remain lightweight

    root = resolve_local_data_dir(data_dir)
    fdir = root / "funding"
    hl_d1_dir = root / "hl" / "d1"
    archive_dir = root / "archive"

    hl_coins = {f.stem[len("hyperliquid_"):] for f in fdir.glob("hyperliquid_*.parquet")}
    bn_coins = {
        f.stem[len("binance_"):].split("_")[0].removesuffix("USDT")
        for f in fdir.glob("binance_*USDT*.parquet")
    }
    overlap = sorted(hl_coins & bn_coins)
    if not overlap:
        raise ValueError(f"No overlapping HL and Binance coins found in {fdir}")

    closes: Dict[str, Dict[str, Decimal]] = {}
    hl_funding: Dict[str, Dict[str, Decimal]] = {}
    bn_funding: Dict[str, Dict[str, Decimal]] = {}
    all_dates: set[str] = set()
    kept_coins: List[str] = []

    for coin in overlap:
        # Load Hyperliquid daily closes (fallback to archive 1h 23:00 close)
        px_series = None
        hl_px_path = hl_d1_dir / f"{coin}.parquet"
        arch_px_path = archive_dir / f"perp_{coin}_1h.parquet"
        if hl_px_path.is_file():
            df_px = pd.read_parquet(hl_px_path)
            col = "c" if "c" in df_px.columns else ("close" if "close" in df_px.columns else None)
            if col is not None:
                idx = pd.to_datetime(df_px.index)
                if getattr(idx, "tz", None) is not None:
                    idx = idx.tz_convert("UTC").tz_localize(None)
                s = df_px[col].copy()
                s.index = idx.floor("D")
                px_series = s[~s.index.duplicated(keep="last")].sort_index()
        elif arch_px_path.is_file():
            df_px = pd.read_parquet(arch_px_path)
            if "close" in df_px.columns:
                idx = pd.to_datetime(df_px.index)
                if getattr(idx, "tz", None) is not None:
                    idx = idx.tz_convert("UTC").tz_localize(None)
                s = df_px["close"].copy()
                s.index = idx
                px_series = s.resample("1D").last().dropna()

        if px_series is None or len(px_series) == 0:
            continue

        # Load HL hourly funding -> daily sum attributed to UTC day ending at settlement
        df_hf = pd.read_parquet(fdir / f"hyperliquid_{coin}.parquet")
        if "rate" not in df_hf.columns or len(df_hf) == 0:
            continue
        hf_idx = pd.to_datetime(df_hf.index)
        if getattr(hf_idx, "tz", None) is not None:
            hf_idx = hf_idx.tz_convert("UTC").tz_localize(None)
        hf_series = df_hf["rate"].astype(float).copy()
        hf_series.index = hf_idx
        hf_series = hf_series[~hf_series.index.duplicated(keep="last")].sort_index()
        hf_daily = hf_series.groupby((hf_series.index.round("h") - pd.Timedelta(hours=1)).floor("D")).sum()

        # Load Binance settlement funding -> daily sum on UTC settlement day
        bf_files = sorted(fdir.glob(f"binance_{coin}USDT*.parquet"))
        if not bf_files:
            continue
        bf_parts = [pd.read_parquet(p)["rate"].astype(float) for p in bf_files if "rate" in pd.read_parquet(p).columns]
        if not bf_parts:
            continue
        bf_series = pd.concat(bf_parts).sort_index()
        bf_idx = pd.to_datetime(bf_series.index)
        if getattr(bf_idx, "tz", None) is not None:
            bf_idx = bf_idx.tz_convert("UTC").tz_localize(None)
        bf_series.index = bf_idx
        bf_series = bf_series[~bf_series.index.duplicated(keep="last")].sort_index()
        bf_daily = bf_series.groupby(bf_series.index.round("h").floor("D")).sum()

        # Common calendar bounds where BOTH funding datasets overlap (HL starts 2024-01-01, BN ends 2026-09-30)
        start_ts = max(hf_daily.index.min(), bf_daily.index.min(), px_series.index.min())
        end_ts = min(hf_daily.index.max(), bf_daily.index.max(), px_series.index.max())
        if start_ts >= end_ts:
            continue

        c_px: Dict[str, Decimal] = {}
        for ts, val in px_series[(px_series.index >= start_ts) & (px_series.index <= end_ts)].items():
            if pd.notna(val) and math.isfinite(float(val)) and float(val) > 0.0:
                ds = ts.strftime("%Y-%m-%d")
                c_px[ds] = _to_decimal_clean(float(val), f"close[{coin}][{ds}]")

        c_hf: Dict[str, Decimal] = {}
        for ts, val in hf_daily[(hf_daily.index >= start_ts) & (hf_daily.index <= end_ts)].items():
            if pd.notna(val) and math.isfinite(float(val)):
                ds = ts.strftime("%Y-%m-%d")
                c_hf[ds] = _to_decimal_clean(float(val), f"hl_funding[{coin}][{ds}]")

        c_bf: Dict[str, Decimal] = {}
        for ts, val in bf_daily[(bf_daily.index >= start_ts) & (bf_daily.index <= end_ts)].items():
            if pd.notna(val) and math.isfinite(float(val)):
                ds = ts.strftime("%Y-%m-%d")
                c_bf[ds] = _to_decimal_clean(float(val), f"binance_funding[{coin}][{ds}]")

        if not c_px or not c_hf or not c_bf:
            continue

        closes[coin] = c_px
        hl_funding[coin] = c_hf
        bn_funding[coin] = c_bf
        all_dates.update(c_px.keys())
        kept_coins.append(coin)

    if not kept_coins or len(all_dates) < 2:
        raise ValueError("Insufficient overlapping price & funding records across local coins")

    min_d = _parse_iso_date(min(all_dates))
    max_d = _parse_iso_date(max(all_dates))
    full_dates: List[str] = []
    cur = min_d
    while cur <= max_d:
        full_dates.append(cur.isoformat())
        cur += timedelta(days=1)

    return DailyCarryPanel(
        dates=tuple(full_dates),
        coins=tuple(sorted(kept_coins)),
        closes=closes,
        hl_funding=hl_funding,
        binance_funding=bn_funding,
    )


def _format_report_text(report: Dict[str, object]) -> str:
    univ = report["universe"]
    books = report["books"]
    ab = report["ab_delta_binance_minus_hl"]
    caus = report["causality_proofs"]
    verd = report["verdict"]
    lines = [
        f"=== APEX Wave 24-B: crypto_book Binance-Funding Re-Rank A/B ({report['schema']}) ===",
        f"Universe: {univ['coin_count']} overlapping coins | Panel: {univ['date_start']} .. {univ['date_end']} ({univ['total_panel_days']} days)",
        f"DSR Trials: REGISTRY_TRIALS = {report['registry_trials']} | Mode: PAPER_SHADOW_ONLY (LIVE_ORDER_CAPABLE=False)",
        "",
        f"{'Book':<32} {'Sharpe':>8} {'CAGR':>9} {'MaxDD':>8} {'Turn/yr':>8} {'t-stat':>7} {'PSR':>7} {'DSR':>7} {'FundCov':>8}",
        "-" * 102,
    ]
    for key in (
        "hl_funding_rank",
        "binance_funding_rank_sameday",
        "binance_funding_rank_1d_late",
        "hl_funding_rank_1d_late",
        "binance_funding_rank_2x_cost",
        "hl_funding_rank_2x_cost",
    ):
        b = books[key]
        lines.append(
            f"{b['label']:<32} {float(b['sharpe']):>8.3f} {float(b['cagr'])*100:>8.2f}% "
            f"{float(b['max_drawdown'])*100:>7.2f}% {float(b['annualized_turnover']):>8.2f} "
            f"{float(b['t_stat']):>7.2f} {float(b['psr']):>7.3f} {float(b['dsr']):>7.3f} "
            f"{float(b['funding_coverage_pct']):>7.1f}%"
        )
    lines += [
        "",
        f"A/B Delta (Binance Same-Day minus HL): Sharpe {float(ab['sharpe_delta']):+.3f} | "
        f"CAGR {float(ab['cagr_delta'])*100:+.2f}% | MaxDD {float(ab['max_dd_delta'])*100:+.2f}% | "
        f"Spread {float(ab['spread_annualized_bps']):+.1f} bp/yr (Sharpe {float(ab['spread_sharpe']):+.3f}, t={float(ab['spread_t_stat']):+.2f})",
        f"Causality prefix_sha256: binance={caus['binance_funding_rank']['ok']} (cut={caus['binance_funding_rank']['cut_date']}), "
        f"hl={caus['hl_funding_rank']['ok']}",
        f"Verdict: {verd['status']} | recommend_forward_switch={verd['recommend_forward_switch']}",
        f"snapshot_sha256: {report['snapshot_sha256']}",
    ]
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Section 14C B crypto_book Binance-Funding Re-Rank A/B Benchmark")
    ap.add_argument("--run-local-data", action="store_true", help="Run real local data/funding A/B benchmark")
    ap.add_argument("--data-dir", type=Path, default=None, help="Path to local data/ directory containing funding/")
    ap.add_argument("--json", action="store_true", help="Emit canonical JSON report")
    args = ap.parse_args(argv)

    if not args.run_local_data:
        ap.print_help()
        return 0

    panel = load_local_funding_panel(args.data_dir)
    report = run_ab_benchmark(panel)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(_format_report_text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
