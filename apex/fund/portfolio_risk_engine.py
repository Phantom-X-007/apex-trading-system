"""Offline multi-venue portfolio risk: VaR/CVaR, factor attribution and crisis survival.

Paper/shadow research only. No network I/O, no keys, no orders, no wall clock in pure
functions (callers pass ``now_ms``). Every money, return, VaR/CVaR, crisis PnL and survival
figure is an exact ``decimal.Decimal`` computed in a 50-digit context and quantized on output.
Only the Gaussian quantile/density come from ``statistics.NormalDist`` (float); they are
checked finite and converted to a quantized ``Decimal`` before any arithmetic.

Conventions (see docs/GROUND_TRUTH.md):
  * Returns are fractions of portfolio equity. Sleeve series are *contributions*: the
    portfolio return at step t is ``sum_s w_s * r_{s,t}`` (weights default to 1).
  * Losses are positive: ``L = -r``. VaR and CVaR are reported floored at 0, so
    ``CVaR >= VaR >= 0`` always holds.
  * Historical VaR at confidence c is the m-th worst loss and CVaR (expected shortfall) the
    mean of the m worst losses, with ``m = max(1, ceil((1 - c) * n))``. Ties are broken by
    the earlier index so results are deterministic.
  * Parametric VaR is ``z * sigma - mu`` (sample sigma, ddof=1). Cornish-Fisher replaces z
    with the skew/excess-kurtosis adjusted quantile of the left tail.
  * Component VaR is the Euler allocation: Gaussian ``z * cov(c_s, r_p) / sigma_p - mu_s`` and
    historical ``mean(-c_s)`` over the portfolio's tail scenarios; both sum to the portfolio
    figure. Diversification benefit is ``sum(standalone) - portfolio``.

Crisis stress (``run_crisis_stress_suite``) treats every venue as its own margin island. There
is NO cross-venue netting of collateral or PnL: a venue is liquidated when its own post-shock
equity is at or below its own post-shock maintenance margin, even when the portfolio is
delta-neutral across venues. A cross-margined counterfactual is reported for information only.

Position keys in ``VenueRiskAccount.positions_usd`` are signed USD notionals. ``"spot:BTC"`` is a
fully funded spot holding (no funding, no maintenance margin); anything else is a perp. A
key with a dex prefix such as ``"xyz:NVDA"`` is a HIP-3 equity perp.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, ROUND_HALF_EVEN, Context, Decimal, InvalidOperation, localcontext
from numbers import Integral
from pathlib import Path
from statistics import NormalDist
from types import MappingProxyType
from typing import Any

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
SCHEMA = "apex.portfolio_risk.v1"

SLEEVES: tuple[str, ...] = ("prop_mm", "cross_venue_arb", "hip3_arb", "hedge_fund_core", "mev_evm")
FACTORS: tuple[str, ...] = (
    "BTC_BETA", "ETH_BETA", "HYPE_ECO", "HIP3_EQUITIES",
    "FUNDING_CARRY", "BASIS_SPREAD", "VOL_GAMMA", "IDIOSYNCRATIC",
)
ASSET_CLASSES: tuple[str, ...] = ("BTC", "ETH", "HYPE", "ALT", "HIP3_EQUITY", "STABLE")

_CTX = Context(prec=50, rounding=ROUND_HALF_EVEN)
_ZERO = Decimal(0)
_ONE = Decimal(1)
_HUNDRED = Decimal(100)
_BP = Decimal("0.0001")
Q_USD = Decimal("0.01")
Q_PCT = Decimal("0.0001")
Q_RET = Decimal("1e-10")
Q_STAT = Decimal("1e-6")
Q_Z = Decimal("1e-12")
_SINGULAR = Decimal("1e-30")
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

_BTC_NAMES = frozenset({"BTC", "WBTC", "UBTC", "XBT", "CBBTC"})
_ETH_NAMES = frozenset({"ETH", "WETH", "UETH", "STETH", "WSTETH"})
_HYPE_NAMES = frozenset({"HYPE", "WHYPE", "KHYPE", "STHYPE", "HFUN", "PURR"})
_STABLE_NAMES = frozenset({"USDC", "USDT", "USDE", "USDH", "DAI", "FDUSD", "USDT0", "USD"})
_ADDRESS_RE = re.compile(r"0x[0-9a-fA-F]{40}")
_FORBIDDEN_WORDS = ("private_key", "privatekey", "mnemonic", "seed_phrase", "api_secret", "password")


class PortfolioRiskError(ValueError):
    """Invalid or unsafe input; the engine fails closed."""


class InsufficientObservationsError(PortfolioRiskError):
    """Fewer return observations than ``min_obs``."""


# ---------------------------------------------------------------------------
# Exact-number helpers
# ---------------------------------------------------------------------------

def _dec(value: object, name: str, *, minimum: Decimal | None = None, maximum: Decimal | None = None) -> Decimal:
    """Strict Decimal: accepts Decimal, integers and numeric strings; rejects bool/float/NaN/Inf."""
    if isinstance(value, bool):
        raise PortfolioRiskError(f"{name} must be a number, not bool")
    if isinstance(value, Decimal):
        number = value
    elif isinstance(value, Integral):
        number = Decimal(int(value))
    elif isinstance(value, str):
        try:
            number = Decimal(value.strip())
        except (InvalidOperation, ValueError) as exc:
            raise PortfolioRiskError(f"{name} must be a numeric string") from exc
    elif isinstance(value, float):
        raise PortfolioRiskError(f"{name} must be Decimal, int or numeric str (floats are not exact)")
    else:
        raise PortfolioRiskError(f"{name} has unsupported type {type(value).__name__}")
    if not number.is_finite():
        raise PortfolioRiskError(f"{name} must be finite")
    if minimum is not None and number < minimum:
        raise PortfolioRiskError(f"{name} must be >= {minimum}")
    if maximum is not None and number > maximum:
        raise PortfolioRiskError(f"{name} must be <= {maximum}")
    return number


def _q(value: Decimal, quantum: Decimal) -> Decimal:
    with localcontext(_CTX):
        out = value.quantize(quantum, rounding=ROUND_HALF_EVEN)
    return abs(out) if out.is_zero() else out


def _pct(fraction: Decimal) -> Decimal:
    with localcontext(_CTX):
        return _q(fraction * _HUNDRED, Q_PCT)


def _float_to_dec(value: float, name: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise PortfolioRiskError(f"{name} is not finite")
    return _q(Decimal(repr(float(value))), Q_Z)


def _z_score(confidence: Decimal) -> Decimal:
    """Upper-tail Gaussian quantile z_c > 0 as an exact quantized Decimal."""
    return _float_to_dec(NormalDist().inv_cdf(float(confidence)), "z-score")


def _phi(z: Decimal) -> Decimal:
    return _float_to_dec(NormalDist().pdf(float(z)), "normal density")


def _level_key(confidence: Decimal) -> str:
    with localcontext(_CTX):
        text = format((confidence * _HUNDRED).normalize(), "f")
    return text


def _integer(value: object, name: str, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, Integral) or int(value) < minimum:
        raise PortfolioRiskError(f"{name} must be an integer >= {minimum}")
    return int(value)


def _frozen_map(mapping: Mapping[str, object], name: str, **bounds: Decimal) -> Mapping[str, Decimal]:
    if not isinstance(mapping, Mapping):
        raise PortfolioRiskError(f"{name} must be a mapping")
    out: dict[str, Decimal] = {}
    for key in sorted(mapping):
        if not isinstance(key, str) or not key.strip():
            raise PortfolioRiskError(f"{name} keys must be non-empty strings")
        out[key] = _dec(mapping[key], f"{name}[{key}]", **bounds)
    return MappingProxyType(out)


# ---------------------------------------------------------------------------
# Configuration, accounts and scenarios
# ---------------------------------------------------------------------------

_DEFAULT_UNWIND_BP = {"BTC": "2", "ETH": "3", "HYPE": "8", "ALT": "10", "HIP3_EQUITY": "10", "STABLE": "1"}
_DEFAULT_BETA_TO_BTC = {"BTC": "1", "ETH": "1.2", "HYPE": "1.5", "ALT": "1.4", "HIP3_EQUITY": "0.3", "STABLE": "0"}
_CLASS_FACTOR = {
    "BTC": "BTC_BETA", "ETH": "ETH_BETA", "HYPE": "HYPE_ECO",
    "HIP3_EQUITY": "HIP3_EQUITIES", "ALT": "IDIOSYNCRATIC",
}


@dataclass(frozen=True)
class RiskConfig:
    """Engine parameters. All numeric fields are exact Decimals (validated on construction)."""

    confidence_levels: tuple[Decimal, ...] = (Decimal("0.95"), Decimal("0.99"))
    min_obs: int = 30
    digest_window: int = 60
    allowed_sleeves: tuple[str, ...] = SLEEVES
    funding_hours: int = 8
    liquidation_recovery_pct: Decimal = Decimal(0)
    unwind_cost_bp: Mapping[str, Decimal] = field(default_factory=lambda: dict(_DEFAULT_UNWIND_BP))
    beta_to_btc: Mapping[str, Decimal] = field(default_factory=lambda: dict(_DEFAULT_BETA_TO_BTC))
    asset_class_overrides: Mapping[str, str] = field(default_factory=dict)
    hhi_flag: Decimal = Decimal("0.25")
    venue_share_flag: Decimal = Decimal("0.5")
    factor_net_limit_pct: Decimal = Decimal(100)
    grade_cvar99_pct: tuple[Decimal, Decimal, Decimal] = (Decimal(3), Decimal(5), Decimal(8))

    def __post_init__(self) -> None:
        levels = tuple(
            _dec(c, "confidence_level", minimum=Decimal("0.5")) for c in self.confidence_levels
        )
        if not levels or any(c >= _ONE or c <= Decimal("0.5") for c in levels) or len(set(levels)) != len(levels):
            raise PortfolioRiskError("confidence_levels must be distinct values in (0.5, 1)")
        object.__setattr__(self, "confidence_levels", tuple(sorted(levels)))
        object.__setattr__(self, "min_obs", _integer(self.min_obs, "min_obs", 3))
        object.__setattr__(self, "digest_window", _integer(self.digest_window, "digest_window", 3))
        object.__setattr__(self, "funding_hours", _integer(self.funding_hours, "funding_hours", 0))
        sleeves = tuple(self.allowed_sleeves)
        if not sleeves or any(not isinstance(s, str) or not s for s in sleeves):
            raise PortfolioRiskError("allowed_sleeves must be non-empty strings")
        object.__setattr__(self, "allowed_sleeves", sleeves)
        object.__setattr__(self, "liquidation_recovery_pct",
                           _dec(self.liquidation_recovery_pct, "liquidation_recovery_pct", minimum=_ZERO, maximum=_HUNDRED))
        for name in ("unwind_cost_bp", "beta_to_btc"):
            mapping = _frozen_map(getattr(self, name), name, minimum=_ZERO)
            missing = [c for c in ASSET_CLASSES if c not in mapping]
            if missing:
                raise PortfolioRiskError(f"{name} missing asset classes {missing}")
            object.__setattr__(self, name, mapping)
        overrides = {}
        for sym, cls in dict(self.asset_class_overrides).items():
            if not isinstance(sym, str) or cls not in ASSET_CLASSES:
                raise PortfolioRiskError(f"asset_class_overrides[{sym!r}] must map to one of {ASSET_CLASSES}")
            overrides[sym.upper()] = cls
        object.__setattr__(self, "asset_class_overrides", MappingProxyType(overrides))
        object.__setattr__(self, "hhi_flag", _dec(self.hhi_flag, "hhi_flag", minimum=_ZERO, maximum=_ONE))
        object.__setattr__(self, "venue_share_flag", _dec(self.venue_share_flag, "venue_share_flag", minimum=_ZERO, maximum=_ONE))
        object.__setattr__(self, "factor_net_limit_pct", _dec(self.factor_net_limit_pct, "factor_net_limit_pct", minimum=_ZERO))
        grades = tuple(_dec(g, "grade_cvar99_pct", minimum=_ZERO) for g in self.grade_cvar99_pct)
        if len(grades) != 3 or not grades[0] <= grades[1] <= grades[2]:
            raise PortfolioRiskError("grade_cvar99_pct must be three ascending thresholds")
        object.__setattr__(self, "grade_cvar99_pct", grades)


DEFAULT_CONFIG = RiskConfig()


@dataclass(frozen=True)
class VenueRiskAccount:
    """One venue's isolated margin account. Collateral never crosses to another venue."""

    venue: str
    equity_usd: Decimal
    maintenance_margin_rate: Decimal
    positions_usd: Mapping[str, Decimal]
    collateral_asset: str = "USDC"
    is_cex: bool = False
    sleeve: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.venue, str) or not self.venue.strip():
            raise PortfolioRiskError("venue must be a non-empty string")
        object.__setattr__(self, "equity_usd", _dec(self.equity_usd, f"{self.venue}.equity_usd", minimum=_ZERO))
        object.__setattr__(self, "maintenance_margin_rate",
                           _dec(self.maintenance_margin_rate, f"{self.venue}.maintenance_margin_rate", minimum=_ZERO, maximum=_ONE))
        object.__setattr__(self, "positions_usd", _frozen_map(self.positions_usd, f"{self.venue}.positions_usd"))
        if not isinstance(self.collateral_asset, str) or not self.collateral_asset.strip():
            raise PortfolioRiskError("collateral_asset must be a non-empty string")
        object.__setattr__(self, "collateral_asset", self.collateral_asset.strip().upper())
        if not isinstance(self.is_cex, bool):
            raise PortfolioRiskError("is_cex must be a bool")
        if self.sleeve is not None and (not isinstance(self.sleeve, str) or not self.sleeve):
            raise PortfolioRiskError("sleeve must be a non-empty string or None")


