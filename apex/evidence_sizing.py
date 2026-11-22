"""Evidence-to-size governor & one-screen daily summary (pure, read-only).

Why (Reality Check 2026-11-22, Points 2 & 9):
  Binary pass/fail bars face an arithmetic trap on short records: DSR at 320 trials needs Sharpe ~4.0 on 324 days, and PSR-gated forward
  bars pass a true Sharpe-1 book only 11-20 % of the time in a year. Without a quantitative rule that shrinks noisy evidence into a capital
  allocation, real-money decisions fall back to eyeballing 2-week scoreboards where selection luck peaks.

What this module does (READ ONLY — places no orders, writes no live config, touches no keys):
  1. `combine_evidence`: combines development, holdout and forward records using Empirical Bayes normal-normal shrinkage toward zero,
     discounting in-sample / selected backtests by Bailey & Lopez de Prado's `expected_max_sharpe(n_trials, var_sr)` and weighting every
     stage by its inverse sampling variance (`1 / se^2`). Pure forward records carry `n_trials = 1` (no multiple-testing haircut).
  2. `recommend_size`: maps the shrunk Sharpe and realized volatility into a fractional-Kelly `recommended_share` and `recommended_usd`,
     strictly bounded by `hard_cap_usd` (e.g. G2 ramp cap or owner-approved cap) and `capacity_usd` (measured crash-exit capacity).
  3. `daily_screen` / `python -m apex.evidence_sizing`: prints one concise table answering "is there money here?" for the live candidate
     books: forward return & Sharpe vs backtest expectation (`z_fwd_vs_bt`), shrunk Sharpe, PSR(SR > 0), and supported capital.
"""
from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
from scipy import stats

from .backtest.metrics import expected_max_sharpe, probabilistic_sharpe, sharpe
from .hl_edge import FIRM_SR_SD
from .trials import REGISTRY_TRIALS

PERIODS_PER_YEAR = 365
DEFAULT_PRIOR_SD = 0.75         # skeptical prior on true annualised Sharpe: N(0, 0.75^2)
DEFAULT_KELLY_FRAC = 0.25       # quarter-Kelly ceiling (matches apex/risk/governor.py)
DEFAULT_HARD_CAP_USD = 205_000.0
DEFAULT_CAPACITY_USD = 250_000.0
MIN_VOL_ANN = 0.05              # floor on annualised vol so low-vol noise cannot explode Kelly size


@dataclass(frozen=True)
class StageEvidence:
    """Summary statistics for one non-overlapping evidence stage (dev, holdout, or forward)."""
    name: str
    sharpe_ann: float
    days: int
    n_trials: int = 1
    sr_sd: float = FIRM_SR_SD
    periods: int = PERIODS_PER_YEAR
    skew: float = 0.0
    excess_kurtosis: float = 0.0


def sharpe_se_ann(sr_ann: float, days: int, periods: int = PERIODS_PER_YEAR,
                  skew: float = 0.0, excess_kurtosis: float = 0.0) -> float:
    """Asymptotic standard error of the annualised Sharpe ratio (Lo 2002 / Mertens 2002 / Bailey-LdP)."""
    if days <= 1:
        return float("inf")
    sr_p = sr_ann / math.sqrt(periods)
    # Mertens variance of per-period SR: (1 - skew*SR + ((kurt-1)/4)*SR^2) / (n - 1), where kurt = excess_kurt + 3
    kurt = excess_kurtosis + 3.0
    var_factor = max(1.0 - skew * sr_p + ((kurt - 1.0) / 4.0) * (sr_p ** 2), 0.25)
    return math.sqrt(var_factor / max(days - 1, 1)) * math.sqrt(periods)


def expected_max_sr_ann(n_trials: int, sr_sd: float = FIRM_SR_SD, periods: int = PERIODS_PER_YEAR) -> float:
    """Expected maximum annualised Sharpe under the null across `n_trials` independent variants."""
    if n_trials <= 1 or sr_sd <= 0.0:
        return 0.0
    var_per_period = (sr_sd / math.sqrt(periods)) ** 2
    return float(expected_max_sharpe(int(n_trials), var_per_period) * math.sqrt(periods))


