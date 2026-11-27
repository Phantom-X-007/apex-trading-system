"""Comprehensive test suite for apex/zero_cap_meta_orchestrator.py (Wave 15-D, Lane A)."""
from __future__ import annotations

import ast
import copy
import json
import re
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

import apex.zero_cap_meta_orchestrator as mod
from apex.replay_harness import prove_causality as harness_prove_causality
from apex.zero_cap_meta_orchestrator import (
    BREAKER_HALT_CHAIN_1H,
    BREAKER_HALT_HARD_SAFETY,
    BREAKER_HALT_PORTFOLIO_24H,
    BREAKER_RUNNING,
    BREAKER_WARN,
    BUDGET_TIER_PRESETS,
    COLLATERAL_BUDGET_USD,
    DECISION_HOLD_AND_TUNE,
    DECISION_KEEP_AND_SCALE,
    DECISION_PAUSE_AND_ROTATE,
    DECISION_WATCH_PASSIVE,
    DEFAULT_QUEUED_VENUES,
    DEFAULT_ZERO_CAP_FLEET,
    EXECUTION_MODE,
    GLOBAL_STATE_HALT_PORTFOLIO,
    GLOBAL_STATE_PARTIAL_HALT,
    GLOBAL_STATE_RUNNING,
    LIVE_ORDER_CAPABLE,
    MIN_CRASH_SURGE_MULTIPLIER,
    PAPER_SHADOW_ONLY,
    SAMPLE_NOW_MS,
    SCHEMA,
    STATUS_AMBIGUOUS_SEND,
    STATUS_LANDED_PROFIT,
    STATUS_NONCE_COLLISION,
    STATUS_REVERTED_COMPETED,
    STATUS_TIMEOUT_STUCK,
    THREE_PLANE_ISOLATED,
    TIER_FULL_FLEET,
    TIER_MONDAY_SOLO,
    TIER_WEEK2_MULTICHAIN,
    Discipline14dConfig,
    GlobalRevertBreakerConfig,
    MetaOrchestratorError,
    RevertGasEvent,
    StaleTelemetryError,
    ThreePlaneIsolationError,
    Venue14dPerformance,
    VenueBudgetSpec,
    allocate_zero_cap_fleet,
    build_offline_sample_frames,
    build_offline_sample_inputs,
    check_global_revert_breaker,
    evaluate_14d_venue_discipline,
    main,
    meta_orchestrator_causal_series,
    prove_causality,
    run_meta_orchestrator,
    scrub_text,
    verify_meta_report,
)

D = Decimal


# ---------------------------------------------------------------------------
# 1. Lane A purity, module constants, canonical 7-system catalog & scrubbing
# ---------------------------------------------------------------------------


def test_module_lane_a_and_zero_collateral_constants():
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert THREE_PLANE_ISOLATED is True
    assert COLLATERAL_BUDGET_USD == D("0")
    assert SCHEMA == "apex.zero_cap_meta_orchestrator.v1"
    assert MIN_CRASH_SURGE_MULTIPLIER == D("3")


