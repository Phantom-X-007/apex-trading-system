"""Unit, game-theory, and zero-trust safety tests for ``apex.flashloan_competitor_radar`` (Pure Lane A)."""

from __future__ import annotations

import json
import re
from decimal import Decimal, localcontext
from pathlib import Path

import pytest

import apex.flashloan_competitor_radar as radar
from apex.flashloan_competitor_radar import (
    BOT_EVM_HIDDEN_EDGES,
    BOT_KEEPERS_EVM,
    BOT_MEV_V3,
    BOT_SOL_JITO,
    BOT_SUI_MEV,
    BOT_UNIV4_FLUID,
    CLEAN_TRIGGER_CLASSES,
    DEMO_NOW_MS,
    FlashloanRadarInputError,
    PREDATORY_SANDWICH_EXCLUDED_REASON,
    SCHEMA,
    TRIGGER_COMPOUND_ABSORB_BUY,
    TRIGGER_CROSS_DEX_MULTIHOP,
    TRIGGER_DEPEG_PSM_CURVE,
    TRIGGER_FLUID_TICK_LIQ,
    TRIGGER_FRONT_BACK_SANDWICH,
    TRIGGER_GENERALIZED_CALLDATA_COPY,
    TRIGGER_MEMPOOL_FRONTRUN,
    TRIGGER_MORPHO_PRELIQ,
    TRIGGER_ORACLE_PUSH_LIQ,
    TRIGGER_SKY_DUTCH_SNIPE,
    TRIGGER_SOL_KLEND_LST_ARB,
    TRIGGER_SUI_HOT_POTATO_ARB,
    TRIGGER_WHALE_SWAP_BACKRUN,
    ThreePlaneIsolationError,
    analyze_confirmed_flashloan_tx,
    build_competitor_radar_report,
    build_demo_flashloan_dataset,
    calibrate_competitive_bid_profile,
    compute_calibrated_bid_usd,
    export_competitor_radar_json,
    main,
    mask_address,
    recommend_target_bot,
    render_competitor_radar_markdown,
    report_to_canonical_dict,
    verify_competitor_radar_json,
)

D = Decimal


def test_module_posture_and_safety_flags() -> None:
    assert radar.SCHEMA == "apex.flashloan_radar.v1"
    assert radar.PAPER_SHADOW_ONLY is True
    assert radar.LIVE_ORDER_CAPABLE is False
    assert radar.READ_ONLY is True
    assert radar.read_only is True
    assert radar.live_order_capable is False
    assert radar.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert radar.THREE_PLANE_ISOLATED is True
    assert len(CLEAN_TRIGGER_CLASSES) == 10