def deflate_stage(stage: StageEvidence) -> Dict[str, float]:
    """Discount a single stage for selection bias (`n_trials`) and return its effective mean & standard error."""
    if stage.days <= 1:
        return {"effective_sr": 0.0, "se_ann": float("inf"), "e_max_sr": 0.0, "dsr": 0.0}
    se = sharpe_se_ann(stage.sharpe_ann, stage.days, stage.periods, stage.skew, stage.excess_kurtosis)
    e_max = expected_max_sr_ann(stage.n_trials, stage.sr_sd, stage.periods)
    if stage.n_trials <= 1:
        # Pure out-of-sample / forward record: no selection-bias subtraction
        eff = stage.sharpe_ann
        dsr = float(stats.norm.cdf(stage.sharpe_ann / se)) if math.isfinite(se) and se > 0 else 0.0
    else:
        # In-sample / selected record: haircut observed SR by DSR probability and E[max SR]
        dsr = float(stats.norm.cdf((stage.sharpe_ann - e_max) / se)) if math.isfinite(se) and se > 0 else 0.0
        excess = max(stage.sharpe_ann - e_max, 0.0) if stage.sharpe_ann > 0 else stage.sharpe_ann
        eff = excess * dsr if stage.sharpe_ann > 0 else stage.sharpe_ann
    return {"effective_sr": float(eff), "se_ann": float(se), "e_max_sr": float(e_max), "dsr": float(dsr)}


def combine_evidence(stages: Sequence[StageEvidence], prior_sd: float = DEFAULT_PRIOR_SD) -> Dict[str, object]:
    """Precision-weighted Empirical Bayes combination of non-overlapping stages with a zero-mean prior N(0, prior_sd^2).

    Properties:
      - Zero stages or zero days -> posterior mean = 0.0, posterior sd = prior_sd.
      - Short noisy records (e.g. 11-15 days, huge se_ann) receive tiny weight and shrink strongly toward 0.
      - Heavily-searched dev records (`n_trials = 320`) are deflated by `E[max SR]` before entering the posterior.
      - Pure forward records (`n_trials = 1`) accumulate precision linearly in days without any binary cliff.
    """
    prior_prec = 1.0 / (max(prior_sd, 1e-6) ** 2)
    num = 0.0
    prec = prior_prec
    details: Dict[str, dict] = {}
    total_days = 0
    for st in stages:
        d = deflate_stage(st)
        if st.days > 1 and math.isfinite(d["se_ann"]) and d["se_ann"] > 0:
            w = 1.0 / (d["se_ann"] ** 2)
            # In-sample stages carry extra model-misspecification variance (half weight vs live forward data)
            if st.n_trials > 1:
                w *= 0.5
            num += w * d["effective_sr"]
            prec += w
            total_days += int(st.days)
            d["precision_weight"] = w
        else:
            d["precision_weight"] = 0.0
        details[st.name] = {**d, "raw_sr": float(st.sharpe_ann), "days": int(st.days), "n_trials": int(st.n_trials)}
    post_mean = num / prec
    post_sd = math.sqrt(1.0 / prec)
    p_positive = float(stats.norm.cdf(post_mean / post_sd)) if post_sd > 0 else 0.0
    # Lower 20th-percentile conservative estimate (penalizes thin records naturally)
    conservative_sr = post_mean - 0.5 * post_sd
    return {
        "shrunk_sr": round(float(post_mean), 4),
        "posterior_sd": round(float(post_sd), 4),
        "conservative_sr": round(float(conservative_sr), 4),
        "p_positive": round(float(p_positive), 4),
        "prior_weight": round(float(prior_prec / prec), 4),
        "total_days": total_days,
        "stages": details,
    }


def forward_vs_backtest_z(fwd_sr: float, fwd_days: int, backtest_sr: float,
                          periods: int = PERIODS_PER_YEAR) -> Optional[float]:
    """Z-score testing whether realized forward Sharpe is consistent with the registered backtest Sharpe."""
    if fwd_days < 5:
        return None
    se = sharpe_se_ann(backtest_sr, fwd_days, periods=periods)
    if not math.isfinite(se) or se <= 0:
        return None
    return round(float((fwd_sr - backtest_sr) / se), 3)