def test_no_live_network_wallet_or_wallclock_imports():
    src = Path(mod.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden = {
        "apex.live", "requests", "urllib", "http", "socket", "aiohttp", "httpx",
        "websockets", "web3", "eth_account", "ccxt", "hyperliquid", "solana",
        "solders", "ecdsa", "eth_keys", "mnemonic", "time", "datetime", "subprocess",
        "pickle", "marshal", "yaml",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert alias.name not in forbidden and root not in forbidden
                assert not alias.name.startswith("apex.live")
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".")[0]
            assert node.module not in forbidden and root not in forbidden
            assert not node.module.startswith("apex.live")


def test_default_fleet_covers_all_seven_canonical_zero_cap_systems():
    by_id = {v.venue_id: v for v in DEFAULT_ZERO_CAP_FLEET}
    expected = {"hyperevm", "avalanche", "xlayer", "flare", "plasma", "sui_ptb", "quiet_day_suite"}
    assert set(by_id) == expected

    assert by_id["hyperevm"].gas_token == "HYPE"
    assert set(by_id["hyperevm"].protocols) >= {"DEX_Arb", "WOOFi", "Morpho", "HyperLend", "Felix"}

    assert by_id["avalanche"].gas_token == "AVAX"
    assert set(by_id["avalanche"].protocols) >= {"PGA_Arb", "Aave_V3"}

    assert by_id["xlayer"].gas_token == "OKB"
    assert set(by_id["xlayer"].protocols) >= {"Morpho_0bp", "Aave_V3", "UniV3"}

    assert by_id["flare"].gas_token == "FLR"
    assert set(by_id["flare"].protocols) >= {"FTSOv2_Morpho", "SparkDEX", "Enosys"}

    assert by_id["plasma"].gas_token == "XPL"
    assert by_id["plasma"].is_crash_watchdog is True
    assert by_id["plasma"].monthly_infra_usd <= D("90.00")

    assert by_id["sui_ptb"].gas_token == "SUI"
    assert by_id["sui_ptb"].chain_family == "NON_EVM"
    assert set(by_id["sui_ptb"].protocols) >= {
        "DeepBook_V3_0bp", "Current", "Suilend", "NAVI", "Bucket_V2", "Instant_Unstake_LSTs"
    }

    assert by_id["quiet_day_suite"].gas_token == "ETH/ARB"
    assert set(by_id["quiet_day_suite"].protocols) >= {
        "Curve_LlamaLend", "Avantis_Base", "Euler_FeeFlow", "Pendle_V2", "Compound_V3_Absorption"
    }

    for v in DEFAULT_ZERO_CAP_FLEET:
        assert v.collateral_required_usd == D("0")


def test_scrub_text_redacts_addresses_hashes_urls_tokens_and_host_paths():
    addr = "0x" + "ab" * 20
    txh = "0x" + "cd" * 32
    raw = (
        f"addr={addr} hash={txh} rpc=https://rpc.example.io/v2/my_secret_token_999 "
        "auth=Bearer supersecrettoken1234 key=sk-live-1234567890abcdef "
        r"win=C:\Users\Trader\apex\out.json unc=\\fileserver\share\key.txt "
        "posix=/home/trader/secrets/file.json tilde=~/private/out.json"
    )
    cleaned = scrub_text(raw)
    for leaked in (
        addr, txh, "my_secret_token_999", "supersecrettoken1234", "1234567890abcdef",
        r"C:\Users\Trader", r"\\fileserver\share", "/home/trader", "~/private",
    ):
        assert leaked not in cleaned
    assert "[redacted]-" in cleaned
    assert "[redacted64]-" in cleaned
    assert "[redacted-url]" in cleaned
    assert "[redacted-path]" in cleaned


@pytest.mark.parametrize(
    "forbidden_key",
    [
        "private_key",
        "api_key",
        "mnemonic",
        "customer_id",
        "customer_email",
        "secret",
        "solverKey",
        "wallet_key",
    ],
)
def test_three_plane_isolation_refuses_forbidden_keys(forbidden_key):
    with pytest.raises(ThreePlaneIsolationError):
        allocate_zero_cap_fleet(
            D("500"),
            [{"venue_id": "v1", forbidden_key: "blocked"}],
        )
    with pytest.raises(ThreePlaneIsolationError):
        evaluate_14d_venue_discipline(
            [{"venue_id": "v1", forbidden_key: "blocked"}],
            now_ms=SAMPLE_NOW_MS,
        )
    with pytest.raises(ThreePlaneIsolationError):
        check_global_revert_breaker(
            [{"event_id": "e1", forbidden_key: "blocked"}],
            now_ms=SAMPLE_NOW_MS,
        )


# ---------------------------------------------------------------------------
# 2. Capability 1: Multi-Chain Zero-Capital Gas-Float & Infra Optimizer
# ---------------------------------------------------------------------------


def test_tier_200_monday_solo_selects_hyperevm_with_exact_conservation():
    preset = BUDGET_TIER_PRESETS[TIER_MONDAY_SOLO]
    res = allocate_zero_cap_fleet(
        preset["total_budget_usd"],
        max_launch_wave=preset["max_launch_wave"],
        mandatory_venue_ids=preset["mandatory_venue_ids"],
        tier_label=TIER_MONDAY_SOLO,
    )
    assert res.total_budget_usd == D("200.00")
    assert res.collateral_budget_usd == D("0")
    assert [a.venue_id for a in res.funded_venues] == ["hyperevm"]
    hevm = res.funded_venues[0]
    assert hevm.allocated_infra_usd == D("70.00")
    assert hevm.allocated_gas_usd == D("90.00")
    assert hevm.gas_surge_multiple == D("3")
    assert hevm.crash_surge_reserve_usd == D("60.00")
    assert hevm.gas_tokens_allocated == D("90.00") / D("25.00")
    assert hevm.crash_day_reserve_ok is True
    assert res.allocated_infra_usd == D("70.00")
    assert res.allocated_gas_usd == D("90.00")
    assert res.unallocated_reserve_usd == D("40.00")
    assert res.allocated_infra_usd + res.allocated_gas_usd + res.unallocated_reserve_usd == D("200.00")
    assert res.all_crash_reserves_ok is True
    assert res.conservation_ok is True


def test_tier_500_week2_multichain_exact_conservation_and_crash_reserves():
    preset = BUDGET_TIER_PRESETS[TIER_WEEK2_MULTICHAIN]
    res = allocate_zero_cap_fleet(
        preset["total_budget_usd"],
        max_launch_wave=preset["max_launch_wave"],
        mandatory_venue_ids=preset["mandatory_venue_ids"],
        tier_label=TIER_WEEK2_MULTICHAIN,
    )
    assert res.total_budget_usd == D("500.00")
    funded_ids = {a.venue_id for a in res.funded_venues}
    assert "hyperevm" in funded_ids
    assert len(funded_ids) >= 3
    # Wave-3 venues (plasma, quiet_day_suite) deferred beyond wave 2
    assert "plasma" not in funded_ids
    assert "quiet_day_suite" not in funded_ids
    for alloc in res.funded_venues:
        assert alloc.collateral_allocated_usd == D("0")
        assert alloc.crash_day_reserve_ok is True
        assert alloc.gas_surge_multiple is not None and alloc.gas_surge_multiple >= D("3")
    assert res.allocated_infra_usd + res.allocated_gas_usd + res.unallocated_reserve_usd == D("500.00")
    assert res.conservation_ok is True
    assert res.all_crash_reserves_ok is True


def test_tier_1000_full_fleet_activates_all_seven_systems_exact_conservation():
    preset = BUDGET_TIER_PRESETS[TIER_FULL_FLEET]
    res = allocate_zero_cap_fleet(
        preset["total_budget_usd"],
        max_launch_wave=preset["max_launch_wave"],
        mandatory_venue_ids=preset["mandatory_venue_ids"],
        tier_label=TIER_FULL_FLEET,
    )
    assert res.total_budget_usd == D("1000.00")
    assert len(res.funded_venues) == 7
    assert {a.venue_id for a in res.funded_venues} == {v.venue_id for v in DEFAULT_ZERO_CAP_FLEET}
    assert res.allocated_infra_usd == D("630.00")
    assert res.allocated_gas_usd == D("297.00")
    assert res.unallocated_reserve_usd == D("73.00")
    assert res.allocated_infra_usd + res.allocated_gas_usd + res.unallocated_reserve_usd == D("1000.00")
    assert res.all_crash_reserves_ok is True
    assert res.conservation_ok is True
    for alloc in res.funded_venues:
        assert alloc.gas_surge_multiple is not None and alloc.gas_surge_multiple >= D("3")


@pytest.mark.parametrize(
    "budget_str",
    ["0", "50", "160", "200", "333.33", "500", "750.50", "1000", "2500.123456789012345"],
)
def test_exact_usd_conservation_across_arbitrary_budgets(budget_str):
    budget = D(budget_str)
    res = allocate_zero_cap_fleet(budget)
    assert res.allocated_infra_usd >= D("0")
    assert res.allocated_gas_usd >= D("0")
    assert res.unallocated_reserve_usd >= D("0")
    assert res.allocated_infra_usd + res.allocated_gas_usd + res.unallocated_reserve_usd == budget
    assert sum((a.allocated_infra_usd for a in res.funded_venues), D("0")) == res.allocated_infra_usd
    assert sum((a.allocated_gas_usd for a in res.funded_venues), D("0")) == res.allocated_gas_usd
    assert sum((a.total_allocated_usd for a in res.funded_venues), D("0")) == res.total_allocated_usd
    assert res.conservation_ok is True
    assert res.all_crash_reserves_ok is True


def test_crash_surge_reserve_overrides_undersized_min_gas_float():
    v = VenueBudgetSpec(
        venue_id="undersized_gas",
        chain="hyperevm",
        chain_family="EVM",
        gas_token="HYPE",
        gas_token_price_usd=D("25"),
        protocols=("Morpho",),
        monthly_infra_usd=D("50"),
        normal_daily_gas_usd=D("20"),
        min_gas_float_usd=D("10"),  # below 3x ($60)!
        expected_daily_net_usd=D("80"),
        is_liquidation_chain=True,
    )
    res = allocate_zero_cap_fleet(D("200"), [v])
    alloc = res.funded_venues[0]
    assert alloc.allocated_gas_usd == D("60")
    assert alloc.required_crash_surge_gas_usd == D("60")
    assert alloc.gas_surge_multiple == D("3")
    assert alloc.crash_day_reserve_ok is True
    assert res.unallocated_reserve_usd == D("90")


def test_crash_surge_reserve_respects_higher_min_gas_float():
    v = VenueBudgetSpec(
        venue_id="extra_gas_buffer",
        chain="hyperevm",
        chain_family="EVM",
        gas_token="HYPE",
        gas_token_price_usd=D("25"),
        protocols=("Morpho",),
        monthly_infra_usd=D("50"),
        normal_daily_gas_usd=D("20"),
        min_gas_float_usd=D("100"),  # 5x normal daily gas
        expected_daily_net_usd=D("80"),
        is_liquidation_chain=True,
    )
    res = allocate_zero_cap_fleet(D("200"), [v])
    alloc = res.funded_venues[0]
    assert alloc.allocated_gas_usd == D("100")
    assert alloc.gas_surge_multiple == D("5")
    assert alloc.crash_day_reserve_ok is True
    assert res.unallocated_reserve_usd == D("50")


@pytest.mark.parametrize("mult", ["3.5", "4", "5"])
def test_higher_crash_surge_multiplier_scales_required_gas(mult):
    m = D(mult)
    res = allocate_zero_cap_fleet(D("1500"), crash_surge_multiplier=m)
    assert res.crash_surge_multiplier == m
    for alloc in res.funded_venues:
        if alloc.is_liquidation_chain and alloc.normal_daily_gas_usd > 0:
            assert alloc.allocated_gas_usd >= alloc.normal_daily_gas_usd * m
            assert alloc.gas_surge_multiple >= m
    assert res.allocated_infra_usd + res.allocated_gas_usd + res.unallocated_reserve_usd == D("1500")


@pytest.mark.parametrize("bad_mult", ["0", "1", "2", "2.999999", "-3"])
def test_crash_surge_multiplier_below_3x_fails_closed(bad_mult):
    with pytest.raises(MetaOrchestratorError, match="crash_surge_multiplier"):
        allocate_zero_cap_fleet(D("500"), crash_surge_multiplier=D(bad_mult))


def test_zero_gas_liquidation_chain_handles_zero_daily_gas_safely():
    plasma_zero = VenueBudgetSpec(
        venue_id="plasma_pure_zero_gas",
        chain="plasma",
        chain_family="EVM",
        gas_token="XPL",
        gas_token_price_usd=D("0.50"),
        protocols=("Aave_V3_425M",),
        monthly_infra_usd=D("60"),
        normal_daily_gas_usd=D("0"),
        min_gas_float_usd=D("5"),
        expected_daily_net_usd=D("2"),
        crash_day_ev_usd=D("5500"),
        is_liquidation_chain=True,
        is_crash_watchdog=True,
        is_zero_gas_chain=True,
    )
    res = allocate_zero_cap_fleet(D("100"), [plasma_zero])
    alloc = res.funded_venues[0]
    assert alloc.allocated_gas_usd == D("5")
    assert alloc.gas_surge_multiple is None
    assert alloc.crash_day_reserve_ok is True
    assert res.unallocated_reserve_usd == D("35")


def test_non_zero_gas_liquidation_chain_requires_positive_daily_gas():
    with pytest.raises(MetaOrchestratorError, match="normal_daily_gas_usd"):
        VenueBudgetSpec(
            venue_id="bad_liq",
            chain="hyperevm",
            chain_family="EVM",
            gas_token="HYPE",
            gas_token_price_usd=D("25"),
            protocols=("Morpho",),
            monthly_infra_usd=D("50"),
            normal_daily_gas_usd=D("0"),
            expected_daily_net_usd=D("50"),
            is_liquidation_chain=True,
            is_zero_gas_chain=False,
        )


def test_non_liquidation_chain_only_needs_1x_daily_gas():
    v = VenueBudgetSpec(
        venue_id="arb_only",
        chain="arbitrum",
        chain_family="EVM",
        gas_token="ETH",
        gas_token_price_usd=D("3000"),
        protocols=("Curve_Arb",),
        monthly_infra_usd=D("40"),
        normal_daily_gas_usd=D("10"),
        expected_daily_net_usd=D("30"),
        is_liquidation_chain=False,
    )
    res = allocate_zero_cap_fleet(D("100"), [v])
    alloc = res.funded_venues[0]
    assert alloc.allocated_gas_usd == D("10")
    assert alloc.gas_surge_multiple == D("1")
    assert alloc.crash_day_reserve_ok is True
    assert res.unallocated_reserve_usd == D("50")


def test_zero_collateral_only_rejects_funded_collateral_venues():
    v_zero = VenueBudgetSpec(
        venue_id="zero_cap",
        chain="hyperevm",
        chain_family="EVM",
        gas_token="HYPE",
        gas_token_price_usd=D("25"),
        protocols=("Morpho",),
        monthly_infra_usd=D("50"),
        normal_daily_gas_usd=D("10"),
        expected_daily_net_usd=D("40"),
        collateral_required_usd=D("0"),
    )
    v_collat = VenueBudgetSpec(
        venue_id="cow_bond_500k",
        chain="ethereum",
        chain_family="EVM",
        gas_token="ETH",
        gas_token_price_usd=D("3200"),
        protocols=("CoW_Solver",),
        monthly_infra_usd=D("50"),
        normal_daily_gas_usd=D("10"),
        expected_daily_net_usd=D("500"),
        collateral_required_usd=D("500000"),
    )
    res = allocate_zero_cap_fleet(D("500"), [v_zero, v_collat], zero_collateral_only=True)
    assert [a.venue_id for a in res.funded_venues] == ["zero_cap"]
    assert ("cow_bond_500k", "NON_ZERO_COLLATERAL_REJECTED") in res.unfunded_venues


def test_mandatory_non_zero_collateral_venue_fails_closed():
    v_collat = VenueBudgetSpec(
        venue_id="bonded",
        chain="ethereum",
        chain_family="EVM",
        gas_token="ETH",
        gas_token_price_usd=D("3200"),
        protocols=("Solver",),
        monthly_infra_usd=D("50"),
        normal_daily_gas_usd=D("10"),
        expected_daily_net_usd=D("100"),
        collateral_required_usd=D("1000"),
    )
    with pytest.raises(MetaOrchestratorError, match="zero_collateral_only"):
        allocate_zero_cap_fleet(D("500"), [v_collat], mandatory_venue_ids=("bonded",))


def test_exact_branch_and_bound_knapsack_beats_greedy_ratio():
    # Classic 0/1 knapsack where greedy-by-ratio picks A (cost 60, EV 66 -> ratio 1.10)
    # leaving 40 unused (total EV = 66), while exact B&B picks B + C (cost 50+50=100, EV 52+52=104)!
    a = VenueBudgetSpec(
        venue_id="item_a", chain="c1", chain_family="EVM", gas_token="T1",
        gas_token_price_usd=D("1"), protocols=("P",), monthly_infra_usd=D("30"),
        normal_daily_gas_usd=D("10"), expected_daily_net_usd=D("66"), crash_day_ev_usd=D("0"),
    )
    b = VenueBudgetSpec(
        venue_id="item_b", chain="c2", chain_family="EVM", gas_token="T2",
        gas_token_price_usd=D("1"), protocols=("P",), monthly_infra_usd=D("20"),
        normal_daily_gas_usd=D("10"), expected_daily_net_usd=D("52"), crash_day_ev_usd=D("0"),
    )
    c = VenueBudgetSpec(
        venue_id="item_c", chain="c3", chain_family="EVM", gas_token="T3",
        gas_token_price_usd=D("1"), protocols=("P",), monthly_infra_usd=D("20"),
        normal_daily_gas_usd=D("10"), expected_daily_net_usd=D("52"), crash_day_ev_usd=D("0"),
    )
    res = allocate_zero_cap_fleet(D("100"), [a, b, c])
    assert res.solver_mode == "EXACT_BRANCH_AND_BOUND"
    assert {x.venue_id for x in res.funded_venues} == {"item_b", "item_c"}
    assert res.total_expected_daily_net_usd == D("104")
    assert res.unallocated_reserve_usd == D("0")


def test_greedy_fallback_for_large_catalog_over_24_venues():
    catalog = [
        VenueBudgetSpec(
            venue_id=f"venue_{i:02d}",
            chain=f"chain_{i:02d}",
            chain_family="EVM",
            gas_token="GAS",
            gas_token_price_usd=D("10"),
            protocols=("Arb",),
            monthly_infra_usd=D("20"),
            normal_daily_gas_usd=D("5"),
            expected_daily_net_usd=D(10 + i),
            crash_day_ev_usd=D("0"),
            priority_rank=100 - i,
        )
        for i in range(28)
    ]
    res = allocate_zero_cap_fleet(D("350"), catalog)
    assert res.solver_mode == "GREEDY_EFFICIENCY"
    assert len(res.funded_venues) == 10  # each costs 20 + 15 = 35 -> 10 * 35 = 350
    assert res.allocated_infra_usd == D("200")
    assert res.allocated_gas_usd == D("150")
    assert res.unallocated_reserve_usd == D("0")
    assert res.conservation_ok is True
    assert res.all_crash_reserves_ok is True


def test_min_reserve_ratio_enforces_unallocated_cash_floor():
    res = allocate_zero_cap_fleet(D("1000"), min_reserve_ratio=D("0.20"))
    assert res.unallocated_reserve_usd >= D("200.00")
    assert res.allocated_infra_usd + res.allocated_gas_usd + res.unallocated_reserve_usd == D("1000")
    assert res.conservation_ok is True


def test_paused_venues_and_halted_chains_are_excluded_from_allocation():
    res = allocate_zero_cap_fleet(
        D("1000"),
        paused_venue_ids=("flare",),
        halted_chains=("avalanche",),
    )
    funded_ids = {a.venue_id for a in res.funded_venues}
    assert "flare" not in funded_ids
    assert "avalanche" not in funded_ids
    assert len(funded_ids) == 5
    unfunded_map = dict(res.unfunded_venues)
    assert unfunded_map["flare"] == "PAUSED_BY_14D_DISCIPLINE"
    assert unfunded_map["avalanche"] == "CHAIN_HALTED_BY_REVERT_BREAKER"
    assert res.conservation_ok is True


def test_mandatory_venue_exceeding_budget_or_unknown_fails_closed():
    with pytest.raises(MetaOrchestratorError, match="exceeds spendable budget"):
        allocate_zero_cap_fleet(D("100"), mandatory_venue_ids=("hyperevm",))
    with pytest.raises(MetaOrchestratorError, match="not found in catalog"):
        allocate_zero_cap_fleet(D("500"), mandatory_venue_ids=("nonexistent_chain",))


# ---------------------------------------------------------------------------
# 3. Capability 2: 14-Day Empirical Keep / Pause / Rotate Discipline
# ---------------------------------------------------------------------------


def test_discipline_keep_and_scale_exact_boundary_repeating_fraction():
    # monthly_infra = $70 -> 14d infra = 70 * 14 / 30 = 980 / 30 = 32.6666...
    # Exact 2.0x boundary requires net * 30 >= 2 * 70 * 14 = 1960 -> net >= 65.3333...
    # Test with monthly_infra = $150 -> 14d infra = $70 exact -> 2.0x = $140.00 exact!
    perf = Venue14dPerformance(
        venue_id="avalanche",
        chain="avalanche",
        monthly_infra_usd=D("150.00"),
        realized_14d_net_usd=D("140.00"),  # exact 2.0x
        rpc_reliability_pct=D("99.0"),      # exact 99.0%
        revert_gas_ratio=D("0.35"),         # exact 0.35 cap
    )
    rep = evaluate_14d_venue_discipline([perf], now_ms=SAMPLE_NOW_MS)
    assert rep.keep_and_scale_ids == ("avalanche",)
    dec = rep.decisions[0]
    assert dec.decision == DECISION_KEEP_AND_SCALE
    assert dec.net_to_14d_infra_ratio == D("2")
    assert dec.freed_monthly_infra_usd == D("0")


def test_discipline_hold_and_tune_in_hysteresis_band_between_1_5x_and_2_0x():
    # monthly_infra = $150 -> 14d infra = $70 -> 1.5x = $105, 2.0x = $140
    p_exact_floor = Venue14dPerformance(
        venue_id="v_floor",
        chain="xlayer",
        monthly_infra_usd=D("150.00"),
        realized_14d_net_usd=D("105.00"),  # exact 1.5x
        rpc_reliability_pct=D("99.5"),
        revert_gas_ratio=D("0.20"),
    )
    p_just_below_scale = Venue14dPerformance(
        venue_id="v_mid",
        chain="flare",
        monthly_infra_usd=D("150.00"),
        realized_14d_net_usd=D("139.99"),
        rpc_reliability_pct=D("99.9"),
        revert_gas_ratio=D("0.10"),
    )
    rep = evaluate_14d_venue_discipline([p_exact_floor, p_just_below_scale], now_ms=SAMPLE_NOW_MS)
    assert set(rep.hold_and_tune_ids) == {"v_floor", "v_mid"}
    assert rep.pause_and_rotate_ids == ()
    assert rep.keep_and_scale_ids == ()


def test_discipline_profitable_venue_with_rpc_below_99_holds_instead_of_scaling():
    perf = Venue14dPerformance(
        venue_id="hyperevm",
        chain="hyperevm",
        monthly_infra_usd=D("70.00"),
        realized_14d_net_usd=D("1000.00"),  # ~30x infra
        rpc_reliability_pct=D("98.99"),     # below 99.0%
        revert_gas_ratio=D("0.10"),
    )
    rep = evaluate_14d_venue_discipline([perf], now_ms=SAMPLE_NOW_MS)
    assert rep.hold_and_tune_ids == ("hyperevm",)
    assert "RPC_RELIABILITY_DEGRADED_HOLD_SCALING" in rep.decisions[0].reasons


def test_discipline_pause_and_rotate_when_below_1_5x_floor():
    # monthly_infra = $150 -> 14d infra = $70 -> 1.5x = $105; $104.99 triggers PAUSE_AND_ROTATE
    perf = Venue14dPerformance(
        venue_id="underperformer",
        chain="flare",
        monthly_infra_usd=D("150.00"),
        realized_14d_net_usd=D("104.99"),
        rpc_reliability_pct=D("99.9"),
        revert_gas_ratio=D("0.10"),
    )
    rep = evaluate_14d_venue_discipline([perf], queued_venues=DEFAULT_QUEUED_VENUES, now_ms=SAMPLE_NOW_MS)
    assert rep.pause_and_rotate_ids == ("underperformer",)
    assert "REALIZED_14D_NET_BELOW_PAUSE_FLOOR" in rep.decisions[0].reasons
    assert rep.total_freed_monthly_infra_usd == D("150.00")
    assert rep.rotation_conservation_ok is True


def test_discipline_pause_and_rotate_when_negative_14d_net():
    perf = Venue14dPerformance(
        venue_id="bleeder",
        chain="avalanche",
        monthly_infra_usd=D("130.00"),
        realized_14d_net_usd=D("-45.00"),
        rpc_reliability_pct=D("99.8"),
        revert_gas_ratio=D("0.20"),
    )
    rep = evaluate_14d_venue_discipline([perf], now_ms=SAMPLE_NOW_MS)
    assert rep.pause_and_rotate_ids == ("bleeder",)
    assert rep.total_freed_monthly_infra_usd == D("130.00")


def test_discipline_pause_and_rotate_when_revert_gas_ratio_exceeds_cap():
    perf = Venue14dPerformance(
        venue_id="high_revert",
        chain="hyperevm",
        monthly_infra_usd=D("70.00"),
        realized_14d_net_usd=D("500.00"),  # clears 2.0x easily, BUT revert ratio > 0.35!
        rpc_reliability_pct=D("99.9"),
        revert_gas_ratio=D("0.3501"),
    )
    rep = evaluate_14d_venue_discipline([perf], queued_venues=DEFAULT_QUEUED_VENUES, now_ms=SAMPLE_NOW_MS)
    assert rep.pause_and_rotate_ids == ("high_revert",)
    assert "REVERT_GAS_RATIO_EXCEEDS_CAP" in rep.decisions[0].reasons
    # $70 freed -> rotates $60 to monad_pendle, $10 unassigned
    assert len(rep.rotations) == 1
    assert rep.rotations[0].to_venue_id == "monad_pendle"
    assert rep.rotations[0].reallocated_monthly_infra_usd == D("60.00")
    assert rep.unassigned_freed_monthly_infra_usd == D("10.00")
    assert rep.rotation_conservation_ok is True


def test_discipline_plasma_watchdog_exempt_when_burn_le_90_and_tail_ev_justifies():
    plasma = Venue14dPerformance(
        venue_id="plasma",
        chain="plasma",
        monthly_infra_usd=D("90.00"),       # exact $90/mo ceiling
        realized_14d_net_usd=D("0.00"),     # $0 quiet-day profit!
        rpc_reliability_pct=D("99.50"),
        revert_gas_ratio=D("0.02"),
        is_crash_watchdog=True,
        expected_annual_tail_ev_usd=D("33000.00"),  # 30.5x annual burn ($1,080)
    )
    rep = evaluate_14d_venue_discipline([plasma], now_ms=SAMPLE_NOW_MS)
    assert rep.watch_passive_ids == ("plasma",)
    assert rep.pause_and_rotate_ids == ()
    dec = rep.decisions[0]
    assert dec.decision == DECISION_WATCH_PASSIVE
    assert "CRASH_CONVEXITY_WATCHDOG_EXEMPT" in dec.reasons
    assert dec.freed_monthly_infra_usd == D("0")


def test_discipline_watchdog_exceeding_90_burn_cap_pauses_and_rotates():
    bloated_plasma = Venue14dPerformance(
        venue_id="plasma",
        chain="plasma",
        monthly_infra_usd=D("90.01"),       # exceeds $90/mo cap!
        realized_14d_net_usd=D("5.00"),
        rpc_reliability_pct=D("99.90"),
        revert_gas_ratio=D("0.01"),
        is_crash_watchdog=True,
        expected_annual_tail_ev_usd=D("33000.00"),
    )
    rep = evaluate_14d_venue_discipline([bloated_plasma], queued_venues=DEFAULT_QUEUED_VENUES, now_ms=SAMPLE_NOW_MS)
    assert rep.pause_and_rotate_ids == ("plasma",)
    assert "WATCHDOG_INFRA_EXCEEDS_CAP" in rep.decisions[0].reasons
    assert rep.rotations[0].to_venue_id == "monad_pendle"
    assert rep.total_reallocated_monthly_infra_usd + rep.unassigned_freed_monthly_infra_usd == D("90.01")


def test_discipline_watchdog_with_collapsed_tail_ev_pauses_and_rotates():
    dead_tail = Venue14dPerformance(
        venue_id="plasma",
        chain="plasma",
        monthly_infra_usd=D("60.00"),       # annual burn = $720 -> requires >= $1,440 tail EV
        realized_14d_net_usd=D("0.00"),
        rpc_reliability_pct=D("99.90"),
        revert_gas_ratio=D("0.00"),
        is_crash_watchdog=True,
        expected_annual_tail_ev_usd=D("1000.00"),  # < 2.0x annual burn
    )
    rep = evaluate_14d_venue_discipline([dead_tail], now_ms=SAMPLE_NOW_MS)
    assert rep.pause_and_rotate_ids == ("plasma",)
    assert "WATCHDOG_TAIL_EV_INSUFFICIENT" in rep.decisions[0].reasons


def test_discipline_watchdog_with_broken_rpc_pauses():
    broken_rpc = Venue14dPerformance(
        venue_id="plasma",
        chain="plasma",
        monthly_infra_usd=D("60.00"),
        realized_14d_net_usd=D("0.00"),
        rpc_reliability_pct=D("95.00"),
        revert_gas_ratio=D("0.01"),
        is_crash_watchdog=True,
        expected_annual_tail_ev_usd=D("33000.00"),
    )
    rep = evaluate_14d_venue_discipline([broken_rpc], now_ms=SAMPLE_NOW_MS)
    assert rep.pause_and_rotate_ids == ("plasma",)
    assert "RPC_RELIABILITY_BELOW_THRESHOLD" in rep.decisions[0].reasons


def test_discipline_multi_venue_pause_pools_budget_across_queued_venues_exact_conservation():
    p1 = Venue14dPerformance(
        venue_id="flare", chain="flare", monthly_infra_usd=D("65.00"),
        realized_14d_net_usd=D("10.00"), rpc_reliability_pct=D("99.5"), revert_gas_ratio=D("0.10"),
    )
    p2 = Venue14dPerformance(
        venue_id="xlayer", chain="xlayer", monthly_infra_usd=D("155.00"),
        realized_14d_net_usd=D("20.00"), rpc_reliability_pct=D("99.5"), revert_gas_ratio=D("0.10"),
    )
    # Total freed = $220 -> funds monad_pendle ($60) + polygon_pos ($150) = $210, unassigned = $10!
    rep = evaluate_14d_venue_discipline([p1, p2], queued_venues=DEFAULT_QUEUED_VENUES, now_ms=SAMPLE_NOW_MS)
    assert set(rep.pause_and_rotate_ids) == {"flare", "xlayer"}
    assert [r.to_venue_id for r in rep.rotations] == ["monad_pendle", "polygon_pos"]
    assert rep.total_freed_monthly_infra_usd == D("220.00")
    assert rep.total_reallocated_monthly_infra_usd == D("210.00")
    assert rep.unassigned_freed_monthly_infra_usd == D("10.00")
    assert rep.rotation_conservation_ok is True
    # polygon_pos ($150) had to draw from both flare (remaining $5) and xlayer ($145)
    poly_rot = rep.rotations[1]
    assert set(poly_rot.source_venue_ids) == {"flare", "xlayer"}


def test_discipline_rotation_skips_nonzero_collateral_queued_venue():
    paused = Venue14dPerformance(
        venue_id="flare", chain="flare", monthly_infra_usd=D("100.00"),
        realized_14d_net_usd=D("5.00"), rpc_reliability_pct=D("99.5"), revert_gas_ratio=D("0.10"),
    )
    bad_queue = VenueBudgetSpec(
        venue_id="bonded_q", chain="eth", chain_family="EVM", gas_token="ETH",
        gas_token_price_usd=D("3200"), protocols=("Solver",), monthly_infra_usd=D("50.00"),
        normal_daily_gas_usd=D("5.00"), expected_daily_net_usd=D("999.00"),
        collateral_required_usd=D("10000.00"), priority_rank=1,
    )
    good_queue = VenueBudgetSpec(
        venue_id="clean_q", chain="monad", chain_family="EVM", gas_token="MON",
        gas_token_price_usd=D("1.2"), protocols=("Pendle",), monthly_infra_usd=D("60.00"),
        normal_daily_gas_usd=D("5.00"), expected_daily_net_usd=D("50.00"),
        collateral_required_usd=D("0"), priority_rank=2,
    )
    rep = evaluate_14d_venue_discipline([paused], queued_venues=[bad_queue, good_queue], now_ms=SAMPLE_NOW_MS)
    assert [r.to_venue_id for r in rep.rotations] == ["clean_q"]
    assert rep.unassigned_freed_monthly_infra_usd == D("40.00")
    assert rep.rotation_conservation_ok is True


def test_discipline_stale_or_future_performance_fails_closed():
    future_perf = Venue14dPerformance(
        venue_id="hyperevm", chain="hyperevm", monthly_infra_usd=D("70"),
        realized_14d_net_usd=D("500"), rpc_reliability_pct=D("99.9"),
        revert_gas_ratio=D("0.1"), timestamp_ms=SAMPLE_NOW_MS + 1,
    )
    with pytest.raises(StaleTelemetryError, match="after now_ms"):
        evaluate_14d_venue_discipline([future_perf], now_ms=SAMPLE_NOW_MS)

    stale_perf = Venue14dPerformance(
        venue_id="hyperevm", chain="hyperevm", monthly_infra_usd=D("70"),
        realized_14d_net_usd=D("500"), rpc_reliability_pct=D("99.9"),
        revert_gas_ratio=D("0.1"), timestamp_ms=SAMPLE_NOW_MS - 120_000,
    )
    with pytest.raises(StaleTelemetryError, match="stale"):
        evaluate_14d_venue_discipline(
            [stale_perf],
            now_ms=SAMPLE_NOW_MS,
            config=Discipline14dConfig(max_telemetry_age_ms=60_000),
        )


def test_discipline_zero_monthly_infra_handled_without_division_by_zero():
    p_profit = Venue14dPerformance(
        venue_id="free_profit", chain="sui", monthly_infra_usd=D("0"),
        realized_14d_net_usd=D("50"), rpc_reliability_pct=D("99.9"), revert_gas_ratio=D("0.05"),
    )
    p_flat = Venue14dPerformance(
        venue_id="free_flat", chain="flare", monthly_infra_usd=D("0"),
        realized_14d_net_usd=D("0"), rpc_reliability_pct=D("99.9"), revert_gas_ratio=D("0.05"),
    )
    p_loss = Venue14dPerformance(
        venue_id="free_loss", chain="plasma", monthly_infra_usd=D("0"),
        realized_14d_net_usd=D("-5"), rpc_reliability_pct=D("99.9"), revert_gas_ratio=D("0.05"),
    )
    rep = evaluate_14d_venue_discipline([p_profit, p_flat, p_loss], now_ms=SAMPLE_NOW_MS)
    assert rep.keep_and_scale_ids == ("free_profit",)
    assert rep.hold_and_tune_ids == ("free_flat",)
    assert rep.pause_and_rotate_ids == ("free_loss",)
    for dec in rep.decisions:
        assert dec.net_to_14d_infra_ratio is None


# ---------------------------------------------------------------------------
# 4. Capability 3: Global Cross-Chain Revert-Gas Circuit Breaker
# ---------------------------------------------------------------------------


def test_breaker_all_healthy_chains_running_with_exact_conservation():
    events = [
        RevertGasEvent("e1", "hyperevm", "hyperevm", STATUS_REVERTED_COMPETED, D("1.25"), SAMPLE_NOW_MS - 300_000),
        RevertGasEvent("e2", "sui", "sui_ptb", STATUS_REVERTED_COMPETED, D("0.40"), SAMPLE_NOW_MS - 200_000),
        RevertGasEvent("e3", "avalanche", "avalanche", STATUS_LANDED_PROFIT, D("0"), SAMPLE_NOW_MS - 100_000),
    ]
    rep = check_global_revert_breaker(
        events,
        now_ms=SAMPLE_NOW_MS,
        chains=("hyperevm", "sui", "avalanche", "xlayer", "flare", "plasma", "quiet_day_l2"),
    )
    assert rep.global_state == GLOBAL_STATE_RUNNING
    assert rep.global_halt_active is False
    assert rep.halted_chains == ()
    assert len(rep.active_chains) == 7
    assert rep.portfolio_rolling_1h_revert_gas_usd == D("1.65")
    assert rep.portfolio_rolling_24h_revert_gas_usd == D("1.65")
    assert rep.conservation_ok is True


def test_breaker_per_chain_1h_halt_isolates_degraded_chain_only():
    events = [
        RevertGasEvent("e1", "hyperevm", "hyperevm", STATUS_REVERTED_COMPETED, D("3.10"), SAMPLE_NOW_MS - 1_200_000),
        RevertGasEvent("e2", "hyperevm", "hyperevm", STATUS_REVERTED_COMPETED, D("2.05"), SAMPLE_NOW_MS - 300_000),
        RevertGasEvent("e3", "sui", "sui_ptb", STATUS_REVERTED_COMPETED, D("0.50"), SAMPLE_NOW_MS - 200_000),
        RevertGasEvent("e4", "avalanche", "avalanche", STATUS_REVERTED_COMPETED, D("1.10"), SAMPLE_NOW_MS - 100_000),
    ]
    rep = check_global_revert_breaker(
        events,
        now_ms=SAMPLE_NOW_MS,
        chains=("hyperevm", "sui", "avalanche", "xlayer"),
    )
    assert rep.global_state == GLOBAL_STATE_PARTIAL_HALT
    assert rep.global_halt_active is False
    assert rep.halted_chains == ("hyperevm",)
    assert set(rep.active_chains) == {"sui", "avalanche", "xlayer"}
    by_chain = {cs.chain: cs for cs in rep.chain_states}
    assert by_chain["hyperevm"].state == BREAKER_HALT_CHAIN_1H
    assert by_chain["hyperevm"].can_broadcast is False
    assert by_chain["hyperevm"].rolling_1h_revert_gas_usd == D("5.15")
    assert by_chain["sui"].state == BREAKER_RUNNING and by_chain["sui"].can_broadcast is True
    assert by_chain["avalanche"].state == BREAKER_RUNNING and by_chain["avalanche"].can_broadcast is True
    assert by_chain["xlayer"].state == BREAKER_RUNNING and by_chain["xlayer"].can_broadcast is True
    assert rep.portfolio_rolling_24h_revert_gas_usd == D("6.75")
    assert rep.conservation_ok is True


def test_breaker_exact_5_dollar_1h_boundary_halts_and_4_99_warns():
    ev_warn = [RevertGasEvent("w1", "avalanche", "avalanche", STATUS_REVERTED_COMPETED, D("4.99"), SAMPLE_NOW_MS - 1_000)]
    r_warn = check_global_revert_breaker(ev_warn, now_ms=SAMPLE_NOW_MS)
    assert r_warn.chain_states[0].state == BREAKER_WARN
    assert r_warn.chain_states[0].can_broadcast is True
    assert "CHAIN_1H_REVERT_GAS_NEAR_CAP" in r_warn.chain_states[0].warnings

    ev_cap = [RevertGasEvent("c1", "avalanche", "avalanche", STATUS_REVERTED_COMPETED, D("5.00"), SAMPLE_NOW_MS - 1_000)]
    r_cap = check_global_revert_breaker(ev_cap, now_ms=SAMPLE_NOW_MS)
    assert r_cap.chain_states[0].state == BREAKER_HALT_CHAIN_1H
    assert r_cap.chain_states[0].can_broadcast is False


@pytest.mark.parametrize(
    "fault_status",
    [STATUS_TIMEOUT_STUCK, STATUS_AMBIGUOUS_SEND, STATUS_NONCE_COLLISION],
)
def test_breaker_hard_fault_halts_only_affected_chain(fault_status):
    events = [
        RevertGasEvent("f1", "xlayer", "xlayer", fault_status, D("0.05"), SAMPLE_NOW_MS - 500),
        RevertGasEvent("h1", "sui", "sui_ptb", STATUS_REVERTED_COMPETED, D("0.10"), SAMPLE_NOW_MS - 500),
    ]
    rep = check_global_revert_breaker(events, now_ms=SAMPLE_NOW_MS)
    assert rep.global_state == GLOBAL_STATE_PARTIAL_HALT
    assert rep.halted_chains == ("xlayer",)
    assert rep.active_chains == ("sui",)
    by_c = {cs.chain: cs for cs in rep.chain_states}
    assert by_c["xlayer"].state == BREAKER_HALT_HARD_SAFETY
    assert by_c["xlayer"].hard_fault_count_1h == 1
    assert by_c["sui"].can_broadcast is True


def test_breaker_portfolio_24h_cap_halts_all_chains_even_when_no_single_chain_breaches_1h():
    # 6 chains each burn $4.20 over the last 24h -> none breaches $5/h, total = $25.20 >= $25.00!
    chains = ("hyperevm", "avalanche", "xlayer", "flare", "sui", "quiet_day_l2")
    events = [
        RevertGasEvent(
            f"e_{i}", ch, ch, STATUS_REVERTED_COMPETED, D("4.20"), SAMPLE_NOW_MS - (i + 1) * 7_200_000
        )
        for i, ch in enumerate(chains)
    ]
    rep = check_global_revert_breaker(events, now_ms=SAMPLE_NOW_MS, chains=chains)
    assert rep.global_state == GLOBAL_STATE_HALT_PORTFOLIO
    assert rep.global_halt_active is True
    assert rep.portfolio_rolling_1h_revert_gas_usd == D("0")
    assert rep.portfolio_rolling_24h_revert_gas_usd == D("25.20")
    assert set(rep.halted_chains) == set(chains)
    assert rep.active_chains == ()
    for cs in rep.chain_states:
        assert cs.state == BREAKER_HALT_PORTFOLIO_24H
        assert cs.can_broadcast is False
    assert rep.conservation_ok is True


def test_breaker_portfolio_24h_exact_boundary_24_99_vs_25_00():
    chains = ("c1", "c2", "c3", "c4", "c5", "c6")
    ev_under = [
        RevertGasEvent(f"u{i}", ch, ch, STATUS_REVERTED_COMPETED, D("4.165"), SAMPLE_NOW_MS - 10_000)
        for i, ch in enumerate(chains)
    ]  # 6 * 4.165 = 24.99
    r_under = check_global_revert_breaker(ev_under, now_ms=SAMPLE_NOW_MS)
    assert r_under.global_halt_active is False
    assert "PORTFOLIO_24H_REVERT_GAS_NEAR_CAP" in r_under.warnings
    assert len(r_under.active_chains) == 6

    ev_at = [
        RevertGasEvent(f"a{i}", ch, ch, STATUS_REVERTED_COMPETED, D("4.166666666666666667"), SAMPLE_NOW_MS - 10_000)
        for i, ch in enumerate(chains)
    ]  # >= 25.00
    r_at = check_global_revert_breaker(ev_at, now_ms=SAMPLE_NOW_MS)
    assert r_at.global_halt_active is True
    assert r_at.active_chains == ()


def test_breaker_1h_and_24h_rolling_window_expiration():
    events = [
        # Older than 24h (excluded from both 1h and 24h)
        RevertGasEvent("old_25h", "hyperevm", "hyperevm", STATUS_REVERTED_COMPETED, D("99.00"), SAMPLE_NOW_MS - 86_401_000),
        # Older than 1h, inside 24h (excluded from 1h cap, included in 24h cap)
        RevertGasEvent("mid_2h", "hyperevm", "hyperevm", STATUS_REVERTED_COMPETED, D("12.00"), SAMPLE_NOW_MS - 7_200_000),
        # Inside 1h
        RevertGasEvent("fresh", "hyperevm", "hyperevm", STATUS_REVERTED_COMPETED, D("1.50"), SAMPLE_NOW_MS - 60_000),
    ]
    rep = check_global_revert_breaker(events, now_ms=SAMPLE_NOW_MS)
    assert rep.global_state == GLOBAL_STATE_RUNNING
    cs = rep.chain_states[0]
    assert cs.rolling_1h_revert_gas_usd == D("1.50")
    assert cs.rolling_24h_revert_gas_usd == D("13.50")
    assert cs.can_broadcast is True


def test_breaker_custom_per_chain_1h_cap_override():
    cfg = GlobalRevertBreakerConfig(
        max_chain_1h_revert_gas_usd=D("5.00"),
        chain_1h_caps_usd={"flare": D("2.00")},
    )
    events = [
        RevertGasEvent("flr1", "flare", "flare", STATUS_REVERTED_COMPETED, D("2.10"), SAMPLE_NOW_MS - 1_000),
        RevertGasEvent("av1", "avalanche", "avalanche", STATUS_REVERTED_COMPETED, D("2.10"), SAMPLE_NOW_MS - 1_000),
    ]
    rep = check_global_revert_breaker(events, now_ms=SAMPLE_NOW_MS, config=cfg)
    assert rep.halted_chains == ("flare",)
    assert rep.active_chains == ("avalanche",)


def test_breaker_rejects_stale_heartbeat_future_event_landed_revert_and_duplicate_id():
    with pytest.raises(StaleTelemetryError, match="after now_ms"):
        check_global_revert_breaker(
            [RevertGasEvent("f1", "hyperevm", "hyperevm", STATUS_REVERTED_COMPETED, D("1"), SAMPLE_NOW_MS + 1)],
            now_ms=SAMPLE_NOW_MS,
        )
    with pytest.raises(StaleTelemetryError, match="stale"):
        check_global_revert_breaker(
            [],
            now_ms=SAMPLE_NOW_MS,
            chain_heartbeats_ms={"hyperevm": SAMPLE_NOW_MS - 400_000},
            config=GlobalRevertBreakerConfig(max_telemetry_age_ms=300_000),
        )
    with pytest.raises(StaleTelemetryError, match="after now_ms"):
        check_global_revert_breaker(
            [],
            now_ms=SAMPLE_NOW_MS,
            chain_heartbeats_ms={"hyperevm": SAMPLE_NOW_MS + 10},
        )
    with pytest.raises(MetaOrchestratorError, match="LANDED_PROFIT"):
        RevertGasEvent("bad", "hyperevm", "hyperevm", STATUS_LANDED_PROFIT, D("0.01"), SAMPLE_NOW_MS)
    with pytest.raises(MetaOrchestratorError, match="duplicate revert event_id"):
        check_global_revert_breaker(
            [
                RevertGasEvent("dup", "hyperevm", "hyperevm", STATUS_REVERTED_COMPETED, D("1"), SAMPLE_NOW_MS - 10),
                RevertGasEvent("dup", "sui", "sui_ptb", STATUS_REVERTED_COMPETED, D("1"), SAMPLE_NOW_MS - 5),
            ],
            now_ms=SAMPLE_NOW_MS,
        )


# ---------------------------------------------------------------------------
# 5. Fail-Closed Validation (NaN / sNaN / Inf / float / bool / negative)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_val",
    [
        Decimal("NaN"),
        Decimal("sNaN"),
        Decimal("Infinity"),
        Decimal("-Infinity"),
        float("nan"),
        float("inf"),
        200.0,
        True,
        False,
        None,
        "-1",
        "NaN",
        "Infinity",
        "1e99",
    ],
)
def test_allocate_fails_closed_on_nonfinite_float_bool_or_negative_budget(bad_val):
    with pytest.raises(MetaOrchestratorError):
        allocate_zero_cap_fleet(bad_val)


