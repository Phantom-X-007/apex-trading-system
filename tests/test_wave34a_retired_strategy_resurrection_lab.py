"""Wave 34-A regression suite (pure Lane A): retired & archived strategy resurrection lab.

Covers the 23-module catalogue binding to the Wave 33-B registry, the real-data loaders (schemas, dev-window
clipping, honest origin tagging), the deterministic CI benchmark, exact Decimal cost accounting, fail-closed inputs,
the BOCPD / regime / execution kernels, verdict-bar consistency, the prefix_sha256 causality proof and its leaky
negative control, and the viewer-safe SHA-256-sealed snapshot. CI uses an explicit empty data directory, so it always
runs the deterministic benchmark (never a 1-minute real-data run).
"""
from __future__ import annotations

import ast
import copy
import io
import json
import math
import sys
from contextlib import redirect_stdout
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apex import retired_strategy_resurrection_lab as L  # noqa: E402
from apex import universal_strategy_infra_adapter as U  # noqa: E402
from apex.trials import REGISTRY_TRIALS  # noqa: E402

MODULE_FILE = ROOT / "apex" / "retired_strategy_resurrection_lab.py"
METRIC_KEYS = ("sharpe_full", "sharpe_is", "sharpe_oos", "sortino_oos", "ann_return_pct", "max_dd_pct", "calmar",
               "win_rate_pct", "profit_factor", "trade_count", "turnover_ann", "cost_drag_bps_yr")


@pytest.fixture(scope="module")
def empty_dir(tmp_path_factory) -> Path:
    return tmp_path_factory.mktemp("no_data")


@pytest.fixture(scope="module")
def market(empty_dir) -> L.MarketData:
    return L.load_market_data(empty_dir)


@pytest.fixture(scope="module")
def snapshot(market) -> dict:
    return L.build_retired_resurrection_snapshot(now_ms=L.SAMPLE_NOW_MS, market=market)


@pytest.fixture(scope="module")
def by_id(snapshot) -> dict:
    return {r["strategy_id"]: r for r in snapshot["results"]}


# --------------------------------------------------------------------------- constitution & purity


def test_constitutional_constants():
    assert L.PAPER_SHADOW_ONLY is True
    assert L.LIVE_ORDER_CAPABLE is False
    assert L.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert L.SCHEMA == "apex.retired_resurrection_lab.v1"


def test_module_imports_are_offline_and_pure():
    tree = ast.parse(MODULE_FILE.read_text(encoding="utf-8"))
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module)
    assert not any(m == "apex.live" or m.startswith("apex.live.") for m in mods)
    banned = {"socket", "requests", "urllib", "urllib.request", "http", "http.client", "subprocess", "aiohttp", "websocket"}
    assert not (mods & banned)
    src = MODULE_FILE.read_text(encoding="utf-8")
    for clock in ("time.time(", "datetime.now(", "datetime.utcnow(", "time.monotonic("):
        assert clock not in src


def test_catalogue_binds_to_registry_closed_set():
    ids = {s.strategy_id for s in L.ARCHIVED_SPECS}
    assert len(L.ARCHIVED_SPECS) == 23
    assert ids == set(U.CLOSED_STRATEGY_IDS)
    assert len(L.CORE_SPECS) == 19 and len(L.COMPANION_SPECS) == 4
    counts = {c: sum(1 for s in L.ARCHIVED_SPECS if s.cohort == c) for c in L.COHORTS}
    assert counts == {L.COHORT_HL_EDGE: 9, L.COHORT_THRONE: 7, L.COHORT_HL_MM: 3, L.COHORT_GOLD_GRID: 4}
    for s in L.COMPANION_SPECS:
        core = L.SPEC_BY_ID[s.linked_core]
        assert core.role == L.ROLE_CORE and core.cohort == s.cohort
        assert s.role in (L.ROLE_STUDY, L.ROLE_PAPER)
    assert {s.strategy_id for s in L.COMPANION_SPECS} == {
        "gold_sar.study", "strategies.stopgrid_study", "strategies.hl_mm.paper", "strategies.hl_mm.study"}


def test_trial_count_is_registry_plus_every_new_configuration():
    assert L.N_TRIALS_EFFECTIVE == REGISTRY_TRIALS + 19 * (len(L.CONFIG_FAMILY) - 1) + L.DISCARDED_PILOT_TRIALS
    assert L.CONFIG_IDS[0] == "legacy_baseline" and L.CONFIG_IDS[1] == "wave34_upgraded"
    assert L.CFG_LEGACY.is_legacy and not L.CFG_UPGRADED.is_legacy


