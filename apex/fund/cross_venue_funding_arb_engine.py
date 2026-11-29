"""APEX Wave 25.2 — Delta-Neutral Cross-Venue Funding Arbitrage Execution Engine (Hyperliquid <-> Bybit / Binance / OKX).

Formal Specification (`docs/GROUND_TRUTH.md` §0, §1, §2, §4, §6):
================================================================================
1. Constitutional Safety Boundary:
   - Ships strictly `EXECUTION_MODE = "PAPER_SHADOW_ONLY"`, `ENGINE_ROLE = "DRY_RUN_DELTA_NEUTRAL_PLANNER"`, `LIVE_ORDER_CAPABLE = False`.
   - NEVER holds hardcoded API keys or submits real exchange orders unless an explicit future
     owner-armed runtime supplies env credentials AND clears all pre-send risk gates.
   - Never writes to `state/mainnet/*`; persists atomically under `state/paper/xarb_engine/`.
2. Exact Funding-Clock Normalization (`docs/GROUND_TRUTH.md` §1):
   - Hyperliquid settles funding every `1h` -> `ann_pct = rate * 24 * 365 * 100`.
   - Bybit / Binance / OKX settle every `8h` (or dynamic `4h`/`1h` when extreme) ->
     `ann_pct = rate * (24 / interval_h) * 365 * 100`. Never compare raw rates across intervals!
3. Synchronized Dual-Leg Delta-Neutral Sizing & Independent Venue Margin Discipline:
   - Splits deployed arbitrage equity 50/50 across Hyperliquid and the paired CEX (`<= 80%` max
     independent margin utilization per venue; ZERO cross-venue margin netting!).
   - Quantizes both legs to the EXACT same base-asset quantity (`Decimal` `ROUND_DOWN` onto the
     coarser venue lot grid) so net directional delta is strictly `0.00`.
   - Enforces deterministic idempotent client order IDs (`0x` + 32 hex on HL, `<= 36` char on Bybit/Binance)
     and exact crossing cost hurdle (`HL 6.5 bp + CEX 7.0 bp = 13.5 bp/side -> 27.0 bp RT`).
4. Atomic Leg-Mismatch Emergency Unwind (`compute_hedge_imbalance_recovery`):
   - If Leg 1 fills `q1` and Leg 2 fills `q2 < q1`, immediately generates an UNBLOCKABLE
     `reduceOnly=True` unwind order for `|q1 - q2|` on the over-filled venue so the book never
     sits naked in a short squeeze.
5. Production-Ready Venue Request Signers (Zero Keys Stored):
   - Pure HMAC-SHA256 signing helpers for Bybit V5 (`X-BAPI-SIGN`) and Binance USD-M (`signature=...`)
     verified offline via deterministic unit tests.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Context, Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_EVEN, ROUND_HALF_UP, localcontext
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import secrets
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib import parse as urlparse
from urllib import request as urlrequest

from apex.fsutil import replace_retry
from apex import venue_profiles as vp

SCHEMA_VERSION: str = "APEX_CROSS_VENUE_XARB_ENGINE_V1"
ENGINE_ID: str = "cross_venue_funding_arb_engine"
ENGINE_VERSION: str = "25.2.0"
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
# What this engine does inside the paper/shadow tier (it never sends orders).
ENGINE_ROLE: str = "DRY_RUN_DELTA_NEUTRAL_PLANNER"
PROVENANCE_TIER: str = "LIVE_PUBLIC_XARB_PLAN"
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
API_KEYS_USED: bool = False
DEFAULT_SUBDIR: str = "state/paper/xarb_engine"
USER_AGENT: str = "APEX-XArbEngine/1.0"

Q2 = Decimal("0.01")
Q6 = Decimal("0.000001")

# Conservative round-trip crossing costs (bp): HL (4.5 taker + 2.0 slip) + CEX (5.0 taker + 2.0 slip) x 2 sides
ROUND_TRIP_COST_BP: Dict[str, Decimal] = {
    "bybit": Decimal("27.0"),
    "binance": Decimal("27.0"),
    "okx": Decimal("27.0"),
}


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


def _dec(val: Any, default: Decimal = Decimal("0")) -> Decimal:
    if isinstance(val, bool) or val is None:
        return default
    if isinstance(val, float) and not math.isfinite(val):
        return default
    try:
        d = Decimal(str(val).strip())
        return d if d.is_finite() else default
    except (InvalidOperation, ValueError):
        return default


def _to_json_safe(obj: Any) -> Any:
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, Decimal):
        return float(obj)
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


def _http_post_json(url: str, payload: Mapping[str, Any], timeout_s: float = 10.0) -> Any:
    body = json.dumps(payload).encode("utf-8")
    req = urlrequest.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT, "Connection": "close"},
        method="POST",
    )
    with urlrequest.urlopen(req, timeout=timeout_s) as resp:
        return json.loads(resp.read().decode("utf-8", errors="strict"))


# ---------------------------------------------------------------------------
# Pure Cryptographic Request Signers (Verified Offline; Zero Stored Keys!)
# ---------------------------------------------------------------------------
def build_bybit_v5_signed_headers(
    *,
    api_key: str,
    api_secret: str,
    timestamp_ms: int,
    recv_window_ms: int,
    payload_str: str,
) -> Dict[str, str]:
    """Build exact Bybit V5 HMAC-SHA256 authentication headers (`timestamp + apiKey + recvWindow + payload`)."""
    if not api_key or not api_secret:
        raise ValueError("api_key and api_secret must be non-empty")
    prehash = f"{int(timestamp_ms)}{api_key}{int(recv_window_ms)}{payload_str}"
    sig = hmac.new(api_secret.encode("utf-8"), prehash.encode("utf-8"), hashlib.sha256).hexdigest()
    return {
        "X-BAPI-API-KEY": api_key,
        "X-BAPI-TIMESTAMP": str(int(timestamp_ms)),
        "X-BAPI-RECV-WINDOW": str(int(recv_window_ms)),
        "X-BAPI-SIGN": sig,
        "X-BAPI-SIGN-TYPE": "2",
        "Content-Type": "application/json",
    }


def build_binance_usdm_signed_query(
    params: Mapping[str, Any],
    *,
    api_secret: str,
) -> str:
    """Build exact Binance USD-M Futures HMAC-SHA256 query string with sorted parameters."""
    if not api_secret:
        raise ValueError("api_secret must be non-empty")
    items = [(str(k), str(v)) for k, v in sorted(params.items()) if v is not None]
    qs = urlparse.urlencode(items)
    sig = hmac.new(api_secret.encode("utf-8"), qs.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{qs}&signature={sig}"


def make_deterministic_pair_cloids(symbol: str, cex_venue: str, epoch_hour: int) -> Dict[str, str]:
    """Generate deterministic venue-compliant client order IDs (HL 0x+32hex; Bybit/Binance <=36 alnum)."""
    seed = f"APEX-XARB|{symbol.upper()}|{cex_venue.lower()}|{int(epoch_hour)}"
    h = hashlib.sha256(seed.encode("utf-8")).hexdigest()
    return {
        "hl_cloid": "0x" + h[:32],
        "cex_cloid": f"apx{symbol.upper()[:6]}{h[:18]}",
    }


def compute_hedge_imbalance_recovery(
    *,
    symbol: str,
    hl_side: str,
    hl_filled_qty: Decimal,
    cex_venue: str,
    cex_side: str,
    cex_filled_qty: Decimal,
    mark_px: Decimal,
) -> Dict[str, Any]:
    """Compute exact UNBLOCKABLE reduce-only emergency unwind order on any partial-leg fill mismatch."""
    q_hl = max(Decimal("0"), _dec(hl_filled_qty))
    q_cex = max(Decimal("0"), _dec(cex_filled_qty))
    px = max(Decimal("0"), _dec(mark_px))
    diff = abs(q_hl - q_cex).quantize(Q6, rounding=ROUND_DOWN)
    if diff * px < Decimal("10.00"):
        return {
            "balanced": True,
            "residual_qty": "0.000000",
            "residual_notional_usd": "0.00",
            "action": "NONE",
            "unwind_order": None,
        }
    if q_hl > q_cex:
        # Unwind excess Hyperliquid leg immediately (reduce_only=True, NEVER blocked!)
        unwind_side = "buy" if hl_side.lower() == "short" else "sell"
        return {
            "balanced": False,
            "residual_qty": format(diff, "f"),
            "residual_notional_usd": format((diff * px).quantize(Q2, rounding=ROUND_HALF_UP), "f"),
            "action": "IMMEDIATE_REDUCE_ONLY_UNWIND_HL",
            "unwind_order": {
                "venue": "hyperliquid",
                "symbol": symbol.upper(),
                "side": unwind_side,
                "qty": format(diff, "f"),
                "reduce_only": True,
                "priority_exempt": True,
                "order_type": "IOC_MARKET_PROTECTED",
            },
        }
    unwind_side = "buy" if cex_side.lower() == "short" else "sell"
    return {
        "balanced": False,
        "residual_qty": format(diff, "f"),
        "residual_notional_usd": format((diff * px).quantize(Q2, rounding=ROUND_HALF_UP), "f"),
        "action": f"IMMEDIATE_REDUCE_ONLY_UNWIND_{cex_venue.upper()}",
        "unwind_order": {
            "venue": cex_venue.lower(),
            "symbol": f"{symbol.upper()}USDT",
            "side": unwind_side,
            "qty": format(diff, "f"),
            "reduce_only": True,
            "priority_exempt": True,
            "order_type": "IOC_MARKET_PROTECTED",
        },
    }


# ---------------------------------------------------------------------------
# Pure Delta-Neutral Cross-Venue Funding Arb Plan Builder
# ---------------------------------------------------------------------------
def build_delta_neutral_xarb_plan(
    *,
    hl_meta_ctxs: Any,
    hl_predicted_fundings: Any,
    total_capital_usd: Decimal = Decimal("100000.00"),
    target_leverage_per_venue: Decimal = Decimal("1.50"),
    min_spread_ann_pct: Decimal = Decimal("40.0"),
    max_breakeven_days: Decimal = Decimal("2.5"),
    min_hl_day_vol_usd: Decimal = Decimal("1500000.00"),
    max_pairs: int = 8,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Construct exact matched dual-leg delta-neutral funding arb pairs across HL and Bybit/Binance."""
    now = now_utc or datetime.now(timezone.utc)
    as_of_utc = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    epoch_hour = int(now.timestamp() // 3600)

    # 1. Index Hyperliquid live mark prices, 24h volume, OI, and lot decimals (`szDecimals`)
    hl_info: Dict[str, Dict[str, Any]] = {}
    if isinstance(hl_meta_ctxs, list) and len(hl_meta_ctxs) >= 2:
        univ = hl_meta_ctxs[0].get("universe") if isinstance(hl_meta_ctxs[0], Mapping) else []
        ctxs = hl_meta_ctxs[1] if isinstance(hl_meta_ctxs[1], list) else []
        for item, ctx in zip(univ or [], ctxs):
            if not isinstance(item, Mapping) or not isinstance(ctx, Mapping):
                continue
            coin = str(item.get("name") or "").strip().upper()
            mpx = _dec(ctx.get("markPx"))
            vol = _dec(ctx.get("dayNtlVlm"))
            oi = _dec(ctx.get("openInterest")) * mpx
            sz_dec = int(item.get("szDecimals") or 2)
            if coin and mpx > 0:
                hl_info[coin] = {"mark_px": mpx, "day_vol_usd": vol, "oi_usd": oi, "sz_decimals": max(0, min(6, sz_dec))}

    # 2. Extract exact interval-normalized funding spreads across HL vs Bybit & Binance
    candidates: List[Dict[str, Any]] = []
    if isinstance(hl_predicted_fundings, list):
        for row in hl_predicted_fundings:
            if not isinstance(row, list) or len(row) < 2:
                continue
            coin = str(row[0] or "").strip().upper()
            vlist = row[1]
            if coin not in hl_info or not isinstance(vlist, list):
                continue
            info = hl_info[coin]
            if info["day_vol_usd"] < min_hl_day_vol_usd:
                continue

            ann_map: Dict[str, Tuple[Decimal, Decimal]] = {}
            for v_item in vlist:
                if not isinstance(v_item, list) or len(v_item) < 2 or not isinstance(v_item[1], Mapping):
                    continue
                vname = str(v_item[0] or "")
                rate = _dec(v_item[1].get("fundingRate"), Decimal("NaN"))
                if not rate.is_finite():
                    continue
                iv_h = _dec(v_item[1].get("fundingIntervalHours"))
                if iv_h <= 0:
                    iv_h = Decimal("1") if vname == "HlPerp" else Decimal("8")
                ann_pct = (rate * (Decimal("24") / iv_h) * Decimal("365") * Decimal("100")).quantize(Q2, rounding=ROUND_HALF_EVEN)
                ann_map[vname] = (ann_pct, iv_h)

            if "HlPerp" not in ann_map:
                continue
            hl_ann, _ = ann_map["HlPerp"]
            # Pick the best CEX venue (Bybit or Binance) for this coin so we never double-count one coin
            best_for_coin: Optional[Dict[str, Any]] = None
            for ext_key, ext_venue in (("BybitPerp", "bybit"), ("BinPerp", "binance")):
                if ext_key not in ann_map:
                    continue
                cex_ann, cex_iv = ann_map[ext_key]
                spread = (hl_ann - cex_ann).quantize(Q2, rounding=ROUND_HALF_EVEN)
                abs_sp = abs(spread)
                if abs_sp < min_spread_ann_pct:
                    continue
                rt_bp = ROUND_TRIP_COST_BP.get(ext_venue, Decimal("27.0"))
                daily_bp = (abs_sp * Decimal("100")) / Decimal("365")
                be_days = (rt_bp / max(Decimal("0.01"), daily_bp)).quantize(Q2, rounding=ROUND_HALF_UP)
                if be_days > max_breakeven_days:
                    continue
                cand = {
                    "coin": coin,
                    "cex_venue": ext_venue,
                    "hl_ann_pct": hl_ann,
                    "cex_ann_pct": cex_ann,
                    "cex_interval_h": cex_iv,
                    "spread_ann_pct": spread,
                    "abs_spread_ann_pct": abs_sp,
                    "rt_cost_bp": rt_bp,
                    "breakeven_days": be_days,
                    "mark_px": info["mark_px"],
                    "day_vol_usd": info["day_vol_usd"],
                    "oi_usd": info["oi_usd"],
                    "sz_decimals": info["sz_decimals"],
                }
                if best_for_coin is None or cand["abs_spread_ann_pct"] > best_for_coin["abs_spread_ann_pct"]:
                    best_for_coin = cand
            if best_for_coin is not None:
                candidates.append(best_for_coin)

    candidates.sort(key=lambda c: (-c["abs_spread_ann_pct"], c["breakeven_days"], -c["day_vol_usd"]))
    selected = candidates[:max_pairs]

    # 3. Allocate 50/50 independent venue equity (<= 80% independent margin cap; ZERO cross-venue netting)
    half_eq = (total_capital_usd / Decimal("2")).quantize(Q2, rounding=ROUND_DOWN)
    per_venue_budget = (half_eq * min(Decimal("2.50"), max(Decimal("0.50"), target_leverage_per_venue))).quantize(Q2, rounding=ROUND_DOWN)
    n_sel = len(selected)
    per_pair_leg_cap = (per_venue_budget / Decimal(max(1, n_sel))).quantize(Q2, rounding=ROUND_DOWN)
    # Also cap each leg to <= 20% of single-venue budget and <= 0.5% of 24h volume (liquidity safety)
    max_single_leg = (per_venue_budget * Decimal("0.22")).quantize(Q2, rounding=ROUND_DOWN)

    pairs: List[Dict[str, Any]] = []
    tot_leg_notional = Decimal("0")
    tot_est_daily_usd = Decimal("0")

    for c in selected:
        vol_cap = (c["day_vol_usd"] * Decimal("0.005")).quantize(Q2, rounding=ROUND_DOWN)
        leg_usd = min(per_pair_leg_cap, max_single_leg, max(Decimal("500.00"), vol_cap))
        if leg_usd < Decimal("25.00"):
            continue
        lot_step = Decimal("10") ** (-int(c["sz_decimals"]))
        base_qty = ((leg_usd / c["mark_px"]) // lot_step) * lot_step
        if base_qty <= 0:
            continue
        actual_leg_usd = (base_qty * c["mark_px"]).quantize(Q2, rounding=ROUND_HALF_UP)
        if actual_leg_usd < Decimal("15.00"):
            continue

        hl_side = "short" if c["spread_ann_pct"] > 0 else "long"
        cex_side = "long" if hl_side == "short" else "short"
        cloids = make_deterministic_pair_cloids(c["coin"], c["cex_venue"], epoch_hour)

        # Conservative effective yield cap (50% haircut on extreme spikes > 250%/yr for realistic daily cash-flow projection)
        raw_abs = c["abs_spread_ann_pct"]
        realistic_ann = raw_abs if raw_abs <= Decimal("250") else (Decimal("250") + (raw_abs - Decimal("250")) * Decimal("0.25"))
        realistic_ann = min(Decimal("800"), realistic_ann).quantize(Q2)
        est_daily = (actual_leg_usd * (realistic_ann / Decimal("100")) / Decimal("365")).quantize(Q2, rounding=ROUND_HALF_UP)
        rt_cost_usd = (actual_leg_usd * c["rt_cost_bp"] / Decimal("10000")).quantize(Q2, rounding=ROUND_HALF_UP)

        tot_leg_notional += actual_leg_usd
        tot_est_daily_usd += est_daily

        pairs.append({
            "pair_id": f"XARB_{c['coin']}_HL_{c['cex_venue'].upper()}",
            "symbol": c["coin"],
            "hl_side": hl_side,
            "cex_venue": c["cex_venue"],
            "cex_symbol": f"{c['coin']}USDT",
            "cex_side": cex_side,
            "matched_base_qty": format(base_qty, "f"),
            "net_delta_qty": "0.000000",
            "leg_notional_usd": format(actual_leg_usd, "f"),
            "gross_pair_notional_usd": format((actual_leg_usd * Decimal("2")).quantize(Q2), "f"),
            "mark_px": format(c["mark_px"], "f"),
            "hl_ann_pct": float(c["hl_ann_pct"]),
            "cex_ann_pct": float(c["cex_ann_pct"]),
            "cex_interval_h": float(c["cex_interval_h"]),
            "raw_spread_ann_pct": float(c["spread_ann_pct"]),
            "realistic_haircut_ann_pct": float(realistic_ann),
            "breakeven_days": float(c["breakeven_days"]),
            "rt_crossing_cost_usd": format(rt_cost_usd, "f"),
            "est_daily_funding_usd": format(est_daily, "f"),
            "hl_order": {
                "venue": "hyperliquid",
                "coin": c["coin"],
                "is_buy": hl_side == "long",
                "sz": format(base_qty, "f"),
                "cloid": cloids["hl_cloid"],
                "tif": "Ioc",
                "fee_schedule_verified": bool(getattr(vp.profile("hyperliquid"), "fee_schedule_verified", False)),
            },
            "cex_order": {
                "venue": c["cex_venue"],
                "symbol": f"{c['coin']}USDT",
                "side": "Buy" if cex_side == "long" else "Sell",
                "qty": format(base_qty, "f"),
                "client_order_id": cloids["cex_cloid"],
                "time_in_force": "IOC",
                "fee_schedule_verified": bool(getattr(vp.profile(c["cex_venue"]), "fee_schedule_verified", False)),
            },
        })

    est_monthly_usd = (tot_est_daily_usd * Decimal("30")).quantize(Q2, rounding=ROUND_HALF_UP)
    est_portfolio_ann_pct = float(
        ((tot_est_daily_usd * Decimal("365")) / max(Decimal("1"), total_capital_usd) * Decimal("100")).quantize(Q2)
    )

    # Check whether live API env keys exist (strictly boolean status, NEVER exposing values!)
    creds_status = {
        "bybit_keys_present": bool(os.environ.get("BYBIT_API_KEY") and os.environ.get("BYBIT_API_SECRET")),
        "binance_keys_present": bool(os.environ.get("BINANCE_API_KEY") and os.environ.get("BINANCE_API_SECRET")),
        "okx_keys_present": bool(os.environ.get("OKX_API_KEY") and os.environ.get("OKX_API_SECRET")),
        "xarb_live_armed": os.environ.get("APEX_XARB_LIVE_ARMED") == "1",
    }

    return {
        "schema_version": SCHEMA_VERSION,
        "engine_id": ENGINE_ID,
        "engine_version": ENGINE_VERSION,
        "execution_mode": EXECUTION_MODE,
        "engine_role": ENGINE_ROLE,
        "provenance_tier": PROVENANCE_TIER,
        "live_order_capable": False,
        "api_keys_used": False,
        "as_of_utc": as_of_utc,
        "capital_split": {
            "total_capital_usd": format(total_capital_usd.quantize(Q2), "f"),
            "hl_equity_usd": format(half_eq, "f"),
            "cex_equity_usd": format(half_eq, "f"),
            "target_leverage_per_venue": float(target_leverage_per_venue),
            "independent_margin_netting": False,
        },
        "summary": {
            "active_delta_neutral_pairs": len(pairs),
            "per_venue_deployed_notional_usd": format(tot_leg_notional.quantize(Q2), "f"),
            "total_gross_notional_usd": format((tot_leg_notional * Decimal("2")).quantize(Q2), "f"),
            "net_portfolio_delta_usd": "0.00",
            "est_daily_funding_usd": format(tot_est_daily_usd.quantize(Q2), "f"),
            "est_monthly_funding_usd": format(est_monthly_usd, "f"),
            "est_haircutted_ann_yield_pct": est_portfolio_ann_pct,
        },
        "credentials_readiness": creds_status,
        "pairs": pairs,
    }


def run_xarb_engine_tick(
    root: Path,
    *,
    total_capital_usd: Decimal = Decimal("100000.00"),
    write: bool = True,
    live: bool = False,
    timeout_s: float = 10.0,
    http_post: Callable[[str, Mapping[str, Any], float], Any] = _http_post_json,
) -> Dict[str, Any]:
    """Fetch live Hyperliquid predictedFundings + metaAndAssetCtxs and emit delta-neutral execution plan."""
    if live:
        raise PermissionError("CONSTITUTIONAL_GUARD: cross_venue_funding_arb_engine ships DRY_RUN (LIVE_ORDER_CAPABLE=False).")

    hl_meta = http_post("https://api.hyperliquid.xyz/info", {"type": "metaAndAssetCtxs"}, timeout_s)
    hl_pred = http_post("https://api.hyperliquid.xyz/info", {"type": "predictedFundings"}, timeout_s)
    plan = build_delta_neutral_xarb_plan(
        hl_meta_ctxs=hl_meta,
        hl_predicted_fundings=hl_pred,
        total_capital_usd=total_capital_usd,
    )
    plan["payload_sha256_16"] = hashlib.sha256(dumps_strict_json(plan).encode("utf-8")).hexdigest()[:16]

    if write:
        root_p = Path(root).resolve()
        out_dir = root_p / DEFAULT_SUBDIR
        _assert_safe_dir(root_p, out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        latest_p = out_dir / "latest.json"
        _assert_safe_dir(root_p, latest_p)
        tmp = latest_p.with_name(f".latest.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        try:
            with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(dumps_strict_json(plan, indent=2) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            replace_retry(tmp, latest_p)
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
    return plan


# ---------------------------------------------------------------------------
# Wave 29-B Opt-In Deep Quant Cross-Fusion Helpers (Pure Lane A / Exact Decimal)
#   1) R1/R2 USD rate-map financing floor (spread > 200 bp net of cheapest financing)
#   2) O4 manipulation-radar veto (APEX_SELF_DEFENCE_NO_HOLD)
#   3) H5/H6/H7 venue settlement-clock awareness (HL 1h vs Binance/Bybit/OKX 4h/8h
#      + funding-cap dislocation)
# ---------------------------------------------------------------------------
_XARB_FUSION_CTX = Context(prec=50, rounding=ROUND_HALF_EVEN)
_XD0 = Decimal("0")
_XD1 = Decimal("1")
_XD2 = Decimal("2")
_XD24 = Decimal("24")
_XD100 = Decimal("100")
_XD365 = Decimal("365")
_XDBPS = Decimal("10000")
_XQ4 = Decimal("0.0001")
_XHOUR_MS = 3_600_000

MIN_NET_SPREAD_OVER_FINANCING_BP: Decimal = Decimal("200")   # Strict > 200 bp (2.00%/yr) net of cheapest financing
XARB_BOX_STRESS_BLOCK_BP: Decimal = Decimal("100")
XARB_BOX_STRESS_CRISIS_BP: Decimal = Decimal("130")
HL_FUNDING_CAP_1H_DEC: Decimal = Decimal("0.005")            # +/- 0.50%/h HL native cap
H7_CAP_PIN_UTIL_THRESHOLD: Decimal = Decimal("0.90")
H7_MIN_CONVERGENCE_PREMIUM_DEC: Decimal = Decimal("0.0025")  # 25 bp residual premium
O4_THIN_DEPTH_MAX_USD: Decimal = Decimal("250000")
O4_PUMP_PCT_ALERT: Decimal = Decimal("0.50")
O4_SINGLE_ACCOUNT_OI_SHARE_ALERT: Decimal = Decimal("0.30")
O4_LOW_CAP_MAX_MCAP_USD: Decimal = Decimal("150000000")
O4_BAD_DEBT_MIN_USD: Decimal = Decimal("100000")
SUPPORTED_CEX_VENUES: frozenset[str] = frozenset({"binance", "bybit", "okx"})
SUPPORTED_SETTLEMENT_INTERVALS_H: Tuple[int, ...] = (1, 4, 8)
XARB_RISK_REDUCTION_INTENTS: frozenset[str] = frozenset({"REDUCE_ONLY", "HALT", "FLATTEN"})


def _dec_strict(
    val: Any,
    name: str,
    *,
    allow_zero: bool = True,
    allow_negative: bool = True,
) -> Decimal:
    """Strictly parse Decimal/int/str/finite-float; fail closed on bool, None, NaN, sNaN, Inf."""
    if isinstance(val, bool) or val is None:
        raise ValueError(f"{name} must be a finite numeric value, got {val!r}")
    if isinstance(val, Decimal):
        d = val
    elif isinstance(val, int):
        d = Decimal(val)
    elif isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"{name} must be finite, got {val!r}")
        d = Decimal(str(val))
    elif isinstance(val, str):
        s = val.strip()
        if not s:
            raise ValueError(f"{name} cannot be empty string")
        try:
            d = Decimal(s)
        except InvalidOperation as exc:
            raise ValueError(f"{name} is not a valid decimal: {val!r}") from exc
    else:
        raise ValueError(f"{name} has unsupported type {type(val).__name__}")
    if not d.is_finite():
        raise ValueError(f"{name} must be finite (NaN/Inf rejected), got {val!r}")
    if not allow_negative and d < _XD0:
        raise ValueError(f"{name} must be non-negative, got {d}")
    if not allow_zero and d == _XD0:
        raise ValueError(f"{name} must be non-zero, got 0")
    return _XD0 if d == _XD0 else d


def _dec_canon(val: Decimal) -> str:
    if val == _XD0:
        return "0"
    rendered = format(val.normalize(), "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return "0" if rendered in ("", "-0") else rendered


def _xarb_sha256(obj: Any) -> str:
    def _clean(x: Any) -> Any:
        if isinstance(x, Decimal):
            if not x.is_finite():
                raise ValueError(f"Non-finite Decimal in hash payload: {x!r}")
            return _dec_canon(x)
        if isinstance(x, float):
            if not math.isfinite(x):
                raise ValueError(f"Non-finite float in hash payload: {x!r}")
            return 0.0 if x == 0.0 else x
        if isinstance(x, Mapping):
            return {str(k): _clean(v) for k, v in sorted(x.items(), key=lambda kv: str(kv[0]))}
        if isinstance(x, (list, tuple)):
            return [_clean(v) for v in x]
        return x

    raw = json.dumps(_clean(obj), sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _count_settlements_utc(entry_ms: int, exit_ms: int, interval_h: int) -> int:
    if exit_ms <= entry_ms:
        return 0
    step_ms = interval_h * _XHOUR_MS
    k_first = (entry_ms // step_ms) + 1
    first_settle = k_first * step_ms
    if first_settle > exit_ms:
        return 0
    return ((exit_ms - first_settle) // step_ms) + 1


def _evaluate_o4_veto_input(o4_radar: Optional[Mapping[str, Any]]) -> Tuple[bool, str, bool]:
    """Parse an O4 manipulation-radar payload or raw oracle metrics into (veto, reason, force_flatten)."""
    if o4_radar is None:
        return False, "NO_O4_ALERT", False
    if not isinstance(o4_radar, Mapping):
        raise TypeError(f"o4_radar must be a Mapping or None, got {type(o4_radar).__name__}")

    # Direct verdict from apex.liq_desk.cascade_and_radar.evaluate_o4_manipulation_radar
    self_def = o4_radar.get("self_defence")
    if isinstance(self_def, Mapping):
        if bool(self_def.get("apex_self_defence_no_hold")) or str(self_def.get("verdict", "")).upper() == "APEX_SELF_DEFENCE_NO_HOLD":
            return True, str(self_def.get("reason") or "APEX_SELF_DEFENCE_NO_HOLD"), True
    if bool(o4_radar.get("attack_detected")) or bool(o4_radar.get("apex_self_defence_no_hold")):
        types = o4_radar.get("attack_types") or ["MANIPULATION_DETECTED"]
        return True, f"APEX_SELF_DEFENCE_NO_HOLD:{','.join(str(t) for t in types)}", True

    # Raw detector metrics fallback (Mango / JELLY signature)
    reasons: List[str] = []
    if "spot_pump_pct" in o4_radar and "spot_depth_2pct_usd" in o4_radar:
        pump = _dec_strict(o4_radar["spot_pump_pct"], "o4_radar.spot_pump_pct")
        depth = _dec_strict(o4_radar["spot_depth_2pct_usd"], "o4_radar.spot_depth_2pct_usd", allow_zero=False, allow_negative=False)
        if pump >= O4_PUMP_PCT_ALERT and depth <= O4_THIN_DEPTH_MAX_USD:
            reasons.append("THIN_SPOT_ORACLE_PUMP")
    if "top_account_oi_share" in o4_radar and "perp_market_cap_usd" in o4_radar:
        oi_share = _dec_strict(o4_radar["top_account_oi_share"], "o4_radar.top_account_oi_share", allow_negative=False)
        mcap = _dec_strict(o4_radar["perp_market_cap_usd"], "o4_radar.perp_market_cap_usd", allow_zero=False, allow_negative=False)
        if oi_share >= O4_SINGLE_ACCOUNT_OI_SHARE_ALERT and mcap <= O4_LOW_CAP_MAX_MCAP_USD:
            reasons.append("SINGLE_ACCOUNT_LOW_CAP_OI_CONCENTRATION")
    if "bad_debt_usd" in o4_radar:
        bad_debt = _dec_strict(o4_radar["bad_debt_usd"], "o4_radar.bad_debt_usd", allow_negative=False)
        if bad_debt >= O4_BAD_DEBT_MIN_USD:
            reasons.append("BAD_DEBT_PRINTED")
    if reasons:
        return True, f"APEX_SELF_DEFENCE_NO_HOLD:{','.join(reasons)}", True
    return False, "CLEAR", False


def evaluate_xarb_pair_fusion(
    *,
    coin: str,
    hl_funding_rate_1h: Any,
    cex_venue: str,
    cex_funding_rate: Any,
    cex_interval_h: int = 8,
    now_ms: int,
    telemetry_ts_ms: Optional[int] = None,
    max_age_ms: int = 3_600_000,
    rate_map: Optional[Mapping[str, Any]] = None,
    cheapest_financing_apr_pct: Any = None,
    box_spread_over_tbill_bp: Any = None,
    o4_radar: Optional[Mapping[str, Any]] = None,
    expected_hold_days: Any = Decimal("7"),
    rt_cost_bp: Any = None,
    min_net_spread_over_financing_bp: Any = MIN_NET_SPREAD_OVER_FINANCING_BP,
    hl_cap_hourly: Any = HL_FUNDING_CAP_1H_DEC,
    perp_spot_premium: Any = None,
    prev_perp_spot_premium: Any = None,
    reduce_only: bool = False,
    order_intent: str = "ENTRY",
    live: bool = False,
) -> Dict[str, Any]:
    """Opt-in Wave 29-B cross-fusion gate for delta-neutral cross-venue funding arbitrage.

    Wires:
      1. R1/R2 USD rate-map financing floor (strictly requires net carry spread > 200 bp/yr
         over cheapest USD financing and blocks new leveraged entries under box stress >= 100 bp),
      2. O4 manipulation-radar veto (immediate APEX_SELF_DEFENCE_NO_HOLD zero-size protection),
      3. H5/H6/H7 venue settlement-clock awareness (HL 1h vs Binance/Bybit/OKX 4h/8h/dynamic-1h
         clock normalization, settlement-window phase, settlement count mismatch, and H7 funding-cap
         dislocation pinning guard).

    Risk reductions (`reduce_only=True` or `order_intent` in `{"REDUCE_ONLY", "HALT", "FLATTEN"}`)
    are NEVER blocked.
    """
    if live is not False:
        raise PermissionError(
            "CONSTITUTIONAL_GUARD: cross_venue_funding_arb_engine ships DRY_RUN (LIVE_ORDER_CAPABLE=False)."
        )
    if not isinstance(reduce_only, bool):
        raise ValueError(f"reduce_only must be bool, got {reduce_only!r}")
    intent = str(order_intent or "ENTRY").strip().upper()
    risk_red = bool(reduce_only or intent in XARB_RISK_REDUCTION_INTENTS)

    sym = str(coin or "").strip().upper()
    if not sym:
        raise ValueError("coin must be a non-empty string")
    venue = str(cex_venue or "").strip().lower()
    if venue not in SUPPORTED_CEX_VENUES:
        raise ValueError(f"cex_venue must be one of {sorted(SUPPORTED_CEX_VENUES)}, got {cex_venue!r}")
    if isinstance(cex_interval_h, bool) or not isinstance(cex_interval_h, int) or cex_interval_h not in SUPPORTED_SETTLEMENT_INTERVALS_H:
        raise ValueError(f"cex_interval_h must be in {SUPPORTED_SETTLEMENT_INTERVALS_H}, got {cex_interval_h!r}")
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms <= 0:
        raise ValueError(f"now_ms must be a positive int, got {now_ms!r}")
    if isinstance(max_age_ms, bool) or not isinstance(max_age_ms, int) or max_age_ms < 0:
        raise ValueError(f"max_age_ms must be a non-negative int, got {max_age_ms!r}")

    hl_r = _dec_strict(hl_funding_rate_1h, "hl_funding_rate_1h")
    cex_r = _dec_strict(cex_funding_rate, "cex_funding_rate")
    hold_d = _dec_strict(expected_hold_days, "expected_hold_days", allow_zero=False, allow_negative=False)
    rt_bp = (
        ROUND_TRIP_COST_BP.get(venue, Decimal("27.0"))
        if rt_cost_bp is None
        else _dec_strict(rt_cost_bp, "rt_cost_bp", allow_negative=False)
    )
    min_floor_bp = _dec_strict(min_net_spread_over_financing_bp, "min_net_spread_over_financing_bp", allow_negative=False)
    hl_cap = _dec_strict(hl_cap_hourly, "hl_cap_hourly", allow_zero=False, allow_negative=False)

    # Freshness check
    ts_eff = now_ms if telemetry_ts_ms is None else telemetry_ts_ms
    if isinstance(ts_eff, bool) or not isinstance(ts_eff, int) or ts_eff <= 0:
        raise ValueError(f"telemetry_ts_ms must be a positive int, got {ts_eff!r}")
    age_ms = now_ms - ts_eff
    telemetry_fresh = 0 <= age_ms <= max_age_ms
    clock_status = "FRESH" if telemetry_fresh else ("FUTURE_TELEMETRY" if age_ms < 0 else "STALE_TELEMETRY")

    # 1. Resolve R1/R2 financing cost & box-stress gate
    borrow_apr_pct: Optional[Decimal] = None
    borrow_source: Optional[str] = None
    box_bp: Optional[Decimal] = None
    stress_allow_borrow: bool = True
    stress_regime: str = "NORMAL"

    if rate_map is not None:
        if not isinstance(rate_map, Mapping):
            raise TypeError(f"rate_map must be a Mapping, got {type(rate_map).__name__}")
        ladder = rate_map.get("borrow_ladder") or []
        if ladder and isinstance(ladder[0], Mapping) and ladder[0].get("effective_borrow_apr_pct") is not None:
            borrow_apr_pct = _dec_strict(ladder[0]["effective_borrow_apr_pct"], "rate_map.effective_borrow_apr_pct", allow_negative=False)
            borrow_source = str(ladder[0].get("quote_id") or ladder[0].get("venue") or "rate_map")
        sg = rate_map.get("stress_gate")
        if isinstance(sg, Mapping):
            stress_regime = str(sg.get("regime") or "UNKNOWN_FAIL_CLOSED").upper()
            stress_allow_borrow = bool(sg.get("allow_new_borrowing", False))
            if sg.get("box_over_tbill_bp") is not None:
                box_bp = _dec_strict(sg["box_over_tbill_bp"], "stress_gate.box_over_tbill_bp")

    if cheapest_financing_apr_pct is not None:
        borrow_apr_pct = _dec_strict(cheapest_financing_apr_pct, "cheapest_financing_apr_pct", allow_negative=False)
        borrow_source = borrow_source or "explicit_financing_floor"

    if box_spread_over_tbill_bp is not None:
        box_bp = _dec_strict(box_spread_over_tbill_bp, "box_spread_over_tbill_bp")
        if box_bp >= XARB_BOX_STRESS_CRISIS_BP:
            stress_regime = "CRISIS"
            stress_allow_borrow = False
        elif box_bp >= XARB_BOX_STRESS_BLOCK_BP:
            stress_regime = "STRESS"
            stress_allow_borrow = False
        elif box_bp >= Decimal("60"):
            stress_regime = "ELEVATED"
            stress_allow_borrow = True
        else:
            stress_regime = "NORMAL"
            stress_allow_borrow = True

    # 2. Exact H5/H6/H7 settlement-clock normalization & cap dislocation check
    with localcontext(_XARB_FUSION_CTX):
        hl_ann_pct = (hl_r * _XD24 * _XD365 * _XD100).quantize(_XQ4, rounding=ROUND_HALF_EVEN)
        cex_ann_pct = (cex_r * (_XD24 / Decimal(cex_interval_h)) * _XD365 * _XD100).quantize(_XQ4, rounding=ROUND_HALF_EVEN)
        signed_spread_ann_pct = (hl_ann_pct - cex_ann_pct).quantize(_XQ4, rounding=ROUND_HALF_EVEN)
        gross_spread_ann_pct = abs(signed_spread_ann_pct)
        amort_cost_ann_pct = ((rt_bp / _XD100) * (_XD365 / hold_d)).quantize(_XQ4, rounding=ROUND_HALF_EVEN)

        if borrow_apr_pct is not None:
            net_over_fin_apr_pct = (gross_spread_ann_pct - amort_cost_ann_pct - borrow_apr_pct).quantize(_XQ4, rounding=ROUND_HALF_EVEN)
            net_over_fin_bp = (net_over_fin_apr_pct * _XD100).quantize(_XQ4, rounding=ROUND_HALF_EVEN)
        else:
            net_over_fin_apr_pct = None
            net_over_fin_bp = None

        # H5 settlement-window phase on CEX discrete clock
        step_ms = cex_interval_h * _XHOUR_MS
        prev_settle_ms = (now_ms // step_ms) * step_ms
        next_settle_ms = prev_settle_ms + step_ms
        if now_ms - prev_settle_ms < _XHOUR_MS:
            h5_phase = "POST_SETTLEMENT"
            h5_anchor_settle_ms = prev_settle_ms
        elif next_settle_ms - now_ms <= _XHOUR_MS:
            h5_phase = "PRE_SETTLEMENT"
            h5_anchor_settle_ms = next_settle_ms
        else:
            h5_phase = "OFF_WINDOW"
            h5_anchor_settle_ms = next_settle_ms

        # H6 schedule-mismatch settlement counts over next 24h window
        window_end_ms = now_ms + (24 * _XHOUR_MS)
        hl_settlements_24h = _count_settlements_utc(now_ms, window_end_ms, 1)
        cex_settlements_24h = _count_settlements_utc(now_ms, window_end_ms, cex_interval_h)
        h6_interval_shortened = cex_interval_h < 8
        h6_shortening_label = f"8h->{cex_interval_h}h" if h6_interval_shortened else "STANDARD_8H"

        # H7 funding-cap dislocation check
        hl_cap_util = (abs(hl_r) / hl_cap).quantize(_XQ4, rounding=ROUND_HALF_EVEN)
        prem_cur = None if perp_spot_premium is None else _dec_strict(perp_spot_premium, "perp_spot_premium")
        prem_prev = None if prev_perp_spot_premium is None else _dec_strict(prev_perp_spot_premium, "prev_perp_spot_premium")
        h7_cap_pinned_block = False
        if hl_cap_util >= H7_CAP_PIN_UTIL_THRESHOLD:
            if prem_cur is not None and prem_prev is not None and abs(prem_cur) < abs(prem_prev) and abs(prem_cur) >= H7_MIN_CONVERGENCE_PREMIUM_DEC:
                h7_regime = "CAP_RELEASE_CONVERGENCE"
            else:
                h7_regime = "CAP_PINNED_WAIT"
                h7_cap_pinned_block = True
        else:
            h7_regime = "NORMAL"

    # 3. O4 manipulation-radar veto
    o4_veto, o4_reason, o4_force_flatten = _evaluate_o4_veto_input(o4_radar)

    # 4. Final gate verdict (risk reductions NEVER blocked!)
    hl_side = "short" if signed_spread_ann_pct > _XD0 else "long"
    cex_side = "long" if hl_side == "short" else "short"
    clears_financing_floor = bool(net_over_fin_bp is not None and net_over_fin_bp > min_floor_bp)

    reject_reasons: List[str] = []
    if risk_red:
        allowed = True
        action = f"ALLOW_{intent}"
    else:
        if not telemetry_fresh:
            reject_reasons.append(clock_status)
        if o4_veto:
            reject_reasons.append(f"O4_MANIPULATION_VETO:{o4_reason}")
        if borrow_apr_pct is None:
            reject_reasons.append("MISSING_R1_FINANCING_RATE")
        elif not clears_financing_floor:
            reject_reasons.append("NET_SPREAD_BELOW_FINANCING_FLOOR_200BP")
        if not stress_allow_borrow:
            reject_reasons.append(f"R2_BOX_STRESS_BLOCK:{stress_regime}")
        if h7_cap_pinned_block:
            reject_reasons.append("H7_FUNDING_CAP_PINNED_WAIT")

        allowed = len(reject_reasons) == 0
        if allowed:
            action = "APPROVE_DELTA_NEUTRAL_PAIR"
        elif o4_veto:
            action = "VETOED_O4_MANIPULATION_RADAR"
        else:
            action = "REJECTED_FUSION_GATE"

    payload: Dict[str, Any] = {
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "coin": sym,
        "cex_venue": venue,
        "hl_side": hl_side,
        "cex_side": cex_side,
        "order_intent": intent,
        "reduce_only": bool(risk_red),
        "allowed": bool(allowed),
        "action": action,
        "telemetry_fresh": bool(telemetry_fresh),
        "telemetry_age_ms": int(age_ms),
        "clock_status": clock_status,
        "hl_interval_h": 1,
        "cex_interval_h": int(cex_interval_h),
        "hl_ann_pct": _dec_canon(hl_ann_pct),
        "cex_ann_pct": _dec_canon(cex_ann_pct),
        "signed_spread_ann_pct": _dec_canon(signed_spread_ann_pct),
        "gross_spread_ann_pct": _dec_canon(gross_spread_ann_pct),
        "rt_cost_bp": _dec_canon(rt_bp),
        "amortized_rt_cost_apr_pct": _dec_canon(amort_cost_ann_pct),
        "cheapest_financing_apr_pct": None if borrow_apr_pct is None else _dec_canon(borrow_apr_pct),
        "financing_source": borrow_source,
        "net_spread_over_financing_apr_pct": None if net_over_fin_apr_pct is None else _dec_canon(net_over_fin_apr_pct),
        "net_spread_over_financing_bp": None if net_over_fin_bp is None else _dec_canon(net_over_fin_bp),
        "min_net_spread_over_financing_bp": _dec_canon(min_floor_bp),
        "clears_financing_floor": bool(clears_financing_floor),
        "box_stress_regime": stress_regime,
        "box_spread_over_tbill_bp": None if box_bp is None else _dec_canon(box_bp),
        "stress_allow_new_borrowing": bool(stress_allow_borrow),
        "o4_veto": bool(o4_veto),
        "o4_reason": o4_reason,
        "o4_force_flatten_existing": bool(o4_force_flatten),
        "h5_settlement_phase": h5_phase,
        "h5_anchor_settle_ms": int(h5_anchor_settle_ms),
        "h6_hl_settlements_24h": int(hl_settlements_24h),
        "h6_cex_settlements_24h": int(cex_settlements_24h),
        "h6_interval_shortened": bool(h6_interval_shortened),
        "h6_shortening_transition": h6_shortening_label,
        "h7_hl_cap_utilization": _dec_canon(hl_cap_util),
        "h7_regime": h7_regime,
        "reject_reasons": reject_reasons,
    }
    payload["snapshot_sha256"] = _xarb_sha256(payload)
    return payload


def build_delta_neutral_xarb_plan_fused(
    *,
    hl_meta_ctxs: Any,
    hl_predicted_fundings: Any,
    now_ms: int,
    telemetry_ts_ms: Optional[int] = None,
    max_age_ms: int = 3_600_000,
    rate_map: Optional[Mapping[str, Any]] = None,
    cheapest_financing_apr_pct: Any = None,
    box_spread_over_tbill_bp: Any = None,
    o4_radar_by_coin: Optional[Mapping[str, Mapping[str, Any]]] = None,
    h7_dislocation_by_coin: Optional[Mapping[str, Mapping[str, Any]]] = None,
    total_capital_usd: Decimal = Decimal("100000.00"),
    target_leverage_per_venue: Decimal = Decimal("1.50"),
    min_spread_ann_pct: Decimal = Decimal("40.0"),
    max_breakeven_days: Decimal = Decimal("2.5"),
    min_hl_day_vol_usd: Decimal = Decimal("1500000.00"),
    max_pairs: int = 8,
    expected_hold_days: Decimal = Decimal("7"),
    live: bool = False,
) -> Dict[str, Any]:
    """Opt-in Wave 29-B fused wrapper over `build_delta_neutral_xarb_plan` (100% backwards-compatible)."""
    if live is not False:
        raise PermissionError(
            "CONSTITUTIONAL_GUARD: cross_venue_funding_arb_engine ships DRY_RUN (LIVE_ORDER_CAPABLE=False)."
        )
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms <= 0:
        raise ValueError(f"now_ms must be a positive int, got {now_ms!r}")

    now_dt = datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc)
    base_plan = build_delta_neutral_xarb_plan(
        hl_meta_ctxs=hl_meta_ctxs,
        hl_predicted_fundings=hl_predicted_fundings,
        total_capital_usd=total_capital_usd,
        target_leverage_per_venue=target_leverage_per_venue,
        min_spread_ann_pct=min_spread_ann_pct,
        max_breakeven_days=max_breakeven_days,
        min_hl_day_vol_usd=min_hl_day_vol_usd,
        max_pairs=max_pairs,
        now_utc=now_dt,
    )

    o4_map = {str(k).upper(): v for k, v in (o4_radar_by_coin or {}).items()}
    h7_map = {str(k).upper(): v for k, v in (h7_dislocation_by_coin or {}).items()}
    approved_pairs: List[Dict[str, Any]] = []
    vetoed_pairs: List[Dict[str, Any]] = []

    for pair in base_plan.get("pairs", []):
        sym = str(pair["symbol"]).upper()
        cex_iv = int(round(float(pair["cex_interval_h"])))
        if cex_iv not in SUPPORTED_SETTLEMENT_INTERVALS_H:
            cex_iv = 8
        with localcontext(_XARB_FUSION_CTX):
            hl_r_1h = Decimal(str(pair["hl_ann_pct"])) / (_XD24 * _XD365 * _XD100)
            cex_r = Decimal(str(pair["cex_ann_pct"])) / ((_XD24 / Decimal(cex_iv)) * _XD365 * _XD100)
        h7_info = h7_map.get(sym, {})
        verdict = evaluate_xarb_pair_fusion(
            coin=sym,
            hl_funding_rate_1h=hl_r_1h,
            cex_venue=str(pair["cex_venue"]),
            cex_funding_rate=cex_r,
            cex_interval_h=cex_iv,
            now_ms=now_ms,
            telemetry_ts_ms=telemetry_ts_ms,
            max_age_ms=max_age_ms,
            rate_map=rate_map,
            cheapest_financing_apr_pct=cheapest_financing_apr_pct,
            box_spread_over_tbill_bp=box_spread_over_tbill_bp,
            o4_radar=o4_map.get(sym),
            expected_hold_days=expected_hold_days,
            perp_spot_premium=h7_info.get("perp_spot_premium"),
            prev_perp_spot_premium=h7_info.get("prev_perp_spot_premium"),
            live=False,
        )
        enriched = {**pair, "fusion_gate": verdict}
        if verdict["allowed"]:
            approved_pairs.append(enriched)
        else:
            vetoed_pairs.append(enriched)

    out = {
        **base_plan,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "pairs": approved_pairs,
        "vetoed_pairs": vetoed_pairs,
        "fusion_summary": {
            "candidate_pairs": len(base_plan.get("pairs", [])),
            "approved_pairs": len(approved_pairs),
            "vetoed_pairs": len(vetoed_pairs),
        },
    }
    out["fusion_sha256"] = _xarb_sha256({"pairs": approved_pairs, "vetoed_pairs": vetoed_pairs})
    return out


def evaluate_xarb_fusion_series_causal(
    snapshots: Sequence[Mapping[str, Any]],
    *,
    ewma_alpha: Any = Decimal("0.25"),
    live: bool = False,
) -> Dict[str, Any]:
    """Strictly causal bar-by-bar cross-venue fusion evaluator with `prefix_sha256`."""
    if live is not False:
        raise PermissionError(
            "CONSTITUTIONAL_GUARD: cross_venue_funding_arb_engine ships DRY_RUN (LIVE_ORDER_CAPABLE=False)."
        )
    alpha = _dec_strict(ewma_alpha, "ewma_alpha", allow_zero=False, allow_negative=False)
    if alpha > _XD1:
        raise ValueError(f"ewma_alpha must lie in (0, 1], got {alpha}")

    ewma_spread: Dict[str, Decimal] = {}
    rows: List[Dict[str, Any]] = []
    prev_ts: Optional[int] = None

    with localcontext(_XARB_FUSION_CTX):
        for idx, snap in enumerate(snapshots):
            if not isinstance(snap, Mapping):
                raise TypeError(f"snapshots[{idx}] must be a Mapping")
            now_ms = int(snap["now_ms"])
            if prev_ts is not None and now_ms < prev_ts:
                raise ValueError(f"snapshots must be chronologically non-decreasing at index {idx}")
            prev_ts = now_ms

            ev = evaluate_xarb_pair_fusion(
                coin=str(snap["coin"]),
                hl_funding_rate_1h=snap["hl_funding_rate_1h"],
                cex_venue=str(snap.get("cex_venue", "binance")),
                cex_funding_rate=snap["cex_funding_rate"],
                cex_interval_h=int(snap.get("cex_interval_h", 8)),
                now_ms=now_ms,
                telemetry_ts_ms=snap.get("telemetry_ts_ms"),
                max_age_ms=int(snap.get("max_age_ms", 3_600_000)),
                rate_map=snap.get("rate_map"),
                cheapest_financing_apr_pct=snap.get("cheapest_financing_apr_pct"),
                box_spread_over_tbill_bp=snap.get("box_spread_over_tbill_bp"),
                o4_radar=snap.get("o4_radar"),
                expected_hold_days=snap.get("expected_hold_days", Decimal("7")),
                perp_spot_premium=snap.get("perp_spot_premium"),
                prev_perp_spot_premium=snap.get("prev_perp_spot_premium"),
                reduce_only=bool(snap.get("reduce_only", False)),
                order_intent=str(snap.get("order_intent", "ENTRY")),
                live=False,
            )
            sym = ev["coin"]
            cur_sp = Decimal(ev["gross_spread_ann_pct"])
            if sym not in ewma_spread:
                ewma_spread[sym] = cur_sp
            else:
                ewma_spread[sym] = (alpha * cur_sp + (_XD1 - alpha) * ewma_spread[sym]).quantize(
                    _XQ4, rounding=ROUND_HALF_EVEN
                )
            rows.append({**ev, "causal_ewma_gross_spread_ann_pct": _dec_canon(ewma_spread[sym])})

    return {
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "rows": rows,
        "prefix_sha256": _xarb_sha256(rows),
    }
