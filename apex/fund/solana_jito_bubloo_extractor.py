"""APEX Wave 25.3 — Sub-Second Solana Jito Atomic Bundle & Bubloo Velocity Sniper/Extractor Engine.

Formal Specification (`docs/GROUND_TRUTH.md` §0, §1, §2, §4, §6):
================================================================================
1. Strictly Read-Only / Dry-Run Bundle Builder (`EXECUTION_MODE = "PAPER_SHADOW_ONLY"`, `ENGINE_ROLE = "DRY_RUN_JITO_BUNDLE_BUILDER"`,
   `LIVE_ORDER_CAPABLE = False`, `LIVE_BROADCAST = False`, `API_KEYS_USED = False`):
   - NEVER loads Solana private keys, NEVER signs transactions, NEVER calls `sendBundle` live.
   - Probes 3 real live public endpoints:
       (a) Jito Tip Floor (`https://bundles.jito.wtf/api/v1/bundles/tip_floor`) -> exact live
           p25 / p50 / p75 / p95 / p99 landed SOL tips (zero failed-bundle burn on Jito!).
       (b) Jupiter V1 Quote Engine (`https://lite-api.jup.ag/swap/v1/quote`) -> exact executable
           multi-AMM swap quotes (post-fee, post-curve-impact `outAmount` & `routePlan`!) across
           split DEX legs (Raydium, Meteora, Whirlpool/Orca, Phoenix, Lifinity) for real round-trip
           2-leg atomic arbitrage checks (`USDC -> TOKEN -> USDC`)!
       (c) Bubloo On-Chain Solana Launches & Rug-Shield (`state/paper/bubblemap_alpha/latest.json`
           or live `bubblemap_cluster_alpha`) -> builds executable 3-tranche profit-extraction
           ladders (`+15%` take 40%, `+35%` take 35%, `-8%` Chandelier trailing stop on 25% runner,
           hard `-12%` stop loss) for clean renounced launches ONLY (`mintAuthority=null`,
           `freezeAuthority=null`).
   Flash liquidity pays the Kamino reserve flash-loan fee (exact `Decimal` ceiling rounding, never 0 bp;
   0 bp is reserved for verified MarginFi V2 native flash loans only) — see `kamino_flash_fee_raw`.
2. Strict RFC-8259 JSON (`allow_nan=False`, `-0.0 -> 0.0`) written atomically to
   `state/paper/solana_jito_extractor/latest.json`. Never writes to `state/mainnet/*`.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import ROUND_CEILING, Decimal, localcontext
import hashlib
import json
import math
import os
from pathlib import Path
import secrets
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib import parse as urlparse
from urllib import request as urlrequest

from apex.fsutil import replace_retry

SCHEMA_VERSION: str = "APEX_SOLANA_JITO_EXTRACTOR_V1"
ENGINE_ID: str = "solana_jito_bubloo_extractor"
ENGINE_VERSION: str = "25.3.1"
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
# What this engine does inside the paper/shadow tier (it never sends orders).
ENGINE_ROLE: str = "DRY_RUN_JITO_BUNDLE_BUILDER"
PROVENANCE_TIER: str = "LIVE_JUPITER_JITO_READONLY"
LIVE_ORDER_CAPABLE: bool = False
LIVE_BROADCAST: bool = False
API_KEYS_USED: bool = False
DEFAULT_SUBDIR: str = "state/paper/solana_jito_extractor"
USER_AGENT: str = "APEX-SolanaJitoExtractor/1.0"

JITO_TIP_FLOOR_URL: str = "https://bundles.jito.wtf/api/v1/bundles/tip_floor"
JUPITER_QUOTE_URL: str = "https://lite-api.jup.ag/swap/v1/quote"

# Official Jito mainnet tip distribution accounts (public protocol constants)
JITO_TIP_ACCOUNTS: Tuple[str, ...] = (
    "96gYZGLnJYVFmbjzopPSU6QiEV5fGqZNyN9nmNhvrZU5",
    "HFqU5x63VTqvQss8hp11i4wVV8bD44PvwucfZ2bU7gRe",
    "Cw8CFyM9FkoMi7K7Crf6HNQqf4uEMzpKw6QNghXLvLkY",
    "ADaUMid9yfUytqMBgopwjb2DTLSokTSzL1zt6iGPaS49",
)

# ---------------------------------------------------------------------------
# Flash-loan fee model (Wave 27 PR 1): Kamino is NOT a 0 bp venue.
#
# A Kamino Main Market flash loan pays the borrowed reserve's own `flashLoanFeeSf` (u64 fixed point,
# 60 fractional bits: fee_rate = flashLoanFeeSf / 2**60) plus a `referralFeeBps` share when a referrer
# applies. All rounding is CEILING on exact Decimal/integer raw units, so cost is never under-stated.
# 0 bp is reserved STRICTLY for verified MarginFi V2 native flash loans.
# Conservative choices (mirrors sol_jito_bot/lending_liq_scanner.mjs `computeKaminoFlashFee`):
#   * referral fee is ADDED to the protocol fee (upper bound on klend's carve-out semantics);
#   * a non-zero fee is charged at least 1 raw unit (klend minimum);
#   * `flash_loan_fee_sf == u64::MAX` is klend's "flash loans disabled" sentinel -> fail closed;
#   * with no decoded reserve value the assumed fee is KAMINO_ASSUMED_FLASH_FEE_BP and is never 0.
# ---------------------------------------------------------------------------
KAMINO_MAIN_MARKET: str = "7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF"
KAMINO_FRACTION_ONE: int = 1 << 60
KAMINO_U64_MAX: int = (1 << 64) - 1
KAMINO_ASSUMED_FLASH_FEE_BP: Decimal = Decimal(1)
FLASH_LENDER_KAMINO: str = "solana_kamino_reserve_fee"
FLASH_LENDER_MARGINFI_V2: str = "solana_marginfi_v2_0bp"
_BPS: Decimal = Decimal(10_000)
_FEE_DECIMAL_PREC: int = 120  # >> digits of the exact quotient (<= ~80), so every ceil is exact

USDC_MINT: str = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
WSOL_MINT: str = "So11111111111111111111111111111111111111112"

# High-liquidity Solana tokens checked for real 2-leg Jupiter cross-AMM atomic round-trips
SOLANA_ATOMIC_MINTS: Tuple[Tuple[str, str], ...] = (
    ("SOL", WSOL_MINT),
    ("JUP", "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN"),
    ("BONK", "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"),
    ("WIF", "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm"),
)

# Orthogonal DEX sets to test cross-AMM 2-leg atomic loops (`Leg 1 on Group A -> Leg 2 on Group B`)
DEX_LEG_PAIRS: Tuple[Tuple[str, str], ...] = (
    ("Raydium,Raydium CLMM", "Meteora,Meteora DLMM"),
    ("Meteora,Meteora DLMM", "Raydium,Raydium CLMM"),
    ("Whirlpool", "Meteora,Meteora DLMM"),
    ("Meteora,Meteora DLMM", "Whirlpool"),
)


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


def _fnum(v: Any, nd: int = 6) -> Optional[float]:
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


# ---------------------------------------------------------------------------
# Pure Parsers & Bundle / Ladder Builders
# ---------------------------------------------------------------------------
def _strict_int(value: Any, name: str, lo: int, hi: int) -> int:
    """Strict integer parse (bool / float / NaN rejected) with inclusive bounds; fail closed."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError(f"{name} must be an int or integer string, got {type(value).__name__}")
    try:
        out = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} is not an integer: {value!r}") from exc
    if out < lo or out > hi:
        raise ValueError(f"{name}={out} outside [{lo}, {hi}]")
    return out