# --------------------------------------------------------------------------- fail-closed inputs


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf"), True, None, "abc", object()])
def test_dec_fails_closed(bad):
    with pytest.raises(L.ResurrectionLabError):
        L._dec(bad)


def test_snapshot_rejects_bad_now_ms_and_data_dir(market):
    for bad in (True, 1.5, "1796000000000", -1, 10):
        with pytest.raises(L.ResurrectionLabError):
            L.build_retired_resurrection_snapshot(now_ms=bad, market=market)
    for bad in (123, True, ""):
        with pytest.raises(L.ResurrectionLabError):
            L.resolve_data_dir(bad)


def test_metrics_fail_closed_on_nan_and_short_series():
    dates = np.arange(np.datetime64("2024-01-01"), np.datetime64("2024-03-01"), dtype="datetime64[D]")
    n = dates.shape[0]
    good = L.EngineRun(dates, np.full(n, 0.001), np.zeros(n), Decimal(0), np.zeros(n), np.full(n, 0.001), 10, 365, "daily_net")
    assert L.compute_metrics(good)["n_days"] == n
    bad = copy.copy(good)
    bad.net = good.net.copy()
    bad.net[5] = np.nan
    with pytest.raises(L.ResurrectionLabError):
        L.compute_metrics(bad)
    short = L.EngineRun(dates[:5], np.zeros(5), np.zeros(5), Decimal(0), np.zeros(5), np.zeros(5), 0, 365, "daily_net")
    with pytest.raises(L.ResurrectionLabError):
        L.compute_metrics(short)


# --------------------------------------------------------------------------- exact Decimal accounting & costs


def test_cost_ledger_is_exact_decimal():
    led = L.CostLedger(2)
    for _ in range(3):
        led.charge(0, 0.1, Decimal("4.5"))
    led.charge(1, 0.25, Decimal("6.5"))
    assert led.by_day[0] == Decimal("0.000135")
    assert led.total == Decimal("0.000135") + Decimal("0.0001625")
    assert led.fills == 4
    with pytest.raises(L.ResurrectionLabError):
        led.charge(0, float("nan"), Decimal("1"))


def test_costs_are_never_zero_and_hip3_growth_is_real():
    for cfg in L.CONFIG_FAMILY:
        large, small, _ = L._book_costs(cfg, False, Decimal("1.5"))
        assert large > 0 and small > 0
        st_large, st_small, _ = L._book_costs(cfg, True, Decimal(0))
        assert st_large > 0 and st_small == st_large
        dc = L._dir_costs(cfg, L.THRONE_SIDE_BP, L.HL_CORE_TAKER_BP + L.SLIP_LARGE_BP, True)
        assert dc.maker_bp > 0 and dc.entry_taker_bp > 0 and dc.exit_taker_bp > 0
    assert L.XYZ_STANDARD_SIDE_BP == Decimal("10.0")
    assert L.XYZ_GROWTH_SIDE_BP == Decimal("3.0")
    assert L.HL_CORE_MAKER_BP + L.MAKER_AS_HAIRCUT_BP == Decimal("2.5")
    assert L.ALO_BOOK_SAVING_CAP_BP == Decimal("1.5")


def test_alo_book_saving_is_clamped_to_evidence():
    dates = np.arange(np.datetime64("2024-01-01"), np.datetime64("2024-02-10"), dtype="datetime64[D]")
    n = dates.shape[0]
    for sav, expect in ((np.full(50, 9.0), Decimal("1.5")), (np.full(50, -2.0), Decimal("0")), (np.full(50, 0.7), Decimal("0.7"))):
        run = L.EngineRun(dates, np.zeros(n), np.zeros(n), Decimal(0), np.zeros(n), sav, 50, 365, "per_window_saving_bp")
        applied, ev = L.alo_book_saving_bp(run)
        assert applied == expect
        assert ev["cap_bp"] == "1.5000"


# --------------------------------------------------------------------------- kernels


def test_bocpd_detects_a_variance_shift_and_is_causal():
    rng = np.random.default_rng(3)
    r = np.concatenate([rng.normal(0, 0.01, 1500), rng.normal(0, 0.05, 150), rng.normal(0, 0.01, 500)])
    mult, cp = L.bocpd_conformal_multiplier(r)
    assert cp[1500:1520].max() > 5 * cp[1400:1500].mean()
    assert mult.min() >= float(L.SIZE_MULT_FLOOR) - 1e-12 and mult.max() <= 1.0 + 1e-12
    r2 = r.copy()
    r2[1800:] = rng.normal(0, 0.3, r2[1800:].shape[0])
    m2, cp2 = L.bocpd_conformal_multiplier(r2)
    assert np.array_equal(mult[:1800], m2[:1800]) and np.array_equal(cp[:1800], cp2[:1800])


