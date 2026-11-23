"""Offline deterministic unit & institutional certification tests for Wave 18:
`apex/fund/market_regime_specialist_matrix.py`.
"""
from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

import pytest

from apex.trials import REGISTRY_TRIALS
from apex.fund import market_regime_specialist_matrix as msm


def test_constitutional_locks_trial_lockstep_and_pure_stdlib() -> None:
    assert msm.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert msm.PAPER_SHADOW_ONLY is True
    assert msm.LIVE_ORDER_CAPABLE is False
    assert msm.live_order_capable is False
    assert msm.FEE_SCHEDULE_VERIFIED is False
    assert msm.ADVISORY_ONLY is True
    assert msm.FIRM_REGISTRY_TRIALS == REGISTRY_TRIALS

    with pytest.raises(PermissionError):
        msm.SpecialistMatrixConfig(live=True)

    panel = msm.build_specialist_fixture_panel(n_days=220, seed=7)
    with pytest.raises(PermissionError):
        msm.simulate_specialist_matrix(panel, live=True)
    with pytest.raises(PermissionError):
        msm.build_specialist_matrix_summary(panel, live=True)

    # Pure stdlib at top level (allowing ONLY in-repo stdlib constant module `apex.trials`)
    src = Path(msm.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    stdlib_names = set(sys.stdlib_module_names) | {"__future__"}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] in stdlib_names, f"Non-stdlib top-level import: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module and node.module != "apex.trials":
            assert node.module.split(".")[0] in stdlib_names, f"Non-stdlib top-level import-from: {node.module}"


def test_state_mainnet_write_guard_blocks_posix_and_windows_paths() -> None:
    for bad in (
        Path("state/mainnet/specialist.json"),
        Path("state\\mainnet\\specialist.json"),
        Path("C:/Users/User/apex-trading-system/state/mainnet/out.json"),
    ):
        with pytest.raises(PermissionError):
            msm.write_summary_atomic({"ok": True}, bad)


