"""Comprehensive offline test suite for apex/felix_cdp_liquidation_watcher.py (Wave 13-B)."""
from __future__ import annotations

import ast
import json
import re
from copy import deepcopy
from decimal import Decimal
from pathlib import Path

import pytest

import apex.felix_cdp_liquidation_watcher as fcw
from apex.felix_cdp_liquidation_watcher import (
    COMPETITION_ATOM,
    COMPETITION_PUBLIC_TAIL,
    DEFAULT_BRANCH_SPECS,
    DEFAULT_COLL_GAS_COMP_RATE,
    DEFAULT_SHOCK_RUNGS_PCT,
    EXECUTION_MODE,
    FELIX_MAINNET_GAS_COMP_FEUSD,
    FLASH_LOAN_REQUIRED,
    GWEI_TO_HYPE,
    HYPEREVM_SMALL_BLOCK_GAS_CEILING,
    LIQUITY_STANDARD_GAS_COMP_FEUSD,
    LIQUITY_V2_STANDARD_BRANCH_SPECS,
    LIVE_ORDER_CAPABLE,
    PAPER_SHADOW_ONLY,
    PRIORITY_NET_EV_DESC,
    PRIORITY_WORST_ICR_FIRST,
    SAMPLE_NOW_MS,
    SCHEMA,
    SUPPORTED_BRANCHES,
    THREE_PLANE_ISOLATED,
    ZERO_CAPITAL_REQUIRED,
    BranchSpec,
    GasContext,
    OraclePrice,
    ThreePlaneIsolationError,
    TrovePosition,
    WatcherConfig,
    build_offline_watcher_report,
    default_branch_specs,
    evaluate_felix_cdps,
    felix_cdp_digest_series,
    main,
    mask_addresses,
    prove_causality,
    sample_causal_frames,
    sample_felix_cdp_book,
    simulate_liquidation_cliff_ladder,
    verify_cliff_ladder,
    verify_felix_cdp_plan,
    verify_felix_cdp_report,
)
from apex.replay_harness import prove_causality as harness_prove_causality

D = Decimal
NOW = SAMPLE_NOW_MS
ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "apex" / "felix_cdp_liquidation_watcher.py"


def _std_prices(
    now_ms: int = NOW,
    *,
    whype: str = "60",
    khype: str = "62",
    ubtc: str = "90000",
    ueth: str = "3000",
    feusd: str | None = "1",
    age_ms: int = 500,
) -> dict[str, OraclePrice]:
    ts = now_ms - age_ms
    out: dict[str, OraclePrice] = {
        "WHYPE": OraclePrice("WHYPE", D(whype), ts),
        "kHYPE": OraclePrice("kHYPE", D(khype), ts),
        "UBTC": OraclePrice("UBTC", D(ubtc), ts),
        "UETH": OraclePrice("UETH", D(ueth), ts),
    }
    if feusd is not None:
        out["feUSD"] = OraclePrice("feUSD", D(feusd), ts)
    return out


def _std_gas(
    now_ms: int = NOW,
    *,
    base_fee_gwei: str = "0.1",
    hype_price_usd: str = "60",
    public_tail_priority_gwei: str = "50",
    atom_priority_gwei_min: str = "3500",
    atom_priority_gwei_max: str = "4300",
    atom_priority_gwei: str | None = None,
    block_gas_limit: int = HYPEREVM_SMALL_BLOCK_GAS_CEILING,
    using_big_blocks: bool = False,
    age_ms: int = 400,
) -> GasContext:
    return GasContext(
        base_fee_gwei=D(base_fee_gwei),
        hype_price_usd=D(hype_price_usd),
        timestamp_ms=now_ms - age_ms,
        now_ms=now_ms,
        public_tail_priority_gwei=D(public_tail_priority_gwei),
        atom_priority_gwei_min=D(atom_priority_gwei_min),
        atom_priority_gwei_max=D(atom_priority_gwei_max),
        atom_priority_gwei=D(atom_priority_gwei) if atom_priority_gwei is not None else None,
        block_gas_limit=block_gas_limit,
        using_big_blocks=using_big_blocks,
    )


def _trove(
    tid: str,
    branch: str,
    coll: str,
    debt: str,
    *,
    now_ms: int = NOW,
    age_ms: int = 1_000,
    rate_bps: str = "400",
    owner_label: str = "",
) -> TrovePosition:
    return TrovePosition(
        trove_id=tid,
        branch=branch,
        collateral_qty=D(coll),
        debt_feusd=D(debt),
        timestamp_ms=now_ms - age_ms,
        annual_interest_rate_bps=D(rate_bps),
        owner_label=owner_label,
    )


# ===========================================================================
# 1. Lane A Flags, AST Purity & Zero-Live-Import Boundary
# ===========================================================================


def test_module_level_paper_shadow_and_zero_capital_flags():
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert THREE_PLANE_ISOLATED is True
    assert ZERO_CAPITAL_REQUIRED is True
    assert FLASH_LOAN_REQUIRED is False
    assert SCHEMA == "apex.felix_cdp_liquidation_watcher.v1"


def test_ast_zero_live_wallet_network_or_wallclock_imports():
    src = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(MODULE_PATH))

    forbidden_modules = {
        "apex.live", "eth_account", "web3", "ccxt", "hyperliquid", "solana",
        "solders", "ecdsa", "eth_keys", "coincurve", "nacl", "keyring",
        "requests", "urllib", "http", "socket", "subprocess", "time", "datetime",
    }
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            imported.add(node.module.split(".")[0])

    for bad in forbidden_modules:
        assert not any(m == bad or m.startswith(bad + ".") for m in imported), f"Forbidden import: {bad}"


def test_ast_zero_eval_exec_or_signing_primitives():
    src = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(MODULE_PATH))

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                assert node.func.id not in {"eval", "exec", "__import__"}
            elif isinstance(node.func, ast.Attribute):
                assert node.func.attr not in {"sign_transaction", "sign_message", "from_key", "system", "popen"}

    assert not re.search(r"\b0x[0-9a-fA-F]{64}\b", src)
    assert not re.search(r"\b(?:HL_MAINNET_AGENT_KEY|HL_TESTNET_KEY|PRIVATE_KEY)\b", src)


def test_ast_top_level_literal_flags_match_live_reachability_contract():
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    flags = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            if isinstance(stmt.value, ast.Constant):
                flags[stmt.targets[0].id] = stmt.value.value
    assert flags["PAPER_SHADOW_ONLY"] is True
    assert flags["LIVE_ORDER_CAPABLE"] is False
    assert flags["EXECUTION_MODE"] == "PAPER_SHADOW_ONLY"


def test_default_branches_cover_all_four_felix_collaterals():
    assert SUPPORTED_BRANCHES == ("WHYPE", "kHYPE", "UBTC", "UETH")
    assert set(DEFAULT_BRANCH_SPECS.keys()) == {"WHYPE", "kHYPE", "UBTC", "UETH"}
    assert DEFAULT_BRANCH_SPECS["WHYPE"].mcr == D("1.20")
    assert DEFAULT_BRANCH_SPECS["kHYPE"].mcr == D("1.20")
    assert DEFAULT_BRANCH_SPECS["UBTC"].mcr == D("1.10")
    assert DEFAULT_BRANCH_SPECS["UETH"].mcr == D("1.10")
    for spec in DEFAULT_BRANCH_SPECS.values():
        assert spec.ccr == D("1.50")
        assert spec.coll_gas_comp_rate == D("0.005")
        assert spec.gas_compensation_feusd == FELIX_MAINNET_GAS_COMP_FEUSD


def test_liquity_standard_200_feusd_preset():
    assert set(LIQUITY_V2_STANDARD_BRANCH_SPECS.keys()) == {"WHYPE", "kHYPE", "UBTC", "UETH"}
    for spec in LIQUITY_V2_STANDARD_BRANCH_SPECS.values():
        assert spec.gas_compensation_feusd == LIQUITY_STANDARD_GAS_COMP_FEUSD == D("200")
        assert spec.coll_gas_comp_rate == DEFAULT_COLL_GAS_COMP_RATE


# ===========================================================================
# 2. Exact Decimal ICR, TCR, MCR, CCR & Normal-Mode Edge Cases
# ===========================================================================


def test_exact_icr_calculation_all_four_branches():
    troves = [
        _trove("t-whype", "WHYPE", "200", "10000"),    # 200*60/10000 = 1.20
        _trove("t-khype", "kHYPE", "250", "10000"),    # 250*62/10000 = 1.55
        _trove("t-ubtc", "UBTC", "0.5", "30000"),      # 0.5*90000/30000 = 1.50
        _trove("t-ueth", "UETH", "10", "25000"),       # 10*3000/25000 = 1.20
    ]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas())
    by_id = {t["trove_id"]: t for t in res["troves"]}
    assert D(by_id["t-whype"]["icr"]) == D("1.2")
    assert D(by_id["t-khype"]["icr"]) == D("1.55")
    assert D(by_id["t-ubtc"]["icr"]) == D("1.5")
    assert D(by_id["t-ueth"]["icr"]) == D("1.2")