def test_regime_multiplier_levels():
    rng = np.random.default_rng(8)
    up = 100.0 * np.exp(np.cumsum(rng.normal(0.003, 0.01, 400)))
    crash = np.concatenate([up, up[-1] * np.exp(np.cumsum(rng.normal(-0.06, 0.10, 30)))])
    mult, below, stress = L.daily_regime_multiplier(crash)
    assert set(np.unique(mult)).issubset({1.0, 0.5, 0.25})
    assert float(np.mean(mult[250:400])) > 0.9  # calm uptrend: almost always full size
    assert mult[-1] == 0.25 and below[-1] and stress[-1]


def test_find_exit_stop_before_target_and_gap_fill():
    t = np.arange(4, dtype=np.int64) * 900_000
    o = np.array([100.0, 100.0, 95.0, 100.0])
    h = np.array([101.0, 103.0, 96.0, 101.0])
    lo = np.array([99.0, 98.0, 94.0, 99.0])
    c = np.array([100.0, 100.0, 95.0, 100.0])
    b = L.BarSeries("BTC", t, 900_000, o, h, lo, c, np.ones(4), None)
    atr = np.ones(4)
    # stop 98.5 and target 102.5 both inside bar 1 -> the stop wins (pessimistic ordering)
    x, px, kind = L._find_exit(b, atr, 1, 1.0, 100.0, 98.5, 102.5, 0.0, True, False, 0.0)
    assert (x, kind, px) == (1, "stop", 98.5)
    # a bar that gaps through the stop fills at its open, never at the stop price
    x, px, kind = L._find_exit(b, atr, 1, 1.0, 100.0, 97.0, 110.0, 0.0, True, False, 0.0)
    assert (x, kind, px) == (2, "stop", 95.0)