def recommend_size(
    evidence: Dict[str, object],
    ann_vol: float,
    hard_cap_usd: float = DEFAULT_HARD_CAP_USD,
    capacity_usd: float = DEFAULT_CAPACITY_USD,
    kelly_frac: float = DEFAULT_KELLY_FRAC,
    max_share: float = 1.0,
    min_p_positive: float = 0.60,
    fwd_days: int = 0,
    ramp_full_days: int = 182,
) -> Dict[str, object]:
    """Map shrunk Sharpe evidence to a bounded capital share and USD size.

    Rules:
      - If `shrunk_sr <= 0` or `p_positive < min_p_positive`, recommended size is 0 (zero-edge protection).
      - Raw fractional Kelly share on target book volatility: `kelly_frac * shrunk_sr / max(ann_vol, MIN_VOL_ANN)`.
      - Smooth forward maturity ramp: `ramp = min(1.0, sqrt(max(fwd_days, 0) / ramp_full_days))` when `ramp_full_days > 0`,
        so size scales smoothly as forward evidence matures instead of jumping on a binary date.
      - Strictly bounded by `min(hard_cap_usd, capacity_usd)`.
    """
    sr = float(evidence.get("shrunk_sr") or 0.0)
    p_pos = float(evidence.get("p_positive") or 0.0)
    ceiling = max(0.0, min(float(hard_cap_usd), float(capacity_usd)))
    if sr <= 0.0 or p_pos < min_p_positive or ceiling <= 0.0:
        return {
            "recommended_share": 0.0,
            "recommended_usd": 0.0,
            "raw_kelly_share": 0.0,
            "maturity_factor": round(min(1.0, math.sqrt(max(fwd_days, 0) / ramp_full_days)) if ramp_full_days > 0 else 1.0, 4),
            "binding_cap": "zero_edge" if ceiling > 0 else "hard_cap",
            "ceiling_usd": round(ceiling, 2),
        }
    vol = max(float(ann_vol), MIN_VOL_ANN)
    raw_share = kelly_frac * (sr / vol)
    maturity = min(1.0, math.sqrt(max(fwd_days, 0) / ramp_full_days)) if ramp_full_days > 0 else 1.0
    uncapped_share = raw_share * maturity
    share = min(max(uncapped_share, 0.0), float(max_share))
    rec_usd = share * ceiling
    if share >= max_share and uncapped_share > max_share:
        binding = "capacity" if capacity_usd < hard_cap_usd else "hard_cap"
    else:
        binding = "evidence"
    return {
        "recommended_share": round(float(share), 4),
        "recommended_usd": round(float(rec_usd), 2),
        "raw_kelly_share": round(float(raw_share), 4),
        "maturity_factor": round(float(maturity), 4),
        "binding_cap": binding,
        "ceiling_usd": round(ceiling, 2),
    }


def series_stats(r: pd.Series, periods: int = PERIODS_PER_YEAR) -> Dict[str, float]:
    """Compute forward stats on a daily return series."""
    r = pd.Series(r).dropna().astype(float)
    n = int(len(r))
    if n == 0:
        return {"days": 0, "total_return": 0.0, "sharpe": 0.0, "ann_vol": 0.15, "psr_0": 0.0, "skew": 0.0, "excess_kurtosis": 0.0}
    eq = (1.0 + r).cumprod()
    total = float(eq.iloc[-1] - 1.0)
    sr = float(sharpe(r, periods)) if n >= 2 else 0.0
    vol = float(r.std(ddof=1) * math.sqrt(periods)) if n >= 2 else 0.15
    psr = float(probabilistic_sharpe(r, 0.0)) if n >= 10 else float(stats.norm.cdf(sr / max(sharpe_se_ann(sr, n, periods), 1e-6))) if n >= 2 else 0.5
    skew = float(stats.skew(r)) if n >= 5 else 0.0
    kurt = float(stats.kurtosis(r, fisher=True)) if n >= 5 else 0.0
    return {
        "days": n,
        "total_return": round(total, 5),
        "sharpe": round(sr, 3),
        "ann_vol": round(vol if math.isfinite(vol) and vol > 0 else 0.15, 4),
        "psr_0": round(psr, 4),
        "skew": round(skew if math.isfinite(skew) else 0.0, 3),
        "excess_kurtosis": round(kurt if math.isfinite(kurt) else 0.0, 3),
    }


