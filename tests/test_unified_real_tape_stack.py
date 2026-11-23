"""Institutional offline verification suite for apex/fund/unified_real_tape_stack.py."""
from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path
import pytest

from apex.fund import unified_real_tape_stack as urts


@pytest.fixture(scope="module")
def fixture_panel() -> urts.RealMarketPanel:
    return urts.build_deterministic_fixture_panel(n_days=140, n_coins=36, seed=20261123)


def test_constitutional_safety_flags() -> None:
    assert urts.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert urts.LIVE_ORDER_CAPABLE is False
    assert urts.FEE_SCHEDULE_VERIFIED is False


def test_mainnet_path_guard_blocks_windows_and_posix(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="FAIL_CLOSED_MAINNET_GUARD"):
        urts._assert_not_state_mainnet(tmp_path / "state" / "mainnet" / "book.json")
    with pytest.raises(ValueError, match="FAIL_CLOSED_MAINNET_GUARD"):
        urts._assert_not_state_mainnet(Path(r"C:\repo\state\mainnet\unified.json"))
    with pytest.raises(ValueError, match="FAIL_CLOSED_MAINNET_GUARD"):
        urts._assert_not_state_mainnet(Path("state/paper/../mainnet/book.json"))
    # Safe paper path passes
    urts._assert_not_state_mainnet(tmp_path / "state" / "paper" / "unified_real_stack")


def test_strict_json_rejects_nan_and_inf_and_normalizes_neg_zero() -> None:
    with pytest.raises(ValueError):
        urts.dumps_strict_json({"x": float("nan")})
    with pytest.raises(ValueError):
        urts.dumps_strict_json({"x": float("inf")})
    raw = urts.dumps_strict_json({"z": -0.0, "d": Decimal("12.34")})
    parsed = json.loads(raw)
    assert parsed["z"] == 0.0
    assert parsed["d"] == "12.34"


def test_lookahead_shuffling_invariance_bit_for_bit(fixture_panel: urts.RealMarketPanel) -> None:
    proof = urts.verify_lookahead_invariance(
        fixture_panel,
        urts.UnifiedStackConfig(
            profile="DYNAMIC_RATCHET",
            venue_mode=urts.VENUE_MODE_ALL_SEPARATE,
            max_coins=30,
        ),
        cutoff_idx=90,
    )
    assert proof["passed"] is True
    assert proof["mismatches"] == 0
    assert proof["prefix_bars_checked"] >= 50
    assert proof["base_prefix_sha256_16"] == proof["mutated_prefix_sha256_16"]


def test_exact_decimal_conservation_and_svi_put_discipline(fixture_panel: urts.RealMarketPanel) -> None:
    sim = urts.simulate_unified_real_tape_stack(
        fixture_panel,
        urts.UnifiedStackConfig(
            profile="DYNAMIC_RATCHET",
            venue_mode=urts.VENUE_MODE_ALL_SEPARATE,
            max_coins=36,
            starting_capital_usd=Decimal("200000.00"),
        ),
    )
    acc = sim["decimal_nav_accounting"]
    assert acc["exact_conservation_passed"] is True
    assert acc["conservation_residual_usd"] == "0.00"
    assert sim["live_order_capable"] is False
    assert sim["fee_schedule_verified"] is False
    svi = sim["svi_put_discipline"]
    assert svi["principal_borrowed_usd"] == "0.00"
    assert svi["within_25pct_surplus_cap"] is True
    assert svi["surplus_utilization_ratio"] <= 0.25 + 1e-9


def test_hl_only_disables_cross_venue_funding_while_all_exchanges_enables_it(
    fixture_panel: urts.RealMarketPanel,
) -> None:
    hl_sim = urts.simulate_unified_real_tape_stack(
        fixture_panel,
        urts.UnifiedStackConfig(
            profile="BALANCED_20V",
            venue_mode=urts.VENUE_MODE_HL_ONLY,
            max_coins=36,
        ),
    )
    all_sim = urts.simulate_unified_real_tape_stack(
        fixture_panel,
        urts.UnifiedStackConfig(
            profile="BALANCED_20V",
            venue_mode=urts.VENUE_MODE_ALL_SEPARATE,
            max_coins=36,
        ),
    )
    assert hl_sim["pillars"]["cross_venue_hl_bn_funding"]["avg_weight"] == 0.0
    assert hl_sim["decimal_nav_accounting"]["cross_venue_funding_pnl_usd"] == "0.00"
    assert all_sim["pillars"]["cross_venue_hl_bn_funding"]["avg_weight"] > 0.0
    assert all_sim["avg_active_coins"] >= hl_sim["avg_active_coins"]