def test_alo_entry_needs_a_trade_through(market):
    b0 = market.throne_15m.series[0]
    b = L._rows_bars(b0, 400)
    ind = L.compute_indicators(b)
    mult, _, _ = L.daily_regime_multiplier(market.btc_daily.close)
    ov = L.bar_overlays(b, market.btc_daily.dates, mult)
    n = b.n
    d = np.zeros(n)
    d[200] = 1.0
    stop = np.full(n, b.close[200] * 0.9)
    tgt = np.full(n, b.close[200] * 1.1)
    hi = b.high.copy()
    lo = b.low.copy()
    lo[201] = b.close[200] * 1.0001  # next bar never trades through the resting bid
    hi[201] = max(hi[201], lo[201])
    nb = replace(b, low=lo, high=hi)
    cfg = replace(L.CFG_UPGRADED, toxicity=False, regime=False, bocpd=False)
    costs = L._dir_costs(cfg, L.THRONE_SIDE_BP, L.HL_CORE_TAKER_BP + L.SLIP_LARGE_BP, True)
    led = L.CostLedger(30)
    day = L._day_index(nb.t_ms, np.datetime64(int(nb.t_ms[0] // L.SECONDS_DAY_MS), "D"))
    st = L.simulate_directional(nb, ind, ov, (d, stop, tgt), cfg, False, costs, led, day, np.zeros(30))
    assert st.missed_alo == 1 and st.trades == 0 and led.total == 0


def test_pbo_rank_logit_sanity():
    rng = np.random.default_rng(5)
    noise = rng.normal(0, 0.01, (400, 6))
    dominant = noise.copy()
    dominant[:, 1] += 0.01
    assert L.pbo_cscv_rank_logit(dominant, 10)["pbo"] == 0.0
    res = L.pbo_cscv_rank_logit(noise, 10)
    assert 0.0 <= res["pbo"] <= 1.0 and res["n_combinations"] == 252


def test_verdict_bars_are_exact():
    after = {"sharpe_oos": "0.8000", "sharpe_full": "0.7000", "max_dd_pct": "10.0000", "trade_count": 100}
    deltas = {"sharpe_delta_oos": "0.3000"}
    assert L.decide_verdict(after, deltas, "0.900000", "0.2000", True)[0] == L.VERDICT_PASS
    assert L.decide_verdict(after, deltas, "0.100000", "0.2000", True)[0] == L.VERDICT_BORDERLINE
    assert L.decide_verdict(after, deltas, "0.900000", "0.2000", False)[0] == L.VERDICT_FAILED
    assert L.decide_verdict(after, {"sharpe_delta_oos": "0.2500"}, "0.9", "0.2", True)[0] == L.VERDICT_FAILED
    weak = dict(after, sharpe_oos="0.3400")
    assert L.decide_verdict(weak, deltas, "0.9", "0.2", True)[0] == L.VERDICT_FAILED
    bar = {"pass": False, "border": False}
    assert L.decide_verdict(after, deltas, "0.9", "0.2", True, bar)[0] == L.VERDICT_FAILED


# --------------------------------------------------------------------------- loaders on real schemas


@pytest.fixture(scope="module")
def fake_data_dir(tmp_path_factory) -> Path:
    import pandas as pd

    root = tmp_path_factory.mktemp("fake_real_data")
    (root / "universe").mkdir()
    (root / "binance_spot").mkdir()
    (root / "m1").mkdir()
    rng = np.random.default_rng(11)
    days = pd.date_range("2021-11-01", "2026-02-28", freq="D")
    for j in range(14):
        sym = ["BTCUSDT", "ETHUSDT"][j] if j < 2 else f"C{j:02d}USDT"
        px = 100.0 * np.exp(np.cumsum(rng.normal(0, 0.03, days.shape[0])))
        df = pd.DataFrame({"close": px, "qvol": rng.uniform(1e6, 1e9, days.shape[0]),
                           "funding": rng.normal(3e-4, 2e-4, days.shape[0])}, index=days)
        df.to_parquet(root / "universe" / f"{sym}.parquet")
        pd.DataFrame({"high": px * 1.01, "close": px * 0.999, "qvol": 1e6},
                     index=pd.DatetimeIndex(days, name="t")).to_parquet(root / "binance_spot" / f"{sym}.parquet")
    mins = pd.date_range("2025-12-20", "2026-01-05", freq="min", inclusive="left")
    for coin in ("BTC", "ETH", "SOL"):
        c = 50_000.0 * np.exp(np.cumsum(rng.normal(0, 5e-4, mins.shape[0])))
        qv = rng.uniform(1e5, 1e6, mins.shape[0])
        pd.DataFrame({"open": c, "high": c * 1.0005, "low": c * 0.9995, "close": c, "qvol": qv, "n": 10.0,
                      "tbq": qv * 0.5}, index=mins).astype("float32").to_parquet(root / "m1" / f"{coin}.parquet")
    return root


def test_loaders_clip_to_registered_dev_windows_and_tag_origin(fake_data_dir):
    m = L.load_market_data(fake_data_dir)
    cd = m.crypto_daily
    assert cd.origin == L.DATA_ORIGIN_REAL
    assert str(cd.dates[-1]) <= "2025-11-30" and str(cd.dates[0]) >= "2021-06-01"
    assert cd.spot is not None and cd.hl_funding is None
    assert m.throne_15m.origin == L.DATA_ORIGIN_REAL and m.exec_5m.origin == L.DATA_ORIGIN_REAL
    last = max(int(s.t_ms[-1]) for s in m.throne_15m.series)
    assert last < int(np.datetime64("2026-01-01T00:00", "ms").astype(np.int64))
    assert all(s.tbq is not None for s in m.throne_15m.series)
    # absent panels fall back to the benchmark, honestly tagged
    assert m.stocks.origin == L.DATA_ORIGIN_SYNTH and m.stocks.fallback_reason == "SOURCE_ABSENT"
    assert m.gold_5m.origin == L.DATA_ORIGIN_SYNTH
    assert L._overall_origin(L._coverage(m)) == L.DATA_ORIGIN_MIXED
    assert m.real_windows is True


def test_real_window_evaluation_never_leaves_the_dev_window(market):
    mkt = replace(market, real_windows=True)
    spec = L.SPEC_BY_ID["strategies.spot_perp_basis"]
    inp = L.prepare_crypto_book(mkt.crypto_daily, mkt.btc_daily, spec, True, False)
    assert str(inp.dates[inp.eval_start]) >= spec.dev_window[0]
    assert str(inp.dates[inp.eval_end - 1]) <= spec.dev_window[1]
    assert inp.close.shape[0] == inp.eval_end  # nothing after the window end is even sliced in


def test_benchmark_is_deterministic(empty_dir):
    a, b = L.load_market_data(empty_dir), L.load_market_data(empty_dir)
    assert np.array_equal(a.crypto_daily.close, b.crypto_daily.close, equal_nan=True)
    assert np.array_equal(a.exec_5m.series[0].tbq, b.exec_5m.series[0].tbq)
    assert a.real_windows is False


# --------------------------------------------------------------------------- causality proof


def test_every_core_engine_passes_its_causality_proof(snapshot):
    proofs = snapshot["causality_proof"]["engines"]
    assert len(proofs) == 19 and snapshot["causality_proof"]["all_ok"] is True
    for p in proofs:
        assert p["prefix_identical"] and p["negative_control_detected"] and p["suffix_changed"] and p["causal_proof_ok"]
        assert p["prefix_sha256_original"] == p["prefix_sha256_mutated"]
        assert p["negative_control_sha256_original"] != p["negative_control_sha256_mutated"]


def test_harness_catches_a_leaky_engine(market, monkeypatch):
    spec = L.SPEC_BY_ID["strategies.funding_dispersion_carry"]
    honest = L.BOOK_BUILDERS[spec.strategy_id]

    def leaky(inp, structural):
        w, band = honest(inp, structural)
        future = np.vstack([inp.ret[1:], inp.ret[-1:]])
        peek = np.where(np.isfinite(future), np.sign(future) * 0.01, 0.0)
        return w + peek, band

    patched = dict(L.BOOK_BUILDERS)
    patched[spec.strategy_id] = leaky
    monkeypatch.setattr(L, "BOOK_BUILDERS", patched)
    proof = L.prove_engine_causality(spec, market)
    assert proof["prefix_identical"] is False
    assert proof["causal_proof_ok"] is False


def test_causality_proof_is_deterministic(market):
    spec = L.SPEC_BY_ID["throne.strategies.momentum_strategy"]
    a, b = L.prove_engine_causality(spec, market), L.prove_engine_causality(spec, market)
    assert a == b and a["causal_proof_ok"]


# --------------------------------------------------------------------------- snapshot contract


def test_snapshot_summary_and_counts(snapshot):
    s = snapshot["summary"]
    assert s["total_archived_catalogued"] == 23
    assert s["core_engines_evaluated"] == 19 and s["companion_harnesses"] == 4
    assert s["resurrected_pass_count"] + s["promising_borderline_count"] + s["still_failed_confirmed_count"] == 19
    assert s["data_origin"] == L.DATA_ORIGIN_SYNTH
    assert s["n_trials_effective"] == L.N_TRIALS_EFFECTIVE
    assert s["holdouts_respected"] is True
    assert {c["panel"] for c in s["dataset_coverage"]} == {"crypto_daily", "us_stocks_daily", "throne_15m", "exec_5m", "gold_5m", "btc_daily"}
    cohorts = snapshot["cohorts"]
    assert set(cohorts) == set(L.COHORTS)
    assert sum(c["module_count"] for c in cohorts.values()) == 23
    assert sum(c["core_engines"] for c in cohorts.values()) == 19
    assert snapshot["paper_shadow_only"] is True and snapshot["live_order_capable"] is False


def test_every_result_row_is_complete_and_consistent(snapshot, by_id):
    assert [r["strategy_id"] for r in snapshot["results"]] == [s.strategy_id for s in L.ARCHIVED_SPECS]
    for spec in L.CORE_SPECS:
        r = by_id[spec.strategy_id]
        for side in ("before", "after"):
            assert set(METRIC_KEYS) <= set(r[side])
        assert set(r["deltas"]) == {"sharpe_delta_full", "sharpe_delta_oos", "dd_reduction_pct", "cost_savings_bps_yr"}
        assert r["dsr"]["n_trials_effective"] == L.N_TRIALS_EFFECTIVE and r["dsr"]["n_trials_before"] == REGISTRY_TRIALS
        assert r["pbo"]["n_configs"] == len(L.CONFIG_FAMILY)
        flags = {u["flag"] for u in r["upgrades_applied"]} | {u["flag"] for u in r["upgrades_not_applicable"]}
        assert flags == set(L.UPGRADE_FLAGS)
        assert not ({u["flag"] for u in r["upgrades_applied"]} & {u["flag"] for u in r["upgrades_not_applicable"]})
        exec_bar = L._exec_bar_from_row(r) if spec.engine_kind == L.KIND_EXEC else None
        verdict, _, _ = L.decide_verdict(r["after"], r["deltas"], r["dsr"]["after"]["dsr"], r["pbo"]["pbo"],
                                         r["causal_proof_ok"], exec_bar)
        assert verdict == r["verdict"]
        assert r["data_scope"]["holdout_respected"] is True
        assert r["plain_english_diagnosis"] and r["original_failure_reason"]
        assert r["evaluation_role"] == L.ROLE_CORE
    for spec in L.COMPANION_SPECS:
        r = by_id[spec.strategy_id]
        assert r["verdict"] == L.VERDICT_COMPANION
        assert r["linked_core_verdict"] == by_id[spec.linked_core]["verdict"]
        assert r["before"] is None and r["after"] is None


def test_execution_overlays_are_anchored_to_real_tape(by_id):
    for sid, anchor in L.REAL_TAPE_ANCHOR_BP.items():
        r = by_id[sid]
        assert r["diagnostics"]["before"]["mean_saving_bp_anchored"] == L._qs(anchor)
        assert "real_tape_bias_removed_bp" in r["diagnostics"]["after"]


def test_portfolio_ab_only_contains_resurrected_or_borderline(snapshot, by_id):
    ab = snapshot["resurrected_portfolio_ab"]
    ok = {L.VERDICT_PASS, L.VERDICT_BORDERLINE}
    assert ab["eligible_count"] == len(ab["members"])
    assert all(by_id[m]["verdict"] in ok for m in ab["members"])
    assert ab["eligible_count"] == sum(1 for r in snapshot["results"] if r["verdict"] in ok)


def test_snapshot_is_viewer_safe_and_sealed(snapshot):
    assert L.find_viewer_safety_violations(snapshot) == []
    assert L.verify_resurrection_snapshot(snapshot) is True
    json.dumps(snapshot, allow_nan=False)
    tampered = copy.deepcopy(snapshot)
    tampered["summary"]["resurrected_pass_count"] += 1
    assert L.verify_resurrection_snapshot(tampered) is False
    floaty = copy.deepcopy(snapshot)
    floaty["summary"]["avg_sharpe_delta_oos"] = 1.5
    assert L.verify_resurrection_snapshot(floaty) is False
    pathy = copy.deepcopy(snapshot)
    pathy["summary"]["data_origin"] = "C:/Users/someone/data"
    assert L.find_viewer_safety_violations(pathy)


def test_cli_prints_summary(snapshot, monkeypatch):
    monkeypatch.setattr(L, "build_retired_resurrection_snapshot", lambda *a, **k: snapshot)
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert L.main(["--data-dir", "unused"]) == 0
    out = buf.getvalue()
    assert "RESURRECTED_PASS" in out and snapshot["snapshot_sha256"] in out
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert L.main(["--json"]) == 0
    assert json.loads(buf.getvalue())["schema"] == L.SCHEMA


def test_robustness_checks_are_reported_for_every_core(by_id):
    keys = {"double_cost_sharpe_full", "double_cost_sharpe_oos", "best_quarter", "best_quarter_share_pct",
            "sharpe_oos_ex_best_quarter", "one_day_late_sharpe_full", "one_day_late_sharpe_oos"}
    for spec in L.CORE_SPECS:
        rb = by_id[spec.strategy_id]["robustness"]
        assert keys <= set(rb)
        late = rb["one_day_late_sharpe_full"]
        assert late.startswith("not_applicable") is (spec.engine_kind != L.KIND_BOOK)


def test_concentration_check_flags_a_one_quarter_strategy():
    dates = np.arange(np.datetime64("2022-01-01"), np.datetime64("2024-12-31"), dtype="datetime64[D]")
    n = dates.shape[0]
    rng = np.random.default_rng(2)
    net = rng.normal(-0.0002, 0.005, n)
    q = (dates >= np.datetime64("2024-10-01"))
    net[q] += 0.004
    run = L.EngineRun(dates, net, np.full(n, 1e-5), Decimal("0.01"), np.zeros(n), net.copy(), 100, 365, "daily_net")
    rb = L.robustness_checks(run, None)
    assert rb["best_quarter"] == "2024-Q4"
    assert Decimal(rb["sharpe_oos_ex_best_quarter"]) < Decimal(L.compute_metrics(run)["sharpe_oos"])
    assert Decimal(rb["double_cost_sharpe_full"]) < Decimal(L.compute_metrics(run)["sharpe_full"])


def test_dsr_required_sharpe_reflects_trial_count():
    need = float(L.dsr_required_sharpe(1000, "2.7311", 365))
    assert 3.0 < need < 3.6
    assert math.isfinite(need)