def test_exact_decimal_profit_and_bid_share_across_four_chains() -> None:
    # 1. HyperEVM $18k flashloan receipt with Morpho 0-bps + ERC-20 Transfers (incl. internal sweep)
    hyperevm_rec = {
        "tx_id": "0x" + "a1" * 32,
        "chain": "hyperevm",
        "block_number": 9_000_100,
        "trigger_block_number": 9_000_100,
        "tx_index": 3,
        "trigger_tx_index": 1,
        "timestamp_ms": DEMO_NOW_MS - 60_000,
        "searcher_wallet": "0x1234567890abcdef1234567890abcdef1234abcd",
        "executor_contract": "0xabcdef0000000000000000000000000000009999",
        "native_token_price_usd": "40",
        "gas_used": 500_000,
        "base_fee_per_gas_wei": "2000000000",         # 2 gwei * 500k = 0.001 HYPE = $0.04 base gas
        "effective_gas_price_wei": "227002000000000",  # priority 227,000 gwei * 500k = 113.5 HYPE = $4,540 tip
        "token_prices_usd": {"USDC": "1"},
        "trigger_class": TRIGGER_ORACLE_PUSH_LIQ,
        "venues_touched": ["MorphoBlue", "HyperSwapV3"],
        "pools_touched": ["0x2222222222222222222222222222222222222202"],
        "vaults_touched": ["0x3333333333333333333333333333333333333303"],
        "logs": [
            {"event": "MorphoFlashLoan", "provider": "morpho", "token": "USDC", "amount": "500000", "fee_amount": "0"},
            # Borrow 500,000 USDC into executor
            {
                "event": "Transfer",
                "token": "USDC",
                "from": "0x3333333333333333333333333333333333333303",
                "to": "0xabcdef0000000000000000000000000000009999",
                "amount": "500000",
            },
            # Swap proceeds +522,540.04 USDC from pool into executor
            {
                "event": "Transfer",
                "token": "USDC",
                "from": "0x2222222222222222222222222222222222222202",
                "to": "0xabcdef0000000000000000000000000000009999",
                "amount": "522540.04",
            },
            # Swap input -500,000 USDC to pool
            {
                "event": "Transfer",
                "token": "USDC",
                "from": "0xabcdef0000000000000000000000000000009999",
                "to": "0x2222222222222222222222222222222222222202",
                "amount": "500000",
            },
            # Repay 500,000 USDC to Morpho
            {
                "event": "Transfer",
                "token": "USDC",
                "from": "0xabcdef0000000000000000000000000000009999",
                "to": "0x3333333333333333333333333333333333333303",
                "amount": "500000",
            },
            # Internal sweep from executor_contract to searcher_wallet (must net to 0, never double-count)
            {
                "event": "Transfer",
                "token": "USDC",
                "from": "0xabcdef0000000000000000000000000000009999",
                "to": "0x1234567890abcdef1234567890abcdef1234abcd",
                "amount": "22540.04",
            },
        ],
    }
    tx_hl = analyze_confirmed_flashloan_tx(hyperevm_rec)
    assert isinstance(tx_hl.net_profit_usd, Decimal)
    assert isinstance(tx_hl.observed_bid_share_bps, Decimal)
    assert tx_hl.searcher_wallet == "0x1234...abcd"
    assert tx_hl.gross_profit_usd == D("22540.04")
    assert tx_hl.flash_fee_usd == D("0")
    assert tx_hl.base_gas_usd == D("0.04")
    assert tx_hl.pre_tip_surplus_usd == D("22540.00")
    assert tx_hl.builder_tip_usd == D("4540")
    assert tx_hl.net_profit_usd == D("18000.00")
    with localcontext(radar._CTX):
        expected_hl_bps = (D("4540") / D("22540")) * D("10000")
    assert tx_hl.observed_bid_share_bps == expected_hl_bps
    assert tx_hl.inclusion_lag_blocks == 0
    assert tx_hl.is_clean_legal is True

    # 2. Ethereum $18k Aave V3 FlashLoan (5 bps fee on $1M = $500) + gasUsed*effectiveGasPrice + coinbase tip
    eth_rec = {
        "tx_id": "0x" + "b2" * 32,
        "chain": "ethereum",
        "block_number": 21_500_000,
        "trigger_block_number": 21_500_000,
        "tx_index": 5,
        "trigger_tx_index": 2,
        "timestamp_ms": DEMO_NOW_MS - 120_000,
        "searcher_wallet": "0xfedcba9876543210fedcba9876543210fedc9876",
        "native_token_price_usd": "3000",
        "gas_used": 400_000,
        "effective_gas_price_wei": "25000000000",      # 400k * 25 gwei = 0.01 ETH = $30 base gas
        "coinbase_tip_wei": "4000000000000000000",     # 4 ETH = $12,000 builder tip
        "token_prices_usd": {"USDC": "1"},
        "trigger_class": TRIGGER_CROSS_DEX_MULTIHOP,
        "venues_touched": ["AaveV3", "UniV4", "Curve"],
        "pools_touched": ["0x4444444444444444444444444444444444444404"],
        "logs": [
            {"event": "AaveV3FlashLoan", "provider": "aave_v3", "token": "USDC", "amount": "1000000", "fee_bps": "5"},
        ],
        "net_balance_delta_usd": "30030",  # net after $500 flash fee => gross = $30,530
    }
    tx_eth = analyze_confirmed_flashloan_tx(eth_rec)
    assert tx_eth.searcher_wallet == "0xfedc...9876"
    assert tx_eth.flash_fee_usd == D("500")
    assert tx_eth.gross_profit_usd == D("30530")
    assert tx_eth.base_gas_usd == D("30")
    assert tx_eth.pre_tip_surplus_usd == D("30000")
    assert tx_eth.builder_tip_usd == D("12000")
    assert tx_eth.net_profit_usd == D("18000")
    assert tx_eth.observed_bid_share_bps == D("4000")  # 40.00%

    # 3. Solana $18k Kamino Lend flashloan + Jito tip lamports
    sol_rec = {
        "tx_id": "5xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin",
        "chain": "solana",
        "slot": 315_000_010,
        "trigger_block_number": 315_000_010,
        "tx_index": 2,
        "trigger_tx_index": 1,
        "timestamp_ms": DEMO_NOW_MS - 180_000,
        "searcher_wallet": "JitoSrchr7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZ",
        "flashloan_instruction": "kamino_klend",
        "net_balance_delta_usd": "36000.05",
        "flash_fee_usd": "25",
        "native_token_price_usd": "200",
        "base_fee_lamports": 250_000,           # 0.00025 SOL * $200 = $0.05
        "jito_tip_lamports": 90_000_000_000,    # 90 SOL * $200 = $18,000 tip (50%)
        "trigger_class": TRIGGER_SOL_KLEND_LST_ARB,
        "venues_touched": ["KaminoLend", "OrcaWhirlpool"],
        "pools_touched": ["WhirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc"],
    }
    tx_sol = analyze_confirmed_flashloan_tx(sol_rec)
    assert tx_sol.searcher_wallet == "Jito...83TZ"
    assert tx_sol.gross_profit_usd == D("36025.05")
    assert tx_sol.flash_fee_usd == D("25")
    assert tx_sol.base_gas_usd == D("0.05")
    assert tx_sol.pre_tip_surplus_usd == D("36000")
    assert tx_sol.builder_tip_usd == D("18000")
    assert tx_sol.net_profit_usd == D("18000")
    assert tx_sol.observed_bid_share_bps == D("5000")

    # 4. Sui $18k PTB Hot-Potato Flashloan + MIST gas + Shio tip
    sui_rec = {
        "tx_id": "0x" + "d4" * 32,
        "chain": "sui",
        "checkpoint": 99_000_105,
        "trigger_block_number": 99_000_104,
        "tx_index": 1,
        "timestamp_ms": DEMO_NOW_MS - 240_000,
        "searcher_wallet": "0x" + "55aa" * 16,
        "flashloan_package": "deepbook_v3",
        "net_balance_delta_usd": "20004",
        "flash_fee_usd": "0",
        "native_token_price_usd": "4",
        "gas_used_mist": 1_000_000_000,         # 1 SUI * $4 = $4 base gas
        "sui_tip_mist": 500_000_000_000,        # 500 SUI * $4 = $2,000 tip (10%)
        "trigger_class": TRIGGER_SUI_HOT_POTATO_ARB,
        "venues_touched": ["DeepBookV3", "CetusCLMM"],
        "pools_touched": ["0x1eabed720000000000000000000000000000ce75::pool::SUI_USDC"],
    }
    tx_sui = analyze_confirmed_flashloan_tx(sui_rec)
    assert tx_sui.searcher_wallet == "0x55aa...55aa"
    assert tx_sui.gross_profit_usd == D("20004")
    assert tx_sui.base_gas_usd == D("4")
    assert tx_sui.pre_tip_surplus_usd == D("20000")
    assert tx_sui.builder_tip_usd == D("2000")
    assert tx_sui.net_profit_usd == D("18000")
    assert tx_sui.observed_bid_share_bps == D("1000")
    assert tx_sui.inclusion_lag_blocks == 1


