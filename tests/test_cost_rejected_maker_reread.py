"""W61 A15 F7b: cost-rejected families on the post-only maker kernel. Synthetic data only; no file under data/ is read."""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import cost_rejected_maker_reread as m
from apex.sweep_14c_closure_engine import ClosureError

REPO = Path(__file__).resolve().parents[1]


def _bars(n: int = 1500, seed: int = 0, start: str = "2021-01-01") -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, periods=n, freq="h")
    r = rng.normal(0, 0.006, n)
    r[rng.choice(np.arange(300, n - 20), 12, replace=False)] *= 9        # shocks for rule A
    c = 100 * np.exp(np.cumsum(r))
    o = np.r_[c[0], c[:-1]]
    spread = np.abs(rng.normal(0, 0.0003, n)) + 1e-6
    h, lo = np.maximum(o, c) * (1 + spread), np.minimum(o, c) * (1 - spread)
    v = rng.lognormal(10, 0.4, n)
    jam = rng.choice(np.arange(300, n - 20), 20, replace=False)
    v[jam] *= 6.0
    h[jam], lo[jam] = np.maximum(o[jam], c[jam]) * 1.00001, np.minimum(o[jam], c[jam]) * 0.99999
    return pd.DataFrame({"open": o, "high": h, "low": lo, "close": c, "volume": v}, index=idx)


def _data(n: int = 1500, coins=("BTC", "ETH", "XRP"), start: str = "2021-01-01") -> dict:
    return {c: _bars(n, i, start) for i, c in enumerate(coins)}


# ------------------------------------------------------------------------------------------------ the filter
def test_filter_on_repo_triage_matches_registration():
    fams = m.cost_rejected_families(m.read_triage(REPO / "docs" / "idea_triage.csv"))
    got = {f["family"]: f["bucket"] for f in fams}
    assert got == {"round_numbers": m.ALREADY, "volume_jam": m.RERUN, "higher_moments": m.RERUN, "aftershock_decay": m.RERUN,
                   "cme_settlement": m.RERUN, "delist_last_minutes": m.NOT_RERUNNABLE, "contract_spec_changes": m.NOT_RERUNNABLE,
                   "margin_rules_misread": m.NOT_BINDING, "builder_vol_spill": m.NOT_BINDING}
    assert set(m.RULES) | {"cme_settlement"} == {k for k, v in got.items() if v == m.RERUN}


def test_filter_flags_unknown_cost_family_and_ignores_other_classes():
    rows = [{"family": "new_thing", "class": "REJECT", "reason": "Dies at the taker fee."},
            {"family": "x", "class": "DONE", "reason": "cost"},
            {"family": "y", "class": "REJECT", "reason": "No mechanism at all."}]
    out = m.cost_rejected_families(rows)
    assert [(r["family"], r["bucket"], r["cost_words"]) for r in out] == [("new_thing", m.UNCLASSIFIED, "taker")]


# ------------------------------------------------------------------------------------------------ rules and positions
def test_hold_positions_delay_hold_and_override():
    E = np.zeros((12, 1))
    E[2, 0], E[4, 0] = 1, -1
    W = m.hold_positions(E, hold=3, delay=1)[:, 0]
    assert list(W) == [0, 0, 0, 1, 1, -1, -1, -1, 0, 0, 0, 0]
    assert m.hold_positions(E, 3, delay=2)[3, 0] == 0 and m.hold_positions(E, 3, delay=2)[4, 0] == 1


def test_aftershock_fires_only_on_slow_decay_at_s_plus_3():
    n = 400
    idx = pd.date_range("2022-01-01", periods=n, freq="h")
    rng = np.random.default_rng(3)
    r = rng.normal(0, 0.002, n)
    s = 300
    r[s] = 0.05
    slow = r.copy()
    slow[s + 1:s + 4] = [0.03, 0.025, 0.02]                    # mean |r| / |r_s| = 0.5 > 0.3611
    fast = r.copy()
    fast[s + 1:s + 4] = [0.002, -0.001, 0.001]
    for rr, fires in ((slow, True), (fast, False)):
        c = 100 * np.exp(np.cumsum(rr))
        df = pd.DataFrame({"open": c, "high": c, "low": c, "close": c, "volume": 1.0}, index=idx)
        sig = m.aftershock_signal(df)
        assert bool(sig.iloc[s + 3] == 1.0) is fires
        assert (sig.iloc[: s + 3] == 0).all()
    assert abs(m.K_OMORI - (1 / 2 + 1 / 3 + 1 / 4) / 3) < 1e-12


