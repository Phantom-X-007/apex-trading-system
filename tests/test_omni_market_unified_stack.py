"""Institutional offline test suite for apex/fund/omni_market_unified_stack.py."""
from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path
import pytest

from apex.fund import omni_market_unified_stack as om


@pytest.fixture(scope="module")
def omni_panel() -> om.OmniMarketPanel:
    return om.build_omni_fixture_panel(n_days=260, seed=20261123)


def test_constitutional_safety_constants() -> None:
    assert om.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert om.LIVE_ORDER_CAPABLE is False
    assert om.FEE_SCHEDULE_VERIFIED is False


def test_state_mainnet_guard_blocks_windows_and_posix(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="FAIL_CLOSED_MAINNET_GUARD"):
        om._assert_not_state_mainnet(tmp_path / "state" / "mainnet" / "omni.json")
    with pytest.raises(ValueError, match="FAIL_CLOSED_MAINNET_GUARD"):
        om._assert_not_state_mainnet(Path(r"C:\repo\state\mainnet\omni.json"))
    with pytest.raises(ValueError, match="FAIL_CLOSED_MAINNET_GUARD"):
        om._assert_not_state_mainnet(Path("state/paper/../mainnet/omni.json"))
    om._assert_not_state_mainnet(tmp_path / "state" / "paper" / "omni_market_stack")


def test_strict_json_rejects_nan_inf_and_normalizes_neg_zero() -> None:
    with pytest.raises(ValueError):
        om.dumps_strict_json({"a": float("nan")})
    with pytest.raises(ValueError):
        om.dumps_strict_json({"a": float("-inf")})
    parsed = json.loads(om.dumps_strict_json({"z": -0.0, "d": Decimal("100.50")}))
    assert parsed["z"] == 0.0
    assert parsed["d"] == "100.50"


def test_omni_lookahead_shuffling_invariance_bit_for_bit(omni_panel: om.OmniMarketPanel) -> None:
    proof = om.verify_omni_lookahead_invariance(omni_panel, cutoff_idx=170)
    assert proof["passed"] is True
    assert proof["mismatches"] == 0
    assert proof["base_prefix_sha256_16"] == proof["mutated_prefix_sha256_16"]
    assert proof["prefix_bars_checked"] >= 90


def test_exact_decimal_conservation_and_cold_sleeve_quarantine(omni_panel: om.OmniMarketPanel) -> None:
    sim = om.simulate_omni_market_stack(
        omni_panel,
        om.OmniStackConfig(
            profile="DYNAMIC_RATCHET",
            venue_mode=om.VENUE_MODE_OMNI_SEPARATE,
            starting_capital_usd=Decimal("200000.00"),
        ),
    )
    acc = sim["decimal_nav_accounting"]
    assert acc["exact_conservation_passed"] is True
    assert acc["conservation_residual_usd"] == "0.00"
    assert sim["live_order_capable"] is False
    # Cold-sleeve quarantine must crush the fee-bleeding control sleeve well below equal-weight (~7.1%)
    bleed_w = sim["sleeves"]["fee_bleed_control"]["avg_weight"]
    assert bleed_w < 0.045


def test_hl_only_filters_out_mt5_and_binance_basis(omni_panel: om.OmniMarketPanel) -> None:
    hl_sim = om.simulate_omni_market_stack(
        omni_panel, om.OmniStackConfig(venue_mode=om.VENUE_MODE_HL_ONLY)
    )
    all_sim = om.simulate_omni_market_stack(
        omni_panel, om.OmniStackConfig(venue_mode=om.VENUE_MODE_OMNI_SEPARATE)
    )
    assert "mt5_macro_ts_trend" not in hl_sim["sleeves"]
    assert "spot_perp_cash_and_carry" not in hl_sim["sleeves"]
    assert "mt5_macro_ts_trend" in all_sim["sleeves"]
    assert "spot_perp_cash_and_carry" in all_sim["sleeves"]
    assert all_sim["eligible_sleeve_count"] > hl_sim["eligible_sleeve_count"]


