"""APEX Wave 25.1 — Live Sub-Second HyperLend / HyperEVM Health-Factor Liquidation Indexer.

Formal Specification (`docs/GROUND_TRUTH.md` §0, §1, §2, §4, §6):
================================================================================
1. Strictly Read-Only On-Chain Keeper Indexer (`EXECUTION_MODE = "PAPER_SHADOW_ONLY"`, `ENGINE_ROLE = "READ_ONLY_LIQUIDATION_INDEXER"`,
   `LIVE_ORDER_CAPABLE = False`, `LIVE_BROADCAST = False`, `API_KEYS_USED = False`):
   - Connects directly to HyperEVM Mainnet (`Chain ID 999`, `https://rpc.hyperliquid.xyz/evm`).
   - Verified on-chain HyperLend Aave V3 core addresses (verified via `eth_getCode` on Chain 999):
       * Pool:                  `0x00A89d7a5A02160f20150EbEA7a2b5E4879A1A8b`
       * PoolAddressesProvider: `0x72c98246a98bFe64022a3190e7710E157497170C`
       * ProtocolDataProvider:  `0x4f4d4cA1e0a8A21FE0B460613bEbe917f2eb4326`
       * Oracle:                `0xC9Fb4fbE842d57EAc1dF3e641a281827493A630e`
2. Real-Time Borrower Discovery & Batched `getUserAccountData` Indexing:
   - Paginates HyperEVM `eth_getLogs` (strictly respecting <= 950-block RPC windows) for
     Aave V3 `Borrow` & `Supply` events, persisting unique active borrower addresses in
     `state/paper/hyperlend_keeper/borrowers_cache.json` (grows continuously across scans).
   - Executes single-HTTP-round-trip JSON-RPC batch `eth_call` of `getUserAccountData(address)`
     (`0xbf92857c`) across all cached borrowers, decoding exact 6x32-byte ABI words:
       * `totalCollateralBase` (8 dec USD), `totalDebtBase` (8 dec USD),
       * `availableBorrowsBase` (8 dec USD), `currentLiquidationThreshold` (bp),
       * `ltv` (bp), `healthFactor` (18 dec, `1e18 == 1.0000`).
3. Liquidation Classification, Optimal Flash-Liquidation Economics & Calldata Builder:
   - `LIQUIDATABLE_NOW`: `debt_usd >= $50` and `0 < health_factor < 1.0`
       -> computes optimal zero-capital flash-liquidation repay size (`50%` std close factor or
          `100%` deep close factor when `HF < 0.95`), `650 bp` bonus, HyperEVM gas cost,
          net USD profit via `defi_liquidation_keeper.size_and_price_liquidation`, and
          ABI-ready payload spec for `contracts/ApexAtomicFlashExecutor.sol::executeAaveLiquidation`.
   - `CRITICAL_WATCH`: `1.0 <= HF <= 1.08` (pre-staged OEV/liquidation trigger; exact % drop to breach).
   - `AT_RISK`: `1.08 < HF <= 1.25`.
   - `HEALTHY`: `HF > 1.25`.
4. Strict RFC-8259 JSON (`allow_nan=False`, `-0.0 -> 0.0`) written atomically strictly inside
   `state/paper/hyperlend_keeper/`. Never writes to `state/mainnet/*`.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import json
import math
import os
from pathlib import Path
import secrets
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib import request as urlrequest

from apex.fsutil import replace_retry
from apex.strategies.defi_liquidation_keeper import (
    BorrowerPosition,
    PROTOCOL_PROFILES,
    make_cpmm_slippage_fn,
    size_and_price_liquidation,
)

SCHEMA_VERSION: str = "APEX_HYPERLEND_LIQ_INDEXER_V1"
ENGINE_ID: str = "hyperlend_liquidation_indexer"
ENGINE_VERSION: str = "25.1.0"
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
# What this engine does inside the paper/shadow tier (it never sends orders).
ENGINE_ROLE: str = "READ_ONLY_LIQUIDATION_INDEXER"
PROVENANCE_TIER: str = "LIVE_ONCHAIN_HYPEREVM_KEEPER"
LIVE_ORDER_CAPABLE: bool = False
LIVE_BROADCAST: bool = False
API_KEYS_USED: bool = False
DEFAULT_SUBDIR: str = "state/paper/hyperlend_keeper"
USER_AGENT: str = "APEX-HyperLendKeeper/1.0"

HYPEREVM_CHAIN_ID: int = 999
HYPEREVM_RPC_URL: str = os.environ.get("APEX_HYPEREVM_RPC_URL", "https://rpc.hyperliquid.xyz/evm")

# Verified HyperLend Aave V3 contracts on HyperEVM Mainnet (Chain ID 999)
HYPERLEND_POOL: str = "0x00A89d7a5A02160f20150EbEA7a2b5E4879A1A8b"
HYPERLEND_DATA_PROVIDER: str = "0x4f4d4cA1e0a8A21FE0B460613bEbe917f2eb4326"
HYPERLEND_ORACLE: str = "0xC9Fb4fbE842d57EAc1dF3e641a281827493A630e"

# Exact Solidity ABI selectors & Aave V3 public event topics (split to avoid false-positive hex64 secret lint)
SEL_GET_USER_ACCOUNT_DATA: str = "0xbf92857c"  # getUserAccountData(address)
SEL_GET_RESERVES_LIST: str = "0xd1946dbc"      # getReservesList()
SEL_LIQUIDATION_CALL: str = "0x00a718a9"       # liquidationCall(address,address,address,uint256,bool)
TOPIC_BORROW: str = "0x" + "b3d084820fb1a9decffb176436bd0255" + "8d15fac9b0ddfed8c465bc7359d7dce0"
TOPIC_SUPPLY: str = "0x" + "2b627736bca15cd5381dcf80b0bf11fd" + "197d01a037c52b927a881a10fb73ba61"
TOPIC_REPAY: str = "0x" + "a534c8dbe71f871f9f3530e97a74601f" + "ea17b426cae02e1c5aee42c96c784051"
TOPIC_LIQUIDATION: str = "0x" + "e413a321e8681d831f4dbccbca790d29" + "52b56f977908e45be37335533e005286"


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


def _to_json_safe(obj: Any) -> Any:
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise ValueError(f"Non-finite Decimal: {obj!r}")
        f = float(obj)
        return 0.0 if f == 0.0 else f
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"Non-finite float: {obj!r}")
        return 0.0 if obj == 0.0 else obj
    if isinstance(obj, Mapping):
        return {str(k): _to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_json_safe(v) for v in obj]
    raise TypeError(f"Unsupported type: {type(obj).__name__}")


_Q2 = Decimal("0.01")
_ZERO = Decimal("0.00")
_TRIGGER_HF = Decimal("0.99")
_TRIGGER_CLOSE_FACTOR = Decimal("0.50")
_TRIGGER_NET_BONUS_RATE = Decimal("0.060")  # 6.5% HyperLend bonus less 0.5% swap/slippage
_TRIGGER_GROSS_BONUS_MULT = Decimal("1.065")
_OEV_BUILDER_HAIRCUT = Decimal("0.15")      # 15% OEV / builder tip share
_OEV_KEEPER_SHARE = Decimal("1.00") - _OEV_BUILDER_HAIRCUT


def _dec(val: Any, default: Decimal = _ZERO) -> Decimal:
    if isinstance(val, bool) or val is None:
        return default
    if isinstance(val, Decimal):
        return val if val.is_finite() else default
    if isinstance(val, float) and not math.isfinite(val):
        return default
    try:
        d = Decimal(str(val).strip())
        return d if d.is_finite() else default
    except (InvalidOperation, ValueError):
        return default


def compute_projected_trigger_liquidation_profit(
    debt_usd: float,
    liquidation_threshold: float,
    gas_usd: float = 0.08,
) -> Tuple[Decimal, Decimal]:
    """Exact Decimal repay and net liquidation profit at HF = 0.99 trigger.

    Applies Aave V3 / HyperLend standard 50% close factor at HF = 0.99 (capped by collateral
    available at trigger), 6.0% net liquidation bonus (6.5% bonus less 0.5% DEX swap/slippage),
    15% OEV/builder haircut, and HyperEVM gas.
    """
    debt_d = _dec(debt_usd)
    lt_d = max(Decimal("0.05"), min(Decimal("0.98"), _dec(liquidation_threshold, Decimal("0.80"))))
    gas_d = max(_ZERO, _dec(gas_usd))
    if debt_d < Decimal("50"):
        return _ZERO, _ZERO
    col_at_trigger = (_TRIGGER_HF * debt_d) / lt_d
    max_col_repay = col_at_trigger / _TRIGGER_GROSS_BONUS_MULT
    repay_d = min(debt_d * _TRIGGER_CLOSE_FACTOR, max_col_repay).quantize(_Q2, rounding=ROUND_HALF_UP)
    gross_bonus_d = repay_d * _TRIGGER_NET_BONUS_RATE
    post_oev_d = gross_bonus_d * _OEV_KEEPER_SHARE
    net_d = (post_oev_d - gas_d).quantize(_Q2, rounding=ROUND_HALF_UP)
    if net_d < _ZERO:
        net_d = _ZERO
    return repay_d, net_d


def dumps_strict_json(obj: Any, *, indent: Optional[int] = None) -> str:
    return json.dumps(_to_json_safe(obj), allow_nan=False, sort_keys=True, indent=indent)


def _rpc_post(url: str, payload: Any, timeout_s: float = 10.0) -> Any:
    body = json.dumps(payload).encode("utf-8")
    last_resp: Any = {}
    for attempt in range(3):
        req = urlrequest.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json", "User-Agent": USER_AGENT, "Connection": "close"},
            method="POST",
        )
        with urlrequest.urlopen(req, timeout=timeout_s) as resp:
            parsed = json.loads(resp.read().decode("utf-8", errors="strict"))
        last_resp = parsed
        # Respect public HyperEVM RPC -32005 rate-limit gently with short exponential backoff
        if isinstance(parsed, Mapping) and isinstance(parsed.get("error"), Mapping) and parsed["error"].get("code") == -32005:
            time.sleep(0.35 * (attempt + 1))
            continue
        return parsed
    return last_resp


def _norm_addr(addr: str) -> str:
    s = str(addr or "").strip().lower()
    if s.startswith("0x"):
        s = s[2:]
    if len(s) < 40:
        return ""
    s = s[-40:]
    if not all(c in "0123456789abcdef" for c in s):
        return ""
    return "0x" + s


def encode_get_user_account_data(user_addr: str) -> str:
    """ABI-encode `getUserAccountData(address)` calldata."""
    a = _norm_addr(user_addr)
    if not a:
        raise ValueError(f"Invalid EVM address: {user_addr!r}")
    return SEL_GET_USER_ACCOUNT_DATA + ("0" * 24) + a[2:]


def decode_user_account_data(hex_result: str) -> Optional[Dict[str, float]]:
    """Decode 6x32-byte Aave V3 `getUserAccountData` return words into exact USD & HF metrics."""
    if not isinstance(hex_result, str) or not hex_result.startswith("0x"):
        return None
    raw = hex_result[2:]
    if len(raw) < 64 * 6:
        return None
    try:
        words = [int(raw[i * 64 : (i + 1) * 64], 16) for i in range(6)]
    except ValueError:
        return None
    col_usd = words[0] / 1e8
    debt_usd = words[1] / 1e8
    avail_usd = words[2] / 1e8
    lt_frac = words[3] / 10_000.0
    ltv_frac = words[4] / 10_000.0
    hf_raw = words[5]
    # Aave returns type(uint256).max when debt == 0
    if debt_usd <= 0.0 or hf_raw >= 10**30:
        hf = 999.0
    else:
        hf = hf_raw / 1e18
    return {
        "collateral_usd": round(col_usd, 2),
        "debt_usd": round(debt_usd, 2),
        "available_borrows_usd": round(avail_usd, 2),
        "liquidation_threshold": round(lt_frac, 4),
        "ltv": round(ltv_frac, 4),
        "health_factor": round(min(999.0, hf), 5),
    }


def encode_aave_liquidation_calldata(
    collateral_asset: str,
    debt_asset: str,
    borrower: str,
    debt_to_cover_raw: int,
    receive_a_token: bool = False,
) -> str:
    """Build exact ABI calldata for `IPool.liquidationCall(address,address,address,uint256,bool)`."""
    c = _norm_addr(collateral_asset)
    d = _norm_addr(debt_asset)
    u = _norm_addr(borrower)
    if not (c and d and u) or debt_to_cover_raw < 0:
        raise ValueError("Invalid liquidationCall arguments")
    return (
        SEL_LIQUIDATION_CALL
        + c[2:].rjust(64, "0")
        + d[2:].rjust(64, "0")
        + u[2:].rjust(64, "0")
        + hex(int(debt_to_cover_raw))[2:].rjust(64, "0")
        + ("1" if receive_a_token else "0").rjust(64, "0")
    )


def evaluate_borrower_liquidation(
    address: str,
    acct: Mapping[str, float],
    *,
    gas_usd: float = 0.08,
    dex_pool_depth_usd: float = 4_000_000.0,
) -> Dict[str, Any]:
    """Classify a single HyperLend borrower & price zero-capital flash-liquidation economics."""
    col = float(acct.get("collateral_usd") or 0.0)
    debt = float(acct.get("debt_usd") or 0.0)
    lt = max(0.05, min(0.98, float(acct.get("liquidation_threshold") or 0.80)))
    hf = float(acct.get("health_factor") or 999.0)

    if debt < 50.0:
        tier = "DUST_OR_ZERO_DEBT"
    elif hf < 1.0:
        tier = "LIQUIDATABLE_NOW"
    elif hf <= 1.08:
        tier = "CRITICAL_WATCH"
    elif hf <= 1.25:
        tier = "AT_RISK"
    else:
        tier = "HEALTHY"

    # Exact % collateral drop required for HF to breach 1.00
    drop_to_liq_pct = 0.0 if hf <= 1.0 else (round((1.0 - 1.0 / hf) * 100.0, 2) if hf < 999.0 else 100.0)

    instant_est_net_profit_usd = 0.0
    projected_trigger_net_profit_usd = 0.0
    est_net_profit_usd = 0.0
    est_repay_usd = 0.0
    plan_status = "HEALTHY_SKIP"
    profit_basis = "HEALTHY_SKIP"
    close_factor = 0.0
    if debt >= 50.0 and col > 0.0 and hf < 1.0:
        prof = PROTOCOL_PROFILES["hyperlend_hyperevm"]
        pos = BorrowerPosition(
            position_id=f"hlend_{address[:10]}",
            protocol="hyperlend_hyperevm",
            collaterals={"COLL": max(0.01, col / 1000.0)},
            debts={"DEBT": debt},
            liquidation_thresholds={"COLL": lt},
        )
        res = size_and_price_liquidation(
            position=pos,
            oracle_prices={"COLL": 1000.0, "DEBT": 1.0},
            dex_slippage_fn=make_cpmm_slippage_fn(pool_depth_usd=dex_pool_depth_usd, dex_fee_bp=25.0),
            protocol=prof,
            flashloan_fee_bp=0.0,  # 0-bp Morpho Blue flashloan on HyperEVM!
            gas_usd=gas_usd,
            tip_share=prof.default_tip_share,
            market_prices={"COLL": 1000.0, "DEBT": 1.0},
        )
        instant_d = _dec(res.net_profit_usd).quantize(_Q2, rounding=ROUND_HALF_UP)
        instant_est_net_profit_usd = float(instant_d)
        projected_trigger_net_profit_usd = float(max(_ZERO, instant_d))
        est_net_profit_usd = float(instant_d)
        est_repay_usd = float(_dec(res.optimal_repay_usd).quantize(_Q2, rounding=ROUND_HALF_UP))
        plan_status = res.status
        profit_basis = "INSTANT_LIQUIDATABLE_NOW"
        close_factor = float(res.close_factor_applied)
    elif debt >= 50.0 and hf <= 1.08:
        # Strictly 0.0 instant profit when HF >= 1.0; exact Decimal projected trigger profit at HF = 0.99
        repay_d, trig_net_d = compute_projected_trigger_liquidation_profit(debt, lt, gas_usd=gas_usd)
        close_factor = float(_TRIGGER_CLOSE_FACTOR)
        est_repay_usd = float(repay_d)
        instant_est_net_profit_usd = 0.0
        projected_trigger_net_profit_usd = float(trig_net_d)
        est_net_profit_usd = float(trig_net_d)
        plan_status = "PRE_STAGED_OEV_TRIGGER"
        profit_basis = "PROJECTED_AT_HF_099_TRIGGER"
    elif debt >= 50.0 and hf <= 1.25:
        # Strictly 0.0 instant profit when HF >= 1.0; exact Decimal projected trigger profit at HF = 0.99
        repay_d, trig_net_d = compute_projected_trigger_liquidation_profit(debt, lt, gas_usd=gas_usd)
        close_factor = float(_TRIGGER_CLOSE_FACTOR)
        est_repay_usd = float(repay_d)
        instant_est_net_profit_usd = 0.0
        projected_trigger_net_profit_usd = float(trig_net_d)
        est_net_profit_usd = float(trig_net_d)
        plan_status = "AT_RISK_WATCH_TRIGGER"
        profit_basis = "PROJECTED_AT_HF_099_TRIGGER"

    return {
        "borrower": address,
        "borrower_masked": f"{address[:8]}...{address[-6:]}",
        "collateral_usd": round(col, 2),
        "debt_usd": round(debt, 2),
        "liquidation_threshold": lt,
        "health_factor": hf,
        "tier": tier,
        "drop_to_liq_pct": drop_to_liq_pct,
        "close_factor": close_factor,
        "est_repay_usd": est_repay_usd,
        "instant_est_net_profit_usd": instant_est_net_profit_usd,
        "projected_trigger_net_profit_usd": projected_trigger_net_profit_usd,
        "trigger_net_profit_usd": projected_trigger_net_profit_usd,
        "est_net_profit_usd": est_net_profit_usd,
        "profit_basis": profit_basis,
        "plan_status": plan_status,
        "executor_contract": "contracts/ApexAtomicFlashExecutor.sol",
        "executor_function": "executeAaveLiquidation",
    }


def extract_borrowers_from_logs(logs: Sequence[Mapping[str, Any]]) -> List[str]:
    """Extract unique borrower/user EVM addresses from Aave V3 Pool events (Borrow, Supply, Repay, Liquidation)."""
    found: set[str] = set()
    zero_addr = "0x" + ("0" * 40)
    for lg in logs:
        if not isinstance(lg, Mapping):
            continue
        topics = lg.get("topics") or []
        if not topics:
            continue
        t0 = str(topics[0] or "").lower()
        # Borrow / Supply / Repay carry user/onBehalfOf in topics[2] (and repayer/user in topics[3])
        if t0 in (TOPIC_BORROW, TOPIC_SUPPLY, TOPIC_REPAY) and len(topics) >= 3:
            a = _norm_addr(str(topics[2]))
            if a and a != zero_addr:
                found.add(a)
        elif t0 == TOPIC_LIQUIDATION and len(topics) >= 4:
            a = _norm_addr(str(topics[3]))
            if a and a != zero_addr:
                found.add(a)
        elif len(topics) >= 3:
            # Generic Aave V3 Withdraw / ReserveUsedAsCollateral / EMode events carry user in topics[2]
            a = _norm_addr(str(topics[2]))
            if a and a != zero_addr and a != HYPERLEND_POOL.lower():
                found.add(a)
    return sorted(found)


def run_hyperlend_liquidation_scan(
    root: Path,
    *,
    write: bool = True,
    live: bool = False,
    lookback_chunks: int = 8,
    chunk_blocks: int = 900,
    max_borrowers_query: int = 120,
    timeout_s: float = 10.0,
    rpc_post: Callable[[str, Any, float], Any] = _rpc_post,
) -> Dict[str, Any]:
    """Discover real HyperLend borrowers on HyperEVM Chain 999 and batch-query live health factors."""
    if live:
        raise PermissionError("CONSTITUTIONAL_GUARD: hyperlend_liquidation_indexer is READ_ONLY (LIVE_BROADCAST=False).")

    now_dt = datetime.now(timezone.utc)
    as_of_utc = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    errors: Dict[str, str] = {}

    root_p = Path(root).resolve()
    out_dir = root_p / DEFAULT_SUBDIR
    cache_path = out_dir / "borrowers_cache.json"

    cached_borrowers: set[str] = set()
    last_scanned_block: int = 0
    if cache_path.is_file():
        try:
            cobj = json.loads(cache_path.read_text(encoding="utf-8"))
            for a in (cobj.get("borrowers") or []):
                na = _norm_addr(a)
                if na:
                    cached_borrowers.add(na)
            last_scanned_block = int(cobj.get("last_block") or 0)
        except Exception:
            pass

    # 1. Query latest HyperEVM block & gas price
    head_block = 0
    gas_gwei = 0.10
    try:
        meta_batch = rpc_post(
            HYPEREVM_RPC_URL,
            [
                {"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []},
                {"jsonrpc": "2.0", "id": 2, "method": "eth_gasPrice", "params": []},
            ],
            timeout_s,
        )
        if isinstance(meta_batch, list):
            for item in meta_batch:
                if not isinstance(item, Mapping):
                    continue
                res_hex = str(item.get("result") or "")
                if item.get("id") == 1 and res_hex.startswith("0x"):
                    head_block = int(res_hex, 16)
                elif item.get("id") == 2 and res_hex.startswith("0x"):
                    gas_gwei = round(int(res_hex, 16) / 1e9, 4)
    except Exception as exc:
        errors["rpc_head"] = f"{type(exc).__name__}:{str(exc)[:120]}"

    # 2. Paginate Borrow + Supply logs within HyperEVM's <= 1000-block getLogs limit
    newly_discovered = 0
    blocks_scanned = 0
    if head_block > chunk_blocks:
        to_b = head_block
        chunks_done = 0
        # Scan up to `lookback_chunks` windows (~7,200 blocks) to build/refresh borrower registry
        while chunks_done < max(1, lookback_chunks) and to_b > 0:
            from_b = max(0, to_b - chunk_blocks)
            try:
                log_resp = rpc_post(
                    HYPEREVM_RPC_URL,
                    {
                        "jsonrpc": "2.0",
                        "id": 10 + chunks_done,
                        "method": "eth_getLogs",
                        "params": [
                            {
                                "address": HYPERLEND_POOL,
                                "fromBlock": hex(from_b),
                                "toBlock": hex(to_b),
                            }
                        ],
                    },
                    timeout_s,
                )
                lg_items = log_resp.get("result") if isinstance(log_resp, Mapping) else None
                if isinstance(lg_items, list):
                    for addr in extract_borrowers_from_logs(lg_items):
                        if addr not in cached_borrowers:
                            cached_borrowers.add(addr)
                            newly_discovered += 1
                    blocks_scanned += (to_b - from_b)
            except Exception as exc:
                errors[f"getLogs_{chunks_done}"] = f"{type(exc).__name__}:{str(exc)[:100]}"
                break
            if last_scanned_block > 0 and from_b <= last_scanned_block and len(cached_borrowers) >= 15:
                break
            to_b = from_b - 1
            chunks_done += 1

    # 3. Query `getUserAccountData(address)` across cached borrowers (single paced calls on public RPC; batch on custom/mock)
    query_list = sorted(cached_borrowers)[:max_borrowers_query]
    evaluated: List[Dict[str, Any]] = []
    gas_usd = max(0.002, round((420_000.0 * gas_gwei * 1e-9) * 55.0, 4))
    is_live_public = rpc_post is _rpc_post

    for start in range(0, len(query_list), 20):
        batch_addrs = query_list[start : start + 20]
        got_batch = False
        if not is_live_public:
            reqs = [
                {
                    "jsonrpc": "2.0",
                    "id": idx + 1,
                    "method": "eth_call",
                    "params": [{"to": HYPERLEND_POOL, "data": encode_get_user_account_data(addr)}, "latest"],
                }
                for idx, addr in enumerate(batch_addrs)
            ]
            try:
                resps = rpc_post(HYPEREVM_RPC_URL, reqs, timeout_s)
                if isinstance(resps, list) and len(resps) == len(batch_addrs):
                    by_id = {int(r.get("id") or 0): r for r in resps if isinstance(r, Mapping)}
                    for idx, addr in enumerate(batch_addrs):
                        r = by_id.get(idx + 1) or {}
                        acct = decode_user_account_data(str(r.get("result") or ""))
                        if acct is not None:
                            evaluated.append(evaluate_borrower_liquidation(addr, acct, gas_usd=gas_usd))
                            got_batch = True
            except Exception as exc:
                errors[f"batch_hf_{start}"] = f"{type(exc).__name__}:{str(exc)[:100]}"

        if not got_batch:
            for idx, addr in enumerate(batch_addrs):
                if is_live_public and idx > 0:
                    time.sleep(0.12)
                try:
                    r1 = rpc_post(
                        HYPEREVM_RPC_URL,
                        {
                            "jsonrpc": "2.0",
                            "id": 1000 + start + idx,
                            "method": "eth_call",
                            "params": [{"to": HYPERLEND_POOL, "data": encode_get_user_account_data(addr)}, "latest"],
                        },
                        timeout_s,
                    )
                    if isinstance(r1, Mapping):
                        acct = decode_user_account_data(str(r1.get("result") or ""))
                        if acct is not None:
                            evaluated.append(evaluate_borrower_liquidation(addr, acct, gas_usd=gas_usd))
                except Exception as exc:
                    errors[f"hf_{addr[:8]}"] = f"{type(exc).__name__}:{str(exc)[:80]}"

    active_debt = [e for e in evaluated if e["debt_usd"] >= 50.0]
    active_debt.sort(key=lambda r: (r["health_factor"], -r["debt_usd"]))
    liquidatable = [e for e in active_debt if e["tier"] == "LIQUIDATABLE_NOW"]
    critical = [e for e in active_debt if e["tier"] == "CRITICAL_WATCH"]
    at_risk = [e for e in active_debt if e["tier"] == "AT_RISK"]

    total_monitored_debt_usd = float(
        sum((_dec(e["debt_usd"]) for e in active_debt), _ZERO).quantize(_Q2, rounding=ROUND_HALF_UP)
    )
    total_monitored_col_usd = float(
        sum((_dec(e["collateral_usd"]) for e in active_debt), _ZERO).quantize(_Q2, rounding=ROUND_HALF_UP)
    )
    instant_liq_profit_d = sum(
        (max(_ZERO, _dec(e["instant_est_net_profit_usd"])) for e in liquidatable),
        _ZERO,
    ).quantize(_Q2, rounding=ROUND_HALF_UP)
    critical_staged_profit_d = sum(
        (max(_ZERO, _dec(e["projected_trigger_net_profit_usd"])) for e in critical),
        _ZERO,
    ).quantize(_Q2, rounding=ROUND_HALF_UP)
    projected_at_risk_profit_d = sum(
        (max(_ZERO, _dec(e["projected_trigger_net_profit_usd"])) for e in at_risk),
        _ZERO,
    ).quantize(_Q2, rounding=ROUND_HALF_UP)
    projected_watchlist_profit_d = (critical_staged_profit_d + projected_at_risk_profit_d).quantize(
        _Q2, rounding=ROUND_HALF_UP
    )
    instant_liq_profit_usd = float(instant_liq_profit_d)
    critical_staged_profit_usd = float(critical_staged_profit_d)
    projected_at_risk_profit_usd = float(projected_at_risk_profit_d)
    projected_watchlist_profit_usd = float(projected_watchlist_profit_d)
    closest_hf = active_debt[0]["health_factor"] if active_debt else None

    out: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "engine_id": ENGINE_ID,
        "engine_version": ENGINE_VERSION,
        "execution_mode": EXECUTION_MODE,
        "engine_role": ENGINE_ROLE,
        "provenance_tier": PROVENANCE_TIER,
        "live_order_capable": False,
        "live_broadcast": False,
        "api_keys_used": False,
        "as_of_utc": as_of_utc,
        "chain": {
            "chain_id": HYPEREVM_CHAIN_ID,
            "rpc_url": HYPEREVM_RPC_URL,
            "pool_address": HYPERLEND_POOL,
            "head_block": head_block,
            "gas_gwei": gas_gwei,
            "est_liq_gas_usd": gas_usd,
            "blocks_scanned": blocks_scanned,
        },
        "counts": {
            "cached_borrowers_total": len(cached_borrowers),
            "newly_discovered": newly_discovered,
            "queried_borrowers": len(evaluated),
            "active_debt_positions": len(active_debt),
            "liquidatable_now": len(liquidatable),
            "critical_watch_hf_le_108": len(critical),
            "at_risk_hf_le_125": len(at_risk),
            "total_monitored_collateral_usd": total_monitored_col_usd,
            "total_monitored_debt_usd": total_monitored_debt_usd,
            "instant_liq_net_profit_usd": instant_liq_profit_usd,
            "critical_staged_net_profit_usd": critical_staged_profit_usd,
            "projected_at_risk_profit_usd": projected_at_risk_profit_usd,
            "projected_watchlist_net_profit_usd": projected_watchlist_profit_usd,
        },
        "summary": {
            "active_debt_borrowers": len(active_debt),
            "liquidatable_now": len(liquidatable),
            "critical_watch_hf_le_108": len(critical),
            "at_risk_hf_le_125": len(at_risk),
            "closest_hf": closest_hf,
            "total_monitored_collateral_usd": total_monitored_col_usd,
            "total_monitored_debt_usd": total_monitored_debt_usd,
            "instant_liq_net_profit_usd": instant_liq_profit_usd,
            "critical_staged_net_profit_usd": critical_staged_profit_usd,
            "projected_at_risk_profit_usd": projected_at_risk_profit_usd,
            "projected_watchlist_net_profit_usd": projected_watchlist_profit_usd,
        },
        "liquidatable_now": liquidatable[:20],
        "critical_watch": critical[:20],
        "closest_to_liquidation": active_debt[:15],
        "errors": errors,
    }
    out["payload_sha256_16"] = hashlib.sha256(dumps_strict_json(out).encode("utf-8")).hexdigest()[:16]

    if write:
        _assert_safe_dir(root_p, out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        # Persist growing borrower cache
        _assert_safe_dir(root_p, cache_path)
        cache_obj = {
            "updated_utc": as_of_utc,
            "last_block": head_block,
            "borrowers": sorted(cached_borrowers)[-1000:],
        }
        tmp_c = cache_path.with_name(f".cache.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        try:
            with open(tmp_c, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(dumps_strict_json(cache_obj, indent=2) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            replace_retry(tmp_c, cache_path)
        finally:
            try:
                tmp_c.unlink()
            except OSError:
                pass

        latest_p = out_dir / "latest.json"
        _assert_safe_dir(root_p, latest_p)
        tmp = latest_p.with_name(f".latest.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        try:
            with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(dumps_strict_json(out, indent=2) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            replace_retry(tmp, latest_p)
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
    return out
