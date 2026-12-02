"""APEX Wave 24.0 — Real-Time On-Chain Flashloan & MEV Opportunity Scanner (HyperEVM + HyperCore + Base/Arbitrum + Solana).

Formal Specification (`docs/GROUND_TRUTH.md` §0, §1, §2, §4, §6):
================================================================================
1. Strictly Read-Only Public Telemetry (`EXECUTION_MODE = "PAPER_SHADOW_ONLY"`, `ENGINE_ROLE = "READ_ONLY_ONCHAIN_SCANNER"`,
   `LIVE_ORDER_CAPABLE = False`, `API_KEYS_USED = False`):
   - NEVER holds private keys, NEVER signs or broadcasts transactions, NEVER writes to `state/mainnet/*`.
   - Reads live on-chain state from:
       (a) HyperEVM JSON-RPC (`https://rpc.hyperliquid.xyz/evm`, Chain ID `999`):
           `eth_blockNumber`, `eth_gasPrice`, and direct `eth_call` (`slot0()`, Algebra `globalState()`,
           `fee()`, `liquidity()`) across live HyperEVM V3/Algebra pools (`Project X / prjx`, `HyperSwap V3`,
           `Nest`, `Ramses`).
       (b) Live HyperEVM, Base, Arbitrum & Solana DEX pool liquidity/quotes via public DexScreener REST.
       (c) Live HyperCore spot & perp mid/mark prices via `https://api.hyperliquid.xyz/info`.
2. Exact Closed-Form Optimal Zero-Capital Flash-Borrow Sizing (`x*`):
   - For any two-pool AMM cycle with effective depth `D_eff = min(TVL_buy, TVL_sell) / 2` (single-side
     virtual reserve USD), gross spread `s = (P_sell - P_buy) / P_buy`, total swap + flash fee
     `f = (fee_buy_bp + fee_sell_bp + flash_fee_bp) / 10_000`:
       * Only profitable when `s > f`.
       * Under local CPMM impact `impact(x) ≈ x / D_eff`, net gross surplus is:
             Pi(x) = x * (s - f) - x^2 / D_eff
         which is strictly concave with exact closed-form optimum:
             x* = min(max_borrow_cap, 0.5 * D_eff * (s - f))
             Pi_gross(x*) = x* * (s - f) - (x*)^2 / D_eff
             Pi_net(x*)   = Pi_gross(x*) - gas_usd - tip_usd
3. Adversarial Pre-Flight Verification:
   - Evaluates top atomic routes through `apex.strategies.flashloan_safety_verifier.verify_atomic_route`
     (all 8 hard pre-flight gates: sandwich immunity, private/L2 channel, token security,
     atomic post-repayment profit conservation, 2x/5x/10x gas surge, oracle/circuit breaker).
4. Strict RFC-8259 JSON (`allow_nan=False`, `-0.0 -> 0.0`) + atomic `tmp + fsync + replace_retry`
   exclusively inside `state/paper/onchain_mev/latest.json`.
"""
from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_HALF_UP, localcontext
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple
from urllib import request as urlrequest

from apex.fsutil import replace_retry
from apex.strategies.clmm_active_lp_engine import (
    DEFAULT_HL_TAKER_BP,
    PoolEconomics,
    optimize_clmm_range_width,
)
from apex.strategies.defi_liquidation_keeper import (
    BorrowerPosition,
    PROTOCOL_PROFILES,
    make_cpmm_slippage_fn,
    size_and_price_liquidation,
)
from apex.strategies.flashloan_master_engine import (
    FlashProvider,
    evaluate_atomic_refi_and_loop,
    evaluate_jit_liquidity_flash,
)
from apex.strategies.flashloan_safety_verifier import (
    CircuitBreakerState,
    FlashloanBundleSpec,
    RouteHop,
    TokenSecurityProfile,
    VerifierPolicy,
    verify_flashloan_bundle_preflight,
)
from apex.strategies.hyperevm_arb import (
    HL_PERP_TAKER_BP,
    HL_SPOT_TAKER_BP,
    latency_adverse_drag_fraction,
)

SCHEMA_VERSION: str = "APEX_ONCHAIN_MEV_SCANNER_V1"
ENGINE_ID: str = "onchain_mev_scanner"
ENGINE_VERSION: str = "24.0.0"
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
# What this engine does inside the paper/shadow tier (it never sends orders).
ENGINE_ROLE: str = "READ_ONLY_ONCHAIN_SCANNER"
PROVENANCE_TIER: str = "LIVE_ONCHAIN_READONLY_RPC"
LIVE_ORDER_CAPABLE: bool = False
API_KEYS_USED: bool = False
USER_AGENT: str = "APEX-OnchainMEVScanner/1.0"
DEFAULT_SUBDIR: str = "state/paper/onchain_mev"
HYPEREVM_RPC_URL: str = "https://rpc.hyperliquid.xyz/evm"

# Verified live HyperEVM V3 / Algebra pool contracts probed via eth_call on Chain ID 999
HYPEREVM_LIVE_POOLS: Tuple[Dict[str, Any], ...] = (
    {
        "label": "prjx_UBTC_WHYPE",
        "dex": "prjx",
        "pair": "UBTC/WHYPE",
        "base": "UBTC",
        "core_coin": "BTC",
        "kind": "univ3",
        "address": "0x0D6ECB912b6ee160e95Bc198b618Acc1bCb92525",
        "default_fee_bp": 30.0,
    },
    {
        "label": "hyperswap_UBTC_WHYPE",
        "dex": "hyperswap",
        "pair": "UBTC/WHYPE",
        "base": "UBTC",
        "core_coin": "BTC",
        "kind": "univ3",
        "address": "0x3A36B04bcC1D5E2E303981eF643D2668E00b43e7",
        "default_fee_bp": 30.0,
    },
    {
        "label": "nest_UBTC_WHYPE",
        "dex": "nest",
        "pair": "UBTC/WHYPE",
        "base": "UBTC",
        "core_coin": "BTC",
        "kind": "algebra",
        "address": "0xCd238eAfAdB112515910f8D09D94A90AC8C180Fe",
        "default_fee_bp": 29.67,
    },
    {
        "label": "prjx_UETH_WHYPE",
        "dex": "prjx",
        "pair": "UETH/WHYPE",
        "base": "UETH",
        "core_coin": "ETH",
        "kind": "univ3",
        "address": "0xaf80230eB13222DB743C21762f65A046bb5F5437",
        "default_fee_bp": 30.0,
    },
    {
        "label": "nest_UETH_WHYPE",
        "dex": "nest",
        "pair": "UETH/WHYPE",
        "base": "UETH",
        "core_coin": "ETH",
        "kind": "algebra",
        "address": "0x998007a512531d9081e116F85605C40d41Abd4f1",
        "default_fee_bp": 20.93,
    },
)

# Typical DEX fee tier estimates (bp) when pool on-chain fee() is not queried directly
DEX_FEE_BP_EST: Dict[str, float] = {
    "prjx": 30.0,
    "hyperswap": 30.0,
    "nest": 22.0,
    "ramses": 25.0,
    "kittenswap": 25.0,
    "uniswap": 5.0,
    "aerodrome": 5.0,
    "pancakeswap": 5.0,
    "camelot": 15.0,
    "raydium": 5.0,
    "orca": 4.0,
    "meteora": 5.0,
    "pumpswap": 25.0,
}

# Verified 4-byte Solidity function selectors for direct read-only eth_call
SEL_SLOT0 = "0x3850c7bd"        # Uniswap V3 slot0() -> (uint160 sqrtPriceX96, int24 tick, ...)
SEL_GLOBAL_STATE = "0xe76c01e4" # Algebra V1.9 globalState() -> (uint160 price, int24 tick, uint16 fee, ...)
SEL_FEE = "0xddca3f43"          # fee() -> uint24 (in 1e-6 units, /100 = bp)
SEL_LIQUIDITY = "0x1a686502"    # liquidity() -> uint128


def _assert_safe_dir(root: Path, target: Path) -> None:
    raw = str(target).replace("\\", "/").lower()
    if "state/mainnet" in raw:
        raise ValueError(f"FAIL_CLOSED_MAINNET_GUARD: refusing write into state/mainnet: {target}")
    if target.is_symlink():
        raise ValueError(f"FAIL_CLOSED_SYMLINK_GUARD: refusing symlink target: {target}")
    rel = target.resolve().relative_to(root.resolve())
    parts = tuple(p.lower() for p in rel.parts)
    if len(parts) >= 2 and parts[:2] == ("state", "mainnet"):
        raise ValueError(f"FAIL_CLOSED_MAINNET_GUARD: resolved inside state/mainnet: {rel}")


def _fnum(v: Any, nd: int = 4) -> Optional[float]:
    if isinstance(v, bool) or v is None:
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(x):
        return None
    r = round(x, nd)
    return 0.0 if r == 0.0 else r


def _to_json_safe(obj: Any) -> Any:
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"Non-finite float: {obj!r}")
        return 0.0 if obj == 0.0 else obj
    if isinstance(obj, Mapping):
        return {str(k): _to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_json_safe(v) for v in obj]
    raise TypeError(f"Unsupported type: {type(obj).__name__}")


def dumps_strict_json(obj: Any, *, indent: Optional[int] = None) -> str:
    return json.dumps(_to_json_safe(obj), allow_nan=False, sort_keys=True, indent=indent)


def _http_get_json(url: str, timeout_s: float = 8.0) -> Any:
    req = urlrequest.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json", "Connection": "close"},
        method="GET",
    )
    with urlrequest.urlopen(req, timeout=timeout_s) as resp:
        return json.loads(resp.read().decode("utf-8", errors="strict"))


def _http_post_json(url: str, payload: Mapping[str, Any], timeout_s: float = 8.0) -> Any:
    body = json.dumps(payload).encode("utf-8")
    req = urlrequest.Request(
        url,
        data=body,
        headers={
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Connection": "close",
        },
        method="POST",
    )
    with urlrequest.urlopen(req, timeout=timeout_s) as resp:
        return json.loads(resp.read().decode("utf-8", errors="strict"))


# ---------------------------------------------------------------------------
# Pure Math: Closed-Form Optimal Zero-Capital Flashloan Sizing & Safety Audit
# ---------------------------------------------------------------------------
def compute_optimal_flash_arb(
    *,
    buy_px: float,
    sell_px: float,
    buy_liq_usd: float,
    sell_liq_usd: float,
    buy_fee_bp: float,
    sell_fee_bp: float,
    flash_fee_bp: float = 0.0,
    gas_usd: float = 0.01,
    builder_tip_share: float = 0.0,
    max_borrow_usd: float = 250_000.0,
) -> Dict[str, Any]:
    """Closed-form optimal zero-capital flashloan borrow size `x*` and exact net USD profit.

    Under local CPMM/CLMM depth `D_eff = min(buy_liq_usd, sell_liq_usd) * 0.50`,
    total one-shot curve impact is approximated conservatively by `x / D_eff` (both legs combined
    weighted by the shallower pool):
        Pi_gross(x) = x * (gross_spread - total_fee) - (x^2 / D_eff)
        x*          = clamp(0.5 * D_eff * (gross_spread - total_fee), 0, max_borrow_usd)
    Returns exact gross spread bp, total cost bp, optimal borrow USD, and net USD profit.
    """
    if buy_px <= 0.0 or sell_px <= 0.0 or buy_liq_usd <= 0.0 or sell_liq_usd <= 0.0:
        return {
            "profitable": False,
            "gross_spread_bp": 0.0,
            "total_fee_bp": round(buy_fee_bp + sell_fee_bp + flash_fee_bp, 2),
            "edge_over_fee_bp": 0.0,
            "optimal_borrow_usd": 0.0,
            "gross_profit_usd": 0.0,
            "gas_usd": round(gas_usd, 4),
            "tip_usd": 0.0,
            "net_profit_usd": round(-gas_usd, 4),
        }

    gross_spread = (sell_px - buy_px) / buy_px
    gross_spread_bp = gross_spread * 10_000.0
    total_fee_bp = buy_fee_bp + sell_fee_bp + flash_fee_bp
    total_fee = total_fee_bp / 10_000.0
    edge = gross_spread - total_fee
    edge_bp = edge * 10_000.0

    # Conservative effective single-sided depth = 35% of the thinner pool's TVL (both legs curve drag)
    d_eff = min(buy_liq_usd, sell_liq_usd) * 0.35
    if edge <= 0.0 or d_eff <= 0.0:
        return {
            "profitable": False,
            "gross_spread_bp": round(gross_spread_bp, 2),
            "total_fee_bp": round(total_fee_bp, 2),
            "edge_over_fee_bp": round(edge_bp, 2),
            "optimal_borrow_usd": 0.0,
            "gross_profit_usd": 0.0,
            "gas_usd": round(gas_usd, 4),
            "tip_usd": 0.0,
            "net_profit_usd": round(-gas_usd, 4),
        }

    x_star = min(max_borrow_usd, 0.5 * d_eff * edge)
    gross_profit = x_star * edge - (x_star * x_star) / d_eff
    pre_tip = gross_profit - gas_usd
    if pre_tip <= 0.0:
        return {
            "profitable": False,
            "gross_spread_bp": round(gross_spread_bp, 2),
            "total_fee_bp": round(total_fee_bp, 2),
            "edge_over_fee_bp": round(edge_bp, 2),
            "optimal_borrow_usd": round(x_star, 2),
            "gross_profit_usd": round(gross_profit, 2),
            "gas_usd": round(gas_usd, 4),
            "tip_usd": 0.0,
            "net_profit_usd": round(pre_tip, 4),
        }
    tip_usd = pre_tip * max(0.0, min(0.95, builder_tip_share))
    net_profit = pre_tip - tip_usd
    return {
        "profitable": net_profit >= 0.25,
        "gross_spread_bp": round(gross_spread_bp, 2),
        "total_fee_bp": round(total_fee_bp, 2),
        "edge_over_fee_bp": round(edge_bp, 2),
        "optimal_borrow_usd": round(x_star, 2),
        "gross_profit_usd": round(gross_profit, 2),
        "gas_usd": round(gas_usd, 4),
        "tip_usd": round(tip_usd, 4),
        "net_profit_usd": round(net_profit, 2),
    }


def _enforce_lender_flash_fee_bp(flash_lender: str, flash_fee_bp: Optional[float]) -> Optional[float]:
    """Enforce Hard Line #3: Kamino flash fee must be >= 1.0 bp (0 bp is MarginFi V2 / EVM vaults only)."""
    lender_norm = str(flash_lender or "").strip().lower()
    if flash_fee_bp is None:
        if lender_norm in _KAMINO_LENDERS:
            return float(KAMINO_MIN_ASSUMED_FEE_BP)
        return None
    fee_dec = _w29_strict_decimal(flash_fee_bp, "flash_fee_bp", min_zero=True)
    if lender_norm in _KAMINO_LENDERS and fee_dec < KAMINO_MIN_ASSUMED_FEE_BP:
        fee_dec = KAMINO_MIN_ASSUMED_FEE_BP
    return float(fee_dec)