def test_exact_icr_equal_mcr_is_not_liquidatable():
    # WHYPE MCR = 1.20, UBTC MCR = 1.10; exact equality must be healthy
    troves = [
        _trove("eq-whype", "WHYPE", "200", "10000"),      # 12000 / 10000 == 1.20
        _trove("anchor-w", "WHYPE", "5000", "100000"),    # TCR >> 1.50
        _trove("eq-ubtc", "UBTC", "1.1", "90000"),        # 99000 / 90000 == 1.10
        _trove("anchor-b", "UBTC", "10", "300000"),       # TCR >> 1.50
    ]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas())
    by_id = {t["trove_id"]: t for t in res["troves"]}
    assert by_id["eq-whype"]["is_liquidatable"] is False
    assert by_id["eq-whype"]["trigger_mode"] == "HEALTHY"
    assert D(by_id["eq-whype"]["distance_to_mcr_bps"]) == D("0")
    assert by_id["eq-ubtc"]["is_liquidatable"] is False
    assert res["summary"]["liquidatable_troves"] == 0


def test_exact_cross_multiplication_one_wei_below_mcr_liquidatable():
    # 1e-18 below exact MCR boundary on repeating decimal price/debt
    # Price = 30, debt = 100, MCR = 1.20 => exact coll for MCR is 4.000000000000000000
    troves = [
        _trove("just-below", "WHYPE", "3.999999999999999999", "100"),
        _trove("exact-at", "WHYPE", "4.000000000000000000", "100"),
        _trove("anchor", "WHYPE", "1000", "10000"),
    ]
    res = evaluate_felix_cdps(troves, _std_prices(whype="30"), _std_gas(hype_price_usd="30"))
    by_id = {t["trove_id"]: t for t in res["troves"]}
    assert by_id["just-below"]["is_liquidatable"] is True
    assert by_id["exact-at"]["is_liquidatable"] is False


def test_exact_repeating_decimal_icr_and_tcr_precision():
    # 100 * 1 / 3 = 33.333333333333333333 -> 18 dp canonical decimal string
    troves = [
        _trove("rep-1", "WHYPE", "10", "300"),    # 10 * 60 / 300 = 2.0
        _trove("rep-2", "WHYPE", "7", "300"),     # 7 * 60 / 300 = 1.4
        _trove("rep-3", "WHYPE", "1", "30"),      # 60 / 30 = 2.0
    ]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas())
    # Total coll USD = 18 * 60 = 1080, total debt = 630 -> TCR = 1080/630 = 12/7 = 1.714285714285714286
    assert res["branches"]["WHYPE"]["tcr"] == "1.714285714285714286"
    assert res["branches"]["WHYPE"]["recovery_mode"] is False


def test_exact_tcr_equal_ccr_stays_normal_mode():
    # Total coll USD = 15000, total debt = 10000 => TCR == 1.50 == CCR
    troves = [
        _trove("a", "WHYPE", "150", "6000"),   # 9000 / 6000 = 1.50
        _trove("b", "WHYPE", "100", "4000"),   # 6000 / 4000 = 1.50
    ]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas())
    b = res["branches"]["WHYPE"]
    assert D(b["tcr"]) == D("1.5")
    assert b["recovery_mode"] is False
    assert b["mode"] == "NORMAL"


def test_tcr_epsilon_below_ccr_triggers_recovery_mode():
    troves = [
        _trove("a", "WHYPE", "149.999999999", "6000"),
        _trove("b", "WHYPE", "100", "4000"),
    ]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas())
    b = res["branches"]["WHYPE"]
    assert D(b["tcr"]) < D("1.5")
    assert b["recovery_mode"] is True
    assert b["mode"] == "RECOVERY"
    assert "WHYPE" in res["summary"]["branches_in_recovery_mode"]


def test_trigger_price_and_risk_tiers_imminent_watch_safe():
    # WHYPE MCR = 1.20, P = 60
    troves = [
        _trove("liq", "WHYPE", "190", "10000"),       # ICR=1.14 < 1.20 -> LIQUIDATABLE_NOW
        _trove("imminent", "WHYPE", "201", "10000"),  # p_liq=59.70149... -> dist ~ 49.75 bps < 100
        _trove("watch", "WHYPE", "206", "10000"),     # p_liq=58.2524... -> dist ~ 291 bps in [100, 500]
        _trove("safe", "WHYPE", "500", "10000"),      # ICR=3.00 -> dist = 6000 bps -> SAFE
    ]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas())
    by_id = {t["trove_id"]: t for t in res["troves"]}
    assert by_id["liq"]["risk_tier"] == "LIQUIDATABLE_NOW"
    assert D(by_id["liq"]["distance_to_mcr_bps"]) < D(0)
    assert by_id["imminent"]["risk_tier"] == "IMMINENT_UNDER_100BP"
    assert D(0) <= D(by_id["imminent"]["distance_to_mcr_bps"]) < D(100)
    assert by_id["watch"]["risk_tier"] == "WATCH_100_500BP"
    assert D(100) <= D(by_id["watch"]["distance_to_mcr_bps"]) <= D(500)
    assert by_id["safe"]["risk_tier"] == "SAFE"
    assert D(by_id["safe"]["p_liq_mcr"]) == D("24")


def test_bad_debt_flag_strictly_below_one():
    troves = [
        _trove("underwater", "WHYPE", "150", "10000"),  # 9000 < 10000 -> bad debt
        _trove("at-par", "WHYPE", "100", "6000"),       # 6000 == 6000 -> ICR == 1.00 -> not bad debt
        _trove("anchor", "WHYPE", "5000", "100000"),
    ]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas())
    by_id = {t["trove_id"]: t for t in res["troves"]}
    assert by_id["underwater"]["is_bad_debt"] is True
    assert by_id["underwater"]["is_liquidatable"] is True
    assert by_id["at-par"]["is_bad_debt"] is False
    assert by_id["at-par"]["is_liquidatable"] is True


def test_branch_aliases_and_case_insensitivity():
    troves = [
        _trove("a1", "whype", "180", "10000"),
        _trove("a2", "khype", "180", "10000"),
        _trove("a3", "feUBTC", "0.11", "10000"),
        _trove("a4", "feUETH", "3.5", "10000"),
    ]
    prices = {
        "whype": OraclePrice("whype", D("60"), NOW - 200),
        "KHYPE": OraclePrice("KHYPE", D("62"), NOW - 200),
        "feubtc": OraclePrice("feubtc", D("90000"), NOW - 200),
        "feueth": OraclePrice("feueth", D("3000"), NOW - 200),
    }
    res = evaluate_felix_cdps(troves, prices, _std_gas())
    assert res["status"] == "OK"
    assert {t["branch"] for t in res["troves"]} == {"WHYPE", "kHYPE", "UBTC", "UETH"}


def test_custom_felix_mainnet_whype_135_mcr_170_ccr():
    branches = dict(DEFAULT_BRANCH_SPECS)
    branches["WHYPE"] = BranchSpec(branch="WHYPE", mcr=D("1.35"), ccr=D("1.70"))
    cfg = WatcherConfig(branches=branches)
    troves = [
        _trove("w-130", "WHYPE", "216.666666", "10000"),  # ICR ~ 1.30 < 1.35 -> liquidatable!
        _trove("w-200", "WHYPE", "3500", "100000"),       # TCR > 1.70 -> normal
    ]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas(), cfg)
    assert res["branches"]["WHYPE"]["recovery_mode"] is False
    by_id = {t["trove_id"]: t for t in res["troves"]}
    assert by_id["w-130"]["is_liquidatable"] is True
    assert by_id["w-130"]["trigger_mode"] == "NORMAL_ICR_BELOW_MCR"


def test_empty_trove_book_evaluates_cleanly():
    res = evaluate_felix_cdps([], _std_prices(), _std_gas())
    assert res["status"] == "OK"
    assert res["summary"]["valid_troves"] == 0
    assert res["summary"]["liquidatable_troves"] == 0
    assert res["branches"]["WHYPE"]["tcr"] is None
    assert res["branches"]["WHYPE"]["recovery_mode"] is False
    assert verify_felix_cdp_plan(res) is True


def test_dict_mapping_inputs_accepted_for_troves_prices_and_gas():
    troves = [{
        "trove_id": "dict-001",
        "branch": "WHYPE",
        "collateral_qty": "180",
        "debt_feusd": "10000",
        "timestamp_ms": NOW - 500,
    }]
    prices = {
        "WHYPE": {"price": "60", "timestamp_ms": NOW - 200},
        "kHYPE": {"price_usd": "62", "timestamp_ms": NOW - 200},
        "UBTC": {"price_usd": "90000", "timestamp_ms": NOW - 200},
        "UETH": {"price_usd": "3000", "timestamp_ms": NOW - 200},
    }
    gas = {
        "base_fee_gwei": "0.1",
        "hype_price_usd": "60",
        "timestamp_ms": NOW - 200,
        "now_ms": NOW,
    }
    res = evaluate_felix_cdps(troves, prices, gas)
    assert res["status"] == "OK"
    assert res["summary"]["liquidatable_troves"] == 1
    assert res["liquidatable_troves"][0]["trove_id"] == "dict-001"


def test_zero_capital_and_direct_eoa_call_metadata():
    troves = [
        _trove("eoa-1", "WHYPE", "180", "10000"),
        _trove("anchor", "WHYPE", "5000", "100000"),
    ]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas())
    liq = res["liquidatable_troves"][0]
    assert liq["zero_capital_required"] is True
    assert liq["flash_loan_required"] is False
    assert liq["call_method"] == "TroveManager.liquidate(troveId)"
    assert liq["dry_run_only"] is True
    assert liq["requires_owner_approval"] is True


