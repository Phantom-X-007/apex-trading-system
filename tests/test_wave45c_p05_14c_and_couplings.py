"""Wave 45-C: the P05 unified event book, the full C01-C15 couplings lab, and the four additive 14C entrypoints.

Everything runs on deterministic synthetic fixtures (no network, no real lake): the real-lake run is a CLI the wave reports, not a test dependency.
"""
from __future__ import annotations

import ast
import copy
import dataclasses
import json
import socket
from decimal import Decimal
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import absorb_gate as ag
from apex.hl_absorb import absorb_on
from apex import holiday_fade as hf
from apex import hl_xyz as x
from apex import lead_lag as ll
from apex import lockup_short as ls
from apex import master_couplings_engine as eng
from apex import master_couplings_real_data_lab as mc
from apex import p05_unified_event_book as p05
from apex.coupled_alpha_discovery_lab import CoupledLabInputError

NOW_MS = 1_796_000_000_000
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("network is forbidden in Wave 45-C")

    monkeypatch.setattr(socket.socket, "connect", refuse)


# =========================================================================================== P05
@pytest.fixture(scope="module")
def p05_snap():
    return p05.build_p05_unified_event_book_snapshot(offline_only=True, now_ms=NOW_MS, draws=12)


def test_p05_snapshot_is_sealed_paper_only_and_has_no_raw_floats(p05_snap):
    s = p05_snap
    assert s["schema"] == p05.SCHEMA == "apex.p05_unified_event_book.v1"
    assert s["paper_shadow_only"] is True and s["live_order_capable"] is False and s["promotion_claim"] == "NONE"
    assert s["data_origin"] == p05.ORIGIN_SYNTHETIC and s["evidence_grade"] == "SYNTHETIC_PLUMBING_ONLY"
    assert p05.verify_p05_snapshot(s) is True
    assert not p05._contains_raw_float(s)
    assert set(s["sleeves"]) == set(p05.SLEEVES) and s["sleeves_evaluated"] == 3
    tampered = copy.deepcopy(s)
    tampered["sleeves"][p05.SLEEVE_A]["events"] = 1
    assert p05.verify_p05_snapshot(tampered) is False
    for key, val in (("promotion_claim", "PROMOTE"), ("live_order_capable", True), ("paper_shadow_only", False)):
        bad = {**s, key: val}
        assert p05.verify_p05_snapshot(bad) is False


def test_p05_noise_lake_clears_nothing_and_the_leaky_control_looks_absurd(p05_snap):
    assert p05_snap["sleeves_cleared"] == []                         # pure noise by construction: any pass would be a bug
    a = p05_snap["sleeves"][p05.SLEEVE_A]
    assert Decimal(a["leaky_control_sharpe"]) > Decimal("3") > Decimal(a["ann_sharpe"])
    assert a["g2_confirmation"]["status"] == p05.STATUS_NO_HISTORY and a["g2_confirmation"]["confirmed_events"] == 0
    assert p05_snap["locked_or_forward_only"]["listing_decay_short"] == p05.STATUS_LOCKED_246


def test_p05_snapshot_is_deterministic():
    a = p05.build_p05_unified_event_book_snapshot(offline_only=True, now_ms=NOW_MS, draws=4)
    b = p05.build_p05_unified_event_book_snapshot(offline_only=True, now_ms=NOW_MS, draws=4)
    assert a["snapshot_sha256"] == b["snapshot_sha256"] and a["result_sha256"] == b["result_sha256"]


def test_p05_prefix_proof_passes_and_the_hindsight_variant_is_caught(p05_snap):
    c = p05_snap["causality"]
    assert c["proof_passed"] == "true" or c["proof_passed"] is True
    assert c["prefix_equal"] in (True, "true") and c["negative_control_caught"] in (True, "true")
    lake = p05.synthetic_lake()
    proof = p05.prove_causality(lake)
    assert proof["proof_passed"] and not proof["vacuous"] and proof["prefix_activity"] > 20
    assert all(v > 0 for v in proof["decisions_per_sleeve"].values())


def test_p05_decisions_are_strictly_after_the_public_notice():
    lake = p05.synthetic_lake()
    evs = p05.build_events(lake)
    noticed = [e for e in evs if e.notice_ts is not None]
    assert noticed and all(e.decision_ts > e.notice_ts for e in noticed)
    for e in noticed:
        if e.kind == "H":
            assert e.entry_ts == e.notice_ts.floor("h") + pd.Timedelta(hours=1)        # first FULL hour after the notice
        else:
            assert e.entry_ts == e.notice_ts.floor("D") and e.decision_ts == e.entry_ts + pd.Timedelta(days=1)
    assert all(e.exit_ts < p05.HOLDOUT_TS for e in evs)


def test_p05_unlock_events_need_one_percent_of_float_and_are_declustered():
    days = pd.date_range("2021-10-01", "2024-12-31", freq="D")
    lake = p05._empty_lake(p05.ORIGIN_SYNTHETIC)
    rng = np.random.default_rng(1)
    lake.px["AAAUSDT"] = pd.DataFrame({"close": 10 * np.exp(np.cumsum(rng.normal(0, 0.02, len(days)))), "qvol": 9e6}, index=days)
    u = np.full(len(days), 1000.0)
    for day, step in (("2023-03-10", 0.5), ("2023-03-11", 20.0), ("2023-03-12", 20.0), ("2023-09-01", 12.0), ("2023-10-01", 15.0)):
        u[days.get_loc(pd.Timestamp(day)):] += step
    lake.unlocked["AAA"] = pd.Series(u, index=days)
    got = [(str(e.exit_ts.date()), round(e.magnitude, 4)) for e in p05.unlock_events(lake)]
    # 0.5/1000 is below 1 %; the 03-12 step is inside the 30-day cooldown of 03-11; 09-01 (12/1040) and 10-01 (15/1052) are major
    assert [g[0] for g in got] == ["2023-03-12", "2023-09-02", "2023-10-02"]
    assert all(e.side == -1 and e.decision_ts == e.entry_ts + pd.Timedelta(days=1) for e in p05.unlock_events(lake))