@pytest.mark.parametrize(
    "bad_val",
    [
        Decimal("NaN"),
        Decimal("Infinity"),
        Decimal("-Infinity"),
        1.5,
        True,
        None,
        "-0.01",
    ],
)
def test_revert_event_fails_closed_on_invalid_revert_gas_usd(bad_val):
    with pytest.raises(MetaOrchestratorError):
        RevertGasEvent("e1", "hyperevm", "hyperevm", STATUS_REVERTED_COMPETED, bad_val, SAMPLE_NOW_MS)


@pytest.mark.parametrize(
    "field_name,bad_val",
    [
        ("monthly_infra_usd", D("-1")),
        ("monthly_infra_usd", D("NaN")),
        ("realized_14d_net_usd", D("NaN")),
        ("realized_14d_net_usd", D("Infinity")),
        ("realized_14d_net_usd", 100.5),
        ("rpc_reliability_pct", D("100.01")),
        ("rpc_reliability_pct", D("-0.1")),
        ("revert_gas_ratio", D("1.01")),
        ("revert_gas_ratio", D("-0.01")),
        ("expected_annual_tail_ev_usd", D("-10")),
    ],
)
def test_performance_14d_fails_closed_on_bad_fields(field_name, bad_val):
    kwargs = {
        "venue_id": "hyperevm",
        "chain": "hyperevm",
        "monthly_infra_usd": D("70"),
        "realized_14d_net_usd": D("200"),
        "rpc_reliability_pct": D("99.5"),
        "revert_gas_ratio": D("0.10"),
        "expected_annual_tail_ev_usd": D("1000"),
    }
    kwargs[field_name] = bad_val
    with pytest.raises(MetaOrchestratorError):
        Venue14dPerformance(**kwargs)