def test_now_ms_kwarg_overrides_when_gas_ctx_omits_now_ms():
    gas = GasContext(base_fee_gwei=D("0.1"), hype_price_usd=D("60"), timestamp_ms=NOW - 300, now_ms=None)
    res = evaluate_felix_cdps([_trove("t1", "WHYPE", "180", "10000")], _std_prices(), gas, now_ms=NOW)
    assert res["status"] == "OK"
    assert res["now_ms"] == NOW


# ===========================================================================
# 3. Recovery Mode Mechanics & Priority Sorting
# ===========================================================================


def test_recovery_mode_triggers_between_mcr_and_tcr_not_above_tcr():
    # WHYPE MCR=1.20, CCR=1.50, P=60
    # t-low: coll=180 ($10,800), debt=10,000 => ICR=1.08 (< MCR)
    # t-mid: coll=210 ($12,600), debt=10,000 => ICR=1.26 (MCR <= ICR < TCR)
    # t-hi : coll=500 ($30,000), debt=20,000 => ICR=1.50 (> TCR)
    # Branch totals: coll=$53,400, debt=40,000 => TCR = 1.335 < CCR(1.50) -> RECOVERY MODE
    troves = [
        _trove("t-low", "WHYPE", "180", "10000"),
        _trove("t-mid", "WHYPE", "210", "10000"),
        _trove("t-hi", "WHYPE", "500", "20000"),
    ]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas())
    assert res["branches"]["WHYPE"]["recovery_mode"] is True
    assert D(res["branches"]["WHYPE"]["tcr"]) == D("1.335")

    by_id = {t["trove_id"]: t for t in res["troves"]}
    assert by_id["t-low"]["is_liquidatable"] is True
    assert by_id["t-low"]["trigger_mode"] == "RECOVERY_ICR_BELOW_MCR"
    assert by_id["t-mid"]["is_liquidatable"] is True
    assert by_id["t-mid"]["trigger_mode"] == "RECOVERY_ICR_BELOW_TCR"
    assert by_id["t-hi"]["is_liquidatable"] is False
    assert by_id["t-hi"]["trigger_mode"] == "HEALTHY"


def test_recovery_mode_collateral_capped_at_mcr_returns_borrower_surplus():
    # t-mid has coll=210 ($12,600), debt=10,000, MCR=1.20 => capped_coll = 1.20*10000/60 = 200 WHYPE
    # Surplus = 10 WHYPE returned to borrower; coll_gas_comp = 0.005 * 200 = 1 WHYPE ($60)
    troves = [
        _trove("t-mid", "WHYPE", "210", "10000"),
        _trove("t-hi", "WHYPE", "250", "10000"),  # TCR = (12600+15000)/20000 = 1.38 < 1.50
    ]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas(), WatcherConfig(recovery_mode_cap_at_mcr=True))
    by_id = {t["trove_id"]: t for t in res["troves"]}
    mid = by_id["t-mid"]
    assert mid["trigger_mode"] == "RECOVERY_ICR_BELOW_TCR"
    assert D(mid["liquidated_collateral_qty"]) == D("200")
    assert D(mid["borrower_surplus_collateral_qty"]) == D("10")
    assert D(mid["coll_gas_comp_qty"]) == D("1")
    assert D(mid["coll_gas_comp_usd"]) == D("60")


def test_recovery_mode_uncapped_when_flag_disabled():
    troves = [
        _trove("t-mid", "WHYPE", "210", "10000"),
        _trove("t-hi", "WHYPE", "250", "10000"),
    ]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas(), WatcherConfig(recovery_mode_cap_at_mcr=False))
    mid = {t["trove_id"]: t for t in res["troves"]}["t-mid"]
    assert D(mid["liquidated_collateral_qty"]) == D("210")
    assert D(mid["borrower_surplus_collateral_qty"]) == D("0")
    assert D(mid["coll_gas_comp_qty"]) == D("1.05")
    assert D(mid["coll_gas_comp_usd"]) == D("63")


def test_recovery_mode_icr_equal_tcr_not_liquidatable():
    # All troves identical ICR = 1.30 -> TCR = 1.30 < CCR(1.50), none has ICR < TCR
    troves = [
        _trove("same-1", "WHYPE", "216.666666666666666666", "10000"),
        _trove("same-2", "WHYPE", "216.666666666666666666", "10000"),
    ]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas())
    assert res["branches"]["WHYPE"]["recovery_mode"] is True
    assert res["summary"]["liquidatable_troves"] == 0


def test_recovery_mode_sp_insufficient_blocks_above_mcr_allows_below_mcr():
    branches = dict(DEFAULT_BRANCH_SPECS)
    branches["WHYPE"] = BranchSpec(branch="WHYPE", mcr=D("1.20"), ccr=D("1.50"), stability_pool_feusd=D("5000"))
    cfg = WatcherConfig(branches=branches)
    troves = [
        _trove("below-mcr", "WHYPE", "180", "10000"),  # ICR=1.08 < MCR -> allowed even if SP < debt (redistribution)
        _trove("above-mcr", "WHYPE", "210", "10000"),  # ICR=1.26, debt 10k > SP 5k -> blocked
        _trove("hi", "WHYPE", "500", "20000"),         # TCR=1.335 < 1.50
    ]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas(), cfg)
    by_id = {t["trove_id"]: t for t in res["troves"]}
    assert by_id["below-mcr"]["is_liquidatable"] is True
    assert by_id["above-mcr"]["is_liquidatable"] is False
    assert by_id["above-mcr"]["trigger_mode"] == "RECOVERY_SP_INSUFFICIENT"


def test_recovery_mode_sequential_exit_defers_second_trove():
    # Before batch: total coll = (100 + 210 + 1000)*60 = 78,600; total debt = 55,000 => TCR = 1.429 < 1.50
    # After liquidating t-bad (coll=100=$6000, debt=10000, ICR=0.60):
    # remaining coll = 72,600, remaining debt = 45,000 => TCR = 1.6133 >= CCR(1.50) -> RECOVERY EXITED!
    # Therefore t-rec (ICR=1.26) is deferred with RECOVERY_MODE_EXITED!
    troves = [
        _trove("t-bad", "WHYPE", "100", "10000"),
        _trove("t-rec", "WHYPE", "210", "10000"),
        _trove("t-safe", "WHYPE", "1000", "35000"),
    ]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas())
    assert res["branches"]["WHYPE"]["recovery_mode"] is True
    assert res["summary"]["liquidatable_troves"] == 2
    assert len(res["batch_plans"]) == 1
    assert res["batch_plans"][0]["trove_ids"] == ["t-bad"]
    deferred = {d["trove_id"]: d for d in res["block_plan"]["deferred_troves"]}
    assert deferred["t-rec"]["reason"] == "RECOVERY_MODE_EXITED"


def test_recovery_mode_sequential_sp_exhaustion_defers_second_recovery_trove():
    # SP = 15,000 feUSD: enough for first recovery trove (10k), not enough for second (10k)
    branches = dict(DEFAULT_BRANCH_SPECS)
    branches["WHYPE"] = BranchSpec(branch="WHYPE", mcr=D("1.20"), ccr=D("1.50"), stability_pool_feusd=D("15000"))
    cfg = WatcherConfig(branches=branches)
    troves = [
        _trove("rec-1", "WHYPE", "205", "10000"),  # ICR = 1.23
        _trove("rec-2", "WHYPE", "210", "10000"),  # ICR = 1.26
        _trove("hi", "WHYPE", "720", "30000"),     # Total coll=$68,100, debt=50k => TCR=1.362; after rec-1: $55,800/40k=1.395 < 1.50
    ]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas(), cfg)
    assert res["batch_plans"][0]["trove_ids"] == ["rec-1"]
    deferred = {d["trove_id"]: d for d in res["block_plan"]["deferred_troves"]}
    assert deferred["rec-2"]["reason"] == "RECOVERY_SP_EXHAUSTED"


def test_priority_sorting_worst_icr_first_then_largest_net_ev():
    # Two troves at exact same ICR = 1.14 (different sizes), plus one worse ICR = 1.05
    troves = [
        _trove("mid-small", "WHYPE", "190", "10000"),     # ICR=1.14, smaller EV
        _trove("mid-large", "WHYPE", "570", "30000"),     # ICR=1.14, larger EV (still public tail < 50k)
        _trove("worst", "WHYPE", "175", "10000"),         # ICR=1.05 -> FIRST
        _trove("anchor", "WHYPE", "5000", "100000"),
    ]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas(), WatcherConfig(priority_mode=PRIORITY_WORST_ICR_FIRST))
    ids = [t["trove_id"] for t in res["liquidatable_troves"]]
    assert ids == ["worst", "mid-large", "mid-small"]


def test_priority_sorting_net_ev_desc_mode():
    troves = [
        _trove("worst-small", "WHYPE", "175", "10000"),   # ICR=1.05, smaller EV
        _trove("better-large", "WHYPE", "570", "30000"),  # ICR=1.14, 3x larger EV
        _trove("anchor", "WHYPE", "5000", "100000"),
    ]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas(), WatcherConfig(priority_mode=PRIORITY_NET_EV_DESC))
    ids = [t["trove_id"] for t in res["liquidatable_troves"]]
    assert ids == ["better-large", "worst-small"]