def test_p05_costs_funding_and_borrow_are_signed_correctly():
    days = pd.date_range("2022-01-01", "2024-12-31", freq="D")
    lake = p05._empty_lake(p05.ORIGIN_SYNTHETIC)
    lake.px["AAAUSDT"] = pd.DataFrame({"close": 100.0, "qvol": 9e6}, index=days)                 # flat price: only costs remain
    lake.funding["AAA"] = pd.Series(0.001, index=days)                                          # 10 bp a day, longs pay, shorts receive
    ev = p05.Ev(p05.SLEEVE_B, "AAA", "AAAUSDT", "D", None, pd.Timestamp("2023-01-02"), pd.Timestamp("2023-01-01"), pd.Timestamp("2023-01-15"), -1)
    r = p05.event_return(lake, ev)
    assert r["gross"] == pytest.approx(0.0) and r["funding"] == pytest.approx(14 * 0.001)
    assert r["borrow"] == pytest.approx(-14 * 2.0e-4) and r["cost"] == pytest.approx(-2 * 6.5e-4)
    assert p05.event_return(lake, ev, cost_mult=2.0)["cost"] == pytest.approx(-4 * 6.5e-4)
    long_ev = dataclasses.replace(ev, side=1)
    rl = p05.event_return(lake, long_ev)
    assert rl["funding"] == pytest.approx(-14 * 0.001) and rl["borrow"] == 0.0                   # a long pays funding and no borrow
    lake.funding["AAA"].loc["2023-01-05":"2023-01-08"] = np.nan                                  # unobserved days earn nothing, never the baseline
    assert p05.event_return(lake, ev)["funding"] == pytest.approx(10 * 0.001)


def test_p05_forward_decision_hook_is_causal_and_fails_closed():
    base = dict(sleeve=p05.SLEEVE_A, symbol="AAA", notice_ts_ms=None, decision_ts_ms=100_000_000, magnitude_pct="2.5")
    ok = p05.forward_event_decision(**base, g2_inflow_usd="750000", g2_observed_ts_ms=99_990_000)
    assert ok["action"] == "PAPER_SHORT" and ok["g2_confirmed"] is True and ok["paper_only"] is True
    assert p05.forward_event_decision(**base, g2_inflow_usd="100", g2_observed_ts_ms=99_990_000)["g2_confirmed"] is False
    stale = p05.forward_event_decision(**base, g2_inflow_usd="750000", g2_observed_ts_ms=100_000_000 - p05.G2_MAX_AGE_MS - 1)
    assert stale["g2_confirmed"] is None and "G2_OBSERVATION_STALE" in stale["reason_codes"]
    assert p05.forward_event_decision(**{**base, "magnitude_pct": "0.4"})["action"] == "NO_TRADE"
    with pytest.raises(p05.P05InputError):
        p05.forward_event_decision(**base, g2_inflow_usd="750000", g2_observed_ts_ms=100_000_000)         # not strictly after the observation
    with pytest.raises(p05.P05InputError):
        p05.forward_event_decision(**base, g2_inflow_usd=750000.0, g2_observed_ts_ms=99_990_000)          # raw float refused
    with pytest.raises(p05.P05InputError):
        p05.forward_event_decision(sleeve=p05.SLEEVE_B, symbol="XYZ", notice_ts_ms=2_000_000, decision_ts_ms=2_000_000)   # decision == notice
    with pytest.raises(p05.P05InputError):
        p05.forward_event_decision(sleeve=p05.SLEEVE_B, symbol="XYZ", notice_ts_ms=None, decision_ts_ms=2_000_000)        # a notice event needs its time
    long = p05.forward_event_decision(sleeve=p05.SLEEVE_C, symbol="XYZ", notice_ts_ms=1_000_000, decision_ts_ms=2_000_000)
    assert long["action"] == "PAPER_LONG" and "DIRECTION_FIXED_BY_CLUSTER_246_LONG_ONLY" in long["reason_codes"]


def _write_lake(base: Path, lake: p05.Lake, poison: bool) -> None:
    """The synthetic lake in the on-disk layout the real loader reads, plus post-holdout rows (random when ``poison``) that must never be read."""
    rng = np.random.default_rng(99 if poison else 98)
    post_days = pd.date_range("2025-01-01", "2025-03-31", freq="D")

    def add_post(df: pd.DataFrame, cols) -> pd.DataFrame:
        extra = pd.DataFrame({c: (rng.uniform(1.0, 9.0, len(post_days)) * 1e3 if poison else df[c].iloc[-1]) for c in cols}, index=post_days)
        return pd.concat([df[list(cols)], extra])

    (base / "universe_ohlcv").mkdir(parents=True)
    for sym, df in lake.px.items():
        add_post(df, ("close", "qvol")).to_parquet(base / "universe_ohlcv" / f"{sym}.parquet")
    (base / "unlocks").mkdir()
    for coin, s in lake.unlocked.items():
        extra = pd.Series(rng.uniform(1e9, 2e9, len(post_days)) if poison else s.iloc[-1], index=post_days)
        pd.concat([s, extra]).rename("unlocked").to_frame().to_parquet(base / "unlocks" / f"{coin}.parquet")
    (base / "notices").mkdir()
    d = lake.delists.copy()
    d["kind"] = "delist"
    post_rows = pd.DataFrame({"released": pd.to_datetime(["2025-01-15 10:00", "2025-02-15 10:00"]), "coin": ["C01USDT", "C02USDT"], "kind": "delist"})
    pd.concat([d, post_rows]).to_parquet(base / "notices" / "notices.parquet")
    post_l = pd.DataFrame({"released": pd.to_datetime(["2025-01-20 10:00"]), "arm": "spot", "coin": "L00"})
    pd.concat([lake.listings, post_l]).to_parquet(base / "notices" / "listings.parquet")
    (base / "binance_spot").mkdir()
    for coin, df in lake.spot_px.items():
        add_post(df, ("close", "qvol")).to_parquet(base / "binance_spot" / f"{coin}USDT.parquet")
    (base / "hourly" / "hours").mkdir(parents=True)
    h_idx = pd.date_range(lake.btc_hourly.index[0], "2025-02-28 23:00", freq="h")
    n_post = len(h_idx) - len(lake.btc_hourly)
    btc = pd.Series(np.r_[lake.btc_hourly.to_numpy(), rng.uniform(1.0, 9.0, n_post) if poison else np.full(n_post, lake.btc_hourly.iloc[-1])], index=h_idx)
    btc.rename("close").to_frame().to_parquet(base / "hourly" / "hours" / "BTCUSDT.parquet")
    for (kind, sym), frame in lake.hourly.items():
        h2 = pd.date_range("2022-01-01", "2025-02-28 23:00", freq="h")
        ext = frame.reindex(h2)
        late = ext.index >= "2025-01-01"
        ext.loc[late, ["open", "close"]] = rng.uniform(1.0, 9.0, (int(late.sum()), 2)) if poison else frame.iloc[-1].to_numpy()
        for per, part in ext.groupby(ext.index.to_period("M")):
            folder = base / "listing_long" / "h1" / kind / sym
            folder.mkdir(parents=True, exist_ok=True)
            part.to_parquet(folder / f"{per}.parquet")


