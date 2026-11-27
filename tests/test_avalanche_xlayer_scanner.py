"""Comprehensive unit & boundary tests for apex.avalanche_xlayer_scanner (Wave 14-A, pure Lane A)."""
from __future__ import annotations

import ast
import copy
import json
import re
from decimal import Decimal
from pathlib import Path

import pytest

from apex import avalanche_xlayer_scanner as sc
from apex.avalanche_xlayer_scanner import (
    ALL_SEALED_PATHS,
    AVALANCHE_PROFILE,
    CHAIN_AVALANCHE,
    CHAIN_FLARE,
    CHAIN_PLASMA,
    CHAIN_XLAYER,
    DEFAULT_STRESS_SHOCKS_PCT,
    DROPIN_CHAIN_PROFILES,
    EXECUTION_MODE,
    FLARE_PROFILE,
    FLASH_AAVE,
    FLASH_MORPHO,
    LIVE_ORDER_CAPABLE,
    MODE_ACTIVE_FULL,
    MODE_PASSIVE_LIQ_WATCHDOG,
    MODE_PGA_ARB_ROTATED,
    PAPER_SHADOW_ONLY,
    PATH_A_MORPHO_FLASH_ARB,
    PATH_B_AAVE_FLASH_ARB,
    PATH_C_AAVE_LIQUIDATION,
    PATH_D_V3_FLASH_ARB,
    PATH_E_MORPHO_LIQUIDATION,
    PLASMA_PROFILE,
    PROTOCOL_AAVE_V3,
    PROTOCOL_MORPHO_BLUE,
    SAMPLE_NOW_MS,
    SCHEMA,
    SEALED_BYTECODE_SHA256,
    STEP_ALGEBRA_POOL,
    STEP_ROUTER_CALL,
    STEP_V3_POOL,
    SUPPORTED_CHAIN_IDS,
    THREE_PLANE_ISOLATED,
    XLAYER_PROFILE,
    DexPoolQuote,
    DropInScannerConfig,
    LendingPosition,
    ScannerValidationError,
    ThreePlaneIsolationError,
    build_offline_sample_snapshots,
    build_offline_sample_timeline,
    causal_scan_digest_series,
    check_svr_rotation,
    evaluate_dex_arb_opportunity,
    evaluate_liquidation_position,
    main,
    morpho_liquidation_bonus_bps,
    project_stress_cliffs,
    prove_causality,
    resolve_chain_profile,
    scan_dropin_chains,
    scrub_telemetry_str,
    select_arb_execution_path,
    select_liquidation_execution_path,
    verify_dropin_scan,
)

ROOT = Path(__file__).resolve().parents[1]
D = Decimal


def _pool(
    *,
    pool_id: str = "p1",
    dex_name: str = "univ3",
    pair: str = "AVAX/USDC",
    base_asset: str = "AVAX",
    quote_asset: str = "USDC",
    mid_price: Decimal = D("36.00"),
    fee_bps: Decimal = D("5"),
    liquidity_usd: Decimal = D("1000000"),
    step_kind: int = STEP_V3_POOL,
    ts_ms: int = SAMPLE_NOW_MS - 500,
    is_permit2_only: bool = False,
) -> DexPoolQuote:
    return DexPoolQuote(
        pool_id=pool_id,
        dex_name=dex_name,
        pair=pair,
        base_asset=base_asset,
        quote_asset=quote_asset,
        mid_price=mid_price,
        fee_bps=fee_bps,
        liquidity_usd=liquidity_usd,
        step_kind=step_kind,
        ts_ms=ts_ms,
        is_permit2_only=is_permit2_only,
    )


def _pos(
    *,
    position_id: str = "pos_1",
    protocol: str = PROTOCOL_AAVE_V3,
    collateral_asset: str = "AVAX",
    debt_asset: str = "USDC",
    collateral_qty: Decimal = D("1000"),
    debt_usd: Decimal = D("30000"),
    lltv: Decimal = D("0.75"),
    dex_exit_liquidity_usd: Decimal = D("2000000"),
    ts_ms: int = SAMPLE_NOW_MS - 500,
    liquidation_bonus_bps: Decimal | None = D("750"),
    close_factor: Decimal = D("0.50"),
    dex_exit_fee_bps: Decimal = D("15"),
    is_emode_correlated: bool = False,
) -> LendingPosition:
    return LendingPosition(
        position_id=position_id,
        protocol=protocol,
        collateral_asset=collateral_asset,
        debt_asset=debt_asset,
        collateral_qty=collateral_qty,
        debt_usd=debt_usd,
        lltv=lltv,
        dex_exit_liquidity_usd=dex_exit_liquidity_usd,
        ts_ms=ts_ms,
        liquidation_bonus_bps=liquidation_bonus_bps,
        close_factor=close_factor,
        dex_exit_fee_bps=dex_exit_fee_bps,
        is_emode_correlated=is_emode_correlated,
    )


# ===========================================================================
# 1. Module Boundaries, Sealed Bytecode & Security Hygiene (10 tests)
# ===========================================================================


def test_module_safety_flags_and_sealed_bytecode():
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert THREE_PLANE_ISOLATED is True
    assert SCHEMA == "apex.avalanche_xlayer_scanner.v1"
    assert SEALED_BYTECODE_SHA256 == "776128b76448c32277cc9bb3704d949f493cef7c18bbe875264e0c2ee2875642"
    assert len(SEALED_BYTECODE_SHA256) == 64


