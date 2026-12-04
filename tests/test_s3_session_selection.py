"""Tests for apex.sessions.s3_selection (docs/pending/s3_session_selection_wf_pbo.md). Synthetic data only: no real data, no holdout."""
from __future__ import annotations

import ast
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex.sessions import s3_selection as s3

MOD = Path(s3.__file__)


def _bars(idx: pd.DatetimeIndex, seed: int, drift_hour: int = 21, drift: float = 0.0015, sd: float = 0.004) -> pd.DataFrame:
    r = np.random.default_rng(seed).normal(0, sd, len(idx)) + np.where(idx.hour == drift_hour, drift, 0.0)
    c = 100 * np.exp(np.cumsum(r))
    o = np.r_[100.0, c[:-1]]
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) * 1.002, "low": np.minimum(o, c) * 0.998, "close": c}, index=idx)


def _flat(idx: pd.DatetimeIndex, px: float = 100.0) -> pd.DataFrame:
    v = np.full(len(idx), px)
    return pd.DataFrame({"open": v, "high": v, "low": v, "close": v}, index=idx)


FULL = pd.date_range("2020-01-01", "2025-12-31 23:00", freq="h")


# ------------------------------------------------------------------------------------------------ flags and imports
def test_paper_only_flags_and_no_live_or_network_import():
    assert s3.PAPER_SHADOW_ONLY is True and s3.LIVE_ORDER_CAPABLE is False
    tree = ast.parse(MOD.read_text(encoding="utf-8"))
    mods = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            mods |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            mods.add(("." * n.level) + (n.module or ""))
    assert not any("live" in m.split(".") for m in mods)
    assert not mods & {"requests", "urllib", "urllib.request", "socket", "http.client", "ccxt", "websockets"}


def test_trial_count_is_imported_not_hardcoded():
    src = MOD.read_text(encoding="utf-8")
    assert "from ..trials import REGISTRY_TRIALS" in src
    assert "320" not in src


# ------------------------------------------------------------------------------------------------ candidates
def test_twenty_two_candidates_fixed_order():
    c = s3.candidates()
    assert len(c) == 22 and len({n for n, _, _ in c}) == 22
    assert {g for _, _, g in c} == {1, -1}
    assert c[0] == ("asia_00_08_utc_long", "asia_00_08_utc", 1) and c[1][2] == -1


def test_candidate_matrix_reads_only_its_own_timestamp():
    idx = pd.date_range("2024-03-01", "2024-04-15", freq="h")
    full = s3.candidate_matrix(idx)
    part = s3.candidate_matrix(idx[100:400])
    np.testing.assert_array_equal(full[100:400], part)
    assert set(np.unique(full)) <= {-1.0, 0.0, 1.0}


# ------------------------------------------------------------------------------------------------ data guards
def test_forbidden_period_refused_by_name(tmp_path):
    with pytest.raises(s3.S3SelectionError):
        s3.load_bars(tmp_path, periods=("build", "y2026"))


def test_load_bars_joins_periods_and_trims_to_sample(tmp_path):
    for per, rng_ in (("test", ("2023-12-31 20:00", "2023-12-31 23:00")), ("build", ("2024-01-01 00:00", "2026-01-02 00:00"))):
        (tmp_path / "lab" / per).mkdir(parents=True)
        idx = pd.date_range(*rng_, freq="h")
        _flat(idx).assign(volume=1.0).to_parquet(tmp_path / "lab" / per / "BTC.parquet")
    d = s3.load_bars(tmp_path)["BTC"]
    assert d.index[0] == pd.Timestamp("2023-12-31 20:00")
    assert d.index[-1] == pd.Timestamp("2025-12-31 23:00")
    assert d.index.is_monotonic_increasing and not d.index.duplicated().any()


def test_walk_forward_training_respects_embargo():
    days = pd.date_range("2020-01-01", "2025-12-31", freq="D")
    for R, train, trade in s3.year_windows(days):
        assert days[train].max() < R - s3.EMBARGO
        assert days[trade].min() == R
        assert not (train & trade).any()


# ------------------------------------------------------------------------------------------------ execution realism
def test_no_mid_fill_flat_bars_never_fill_a_post_only_entry():
    idx = pd.date_range("2024-01-01", periods=72, freq="h")
    inp = s3.book_inputs({"BTC": _flat(idx)}, "BTC", {})
    S = np.ones((len(idx), 1))
    maker = s3.run_schedules(inp, S, "maker_queue")
    taker = s3.run_schedules(inp, S, "taker")
    assert np.all(maker == 0.0)                 # no trade-through: the resting order never fills, so nothing is held or paid
    assert taker[0, 0] == pytest.approx(-4.5e-4)   # a taker pays its fee on entry


