"""Wave 40-G: the section 14C Top-10 closure engine, the statarb_band S20 control fix and the trial-count lockstep.

Covers: the weekend fade ramp (transitions, step-downs, fail-closed records, parity with the Lane B ramp), cascade_follow (causal prefix proof with
a negative control, O4 veto, magnet selection, decisions), the maker-only kernel (fills, forced exits, fees and rebates, exact parity with
hour_season and lead_lag, causality), the VENUE re-triage on the real docs/idea_triage.csv, the spot identity guard and the rotation_calm forensic,
S20 (controls on every window, fail closed without them, the legacy holdout reading), and the snapshot (sha256, tamper rejection, no floats).
Real-data checks skip where `data/` or `state/` is not on the machine (CI); the synthetic ones always run.
"""
from __future__ import annotations

import ast
import json
import random
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import sweep_14c_closure_engine as e
from apex.trials import REGISTRY_TRIALS

ROOT = Path(__file__).resolve().parents[1]
ROOTS = e.discover_roots()
HAS_LAB = e.locate("data/lab/test", ROOTS) is not None and e.locate("data/lab/build", ROOTS) is not None
needs_lab = pytest.mark.skipif(not HAS_LAB, reason="data/lab is not on this machine")
SUN0 = date.fromisoformat(e.RAMP_START_SUNDAY)


def recs(vals, traded=None):
    return [{"sunday": (SUN0 + timedelta(weeks=i)).isoformat(), "pnl": v, **({} if traded is None else {"traded": traded[i]})} for i, v in enumerate(vals)]


def step_of(vals, **kw):
    return e.replay_ramp(recs(vals), **kw)["step"]


# ------------------------------------------------------------------------------------------------ module invariants and helpers
def test_lane_a_flags_and_no_live_network_clock_or_write_in_core():
    assert e.PAPER_SHADOW_ONLY is True and e.LIVE_ORDER_CAPABLE is False and e.VIEWER_SAFE is True and e.SCHEMA == "apex.sweep_14c_closure.v1"
    tree = ast.parse((ROOT / "apex" / "sweep_14c_closure_engine.py").read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add(("." * node.level) + (node.module or ""))
    bad = {"requests", "httpx", "urllib", "socket", "http", "ccxt", "subprocess", "datetime.datetime"}
    assert not [m for m in imported if m.split(".")[0] in bad]
    assert not [m for m in imported if "live" in m.split(".") or m.startswith("apex.live") or m.startswith(".live")]
    mains = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "main"]
    assert len(mains) == 1
    rest = ast.Module(body=[n for n in tree.body if not (isinstance(n, ast.FunctionDef) and n.name == "main")], type_ignores=[])
    for node in ast.walk(rest):                                              # file writes and clock reads live in main() only
        if isinstance(node, ast.Call):
            f = node.func
            assert not (isinstance(f, ast.Attribute) and f.attr in {"write_text", "write_bytes", "mkdir", "unlink", "rename", "replace", "touch", "time", "now"}), ast.dump(f)
            assert not (isinstance(f, ast.Name) and f.id in {"open", "exec", "eval", "__import__"}), f.id
        assert not (isinstance(node, ast.Import) and any(a.name in {"time", "datetime", "os", "shutil"} for a in node.names))


def test_exact_number_helpers_fail_closed():
    for bad in (True, None, float("nan"), "nan", "inf", Decimal("NaN"), "x", 0.1, [1]):
        with pytest.raises(e.ClosureError):
            e.D(bad)
    assert e.D("0.25") == Decimal("0.25") and e.D(3) == 3
    assert e.num(float("nan")) is None and e.num(float("inf")) is None and e.num(None) is None and e.num(True) is None
    assert e.num(0.1 + 0.2, 6) == "0.300000" and e.num(np.float64(2.5), 2) == "2.50" and e.num(7) == "7.000000" and e.num(Decimal("1.005"), 2) == "1.00"
    assert e._has_float({"a": [1, {"b": 0.5}]}) and not e._has_float({"a": ["0.5", 1, None, True]})


def test_discover_roots_follows_the_git_pointer_from_a_worktree(tmp_path):
    main, wt = tmp_path / "main", tmp_path / "wt"
    gitdir = main / ".git" / "worktrees" / "w1"
    gitdir.mkdir(parents=True)
    (main / "data").mkdir()
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
    (gitdir / "commondir").write_text("../..\n", encoding="utf-8")
    assert e.discover_roots(wt) == [wt.resolve(), main.resolve()]
    assert e.locate("data", e.discover_roots(wt)) == main.resolve() / "data" and e.root_label(main / "data", e.discover_roots(wt)) == "main_checkout_via_git_pointer"
    (gitdir / "commondir").unlink()                                          # no commondir file: the .../.git/worktrees/<name> layout
    assert e.discover_roots(wt) == [wt.resolve(), main.resolve()]
    (wt / ".git").write_text("not a pointer", encoding="utf-8")
    assert e.discover_roots(wt) == [wt.resolve()]
    assert e.discover_roots(tmp_path / "missing") == [(tmp_path / "missing").resolve()]


def test_registry_trials_is_read_from_trials_py_not_hardcoded():
    assert e.registry_trials(ROOTS) == REGISTRY_TRIALS


# ------------------------------------------------------------------------------------------------ item 3: the weekend fade ramp
def test_ramp_constants_are_the_owners_table():
    assert e.RAMP_STEPS == (Decimal("0.07"), Decimal("0.25"), Decimal("0.50"), Decimal("1.00")) and e.RAMP_DEFAULT_STEP == 1
    assert (e.RAMP_STEP2_MIN_WEEKENDS, e.RAMP_STEP3_MIN_WEEKENDS) == (6, 12) and e.RAMP_START_SUNDAY == "2026-11-29" and SUN0.weekday() == 6
    assert (e.RAMP_BAD_WEEKEND, e.RAMP_MAX_DD, e.RAMP_MIN_SHARPE) == (Decimal("-0.02"), Decimal("0.10"), Decimal("0.5"))
    master = (ROOT / "docs" / "APEX_MASTER_STRATEGY.md").read_text(encoding="utf-8")
    for needle in ("| 1 | **25%** | 6 traded forward weekends", "| 2 | **50%** | 12 traded forward weekends", "| 3 | **100%** | Holds while the step-2",
                   "Two weekends in a row below -2%, or drawdown > 10% of sleeve capital"):
        assert needle in master


def test_no_forward_weekend_means_step_1_the_owners_start_and_it_is_eligible_now():
    out = e.evaluate_fade_size_ramp(ROOTS, records=[])
    assert out["current_step"] == 1 and out["current_share"] == "0.25" and out["step_1_eligible_now"] is True
    assert out["baseline_step"] == 0 and out["baseline_share"] == "0.07" and out["owner_target_name"] == "step_1_25pct" and out["gates"] is None
    assert "Lane B" in out["lane_b_note"] and "owner-approved Lane B PR" in out["lane_b_note"]


def test_step_up_needs_six_traded_weekends_positive_total_and_no_weekend_below_the_limit():
    assert step_of([Decimal("0.004")] * 5) == 1                              # five is not six
    assert step_of([Decimal("0.004")] * 6) == 2
    assert step_of([Decimal("0.01"), Decimal("-0.015"), Decimal("0.01"), Decimal("0.01"), Decimal("0.01"), Decimal("0.01")]) == 2      # -1.5 % is above the limit
    assert step_of([Decimal("0.03"), Decimal("-0.021"), Decimal("0.03"), Decimal("0.03"), Decimal("0.03"), Decimal("0.03")]) == 1       # one weekend past -2 %: no step up
    assert step_of([Decimal("-0.001")] * 6) == 1                              # cumulative net must be above 0
    assert step_of([Decimal("0")] * 6) == 1                                   # and not merely not negative
    assert step_of([Decimal("0.004")] * 6 + [Decimal("0.004")] * 5) == 2      # step 3 needs 12 traded weekends


