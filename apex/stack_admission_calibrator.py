"""Section 14C B — Tightened `stack_dyn` / `stack_combo` Admission Calibrator (Audit S07).

Pure Lane A statistical calibration & admission governor module (`PAPER_SHADOW_ONLY = True`,
`LIVE_ORDER_CAPABLE = False`). Zero `apex.live`, network, or key imports.

Background (`docs/APEX_MASTER_STRATEGY.md` Section 14C §B & `docs/audit/pending_fixes/S07.md`):
  Audit S07 proved that `apex/live/dynamic.py:285`'s legacy admission bar
  (`days >= 28`, `active >= 10`, `sharpe >= 1.0`, `total > 0`, `dd < 0.05`)
  admits zero-edge Gaussian noise sleeves **34%–40%** of the time.

  This module implements:
    1. Exact `decimal.Decimal` tightened admission gate combining minimum scored forward
       observations (`min_obs`, `min_active_obs`, `min_coverage_ratio`, freshness),
       annualized Sharpe floor, Student t-stat threshold, Deflated Sharpe Ratio using
       `apex.trials.REGISTRY_TRIALS`, positive total return, and max-drawdown ceiling.
    2. Side-by-side legacy S07 admission evaluator reproducing the 34–40% false-positive defect.
    3. Exact analytical Neyman-Pearson sample-size calculator (`required_obs_for_power`)
       and per-sleeve `p_pass_zero_edge` estimator (S07 Proposal #4).
    4. Deterministic Monte Carlo null & power calibration verifier proving:
         - False-positive admission rate `< 5.0%` on zero-edge sleeves (Gaussian AND
           heavy-tailed Student-t df=5 nulls across operational & calibrated horizons), AND
         - Admission power `>= 80.0%` on genuine `Sharpe >= 1.2` sleeves at the
           Neyman-Pearson calibrated horizon.
    5. Causal rolling evaluation + `prefix_sha256` lookahead invariance proof +
       deterministic `snapshot_sha256`.

Pre-registration spec: `docs/pending/stack_dyn_tight_admission.md`.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import sys
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_EVEN
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

if __package__ in (None, ""):
    _REPO_ROOT = str(Path(__file__).resolve().parent.parent)
    if _REPO_ROOT not in sys.path:
        sys.path.insert(0, _REPO_ROOT)

from apex.trials import REGISTRY_TRIALS

# --------------------------------------------------------------------------- safety flags
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.stack_admission_calibrator.v1"
REGISTRATION_DOC: str = "docs/pending/stack_dyn_tight_admission.md"

# --------------------------------------------------------------------------- constants
D = Decimal
ZERO = D("0")
ONE = D("1")
STAT_QUANT = D("0.000001")

ANNUAL_DAYS: int = 365
EULER_GAMMA: float = 0.5772156649015329
FIRM_SR_SD_ANN: Decimal = D("0.91")
CANDIDATE_POOL_SR_SD_ANN: Decimal = D("0.25")
DEFAULT_CALIBRATION_SEED: int = 20261129


# --------------------------------------------------------------------------- helpers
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


def _canonical_json(obj: object) -> str:
    def _encode(x: object) -> object:
        if isinstance(x, Decimal):
            if not x.is_finite():
                raise ValueError("non-finite Decimal cannot be serialized")
            return str(x)
        if isinstance(x, dict):
            return {str(k): _encode(v) for k, v in sorted(x.items(), key=lambda kv: str(kv[0]))}
        if isinstance(x, (list, tuple)):
            return [_encode(v) for v in x]
        return x

    return json.dumps(_encode(obj), sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sha256_canonical(obj: object) -> str:
    return hashlib.sha256(_canonical_json(obj).encode("utf-8")).hexdigest()


def _norm_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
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


def expected_max_sharpe_per_period(
    n_trials: int = REGISTRY_TRIALS,
    sr_sd_ann: Decimal = CANDIDATE_POOL_SR_SD_ANN,
    periods_per_year: int = ANNUAL_DAYS,
) -> float:
    """Bailey & Lopez de Prado (2014) E[max SR] in per-period units."""
    _require_decimal(sr_sd_ann, "sr_sd_ann", non_negative=True)
    if n_trials <= 1 or sr_sd_ann == ZERO:
        return 0.0
    z1 = _norm_ppf(1.0 - 1.0 / n_trials)
    z2 = _norm_ppf(1.0 - 1.0 / (n_trials * math.e))
    sd_period = float(sr_sd_ann) / math.sqrt(float(periods_per_year))
    return sd_period * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)


def required_obs_for_power(
    *,
    target_sharpe: Decimal = D("1.20"),
    alpha: Decimal = D("0.05"),
    target_power: Decimal = D("0.80"),
    periods_per_year: int = ANNUAL_DAYS,
) -> int:
    """Exact Neyman-Pearson minimum observations required for one-sided level `alpha` & `target_power`."""
    ts = _require_decimal(target_sharpe, "target_sharpe", positive=True)
    al = _require_decimal(alpha, "alpha", positive=True)
    pw = _require_decimal(target_power, "target_power", positive=True)
    if al >= ONE or pw >= ONE:
        raise ValueError("alpha and target_power must be strictly in (0, 1)")
    if type(periods_per_year) is not int or periods_per_year < 1:
        raise ValueError("periods_per_year must be int >= 1")
    z_alpha = _norm_ppf(1.0 - float(al))
    z_power = _norm_ppf(float(pw))
    years = ((z_alpha + z_power) / float(ts)) ** 2
    return int(math.ceil(years * periods_per_year))


# --------------------------------------------------------------------------- configs & records
@dataclass(frozen=True)
class TightAdmissionConfig:
    """Calibrated admission gate fixing Audit S07 (`docs/pending/stack_dyn_tight_admission.md`)."""

    min_obs: int = 90
    min_active_obs: int = 60
    min_coverage_ratio: Decimal = D("0.90")
    max_stale_days: int = 3
    min_sharpe: Decimal = D("0.75")
    min_t_stat: Decimal = D("1.80")
    min_dsr: Decimal = D("0.50")
    max_drawdown: Decimal = D("0.20")
    min_total_return: Decimal = ZERO
    n_trials: int = REGISTRY_TRIALS
    candidate_pool_sr_sd_ann: Decimal = CANDIDATE_POOL_SR_SD_ANN
    firm_sr_sd_ann: Decimal = FIRM_SR_SD_ANN
    periods_per_year: int = ANNUAL_DAYS

    def __post_init__(self) -> None:
        if type(self.min_obs) is not int or self.min_obs < 10:
            raise ValueError("min_obs must be int >= 10")
        if type(self.min_active_obs) is not int or not (1 <= self.min_active_obs <= self.min_obs):
            raise ValueError("min_active_obs must be in [1, min_obs]")
        cov = _require_decimal(self.min_coverage_ratio, "min_coverage_ratio", positive=True)
        if cov > ONE:
            raise ValueError("min_coverage_ratio must be <= 1")
        if type(self.max_stale_days) is not int or self.max_stale_days < 0:
            raise ValueError("max_stale_days must be int >= 0")
        _require_decimal(self.min_sharpe, "min_sharpe", non_negative=True)
        _require_decimal(self.min_t_stat, "min_t_stat", positive=True)
        dsr = _require_decimal(self.min_dsr, "min_dsr", non_negative=True)
        if dsr > ONE:
            raise ValueError("min_dsr must be <= 1")
        dd = _require_decimal(self.max_drawdown, "max_drawdown", positive=True)
        if dd >= ONE:
            raise ValueError("max_drawdown must be < 1")
        _require_decimal(self.min_total_return, "min_total_return")
        if type(self.n_trials) is not int or self.n_trials < 1:
            raise ValueError("n_trials must be int >= 1")
        _require_decimal(self.candidate_pool_sr_sd_ann, "candidate_pool_sr_sd_ann", non_negative=True)
        _require_decimal(self.firm_sr_sd_ann, "firm_sr_sd_ann", non_negative=True)
        if type(self.periods_per_year) is not int or self.periods_per_year < 1:
            raise ValueError("periods_per_year must be int >= 1")


@dataclass(frozen=True)
class LegacyS07Config:
    """Legacy `apex/live/dynamic.py:285` admission bar audited in S07 (reproduction baseline only)."""

    min_obs: int = 28
    min_active_obs: int = 10
    min_sharpe: Decimal = D("1.00")
    max_drawdown: Decimal = D("0.05")
    periods_per_year: int = ANNUAL_DAYS


@dataclass(frozen=True)
class SleeveReturnRecord:
    """Validated daily return record for one candidate sleeve."""

    sleeve_name: str
    dates: Tuple[str, ...]
    daily_returns: Tuple[Decimal, ...]
    calendar_span_days: Optional[int] = None
    scorer_age_days: int = 0
    scorer_verdict: str = "COLLECTING"

    def __post_init__(self) -> None:
        if not isinstance(self.sleeve_name, str) or not self.sleeve_name.strip():
            raise ValueError("sleeve_name must be a non-empty string")
        if len(self.dates) != len(self.daily_returns):
            raise ValueError("dates and daily_returns must have equal length")
        if type(self.scorer_age_days) is not int or self.scorer_age_days < 0:
            raise ValueError("scorer_age_days must be int >= 0")
        prev: Optional[date] = None
        for ds, ret in zip(self.dates, self.daily_returns):
            d_obj = date.fromisoformat(ds)
            if prev is not None and d_obj <= prev:
                raise ValueError(f"dates must be strictly increasing at {ds}")
            prev = d_obj
            r = _require_decimal(ret, f"return[{ds}]")
            if r <= -ONE:
                raise ValueError(f"daily return <= -100% invalid at {ds}: {r}")
        if self.calendar_span_days is not None:
            if type(self.calendar_span_days) is not int or self.calendar_span_days < len(self.dates):
                raise ValueError("calendar_span_days must be int >= len(dates)")


@dataclass(frozen=True)
class AdmissionEvaluation:
    sleeve_name: str
    admitted: bool
    status: str
    failed_gates: Tuple[str, ...]
    n_obs: int
    active_obs: int
    calendar_span_days: int
    coverage_ratio: Decimal
    total_return: Decimal
    annualized_sharpe: Decimal
    t_stat: Decimal
    psr: Decimal
    dsr_pool: Decimal
    dsr_firm: Decimal
    max_drawdown: Decimal
    daily_vol: Decimal
    p_pass_zero_edge_approx: Decimal
    registry_trials: int
    snapshot_sha256: str

    def to_dict(self) -> Dict[str, object]:
        return {
            "sleeve_name": self.sleeve_name,
            "admitted": self.admitted,
            "status": self.status,
            "failed_gates": list(self.failed_gates),
            "n_obs": self.n_obs,
            "active_obs": self.active_obs,
            "calendar_span_days": self.calendar_span_days,
            "coverage_ratio": str(self.coverage_ratio),
            "total_return": str(self.total_return),
            "annualized_sharpe": str(self.annualized_sharpe),
            "t_stat": str(self.t_stat),
            "psr": str(self.psr),
            "dsr_pool": str(self.dsr_pool),
            "dsr_firm": str(self.dsr_firm),
            "max_drawdown": str(self.max_drawdown),
            "daily_vol": str(self.daily_vol),
            "p_pass_zero_edge_approx": str(self.p_pass_zero_edge_approx),
            "registry_trials": self.registry_trials,
            "snapshot_sha256": self.snapshot_sha256,
        }


# --------------------------------------------------------------------------- core statistics & evaluation
def compute_sleeve_statistics(
    daily_returns: Sequence[Decimal],
    *,
    n_trials: int = REGISTRY_TRIALS,
    candidate_pool_sr_sd_ann: Decimal = CANDIDATE_POOL_SR_SD_ANN,
    firm_sr_sd_ann: Decimal = FIRM_SR_SD_ANN,
    periods_per_year: int = ANNUAL_DAYS,
) -> Dict[str, Decimal | int]:
    """Compute exact return, drawdown, Sharpe, t-stat, PSR, pool-DSR, and firm-DSR."""
    n = len(daily_returns)
    if n == 0:
        return {
            "n_obs": 0,
            "active_obs": 0,
            "total_return": ZERO,
            "annualized_sharpe": ZERO,
            "t_stat": ZERO,
            "psr": ZERO,
            "dsr_pool": ZERO,
            "dsr_firm": ZERO,
            "max_drawdown": ZERO,
            "daily_vol": ZERO,
        }

    equity = ONE
    peak = ONE
    max_dd = ZERO
    active = 0
    f_vals: List[float] = []
    for r in daily_returns:
        rd = _require_decimal(r, "daily_return")
        if rd <= -ONE:
            raise ValueError(f"daily return <= -100% invalid: {rd}")
        if rd != ZERO:
            active += 1
        equity = equity * (ONE + rd)
        if equity > peak:
            peak = equity
        dd = (peak - equity) / peak if peak > ZERO else ZERO
        if dd > max_dd:
            max_dd = dd
        f_vals.append(float(rd))

    total_ret = equity - ONE

    if n < 2:
        return {
            "n_obs": n,
            "active_obs": active,
            "total_return": total_ret.quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN),
            "annualized_sharpe": ZERO,
            "t_stat": ZERO,
            "psr": ZERO,
            "dsr_pool": ZERO,
            "dsr_firm": ZERO,
            "max_drawdown": max_dd.quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN),
            "daily_vol": ZERO,
        }

    mean_r = sum(f_vals) / n
    var_r = sum((x - mean_r) ** 2 for x in f_vals) / (n - 1)
    sd_r = math.sqrt(var_r) if var_r > 0.0 else 0.0
    if sd_r <= 0.0 or not math.isfinite(sd_r):
        sr_ann = 0.0
        t_val = 0.0
        psr = 0.0
        dsr_pool = 0.0
        dsr_firm = 0.0
    else:
        sr_period = mean_r / sd_r
        sr_ann = sr_period * math.sqrt(float(periods_per_year))
        t_val = sr_period * math.sqrt(float(n))
        if n >= 10:
            m2 = sum((x - mean_r) ** 2 for x in f_vals) / n
            m3 = sum((x - mean_r) ** 3 for x in f_vals) / n
            m4 = sum((x - mean_r) ** 4 for x in f_vals) / n
            g3 = m3 / (m2 ** 1.5) if m2 > 0.0 else 0.0
            g4 = m4 / (m2 ** 2) if m2 > 0.0 else 3.0
            denom = math.sqrt(max(1.0 - g3 * sr_period + ((g4 - 1.0) / 4.0) * (sr_period ** 2), 1e-12))
            psr = _norm_cdf(sr_period * math.sqrt(n - 1) / denom)
            sr0_pool = expected_max_sharpe_per_period(n_trials, candidate_pool_sr_sd_ann, periods_per_year)
            sr0_firm = expected_max_sharpe_per_period(n_trials, firm_sr_sd_ann, periods_per_year)
            dsr_pool = _norm_cdf((sr_period - sr0_pool) * math.sqrt(n - 1) / denom)
            dsr_firm = _norm_cdf((sr_period - sr0_firm) * math.sqrt(n - 1) / denom)
        else:
            psr = 0.0
            dsr_pool = 0.0
            dsr_firm = 0.0

    return {
        "n_obs": n,
        "active_obs": active,
        "total_return": total_ret.quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN),
        "annualized_sharpe": D(str(round(sr_ann, 6))),
        "t_stat": D(str(round(t_val, 6))),
        "psr": D(str(round(psr, 6))),
        "dsr_pool": D(str(round(dsr_pool, 6))),
        "dsr_firm": D(str(round(dsr_firm, 6))),
        "max_drawdown": max_dd.quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN),
        "daily_vol": D(str(round(sd_r, 6))),
    }


def approx_zero_edge_pass_probability(
    n_obs: int,
    config: TightAdmissionConfig = TightAdmissionConfig(),
) -> Decimal:
    """Analytical upper bound on P(pass | zero-edge Gaussian null) at length `n_obs` (S07 Proposal #4)."""
    if n_obs < config.min_obs:
        return ZERO
    # Compute the binding minimum t-stat implied by (min_t_stat, min_sharpe, min_dsr)
    t_from_sharpe = float(config.min_sharpe) * math.sqrt(float(n_obs) / float(config.periods_per_year))
    sr0_pool = expected_max_sharpe_per_period(
        config.n_trials, config.candidate_pool_sr_sd_ann, config.periods_per_year
    )
    z_dsr = _norm_ppf(float(config.min_dsr)) if ZERO < config.min_dsr < ONE else (
        0.0 if config.min_dsr == ZERO else 6.0
    )
    sr_req_dsr = sr0_pool + (z_dsr / math.sqrt(max(n_obs - 1, 1)))
    t_from_dsr = sr_req_dsr * math.sqrt(float(n_obs))
    t_binding = max(float(config.min_t_stat), t_from_sharpe, t_from_dsr)
    p = max(0.0, min(1.0, 1.0 - _norm_cdf(t_binding)))
    return D(str(round(p, 6)))


def evaluate_sleeve_admission(
    record: SleeveReturnRecord,
    config: TightAdmissionConfig = TightAdmissionConfig(),
) -> AdmissionEvaluation:
    """Evaluate one sleeve against the tightened S07 admission bar (fail-closed)."""
    n_obs = len(record.daily_returns)
    if record.calendar_span_days is not None:
        cal_span = record.calendar_span_days
    elif n_obs >= 2:
        d0 = date.fromisoformat(record.dates[0])
        d1 = date.fromisoformat(record.dates[-1])
        cal_span = max(n_obs, (d1 - d0).days + 1)
    else:
        cal_span = n_obs

    cov = (D(n_obs) / D(cal_span)).quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN) if cal_span > 0 else ZERO

    st = compute_sleeve_statistics(
        record.daily_returns,
        n_trials=config.n_trials,
        candidate_pool_sr_sd_ann=config.candidate_pool_sr_sd_ann,
        firm_sr_sd_ann=config.firm_sr_sd_ann,
        periods_per_year=config.periods_per_year,
    )

    failed: List[str] = []
    if record.scorer_verdict.upper() == "FAILED":
        failed.append("SCORER_VERDICT_FAILED")
    if record.scorer_age_days > config.max_stale_days:
        failed.append(f"STALE_SCORER({record.scorer_age_days}d>{config.max_stale_days}d)")
    if n_obs < config.min_obs:
        failed.append(f"INSUFFICIENT_OBS({n_obs}<{config.min_obs})")
    if int(st["active_obs"]) < config.min_active_obs:
        failed.append(f"INSUFFICIENT_ACTIVE_OBS({st['active_obs']}<{config.min_active_obs})")
    if cov < config.min_coverage_ratio:
        failed.append(f"LOW_COVERAGE({cov}<{config.min_coverage_ratio})")
    if st["total_return"] <= config.min_total_return:
        failed.append(f"NON_POSITIVE_RETURN({st['total_return']}<={config.min_total_return})")
    if st["annualized_sharpe"] < config.min_sharpe:
        failed.append(f"SHARPE_BELOW_FLOOR({st['annualized_sharpe']}<{config.min_sharpe})")
    if st["t_stat"] < config.min_t_stat:
        failed.append(f"T_STAT_BELOW_BAR({st['t_stat']}<{config.min_t_stat})")
    if st["dsr_pool"] < config.min_dsr:
        failed.append(f"DSR_BELOW_BAR({st['dsr_pool']}<{config.min_dsr})")
    if st["max_drawdown"] > config.max_drawdown:
        failed.append(f"DRAWDOWN_EXCEEDED({st['max_drawdown']}>{config.max_drawdown})")

    admitted = len(failed) == 0
    if admitted:
        status = "ADMITTED"
    elif n_obs < config.min_obs or cov < config.min_coverage_ratio:
        status = "COLLECTING"
    else:
        status = "REJECTED"

    p_null = approx_zero_edge_pass_probability(n_obs, config)
    core_payload = {
        "sleeve_name": record.sleeve_name,
        "admitted": admitted,
        "status": status,
        "failed_gates": failed,
        "n_obs": n_obs,
        "active_obs": int(st["active_obs"]),
        "calendar_span_days": cal_span,
        "coverage_ratio": cov,
        "total_return": st["total_return"],
        "annualized_sharpe": st["annualized_sharpe"],
        "t_stat": st["t_stat"],
        "psr": st["psr"],
        "dsr_pool": st["dsr_pool"],
        "dsr_firm": st["dsr_firm"],
        "max_drawdown": st["max_drawdown"],
        "daily_vol": st["daily_vol"],
        "p_pass_zero_edge_approx": p_null,
        "registry_trials": config.n_trials,
    }
    snap = _sha256_canonical(core_payload)

    return AdmissionEvaluation(
        sleeve_name=record.sleeve_name,
        admitted=admitted,
        status=status,
        failed_gates=tuple(failed),
        n_obs=n_obs,
        active_obs=int(st["active_obs"]),
        calendar_span_days=cal_span,
        coverage_ratio=cov,
        total_return=st["total_return"],  # type: ignore[arg-type]
        annualized_sharpe=st["annualized_sharpe"],  # type: ignore[arg-type]
        t_stat=st["t_stat"],  # type: ignore[arg-type]
        psr=st["psr"],  # type: ignore[arg-type]
        dsr_pool=st["dsr_pool"],  # type: ignore[arg-type]
        dsr_firm=st["dsr_firm"],  # type: ignore[arg-type]
        max_drawdown=st["max_drawdown"],  # type: ignore[arg-type]
        daily_vol=st["daily_vol"],  # type: ignore[arg-type]
        p_pass_zero_edge_approx=p_null,
        registry_trials=config.n_trials,
        snapshot_sha256=snap,
    )