def test_funding_paid_by_longs_on_settlement_bars_and_unknown_counted():
    idx = pd.date_range("2024-01-01", periods=72, freq="h")
    rates = pd.Series(1e-4, index=pd.date_range("2024-01-01 08:00", periods=8, freq="8h"))
    inp = s3.book_inputs({"BTC": _flat(idx)}, "BTC", {"BTC": rates})
    d = s3.run_schedules(inp, np.ones((len(idx), 1)), "gross")
    assert d[1, 0] == pytest.approx(-3e-4)      # day 2: settlements 08, 16 and next day's 00 belong to bars 07, 15, 23
    short = s3.run_schedules(inp, -np.ones((len(idx), 1)), "gross")
    assert short[1, 0] == pytest.approx(3e-4)
    none = s3.book_inputs({"BTC": _flat(idx)}, "BTC", {})
    assert none["F_unknown"].sum() > 0 and np.all(none["F"] == 0.0)


def test_one_bar_late_shifts_the_schedule():
    idx = pd.date_range("2024-01-01", periods=48, freq="h")
    b = _bars(idx, 3)
    inp = s3.book_inputs({"BTC": b}, "BTC", {})
    S = np.zeros((len(idx), 1))
    S[5:10] = 1.0
    late = s3.run_schedules(inp, S, "gross", delay=1)
    Sl = np.zeros_like(S)
    Sl[6:11] = 1.0
    np.testing.assert_allclose(late, s3.run_schedules(inp, Sl, "gross"))


# ------------------------------------------------------------------------------------------------ selection
def test_random_pick_control_is_deterministic():
    idx = pd.date_range("2021-12-25", "2025-12-31 23:00", freq="h")
    a = s3.random_pick_schedules(idx, 5, seed=7)
    b = s3.random_pick_schedules(idx, 5, seed=7)
    np.testing.assert_array_equal(a, b)
    assert np.all(a[idx < s3.REFITS[0]] == 0)


def test_flat_year_when_no_candidate_has_a_positive_training_sharpe():
    days = pd.date_range("2020-01-01", "2025-12-31", freq="D")
    rng = np.random.default_rng(0)
    daily = rng.normal(-0.01, 0.001, (len(days), 22))
    picks = s3.walk_forward_picks(daily, days)
    assert all(p["pick"] is None and p["index"] is None for p in picks)
    idx = pd.date_range("2020-01-01", "2025-12-31 23:00", freq="h")
    assert np.all(s3.pick_schedule(idx, picks) == 0)


def test_prefix_hash_ignores_decisions_after_the_cut():
    idx = pd.date_range("2022-12-30", "2023-12-31", freq="h")
    picks = [{"refit": "2023-01-01", "pick": "a", "index": 0, "train_sharpe": 1.0, "train_days": 5, "train_sharpes": [1.0]},
             {"refit": "2024-01-01", "pick": "b", "index": 1, "train_sharpe": 1.0, "train_days": 5, "train_sharpes": [1.0]}]
    s = np.zeros(len(idx))
    cut = pd.Timestamp("2023-07-01")
    a = s3.decisions_sha256(picks, idx, s, cut)
    p2 = [dict(picks[0]), {**picks[1], "pick": "z", "train_sharpes": [9.0]}]
    s2 = s.copy()
    s2[np.asarray(idx >= cut)] = 1.0
    assert s3.decisions_sha256(p2, idx, s2, cut) == a
    s2[0] = 1.0
    assert s3.decisions_sha256(p2, idx, s2, cut) != a


# ------------------------------------------------------------------------------------------------ full pipeline (synthetic, ~1 minute)
@pytest.fixture(scope="module")
def planted():
    bars = {"BTC": _bars(FULL, 1)}
    proof = s3.causality_proof(bars, {}, "BTC")
    res = s3.evaluate_book(bars, {}, "BTC", draws=4, proof=proof)
    return proof, res


def test_causality_proof_holds_and_the_foresight_control_is_caught(planted):
    proof, _ = planted
    wf, nc = proof["walk_forward"], proof["negative_control_foresight"]
    assert wf["prefix_equal"] and wf["future_changed"]
    assert not nc["prefix_equal"]
    assert proof["passes"] is True


def test_walk_forward_finds_a_planted_session_and_late_stress_kills_it(planted):
    _, res = planted
    assert [p["pick"] for p in res["picks"]] == ["hour_season_21_22_utc_long"] * 4
    assert res["oos"]["maker_queue"]["sharpe"] > 0.75
    assert res["pbo"]["pbo"] < 0.5
    # the drift lives in one hour: a schedule one bar late holds hour 22 and loses the cost
    assert res["clauses"]["3_one_bar_late_positive"] is False
    assert res["verdict"] == "FAIL"


def test_no_proof_means_the_causality_clause_fails():
    bars = {"BTC": _bars(pd.date_range("2024-06-01", "2025-12-31 23:00", freq="h"), 2)}
    res = s3.evaluate_book(bars, {}, "BTC", draws=0, proof=None)
    assert res["clauses"]["8_causality_proof"] is False
    assert res["clauses"]["4_beats_random_pick_p95"] is False
    assert res["verdict"] != "PASSES_DEVELOPMENT"
