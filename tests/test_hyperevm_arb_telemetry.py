"""Comprehensive test suite for apex.hyperevm_arb_telemetry (Wave 13-C, pure Lane A).

Covers:
  1. Module boundaries, purity, and static zero-trust invariants (no apex.live, no keys, no private RPCs).
  2. Verified Kit v2.2 31-pool registry (24 v2.1 + 7 v2.2 additions) + WOOFi PMM spec integrity.
  3. Pure-Python ABI decoding: 7-tuple UniV3 slot0 (224B) vs 6-tuple Slipstream/Hybra V4 slot0 (192B),
     Algebra globalState (192B & 224B), negative int24 sign-extension, and fail-closed rejection.
  4. 45-byte EIP-1167 minimal-proxy detection, implementation extraction, PUSH4 callback scanning,
     and rejection of malformed/truncated/zero-address bytecode.
  5. Exact-Decimal CL price/virtual-reserve math and read-only injected RPC observation fetcher.
  6. WOOFi PMM sPMM quoting, paused-pool fail-closed gate, and 50% pool_size(token_out) inventory cap.
  7. 2-pool DEX<->DEX spreads, WOOFi<->DEX spreads, and multi-hub (WHYPE, USDC, USDT0) 3-hop cycles
     with canonical cyclic-rotation deduplication (USDC -> KNTQ -> WHYPE -> USDC, etc.) and ranking.
  8. Analytical L-seeded + 2-round golden-section continuous sizer ($25-$250,000) beating fixed
     $100-$10,000 grid on both shallow ($40) and whale ($80,000) dislocations, Morpho 0 bp vs
     HyperLend 4 bp flash lender choice, priority bid (30% default, 50% hard cap), and exact PnL conservation.
  9. Fail-closed validation (NaN, Inf, float, bool, negative/zero price/liquidity, stale/future clock,
     locked pool, Three-Plane forbidden keys, host-path & URL credential scrubbing).
 10. Tamper-evident SHA-256 snapshot verification, replay_harness prefix_sha256 causality proof
     (including negative lookahead control), and atomic --offline-sample CLI verification.
"""
from __future__ import annotations

import ast
import json
import subprocess
import sys
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path

import pytest

from apex import hyperevm_arb_telemetry as hat
from apex.replay_harness import prove_causality as harness_prove_causality

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_798_675_200_000
SEEN = NOW - 500
HYBRA_IMPL = "0xa421f7aada7d11eb6002bc53090fb8d5409552ab"

PRICES = {
    "WHYPE": D("61.80"),
    "USDC": D("1.00"),
    "USDT0": D("0.9988"),
    "UBTC": D("60800.00"),
    "UETH": D("1700.00"),
    "kHYPE": D("63.57"),
    "KNTQ": D("0.85"),
}


def _make_pool(
    label: str,
    token0: str,
    token1: str,
    price_0_in_1: D,
    depth_usd: D,
    fee_ppm: int,
    *,
    dex: str = "projectx",
    address: str | None = None,
    observed_ms: int = SEEN,
    unlocked: bool = True,
    state_kind: str = hat.STATE_KIND_V3_7TUPLE,
    callback: str = "uniswapV3SwapCallback",
    prices: dict[str, D] | None = None,
) -> hat.PoolObservation:
    px_map = prices or PRICES
    d0 = hat.TOKENS_V22[token0].decimals
    d1 = hat.TOKENS_V22[token1].decimals
    sp = hat.price_to_sqrt_price_x96(price_0_in_1, d0, d1)
    liq = hat._liquidity_for_depth_usd(depth_usd, sp, d0, d1, px_map[token0])
    addr = address or (hat.POOLS_BY_LABEL[label].address if label in hat.POOLS_BY_LABEL else "0x" + "11" * 20)
    return hat.PoolObservation(
        label=label,
        dex=dex,
        address=addr,
        token0=token0,
        token1=token1,
        decimals0=d0,
        decimals1=d1,
        sqrt_price_x96=sp,
        liquidity=liq,
        fee_ppm=fee_ppm,
        observed_ms=observed_ms,
        tick=0,
        unlocked=unlocked,
        state_kind=state_kind,
        callback=callback,
    )


def _gas_policy(**kw) -> hat.GasPolicy:
    base = dict(
        observed_ms=SEEN,
        base_fee_gwei=D("0.15"),
        hype_usd=D("61.80"),
        priority_bid_share=D("0.30"),
        priority_floor_gwei=D("0.01"),
        max_priority_gwei=D("50000"),
        max_priority_spend_usd=D("250"),
        daily_priority_budget_left_usd=D("250"),
        daily_gas_budget_left_hype=D("0.50"),
        min_profit_usd=D("0.50"),
        max_tx_gas=2_500_000,
        block_gas_limit=3_000_000,
        max_gas_gwei=D("2.0"),
    )
    base.update(kw)
    return hat.GasPolicy(**base)


def _woofi_state(**kw) -> hat.WoofiPoolState:
    base = dict(
        paused=False,
        observed_ms=SEEN,
        pool_sizes={"WHYPE": D("10000"), "USDC": D("500000"), "USDT0": D("300000")},
        quotes=(
            hat.WoofiQuote("WHYPE", "USDC", D("61.50"), D("2.0"), D("2e-8"), D("0")),
        ),
    )
    base.update(kw)
    return hat.WoofiPoolState(**base)


# ===========================================================================
# 1. Module Boundaries, Constants & Static Purity
# ===========================================================================
def test_module_offline_and_isolation_constants():
    assert hat.PAPER_SHADOW_ONLY is True
    assert hat.LIVE_ORDER_CAPABLE is False
    assert hat.THREE_PLANE_ISOLATED is True
    assert hat.SCHEMA == "apex.hyperevm_arb_telemetry.v1"
    assert hat.KIT_VERSION == "2.2"
    assert hat.CHAIN_ID == 999