def test_duplicate_venue_ids_and_unknown_fields_fail_closed():
    v = DEFAULT_ZERO_CAP_FLEET[0]
    with pytest.raises(MetaOrchestratorError, match="duplicate venue_id"):
        allocate_zero_cap_fleet(D("500"), [v, v])
    with pytest.raises(MetaOrchestratorError, match="unknown VenueBudgetSpec fields"):
        allocate_zero_cap_fleet(D("500"), [{"venue_id": "x", "mystery_field": 1}])
    with pytest.raises(MetaOrchestratorError, match="pause_rotate_multiple"):
        Discipline14dConfig(keep_scale_multiple=D("1.5"), pause_rotate_multiple=D("2.0"))
    with pytest.raises(MetaOrchestratorError, match="portfolio_window_s"):
        GlobalRevertBreakerConfig(chain_window_s=7200, portfolio_window_s=3600)


# ---------------------------------------------------------------------------
# 6. Unified Meta-Orchestrator, Tamper Verification, Causality Proof & CLI
# ---------------------------------------------------------------------------


def test_run_meta_orchestrator_deterministic_and_verified_across_three_tiers():
    sample = build_offline_sample_inputs(SAMPLE_NOW_MS)
    for tier, expected_budget in (
        (TIER_MONDAY_SOLO, "200"),
        (TIER_WEEK2_MULTICHAIN, "500"),
        (TIER_FULL_FLEET, "1000"),
    ):
        r1 = run_meta_orchestrator(
            budget_tier=tier,
            now_ms=SAMPLE_NOW_MS,
            venues=sample["venues"],
            queued_venues=sample["queued_venues"],
            performance_14d=sample["performance_14d"],
            revert_events=sample["revert_events"],
            chain_heartbeats_ms=sample["chain_heartbeats_ms"],
        )
        r2 = run_meta_orchestrator(
            budget_tier=tier,
            now_ms=SAMPLE_NOW_MS,
            venues=sample["venues"],
            queued_venues=sample["queued_venues"],
            performance_14d=sample["performance_14d"],
            revert_events=sample["revert_events"],
            chain_heartbeats_ms=sample["chain_heartbeats_ms"],
        )
        assert r1 == r2
        assert r1["report_sha256"] == r2["report_sha256"]
        assert verify_meta_report(r1) is True
        assert r1["summary"]["total_budget_usd"] == expected_budget
        assert r1["collateral_budget_usd"] == "0"
        assert r1["summary"]["conservation_ok"] is True
        assert r1["summary"]["all_crash_reserves_ok"] is True
        alloc = r1["allocation"]
        assert D(alloc["allocated_infra_usd"]) + D(alloc["allocated_gas_usd"]) + D(alloc["unallocated_reserve_usd"]) == D(expected_budget)