def test_cme_event_mask_last_friday_london_dst():
    idx = pd.DatetimeIndex(["2023-03-31 14:00", "2023-03-31 15:00", "2023-01-27 15:00", "2023-01-27 14:00", "2023-01-20 15:00",
                            "2023-11-24 15:00"])
    assert list(m.cme_event_mask(idx)) == [True, False, True, False, False, True]


@pytest.mark.parametrize("rule", sorted(m.RULES))
def test_causality_proof_passes_and_leak_is_caught(rule):
    p = m.causality_proof(_data(), rule)
    assert p["prefix_equal"] and p["post_cut_decisions_changed"] and p["foresight_control_prefix_changed"] and p["passes"]


def test_a_leaky_rule_fails_the_proof(monkeypatch):
    def leaky(df):
        return np.sign(df["close"].shift(-1) / df["close"] - 1).fillna(0.0)
    monkeypatch.setitem(m.RULES, "volume_jam", leaky)
    assert not m.causality_proof(_data(), "volume_jam")["prefix_equal"]


# ------------------------------------------------------------------------------------------------ fills and measurement
def test_verdict_scenario_is_the_post_only_queue_and_zero_fee_is_hypothetical():
    assert m.SCENARIOS[m.PRIMARY]["fill"] == "bar_queue" and m.SCENARIOS[m.PRIMARY]["fee_bp"] == 1.5
    assert m.SCENARIOS["maker_queue_double"] == {"fill": "bar_queue", "fee_bp": 3.0, "half_spread_bp": 1.0, "taker_bp": 9.0}
    assert "HYPOTHETICAL" in [k for k, v in m.SCENARIOS.items() if v["fee_bp"] == 0.0 and v["fill"] == "bar_queue"][0]


def test_touch_without_trade_through_does_not_fill():
    """A buy rests at open x (1 - 1 bp); a bar whose low only touches the level is not a fill, so the position stays flat and the entry is
    re-posted; a bar that trades through fills at the level (better than the open by the half spread)."""
    T = 3
    O = np.full((T, 1), 100.0)
    lvl = 100.0 * (1 - 1e-4)
    L = np.array([[lvl], [lvl - 0.01], [99.0]])
    H, C = np.full((T, 1), 100.5), np.full((T, 1), 100.0)
    R, F = np.zeros((T, 1)), np.zeros((T, 1))
    W = np.ones((T, 1, 1))
    res = m.maker_kernel(O, H, L, C, R, F, W, **m.SCENARIOS[m.PRIMARY])
    assert res["entry_posted"][0] == 2 and res["entry_filled"][0] == 1


def test_evaluate_rule_uses_the_queue_and_reports_every_clause():
    sets = {"build": _data(1200, start="2024-01-01"), "test": _data(1500, start="2020-01-01")}
    rec = m.evaluate_rule(sets, {}, "higher_moments", draws=0)
    t = rec["periods"]["test"]
    q = t["scenarios"][m.PRIMARY]
    assert q["fill"] == "bar_queue" and q["entry_fill_rate"] is not None and q["entry_fill_rate"] < 1.0
    assert t["scenarios"]["maker_upper_bound"]["sharpe"] >= t["scenarios"]["taker"]["sharpe"]
    assert set(rec["clauses"]) == {"1_test_sharpe_ge_0.75", "2_build_sharpe_gt_0", "3_test_double_cost_gt_0", "4_test_one_bar_late_gt_0",
                                   "5_beats_control_p95", "6_events_ge_100", "7_pbo_lt_0.5"}
    assert rec["verdict"] in ("FAIL", "PASSES_DEVELOPMENT") and 0.0 <= t["pbo"]["pbo"] <= 1.0
    assert t["trials"] == m.REGISTRY_TRIALS and t["events"] >= t["entries"] > 0


def test_breakeven_fee_is_the_linear_zero_crossing():
    assert m.breakeven_maker_fee_bp(3.0, 1.5) == pytest.approx(3.0)
    assert m.breakeven_maker_fee_bp(-1.0, -2.0) == pytest.approx(-1.5)
    assert m.breakeven_maker_fee_bp(1.0, 1.0) is None


def test_y2026_is_refused_by_name(tmp_path):
    with pytest.raises(ClosureError):
        m.load_period(tmp_path, "y2026")


def test_module_is_paper_only():
    assert m.PAPER_SHADOW_ONLY and not m.LIVE_ORDER_CAPABLE
    src = (REPO / "apex" / "cost_rejected_maker_reread.py").read_text(encoding="utf-8")
    assert "from apex.live" not in src and "from .live" not in src and "import requests" not in src
