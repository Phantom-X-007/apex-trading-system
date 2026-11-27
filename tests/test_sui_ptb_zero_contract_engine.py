"""Comprehensive tests for APEX Wave 15-A Sui Zero-Contract PTB Engine (Lane A)."""
from __future__ import annotations

import ast
import copy
import json
import re
from decimal import Decimal
from pathlib import Path

import pytest

import apex.sui_ptb_zero_contract_engine as eng
from apex.sui_ptb_zero_contract_engine import (
    ACTION_EXECUTE_PTB,
    ACTION_SKIP,
    BUCKET_MODE_AUTO,
    BUCKET_MODE_DIRECT,
    BUCKET_MODE_STABILITY_POOL,
    CHANNEL_SHARED_OBJECT_PGA,
    CHANNEL_SHIO_SIP19,
    CONTRACTS_DEPLOYED_REQUIRED,
    DIR_DISCOUNT_BUY_INSTANT_UNSTAKE,
    DIR_NO_ARB_PARITY,
    DIR_PREMIUM_MINT_SELL,
    EXECUTION_MODE,
    FLASH_DEEPBOOK_V3,
    FLASH_NAVI,
    FLASH_SCALLOP,
    LIVE_ORDER_CAPABLE,
    MIST_PER_SUI,
    PAPER_SHADOW_ONLY,
    SAMPLE_NOW_MS,
    SCHEMA,
    SUI_DEX_SPECS,
    SUI_LENDING_SPECS,
    SUI_LST_SPECS,
    SUI_MAX_GAS_BUDGET_MIST,
    SUI_PTB_MAX_COMMANDS,
    THREE_PLANE_ISOLATED,
    USDB_MODE_PSM,
    USDB_MODE_REDEMPTION,
    BucketUsdbArbOpportunity,
    FluidTickSpec,
    PtbCommandSpec,
    SuiAuctionContext,
    SuiDexPoolEdge,
    SuiFlashPoolQuote,
    SuiGasSpec,
    SuiLiquidationOpportunity,
    SuiLstArbOpportunity,
    SuiPtbValidationError,
    ThreePlaneIsolationError,
    build_offline_sample_snapshot,
    build_offline_sample_timeline,
    build_sui_ptb_plan,
    compute_sui_gas_cost,
    evaluate_sui_ptb_suite,
    main,
    optimize_shio_vs_pga_bid,
    plan_bucket_v2_usdb_arb,
    plan_sui_liquidation_ptb,
    plan_sui_lst_instant_arb,
    prove_causality,
    route_collateral_unwind,
    scrub_telemetry_str,
    select_sui_flash_loan_provider,
    sui_storage_rebate_split,
    verify_hot_potato_invariant,
    verify_sui_ptb_report,
)

D = Decimal
ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "apex" / "sui_ptb_zero_contract_engine.py"
FRESH_TS = SAMPLE_NOW_MS - 500


def _sample_dex_pools() -> list[SuiDexPoolEdge]:
    return [
        SuiDexPoolEdge("cetus_sui_usdc", "cetus", "SUI", "USDC", D("14000000"), D("5")),
        SuiDexPoolEdge("deepbook_sui_usdc", "deepbook_v3", "SUI", "USDC", D("18000000"), D("5")),
        SuiDexPoolEdge("bluefin_wbtc_sui", "bluefin", "wBTC", "SUI", D("6500000"), D("10")),
        SuiDexPoolEdge("cetus_weth_sui", "cetus", "wETH", "SUI", D("5800000"), D("10")),
        SuiDexPoolEdge("aftermath_deep_weth", "aftermath", "DEEP", "wETH", D("3200000"), D("15")),
        SuiDexPoolEdge("cetus_usdb_usdc", "cetus", "USDB", "USDC", D("4800000"), D("5")),
        SuiDexPoolEdge("turbos_ssui_sui", "turbos", "sSUI", "SUI", D("9000000"), D("5")),
    ]


def _sample_flash_pools() -> list[SuiFlashPoolQuote]:
    return [
        SuiFlashPoolQuote(FLASH_DEEPBOOK_V3, "db_sui_usdc", "SUI", D("1200000"), D("0"), "base"),
        SuiFlashPoolQuote(FLASH_DEEPBOOK_V3, "db_sui_usdc", "USDC", D("3500000"), D("0"), "quote"),
        SuiFlashPoolQuote(FLASH_DEEPBOOK_V3, "db_usdb_usdc", "USDB", D("850000"), D("0"), "base"),
        SuiFlashPoolQuote(FLASH_NAVI, "navi_sui", "SUI", D("3000000"), D("6"), "base"),
        SuiFlashPoolQuote(FLASH_NAVI, "navi_usdc", "USDC", D("6000000"), D("6"), "base"),
        SuiFlashPoolQuote(FLASH_SCALLOP, "scallop_sui", "SUI", D("4000000"), D("9"), "base"),
        SuiFlashPoolQuote(FLASH_SCALLOP, "scallop_usdc", "USDC", D("8000000"), D("9"), "base"),
    ]


# ===========================================================================
# 1. Lane A Purity, Zero-Contract Flags, Registry & Zero-Trust Guardrails
# ===========================================================================


def test_module_level_lane_a_and_zero_contract_constants():
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert CONTRACTS_DEPLOYED_REQUIRED == 0
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert THREE_PLANE_ISOLATED is True
    assert SCHEMA == "apex.sui_ptb_zero_contract_engine.v1"
    assert MIST_PER_SUI == D("1000000000")
    assert SUI_PTB_MAX_COMMANDS == 1024