def test_p05_real_loader_never_reads_the_holdout_and_poisoning_it_changes_nothing(tmp_path):
    lake = p05.synthetic_lake()
    clean, poisoned = tmp_path / "clean", tmp_path / "poisoned"
    _write_lake(clean, lake, poison=False)
    _write_lake(poisoned, lake, poison=True)
    a = p05.build_p05_unified_event_book_snapshot(clean, now_ms=NOW_MS, draws=4)
    b = p05.build_p05_unified_event_book_snapshot(poisoned, now_ms=NOW_MS, draws=4)
    assert a["data_origin"] == p05.ORIGIN_REAL and p05.verify_p05_snapshot(a) and p05.verify_p05_snapshot(b)
    assert a["result_sha256"] == b["result_sha256"]                                  # post-holdout poison cannot move one bit of the evidence
    assert a["events_total"] > 100
    syn = p05.build_p05_unified_event_book_snapshot(offline_only=True, now_ms=NOW_MS, draws=4)
    assert a["events_total"] == syn["events_total"]                                  # the loader and the in-memory lake agree on every event
    loaded = p05.load_real_lake(clean)
    assert max(df.index.max() for df in loaded.px.values()) <= p05.DEV_END
    assert loaded.delists["released"].max() < p05.HOLDOUT_TS and loaded.listings["released"].max() < p05.HOLDOUT_TS
    assert loaded.load_report["rows_discarded_after_cutoff"] > 0
    assert all(h.index.max() <= p05.DEV_END for h in loaded.hourly.values())


def test_p05_refuses_sealed_paths_and_a_missing_directory_means_offline(tmp_path):
    with pytest.raises(CoupledLabInputError):
        p05.build_p05_unified_event_book_snapshot(tmp_path / "mainnet" / "data", now_ms=NOW_MS)
    with pytest.raises(CoupledLabInputError):
        p05._read_table_pre_holdout(tmp_path, ("m1_oos", "x.parquet"), "released", p05._LoadCounter())
    s = p05.build_p05_unified_event_book_snapshot(tmp_path / "does_not_exist", now_ms=NOW_MS, draws=2)
    assert s["data_origin"] == p05.ORIGIN_SYNTHETIC                                  # an explicit missing directory never falls back to the real lake


def test_p05_cli_prints_the_sleeve_table(capsys):
    assert p05.main(["--offline-only", "--now-ms", str(NOW_MS)]) == 0
    out = capsys.readouterr().out
    assert p05.SCHEMA in out and p05.SLEEVE_C in out
    assert p05.main(["--offline-only", "--json", "--now-ms", str(NOW_MS)]) == 0
    assert json.loads(capsys.readouterr().out)["schema"] == p05.SCHEMA


# =========================================================================================== couplings lab
@pytest.fixture(scope="module")
def mc_snap():
    return mc.build_master_couplings_snapshot(offline_only=True, now_ms=NOW_MS, draws=6)


def test_all_fifteen_couplings_are_registered_with_one_honest_class_each(mc_snap):
    assert tuple(s.cid for s in mc.SPECS) == eng.ALL_COUPLING_IDS and len(mc.SPECS) == 15
    assert set(mc_snap["couplings"]) == set(eng.ALL_COUPLING_IDS) and mc_snap["couplings_registered"] == 15
    counts = mc_snap["classification_counts"]
    assert counts[mc.CLS_REAL] == 2 and counts[mc.CLS_COUNT] == 1 and counts[mc.CLS_PARTIAL] == 1 and counts[mc.CLS_PREREQ] == 11
    for cid, row in mc_snap["couplings"].items():
        if row["classification"] == mc.CLS_PREREQ:
            assert row["real_data"] is None and row["data"]["blocker"] and row["verdict"] == "AWAITING_RECORDER_OR_INFRA"
            assert row["data"]["history_before_holdout"] is False
        assert row["rule_fixture"]["rule_discriminates"] is True, cid                # every engine rule fires on one input and not on its twin


def test_no_prereq_coupling_ever_carries_a_sharpe(mc_snap):
    blob = json.dumps({k: v for k, v in mc_snap["couplings"].items() if v["classification"] == mc.CLS_PREREQ})
    assert "sharpe" not in blob.lower()
    c06 = mc_snap["couplings"][eng.ALL_COUPLING_IDS[5]]["real_data"]
    assert c06["sharpe"] is None and c06["status"] == "INSUFFICIENT_EVENTS_NO_SHARPE"
    c12 = mc_snap["couplings"][eng.ALL_COUPLING_IDS[11]]["real_data"]
    assert c12["coupled_test_run"] is False and c12["pass_bar_cleared"] is False


def test_lab_snapshot_is_sealed_paper_only_and_deterministic(mc_snap):
    s = mc_snap
    assert s["schema"] == mc.SCHEMA == "apex.master_couplings_real_data_lab.v1"
    assert s["paper_shadow_only"] is True and s["live_order_capable"] is False and s["promotion_claim"] == "NONE"
    assert mc.verify_master_couplings_snapshot(s) and not mc._contains_raw_float(s)
    again = mc.build_master_couplings_snapshot(offline_only=True, now_ms=NOW_MS, draws=6)
    assert again["snapshot_sha256"] == s["snapshot_sha256"] and again["result_sha256"] == s["result_sha256"]
    bad = copy.deepcopy(s)
    bad["couplings"]["C02_ROC_RESET_X_CARRY"]["verdict"] = "PASS_BAR_CANDIDATE_FOR_ONE_HOLDOUT_LOOK"
    assert mc.verify_master_couplings_snapshot(bad) is False
    assert mc.verify_master_couplings_snapshot({**s, "couplings_registered": 14}) is False
    assert s["real_data_backtests_passed"] == 0 and s["rules_exercised_on_fixtures"] == 15


def test_every_causality_proof_passes_and_each_negative_control_is_caught(mc_snap):
    proofs = mc_snap["causality"]
    assert proofs["engine"]["causal_ok"] in (True, "true") and proofs["engine"]["suffix_perturbed"] in (True, "true")
    for key in ("c02", "c13"):
        p = proofs[key]
        assert p["proof_passed"] in (True, "true") and p["negative_control_caught"] in (True, "true") and p["vacuous"] in (False, "false"), key