def test_central_book_netting_reduces_turnover_and_saves_fees(
    fixture_panel: urts.RealMarketPanel,
) -> None:
    sim = urts.simulate_unified_real_tape_stack(
        fixture_panel,
        urts.UnifiedStackConfig(
            profile="PROP_35V",
            venue_mode=urts.VENUE_MODE_ALL_SEPARATE,
            max_coins=36,
        ),
    )
    tel = sim["portfolio_telemetry"]
    acc = sim["decimal_nav_accounting"]
    assert tel["central_book_turnover_reduction_pct"] > 0.0
    assert Decimal(acc["central_book_netting_savings_usd"]) >= Decimal("0.00")
    assert Decimal(acc["exec_cost_usd"]) <= Decimal(acc["unnetted_exec_cost_usd"])


def test_c283_clone_guard_and_meucci_enb_bounds() -> None:
    # Two perfectly identical return streams should be clustered & capped
    s1 = [0.01 * ((i % 5) - 2) for i in range(60)]
    s2 = [x for x in s1]
    s3 = [-0.01 * (((i * 3) % 7) - 3) for i in range(60)]
    hist = {
        "xsec_funding_carry": s1,
        "bayes_trend_expanded": s2,
        "kalman_ecosystem_pairs": s3,
    }
    raw = {
        "xsec_funding_carry": 0.45,
        "bayes_trend_expanded": 0.45,
        "kalman_ecosystem_pairs": 0.10,
    }
    w, corr, n_merged = urts._apply_c283_clone_guard_causal(
        raw, hist, corr_threshold=0.70, max_single=0.35, max_cluster=0.55
    )
    assert n_merged == 1
    assert w["xsec_funding_carry"] + w["bayes_trend_expanded"] <= 0.55 + 1e-6
    assert max(w.values()) <= 0.35 + 1e-9
    # Infeasible 0.10 excess above hard cluster (0.55) + single (0.35) caps stays strictly idle!
    assert sum(w.values()) == pytest.approx(0.90, abs=1e-6)
    enb = urts.compute_meucci_enb(w, corr)
    assert enb >= 1.5


def test_hip3_corporate_action_split_guard_quarantines_jump(
    fixture_panel: urts.RealMarketPanel,
) -> None:
    # Inject a 4:1 unadjusted split (-75% single-bar jump) into xyz_NVDA
    hc = dict(fixture_panel.hip3_close)
    nvda = list(hc["xyz_NVDA"])
    nvda[75] = nvda[74] * 0.25
    for i in range(76, len(nvda)):
        nvda[i] = nvda[i] * 0.25
    hc["xyz_NVDA"] = tuple(nvda)
    split_panel = urts.RealMarketPanel(
        dates=fixture_panel.dates,
        coins=fixture_panel.coins,
        close=fixture_panel.close,
        qvol=fixture_panel.qvol,
        bn_funding=fixture_panel.bn_funding,
        hl_funding=fixture_panel.hl_funding,
        hl_premium=fixture_panel.hl_premium,
        session_ret_us=fixture_panel.session_ret_us,
        session_up_frac=fixture_panel.session_up_frac,
        session_skew=fixture_panel.session_skew,
        ml_score=fixture_panel.ml_score,
        hip3_coins=fixture_panel.hip3_coins,
        hip3_close=hc,
        btc_bvol=fixture_panel.btc_bvol,
        eth_bvol=fixture_panel.eth_bvol,
        hl_listed_coins=fixture_panel.hl_listed_coins,
    )
    sim = urts.simulate_unified_real_tape_stack(split_panel)
    assert sim["portfolio_telemetry"]["hip3_split_guards_triggered"] >= 1
    assert sim["decimal_nav_accounting"]["exact_conservation_passed"] is True


