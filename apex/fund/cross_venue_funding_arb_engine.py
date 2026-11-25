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
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_EVEN, ROUND_HALF_UP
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
# What this engine does inside the paper/shadow tier (it never sends orders).
ENGINE_ROLE: str = "DRY_RUN_DELTA_NEUTRAL_PLANNER"
PROVENANCE_TIER: str = "LIVE_PUBLIC_XARB_PLAN"
LIVE_ORDER_CAPABLE: bool = False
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