def test_step_down_on_two_in_a_row_below_the_limit_or_drawdown_past_ten_percent():
    assert step_of([Decimal("-0.021"), Decimal("-0.021")]) == 0               # step 1 -> 0
    assert step_of([Decimal("-0.021"), Decimal("0.001"), Decimal("-0.021")]) == 1      # not in a row
    assert step_of([Decimal("-0.02"), Decimal("-0.02")]) == 1                 # exactly -2 % is not below -2 %
    assert step_of([Decimal("-0.06"), Decimal("-0.06")]) == 0                 # two bad weekends and a 11.6 % drawdown: one step, not two
    assert step_of([Decimal("-0.11")]) == 0                                   # drawdown alone past 10 %
    assert step_of([Decimal("-0.099")]) == 1
    # from step 2 a step down lands on step 1, and the demotion counts from the step actually run
    up = [Decimal("0.004")] * 6
    assert step_of(up + [Decimal("-0.021"), Decimal("-0.021")]) == 1
    # max_step holds the step at every move
    assert step_of([Decimal("0.004")] * 6, cap=1) == 1 and step_of([Decimal("0.004")] * 6, cap=0) == 0


def test_step_three_is_promoted_on_twelve_weekends_and_held_only_while_the_window_holds():
    good = [Decimal("0.004")] * 12
    assert step_of(good) == 3
    r = e.replay_ramp(recs(good))
    assert [t["step_after"] for t in r["trail"]][:5] == [1, 1, 1, 1, 1] and r["trail"][5]["step_after"] == 2 and r["trail"][11]["step_after"] == 3
    bad_tail = good + [Decimal("-0.01")] * 12                                 # the latest 12 weekends lose: back to step 2, not further
    assert e.replay_ramp(recs(bad_tail))["step"] <= 2
    flat = [Decimal("0.0001"), Decimal("-0.0001")] * 6 + [Decimal("0.004")] * 6                 # the 12-weekend window needs Sharpe > 0.5 and a positive total
    assert step_of(flat[:12]) <= 2
    w = e.ramp_gates(3, e.ramp_records(recs(good)))["step_2_to_3"]
    assert w["met"] is True and w["sharpe"] > Decimal("0.5") and w["total"] > 0 and w["max_drawdown"] < Decimal("0.10")


def test_an_untraded_weekend_moves_nothing_and_is_not_counted():
    traded = [True] * 5 + [False] + [True] * 6
    vals = [Decimal("0.004")] * 5 + [Decimal("0")] + [Decimal("0.004")] * 6
    r = e.replay_ramp(recs(vals, traded))
    assert r["readable"] and r["step"] == 2 and e.ramp_gates(r["step"], r["records"])["traded_weekends"] == 11
    with pytest.raises(e.ClosureError):
        e.ramp_records(recs([Decimal("0.01")], [False]))                      # a weekend that did not trade must have pnl 0


@pytest.mark.parametrize("bad", [
    [{"sunday": "2026-11-29", "pnl": Decimal("0.01")}, {"sunday": "2026-11-29", "pnl": Decimal("0.01")}],             # a Sunday twice
    [{"sunday": "2026-11-30", "pnl": Decimal("0.01")}],                      # a Monday
    [{"sunday": "2026-13-29", "pnl": Decimal("0.01")}], [{"sunday": "29-11-2026", "pnl": Decimal("0.01")}], [{"sunday": 20261129, "pnl": Decimal("0.01")}],
    [{"sunday": "2026-11-29", "pnl": float("nan")}], [{"sunday": "2026-11-29", "pnl": float("inf")}], [{"sunday": "2026-11-29", "pnl": True}],
    [{"sunday": "2026-11-29", "pnl": "x"}], [{"sunday": "2026-11-29", "pnl": None}], [{"sunday": "2026-11-29", "pnl": Decimal("1.5")}],
    [{"sunday": "2026-11-29", "pnl": Decimal("0.01"), "traded": "yes"}], [{"sunday": "2026-11-29"}], ["2026-11-29"], "not a list", None,
])
def test_an_unreadable_record_is_step_zero_never_a_larger_step(bad):
    r = e.replay_ramp(bad)
    assert r["step"] == 0 and r["readable"] is False and "unreadable" in r["why"]


def test_record_loading_reads_state_read_only_and_fails_closed(tmp_path):
    st = tmp_path / "state" / "fade_forward_2026"
    st.mkdir(parents=True)
    f = st / "fade_ramp_state.json"
    f.write_text(json.dumps({"weekends": recs([0.004] * 6), "max_step": 3}), encoding="utf-8")
    before = f.read_bytes()
    out = e.evaluate_fade_size_ramp([tmp_path])
    assert out["record_found"] and out["record_readable"] and out["current_step"] == 2 and out["traded_weekends"] == 6 and f.read_bytes() == before
    assert out["gates"]["step_1_to_2"]["met"] is True and out["gates"]["step_down"]["triggered"] is False
    assert out["trail"][-1] == {"sunday": (SUN0 + timedelta(weeks=5)).isoformat(), "pnl": "0.004000", "traded": True, "step_after": 2}
    for text in ("{not json", '{"weekends": [{"sunday": "2026-11-29", "pnl": NaN}]}', '{"max_step": 0, "max_step": 3, "weekends": []}', '{"nope": 1}', "[1, 2]"):
        f.write_text(text, encoding="utf-8")
        bad = e.evaluate_fade_size_ramp([tmp_path])
        assert bad["record_found"] and bad["record_readable"] is False and bad["current_step"] == 0 and bad["step_1_eligible_now"] is False
    f.write_text(json.dumps({"weekends": recs([0.004] * 12), "max_step": 1}), encoding="utf-8")
    assert e.evaluate_fade_size_ramp([tmp_path])["current_step"] == 1       # max_step holds it
    f.unlink()
    assert e.evaluate_fade_size_ramp([tmp_path])["record_found"] is False


def test_the_twin_agrees_with_the_lane_b_ramp_on_random_records():
    try:
        from apex.live import stack_exec as s
    except Exception as exc:                                                 # a machine without the live package's dependencies
        pytest.skip(f"apex.live.stack_exec not importable here: {exc}")
    par = e.lane_b_ramp_parity(ROOTS)
    assert par["readable"] and par["matches_owner_table"] is True and par["constants_matching"] == par["constants_checked"] == 8 and par["default_step_in_lane_b"] == 1
    rnd = random.Random(40_007)
    for case in range(60):
        n = rnd.randint(1, 16)
        vals = [Decimal(str(round(rnd.choice([0.012, 0.004, 0.0, -0.004, -0.019, -0.021, -0.035, 0.02]) + rnd.uniform(-0.002, 0.002), 4))) for _ in range(n)]
        traded = [rnd.random() > 0.15 for _ in range(n)]
        vals = [v if t else Decimal(0) for v, t in zip(vals, traded)]
        records = recs(vals, traded)
        live_recs = s._ramp_records(records)
        mine_recs = e.ramp_records(records)
        step_l = step_m = 1
        for i in range(len(live_recs)):
            step_l, why_l = s._ramp_next(step_l, live_recs[: i + 1])
            step_m, why_m = e.ramp_next(step_m, mine_recs[: i + 1])
            assert step_l == step_m, (case, i, why_l, why_m)
        if live_recs:
            lm = s._ramp_stats(live_recs)
            mm = e.ramp_stats(mine_recs)
            assert all(a == b for a, b in zip(lm, mm))


# ------------------------------------------------------------------------------------------------ item 6: cascade_follow
def synth(n=2600, seed=3, shocks=(), start="2022-01-01"):
    """Hourly bars on a calm random walk; each (index, return) in `shocks` is a high-volume bar closing near its extreme."""
    idx = pd.date_range(start, periods=n, freq="h", name="t")
    rng = np.random.default_rng(seed)
    r = rng.normal(0, 0.004, n)
    vol = rng.uniform(900, 1100, n)
    for i, x in shocks:
        r[i], vol[i] = x, 12000.0
    close = 100 * np.exp(np.cumsum(r))
    open_ = np.r_[100.0, close[:-1]]
    hi = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.0008, n)))
    lo = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.0008, n)))
    for i, x in shocks:                                                      # the close sits at the extreme: not a wick
        hi[i], lo[i] = (open_[i], close[i]) if x < 0 else (close[i], open_[i])
    return pd.DataFrame({"open": open_, "high": hi, "low": lo, "close": close, "volume": vol}, index=idx)