def _ceil_decimal(value: Decimal) -> int:
    with localcontext() as ctx:
        ctx.prec = _FEE_DECIMAL_PREC
        return int(value.to_integral_value(rounding=ROUND_CEILING))


def kamino_flash_fee_raw(
    amount_raw: int,
    *,
    flash_loan_fee_sf: Optional[Any] = None,
    referral_fee_bps: Any = 0,
    assumed_fee_bp: Any = KAMINO_ASSUMED_FLASH_FEE_BP,
) -> Dict[str, Any]:
    """Exact Kamino Main Market flash-loan fee in raw units of the borrowed reserve (ceiling-rounded).

    ``flash_loan_fee_sf`` is the decoded reserve ``flashLoanFeeSf`` (u64, 2**60 scale). When it is ``None``
    the fee is the conservative ``assumed_fee_bp`` (must be >= 1 bp: Kamino is never assumed free).
    A decoded value of exactly 0 is accepted as verified on-chain fact; ``u64::MAX`` (flash loans
    disabled) raises ``ValueError``. Referral is an ADDITIVE ``referral_fee_bps`` share of the fee.
    """
    amount = _strict_int(amount_raw, "amount_raw", 1, 10**30)
    referral = _strict_int(referral_fee_bps, "referral_fee_bps", 0, 10_000)
    with localcontext() as ctx:
        ctx.prec = _FEE_DECIMAL_PREC
        if flash_loan_fee_sf is None:
            bp = Decimal(assumed_fee_bp)
            if not bp.is_finite() or bp < 1 or bp > 500:
                raise ValueError("assumed_fee_bp must be within [1, 500] (Kamino is never assumed 0 bp)")
            protocol = max(1, _ceil_decimal(Decimal(amount) * bp / _BPS))
            source = "ASSUMED_CONSERVATIVE_BP"
            sf: Optional[int] = None
        else:
            sf = _strict_int(flash_loan_fee_sf, "flash_loan_fee_sf", 0, KAMINO_U64_MAX)
            if sf == KAMINO_U64_MAX:
                raise ValueError("KAMINO_FLASH_LOANS_DISABLED: reserve flashLoanFeeSf is the u64::MAX sentinel")
            if sf == 0:
                protocol = 0
                source = "DECODED_RESERVE_ZERO"
            else:
                protocol = max(1, _ceil_decimal(Decimal(amount) * Decimal(sf) / Decimal(KAMINO_FRACTION_ONE)))
                source = "DECODED_RESERVE"
        referral_fee = 0
        if protocol > 0 and referral > 0:
            referral_fee = max(1, _ceil_decimal(Decimal(protocol) * Decimal(referral) / _BPS))
        total = protocol + referral_fee
        fee_bp_ceil = _ceil_decimal(Decimal(total) * _BPS / Decimal(amount))
    return {
        "amount_raw": amount,
        "protocol_fee_raw": protocol,
        "referral_fee_raw": referral_fee,
        "total_fee_raw": total,
        "effective_fee_bp_ceil": fee_bp_ceil,
        "source": source,
        "flash_loan_fee_sf": sf,
        "referral_fee_bps": referral,
    }