# Registered reference books & their documented dev/holdout priors from docs/HL_EDGE.md and APEX-check-for-agents.md.
# Forward records are loaded read-only from state/fund/{hl_shadow,paper_ideas}/*_daily.parquet.
DEFAULT_CANDIDATES: Tuple[dict, ...] = (
    {
        "name": "pilot_twin",
        "label": "stack_core pilot (3x, 5% cap)",
        "parquet": "state/fund/paper_ideas/pilot_twin_daily.parquet",
        "dev": StageEvidence("dev", sharpe_ann=-0.99, days=638, n_trials=REGISTRY_TRIALS),
        "holdout": StageEvidence("holdout", sharpe_ann=1.14, days=324, n_trials=2),
        "backtest_sr": 0.50,
        "default_vol": 0.14,
    },
    {
        "name": "netted_pilot_twin",
        "label": "netted carry+unlock (pilot caps)",
        "parquet": "state/fund/paper_ideas/netted_pilot_twin_daily.parquet",
        "dev": StageEvidence("dev", sharpe_ann=1.44, days=638, n_trials=REGISTRY_TRIALS),
        "holdout": StageEvidence("holdout", sharpe_ann=1.58, days=324, n_trials=2),
        "backtest_sr": 1.50,
        "default_vol": 0.14,
    },
    {
        "name": "full_stack_b",
        "label": "full_stack_b (ledger)",
        "parquet": "state/fund/hl_shadow/full_stack_b_daily.parquet",
        "dev": StageEvidence("dev", sharpe_ann=2.14, days=638, n_trials=REGISTRY_TRIALS),
        "holdout": StageEvidence("holdout", sharpe_ann=2.35, days=324, n_trials=2),
        "backtest_sr": 2.00,
        "default_vol": 0.22,
    },
    {
        "name": "hl_core",
        "label": "hl_core (ledger)",
        "parquet": "state/fund/hl_shadow/hl_core_daily.parquet",
        "dev": StageEvidence("dev", sharpe_ann=1.30, days=638, n_trials=REGISTRY_TRIALS),
        "holdout": StageEvidence("holdout", sharpe_ann=1.18, days=324, n_trials=2),
        "backtest_sr": 1.18,
        "default_vol": 0.12,
    },
    {
        "name": "carry_sameday",
        "label": "carry_sameday (paper_ideas)",
        "parquet": "state/fund/paper_ideas/carry_sameday_daily.parquet",
        "dev": None,
        "holdout": None,
        "backtest_sr": 1.20,
        "default_vol": 0.12,
    },
    {
        "name": "carry_glide_late",
        "label": "carry_glide_late (paper_ideas)",
        "parquet": "state/fund/paper_ideas/carry_glide_late_daily.parquet",
        "dev": None,
        "holdout": None,
        "backtest_sr": 1.15,
        "default_vol": 0.12,
    },
)


def _read_daily(path: Path) -> pd.Series:
    if not path.exists():
        return pd.Series(dtype=float)
    try:
        df = pd.read_parquet(path)
        return (df["net"] if "net" in df.columns else df.iloc[:, 0]).dropna().astype(float)
    except Exception:
        return pd.Series(dtype=float)


