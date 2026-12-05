"""W66 (Pure Lane A; audit N-009): PROVEN_POSITIVE holds its error rate under DAILY re-scoring, not only for one look.

The forward-book ledger is rebuilt every day, so every day is a new look at every book. W62's Holm on the fixed-sample p-value held
alpha for one look; the audit re-scored zero-edge books daily from day 28 to day 180 and found 11 % of single books and 32 % of
10-book families showing at least one false PROVEN_POSITIVE day. The scorer now runs Holm on always-valid p-values (one-sided normal
mixture, Robbins 1970; Ville's inequality), which bounds the chance of ANY false PROVEN day over every look.

The Monte-Carlo here is seeded and uses the scorer's own functions for every verdict. Looks are skipped only where the verdict is
provably NOT_SIGNIFICANT without a call (t below the floor of 2, or below the rank-1 threshold), so the rates are the module's own.
Display only: nothing here is wired to an order path.
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal
from typing import List, Optional

import numpy as np
import pytest

from apex.fund import forward_books_universal_scorer as FBU

FIRST = FBU.MIN_VERDICT_SCORED_DAYS                     # 28: the first day a book is judged
HORIZON = FBU.SEQUENTIAL_PLANNED_HORIZON_DAYS          # 182: the planned verdict horizon
ALPHA = FBU.MULTIPLE_TESTING_ALPHA
MIN_T = float(FBU.PROVEN_POSITIVE_MIN_T_STAT)
SIMS = 400


def _t_paths(x: np.ndarray) -> np.ndarray:
    """t = mean / sd * sqrt(n) (sd with n - 1) of every prefix, along the last axis; column j is day j + 1."""
    n = np.arange(1, x.shape[-1] + 1, dtype=float)
    cs, cs2 = np.cumsum(x, axis=-1), np.cumsum(x * x, axis=-1)
    mean = cs / n
    var = (cs2 - n * mean * mean) / np.maximum(n - 1.0, 1.0)
    with np.errstate(divide="ignore", invalid="ignore"):
        return mean / np.sqrt(var) * np.sqrt(n)


def _dec(t: float) -> Decimal:
    return Decimal(repr(float(t)))


def _old_first_proven_day(t_path: np.ndarray, last: int) -> Optional[int]:
    """W62 rule, one book standing alone (a family of one): ``holm_significance`` re-run on every daily look."""
    for n in range(FIRST, last + 1):
        t = t_path[n - 1]
        if t < MIN_T:                                   # SIGNIFICANT needs t >= 2: no call can say otherwise
            continue
        if FBU.holm_significance([("b", _dec(t), n)])["b"]["significance"] == FBU.SIGNIFICANCE_SIGNIFICANT:
            return n
    return None


def _new_first_proven_day(t_path: np.ndarray, last: int) -> Optional[int]:
    """W66 rule: ``sequential_holm_significance`` re-run on every daily look."""
    for n in range(FIRST, last + 1):
        t = t_path[n - 1]
        if t < MIN_T:
            continue
        if FBU.sequential_holm_significance([("b", _dec(t), n)])["b"]["significance"] == FBU.SIGNIFICANCE_SIGNIFICANT:
            return n
    return None


@pytest.fixture(scope="module")
def null_paths() -> np.ndarray:
    """SIMS zero-edge books, iid N(0, 1 %) daily returns, HORIZON days each (seeded)."""
    return _t_paths(np.random.default_rng(20261205).normal(0.0, 0.01, (SIMS, HORIZON)))


# ------------------------------------------------------------------------------------------------ the failing case: W62, one look
def test_old_rule_holds_for_one_look_but_not_under_daily_rescoring(null_paths):
    one_look = sum(
        p[HORIZON - 1] >= MIN_T
        and FBU.holm_significance([("b", _dec(p[HORIZON - 1]), HORIZON)])["b"]["significance"] == FBU.SIGNIFICANCE_SIGNIFICANT
        for p in null_paths
    ) / SIMS
    ever = sum(_old_first_proven_day(p, HORIZON) is not None for p in null_paths) / SIMS
    assert one_look <= float(ALPHA)                     # one look at day 182: Holm holds (the audit: 1.75 %)
    assert ever > 0.08                                  # re-scored daily from day 28: the audit's ~11 % reproduces (> alpha)


# ------------------------------------------------------------------------------------------------ the fix: W66, every look
def test_new_rule_false_proven_rate_under_daily_rescoring_is_at_most_alpha(null_paths):
    ever = sum(_new_first_proven_day(p, HORIZON) is not None for p in null_paths) / SIMS
    assert ever <= float(ALPHA)                         # any false PROVEN day over days 28..182 (measured ~2 %)


def test_new_rule_still_holds_past_the_planned_horizon():
    """Always valid: the ledger keeps re-scoring after day 182; a year of daily looks still stays under alpha."""
    paths = _t_paths(np.random.default_rng(66).normal(0.0, 0.01, (200, 365)))
    ever = sum(_new_first_proven_day(p, 365) is not None for p in paths) / len(paths)
    assert ever <= float(ALPHA)


def test_family_of_ten_any_false_proven_under_daily_rescoring():
    """Ten independent zero-edge books scored together every day: the chance of ANY false PROVEN day in the family."""
    fams, m = 200, 10
    t = _t_paths(np.random.default_rng(599).normal(0.0, 0.01, (fams, m, HORIZON)))
    rank1 = ALPHA / Decimal(m)
    old_bar = {n: max(MIN_T, FBU.student_t_isf(float(rank1), n - 1)) for n in range(FIRST, HORIZON + 1)}
    new_bar = {n: max(MIN_T, float(FBU.sequential_t_threshold(n, rank1))) for n in range(FIRST, HORIZON + 1)}
    old_any = new_any = 0
    for f in range(fams):
        old_hit = new_hit = False
        for n in range(FIRST, HORIZON + 1):
            col = t[f, :, n - 1]
            top = float(np.max(col))
            # Equal day counts: Holm's rank-1 book is the largest t, tested at alpha / m. Below that bar nothing is rejected.
            if not old_hit and top >= old_bar[n]:
                res = FBU.holm_significance([(f"b{i}", _dec(col[i]), n) for i in range(m)])
                old_hit = any(v["significance"] == FBU.SIGNIFICANCE_SIGNIFICANT for v in res.values())
            if not new_hit and top >= new_bar[n]:
                res = FBU.sequential_holm_significance([(f"b{i}", _dec(col[i]), n) for i in range(m)])
                new_hit = any(v["significance"] == FBU.SIGNIFICANCE_SIGNIFICANT for v in res.values())
            if old_hit and new_hit:
                break
        old_any += old_hit
        new_any += new_hit
    assert old_any / fams > 0.15                        # W62 under daily looks (the audit: 32 %)
    assert new_any / fams <= float(ALPHA)


# ------------------------------------------------------------------------------------------------ power: a real edge still proves
def test_a_strong_edge_reaches_proven_by_the_horizon():
    """Annualised Sharpe 8 (daily mean 0.42 sd): every seeded path should be PROVEN well before day 182."""
    mu = 8.0 / 365 ** 0.5 * 0.01
    paths = _t_paths(np.random.default_rng(7).normal(mu, 0.01, (200, HORIZON)))
    days = [_new_first_proven_day(p, HORIZON) for p in paths]
    assert sum(d is not None for d in days) / len(days) >= 0.95
    assert sorted(d for d in days if d is not None)[len(days) // 2] <= 112


def _pts(rets: List[Decimal], start: date = date(2026, 6, 1)) -> List[FBU.DailyReturnPoint]:
    return [FBU.DailyReturnPoint(day=(start + timedelta(days=i)).isoformat(), raw_return=r) for i, r in enumerate(rets)]


def _spec() -> FBU.BookSpec:
    return next(s for s in FBU.discover_active_and_retired_books().active_books if s.name == "ts_trend")


def test_score_single_book_strong_edge_is_proven_with_the_sequential_fields():
    rng = np.random.default_rng(11)
    rets = [Decimal(repr(round(float(x), 10))) for x in rng.normal(0.004, 0.008, HORIZON)]
    rec = FBU.score_single_book(_spec(), _pts(rets), data_origin=FBU.ORIGIN_REAL_STATE, data_domains=("sim",))
    assert rec["forward_verdict"] == FBU.VERDICT_PROVEN_POSITIVE and rec["significance"] == FBU.SIGNIFICANCE_SIGNIFICANT
    assert rec["sequential_method"] == FBU.SEQUENTIAL_METHOD and rec["t_stat_days"] == HORIZON
    assert Decimal(rec["t_stat"]) >= Decimal(rec["corrected_t_threshold"]) == Decimal(rec["sequential_t_threshold"])
    assert Decimal(rec["p_value_sequential"]) <= ALPHA
    assert FBU._sequential_fields_ok(rec) is True


def test_a_noise_book_the_old_rule_called_proven_is_positive_so_far(null_paths):
    """A zero-edge path from the null set on the day W62 first called it PROVEN: W66 shows POSITIVE_SO_FAR."""
    rng = np.random.default_rng(20261205)
    raw = rng.normal(0.0, 0.01, (SIMS, HORIZON))           # the same draws as ``null_paths``
    checked = 0
    for i in range(SIMS):
        day = _old_first_proven_day(null_paths[i], HORIZON)
        if day is None or _new_first_proven_day(null_paths[i], day) is not None:
            continue
        rets = [Decimal(repr(float(x))) for x in raw[i, :day]]
        rec = FBU.score_single_book(_spec(), _pts(rets), data_origin=FBU.ORIGIN_REAL_STATE, data_domains=("sim",))
        if not rec["point_estimate_bar_passed"]:
            continue
        old = FBU.holm_significance([("b", FBU.compute_t_stat(rets), day)])["b"]
        if old["significance"] != FBU.SIGNIFICANCE_SIGNIFICANT:                 # float vs Decimal t exactly on the floor of 2
            continue
        assert rec["forward_verdict"] == FBU.VERDICT_POSITIVE_SO_FAR
        assert rec["significance"] == FBU.SIGNIFICANCE_NOT_SIGNIFICANT
        assert Decimal(rec["t_stat"]) < Decimal(rec["sequential_t_threshold"])
        checked += 1
        if checked == 3:
            break
    assert checked == 3


# ------------------------------------------------------------------------------------------------ the pure functions
def test_threshold_is_the_always_valid_p_value_bar():
    for n in (28, 40, 90, 182, 365):
        for level in (ALPHA, ALPHA / 3, ALPHA / 10):
            thr = FBU.sequential_t_threshold(n, level)
            assert thr >= Decimal("2.5")                                     # stricter than the one-look floor of 2
            assert FBU.sequential_p_value(thr, n) <= float(level)            # rounded up: on the bar is a rejection
            assert FBU.sequential_p_value(thr - Decimal("0.001"), n) > float(level)
    # tighter for a smaller level, and tightest near the planned horizon for alpha
    assert FBU.sequential_t_threshold(182, ALPHA / 10) > FBU.sequential_t_threshold(182, ALPHA)
    by_day = {n: FBU.sequential_t_threshold(n, ALPHA) for n in (28, 56, 112, 182, 365)}
    assert min(by_day, key=by_day.get) == HORIZON
    assert Decimal("2.7") < by_day[HORIZON] < Decimal("2.9")


def test_mixture_is_a_likelihood_ratio_with_mean_one_under_the_null():
    """E[L_n] = 1 when the daily mean is 0 (known sd): the martingale property Ville's inequality needs (quadrature check)."""
    n, rho = 100, float(FBU.SEQUENTIAL_MIXTURE_RHO)
    zs = np.linspace(-12.0, 12.0, 24001)
    dens = np.exp(-0.5 * zs * zs) / np.sqrt(2.0 * np.pi)
    lr = np.array([np.exp(FBU.mixture_log_likelihood_ratio(float(z), n, rho)) for z in zs])
    assert abs(float(np.sum(lr * dens) * (zs[1] - zs[0])) - 1.0) < 1e-6
    with pytest.raises(ValueError):
        FBU.mixture_log_likelihood_ratio(1.0, 0)
    with pytest.raises(ValueError):
        FBU.sequential_p_value(Decimal("3"), 1)