def test_predatory_sandwich_and_frontrun_strictly_excluded_everywhere() -> None:
    sandwich_pool = "0xdead00000000000000000000000000000000beef"
    sandwich_vault = "0xdead00000000000000000000000000000000cafe"
    clean_pool = "0x7777000000000000000000000000000000001111"

    records = [
        # Explicit FRONT_BACK_SANDWICH ($50k)
        {
            "tx_id": "0x" + "11" * 32,
            "chain": "ethereum",
            "block_number": 21_600_000,
            "tx_index": 6,
            "timestamp_ms": DEMO_NOW_MS - 10_000,
            "searcher_wallet": "0xbad1000000000000000000000000000000000001",
            "flash_providers": ["balancer_vault"],
            "gross_profit_usd": "75050",
            "flash_fee_usd": "0",
            "base_gas_usd": "50",
            "builder_tip_usd": "25000",
            "trigger_class": TRIGGER_FRONT_BACK_SANDWICH,
            "venues_touched": ["UniV3"],
            "pools_touched": [sandwich_pool],
            "vaults_touched": [sandwich_vault],
        },
        # Implicit bracket sandwich (frontrun_tx_index < victim_tx_index < tx_index) claiming CROSS_DEX_MULTIHOP
        {
            "tx_id": "0x" + "12" * 32,
            "chain": "ethereum",
            "block_number": 21_600_001,
            "tx_index": 8,
            "frontrun_tx_index": 6,
            "victim_tx_index": 7,
            "timestamp_ms": DEMO_NOW_MS - 20_000,
            "searcher_wallet": "0xbad2000000000000000000000000000000000002",
            "flash_providers": ["aave_v3"],
            "gross_profit_usd": "40100",
            "flash_fee_usd": "50",
            "base_gas_usd": "50",
            "builder_tip_usd": "10000",
            "trigger_class": TRIGGER_CROSS_DEX_MULTIHOP,
            "venues_touched": ["UniV3"],
            "pools_touched": [sandwich_pool],
        },
        # Same-block frontrun disguised as WHALE_SWAP_BACKRUN (tx_index < trigger_tx_index)
        {
            "tx_id": "0x" + "13" * 32,
            "chain": "ethereum",
            "block_number": 21_600_002,
            "trigger_block_number": 21_600_002,
            "tx_index": 1,
            "trigger_tx_index": 2,
            "timestamp_ms": DEMO_NOW_MS - 30_000,
            "searcher_wallet": "0xbad3000000000000000000000000000000000003",
            "flash_providers": ["morpho"],
            "gross_profit_usd": "20050",
            "flash_fee_usd": "0",
            "base_gas_usd": "50",
            "builder_tip_usd": "5000",
            "trigger_class": TRIGGER_WHALE_SWAP_BACKRUN,
            "venues_touched": ["UniV3"],
            "pools_touched": [sandwich_pool],
        },
        # Generalized calldata copy
        {
            "tx_id": "0x" + "14" * 32,
            "chain": "ethereum",
            "block_number": 21_600_003,
            "tx_index": 4,
            "timestamp_ms": DEMO_NOW_MS - 40_000,
            "searcher_wallet": "0xbad4000000000000000000000000000000000004",
            "is_generalized_calldata_copy": True,
            "flash_providers": ["morpho"],
            "gross_profit_usd": "15050",
            "flash_fee_usd": "0",
            "base_gas_usd": "50",
            "builder_tip_usd": "5000",
            "venues_touched": ["UniV3"],
            "pools_touched": [sandwich_pool],
        },
        # Clean $18k legal backrun (tx_index > trigger_tx_index)
        {
            "tx_id": "0x" + "15" * 32,
            "chain": "ethereum",
            "block_number": 21_600_005,
            "trigger_block_number": 21_600_004,
            "tx_index": 1,
            "timestamp_ms": DEMO_NOW_MS - 50_000,
            "searcher_wallet": "0x5afe000000000000000000000000000000000001",
            "flash_providers": ["balancer_vault"],
            "gross_profit_usd": "20050",
            "flash_fee_usd": "0",
            "base_gas_usd": "50",
            "builder_tip_usd": "2000",
            "trigger_class": TRIGGER_WHALE_SWAP_BACKRUN,
            "venues_touched": ["UniV4"],
            "pools_touched": [clean_pool],
        },
    ]

    tx0 = analyze_confirmed_flashloan_tx(records[0])
    tx1 = analyze_confirmed_flashloan_tx(records[1])
    tx2 = analyze_confirmed_flashloan_tx(records[2])
    tx3 = analyze_confirmed_flashloan_tx(records[3])
    assert tx0.trigger_class == TRIGGER_FRONT_BACK_SANDWICH
    assert tx0.is_clean_legal is False
    assert tx0.excluded_reason == PREDATORY_SANDWICH_EXCLUDED_REASON
    assert tx1.trigger_class == TRIGGER_FRONT_BACK_SANDWICH
    assert tx1.excluded_reason == PREDATORY_SANDWICH_EXCLUDED_REASON
    assert tx2.trigger_class == TRIGGER_MEMPOOL_FRONTRUN
    assert tx2.is_clean_legal is False
    assert tx3.trigger_class == TRIGGER_GENERALIZED_CALLDATA_COPY
    assert tx3.is_clean_legal is False

    report = build_competitor_radar_report(records, now_ms=DEMO_NOW_MS, min_opportunity_usd="100")
    assert report.clean_tx_count == 1
    assert report.excluded_predatory_count == 4
    assert report.excluded_sandwich_count == 2
    assert [s.searcher_wallet for s in report.top_searchers] == ["0x5afe...0001"]
    assert [g.identifier for g in report.coverage_gaps] == [clean_pool]
    assert sandwich_pool not in {g.identifier for g in report.coverage_gaps}
    assert sandwich_vault not in {g.identifier for g in report.coverage_gaps}
    assert all(b.trigger_class != TRIGGER_FRONT_BACK_SANDWICH for b in report.bid_calibrations)
    assert all(r.trigger_class != TRIGGER_FRONT_BACK_SANDWICH for r in report.slow_rival_opportunities)