@dataclass(frozen=True)
class CrisisScenario:
    """A deterministic crisis: per-asset-class price shocks plus venue/collateral frictions."""

    name: str
    description: str
    shocks: Mapping[str, Decimal]
    spread_multiplier: Decimal = Decimal(1)
    correlation: Decimal | None = None
    funding_bp_per_h: Decimal = Decimal(0)
    collateral_haircuts: Mapping[str, Decimal] = field(default_factory=dict)
    basis_spike_bp: Decimal = Decimal(0)
    oracle_gap_bp: Decimal = Decimal(0)
    cex_withdrawal_freeze: bool = False
    cex_counterparty_haircut: Decimal = Decimal(0)

    def __post_init__(self) -> None:
        shocks = _frozen_map(self.shocks, f"{self.name}.shocks", minimum=Decimal(-1))
        bad = [k for k in shocks if k not in ASSET_CLASSES]
        if bad:
            raise PortfolioRiskError(f"{self.name}: unknown asset classes {bad}")
        object.__setattr__(self, "shocks", shocks)
        object.__setattr__(self, "spread_multiplier", _dec(self.spread_multiplier, "spread_multiplier", minimum=_ZERO))
        if self.correlation is not None:
            object.__setattr__(self, "correlation", _dec(self.correlation, "correlation", minimum=Decimal(-1), maximum=_ONE))
        object.__setattr__(self, "funding_bp_per_h", _dec(self.funding_bp_per_h, "funding_bp_per_h"))
        haircuts = _frozen_map(self.collateral_haircuts, f"{self.name}.collateral_haircuts", minimum=_ZERO, maximum=_ONE)
        object.__setattr__(self, "collateral_haircuts", MappingProxyType({k.upper(): v for k, v in haircuts.items()}))
        object.__setattr__(self, "basis_spike_bp", _dec(self.basis_spike_bp, "basis_spike_bp", minimum=_ZERO))
        object.__setattr__(self, "oracle_gap_bp", _dec(self.oracle_gap_bp, "oracle_gap_bp", minimum=_ZERO))
        if not isinstance(self.cex_withdrawal_freeze, bool):
            raise PortfolioRiskError("cex_withdrawal_freeze must be a bool")
        object.__setattr__(self, "cex_counterparty_haircut",
                           _dec(self.cex_counterparty_haircut, "cex_counterparty_haircut", minimum=_ZERO, maximum=_ONE))

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "shocks": dict(self.shocks),
            "spread_multiplier": self.spread_multiplier,
            "correlation": self.correlation,
            "funding_bp_per_h": self.funding_bp_per_h,
            "collateral_haircuts": dict(self.collateral_haircuts),
            "basis_spike_bp": self.basis_spike_bp,
            "oracle_gap_bp": self.oracle_gap_bp,
            "cex_withdrawal_freeze": self.cex_withdrawal_freeze,
            "cex_counterparty_haircut": self.cex_counterparty_haircut,
        }


def _d(text: str) -> Decimal:
    return Decimal(text)