def test_sequential_holm_is_step_down_and_deterministic():
    cands = [("a", Decimal("6.0"), 120), ("b", Decimal("4.5"), 120), ("c", Decimal("2.5"), 120), ("d", Decimal("4.4"), 60)]
    out = FBU.sequential_holm_significance(cands)
    assert out == FBU.sequential_holm_significance(list(reversed(cands)))
    assert [out[k]["holm_rank"] for k in ("a", "b", "d", "c")] == [1, 2, 3, 4]
    assert out["a"]["holm_alpha_at_rank"] == "0.01250000" and out["c"]["holm_alpha_at_rank"] == "0.05000000"
    assert out["a"]["significance"] == out["b"]["significance"] == FBU.SIGNIFICANCE_SIGNIFICANT
    assert out["c"]["significance"] == FBU.SIGNIFICANCE_NOT_SIGNIFICANT              # t 2.5: one-look PROVEN, not sequential
    assert FBU.holm_significance([("c", Decimal("2.5"), 120)])["c"]["significance"] == FBU.SIGNIFICANCE_SIGNIFICANT
    for v in out.values():
        assert v["corrected_t_threshold"] == v["sequential_t_threshold"]           # the sequential bar is above the floor
        assert json.dumps(v)                                                        # strings and ints only, no floats
        assert not any(isinstance(x, float) for x in v.values())