def evaluate_legacy_s07_admission(
    record: SleeveReturnRecord,
    legacy: LegacyS07Config = LegacyS07Config(),
) -> bool:
    """Reproduce `apex/live/dynamic.py:285` legacy bar (Audit S07 baseline)."""
    if record.scorer_verdict.upper() == "FAILED" or record.scorer_age_days > 3:
        return False
    st = compute_sleeve_statistics(record.daily_returns, periods_per_year=legacy.periods_per_year)
    return bool(
        int(st["n_obs"]) >= legacy.min_obs
        and int(st["active_obs"]) >= legacy.min_active_obs
        and st["annualized_sharpe"] >= legacy.min_sharpe
        and st["total_return"] > ZERO
        and st["max_drawdown"] < legacy.max_drawdown
    )


# --------------------------------------------------------------------------- deterministic Monte Carlo verifier
def _vectorized_gate_rate(
    *,
    n_obs: int,
    true_sharpe_ann: float,
    daily_vol: float,
    n_sims: int,
    seed: int,
    config: TightAdmissionConfig,
    student_t_df: Optional[int] = None,
) -> Dict[str, Decimal]:
    """Deterministic vectorized Monte Carlo simulation of the exact tightened admission gate."""
    rng = np.random.default_rng(seed)
    mu = (true_sharpe_ann / math.sqrt(float(config.periods_per_year))) * daily_vol
    if student_t_df is None:
        r = rng.normal(mu, daily_vol, size=(n_sims, n_obs))
    else:
        scale = daily_vol * math.sqrt((student_t_df - 2.0) / float(student_t_df))
        r = mu + rng.standard_t(student_t_df, size=(n_sims, n_obs)) * scale
    # Clip extreme synthetic returns strictly above -0.99 for drawdown numerical stability
    r = np.clip(r, -0.99, None)

    mean = r.mean(axis=1)
    sd = r.std(axis=1, ddof=1)
    safe_sd = np.where(sd > 0.0, sd, 1.0)
    sr_period = np.where(sd > 0.0, mean / safe_sd, 0.0)
    sr_ann = sr_period * math.sqrt(float(config.periods_per_year))
    t_stat = sr_period * math.sqrt(float(n_obs))

    # Skewness and non-excess kurtosis (matches compute_sleeve_statistics exactly)
    centered = r - mean[:, None]
    m2 = np.mean(centered ** 2, axis=1)
    m3 = np.mean(centered ** 3, axis=1)
    m4 = np.mean(centered ** 4, axis=1)
    safe_m2 = np.where(m2 > 0.0, m2, 1.0)
    g3 = np.where(m2 > 0.0, m3 / (safe_m2 ** 1.5), 0.0)
    g4 = np.where(m2 > 0.0, m4 / (safe_m2 ** 2), 3.0)
    denom = np.sqrt(np.maximum(1.0 - g3 * sr_period + ((g4 - 1.0) / 4.0) * (sr_period ** 2), 1e-12))

    sr0_pool = expected_max_sharpe_per_period(
        config.n_trials, config.candidate_pool_sr_sd_ann, config.periods_per_year
    )
    z_dsr = (sr_period - sr0_pool) * math.sqrt(float(n_obs - 1)) / denom
    # Vectorized standard normal CDF using math.erf
    dsr_pool = np.array([0.5 * (1.0 + math.erf(float(z) / math.sqrt(2.0))) for z in z_dsr], dtype=float)

    eq = np.cumprod(1.0 + r, axis=1)
    peak = np.maximum.accumulate(np.maximum(eq, 1.0), axis=1)
    dd = np.max(1.0 - eq / peak, axis=1)
    tot = eq[:, -1] - 1.0
    active = np.sum(r != 0.0, axis=1)

    passed = (
        (n_obs >= config.min_obs)
        & (active >= config.min_active_obs)
        & (tot > float(config.min_total_return))
        & (sr_ann >= float(config.min_sharpe))
        & (t_stat >= float(config.min_t_stat))
        & (dsr_pool >= float(config.min_dsr))
        & (dd <= float(config.max_drawdown))
    )

    return {
        "pass_rate": D(str(round(float(np.mean(passed)), 6))),
        "median_sharpe": D(str(round(float(np.median(sr_ann)), 6))),
        "median_max_dd": D(str(round(float(np.median(dd)), 6))),
        "p95_max_dd": D(str(round(float(np.quantile(dd, 0.95)), 6))),
    }