def test_c02_vectorised_gate_matches_the_engines_decision_cell_by_cell():
    panel = mc.synthetic_panel()
    btc = panel.coins.index("BTC")
    mult = mc.c02_gate(panel.close, btc)
    feats = mc.roc_features(panel.close)
    flags = mc.roc_flags(feats)
    checked = {0.0: 0, 0.75: 0, 1.0: 0}
    rng = np.random.default_rng(3)
    cells = [(int(t), int(j)) for t in rng.integers(420, panel.close.shape[0], 400) for j in rng.integers(0, panel.close.shape[1], 1)]
    for t, j in cells:
        if not (flags["known"][t, j] and flags["known"][t, btc]):
            assert mult[t, j] == 0.0                                                   # unknown inputs fail closed
            continue
        inp = eng.RocResetCarryInput(
            symbol="X", obs_ts_ms=NOW_MS - 1000, carry_side="LONG", close=Decimal(repr(float(feats["close"][t, j]))), ma200=Decimal(repr(float(feats["ma"][t, j]))),
            ma200_slope=Decimal(repr(float(feats["slope"][t, j]))), roc50=Decimal(repr(float(feats["roc"][t, j]))), roc_peak_60d=Decimal(repr(float(feats["peak"][t, j]))),
            roc_vol_unit=Decimal(repr(float(feats["k"][t, j]))), btc_above_rising_ma200=bool(flags["above_rising"][t, btc]))
        dec = eng.evaluate_c02_roc_reset_x_carry(inp, decision_ts_ms=NOW_MS)
        assert float(dec.size_multiplier) == pytest.approx(mult[t, j]), (t, j)
        checked[round(float(mult[t, j]), 2)] += 1
    assert sum(checked.values()) > 50 and checked[0.0] > 0 and checked[1.0] + checked[0.75] > 0


def test_c02_gate_ignores_the_future_and_the_centered_variant_does_not():
    panel = mc.synthetic_panel()
    btc = panel.coins.index("BTC")
    cut = 600
    mult = mc.c02_gate(panel.close, btc)
    pert = panel.close.copy()
    pert[cut:] *= np.random.default_rng(5).uniform(0.5, 2.0, pert[cut:].shape)
    np.testing.assert_array_equal(mult[:cut], mc.c02_gate(pert, btc)[:cut])
    ma_c = lambda c: np.nan_to_num(mc.roc_features(c, centered=True)["ma"][:cut])
    ma_p = lambda c: np.nan_to_num(mc.roc_features(c)["ma"][:cut])
    assert not np.array_equal(ma_c(panel.close), ma_c(pert))                          # a centred MA reads the future: the negative control differs
    assert np.array_equal(ma_p(panel.close), ma_p(pert))                              # the causal MA does not


def test_c02_pass_bar_requires_the_solo_book_to_be_beaten():
    panel = mc.synthetic_panel()
    res = mc.evaluate_c02(panel, draws=4)
    assert set(res["pass_bar"]) == {"enough_trades", "sharpe_ge_min", "beats_solo", "positive_at_2x_cost", "positive_one_bar_late", "beats_random_gate"}
    assert res["pass_bar_cleared"] == all(res["pass_bar"].values())
    assert res["dev_days"] > 300 and 0.0 <= res["gate_binding_rate"] <= 1.0


def test_c13_coupled_entries_happen_only_in_a_good_session_and_never_before_the_signal():
    h = mc.synthetic_c13_hourly()
    st = mc._session_stats(h)
    days = pd.DatetimeIndex(st["days"])
    solo, cpl = mc.c13_trades(h, coupled=False), mc.c13_trades(h, coupled=True)
    assert len(solo) >= 5 and len(cpl) <= len(solo)
    for t in cpl:
        assert t["entry"] >= t["signal"] + pd.Timedelta(days=1) and t["entry"] < t["signal"] + pd.Timedelta(days=1, hours=mc.C13_MAX_DEFER_H)
        row = int(days.searchsorted(t["signal"]))
        assert bool(st["good"][row, mc._session_index(pd.DatetimeIndex([t["entry"]]))[0]])
    for t in solo:
        assert t["entry"] == t["signal"] + pd.Timedelta(days=1) and t["exit"] > t["entry"]


def test_c13_session_statistics_are_expanding_and_causal():
    h = mc.synthetic_c13_hourly()
    cut = pd.Timestamp("2023-03-01 23:00")
    h2 = h.copy()
    h2.loc[h2.index > cut] *= np.random.default_rng(8).uniform(0.5, 2.0, h2.loc[h2.index > cut].shape)
    a, b = mc._session_stats(h), mc._session_stats(h2)
    row = int(pd.DatetimeIndex(a["days"]).searchsorted(cut.floor("D")))
    for k in ("drift_bp", "t"):
        np.testing.assert_allclose(a[k][:row + 1], b[k][:row + 1], equal_nan=True)
    np.testing.assert_array_equal(a["good"][:row + 1], b["good"][:row + 1])
    assert mc.evaluate_c13(h, draws=3)["coupled"]["trades"] == len(mc.c13_trades(h, coupled=True))


def test_c06_counts_depeg_episodes_without_inventing_a_sharpe(tmp_path):
    (tmp_path / "binance_spot").mkdir()
    idx = pd.date_range("2022-01-01", "2024-12-31", freq="D")
    close = pd.Series(1.0, index=idx)
    close.loc["2023-03-11":"2023-03-13"] = (0.95, 0.97, 0.99)
    close.loc["2024-08-01"] = 0.96
    close.to_frame("close").to_parquet(tmp_path / "binance_spot" / "USDCUSDT.parquet")
    pd.Series(1.0, index=idx).to_frame("close").to_parquet(tmp_path / "binance_spot" / "FDUSDUSDT.parquet")
    out = mc.count_depegs(tmp_path)
    assert out["pairs_checked"] == 2 and out["episodes"] == 2 and out["per_pair"]["USDC"]["episodes"] == 2
    assert mc.count_depegs(None)["episodes"] == 0