def test_run_meta_orchestrator_integrates_14d_rotation_and_chain_isolation():
    sample = build_offline_sample_inputs(SAMPLE_NOW_MS)
    # Add a $5.50 1h revert spike on Avalanche -> Avalanche halted, Flare paused & rotated to monad_pendle!
    events = list(sample["revert_events"]) + [
        RevertGasEvent("avax_spike", "avalanche", "avalanche", STATUS_REVERTED_COMPETED, D("4.00"), SAMPLE_NOW_MS - 60_000),
    ]
    report = run_meta_orchestrator(
        budget_tier=TIER_FULL_FLEET,
        now_ms=SAMPLE_NOW_MS,
        venues=sample["venues"],
        queued_venues=sample["queued_venues"],
        performance_14d=sample["performance_14d"],
        revert_events=events,
        chain_heartbeats_ms=sample["chain_heartbeats_ms"],
    )
    assert verify_meta_report(report) is True
    assert report["revert_breaker"]["global_state"] == GLOBAL_STATE_PARTIAL_HALT
    assert report["revert_breaker"]["halted_chains"] == ["avalanche"]
    assert report["discipline_14d"]["pause_and_rotate_ids"] == ["flare"]
    assert report["discipline_14d"]["watch_passive_ids"] == ["plasma"]
    funded_ids = set(report["summary"]["funded_venue_ids"])
    assert "avalanche" not in funded_ids
    assert "flare" not in funded_ids
    assert "monad_pendle" in funded_ids
    assert {"hyperevm", "sui_ptb", "xlayer", "plasma", "quiet_day_suite"} <= funded_ids