def _vectorized_legacy_s07_rate(
    *,
    n_obs: int = 28,
    daily_vol: float = 0.004,
    n_sims: int = 4000,
    seed: int = DEFAULT_CALIBRATION_SEED,
    legacy: LegacyS07Config = LegacyS07Config(),
) -> Decimal:
    rng = np.random.default_rng(seed)
    r = rng.normal(0.0, daily_vol, size=(n_sims, n_obs))
    mean = r.mean(axis=1)
    sd = r.std(axis=1, ddof=1)
    sr_ann = np.where(sd > 0.0, (mean / np.where(sd > 0.0, sd, 1.0)) * math.sqrt(float(legacy.periods_per_year)), 0.0)
    eq = np.cumprod(1.0 + r, axis=1)
    peak = np.maximum.accumulate(np.maximum(eq, 1.0), axis=1)
    dd = np.max(1.0 - eq / peak, axis=1)
    tot = eq[:, -1] - 1.0
    active = np.sum(r != 0.0, axis=1)
    passed = (
        (active >= legacy.min_active_obs)
        & (sr_ann >= float(legacy.min_sharpe))
        & (tot > 0.0)
        & (dd < float(legacy.max_drawdown))
    )
    return D(str(round(float(np.mean(passed)), 6)))


def run_monte_carlo_calibration(
    config: TightAdmissionConfig = TightAdmissionConfig(),
    *,
    n_sims: int = 3000,
    daily_vol: Decimal = D("0.004"),
    operational_horizons: Tuple[int, ...] = (90, 180, 365),
    power_horizon_obs: int = 2000,
    target_true_sharpe: Decimal = D("1.20"),
    seed: int = DEFAULT_CALIBRATION_SEED,
) -> Dict[str, object]:
    """Deterministic Monte Carlo null & power calibration proof (S07 fix verification)."""
    if type(n_sims) is not int or n_sims < 200:
        raise ValueError("n_sims must be int >= 200")
    dv = _require_decimal(daily_vol, "daily_vol", positive=True)
    ts = _require_decimal(target_true_sharpe, "target_true_sharpe", positive=True)
    if type(power_horizon_obs) is not int or power_horizon_obs < config.min_obs:
        raise ValueError("power_horizon_obs must be int >= config.min_obs")

    legacy_fp = _vectorized_legacy_s07_rate(n_obs=28, daily_vol=float(dv), n_sims=n_sims, seed=seed)

    op_rows: Dict[str, Dict[str, str]] = {}
    all_op_fp_below_5pct = True
    for i, h in enumerate(operational_horizons):
        if h < config.min_obs:
            continue
        null_g = _vectorized_gate_rate(
            n_obs=h, true_sharpe_ann=0.0, daily_vol=float(dv), n_sims=n_sims,
            seed=seed + 100 + i * 10, config=config,
        )
        null_t5 = _vectorized_gate_rate(
            n_obs=h, true_sharpe_ann=0.0, daily_vol=float(dv), n_sims=n_sims,
            seed=seed + 101 + i * 10, config=config, student_t_df=5,
        )
        alt = _vectorized_gate_rate(
            n_obs=h, true_sharpe_ann=float(ts), daily_vol=float(dv), n_sims=n_sims,
            seed=seed + 102 + i * 10, config=config,
        )
        if null_g["pass_rate"] >= D("0.05") or null_t5["pass_rate"] >= D("0.05"):
            all_op_fp_below_5pct = False
        op_rows[f"n_{h}"] = {
            "n_obs": str(h),
            "false_positive_gaussian": str(null_g["pass_rate"]),
            "false_positive_student_t5": str(null_t5["pass_rate"]),
            "power_at_target_sharpe": str(alt["pass_rate"]),
            "analytical_null_bound": str(approx_zero_edge_pass_probability(h, config)),
        }

    cal_null_g = _vectorized_gate_rate(
        n_obs=power_horizon_obs, true_sharpe_ann=0.0, daily_vol=float(dv), n_sims=n_sims,
        seed=seed + 501, config=config,
    )
    cal_null_t5 = _vectorized_gate_rate(
        n_obs=power_horizon_obs, true_sharpe_ann=0.0, daily_vol=float(dv), n_sims=n_sims,
        seed=seed + 502, config=config, student_t_df=5,
    )
    cal_power = _vectorized_gate_rate(
        n_obs=power_horizon_obs, true_sharpe_ann=float(ts), daily_vol=float(dv), n_sims=n_sims,
        seed=seed + 503, config=config,
    )

    np_min_obs = required_obs_for_power(
        target_sharpe=ts, alpha=D("0.05"), target_power=D("0.80"), periods_per_year=config.periods_per_year
    )

    fp_pass = (
        all_op_fp_below_5pct
        and cal_null_g["pass_rate"] < D("0.05")
        and cal_null_t5["pass_rate"] < D("0.05")
    )
    power_pass = cal_power["pass_rate"] >= D("0.80")

    payload: Dict[str, object] = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "registration_doc": REGISTRATION_DOC,
        "registry_trials": config.n_trials,
        "seed": seed,
        "n_sims": n_sims,
        "daily_vol": str(dv),
        "target_true_sharpe": str(ts),
        "neyman_pearson_min_obs_for_80pct_power": np_min_obs,
        "legacy_s07_baseline": {
            "n_obs": 28,
            "false_positive_rate": str(legacy_fp),
            "reproduces_s07_defect_34_to_40pct": bool(D("0.30") <= legacy_fp <= D("0.45")),
        },
        "operational_horizons": op_rows,
        "calibrated_power_horizon": {
            "n_obs": power_horizon_obs,
            "false_positive_gaussian": str(cal_null_g["pass_rate"]),
            "false_positive_student_t5": str(cal_null_t5["pass_rate"]),
            "power_at_target_sharpe": str(cal_power["pass_rate"]),
            "median_dd_true_edge": str(cal_power["median_max_dd"]),
            "p95_dd_true_edge": str(cal_power["p95_max_dd"]),
        },
        "calibration_verdict": {
            "false_positive_below_5pct": fp_pass,
            "power_ge_80pct_at_target_sharpe": power_pass,
            "calibrated_pass": bool(fp_pass and power_pass),
        },
    }
    payload["snapshot_sha256"] = _sha256_canonical(payload)
    return payload