def test_recovery_mode_batch_keeps_both_when_tcr_remains_below_ccr():
    troves = [
        _trove("r1", "WHYPE", "180", "10000"),  # ICR = 1.08 < MCR
        _trove("r2", "WHYPE", "205", "10000"),  # ICR = 1.23 < TCR
        _trove("r3", "WHYPE", "700", "30000"),  # After r1: (205+700)*60 / 40000 = 1.3575 < 1.50 -> stays in recovery!
    ]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas())
    assert len(res["batch_plans"]) == 1
    assert res["batch_plans"][0]["trove_ids"] == ["r1", "r2"]
    assert res["batch_plans"][0]["call_method"] == "TroveManager.batchLiquidateTroves(troveIds)"


# ===========================================================================
# 4. Liquidator Reward Math (gas_comp_feusd + 0.5% coll) & Exact Conservation
# ===========================================================================


def test_zero_feusd_gas_comp_and_exact_half_percent_coll_comp():
    # coll=200 WHYPE @ $60 => $12,000; debt=11,000 => ICR=1.0909 < 1.20
    # coll_gas_comp = 0.005 * 200 = 1 WHYPE = $60; gas_comp_feusd = 0
    troves = [_trove("t1", "WHYPE", "200", "11000"), _trove("anchor", "WHYPE", "5000", "100000")]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas())
    row = res["liquidatable_troves"][0]
    assert D(row["gas_compensation_feusd"]) == D("0")
    assert D(row["gas_comp_feusd_usd"]) == D("0")
    assert D(row["coll_gas_comp_qty"]) == D("1")
    assert D(row["coll_gas_comp_usd"]) == D("60")
    assert D(row["gross_comp_usd"]) == D("60")


def test_200_feusd_gas_comp_plus_half_percent_coll_comp():
    cfg = WatcherConfig(branches=LIQUITY_V2_STANDARD_BRANCH_SPECS)
    troves = [_trove("t1", "WHYPE", "200", "11000"), _trove("anchor", "WHYPE", "5000", "100000")]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas(), cfg)
    row = res["liquidatable_troves"][0]
    assert D(row["gas_compensation_feusd"]) == D("200")
    assert D(row["gas_comp_feusd_usd"]) == D("200")
    assert D(row["coll_gas_comp_qty"]) == D("1")
    assert D(row["coll_gas_comp_usd"]) == D("60")
    assert D(row["gross_comp_usd"]) == D("260")


def test_depegged_feusd_scales_gas_comp_usd_not_protocol_icr():
    cfg = WatcherConfig(branches=LIQUITY_V2_STANDARD_BRANCH_SPECS)
    troves = [_trove("t1", "WHYPE", "200", "11000"), _trove("anchor", "WHYPE", "5000", "100000")]
    res = evaluate_felix_cdps(troves, _std_prices(feusd="0.985"), _std_gas(), cfg)
    row = res["liquidatable_troves"][0]
    assert D(row["gas_comp_feusd_usd"]) == D("197")
    assert D(row["gross_comp_usd"]) == D("257")
    # Protocol ICR remains (200 * 60) / 11000 = 12/11
    assert D(row["icr"]) == (D("12000") / D("11000")).quantize(D("1e-18"))


def test_optional_coll_gas_comp_cap_enforced():
    branches = dict(DEFAULT_BRANCH_SPECS)
    branches["WHYPE"] = BranchSpec(branch="WHYPE", mcr=D("1.20"), ccr=D("1.50"), coll_gas_comp_cap=D("10"))
    cfg = WatcherConfig(branches=branches)
    # 0.005 * 5000 = 25 WHYPE, capped to 10 WHYPE = $600
    troves = [_trove("whale", "WHYPE", "5000", "280000"), _trove("anchor", "WHYPE", "50000", "1000000")]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas(), cfg)
    row = res["liquidatable_troves"][0]
    assert D(row["coll_gas_comp_qty"]) == D("10")
    assert D(row["coll_gas_comp_usd"]) == D("600")


def test_exact_net_ev_conservation_identity():
    troves, prices, gas_ctx = sample_felix_cdp_book()
    res = evaluate_felix_cdps(troves, prices, gas_ctx)
    for row in res["troves"]:
        gross = D(row["gross_comp_usd"])
        base = D(row["base_gas_usd"])
        prio = D(row["priority_bid_usd"])
        net = D(row["net_ev_usd"])
        tot = D(row["total_gas_usd"])
        assert base + prio == tot
        assert gross - base - prio == net
    for b in res["batch_plans"]:
        assert D(b["gross_comp_usd"]) - D(b["base_gas_usd"]) - D(b["priority_bid_usd"]) == D(b["net_ev_usd"])


def test_exact_gas_cost_usd_formula():
    # Single trove gas = 150,000 + 320,000 = 470,000
    # base_fee = 0.2 gwei, priority = 50 gwei, HYPE = $50
    # base_gas_usd = 470_000 * 0.2 * 1e-9 * 50 = 0.0047
    # priority_bid_usd = 470_000 * 50 * 1e-9 * 50 = 1.175
    troves = [_trove("g1", "WHYPE", "200", "10000"), _trove("anchor", "WHYPE", "5000", "100000")]
    res = evaluate_felix_cdps(
        troves,
        _std_prices(whype="50"),
        _std_gas(base_fee_gwei="0.2", hype_price_usd="50", public_tail_priority_gwei="50"),
    )
    row = res["liquidatable_troves"][0]
    assert row["estimated_gas_units"] == 470_000
    assert D(row["base_gas_usd"]) == D("0.0047")
    assert D(row["priority_bid_usd"]) == D("1.175")
    assert D(row["gross_comp_usd"]) == D("50")
    assert D(row["net_ev_usd"]) == D("50") - D("0.0047") - D("1.175")


def test_batch_liquidation_saves_base_gas_over_separate_calls():
    troves = [
        _trove("b1", "WHYPE", "180", "10000"),
        _trove("b2", "WHYPE", "185", "10000"),
        _trove("b3", "WHYPE", "190", "10000"),
        _trove("anchor", "WHYPE", "5000", "100000"),
    ]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas())
    assert len(res["batch_plans"]) == 1
    bp = res["batch_plans"][0]
    assert bp["trove_count"] == 3
    assert bp["estimated_gas_units"] == 150_000 + 3 * 320_000  # 1,110,000 vs 3*470,000=1,410,000
    assert bp["call_method"] == "TroveManager.batchLiquidateTroves(troveIds)"
    assert D(bp["net_ev_usd"]) > D(res["summary"]["expected_net_profit_usd"])


def test_single_trove_batch_uses_liquidate_call_method():
    troves = [_trove("solo", "UETH", "5.4", "15000"), _trove("anchor", "UETH", "200", "200000")]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas())
    assert len(res["batch_plans"]) == 1
    assert res["batch_plans"][0]["call_method"] == "TroveManager.liquidate(troveId)"


# ===========================================================================
# 5. RedStone Atom OEV Competition & Priority-Bid Profitability Cutoff
# ===========================================================================


def test_large_trove_enters_redstone_atom_competition_band():
    # debt = $180,000 >= $50,000 -> REDSTONE_ATOM_CONTESTED, priority_fee in [3500, 4300]
    troves = [_trove("whale", "WHYPE", "3450", "180000"), _trove("anchor", "WHYPE", "20000", "400000")]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas())
    row = res["liquidatable_troves"][0]
    assert row["competition_tier"] == COMPETITION_ATOM
    prio = D(row["priority_fee_gwei"])
    assert D("3500") <= prio <= D("4300")
    assert row["should_liquidate"] is True
    assert D(row["net_ev_usd"]) > D("800")


def test_atom_priority_fee_piecewise_linear_interpolation():
    # floor_comp=$250 -> 3500 gwei; midpoint=$625 -> 3900 gwei; >=$1000 -> 4300 gwei
    # coll_usd = gross_comp / 0.005 => $50k (833.33), $125k (2083.33), $250k (4166.67)
    troves = [
        _trove("at-floor", "WHYPE", "833.333333333333333333", "50000"),   # gross ~ $250 -> 3500
        _trove("at-mid", "WHYPE", "2083.333333333333333333", "120000"),    # gross ~ $625 -> 3900
        _trove("at-peak", "WHYPE", "4000", "220000"),                      # gross = $1200 >= $1000 -> 4300
        _trove("anchor", "WHYPE", "50000", "1000000"),
    ]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas())
    by_id = {t["trove_id"]: t for t in res["liquidatable_troves"]}
    assert D(by_id["at-floor"]["priority_fee_gwei"]) == D("3500")
    assert abs(D(by_id["at-mid"]["priority_fee_gwei"]) - D("3900")) < D("0.001")
    assert D(by_id["at-peak"]["priority_fee_gwei"]) == D("4300")


def test_explicit_atom_priority_gwei_override():
    troves = [_trove("whale", "WHYPE", "3450", "180000"), _trove("anchor", "WHYPE", "20000", "400000")]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas(atom_priority_gwei="4321.9"))
    row = res["liquidatable_troves"][0]
    assert D(row["priority_fee_gwei"]) == D("4321.9")
    expected_prio_usd = D(470_000) * D("4321.9") * GWEI_TO_HYPE * D("60")
    assert D(row["priority_bid_usd"]) == expected_prio_usd