def funding(n=2600, sign=1.0, start="2022-01-01"):
    return pd.Series(sign * 0.0001, index=pd.date_range(start, periods=n // 8 + 2, freq="8h"))


def test_o4_wick_veto_flags_a_bar_that_gave_back_its_range():
    idx = pd.date_range("2024-01-01", periods=4, freq="h")
    d = pd.DataFrame({"open": [100, 100, 100, 100.0], "high": [100, 100, 100, 100.0], "low": [90, 90, 90, 100.0], "close": [90.5, 99.0, 95.0, 100.0],
                      "volume": 1.0}, index=idx)
    down = e.o4_wick_veto(d, -1)
    assert list(down) == [False, True, False, True]                          # closed at the low: a cascade; back near the high: a wick; zero range: no veto-proof
    up = e.o4_wick_veto(d.assign(high=[110, 110, 110, 100.0], low=[100, 100, 100, 100.0], close=[109.5, 101.0, 105.0, 100.0]), 1)
    assert list(up) == [False, True, False, True]
    with pytest.raises(e.ClosureError):
        e.follow_events(pd.DataFrame(), d, 0)


def test_follow_events_are_the_inverse_of_c244_and_the_o4_veto_removes_wicks():
    cf = e._cf()
    d = synth(shocks=[(1000, -0.12), (1100, 0.12)])
    rate = pd.concat([funding(1050, 1.0), funding(1700, -1.0, "2022-02-12")]).sort_index()
    rate = rate[~rate.index.duplicated()]
    f = cf.features(d, rate)
    fires_dn, veto_dn = e.follow_events(f, d, -1)
    fires_up, veto_up = e.follow_events(f, d, 1)
    fade, squeeze = np.asarray(cf.events(f, 1, 3.0, 3.0)), np.asarray(cf.events(f, -1, 3.0, 3.0))
    assert fade.sum() >= 1 and squeeze.sum() >= 1
    assert np.array_equal(fires_dn | veto_dn, fade) and np.array_equal(fires_up | veto_up, squeeze)     # the same events, nothing added or lost
    assert not (fires_dn & veto_dn).any() and fires_dn[1000] and fires_up[1100]
    wick = d.copy()
    wick.iloc[1000, wick.columns.get_loc("low")] = wick["open"].iloc[1000] * 0.60               # same -12 % close, but it printed -40 % first and came back
    f2 = cf.features(wick, rate)
    a, b = e.follow_events(f2, wick, -1)
    assert np.asarray(cf.events(f2, 1, 3.0, 3.0))[1000] and not a[1000] and b[1000]               # still C244's event, now vetoed as a wick
    assert e.follow_events(f2, wick, -1, o4=False)[0][1000] and e.follow_events(f, d, -1, o4=False)[0][1000]


def test_next_magnet_picks_the_nearest_dense_cluster_ahead_exactly():
    clusters = [{"px": "97.0", "notional_usd": "400000"}, {"px": "99.0", "notional_usd": "100000"}, {"px": "95.5", "notional_usd": "900000"},
                {"px": "103.0", "notional_usd": "700000"}, {"px": "88.0", "notional_usd": "9000000"}]
    down = e.next_magnet(-1, "100", clusters)
    assert down == {"px": "97.0", "notional_usd": "400000", "distance_pct": "0.03"}     # 99 is too small, 88 is 12 % away
    assert e.next_magnet(1, "100", clusters)["px"] == "103.0" and e.next_magnet(-1, "100", clusters, max_distance_pct="0.02") is None
    assert e.next_magnet(-1, "100", [{"px": "97.0", "notional_usd": "10"}]) is None and e.next_magnet(1, "100", []) is None
    tie = [{"px": "97", "notional_usd": "300000"}, {"px": "103", "notional_usd": "500000"}]
    assert e.next_magnet(1, "100", tie)["px"] == "103" and e.next_magnet(-1, "100", tie)["px"] == "97"
    for bad in (dict(side=0), dict(mark_px="0"), dict(mark_px=float("nan")), dict(mark_px=True)):
        with pytest.raises(e.ClosureError):
            e.next_magnet(bad.get("side", -1), bad.get("mark_px", "100"), clusters)
    with pytest.raises(e.ClosureError):
        e.next_magnet(-1, "100", [{"px": "-1", "notional_usd": "5"}])


def test_follow_decision_allows_reductions_first_vetoes_o4_and_needs_a_magnet():
    cl = [{"px": "97", "notional_usd": "400000"}]
    assert e.follow_decision(-1, "100", cl, o4_veto=True, reduce_only=True)["action"] == "ALLOW_REDUCTION"      # never blocked, whatever else says no
    assert e.follow_decision(-1, "100", cl, o4_veto=False)["action"] == "FOLLOW_SHORT"
    assert e.follow_decision(1, "100", [{"px": "103", "notional_usd": "400000"}], o4_veto=False)["action"] == "FOLLOW_LONG"
    assert e.follow_decision(-1, "100", cl, o4_veto=True)["action"] == "NO_TRADE" and "O4" in e.follow_decision(-1, "100", cl, o4_veto=True)["reason"]
    assert e.follow_decision(-1, "100", [], o4_veto=False)["action"] == "NO_TRADE"
    assert e.follow_decision(-1, "100", cl, o4_veto=False, event_fired=False)["action"] == "NO_TRADE"
    for kw in ({"o4_veto": 1}, {"o4_veto": None}, {"o4_veto": False, "reduce_only": "no"}, {"o4_veto": False, "event_fired": 1}):
        with pytest.raises(e.ClosureError):
            e.follow_decision(-1, "100", cl, **kw)


def test_prefix_sha256_proof_passes_for_the_rule_and_catches_the_leaky_negative_control():
    d = synth(n=2600, shocks=[(1000, -0.12), (1010, -0.11), (1900, -0.12), (2300, 0.12)])
    bars, rates = {"AAA": d, "BBB": synth(n=2600, seed=9, shocks=[(1050, -0.12), (2000, -0.13)])}, {"AAA": funding(), "BBB": funding()}
    cut = d.index[1500]
    proof = e.causality_proof(bars, rates, cut)
    assert proof["prefix_equal"] is True and proof["prefix_sha256"] == proof["prefix_sha256_after_future_shuffle"]
    assert proof["future_changed_something"] is True and proof["proof_nontrivial"] is True and proof["decisions_before_cut"] >= 2
    assert proof["negative_control_detects_leak"] is True and proof["negative_control_prefix_sha256"] != proof["negative_control_after_future_shuffle"]
    nb, nr = e.perturb_future(bars, rates, cut)
    for c in bars:                                                           # the shuffle leaves the past bit for bit alone and changes the future
        pd.testing.assert_frame_equal(nb[c][nb[c].index < cut], bars[c][bars[c].index < cut], check_freq=False)
        assert not np.allclose(nb[c][nb[c].index >= cut]["close"], bars[c][bars[c].index >= cut]["close"])
        assert nr[c][nr[c].index <= cut].equals(rates[c][rates[c].index <= cut])


def test_decisions_hash_is_sensitive_to_the_decisions_themselves():
    d = synth(shocks=[(1000, -0.12)])
    a = e.cascade_follow_decisions({"A": d}, {"A": funding()})
    assert a["A"]["follow_down"][1000] and e.decisions_sha256(a, {"A": d}) == e.decisions_sha256(a, {"A": d})
    b = {"A": {k: v.copy() for k, v in a["A"].items()}}
    b["A"]["follow_down"][1000] = False
    assert e.decisions_sha256(a, {"A": d}) != e.decisions_sha256(b, {"A": d})
    assert e.decisions_sha256(a, {"A": d}, d.index[900]) == e.decisions_sha256(b, {"A": d}, d.index[900])      # the difference is after the cut


def test_the_replay_refuses_the_2026_holdout_period():
    with pytest.raises(e.ClosureError):
        e.run_cascade_follow(ROOT, periods=("y2026",))
    with pytest.raises(e.ClosureError):
        e.run_cascade_follow(ROOT, periods=("build", "test", "y2026"))


@needs_lab
def test_real_data_replay_is_development_only_and_honest_about_its_numbers():
    root = e.locate("data/lab/build", ROOTS).parent.parent
    r = e.run_cascade_follow(root, draws=0, max_coins=5, date_range=("2020-03-01", "2021-12-31"), periods=("test",))
    t = r["periods"]["test"]
    assert t["available"] and set(t["sides"]) == {"follow_down", "follow_up"}
    for s in t["sides"].values():
        assert s["events_after_veto"] <= s["events_before_veto"] and s["events"] <= s["events_after_veto"]
        assert s["passes"] == (s["clears_bar"] and s["beats_control"])
        if not s["clears_bar"]:
            assert s["control_draws"] == 0 and s["beats_control"] is False       # a side under its bar fails; no control is bought to rescue it
    off = e.run_cascade_follow(root, draws=0, max_coins=5, date_range=("2020-03-01", "2021-12-31"), periods=("test",), o4=False)
    for n, s_on in t["sides"].items():
        s_off = off["periods"]["test"]["sides"][n]
        assert s_off["events_before_veto"] == s_on["events_before_veto"] == s_off["events_after_veto"] >= s_on["events_after_veto"]      # the veto only removes events


# ------------------------------------------------------------------------------------------------ item 7: the maker kernel
def arrays(T=40, N=3, seed=0):
    rng = np.random.default_rng(seed)
    o = 100 * np.exp(np.cumsum(rng.normal(0, 0.003, (T, N)), axis=0))
    c = o * np.exp(rng.normal(0, 0.003, (T, N)))
    h = np.maximum(o, c) * (1 + np.abs(rng.normal(0, 0.001, (T, N))))
    l = np.minimum(o, c) * (1 - np.abs(rng.normal(0, 0.001, (T, N))))
    R = np.vstack([o[1:] / o[:-1] - 1, np.zeros((1, N))])
    F = np.where(np.arange(T)[:, None] % 8 == 7, rng.normal(0.0001, 0.00005, (T, N)), 0.0)
    W = np.where(rng.random((T, N)) > 0.5, rng.choice([-1.0, 1.0], (T, N)), 0.0)
    return o, h, l, c, R, F, W


def test_certain_fills_equal_the_closed_form_taker_book():
    o, h, l, c, R, F, W = arrays()
    for fee in (0.0, 1.5, 4.5, -0.3):
        k = e.maker_kernel(o, h, l, c, R, F, W[:, None, :], fill="certain", fee_bp=fee)
        prev = np.vstack([np.zeros((1, W.shape[1])), W[:-1]])
        want = (W * R).sum(axis=1) - np.abs(W - prev).sum(axis=1) * fee * 1e-4 - (W * F).sum(axis=1)
        assert np.allclose(k["pnl"][:, 0], want, atol=1e-15) and np.allclose(k["turn"][:, 0], np.abs(W - prev).sum(axis=1))
    low = e.maker_kernel(o, h, l, c, R, F, W[:, None, :], fill="certain", fee_bp=1.5)["pnl"].sum()
    high = e.maker_kernel(o, h, l, c, R, F, W[:, None, :], fill="certain", fee_bp=4.5)["pnl"].sum()
    reb = e.maker_kernel(o, h, l, c, R, F, W[:, None, :], fill="certain", fee_bp=-0.5)["pnl"].sum()
    assert reb > low > high                                                   # a rebate pays, a maker fee costs less than a taker fee


def one_bar_world(side_bars):
    """Two coins' worth of nothing: bar 0 posts, bar 1 shows the exit. Each bar is (open, high, low, close)."""
    a = np.array(side_bars, dtype=float)
    return a[:, 0:1], a[:, 1:2], a[:, 2:3], a[:, 3:4]


def test_a_passive_entry_fills_only_on_a_trade_through_and_misses_are_not_trades():
    # target +1 from bar 0 to bar 1; buy level = 100 x (1 - 2 bp) = 99.98
    base = dict(fill="bar_queue", fee_bp=1.5, half_spread_bp=2.0)
    W = np.array([[[1.0]], [[0.0]], [[0.0]]])
    R = np.zeros((3, 1))
    F = np.zeros((3, 1))
    o, h, l, c = one_bar_world([(100, 101, 99.90, 100.5), (101, 102, 100.5, 101.5), (101, 102, 100.5, 101.5)])
    k = e.maker_kernel(o, h, l, c, R, F, W, **base)
    assert k["entry_filled"][0] == 1 and k["entry_posted"][0] == 1            # low 99.90 < 99.98: traded through
    o, h, l, c = one_bar_world([(100, 101, 99.99, 100.5), (101, 102, 100.5, 101.5), (101, 102, 100.5, 101.5)])
    k = e.maker_kernel(o, h, l, c, R, F, W, **base)
    assert k["entry_filled"][0] == 0 and k["entry_posted"][0] == 1 and abs(k["pnl"][:, 0]).sum() == 0     # low 99.99 > 99.98: no fill, no trade, no fee
    level = 100.0 * (1.0 - 1.0 * (2.0 * 1e-4))
    o, h, l, c = one_bar_world([(100, 101, level, 100.5), (101, 102, 100.5, 101.5), (101, 102, 100.5, 101.5)])
    assert e.maker_kernel(o, h, l, c, R, F, W, **base)["entry_filled"][0] == 0                       # a touch is a queue position, not a fill


def test_a_post_only_exit_that_does_not_fill_is_a_forced_taker_exit_at_the_close():
    # long 1 at bar 0 (fills), target 0 at bar 1: sell level = 101 x (1 + 2 bp); the bar's high stays under it, so the exit is forced at the close
    W = np.array([[[1.0]], [[0.0]], [[0.0]]])
    R = np.array([[0.01], [0.0], [0.0]])
    F = np.zeros((3, 1))
    o, h, l, c = one_bar_world([(100, 101, 99.0, 101), (101, 101.01, 100.0, 100.4), (100.4, 101, 100, 100.4)])
    k = e.maker_kernel(o, h, l, c, R, F, W, fill="bar_queue", fee_bp=1.5, half_spread_bp=2.0)
    assert k["exit_posted"][0] == 1 and k["exit_forced"][0] == 1 and k["exit_maker"][0] == 0
    exit_loss = -1.0 * (100.4 / 101.0 - 1.0) * -1.0                           # long closed at 100.4 instead of the 101 open: -q x delta with q = -1
    assert np.isclose(k["pnl"][1, 0], exit_loss - 1.0 * 4.5e-4) and np.isclose(k["fees"][1, 0], 4.5e-4)
    # the same exit when the bar trades through the sell level: a maker fill at the level, the half-spread better than the open
    o, h, l, c = one_bar_world([(100, 101, 99.0, 101), (101, 101.5, 100.0, 100.4), (100.4, 101, 100, 100.4)])
    k = e.maker_kernel(o, h, l, c, R, F, W, fill="bar_queue", fee_bp=1.5, half_spread_bp=2.0)
    assert k["exit_maker"][0] == 1 and k["exit_forced"][0] == 0 and np.isclose(k["fees"][1, 0], 1.5e-4)
    assert np.isclose(k["pnl"][1, 0], 1.0 * (101 * 1.0002 / 101 - 1) - 1.5e-4)


def test_unusable_bars_never_fill_and_never_make_nan():
    o, h, l, c, R, F, W = arrays(T=30)
    o[5:8] = np.nan
    k = e.maker_kernel(o, h, l, c, R, F, W[:, None, :], fill="bar_queue", fee_bp=1.5, half_spread_bp=1.0)
    assert np.isfinite(k["pnl"]).all() and np.isfinite(k["fees"]).all()
    with pytest.raises(e.ClosureError):
        e.maker_kernel(o, h, l, c, R, F, W[:, None, :], fill="nope", fee_bp=1.5)


def test_the_kernel_is_causal_pnl_through_bar_t_ignores_later_bars():
    o, h, l, c, R, F, W = arrays(T=80, seed=5)
    rng = np.random.default_rng(1)
    base = e.maker_kernel(o, h, l, c, R, F, W[:, None, :], fill="bar_queue", fee_bp=1.5, half_spread_bp=1.0)
    t = 50
    o2, h2, l2, c2, R2, F2, W2 = (a.copy() for a in (o, h, l, c, R, F, W))
    for a in (o2, h2, l2, c2):
        a[t + 1:] *= np.exp(rng.normal(0, 0.1, a[t + 1:].shape))
    R2[t + 1:] = rng.normal(0, 0.05, R2[t + 1:].shape)
    F2[t + 1:] = 0.01
    W2[t + 1:] = rng.choice([-1.0, 0.0, 1.0], W2[t + 1:].shape)
    alt = e.maker_kernel(o2, h2, l2, c2, R2, F2, W2[:, None, :], fill="bar_queue", fee_bp=1.5, half_spread_bp=1.0)
    for key in ("pnl", "fees", "turn"):
        assert np.array_equal(base[key][: t + 1], alt[key][: t + 1])
    assert not np.array_equal(base["pnl"][t + 1:], alt["pnl"][t + 1:])


def lab_panel(n_days=75, coins=("BTC", "ETH", "AAA", "BBB"), seed=2, start="2022-01-01"):
    idx = pd.date_range(start, periods=24 * n_days, freq="h", name="t")
    rng = np.random.default_rng(seed)
    out = {}
    for j, c in enumerate(coins):
        hour_drift = np.where(idx.hour == 21, 0.0006, 0.0) - np.where(idx.hour == 3, 0.0004, 0.0)
        r = rng.normal(0, 0.004 + 0.001 * j, len(idx)) + hour_drift
        close = 100 * np.exp(np.cumsum(r))
        op = np.r_[100.0, close[:-1]]
        hi, lo = np.maximum(op, close) * 1.001, np.minimum(op, close) * 0.999
        out[c] = pd.DataFrame({"open": op, "high": hi, "low": lo, "close": close, "volume": rng.uniform(900, 1100, len(idx))}, index=idx)
    return out


def test_the_taker_scenario_reproduces_hour_seasons_own_book_to_the_last_digit():
    from apex import hour_season as hs
    data = lab_panel()
    rates = {c: pd.Series(0.0001, index=pd.date_range("2022-01-01", periods=300, freq="8h")) for c in data}
    sched = hs.schedule([21], [3])
    for book in ("basket", "BTC"):
        inp = e.hour_season_inputs(data, book, rates)
        div = inp["present"].sum(axis=1).astype(float)
        W3 = (sched[inp["hours"]][:, None] * inp["present"])[:, None, :]
        k = e.maker_kernel(inp["O"], inp["H"], inp["L"], inp["C"], inp["R"], inp["F"], W3, **e.MK_SCENARIOS["taker"])
        mine = e._net_series(k, 0, inp["idx"], inp["days"], div)
        ref = hs.Prepared(data, book, rates).run(sched)[0]
        assert len(mine) == len(ref) and np.allclose(mine.to_numpy(), ref.to_numpy(), atol=1e-13, rtol=0)


def test_cost_sensitivity_is_ordered_and_the_queue_model_never_beats_its_fee_only_bound_by_construction_alone():
    from apex import hour_season as hs
    data = lab_panel(n_days=120)
    rates = {c: pd.Series(dtype=float) for c in data}
    inp = e.hour_season_inputs(data, "basket", rates)
    div = inp["present"].sum(axis=1).astype(float)
    sched = hs.schedule([21], [3])
    W3 = (sched[inp["hours"]][:, None] * inp["present"])[:, None, :]
    sc = e._evaluate_scenarios(inp, W3, div, e.MK_SCENARIOS)
    assert sc["gross"]["sharpe"] >= sc["maker_upper_bound"]["sharpe"] >= sc["taker"]["sharpe"]                       # fees only subtract
    assert sc["maker_queue_zero_fee"]["sharpe"] >= sc["maker_queue"]["sharpe"]                                       # same fills, a lower fee
    assert sc["taker"]["fee_drag_bp_per_day"] > sc["maker_upper_bound"]["fee_drag_bp_per_day"] > 0
    assert 0.0 < sc["maker_queue"]["entry_fill_rate"] <= 1.0 and 0.0 <= sc["maker_queue"]["forced_exit_share"] <= 1.0
    assert sc["taker"]["entry_fill_rate"] is None                              # "certain" fills carry no fill statistics
    wide = e._evaluate_scenarios(inp, W3, div, {"s0": {**e.MK_SCENARIOS["maker_queue"], "half_spread_bp": 0.0}, "s8": {**e.MK_SCENARIOS["maker_queue"], "half_spread_bp": 8.0}})
    assert wide["s8"]["entry_fill_rate"] <= wide["s0"]["entry_fill_rate"]      # a deeper passive level fills less often


def test_the_lead_lag_taker_scenario_reproduces_c243s_own_book_funding_included():
    from apex import lead_lag_maker_study as lms
    data = lab_panel(n_days=75, coins=("BTC", "AAA", "BBB", "CCC"), seed=7)
    rates = {c: pd.Series(np.linspace(0.00005, 0.0002, 300), index=pd.date_range("2022-01-01", periods=300, freq="8h")) for c in ("AAA", "BBB", "CCC")}
    P = lms.prepare(data, None, rates)
    Wt = lms.weights(P, k=1.0, hold=3)
    assert Wt.abs().to_numpy().sum() > 0
    idx, coins = Wt.index, list(Wt.columns)
    held = Wt.shift(1).fillna(0.0).to_numpy(dtype=float)[:, None, :]
    opn = P.opn[coins]
    R = (opn.shift(-1) / opn - 1).fillna(0.0).to_numpy(dtype=float)
    inp = {k: e._stack({c: data[c][col] for c in coins}, coins, idx) for k, col in (("O", "open"), ("H", "high"), ("L", "low"), ("C", "close"))}
    days = pd.date_range(P.first.floor("D"), P.opn.index.max().floor("D"), freq="D")
    F = e.funding_matrix(idx, coins, rates)
    assert F.sum() > 0
    k = e.maker_kernel(inp["O"], inp["H"], inp["L"], inp["C"], R, F, held, **e.MK_SCENARIOS["taker"])
    mine = e._net_series(k, 0, idx, days, None, "settlement")
    ref = lms.daily(P, Wt, e.MK_TAKER_BP)                                    # funding on: booked on the settlement stamp's own day
    assert np.allclose(mine.to_numpy(), ref.to_numpy(), atol=1e-13, rtol=0)
    wrong_day = e._net_series(k, 0, idx, days, None, "bar")
    assert not np.allclose(wrong_day.to_numpy(), ref.to_numpy(), atol=1e-13, rtol=0)      # the day convention matters at the 00:00 settlement
    noF = e.maker_kernel(inp["O"], inp["H"], inp["L"], inp["C"], R, np.zeros_like(F), held, **e.MK_SCENARIOS["taker"])
    assert np.allclose(e._net_series(noF, 0, idx, days, None, "bar").to_numpy(), lms.daily(P, Wt, e.MK_TAKER_BP, funding=False).to_numpy(), atol=1e-13, rtol=0)
    with pytest.raises(e.ClosureError):
        e._net_series(k, 0, idx, days, None, "weekly")


def test_funding_matrix_matches_lead_lags_settlement_convention():
    idx = pd.date_range("2024-01-01", periods=30, freq="h")
    rate = pd.Series([0.0001, -0.0002, 0.0003], index=pd.DatetimeIndex(["2024-01-01 00:00:00", "2024-01-01 08:00:00", "2024-01-02 05:00:00"]))
    F = e.funding_matrix(idx, ["A", "B"], {"A": rate})
    assert F[:, 1].sum() == 0 and F[:, 0].sum() == pytest.approx(-0.0002 + 0.0003)     # the 00:00 settlement belongs to the bar before the first one
    assert F[7, 0] == pytest.approx(-0.0002) and F[28, 0] == pytest.approx(0.0003)


@needs_lab
def test_real_data_hour_season_maker_rerun_reproduces_the_taker_book_and_orders_costs():
    root = e.locate("data/lab/build", ROOTS).parent.parent
    res = e.run_hour_season_maker(root, books=("BTC",), draws=0, max_coins=3, date_range=("2020-01-01", "2021-06-30"), spread_sensitivity=False)
    b = res["books"]["BTC"]
    if "periods" not in b or not b["periods"]:
        pytest.skip("hour_season picked no hour on this slice")
    for per in ("build", "test"):
        p = b["periods"][per]
        assert p["reproduces_hour_season"] is True
        sc = p["scenarios"]
        assert sc["gross"]["sharpe"] >= sc["maker_upper_bound"]["sharpe"] >= sc["taker"]["sharpe"]
    assert b["verdict"] in ("FAIL", "PASSES_DEVELOPMENT")


@needs_lab
def test_real_data_lead_lag_maker_rerun_reproduces_c243_and_never_reads_2026():
    root = e.locate("data/lab/build", ROOTS).parent.parent
    res = e.run_lead_lag_maker(root, max_coins=4, date_range=("2020-01-01", "2020-12-31"), spread_sensitivity=False)
    assert set(res["periods"]) == {"build", "test"}
    assert res["periods"]["test"]["reproduces_c243_taker"] is True and res["periods"]["build"]["reproduces_c243_taker"] is True
    sc = res["periods"]["test"]["scenarios"]
    assert sc["gross"]["sharpe"] >= sc["maker_upper_bound"]["sharpe"] >= sc["taker"]["sharpe"]


# ------------------------------------------------------------------------------------------------ item 9: VENUE re-triage
def test_retriage_reads_the_real_idea_triage_csv_and_routes_every_venue_family():
    path = ROOT / "docs" / "idea_triage.csv"
    rows = e.read_idea_triage(path)
    venue = [r for r in rows if r["class"] == "VENUE"]
    out = e.retriage_venue_families(rows)
    assert len(venue) == out["venue_families"] == 9 and out["venue_entries"] == 47 and out["venue_names"] == 25 and out["all_routed"] is True
    fam = {f["family"]: f for f in out["families"]}
    assert {k: fam[k]["desk"] for k in fam} == {"kimchi_arb_upbit": "H13", "product_yield_hedged": "R2", "delist_basis_binance": "H10", "stable_peg": "I2",
                                                "staked_discount": "I2", "token_migration": "H15", "binance_spot_basis": "H15", "okx_binance_gap": "H15",
                                                "cfd_triple_swap": "MT5 demo"}
    assert sum(f["entries"] for f in fam.values()) == 47 and fam["kimchi_arb_upbit"]["entries"] == 13 and fam["cfd_triple_swap"]["entries"] == 1
    assert out["by_class"]["UNBLOCKED"] == {"families": 3, "entries": 16} and out["by_class"]["UNBLOCKED_BY_OWNER_APPROVAL"] == {"families": 1, "entries": 1}
    assert (out["unblocked_families"], out["unblocked_entries"], out["measurement_only_families"], out["still_blocked_families"], out["closed_directional_families"]) == (4, 17, 3, 1, 1)
    assert sum(v["families"] for v in out["by_class"].values()) == 9 and sum(v["entries"] for v in out["by_class"].values()) == 47
    assert fam["cfd_triple_swap"]["unblock"] == "UNBLOCKED_BY_OWNER_APPROVAL" and "2026-11-28" in fam["cfd_triple_swap"]["approval"]
    assert fam["okx_binance_gap"]["unblock"] == "BLOCKED_EXTERNAL" and any("counsel" in b and "never routed around" in b for b in fam["okx_binance_gap"]["external_blockers"])
    assert any("Upbit" in b for b in out["external_blockers_open"]) and out["desks"] == ["H10", "H13", "H15", "I2", "MT5 demo", "R2"]


def test_retriage_fails_closed_on_a_family_it_has_no_route_for():
    rows = [{"family": "brand_new_family", "class": "VENUE", "n_duplicates": "3", "source_names": "a;b"},
            {"family": "stable_peg", "class": "VENUE", "n_duplicates": "x", "source_names": "c"}, {"family": "other", "class": "BUILD", "n_duplicates": "9", "source_names": ""}]
    out = e.retriage_venue_families(rows)
    assert out["venue_families"] == 2 and out["all_routed"] is False and out["unblocked_families"] == 1
    new = [f for f in out["families"] if f["family"] == "brand_new_family"][0]
    assert new["routed"] is False and new["unblock"] == "BLOCKED_EXTERNAL" and new["entries"] == 4 and new["desk"] is None
    assert [f for f in out["families"] if f["family"] == "stable_peg"][0]["entries"] == 1          # an unreadable duplicate count is 0, not a crash
    assert e.retriage_venue_families([])["all_routed"] is False


# ------------------------------------------------------------------------------------------------ item 10a: spot identity and rotation_calm
def meta(tokens=None, markets=None):
    tokens = tokens if tokens is not None else [{"name": "USDC", "index": 0, "tokenId": "0xaa", "isCanonical": True},
                                                {"name": "PURR", "index": 1, "tokenId": "0xbb", "isCanonical": True},
                                                {"name": "XMR1", "index": 7, "tokenId": "0xcc", "isCanonical": False}]
    markets = markets if markets is not None else [{"name": "PURR/USDC", "index": 0, "tokens": [1, 0]}, {"name": "@5", "index": 5, "tokens": [7, 0]}]
    return {"tokens": tokens, "universe": markets}


def test_identical_meta_is_ok_and_advisory_only_for_additions_and_non_canonical_tokens():
    out = e.verify_spot_market_identity(meta(), meta())
    assert out["ok"] is True and out["blocking"] == [] and out["advisory"] == ["NON_CANONICAL_TOKEN:XMR1"] and out["tokens_checked"] == 3 and out["markets_checked"] == 2
    grown = meta(markets=meta()["universe"] + [{"name": "@9", "index": 9, "tokens": [1, 7]}])
    out = e.verify_spot_market_identity(meta(), grown)
    assert out["ok"] is True and "MARKET_ADDED:@9@9" in out["advisory"]


@pytest.mark.parametrize("name,curr,tag", [
    ("token removed", lambda m: m["tokens"].pop(1), "TOKEN_REMOVED:PURR@1"),
    ("token renamed", lambda m: m["tokens"][1].update(name="PURR2"), "TOKEN_RENAMED:PURR->PURR2@1"),
    ("tokenId changed", lambda m: m["tokens"][1].update(tokenId="0xdd"), "TOKEN_ID_CHANGED:PURR"),
    ("lost canonical", lambda m: m["tokens"][1].update(isCanonical=False), "TOKEN_LOST_CANONICAL:PURR"),
    ("duplicate name", lambda m: m["tokens"].append({"name": "PURR", "index": 9, "tokenId": "0xee", "isCanonical": True}), "DUPLICATE_TOKEN_NAME:PURR"),
    ("market removed", lambda m: m["universe"].pop(1), "MARKET_REMOVED:@5@5"),
    ("market re-pointed", lambda m: m["universe"][1].update(tokens=[1, 0]), "MARKET_REPOINTED:@5@5"),
    ("market renumbered", lambda m: m["universe"][1].update(index=6), "MARKET_REMOVED:@5@5"),
])
def test_a_changed_instrument_is_blocked(name, curr, tag):
    c = meta()
    curr(c)
    out = e.verify_spot_market_identity(meta(), c)
    assert out["ok"] is False and tag in out["blocking"], (name, out)


def test_a_renumbered_pair_is_blocked_even_when_the_old_index_is_reused():
    prev = meta()
    swapped = meta(markets=[{"name": "PURR/USDC", "index": 0, "tokens": [1, 0]}, {"name": "@5", "index": 5, "tokens": [1, 7]}, {"name": "@6", "index": 6, "tokens": [7, 0]}])
    out = e.verify_spot_market_identity(prev, swapped)
    assert out["ok"] is False and "MARKET_REPOINTED:@5@5" in out["blocking"] and "MARKET_INDEX_MOVED:@5:5->6" in out["blocking"]


@pytest.mark.parametrize("bad", [None, {}, [], {"tokens": [], "universe": "x"}, {"tokens": [{"name": "A"}], "universe": []},
                                 {"tokens": [{"name": "A", "index": True}], "universe": []},
                                 {"tokens": [{"name": "A", "index": 1}, {"name": "B", "index": 1}], "universe": []},
                                 {"tokens": [], "universe": [{"name": "@1", "index": 1, "tokens": [1]}]},
                                 {"tokens": [], "universe": [{"name": "@1", "index": 1, "tokens": [1, True]}]}])
def test_malformed_meta_blocks_on_either_side_and_never_raises(bad):
    for pair in ((bad, meta()), (meta(), bad)):
        out = e.verify_spot_market_identity(*pair)
        assert out["ok"] is False and any(b.startswith("MALFORMED_") for b in out["blocking"])


def test_quote_checks_fail_closed():
    ok = e.verify_spot_market_identity(meta(), meta(), prev_px="100", curr_px="120")
    assert ok["ok"] is True
    assert "QUOTE_JUMP" in e.verify_spot_market_identity(meta(), meta(), prev_px="100", curr_px="0.14")["blocking"]       # the XMR1 -99.86 % depeg
    assert "QUOTE_JUMP" in e.verify_spot_market_identity(meta(), meta(), prev_px="100", curr_px="151")["blocking"]
    for prev, curr in (("100", "0"), ("-1", "5"), ("100", "nan"), ("100", None), (None, "100"), ("x", "5"), (True, "5"), ("100", float("inf"))):
        out = e.verify_spot_market_identity(meta(), meta(), prev_px=prev, curr_px=curr)
        assert out["ok"] is False and out["blocking"] and out["blocking"][0] in ("BAD_QUOTE", "QUOTE_INCOMPLETE")
    assert e.verify_spot_market_identity(meta(), meta(), prev_px="100", curr_px="140", max_quote_move="0.2")["blocking"] == ["QUOTE_JUMP"]


def test_rotation_calm_series_audit_flags_both_signs_and_unreadable_days():
    days = [f"2026-11-{d:02d}" for d in range(10, 20)]
    vals = [0.0005, -0.0004, 0.0003, -0.122502, 0.0, 0.0008, 0.597875, 0.0002, float("nan"), 0.0001]
    a = e.audit_rotation_series(days, vals)
    assert [x["day"] for x in a["adverse_jumps"]] == ["2026-11-13"] and a["adverse_jumps"][0]["net"] == Decimal("-0.122502")
    assert [x["day"] for x in a["positive_outliers"]] == ["2026-11-16"] and a["unreadable_days"] == ["2026-11-18"] and a["series_poisoned"] is True
    assert a["compounded_excluding_flagged"] < Decimal("0.01") < a["compounded_all_days"] and a["max_abs_day"] == Decimal("0.597875")
    assert a["adverse_jumps"][0]["x_median_abs_day"] > 100
    clean = e.audit_rotation_series(days[:3], [0.0005, -0.0004, 0.0003])
    assert clean["series_poisoned"] is False and clean["adverse_jumps"] == [] and clean["positive_outliers"] == []
    assert e.audit_rotation_series(days[:2], [-0.05, 0.05])["series_poisoned"] is True               # the limits are inclusive
    with pytest.raises(e.ClosureError):
        e.audit_rotation_series(days, vals[:3])


def test_forensic_audit_reads_the_stored_series_read_only_and_never_restates_it():
    cur = e.locate(e._ROTATION_FILES[0], ROOTS)
    if cur is None:
        pytest.skip("state/fund/hl_shadow/rotation_calm_daily.parquet is not on this machine")
    before = cur.read_bytes()
    out = e.forensic_audit_rotation_calm(ROOTS)
    assert cur.read_bytes() == before and out["series_found"] is True
    assert "2026-11-20" in [a["day"] for a in out["adverse_jumps"]] and out["known_cause_2026_11_20"]["token"] == "XMR1"
    assert out["series_poisoned"] is True and out["status"] == "SERIES_POISONED_RESTART_OPEN" and "2026-11-20" not in out["unexplained_flagged_days"]
    assert out.get("before_fix45_agrees_on_overlap", True) is True and "NOT restated" in out["restart_note"]


def test_forensic_audit_without_state_says_so(tmp_path):
    out = e.forensic_audit_rotation_calm([tmp_path])
    assert out["status"] == "DATA_UNAVAILABLE" and out["series_found"] is False and out["spot_identity_pin_present"] is False


# ------------------------------------------------------------------------------------------------ item 10b: S20
def test_s20_a_control_that_never_ran_is_nan_and_fails_both_bars():
    from apex import statarb_band as sb
    good = {"sharpe": 0.9, "late": 0.2, "double_cost": 0.1, "control_mean": -0.5, "glide_no_band_sharpe": 0.8, "recorded_87_sharpe": 0.75}
    assert sb.passes_dev(good) and sb.passes_hold(good) and sb.controls_read(good)
    for bad in (float("nan"), float("inf"), None, True, "-0.5"):
        m = {**good, "control_mean": bad}
        assert not sb.controls_read(m) and not sb.passes_dev(m) and not sb.passes_hold(m)
    assert not sb.passes_dev({k: v for k, v in good.items() if k != "control_mean"}) and not sb.passes_hold({k: v for k, v in good.items() if k != "control_mean"})
    assert sb.passes_dev({**good, "control_mean": 0.0}) and not sb.passes_dev({**good, "control_mean": 0.0001})     # a real zero is still a zero


def test_s20_the_same_controls_run_on_the_development_window_and_the_holdout_window():
    from apex import statarb_band as sb
    from tests.test_statarb_band import panel, s_of
    P, Q, F = panel(n=1200, coins=24)                       # synthetic prices that run through the holdout's dates: no real holdout is read
    s = s_of(P, Q)
    dev = sb.judge(s, P, Q, F, sb.DEV_START, sb.DEV_END, 3)
    hold = sb.judge(s, P, Q, F, sb.HOLD_START, sb.HOLD_END, 3)
    assert dev["controls_run"] == hold["controls_run"] == 3 and dev["control_seed"] == hold["control_seed"] == sb.CONTROL_SEED
    assert np.isfinite(dev["control_mean"]) and np.isfinite(hold["control_mean"]) and np.isfinite(dev["control_best"]) and np.isfinite(hold["control_best"])
    assert dev["trades"] != hold["trades"] and dev["trades_whole_sample"] == hold["trades_whole_sample"]      # the count is the window's, not the panel's
    sym = sb.audit_control_symmetry({"development": dev, "holdout": hold})
    assert sym["symmetric"] is True and sym["judged"] == ["development", "holdout"] and sym["controls_run"] == {"development": 3, "holdout": 3}
    none = sb.judge(s, P, Q, F, sb.DEV_START, sb.DEV_END, 0)
    assert none["controls_run"] == 0 and np.isnan(none["control_mean"]) and np.isnan(none["control_sd"]) and np.isnan(none["control_best"])
    assert not sb.passes_dev({**none, "sharpe": 9.0, "late": 9.0, "double_cost": 9.0, "glide_no_band_sharpe": 0.0, "recorded_87_sharpe": 0.0})
    assert sb.audit_control_symmetry({"development": dev, "holdout": none})["symmetric"] is False
    with pytest.raises(ValueError):
        sb.judge(s, P, Q, F, sb.DEV_START, sb.DEV_END, -1)


def test_s20_the_holdout_is_never_opened_without_a_control_and_the_marker_stays_unwritten(tmp_path, monkeypatch):
    from apex import statarb_band as sb
    from tests.test_statarb_band import panel, s_of
    P, Q, F = panel(n=1200, coins=24)
    opened = tmp_path / "opened.txt"

    def passing(s_, P_, Q_, F_, a, b, controls=sb.CONTROL_RUNS):
        return {"sharpe": 2.0, "late": 1.0, "double_cost": 1.0, "before_cost": 2.5, "control_mean": -1.0, "control_best": -0.5, "glide_no_band_sharpe": 0.0,
                "recorded_87_sharpe": 0.0, "traded_x_a_year": 10.0, "traded_glide_x_a_year": 20.0, "controls_run": controls, "control_seed": sb.CONTROL_SEED}
    monkeypatch.setattr(sb, "judge", passing)
    with pytest.raises(ValueError, match="controls must be >= 1"):
        sb.run(open_holdout=True, loader=lambda: (P, Q, F), scores_fn=s_of, controls=0, opened=opened)
    assert not opened.exists()                              # refused before the once-only marker was written
    out = sb.run(open_holdout=True, loader=lambda: (P, Q, F), scores_fn=s_of, controls=4, opened=opened)
    assert out["controls_run"] == {"development": 4, "holdout": 4} and out["controls_symmetry"]["symmetric"] is True and opened.read_text().split() == ["statarb_band"]


def test_s20_a_legacy_holdout_reading_with_no_controls_is_recognised_and_stays_failed():
    from apex import statarb_band as sb
    legacy = {"development": {"sharpe": 0.8228, "passes": True, "trades": 31446}, "holdout": {"sharpe": -2.3326, "control_mean": 0.0, "trades": 31446, "passes": False}}
    assert sb.legacy_controls_never_ran(legacy["holdout"]) and sb.legacy_controls_never_ran(legacy["development"])
    assert sb.legacy_controls_never_ran({"sharpe": 1.0, "controls_run": 0}) and not sb.legacy_controls_never_ran({"sharpe": 1.0, "controls_run": 20})
    assert not sb.legacy_controls_never_ran({"refused": "x"}) and not sb.legacy_controls_never_ran(None)
    assert sb.audit_control_symmetry(legacy)["symmetric"] is False
    from apex.hl_more import final_verdict
    assert final_verdict(True, legacy["holdout"]) == "FAILS HOLDOUT"


def test_s20_audit_reads_the_on_disk_report_without_touching_the_marker():
    out = e.audit_statarb_s20(ROOTS)
    assert out["fail_closed_without_controls"] and out["controls_read_with_controls"] and out["symmetric_report_accepted"] and out["asymmetric_report_rejected"]
    marker = e.locate("reports/statarb_band_holdouts_opened.txt", ROOTS)
    if marker is not None:
        stamp = (marker.stat().st_mtime_ns, marker.read_bytes())
        again = e.audit_statarb_s20(ROOTS)
        assert (marker.stat().st_mtime_ns, marker.read_bytes()) == stamp and again["holdout_marker_present"] is True
    if out["legacy_report_found"]:
        assert out["legacy_holdout_controls_never_ran"] is True and out["legacy_verdict_recomputed"] == "FAILS HOLDOUT"
        assert out["verdict"] == "S20_CLOSED_IN_CODE_LEGACY_HOLDOUT_UNREPLAYABLE" and "stays what it was recorded as" in out["note"]


# ------------------------------------------------------------------------------------------------ trial-count lockstep
def test_live_edge_validator_and_tuesday_certifier_follow_trials_py_without_importing_it(tmp_path, monkeypatch):
    from apex import live_edge_validator as lev
    from apex import tuesday_strategy_certifier as tsc
    assert lev.DEFAULT_REGISTRY_TRIALS == REGISTRY_TRIALS and tsc.REGISTRY_TRIALS_REF == REGISTRY_TRIALS
    for mod in (lev, tsc):
        fake = tmp_path / mod.__name__.split(".")[-1]
        fake.mkdir()
        monkeypatch.setattr(mod, "__file__", str(fake / "mod.py"))
        for text, want in (("REGISTRY_TRIALS = 321\n", 321), ("REGISTRY_TRIALS: int = 400\n", 400), ("X = 1\nREGISTRY_TRIALS = 9\n", 9)):
            (fake / "trials.py").write_text(text, encoding="utf-8")
            assert mod._registry_trials_from_source() == want
        for text in ("X = 1\n", "REGISTRY_TRIALS = True\n", "REGISTRY_TRIALS = 0\n", "REGISTRY_TRIALS = -5\n", "REGISTRY_TRIALS = 'x'\n", "REGISTRY_TRIALS = 3.5\n",
                     "REGISTRY_TRIALS = compute()\n"):
            (fake / "trials.py").write_text(text, encoding="utf-8")
            with pytest.raises((RuntimeError, ValueError)):
                mod._registry_trials_from_source()
        (fake / "trials.py").unlink()
        with pytest.raises(OSError):
            mod._registry_trials_from_source()


# ------------------------------------------------------------------------------------------------ the snapshot
@pytest.fixture(scope="module")
def snap():
    return e.build_snapshot(now_ms=1_796_000_000_000, run_real_data=False, fade_records=[])


def test_snapshot_is_complete_viewer_safe_exact_and_verifies(snap):
    assert e.verify_sweep_14c_snapshot(snap) is True
    assert snap["schema"] == "apex.sweep_14c_closure.v1" and snap["paper_shadow_only"] is True and snap["live_order_capable"] is False and snap["viewer_safe"] is True
    assert [i["id"] for i in snap["items"]] == list(e.ITEM_ORDER) == ["1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "roc_reset"] and snap["n_items"] == 11
    assert snap["registry_trials"] == REGISTRY_TRIALS and snap["rollup"]["promotions_claimed"] == 0
    assert snap["data"]["y2026_read"] is False and snap["data"]["holdouts_opened_by_this_run"] == 0 and snap["data"]["files_written"] == 0
    assert not e._has_float(snap)
    text = json.dumps(snap, sort_keys=True)
    json.loads(text)
    for private in ("C:\\", "C:/", "/Users/", "@gmail", "AppData", "\\\\"):
        assert private not in text, private
    names = {i["id"]: i for i in snap["items"]}
    assert names["2"]["status"] == "CLOSED_MEASURED_FAIL" and names["roc_reset"]["status"] == "CLOSED_MEASURED_FAIL"
    assert names["3"]["ramp"]["current_share"] == "0.25" and names["3"]["ramp"]["lane_b_parity"]["matches_owner_table"] is True
    assert names["9"]["retriage"]["venue_entries"] == 47 and names["10"]["statarb_band_s20"]["fail_closed_without_controls"] is True
    assert names["6"]["status"] == "DATA_UNAVAILABLE" and names["7"]["status"] == "DATA_UNAVAILABLE"        # nothing is claimed about a replay that did not run
    assert names["5"]["lane_b_guards_pr_365"] == {"never_tighten_atr_stop_floor": True, "bocpd_o2_o4_entry_guard": True}


def test_snapshot_is_deterministic_and_tamper_evident(snap):
    again = e.build_snapshot(now_ms=1_796_000_000_000, run_real_data=False, fade_records=[])
    assert again["snapshot_sha256"] == snap["snapshot_sha256"]
    assert e.build_snapshot(now_ms=1_796_000_000_001, run_real_data=False, fade_records=[])["snapshot_sha256"] != snap["snapshot_sha256"]
    import copy

    def broken(mutate):
        d = copy.deepcopy(snap)
        mutate(d)
        return e.verify_sweep_14c_snapshot(d)
    assert broken(lambda d: None) is True
    assert not broken(lambda d: d["items"][2]["ramp"].update(current_step=3))                      # an edited metric
    assert not broken(lambda d: d["items"][2]["ramp"].update(current_share="1.00"))
    assert not broken(lambda d: d.update(viewer_safe=False)) and not broken(lambda d: d.update(live_order_capable=True))
    assert not broken(lambda d: d.update(paper_shadow_only=False)) and not broken(lambda d: d.update(schema="apex.sweep_14c_closure.v2"))
    assert not broken(lambda d: d.update(snapshot_sha256="0" * 64)) and not broken(lambda d: d.pop("snapshot_sha256"))
    assert not broken(lambda d: d["items"].pop()) and not broken(lambda d: d["items"].reverse())
    assert not broken(lambda d: d["rollup"].update(promotions_claimed=1))
    assert not broken(lambda d: d["items"][0].update(pnl=0.5))                                      # a float anywhere, even with a re-hashed document
    d = copy.deepcopy(snap)
    d["items"][0]["extra"] = 0.5
    d["snapshot_sha256"] = e.sha256_of({k: v for k, v in d.items() if k != "snapshot_sha256"})       # re-hashed on purpose
    assert e.verify_sweep_14c_snapshot(d) is False
    d = copy.deepcopy(snap)
    d["items"][0]["extra"] = "0.5"
    d["snapshot_sha256"] = e.sha256_of({k: v for k, v in d.items() if k != "snapshot_sha256"})
    assert e.verify_sweep_14c_snapshot(d) is True                                                    # the same edit as an exact string, honestly re-hashed, is a new valid snapshot
    for junk in (None, [], "x", 5, {}, {"schema": e.SCHEMA}):
        assert e.verify_sweep_14c_snapshot(junk) is False


def test_snapshot_rejects_a_bad_clock():
    for bad in (-1, True, 1.5, "1", None):
        with pytest.raises(e.ClosureError):
            e.build_snapshot(now_ms=bad, run_real_data=False)


@needs_lab
def test_snapshot_with_the_real_data_replays_on_a_small_slice_is_honest_and_verifies():
    doc = e.build_snapshot(now_ms=1_796_000_000_000, run_real_data=True, draws=2, max_coins=4, date_range=("2020-01-01", "2020-12-31"), fade_records=[])
    assert e.verify_sweep_14c_snapshot(doc) and not e._has_float(doc)
    by = {i["id"]: i for i in doc["items"]}
    for k in ("6", "7"):
        assert by[k]["status"] in ("DEVELOPMENT_FAIL", "DEVELOPMENT_PASS_NOT_PROMOTABLE") and by[k]["development_only"] is True
        assert by[k]["y2026_read"] is False and by[k]["holdout_opened"] is False
    assert set(by["6"]["periods"]) == {"build", "test"} and all(v["available"] for v in by["6"]["periods"].values())
    proof = by["6"]["causality"]
    assert proof["available"] is True and proof["prefix_equal"] is True and proof["negative_control_detects_leak"] is True
    assert by["7"]["hour_season"] and by["7"]["lead_lag"]["test"]["reproduces_c243_taker"] is True
    assert doc["rollup"]["promotions_claimed"] == 0