def test_coverage_gaps_surface_unmonitored_18k_pools_ranked_by_missed_usd() -> None:
    monitored_pool = "0x1000000000000000000000000000000000000001"
    fluid_pool = "0x2000000000000000000000000000000000000002"
    morpho_vault = "0x3000000000000000000000000000000000000003"
    whirlpool = "WhirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc"
    univ4_pool = "0x4000000000000000000000000000000000000004"

    txs = [
        # $24,000 net missed on Fluid pool
        {
            "tx_id": "0x" + "21" * 32,
            "chain": "ethereum",
            "block_number": 100,
            "timestamp_ms": DEMO_NOW_MS - 1_000,
            "searcher_wallet": "0xaaaa000000000000000000000000000000000001",
            "flash_providers": ["fluid"],
            "gross_profit_usd": "30050",
            "flash_fee_usd": "0",
            "base_gas_usd": "50",
            "builder_tip_usd": "6000",
            "trigger_class": TRIGGER_FLUID_TICK_LIQ,
            "venues_touched": ["FluidDex"],
            "pools_touched": [monitored_pool.upper().replace("0X", "0x"), fluid_pool],
        },
        # $21,000 net missed on HyperEVM Morpho vault
        {
            "tx_id": "0x" + "22" * 32,
            "chain": "hyperevm",
            "block_number": 200,
            "timestamp_ms": DEMO_NOW_MS - 2_000,
            "searcher_wallet": "0xbbbb000000000000000000000000000000000002",
            "flash_providers": ["morpho"],
            "gross_profit_usd": "25010",
            "flash_fee_usd": "0",
            "base_gas_usd": "10",
            "builder_tip_usd": "4000",
            "trigger_class": TRIGGER_ORACLE_PUSH_LIQ,
            "venues_touched": ["MorphoBlue"],
            "vaults_touched": [morpho_vault],
        },
        # $18,500 net missed on Solana Orca Whirlpool
        {
            "tx_id": "5xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin",
            "chain": "solana",
            "block_number": 300,
            "timestamp_ms": DEMO_NOW_MS - 3_000,
            "searcher_wallet": "JitoSrchr7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZ",
            "flash_providers": ["kamino_klend"],
            "gross_profit_usd": "24520",
            "flash_fee_usd": "19",
            "base_gas_usd": "1",
            "builder_tip_usd": "6000",
            "trigger_class": TRIGGER_SOL_KLEND_LST_ARB,
            "venues_touched": ["OrcaWhirlpool"],
            "pools_touched": [whirlpool],
        },
        # $18,000 net missed on UniV4 pool
        {
            "tx_id": "0x" + "24" * 32,
            "chain": "base",
            "block_number": 400,
            "timestamp_ms": DEMO_NOW_MS - 4_000,
            "searcher_wallet": "0xcccc000000000000000000000000000000000003",
            "flash_providers": ["univ4_unlock"],
            "gross_profit_usd": "22005",
            "flash_fee_usd": "0",
            "base_gas_usd": "5",
            "builder_tip_usd": "4000",
            "trigger_class": TRIGGER_WHALE_SWAP_BACKRUN,
            "venues_touched": ["UniV4"],
            "pools_touched": [univ4_pool],
        },
    ]

    report = build_competitor_radar_report(
        txs,
        now_ms=DEMO_NOW_MS,
        our_known_pools=[monitored_pool.upper()],
        min_opportunity_usd="15000",
    )

    assert [g.identifier for g in report.coverage_gaps] == [
        fluid_pool,
        morpho_vault,
        whirlpool,
        univ4_pool,
    ]
    assert [g.missed_profit_usd for g in report.coverage_gaps] == [
        D("24000"),
        D("21000"),
        D("18500"),
        D("18000"),
    ]
    assert [g.target_bot for g in report.coverage_gaps] == [
        BOT_UNIV4_FLUID,
        BOT_MEV_V3,
        BOT_SOL_JITO,
        BOT_UNIV4_FLUID,
    ]
    # Verify remaining target bot routing coverage
    assert recommend_target_bot("ethereum", TRIGGER_COMPOUND_ABSORB_BUY, ["CompoundV3"]) == BOT_KEEPERS_EVM
    assert recommend_target_bot("ethereum", TRIGGER_SKY_DUTCH_SNIPE, ["SkyClipper"]) == BOT_KEEPERS_EVM
    assert recommend_target_bot("ethereum", TRIGGER_MORPHO_PRELIQ, ["MorphoBlue"]) == BOT_EVM_HIDDEN_EDGES
    assert recommend_target_bot("arbitrum", TRIGGER_DEPEG_PSM_CURVE, ["Curve"]) == BOT_EVM_HIDDEN_EDGES
    assert recommend_target_bot("sui", TRIGGER_SUI_HOT_POTATO_ARB, ["Cetus"]) == BOT_SUI_MEV