def test_small_trove_public_tail_profitable_but_atom_stress_unprofitable():
    # coll=152 WHYPE @ $60 = $9,120 -> 0.5% gross comp = $45.60
    # Public tail (50 gwei): gas ~ $1.41 -> net EV ~ +$44.19 (PROFITABLE)
    # Atom stress (3500 gwei): gas ~ $98.70 -> atom_stress_net_ev ~ -$53.10 (UNPROFITABLE)
    troves = [_trove("tail", "WHYPE", "152", "8000"), _trove("anchor", "WHYPE", "5000", "100000")]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas())
    row = res["liquidatable_troves"][0]
    assert row["competition_tier"] == COMPETITION_PUBLIC_TAIL
    assert D(row["priority_fee_gwei"]) == D("50")
    assert row["should_liquidate"] is True
    assert D(row["net_ev_usd"]) > D("40")
    assert D(row["atom_stress_net_ev_usd"]) < D("0")


def test_redstone_atom_high_priority_bid_profitability_cutoff():
    # At 4,000 gwei, 470,000 gas, HYPE = $60:
    # base_gas = 470k * 0.1e-9 * 60 = $0.00282
    # priority_bid = 470k * 4000e-9 * 60 = $112.80
    # min_net_profit = $2.00 => cutoff gross_comp = $114.80282 => coll_usd = $22,960.564 => coll = 382.676 WHYPE
    cfg = WatcherConfig(force_atom_competition=True, min_net_profit_usd=D("2"))
    gas = _std_gas(atom_priority_gwei="4000")
    troves = [
        _trove("just-below-cutoff", "WHYPE", "380", "22000"),   # gross = $114.00 -> net = $1.197 < $2 -> SKIP
        _trove("just-above-cutoff", "WHYPE", "390", "22000"),   # gross = $117.00 -> net = $4.197 >= $2 -> LIQUIDATE
        _trove("anchor", "WHYPE", "5000", "100000"),
    ]
    res = evaluate_felix_cdps(troves, _std_prices(), gas, cfg)
    by_id = {t["trove_id"]: t for t in res["liquidatable_troves"]}
    assert by_id["just-below-cutoff"]["should_liquidate"] is False
    assert by_id["just-below-cutoff"]["skip_reason"] == "BELOW_MIN_NET_EV"
    assert by_id["just-above-cutoff"]["should_liquidate"] is True
    assert by_id["just-above-cutoff"]["skip_reason"] is None


def test_max_profitable_priority_gwei_breakeven_roundtrip():
    troves = [_trove("t1", "WHYPE", "1000", "55000"), _trove("anchor", "WHYPE", "10000", "200000")]
    cfg = WatcherConfig(force_atom_competition=True, min_net_profit_usd=D("5"))
    res1 = evaluate_felix_cdps(troves, _std_prices(), _std_gas(), cfg)
    max_gwei = res1["liquidatable_troves"][0]["max_profitable_priority_gwei"]

    res2 = evaluate_felix_cdps(troves, _std_prices(), _std_gas(atom_priority_gwei=max_gwei), cfg)
    row2 = res2["liquidatable_troves"][0]
    assert abs(D(row2["net_ev_usd"]) - D("5")) < D("1e-12")


def test_dust_trove_skipped_below_min_net_ev():
    # coll=5 WHYPE @ $60 = $300 -> 0.5% = $1.50; gas=$1.41 -> net=$0.09 < min_net_profit($2)
    troves = [_trove("dust", "WHYPE", "5", "280"), _trove("anchor", "WHYPE", "5000", "100000")]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas())
    row = res["liquidatable_troves"][0]
    assert row["is_liquidatable"] is True
    assert row["should_liquidate"] is False
    assert row["skip_reason"] == "BELOW_MIN_NET_EV"
    assert res["batch_plans"] == []


def test_risk_adjusted_ev_gating_rejects_marginal_atom_race():
    # At 4,000 gwei: priority_bid=$112.80, revert_gas (60k gas) = 60k * 4000.1e-9 * 60 = $14.40036
    # With win_prob = 0.20: need 0.20 * net_ev > 0.80 * 14.40 => net_ev > $57.60
    # Trove with gross=$135 -> net_ev=$22.20 > $2 (profitable_if_won) but risk_adj = 0.2*22.2 - 0.8*14.4 = -$7.08 < 0!
    troves = [_trove("marginal", "WHYPE", "450", "25000"), _trove("anchor", "WHYPE", "5000", "100000")]
    gas = _std_gas(atom_priority_gwei="4000")
    cfg_raw = WatcherConfig(force_atom_competition=True, require_positive_risk_adjusted_ev=False)
    cfg_ra = WatcherConfig(force_atom_competition=True, require_positive_risk_adjusted_ev=True)

    r_raw = evaluate_felix_cdps(troves, _std_prices(), gas, cfg_raw)
    r_ra = evaluate_felix_cdps(troves, _std_prices(), gas, cfg_ra)
    assert r_raw["liquidatable_troves"][0]["should_liquidate"] is True
    assert D(r_raw["liquidatable_troves"][0]["risk_adjusted_ev_usd"]) < D("0")
    assert r_ra["liquidatable_troves"][0]["should_liquidate"] is False
    assert r_ra["liquidatable_troves"][0]["skip_reason"] == "NEGATIVE_RISK_ADJUSTED_EV"


def test_atom_and_public_tail_troves_split_into_separate_batches():
    # Same branch WHYPE: whale (4300 gwei) and tail (50 gwei) MUST NOT share a 4300 gwei tx!
    troves = [
        _trove("whale", "WHYPE", "3450", "180000"),
        _trove("tail", "WHYPE", "152", "8000"),
        _trove("anchor", "WHYPE", "20000", "400000"),
    ]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas())
    assert len(res["batch_plans"]) == 2
    tiers = {b["competition_tier"]: b for b in res["batch_plans"]}
    assert tiers[COMPETITION_ATOM]["trove_ids"] == ["whale"]
    assert tiers[COMPETITION_PUBLIC_TAIL]["trove_ids"] == ["tail"]
    assert D(tiers[COMPETITION_PUBLIC_TAIL]["priority_fee_gwei"]) == D("50")


def test_batch_marginal_ev_guard_prevents_dilution_within_same_tier():
    # Two Atom-contested troves: whale A (gross=$1200 -> 4300 gwei) and smaller B (forced Atom, gross=$105,
    # profitable solo at 3500 gwei? Actually at 3500 gwei 470k*$60=$98.70 -> solo net=$6.30 > $2,
    # BUT adding B into A's 4300 gwei batch costs marginal 320k*4300e-9*60 = $82.56, WAIT: what if B's ICR is worse
    # or A pushes batch prio from 3500 -> 4300 gwei, adding 800 gwei * 470k * 60 = $22.56 on A + 320k*4300e-9*60 = $82.56!).
    # Construct: B has gross=$102 (solo @ 3500 gwei -> net=$3.30 > $2), A has gross=$1200 (@ 4300 gwei)
    # Give A worse ICR so A enters batch first at 4300 gwei; set per_trove_gas = 450_000 so marginal gas at 4300 gwei
    # = 450_000 * 4300e-9 * 60 = $116.10 > B's gross $102 -> adding B reduces batch EV -> BATCH_MARGINAL_EV_NEGATIVE!
    cfg = WatcherConfig(
        force_atom_competition=True,
        batch_base_gas_units=20_000,
        per_trove_gas_units=450_000,
        min_net_profit_usd=D("2"),
    )
    troves = [
        _trove("whale-a", "WHYPE", "4000", "240000"),  # ICR=1.00 (worse -> first), gross=$1200 -> 4300 gwei
        _trove("small-b", "WHYPE", "340", "18000"),    # ICR=1.133, gross=$102 -> solo@3500 net=$3.30, marginal@4300=-$14.10
        _trove("anchor", "WHYPE", "50000", "1000000"),
    ]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas(), cfg)
    assert res["batch_plans"][0]["trove_ids"] == ["whale-a"]
    deferred = {d["trove_id"]: d for d in res["block_plan"]["deferred_troves"]}
    assert deferred["small-b"]["reason"] == "BATCH_MARGINAL_EV_NEGATIVE"


# ===========================================================================
# 6. HyperEVM Small-Block 2,500,000 Gas Cap Enforcement
# ===========================================================================


def test_config_rejects_max_tx_gas_above_2_5m_small_block_ceiling():
    with pytest.raises(ValueError, match="max_tx_gas_units"):
        WatcherConfig(max_tx_gas_units=2_500_001)


def test_gas_context_big_block_limit_clamped_to_small_block_ceiling():
    cfg = WatcherConfig(max_tx_gas_units=2_500_000)
    res = evaluate_felix_cdps(
        [_trove("t1", "WHYPE", "180", "10000"), _trove("anchor", "WHYPE", "5000", "100000")],
        _std_prices(),
        _std_gas(block_gas_limit=30_000_000),
        cfg,
    )
    assert res["effective_tx_gas_cap"] == 2_500_000
    assert res["block_plan"]["effective_tx_gas_cap"] == 2_500_000


def test_using_big_blocks_true_fails_closed():
    res = evaluate_felix_cdps(
        [_trove("t1", "WHYPE", "180", "10000")],
        _std_prices(),
        _std_gas(using_big_blocks=True),
    )
    assert res["status"] == "FAIL_CLOSED"
    assert res["fail_closed"] is True
    assert "BIG_BLOCKS_DISALLOWED" in res["fail_closed_reasons"]
    assert res["batch_plans"] == []


