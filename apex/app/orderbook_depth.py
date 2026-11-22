"""Read-only L2 orderbook microstructure analytics and multi-venue liquidity engine.

Why this module exists
----------------------
APEX Terminal needs institutional-grade depth, imbalance, realistic execution impact,
and multi-venue liquidity consolidation without pulling heavy numerical dependencies
or ever touching live order paths. Every function here is pure, deterministic,
stdlib-only, JSON-safe, and side-effect-free (no network, no disk I/O, no orders).

Mathematical Specification
--------------------------
Input representation:
    Each L2 side is a sequence of resting price tiers ``[px, sz]`` (or ``(px, sz)``
    or dicts with ``px``/``price`` and ``sz``/``size``), where:
      - ``px`` > 0 is the quote price in USD per base unit.
      - ``sz`` > 0 is resting quantity in base asset units.
      - Level notional in USD is ``usd_i = px_i * sz_i``.
    Malformed, non-finite (NaN / Inf), or non-positive entries are discarded.
    Duplicate price tiers on the same side are summed before sorting:
      - Bids are sorted descending by price: ``b_0 > b_1 > ... > b_{m-1}``.
      - Asks are sorted ascending by price:  ``a_0 < a_1 < ... < a_{n-1}``.

Top-of-book & Micro-price:
    best_bid   = b_0.px  (None if bids empty)
    best_ask   = a_0.px  (None if asks empty)
    mid        = (best_bid + best_ask) / 2
    spread_usd = best_ask - best_bid                  (negative if crossed)
    spread_bp  = (spread_usd / mid) * 10_000          (bps)
    micro_price = (best_bid * a_0.sz + best_ask * b_0.sz) / (b_0.sz + a_0.sz)
    Identity: micro_price == mid + 0.5 * spread_usd * obi_1.

Order-Book Imbalance (OBI):
    For top ``k`` price levels (k in {1, 5, 20}), using base sizes:
        B_k = sum_{i=0}^{min(k, m)-1} b_i.sz
        A_k = sum_{i=0}^{min(k, n)-1} a_i.sz
        obi_k = (B_k - A_k) / (B_k + A_k)   in [-1.0, +1.0],  0.0 if B_k + A_k == 0.
    Sign convention: +1.0 = bid-only (buy pressure), -1.0 = ask-only (sell pressure).

Execution Realism — Exact L2 Book Walk (NEVER mid fills):
    For a target USD notional ``S > 0``:
      - Buy orders consume resting asks ascending from ``a_0``.
      - Sell orders consume resting bids descending from ``b_0``.
    At tier ``i`` with price ``p_i`` and notional ``u_i = p_i * q_i``:
        take_usd_i = min(remaining_usd, u_i)
        take_qty_i = take_usd_i / p_i
    Totals:
        filled_usd = sum(take_usd_i),   filled_qty = sum(take_qty_i)
        fill_pct   = clamp(100.0 * filled_usd / S, 0.0, 100.0)
        vwap       = filled_usd / filled_qty   (None if filled_qty == 0)
        buy  slippage_bp = ((vwap - mid) / mid) * 10_000
        sell slippage_bp = ((mid - vwap) / mid) * 10_000
    On any uncrossed book, buy ``vwap >= best_ask > mid`` and sell ``vwap <= best_bid < mid``,
    so slippage strictly reflects at least the half-spread plus depth walk.

Kyle's Lambda (``kyle_lambda_bp_per_100k``):
    Linear immediate price-impact slope in bps per $100,000 of executed notional:
        slippage_bp(Q) = alpha + lambda * (Q / 100_000)
    Estimated by OLS across executed (non-saturated-duplicate) walk points on both
    sides. Using actual ``filled_usd`` (not requested size) prevents thin books from
    appearing artificially liquid when large orders only partially fill. When fewer
    than two distinct executed points exist across benchmark sizes, falls back to
    the cumulative level-by-level walk points of the book.

Multi-Venue Consolidation & Cross-Venue Arbitrage:
    Given ``venue_books = {venue: {"bids": [...], "asks": [...], "fee_bp": f_v}}``:
      - Raw NBBO: ``best_bid = max_v(bid_v)``, ``best_ask = min_v(ask_v)``.
      - Fee-adjusted touch on venue ``v`` with taker fee ``f_v`` bps:
            net_bid_v = best_bid_v * (1 - f_v / 10_000)
            net_ask_v = best_ask_v * (1 + f_v / 10_000)
      - ``crossed_spread_bp``: raw NBBO crossing ``max(0.0, (best_bid - best_ask) / mid * 10_000)``.
      - Cross-venue arbitrage is detected (``arb_detected = True``) strictly when
        there exist two distinct venues ``buy_v != sell_v`` such that
        ``net_bid_{sell_v} > net_ask_{buy_v}``. Overlapping levels are walked to
        compute exact executable arbitrage quantity, USD notional, and net profit.
"""
from __future__ import annotations