def test_slow_rival_detection_and_competitive_bid_calibration_beats_static_caps() -> None:
    # 4 same-block contested Ethereum MORPHO_PRELIQ trades ($20,000 surplus each) where rivals bid:
    # 6200 bps (62%), 6800 bps (68%), 7400 bps (74%), and one 9400 bps (94% overbidder).
    # Plus 1 slow-rival trade (lag = 2 blocks) on HyperEVM.
    contested_shares = [
        ("0x31" + "00" * 19, D("12400")),  # 6200 bps
        ("0x32" + "00" * 19, D("13600")),  # 6800 bps
        ("0x33" + "00" * 19, D("14800")),  # 7400 bps
        ("0x34" + "00" * 19, D("18800")),  # 9400 bps
    ]
    txs = []
    for idx, (wallet, tip_usd) in enumerate(contested_shares):
        txs.append(
            {
                "tx_id": f"0x4{idx}" + "aa" * 31,
                "chain": "ethereum",
                "block_number": 21_700_000 + idx,
                "trigger_block_number": 21_700_000 + idx,
                "tx_index": 2,
                "trigger_tx_index": 1,
                "timestamp_ms": DEMO_NOW_MS - (idx + 1) * 10_000,
                "searcher_wallet": wallet,
                "flash_providers": ["morpho"],
                "gross_profit_usd": "20050",
                "flash_fee_usd": "0",
                "gas_used": 350_000,
                "native_token_price_usd": "3200",
                "base_gas_usd": "50",
                "builder_tip_usd": str(tip_usd),
                "trigger_class": TRIGGER_MORPHO_PRELIQ,
                "venues_touched": ["MorphoBlue"],
                "vaults_touched": ["0x8888000000000000000000000000000000008888"],
            }
        )

    # Slow rival on HyperEVM (2 blocks late!)
    txs.append(
        {
            "tx_id": "0x49" + "bb" * 31,
            "chain": "hyperevm",
            "block_number": 8_500_012,
            "trigger_block_number": 8_500_010,
            "tx_index": 1,
            "timestamp_ms": DEMO_NOW_MS - 60_000,
            "searcher_wallet": "0x39" + "00" * 19,
            "flash_providers": ["morpho"],
            "gross_profit_usd": "18010",
            "flash_fee_usd": "0",
            "gas_used": 300_000,
            "native_token_price_usd": "35",
            "base_gas_usd": "10",
            "builder_tip_usd": "2700",
            "trigger_class": TRIGGER_WHALE_SWAP_BACKRUN,
            "venues_touched": ["HyperSwapV3"],
            "pools_touched": ["0x9999000000000000000000000000000000009999"],
        }
    )

    report = build_competitor_radar_report(
        txs,
        now_ms=DEMO_NOW_MS,
        max_bid_share_bps="9000",
        min_net_profit_usd="25",
        outbid_cushion_bps="50",
    )

    # Slow rival surfaced cleanly
    assert len(report.slow_rival_opportunities) == 1
    slow = report.slow_rival_opportunities[0]
    assert slow.chain == "hyperevm"
    assert slow.inclusion_lag_blocks == 2
    assert slow.pre_tip_surplus_usd == D("18000")

    eth_prof = next(b for b in report.bid_calibrations if b.chain == "ethereum")
    assert eth_prof.recommended_bid_share_bps <= D("9000")
    # Shading at 7450 bps captures 3 of 4 ($20k * 0.255 * 3 = $15,300), beating both 50% ($0) and 2 gwei ($0)
    # and refusing to chase the 94% outlier!
    assert eth_prof.recommended_bid_share_bps == D("7450")
    assert eth_prof.recommended_capture_count == 3
    assert eth_prof.recommended_counterfactual_net_usd == D("15300")
    assert eth_prof.static_50pct_capture_count == 0
    assert eth_prof.static_50pct_counterfactual_net_usd == D("0")
    assert eth_prof.static_2gwei_capture_count == 0
    assert eth_prof.static_2gwei_counterfactual_net_usd == D("0")
    assert eth_prof.gain_vs_static_50pct_usd == D("15300")
    assert eth_prof.gain_vs_static_2gwei_usd == D("15300")

    # Profit floor strictly preserved across large, borderline, and sub-threshold surpluses
    quote_large = compute_calibrated_bid_usd("18000", eth_prof)
    assert quote_large.should_bid is True
    assert quote_large.net_profit_if_won_usd >= eth_prof.min_net_profit_usd
    assert quote_large.net_profit_if_won_usd > D("0")

    # Tight surplus ($30 surplus vs $25 min_net_profit): bid is clamped to $5 so net == $25 >= min_net_profit_usd!
    quote_tight = compute_calibrated_bid_usd("30", eth_prof)
    assert quote_tight.should_bid is True
    assert quote_tight.bid_usd == D("5")
    assert quote_tight.net_profit_if_won_usd == D("25")
    assert quote_tight.effective_bid_share_bps < eth_prof.recommended_bid_share_bps

    # Surplus <= min_net_profit_usd fails closed (should_bid=False)
    quote_skip = compute_calibrated_bid_usd("25", eth_prof)
    assert quote_skip.should_bid is False
    assert quote_skip.bid_usd == D("0")