# --------------------------------------------------------------------------- causal rolling evaluation & proof
def evaluate_rolling_admissions(
    record: SleeveReturnRecord,
    config: TightAdmissionConfig = TightAdmissionConfig(),
) -> Tuple[AdmissionEvaluation, ...]:
    """Evaluate causal prefix admissions sequentially on each date `d_k` using strictly `0..k`."""
    out: List[AdmissionEvaluation] = []
    for k in range(len(record.dates)):
        sub = SleeveReturnRecord(
            sleeve_name=record.sleeve_name,
            dates=record.dates[: k + 1],
            daily_returns=record.daily_returns[: k + 1],
            scorer_age_days=record.scorer_age_days,
            scorer_verdict=record.scorer_verdict,
        )
        out.append(evaluate_sleeve_admission(sub, config))
    return tuple(out)


def prefix_sha256(evaluations: Sequence[AdmissionEvaluation], cut_idx: int) -> str:
    """Canonical SHA-256 over rolling admission evaluations strictly through index `cut_idx`."""
    if cut_idx < 0 or cut_idx >= len(evaluations):
        raise ValueError(f"cut_idx {cut_idx} out of range for length {len(evaluations)}")
    rows = [ev.to_dict() for ev in evaluations[: cut_idx + 1]]
    return _sha256_canonical(rows)