import math
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

BPS_SCALE = 10_000.0
KYLE_NOTIONAL_UNIT_USD = 100_000.0
DEFAULT_SIZES_USD: Tuple[float, ...] = (1000.0, 10000.0, 50000.0, 250000.0)


def _finite_float(val: Any) -> Optional[float]:
    """Parse ``val`` to a finite float, rejecting bools, NaN, and Inf."""
    if isinstance(val, bool) or val is None:
        return None
    try:
        x = float(val)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _parse_level(item: Any) -> Optional[Tuple[float, float]]:
    """Extract a valid positive ``(px, sz)`` pair from sequence or dict."""
    px_raw: Any = None
    sz_raw: Any = None
    if isinstance(item, Mapping):
        px_raw = item.get("px", item.get("price"))
        sz_raw = item.get("sz", item.get("size", item.get("qty")))
    elif isinstance(item, (list, tuple)) and len(item) >= 2:
        px_raw, sz_raw = item[0], item[1]
    else:
        return None
    px = _finite_float(px_raw)
    sz = _finite_float(sz_raw)
    if px is None or sz is None or px <= 0.0 or sz <= 0.0:
        return None
    usd = px * sz
    if not math.isfinite(usd) or usd <= 0.0:
        return None
    return (px, sz)


def _sanitize_side(levels: Any, descending: bool) -> List[Tuple[float, float]]:
    """Filter malformed levels, aggregate duplicate prices, and sort by priority."""
    if levels is None or isinstance(levels, (str, bytes, Mapping)):
        return []
    agg: Dict[float, float] = {}
    try:
        iterator = iter(levels)
    except TypeError:
        return []
    for raw in iterator:
        parsed = _parse_level(raw)
        if parsed is None:
            continue
        px, sz = parsed
        agg[px] = agg.get(px, 0.0) + sz
    cleaned = [(px, sz) for px, sz in agg.items() if math.isfinite(sz) and sz > 0.0]
    cleaned.sort(key=lambda pair: pair[0], reverse=descending)
    return cleaned


def _sanitize_sizes(sizes_usd: Any) -> List[float]:
    """Filter requested benchmark USD sizes to finite strictly positive floats."""
    if sizes_usd is None or isinstance(sizes_usd, (str, bytes, Mapping)):
        return []
    out: List[float] = []
    try:
        iterator = iter(sizes_usd)
    except TypeError:
        return []
    for raw in iterator:
        x = _finite_float(raw)
        if x is not None and x > 0.0:
            out.append(x)
    return out


def _compute_obi(
    bids: Sequence[Tuple[float, float]],
    asks: Sequence[Tuple[float, float]],
    depth: int,
) -> float:
    """Compute top-``depth`` base-size order-book imbalance strictly in [-1.0, 1.0]."""
    bid_sz = sum(sz for _, sz in bids[:depth])
    ask_sz = sum(sz for _, sz in asks[:depth])
    total = bid_sz + ask_sz
    if total <= 0.0 or not math.isfinite(total):
        return 0.0
    obi = (bid_sz - ask_sz) / total
    if obi > 1.0:
        return 1.0
    if obi < -1.0:
        return -1.0
    return obi