@pytest.mark.parametrize(
    ("bad_patch", "exc_cls"),
    [
        ({"gross_profit_usd": 18000.50}, FlashloanRadarInputError),
        ({"gross_profit_usd": float("nan")}, FlashloanRadarInputError),
        ({"gross_profit_usd": float("inf")}, FlashloanRadarInputError),
        ({"gross_profit_usd": Decimal("NaN")}, FlashloanRadarInputError),
        ({"gross_profit_usd": Decimal("Infinity")}, FlashloanRadarInputError),
        ({"gross_profit_usd": Decimal("-Infinity")}, FlashloanRadarInputError),
        ({"gross_profit_usd": "NaN"}, FlashloanRadarInputError),
        ({"gross_profit_usd": "Infinity"}, FlashloanRadarInputError),
        ({"gross_profit_usd": True}, FlashloanRadarInputError),
        ({"gross_profit_usd": "-1"}, FlashloanRadarInputError),
        ({"flash_fee_usd": "-0.01"}, FlashloanRadarInputError),
        ({"base_gas_usd": "-5"}, FlashloanRadarInputError),
        ({"builder_tip_usd": "-10"}, FlashloanRadarInputError),
        ({"inclusion_lag_blocks": -1}, FlashloanRadarInputError),
        ({"block_number": 100, "trigger_block_number": 101}, FlashloanRadarInputError),
        ({"block_number": 105, "trigger_block_number": 100, "inclusion_lag_blocks": 2}, FlashloanRadarInputError),
        ({"gross_profit_usd": "1000", "net_balance_delta_usd": "500", "flash_fee_usd": "0"}, FlashloanRadarInputError),
        ({"chain": "unknown_l3"}, FlashloanRadarInputError),
        ({"private_key": "redacted_placeholder"}, ThreePlaneIsolationError),
        ({"customer_id": "cust_123"}, ThreePlaneIsolationError),
    ],
)
def test_fail_closed_on_nan_inf_float_negative_corrupt_and_secret_inputs(
    bad_patch: dict[str, object],
    exc_cls: type[Exception],
) -> None:
    base = {
        "tx_id": "0x" + "ab" * 32,
        "chain": "ethereum",
        "block_number": 21_000_000,
        "timestamp_ms": DEMO_NOW_MS - 5_000,
        "searcher_wallet": "0x1234567890abcdef1234567890abcdef1234abcd",
        "flash_providers": ["morpho"],
        "gross_profit_usd": "18050",
        "flash_fee_usd": "0",
        "base_gas_usd": "50",
        "builder_tip_usd": "3000",
        "trigger_class": TRIGGER_CROSS_DEX_MULTIHOP,
        "venues_touched": ["UniV4"],
    }
    corrupted = {**base, **bad_patch}
    with pytest.raises(exc_cls):
        analyze_confirmed_flashloan_tx(corrupted)