def parse_jito_tip_floor(raw_tip: Any, sol_usd: float = 70.0) -> Dict[str, Any]:
    """Parse live Jito tip_floor response into SOL, lamports, and USD landing tiers."""
    row = raw_tip[0] if isinstance(raw_tip, list) and raw_tip else (raw_tip if isinstance(raw_tip, Mapping) else {})
    if not isinstance(row, Mapping):
        return {"ok": False}
    p50_sol = _fnum(row.get("landed_tips_50th_percentile"), 9) or 0.00001
    p75_sol = _fnum(row.get("landed_tips_75th_percentile"), 9) or 0.00003
    p95_sol = _fnum(row.get("landed_tips_95th_percentile"), 9) or 0.0001
    p99_sol = _fnum(row.get("landed_tips_99th_percentile"), 9) or 0.0005
    return {
        "ok": True,
        "observed_utc": str(row.get("time") or ""),
        "sol_usd_ref": round(sol_usd, 2),
        "p50_sol": p50_sol,
        "p75_sol": p75_sol,
        "p95_sol": p95_sol,
        "p99_sol": p99_sol,
        "p75_lamports": int(round(p75_sol * 1e9)),
        "p95_lamports": int(round(p95_sol * 1e9)),
        "p50_usd": round(p50_sol * sol_usd, 5),
        "p75_usd": round(p75_sol * sol_usd, 5),
        "p95_usd": round(p95_sol * sol_usd, 5),
        "revert_burn_usd": 0.0,  # Jito atomic bundles pay $0 when dropped/reverted!
    }