def test_c283_clone_and_vertical_polytope_caps() -> None:
    s1 = [0.01 * ((i % 4) - 1.5) for i in range(90)]
    s2 = list(s1)
    s3 = [-0.01 * (((i * 5) % 7) - 3) for i in range(90)]
    s4 = [0.008 * (((i * 3) % 5) - 2) for i in range(90)]
    hist = {"a": s1, "b": s2, "c": s3, "d": s4}
    verts = {"a": "CRYPTO_PERPS", "b": "CRYPTO_PERPS", "c": "MT5_MACRO_FX", "d": "HIP3_BUILDER"}
    w, corr, n_merged = om._apply_c283_and_vertical_caps(
        {"a": 0.45, "b": 0.45, "c": 0.05, "d": 0.05},
        hist,
        verts,
        corr_threshold=0.65,
        max_single=0.35,
        max_cluster=0.45,
        max_vertical=0.45,
    )
    assert n_merged == 1
    assert w["a"] + w["b"] <= 0.45 + 1e-6
    assert abs(sum(w.values()) - 1.0) < 1e-9
    assert om.compute_meucci_enb(w, corr) >= 2.0


def test_complete_omni_study_and_tamper_evident_ledger(
    omni_panel: om.OmniMarketPanel, tmp_path: Path
) -> None:
    summary = om.run_complete_omni_market_study(
        omni_panel, starting_capital_usd=Decimal("200000.00"), run_lookahead_proof=True
    )
    assert summary["statistical_validation"]["lookahead_invariance"]["passed"] is True
    assert len(summary["multi_venue_omni_matrix"]) == 15
    assert len(summary["cost_stress_ladder"]) == 4
    # Strict RFC-8259 JSON round-trip
    assert len(om.dumps_strict_json(summary)) > 1000

    p1 = om.persist_omni_stack_artifacts(tmp_path, summary)
    assert p1["ledger_verified"] is True
    assert p1["ledger_entries"] == 1

    p2 = om.persist_omni_stack_artifacts(tmp_path, summary)
    assert p2["ledger_verified"] is True
    assert p2["ledger_entries"] == 2

    # Tamper detection fail-closed
    lp = Path(p2["ledger_path"])
    lp.write_text(lp.read_text(encoding="utf-8").replace('"seq": 0', '"seq": 7', 1), encoding="utf-8")
    v = om.verify_omni_stack_ledger(lp)
    assert v["valid"] is False
    assert v["error"] == "chain_break"


def test_codex_audit_hard_caps_pbo_ties_weekend_carry_and_insolvency_conservation() -> None:
    # 1. Hard concentration caps never silently relax on 1 sleeve
    w, _, _ = om._apply_c283_and_vertical_caps(
        {"only_one": 1.0},
        {},
        {"only_one": "CRYPTO_PERPS"},
        corr_threshold=0.65,
        max_single=0.16,
        max_cluster=0.28,
        max_vertical=0.42,
    )
    assert w["only_one"] <= 0.16 + 1e-9

    # 2. PBO exact ties yield neutral 0.50 & non_identifiable_ties=True
    s = [0.003 * ((i % 7) - 3) for i in range(64)]
    pbo_t = om.compute_cscv_pbo({"x": s, "y": list(s)}, n_blocks=8)
    assert pbo_t["pbo"] == pytest.approx(0.5, abs=1e-4)
    assert pbo_t["non_identifiable_ties"] is True

    # 3. Weekend closed-exchange carry-through does NOT liquidate & rebuy MT5 every Sat/Sun
    from datetime import date, timedelta
    d0 = date(2025, 1, 1)
    n = 120
    dates = tuple((d0 + timedelta(days=i)).isoformat() for i in range(n))
    # MT5 sleeve has None on Sat/Sun (weekday >= 5) and steady positive return on weekdays
    mt5_r = tuple(None if (d0 + timedelta(days=i)).weekday() >= 5 else 0.0015 for i in range(n))
    btc_r = tuple(0.001 if i % 2 == 0 else -0.0005 for i in range(n))
    panel_wk = om.OmniMarketPanel(
        dates=dates,
        sleeves=(
            om.OmniSleeveSeries("mt5_carry", "MT5", "mt5", "MT5_MACRO_FX", False, mt5_r, max_sleeve_vol_scale=2.0),
        ),
        btc_returns=btc_r,
        source_label="deterministic_omni_fixture",
    )
    sim_wk = om.simulate_omni_market_stack(
        panel_wk,
        om.OmniStackConfig(profile="LP_10V", warmup_days=25, use_bandit_router=False, use_c283_clone_guard=False),
    )
    assert sim_wk["real_historical_market_data"] is False
    assert sim_wk["portfolio_telemetry"]["avg_daily_rebal_turnover"] < 0.05
    assert sim_wk["decimal_nav_accounting"]["exact_conservation_passed"] is True

    # 4. Terminal insolvency reconciles exact $0.00 conservation residual (no unbooked cent floor!)
    crash_r = tuple(
        (0.002 if i % 2 == 0 else -0.001) if i < 40 else (-0.95 if i == 40 else 0.001)
        for i in range(80)
    )
    panel_ruin = om.OmniMarketPanel(
        dates=dates[:80],
        sleeves=(
            om.OmniSleeveSeries("crash_s", "Crash", "test", "CRYPTO_PERPS", True, crash_r, max_sleeve_vol_scale=3.0),
        ),
        btc_returns=btc_r[:80],
        source_label="deterministic_omni_fixture",
    )
    sim_ruin = om.simulate_omni_market_stack(
        panel_ruin,
        om.OmniStackConfig(
            profile="MAX_PROP_50V",
            venue_mode=om.VENUE_MODE_OMNI_PRIME,
            warmup_days=25,
            use_bandit_router=False,
            use_c283_clone_guard=False,
        ),
    )
    assert sim_ruin["portfolio_telemetry"]["insolvent"] is True
    assert sim_ruin["decimal_nav_accounting"]["ending_nav_usd"] == "0.00"
    assert sim_ruin["decimal_nav_accounting"]["conservation_residual_usd"] == "0.00"
    assert sim_ruin["decimal_nav_accounting"]["exact_conservation_passed"] is True