def test_single_trove_exceeding_small_block_cap_rejected():
    cfg = WatcherConfig(batch_base_gas_units=200_000, per_trove_gas_units=2_350_000, max_tx_gas_units=2_500_000)
    troves = [_trove("huge-gas", "WHYPE", "180", "10000"), _trove("anchor", "WHYPE", "5000", "100000")]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas(), cfg)
    row = res["liquidatable_troves"][0]
    assert row["fits_small_block_gas_cap"] is False
    assert row["should_liquidate"] is False
    assert row["skip_reason"] == "EXCEEDS_SMALL_BLOCK_GAS_CAP"
    assert res["batch_plans"] == []


def test_ten_profitable_troves_capped_below_2_5m_small_block_ceiling():
    # Default cap = 2,400,000 (< 2,500,000): 150k + 7*320k = 2,390,000 fits; 8th = 2,710,000 deferred!
    troves = [_trove(f"t-{i:02d}", "WHYPE", str(170 + i), "10000") for i in range(10)]
    troves.append(_trove("anchor", "WHYPE", "10000", "200000"))
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas())
    assert len(res["batch_plans"]) == 1
    bp = res["batch_plans"][0]
    assert bp["trove_count"] == 7
    assert bp["estimated_gas_units"] == 2_390_000
    assert bp["estimated_gas_units"] < HYPEREVM_SMALL_BLOCK_GAS_CEILING
    assert res["block_plan"]["total_block_gas_used"] == 2_390_000
    deferred = res["block_plan"]["deferred_troves"]
    assert len(deferred) == 3
    assert all(d["reason"] == "SMALL_BLOCK_GAS_CAP" for d in deferred)


def test_multi_branch_block_plan_enforces_aggregate_small_block_gas_cap():
    # 5 troves in WHYPE (1,750,000 gas) + 5 troves in UETH: only 1 UETH trove (470,000 -> 2,220,000 <= 2,400,000) fits!
    troves = [
        *[_trove(f"w-{i}", "WHYPE", str(170 + i), "10000") for i in range(5)],
        _trove("w-anchor", "WHYPE", "10000", "200000"),
        *[_trove(f"e-{i}", "UETH", "3.5", "10000") for i in range(5)],
        _trove("e-anchor", "UETH", "200", "200000"),
    ]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas())
    blk = res["block_plan"]
    assert blk["total_block_gas_used"] <= 2_400_000 < HYPEREVM_SMALL_BLOCK_GAS_CEILING
    assert blk["total_block_gas_used"] == sum(b["estimated_gas_units"] for b in blk["batches"])
    assert len(blk["deferred_troves"]) >= 4


def test_verify_plan_rejects_tampered_gas_above_2_5m():
    troves, prices, gas = sample_felix_cdp_book()
    res = evaluate_felix_cdps(troves, prices, gas)
    assert verify_felix_cdp_plan(res) is True
    bad = deepcopy(res)
    bad["block_plan"]["total_block_gas_used"] = 2_500_001
    assert verify_felix_cdp_plan(bad) is False


# ===========================================================================
# 7. Felix CDP Liquidation Cliff Ladder (-5% .. -30%) & Monotonicity
# ===========================================================================


def test_cliff_ladder_default_six_shock_rungs_plus_baseline():
    troves, prices, gas = sample_felix_cdp_book()
    ladder = simulate_liquidation_cliff_ladder(troves, prices, gas)
    assert ladder["status"] == "OK"
    assert verify_cliff_ladder(ladder) is True
    shocks = [r["shock_pct"] for r in ladder["rungs"]]
    assert shocks == ["0", "-5", "-10", "-15", "-20", "-25", "-30"]


def test_cliff_ladder_without_baseline_has_exact_six_rungs():
    troves, prices, gas = sample_felix_cdp_book()
    ladder = simulate_liquidation_cliff_ladder(troves, prices, gas, include_baseline=False)
    assert [r["shock_pct"] for r in ladder["rungs"]] == ["-5", "-10", "-15", "-20", "-25", "-30"]
    assert DEFAULT_SHOCK_RUNGS_PCT == (D("-5"), D("-10"), D("-15"), D("-20"), D("-25"), D("-30"))


def test_cliff_ladder_exact_shocked_price_multipliers():
    troves, prices, gas = sample_felix_cdp_book()
    ladder = simulate_liquidation_cliff_ladder(troves, prices, gas)
    r_20 = next(r for r in ladder["rungs"] if r["shock_pct"] == "-20")
    assert D(r_20["price_multiplier"]) == D("0.8")
    assert D(r_20["shocked_prices_usd"]["WHYPE"]) == D("48")
    assert D(r_20["shocked_prices_usd"]["kHYPE"]) == D("49.6")
    assert D(r_20["shocked_prices_usd"]["UBTC"]) == D("72000")
    assert D(r_20["shocked_prices_usd"]["UETH"]) == D("2400")


def test_cliff_ladder_trove_counts_and_debt_strictly_monotone():
    troves, prices, gas = sample_felix_cdp_book()
    ladder = simulate_liquidation_cliff_ladder(troves, prices, gas)
    assert ladder["trove_count_monotone"] is True
    assert ladder["liquidatable_debt_monotone"] is True

    counts = [r["liquidatable_trove_count"] for r in ladder["rungs"]]
    debts = [D(r["liquidatable_debt_usd"]) for r in ladder["rungs"]]
    for a, b in zip(counts, counts[1:]):
        assert b >= a
    for a, b in zip(debts, debts[1:]):
        assert b >= a
    assert counts[-1] > counts[0]
    assert debts[-1] > debts[0]


def test_cliff_ladder_incremental_troves_disjoint_and_sum_to_max_rung():
    troves, prices, gas = sample_felix_cdp_book()
    ladder = simulate_liquidation_cliff_ladder(troves, prices, gas)
    seen: set[str] = set()
    total_inc = 0
    for r in ladder["rungs"]:
        inc = r["newly_triggered_trove_ids"]
        assert len(inc) == r["incremental_trove_count"]
        assert seen.isdisjoint(inc)
        seen.update(inc)
        total_inc += len(inc)
    assert total_inc == ladder["rungs"][-1]["liquidatable_trove_count"]


def test_cliff_ladder_triggers_recovery_mode_on_deep_drawdown():
    troves, prices, gas = sample_felix_cdp_book()
    ladder = simulate_liquidation_cliff_ladder(troves, prices, gas)
    r0 = ladder["rungs"][0]
    r30 = ladder["rungs"][-1]
    assert r0["branches_in_recovery_mode"] == []
    assert "kHYPE" in r30["branches_in_recovery_mode"]
    assert D(r30["expected_net_profit_usd"]) > D(0)
    assert D(r30["gross_comp_usd"]) > D(0)


def test_cliff_ladder_targeted_single_branch_shock():
    troves, prices, gas = sample_felix_cdp_book()
    ladder = simulate_liquidation_cliff_ladder(
        troves, prices, gas, shocked_branches=["UBTC"], shock_hype_gas_price=True
    )
    r30 = ladder["rungs"][-1]
    assert D(r30["shocked_prices_usd"]["UBTC"]) == D("63000")
    assert D(r30["shocked_prices_usd"]["WHYPE"]) == D("60")
    assert D(r30["shocked_prices_usd"]["kHYPE"]) == D("62")
    assert D(r30["shocked_prices_usd"]["UETH"]) == D("3000")


def test_cliff_ladder_hype_gas_price_shock_flag():
    troves = [_trove("t1", "WHYPE", "180", "10000"), _trove("anchor", "WHYPE", "5000", "100000")]
    l_shocked = simulate_liquidation_cliff_ladder(
        troves, _std_prices(), _std_gas(), shock_rungs_pct=[D("-20")], shock_hype_gas_price=True, include_baseline=False
    )
    l_fixed = simulate_liquidation_cliff_ladder(
        troves, _std_prices(), _std_gas(), shock_rungs_pct=[D("-20")], shock_hype_gas_price=False, include_baseline=False
    )
    # Shocking HYPE price lowers USD gas cost by 20%
    assert D(l_shocked["rungs"][0]["total_gas_usd"]) == D(l_fixed["rungs"][0]["total_gas_usd"]) * D("0.8")


@pytest.mark.parametrize("bad_rung", [D("-100"), D("-120"), D("5"), D("NaN"), D("Infinity")])
def test_cliff_ladder_rejects_invalid_shock_rungs(bad_rung):
    troves, prices, gas = sample_felix_cdp_book()
    with pytest.raises(ValueError):
        simulate_liquidation_cliff_ladder(troves, prices, gas, shock_rungs_pct=[bad_rung])


# ===========================================================================
# 8. Fail-Closed Validation (NaN/Inf/Stale/Future/Zero/Negative/Isolation)
# ===========================================================================


def test_missing_branch_oracle_fails_closed_for_that_branch_only():
    prices = _std_prices()
    del prices["WHYPE"]
    troves = [
        _trove("w1", "WHYPE", "180", "10000"),
        _trove("e1", "UETH", "5.4", "15000"),
        _trove("e-anc", "UETH", "200", "200000"),
    ]
    res = evaluate_felix_cdps(troves, prices, _std_gas())
    assert res["status"] == "DEGRADED_PARTIAL_ORACLE"
    assert res["branches"]["WHYPE"]["status"] == "FAIL_CLOSED"
    assert res["branches"]["WHYPE"]["fail_closed_reason"] == "MISSING_ORACLE_PRICE"
    assert res["branches"]["UETH"]["status"] == "OK"
    assert res["summary"]["liquidatable_troves"] == 1
    assert res["liquidatable_troves"][0]["trove_id"] == "e1"
    assert any(r["trove_id"] == "w1" and r["reason"] == "MISSING_ORACLE_PRICE" for r in res["rejected_troves"])