def test_lab_refuses_sealed_paths_and_never_imports_the_live_path():
    with pytest.raises(CoupledLabInputError):
        mc.build_master_couplings_snapshot(ROOT / "state" / "mainnet", now_ms=NOW_MS)
    for rel in ("apex/p05_unified_event_book.py", "apex/master_couplings_real_data_lab.py"):
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        mods = [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)] + [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
        assert not [m for m in mods if m.startswith("apex.live") or m in ("requests", "urllib", "urllib.request", "websockets", "aiohttp")], rel
        assert "PAPER_SHADOW_ONLY: bool = True" in (ROOT / rel).read_text(encoding="utf-8")


def test_lab_cli_prints_all_fifteen(capsys):
    assert mc.main(["--offline-only", "--now-ms", str(NOW_MS)]) == 0
    out = capsys.readouterr().out
    assert all(cid in out for cid in eng.ALL_COUPLING_IDS)


# =========================================================================================== 14C: holiday_fade global calendars
HOUR = pd.Timedelta(hours=1)


def _hf_world(markets=("xyz:SKHX", "xyz:RELIANCE", "xyz:AAPL", "xyz:NVDA", "xyz:MSFT", "xyz:TSLA", "xyz:AMZN", "xyz:GOLD"), usd=5e7):
    idx = pd.date_range("2026-09-01", "2028-01-10", freq="D")
    rng = np.random.default_rng(1)
    cols = list(markets)
    P = pd.DataFrame(100.0, index=idx, columns=cols) * np.exp(pd.DataFrame(rng.normal(0, 0.001, (len(idx), len(cols))), index=idx, columns=cols).cumsum())
    h4 = pd.date_range(idx[0], idx[-1] + 20 * HOUR, freq="4h")
    return {"P": P, "Q": pd.DataFrame(usd, index=idx, columns=cols), "H4": pd.DataFrame(100.0, index=h4, columns=cols),
            "H": pd.DataFrame(0.0, index=pd.date_range(idx[0], idx[-1] + 23 * HOUR, freq="h"), columns=cols), "F": pd.DataFrame(0.0, index=idx, columns=cols),
            "growth": pd.Series({m: True for m in cols})}


def _move(d, market, closure, ref=100.0, entry=103.0, exit_=101.0):
    s, C = hf.global_stamps(closure), d["H4"]
    C.loc[s["ref"]:s["entry"] - 4 * HOUR, market] = ref
    C.loc[s["entry"]:s["exit"] - 4 * HOUR, market] = entry
    C.loc[s["exit"]:, market] = exit_


def _closure(reg, ex, reopen):
    return next(c for c in hf.global_holiday_calendar_events(reg) if c["exchange"] == ex and c["reopen"] == pd.Timestamp(reopen))


def test_the_parent_table_hash_and_registration_are_untouched():
    assert hf.table_hash()[:12] == "61a313bbd97e" and hf.table_hash()[:12] in hf.TABLE_VERSIONS
    reg = hf.global_calendar_registry()
    for ex in hf.HOLIDAYS:
        assert reg[ex]["dates"] == hf.HOLIDAYS[ex] and reg[ex]["status"] == "FROZEN_PARENT_TABLE"
    assert [c for c in hf.global_holiday_calendar_events(reg) if c["stratum"] == "A" and c["exchange"] in hf.HOLIDAYS] == \
        [{**c, "stratum": "A", "observation": str(c["reopen"].date())} for c in hf.closures()]


def test_every_calendar_the_row_names_is_present_and_unfrozen_ones_carry_no_dates():
    reg = hf.global_calendar_registry()
    assert {"KRX", "HKEX", "NYSE", "NSE", "TADAWUL", "ADX", "DFM"} <= set(reg)
    for ex in ("NSE", "TADAWUL", "ADX", "DFM"):
        assert reg[ex]["dates"] == () and reg[ex]["status"] == "PENDING_PUBLISHED_TABLE"
    proj = hf.global_projection(hf.global_holiday_calendar_events(reg))
    assert proj["observations_a"] == 6 and proj["a_reaches_target_on"] is None          # the frozen calendars alone are no faster than the parent: said, not hidden
    assert proj["observations_b"] >= 15 and proj["b_reaches_target_on"] is not None


def test_nyse_table_matches_the_parents_us_holiday_mondays_and_the_observed_day_rules():
    mondays = {pd.Timestamp(d) for d in hf.NYSE_HOLIDAYS if pd.Timestamp(d).dayofweek == 0}
    assert mondays == {m for m in x.US_HOLIDAY_MONDAYS if m >= pd.Timestamp("2026-11-26")}
    for d in hf.NYSE_HOLIDAYS:
        assert pd.Timestamp(d).dayofweek < 5                                           # an exchange holiday observed on a weekday
    assert "2027-11-25" in hf.NYSE_HOLIDAYS and pd.Timestamp("2027-11-25").dayofweek == 3        # Thanksgiving, fourth Thursday
    assert "2027-12-24" in hf.NYSE_HOLIDAYS and "2027-12-31" not in hf.NYSE_HOLIDAYS            # Christmas on Saturday is observed on Friday; no New Year Friday


def test_strata_monday_reopens_and_the_observation_merge():
    reg = hf.global_calendar_registry()
    ev = hf.global_holiday_calendar_events(reg)
    assert all(c["reopen"].dayofweek != 0 for c in ev)                                  # weekend_fade's window is never counted twice
    assert all((c["stratum"] == "A") == (c["sessions"] >= 2) for c in ev)
    same = [c for c in ev if c["observation"] == "2027-02-10"]
    assert {c["exchange"] for c in same} == {"HKEX", "KRX"} and hf.global_projection(same)["observations_a"] == 1
    assert hf.global_holiday_calendar_events(reg, after=pd.Timestamp("2028-01-01")) == [c for c in ev if c["last"] > pd.Timestamp("2028-01-01")]


def test_a_calendar_without_provenance_is_refused_and_a_frozen_one_joins_stratum_a():
    for bad in ({"dates": ("2027-03-04",), "source": "", "read_on": "2026-12-01"}, {"dates": ("2027-03-04",), "source": "list", "read_on": None}, {"dates": (), "source": "list", "read_on": "2026-12-01"}):
        with pytest.raises(ValueError):
            hf.global_calendar_registry({"NSE": bad})
    reg = hf.global_calendar_registry({"NSE": {"dates": ("2027-03-04", "2027-03-05"), "source": "an exchange's own published list", "read_on": "2026-12-01"}})
    assert reg["NSE"]["status"] == "FROZEN_FROM_PUBLISHED_LIST"
    assert [c for c in hf.global_holiday_calendar_events(reg) if c["exchange"] == "NSE"] == []      # Thu+Fri shut reopens on a Monday: weekend_fade's window, not counted


def test_a_two_session_nse_closure_is_stratum_a_and_has_its_own_window():
    reg = hf.global_calendar_registry({"NSE": {"dates": ("2027-03-02", "2027-03-03"), "source": "an exchange's own published list", "read_on": "2026-12-01"}})
    c = _closure(reg, "NSE", "2027-03-04")
    assert c["stratum"] == "A" and c["sessions"] == 2
    s = hf.global_stamps(c)
    assert s["ref"] == pd.Timestamp("2027-03-01 08:00") and s["entry"] == pd.Timestamp("2027-03-03 20:00") and s["exit"] == pd.Timestamp("2027-03-04 04:00")
    assert hf.global_table_hash(reg) != hf.global_table_hash()
    us = _closure(hf.global_calendar_registry(), "NYSE", "2027-11-26")
    assert hf.global_stamps(us)["entry"] == pd.Timestamp("2027-11-26 08:00") and hf.global_stamps(us)["exit"] == pd.Timestamp("2027-11-26 16:00")
    assert hf.global_stamps({"exchange": "TADAWUL", "last": pd.Timestamp("2027-01-01"), "reopen": pd.Timestamp("2027-01-03")}) is None


def test_exchange_mapping_sends_india_to_nse_and_us_stocks_to_nyse_but_not_indices_or_commodities():
    m = hf.global_exchange_of(["xyz:SKHX", "xyz:RELIANCE", "xyz:AAPL", "xyz:GOLD", "xyz:SP500", "xyz:KIOXIA", "BTC"])
    assert m == {"xyz:SKHX": "KRX", "xyz:RELIANCE": "NSE", "xyz:AAPL": "NYSE", "xyz:KIOXIA": "JPX"}


def test_decisions_fade_the_move_and_read_nothing_after_the_entry():
    d = _hf_world()
    reg = hf.global_calendar_registry()
    c = _closure(reg, "NYSE", "2027-11-26")
    _move(d, "xyz:AAPL", c, ref=100.0, entry=103.0, exit_=90.0)
    dec = hf.global_fade_decisions(d, [c])
    assert [(r["market"], r["side"]) for r in dec] == [("xyz:AAPL", -1.0)]               # up 3 %: fade it short
    d2 = _hf_world()
    _move(d2, "xyz:AAPL", c, ref=100.0, entry=103.0, exit_=150.0)                        # the exit price differs: the decision must not
    assert hf.global_fade_decisions(d2, [c]) == dec
    d3 = _hf_world()
    _move(d3, "xyz:AAPL", c, ref=100.0, entry=100.4, exit_=90.0)                         # under 1 %: no trade
    assert hf.global_fade_decisions(d3, [c]) == []
    d4 = _hf_world(usd=1.0)
    _move(d4, "xyz:AAPL", c)
    assert hf.global_fade_decisions(d4, [c]) == []                                       # below the $1M volume floor


def test_prefix_proof_passes_and_the_exit_reading_variant_is_caught():
    d = _hf_world()
    reg = hf.global_calendar_registry()
    cs = [_closure(reg, "NYSE", "2026-11-27"), _closure(reg, "KRX", "2027-02-10"), _closure(reg, "NYSE", "2027-06-01")]
    for k, m in enumerate(("xyz:AAPL", "xyz:NVDA", "xyz:MSFT", "xyz:TSLA", "xyz:AMZN")):
        _move(d, m, cs[0], 100.0, 103.0 if k % 2 else 96.0, 101.0)
    _move(d, "xyz:SKHX", cs[1], 100.0, 102.0, 101.0)
    proof = hf.global_fade_prefix_proof(d, cs)
    assert proof["proof_passed"] and proof["prefix_equal"] and proof["negative_control_caught"] and proof["decisions_in_prefix"] >= 1
    empty = hf.global_fade_prefix_proof(_hf_world(), cs)
    assert empty["vacuous"] and empty["proof_passed"] is False                           # a proof with no activity fails


def test_readiness_shows_no_return_and_the_verdict_is_locked_until_registered_and_fifteen():
    d = _hf_world()
    out = hf.evaluate_global_holiday_fade(d, as_of=pd.Timestamp("2027-12-31"))
    assert out["status"] == "TABLE_NOT_REGISTERED" and out["table_registered"] is False and out["verdict"] is None
    assert out["promotion_claim"] == "NONE" and out["paper_shadow_only"] is True and out["live_order_capable"] is False
    assert '"ret"' not in json.dumps(out, default=str) and "mean" not in json.dumps(out, default=str)
    with pytest.raises(ValueError, match="REFUSED"):
        hf.evaluate_global_holiday_fade(d, open_verdict=True)


def test_verdict_opens_once_registered_with_enough_observations(monkeypatch):
    d = _hf_world(markets=("xyz:SKHX", "xyz:MINIMAX", "xyz:GIGADEV", "xyz:KIOXIA", "xyz:AAPL"))
    reg = hf.global_calendar_registry()
    for c in hf.global_holiday_calendar_events(reg):
        names = [m for m, ex in hf.global_exchange_of(d["H4"].columns).items() if ex == c["exchange"]]
        if names and hf.global_stamps(c) is not None:
            _move(d, names[0], c)
    monkeypatch.setattr(hf, "GLOBAL_MIN_OBS", 3)
    monkeypatch.setattr(hf, "GLOBAL_TABLE_VERSIONS", {hf.global_table_hash(reg)[:12]: "test"})
    out = hf.evaluate_global_holiday_fade(d, registry=reg, open_verdict=True, draws=5, as_of=pd.Timestamp("2028-01-08"))
    assert out["status"] == "VERDICT_READY" and out["verdict"]["closures"] >= 3 and isinstance(out["verdict"]["pass"], bool)


# =========================================================================================== 14C: absorb_gate fresh opposite
def _ag_world(n=36, start="2025-06-01", end="2026-12-14", seed=4):
    idx = pd.date_range(start, end, freq="D")
    rng = np.random.default_rng(seed)
    T = len(idx)
    regime = (np.sin(np.arange(T) / 45.0) > 0.2).astype(float)
    mkt = rng.normal(-0.002 * regime, 0.03, T)
    r = (0.3 + 1.2 * regime)[:, None] * mkt[:, None] + rng.normal(0, 0.03, (T, n))
    cols = [f"C{i:02d}USDT" for i in range(n)] + ["BTCUSDT", "ETHUSDT"]
    r = np.hstack([r, rng.normal(0, 0.03, (T, 2)) + 0.5 * mkt[:, None]])
    P = pd.DataFrame(100 * np.exp(np.cumsum(r, axis=0)), index=idx, columns=cols)
    return P, pd.DataFrame(rng.uniform(1e6, 1e8, P.shape), index=idx, columns=cols), pd.DataFrame(rng.normal(0, 1e-4, P.shape), index=idx, columns=cols)


@pytest.fixture(scope="module")
def ag_world():
    return _ag_world()


def test_opposite_refuses_any_scoring_window_before_the_lift_and_empty_windows(ag_world):
    P, Q, F = ag_world
    for bad in ("2026-11-27", "2026-11-01", "2025-06-01"):
        with pytest.raises(ValueError, match="REFUSED"):
            ag.evaluate_absorb_gate_fresh_opposite(P, Q, F, score_from=bad)
    with pytest.raises(ValueError, match="zero fresh bars"):
        ag.evaluate_absorb_gate_fresh_opposite(P.loc[:"2026-11-27"], Q.loc[:"2026-11-27"], F.loc[:"2026-11-27"])
    with pytest.raises(ValueError, match="history_policy"):
        ag.evaluate_absorb_gate_fresh_opposite(P, Q, F, history_policy="ANYTHING")
    with pytest.raises(ValueError, match="REFUSE"):
        ag.evaluate_absorb_gate_fresh_opposite(P, Q, F, history_policy="REFUSE")           # pre-lift bars are present
    assert ag.LIFT_START == "2026-11-28"


def test_opposite_scores_only_fresh_days_and_uses_earlier_bars_as_history_only(ag_world):
    P, Q, F = ag_world
    out = ag.evaluate_absorb_gate_fresh_opposite(P, Q, F, draws=4)
    assert out["scored_from"] == "2026-11-28" and out["scored_to"] == "2026-12-14" and out["scored_days"] == 17
    assert out["history_only_bars"] == int((P.index < pd.Timestamp("2026-11-28")).sum()) > 365
    assert out["gate"]["period"] == ["2026-11-28", "2026-12-14"] and out["gate"]["days"] == 17
    assert out["gate"]["status"] == "TOO_FEW_DAYS" and out["gate"]["pass"] is False                # 17 fresh days is not a verdict
    assert out["opposite_timer"]["status"] == "TOO_FEW_DAYS" and out["opposite_timer"]["pass"] is False
    assert out["promotion_claim"] == "NONE" and out["paper_shadow_only"] is True and out["live_order_capable"] is False


def test_opposite_timer_is_off_without_history_where_a_naive_negation_would_be_on(ag_world):
    P, Q, F = ag_world
    share = pd.Series(np.nan, index=P.index)
    share.iloc[200:] = np.linspace(0.1, 0.9, len(P) - 200)
    assert not ag.opposite_on(share).iloc[:200].any()
    assert not absorb_on(share).iloc[:200].any() and (~absorb_on(share)).iloc[:200].all()      # the trap `~absorb_on` would fall into
    rising = pd.Series(np.linspace(0.1, 0.9, 400))
    on = ag.opposite_on(rising)
    assert on.iloc[200:].all() and not on.iloc[:180].any()                                          # share above its past median once history exists


def test_opposite_prefix_hash_is_invariant_to_the_future(ag_world):
    P, Q, F = ag_world
    cut = pd.Timestamp("2026-10-20")
    proof = ag.verify_opposite_causality(P, Q, cut)
    assert proof["prefix_equal"] and proof["future_days"] > 30 and not proof["vacuous"]
    P2 = P.copy()
    P2.loc[P2.index <= cut] *= np.random.default_rng(2).uniform(0.98, 1.02, P2.loc[P2.index <= cut].shape)
    assert ag.opposite_prefix_sha256(P2, Q, cut) != proof["prefix_sha256"]                           # the hash does see the past
    assert ag.verify_opposite_causality(P, Q, P.index[-1])["vacuous"] is True


# =========================================================================================== 14C: lockup_short widened x G2
def _lk_world(n_coins=10, per_coin=5, seed=2):
    rng = np.random.default_rng(seed)
    days = pd.date_range("2022-01-01", "2024-12-31", freq="D")
    coins = [f"T{i:02d}" for i in range(n_coins)]
    px = pd.DataFrame({c: 10 * np.exp(np.cumsum(rng.normal(0, 0.03, len(days)))) for c in coins}, index=days)
    rows, g2 = [], []
    for c in coins:
        for k in range(per_coin):
            t = pd.Timestamp("2022-04-01") + pd.Timedelta(days=int(rng.integers(0, 900)))
            pct = float(rng.choice([0.4, 1.0, 1.7, 3.0, 8.0]))
            rows.append({"coin": c, "unlock_ts": t, "pct_circulating": pct, "published_ts": t - pd.Timedelta(days=40)})
            if rng.random() < 0.5:
                g2.append({"coin": c, "observed_ts": t - pd.Timedelta(days=int(rng.integers(9, 25))), "inflow_usd": float(rng.choice([1e5, 9e5, 4e6]))})
    return pd.DataFrame(rows), px, pd.DataFrame(g2)


def test_widened_unlock_takes_every_unlock_of_one_percent_or_more_and_none_below():
    u, px, g2 = _lk_world()
    dec = ls.widened_unlock_decisions(u)
    assert len(dec) == int((u["pct_circulating"] >= 1.0).sum()) and (dec["pct"] >= 1.0).all()
    assert (ls.widened_unlock_decisions(u, min_pct=5.0)["pct"] >= 5.0).all()
    assert (dec["side"] == -1).all() and (dec["decision_ts"] == dec["unlock_ts"].dt.normalize() - pd.Timedelta(days=6)).all()


def test_decisions_wait_for_the_schedule_and_g2_must_be_strictly_earlier_fresh_and_large():
    t = pd.Timestamp("2023-06-15")
    base = pd.DataFrame([{"coin": "AAA", "unlock_ts": t, "pct_circulating": 2.0, "published_ts": pd.NaT}])
    dec_ts = t - pd.Timedelta(days=6)
    assert len(ls.widened_unlock_decisions(base.assign(published_ts=dec_ts))) == 0                      # published AT the decision close: not strictly before
    assert len(ls.widened_unlock_decisions(base.assign(published_ts=dec_ts - pd.Timedelta(seconds=1)))) == 1
    g = lambda ts, usd: pd.DataFrame([{"coin": "AAA", "observed_ts": ts, "inflow_usd": usd}])
    assert ls.widened_unlock_decisions(base, g(dec_ts - pd.Timedelta(days=2), 9e5))["g2_confirmed"].iloc[0] == True      # noqa: E712
    assert ls.widened_unlock_decisions(base, g(dec_ts, 9e5))["g2_confirmed"].iloc[0] == False                              # noqa: E712  (not strictly before)
    assert ls.widened_unlock_decisions(base, g(dec_ts + pd.Timedelta(days=1), 9e6))["g2_confirmed"].iloc[0] == False       # noqa: E712  (from the future)
    assert ls.widened_unlock_decisions(base, g(dec_ts - pd.Timedelta(days=2), 1e5))["g2_confirmed"].iloc[0] == False       # noqa: E712  (too small)
    assert ls.widened_unlock_decisions(base, g(dec_ts - pd.Timedelta(days=45), 9e6))["g2_confirmed"].iloc[0] == False       # noqa: E712  (stale)
    assert ls.widened_unlock_decisions(base)["g2_confirmed"].iloc[0] is None


def test_widened_unlock_arms_stress_control_and_the_prefix_proof():
    u, px, g2 = _lk_world(n_coins=14, per_coin=8)
    out = ls.evaluate_widened_unlock_g2_short(u, px, g2, draws=20)
    assert out["schema"] == ls.WIDE_SCHEMA and out["promotion_claim"] == "NONE" and out["paper_shadow_only"] is True and out["live_order_capable"] is False
    a, c = out["arms"]["ALL_MAJOR_UNLOCKS"], out["arms"]["G2_CONFIRMED"]
    assert a["events"] >= 30 and 0 < c["events"] < a["events"] and a["control_draws"] > 0 and a["pass"] is False      # a noise world must not pass
    assert out["causality"]["proof_passed"] and out["causality"]["decisions_in_prefix"] > 5
    none = ls.evaluate_widened_unlock_g2_short(u, px, None, draws=3)
    assert none["arms"]["G2_CONFIRMED"]["status"] == "NO_HISTORY" and none["arms"]["G2_CONFIRMED"]["events"] == 0


def test_widened_unlock_costs_are_charged():
    days = pd.date_range("2022-01-01", "2024-12-31", freq="D")
    px = pd.DataFrame({"AAA": 100.0}, index=days)
    u = pd.DataFrame([{"coin": "AAA", "unlock_ts": pd.Timestamp("2023-06-15"), "pct_circulating": 3.0, "published_ts": pd.NaT}])
    dec = ls.widened_unlock_decisions(u)
    r = ls._wide_net(px, dec).iloc[0]["net"]
    assert r == pytest.approx(-2 * 6.5e-4 - 2e-4 * 8)                                                      # flat price: round trip plus 8 short days of borrow
    assert ls._wide_net(px, dec, cost_mult=2.0).iloc[0]["net"] == pytest.approx(-4 * 6.5e-4 - 2e-4 * 8)
    with pytest.raises(ValueError, match="REFUSED"):
        ls.widened_unlock_decisions(pd.DataFrame([{"coin": "A", "unlock_ts": "2023-01-01", "pct_circulating": float("nan")}]))
    with pytest.raises(ValueError, match="REFUSED"):
        ls.widened_unlock_decisions(pd.DataFrame([{"coin": "A"}]))


# =========================================================================================== 14C: lead_lag maker / VIP maker
def _ll_world(n=1700, seed=0):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2024-01-01", periods=n, freq="h")
    b = rng.normal(0, 0.005, n)
    px = lambda r: 100 * np.exp(np.cumsum(r))
    close = pd.DataFrame({"BTC": px(b), "A1": px(1.2 * b + rng.normal(0, 0.004, n)), "A2": px(0.8 * b + rng.normal(0, 0.004, n))}, index=idx)
    opn = close.shift(1).fillna(close.iloc[0])
    return close, opn


def test_passive_fill_needs_the_bar_to_trade_through_the_order():
    idx = pd.date_range("2024-01-01", periods=6, freq="h")
    W = pd.DataFrame({"A": [1.0, 1.0, 1.0, 0.0, 0.0, 0.0]}, index=idx)                 # target long decided at bar 0, flat decided at bar 2
    opn = pd.DataFrame({"A": [100.0] * 6}, index=idx)
    close = pd.DataFrame({"A": [100.0, 100.0, 99.0, 100.0, 100.0, 99.0]}, index=idx)
    eff, att, fil = ll.passive_held(W, opn, close)
    # the buy ordered at bar 1's open does not fill (close == open); the re-sent buy at bar 2 fills (close < open); the sell ordered at bar 4 does not
    # (close == open) and the re-sent sell at bar 5 needs close > open, so the position is stuck: an unfilled exit is never turned into a taker order.
    assert eff["A"].tolist() == [0.0, 0.0, 1.0, 1.0, 1.0, 1.0] and att == 4 and fil == 1
    close2 = close.copy()
    close2["A"] = [100.0, 99.0, 99.0, 101.0, 101.0, 101.0]
    eff2, att2, fil2 = ll.passive_held(W, opn, close2)
    assert eff2["A"].tolist() == [0.0, 1.0, 1.0, 1.0, 0.0, 0.0] and att2 == 2 and fil2 == 2      # bar 1 trades down: the buy fills; bar 4 trades up: the sell fills


def test_maker_vip_reports_both_fee_scenarios_beside_taker_and_gross():
    close, opn = _ll_world()
    out = ll.evaluate_lead_lag_maker_vip(close, opn, k=1.5, hold=3, draws=8)
    assert out["schema"] == ll.MAKER_SCHEMA and out["promotion_claim"] == "NONE" and out["live_order_capable"] is False and out["fill_model"] == ll.MAKER_FILL
    assert set(out["scenarios"]) == {"maker_1p5bp", "vip_maker_0bp"} and out["triggers"] > 10
    m, v = out["scenarios"]["maker_1p5bp"], out["scenarios"]["vip_maker_0bp"]
    assert m["side_bp"] == 1.5 and v["side_bp"] == 0.0 and 0.0 < m["fill_ratio"] < 1.0 and m["fill_ratio"] == v["fill_ratio"]
    assert m["exposure_ratio"] is not None and 0.0 < m["exposure_ratio"] <= 1.0
    assert v["sharpe"] >= m["sharpe"]                                                   # same fills, lower fee
    assert out["verdict"] in ("RETIRE_C243", "KEEP_FOR_FORWARD_FILL_MEASUREMENT") and (out["verdict"] == "KEEP_FOR_FORWARD_FILL_MEASUREMENT") == (m["pass"] or v["pass"])
    assert out["taker_4p5bp_sharpe"] is not None and out["gross_sharpe"] is not None


def test_maker_vip_prefix_proof_passes_and_the_leaky_book_is_caught():
    close, opn = _ll_world()
    out = ll.evaluate_lead_lag_maker_vip(close, opn, k=1.5, hold=3, draws=2)
    c = out["causality"]
    assert c["proof_passed"] and c["prefix_equal"] and c["negative_control_caught"] and c["triggers_in_prefix"] > 5 and not c["vacuous"]
    with pytest.raises(ValueError, match="REFUSED"):
        ll.evaluate_lead_lag_maker_vip(close.drop(columns="BTC"), opn)
    bad = close.copy()
    bad.iloc[10, 1] = 0.0
    with pytest.raises(ValueError, match="REFUSED"):
        ll.evaluate_lead_lag_maker_vip(bad, opn)
    inf = opn.copy()
    inf.iloc[5, 1] = float("inf")
    with pytest.raises(ValueError, match="REFUSED"):
        ll.evaluate_lead_lag_maker_vip(close, inf)


def test_existing_c243_functions_are_untouched():
    c, _ = _ll_world()
    b0, sd0, w0 = ll.features(c)
    assert ll.trigger_hours(b0, sd0, 2.0).dtype == bool and ll.SIDE_BP == 4.5 and ll.KS == (2.0, 3.0) and ll.HOLDS == (1, 3, 6)
    assert ag.FRESH_START == "2026-11-29" and ag.QUANTILE == 0.8 and hf.REGISTERED == pd.Timestamp("2026-11-20")      # parents' constants unchanged