def test_module_has_zero_live_or_signing_imports():
    src = (ROOT / "apex" / "hyperevm_arb_telemetry.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden = {
        "apex.live", "web3", "eth_account", "eth_keys", "ccxt", "hyperliquid",
        "solana", "solders", "mnemonic", "ecdsa", "coincurve", "keyring",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in forbidden
                assert not alias.name.startswith("apex.live")
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in forbidden
            assert not node.module.startswith("apex.live")


def test_module_has_no_private_rpc_urls_or_hex64_literals():
    src = (ROOT / "apex" / "hyperevm_arb_telemetry.py").read_text(encoding="utf-8")
    assert not hat._HEX64_RE.search(src)
    for banned in ("alchemy.com", "infura.io", "chainstack.com", "quicknode.pro", "helius-rpc.com", "drpc.org"):
        assert banned not in src.lower()


# ===========================================================================
# 2. Verified Kit v2.2 31-Pool & WOOFi PMM Registry
# ===========================================================================
def test_registry_has_exact_24_v21_plus_7_v22_equals_31_unique_pools():
    assert len(hat.POOLS_V21) == 24
    assert len(hat.POOLS_V22_ADDED) == 7
    assert len(hat.POOLS_V22) == 31
    assert len(hat.POOLS_BY_LABEL) == 31
    assert len(hat.POOLS_BY_ADDRESS) == 31


def test_all_7_v22_verified_pools_match_exact_onchain_addresses_and_types():
    expected = {
        "hybra4_WHYPE_USDC": ("0x4c3078122fe4f946a6dd3bff487c19661dea9314", hat.STATE_KIND_SLIPSTREAM_6TUPLE, True),
        "upheaval_WHYPE_USDT0_500": ("0x6df19a40aaf19d01c2616a1765d4d2a4842bffaf", hat.STATE_KIND_V3_7TUPLE, False),
        "kitten_WHYPE_USDC_base": ("0x12df9913e9e08453440e3c4b1ae73819160b513e", hat.STATE_KIND_ALGEBRA, False),
        "hyperswap_WHYPE_USDC_3000": ("0xe712d505572b3f84c1b4deb99e1beab9dd0e23c9", hat.STATE_KIND_V3_7TUPLE, False),
        "hybra4_WHYPE_USDT0": ("0xc22fad66665343d385608cc45d2e1484f9ba8d6b", hat.STATE_KIND_SLIPSTREAM_6TUPLE, True),
        "nest_KNTQ_USDC": ("0xf4106e8f30bfec809ac92c2508a363cb8fb90556", hat.STATE_KIND_ALGEBRA, False),
        "prjx_KNTQ_WHYPE_10000": ("0xd19a88824a363e9291a6d0fc3baafa93aafc12c5", hat.STATE_KIND_V3_7TUPLE, False),
    }
    for label, (addr, state_kind, is_proxy) in expected.items():
        spec = hat.POOLS_BY_LABEL[label]
        assert spec.address.lower() == addr.lower()
        assert len(spec.address) == 42
        assert spec.state_kind == state_kind
        assert spec.is_eip1167_proxy is is_proxy
        assert spec.cohort == "v2.2_added"
        assert spec.callback in hat.SUPPORTED_CALLBACKS.values()


def test_every_pool_in_31_pool_registry_has_sorted_token_addresses_and_known_factory():
    for spec in hat.POOLS_V22:
        assert spec.dex in hat.FACTORIES_V22
        assert spec.token0 in hat.TOKENS_V22
        assert spec.token1 in hat.TOKENS_V22
        t0_addr = hat.TOKENS_V22[spec.token0].address.lower()
        t1_addr = hat.TOKENS_V22[spec.token1].address.lower()
        assert t0_addr < t1_addr, f"{spec.label}: token0 ({spec.token0}) must sort before token1 ({spec.token1})"
        assert len(spec.address) == 42 and spec.address.startswith("0x")
        assert spec.callback in hat.SUPPORTED_CALLBACKS.values()


def test_woofi_pmm_registry_spec_exact_addresses_and_caps():
    assert hat.WOOFI_PMM.router_v2 == "0x4c4AF8DBc524681930a27b2F1Af5bcC8062E6fB7"
    assert hat.WOOFI_PMM.pool_v2 == "0x5520385bFcf07Ec87C4c53A7d8d65595Dff69FA4"
    assert hat.WOOFI_PMM.max_inventory_fraction == D("0.50")
    assert hat.WOOFI_PMM.step_kind == 3
    assert hat.WOOFI_PMM.paused_selector == "0x5c975abb"
    assert hat.WOOFI_PMM.pool_size_selector == "0xfa75d160"
    assert hat.WOOFI_PMM.query_selector == "0xf58a435f"


def test_kntq_and_core_tokens_verified_decimals():
    assert hat.TOKENS_V22["WHYPE"].decimals == 18
    assert hat.TOKENS_V22["USDC"].decimals == 6
    assert hat.TOKENS_V22["USDT0"].decimals == 6
    assert hat.TOKENS_V22["UBTC"].decimals == 8
    assert hat.TOKENS_V22["UETH"].decimals == 18
    assert hat.TOKENS_V22["kHYPE"].decimals == 18
    assert hat.TOKENS_V22["KNTQ"].decimals == 18
    assert hat.TOKENS_V22["KNTQ"].address.lower() == "0x000000000000780555bd0bca3791f89f9542c2d6"


# ===========================================================================
# 3. ABI Decoders: 7-Tuple UniV3 (224B) vs 6-Tuple Slipstream (192B) & Algebra
# ===========================================================================
def test_slot0_7tuple_univ3_encode_decode_parity():
    sp = hat.price_to_sqrt_price_x96(D("61.80"), 18, 6)
    payload = hat.encode_slot0_univ3(sp, -235_065, 12, 64, 128, 17, True)
    assert len(bytes.fromhex(payload[2:])) == 224
    s0 = hat.decode_slot0_univ3(payload)
    assert s0.sqrt_price_x96 == sp
    assert s0.tick == -235_065
    assert s0.observation_index == 12
    assert s0.observation_cardinality == 64
    assert s0.observation_cardinality_next == 128
    assert s0.fee_protocol == 17
    assert s0.unlocked is True
    assert s0.tuple_len == 7
    assert s0.kind == hat.STATE_KIND_V3_7TUPLE


def test_slot0_6tuple_slipstream_hybra4_encode_decode_parity():
    sp = hat.price_to_sqrt_price_x96(D("61.95"), 18, 6)
    payload = hat.encode_slot0_slipstream(sp, -235_040, 3, 16, 32, True)
    assert len(bytes.fromhex(payload[2:])) == 192
    s0 = hat.decode_slot0_slipstream(payload)
    assert s0.sqrt_price_x96 == sp
    assert s0.tick == -235_040
    assert s0.observation_index == 3
    assert s0.observation_cardinality == 16
    assert s0.observation_cardinality_next == 32
    assert s0.fee_protocol is None
    assert s0.unlocked is True
    assert s0.tuple_len == 6
    assert s0.kind == hat.STATE_KIND_SLIPSTREAM_6TUPLE


def test_slot0_7tuple_vs_6tuple_sqrt_price_and_tick_parity_via_auto_dispatch():
    sp = hat.price_to_sqrt_price_x96(D("62.123456"), 18, 6)
    p7 = hat.encode_slot0_univ3(sp, -235_012, 5, 10, 20, 0, True)
    p6 = hat.encode_slot0_slipstream(sp, -235_012, 5, 10, 20, True)
    d7 = hat.decode_slot0_auto(p7)
    d6 = hat.decode_slot0_auto(p6)
    assert d7.sqrt_price_x96 == d6.sqrt_price_x96 == sp
    assert d7.tick == d6.tick == -235_012
    assert d7.unlocked == d6.unlocked is True
    assert d7.tuple_len == 7 and d6.tuple_len == 6
    assert hat.sqrt_price_x96_to_price(d7.sqrt_price_x96, 18, 6) == hat.sqrt_price_x96_to_price(d6.sqrt_price_x96, 18, 6)


def test_slot0_cross_length_mismatch_rejected():
    sp = hat.price_to_sqrt_price_x96(D("61.80"), 18, 6)
    p7 = hat.encode_slot0_univ3(sp, -100)
    p6 = hat.encode_slot0_slipstream(sp, -100)
    with pytest.raises(ValueError, match="224 bytes"):
        hat.decode_slot0_univ3(p6)
    with pytest.raises(ValueError, match="192 bytes"):
        hat.decode_slot0_slipstream(p7)


@pytest.mark.parametrize("bad_len_hex", ["0x", "0x" + "00" * 32, "0x" + "00" * 160, "0x" + "00" * 256])
def test_slot0_auto_rejects_invalid_byte_lengths(bad_len_hex):
    with pytest.raises(ValueError, match="unsupported slot0"):
        hat.decode_slot0_auto(bad_len_hex)


def test_slot0_rejects_zero_sqrt_price_and_non_canonical_bool_and_tick_overflow():
    # Zero sqrtPriceX96
    zero_sp = "0x" + "00" * 224
    with pytest.raises(ValueError, match="strictly positive"):
        hat.decode_slot0_univ3(zero_sp)
    # Non-canonical bool word (=2)
    sp = hat.price_to_sqrt_price_x96(D("61.80"), 18, 6)
    valid = bytearray(bytes.fromhex(hat.encode_slot0_univ3(sp, 100)[2:]))
    valid[-1] = 2
    with pytest.raises(ValueError, match="canonical ABI bool"):
        hat.decode_slot0_univ3(bytes(valid))
    # Unsign-extended negative tick (invalid int24)
    bad_tick = bytearray(bytes.fromhex(hat.encode_slot0_slipstream(sp, 0)[2:]))
    bad_tick[32:64] = (0x00FF0000).to_bytes(32, "big")
    with pytest.raises(ValueError, match="overflows signed int24"):
        hat.decode_slot0_slipstream(bytes(bad_tick))
    # Tick outside UniV3 bounds (+/-887272)
    oob_tick = bytearray(bytes.fromhex(hat.encode_slot0_slipstream(sp, 0)[2:]))
    oob_tick[32:64] = (900_000).to_bytes(32, "big", signed=True)
    with pytest.raises(ValueError, match="outside valid range"):
        hat.decode_slot0_slipstream(bytes(oob_tick))


def test_slot0_positive_and_boundary_ticks_decode_cleanly():
    sp = hat.price_to_sqrt_price_x96(D("1.00"), 6, 6)
    for tick in (-887_272, -1, 0, 1, 887_272):
        s7 = hat.decode_slot0_univ3(hat.encode_slot0_univ3(sp, tick))
        s6 = hat.decode_slot0_slipstream(hat.encode_slot0_slipstream(sp, tick))
        assert s7.tick == tick and s6.tick == tick


def test_algebra_global_state_6tuple_192b_decode():
    sp = hat.price_to_sqrt_price_x96(D("0.85"), 18, 6)
    payload = hat.encode_global_state_algebra(sp, -277_900, 4500, plugin_config=3, community_fee=100, unlocked=True)
    assert len(bytes.fromhex(payload[2:])) == 192
    gs = hat.decode_global_state_algebra(payload)
    assert gs.sqrt_price_x96 == sp
    assert gs.tick == -277_900
    assert gs.fee_ppm == 4500
    assert gs.plugin_config == 3
    assert gs.community_fee == 100
    assert gs.unlocked is True
    assert gs.tuple_len == 6


def test_algebra_global_state_7tuple_224b_v19_decode():
    sp = hat.price_to_sqrt_price_x96(D("61.80"), 18, 6)
    raw = b"".join((
        sp.to_bytes(32, "big"),
        (-235_000).to_bytes(32, "big", signed=True),
        (2900).to_bytes(32, "big"),
        (7).to_bytes(32, "big"),
        (10).to_bytes(32, "big"),
        (20).to_bytes(32, "big"),
        (1).to_bytes(32, "big"),
    ))
    gs = hat.decode_global_state_algebra(raw)
    assert gs.sqrt_price_x96 == sp
    assert gs.tick == -235_000
    assert gs.fee_ppm == 2900
    assert gs.unlocked is True
    assert gs.tuple_len == 7


def test_algebra_global_state_rejects_bad_length_and_zero_price():
    with pytest.raises(ValueError, match="192 or 224 bytes"):
        hat.decode_global_state_algebra("0x" + "00" * 128)
    with pytest.raises(ValueError, match="strictly positive"):
        hat.decode_global_state_algebra("0x" + "00" * 192)


# ===========================================================================
# 4. EIP-1167 Minimal-Proxy Detection & Bytecode Inspection
# ===========================================================================
def test_eip1167_proxy_exact_45byte_hybra4_extraction():
    code = "0x363d3d373d3d3d363d73a421f7aada7d11eb6002bc53090fb8d5409552ab5af43d82803e903d91602b57fd5bf3"
    assert hat.build_eip1167_bytecode(HYBRA_IMPL) == code
    assert hat.extract_eip1167_implementation(code) == HYBRA_IMPL
    info = hat.parse_eip1167_proxy(code)
    assert info.is_proxy is True
    assert info.implementation == HYBRA_IMPL
    assert info.bytecode_len == 45
    assert info.reason is None


def test_eip1167_proxy_accepts_bytes_and_uppercase_hex():
    code = "0x" + hat.EIP1167_PREFIX_HEX.upper() + HYBRA_IMPL[2:].upper() + hat.EIP1167_SUFFIX_HEX.upper()
    assert hat.extract_eip1167_implementation(code) == HYBRA_IMPL
    assert hat.extract_eip1167_implementation(bytes.fromhex(code[2:])) == HYBRA_IMPL


@pytest.mark.parametrize(
    "bad_code,expected_reason",
    [
        ("0x", "EMPTY_BYTECODE"),
        ("0x363d3d373d3d3d363d73a421f7aada7d11eb6002bc53090fb8d5409552ab5af43d82803e903d91602b57fd5b", "NOT_45_BYTES"),
        ("0x363d3d373d3d3d363d73a421f7aada7d11eb6002bc53090fb8d5409552ab5af43d82803e903d91602b57fd5bf300", "NOT_45_BYTES"),
        ("0x373d3d373d3d3d363d73a421f7aada7d11eb6002bc53090fb8d5409552ab5af43d82803e903d91602b57fd5bf3", "INVALID_EIP1167_PREFIX"),
        ("0x363d3d373d3d3d363d73a421f7aada7d11eb6002bc53090fb8d5409552ab5af43d82803e903d91602b57fd5bf4", "INVALID_EIP1167_SUFFIX"),
        ("0x" + hat.EIP1167_PREFIX_HEX + "00" * 20 + hat.EIP1167_SUFFIX_HEX, "ZERO_IMPLEMENTATION_ADDRESS"),
    ],
)
def test_eip1167_rejects_invalid_truncated_altered_or_zero_impl_bytecode(bad_code, expected_reason):
    assert hat.extract_eip1167_implementation(bad_code) is None
    info = hat.parse_eip1167_proxy(bad_code)
    assert info.is_proxy is False
    assert info.implementation is None
    assert info.reason is not None and expected_reason in info.reason


@pytest.mark.parametrize("malformed", ["0x123", "0xZZZZ", "not-hex", 12345])
def test_eip1167_rejects_malformed_hex_fail_closed(malformed):
    with pytest.raises(ValueError):
        hat.extract_eip1167_implementation(malformed)  # type: ignore[arg-type]
    info = hat.parse_eip1167_proxy(malformed)  # type: ignore[arg-type]
    assert info.is_proxy is False
    assert info.reason is not None and "INVALID_HEX" in info.reason


def test_push4_selector_scanner_skips_push_immediates_and_finds_callbacks():
    # PUSH32 containing fake PUSH4 + uniswapV3SwapCallback bytes, followed by real PUSH4 pancakeV3SwapCallback
    fake_push32 = bytes([0x7F]) + bytes([0x63, 0xFA, 0x46, 0x1E, 0x33]) + b"\x00" * 27
    real_push4 = bytes([0x63, 0x23, 0xA6, 0x9E, 0x75, 0x50])
    sels = hat.extract_push4_selectors(fake_push32 + real_push4)
    assert "0x23a69e75" in sels
    assert "0xfa461e33" not in sels


def test_inspect_pool_bytecode_follows_eip1167_proxy_and_refuses_missing_impl():
    proxy = hat.build_eip1167_bytecode(HYBRA_IMPL)
    impl_code = "0x63fa461e3350"  # PUSH4 uniswapV3SwapCallback, POP
    no_impl = hat.inspect_pool_bytecode(proxy)
    assert no_impl.ok is False
    assert no_impl.is_eip1167_proxy is True
    assert "EIP1167_IMPL_BYTECODE_REQUIRED" in no_impl.reasons

    ok = hat.inspect_pool_bytecode(proxy, impl_bytecode=impl_code)
    assert ok.ok is True
    assert ok.is_eip1167_proxy is True
    assert ok.implementation == HYBRA_IMPL
    assert ok.callback == "uniswapV3SwapCallback"
    assert ok.is_algebra is False


def test_inspect_pool_bytecode_rejects_ambiguous_or_unsupported_callbacks():
    unsupported = hat.inspect_pool_bytecode("0x63deadbeef50")
    assert unsupported.ok is False
    assert "NO_SUPPORTED_SWAP_CALLBACK" in unsupported.reasons

    ambiguous = hat.inspect_pool_bytecode("0x63fa461e3350632c8958f650")
    assert ambiguous.ok is False
    assert any("AMBIGUOUS_CALLBACKS" in r for r in ambiguous.reasons)


# ===========================================================================
# 5. Exact-Decimal CL Math & Read-Only Injected RPC Fetcher
# ===========================================================================
def test_sqrt_price_and_virtual_reserves_exact_identity():
    px = D("61.80")
    sp = hat.price_to_sqrt_price_x96(px, 18, 6)
    recovered = hat.sqrt_price_x96_to_price(sp, 18, 6)
    assert abs(recovered - px) < D("1e-12")

    liq = hat._liquidity_for_depth_usd(D("500000"), sp, 18, 6, D("61.80"))
    x_h, y_h = hat.compute_pool_virtual_reserves(sp, liq, 18, 6)
    # Exact CL identity: x_human * P_{0->1} == y_human
    assert abs(x_h * recovered - y_h) < D("1e-10")
    assert abs(x_h * D("61.80") - D("500000")) < D("1")


def test_fetch_pool_observations_via_injected_rpc_supports_7tuple_6tuple_and_algebra():
    hybra = hat.POOLS_BY_LABEL["hybra4_WHYPE_USDC"]
    upheaval = hat.POOLS_BY_LABEL["upheaval_WHYPE_USDT0_500"]
    nest_kntq = hat.POOLS_BY_LABEL["nest_KNTQ_USDC"]

    sp_h = hat.price_to_sqrt_price_x96(D("61.90"), 18, 6)
    sp_u = hat.price_to_sqrt_price_x96(D("61.85"), 18, 6)
    sp_k = hat.price_to_sqrt_price_x96(D("0.85"), 18, 6)

    def fake_rpc(method: str, params: list):
        if method == "eth_getCode":
            addr = params[0].lower()
            if addr == hybra.address.lower():
                return hat.build_eip1167_bytecode(HYBRA_IMPL)
            if addr == HYBRA_IMPL:
                return "0x63fa461e3350"
            if addr == upheaval.address.lower():
                return "0x6323a69e7550"
            if addr == nest_kntq.address.lower():
                return "0x632c8958f650"
            return "0x"
        if method == "eth_call":
            to = params[0]["to"].lower()
            sel = params[0]["data"]
            if sel == hat.ABI_SELECTORS["liquidity"]:
                return "0x" + (10**19).to_bytes(32, "big").hex()
            if sel == hat.ABI_SELECTORS["fee"]:
                fee = 2001 if to == hybra.address.lower() else 500
                return "0x" + fee.to_bytes(32, "big").hex()
            if to == hybra.address.lower() and sel == hat.ABI_SELECTORS["slot0"]:
                return hat.encode_slot0_slipstream(sp_h, -235_000)
            if to == upheaval.address.lower() and sel == hat.ABI_SELECTORS["slot0"]:
                return hat.encode_slot0_univ3(sp_u, -235_010)
            if to == nest_kntq.address.lower() and sel == hat.ABI_SELECTORS["globalState"]:
                return hat.encode_global_state_algebra(sp_k, -277_900, 4500)
        raise RuntimeError(f"unexpected call {method} {params}")

    obs, rejected = hat.fetch_pool_observations_via_rpc(
        fake_rpc, now_ms=NOW, pools=(hybra, upheaval, nest_kntq), verify_bytecode=True
    )
    assert rejected == []
    assert len(obs) == 3
    by_lbl = {o.label: o for o in obs}
    assert by_lbl["hybra4_WHYPE_USDC"].fee_ppm == 2001
    assert by_lbl["upheaval_WHYPE_USDT0_500"].fee_ppm == 500
    assert by_lbl["nest_KNTQ_USDC"].fee_ppm == 4500


def test_fetch_pool_observations_fails_closed_on_zero_liquidity_or_locked_pool():
    prjx = hat.POOLS_BY_LABEL["prjx_WHYPE_USDC_500"]
    sp = hat.price_to_sqrt_price_x96(D("61.80"), 18, 6)

    def zero_liq_rpc(method: str, params: list):
        sel = params[0]["data"]
        if sel == hat.ABI_SELECTORS["slot0"]:
            return hat.encode_slot0_univ3(sp, -235_000, unlocked=True)
        if sel == hat.ABI_SELECTORS["fee"]:
            return "0x" + (500).to_bytes(32, "big").hex()
        if sel == hat.ABI_SELECTORS["liquidity"]:
            return "0x" + (0).to_bytes(32, "big").hex()
        raise RuntimeError("unexpected")

    obs, rej = hat.fetch_pool_observations_via_rpc(zero_liq_rpc, now_ms=NOW, pools=(prjx,))
    assert obs == []
    assert len(rej) == 1 and "ZERO_LIQUIDITY" in rej[0]["reason"]

    def locked_rpc(method: str, params: list):
        sel = params[0]["data"]
        if sel == hat.ABI_SELECTORS["slot0"]:
            return hat.encode_slot0_univ3(sp, -235_000, unlocked=False)
        if sel == hat.ABI_SELECTORS["fee"]:
            return "0x" + (500).to_bytes(32, "big").hex()
        if sel == hat.ABI_SELECTORS["liquidity"]:
            return "0x" + (10**18).to_bytes(32, "big").hex()
        raise RuntimeError("unexpected")

    obs2, rej2 = hat.fetch_pool_observations_via_rpc(locked_rpc, now_ms=NOW, pools=(prjx,))
    assert obs2 == []
    assert len(rej2) == 1 and "POOL_LOCKED" in rej2[0]["reason"]


# ===========================================================================
# 6. WOOFi PMM: Paused & 50% Inventory-Cap Fail-Closed Gates
# ===========================================================================
def test_woofi_quote_succeeds_within_50pct_inventory_cap():
    ws = _woofi_state(pool_sizes={"WHYPE": D("1000"), "USDC": D("100000")})
    # Buying WHYPE with $10,000 USDC -> ~162.5 WHYPE <= 500 WHYPE (50% of 1000)
    q = hat.quote_woofi_swap(ws, "USDC", "WHYPE", D("10000"), now_ms=NOW, token_prices_usd=PRICES)
    assert q.amount_out > D("160")
    assert q.amount_out <= q.max_allowed_out
    assert q.max_allowed_out == D("500")
    assert q.inventory_utilization <= D("0.50")


def test_woofi_quote_fails_closed_when_paused():
    ws = _woofi_state(paused=True)
    with pytest.raises(ValueError, match="WOOFI_POOL_PAUSED"):
        hat.quote_woofi_swap(ws, "USDC", "WHYPE", D("1000"), now_ms=NOW, token_prices_usd=PRICES)


def test_woofi_quote_fails_closed_above_50pct_pool_size_cap():
    # pool_size(WHYPE) = 100 -> max allowed out is 50 WHYPE (~$3,075)
    ws = _woofi_state(pool_sizes={"WHYPE": D("100"), "USDC": D("500000")})
    with pytest.raises(ValueError, match="WOOFI_INVENTORY_CAP_EXCEEDED"):
        hat.quote_woofi_swap(ws, "USDC", "WHYPE", D("4000"), now_ms=NOW, token_prices_usd=PRICES)


def test_woofi_quote_fails_closed_on_zero_pool_size_and_stale_timestamp():
    ws_zero = _woofi_state(pool_sizes={"WHYPE": D("0"), "USDC": D("500000")})
    with pytest.raises(ValueError, match="WOOFI_ZERO_LIQUIDITY"):
        hat.quote_woofi_swap(ws_zero, "USDC", "WHYPE", D("100"), now_ms=NOW, token_prices_usd=PRICES)

    ws_stale = _woofi_state(observed_ms=NOW - 10_000)
    with pytest.raises(hat.StaleTelemetryError):
        hat.quote_woofi_swap(ws_stale, "USDC", "WHYPE", D("100"), now_ms=NOW, token_prices_usd=PRICES, max_age_ms=5_000)


def test_woofi_dex_scanner_returns_zero_spreads_when_paused():
    p = _make_pool("prjx_WHYPE_USDC_500", "WHYPE", "USDC", D("62.50"), D("5000000"), 500)
    ws_paused = _woofi_state(paused=True)
    spreads, health = hat.scan_woofi_dex_spreads([p], ws_paused, token_prices_usd=PRICES, now_ms=NOW)
    assert spreads == []
    assert health["paused"] is True
    assert health["status"] == "PAUSED_FAIL_CLOSED"


def test_woofi_dex_scanner_enforces_50pct_inventory_cap_in_sizer():
    # Deep DEX pool at $62.50 vs WOOFi at $61.50 (+162 bp spread!),
    # but WOOFi only holds 40 WHYPE -> 50% cap = 20 WHYPE (~$1,230 max output)!
    p = _make_pool("prjx_WHYPE_USDC_500", "WHYPE", "USDC", D("62.50"), D("8000000"), 500)
    ws = _woofi_state(pool_sizes={"WHYPE": D("40"), "USDC": D("500000")})
    spreads, health = hat.scan_woofi_dex_spreads([p], ws, token_prices_usd=PRICES, now_ms=NOW)
    assert health["status"] == "ACTIVE"
    assert len(spreads) >= 1
    top = spreads[0]
    assert top["direction"] == "WOOFI_BUY_BASE_DEX_SELL"
    opt_usd = top["sizing"]["optimal_size_usd"]
    assert opt_usd > D("0")
    # Verify actual WOOFi output at optimal_size_usd NEVER exceeds 0.50 * 40 = 20 WHYPE
    q = hat.quote_woofi_swap(ws, "USDC", "WHYPE", opt_usd, now_ms=NOW, token_prices_usd=PRICES)
    assert q.amount_out <= D("20")


def test_woofi_dex_scanner_detects_both_directions():
    # WOOFi quotes $62.50 while DEX trades $61.50 -> DEX_BUY_BASE_WOOFI_SELL
    p = _make_pool("prjx_WHYPE_USDC_500", "WHYPE", "USDC", D("61.50"), D("5000000"), 500)
    ws = _woofi_state(
        quotes=(hat.WoofiQuote("WHYPE", "USDC", D("62.50"), D("2.0"), D("2e-8"), D("0")),),
    )
    spreads, _ = hat.scan_woofi_dex_spreads([p], ws, token_prices_usd=PRICES, now_ms=NOW)
    assert any(s["direction"] == "DEX_BUY_BASE_WOOFI_SELL" and s["sizing"]["executable"] for s in spreads)


# ===========================================================================
# 7. Multi-Hub 3-Hop Cycles & Canonical Cyclic-Rotation Deduplication
# ===========================================================================
def test_canonical_cycle_key_deduplicates_all_rotations_but_keeps_reverse_distinct():
    r1 = (("nest_KNTQ_USDC", "USDC", "KNTQ"), ("prjx_KNTQ_WHYPE_10000", "KNTQ", "WHYPE"), ("prjx_WHYPE_USDC_500", "WHYPE", "USDC"))
    r2 = (r1[1], r1[2], r1[0])
    r3 = (r1[2], r1[0], r1[1])
    rev = (("prjx_WHYPE_USDC_500", "USDC", "WHYPE"), ("prjx_KNTQ_WHYPE_10000", "WHYPE", "KNTQ"), ("nest_KNTQ_USDC", "KNTQ", "USDC"))

    assert hat.canonical_cycle_key(r1) == hat.canonical_cycle_key(r2) == hat.canonical_cycle_key(r3)
    assert hat.canonical_cycle_id(r1) == hat.canonical_cycle_id(r2) == hat.canonical_cycle_id(r3)
    assert hat.canonical_cycle_key(r1) != hat.canonical_cycle_key(rev)


def test_3hop_kntq_triangle_deduplicated_across_usdc_and_whype_hubs():
    # USDC -> KNTQ (nest_KNTQ_USDC: KNTQ cheap at $0.82)
    # KNTQ -> WHYPE (prjx_KNTQ_WHYPE_10000: KNTQ rich at 0.87/61.80)
    # WHYPE -> USDC (prjx_WHYPE_USDC_500: WHYPE at $61.80)
    # Both USDC and WHYPE are in MULTI_HUB_TOKENS, so naive hub scans find BOTH rotations!
    p_kntq_usdc = _make_pool(
        "nest_KNTQ_USDC", "KNTQ", "USDC", D("0.82"), D("80000"), 4500,
        dex="nest", state_kind=hat.STATE_KIND_ALGEBRA, callback="algebraSwapCallback",
    )
    p_kntq_whype = _make_pool(
        "prjx_KNTQ_WHYPE_10000", "KNTQ", "WHYPE", D("0.87") / D("61.80"), D("75000"), 10000,
        dex="projectx",
    )
    p_whype_usdc = _make_pool(
        "prjx_WHYPE_USDC_500", "WHYPE", "USDC", D("61.80"), D("6900000"), 500,
        dex="projectx",
    )
    cycles = hat.scan_multihub_3hop_cycles(
        [p_kntq_usdc, p_kntq_whype, p_whype_usdc],
        token_prices_usd=PRICES,
        now_ms=NOW,
    )
    # Must emit EXACTLY 1 deduplicated cycle, NOT 2 rotations (USDC-start + WHYPE-start)!
    assert len(cycles) == 1
    c = cycles[0]
    assert set(c["pools_touched"]) == {"nest_KNTQ_USDC", "prjx_KNTQ_WHYPE_10000", "prjx_WHYPE_USDC_500"}
    assert set(c["token_path"]) == {"USDC", "KNTQ", "WHYPE"}
    assert c["net_edge_bp"] > D("400")
    assert c["sizing"]["executable"] is True


def test_3hop_usdc_whype_usdt0_triangle_deduplicated_across_all_three_hubs():
    # All 3 vertices (USDC, WHYPE, USDT0) are hubs! Naive scan finds 3 identical rotations.
    p1 = _make_pool("prjx_WHYPE_USDC_500", "WHYPE", "USDC", D("61.50"), D("5000000"), 500)
    p2 = _make_pool("upheaval_WHYPE_USDT0_500", "WHYPE", "USDT0", D("62.30"), D("300000"), 500, dex="upheaval")
    p3 = _make_pool("ramses_USDC_USDT0", "USDC", "USDT0", D("1.0012"), D("350000"), 20, dex="ramses")
    cycles = hat.scan_multihub_3hop_cycles([p1, p2, p3], token_prices_usd=PRICES, now_ms=NOW)
    assert len(cycles) == 1
    assert cycles[0]["hub_token"] in ("WHYPE", "USDC", "USDT0")
    assert cycles[0]["sizing"]["executable"] is True


def test_3hop_cycles_ranked_strictly_by_net_edge_bp_times_min_leg_depth_usd():
    # Cycle A: high edge (+300 bp) on thin $10k pool -> score ~ 3,000,000
    # Cycle B: moderate edge (+80 bp) on deep $500k pool -> score ~ 40,000,000 (MUST rank #1!)
    p_whype_usdc = _make_pool("prjx_WHYPE_USDC_500", "WHYPE", "USDC", D("61.80"), D("6000000"), 500)
    # Thin KNTQ triangle
    p_kntq_usdc = _make_pool("nest_KNTQ_USDC", "KNTQ", "USDC", D("0.81"), D("10000"), 4500, dex="nest")
    p_kntq_whype = _make_pool("prjx_KNTQ_WHYPE_10000", "KNTQ", "WHYPE", D("0.86") / D("61.80"), D("10000"), 10000)
    # Deep USDT0 triangle
    p_whype_usdt = _make_pool("prjx_WHYPE_USDT0_500", "WHYPE", "USDT0", D("62.45"), D("500000"), 500)
    p_usdc_usdt = _make_pool("ramses_USDC_USDT0", "USDC", "USDT0", D("1.0010"), D("600000"), 20, dex="ramses")

    cycles = hat.scan_multihub_3hop_cycles(
        [p_whype_usdc, p_kntq_usdc, p_kntq_whype, p_whype_usdt, p_usdc_usdt],
        token_prices_usd=PRICES,
        now_ms=NOW,
    )
    assert len(cycles) == 2
    assert cycles[0]["rank_score"] > cycles[1]["rank_score"]
    assert "prjx_WHYPE_USDT0_500" in cycles[0]["pools_touched"]
    assert "nest_KNTQ_USDC" in cycles[1]["pools_touched"]
    for row in cycles:
        assert row["rank_score"] == row["net_edge_bp"] * row["min_leg_depth_usd"]


def test_3hop_never_reuses_same_pool():
    p1 = _make_pool("prjx_WHYPE_USDC_500", "WHYPE", "USDC", D("61.50"), D("500000"), 500)
    p2 = _make_pool("hybra4_WHYPE_USDC", "WHYPE", "USDC", D("63.00"), D("500000"), 500, dex="hybra4")
    # Only 2 pools on 1 pair -> zero valid 3-hop simple cycles
    cycles = hat.scan_multihub_3hop_cycles([p1, p2], token_prices_usd=PRICES, now_ms=NOW)
    assert cycles == []


# ===========================================================================
# 8. Analytical L-Seeded + 2-Round Golden-Section Continuous Sizer ($25-$250k)
# ===========================================================================
def test_sizer_beats_fixed_grid_on_shallow_40_usd_dislocation():
    # Two thin pools ($3,300 active depth each) with +500 bp dislocation (+490 bp net of 10 bp fees).
    # Exact two-pool optimum x* = D * s / 4 = 3300 * 0.049 / 4 ~= $40 (below the $100 fixed grid floor!).
    # At $100 (smallest fixed grid size), two-pool impact destroys the edge!
    p_cheap = _make_pool("prjx_WHYPE_USDC_500", "WHYPE", "USDC", D("60.00"), D("3300"), 500)
    p_rich = _make_pool("hybra4_WHYPE_USDC", "WHYPE", "USDC", D("63.00"), D("3300"), 500, dex="hybra4")
    res = hat.size_arb_route(
        [p_cheap, p_rich],
        ["USDC", "WHYPE", "USDC"],
        token_prices_usd=PRICES,
        now_ms=NOW,
        gas_policy=_gas_policy(min_profit_usd=D("0.10")),
    )
    assert res["executable"] is True
    assert D("35") <= res["optimal_size_usd"] <= D("45")
    assert res["fixed_grid_best_net_usd"] is not None
    assert res["net_executable_usd"] > res["fixed_grid_best_net_usd"]
    assert res["uplift_vs_fixed_grid_usd"] > D("0")


def test_sizer_beats_fixed_grid_on_whale_80k_dislocation():
    # Deep pools ($20,000,000 active depth each) with +170 bp dislocation (+160 bp net).
    # Exact two-pool optimum x* = D * s / 4 ~= $80,000 — 8x larger than the $10,000 legacy fixed grid cap!
    p_cheap = _make_pool("prjx_WHYPE_USDC_500", "WHYPE", "USDC", D("61.00"), D("20000000"), 500)
    p_rich = _make_pool("kitten_WHYPE_USDC_base", "WHYPE", "USDC", D("62.04"), D("20000000"), 500, dex="kittenswap")
    res = hat.size_arb_route(
        [p_cheap, p_rich],
        ["USDC", "WHYPE", "USDC"],
        token_prices_usd=PRICES,
        now_ms=NOW,
        gas_policy=_gas_policy(daily_gas_budget_left_hype=D("10"), daily_priority_budget_left_usd=D("1000")),
    )
    assert res["executable"] is True
    assert D("70000") <= res["optimal_size_usd"] <= D("90000")
    assert res["fixed_grid_best_size_usd"] == D("10000")
    assert res["net_executable_usd"] > res["fixed_grid_best_net_usd"] * D("3")
    assert res["uplift_vs_fixed_grid_usd"] > D("300")
    assert res["uplift_vs_fixed_grid_pct"] is not None and res["uplift_vs_fixed_grid_pct"] > D("200")


def test_sizer_respects_25_to_250000_continuous_bounds():
    # Enormous pools ($500M depth) with +100 bp dislocation -> unconstrained optimum > $2.5M,
    # MUST clamp cleanly at $250,000 continuous ceiling!
    p_cheap = _make_pool("prjx_WHYPE_USDC_500", "WHYPE", "USDC", D("61.00"), D("500000000"), 500)
    p_rich = _make_pool("hybra4_WHYPE_USDC", "WHYPE", "USDC", D("61.61"), D("500000000"), 500, dex="hybra4")
    res = hat.size_arb_route(
        [p_cheap, p_rich],
        ["USDC", "WHYPE", "USDC"],
        token_prices_usd=PRICES,
        now_ms=NOW,
        gas_policy=_gas_policy(daily_gas_budget_left_hype=D("20"), daily_priority_budget_left_usd=D("2000")),
    )
    assert res["executable"] is True
    assert res["optimal_size_usd"] == D("250000")
    assert res["size_domain_usd"] == [D("25"), D("250000")]


def test_sizer_exact_pnl_conservation_identity():
    p_cheap = _make_pool("prjx_WHYPE_USDC_500", "WHYPE", "USDC", D("61.20"), D("1200000"), 500)
    p_rich = _make_pool("hybra4_WHYPE_USDC", "WHYPE", "USDC", D("61.80"), D("900000"), 2001, dex="hybra4")
    res = hat.size_arb_route(
        [p_cheap, p_rich],
        ["USDC", "WHYPE", "USDC"],
        token_prices_usd=PRICES,
        now_ms=NOW,
    )
    assert res["executable"] is True
    reconstructed = (
        res["gross_usd"]
        - res["fee_drag_usd"]
        - res["flash_cost_usd"]
        - res["gas_cost_usd"]
        - res["priority_bid_usd"]
    )
    assert reconstructed == res["net_executable_usd"]
    assert res["gross_usd"] > res["fee_drag_usd"] > D("0")
    assert res["flash_cost_usd"] == D("0")  # Morpho 0 bp
    assert res["gas_cost_usd"] > D("0")
    assert res["priority_bid_usd"] > D("0")


def test_sizer_prefers_morpho_0bp_over_hyperlend_4bp_and_falls_back_when_morpho_empty():
    p_cheap = _make_pool("prjx_WHYPE_USDC_500", "WHYPE", "USDC", D("61.00"), D("2000000"), 500)
    p_rich = _make_pool("hybra4_WHYPE_USDC", "WHYPE", "USDC", D("61.50"), D("2000000"), 500, dex="hybra4")

    # Both have liquidity -> Morpho 0 bp wins
    r_morpho = hat.size_arb_route(
        [p_cheap, p_rich], ["USDC", "WHYPE", "USDC"], token_prices_usd=PRICES, now_ms=NOW
    )
    assert r_morpho["flash_lender"] == hat.MORPHO_BLUE_LENDER
    assert r_morpho["flash_fee_bp"] == D("0")
    assert r_morpho["flash_cost_usd"] == D("0")
    assert r_morpho["morpho_net_before_bid_usd"] > r_morpho["hyperlend_net_before_bid_usd"]

    # Morpho has $0 USDC, HyperLend has $4.8M USDC -> falls back to HyperLend at 4 bp
    book_hl_only = {
        hat.MORPHO_BLUE_LENDER: {"USDC": D("0")},
        hat.HYPERLEND_LENDER: {"USDC": D("4820000")},
    }
    r_hl = hat.size_arb_route(
        [p_cheap, p_rich], ["USDC", "WHYPE", "USDC"],
        token_prices_usd=PRICES, now_ms=NOW, flash_liquidity_usd=book_hl_only,
    )
    assert r_hl["executable"] is True
    assert r_hl["flash_lender"] == hat.HYPERLEND_LENDER
    assert r_hl["flash_fee_bp"] == D("4")
    assert r_hl["flash_cost_usd"] == (r_hl["optimal_size_usd"] * D("0.0004")).quantize(D("0.000001"))
    assert r_hl["net_before_bid_usd"] < r_morpho["net_before_bid_usd"]


def test_sizer_falls_back_to_hyperlend_when_morpho_cap_is_tiny():
    # Whale opportunity (~$44k optimal); Morpho only has $2,000, HyperLend has $4M -> HyperLend yields higher net!
    p_cheap = _make_pool("prjx_WHYPE_USDC_500", "WHYPE", "USDC", D("61.00"), D("12000000"), 500)
    p_rich = _make_pool("kitten_WHYPE_USDC_base", "WHYPE", "USDC", D("62.00"), D("12000000"), 500, dex="kittenswap")
    book = {
        hat.MORPHO_BLUE_LENDER: {"USDC": D("2000")},
        hat.HYPERLEND_LENDER: {"USDC": D("4000000")},
    }
    res = hat.size_arb_route(
        [p_cheap, p_rich], ["USDC", "WHYPE", "USDC"],
        token_prices_usd=PRICES, now_ms=NOW, flash_liquidity_usd=book,
        gas_policy=_gas_policy(daily_gas_budget_left_hype=D("10"), daily_priority_budget_left_usd=D("500")),
    )
    assert res["flash_lender"] == hat.HYPERLEND_LENDER
    assert res["optimal_size_usd"] > D("35000")
    assert res["hyperlend_net_before_bid_usd"] > res["morpho_net_before_bid_usd"]


def test_sizer_returns_unprofitable_when_no_flash_liquidity():
    p_cheap = _make_pool("prjx_WHYPE_USDC_500", "WHYPE", "USDC", D("61.00"), D("2000000"), 500)
    p_rich = _make_pool("hybra4_WHYPE_USDC", "WHYPE", "USDC", D("62.00"), D("2000000"), 500, dex="hybra4")
    empty_book = {hat.MORPHO_BLUE_LENDER: {"USDC": D("0")}, hat.HYPERLEND_LENDER: {"USDC": D("0")}}
    res = hat.size_arb_route(
        [p_cheap, p_rich], ["USDC", "WHYPE", "USDC"],
        token_prices_usd=PRICES, now_ms=NOW, flash_liquidity_usd=empty_book,
    )
    assert res["executable"] is False
    assert res["optimal_size_usd"] == D("0")
    assert res["flash_lender"] == "NONE"


def test_sizer_round2_bracket_tightens_around_analytical_seed():
    p_cheap = _make_pool("prjx_WHYPE_USDC_500", "WHYPE", "USDC", D("61.00"), D("2000000"), 500)
    p_rich = _make_pool("hybra4_WHYPE_USDC", "WHYPE", "USDC", D("61.80"), D("2000000"), 500, dex="hybra4")
    res = hat.size_arb_route([p_cheap, p_rich], ["USDC", "WHYPE", "USDC"], token_prices_usd=PRICES, now_ms=NOW)
    r1_lo, r1_hi = res["round1_bracket_usd"]
    r2_lo, r2_hi = res["round2_bracket_usd"]
    assert r1_lo <= r2_lo <= res["optimal_size_usd"] <= r2_hi <= r1_hi
    assert (r2_hi - r2_lo) < D("0.01")


def test_sizer_optimality_beats_neighbors_on_woofi_plus_dex_route():
    p_dex = _make_pool("prjx_WHYPE_USDC_500", "WHYPE", "USDC", D("62.40"), D("3000000"), 500)
    ws = _woofi_state(
        pool_sizes={"WHYPE": D("5000"), "USDC": D("500000")},
        quotes=(hat.WoofiQuote("WHYPE", "USDC", D("61.50"), D("2.0"), D("4e-7"), D("0")),),
    )
    res = hat.size_arb_route(
        ["WOOFI", p_dex],
        ["USDC", "WHYPE", "USDC"],
        token_prices_usd=PRICES,
        now_ms=NOW,
        woofi_state=ws,
        gas_policy=_gas_policy(daily_gas_budget_left_hype=D("5")),
    )
    assert res["executable"] is True
    opt = res["optimal_size_usd"]
    # Perturb optimum by +/- 10% and verify neither beats opt
    for factor in (D("0.90"), D("1.10")):
        test_sz = opt * factor
        q = hat.quote_woofi_swap(ws, "USDC", "WHYPE", test_sz, now_ms=NOW, token_prices_usd=PRICES)
        x_h, y_h = hat.compute_pool_virtual_reserves(p_dex.sqrt_price_x96, p_dex.liquidity, 18, 6)
        net_hype = q.amount_out * (D("1") - D(p_dex.fee_ppm) / D("1000000"))
        usdc_out = (y_h * net_hype) / (x_h + net_hype)
        neighbor_pre_gas = usdc_out - test_sz
        assert neighbor_pre_gas <= (res["gross_usd"] - res["fee_drag_usd"]) + D("1e-6")


def test_priority_bid_30pct_default_and_50pct_hard_cap():
    pol = _gas_policy(
        priority_bid_share=D("0.30"),
        daily_gas_budget_left_hype=D("10"),
        daily_priority_budget_left_usd=D("1000"),
    )
    b = hat.plan_priority_bid(D("100"), 350_000, pol, now_ms=NOW)
    assert b["ok"] is True
    assert b["limited_by"] == "share"
    assert abs(b["priority_bid_usd"] - D("30")) < D("0.01")
    assert abs(b["net_after_bid_usd"] - D("70")) < D("0.01")

    # Exceeding 0.50 hard cap must fail closed
    with pytest.raises(ValueError, match="hard maximum 0.50"):
        hat.plan_priority_bid(D("100"), 350_000, _gas_policy(priority_bid_share=D("0.51")), now_ms=NOW)


def test_priority_bid_respects_min_profit_floor_and_base_fee_cap_and_small_block_cap():
    pol = _gas_policy(min_profit_usd=D("0.50"), max_gas_gwei=D("2.0"))
    # Below min_profit before bid -> rejected
    b1 = hat.plan_priority_bid(D("0.50"), 350_000, pol, now_ms=NOW)
    assert b1["ok"] is False
    # Slightly above min_profit -> bid lowered to preserve net > min_profit
    b2 = hat.plan_priority_bid(D("0.60"), 350_000, pol, now_ms=NOW)
    assert b2["ok"] is True
    assert b2["limited_by"] == "minProfit"
    assert b2["net_after_bid_usd"] > D("0.50")
    # Base fee above cap -> rejected
    b3 = hat.plan_priority_bid(D("100"), 350_000, _gas_policy(base_fee_gwei=D("2.5"), max_gas_gwei=D("2.0")), now_ms=NOW)
    assert b3["ok"] is False and b3["reason"] == "BASE_FEE_ABOVE_CAP"
    # Gas above small-block 2.7M safe cap -> rejected
    b4 = hat.plan_priority_bid(D("100"), 2_800_000, pol, now_ms=NOW)
    assert b4["ok"] is False and b4["reason"] == "GAS_ABOVE_SMALL_BLOCK_CAP"


# ===========================================================================
# 9. Fail-Closed Validation (NaN, Inf, Stale, Negative, Zero Liq, Privacy)
# ===========================================================================
@pytest.mark.parametrize("bad_px", [D("NaN"), D("Infinity"), D("-Infinity"), "NaN", "Inf", "-1", "0", 61.8, True, False])
def test_fail_closed_on_nan_inf_negative_zero_float_bool_prices(bad_px):
    p = _make_pool("prjx_WHYPE_USDC_500", "WHYPE", "USDC", D("61.80"), D("1000000"), 500)
    bad_prices = dict(PRICES)
    bad_prices["WHYPE"] = bad_px  # type: ignore[assignment]
    with pytest.raises(ValueError):
        hat.analyze_hyperevm_arb_snapshot(pool_observations=[p], token_prices_usd=bad_prices, now_ms=NOW)


@pytest.mark.parametrize("bad_fee", [D("NaN"), D("Infinity"), D("-0.1"), 0.15, True])
def test_fail_closed_on_invalid_gas_policy_values(bad_fee):
    p = _make_pool("prjx_WHYPE_USDC_500", "WHYPE", "USDC", D("61.80"), D("1000000"), 500)
    with pytest.raises(ValueError):
        hat.analyze_hyperevm_arb_snapshot(
            pool_observations=[p],
            token_prices_usd=PRICES,
            now_ms=NOW,
            gas_policy=_gas_policy(base_fee_gwei=bad_fee),
        )


def test_fail_closed_on_stale_and_future_timestamps():
    stale_pool = _make_pool("prjx_WHYPE_USDC_500", "WHYPE", "USDC", D("61.80"), D("1000000"), 500, observed_ms=NOW - 6_000)
    future_pool = _make_pool("prjx_WHYPE_USDC_500", "WHYPE", "USDC", D("61.80"), D("1000000"), 500, observed_ms=NOW + 1)
    with pytest.raises(hat.StaleTelemetryError):
        hat.analyze_hyperevm_arb_snapshot(pool_observations=[stale_pool], token_prices_usd=PRICES, now_ms=NOW)
    with pytest.raises(hat.StaleTelemetryError):
        hat.analyze_hyperevm_arb_snapshot(pool_observations=[future_pool], token_prices_usd=PRICES, now_ms=NOW)


def test_fail_closed_on_zero_and_negative_liquidity_and_locked_pool():
    base = _make_pool("prjx_WHYPE_USDC_500", "WHYPE", "USDC", D("61.80"), D("1000000"), 500)
    for bad in (replace(base, liquidity=0), replace(base, liquidity=-10), replace(base, unlocked=False), replace(base, sqrt_price_x96=0)):
        with pytest.raises(ValueError):
            hat.analyze_hyperevm_arb_snapshot(pool_observations=[bad], token_prices_usd=PRICES, now_ms=NOW)


def test_non_strict_mode_quarantines_bad_pools_into_rejected_and_warns():
    good = _make_pool("prjx_WHYPE_USDC_500", "WHYPE", "USDC", D("61.80"), D("1000000"), 500)
    bad_zero = replace(_make_pool("hybra4_WHYPE_USDC", "WHYPE", "USDC", D("62.50"), D("1000000"), 500, dex="hybra4"), liquidity=0)
    bad_stale = _make_pool("kitten_WHYPE_USDC_base", "WHYPE", "USDC", D("62.80"), D("1000000"), 305, dex="kittenswap", observed_ms=NOW - 20_000)
    snap = hat.analyze_hyperevm_arb_snapshot(
        pool_observations=[good, bad_zero, bad_stale],
        token_prices_usd=PRICES,
        now_ms=NOW,
        config=hat.ArbTelemetryConfig(strict_pools=False),
    )
    assert snap["severity"] == "WARN"
    assert snap["summary"]["active_pool_count"] == 1
    assert snap["summary"]["rejected_pool_count"] == 2
    assert snap["dex_spreads"] == []  # quarantined pools never participate in spreads!
    assert hat.verify_hyperevm_arb_snapshot(snap) is True


def test_fail_closed_on_khype_outside_oracle_anchor_band():
    p = _make_pool("prjx_kHYPE_WHYPE", "WHYPE", "kHYPE", D("0.97"), D("500000"), 100)
    bad_prices = dict(PRICES, kHYPE=D("90.00"))  # 90 / 61.8 = 1.456 > 1.2 anchor band
    with pytest.raises(ValueError, match="oracle anchor band"):
        hat.analyze_hyperevm_arb_snapshot(pool_observations=[p], token_prices_usd=bad_prices, now_ms=NOW)


def test_fail_closed_on_forbidden_three_plane_and_secret_keys():
    p = _make_pool("prjx_WHYPE_USDC_500", "WHYPE", "USDC", D("61.80"), D("1000000"), 500)
    for bad_key in ("private_key", "api_key", "customer_orders", "mainnet_armed", "mnemonic"):
        bad_prices = dict(PRICES)
        bad_prices[bad_key] = D("1")  # type: ignore[assignment]
        with pytest.raises(hat.ThreePlaneIsolationError):
            hat.analyze_hyperevm_arb_snapshot(pool_observations=[p], token_prices_usd=bad_prices, now_ms=NOW)


def test_scrubbing_removes_host_paths_credentials_and_masks_addresses():
    assert hat.mask_addresses("pool 0x4c3078122fe4f946a6dd3bff487c19661dea9314 ok") == "pool 0x4c30...9314 ok"
    scrubbed_url = hat.scrub_rpc_url(
        "https://user:secret@hyper.provider.example/v2/abcd1234ef567890abcd1234/evm?apiKey=TOPSECRET"
    )
    assert "secret" not in scrubbed_url.lower()
    assert "abcd1234" not in scrubbed_url
    assert "TOPSECRET" not in scrubbed_url
    assert scrubbed_url.startswith("https://hyper.provider.example/")

    assert hat.scrub_host_paths(r"C:\Users\User\apex\state\hyperevm_arb_telemetry.json") == "state/hyperevm_arb_telemetry.json"
    assert hat.scrub_host_paths("/home/ubuntu/apex/state/hyperevm_arb_telemetry.json") == "state/hyperevm_arb_telemetry.json"
    assert hat.scrub_host_paths("/tmp/secret_dir/file.json") == "<path>"
    assert hat.scrub_host_paths(r"C:\Users\Admin\Desktop\key.txt") == "<path>"


# ===========================================================================
# 10. Full Snapshot, Verification, Causality Proof & CLI
# ===========================================================================
def test_offline_sample_snapshot_contains_all_31_pools_and_verifies():
    sample = hat.build_offline_sample_inputs(now_ms=NOW)
    snap = hat.analyze_hyperevm_arb_snapshot(**sample)
    assert hat.verify_hyperevm_arb_snapshot(snap) is True
    assert snap["summary"]["registry_pool_count"] == 31
    assert snap["summary"]["v21_pool_count"] == 24
    assert snap["summary"]["v22_added_pool_count"] == 7
    assert snap["summary"]["active_pool_count"] == 31
    assert snap["summary"]["rejected_pool_count"] == 0
    assert snap["summary"]["woofi_status"] == "ACTIVE"
    assert snap["summary"]["dex_spread_count"] > 0
    assert snap["summary"]["woofi_spread_count"] > 0
    assert snap["summary"]["cycle_3hop_count"] > 0
    assert snap["summary"]["executable_count"] > 0

    # Zero unmasked 0x 40-hex addresses or host paths anywhere in serialized JSON
    raw = json.dumps(snap, sort_keys=True)
    assert not hat._ADDRESS_RE.search(raw)
    assert not hat._HEX64_RE.search(raw)
    assert not hat._HOST_PATH_RE.search(raw)


def test_verify_snapshot_detects_tampering_and_unmasked_address():
    snap = hat.analyze_hyperevm_arb_snapshot(**hat.build_offline_sample_inputs(now_ms=NOW))
    assert hat.verify_hyperevm_arb_snapshot(snap) is True

    tampered = dict(snap)
    tampered["severity"] = "CRIT"
    assert hat.verify_hyperevm_arb_snapshot(tampered) is False

    flipped_flag = dict(snap)
    flipped_flag["live_order_capable"] = True
    assert hat.verify_hyperevm_arb_snapshot(flipped_flag) is False

    bad_sha = dict(snap)
    bad_sha["snapshot_sha256"] = "0" * 64
    assert hat.verify_hyperevm_arb_snapshot(bad_sha) is False


def test_causality_proof_prefix_sha256_invariant_passes():
    frames = []
    for i in range(6):
        step_now = NOW + i * 2_000
        step_seen = step_now - 200
        delta = D("0.05") * i
        p1 = _make_pool("prjx_WHYPE_USDC_500", "WHYPE", "USDC", D("61.50"), D("4000000"), 500, observed_ms=step_seen)
        p2 = _make_pool("hybra4_WHYPE_USDC", "WHYPE", "USDC", D("61.80") + delta, D("200000"), 2001, dex="hybra4", observed_ms=step_seen)
        p3 = _make_pool("nest_KNTQ_USDC", "KNTQ", "USDC", D("0.82"), D("65000"), 4500, dex="nest", observed_ms=step_seen)
        p4 = _make_pool("prjx_KNTQ_WHYPE_10000", "KNTQ", "WHYPE", (D("0.86") + D("0.005") * i) / D("61.50"), D("55000"), 10000, observed_ms=step_seen)
        frames.append({
            "now_ms": step_now,
            "pool_observations": [p1, p2, p3, p4],
            "token_prices_usd": dict(PRICES),
            "woofi_state": _woofi_state(observed_ms=step_seen),
            "gas_policy": _gas_policy(observed_ms=step_seen),
        })

    proof = hat.prove_causality(frames, seed=42)
    assert proof["passed"] is True
    assert proof["offending_index"] is None
    assert len(proof["prefix_sha256"]) == len(frames) - 1

    # Also prove directly via apex.replay_harness.prove_causality
    direct = harness_prove_causality(hat.hyperevm_arb_digest_series, frames, seed=7)
    assert direct["passed"] is True
    assert direct["prefix_sha256"] == proof["prefix_sha256"]


def test_causality_negative_control_catches_lookahead_leak():
    frames = []
    for i in range(5):
        step_now = NOW + i * 2_000
        step_seen = step_now - 100
        p1 = _make_pool("prjx_WHYPE_USDC_500", "WHYPE", "USDC", D("61.50"), D("2000000"), 500, observed_ms=step_seen)
        p2 = _make_pool("hybra4_WHYPE_USDC", "WHYPE", "USDC", D("61.90") + D("0.10") * i, D("200000"), 500, dex="hybra4", observed_ms=step_seen)
        frames.append({
            "now_ms": step_now,
            "pool_observations": [p1, p2],
            "token_prices_usd": dict(PRICES),
            "gas_policy": _gas_policy(observed_ms=step_seen),
        })

    def leaky_fn(rows):
        base = hat.hyperevm_arb_digest_series(rows)
        # Deliberate future lookahead: mix last frame digest into earlier bars
        tail_xor = base[-1] if base else 0
        return [d ^ tail_xor for d in base]

    res = harness_prove_causality(leaky_fn, frames, seed=0)
    assert res["passed"] is False
    assert res["offending_index"] == 0


def test_cli_offline_sample_writes_verified_host_scrubbed_json(tmp_path):
    out_file = tmp_path / "state" / "hyperevm_arb_telemetry.json"
    proc = subprocess.run(
        [
            sys.executable,
            "-X",
            "specialize=0",
            "-m",
            "apex.hyperevm_arb_telemetry",
            "--offline-sample",
            "--out",
            str(out_file),
            "--now-ms",
            str(NOW),
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    stdout_doc = json.loads(proc.stdout.strip())
    assert stdout_doc["schema"] == hat.SCHEMA
    assert stdout_doc["active_pools"] == 31
    assert stdout_doc["out"] == "state/hyperevm_arb_telemetry.json"

    written = json.loads(out_file.read_text(encoding="utf-8"))
    assert hat.verify_hyperevm_arb_snapshot(written) is True
    assert written["snapshot_sha256"] == stdout_doc["snapshot_sha256"]
    assert not hat._HOST_PATH_RE.search(out_file.read_text(encoding="utf-8"))
    assert not hat._ADDRESS_RE.search(out_file.read_text(encoding="utf-8"))


def test_cli_refuses_writing_into_state_mainnet(tmp_path):
    bad_out = tmp_path / "state" / "mainnet" / "hyperevm_arb_telemetry.json"
    with pytest.raises(ValueError, match="FAIL_CLOSED_MAINNET_GUARD"):
        hat.main(["--offline-sample", "--out", str(bad_out)])


# ===========================================================================
# 11. Additional Parameterized Edge-Case & Registry Parity Tests (70+ total)
# ===========================================================================
@pytest.mark.parametrize(
    "label",
    [
        "prjx_WHYPE_UBTC",
        "hyperswap_WHYPE_UBTC",
        "prjx_WHYPE_UETH",
        "nest_WHYPE_UETH",
        "prjx_WHYPE_USDT0_500",
        "hyperswap_WHYPE_USDT0_500",
        "prjx_UBTC_UETH",
        "prjx_UBTC_USDT0_500",
        "hyperswap_WHYPE_UETH",
        "prjx_WHYPE_USDT0",
        "hyperswap_WHYPE_USDT0",
        "prjx_WHYPE_USDC_500",
        "prjx_WHYPE_USDC",
        "nest_WHYPE_USDC",
        "kitten_WHYPE_USDC",
        "ramses_USDC_USDT0",
        "nest_USDC_USDT0",
        "prjx_USDC_USDT0",
        "nest_kHYPE_WHYPE",
        "prjx_kHYPE_WHYPE",
        "ramses_kHYPE_WHYPE",
        "nest_UBTC_WHYPE",
        "nest_UBTC_USDC",
        "ramses_UBTC_UETH",
        "hybra4_WHYPE_USDC",
        "upheaval_WHYPE_USDT0_500",
        "kitten_WHYPE_USDC_base",
        "hyperswap_WHYPE_USDC_3000",
        "hybra4_WHYPE_USDT0",
        "nest_KNTQ_USDC",
        "prjx_KNTQ_WHYPE_10000",
    ],
)
def test_each_of_31_registry_pools_round_trips_price_and_state_decoder(label):
    spec = hat.POOLS_BY_LABEL[label]
    t0 = hat.TOKENS_V22[spec.token0]
    t1 = hat.TOKENS_V22[spec.token1]
    px = PRICES[spec.token0] / PRICES[spec.token1]
    sp = hat.price_to_sqrt_price_x96(px, t0.decimals, t1.decimals)

    if spec.state_kind == hat.STATE_KIND_V3_7TUPLE:
        decoded = hat.decode_slot0_univ3(hat.encode_slot0_univ3(sp, -1000))
        assert decoded.tuple_len == 7
    elif spec.state_kind == hat.STATE_KIND_SLIPSTREAM_6TUPLE:
        decoded = hat.decode_slot0_slipstream(hat.encode_slot0_slipstream(sp, -1000))
        assert decoded.tuple_len == 6
        assert spec.is_eip1167_proxy is True
        assert spec.eip1167_impl is not None
        proxy = hat.build_eip1167_bytecode(spec.eip1167_impl)
        assert hat.extract_eip1167_implementation(proxy) == spec.eip1167_impl.lower()
    else:
        decoded = hat.decode_global_state_algebra(hat.encode_global_state_algebra(sp, -1000, spec.default_fee_ppm))
        assert decoded.fee_ppm == spec.default_fee_ppm

    assert decoded.sqrt_price_x96 == sp
    recovered = hat.sqrt_price_x96_to_price(decoded.sqrt_price_x96, t0.decimals, t1.decimals)
    assert abs(recovered - px) / px < D("1e-10")


def test_dex_spread_scanner_identifies_multiple_pairs_and_ranks_correctly():
    p1 = _make_pool("prjx_WHYPE_USDC_500", "WHYPE", "USDC", D("61.50"), D("6000000"), 500)
    p2 = _make_pool("hybra4_WHYPE_USDC", "WHYPE", "USDC", D("62.10"), D("250000"), 2001, dex="hybra4")
    p3 = _make_pool("prjx_WHYPE_USDT0_500", "WHYPE", "USDT0", D("61.55"), D("400000"), 500)
    p4 = _make_pool("upheaval_WHYPE_USDT0_500", "WHYPE", "USDT0", D("61.95"), D("350000"), 500, dex="upheaval")
    spreads = hat.scan_dex_spreads([p1, p2, p3, p4], token_prices_usd=PRICES, now_ms=NOW)
    assert len(spreads) == 2
    assert spreads[0]["rank_score"] >= spreads[1]["rank_score"]
    assert all(s["sizing"]["executable"] for s in spreads)


def test_duplicate_pool_observations_rejected_fail_closed():
    p1 = _make_pool("prjx_WHYPE_USDC_500", "WHYPE", "USDC", D("61.50"), D("1000000"), 500)
    with pytest.raises(ValueError, match="duplicate pool"):
        hat.analyze_hyperevm_arb_snapshot(pool_observations=[p1, p1], token_prices_usd=PRICES, now_ms=NOW)


def test_paused_woofi_in_full_snapshot_sets_warn_and_keeps_dex_and_3hop_alive():
    sample = hat.build_offline_sample_inputs(now_ms=NOW)
    sample["woofi_state"] = replace(sample["woofi_state"], paused=True)
    snap = hat.analyze_hyperevm_arb_snapshot(**sample)
    assert hat.verify_hyperevm_arb_snapshot(snap) is True
    assert snap["severity"] == "WARN"
    assert snap["woofi_health"]["paused"] is True
    assert snap["woofi_health"]["status"] == "PAUSED_FAIL_CLOSED"
    assert snap["woofi_spreads"] == []
    assert snap["summary"]["dex_spread_count"] > 0
    assert snap["summary"]["cycle_3hop_count"] > 0
