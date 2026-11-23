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