# Asset classes a scenario does not list are not price-shocked (spec values only, no guessing).
CRISIS_SCENARIOS: tuple[CrisisScenario, ...] = (
    CrisisScenario(
        "mar_2020_covid_liquidity_shock",
        "COVID liquidity shock: everything sells, correlations go to one, books thin out.",
        {"BTC": _d("-0.45"), "ETH": _d("-0.52"), "HYPE": _d("-0.60"), "ALT": _d("-0.60")},
        spread_multiplier=_d("4"), correlation=_d("0.95"), funding_bp_per_h=_d("-20"),
        collateral_haircuts={"USDC": _d("0")},
    ),
    CrisisScenario(
        "may_2021_china_leverage_flush",
        "China mining ban and leverage flush.",
        {"BTC": _d("-0.35"), "ETH": _d("-0.45"), "HYPE": _d("-0.55"), "ALT": _d("-0.55")},
        spread_multiplier=_d("3"), funding_bp_per_h=_d("-15"),
    ),
    CrisisScenario(
        "nov_2022_ftx_contagion_freeze",
        "FTX contagion: CEX withdrawals frozen and one CEX balance haircut 20%.",
        {"BTC": _d("-0.25"), "ETH": _d("-0.30"), "HYPE": _d("-0.40"), "ALT": _d("-0.40")},
        cex_withdrawal_freeze=True, cex_counterparty_haircut=_d("0.20"),
    ),
    CrisisScenario(
        "mar_2023_svb_usdc_depeg",
        "SVB failure: USDC collateral haircut 12%, USDT/USDC basis +1200 bp.",
        {"BTC": _d("-0.12")},
        collateral_haircuts={"USDC": _d("0.12")}, basis_spike_bp=_d("1200"),
    ),
    CrisisScenario(
        "aug_2024_yen_carry_unwind",
        "Yen carry unwind: crypto and equity risk sold together.",
        {"BTC": _d("-0.22"), "ETH": _d("-0.30"), "HIP3_EQUITY": _d("-0.12")},
        spread_multiplier=_d("3.5"),
    ),
    CrisisScenario(
        "oct_2025_thin_book_adl_cascade",
        "Thin-book ADL cascade: alts gap down, ADL/slippage 5x, funding pinned at the cap.",
        {"BTC": _d("-0.18"), "HYPE": _d("-0.50"), "ALT": _d("-0.50")},
        spread_multiplier=_d("5"), funding_bp_per_h=_d("-50"),
    ),
    CrisisScenario(
        "hip3_weekend_oracle_gap",
        "HIP-3 weekend: equity perps gap 15% at the open, mark/oracle 300 bp adverse, thin book 5x.",
        {"HIP3_EQUITY": _d("-0.15")},
        spread_multiplier=_d("5"), oracle_gap_bp=_d("300"),
    ),
)


# ---------------------------------------------------------------------------
# Component 1: VaR / CVaR
# ---------------------------------------------------------------------------

def _validate_returns(
    sleeve_returns: Mapping[str, Sequence[object]], cfg: RiskConfig,
) -> tuple[list[str], dict[str, list[Decimal]], int]:
    if not isinstance(sleeve_returns, Mapping) or not sleeve_returns:
        raise PortfolioRiskError("sleeve_returns must be a non-empty mapping of sleeve -> returns")
    names = sorted(sleeve_returns)
    unknown = [n for n in names if n not in cfg.allowed_sleeves]
    if unknown:
        raise PortfolioRiskError(f"unknown sleeves {unknown}; allowed {list(cfg.allowed_sleeves)}")
    series: dict[str, list[Decimal]] = {}
    length = None
    for name in names:
        raw = sleeve_returns[name]
        if isinstance(raw, (str, bytes, Mapping)) or not isinstance(raw, Sequence):
            raise PortfolioRiskError(f"returns for {name} must be a sequence")
        values = [_dec(v, f"{name}[{i}]") for i, v in enumerate(raw)]
        if length is None:
            length = len(values)
        elif len(values) != length:
            raise PortfolioRiskError("all sleeve return series must have the same length")
        series[name] = values
    n = length or 0
    if n < cfg.min_obs:
        raise InsufficientObservationsError(f"need at least {cfg.min_obs} observations, got {n}")
    return names, series, n


def _moments(xs: Sequence[Decimal]) -> dict[str, Decimal]:
    with localcontext(_CTX):
        n = Decimal(len(xs))
        mean = sum(xs, _ZERO) / n
        devs = [x - mean for x in xs]
        ss = sum((d * d for d in devs), _ZERO)
        m2 = ss / n
        sample_var = ss / (n - 1)
        stdev = sample_var.sqrt()
        if m2 == 0:
            skew = kurt = _ZERO
        else:
            m3 = sum((d * d * d for d in devs), _ZERO) / n
            m4 = sum((d * d * d * d for d in devs), _ZERO) / n
            skew = m3 / (m2 * m2.sqrt())
            kurt = m4 / (m2 * m2) - 3
        return {"mean": mean, "stdev": stdev, "skew": skew, "kurt": kurt}


def _tail(losses: Sequence[Decimal], confidence: Decimal) -> tuple[Decimal, Decimal, list[int]]:
    """(VaR, CVaR, tail indices) from positive losses; unfloored."""
    with localcontext(_CTX):
        n = len(losses)
        m = max(1, int(((_ONE - confidence) * n).to_integral_value(rounding=ROUND_CEILING)))
        order = sorted(range(n), key=lambda i: (-losses[i], i))
        tail = order[:m]
        var = losses[order[m - 1]]
        cvar = sum((losses[i] for i in tail), _ZERO) / m
    return var, cvar, tail


def _cornish_fisher_z(z_left: Decimal, skew: Decimal, kurt: Decimal) -> Decimal:
    with localcontext(_CTX):
        z2 = z_left * z_left
        z3 = z2 * z_left
        return (
            z_left
            + (z2 - 1) * skew / 6
            + (z3 - 3 * z_left) * kurt / 24
            - (2 * z3 - 5 * z_left) * skew * skew / 36
        )


def _level_stats(returns: Sequence[Decimal], confidence: Decimal, mom: Mapping[str, Decimal]) -> dict[str, Decimal]:
    """Unfloored fractions for one confidence level."""
    with localcontext(_CTX):
        losses = [-r for r in returns]
        hist_var, hist_cvar, tail = _tail(losses, confidence)
        z = _z_score(confidence)
        gauss_var = z * mom["stdev"] - mom["mean"]
        gauss_cvar = mom["stdev"] * _phi(z) / (_ONE - confidence) - mom["mean"]
        z_cf = _cornish_fisher_z(-z, mom["skew"], mom["kurt"])
        cf_var = -(mom["mean"] + z_cf * mom["stdev"])
    return {
        "hist_var": hist_var, "hist_cvar": hist_cvar, "gauss_var": gauss_var,
        "gauss_cvar": gauss_cvar, "cf_var": cf_var, "z": z, "z_cf": z_cf, "tail": tail,
    }


def _floor0(x: Decimal) -> Decimal:
    return x if x > 0 else _ZERO


def _level_block(stats: Mapping[str, Any], equity: Decimal | None) -> dict[str, Any]:
    block: dict[str, Any] = {
        "hist_var_pct": _pct(_floor0(stats["hist_var"])),
        "hist_cvar_pct": _pct(_floor0(stats["hist_cvar"])),
        "gaussian_var_pct": _pct(_floor0(stats["gauss_var"])),
        "gaussian_cvar_pct": _pct(_floor0(stats["gauss_cvar"])),
        "cornish_fisher_var_pct": _pct(_floor0(stats["cf_var"])),
        "z_score": stats["z"],
        "z_cornish_fisher_left_tail": _q(stats["z_cf"], Q_Z),
        "tail_count": len(stats["tail"]),
    }
    if equity is not None:
        with localcontext(_CTX):
            for key, src in (("hist_var_usd", "hist_var"), ("hist_cvar_usd", "hist_cvar"),
                             ("gaussian_var_usd", "gauss_var"), ("gaussian_cvar_usd", "gauss_cvar"),
                             ("cornish_fisher_var_usd", "cf_var")):
                block[key] = _q(_floor0(stats[src]) * equity, Q_USD)
    return block


def _cov(xs: Sequence[Decimal], ys: Sequence[Decimal]) -> Decimal:
    with localcontext(_CTX):
        n = len(xs)
        mx = sum(xs, _ZERO) / n
        my = sum(ys, _ZERO) / n
        return sum(((x - mx) * (y - my) for x, y in zip(xs, ys)), _ZERO) / (n - 1)


