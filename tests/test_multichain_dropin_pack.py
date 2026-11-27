"""Comprehensive offline test suite for apex/multichain_dropin_pack.py (Wave 13-I)."""

from __future__ import annotations

import ast
import json
import re
from decimal import Decimal
from pathlib import Path

import pytest

from apex import multichain_dropin_pack as mod
from apex.multichain_dropin_pack import (
    ACTION_EXECUTE_PTB,
    ACTION_SKIP,
    ALL_SEALED_PATHS,
    ARB_PATHS,
    CHAIN_SPECS,
    DEEPBOOK_V3_FLASH_LOAN_FEE_BPS,
    DIR_DISCOUNT_BUY_INSTANT_UNSTAKE,
    DIR_NO_ARB_PARITY,
    DIR_PREMIUM_MINT_SELL,
    EXECUTION_MODE,
    LIVE_ORDER_CAPABLE,
    MIST_PER_SUI,
    OEV_FASTLANE_PFL_TAX,
    OEV_OPEN_FTSOV2_ZERO_LEAKAGE,
    OEV_OPEN_NO_SVR,
    OEV_PARTIAL_REDSTONE_ATOM,
    PAPER_SHADOW_ONLY,
    PATH_A_MORPHO_ARB,
    PATH_B_AAVE_ARB,
    PATH_C_AAVE_LIQ,
    PATH_D_V3_FLASH_SWAP,
    PATH_E_MORPHO_LIQ,
    SAMPLE_NOW_MS,
    SEALED_EXECUTOR_BYTECODE_SHA256,
    STRATEGY_MODE_ARB_AND_LIQ,
    STRATEGY_MODE_ARB_ONLY,
    STRATEGY_MODE_PASSIVE_LIQ_WATCHDOG,
    SUI_CONTRACTS_DEPLOYED,
    SUI_DEX_SPECS,
    SUI_LENDING_SPECS,
    SUI_LST_SPECS,
    THREE_PLANE_ISOLATED,
    TOP5_DROPIN_CHAIN_IDS,
    VALID_OEV_STATUSES,
    VALID_VPS_REGIONS,
    VPS_AP_NORTHEAST_1,
    VPS_AP_SOUTHEAST_1,
    VPS_EU_CENTRAL_1,
    VPS_US_EAST_1,
    EvmDropInChainSpec,
    EvmGasCostModel,
    EvmLiveMetrics,
    MultichainTelemetryError,
    SuiLiquidationPtbOpportunity,
    SuiLstPtbOpportunity,
    ThreePlaneIsolationError,
    VenueExpansionCandidate,
    build_expansion_plan,
    build_offline_snapshot,
    causal_feed_digest_series,
    default_expansion_candidates,
    evaluate_causal_opportunity_feed,
    evaluate_dropin_deployment,
    main,
    prove_causality,
    sample_live_metrics_for_chain,
    sample_opportunity_feed,
    sample_sui_liquidation_opportunities,
    sample_sui_lst_opportunities,
    simulate_sui_liquidation_ptb,
    simulate_sui_ptb_cycle,
    verify_snapshot,
)

D = Decimal
ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "apex" / "multichain_dropin_pack.py"


# ===========================================================================
# 1. Module Boundary, Constants & Static Purity (8 tests)
# ===========================================================================


def test_module_safety_flags():
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert THREE_PLANE_ISOLATED is True


def test_sealed_bytecode_sha256_matches_exact_constant_and_launch_lock():
    expected = "776128b76448c32277cc9bb3704d949f493cef7c18bbe875264e0c2ee2875642"
    assert SEALED_EXECUTOR_BYTECODE_SHA256 == expected
    assert len(SEALED_EXECUTOR_BYTECODE_SHA256) == 64
    lock_path = ROOT / "mev_bot" / "launch_lock.json"
    if lock_path.is_file():
        lock = json.loads(lock_path.read_text(encoding="utf-8"))
        assert lock["expectedBytecodeSha256"] == SEALED_EXECUTOR_BYTECODE_SHA256