def test_missing_all_oracles_full_fail_closed():
    res = evaluate_felix_cdps([_trove("w1", "WHYPE", "180", "10000")], {}, _std_gas())
    assert res["status"] == "FAIL_CLOSED"
    assert res["fail_closed"] is True
    assert res["summary"]["liquidatable_troves"] == 0
    assert res["batch_plans"] == []


def test_stale_oracle_price_fails_closed():
    prices = _std_prices()
    prices["WHYPE"] = OraclePrice("WHYPE", D("60"), NOW - 20_000)  # > 15_000 ms default
    res = evaluate_felix_cdps([_trove("w1", "WHYPE", "180", "10000")], prices, _std_gas())
    assert res["branches"]["WHYPE"]["status"] == "FAIL_CLOSED"
    assert res["branches"]["WHYPE"]["fail_closed_reason"] == "STALE_ORACLE_PRICE"
    assert res["summary"]["liquidatable_troves"] == 0


def test_future_oracle_price_fails_closed():
    prices = _std_prices()
    prices["WHYPE"] = OraclePrice("WHYPE", D("60"), NOW + 1)
    res = evaluate_felix_cdps([_trove("w1", "WHYPE", "180", "10000")], prices, _std_gas())
    assert res["branches"]["WHYPE"]["status"] == "FAIL_CLOSED"
    assert res["branches"]["WHYPE"]["fail_closed_reason"] == "FUTURE_ORACLE_PRICE"


@pytest.mark.parametrize(
    "bad_px,expected_code",
    [
        (D("NaN"), "NON_FINITE_ORACLE_PRICE"),
        (D("sNaN"), "NON_FINITE_ORACLE_PRICE"),
        (D("Infinity"), "NON_FINITE_ORACLE_PRICE"),
        (D("-Infinity"), "NON_FINITE_ORACLE_PRICE"),
        (float("nan"), "NON_FINITE_ORACLE_PRICE"),
        (float("inf"), "NON_FINITE_ORACLE_PRICE"),
        (D("0"), "NON_POSITIVE_ORACLE_PRICE"),
        (D("-60"), "NON_POSITIVE_ORACLE_PRICE"),
        (True, "NON_FINITE_ORACLE_PRICE"),
        ("not-a-number", "NON_FINITE_ORACLE_PRICE"),
    ],
)
def test_invalid_oracle_prices_fail_closed(bad_px, expected_code):
    prices = _std_prices()
    prices["WHYPE"] = {"price_usd": bad_px, "timestamp_ms": NOW - 500}
    res = evaluate_felix_cdps([_trove("w1", "WHYPE", "180", "10000")], prices, _std_gas())
    assert res["branches"]["WHYPE"]["status"] == "FAIL_CLOSED"
    assert res["branches"]["WHYPE"]["fail_closed_reason"] == expected_code
    assert res["summary"]["liquidatable_troves"] == 0


@pytest.mark.parametrize("bad_feusd", [D("NaN"), D("Infinity"), D("0"), D("-1")])
def test_invalid_feusd_oracle_fails_closed_globally(bad_feusd):
    prices = _std_prices()
    prices["feUSD"] = {"price_usd": bad_feusd, "timestamp_ms": NOW - 500}
    res = evaluate_felix_cdps([_trove("w1", "WHYPE", "180", "10000")], prices, _std_gas())
    assert res["status"] == "FAIL_CLOSED"
    assert res["fail_closed"] is True
    assert res["batch_plans"] == []


@pytest.mark.parametrize(
    "coll,debt,expected_reason",
    [
        ("0", "10000", "NON_POSITIVE_COLLATERAL"),
        ("-10", "10000", "NON_POSITIVE_COLLATERAL"),
        ("NaN", "10000", "NON_FINITE_COLLATERAL"),
        ("Infinity", "10000", "NON_FINITE_COLLATERAL"),
        ("180", "0", "NON_POSITIVE_DEBT"),
        ("180", "-100", "NON_POSITIVE_DEBT"),
        ("180", "NaN", "NON_FINITE_DEBT"),
        ("180", "-Infinity", "NON_FINITE_DEBT"),
    ],
)
def test_bad_trove_reserves_or_debt_rejected_fail_closed(coll, debt, expected_reason):
    bad = {"trove_id": "bad-t", "branch": "WHYPE", "collateral_qty": coll, "debt_feusd": debt, "timestamp_ms": NOW - 500}
    good = _trove("good-t", "WHYPE", "180", "10000")
    res = evaluate_felix_cdps([bad, good, _trove("anc", "WHYPE", "5000", "100000")], _std_prices(), _std_gas())
    assert any(r["trove_id"] == "bad-t" and r["reason"] == expected_reason for r in res["rejected_troves"])
    assert [t["trove_id"] for t in res["liquidatable_troves"]] == ["good-t"]


def test_stale_and_future_trove_telemetry_rejected():
    troves = [
        _trove("stale", "WHYPE", "180", "10000", age_ms=90_000),
        TrovePosition("future", "WHYPE", D("180"), D("10000"), NOW + 500),
    ]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas())
    reasons = {r["trove_id"]: r["reason"] for r in res["rejected_troves"]}
    assert reasons == {"stale": "STALE_TROVE_TELEMETRY", "future": "FUTURE_TROVE_TELEMETRY"}
    assert res["summary"]["valid_troves"] == 0


def test_duplicate_trove_id_and_unknown_branch_rejected():
    troves = [
        _trove("dup-1", "WHYPE", "180", "10000"),
        _trove("dup-1", "WHYPE", "180", "10000"),
        _trove("bad-b", "UNKNOWN_TOKEN", "100", "1000"),
    ]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas())
    reasons = [(r["trove_id"], r["reason"]) for r in res["rejected_troves"]]
    assert ("dup-1", "DUPLICATE_TROVE_ID") in reasons
    assert ("bad-b", "UNKNOWN_BRANCH") in reasons
    assert res["summary"]["valid_troves"] == 1


def test_missing_clock_or_clock_mismatch_fails_closed():
    gas_no_now = GasContext(base_fee_gwei=D("0.1"), hype_price_usd=D("60"), timestamp_ms=NOW - 300, now_ms=None)
    r1 = evaluate_felix_cdps([_trove("t1", "WHYPE", "180", "10000")], _std_prices(), gas_no_now)
    assert r1["status"] == "FAIL_CLOSED"
    assert "MISSING_CLOCK" in r1["fail_closed_reasons"]

    r2 = evaluate_felix_cdps([_trove("t1", "WHYPE", "180", "10000")], _std_prices(), _std_gas(now_ms=NOW), now_ms=NOW + 1)
    assert r2["status"] == "FAIL_CLOSED"
    assert "CLOCK_MISMATCH" in r2["fail_closed_reasons"]


@pytest.mark.parametrize(
    "gas_kwargs,expected_reason",
    [
        ({"age_ms": 20_000}, "STALE_GAS_CONTEXT"),
        ({"age_ms": -10}, "FUTURE_GAS_CONTEXT"),
        ({"hype_price_usd": "0"}, "NON_POSITIVE_HYPE_PRICE"),
        ({"hype_price_usd": "-5"}, "NON_POSITIVE_HYPE_PRICE"),
        ({"hype_price_usd": "NaN"}, "INVALID_HYPE_PRICE"),
        ({"base_fee_gwei": "-0.1"}, "NEGATIVE_BASE_FEE_GWEI"),
        ({"base_fee_gwei": "Infinity"}, "INVALID_BASE_FEE_GWEI"),
        ({"atom_priority_gwei_min": "4500", "atom_priority_gwei_max": "3500"}, "ATOM_PRIORITY_RANGE_INVERTED"),
        ({"block_gas_limit": 0}, "INVALID_BLOCK_GAS_LIMIT"),
    ],
)
def test_invalid_gas_context_fails_closed(gas_kwargs, expected_reason):
    res = evaluate_felix_cdps([_trove("t1", "WHYPE", "180", "10000")], _std_prices(), _std_gas(**gas_kwargs))
    assert res["status"] == "FAIL_CLOSED"
    assert expected_reason in res["fail_closed_reasons"]
    assert res["batch_plans"] == []


@pytest.mark.parametrize("forbidden_key", ["private_key", "api_key", "customer_id", "email", "mnemonic"])
def test_three_plane_isolation_rejects_secret_or_customer_fields(forbidden_key):
    bad_trove = {
        "trove_id": "t-1",
        "branch": "WHYPE",
        "collateral_qty": "180",
        "debt_feusd": "10000",
        "timestamp_ms": NOW - 500,
        forbidden_key: "redacted-val",
    }
    with pytest.raises(ThreePlaneIsolationError):
        evaluate_felix_cdps([bad_trove], _std_prices(), _std_gas())


def test_raw_hex_addresses_and_hex64_masked_in_outputs():
    raw_addr = "0x" + "ab" * 20
    raw_h64 = "0x" + "cd" * 32
    assert mask_addresses(raw_addr) == "0xabab...abab"
    assert mask_addresses(raw_h64).startswith("[redacted64]-")

    troves = [_trove(f"trove-{raw_addr}", "WHYPE", "180", "10000", owner_label=raw_h64)]
    res = evaluate_felix_cdps(troves, _std_prices(), _std_gas())
    blob = json.dumps(res)
    assert raw_addr not in blob
    assert raw_h64 not in blob
    assert verify_felix_cdp_plan(res) is True


