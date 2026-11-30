"""The quoting policy: a pure function from what the engine has seen to the quotes it wants resting.

Spec (docs/pending/hl_mm_engine.md, "Engine"):
  micro = (bid*ask_sz + ask*bid_sz) / (bid_sz + ask_sz)                      HL microprice, from the book as last seen
  fair  = micro * (1 + beta*g/1e4) * (1 - k_inv*inv/inv_max/1e4)             g = Binance's move HL has not followed, bp
  bid   = min(floor(fair*(1 - e/1e4) / tick), best_bid + improve, best_ask - 1)   in ticks; improve = 1 when the spread >= 3 ticks
  ask   = max(ceil(fair*(1 + e/1e4) / tick), best_ask - improve, best_bid + 1)
  pulls: g >= theta pulls the ask, g <= -theta pulls the bid; |inv| at the cap quotes only the reducing side.

So the quote joins (or pennies) the touch when fair value supports at least `e` bp of edge, and leans back behind the touch when it
does not. Prices are integer ticks so there is no float rounding at the venue boundary; the tick is the venue's own (read from the
book, never hard-coded). Sizes are floats in coin units: this is a research simulator; a live order would round with the venue's own
`amount_to_precision` (GROUND_TRUTH 0.2).

No I/O, no clock, no randomness: the same inputs give the same quotes, bit for bit.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace
from decimal import Decimal, localcontext
from typing import Optional, Tuple

from apex.throne.strategies.breakout_strategy import (
    Wave34Number,
    _WAVE34_CONTEXT,
    _wave34_alo,
    _wave34_clock,
    _wave34_decimal,
    _wave34_intent,
    _wave34_maker_fee,
    _wave34_result,
)

INF = math.inf
WAVE33_INFRA_UPGRADED = True
WAVE34_RESURRECTION_UPGRADED = True
PAPER_SHADOW_ONLY = True
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE = False
live_order_capable = False

WAVE34_PASSIVE_VPIN_LIMIT = Decimal("0.70")


def apply_wave33_infra_overlay(
    *, live: bool = False, reduce_only: bool = False, order_intent: str = "ENTRY",
    telemetry_ts_ms: int | None = None, now_ms: int | None = None, max_age_ms: int = 2_000,
    hl_cancel_priority_rtt_ms: Wave34Number | None = None, vpin: Wave34Number | None = None,
    markout_bps: Wave34Number | None = None, inventory_fraction: Wave34Number | None = None,
    signed_flow_imbalance: Wave34Number | None = None, venue: str = "hyperliquid",
    o4_manipulation_veto: bool | None = None, symbol: str | None = None, hip3_growth_mode: bool = False,
) -> dict[str, object]:
    """Return bp offsets to add to the existing bid/ask widths.

    Past own-fill markout is signed from the maker's perspective. Symmetric
    widening is 4×VPIN plus any adverse markout. Signed buy flow shifts the
    ask away from mid and sell flow shifts the bid, at up to 4 bp. Inventory
    adds up to 2 bp on the side that would increase exposure.
    """
    strategy = "hl_mm.policy"
    intent = _wave34_intent(live, reduce_only, order_intent)
    if intent not in {"ENTRY", "NORMAL"}:
        return _wave34_result(strategy, intent, passive_quotes_paused=True, cancel_priority_eligible=False)

    vetoes = _wave34_clock(telemetry_ts_ms, now_ms, max_age_ms)
    maker = _wave34_maker_fee(symbol, hip3_growth_mode)
    toxicity = _wave34_decimal(vpin, "vpin", maximum=1)
    markout = _wave34_decimal(markout_bps, "markout_bps", minimum=-(10**18))
    inventory = _wave34_decimal(inventory_fraction, "inventory_fraction", minimum=-1, maximum=1)
    flow = _wave34_decimal(signed_flow_imbalance, "signed_flow_imbalance", minimum=-1, maximum=1)
    priority = _wave34_alo(hl_cancel_priority_rtt_ms)
    if o4_manipulation_veto is not None and not isinstance(o4_manipulation_veto, bool):
        raise ValueError("o4_manipulation_veto must be bool")
    if not isinstance(venue, str):
        raise ValueError("venue must be a string")
    venue = venue.strip().lower().replace("-", "_").replace(" ", "_")
    if venue in {"drift", "drift_protocol", "driftprotocol", "drift_v2", "driftv2"}:
        vetoes.append("DRIFT_PROTOCOL_BLOCKED")
    elif venue not in {"hyperliquid", "hl"}:
        vetoes.append("HYPERLIQUID_REQUIRED")
    if o4_manipulation_veto:
        vetoes.append("O4_MANIPULATION_VETO")
    if not priority:
        vetoes.append("CANCEL_PRIORITY_ALO_REQUIRED")
    if toxicity is not None and toxicity >= WAVE34_PASSIVE_VPIN_LIMIT:
        vetoes.append("VPIN_TOXICITY_PAUSE")
    if None in (maker, toxicity, markout, inventory, flow, o4_manipulation_veto):
        vetoes.append("MISSING_QUOTE_TELEMETRY")

    bid = ask = None
    if not vetoes:
        with localcontext(_WAVE34_CONTEXT):
            widen = 4 * toxicity + max(0, -markout)
            bid = widen + 4 * max(0, -flow) + 2 * max(0, inventory)
            ask = widen + 4 * max(0, flow) + 2 * max(0, -inventory)
    return _wave34_result(
        strategy, intent, vetoes, passive_quotes_paused=bool(vetoes),
        cancel_priority_eligible=not vetoes,
        maker_fee_bps=str(maker) if maker is not None else None,
        bid_extra_width_bps=str(bid) if bid is not None else None,
        ask_extra_width_bps=str(ask) if ask is not None else None,
    )


@dataclass(frozen=True)
class QuoteParams:
    edge_bp: float = 0.0          # minimum edge to fair at which a quote may rest (grid: 0.0, 0.3, 1.0)
    theta_bp: float = 2.0         # pull threshold on the lead gap (grid: 1, 2, 4); INF disables pulls
    window_ms: int = 500          # lead window W (grid: 200, 500)
    beta: float = 1.0             # weight of the lead gap in fair value; 0 in the controls
    k_inv_bp: float = 1.0         # fair shifted by this many bp at the inventory cap
    size_usd: float = 2_000.0     # quote size a side
    inv_max_mult: float = 4.0     # inventory cap in quote sizes
    improve_min_ticks: int = 3    # improve the touch by one tick only when the spread is at least this wide
    min_frac: float = 0.1         # a side whose room under the cap is below this share of a quote is not quoted

    def no_lead(self) -> "QuoteParams":
        """The registered control: the same quoter with no Binance input at all."""
        return replace(self, beta=0.0, theta_bp=INF)


@dataclass(frozen=True)
class Quotes:
    bid_t: Optional[int]          # ticks, or None for no bid
    ask_t: Optional[int]
    bid_qty: float                # coin units
    ask_qty: float
    fair: float
    why: str                      # short reason code for the record ("", "pull_bid", "inv_cap_ask", ...)


def microprice(bid: float, ask: float, bid_sz: float, ask_sz: float) -> float:
    s = bid_sz + ask_sz
    if not (s > 0.0) or not math.isfinite(s):
        return 0.5 * (bid + ask)
    return (bid * ask_sz + ask * bid_sz) / s


def quote(bid_t: int, ask_t: int, bid_sz: float, ask_sz: float, tick: float, gap_bp: float, inv: float,
          p: QuoteParams, pull_bid: bool = False, pull_ask: bool = False) -> Quotes:
    """Desired resting quotes. `bid_t`/`ask_t` are the HL touch in ticks as last seen; `inv` is inventory in coin units (+ long).
    `pull_bid`/`pull_ask` are external pulls (the random-pull control, a halt); the lead pull is applied here from `gap_bp`."""
    if not (ask_t > bid_t > 0) or not (tick > 0.0):
        return Quotes(None, None, 0.0, 0.0, float("nan"), "no_book")
    bid, ask = bid_t * tick, ask_t * tick
    mid = 0.5 * (bid + ask)
    g = gap_bp if math.isfinite(gap_bp) else 0.0
    q = p.size_usd / mid
    inv_max = p.inv_max_mult * q
    micro = microprice(bid, ask, bid_sz, ask_sz)
    fair = micro * (1.0 + p.beta * g * 1e-4) * (1.0 - p.k_inv_bp * 1e-4 * max(-1.0, min(1.0, inv / inv_max)))
    improve = 1 if (ask_t - bid_t) >= p.improve_min_ticks else 0
    e = p.edge_bp * 1e-4
    qb = min(int(math.floor(fair * (1.0 - e) / tick + 1e-9)), bid_t + improve, ask_t - 1)
    qa = max(int(math.ceil(fair * (1.0 + e) / tick - 1e-9)), ask_t - improve, bid_t + 1)
    room_b, room_a = inv_max - inv, inv_max + inv
    bq, aq = min(q, max(0.0, room_b)), min(q, max(0.0, room_a))
    why = []
    if g <= -p.theta_bp or pull_bid:
        qb, why = None, why + ["pull_bid"]
    if g >= p.theta_bp or pull_ask:
        qa, why = None, why + ["pull_ask"]
    if qb is not None and bq < p.min_frac * q:
        qb, why = None, why + ["inv_cap_bid"]
    if qa is not None and aq < p.min_frac * q:
        qa, why = None, why + ["inv_cap_ask"]
    if qb is not None and qb <= 0:
        qb = None
    return Quotes(qb, qa, bq if qb is not None else 0.0, aq if qa is not None else 0.0, fair, ",".join(why))


def grid(edge=(0.0, 0.3, 1.0), theta=(1.0, 2.0, 4.0), window=(200, 500), **fixed) -> Tuple[QuoteParams, ...]:
    """The registered 18-configuration grid (edge x theta x window), every other field fixed."""
    return tuple(QuoteParams(edge_bp=e, theta_bp=t, window_ms=w, **fixed) for e in edge for t in theta for w in window)