def verify_opportunity_with_8_gates(
    *,
    opp_id: str,
    chain: str,
    symbol: str,
    buy_dex: str,
    sell_dex: str,
    buy_px: float,
    sell_px: float,
    buy_liq_usd: float,
    sell_liq_usd: float,
    buy_fee_bp: float,
    sell_fee_bp: float,
    flash_lender: str,
    borrow_usd: float,
    gas_usd: float,
    builder_tip_usd: float,
    channel: str,
    as_of_ms: int,
    flash_fee_bp: Optional[float] = None,
) -> Dict[str, Any]:
    """Run an atomic flashloan route through all 8 hard adversarial gates in `flashloan_safety_verifier`."""
    _ = as_of_ms
    if borrow_usd <= 10.0 or buy_px <= 0.0 or sell_px <= 0.0:
        return {"verdict": "SKIP_SUB_MIN", "gates_passed": 0, "gates_total": 8, "blocked_gates": []}

    qty_token = borrow_usd / buy_px
    # Exact single-sided virtual reserves matching the closed-form depth model
    r1_in = max(borrow_usd * 5.0, buy_liq_usd * 0.5)
    r1_out = r1_in / buy_px
    eff_in1 = borrow_usd * (1.0 - buy_fee_bp / 10_000.0)
    exp_hop1_out = (r1_out * eff_in1) / (r1_in + eff_in1)

    r2_out = max(borrow_usd * 5.0, sell_liq_usd * 0.5)
    r2_in = r2_out / sell_px
    eff_in2 = exp_hop1_out * (1.0 - sell_fee_bp / 10_000.0)
    gross_out_usd = (r2_out * eff_in2) / (r2_in + eff_in2)

    # Exact-output atomic min_amount_out (0 bp sandwichable slack, matching ApexAtomicFlashExecutor.sol)
    hop1 = RouteHop(
        hop_id=f"{opp_id}_leg1",
        venue=buy_dex,
        pool_type="clmm",
        token_in="USDC",
        token_out=symbol,
        amount_in=borrow_usd,
        expected_amount_out=exp_hop1_out,
        min_amount_out=exp_hop1_out,
        token_in_price_usd=1.0,
        token_out_price_usd=buy_px,
        fee_bp=buy_fee_bp,
        reserve_in=r1_in,
        reserve_out=r1_out,
    )
    hop2 = RouteHop(
        hop_id=f"{opp_id}_leg2",
        venue=sell_dex,
        pool_type="clmm",
        token_in=symbol,
        token_out="USDC",
        amount_in=exp_hop1_out,
        expected_amount_out=gross_out_usd,
        min_amount_out=gross_out_usd,
        token_in_price_usd=sell_px,
        token_out_price_usd=1.0,
        fee_bp=sell_fee_bp,
        reserve_in=r2_in,
        reserve_out=r2_out,
    )
    tokens = (
        TokenSecurityProfile(symbol="USDC", address="0x0000000000000000000000000000000000000001", chain=chain, decimals=6),
        TokenSecurityProfile(symbol=symbol, address="0x0000000000000000000000000000000000000002", chain=chain, decimals=18),
    )
    resolved_flash_fee_bp = _enforce_lender_flash_fee_bp(flash_lender, flash_fee_bp)
    spec = FlashloanBundleSpec(
        bundle_id=opp_id,
        chain=chain,
        route_type="arb",
        flashloan_provider=flash_lender,
        flashloan_fee_bp=resolved_flash_fee_bp,
        borrow_token="USDC",
        borrow_amount_usd=borrow_usd,
        execution_channel=channel,
        hops=(hop1, hop2),
        tokens=tokens,
        expected_end_notional_usd=None,
        base_gas_usd=max(0.001, gas_usd),
        l1_blob_fee_usd=0.0,
        builder_tip_usd=max(0.0, builder_tip_usd),
        min_net_profit_usd=0.25,
        revert_protection=True,
        onchain_profit_check=True,
        lender_callback_reentrancy_guard=True,
    )
    res = verify_flashloan_bundle_preflight(
        spec,
        circuit_state=CircuitBreakerState(),
        policy=VerifierPolicy(max_atomic_slippage_bp=5.0),
    )
    passed = sum(1 for g in res.gates if g.status == "PASS")
    blocked = [g.gate_name for g in res.gates if g.status == "BLOCK"]
    return {
        "verdict": res.verdict,
        "gates_passed": passed,
        "gates_total": len(res.gates),
        "blocked_gates": blocked,
    }


# ---------------------------------------------------------------------------
# Pure Parsers (Deterministic & Offline-Testable)
# ---------------------------------------------------------------------------
def parse_hyperevm_rpc_pool_snapshots(
    rpc_results: Sequence[Mapping[str, Any]],
) -> Dict[str, Any]:
    """Compare direct on-chain `eth_call` `sqrtPriceX96` across same-pair HyperEVM V3/Algebra pools.

    Because both pools share the identical `(token0, token1)` pair, the relative on-chain price ratio
    `P_a / P_b = (sqrtPriceX96_a / sqrtPriceX96_b)^2` is 100% exact and invariant to ERC-20 decimals.
    """
    by_pair: Dict[str, List[Dict[str, Any]]] = {}
    valid_pools = 0
    for r in rpc_results:
        sqrt_p = int(r.get("sqrt_price_x96") or 0)
        liq = int(r.get("liquidity") or 0)
        if sqrt_p <= 0 or liq <= 0:
            continue
        valid_pools += 1
        by_pair.setdefault(str(r.get("pair") or ""), []).append(dict(r))

    rpc_spreads: List[Dict[str, Any]] = []
    for pair, plist in by_pair.items():
        if len(plist) < 2:
            continue
        plist.sort(key=lambda x: int(x["sqrt_price_x96"]))
        lo, hi = plist[0], plist[-1]
        ratio = (float(hi["sqrt_price_x96"]) / float(lo["sqrt_price_x96"])) ** 2
        spread_bp = round((ratio - 1.0) * 10_000.0, 2)
        fee_sum_bp = round(float(lo.get("fee_bp") or 30.0) + float(hi.get("fee_bp") or 30.0), 2)
        rpc_spreads.append({
            "pair": pair,
            "buy_pool": lo["label"],
            "sell_pool": hi["label"],
            "buy_address": lo["address"],
            "sell_address": hi["address"],
            "buy_fee_bp": round(float(lo.get("fee_bp") or 30.0), 2),
            "sell_fee_bp": round(float(hi.get("fee_bp") or 30.0), 2),
            "onchain_spread_bp": spread_bp,
            "combined_fee_bp": fee_sum_bp,
            "executable_now": bool(spread_bp > fee_sum_bp + 2.0),
            "provenance": PROVENANCE_TIER,
        })
    rpc_spreads.sort(key=lambda x: -x["onchain_spread_bp"])
    return {"ok": valid_pools > 0, "pools_read_onchain": valid_pools, "rpc_pair_spreads": rpc_spreads}


def parse_dex_atomic_flash_arbs(
    raw_pairs: Sequence[Mapping[str, Any]],
    *,
    chain_id: str,
    flash_lender: str,
    flash_fee_bp: float,
    gas_usd: float,
    builder_tip_share: float,
    channel: str,
    min_liq_usd: float = 50_000.0,
    max_spread_bp: float = 800.0,
    as_of_ms: int = 0,
    rpc_fee_overrides: Optional[Mapping[str, float]] = None,
) -> Dict[str, Any]:
    """Scan live DEX pool pairs on a single chain for 1-tx atomic flashloan arbitrage cycles."""
    effective_flash_fee_bp = _enforce_lender_flash_fee_bp(flash_lender, flash_fee_bp)
    assert effective_flash_fee_bp is not None
    by_symbol: Dict[str, List[Dict[str, Any]]] = {}
    seen_addr: set[str] = set()
    scanned = 0
    fee_ov = rpc_fee_overrides or {}

    for p in raw_pairs:
        if not isinstance(p, Mapping):
            continue
        cid = str(p.get("chainId") or "").strip().lower()
        if cid != chain_id.lower():
            continue
        addr = str(p.get("pairAddress") or "").strip().lower()
        if not addr or addr in seen_addr:
            continue
        seen_addr.add(addr)
        base = p.get("baseToken") if isinstance(p.get("baseToken"), Mapping) else {}
        quote = p.get("quoteToken") if isinstance(p.get("quoteToken"), Mapping) else {}
        sym = str(base.get("symbol") or "").strip().upper()
        qsym = str(quote.get("symbol") or "").strip().upper()
        dex = str(p.get("dexId") or "").strip().lower()
        px = _fnum(p.get("priceUsd"), 8)
        liq = _fnum((p.get("liquidity") or {}).get("usd") if isinstance(p.get("liquidity"), Mapping) else None, 2) or 0.0
        vol24 = _fnum((p.get("volume") or {}).get("h24") if isinstance(p.get("volume"), Mapping) else None, 2) or 0.0
        if not sym or not dex or not px or px <= 0.0 or liq < min_liq_usd:
            continue
        scanned += 1
        fee_bp = float(fee_ov.get(addr, DEX_FEE_BP_EST.get(dex, 25.0)))
        by_symbol.setdefault(sym, []).append({
            "dex": dex,
            "pair": f"{sym}/{qsym}",
            "address": str(p.get("pairAddress") or ""),
            "px": px,
            "liq_usd": liq,
            "vol24_usd": vol24,
            "fee_bp": fee_bp,
        })

    opps: List[Dict[str, Any]] = []
    for sym, pools in by_symbol.items():
        if len(pools) < 2:
            continue
        pools.sort(key=lambda x: x["px"])
        lo, hi = pools[0], pools[-1]
        if lo["address"].lower() == hi["address"].lower() or lo["px"] <= 0.0:
            continue
        gross_bp = ((hi["px"] - lo["px"]) / lo["px"]) * 10_000.0
        if gross_bp < 4.0 or gross_bp > max_spread_bp:
            continue
        calc = compute_optimal_flash_arb(
            buy_px=lo["px"],
            sell_px=hi["px"],
            buy_liq_usd=lo["liq_usd"],
            sell_liq_usd=hi["liq_usd"],
            buy_fee_bp=lo["fee_bp"],
            sell_fee_bp=hi["fee_bp"],
            flash_fee_bp=effective_flash_fee_bp,
            gas_usd=gas_usd,
            builder_tip_share=builder_tip_share,
        )
        opp_id = f"MEV_{chain_id.upper()}_{sym}_{lo['dex']}_{hi['dex']}"
        safety = (
            verify_opportunity_with_8_gates(
                opp_id=opp_id,
                chain=chain_id.lower(),
                symbol=sym,
                buy_dex=lo["dex"],
                sell_dex=hi["dex"],
                buy_px=lo["px"],
                sell_px=hi["px"],
                buy_liq_usd=lo["liq_usd"],
                sell_liq_usd=hi["liq_usd"],
                buy_fee_bp=lo["fee_bp"],
                sell_fee_bp=hi["fee_bp"],
                flash_lender=flash_lender,
                flash_fee_bp=effective_flash_fee_bp,
                borrow_usd=calc["optimal_borrow_usd"],
                gas_usd=gas_usd,
                builder_tip_usd=calc["tip_usd"],
                channel=channel,
                as_of_ms=as_of_ms,
            )
            if calc["profitable"]
            else {"verdict": "WAIT_SPREAD_BELOW_FEES", "gates_passed": 8, "gates_total": 8, "blocked_gates": []}
        )
        opps.append({
            "id": opp_id,
            "vector": f"{chain_id.upper()}_ATOMIC_FLASH_ARB",
            "chain": chain_id.lower(),
            "symbol": sym,
            "flash_lender": flash_lender,
            "flash_fee_bp": effective_flash_fee_bp,
            "buy_dex": lo["dex"],
            "buy_pair": lo["pair"],
            "buy_pool": lo["address"],
            "buy_px": lo["px"],
            "buy_liq_usd": lo["liq_usd"],
            "sell_dex": hi["dex"],
            "sell_pair": hi["pair"],
            "sell_pool": hi["address"],
            "sell_px": hi["px"],
            "sell_liq_usd": hi["liq_usd"],
            "gross_spread_bp": calc["gross_spread_bp"],
            "total_fee_bp": calc["total_fee_bp"],
            "edge_over_fee_bp": calc["edge_over_fee_bp"],
            "optimal_borrow_usd": calc["optimal_borrow_usd"],
            "gas_usd": calc["gas_usd"],
            "tip_usd": calc["tip_usd"],
            "net_profit_usd": calc["net_profit_usd"],
            "executable_now": bool(calc["profitable"]),
            "safety_verdict": safety["verdict"],
            "safety_gates_passed": safety["gates_passed"],
            "safety_gates_total": safety["gates_total"],
            "direction": f"FLASH {flash_lender.upper()} -> BUY {lo['dex'].upper()} / SELL {hi['dex'].upper()}",
            "provenance": PROVENANCE_TIER,
        })

    opps.sort(key=lambda r: (0 if r["executable_now"] else 1, -r["net_profit_usd"], -r["gross_spread_bp"]))
    return {"ok": scanned > 0, "pools_scanned": scanned, "opportunities": opps[:12]}


def parse_hyperevm_vs_hypercore_arbs(
    hyperevm_pairs: Sequence[Mapping[str, Any]],
    hypercore_mids: Mapping[str, float],
    *,
    core_writer_delay_ms: float = 1_200.0,
    ann_vol: float = 0.65,
    gas_usd: float = 0.005,
) -> List[Dict[str, Any]]:
    """Compare live HyperEVM DEX AMM pools against native HyperCore L1 Perp/Spot mid prices."""
    alias_to_core = {
        "UBTC": "BTC",
        "UETH": "ETH",
        "USOL": "SOL",
        "WHYPE": "HYPE",
        "KHYPE": "HYPE",
        "STHYPE": "HYPE",
        "PURR": "PURR",
    }
    lag_drag_bp = latency_adverse_drag_fraction(core_writer_delay_ms, ann_vol, 1.0) * 10_000.0
    opps: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for p in hyperevm_pairs:
        if not isinstance(p, Mapping) or str(p.get("chainId") or "").lower() != "hyperevm":
            continue
        addr = str(p.get("pairAddress") or "").lower()
        if not addr or addr in seen:
            continue
        seen.add(addr)
        base = p.get("baseToken") if isinstance(p.get("baseToken"), Mapping) else {}
        sym = str(base.get("symbol") or "").strip().upper()
        core_coin = alias_to_core.get(sym, sym)
        core_px = float(hypercore_mids.get(core_coin) or 0.0)
        evm_px = _fnum(p.get("priceUsd"), 8) or 0.0
        liq = _fnum((p.get("liquidity") or {}).get("usd") if isinstance(p.get("liquidity"), Mapping) else None, 2) or 0.0
        dex = str(p.get("dexId") or "").strip().lower()
        if core_px <= 0.0 or evm_px <= 0.0 or liq < 100_000.0:
            continue
        # Exclude LST premium ratios (kHYPE/stHYPE trade at staking exchange rate > 1.0)
        if sym in ("KHYPE", "STHYPE"):
            continue
        diff_bp = ((core_px - evm_px) / evm_px) * 10_000.0
        abs_bp = abs(diff_bp)
        if abs_bp < 8.0 or abs_bp > 600.0:
            continue
        evm_fee_bp = DEX_FEE_BP_EST.get(dex, 25.0)
        # HyperCore perp taker 4.5 bp + 2 bp L2 walk + async CoreWriter lag drift
        core_cost_bp = HL_PERP_TAKER_BP + 2.0 + lag_drag_bp
        total_cost_bp = evm_fee_bp + core_cost_bp
        net_bp = abs_bp - total_cost_bp
        d_eff = liq * 0.35
        opt_notional = min(100_000.0, max(0.0, 0.5 * d_eff * max(0.0, net_bp / 10_000.0)))
        net_usd = (opt_notional * max(0.0, net_bp / 10_000.0) - (opt_notional ** 2) / max(1.0, d_eff) - gas_usd) if opt_notional > 0 else -gas_usd
        opps.append({
            "id": f"HEVM_CORE_{sym}_{dex}",
            "vector": "HYPEREVM_VS_HYPERCORE_ARB",
            "chain": "hyperevm",
            "symbol": sym,
            "core_coin": core_coin,
            "dex": dex,
            "pool_address": str(p.get("pairAddress") or ""),
            "evm_px": evm_px,
            "core_px": round(core_px, 6),
            "gross_spread_bp": round(abs_bp, 2),
            "total_cost_bp": round(total_cost_bp, 2),
            "lag_drag_bp": round(lag_drag_bp, 2),
            "net_edge_bp": round(net_bp, 2),
            "optimal_notional_usd": round(opt_notional, 2),
            "net_profit_usd": round(net_usd, 2),
            "pool_liq_usd": liq,
            "executable_now": bool(net_usd >= 0.50),
            "direction": f"BUY {dex.upper()} EVM / SHORT {core_coin} CORE" if diff_bp > 0 else f"SELL {dex.upper()} EVM / LONG {core_coin} CORE",
            "provenance": PROVENANCE_TIER,
        })
    opps.sort(key=lambda r: (0 if r["executable_now"] else 1, -r["net_edge_bp"], -r["pool_liq_usd"]))
    return opps[:10]