def compute_var_cvar(
    sleeve_returns: Mapping[str, Sequence[object]],
    cfg: RiskConfig | None = None,
    *,
    weights: Mapping[str, object] | None = None,
    portfolio_equity_usd: object | None = None,
) -> dict[str, Any]:
    """Historical, Gaussian and Cornish-Fisher VaR/CVaR plus Euler component VaR per sleeve."""
    cfg = cfg or DEFAULT_CONFIG
    names, series, n = _validate_returns(sleeve_returns, cfg)
    w = {name: _ONE for name in names}
    if weights is not None:
        extra = set(weights) - set(names)
        if extra:
            raise PortfolioRiskError(f"weights for unknown sleeves {sorted(extra)}")
        for name in names:
            if name in weights:
                w[name] = _dec(weights[name], f"weights[{name}]")
    equity = None if portfolio_equity_usd is None else _dec(portfolio_equity_usd, "portfolio_equity_usd", minimum=_ZERO)

    with localcontext(_CTX):
        contrib = {name: [w[name] * r for r in series[name]] for name in names}
        port = [sum((contrib[name][t] for name in names), _ZERO) for t in range(n)]
        port_mom = _moments(port)
        sleeve_mom = {name: _moments(contrib[name]) for name in names}

        portfolio_levels: dict[str, Any] = {}
        sleeves_out: dict[str, Any] = {
            name: {"weight": w[name], "mean_return": _q(sleeve_mom[name]["mean"], Q_RET),
                   "stdev_return": _q(sleeve_mom[name]["stdev"], Q_RET),
                   "skewness": _q(sleeve_mom[name]["skew"], Q_STAT),
                   "excess_kurtosis": _q(sleeve_mom[name]["kurt"], Q_STAT),
                   "standalone": {}, "contribution": {}}
            for name in names
        }
        diversification: dict[str, Any] = {}
        covs = {name: _cov(contrib[name], port) for name in names}

        for conf in cfg.confidence_levels:
            key = _level_key(conf)
            p_stats = _level_stats(port, conf, port_mom)
            portfolio_levels[key] = _level_block(p_stats, equity)
            standalone_stats = {name: _level_stats(contrib[name], conf, sleeve_mom[name]) for name in names}
            sigma_p = port_mom["stdev"]
            z = p_stats["z"]
            raw_port_gauss = p_stats["gauss_var"]
            for name in names:
                sleeves_out[name]["standalone"][key] = _level_block(standalone_stats[name], equity)
                if sigma_p == 0:
                    comp_g = -sleeve_mom[name]["mean"]
                else:
                    comp_g = z * covs[name] / sigma_p - sleeve_mom[name]["mean"]
                comp_h = sum((-contrib[name][t] for t in p_stats["tail"]), _ZERO) / len(p_stats["tail"])
                if w[name] != 0:
                    marginal = comp_g / w[name]
                elif sigma_p == 0:
                    marginal = -_moments(series[name])["mean"]
                else:
                    marginal = z * _cov(series[name], port) / sigma_p - _moments(series[name])["mean"]
                share = None if raw_port_gauss == 0 else _pct(comp_g / raw_port_gauss)
                entry = {
                    "component_gaussian_var_pct": _pct(comp_g),
                    "marginal_gaussian_var_pct": _pct(marginal),
                    "component_hist_cvar_pct": _pct(comp_h),
                    "share_of_portfolio_gaussian_var_pct": share,
                }
                if equity is not None:
                    entry["component_gaussian_var_usd"] = _q(comp_g * equity, Q_USD)
                    entry["component_hist_cvar_usd"] = _q(comp_h * equity, Q_USD)
                sleeves_out[name]["contribution"][key] = entry

            div: dict[str, Any] = {}
            for label, src in (("hist_var", "hist_var"), ("hist_cvar", "hist_cvar"), ("gaussian_var", "gauss_var")):
                standalone_sum = sum((_floor0(standalone_stats[s][src]) for s in names), _ZERO)
                port_val = _floor0(p_stats[src])
                benefit = standalone_sum - port_val
                div[f"sum_standalone_{label}_pct"] = _pct(standalone_sum)
                div[f"portfolio_{label}_pct"] = _pct(port_val)
                div[f"{label}_benefit_pct"] = _pct(benefit)
                div[f"{label}_subadditivity_violated"] = benefit < 0
                if equity is not None:
                    div[f"{label}_benefit_usd"] = _q(benefit * equity, Q_USD)
            diversification[key] = div

    return {
        "n_obs": n,
        "sleeves_included": names,
        "confidence_levels": [_level_key(c) for c in cfg.confidence_levels],
        "loss_convention": "L = -r (positive loss); VaR/CVaR floored at 0",
        "portfolio_equity_usd": None if equity is None else _q(equity, Q_USD),
        "portfolio": {
            "mean_return": _q(port_mom["mean"], Q_RET),
            "stdev_return": _q(port_mom["stdev"], Q_RET),
            "skewness": _q(port_mom["skew"], Q_STAT),
            "excess_kurtosis": _q(port_mom["kurt"], Q_STAT),
            "levels": portfolio_levels,
        },
        "sleeves": sleeves_out,
        "diversification": diversification,
    }


# ---------------------------------------------------------------------------
# Component 2: crisis stress with independent per-venue margin
# ---------------------------------------------------------------------------

def _split_symbol(symbol: str) -> tuple[str, bool]:
    """(underlying, is_spot)."""
    if symbol.lower().startswith("spot:"):
        return symbol[5:].strip(), True
    return symbol.strip(), False


def classify_asset(symbol: str, cfg: RiskConfig | None = None) -> str:
    """Map a position key to one of ASSET_CLASSES (override > HIP-3 dex prefix > name tables > ALT)."""
    cfg = cfg or DEFAULT_CONFIG
    base, _ = _split_symbol(symbol)
    upper = base.upper()
    if upper in cfg.asset_class_overrides:
        return cfg.asset_class_overrides[upper]
    if ":" in base:
        return "HIP3_EQUITY"
    for suffix in ("-PERP", "-USD", "-USDT", "-USDC", "/USDT", "/USDC", "USDT", "PERP"):
        if upper.endswith(suffix) and len(upper) > len(suffix):
            upper = upper[: -len(suffix)]
            break
    if upper in _BTC_NAMES:
        return "BTC"
    if upper in _ETH_NAMES:
        return "ETH"
    if upper in _HYPE_NAMES:
        return "HYPE"
    if upper in _STABLE_NAMES:
        return "STABLE"
    return "ALT"


def _underlying_key(symbol: str, cfg: RiskConfig) -> str:
    base, _ = _split_symbol(symbol)
    cls = classify_asset(symbol, cfg)
    return cls if cls in ("BTC", "ETH") else base.upper()


def _validate_accounts(accounts: Sequence[VenueRiskAccount]) -> list[VenueRiskAccount]:
    if isinstance(accounts, (str, bytes, Mapping)) or not isinstance(accounts, Sequence) or not accounts:
        raise PortfolioRiskError("accounts must be a non-empty sequence of VenueRiskAccount")
    seen: set[str] = set()
    for acct in accounts:
        if not isinstance(acct, VenueRiskAccount):
            raise PortfolioRiskError("accounts must contain VenueRiskAccount instances")
        if acct.venue in seen:
            raise PortfolioRiskError(f"duplicate venue {acct.venue!r}: each venue is one isolated margin account")
        seen.add(acct.venue)
    return sorted(accounts, key=lambda a: a.venue)


def _stress_venue(
    acct: VenueRiskAccount, sc: CrisisScenario, cfg: RiskConfig, counterparty_hit: bool, hours: int,
) -> dict[str, Any]:
    with localcontext(_CTX):
        price_pnl = funding_pnl = unwind_cost = oracle_loss = basis_loss = _ZERO
        post_perp_gross = post_gross = spot_value = _ZERO
        for symbol, notional in acct.positions_usd.items():
            base, is_spot = _split_symbol(symbol)
            cls = classify_asset(symbol, cfg)
            if cls == "STABLE":
                shock = -sc.collateral_haircuts.get(base.upper(), _ZERO)
                if base.upper() not in sc.collateral_haircuts:
                    basis_loss += abs(notional) * sc.basis_spike_bp * _BP
            else:
                shock = sc.shocks.get(cls, _ZERO)
            price_pnl += notional * shock
            post_notional = abs(notional * (_ONE + shock))
            post_gross += post_notional
            unwind_cost += post_notional * cfg.unwind_cost_bp[cls] * sc.spread_multiplier * _BP
            if cls == "HIP3_EQUITY":
                oracle_loss += abs(notional) * sc.oracle_gap_bp * _BP
            if is_spot:
                spot_value += notional
            else:
                post_perp_gross += post_notional
                funding_pnl += -notional * sc.funding_bp_per_h * _BP * hours
        cash = acct.equity_usd - spot_value
        haircut_loss = _floor0(cash) * sc.collateral_haircuts.get(acct.collateral_asset, _ZERO)
        equity_after = acct.equity_usd + price_pnl + funding_pnl - unwind_cost - oracle_loss - basis_loss - haircut_loss
        counterparty_loss = _floor0(equity_after) * sc.cex_counterparty_haircut if counterparty_hit else _ZERO
        post_equity = equity_after - counterparty_loss
        post_mm = acct.maintenance_margin_rate * post_perp_gross
        has_positions = any(v != 0 for v in acct.positions_usd.values())
        liquidated = (has_positions and post_equity <= post_mm) or post_equity < 0
        if liquidated:
            final_equity = _floor0(post_equity) * cfg.liquidation_recovery_pct / _HUNDRED
        else:
            final_equity = post_equity
        if acct.equity_usd > 0:
            headroom = _pct((post_equity - post_mm) / acct.equity_usd)
        else:
            headroom = _ZERO if not has_positions else _q(-_HUNDRED, Q_PCT)
        ratio = None if post_mm == 0 else _q(post_equity / post_mm, Q_STAT)
        return {
            "venue": acct.venue,
            "is_cex": acct.is_cex,
            "collateral_asset": acct.collateral_asset,
            "pre_equity_usd": _q(acct.equity_usd, Q_USD),
            "price_pnl_usd": _q(price_pnl, Q_USD),
            "funding_pnl_usd": _q(funding_pnl, Q_USD),
            "unwind_cost_usd": _q(unwind_cost, Q_USD),
            "oracle_gap_loss_usd": _q(oracle_loss, Q_USD),
            "basis_loss_usd": _q(basis_loss, Q_USD),
            "collateral_haircut_loss_usd": _q(haircut_loss, Q_USD),
            "counterparty_loss_usd": _q(counterparty_loss, Q_USD),
            "post_shock_equity_usd": _q(post_equity, Q_USD),
            "post_shock_mm_usd": _q(post_mm, Q_USD),
            "margin_ratio": ratio,
            "margin_headroom_pct": headroom,
            "liquidated": liquidated,
            "final_equity_usd": _q(final_equity, Q_USD),
            "frozen": bool(sc.cex_withdrawal_freeze and acct.is_cex),
            "_raw": {"post_equity": post_equity, "final": final_equity, "post_mm": post_mm,
                     "pre": acct.equity_usd},
        }