def test_run_meta_orchestrator_global_24h_halt_parks_100pct_in_reserve():
    sample = build_offline_sample_inputs(SAMPLE_NOW_MS)
    # 6 chains each burn $4.50 over 24h -> $27.00 >= $25.00 global 24h halt!
    chains = ("hyperevm", "avalanche", "xlayer", "flare", "sui", "quiet_day_l2")
    events = [
        RevertGasEvent(f"g_{i}", ch, ch, STATUS_REVERTED_COMPETED, D("4.50"), SAMPLE_NOW_MS - 7_200_000)
        for i, ch in enumerate(chains)
    ]
    report = run_meta_orchestrator(
        budget_tier=TIER_FULL_FLEET,
        now_ms=SAMPLE_NOW_MS,
        venues=sample["venues"],
        queued_venues=sample["queued_venues"],
        performance_14d=sample["performance_14d"],
        revert_events=events,
        chain_heartbeats_ms=sample["chain_heartbeats_ms"],
    )
    assert verify_meta_report(report) is True
    assert report["revert_breaker"]["global_halt_active"] is True
    assert report["summary"]["funded_venue_count"] == 0
    assert report["summary"]["allocated_infra_usd"] == "0"
    assert report["summary"]["allocated_gas_usd"] == "0"
    assert report["summary"]["unallocated_reserve_usd"] == "1000"


