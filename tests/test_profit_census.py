"""apex/profit_census.py: the statistics are right, a census never reads a day that closes after its date, and it writes nothing."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import profit_census as pc


# ------------------------------------------------------------------------------------------------ fixtures
def _btc_hourly(days: pd.DatetimeIndex, seed: int = 1) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    idx = pd.date_range(days[0], days[-1] + pd.Timedelta(hours=23), freq="h")
    close = 50_000.0 * np.exp(np.cumsum(rng.normal(0, 0.004, len(idx))))
    return pd.DataFrame({"close": close, "volume": 1.0}, index=idx)


def _tree(root: Path, n_days: int = 40, seed: int = 7) -> pd.DatetimeIndex:
    """A minimal state/ and data/ tree: BTC hourly bars, two shadow books (one a copy of the other), one runner journal,
    one desk-book journal, and a tape-lab summary."""
    days = pd.date_range("2026-11-01", periods=n_days, freq="D")
    (root / "data/live_hl").mkdir(parents=True)
    _btc_hourly(days).to_parquet(root / "data/live_hl/BTC_1h.parquet")
    rng = np.random.default_rng(seed)
    shadow = root / "state/fund/hl_shadow"
    shadow.mkdir(parents=True)
    a = pd.DataFrame({"net": rng.normal(0.002, 0.004, n_days)}, index=days)
    a.to_parquet(shadow / "carry_daily.parquet")
    a.to_parquet(shadow / "carry_copy_daily.parquet")
    pd.DataFrame({"net": rng.normal(-0.001, 0.01, n_days)}, index=days).to_parquet(shadow / "night_fade_daily.parquet")
    runner = root / "state/hl_core_exec/stack"
    runner.mkdir(parents=True)
    eq, lines = 10_000.0, []
    for d in days:
        for h in (1, 13):
            eq *= 1.0 + float(rng.normal(0.0005, 0.003))
            lines.append(json.dumps({"ran": str(d + pd.Timedelta(hours=h)), "venue": "paper", "equity": eq,
                                     "fills": [{"coin": "BTC", "ok": True, "filled_qty": 0.01, "avg_px": 50_000.0}]}))
    (runner / "journal.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    desk = root / "state/desk_books"
    desk.mkdir(parents=True)
    (desk / "journal.jsonl").write_text("\n".join(json.dumps({"book": "whale_follow", "day": str(d.date()), "net": 0.001, "scored": True})
                                                  for d in days[::3]) + "\n", encoding="utf-8")
    lab = root / "state/tape_lab"
    lab.mkdir(parents=True)
    (lab / "summary.json").write_text(json.dumps({"t_bar": 3.9, "next_look": 28, "cells": [
        {"universe": "crypto", "signal": "flow", "hold_h": 1, "days": 19, "gross_bp_day": 52.0, "net_bp_day": -400.0, "t_net": -7.0, "turnover_day": 65.0},
        {"universe": "xyz", "signal": "premium", "hold_h": 24, "days": 17, "gross_bp_day": 48.0, "net_bp_day": 31.0, "t_net": 1.27, "turnover_day": 2.5}]}),
        encoding="utf-8")
    hl = root / "data/hl/live/d1"
    hl.mkdir(parents=True)
    pd.DataFrame({"c": 50_000.0 * np.exp(np.cumsum(rng.normal(0, 0.02, n_days))), "v": 1_000.0, "h": 1.0, "l": 1.0},
                 index=days).to_parquet(hl / "BTC.parquet")
    return days


def _digest(root: Path) -> dict:
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(root.rglob("*")) if p.is_file()}


# ------------------------------------------------------------------------------------------------ statistics
def test_newey_west_lag_zero_is_the_plain_standard_error():
    x = np.random.default_rng(3).normal(0.001, 0.01, 200)
    plain = x.std(ddof=0) / math.sqrt(len(x))
    assert pc.nw_se_mean(x, lag=0) == pytest.approx(plain, rel=1e-12)
    assert pc.nw_lag(30) == 3 and pc.nw_lag(100) == 4


def test_ols_alpha_beta_recovers_a_known_line():
    rng = np.random.default_rng(5)
    x = rng.normal(0, 0.03, 2000)
    y = 0.0007 + 0.4 * x + rng.normal(0, 0.002, 2000)
    a, b, t = pc.ols_alpha_beta(y, x)
    assert a == pytest.approx(0.0007, abs=1e-4) and b == pytest.approx(0.4, abs=0.01) and t > 5


def test_book_stats_dollars_and_drawdown():
    idx = pd.date_range("2026-11-01", periods=4, freq="D")
    st = pc.book_stats(pd.Series([0.01, -0.02, 0.01, 0.0], index=idx), None)
    total = 1.01 * 0.98 * 1.01 * 1.0 - 1
    assert st["total"] == pytest.approx(total) and st["net_usd"] == pytest.approx(10_000 * total)
    assert st["net_usd_day"] == pytest.approx(10_000 * total / 4)
    assert st["max_dd"] == pytest.approx(0.02) and st["worst_day"] == pytest.approx(-0.02)
    # a first row covering 8 calendar days spreads the dollars over 8 + 3 days, not 4 rows
    assert pc.book_stats(pd.Series([0.01, -0.02, 0.01, 0.0], index=idx), None, calendar_days=11)["net_usd_day"] == pytest.approx(10_000 * total / 11)


def test_holm_counts_a_cluster_once_and_bonferronis_inside_it():
    p = {"a1": 0.001, "a2": 0.002, "b": 0.02, "c": 0.5}
    cl = {"a1": 1, "a2": 1, "b": 2, "c": 3}
    h = pc.holm_clusters(p, cl, alpha=0.05)
    # cluster 1: min p 0.001 * 2 = 0.002 <= 0.05/3; cluster 2: 0.02 <= 0.05/2; cluster 3: 0.5 > 0.05
    assert h["a1"]["distinguishable"] and h["a2"]["distinguishable"] and h["b"]["distinguishable"] and not h["c"]["distinguishable"]
    assert h["a2"]["p_adj"] == pytest.approx(0.004)
    h2 = pc.holm_clusters({"x": 0.02, "y": 0.02, "z": 0.02}, {"x": 1, "y": 2, "z": 3})
    assert not any(v["distinguishable"] for v in h2.values())          # 0.02 > 0.05/3: Holm stops at the first


def test_link_clusters_finds_duplicates_and_correlated_variants():
    idx = pd.date_range("2026-11-01", periods=30, freq="D")
    rng = np.random.default_rng(11)
    base = pd.Series(rng.normal(0, 0.01, 30), index=idx)
    s = {"a": base, "a_copy": base.copy(), "a_2x": 2 * base, "noise": pd.Series(rng.normal(0, 0.01, 30), index=idx)}
    cl, dup = pc.link_clusters(s)
    assert cl["a"] == cl["a_copy"] == cl["a_2x"] != cl["noise"]
    assert dup == {"a_copy": "a"}


def test_capacity_scales_with_the_square_root_of_size():
    adv = {"BTC": pd.Series(1e9, index=pd.date_range("2026-10-01", periods=60, freq="D"))}
    vol = {"BTC": pd.Series(0.03, index=adv["BTC"].index)}
    fills = [{"day": "2026-11-10", "coin": "BTC", "notional": 1_000.0, "equity": 10_000.0}] * 10
    cp = pc.capacity(fills, adv, vol, days=10.0)
    assert cp["fills_used"] == 10 and cp["turnover_ann"] == pytest.approx(36.5)          # 10 x 10 % of equity in 10 days
    d = cp["impact_drag_at"]
    assert d["1000000"] / d["10000"] == pytest.approx(10.0)
    assert cp["aum_participation"] == pytest.approx(0.01 / (1_000.0 / (10_000.0 * 1e9)))
    assert pc.capacity([{"day": "2026-11-10", "coin": "NOPE", "notional": 1.0, "equity": 1.0}], adv, vol, 10.0)["fills_skipped"] == 1


def test_closed_drops_days_that_close_after_as_of():
    idx = pd.date_range("2026-12-06", periods=4, freq="D")
    s = pc.closed(pd.Series([1.0, 2.0, 3.0, 4.0], index=idx), pd.Timestamp("2026-12-08"))
    assert list(s.index.strftime("%Y-%m-%d")) == ["2026-12-06", "2026-12-07"]


def test_equity_to_daily_uses_the_last_equity_of_each_day():
    t = pd.to_datetime(["2026-11-01 01:00", "2026-11-01 23:00", "2026-11-02 05:00", "2026-11-03 22:00"])
    d = pc.equity_to_daily(pd.Series([100.0, 110.0, 99.0, 108.9], index=t))
    assert d.loc["2026-11-01"] == pytest.approx(0.10) and d.loc["2026-11-02"] == pytest.approx(-0.10) and d.loc["2026-11-03"] == pytest.approx(0.10)


# ------------------------------------------------------------------------------------------------ the census on a tree
def test_census_on_a_tree_grades_flags_and_writes_nothing(tmp_path):
    days = _tree(tmp_path)
    before = _digest(tmp_path)
    as_of = days[-1] + pd.Timedelta(days=1)
    c = pc.build(tmp_path, as_of)
    assert _digest(tmp_path) == before                                    # read-only
    books = {b["book"]: b for b in c["books"]}
    assert {"hl_shadow:carry", "hl_shadow:carry_copy", "hl_shadow:night_fade", "runner:stack", "desk_books:whale_follow"} <= set(books)
    assert books["hl_shadow:carry_copy"]["duplicate_of"] == "hl_shadow:carry"
    assert any(f.startswith("DUPLICATE") for f in books["hl_shadow:carry_copy"]["kill_flags"])
    assert books["desk_books:whale_follow"]["verdict"] == "IRREGULAR_NOT_TESTED"
    assert books["hl_shadow:carry"]["n_days"] == len(days) and "beta_btc" in books["hl_shadow:carry"]
    assert books["runner:stack"]["capacity"]["fills_used"] > 0
    # cost 65 x 7 = 455 bp a day > the best gross of any cell (52): dead; 2.5 x 7 = 17.5 bp < 52: alive
    assert [x["structural_kill"] for x in c["labs"]] == [True, False]
    assert c["labs"][0]["cost_bp_day"] == pytest.approx(455.0) and c["labs"][0]["best_gross_any_cell"] == pytest.approx(52.0)
    assert sorted(b["rank"] for b in c["books"]) == list(range(1, len(c["books"]) + 1))
    json.dumps(pc._clean(c), default=pc._json_default, allow_nan=False)  # strict JSON
    md = pc.render_markdown(c)
    assert "Profit census" in md and "hl_shadow:carry" in md


def test_census_as_of_t_ignores_everything_after_t(tmp_path):
    """Prefix invariance: appending later days to every store leaves the census as of T unchanged, number for number."""
    days = _tree(tmp_path, n_days=40)
    as_of = days[29] + pd.Timedelta(days=1)
    first = pc.build(tmp_path, as_of)
    shadow = tmp_path / "state/fund/hl_shadow/carry_daily.parquet"
    d = pd.read_parquet(shadow)
    extra = pd.DataFrame({"net": [0.5, -0.5]}, index=pd.date_range(days[-1] + pd.Timedelta(days=1), periods=2, freq="D"))
    pd.concat([d, extra]).to_parquet(shadow)
    with (tmp_path / "state/hl_core_exec/stack/journal.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ran": str(days[-1] + pd.Timedelta(days=3)), "venue": "paper", "equity": 1.0}) + "\n")
    d2 = pd.read_parquet(shadow)
    d2.iloc[35:, 0] = 9.0                                                  # rewrite days after T: must not matter
    d2.to_parquet(shadow)
    second = pc.build(tmp_path, as_of)
    keys = ("n_days", "total", "net_usd", "t", "alpha_bp", "beta_btc", "max_dd", "verdict", "rank")
    a = {b["book"]: tuple(b.get(k) for k in keys) for b in first["books"]}
    b = {b["book"]: tuple(b.get(k) for k in keys) for b in second["books"]}
    assert a == b


def test_shuffled_returns_are_not_distinguishable(tmp_path):
    """A census of pure noise books finds nothing after Holm (the shuffled-label control for a measurement)."""
    days = _tree(tmp_path, n_days=40)
    rng = np.random.default_rng(99)
    shadow = tmp_path / "state/fund/hl_shadow"
    for f in shadow.glob("*_daily.parquet"):
        f.unlink()
    for i in range(25):
        pd.DataFrame({"net": rng.permutation(rng.normal(0.0, 0.01, len(days)))}, index=days).to_parquet(shadow / f"noise{i}_daily.parquet")
    c = pc.build(tmp_path, days[-1] + pd.Timedelta(days=1))
    assert not any((b.get("mean_test") or {}).get("distinguishable") for b in c["books"] if b["book"].startswith("hl_shadow:noise"))


def test_module_is_paper_only():
    assert pc.EXECUTION_MODE == "PAPER_SHADOW_ONLY" and pc.LIVE_ORDER_CAPABLE is False