def _net_delta(accounts: Sequence[VenueRiskAccount], cfg: RiskConfig) -> Decimal:
    with localcontext(_CTX):
        return sum(
            (v for a in accounts for s, v in a.positions_usd.items() if classify_asset(s, cfg) != "STABLE"),
            _ZERO,
        )


def run_crisis_stress(
    accounts: Sequence[VenueRiskAccount], scenario: CrisisScenario, cfg: RiskConfig | None = None,
) -> dict[str, Any]:
    """Apply one crisis independently to every venue. No cross-venue margin netting."""
    cfg = cfg or DEFAULT_CONFIG
    if not isinstance(scenario, CrisisScenario):
        raise PortfolioRiskError("scenario must be a CrisisScenario")
    accts = _validate_accounts(accounts)
    hours = cfg.funding_hours
    hit_venue = None
    if scenario.cex_counterparty_haircut > 0:
        cex = [a for a in accts if a.is_cex]
        if cex:
            hit_venue = sorted(cex, key=lambda a: (-a.equity_usd, a.venue))[0].venue
    venues = [_stress_venue(a, scenario, cfg, a.venue == hit_venue, hours) for a in accts]
    with localcontext(_CTX):
        pre_total = sum((a.equity_usd for a in accts), _ZERO)
        post_total = sum((v["_raw"]["final"] for v in venues), _ZERO)
        pnl = post_total - pre_total
        drawdown = _ZERO if pre_total == 0 else _floor0(-pnl) / pre_total
        liquidated = [v["venue"] for v in venues if v["liquidated"]]
        survived_equity = sum((v["_raw"]["pre"] for v in venues if not v["liquidated"]), _ZERO)
        score = _ZERO if pre_total == 0 else survived_equity / pre_total
        frozen_equity = sum((_floor0(v["_raw"]["final"]) for v in venues if v["frozen"]), _ZERO)
        # Counterfactual only: what a (non-existent) single cross-margined account would report.
        net_equity = sum((v["_raw"]["post_equity"] for v in venues), _ZERO)
        net_mm = sum((v["_raw"]["post_mm"] for v in venues), _ZERO)
        any_positions = any(val != 0 for a in accts for val in a.positions_usd.values())
        cross_survives = not ((any_positions and net_equity <= net_mm) or net_equity < 0)
    for v in venues:
        del v["_raw"]
    survived = not liquidated and post_total > 0
    return {
        "scenario": scenario.name,
        "description": scenario.description,
        "parameters": scenario.as_dict(),
        "cross_venue_margin_netting": False,
        "funding_hours": hours,
        "portfolio_net_delta_usd": _q(_net_delta(accts, cfg), Q_USD),
        "pre_equity_usd": _q(pre_total, Q_USD),
        "post_equity_usd": _q(post_total, Q_USD),
        "portfolio_pnl_usd": _q(pnl, Q_USD),
        "portfolio_drawdown_pct": _pct(drawdown),
        "worst_venue_margin_headroom_pct": min(v["margin_headroom_pct"] for v in venues),
        "liquidated_venues": liquidated,
        "counterparty_haircut_venue": hit_venue,
        "frozen_venues": [v["venue"] for v in venues if v["frozen"]],
        "frozen_equity_usd": _q(frozen_equity, Q_USD),
        "withdrawable_equity_usd": _q(_floor0(post_total) - frozen_equity, Q_USD),
        "survived": survived,
        "survival_score_pct": _pct(score),
        "cross_margin_counterfactual_survived": cross_survives,
        "venues": venues,
    }


def run_crisis_stress_suite(
    accounts: Sequence[VenueRiskAccount],
    cfg: RiskConfig | None = None,
    scenarios: Sequence[CrisisScenario] = CRISIS_SCENARIOS,
) -> dict[str, Any]:
    """Run every crisis; each venue survives or dies on its own margin."""
    cfg = cfg or DEFAULT_CONFIG
    if not scenarios:
        raise PortfolioRiskError("scenarios must be non-empty")
    names = [s.name for s in scenarios]
    if len(set(names)) != len(names):
        raise PortfolioRiskError("scenario names must be unique")
    results = [run_crisis_stress(accounts, s, cfg) for s in scenarios]
    worst = sorted(results, key=lambda r: (r["survival_score_pct"], -r["portfolio_drawdown_pct"], r["scenario"]))[0]
    vulnerable = sorted({v for r in results for v in r["liquidated_venues"]})
    return {
        "cross_venue_margin_netting": False,
        "scenarios_total": len(results),
        "survived_count": sum(1 for r in results if r["survived"]),
        "worst_crisis": worst["scenario"],
        "worst_drawdown_pct": max(r["portfolio_drawdown_pct"] for r in results),
        "liquidation_vulnerable_venues": vulnerable,
        "results": {r["scenario"]: r for r in results},
    }


# ---------------------------------------------------------------------------
# Component 3: factor exposure and return attribution
# ---------------------------------------------------------------------------

def _hhi(weights: Mapping[str, Decimal]) -> Decimal:
    with localcontext(_CTX):
        total = sum(weights.values(), _ZERO)
        if total == 0:
            return _ZERO
        return sum(((v / total) ** 2 for v in weights.values()), _ZERO)


def _exposures(accounts: Sequence[VenueRiskAccount], cfg: RiskConfig) -> dict[str, dict[str, Decimal]]:
    with localcontext(_CTX):
        out = {f: {"net_usd": _ZERO, "gross_usd": _ZERO, "beta_adjusted_usd": _ZERO} for f in FACTORS}
        legs: dict[str, dict[str, Any]] = {}
        for acct in accounts:
            for symbol, notional in acct.positions_usd.items():
                _, is_spot = _split_symbol(symbol)
                cls = classify_asset(symbol, cfg)
                if cls == "STABLE":
                    out["BASIS_SPREAD"]["gross_usd"] += abs(notional)
                    out["BASIS_SPREAD"]["net_usd"] += abs(notional)
                    continue
                factor = _CLASS_FACTOR[cls]
                out[factor]["net_usd"] += notional
                out[factor]["gross_usd"] += abs(notional)
                out[factor]["beta_adjusted_usd"] += notional * cfg.beta_to_btc[cls]
                if not is_spot:
                    out["FUNDING_CARRY"]["net_usd"] += notional
                    out["FUNDING_CARRY"]["gross_usd"] += abs(notional)
                leg = legs.setdefault(_underlying_key(symbol, cfg), {"long": _ZERO, "short": _ZERO})
                leg["long" if notional > 0 else "short"] += abs(notional)
        for leg in legs.values():
            matched = min(leg["long"], leg["short"])
            out["BASIS_SPREAD"]["net_usd"] += matched
            out["BASIS_SPREAD"]["gross_usd"] += 2 * matched
        return out