def test_ast_purity_no_live_network_signing_wallclock_or_hex64_literals():
    src = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(MODULE_PATH))
    forbidden_roots = {
        "apex",
        "requests",
        "httpx",
        "aiohttp",
        "socket",
        "http",
        "web3",
        "eth_account",
        "ccxt",
        "hyperliquid",
        "solana",
        "solders",
        "nacl",
        "keyring",
        "ecdsa",
        "time",
        "datetime",
        "subprocess",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in forbidden_roots, alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            top = node.module.split(".")[0]
            if top == "urllib":
                assert node.module == "urllib.parse", node.module
            else:
                assert top not in forbidden_roots, node.module
    # Must contain ZERO 64-hex 0x literals (keeps security_audit 7/7 PASS)
    assert re.search(r"\b0x[0-9a-fA-F]{64}\b", src) is None


def test_verified_lst_dex_and_5_lending_protocol_registries():
    assert set(SUI_LST_SPECS) == {"sSUI", "haSUI", "stSUI"}
    assert SUI_LST_SPECS["sSUI"].protocol == "SpringSui"
    assert SUI_LST_SPECS["sSUI"].verified_tvl_usd == D("46000000")
    assert SUI_LST_SPECS["haSUI"].protocol == "Haedal"
    assert SUI_LST_SPECS["haSUI"].verified_tvl_usd == D("24000000")
    assert SUI_LST_SPECS["stSUI"].protocol == "AlphaFi"
    assert SUI_LST_SPECS["stSUI"].default_instant_unstake_fee_bps == D("1")

    assert {"cetus", "deepbook_v3", "bluefin", "turbos", "aftermath"} <= set(SUI_DEX_SPECS)
    assert SUI_DEX_SPECS["deepbook_v3"].supports_zero_fee_flash_loan is True

    assert set(SUI_LENDING_SPECS) == {"current", "suilend", "navi", "fluid_sui", "bucket_v2"}
    assert SUI_LENDING_SPECS["current"].verified_borrow_usd == D("64200000")
    assert SUI_LENDING_SPECS["suilend"].verified_borrow_usd == D("59700000")
    assert SUI_LENDING_SPECS["suilend"].standard_close_factor == D("0.20")
    assert SUI_LENDING_SPECS["suilend"].default_liquidation_bonus_bps == D("500")
    assert SUI_LENDING_SPECS["navi"].verified_borrow_usd == D("45600000")
    assert SUI_LENDING_SPECS["navi"].standard_close_factor == D("0.35")
    assert SUI_LENDING_SPECS["navi"].default_treasury_split_share > D("0")
    assert SUI_LENDING_SPECS["fluid_sui"].verified_borrow_usd == D("10000000")
    assert SUI_LENDING_SPECS["fluid_sui"].supports_tick_batch is True
    assert SUI_LENDING_SPECS["bucket_v2"].verified_borrow_usd == D("24500000")
    assert SUI_LENDING_SPECS["bucket_v2"].supports_stability_pool is True
    assert SUI_LENDING_SPECS["bucket_v2"].supports_usdb_psm is True


@pytest.mark.parametrize(
    "bad_key",
    ["private_key", "sui_private_key", "mnemonic", "customer_id", "customer_orders", "api_key"],
)
def test_three_plane_isolation_blocks_secret_and_customer_fields(bad_key):
    snap = build_offline_sample_snapshot(SAMPLE_NOW_MS)
    snap[bad_key] = "redacted_test_val"
    with pytest.raises(ThreePlaneIsolationError):
        evaluate_sui_ptb_suite(snap, SAMPLE_NOW_MS)


def test_scrub_telemetry_str_redacts_paths_urls_tokens_and_addresses():
    raw = (
        "win=C:\\Users\\Alice\\secret.json posix=/home/bob/key.txt "
        "url=https://rpc.example.com/v2/secretToken123456 "
        "addr=0x1234567890abcdef1234567890abcdef12345678 "
        "auth=Bearer supersecrettokenvalue123"
    )
    cleaned = scrub_telemetry_str(raw)
    assert "C:\\Users" not in cleaned
    assert "/home/bob" not in cleaned
    assert "secretToken123456" not in cleaned
    assert "supersecrettokenvalue123" not in cleaned
    assert "0x1234...5678" in cleaned


# ===========================================================================
# 2. Exact MIST Gas & Storage-Rebate Accounting
# ===========================================================================


def test_mist_gas_exact_60_digit_decimal_no_float_drift():
    spec = SuiGasSpec(
        computation_units=3_333,
        reference_gas_price_mist=750,
        priority_gas_price_mist=0,
        storage_cost_mist=2_500_000,
        storage_rebate_mist=2_000_000,
    )
    res = compute_sui_gas_cost(spec, D("3.70"))
    expected_comp = 3_333 * 750
    expected_gross = expected_comp + 2_500_000
    expected_net = expected_gross - 2_000_000
    assert res["computation_cost_mist"] == expected_comp
    assert res["gross_gas_mist"] == expected_gross
    assert res["applied_storage_rebate_mist"] == 2_000_000
    assert res["net_gas_mist"] == expected_net
    assert res["net_gas_sui"] == D(expected_net) / MIST_PER_SUI
    assert res["net_gas_usd"] == (D(expected_net) / MIST_PER_SUI) * D("3.70")


def test_sui_storage_rebate_split_exact_99_1_conservation():
    refundable, non_ref = sui_storage_rebate_split(1_000_003)
    assert refundable + non_ref == 1_000_003
    assert refundable == 990_002
    assert non_ref == 10_001


def test_mist_gas_with_non_refundable_storage_fee_deduction():
    refundable, non_ref = sui_storage_rebate_split(2_000_000)
    spec = SuiGasSpec(
        computation_units=2_000,
        reference_gas_price_mist=750,
        storage_cost_mist=2_500_000,
        storage_rebate_mist=2_000_000,
        non_refundable_storage_fee_mist=non_ref,
    )
    res = compute_sui_gas_cost(spec, D("3.50"))
    assert res["applied_storage_rebate_mist"] == refundable
    assert res["net_gas_mist"] == (2_000 * 750) + 2_500_000 - refundable


def test_mist_gas_excess_rebate_clamped_conservatively_at_zero():
    spec = SuiGasSpec(
        computation_units=1_000,
        reference_gas_price_mist=750,
        storage_cost_mist=1_000_000,
        storage_rebate_mist=5_000_000,
    )
    res = compute_sui_gas_cost(spec, D("3.50"))
    assert res["net_gas_mist"] == 0
    assert res["net_gas_sui"] == D("0")
    assert res["net_gas_usd"] == D("0")
    assert res["excess_rebate_mist"] == 5_000_000 - (750_000 + 1_000_000)


def test_mist_gas_priority_fee_accounting():
    spec = SuiGasSpec(
        computation_units=4_000,
        reference_gas_price_mist=750,
        priority_gas_price_mist=1_250,
        storage_cost_mist=2_000_000,
        storage_rebate_mist=2_000_000,
    )
    res = compute_sui_gas_cost(spec, D("4.00"))
    assert res["effective_gas_price_mist"] == 2_000
    assert res["base_computation_cost_mist"] == 3_000_000
    assert res["priority_cost_mist"] == 5_000_000
    assert res["net_gas_mist"] == 8_000_000
    assert res["net_gas_sui"] == D("0.008")
    assert res["net_gas_usd"] == D("0.032")


def test_mist_gas_exceeding_protocol_budget_fails_closed():
    huge = SuiGasSpec(
        computation_units=100_000_000,
        reference_gas_price_mist=1_000,
        storage_cost_mist=0,
        storage_rebate_mist=0,
    )
    with pytest.raises(SuiPtbValidationError) as exc:
        compute_sui_gas_cost(huge, D("3.50"))
    assert exc.value.reason_code == "GAS_BUDGET_EXCEEDS_PROTOCOL_MAX"
    assert SUI_MAX_GAS_BUDGET_MIST == 50_000_000_000


@pytest.mark.parametrize(
    "kwargs",
    [
        {"computation_units": 0},
        {"computation_units": -10},
        {"computation_units": True},
        {"reference_gas_price_mist": 0},
        {"priority_gas_price_mist": -1},
        {"storage_cost_mist": -5},
        {"storage_rebate_mist": -1},
        {"storage_rebate_mist": 100, "non_refundable_storage_fee_mist": 101},
    ],
)
def test_mist_gas_invalid_inputs_fail_closed(kwargs):
    with pytest.raises(SuiPtbValidationError):
        SuiGasSpec(**kwargs)


@pytest.mark.parametrize("bad_px", [D("NaN"), D("sNaN"), D("Infinity"), D("-Infinity"), D("0"), D("-1"), True])
def test_mist_gas_invalid_sui_price_fails_closed(bad_px):
    with pytest.raises(SuiPtbValidationError):
        compute_sui_gas_cost(SuiGasSpec(), bad_px)


# ===========================================================================
# 3. Declarative PTB Move-Call Graph & Hot-Potato Receipt Invariant
# ===========================================================================


def _swap_cmd(label: str = "swap_leg") -> PtbCommandSpec:
    return PtbCommandSpec(
        kind="MoveCall",
        package="pkg::cetus_clmm",
        module="pool",
        function="swap_exact_in",
        arguments=("SharedObject(cetus_pool)", "Result(coin_flash_borrowed)"),
        produces_handles=("working_proceeds_coin",),
        consumes_handles=("coin_flash_borrowed",),
        shared_objects=("cetus_pool",),
        label=label,
    )


def test_build_sui_ptb_plan_deepbook_base_and_quote_valid():
    for side, expected_borrow, expected_repay in (
        ("base", "borrow_flashloan_base", "return_flashloan_base"),
        ("quote", "borrow_flashloan_quote", "return_flashloan_quote"),
    ):
        plan = build_sui_ptb_plan(
            plan_id=f"test_db_{side}",
            strategy_kind="lst_discount_arb",
            middle_commands=[_swap_cmd()],
            flash_provider=FLASH_DEEPBOOK_V3,
            flash_asset="SUI" if side == "base" else "USDC",
            flash_amount=D("10000"),
            flash_fee_amount=D("0"),
            flash_pool_id="deepbook_v3_sui_usdc",
            flash_side=side,
            shio_bid_sui=D("0.25"),
        )
        assert plan["contracts_deployed"] == 0
        assert plan["hot_potato_verification"]["valid"] is True
        assert plan["hot_potato_verification"]["receipts_created"] == 1
        assert plan["hot_potato_verification"]["receipts_repaid"] == 1
        assert plan["commands"][0]["function"] == expected_borrow
        repay_cmds = [c for c in plan["commands"] if c["destroys_hot_potato"] is not None]
        assert len(repay_cmds) == 1
        assert repay_cmds[0]["function"] == expected_repay
        assert plan["commands"][-2]["function"] == "submit_bid"
        assert plan["commands"][-1]["kind"] == "TransferObjects"
        assert len(plan["ptb_sha256"]) == 64


def test_build_sui_ptb_plan_scallop_and_navi_fallback_commands():
    for provider, borrow_fn, repay_fn in (
        (FLASH_SCALLOP, "borrow_flash_loan", "repay_flash_loan"),
        (FLASH_NAVI, "flash_loan_with_ctx", "flash_repay_with_ctx"),
    ):
        plan = build_sui_ptb_plan(
            plan_id=f"test_{provider}",
            strategy_kind="lending_liquidation",
            middle_commands=[_swap_cmd()],
            flash_provider=provider,
            flash_asset="USDC",
            flash_amount=D("50000"),
            flash_fee_amount=D("45"),
            flash_pool_id=f"{provider}_usdc_pool",
        )
        assert plan["flash_provider"] == provider
        assert plan["flash_repay_total"] == D("50045")
        assert plan["commands"][0]["function"] == borrow_fn
        assert any(c["function"] == repay_fn for c in plan["commands"])
        assert plan["hot_potato_verification"]["valid"] is True


def test_hot_potato_nested_multiple_receipts_valid():
    cmds = [
        PtbCommandSpec(
            "MoveCall", "pkg::deepbook_v3", "pool", "borrow_flashloan_base",
            creates_hot_potato="hp_0", hot_potato_provider=FLASH_DEEPBOOK_V3, hot_potato_asset="SUI",
        ),
        PtbCommandSpec(
            "MoveCall", "pkg::scallop_protocol", "flash_loan", "borrow_flash_loan",
            creates_hot_potato="hp_1", hot_potato_provider=FLASH_SCALLOP, hot_potato_asset="USDC",
        ),
        _swap_cmd(),
        PtbCommandSpec(
            "MoveCall", "pkg::scallop_protocol", "flash_loan", "repay_flash_loan",
            destroys_hot_potato="hp_1", hot_potato_provider=FLASH_SCALLOP, hot_potato_asset="USDC",
        ),
        PtbCommandSpec(
            "MoveCall", "pkg::deepbook_v3", "pool", "return_flashloan_base",
            destroys_hot_potato="hp_0", hot_potato_provider=FLASH_DEEPBOOK_V3, hot_potato_asset="SUI",
        ),
    ]
    res = verify_hot_potato_invariant(cmds)
    assert res["valid"] is True
    assert res["receipts_created"] == 2
    assert res["receipts_repaid"] == 2
    assert res["open_receipts"] == []


def test_hot_potato_unrepaid_receipt_fails_closed():
    cmds = [
        PtbCommandSpec(
            "MoveCall", "pkg::deepbook_v3", "pool", "borrow_flashloan_base",
            creates_hot_potato="hp_unrepaid", hot_potato_provider=FLASH_DEEPBOOK_V3, hot_potato_asset="SUI",
        ),
        _swap_cmd(),
    ]
    res = verify_hot_potato_invariant(cmds)
    assert res["valid"] is False
    assert res["open_receipts"] == ["hp_unrepaid"]
    assert any("UNREPAID_HOT_POTATO_RECEIPT" in v for v in res["violations"])


def test_hot_potato_double_repay_fails_closed():
    cmds = [
        PtbCommandSpec(
            "MoveCall", "pkg::deepbook_v3", "pool", "borrow_flashloan_base",
            creates_hot_potato="hp_0", hot_potato_provider=FLASH_DEEPBOOK_V3, hot_potato_asset="SUI",
        ),
        PtbCommandSpec(
            "MoveCall", "pkg::deepbook_v3", "pool", "return_flashloan_base",
            destroys_hot_potato="hp_0", hot_potato_provider=FLASH_DEEPBOOK_V3, hot_potato_asset="SUI",
        ),
        PtbCommandSpec(
            "MoveCall", "pkg::deepbook_v3", "pool", "return_flashloan_base",
            destroys_hot_potato="hp_0", hot_potato_provider=FLASH_DEEPBOOK_V3, hot_potato_asset="SUI",
        ),
    ]
    res = verify_hot_potato_invariant(cmds)
    assert res["valid"] is False
    assert any("DOUBLE_CONSUMED_HOT_POTATO" in v for v in res["violations"])


def test_hot_potato_repay_before_borrow_fails_closed():
    cmds = [
        PtbCommandSpec(
            "MoveCall", "pkg::deepbook_v3", "pool", "return_flashloan_base",
            destroys_hot_potato="hp_0", hot_potato_provider=FLASH_DEEPBOOK_V3, hot_potato_asset="SUI",
        ),
        PtbCommandSpec(
            "MoveCall", "pkg::deepbook_v3", "pool", "borrow_flashloan_base",
            creates_hot_potato="hp_0", hot_potato_provider=FLASH_DEEPBOOK_V3, hot_potato_asset="SUI",
        ),
    ]
    res = verify_hot_potato_invariant(cmds)
    assert res["valid"] is False
    assert any("UNKNOWN_OR_PREMATURE_HOT_POTATO_REPAY" in v for v in res["violations"])


def test_hot_potato_provider_mismatch_fails_closed():
    cmds = [
        PtbCommandSpec(
            "MoveCall", "pkg::deepbook_v3", "pool", "borrow_flashloan_base",
            creates_hot_potato="hp_0", hot_potato_provider=FLASH_DEEPBOOK_V3, hot_potato_asset="SUI",
        ),
        PtbCommandSpec(
            "MoveCall", "pkg::scallop_protocol", "flash_loan", "repay_flash_loan",
            destroys_hot_potato="hp_0", hot_potato_provider=FLASH_SCALLOP, hot_potato_asset="SUI",
        ),
    ]
    res = verify_hot_potato_invariant(cmds)
    assert res["valid"] is False
    assert any("RECEIPT_PROVIDER_MISMATCH" in v for v in res["violations"])


def test_hot_potato_asset_mismatch_fails_closed():
    cmds = [
        PtbCommandSpec(
            "MoveCall", "pkg::deepbook_v3", "pool", "borrow_flashloan_base",
            creates_hot_potato="hp_0", hot_potato_provider=FLASH_DEEPBOOK_V3, hot_potato_asset="SUI",
        ),
        PtbCommandSpec(
            "MoveCall", "pkg::deepbook_v3", "pool", "return_flashloan_base",
            destroys_hot_potato="hp_0", hot_potato_provider=FLASH_DEEPBOOK_V3, hot_potato_asset="USDC",
        ),
    ]
    res = verify_hot_potato_invariant(cmds)
    assert res["valid"] is False
    assert any("RECEIPT_ASSET_MISMATCH" in v for v in res["violations"])


def test_hot_potato_duplicate_creation_fails_closed():
    cmds = [
        PtbCommandSpec("MoveCall", "pkg::deepbook_v3", "pool", "borrow_flashloan_base", creates_hot_potato="hp_dup"),
        PtbCommandSpec("MoveCall", "pkg::deepbook_v3", "pool", "borrow_flashloan_base", creates_hot_potato="hp_dup"),
        PtbCommandSpec("MoveCall", "pkg::deepbook_v3", "pool", "return_flashloan_base", destroys_hot_potato="hp_dup"),
    ]
    res = verify_hot_potato_invariant(cmds)
    assert res["valid"] is False
    assert any("DUPLICATE_HOT_POTATO_RECEIPT" in v for v in res["violations"])


def test_ptb_command_limit_exact_1024_passes_and_1025_fails():
    # Exact 1,024 commands: 1 borrow + 1020 middle + 1 split + 1 repay + 1 transfer = 1024
    middle_ok = [_swap_cmd(f"leg_{i}") for i in range(1020)]
    plan_ok = build_sui_ptb_plan(
        plan_id="exact_1024",
        strategy_kind="custom",
        middle_commands=middle_ok,
        flash_provider=FLASH_DEEPBOOK_V3,
        flash_asset="SUI",
        flash_amount=D("100"),
        flash_pool_id="deepbook_v3_sui_usdc",
    )
    assert plan_ok["command_count"] == 1024
    assert plan_ok["hot_potato_verification"]["within_command_limit"] is True

    # 1,025 commands MUST fail closed!
    middle_too_many = [_swap_cmd(f"leg_{i}") for i in range(1021)]
    with pytest.raises(SuiPtbValidationError) as exc:
        build_sui_ptb_plan(
            plan_id="over_1024",
            strategy_kind="custom",
            middle_commands=middle_too_many,
            flash_provider=FLASH_DEEPBOOK_V3,
            flash_asset="SUI",
            flash_amount=D("100"),
            flash_pool_id="deepbook_v3_sui_usdc",
        )
    assert "PTB_COMMAND_LIMIT_EXCEEDED" in str(exc.value)


def test_ptb_empty_commands_fails_hot_potato_check():
    res = verify_hot_potato_invariant([])
    assert res["valid"] is False
    assert "EMPTY_PTB_COMMANDS" in res["violations"]


def test_ptb_zero_flash_plan_valid_for_stability_pool():
    cmd = PtbCommandSpec(
        "MoveCall", "pkg::bucket_v2", "tank", "liquidate_trove_via_stability_pool",
        produces_handles=("net_profit_coin",),
    )
    plan = build_sui_ptb_plan(
        plan_id="sp_no_flash",
        strategy_kind="cdp_stability_pool_liquidation",
        middle_commands=[cmd],
        flash_provider=None,
        flash_asset=None,
        flash_amount=D("0"),
        flash_pool_id=None,
        profit_asset="SUI",
    )
    assert plan["uses_flash_loan"] is False
    assert plan["command_count"] == 2
    assert plan["hot_potato_verification"]["valid"] is True


# ===========================================================================
# 4. Flash-Loan Provider Selector: DeepBook V3 0% vs Scallop/NAVI Fallback
# ===========================================================================


def test_flash_selector_prefers_deepbook_zero_fee_first():
    sel = select_sui_flash_loan_provider(
        asset="SUI",
        required_amount=D("500000"),
        flash_pools=_sample_flash_pools(),
    )
    assert sel["available"] is True
    assert sel["provider"] == FLASH_DEEPBOOK_V3
    assert sel["fee_bps"] == D("0")
    assert sel["flash_fee_amount"] == D("0")
    assert sel["used_fallback"] is False


def test_flash_selector_falls_back_to_navi_when_deepbook_insufficient():
    sel = select_sui_flash_loan_provider(
        asset="SUI",
        required_amount=D("2000000"),  # > DeepBook 1.2M, <= NAVI 3M (6 bps) < Scallop 4M (9 bps)
        flash_pools=_sample_flash_pools(),
    )
    assert sel["available"] is True
    assert sel["provider"] == FLASH_NAVI
    assert sel["fee_bps"] == D("6")
    assert sel["flash_fee_amount"] == D("1200")
    assert sel["used_fallback"] is True


def test_flash_selector_falls_back_to_scallop_when_deepbook_and_navi_insufficient():
    sel = select_sui_flash_loan_provider(
        asset="SUI",
        required_amount=D("3500000"),  # > DeepBook 1.2M & NAVI 3M, <= Scallop 4M (9 bps)
        flash_pools=_sample_flash_pools(),
    )
    assert sel["available"] is True
    assert sel["provider"] == FLASH_SCALLOP
    assert sel["fee_bps"] == D("9")
    assert sel["flash_fee_amount"] == D("3150")
    assert sel["used_fallback"] is True


def test_flash_selector_skips_inactive_deepbook_and_uses_fallback():
    pools = [
        SuiFlashPoolQuote(FLASH_DEEPBOOK_V3, "db_paused", "SUI", D("9999999"), D("0"), "base", is_active=False),
        SuiFlashPoolQuote(FLASH_SCALLOP, "scallop_live", "SUI", D("500000"), D("9"), "base", is_active=True),
    ]
    sel = select_sui_flash_loan_provider(asset="SUI", required_amount=D("100000"), flash_pools=pools)
    assert sel["available"] is True
    assert sel["provider"] == FLASH_SCALLOP
    assert sel["used_fallback"] is True


def test_flash_selector_fails_closed_when_all_pools_insufficient():
    sel = select_sui_flash_loan_provider(
        asset="SUI",
        required_amount=D("99999999"),
        flash_pools=_sample_flash_pools(),
    )
    assert sel["available"] is False
    assert sel["reason_code"] == "INSUFFICIENT_FLASH_LOAN_LIQUIDITY"
    assert sel["provider"] is None


def test_flash_pool_rejects_unknown_provider_and_negative_amount():
    with pytest.raises(SuiPtbValidationError):
        SuiFlashPoolQuote("unknown_lender", "p1", "SUI", D("1000"))
    with pytest.raises(SuiPtbValidationError):
        SuiFlashPoolQuote(FLASH_DEEPBOOK_V3, "p1", "SUI", D("-1"))


# ===========================================================================
# 5. Two-Way Instant-Unstake LST PTB Arbitrage & Concave Optimal Sizer
# ===========================================================================


def test_lst_discount_leg_ssui_cetus_prints_and_conserves_pnl():
    opp = SuiLstArbOpportunity(
        opportunity_id="ssui_disc",
        lst_symbol="sSUI",
        dex_venue="cetus",
        pool_id="cetus_ssui_sui_5bp",
        fair_nav_sui_per_lst=D("1.0480"),
        dex_spot_sui_per_lst=D("1.0435"),
        dex_liquidity_sui=D("1800000"),
        sui_price_usd=D("3.60"),
        timestamp_ms=FRESH_TS,
    )
    res = plan_sui_lst_instant_arb(opp, now_ms=SAMPLE_NOW_MS, flash_pools=_sample_flash_pools())
    assert res["executable"] is True
    assert res["action"] == ACTION_EXECUTE_PTB
    assert res["direction"] == DIR_DISCOUNT_BUY_INSTANT_UNSTAKE
    assert res["contracts_deployed"] == 0
    assert res["flash_provider"] == FLASH_DEEPBOOK_V3
    assert res["flash_loan_fee_usd"] == D("0")
    assert res["unstake_fee_usd"] > D("0")
    assert res["mint_fee_usd"] == D("0")
    assert res["net_profit_usd"] > D("0")
    # Exact additive conservation
    assert (
        res["gross_profit_usd"] - res["total_fees_usd"] - res["gas_usd"] - res["shio_bid_usd"]
        == res["net_profit_usd"]
    )
    assert (
        res["dex_fee_usd"]
        + res["price_impact_usd"]
        + res["unstake_fee_usd"]
        + res["mint_fee_usd"]
        + res["flash_loan_fee_usd"]
        == res["total_fees_usd"]
    )
    # Verify PTB command order
    cmds = res["ptb_plan"]["commands"]
    assert cmds[0]["function"] == "borrow_flashloan_base"
    assert cmds[1]["package"] == "pkg::cetus_clmm"
    assert cmds[2]["function"] == "redeem_lst_instant"
    assert res["ptb_plan"]["hot_potato_verification"]["valid"] is True


def test_lst_premium_leg_hasui_bluefin_prints_and_conserves_pnl():
    opp = SuiLstArbOpportunity(
        opportunity_id="hasui_prem",
        lst_symbol="haSUI",
        dex_venue="bluefin",
        pool_id="bluefin_hasui_sui_5bp",
        fair_nav_sui_per_lst=D("1.0620"),
        dex_spot_sui_per_lst=D("1.0672"),
        dex_liquidity_sui=D("1250000"),
        sui_price_usd=D("3.60"),
        timestamp_ms=FRESH_TS,
    )
    res = plan_sui_lst_instant_arb(opp, now_ms=SAMPLE_NOW_MS, flash_pools=_sample_flash_pools())
    assert res["executable"] is True
    assert res["direction"] == DIR_PREMIUM_MINT_SELL
    assert res["flash_provider"] == FLASH_DEEPBOOK_V3
    assert res["unstake_fee_usd"] == D("0")
    assert res["net_profit_usd"] > D("0")
    assert (
        res["gross_profit_usd"] - res["total_fees_usd"] - res["gas_usd"] - res["shio_bid_usd"]
        == res["net_profit_usd"]
    )
    cmds = res["ptb_plan"]["commands"]
    assert cmds[1]["function"] == "request_stake_coin"
    assert cmds[2]["package"] == "pkg::bluefin_spot"


@pytest.mark.parametrize("venue", ["cetus", "deepbook_v3", "bluefin", "turbos"])
@pytest.mark.parametrize("lst", ["sSUI", "haSUI", "stSUI"])
def test_lst_all_3_lsts_across_all_4_dex_venues_both_directions(lst, venue):
    # Discount dislocation
    disc = SuiLstArbOpportunity(
        opportunity_id=f"{lst}_{venue}_disc",
        lst_symbol=lst,
        dex_venue=venue,
        pool_id=f"{venue}_{lst.lower()}_sui",
        fair_nav_sui_per_lst=D("1.0500"),
        dex_spot_sui_per_lst=D("1.0450"),
        dex_liquidity_sui=D("1000000"),
        sui_price_usd=D("3.50"),
        timestamp_ms=FRESH_TS,
    )
    r_disc = plan_sui_lst_instant_arb(disc, now_ms=SAMPLE_NOW_MS, flash_pools=_sample_flash_pools())
    assert r_disc["executable"] is True
    assert r_disc["direction"] == DIR_DISCOUNT_BUY_INSTANT_UNSTAKE
    assert r_disc["net_profit_usd"] > D("0")

    # Premium dislocation
    prem = SuiLstArbOpportunity(
        opportunity_id=f"{lst}_{venue}_prem",
        lst_symbol=lst,
        dex_venue=venue,
        pool_id=f"{venue}_{lst.lower()}_sui",
        fair_nav_sui_per_lst=D("1.0500"),
        dex_spot_sui_per_lst=D("1.0555"),
        dex_liquidity_sui=D("1000000"),
        sui_price_usd=D("3.50"),
        timestamp_ms=FRESH_TS,
    )
    r_prem = plan_sui_lst_instant_arb(prem, now_ms=SAMPLE_NOW_MS, flash_pools=_sample_flash_pools())
    assert r_prem["executable"] is True
    assert r_prem["direction"] == DIR_PREMIUM_MINT_SELL
    assert r_prem["net_profit_usd"] > D("0")


def test_lst_skips_cleanly_inside_fee_band_both_directions_and_at_parity():
    # Discount inside 6 bp total fee band (5 bp DEX + 1 bp unstake)
    disc_in = SuiLstArbOpportunity(
        opportunity_id="in_band_disc",
        lst_symbol="stSUI",
        dex_venue="turbos",
        pool_id="turbos_stsui",
        fair_nav_sui_per_lst=D("1.0000"),
        dex_spot_sui_per_lst=D("0.9996"),  # ~4 bp < 6 bp
        dex_liquidity_sui=D("1000000"),
        sui_price_usd=D("3.50"),
        timestamp_ms=FRESH_TS,
    )
    r1 = plan_sui_lst_instant_arb(disc_in, now_ms=SAMPLE_NOW_MS)
    assert r1["executable"] is False
    assert r1["reason_code"] == "INSIDE_FEE_BAND"
    assert r1["net_profit_usd"] == D("0")

    # Premium inside 5 bp DEX fee band
    prem_in = SuiLstArbOpportunity(
        opportunity_id="in_band_prem",
        lst_symbol="stSUI",
        dex_venue="turbos",
        pool_id="turbos_stsui",
        fair_nav_sui_per_lst=D("1.0000"),
        dex_spot_sui_per_lst=D("1.0003"),  # 3 bp < 5 bp
        dex_liquidity_sui=D("1000000"),
        sui_price_usd=D("3.50"),
        timestamp_ms=FRESH_TS,
    )
    r2 = plan_sui_lst_instant_arb(prem_in, now_ms=SAMPLE_NOW_MS)
    assert r2["executable"] is False
    assert r2["reason_code"] == "INSIDE_FEE_BAND"

    # Exact parity
    parity = SuiLstArbOpportunity(
        opportunity_id="at_parity",
        lst_symbol="sSUI",
        dex_venue="cetus",
        pool_id="cetus_ssui",
        fair_nav_sui_per_lst=D("1.0450"),
        dex_spot_sui_per_lst=D("1.0450"),
        dex_liquidity_sui=D("1000000"),
        sui_price_usd=D("3.50"),
        timestamp_ms=FRESH_TS,
    )
    r3 = plan_sui_lst_instant_arb(parity, now_ms=SAMPLE_NOW_MS)
    assert r3["executable"] is False
    assert r3["direction"] == DIR_NO_ARB_PARITY
    assert r3["reason_code"] == "NO_SPREAD_AT_PARITY"


def test_lst_concave_optimal_size_is_strict_global_maximum():
    opp = SuiLstArbOpportunity(
        opportunity_id="concave_opt",
        lst_symbol="sSUI",
        dex_venue="cetus",
        pool_id="cetus_ssui",
        fair_nav_sui_per_lst=D("1.0500"),
        dex_spot_sui_per_lst=D("1.0440"),
        dex_liquidity_sui=D("2000000"),
        sui_price_usd=D("3.50"),
        timestamp_ms=FRESH_TS,
        max_borrow_sui=D("1000000"),
        max_pool_utilization=D("0.50"),
    )
    res = plan_sui_lst_instant_arb(opp, now_ms=SAMPLE_NOW_MS, flash_pools=_sample_flash_pools())
    assert res["executable"] is True
    q_star = res["optimal_borrow_sui"]
    assert q_star == res["unconstrained_optimal_borrow_sui"]

    # Check pre-gas surplus at Q*, Q* - 100, and Q* + 100
    g = (D("1.0500") / D("1.0440")) - D("1")
    f_dex = D("5") / D("10000")
    f_unstake = D("1") / D("10000")
    e = g - f_dex * (D("1") + g) - f_unstake * (D("1") - f_dex) * (D("1") + g)
    c = (D("1") + g) / D("2000000")

    def pre_surplus(q: Decimal) -> Decimal:
        return e * q - c * q * q

    assert pre_surplus(q_star) > pre_surplus(q_star - D("100"))
    assert pre_surplus(q_star) > pre_surplus(q_star + D("100"))


def test_lst_instant_unstake_buffer_caps_discount_leg_only():
    opp_disc = SuiLstArbOpportunity(
        opportunity_id="buf_cap_disc",
        lst_symbol="sSUI",
        dex_venue="cetus",
        pool_id="cetus_ssui",
        fair_nav_sui_per_lst=D("1.0600"),
        dex_spot_sui_per_lst=D("1.0450"),
        dex_liquidity_sui=D("5000000"),
        sui_price_usd=D("3.50"),
        instant_unstake_buffer_sui=D("5000"),
        timestamp_ms=FRESH_TS,
    )
    r_cap = plan_sui_lst_instant_arb(opp_disc, now_ms=SAMPLE_NOW_MS)
    assert r_cap["executable"] is True
    assert r_cap["optimal_borrow_sui"] < D("5000")

    # Zero buffer fails closed on discount leg
    opp_zero_buf = SuiLstArbOpportunity(
        opportunity_id="buf_zero_disc",
        lst_symbol="sSUI",
        dex_venue="cetus",
        pool_id="cetus_ssui",
        fair_nav_sui_per_lst=D("1.0600"),
        dex_spot_sui_per_lst=D("1.0450"),
        dex_liquidity_sui=D("5000000"),
        sui_price_usd=D("3.50"),
        instant_unstake_buffer_sui=D("0"),
        timestamp_ms=FRESH_TS,
    )
    r_zero = plan_sui_lst_instant_arb(opp_zero_buf, now_ms=SAMPLE_NOW_MS)
    assert r_zero["executable"] is False
    assert r_zero["reason_code"] == "INSUFFICIENT_INSTANT_UNSTAKE_BUFFER"

    # Zero buffer does NOT block premium (mint & sell) leg
    opp_prem_zero_buf = SuiLstArbOpportunity(
        opportunity_id="buf_zero_prem",
        lst_symbol="sSUI",
        dex_venue="cetus",
        pool_id="cetus_ssui",
        fair_nav_sui_per_lst=D("1.0450"),
        dex_spot_sui_per_lst=D("1.0600"),
        dex_liquidity_sui=D("5000000"),
        sui_price_usd=D("3.50"),
        instant_unstake_buffer_sui=D("0"),
        timestamp_ms=FRESH_TS,
    )
    r_prem = plan_sui_lst_instant_arb(opp_prem_zero_buf, now_ms=SAMPLE_NOW_MS)
    assert r_prem["executable"] is True


def test_lst_falls_back_to_scallop_when_deepbook_liquidity_is_tiny():
    constrained_pools = [
        SuiFlashPoolQuote(FLASH_DEEPBOOK_V3, "db_tiny", "SUI", D("200"), D("0"), "base"),
        SuiFlashPoolQuote(FLASH_SCALLOP, "scallop_deep", "SUI", D("500000"), D("9"), "base"),
    ]
    opp = SuiLstArbOpportunity(
        opportunity_id="fallback_lst",
        lst_symbol="sSUI",
        dex_venue="cetus",
        pool_id="cetus_ssui",
        fair_nav_sui_per_lst=D("1.0600"),
        dex_spot_sui_per_lst=D("1.0480"),  # ~114 bps >> 9 bp Scallop fee
        dex_liquidity_sui=D("3000000"),
        sui_price_usd=D("3.50"),
        timestamp_ms=FRESH_TS,
    )
    res = plan_sui_lst_instant_arb(opp, now_ms=SAMPLE_NOW_MS, flash_pools=constrained_pools)
    assert res["executable"] is True
    assert res["flash_provider"] == FLASH_SCALLOP
    assert res["used_flash_fallback"] is True
    assert res["flash_loan_fee_usd"] > D("0")
    assert res["optimal_borrow_sui"] > D("200")


def test_lst_rejects_aftermath_as_lst_venue_and_handles_aliases():
    with pytest.raises(SuiPtbValidationError) as exc:
        SuiLstArbOpportunity(
            opportunity_id="bad_dex",
            lst_symbol="sSUI",
            dex_venue="aftermath",
            pool_id="af_pool",
            fair_nav_sui_per_lst=D("1.05"),
            dex_spot_sui_per_lst=D("1.04"),
            dex_liquidity_sui=D("100000"),
            sui_price_usd=D("3.5"),
            timestamp_ms=FRESH_TS,
        )
    assert exc.value.reason_code == "DEX_NOT_ENABLED_FOR_LST_ARB"

    aliased = SuiLstArbOpportunity(
        opportunity_id="alias_ok",
        lst_symbol="alphafi_stsui",
        dex_venue="DeepBook V3",
        pool_id="db_stsui",
        fair_nav_sui_per_lst=D("1.05"),
        dex_spot_sui_per_lst=D("1.04"),
        dex_liquidity_sui=D("500000"),
        sui_price_usd=D("3.5"),
        timestamp_ms=FRESH_TS,
    )
    assert aliased.lst_symbol == "stSUI"
    assert aliased.dex_venue == "deepbook_v3"


def test_lst_stale_and_future_timestamps_fail_closed():
    stale_opp = SuiLstArbOpportunity(
        opportunity_id="stale_lst",
        lst_symbol="sSUI",
        dex_venue="cetus",
        pool_id="cetus_ssui",
        fair_nav_sui_per_lst=D("1.06"),
        dex_spot_sui_per_lst=D("1.04"),
        dex_liquidity_sui=D("1000000"),
        sui_price_usd=D("3.50"),
        timestamp_ms=SAMPLE_NOW_MS - 10_000,
    )
    r_stale = plan_sui_lst_instant_arb(stale_opp, now_ms=SAMPLE_NOW_MS, max_age_ms=5_000)
    assert r_stale["executable"] is False
    assert r_stale["reason_code"] == "STALE_TELEMETRY"
    assert r_stale["net_profit_usd"] == D("0")

    future_opp = SuiLstArbOpportunity(
        opportunity_id="future_lst",
        lst_symbol="sSUI",
        dex_venue="cetus",
        pool_id="cetus_ssui",
        fair_nav_sui_per_lst=D("1.06"),
        dex_spot_sui_per_lst=D("1.04"),
        dex_liquidity_sui=D("1000000"),
        sui_price_usd=D("3.50"),
        timestamp_ms=SAMPLE_NOW_MS + 1_000,
    )
    r_fut = plan_sui_lst_instant_arb(future_opp, now_ms=SAMPLE_NOW_MS, max_age_ms=5_000)
    assert r_fut["executable"] is False
    assert r_fut["reason_code"] == "FUTURE_TIMESTAMP"


# ===========================================================================
# 6. Multi-Hop Collateral Unwind Router (1 to 3 hops)
# ===========================================================================


def test_unwind_router_same_asset_zero_hops():
    res = route_collateral_unwind(
        collateral_asset="USDC",
        debt_asset="USDC",
        amount_in_usd=D("10000"),
        pools=_sample_dex_pools(),
    )
    assert res["found"] is True
    assert res["hop_count"] == 0
    assert res["amount_out_usd"] == D("10000")
    assert res["total_dex_fee_usd"] == D("0")
    assert res["total_slippage_usd"] == D("0")


def test_unwind_router_1hop_selects_deeper_lower_impact_pool():
    res = route_collateral_unwind(
        collateral_asset="SUI",
        debt_asset="USDC",
        amount_in_usd=D("50000"),
        pools=_sample_dex_pools(),
    )
    assert res["found"] is True
    assert res["hop_count"] == 1
    # DeepBook V3 has 18M vs Cetus 14M at same 5 bp fee -> DeepBook wins
    assert res["hops"][0]["dex_venue"] == "deepbook_v3"
    assert res["amount_out_usd"] == res["amount_in_usd"] - res["total_dex_fee_usd"] - res["total_slippage_usd"]


def test_unwind_router_2hop_and_3hop_exact_conservation():
    r2 = route_collateral_unwind(
        collateral_asset="wBTC",
        debt_asset="USDC",
        amount_in_usd=D("25000"),
        pools=_sample_dex_pools(),
    )
    assert r2["found"] is True
    assert r2["hop_count"] == 2
    assert r2["amount_out_usd"] == r2["amount_in_usd"] - r2["total_dex_fee_usd"] - r2["total_slippage_usd"]
    assert r2["ptb_commands"][-1].produces_handles == ("working_proceeds_coin",)

    r3 = route_collateral_unwind(
        collateral_asset="DEEP",
        debt_asset="USDC",
        amount_in_usd=D("15000"),
        pools=_sample_dex_pools(),
    )
    assert r3["found"] is True
    assert r3["hop_count"] == 3
    assert [h["dex_venue"] for h in r3["hops"]] == ["aftermath", "cetus", "deepbook_v3"]
    assert r3["amount_out_usd"] == r3["amount_in_usd"] - r3["total_dex_fee_usd"] - r3["total_slippage_usd"]
    assert r3["ptb_commands"][-1].produces_handles == ("working_proceeds_coin",)


def test_unwind_router_rejects_4hop_only_and_disconnected_graphs():
    four_hop_only = [
        SuiDexPoolEdge("p1", "cetus", "A", "B", D("5000000"), D("5")),
        SuiDexPoolEdge("p2", "bluefin", "B", "C", D("5000000"), D("5")),
        SuiDexPoolEdge("p3", "turbos", "C", "D", D("5000000"), D("5")),
        SuiDexPoolEdge("p4", "aftermath", "D", "E", D("5000000"), D("5")),
    ]
    res = route_collateral_unwind(
        collateral_asset="A",
        debt_asset="E",
        amount_in_usd=D("1000"),
        pools=four_hop_only,
        max_hops=3,
    )
    assert res["found"] is False
    assert res["reason_code"] == "NO_UNWIND_ROUTE"

    # Passing max_hops=4 raises validation error
    with pytest.raises(SuiPtbValidationError):
        route_collateral_unwind(
            collateral_asset="A", debt_asset="E", amount_in_usd=D("1000"), pools=four_hop_only, max_hops=4
        )


def test_unwind_router_skips_inactive_pools_and_rejects_100pct_impact():
    pools = [
        SuiDexPoolEdge("dead_pool", "cetus", "SUI", "USDC", D("10000000"), D("5"), is_active=False),
        SuiDexPoolEdge("tiny_pool", "bluefin", "SUI", "USDC", D("1000"), D("5"), is_active=True),
    ]
    res = route_collateral_unwind(
        collateral_asset="SUI",
        debt_asset="USDC",
        amount_in_usd=D("5000"),  # Exceeds tiny pool depth -> impact_frac >= 1 -> infeasible
        pools=pools,
    )
    assert res["found"] is False
    assert res["reason_code"] == "NO_UNWIND_ROUTE"


# ===========================================================================
# 7. Shio SIP-19 Soft-Bundle Auction vs Shared-Object PGA Optimizer
# ===========================================================================


def test_auction_shio_dominates_pga_under_shared_object_contention():
    res = optimize_shio_vs_pga_bid(
        pre_gas_surplus_usd=D("250.00"),
        base_gas_spec=SuiGasSpec(),
        sui_price_usd=D("3.60"),
        auction=SuiAuctionContext(competitor_count=3, competitor_aggressiveness=D("0.65"), shio_available=True),
        min_profit_usd=D("1.00"),
    )
    assert res["viable"] is True
    assert res["selected_channel"] == CHANNEL_SHIO_SIP19
    assert res["shio_candidate"]["revert_gas_loss_usd"] == D("0")
    assert res["pga_candidate"]["revert_gas_loss_usd"] > D("0")
    assert res["shio_candidate"]["expected_net_ev_usd"] > res["pga_candidate"]["expected_net_ev_usd"]
    assert res["realized_net_profit_usd"] >= D("1.00")


def test_auction_pga_dominates_shio_when_uncontested_with_min_shio_tip():
    res = optimize_shio_vs_pga_bid(
        pre_gas_surplus_usd=D("25.00"),
        base_gas_spec=SuiGasSpec(),
        sui_price_usd=D("3.60"),
        auction=SuiAuctionContext(competitor_count=0, shio_available=True, shio_min_bid_usd=D("0.20")),
        min_profit_usd=D("0.50"),
    )
    assert res["viable"] is True
    assert res["selected_channel"] == CHANNEL_SHARED_OBJECT_PGA
    assert res["shio_bid_usd"] == D("0")
    assert res["pga_priority_gas_price_mist"] == 0
    assert res["win_probability"] == D("1")


def test_auction_pga_fallback_when_shio_unavailable_computes_priority_mist():
    res = optimize_shio_vs_pga_bid(
        pre_gas_surplus_usd=D("180.00"),
        base_gas_spec=SuiGasSpec(computation_units=4_000, reference_gas_price_mist=750),
        sui_price_usd=D("3.60"),
        auction=SuiAuctionContext(competitor_count=2, shio_available=False),
        min_profit_usd=D("1.00"),
    )
    assert res["viable"] is True
    assert res["selected_channel"] == CHANNEL_SHARED_OBJECT_PGA
    assert res["shio_bid_usd"] == D("0")
    assert res["pga_priority_gas_price_mist"] > 0
    assert res["effective_gas_usd"] > res["base_gas_usd"]


def test_auction_shio_tullock_bid_is_strict_global_optimum():
    s_gross = D("400.00")
    g_spec = SuiGasSpec()
    sui_px = D("3.60")
    ctx = SuiAuctionContext(competitor_count=3, competitor_aggressiveness=D("0.60"), shio_min_bid_usd=D("0.01"))
    opt = optimize_shio_vs_pga_bid(
        pre_gas_surplus_usd=s_gross, base_gas_spec=g_spec, sui_price_usd=sui_px, auction=ctx
    )
    b_star = opt["shio_bid_usd"]
    ev_star = opt["shio_candidate"]["expected_net_ev_usd"]

    for delta in (D("-5.00"), D("5.00")):
        pert = optimize_shio_vs_pga_bid(
            pre_gas_surplus_usd=s_gross,
            base_gas_spec=g_spec,
            sui_price_usd=sui_px,
            auction=SuiAuctionContext(
                competitor_count=3,
                competitor_aggressiveness=D("0.60"),
                shio_min_bid_usd=D("0.01"),
                fixed_shio_bid_usd=b_star + delta,
            ),
        )
        assert ev_star > pert["shio_candidate"]["expected_net_ev_usd"]


def test_auction_higher_competition_increases_bid_and_lowers_ev():
    low = optimize_shio_vs_pga_bid(
        pre_gas_surplus_usd=D("300"),
        base_gas_spec=SuiGasSpec(),
        sui_price_usd=D("3.50"),
        auction=SuiAuctionContext(competitor_count=1),
    )
    high = optimize_shio_vs_pga_bid(
        pre_gas_surplus_usd=D("300"),
        base_gas_spec=SuiGasSpec(),
        sui_price_usd=D("3.50"),
        auction=SuiAuctionContext(competitor_count=10),
    )
    assert high["shio_bid_usd"] > low["shio_bid_usd"]
    assert high["expected_net_ev_usd"] < low["expected_net_ev_usd"]


def test_auction_fails_closed_below_min_profit_and_on_invalid_context():
    res = optimize_shio_vs_pga_bid(
        pre_gas_surplus_usd=D("0.20"),
        base_gas_spec=SuiGasSpec(),
        sui_price_usd=D("3.50"),
        min_profit_usd=D("1.00"),
    )
    assert res["viable"] is False
    assert res["reason_code"] == "INSUFFICIENT_PRE_BID_SURPLUS"

    with pytest.raises(SuiPtbValidationError):
        SuiAuctionContext(shio_max_bid_share=D("1.0"))
    with pytest.raises(SuiPtbValidationError):
        SuiAuctionContext(competitor_count=-1)


# ===========================================================================
# 8. 5-Protocol Sui Lending & CDP Liquidations + Bucket V2 USDB Arb
# ===========================================================================


def test_liquidation_current_50pct_cf_and_deep_100pct_cf():
    opp_std = SuiLiquidationOpportunity(
        opportunity_id="cur_std",
        protocol="current",
        collateral_asset="SUI",
        debt_asset="USDC",
        debt_asset_price_usd=D("1.00"),
        health_factor=D("0.96"),
        collateral_value_usd=D("88000"),
        debt_value_usd=D("72000"),
        sui_price_usd=D("3.60"),
        timestamp_ms=FRESH_TS,
    )
    r_std = plan_sui_liquidation_ptb(opp_std, now_ms=SAMPLE_NOW_MS, dex_pools=_sample_dex_pools())
    assert r_std["executable"] is True
    assert r_std["close_factor"] == D("0.50")
    assert r_std["repay_debt_usd"] == D("36000")
    assert r_std["flash_provider"] == FLASH_DEEPBOOK_V3
    assert r_std["gross_profit_usd"] - r_std["total_fees_usd"] - r_std["gas_usd"] - r_std["shio_bid_usd"] == r_std["net_profit_usd"]

    opp_deep = SuiLiquidationOpportunity(
        opportunity_id="cur_deep",
        protocol="current",
        collateral_asset="SUI",
        debt_asset="USDC",
        debt_asset_price_usd=D("1.00"),
        health_factor=D("0.90"),
        collateral_value_usd=D("88000"),
        debt_value_usd=D("72000"),
        sui_price_usd=D("3.60"),
        timestamp_ms=FRESH_TS,
    )
    r_deep = plan_sui_liquidation_ptb(opp_deep, now_ms=SAMPLE_NOW_MS, dex_pools=_sample_dex_pools())
    assert r_deep["executable"] is True
    assert r_deep["close_factor"] == D("1.00")
    assert r_deep["repay_debt_usd"] == D("72000")


def test_liquidation_suilend_exact_20pct_cf_and_5pct_bonus():
    opp = SuiLiquidationOpportunity(
        opportunity_id="suilend_01",
        protocol="suilend",
        collateral_asset="wBTC",
        debt_asset="USDC",
        debt_asset_price_usd=D("1.00"),
        health_factor=D("0.97"),
        collateral_value_usd=D("145000"),
        debt_value_usd=D("120000"),
        sui_price_usd=D("3.60"),
        timestamp_ms=FRESH_TS,
    )
    res = plan_sui_liquidation_ptb(opp, now_ms=SAMPLE_NOW_MS, dex_pools=_sample_dex_pools())
    assert res["executable"] is True
    assert res["protocol"] == "suilend"
    assert res["close_factor"] == D("0.20")
    assert res["liquidation_bonus_bps"] == D("500")
    assert res["repay_debt_usd"] == D("24000")
    assert res["protocol_gross_bonus_usd"] == D("1200")
    assert res["treasury_bonus_cut_usd"] == D("0")
    assert res["gross_profit_usd"] == D("1200")
    assert res["unwind_route"]["hop_count"] == 2
    assert res["gross_profit_usd"] - res["total_fees_usd"] - res["gas_usd"] - res["shio_bid_usd"] == res["net_profit_usd"]


def test_liquidation_navi_exact_35pct_cf_and_treasury_bonus_split():
    opp = SuiLiquidationOpportunity(
        opportunity_id="navi_01",
        protocol="navi",
        collateral_asset="DEEP",
        debt_asset="USDC",
        debt_asset_price_usd=D("1.00"),
        health_factor=D("0.96"),
        collateral_value_usd=D("64000"),
        debt_value_usd=D("52000"),
        sui_price_usd=D("3.60"),
        timestamp_ms=FRESH_TS,
    )
    res = plan_sui_liquidation_ptb(opp, now_ms=SAMPLE_NOW_MS, dex_pools=_sample_dex_pools())
    assert res["executable"] is True
    assert res["protocol"] == "navi"
    assert res["close_factor"] == D("0.35")
    assert res["repay_debt_usd"] == D("18200")
    assert res["protocol_gross_bonus_usd"] == D("910")
    assert res["treasury_bonus_split_share"] == D("0.30")
    assert res["treasury_bonus_cut_usd"] == D("273")
    assert res["gross_profit_usd"] == D("637")
    assert res["protocol_gross_bonus_usd"] - res["treasury_bonus_cut_usd"] == res["gross_profit_usd"]
    assert res["unwind_route"]["hop_count"] == 3
    assert res["gross_profit_usd"] - res["total_fees_usd"] - res["gas_usd"] - res["shio_bid_usd"] == res["net_profit_usd"]


def test_liquidation_fluid_sui_tick_batch_filters_safe_ticks_and_merges():
    ticks = (
        FluidTickSpec("tick_a", D("0.94"), D("22000"), D("18500"), 4),
        FluidTickSpec("tick_b", D("0.97"), D("19000"), D("15500"), 3),
        FluidTickSpec("tick_safe", D("1.05"), D("14000"), D("12000"), 2),
    )
    opp = SuiLiquidationOpportunity(
        opportunity_id="fluid_batch",
        protocol="fluid_sui",
        collateral_asset="SUI",
        debt_asset="USDC",
        debt_asset_price_usd=D("1.00"),
        health_factor=D("0.94"),
        collateral_value_usd=D("55000"),
        debt_value_usd=D("46000"),
        sui_price_usd=D("3.60"),
        ticks=ticks,
        timestamp_ms=FRESH_TS,
    )
    res = plan_sui_liquidation_ptb(opp, now_ms=SAMPLE_NOW_MS, dex_pools=_sample_dex_pools())
    assert res["executable"] is True
    assert res["execution_mode_detail"] == "fluid_tick_batch"
    assert res["ticks_liquidated"] == 2  # tick_safe excluded!
    assert res["repay_debt_usd"] == D("34000")  # 18500 + 15500
    cmd_fns = [c["function"] for c in res["ptb_plan"]["commands"]]
    assert cmd_fns.count("liquidate_tick_batch") == 2
    assert "MergeCoins" in cmd_fns
    assert res["ptb_plan"]["hot_potato_verification"]["valid"] is True


def test_liquidation_fluid_sui_over_1024_ticks_fails_closed():
    huge_ticks = tuple(
        FluidTickSpec(f"t_{i}", D("0.95"), D("120"), D("100"), 1) for i in range(1022)
    )
    opp = SuiLiquidationOpportunity(
        opportunity_id="fluid_huge",
        protocol="fluid_sui",
        collateral_asset="SUI",
        debt_asset="USDC",
        debt_asset_price_usd=D("1.00"),
        health_factor=D("0.95"),
        collateral_value_usd=D("122640"),
        debt_value_usd=D("102200"),
        sui_price_usd=D("3.60"),
        ticks=huge_ticks,
        per_tick_computation_units=50,
        timestamp_ms=FRESH_TS,
    )
    res = plan_sui_liquidation_ptb(opp, now_ms=SAMPLE_NOW_MS, dex_pools=_sample_dex_pools())
    assert res["executable"] is False
    assert res["reason_code"] == "PTB_COMMAND_LIMIT_EXCEEDED"


def test_liquidation_bucket_v2_direct_and_stability_pool_modes():
    # Direct CDP liquidation (USDB flash borrow -> liquidate -> SUI -> USDC -> USDB)
    opp_direct = SuiLiquidationOpportunity(
        opportunity_id="bucket_direct",
        protocol="bucket_v2",
        collateral_asset="SUI",
        debt_asset="USDB",
        debt_asset_price_usd=D("1.00"),
        health_factor=D("0.93"),
        collateral_value_usd=D("42000"),
        debt_value_usd=D("35000"),
        sui_price_usd=D("3.60"),
        bucket_mode=BUCKET_MODE_DIRECT,
        timestamp_ms=FRESH_TS,
    )
    r_dir = plan_sui_liquidation_ptb(opp_direct, now_ms=SAMPLE_NOW_MS, dex_pools=_sample_dex_pools())
    assert r_dir["executable"] is True
    assert r_dir["execution_mode_detail"] == "bucket_direct_cdp_liquidation"
    assert r_dir["flash_provider"] == FLASH_DEEPBOOK_V3
    assert r_dir["unwind_route"]["hop_count"] == 2
    assert r_dir["net_profit_usd"] > D("0")

    # Stability Pool liquidation (zero flash loan!)
    opp_sp = SuiLiquidationOpportunity(
        opportunity_id="bucket_sp",
        protocol="bucket_v2",
        collateral_asset="SUI",
        debt_asset="USDB",
        debt_asset_price_usd=D("1.00"),
        health_factor=D("0.95"),
        collateral_value_usd=D("30000"),
        debt_value_usd=D("25000"),
        sui_price_usd=D("3.60"),
        bucket_mode=BUCKET_MODE_STABILITY_POOL,
        stability_pool_usdb=D("200000"),
        sp_gas_compensation_usd=D("8.00"),
        sp_keeper_bonus_bps=D("50"),
        timestamp_ms=FRESH_TS,
    )
    r_sp = plan_sui_liquidation_ptb(opp_sp, now_ms=SAMPLE_NOW_MS, dex_pools=_sample_dex_pools())
    assert r_sp["executable"] is True
    assert r_sp["execution_mode_detail"] == "bucket_stability_pool"
    assert r_sp["flash_provider"] is None
    assert r_sp["ptb_plan"]["uses_flash_loan"] is False
    assert r_sp["gross_profit_usd"] == D("8.00") + D("25000") * D("50") / D("10000")
    assert r_sp["gross_profit_usd"] - r_sp["total_fees_usd"] - r_sp["gas_usd"] - r_sp["shio_bid_usd"] == r_sp["net_profit_usd"]

    # Explicit Stability Pool with empty tank fails closed
    opp_sp_empty = SuiLiquidationOpportunity(
        opportunity_id="bucket_sp_empty",
        protocol="bucket_v2",
        collateral_asset="SUI",
        debt_asset="USDB",
        debt_asset_price_usd=D("1.00"),
        health_factor=D("0.95"),
        collateral_value_usd=D("30000"),
        debt_value_usd=D("25000"),
        sui_price_usd=D("3.60"),
        bucket_mode=BUCKET_MODE_STABILITY_POOL,
        stability_pool_usdb=D("0"),
        timestamp_ms=FRESH_TS,
    )
    r_empty = plan_sui_liquidation_ptb(opp_sp_empty, now_ms=SAMPLE_NOW_MS, dex_pools=_sample_dex_pools())
    assert r_empty["executable"] is False
    assert r_empty["reason_code"] == "INSUFFICIENT_STABILITY_POOL"

    # Auto mode with empty tank falls back seamlessly to direct CDP liquidation
    opp_auto = SuiLiquidationOpportunity(
        opportunity_id="bucket_auto_fb",
        protocol="bucket_v2",
        collateral_asset="SUI",
        debt_asset="USDB",
        debt_asset_price_usd=D("1.00"),
        health_factor=D("0.95"),
        collateral_value_usd=D("30000"),
        debt_value_usd=D("25000"),
        sui_price_usd=D("3.60"),
        bucket_mode=BUCKET_MODE_AUTO,
        stability_pool_usdb=D("0"),
        timestamp_ms=FRESH_TS,
    )
    r_auto = plan_sui_liquidation_ptb(opp_auto, now_ms=SAMPLE_NOW_MS, dex_pools=_sample_dex_pools())
    assert r_auto["executable"] is True
    assert r_auto["execution_mode_detail"] == "bucket_direct_cdp_liquidation"


def test_bucket_v2_usdb_psm_two_way_and_cdp_redemption_arb():
    # 1. Discount PSM Redeem (USDB < $1)
    disc_psm = BucketUsdbArbOpportunity(
        opportunity_id="usdb_disc_psm",
        dex_venue="cetus",
        pool_id="cetus_usdb_usdc",
        usdb_dex_price_usd=D("0.9940"),
        dex_liquidity_usd=D("4800000"),
        sui_price_usd=D("3.60"),
        mode=USDB_MODE_PSM,
        timestamp_ms=FRESH_TS,
    )
    r1 = plan_bucket_v2_usdb_arb(disc_psm, now_ms=SAMPLE_NOW_MS, flash_pools=_sample_flash_pools())
    assert r1["executable"] is True
    assert r1["selected_mechanism"] == "bucket_v2_psm_redeem"
    assert r1["flash_provider"] == FLASH_DEEPBOOK_V3
    assert r1["gross_profit_usd"] - r1["total_fees_usd"] - r1["gas_usd"] - r1["shio_bid_usd"] == r1["net_profit_usd"]

    # 2. Premium PSM Mint & Sell (USDB > $1)
    prem_psm = BucketUsdbArbOpportunity(
        opportunity_id="usdb_prem_psm",
        dex_venue="cetus",
        pool_id="cetus_usdb_usdc",
        usdb_dex_price_usd=D("1.0045"),
        dex_liquidity_usd=D("4800000"),
        sui_price_usd=D("3.60"),
        mode=USDB_MODE_PSM,
        timestamp_ms=FRESH_TS,
    )
    r2 = plan_bucket_v2_usdb_arb(prem_psm, now_ms=SAMPLE_NOW_MS, flash_pools=_sample_flash_pools())
    assert r2["executable"] is True
    assert r2["selected_mechanism"] == "bucket_v2_psm_mint"
    assert r2["net_profit_usd"] > D("0")

    # 3. Deep USDB depeg triggers CDP Redemption arb when PSM reserve depleted
    disc_red = BucketUsdbArbOpportunity(
        opportunity_id="usdb_disc_redemption",
        dex_venue="cetus",
        pool_id="cetus_usdb_usdc",
        usdb_dex_price_usd=D("0.9850"),  # 150 bps discount clears 50+10+15+5 = 80 bps cost
        dex_liquidity_usd=D("4000000"),
        sui_price_usd=D("3.60"),
        psm_usdc_reserve_usd=D("0"),
        timestamp_ms=FRESH_TS,
    )
    r3 = plan_bucket_v2_usdb_arb(disc_red, now_ms=SAMPLE_NOW_MS, flash_pools=_sample_flash_pools())
    assert r3["executable"] is True
    assert r3["selected_mechanism"] == "bucket_v2_cdp_redemption"
    assert any(c["function"] == "redeem_usdb_for_collateral" for c in r3["ptb_plan"]["commands"])

    # 4. Redemption mode rejected when USDB trades above peg
    bad_red = BucketUsdbArbOpportunity(
        opportunity_id="usdb_prem_red_bad",
        dex_venue="cetus",
        pool_id="cetus_usdb_usdc",
        usdb_dex_price_usd=D("1.0100"),
        dex_liquidity_usd=D("4000000"),
        sui_price_usd=D("3.60"),
        mode=USDB_MODE_REDEMPTION,
        timestamp_ms=FRESH_TS,
    )
    r4 = plan_bucket_v2_usdb_arb(bad_red, now_ms=SAMPLE_NOW_MS)
    assert r4["executable"] is False
    assert r4["reason_code"] == "REDEMPTION_REQUIRES_USDB_DISCOUNT"

    # 5. Inside fee band skipped cleanly
    in_band = BucketUsdbArbOpportunity(
        opportunity_id="usdb_in_band",
        dex_venue="cetus",
        pool_id="cetus_usdb_usdc",
        usdb_dex_price_usd=D("0.9995"),
        dex_liquidity_usd=D("4000000"),
        sui_price_usd=D("3.60"),
        timestamp_ms=FRESH_TS,
    )
    r5 = plan_bucket_v2_usdb_arb(in_band, now_ms=SAMPLE_NOW_MS)
    assert r5["executable"] is False
    assert r5["reason_code"] == "INSIDE_FEE_BAND"


def test_liquidation_skips_healthy_position_and_uses_fallback_flash_when_needed():
    safe = SuiLiquidationOpportunity(
        opportunity_id="safe_pos",
        protocol="suilend",
        collateral_asset="SUI",
        debt_asset="USDC",
        debt_asset_price_usd=D("1.00"),
        health_factor=D("1.05"),
        collateral_value_usd=D("100000"),
        debt_value_usd=D("50000"),
        sui_price_usd=D("3.60"),
        timestamp_ms=FRESH_TS,
    )
    r_safe = plan_sui_liquidation_ptb(safe, now_ms=SAMPLE_NOW_MS, dex_pools=_sample_dex_pools())
    assert r_safe["executable"] is False
    assert r_safe["reason_code"] == "HEALTH_FACTOR_SAFE"

    # DeepBook USDC pool smaller than repay -> falls back to Scallop
    small_db = [
        SuiFlashPoolQuote(FLASH_DEEPBOOK_V3, "db_small", "USDC", D("1000"), D("0"), "quote"),
        SuiFlashPoolQuote(FLASH_SCALLOP, "scallop_big", "USDC", D("500000"), D("9"), "base"),
    ]
    liq = SuiLiquidationOpportunity(
        opportunity_id="fb_liq",
        protocol="current",
        collateral_asset="SUI",
        debt_asset="USDC",
        debt_asset_price_usd=D("1.00"),
        health_factor=D("0.96"),
        collateral_value_usd=D("60000"),
        debt_value_usd=D("50000"),
        sui_price_usd=D("3.60"),
        timestamp_ms=FRESH_TS,
    )
    r_fb = plan_sui_liquidation_ptb(liq, now_ms=SAMPLE_NOW_MS, dex_pools=_sample_dex_pools(), flash_pools=small_db)
    assert r_fb["executable"] is True
    assert r_fb["flash_provider"] == FLASH_SCALLOP
    assert r_fb["used_flash_fallback"] is True
    assert r_fb["flash_loan_fee_usd"] > D("0")


def test_liquidation_caps_seizure_on_undercollateralized_bad_debt():
    opp = SuiLiquidationOpportunity(
        opportunity_id="bad_debt_cap",
        protocol="current",
        collateral_asset="SUI",
        debt_asset="USDC",
        debt_asset_price_usd=D("1.00"),
        health_factor=D("0.85"),
        collateral_value_usd=D("21000"),  # Only $21k collateral vs $50k debt!
        debt_value_usd=D("50000"),
        sui_price_usd=D("3.60"),
        timestamp_ms=FRESH_TS,
    )
    res = plan_sui_liquidation_ptb(opp, now_ms=SAMPLE_NOW_MS, dex_pools=_sample_dex_pools())
    assert res["executable"] is True
    assert res["seized_collateral_total_usd"] <= D("21000")
    assert res["repay_debt_usd"] == D("20000")  # 20000 * 1.05 = 21000 exact cap!


def test_liquidation_stale_timestamp_fails_closed():
    opp = SuiLiquidationOpportunity(
        opportunity_id="stale_liq",
        protocol="suilend",
        collateral_asset="SUI",
        debt_asset="USDC",
        debt_asset_price_usd=D("1.00"),
        health_factor=D("0.95"),
        collateral_value_usd=D("60000"),
        debt_value_usd=D("50000"),
        sui_price_usd=D("3.60"),
        timestamp_ms=SAMPLE_NOW_MS - 12_000,
    )
    res = plan_sui_liquidation_ptb(opp, now_ms=SAMPLE_NOW_MS, dex_pools=_sample_dex_pools(), max_age_ms=5_000)
    assert res["executable"] is False
    assert res["reason_code"] == "STALE_TELEMETRY"


# ===========================================================================
# 9. Full Suite Evaluator, Tamper-Evident Seal, Fail-Closed, Causality & CLI
# ===========================================================================


def test_evaluate_sui_ptb_suite_offline_sample_full_coverage_and_conservation():
    snap = build_offline_sample_snapshot(SAMPLE_NOW_MS)
    report = evaluate_sui_ptb_suite(snap, SAMPLE_NOW_MS)

    assert report["schema"] == SCHEMA
    assert report["paper_shadow_only"] is True
    assert report["live_order_capable"] is False
    assert report["contracts_deployed_required"] == 0
    assert report["status"] == "OK"
    assert verify_sui_ptb_report(report) is True

    summary = report["summary"]
    assert set(summary["lsts_covered"]) == {"sSUI", "haSUI", "stSUI"}
    assert set(summary["protocols_covered"]) == {"current", "suilend", "navi", "fluid_sui", "bucket_v2"}
    assert summary["lst_executable_count"] == 3
    assert summary["liquidation_executable_count"] == 6
    assert summary["bucket_usdb_executable_count"] == 2
    assert summary["executable_count"] == 11
    assert summary["skipped_count"] == 1  # Inside-fee-band LST arb
    assert summary["shio_sip19_channel_plans"] >= 1
    assert summary["shared_object_pga_channel_plans"] >= 1
    assert summary["all_hot_potato_invariants_valid"] is True
    assert summary["max_ptb_commands_used"] <= SUI_PTB_MAX_COMMANDS
    assert summary["pnl_conservation_exact"] is True

    # Verify exact zero-ULP PnL conservation from serialized Decimal strings
    g = D(summary["total_gross_profit_usd"])
    f = D(summary["total_fees_usd"])
    gas = D(summary["total_gas_usd"])
    bid = D(summary["total_shio_bid_usd"])
    net = D(summary["total_net_profit_usd"])
    assert g - f - gas - bid == net
    assert net > D("0")


def test_verify_sui_ptb_report_catches_tampering():
    report = evaluate_sui_ptb_suite(build_offline_sample_snapshot(SAMPLE_NOW_MS), SAMPLE_NOW_MS)
    assert verify_sui_ptb_report(report) is True

    # Tamper net profit
    t1 = copy.deepcopy(report)
    t1["summary"]["total_net_profit_usd"] = "9999999"
    assert verify_sui_ptb_report(t1) is False

    # Tamper contracts_deployed_required
    t2 = copy.deepcopy(report)
    t2["contracts_deployed_required"] = 1
    assert verify_sui_ptb_report(t2) is False

    # Tamper live_order_capable
    t3 = copy.deepcopy(report)
    t3["live_order_capable"] = True
    assert verify_sui_ptb_report(t3) is False

    # Tamper plan_sha256
    t4 = copy.deepcopy(report)
    t4["plan_sha256"] = "0" * 64
    assert verify_sui_ptb_report(t4) is False

    # Non-mapping input
    assert verify_sui_ptb_report("not_a_dict") is False  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_px", [D("NaN"), D("sNaN"), D("Infinity"), D("-Infinity"), D("-3.5"), D("0"), True])
def test_suite_fails_closed_on_invalid_snapshot_sui_price(bad_px):
    snap = build_offline_sample_snapshot(SAMPLE_NOW_MS)
    snap["sui_price_usd"] = bad_px
    report = evaluate_sui_ptb_suite(snap, SAMPLE_NOW_MS)
    assert report["status"] == "FAIL_CLOSED"
    assert report["summary"]["executable_count"] == 0
    assert D(report["summary"]["total_net_profit_usd"]) == D("0")
    assert len(report["fail_closed_reasons"]) >= 1
    assert verify_sui_ptb_report(report) is True


def test_suite_fails_closed_on_stale_and_future_snapshot_timestamps():
    snap_stale = build_offline_sample_snapshot(SAMPLE_NOW_MS)
    snap_stale["snapshot_ts_ms"] = SAMPLE_NOW_MS - 30_000
    r_stale = evaluate_sui_ptb_suite(snap_stale, SAMPLE_NOW_MS, max_age_ms=5_000)
    assert r_stale["status"] == "FAIL_CLOSED"
    assert "SNAPSHOT_STALE_TELEMETRY" in r_stale["fail_closed_reasons"]
    assert r_stale["summary"]["executable_count"] == 0

    snap_future = build_offline_sample_snapshot(SAMPLE_NOW_MS)
    snap_future["snapshot_ts_ms"] = SAMPLE_NOW_MS + 10_000
    r_fut = evaluate_sui_ptb_suite(snap_future, SAMPLE_NOW_MS, max_age_ms=5_000)
    assert r_fut["status"] == "FAIL_CLOSED"
    assert "SNAPSHOT_FUTURE_TIMESTAMP" in r_fut["fail_closed_reasons"]
    assert r_fut["summary"]["executable_count"] == 0


def test_suite_degrades_safely_and_quarantines_nan_opportunity():
    snap = build_offline_sample_snapshot(SAMPLE_NOW_MS)
    snap["lst_opportunities"].append({
        "opportunity_id": "corrupt_nan_lst",
        "lst_symbol": "sSUI",
        "dex_venue": "cetus",
        "pool_id": "cetus_corrupt",
        "fair_nav_sui_per_lst": D("NaN"),
        "dex_spot_sui_per_lst": D("1.04"),
        "dex_liquidity_sui": D("100000"),
        "timestamp_ms": FRESH_TS,
    })
    report = evaluate_sui_ptb_suite(snap, SAMPLE_NOW_MS)
    assert report["status"] == "DEGRADED"
    assert report["summary"]["rejected_count"] == 1
    assert report["rejected_items"][0]["item_id"] == "corrupt_nan_lst"
    assert report["rejected_items"][0]["reason_code"] == "NON_FINITE_DECIMAL"
    assert verify_sui_ptb_report(report) is True


def test_prove_causality_passes_all_5_counterfactuals():
    timeline = build_offline_sample_timeline(SAMPLE_NOW_MS)
    proof = prove_causality(timeline, seed=42)
    assert proof["passed"] is True
    assert proof["offending_index"] is None
    assert proof["cuts_checked"] == len(timeline) - 1
    assert proof["perturbations_checked"] == ("truncate", "shuffle", "reverse", "negate", "perturb")
    assert all(len(h) == 64 for h in proof["prefix_sha256"].values())

    # Deterministic re-run produces identical prefix_sha256 hashes
    proof2 = prove_causality(timeline, seed=42)
    assert proof2["prefix_sha256"] == proof["prefix_sha256"]


def test_prove_causality_negative_control_catches_future_lookahead():
    timeline = build_offline_sample_timeline(SAMPLE_NOW_MS)

    def leaky_signal(frames):
        # Deliberate lookahead bug: frame t peeks at total number of frames & last frame's sui_price_usd!
        tail_px = str(frames[-1]["snapshot"]["sui_price_usd"]) if frames else "0"
        return [f"{i}:{len(frames)}:{tail_px}" for i in range(len(frames))]

    proof = prove_causality(timeline, cuts=[2, 4], seed=7, fn=leaky_signal)
    assert proof["passed"] is False
    assert proof["offending_index"] == 0
    assert proof["cut"] == 2
    assert proof["perturbation"] == "truncate"


def test_cli_offline_sample_writes_atomic_host_path_free_verified_json(tmp_path, capsys):
    out_file = tmp_path / "nested" / "sui_ptb_engine.json"
    rc = main(["--offline-sample", "--out", str(out_file), "--now-ms", str(SAMPLE_NOW_MS)])
    assert rc == 0
    assert out_file.is_file()

    # Check stdout is valid JSON and completely free of host paths
    stdout_text = capsys.readouterr().out.strip()
    assert str(tmp_path) not in stdout_text
    assert "C:\\" not in stdout_text and "/Users/" not in stdout_text and "/home/" not in stdout_text
    stdout_obj = json.loads(stdout_text)
    assert stdout_obj["out_file"] == "sui_ptb_engine.json"
    assert stdout_obj["contracts_deployed_required"] == 0

    # Check persisted file round-trip integrity & host-path freedom
    raw_file = out_file.read_text(encoding="utf-8")
    assert str(tmp_path) not in raw_file
    assert "C:\\" not in raw_file and "/Users/" not in raw_file and "/home/" not in raw_file
    loaded = json.loads(raw_file)
    assert loaded["plan_sha256"] == stdout_obj["plan_sha256"]
    assert verify_sui_ptb_report(loaded) is True

    # No stray temp files left behind
    siblings = list(out_file.parent.iterdir())
    assert siblings == [out_file]


def test_non_mapping_snapshot_and_short_timeline_fail_closed():
    with pytest.raises(SuiPtbValidationError):
        evaluate_sui_ptb_suite(["not_a_mapping"], SAMPLE_NOW_MS)  # type: ignore[arg-type]
    with pytest.raises(SuiPtbValidationError):
        prove_causality([{"now_ms": SAMPLE_NOW_MS, "snapshot": build_offline_sample_snapshot(SAMPLE_NOW_MS)}])
