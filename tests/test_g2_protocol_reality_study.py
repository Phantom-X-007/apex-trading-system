"""G2 protocol-reality study on synthetic panels and a synthetic data root. No file under the real data/ is read."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import g2_protocol_reality_study as g

COINS = ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF"]


def _root(tmp: Path, days: str = "2022-01-01", end: str = "2026-09-30", seed: int = 0) -> Path:
    rng = np.random.default_rng(seed)
    idx = pd.date_range(days, end, freq="D")
    n = len(idx)
    for d in ("universe", "fees/fees", "fees/revenue", "llama/tvl"):
        (tmp / d).mkdir(parents=True, exist_ok=True)
    for i, c in enumerate(["BTC"] + COINS):
        px = 100 * np.exp(np.cumsum(rng.normal(0, 0.03, n)))
        flow = np.exp(rng.normal(10, 0.3, n))
        if c != "BTC":
            for k in range(150, n - 40, 90):                          # pump + collapse episodes: price +30 % over 7 days, fees -60 %
                px[k - 6:] *= 1.05
                flow[k - 7:k] *= 0.3
        pd.DataFrame({"close": px, "qvol": 1e8 / (i + 1) * np.ones(n), "funding": rng.normal(1e-4, 1e-4, n)},
                     index=idx).to_parquet(tmp / "universe" / f"{c}USDT.parquet")
        if c != "BTC":
            pd.DataFrame({"usd": flow}, index=idx).to_parquet(tmp / "fees" / "fees" / f"{c}.parquet")
            pd.DataFrame({"usd": flow * 0.4}, index=idx).to_parquet(tmp / "fees" / "revenue" / f"{c}.parquet")
    pd.DataFrame({"tvl": np.ones(n)}, index=idx).to_parquet(tmp / "llama" / "tvl" / "AAA.parquet")
    return tmp


def _panels(root: Path, end: str = g.DEV_END):
    P, Q, F = (x.loc[:end] for x in g.load_universe(root))
    return P, Q, F, g.flow_panel(root / "fees" / "fees", P.index, P.columns), g.flow_panel(root / "fees" / "revenue", P.index, P.columns)


def test_flows_are_read_one_day_late(tmp_path):
    P, Q, F, fees, rev = _panels(_root(tmp_path))
    t = P.index[400]
    base = g.signal_frames(P, fees, rev)["fee_chg"]
    f2 = fees.copy()
    f2.loc[t, "AAAUSDT"] *= 50
    moved = g.signal_frames(P, f2, rev)["fee_chg"]
    assert base.loc[:t, "AAAUSDT"].equals(moved.loc[:t, "AAAUSDT"])
    assert moved.loc[P.index[401], "AAAUSDT"] != base.loc[P.index[401], "AAAUSDT"]


def test_trigger_matches_registered_thresholds(tmp_path):
    P, Q, F, fees, rev = _panels(_root(tmp_path))
    s = g.signal_frames(P, fees, rev)
    trig = g.trigger_matrix(P, Q, fees, rev)
    assert trig.to_numpy().any() and not trig["BTCUSDT"].any()
    on = trig.stack()
    on = on[on].index
    assert all(s["price_ret"].loc[d, c] >= 0.15 and s["worst"].loc[d, c] <= -0.25 for d, c in on)
    assert (g.PUMP_MIN, g.DROP_MAX) == (0.15, -0.25)


def test_events_do_not_overlap_and_weights_hedge(tmp_path):
    P, Q, F, fees, rev = _panels(_root(tmp_path))
    ev = g.events_from_trigger(g.trigger_matrix(P, Q, fees, rev), g.DEV_START, g.DEV_END)
    for c in {c for c, _ in ev}:
        ts = sorted(t for cc, t in ev if cc == c)
        assert all((b - a).days >= g.HOLD for a, b in zip(ts, ts[1:]))
    w = g.weights_from_events(ev[:1], P.index, P.columns)
    c, t = ev[0]
    i = P.index.get_loc(t)
    assert w[c].iloc[i:i + g.HOLD].eq(-0.1).all() and w["BTCUSDT"].iloc[i:i + g.HOLD].eq(0.1).all()
    assert w[c].iloc[i + g.HOLD] == 0 and w.drop(columns=[c, "BTCUSDT"]).abs().sum().sum() == 0
    late = g.weights_from_events(ev[:1], P.index, P.columns, delay=1)
    assert late[c].iloc[i] == 0 and late[c].iloc[i + 1] == -0.1


def test_causality_proof_passes_and_catches_the_leak(tmp_path):
    P, Q, F, fees, rev = _panels(_root(tmp_path))
    p = g.causality_proof(P, Q, fees, rev, pd.Timestamp("2023-07-01"), g.DEV_START, g.DEV_END)
    assert p["prefix_equal"] and p["post_cut_triggers_changed"] and p["leaky_control_prefix_changed"] and p["passes"]


def test_evaluate_reports_every_clause(tmp_path):
    P, Q, F, fees, rev = _panels(_root(tmp_path))
    rec = g.evaluate(P, Q, F, fees, rev, g.DEV_START, g.DEV_END, draws=5)
    assert rec["events"] > 0 and rec["control_draws"] == 5 and 0 <= rec["pbo"]["pbo"] <= 1 and rec["trials"] == g.REGISTRY_TRIALS
    assert set(g.dev_clauses(rec)) == {"1_sharpe_ge_0.75", "2_double_cost_gt_0", "3_one_day_late_gt_0", "4_beats_control_p95",
                                       "5_events_ge_100", "6_pbo_lt_0.5"}


def test_run_development_never_holds_a_holdout_price(tmp_path, monkeypatch):
    root = _root(tmp_path / "data")
    seen_ends = []
    real = g.evaluate

    def spy(P, *a, **k):
        seen_ends.append(P.index.max())
        return real(P, *a, **k)
    monkeypatch.setattr(g, "evaluate", spy)
    monkeypatch.setattr(g, "dev_clauses", lambda rec: {"forced_fail": False})
    out = g.run(root, tmp_path / "reports", draws=2)
    assert seen_ends == [pd.Timestamp(g.DEV_END)] and not out["holdout_opened"]
    assert not (tmp_path / "reports" / g.OPENED_FILE).exists()


def test_holdout_opens_once_only_after_a_full_pass(tmp_path, monkeypatch):
    root = _root(tmp_path / "data")
    monkeypatch.setattr(g, "MIN_EVENTS", 1)
    monkeypatch.setattr(g, "dev_clauses", lambda rec: {"all": True})
    out = g.run(root, tmp_path / "reports", draws=2)
    assert out["holdout_opened"] and out["holdout"]["window"] == [g.HOLD_START, g.HOLD_END]
    assert (tmp_path / "reports" / g.OPENED_FILE).read_text(encoding="utf-8").split() == [g.NAME]
    with pytest.raises(SystemExit):
        g.run(root, tmp_path / "reports", draws=2)


def test_census_names_what_is_missing(tmp_path):
    c = g.census(_root(tmp_path))
    assert c["fees_and_revenue"] == len(COINS) and c["with_binance_perp"] == len(COINS) and c["with_perp_and_tvl"] == 1
    assert "fdv_usd" in c["missing"] and c["llama_dir_holds"] == ["tvl"]
    json.dumps(c)


def test_module_is_paper_only():
    src = Path(g.__file__).read_text(encoding="utf-8")
    assert g.PAPER_SHADOW_ONLY and not g.LIVE_ORDER_CAPABLE
    assert "from apex.live" not in src and "from .live" not in src and "import requests" not in src
