"""Strategy 2 (Execution Alpha): 24-Hour Post-Only ALO Execution Engine for Weekly Carry (`carry_maker24`).

Mathematical Specification
--------------------------
Problem:
  Weekly carry turns over 46-65x/year paying 4.5 bp taker + ~6 bp slippage = ~10.5 bp/side (~5-7%/yr drag).
  Resting passive ALO (post-only) limit orders over a 24-hour window after a weekly rebalance captures
  half-spread instead of paying it, with a taker-sweep fallback at t_0 + 24 h so tracking never drifts.

Microstructure & Queue-Position Fill Model (Strictly Causal):
  For a parent order `(coin, side in {+1, -1}, target_qty)` starting at `start_ms` with horizon `horizon_ms`:
    - Tick size (Hyperliquid 5-sig-fig rule): `tick(px) = 10 ** (floor(log10(px)) - 4)`.
    - Passive post-only price:
        * Buy (+1): `round_down(bid, tick)` strictly `< ask` (never crosses touch).
        * Sell (-1): `round_up(ask, tick)` strictly `> bid`.
    - Queue position realism:
        * Upon posting at `p_lim`, our order sits behind `queue_ahead = queue_frac * touch_size` (default 50%).
        * On each subsequent causal tape event `(ts_ms, bid, bid_sz, ask, ask_sz, trade_px, trade_sz, trade_side)`:
            1. If price trades strictly through `p_lim` (`trade_px < p_lim` for buy; `trade_px > p_lim` for sell):
               queue clears and we fill `min(remaining, trade_sz)` at `p_lim` paying `MAKER_FEE_BP` (1.5 bp).
            2. If price trades AT `p_lim` (`trade_px == p_lim`) on the aggressive opposing side:
               `trade_sz` first drains `queue_ahead`, then fills our resting `remaining` at `p_lim`!
            3. Adverse-move re-peg: if mid moves away from `p_lim` by `> reprice_bp` (default 15 bp)
               and `reprices < max_reprices` (default 24), cancel and re-post at the new passive touch
               (resetting `queue_ahead` to the new touch depth!).
    - Deadline fallback: at `ts_ms >= start_ms + horizon_ms`, any `remaining > 0` sweeps as IOC taker
      at the current opposing touch (`ask` for buy, `bid` for sell) + `TAKER_SLIP_FALLBACK_BP` + `TAKER_FEE_BP` (4.5 bp).

Benchmark Comparison:
  - Compares passive total implementation shortfall (vs arrival mid at `start_ms`) directly against
    immediate IOC taker execution at `start_ms` (`ask`/`bid` + `TAKER_FEE_BP`).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence

import pandas as pd

MAKER_FEE_BP = 1.5
TAKER_FEE_BP = 4.5
TAKER_SLIP_FALLBACK_BP = 2.0


@dataclass(frozen=True)
class Maker24Config:
    horizon_s: float = 24 * 3600.0
    queue_frac: float = 0.50         # conservative: assume 50% of top-of-book depth is ahead of us
    reprice_bp: float = 15.0         # re-peg passively when mid drifts > 15 bp away
    max_reprices: int = 24           # cap cancels/re-pegs to protect address rate limit (OMS L9)
    maker_fee_bp: float = MAKER_FEE_BP
    taker_fee_bp: float = TAKER_FEE_BP
    taker_slip_bp: float = TAKER_SLIP_FALLBACK_BP


@dataclass(frozen=True)
class TapeEvent:
    ts_ms: int
    bid: float
    bid_sz: float
    ask: float
    ask_sz: float
    trade_px: Optional[float] = None
    trade_sz: float = 0.0
    trade_side: int = 0              # +1 buyer-initiated, -1 seller-initiated, 0 quote-only


@dataclass(frozen=True)
class ExecReport:
    coin: str
    side: int
    target_qty: float
    filled_maker: float
    filled_taker: float
    arrival_mid: float
    avg_exec_px: float
    maker_ratio: float
    reprices: int
    passive_is_bp: float             # implementation shortfall vs arrival mid (positive = cost, negative = gain)
    immediate_taker_is_bp: float     # benchmark cost of immediate taker sweep at arrival
    savings_bp: float                # immediate_taker_is_bp - passive_is_bp (>0 means maker24 beat taker)


def hl_tick(px: float) -> float:
    """Hyperliquid 5-significant-figure tick size (docs/GROUND_TRUTH.md section 1.1)."""
    if not math.isfinite(px) or px <= 0:
        raise ValueError(f"invalid price {px!r}")
    return 10.0 ** (math.floor(math.log10(px)) - 4)


def passive_limit_price(side: int, bid: float, ask: float) -> float:
    """Strict post-only (ALO) limit price that never reaches the opposing touch."""
    t = hl_tick(0.5 * (bid + ask))
    if side > 0:
        px = math.floor(bid / t + 1e-12) * t
        if px >= ask:
            px = max(t, ask - t)
        return round(px, 10)
    px = math.ceil(ask / t - 1e-12) * t
    if px <= bid:
        px = bid + t
    return round(px, 10)


def simulate_maker24(
    coin: str,
    side: int,
    target_qty: float,
    events: Sequence[TapeEvent],
    cfg: Maker24Config = Maker24Config(),
) -> ExecReport:
    """Strictly causal event-driven simulation of one 24-hour ALO parent order over tape events."""
    if side not in (1, -1):
        raise ValueError("side must be +1 or -1")
    if not math.isfinite(target_qty) or target_qty <= 0 or not events:
        raise ValueError("target_qty must be positive and events non-empty")

    first = events[0]
    arrival_mid = 0.5 * (first.bid + first.ask)
    if not math.isfinite(arrival_mid) or arrival_mid <= 0:
        raise ValueError("invalid arrival mid")

    # Benchmark: immediate taker sweep at arrival touch + taker fee + slippage
    imm_px = first.ask * (1.0 + cfg.taker_slip_bp * 1e-4) if side > 0 else first.bid * (1.0 - cfg.taker_slip_bp * 1e-4)
    imm_is_bp = side * (imm_px / arrival_mid - 1.0) * 1e4 + cfg.taker_fee_bp

    deadline_ms = first.ts_ms + int(cfg.horizon_s * 1000.0)
    remaining = float(target_qty)
    filled_maker = 0.0
    filled_taker = 0.0
    notional_cost = 0.0       # signed execution price * qty (plus fee in price terms)

    p_lim = passive_limit_price(side, first.bid, first.ask)
    queue_ahead = cfg.queue_frac * (first.bid_sz if side > 0 else first.ask_sz)
    reprices = 0
    last_ev = first

    for ev in events:
        if remaining <= 1e-12:
            break
        if ev.ts_ms < last_ev.ts_ms:
            raise ValueError("events must be in non-decreasing timestamp order")
        last_ev = ev
        if ev.ts_ms >= deadline_ms:
            break

        # 1. Process trade prints strictly causal at ev.ts_ms
        if ev.trade_px is not None and ev.trade_sz > 0 and math.isfinite(ev.trade_px):
            through = (ev.trade_px < p_lim - 1e-12) if side > 0 else (ev.trade_px > p_lim + 1e-12)
            at_touch = abs(ev.trade_px - p_lim) <= 1e-12 and (
                (side > 0 and ev.trade_side <= 0) or (side < 0 and ev.trade_side >= 0)
            )
            if through:
                queue_ahead = 0.0
                take = min(remaining, ev.trade_sz)
                remaining -= take
                filled_maker += take
                eff_px = p_lim * (1.0 + side * cfg.maker_fee_bp * 1e-4)
                notional_cost += take * eff_px
            elif at_touch:
                if ev.trade_sz <= queue_ahead:
                    queue_ahead -= ev.trade_sz
                else:
                    avail = ev.trade_sz - queue_ahead
                    queue_ahead = 0.0
                    take = min(remaining, avail)
                    remaining -= take
                    filled_maker += take
                    eff_px = p_lim * (1.0 + side * cfg.maker_fee_bp * 1e-4)
                    notional_cost += take * eff_px

        if remaining <= 1e-12:
            break

        # 2. Check adverse drift re-peg (strictly causal: uses current ev bid/ask only)
        mid = 0.5 * (ev.bid + ev.ask)
        if mid > 0 and ev.bid > 0 and ev.ask > ev.bid:
            drift_bp = side * (mid / p_lim - 1.0) * 1e4
            if drift_bp > cfg.reprice_bp and reprices < cfg.max_reprices:
                new_lim = passive_limit_price(side, ev.bid, ev.ask)
                if new_lim != p_lim:
                    p_lim = new_lim
                    queue_ahead = cfg.queue_frac * (ev.bid_sz if side > 0 else ev.ask_sz)
                    reprices += 1

    # 3. Deadline fallback: sweep any remainder as IOC taker at last_ev touch
    if remaining > 1e-12:
        sweep_px = last_ev.ask * (1.0 + cfg.taker_slip_bp * 1e-4) if side > 0 else last_ev.bid * (1.0 - cfg.taker_slip_bp * 1e-4)
        eff_px = sweep_px * (1.0 + side * cfg.taker_fee_bp * 1e-4)
        filled_taker += remaining
        notional_cost += remaining * eff_px
        remaining = 0.0

    total = filled_maker + filled_taker
    avg_px = notional_cost / total
    passive_is_bp = side * (avg_px / arrival_mid - 1.0) * 1e4
    return ExecReport(
        coin=coin,
        side=side,
        target_qty=target_qty,
        filled_maker=round(filled_maker, 8),
        filled_taker=round(filled_taker, 8),
        arrival_mid=arrival_mid,
        avg_exec_px=avg_px,
        maker_ratio=filled_maker / total if total > 0 else 0.0,
        reprices=reprices,
        passive_is_bp=round(passive_is_bp, 3),
        immediate_taker_is_bp=round(imm_is_bp, 3),
        savings_bp=round(imm_is_bp - passive_is_bp, 3),
    )


def plan_maker24_signals(df_bbo: pd.DataFrame, side: int, target_qty: float, cfg: Maker24Config = Maker24Config()) -> pd.DataFrame:
    """Causal rolling passive-quote generator over a BBO DataFrame (for lookahead-shuffling verification)."""
    if df_bbo.empty:
        return pd.DataFrame(columns=["limit_px", "reprice"], index=df_bbo.index)
    out = []
    cur_lim: Optional[float] = None
    reprices = 0
    for _, row in df_bbo.iterrows():
        bid, ask = float(row["bid"]), float(row["ask"])
        if not (math.isfinite(bid) and math.isfinite(ask) and bid > 0 and ask > bid):
            out.append({"limit_px": cur_lim if cur_lim is not None else float("nan"), "reprice": 0})
            continue
        did = 0
        if cur_lim is None:
            cur_lim = passive_limit_price(side, bid, ask)
        else:
            mid = 0.5 * (bid + ask)
            if side * (mid / cur_lim - 1.0) * 1e4 > cfg.reprice_bp and reprices < cfg.max_reprices:
                new_lim = passive_limit_price(side, bid, ask)
                if new_lim != cur_lim:
                    cur_lim = new_lim
                    reprices += 1
                    did = 1
        out.append({"limit_px": cur_lim, "reprice": did})
    return pd.DataFrame(out, index=df_bbo.index)