def evaluate_book(spec: dict, root: Path = Path("."), hard_cap_usd: float = DEFAULT_HARD_CAP_USD,
                  capacity_usd: float = DEFAULT_CAPACITY_USD) -> dict:
    """Evaluate one candidate book's combined evidence and recommended size (read-only)."""
    r = _read_daily(Path(root) / spec["parquet"])
    fwd = series_stats(r)
    stages: List[StageEvidence] = []
    if spec.get("dev") is not None:
        stages.append(spec["dev"])
    if spec.get("holdout") is not None:
        stages.append(spec["holdout"])
    if fwd["days"] >= 2:
        stages.append(StageEvidence("forward", sharpe_ann=fwd["sharpe"], days=fwd["days"], n_trials=1,
                                    skew=fwd["skew"], excess_kurtosis=fwd["excess_kurtosis"]))
    ev = combine_evidence(stages)
    default_vol = float(spec.get("default_vol", 0.15))
    if fwd["days"] >= 5 and fwd["ann_vol"] > 0:
        # Shrink short-sample volatility toward long-run backtest vol so a calm 2-week spell cannot inflate Kelly size
        w_vol = fwd["days"] / (fwd["days"] + 60.0)
        vol = math.sqrt(w_vol * (fwd["ann_vol"] ** 2) + (1.0 - w_vol) * (default_vol ** 2))
        vol = max(vol, default_vol * 0.75)
    else:
        vol = default_vol
    size = recommend_size(ev, ann_vol=vol, hard_cap_usd=hard_cap_usd, capacity_usd=capacity_usd, fwd_days=fwd["days"])
    z_bt = forward_vs_backtest_z(fwd["sharpe"], fwd["days"], float(spec.get("backtest_sr", 1.0)))
    return {
        "name": spec["name"],
        "label": spec["label"],
        "forward": fwd,
        "backtest_sr": float(spec.get("backtest_sr", 0.0)),
        "z_fwd_vs_bt": z_bt,
        "evidence": ev,
        "sizing": size,
    }


def daily_screen(root: Path = Path("."), hard_cap_usd: float = DEFAULT_HARD_CAP_USD,
                 capacity_usd: float = DEFAULT_CAPACITY_USD,
                 candidates: Sequence[dict] = DEFAULT_CANDIDATES) -> List[dict]:
    """Evaluate every candidate book read-only for the one-screen daily view."""
    return [evaluate_book(c, root=root, hard_cap_usd=hard_cap_usd, capacity_usd=capacity_usd) for c in candidates]


def format_screen(rows: Sequence[dict], hard_cap_usd: float = DEFAULT_HARD_CAP_USD,
                  capacity_usd: float = DEFAULT_CAPACITY_USD) -> str:
    """Render the one-screen daily summary table (plain markdown/ASCII)."""
    header = (
        f"APEX Evidence-to-Size Daily Screen (trials={REGISTRY_TRIALS}, hard_cap=${hard_cap_usd:,.0f}, capacity=${capacity_usd:,.0f})\n"
        f"{'Book':<22} {'Days':>4} {'FwdRet':>8} {'FwdSR':>6} {'BtSR':>5} {'z(F-B)':>6} {'ShrunkSR':>8} {'P(>0)':>6} {'Share':>6} {'RecUSD':>10}  Cap"
    )
    lines = [header, "-" * len(header.splitlines()[-1])]
    for row in rows:
        f = row["forward"]
        ev = row["evidence"]
        sz = row["sizing"]
        z = f"{row['z_fwd_vs_bt']:+6.2f}" if row["z_fwd_vs_bt"] is not None else "   n/a"
        fwd_ret = f"{f['total_return'] * 100:+7.2f}%" if f["days"] else "    wait"
        fwd_sr = f"{f['sharpe']:+6.2f}" if f["days"] >= 2 else "   n/a"
        lines.append(
            f"{row['name']:<22} {f['days']:>4d} {fwd_ret} {fwd_sr} {row['backtest_sr']:>5.2f} {z} "
            f"{ev['shrunk_sr']:+8.2f} {ev['p_positive']:>6.2f} {sz['recommended_share'] * 100:>5.1f}% "
            f"${sz['recommended_usd']:>9,.0f}  {sz['binding_cap']}"
        )
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Read-only APEX evidence-to-size governor and one-screen daily summary.")
    ap.add_argument("--root", default=".", help="Repository root containing state/fund/")
    ap.add_argument("--hard-cap", type=float, default=DEFAULT_HARD_CAP_USD, help="Owner/ramp hard cap in USD")
    ap.add_argument("--capacity", type=float, default=DEFAULT_CAPACITY_USD, help="Measured crash-exit capacity in USD")
    ap.add_argument("--json", action="store_true", help="Print JSON instead of table")
    a = ap.parse_args(argv)
    rows = daily_screen(root=Path(a.root), hard_cap_usd=a.hard_cap, capacity_usd=a.capacity)
    if a.json:
        print(json.dumps(rows, indent=2))
    else:
        print(format_screen(rows, hard_cap_usd=a.hard_cap, capacity_usd=a.capacity))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