def test_cost_stress_monotonic_and_live_haircut(fixture_panel: urts.RealMarketPanel) -> None:
    s1 = urts.simulate_unified_real_tape_stack(
        fixture_panel, urts.UnifiedStackConfig(cost_mult=1.0, max_coins=24)
    )
    s3 = urts.simulate_unified_real_tape_stack(
        fixture_panel, urts.UnifiedStackConfig(cost_mult=3.0, max_coins=24)
    )
    assert Decimal(s3["decimal_nav_accounting"]["exec_cost_usd"]) >= Decimal(
        s1["decimal_nav_accounting"]["exec_cost_usd"]
    )
    sh = urts.simulate_unified_real_tape_stack(
        fixture_panel, urts.UnifiedStackConfig(live_haircut_mult=0.70, max_coins=24)
    )
    assert sh["decimal_nav_accounting"]["exact_conservation_passed"] is True


def test_complete_study_and_tamper_evident_ledger_persistence(
    fixture_panel: urts.RealMarketPanel, tmp_path: Path
) -> None:
    summary = urts.run_complete_real_tape_study(
        fixture_panel, starting_capital_usd=Decimal("200000.00"), run_lookahead_proof=True
    )
    # Strict RFC-8259 JSON round-trip
    raw = urts.dumps_strict_json(summary)
    assert len(raw) > 500
    assert summary["statistical_validation"]["lookahead_invariance"]["passed"] is True
    assert len(summary["universe_breadth_sweep"]) == 4
    assert len(summary["multi_exchange_matrix"]) == 15

    info1 = urts.persist_unified_stack_artifacts(tmp_path, summary)
    assert info1["ledger_verified"] is True
    assert info1["ledger_entries"] == 1

    info2 = urts.persist_unified_stack_artifacts(tmp_path, summary)
    assert info2["ledger_verified"] is True
    assert info2["ledger_entries"] == 2

    # Tampering with ledger breaks verification (fail-closed!)
    lp = Path(info2["ledger_path"])
    txt = lp.read_text(encoding="utf-8")
    lp.write_text(txt.replace('"seq": 0', '"seq": 99', 1), encoding="utf-8")
    v = urts.verify_unified_stack_ledger(lp)
    assert v["valid"] is False
    assert v["error"] == "chain_break"


def test_codex_audit_hard_caps_pbo_ties_fixture_provenance_and_insolvency(
    fixture_panel: urts.RealMarketPanel,
) -> None:
    # 1. Hard concentration caps never silently relax when breadth is 1
    w, _, _ = urts._apply_c283_clone_guard_causal(
        {"xsec_funding_carry": 1.0}, {}, corr_threshold=0.70, max_single=0.24, max_cluster=0.38
    )
    assert w["xsec_funding_carry"] <= 0.24 + 1e-9
    assert sum(w.values()) <= 0.24 + 1e-9

    # 2. PBO exact-tie handling is order-invariant (0.50 neutral, NOT 1.0!)
    s = [0.002 * ((i % 5) - 2) for i in range(64)]
    pbo_tie = urts.compute_cscv_pbo({"a": s, "b": list(s)}, n_blocks=8)
    assert pbo_tie["pbo"] == pytest.approx(0.5, abs=1e-4)
    assert pbo_tie["non_identifiable_ties"] is True

    # 3. Fixture provenance honestly sets real_historical_market_data=False
    sim = urts.simulate_unified_real_tape_stack(fixture_panel, urts.UnifiedStackConfig(max_coins=24))
    assert sim["real_historical_market_data"] is False
    assert sim["decimal_nav_accounting"]["exact_conservation_passed"] is True
    assert sim["decimal_nav_accounting"]["conservation_residual_usd"] == "0.00"

    # 4. Post-insolvency bars MUST NOT crash and MUST keep pillar_unit_net_returns aligned with daily_dates
    sim_ins = urts.simulate_unified_real_tape_stack(
        fixture_panel,
        urts.UnifiedStackConfig(max_coins=24, starting_capital_usd=Decimal("0.001")),
    )
    n_d = len(sim_ins["daily_dates"])
    for p_id in urts.PILLAR_IDS:
        assert len(sim_ins["pillar_unit_net_returns"][p_id]) == n_d
    assert sim_ins["decimal_nav_accounting"]["exact_conservation_passed"] is True