def _solve(a: list[list[Decimal]], b: list[Decimal]) -> list[Decimal]:
    with localcontext(_CTX):
        k = len(b)
        m = [row[:] + [b[i]] for i, row in enumerate(a)]
        for col in range(k):
            pivot = max(range(col, k), key=lambda r: abs(m[r][col]))
            if abs(m[pivot][col]) < _SINGULAR:
                raise PortfolioRiskError("factor returns are collinear or constant (singular design)")
            m[col], m[pivot] = m[pivot], m[col]
            for r in range(k):
                if r != col and m[r][col] != 0:
                    ratio = m[r][col] / m[col][col]
                    m[r] = [x - ratio * y for x, y in zip(m[r], m[col])]
        return [m[i][k] / m[i][i] for i in range(k)]


def _regress(y: Sequence[Decimal], factors: Mapping[str, Sequence[Decimal]]) -> dict[str, Any]:
    names = sorted(factors)
    n = len(y)
    with localcontext(_CTX):
        cols = [[_ONE] * n] + [list(factors[f]) for f in names]
        k = len(cols)
        xtx = [[sum((cols[i][t] * cols[j][t] for t in range(n)), _ZERO) for j in range(k)] for i in range(k)]
        xty = [sum((cols[i][t] * y[t] for t in range(n)), _ZERO) for i in range(k)]
        coef = _solve(xtx, xty)
        fitted = [sum((coef[i] * cols[i][t] for i in range(k)), _ZERO) for t in range(n)]
        mean_y = sum(y, _ZERO) / n
        sst = sum(((v - mean_y) ** 2 for v in y), _ZERO)
        ssr = sum(((v - f) ** 2 for v, f in zip(y, fitted)), _ZERO)
        r2 = None if sst == 0 else _q(_ONE - ssr / sst, Q_STAT)
        total = sum(y, _ZERO)
        factor_pnl = {f: coef[i + 1] * sum(factors[f], _ZERO) for i, f in enumerate(names)}
        idio = total - sum(factor_pnl.values(), _ZERO)
    return {
        "alpha_per_period": _q(coef[0], Q_RET),
        "betas": {f: _q(coef[i + 1], Q_STAT) for i, f in enumerate(names)},
        "r_squared": r2,
        "total_return_pct": _pct(total),
        "factor_pnl_pct": {f: _pct(v) for f, v in factor_pnl.items()},
        "idiosyncratic_pnl_pct": _pct(idio),
    }


def compute_factor_attribution(
    accounts: Sequence[VenueRiskAccount],
    cfg: RiskConfig | None = None,
    *,
    sleeve_returns: Mapping[str, Sequence[object]] | None = None,
    factor_returns: Mapping[str, Sequence[object]] | None = None,
) -> dict[str, Any]:
    """Factor exposures (net, gross, BTC-beta-adjusted USD), HHI concentration and optional OLS attribution.

    FUNDING_CARRY net is signed perp notional (negative receives positive funding). BASIS_SPREAD
    is matched long/short notional per underlying plus gross stablecoin legs. VOL_GAMMA has no
    position-based exposure (no options in ``positions_usd``); it enters via ``factor_returns``.
    """
    cfg = cfg or DEFAULT_CONFIG
    accts = _validate_accounts(accounts)
    with localcontext(_CTX):
        equity = sum((a.equity_usd for a in accts), _ZERO)
        venue_gross = {a.venue: sum((abs(v) for v in a.positions_usd.values()), _ZERO) for a in accts}
        asset_gross: dict[str, Decimal] = {}
        for a in accts:
            for s, v in a.positions_usd.items():
                key = _underlying_key(s, cfg)
                asset_gross[key] = asset_gross.get(key, _ZERO) + abs(v)
        total_gross = sum(venue_gross.values(), _ZERO)
        exposures = _exposures(accts, cfg)
        hhi_venue = _hhi(venue_gross)
        hhi_asset = _hhi(asset_gross)

        flags: list[str] = []
        if hhi_venue > cfg.hhi_flag:
            flags.append("VENUE_HHI_HIGH")
        if hhi_asset > cfg.hhi_flag:
            flags.append("ASSET_HHI_HIGH")
        if total_gross > 0:
            for venue, g in sorted(venue_gross.items()):
                if g / total_gross > cfg.venue_share_flag:
                    flags.append(f"VENUE_SHARE_HIGH:{venue}")
        factors_out: dict[str, Any] = {}
        for f in FACTORS:
            e = exposures[f]
            net_pct = None if equity == 0 else _pct(e["net_usd"] / equity)
            directional = f in _CLASS_FACTOR.values()
            if directional and net_pct is not None and abs(net_pct) > cfg.factor_net_limit_pct:
                flags.append(f"FACTOR_CONCENTRATION:{f}")
            factors_out[f] = {
                "net_usd": _q(e["net_usd"], Q_USD),
                "gross_usd": _q(e["gross_usd"], Q_USD),
                "beta_adjusted_usd": _q(e["beta_adjusted_usd"], Q_USD),
                "net_pct_of_equity": net_pct,
                "directional": directional,
            }
        btc_equiv = sum((exposures[f]["beta_adjusted_usd"] for f in FACTORS), _ZERO)

        by_sleeve: dict[str, Any] = {}
        for sleeve in sorted({a.sleeve or "unassigned" for a in accts}):
            members = [a for a in accts if (a.sleeve or "unassigned") == sleeve]
            ex = _exposures(members, cfg)
            by_sleeve[sleeve] = {
                "venues": [a.venue for a in members],
                "equity_usd": _q(sum((a.equity_usd for a in members), _ZERO), Q_USD),
                "gross_usd": _q(sum((venue_gross[a.venue] for a in members), _ZERO), Q_USD),
                "net_directional_usd": _q(sum((ex[f]["net_usd"] for f in _CLASS_FACTOR.values()), _ZERO), Q_USD),
                "beta_adjusted_usd": _q(sum((ex[f]["beta_adjusted_usd"] for f in FACTORS), _ZERO), Q_USD),
            }

    out: dict[str, Any] = {
        "total_equity_usd": _q(equity, Q_USD),
        "total_gross_usd": _q(total_gross, Q_USD),
        "gross_leverage": None if equity == 0 else _q(total_gross / equity, Q_STAT),
        "btc_equivalent_usd": _q(btc_equiv, Q_USD),
        "factors": factors_out,
        "hhi_venue": _q(hhi_venue, Q_STAT),
        "hhi_asset": _q(hhi_asset, Q_STAT),
        "venue_count": sum(1 for g in venue_gross.values() if g > 0),
        "asset_count": sum(1 for g in asset_gross.values() if g > 0),
        "concentration_flags": flags,
        "by_sleeve": by_sleeve,
        "return_attribution": None,
    }

    if factor_returns is not None:
        if sleeve_returns is None:
            raise PortfolioRiskError("factor_returns needs sleeve_returns")
        names, series, n = _validate_returns(sleeve_returns, cfg)
        if not isinstance(factor_returns, Mapping) or not factor_returns:
            raise PortfolioRiskError("factor_returns must be a non-empty mapping")
        fr: dict[str, list[Decimal]] = {}
        for f in sorted(factor_returns):
            if f not in FACTORS or f == "IDIOSYNCRATIC":
                raise PortfolioRiskError(f"unknown regression factor {f!r}")
            vals = [_dec(v, f"{f}[{i}]") for i, v in enumerate(factor_returns[f])]
            if len(vals) != n:
                raise PortfolioRiskError("factor return series must match sleeve return length")
            fr[f] = vals
        if n <= len(fr) + 1:
            raise InsufficientObservationsError("need more observations than regression parameters")
        with localcontext(_CTX):
            port = [sum((series[s][t] for s in names), _ZERO) for t in range(n)]
        out["return_attribution"] = {
            "portfolio": _regress(port, fr),
            "sleeves": {s: _regress(series[s], fr) for s in names},
        }
    return out


# ---------------------------------------------------------------------------
# Component 4: snapshot, causal digest, CLI
# ---------------------------------------------------------------------------

def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise PortfolioRiskError("non-finite Decimal in report")
        return format(value, "f")
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, float):
        raise PortfolioRiskError("float leaked into report")
    return value


