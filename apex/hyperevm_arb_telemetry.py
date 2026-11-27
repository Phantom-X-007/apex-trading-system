"""Offline exact-Decimal HyperEVM 31-Pool + WOOFi PMM + Multi-Hub 3-Hop Arb Telemetry & Optimal-Sizing Analyzer.

Pure Lane A research, telemetry, and pre-trade analytics engine (``PAPER_SHADOW_ONLY = True``,
``LIVE_ORDER_CAPABLE = False``). Nothing in this module holds private keys, signs or broadcasts
transactions, imports ``apex.live``, or opens private RPC connections.

Mathematical & Engineering Specification
----------------------------------------
1. **Verified HyperEVM Kit v2.2 Pool & WOOFi PMM Registry (Read-Only Spec Mirror, Chain 999):**
   - Mirrors all 24 verified Kit v2.1 pools (ProjectX, HyperSwap V3, Nest, Ramses V3, KittenSwap Algebra)
     plus the 7 on-chain-verified callback-compatible Kit v2.2 pools:
       * ``hybra4_WHYPE_USDC``        (EIP-1167 minimal proxy, 6-tuple Slipstream ``slot0()``, 192 B)
       * ``upheaval_WHYPE_USDT0_500`` (PancakeV3-style callback, 7-tuple ``slot0()``, 224 B)
       * ``kitten_WHYPE_USDC_base``   (Algebra Integral base pool, 6-tuple ``globalState()``, 192 B)
       * ``hyperswap_WHYPE_USDC_3000``(HyperSwap V3 callback, 7-tuple ``slot0()``, 224 B)
       * ``hybra4_WHYPE_USDT0``       (EIP-1167 minimal proxy, 6-tuple Slipstream ``slot0()``, 192 B)
       * ``nest_KNTQ_USDC``           (Algebra Integral, 6-tuple ``globalState()``, 192 B)
       * ``prjx_KNTQ_WHYPE_10000``    (ProjectX UniV3, 7-tuple ``slot0()``, 224 B)
   - Mirrors **WOOFi PMM** (``WooRouterV2``, ``WooPPV2``) executed via sealed ``STEP_ROUTER_CALL = 3``.
   - Pure-Python ABI decoders validate exact byte lengths, bit widths, sign-extension for ``int24``
     ticks, canonical ``bool`` words, and 45-byte EIP-1167 minimal-proxy bytecode
     (``363d3d373d3d3d363d73<20B>5af43d82803e903d91602b57fd5bf3``).

2. **Exact-Decimal Concentrated-Liquidity, WOOFi sPMM & Multi-Hub 3-Hop Cycle Scanner:**
   - Every monetary, price, fee, impact, gas, and priority-bid quantity uses exact ``decimal.Decimal``
     inside an isolated 60-digit context trapping ``InvalidOperation``, ``DivisionByZero``, and ``Overflow``.
   - From active in-range liquidity ``L > 0`` and ``sqrtPriceX96 > 0``, virtual human reserves at the
     current tick are exact:
       ``S = sqrtPriceX96 / 2^96``
       ``P_{0->1} = S^2 * 10^(d0 - d1)``
       ``x_human = L / (S * 10^d0)``, ``y_human = L * S / 10^d1``
     yielding single-tick exact swap output ``out(dx) = R_out * gamma * dx / (R_in + gamma * dx)``
     with ``gamma = 1 - fee_ppm / 1e6`` (increasing and strictly concave).
   - **WOOFi sPMM** quotes enforce ``not woo_paused`` and strict inventory cap
     ``amount_out <= 0.50 * pool_size(token_out)`` (fail closed if paused, stale, zero pool size, or
     above the 50% cap).
   - **Multi-Hub 3-Hop Cycles** enumerate all simple 3-pool cycles across hubs ``("WHYPE", "USDC", "USDT0")``,
     canonically deduplicated across cyclic rotations (``A>B>C == B>C>A == C>A>B``) and ranked by
     ``net_edge_bp * min_leg_depth_usd``.

3. **Analytical ``L``-Seeded + 2-Round Golden-Section Continuous Sizer (``$25–$250,000``):**
   - Matches upcoming MEV Strike PR-M2 sizing math:
     * **Seed:** Exact closed-form Möbius optimum ``x_seed = (sqrt(a*b / (1 + p)) - b) / c`` from active
       pool liquidity ``L`` (and WOOFi linear-impact virtual depth when present), clipped to
       ``[min_size_usd, effective_max_size_usd]``.
     * **Round 1:** Seed-centered golden-ratio probe bracket spanning ``[max(min, s0/4), min(max, 4*s0)]``
       plus hard boundary probes so even non-constant-L / WOOFi quadratic curves cannot trap the bracket.
     * **Round 2:** Deterministic exact-Decimal golden-section refinement inside the Round 1 winning
       bracket to sub-cent precision.
   - Evaluates **Morpho Blue (0 bp)** vs **HyperLend (4 bp)** flash loans, HyperEVM small-block gas
     (``<= 2,700,000`` safe cap), and the owner-locked priority bid (30% default share, 50% hard cap,
     floor/per-gas/per-tx/daily caps, preserving ``net_executable_usd > min_profit_usd``).
   - Exact PnL conservation holds identically:
     ``gross_usd - fee_drag_usd - flash_cost_usd - gas_cost_usd - priority_bid_usd == net_executable_usd``.

4. **Causality Proof, Tamper-Evident Snapshot & Scrubbed CLI:**
   - Pure deterministic ``analyze_hyperevm_arb_snapshot(...)`` requires an explicit ``now_ms: int``.
   - ``hyperevm_arb_digest_series`` + ``prove_causality`` prove the ``prefix_sha256`` causal invariant
     via ``apex.replay_harness.prove_causality``.
   - Emitted JSON scrubs local host paths, URL credentials/keys, and masks all ``0x`` 40-hex addresses
     for viewer-safe Control Center & ``intel_aggregator`` ingestion.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import MISSING, dataclass, fields
from decimal import (
    ROUND_CEILING,
    ROUND_FLOOR,
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from apex.replay_harness import prove_causality as _harness_prove_causality

# --------------------------------------------------------------------------- module-level invariants
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
THREE_PLANE_ISOLATED: bool = True

SCHEMA: str = "apex.hyperevm_arb_telemetry.v1"
KIT_VERSION: str = "2.2"
CHAIN_ID: int = 999
VENUE: str = "HYPEREVM"

PUBLIC_HYPEREVM_RPC_URLS: tuple[str, ...] = (
    "https://rpc.hyperliquid.xyz/evm",
    "https://rpc.hypurrscan.io",
    "https://rpc.hyperlend.finance",
)

D = Decimal
Numeric = Decimal | int | str

_CTX = Context(prec=60, rounding=ROUND_HALF_EVEN, traps=[InvalidOperation, DivisionByZero, Overflow])
_ZERO = D(0)
_ONE = D(1)
_TWO = D(2)
_FOUR = D(4)
_FIVE = D(5)
_TEN = D(10)
_HUNDRED = D(100)
_BP_SCALE = D(10_000)
_PPM_SCALE = D(1_000_000)
_Q96 = D(1 << 96)
_WEI = D(10) ** 18
_GWEI = D(10) ** 9
_USD_QUANT = D("0.000001")
_BP_QUANT = D("0.0001")
_PRICE_QUANT = D("1e-12")
_INPUT_MAX = D(10) ** 24
_MAX_EPOCH_MS = 253_402_300_799_999

# HyperEVM protocol & sizer constants (read-only spec mirror of Kit v2.2 & PR-M2)
MULTI_HUB_TOKENS: tuple[str, ...] = ("WHYPE", "USDC", "USDT0")
DEFAULT_FIXED_GRID_USD: tuple[Decimal, ...] = (
    D("100"),
    D("300"),
    D("1000"),
    D("3000"),
    D("10000"),
)
MIN_CONTINUOUS_SIZE_USD: Decimal = D("25")
MAX_CONTINUOUS_SIZE_USD: Decimal = D("250000")
WOOFI_MAX_INVENTORY_FRACTION: Decimal = D("0.50")

MORPHO_BLUE_LENDER: str = "MORPHO_BLUE"
HYPERLEND_LENDER: str = "HYPERLEND"
MORPHO_BLUE_ADDRESS: str = "0x68e37dE8d93d3496ae143F2E900490f6280C57cD"
HYPERLEND_POOL_ADDRESS: str = "0x00A89d7a5A02160f20150EbEA7a2b5E4879A1A8b"
HYPERLEND_PROVIDER_ADDRESS: str = "0x72c98246a98bfe64022a3190e7710e157497170c"
MORPHO_FLASH_FEE_BP: Decimal = D("0")
HYPERLEND_FLASH_FEE_BP: Decimal = D("4")
FLASH_PREMIUM_BP: dict[str, Decimal] = {
    MORPHO_BLUE_LENDER: MORPHO_FLASH_FEE_BP,
    HYPERLEND_LENDER: HYPERLEND_FLASH_FEE_BP,
}
LENDER_ORDER: tuple[str, ...] = (MORPHO_BLUE_LENDER, HYPERLEND_LENDER)

# Verified idle flash-loan liquidity balances from docs/research/mev/B_protocol_catalog.md (USD)
DEFAULT_FLASH_LIQUIDITY_USD: dict[str, dict[str, Decimal]] = {
    MORPHO_BLUE_LENDER: {
        "WHYPE": D("28470000"),
        "USDC": D("4600000"),
        "USDT0": D("1750000"),
        "UBTC": D("2770000"),
        "UETH": D("63600"),
        "kHYPE": D("60680000"),
        "KNTQ": D("0"),
    },
    HYPERLEND_LENDER: {
        "WHYPE": D("26600000"),
        "USDC": D("4820000"),
        "USDT0": D("860000"),
        "UBTC": D("3330000"),
        "UETH": D("1220000"),
        "kHYPE": D("162440000"),
        "KNTQ": D("0"),
    },
}

DEFAULT_PRIORITY_BID_SHARE: Decimal = D("0.30")
MAX_PRIORITY_BID_SHARE: Decimal = D("0.50")
SMALL_BLOCK_GAS_LIMIT: int = 3_000_000
SMALL_BLOCK_SAFE_GAS: int = SMALL_BLOCK_GAS_LIMIT * 9 // 10  # 2,700,000
SMALL_BLOCK_MAX_TX_GAS: int = 2_900_000
DEFAULT_MAX_TX_GAS: int = 2_500_000
DEFAULT_MAX_AGE_MS: int = 5_000
DEFAULT_MIN_EDGE_BP: Decimal = D("3")
GAS_2HOP_V3: int = 350_000
GAS_WOOFI_DEX: int = 420_000
GAS_3HOP_CYCLE: int = 520_000

ORACLE_ANCHOR_BAND_MIN: Decimal = D("0.9")
ORACLE_ANCHOR_BAND_MAX: Decimal = D("1.2")

MAX_UNIV3_TICK: int = 887_272
MIN_UNIV3_TICK: int = -887_272

# Exact 45-byte EIP-1167 minimal-proxy runtime bytecode framing
EIP1167_PREFIX_HEX: str = "363d3d373d3d3d363d73"
EIP1167_SUFFIX_HEX: str = "5af43d82803e903d91602b57fd5bf3"
EIP1167_BYTECODE_LEN: int = 45
ZERO_ADDRESS: str = "0x" + "0" * 40

# Verified 4-byte swap callback selectors supported by sealed ApexAtomicFlashExecutor v2
SUPPORTED_CALLBACKS: dict[str, str] = {
    "0xfa461e33": "uniswapV3SwapCallback",
    "0x2c8958f6": "algebraSwapCallback",
    "0x23a69e75": "pancakeV3SwapCallback",
    "0xfa85398b": "hyperswapV3SwapCallback",
}

# Verified 4-byte Keccak-256 function selectors for read-only eth_call decoding
ABI_SELECTORS: dict[str, str] = {
    "slot0": "0x3850c7bd",
    "globalState": "0xe76c01e4",
    "liquidity": "0x1a686502",
    "fee": "0xddca3f43",
    "token0": "0x0dfe1681",
    "token1": "0xd21220a7",
    "factory": "0xc45a0155",
    "tickSpacing": "0xd0c93a7c",
    "decimals": "0x313ce567",
    "woofi_paused": "0x5c975abb",
    "woofi_pool_size": "0xfa75d160",
    "woofi_query": "0xf58a435f",
    "woofi_try_query": "0xce824f19",
    "woofi_token_infos": "0xba46ae72",
}

STATE_KIND_V3_7TUPLE: str = "slot0_v3_7tuple"
STATE_KIND_SLIPSTREAM_6TUPLE: str = "slot0_slipstream_6tuple"
STATE_KIND_ALGEBRA: str = "global_state_algebra"
VALID_STATE_KINDS: frozenset[str] = frozenset({
    STATE_KIND_V3_7TUPLE,
    STATE_KIND_SLIPSTREAM_6TUPLE,
    STATE_KIND_ALGEBRA,
})

# Security & redaction regexes (never containing any 0x + 64-hex literal)
_ADDRESS_RE = re.compile(r"(?<![0-9a-fA-F])0x[0-9a-fA-F]{40}(?![0-9a-fA-F])")
_HEX64_RE = re.compile(r"(?<![0-9a-fA-F])0x[0-9a-fA-F]{64}(?![0-9a-fA-F])")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX_RE = re.compile(r"^[0-9a-fA-F]*$")
_URL_RE = re.compile(r"(?:https?|wss?)://[^\s'\"`<>)]+", re.IGNORECASE)
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)
_SK_TOKEN_RE = re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{12,}\b")
_WIN_PATH_STATE_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s\"'<>,;)}\]]*?[\\/]state[\\/]([^\s\"'<>,;)}\]]+)"
)
_POSIX_PATH_STATE_RE = re.compile(
    r"(?<![A-Za-z0-9_:])/(?:Users|home|root|tmp|var|etc|opt|srv|mnt|private|usr|proc|sys|run)/"
    r"[^\s\"'<>,;)}\]]*?[\\/]state[\\/]([^\s\"'<>,;)}\]]+)"
)
_HOST_PATH_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_])[A-Za-z]:[\\/]|"
    r"(?<![A-Za-z0-9_:])/(?:Users|home|root|tmp|var|etc|opt|srv|mnt|private|usr|proc|sys|run)/)"
    r"[^\s\"'<>,;)}\]]+"
)
_UUID_SEG_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_HEX_SEG_RE = re.compile(r"^[0-9a-fA-F]{16,}$")
_LONG_TOKEN_SEG_RE = re.compile(r"^(?=.*[A-Za-z])(?=.*[0-9])[A-Za-z0-9_-]{16,}$")
_KEY_PARENT_SEGS = frozenset({"v1", "v2", "v3", "key", "apikey", "api-key", "token", "auth", "secret"})
_SAFE_PATH_WORDS = frozenset({"evm", "rpc", "ws", "wss", "info", "exchange", "mainnet", "testnet", "jsonrpc"})

_FORBIDDEN_KEYS: frozenset[str] = frozenset({
    "privatekey", "privkey", "deployerkey", "operatorkey", "apexdeployerkey", "apexoperatorkey",
    "hlmainnetagentkey", "hltestnetkey", "apextoken", "apikey", "apisecret", "secret", "secrets",
    "secretkey", "seed", "seedphrase", "mnemonic", "password", "passphrase", "accesstoken",
    "refreshtoken", "sessiontoken", "bearertoken", "authorization", "credentials", "signingkey",
    "walletkey", "mevkey", "customerid", "customerorders", "customerfunds", "clientfunds",
    "clientorders", "mainnetarmed", "ssn", "pii", "kyc",
})


class ThreePlaneIsolationError(ValueError):
    """Input carried forbidden private-key, credential, customer-order, or Three-Plane keys."""


class StaleTelemetryError(ValueError):
    """Observation timestamp is stale (older than max_age_ms) or future-dated (> now_ms)."""


# --------------------------------------------------------------------------- Kit v2.2 Registry Specs
@dataclass(frozen=True)
class TokenSpec:
    symbol: str
    address: str
    decimals: int
    hl_coin: str | None = None
    usd_peg: Decimal | None = None
    oracle: str | None = None
    anchor_coin: str | None = None


@dataclass(frozen=True)
class FactorySpec:
    dex: str
    address: str
    kind: str
    callback: str
    state_kind: str
    eip1167_impl: str | None = None


@dataclass(frozen=True)
class PoolSpec:
    label: str
    dex: str
    address: str
    token0: str
    token1: str
    default_fee_ppm: int
    state_kind: str
    callback: str
    cohort: str  # "v2.1" or "v2.2_added"
    is_eip1167_proxy: bool = False
    eip1167_impl: str | None = None
    custom_deployer: str | None = None
    tick_spacing: int | None = None
    dynamic_fee: bool = False


@dataclass(frozen=True)
class WoofiPmmSpec:
    name: str
    router_v2: str
    pool_v2: str
    step_kind: int
    max_inventory_fraction: Decimal
    supported_tokens: tuple[str, ...]
    paused_selector: str
    pool_size_selector: str
    query_selector: str


TOKENS_V22: dict[str, TokenSpec] = {
    "WHYPE": TokenSpec("WHYPE", "0x5555555555555555555555555555555555555555", 18, hl_coin="HYPE"),
    "UBTC": TokenSpec("UBTC", "0x9FDBdA0A5e284c32744D2f17Ee5c74B284993463", 8, hl_coin="BTC"),
    "UETH": TokenSpec("UETH", "0xBe6727B535545C67d5cAa73dEa54865B92CF7907", 18, hl_coin="ETH"),
    "USDT0": TokenSpec("USDT0", "0xB8CE59FC3717ada4C02eaDF9682A9e934F625ebb", 6, usd_peg=_ONE),
    "USDC": TokenSpec("USDC", "0xb88339CB7199b77E23DB6E890353E22632Ba630f", 6, usd_peg=_ONE),
    "kHYPE": TokenSpec(
        "kHYPE",
        "0xfD739d4e423301CE9385c1fb8850539D657C296D",
        18,
        oracle="hyperlend",
        anchor_coin="HYPE",
    ),
    "KNTQ": TokenSpec("KNTQ", "0x000000000000780555bd0bca3791f89f9542c2d6", 18),
}

FACTORIES_V22: dict[str, FactorySpec] = {
    "projectx": FactorySpec(
        "projectx",
        "0xff7b3e8c00e57ea31477c32a5b52a58eea47b072",
        "univ3",
        "uniswapV3SwapCallback",
        STATE_KIND_V3_7TUPLE,
    ),
    "hyperswap": FactorySpec(
        "hyperswap",
        "0xb1c0fa0b789320044a6f623cfe5ebda9562602e3",
        "univ3",
        "hyperswapV3SwapCallback",
        STATE_KIND_V3_7TUPLE,
    ),
    "nest": FactorySpec(
        "nest",
        "0xf77bd082c627aa54591cf2f2eaa811fd1ab3b1f3",
        "algebra",
        "algebraSwapCallback",
        STATE_KIND_ALGEBRA,
    ),
    "ramses": FactorySpec(
        "ramses",
        "0x07e60782535752be279929e2dffdd136db2e6b45",
        "univ3_tickspacing",
        "uniswapV3SwapCallback",
        STATE_KIND_V3_7TUPLE,
    ),
    "kittenswap": FactorySpec(
        "kittenswap",
        "0x5f95e92c338e6453111fc55ee66d4aafcce661a7",
        "algebra_integral",
        "algebraSwapCallback",
        STATE_KIND_ALGEBRA,
    ),
    "hybra4": FactorySpec(
        "hybra4",
        "0x32b9da73215255d50d84feb51540b75acc1324c2",
        "slipstream_clone",
        "uniswapV3SwapCallback",
        STATE_KIND_SLIPSTREAM_6TUPLE,
        eip1167_impl="0xa421f7aada7d11eb6002bc53090fb8d5409552ab",
    ),
    "upheaval": FactorySpec(
        "upheaval",
        "0x2566163ea012c9e67c1c7080e0a073f20b548030",
        "pancake_v3",
        "pancakeV3SwapCallback",
        STATE_KIND_V3_7TUPLE,
    ),
}

WOOFI_PMM = WoofiPmmSpec(
    name="WOOFi_PMM_V2",
    router_v2="0x4c4AF8DBc524681930a27b2F1Af5bcC8062E6fB7",
    pool_v2="0x5520385bFcf07Ec87C4c53A7d8d65595Dff69FA4",
    step_kind=3,  # STEP_ROUTER_CALL
    max_inventory_fraction=WOOFI_MAX_INVENTORY_FRACTION,
    supported_tokens=("WHYPE", "USDC", "USDT0", "UBTC", "UETH"),
    paused_selector=ABI_SELECTORS["woofi_paused"],
    pool_size_selector=ABI_SELECTORS["woofi_pool_size"],
    query_selector=ABI_SELECTORS["woofi_query"],
)

# 24 verified Kit v2.1 pools (exact spec mirror of mev_bot/hyperevm_common.mjs)
POOLS_V21: tuple[PoolSpec, ...] = (
    PoolSpec(
        "prjx_WHYPE_UBTC", "projectx", "0x0D6ECB912b6ee160e95Bc198b618Acc1bCb92525",
        "WHYPE", "UBTC", 3000, STATE_KIND_V3_7TUPLE, "uniswapV3SwapCallback", "v2.1",
    ),
    PoolSpec(
        "hyperswap_WHYPE_UBTC", "hyperswap", "0x3A36B04bcC1D5E2E303981eF643D2668E00b43e7",
        "WHYPE", "UBTC", 3000, STATE_KIND_V3_7TUPLE, "hyperswapV3SwapCallback", "v2.1",
    ),
    PoolSpec(
        "prjx_WHYPE_UETH", "projectx", "0xaf80230eB13222DB743C21762f65A046bb5F5437",
        "WHYPE", "UETH", 3000, STATE_KIND_V3_7TUPLE, "uniswapV3SwapCallback", "v2.1",
    ),
    PoolSpec(
        "nest_WHYPE_UETH", "nest", "0x998007a512531d9081e116F85605C40d41Abd4f1",
        "WHYPE", "UETH", 2100, STATE_KIND_ALGEBRA, "algebraSwapCallback", "v2.1", dynamic_fee=True,
    ),
    PoolSpec(
        "prjx_WHYPE_USDT0_500", "projectx", "0xBd19E19E4b70eB7F248695a42208bc1EdBBFb57D",
        "WHYPE", "USDT0", 500, STATE_KIND_V3_7TUPLE, "uniswapV3SwapCallback", "v2.1",
    ),
    PoolSpec(
        "hyperswap_WHYPE_USDT0_500", "hyperswap", "0x337b56d87A6185cD46AF3Ac2cDF03CBC37070C30",
        "WHYPE", "USDT0", 500, STATE_KIND_V3_7TUPLE, "hyperswapV3SwapCallback", "v2.1",
    ),
    PoolSpec(
        "prjx_UBTC_UETH", "projectx", "0x6ae099fd8695c51f94954f93CA3FcB6C9BDdb2A4",
        "UBTC", "UETH", 3000, STATE_KIND_V3_7TUPLE, "uniswapV3SwapCallback", "v2.1",
    ),
    PoolSpec(
        "prjx_UBTC_USDT0_500", "projectx", "0xfd0cb41a4a28b5cA13affe65cd5924F461b3C850",
        "UBTC", "USDT0", 500, STATE_KIND_V3_7TUPLE, "uniswapV3SwapCallback", "v2.1",
    ),
    PoolSpec(
        "hyperswap_WHYPE_UETH", "hyperswap", "0x719D7F4388cb0eFb6A48F3c3266e443edCE6588a",
        "WHYPE", "UETH", 3000, STATE_KIND_V3_7TUPLE, "hyperswapV3SwapCallback", "v2.1",
    ),
    PoolSpec(
        "prjx_WHYPE_USDT0", "projectx", "0x161fB7d6c764f81DAE581E8a4981772750416727",
        "WHYPE", "USDT0", 3000, STATE_KIND_V3_7TUPLE, "uniswapV3SwapCallback", "v2.1",
    ),
    PoolSpec(
        "hyperswap_WHYPE_USDT0", "hyperswap", "0x56aBfaf40F5B7464e9cC8cFF1af13863D6914508",
        "WHYPE", "USDT0", 3000, STATE_KIND_V3_7TUPLE, "hyperswapV3SwapCallback", "v2.1",
    ),
    PoolSpec(
        "prjx_WHYPE_USDC_500", "projectx", "0x6c9a33e3b592c0d65b3ba59355d5be0d38259285",
        "WHYPE", "USDC", 500, STATE_KIND_V3_7TUPLE, "uniswapV3SwapCallback", "v2.1",
    ),
    PoolSpec(
        "prjx_WHYPE_USDC", "projectx", "0x422e586c906eb241f784b4f5a633c2c7e59a2f54",
        "WHYPE", "USDC", 3000, STATE_KIND_V3_7TUPLE, "uniswapV3SwapCallback", "v2.1",
    ),
    PoolSpec(
        "nest_WHYPE_USDC", "nest", "0xbe512f5881b85c48d9c17bc5bb2be047d156d696",
        "WHYPE", "USDC", 2900, STATE_KIND_ALGEBRA, "algebraSwapCallback", "v2.1", dynamic_fee=True,
    ),
    PoolSpec(
        "kitten_WHYPE_USDC", "kittenswap", "0x65818645f86f5019680ad79ba7606943d672a5e9",
        "WHYPE", "USDC", 2050, STATE_KIND_ALGEBRA, "algebraSwapCallback", "v2.1",
        custom_deployer="0xba7e994915fa95a534905dc9e2067d08bb2b19e1", dynamic_fee=True,
    ),
    PoolSpec(
        "ramses_USDC_USDT0", "ramses", "0x46abbdfc675ffa9ddf032c64fee363745204e63e",
        "USDC", "USDT0", 20, STATE_KIND_V3_7TUPLE, "uniswapV3SwapCallback", "v2.1", tick_spacing=1,
    ),
    PoolSpec(
        "nest_USDC_USDT0", "nest", "0x613bc619741354a6171692b04228c9640373e54b",
        "USDC", "USDT0", 20, STATE_KIND_ALGEBRA, "algebraSwapCallback", "v2.1", dynamic_fee=True,
    ),
    PoolSpec(
        "prjx_USDC_USDT0", "projectx", "0x94291bea4c3ac9dbe81615083bb9a028722eebec",
        "USDC", "USDT0", 100, STATE_KIND_V3_7TUPLE, "uniswapV3SwapCallback", "v2.1",
    ),
    PoolSpec(
        "nest_kHYPE_WHYPE", "nest", "0xa83d60b1a9ca6dd1d0d2d9275c700114f2f3a8d6",
        "WHYPE", "kHYPE", 100, STATE_KIND_ALGEBRA, "algebraSwapCallback", "v2.1", dynamic_fee=True,
    ),
    PoolSpec(
        "prjx_kHYPE_WHYPE", "projectx", "0xbe352daf66af94ccf2012a154a67daef95facb91",
        "WHYPE", "kHYPE", 100, STATE_KIND_V3_7TUPLE, "uniswapV3SwapCallback", "v2.1",
    ),
    PoolSpec(
        "ramses_kHYPE_WHYPE", "ramses", "0x705D5dDa03D170384Eb43eB1aA692a6FC548306f",
        "WHYPE", "kHYPE", 10, STATE_KIND_V3_7TUPLE, "uniswapV3SwapCallback", "v2.1", tick_spacing=1,
    ),
    PoolSpec(
        "nest_UBTC_WHYPE", "nest", "0xcd238eafadb112515910f8d09d94a90ac8c180fe",
        "WHYPE", "UBTC", 2975, STATE_KIND_ALGEBRA, "algebraSwapCallback", "v2.1", dynamic_fee=True,
    ),
    PoolSpec(
        "nest_UBTC_USDC", "nest", "0x10e8c38bf10f80316603011444d9a1ddc45781f5",
        "UBTC", "USDC", 1600, STATE_KIND_ALGEBRA, "algebraSwapCallback", "v2.1", dynamic_fee=True,
    ),
    PoolSpec(
        "ramses_UBTC_UETH", "ramses", "0x21092837c89a1858aa7e6631fcf77a5f12c10218",
        "UBTC", "UETH", 700, STATE_KIND_V3_7TUPLE, "uniswapV3SwapCallback", "v2.1", tick_spacing=10,
    ),
)

# 7 on-chain-verified callback-compatible Kit v2.2 additions
POOLS_V22_ADDED: tuple[PoolSpec, ...] = (
    PoolSpec(
        "hybra4_WHYPE_USDC", "hybra4", "0x4c3078122fe4f946a6dd3bff487c19661dea9314",
        "WHYPE", "USDC", 2001, STATE_KIND_SLIPSTREAM_6TUPLE, "uniswapV3SwapCallback", "v2.2_added",
        is_eip1167_proxy=True, eip1167_impl="0xa421f7aada7d11eb6002bc53090fb8d5409552ab",
    ),
    PoolSpec(
        "upheaval_WHYPE_USDT0_500", "upheaval", "0x6df19a40aaf19d01c2616a1765d4d2a4842bffaf",
        "WHYPE", "USDT0", 500, STATE_KIND_V3_7TUPLE, "pancakeV3SwapCallback", "v2.2_added",
    ),
    PoolSpec(
        "kitten_WHYPE_USDC_base", "kittenswap", "0x12df9913e9e08453440e3c4b1ae73819160b513e",
        "WHYPE", "USDC", 305, STATE_KIND_ALGEBRA, "algebraSwapCallback", "v2.2_added", dynamic_fee=True,
    ),
    PoolSpec(
        "hyperswap_WHYPE_USDC_3000", "hyperswap", "0xe712d505572b3f84c1b4deb99e1beab9dd0e23c9",
        "WHYPE", "USDC", 3000, STATE_KIND_V3_7TUPLE, "hyperswapV3SwapCallback", "v2.2_added",
    ),
    PoolSpec(
        "hybra4_WHYPE_USDT0", "hybra4", "0xc22fad66665343d385608cc45d2e1484f9ba8d6b",
        "WHYPE", "USDT0", 502, STATE_KIND_SLIPSTREAM_6TUPLE, "uniswapV3SwapCallback", "v2.2_added",
        is_eip1167_proxy=True, eip1167_impl="0xa421f7aada7d11eb6002bc53090fb8d5409552ab",
    ),
    PoolSpec(
        "nest_KNTQ_USDC", "nest", "0xf4106e8f30bfec809ac92c2508a363cb8fb90556",
        "KNTQ", "USDC", 4500, STATE_KIND_ALGEBRA, "algebraSwapCallback", "v2.2_added", dynamic_fee=True,
    ),
    PoolSpec(
        "prjx_KNTQ_WHYPE_10000", "projectx", "0xd19a88824a363e9291a6d0fc3baafa93aafc12c5",
        "KNTQ", "WHYPE", 10000, STATE_KIND_V3_7TUPLE, "uniswapV3SwapCallback", "v2.2_added",
    ),
)

POOLS_V22: tuple[PoolSpec, ...] = POOLS_V21 + POOLS_V22_ADDED
POOLS_BY_LABEL: dict[str, PoolSpec] = {p.label: p for p in POOLS_V22}
POOLS_BY_ADDRESS: dict[str, PoolSpec] = {p.address.lower(): p for p in POOLS_V22}

__all__ = [
    "PAPER_SHADOW_ONLY",
    "LIVE_ORDER_CAPABLE",
    "THREE_PLANE_ISOLATED",
    "SCHEMA",
    "KIT_VERSION",
    "CHAIN_ID",
    "VENUE",
    "PUBLIC_HYPEREVM_RPC_URLS",
    "MULTI_HUB_TOKENS",
    "DEFAULT_FIXED_GRID_USD",
    "MIN_CONTINUOUS_SIZE_USD",
    "MAX_CONTINUOUS_SIZE_USD",
    "WOOFI_MAX_INVENTORY_FRACTION",
    "MORPHO_BLUE_LENDER",
    "HYPERLEND_LENDER",
    "MORPHO_BLUE_ADDRESS",
    "HYPERLEND_POOL_ADDRESS",
    "MORPHO_FLASH_FEE_BP",
    "HYPERLEND_FLASH_FEE_BP",
    "DEFAULT_FLASH_LIQUIDITY_USD",
    "DEFAULT_PRIORITY_BID_SHARE",
    "MAX_PRIORITY_BID_SHARE",
    "SMALL_BLOCK_GAS_LIMIT",
    "SMALL_BLOCK_SAFE_GAS",
    "EIP1167_PREFIX_HEX",
    "EIP1167_SUFFIX_HEX",
    "EIP1167_BYTECODE_LEN",
    "SUPPORTED_CALLBACKS",
    "ABI_SELECTORS",
    "STATE_KIND_V3_7TUPLE",
    "STATE_KIND_SLIPSTREAM_6TUPLE",
    "STATE_KIND_ALGEBRA",
    "ThreePlaneIsolationError",
    "StaleTelemetryError",
    "TokenSpec",
    "FactorySpec",
    "PoolSpec",
    "WoofiPmmSpec",
    "TOKENS_V22",
    "FACTORIES_V22",
    "WOOFI_PMM",
    "POOLS_V21",
    "POOLS_V22_ADDED",
    "POOLS_V22",
    "POOLS_BY_LABEL",
    "POOLS_BY_ADDRESS",
    "Slot0State",
    "AlgebraGlobalState",
    "EIP1167ProxyInfo",
    "BytecodeInspection",
    "PoolObservation",
    "WoofiQuote",
    "WoofiPoolState",
    "WoofiSwapQuote",
    "GasPolicy",
    "ArbTelemetryConfig",
    "mask_addresses",
    "scrub_rpc_url",
    "scrub_host_paths",
    "scrub_text",
    "encode_slot0_univ3",
    "encode_slot0_slipstream",
    "encode_global_state_algebra",
    "decode_slot0_univ3",
    "decode_slot0_slipstream",
    "decode_slot0_auto",
    "decode_global_state_algebra",
    "build_eip1167_bytecode",
    "extract_eip1167_implementation",
    "parse_eip1167_proxy",
    "extract_push4_selectors",
    "inspect_pool_bytecode",
    "sqrt_price_x96_to_price",
    "price_to_sqrt_price_x96",
    "compute_pool_virtual_reserves",
    "fetch_pool_observations_via_rpc",
    "quote_woofi_swap",
    "plan_priority_bid",
    "canonical_cycle_key",
    "canonical_cycle_id",
    "size_arb_route",
    "scan_dex_spreads",
    "scan_woofi_dex_spreads",
    "scan_multihub_3hop_cycles",
    "analyze_hyperevm_arb_snapshot",
    "verify_hyperevm_arb_snapshot",
    "hyperevm_arb_digest_series",
    "prove_causality",
    "build_offline_sample_inputs",
    "main",
]


# --------------------------------------------------------------------------- Data Models
@dataclass(frozen=True)
class Slot0State:
    sqrt_price_x96: int
    tick: int
    observation_index: int
    observation_cardinality: int
    observation_cardinality_next: int
    fee_protocol: int | None
    unlocked: bool
    tuple_len: int
    kind: str


@dataclass(frozen=True)
class AlgebraGlobalState:
    sqrt_price_x96: int
    tick: int
    fee_ppm: int
    plugin_config: int
    community_fee: int
    unlocked: bool
    tuple_len: int
    kind: str = STATE_KIND_ALGEBRA


@dataclass(frozen=True)
class EIP1167ProxyInfo:
    is_proxy: bool
    implementation: str | None
    bytecode_len: int
    reason: str | None = None


@dataclass(frozen=True)
class BytecodeInspection:
    ok: bool
    is_eip1167_proxy: bool
    implementation: str | None
    callback_selectors: tuple[str, ...]
    callbacks: tuple[str, ...]
    callback: str | None
    is_algebra: bool
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class PoolObservation:
    label: str
    dex: str
    address: str
    token0: str
    token1: str
    decimals0: int
    decimals1: int
    sqrt_price_x96: int
    liquidity: int
    fee_ppm: int
    observed_ms: int
    tick: int = 0
    unlocked: bool = True
    state_kind: str = STATE_KIND_V3_7TUPLE
    callback: str = "uniswapV3SwapCallback"


@dataclass(frozen=True)
class WoofiQuote:
    base_token: str
    quote_token: str
    oracle_price: Numeric  # quote per 1 base
    spread_bp: Numeric
    coeff_k: Numeric  # sPMM price impact per USD notional
    fee_bp: Numeric = D("0")


@dataclass(frozen=True)
class WoofiPoolState:
    paused: bool
    observed_ms: int
    pool_sizes: Mapping[str, Numeric]  # human token units per token symbol
    quotes: Sequence[WoofiQuote]
    router_address: str = WOOFI_PMM.router_v2
    pool_address: str = WOOFI_PMM.pool_v2


@dataclass(frozen=True)
class WoofiSwapQuote:
    token_in: str
    token_out: str
    amount_in: Decimal
    amount_out: Decimal
    zero_fee_amount_out: Decimal
    effective_price: Decimal
    fee_drag_tokens: Decimal
    pool_size_out: Decimal
    max_allowed_out: Decimal
    inventory_utilization: Decimal


@dataclass(frozen=True)
class GasPolicy:
    observed_ms: int
    base_fee_gwei: Numeric = D("0.15")
    hype_usd: Numeric = D("61.80")
    priority_bid_share: Numeric = DEFAULT_PRIORITY_BID_SHARE
    priority_floor_gwei: Numeric = D("0.01")
    max_priority_gwei: Numeric = D("50000")
    max_priority_spend_usd: Numeric = D("250")
    daily_priority_budget_left_usd: Numeric = D("250")
    daily_gas_budget_left_hype: Numeric = D("0.50")
    min_profit_usd: Numeric = D("0.50")
    max_tx_gas: int = DEFAULT_MAX_TX_GAS
    block_gas_limit: int = SMALL_BLOCK_GAS_LIMIT
    max_gas_gwei: Numeric = D("2.0")


@dataclass(frozen=True)
class ArbTelemetryConfig:
    max_age_ms: int = DEFAULT_MAX_AGE_MS
    min_edge_bp: Numeric = DEFAULT_MIN_EDGE_BP
    min_size_usd: Numeric = MIN_CONTINUOUS_SIZE_USD
    max_size_usd: Numeric = MAX_CONTINUOUS_SIZE_USD
    hubs: Sequence[str] = MULTI_HUB_TOKENS
    fixed_grid_usd: Sequence[Numeric] = DEFAULT_FIXED_GRID_USD
    golden_round2_iterations: int = 48
    strict_pools: bool = True
    rpc_endpoint: str = ""
    max_opportunities: int = 50


# --------------------------------------------------------------------------- Redaction & Scrubbing
def mask_addresses(text: str) -> str:
    """Mask every 40-hex 0x address to 0x1234...5678 and redact 64-hex hashes."""
    masked = _HEX64_RE.sub("[redacted-hex64]", text)
    return _ADDRESS_RE.sub(lambda m: f"{m.group(0)[:6]}...{m.group(0)[-4:]}", masked)


def _scrub_single_url(raw_url: str) -> str:
    try:
        parts = urlsplit(raw_url)
    except ValueError:
        return "[redacted-url]"
    scheme = (parts.scheme or "https").lower()
    host = (parts.hostname or "").lower()
    if not host:
        return "[redacted-url]"
    port = f":{parts.port}" if parts.port else ""
    segs = [s for s in parts.path.split("/") if s]
    clean_segs: list[str] = []
    prev_was_key_parent = False
    for seg in segs:
        low = seg.lower()
        if (
            prev_was_key_parent
            or _UUID_SEG_RE.match(seg)
            or _HEX_SEG_RE.match(seg)
            or _LONG_TOKEN_SEG_RE.match(seg)
        ):
            clean_segs.append("***")
            prev_was_key_parent = False
        else:
            clean_segs.append(seg if low in _SAFE_PATH_WORDS else "***")
            prev_was_key_parent = low in _KEY_PARENT_SEGS
    path = "/" + "/".join(clean_segs) if clean_segs else ""
    if parts.query or parts.fragment:
        path = (path or "/") + "?***"
    return f"{scheme}://{host}{port}{path}"


def scrub_rpc_url(url: str) -> str:
    """Strip userinfo, query parameters, and path API keys from any RPC/WS URL."""
    if not isinstance(url, str) or not url.strip():
        return ""
    return _URL_RE.sub(lambda m: _scrub_single_url(m.group(0)), url.strip())


def scrub_host_paths(text: str) -> str:
    """Remove local Windows/POSIX filesystem prefixes, preserving repo-relative state/... tails."""
    s = _WIN_PATH_STATE_RE.sub(lambda m: "state/" + m.group(1).replace("\\", "/"), text)
    s = _POSIX_PATH_STATE_RE.sub(lambda m: "state/" + m.group(1).replace("\\", "/"), s)
    s = _HOST_PATH_RE.sub("<path>", s)
    return s


def scrub_text(text: str) -> str:
    """Scrub URLs, credentials, host paths, and mask 0x addresses for viewer-safe JSON output."""
    s = scrub_rpc_url(text) if "://" in text else text
    s = _BEARER_RE.sub("Bearer ***", s)
    s = _SK_TOKEN_RE.sub("[redacted-key]", s)
    s = scrub_host_paths(s)
    s = mask_addresses(s)
    return s


def _refuse_forbidden_keys(obj: object, depth: int = 0) -> None:
    if depth > 32:
        raise ValueError("input nests too deeply")
    if isinstance(obj, Mapping):
        for key, value in obj.items():
            if not isinstance(key, str):
                raise ValueError("mapping keys must be strings")
            norm = re.sub(r"[^a-z0-9]", "", key.casefold())
            if norm in _FORBIDDEN_KEYS:
                raise ThreePlaneIsolationError(f"forbidden secret/PII/Three-Plane key rejected: {key}")
            _refuse_forbidden_keys(value, depth + 1)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _refuse_forbidden_keys(item, depth + 1)


# --------------------------------------------------------------------------- Fail-Closed Validation
def _decimal(
    value: object,
    name: str,
    *,
    positive: bool = False,
    nonnegative: bool = True,
    maximum: Decimal = _INPUT_MAX,
) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (Decimal, int, str)):
        raise ValueError(f"{name} must be a finite Decimal, int, or decimal string (no floats/bools)")
    try:
        num = value if isinstance(value, Decimal) else D(value.strip() if isinstance(value, str) else value)
    except (InvalidOperation, ValueError):
        raise ValueError(f"{name} is not a valid finite decimal") from None
    if not num.is_finite():
        raise ValueError(f"{name} must be finite (NaN/Inf rejected)")
    if positive and num <= _ZERO:
        raise ValueError(f"{name} must be strictly positive")
    if nonnegative and num < _ZERO:
        raise ValueError(f"{name} must be non-negative")
    if abs(num) > maximum:
        raise ValueError(f"{name} exceeds safe magnitude bound")
    return num + _ZERO


def _integer(value: object, name: str, *, minimum: int = 0, maximum: int = 10**39) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if value < minimum or value > maximum:
        raise ValueError(f"{name} must be in [{minimum}, {maximum}]")
    return int(value)


def _check_address(value: object, name: str) -> str:
    if not isinstance(value, str) or not _ADDRESS_RE.fullmatch(value.strip()):
        raise ValueError(f"{name} must be a valid 40-hex 0x EVM address")
    return value.strip().lower()


def _check_clock(observed_ms: object, name: str, now_ms: int, max_age_ms: int) -> int:
    ts = _integer(observed_ms, name, minimum=0, maximum=_MAX_EPOCH_MS)
    if ts > now_ms:
        raise StaleTelemetryError(f"{name} ({ts}) is after now_ms ({now_ms}): lookahead rejected")
    if now_ms - ts > max_age_ms:
        raise StaleTelemetryError(f"{name} age {now_ms - ts}ms exceeds max_age_ms {max_age_ms}ms")
    return ts


def _coerce(obj: object, cls: type, name: str):
    if isinstance(obj, cls):
        return obj
    if isinstance(obj, Mapping):
        _refuse_forbidden_keys(obj)
        valid = {f.name for f in fields(cls)}
        unknown = set(obj) - valid
        if unknown:
            raise ValueError(f"{name} has unknown fields: {sorted(unknown)}")
        required = {f.name for f in fields(cls) if f.default is MISSING and f.default_factory is MISSING}
        missing = required - set(obj)
        if missing:
            raise ValueError(f"{name} is missing required fields: {sorted(missing)}")
        return cls(**dict(obj))
    raise ValueError(f"{name} must be a {cls.__name__} or mapping")


def _clean_symbol(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 32:
        raise ValueError(f"{name} must be a non-empty token symbol")
    sym = value.strip()
    if any(ord(c) < 32 for c in sym):
        raise ValueError(f"{name} contains control characters")
    return sym


def _hex_to_bytes(data: str | bytes, name: str) -> bytes:
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    if not isinstance(data, str):
        raise ValueError(f"{name} must be a hex string or bytes")
    s = data.strip()
    if s.startswith(("0x", "0X")):
        s = s[2:]
    if len(s) % 2 != 0 or not _HEX_RE.fullmatch(s):
        raise ValueError(f"{name} is not valid even-length hex")
    return bytes.fromhex(s)


def _decode_uint_word(word: bytes, bits: int, name: str) -> int:
    if len(word) != 32:
        raise ValueError(f"{name} must be a 32-byte ABI word")
    val = int.from_bytes(word, "big", signed=False)
    if val >= (1 << bits):
        raise ValueError(f"{name} overflows uint{bits}")
    return val


def _decode_int_word(word: bytes, bits: int, name: str) -> int:
    if len(word) != 32:
        raise ValueError(f"{name} must be a 32-byte ABI word")
    val = int.from_bytes(word, "big", signed=True)
    lo = -(1 << (bits - 1))
    hi = (1 << (bits - 1)) - 1
    if not lo <= val <= hi:
        raise ValueError(f"{name} overflows signed int{bits} (invalid sign extension)")
    return val


def _decode_bool_word(word: bytes, name: str) -> bool:
    val = _decode_uint_word(word, 256, name)
    if val not in (0, 1):
        raise ValueError(f"{name} is not a canonical ABI bool (must be 0 or 1)")
    return bool(val)


def _encode_uint_word(val: int, bits: int, name: str) -> bytes:
    v = _integer(val, name, minimum=0, maximum=(1 << bits) - 1)
    return v.to_bytes(32, "big", signed=False)


def _encode_int_word(val: int, bits: int, name: str) -> bytes:
    lo = -(1 << (bits - 1))
    hi = (1 << (bits - 1)) - 1
    v = _integer(val, name, minimum=lo, maximum=hi)
    return v.to_bytes(32, "big", signed=True)


# --------------------------------------------------------------------------- Pure-Python ABI Decoders
def encode_slot0_univ3(
    sqrt_price_x96: int,
    tick: int,
    observation_index: int = 0,
    observation_cardinality: int = 1,
    observation_cardinality_next: int = 1,
    fee_protocol: int = 0,
    unlocked: bool = True,
) -> str:
    """Encode a canonical 7-tuple (224-byte) UniV3/PancakeV3/HyperSwapV3 ``slot0()`` return payload."""
    if not isinstance(unlocked, bool):
        raise ValueError("unlocked must be bool")
    if not MIN_UNIV3_TICK <= tick <= MAX_UNIV3_TICK:
        raise ValueError(f"tick {tick} outside UniV3 bounds [{MIN_UNIV3_TICK}, {MAX_UNIV3_TICK}]")
    raw = b"".join((
        _encode_uint_word(sqrt_price_x96, 160, "sqrt_price_x96"),
        _encode_int_word(tick, 24, "tick"),
        _encode_uint_word(observation_index, 16, "observation_index"),
        _encode_uint_word(observation_cardinality, 16, "observation_cardinality"),
        _encode_uint_word(observation_cardinality_next, 16, "observation_cardinality_next"),
        _encode_uint_word(fee_protocol, 8, "fee_protocol"),
        _encode_uint_word(1 if unlocked else 0, 8, "unlocked"),
    ))
    return "0x" + raw.hex()


def encode_slot0_slipstream(
    sqrt_price_x96: int,
    tick: int,
    observation_index: int = 0,
    observation_cardinality: int = 1,
    observation_cardinality_next: int = 1,
    unlocked: bool = True,
) -> str:
    """Encode a canonical 6-tuple (192-byte) Slipstream/Hybra V4 ``slot0()`` return payload."""
    if not isinstance(unlocked, bool):
        raise ValueError("unlocked must be bool")
    if not MIN_UNIV3_TICK <= tick <= MAX_UNIV3_TICK:
        raise ValueError(f"tick {tick} outside UniV3 bounds [{MIN_UNIV3_TICK}, {MAX_UNIV3_TICK}]")
    raw = b"".join((
        _encode_uint_word(sqrt_price_x96, 160, "sqrt_price_x96"),
        _encode_int_word(tick, 24, "tick"),
        _encode_uint_word(observation_index, 16, "observation_index"),
        _encode_uint_word(observation_cardinality, 16, "observation_cardinality"),
        _encode_uint_word(observation_cardinality_next, 16, "observation_cardinality_next"),
        _encode_uint_word(1 if unlocked else 0, 8, "unlocked"),
    ))
    return "0x" + raw.hex()


def encode_global_state_algebra(
    sqrt_price_x96: int,
    tick: int,
    fee_ppm: int,
    plugin_config: int = 0,
    community_fee: int = 0,
    unlocked: bool = True,
) -> str:
    """Encode a canonical 6-tuple (192-byte) Algebra Integral ``globalState()`` return payload."""
    if not isinstance(unlocked, bool):
        raise ValueError("unlocked must be bool")
    if not MIN_UNIV3_TICK <= tick <= MAX_UNIV3_TICK:
        raise ValueError(f"tick {tick} outside bounds [{MIN_UNIV3_TICK}, {MAX_UNIV3_TICK}]")
    raw = b"".join((
        _encode_uint_word(sqrt_price_x96, 160, "sqrt_price_x96"),
        _encode_int_word(tick, 24, "tick"),
        _encode_uint_word(fee_ppm, 16, "fee_ppm"),
        _encode_uint_word(plugin_config, 8, "plugin_config"),
        _encode_uint_word(community_fee, 16, "community_fee"),
        _encode_uint_word(1 if unlocked else 0, 8, "unlocked"),
    ))
    return "0x" + raw.hex()


def decode_slot0_univ3(data: str | bytes) -> Slot0State:
    """Decode exact 224-byte (7-tuple) UniV3 ``slot0()`` ABI return data. Fails closed on bad length/padding."""
    raw = _hex_to_bytes(data, "slot0_univ3")
    if len(raw) != 224:
        raise ValueError(f"UniV3 7-tuple slot0() requires exactly 224 bytes, got {len(raw)}")
    words = [raw[i : i + 32] for i in range(0, 224, 32)]
    sqrt_p = _decode_uint_word(words[0], 160, "sqrtPriceX96")
    if sqrt_p <= 0:
        raise ValueError("sqrtPriceX96 must be strictly positive")
    tick = _decode_int_word(words[1], 24, "tick")
    if not MIN_UNIV3_TICK <= tick <= MAX_UNIV3_TICK:
        raise ValueError(f"tick {tick} outside valid range [{MIN_UNIV3_TICK}, {MAX_UNIV3_TICK}]")
    obs_idx = _decode_uint_word(words[2], 16, "observationIndex")
    obs_card = _decode_uint_word(words[3], 16, "observationCardinality")
    obs_next = _decode_uint_word(words[4], 16, "observationCardinalityNext")
    fee_proto = _decode_uint_word(words[5], 8, "feeProtocol")
    unlocked = _decode_bool_word(words[6], "unlocked")
    return Slot0State(
        sqrt_price_x96=sqrt_p,
        tick=tick,
        observation_index=obs_idx,
        observation_cardinality=obs_card,
        observation_cardinality_next=obs_next,
        fee_protocol=fee_proto,
        unlocked=unlocked,
        tuple_len=7,
        kind=STATE_KIND_V3_7TUPLE,
    )


def decode_slot0_slipstream(data: str | bytes) -> Slot0State:
    """Decode exact 192-byte (6-tuple) Slipstream/Hybra V4 ``slot0()`` ABI return data."""
    raw = _hex_to_bytes(data, "slot0_slipstream")
    if len(raw) != 192:
        raise ValueError(f"Slipstream 6-tuple slot0() requires exactly 192 bytes, got {len(raw)}")
    words = [raw[i : i + 32] for i in range(0, 192, 32)]
    sqrt_p = _decode_uint_word(words[0], 160, "sqrtPriceX96")
    if sqrt_p <= 0:
        raise ValueError("sqrtPriceX96 must be strictly positive")
    tick = _decode_int_word(words[1], 24, "tick")
    if not MIN_UNIV3_TICK <= tick <= MAX_UNIV3_TICK:
        raise ValueError(f"tick {tick} outside valid range [{MIN_UNIV3_TICK}, {MAX_UNIV3_TICK}]")
    obs_idx = _decode_uint_word(words[2], 16, "observationIndex")
    obs_card = _decode_uint_word(words[3], 16, "observationCardinality")
    obs_next = _decode_uint_word(words[4], 16, "observationCardinalityNext")
    unlocked = _decode_bool_word(words[5], "unlocked")
    return Slot0State(
        sqrt_price_x96=sqrt_p,
        tick=tick,
        observation_index=obs_idx,
        observation_cardinality=obs_card,
        observation_cardinality_next=obs_next,
        fee_protocol=None,
        unlocked=unlocked,
        tuple_len=6,
        kind=STATE_KIND_SLIPSTREAM_6TUPLE,
    )


def decode_slot0_auto(data: str | bytes) -> Slot0State:
    """Dispatch exact 224B UniV3 (7-tuple) vs 192B Slipstream/Hybra V4 (6-tuple) ``slot0()``."""
    raw = _hex_to_bytes(data, "slot0")
    if len(raw) == 224:
        return decode_slot0_univ3(raw)
    if len(raw) == 192:
        return decode_slot0_slipstream(raw)
    raise ValueError(f"unsupported slot0() payload length {len(raw)} bytes (expected 224 or 192)")


def decode_global_state_algebra(data: str | bytes) -> AlgebraGlobalState:
    """Decode Algebra Integral 6-tuple (192 B) or Algebra v1.9 7-tuple (224 B) ``globalState()``."""
    raw = _hex_to_bytes(data, "globalState")
    if len(raw) not in (192, 224):
        raise ValueError(f"Algebra globalState() requires 192 or 224 bytes, got {len(raw)}")
    n_words = len(raw) // 32
    words = [raw[i : i + 32] for i in range(0, len(raw), 32)]
    sqrt_p = _decode_uint_word(words[0], 160, "price")
    if sqrt_p <= 0:
        raise ValueError("Algebra price (sqrtPriceX96) must be strictly positive")
    tick = _decode_int_word(words[1], 24, "tick")
    if not MIN_UNIV3_TICK <= tick <= MAX_UNIV3_TICK:
        raise ValueError(f"tick {tick} outside valid range [{MIN_UNIV3_TICK}, {MAX_UNIV3_TICK}]")
    fee_ppm = _decode_uint_word(words[2], 16, "lastFee")
    if n_words == 6:
        plugin_cfg = _decode_uint_word(words[3], 8, "pluginConfig")
        comm_fee = _decode_uint_word(words[4], 16, "communityFee")
        unlocked = _decode_bool_word(words[5], "unlocked")
    else:
        # Algebra v1.9: (price, tick, fee, timepointIndex, communityFeeToken0, communityFeeToken1, unlocked)
        _decode_uint_word(words[3], 16, "timepointIndex")
        cf0 = _decode_uint_word(words[4], 8, "communityFeeToken0")
        cf1 = _decode_uint_word(words[5], 8, "communityFeeToken1")
        plugin_cfg = 0
        comm_fee = (cf1 << 8) | cf0
        unlocked = _decode_bool_word(words[6], "unlocked")
    return AlgebraGlobalState(
        sqrt_price_x96=sqrt_p,
        tick=tick,
        fee_ppm=fee_ppm,
        plugin_config=plugin_cfg,
        community_fee=comm_fee,
        unlocked=unlocked,
        tuple_len=n_words,
        kind=STATE_KIND_ALGEBRA,
    )


# --------------------------------------------------------------------------- EIP-1167 Proxy & Bytecode
def build_eip1167_bytecode(implementation: str) -> str:
    """Build canonical 45-byte EIP-1167 minimal-proxy runtime bytecode pointing to ``implementation``."""
    addr = _check_address(implementation, "implementation")
    if addr == ZERO_ADDRESS:
        raise ValueError("EIP-1167 implementation cannot be the zero address")
    return "0x" + EIP1167_PREFIX_HEX + addr[2:] + EIP1167_SUFFIX_HEX


def parse_eip1167_proxy(bytecode: str | bytes) -> EIP1167ProxyInfo:
    """Validate and extract the 20-byte implementation address from 45-byte EIP-1167 runtime bytecode."""
    try:
        raw = _hex_to_bytes(bytecode, "bytecode")
    except ValueError as exc:
        return EIP1167ProxyInfo(False, None, 0, f"INVALID_HEX: {exc}")
    if len(raw) == 0:
        return EIP1167ProxyInfo(False, None, 0, "EMPTY_BYTECODE")
    if len(raw) != EIP1167_BYTECODE_LEN:
        return EIP1167ProxyInfo(
            False, None, len(raw), f"NOT_45_BYTES (got {len(raw)})"
        )
    hex_str = raw.hex()
    if not hex_str.startswith(EIP1167_PREFIX_HEX):
        return EIP1167ProxyInfo(False, None, len(raw), "INVALID_EIP1167_PREFIX")
    if not hex_str.endswith(EIP1167_SUFFIX_HEX):
        return EIP1167ProxyInfo(False, None, len(raw), "INVALID_EIP1167_SUFFIX")
    impl = "0x" + hex_str[len(EIP1167_PREFIX_HEX) : len(EIP1167_PREFIX_HEX) + 40]
    if impl == ZERO_ADDRESS:
        return EIP1167ProxyInfo(False, None, len(raw), "ZERO_IMPLEMENTATION_ADDRESS")
    return EIP1167ProxyInfo(True, impl, len(raw), None)


def extract_eip1167_implementation(bytecode: str | bytes) -> str | None:
    """Return lowercase 0x implementation address if ``bytecode`` is a valid 45-byte EIP-1167 proxy, else None."""
    raw = _hex_to_bytes(bytecode, "bytecode")
    info = parse_eip1167_proxy(raw)
    return info.implementation if info.is_proxy else None


def extract_push4_selectors(bytecode: str | bytes) -> frozenset[str]:
    """Scan EVM runtime bytecode for PUSH4 (0x63) 4-byte selectors, skipping PUSH1..PUSH32 immediates."""
    raw = _hex_to_bytes(bytecode, "bytecode")
    found: set[str] = set()
    i = 0
    n = len(raw)
    while i < n:
        op = raw[i]
        if op == 0x63 and i + 5 <= n:
            found.add("0x" + raw[i + 1 : i + 5].hex())
            i += 5
        elif 0x60 <= op <= 0x7F:
            i += 1 + (op - 0x5F)
        else:
            i += 1
    return frozenset(found)


def inspect_pool_bytecode(
    bytecode: str | bytes,
    *,
    impl_bytecode: str | bytes | None = None,
) -> BytecodeInspection:
    """Verify pool bytecode (following 45-byte EIP-1167 proxies) for a single supported swap callback."""
    reasons: list[str] = []
    try:
        raw = _hex_to_bytes(bytecode, "bytecode")
    except ValueError as exc:
        return BytecodeInspection(False, False, None, (), (), None, False, (str(exc),))
    if not raw:
        return BytecodeInspection(False, False, None, (), (), None, False, ("EMPTY_BYTECODE",))
    proxy_info = parse_eip1167_proxy(raw)
    target_bytes = raw
    if proxy_info.is_proxy:
        if impl_bytecode is None:
            return BytecodeInspection(
                False, True, proxy_info.implementation, (), (), None, False,
                ("EIP1167_IMPL_BYTECODE_REQUIRED",),
            )
        try:
            target_bytes = _hex_to_bytes(impl_bytecode, "impl_bytecode")
        except ValueError as exc:
            return BytecodeInspection(
                False, True, proxy_info.implementation, (), (), None, False, (str(exc),)
            )
        if not target_bytes:
            return BytecodeInspection(
                False, True, proxy_info.implementation, (), (), None, False, ("EMPTY_IMPL_BYTECODE",)
            )
    sels = extract_push4_selectors(target_bytes)
    matched_sels = tuple(sorted(s for s in sels if s in SUPPORTED_CALLBACKS))
    matched_names = tuple(SUPPORTED_CALLBACKS[s] for s in matched_sels)
    if len(matched_names) == 0:
        reasons.append("NO_SUPPORTED_SWAP_CALLBACK")
    elif len(matched_names) > 1:
        reasons.append(f"AMBIGUOUS_CALLBACKS:{','.join(matched_names)}")
    cb = matched_names[0] if len(matched_names) == 1 else None
    return BytecodeInspection(
        ok=len(reasons) == 0,
        is_eip1167_proxy=proxy_info.is_proxy,
        implementation=proxy_info.implementation,
        callback_selectors=matched_sels,
        callbacks=matched_names,
        callback=cb,
        is_algebra=cb == "algebraSwapCallback",
        reasons=tuple(reasons),
    )


# --------------------------------------------------------------------------- Exact-Decimal CL Price & Reserve Math
def sqrt_price_x96_to_price(sqrt_price_x96: int, decimals0: int, decimals1: int) -> Decimal:
    """Exact Decimal human price of token0 in token1 from ``sqrtPriceX96``."""
    sp = _integer(sqrt_price_x96, "sqrt_price_x96", minimum=1, maximum=(1 << 160) - 1)
    d0 = _integer(decimals0, "decimals0", minimum=0, maximum=36)
    d1 = _integer(decimals1, "decimals1", minimum=0, maximum=36)
    with localcontext(_CTX):
        s = D(sp) / _Q96
        scale = _TEN ** (d0 - d1)
        price = s * s * scale
        if not price.is_finite() or price <= _ZERO:
            raise ValueError("computed pool price must be finite and strictly positive")
        return price


def price_to_sqrt_price_x96(price: Numeric, decimals0: int, decimals1: int) -> int:
    """Exact Decimal inverse: human price of token0 in token1 -> ``uint160 sqrtPriceX96``."""
    px = _decimal(price, "price", positive=True)
    d0 = _integer(decimals0, "decimals0", minimum=0, maximum=36)
    d1 = _integer(decimals1, "decimals1", minimum=0, maximum=36)
    with localcontext(_CTX):
        raw_ratio = px * (_TEN ** (d1 - d0))
        sp = int((raw_ratio.sqrt() * _Q96).to_integral_value(rounding=ROUND_HALF_EVEN))
        if not 1 <= sp < (1 << 160):
            raise ValueError("resulting sqrtPriceX96 outside uint160 bounds")
        return sp


def compute_pool_virtual_reserves(
    sqrt_price_x96: int,
    liquidity: int,
    decimals0: int,
    decimals1: int,
) -> tuple[Decimal, Decimal]:
    """Exact active-tick virtual human reserves ``(x_human, y_human)`` from ``(L, sqrtPriceX96)``."""
    sp = _integer(sqrt_price_x96, "sqrt_price_x96", minimum=1, maximum=(1 << 160) - 1)
    liq = _integer(liquidity, "liquidity", minimum=1, maximum=(1 << 128) - 1)
    d0 = _integer(decimals0, "decimals0", minimum=0, maximum=36)
    d1 = _integer(decimals1, "decimals1", minimum=0, maximum=36)
    with localcontext(_CTX):
        s = D(sp) / _Q96
        L = D(liq)
        x_human = L / (s * (_TEN ** d0))
        y_human = (L * s) / (_TEN ** d1)
        if x_human <= _ZERO or y_human <= _ZERO:
            raise ValueError("virtual reserves must be strictly positive")
        return x_human, y_human


def fetch_pool_observations_via_rpc(
    rpc_call: Callable[[str, list[Any]], Any],
    *,
    now_ms: int,
    pools: Sequence[PoolSpec] = POOLS_V22,
    verify_bytecode: bool = False,
) -> tuple[list[PoolObservation], list[dict[str, str]]]:
    """Read-only pool observer using an injected JSON-RPC callable (never sends or signs transactions).

    ``rpc_call(method, params)`` is invoked solely with ``eth_call`` (and ``eth_getCode`` when
    ``verify_bytecode=True``). Any failing or malformed pool response fails closed into ``rejected``.
    """
    _integer(now_ms, "now_ms", minimum=0, maximum=_MAX_EPOCH_MS)
    observations: list[PoolObservation] = []
    rejected: list[dict[str, str]] = []
    for spec in pools:
        try:
            if verify_bytecode:
                code_hex = rpc_call("eth_getCode", [spec.address, "latest"])
                impl_code = None
                pinfo = parse_eip1167_proxy(code_hex)
                if pinfo.is_proxy and pinfo.implementation:
                    impl_code = rpc_call("eth_getCode", [pinfo.implementation, "latest"])
                insp = inspect_pool_bytecode(code_hex, impl_bytecode=impl_code)
                if not insp.ok:
                    rejected.append({"label": spec.label, "reason": ";".join(insp.reasons)})
                    continue
            if spec.state_kind == STATE_KIND_ALGEBRA:
                state_hex = rpc_call("eth_call", [{"to": spec.address, "data": ABI_SELECTORS["globalState"]}, "latest"])
                gs = decode_global_state_algebra(state_hex)
                sqrt_p, tick, fee_ppm, unlocked = gs.sqrt_price_x96, gs.tick, gs.fee_ppm, gs.unlocked
            else:
                state_hex = rpc_call("eth_call", [{"to": spec.address, "data": ABI_SELECTORS["slot0"]}, "latest"])
                s0 = (
                    decode_slot0_slipstream(state_hex)
                    if spec.state_kind == STATE_KIND_SLIPSTREAM_6TUPLE
                    else decode_slot0_univ3(state_hex)
                )
                sqrt_p, tick, unlocked = s0.sqrt_price_x96, s0.tick, s0.unlocked
                fee_hex = rpc_call("eth_call", [{"to": spec.address, "data": ABI_SELECTORS["fee"]}, "latest"])
                fee_raw = _hex_to_bytes(fee_hex, f"{spec.label}.fee")
                fee_ppm = _decode_uint_word(fee_raw, 24, f"{spec.label}.fee") if len(fee_raw) == 32 else spec.default_fee_ppm
            liq_hex = rpc_call("eth_call", [{"to": spec.address, "data": ABI_SELECTORS["liquidity"]}, "latest"])
            liq_raw = _hex_to_bytes(liq_hex, f"{spec.label}.liquidity")
            if len(liq_raw) != 32:
                raise ValueError(f"invalid liquidity word length {len(liq_raw)}")
            liq = _decode_uint_word(liq_raw, 128, f"{spec.label}.liquidity")
            if liq <= 0:
                raise ValueError("ZERO_LIQUIDITY")
            if not unlocked:
                raise ValueError("POOL_LOCKED")
            t0_spec = TOKENS_V22[spec.token0]
            t1_spec = TOKENS_V22[spec.token1]
            observations.append(
                PoolObservation(
                    label=spec.label,
                    dex=spec.dex,
                    address=spec.address,
                    token0=spec.token0,
                    token1=spec.token1,
                    decimals0=t0_spec.decimals,
                    decimals1=t1_spec.decimals,
                    sqrt_price_x96=sqrt_p,
                    liquidity=liq,
                    fee_ppm=fee_ppm,
                    observed_ms=now_ms,
                    tick=tick,
                    unlocked=unlocked,
                    state_kind=spec.state_kind,
                    callback=spec.callback,
                )
            )
        except Exception as exc:  # fail closed per pool on RPC / decode error
            rejected.append({"label": spec.label, "reason": scrub_text(str(exc))[:160]})
    return observations, rejected


# --------------------------------------------------------------------------- Internal Parsed Records
@dataclass(frozen=True)
class _ParsedPool:
    label: str
    dex: str
    address: str
    token0: str
    token1: str
    decimals0: int
    decimals1: int
    sqrt_price_x96: int
    tick: int
    liquidity: int
    fee_ppm: int
    observed_ms: int
    state_kind: str
    callback: str
    price_0_in_1: Decimal
    x_human: Decimal
    y_human: Decimal
    active_depth_usd: Decimal


@dataclass(frozen=True)
class _ParsedWoofiQuote:
    base_token: str
    quote_token: str
    oracle_price: Decimal
    spread_frac: Decimal
    spread_bp: Decimal
    coeff_k: Decimal
    fee_frac: Decimal
    fee_bp: Decimal


@dataclass(frozen=True)
class _ParsedWoofiState:
    paused: bool
    observed_ms: int
    pool_sizes: dict[str, Decimal]
    quotes: tuple[_ParsedWoofiQuote, ...]
    router_address: str
    pool_address: str


@dataclass(frozen=True)
class _ParsedGasPolicy:
    observed_ms: int
    base_fee_gwei: Decimal
    hype_usd: Decimal
    priority_bid_share: Decimal
    priority_floor_gwei: Decimal
    max_priority_gwei: Decimal
    max_priority_spend_usd: Decimal
    daily_priority_budget_left_usd: Decimal
    daily_gas_budget_left_hype: Decimal
    min_profit_usd: Decimal
    max_tx_gas: int
    block_gas_limit: int
    max_gas_gwei: Decimal

    @property
    def safe_block_gas(self) -> int:
        return min(self.block_gas_limit, SMALL_BLOCK_GAS_LIMIT) * 9 // 10

    def base_gas_usd(self, gas_limit: int) -> Decimal:
        return D(gas_limit) * self.base_fee_gwei / _GWEI * self.hype_usd


@dataclass(frozen=True)
class _ParsedConfig:
    max_age_ms: int
    min_edge_bp: Decimal
    min_size_usd: Decimal
    max_size_usd: Decimal
    hubs: tuple[str, ...]
    fixed_grid_usd: tuple[Decimal, ...]
    golden_round2_iterations: int
    strict_pools: bool
    rpc_endpoint: str
    max_opportunities: int


@dataclass(frozen=True)
class _SwapLeg:
    kind: str  # "CL_POOL" or "WOOFI_PMM"
    venue: str
    pool_id: str
    token_in: str
    token_out: str
    fee_bp: Decimal
    depth_usd: Decimal
    # For CL_POOL:
    r_in: Decimal = _ZERO
    r_out: Decimal = _ZERO
    gamma: Decimal = _ONE
    # For WOOFI_PMM:
    woofi_state: _ParsedWoofiState | None = None
    woofi_quote: _ParsedWoofiQuote | None = None
    woofi_selling_base: bool = False
    token_in_price_usd: Decimal = _ONE
    token_out_price_usd: Decimal = _ONE


# --------------------------------------------------------------------------- Parsing Helpers
def _parse_token_prices(token_prices_usd: Mapping[str, Numeric]) -> dict[str, Decimal]:
    if not isinstance(token_prices_usd, Mapping) or not token_prices_usd:
        raise ValueError("token_prices_usd must be a non-empty mapping")
    _refuse_forbidden_keys(token_prices_usd)
    out: dict[str, Decimal] = {}
    for sym, raw_px in token_prices_usd.items():
        clean = _clean_symbol(sym, "token_prices_usd key")
        px = _decimal(raw_px, f"token_prices_usd[{clean}]", positive=True)
        out[clean] = px
    # Validate kHYPE anchor band when both kHYPE and WHYPE are present (fail closed if broken)
    if "kHYPE" in out and "WHYPE" in out:
        ratio = out["kHYPE"] / out["WHYPE"]
        if not ORACLE_ANCHOR_BAND_MIN <= ratio <= ORACLE_ANCHOR_BAND_MAX:
            raise ValueError(
                f"kHYPE/WHYPE price ratio {ratio} outside oracle anchor band "
                f"[{ORACLE_ANCHOR_BAND_MIN}, {ORACLE_ANCHOR_BAND_MAX}]"
            )
    return out


def _parse_gas_policy(policy: GasPolicy | Mapping | None, now_ms: int, max_age_ms: int) -> _ParsedGasPolicy:
    if policy is None:
        p = GasPolicy(observed_ms=now_ms)
    else:
        p = _coerce(policy, GasPolicy, "gas_policy")
    obs = _check_clock(p.observed_ms, "gas_policy.observed_ms", now_ms, max_age_ms)
    share = _decimal(p.priority_bid_share, "gas_policy.priority_bid_share", maximum=_ONE)
    if share > MAX_PRIORITY_BID_SHARE:
        raise ValueError(
            f"gas_policy.priority_bid_share ({share}) exceeds hard maximum {MAX_PRIORITY_BID_SHARE}"
        )
    floor_gwei = _decimal(p.priority_floor_gwei, "gas_policy.priority_floor_gwei", maximum=D("100"))
    max_prio_gwei = _decimal(p.max_priority_gwei, "gas_policy.max_priority_gwei", maximum=D("1000000"))
    if floor_gwei > max_prio_gwei:
        raise ValueError("gas_policy.priority_floor_gwei exceeds max_priority_gwei")
    return _ParsedGasPolicy(
        observed_ms=obs,
        base_fee_gwei=_decimal(p.base_fee_gwei, "gas_policy.base_fee_gwei", maximum=D("1000")),
        hype_usd=_decimal(p.hype_usd, "gas_policy.hype_usd", positive=True),
        priority_bid_share=share,
        priority_floor_gwei=floor_gwei,
        max_priority_gwei=max_prio_gwei,
        max_priority_spend_usd=_decimal(p.max_priority_spend_usd, "gas_policy.max_priority_spend_usd"),
        daily_priority_budget_left_usd=_decimal(
            p.daily_priority_budget_left_usd, "gas_policy.daily_priority_budget_left_usd"
        ),
        daily_gas_budget_left_hype=_decimal(
            p.daily_gas_budget_left_hype, "gas_policy.daily_gas_budget_left_hype"
        ),
        min_profit_usd=_decimal(p.min_profit_usd, "gas_policy.min_profit_usd", positive=True),
        max_tx_gas=_integer(p.max_tx_gas, "gas_policy.max_tx_gas", minimum=100_000, maximum=SMALL_BLOCK_MAX_TX_GAS),
        block_gas_limit=_integer(
            p.block_gas_limit, "gas_policy.block_gas_limit", minimum=100_000, maximum=30_000_000
        ),
        max_gas_gwei=_decimal(p.max_gas_gwei, "gas_policy.max_gas_gwei", positive=True, maximum=D("1000")),
    )


def _parse_config(config: ArbTelemetryConfig | Mapping | None) -> _ParsedConfig:
    c = ArbTelemetryConfig() if config is None else _coerce(config, ArbTelemetryConfig, "config")
    max_age = _integer(c.max_age_ms, "config.max_age_ms", minimum=1, maximum=86_400_000)
    min_edge = _decimal(c.min_edge_bp, "config.min_edge_bp", maximum=D("10000"))
    min_sz = _decimal(c.min_size_usd, "config.min_size_usd", positive=True)
    max_sz = _decimal(c.max_size_usd, "config.max_size_usd", positive=True)
    if min_sz > max_sz:
        raise ValueError("config.min_size_usd cannot exceed config.max_size_usd")
    if isinstance(c.hubs, (str, bytes)) or not isinstance(c.hubs, Iterable):
        raise ValueError("config.hubs must be a sequence of token symbols")
    hubs = tuple(dict.fromkeys(_clean_symbol(h, "config.hub") for h in c.hubs))
    if not hubs:
        raise ValueError("config.hubs must not be empty")
    if isinstance(c.fixed_grid_usd, (str, bytes)) or not isinstance(c.fixed_grid_usd, Iterable):
        raise ValueError("config.fixed_grid_usd must be a sequence")
    grid = tuple(sorted(_decimal(g, "config.fixed_grid_usd", positive=True) for g in c.fixed_grid_usd))
    if not grid:
        raise ValueError("config.fixed_grid_usd must not be empty")
    if not isinstance(c.strict_pools, bool):
        raise ValueError("config.strict_pools must be a bool")
    if not isinstance(c.rpc_endpoint, str):
        raise ValueError("config.rpc_endpoint must be a string")
    return _ParsedConfig(
        max_age_ms=max_age,
        min_edge_bp=min_edge,
        min_size_usd=min_sz,
        max_size_usd=max_sz,
        hubs=hubs,
        fixed_grid_usd=grid,
        golden_round2_iterations=_integer(c.golden_round2_iterations, "config.golden_round2_iterations", minimum=4, maximum=200),
        strict_pools=c.strict_pools,
        rpc_endpoint=scrub_rpc_url(c.rpc_endpoint),
        max_opportunities=_integer(c.max_opportunities, "config.max_opportunities", minimum=1, maximum=500),
    )


def _parse_flash_liquidity(
    flash_liquidity_usd: Mapping[str, Mapping[str, Numeric]] | None,
) -> dict[str, dict[str, Decimal]]:
    if flash_liquidity_usd is None:
        return {k: dict(v) for k, v in DEFAULT_FLASH_LIQUIDITY_USD.items()}
    if not isinstance(flash_liquidity_usd, Mapping):
        raise ValueError("flash_liquidity_usd must be a mapping of lender -> {token: usd}")
    _refuse_forbidden_keys(flash_liquidity_usd)
    book: dict[str, dict[str, Decimal]] = {MORPHO_BLUE_LENDER: {}, HYPERLEND_LENDER: {}}
    for lender, assets in flash_liquidity_usd.items():
        if lender not in FLASH_PREMIUM_BP:
            raise ValueError(f"unknown flash lender '{lender}' (expected {LENDER_ORDER})")
        if not isinstance(assets, Mapping):
            raise ValueError(f"flash_liquidity_usd[{lender}] must be a mapping")
        for sym, raw_usd in assets.items():
            clean = _clean_symbol(sym, f"flash_liquidity_usd[{lender}] token")
            book[lender][clean] = _decimal(raw_usd, f"flash_liquidity_usd[{lender}][{clean}]")
    return book


def _parse_pool_obs(
    obs: PoolObservation | Mapping,
    token_prices: Mapping[str, Decimal],
    now_ms: int,
    max_age_ms: int,
) -> _ParsedPool:
    p = _coerce(obs, PoolObservation, "pool_observation")
    label = _clean_symbol(p.label, "pool.label")
    dex = _clean_symbol(p.dex, "pool.dex")
    addr = _check_address(p.address, f"{label}.address")
    t0 = _clean_symbol(p.token0, f"{label}.token0")
    t1 = _clean_symbol(p.token1, f"{label}.token1")
    if t0 == t1:
        raise ValueError(f"{label}: token0 equals token1")
    if t0 not in token_prices or t1 not in token_prices:
        raise ValueError(f"{label}: missing USD reference price for {t0}/{t1}")
    d0 = _integer(p.decimals0, f"{label}.decimals0", minimum=0, maximum=36)
    d1 = _integer(p.decimals1, f"{label}.decimals1", minimum=0, maximum=36)
    sp = _integer(p.sqrt_price_x96, f"{label}.sqrt_price_x96", minimum=1, maximum=(1 << 160) - 1)
    liq = _integer(p.liquidity, f"{label}.liquidity", minimum=1, maximum=(1 << 128) - 1)
    fee_ppm = _integer(p.fee_ppm, f"{label}.fee_ppm", minimum=0, maximum=999_999)
    tick = _integer(p.tick, f"{label}.tick", minimum=MIN_UNIV3_TICK, maximum=MAX_UNIV3_TICK)
    if not isinstance(p.unlocked, bool):
        raise ValueError(f"{label}.unlocked must be a bool")
    if not p.unlocked:
        raise ValueError(f"{label}: pool is locked (unlocked=False)")
    if p.state_kind not in VALID_STATE_KINDS:
        raise ValueError(f"{label}: invalid state_kind {p.state_kind}")
    obs_ms = _check_clock(p.observed_ms, f"{label}.observed_ms", now_ms, max_age_ms)
    px = sqrt_price_x96_to_price(sp, d0, d1)
    x_human, y_human = compute_pool_virtual_reserves(sp, liq, d0, d1)
    depth_usd = min(x_human * token_prices[t0], y_human * token_prices[t1])
    if depth_usd <= _ZERO:
        raise ValueError(f"{label}: active depth must be strictly positive")
    return _ParsedPool(
        label=label,
        dex=dex,
        address=addr,
        token0=t0,
        token1=t1,
        decimals0=d0,
        decimals1=d1,
        sqrt_price_x96=sp,
        tick=tick,
        liquidity=liq,
        fee_ppm=fee_ppm,
        observed_ms=obs_ms,
        state_kind=p.state_kind,
        callback=_clean_symbol(p.callback, f"{label}.callback"),
        price_0_in_1=px,
        x_human=x_human,
        y_human=y_human,
        active_depth_usd=depth_usd,
    )


def _parse_woofi_state(
    woofi_state: WoofiPoolState | Mapping,
    now_ms: int,
    max_age_ms: int,
) -> _ParsedWoofiState:
    ws = _coerce(woofi_state, WoofiPoolState, "woofi_state")
    if not isinstance(ws.paused, bool):
        raise ValueError("woofi_state.paused must be a bool")
    obs_ms = _check_clock(ws.observed_ms, "woofi_state.observed_ms", now_ms, max_age_ms)
    router = _check_address(ws.router_address, "woofi_state.router_address")
    pool_addr = _check_address(ws.pool_address, "woofi_state.pool_address")
    if not isinstance(ws.pool_sizes, Mapping):
        raise ValueError("woofi_state.pool_sizes must be a mapping")
    _refuse_forbidden_keys(ws.pool_sizes)
    sizes: dict[str, Decimal] = {}
    for sym, raw_sz in ws.pool_sizes.items():
        clean = _clean_symbol(sym, "woofi_state.pool_sizes key")
        sizes[clean] = _decimal(raw_sz, f"woofi_state.pool_sizes[{clean}]")
    if isinstance(ws.quotes, (str, bytes, Mapping)) or not isinstance(ws.quotes, Iterable):
        raise ValueError("woofi_state.quotes must be a sequence")
    parsed_quotes: list[_ParsedWoofiQuote] = []
    seen_pairs: set[tuple[str, str]] = set()
    for q_obj in ws.quotes:
        q = _coerce(q_obj, WoofiQuote, "woofi_quote")
        base = _clean_symbol(q.base_token, "woofi_quote.base_token")
        quote = _clean_symbol(q.quote_token, "woofi_quote.quote_token")
        if base == quote:
            raise ValueError(f"woofi_quote: base_token equals quote_token ({base})")
        pair_key = tuple(sorted((base, quote)))
        if pair_key in seen_pairs:
            raise ValueError(f"woofi_quote: duplicate pair {base}/{quote}")
        seen_pairs.add(pair_key)
        oracle_px = _decimal(q.oracle_price, f"woofi_quote[{base}/{quote}].oracle_price", positive=True)
        spread_bp = _decimal(q.spread_bp, f"woofi_quote[{base}/{quote}].spread_bp", maximum=D("5000"))
        coeff_k = _decimal(q.coeff_k, f"woofi_quote[{base}/{quote}].coeff_k", maximum=D("1"))
        fee_bp = _decimal(q.fee_bp, f"woofi_quote[{base}/{quote}].fee_bp", maximum=D("1000"))
        parsed_quotes.append(
            _ParsedWoofiQuote(
                base_token=base,
                quote_token=quote,
                oracle_price=oracle_px,
                spread_frac=spread_bp / _BP_SCALE,
                spread_bp=spread_bp,
                coeff_k=coeff_k,
                fee_frac=fee_bp / _BP_SCALE,
                fee_bp=fee_bp,
            )
        )
    return _ParsedWoofiState(
        paused=ws.paused,
        observed_ms=obs_ms,
        pool_sizes=sizes,
        quotes=tuple(parsed_quotes),
        router_address=router,
        pool_address=pool_addr,
    )


# --------------------------------------------------------------------------- WOOFi sPMM Quoter
def _woofi_leg_output(
    state: _ParsedWoofiState,
    quote: _ParsedWoofiQuote,
    selling_base: bool,
    amount_in: Decimal,
    token_in_price_usd: Decimal,
    *,
    apply_fee: bool = True,
    enforce_cap: bool = False,
) -> tuple[Decimal, Decimal]:
    """Exact WooPPV2 sPMM output ``(amount_out, max_allowed_out)`` for one leg.

    Uses the sPMM pricing curve:
      * selling base (base -> quote):
          ``notional_usd = amount_in_net * token_in_price_usd``
          ``factor = 1 - spread - coeff_k * notional_usd``
          ``quote_out = amount_in_net * oracle_price * factor``
      * selling quote (quote -> base):
          ``notional_usd = amount_in_net * token_in_price_usd``
          ``factor = 1 - spread - coeff_k * notional_usd``
          ``base_out = (amount_in_net / oracle_price) * factor``
    Returns ``(0, max_allowed_out)`` when ``paused`` or factor <= 0; raises when ``enforce_cap=True``
    and ``amount_out > 0.50 * pool_size(token_out)``.
    """
    token_out = quote.quote_token if selling_base else quote.base_token
    pool_size_out = state.pool_sizes.get(token_out, _ZERO)
    max_allowed_out = pool_size_out * WOOFI_MAX_INVENTORY_FRACTION
    if state.paused or pool_size_out <= _ZERO or amount_in <= _ZERO:
        if enforce_cap:
            if state.paused:
                raise ValueError("WOOFI_POOL_PAUSED")
            if pool_size_out <= _ZERO:
                raise ValueError(f"WOOFI_ZERO_LIQUIDITY:{token_out}")
        return _ZERO, max_allowed_out
    gamma = (_ONE - quote.fee_frac) if apply_fee else _ONE
    spread = quote.spread_frac if apply_fee else _ZERO
    amt_net = amount_in * gamma
    notional_usd = amt_net * token_in_price_usd
    factor = _ONE - spread - quote.coeff_k * notional_usd
    if factor <= _ZERO:
        return _ZERO, max_allowed_out
    if selling_base:
        out_tokens = amt_net * quote.oracle_price * factor
    else:
        out_tokens = (amt_net / quote.oracle_price) * factor
    if out_tokens > max_allowed_out:
        if enforce_cap:
            raise ValueError(
                f"WOOFI_INVENTORY_CAP_EXCEEDED: out={out_tokens} > 0.50*pool_size({token_out})={max_allowed_out}"
            )
        return _ZERO, max_allowed_out
    return out_tokens, max_allowed_out


def quote_woofi_swap(
    woofi_state: WoofiPoolState | Mapping,
    token_in: str,
    token_out: str,
    amount_in: Numeric,
    *,
    now_ms: int,
    token_prices_usd: Mapping[str, Numeric] | None = None,
    max_age_ms: int = DEFAULT_MAX_AGE_MS,
) -> WoofiSwapQuote:
    """Quote a WOOFi PMM swap enforcing ``not woo_paused`` and ``amount_out <= 0.50 * pool_size(token_out)``."""
    with localcontext(_CTX):
        now_i = _integer(now_ms, "now_ms", minimum=0, maximum=_MAX_EPOCH_MS)
        age_i = _integer(max_age_ms, "max_age_ms", minimum=1, maximum=86_400_000)
        state = _parse_woofi_state(woofi_state, now_i, age_i)
        if state.paused:
            raise ValueError("WOOFI_POOL_PAUSED: WooPPV2 is paused (fail closed)")
        tin = _clean_symbol(token_in, "token_in")
        tout = _clean_symbol(token_out, "token_out")
        if tin == tout:
            raise ValueError("token_in and token_out must differ")
        amt_in = _decimal(amount_in, "amount_in", positive=True)
        matched: tuple[_ParsedWoofiQuote, bool] | None = None
        for q in state.quotes:
            if q.base_token == tin and q.quote_token == tout:
                matched = (q, True)
                break
            if q.quote_token == tin and q.base_token == tout:
                matched = (q, False)
                break
        if matched is None:
            raise ValueError(f"WOOFI_PAIR_NOT_QUOTED: {tin}->{tout}")
        q, selling_base = matched
        pool_sz_out = state.pool_sizes.get(tout, _ZERO)
        if pool_sz_out <= _ZERO:
            raise ValueError(f"WOOFI_ZERO_LIQUIDITY: pool_size({tout}) <= 0")
        prices = _parse_token_prices(token_prices_usd) if token_prices_usd is not None else {}
        if tin in prices:
            tin_px_usd = prices[tin]
        elif not selling_base and tin in ("USDC", "USDT0"):
            tin_px_usd = _ONE
        elif selling_base and tout in ("USDC", "USDT0"):
            tin_px_usd = q.oracle_price
        else:
            raise ValueError(f"missing USD price for {tin}")
        amt_out, max_allowed = _woofi_leg_output(
            state, q, selling_base, amt_in, tin_px_usd, apply_fee=True, enforce_cap=True
        )
        if amt_out <= _ZERO:
            raise ValueError("WOOFI_EXCESSIVE_IMPACT: sPMM quote factor <= 0")
        zero_fee_out, _ = _woofi_leg_output(
            state, q, selling_base, amt_in, tin_px_usd, apply_fee=False, enforce_cap=False
        )
        if zero_fee_out <= _ZERO:
            zero_fee_out = amt_out
        return WoofiSwapQuote(
            token_in=tin,
            token_out=tout,
            amount_in=amt_in,
            amount_out=amt_out,
            zero_fee_amount_out=zero_fee_out,
            effective_price=amt_out / amt_in,
            fee_drag_tokens=max(_ZERO, zero_fee_out - amt_out),
            pool_size_out=pool_sz_out,
            max_allowed_out=max_allowed,
            inventory_utilization=amt_out / pool_sz_out,
        )


# --------------------------------------------------------------------------- Priority Bid (Kit v2.1/v2.2 Parity)
def _wei_floor(usd: Decimal, hype_usd: Decimal) -> int:
    return int((usd / hype_usd * _WEI).to_integral_value(rounding=ROUND_FLOOR))


def _plan_priority_bid_internal(net_before_bid_usd: Decimal, gas_limit: int, policy: _ParsedGasPolicy) -> dict:
    hype = policy.hype_usd
    base_wei = int((policy.base_fee_gwei * _GWEI).to_integral_value(rounding=ROUND_CEILING))
    reject = {
        "ok": False,
        "per_gas_wei": 0,
        "priority_gwei": _ZERO,
        "spend_wei": 0,
        "priority_bid_usd": _ZERO,
        "net_after_bid_usd": net_before_bid_usd,
        "limited_by": None,
        "share_bp": int((policy.priority_bid_share * _BP_SCALE).to_integral_value(rounding=ROUND_FLOOR)),
    }
    if gas_limit <= 0:
        return reject | {"reason": "NO_GAS_LIMIT"}
    if policy.base_fee_gwei > policy.max_gas_gwei:
        return reject | {"reason": "BASE_FEE_ABOVE_CAP"}
    if gas_limit > policy.max_tx_gas or gas_limit > policy.safe_block_gas:
        return reject | {"reason": "GAS_ABOVE_SMALL_BLOCK_CAP"}
    net_wei = _wei_floor(net_before_bid_usd, hype)
    min_wei = int((policy.min_profit_usd / hype * _WEI).to_integral_value(rounding=ROUND_CEILING))
    if net_wei <= min_wei:
        return reject | {"reason": "NET_AT_OR_BELOW_MIN_PROFIT_BEFORE_BID"}
    gas_left_wei = int((policy.daily_gas_budget_left_hype * _WEI).to_integral_value(rounding=ROUND_FLOOR))
    if gas_limit * base_wei > gas_left_wei:
        return reject | {"reason": "DAILY_GAS_BUDGET_EXHAUSTED"}
    share_bp = reject["share_bp"]
    floor_wei = int((policy.priority_floor_gwei * _GWEI).to_integral_value(rounding=ROUND_CEILING))
    cap = int((policy.max_priority_gwei * _GWEI).to_integral_value(rounding=ROUND_FLOOR))
    cap_by = "perGasCap"
    per_tx = _wei_floor(policy.max_priority_spend_usd, hype) // gas_limit
    if per_tx < cap:
        cap, cap_by = per_tx, "perTxCap"
    prio_left_wei = (
        _wei_floor(policy.daily_priority_budget_left_usd, hype)
        if policy.daily_priority_budget_left_usd > _ZERO
        else 0
    )
    budget_wei = min(prio_left_wei, gas_left_wei - gas_limit * base_wei)
    by_day = max(budget_wei, 0) // gas_limit
    if by_day < cap:
        cap, cap_by = by_day, "dailyBudget"
    if cap < floor_wei:
        return reject | {"reason": f"PRIORITY_CAP_BELOW_FLOOR ({cap_by})", "limited_by": cap_by}
    per_gas = (net_wei * share_bp) // 10_000 // gas_limit
    limited = "share"
    if per_gas < floor_wei:
        per_gas, limited = floor_wei, "floor"
    if per_gas > cap:
        per_gas, limited = cap, cap_by
    if net_wei - per_gas * gas_limit <= min_wei:
        keep = (net_wei - min_wei - 1) // gas_limit
        if keep < floor_wei:
            return reject | {"reason": "NET_AFTER_BID_AT_OR_BELOW_MIN_PROFIT"}
        per_gas, limited = keep, "minProfit"
    spend_wei = per_gas * gas_limit
    bid_usd = D(spend_wei) / _WEI * hype
    return {
        "ok": True,
        "reason": None,
        "per_gas_wei": per_gas,
        "priority_gwei": D(per_gas) / _GWEI,
        "spend_wei": spend_wei,
        "priority_bid_usd": bid_usd,
        "net_after_bid_usd": net_before_bid_usd - bid_usd,
        "limited_by": limited,
        "share_bp": share_bp,
    }


def plan_priority_bid(
    net_before_bid_usd: Numeric,
    gas_limit: int,
    policy: GasPolicy | Mapping,
    *,
    now_ms: int,
    max_age_ms: int = DEFAULT_MAX_AGE_MS,
) -> dict:
    """Owner-locked priority-fee bid (30% default share, 50% hard cap) matching ``keeper_engine.mjs``."""
    with localcontext(_CTX):
        now_i = _integer(now_ms, "now_ms", minimum=0, maximum=_MAX_EPOCH_MS)
        age_i = _integer(max_age_ms, "max_age_ms", minimum=1, maximum=86_400_000)
        pol = _parse_gas_policy(policy, now_i, age_i)
        net = _decimal(net_before_bid_usd, "net_before_bid_usd", nonnegative=False)
        gas = _integer(gas_limit, "gas_limit", minimum=1, maximum=SMALL_BLOCK_GAS_LIMIT)
        return _plan_priority_bid_internal(net, gas, pol)


# --------------------------------------------------------------------------- Analytical L-Seeded + 2-Round Golden Sizer
def _make_cl_leg(pool: _ParsedPool, token_in: str, token_prices: Mapping[str, Decimal]) -> _SwapLeg:
    if token_in == pool.token0:
        r_in, r_out, tout = pool.x_human, pool.y_human, pool.token1
    elif token_in == pool.token1:
        r_in, r_out, tout = pool.y_human, pool.x_human, pool.token0
    else:
        raise ValueError(f"{pool.label}: token_in {token_in} not in ({pool.token0}, {pool.token1})")
    return _SwapLeg(
        kind="CL_POOL",
        venue=pool.dex,
        pool_id=pool.label,
        token_in=token_in,
        token_out=tout,
        fee_bp=D(pool.fee_ppm) / _HUNDRED,
        depth_usd=pool.active_depth_usd,
        r_in=r_in,
        r_out=r_out,
        gamma=_ONE - D(pool.fee_ppm) / _PPM_SCALE,
        token_in_price_usd=token_prices[token_in],
        token_out_price_usd=token_prices[tout],
    )


def _make_woofi_leg(
    state: _ParsedWoofiState,
    quote: _ParsedWoofiQuote,
    selling_base: bool,
    token_prices: Mapping[str, Decimal],
) -> _SwapLeg:
    tin = quote.base_token if selling_base else quote.quote_token
    tout = quote.quote_token if selling_base else quote.base_token
    pool_sz_out = state.pool_sizes.get(tout, _ZERO)
    max_out_usd = pool_sz_out * WOOFI_MAX_INVENTORY_FRACTION * token_prices[tout]
    return _SwapLeg(
        kind="WOOFI_PMM",
        venue="woofi_pmm",
        pool_id=f"woofi_{quote.base_token}_{quote.quote_token}",
        token_in=tin,
        token_out=tout,
        fee_bp=quote.spread_bp + quote.fee_bp,
        depth_usd=max_out_usd,
        woofi_state=state,
        woofi_quote=quote,
        woofi_selling_base=selling_base,
        token_in_price_usd=token_prices[tin],
        token_out_price_usd=token_prices[tout],
    )


def _eval_leg(leg: _SwapLeg, amount_in: Decimal, *, apply_fee: bool = True) -> Decimal:
    if amount_in <= _ZERO:
        return _ZERO
    if leg.kind == "CL_POOL":
        g = leg.gamma if apply_fee else _ONE
        net_in = amount_in * g
        return (leg.r_out * net_in) / (leg.r_in + net_in)
    assert leg.woofi_state is not None and leg.woofi_quote is not None
    out_tokens, _ = _woofi_leg_output(
        leg.woofi_state,
        leg.woofi_quote,
        leg.woofi_selling_base,
        amount_in,
        leg.token_in_price_usd,
        apply_fee=apply_fee,
        enforce_cap=False,
    )
    return out_tokens


def _eval_route(legs: Sequence[_SwapLeg], borrow_tokens: Decimal, *, apply_fee: bool = True) -> Decimal:
    amt = borrow_tokens
    for leg in legs:
        amt = _eval_leg(leg, amt, apply_fee=apply_fee)
        if amt <= _ZERO:
            return _ZERO
    return amt


def _analytical_l_seed_tokens(legs: Sequence[_SwapLeg], flash_premium_frac: Decimal) -> Decimal:
    """Exact closed-form Mobius seed ``x_seed = (sqrt(a*b / (1 + p)) - b) / c`` from active liquidity ``L``.

    For CL legs, uses exact virtual reserves ``(r_in, r_out)`` derived from ``(L, sqrtPriceX96)``.
    For WOOFi sPMM legs, approximates ``(1 - s - k*N)`` to second order as ``(1 - s) / (1 + k*N/(1 - s))``,
    giving a tight analytical seed that Round 1 + Round 2 golden-section then refines on the exact curve.
    """
    a, b, c = _ONE, _ONE, _ZERO
    for leg in legs:
        if leg.kind == "CL_POOL":
            r_in, r_out, g = leg.r_in, leg.r_out, leg.gamma
        else:
            assert leg.woofi_quote is not None
            q = leg.woofi_quote
            g = (_ONE - q.fee_frac) * (_ONE - q.spread_frac)
            if g <= _ZERO:
                return _ZERO
            spot_rate = q.oracle_price if leg.woofi_selling_base else (_ONE / q.oracle_price)
            if q.coeff_k > _ZERO:
                # Local virtual input reserve in token_in units matching slope -k * price_in / (1 - s)
                r_in = (_ONE - q.spread_frac) / (q.coeff_k * leg.token_in_price_usd)
            else:
                r_in = D("1e18")
            r_out = r_in * spot_rate
        a, b, c = r_out * g * a, r_in * b, r_in * c + g * a
    one_plus_p = _ONE + flash_premium_frac
    if a <= b * one_plus_p:
        return _ZERO
    if c <= _ZERO:
        return _INPUT_MAX
    return ((a * b / one_plus_p).sqrt() - b) / c


def _woofi_route_upper_bound_usd(legs: Sequence[_SwapLeg], borrow_price_usd: Decimal, cap_usd: Decimal) -> Decimal:
    """Tight USD upper bound ensuring every WOOFi leg strictly obeys ``out <= 0.50 * pool_size(token_out)``."""
    upper = cap_usd
    has_woofi = any(leg.kind == "WOOFI_PMM" for leg in legs)
    if not has_woofi:
        return upper

    def _within_caps(size_usd: Decimal) -> bool:
        amt = size_usd / borrow_price_usd
        for leg in legs:
            if leg.kind == "WOOFI_PMM":
                assert leg.woofi_state is not None and leg.woofi_quote is not None
                out_t, max_out = _woofi_leg_output(
                    leg.woofi_state,
                    leg.woofi_quote,
                    leg.woofi_selling_base,
                    amt,
                    leg.token_in_price_usd,
                    apply_fee=True,
                    enforce_cap=False,
                )
                if out_t <= _ZERO or out_t > max_out:
                    return False
                amt = out_t
            else:
                amt = _eval_leg(leg, amt, apply_fee=True)
                if amt <= _ZERO:
                    return False
        return True

    if _within_caps(upper):
        return upper
    # Binary search largest feasible USD size within WOOFi 50% pool_size cap
    lo, hi = _ZERO, upper
    for _ in range(48):
        mid = (lo + hi) / _TWO
        if mid <= _ZERO:
            break
        if _within_caps(mid):
            lo = mid
        else:
            hi = mid
    return lo


def _size_for_lender(
    legs: Sequence[_SwapLeg],
    borrow_price_usd: Decimal,
    lender: str,
    lender_cap_usd: Decimal,
    min_size_usd: Decimal,
    max_size_usd: Decimal,
    round2_iters: int,
) -> dict:
    """Run Analytical L-Seed + Round-1 Bracket + Round-2 Golden-Section Continuous Sizer for one lender."""
    premium_bp = FLASH_PREMIUM_BP[lender]
    premium_frac = premium_bp / _BP_SCALE
    raw_cap_usd = min(max_size_usd, lender_cap_usd)
    eff_max_usd = _woofi_route_upper_bound_usd(legs, borrow_price_usd, raw_cap_usd)

    def _pre_gas_profit(size_usd: Decimal) -> Decimal:
        if size_usd <= _ZERO:
            return _ZERO
        borrow_tokens = size_usd / borrow_price_usd
        out_tokens = _eval_route(legs, borrow_tokens, apply_fee=True)
        if out_tokens <= _ZERO:
            return -size_usd * (_ONE + premium_frac)
        return (out_tokens - borrow_tokens * (_ONE + premium_frac)) * borrow_price_usd

    if eff_max_usd < min_size_usd:
        return {
            "lender": lender,
            "flash_fee_bp": premium_bp,
            "feasible": False,
            "effective_max_usd": eff_max_usd,
            "analytical_seed_usd": _ZERO,
            "round1_bracket_usd": (_ZERO, _ZERO),
            "round2_bracket_usd": (_ZERO, _ZERO),
            "optimal_size_usd": _ZERO,
            "pre_gas_profit_usd": _ZERO,
        }

    # Step 0: Exact Analytical L-Seed
    seed_tokens = _analytical_l_seed_tokens(legs, premium_frac)
    analytical_seed_raw_usd = seed_tokens * borrow_price_usd
    if analytical_seed_raw_usd <= _ZERO:
        return {
            "lender": lender,
            "flash_fee_bp": premium_bp,
            "feasible": False,
            "effective_max_usd": eff_max_usd,
            "analytical_seed_usd": _ZERO,
            "round1_bracket_usd": (min_size_usd, eff_max_usd),
            "round2_bracket_usd": (min_size_usd, min_size_usd),
            "optimal_size_usd": _ZERO,
            "pre_gas_profit_usd": _ZERO,
        }
    s0 = min(eff_max_usd, max(min_size_usd, analytical_seed_raw_usd))

    # Step 1: Round 1 — Analytical-Seeded Golden-Ratio Bracket Sweep (PR-M2 RTT 1)
    inv_phi = (_FIVE.sqrt() - _ONE) / _TWO
    lo0 = max(min_size_usd, s0 / _FOUR)
    hi0 = min(eff_max_usd, s0 * _FOUR)
    probe_set = {
        min_size_usd,
        lo0,
        lo0 + (_ONE - inv_phi) * (s0 - lo0),
        s0,
        s0 + inv_phi * (hi0 - s0),
        hi0,
        eff_max_usd,
    }
    probes = sorted(p for p in probe_set if min_size_usd <= p <= eff_max_usd)
    vals = [_pre_gas_profit(p) for p in probes]
    best_i = max(range(len(probes)), key=lambda i: vals[i])
    a1 = probes[max(0, best_i - 1)]
    b1 = probes[min(len(probes) - 1, best_i + 1)]
    # Ensure a boundary winner isn't pinched away from true optimum
    if best_i == 0 and probes[0] > min_size_usd:
        a1 = min_size_usd
    if best_i == len(probes) - 1 and probes[-1] < eff_max_usd:
        b1 = eff_max_usd
    round1_bracket = (a1, b1)

    # Step 2: Round 2 — Golden-Section Continuous Refinement (PR-M2 RTT 2)
    a, b = a1, b1
    if b > a:
        c = b - inv_phi * (b - a)
        d = a + inv_phi * (b - a)
        fc = _pre_gas_profit(c)
        fd = _pre_gas_profit(d)
        for _ in range(round2_iters):
            if fc >= fd:
                b, d, fd = d, c, fc
                c = b - inv_phi * (b - a)
                fc = _pre_gas_profit(c)
            else:
                a, c, fc = c, d, fd
                d = a + inv_phi * (b - a)
                fd = _pre_gas_profit(d)
    mid = (a + b) / _TWO
    candidates = [min_size_usd, s0, probes[best_i], a, mid, b, eff_max_usd]
    best_size = max(candidates, key=_pre_gas_profit)
    best_pre_gas = _pre_gas_profit(best_size)
    if best_pre_gas <= _ZERO:
        return {
            "lender": lender,
            "flash_fee_bp": premium_bp,
            "feasible": False,
            "effective_max_usd": eff_max_usd,
            "analytical_seed_usd": s0,
            "round1_bracket_usd": round1_bracket,
            "round2_bracket_usd": (a, b),
            "optimal_size_usd": _ZERO,
            "pre_gas_profit_usd": _ZERO,
        }
    return {
        "lender": lender,
        "flash_fee_bp": premium_bp,
        "feasible": True,
        "effective_max_usd": eff_max_usd,
        "analytical_seed_usd": s0,
        "round1_bracket_usd": round1_bracket,
        "round2_bracket_usd": (a, b),
        "optimal_size_usd": best_size,
        "pre_gas_profit_usd": best_pre_gas,
    }


def _evaluate_sized_route(
    legs: Sequence[_SwapLeg],
    *,
    borrow_token: str,
    borrow_price_usd: Decimal,
    gas_limit: int,
    flash_book: Mapping[str, Mapping[str, Decimal]],
    policy: _ParsedGasPolicy,
    cfg: _ParsedConfig,
) -> dict:
    """Size a route across Morpho 0 bp vs HyperLend 4 bp, apply gas + priority bid, and compare fixed grid."""
    morpho_cap = flash_book.get(MORPHO_BLUE_LENDER, {}).get(borrow_token, _ZERO)
    hyperlend_cap = flash_book.get(HYPERLEND_LENDER, {}).get(borrow_token, _ZERO)

    morpho_res = _size_for_lender(
        legs, borrow_price_usd, MORPHO_BLUE_LENDER, morpho_cap,
        cfg.min_size_usd, cfg.max_size_usd, cfg.golden_round2_iterations,
    )
    hl_res = _size_for_lender(
        legs, borrow_price_usd, HYPERLEND_LENDER, hyperlend_cap,
        cfg.min_size_usd, cfg.max_size_usd, cfg.golden_round2_iterations,
    )

    # Ties go to Morpho Blue (0 bp)
    chosen = morpho_res
    if (not morpho_res["feasible"] and hl_res["feasible"]) or (
        hl_res["feasible"] and hl_res["pre_gas_profit_usd"] > morpho_res["pre_gas_profit_usd"]
    ):
        chosen = hl_res

    gas_cost_usd = policy.base_gas_usd(gas_limit)
    morpho_net_before_bid = (
        morpho_res["pre_gas_profit_usd"] - gas_cost_usd if morpho_res["feasible"] else -gas_cost_usd
    )
    hl_net_before_bid = (
        hl_res["pre_gas_profit_usd"] - gas_cost_usd if hl_res["feasible"] else -gas_cost_usd
    )

    size_usd = chosen["optimal_size_usd"].quantize(_USD_QUANT, rounding=ROUND_FLOOR)
    lender = chosen["lender"] if chosen["feasible"] else "NONE"
    flash_fee_bp = chosen["flash_fee_bp"] if chosen["feasible"] else _ZERO
    gas_cost_usd = gas_cost_usd.quantize(_USD_QUANT, rounding=ROUND_HALF_EVEN)

    if not chosen["feasible"] or size_usd <= _ZERO:
        gross_usd = _ZERO
        fee_drag_usd = _ZERO
        flash_cost_usd = _ZERO
        pre_gas_usd = _ZERO
        net_before_bid_usd = -gas_cost_usd
        bid = {
            "ok": False,
            "reason": "NO_PROFITABLE_SIZE_OR_FLASH_LIQUIDITY",
            "priority_bid_usd": _ZERO,
            "priority_gwei": _ZERO,
            "limited_by": None,
            "net_after_bid_usd": net_before_bid_usd,
        }
        priority_bid_usd = _ZERO
        net_executable_usd = net_before_bid_usd
        executable = False
        reject_reason = bid["reason"]
    else:
        borrow_tokens = size_usd / borrow_price_usd
        out_after_fee = _eval_route(legs, borrow_tokens, apply_fee=True)
        out_zero_fee = _eval_route(legs, borrow_tokens, apply_fee=False)
        if out_zero_fee < out_after_fee:
            out_zero_fee = out_after_fee
        gross_usd = ((out_zero_fee - borrow_tokens) * borrow_price_usd).quantize(_USD_QUANT, rounding=ROUND_HALF_EVEN)
        fee_drag_usd = ((out_zero_fee - out_after_fee) * borrow_price_usd).quantize(_USD_QUANT, rounding=ROUND_HALF_EVEN)
        flash_cost_usd = (size_usd * (flash_fee_bp / _BP_SCALE)).quantize(_USD_QUANT, rounding=ROUND_HALF_EVEN)
        pre_gas_usd = gross_usd - fee_drag_usd - flash_cost_usd
        net_before_bid_usd = pre_gas_usd - gas_cost_usd
        bid = _plan_priority_bid_internal(net_before_bid_usd, gas_limit, policy)
        if bid["ok"]:
            priority_bid_usd = bid["priority_bid_usd"].quantize(_USD_QUANT, rounding=ROUND_HALF_EVEN)
            net_executable_usd = net_before_bid_usd - priority_bid_usd
            executable = net_executable_usd > policy.min_profit_usd
            reject_reason = None if executable else "BELOW_MIN_PROFIT_USD"
        else:
            priority_bid_usd = _ZERO
            net_executable_usd = net_before_bid_usd
            executable = False
            reject_reason = bid["reason"]

    # Fixed-grid benchmark ($100, $300, $1,000, $3,000, $10,000) under the same chosen lender
    best_grid_size = _ZERO
    best_grid_net: Decimal | None = None
    grid_cap_usd = chosen["effective_max_usd"] if chosen["feasible"] else _ZERO
    grid_prem = (flash_fee_bp / _BP_SCALE) if chosen["feasible"] else _ZERO
    for g_usd in cfg.fixed_grid_usd:
        if g_usd > grid_cap_usd or not chosen["feasible"]:
            continue
        g_tokens = g_usd / borrow_price_usd
        g_out = _eval_route(legs, g_tokens, apply_fee=True)
        if g_out <= _ZERO:
            continue
        g_pre_gas = (g_out - g_tokens * (_ONE + grid_prem)) * borrow_price_usd
        g_net_before = g_pre_gas - gas_cost_usd
        g_bid = _plan_priority_bid_internal(g_net_before, gas_limit, policy)
        g_net_exec = (g_net_before - g_bid["priority_bid_usd"]) if g_bid["ok"] else g_net_before
        if best_grid_net is None or g_net_exec > best_grid_net:
            best_grid_net = g_net_exec
            best_grid_size = g_usd

    grid_ref = max(_ZERO, best_grid_net) if best_grid_net is not None else _ZERO
    uplift_usd = net_executable_usd - grid_ref if executable else _ZERO
    uplift_pct: Decimal | None = None
    if executable and best_grid_net is not None and best_grid_net > _ZERO:
        uplift_pct = ((net_executable_usd - best_grid_net) / best_grid_net) * _HUNDRED

    r1_lo, r1_hi = chosen["round1_bracket_usd"]
    r2_lo, r2_hi = chosen["round2_bracket_usd"]
    return {
        "sizer_method": "ANALYTICAL_L_SEED_PLUS_2ROUND_GOLDEN_SECTION",
        "size_domain_usd": [cfg.min_size_usd, cfg.max_size_usd],
        "analytical_seed_usd": chosen["analytical_seed_usd"].quantize(_USD_QUANT, rounding=ROUND_FLOOR),
        "round1_bracket_usd": [
            r1_lo.quantize(_USD_QUANT, rounding=ROUND_FLOOR),
            r1_hi.quantize(_USD_QUANT, rounding=ROUND_CEILING),
        ],
        "round2_bracket_usd": [
            r2_lo.quantize(_USD_QUANT, rounding=ROUND_FLOOR),
            r2_hi.quantize(_USD_QUANT, rounding=ROUND_CEILING),
        ],
        "optimal_size_usd": size_usd,
        "flash_lender": lender,
        "flash_fee_bp": flash_fee_bp,
        "morpho_net_before_bid_usd": morpho_net_before_bid,
        "hyperlend_net_before_bid_usd": hl_net_before_bid,
        "gross_usd": gross_usd,
        "fee_drag_usd": fee_drag_usd,
        "flash_cost_usd": flash_cost_usd,
        "gas_limit": gas_limit,
        "gas_cost_usd": gas_cost_usd,
        "net_before_bid_usd": net_before_bid_usd,
        "priority_bid_share": policy.priority_bid_share,
        "priority_bid_gwei": bid["priority_gwei"],
        "priority_bid_usd": priority_bid_usd,
        "priority_bid_limited_by": bid["limited_by"],
        "net_executable_usd": net_executable_usd,
        "executable": executable,
        "reject_reason": reject_reason,
        "fixed_grid_best_size_usd": best_grid_size,
        "fixed_grid_best_net_usd": best_grid_net,
        "uplift_vs_fixed_grid_usd": uplift_usd,
        "uplift_vs_fixed_grid_pct": uplift_pct,
    }


def size_arb_route(
    pools: Sequence[PoolObservation | Mapping],
    token_path: Sequence[str],
    *,
    token_prices_usd: Mapping[str, Numeric],
    now_ms: int,
    woofi_state: WoofiPoolState | Mapping | None = None,
    flash_liquidity_usd: Mapping[str, Mapping[str, Numeric]] | None = None,
    gas_policy: GasPolicy | Mapping | None = None,
    config: ArbTelemetryConfig | Mapping | None = None,
    gas_limit: int | None = None,
) -> dict:
    """Size an explicit 2-hop or 3-hop cycle using the Analytical L-Seeded + 2-Round Golden-Section Sizer.

    Pass ``pools`` (sequence of CL pool observations or ``"WOOFI"`` sentinel strings for WOOFi PMM legs)
    and ``token_path`` (e.g. ``["USDC", "WHYPE", "USDC"]`` with ``len(token_path) == len(pools) + 1``).
    """
    with localcontext(_CTX):
        now_i = _integer(now_ms, "now_ms", minimum=0, maximum=_MAX_EPOCH_MS)
        cfg = _parse_config(config)
        prices = _parse_token_prices(token_prices_usd)
        pol = _parse_gas_policy(gas_policy, now_i, cfg.max_age_ms)
        book = _parse_flash_liquidity(flash_liquidity_usd)
        ws = _parse_woofi_state(woofi_state, now_i, cfg.max_age_ms) if woofi_state is not None else None
        if len(token_path) != len(pools) + 1 or len(pools) < 2:
            raise ValueError("token_path length must equal len(pools) + 1 with at least 2 hops")
        path = [_clean_symbol(t, "token_path") for t in token_path]
        if path[0] != path[-1]:
            raise ValueError("arb route token_path must form a closed cycle (start == end)")
        legs: list[_SwapLeg] = []
        has_woofi = False
        for idx, p_obj in enumerate(pools):
            tin, tout = path[idx], path[idx + 1]
            if isinstance(p_obj, str) and p_obj.upper() in ("WOOFI", "WOOFI_PMM"):
                if ws is None:
                    raise ValueError("woofi_state required for WOOFI leg")
                if ws.paused:
                    raise ValueError("WOOFI_POOL_PAUSED")
                has_woofi = True
                found = None
                for q in ws.quotes:
                    if q.base_token == tin and q.quote_token == tout:
                        found = (q, True)
                        break
                    if q.quote_token == tin and q.base_token == tout:
                        found = (q, False)
                        break
                if found is None:
                    raise ValueError(f"WOOFI does not quote {tin}->{tout}")
                legs.append(_make_woofi_leg(ws, found[0], found[1], prices))
            else:
                parsed_p = _parse_pool_obs(p_obj, prices, now_i, cfg.max_age_ms)
                legs.append(_make_cl_leg(parsed_p, tin, prices))
        eff_gas = (
            _integer(gas_limit, "gas_limit", minimum=21_000, maximum=SMALL_BLOCK_GAS_LIMIT)
            if gas_limit is not None
            else (GAS_WOOFI_DEX if has_woofi else (GAS_3HOP_CYCLE if len(legs) >= 3 else GAS_2HOP_V3))
        )
        return _evaluate_sized_route(
            legs,
            borrow_token=path[0],
            borrow_price_usd=prices[path[0]],
            gas_limit=eff_gas,
            flash_book=book,
            policy=pol,
            cfg=cfg,
        )


# --------------------------------------------------------------------------- Canonical 3-Hop Cycle Deduplication
def canonical_cycle_key(legs: Sequence[tuple[str, str, str]]) -> tuple[tuple[str, str, str], ...]:
    """Canonical cyclic-rotation key for a directed cycle ``[(pool_id, token_in, token_out), ...]``.

    Guarantees ``A>B>C == B>C>A == C>A>B`` while keeping the opposite direction ``A>C>B`` distinct.
    """
    n = len(legs)
    if n < 2:
        raise ValueError("cycle must have at least 2 legs")
    seq = tuple((str(p), str(tin), str(tout)) for p, tin, tout in legs)
    rotations = [seq[k:] + seq[:k] for k in range(n)]
    return min(rotations)


def canonical_cycle_id(legs: Sequence[tuple[str, str, str]]) -> str:
    """Stable human-readable canonical identifier invariant under cyclic rotations."""
    key = canonical_cycle_key(legs)
    return "|".join(f"{p}:{tin}>{tout}" for p, tin, tout in key)


# --------------------------------------------------------------------------- Scanners (2-Pool, WOOFi, 3-Hop)
def _scan_dex_spreads_internal(
    pools: Sequence[_ParsedPool],
    token_prices: Mapping[str, Decimal],
    flash_book: Mapping[str, Mapping[str, Decimal]],
    policy: _ParsedGasPolicy,
    cfg: _ParsedConfig,
) -> list[dict]:
    by_pair: dict[tuple[str, str], list[_ParsedPool]] = {}
    for p in pools:
        by_pair.setdefault((p.token0, p.token1), []).append(p)

    results: list[dict] = []
    for (t0, t1), group in sorted(by_pair.items()):
        if len(group) < 2:
            continue
        ordered = sorted(group, key=lambda x: (x.price_0_in_1, x.label))
        for i in range(len(ordered)):
            for j in range(i + 1, len(ordered)):
                lo, hi = ordered[i], ordered[j]
                gross_spread_bp = (hi.price_0_in_1 / lo.price_0_in_1 - _ONE) * _BP_SCALE
                total_fee_bp = D(lo.fee_ppm + hi.fee_ppm) / _HUNDRED
                net_edge_bp = gross_spread_bp - total_fee_bp
                min_leg_depth_usd = min(lo.active_depth_usd, hi.active_depth_usd)
                rank_score = max(_ZERO, net_edge_bp) * min_leg_depth_usd

                # Choose preferred borrow token (hub priority, then higher Morpho liquidity)
                borrow_tok = t1
                if t0 in cfg.hubs and t1 not in cfg.hubs:
                    borrow_tok = t0
                elif t1 in cfg.hubs and t0 not in cfg.hubs:
                    borrow_tok = t1
                else:
                    m0 = flash_book.get(MORPHO_BLUE_LENDER, {}).get(t0, _ZERO)
                    m1 = flash_book.get(MORPHO_BLUE_LENDER, {}).get(t1, _ZERO)
                    borrow_tok = t0 if m0 > m1 else t1

                # If borrowing t1: buy cheap t0 on lo (t1->t0), sell expensive t0 on hi (t0->t1)
                # If borrowing t0: sell expensive t0 on hi (t0->t1), buy cheap t0 on lo (t1->t0)
                if borrow_tok == t1:
                    legs = (_make_cl_leg(lo, t1, token_prices), _make_cl_leg(hi, t0, token_prices))
                    path_tokens = [t1, t0, t1]
                else:
                    legs = (_make_cl_leg(hi, t0, token_prices), _make_cl_leg(lo, t1, token_prices))
                    path_tokens = [t0, t1, t0]

                sizing = _evaluate_sized_route(
                    legs,
                    borrow_token=borrow_tok,
                    borrow_price_usd=token_prices[borrow_tok],
                    gas_limit=GAS_2HOP_V3,
                    flash_book=flash_book,
                    policy=policy,
                    cfg=cfg,
                )
                if net_edge_bp <= cfg.min_edge_bp and sizing["executable"]:
                    sizing["executable"] = False
                    sizing["reject_reason"] = "BELOW_MIN_EDGE_BP"
                results.append({
                    "opportunity_id": f"dex2:{lo.label}<->{hi.label}",
                    "kind": "DEX_2POOL_SPREAD",
                    "pair": f"{t0}/{t1}",
                    "borrow_token": borrow_tok,
                    "buy_pool": lo.label,
                    "buy_dex": lo.dex,
                    "sell_pool": hi.label,
                    "sell_dex": hi.dex,
                    "token_path": path_tokens,
                    "pools_touched": [lo.label, hi.label],
                    "price_lo": lo.price_0_in_1,
                    "price_hi": hi.price_0_in_1,
                    "gross_spread_bp": gross_spread_bp,
                    "total_fee_bp": total_fee_bp,
                    "net_edge_bp": net_edge_bp,
                    "min_leg_depth_usd": min_leg_depth_usd,
                    "rank_score": rank_score,
                    "sizing": sizing,
                })
    results.sort(key=lambda r: (-r["rank_score"], -r["net_edge_bp"], r["opportunity_id"]))
    return results


def _scan_woofi_dex_spreads_internal(
    pools: Sequence[_ParsedPool],
    woofi: _ParsedWoofiState | None,
    token_prices: Mapping[str, Decimal],
    flash_book: Mapping[str, Mapping[str, Decimal]],
    policy: _ParsedGasPolicy,
    cfg: _ParsedConfig,
) -> tuple[list[dict], dict]:
    if woofi is None:
        return [], {
            "configured": False,
            "paused": False,
            "status": "NOT_CONFIGURED",
            "router_v2": mask_addresses(WOOFI_PMM.router_v2),
            "pool_v2": mask_addresses(WOOFI_PMM.pool_v2),
            "max_inventory_fraction": WOOFI_MAX_INVENTORY_FRACTION,
            "pool_sizes_usd": {},
            "quote_count": 0,
        }

    pool_sizes_usd = {
        tok: sz * token_prices[tok]
        for tok, sz in sorted(woofi.pool_sizes.items())
        if tok in token_prices
    }
    health = {
        "configured": True,
        "paused": woofi.paused,
        "status": "PAUSED_FAIL_CLOSED" if woofi.paused else "ACTIVE",
        "observed_ms": woofi.observed_ms,
        "router_v2": mask_addresses(woofi.router_address),
        "pool_v2": mask_addresses(woofi.pool_address),
        "max_inventory_fraction": WOOFI_MAX_INVENTORY_FRACTION,
        "pool_sizes_usd": pool_sizes_usd,
        "quote_count": len(woofi.quotes),
    }
    if woofi.paused:
        return [], health

    results: list[dict] = []
    for q in woofi.quotes:
        if q.base_token not in token_prices or q.quote_token not in token_prices:
            continue
        base_sz = woofi.pool_sizes.get(q.base_token, _ZERO)
        quote_sz = woofi.pool_sizes.get(q.quote_token, _ZERO)
        for p in pools:
            if {p.token0, p.token1} != {q.base_token, q.quote_token}:
                continue
            # Express DEX pool price in the same direction as WOOFi oracle_price (quote per base)
            if p.token0 == q.base_token:
                dex_q_per_b = p.price_0_in_1
            else:
                dex_q_per_b = _ONE / p.price_0_in_1
            woofi_fee_bp = q.spread_bp + q.fee_bp
            dex_fee_bp = D(p.fee_ppm) / _HUNDRED
            total_fee_bp = woofi_fee_bp + dex_fee_bp

            # Evaluate both directions:
            # Dir A: Buy base on WOOFi (quote -> base), sell base on DEX (base -> quote)
            # Dir B: Buy base on DEX (quote -> base), sell base on WOOFi (base -> quote)
            for direction in ("WOOFI_BUY_BASE_DEX_SELL", "DEX_BUY_BASE_WOOFI_SELL"):
                if direction == "WOOFI_BUY_BASE_DEX_SELL":
                    if base_sz <= _ZERO:
                        continue
                    gross_spread_bp = (dex_q_per_b / q.oracle_price - _ONE) * _BP_SCALE
                    woofi_out_cap_usd = base_sz * WOOFI_MAX_INVENTORY_FRACTION * token_prices[q.base_token]
                    legs = (
                        _make_woofi_leg(woofi, q, selling_base=False, token_prices=token_prices),
                        _make_cl_leg(p, q.base_token, token_prices),
                    )
                    borrow_tok = q.quote_token
                    path_tokens = [q.quote_token, q.base_token, q.quote_token]
                else:
                    if quote_sz <= _ZERO:
                        continue
                    gross_spread_bp = (q.oracle_price / dex_q_per_b - _ONE) * _BP_SCALE
                    woofi_out_cap_usd = quote_sz * WOOFI_MAX_INVENTORY_FRACTION * token_prices[q.quote_token]
                    legs = (
                        _make_cl_leg(p, q.quote_token, token_prices),
                        _make_woofi_leg(woofi, q, selling_base=True, token_prices=token_prices),
                    )
                    borrow_tok = q.quote_token
                    path_tokens = [q.quote_token, q.base_token, q.quote_token]

                if gross_spread_bp <= _ZERO:
                    continue
                net_edge_bp = gross_spread_bp - total_fee_bp
                min_leg_depth_usd = min(p.active_depth_usd, woofi_out_cap_usd)
                rank_score = max(_ZERO, net_edge_bp) * min_leg_depth_usd
                sizing = _evaluate_sized_route(
                    legs,
                    borrow_token=borrow_tok,
                    borrow_price_usd=token_prices[borrow_tok],
                    gas_limit=GAS_WOOFI_DEX,
                    flash_book=flash_book,
                    policy=policy,
                    cfg=cfg,
                )
                if net_edge_bp <= cfg.min_edge_bp and sizing["executable"]:
                    sizing["executable"] = False
                    sizing["reject_reason"] = "BELOW_MIN_EDGE_BP"
                results.append({
                    "opportunity_id": f"woofi:{direction}:{q.base_token}_{q.quote_token}:{p.label}",
                    "kind": "WOOFI_PMM_DEX_SPREAD",
                    "direction": direction,
                    "pair": f"{q.base_token}/{q.quote_token}",
                    "borrow_token": borrow_tok,
                    "dex_pool": p.label,
                    "dex": p.dex,
                    "token_path": path_tokens,
                    "pools_touched": [f"woofi_{q.base_token}_{q.quote_token}", p.label],
                    "woofi_oracle_price": q.oracle_price,
                    "dex_price": dex_q_per_b,
                    "woofi_max_out_usd": woofi_out_cap_usd,
                    "gross_spread_bp": gross_spread_bp,
                    "total_fee_bp": total_fee_bp,
                    "net_edge_bp": net_edge_bp,
                    "min_leg_depth_usd": min_leg_depth_usd,
                    "rank_score": rank_score,
                    "sizing": sizing,
                })
    results.sort(key=lambda r: (-r["rank_score"], -r["net_edge_bp"], r["opportunity_id"]))
    return results, health


def _scan_multihub_3hop_internal(
    pools: Sequence[_ParsedPool],
    token_prices: Mapping[str, Decimal],
    flash_book: Mapping[str, Mapping[str, Decimal]],
    policy: _ParsedGasPolicy,
    cfg: _ParsedConfig,
) -> list[dict]:
    # Build directed adjacency list
    adj: dict[str, list[tuple[_ParsedPool, str, str, Decimal, Decimal]]] = {}
    for p in pools:
        gamma = _ONE - D(p.fee_ppm) / _PPM_SCALE
        r01 = p.price_0_in_1 * gamma
        r10 = (_ONE / p.price_0_in_1) * gamma
        adj.setdefault(p.token0, []).append((p, p.token0, p.token1, p.price_0_in_1, r01))
        adj.setdefault(p.token1, []).append((p, p.token1, p.token0, _ONE / p.price_0_in_1, r10))

    hub_rank = {h: idx for idx, h in enumerate(cfg.hubs)}
    deduped: dict[tuple[tuple[str, str, str], ...], dict] = {}

    for hub in cfg.hubs:
        for e1 in adj.get(hub, ()):
            p1, _, tok_a, mid1, rate1 = e1
            for e2 in adj.get(tok_a, ()):
                p2, _, tok_b, mid2, rate2 = e2
                if tok_b == hub or tok_b == tok_a or p2.label == p1.label:
                    continue
                for e3 in adj.get(tok_b, ()):
                    p3, _, tok_c, mid3, rate3 = e3
                    if tok_c != hub or p3.label in (p1.label, p2.label):
                        continue
                    gross_prod = mid1 * mid2 * mid3
                    net_prod = rate1 * rate2 * rate3
                    net_edge_bp = (net_prod - _ONE) * _BP_SCALE
                    if net_edge_bp <= _ZERO:
                        continue
                    gross_edge_bp = ((gross_prod - _ONE) * _BP_SCALE).quantize(_BP_QUANT, rounding=ROUND_HALF_EVEN)
                    net_edge_bp_q = net_edge_bp.quantize(_BP_QUANT, rounding=ROUND_HALF_EVEN)
                    total_fee_bp = (D(p1.fee_ppm + p2.fee_ppm + p3.fee_ppm) / _HUNDRED).quantize(_BP_QUANT, rounding=ROUND_HALF_EVEN)
                    min_leg_depth_usd = min(p1.active_depth_usd, p2.active_depth_usd, p3.active_depth_usd).quantize(_USD_QUANT, rounding=ROUND_HALF_EVEN)
                    rank_score = net_edge_bp_q * min_leg_depth_usd

                    leg_tuples = (
                        (p1.label, hub, tok_a),
                        (p2.label, tok_a, tok_b),
                        (p3.label, tok_b, hub),
                    )
                    ckey = canonical_cycle_key(leg_tuples)
                    morpho_avail = flash_book.get(MORPHO_BLUE_LENDER, {}).get(hub, _ZERO)
                    hl_avail = flash_book.get(HYPERLEND_LENDER, {}).get(hub, _ZERO)
                    # Prefer hub rotation with best 0-bp Morpho liquidity, then HyperLend, then hub order
                    hub_pref = (morpho_avail, hl_avail, -hub_rank[hub])

                    prev = deduped.get(ckey)
                    if prev is not None and prev["_hub_pref"] >= hub_pref:
                        continue

                    legs = (
                        _make_cl_leg(p1, hub, token_prices),
                        _make_cl_leg(p2, tok_a, token_prices),
                        _make_cl_leg(p3, tok_b, token_prices),
                    )
                    cid = canonical_cycle_id(leg_tuples)
                    deduped[ckey] = {
                        "_hub_pref": hub_pref,
                        "_legs": legs,
                        "canonical_cycle_id": cid,
                        "opportunity_id": f"tri3:{cid}",
                        "kind": "MULTIHUB_3HOP_CYCLE",
                        "hub_token": hub,
                        "borrow_token": hub,
                        "token_path": [hub, tok_a, tok_b, hub],
                        "pools_touched": [p1.label, p2.label, p3.label],
                        "dexes_touched": [p1.dex, p2.dex, p3.dex],
                        "gross_edge_bp": gross_edge_bp,
                        "total_fee_bp": total_fee_bp,
                        "net_edge_bp": net_edge_bp_q,
                        "min_leg_depth_usd": min_leg_depth_usd,
                        "rank_score": rank_score,
                    }

    # Size the deduplicated cycles (strictly ranked by net_edge_bp * min_leg_depth_usd)
    ranked = sorted(
        deduped.values(),
        key=lambda r: (-r["rank_score"], -r["net_edge_bp"], r["canonical_cycle_id"]),
    )
    out: list[dict] = []
    for row in ranked:
        legs = row.pop("_legs")
        row.pop("_hub_pref")
        borrow_tok = row["borrow_token"]
        sizing = _evaluate_sized_route(
            legs,
            borrow_token=borrow_tok,
            borrow_price_usd=token_prices[borrow_tok],
            gas_limit=GAS_3HOP_CYCLE,
            flash_book=flash_book,
            policy=policy,
            cfg=cfg,
        )
        if row["net_edge_bp"] <= cfg.min_edge_bp and sizing["executable"]:
            sizing["executable"] = False
            sizing["reject_reason"] = "BELOW_MIN_EDGE_BP"
        row["sizing"] = sizing
        out.append(row)
    return out


# --------------------------------------------------------------------------- Public Scanner Functions
def scan_dex_spreads(
    pool_observations: Sequence[PoolObservation | Mapping],
    *,
    token_prices_usd: Mapping[str, Numeric],
    now_ms: int,
    flash_liquidity_usd: Mapping[str, Mapping[str, Numeric]] | None = None,
    gas_policy: GasPolicy | Mapping | None = None,
    config: ArbTelemetryConfig | Mapping | None = None,
) -> list[dict]:
    """Scan all comparable 2-pool DEX↔DEX spreads across observed HyperEVM pools."""
    with localcontext(_CTX):
        now_i = _integer(now_ms, "now_ms", minimum=0, maximum=_MAX_EPOCH_MS)
        cfg = _parse_config(config)
        prices = _parse_token_prices(token_prices_usd)
        pol = _parse_gas_policy(gas_policy, now_i, cfg.max_age_ms)
        book = _parse_flash_liquidity(flash_liquidity_usd)
        parsed = [_parse_pool_obs(p, prices, now_i, cfg.max_age_ms) for p in pool_observations]
        return _scan_dex_spreads_internal(parsed, prices, book, pol, cfg)


def scan_woofi_dex_spreads(
    pool_observations: Sequence[PoolObservation | Mapping],
    woofi_state: WoofiPoolState | Mapping,
    *,
    token_prices_usd: Mapping[str, Numeric],
    now_ms: int,
    flash_liquidity_usd: Mapping[str, Mapping[str, Numeric]] | None = None,
    gas_policy: GasPolicy | Mapping | None = None,
    config: ArbTelemetryConfig | Mapping | None = None,
) -> tuple[list[dict], dict]:
    """Scan WOOFi PMM ↔ DEX spreads enforcing ``not woo_paused`` and 50% ``pool_size(token_out)`` cap."""
    with localcontext(_CTX):
        now_i = _integer(now_ms, "now_ms", minimum=0, maximum=_MAX_EPOCH_MS)
        cfg = _parse_config(config)
        prices = _parse_token_prices(token_prices_usd)
        pol = _parse_gas_policy(gas_policy, now_i, cfg.max_age_ms)
        book = _parse_flash_liquidity(flash_liquidity_usd)
        ws = _parse_woofi_state(woofi_state, now_i, cfg.max_age_ms)
        parsed = [_parse_pool_obs(p, prices, now_i, cfg.max_age_ms) for p in pool_observations]
        return _scan_woofi_dex_spreads_internal(parsed, ws, prices, book, pol, cfg)


def scan_multihub_3hop_cycles(
    pool_observations: Sequence[PoolObservation | Mapping],
    *,
    token_prices_usd: Mapping[str, Numeric],
    now_ms: int,
    flash_liquidity_usd: Mapping[str, Mapping[str, Numeric]] | None = None,
    gas_policy: GasPolicy | Mapping | None = None,
    config: ArbTelemetryConfig | Mapping | None = None,
) -> list[dict]:
    """Scan multi-hub (WHYPE, USDC, USDT0) 3-hop cycles, canonically deduplicated across cyclic rotations."""
    with localcontext(_CTX):
        now_i = _integer(now_ms, "now_ms", minimum=0, maximum=_MAX_EPOCH_MS)
        cfg = _parse_config(config)
        prices = _parse_token_prices(token_prices_usd)
        pol = _parse_gas_policy(gas_policy, now_i, cfg.max_age_ms)
        book = _parse_flash_liquidity(flash_liquidity_usd)
        parsed = [_parse_pool_obs(p, prices, now_i, cfg.max_age_ms) for p in pool_observations]
        return _scan_multihub_3hop_internal(parsed, prices, book, pol, cfg)


# --------------------------------------------------------------------------- Canonical JSON & Snapshot Verification
def _format_decimal(value: Decimal, step: Decimal | None = None) -> str:
    if not value.is_finite():
        raise ValueError("non-finite Decimal cannot be serialized")
    v = value.quantize(step, rounding=ROUND_HALF_EVEN) if step is not None else value
    if v == _ZERO:
        return "0"
    text = format(v, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _json_encode_value(obj: Any) -> Any:
    if obj is None or isinstance(obj, (bool, int)):
        return obj
    if isinstance(obj, Decimal):
        return _format_decimal(obj, _PRICE_QUANT)
    if isinstance(obj, str):
        return scrub_text(obj)
    if isinstance(obj, Mapping):
        return {scrub_text(str(k)): _json_encode_value(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_encode_value(v) for v in obj]
    raise TypeError(f"unsupported non-canonical JSON value type: {type(obj).__name__}")


def _canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    cleaned = _json_encode_value(payload)
    return json.dumps(
        cleaned,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("ascii")


def _registry_summary_dict() -> dict[str, Any]:
    return {
        "kit_version": KIT_VERSION,
        "chain_id": CHAIN_ID,
        "total_pools": len(POOLS_V22),
        "v21_pool_count": len(POOLS_V21),
        "v22_added_pool_count": len(POOLS_V22_ADDED),
        "factory_count": len(FACTORIES_V22),
        "token_count": len(TOKENS_V22),
        "hubs": list(MULTI_HUB_TOKENS),
        "v22_added_labels": [p.label for p in POOLS_V22_ADDED],
        "eip1167_proxy_pools": [p.label for p in POOLS_V22 if p.is_eip1167_proxy],
        "slipstream_6tuple_pools": [
            p.label for p in POOLS_V22 if p.state_kind == STATE_KIND_SLIPSTREAM_6TUPLE
        ],
        "woofi_pmm": {
            "name": WOOFI_PMM.name,
            "router_v2": mask_addresses(WOOFI_PMM.router_v2),
            "pool_v2": mask_addresses(WOOFI_PMM.pool_v2),
            "step_kind": WOOFI_PMM.step_kind,
            "max_inventory_fraction": _format_decimal(WOOFI_PMM.max_inventory_fraction),
        },
        "flash_lenders": {
            MORPHO_BLUE_LENDER: {
                "address": mask_addresses(MORPHO_BLUE_ADDRESS),
                "fee_bp": _format_decimal(MORPHO_FLASH_FEE_BP),
            },
            HYPERLEND_LENDER: {
                "address": mask_addresses(HYPERLEND_POOL_ADDRESS),
                "fee_bp": _format_decimal(HYPERLEND_FLASH_FEE_BP),
            },
        },
    }


def analyze_hyperevm_arb_snapshot(
    *,
    pool_observations: Sequence[PoolObservation | Mapping],
    token_prices_usd: Mapping[str, Numeric],
    now_ms: int,
    woofi_state: WoofiPoolState | Mapping | None = None,
    flash_liquidity_usd: Mapping[str, Mapping[str, Numeric]] | None = None,
    gas_policy: GasPolicy | Mapping | None = None,
    config: ArbTelemetryConfig | Mapping | None = None,
) -> dict[str, Any]:
    """Pure deterministic HyperEVM 31-Pool + WOOFi PMM + Multi-Hub 3-Hop Arb Telemetry analyzer.

    Produces a tamper-evident, host-path-scrubbed, address-masked ``apex.hyperevm_arb_telemetry.v1``
    snapshot ready for the Control Center and ``intel_aggregator``.
    """
    with localcontext(_CTX):
        now_i = _integer(now_ms, "now_ms", minimum=0, maximum=_MAX_EPOCH_MS)
        cfg = _parse_config(config)
        prices = _parse_token_prices(token_prices_usd)
        pol = _parse_gas_policy(gas_policy, now_i, cfg.max_age_ms)
        book = _parse_flash_liquidity(flash_liquidity_usd)
        ws = _parse_woofi_state(woofi_state, now_i, cfg.max_age_ms) if woofi_state is not None else None

        if isinstance(pool_observations, (str, bytes, Mapping)) or not isinstance(pool_observations, Iterable):
            raise ValueError("pool_observations must be a sequence")

        parsed_pools: list[_ParsedPool] = []
        rejected_pools: list[dict[str, str]] = []
        seen_labels: set[str] = set()
        seen_addrs: set[str] = set()
        for raw_pool in pool_observations:
            _refuse_forbidden_keys(raw_pool)
            try:
                p = _parse_pool_obs(raw_pool, prices, now_i, cfg.max_age_ms)
                if p.label in seen_labels or p.address in seen_addrs:
                    raise ValueError(f"duplicate pool observation: {p.label}")
                seen_labels.add(p.label)
                seen_addrs.add(p.address)
                parsed_pools.append(p)
            except (ValueError, TypeError, ArithmeticError) as exc:
                if cfg.strict_pools:
                    raise
                lbl = (
                    raw_pool.get("label", "unknown")
                    if isinstance(raw_pool, Mapping)
                    else getattr(raw_pool, "label", "unknown")
                )
                rejected_pools.append({"label": scrub_text(str(lbl)), "reason": scrub_text(str(exc))[:160]})

        dex_spreads = _scan_dex_spreads_internal(parsed_pools, prices, book, pol, cfg)
        woofi_spreads, woofi_health = _scan_woofi_dex_spreads_internal(parsed_pools, ws, prices, book, pol, cfg)
        cycles_3hop = _scan_multihub_3hop_internal(parsed_pools, prices, book, pol, cfg)

        all_opps = dex_spreads + woofi_spreads + cycles_3hop
        all_opps.sort(
            key=lambda r: (
                0 if r["sizing"]["executable"] else 1,
                -r["sizing"]["net_executable_usd"],
                -r["rank_score"],
                r["opportunity_id"],
            )
        )
        executable_opps = [r for r in all_opps if r["sizing"]["executable"]]
        best_opp = executable_opps[0] if executable_opps else (all_opps[0] if all_opps else None)

        severity = "OK"
        if not parsed_pools or pol.base_fee_gwei > pol.max_gas_gwei:
            severity = "CRIT"
        elif (ws is not None and ws.paused) or rejected_pools:
            severity = "WARN"

        payload: dict[str, Any] = {
            "schema": SCHEMA,
            "kit_version": KIT_VERSION,
            "chain_id": CHAIN_ID,
            "venue": VENUE,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "dry_run_only": True,
            "requires_owner_approval": True,
            "three_plane_isolated": THREE_PLANE_ISOLATED,
            "now_ms": now_i,
            "severity": severity,
            "rpc_endpoint": cfg.rpc_endpoint,
            "summary": {
                "registry_pool_count": len(POOLS_V22),
                "v21_pool_count": len(POOLS_V21),
                "v22_added_pool_count": len(POOLS_V22_ADDED),
                "observed_pool_count": len(parsed_pools) + len(rejected_pools),
                "active_pool_count": len(parsed_pools),
                "rejected_pool_count": len(rejected_pools),
                "woofi_status": woofi_health["status"],
                "woofi_paused": woofi_health["paused"],
                "dex_spread_count": len(dex_spreads),
                "woofi_spread_count": len(woofi_spreads),
                "cycle_3hop_count": len(cycles_3hop),
                "executable_count": len(executable_opps),
                "hubs": list(cfg.hubs),
                "best_opportunity_id": best_opp["opportunity_id"] if best_opp else None,
                "best_opportunity_kind": best_opp["kind"] if best_opp else None,
                "best_optimal_size_usd": best_opp["sizing"]["optimal_size_usd"] if best_opp else _ZERO,
                "best_net_executable_usd": best_opp["sizing"]["net_executable_usd"] if best_opp else _ZERO,
                "best_uplift_vs_fixed_grid_usd": (
                    best_opp["sizing"]["uplift_vs_fixed_grid_usd"] if best_opp else _ZERO
                ),
            },
            "registry_summary": _registry_summary_dict(),
            "woofi_health": woofi_health,
            "gas_policy": {
                "observed_ms": pol.observed_ms,
                "base_fee_gwei": pol.base_fee_gwei,
                "max_gas_gwei": pol.max_gas_gwei,
                "hype_usd": pol.hype_usd,
                "priority_bid_share": pol.priority_bid_share,
                "priority_floor_gwei": pol.priority_floor_gwei,
                "max_priority_spend_usd": pol.max_priority_spend_usd,
                "daily_priority_budget_left_usd": pol.daily_priority_budget_left_usd,
                "daily_gas_budget_left_hype": pol.daily_gas_budget_left_hype,
                "min_profit_usd": pol.min_profit_usd,
                "max_tx_gas": pol.max_tx_gas,
                "block_gas_limit": pol.block_gas_limit,
                "safe_block_gas": pol.safe_block_gas,
            },
            "dex_spreads": dex_spreads[: cfg.max_opportunities],
            "woofi_spreads": woofi_spreads[: cfg.max_opportunities],
            "cycles_3hop": cycles_3hop[: cfg.max_opportunities],
            "top_opportunities": all_opps[: cfg.max_opportunities],
            "rejected_pools": rejected_pools,
        }
        canonical = _canonical_json_bytes(payload)
        digest = hashlib.sha256(canonical).hexdigest()
        final_doc = json.loads(canonical.decode("ascii"))
        final_doc["snapshot_sha256"] = digest
        return final_doc


_REQUIRED_SNAPSHOT_KEYS: frozenset[str] = frozenset({
    "schema",
    "kit_version",
    "chain_id",
    "venue",
    "paper_shadow_only",
    "live_order_capable",
    "dry_run_only",
    "requires_owner_approval",
    "three_plane_isolated",
    "now_ms",
    "severity",
    "rpc_endpoint",
    "summary",
    "registry_summary",
    "woofi_health",
    "gas_policy",
    "dex_spreads",
    "woofi_spreads",
    "cycles_3hop",
    "top_opportunities",
    "rejected_pools",
    "snapshot_sha256",
})


def _check_clean_snapshot_tree(value: Any, depth: int = 0) -> None:
    if depth > 32:
        raise ValueError("snapshot exceeds max depth")
    if type(value) is dict:
        for k, v in value.items():
            if type(k) is not str or _ADDRESS_RE.search(k) or _HOST_PATH_RE.search(k):
                raise ValueError("unscrubbed snapshot key")
            _check_clean_snapshot_tree(v, depth + 1)
    elif type(value) is list:
        for item in value:
            _check_clean_snapshot_tree(item, depth + 1)
    elif type(value) is str:
        if _ADDRESS_RE.search(value) or _HEX64_RE.search(value) or _HOST_PATH_RE.search(value):
            raise ValueError("unscrubbed address/path/secret in snapshot")
    elif value is not None and type(value) not in (bool, int):
        raise ValueError("non-canonical JSON primitive (float disallowed)")


def verify_hyperevm_arb_snapshot(snapshot: Mapping[str, Any]) -> bool:
    """Verify schema, offline flags, zero unmasked addresses/host paths, and SHA-256 integrity."""
    try:
        if type(snapshot) is not dict or set(snapshot) != _REQUIRED_SNAPSHOT_KEYS:
            return False
        body = dict(snapshot)
        claimed = body.pop("snapshot_sha256")
        if not isinstance(claimed, str) or not _SHA256_RE.fullmatch(claimed):
            return False
        if (
            body["schema"] != SCHEMA
            or body["kit_version"] != KIT_VERSION
            or body["chain_id"] != CHAIN_ID
            or body["paper_shadow_only"] is not True
            or body["live_order_capable"] is not False
            or body["dry_run_only"] is not True
            or body["requires_owner_approval"] is not True
            or body["three_plane_isolated"] is not True
            or body["severity"] not in ("OK", "WARN", "CRIT")
        ):
            return False
        _check_clean_snapshot_tree(body)
        recomputed = hashlib.sha256(_canonical_json_bytes(body)).hexdigest()
        return hmac.compare_digest(claimed, recomputed)
    except (ValueError, TypeError, KeyError, RecursionError):
        return False


# --------------------------------------------------------------------------- Causality Proof
def hyperevm_arb_digest_series(
    frames: Sequence[Mapping[str, Any]],
    *,
    config: ArbTelemetryConfig | Mapping | None = None,
) -> list[int]:
    """Emit one deterministic causal integer SHA-256 per frame using strictly frame ``i`` (no future peek).

    Corrupt, malformed, stale, or future-perturbed frames emit ``-1`` without altering prior prefixes.
    """
    digests: list[int] = []
    for frame in frames:
        try:
            if not isinstance(frame, Mapping):
                raise ValueError("frame must be a mapping")
            _refuse_forbidden_keys(frame)
            snap = analyze_hyperevm_arb_snapshot(
                pool_observations=frame["pool_observations"],
                token_prices_usd=frame["token_prices_usd"],
                now_ms=frame["now_ms"],
                woofi_state=frame.get("woofi_state"),
                flash_liquidity_usd=frame.get("flash_liquidity_usd"),
                gas_policy=frame.get("gas_policy"),
                config=frame.get("config", config),
            )
            digests.append(int(snap["snapshot_sha256"], 16))
        except (ValueError, TypeError, KeyError, ArithmeticError):
            digests.append(-1)
    return digests


def prove_causality(
    frames: Sequence[Mapping[str, Any]],
    *,
    cuts: Sequence[int] | None = None,
    seed: int = 0,
    config: ArbTelemetryConfig | Mapping | None = None,
) -> dict[str, Any]:
    """Prove the ``prefix_sha256`` lookahead-shuffling causality invariant via ``apex.replay_harness``."""
    return _harness_prove_causality(
        lambda rows: hyperevm_arb_digest_series(rows, config=config),
        frames,
        cuts=cuts,
        seed=seed,
    )


# --------------------------------------------------------------------------- Offline Sample & Atomic CLI
def _liquidity_for_depth_usd(
    depth_usd: Decimal,
    sqrt_price_x96: int,
    decimals0: int,
    decimals1: int,
    token0_price_usd: Decimal,
) -> int:
    """Compute exact uint128 ``L`` producing target single-side virtual reserve ``depth_usd``."""
    with localcontext(_CTX):
        s = D(sqrt_price_x96) / _Q96
        x_human = depth_usd / token0_price_usd
        liq = int((x_human * s * (_TEN ** decimals0)).to_integral_value(rounding=ROUND_HALF_EVEN))
        return max(1, liq)


def build_offline_sample_inputs(now_ms: int = 1_798_675_200_000) -> dict[str, Any]:
    """Deterministic offline sample populating all 31 verified Kit v2.2 pools + WOOFi PMM."""
    seen = now_ms - 400
    prices: dict[str, Decimal] = {
        "WHYPE": D("61.80"),
        "USDC": D("1.00"),
        "USDT0": D("0.9988"),
        "UBTC": D("60800.00"),
        "UETH": D("1700.00"),
        "kHYPE": D("63.57"),
        "KNTQ": D("0.85"),
    }
    # Pair-level dislocations embedded in the sample:
    # - hybra4_WHYPE_USDC lags +28 bp vs prjx_WHYPE_USDC_500 (whales / 2-pool DEX spread)
    # - nest_KNTQ_USDC & prjx_KNTQ_WHYPE_10000 form a profitable 3-hop USDC->KNTQ->WHYPE->USDC triangle
    # - WOOFi PMM quotes WHYPE/USDC at $61.60 (-32 bp vs DEX $61.80) for uncontested WOOFi<->DEX arb
    # - upheaval_WHYPE_USDT0_500 lags +18 bp on WHYPE/USDT0 enabling USDC->WHYPE->USDT0->USDC 3-hop
    price_mults: dict[str, Decimal] = {
        "prjx_WHYPE_USDC_500": D("1.0000"),
        "hybra4_WHYPE_USDC": D("1.0028"),
        "kitten_WHYPE_USDC_base": D("1.0014"),
        "upheaval_WHYPE_USDT0_500": D("1.0018"),
        "hybra4_WHYPE_USDT0": D("1.0012"),
        "nest_KNTQ_USDC": D("0.9780"),        # cheap KNTQ on Nest USDC
        "prjx_KNTQ_WHYPE_10000": D("1.0040"), # rich KNTQ vs WHYPE on ProjectX
        "ramses_USDC_USDT0": D("1.0000"),
    }
    depth_overrides_usd: dict[str, Decimal] = {
        "prjx_WHYPE_USDC_500": D("6900000"),
        "prjx_WHYPE_USDC": D("2400000"),
        "nest_WHYPE_USDC": D("3650000"),
        "kitten_WHYPE_USDC": D("510000"),
        "kitten_WHYPE_USDC_base": D("380000"),
        "hybra4_WHYPE_USDC": D("180000"),
        "hyperswap_WHYPE_USDC_3000": D("385000"),
        "prjx_WHYPE_USDT0_500": D("224000"),
        "hyperswap_WHYPE_USDT0_500": D("180000"),
        "upheaval_WHYPE_USDT0_500": D("140000"),
        "hybra4_WHYPE_USDT0": D("95000"),
        "ramses_USDC_USDT0": D("350000"),
        "nest_USDC_USDT0": D("320000"),
        "prjx_USDC_USDT0": D("114000"),
        "nest_kHYPE_WHYPE": D("2100000"),
        "prjx_kHYPE_WHYPE": D("416000"),
        "ramses_kHYPE_WHYPE": D("182000"),
        "nest_KNTQ_USDC": D("65000"),
        "prjx_KNTQ_WHYPE_10000": D("55000"),
    }

    observations: list[PoolObservation] = []
    with localcontext(_CTX):
        for spec in POOLS_V22:
            t0_spec = TOKENS_V22[spec.token0]
            t1_spec = TOKENS_V22[spec.token1]
            base_px = prices[spec.token0] / prices[spec.token1]
            px = base_px * price_mults.get(spec.label, _ONE)
            sp = price_to_sqrt_price_x96(px, t0_spec.decimals, t1_spec.decimals)
            depth = depth_overrides_usd.get(spec.label, D("250000"))
            liq = _liquidity_for_depth_usd(depth, sp, t0_spec.decimals, t1_spec.decimals, prices[spec.token0])
            observations.append(
                PoolObservation(
                    label=spec.label,
                    dex=spec.dex,
                    address=spec.address,
                    token0=spec.token0,
                    token1=spec.token1,
                    decimals0=t0_spec.decimals,
                    decimals1=t1_spec.decimals,
                    sqrt_price_x96=sp,
                    liquidity=liq,
                    fee_ppm=spec.default_fee_ppm,
                    observed_ms=seen,
                    tick=0,
                    unlocked=True,
                    state_kind=spec.state_kind,
                    callback=spec.callback,
                )
            )

    woofi = WoofiPoolState(
        paused=False,
        observed_ms=seen,
        pool_sizes={
            "WHYPE": D("12000"),
            "USDC": D("850000"),
            "USDT0": D("420000"),
            "UBTC": D("8.5"),
            "UETH": D("120"),
        },
        quotes=(
            WoofiQuote("WHYPE", "USDC", oracle_price=D("61.60"), spread_bp=D("2.0"), coeff_k=D("2e-8"), fee_bp=D("0")),
            WoofiQuote("WHYPE", "USDT0", oracle_price=D("61.87"), spread_bp=D("2.0"), coeff_k=D("3e-8"), fee_bp=D("0")),
            WoofiQuote("UBTC", "USDC", oracle_price=D("60800"), spread_bp=D("2.5"), coeff_k=D("1e-8"), fee_bp=D("0")),
        ),
    )
    policy = GasPolicy(
        observed_ms=seen,
        base_fee_gwei=D("0.15"),
        hype_usd=prices["WHYPE"],
        priority_bid_share=DEFAULT_PRIORITY_BID_SHARE,
        daily_gas_budget_left_hype=D("0.50"),
        daily_priority_budget_left_usd=D("250"),
    )
    return {
        "pool_observations": observations,
        "token_prices_usd": prices,
        "now_ms": now_ms,
        "woofi_state": woofi,
        "flash_liquidity_usd": DEFAULT_FLASH_LIQUIDITY_USD,
        "gas_policy": policy,
        "config": ArbTelemetryConfig(rpc_endpoint=PUBLIC_HYPEREVM_RPC_URLS[0]),
    }


def _assert_safe_output_path(path: Path) -> None:
    norm = str(path).replace("\\", "/").lower()
    if "state/mainnet" in norm:
        raise ValueError("FAIL_CLOSED_MAINNET_GUARD: refusing write into state/mainnet")
    if path.exists() and path.is_symlink():
        raise ValueError("FAIL_CLOSED_SYMLINK_GUARD: refusing write to symlink")


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    _assert_safe_output_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m apex.hyperevm_arb_telemetry",
        description="Generate an offline exact-Decimal HyperEVM 31-Pool + WOOFi PMM + 3-Hop Arb Telemetry snapshot.",
    )
    parser.add_argument("--offline-sample", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--now-ms", type=int, default=1_798_675_200_000)
    args = parser.parse_args(argv)

    sample = build_offline_sample_inputs(now_ms=args.now_ms)
    snapshot = analyze_hyperevm_arb_snapshot(**sample)
    if not verify_hyperevm_arb_snapshot(snapshot):
        raise SystemExit("snapshot self-verification failed")

    raw = (
        json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
        + "\n"
    ).encode("ascii")
    _atomic_write_bytes(args.out, raw)
    print(
        json.dumps(
            {
                "out": scrub_host_paths(str(args.out)),
                "schema": snapshot["schema"],
                "kit_version": snapshot["kit_version"],
                "active_pools": snapshot["summary"]["active_pool_count"],
                "executable_count": snapshot["summary"]["executable_count"],
                "best_opportunity_id": snapshot["summary"]["best_opportunity_id"],
                "best_net_executable_usd": snapshot["summary"]["best_net_executable_usd"],
                "snapshot_sha256": snapshot["snapshot_sha256"],
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