def evaluate_jupiter_roundtrip_arb(
    *,
    symbol: str,
    token_mint: str,
    leg1_dexes: str,
    leg2_dexes: str,
    borrow_usdc: float,
    leg1_quote: Mapping[str, Any],
    leg2_quote: Mapping[str, Any],
    jito_tip_usd: float,
    jito_tip_lamports: int,
    base_tx_fee_usd: float = 0.0007,
    flash_lender: str = "kamino",
    kamino_reserve: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Evaluate exact post-fee, post-impact 2-leg Jupiter atomic cycle (`USDC -> TOKEN -> USDC`).

    Flash liquidity is Kamino Main Market by default and PAYS the reserve flash-loan fee
    (`kamino_flash_fee_raw`, ceiling-rounded; never 0 bp). Pass the decoded reserve as
    ``kamino_reserve={"flash_loan_fee_sf": ..., "referral_fee_bps": ..., "lending_market": ...}``;
    without it the conservative assumed fee applies. ``flash_lender="marginfi_v2"`` is the ONLY path with a
    0 bp native flash loan. Jito atomic bundle keeps the `$0` revert burn.
    """
    if flash_lender == "kamino":
        reserve = dict(kamino_reserve) if kamino_reserve is not None else {}
        market = reserve.get("lending_market")
        if market is not None and str(market) != KAMINO_MAIN_MARKET:
            raise ValueError("UNVERIFIED_KAMINO_MARKET: reserve is not the Kamino Main Market")
        fee = kamino_flash_fee_raw(
            int(round(borrow_usdc * 1_000_000)),
            flash_loan_fee_sf=reserve.get("flash_loan_fee_sf"),
            referral_fee_bps=reserve.get("referral_fee_bps", 0),
        )
        lender_label = FLASH_LENDER_KAMINO
    elif flash_lender == "marginfi_v2":
        fee = {
            "total_fee_raw": 0,
            "effective_fee_bp_ceil": 0,
            "source": "MARGINFI_V2_NATIVE_0BP",
        }
        lender_label = FLASH_LENDER_MARGINFI_V2
    else:
        raise ValueError(f"unknown flash_lender: {flash_lender!r}")

    in_raw = int(round(borrow_usdc * 1_000_000))
    flash_fee_raw = int(fee["total_fee_raw"])
    flash_fee_usd = float(Decimal(flash_fee_raw) / Decimal(1_000_000))
    mid_out_raw = int(leg1_quote.get("outAmount") or 0)
    end_usdc_raw = int(leg2_quote.get("outAmount") or 0)
    end_usdc = end_usdc_raw / 1_000_000.0
    gross_profit_usd = end_usdc - borrow_usdc
    # Surplus after the flash-loan fee is what the tip auction and net P&L actually see.
    surplus_usd = gross_profit_usd - flash_fee_usd
    # Competitive Jito dynamic tip = max(p95 floor, 40% of positive surplus)
    dynamic_tip_usd = max(jito_tip_usd, max(0.0, surplus_usd - base_tx_fee_usd) * 0.40) if surplus_usd > base_tx_fee_usd else jito_tip_usd
    net_profit_usd = surplus_usd - base_tx_fee_usd - dynamic_tip_usd
    spread_bp = ((end_usdc - borrow_usdc) / max(1.0, borrow_usdc)) * 10_000.0
    executable = bool(mid_out_raw > 0 and net_profit_usd >= 0.25)

    return {
        "id": f"JUP_JITO_{symbol}_{leg1_dexes.split(',')[0][:6]}_{leg2_dexes.split(',')[0][:6]}",
        "symbol": symbol,
        "token_mint": token_mint,
        "flash_lender": lender_label,
        "flash_fee_source": fee["source"],
        "flash_fee_raw": flash_fee_raw,
        "flash_fee_usd": round(flash_fee_usd, 6),
        "flash_fee_bp_ceil": int(fee["effective_fee_bp_ceil"]),
        "leg1_dexes": leg1_dexes,
        "leg2_dexes": leg2_dexes,
        "borrow_usdc": round(borrow_usdc, 2),
        "mid_token_raw": mid_out_raw,
        "end_usdc": round(end_usdc, 4),
        "gross_roundtrip_bp": round(spread_bp, 2),
        "gross_profit_usd": round(gross_profit_usd, 4),
        "jito_tip_usd": round(dynamic_tip_usd, 4),
        "jito_tip_lamports": int(jito_tip_lamports),
        "base_tx_fee_usd": round(base_tx_fee_usd, 5),
        "net_profit_usd": round(net_profit_usd, 4),
        "executable_now": executable,
        "jito_bundle_spec": {
            "dry_run_only": True,
            "tip_account": JITO_TIP_ACCOUNTS[0],
            "kamino_flash_borrow_usdc_raw": in_raw,
            "flash_fee_usdc_raw": flash_fee_raw,
            "min_repay_plus_profit_usdc_raw": in_raw + flash_fee_raw + int(max(250_000, round(max(0.0, net_profit_usd) * 500_000))),
            "revert_burn_usd": 0.0,
        },
        "provenance": PROVENANCE_TIER,
    }


def build_bubloo_velocity_extraction_ladders(
    bubblemap_data: Mapping[str, Any],
    *,
    max_ticket_usd: float = 2_500.0,
    jito_tip_lamports: int = 50_000,
) -> List[Dict[str, Any]]:
    """Convert clean Bubloo Solana launches into 3-tranche automated profit-extraction ladders."""
    targets = bubblemap_data.get("extraction_targets") if isinstance(bubblemap_data, Mapping) else []
    if not isinstance(targets, list):
        return []
    ladders: List[Dict[str, Any]] = []
    for t in targets:
        if not isinstance(t, Mapping):
            continue
        if t.get("mint_authority_active") or t.get("freeze_authority_active"):
            continue
        sig = str(t.get("signal") or "")
        if sig != "LAUNCH_VELOCITY_EXTRACTION":
            continue
        px = float(t.get("price_usd") or 0.0)
        liq = float(t.get("liquidity_usd") or 0.0)
        if px <= 0.0 or liq < 15_000.0:
            continue
        # Cap ticket at 4% of pool liquidity so entry/exit slippage stays <= 80bp
        entry_usd = round(min(max_ticket_usd, liq * 0.04), 2)
        ladders.append({
            "mint": str(t.get("mint") or ""),
            "symbol": str(t.get("symbol") or ""),
            "dex": str(t.get("dex") or ""),
            "entry_px_usd": px,
            "entry_notional_usd": entry_usd,
            "liquidity_usd": round(liq, 2),
            "vol_liq_ratio": float(t.get("vol_liq_ratio") or 0.0),
            "cabal_risk_score": float(t.get("cabal_risk_score") or 0.0),
            "jito_tip_lamports": int(jito_tip_lamports),
            "tranches": [
                {"stage": "TP1_QUICK_CASH", "sell_pct": 40, "target_px_usd": round(px * 1.15, 10), "gain_pct": 15.0},
                {"stage": "TP2_CORE_HARVEST", "sell_pct": 35, "target_px_usd": round(px * 1.35, 10), "gain_pct": 35.0},
                {"stage": "TP3_CHANDELIER_RUNNER", "sell_pct": 25, "trail_from_peak_pct": -8.0, "be_lock_after_tp1": True},
            ],
            "hard_stop_px_usd": round(px * 0.88, 10),
            "hard_stop_pct": -12.0,
            "expected_rr_if_tp2": 2.04,
            "dry_run_only": True,
        })
    return ladders[:8]


def run_solana_jito_extractor_scan(
    root: Path,
    *,
    borrow_usdc: float = 2_000.0,
    write: bool = True,
    live: bool = False,
    timeout_s: float = 8.0,
    http_get: Callable[[str, float], Any] = _http_get_json,
    kamino_reserve: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Run live read-only Jito tip-floor + Jupiter 2-leg cross-AMM atomic arb + Bubloo extraction ladder scan."""
    if live:
        raise PermissionError("CONSTITUTIONAL_GUARD: solana_jito_bubloo_extractor is DRY_RUN (LIVE_BROADCAST=False).")

    now_dt = datetime.now(timezone.utc)
    as_of_utc = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    errors: Dict[str, str] = {}

    # 1. Estimate SOL/USD price from Jupiter (1 SOL -> USDC)
    sol_usd = 70.0
    try:
        sol_q = http_get(
            f"{JUPITER_QUOTE_URL}?inputMint={WSOL_MINT}&outputMint={USDC_MINT}&amount=1000000000&slippageBps=10",
            timeout_s,
        )
        if isinstance(sol_q, Mapping) and int(sol_q.get("outAmount") or 0) > 0:
            sol_usd = round(int(sol_q["outAmount"]) / 1_000_000.0, 2)
    except Exception as exc:
        errors["jup_sol_px"] = f"{type(exc).__name__}:{str(exc)[:100]}"

    # 2. Live Jito tip floor
    jito_tip = {"ok": False, "p75_usd": 0.002, "p95_usd": 0.005, "p75_lamports": 30_000, "p95_lamports": 75_000, "revert_burn_usd": 0.0}
    try:
        raw_tip = http_get(JITO_TIP_FLOOR_URL, timeout_s)
        jito_tip = parse_jito_tip_floor(raw_tip, sol_usd=sol_usd)
    except Exception as exc:
        errors["jito_tip_floor"] = f"{type(exc).__name__}:{str(exc)[:100]}"

    # 3. Live Jupiter 2-leg cross-AMM atomic round-trip quotes (`USDC -> TOKEN -> USDC`)
    atomic_cycles: List[Dict[str, Any]] = []
    in_usdc_raw = int(round(borrow_usdc * 1_000_000))
    for sym, mint in SOLANA_ATOMIC_MINTS[:3]:
        for d1, d2 in DEX_LEG_PAIRS[:2]:
            try:
                q1_url = (
                    f"{JUPITER_QUOTE_URL}?inputMint={USDC_MINT}&outputMint={mint}"
                    f"&amount={in_usdc_raw}&slippageBps=5&dexes={urlparse.quote(d1)}"
                )
                q1 = http_get(q1_url, timeout_s)
                mid_raw = int((q1 or {}).get("outAmount") or 0)
                if mid_raw <= 0:
                    continue
                q2_url = (
                    f"{JUPITER_QUOTE_URL}?inputMint={mint}&outputMint={USDC_MINT}"
                    f"&amount={mid_raw}&slippageBps=5&dexes={urlparse.quote(d2)}"
                )
                q2 = http_get(q2_url, timeout_s)
                if not isinstance(q2, Mapping) or int(q2.get("outAmount") or 0) <= 0:
                    continue
                cyc = evaluate_jupiter_roundtrip_arb(
                    symbol=sym,
                    token_mint=mint,
                    leg1_dexes=d1,
                    leg2_dexes=d2,
                    borrow_usdc=borrow_usdc,
                    leg1_quote=q1,
                    leg2_quote=q2,
                    jito_tip_usd=float(jito_tip.get("p95_usd") or 0.005),
                    jito_tip_lamports=int(jito_tip.get("p95_lamports") or 75_000),
                    kamino_reserve=kamino_reserve,
                )
                atomic_cycles.append(cyc)
            except Exception as exc:
                errors[f"jup_{sym}_{d1[:4]}"] = f"{type(exc).__name__}:{str(exc)[:80]}"

    atomic_cycles.sort(key=lambda r: (0 if r["executable_now"] else 1, -r["net_profit_usd"], -r["gross_roundtrip_bp"]))

    # 4. Build Bubloo 3-tranche launch extraction ladders from on-disk latest Bubloo scan
    root_p = Path(root).resolve()
    bm_path = root_p / "state" / "paper" / "bubblemap_alpha" / "latest.json"
    bm_data: Dict[str, Any] = {}
    if bm_path.is_file():
        try:
            bm_data = json.loads(bm_path.read_text(encoding="utf-8"))
        except Exception:
            bm_data = {}
    ladders = build_bubloo_velocity_extraction_ladders(
        bm_data,
        jito_tip_lamports=int(jito_tip.get("p95_lamports") or 75_000),
    )

    executable_cycles = [c for c in atomic_cycles if c["executable_now"]]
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
        "flash_fee_model": {
            "lender": FLASH_LENDER_KAMINO,
            "kamino_main_market": KAMINO_MAIN_MARKET,
            "reserve_decoded": kamino_reserve is not None and kamino_reserve.get("flash_loan_fee_sf") is not None,
            "assumed_fee_bp_when_undecoded": str(KAMINO_ASSUMED_FLASH_FEE_BP),
            "rounding": "CEILING",
            "zero_bp_reserved_for": "marginfi_v2_native_flash_loan",
        },
        "sol_usd": sol_usd,
        "jito_tip_floor": jito_tip,
        "counts": {
            "jupiter_cycles_quoted": len(atomic_cycles),
            "executable_atomic_bundles": len(executable_cycles),
            "bubloo_extraction_ladders": len(ladders),
            "instant_jito_net_profit_usd": round(sum(c["net_profit_usd"] for c in executable_cycles), 4),
        },
        "jupiter_atomic_cycles": atomic_cycles,
        "bubloo_extraction_ladders": ladders,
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