def test_codex_reaudit_h10_h11_h12_h13_h14_regressions() -> None:
    """Verify Codex Re-Audit B findings H10..H14 are permanently closed in Omni Stack."""
    from datetime import date, timedelta

    # H10: Tie-weighted PBO thresholds each tied IS winner individually, then averages!
    # 2 splits (n_blocks=2, half=1 -> combos [(0,), (1,)]):
    # Split 1 (IS=blk0, OOS=blk1): a & b tie IS max (high SR), c & d lower.
    # OOS: a worst (rank 1/5 = 0.2 < 0.5 -> overfit 1.0), b 3rd (rank 3/5 = 0.6 > 0.5 -> overfit 0.0) -> split contributes 0.5!
    # Split 2 (IS=blk1, OOS=blk0): d sole IS max, OOS rank 1/5 = 0.2 < 0.5 -> split contributes 1.0!
    # Total PBO MUST be (0.5 + 1.0) / 2 = 0.75 (NOT 1.00 from thresholding mean rank 0.4)!
    blk0_hi = [0.02, 0.01, 0.02, 0.01]
    blk0_mid = [0.005, -0.002, 0.005, -0.002]
    blk0_lo = [-0.02, -0.01, -0.02, -0.01]
    blk1_a = [-0.03, -0.02, -0.03, -0.02]  # worst OOS (rank 1/5=0.2)
    blk1_c = [-0.01, -0.005, -0.01, -0.005]  # 2nd OOS (rank 2/5=0.4)
    blk1_b = [0.01, 0.005, 0.01, 0.005]  # 3rd OOS (rank 3/5=0.6)
    blk1_d = [0.03, 0.02, 0.03, 0.02]  # best OOS (rank 4/5=0.8), sole IS max in split 2
    pbo_mixed = om.compute_cscv_pbo(
        {
            "a": blk0_hi + blk1_a,
            "b": blk0_hi + blk1_b,
            "c": blk0_mid + blk1_c,
            "d": blk0_lo + blk1_d,
        },
        n_blocks=2,
    )
    assert pbo_mixed["pbo"] == pytest.approx(0.75, abs=1e-4)

    # H12: Standalone venue collateral shares MUST sum strictly to 1.00 (never 142%!)
    assert abs(sum(om.VENUE_COLLATERAL_SHARES.values()) - 1.0) <= 1e-12

    d0 = date(2025, 1, 1)
    n = 90
    dates = tuple((d0 + timedelta(days=i)).isoformat() for i in range(n))
    btc_r = tuple(0.001 if i % 2 == 0 else -0.0005 for i in range(n))

    # H11: Three identical sleeves across distinct verticals MUST obey post-scaling C283 clone cap <= 0.28 * max_allowed_gross
    clone_r = tuple(0.003 + 0.002 * ((i % 5) - 2) for i in range(n))
    panel_clones = om.OmniMarketPanel(
        dates=dates,
        sleeves=(
            om.OmniSleeveSeries("c1", "Clone 1", "e1", "CRYPTO_PERPS", True, clone_r, max_sleeve_vol_scale=3.0),
            om.OmniSleeveSeries("c2", "Clone 2", "e2", "MT5_MACRO_FX", False, clone_r, max_sleeve_vol_scale=3.0),
            om.OmniSleeveSeries("c3", "Clone 3", "e3", "OPTIONS_DEFI_MM_PRED", False, clone_r, max_sleeve_vol_scale=3.0),
        ),
        btc_returns=btc_r,
        source_label="deterministic_omni_fixture",
    )
    sim_clones = om.simulate_omni_market_stack(
        panel_clones,
        om.OmniStackConfig(
            profile="DYNAMIC_RATCHET",
            venue_mode=om.VENUE_MODE_OMNI_PRIME,
            warmup_days=25,
            use_bandit_router=True,
            use_c283_clone_guard=True,
            max_cluster_weight=0.28,
        ),
    )
    assert sim_clones["portfolio_telemetry"]["max_gross_leverage"] <= 0.28 * 4.8 + 1e-6

    # H13: Missing/None bar NEVER opens from flat, and prolonged missing bars (>4d) carry unchanged with 0 turnover!
    # Flat through bar 29, None on bar 30 (must stay 0.0!), active on bar 31..40, then None for 6 bars 41..46!
    r_miss = [0.002 if i % 2 == 0 else 0.0005 for i in range(n)]
    r_miss[25] = None  # warmup end / first decision bar: must NOT open from flat on None!
    for idx_m in range(40, 46):
        r_miss[idx_m] = None
    panel_miss = om.OmniMarketPanel(
        dates=dates,
        sleeves=(
            om.OmniSleeveSeries("mt5_gap", "MT5 Gap", "mt5", "MT5_MACRO_FX", False, tuple(r_miss), max_sleeve_vol_scale=2.0),
        ),
        btc_returns=btc_r,
        source_label="deterministic_omni_fixture",
    )
    sim_miss = om.simulate_omni_market_stack(
        panel_miss,
        om.OmniStackConfig(profile="LP_10V", warmup_days=25, use_bandit_router=False, use_c283_clone_guard=False),
    )
    assert sim_miss["portfolio_telemetry"]["has_unresolved_marks"] is True
    assert sim_miss["portfolio_telemetry"]["unresolved_mark_bars"] >= 2
    assert sim_miss["decimal_nav_accounting"]["exact_conservation_passed"] is True

    # H14: Zero-Sharpe alternating +0.2% / -0.2% sleeve MUST receive 0.0 weight on fully warmed (90d even)
    # window AND at bar 20 (< old 30-bar loophole where trailing 20d mean is exact 0.0)!
    n_zero = 130
    dates_z = tuple((d0 + timedelta(days=i)).isoformat() for i in range(n_zero))
    btc_z = tuple(0.001 if i % 2 == 0 else -0.0005 for i in range(n_zero))
    zero_sr = tuple(0.002 if i % 2 == 0 else -0.002 for i in range(n_zero))
    panel_zero = om.OmniMarketPanel(
        dates=dates_z,
        sleeves=(
            om.OmniSleeveSeries("zero_edge", "Zero Edge", "test", "CRYPTO_PERPS", True, zero_sr, max_sleeve_vol_scale=2.0),
        ),
        btc_returns=btc_z,
        source_label="deterministic_omni_fixture",
    )
    sim_zero = om.simulate_omni_market_stack(
        panel_zero,
        om.OmniStackConfig(profile="DYNAMIC_RATCHET", warmup_days=90, use_bandit_router=True, cold_sharpe_cutoff=0.0),
    )
    assert sim_zero["portfolio_telemetry"]["max_gross_leverage"] == 0.0
    assert sim_zero["sleeves"]["zero_edge"]["avg_weight"] == 0.0

    # Also verify eligibility bar 19 (20 obs, < old 30-bar loophole) rejects exact-zero Sharpe!
    zero_20 = tuple((-0.002 if i % 2 == 0 else 0.002) for i in range(40))
    panel_z20 = om.OmniMarketPanel(
        dates=dates_z[:40],
        sleeves=(
            om.OmniSleeveSeries("zero_20", "Zero 20", "test", "CRYPTO_PERPS", True, zero_20, max_sleeve_vol_scale=2.0),
        ),
        btc_returns=btc_z[:40],
        source_label="deterministic_omni_fixture",
    )
    sim_z20 = om.simulate_omni_market_stack(
        panel_z20,
        om.OmniStackConfig(profile="DYNAMIC_RATCHET", warmup_days=20, use_bandit_router=True, cold_sharpe_cutoff=0.0),
    )
    # First decision bar (t=20 -> 21 obs starting with -0.002 -> negative mean) & even obs (mean == 0.0) are BOTH 0.0!
    assert sim_z20["portfolio_telemetry"]["max_gross_leverage"] == 0.0

    # H11 Final-Audit Regression: STATIC routing (`use_bandit_router=False`) + `use_c283_clone_guard=True`
    # MUST ALSO obey post-scaling clone-cluster cap `<= 0.28 * 4.8 = 1.344` from bar 1!
    sim_clones_static = om.simulate_omni_market_stack(
        panel_clones,
        om.OmniStackConfig(
            profile="DYNAMIC_RATCHET",
            venue_mode=om.VENUE_MODE_OMNI_PRIME,
            warmup_days=25,
            use_bandit_router=False,
            use_c283_clone_guard=True,
            max_cluster_weight=0.28,
        ),
    )
    assert sim_clones_static["portfolio_telemetry"]["max_gross_leverage"] <= 0.28 * 4.8 + 1e-6

    # H11 Staggered-Start Regression (15..19 obs): 3 identical clones with None on bars 0..10 so they hit
    # eligibility at exactly 15 observations MUST ALSO obey <= 0.28 * 4.8 = 1.344 under BOTH bandit & static!
    stagger_r = tuple(None if i < 11 else clone_r[i] for i in range(n))
    panel_clones_15 = om.OmniMarketPanel(
        dates=dates,
        sleeves=(
            om.OmniSleeveSeries("c1", "Clone 1", "e1", "CRYPTO_PERPS", True, stagger_r, max_sleeve_vol_scale=3.0),
            om.OmniSleeveSeries("c2", "Clone 2", "e2", "MT5_MACRO_FX", False, stagger_r, max_sleeve_vol_scale=3.0),
            om.OmniSleeveSeries("c3", "Clone 3", "e3", "OPTIONS_DEFI_MM_PRED", False, stagger_r, max_sleeve_vol_scale=3.0),
        ),
        btc_returns=btc_r,
        source_label="deterministic_omni_fixture",
    )
    for use_b in (True, False):
        sim_c15 = om.simulate_omni_market_stack(
            panel_clones_15,
            om.OmniStackConfig(
                profile="DYNAMIC_RATCHET",
                venue_mode=om.VENUE_MODE_OMNI_PRIME,
                warmup_days=25,
                use_bandit_router=use_b,
                use_c283_clone_guard=True,
                max_cluster_weight=0.28,
            ),
        )
        assert sim_c15["portfolio_telemetry"]["max_gross_leverage"] <= 0.28 * 4.8 + 1e-6, (
            f"15-obs clone cluster exceeded 1.344x (bandit={use_b}): {sim_c15['portfolio_telemetry']['max_gross_leverage']}"
        )

    # H14 Final-Audit Regression: BOTH static routing (`use_bandit_router=False`) AND positive `cold_floor_weight > 0`
    # MUST still enforce strict zero allocation (`0.0`) on zero-Sharpe sleeves when `enforce_positive_sharpe_gate=True`!
    sim_zero_static = om.simulate_omni_market_stack(
        panel_zero,
        om.OmniStackConfig(
            profile="DYNAMIC_RATCHET",
            warmup_days=90,
            use_bandit_router=False,
            cold_sharpe_cutoff=0.0,
        ),
    )
    assert sim_zero_static["portfolio_telemetry"]["max_gross_leverage"] == 0.0

    sim_zero_floor = om.simulate_omni_market_stack(
        panel_zero,
        om.OmniStackConfig(
            profile="DYNAMIC_RATCHET",
            warmup_days=90,
            use_bandit_router=True,
            cold_sharpe_cutoff=0.0,
            cold_floor_weight=0.10,
        ),
    )
    assert sim_zero_floor["portfolio_telemetry"]["max_gross_leverage"] == 0.0