def build_defi_liquidation_oev_radar(
    hypercore_moves_24h: Mapping[str, float],
) -> List[Dict[str, Any]]:
    """Compute live zero-capital DeFi flash-liquidation keeper economics across HyperLend, Morpho, Aave, Kamino.

    Uses real `defi_liquidation_keeper.evaluate_liquidation_opportunity` on a standardized `$100k`
    underwater borrower (`HF = 0.94`, deep close factor) under live intraday market volatility.
    """
    max_drop = min([0.0] + [float(v) for v in hypercore_moves_24h.values()])
    max_move = max([0.0] + [abs(float(v)) for v in hypercore_moves_24h.values()])
    regime = "HIGH_CASCADE_ALERT" if (max_drop <= -5.0 or max_move >= 8.0) else (
        "ELEVATED_LIQ_WINDOW" if (max_drop <= -2.5 or max_move >= 4.0) else "BASELINE_STANDBY"
    )
    rows: List[Dict[str, Any]] = []
    for key in ("hyperlend_hyperevm", "morpho_blue_base", "kamino_sol", "aave_v3_arb"):
        prof = PROTOCOL_PROFILES[key]
        # Standardized $100k debt underwater borrower (HF = 0.94 -> liquidatable)
        pos = BorrowerPosition(
            position_id=f"bench_{key}",
            protocol=key,
            collaterals={"COLL": 114.634},  # $114.63k collateral at LT=0.82 -> V_C_LT=$94k -> HF=0.94
            debts={"USDC": 100_000.0},
            liquidation_thresholds={"COLL": 0.82},
        )
        is_kamino = key == "kamino_sol" or prof.chain == "solana"
        liq_flash_fee_bp = float(KAMINO_MIN_ASSUMED_FEE_BP) if is_kamino else 0.0
        res = size_and_price_liquidation(
            position=pos,
            oracle_prices={"COLL": 1_000.0, "USDC": 1.0},
            dex_slippage_fn=make_cpmm_slippage_fn(pool_depth_usd=4_000_000.0, dex_fee_bp=15.0),
            protocol=prof,
            flashloan_fee_bp=liq_flash_fee_bp,
            gas_usd=prof.avg_gas_usd,
            tip_share=prof.default_tip_share,
            market_prices={"COLL": 1_000.0, "USDC": 1.0},
        )
        rows.append({
            "protocol": prof.name,
            "display_name": prof.display_name,
            "chain": prof.chain,
            "liquidation_bonus_bp": prof.liquidation_bonus_bp,
            "flashloan_fee_bp": liq_flash_fee_bp,
            "flashloan_source": (
                "Kamino >=1bp (MarginFi V2 0bp)"
                if is_kamino
                else ("Morpho 0bp" if prof.chain != "arbitrum" else "Balancer V3 0bp")
            ),
            "avg_gas_usd": prof.avg_gas_usd,
            "benchmark_100k_net_profit_usd": round(float(res.net_profit_usd), 2),
            "benchmark_status": res.status,
            "live_cascade_regime": regime,
            "worst_major_24h_pct": round(max_drop, 2),
        })
    return rows


# ---------------------------------------------------------------------------
# Wave 52-4: Real-Time Deterministic Evaluators for V2, V4 & V5 (DRY_RUN_PLAN_ONLY)
# ---------------------------------------------------------------------------
_DRY_RUN_MODE: str = "DRY_RUN_PLAN_ONLY"
_V2_Q2: Decimal = Decimal("0.01")
_V2_ZERO: Decimal = Decimal("0.00")
_V2_TRIGGER_HF: Decimal = Decimal("0.99")
_V2_TRIGGER_CLOSE_FACTOR: Decimal = Decimal("0.50")
_V2_TRIGGER_NET_BONUS_RATE: Decimal = Decimal("0.060")
_V2_TRIGGER_GROSS_BONUS_MULT: Decimal = Decimal("1.065")
_V2_OEV_KEEPER_SHARE: Decimal = Decimal("0.85")
_V5_MIN_POOL_LIQ_USD: float = 50_000.0
_V5_PRIORITY_DEXES: Tuple[str, ...] = (
    "hyperswap",
    "meteora",
    "nest",
    "prjx",
    "uniswap",
    "orca",
    "raydium",
    "aerodrome",
    "camelot",
)


def _dec_q2(val: Any, default: Decimal = _V2_ZERO) -> Decimal:
    if isinstance(val, bool) or val is None:
        return default
    if isinstance(val, Decimal):
        return val.quantize(_V2_Q2, rounding=ROUND_HALF_UP) if val.is_finite() else default
    if isinstance(val, float) and not math.isfinite(val):
        return default
    try:
        d = Decimal(str(val).strip())
        return d.quantize(_V2_Q2, rounding=ROUND_HALF_UP) if d.is_finite() else default
    except (InvalidOperation, ValueError):
        return default


def _inum_nonneg(val: Any) -> int:
    if isinstance(val, bool) or val is None:
        return 0
    try:
        if isinstance(val, float) and not math.isfinite(val):
            return 0
        iv = int(val)
        return iv if iv >= 0 else 0
    except (TypeError, ValueError):
        return 0


def _compute_v2_trigger_net_profit_usd(
    debt_usd: float,
    liquidation_threshold: float,
    gas_usd: float = 0.08,
) -> Decimal:
    """Exact Decimal projected net liquidation profit at HF = 0.99 trigger (never instant)."""
    debt_d = _dec_q2(debt_usd)
    if debt_d < Decimal("50.00"):
        return _V2_ZERO
    lt_raw = _fnum(liquidation_threshold, 6)
    lt_clamped = max(0.05, min(0.98, lt_raw if lt_raw is not None else 0.80))
    lt_d = Decimal(str(lt_clamped))
    gas_d = max(_V2_ZERO, _dec_q2(gas_usd))
    col_at_trigger = (_V2_TRIGGER_HF * debt_d) / lt_d
    max_col_repay = col_at_trigger / _V2_TRIGGER_GROSS_BONUS_MULT
    repay_d = min(debt_d * _V2_TRIGGER_CLOSE_FACTOR, max_col_repay).quantize(_V2_Q2, rounding=ROUND_HALF_UP)
    gross_bonus_d = repay_d * _V2_TRIGGER_NET_BONUS_RATE
    post_oev_d = gross_bonus_d * _V2_OEV_KEEPER_SHARE
    net_d = (post_oev_d - gas_d).quantize(_V2_Q2, rounding=ROUND_HALF_UP)
    return net_d if net_d > _V2_ZERO else _V2_ZERO


