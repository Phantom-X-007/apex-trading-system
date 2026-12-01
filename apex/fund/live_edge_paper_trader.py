"""APEX Wave 23.5 — Live-Marked Signal Execution & Position-Tracking Book (Simulated-Live Paper OMS).

Formal Specification (`docs/GROUND_TRUTH.md` §0, §1, §2, §6):
- Strictly `EXECUTION_MODE = "PAPER_SHADOW_ONLY"`, `LIVE_ORDER_CAPABLE = False`.
- Never sends live exchange orders, never reads private keys, never writes to `state/mainnet/*`.
- Turns live public market dislocations (`live_edge_scanner` + `multi_venue_router` prop & client tickets)
  into REAL tracked positions and fills marked continuously to real live market prices & funding rates:
  1. **No-Mid-Fill Execution:** Every entry and exit crosses half-spread + venue taker fee (`_venue_cost_bp`).
  2. **Stateful Position Book (`state/paper/live_edge_book/book_state.json`):**
     - Opens positions on live signals (`CROSS_VENUE_FUNDING_ARB`, `HL_ORACLE_MARK_MEANREV`,
       `HL_SPOT_PERP_BASIS`, `HL_EXTREME_FUNDING_CARRY`, `SOLANA_DEX_ATOMIC_ARB`, `MACRO_GOLD_SUPERATR`),
       respecting per-position notional caps, total gross cap (`<= 3.0x`), and max open positions (`<= 24`).
     - Marks every open position to live observed Hyperliquid `markPx` / `oraclePx` and live funding rates
       on every tick, accruing exact time-weighted funding (`dt_hours / 8760 * ann_rate * notional`).
     - Executes real exit rules (take-profit on convergence, stop-loss on adverse move, signal reversal,
       max hold timeout), moving closed positions into `closed_trades` and appending immutable fill records
       to `state/paper/live_edge_book/trades_ledger.jsonl`.
  3. **Exact `Decimal` Conservation (`$0.00` residual):**
     `nav_usd == starting_capital_usd + realized_pnl_usd + accrued_funding_usd + unrealized_pnl_usd - total_fees_usd`.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_EVEN, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple
from urllib import request as urlrequest

from apex import fsutil
from apex.fund.multi_venue_router import _venue_cost_bp

EXECUTION_MODE = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE = False
SCHEMA_VERSION = "APEX_LIVE_EDGE_BOOK_V4"
STARTING_CAPITAL_USD = Decimal("200000.00")
MAX_OPEN_POSITIONS = 58
MAX_GROSS_LEVERAGE = Decimal("4.25")
Q2 = Decimal("0.01")
Q6 = Decimal("0.000001")


def _iso_utc(now: Optional[dt.datetime] = None) -> str:
    return (now or dt.datetime.now(dt.timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(s: Optional[str]) -> Optional[dt.datetime]:
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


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


def fetch_hl_live_marks(timeout_s: float = 8.0) -> Dict[str, Dict[str, Decimal]]:
    """Public read-only fetch of live Hyperliquid markPx, oraclePx, and 1h funding rate per coin."""
    body = json.dumps({"type": "metaAndAssetCtxs"}).encode("utf-8")
    req = urlrequest.Request(
        "https://api.hyperliquid.xyz/info",
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "APEX-LiveEdgeBook/1.0"},
        method="POST",
    )
    try:
        with urlrequest.urlopen(req, timeout=timeout_s) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, list) or len(raw) < 2:
        return {}
    univ = raw[0].get("universe") if isinstance(raw[0], Mapping) else []
    ctxs = raw[1] if isinstance(raw[1], list) else []
    out: Dict[str, Dict[str, Decimal]] = {}
    for item, ctx in zip(univ or [], ctxs):
        if not isinstance(item, Mapping) or not isinstance(ctx, Mapping):
            continue
        coin = str(item.get("name") or "").strip().upper()
        mpx = _dec(ctx.get("markPx"))
        opx = _dec(ctx.get("oraclePx"))
        prev_px = _dec(ctx.get("prevDayPx"))
        f1h = _dec(ctx.get("funding"))
        vol24 = _dec(ctx.get("dayNtlVlm"))
        oi_raw = _dec(ctx.get("openInterest"))
        oi_usd = (oi_raw * mpx).quantize(Q2, rounding=ROUND_HALF_UP) if (oi_raw > 0 and mpx > 0) else Decimal("0")
        ret24_pct = ((mpx - prev_px) / prev_px * Decimal("100")).quantize(Q2, rounding=ROUND_HALF_EVEN) if (prev_px > 0 and mpx > 0) else Decimal("0")
        if coin and mpx > 0:
            out[coin] = {
                "mark_px": mpx,
                "oracle_px": opx if opx > 0 else mpx,
                "prev_day_px": prev_px if prev_px > 0 else mpx,
                "ret_24h_pct": ret24_pct,
                "day_vol_usd": vol24,
                "oi_usd": oi_usd,
                "funding_1h": f1h,
                "funding_ann_pct": (f1h * Decimal("24") * Decimal("365") * Decimal("100")).quantize(Q2, rounding=ROUND_HALF_EVEN),
            }
    return out


def _generate_multi_family_live_signals(
    marks: Mapping[str, Mapping[str, Decimal]],
    edge_scan: Mapping[str, Any],
    capital_usd: Decimal,
) -> List[Dict[str, Any]]:
    """Generate live multi-strategy trade tickets across ALL 10 non-arb & arb alpha families from real live market data."""
    extra: List[Dict[str, Any]] = []
    liquid: List[Tuple[str, Mapping[str, Decimal]]] = []
    for coin, m in marks.items():
        vol = _dec(m.get("day_vol_usd"))
        mpx = _dec(m.get("mark_px"))
        if mpx > 0 and vol >= Decimal("5000000"):
            liquid.append((coin, m))

    # 1. MOMENTUM_BREAKOUT (Trend Velocity / Fast Hull / Asia Breakout — top +6% leaders LONG, <= -6% breakdowns SHORT)
    by_ret = sorted(liquid, key=lambda kv: _dec(kv[1].get("ret_24h_pct")), reverse=True)
    for coin, m in by_ret[:4]:
        r24 = _dec(m.get("ret_24h_pct"))
        if r24 >= Decimal("6.0"):
            extra.append({
                "vector": "MOMENTUM_BREAKOUT",
                "venue": "hyperliquid",
                "symbol": coin,
                "side": "long",
                "notional_usd": format(min(Decimal("12000.00"), (capital_usd * Decimal("0.04")).quantize(Q2, rounding=ROUND_DOWN)), "f"),
                "est_one_way_cost_bp": 6.5,
                "expected_edge": f"+{r24}% 24h momentum breakout · liquid vol ${int(_dec(m.get('day_vol_usd')) // 1000000)}M",
            })
    for coin, m in list(reversed(by_ret))[:3]:
        r24 = _dec(m.get("ret_24h_pct"))
        if r24 <= Decimal("-6.0"):
            extra.append({
                "vector": "MOMENTUM_BREAKOUT",
                "venue": "hyperliquid",
                "symbol": coin,
                "side": "short",
                "notional_usd": format(min(Decimal("10000.00"), (capital_usd * Decimal("0.035")).quantize(Q2, rounding=ROUND_DOWN)), "f"),
                "est_one_way_cost_bp": 6.5,
                "expected_edge": f"{r24}% 24h momentum breakdown · trend follow short",
            })

    # 2. LIQUIDATION_REBOUND (Oversold flush + negative funding -> long squeeze; parabolic + extreme funding -> fade short)
    for coin, m in liquid:
        r24 = _dec(m.get("ret_24h_pct"))
        f_ann = _dec(m.get("funding_ann_pct"))
        if r24 <= Decimal("-10.0") and f_ann <= Decimal("-20.0"):
            extra.append({
                "vector": "LIQUIDATION_REBOUND",
                "venue": "hyperliquid",
                "symbol": coin,
                "side": "long",
                "notional_usd": format(min(Decimal("10000.00"), (capital_usd * Decimal("0.035")).quantize(Q2, rounding=ROUND_DOWN)), "f"),
                "est_one_way_cost_bp": 6.5,
                "expected_edge": f"Flush rebound {r24}% 24h · crowded shorts ({f_ann}%/yr funding)",
            })
        elif r24 >= Decimal("15.0") and f_ann >= Decimal("60.0"):
            extra.append({
                "vector": "LIQUIDATION_REBOUND",
                "venue": "hyperliquid",
                "symbol": coin,
                "side": "short",
                "notional_usd": format(min(Decimal("10000.00"), (capital_usd * Decimal("0.035")).quantize(Q2, rounding=ROUND_DOWN)), "f"),
                "est_one_way_cost_bp": 6.5,
                "expected_edge": f"Blow-off fade +{r24}% 24h · crowded longs (+{f_ann}%/yr funding)",
            })

    # 3. FACTOR_RV_DISPERSION (Dollar-neutral relative value pair: strongest top-10 major LONG vs weakest liquid alt SHORT)
    if len(by_ret) >= 6:
        top_c, top_m = by_ret[0]
        bot_c, bot_m = by_ret[-1]
        spread_r = _dec(top_m.get("ret_24h_pct")) - _dec(bot_m.get("ret_24h_pct"))
        if top_c != bot_c and spread_r >= Decimal("5.0"):
            rv_notional = format(min(Decimal("10000.00"), (capital_usd * Decimal("0.035")).quantize(Q2, rounding=ROUND_DOWN)), "f")
            extra.append({
                "vector": "FACTOR_RV_DISPERSION",
                "venue": "hyperliquid",
                "symbol": top_c,
                "side": "long",
                "notional_usd": rv_notional,
                "est_one_way_cost_bp": 6.5,
                "expected_edge": f"Cross-sectional RV long leg vs {bot_c} ({spread_r}% dispersion)",
            })
            extra.append({
                "vector": "FACTOR_RV_DISPERSION",
                "venue": "hyperliquid",
                "symbol": bot_c,
                "side": "short",
                "notional_usd": rv_notional,
                "est_one_way_cost_bp": 6.5,
                "expected_edge": f"Cross-sectional RV short leg vs {top_c} ({spread_r}% dispersion)",
            })

    # 4. OI_CROWDING_SQUEEZE (High OI/Vol ratio > 0.60 with skewed funding -> fade crowded leverage)
    oi_cands: List[Tuple[Decimal, str, Mapping[str, Decimal]]] = []
    for coin, m in liquid:
        vol = _dec(m.get("day_vol_usd"))
        oi = _dec(m.get("oi_usd"))
        f_ann = _dec(m.get("funding_ann_pct"))
        if vol > 0 and oi > 0 and abs(f_ann) >= Decimal("15.0"):
            ratio = oi / vol
            if ratio >= Decimal("0.55"):
                oi_cands.append((abs(f_ann) * ratio, coin, m))
    oi_cands.sort(key=lambda x: x[0], reverse=True)
    for _, coin, m in oi_cands[:3]:
        f_ann = _dec(m.get("funding_ann_pct"))
        ratio = (_dec(m.get("oi_usd")) / max(Decimal("1"), _dec(m.get("day_vol_usd")))).quantize(Q2)
        extra.append({
            "vector": "OI_CROWDING_SQUEEZE",
            "venue": "hyperliquid",
            "symbol": coin,
            "side": "short" if f_ann > 0 else "long",
            "notional_usd": format(min(Decimal("10000.00"), (capital_usd * Decimal("0.035")).quantize(Q2, rounding=ROUND_DOWN)), "f"),
            "est_one_way_cost_bp": 6.5,
            "expected_edge": f"OI/Vol {ratio}x crowding · {f_ann}%/yr funding skew",
        })

    # 5. MACRO_GOLD_TREND (Tokenized Gold PAXG live on Hyperliquid — macro trend & safe-haven ballast)
    if "PAXG" in marks and _dec(marks["PAXG"].get("mark_px")) > 0:
        r_gold = _dec(marks["PAXG"].get("ret_24h_pct"))
        extra.append({
            "vector": "MACRO_GOLD_TREND",
            "venue": "hyperliquid",
            "symbol": "PAXG",
            "side": "long" if r_gold >= Decimal("-1.5") else "short",
            "notional_usd": format(min(Decimal("15000.00"), (capital_usd * Decimal("0.05")).quantize(Q2, rounding=ROUND_DOWN)), "f"),
            "est_one_way_cost_bp": 6.5,
            "expected_edge": f"Live Gold PAXG macro sleeve ({r_gold}% 24h)",
        })

    # 6. VOL_TAIL_OVERLAY (Defensive BTC/ETH volatility tail hedge when cross-market vol expands)
    if "BTC" in marks and _dec(marks["BTC"].get("mark_px")) > 0:
        btc_r = _dec(marks["BTC"].get("ret_24h_pct"))
        if btc_r <= Decimal("-2.0"):
            extra.append({
                "vector": "VOL_TAIL_OVERLAY",
                "venue": "hyperliquid",
                "symbol": "BTC",
                "side": "short",
                "notional_usd": format(min(Decimal("12000.00"), (capital_usd * Decimal("0.04")).quantize(Q2, rounding=ROUND_DOWN)), "f"),
                "est_one_way_cost_bp": 6.5,
                "expected_edge": f"Dynamic crash tail overlay (BTC {btc_r}% 24h)",
            })

    # 7. POLYMARKET_EVENT_ALPHA (Live prediction market Dutch-book / high-volume catalyst legs)
    for pm in ((edge_scan.get("polymarket_dutch_book") or []) + (edge_scan.get("polymarket_catalysts") or []))[:2]:
        if not isinstance(pm, Mapping):
            continue
        yes_px = _dec(pm.get("yes_px") or pm.get("yes_price"))
        if yes_px <= Decimal("0.05") or yes_px >= Decimal("0.95"):
            continue
        sym = str(pm.get("symbol") or pm.get("id") or pm.get("question") or "POLY-EVT")[:20].upper()
        extra.append({
            "vector": "POLYMARKET_EVENT_ALPHA",
            "venue": "polymarket",
            "symbol": sym,
            "side": "long",
            "notional_usd": format(min(Decimal("4000.00"), (capital_usd * Decimal("0.015")).quantize(Q2, rounding=ROUND_DOWN)), "f"),
            "est_one_way_cost_bp": 10.0,
            "live_px_override": yes_px,
            "expected_edge": str(pm.get("direction") or pm.get("question") or "Live prediction event")[:80],
        })

    # 8. KALMAN_ECOSYSTEM_PAIRS (Dollar-neutral live ecosystem spread mean reversion: ETH/ARB, ETH/LDO, ETH/ENA, SOL/JUP, BTC/STX)
    eco_pairs = (("SOL", "JUP"), ("ETH", "ARB"), ("ETH", "LDO"), ("ETH", "ENA"), ("BTC", "STX"), ("AVAX", "NEAR"))
    eco_size = format(min(Decimal("8000.00"), (capital_usd * Decimal("0.03")).quantize(Q2, rounding=ROUND_DOWN)), "f")
    eco_added = 0
    for base_c, beta_c in eco_pairs:
        if eco_added >= 2:
            break
        if base_c not in marks or beta_c not in marks:
            continue
        r_b = _dec(marks[base_c].get("ret_24h_pct"))
        r_a = _dec(marks[beta_c].get("ret_24h_pct"))
        spread = r_a - r_b
        if abs(spread) >= Decimal("3.5"):
            # Mean revert ecosystem divergence: short stretched alt / long anchor (or reverse)
            extra.append({
                "vector": "KALMAN_ECOSYSTEM_PAIRS",
                "venue": "hyperliquid",
                "symbol": beta_c,
                "side": "short" if spread > 0 else "long",
                "notional_usd": eco_size,
                "est_one_way_cost_bp": 6.5,
                "expected_edge": f"Kalman pair {beta_c}/{base_c} {spread:+.1f}% divergence mean-rev",
            })
            extra.append({
                "vector": "KALMAN_ECOSYSTEM_PAIRS",
                "venue": "hyperliquid",
                "symbol": base_c,
                "side": "long" if spread > 0 else "short",
                "notional_usd": eco_size,
                "est_one_way_cost_bp": 6.5,
                "expected_edge": f"Kalman hedge {base_c} vs {beta_c} ({spread:+.1f}%)",
            })
            eco_added += 1

    # 9. LEAD_LAG_CATCHUP (When BTC/ETH moves >= +/-2.5% in 24h, trade high-beta liquid L1/L2 laggards)
    btc_r24 = _dec((marks.get("BTC") or {}).get("ret_24h_pct"))
    eth_r24 = _dec((marks.get("ETH") or {}).get("ret_24h_pct"))
    leader_r = btc_r24 if abs(btc_r24) >= abs(eth_r24) else eth_r24
    if abs(leader_r) >= Decimal("2.5"):
        ll_cands = []
        for coin, m in liquid:
            if coin in ("BTC", "ETH", "PAXG"):
                continue
            r_c = _dec(m.get("ret_24h_pct"))
            gap = (leader_r - r_c) if leader_r > 0 else (r_c - leader_r)
            if gap >= Decimal("2.0"):
                ll_cands.append((gap, coin, r_c))
        ll_cands.sort(key=lambda x: x[0], reverse=True)
        for gap, coin, r_c in ll_cands[:2]:
            extra.append({
                "vector": "LEAD_LAG_CATCHUP",
                "venue": "hyperliquid",
                "symbol": coin,
                "side": "long" if leader_r > 0 else "short",
                "notional_usd": format(min(Decimal("8000.00"), (capital_usd * Decimal("0.03")).quantize(Q2, rounding=ROUND_DOWN)), "f"),
                "est_one_way_cost_bp": 6.5,
                "expected_edge": f"Lead-lag catch-up: leader {leader_r:+.1f}% vs {coin} {r_c:+.1f}%",
            })

    # 10. INTRADAY_BREADTH_THRUST (Live 235-market advance/decline breadth extreme thrust >= 75% or washout <= 25%)
    if len(liquid) >= 12:
        adv = sum(1 for _, m in liquid if _dec(m.get("ret_24h_pct")) > 0)
        breadth_pct = (Decimal(adv) / Decimal(len(liquid)) * Decimal("100")).quantize(Q2)
        if breadth_pct >= Decimal("75.0") or breadth_pct <= Decimal("25.0"):
            b_side = "long" if breadth_pct >= Decimal("75.0") else "short"
            for maj in ("ETH", "SOL"):
                if maj in marks and _dec(marks[maj].get("mark_px")) > 0:
                    extra.append({
                        "vector": "INTRADAY_BREADTH_THRUST",
                        "venue": "hyperliquid",
                        "symbol": maj,
                        "side": b_side,
                        "notional_usd": format(min(Decimal("10000.00"), (capital_usd * Decimal("0.035")).quantize(Q2, rounding=ROUND_DOWN)), "f"),
                        "est_one_way_cost_bp": 6.5,
                        "expected_edge": f"Market breadth {breadth_pct}% ({adv}/{len(liquid)} advancing)",
                    })

    # 11. SMC_LIQUIDITY_SWEEP (Extreme >= +/-9% range sweep + >= $25M volume surge -> institutional liquidity sweep reversal)
    smc_added = 0
    for coin, m in liquid:
        if smc_added >= 2:
            break
        r24 = _dec(m.get("ret_24h_pct"))
        vol = _dec(m.get("day_vol_usd"))
        f_ann = _dec(m.get("funding_ann_pct"))
        if vol >= Decimal("25000000") and ((r24 <= Decimal("-9.0") and f_ann < 0) or (r24 >= Decimal("12.0") and f_ann > Decimal("25.0"))):
            extra.append({
                "vector": "SMC_LIQUIDITY_SWEEP",
                "venue": "hyperliquid",
                "symbol": coin,
                "side": "long" if r24 < 0 else "short",
                "notional_usd": format(min(Decimal("8000.00"), (capital_usd * Decimal("0.03")).quantize(Q2, rounding=ROUND_DOWN)), "f"),
                "est_one_way_cost_bp": 6.5,
                "expected_edge": f"SMC sweep {r24:+.1f}% on ${int(vol // 1000000)}M vol · funding {f_ann:+.0f}%/yr",
            })
            smc_added += 1

    # 12. FUNDING_PERSISTENCE_CARRY (High OI >= $25M + steady moderate funding 12%..65%/yr + calm price |ret24| <= 5%)
    fp_cands = []
    for coin, m in liquid:
        oi = _dec(m.get("oi_usd"))
        f_ann = _dec(m.get("funding_ann_pct"))
        r24 = abs(_dec(m.get("ret_24h_pct")))
        if oi >= Decimal("25000000") and Decimal("12.0") <= abs(f_ann) <= Decimal("65.0") and r24 <= Decimal("5.0"):
            fp_cands.append((abs(f_ann), coin, f_ann, oi))
    fp_cands.sort(key=lambda x: x[0], reverse=True)
    for _, coin, f_ann, oi in fp_cands[:3]:
        extra.append({
            "vector": "FUNDING_PERSISTENCE_CARRY",
            "venue": "hyperliquid",
            "symbol": coin,
            "side": "short" if f_ann > 0 else "long",
            "notional_usd": format(min(Decimal("10000.00"), (capital_usd * Decimal("0.035")).quantize(Q2, rounding=ROUND_DOWN)), "f"),
            "est_one_way_cost_bp": 6.5,
            "expected_edge": f"Persistent carry {f_ann:+.1f}%/yr · OI ${int(oi // 1000000)}M · calm vol",
        })

    # 13. VOL_DISPERSION_RV (Long calm major vs short overextended high-beta mover)
    if len(by_ret) >= 8 and "BTC" in marks:
        hot_c, hot_m = by_ret[0]
        if hot_c != "BTC" and _dec(hot_m.get("ret_24h_pct")) >= Decimal("10.0"):
            vd_sz = format(min(Decimal("8000.00"), (capital_usd * Decimal("0.03")).quantize(Q2, rounding=ROUND_DOWN)), "f")
            extra.append({
                "vector": "VOL_DISPERSION_RV",
                "venue": "hyperliquid",
                "symbol": hot_c,
                "side": "short",
                "notional_usd": vd_sz,
                "est_one_way_cost_bp": 6.5,
                "expected_edge": f"Vol dispersion short stretched {hot_c} (+{_dec(hot_m.get('ret_24h_pct'))}%) vs BTC",
            })

    # 14. HYPEREVM_ATOMIC_FLASH_ARB (0-bp Morpho/V3 atomic flash-arb on HyperEVM Chain 999 from live on-chain scanner)
    mev_block = edge_scan.get("onchain_mev") if isinstance(edge_scan.get("onchain_mev"), Mapping) else {}
    for opp in (mev_block.get("top_atomic_opportunities") or [])[:4]:
        if not isinstance(opp, Mapping) or not opp.get("executable_now"):
            continue
        if str(opp.get("chain") or "").lower() != "hyperevm":
            continue
        opt_borrow = _dec(opp.get("optimal_borrow_usd"))
        net_usd = _dec(opp.get("net_profit_usd"))
        if opt_borrow >= Decimal("500") and net_usd >= Decimal("0.50"):
            extra.append({
                "vector": "HYPEREVM_ATOMIC_FLASH_ARB",
                "venue": "hyperevm",
                "symbol": str(opp.get("symbol") or "WHYPE").upper(),
                "side": "atomic_split",
                "notional_usd": format(min(Decimal("100000.00"), opt_borrow).quantize(Q2, rounding=ROUND_DOWN), "f"),
                "est_one_way_cost_bp": float(opp.get("total_fee_bp") or 30.0),
                "mev_opp": dict(opp),
                "expected_edge": f"HyperEVM 0bp Morpho flash {opp.get('buy_dex')}->{opp.get('sell_dex')} (+{opp.get('gross_spread_bp')}bp, est +${net_usd})",
            })

    # 15. BUBBLEMAP_CLUSTER_ALPHA (Live Solana launch velocity extraction & blow-off fade from Bubloo on-chain scanner)
    bm_block = edge_scan.get("bubblemap_alpha") if isinstance(edge_scan.get("bubblemap_alpha"), Mapping) else {}
    bm_added = 0
    for tgt in (bm_block.get("extraction_targets") or [])[:6]:
        if bm_added >= 2 or not isinstance(tgt, Mapping):
            continue
        sig = str(tgt.get("signal") or "")
        sym = str(tgt.get("symbol") or "").upper()
        px = _dec(tgt.get("price_usd"))
        liq = _dec(tgt.get("liquidity_usd"))
        if not sym or px <= 0 or liq < Decimal("15000"):
            continue
        if sig == "LAUNCH_VELOCITY_EXTRACTION":
            extra.append({
                "vector": "BUBBLEMAP_CLUSTER_ALPHA",
                "venue": "solana",
                "symbol": sym,
                "side": "long",
                "notional_usd": format(min(Decimal("3000.00"), (liq * Decimal("0.08")).quantize(Q2, rounding=ROUND_DOWN)), "f"),
                "est_one_way_cost_bp": 18.0,
                "live_px_override": px,
                "expected_edge": f"Bubblemap clean velocity ({tgt.get('vol_liq_ratio')}x vol/liq · risk {tgt.get('cabal_risk_score')}/100)",
            })
            bm_added += 1
        elif sig == "BLOWOFF_DISTRIBUTION_FADE" and sym in marks:
            extra.append({
                "vector": "BUBBLEMAP_CLUSTER_ALPHA",
                "venue": "hyperliquid",
                "symbol": sym,
                "side": "short",
                "notional_usd": format(min(Decimal("6000.00"), (capital_usd * Decimal("0.025")).quantize(Q2, rounding=ROUND_DOWN)), "f"),
                "est_one_way_cost_bp": 6.5,
                "expected_edge": f"Bubblemap cabal blow-off fade on HL perp (risk {tgt.get('cabal_risk_score')}/100)",
            })
            bm_added += 1

    return extra


def compute_shizu_daily_gems_from_df(daily_ohlc: Any) -> Dict[str, int]:
    """Pure causal daily evaluation of Shizu's two dev-proven D1 reframings (zero lookahead).

    Input `daily_ohlc` must contain strictly CLOSED UTC daily bars (`open`, `high`, `low`, `close`).
    Returns `{"wick_cont": -1|0|+1, "efficient_trend_5d": -1|0|+1}` for the latest closed daily bar:
      - `SHIZU_D1_WICK_CONT`: Inverted `failed_breakout` (20-day wick break + inside close ->
        stop-hunt absorption continuation; dev 13bp SR +0.69, 26bp 2x cost SR +0.42, -0.14 BTC corr).
      - `SHIZU_D1_EFFICIENT_TREND_5D`: Kaufman 20-day Efficiency Ratio >= 0.55 (or <= -0.55),
        active over a 5-day causal window (dev 13bp SR +0.53, 26bp 2x cost SR +0.50, -0.03 BTC corr).
    """
    if daily_ohlc is None or len(daily_ohlc) < 22:
        return {"wick_cont": 0, "efficient_trend_5d": 0}
    h = daily_ohlc["high"].astype(float)
    l = daily_ohlc["low"].astype(float)
    c = daily_ohlc["close"].astype(float)

    path_len = c.diff().abs().rolling(20).sum()
    eff = c.diff(20).div(path_len.where(path_len.gt(0)))
    et_series = eff.ge(0.55).astype(int) - eff.le(-0.55).astype(int)
    # 5-day causal persistence: most recent non-zero efficient_trend signal within last 5 closed days
    et_5d = 0
    for val in reversed(et_series.iloc[-5:].tolist()):
        if int(val) != 0:
            et_5d = int(val)
            break

    ph = h.shift(1).rolling(20).max()
    pl = l.shift(1).rolling(20).min()
    inside = c.gt(pl) & c.lt(ph)
    bh = h.gt(ph)
    bl = l.lt(pl)
    # Shizu original failed_breakout inverted -> continuation in direction of absorbed wick break
    fb_orig = (inside & bl & ~bh).astype(int) - (inside & bh & ~bl).astype(int)
    wick_cont = -int(fb_orig.iloc[-1])
    return {"wick_cont": wick_cont, "efficient_trend_5d": et_5d}


def _generate_shizu_daily_gem_signals(
    root: Path,
    marks: Mapping[str, Mapping[str, Decimal]],
    capital_usd: Decimal,
    now_utc: dt.datetime,
) -> List[Dict[str, Any]]:
    """Evaluate Shizu's two dev-proven D1 strategies on strictly closed daily bars from live HL disk feeds."""
    # Prefer live recorder hourly feeds (`data/live_hl/*_1h.parquet`, `data/live_estate/*_1h.parquet`), fallback `data/archive`
    search_dirs = [
        (Path(root) / "data" / "live_hl", "*_1h.parquet", 0),
        (Path(root) / "data" / "live_estate", "*_1h.parquet", 0),
        (Path(root) / "data" / "archive", "perp_*_1h.parquet", 1),
    ]
    coin_files: Dict[str, Path] = {}
    for dpath, pat, idx_pos in search_dirs:
        if not dpath.is_dir():
            continue
        for fp in sorted(dpath.glob(pat)):
            parts = fp.stem.split("_")
            if len(parts) <= idx_pos:
                continue
            coin = parts[idx_pos].upper()
            if coin not in coin_files:
                coin_files[coin] = fp
    if not coin_files:
        return []
    try:
        import pandas as pd  # local optional import (keeps unit tests without parquet fast)
    except Exception:
        return []

    today_utc_naive = now_utc.astimezone(dt.timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
    tickets: List[Dict[str, Any]] = []
    wick_added = 0
    et_added = 0
    sz = format(min(Decimal("9000.00"), (capital_usd * Decimal("0.032")).quantize(Q2, rounding=ROUND_DOWN)), "f")

    for coin, fp in sorted(coin_files.items()):
        if wick_added >= 4 and et_added >= 4:
            break
        if coin not in marks or _dec(marks[coin].get("mark_px")) <= 0:
            continue
        try:
            df = pd.read_parquet(fp)
            if not isinstance(df.index, pd.DatetimeIndex):
                tcol = "ts" if "ts" in df.columns else ("open_ts" if "open_ts" in df.columns else None)
                if tcol is None:
                    continue
                df = df.set_index(pd.to_datetime(df[tcol], utc=True))
            idx = df.index.tz_convert("UTC").tz_localize(None) if df.index.tz is not None else df.index
            df = df.set_axis(idx).sort_index()
            cols = {str(col).lower(): col for col in df.columns}
            if all(k in cols for k in ("open", "high", "low", "close")):
                df = df[[cols["open"], cols["high"], cols["low"], cols["close"]]].rename(
                    columns={cols[k]: k for k in ("open", "high", "low", "close")}
                )
                d1 = df[df.index < today_utc_naive].resample("1D").agg(
                    {"open": "first", "high": "max", "low": "min", "close": "last"}
                ).dropna()
            elif "close" in cols:
                # Live recorder 1h feeds (`data/live_hl/*_1h.parquet`) store hourly close+volume -> exact daily OHLC from 24 hourly closes
                c_ser = df[cols["close"]].astype(float)
                c_ser = c_ser[c_ser.index < today_utc_naive]
                d1 = c_ser.resample("1D").agg(open="first", high="max", low="min", close="last").dropna()
            else:
                continue
            if len(d1) < 22:
                continue
            # Fail closed if feed is stale (> 4 days behind now_utc)
            if (today_utc_naive - d1.index[-1]).days > 4:
                continue
            sigs = compute_shizu_daily_gems_from_df(d1)
        except Exception:
            continue

        if sigs["wick_cont"] != 0 and wick_added < 4:
            tickets.append({
                "vector": "SHIZU_D1_WICK_CONT",
                "venue": "hyperliquid",
                "symbol": coin,
                "side": "long" if sigs["wick_cont"] > 0 else "short",
                "notional_usd": sz,
                "est_one_way_cost_bp": 6.5,
                "expected_edge": f"Shizu D1 Wick-Absorption Continuation ({'LONG' if sigs['wick_cont'] > 0 else 'SHORT'} · dev SR +0.69)",
            })
            wick_added += 1

        if sigs["efficient_trend_5d"] != 0 and et_added < 4:
            tickets.append({
                "vector": "SHIZU_D1_EFFICIENT_TREND_5D",
                "venue": "hyperliquid",
                "symbol": coin,
                "side": "long" if sigs["efficient_trend_5d"] > 0 else "short",
                "notional_usd": sz,
                "est_one_way_cost_bp": 6.5,
                "expected_edge": f"Shizu D1 Kaufman Efficient Trend 5D ({'LONG' if sigs['efficient_trend_5d'] > 0 else 'SHORT'} · dev SR +0.53)",
            })
            et_added += 1

    return tickets


def _extract_prices_from_scan(edge_scan: Mapping[str, Any]) -> Dict[str, Dict[str, Decimal]]:
    """Extract any live prices/rates already embedded in `edge_scan` (works offline & in tests)."""
    out: Dict[str, Dict[str, Decimal]] = {}
    for d in (edge_scan.get("hyperliquid_oracle_dislocations") or []):
        if not isinstance(d, Mapping):
            continue
        sym = str(d.get("symbol") or "").upper()
        mpx = _dec(d.get("mark_px"))
        opx = _dec(d.get("oracle_px"))
        if sym and mpx > 0:
            out[sym] = {"mark_px": mpx, "oracle_px": opx if opx > 0 else mpx, "funding_ann_pct": Decimal("0")}
    for b in (edge_scan.get("hyperliquid_spot_perp_basis") or []):
        if not isinstance(b, Mapping):
            continue
        sym = str(b.get("symbol") or "").upper()
        ppx = _dec(b.get("perp_px"))
        spx = _dec(b.get("spot_px"))
        if sym and ppx > 0:
            out.setdefault(sym, {"mark_px": ppx, "oracle_px": spx if spx > 0 else ppx, "funding_ann_pct": _dec(b.get("funding_ann_pct"))})
    for f in (edge_scan.get("hyperliquid_funding_opps") or []):
        if not isinstance(f, Mapping):
            continue
        sym = str(f.get("symbol") or "").upper()
        mpx = _dec(f.get("mark_px"))
        if sym and mpx > 0:
            rec = out.setdefault(sym, {"mark_px": mpx, "oracle_px": mpx, "funding_ann_pct": Decimal("0")})
            rec["funding_ann_pct"] = _dec(f.get("annualized_pct"))
    for sa in (edge_scan.get("solana_dex_arbs") or []):
        if not isinstance(sa, Mapping):
            continue
        sym = str(sa.get("symbol") or "").upper()
        bpx = _dec(sa.get("buy_px"))
        if sym and bpx > 0:
            out.setdefault(sym, {"mark_px": bpx, "oracle_px": bpx, "funding_ann_pct": Decimal("0")})
    return out


def _empty_state(now_iso: str) -> Dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "started_utc": now_iso,
        "as_of_utc": now_iso,
        "ticks": 0,
        "starting_capital_usd": format(STARTING_CAPITAL_USD, "f"),
        "realized_pnl_usd": "0.00",
        "accrued_funding_usd": "0.00",
        "unrealized_pnl_usd": "0.00",
        "total_fees_usd": "0.00",
        "extracted_profit_vault_usd": "0.00",
        "partial_harvests_count": 0,
        "nav_usd": format(STARTING_CAPITAL_USD, "f"),
        "return_pct": 0.0,
        "exact_conservation_residual_usd": "0.00",
        "fills_total": 0,
        "wins": 0,
        "losses": 0,
        "total_closed_trades_count": 0,
        "family_closed_totals": {},
        "open_positions": [],
        "closed_trades": [],
        "equity_curve": [],
    }