def _walk_side(
    levels: Sequence[Tuple[float, float]],
    size_usd: float,
    side: str,
    mid: Optional[float],
    touch_px: Optional[float],
) -> Dict[str, Any]:
    """Walk resting L2 levels to execute ``size_usd`` notional without mid fills."""
    if not levels or size_usd <= 0.0:
        return {
            "vwap": None,
            "slippage_bp": None,
            "impact_vs_touch_bp": None,
            "fill_pct": 0.0,
            "filled_usd": 0.0,
            "filled_qty": 0.0,
            "levels_consumed": 0,
            "worst_px": None,
            "partial": True,
        }

    remaining = size_usd
    filled_usd = 0.0
    filled_qty = 0.0
    levels_consumed = 0
    worst_px: Optional[float] = None

    for px, sz in levels:
        if remaining <= 1e-12:
            break
        level_usd = px * sz
        if level_usd <= 0.0 or not math.isfinite(level_usd):
            continue
        levels_consumed += 1
        worst_px = px
        if remaining <= level_usd:
            take_usd = remaining
            take_qty = take_usd / px
            filled_usd += take_usd
            filled_qty += take_qty
            remaining = 0.0
            break
        filled_usd += level_usd
        filled_qty += sz
        remaining -= level_usd

    if filled_qty <= 0.0 or filled_usd <= 0.0:
        return {
            "vwap": None,
            "slippage_bp": None,
            "impact_vs_touch_bp": None,
            "fill_pct": 0.0,
            "filled_usd": 0.0,
            "filled_qty": 0.0,
            "levels_consumed": 0,
            "worst_px": None,
            "partial": True,
        }

    if levels_consumed == 1 and worst_px is not None:
        vwap = worst_px
    else:
        vwap = filled_usd / filled_qty
        if touch_px is not None and worst_px is not None:
            lo_px = min(touch_px, worst_px)
            hi_px = max(touch_px, worst_px)
            vwap = min(hi_px, max(lo_px, vwap))
    fill_pct = min(100.0, max(0.0, (filled_usd / size_usd) * 100.0))
    partial = remaining > max(1e-9, size_usd * 1e-12)
    if not partial:
        fill_pct = 100.0
        filled_usd = size_usd

    slippage_bp: Optional[float] = None
    if mid is not None and mid > 0.0:
        if side == "buy":
            slippage_bp = ((vwap - mid) / mid) * BPS_SCALE
        else:
            slippage_bp = ((mid - vwap) / mid) * BPS_SCALE

    impact_vs_touch_bp: Optional[float] = None
    if touch_px is not None and touch_px > 0.0:
        if side == "buy":
            impact_vs_touch_bp = ((vwap - touch_px) / touch_px) * BPS_SCALE
        else:
            impact_vs_touch_bp = ((touch_px - vwap) / touch_px) * BPS_SCALE
        if abs(impact_vs_touch_bp) < 1e-12:
            impact_vs_touch_bp = 0.0

    return {
        "vwap": vwap,
        "slippage_bp": slippage_bp,
        "impact_vs_touch_bp": impact_vs_touch_bp,
        "fill_pct": fill_pct,
        "filled_usd": filled_usd,
        "filled_qty": filled_qty,
        "levels_consumed": levels_consumed,
        "worst_px": worst_px,
        "partial": partial,
    }


def _ols_slope(points: Sequence[Tuple[float, float]]) -> Optional[float]:
    """Compute OLS slope dy/dx for ``(x, y)`` pairs, or None if x has zero variance."""
    if len(points) < 2:
        return None
    n = float(len(points))
    mean_x = sum(x for x, _ in points) / n
    mean_y = sum(y for _, y in points) / n
    sxx = sum((x - mean_x) ** 2 for x, _ in points)
    if sxx <= 1e-18 or not math.isfinite(sxx):
        return None
    sxy = sum((x - mean_x) * (y - mean_y) for x, y in points)
    slope = sxy / sxx
    return slope if math.isfinite(slope) else None


def _level_walk_points(
    levels: Sequence[Tuple[float, float]],
    side: str,
    mid: float,
) -> List[Tuple[float, float]]:
    """Generate cumulative (notional_100k, slippage_bp) walk points at each price tier."""
    pts: List[Tuple[float, float]] = []
    cum_usd = 0.0
    cum_qty = 0.0
    for px, sz in levels:
        cum_usd += px * sz
        cum_qty += sz
        if cum_qty <= 0.0:
            continue
        vwap = cum_usd / cum_qty
        slip = ((vwap - mid) / mid) * BPS_SCALE if side == "buy" else ((mid - vwap) / mid) * BPS_SCALE
        if math.isfinite(slip):
            pts.append((cum_usd / KYLE_NOTIONAL_UNIT_USD, slip))
    return pts


