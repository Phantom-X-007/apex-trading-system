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
       on every tick, accruing funding at whole hourly settlements crossed (`settlements / 8760 * ann_rate * notional`).
     - Executes real exit rules (take-profit on convergence, stop-loss on adverse move, signal reversal,
       max hold timeout), moving closed positions into `closed_trades` and appending immutable fill records
       to `state/paper/live_edge_book/trades_ledger.jsonl`.
  3. **Exact `Decimal` Conservation (`$0.00` residual):**
     `nav_usd == starting_capital_usd + realized_pnl_usd + accrued_funding_usd + unrealized_pnl_usd - total_fees_usd`.

W53 truth fixes at the source (the owner's book showed +21.4 % in 7 days while realized P&L was -$16,783: $49.6k of "funding" from
45 stacked, unbalanced cross-venue legs at 4x gross and a 2500 %/yr accrual cap):
  - Hard book ceilings before EVERY opening: open legs <= MAX_OPEN_POSITIONS (24) and gross <= MAX_GROSS_LEVERAGE (3.0x) of
    min(NAV, starting capital), so paper profit can never lever the book up.
  - CROSS_VENUE_FUNDING_ARB opens exactly one Hyperliquid leg and one external leg, opposite sides, EQUAL notional, in the direction
    the live spread pays, only when both venues' rates are live, and never on a coin or (venue, coin) already held. A coin whose open
    xarb legs are not exactly such a pair (3 stacked legs, an orphan leg, same side, unequal notional) accrues $0.00 and is flattened.
  - Funding accrues only at whole hourly settlements crossed (Hyperliquid's schedule), at most MAX_FUNDING_ACCRUAL_GAP_H per tick, at a
    rate capped at MAX_REALISTIC_FUNDING_ANN_PCT (200 %/yr; `funding_capped` marks a capped leg), and only from a live rate.
  - audit_book_state_integrity() is persisted as `integrity_audit`: a book that ever showed an unbalanced stack, > 24 legs, > 3.0x gross,
    or implausible funding stays PRE_FIX_INFLATED_NEEDS_CLEAN_RESET until it is reset (a new started_utc).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_EVEN, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib import request as urlrequest

from apex import fsutil
from apex.fund.multi_venue_router import _venue_cost_bp

EXECUTION_MODE = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE = False
SCHEMA_VERSION = "APEX_LIVE_EDGE_BOOK_V4"
STARTING_CAPITAL_USD = Decimal("200000.00")
MAX_OPEN_POSITIONS = 24                          # the documented hard ceiling (was 80: the owner's book reached 58 legs)
INCUMBENT_MAX_OPEN_POSITIONS = 16                # incumbents leave 8 slots for unvisited families while any remain
MAX_GROSS_LEVERAGE = Decimal("3.0")              # the documented hard ceiling, of min(NAV, starting capital) (was 4.50)
INCUMBENT_MAX_GROSS_LEVERAGE = Decimal("2.50")
MAX_POSITIONS_PER_INCUMBENT_FAMILY = 6
MAX_REALISTIC_FUNDING_ANN_PCT = Decimal("200")   # realistic settled carry ceiling per leg (was 2500 %/yr on fleeting snapshots)
FUNDING_SETTLEMENT_INTERVAL_H = 1                # Hyperliquid settles funding every hour: accrue only whole settlements crossed
MAX_FUNDING_ACCRUAL_GAP_H = 24                   # never more settlements than this in one tick (a snapshot rate is not a day's history)
XARB_NOTIONAL_BALANCE_TOL = Decimal("0.01")      # the two legs of a cross-venue pair differ by at most 1 % of notional
INTEGRITY_FUNDING_SHARE_MAX = Decimal("0.25")    # accrued funding above 25 % of starting equity ...
INTEGRITY_FUNDING_WINDOW_DAYS = 14               # ... within 14 days is not a realistic carry record
INTEGRITY_STATUS_CLEAN = "TRUTHFUL_CLEAN"
INTEGRITY_STATUS_INFLATED = "PRE_FIX_INFLATED_NEEDS_CLEAN_RESET"
Q2 = Decimal("0.01")
Q6 = Decimal("0.000001")

# Canonical 22-Family Launch Promotion Matrix catalog (matches frontier_viz.js & tomorrow_launch_orchestrator.py)
CATALOGUED_22_FAMILIES: Tuple[str, ...] = (
    "CROSS_VENUE_FUNDING_ARB",
    "SOLANA_DEX_ATOMIC_ARB",
    "HYPEREVM_ATOMIC_FLASH_ARB",
    "BUBBLEMAP_CLUSTER_ALPHA",
    "LIQUIDATION_REBOUND",
    "POLYMARKET_EVENT_ALPHA",
    "HL_ORACLE_MARK_MEANREV",
    "FACTOR_RV_DISPERSION",
    "OI_CROWDING_SQUEEZE",
    "HL_EXTREME_FUNDING_CARRY",
    "HL_SPOT_PERP_BASIS",
    "MOMENTUM_BREAKOUT",
    "MACRO_GOLD_TREND",
    "VOL_TAIL_OVERLAY",
    "KALMAN_ECOSYSTEM_PAIRS",
    "LEAD_LAG_CATCHUP",
    "INTRADAY_BREADTH_THRUST",
    "SMC_LIQUIDITY_SWEEP",
    "FUNDING_PERSISTENCE_CARRY",
    "VOL_DISPERSION_RV",
    "SHIZU_D1_WICK_CONT",
    "SHIZU_D1_EFFICIENT_TREND_5D",
)

DOLLAR_NEUTRAL_PAIR_FAMILIES: frozenset[str] = frozenset({
    "FACTOR_RV_DISPERSION",
    "KALMAN_ECOSYSTEM_PAIRS",
    "VOL_DISPERSION_RV",
})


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


def fetch_hl_daily_candles(
    coin: str,
    now_utc: dt.datetime,
    *,
    lookback_days: int = 35,
    timeout_s: float = 6.0,
) -> List[Dict[str, Any]]:
    """Public read-only fetch of strictly CLOSED UTC daily candles from Hyperliquid `candleSnapshot`."""
    end_dt = now_utc.astimezone(dt.timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    start_dt = end_dt - dt.timedelta(days=max(25, int(lookback_days)))
    body = json.dumps({
        "type": "candleSnapshot",
        "req": {
            "coin": str(coin).strip().upper(),
            "interval": "1d",
            "startTime": int(start_dt.timestamp() * 1000),
            "endTime": int(end_dt.timestamp() * 1000) - 1,
        },
    }).encode("utf-8")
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
        return []
    if not isinstance(raw, list):
        return []
    end_ms = int(end_dt.timestamp() * 1000)
    rows: List[Dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        t_ms = item.get("t")
        if isinstance(t_ms, bool) or not isinstance(t_ms, (int, float)) or t_ms >= end_ms:
            continue
        o_v, h_v, l_v, c_v = _dec(item.get("o")), _dec(item.get("h")), _dec(item.get("l")), _dec(item.get("c"))
        if min(o_v, h_v, l_v, c_v) <= 0:
            continue
        rows.append({
            "ts": dt.datetime.fromtimestamp(float(t_ms) / 1000.0, tz=dt.timezone.utc).strftime("%Y-%m-%d"),
            "open": float(o_v),
            "high": float(h_v),
            "low": float(l_v),
            "close": float(c_v),
        })
    return rows


def _generate_multi_family_live_signals(
    marks: Mapping[str, Mapping[str, Decimal]],
    edge_scan: Mapping[str, Any],
    capital_usd: Decimal,
) -> List[Dict[str, Any]]:
    """Generate live causal multi-strategy trade tickets across all non-router alpha families from observed market data."""
    extra: List[Dict[str, Any]] = []
    liquid: List[Tuple[str, Mapping[str, Decimal]]] = []
    for coin, m in marks.items():
        vol = _dec(m.get("day_vol_usd"))
        mpx = _dec(m.get("mark_px"))
        if mpx > 0 and vol >= Decimal("5000000"):
            liquid.append((coin, m))

    # 1. MOMENTUM_BREAKOUT (Trend Velocity / Fast Hull / Asia Breakout — causal >= +3.0% leaders LONG, <= -3.0% breakdowns SHORT)
    by_ret = sorted(liquid, key=lambda kv: (_dec(kv[1].get("ret_24h_pct")), _dec(kv[1].get("day_vol_usd")), kv[0]), reverse=True)
    mom_longs = 0
    for coin, m in by_ret[:6]:
        if mom_longs >= 4:
            break
        r24 = _dec(m.get("ret_24h_pct"))
        if r24 >= Decimal("3.0"):
            extra.append({
                "vector": "MOMENTUM_BREAKOUT",
                "venue": "hyperliquid",
                "symbol": coin,
                "side": "long",
                "notional_usd": format(min(Decimal("12000.00"), (capital_usd * Decimal("0.04")).quantize(Q2, rounding=ROUND_DOWN)), "f"),
                "est_one_way_cost_bp": 6.5,
                "expected_edge": f"+{r24}% 24h momentum breakout · liquid vol ${int(_dec(m.get('day_vol_usd')) // 1000000)}M",
            })
            mom_longs += 1
    mom_shorts = 0
    for coin, m in list(reversed(by_ret))[:6]:
        if mom_shorts >= 4:
            break
        r24 = _dec(m.get("ret_24h_pct"))
        if r24 <= Decimal("-3.0"):
            extra.append({
                "vector": "MOMENTUM_BREAKOUT",
                "venue": "hyperliquid",
                "symbol": coin,
                "side": "short",
                "notional_usd": format(min(Decimal("10000.00"), (capital_usd * Decimal("0.035")).quantize(Q2, rounding=ROUND_DOWN)), "f"),
                "est_one_way_cost_bp": 6.5,
                "expected_edge": f"{r24}% 24h momentum breakdown · trend follow short",
            })
            mom_shorts += 1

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

    # 3. FACTOR_RV_DISPERSION (Dollar-neutral relative value pair: strongest liquid leader LONG vs weakest liquid alt SHORT)
    if len(by_ret) >= 4:
        top_c, top_m = by_ret[0]
        bot_c, bot_m = by_ret[-1]
        spread_r = _dec(top_m.get("ret_24h_pct")) - _dec(bot_m.get("ret_24h_pct"))
        if top_c != bot_c and spread_r >= Decimal("4.0"):
            rv_notional = format(min(Decimal("10000.00"), (capital_usd * Decimal("0.035")).quantize(Q2, rounding=ROUND_DOWN)), "f")
            pg = f"rv-{top_c}-{bot_c}"
            extra.append({
                "vector": "FACTOR_RV_DISPERSION",
                "venue": "hyperliquid",
                "symbol": top_c,
                "side": "long",
                "pair_group": pg,
                "notional_usd": rv_notional,
                "est_one_way_cost_bp": 6.5,
                "expected_edge": f"Cross-sectional RV long leg vs {bot_c} ({spread_r}% dispersion)",
            })
            extra.append({
                "vector": "FACTOR_RV_DISPERSION",
                "venue": "hyperliquid",
                "symbol": bot_c,
                "side": "short",
                "pair_group": pg,
                "notional_usd": rv_notional,
                "est_one_way_cost_bp": 6.5,
                "expected_edge": f"Cross-sectional RV short leg vs {top_c} ({spread_r}% dispersion)",
            })

    # 4. OI_CROWDING_SQUEEZE (High OI/Vol ratio >= 0.55 with skewed funding -> fade crowded leverage)
    oi_cands: List[Tuple[Decimal, str, Mapping[str, Decimal]]] = []
    for coin, m in liquid:
        vol = _dec(m.get("day_vol_usd"))
        oi = _dec(m.get("oi_usd"))
        f_ann = _dec(m.get("funding_ann_pct"))
        if vol > 0 and oi > 0 and abs(f_ann) >= Decimal("15.0"):
            ratio = oi / vol
            if ratio >= Decimal("0.55"):
                oi_cands.append((abs(f_ann) * ratio, coin, m))
    oi_cands.sort(key=lambda x: (x[0], x[1]), reverse=True)
    for _, coin, m in oi_cands[:4]:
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

    # 5. MACRO_GOLD_TREND (Tokenized Gold PAXG / XAUT / XYZ:GOLD live on Hyperliquid — macro trend & safe-haven ballast)
    gold_sym = next((g for g in ("PAXG", "XAUT", "XYZ:GOLD", "GOLD") if g in marks and _dec(marks[g].get("mark_px")) > 0), None)
    if gold_sym is not None:
        r_gold = _dec(marks[gold_sym].get("ret_24h_pct"))
        extra.append({
            "vector": "MACRO_GOLD_TREND",
            "venue": "hyperliquid",
            "symbol": gold_sym,
            "side": "long" if r_gold >= Decimal("-1.0") else "short",
            "notional_usd": format(min(Decimal("12000.00"), (capital_usd * Decimal("0.045")).quantize(Q2, rounding=ROUND_DOWN)), "f"),
            "est_one_way_cost_bp": 6.5,
            "expected_edge": f"Live Gold {gold_sym} macro sleeve ({r_gold}% 24h)",
        })

    # 6. VOL_TAIL_OVERLAY (Defensive BTC/ETH volatility tail hedge on drawdowns, funding stress, or vol-dispersion expansion)
    btc_m = marks.get("BTC") if ("BTC" in marks and _dec(marks["BTC"].get("mark_px")) > 0) else None
    eth_m = marks.get("ETH") if ("ETH" in marks and _dec(marks["ETH"].get("mark_px")) > 0) else None
    if btc_m is not None or eth_m is not None:
        btc_r = _dec(btc_m.get("ret_24h_pct")) if btc_m is not None else Decimal("0")
        eth_r = _dec(eth_m.get("ret_24h_pct")) if eth_m is not None else Decimal("0")
        btc_f = _dec(btc_m.get("funding_ann_pct")) if btc_m is not None else Decimal("0")
        eth_f = _dec(eth_m.get("funding_ann_pct")) if eth_m is not None else Decimal("0")
        disp_range = (
            (_dec(by_ret[0][1].get("ret_24h_pct")) - _dec(by_ret[-1][1].get("ret_24h_pct")))
            if len(by_ret) >= 4
            else Decimal("0")
        )
        adv_ratio = (
            Decimal(sum(1 for _, m in liquid if _dec(m.get("ret_24h_pct")) > 0)) / Decimal(len(liquid))
            if liquid
            else Decimal("0.5")
        )
        vt_sym: Optional[str] = None
        vt_side: Optional[str] = None
        vt_edge = ""
        vt_sz = format(min(Decimal("12000.00"), (capital_usd * Decimal("0.04")).quantize(Q2, rounding=ROUND_DOWN)), "f")
        if btc_m is not None and btc_r <= Decimal("-1.5"):
            vt_sym, vt_side = "BTC", "short"
            vt_edge = f"Dynamic crash tail overlay (BTC {btc_r}% 24h)"
        elif eth_m is not None and eth_r <= Decimal("-2.0"):
            vt_sym, vt_side = "ETH", "short"
            vt_edge = f"Dynamic crash tail overlay (ETH {eth_r}% 24h)"
        elif (btc_m is not None and btc_f >= Decimal("20.0")) or (eth_m is not None and eth_f >= Decimal("20.0")):
            vt_sym = "BTC" if (btc_m is not None and btc_f >= eth_f) else ("ETH" if eth_m is not None else "BTC")
            vt_side = "short"
            vt_sz = format(min(Decimal("8000.00"), (capital_usd * Decimal("0.025")).quantize(Q2, rounding=ROUND_DOWN)), "f")
            vt_edge = f"Overheated funding tail hedge ({vt_sym} funding {btc_f if vt_sym == 'BTC' else eth_f}%/yr)"
        elif disp_range >= Decimal("6.0") or abs(btc_r) >= Decimal("2.0") or abs(eth_r) >= Decimal("2.5"):
            vt_sym = "BTC" if btc_m is not None else "ETH"
            vt_sz = format(min(Decimal("8000.00"), (capital_usd * Decimal("0.025")).quantize(Q2, rounding=ROUND_DOWN)), "f")
            if adv_ratio < Decimal("0.50") or (vt_sym == "BTC" and btc_r < 0) or (vt_sym == "ETH" and eth_r < 0):
                vt_side = "short"
                vt_edge = f"Vol-dispersion defensive tail hedge ({disp_range}% cross-mkt spread)"
            else:
                vt_side = "long"
                vt_edge = f"Upside vol-expansion convexity overlay ({vt_sym} {btc_r if vt_sym == 'BTC' else eth_r:+.1f}%, disp {disp_range}%)"
        if vt_sym is not None and vt_side is not None:
            extra.append({
                "vector": "VOL_TAIL_OVERLAY",
                "venue": "hyperliquid",
                "symbol": vt_sym,
                "side": vt_side,
                "notional_usd": vt_sz,
                "est_one_way_cost_bp": 6.5,
                "expected_edge": vt_edge,
            })

    # 7. POLYMARKET_EVENT_ALPHA (Live prediction market Dutch-book / high-volume catalyst legs)
    poly_items = (
        list(edge_scan.get("polymarket_dutch_book") or [])
        + list(edge_scan.get("polymarket_catalysts") or [])
        + list(edge_scan.get("active_catalysts") or [])
    )
    for pm in poly_items[:2]:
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

    # 8. KALMAN_ECOSYSTEM_PAIRS (Dollar-neutral live ecosystem spread mean reversion across 13 liquid HL ecosystem pairs)
    eco_pairs = (
        ("SOL", "JUP"), ("ETH", "ARB"), ("ETH", "LDO"), ("ETH", "ENA"),
        ("BTC", "STX"), ("AVAX", "NEAR"), ("SOL", "WIF"), ("SOL", "BONK"),
        ("ETH", "OP"), ("ETH", "AAVE"), ("ETH", "UNI"), ("HYPE", "PURR"), ("BTC", "ETH"),
    )
    eco_size = format(min(Decimal("8000.00"), (capital_usd * Decimal("0.03")).quantize(Q2, rounding=ROUND_DOWN)), "f")
    eco_cands: List[Tuple[Decimal, str, str, Decimal]] = []
    for base_c, beta_c in eco_pairs:
        if base_c not in marks or beta_c not in marks:
            continue
        if _dec(marks[base_c].get("mark_px")) <= 0 or _dec(marks[beta_c].get("mark_px")) <= 0:
            continue
        r_b = _dec(marks[base_c].get("ret_24h_pct"))
        r_a = _dec(marks[beta_c].get("ret_24h_pct"))
        spread = r_a - r_b
        if abs(spread) >= Decimal("1.8"):
            eco_cands.append((abs(spread), base_c, beta_c, spread))
    eco_cands.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
    for _, base_c, beta_c, spread in eco_cands[:2]:
        pg = f"kalman-{base_c}-{beta_c}"
        extra.append({
            "vector": "KALMAN_ECOSYSTEM_PAIRS",
            "venue": "hyperliquid",
            "symbol": beta_c,
            "side": "short" if spread > 0 else "long",
            "pair_group": pg,
            "notional_usd": eco_size,
            "est_one_way_cost_bp": 6.5,
            "expected_edge": f"Kalman pair {beta_c}/{base_c} {spread:+.1f}% divergence mean-rev",
        })
        extra.append({
            "vector": "KALMAN_ECOSYSTEM_PAIRS",
            "venue": "hyperliquid",
            "symbol": base_c,
            "side": "long" if spread > 0 else "short",
            "pair_group": pg,
            "notional_usd": eco_size,
            "est_one_way_cost_bp": 6.5,
            "expected_edge": f"Kalman hedge {base_c} vs {beta_c} ({spread:+.1f}%)",
        })

    # 9. LEAD_LAG_CATCHUP (When major leader BTC/ETH/SOL moves >= +/-1.2% in 24h, trade liquid laggards with >= 1.2% gap)
    leader_choices: List[Tuple[Decimal, str, Decimal]] = []
    for lsym in ("BTC", "ETH", "SOL"):
        if lsym in marks and _dec(marks[lsym].get("mark_px")) > 0:
            lr = _dec(marks[lsym].get("ret_24h_pct"))
            leader_choices.append((abs(lr), lsym, lr))
    if leader_choices:
        leader_choices.sort(key=lambda x: (x[0], x[1]), reverse=True)
        _, leader_sym, leader_r = leader_choices[0]
        if abs(leader_r) >= Decimal("1.2"):
            ll_cands: List[Tuple[Decimal, str, Decimal]] = []
            for coin, m in liquid:
                if coin in (leader_sym, "PAXG", "XAUT", "XYZ:GOLD", "GOLD"):
                    continue
                r_c = _dec(m.get("ret_24h_pct"))
                # Exclude idiosyncratic crashing/parabolic opposite-trend knives (those belong to sweep/liquidation families)
                if leader_r > 0 and r_c < Decimal("-3.0"):
                    continue
                if leader_r < 0 and r_c > Decimal("3.0"):
                    continue
                gap = (leader_r - r_c) if leader_r > 0 else (r_c - leader_r)
                if gap >= Decimal("1.2"):
                    ll_cands.append((gap, coin, r_c))
            ll_cands.sort(key=lambda x: (x[0], x[1]), reverse=True)
            for gap, coin, r_c in ll_cands[:5]:
                extra.append({
                    "vector": "LEAD_LAG_CATCHUP",
                    "venue": "hyperliquid",
                    "symbol": coin,
                    "side": "long" if leader_r > 0 else "short",
                    "notional_usd": format(min(Decimal("8000.00"), (capital_usd * Decimal("0.03")).quantize(Q2, rounding=ROUND_DOWN)), "f"),
                    "est_one_way_cost_bp": 6.5,
                    "expected_edge": f"Lead-lag catch-up: {leader_sym} {leader_r:+.1f}% vs {coin} {r_c:+.1f}% (gap {gap:.1f}%)",
                })

    # 10. INTRADAY_BREADTH_THRUST (Liquid advance/decline breadth thrust >= 65% or washout <= 35% with mean-return confirmation)
    if len(liquid) >= 6:
        adv = sum(1 for _, m in liquid if _dec(m.get("ret_24h_pct")) > 0)
        dec_n = sum(1 for _, m in liquid if _dec(m.get("ret_24h_pct")) < 0)
        mean_ret = sum((_dec(m.get("ret_24h_pct")) for _, m in liquid), Decimal("0")) / Decimal(len(liquid))
        breadth_pct = (Decimal(adv) / Decimal(len(liquid)) * Decimal("100")).quantize(Q2)
        b_side: Optional[str] = None
        if breadth_pct >= Decimal("65.0") and mean_ret > Decimal("0"):
            b_side = "long"
        elif breadth_pct <= Decimal("35.0") and mean_ret < Decimal("0") and dec_n > adv:
            b_side = "short"
        if b_side is not None:
            b_added = 0
            for maj in ("ETH", "SOL", "BTC", "HYPE"):
                if b_added >= 2:
                    break
                if maj in marks and _dec(marks[maj].get("mark_px")) > 0:
                    extra.append({
                        "vector": "INTRADAY_BREADTH_THRUST",
                        "venue": "hyperliquid",
                        "symbol": maj,
                        "side": b_side,
                        "notional_usd": format(min(Decimal("10000.00"), (capital_usd * Decimal("0.035")).quantize(Q2, rounding=ROUND_DOWN)), "f"),
                        "est_one_way_cost_bp": 6.5,
                        "expected_edge": f"Market breadth {breadth_pct}% ({adv}/{len(liquid)} advancing, mean {mean_ret:+.2f}%)",
                    })
                    b_added += 1

    # 11. SMC_LIQUIDITY_SWEEP (Stop-hunt liquidity sweep reversal on >= $10M vol: crowded stop-run OR oracle-mark sweep overshoot)
    smc_cands: List[Tuple[Decimal, str, str, str]] = []
    for coin, m in liquid:
        vol = _dec(m.get("day_vol_usd"))
        if vol < Decimal("10000000"):
            continue
        r24 = _dec(m.get("ret_24h_pct"))
        f_ann = _dec(m.get("funding_ann_pct"))
        mpx = _dec(m.get("mark_px"))
        opx = _dec(m.get("oracle_px"), mpx)
        disloc_bp = ((mpx - opx) / opx * Decimal("10000")) if (opx > 0 and mpx > 0) else Decimal("0")
        if r24 <= Decimal("-4.5") and f_ann <= Decimal("10.95"):
            smc_cands.append((abs(r24), coin, "long", f"SMC sell-side sweep {r24:+.1f}% on ${int(vol // 1000000)}M vol · funding {f_ann:+.1f}%/yr"))
        elif r24 >= Decimal("6.0") and f_ann >= Decimal("15.0"):
            smc_cands.append((abs(r24), coin, "short", f"SMC buy-side sweep {r24:+.1f}% on ${int(vol // 1000000)}M vol · funding {f_ann:+.1f}%/yr"))
        elif abs(disloc_bp) >= Decimal("8.0") and abs(r24) >= Decimal("2.0"):
            s_side = "short" if disloc_bp > 0 else "long"
            smc_cands.append((abs(disloc_bp) / Decimal("5"), coin, s_side, f"SMC oracle-mark stop-run {disloc_bp:+.1f}bp ({r24:+.1f}% 24h)"))
    smc_cands.sort(key=lambda x: (x[0], x[1]), reverse=True)
    for _, coin, s_side, s_edge in smc_cands[:5]:
        extra.append({
            "vector": "SMC_LIQUIDITY_SWEEP",
            "venue": "hyperliquid",
            "symbol": coin,
            "side": s_side,
            "notional_usd": format(min(Decimal("8000.00"), (capital_usd * Decimal("0.03")).quantize(Q2, rounding=ROUND_DOWN)), "f"),
            "est_one_way_cost_bp": 6.5,
            "expected_edge": s_edge,
        })

    # 12. FUNDING_PERSISTENCE_CARRY (High OI >= $8M + persistent HL carry 9.0%..65%/yr incl. 10.95% HL baseline + calm |ret24| <= 6%)
    fp_cands: List[Tuple[Decimal, Decimal, str, Decimal]] = []
    for coin, m in liquid:
        oi = _dec(m.get("oi_usd"))
        f_ann = _dec(m.get("funding_ann_pct"))
        r24 = abs(_dec(m.get("ret_24h_pct")))
        if oi >= Decimal("8000000") and Decimal("9.0") <= abs(f_ann) <= Decimal("65.0") and r24 <= Decimal("6.0"):
            fp_cands.append((abs(f_ann), oi, coin, f_ann))
    fp_cands.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
    for _, oi, coin, f_ann in fp_cands[:5]:
        extra.append({
            "vector": "FUNDING_PERSISTENCE_CARRY",
            "venue": "hyperliquid",
            "symbol": coin,
            "side": "short" if f_ann > 0 else "long",
            "notional_usd": format(min(Decimal("10000.00"), (capital_usd * Decimal("0.035")).quantize(Q2, rounding=ROUND_DOWN)), "f"),
            "est_one_way_cost_bp": 6.5,
            "expected_edge": f"Persistent carry {f_ann:+.1f}%/yr · OI ${int(oi // 1000000)}M · calm vol",
        })

    # 13. VOL_DISPERSION_RV (True dollar-neutral pair: fade stretched high-beta outlier vs calm BTC/ETH anchor)
    vd_anchor = "BTC" if ("BTC" in marks and _dec(marks["BTC"].get("mark_px")) > 0) else (
        "ETH" if ("ETH" in marks and _dec(marks["ETH"].get("mark_px")) > 0) else None
    )
    if len(by_ret) >= 4 and vd_anchor is not None:
        anc_r = _dec(marks[vd_anchor].get("ret_24h_pct"))
        vd_best: Optional[Tuple[Decimal, str, Decimal]] = None
        for coin, m in by_ret:
            if coin == vd_anchor:
                continue
            diff = _dec(m.get("ret_24h_pct")) - anc_r
            if abs(diff) >= Decimal("5.0"):
                if vd_best is None or abs(diff) > vd_best[0]:
                    vd_best = (abs(diff), coin, diff)
        if vd_best is not None:
            _, hot_c, diff = vd_best
            vd_sz = format(min(Decimal("8000.00"), (capital_usd * Decimal("0.03")).quantize(Q2, rounding=ROUND_DOWN)), "f")
            pg = f"voldisp-{hot_c}-{vd_anchor}"
            extra.append({
                "vector": "VOL_DISPERSION_RV",
                "venue": "hyperliquid",
                "symbol": hot_c,
                "side": "short" if diff > 0 else "long",
                "pair_group": pg,
                "notional_usd": vd_sz,
                "est_one_way_cost_bp": 6.5,
                "expected_edge": f"Vol dispersion fade {hot_c} ({diff:+.1f}% vs {vd_anchor})",
            })
            extra.append({
                "vector": "VOL_DISPERSION_RV",
                "venue": "hyperliquid",
                "symbol": vd_anchor,
                "side": "long" if diff > 0 else "short",
                "pair_group": pg,
                "notional_usd": vd_sz,
                "est_one_way_cost_bp": 6.5,
                "expected_edge": f"Vol dispersion anchor leg {vd_anchor} vs {hot_c} ({diff:+.1f}%)",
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
    for tgt in (bm_block.get("extraction_targets") or [])[:8]:
        if bm_added >= 2 or not isinstance(tgt, Mapping):
            continue
        sig = str(tgt.get("signal") or "").upper()
        sym = str(tgt.get("symbol") or "").upper()
        px = _dec(tgt.get("price_usd") or tgt.get("priceUsd"))
        liq = _dec(tgt.get("liquidity_usd") or tgt.get("liquidity"))
        if not sym or px <= 0 or liq < Decimal("15000"):
            continue
        clean_renounced = (
            tgt.get("authorities_checked") is not False
            and tgt.get("mint_authority_active") is False
            and tgt.get("freeze_authority_active") is False
            and _dec(tgt.get("cabal_risk_score"), Decimal("100")) < Decimal("45.0")
        )
        if sig == "LAUNCH_VELOCITY_EXTRACTION" or (sig == "CLUSTER_MONITOR" and clean_renounced and _dec(tgt.get("vol_liq_ratio")) >= Decimal("0.75")):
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

    Input `daily_ohlc` must contain strictly CLOSED UTC daily bars (`open`/`o`, `high`/`h`, `low`/`l`, `close`/`c`).
    Returns `{"wick_cont": -1|0|+1, "efficient_trend_5d": -1|0|+1}` for the latest closed daily bar:
      - `SHIZU_D1_WICK_CONT`: Inverted `failed_breakout` (20-day wick break + inside close ->
        stop-hunt absorption continuation, active over a 3-day causal continuation window;
        dev 13bp SR +0.69, 26bp 2x cost SR +0.42, -0.14 BTC corr).
      - `SHIZU_D1_EFFICIENT_TREND_5D`: Kaufman 20-day Efficiency Ratio >= 0.55 (or <= -0.55),
        or SP02 multi-horizon agreement (`|ER_10| >= 0.65` & `|ER_5| >= 0.80` same sign),
        active over a 5-day causal window (dev 13bp SR +0.53, 26bp 2x cost SR +0.50, -0.03 BTC corr).
    """
    if daily_ohlc is None or len(daily_ohlc) < 22:
        return {"wick_cont": 0, "efficient_trend_5d": 0}
    cols = {str(col).lower(): col for col in daily_ohlc.columns}
    h_col = cols.get("high") or cols.get("h")
    l_col = cols.get("low") or cols.get("l")
    c_col = cols.get("close") or cols.get("c")
    if h_col is None or l_col is None or c_col is None:
        return {"wick_cont": 0, "efficient_trend_5d": 0}
    h = daily_ohlc[h_col].astype(float)
    l = daily_ohlc[l_col].astype(float)
    c = daily_ohlc[c_col].astype(float)
    if not (c.iloc[-22:].apply(math.isfinite).all() and h.iloc[-22:].apply(math.isfinite).all() and l.iloc[-22:].apply(math.isfinite).all()):
        return {"wick_cont": 0, "efficient_trend_5d": 0}

    # Kaufman Efficiency Ratio (20d primary + SP02 10d/5d causal multi-horizon confirmation)
    path20 = c.diff().abs().rolling(20).sum()
    eff20 = c.diff(20).div(path20.where(path20.gt(0)))
    et20 = eff20.ge(0.55).astype(int) - eff20.le(-0.55).astype(int)

    path10 = c.diff().abs().rolling(10).sum()
    eff10 = c.diff(10).div(path10.where(path10.gt(0)))
    path5 = c.diff().abs().rolling(5).sum()
    eff5 = c.diff(5).div(path5.where(path5.gt(0)))
    et_multi = (
        (eff10.ge(0.65) & eff5.ge(0.80)).astype(int)
        - (eff10.le(-0.65) & eff5.le(-0.80)).astype(int)
    )
    et_series = et20.where(et20.ne(0), et_multi)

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
    wick_series = -fb_orig
    # 3-day causal continuation window (matches Shizu's multi-day absorption follow-through; zero lookahead)
    wick_cont = 0
    for val in reversed(wick_series.iloc[-3:].tolist()):
        if int(val) != 0:
            wick_cont = int(val)
            break
    return {"wick_cont": wick_cont, "efficient_trend_5d": et_5d}


def _normalize_ohlc_frame(df: Any, today_utc_naive: dt.datetime, *, resample_daily: bool) -> Any:
    """Normalize a pandas DataFrame (supports open/high/low/close, o/h/l/c, or close-only) to closed UTC D1 bars."""
    import pandas as pd

    if df is None or len(df) == 0:
        return None
    work = df.copy()
    if not isinstance(work.index, pd.DatetimeIndex):
        tcol = next((k for k in ("ts", "open_ts", "date", "time", "t") if k in work.columns), None)
        if tcol is None:
            return None
        work = work.set_index(pd.to_datetime(work[tcol], utc=True))
    idx = work.index.tz_convert("UTC").tz_localize(None) if work.index.tz is not None else work.index
    work = work.set_axis(idx).sort_index()
    work = work[~work.index.duplicated(keep="last")]
    cols = {str(col).lower(): col for col in work.columns}
    c_col = cols.get("close") or cols.get("c")
    h_col = cols.get("high") or cols.get("h")
    l_col = cols.get("low") or cols.get("l")
    o_col = cols.get("open") or cols.get("o")
    if c_col is None:
        return None
    if h_col is not None and l_col is not None:
        out = pd.DataFrame(
            {
                "open": work[o_col].astype(float) if o_col is not None else work[c_col].astype(float).shift(1).fillna(work[c_col].astype(float)),
                "high": work[h_col].astype(float),
                "low": work[l_col].astype(float),
                "close": work[c_col].astype(float),
            },
            index=work.index,
        )
        out = out[out.index < today_utc_naive]
        if resample_daily:
            out = out.resample("1D").agg({"open": "first", "high": "max", "low": "min", "close": "last"})
        return out.dropna()
    c_ser = work[c_col].astype(float)
    c_ser = c_ser[c_ser.index < today_utc_naive]
    return c_ser.resample("1D").agg(open="first", high="max", low="min", close="last").dropna()


def _generate_shizu_daily_gem_signals(
    root: Path,
    marks: Mapping[str, Mapping[str, Decimal]],
    capital_usd: Decimal,
    now_utc: dt.datetime,
    *,
    daily_ohlc_by_coin: Optional[Mapping[str, Any]] = None,
    fetch_live_candles: bool = False,
) -> List[Dict[str, Any]]:
    """Evaluate Shizu's two dev-proven D1 strategies on strictly closed daily bars.

    Checks sources in priority order:
      1. Caller-supplied `daily_ohlc_by_coin` (DataFrame or list of OHLC dicts)
      2. Real daily HL caches (`data/hl/live/d1/<COIN>.parquet` overlaid on `data/hl/d1/<COIN>.parquet`)
      3. Hourly HL caches (`data/live_hl/*_1h.parquet`, `data/live_estate/*_1h.parquet`, `data/archive/perp_*_1h.parquet`)
      4. Bounded live public HL `candleSnapshot` (`interval="1d"`, closed bars only) when `fetch_live_candles=True`
         and fewer than 6 coins had fresh local bars.
    """
    try:
        import pandas as pd  # local optional import (keeps lightweight environments clean)
    except Exception:
        return []

    today_utc_naive = now_utc.astimezone(dt.timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
    coin_d1_frames: Dict[str, Any] = {}

    # 1. Explicit caller/scanner-supplied closed daily OHLC frames (deterministic offline & test path)
    if isinstance(daily_ohlc_by_coin, Mapping):
        for raw_coin, payload in daily_ohlc_by_coin.items():
            coin = _norm_coin(str(raw_coin))
            if not coin or coin not in marks or _dec(marks[coin].get("mark_px")) <= 0:
                continue
            try:
                frame = payload if isinstance(payload, pd.DataFrame) else pd.DataFrame(list(payload))
                d1 = _normalize_ohlc_frame(frame, today_utc_naive, resample_daily=False)
                if d1 is not None and len(d1) >= 22 and (today_utc_naive - d1.index[-1]).days <= 4:
                    coin_d1_frames[coin] = d1
            except Exception:
                continue

    # 2. Real daily HL caches (`data/hl/live/d1/*.parquet` overlaid onto `data/hl/d1/*.parquet`)
    d1_base_dir = Path(root) / "data" / "hl" / "d1"
    d1_live_dir = Path(root) / "data" / "hl" / "live" / "d1"
    d1_coins: Dict[str, List[Path]] = {}
    for dpath in (d1_base_dir, d1_live_dir):
        if not dpath.is_dir():
            continue
        for fp in sorted(dpath.glob("*.parquet")):
            coin = _norm_coin(fp.stem)
            if coin and coin in marks and _dec(marks[coin].get("mark_px")) > 0:
                d1_coins.setdefault(coin, []).append(fp)
    for coin, paths in sorted(d1_coins.items()):
        if coin in coin_d1_frames:
            continue
        parts = []
        for fp in paths:
            try:
                norm = _normalize_ohlc_frame(pd.read_parquet(fp), today_utc_naive, resample_daily=False)
                if norm is not None and len(norm) > 0:
                    parts.append(norm)
            except Exception:
                continue
        if not parts:
            continue
        merged = pd.concat(parts).sort_index()
        merged = merged[~merged.index.duplicated(keep="last")]
        if len(merged) >= 22 and (today_utc_naive - merged.index[-1]).days <= 4:
            coin_d1_frames[coin] = merged

    # 3. Hourly recorder & archive feeds resampled to closed UTC D1 bars
    search_dirs = [
        (Path(root) / "data" / "live_hl", "*_1h.parquet", 0),
        (Path(root) / "data" / "live_estate", "*_1h.parquet", 0),
        (Path(root) / "data" / "archive", "perp_*_1h.parquet", 1),
    ]
    hourly_files: Dict[str, Path] = {}
    for dpath, pat, idx_pos in search_dirs:
        if not dpath.is_dir():
            continue
        for fp in sorted(dpath.glob(pat)):
            toks = fp.stem.split("_")
            if len(toks) <= idx_pos:
                continue
            coin = _norm_coin(toks[idx_pos])
            if coin and coin not in coin_d1_frames and coin not in hourly_files:
                hourly_files[coin] = fp
    for coin, fp in sorted(hourly_files.items()):
        if coin not in marks or _dec(marks[coin].get("mark_px")) <= 0:
            continue
        try:
            d1 = _normalize_ohlc_frame(pd.read_parquet(fp), today_utc_naive, resample_daily=True)
            if d1 is not None and len(d1) >= 22 and (today_utc_naive - d1.index[-1]).days <= 4:
                coin_d1_frames[coin] = d1
        except Exception:
            continue

    # 4. Bounded public HL `candleSnapshot` closed-D1 fallback ONLY when live network fetch is enabled & disk has < 6 coins
    if fetch_live_candles and len(coin_d1_frames) < 6:
        top_liquid = sorted(
            [
                (coin, _dec(m.get("day_vol_usd")))
                for coin, m in marks.items()
                if coin not in coin_d1_frames and _dec(m.get("mark_px")) > 0 and _dec(m.get("day_vol_usd")) >= Decimal("5000000")
            ],
            key=lambda kv: (kv[1], kv[0]),
            reverse=True,
        )[:12]
        for coin, _ in top_liquid:
            rows = fetch_hl_daily_candles(coin, now_utc)
            if len(rows) < 22:
                continue
            try:
                d1 = _normalize_ohlc_frame(pd.DataFrame(rows), today_utc_naive, resample_daily=False)
                if d1 is not None and len(d1) >= 22 and (today_utc_naive - d1.index[-1]).days <= 4:
                    coin_d1_frames[coin] = d1
            except Exception:
                continue

    if not coin_d1_frames:
        return []

    tickets: List[Dict[str, Any]] = []
    wick_added = 0
    et_added = 0
    sz = format(min(Decimal("9000.00"), (capital_usd * Decimal("0.032")).quantize(Q2, rounding=ROUND_DOWN)), "f")

    for coin in sorted(coin_d1_frames.keys()):
        if wick_added >= 4 and et_added >= 4:
            break
        try:
            sigs = compute_shizu_daily_gems_from_df(coin_d1_frames[coin])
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
    """Extract any live prices, volumes, OI, and rates already embedded in `edge_scan` (works offline & in tests)."""
    out: Dict[str, Dict[str, Decimal]] = {}
    for d in (edge_scan.get("hyperliquid_oracle_dislocations") or []):
        if not isinstance(d, Mapping):
            continue
        sym = str(d.get("symbol") or "").upper()
        mpx = _dec(d.get("mark_px"))
        opx = _dec(d.get("oracle_px"))
        if sym and mpx > 0:
            rec = out.setdefault(sym, {"mark_px": mpx, "oracle_px": opx if opx > 0 else mpx, "funding_ann_pct": Decimal("0")})
            rec["mark_px"] = mpx
            rec["oracle_px"] = opx if opx > 0 else mpx
            dv = _dec(d.get("day_volume_usd") or d.get("day_vol_usd"))
            if dv > 0:
                rec["day_vol_usd"] = dv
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
            dv = _dec(f.get("day_volume_usd") or f.get("day_vol_usd"))
            oi = _dec(f.get("oi_usd"))
            if dv > 0:
                rec["day_vol_usd"] = dv
            if oi > 0:
                rec["oi_usd"] = oi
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


def _xarb_spread_legs_live(sp: Mapping[str, Any]) -> bool:
    """Both venues' own annualised rates are present and finite in the scanner row (a bare spread is not a live two-leg rate)."""
    def _finite_num(v: Any) -> bool:
        if v is None or isinstance(v, bool):
            return False
        try:
            d = Decimal(str(v).strip())
        except (InvalidOperation, ValueError):
            return False
        return d.is_finite()
    ext = sp.get("ext_ann_pct") if sp.get("ext_ann_pct") is not None else sp.get("bybit_ann_pct")
    return _finite_num(sp.get("hl_ann_pct")) and _finite_num(ext)


def _floor_hour(t: dt.datetime) -> dt.datetime:
    return t.replace(minute=0, second=0, microsecond=0)


def _ceil_hour(t: dt.datetime) -> dt.datetime:
    f = _floor_hour(t)
    return f if f == t else f + dt.timedelta(hours=1)


def funding_settlements_due(settled_through: Optional[dt.datetime], now: dt.datetime) -> Tuple[int, dt.datetime]:
    """Pure. (whole hourly settlements crossed after `settled_through` up to `now`, capped at MAX_FUNDING_ACCRUAL_GAP_H; the new
    settled-through boundary). A leg is paid only at the settlements it held through, never for the minutes between ticks."""
    last_boundary = _floor_hour(now)
    if settled_through is None or settled_through >= last_boundary:
        return 0, (settled_through if settled_through is not None else last_boundary)
    hours = int((last_boundary - settled_through).total_seconds() // 3600) // FUNDING_SETTLEMENT_INTERVAL_H * FUNDING_SETTLEMENT_INTERVAL_H
    return min(hours, MAX_FUNDING_ACCRUAL_GAP_H), last_boundary


def cap_funding_ann_pct(ann_pct: Decimal) -> Tuple[Decimal, bool]:
    """Pure. (rate clamped to +/-MAX_REALISTIC_FUNDING_ANN_PCT, whether it had to be clamped)."""
    capped = max(-MAX_REALISTIC_FUNDING_ANN_PCT, min(MAX_REALISTIC_FUNDING_ANN_PCT, ann_pct))
    return capped, capped != ann_pct


def xarb_pair_problem(coin: str, legs: Sequence[Mapping[str, Any]]) -> Optional[str]:
    """Pure. None when `legs` (every open CROSS_VENUE_FUNDING_ARB leg on `coin`) are exactly one delta-neutral pair: one Hyperliquid leg
    and one external leg, one long and one short, equal notional within XARB_NOTIONAL_BALANCE_TOL, sharing the pair's own xarb_key.
    Otherwise the reason (ORPHAN_LEG, STACKED_LEGS, SAME_SIDE, NO_HYPERLIQUID_LEG, UNEQUAL_NOTIONAL, KEY_MISMATCH)."""
    if len(legs) == 1:
        return "ORPHAN_LEG"
    if len(legs) != 2:
        return f"STACKED_LEGS_{len(legs)}"
    sides = sorted(str(p.get("side") or "").lower() for p in legs)
    if sides != ["long", "short"]:
        return "SAME_SIDE"
    venues = [str(p.get("venue") or "").strip().lower() for p in legs]
    if venues.count("hyperliquid") != 1 or len(set(venues)) != 2:
        return "NO_HYPERLIQUID_LEG"
    na, nb = (_dec(p.get("notional_usd")) for p in legs)
    if na <= 0 or nb <= 0 or abs(na - nb) > max(na, nb) * XARB_NOTIONAL_BALANCE_TOL:
        return "UNEQUAL_NOTIONAL"
    ext = next(v for v in venues if v != "hyperliquid")
    want = f"{_norm_coin(coin)}:{ext.upper()}"
    keys = {str(p.get("xarb_key") or "") or want for p in legs}
    if keys != {want}:
        return "KEY_MISMATCH"
    return None


def audit_book_state_integrity(book_state: Mapping[str, Any]) -> Dict[str, Any]:
    """Pure, read-only truth audit of a live_edge_book state. PRE_FIX_INFLATED_NEEDS_CLEAN_RESET when the book holds an unbalanced
    cross-venue stack, more than MAX_OPEN_POSITIONS legs, gross above MAX_GROSS_LEVERAGE of NAV, legs accruing above the realistic
    funding cap, accrued funding above INTEGRITY_FUNDING_SHARE_MAX of starting equity within INTEGRITY_FUNDING_WINDOW_DAYS, or a funding
    yield beyond what the capped rate at full gross could pay; and it STAYS flagged (sticky, from the prior `integrity_audit`) until the
    book is reset with a new started_utc, because funding already booked stays in NAV. Otherwise TRUTHFUL_CLEAN."""
    bs = book_state if isinstance(book_state, Mapping) else {}
    positions = [p for p in (bs.get("open_positions") or []) if isinstance(p, Mapping)]
    start = _dec(bs.get("starting_capital_usd"), STARTING_CAPITAL_USD)
    if start <= 0:
        start = STARTING_CAPITAL_USD
    nav = _dec(bs.get("nav_usd"), start)
    accrued = _dec(bs.get("accrued_funding_usd"))
    gross = sum((_dec(p.get("notional_usd")) for p in positions), Decimal("0")).quantize(Q2)
    gross_lev = (gross / nav).quantize(Q2) if nav > 0 else None
    started = _parse_iso(bs.get("started_utc"))
    as_of = _parse_iso(bs.get("as_of_utc")) or started
    age_days = Decimal(str(max(0.0, (as_of - started).total_seconds()) / 86400.0)).quantize(Q2) if (started and as_of) else Decimal("0")
    funding_share = (accrued / start) if start > 0 else Decimal("0")
    funding_yield_ann_pct = (funding_share * Decimal("365") / max(age_days, Decimal("1")) * Decimal("100")).quantize(Q2)
    physical_bound_pct = MAX_REALISTIC_FUNDING_ANN_PCT * MAX_GROSS_LEVERAGE

    groups: Dict[str, List[Mapping[str, Any]]] = {}
    for p in positions:
        if str(p.get("vector") or "") == "CROSS_VENUE_FUNDING_ARB":
            groups.setdefault(_norm_coin(str(p.get("coin") or p.get("symbol") or "")), []).append(p)
    unbalanced = {c: why for c, legs in sorted(groups.items()) if (why := xarb_pair_problem(c, legs)) is not None}
    over_cap_rate = sorted({_norm_coin(str(p.get("coin") or p.get("symbol") or "")) for p in positions
                            if abs(_dec(p.get("live_funding_ann_pct"))) > MAX_REALISTIC_FUNDING_ANN_PCT})

    issues: List[Dict[str, str]] = []
    if unbalanced:
        issues.append({"code": "UNBALANCED_XARB_STACK", "detail": ", ".join(f"{c}:{w}" for c, w in unbalanced.items())})
    if len(positions) > MAX_OPEN_POSITIONS:
        issues.append({"code": "OPEN_POSITIONS_ABOVE_CAP", "detail": f"{len(positions)} > {MAX_OPEN_POSITIONS}"})
    if gross_lev is not None and gross_lev > MAX_GROSS_LEVERAGE:
        issues.append({"code": "GROSS_LEVERAGE_ABOVE_CAP", "detail": f"{gross_lev}x > {MAX_GROSS_LEVERAGE}x"})
    if over_cap_rate:
        issues.append({"code": "FUNDING_RATE_ABOVE_REALISTIC_CAP", "detail": ", ".join(over_cap_rate[:12])})
    if accrued > start * INTEGRITY_FUNDING_SHARE_MAX and age_days < INTEGRITY_FUNDING_WINDOW_DAYS:
        issues.append({"code": "ANOMALOUS_FUNDING_ACCRUAL",
                       "detail": f"${accrued.quantize(Q2)} = {(funding_share * 100).quantize(Q2)}% of start in {age_days} days"})
    if accrued > 0 and funding_yield_ann_pct > physical_bound_pct:
        issues.append({"code": "FUNDING_YIELD_ABOVE_PHYSICAL_BOUND",
                       "detail": f"{funding_yield_ann_pct}%/yr of start > {physical_bound_pct}% (capped rate x max gross)"})
    prior = bs.get("integrity_audit") if isinstance(bs.get("integrity_audit"), Mapping) else {}
    first_flagged = None
    if prior.get("integrity_status") == INTEGRITY_STATUS_INFLATED and str(prior.get("started_utc") or "") == str(bs.get("started_utc") or ""):
        first_flagged = prior.get("first_flagged_utc") or prior.get("as_of_utc")
        if not issues:
            issues.append({"code": "PRIOR_INFLATION_UNRESOLVED",
                           "detail": "funding booked while the book was inflated stays in NAV until a clean reset"})
    status = INTEGRITY_STATUS_INFLATED if issues else INTEGRITY_STATUS_CLEAN
    if status == INTEGRITY_STATUS_INFLATED and first_flagged is None:
        first_flagged = bs.get("as_of_utc")
    ret_ex_funding = ((nav - accrued - start) / start * Decimal("100")).quantize(Q2) if start > 0 else Decimal("0")
    return {
        "integrity_status": status,
        "issue_codes": [i["code"] for i in issues],
        "issues": issues,
        "started_utc": bs.get("started_utc"),
        "as_of_utc": bs.get("as_of_utc"),
        "first_flagged_utc": first_flagged,
        "book_age_days": format(age_days, "f"),
        "open_positions_count": len(positions),
        "max_open_positions": MAX_OPEN_POSITIONS,
        "gross_notional_usd": format(gross, "f"),
        "gross_leverage": format(gross_lev, "f") if gross_lev is not None else None,
        "max_gross_leverage": format(MAX_GROSS_LEVERAGE, "f"),
        "accrued_funding_usd": format(accrued.quantize(Q2), "f"),
        "accrued_funding_pct_of_start": format((funding_share * 100).quantize(Q2), "f"),
        "funding_annualized_yield_pct_of_start": format(funding_yield_ann_pct, "f"),
        "unbalanced_xarb_coins": unbalanced,
        "return_pct_reported": format(((nav - start) / start * Decimal("100")).quantize(Q2), "f") if start > 0 else "0.00",
        "return_pct_excluding_accrued_funding": format(ret_ex_funding, "f"),
        "honest_summary": ("TRUTHFUL_CLEAN: within ceilings, balanced pairs, realistic funding."
                           if status == INTEGRITY_STATUS_CLEAN else
                           f"NOT real profit: {', '.join(i['code'] for i in issues)}; return excluding booked funding is {ret_ex_funding}%. "
                           "Reset the book (new started_utc) to start a clean record."),
    }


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
    daily_ohlc_by_coin: Optional[Mapping[str, Any]] = None,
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

    prev_dt = _parse_iso(book.get("as_of_utc"))     # legacy legs were paid continuously up to here (see funding_settlements_due)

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
    xarb_live_map: Dict[str, bool] = {}          # W53: both venues' own rates present in the row (else the pair accrues $0.00)
    for sp in (edge_scan.get("cross_venue_funding_spreads") or []):
        if isinstance(sp, Mapping) and sp.get("symbol"):
            ext_v = _xarb_ext_venue_upper(sp)
            key = f"{_norm_coin(str(sp['symbol']))}:{ext_v}"
            xarb_signed_map[key] = _signed_xarb_spread_ann(sp)
            xarb_live_map[key] = _xarb_spread_legs_live(sp)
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

    # W53: a coin's open CROSS_VENUE_FUNDING_ARB legs must be exactly one delta-neutral pair; anything else (3 stacked legs, an orphan,
    # same side, unequal notional, no Hyperliquid leg) accrues $0.00 funding and is flattened this tick (a risk reduction, never blocked)
    xarb_groups: Dict[str, List[Dict[str, Any]]] = {}
    for _p in open_positions:
        if str(_p.get("vector") or "") == "CROSS_VENUE_FUNDING_ARB":
            xarb_groups.setdefault(_norm_coin(_p.get("symbol", "")), []).append(_p)
    xarb_problems: Dict[str, str] = {}
    for _cn, _legs in xarb_groups.items():
        _why = xarb_pair_problem(_cn, _legs)
        if _why is not None:
            xarb_problems[_cn] = _why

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

        # W57: Quarantine divergent mark vs oracle (>15% divergence or non-positive) before PnL/TP/SL/partial harvest
        max_mark_div = Decimal("0.15")
        mark_quarantined = False
        if cur_px <= Decimal("0") or (
            ora_px > Decimal("0")
            and abs(cur_px - ora_px) / ora_px > max_mark_div
        ):
            mark_quarantined = True
            if fallback_px > Decimal("0") and (
                ora_px <= Decimal("0") or abs(fallback_px - ora_px) / ora_px <= max_mark_div
            ):
                cur_px = fallback_px
            elif ora_px > Decimal("0"):
                cur_px = ora_px
            else:
                cur_px = entry_px
            pos["mark_quarantined"] = True
            pos["mark_quarantine_count"] = int(pos.get("mark_quarantine_count") or 0) + 1
        else:
            pos["mark_quarantined"] = False

        # Price PnL: hedged legs track ONLY their own venue's mark-oracle basis (never credit HL basis to Binance/Bybit!)
        is_hedged = vec in ("CROSS_VENUE_FUNDING_ARB", "HL_SPOT_PERP_BASIS")
        if is_hedged:
            if not mark_quarantined and (venue_l == "hyperliquid" or has_own_basis):
                basis_now_bp = ((cur_px - ora_px) / ora_px * Decimal("10000")) if ora_px > 0 else Decimal("0")
                entry_basis_bp = _dec(pos.get("entry_basis_bp"))
                basis_delta_bp = (entry_basis_bp - basis_now_bp) if side == "short" else (basis_now_bp - entry_basis_bp)
                price_pnl = (notional * basis_delta_bp / Decimal("10000")).quantize(Q2, rounding=ROUND_HALF_UP)
            else:
                price_pnl = Decimal("0.00")
        else:
            raw_diff = (cur_px - entry_px) if side == "long" else (entry_px - cur_px)
            price_pnl = (raw_diff * qty).quantize(Q2, rounding=ROUND_HALF_UP)

        # Live Funding Carry Accrual at whole hourly settlements crossed (strictly signed, pair-split, never frozen when missing)
        ann_rate_pct = Decimal("0.00")
        pair_legs = 2
        xarb_problem = xarb_problems.get(coin) if vec == "CROSS_VENUE_FUNDING_ARB" else None
        if vec == "CROSS_VENUE_FUNDING_ARB":
            xkey = str(pos.get("xarb_key") or "")
            if not xkey and venue_l != "hyperliquid":
                xkey = f"{coin}:{venue_l.upper()}"
            if xarb_problem is None and xkey and xkey in xarb_signed_map and xarb_live_map.get(xkey, False):
                signed_spread = xarb_signed_map[xkey]
                leg_sign = _xarb_leg_sign(venue_l, side)
                ann_rate_pct = (leg_sign * signed_spread) / Decimal(pair_legs)
                pos["funding_rate_stale"] = False
                pos["funding_stale_ticks"] = 0
            else:
                # Spread dropped off the top list, either venue's own rate is missing, or the legs are not one balanced pair:
                # zero rate & mark stale so convergence exits fire (and an unbalanced stack is flattened below)
                ann_rate_pct = Decimal("0.00")
                pos["funding_rate_stale"] = True
                pos["funding_stale_ticks"] = int(pos.get("funding_stale_ticks") or 0) + 1
            if xarb_problem is not None:
                pos["xarb_pair_problem"] = xarb_problem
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

        # W53/W57: realistic settled carry only: the rate is capped at MAX_REALISTIC_FUNDING_ANN_PCT, and a leg is paid for the whole
        # hourly settlements it held through since its last paid one (never anchored earlier than opened_utc, capped at
        # MAX_FUNDING_ACCRUAL_GAP_H), and every nonzero settlement is booked as a timestamped ledger event.
        opened_dt = _parse_iso(pos.get("opened_utc")) or now
        capped_ann, funding_capped = cap_funding_ann_pct(ann_rate_pct)
        pos["funding_capped"] = funding_capped
        settled_through = _parse_iso(pos.get("funding_settled_through_utc"))
        floor_open = _floor_hour(opened_dt)
        if settled_through is None:
            if prev_dt is not None and prev_dt >= opened_dt:
                settled_through = max(floor_open, _ceil_hour(prev_dt))
            else:
                settled_through = floor_open
        elif settled_through < floor_open:
            settled_through = floor_open
        prev_settled_through = settled_through
        settlements, settled_through = funding_settlements_due(settled_through, now)
        pos["funding_settled_through_utc"] = _iso_utc(settled_through)
        tick_funding = (notional * (capped_ann / Decimal("100")) * (Decimal(settlements) / Decimal("8760"))).quantize(Q2, rounding=ROUND_HALF_UP)
        pos_funding = (_dec(pos.get("funding_earned_usd")) + tick_funding).quantize(Q2, rounding=ROUND_HALF_UP)
        accrued_funding = (accrued_funding + tick_funding).quantize(Q2, rounding=ROUND_HALF_UP)
        if settlements > 0 and tick_funding != Decimal("0.00"):
            new_ledger_events.append({
                "event": "FUNDING_SETTLEMENT",
                "position_id": pos.get("position_id"),
                "vector": vec,
                "venue": pos.get("venue"),
                "symbol": pos.get("symbol"),
                "side": side,
                "settlements_hours": settlements,
                "from_utc": _iso_utc(prev_settled_through),
                "settled_through_utc": _iso_utc(settled_through),
                "booked_utc": now_iso,
                "capped_ann_rate_pct": float(capped_ann.quantize(Q2, rounding=ROUND_HALF_EVEN)),
                "funding_usd": format(tick_funding, "f"),
            })

        hold_hours = max(0.0, (now - opened_dt).total_seconds() / 3600.0)
        pnl_bp = (price_pnl / notional * Decimal("10000")) if notional > 0 else Decimal("0")
        prev_peak_bp = _dec(pos.get("peak_pnl_bp"))
        peak_pnl_bp = max(prev_peak_bp, pnl_bp) if not mark_quarantined else prev_peak_bp
        pos["peak_pnl_bp"] = format(peak_pnl_bp.quantize(Q2), "f")

        # Smart Profit Extractor Stage 3: 50% Partial Cash Harvest at >= +220 bp (take half off, let runner trail!)
        # Partial harvests realize 50% PnL/fees cleanly WITHOUT incrementing independent closed trade count or wins/losses.
        if (
            not mark_quarantined
            and not is_hedged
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
        # Never book fake realized exit P&L off a quarantined divergent mark!
        close_reason: Optional[str] = None
        if mark_quarantined:
            close_reason = None
        elif not is_hedged and peak_pnl_bp >= Decimal("150.0") and pnl_bp <= (peak_pnl_bp - Decimal("45.0")):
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
        elif vec == "HL_SPOT_PERP_BASIS":
            cur_basis_bp = abs(((cur_px - ora_px) / ora_px * Decimal("10000")) if ora_px > 0 else Decimal("0"))
            if cur_basis_bp <= Decimal("2.0") and hold_hours >= 1.0 and price_pnl > Decimal("0"):
                close_reason = f"BASIS_CONVERGED_{cur_basis_bp.quantize(Q2)}bp"
            elif pnl_bp <= Decimal("-200.0"):
                close_reason = "BASIS_STOP_200BP"
            elif hold_hours >= 168.0:
                close_reason = "BASIS_REBALANCE_7D"
        elif vec in ("HL_EXTREME_FUNDING_CARRY", "FUNDING_PERSISTENCE_CARRY"):
            if (pos.get("funding_rate_stale") or ann_rate_pct < Decimal("5.0")) and hold_hours >= 1.0:
                close_reason = "FUNDING_NORMALIZED"
            elif pnl_bp <= Decimal("-250.0"):
                close_reason = "STOP_LOSS_250BP"
            elif hold_hours >= 168.0:
                close_reason = "CARRY_REBALANCE_7D"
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
        elif vec == "MACRO_GOLD_TREND":
            if pnl_bp >= Decimal("250.0"):
                close_reason = "MACRO_GOLD_TP_250BP"
            elif pnl_bp <= Decimal("-200.0"):
                close_reason = "MACRO_GOLD_STOP_200BP"
            elif hold_hours >= 120.0:
                close_reason = "MACRO_GOLD_REBALANCE_5D"
        elif vec == "VOL_TAIL_OVERLAY":
            if pnl_bp >= Decimal("250.0"):
                close_reason = "VOL_TAIL_TP_250BP"
            elif pnl_bp <= Decimal("-180.0"):
                close_reason = "VOL_TAIL_STOP_180BP"
            elif hold_hours >= 48.0:
                close_reason = "VOL_TAIL_REBALANCE_48H"
        elif vec == "POLYMARKET_EVENT_ALPHA":
            if pnl_bp >= Decimal("350.0"):
                close_reason = "POLY_EVENT_TP_350BP"
            elif pnl_bp <= Decimal("-250.0"):
                close_reason = "POLY_EVENT_STOP_250BP"
            elif hold_hours >= 72.0:
                close_reason = "POLY_EVENT_REBALANCE_72H"
        elif vec == "BUBBLEMAP_CLUSTER_ALPHA":
            bm_stop = Decimal("-1200.0") if venue_l == "solana" else Decimal("-250.0")
            if pnl_bp >= Decimal("350.0"):
                close_reason = "BUBLOO_TP_350BP"
            elif pnl_bp <= bm_stop:
                close_reason = "BUBLOO_HARD_STOP"
            elif hold_hours >= 24.0:
                close_reason = "BUBLOO_SCALP_TIMEOUT_24H"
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
        if xarb_problem is not None:
            # W53: not one delta-neutral pair (stacked / orphan / same-side / unequal legs): flatten every leg of the coin now
            close_reason = f"XARB_{xarb_problem}_FLATTENED"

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
    # (Dollar-neutral relative-value pair families FACTOR_RV_DISPERSION, KALMAN_ECOSYSTEM_PAIRS & VOL_DISPERSION_RV stay unblocked.)
    _DIR_FAMILIES = frozenset({
        "MOMENTUM_BREAKOUT", "LIQUIDATION_REBOUND",
        "OI_CROWDING_SQUEEZE", "LEAD_LAG_CATCHUP", "SMC_LIQUIDITY_SWEEP",
    })
    open_dir_coin_side = {
        (_norm_coin(p.get("symbol", "")), str(p.get("side") or "").lower())
        for p in open_positions
        if str(p.get("vector") or "") in _DIR_FAMILIES
    }
    gross_open = sum((_dec(p.get("notional_usd")) for p in open_positions), Decimal("0"))
    # W53 hard ceilings: gross is capped on min(NAV now, starting capital), so booked paper profit can never lever the book up
    nav_pre_open = (STARTING_CAPITAL_USD + realized_pnl + accrued_funding
                    + sum((_dec(p.get("unrealized_pnl_usd")) for p in open_positions), Decimal("0")) - total_fees)
    gross_cap_base = min(nav_pre_open, STARTING_CAPITAL_USD) if nav_pre_open > 0 else Decimal("0")
    max_gross_usd = (gross_cap_base * MAX_GROSS_LEVERAGE).quantize(Q2, rounding=ROUND_DOWN)
    incumbent_max_gross_usd = (gross_cap_base * INCUMBENT_MAX_GROSS_LEVERAGE).quantize(Q2, rounding=ROUND_DOWN)

    def _within_hard_ceilings(legs_to_add: int, added_notional: Decimal) -> bool:
        """Checked before EVERY opening: open legs <= MAX_OPEN_POSITIONS and gross <= MAX_GROSS_LEVERAGE x min(NAV, start)."""
        return (len(open_positions) + legs_to_add) <= MAX_OPEN_POSITIONS and (gross_open + added_notional) <= max_gross_usd

    # Track historical family visits (closed + currently open) for deterministic UCB unvisited exploration reservation
    fam_visits: Dict[str, int] = {}
    open_count_by_family: Dict[str, int] = {}
    for _fv, _rec in family_closed_totals.items():
        fam_visits[_fv] = int(_rec.get("closed_count") or 0)
    for _p in open_positions:
        _fv = str(_p.get("vector") or "")
        fam_visits[_fv] = fam_visits.get(_fv, 0) + 1
        open_count_by_family[_fv] = open_count_by_family.get(_fv, 0) + 1

    # Portfolio-wide Bubblemap Rug-Shield Veto set (blocks ALL longs on tokens flagged for active mint/freeze/cabal risk!)
    _bm_blk = edge_scan.get("bubblemap_alpha") if isinstance(edge_scan.get("bubblemap_alpha"), Mapping) else {}
    vetoed_long_coins = {str(c).upper() for c in (_bm_blk.get("vetoed_hl_symbols") or [])}

    # Combine routed arb tickets + ALL non-arb, HyperEVM flash-arb, Shizu D1 daily gems & Bubblemap cluster alpha (22 families total!)
    shizu_ohlc_src = daily_ohlc_by_coin if daily_ohlc_by_coin is not None else edge_scan.get("daily_ohlc_by_coin")
    tickets = (
        list(router_plan.get("tickets") or [])
        + _generate_multi_family_live_signals(marks, edge_scan, STARTING_CAPITAL_USD)
        + _generate_shizu_daily_gem_signals(
            base,
            marks,
            STARTING_CAPITAL_USD,
            now,
            daily_ohlc_by_coin=shizu_ohlc_src if isinstance(shizu_ohlc_src, Mapping) else None,
            fetch_live_candles=bool(fetch_live_prices and live_marks is None),
        )
    )

    # Partition tickets cleanly into atomic settlements, XARB pairs, dollar-neutral 2-leg pairs, and single-leg tickets
    atomic_tickets: List[Mapping[str, Any]] = []
    xarb_by_coin: Dict[str, List[Mapping[str, Any]]] = {}
    dn_pairs_by_fam: Dict[str, Dict[str, List[Mapping[str, Any]]]] = {}
    single_by_fam: Dict[str, List[Mapping[str, Any]]] = {}
    candidate_order_fams: List[str] = []
    for t in tickets:
        if not isinstance(t, Mapping):
            continue
        vec = str(t.get("vector") or "")
        if not vec:
            continue
        if vec not in candidate_order_fams:
            candidate_order_fams.append(vec)
        if vec in ("HYPEREVM_ATOMIC_FLASH_ARB", "SOLANA_DEX_ATOMIC_ARB"):
            atomic_tickets.append(t)
        elif vec == "CROSS_VENUE_FUNDING_ARB":
            x_coin = _norm_coin(str(t.get("symbol") or ""))
            if x_coin:
                xarb_by_coin.setdefault(x_coin, []).append(t)
        elif vec in DOLLAR_NEUTRAL_PAIR_FAMILIES and t.get("pair_group"):
            dn_pairs_by_fam.setdefault(vec, {}).setdefault(str(t.get("pair_group")), []).append(t)
        else:
            single_by_fam.setdefault(vec, []).append(t)

    exploration_entries_this_tick: List[str] = []

    def _try_settle_atomic(t: Mapping[str, Any]) -> bool:
        nonlocal realized_pnl, total_fees, fills_total, wins, losses, extracted_vault
        nonlocal closed_trades, total_closed_trades_count
        vec = str(t.get("vector") or "")
        venue = str(t.get("venue") or "")
        sym = str(t.get("symbol") or "").upper()
        coin = _norm_coin(sym)
        b_mult = bandit_scales.get(vec, Decimal("1.00"))
        notional = (_dec(t.get("notional_usd")) * b_mult).quantize(Q2, rounding=ROUND_DOWN)
        if notional < Decimal("10.00"):
            return False

        # Atomic HyperEVM 0-bp Morpho/V3 Flash-Arb settles in same block (reverts atomically if unprofitable!)
        if vec == "HYPEREVM_ATOMIC_FLASH_ARB":
            opp = t.get("mev_opp") if isinstance(t.get("mev_opp"), Mapping) else None
            if opp is None or not opp.get("executable_now"):
                return False
            net_profit = _dec(opp.get("net_profit_usd")).quantize(Q2, rounding=ROUND_HALF_UP)
            if net_profit < Decimal("0.50"):
                return False
            recent_same = any(
                c.get("vector") == vec and _norm_coin(c.get("symbol", "")) == coin
                and (_parse_iso(c.get("closed_utc")) is not None and (now - _parse_iso(c.get("closed_utc"))).total_seconds() < 3600)
                for c in closed_trades[:25]
            )
            if recent_same:
                return False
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
            if fam_visits.get(vec, 0) == 0 and vec not in exploration_entries_this_tick:
                exploration_entries_this_tick.append(vec)
            fam_visits[vec] = fam_visits.get(vec, 0) + 1
            return True

        # Atomic Solana DEX arb settles immediately within the same block (atomic bundle) — record exact atomic trade
        if vec == "SOLANA_DEX_ATOMIC_ARB":
            sol_match = next(
                (x for x in (edge_scan.get("solana_dex_arbs") or []) if isinstance(x, Mapping) and str(x.get("symbol") or "").upper() == coin),
                None,
            )
            if sol_match is None:
                return False
            gross_bp = _dec(sol_match.get("spread_bp"))
            hurdle_bp = Decimal("18.0")
            if gross_bp <= hurdle_bp:
                return False
            recent_same = any(
                c.get("vector") == vec and _norm_coin(c.get("symbol", "")) == coin
                and (_parse_iso(c.get("closed_utc")) is not None and (now - _parse_iso(c.get("closed_utc"))).total_seconds() < 3600)
                for c in closed_trades[:20]
            )
            if recent_same:
                return False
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
            if fam_visits.get(vec, 0) == 0 and vec not in exploration_entries_this_tick:
                exploration_entries_this_tick.append(vec)
            fam_visits[vec] = fam_visits.get(vec, 0) + 1
            return True
        return False

    def _try_open_xarb_pair(
        coin: str,
        c_tickets: Sequence[Mapping[str, Any]],
        *,
        pos_cap: int,
        gross_cap: Decimal,
        allow_scale_down: bool,
        enforce_family_cap: bool,
    ) -> bool:
        nonlocal total_fees, fills_total, gross_open
        if coin in open_xarb_coins or coin in vetoed_long_coins:
            return False
        if enforce_family_cap and (open_count_by_family.get("CROSS_VENUE_FUNDING_ARB", 0) + 2) > MAX_POSITIONS_PER_INCUMBENT_FAMILY:
            return False
        xarb_b_mult = bandit_scales.get("CROSS_VENUE_FUNDING_ARB", Decimal("1.00"))
        if xarb_b_mult <= Decimal("0"):
            return False
        # W53: exactly one Hyperliquid leg + one external leg, opposite sides, in the direction the live spread pays, both venues'
        # rates live, and neither (venue, coin) leg already held: never a third leg, an orphan or a same-side pair
        chosen_pair: Optional[Tuple[Mapping[str, Any], Mapping[str, Any]]] = None
        for ta in c_tickets:
            va = str(ta.get("venue") or "").strip().lower()
            sa = str(ta.get("side") or "").strip().lower()
            if va != "hyperliquid" or sa not in ("long", "short"):
                continue
            for tb in c_tickets:
                vb = str(tb.get("venue") or "").strip().lower()
                sb = str(tb.get("side") or "").strip().lower()
                if not vb or vb == "hyperliquid" or sb not in ("long", "short") or sb == sa:
                    continue
                xk = f"{coin}:{vb.upper()}"
                if xk not in xarb_signed_map or not xarb_live_map.get(xk, False):
                    continue
                if ("CROSS_VENUE_FUNDING_ARB", "hyperliquid", coin) in open_keys or ("CROSS_VENUE_FUNDING_ARB", vb, coin) in open_keys:
                    continue
                if _xarb_leg_sign("hyperliquid", sa) * xarb_signed_map[xk] <= Decimal("0"):
                    continue
                chosen_pair = (ta, tb)
                break
            if chosen_pair is not None:
                break
        if chosen_pair is None:
            return False

        ta, tb = chosen_pair
        na = (_dec(ta.get("notional_usd")) * xarb_b_mult).quantize(Q2, rounding=ROUND_DOWN)
        nb = (_dec(tb.get("notional_usd")) * xarb_b_mult).quantize(Q2, rounding=ROUND_DOWN)
        leg_n_eq = min(na, nb)                       # strict delta neutrality: both legs carry the same notional
        if leg_n_eq < Decimal("10.00"):
            return False
        if (len(open_positions) + 2) > pos_cap:
            return False
        if (gross_open + leg_n_eq + leg_n_eq) > gross_cap:
            if not allow_scale_down:
                return False
            avail_each = ((gross_cap - gross_open) / Decimal("2")).quantize(Q2, rounding=ROUND_DOWN)
            if avail_each < Decimal("10.00"):
                return False
            leg_n_eq = min(leg_n_eq, avail_each)
        if not _within_hard_ceilings(2, leg_n_eq + leg_n_eq):
            return False
        na = nb = leg_n_eq

        ext_v = str(tb.get("venue") or "").strip().lower()
        xkey = f"{coin}:{ext_v.upper()}"
        signed_spread = xarb_signed_map.get(xkey, Decimal("0.00"))

        leg_specs: List[Tuple[Mapping[str, Any], Decimal, Decimal, Decimal, bool]] = []
        for leg_t, leg_n in ((ta, na), (tb, nb)):
            lv = str(leg_t.get("venue") or "").strip().lower()
            ls = str(leg_t.get("side") or "").strip().lower()
            px_override = _dec(leg_t.get("live_px_override"))
            lm, lo, l_has_basis = _venue_mark_and_oracle(marks, xarb_ext_px, lv, coin, px_override)
            if lm <= 0:
                return False
            half_spread_frac = Decimal("0.0002")
            l_fill = (lm * (Decimal("1") + half_spread_frac if ls == "long" else Decimal("1") - half_spread_frac)).quantize(Q6, rounding=ROUND_HALF_EVEN)
            if l_fill <= 0:
                return False
            leg_specs.append((leg_t, leg_n, lm, lo, l_has_basis))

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
            l_init_ann, l_capped = cap_funding_ann_pct((_xarb_leg_sign(lv, ls) * signed_spread) / Decimal("2"))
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
                "funding_capped": l_capped,
                "funding_settled_through_utc": _iso_utc(_floor_hour(now)),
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
            open_count_by_family["CROSS_VENUE_FUNDING_ARB"] = open_count_by_family.get("CROSS_VENUE_FUNDING_ARB", 0) + 1
            new_ledger_events.append({"event": "OPEN", **pos_rec})
        open_xarb_coins.add(coin)
        fam_visits["CROSS_VENUE_FUNDING_ARB"] = fam_visits.get("CROSS_VENUE_FUNDING_ARB", 0) + 2
        return True

    def _try_open_single(
        t: Mapping[str, Any],
        *,
        pos_cap: int,
        gross_cap: Decimal,
        allow_scale_down: bool,
        enforce_family_cap: bool,
    ) -> bool:
        nonlocal total_fees, fills_total, gross_open
        vec = str(t.get("vector") or "")
        venue = str(t.get("venue") or "")
        sym = str(t.get("symbol") or "").upper()
        coin = _norm_coin(sym)
        side = str(t.get("side") or "long").lower()
        if side == "long" and coin in vetoed_long_coins:
            return False
        if enforce_family_cap and open_count_by_family.get(vec, 0) >= MAX_POSITIONS_PER_INCUMBENT_FAMILY:
            return False
        b_mult = bandit_scales.get(vec, Decimal("1.00"))
        notional = (_dec(t.get("notional_usd")) * b_mult).quantize(Q2, rounding=ROUND_DOWN)
        cost_bp = _dec(t.get("est_one_way_cost_bp"), Decimal("6.5"))
        if notional < Decimal("10.00"):
            return False
        if len(open_positions) >= pos_cap:
            return False
        if (gross_open + notional) > gross_cap:
            if not allow_scale_down:
                return False
            avail = (gross_cap - gross_open).quantize(Q2, rounding=ROUND_DOWN)
            if avail < Decimal("10.00"):
                return False
            notional = min(notional, avail)
        if not _within_hard_ceilings(1, notional):
            return False
        okey = (vec, venue, coin)
        if okey in open_keys:
            return False
        if vec in _DIR_FAMILIES and (coin, side) in open_dir_coin_side:
            return False
        mrec = marks.get(coin)
        px_override = _dec(t.get("live_px_override"))
        mid_px, ora_px, has_own_basis = _venue_mark_and_oracle(marks, xarb_ext_px, venue, coin, px_override)
        if mid_px <= 0:
            return False
        half_spread_frac = Decimal("0.0002")
        fill_px = (mid_px * (Decimal("1") + half_spread_frac if side == "long" else Decimal("1") - half_spread_frac)).quantize(Q6, rounding=ROUND_HALF_EVEN)
        if fill_px <= 0:
            return False
        qty = (notional / fill_px).quantize(Q6, rounding=ROUND_DOWN)
        if qty <= 0:
            return False
        entry_fee = (notional * cost_bp / Decimal("10000")).quantize(Q2, rounding=ROUND_HALF_UP)
        total_fees = (total_fees + entry_fee).quantize(Q2, rounding=ROUND_HALF_UP)
        fills_total += 1
        init_ann = Decimal("0.00")
        if vec in ("HL_EXTREME_FUNDING_CARRY", "FUNDING_PERSISTENCE_CARRY") and mrec is not None:
            hl_f = mrec.get("funding_ann_pct", Decimal("0"))
            init_ann = hl_f if side == "short" else (-hl_f)
        init_ann, init_capped = cap_funding_ann_pct(init_ann)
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
            "funding_capped": init_capped,
            "funding_settled_through_utc": _iso_utc(_floor_hour(now)),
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
        open_count_by_family[vec] = open_count_by_family.get(vec, 0) + 1
        fam_visits[vec] = fam_visits.get(vec, 0) + 1
        new_ledger_events.append({"event": "OPEN", **pos_rec})
        return True

    def _try_open_dn_pair(
        vec: str,
        pair_legs: Sequence[Mapping[str, Any]],
        *,
        pos_cap: int,
        gross_cap: Decimal,
        allow_scale_down: bool,
        enforce_family_cap: bool,
    ) -> bool:
        nonlocal total_fees, fills_total, gross_open
        if len(pair_legs) != 2:
            return False
        if enforce_family_cap and (open_count_by_family.get(vec, 0) + 2) > MAX_POSITIONS_PER_INCUMBENT_FAMILY:
            return False
        b_mult = bandit_scales.get(vec, Decimal("1.00"))
        if b_mult <= Decimal("0"):
            return False
        if (len(open_positions) + 2) > pos_cap:
            return False
        ta, tb = pair_legs[0], pair_legs[1]
        na = (_dec(ta.get("notional_usd")) * b_mult).quantize(Q2, rounding=ROUND_DOWN)
        nb = (_dec(tb.get("notional_usd")) * b_mult).quantize(Q2, rounding=ROUND_DOWN)
        if na < Decimal("10.00") or nb < Decimal("10.00"):
            return False
        if (gross_open + na + nb) > gross_cap:
            if not allow_scale_down:
                return False
            avail_each = ((gross_cap - gross_open) / Decimal("2")).quantize(Q2, rounding=ROUND_DOWN)
            if avail_each < Decimal("10.00"):
                return False
            na = min(na, avail_each)
            nb = min(nb, avail_each)
        if not _within_hard_ceilings(2, na + nb):
            return False

        prepped: List[Tuple[Mapping[str, Any], str, str, str, str, Decimal, Decimal, Decimal, bool]] = []
        seen_okeys: set[Tuple[str, str, str]] = set()
        for leg_t, leg_n in ((ta, na), (tb, nb)):
            lv = str(leg_t.get("venue") or "")
            lsym = str(leg_t.get("symbol") or "").upper()
            lcoin = _norm_coin(lsym)
            lside = str(leg_t.get("side") or "long").lower()
            if lside == "long" and lcoin in vetoed_long_coins:
                return False
            okey = (vec, lv, lcoin)
            if okey in open_keys or okey in seen_okeys:
                return False
            seen_okeys.add(okey)
            px_override = _dec(leg_t.get("live_px_override"))
            lm, lo, l_has_basis = _venue_mark_and_oracle(marks, xarb_ext_px, lv, lcoin, px_override)
            if lm <= 0:
                return False
            half_spread_frac = Decimal("0.0002")
            l_fill = (lm * (Decimal("1") + half_spread_frac if lside == "long" else Decimal("1") - half_spread_frac)).quantize(Q6, rounding=ROUND_HALF_EVEN)
            if l_fill <= 0 or (leg_n / l_fill).quantize(Q6, rounding=ROUND_DOWN) <= 0:
                return False
            prepped.append((leg_t, lv, lsym, lcoin, lside, leg_n, lm, lo, l_has_basis))

        pg_id = str(ta.get("pair_group") or f"dn-{vec}-{fills_total + 1}")
        for leg_t, lv, lsym, lcoin, lside, leg_n, lm, lo, l_has_basis in prepped:
            cost_bp = _dec(leg_t.get("est_one_way_cost_bp"), Decimal("6.5"))
            half_spread_frac = Decimal("0.0002")
            l_fill = (lm * (Decimal("1") + half_spread_frac if lside == "long" else Decimal("1") - half_spread_frac)).quantize(Q6, rounding=ROUND_HALF_EVEN)
            l_qty = (leg_n / l_fill).quantize(Q6, rounding=ROUND_DOWN)
            l_entry_fee = (leg_n * cost_bp / Decimal("10000")).quantize(Q2, rounding=ROUND_HALF_UP)
            total_fees = (total_fees + l_entry_fee).quantize(Q2, rounding=ROUND_HALF_UP)
            fills_total += 1
            entry_basis_bp = (
                ((lm - lo) / lo * Decimal("10000")).quantize(Q2, rounding=ROUND_HALF_EVEN)
                if (l_has_basis and lo > 0)
                else Decimal("0.00")
            )
            pos_rec = {
                "position_id": str(leg_t.get("client_id") or f"pos-{lv}-{lcoin}-{fills_total}"),
                "pair_id": pg_id,
                "vector": vec,
                "venue": lv,
                "symbol": lsym,
                "coin": lcoin,
                "side": lside,
                "notional_usd": format(leg_n, "f"),
                "qty": format(l_qty, "f"),
                "entry_fill_px": format(l_fill, "f"),
                "mark_px": format(lm, "f"),
                "entry_basis_bp": format(entry_basis_bp, "f"),
                "one_way_cost_bp": float(cost_bp),
                "entry_fee_usd": format(l_entry_fee, "f"),
                "funding_earned_usd": "0.00",
                "unrealized_pnl_usd": "0.00",
                "total_pos_pnl_usd": format((-l_entry_fee).quantize(Q2), "f"),
                "live_funding_ann_pct": 0.0,
                "funding_capped": False,
                "funding_settled_through_utc": _iso_utc(_floor_hour(now)),
                "xarb_key": "",
                "expected_edge": str(leg_t.get("expected_edge") or ""),
                "opened_utc": now_iso,
                "hold_hours": 0.0,
                "execution_mode": EXECUTION_MODE,
            }
            open_positions.append(pos_rec)
            open_keys.add((vec, lv, lcoin))
            gross_open += leg_n
            open_count_by_family[vec] = open_count_by_family.get(vec, 0) + 1
            new_ledger_events.append({"event": "OPEN", **pos_rec})
        fam_visits[vec] = fam_visits.get(vec, 0) + 2
        return True

    # Phase 0: Same-block atomic settlements (zero open slots or balance-sheet gross consumed)
    for t in atomic_tickets:
        _try_settle_atomic(t)

    # Phase 1: Deterministic UCB Exploration Priority — every unvisited family (0 closed & 0 open, non-bleeder)
    # gets FIRST access to reserved exploration slots & gross budget so incumbents can never starve them!
    ordered_fams = list(CATALOGUED_22_FAMILIES) + sorted(f for f in candidate_order_fams if f not in CATALOGUED_22_FAMILIES)
    unvisited_with_cands: List[Tuple[str, Decimal]] = []
    for fam in ordered_fams:
        if fam_visits.get(fam, 0) > 0:
            continue
        b_mult = bandit_scales.get(fam, Decimal("1.00"))
        if b_mult <= Decimal("0"):
            continue
        est_need = Decimal("0")
        if fam == "CROSS_VENUE_FUNDING_ARB" and xarb_by_coin:
            first_c = next(iter(xarb_by_coin.values()))
            est_need = sum((_dec(t.get("notional_usd")) * b_mult for t in first_c[:2]), Decimal("0"))
        elif fam in dn_pairs_by_fam and dn_pairs_by_fam[fam]:
            first_legs = next(iter(dn_pairs_by_fam[fam].values()))
            est_need = sum((_dec(t.get("notional_usd")) * b_mult for t in first_legs[:2]), Decimal("0"))
        elif fam in single_by_fam and single_by_fam[fam]:
            est_need = _dec(single_by_fam[fam][0].get("notional_usd")) * b_mult
        if est_need > Decimal("0"):
            unvisited_with_cands.append((fam, est_need.quantize(Q2, rounding=ROUND_DOWN)))

    for idx_u, (fam, _est_need) in enumerate(unvisited_with_cands):
        rem_fams = len(unvisited_with_cands) - idx_u
        rem_gross = max(Decimal("0.00"), max_gross_usd - gross_open)
        rem_total_need = sum((need for _, need in unvisited_with_cands[idx_u:]), Decimal("0.00"))
        if rem_total_need <= rem_gross:
            fam_gross_cap = max_gross_usd
        else:
            fair_share = (rem_gross / Decimal(max(1, rem_fams))).quantize(Q2, rounding=ROUND_DOWN)
            fam_gross_cap = min(max_gross_usd, (gross_open + max(Decimal("50.00"), fair_share)).quantize(Q2))
        entered = False
        if fam == "CROSS_VENUE_FUNDING_ARB":
            for x_coin, c_tks in xarb_by_coin.items():
                if _try_open_xarb_pair(x_coin, c_tks, pos_cap=MAX_OPEN_POSITIONS, gross_cap=fam_gross_cap, allow_scale_down=True, enforce_family_cap=False):
                    entered = True
                    break
        elif fam in dn_pairs_by_fam:
            for _pg, legs in dn_pairs_by_fam[fam].items():
                if _try_open_dn_pair(fam, legs, pos_cap=MAX_OPEN_POSITIONS, gross_cap=fam_gross_cap, allow_scale_down=True, enforce_family_cap=False):
                    entered = True
                    break
        if not entered and fam in single_by_fam:
            for tk in single_by_fam[fam]:
                if _try_open_single(tk, pos_cap=MAX_OPEN_POSITIONS, gross_cap=fam_gross_cap, allow_scale_down=True, enforce_family_cap=False):
                    entered = True
                    break
        if entered and fam not in exploration_entries_this_tick:
            exploration_entries_this_tick.append(fam)

    # Phase 2: Incumbent & secondary fills (reserve exploration headroom whenever any catalogued family remains unvisited)
    has_unvisited_catalog = any(
        fam_visits.get(f, 0) == 0 and bandit_scales.get(f, Decimal("1.00")) > Decimal("0")
        for f in CATALOGUED_22_FAMILIES
    )
    inc_pos_cap = INCUMBENT_MAX_OPEN_POSITIONS if has_unvisited_catalog else MAX_OPEN_POSITIONS
    inc_gross_cap = incumbent_max_gross_usd if has_unvisited_catalog else max_gross_usd

    for x_coin, c_tks in xarb_by_coin.items():
        _try_open_xarb_pair(x_coin, c_tks, pos_cap=inc_pos_cap, gross_cap=inc_gross_cap, allow_scale_down=False, enforce_family_cap=True)

    for fam, pg_map in dn_pairs_by_fam.items():
        for _pg, legs in pg_map.items():
            _try_open_dn_pair(fam, legs, pos_cap=inc_pos_cap, gross_cap=inc_gross_cap, allow_scale_down=False, enforce_family_cap=True)

    for fam in candidate_order_fams:
        for tk in single_by_fam.get(fam, ()):
            _try_open_single(tk, pos_cap=inc_pos_cap, gross_cap=inc_gross_cap, allow_scale_down=False, enforce_family_cap=True)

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

    visited_catalog = [f for f in CATALOGUED_22_FAMILIES if fam_visits.get(f, 0) > 0]
    unvisited_catalog = [f for f in CATALOGUED_22_FAMILIES if fam_visits.get(f, 0) == 0]
    families_coverage = {
        "catalogued_total": len(CATALOGUED_22_FAMILIES),
        "visited_count": len(visited_catalog),
        "unvisited_count": len(unvisited_catalog),
        "unvisited_families": unvisited_catalog,
        "exploration_entries_this_tick": exploration_entries_this_tick,
        "exploration_reserve_active": bool(unvisited_catalog),
    }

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
        "families_coverage": families_coverage,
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
    # W53: persisted truth audit (sticky until a clean reset) so inflated legacy paper state can never masquerade as real profit
    out["integrity_audit"] = audit_book_state_integrity({**out, "integrity_audit": book.get("integrity_audit")})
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