def test_ast_zero_forbidden_live_network_or_signing_imports():
    src = (ROOT / "apex" / "avalanche_xlayer_scanner.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden = {
        "apex.live",
        "requests",
        "httpx",
        "aiohttp",
        "socket",
        "http",
        "eth_account",
        "web3",
        "ccxt",
        "hyperliquid",
        "subprocess",
        "solana",
        "solders",
        "ecdsa",
        "mnemonic",
        "keyring",
        "time",
        "datetime",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                for bad in forbidden:
                    assert alias.name != bad and not alias.name.startswith(bad + "."), alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            for bad in forbidden:
                assert node.module != bad and not node.module.startswith(bad + "."), node.module
            assert node.module != "urllib.request"


def test_supported_chains_exact_set_and_zero_solidity_edit():
    assert SUPPORTED_CHAIN_IDS == (43114, 196, 14, 9745)
    assert set(DROPIN_CHAIN_PROFILES) == {43114, 196, 14, 9745}
    for cid, prof in DROPIN_CHAIN_PROFILES.items():
        assert prof.chain_id == cid
        assert prof.sealed_bytecode_sha256 == SEALED_BYTECODE_SHA256


@pytest.mark.parametrize(
    ("key", "expected_id"),
    [
        (43114, CHAIN_AVALANCHE),
        ("avalanche", CHAIN_AVALANCHE),
        ("AVAX", CHAIN_AVALANCHE),
        ("43114", CHAIN_AVALANCHE),
        (196, CHAIN_XLAYER),
        ("xlayer", CHAIN_XLAYER),
        ("x-layer", CHAIN_XLAYER),
        (14, CHAIN_FLARE),
        ("flare", CHAIN_FLARE),
        ("flr", CHAIN_FLARE),
        (9745, CHAIN_PLASMA),
        ("plasma", CHAIN_PLASMA),
    ],
)
def test_resolve_chain_profile_aliases(key, expected_id):
    assert resolve_chain_profile(key).chain_id == expected_id


def test_resolve_chain_profile_rejects_unknown_and_bool():
    with pytest.raises(ScannerValidationError):
        resolve_chain_profile(1)  # Ethereum mainnet not in Tier-1 drop-in 4
    with pytest.raises(ScannerValidationError):
        resolve_chain_profile("scroll")  # Graveyard alt-chain rejected
    with pytest.raises(ScannerValidationError):
        resolve_chain_profile(True)


def test_forbidden_secret_and_pii_keys_rejected():
    for bad_key in ("private_key", "api_key", "mnemonic", "customer_wallet", "customerEmail", "solverKey"):
        snaps = build_offline_sample_snapshots()
        snaps[CHAIN_AVALANCHE][bad_key] = "redacted_test_val"
        with pytest.raises(ThreePlaneIsolationError):
            scan_dropin_chains(snaps, SAMPLE_NOW_MS)


def test_scrub_telemetry_str_masks_addresses_paths_urls_and_hex64():
    addr = "0x" + "ab12" + ("00" * 16) + "cd34"
    hex64 = "0x" + ("de" * 32)
    raw = (
        f"addr={addr} tx={hex64} win=C:\\Users\\Trader\\secret\\state.json "
        "posix=/home/ubuntu/mev/key.json tmp=/tmp/dropin.log "
        "rpc=https://avax.quiknode.pro/supersecretapikey12345/ext/bc/C/rpc "
        "auth=Bearer eyJhbGciOiJIUzI1NiJ9.payload"
    )
    cleaned = scrub_telemetry_str(raw)
    assert "0xab12...cd34" in cleaned
    assert addr not in cleaned
    assert hex64 not in cleaned
    assert "0x[REDACTED_HEX64]" in cleaned
    assert "C:\\Users" not in cleaned
    assert "/home/ubuntu" not in cleaned
    assert "/tmp/dropin.log" not in cleaned
    assert "supersecretapikey12345" not in cleaned
    assert "https://avax.quiknode.pro/***" in cleaned
    assert "Bearer [REDACTED]" in cleaned


def test_bytecode_seal_mismatch_fails_closed():
    snaps = build_offline_sample_snapshots()
    snaps[CHAIN_AVALANCHE]["bytecode_sha256"] = "0" * 64
    report = scan_dropin_chains(snaps, SAMPLE_NOW_MS)
    avax = report["chains"]["avalanche"]
    assert avax["status"] == "FAIL_CLOSED"
    assert avax["bytecode_seal_verified"] is False
    assert "bytecode_seal_mismatch" in avax["fail_closed_reasons"]
    assert avax["ranked_arbs"] == []
    assert avax["daily_ev_summary"]["combined_daily_ev_usd"] == "0"
    assert report["summary"]["chains_fail_closed"] == 1


def test_step_and_flash_constants_match_solidity_contract():
    assert STEP_V3_POOL == 1
    assert STEP_ALGEBRA_POOL == 2
    assert STEP_ROUTER_CALL == 3
    assert FLASH_MORPHO == 1
    assert FLASH_AAVE == 2
    assert len(ALL_SEALED_PATHS) == 5


def test_chain_profiles_match_verified_playbook_metrics():
    assert AVALANCHE_PROFILE.aave_v3_borrow_usd == D("115500000")
    assert AVALANCHE_PROFILE.aave_flash_fee_bps == D("5")
    assert AVALANCHE_PROFILE.block_time_s == D("1.05")
    assert AVALANCHE_PROFILE.avg_tx_gas_usd == D("0.0227")
    assert AVALANCHE_PROFILE.liq_bonus_bps_min == D("450")
    assert AVALANCHE_PROFILE.liq_bonus_bps_max == D("1000")
    assert AVALANCHE_PROFILE.svr_watch_enabled is True

    assert XLAYER_PROFILE.supported_paths == ALL_SEALED_PATHS
    assert XLAYER_PROFILE.aave_v3_borrow_usd == D("74300000")
    assert XLAYER_PROFILE.morpho_flash_fee_bps == D("0")
    assert XLAYER_PROFILE.avg_tx_gas_usd == D("0.0008")

    assert FLARE_PROFILE.morpho_borrow_usd == D("17300000")
    assert FLARE_PROFILE.oev_leakage_share == D("0")
    assert FLARE_PROFILE.is_enshrined_zero_oev is True
    assert FLARE_PROFILE.avg_tx_gas_usd == D("0.0012")

    assert PLASMA_PROFILE.operating_mode == MODE_PASSIVE_LIQ_WATCHDOG
    assert PLASMA_PROFILE.aave_v3_borrow_usd == D("425000000")
    assert PLASMA_PROFILE.dex_daily_volume_usd == D("4700000")
    assert PLASMA_PROFILE.liq_bonus_bps_min == D("550")
    assert PLASMA_PROFILE.liq_bonus_bps_max == D("850")


# ===========================================================================
# 2. All 4 Chains Path Selection: Morpho 0-bp vs Aave 5-bp vs Direct Callback (14 tests)
# ===========================================================================


def test_avalanche_arb_univ3_to_pharaoh_v3_uses_path_d_0bp():
    p1 = _pool(pool_id="u3", dex_name="univ3", step_kind=STEP_V3_POOL, mid_price=D("36.00"))
    p2 = _pool(pool_id="ph3", dex_name="pharaoh_v3", step_kind=STEP_V3_POOL, mid_price=D("36.40"))
    sel = select_arb_execution_path(AVALANCHE_PROFILE, p1, p2)
    assert sel["supported"] is True
    assert sel["path"] == PATH_D_V3_FLASH_ARB
    assert sel["flash_fee_bps"] == D("0")


def test_avalanche_arb_univ3_to_lfj_uses_path_d_plus_router_step():
    p1 = _pool(pool_id="u3", dex_name="univ3", step_kind=STEP_V3_POOL, mid_price=D("36.00"))
    p2 = _pool(pool_id="lfj", dex_name="lfj", step_kind=STEP_ROUTER_CALL, mid_price=D("36.45"))
    sel = select_arb_execution_path(AVALANCHE_PROFILE, p1, p2)
    assert sel["supported"] is True
    assert sel["path"] == PATH_D_V3_FLASH_ARB
    assert sel["flash_fee_bps"] == D("0")


def test_avalanche_arb_two_router_legs_uses_path_b_aave_5bp():
    p1 = _pool(pool_id="lfj", dex_name="lfj", step_kind=STEP_ROUTER_CALL, mid_price=D("36.00"))
    p2 = _pool(pool_id="ph_dlmm", dex_name="pharaoh_dlmm", step_kind=STEP_ROUTER_CALL, mid_price=D("36.50"))
    sel = select_arb_execution_path(AVALANCHE_PROFILE, p1, p2)
    assert sel["supported"] is True
    assert sel["path"] == PATH_B_AAVE_FLASH_ARB
    assert sel["flash_kind"] == FLASH_AAVE
    assert sel["flash_fee_bps"] == D("5")


def test_avalanche_aave_liquidation_uses_path_c_aave_5bp():
    sel = select_liquidation_execution_path(AVALANCHE_PROFILE, PROTOCOL_AAVE_V3, debt_to_cover_usd=D("50000"))
    assert sel["supported"] is True
    assert sel["path"] == PATH_C_AAVE_LIQUIDATION
    assert sel["flash_kind"] == FLASH_AAVE
    assert sel["flash_fee_bps"] == D("5")


def test_avalanche_morpho_liquidation_unsupported():
    sel = select_liquidation_execution_path(AVALANCHE_PROFILE, PROTOCOL_MORPHO_BLUE, debt_to_cover_usd=D("10000"))
    assert sel["supported"] is False
    assert sel["reason"] == "morpho_blue_unavailable_on_chain"


def test_xlayer_supports_all_five_paths_a_to_e():
    assert set(XLAYER_PROFILE.supported_paths) == {
        PATH_A_MORPHO_FLASH_ARB,
        PATH_B_AAVE_FLASH_ARB,
        PATH_C_AAVE_LIQUIDATION,
        PATH_D_V3_FLASH_ARB,
        PATH_E_MORPHO_LIQUIDATION,
    }
    p_v3 = _pool(pool_id="x_u3", dex_name="univ3", pair="OKB/USDT", step_kind=STEP_V3_POOL)
    p_kal = _pool(pool_id="x_kal", dex_name="kaliber", pair="OKB/USDT", step_kind=STEP_V3_POOL)
    p_pot = _pool(pool_id="x_pot", dex_name="potatoswap", pair="OKB/USDT", step_kind=STEP_ROUTER_CALL)

    # Path A: Morpho 0-bp flash for router arb
    assert select_arb_execution_path(XLAYER_PROFILE, p_v3, p_pot)["path"] == PATH_A_MORPHO_FLASH_ARB
    assert select_arb_execution_path(XLAYER_PROFILE, p_v3, p_pot)["flash_fee_bps"] == D("0")
    # Path B: Aave flash available explicitly
    assert select_arb_execution_path(XLAYER_PROFILE, p_v3, p_pot, flash_preference="aave")["path"] == PATH_B_AAVE_FLASH_ARB
    # Path C: Aave V3 liquidation funded by 0-bp Morpho flash!
    liq_c = select_liquidation_execution_path(XLAYER_PROFILE, PROTOCOL_AAVE_V3, debt_to_cover_usd=D("50000"))
    assert liq_c["path"] == PATH_C_AAVE_LIQUIDATION
    assert liq_c["flash_kind"] == FLASH_MORPHO
    assert liq_c["flash_fee_bps"] == D("0")
    # Path D: Direct V3 <-> Kaliber V3 callback
    assert select_arb_execution_path(XLAYER_PROFILE, p_v3, p_kal)["path"] == PATH_D_V3_FLASH_ARB
    # Path E: Morpho Blue direct callback liquidation (no flash loan)
    liq_e = select_liquidation_execution_path(XLAYER_PROFILE, PROTOCOL_MORPHO_BLUE, debt_to_cover_usd=D("20000"))
    assert liq_e["path"] == PATH_E_MORPHO_LIQUIDATION
    assert liq_e["flash_kind"] is None
    assert liq_e["flash_fee_bps"] == D("0")


def test_xlayer_aave_liq_falls_back_to_aave_5bp_when_morpho_liquidity_insufficient():
    sel = select_liquidation_execution_path(
        XLAYER_PROFILE,
        PROTOCOL_AAVE_V3,
        debt_to_cover_usd=D("200000"),
        morpho_flash_liquidity_usd=D("50000"),
    )
    assert sel["supported"] is True
    assert sel["path"] == PATH_C_AAVE_LIQUIDATION
    assert sel["flash_kind"] == FLASH_AAVE
    assert sel["flash_fee_bps"] == D("5")


def test_xlayer_morpho_0bp_beats_aave_5bp_net_profit():
    p1 = _pool(pool_id="x1", dex_name="univ3", pair="OKB/USDT", mid_price=D("53.80"), fee_bps=D("5"), step_kind=STEP_V3_POOL)
    p2 = _pool(pool_id="x2", dex_name="potatoswap", pair="OKB/USDT", mid_price=D("54.20"), fee_bps=D("10"), step_kind=STEP_ROUTER_CALL)
    r_morpho = evaluate_dex_arb_opportunity(XLAYER_PROFILE, p1, p2, now_ms=SAMPLE_NOW_MS, flash_preference="morpho")
    r_aave = evaluate_dex_arb_opportunity(XLAYER_PROFILE, p1, p2, now_ms=SAMPLE_NOW_MS, flash_preference="aave")
    assert r_morpho["viable"] is True
    assert r_aave["viable"] is True
    assert r_morpho["flash_fee_bps"] == D("0")
    assert r_aave["flash_fee_bps"] == D("5")
    assert r_morpho["flash_fee_usd"] == D("0")
    assert r_aave["flash_fee_usd"] > D("0")
    assert r_morpho["net_profit_usd"] > r_aave["net_profit_usd"]


def test_flare_sparkdex_algebra_to_enosys_v3_direct_0bp_callback():
    p_alg = _pool(pool_id="spark", dex_name="sparkdex_algebra", pair="FXRP/USDT0", base_asset="FXRP", quote_asset="USDT0", mid_price=D("2.44"), fee_bps=D("10"), step_kind=STEP_ALGEBRA_POOL)
    p_v3 = _pool(pool_id="enosys", dex_name="enosys_v3", pair="FXRP/USDT0", base_asset="FXRP", quote_asset="USDT0", mid_price=D("2.47"), fee_bps=D("10"), step_kind=STEP_V3_POOL)
    sel = select_arb_execution_path(FLARE_PROFILE, p_alg, p_v3)
    assert sel["supported"] is True
    assert sel["path"] == PATH_D_V3_FLASH_ARB
    assert sel["flash_fee_bps"] == D("0")
    res = evaluate_dex_arb_opportunity(FLARE_PROFILE, p_alg, p_v3, now_ms=SAMPLE_NOW_MS)
    assert res["viable"] is True
    assert res["execution_path"] == PATH_D_V3_FLASH_ARB
    assert res["buy_step_kind"] == STEP_ALGEBRA_POOL
    assert res["sell_step_kind"] == STEP_V3_POOL
    assert res["flash_fee_usd"] == D("0")


def test_flare_0pct_oev_purity_and_morpho_path_e():
    pos = _pos(
        position_id="flr_m1",
        protocol=PROTOCOL_MORPHO_BLUE,
        collateral_asset="FXRP",
        debt_asset="USDT0",
        collateral_qty=D("10000"),
        debt_usd=D("19500"),
        lltv=D("0.77"),
        liquidation_bonus_bps=None,  # Auto-derived via exact Morpho LIF formula
        close_factor=D("1.00"),
        dex_exit_liquidity_usd=D("950000"),
    )
    ev = evaluate_liquidation_position(FLARE_PROFILE, pos, D("2.45"), now_ms=SAMPLE_NOW_MS)
    assert ev["viable"] is True
    assert ev["execution_path"] == PATH_E_MORPHO_LIQUIDATION
    assert ev["flash_fee_bps"] == D("0")
    assert ev["oev_leakage_share"] == D("0")
    assert ev["svr_blocked"] is False
    expected_bonus = morpho_liquidation_bonus_bps(D("0.77"))
    assert ev["liquidation_bonus_bps"] == expected_bonus
    assert expected_bonus > D("700") and expected_bonus < D("800")


def test_flare_rejects_router_step_and_aave_v3():
    p_router = _pool(pool_id="r1", dex_name="custom_router", pair="FXRP/USDT0", step_kind=STEP_ROUTER_CALL)
    p_v3 = _pool(pool_id="v1", dex_name="enosys_v3", pair="FXRP/USDT0", step_kind=STEP_V3_POOL)
    sel = select_arb_execution_path(FLARE_PROFILE, p_router, p_v3)
    assert sel["supported"] is False
    assert sel["reason"] == "unsupported_step_kind_on_chain"
    liq_sel = select_liquidation_execution_path(FLARE_PROFILE, PROTOCOL_AAVE_V3)
    assert liq_sel["supported"] is False
    assert liq_sel["reason"] == "aave_v3_unavailable_on_chain"


def test_permit2_only_router_rejected_fail_closed():
    p1 = _pool(pool_id="u3", dex_name="univ3", step_kind=STEP_V3_POOL, mid_price=D("36.00"))
    p2 = _pool(pool_id="p2_router", dex_name="universal_router", step_kind=STEP_ROUTER_CALL, mid_price=D("37.00"), is_permit2_only=True)
    res = evaluate_dex_arb_opportunity(AVALANCHE_PROFILE, p1, p2, now_ms=SAMPLE_NOW_MS)
    assert res["viable"] is False
    assert res["skip_reason"] == "permit2_router_unsupported_v2"


def test_morpho_liquidation_bonus_bps_formula_exactness_and_cap():
    # lltv = 0.86 => 0.3*0.86 + 0.7 = 0.958 => 1/0.958 - 1 = 0.0438413361... => ~438.413 bps
    b86 = morpho_liquidation_bonus_bps(D("0.86"))
    assert b86 > D("438.41") and b86 < D("438.42")
    # Low lltv hits hard 1.15 LIF cap (1500 bps)
    b50 = morpho_liquidation_bonus_bps(D("0.50"))
    assert b50 == D("1500")
    # lltv = 1.0 => 0 bps
    assert morpho_liquidation_bonus_bps(D("1")) == D("0")


def test_select_arb_rejects_invalid_flash_preference():
    p1 = _pool(pool_id="a", step_kind=STEP_V3_POOL)
    p2 = _pool(pool_id="b", step_kind=STEP_V3_POOL)
    with pytest.raises(ScannerValidationError):
        select_arb_execution_path(AVALANCHE_PROFILE, p1, p2, flash_preference="balancer_v2")


# ===========================================================================
# 3. Avalanche Dynamic SVR-Flip Rotation Guard (10 tests)
# ===========================================================================


def test_svr_rotation_off_preserves_balanced_avalanche_ev():
    rot = check_svr_rotation(
        chain_id=CHAIN_AVALANCHE,
        svr_active=False,
        baseline_aave_liq_daily_ev_usd=D("90"),
        baseline_dex_arb_daily_ev_usd=D("60"),
    )
    assert rot["rotation_triggered"] is False
    assert rot["operating_mode"] == MODE_ACTIVE_FULL
    assert rot["aave_liq_enabled"] is True
    assert rot["dex_arb_enabled"] is True
    assert rot["post_svr_total_daily_ev_usd"] == D("150")
    assert rot["ev_delta_usd"] == D("0")
    assert rot["ev_delta_pct"] == D("0")
    assert rot["v3_svr_solver_required"] is False
    assert rot["recommended_focus"] == "BALANCED_AAVE_V3_LIQ_AND_PGA_ARB"


def test_svr_rotation_on_avalanche_rotates_to_pga_arb_and_flags_exact_ev_delta():
    rot = check_svr_rotation(
        chain_id=CHAIN_AVALANCHE,
        svr_active=True,
        baseline_aave_liq_daily_ev_usd=D("100"),
        baseline_dex_arb_daily_ev_usd=D("50"),
        svr_capture_share=D("0.85"),
        pga_arb_reallocation_uplift_share=D("0.20"),
    )
    assert rot["rotation_triggered"] is True
    assert rot["operating_mode"] == MODE_PGA_ARB_ROTATED
    assert rot["aave_liq_enabled"] is False
    assert rot["dex_arb_enabled"] is True
    assert rot["recommended_aave_liq_weight"] == D("0")
    assert rot["recommended_dex_arb_weight"] == D("1")
    assert rot["post_svr_aave_liq_daily_ev_usd"] == D("0")
    assert rot["svr_captured_aave_ev_usd"] == D("85")
    assert rot["theoretical_residual_aave_liq_ev_usd"] == D("15")
    # 50 * 1.20 = 60; baseline was 150 => delta = -90 (-60%)
    assert rot["post_svr_dex_arb_daily_ev_usd"] == D("60")
    assert rot["post_svr_total_daily_ev_usd"] == D("60")
    assert rot["ev_delta_usd"] == D("-90")
    assert rot["ev_delta_pct"] == D("-60")
    assert rot["v3_svr_solver_required"] is True
    assert rot["recommended_focus"] == "ROTATE_TO_PURE_PUBLIC_PGA_CROSS_DEX_ARB"
    assert "chainlink_svr_active_aave_v3_public_liqs_disabled" in rot["warnings"]


def test_svr_rotation_14d_keep_vs_pause_rule():
    # Infra = $170/mo => 2x = $340 per 14d => need >= $24.29/d
    rot_keep = check_svr_rotation(
        chain_id=CHAIN_AVALANCHE,
        svr_active=True,
        baseline_aave_liq_daily_ev_usd=D("50"),
        baseline_dex_arb_daily_ev_usd=D("40"),  # 40*1.2 = $48/d => $672/14d >= $340
        monthly_infra_usd=D("170"),
    )
    assert rot_keep["infra_roi_status"] == "KEEP_PGA_ARB_ONLY"

    rot_pause = check_svr_rotation(
        chain_id=CHAIN_AVALANCHE,
        svr_active=True,
        baseline_aave_liq_daily_ev_usd=D("80"),
        baseline_dex_arb_daily_ev_usd=D("10"),  # 10*1.2 = $12/d => $168/14d < $340
        monthly_infra_usd=D("170"),
    )
    assert rot_pause["infra_roi_status"] == "REVIEW_PAUSE_14D_RULE"


def test_scan_avalanche_svr_flip_disables_aave_liqs_and_keeps_pga_arbs():
    snaps_off = build_offline_sample_snapshots(avalanche_svr_active=False)
    snaps_on = build_offline_sample_snapshots(avalanche_svr_active=True)

    rep_off = scan_dropin_chains(snaps_off, SAMPLE_NOW_MS)
    rep_on = scan_dropin_chains(snaps_on, SAMPLE_NOW_MS)

    avax_off = rep_off["chains"]["avalanche"]
    avax_on = rep_on["chains"]["avalanche"]

    assert avax_off["status"] == "OK"
    assert avax_on["status"] == "SVR_ROTATED"
    assert avax_on["operating_mode"] == MODE_PGA_ARB_ROTATED

    # Baseline had a viable Aave V3 liquidation; after SVR flip it fails closed
    assert any(r["viable"] for r in avax_off["liquidations"])
    assert all(not r["viable"] for r in avax_on["liquidations"])
    assert all(r["svr_blocked"] is True for r in avax_on["liquidations"])
    assert all(r["skip_reason"] == "svr_active_aave_v3_fail_closed" for r in avax_on["liquidations"])

    # Pure public PGA cross-DEX arbs remain live & profitable on Avalanche!
    assert len(avax_on["ranked_arbs"]) >= 2
    assert D(avax_on["daily_ev_summary"]["active_dex_arb_daily_ev_usd"]) > D(
        avax_off["daily_ev_summary"]["active_dex_arb_daily_ev_usd"]
    )
    assert D(avax_on["daily_ev_summary"]["active_liquidation_daily_ev_usd"]) == D("0")
    assert D(avax_on["svr_rotation"]["ev_delta_usd"]) != D("0")


def test_global_svr_activation_override_fails_closed_even_when_snapshot_false():
    snaps = build_offline_sample_snapshots(avalanche_svr_active=False)
    cfg = DropInScannerConfig(svr_activation_override=True)
    rep = scan_dropin_chains(snaps, SAMPLE_NOW_MS, config=cfg)

    # Avalanche and X Layer Aave V3 liqs fail closed under global SVR override
    for slug in ("avalanche", "xlayer"):
        aave_liqs = [r for r in rep["chains"][slug]["liquidations"] if r["protocol"] == PROTOCOL_AAVE_V3]
        assert aave_liqs
        assert all(r["svr_blocked"] is True and r["viable"] is False for r in aave_liqs)

    # Flare Morpho Blue (enshrined FTSOv2) stays untouched & 0% OEV!
    flare_liqs = rep["chains"]["flare"]["liquidations"]
    assert any(r["viable"] for r in flare_liqs)
    assert rep["chains"]["flare"]["ftso_v2_zero_oev_verified"] is True
    assert rep["chains"]["flare"]["oev_leakage_share"] == "0"


def test_malformed_svr_flag_fails_closed():
    snaps = build_offline_sample_snapshots()
    snaps[CHAIN_AVALANCHE]["svr_active"] = "yes"  # non-bool must fail closed!
    rep = scan_dropin_chains(snaps, SAMPLE_NOW_MS)
    avax = rep["chains"]["avalanche"]
    assert avax["status"] == "FAIL_CLOSED"
    assert "malformed_svr_flag_fail_closed" in avax["fail_closed_reasons"]
    assert avax["daily_ev_summary"]["combined_daily_ev_usd"] == "0"


def test_svr_rotation_flare_enshrined_ftsov2_warning_if_svr_forced():
    rot = check_svr_rotation(
        chain_id=CHAIN_FLARE,
        svr_active=True,
        baseline_aave_liq_daily_ev_usd=D("0"),
        baseline_dex_arb_daily_ev_usd=D("30"),
    )
    assert rot["ftso_v2_zero_oev_verified"] is True
    assert "flare_uses_enshrined_ftsov2_not_chainlink_svr" in rot["warnings"]
    assert rot["v3_svr_solver_required"] is False


def test_svr_rotation_plasma_exempt_from_14d_infra_kill_rule():
    rot = check_svr_rotation(
        chain_id=CHAIN_PLASMA,
        svr_active=False,
        baseline_aave_liq_daily_ev_usd=D("0"),
        baseline_dex_arb_daily_ev_usd=D("0"),
    )
    assert rot["operating_mode"] == MODE_PASSIVE_LIQ_WATCHDOG
    assert rot["dex_arb_enabled"] is False
    assert rot["infra_roi_status"] == "EXEMPT_CRASH_CONVEXITY_OPTION"


def test_svr_rotation_zero_baseline_avoids_division_by_zero():
    rot = check_svr_rotation(
        chain_id=CHAIN_AVALANCHE,
        svr_active=True,
        baseline_aave_liq_daily_ev_usd=D("0"),
        baseline_dex_arb_daily_ev_usd=D("0"),
    )
    assert rot["ev_delta_usd"] == D("0")
    assert rot["ev_delta_pct"] == D("0")
    assert rot["baseline_aave_liq_weight"] == D("0")


def test_svr_rotation_rejects_negative_ev_or_invalid_share():
    with pytest.raises(ScannerValidationError):
        check_svr_rotation(
            chain_id=CHAIN_AVALANCHE,
            svr_active=True,
            baseline_aave_liq_daily_ev_usd=D("-10"),
            baseline_dex_arb_daily_ev_usd=D("20"),
        )
    with pytest.raises(ScannerValidationError):
        check_svr_rotation(
            chain_id=CHAIN_AVALANCHE,
            svr_active=True,
            baseline_aave_liq_daily_ev_usd=D("10"),
            baseline_dex_arb_daily_ev_usd=D("20"),
            svr_capture_share=D("1.5"),
        )


# ===========================================================================
# 4. Plasma PASSIVE_LIQ_WATCHDOG & Shallow-DEX debt_to_cover Capping (10 tests)
# ===========================================================================


def test_plasma_passive_watchdog_rejects_all_dex_arb_waste():
    # Even a massive 500 bps synthetic spread MUST be rejected on Plasma
    p1 = _pool(pool_id="pl1", dex_name="plasma_shallow_v3", pair="sUSDe/USDe", base_asset="sUSDe", quote_asset="USDe", mid_price=D("1.10"), liquidity_usd=D("500000"))
    p2 = _pool(pool_id="pl2", dex_name="plasma_shallow_v3", pair="sUSDe/USDe", base_asset="sUSDe", quote_asset="USDe", mid_price=D("1.16"), liquidity_usd=D("500000"))
    res = evaluate_dex_arb_opportunity(PLASMA_PROFILE, p1, p2, now_ms=SAMPLE_NOW_MS)
    assert res["viable"] is False
    assert res["skip_reason"] == "passive_liq_watchdog_arb_disabled"
    assert res["expected_ev_usd"] == D("0")


def test_plasma_scan_enforces_passive_watchdog_and_counts_skipped_waste():
    snaps = build_offline_sample_snapshots()
    rep = scan_dropin_chains(snaps, SAMPLE_NOW_MS)
    plasma = rep["chains"]["plasma"]
    assert plasma["status"] == "PASSIVE_WATCHDOG"
    assert plasma["operating_mode"] == MODE_PASSIVE_LIQ_WATCHDOG
    assert plasma["ranked_arbs"] == []
    assert plasma["dex_arb_skipped_waste_count"] == 1
    assert rep["summary"]["total_skipped_plasma_arb_waste"] == 1
    assert plasma["daily_ev_summary"]["active_dex_arb_daily_ev_usd"] == "0"


def test_plasma_shallow_dex_caps_debt_to_cover_and_preserves_positive_profit():
    # Large $455k sUSDe position over shallow $200k DEX exit pool!
    # Uncapped 50% close factor = $227.5k debt -> seizing ~$240k into $200k pool would have ~60% slippage (huge loss!)
    pos = _pos(
        position_id="plasma_big_susde",
        protocol=PROTOCOL_AAVE_V3,
        collateral_asset="sUSDe",
        debt_asset="USDe",
        collateral_qty=D("450000"),
        debt_usd=D("455000"),
        lltv=D("0.92"),
        liquidation_bonus_bps=D("550"),
        close_factor=D("0.50"),
        dex_exit_liquidity_usd=D("200000"),
        dex_exit_fee_bps=D("20"),
        is_emode_correlated=True,
    )
    # Shock sUSDe to $1.00 -> collateral=$450k * 0.92 = $414k < $455k => liquidatable!
    ev = evaluate_liquidation_position(PLASMA_PROFILE, pos, D("1.00"), now_ms=SAMPLE_NOW_MS)
    assert ev["liquidatable"] is True
    assert ev["capped_by_shallow_dex"] is True
    assert ev["debt_cap_reason"] in {"shallow_dex_depth_cap", "slippage_bps_cap", "optimal_impact_cap"}
    assert ev["debt_to_cover_usd"] < ev["uncapped_debt_to_cover_usd"]
    # Max 15% of $200k shallow pool => seized collateral <= $30,000!
    assert ev["seized_collateral_usd"] <= D("30000") + D("1e-12")
    assert ev["net_profit_usd"] > D("0")
    assert ev["viable"] is True


def test_shallow_dex_capping_prevents_negative_ev_slippage_blowup():
    # Verify explicitly that uncapped debt_to_cover would lose money while our capped size profits!
    pos = _pos(
        position_id="plasma_blowup_guard",
        protocol=PROTOCOL_AAVE_V3,
        collateral_asset="WETH",
        debt_asset="USDe",
        collateral_qty=D("120"),
        debt_usd=D("350000"),
        lltv=D("0.825"),
        liquidation_bonus_bps=D("850"),
        close_factor=D("0.50"),
        dex_exit_liquidity_usd=D("150000"),
        dex_exit_fee_bps=D("25"),
    )
    ev = evaluate_liquidation_position(PLASMA_PROFILE, pos, D("2800"), now_ms=SAMPLE_NOW_MS)
    assert ev["capped_by_shallow_dex"] is True
    assert ev["net_profit_usd"] > D("100")

    # Compute what uncapped slippage would have been
    d_raw = ev["uncapped_debt_to_cover_usd"]
    bonus = D("0.085")
    uncapped_seized = d_raw * (D("1") + bonus)
    uncapped_slip = (uncapped_seized * uncapped_seized) / (D("2") * D("150000"))
    uncapped_gross = d_raw * bonus
    assert uncapped_slip > uncapped_gross  # Uncapped would be deeply negative EV!


def test_deep_dex_pool_does_not_trigger_shallow_cap():
    pos = _pos(
        position_id="avax_deep_exit",
        protocol=PROTOCOL_AAVE_V3,
        collateral_asset="AVAX",
        debt_asset="USDC",
        collateral_qty=D("500"),
        debt_usd=D("15000"),
        lltv=D("0.75"),
        liquidation_bonus_bps=D("800"),
        close_factor=D("0.50"),
        dex_exit_liquidity_usd=D("20000000"),
        dex_exit_fee_bps=D("10"),
    )
    ev = evaluate_liquidation_position(AVALANCHE_PROFILE, pos, D("36.00"), now_ms=SAMPLE_NOW_MS)
    assert ev["liquidatable"] is True
    assert ev["capped_by_shallow_dex"] is False
    assert ev["debt_cap_reason"] is None
    assert ev["debt_to_cover_usd"] == ev["uncapped_debt_to_cover_usd"]


def test_slippage_bps_cap_binds_when_config_strict():
    pos = _pos(
        position_id="strict_slip_pos",
        protocol=PROTOCOL_AAVE_V3,
        collateral_asset="AVAX",
        debt_asset="USDC",
        collateral_qty=D("2000"),
        debt_usd=D("60000"),
        lltv=D("0.75"),
        liquidation_bonus_bps=D("800"),
        close_factor=D("0.50"),
        dex_exit_liquidity_usd=D("500000"),
        dex_exit_fee_bps=D("10"),
    )
    cfg = DropInScannerConfig(max_liq_slippage_bps=D("25"))  # 25 bp max slippage
    ev = evaluate_liquidation_position(AVALANCHE_PROFILE, pos, D("36.00"), now_ms=SAMPLE_NOW_MS, config=cfg)
    assert ev["capped_by_shallow_dex"] is True
    assert ev["debt_cap_reason"] == "slippage_bps_cap"
    assert ev["dex_slippage_bps"] <= D("25") + D("1e-12")


def test_optimal_impact_cap_binds_when_unit_margin_small():
    # Low bonus 100 bps, exit fee 20 bps, flash 5 bps -> small unit margin -> optimal impact binds before depth cap
    pos = _pos(
        position_id="low_margin_pos",
        protocol=PROTOCOL_AAVE_V3,
        collateral_asset="AVAX",
        debt_asset="USDC",
        collateral_qty=D("5000"),
        debt_usd=D("150000"),
        lltv=D("0.75"),
        liquidation_bonus_bps=D("100"),
        close_factor=D("0.50"),
        dex_exit_liquidity_usd=D("1000000"),
        dex_exit_fee_bps=D("20"),
    )
    ev = evaluate_liquidation_position(AVALANCHE_PROFILE, pos, D("36.00"), now_ms=SAMPLE_NOW_MS)
    assert ev["capped_by_shallow_dex"] is True
    assert ev["debt_cap_reason"] == "optimal_impact_cap"
    assert ev["net_profit_usd"] > D("0")


def test_plasma_stress_cliff_convexity_explodes_from_zero_quiet_to_stress():
    snaps = build_offline_sample_snapshots()
    rep = scan_dropin_chains(snaps, SAMPLE_NOW_MS)
    plasma = rep["chains"]["plasma"]
    # Quiet day: none of the sample Plasma positions are liquidatable at 0% shock
    assert all(not r["liquidatable"] for r in plasma["liquidations"])
    assert plasma["daily_ev_summary"]["combined_daily_ev_usd"] == "0"

    # Stress-day cliff ladder (-5%..-25%): positions cascade into liquidation with shallow-DEX capping!
    cliffs = plasma["stress_cliffs"]
    assert len(cliffs) == 5
    c5 = cliffs[0]
    c25 = cliffs[-1]
    assert c25["shock_pct"] == "-25"
    assert c25["cumulative_liquidatable_count"] == 3
    assert c25["shallow_dex_capped_count"] == 3
    assert D(c25["gross_bonus_usd"]) > D("1500")
    assert D(c25["gross_bonus_usd"]) > D(c5["gross_bonus_usd"])
    assert D(c25["projected_net_ev_usd"]) > D("400")
    assert D(c25["projected_net_ev_usd"]) > D(c5["projected_net_ev_usd"])
    assert D(c25["capped_debt_to_cover_usd"]) < D(c25["uncapped_debt_to_cover_usd"])


def test_plasma_aave_v3_full_close_factor_below_0_95_hf():
    pos = _pos(
        position_id="plasma_deep_hf",
        protocol=PROTOCOL_AAVE_V3,
        collateral_asset="WETH",
        debt_asset="USDe",
        collateral_qty=D("10"),
        debt_usd=D("30000"),
        lltv=D("0.825"),
        liquidation_bonus_bps=D("850"),
        close_factor=D("0.50"),
        dex_exit_liquidity_usd=D("5000000"),
    )
    # px = 3000 => collateral = 30000 => HF = 0.825 < 0.95 => full close factor 1.0!
    ev = evaluate_liquidation_position(PLASMA_PROFILE, pos, D("3000"), now_ms=SAMPLE_NOW_MS)
    assert ev["effective_close_factor"] == D("1")
    # px = 3500 => collateral = 35000 => HF = 0.9625 (in [0.95, 1.0)) => close factor stays 0.50!
    ev2 = evaluate_liquidation_position(PLASMA_PROFILE, pos, D("3500"), now_ms=SAMPLE_NOW_MS)
    assert ev2["effective_close_factor"] == D("0.50")


def test_plasma_zero_exit_liquidity_rejected_fail_closed():
    with pytest.raises(ScannerValidationError):
        _pos(dex_exit_liquidity_usd=D("0"))
    with pytest.raises(ScannerValidationError):
        _pos(dex_exit_liquidity_usd=D("-100"))


# ===========================================================================
# 5. Exact 60-Digit Decimal & Fail-Closed Validation (18 tests)
# ===========================================================================


@pytest.mark.parametrize(
    "bad_val",
    [
        D("NaN"),
        D("sNaN"),
        D("Infinity"),
        D("-Infinity"),
        float("nan"),
        float("inf"),
        float("-inf"),
        "NaN",
        "Infinity",
        "-inf",
        True,
        False,
        None,
        "",
        "not_a_number",
    ],
)
def test_non_finite_and_invalid_numeric_values_fail_closed_in_pool(bad_val):
    with pytest.raises(ScannerValidationError):
        DexPoolQuote(
            pool_id="bad_p",
            dex_name="univ3",
            pair="AVAX/USDC",
            base_asset="AVAX",
            quote_asset="USDC",
            mid_price=bad_val,  # type: ignore[arg-type]
            fee_bps=D("5"),
            liquidity_usd=D("1000000"),
            step_kind=STEP_V3_POOL,
            ts_ms=SAMPLE_NOW_MS,
        )


def test_negative_and_zero_prices_rejected_in_pool_and_position_eval():
    for bad_px in (D("0"), D("-1"), D("-0.000001")):
        with pytest.raises(ScannerValidationError):
            _pool(mid_price=bad_px)
        with pytest.raises(ScannerValidationError):
            evaluate_liquidation_position(AVALANCHE_PROFILE, _pos(), bad_px, now_ms=SAMPLE_NOW_MS)


def test_zero_and_negative_pool_liquidity_rejected():
    for bad_liq in (D("0"), D("-500"), D("NaN"), D("Infinity")):
        with pytest.raises(ScannerValidationError):
            _pool(liquidity_usd=bad_liq)


def test_scan_rejects_bad_price_and_zero_liquidity_entries_fail_closed():
    snaps = build_offline_sample_snapshots()
    snaps[CHAIN_AVALANCHE]["prices_usd"]["AVAX"] = "NaN"
    snaps[CHAIN_AVALANCHE]["prices_usd"]["BTC.b"] = "-500"
    snaps[CHAIN_AVALANCHE]["dex_pools"].append({
        "pool_id": "zero_liq_pool",
        "dex_name": "univ3",
        "pair": "AVAX/USDC",
        "base_asset": "AVAX",
        "quote_asset": "USDC",
        "mid_price": "36.50",
        "fee_bps": "5",
        "liquidity_usd": "0",
        "step_kind": STEP_V3_POOL,
        "ts_ms": SAMPLE_NOW_MS - 100,
    })
    rep = scan_dropin_chains(snaps, SAMPLE_NOW_MS)
    avax = rep["chains"]["avalanche"]
    assert avax["status"] == "DEGRADED"
    assert len(avax["rejected_prices"]) == 2
    assert any(p["pool_id"] == "zero_liq_pool" for p in avax["rejected_pools"])
    # Positions backed by invalid AVAX/BTC.b prices are rejected fail-closed!
    rej_ids = {r["position_id"] for r in avax["rejected_positions"]}
    assert "avax_aave_pos_01" in rej_ids
    assert "avax_aave_pos_02_cliff_10" in rej_ids


def test_stale_pool_quote_fails_closed():
    stale = _pool(pool_id="stale", mid_price=D("35.00"), ts_ms=SAMPLE_NOW_MS - 60_000)
    fresh = _pool(pool_id="fresh", mid_price=D("37.00"), ts_ms=SAMPLE_NOW_MS - 100)
    res = evaluate_dex_arb_opportunity(AVALANCHE_PROFILE, stale, fresh, now_ms=SAMPLE_NOW_MS)
    assert res["viable"] is False
    assert res["skip_reason"] == "buy_pool_stale_quote"


def test_future_pool_quote_fails_closed():
    future = _pool(pool_id="fut", mid_price=D("37.00"), ts_ms=SAMPLE_NOW_MS + 5_000)
    fresh = _pool(pool_id="fresh", mid_price=D("35.00"), ts_ms=SAMPLE_NOW_MS - 100)
    res = evaluate_dex_arb_opportunity(AVALANCHE_PROFILE, fresh, future, now_ms=SAMPLE_NOW_MS)
    assert res["viable"] is False
    assert res["skip_reason"] == "sell_pool_future_timestamp"


def test_stale_and_future_position_telemetry_fail_closed():
    stale_p = _pos(ts_ms=SAMPLE_NOW_MS - 50_000)
    ev_s = evaluate_liquidation_position(AVALANCHE_PROFILE, stale_p, D("36.00"), now_ms=SAMPLE_NOW_MS)
    assert ev_s["viable"] is False
    assert ev_s["skip_reason"] == "position_stale_telemetry"

    fut_p = _pos(ts_ms=SAMPLE_NOW_MS + 100)
    ev_f = evaluate_liquidation_position(AVALANCHE_PROFILE, fut_p, D("36.00"), now_ms=SAMPLE_NOW_MS)
    assert ev_f["viable"] is False
    assert ev_f["skip_reason"] == "position_future_timestamp"


def test_stale_chain_snapshot_fails_closed_entire_chain():
    snaps = build_offline_sample_snapshots()
    snaps[CHAIN_XLAYER]["snapshot_ts_ms"] = SAMPLE_NOW_MS - 99_999
    rep = scan_dropin_chains(snaps, SAMPLE_NOW_MS)
    xl = rep["chains"]["xlayer"]
    assert xl["status"] == "FAIL_CLOSED"
    assert "snapshot_stale" in xl["fail_closed_reasons"]
    assert xl["ranked_arbs"] == []
    assert xl["daily_ev_summary"]["combined_daily_ev_usd"] == "0"


def test_negative_or_bool_now_ms_raises():
    snaps = build_offline_sample_snapshots()
    with pytest.raises(ScannerValidationError):
        scan_dropin_chains(snaps, -1)
    with pytest.raises(ScannerValidationError):
        scan_dropin_chains(snaps, True)  # type: ignore[arg-type]


def test_exact_60_digit_health_factor_boundary_cross_multiplication():
    # Exact HF == 1.000000000000000000000000000000000000 -> NOT liquidatable
    p_exact = _pos(collateral_qty=D("1000"), debt_usd=D("30000"), lltv=D("0.75"))
    ev_eq = evaluate_liquidation_position(AVALANCHE_PROFILE, p_exact, D("40"), now_ms=SAMPLE_NOW_MS)
    assert ev_eq["health_factor"] == D("1")
    assert ev_eq["liquidatable"] is False

    # Dip price by 1e-30 (exact Decimal literal, avoiding Python's 28-digit default context rounding)
    # -> still strictly < 1 at 60-digit precision => liquidatable!
    tiny_dip_px = D("39.999999999999999999999999999999")
    ev_lt = evaluate_liquidation_position(AVALANCHE_PROFILE, p_exact, tiny_dip_px, now_ms=SAMPLE_NOW_MS)
    assert ev_lt["liquidatable"] is True
    assert ev_lt["health_factor"] < D("1")


def test_quadratic_arb_optimal_size_beats_suboptimal_neighbors():
    p1 = _pool(pool_id="a", mid_price=D("100.00"), fee_bps=D("5"), liquidity_usd=D("1000000"), step_kind=STEP_V3_POOL)
    p2 = _pool(pool_id="b", mid_price=D("101.00"), fee_bps=D("5"), liquidity_usd=D("1000000"), step_kind=STEP_V3_POOL)
    res = evaluate_dex_arb_opportunity(AVALANCHE_PROFILE, p1, p2, now_ms=SAMPLE_NOW_MS)
    q_star = res["optimal_notional_usd"]
    # net_edge = 0.01 - 0.001 = 0.009; k_imp = 1/1e6 => q_star = 0.009 / (2e-6) = $4,500
    assert q_star == D("4500")
    # Pre-gas profit function f(Q) = Q * 0.009 - 1e-6 * Q^2
    def f(q: Decimal) -> Decimal:
        return q * D("0.009") - D("1e-6") * q * q

    assert f(q_star) > f(q_star * D("0.9"))
    assert f(q_star) > f(q_star * D("1.1"))


def test_arb_spread_below_fees_rejected():
    p1 = _pool(pool_id="a", mid_price=D("100.00"), fee_bps=D("15"), step_kind=STEP_V3_POOL)
    p2 = _pool(pool_id="b", mid_price=D("100.20"), fee_bps=D("15"), step_kind=STEP_V3_POOL)  # 20 bps < 30 bps fees
    res = evaluate_dex_arb_opportunity(AVALANCHE_PROFILE, p1, p2, now_ms=SAMPLE_NOW_MS)
    assert res["viable"] is False
    assert res["skip_reason"] == "spread_below_fees"


def test_arb_pair_mismatch_raises():
    p1 = _pool(pool_id="a", pair="AVAX/USDC")
    p2 = _pool(pool_id="b", pair="BTC.b/USDC")
    with pytest.raises(ScannerValidationError):
        evaluate_dex_arb_opportunity(AVALANCHE_PROFILE, p1, p2, now_ms=SAMPLE_NOW_MS)


def test_invalid_lltv_close_factor_and_bonus_rejected():
    for bad_lltv in (D("0"), D("-0.5"), D("1.01")):
        with pytest.raises(ScannerValidationError):
            _pos(lltv=bad_lltv)
    for bad_cf in (D("0"), D("-0.1"), D("1.5")):
        with pytest.raises(ScannerValidationError):
            _pos(close_factor=bad_cf)
    for bad_bonus in (D("-1"), D("10000"), D("12000")):
        with pytest.raises(ScannerValidationError):
            _pos(liquidation_bonus_bps=bad_bonus)


def test_aave_v3_position_requires_explicit_bonus():
    with pytest.raises(ScannerValidationError):
        _pos(protocol=PROTOCOL_AAVE_V3, liquidation_bonus_bps=None)


def test_config_validation_rejects_bad_shocks_and_bytecode():
    with pytest.raises(ScannerValidationError):
        DropInScannerConfig(stress_shocks_pct=(D("5"),))  # Positive shock invalid
    with pytest.raises(ScannerValidationError):
        DropInScannerConfig(stress_shocks_pct=())
    with pytest.raises(ScannerValidationError):
        DropInScannerConfig(expected_bytecode_sha256="not_a_hash")
    with pytest.raises(ScannerValidationError):
        DropInScannerConfig(max_liq_slippage_bps=D("10000"))


def test_duplicate_position_id_rejected_and_duplicate_chain_raises():
    snaps = build_offline_sample_snapshots()
    snaps[CHAIN_AVALANCHE]["lending_positions"].append(copy.deepcopy(snaps[CHAIN_AVALANCHE]["lending_positions"][0]))
    rep = scan_dropin_chains(snaps, SAMPLE_NOW_MS)
    assert any(r["reason"] == "duplicate_position_id" for r in rep["chains"]["avalanche"]["rejected_positions"])

    dup_list = [snaps[CHAIN_AVALANCHE], snaps[CHAIN_AVALANCHE]]
    with pytest.raises(ScannerValidationError):
        scan_dropin_chains(dup_list, SAMPLE_NOW_MS)


def test_empty_chain_snapshots_rejected():
    with pytest.raises(ScannerValidationError):
        scan_dropin_chains({}, SAMPLE_NOW_MS)
    with pytest.raises(ScannerValidationError):
        scan_dropin_chains([], SAMPLE_NOW_MS)


# ===========================================================================
# 6. Stress Cliffs (-5%..-25%), Multi-Chain Aggregation & Permutation Invariance (8 tests)
# ===========================================================================


def test_stress_cliffs_exact_rungs_and_monotonic_convexity():
    snaps = build_offline_sample_snapshots()
    rep = scan_dropin_chains(snaps, SAMPLE_NOW_MS)
    expected_rungs = ["-5", "-10", "-15", "-20", "-25"]
    for slug in ("avalanche", "xlayer", "flare", "plasma"):
        cliffs = rep["chains"][slug]["stress_cliffs"]
        assert [c["shock_pct"] for c in cliffs] == expected_rungs
        counts = [c["cumulative_liquidatable_count"] for c in cliffs]
        debts = [D(c["debt_at_risk_usd"]) for c in cliffs]
        assert counts == sorted(counts)
        assert debts == sorted(debts)


def test_combined_multichain_daily_ev_equals_exact_sum_of_chains():
    snaps = build_offline_sample_snapshots()
    rep = scan_dropin_chains(snaps, SAMPLE_NOW_MS)
    total_ev = sum((D(c["daily_ev_summary"]["combined_daily_ev_usd"]) for c in rep["chains"].values()), D("0"))
    total_arb = sum((D(c["daily_ev_summary"]["active_dex_arb_daily_ev_usd"]) for c in rep["chains"].values()), D("0"))
    total_liq = sum((D(c["daily_ev_summary"]["active_liquidation_daily_ev_usd"]) for c in rep["chains"].values()), D("0"))
    assert D(rep["summary"]["combined_daily_ev_usd"]) == total_ev
    assert D(rep["summary"]["combined_dex_arb_daily_ev_usd"]) == total_arb
    assert D(rep["summary"]["combined_liquidation_daily_ev_usd"]) == total_liq
    assert total_ev > D("0")
    assert rep["summary"]["chains_scanned"] == 4
    assert rep["summary"]["all_chains_zero_solidity_edit"] is True


def test_mapping_and_sequence_snapshot_inputs_produce_identical_digest():
    snaps_map = build_offline_sample_snapshots()
    snaps_seq = [snaps_map[CHAIN_PLASMA], snaps_map[CHAIN_FLARE], snaps_map[CHAIN_XLAYER], snaps_map[CHAIN_AVALANCHE]]
    rep_map = scan_dropin_chains(snaps_map, SAMPLE_NOW_MS)
    rep_seq = scan_dropin_chains(snaps_seq, SAMPLE_NOW_MS)
    assert rep_map["report_sha256"] == rep_seq["report_sha256"]


def test_permutation_invariance_of_pools_and_positions():
    s1 = build_offline_sample_snapshots()
    s2 = copy.deepcopy(s1)
    for snap in s2.values():
        snap["dex_pools"] = list(reversed(snap["dex_pools"]))
        snap["lending_positions"] = list(reversed(snap["lending_positions"]))
    r1 = scan_dropin_chains(s1, SAMPLE_NOW_MS)
    r2 = scan_dropin_chains(s2, SAMPLE_NOW_MS)
    assert r1["report_sha256"] == r2["report_sha256"]


def test_ranked_arbs_and_liquidations_sorted_descending_by_ev():
    rep = scan_dropin_chains(build_offline_sample_snapshots(), SAMPLE_NOW_MS)
    for chain in rep["chains"].values():
        arb_evs = [D(a["expected_ev_usd"]) for a in chain["ranked_arbs"]]
        assert arb_evs == sorted(arb_evs, reverse=True)
        liq_evs = [D(l["expected_ev_usd"]) for l in chain["liquidations"]]
        assert liq_evs == sorted(liq_evs, reverse=True)


def test_xlayer_sample_exercises_morpho_0bp_for_both_arb_and_aave_liq():
    rep = scan_dropin_chains(build_offline_sample_snapshots(), SAMPLE_NOW_MS)
    xl = rep["chains"]["xlayer"]
    arb_paths = {a["execution_path"] for a in xl["ranked_arbs"]}
    assert PATH_A_MORPHO_FLASH_ARB in arb_paths  # UniV3 <-> PotatoSwap uses Morpho 0-bp flash
    assert PATH_D_V3_FLASH_ARB in arb_paths      # UniV3 <-> Kaliber uses direct V3 callback
    liq_by_id = {l["position_id"]: l for l in xl["liquidations"]}
    assert liq_by_id["xlayer_aave_pos_01"]["execution_path"] == PATH_C_AAVE_LIQUIDATION
    assert liq_by_id["xlayer_aave_pos_01"]["flash_kind"] == FLASH_MORPHO
    assert liq_by_id["xlayer_aave_pos_01"]["flash_fee_bps"] == "0"
    assert liq_by_id["xlayer_morpho_pos_01"]["execution_path"] == PATH_E_MORPHO_LIQUIDATION
    assert liq_by_id["xlayer_morpho_pos_01"]["flash_fee_bps"] == "0"


def test_avalanche_sample_exercises_path_b_path_c_and_path_d():
    rep = scan_dropin_chains(build_offline_sample_snapshots(), SAMPLE_NOW_MS)
    avax = rep["chains"]["avalanche"]
    arb_paths = {a["execution_path"] for a in avax["ranked_arbs"]}
    assert PATH_D_V3_FLASH_ARB in arb_paths   # UniV3 (STEP_V3_POOL) <-> Pharaoh DLMM (STEP_ROUTER_CALL)
    assert PATH_B_AAVE_FLASH_ARB in arb_paths  # LFJ (STEP_ROUTER_CALL) <-> Pharaoh DLMM (STEP_ROUTER_CALL) -> 5 bp Aave flash
    liq_by_id = {l["position_id"]: l for l in avax["liquidations"]}
    assert liq_by_id["avax_aave_pos_01"]["execution_path"] == PATH_C_AAVE_LIQUIDATION
    assert liq_by_id["avax_aave_pos_01"]["flash_kind"] == FLASH_AAVE
    assert liq_by_id["avax_aave_pos_01"]["flash_fee_bps"] == "5"


def test_flare_sample_exercises_algebra_v3_direct_arb_and_morpho_liq_zero_oev():
    rep = scan_dropin_chains(build_offline_sample_snapshots(), SAMPLE_NOW_MS)
    flr = rep["chains"]["flare"]
    assert flr["ftso_v2_zero_oev_verified"] is True
    assert flr["oev_leakage_share"] == "0"
    assert len(flr["ranked_arbs"]) == 1
    assert flr["ranked_arbs"][0]["execution_path"] == PATH_D_V3_FLASH_ARB
    assert {flr["ranked_arbs"][0]["buy_step_kind"], flr["ranked_arbs"][0]["sell_step_kind"]} == {
        STEP_ALGEBRA_POOL,
        STEP_V3_POOL,
    }
    liq_by_id = {l["position_id"]: l for l in flr["liquidations"]}
    assert liq_by_id["flare_morpho_fxrp_01"]["execution_path"] == PATH_E_MORPHO_LIQUIDATION
    assert liq_by_id["flare_morpho_fxrp_01"]["viable"] is True


# ===========================================================================
# 7. Tamper-Evident Digest & prefix_sha256 Causality Proof (10 tests)
# ===========================================================================


def test_verify_dropin_scan_passes_on_authentic_report():
    rep = scan_dropin_chains(build_offline_sample_snapshots(), SAMPLE_NOW_MS)
    assert verify_dropin_scan(rep) is True
    assert len(rep["report_sha256"]) == 64


@pytest.mark.parametrize(
    "mutator",
    [
        lambda r: r["summary"].__setitem__("combined_daily_ev_usd", "999999"),
        lambda r: r["chains"]["avalanche"].__setitem__("status", "TAMPERED"),
        lambda r: r.__setitem__("paper_shadow_only", False),
        lambda r: r.__setitem__("live_order_capable", True),
        lambda r: r.__setitem__("execution_mode", "LIVE"),
        lambda r: r.__setitem__("sealed_bytecode_sha256", "a" * 64),
        lambda r: r.__setitem__("schema", "apex.fake.v9"),
        lambda r: r.__setitem__("report_sha256", "0" * 64),
        lambda r: r.pop("report_sha256"),
    ],
)
def test_verify_dropin_scan_rejects_any_tampering(mutator):
    rep = scan_dropin_chains(build_offline_sample_snapshots(), SAMPLE_NOW_MS)
    tampered = copy.deepcopy(rep)
    mutator(tampered)
    assert verify_dropin_scan(tampered) is False


def test_verify_dropin_scan_rejects_non_mapping():
    assert verify_dropin_scan(None) is False  # type: ignore[arg-type]
    assert verify_dropin_scan([]) is False    # type: ignore[arg-type]


def test_prove_causality_default_timeline_passes_all_cuts_and_perturbations():
    proof = prove_causality()
    assert proof["passed"] is True
    assert proof["offending_index"] is None
    assert proof["cuts_checked"] == 5
    assert proof["perturbations_checked"] == ("truncate", "shuffle", "reverse", "negate", "perturb")
    assert set(proof["prefix_sha256"].keys()) == {1, 2, 3, 4, 5}
    for h in proof["prefix_sha256"].values():
        assert re.fullmatch(r"[0-9a-f]{64}", h)


def test_prove_causality_is_deterministic_across_repeated_runs():
    p1 = prove_causality(seed=42)
    p2 = prove_causality(seed=42)
    assert p1 == p2


def test_prove_causality_catches_lookahead_leak_with_exact_offending_index():
    def leaky_signal(seq):
        base = causal_scan_digest_series(seq)
        # Deliberately leak last frame's digest into index 0!
        return [base[0] ^ base[-1]] + base[1:]

    proof = prove_causality(fn=leaky_signal)
    assert proof["passed"] is False
    assert proof["offending_index"] == 0
    assert proof["cut"] == 1
    assert proof["perturbation"] == "truncate"


def test_prove_causality_rejects_too_few_frames_or_invalid_cuts():
    tl = build_offline_sample_timeline()
    with pytest.raises(ScannerValidationError):
        prove_causality(tl[:1])
    with pytest.raises(ScannerValidationError):
        prove_causality(tl, cuts=[0])
    with pytest.raises(ScannerValidationError):
        prove_causality(tl, cuts=[len(tl)])


def test_causal_scan_digest_series_handles_malformed_future_frame_without_prefix_drift():
    tl = build_offline_sample_timeline()
    clean = causal_scan_digest_series(tl)
    corrupted = copy.deepcopy(tl)
    corrupted[-1] = {"bad": "frame"}
    with_bad_tail = causal_scan_digest_series(corrupted)
    assert with_bad_tail[:-1] == clean[:-1]
    assert with_bad_tail[-1] != clean[-1]


# ===========================================================================
# 8. CLI Verification: Atomic, Host-Path-Free, Address-Masked JSON (6 tests)
# ===========================================================================


def test_cli_offline_sample_writes_verified_atomic_json(tmp_path: Path, capsys):
    out_file = tmp_path / "nested" / "avalanche_xlayer_scanner.json"
    rc = main(["--offline-sample", "--out", str(out_file)])
    assert rc == 0
    assert out_file.is_file()

    raw_text = out_file.read_text(encoding="utf-8")
    payload = json.loads(raw_text)
    assert verify_dropin_scan(payload) is True
    assert payload["summary"]["chains_scanned"] == 4
    assert payload["sealed_bytecode_sha256"] == SEALED_BYTECODE_SHA256

    # Stdout prints clean summary without leaking absolute host path
    stdout_obj = json.loads(capsys.readouterr().out.strip())
    assert stdout_obj["out_file"] == "avalanche_xlayer_scanner.json"
    assert stdout_obj["report_sha256"] == payload["report_sha256"]


def test_cli_output_is_host_path_free_and_address_masked(tmp_path: Path):
    out_file = tmp_path / "scanner_out.json"
    rc = main(["--offline-sample", "--out", str(out_file)])
    assert rc == 0
    raw = out_file.read_text(encoding="utf-8")

    # Zero Windows/UNC/POSIX/tilde host paths
    assert not re.search(r"[A-Za-z]:[\\/]", raw)
    assert not re.search(r"/(?:home|Users|root|var|etc|opt|srv|tmp|mnt|private)/", raw)
    assert "\\\\" not in raw
    # Zero unmasked 0x40 addresses or 0x64 hex literals
    assert not re.search(r"0x[0-9a-fA-F]{40}", raw)
    assert not re.search(r"0x[0-9a-fA-F]{64}", raw)


def test_cli_avalanche_svr_active_flag_rotates_and_verifies(tmp_path: Path):
    out_file = tmp_path / "svr_rotated.json"
    rc = main(["--offline-sample", "--avalanche-svr-active", "--out", str(out_file)])
    assert rc == 0
    payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert verify_dropin_scan(payload) is True
    assert payload["chains"]["avalanche"]["status"] == "SVR_ROTATED"
    assert payload["chains"]["avalanche"]["operating_mode"] == MODE_PGA_ARB_ROTATED
    assert payload["summary"]["chains_svr_rotated"] == 1


def test_cli_byte_identical_determinism_across_runs(tmp_path: Path):
    out1 = tmp_path / "run1.json"
    out2 = tmp_path / "run2.json"
    assert main(["--offline-sample", "--now-ms", str(SAMPLE_NOW_MS), "--out", str(out1)]) == 0
    assert main(["--offline-sample", "--now-ms", str(SAMPLE_NOW_MS), "--out", str(out2)]) == 0
    assert out1.read_bytes() == out2.read_bytes()


def test_cli_rejects_negative_now_ms(tmp_path: Path):
    with pytest.raises(SystemExit) as exc:
        main(["--offline-sample", "--now-ms", "-5", "--out", str(tmp_path / "bad.json")])
    assert exc.value.code != 0


def test_cli_requires_offline_sample_flag(tmp_path: Path):
    with pytest.raises(SystemExit) as exc:
        main(["--out", str(tmp_path / "missing_flag.json")])
    assert exc.value.code != 0