@pytest.mark.parametrize(
    "mutator",
    [
        lambda r: r["summary"].__setitem__("unallocated_reserve_usd", "999"),
        lambda r: r.__setitem__("paper_shadow_only", False),
        lambda r: r.__setitem__("live_order_capable", True),
        lambda r: r.__setitem__("collateral_budget_usd", "100"),
        lambda r: r.__setitem__("schema", "tampered.v1"),
        lambda r: r.__setitem__("report_sha256", "0" * 64),
        lambda r: r["allocation"].__setitem__("allocated_gas_usd", "1"),
    ],
)
def test_verify_meta_report_detects_any_tampering(mutator):
    sample = build_offline_sample_inputs(SAMPLE_NOW_MS)
    report = run_meta_orchestrator(
        budget_tier=TIER_FULL_FLEET,
        now_ms=SAMPLE_NOW_MS,
        venues=sample["venues"],
        queued_venues=sample["queued_venues"],
        performance_14d=sample["performance_14d"],
        revert_events=sample["revert_events"],
    )
    assert verify_meta_report(report) is True
    tampered = copy.deepcopy(report)
    mutator(tampered)
    assert verify_meta_report(tampered) is False


def test_verify_meta_report_rejects_non_mapping_and_missing_digest():
    assert verify_meta_report("not-a-dict") is False  # type: ignore[arg-type]
    assert verify_meta_report({}) is False
    assert verify_meta_report({"schema": SCHEMA, "report_sha256": "short"}) is False