def test_ast_zero_live_wallet_or_network_imports():
    src = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(MODULE_PATH))
    forbidden_roots = {
        "web3", "eth_account", "eth_keys", "ccxt", "hyperliquid", "solana",
        "solders", "requests", "urllib", "http", "socket", "httpx", "aiohttp",
        "subprocess", "keyring", "ecdsa", "coincurve", "mnemonic", "bip_utils",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("apex.live")
                assert alias.name.split(".")[0] not in forbidden_roots
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("apex.live")
            assert node.module.split(".")[0] not in forbidden_roots


def test_source_has_no_hex64_key_or_signing_primitives():
    src = MODULE_PATH.read_text(encoding="utf-8")
    assert re.search(r"\b0x[0-9a-fA-F]{64}\b", src) is None
    assert re.search(
        r"\b(?:sign_transaction|sign_message|Account\.from_key|send_raw_transaction)\b",
        src,
    ) is None


def test_sui_zero_contract_and_deepbook_zero_fee_constants():
    assert SUI_CONTRACTS_DEPLOYED == 0
    assert DEEPBOOK_V3_FLASH_LOAN_FEE_BPS == D("0")
    assert MIST_PER_SUI == D("1000000000")


def test_all_five_sealed_executor_paths_defined():
    assert ALL_SEALED_PATHS == (
        "A_MORPHO_ARB",
        "B_AAVE_ARB",
        "C_AAVE_LIQ",
        "D_V3_FLASH_SWAP",
        "E_MORPHO_LIQ",
    )


def test_all_four_oev_and_vps_enums_defined():
    assert VALID_OEV_STATUSES == {
        "OPEN_NO_SVR",
        "PARTIAL_REDSTONE_ATOM",
        "OPEN_FTSOV2_ZERO_LEAKAGE",
        "FASTLANE_PFL_TAX",
    }
    assert VALID_VPS_REGIONS == {
        "ap-northeast-1",
        "us-east-1",
        "ap-southeast-1",
        "eu-central-1",
    }


def test_sui_registry_completeness():
    assert set(SUI_LST_SPECS.keys()) == {"sSUI", "haSUI", "stSUI"}
    assert set(SUI_DEX_SPECS.keys()) == {"cetus", "bluefin", "deepbook_v3"}
    assert set(SUI_LENDING_SPECS.keys()) == {
        "current", "suilend", "navi", "fluid_sui", "bucket_v2",
    }
    assert SUI_DEX_SPECS["deepbook_v3"].supports_zero_fee_flash_loan is True


# ===========================================================================
# 2. Top-5 + Polygon PoS EVM Drop-In Chain Specs (14 tests)
# ===========================================================================


def test_chain_specs_contains_all_six_verified_chains():
    assert set(CHAIN_SPECS.keys()) == {999, 43114, 196, 14, 9745, 137}
    assert TOP5_DROPIN_CHAIN_IDS == (999, 43114, 196, 14, 9745)


@pytest.mark.parametrize("chain_id", [999, 43114, 196, 14, 9745, 137])
def test_every_chain_spec_valid_and_references_sealed_bytecode(chain_id):
    spec = CHAIN_SPECS[chain_id]
    assert spec.chain_id == chain_id
    assert spec.zero_solidity_edit_dropin is True
    assert spec.sealed_executor_bytecode_sha256 == SEALED_EXECUTOR_BYTECODE_SHA256
    assert spec.oev_svr_status in VALID_OEV_STATUSES
    assert spec.recommended_vps_region in VALID_VPS_REGIONS
    assert len(spec.supported_paths) >= 2
    assert set(spec.supported_paths).issubset(set(ALL_SEALED_PATHS))
    assert spec.block_time_ms > 0
    assert spec.monthly_infra_usd == spec.monthly_vps_usd + spec.monthly_rpc_usd
    assert spec.gas_cost_model.avg_tx_cost_usd > D("0")


def test_hyperevm_999_spec_details():
    s = CHAIN_SPECS[999]
    assert s.name == "HyperEVM"
    assert s.native_gas_token == "HYPE"
    assert s.oev_svr_status == OEV_PARTIAL_REDSTONE_ATOM
    assert s.recommended_vps_region == VPS_AP_NORTHEAST_1
    assert s.strategy_mode == STRATEGY_MODE_ARB_AND_LIQ
    assert s.supported_paths == ALL_SEALED_PATHS
    assert s.flash_fee_bps_min == D("0")


def test_avalanche_43114_spec_details():
    s = CHAIN_SPECS[43114]
    assert s.name == "Avalanche C-Chain"
    assert s.native_gas_token == "AVAX"
    assert s.oev_svr_status == OEV_OPEN_NO_SVR
    assert s.recommended_vps_region == VPS_US_EAST_1
    assert s.strategy_mode == STRATEGY_MODE_ARB_AND_LIQ
    assert set(s.supported_paths) == {PATH_B_AAVE_ARB, PATH_C_AAVE_LIQ, PATH_D_V3_FLASH_SWAP}


def test_xlayer_196_spec_details():
    s = CHAIN_SPECS[196]
    assert s.name == "X Layer"
    assert s.native_gas_token == "OKB"
    assert s.oev_svr_status == OEV_OPEN_NO_SVR
    assert s.recommended_vps_region == VPS_AP_SOUTHEAST_1
    assert s.strategy_mode == STRATEGY_MODE_ARB_AND_LIQ


def test_flare_14_spec_details():
    s = CHAIN_SPECS[14]
    assert s.name == "Flare"
    assert s.native_gas_token == "FLR"
    assert s.oev_svr_status == OEV_OPEN_FTSOV2_ZERO_LEAKAGE
    assert s.recommended_vps_region == VPS_EU_CENTRAL_1
    assert s.strategy_mode == STRATEGY_MODE_ARB_AND_LIQ
    assert s.block_time_ms == 1800


def test_plasma_9745_spec_enforces_passive_liq_watchdog():
    s = CHAIN_SPECS[9745]
    assert s.name == "Plasma"
    assert s.strategy_mode == STRATEGY_MODE_PASSIVE_LIQ_WATCHDOG
    assert set(s.supported_paths) == {PATH_C_AAVE_LIQ, PATH_E_MORPHO_LIQ}
    assert set(s.disallowed_paths) == ARB_PATHS
    assert (set(s.supported_paths) & ARB_PATHS) == set()


def test_polygon_137_fastlane_pfl_tax_higher_than_open_chains():
    poly = CHAIN_SPECS[137]
    assert poly.oev_svr_status == OEV_FASTLANE_PFL_TAX
    for cid in (43114, 196, 14):
        assert poly.mev_tax_share > CHAIN_SPECS[cid].mev_tax_share


def test_gas_cost_model_exact_decimal_formula():
    gm = CHAIN_SPECS[43114].gas_cost_model
    expected_avg = (D(450_000) * D("27") / D(1_000_000_000)) * D("28")
    assert gm.avg_tx_cost_usd == expected_avg
    assert gm.avg_tx_cost_usd == D("0.3402")
    assert gm.revert_tx_cost_usd == D("0.1134")
    assert gm.deploy_cost_usd == D("3.024")


def test_invalid_chain_spec_passive_watchdog_with_arb_path_rejected():
    base = CHAIN_SPECS[9745]
    with pytest.raises(ValueError, match="must not enable arb paths"):
        EvmDropInChainSpec(
            chain_id=9745,
            slug="bad_plasma",
            name="Bad Plasma",
            native_gas_token="XPL",
            supported_paths=(PATH_A_MORPHO_ARB, PATH_C_AAVE_LIQ),
            disallowed_paths=(),
            oev_svr_status=OEV_OPEN_NO_SVR,
            block_time_ms=1000,
            gas_cost_model=base.gas_cost_model,
            recommended_vps_region=VPS_US_EAST_1,
            strategy_mode=STRATEGY_MODE_PASSIVE_LIQ_WATCHDOG,
            monthly_vps_usd=D("15"),
            monthly_rpc_usd=D("25"),
            recommended_gas_float_usd=D("35"),
            liq_accessible_share=D("1"),
            mev_tax_share=D("0.12"),
            crash_convexity_multiplier=D("7.5"),
            flash_fee_bps_min=D("0"),
            flash_fee_bps_fallback=D("5"),
            lending_protocols=("Aave V3",),
            dex_venues=("Pool",),
            baseline_daily_arb_gross_usd=D("0"),
            baseline_daily_liq_gross_usd=D("20"),
            baseline_arb_txs_per_day=D("0"),
            baseline_liq_txs_per_day=D("1"),
            baseline_revert_rate=D("0.10"),
            baseline_daily_vol_usd=D("16"),
        )


def test_invalid_chain_spec_mismatched_bytecode_sha256_rejected():
    base = CHAIN_SPECS[14]
    with pytest.raises(ValueError, match="sealed_executor_bytecode_sha256"):
        EvmDropInChainSpec(
            chain_id=14,
            slug="bad_flare",
            name="Bad Flare",
            native_gas_token="FLR",
            supported_paths=(PATH_B_AAVE_ARB, PATH_C_AAVE_LIQ),
            disallowed_paths=(),
            oev_svr_status=OEV_OPEN_FTSOV2_ZERO_LEAKAGE,
            block_time_ms=1800,
            gas_cost_model=base.gas_cost_model,
            recommended_vps_region=VPS_EU_CENTRAL_1,
            strategy_mode=STRATEGY_MODE_ARB_AND_LIQ,
            monthly_vps_usd=D("20"),
            monthly_rpc_usd=D("35"),
            recommended_gas_float_usd=D("30"),
            liq_accessible_share=D("1"),
            mev_tax_share=D("0.08"),
            crash_convexity_multiplier=D("4.8"),
            flash_fee_bps_min=D("5"),
            flash_fee_bps_fallback=D("5"),
            lending_protocols=("Kinetic",),
            dex_venues=("SparkDEX",),
            baseline_daily_arb_gross_usd=D("18"),
            baseline_daily_liq_gross_usd=D("26"),
            baseline_arb_txs_per_day=D("14"),
            baseline_liq_txs_per_day=D("2"),
            baseline_revert_rate=D("0.10"),
            baseline_daily_vol_usd=D("22"),
            sealed_executor_bytecode_sha256="a" * 64,
        )


# ===========================================================================
# 3. evaluate_dropin_deployment Economics, Plasma Guard & 24h Soak (17 tests)
# ===========================================================================


@pytest.mark.parametrize("chain_id", [43114, 196, 14])
def test_avalanche_xlayer_flare_positive_roi_under_250_infra(chain_id):
    metrics = sample_live_metrics_for_chain(chain_id, now_ms=SAMPLE_NOW_MS)
    ev = evaluate_dropin_deployment(chain_id, metrics, budget_usd=D("250"), now_ms=SAMPLE_NOW_MS)
    assert ev.within_infra_budget is True
    assert ev.covers_full_launch_budget is True
    assert ev.monthly_infra_usd < D("250")
    assert ev.daily_ev_usd > D("0")
    assert ev.monthly_ev_usd == ev.daily_ev_usd * D("30")
    assert ev.monthly_roi_pct > D("0")
    assert ev.annualized_roi_pct > D("0")
    assert ev.infra_payback_days is not None and ev.infra_payback_days > D("0")
    assert ev.capital_payback_days is not None and ev.capital_payback_days > ev.infra_payback_days
    assert ev.crash_day_ev_usd > ev.daily_ev_usd
    assert ev.crash_convexity_ratio > D("1")


def test_hyperevm_dropin_evaluation_reflects_redstone_atom_tail():
    metrics = sample_live_metrics_for_chain(999, now_ms=SAMPLE_NOW_MS)
    ev = evaluate_dropin_deployment(999, metrics, budget_usd=D("250"), now_ms=SAMPLE_NOW_MS)
    assert ev.oev_svr_status == OEV_PARTIAL_REDSTONE_ATOM
    assert ev.recommended_vps_region == VPS_AP_NORTHEAST_1
    expected_liq = D("160") * D("0.20") * (D("1") - D("0.15")) * (D("1") - D("0.22"))
    assert ev.effective_daily_liq_gross_usd == expected_liq
    assert ev.daily_ev_usd > D("0")


def test_plasma_rejects_arb_waste_and_enforces_passive_liq_watchdog():
    metrics = EvmLiveMetrics(
        observed_daily_arb_gross_usd=D("12"),
        observed_daily_liq_gross_usd=D("20"),
        observed_arb_txs_per_day=D("400"),
        observed_liq_txs_per_day=D("1"),
        revert_rate=D("0.10"),
        avg_gas_price_gwei=D("1.2"),
        native_token_price_usd=D("0.50"),
        median_rpc_latency_ms=D("110"),
        rpc_drop_rate=D("0"),
        timestamp_ms=SAMPLE_NOW_MS - 300,
        dry_run_soak_hours=D("24"),
        simulated_profitable_hits=5,
    )
    ev = evaluate_dropin_deployment(9745, metrics, budget_usd=D("200"), now_ms=SAMPLE_NOW_MS)
    assert ev.enforced_strategy_mode == STRATEGY_MODE_PASSIVE_LIQ_WATCHDOG
    assert ev.arb_waste_rejected is True
    assert ev.effective_daily_arb_gross_usd == D("0")
    assert ev.avoided_arb_waste_gas_usd > D("0")
    assert "PLASMA_ARB_WASTE_REJECTED" in ev.reason_codes
    assert ev.daily_ev_usd > D("0")
    assert ev.crash_convexity_ratio > D("7")


@pytest.mark.parametrize("bad_mode", [STRATEGY_MODE_ARB_AND_LIQ, STRATEGY_MODE_ARB_ONLY])
def test_plasma_blocks_explicit_arb_mode_request(bad_mode):
    metrics = EvmLiveMetrics(
        observed_daily_arb_gross_usd=D("5"),
        observed_daily_liq_gross_usd=D("20"),
        observed_arb_txs_per_day=D("10"),
        observed_liq_txs_per_day=D("1"),
        revert_rate=D("0.10"),
        avg_gas_price_gwei=D("1.2"),
        native_token_price_usd=D("0.50"),
        median_rpc_latency_ms=D("110"),
        rpc_drop_rate=D("0"),
        timestamp_ms=SAMPLE_NOW_MS - 300,
        dry_run_soak_hours=D("48"),
        simulated_profitable_hits=10,
        requested_strategy_mode=bad_mode,
    )
    ev = evaluate_dropin_deployment(9745, metrics, budget_usd=D("200"), now_ms=SAMPLE_NOW_MS)
    assert ev.enforced_strategy_mode == STRATEGY_MODE_PASSIVE_LIQ_WATCHDOG
    assert ev.live_arming_recommended is False
    assert ev.readiness_status == "BLOCKED_FAIL_CLOSED"
    assert "PLASMA_PASSIVE_LIQ_WATCHDOG_ONLY" in ev.reason_codes


def test_exact_breakeven_gas_and_ev_identity():
    metrics = sample_live_metrics_for_chain(43114, now_ms=SAMPLE_NOW_MS)
    ev = evaluate_dropin_deployment(43114, metrics, budget_usd=D("250"), now_ms=SAMPLE_NOW_MS)
    gross = ev.effective_daily_arb_gross_usd + ev.effective_daily_liq_gross_usd
    assert ev.daily_ev_usd == gross - ev.expected_daily_gas_cost_usd - ev.daily_infra_amortized_usd
    assert ev.breakeven_daily_gas_usd == gross - ev.daily_infra_amortized_usd
    total_txs = metrics.observed_arb_txs_per_day + metrics.observed_liq_txs_per_day
    with mod.localcontext(mod._CTX):
        assert ev.breakeven_gas_per_tx_usd == ev.breakeven_daily_gas_usd / total_txs


@pytest.mark.parametrize("soak_hours", [D("0"), D("1"), D("12"), D("23.9999")])
def test_never_recommends_live_arming_without_24h_dry_run_soak(soak_hours):
    metrics = sample_live_metrics_for_chain(14, now_ms=SAMPLE_NOW_MS, dry_run_soak_hours=soak_hours)
    ev = evaluate_dropin_deployment(14, metrics, budget_usd=D("250"), now_ms=SAMPLE_NOW_MS)
    assert ev.soak_24h_completed is False
    assert ev.live_arming_recommended is False
    assert ev.ships_disarmed is True
    assert ev.requires_explicit_owner_approval is True
    assert ev.readiness_status == "DRY_RUN_SOAK_REQUIRED"
    assert "DRY_RUN_24H_SOAK_INCOMPLETE" in ev.reason_codes


def test_24h_soak_complete_with_all_gates_ready_for_owner_approval():
    metrics = sample_live_metrics_for_chain(14, now_ms=SAMPLE_NOW_MS, dry_run_soak_hours=D("24"))
    ev = evaluate_dropin_deployment(14, metrics, budget_usd=D("250"), now_ms=SAMPLE_NOW_MS)
    assert ev.soak_24h_completed is True
    assert ev.live_arming_recommended is True
    assert ev.requires_explicit_owner_approval is True
    assert ev.ships_disarmed is True
    assert ev.readiness_status == "READY_FOR_OWNER_APPROVAL"
    assert all(item.passed for item in ev.readiness_checklist)


def test_bytecode_mismatch_blocks_readiness_fail_closed():
    base = sample_live_metrics_for_chain(196, now_ms=SAMPLE_NOW_MS, dry_run_soak_hours=D("48"))
    bad = EvmLiveMetrics(
        observed_daily_arb_gross_usd=base.observed_daily_arb_gross_usd,
        observed_daily_liq_gross_usd=base.observed_daily_liq_gross_usd,
        observed_arb_txs_per_day=base.observed_arb_txs_per_day,
        observed_liq_txs_per_day=base.observed_liq_txs_per_day,
        revert_rate=base.revert_rate,
        avg_gas_price_gwei=base.avg_gas_price_gwei,
        native_token_price_usd=base.native_token_price_usd,
        median_rpc_latency_ms=base.median_rpc_latency_ms,
        rpc_drop_rate=base.rpc_drop_rate,
        timestamp_ms=base.timestamp_ms,
        dry_run_soak_hours=D("48"),
        simulated_profitable_hits=20,
        bytecode_sha256="deadbeef" * 8,
    )
    ev = evaluate_dropin_deployment(196, bad, budget_usd=D("250"), now_ms=SAMPLE_NOW_MS)
    assert ev.live_arming_recommended is False
    assert ev.readiness_status == "BLOCKED_FAIL_CLOSED"
    assert "SEALED_BYTECODE_MISMATCH" in ev.reason_codes


def test_high_rpc_latency_or_drops_blocks_readiness():
    raw = {
        "observed_daily_arb_gross_usd": "20",
        "observed_daily_liq_gross_usd": "30",
        "observed_arb_txs_per_day": "10",
        "observed_liq_txs_per_day": "2",
        "revert_rate": "0.10",
        "avg_gas_price_gwei": "30",
        "native_token_price_usd": "0.025",
        "median_rpc_latency_ms": "450",
        "rpc_drop_rate": "0.02",
        "timestamp_ms": SAMPLE_NOW_MS - 100,
        "dry_run_soak_hours": "30",
        "simulated_profitable_hits": 0,
    }
    ev = evaluate_dropin_deployment(14, raw, budget_usd=D("250"), now_ms=SAMPLE_NOW_MS)
    assert ev.live_arming_recommended is False
    assert "RPC_LATENCY_EXCEEDS_400MS" in ev.reason_codes
    assert "RPC_DROPS_DETECTED" in ev.reason_codes
    assert "NO_DRY_RUN_SIM_HITS" in ev.reason_codes


def test_insufficient_budget_and_negative_ev_fail_readiness():
    raw = {
        "observed_daily_arb_gross_usd": "1",
        "observed_daily_liq_gross_usd": "0",
        "observed_arb_txs_per_day": "50",
        "observed_liq_txs_per_day": "0",
        "revert_rate": "0.50",
        "avg_gas_price_gwei": "27",
        "native_token_price_usd": "28",
        "median_rpc_latency_ms": "120",
        "rpc_drop_rate": "0",
        "timestamp_ms": SAMPLE_NOW_MS - 100,
        "dry_run_soak_hours": "36",
        "simulated_profitable_hits": 1,
    }
    ev = evaluate_dropin_deployment(43114, raw, budget_usd=D("20"), now_ms=SAMPLE_NOW_MS)
    assert ev.within_infra_budget is False
    assert ev.daily_ev_usd < D("0")
    assert ev.infra_payback_days is None
    assert ev.capital_payback_days is None
    assert ev.live_arming_recommended is False
    assert "INFRA_BUDGET_INSUFFICIENT" in ev.reason_codes
    assert "NON_POSITIVE_DAILY_EV" in ev.reason_codes


def test_unknown_chain_id_and_missing_mapping_fields_rejected():
    metrics = sample_live_metrics_for_chain(14, now_ms=SAMPLE_NOW_MS)
    with pytest.raises(ValueError, match="Unsupported drop-in chain_id"):
        evaluate_dropin_deployment(1, metrics, budget_usd=D("250"), now_ms=SAMPLE_NOW_MS)
    with pytest.raises(MultichainTelemetryError, match="missing required field"):
        evaluate_dropin_deployment(14, {"timestamp_ms": SAMPLE_NOW_MS}, budget_usd=D("250"))


# ===========================================================================
# 4. Sui Zero-Contract PTB Two-Way LST Arb Simulator (15 tests)
# ===========================================================================


@pytest.mark.parametrize(
    ("lst_symbol", "dex_venue", "expected_proto"),
    [
        ("sSUI", "cetus", "SpringSui"),
        ("haSUI", "bluefin", "Haedal"),
        ("stSUI", "deepbook_v3", "AlphaFi"),
    ],
)
def test_sui_ptb_discount_buy_instant_unstake_all_lsts_and_dexs(
    lst_symbol, dex_venue, expected_proto
):
    opp = SuiLstPtbOpportunity(
        opportunity_id=f"disc-{lst_symbol}-{dex_venue}",
        lst_symbol=lst_symbol,
        dex_venue=dex_venue,
        fair_exchange_rate_sui_per_lst=D("1.0500"),
        dex_spot_price_sui_per_lst=D("1.0430"),
        sui_price_usd=D("3.50"),
        flash_borrow_sui=D("10000"),
        dex_fee_bps=D("5"),
        dex_slippage_bps=D("2"),
        unstake_fee_bps=D("5"),
        gas_units_mist=4_500_000,
        shio_tip_sui=D("1.0"),
        min_profit_usd=D("5"),
        timestamp_ms=SAMPLE_NOW_MS - 100,
    )
    res = simulate_sui_ptb_cycle(opp, now_ms=SAMPLE_NOW_MS)
    assert res.direction == DIR_DISCOUNT_BUY_INSTANT_UNSTAKE
    assert res.lst_protocol == expected_proto
    assert res.contracts_deployed == 0
    assert res.flash_loan_provider == "deepbook_v3"
    assert res.flash_loan_fee_bps == D("0")
    assert res.flash_loan_fee_usd == D("0")
    assert res.mint_fee_usd == D("0")
    assert res.unstake_fee_usd > D("0")
    assert res.sui_gas_sui == D(4_500_000) / MIST_PER_SUI
    assert res.sui_gas_usd == res.sui_gas_sui * D("3.50")
    assert res.shio_tip_usd == D("3.50")
    # Exact additive conservation identity
    assert res.net_profit_usd == (
        res.gross_arb_usd
        - res.dex_fee_usd
        - res.unstake_fee_usd
        - res.sui_gas_usd
        - res.shio_tip_usd
    )
    assert res.net_profit_usd >= res.min_profit_usd
    assert res.action == ACTION_EXECUTE_PTB
    assert res.executable is True
    assert any("instant_unstake" in c for c in res.ptb_commands)


@pytest.mark.parametrize(
    ("lst_symbol", "dex_venue", "mint_fee_bps"),
    [
        ("sSUI", "cetus", D("0")),
        ("haSUI", "bluefin", D("0")),
        ("stSUI", "deepbook_v3", D("3")),
    ],
)
def test_sui_ptb_premium_mint_sell_direction_all_lsts(lst_symbol, dex_venue, mint_fee_bps):
    opp = SuiLstPtbOpportunity(
        opportunity_id=f"prem-{lst_symbol}-{dex_venue}",
        lst_symbol=lst_symbol,
        dex_venue=dex_venue,
        fair_exchange_rate_sui_per_lst=D("1.0500"),
        dex_spot_price_sui_per_lst=D("1.0580"),
        sui_price_usd=D("3.50"),
        flash_borrow_sui=D("10000"),
        dex_fee_bps=D("5"),
        dex_slippage_bps=D("3"),
        mint_fee_bps=mint_fee_bps,
        gas_units_mist=4_200_000,
        shio_tip_sui=D("1.0"),
        min_profit_usd=D("5"),
        timestamp_ms=SAMPLE_NOW_MS - 100,
    )
    res = simulate_sui_ptb_cycle(opp, now_ms=SAMPLE_NOW_MS)
    assert res.direction == DIR_PREMIUM_MINT_SELL
    assert res.contracts_deployed == 0
    assert res.flash_loan_fee_usd == D("0")
    assert res.unstake_fee_usd == D("0")
    if mint_fee_bps == D("0"):
        assert res.mint_fee_usd == D("0")
        assert res.net_profit_usd == (
            res.gross_arb_usd
            - res.dex_fee_usd
            - res.unstake_fee_usd
            - res.sui_gas_usd
            - res.shio_tip_usd
        )
    else:
        assert res.mint_fee_usd > D("0")
        assert res.net_profit_usd == (
            res.gross_arb_usd
            - res.dex_fee_usd
            - res.mint_fee_usd
            - res.unstake_fee_usd
            - res.sui_gas_usd
            - res.shio_tip_usd
        )
    assert res.action == ACTION_EXECUTE_PTB
    assert res.executable is True
    assert "mint_" in res.ptb_commands[1]
    assert "swap_" in res.ptb_commands[2]


def test_sui_ptb_exact_hand_calculated_discount_numbers():
    # Q = 1000 SUI, P_nav = 1.05, P_spot = 1.00 => S0 = 1050, gross_arb = 50 SUI
    # dex_fee = 10 bps => S1 = 1050 * 0.999 = 1048.95, dex_fee = 1.05 SUI
    # unstake_fee = 5 bps => S2 = 1048.95 * 0.9995 = 1048.425525, unstake_fee = 0.524475 SUI
    # gas = 1_000_000 MIST = 0.001 SUI, shio_tip = 2 SUI, sui_px = $4
    opp = SuiLstPtbOpportunity(
        opportunity_id="exact-disc",
        lst_symbol="sSUI",
        dex_venue="cetus",
        fair_exchange_rate_sui_per_lst=D("1.05"),
        dex_spot_price_sui_per_lst=D("1.00"),
        sui_price_usd=D("4"),
        flash_borrow_sui=D("1000"),
        dex_fee_bps=D("10"),
        dex_slippage_bps=D("0"),
        unstake_fee_bps=D("5"),
        gas_units_mist=1_000_000,
        shio_tip_sui=D("2"),
        min_profit_usd=D("10"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = simulate_sui_ptb_cycle(opp, now_ms=SAMPLE_NOW_MS)
    assert res.gross_arb_usd == D("200")
    assert res.dex_fee_usd == D("4.2")
    assert res.unstake_fee_usd == D("2.0979")
    assert res.sui_gas_usd == D("0.004")
    assert res.shio_tip_usd == D("8")
    assert res.net_profit_usd == D("185.6981")
    assert res.executable is True


def test_sui_ptb_exact_hand_calculated_premium_numbers():
    # Q = 1000 SUI, P_nav = 1.00, P_spot = 1.04 => S0 = 1040, gross_arb = 40 SUI
    # mint_fee = 0 bps => S1 = 1040
    # dex_fee = 5 bps => S2 = 1040 * 0.9995 = 1039.48, dex_fee = 0.52 SUI
    # gas = 2_000_000 MIST = 0.002 SUI, shio_tip = 1 SUI, sui_px = $3
    opp = SuiLstPtbOpportunity(
        opportunity_id="exact-prem",
        lst_symbol="haSUI",
        dex_venue="bluefin",
        fair_exchange_rate_sui_per_lst=D("1.00"),
        dex_spot_price_sui_per_lst=D("1.04"),
        sui_price_usd=D("3"),
        flash_borrow_sui=D("1000"),
        dex_fee_bps=D("5"),
        dex_slippage_bps=D("0"),
        mint_fee_bps=D("0"),
        gas_units_mist=2_000_000,
        shio_tip_sui=D("1"),
        min_profit_usd=D("5"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = simulate_sui_ptb_cycle(opp, now_ms=SAMPLE_NOW_MS)
    assert res.gross_arb_usd == D("120")
    assert res.dex_fee_usd == D("1.56")
    assert res.unstake_fee_usd == D("0")
    assert res.mint_fee_usd == D("0")
    assert res.sui_gas_usd == D("0.006")
    assert res.shio_tip_usd == D("3")
    assert res.net_profit_usd == D("115.434")
    assert res.executable is True


def test_sui_ptb_parity_skips_cleanly():
    opp = SuiLstPtbOpportunity(
        opportunity_id="parity",
        lst_symbol="sSUI",
        dex_venue="cetus",
        fair_exchange_rate_sui_per_lst=D("1.05"),
        dex_spot_price_sui_per_lst=D("1.05"),
        sui_price_usd=D("3.50"),
        flash_borrow_sui=D("5000"),
        gas_units_mist=4_000_000,
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = simulate_sui_ptb_cycle(opp, now_ms=SAMPLE_NOW_MS)
    assert res.direction == DIR_NO_ARB_PARITY
    assert res.action == ACTION_SKIP
    assert res.executable is False
    assert res.reason_code == "NO_SPREAD_AT_PARITY"


def test_sui_ptb_below_min_profit_skips():
    opp = sample_sui_lst_opportunities(SAMPLE_NOW_MS)[3]
    res = simulate_sui_ptb_cycle(opp, now_ms=SAMPLE_NOW_MS)
    assert res.action == ACTION_SKIP
    assert res.executable is False
    assert res.reason_code == "BELOW_MIN_PROFIT"
    assert res.net_profit_usd < res.min_profit_usd


def test_sui_ptb_instant_unstake_buffer_guard():
    opp = SuiLstPtbOpportunity(
        opportunity_id="buf-cap",
        lst_symbol="sSUI",
        dex_venue="cetus",
        fair_exchange_rate_sui_per_lst=D("1.0500"),
        dex_spot_price_sui_per_lst=D("1.0400"),
        sui_price_usd=D("3.50"),
        flash_borrow_sui=D("10000"),
        gas_units_mist=4_000_000,
        instant_unstake_buffer_sui=D("5000"),
        min_profit_usd=D("1"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = simulate_sui_ptb_cycle(opp, now_ms=SAMPLE_NOW_MS)
    assert res.action == ACTION_SKIP
    assert res.executable is False
    assert res.reason_code == "INSUFFICIENT_INSTANT_UNSTAKE_BUFFER"


def test_sui_ptb_shio_tip_share_mode():
    opp = SuiLstPtbOpportunity(
        opportunity_id="shio-share",
        lst_symbol="sSUI",
        dex_venue="cetus",
        fair_exchange_rate_sui_per_lst=D("1.05"),
        dex_spot_price_sui_per_lst=D("1.03"),
        sui_price_usd=D("3.50"),
        flash_borrow_sui=D("5000"),
        dex_fee_bps=D("5"),
        unstake_fee_bps=D("5"),
        gas_units_mist=4_000_000,
        shio_tip_sui=D("0"),
        shio_tip_share=D("0.40"),
        min_profit_usd=D("5"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = simulate_sui_ptb_cycle(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    pre_tip = res.gross_arb_usd - res.dex_fee_usd - res.unstake_fee_usd - res.sui_gas_usd
    assert res.shio_tip_usd == pre_tip * D("0.40")
    assert res.net_profit_usd == pre_tip - res.shio_tip_usd


def test_sui_ptb_aliases_and_unknown_venue_rejected():
    res = simulate_sui_ptb_cycle(
        {
            "opportunity_id": "alias-check",
            "lst_symbol": "SpringSui_sSUI",
            "dex_venue": "DeepBook",
            "fair_exchange_rate_sui_per_lst": "1.05",
            "dex_spot_price_sui_per_lst": "1.04",
            "sui_price_usd": "3.50",
            "flash_borrow_sui": "5000",
            "gas_units_mist": 4_000_000,
            "timestamp_ms": SAMPLE_NOW_MS,
        },
        now_ms=SAMPLE_NOW_MS,
    )
    assert res.lst_symbol == "sSUI"
    assert res.dex_venue == "deepbook_v3"
    assert res.executable is True

    with pytest.raises(ValueError, match="Unsupported Sui LST"):
        SuiLstPtbOpportunity(
            opportunity_id="bad-lst",
            lst_symbol="fakeSUI",
            dex_venue="cetus",
            fair_exchange_rate_sui_per_lst=D("1.05"),
            dex_spot_price_sui_per_lst=D("1.04"),
            sui_price_usd=D("3.50"),
            flash_borrow_sui=D("1000"),
            gas_units_mist=4_000_000,
            timestamp_ms=SAMPLE_NOW_MS,
        )


# ===========================================================================
# 5. Sui Lending Liquidation PTB Simulator (12 tests)
# ===========================================================================


@pytest.mark.parametrize("protocol", ["current", "suilend", "navi", "fluid_sui", "bucket_v2"])
def test_sui_liquidation_all_five_protocols_execute_and_conserve(protocol):
    opp = SuiLiquidationPtbOpportunity(
        opportunity_id=f"liq-{protocol}",
        protocol=protocol,
        collateral_asset="SUI",
        debt_asset="USDC",
        health_factor=D("0.96"),
        collateral_value_usd=D("40000"),
        debt_value_usd=D("30000"),
        collateral_unwind_slippage_bps=D("25"),
        sui_price_usd=D("3.50"),
        gas_units_mist=6_000_000,
        shio_bid_share=D("0.45"),
        min_profit_usd=D("5"),
        timestamp_ms=SAMPLE_NOW_MS - 100,
    )
    res = simulate_sui_liquidation_ptb(opp, now_ms=SAMPLE_NOW_MS)
    assert res.protocol == protocol
    assert res.contracts_deployed == 0
    assert res.execution_primitive == "SUI_PTB_SHIO_SOFT_BUNDLE"
    assert res.flash_loan_fee_bps == D("0")
    assert res.flash_loan_fee_usd == D("0")
    assert res.action == ACTION_EXECUTE_PTB
    assert res.executable is True
    assert res.shio_bid_usd == res.pre_bid_surplus_usd * D("0.45")
    # Exact additive conservation
    assert res.net_profit_usd == (
        res.gross_bonus_usd
        - res.protocol_fee_usd
        - res.unwind_slippage_usd
        - res.unwind_dex_fee_usd
        - res.flash_loan_fee_usd
        - res.sui_gas_usd
        - res.shio_bid_usd
    )
    assert res.net_profit_usd >= res.min_profit_usd


def test_sui_liquidation_exact_close_factor_standard_vs_deep():
    # Suilend: standard CF = 0.20 (HF >= 0.90), deep CF = 1.00 (HF < 0.90)
    std = simulate_sui_liquidation_ptb(
        SuiLiquidationPtbOpportunity(
            opportunity_id="suilend-std",
            protocol="suilend",
            collateral_asset="SUI",
            debt_asset="USDC",
            health_factor=D("0.94"),
            collateral_value_usd=D("60000"),
            debt_value_usd=D("40000"),
            collateral_unwind_slippage_bps=D("20"),
            sui_price_usd=D("3.50"),
            gas_units_mist=5_000_000,
            shio_bid_share=D("0.50"),
            timestamp_ms=SAMPLE_NOW_MS,
        ),
        now_ms=SAMPLE_NOW_MS,
    )
    deep = simulate_sui_liquidation_ptb(
        SuiLiquidationPtbOpportunity(
            opportunity_id="suilend-deep",
            protocol="suilend",
            collateral_asset="SUI",
            debt_asset="USDC",
            health_factor=D("0.88"),
            collateral_value_usd=D("60000"),
            debt_value_usd=D("40000"),
            collateral_unwind_slippage_bps=D("20"),
            sui_price_usd=D("3.50"),
            gas_units_mist=5_000_000,
            shio_bid_share=D("0.50"),
            timestamp_ms=SAMPLE_NOW_MS,
        ),
        now_ms=SAMPLE_NOW_MS,
    )
    assert std.close_factor == D("0.20")
    assert std.repay_debt_usd == D("8000")
    assert deep.close_factor == D("1.00")
    assert deep.repay_debt_usd == D("40000")
    assert deep.net_profit_usd > std.net_profit_usd


def test_sui_liquidation_caps_repay_at_collateral_capacity():
    # debt=10000, CF=1.00, bonus=500bps -> collateral=10290 => max_repay = 10290 / 1.05 = 9800
    res = simulate_sui_liquidation_ptb(
        SuiLiquidationPtbOpportunity(
            opportunity_id="col-cap",
            protocol="bucket_v2",
            collateral_asset="SUI",
            debt_asset="BUCK",
            health_factor=D("0.92"),
            collateral_value_usd=D("10290"),
            debt_value_usd=D("10000"),
            liquidation_bonus_bps=D("500"),
            protocol_cut_bps=D("0"),
            collateral_unwind_slippage_bps=D("10"),
            dex_unwind_fee_bps=D("5"),
            sui_price_usd=D("4"),
            gas_units_mist=5_000_000,
            shio_bid_share=D("0.50"),
            timestamp_ms=SAMPLE_NOW_MS,
        ),
        now_ms=SAMPLE_NOW_MS,
    )
    assert res.repay_debt_usd == D("9800")
    assert res.gross_seized_collateral_usd == D("10290")
    assert res.gross_bonus_usd == D("490")


def test_sui_liquidation_healthy_position_fails_closed():
    opp = sample_sui_liquidation_opportunities(SAMPLE_NOW_MS)[-1]
    res = simulate_sui_liquidation_ptb(opp, now_ms=SAMPLE_NOW_MS)
    assert res.action == ACTION_SKIP
    assert res.executable is False
    assert res.reason_code == "POSITION_HEALTHY_HF_GE_1"
    assert res.repay_debt_usd == D("0")
    assert res.net_profit_usd == D("0")


def test_sui_liquidation_bad_debt_insolvent_refused():
    res = simulate_sui_liquidation_ptb(
        SuiLiquidationPtbOpportunity(
            opportunity_id="bad-debt",
            protocol="navi",
            collateral_asset="SUI",
            debt_asset="USDC",
            health_factor=D("0.70"),
            collateral_value_usd=D("19000"),
            debt_value_usd=D("20000"),
            collateral_unwind_slippage_bps=D("20"),
            sui_price_usd=D("3.50"),
            gas_units_mist=5_000_000,
            shio_bid_share=D("0.40"),
            timestamp_ms=SAMPLE_NOW_MS,
        ),
        now_ms=SAMPLE_NOW_MS,
    )
    assert res.action == ACTION_SKIP
    assert res.executable is False
    assert res.reason_code == "BAD_DEBT_INSOLVENT"
    assert res.net_profit_usd == D("0")


def test_sui_liquidation_high_slippage_negative_surplus_skips():
    res = simulate_sui_liquidation_ptb(
        SuiLiquidationPtbOpportunity(
            opportunity_id="high-slip",
            protocol="fluid_sui",
            collateral_asset="SUI",
            debt_asset="USDC",
            health_factor=D("0.96"),
            collateral_value_usd=D("12000"),
            debt_value_usd=D("10000"),
            collateral_unwind_slippage_bps=D("600"),
            sui_price_usd=D("3.50"),
            gas_units_mist=5_000_000,
            shio_bid_share=D("0.40"),
            timestamp_ms=SAMPLE_NOW_MS,
        ),
        now_ms=SAMPLE_NOW_MS,
    )
    assert res.action == ACTION_SKIP
    assert res.executable is False
    assert res.reason_code == "NEGATIVE_PRE_BID_SURPLUS"
    assert res.shio_bid_usd == D("0")
    assert res.pre_bid_surplus_usd < D("0")


def test_sui_liquidation_shio_bid_squeezes_below_min_profit():
    res = simulate_sui_liquidation_ptb(
        SuiLiquidationPtbOpportunity(
            opportunity_id="shio-squeeze",
            protocol="current",
            collateral_asset="SUI",
            debt_asset="USDC",
            health_factor=D("0.96"),
            collateral_value_usd=D("2500"),
            debt_value_usd=D("2000"),
            collateral_unwind_slippage_bps=D("20"),
            sui_price_usd=D("3.50"),
            gas_units_mist=5_000_000,
            shio_bid_share=D("0.95"),
            min_profit_usd=D("5"),
            timestamp_ms=SAMPLE_NOW_MS,
        ),
        now_ms=SAMPLE_NOW_MS,
    )
    assert res.action == ACTION_SKIP
    assert res.executable is False
    assert res.reason_code == "BELOW_MIN_PROFIT_AFTER_SHIO_BID"


def test_sui_liquidation_shio_min_bid_exceeds_surplus_skips():
    res = simulate_sui_liquidation_ptb(
        SuiLiquidationPtbOpportunity(
            opportunity_id="shio-floor-exceed",
            protocol="current",
            collateral_asset="SUI",
            debt_asset="USDC",
            health_factor=D("0.96"),
            collateral_value_usd=D("2500"),
            debt_value_usd=D("2000"),
            collateral_unwind_slippage_bps=D("20"),
            sui_price_usd=D("3.50"),
            gas_units_mist=5_000_000,
            shio_bid_share=D("0.10"),
            shio_min_bid_usd=D("500"),
            min_profit_usd=D("1"),
            timestamp_ms=SAMPLE_NOW_MS,
        ),
        now_ms=SAMPLE_NOW_MS,
    )
    assert res.action == ACTION_SKIP
    assert res.executable is False
    assert res.reason_code == "SHIO_MIN_BID_EXCEEDS_SURPLUS"


# ===========================================================================
# 6. Multi-Venue Expansion Planner (9 tests)
# ===========================================================================


@pytest.mark.parametrize(
    ("infra_cap", "float_cap"),
    [
        (D("100"), D("60")),
        (D("200"), D("150")),
        (D("250"), D("225")),
        (D("500"), D("400")),
    ],
)
def test_expansion_plan_strictly_respects_hard_budget_caps(infra_cap, float_cap):
    plan = build_expansion_plan(infra_cap, float_cap)
    assert plan.used_monthly_infra_usd <= infra_cap
    assert plan.used_gas_float_usd <= float_cap
    assert plan.remaining_monthly_infra_usd == infra_cap - plan.used_monthly_infra_usd
    assert plan.remaining_gas_float_usd == float_cap - plan.used_gas_float_usd
    assert plan.remaining_monthly_infra_usd >= D("0")
    assert plan.remaining_gas_float_usd >= D("0")
    assert plan.live_arming_permitted is False
    assert len(plan.selected_venues) >= 1
    assert plan.portfolio_daily_net_ev_usd > D("0")
    assert plan.portfolio_annualized_sharpe > D("0")


def test_expansion_plan_combines_evm_dropin_and_sui_ptb():
    plan = build_expansion_plan(D("250"), D("225"))
    assert plan.status == "PLAN_READY"
    assert plan.includes_sui_ptb is True
    assert plan.includes_evm_dropin is True
    ids = {v.venue_id for v in plan.selected_venues}
    assert "sui:zero_contract_ptb" in ids
    # Polygon PoS FastLane drag should not beat high-Sharpe open venues at $250 cap
    assert "evm:polygon_pos" not in ids


def test_expansion_plan_zero_or_tiny_cap_returns_empty_cleanly():
    plan_zero = build_expansion_plan(D("0"), D("0"))
    assert plan_zero.selected_venues == ()
    assert plan_zero.status == "NO_FEASIBLE_VENUE_WITHIN_CAP"
    assert plan_zero.portfolio_daily_net_ev_usd == D("0")
    assert plan_zero.portfolio_infra_payback_days is None

    plan_tiny = build_expansion_plan(D("10"), D("10"))
    assert plan_tiny.selected_venues == ()
    assert plan_tiny.status == "NO_FEASIBLE_VENUE_WITHIN_CAP"


def test_expansion_plan_excludes_negative_ev_and_low_roi_candidates():
    cands = (
        VenueExpansionCandidate(
            venue_id="good",
            name="Good Venue",
            venue_family="SUI_PTB",
            chain_id=None,
            strategy_mode="PTB",
            oev_svr_status="OPEN_NO_SVR",
            recommended_vps_region=VPS_AP_SOUTHEAST_1,
            monthly_infra_usd=D("50"),
            gas_float_usd=D("30"),
            deploy_cost_usd=D("0"),
            expected_daily_net_ev_usd=D("20"),
            daily_vol_usd=D("10"),
            crash_convexity_multiplier=D("4"),
            contracts_deployed=0,
        ),
        VenueExpansionCandidate(
            venue_id="neg",
            name="Negative Venue",
            venue_family="EVM_DROPIN",
            chain_id=137,
            strategy_mode=STRATEGY_MODE_ARB_AND_LIQ,
            oev_svr_status=OEV_FASTLANE_PFL_TAX,
            recommended_vps_region=VPS_EU_CENTRAL_1,
            monthly_infra_usd=D("40"),
            gas_float_usd=D("20"),
            deploy_cost_usd=D("1"),
            expected_daily_net_ev_usd=D("-5"),
            daily_vol_usd=D("15"),
            crash_convexity_multiplier=D("2"),
            contracts_deployed=1,
        ),
    )
    plan = build_expansion_plan(D("200"), D("200"), candidates=cands)
    assert [v.venue_id for v in plan.selected_venues] == ["good"]
    assert any(e["venue_id"] == "neg" and e["reason"] == "NON_POSITIVE_EV" for e in plan.excluded_venues)


def test_expansion_plan_2d_knapsack_beats_naive_greedy():
    # Classic 2D knapsack case: venue A costs 60 infra / 60 float (EV 20, vol 10),
    # venues B & C each cost 50 infra / 50 float (EV 18, vol 10) -> B+C fits 100/100 and dominates A!
    cands = (
        VenueExpansionCandidate(
            venue_id="a",
            name="A",
            venue_family="EVM_DROPIN",
            chain_id=43114,
            strategy_mode=STRATEGY_MODE_ARB_AND_LIQ,
            oev_svr_status=OEV_OPEN_NO_SVR,
            recommended_vps_region=VPS_US_EAST_1,
            monthly_infra_usd=D("60"),
            gas_float_usd=D("60"),
            deploy_cost_usd=D("1"),
            expected_daily_net_ev_usd=D("20"),
            daily_vol_usd=D("10"),
            crash_convexity_multiplier=D("4"),
            contracts_deployed=1,
        ),
        VenueExpansionCandidate(
            venue_id="b",
            name="B",
            venue_family="EVM_DROPIN",
            chain_id=14,
            strategy_mode=STRATEGY_MODE_ARB_AND_LIQ,
            oev_svr_status=OEV_OPEN_FTSOV2_ZERO_LEAKAGE,
            recommended_vps_region=VPS_EU_CENTRAL_1,
            monthly_infra_usd=D("50"),
            gas_float_usd=D("50"),
            deploy_cost_usd=D("1"),
            expected_daily_net_ev_usd=D("18"),
            daily_vol_usd=D("10"),
            crash_convexity_multiplier=D("4"),
            contracts_deployed=1,
        ),
        VenueExpansionCandidate(
            venue_id="c",
            name="C",
            venue_family="SUI_PTB",
            chain_id=None,
            strategy_mode="PTB",
            oev_svr_status="SHIO",
            recommended_vps_region=VPS_AP_SOUTHEAST_1,
            monthly_infra_usd=D("50"),
            gas_float_usd=D("50"),
            deploy_cost_usd=D("0"),
            expected_daily_net_ev_usd=D("18"),
            daily_vol_usd=D("10"),
            crash_convexity_multiplier=D("4"),
            contracts_deployed=0,
        ),
    )
    plan = build_expansion_plan(D("100"), D("100"), candidates=cands)
    assert {v.venue_id for v in plan.selected_venues} == {"b", "c"}
    assert plan.used_monthly_infra_usd == D("100")
    assert plan.used_gas_float_usd == D("100")


def test_expansion_plan_large_candidate_set_greedy_fallback_respects_caps():
    cands = tuple(
        VenueExpansionCandidate(
            venue_id=f"v-{i:02d}",
            name=f"Venue {i}",
            venue_family="EVM_DROPIN" if i % 2 == 0 else "SUI_PTB",
            chain_id=(1000 + i) if i % 2 == 0 else None,
            strategy_mode=STRATEGY_MODE_ARB_AND_LIQ,
            oev_svr_status=OEV_OPEN_NO_SVR,
            recommended_vps_region=VPS_US_EAST_1,
            monthly_infra_usd=D("30"),
            gas_float_usd=D("20"),
            deploy_cost_usd=D("0.5"),
            expected_daily_net_ev_usd=D(str(10 + i)),
            daily_vol_usd=D("12"),
            crash_convexity_multiplier=D("3"),
            contracts_deployed=1 if i % 2 == 0 else 0,
        )
        for i in range(18)
    )
    plan = build_expansion_plan(D("120"), D("80"), candidates=cands)
    assert len(plan.selected_venues) == 4
    assert plan.used_monthly_infra_usd <= D("120")
    assert plan.used_gas_float_usd <= D("80")


# ===========================================================================
# 7. Fail-Closed NaN / Inf / Negative / Stale / Future / Three-Plane (14 tests)
# ===========================================================================


@pytest.mark.parametrize(
    "bad_val",
    [D("NaN"), D("sNaN"), D("Infinity"), D("-Infinity"), float("nan"), float("inf"), True, None],
)
def test_nan_inf_bool_none_rejected_in_budget_and_planner(bad_val):
    metrics = sample_live_metrics_for_chain(14, now_ms=SAMPLE_NOW_MS)
    with pytest.raises(ValueError):
        evaluate_dropin_deployment(14, metrics, budget_usd=bad_val, now_ms=SAMPLE_NOW_MS)
    with pytest.raises(ValueError):
        build_expansion_plan(bad_val, D("100"))
    with pytest.raises(ValueError):
        build_expansion_plan(D("100"), bad_val)


@pytest.mark.parametrize("bad_val", [D("NaN"), D("Infinity"), D("-1"), D("0")])
def test_sui_ptb_rejects_non_finite_and_non_positive_inputs(bad_val):
    with pytest.raises(ValueError):
        SuiLstPtbOpportunity(
            opportunity_id="bad",
            lst_symbol="sSUI",
            dex_venue="cetus",
            fair_exchange_rate_sui_per_lst=bad_val,
            dex_spot_price_sui_per_lst=D("1.04"),
            sui_price_usd=D("3.50"),
            flash_borrow_sui=D("1000"),
            gas_units_mist=4_000_000,
            timestamp_ms=SAMPLE_NOW_MS,
        )


def test_sui_liq_rejects_negative_slippage_and_invalid_shio_share():
    with pytest.raises(ValueError):
        SuiLiquidationPtbOpportunity(
            opportunity_id="bad-slip",
            protocol="suilend",
            collateral_asset="SUI",
            debt_asset="USDC",
            health_factor=D("0.95"),
            collateral_value_usd=D("10000"),
            debt_value_usd=D("8000"),
            collateral_unwind_slippage_bps=D("-1"),
            sui_price_usd=D("3.50"),
            gas_units_mist=5_000_000,
            shio_bid_share=D("0.40"),
            timestamp_ms=SAMPLE_NOW_MS,
        )
    with pytest.raises(ValueError):
        SuiLiquidationPtbOpportunity(
            opportunity_id="bad-share",
            protocol="suilend",
            collateral_asset="SUI",
            debt_asset="USDC",
            health_factor=D("0.95"),
            collateral_value_usd=D("10000"),
            debt_value_usd=D("8000"),
            collateral_unwind_slippage_bps=D("20"),
            sui_price_usd=D("3.50"),
            gas_units_mist=5_000_000,
            shio_bid_share=D("1.00"),
            timestamp_ms=SAMPLE_NOW_MS,
        )


def test_evm_stale_and_future_telemetry_fail_closed():
    stale = sample_live_metrics_for_chain(43114, now_ms=SAMPLE_NOW_MS - 120_000, dry_run_soak_hours=D("30"))
    ev_stale = evaluate_dropin_deployment(
        43114, stale, budget_usd=D("250"), now_ms=SAMPLE_NOW_MS, max_metrics_age_ms=60_000
    )
    assert ev_stale.live_arming_recommended is False
    assert ev_stale.readiness_status == "BLOCKED_FAIL_CLOSED"
    assert ev_stale.daily_ev_usd == D("0")
    assert "STALE_TELEMETRY" in ev_stale.reason_codes

    future = sample_live_metrics_for_chain(43114, now_ms=SAMPLE_NOW_MS + 10_000, dry_run_soak_hours=D("30"))
    ev_fut = evaluate_dropin_deployment(
        43114, future, budget_usd=D("250"), now_ms=SAMPLE_NOW_MS, max_metrics_age_ms=60_000
    )
    assert ev_fut.live_arming_recommended is False
    assert ev_fut.readiness_status == "BLOCKED_FAIL_CLOSED"
    assert "FUTURE_DATED_TELEMETRY" in ev_fut.reason_codes


def test_sui_ptb_and_liq_stale_and_future_telemetry_fail_closed():
    lst_stale = SuiLstPtbOpportunity(
        opportunity_id="stale-lst",
        lst_symbol="sSUI",
        dex_venue="cetus",
        fair_exchange_rate_sui_per_lst=D("1.05"),
        dex_spot_price_sui_per_lst=D("1.03"),
        sui_price_usd=D("3.50"),
        flash_borrow_sui=D("5000"),
        gas_units_mist=4_000_000,
        timestamp_ms=SAMPLE_NOW_MS - 10_000,
    )
    r_stale = simulate_sui_ptb_cycle(lst_stale, now_ms=SAMPLE_NOW_MS, max_age_ms=5_000)
    assert r_stale.executable is False
    assert r_stale.action == ACTION_SKIP
    assert r_stale.reason_code == "STALE_TELEMETRY"
    assert r_stale.ptb_commands == ()
    assert r_stale.net_profit_usd == D("0")

    liq_future = SuiLiquidationPtbOpportunity(
        opportunity_id="future-liq",
        protocol="suilend",
        collateral_asset="SUI",
        debt_asset="USDC",
        health_factor=D("0.92"),
        collateral_value_usd=D("30000"),
        debt_value_usd=D("20000"),
        collateral_unwind_slippage_bps=D("20"),
        sui_price_usd=D("3.50"),
        gas_units_mist=5_000_000,
        shio_bid_share=D("0.40"),
        timestamp_ms=SAMPLE_NOW_MS + 5_000,
    )
    r_fut = simulate_sui_liquidation_ptb(liq_future, now_ms=SAMPLE_NOW_MS, max_age_ms=5_000)
    assert r_fut.executable is False
    assert r_fut.action == ACTION_SKIP
    assert r_fut.reason_code == "FUTURE_DATED_TELEMETRY"


def test_three_plane_isolation_blocks_secret_and_customer_fields():
    base_map = {
        "opportunity_id": "tp-1",
        "lst_symbol": "sSUI",
        "dex_venue": "cetus",
        "fair_exchange_rate_sui_per_lst": "1.05",
        "dex_spot_price_sui_per_lst": "1.04",
        "sui_price_usd": "3.50",
        "flash_borrow_sui": "1000",
        "gas_units_mist": 4_000_000,
        "timestamp_ms": SAMPLE_NOW_MS,
    }
    with pytest.raises(ThreePlaneIsolationError):
        simulate_sui_ptb_cycle({**base_map, "private_key": "redacted"})
    with pytest.raises(ThreePlaneIsolationError):
        simulate_sui_ptb_cycle({**base_map, "customer_email": "user@example.com"})


# ===========================================================================
# 8. Causality Proof & CLI Host-Path-Free Snapshot Verification (9 tests)
# ===========================================================================


def test_prove_causality_default_feed_passes_all_counterfactuals():
    proof = prove_causality()
    assert proof.passed is True
    assert proof.first_mismatch is None
    assert proof.negative_control_caught is True
    assert proof.events_count >= 6
    assert set(proof.counterfactuals_checked) == {
        "truncate", "shuffle", "reverse", "perturb", "future_spike",
    }
    assert len(proof.prefix_hashes) == len(proof.cuts_checked)
    for digest in proof.prefix_hashes.values():
        assert len(digest) == 64


def test_prove_causality_deterministic_across_runs():
    p1 = prove_causality(cuts=[1, 3, 5], seed=42)
    p2 = prove_causality(cuts=[1, 3, 5], seed=42)
    assert p1.prefix_hashes == p2.prefix_hashes
    assert p1.passed is True and p2.passed is True


def test_causal_feed_rejects_non_monotonic_timestamps():
    feed = sample_opportunity_feed()
    bad_feed = [feed[1], feed[0]]
    with pytest.raises(MultichainTelemetryError, match="non-decreasing"):
        evaluate_causal_opportunity_feed(bad_feed)


def test_causal_feed_digest_series_emits_256bit_ints():
    feed = sample_opportunity_feed()
    digests = causal_feed_digest_series(feed)
    assert len(digests) == len(feed)
    assert all(isinstance(d, int) and d > 0 for d in digests)
    assert len(set(digests)) == len(digests)


def test_prove_causality_invalid_cuts_rejected():
    feed = sample_opportunity_feed()
    with pytest.raises(ValueError, match="at least 2"):
        prove_causality(feed[:1])
    with pytest.raises(ValueError, match="strictly between"):
        prove_causality(feed, cuts=[len(feed)])


def test_build_and_verify_offline_snapshot_tamper_evident():
    snap = build_offline_snapshot(now_ms=SAMPLE_NOW_MS)
    assert snap["paper_shadow_only"] is True
    assert snap["live_order_capable"] is False
    assert snap["sealed_executor_bytecode_sha256"] == SEALED_EXECUTOR_BYTECODE_SHA256
    assert verify_snapshot(snap) is True

    tampered = json.loads(json.dumps(snap))
    tampered["summary"]["evm_chain_count"] = 999
    assert verify_snapshot(tampered) is False


def test_cli_offline_sample_writes_host_path_free_verified_snapshot(tmp_path, capsys):
    out_file = tmp_path / "nested" / "multichain_dropin_pack.json"
    rc = main(["--offline-sample", "--out", str(out_file)])
    assert rc == 0
    assert out_file.is_file()

    raw_text = out_file.read_text(encoding="utf-8")
    # Strict host-path-free guarantee: zero OS absolute path patterns or tmp_path leakage
    assert str(tmp_path) not in raw_text
    assert re.search(r"[A-Za-z]:\\", raw_text) is None
    assert re.search(r"[A-Za-z]:/", raw_text) is None
    assert re.search(r"/(?:Users|home|var|tmp|opt|etc|root)/", raw_text) is None

    loaded = json.loads(raw_text)
    assert verify_snapshot(loaded) is True
    assert loaded["causality_proof"]["passed"] is True
    assert set(loaded["chain_specs"].keys()) == {"14", "137", "196", "999", "9745", "43114"}
    assert loaded["dropin_evaluations"]["9745"]["enforced_strategy_mode"] == STRATEGY_MODE_PASSIVE_LIQ_WATCHDOG

    stdout_line = capsys.readouterr().out.strip()
    summary_out = json.loads(stdout_line)
    assert summary_out["content_sha256"] == loaded["content_sha256"]
    assert summary_out["out_name"] == "multichain_dropin_pack.json"


def test_default_expansion_candidates_covers_all_evm_and_sui():
    cands = default_expansion_candidates()
    assert len(cands) == len(CHAIN_SPECS) + 1
    assert sum(1 for c in cands if c.venue_family == "SUI_PTB") == 1
    assert sum(1 for c in cands if c.venue_family == "EVM_DROPIN") == len(CHAIN_SPECS)
    sui = next(c for c in cands if c.venue_family == "SUI_PTB")
    assert sui.contracts_deployed == 0
    assert sui.deploy_cost_usd == D("0")


def test_evm_gas_cost_model_rejects_negative_and_zero_gas():
    with pytest.raises(ValueError):
        EvmGasCostModel(
            avg_tx_gas_units=450_000,
            revert_gas_units=150_000,
            deploy_gas_units=4_000_000,
            base_gas_gwei=D("0"),
            priority_gas_gwei=D("0"),
            native_token_price_usd=D("10"),
        )
    with pytest.raises(ValueError):
        EvmGasCostModel(
            avg_tx_gas_units=100,
            revert_gas_units=150_000,
            deploy_gas_units=4_000_000,
            base_gas_gwei=D("1"),
            priority_gas_gwei=D("1"),
            native_token_price_usd=D("10"),
        )