def _estimate_kyle_lambda(
    bids: Sequence[Tuple[float, float]],
    asks: Sequence[Tuple[float, float]],
    mid: Optional[float],
    impact_table: Sequence[Mapping[str, Any]],
) -> Optional[float]:
    """Estimate linear immediate price impact slope (bps per $100k executed notional)."""
    if mid is None or mid <= 0.0 or (not bids and not asks):
        return None

    def _side_points(side_key: str) -> List[Tuple[float, float]]:
        pts: List[Tuple[float, float]] = []
        seen_saturated = False
        for row in impact_table:
            leg = row.get(side_key)
            if not isinstance(leg, Mapping):
                continue
            filled_usd = leg.get("filled_usd")
            slip = leg.get("slippage_bp")
            partial = bool(leg.get("partial"))
            if filled_usd is None or slip is None or filled_usd <= 0.0:
                continue
            if partial:
                if seen_saturated:
                    continue
                seen_saturated = True
            pts.append((float(filled_usd) / KYLE_NOTIONAL_UNIT_USD, float(slip)))
        return pts

    slopes: List[float] = []
    for side_key, levels, walk_side in (("buy", asks, "buy"), ("sell", bids, "sell")):
        pts = _side_points(side_key)
        slope = _ols_slope(pts)
        if slope is None and len(levels) >= 2:
            slope = _ols_slope(_level_walk_points(levels, walk_side, mid))
        if slope is not None:
            slopes.append(slope)

    if slopes:
        avg_slope = sum(slopes) / len(slopes)
        if abs(avg_slope) < 1e-12:
            return 0.0
        return avg_slope

    # Single-tier book on both sides has zero marginal depth impact beyond half-spread.
    if bids or asks:
        return 0.0
    return None


def _build_depth_curve_side(
    levels: Sequence[Tuple[float, float]],
    mid: Optional[float],
) -> List[Dict[str, Any]]:
    """Build cumulative depth points ordered from touch outward for Canvas plotting."""
    out: List[Dict[str, Any]] = []
    cum_sz = 0.0
    cum_usd = 0.0
    for px, sz in levels:
        usd = px * sz
        cum_sz += sz
        cum_usd += usd
        dist_bp: Optional[float] = None
        if mid is not None and mid > 0.0:
            dist_bp = ((px - mid) / mid) * BPS_SCALE
        out.append(
            {
                "px": px,
                "sz": sz,
                "usd": usd,
                "cum_sz": cum_sz,
                "cum_usd": cum_usd,
                "dist_bp": dist_bp,
            }
        )
    return out