def test_future_timestamp_and_invalid_calibrator_bounds_fail_closed() -> None:
    fixtures, known_pools, _known_vaults, now_ms = build_demo_flashloan_dataset()
    max_tx_ts = max(int(r["timestamp_ms"]) for r in fixtures)
    with pytest.raises(FlashloanRadarInputError):
        build_competitor_radar_report(fixtures, now_ms=max_tx_ts - 1, our_known_pools=known_pools)
    with pytest.raises(FlashloanRadarInputError):
        calibrate_competitive_bid_profile(fixtures, max_bid_share_bps="10001")
    with pytest.raises(FlashloanRadarInputError):
        calibrate_competitive_bid_profile(fixtures, min_net_profit_usd="0")


def test_address_masking_json_verification_and_cli_roundtrip(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert mask_address("0x1234567890abcdef1234567890abcdef1234ABCD") == "0x1234...abcd"
    assert mask_address("0x" + "9f" * 32) == "0x9f9f...9f9f"
    assert (
        mask_address("0x1eabed720000000000000000000000000000ce75::pool::SUI_USDC")
        == "0x1eab...ce75::pool::SUI_USDC"
    )
    assert mask_address("WhirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc") == "Whir...tyCc"

    fixtures, known_pools, known_vaults, now_ms = build_demo_flashloan_dataset()
    report_a = build_competitor_radar_report(
        fixtures,
        now_ms=now_ms,
        our_known_pools=known_pools,
        our_known_vaults=known_vaults,
    )
    report_b = build_competitor_radar_report(
        fixtures,
        now_ms=now_ms,
        our_known_pools=known_pools,
        our_known_vaults=known_vaults,
    )
    assert report_a.report_sha256 == report_b.report_sha256

    json_str = export_competitor_radar_json(report_a)
    assert verify_competitor_radar_json(json_str) is True
    assert re.search(r"0x[0-9a-fA-F]{40}", json_str) is None

    # Tampering breaks constant-time SHA-256 verification
    tampered = report_to_canonical_dict(report_a)
    tampered["summary"]["clean_tx_count"] = 999
    assert verify_competitor_radar_json(tampered) is False

    # CLI --input <jsonl> + --out-json + --out-md offline roundtrip
    jsonl_path = tmp_path / "confirmed_flashloans.jsonl"
    jsonl_path.write_text("\n".join(json.dumps(r) for r in fixtures) + "\n", encoding="utf-8")
    out_json = tmp_path / "radar.json"
    out_md = tmp_path / "radar.md"

    rc = main(
        [
            "--input",
            str(jsonl_path),
            "--now-ms",
            str(now_ms),
            "--known-pools",
            ",".join(sorted(known_pools)),
            "--known-vaults",
            ",".join(sorted(known_vaults)),
            "--markdown",
            "--out-json",
            str(out_json),
            "--out-md",
            str(out_md),
        ]
    )
    assert rc == 0
    stdout = capsys.readouterr().out
    assert SCHEMA in stdout
    assert "0x2222222222222222222222222222222222222202" in stdout
    assert verify_competitor_radar_json(out_json.read_text(encoding="utf-8")) is True

    # Viewer-safe Markdown masks pool/vault addresses too
    safe_md = render_competitor_radar_markdown(report_a, viewer_safe=True)
    assert re.search(r"0x[0-9a-fA-F]{40}", safe_md) is None

    # Corrupt NaN in JSONL fails closed
    bad_jsonl = tmp_path / "bad.jsonl"
    bad_jsonl.write_text('{"chain":"ethereum","gross_profit_usd":NaN}\n', encoding="utf-8")
    with pytest.raises(FlashloanRadarInputError):
        main(["--input", str(bad_jsonl)])