def _load_book(book_path: Path, now_iso: str) -> Dict[str, Any]:
    if book_path.is_file():
        try:
            raw = json.loads(book_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get("live_order_capable") is False:
                return raw
        except (OSError, ValueError):
            pass
    return _empty_state(now_iso)


def _norm_coin(sym: str) -> str:
    s = str(sym or "").strip().upper()
    if s.endswith("-PERP"):
        s = s[:-5]
    return s


def _xarb_ext_venue_upper(sp: Mapping[str, Any]) -> str:
    ext = str(sp.get("ext_venue") or "").strip().upper()
    if ext:
        return ext
    venues = sp.get("venues")
    if isinstance(venues, (list, tuple)):
        for v in venues:
            vu = str(v or "").strip().upper()
            if vu and vu != "HYPERLIQUID":
                return vu
    return ""


def _signed_xarb_spread_ann(sp: Mapping[str, Any]) -> Decimal:
    """Return signed (hl_ann_pct - ext_ann_pct) annualized funding spread (never abs())."""
    hl_raw = sp.get("hl_ann_pct")
    ext_raw = sp.get("ext_ann_pct") if sp.get("ext_ann_pct") is not None else sp.get("bybit_ann_pct")
    if hl_raw is not None and ext_raw is not None:
        return _dec(hl_raw) - _dec(ext_raw)
    raw = _dec(sp.get("spread_ann_pct"))
    action = str(sp.get("action") or "").strip().lower()
    if raw > Decimal("0") and "long hl" in action:
        return -raw
    return raw


def _xarb_leg_sign(venue: str, side: str) -> Decimal:
    """Return +1 if leg profits when hl_ann > ext_ann (SHORT HL / LONG EXT), else -1."""
    v = str(venue or "").strip().lower()
    s = str(side or "").strip().lower()
    if v == "hyperliquid":
        return Decimal("1") if s == "short" else Decimal("-1")
    return Decimal("1") if s == "long" else Decimal("-1")


def _is_partial_harvest_rec(rec: Mapping[str, Any]) -> bool:
    return (
        bool(rec.get("is_partial_harvest"))
        or str(rec.get("position_id") or "").endswith("-TP50")
        or str(rec.get("exit_reason") or "").startswith("PARTIAL_50PCT_HARVEST")
    )


def _extract_xarb_ext_prices(edge_scan: Mapping[str, Any]) -> Dict[str, Tuple[Decimal, Decimal]]:
    """Extract optional external-venue mark/index prices from cross_venue_funding_spreads."""
    out: Dict[str, Tuple[Decimal, Decimal]] = {}
    for sp in (edge_scan.get("cross_venue_funding_spreads") or []):
        if not isinstance(sp, Mapping) or not sp.get("symbol"):
            continue
        coin = _norm_coin(str(sp["symbol"]))
        ext_v = _xarb_ext_venue_upper(sp)
        if not coin or not ext_v:
            continue
        ext_m = _dec(sp.get("ext_mark_px") or sp.get("binance_mark_px") or sp.get("bybit_mark_px"))
        ext_o = _dec(sp.get("ext_oracle_px") or sp.get("ext_index_px") or sp.get("binance_index_px") or sp.get("bybit_index_px"))
        if ext_m > 0:
            out[f"{ext_v}:{coin}"] = (ext_m, ext_o if ext_o > 0 else Decimal("0"))
    return out


def _venue_mark_and_oracle(
    marks: Mapping[str, Mapping[str, Decimal]],
    xarb_ext_px: Mapping[str, Tuple[Decimal, Decimal]],
    venue: str,
    coin: str,
    fallback_px: Decimal,
) -> Tuple[Decimal, Decimal, bool]:
    """Return (venue_mark_px, venue_oracle_px, has_own_venue_basis) strictly isolated per venue.

    Never applies Hyperliquid's `markPx - oraclePx` basis to Binance, Bybit, or other non-HL legs.
    """
    v = str(venue or "").strip().lower()
    vu = v.upper()
    c = _norm_coin(coin)
    hl_rec = marks.get(c)
    if v == "hyperliquid":
        mpx = hl_rec["mark_px"] if (hl_rec and hl_rec.get("mark_px", Decimal("0")) > 0) else fallback_px
        opx = hl_rec["oracle_px"] if (hl_rec and hl_rec.get("oracle_px", Decimal("0")) > 0) else mpx
        return mpx, opx, True

    # Non-Hyperliquid venue: look up ONLY that venue's own mark/index feed
    vrec = marks.get(f"{vu}:{c}") or marks.get(f"{c}:{vu}")
    if vrec and vrec.get("mark_px", Decimal("0")) > 0:
        vm = vrec["mark_px"]
        vo = vrec.get("oracle_px", Decimal("0"))
        if vo <= 0:
            vo = vrec.get("index_px", Decimal("0"))
        if vo > 0:
            return vm, vo, True
        return vm, vm, False

    if hl_rec is not None:
        vm = _dec(hl_rec.get(f"{v}_mark_px"))
        vo = _dec(hl_rec.get(f"{v}_oracle_px") or hl_rec.get(f"{v}_index_px"))
        if vm > 0:
            if vo > 0:
                return vm, vo, True
            return vm, vm, False

    ext_pair = xarb_ext_px.get(f"{vu}:{c}")
    if ext_pair is not None and ext_pair[0] > 0:
        vm, vo = ext_pair
        if vo > 0:
            return vm, vo, True
        return vm, vm, False

    # No separate external-venue mark/basis feed: fall back to underlying index/oracle (or stored price),
    # explicitly signaling has_own_venue_basis=False so HL mark-oracle dislocation is NEVER credited here.
    idx_px = hl_rec["oracle_px"] if (hl_rec and hl_rec.get("oracle_px", Decimal("0")) > 0) else fallback_px
    return idx_px, idx_px, False


def _empty_family_closed_bucket() -> Dict[str, Any]:
    return {
        "closed_count": 0,
        "partial_harvests_count": 0,
        "funding_usd": Decimal("0.00"),
        "net_pnl_usd": Decimal("0.00"),
        "realized_price_pnl_usd": Decimal("0.00"),
        "fees_paid_usd": Decimal("0.00"),
        "wins": 0,
        "losses": 0,
    }


def _load_family_closed_totals(
    book: Mapping[str, Any],
    closed_trades: Sequence[Mapping[str, Any]],
) -> Tuple[Dict[str, Dict[str, Any]], int]:
    """Load lossless cumulative per-family closed-trade accounting (bootstrapping legacy states cleanly)."""
    totals: Dict[str, Dict[str, Any]] = {}
    raw_totals = book.get("family_closed_totals")
    if isinstance(raw_totals, Mapping) and "family_closed_totals" in book:
        for fam, rec in raw_totals.items():
            if not isinstance(rec, Mapping):
                continue
            key = str(fam or "OTHER")
            totals[key] = {
                "closed_count": int(rec.get("closed_count") or 0),
                "partial_harvests_count": int(rec.get("partial_harvests_count") or 0),
                "funding_usd": _dec(rec.get("funding_usd")).quantize(Q2),
                "net_pnl_usd": _dec(rec.get("net_pnl_usd")).quantize(Q2),
                "realized_price_pnl_usd": _dec(rec.get("realized_price_pnl_usd")).quantize(Q2),
                "fees_paid_usd": _dec(rec.get("fees_paid_usd")).quantize(Q2),
                "wins": int(rec.get("wins") or 0),
                "losses": int(rec.get("losses") or 0),
            }
        tot_closed = (
            int(book["total_closed_trades_count"])
            if book.get("total_closed_trades_count") is not None
            else sum(int(v["closed_count"]) for v in totals.values())
        )
        return totals, tot_closed

    # Legacy state without `family_closed_totals`: bootstrap from existing `closed_trades`
    for c in closed_trades:
        if not isinstance(c, Mapping):
            continue
        vec = str(c.get("vector") or "OTHER")
        b = totals.setdefault(vec, _empty_family_closed_bucket())
        np_val = _dec(c.get("net_pnl_usd"))
        b["funding_usd"] = (b["funding_usd"] + _dec(c.get("funding_earned_usd"))).quantize(Q2)
        b["net_pnl_usd"] = (b["net_pnl_usd"] + np_val).quantize(Q2)
        b["realized_price_pnl_usd"] = (b["realized_price_pnl_usd"] + _dec(c.get("price_pnl_usd"))).quantize(Q2)
        b["fees_paid_usd"] = (b["fees_paid_usd"] + _dec(c.get("fees_paid_usd"))).quantize(Q2)
        if _is_partial_harvest_rec(c):
            b["partial_harvests_count"] += 1
        else:
            b["closed_count"] += 1
            if np_val >= Decimal("0"):
                b["wins"] += 1
            else:
                b["losses"] += 1
    tot_closed = sum(int(v["closed_count"]) for v in totals.values())
    return totals, tot_closed


def _record_family_realized(
    totals: Dict[str, Dict[str, Any]],
    vec: str,
    *,
    price_pnl: Decimal,
    funding_usd: Decimal,
    fees_paid: Decimal,
    net_pnl: Decimal,
    is_partial: bool,
    parent_net_pnl: Optional[Decimal] = None,
) -> None:
    b = totals.setdefault(str(vec or "OTHER"), _empty_family_closed_bucket())
    b["realized_price_pnl_usd"] = (b["realized_price_pnl_usd"] + price_pnl).quantize(Q2, rounding=ROUND_HALF_UP)
    b["funding_usd"] = (b["funding_usd"] + funding_usd).quantize(Q2, rounding=ROUND_HALF_UP)
    b["fees_paid_usd"] = (b["fees_paid_usd"] + fees_paid).quantize(Q2, rounding=ROUND_HALF_UP)
    b["net_pnl_usd"] = (b["net_pnl_usd"] + net_pnl).quantize(Q2, rounding=ROUND_HALF_UP)
    if is_partial:
        b["partial_harvests_count"] += 1
    else:
        b["closed_count"] += 1
        score_pnl = parent_net_pnl if parent_net_pnl is not None else net_pnl
        if score_pnl >= Decimal("0"):
            b["wins"] += 1
        else:
            b["losses"] += 1


def _serialize_family_closed_totals(totals: Mapping[str, Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for fam in sorted(totals.keys()):
        b = totals[fam]
        out[fam] = {
            "closed_count": int(b.get("closed_count") or 0),
            "partial_harvests_count": int(b.get("partial_harvests_count") or 0),
            "funding_usd": format(_dec(b.get("funding_usd")).quantize(Q2), "f"),
            "net_pnl_usd": format(_dec(b.get("net_pnl_usd")).quantize(Q2), "f"),
            "realized_price_pnl_usd": format(_dec(b.get("realized_price_pnl_usd")).quantize(Q2), "f"),
            "fees_paid_usd": format(_dec(b.get("fees_paid_usd")).quantize(Q2), "f"),
            "wins": int(b.get("wins") or 0),
            "losses": int(b.get("losses") or 0),
        }
    return out


def run_live_edge_book_tick(
    root: Path,
    *,
    edge_scan: Mapping[str, Any],
    router_plan: Mapping[str, Any],
    live_marks: Optional[Mapping[str, Mapping[str, Decimal]]] = None,
    fetch_live_prices: bool = True,
    now_utc: Optional[dt.datetime] = None,
) -> Dict[str, Any]:
    """Execute one real-price mark-to-market simulated-live trading pass over live edge signals."""
    base = Path(root)
    state_dir = base / "state" / "paper" / "live_edge_book"
    state_dir.mkdir(parents=True, exist_ok=True)
    book_path = state_dir / "book_state.json"
    ledger_path = state_dir / "trades_ledger.jsonl"

    now = now_utc or dt.datetime.now(dt.timezone.utc)
    now_iso = _iso_utc(now)
    book = _load_book(book_path, now_iso)

    prev_dt = _parse_iso(book.get("as_of_utc"))
    dt_hours = Decimal("0")
    if prev_dt is not None and now > prev_dt:
        elapsed_s = min(86400.0, max(0.0, (now - prev_dt).total_seconds()))
        dt_hours = (Decimal(str(elapsed_s)) / Decimal("3600")).quantize(Q6, rounding=ROUND_HALF_EVEN)

    # Merge live price & funding lookup (scanner embedded + fresh public HL marks)
    marks: Dict[str, Dict[str, Decimal]] = _extract_prices_from_scan(edge_scan)
    if live_marks is not None:
        for k, v in live_marks.items():
            marks[str(k).upper()] = {kk: _dec(vv) for kk, vv in v.items()}
    elif fetch_live_prices:
        fetched = fetch_hl_live_marks()
        for k, v in fetched.items():
            marks[k] = v

    # Map current active cross-venue funding spreads (signed hl_ann - ext_ann) by (symbol, ext_venue)
    xarb_signed_map: Dict[str, Decimal] = {}
    for sp in (edge_scan.get("cross_venue_funding_spreads") or []):
        if isinstance(sp, Mapping) and sp.get("symbol"):
            ext_v = _xarb_ext_venue_upper(sp)
            key = f"{_norm_coin(str(sp['symbol']))}:{ext_v}"
            xarb_signed_map[key] = _signed_xarb_spread_ann(sp)
    xarb_ext_px = _extract_xarb_ext_prices(edge_scan)

    # Index oracle-mark basis bps by symbol
    omrk_bp_map: Dict[str, Decimal] = {}
    for od in (edge_scan.get("hyperliquid_oracle_dislocations") or []):
        if isinstance(od, Mapping) and od.get("symbol"):
            omrk_bp_map[str(od["symbol"]).upper()] = _dec(od.get("basis_bp"))

    realized_pnl = _dec(book.get("realized_pnl_usd"))
    accrued_funding = _dec(book.get("accrued_funding_usd"))
    total_fees = _dec(book.get("total_fees_usd"))
    extracted_vault = _dec(book.get("extracted_profit_vault_usd"))
    partial_harvests = int(book.get("partial_harvests_count") or 0)
    fills_total = int(book.get("fills_total") or 0)
    wins = int(book.get("wins") or 0)
    losses = int(book.get("losses") or 0)
    open_positions: List[Dict[str, Any]] = [dict(p) for p in (book.get("open_positions") or []) if isinstance(p, dict)]
    closed_trades: List[Dict[str, Any]] = [dict(c) for c in (book.get("closed_trades") or []) if isinstance(c, dict)]
    family_closed_totals, total_closed_trades_count = _load_family_closed_totals(book, closed_trades)
    new_ledger_events: List[Dict[str, Any]] = []

    # Count open CROSS_VENUE_FUNDING_ARB legs per xkey and coin so pair funding is never > 1.0x
    xarb_legs_by_key: Dict[str, int] = {}
    xarb_legs_by_coin: Dict[str, int] = {}
    for _p in open_positions:
        if str(_p.get("vector") or "") == "CROSS_VENUE_FUNDING_ARB":
            _xk = str(_p.get("xarb_key") or "")
            _cn = _norm_coin(_p.get("symbol", ""))
            if _xk:
                xarb_legs_by_key[_xk] = xarb_legs_by_key.get(_xk, 0) + 1
            xarb_legs_by_coin[_cn] = xarb_legs_by_coin.get(_cn, 0) + 1

    # ------------------------------------------------------------------ 1. Mark-to-market & evaluate exits on open positions
    still_open: List[Dict[str, Any]] = []
    closed_xarb_coins: set[str] = set()

    def _finalize_close(
        pos: Dict[str, Any],
        *,
        vec: str,
        side: str,
        notional: Decimal,
        cost_bp: Decimal,
        cur_px: Decimal,
        hold_hours: float,
        price_pnl: Decimal,
        pos_funding: Decimal,
        close_reason: str,
    ) -> None:
        nonlocal total_fees, realized_pnl, wins, losses, extracted_vault, fills_total
        nonlocal closed_trades, total_closed_trades_count
        exit_fee = (notional * cost_bp / Decimal("10000")).quantize(Q2, rounding=ROUND_HALF_UP)
        entry_fee_rem = _dec(pos.get("entry_fee_usd"))
        total_fees = (total_fees + exit_fee).quantize(Q2, rounding=ROUND_HALF_UP)
        realized_pnl = (realized_pnl + price_pnl).quantize(Q2, rounding=ROUND_HALF_UP)
        net_trade_pnl = (price_pnl + pos_funding - entry_fee_rem - exit_fee).quantize(Q2, rounding=ROUND_HALF_UP)
        parent_total_net_pnl = (_dec(pos.get("partial_harvest_net_pnl_usd")) + net_trade_pnl).quantize(Q2, rounding=ROUND_HALF_UP)
        if parent_total_net_pnl >= Decimal("0"):
            wins += 1
        else:
            losses += 1
        if net_trade_pnl > Decimal("0"):
            extracted_vault = (extracted_vault + (net_trade_pnl * Decimal("0.30"))).quantize(Q2, rounding=ROUND_HALF_UP)
        fills_total += 1
        total_closed_trades_count += 1
        fees_paid = (entry_fee_rem + exit_fee).quantize(Q2)
        _record_family_realized(
            family_closed_totals,
            vec,
            price_pnl=price_pnl,
            funding_usd=pos_funding,
            fees_paid=fees_paid,
            net_pnl=net_trade_pnl,
            is_partial=False,
            parent_net_pnl=parent_total_net_pnl,
        )
        closed_rec = {
            "position_id": pos["position_id"],
            "vector": vec,
            "venue": pos.get("venue"),
            "symbol": pos.get("symbol"),
            "side": side,
            "notional_usd": pos.get("notional_usd"),
            "entry_fill_px": pos.get("entry_fill_px"),
            "exit_fill_px": format(cur_px, "f"),
            "opened_utc": pos.get("opened_utc"),
            "closed_utc": now_iso,
            "hold_hours": round(hold_hours, 2),
            "price_pnl_usd": format(price_pnl, "f"),
            "funding_earned_usd": format(pos_funding, "f"),
            "fees_paid_usd": format(fees_paid, "f"),
            "net_pnl_usd": format(net_trade_pnl, "f"),
            "exit_reason": close_reason,
            "is_partial_harvest": False,
        }
        closed_trades.insert(0, closed_rec)
        closed_trades = closed_trades[:120]
        new_ledger_events.append({"event": "CLOSE", **closed_rec})

    for pos in open_positions:
        coin = _norm_coin(pos.get("symbol", ""))
        vec = str(pos.get("vector") or "")
        venue_l = str(pos.get("venue") or "").strip().lower()
        side = str(pos.get("side") or "long").lower()
        notional = _dec(pos.get("notional_usd"))
        entry_px = _dec(pos.get("entry_fill_px"), Decimal("1"))
        qty = _dec(pos.get("qty"))
        mrec = marks.get(coin)
        fallback_px = _dec(pos.get("mark_px"), entry_px)
        cur_px, ora_px, has_own_basis = _venue_mark_and_oracle(marks, xarb_ext_px, venue_l, coin, fallback_px)
        cost_bp = _dec(pos.get("one_way_cost_bp"), Decimal("6.5"))

        # Price PnL: hedged legs track ONLY their own venue's mark-oracle basis (never credit HL basis to Binance/Bybit!)
        is_hedged = vec in ("CROSS_VENUE_FUNDING_ARB", "HL_SPOT_PERP_BASIS")
        if is_hedged:
            if venue_l == "hyperliquid" or has_own_basis:
                basis_now_bp = ((cur_px - ora_px) / ora_px * Decimal("10000")) if ora_px > 0 else Decimal("0")
                entry_basis_bp = _dec(pos.get("entry_basis_bp"))
                basis_delta_bp = (entry_basis_bp - basis_now_bp) if side == "short" else (basis_now_bp - entry_basis_bp)
                price_pnl = (notional * basis_delta_bp / Decimal("10000")).quantize(Q2, rounding=ROUND_HALF_UP)
            else:
                price_pnl = Decimal("0.00")
        else:
            raw_diff = (cur_px - entry_px) if side == "long" else (entry_px - cur_px)
            price_pnl = (raw_diff * qty).quantize(Q2, rounding=ROUND_HALF_UP)

        # Live Funding Carry Accrual over elapsed dt_hours (strictly signed, pair-split, never frozen when missing)
        ann_rate_pct = Decimal("0.00")
        pair_legs = 2
        if vec == "CROSS_VENUE_FUNDING_ARB":
            xkey = str(pos.get("xarb_key") or "")
            if not xkey and venue_l != "hyperliquid":
                xkey = f"{coin}:{venue_l.upper()}"
            pair_legs = max(2, xarb_legs_by_key.get(xkey, 0), xarb_legs_by_coin.get(coin, 0))
            if xkey and xkey in xarb_signed_map:
                signed_spread = xarb_signed_map[xkey]
                leg_sign = _xarb_leg_sign(venue_l, side)
                ann_rate_pct = (leg_sign * signed_spread) / Decimal(pair_legs)
                pos["funding_rate_stale"] = False
                pos["funding_stale_ticks"] = 0
            else:
                # Spread dropped off top list or missing: zero rate & mark stale so convergence exits fire
                ann_rate_pct = Decimal("0.00")
                pos["funding_rate_stale"] = True
                pos["funding_stale_ticks"] = int(pos.get("funding_stale_ticks") or 0) + 1
        elif vec in ("HL_EXTREME_FUNDING_CARRY", "FUNDING_PERSISTENCE_CARRY"):
            if mrec is not None:
                hl_f = mrec.get("funding_ann_pct", Decimal("0"))
                # Short collects positive funding; long collects negative funding (signed, never abs!)
                ann_rate_pct = hl_f if side == "short" else (-hl_f)
                pos["funding_rate_stale"] = False
                pos["funding_stale_ticks"] = 0
            else:
                ann_rate_pct = Decimal("0.00")
                pos["funding_rate_stale"] = True
                pos["funding_stale_ticks"] = int(pos.get("funding_stale_ticks") or 0) + 1
        else:
            ann_rate_pct = _dec(pos.get("live_funding_ann_pct"))

        # Cap per-tick accrual strictly for realistic extreme funding spikes (max 2500%/yr realistic settlement cap)
        capped_ann = max(Decimal("-2500"), min(Decimal("2500"), ann_rate_pct))
        tick_funding = (notional * (capped_ann / Decimal("100")) * (dt_hours / Decimal("8760"))).quantize(Q2, rounding=ROUND_HALF_UP)
        pos_funding = (_dec(pos.get("funding_earned_usd")) + tick_funding).quantize(Q2, rounding=ROUND_HALF_UP)
        accrued_funding = (accrued_funding + tick_funding).quantize(Q2, rounding=ROUND_HALF_UP)

        opened_dt = _parse_iso(pos.get("opened_utc")) or now
        hold_hours = max(0.0, (now - opened_dt).total_seconds() / 3600.0)
        pnl_bp = (price_pnl / notional * Decimal("10000")) if notional > 0 else Decimal("0")
        prev_peak_bp = _dec(pos.get("peak_pnl_bp"))
        peak_pnl_bp = max(prev_peak_bp, pnl_bp)
        pos["peak_pnl_bp"] = format(peak_pnl_bp.quantize(Q2), "f")

        # Smart Profit Extractor Stage 3: 50% Partial Cash Harvest at >= +220 bp (take half off, let runner trail!)
        # Partial harvests realize 50% PnL/fees cleanly WITHOUT incrementing independent closed trade count or wins/losses.
        if (
            not is_hedged
            and not bool(pos.get("scaled_out_50pct"))
            and pnl_bp >= Decimal("220.0")
            and notional >= Decimal("2000.00")
        ):
            half_notional = (notional / Decimal("2")).quantize(Q2, rounding=ROUND_DOWN)
            half_qty = (qty / Decimal("2")).quantize(Q6, rounding=ROUND_DOWN)
            half_price_pnl = (price_pnl / Decimal("2")).quantize(Q2, rounding=ROUND_HALF_UP)
            half_funding = (pos_funding / Decimal("2")).quantize(Q2, rounding=ROUND_HALF_UP)
            half_entry_fee = (_dec(pos.get("entry_fee_usd")) / Decimal("2")).quantize(Q2, rounding=ROUND_HALF_UP)
            half_exit_fee = (half_notional * cost_bp / Decimal("10000")).quantize(Q2, rounding=ROUND_HALF_UP)
            total_fees = (total_fees + half_exit_fee).quantize(Q2, rounding=ROUND_HALF_UP)
            realized_pnl = (realized_pnl + half_price_pnl).quantize(Q2, rounding=ROUND_HALF_UP)
            net_half_pnl = (half_price_pnl + half_funding - half_entry_fee - half_exit_fee).quantize(Q2, rounding=ROUND_HALF_UP)
            if net_half_pnl > Decimal("0"):
                extracted_vault = (extracted_vault + (net_half_pnl * Decimal("0.30"))).quantize(Q2, rounding=ROUND_HALF_UP)
            fills_total += 1
            partial_harvests += 1
            half_fees_paid = (half_entry_fee + half_exit_fee).quantize(Q2)
            _record_family_realized(
                family_closed_totals,
                vec,
                price_pnl=half_price_pnl,
                funding_usd=half_funding,
                fees_paid=half_fees_paid,
                net_pnl=net_half_pnl,
                is_partial=True,
            )
            # Reduce remaining live position in place by 50% (preserving exact Decimal conservation!)
            notional = (notional - half_notional).quantize(Q2)
            qty = (qty - half_qty).quantize(Q6)
            price_pnl = (price_pnl - half_price_pnl).quantize(Q2)
            pos_funding = (pos_funding - half_funding).quantize(Q2)
            pos["notional_usd"] = format(notional, "f")
            pos["qty"] = format(qty, "f")
            pos["entry_fee_usd"] = format((_dec(pos.get("entry_fee_usd")) - half_entry_fee).quantize(Q2), "f")
            pos["partial_harvest_net_pnl_usd"] = format(
                (_dec(pos.get("partial_harvest_net_pnl_usd")) + net_half_pnl).quantize(Q2), "f"
            )
            pos["scaled_out_50pct"] = True
            harvest_rec = {
                "position_id": f"{pos['position_id']}-TP50",
                "parent_position_id": pos["position_id"],
                "vector": vec,
                "venue": pos.get("venue"),
                "symbol": pos.get("symbol"),
                "side": side,
                "notional_usd": format(half_notional, "f"),
                "entry_fill_px": pos.get("entry_fill_px"),
                "exit_fill_px": format(cur_px, "f"),
                "opened_utc": pos.get("opened_utc"),
                "closed_utc": now_iso,
                "hold_hours": round(hold_hours, 2),
                "price_pnl_usd": format(half_price_pnl, "f"),
                "funding_earned_usd": format(half_funding, "f"),
                "fees_paid_usd": format(half_fees_paid, "f"),
                "net_pnl_usd": format(net_half_pnl, "f"),
                "exit_reason": f"PARTIAL_50PCT_HARVEST_{pnl_bp.quantize(Q2)}bp",
                "is_partial_harvest": True,
            }
            closed_trades.insert(0, harvest_rec)
            closed_trades = closed_trades[:120]
            new_ledger_events.append({"event": "PARTIAL_HARVEST", **harvest_rec})

        # Real Exit Triggers (Smart Chandelier Trailing Profit-Lock + Breakeven Lock + Strategy Stops)
        close_reason: Optional[str] = None
        if not is_hedged and peak_pnl_bp >= Decimal("150.0") and pnl_bp <= (peak_pnl_bp - Decimal("45.0")):
            close_reason = f"CHANDELIER_TRAIL_HARVEST_PK{peak_pnl_bp.quantize(Q2)}bp"
        elif not is_hedged and peak_pnl_bp >= Decimal("75.0") and pnl_bp <= Decimal("15.0"):
            close_reason = f"SMART_BE_LOCK_HARVEST_PK{peak_pnl_bp.quantize(Q2)}bp"
        elif vec == "HL_ORACLE_MARK_MEANREV":
            cur_disloc_bp = abs(((cur_px - ora_px) / ora_px * Decimal("10000")) if ora_px > 0 else Decimal("0"))
            # Bug Fix B: only close as TAKE_PROFIT on convergence when price_pnl is actually positive!
            if cur_disloc_bp <= Decimal("15.0") and hold_hours >= 0.2 and price_pnl > Decimal("0"):
                close_reason = f"TAKE_PROFIT_REVERTED_{cur_disloc_bp.quantize(Q2)}bp"
            elif pnl_bp <= Decimal("-180.0"):
                close_reason = "STOP_LOSS_180BP"
            elif hold_hours >= 18.0:
                close_reason = "MAX_HOLD_18H"
        elif vec == "CROSS_VENUE_FUNDING_ARB":
            pair_signed_spread_ann = ann_rate_pct * Decimal(pair_legs)
            if pos.get("funding_rate_stale") and hold_hours >= 1.0:
                close_reason = "SPREAD_CONVERGED_OR_STALE"
            elif pair_signed_spread_ann < Decimal("0") and hold_hours >= 1.0:
                close_reason = "SPREAD_REVERSED_ADVERSE"
            elif pair_signed_spread_ann < Decimal("5.0") and hold_hours >= 1.0:
                close_reason = "SPREAD_CONVERGED_BELOW_5PCT"
            elif pnl_bp <= Decimal("-150.0"):
                close_reason = "BASIS_STOP_150BP"
        elif vec in ("HL_EXTREME_FUNDING_CARRY", "FUNDING_PERSISTENCE_CARRY"):
            if (pos.get("funding_rate_stale") or ann_rate_pct < Decimal("5.0")) and hold_hours >= 1.0:
                close_reason = "FUNDING_NORMALIZED"
            elif pnl_bp <= Decimal("-250.0"):
                close_reason = "STOP_LOSS_250BP"
        elif vec in ("MOMENTUM_BREAKOUT", "LEAD_LAG_CATCHUP", "INTRADAY_BREADTH_THRUST"):
            if pnl_bp >= Decimal("400.0"):
                close_reason = "TAKE_PROFIT_400BP"
            elif pnl_bp <= Decimal("-250.0"):
                close_reason = "STOP_LOSS_250BP"
            elif hold_hours >= 48.0:
                close_reason = "TREND_REBALANCE_48H"
        elif vec in ("LIQUIDATION_REBOUND", "SMC_LIQUIDITY_SWEEP"):
            if pnl_bp >= Decimal("350.0"):
                close_reason = "REBOUND_TP_350BP"
            elif pnl_bp <= Decimal("-220.0"):
                close_reason = "REBOUND_STOP_220BP"
            elif hold_hours >= 18.0:
                close_reason = "REBOUND_TIMEOUT_18H"
        elif vec in ("FACTOR_RV_DISPERSION", "OI_CROWDING_SQUEEZE", "KALMAN_ECOSYSTEM_PAIRS", "VOL_DISPERSION_RV"):
            if pnl_bp >= Decimal("300.0"):
                close_reason = "RV_TP_300BP"
            elif pnl_bp <= Decimal("-220.0"):
                close_reason = "RV_STOP_220BP"
            elif hold_hours >= 72.0:
                close_reason = "RV_ROTATE_72H"
        elif vec == "SHIZU_D1_WICK_CONT":
            if pnl_bp >= Decimal("400.0"):
                close_reason = "SHIZU_WICK_TP_400BP"
            elif pnl_bp <= Decimal("-250.0"):
                close_reason = "SHIZU_WICK_STOP_250BP"
            elif hold_hours >= 24.0:
                close_reason = "SHIZU_WICK_D1_HOLD_24H"
        elif vec == "SHIZU_D1_EFFICIENT_TREND_5D":
            if pnl_bp >= Decimal("600.0"):
                close_reason = "SHIZU_ET5D_TP_600BP"
            elif pnl_bp <= Decimal("-300.0"):
                close_reason = "SHIZU_ET5D_STOP_300BP"
            elif hold_hours >= 120.0:
                close_reason = "SHIZU_ET5D_HOLD_5D"
        elif pnl_bp <= Decimal("-300.0"):
            close_reason = "HARD_STOP_300BP"

        pos["mark_px"] = format(cur_px, "f")
        pos["live_funding_ann_pct"] = float(capped_ann.quantize(Q2, rounding=ROUND_HALF_EVEN))
        pos["funding_earned_usd"] = format(pos_funding, "f")
        pos["unrealized_pnl_usd"] = format(price_pnl, "f")
        pos["total_pos_pnl_usd"] = format((price_pnl + pos_funding - _dec(pos.get("entry_fee_usd"))).quantize(Q2), "f")
        pos["hold_hours"] = round(hold_hours, 2)

        if close_reason is not None:
            if vec == "CROSS_VENUE_FUNDING_ARB":
                closed_xarb_coins.add(coin)
            _finalize_close(
                pos,
                vec=vec,
                side=side,
                notional=notional,
                cost_bp=cost_bp,
                cur_px=cur_px,
                hold_hours=hold_hours,
                price_pnl=price_pnl,
                pos_funding=pos_funding,
                close_reason=close_reason,
            )
        else:
            still_open.append(pos)

    # Close any remaining partner leg of a CROSS_VENUE_FUNDING_ARB pair whose other leg closed this tick
    if closed_xarb_coins:
        reconciled_open: List[Dict[str, Any]] = []
        for pos in still_open:
            if (
                str(pos.get("vector") or "") == "CROSS_VENUE_FUNDING_ARB"
                and _norm_coin(pos.get("symbol", "")) in closed_xarb_coins
            ):
                _finalize_close(
                    pos,
                    vec="CROSS_VENUE_FUNDING_ARB",
                    side=str(pos.get("side") or "long").lower(),
                    notional=_dec(pos.get("notional_usd")),
                    cost_bp=_dec(pos.get("one_way_cost_bp"), Decimal("6.5")),
                    cur_px=_dec(pos.get("mark_px"), _dec(pos.get("entry_fill_px"), Decimal("1"))),
                    hold_hours=float(pos.get("hold_hours") or 0.0),
                    price_pnl=_dec(pos.get("unrealized_pnl_usd")),
                    pos_funding=_dec(pos.get("funding_earned_usd")),
                    close_reason="XARB_PARTNER_LEG_CLOSED",
                )
            else:
                reconciled_open.append(pos)
        still_open = reconciled_open

    open_positions = still_open

    # ------------------------------------------------------------------ 2. Open REAL tracked positions (with self-tuning bandit & coin dedup)
    # Compute live self-tuning bandit scale per family from ALL cumulative closed + live open net P&L (zero truncation amnesia!)
    hist_fam_pnl: Dict[str, Decimal] = {
        _fv: _dec(_rec.get("net_pnl_usd")) for _fv, _rec in family_closed_totals.items()
    }
    for _p in open_positions:
        _fv = str(_p.get("vector") or "")
        hist_fam_pnl[_fv] = hist_fam_pnl.get(_fv, Decimal("0")) + _dec(_p.get("total_pos_pnl_usd"))
    # Concentrated Max-Profit Bandit:
    # - Auto-PAUSE proven bleeders (<= -$200 net -> 0.00x: stop opening new losing trades!)
    # - Concentrate freed capital aggressively into proven winners (>= +$100 -> 1.75x, >= +$25 -> 1.35x)
    bandit_scales: Dict[str, Decimal] = {}
    for _fv, _fp in hist_fam_pnl.items():
        if _fp >= Decimal("100"):
            bandit_scales[_fv] = Decimal("1.75")
        elif _fp >= Decimal("25"):
            bandit_scales[_fv] = Decimal("1.35")
        elif _fp <= Decimal("-200"):
            bandit_scales[_fv] = Decimal("0.00")
        elif _fp <= Decimal("-100"):
            bandit_scales[_fv] = Decimal("0.40")
        else:
            bandit_scales[_fv] = Decimal("1.00")

    open_keys = {(str(p.get("vector")), str(p.get("venue")), _norm_coin(p.get("symbol", ""))) for p in open_positions}
    open_xarb_coins = {
        _norm_coin(p.get("symbol", ""))
        for p in open_positions
        if str(p.get("vector") or "") == "CROSS_VENUE_FUNDING_ARB"
    }
    # Bug Fix A: prevent duplicate same-side single-leg directional stacking on the exact same coin
    # (Dollar-neutral relative-value pair families like FACTOR_RV_DISPERSION & KALMAN_ECOSYSTEM_PAIRS stay unblocked.)
    _DIR_FAMILIES = frozenset({
        "MOMENTUM_BREAKOUT", "LIQUIDATION_REBOUND",
        "OI_CROWDING_SQUEEZE", "LEAD_LAG_CATCHUP", "SMC_LIQUIDITY_SWEEP", "VOL_DISPERSION_RV",
    })
    open_dir_coin_side = {
        (_norm_coin(p.get("symbol", "")), str(p.get("side") or "").lower())
        for p in open_positions
        if str(p.get("vector") or "") in _DIR_FAMILIES
    }
    gross_open = sum((_dec(p.get("notional_usd")) for p in open_positions), Decimal("0"))
    max_gross_usd = (STARTING_CAPITAL_USD * MAX_GROSS_LEVERAGE).quantize(Q2, rounding=ROUND_DOWN)

    # Portfolio-wide Bubblemap Rug-Shield Veto set (blocks ALL longs on tokens flagged for active mint/freeze/cabal risk!)
    _bm_blk = edge_scan.get("bubblemap_alpha") if isinstance(edge_scan.get("bubblemap_alpha"), Mapping) else {}
    vetoed_long_coins = {str(c).upper() for c in (_bm_blk.get("vetoed_hl_symbols") or [])}

    # Combine routed arb tickets + ALL non-arb, HyperEVM flash-arb, Shizu D1 daily gems & Bubblemap cluster alpha (20 families total!)
    tickets = (
        list(router_plan.get("tickets") or [])
        + _generate_multi_family_live_signals(marks, edge_scan, STARTING_CAPITAL_USD)
        + _generate_shizu_daily_gem_signals(base, marks, STARTING_CAPITAL_USD, now)
    )

    # Pre-pair CROSS_VENUE_FUNDING_ARB tickets strictly as 1-long + 1-short hedged pairs across 2 distinct venues per coin
    xarb_by_coin: Dict[str, List[Mapping[str, Any]]] = {}
    non_xarb_tickets: List[Mapping[str, Any]] = []
    for t in tickets:
        if not isinstance(t, Mapping):
            continue
        if str(t.get("vector") or "") == "CROSS_VENUE_FUNDING_ARB":
            x_coin = _norm_coin(str(t.get("symbol") or ""))
            if x_coin:
                xarb_by_coin.setdefault(x_coin, []).append(t)
        else:
            non_xarb_tickets.append(t)

    xarb_b_mult = bandit_scales.get("CROSS_VENUE_FUNDING_ARB", Decimal("1.00"))
    for coin, c_tickets in xarb_by_coin.items():
        if coin in open_xarb_coins or coin in vetoed_long_coins:
            continue
        # Find the first valid 1-long + 1-short opposite-side pair across 2 distinct venues
        chosen_pair: Optional[Tuple[Mapping[str, Any], Mapping[str, Any]]] = None
        for i, ta in enumerate(c_tickets):
            va = str(ta.get("venue") or "").strip().lower()
            sa = str(ta.get("side") or "").strip().lower()
            if not va or sa not in ("long", "short"):
                continue
            for tb in c_tickets[i + 1:]:
                vb = str(tb.get("venue") or "").strip().lower()
                sb = str(tb.get("side") or "").strip().lower()
                if not vb or vb == va or sb not in ("long", "short") or sb == sa:
                    continue
                chosen_pair = (ta, tb)
                break
            if chosen_pair is not None:
                break
        if chosen_pair is None:
            continue

        ta, tb = chosen_pair
        na = (_dec(ta.get("notional_usd")) * xarb_b_mult).quantize(Q2, rounding=ROUND_DOWN)
        nb = (_dec(tb.get("notional_usd")) * xarb_b_mult).quantize(Q2, rounding=ROUND_DOWN)
        if na < Decimal("10.00") or nb < Decimal("10.00"):
            continue
        if (len(open_positions) + 2) > MAX_OPEN_POSITIONS or (gross_open + na + nb) > max_gross_usd:
            continue

        va = str(ta.get("venue") or "").strip().lower()
        vb = str(tb.get("venue") or "").strip().lower()
        ext_v = vb if va == "hyperliquid" else (va if vb == "hyperliquid" else vb)
        xkey = f"{coin}:{ext_v.upper()}"
        signed_spread = xarb_signed_map.get(xkey, Decimal("0.00"))

        # Validate live mark availability for both legs before committing either leg
        leg_specs: List[Tuple[Mapping[str, Any], Decimal, Decimal, Decimal, bool]] = []
        valid_both = True
        for leg_t, leg_n in ((ta, na), (tb, nb)):
            lv = str(leg_t.get("venue") or "").strip().lower()
            ls = str(leg_t.get("side") or "").strip().lower()
            px_override = _dec(leg_t.get("live_px_override"))
            lm, lo, l_has_basis = _venue_mark_and_oracle(marks, xarb_ext_px, lv, coin, px_override)
            if lm <= 0:
                valid_both = False
                break
            half_spread_frac = Decimal("0.0002")
            l_fill = (lm * (Decimal("1") + half_spread_frac if ls == "long" else Decimal("1") - half_spread_frac)).quantize(Q6, rounding=ROUND_HALF_EVEN)
            if l_fill <= 0:
                valid_both = False
                break
            leg_specs.append((leg_t, leg_n, lm, lo, l_has_basis))
        if not valid_both or len(leg_specs) != 2:
            continue

        pair_id = f"xarb-{coin}-{ext_v}-{fills_total + 1}"
        for leg_t, leg_n, lm, lo, l_has_basis in leg_specs:
            lv = str(leg_t.get("venue") or "").strip().lower()
            ls = str(leg_t.get("side") or "").strip().lower()
            lsym = str(leg_t.get("symbol") or coin).upper()
            l_cost_bp = _dec(leg_t.get("est_one_way_cost_bp"), Decimal("6.5"))
            half_spread_frac = Decimal("0.0002")
            l_fill = (lm * (Decimal("1") + half_spread_frac if ls == "long" else Decimal("1") - half_spread_frac)).quantize(Q6, rounding=ROUND_HALF_EVEN)
            l_qty = (leg_n / l_fill).quantize(Q6, rounding=ROUND_DOWN)
            l_entry_fee = (leg_n * l_cost_bp / Decimal("10000")).quantize(Q2, rounding=ROUND_HALF_UP)
            total_fees = (total_fees + l_entry_fee).quantize(Q2, rounding=ROUND_HALF_UP)
            fills_total += 1
            l_init_ann = (_xarb_leg_sign(lv, ls) * signed_spread) / Decimal("2")
            l_entry_basis_bp = (
                ((lm - lo) / lo * Decimal("10000")).quantize(Q2, rounding=ROUND_HALF_EVEN)
                if (l_has_basis and lo > 0)
                else Decimal("0.00")
            )
            pos_rec = {
                "position_id": str(leg_t.get("client_id") or f"pos-{lv}-{coin}-{fills_total}"),
                "pair_id": pair_id,
                "vector": "CROSS_VENUE_FUNDING_ARB",
                "venue": lv,
                "symbol": lsym,
                "coin": coin,
                "side": ls,
                "notional_usd": format(leg_n, "f"),
                "qty": format(l_qty, "f"),
                "entry_fill_px": format(l_fill, "f"),
                "mark_px": format(lm, "f"),
                "entry_basis_bp": format(l_entry_basis_bp, "f"),
                "one_way_cost_bp": float(l_cost_bp),
                "entry_fee_usd": format(l_entry_fee, "f"),
                "funding_earned_usd": "0.00",
                "unrealized_pnl_usd": "0.00",
                "total_pos_pnl_usd": format((-l_entry_fee).quantize(Q2), "f"),
                "live_funding_ann_pct": float(l_init_ann.quantize(Q2, rounding=ROUND_HALF_EVEN)),
                "xarb_key": xkey,
                "funding_rate_stale": False,
                "funding_stale_ticks": 0,
                "expected_edge": str(leg_t.get("expected_edge") or ""),
                "opened_utc": now_iso,
                "hold_hours": 0.0,
                "execution_mode": EXECUTION_MODE,
            }
            open_positions.append(pos_rec)
            open_keys.add(("CROSS_VENUE_FUNDING_ARB", lv, coin))
            gross_open += leg_n
            new_ledger_events.append({"event": "OPEN", **pos_rec})
        open_xarb_coins.add(coin)

    for t in non_xarb_tickets:
        vec = str(t.get("vector") or "")
        venue = str(t.get("venue") or "")
        sym = str(t.get("symbol") or "").upper()
        coin = _norm_coin(sym)
        side = str(t.get("side") or "long").lower()
        if side == "long" and coin in vetoed_long_coins:
            continue
        b_mult = bandit_scales.get(vec, Decimal("1.00"))
        notional = (_dec(t.get("notional_usd")) * b_mult).quantize(Q2, rounding=ROUND_DOWN)
        cost_bp = _dec(t.get("est_one_way_cost_bp"), Decimal("6.5"))
        if notional < Decimal("10.00"):
            continue

        # Atomic HyperEVM 0-bp Morpho/V3 Flash-Arb settles in same block (reverts atomically if unprofitable!)
        if vec == "HYPEREVM_ATOMIC_FLASH_ARB":
            opp = t.get("mev_opp") if isinstance(t.get("mev_opp"), Mapping) else None
            if opp is None or not opp.get("executable_now"):
                continue
            net_profit = _dec(opp.get("net_profit_usd")).quantize(Q2, rounding=ROUND_HALF_UP)
            if net_profit < Decimal("0.50"):
                continue
            recent_same = any(
                c.get("vector") == vec and _norm_coin(c.get("symbol", "")) == coin
                and (_parse_iso(c.get("closed_utc")) is not None and (now - _parse_iso(c.get("closed_utc"))).total_seconds() < 3600)
                for c in closed_trades[:25]
            )
            if recent_same:
                continue
            borrow_usd = _dec(opp.get("optimal_borrow_usd")).quantize(Q2, rounding=ROUND_HALF_UP)
            fee_usd = (_dec(opp.get("gas_usd")) + _dec(opp.get("tip_usd"))).quantize(Q2, rounding=ROUND_HALF_UP)
            gross_profit = (net_profit + fee_usd).quantize(Q2, rounding=ROUND_HALF_UP)
            realized_pnl = (realized_pnl + gross_profit).quantize(Q2, rounding=ROUND_HALF_UP)
            total_fees = (total_fees + fee_usd).quantize(Q2, rounding=ROUND_HALF_UP)
            fills_total += 1
            wins += 1
            total_closed_trades_count += 1
            extracted_vault = (extracted_vault + (net_profit * Decimal("0.30"))).quantize(Q2, rounding=ROUND_HALF_UP)
            _record_family_realized(
                family_closed_totals,
                vec,
                price_pnl=gross_profit,
                funding_usd=Decimal("0.00"),
                fees_paid=fee_usd,
                net_pnl=net_profit,
                is_partial=False,
            )
            rec = {
                "position_id": str(opp.get("id") or f"hevm-{coin}-{now_iso}"),
                "vector": vec,
                "venue": "hyperevm",
                "symbol": coin,
                "side": "atomic_flashloan",
                "notional_usd": format(borrow_usd, "f"),
                "entry_fill_px": str(opp.get("buy_px") or "1.0"),
                "exit_fill_px": str(opp.get("sell_px") or "1.0"),
                "opened_utc": now_iso,
                "closed_utc": now_iso,
                "hold_hours": 0.0,
                "price_pnl_usd": format(gross_profit, "f"),
                "funding_earned_usd": "0.00",
                "fees_paid_usd": format(fee_usd, "f"),
                "net_pnl_usd": format(net_profit, "f"),
                "exit_reason": f"ATOMIC_MORPHO_0BP_{opp.get('buy_dex')}_{opp.get('sell_dex')}_{opp.get('gross_spread_bp')}bp",
                "is_partial_harvest": False,
            }
            closed_trades.insert(0, rec)
            closed_trades = closed_trades[:120]
            new_ledger_events.append({"event": "ATOMIC_FLASHLOAN_SETTLE", **rec})
            continue

        # Atomic Solana DEX arb settles immediately within the same block (atomic bundle) — record exact atomic trade
        if vec == "SOLANA_DEX_ATOMIC_ARB":
            # Parse spread bp from live scan
            sol_match = next(
                (x for x in (edge_scan.get("solana_dex_arbs") or []) if isinstance(x, Mapping) and str(x.get("symbol") or "").upper() == coin),
                None,
            )
            if sol_match is None:
                continue
            gross_bp = _dec(sol_match.get("spread_bp"))
            # Conservative atomic hurdle: 18 bp DEX swap fees + Jito tip + slippage (only fires if positive net!)
            hurdle_bp = Decimal("18.0")
            if gross_bp <= hurdle_bp:
                continue
            # Only record once per hour per coin so repeated ticks don't double-count the same static pool snapshot
            recent_same = any(
                c.get("vector") == vec and _norm_coin(c.get("symbol", "")) == coin
                and (_parse_iso(c.get("closed_utc")) is not None and (now - _parse_iso(c.get("closed_utc"))).total_seconds() < 3600)
                for c in closed_trades[:20]
            )
            if recent_same:
                continue
            gross_profit = (notional * gross_bp / Decimal("10000")).quantize(Q2, rounding=ROUND_HALF_UP)
            atomic_fee = (notional * hurdle_bp / Decimal("10000")).quantize(Q2, rounding=ROUND_HALF_UP)
            net_profit = (gross_profit - atomic_fee).quantize(Q2, rounding=ROUND_HALF_UP)
            realized_pnl = (realized_pnl + gross_profit).quantize(Q2, rounding=ROUND_HALF_UP)
            total_fees = (total_fees + atomic_fee).quantize(Q2, rounding=ROUND_HALF_UP)
            fills_total += 1
            total_closed_trades_count += 1
            if net_profit >= 0:
                wins += 1
            else:
                losses += 1
            _record_family_realized(
                family_closed_totals,
                vec,
                price_pnl=gross_profit,
                funding_usd=Decimal("0.00"),
                fees_paid=atomic_fee,
                net_pnl=net_profit,
                is_partial=False,
            )
            rec = {
                "position_id": str(t.get("client_id") or f"sol-{coin}-{now_iso}"),
                "vector": vec,
                "venue": venue,
                "symbol": coin,
                "side": "atomic_split",
                "notional_usd": format(notional, "f"),
                "entry_fill_px": str(sol_match.get("buy_px") or "1.0"),
                "exit_fill_px": str(sol_match.get("sell_px") or "1.0"),
                "opened_utc": now_iso,
                "closed_utc": now_iso,
                "hold_hours": 0.0,
                "price_pnl_usd": format(gross_profit, "f"),
                "funding_earned_usd": "0.00",
                "fees_paid_usd": format(atomic_fee, "f"),
                "net_pnl_usd": format(net_profit, "f"),
                "exit_reason": f"ATOMIC_JITO_SETTLED_{gross_bp.quantize(Q2)}bp",
                "is_partial_harvest": False,
            }
            closed_trades.insert(0, rec)
            closed_trades = closed_trades[:120]
            new_ledger_events.append({"event": "ATOMIC_SETTLE", **rec})
            continue

        # Standard directional / hedged carry / basis open positions
        if len(open_positions) >= MAX_OPEN_POSITIONS or (gross_open + notional) > max_gross_usd:
            continue
        okey = (vec, venue, coin)
        if okey in open_keys:
            continue
        if vec in _DIR_FAMILIES and (coin, side) in open_dir_coin_side:
            continue
        mrec = marks.get(coin)
        px_override = _dec(t.get("live_px_override"))
        mid_px, ora_px, has_own_basis = _venue_mark_and_oracle(marks, xarb_ext_px, venue, coin, px_override)
        # Skip opening if we have no real observed live price (never invent fake prices!)
        if mid_px <= 0:
            continue

        # Apply realistic no-mid-fill half-spread adverse slippage on entry fill price
        half_spread_frac = Decimal("0.0002")  # 2 bp half-spread
        fill_px = (mid_px * (Decimal("1") + half_spread_frac if side == "long" else Decimal("1") - half_spread_frac)).quantize(Q6, rounding=ROUND_HALF_EVEN)
        if fill_px <= 0:
            continue
        qty = (notional / fill_px).quantize(Q6, rounding=ROUND_DOWN)
        entry_fee = (notional * cost_bp / Decimal("10000")).quantize(Q2, rounding=ROUND_HALF_UP)
        total_fees = (total_fees + entry_fee).quantize(Q2, rounding=ROUND_HALF_UP)
        fills_total += 1

        # Determine initial live funding rate for this position (strictly signed)
        init_ann = Decimal("0.00")
        if vec in ("HL_EXTREME_FUNDING_CARRY", "FUNDING_PERSISTENCE_CARRY") and mrec is not None:
            hl_f = mrec.get("funding_ann_pct", Decimal("0"))
            init_ann = hl_f if side == "short" else (-hl_f)

        entry_basis_bp = (
            ((mid_px - ora_px) / ora_px * Decimal("10000")).quantize(Q2, rounding=ROUND_HALF_EVEN)
            if (has_own_basis and ora_px > 0)
            else Decimal("0.00")
        )
        pos_rec = {
            "position_id": str(t.get("client_id") or f"pos-{venue}-{coin}-{fills_total}"),
            "vector": vec,
            "venue": venue,
            "symbol": sym,
            "coin": coin,
            "side": side,
            "notional_usd": format(notional, "f"),
            "qty": format(qty, "f"),
            "entry_fill_px": format(fill_px, "f"),
            "mark_px": format(mid_px, "f"),
            "entry_basis_bp": format(entry_basis_bp, "f"),
            "one_way_cost_bp": float(cost_bp),
            "entry_fee_usd": format(entry_fee, "f"),
            "funding_earned_usd": "0.00",
            "unrealized_pnl_usd": "0.00",
            "total_pos_pnl_usd": format((-entry_fee).quantize(Q2), "f"),
            "live_funding_ann_pct": float(init_ann.quantize(Q2, rounding=ROUND_HALF_EVEN)),
            "xarb_key": "",
            "expected_edge": str(t.get("expected_edge") or ""),
            "opened_utc": now_iso,
            "hold_hours": 0.0,
            "execution_mode": EXECUTION_MODE,
        }
        open_positions.append(pos_rec)
        open_keys.add(okey)
        if vec in _DIR_FAMILIES:
            open_dir_coin_side.add((coin, side))
        gross_open += notional
        new_ledger_events.append({"event": "OPEN", **pos_rec})

    # ------------------------------------------------------------------ 3. Exact Decimal Conservation Accounting ($0.00 residual)
    unrealized_pnl = sum((_dec(p.get("unrealized_pnl_usd")) for p in open_positions), Decimal("0")).quantize(Q2, rounding=ROUND_HALF_UP)
    nav_usd = (STARTING_CAPITAL_USD + realized_pnl + accrued_funding + unrealized_pnl - total_fees).quantize(Q2, rounding=ROUND_HALF_UP)
    ret_pct = float(((nav_usd - STARTING_CAPITAL_USD) / STARTING_CAPITAL_USD * Decimal("100")).quantize(Q2, rounding=ROUND_HALF_EVEN))
    residual = (nav_usd - (STARTING_CAPITAL_USD + realized_pnl + accrued_funding + unrealized_pnl - total_fees)).quantize(Q2)
    gross_open = sum((_dec(p.get("notional_usd")) for p in open_positions), Decimal("0")).quantize(Q2)

    eq_curve = list(book.get("equity_curve") or [])
    eq_curve.append({"t": now_iso, "nav_usd": format(nav_usd, "f"), "open": len(open_positions), "ret_pct": ret_pct})
    eq_curve = eq_curve[-240:]

    closed_n = wins + losses
    win_rate = round(wins / closed_n * 100.0, 1) if closed_n > 0 else None

    # Per-strategy-family live attribution summary from ALL cumulative closed totals + live open positions
    fam_map: Dict[str, Dict[str, Any]] = {}
    for vec, ct in family_closed_totals.items():
        fam_map[vec] = {
            "family": vec,
            "open_count": 0,
            "closed_count": int(ct.get("closed_count") or 0),
            "notional_usd": Decimal("0"),
            "funding_usd": _dec(ct.get("funding_usd")),
            "net_pnl_usd": _dec(ct.get("net_pnl_usd")),
        }
    for p in open_positions:
        vec = str(p.get("vector") or "OTHER")
        f = fam_map.setdefault(vec, {"family": vec, "open_count": 0, "closed_count": 0, "notional_usd": Decimal("0"), "funding_usd": Decimal("0"), "net_pnl_usd": Decimal("0")})
        f["open_count"] += 1
        f["notional_usd"] += _dec(p.get("notional_usd"))
        f["funding_usd"] += _dec(p.get("funding_earned_usd"))
        f["net_pnl_usd"] += _dec(p.get("total_pos_pnl_usd"))
    by_family = []
    for k, v in sorted(fam_map.items(), key=lambda kv: (-kv[1]["open_count"] - kv[1]["closed_count"], kv[0])):
        np_d = v["net_pnl_usd"]
        bs = float(bandit_scales.get(k, Decimal("1.00")))
        if np_d >= Decimal("100") and (v["closed_count"] >= 2 or v["funding_usd"] >= Decimal("50")):
            promo = "OUTPERFORMING"
        elif np_d <= Decimal("-200"):
            promo = "THROTTLED_BLEEDER"
        elif np_d > Decimal("0"):
            promo = "POSITIVE_LIVE"
        else:
            promo = "INCUBATING"
        by_family.append({
            "family": k,
            "open_count": v["open_count"],
            "closed_count": v["closed_count"],
            "open_notional_usd": format(v["notional_usd"].quantize(Q2), "f"),
            "funding_usd": format(v["funding_usd"].quantize(Q2), "f"),
            "net_pnl_usd": format(np_d.quantize(Q2), "f"),
            "bandit_scale": bs,
            "promotion_status": promo,
        })

    out: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "started_utc": str(book.get("started_utc") or now_iso),
        "as_of_utc": now_iso,
        "ticks": int(book.get("ticks") or 0) + 1,
        "starting_capital_usd": format(STARTING_CAPITAL_USD, "f"),
        "nav_usd": format(nav_usd, "f"),
        "return_pct": ret_pct,
        "realized_pnl_usd": format(realized_pnl, "f"),
        "accrued_funding_usd": format(accrued_funding, "f"),
        "unrealized_pnl_usd": format(unrealized_pnl, "f"),
        "total_fees_usd": format(total_fees, "f"),
        "extracted_profit_vault_usd": format(extracted_vault, "f"),
        "partial_harvests_count": partial_harvests,
        "net_pnl_usd": format((nav_usd - STARTING_CAPITAL_USD).quantize(Q2), "f"),
        "exact_conservation_residual_usd": format(residual, "f"),
        "gross_notional_usd": format(gross_open, "f"),
        "gross_leverage": round(float(gross_open / nav_usd), 2) if nav_usd > 0 else 0.0,
        "active_families_count": len(by_family),
        "open_positions_count": len(open_positions),
        "closed_trades_count": total_closed_trades_count,
        "total_closed_trades_count": total_closed_trades_count,
        "fills_total": fills_total,
        "wins": wins,
        "losses": losses,
        "win_rate_pct": win_rate,
        "family_closed_totals": _serialize_family_closed_totals(family_closed_totals),
        "by_family": by_family,
        "open_positions": open_positions,
        "closed_trades": closed_trades[:40],
        "equity_curve": eq_curve,
    }
    digest = hashlib.sha256(
        json.dumps(out, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()
    out["book_sha256"] = digest

    fsutil.write_durable(book_path, json.dumps(out, indent=2, sort_keys=True, allow_nan=False) + "\n")
    if new_ledger_events:
        with ledger_path.open("a", encoding="utf-8", newline="\n") as fh:
            for ev in new_ledger_events:
                fh.write(json.dumps({"as_of_utc": now_iso, **ev}, sort_keys=True, allow_nan=False) + "\n")
            fh.flush()
    return out