def book_analytics(
    bids: Iterable[Any],
    asks: Iterable[Any],
    sizes_usd: Sequence[float] = DEFAULT_SIZES_USD,
) -> Dict[str, Any]:
    """Compute microstructure metrics, L2 execution walk impact, and Canvas depth curves.

    Parameters
    ----------
    bids, asks:
        Resting L2 levels as ``[[px, sz], ...]`` (price in USD, size in base units).
    sizes_usd:
        Benchmark USD order notionals for exact buy & sell L2 walk impact analysis.

    Returns
    -------
    dict
        JSON-safe dictionary containing BBO, spread, micro-price, OBI (1/5/20),
        bid/ask USD depth, Kyle's lambda (bp per $100k), ``impact_table``, and
        cumulative ``depth_curve`` arrays.
    """
    clean_bids = _sanitize_side(bids, descending=True)
    clean_asks = _sanitize_side(asks, descending=False)
    clean_sizes = _sanitize_sizes(sizes_usd)

    best_bid = clean_bids[0][0] if clean_bids else None
    best_bid_sz = clean_bids[0][1] if clean_bids else None
    best_ask = clean_asks[0][0] if clean_asks else None
    best_ask_sz = clean_asks[0][1] if clean_asks else None

    mid: Optional[float] = None
    spread_usd: Optional[float] = None
    spread_bp: Optional[float] = None
    micro_price: Optional[float] = None
    crossed = False

    if best_bid is not None and best_ask is not None:
        mid = 0.5 * (best_bid + best_ask)
        spread_usd = best_ask - best_bid
        crossed = best_bid >= best_ask
        if mid > 0.0:
            spread_bp = (spread_usd / mid) * BPS_SCALE
        if best_bid_sz is not None and best_ask_sz is not None:
            denom = best_bid_sz + best_ask_sz
            if denom > 0.0:
                micro_price = (best_bid * best_ask_sz + best_ask * best_bid_sz) / denom

    obi_1 = _compute_obi(clean_bids, clean_asks, 1)
    obi_5 = _compute_obi(clean_bids, clean_asks, 5)
    obi_20 = _compute_obi(clean_bids, clean_asks, 20)

    bid_depth_usd = sum(px * sz for px, sz in clean_bids)
    ask_depth_usd = sum(px * sz for px, sz in clean_asks)

    impact_table: List[Dict[str, Any]] = []
    for s in clean_sizes:
        buy_leg = _walk_side(clean_asks, s, "buy", mid, best_ask)
        sell_leg = _walk_side(clean_bids, s, "sell", mid, best_bid)
        buy_slip = buy_leg["slippage_bp"]
        sell_slip = sell_leg["slippage_bp"]
        avg_slip: Optional[float] = None
        if buy_slip is not None and sell_slip is not None:
            avg_slip = 0.5 * (buy_slip + sell_slip)
        impact_table.append(
            {
                "size_usd": s,
                "buy": buy_leg,
                "sell": sell_leg,
                "buy_vwap": buy_leg["vwap"],
                "buy_slippage_bp": buy_slip,
                "buy_fill_pct": buy_leg["fill_pct"],
                "sell_vwap": sell_leg["vwap"],
                "sell_slippage_bp": sell_slip,
                "sell_fill_pct": sell_leg["fill_pct"],
                "avg_slippage_bp": avg_slip,
            }
        )

    kyle_lambda = _estimate_kyle_lambda(clean_bids, clean_asks, mid, impact_table)

    bid_curve = _build_depth_curve_side(clean_bids, mid)
    ask_curve = _build_depth_curve_side(clean_asks, mid)

    return {
        "best_bid": best_bid,
        "best_ask": best_ask,
        "best_bid_sz": best_bid_sz,
        "best_ask_sz": best_ask_sz,
        "mid": mid,
        "spread_usd": spread_usd,
        "spread_bp": spread_bp,
        "crossed": crossed,
        "micro_price": micro_price,
        "obi_1": obi_1,
        "obi_5": obi_5,
        "obi_20": obi_20,
        "bid_depth_usd": bid_depth_usd,
        "ask_depth_usd": ask_depth_usd,
        "bid_levels": len(clean_bids),
        "ask_levels": len(clean_asks),
        "kyle_lambda_bp_per_100k": kyle_lambda,
        "impact_table": impact_table,
        "depth_curve": {
            "mid": mid,
            "bids": bid_curve,
            "asks": ask_curve,
            "max_cum_usd": max(bid_depth_usd, ask_depth_usd),
        },
    }


def _executable_cross_venue_arb(
    buy_asks: Sequence[Tuple[float, float]],
    buy_fee_bp: float,
    sell_bids: Sequence[Tuple[float, float]],
    sell_fee_bp: float,
) -> Dict[str, float]:
    """Walk overlapping ask/bid tiers across two venues while net_sell > net_buy."""
    buy_mult = 1.0 + buy_fee_bp / BPS_SCALE
    sell_mult = 1.0 - sell_fee_bp / BPS_SCALE

    i = 0
    j = 0
    rem_ask = buy_asks[0][1] if buy_asks else 0.0
    rem_bid = sell_bids[0][1] if sell_bids else 0.0

    total_qty = 0.0
    total_buy_gross = 0.0
    total_sell_gross = 0.0
    total_profit = 0.0

    while i < len(buy_asks) and j < len(sell_bids):
        ask_px = buy_asks[i][0]
        bid_px = sell_bids[j][0]
        net_buy = ask_px * buy_mult
        net_sell = bid_px * sell_mult
        if net_sell <= net_buy:
            break
        qty = min(rem_ask, rem_bid)
        if qty > 0.0:
            total_qty += qty
            total_buy_gross += qty * ask_px
            total_sell_gross += qty * bid_px
            total_profit += qty * (net_sell - net_buy)
        rem_ask -= qty
        rem_bid -= qty
        if rem_ask <= 1e-12:
            i += 1
            rem_ask = buy_asks[i][1] if i < len(buy_asks) else 0.0
        if rem_bid <= 1e-12:
            j += 1
            rem_bid = sell_bids[j][1] if j < len(sell_bids) else 0.0

    return {
        "max_executable_qty": total_qty,
        "max_executable_usd": total_buy_gross,
        "sell_notional_usd": total_sell_gross,
        "est_profit_usd": total_profit,
    }