def canonical_sha256(payload: Mapping[str, Any]) -> str:
    text = json.dumps(_jsonable(payload), sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _risk_grade(survived: int, total: int, cvar99: Decimal, cfg: RiskConfig) -> str:
    a, b, c = cfg.grade_cvar99_pct
    if survived == total and cvar99 <= a:
        return "A"
    if survived >= total - 1 and cvar99 <= b:
        return "B"
    if survived >= total - 2 and cvar99 <= c:
        return "C"
    if 2 * survived >= total:
        return "D"
    return "F"


def _correlation_stressed_var(standalone_pct: Sequence[Decimal], rho: Decimal) -> Decimal:
    with localcontext(_CTX):
        total = sum((v * v for v in standalone_pct), _ZERO)
        for i, vi in enumerate(standalone_pct):
            for j, vj in enumerate(standalone_pct):
                if i != j:
                    total += rho * vi * vj
        return _q(_floor0(total).sqrt(), Q_PCT)


def build_portfolio_risk_snapshot(
    accounts: Sequence[VenueRiskAccount],
    sleeve_returns: Mapping[str, Sequence[object]],
    now_ms: int,
    cfg: RiskConfig | None = None,
    *,
    weights: Mapping[str, object] | None = None,
    factor_returns: Mapping[str, Sequence[object]] | None = None,
) -> dict[str, Any]:
    """Canonical ``apex.portfolio_risk.v1`` report (JSON-safe strings for every Decimal)."""
    cfg = cfg or DEFAULT_CONFIG
    now_ms = _integer(now_ms, "now_ms", 0)
    accts = _validate_accounts(accounts)
    equity = sum((a.equity_usd for a in accts), _ZERO)
    var_cvar = compute_var_cvar(sleeve_returns, cfg, weights=weights, portfolio_equity_usd=equity)
    stress = run_crisis_stress_suite(accts, cfg)
    factors = compute_factor_attribution(accts, cfg, sleeve_returns=sleeve_returns, factor_returns=factor_returns)

    top = _level_key(cfg.confidence_levels[-1])
    standalone_top = [
        Decimal(var_cvar["sleeves"][s]["standalone"][top]["gaussian_var_pct"]) for s in var_cvar["sleeves_included"]
    ]
    corr_stress = {
        name: {"correlation": r["parameters"]["correlation"],
               f"correlation_stressed_gaussian_var_{top}_pct": _correlation_stressed_var(
                   standalone_top, r["parameters"]["correlation"])}
        for name, r in stress["results"].items() if r["parameters"]["correlation"] is not None
    }
    stress["correlation_stress"] = corr_stress

    p_top = var_cvar["portfolio"]["levels"][top]
    summary = {
        "risk_grade": _risk_grade(stress["survived_count"], stress["scenarios_total"], p_top["hist_cvar_pct"], cfg),
        "worst_crisis": stress["worst_crisis"],
        "survived_crises_count": stress["survived_count"],
        "crises_total": stress["scenarios_total"],
        f"var_{top}_pct": p_top["hist_var_pct"],
        f"cvar_{top}_pct": p_top["hist_cvar_pct"],
        "var_99_pct": var_cvar["portfolio"]["levels"].get("99", p_top)["hist_var_pct"],
        "cvar_99_pct": var_cvar["portfolio"]["levels"].get("99", p_top)["hist_cvar_pct"],
        "cornish_fisher_var_99_pct": var_cvar["portfolio"]["levels"].get("99", p_top)["cornish_fisher_var_pct"],
        "liquidation_vulnerable_venues": stress["liquidation_vulnerable_venues"],
        "total_equity_usd": _q(equity, Q_USD),
        "hhi_venue": factors["hhi_venue"],
        "concentration_flags": factors["concentration_flags"],
    }
    payload: dict[str, Any] = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "cross_venue_margin_netting": False,
        "as_of_ms": now_ms,
        "as_of_utc": (_EPOCH + timedelta(milliseconds=now_ms)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")[:-4] + "Z",
        "config": {
            "confidence_levels": [_level_key(c) for c in cfg.confidence_levels],
            "min_obs": cfg.min_obs,
            "funding_hours": cfg.funding_hours,
            "liquidation_recovery_pct": cfg.liquidation_recovery_pct,
        },
        "var_cvar": var_cvar,
        "crisis_stress": stress,
        "factor_attribution": factors,
        "summary": summary,
    }
    payload = _jsonable(payload)
    digest = canonical_sha256(payload)
    payload["summary"]["snapshot_sha256"] = digest
    payload["snapshot_sha256"] = digest
    json.dumps(payload, allow_nan=False)
    return payload


def verify_snapshot_sha256(snapshot: Mapping[str, Any]) -> bool:
    body = json.loads(json.dumps(snapshot))
    claimed = body.pop("snapshot_sha256", None)
    body.get("summary", {}).pop("snapshot_sha256", None)
    return claimed is not None and canonical_sha256(body) == claimed


def risk_digest_series(
    return_history_frames: Sequence[Mapping[str, object]], cfg: RiskConfig | None = None,
) -> list[Decimal]:
    """Causal per-row risk digest for ``apex.replay_harness.prove_causality``.

    Row i is the historical CVaR (highest configured confidence, pct) of the portfolio
    return over the trailing ``digest_window`` rows ending at i, or 0 while fewer than
    ``min_obs`` rows are available. Each frame maps sleeve -> return; non-sleeve keys
    (timestamps etc.) are ignored. Only rows <= i are read.
    """
    cfg = cfg or DEFAULT_CONFIG
    frames = list(return_history_frames)
    conf = cfg.confidence_levels[-1]
    port: list[Decimal] = []
    out: list[Decimal] = []
    with localcontext(_CTX):
        for i, frame in enumerate(frames):
            if not isinstance(frame, Mapping):
                raise PortfolioRiskError(f"frame {i} must be a mapping")
            port.append(sum(
                (_dec(v, f"frame[{i}][{k}]") for k, v in frame.items() if k in cfg.allowed_sleeves), _ZERO,
            ))
            window = port[max(0, i + 1 - cfg.digest_window): i + 1]
            if len(window) < cfg.min_obs:
                out.append(_q(_ZERO, Q_PCT))
                continue
            _, cvar, _ = _tail([-r for r in window], conf)
            out.append(_pct(_floor0(cvar)))
    return out


def _assert_viewer_safe(report: Mapping[str, Any]) -> None:
    text = json.dumps(report).lower()
    if _ADDRESS_RE.search(text) or any(word in text for word in _FORBIDDEN_WORDS):
        raise PortfolioRiskError("report is not viewer-safe (address or secret-like field)")


def write_report_atomic(path: str | os.PathLike[str], report: Mapping[str, Any]) -> Path:
    """Write the report via a same-directory temp file, fsync, then os.replace."""
    _assert_viewer_safe(report)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
    fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return target


# ---------------------------------------------------------------------------
# Wave 30-A Opt-In Hooks: Drawdown Velocity & Unified Risk Mesh Integration
# ---------------------------------------------------------------------------

_MESH_DEFCON_LEVELS = frozenset({
    "DEFCON_5_NOMINAL",
    "DEFCON_4_GUARDED",
    "DEFCON_3_ELEVATED",
    "DEFCON_2_SEVERE",
    "DEFCON_1_LOCKDOWN",
})


def compute_drawdown_velocity(
    sleeve_returns: Mapping[str, Sequence[object]],
    cfg: RiskConfig | None = None,
    *,
    weights: Mapping[str, object] | None = None,
    window_bars: int = 5,
) -> dict[str, Any]:
    """Opt-in exact-Decimal drawdown and trailing drawdown velocity (positive pct/bar on loss).

    Strictly causal over the supplied sleeve return series; never reads wall clock or future bars.
    """
    cfg = cfg or DEFAULT_CONFIG
    window = _integer(window_bars, "window_bars", 1)
    names, series, n = _validate_returns(sleeve_returns, cfg)
    w = {name: _ONE for name in names}
    if weights is not None:
        extra = set(weights) - set(names)
        if extra:
            raise PortfolioRiskError(f"weights for unknown sleeves {sorted(extra)}")
        for name in names:
            if name in weights:
                w[name] = _dec(weights[name], f"weights[{name}]")

    with localcontext(_CTX):
        equity = _ONE
        peak = _ONE
        max_dd = _ZERO
        dd_series: list[Decimal] = []
        for t in range(n):
            port_ret = sum((w[name] * series[name][t] for name in names), _ZERO)
            equity = equity * (_ONE + port_ret)
            if equity <= _ZERO:
                equity = _ZERO
                dd = _ONE
            else:
                if equity > peak:
                    peak = equity
                dd = _ZERO if peak == _ZERO else _floor0((peak - equity) / peak)
            if dd > max_dd:
                max_dd = dd
            dd_series.append(dd)

        eff_window = min(window, n)
        if eff_window <= 1:
            dd_change = dd_series[-1]
        else:
            dd_change = _floor0(dd_series[-1] - dd_series[-eff_window])
        velocity = dd_change / Decimal(eff_window)

    return {
        "n_obs": n,
        "window_bars": eff_window,
        "current_drawdown_pct": _pct(dd_series[-1]),
        "max_drawdown_pct": _pct(max_dd),
        "dd_velocity_pct_per_bar": _pct(velocity),
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
    }


def extract_portfolio_risk_mesh_signal(
    snapshot: Mapping[str, Any],
    *,
    dd_velocity_pct_per_day: object = Decimal(0),
) -> dict[str, Any]:
    """Opt-in Wave 30-A hook: verify and extract a normalized Pillar 1 risk signal from a snapshot."""
    if not isinstance(snapshot, Mapping) or snapshot.get("schema") != SCHEMA:
        raise PortfolioRiskError("snapshot must be a valid apex.portfolio_risk.v1 report")
    if not verify_snapshot_sha256(snapshot):
        raise PortfolioRiskError("portfolio risk snapshot failed canonical sha256 verification")
    _assert_viewer_safe(snapshot)
    summary = snapshot.get("summary")
    crisis_stress = snapshot.get("crisis_stress")
    var_cvar = snapshot.get("var_cvar")
    if not isinstance(summary, Mapping) or not isinstance(crisis_stress, Mapping) or not isinstance(var_cvar, Mapping):
        raise PortfolioRiskError("portfolio risk snapshot is missing required sections")

    as_of_ms = _integer(snapshot.get("as_of_ms"), "as_of_ms", 0)
    dd_vel = _dec(dd_velocity_pct_per_day, "dd_velocity_pct_per_day", minimum=_ZERO)
    levels = var_cvar.get("portfolio", {}).get("levels", {})
    var95 = _dec(levels.get("95", {}).get("hist_var_pct", summary.get("var_99_pct", "0")), "var_95_pct", minimum=_ZERO)
    var99 = _dec(summary.get("var_99_pct"), "var_99_pct", minimum=_ZERO)
    cvar99 = _dec(summary.get("cvar_99_pct"), "cvar_99_pct", minimum=_ZERO)
    cf_var99 = _dec(summary.get("cornish_fisher_var_99_pct", summary.get("var_99_pct")), "cornish_fisher_var_99_pct", minimum=_ZERO)
    worst_dd = _dec(crisis_stress.get("worst_drawdown_pct", "0"), "worst_drawdown_pct", minimum=_ZERO)
    survived = _integer(summary.get("survived_crises_count"), "survived_crises_count", 0)
    total_crises = _integer(summary.get("crises_total"), "crises_total", 1)
    equity = _dec(summary.get("total_equity_usd"), "total_equity_usd", minimum=_ZERO)
    hhi_venue = _dec(summary.get("hhi_venue"), "hhi_venue", minimum=_ZERO, maximum=_ONE)
    risk_grade = str(summary.get("risk_grade", "F"))
    if risk_grade not in {"A", "B", "C", "D", "F"}:
        raise PortfolioRiskError("invalid risk_grade in portfolio risk snapshot")
    vuln = tuple(sorted(str(v) for v in summary.get("liquidation_vulnerable_venues", ())))
    flags = tuple(str(f) for f in summary.get("concentration_flags", ()))

    return {
        "pillar": "portfolio_risk",
        "source_schema": SCHEMA,
        "timestamp_ms": as_of_ms,
        "risk_grade": risk_grade,
        "var_95_pct": var95,
        "var_99_pct": var99,
        "es_99_pct": cvar99,
        "cornish_fisher_var_99_pct": cf_var99,
        "dd_velocity_pct_per_day": _q(dd_vel, Q_PCT),
        "stress_loss_pct": worst_dd,
        "worst_crisis": str(summary.get("worst_crisis", "")),
        "survived_crises_count": survived,
        "crises_total": total_crises,
        "liquidation_vulnerable_venues": list(vuln),
        "total_equity_usd": equity,
        "hhi_venue": hhi_venue,
        "concentration_flags": list(flags),
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
    }


def apply_mesh_overlay_to_portfolio_risk(
    snapshot: Mapping[str, Any],
    *,
    mesh_defcon: str = "DEFCON_5_NOMINAL",
    global_gross_cap_multiplier: object = Decimal(1),
    quarantined_venues: Sequence[str] = (),
) -> dict[str, Any]:
    """Opt-in Wave 30-A hook: attach non-destructive mesh cap/quarantine overlay to a risk snapshot."""
    if not isinstance(snapshot, Mapping) or not verify_snapshot_sha256(snapshot):
        raise PortfolioRiskError("cannot overlay unverified portfolio risk snapshot")
    if not isinstance(mesh_defcon, str) or mesh_defcon not in _MESH_DEFCON_LEVELS:
        raise PortfolioRiskError(f"unknown mesh_defcon {mesh_defcon!r}")
    cap_mult = _dec(global_gross_cap_multiplier, "global_gross_cap_multiplier", minimum=_ZERO, maximum=_ONE)
    q_venues = sorted({str(v).strip().lower() for v in quarantined_venues if isinstance(v, str) and v.strip()})
    equity = _dec(snapshot["summary"]["total_equity_usd"], "total_equity_usd", minimum=_ZERO)
    vuln = {str(v).strip().lower() for v in snapshot["summary"].get("liquidation_vulnerable_venues", ())}
    with localcontext(_CTX):
        effective_cap_usd = _q(equity * cap_mult, Q_USD)
    out = json.loads(json.dumps(snapshot))
    out["mesh_overlay"] = {
        "mesh_defcon": mesh_defcon,
        "global_gross_cap_multiplier": format(_q(cap_mult, Q_PCT), "f"),
        "effective_equity_cap_usd": format(effective_cap_usd, "f"),
        "quarantined_venues": q_venues,
        "quarantined_vulnerable_overlap": sorted(vuln & set(q_venues)),
        "new_risk_allowed": mesh_defcon != "DEFCON_1_LOCKDOWN" and cap_mult > _ZERO,
        "reduce_only_always_allowed": True,
        "halt_always_allowed": True,
        "flatten_always_allowed": True,
    }
    return out


SAMPLE_NOW_MS = 1_795_651_200_000  # 2026-11-26T00:00:00Z, fixed so the sample is reproducible


def offline_sample_inputs(n_obs: int = 180, seed: int = 20261126) -> tuple[list[VenueRiskAccount], dict[str, list[Decimal]]]:
    """Deterministic synthetic sample (integer PRNG -> exact Decimals). Not real account data."""
    import random

    rng = random.Random(seed)
    profile = {  # (mean bp, half-width bp, crash bp every 29 days)
        "prop_mm": (2, 12, -60), "cross_venue_arb": (1, 6, -90), "hip3_arb": (2, 15, -120),
        "hedge_fund_core": (3, 40, -350), "mev_evm": (2, 10, -40),
    }
    returns: dict[str, list[Decimal]] = {s: [] for s in SLEEVES}
    for t in range(n_obs):
        common = rng.randint(-30, 30)
        for s in SLEEVES:
            mean, width, crash = profile[s]
            bp = mean + rng.randint(-width, width) + common // 3
            if t % 29 == 17:
                bp += crash
            returns[s].append(Decimal(bp) / Decimal(10000) / 5)
    accounts = [
        VenueRiskAccount("hyperliquid", Decimal("250000"), Decimal("0.02"),
                         {"BTC": Decimal("-300000"), "ETH": Decimal("150000"), "HYPE": Decimal("120000"),
                          "xyz:NVDA": Decimal("60000")}, "USDC", False, "hedge_fund_core"),
        VenueRiskAccount("binance", Decimal("300000"), Decimal("0.01"),
                         {"spot:BTC": Decimal("300000"), "ETH": Decimal("-150000")}, "USDT", True, "cross_venue_arb"),
        VenueRiskAccount("okx", Decimal("60000"), Decimal("0.015"),
                         {"SOL": Decimal("400000"), "BTC": Decimal("-350000")}, "USDT", True, "prop_mm"),
        VenueRiskAccount("hl_hip3", Decimal("80000"), Decimal("0.05"),
                         {"xyz:TSLA": Decimal("-90000"), "xyz:SPX": Decimal("90000")}, "USDC", False, "hip3_arb"),
        VenueRiskAccount("hyperevm", Decimal("50000"), Decimal("0"),
                         {"spot:HYPE": Decimal("20000")}, "USDC", False, "mev_evm"),
    ]
    return accounts, returns


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline portfolio VaR/CVaR and crisis stress (paper only).")
    parser.add_argument("--offline-sample", action="store_true", help="build the deterministic synthetic sample")
    parser.add_argument("--out", default="state/portfolio_risk.json")
    parser.add_argument("--now-ms", type=int, default=SAMPLE_NOW_MS)
    args = parser.parse_args(argv)
    if not args.offline_sample:
        parser.error("only --offline-sample is supported (no live or network inputs)")
    accounts, returns = offline_sample_inputs()
    report = build_portfolio_risk_snapshot(accounts, returns, args.now_ms)
    path = write_report_atomic(args.out, report)
    s = report["summary"]
    print(f"{SCHEMA} -> {path} grade={s['risk_grade']} survived={s['survived_crises_count']}/{s['crises_total']} "
          f"cvar99={s['cvar_99_pct']}% sha256={report['snapshot_sha256']}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
