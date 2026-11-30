"""Wave 37-B tests for apex/nextgen_zero_cap_infra_kit.py (Pure Lane A)."""
from __future__ import annotations

import ast
import copy
import json
import re
from decimal import Decimal
from pathlib import Path

import pytest

import apex.nextgen_zero_cap_infra_kit as kit
from apex.nextgen_zero_cap_infra_kit import (
    BASE_FLASHBLOCKS_SUB_BLOCK_MS,
    ETH_L1_PRIVATE_BUILDERS,
    EXECUTION_MODE,
    HL_CANCEL_PRIORITY_SLA_MS,
    HYPEREVM_COREWRITER_SETTLEMENT_MODE,
    HYPEREVM_SMALL_BLOCK_GAS_CAP,
    LIVE_ORDER_CAPABLE,
    PAPER_SHADOW_ONLY,
    SAMPLE_NOW_MS,
    SCHEMA,
    SOLANA_MAX_TX_ACCOUNT_LOCKS,
    SOLANA_MAX_TX_BYTES,
    SUI_DEFAULT_POOL_SIZE,
    HyperliquidNoncePool,
    InfraValidationError,
    SolanaInstructionSpec,
    SuiGasCoinPool,
    ViewerSafetyViolationError,
    assert_viewer_safe,
    build_nextgen_zero_cap_infra_snapshot,
    is_drift_blocked,
    pack_solana_alt_transaction,
    plan_evm_multibuilder_fanout,
    prove_l2_scorer_causality,
    reserve_sui_ptb_objects,
    route_solana_multipath_landing,
    score_live_l2_depth_imbalance,
    verify_nextgen_infra_snapshot,
    verify_pre_broadcast_simulation_gate,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "apex" / "nextgen_zero_cap_infra_kit.py"


# ---------------------------------------------------------------------------
# 0. Lane A posture & AST zero-trust isolation
# ---------------------------------------------------------------------------


def test_lane_a_posture_and_ast_import_purity():
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert SCHEMA == "apex.nextgen_zero_cap_infra_kit.v1"

    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    forbidden_top = {
        "web3",
        "ccxt",
        "eth_account",
        "hyperliquid",
        "solana",
        "solders",
        "requests",
        "httpx",
        "aiohttp",
        "socket",
        "subprocess",
        "keyring",
        "nacl",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("apex.live"), alias.name
                assert alias.name.split(".")[0] not in forbidden_top, alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("apex.live"), node.module
            assert node.module.split(".")[0] not in forbidden_top, node.module


# ---------------------------------------------------------------------------
# 1A. Solana ALT Byte-Budget Packer
# ---------------------------------------------------------------------------


def _make_sample_multi_hop_ix(num_extra_accounts: int = 36) -> tuple[list[SolanaInstructionSpec], dict[str, list[str]]]:
    extra = [f"pool_vault_acct_{i:02d}" for i in range(num_extra_accounts)]
    ixs = [
        SolanaInstructionSpec(
            program_id="prog_kamino_klend",
            accounts=tuple([("fee_payer_signer", True, True)] + [(a, False, True) for a in extra[:12]]),
            data_bytes=32,
        ),
        SolanaInstructionSpec(
            program_id="prog_raydium_clmm",
            accounts=tuple([("fee_payer_signer", True, True)] + [(a, False, True) for a in extra[12:24]]),
            data_bytes=40,
        ),
        SolanaInstructionSpec(
            program_id="prog_orca_whirlpool",
            accounts=tuple([("fee_payer_signer", True, True)] + [(a, False, False) for a in extra[24:]]),
            data_bytes=40,
        ),
    ]
    alts = {
        "alt_table_a": extra[:18],
        "alt_table_b": extra[18:],
    }
    return ixs, alts


def test_solana_alt_exact_byte_math_and_savings():
    ixs = [
        SolanaInstructionSpec(
            program_id="prog_raydium",
            accounts=(
                ("fee_payer_signer", True, True),
                ("acct_w1", False, True),
                ("acct_w2", False, True),
                ("acct_r1", False, False),
                ("acct_r2", False, False),
            ),
            data_bytes=16,
        )
    ]
    alts = {"alt_01": ("acct_w1", "acct_w2", "acct_r1", "acct_r2")}
    res = pack_solana_alt_transaction(ixs, alts)

    # Hand calculation:
    # Unique accounts = 6 (fee_payer_signer, prog_raydium, acct_w1, acct_w2, acct_r1, acct_r2)
    # sig_section = 1 + 64 = 65
    # ix_bytes = 1 (ix_cnt) + [1 (prog_idx) + 1 (acct_cnt) + 5 (acct_idxs) + 1 (data_len) + 16 (data)] = 25
    # Legacy = 65 + 3 (hdr) + (1 + 6*32) + 32 (bh) + 25 = 318
    # v0 static = 2 (fee_payer_signer, prog_raydium); ALT = 1 (alt_cnt) + [32 + 1+2 + 1+2] = 39
    # v0 = 65 + 1 (v0) + 3 (hdr) + (1 + 2*32) + 32 (bh) + 25 + 39 = 230
    assert res["accepted"] is True
    assert res["legacy_tx_bytes"] == 318
    assert res["v0_tx_bytes"] == 230
    assert res["bytes_saved"] == 88
    assert res["static_account_count"] == 2
    assert res["alt_writable_count"] == 2
    assert res["alt_readonly_count"] == 2
    assert res["headroom_bytes"] == SOLANA_MAX_TX_BYTES - 230


def test_solana_alt_packs_5hop_that_overflows_legacy_mtu_and_rejects_1232_overflow():
    ixs, alts = _make_sample_multi_hop_ix(36)
    packed = pack_solana_alt_transaction(ixs, alts)
    assert packed["legacy_fits_mtu"] is False
    assert packed["legacy_tx_bytes"] > SOLANA_MAX_TX_BYTES
    assert packed["fits_mtu"] is True
    assert packed["accepted"] is True
    assert packed["v0_tx_bytes"] <= SOLANA_MAX_TX_BYTES
    assert packed["bytes_saved"] > 900

    # Without ALT -> MUST fail closed on 1,232-byte MTU ceiling
    no_alt = pack_solana_alt_transaction(ixs, {})
    assert no_alt["accepted"] is False
    assert no_alt["fits_mtu"] is False
    assert no_alt["fail_closed"] is True
    assert "SOLANA_MTU_1232_EXCEEDED" in no_alt["reasons"]
    assert no_alt["overflow_bytes"] == no_alt["v0_tx_bytes"] - SOLANA_MAX_TX_BYTES

    # Oversized instruction data -> MUST fail closed on 1,232-byte MTU ceiling even with ALT
    huge_ix = [
        SolanaInstructionSpec(
            program_id="prog_raydium",
            accounts=(("fee_payer_signer", True, True), ("acct_1", False, True), ("acct_2", False, True)),
            data_bytes=1_200,
        )
    ]
    huge_res = pack_solana_alt_transaction(huge_ix, {"alt_01": ("acct_1", "acct_2")})
    assert huge_res["accepted"] is False
    assert huge_res["fits_mtu"] is False
    assert "SOLANA_MTU_1232_EXCEEDED" in huge_res["reasons"]


def test_solana_alt_enforces_64_account_lock_limit_and_static_signers_programs():
    # 63 non-static accounts + 1 fee_payer + 1 program = 65 unique accounts > 64 limit
    accts = [f"lock_acct_{i:02d}" for i in range(63)]
    ix = [
        SolanaInstructionSpec(
            program_id="prog_raydium",
            accounts=tuple([("fee_payer_signer", True, True)] + [(a, False, True) for a in accts]),
            data_bytes=16,
        )
    ]
    res = pack_solana_alt_transaction(ix, {"alt_big": accts})
    assert res["v0_tx_bytes"] <= SOLANA_MAX_TX_BYTES
    assert res["accepted"] is False
    assert "SOLANA_ACCOUNT_LOCK_LIMIT_64_EXCEEDED" in res["reasons"]

    # Signers & invoked program IDs placed inside ALT MUST still be promoted to static accounts
    small_ix = [
        SolanaInstructionSpec(
            program_id="prog_kamino",
            accounts=(
                ("fee_payer_signer", True, True),
                ("co_signer", True, False),
                ("acct_a", False, True),
                ("acct_b", False, False),
            ),
            data_bytes=8,
        )
    ]
    res2 = pack_solana_alt_transaction(
        small_ix,
        {"alt_mix": ("fee_payer_signer", "co_signer", "prog_kamino", "acct_a", "acct_b")},
    )
    assert res2["accepted"] is True
    assert res2["static_account_count"] == 3  # fee_payer_signer, co_signer, prog_kamino
    assert res2["alt_loaded_total"] == 2  # only acct_a, acct_b

    # 1-account ALT is pruned when prune_unprofitable_alts=True
    prune_ix = [
        SolanaInstructionSpec(
            program_id="prog_kamino",
            accounts=(("fee_payer_signer", True, True), ("solo_acct", False, True)),
            data_bytes=8,
        )
    ]
    pruned = pack_solana_alt_transaction(prune_ix, {"alt_solo": ("solo_acct",)}, prune_unprofitable_alts=True)
    assert pruned["pruned_alt_tables"] == ["alt_solo"]
    assert pruned["active_alt_tables"] == []


def test_solana_alt_and_router_hard_block_drift_including_program_id():
    drift_pid = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
    assert is_drift_blocked("drift") is True
    assert is_drift_blocked("DRIFT_V2") is True
    assert is_drift_blocked(drift_pid) is True
    assert is_drift_blocked("raydium_clmm") is False

    # Packer rejects Drift program ID and never echoes the raw Base58 string
    ix = [
        SolanaInstructionSpec(
            program_id=drift_pid,
            accounts=(("fee_payer_signer", True, True), ("vault_01", False, True)),
            data_bytes=16,
        )
    ]
    packed = pack_solana_alt_transaction(ix, {})
    assert packed["accepted"] is False
    assert packed["drift_blocked"] is True
    assert "DRIFT_HARD_BLOCKED" in packed["reasons"]
    assert drift_pid not in json.dumps(packed)
    assert_viewer_safe(packed)

    # Router rejects Drift venue & Drift flash lender & Drift program ID
    for kwargs in (
        {"venues": ("drift_v2", "raydium_clmm")},
        {"venues": ("raydium_clmm",), "flash_lender": "drift"},
        {"venues": (drift_pid,)},
    ):
        routed = route_solana_multipath_landing(
            route_id="sol_arb_01",
            gross_ev_lamports=500_000,
            telemetry_ts_ms=SAMPLE_NOW_MS,
            now_ms=SAMPLE_NOW_MS,
            **kwargs,
        )
        assert routed["accepted"] is False
        assert routed["drift_blocked"] is True
        assert "DRIFT_HARD_BLOCKED" in routed["reasons"]
        assert drift_pid not in json.dumps(routed)


# ---------------------------------------------------------------------------
# 1B. Solana ShredStream / SWQoS / Jito BAM Multi-Path Router
# ---------------------------------------------------------------------------


def test_solana_multipath_router_happy_path_and_strict_tip_cap():
    res = route_solana_multipath_landing(
        route_id="sol_ray_orca_kamino",
        venues=("raydium_clmm", "orca_whirlpool"),
        gross_ev_lamports=400_000,
        flash_lender="kamino",
        flash_fee_bps=Decimal("0.1"),
        flash_fee_verified=True,
        borrow_lamports=5_000_000_000,  # 5 SOL * 0.1 bp = 50,000 lamports
        base_fee_lamports=5_000,
        priority_fee_lamports=15_000,
        min_net_profit_lamports=20_000,
        competitor_p75_tip_lamports=80_000,
        max_tip_share=Decimal("0.50"),
        shredstream_lead_ms=110,
        bam_elapsed_ms=12,
        leader_is_jito=True,
        leader_verified=True,
        telemetry_ts_ms=SAMPLE_NOW_MS - 50,
        now_ms=SAMPLE_NOW_MS,
    )
    assert res["accepted"] is True
    assert res["pre_tip_ev_lamports"] == 330_000  # 400k - 50k - 5k - 15k
    assert res["strict_tip_ceiling_lamports"] == 164_999  # strictly < 330,000 * 0.50 = 165,000
    assert res["planned_tip_lamports"] == 80_000
    assert res["net_ev_lamports"] == 250_000
    assert res["multipath_endpoint_count"] == 3
    assert Decimal(res["modeled_landing_rate"]) >= Decimal("0.65")

    # Exact equality to pre_tip_ev * max_tip_share MUST be rejected (must be strictly <)
    eq_tip = route_solana_multipath_landing(
        route_id="sol_eq_tip",
        venues=("raydium_clmm",),
        gross_ev_lamports=220_000,
        base_fee_lamports=5_000,
        priority_fee_lamports=15_000,  # pre_tip_ev = 200,000
        proposed_tip_lamports=100_000,  # == 200,000 * 0.50 -> NOT strictly <
        max_tip_share=Decimal("0.50"),
        telemetry_ts_ms=SAMPLE_NOW_MS,
        now_ms=SAMPLE_NOW_MS,
    )
    assert eq_tip["accepted"] is False
    assert "TIP_EXCEEDS_MAX_EV_SHARE" in eq_tip["reasons"]

    # Negative-EV tip (tip > pre_tip_ev) rejected
    neg_ev = route_solana_multipath_landing(
        route_id="sol_neg_ev",
        venues=("raydium_clmm",),
        gross_ev_lamports=50_000,
        base_fee_lamports=5_000,
        priority_fee_lamports=15_000,
        proposed_tip_lamports=40_000,
        max_tip_share=Decimal("0.90"),
        telemetry_ts_ms=SAMPLE_NOW_MS,
        now_ms=SAMPLE_NOW_MS,
    )
    assert neg_ev["accepted"] is False
    assert neg_ev["planned_tip_lamports"] == 0


def test_solana_multipath_router_guards_leader_kamino_bam_shredstream_sandwich_stale():
    # Non-Jito or unverified leader refused when atomic bundle required
    non_jito = route_solana_multipath_landing(
        route_id="sol_non_jito",
        venues=("raydium_clmm",),
        gross_ev_lamports=300_000,
        leader_is_jito=False,
        leader_verified=True,
        require_atomic_bundle=True,
        telemetry_ts_ms=SAMPLE_NOW_MS,
        now_ms=SAMPLE_NOW_MS,
    )
    assert non_jito["accepted"] is False
    assert "NON_JITO_OR_UNVERIFIED_LEADER_REFUSED" in non_jito["reasons"]

    # Kamino 0 bp refused even if caller sets flash_fee_verified=True
    kamino_zero = route_solana_multipath_landing(
        route_id="sol_kamino_0",
        venues=("raydium_clmm",),
        gross_ev_lamports=300_000,
        flash_lender="kamino",
        flash_fee_bps=Decimal("0"),
        flash_fee_verified=True,
        telemetry_ts_ms=SAMPLE_NOW_MS,
        now_ms=SAMPLE_NOW_MS,
    )
    assert kamino_zero["accepted"] is False
    assert "KAMINO_UNVERIFIED_ZERO_BP_REFUSED" in kamino_zero["reasons"]

    # Kamino > 1 bp ceiling refused
    kamino_high = route_solana_multipath_landing(
        route_id="sol_kamino_high",
        venues=("raydium_clmm",),
        gross_ev_lamports=300_000,
        flash_lender="kamino",
        flash_fee_bps=Decimal("1.5"),
        flash_fee_verified=True,
        telemetry_ts_ms=SAMPLE_NOW_MS,
        now_ms=SAMPLE_NOW_MS,
    )
    assert kamino_high["accepted"] is False
    assert "KAMINO_FLASH_FEE_EXCEEDS_1BP_CEILING" in kamino_high["reasons"]

    # Verified MarginFi V2 0 bp allowed
    marginfi_ok = route_solana_multipath_landing(
        route_id="sol_marginfi_ok",
        venues=("raydium_clmm",),
        gross_ev_lamports=300_000,
        flash_lender="marginfi_v2",
        flash_fee_bps=Decimal("0"),
        flash_fee_verified=True,
        telemetry_ts_ms=SAMPLE_NOW_MS,
        now_ms=SAMPLE_NOW_MS,
    )
    assert marginfi_ok["accepted"] is True

    # Jito BAM 20 ms window missed
    bam_late = route_solana_multipath_landing(
        route_id="sol_bam_late",
        venues=("raydium_clmm",),
        gross_ev_lamports=300_000,
        bam_elapsed_ms=21,
        telemetry_ts_ms=SAMPLE_NOW_MS,
        now_ms=SAMPLE_NOW_MS,
    )
    assert bam_late["accepted"] is False
    assert "JITO_BAM_20MS_WINDOW_MISSED" in bam_late["reasons"]

    # ShredStream lead > 200 ms anomaly rejected
    shred_bad = route_solana_multipath_landing(
        route_id="sol_shred_bad",
        venues=("raydium_clmm",),
        gross_ev_lamports=300_000,
        shredstream_lead_ms=250,
        telemetry_ts_ms=SAMPLE_NOW_MS,
        now_ms=SAMPLE_NOW_MS,
    )
    assert shred_bad["accepted"] is False
    assert "SHREDSTREAM_LEAD_EXCEEDS_200MS_CEILING" in shred_bad["reasons"]

    # Retail sandwiching / customer frontrunning permanently blocked
    sandwich = route_solana_multipath_landing(
        route_id="sol_bad_edge",
        venues=("raydium_clmm",),
        gross_ev_lamports=300_000,
        opportunity_kind="retail_sandwich",
        telemetry_ts_ms=SAMPLE_NOW_MS,
        now_ms=SAMPLE_NOW_MS,
    )
    assert sandwich["accepted"] is False
    assert "SANDWICH_OR_FORBIDDEN_EDGE_BLOCKED" in sandwich["reasons"]

    # Stale telemetry rejected
    stale = route_solana_multipath_landing(
        route_id="sol_stale",
        venues=("raydium_clmm",),
        gross_ev_lamports=300_000,
        telemetry_ts_ms=SAMPLE_NOW_MS - 5_000,
        now_ms=SAMPLE_NOW_MS,
        max_telemetry_age_ms=2_000,
    )
    assert stale["accepted"] is False
    assert "STALE_TELEMETRY" in stale["reasons"]


# ---------------------------------------------------------------------------
# 2A. EVM & HyperEVM Multi-Builder Private Relay Fan-Out
# ---------------------------------------------------------------------------


def test_evm_multibuilder_ethereum_base_arbitrum_hyperevm_routing():
    # Ethereum L1: 4 private builders, zero public mempool
    eth = plan_evm_multibuilder_fanout(
        chain="ethereum",
        expected_net_profit_wei=10_000_000,
        estimated_gas_units=300_000,
        max_bid_share=Decimal("0.40"),
        telemetry_ts_ms=SAMPLE_NOW_MS,
        now_ms=SAMPLE_NOW_MS,
    )
    assert eth["accepted"] is True
    assert tuple(eth["private_relays"]) == ETH_L1_PRIVATE_BUILDERS
    assert eth["public_mempool_allowed"] is False
    assert eth["zero_mempool_leakage"] is True
    assert eth["planned_bid_or_tip_wei"] == 3_999_999  # strictly < 10_000_000 * 0.40

    # Ethereum L1: all builders unhealthy -> fail closed, NEVER public mempool
    eth_down = plan_evm_multibuilder_fanout(
        chain="ethereum",
        expected_net_profit_wei=10_000_000,
        estimated_gas_units=300_000,
        builder_health={b: False for b in ETH_L1_PRIVATE_BUILDERS},
        telemetry_ts_ms=SAMPLE_NOW_MS,
        now_ms=SAMPLE_NOW_MS,
    )
    assert eth_down["accepted"] is False
    assert eth_down["public_mempool_allowed"] is False
    assert "NO_HEALTHY_PRIVATE_BUILDERS" in eth_down["reasons"]

    # Base: 200ms Flashblocks pass vs missed window
    base_ok = plan_evm_multibuilder_fanout(
        chain="base",
        expected_net_profit_wei=5_000_000,
        estimated_gas_units=250_000,
        flashblocks_elapsed_ms=170,
        rpc_rtt_ms=30,  # exactly 200 ms -> fits
        telemetry_ts_ms=SAMPLE_NOW_MS,
        now_ms=SAMPLE_NOW_MS,
    )
    assert base_ok["accepted"] is True
    assert base_ok["inclusion_path"] == "BASE_200MS_FLASHBLOCKS"

    base_late = plan_evm_multibuilder_fanout(
        chain="base",
        expected_net_profit_wei=5_000_000,
        estimated_gas_units=250_000,
        flashblocks_elapsed_ms=180,
        rpc_rtt_ms=25,  # 205 ms > 200 ms -> missed
        telemetry_ts_ms=SAMPLE_NOW_MS,
        now_ms=SAMPLE_NOW_MS,
    )
    assert base_late["accepted"] is False
    assert "BASE_FLASHBLOCKS_200MS_WINDOW_MISSED" in base_late["reasons"]

    # Arbitrum: Timeboost express lane (< share) vs standard FCFS (>= share)
    arb_tb = plan_evm_multibuilder_fanout(
        chain="arbitrum",
        expected_net_profit_wei=10_000,
        estimated_gas_units=400_000,
        max_bid_share=Decimal("0.35"),
        timeboost_express_bid_wei=3_499,  # strictly < 3,500
        telemetry_ts_ms=SAMPLE_NOW_MS,
        now_ms=SAMPLE_NOW_MS,
    )
    assert arb_tb["accepted"] is True
    assert arb_tb["inclusion_path"] == "ARBITRUM_TIMEBOOST_EXPRESS_LANE"
    assert arb_tb["planned_bid_or_tip_wei"] == 3_499

    arb_eq = plan_evm_multibuilder_fanout(
        chain="arbitrum",
        expected_net_profit_wei=10_000,
        estimated_gas_units=400_000,
        max_bid_share=Decimal("0.35"),
        timeboost_express_bid_wei=3_500,  # == 3,500 -> fallback to FCFS
        telemetry_ts_ms=SAMPLE_NOW_MS,
        now_ms=SAMPLE_NOW_MS,
    )
    assert arb_eq["accepted"] is True
    assert arb_eq["inclusion_path"] == "ARBITRUM_STANDARD_FCFS"
    assert arb_eq["planned_bid_or_tip_wei"] == 0

    # HyperEVM Chain 999: 2.7M gas cap & ASYNCHRONOUS CoreWriter flag
    hevm_ok = plan_evm_multibuilder_fanout(
        chain="hyperevm",
        expected_net_profit_wei=10_000_000,
        estimated_gas_units=HYPEREVM_SMALL_BLOCK_GAS_CAP,
        uses_corewriter=False,
        require_single_tx_atomic=True,
        telemetry_ts_ms=SAMPLE_NOW_MS,
        now_ms=SAMPLE_NOW_MS,
    )
    assert hevm_ok["accepted"] is True
    assert hevm_ok["chain_id"] == 999
    assert hevm_ok["corewriter_settlement_mode"] == HYPEREVM_COREWRITER_SETTLEMENT_MODE
    assert hevm_ok["corewriter_single_tx_atomic"] is False

    hevm_gas_over = plan_evm_multibuilder_fanout(
        chain="hyperevm",
        expected_net_profit_wei=10_000_000,
        estimated_gas_units=HYPEREVM_SMALL_BLOCK_GAS_CAP + 1,
        uses_corewriter=False,
        telemetry_ts_ms=SAMPLE_NOW_MS,
        now_ms=SAMPLE_NOW_MS,
    )
    assert hevm_gas_over["accepted"] is False
    assert "HYPEREVM_SMALL_BLOCK_2_7M_GAS_CAP_EXCEEDED" in hevm_gas_over["reasons"]

    hevm_cw_atomic = plan_evm_multibuilder_fanout(
        chain="hyperevm",
        expected_net_profit_wei=10_000_000,
        estimated_gas_units=1_200_000,
        uses_corewriter=True,
        require_single_tx_atomic=True,
        telemetry_ts_ms=SAMPLE_NOW_MS,
        now_ms=SAMPLE_NOW_MS,
    )
    assert hevm_cw_atomic["accepted"] is False
    assert "HYPEREVM_COREWRITER_ASYNCHRONOUS_NOT_SINGLE_TX_ATOMIC" in hevm_cw_atomic["reasons"]


# ---------------------------------------------------------------------------
# 2B. Pre-Broadcast revm / eth_call Simulation Gate
# ---------------------------------------------------------------------------


def test_revm_pre_broadcast_simulation_gate_boundaries_and_refusals():
    base_kwargs = dict(
        chain="ethereum",
        sim_reverted=False,
        simulated_gas_used=200_000,
        gas_safety_ceiling=400_000,
        gas_price_wei=10_000,  # gas_cost = 2_000_000_000
        builder_tip_wei=500_000_000,
        gross_profit_wei=3_000_000_001,  # net = 3_000_000_001 > 2_000M + 500M + 500M = 3_000M
        flash_loan_fee_wei=0,
        safety_margin_wei=500_000_000,
        expected_out_amount=1_000_000,
        simulated_out_amount=999_000,
        min_out_amount=995_000,
        fee_on_transfer_or_hook_bps=Decimal("10"),
        sim_state_block=22_000_000,
        head_block=22_000_000,
        sim_ts_ms=SAMPLE_NOW_MS - 10,
        now_ms=SAMPLE_NOW_MS,
    )

    ok = verify_pre_broadcast_simulation_gate(**base_kwargs)
    assert ok["allow_broadcast"] is True
    assert ok["surplus_above_threshold_wei"] == 1
    assert ok["revert_gas_saved_wei"] == 0

    # Exact equality (net == gas + tip + margin) MUST fail closed
    eq = verify_pre_broadcast_simulation_gate(**(base_kwargs | {"gross_profit_wei": 3_000_000_000}))
    assert eq["allow_broadcast"] is False
    assert "NET_PROFIT_BELOW_GAS_TIP_AND_MARGIN" in eq["reasons"]
    assert eq["revert_gas_saved_wei"] == 2_000_000_000

    # Simulated revert MUST fail closed
    rev = verify_pre_broadcast_simulation_gate(**(base_kwargs | {"sim_reverted": True, "sim_revert_reason": "STF"}))
    assert rev["allow_broadcast"] is False
    assert "REVM_SIMULATION_REVERTED" in rev["reasons"]

    # Hook / fee-on-transfer breaching min_out MUST fail closed
    hook = verify_pre_broadcast_simulation_gate(
        **(base_kwargs | {"fee_on_transfer_or_hook_bps": Decimal("100"), "max_allowed_hook_slippage_bps": Decimal("150")})
    )
    # 999,000 * (1 - 1%) = 989,010 < 995,000 min_out
    assert hook["allow_broadcast"] is False
    assert "HOOK_OR_SLIPPAGE_BREACHED_MIN_OUT" in hook["reasons"]

    # HyperEVM 2.7M cap overrides higher caller gas_safety_ceiling
    hevm_cap = verify_pre_broadcast_simulation_gate(
        **(base_kwargs | {"chain": "hyperevm", "simulated_gas_used": 2_800_000, "gas_safety_ceiling": 5_000_000, "gross_profit_wei": 50_000_000_000})
    )
    assert hevm_cap["allow_broadcast"] is False
    assert hevm_cap["effective_gas_ceiling"] == HYPEREVM_SMALL_BLOCK_GAS_CAP
    assert "HYPEREVM_SMALL_BLOCK_2_7M_GAS_CAP_EXCEEDED" in hevm_cap["reasons"]

    # Stale block and stale timestamp blocked
    stale_blk = verify_pre_broadcast_simulation_gate(**(base_kwargs | {"sim_state_block": 21_999_999}))
    assert stale_blk["allow_broadcast"] is False
    assert "STALE_SIMULATION_BLOCK" in stale_blk["reasons"]

    stale_ts = verify_pre_broadcast_simulation_gate(**(base_kwargs | {"sim_ts_ms": SAMPLE_NOW_MS - 5_000}))
    assert stale_ts["allow_broadcast"] is False
    assert "STALE_SIMULATION_TIMESTAMP" in stale_ts["reasons"]


# ---------------------------------------------------------------------------
# 3. Sui Multi-Gas-Coin Splitting Pool (N=16) & Equivocation Guard
# ---------------------------------------------------------------------------


def test_sui_gas_coin_pool_parallel_disjoint_leases_and_equivocation_guard():
    pool = SuiGasCoinPool(
        coin_count=SUI_DEFAULT_POOL_SIZE,
        balance_per_coin_mist=500_000_000,
        min_coin_balance_mist=100_000_000,
    )
    leased_coins: set[str] = set()
    for i in range(SUI_DEFAULT_POOL_SIZE):
        r = reserve_sui_ptb_objects(
            pool,
            f"ptb_{i:02d}",
            required_gas_budget_mist=50_000_000,
            owned_objects=((f"owned_obj_{i:02d}", 1),),
            shared_objects=(("shared_oracle_ro", 10, False),),
            now_ms=SAMPLE_NOW_MS,
            checkpoint_ts_ms=SAMPLE_NOW_MS - 100,
        )
        assert r["reserved"] is True
        leased_coins.add(r["leased_gas_coin_id"])

    assert len(leased_coins) == SUI_DEFAULT_POOL_SIZE
    assert pool.available_coin_count() == 0

    # 17th concurrent PTB fails closed cleanly
    exhausted = reserve_sui_ptb_objects(
        pool,
        "ptb_overflow",
        required_gas_budget_mist=50_000_000,
        now_ms=SAMPLE_NOW_MS,
    )
    assert exhausted["reserved"] is False
    assert "SUI_GAS_COIN_POOL_EXHAUSTED_OR_UNDERFUNDED" in exhausted["reasons"]

    # Release ptb_00 and verify version bump + exact integer MIST deduction
    rel = pool.release_ptb("ptb_00", gas_spent_mist=42_500_000, settled=True)
    assert rel["released"] is True
    assert rel["new_coin_balance_mist"] == 457_500_000
    assert rel["new_coin_version"] == 2

    # Equivocation conflict on active owned_obj_01 MUST fail closed with zero state mutation
    avail_before = pool.available_coin_count()
    leases_before = pool.active_lease_count()
    eq = reserve_sui_ptb_objects(
        pool,
        "ptb_equivocation",
        required_gas_budget_mist=50_000_000,
        owned_objects=(("owned_obj_01", 1),),
        now_ms=SAMPLE_NOW_MS,
    )
    assert eq["reserved"] is False
    assert eq["equivocation_conflict"] is True
    assert "SUI_OWNED_OBJECT_EQUIVOCATION_CONFLICT" in eq["reasons"]
    assert pool.available_coin_count() == avail_before
    assert pool.active_lease_count() == leases_before

    # Stale version reuse on settled owned_obj_00 (now committed at version 2) MUST fail closed
    stale_ver = reserve_sui_ptb_objects(
        pool,
        "ptb_stale_ver",
        required_gas_budget_mist=50_000_000,
        owned_objects=(("owned_obj_00", 1),),
        now_ms=SAMPLE_NOW_MS,
    )
    assert stale_ver["reserved"] is False
    assert stale_ver["equivocation_conflict"] is True
    assert "SUI_OWNED_OBJECT_STALE_VERSION" in stale_ver["reasons"]

    # Fresh version 2 on owned_obj_00 succeeds
    fresh_ver = reserve_sui_ptb_objects(
        pool,
        "ptb_fresh_ver",
        required_gas_budget_mist=50_000_000,
        owned_objects=(("owned_obj_00", 2),),
        now_ms=SAMPLE_NOW_MS,
    )
    assert fresh_ver["reserved"] is True

    status = pool.pool_status()
    assert status["pooled_max_ptbs_per_sec"] == "40"
    assert status["single_coin_max_ptbs_per_sec"] == "2.5"
    assert status["concurrency_multiplier"] == 16
    assert status["equivocation_blocks_prevented"] == 2


def test_sui_shared_mutable_contention_and_coin_depletion_refill():
    pool = SuiGasCoinPool(
        coin_count=2,
        balance_per_coin_mist=120_000_000,
        min_coin_balance_mist=100_000_000,
    )
    r1 = pool.reserve_ptb(
        "ptb_mut_1",
        required_gas_budget_mist=50_000_000,
        shared_objects=(("cetus_sui_usdc_pool", 55, True),),
        now_ms=SAMPLE_NOW_MS,
    )
    assert r1["reserved"] is True

    # Second concurrent mutable access to same shared pool fails closed
    r2 = pool.reserve_ptb(
        "ptb_mut_2",
        required_gas_budget_mist=50_000_000,
        shared_objects=(("cetus_sui_usdc_pool", 55, True),),
        now_ms=SAMPLE_NOW_MS,
    )
    assert r2["reserved"] is False
    assert r2["shared_contention"] is True
    assert "SUI_SHARED_OBJECT_MUTABLE_CONTENTION" in r2["reasons"]

    # Spend 30M MIST -> coin drops to 90M (< 100M min floor) -> quarantined until refill
    cid = r1["leased_gas_coin_id"]
    pool.release_ptb("ptb_mut_1", gas_spent_mist=30_000_000, settled=True)
    assert pool.available_coin_count() == 1
    pool.refill_coin(cid, 50_000_000)
    assert pool.available_coin_count() == 2

    # Stale checkpoint rejected
    stale = pool.reserve_ptb(
        "ptb_stale_cp",
        required_gas_budget_mist=50_000_000,
        now_ms=SAMPLE_NOW_MS,
        checkpoint_ts_ms=SAMPLE_NOW_MS - 5_000,
        max_checkpoint_age_ms=2_000,
    )
    assert stale["reserved"] is False
    assert "SUI_STALE_CHECKPOINT_STATE" in stale["reasons"]


# ---------------------------------------------------------------------------
# 4A. Hyperliquid Nonce-Pool Parallel Batch Manager
# ---------------------------------------------------------------------------


def test_hyperliquid_nonce_pool_monotonic_priority_immunity_and_batch_preemption():
    pool = HyperliquidNoncePool(
        total_slots=6,
        reserved_priority_slots=2,
        max_inflight_per_slot=2,
        cancel_priority_sla_ms=HL_CANCEL_PRIORITY_SLA_MS,
        initial_nonce_ms=SAMPLE_NOW_MS,
    )

    # Saturate all 4 standard slots * 2 inflight = 8 standard nonces with identical now_ms
    seen_nonces_by_slot: dict[str, list[int]] = {}
    for _ in range(8):
        a = pool.allocate_nonce("ALO_QUOTE", now_ms=SAMPLE_NOW_MS, estimated_rtt_ms=12)
        assert a["allocated"] is True
        seen_nonces_by_slot.setdefault(a["slot_id"], []).append(a["nonce"])

    # Every slot's nonces are strictly monotonically increasing even with identical now_ms
    for nonces in seen_nonces_by_slot.values():
        assert nonces == sorted(nonces)
        assert len(nonces) == len(set(nonces))

    # 9th risk-add blocked by standard pool saturation
    blocked_std = pool.allocate_nonce("RISK_ADD", now_ms=SAMPLE_NOW_MS, estimated_rtt_ms=12)
    assert blocked_std["allocated"] is False
    assert "STANDARD_NONCE_POOL_EXHAUSTED" in blocked_std["reasons"]

    # Saturate priority slots (2 * 2 = 4) AND still dispatch HALT/FLATTEN/REDUCE_ONLY/CANCEL via emergency overflow!
    for idx in range(6):
        act = ("CANCEL", "REDUCE_ONLY", "CANCEL", "REDUCE_ONLY", "HALT", "FLATTEN")[idx]
        p = pool.allocate_nonce(act, now_ms=SAMPLE_NOW_MS, estimated_rtt_ms=250, reduce_only=(act == "REDUCE_ONLY"))
        assert p["allocated"] is True
        assert p["lane"] == "PRIORITY_RESERVED"
        assert p["priority_bypass"] is True

    assert pool.status()["emergency_overflow_allocations"] == 2
    assert pool.status()["risk_add_halted"] is True

    # Batch preemption: HALT/FLATTEN/CANCEL/REDUCE_ONLY run ahead of RISK_ADD/ALO_QUOTE
    pool2 = HyperliquidNoncePool(total_slots=6, reserved_priority_slots=2, max_inflight_per_slot=2)
    batch = pool2.allocate_batch(
        [
            {"action_type": "RISK_ADD", "coin": "BTC-PERP"},
            {"action_type": "ALO_QUOTE", "coin": "ETH-PERP"},
            {"action_type": "CANCEL", "coin": "BTC-PERP"},
            {"action_type": "FLATTEN", "coin": "BTC-PERP"},
            {"action_type": "REDUCE_ONLY", "coin": "ETH-PERP"},
            {"action_type": "HALT", "coin": "BTC-PERP"},
        ],
        now_ms=SAMPLE_NOW_MS,
        estimated_rtt_ms=15,
    )
    dispatched_actions = [item["action_type"] for item in batch]
    assert dispatched_actions == ["HALT", "FLATTEN", "CANCEL", "REDUCE_ONLY", "ALO_QUOTE", "RISK_ADD"]
    # Priority items all succeeded; ALO_QUOTE and RISK_ADD blocked because HALT preempted them!
    assert all(item["allocated"] is True for item in batch[:4])
    assert all(item["allocated"] is False for item in batch[4:])

    # 40ms ALO SLA blocks ALO_QUOTE at 41ms while CANCEL still succeeds
    pool3 = HyperliquidNoncePool(total_slots=4, reserved_priority_slots=1, cancel_priority_sla_ms=40)
    alo_slow = pool3.allocate_nonce("ALO_QUOTE", now_ms=SAMPLE_NOW_MS, estimated_rtt_ms=41)
    assert alo_slow["allocated"] is False
    assert "HL_ALO_40MS_CANCEL_SLA_BREACHED" in alo_slow["reasons"]
    cancel_slow = pool3.allocate_nonce("CANCEL", now_ms=SAMPLE_NOW_MS, estimated_rtt_ms=150)
    assert cancel_slow["allocated"] is True


# ---------------------------------------------------------------------------
# 4B. Live L2 Depth-Imbalance (V10) Book Mirror Scorer
# ---------------------------------------------------------------------------


def test_live_l2_depth_imbalance_distance_weighting_vpin_stale_and_causality():
    # Equal raw notional ($300k bid vs $300k ask), but bid is near touch (1 bp) and ask is far (90 bp)
    # -> distance weighting MUST yield a strong positive LONG imbalance while raw_imbalance == 0!
    res = score_live_l2_depth_imbalance(
        symbol="BTC-PERP",
        bids=((Decimal("99990"), Decimal("3")),),  # $299,970 near touch
        asks=(
            (Decimal("100010"), Decimal("0.0003")),  # establishes tight touch mid=100000
            (Decimal("100900"), Decimal("2.9729435084")),  # ~$300k at +90 bps
        ),
        book_ts_ms=SAMPLE_NOW_MS - 50,
        now_ms=SAMPLE_NOW_MS,
        vpin=Decimal("0.25"),
    )
    assert res["accepted"] is True
    assert res["signal_direction"] == "LONG"
    assert Decimal(res["imbalance_score"]) > Decimal("0.50")
    assert abs(Decimal(res["raw_imbalance"])) < Decimal("0.01")

    # Distant spoof wall outside 100 bps band MUST be ignored
    spoof = score_live_l2_depth_imbalance(
        symbol="BTC-PERP",
        bids=((Decimal("99990"), Decimal("1.5")), (Decimal("95000"), Decimal("100"))),  # 95000 is -500 bps away
        asks=((Decimal("100010"), Decimal("1.5")),),
        book_ts_ms=SAMPLE_NOW_MS - 50,
        now_ms=SAMPLE_NOW_MS,
        vpin=Decimal("0.20"),
    )
    assert spoof["accepted"] is True
    assert spoof["levels_used_bid"] == 1
    assert spoof["signal_direction"] == "NEUTRAL"

    # VPIN toxicity guard blocks risk-add while preserving reduce-only
    toxic = score_live_l2_depth_imbalance(
        symbol="BTC-PERP",
        bids=((Decimal("99990"), Decimal("4")),),
        asks=((Decimal("100010"), Decimal("1")),),
        book_ts_ms=SAMPLE_NOW_MS - 50,
        now_ms=SAMPLE_NOW_MS,
        vpin=Decimal("0.70"),
    )
    assert toxic["accepted"] is False
    assert toxic["vpin_blocked"] is True
    assert toxic["signal_direction"] == "FLAT"
    assert toxic["imbalance_score"] == "0"
    assert toxic["risk_add_allowed"] is False
    assert toxic["reduce_only_allowed"] is True

    # Stale book, future book, crossed book, thin book fail closed
    for label, overrides, expected_reason in (
        ("stale", {"book_ts_ms": SAMPLE_NOW_MS - 3_000}, "STALE_L2_BOOK"),
        ("future", {"book_ts_ms": SAMPLE_NOW_MS + 100}, "FUTURE_L2_BOOK_TIMESTAMP"),
        (
            "crossed",
            {"bids": ((Decimal("100020"), Decimal("3")),), "asks": ((Decimal("100010"), Decimal("3")),)},
            "CROSSED_OR_LOCKED_L2_BOOK",
        ),
        (
            "thin",
            {"bids": ((Decimal("99990"), Decimal("0.5")),), "asks": ((Decimal("100010"), Decimal("0.5")),)},
            "DEPTH_BELOW_MIN_FLOOR",
        ),
    ):
        kw = dict(
            symbol="BTC-PERP",
            bids=((Decimal("99990"), Decimal("3")),),
            asks=((Decimal("100010"), Decimal("2")),),
            book_ts_ms=SAMPLE_NOW_MS - 50,
            now_ms=SAMPLE_NOW_MS,
            vpin=Decimal("0.20"),
        )
        kw.update(overrides)
        out = score_live_l2_depth_imbalance(**kw)
        assert out["accepted"] is False, label
        assert out["fail_closed"] is True, label
        assert out["signal_direction"] == "FLAT", label
        assert expected_reason in out["reasons"], (label, out["reasons"])

    # Causal prefix proof
    proof = prove_l2_scorer_causality(SAMPLE_NOW_MS)
    assert proof["causal_prefix_invariant"] is True
    assert re.fullmatch(r"[0-9a-f]{64}", proof["prefix_sha256"])


# ---------------------------------------------------------------------------
# 5. Fail-Closed Non-Finite / Bool / Negative Input Validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_val",
    [
        float("nan"),
        float("inf"),
        float("-inf"),
        Decimal("NaN"),
        Decimal("sNaN"),
        Decimal("Infinity"),
        Decimal("-Infinity"),
        True,
        False,
        -1,
        Decimal("-0.01"),
    ],
)
def test_fail_closed_on_nan_inf_bool_and_negative_inputs(bad_val):
    # Solana router max_tip_share / flash_fee_bps
    with pytest.raises(InfraValidationError):
        route_solana_multipath_landing(
            route_id="sol_bad",
            venues=("raydium_clmm",),
            gross_ev_lamports=100_000,
            max_tip_share=bad_val,
        )

    # EVM fanout max_bid_share
    with pytest.raises(InfraValidationError):
        plan_evm_multibuilder_fanout(
            chain="ethereum",
            expected_net_profit_wei=100_000,
            estimated_gas_units=200_000,
            max_bid_share=bad_val,
        )

    # L2 depth scorer vpin
    with pytest.raises(InfraValidationError):
        score_live_l2_depth_imbalance(
            bids=((Decimal("100"), Decimal("3000")),),
            asks=((Decimal("100.1"), Decimal("3000")),),
            book_ts_ms=SAMPLE_NOW_MS,
            now_ms=SAMPLE_NOW_MS,
            vpin=bad_val,
        )


def test_fail_closed_bool_and_negative_integers_across_primitives():
    # Bool rejected for integer lamports / wei / MIST / nonces / gas
    with pytest.raises(InfraValidationError):
        route_solana_multipath_landing(route_id="r", venues=("raydium_clmm",), gross_ev_lamports=True)
    with pytest.raises(InfraValidationError):
        plan_evm_multibuilder_fanout(chain="base", expected_net_profit_wei=100, estimated_gas_units=True)
    with pytest.raises(InfraValidationError):
        SuiGasCoinPool(coin_count=True)
    with pytest.raises(InfraValidationError):
        SuiGasCoinPool(coin_count=4, balance_per_coin_mist=-10)
    with pytest.raises(InfraValidationError):
        HyperliquidNoncePool(total_slots=True)
    with pytest.raises(InfraValidationError):
        pack_solana_alt_transaction(
            [SolanaInstructionSpec("prog_a", (("fee_payer_signer", True, True),), data_bytes=-5)]
        )
    with pytest.raises(InfraValidationError):
        pack_solana_alt_transaction(
            [SolanaInstructionSpec("prog_a", (("fee_payer_signer", True, True),), data_bytes=10)],
            max_tx_bytes=2000,  # cannot weaken 1,232-byte protocol ceiling
        )
    with pytest.raises(InfraValidationError):
        pack_solana_alt_transaction(
            [SolanaInstructionSpec("prog_a", (("fee_payer_signer", True, True),), data_bytes=10)],
            max_account_locks=65,  # cannot weaken 64-account lock ceiling
        )


# ---------------------------------------------------------------------------
# 6. Unified Snapshot, Determinism, Viewer Safety & SHA-256 Tamper Detection
# ---------------------------------------------------------------------------


def test_unified_snapshot_determinism_tamper_detection_and_viewer_safety():
    snap1 = build_nextgen_zero_cap_infra_snapshot(now_ms=SAMPLE_NOW_MS)
    snap2 = build_nextgen_zero_cap_infra_snapshot(now_ms=SAMPLE_NOW_MS)

    assert snap1["schema"] == SCHEMA
    assert snap1["paper_shadow_only"] is True
    assert snap1["live_order_capable"] is False
    assert snap1["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert snap1["viewer_safe"] is True
    assert snap1["all_primitives_verified"] is True
    assert snap1["snapshot_sha256"] == snap2["snapshot_sha256"]
    assert verify_nextgen_infra_snapshot(snap1) is True
    assert_viewer_safe(snap1)

    # Verify Rust kernel status probe is populated
    rust_info = snap1["rust_kernel_status"]
    assert isinstance(rust_info["bridge_available"], bool)
    assert isinstance(rust_info["active_rust_kernels"], int)
    assert isinstance(rust_info["total_kernels"], int)

    # Verify serialized JSON contains no OS paths, raw 0x addresses, or secrets
    raw_json = json.dumps(snap1, sort_keys=True)
    assert "C:\\" not in raw_json
    assert "/Users/" not in raw_json
    assert "/home/" not in raw_json
    assert re.search(r"0x[0-9a-fA-F]{40,64}", raw_json) is None

    # SHA-256 tamper detection catches even a 1-byte mutation
    tampered = copy.deepcopy(snap1)
    tampered["primitives"]["solana_alt_and_multipath"]["alt_packing_benchmark"]["bytes_saved"] += 1
    assert verify_nextgen_infra_snapshot(tampered) is False

    tampered_posture = copy.deepcopy(snap1)
    tampered_posture["live_order_capable"] = True
    assert verify_nextgen_infra_snapshot(tampered_posture) is False

    # assert_viewer_safe actively catches injected leaks
    for bad_payload in (
        {"path": "C:\\Users\\owner\\secret.txt"},
        {"path": "/home/ubuntu/keys"},
        {"addr": "0x" + "ab" * 20},
        {"key": "0x" + "cd" * 32},
        {"sol": "So11111111111111111111111111111111111111112"},
        {"auth": "Bearer supersecrettoken123456"},
    ):
        with pytest.raises(ViewerSafetyViolationError):
            assert_viewer_safe(bad_payload)


def test_additional_lifecycle_and_edge_cases():
    # Default wall-clock snapshot (now_ms=None) succeeds and verifies cleanly
    live_clock_snap = build_nextgen_zero_cap_infra_snapshot()
    assert live_clock_snap["all_primitives_verified"] is True
    assert verify_nextgen_infra_snapshot(live_clock_snap) is True
    assert live_clock_snap["rust_kernel_status"]["jito_ev_kernel_parity_verified"] is True

    # Sui pre-sign abort (settled=False) preserves coin balance and version
    pool = SuiGasCoinPool(coin_count=2, balance_per_coin_mist=300_000_000, min_coin_balance_mist=100_000_000)
    r = pool.reserve_ptb("ptb_abort", required_gas_budget_mist=40_000_000, owned_objects=(("obj_x", 5),), now_ms=SAMPLE_NOW_MS)
    assert r["reserved"] is True
    rel = pool.release_ptb("ptb_abort", gas_spent_mist=10_000_000, settled=False)
    assert rel["gas_spent_mist"] == 0
    assert rel["new_coin_balance_mist"] == 300_000_000
    assert rel["new_coin_version"] == 1
    # Version 5 of obj_x is still valid because ptb_abort did not settle
    r_retry = pool.reserve_ptb("ptb_retry", required_gas_budget_mist=40_000_000, owned_objects=(("obj_x", 5),), now_ms=SAMPLE_NOW_MS)
    assert r_retry["reserved"] is True

    # Hyperliquid ack_nonce frees capacity and preserves monotonicity across backward clocks
    hl = HyperliquidNoncePool(total_slots=3, reserved_priority_slots=1, max_inflight_per_slot=1, initial_nonce_ms=SAMPLE_NOW_MS)
    a1 = hl.allocate_nonce("ALO_QUOTE", now_ms=SAMPLE_NOW_MS, estimated_rtt_ms=10)
    a2 = hl.allocate_nonce("ALO_QUOTE", now_ms=SAMPLE_NOW_MS, estimated_rtt_ms=10)
    assert a1["allocated"] is True and a2["allocated"] is True
    assert hl.ack_nonce(a1["slot_id"], a1["nonce"]) is True
    a3 = hl.allocate_nonce("ALO_QUOTE", now_ms=SAMPLE_NOW_MS - 500, estimated_rtt_ms=10)
    assert a3["allocated"] is True
    assert a3["slot_id"] == a1["slot_id"]
    assert a3["nonce"] > a1["nonce"]

    # HALT latches risk-add; resume_risk_add re-enables standard quotes
    h = hl.allocate_nonce("HALT", now_ms=SAMPLE_NOW_MS, estimated_rtt_ms=10)
    assert h["allocated"] is True
    assert hl.allocate_nonce("RISK_ADD", now_ms=SAMPLE_NOW_MS, estimated_rtt_ms=10)["allocated"] is False
    hl.resume_risk_add()
    hl.ack_nonce(a2["slot_id"], a2["nonce"])
    assert hl.allocate_nonce("RISK_ADD", now_ms=SAMPLE_NOW_MS, estimated_rtt_ms=10)["allocated"] is True

    # Live L2 SHORT signal & wide spread fail-closed guard
    short_sig = score_live_l2_depth_imbalance(
        symbol="ETH-PERP",
        bids=((Decimal("3000.0"), Decimal("40")),),
        asks=((Decimal("3000.5"), Decimal("120")),),
        book_ts_ms=SAMPLE_NOW_MS - 100,
        now_ms=SAMPLE_NOW_MS,
        vpin=Decimal("0.20"),
    )
    assert short_sig["accepted"] is True
    assert short_sig["signal_direction"] == "SHORT"
    assert Decimal(short_sig["imbalance_score"]) < Decimal("-0.05")

    wide_spread = score_live_l2_depth_imbalance(
        symbol="ETH-PERP",
        bids=((Decimal("2950.0"), Decimal("100")),),
        asks=((Decimal("3050.0"), Decimal("100")),),  # > 333 bps spread
        book_ts_ms=SAMPLE_NOW_MS - 100,
        now_ms=SAMPLE_NOW_MS,
        max_spread_bps=Decimal("50"),
    )
    assert wide_spread["accepted"] is False
    assert "SPREAD_EXCEEDS_MAX_BPS" in wide_spread["reasons"]

