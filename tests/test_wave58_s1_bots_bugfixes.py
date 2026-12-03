"""Wave 58 PR-A1 — Stage 1 bot bug-fix regression pins (Pure Lane A, offline, no network).

Python side of the Wave 58 S1 fixes: the Euler V2 discount in ``apex/firepit_preliq_evc_engine.py`` plus static
source pins on the JS bots (HyperCore precompile addresses, Sky Clipper / Fluid selectors, Sui GraphQL schema,
UniV4 dynamic-fee flag source, PGA chain coverage). The behavioural JS tests live next to each bot
(``*/test/unit/wave58_*.test.mjs``).
"""

from __future__ import annotations

import re
from decimal import Decimal as D
from pathlib import Path

import pytest

from apex.firepit_preliq_evc_engine import (
    EulerEvcLiquidationOpportunity,
    evaluate_euler_evc_liquidation,
)

ROOT = Path(__file__).resolve().parents[1]
NOW_MS = 1_795_996_800_000


def _src(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _euler(hf: D, max_discount: D) -> EulerEvcLiquidationOpportunity:
    return EulerEvcLiquidationOpportunity(
        opportunity_id=f"w58-{hf}",
        chain="ethereum",
        evault_id="ev-w58",
        owner_address="0x1234567890abcdef1234567890abcdef12345678",
        sub_account_id=3,
        collateral_value_usd=hf * D("100000"),
        debt_value_usd=D("80000"),
        liquidation_ltv=D("0.80"),
        max_discount=max_discount,
        liquidation_cool_off_s=D("1"),
        last_status_check_ms=NOW_MS - 5_000,
        dex_swap_fee_bps=D("1"),
        dex_slippage_bps=D("1"),
        gas_cost_usd=D("0.10"),
        timestamp_ms=NOW_MS,
    )


@pytest.mark.parametrize(
    ("hf", "max_d", "expected"),
    [
        (D("0.99"), D("0.15"), D("0.01")),
        (D("0.95"), D("0.15"), D("0.05")),
        (D("0.90"), D("0.15"), D("0.10")),
        (D("0.80"), D("0.15"), D("0.15")),
        (D("0.10"), D("0.20"), D("0.20")),
    ],
)
def test_euler_v2_discount_is_min_one_minus_hf_and_max_discount(hf: D, max_d: D, expected: D) -> None:
    res = evaluate_euler_evc_liquidation(_euler(hf, max_d), now_ms=NOW_MS)
    assert res.health_factor == hf
    assert res.reverse_dutch_discount == expected
    # the pre-Wave-58 formula max_discount * (1 - HF) understated it by 1 / max_discount
    if hf >= D("0.90"):
        assert res.reverse_dutch_discount != max_d * (D("1") - hf)


def test_euler_breakeven_hf_matches_one_minus_required_discount() -> None:
    # HF 0.99995 -> discount 0.5 bp < 2 bp DEX cost -> skip, with a breakeven HF strictly below the current HF
    res = evaluate_euler_evc_liquidation(_euler(D("0.99995"), D("0.15")), now_ms=NOW_MS)
    assert res.executable is False
    assert res.breakeven_health_factor is not None
    assert res.breakeven_health_factor < res.health_factor


def test_hypercore_read_precompile_addresses_are_not_off_by_one() -> None:
    src = _src("hypercore_evm_arb/precompile_reader.mjs")
    m = re.search(r"export const PRECOMPILE_ADDRESSES = Object\.freeze\(\{(.*?)\}\);", src, re.S)
    assert m, "PRECOMPILE_ADDRESSES block missing"
    block = m.group(1)
    assert 'markPx: "0x0000000000000000000000000000000000000806"' in block
    assert 'oraclePx: "0x0000000000000000000000000000000000000807"' in block
    assert 'spotPx: "0x0000000000000000000000000000000000000808"' in block
    assert 'l1BlockNumber: "0x0000000000000000000000000000000000000809"' in block
    assert 'bbo: "0x000000000000000000000000000000000000080e"' in block
    env = _src("hypercore_evm_arb/env.example")
    assert "HYPERCORE_ARB_PRECOMPILE_MARK_PX=0x0000000000000000000000000000000000000806" in env
    router = _src("deploy/ofa_intent_solver_router.mjs")
    assert '"0x0000000000000000000000000000000000000806", // markPx' in router
    assert '"0x0000000000000000000000000000000000000809", // l1BlockNumber' in router


def test_hypercore_pool_registry_matches_verified_mev_bot_registry() -> None:
    src = _src("hypercore_evm_arb/dislocation_scanner.mjs")
    # 0xe712 HyperSwap WHYPE/USDC is the 30 bp pool; 0x0d6e/0x3a36 are WHYPE/UBTC (not PURR/USDC)
    assert re.search(r'poolId: "hyperswap_WHYPE_USDC_30bp".*?feeBp: 30n', src, re.S)
    assert re.search(r'pair: "WHYPE/UBTC",\s+dex: "PRJX",\s+poolKind: "v3",\s+address: "0x0d6ecb912b6ee160e95bc198b618acc1bcb92525"', src)
    assert re.search(r'poolId: "nest_kHYPE_WHYPE_alg".*?baseIsToken0: false', src, re.S)
    assert "hyperswap_PURR_USDC_30bp" not in src and "laminar_UETH_USDC_v2" not in src


def test_selectors_and_sui_graphql_schema_pins() -> None:
    sky = _src("keepers_evm/sky_bark_redo.mjs")
    assert 'clipperStatus: "0x5c622a0e"' in sky  # Clipper.getStatus(uint256)
    assert 'clipperStatus: "0x42d21ef7"' not in sky
    assert "elapsedS > tail" in sky
    fluid = _src("univ4_fluid_bot/fluid_dex_scanner.mjs")
    assert 'FLUID_VAULT_ENTIRE_DATA_SELECTOR = "0x09c062e2"' in fluid
    sui = _src("sui_mev_bot/sui_rpc.mjs")
    assert "balance(coinType: $coinType)" in sui and "balance(type:" not in sui
    assert "checkpoint(sequenceNumber: $seq)" in sui and "checkpoint(id:" not in sui
    assert "simulateTransaction(transaction: $transaction, checksEnabled: true, doGasSelection: true)" in sui
    assert "export const DEFAULT_RPC_URL = DEFAULT_GRAPHQL_URL;" in sui


def test_pga_chain_coverage_and_no_live_fixture_bid() -> None:
    pga = _src("pga_gas_optimizer/pga_runner.mjs")
    assert "export const DEFAULT_CHAINS = Object.freeze([999, 43114, 196, 14, 9745, 1, 8453, 42161]);" in pga
    assert 'mode === "sample" ? SAMPLE_NEXTGEN_INPUTS : liveNextgenInputs(chainAdvs, cfg)' in pga
    assert "ETH_L1_MIN_NET_PROFIT_USD_MICROS = 3_000_000n" in pga
    assert "SUB_CENT_MIN_NET_PROFIT_USD_MICROS = 80_000n" in pga


def test_touched_bots_stay_disarmed() -> None:
    assert "export const BROADCAST_CAPABLE = false;" in _src("hypercore_evm_arb/rpc_safety.mjs")
    assert "export const LIVE_BROADCAST_CAPABLE = false;" in _src("sui_mev_bot/gas_coin_pool_n16.mjs")
    assert "export const LIVE_BROADCAST_CAPABLE = false;" in _src("keepers_evm/keeper_runner.mjs")