def test_causality_proof_passes_all_five_counterfactual_perturbations():
    frames = build_offline_sample_frames(SAMPLE_NOW_MS)
    proof = prove_causality(frames, seed=42)
    assert proof["passed"] is True
    assert proof["offending_index"] is None
    assert proof["cuts_checked"] == len(frames) - 1
    assert proof["perturbations_checked"] == ("truncate", "shuffle", "reverse", "negate", "perturb")
    assert len(proof["prefix_sha256"]) == len(frames) - 1
    for digest in proof["prefix_sha256"].values():
        assert re.fullmatch(r"[0-9a-f]{64}", digest)

    # Cross-check with APEX's shared replay_harness.prove_causality!
    harness_proof = harness_prove_causality(meta_orchestrator_causal_series, frames, seed=42)
    assert harness_proof["passed"] is True
    assert harness_proof["offending_index"] is None
    assert harness_proof["prefix_sha256"] == proof["prefix_sha256"]


def test_causality_proof_negative_lookahead_control_fails():
    frames = build_offline_sample_frames(SAMPLE_NOW_MS)

    def leaky_future_series(seq):
        # Intentionally leaks the full-series mean budget (lookahead bias!) into step 0
        total = sum((D(str(f["total_budget_usd"])) for f in seq), D("0"))
        mean_budget = total / D(len(seq))
        return [mean_budget + D(i) for i in range(len(seq))]

    proof = prove_causality(frames, seed=7, fn=leaky_future_series)
    assert proof["passed"] is False
    assert proof["offending_index"] == 0
    assert proof["perturbation"] in ("truncate", "shuffle", "reverse", "negate", "perturb")

    # Shared replay harness catches the exact same lookahead leak
    h_proof = harness_prove_causality(leaky_future_series, frames, seed=7)
    assert h_proof["passed"] is False
    assert h_proof["offending_index"] == 0


def test_cli_inprocess_and_subprocess_atomic_host_path_free(tmp_path, capsys):
    out_file = tmp_path / "nested" / "zero_cap_meta_orchestrator.json"
    rc = main(["--offline-sample", "--out", str(out_file), "--now-ms", str(SAMPLE_NOW_MS)])
    assert rc == 0
    assert out_file.is_file()

    stdout_text = capsys.readouterr().out
    stdout_obj = json.loads(stdout_text)
    assert stdout_obj["out_file"] == "zero_cap_meta_orchestrator.json"
    assert str(tmp_path) not in stdout_text
    assert str(out_file.parent) not in stdout_text

    raw_json = out_file.read_text(encoding="utf-8")
    assert str(tmp_path) not in raw_json
    assert not re.search(r"[A-Za-z]:\\", raw_json)
    report = json.loads(raw_json)
    assert verify_meta_report(report) is True
    assert report["causality_proof"]["passed"] is True
    assert report["summary"]["conservation_ok"] is True
    assert report["summary"]["all_crash_reserves_ok"] is True

    # Also test real subprocess invocation with --tier monday_solo
    out_solo = tmp_path / "solo.json"
    proc = subprocess.run(
        [
            sys.executable,
            "-X",
            "specialize=0",
            "-m",
            "apex.zero_cap_meta_orchestrator",
            "--offline-sample",
            "--tier",
            TIER_MONDAY_SOLO,
            "--out",
            str(out_solo),
            "--now-ms",
            str(SAMPLE_NOW_MS),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert str(tmp_path) not in proc.stdout
    solo_report = json.loads(out_solo.read_text(encoding="utf-8"))
    assert verify_meta_report(solo_report) is True
    assert solo_report["summary"]["total_budget_usd"] == "200"
    assert solo_report["summary"]["funded_venue_ids"] == ["hyperevm"]