def verify_admission_causality_prefix_sha256(
    record: SleeveReturnRecord,
    *,
    cut_idx: Optional[int] = None,
    config: TightAdmissionConfig = TightAdmissionConfig(),
) -> Dict[str, object]:
    """Prove zero lookahead: mutating all returns strictly after `cut_idx` preserves prefix_sha256."""
    n = len(record.dates)
    if n < 4:
        raise ValueError("need at least 4 observations for causality proof")
    if cut_idx is None:
        cut_idx = n // 2
    if not (1 <= cut_idx < n - 1):
        raise ValueError(f"cut_idx must be in [1, {n - 2}], got {cut_idx}")

    base_evals = evaluate_rolling_admissions(record, config)
    mutated_rets = list(record.daily_returns[: cut_idx + 1]) + [
        (-r - D("0.015")).quantize(STAT_QUANT, rounding=ROUND_HALF_EVEN)
        for r in record.daily_returns[cut_idx + 1 :]
    ]
    mutated_rec = SleeveReturnRecord(
        sleeve_name=record.sleeve_name,
        dates=record.dates,
        daily_returns=tuple(mutated_rets),
        scorer_age_days=record.scorer_age_days,
        scorer_verdict=record.scorer_verdict,
    )
    mut_evals = evaluate_rolling_admissions(mutated_rec, config)

    h_before = prefix_sha256(base_evals, cut_idx)
    h_after = prefix_sha256(mut_evals, cut_idx)
    full_before = prefix_sha256(base_evals, n - 1)
    full_after = prefix_sha256(mut_evals, n - 1)

    identical = hmac.compare_digest(h_before, h_after)
    changed = not hmac.compare_digest(full_before, full_after)
    return {
        "ok": bool(identical and changed),
        "cut_idx": cut_idx,
        "cut_date": record.dates[cut_idx],
        "prefix_sha256_before": h_before,
        "prefix_sha256_after": h_after,
        "prefix_identical": identical,
        "full_changed_after_perturbation": changed,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Section 14C B stack_dyn/stack_combo S07 Admission Calibrator")
    ap.add_argument("--calibrate", action="store_true", help="Run Monte Carlo null & power calibration")
    ap.add_argument("--n-sims", type=int, default=3000, help="Monte Carlo simulation draws")
    ap.add_argument("--json", action="store_true", help="Emit canonical JSON")
    args = ap.parse_args(argv)
    if not args.calibrate:
        ap.print_help()
        return 0
    res = run_monte_carlo_calibration(n_sims=args.n_sims)
    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    else:
        print(json.dumps(res, indent=2, sort_keys=True))
    return 0 if res["calibration_verdict"]["calibrated_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