def test_three_way_causal_ab_specialist_beats_uniform_and_conserves_decimal_nav() -> None:
    panel = msm.build_specialist_fixture_panel(n_days=420, seed=20261123)
    summary = msm.build_specialist_matrix_summary(panel)

    assert summary["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert summary["live_order_capable"] is False
    assert summary["firm_registry_trials"] == REGISTRY_TRIALS

    ab = summary["ab_comparison"]
    for mode in msm.ALL_ROUTING_MODES:
        assert ab[mode]["conservation_passed"] is True

    # On heterogeneous trend + mean-reversion + cointegrated pair regimes, per-market/pair specialization
    # MUST deliver positive OOS Sharpe and beat the uniform global baseline!
    spec_sr = ab[msm.MODE_PER_MARKET_PAIR_SPECIALIST]["sharpe"]
    unif_sr = ab[msm.MODE_UNIFORM_GLOBAL]["sharpe"]
    assert spec_sr > unif_sr, f"Expected specialist SR ({spec_sr}) > uniform SR ({unif_sr})"
    assert summary["specialist_vs_uniform_lift"]["sharpe_lift"] > 0.0

    # Strict RFC-8259 JSON roundtrip + deterministic SHA-256 seal
    raw = msm.dumps_strict_json(summary)
    assert "NaN" not in raw and "Infinity" not in raw
    parsed = json.loads(raw)
    assert len(parsed["summary_sha256"]) == 64

    summary2 = msm.build_specialist_matrix_summary(panel)
    assert summary["summary_sha256"] == summary2["summary_sha256"]


def test_mandatory_lookahead_shuffling_proof_and_null_control() -> None:
    panel = msm.build_specialist_fixture_panel(n_days=340, seed=20261123)
    la = msm.verify_specialist_lookahead_invariance(panel)
    assert la["passed"] is True
    assert la["mismatches"] == 0
    assert la["prefix_bars_checked"] > 50
    assert la["base_prefix_sha256_16"] == la["mutated_prefix_sha256_16"]

    nc = msm.run_shuffled_label_null_control(panel, seed=99)
    assert nc["passed"] is True


def test_cost_stress_seven_crises_var_cvar_and_hard_caps() -> None:
    panel = msm.build_specialist_fixture_panel(n_days=360, seed=20261123)
    sim = msm.simulate_specialist_matrix(panel)
    m = sim["metrics"]
    assert m["var_95"] <= m["cvar_95"] + 1e-12
    assert m["var_99"] <= m["cvar_99"] + 1e-12
    assert m["var_95"] <= m["var_99"] + 1e-12
    assert sim["portfolio_telemetry"]["max_gross_leverage"] <= 2.0 + 1e-6

    cs = msm.run_cost_stress_ladder(panel)
    assert len(cs["ladder"]) == 4
    # Higher cost multipliers must not artificially improve 3x over 1x
    assert cs["ladder"][0]["cagr"] >= cs["ladder"][-1]["cagr"] - 1e-6

    cr = msm.run_seven_crisis_stress_replay(sim["oos_net_returns"], sim["portfolio_telemetry"]["avg_gross_leverage"])
    assert cr["crises_tested"] == 7
    assert cr["all_survived"] is True


def test_freshness_gate_excludes_stale_markets_and_disk_live_overlay(tmp_path: Path) -> None:
    pd = pytest.importorskip("pandas")

    # 1. Verify freshness gate excludes stale markets fail-closed
    panel = msm.build_specialist_fixture_panel(n_days=240, seed=11)
    stale_markets = tuple(
        msm.replace(m, data_age_hours=200.0 if m.market_id == "BTC" else 1.0)
        for m in panel.markets
    )
    sim_fresh = msm.simulate_specialist_matrix(
        msm.replace(panel, markets=stale_markets),
        msm.SpecialistMatrixConfig(enforce_freshness_gate=True, max_data_age_hours=48.0),
    )
    roster_ids = {r["entity_id"] for r in sim_fresh["market_roster"]}
    assert "BTC" not in roster_ids
    assert "ETH/BTC" not in roster_ids  # Pair with stale leg MUST also be excluded!

    # 2. Verify live overlay loader merges data/hl/d1 + data/hl/live/d1 + data/hl/live/funding + data/etf_live
    d1_dir = tmp_path / "data" / "hl" / "d1"
    live_d1 = tmp_path / "data" / "hl" / "live" / "d1"
    live_f = tmp_path / "data" / "hl" / "live" / "funding"
    etf_live = tmp_path / "data" / "etf_live"
    for d in (d1_dir, live_d1, live_f, etf_live):
        d.mkdir(parents=True)

    idx_hist = pd.date_range("2025-01-01", periods=180, freq="D")
    idx_live = pd.date_range("2025-06-20", periods=30, freq="D")
    for sym, base_px in (("BTC", 80_000.0), ("ETH", 3_000.0)):
        pd.DataFrame(
            {"o": [base_px + i * 20 for i in range(180)], "h": [base_px + i * 20 + 50 for i in range(180)],
             "l": [base_px + i * 20 - 50 for i in range(180)], "c": [base_px + i * 20 for i in range(180)],
             "v": [1e7] * 180},
            index=idx_hist,
        ).to_parquet(d1_dir / f"{sym}.parquet")
        pd.DataFrame(
            {"c": [base_px + 3600 + i * 25 for i in range(30)], "h": [base_px + 3660 + i * 25 for i in range(30)],
             "l": [base_px + 3540 + i * 25 for i in range(30)], "v": [1e7] * 30},
            index=idx_live,
        ).to_parquet(live_d1 / f"{sym}.parquet")
        pd.DataFrame({"rate": [0.00005] * 30}, index=idx_live).to_parquet(live_f / f"{sym}.parquet")

    idx_etf = pd.date_range("2025-01-01", periods=190, freq="D")
    pd.DataFrame(
        {"time": [d.strftime("%Y-%m-%d") for d in idx_etf],
         "open": [250.0 + i * 0.2 for i in range(190)],
         "high": [251.0 + i * 0.2 for i in range(190)],
         "low": [249.0 + i * 0.2 for i in range(190)],
         "close": [250.5 + i * 0.2 for i in range(190)],
         "volume": [100_000.0] * 190}
    ).to_csv(etf_live / "GLD_D1.csv", index=False)

    disk_panel = msm.load_fresh_multi_asset_panel_from_disk(tmp_path, start_date="2025-01-01")
    assert disk_panel.provenance == "DISK_REAL_DATA_LIVE_OVERLAY"
    assert {"BTC", "ETH", "GLD"}.issubset({m.market_id for m in disk_panel.markets})
    assert "ETH/BTC" in {p.pair_id for p in disk_panel.pairs}
    # Verify live overlay extended BTC strictly past 2025-06-29 (hist end) into 2025-07-19!
    btc_m = disk_panel.market_map()["BTC"]
    assert btc_m.last_bar_date == "2025-07-19"
    assert "hl/live/d1" in btc_m.data_source

    # Freshness audit runs read-only cleanly
    fa = msm.audit_repo_data_freshness(tmp_path)
    assert fa["data_fresh_count"] >= 2