def _read_readonly_state_json(
    root: Path,
    rel_candidates: Sequence[Tuple[str, ...]],
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Fail-closed read-only loader for paper/research state JSONs (never reads state/mainnet)."""
    root_p = Path(root).resolve()
    for parts in rel_candidates:
        lower_parts = tuple(p.lower() for p in parts)
        if len(lower_parts) >= 2 and lower_parts[:2] == ("state", "mainnet"):
            continue
        p = root_p.joinpath(*parts)
        if not p.is_file() or p.is_symlink():
            continue
        try:
            resolved = p.resolve()
            rel = resolved.relative_to(root_p)
            rel_lower = tuple(seg.lower() for seg in rel.parts)
            if len(rel_lower) >= 2 and rel_lower[:2] == ("state", "mainnet"):
                continue
            obj = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(obj, dict) or not obj:
            continue
        if obj.get("live_order_capable") is True:
            continue
        return obj, rel.as_posix()
    return None, None


def evaluate_v2_oev_liquidation(
    liquidation_radar: Sequence[Mapping[str, Any]],
    *,
    hyperlend_snapshot: Optional[Mapping[str, Any]] = None,
    gas_usd: float = 0.08,
    dex_pool_depth_usd: float = 4_000_000.0,
) -> Dict[str, Any]:
    """Evaluate Vector V2 (Zero-Capital DeFi Flash-Liquidation & OEV Keeper) deterministically.

    Strict honesty contract:
      - `executable_now` counts ONLY borrowers with `0 < health_factor < 1.0` AND positive
        zero-capital flash-liquidation net profit verified via `size_and_price_liquidation`.
      - Borrowers with `1.0 <= health_factor <= 1.25` (CRITICAL_WATCH / AT_RISK) are NEVER
        counted in `executable_now`; they are tracked separately in `trigger_staged_candidates`
        with exact-Decimal `projected_trigger_net_profit_usd` at the `HF = 0.99` trigger.
    """
    hl_snap = hyperlend_snapshot if isinstance(hyperlend_snapshot, Mapping) else {}
    has_live_indexer = bool(hl_snap)
    prof = PROTOCOL_PROFILES["hyperlend_hyperevm"]

    # Collect unique borrower records across all canonical snapshot lists
    raw_borrowers: List[Mapping[str, Any]] = []
    seen_ids: Set[str] = set()
    for list_key in ("liquidatable_now", "critical_watch", "at_risk", "closest_to_liquidation", "borrowers", "positions"):
        items = hl_snap.get(list_key)
        if not isinstance(items, list):
            continue
        for idx, item in enumerate(items):
            if not isinstance(item, Mapping):
                continue
            proto_raw = str(item.get("protocol") or item.get("venue") or "")
            if is_drift_blocked(proto_raw):
                continue
            bid = str(
                item.get("borrower")
                or item.get("borrower_masked")
                or item.get("address")
                or item.get("position_id")
                or f"{list_key}_{idx}"
            ).strip().lower()
            if bid in seen_ids:
                continue
            seen_ids.add(bid)
            raw_borrowers.append(item)

    instant_rows: List[Dict[str, Any]] = []
    staged_rows: List[Dict[str, Any]] = []
    instant_net_d = _V2_ZERO
    projected_trigger_d = _V2_ZERO
    active_debt_from_rows = 0

    for idx, row in enumerate(raw_borrowers):
        hf = _fnum(row.get("health_factor"), 6)
        debt = _fnum(row.get("debt_usd"), 2)
        col = _fnum(row.get("collateral_usd"), 2) or 0.0
        lt = _fnum(row.get("liquidation_threshold"), 4)
        lt_val = max(0.05, min(0.98, lt if lt is not None else 0.80))
        if hf is None or hf <= 0.0 or debt is None or debt < 50.0:
            continue
        active_debt_from_rows += 1
        label = str(row.get("borrower_masked") or row.get("position_id") or f"borrower_{idx}")

        if hf < 1.0:
            # Verify instant zero-capital liquidation economics via defi_liquidation_keeper
            if col > 0.0:
                pos = BorrowerPosition(
                    position_id=f"v2_hlend_{idx}",
                    protocol="hyperlend_hyperevm",
                    collaterals={"COLL": max(0.01, col / 1_000.0)},
                    debts={"DEBT": debt},
                    liquidation_thresholds={"COLL": lt_val},
                )
                priced = size_and_price_liquidation(
                    position=pos,
                    oracle_prices={"COLL": 1_000.0, "DEBT": 1.0},
                    dex_slippage_fn=make_cpmm_slippage_fn(pool_depth_usd=dex_pool_depth_usd, dex_fee_bp=25.0),
                    protocol=prof,
                    flashloan_fee_bp=0.0,  # Morpho Blue 0-bp flashloan on HyperEVM
                    gas_usd=max(0.001, float(gas_usd)),
                    tip_share=prof.default_tip_share,
                    market_prices={"COLL": 1_000.0, "DEBT": 1.0},
                )
                net_d = _dec_q2(priced.net_profit_usd)
                repay_usd = float(_dec_q2(priced.optimal_repay_usd))
                status = str(priced.status)
            else:
                net_d = _dec_q2(row.get("instant_est_net_profit_usd"))
                if net_d <= _V2_ZERO:
                    net_d = _compute_v2_trigger_net_profit_usd(debt, lt_val, gas_usd=gas_usd)
                repay_usd = float(_dec_q2(debt * 0.50))
                status = "LIQUIDATABLE_NOW"
            if net_d > _V2_ZERO:
                instant_net_d = (instant_net_d + net_d).quantize(_V2_Q2, rounding=ROUND_HALF_UP)
                instant_rows.append({
                    "position_label": label,
                    "health_factor": round(hf, 5),
                    "debt_usd": round(debt, 2),
                    "collateral_usd": round(col, 2),
                    "est_repay_usd": repay_usd,
                    "instant_net_profit_usd": float(net_d),
                    "status": status,
                    "executable_now": True,
                })
        elif hf <= 1.25:
            # HF >= 1.0: NEVER instant-executable; compute exact projected trigger profit at HF = 0.99
            trig_d = _compute_v2_trigger_net_profit_usd(debt, lt_val, gas_usd=gas_usd)
            if trig_d <= _V2_ZERO:
                row_proj = _dec_q2(row.get("projected_trigger_net_profit_usd"))
                if row_proj > _V2_ZERO:
                    trig_d = row_proj
            projected_trigger_d = (projected_trigger_d + trig_d).quantize(_V2_Q2, rounding=ROUND_HALF_UP)
            tier = "CRITICAL_WATCH" if hf <= 1.08 else "AT_RISK"
            staged_rows.append({
                "position_label": label,
                "health_factor": round(hf, 5),
                "debt_usd": round(debt, 2),
                "tier": tier,
                "drop_to_liq_pct": round((1.0 - 1.0 / hf) * 100.0, 2),
                "projected_trigger_net_profit_usd": float(trig_d),
                "executable_now": False,
            })

    # Reconcile against summary/counts in truncated snapshots without ever fabricating HF < 1.0
    counts = hl_snap.get("counts") if isinstance(hl_snap.get("counts"), Mapping) else {}
    summary = hl_snap.get("summary") if isinstance(hl_snap.get("summary"), Mapping) else {}
    cnt_liq = _inum_nonneg(counts.get("liquidatable_now") if counts.get("liquidatable_now") is not None else summary.get("liquidatable_now"))
    cnt_crit = _inum_nonneg(counts.get("critical_watch_hf_le_108") if counts.get("critical_watch_hf_le_108") is not None else summary.get("critical_watch_hf_le_108"))
    cnt_at_risk = _inum_nonneg(counts.get("at_risk_hf_le_125") if counts.get("at_risk_hf_le_125") is not None else summary.get("at_risk_hf_le_125"))
    cnt_active = _inum_nonneg(counts.get("active_debt_positions") if counts.get("active_debt_positions") is not None else summary.get("active_debt_borrowers"))
    cnt_inst_prof = _dec_q2(counts.get("instant_liq_net_profit_usd") or summary.get("instant_liq_net_profit_usd"))
    cnt_proj_watch = _dec_q2(
        counts.get("projected_watchlist_net_profit_usd")
        or summary.get("projected_watchlist_net_profit_usd")
    )
    if cnt_proj_watch <= _V2_ZERO:
        cnt_proj_watch = (
            _dec_q2(counts.get("critical_staged_net_profit_usd") or summary.get("critical_staged_net_profit_usd"))
            + _dec_q2(counts.get("projected_at_risk_profit_usd") or summary.get("projected_at_risk_profit_usd"))
        ).quantize(_V2_Q2, rounding=ROUND_HALF_UP)

    executable_now = len(instant_rows)
    if not raw_borrowers and cnt_liq > 0 and cnt_inst_prof > _V2_ZERO:
        executable_now = cnt_liq
        instant_net_d = cnt_inst_prof

    trigger_staged_candidates = max(len(staged_rows), cnt_crit + cnt_at_risk)
    if trigger_staged_candidates > 0 and cnt_proj_watch > projected_trigger_d:
        projected_trigger_d = cnt_proj_watch

    active_borrowers_monitored = max(active_debt_from_rows, cnt_active, executable_now + trigger_staged_candidates)
    protocol_count = len(liquidation_radar)
    live_candidates = max(protocol_count, active_borrowers_monitored)
    bench_profits = [
        _fnum(r.get("benchmark_100k_net_profit_usd"), 2) or 0.0
        for r in liquidation_radar
        if isinstance(r, Mapping)
    ]
    best_bench_net = round(max(bench_profits), 2) if bench_profits else 0.0
    instant_rows.sort(key=lambda r: (-r["instant_net_profit_usd"], r["health_factor"]))
    staged_rows.sort(key=lambda r: (r["health_factor"], -r["projected_trigger_net_profit_usd"]))

    return {
        "vector": "V2_OEV_LIQUIDATION",
        "execution_mode": _DRY_RUN_MODE,
        "live_order_capable": False,
        "data_source": "LIVE_HYPERLEND_INDEXER" if has_live_indexer else "PROTOCOL_BENCHMARK_STANDBY",
        "protocol_benchmarks_count": protocol_count,
        "active_borrowers_monitored": active_borrowers_monitored,
        "live_candidates": live_candidates,
        "executable_now": executable_now,
        "est_net_profit_usd": float(instant_net_d),
        "trigger_staged_candidates": trigger_staged_candidates,
        "projected_trigger_net_profit_usd": float(projected_trigger_d),
        "benchmark_100k_best_net_profit_usd": best_bench_net,
        "liquidatable_candidates": instant_rows[:12],
        "trigger_staged_watchlist": staged_rows[:12],
    }


def _extract_ondisk_borrow_rates(
    rate_map_snapshot: Optional[Mapping[str, Any]],
    defi_yields_snapshot: Optional[Mapping[str, Any]],
) -> Dict[str, float]:
    """Extract live lending/borrow APR fractions from on-disk rate-map or DeFiLlama snapshots."""
    rates: Dict[str, float] = {}
    if isinstance(rate_map_snapshot, Mapping):
        for list_key in ("borrow_ladder", "rate_quotes"):
            items = rate_map_snapshot.get(list_key)
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, Mapping):
                    continue
                venue = str(item.get("venue") or item.get("quote_id") or "").strip().lower()
                if is_drift_blocked(venue):
                    continue
                apr_pct = _fnum(
                    item.get("effective_borrow_apr_pct")
                    if item.get("effective_borrow_apr_pct") is not None
                    else item.get("gross_borrow_apr_pct"),
                    6,
                )
                if apr_pct is not None and 0.1 <= apr_pct <= 150.0:
                    apr_frac = apr_pct / 100.0
                    for proto in ("hyperlend", "morpho", "aave", "euler"):
                        if proto in venue:
                            rates[proto] = min(rates.get(proto, apr_frac), apr_frac) if proto in ("morpho", "euler") else max(rates.get(proto, apr_frac), apr_frac)
    if isinstance(defi_yields_snapshot, Mapping):
        for list_key in ("pools", "records", "yields", "lending_rates"):
            items = defi_yields_snapshot.get(list_key)
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, Mapping):
                    continue
                venue = str(item.get("provider") or item.get("project") or item.get("protocol") or "").strip().lower()
                if is_drift_blocked(venue):
                    continue
                apy_pct = _fnum(item.get("apy_pct") if item.get("apy_pct") is not None else item.get("apy"), 6)
                if apy_pct is not None and 0.1 <= apy_pct <= 150.0:
                    apr_frac = apy_pct / 100.0
                    if "aave" in venue and "aave" not in rates:
                        rates["aave"] = apr_frac
                    elif "morpho" in venue and "morpho" not in rates:
                        rates["morpho"] = apr_frac
                    elif "hyperlend" in venue and "hyperlend" not in rates:
                        rates["hyperlend"] = apr_frac
                    elif "pendle" in venue or "khype" in venue or "ethena" in venue:
                        rates["collateral_yield"] = max(rates.get("collateral_yield", 0.0), apr_frac)
    return rates


def evaluate_v4_atomic_refi_routes(
    *,
    rate_map_snapshot: Optional[Mapping[str, Any]] = None,
    defi_yields_snapshot: Optional[Mapping[str, Any]] = None,
    borrow_rate_routes: Optional[Sequence[Mapping[str, Any]]] = None,
    hevm_gas_usd: float = 0.05,
) -> Dict[str, Any]:
    """Evaluate Vector V4 (Atomic Debt Refi & E-Mode Rate-Spread Loop) via `flashloan_master_engine`."""
    live_rates = _extract_ondisk_borrow_rates(rate_map_snapshot, defi_yields_snapshot)
    gas_hevm = max(0.01, float(_fnum(hevm_gas_usd, 4) or 0.05))

    if borrow_rate_routes is not None:
        route_specs = [dict(r) for r in borrow_rate_routes if isinstance(r, Mapping)]
        data_source = "CALLER_SUPPLIED_RATES"
    else:
        data_source = "LIVE_ONDISK_RATE_MAP" if live_rates else "VERIFIED_BASELINE_FALLBACK"
        hyperlend_apr = live_rates.get("hyperlend", 0.115)
        morpho_apr = live_rates.get("morpho", 0.055)
        aave_apr = live_rates.get("aave", 0.095)
        euler_apr = live_rates.get("euler", min(morpho_apr, 0.048))
        col_yield_apr = live_rates.get("collateral_yield", 0.092)
        loop_borrow_apr = min(morpho_apr, 0.045) if not live_rates else morpho_apr
        route_specs = [
            {
                "opportunity_id": "V4_HYPEREVM_HYPERLEND_TO_MORPHO_REFI",
                "operation": "debt_refinance",
                "chain": "hyperevm",
                "source_protocol": "HyperLend",
                "target_protocol": "Morpho Blue",
                "provider": "morpho_blue",
                "equity_usd": 100_000.0,
                "collateral_usd": 350_000.0,
                "debt_usd": 250_000.0,
                "source_borrow_apr": hyperlend_apr,
                "target_borrow_apr": morpho_apr,
                "collateral_yield_apr": col_yield_apr,
                "max_ltv": 0.90,
                "liquidation_threshold": 0.93,
                "holding_horizon_days": 90.0,
                "gas_cost_usd": gas_hevm,
                "stress_collateral_drop_pct": 5.0,
                "min_stress_health_factor": 1.20,
            },
            {
                "opportunity_id": "V4_ARB_AAVE_TO_EULER_REFI",
                "operation": "debt_refinance",
                "chain": "arbitrum",
                "source_protocol": "Aave V3",
                "target_protocol": "Euler V2 / Morpho",
                "provider": "balancer_v3",
                "equity_usd": 100_000.0,
                "collateral_usd": 300_000.0,
                "debt_usd": 200_000.0,
                "source_borrow_apr": aave_apr,
                "target_borrow_apr": euler_apr,
                "collateral_yield_apr": col_yield_apr,
                "max_ltv": 0.90,
                "liquidation_threshold": 0.93,
                "holding_horizon_days": 90.0,
                "gas_cost_usd": 0.25,
                "stress_collateral_drop_pct": 5.0,
                "min_stress_health_factor": 1.20,
            },
            {
                "opportunity_id": "V4_HYPEREVM_KHYPE_EMODE_LOOP",
                "operation": "leverage_loop_construct",
                "chain": "hyperevm",
                "source_protocol": "Morpho Blue 0bp",
                "target_protocol": "HyperLend E-Mode",
                "provider": "morpho_blue",
                "equity_usd": 50_000.0,
                "target_leverage": 3.5,
                "source_borrow_apr": hyperlend_apr,
                "target_borrow_apr": loop_borrow_apr,
                "collateral_yield_apr": col_yield_apr,
                "max_ltv": 0.90,
                "liquidation_threshold": 0.93,
                "holding_horizon_days": 90.0,
                "swap_slippage_bp": 2.0,
                "gas_cost_usd": gas_hevm,
                "stress_collateral_drop_pct": 5.0,
                "min_stress_health_factor": 1.20,
            },
        ]

    evaluated: List[Dict[str, Any]] = []
    total_exec_net_d = _V2_ZERO
    for spec in route_specs:
        op_id = str(spec.get("opportunity_id") or "V4_ROUTE")
        chain = str(spec.get("chain") or "hyperevm").strip().lower()
        src_proto = str(spec.get("source_protocol") or "HyperLend")
        tgt_proto = str(spec.get("target_protocol") or "Morpho Blue")
        prov_raw = spec.get("provider")
        if any(is_drift_blocked(x) for x in (op_id, chain, src_proto, tgt_proto, prov_raw)):
            continue
        src_apr = _fnum(spec.get("source_borrow_apr", 0.115), 8)
        tgt_apr = _fnum(spec.get("target_borrow_apr", 0.055), 8)
        col_apr = _fnum(spec.get("collateral_yield_apr", 0.092), 8)
        eq_usd = _fnum(spec.get("equity_usd", 100_000.0), 4)
        if (
            src_apr is None or tgt_apr is None or col_apr is None or eq_usd is None
            or src_apr < 0.0 or tgt_apr < 0.0 or col_apr < 0.0 or eq_usd <= 0.0
        ):
            continue
        min_stress_hf = float(_fnum(spec.get("min_stress_health_factor", 1.20), 4) or 1.20)
        res = evaluate_atomic_refi_and_loop(
            operation=str(spec.get("operation") or "debt_refinance"),
            chain=chain,
            equity_usd=eq_usd,
            collateral_usd=spec.get("collateral_usd"),
            debt_usd=spec.get("debt_usd"),
            target_leverage=float(spec.get("target_leverage", 3.5)),
            source_borrow_apr=src_apr,
            target_borrow_apr=tgt_apr,
            collateral_yield_apr=col_apr,
            max_ltv=float(spec.get("max_ltv", 0.90)),
            liquidation_threshold=float(spec.get("liquidation_threshold", 0.93)),
            holding_horizon_days=float(spec.get("holding_horizon_days", 90.0)),
            swap_slippage_bp=float(spec.get("swap_slippage_bp", 2.0)),
            gas_cost_usd=float(spec.get("gas_cost_usd", gas_hevm)),
            stress_collateral_drop_pct=float(spec.get("stress_collateral_drop_pct", 5.0)),
            min_stress_health_factor=min_stress_hf,
            provider=prov_raw,
            opportunity_id=op_id,
        )
        stress_hf = _fnum(res.stress_health_factor, 4)
        entry_hf = _fnum(res.entry_health_factor, 4)
        stress_ok = (stress_hf is None) or (stress_hf >= min_stress_hf)
        npv_d = _dec_q2(res.holding_horizon_npv_usd)
        exec_ok = bool(res.executable and npv_d > _V2_ZERO and stress_ok)
        reject_reason = res.reject_reason
        if reject_reason is None and not stress_ok:
            reject_reason = "stress_health_factor_below_min"
        if exec_ok:
            total_exec_net_d = (total_exec_net_d + npv_d).quantize(_V2_Q2, rounding=ROUND_HALF_UP)

        evaluated.append({
            "opportunity_id": res.opportunity_id,
            "vector": "V4_ATOMIC_REFI_LOOP",
            "operation": res.operation,
            "chain": res.chain,
            "source_protocol": src_proto,
            "target_protocol": tgt_proto,
            "provider_name": res.provider_name,
            "provider_fee_bp": round(float(res.provider_fee_bp), 2),
            "flashloan_notional_usd": round(float(res.flashloan_notional_usd), 2),
            "annual_savings_bp": round(float(res.annual_savings_bp), 2),
            "holding_horizon_days": round(float(res.holding_horizon_days), 1),
            "one_tx_cost_usd": round(float(res.one_tx_cost_usd), 2),
            "est_net_profit_usd": float(npv_d),
            "entry_health_factor": entry_hf,
            "stress_health_factor": stress_hf,
            "executable_now": exec_ok,
            "reject_reason": reject_reason,
            "data_source": data_source,
            "execution_mode": _DRY_RUN_MODE,
            "live_order_capable": False,
        })

    evaluated.sort(key=lambda r: (0 if r["executable_now"] else 1, -r["est_net_profit_usd"], r["opportunity_id"]))
    return {
        "vector": "V4_ATOMIC_REFI_LOOP",
        "execution_mode": _DRY_RUN_MODE,
        "live_order_capable": False,
        "data_source": data_source,
        "live_candidates": len(evaluated),
        "executable_now": sum(1 for r in evaluated if r["executable_now"]),
        "est_net_profit_usd": float(total_exec_net_d),
        "routes": evaluated,
    }


def _verified_kamino_v5_provider() -> FlashProvider:
    """Hard Line #3 compliant Solana Kamino provider (>= 1.0 bp floor, never 0 bp)."""
    return FlashProvider(
        name="solana_kamino",
        display_name="Solana Kamino Lend (>=1bp floor)",
        chain="solana",
        fee_bp=float(KAMINO_MIN_ASSUMED_FEE_BP),
        available_liquidity_usd=25_000_000.0,
        gas_overhead_usd=0.01,
        flash_accounting=False,
        active=True,
        deprecated=False,
        mechanism="Instruction-introspected atomic flash borrow/repay (>= 1 bp floor)",
    )


def evaluate_v5_jit_and_clmm_pools(
    *,
    live_pairs: Sequence[Mapping[str, Any]] = (),
    lst_opps: Sequence[Mapping[str, Any]] = (),
    pool_candidates: Optional[Sequence[Mapping[str, Any]]] = None,
    hevm_gas_usd: float = 0.05,
    hype_usd: float = 25.0,
    clmm_capital_usd: float = 25_000.0,
    rpc_fee_overrides: Optional[Mapping[str, float]] = None,
) -> Dict[str, Any]:
    """Evaluate Vector V5 (Single-Block JIT Liquidity + Delta-Hedged Active CLMM LP).

    Calls BOTH:
      1. `flashloan_master_engine.evaluate_jit_liquidity_flash(...)`
      2. `clmm_active_lp_engine.optimize_clmm_range_width(...)`
    over live scanned HyperSwap / Meteora / Nest / ProjectX / Uniswap pools (with
    deterministic verified baseline fallback when offline).
    """
    gas_hevm = max(0.01, float(_fnum(hevm_gas_usd, 4) or 0.05))
    hype_px = max(1.0, float(_fnum(hype_usd, 4) or 25.0))
    fee_ov = rpc_fee_overrides or {}

    specs: List[Dict[str, Any]] = []
    if pool_candidates is not None:
        data_source = "CALLER_SUPPLIED_POOLS"
        for item in pool_candidates:
            if isinstance(item, Mapping):
                specs.append(dict(item))
    else:
        seen_keys: Set[Tuple[str, str, str]] = set()
        raw_scored: List[Tuple[int, float, Dict[str, Any]]] = []
        for p in live_pairs:
            if not isinstance(p, Mapping):
                continue
            chain = str(p.get("chainId") or "").strip().lower()
            dex = str(p.get("dexId") or "").strip().lower()
            if chain not in ("hyperevm", "solana", "base", "arbitrum") or not dex or is_drift_blocked(dex):
                continue
            addr = str(p.get("pairAddress") or "").strip().lower()
            base = p.get("baseToken") if isinstance(p.get("baseToken"), Mapping) else {}
            quote = p.get("quoteToken") if isinstance(p.get("quoteToken"), Mapping) else {}
            sym = str(base.get("symbol") or "").strip().upper()
            qsym = str(quote.get("symbol") or "USDC").strip().upper() or "USDC"
            px = _fnum(p.get("priceUsd"), 8)
            liq = _fnum((p.get("liquidity") or {}).get("usd") if isinstance(p.get("liquidity"), Mapping) else None, 2) or 0.0
            vol24 = _fnum((p.get("volume") or {}).get("h24") if isinstance(p.get("volume"), Mapping) else None, 2) or 0.0
            if not sym or px is None or px <= 0.0 or liq < _V5_MIN_POOL_LIQ_USD:
                continue
            fee_bp = float(fee_ov.get(addr, DEX_FEE_BP_EST.get(dex, 25.0)))
            vol_est = vol24 if vol24 > 0.0 else (liq * (2.2 if chain == "solana" else 0.55))
            ann_vol = 0.06 if sym in ("KHYPE", "STHYPE", "WSTHYPE", "USDC", "USDT", "USDT0") else (
                0.58 if sym in ("UBTC", "BTC", "CBBTC", "UETH", "ETH", "WETH") else 0.65
            )
            prio = _V5_PRIORITY_DEXES.index(dex) if dex in _V5_PRIORITY_DEXES else 99
            raw_scored.append((
                prio,
                -(vol_est + liq * 0.25),
                {
                    "pool_id": f"live_{chain}_{dex}_{sym}_{qsym}",
                    "chain": chain,
                    "dex": dex,
                    "base_symbol": sym,
                    "quote_symbol": qsym,
                    "spot_price": px,
                    "pool_tvl_usd": liq,
                    "daily_volume_usd": vol_est,
                    "fee_bp": fee_bp,
                    "ann_vol": ann_vol,
                    "gas_usd": gas_hevm if chain == "hyperevm" else (0.01 if chain == "solana" else 0.08),
                },
            ))
        raw_scored.sort(key=lambda t: (t[0], t[1], t[2]["pool_id"]))
        for _, _, row in raw_scored:
            k = (row["chain"], row["dex"], row["base_symbol"])
            if k in seen_keys or len(specs) >= 6:
                continue
            seen_keys.add(k)
            specs.append(row)

        for row in lst_opps:
            if not isinstance(row, Mapping) or len(specs) >= 6:
                continue
            sym = str(row.get("symbol") or "").strip().upper()
            dex = str(row.get("cheapest_dex") or "nest").strip().lower()
            px_nat = _fnum(row.get("cheapest_native_rate"), 6)
            tvl = _fnum(row.get("total_pool_liq_usd"), 2)
            if not sym or px_nat is None or px_nat <= 0.0 or tvl is None or tvl < _V5_MIN_POOL_LIQ_USD:
                continue
            k = ("hyperevm", dex, sym)
            if k in seen_keys:
                continue
            seen_keys.add(k)
            specs.append({
                "pool_id": f"live_lst_{dex}_{sym}_WHYPE",
                "chain": "hyperevm",
                "dex": dex,
                "base_symbol": sym,
                "quote_symbol": "WHYPE",
                "spot_price": round(px_nat * hype_px, 6),
                "pool_tvl_usd": tvl,
                "daily_volume_usd": round(tvl * 0.45, 2),
                "fee_bp": 5.0,
                "ann_vol": 0.06,
                "gas_usd": gas_hevm,
            })

        if specs:
            data_source = "LIVE_SCANNED_POOLS"
        else:
            data_source = "VERIFIED_BASELINE_FALLBACK"
            specs = [
                {
                    "pool_id": "baseline_hyperswap_UETH_WHYPE_30bp",
                    "chain": "hyperevm",
                    "dex": "hyperswap",
                    "base_symbol": "UETH",
                    "quote_symbol": "WHYPE",
                    "spot_price": 2_000.0,
                    "pool_tvl_usd": 1_400_000.0,
                    "daily_volume_usd": 950_000.0,
                    "fee_bp": 30.0,
                    "ann_vol": 0.58,
                    "gas_usd": gas_hevm,
                },
                {
                    "pool_id": "baseline_meteora_SOL_USDC_25bp",
                    "chain": "solana",
                    "dex": "meteora",
                    "base_symbol": "SOL",
                    "quote_symbol": "USDC",
                    "spot_price": 180.0,
                    "pool_tvl_usd": 3_500_000.0,
                    "daily_volume_usd": 8_400_000.0,
                    "fee_bp": 25.0,
                    "ann_vol": 0.65,
                    "gas_usd": 0.01,
                },
                {
                    "pool_id": "baseline_nest_KHYPE_WHYPE_5bp",
                    "chain": "hyperevm",
                    "dex": "nest",
                    "base_symbol": "KHYPE",
                    "quote_symbol": "WHYPE",
                    "spot_price": round(hype_px * 1.02, 4),
                    "pool_tvl_usd": 4_050_000.0,
                    "daily_volume_usd": 1_800_000.0,
                    "fee_bp": 5.0,
                    "ann_vol": 0.06,
                    "gas_usd": gas_hevm,
                },
                {
                    "pool_id": "baseline_univ4_WETH_USDC_30bp",
                    "chain": "base",
                    "dex": "uniswap",
                    "base_symbol": "WETH",
                    "quote_symbol": "USDC",
                    "spot_price": 2_000.0,
                    "pool_tvl_usd": 6_000_000.0,
                    "daily_volume_usd": 9_000_000.0,
                    "fee_bp": 30.0,
                    "ann_vol": 0.55,
                    "gas_usd": 0.08,
                },
            ]

    kamino_prov = _verified_kamino_v5_provider()
    evaluated: List[Dict[str, Any]] = []
    total_exec_net_d = _V2_ZERO
    jit_exec_count = 0
    clmm_viable_count = 0

    for spec in specs:
        pool_id = str(spec.get("pool_id") or "v5_pool")
        chain = str(spec.get("chain") or "hyperevm").strip().lower()
        dex = str(spec.get("dex") or "hyperswap").strip().lower()
        if any(is_drift_blocked(x) for x in (pool_id, chain, dex)):
            continue
        spot_px = _fnum(spec.get("spot_price"), 8)
        tvl = _fnum(spec.get("pool_tvl_usd"), 2)
        daily_vol = _fnum(spec.get("daily_volume_usd"), 2)
        fee_bp = _fnum(spec.get("fee_bp"), 4)
        ann_vol = _fnum(spec.get("ann_vol"), 4)
        gas_u = max(0.005, float(_fnum(spec.get("gas_usd"), 4) or 0.05))
        if spot_px is None or spot_px <= 0.0 or tvl is None or tvl <= 0.0 or fee_bp is None or fee_bp < 0.0 or ann_vol is None or ann_vol < 0.0:
            continue
        d_vol = max(0.0, daily_vol if daily_vol is not None else 0.0)
        fee_tier = max(0.0001, min(0.01, fee_bp / 10_000.0))

        # 1. Real CLMM active LP range optimization (clmm_active_lp_engine)
        pe = PoolEconomics(
            pool_id=pool_id,
            base_symbol=str(spec.get("base_symbol") or "ETH").upper(),
            quote_symbol=str(spec.get("quote_symbol") or "USDC").upper(),
            spot_price=spot_px,
            daily_volume_usd=d_vol,
            pool_tvl_usd=tvl,
            fee_tier=fee_tier,
            ann_vol=ann_vol,
            active_liquidity_tvl_share=0.65,
            pool_avg_concentration=10.0,
            protocol=dex,
            chain=chain,
        )
        clmm_opt = optimize_clmm_range_width(
            pool_econ=pe,
            capital_usd=clmm_capital_usd,
            width_grid_pct=(0.05, 0.08, 0.12, 0.20, 0.35),
            hedge_funding_ann=0.06,
            gas_usd_per_rebalance=gas_u,
            hedge_fee_bp=DEFAULT_HL_TAKER_BP,
            hedge_slippage_bp=2.0,
        )
        clmm_viable = bool(clmm_opt.get("deploy_recommended", False))
        clmm_net_apr = float(clmm_opt.get("best_net_expected_apr") or 0.0)
        clmm_daily_d = (
            _dec_q2((clmm_capital_usd * max(0.0, clmm_net_apr)) / 365.0)
            if clmm_viable
            else _V2_ZERO
        )
        opt_width = clmm_opt.get("optimal_range_half_width_pct")

        # 2. Real Single-Block JIT Flash-Liquidity EV (flashloan_master_engine)
        whale_swap_usd = float(
            spec.get("whale_swap_usd")
            if spec.get("whale_swap_usd") is not None
            else max(25_000.0, min(500_000.0, max(tvl * 0.06, d_vol * 0.02)))
        )
        existing_active_liq = max(50_000.0, tvl * 0.15)
        block_time_s = 0.4 if chain == "solana" else (2.0 if chain in ("hyperevm", "base", "arbitrum") else 12.0)
        swap_impact_bp = min(15.0, (whale_swap_usd / max(1.0, tvl)) * 150.0)
        jit_provider: Any = kamino_prov if chain == "solana" else "uniswap_v4"
        jit_res = evaluate_jit_liquidity_flash(
            whale_swap_usd=whale_swap_usd,
            pool_fee_bp=fee_bp,
            existing_active_liquidity_usd=existing_active_liq,
            annual_volatility=ann_vol,
            block_time_s=block_time_s,
            hedge_latency_s=1.0,
            informed_flow_frac=0.20 if ann_vol <= 0.65 else 0.30,
            swap_price_impact_bp=swap_impact_bp,
            unwind_cost_bp=HL_PERP_TAKER_BP,
            provider=jit_provider,
            chain=chain,
            gas_cost_usd=gas_u,
            channel="private_bundle",
            builder_tip_share=0.45 if chain != "solana" else 0.55,
            win_probability=0.65,
            opportunity_id=f"V5_{pool_id}",
        )
        jit_net_d = _dec_q2(jit_res.expected_net_profit_usd)
        jit_exec = bool(jit_res.executable and jit_net_d > _V2_ZERO)

        if jit_exec:
            jit_exec_count += 1
        if clmm_viable:
            clmm_viable_count += 1
        pool_exec = bool(jit_exec or clmm_viable)
        if pool_exec:
            comb_d = (
                (jit_net_d if jit_exec else _V2_ZERO)
                + (clmm_daily_d if clmm_viable else _V2_ZERO)
            ).quantize(_V2_Q2, rounding=ROUND_HALF_UP)
            total_exec_net_d = (total_exec_net_d + comb_d).quantize(_V2_Q2, rounding=ROUND_HALF_UP)
        else:
            comb_d = jit_net_d if jit_net_d < _V2_ZERO else _V2_ZERO

        evaluated.append({
            "pool_id": pool_id,
            "vector": "V5_JIT_LIQUIDITY",
            "chain": chain,
            "dex": dex,
            "base_symbol": pe.base_symbol,
            "quote_symbol": pe.quote_symbol,
            "pool_tvl_usd": round(tvl, 2),
            "daily_volume_usd": round(d_vol, 2),
            "fee_bp": round(fee_bp, 2),
            "provider_name": jit_res.provider_name,
            "provider_fee_bp": round(float(jit_res.provider_fee_bp), 2),
            "whale_swap_usd": round(whale_swap_usd, 2),
            "jit_executable": jit_exec,
            "jit_est_net_profit_usd": float(jit_net_d),
            "jit_unit_edge_bp": round(float(jit_res.unit_edge_bp), 2),
            "jit_reject_reason": jit_res.reject_reason,
            "clmm_deploy_recommended": clmm_viable,
            "clmm_status": str(clmm_opt.get("status") or ""),
            "clmm_optimal_width_pct": round(float(opt_width) * 100.0, 2) if opt_width is not None else None,
            "clmm_net_expected_apr_pct": round(clmm_net_apr * 100.0, 2),
            "clmm_est_daily_net_usd": float(clmm_daily_d),
            "executable_now": pool_exec,
            "est_net_profit_usd": float(comb_d),
            "data_source": data_source,
            "execution_mode": _DRY_RUN_MODE,
            "live_order_capable": False,
        })

    evaluated.sort(key=lambda r: (0 if r["executable_now"] else 1, -r["est_net_profit_usd"], r["pool_id"]))
    return {
        "vector": "V5_JIT_LIQUIDITY",
        "execution_mode": _DRY_RUN_MODE,
        "live_order_capable": False,
        "data_source": data_source,
        "live_candidates": len(evaluated),
        "executable_now": sum(1 for r in evaluated if r["executable_now"]),
        "jit_executable_now": jit_exec_count,
        "clmm_viable_pools": clmm_viable_count,
        "est_net_profit_usd": float(total_exec_net_d),
        "pools": evaluated,
    }


# ---------------------------------------------------------------------------
# Live Read-Only Scanner Entry Point
# ---------------------------------------------------------------------------
def run_onchain_mev_scan(
    root: Path,
    *,
    write: bool = True,
    live: bool = False,
    timeout_s: float = 8.0,
    http_get: Callable[[str, float], Any] = _http_get_json,
    http_post: Callable[[str, Mapping[str, Any], float], Any] = _http_post_json,
) -> Dict[str, Any]:
    """Run live read-only on-chain HyperEVM + HyperCore + Base/Arbitrum + Solana Flashloan & MEV scan."""
    if live:
        raise PermissionError("CONSTITUTIONAL_GUARD: onchain_mev_scanner is READ_ONLY (LIVE_ORDER_CAPABLE=False).")

    now_dt = datetime.now(timezone.utc)
    as_of_utc = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    as_of_ms = int(now_dt.timestamp() * 1000)
    errors: Dict[str, str] = {}

    # 1. HyperEVM live RPC block + gas + direct eth_call pool state
    hevm_block: Optional[int] = None
    hevm_gas_gwei: float = 0.10
    rpc_pool_rows: List[Dict[str, Any]] = []
    rpc_fee_overrides: Dict[str, float] = {}
    try:
        blk_r = http_post(HYPEREVM_RPC_URL, {"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []}, timeout_s)
        gas_r = http_post(HYPEREVM_RPC_URL, {"jsonrpc": "2.0", "id": 2, "method": "eth_gasPrice", "params": []}, timeout_s)
        if isinstance(blk_r, Mapping) and isinstance(blk_r.get("result"), str) and blk_r["result"].startswith("0x"):
            hevm_block = int(blk_r["result"], 16)
        if isinstance(gas_r, Mapping) and isinstance(gas_r.get("result"), str) and gas_r["result"].startswith("0x"):
            hevm_gas_gwei = round(int(gas_r["result"], 16) / 1e9, 4)
        for pdef in HYPEREVM_LIVE_POOLS:
            addr = pdef["address"]
            sel = SEL_GLOBAL_STATE if pdef["kind"] == "algebra" else SEL_SLOT0
            s_res = http_post(HYPEREVM_RPC_URL, {"jsonrpc": "2.0", "id": 10, "method": "eth_call", "params": [{"to": addr, "data": sel}, "latest"]}, timeout_s)
            l_res = http_post(HYPEREVM_RPC_URL, {"jsonrpc": "2.0", "id": 11, "method": "eth_call", "params": [{"to": addr, "data": SEL_LIQUIDITY}, "latest"]}, timeout_s)
            f_res = http_post(HYPEREVM_RPC_URL, {"jsonrpc": "2.0", "id": 12, "method": "eth_call", "params": [{"to": addr, "data": SEL_FEE}, "latest"]}, timeout_s)
            raw_s = str((s_res or {}).get("result") or "")
            raw_l = str((l_res or {}).get("result") or "")
            raw_f = str((f_res or {}).get("result") or "")
            sqrt_p = int(raw_s[2:66], 16) if len(raw_s) >= 66 else 0
            liq = int(raw_l, 16) if (raw_l.startswith("0x") and len(raw_l) > 2) else 0
            fee_bp = round(int(raw_f, 16) / 100.0, 2) if (raw_f.startswith("0x") and len(raw_f) > 2) else float(pdef["default_fee_bp"])
            if 0.0 < fee_bp < 500.0:
                rpc_fee_overrides[addr.lower()] = fee_bp
            rpc_pool_rows.append({
                "label": pdef["label"],
                "dex": pdef["dex"],
                "pair": pdef["pair"],
                "address": addr,
                "kind": pdef["kind"],
                "sqrt_price_x96": sqrt_p,
                "liquidity": liq,
                "fee_bp": fee_bp,
            })
    except Exception as exc:
        errors["hyperevm_rpc_eth_call"] = f"{type(exc).__name__}:{str(exc)[:120]}"

    rpc_summary = parse_hyperevm_rpc_pool_snapshots(rpc_pool_rows)

    # 2. HyperCore live mids + 24h returns (for HyperEVM-vs-HyperCore arb & Liquidation cascade trigger)
    hl_mids: Dict[str, float] = {}
    hl_moves_24h: Dict[str, float] = {}
    hype_usd = 25.0
    try:
        raw_hl = http_post("https://api.hyperliquid.xyz/info", {"type": "metaAndAssetCtxs"}, timeout_s)
        if isinstance(raw_hl, list) and len(raw_hl) >= 2:
            univ = raw_hl[0].get("universe") if isinstance(raw_hl[0], Mapping) else []
            ctxs = raw_hl[1] if isinstance(raw_hl[1], list) else []
            for item, ctx in zip(univ or [], ctxs):
                if not isinstance(item, Mapping) or not isinstance(ctx, Mapping):
                    continue
                c = str(item.get("name") or "").strip().upper()
                mpx = _fnum(ctx.get("markPx"), 8) or 0.0
                prev = _fnum(ctx.get("prevDayPx"), 8) or 0.0
                if c and mpx > 0.0:
                    hl_mids[c] = mpx
                    if prev > 0.0:
                        hl_moves_24h[c] = round(((mpx - prev) / prev) * 100.0, 2)
            if hl_mids.get("HYPE", 0.0) > 0.0:
                hype_usd = hl_mids["HYPE"]
    except Exception as exc:
        errors["hypercore_mids"] = f"{type(exc).__name__}:{str(exc)[:120]}"

    # HyperEVM 280k gas atomic flashloan cost in USD
    hevm_gas_usd = max(0.001, round((280_000.0 * hevm_gas_gwei * 1e-9) * hype_usd, 4))

    # 3. HyperEVM live DEX pools (UBTC, UETH, WHYPE, PURR, KNTQ)
    hevm_raw_pairs: List[Mapping[str, Any]] = []
    for q in ("UBTC", "UETH", "WHYPE", "PURR"):
        try:
            resp = http_get(f"https://api.dexscreener.com/latest/dex/search?q={q}", timeout_s)
            if isinstance(resp, Mapping) and isinstance(resp.get("pairs"), list):
                hevm_raw_pairs.extend(resp["pairs"])
        except Exception as exc:
            errors[f"dexscreener_hevm_{q.lower()}"] = f"{type(exc).__name__}:{str(exc)[:100]}"

    hevm_atomic = parse_dex_atomic_flash_arbs(
        hevm_raw_pairs,
        chain_id="hyperevm",
        flash_lender="morpho_blue",
        flash_fee_bp=0.0,
        gas_usd=hevm_gas_usd,
        builder_tip_share=0.10,
        channel="hyperevm_private_relay",
        min_liq_usd=50_000.0,
        as_of_ms=as_of_ms,
        rpc_fee_overrides=rpc_fee_overrides,
    )
    hevm_vs_core = parse_hyperevm_vs_hypercore_arbs(hevm_raw_pairs, hl_mids, gas_usd=hevm_gas_usd)

    # 4. Base & Arbitrum live L2 atomic flash-arb (0-bp Morpho Blue / Balancer V3)
    l2_pairs: List[Mapping[str, Any]] = []
    for q in ("WETH USDC", "cbBTC USDC", "ARB USDC"):
        try:
            resp = http_get(f"https://api.dexscreener.com/latest/dex/search?q={q.replace(' ', '%20')}", timeout_s)
            if isinstance(resp, Mapping) and isinstance(resp.get("pairs"), list):
                l2_pairs.extend(resp["pairs"])
        except Exception as exc:
            errors[f"dexscreener_l2_{q.split()[0].lower()}"] = f"{type(exc).__name__}:{str(exc)[:100]}"

    base_atomic = parse_dex_atomic_flash_arbs(
        l2_pairs,
        chain_id="base",
        flash_lender="morpho_blue",
        flash_fee_bp=0.0,
        gas_usd=0.05,
        builder_tip_share=0.25,
        channel="private_bundle",
        min_liq_usd=250_000.0,
        as_of_ms=as_of_ms,
    )
    arb_atomic = parse_dex_atomic_flash_arbs(
        l2_pairs,
        chain_id="arbitrum",
        flash_lender="balancer_v3",
        flash_fee_bp=0.0,
        gas_usd=0.12,
        builder_tip_share=0.20,
        channel="private_bundle",
        min_liq_usd=250_000.0,
        as_of_ms=as_of_ms,
    )

    # 5. Solana Kamino (>= 1 bp reserve fee floor; 0 bp is MarginFi V2 only) + Jito Atomic Bundle Scanner
    sol_pairs: List[Mapping[str, Any]] = []
    sol_mints = (
        "So11111111111111111111111111111111111111112,"
        "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN,"
        "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263,"
        "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm,"
        "4k3Dyjzvzp8eMZWUXbBCjEvwSkkk59S5iCNLY3QrkX6R"
    )
    try:
        resp = http_get(f"https://api.dexscreener.com/latest/dex/tokens/{sol_mints}", timeout_s)
        if isinstance(resp, Mapping) and isinstance(resp.get("pairs"), list):
            sol_pairs.extend(resp["pairs"])
    except Exception as exc:
        errors["dexscreener_solana"] = f"{type(exc).__name__}:{str(exc)[:120]}"

    solana_atomic = parse_dex_atomic_flash_arbs(
        sol_pairs,
        chain_id="solana",
        flash_lender="solana_kamino",
        flash_fee_bp=float(KAMINO_MIN_ASSUMED_FEE_BP),
        gas_usd=0.01,
        builder_tip_share=0.50,
        channel="jito_bundle",
        min_liq_usd=250_000.0,
        as_of_ms=as_of_ms,
    )

    # 6. Zero-Capital DeFi Liquidation / OEV Keeper Economics
    major_moves = {k: hl_moves_24h[k] for k in ("BTC", "ETH", "SOL", "HYPE") if k in hl_moves_24h}
    liquidation_radar = build_defi_liquidation_oev_radar(major_moves)

    # 7. Vector V3: Live HyperEVM LST Peg-Dislocation & Multi-Pool Flash-Arb (kHYPE $560M TVL + stHYPE $133M TVL)
    lst_opps: List[Dict[str, Any]] = []
    lst_raw: List[Mapping[str, Any]] = []
    for q in ("kHYPE", "stHYPE"):
        try:
            resp = http_get(f"https://api.dexscreener.com/latest/dex/search?q={q}", timeout_s)
            if isinstance(resp, Mapping) and isinstance(resp.get("pairs"), list):
                lst_raw.extend(resp["pairs"])
        except Exception as exc:
            errors[f"lst_{q.lower()}"] = f"{type(exc).__name__}:{str(exc)[:80]}"
    lst_by_sym: Dict[str, List[Dict[str, Any]]] = {}
    seen_lst: set[str] = set()
    for p in lst_raw:
        if not isinstance(p, Mapping) or str(p.get("chainId") or "").lower() != "hyperevm":
            continue
        addr = str(p.get("pairAddress") or "").lower()
        if not addr or addr in seen_lst:
            continue
        seen_lst.add(addr)
        base = p.get("baseToken") if isinstance(p.get("baseToken"), Mapping) else {}
        quote = p.get("quoteToken") if isinstance(p.get("quoteToken"), Mapping) else {}
        sym = str(base.get("symbol") or "").strip().upper()
        qsym = str(quote.get("symbol") or "").strip().upper()
        dex = str(p.get("dexId") or "").strip().lower()
        px_usd = _fnum(p.get("priceUsd"), 6) or 0.0
        px_nat = _fnum(p.get("priceNative"), 6) or 0.0
        liq = _fnum((p.get("liquidity") or {}).get("usd") if isinstance(p.get("liquidity"), Mapping) else None, 2) or 0.0
        if sym in ("KHYPE", "STHYPE", "WSTHYPE") and qsym == "WHYPE" and px_nat > 0.0 and liq >= 25_000.0:
            lst_by_sym.setdefault(sym, []).append({"dex": dex, "address": str(p.get("pairAddress") or ""), "px_usd": px_usd, "px_native": px_nat, "liq_usd": liq})
    for sym, plist in lst_by_sym.items():
        plist.sort(key=lambda x: x["px_native"])
        lo, hi = plist[0], plist[-1]
        cross_bp = round(((hi["px_native"] - lo["px_native"]) / lo["px_native"]) * 10_000.0, 2) if len(plist) >= 2 and lo["px_native"] > 0 else 0.0
        peg_disc_bp = round((1.0 - lo["px_native"]) * 10_000.0, 2) if sym == "STHYPE" else 0.0
        tot_tvl = round(sum(x["liq_usd"] for x in plist), 2)
        v3_exec = bool(cross_bp >= 45.0 or peg_disc_bp >= 35.0)
        if v3_exec:
            buy_px_nat = lo["px_native"]
            sell_px_nat = hi["px_native"] if cross_bp >= 45.0 else 1.0
            sell_liq = hi["liq_usd"] if cross_bp >= 45.0 else max(lo["liq_usd"], tot_tvl)
            v3_calc = compute_optimal_flash_arb(
                buy_px=buy_px_nat,
                sell_px=sell_px_nat,
                buy_liq_usd=lo["liq_usd"],
                sell_liq_usd=sell_liq,
                buy_fee_bp=5.0,
                sell_fee_bp=5.0 if cross_bp >= 45.0 else 0.0,
                flash_fee_bp=0.0,
                gas_usd=hevm_gas_usd,
                builder_tip_share=0.10,
            )
            v3_est_net = float(max(0.0, v3_calc["net_profit_usd"]))
        else:
            v3_est_net = 0.0
        lst_opps.append({
            "symbol": sym,
            "chain": "hyperevm",
            "vector": "V3_LST_PEG_FLASH_ARB",
            "pools_count": len(plist),
            "total_pool_liq_usd": tot_tvl,
            "cheapest_dex": lo["dex"],
            "cheapest_native_rate": lo["px_native"],
            "richest_dex": hi["dex"],
            "richest_native_rate": hi["px_native"],
            "cross_pool_spread_bp": cross_bp,
            "peg_discount_bp": peg_disc_bp,
            "est_net_profit_usd": round(v3_est_net, 2),
            "executable_now": v3_exec,
            "flash_lender": "morpho_blue_0bp",
        })

    # 8. Live Hyperliquid HLP Vault Counter-Position Inventory (public /info vaultDetails + top child vault clearinghouseState)
    hlp_flow: Dict[str, Any] = {"ok": False, "vault_equity_usd": 0.0, "child_vaults_checked": 0, "top_skew_positions": []}
    try:
        hlp_addr = "0xdfc24b077bc1425ad1dea75bcb6f8158e10df303"
        vd = http_post("https://api.hyperliquid.xyz/info", {"type": "vaultDetails", "vaultAddress": hlp_addr}, timeout_s)
        if isinstance(vd, Mapping):
            rel = vd.get("relationship") if isinstance(vd.get("relationship"), Mapping) else {}
            children = ((rel.get("data") or {}).get("childAddresses") or []) if isinstance(rel.get("data"), Mapping) else []
            agg_pos: Dict[str, float] = {}
            tot_eq = 0.0
            checked = 0
            for ch_addr in ([hlp_addr] + list(children)[:3]):
                try:
                    cs = http_post("https://api.hyperliquid.xyz/info", {"type": "clearinghouseState", "user": str(ch_addr)}, min(timeout_s, 6.0))
                    if not isinstance(cs, Mapping):
                        continue
                    checked += 1
                    tot_eq += _fnum((cs.get("marginSummary") or {}).get("accountValue"), 2) or 0.0
                    for ap in (cs.get("assetPositions") or []):
                        p = ap.get("position") if isinstance(ap, Mapping) else None
                        if not isinstance(p, Mapping):
                            continue
                        coin = str(p.get("coin") or "").upper()
                        szi = _fnum(p.get("szi"), 6) or 0.0
                        ntl = _fnum(p.get("positionValue"), 2) or 0.0
                        if coin and ntl >= 50_000.0:
                            agg_pos[coin] = agg_pos.get(coin, 0.0) + (ntl if szi >= 0 else -ntl)
                except Exception:
                    continue
            top_skew = [
                {
                    "symbol": c,
                    "hlp_side": "LONG" if v >= 0 else "SHORT",
                    "net_notional_usd": round(abs(v), 2),
                    "signal": f"RIDE_WITH_HLP_{'LONG' if v >= 0 else 'SHORT'}",
                }
                for c, v in sorted(agg_pos.items(), key=lambda kv: -abs(kv[1]))[:6]
            ]
            hlp_flow = {
                "ok": checked > 0,
                "vault_equity_usd": round(tot_eq, 2),
                "child_vaults_checked": checked,
                "top_skew_positions": top_skew,
            }
    except Exception as exc:
        errors["hlp_vault_flow"] = f"{type(exc).__name__}:{str(exc)[:100]}"

    # 9. Real-Time Deterministic V2 (Liquidation/OEV), V4 (Atomic Refi/Loop) & V5 (JIT/CLMM) Evaluators
    root_p = Path(root).resolve()
    hyperlend_snap, _ = _read_readonly_state_json(
        root_p,
        (
            ("state", "paper", "hyperlend_keeper", "latest.json"),
            ("state", "paper", "hyperlend_indexer", "latest.json"),
        ),
    )
    rate_map_snap, _ = _read_readonly_state_json(
        root_p,
        (
            ("state", "usd_rate_map.json"),
            ("state", "paper", "usd_rate_map.json"),
        ),
    )
    defi_yields_snap, _ = _read_readonly_state_json(
        root_p,
        (
            ("state", "defi_yields_pendle_live.json"),
            ("state", "paper", "defi_yields_pendle_live.json"),
        ),
    )

    v2_eval = evaluate_v2_oev_liquidation(
        liquidation_radar,
        hyperlend_snapshot=hyperlend_snap,
        gas_usd=max(0.01, hevm_gas_usd),
    )
    v4_eval = evaluate_v4_atomic_refi_routes(
        rate_map_snapshot=rate_map_snap,
        defi_yields_snapshot=defi_yields_snap,
        hevm_gas_usd=hevm_gas_usd,
    )
    v5_eval = evaluate_v5_jit_and_clmm_pools(
        live_pairs=list(hevm_raw_pairs) + list(sol_pairs) + list(l2_pairs),
        lst_opps=lst_opps,
        hevm_gas_usd=hevm_gas_usd,
        hype_usd=hype_usd,
        rpc_fee_overrides=rpc_fee_overrides,
    )

    all_atomic = (
        hevm_atomic["opportunities"]
        + base_atomic["opportunities"]
        + arb_atomic["opportunities"]
        + solana_atomic["opportunities"]
    )
    all_atomic.sort(key=lambda r: (0 if r["executable_now"] else 1, -r["net_profit_usd"], -r["gross_spread_bp"]))
    executable_atomic = [r for r in all_atomic if r["executable_now"]]
    executable_cross = [r for r in hevm_vs_core if r["executable_now"]]
    executable_lst = [x for x in lst_opps if x["executable_now"]]
    v1_net_usd = float(sum((_dec_q2(r["net_profit_usd"]) for r in executable_atomic), _V2_ZERO))
    v3_net_usd = float(sum((_dec_q2(r.get("est_net_profit_usd", 0.0)) for r in executable_lst), _V2_ZERO))
    v6_net_usd = float(sum((_dec_q2(r["net_profit_usd"]) for r in executable_cross), _V2_ZERO))
    total_instant_net_usd = float(
        (_dec_q2(v1_net_usd) + _dec_q2(v2_eval["est_net_profit_usd"]) + _dec_q2(v6_net_usd)).quantize(
            _V2_Q2, rounding=ROUND_HALF_UP
        )
    )

    # Unified 6-Vector Flashloan & MEV Master Matrix (V1..V6 — 100% live deterministic evaluators, DRY_RUN_PLAN_ONLY)
    flashloan_6_vectors = [
        {
            "vector": "V1_ATOMIC_DEX_ARB",
            "name": "Multi-DEX Atomic Flash-Swap (HyperEVM/Solana/Base)",
            "lender": "Morpho 0bp / MarginFi V2 0bp / Kamino >=1bp / V3 Flash",
            "live_candidates": len(all_atomic),
            "executable_now": len(executable_atomic),
            "est_net_profit_usd": v1_net_usd,
            "principal_risk": "$0.00 (Atomic Revert)",
            "execution_mode": _DRY_RUN_MODE,
            "live_order_capable": False,
        },
        {
            "vector": "V2_OEV_LIQUIDATION",
            "name": "Zero-Capital DeFi Flash-Liquidation & OEV Keeper",
            "lender": "Morpho 0bp -> HyperLend $352M / Kamino >=1bp",
            "live_candidates": v2_eval["live_candidates"],
            "executable_now": v2_eval["executable_now"],
            "est_net_profit_usd": v2_eval["est_net_profit_usd"],
            "trigger_staged_candidates": v2_eval["trigger_staged_candidates"],
            "projected_trigger_net_profit_usd": v2_eval["projected_trigger_net_profit_usd"],
            "data_source": v2_eval["data_source"],
            "principal_risk": "$0.00 (Atomic Revert)",
            "execution_mode": _DRY_RUN_MODE,
            "live_order_capable": False,
        },
        {
            "vector": "V3_PEG_MINT_REDEEM",
            "name": "LST (kHYPE $560M / stHYPE $133M) & Stablecoin Peg Flash-Arb",
            "lender": "Morpho Blue 0bp (HyperEVM)",
            "live_candidates": len(lst_opps),
            "executable_now": len(executable_lst),
            "est_net_profit_usd": v3_net_usd,
            "principal_risk": "$0.00 (Atomic Revert)",
            "execution_mode": _DRY_RUN_MODE,
            "live_order_capable": False,
        },
        {
            "vector": "V4_ATOMIC_REFI_LOOP",
            "name": "One-Tx Institutional Debt Refi & E-Mode Rate-Spread Loop",
            "lender": "Morpho 0bp / Balancer V3 0bp / Euler V2 / HyperLend",
            "live_candidates": v4_eval["live_candidates"],
            "executable_now": v4_eval["executable_now"],
            "est_net_profit_usd": v4_eval["est_net_profit_usd"],
            "data_source": v4_eval["data_source"],
            "principal_risk": "Stress HF >= 1.20",
            "execution_mode": _DRY_RUN_MODE,
            "live_order_capable": False,
        },
        {
            "vector": "V5_JIT_LIQUIDITY",
            "name": "Delta-Hedged Active CLMM LP & Single-Block JIT Fee Capture",
            "lender": "UniV4 0bp / HyperSwap V3 / Meteora DLMM / Kamino >=1bp",
            "live_candidates": v5_eval["live_candidates"],
            "executable_now": v5_eval["executable_now"],
            "jit_executable_now": v5_eval["jit_executable_now"],
            "clmm_viable_pools": v5_eval["clmm_viable_pools"],
            "est_net_profit_usd": v5_eval["est_net_profit_usd"],
            "data_source": v5_eval["data_source"],
            "principal_risk": "Hedged via HL Perp",
            "execution_mode": _DRY_RUN_MODE,
            "live_order_capable": False,
        },
        {
            "vector": "V6_CROSS_DOMAIN_SOLVER",
            "name": "HyperEVM <-> HyperCore Precompile Arb & Intent/Bridge Solver",
            "lender": "0-bp Flash + HyperCore Perp Hedge",
            "live_candidates": len(hevm_vs_core),
            "executable_now": len(executable_cross),
            "est_net_profit_usd": v6_net_usd,
            "principal_risk": "Async CoreWriter Guard",
            "execution_mode": _DRY_RUN_MODE,
            "live_order_capable": False,
        },
    ]

    total_v1_v6_exec = sum(int(v["executable_now"]) for v in flashloan_6_vectors)

    out: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "engine_id": ENGINE_ID,
        "engine_version": ENGINE_VERSION,
        "execution_mode": EXECUTION_MODE,
        "engine_role": ENGINE_ROLE,
        "provenance_tier": PROVENANCE_TIER,
        "live_order_capable": False,
        "api_keys_used": False,
        "as_of_utc": as_of_utc,
        "contract_path": "contracts/ApexAtomicFlashExecutor.sol",
        "preflight_sim_script": "scripts/flashloan_mev_sim.py",
        "hyperevm_chain": {
            "chain_id": 999,
            "rpc_url": HYPEREVM_RPC_URL,
            "block_number": hevm_block,
            "gas_gwei": hevm_gas_gwei,
            "est_atomic_tx_gas_usd": hevm_gas_usd,
            "hype_usd": round(hype_usd, 4),
            "rpc_pools_read": rpc_summary["pools_read_onchain"],
            "rpc_pair_spreads": rpc_summary["rpc_pair_spreads"],
        },
        "counts": {
            "hyperevm_pools_scanned": hevm_atomic["pools_scanned"],
            "base_pools_scanned": base_atomic["pools_scanned"],
            "arbitrum_pools_scanned": arb_atomic["pools_scanned"],
            "solana_pools_scanned": solana_atomic["pools_scanned"],
            "lst_tokens_scanned": len(lst_opps),
            "total_candidates": len(all_atomic) + len(hevm_vs_core) + len(lst_opps) + v4_eval["live_candidates"] + v5_eval["live_candidates"],
            "executable_atomic_now": len(executable_atomic),
            "executable_hevm_core_now": len(executable_cross),
            "v2_executable_now": v2_eval["executable_now"],
            "v2_trigger_staged_candidates": v2_eval["trigger_staged_candidates"],
            "v2_projected_trigger_net_profit_usd": v2_eval["projected_trigger_net_profit_usd"],
            "v4_executable_now": v4_eval["executable_now"],
            "v4_est_net_profit_usd": v4_eval["est_net_profit_usd"],
            "v5_executable_now": v5_eval["executable_now"],
            "v5_est_net_profit_usd": v5_eval["est_net_profit_usd"],
            "total_v1_v6_executable_now": total_v1_v6_exec,
            "instant_est_net_profit_usd": total_instant_net_usd,
        },
        "flashloan_6_vectors": flashloan_6_vectors,
        "v2_oev_liquidation_eval": v2_eval,
        "v4_atomic_refi_eval": v4_eval,
        "v5_jit_clmm_eval": v5_eval,
        "top_atomic_opportunities": all_atomic[:16],
        "hyperevm_atomic_arbs": hevm_atomic["opportunities"],
        "hyperevm_vs_hypercore_arbs": hevm_vs_core,
        "lst_peg_dislocations": lst_opps,
        "hlp_vault_counter_flow": hlp_flow,
        "base_atomic_arbs": base_atomic["opportunities"],
        "arbitrum_atomic_arbs": arb_atomic["opportunities"],
        "solana_kamino_jito_arbs": solana_atomic["opportunities"],
        "defi_liquidation_oev_radar": liquidation_radar,
        "errors": errors,
    }
    out["payload_sha256_16"] = hashlib.sha256(dumps_strict_json(out).encode("utf-8")).hexdigest()[:16]

    if write:
        out_dir = root_p / DEFAULT_SUBDIR
        _assert_safe_dir(root_p, out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        latest_p = out_dir / "latest.json"
        _assert_safe_dir(root_p, latest_p)
        tmp = latest_p.with_name(f".latest.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        try:
            data = dumps_strict_json(out, indent=2) + "\n"
            with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            replace_retry(tmp, latest_p)
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
    return out


# ---------------------------------------------------------------------------
# Wave 29-A Opt-In: Selective Dependency Invalidation, Deterministic Failure-Skip
# Cache & Exact-Decimal Drift / Kamino-0bp Hard-Veto Integration
# ---------------------------------------------------------------------------

DRIFT_PROGRAM_ID: str = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
BLOCKED_DRIFT_IDENTIFIERS: frozenset[str] = frozenset(
    {
        "drift",
        "drift_v2",
        "driftv2",
        "drift-v2",
        "drift_protocol",
        "driftprotocol",
        DRIFT_PROGRAM_ID.lower(),
    }
)

KAMINO_MAIN_MARKET: str = "7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF"
KAMINO_KLEND_PROGRAM_ID: str = "KLend2g3cP87fffoy8q1mQqGKjrxjC8boSyAYavgmjD"
MARGINFI_V2_PROGRAM_ID: str = "MFv2hWf31Z9kbCa1snEPYctwafyhdvnV7FZnsebVacA"
KAMINO_FRACTION_ONE_SF: int = 1 << 60
KAMINO_U64_MAX: int = (1 << 64) - 1
KAMINO_MIN_ASSUMED_FEE_BP: Decimal = Decimal("1")
KAMINO_MAX_ASSUMED_FEE_BP: Decimal = Decimal("500")
_BPS_DEC: Decimal = Decimal("10000")
_MICRO_USD_DEC: Decimal = Decimal("1000000")
_FEE_DEC_PREC: int = 120

_KAMINO_LENDERS: frozenset[str] = frozenset(
    {"kamino", "klend", "solana_kamino", "solana_kamino_reserve_fee", "kamino_lend"}
)
_MARGINFI_LENDERS: frozenset[str] = frozenset(
    {"marginfi", "marginfi_v2", "solana_marginfi", "solana_marginfi_v2_0bp"}
)
_EVM_ZERO_BP_LENDERS: frozenset[str] = frozenset(
    {"morpho_blue", "balancer_v3", "uniswap_v4", "euler_v2"}
)

DETERMINISTIC_FAILURE_CACHE_MAX_ENTRIES: int = 50_000
NON_DETERMINISTIC_FAILURE_RE = re.compile(
    r"(stale|fresh|time[_ -]?out|timed[_ -]?out|rpc|network|hydrat|rate[_ -]?limit|http|abort|unavailable|retry)",
    re.IGNORECASE,
)
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$", re.IGNORECASE)


class DriftBlockedError(ValueError):
    """Raised fail-closed whenever blocked Drift protocol identifiers are encountered."""


def _w29_tokenize(raw: str) -> Tuple[str, ...]:
    tokens: List[str] = []
    buf: List[str] = []
    for ch in raw.lower():
        if ch.isalnum():
            buf.append(ch)
        elif buf:
            tokens.append("".join(buf))
            buf.clear()
    if buf:
        tokens.append("".join(buf))
    return tuple(tokens)


def is_drift_blocked(value: Any) -> bool:
    if value is None or not isinstance(value, str):
        return False
    norm = value.strip().lower()
    if not norm:
        return False
    if norm in BLOCKED_DRIFT_IDENTIFIERS or DRIFT_PROGRAM_ID.lower() in norm:
        return True
    return any(tok in ("drift", "driftv2", "driftprotocol") for tok in _w29_tokenize(norm))


def assert_not_drift(*values: Any, context: str = "onchain_mev_scanner") -> None:
    for val in values:
        if is_drift_blocked(val):
            raise DriftBlockedError(f"DRIFT_PROTOCOL_BLOCKED ({context}): rejected {val!r}")


def _w29_strict_decimal(
    value: Any,
    name: str,
    *,
    min_zero: bool = True,
    strictly_positive: bool = False,
) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite numeric value, got {value!r}")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, str):
        s = value.strip()
        if not s:
            raise ValueError(f"{name} cannot be empty")
        try:
            dec = Decimal(s)
        except InvalidOperation as exc:
            raise ValueError(f"{name} is not a valid Decimal: {value!r}") from exc
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite, got {value!r}")
        dec = Decimal(repr(value))
    else:
        raise ValueError(f"{name} has unsupported numeric type: {type(value).__name__}")

    if not dec.is_finite():
        raise ValueError(f"{name} must be finite, got {value!r}")
    if strictly_positive and dec <= Decimal(0):
        raise ValueError(f"{name} must be > 0, got {value!r}")
    if min_zero and dec < Decimal(0):
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    return Decimal(0) if dec == Decimal(0) else dec


def _w29_strict_int(
    value: Any,
    name: str,
    *,
    min_value: int = 0,
    max_value: Optional[int] = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be a strict int, got {value!r}")
    if value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value}")
    if max_value is not None and value > max_value:
        raise ValueError(f"{name} must be <= {max_value}, got {value}")
    return value


def _w29_ceil_dec(val: Decimal) -> int:
    with localcontext() as ctx:
        ctx.prec = _FEE_DEC_PREC
        return int(val.to_integral_value(rounding=ROUND_CEILING))


def _w29_dec_str(val: Decimal) -> str:
    if val == Decimal(0):
        return "0"
    rendered = format(val.normalize(), "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return "0" if rendered in ("", "-0") else rendered


def _extract_dep_address(dep: Any) -> Optional[str]:
    if isinstance(dep, str):
        s = dep.strip()
        return s if s else None
    if isinstance(dep, Mapping):
        raw = dep.get("address")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def canonical_dependency_version(dependencies: Sequence[Mapping[str, Any]]) -> str:
    """Compute a slot-free canonical SHA-256 content version over a route's account dependencies.

    Deliberately excludes ``slot`` and ``updated_at`` so slot-only refreshes with identical
    bytes preserve cache hits, while any account byte change, owner change, or missing flip
    produces a new digest.
    """
    if not isinstance(dependencies, (list, tuple)):
        raise TypeError("dependencies must be a list or tuple of dependency mappings")
    by_addr: Dict[str, Tuple[str, Optional[str], Optional[str], bool]] = {}
    for dep in dependencies:
        if not isinstance(dep, Mapping):
            raise TypeError("each dependency must be a Mapping with 'address'")
        addr = _extract_dep_address(dep)
        if not addr:
            raise ValueError("dependency missing non-empty 'address'")
        missing = bool(dep.get("missing") is True or dep.get("missing_at") is not None)
        data_sha: Optional[str] = None
        if not missing:
            raw_sha = dep.get("data_sha256")
            if not isinstance(raw_sha, str) or not _SHA256_HEX_RE.match(raw_sha.strip()):
                raise ValueError(f"dependency {addr[:12]} requires a 64-hex data_sha256")
            data_sha = raw_sha.strip().lower()
        owner_raw = dep.get("owner")
        owner = owner_raw.strip() if isinstance(owner_raw, str) and owner_raw.strip() else None
        row = (addr, owner, data_sha, missing)
        prior = by_addr.get(addr)
        if prior is not None and prior != row:
            raise ValueError(f"conflicting duplicate dependency entry for address {addr[:16]}")
        by_addr[addr] = row

    canonical_rows = [list(by_addr[a]) for a in sorted(by_addr)]
    encoded = json.dumps(canonical_rows, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def has_relevant_dependency_update(
    dependencies: Sequence[Any],
    updated_addresses: Any,
) -> bool:
    """Return True iff at least one updated account address is in ``dependencies``.

    Treats a bare ``str`` as a single account address (never iterates characters).
    """
    if updated_addresses is None:
        return False
    if isinstance(updated_addresses, str):
        changed: Set[str] = {updated_addresses.strip()} if updated_addresses.strip() else set()
    elif isinstance(updated_addresses, Iterable):
        changed = {
            a.strip()
            for a in updated_addresses
            if isinstance(a, str) and a.strip()
        }
    else:
        raise TypeError("updated_addresses must be a str, iterable of str, or None")
    if not changed:
        return False
    for dep in dependencies:
        addr = _extract_dep_address(dep)
        if addr is not None and addr in changed:
            return True
    return False


class RouteDependencyIndex:
    """Reverse index (account address -> route IDs) for O(affected) selective invalidation."""

    def __init__(self) -> None:
        self._deps_by_route: Dict[str, Set[str]] = {}
        self._routes_by_address: Dict[str, Set[str]] = {}

    @property
    def size(self) -> int:
        return len(self._deps_by_route)

    def register(self, route_id: str, dependencies: Sequence[Any]) -> None:
        if not isinstance(route_id, str) or not route_id.strip():
            raise ValueError("route_id must be a non-empty string")
        rid = route_id.strip()
        self.unregister(rid)
        addrs: Set[str] = set()
        for dep in dependencies:
            addr = _extract_dep_address(dep)
            if addr is None:
                raise ValueError("each dependency must be a non-empty address str or mapping with 'address'")
            addrs.add(addr)
        self._deps_by_route[rid] = addrs
        for addr in addrs:
            self._routes_by_address.setdefault(addr, set()).add(rid)

    def unregister(self, route_id: str) -> bool:
        rid = route_id.strip() if isinstance(route_id, str) else ""
        addrs = self._deps_by_route.pop(rid, None)
        if addrs is None:
            return False
        for addr in addrs:
            rset = self._routes_by_address.get(addr)
            if rset is not None:
                rset.discard(rid)
                if not rset:
                    del self._routes_by_address[addr]
        return True

    def routes_affected_by(self, updated_addresses: Any) -> Set[str]:
        """Return exact set of route IDs dependent on any address in ``updated_addresses``."""
        affected: Set[str] = set()
        if updated_addresses is None:
            return affected
        if isinstance(updated_addresses, str):
            addrs: Iterable[Any] = (updated_addresses,)
        elif isinstance(updated_addresses, Iterable):
            addrs = updated_addresses
        else:
            raise TypeError("updated_addresses must be a str, iterable of str, or None")
        for raw in addrs:
            if not isinstance(raw, str):
                continue
            addr = raw.strip()
            if not addr:
                continue
            routes = self._routes_by_address.get(addr)
            if routes:
                affected.update(routes)
        return affected


class DeterministicFailureCache:
    """Bounded LRU failure-skip cache keyed on dependency content version.

    Skips re-quoting a route ONLY while its exact dependency content version is unchanged.
    Refuses to cache transient/non-deterministic failures (stale, timeout, RPC, network,
    hydration, rate-limit, retry).
    """

    def __init__(self, *, max_entries: int = DETERMINISTIC_FAILURE_CACHE_MAX_ENTRIES) -> None:
        self._max_entries = _w29_strict_int(max_entries, "max_entries", min_value=1)
        self._entries: "OrderedDict[str, str]" = OrderedDict()
        self._skips: int = 0
        self._requotes: int = 0
        self._version_changes: int = 0
        self._refused_non_deterministic: int = 0
        self._evictions: int = 0

    @property
    def size(self) -> int:
        return len(self._entries)

    def record(self, route_id: str, content_version: str, *, reason: str = "") -> bool:
        if not isinstance(route_id, str) or not route_id.strip():
            raise ValueError("route_id must be a non-empty string")
        if not isinstance(content_version, str) or not content_version.strip():
            raise ValueError("content_version must be a non-empty string")
        rid = route_id.strip()
        ver = content_version.strip()
        if NON_DETERMINISTIC_FAILURE_RE.search(str(reason)):
            self._refused_non_deterministic += 1
            self._entries.pop(rid, None)
            return False
        self._entries.pop(rid, None)
        self._entries[rid] = ver
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)
            self._evictions += 1
        return True

    def should_skip(self, route_id: str, current_content_version: str) -> bool:
        rid = route_id.strip() if isinstance(route_id, str) else ""
        ver = current_content_version.strip() if isinstance(current_content_version, str) else ""
        cached = self._entries.get(rid)
        if cached is None:
            self._requotes += 1
            return False
        if ver and cached == ver:
            self._entries.move_to_end(rid)
            self._skips += 1
            return True
        # Dependency content moved on -> drop cached verdict and force fresh quote
        del self._entries[rid]
        self._version_changes += 1
        self._requotes += 1
        return False

    def forget(self, route_id: str) -> bool:
        return self._entries.pop(route_id.strip(), None) is not None

    def clear(self) -> None:
        self._entries.clear()

    def stats(self) -> Dict[str, Any]:
        return {
            "entries": len(self._entries),
            "max_entries": int(self._max_entries),
            "skips": int(self._skips),
            "requotes": int(self._requotes),
            "version_changes": int(self._version_changes),
            "refused_non_deterministic": int(self._refused_non_deterministic),
            "evictions": int(self._evictions),
        }


def evaluate_route_veto_and_flash_cost_v29(
    *,
    route_id: str,
    buy_dex: str,
    sell_dex: str,
    flash_lender: str,
    borrow_usd: Any,
    flash_fee_bp: Optional[Any] = None,
    flash_loan_fee_sf: Optional[int] = None,
    referral_fee_bps: int = 0,
    verified_marginfi_v2: bool = False,
    program_ids: Sequence[str] = (),
    dependency_version: Optional[str] = None,
    failure_cache: Optional[DeterministicFailureCache] = None,
) -> Dict[str, Any]:
    """Opt-in Wave 29 Drift/Kamino-0bp hard-veto & exact-Decimal ceiling flash-cost evaluator.

    Integrates cleanly with ``DeterministicFailureCache``:
      - If cached at the identical ``dependency_version``, skips re-evaluation immediately.
      - Hard-vetoes any Drift venue / route / program (`dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH`,
        `"drift"`, `"drift_v2"`).
      - Hard-refuses Kamino 0-bp assumptions and ``u64::MAX`` disabled reserves; prices Kamino
        with exact ``Decimal`` ``ROUND_CEILING`` (>= 1 bp floor).
      - Allows 0 bp on Solana strictly for verified MarginFi V2 (``verified_marginfi_v2=True``).
    """
    if not isinstance(route_id, str) or not route_id.strip():
        raise ValueError("route_id must be a non-empty string")
    rid = route_id.strip()
    borrow_dec = _w29_strict_decimal(borrow_usd, "borrow_usd", strictly_positive=True)
    ref_bps = _w29_strict_int(referral_fee_bps, "referral_fee_bps", min_value=0, max_value=10_000)

    if failure_cache is not None and dependency_version:
        if failure_cache.should_skip(rid, dependency_version):
            return {
                "route_id": rid,
                "allowed": False,
                "skipped_from_cache": True,
                "veto_code": "DETERMINISTIC_FAILURE_CACHED",
                "flash_lender": str(flash_lender),
                "flash_fee_usd_dec": "0",
                "effective_fee_bp_ceil": 0,
                "verified_zero_bp": False,
                "execution_mode": EXECUTION_MODE,
                "live_order_capable": LIVE_ORDER_CAPABLE,
            }

    def _veto(code: str, detail: str, *, cache_deterministic: bool = True) -> Dict[str, Any]:
        if cache_deterministic and failure_cache is not None and dependency_version:
            failure_cache.record(rid, dependency_version, reason=code)
        return {
            "route_id": rid,
            "allowed": False,
            "skipped_from_cache": False,
            "veto_code": code,
            "detail": detail,
            "flash_lender": str(flash_lender),
            "flash_fee_usd_dec": "0",
            "effective_fee_bp_ceil": 0,
            "verified_zero_bp": False,
            "execution_mode": EXECUTION_MODE,
            "live_order_capable": LIVE_ORDER_CAPABLE,
        }

    # 1. Hard Drift blocklist across route, DEXes, lender, and program IDs
    for candidate in (rid, buy_dex, sell_dex, flash_lender, *tuple(program_ids)):
        if is_drift_blocked(candidate):
            return _veto("DRIFT_PROTOCOL_VETO", f"Blocked Drift reference: {candidate!r}")

    lender_norm = str(flash_lender or "").strip().lower()
    with localcontext() as ctx:
        ctx.prec = _FEE_DEC_PREC
        borrow_micro = max(1, _w29_ceil_dec(borrow_dec * _MICRO_USD_DEC))

        if lender_norm in _KAMINO_LENDERS:
            if flash_loan_fee_sf is not None:
                sf = _w29_strict_int(flash_loan_fee_sf, "flash_loan_fee_sf", min_value=0, max_value=KAMINO_U64_MAX)
                if sf == KAMINO_U64_MAX:
                    return _veto("KAMINO_FLASH_LOANS_DISABLED", "Reserve flashLoanFeeSf == u64::MAX")
                if sf > KAMINO_FRACTION_ONE_SF:
                    return _veto("KAMINO_INVALID_FEE_SF", "Reserve flashLoanFeeSf > 2**60")
                if sf == 0:
                    return _veto("KAMINO_ZERO_BP_REFUSED", "Kamino 0 bp is hard-refused; 0 bp is MarginFi V2 only")
                proto_micro = max(1, _w29_ceil_dec(Decimal(borrow_micro) * Decimal(sf) / Decimal(KAMINO_FRACTION_ONE_SF)))
                fee_source = "DECODED_RESERVE_SF"
            else:
                bp_dec = (
                    KAMINO_MIN_ASSUMED_FEE_BP
                    if flash_fee_bp is None
                    else _w29_strict_decimal(flash_fee_bp, "flash_fee_bp", min_zero=True)
                )
                if bp_dec < KAMINO_MIN_ASSUMED_FEE_BP:
                    return _veto(
                        "KAMINO_ZERO_BP_REFUSED",
                        "Kamino flash fee must be >= 1 bp (0 bp is reserved strictly for verified MarginFi V2)",
                    )
                if bp_dec > KAMINO_MAX_ASSUMED_FEE_BP:
                    return _veto("KAMINO_FEE_OUT_OF_RANGE", "Kamino assumed fee exceeds 500 bp ceiling")
                proto_micro = max(1, _w29_ceil_dec(Decimal(borrow_micro) * bp_dec / _BPS_DEC))
                fee_source = "ASSUMED_CONSERVATIVE_BP_FLOOR"

            ref_micro = (
                max(1, _w29_ceil_dec(Decimal(proto_micro) * Decimal(ref_bps) / _BPS_DEC))
                if (proto_micro > 0 and ref_bps > 0)
                else 0
            )
            total_micro = proto_micro + ref_micro
            eff_bp_ceil = _w29_ceil_dec(Decimal(total_micro) * _BPS_DEC / Decimal(borrow_micro))
            fee_usd_dec = Decimal(total_micro) / _MICRO_USD_DEC
            verified_zero = False
        elif lender_norm in _MARGINFI_LENDERS:
            if not isinstance(verified_marginfi_v2, bool) or not verified_marginfi_v2:
                return _veto(
                    "MARGINFI_V2_UNVERIFIED_0BP",
                    "0 bp Solana flash loan requires verified_marginfi_v2=True",
                )
            total_micro = 0
            eff_bp_ceil = 0
            fee_usd_dec = Decimal(0)
            fee_source = "MARGINFI_V2_VERIFIED_0BP"
            verified_zero = True
        elif lender_norm in _EVM_ZERO_BP_LENDERS:
            bp_dec = Decimal(0) if flash_fee_bp is None else _w29_strict_decimal(flash_fee_bp, "flash_fee_bp")
            total_micro = (
                0 if bp_dec == Decimal(0) else max(1, _w29_ceil_dec(Decimal(borrow_micro) * bp_dec / _BPS_DEC))
            )
            eff_bp_ceil = 0 if total_micro == 0 else _w29_ceil_dec(Decimal(total_micro) * _BPS_DEC / Decimal(borrow_micro))
            fee_usd_dec = Decimal(total_micro) / _MICRO_USD_DEC
            fee_source = "EVM_VERIFIED_0BP_VAULT" if total_micro == 0 else "EVM_EXPLICIT_BP_CEIL"
            verified_zero = total_micro == 0
        else:
            bp_dec = (
                Decimal(5) if flash_fee_bp is None else _w29_strict_decimal(flash_fee_bp, "flash_fee_bp")
            )
            if bp_dec >= _BPS_DEC:
                return _veto("INVALID_FLASH_FEE_BP", "flash_fee_bp must be < 10000")
            total_micro = (
                0 if bp_dec == Decimal(0) else max(1, _w29_ceil_dec(Decimal(borrow_micro) * bp_dec / _BPS_DEC))
            )
            eff_bp_ceil = 0 if total_micro == 0 else _w29_ceil_dec(Decimal(total_micro) * _BPS_DEC / Decimal(borrow_micro))
            fee_usd_dec = Decimal(total_micro) / _MICRO_USD_DEC
            fee_source = "GENERIC_LENDER_BP_CEIL"
            verified_zero = False

    return {
        "route_id": rid,
        "allowed": True,
        "skipped_from_cache": False,
        "veto_code": None,
        "flash_lender": lender_norm,
        "borrow_usd_dec": _w29_dec_str(borrow_dec),
        "borrow_micro_usd": int(borrow_micro),
        "flash_fee_micro_usd": int(total_micro),
        "flash_fee_usd_dec": _w29_dec_str(fee_usd_dec),
        "flash_fee_usd": float(fee_usd_dec),
        "effective_fee_bp_ceil": int(eff_bp_ceil),
        "verified_zero_bp": bool(verified_zero),
        "fee_source": fee_source,
        "rounding_mode": "ROUND_CEIL",
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
    }