def consolidate_books(
    venue_books: Mapping[str, Mapping[str, Any]],
    sizes_usd: Sequence[float] = DEFAULT_SIZES_USD,
) -> Dict[str, Any]:
    """Merge L2 orderbooks across multiple venues into a consolidated NBBO & arb report.

    Parameters
    ----------
    venue_books:
        Mapping ``{venue_name: {"bids": [...], "asks": [...], "fee_bp": float}}``.
    sizes_usd:
        Benchmark USD order notionals passed to consolidated ``book_analytics``.

    Returns
    -------
    dict
        JSON-safe dict containing consolidated NBBO, fee-adjusted best bid/ask,
        raw and fee-adjusted cross-venue spread bps, ``arb_detected`` flag and
        detailed executable ``arb_opportunity``, per-venue ``venue_shares``,
        merged ``consolidated_bids`` / ``consolidated_asks``, and full consolidated
        ``analytics``.
    """
    if not isinstance(venue_books, Mapping) or not venue_books:
        empty_analytics = book_analytics([], [], sizes_usd=sizes_usd)
        return {
            "venues": [],
            "best_bid": None,
            "best_bid_venue": None,
            "best_ask": None,
            "best_ask_venue": None,
            "mid": None,
            "nbbo_spread_usd": None,
            "nbbo_spread_bp": None,
            "fee_adjusted_best_bid": None,
            "fee_adjusted_best_bid_venue": None,
            "fee_adjusted_best_ask": None,
            "fee_adjusted_best_ask_venue": None,
            "crossed_spread_bp": 0.0,
            "fee_adjusted_crossed_spread_bp": 0.0,
            "net_arb_edge_bp": None,
            "arb_detected": False,
            "arb_opportunity": None,
            "venue_shares": {},
            "consolidated_bids": [],
            "consolidated_asks": [],
            "analytics": empty_analytics,
        }

    parsed_venues: Dict[str, Dict[str, Any]] = {}
    merged_bids_map: Dict[float, float] = {}
    merged_asks_map: Dict[float, float] = {}

    for raw_name in sorted(venue_books.keys(), key=str):
        vname = str(raw_name).strip()
        if not vname:
            continue
        payload = venue_books.get(raw_name)
        if not isinstance(payload, Mapping):
            payload = {}
        bids = _sanitize_side(payload.get("bids"), descending=True)
        asks = _sanitize_side(payload.get("asks"), descending=False)
        fee_bp = _finite_float(payload.get("fee_bp"))
        if fee_bp is None:
            fee_bp = 0.0

        for px, sz in bids:
            merged_bids_map[px] = merged_bids_map.get(px, 0.0) + sz
        for px, sz in asks:
            merged_asks_map[px] = merged_asks_map.get(px, 0.0) + sz

        v_best_bid = bids[0][0] if bids else None
        v_best_bid_sz = bids[0][1] if bids else 0.0
        v_best_ask = asks[0][0] if asks else None
        v_best_ask_sz = asks[0][1] if asks else 0.0

        v_net_bid = (
            v_best_bid * (1.0 - fee_bp / BPS_SCALE)
            if v_best_bid is not None
            else None
        )
        v_net_ask = (
            v_best_ask * (1.0 + fee_bp / BPS_SCALE)
            if v_best_ask is not None
            else None
        )

        bid_usd = sum(px * sz for px, sz in bids)
        ask_usd = sum(px * sz for px, sz in asks)

        parsed_venues[vname] = {
            "bids": bids,
            "asks": asks,
            "fee_bp": fee_bp,
            "best_bid": v_best_bid,
            "best_bid_sz": v_best_bid_sz,
            "best_ask": v_best_ask,
            "best_ask_sz": v_best_ask_sz,
            "fee_adjusted_best_bid": v_net_bid,
            "fee_adjusted_best_ask": v_net_ask,
            "bid_depth_usd": bid_usd,
            "ask_depth_usd": ask_usd,
            "total_depth_usd": bid_usd + ask_usd,
        }

    consolidated_bids = sorted(merged_bids_map.items(), key=lambda x: x[0], reverse=True)
    consolidated_asks = sorted(merged_asks_map.items(), key=lambda x: x[0])

    analytics = book_analytics(consolidated_bids, consolidated_asks, sizes_usd=sizes_usd)

    # Raw NBBO with deterministic tie-breaking (highest price / lowest price, then largest top size, then name).
    best_bid: Optional[float] = None
    best_bid_venue: Optional[str] = None
    best_bid_key: Optional[Tuple[float, float, str]] = None

    best_ask: Optional[float] = None
    best_ask_venue: Optional[str] = None
    best_ask_key: Optional[Tuple[float, float, str]] = None

    fee_adj_best_bid: Optional[float] = None
    fee_adj_best_bid_venue: Optional[str] = None
    fee_adj_bid_key: Optional[Tuple[float, float, str]] = None

    fee_adj_best_ask: Optional[float] = None
    fee_adj_best_ask_venue: Optional[str] = None
    fee_adj_ask_key: Optional[Tuple[float, float, str]] = None

    for vname, info in parsed_venues.items():
        if info["best_bid"] is not None:
            key = (info["best_bid"], info["best_bid_sz"], vname)
            if best_bid_key is None or key[0] > best_bid_key[0] or (
                key[0] == best_bid_key[0] and key[1] > best_bid_key[1]
            ):
                best_bid_key = key
                best_bid = info["best_bid"]
                best_bid_venue = vname
        if info["best_ask"] is not None:
            key = (info["best_ask"], info["best_ask_sz"], vname)
            if best_ask_key is None or key[0] < best_ask_key[0] or (
                key[0] == best_ask_key[0] and key[1] > best_ask_key[1]
            ):
                best_ask_key = key
                best_ask = info["best_ask"]
                best_ask_venue = vname
        if info["fee_adjusted_best_bid"] is not None:
            key = (info["fee_adjusted_best_bid"], info["best_bid_sz"], vname)
            if fee_adj_bid_key is None or key[0] > fee_adj_bid_key[0] or (
                key[0] == fee_adj_bid_key[0] and key[1] > fee_adj_bid_key[1]
            ):
                fee_adj_bid_key = key
                fee_adj_best_bid = info["fee_adjusted_best_bid"]
                fee_adj_best_bid_venue = vname
        if info["fee_adjusted_best_ask"] is not None:
            key = (info["fee_adjusted_best_ask"], info["best_ask_sz"], vname)
            if fee_adj_ask_key is None or key[0] < fee_adj_ask_key[0] or (
                key[0] == fee_adj_ask_key[0] and key[1] > fee_adj_ask_key[1]
            ):
                fee_adj_ask_key = key
                fee_adj_best_ask = info["fee_adjusted_best_ask"]
                fee_adj_best_ask_venue = vname

    mid: Optional[float] = None
    nbbo_spread_usd: Optional[float] = None
    nbbo_spread_bp: Optional[float] = None
    crossed_spread_bp = 0.0

    if best_bid is not None and best_ask is not None:
        mid = 0.5 * (best_bid + best_ask)
        nbbo_spread_usd = best_ask - best_bid
        if mid > 0.0:
            nbbo_spread_bp = (nbbo_spread_usd / mid) * BPS_SCALE
            if best_bid > best_ask:
                crossed_spread_bp = ((best_bid - best_ask) / mid) * BPS_SCALE

    # Cross-venue arbitrage detector: find the best distinct (buy_venue, sell_venue) pair.
    best_pair: Optional[Tuple[float, str, str]] = None
    venue_names = list(parsed_venues.keys())
    for buy_v in venue_names:
        net_ask = parsed_venues[buy_v]["fee_adjusted_best_ask"]
        if net_ask is None or net_ask <= 0.0:
            continue
        for sell_v in venue_names:
            if sell_v == buy_v:
                continue
            net_bid = parsed_venues[sell_v]["fee_adjusted_best_bid"]
            if net_bid is None or net_bid <= 0.0:
                continue
            ref_mid = mid if (mid is not None and mid > 0.0) else 0.5 * (net_bid + net_ask)
            edge_bp = ((net_bid - net_ask) / ref_mid) * BPS_SCALE
            if best_pair is None or edge_bp > best_pair[0]:
                best_pair = (edge_bp, buy_v, sell_v)

    net_arb_edge_bp: Optional[float] = None
    fee_adjusted_crossed_spread_bp = 0.0
    arb_detected = False
    arb_opportunity: Optional[Dict[str, Any]] = None

    if best_pair is not None:
        edge_bp, buy_v, sell_v = best_pair
        net_arb_edge_bp = edge_bp
        if edge_bp > 1e-12:
            fee_adjusted_crossed_spread_bp = edge_bp
            arb_detected = True
            buy_info = parsed_venues[buy_v]
            sell_info = parsed_venues[sell_v]
            exec_stats = _executable_cross_venue_arb(
                buy_info["asks"],
                buy_info["fee_bp"],
                sell_info["bids"],
                sell_info["fee_bp"],
            )
            gross_mid = 0.5 * (buy_info["best_ask"] + sell_info["best_bid"])
            gross_edge_bp = (
                ((sell_info["best_bid"] - buy_info["best_ask"]) / gross_mid) * BPS_SCALE
                if gross_mid > 0.0
                else 0.0
            )
            arb_opportunity = {
                "buy_venue": buy_v,
                "sell_venue": sell_v,
                "buy_ask": buy_info["best_ask"],
                "sell_bid": sell_info["best_bid"],
                "buy_fee_bp": buy_info["fee_bp"],
                "sell_fee_bp": sell_info["fee_bp"],
                "net_buy_px": buy_info["fee_adjusted_best_ask"],
                "net_sell_px": sell_info["fee_adjusted_best_bid"],
                "gross_edge_bp": gross_edge_bp,
                "net_edge_bp": edge_bp,
                "max_executable_qty": exec_stats["max_executable_qty"],
                "max_executable_usd": exec_stats["max_executable_usd"],
                "est_profit_usd": exec_stats["est_profit_usd"],
            }
    elif (
        fee_adj_best_bid is not None
        and fee_adj_best_ask is not None
        and mid is not None
        and mid > 0.0
    ):
        net_arb_edge_bp = ((fee_adj_best_bid - fee_adj_best_ask) / mid) * BPS_SCALE

    # Per-venue liquidity share breakdown.
    total_bid_usd = sum(v["bid_depth_usd"] for v in parsed_venues.values())
    total_ask_usd = sum(v["ask_depth_usd"] for v in parsed_venues.values())
    total_all_usd = total_bid_usd + total_ask_usd

    venue_shares: Dict[str, Dict[str, Any]] = {}
    for vname, info in parsed_venues.items():
        venue_shares[vname] = {
            "fee_bp": info["fee_bp"],
            "best_bid": info["best_bid"],
            "best_ask": info["best_ask"],
            "fee_adjusted_best_bid": info["fee_adjusted_best_bid"],
            "fee_adjusted_best_ask": info["fee_adjusted_best_ask"],
            "bid_depth_usd": info["bid_depth_usd"],
            "ask_depth_usd": info["ask_depth_usd"],
            "total_depth_usd": info["total_depth_usd"],
            "bid_share": (info["bid_depth_usd"] / total_bid_usd) if total_bid_usd > 0.0 else 0.0,
            "ask_share": (info["ask_depth_usd"] / total_ask_usd) if total_ask_usd > 0.0 else 0.0,
            "total_share": (info["total_depth_usd"] / total_all_usd) if total_all_usd > 0.0 else 0.0,
            "bid_levels": len(info["bids"]),
            "ask_levels": len(info["asks"]),
        }

    return {
        "venues": venue_names,
        "best_bid": best_bid,
        "best_bid_venue": best_bid_venue,
        "best_ask": best_ask,
        "best_ask_venue": best_ask_venue,
        "mid": mid,
        "nbbo_spread_usd": nbbo_spread_usd,
        "nbbo_spread_bp": nbbo_spread_bp,
        "fee_adjusted_best_bid": fee_adj_best_bid,
        "fee_adjusted_best_bid_venue": fee_adj_best_bid_venue,
        "fee_adjusted_best_ask": fee_adj_best_ask,
        "fee_adjusted_best_ask_venue": fee_adj_best_ask_venue,
        "crossed_spread_bp": crossed_spread_bp,
        "fee_adjusted_crossed_spread_bp": fee_adjusted_crossed_spread_bp,
        "net_arb_edge_bp": net_arb_edge_bp,
        "arb_detected": arb_detected,
        "arb_opportunity": arb_opportunity,
        "venue_shares": venue_shares,
        "consolidated_bids": [[px, sz] for px, sz in consolidated_bids],
        "consolidated_asks": [[px, sz] for px, sz in consolidated_asks],
        "analytics": analytics,
    }