def test_branch_spec_and_watcher_config_guardrails():
    with pytest.raises(ValueError):
        BranchSpec(branch="WHYPE", mcr=D("1.00"), ccr=D("1.50"))
    with pytest.raises(ValueError):
        BranchSpec(branch="WHYPE", mcr=D("1.60"), ccr=D("1.50"))
    with pytest.raises(ValueError):
        BranchSpec(branch="WHYPE", mcr=D("1.20"), ccr=D("1.50"), gas_compensation_feusd=D("-1"))
    with pytest.raises(ValueError):
        BranchSpec(branch="WHYPE", mcr=D("1.20"), ccr=D("1.50"), coll_gas_comp_rate=D("1.0"))
    with pytest.raises(ValueError):
        WatcherConfig(priority_mode="INVALID_MODE")
    with pytest.raises(ValueError):
        WatcherConfig(atom_win_probability=D("0"))
    assert default_branch_specs(gas_compensation_feusd=D("200"))["UBTC"].gas_compensation_feusd == D("200")


# ===========================================================================
# 9. Determinism, plan_sha256 Verification & prove_causality (prefix_sha256)
# ===========================================================================


def test_evaluate_felix_cdps_deterministic_across_input_order():
    troves, prices, gas = sample_felix_cdp_book()
    r1 = evaluate_felix_cdps(troves, prices, gas)
    r2 = evaluate_felix_cdps(list(reversed(troves)), dict(reversed(list(prices.items()))), gas)
    assert r1["plan_sha256"] == r2["plan_sha256"]
    assert r1 == r2
    assert verify_felix_cdp_plan(r1) is True


def test_verify_felix_cdp_plan_detects_tampering():
    troves, prices, gas = sample_felix_cdp_book()
    res = evaluate_felix_cdps(troves, prices, gas)
    assert verify_felix_cdp_plan(res) is True

    tampered = deepcopy(res)
    tampered["summary"]["expected_net_profit_usd"] = "999999"
    assert verify_felix_cdp_plan(tampered) is False

    flipped = deepcopy(res)
    flipped["live_order_capable"] = True
    assert verify_felix_cdp_plan(flipped) is False

    bad_hash = deepcopy(res)
    bad_hash["plan_sha256"] = "0" * 64
    assert verify_felix_cdp_plan(bad_hash) is False


def test_prove_causality_default_zero_args_passes():
    proof = prove_causality()
    assert proof["passed"] is True
    assert proof["offending_index"] is None
    assert proof["frame_count"] == 6
    assert proof["cuts_checked"] == [1, 2, 3, 4, 5]
    assert re.fullmatch(r"[0-9a-f]{64}", proof["prefix_sha256"])
    assert "future_crash_30pct" in proof["perturbations_checked"]
    assert "future_crash_50pct" in proof["perturbations_checked"]
    assert "corrupt_future_oracle" in proof["perturbations_checked"]


def test_future_price_shock_never_leaks_into_prior_bars():
    frames = sample_causal_frames()
    baseline_digests = felix_cdp_digest_series(frames)

    shocked = deepcopy(frames)
    # Inject catastrophic -40% crash into bar 3, 4, 5
    for idx in (3, 4, 5):
        for k, px in shocked[idx]["prices"].items():
            if k != "feUSD":
                shocked[idx]["prices"][k] = OraclePrice(px.asset, px.price_usd * D("0.60"), px.timestamp_ms)
    shocked_digests = felix_cdp_digest_series(shocked)

    # Prefix bars 0, 1, 2 MUST be bit-for-bit identical; suffix bars 3..5 MUST differ
    assert shocked_digests[:3] == baseline_digests[:3]
    assert shocked_digests[3:] != baseline_digests[3:]


def test_prove_causality_negative_control_catches_lookahead_leak():
    frames = sample_causal_frames()

    def leaky_series(seq):
        # Deliberately peeks at the minimum WHYPE price across the entire sequence (lookahead leak!)
        min_whype = min(
            D(str(f["prices"]["WHYPE"].price_usd if isinstance(f["prices"]["WHYPE"], OraclePrice) else f["prices"]["WHYPE"]["price_usd"]))
            for f in seq
            if isinstance(f.get("prices"), dict) and "WHYPE" in f["prices"] and str(
                f["prices"]["WHYPE"].price_usd if isinstance(f["prices"]["WHYPE"], OraclePrice) else f["prices"]["WHYPE"]["price_usd"]
            ) != "NaN"
        )
        base = felix_cdp_digest_series(seq)
        leak_int = int(min_whype * D("1000000"))
        return [d ^ leak_int for d in base]

    proof = prove_causality(frames, series_fn=leaky_series)
    assert proof["passed"] is False
    assert proof["offending_index"] == 0


def test_replay_harness_prove_causality_integration():
    frames = sample_causal_frames()
    harness_res = harness_prove_causality(felix_cdp_digest_series, frames, cuts=[1, 2, 3, 4, 5], seed=42)
    assert harness_res["passed"] is True
    assert harness_res["offending_index"] is None
    assert len(harness_res["prefix_sha256"]) == 5


def test_felix_cdp_digest_series_handles_malformed_future_frame_safely():
    frames = sample_causal_frames()
    good = felix_cdp_digest_series(frames[:3])
    corrupted = frames[:3] + [{"now_ms": frames[2]["now_ms"] - 1000, "troves": [], "prices": {}, "gas_ctx": {}}]
    observed = felix_cdp_digest_series(corrupted)
    assert observed[:3] == good
    assert len(observed) == 4


def test_prove_causality_rejects_fewer_than_two_frames():
    frames = sample_causal_frames()[:1]
    with pytest.raises(ValueError):
        prove_causality(frames)


# ===========================================================================
# 10. Offline CLI & Atomic JSON Report Verification
# ===========================================================================


def test_cli_offline_sample_writes_atomic_verified_json(tmp_path, capsys):
    out_path = tmp_path / "nested" / "felix_cdp_watcher.json"
    rc = main(["--offline-sample", "--out", str(out_path)])
    assert rc == 0
    assert out_path.is_file()
    # Zero leftover temp files
    assert [p.name for p in out_path.parent.iterdir()] == ["felix_cdp_watcher.json"]

    raw = out_path.read_text(encoding="utf-8")
    report = json.loads(raw)
    assert verify_felix_cdp_report(report) is True
    assert verify_felix_cdp_plan(report["evaluation"]) is True
    assert verify_cliff_ladder(report["cliff_ladder"]) is True
    assert report["causality_proof"]["passed"] is True

    stdout_summary = json.loads(capsys.readouterr().out.strip())
    assert stdout_summary["out_file"] == "felix_cdp_watcher.json"
    assert stdout_summary["report_sha256"] == report["report_sha256"]
    assert stdout_summary["causality_passed"] is True


def test_cli_report_contains_zero_secrets_addresses_or_raw_host_paths(tmp_path):
    out_path = tmp_path / "felix_cdp_watcher.json"
    assert main(["--offline-sample", "--out", str(out_path)]) == 0
    raw = out_path.read_text(encoding="utf-8")

    assert not re.search(r"0x[0-9a-fA-F]{64}", raw)
    assert not re.search(r"0x[0-9a-fA-F]{40}", raw)
    assert str(tmp_path) not in raw
    assert str(tmp_path).replace("\\", "/") not in raw
    assert not re.search(r"(?:[A-Za-z]:\\Users\\|/Users/|/home/|/root/)", raw)


def test_cli_output_byte_for_byte_deterministic_for_fixed_clock(tmp_path):
    p1 = tmp_path / "run1.json"
    p2 = tmp_path / "run2.json"
    assert main(["--offline-sample", "--out", str(p1), "--now-ms", str(SAMPLE_NOW_MS)]) == 0
    assert main(["--offline-sample", "--out", str(p2), "--now-ms", str(SAMPLE_NOW_MS)]) == 0
    assert p1.read_bytes() == p2.read_bytes()


def test_offline_report_covers_all_four_branches_and_seven_cliff_rungs():
    report = build_offline_watcher_report()
    assert verify_felix_cdp_report(report) is True
    assert set(report["evaluation"]["branches"].keys()) == {"WHYPE", "kHYPE", "UBTC", "UETH"}
    assert len(report["cliff_ladder"]["rungs"]) == 7
    assert report["evaluation"]["summary"]["liquidatable_troves"] >= 4
    assert report["evaluation"]["summary"]["actionable_troves"] >= 3


def test_verify_felix_cdp_report_detects_cliff_ladder_tampering():
    report = build_offline_watcher_report()
    assert verify_felix_cdp_report(report) is True
    tampered = deepcopy(report)
    tampered["cliff_ladder"]["rungs"][-1]["liquidatable_trove_count"] = 999
    assert verify_felix_cdp_report(tampered) is False


def test_cli_stdout_never_leaks_parent_host_path(tmp_path, capsys):
    out_path = tmp_path / "felix_cdp_watcher.json"
    assert main(["--offline-sample", "--out", str(out_path)]) == 0
    out_str = capsys.readouterr().out
    assert str(tmp_path) not in out_str
    assert str(tmp_path).replace("\\", "/") not in out_str
