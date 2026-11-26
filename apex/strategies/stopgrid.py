"""Two-sided momentum stop-grid ("straddle pyramid") research simulator. PAPER / RESEARCH ONLY.

Reverse-engineered from a vendor MT5 EA clip (USTEC_x100, M1). Full spec, observed-vs-assumed table and
variants: docs/research/stopgrid/SPEC.md. This module is the pure, deterministic, event-driven core; data
loading lives in apex/strategies/stopgrid_data.py and the sweep/statistics in apex/strategies/stopgrid_study.py.

Math spec (units and signs)
---------------------------
* Prices in quote currency (USD or index points). A stream is (ts_ms, px, hs, brk): exchange event time
  (ms, UTC), trade price (or quote mid), half-spread in price units at that event, and a segment-break flag
  (data gap: everything is force-closed at the previous price before the event and the grid restarts).
* Grid anchored at a (rounded to tick) with step s (price units, rounded to tick, >= one tick):
  buy-stop level k   = a + (gap + k) * s,  k = 0..N-1
  sell-stop level k  = a - (gap + k) * s
  The clip shows gap = 1 step each side (3.0 points between the first buy and first sell at s = 1.5).
* Size of level k = m[k] units; one unit = unit_usd / a base units (optionally floored to lot_step).
  Video progression: m[k] = r ** ceil(k / 2) with r = 2 (0.01, 0.02, 0.02, 0.04, 0.04 ... lots, 0.01 lot = 1 unit).
  Flat-sizing control: r = 1.
* Fills. A buy stop at L triggers on the first event with px + trig >= L (trig = hs for a quote-mid stream
  whose stops trigger on the ask, 0 for a trade stream) and fills as a TAKER at px + hs + slip, never at L
  when price gapped through. Every level crossed by one event fills at that event's price - in fact at the
  ADVERSE extreme of the prints from that event through ts + fill_delay_ms (the rest of a same-millisecond
  sweep at delay 0), because a triggered stop-market executes after the sweep that triggered it. Market
  closes (resets, trailing stop, stop-and-reverse) use the same adverse fill. Sell side mirrored.
  Taker fee = notional * (taker_bp + comm_bp) * 1e-4; slip = slip_bp + impact_bp_per_10k * notional / 1e4.
* Per-position take-profit (maker limit, server side, live from the event after the fill): long at
  L + tp_steps * s fills at exactly that price when px - trig >= tp + tp_through (a trade must print through
  the limit: tp_through = one tick on exchange tapes, 0 on a quote-mid stream where trig = hs);
  fee = notional * (maker_bp + comm_bp) * 1e-4.
* Client-side actions (re-anchor, basket close, cancel opposite ladder, stop-and-reverse close, time stops)
  are decided on event i and executed on the first event with ts >= ts_i + lat_ms, at that event's price.
  Overlapping decisions merge and wait for the later due time (conservative).
* Trailing stop (server side, executes on the triggering event): net long -> stop = highest filled buy level
  - trail_k * s (once the buy ladder is used up: highest price of the cycle - trail_k * s, so an exhausted
  ladder does not freeze the stop); triggers when px - trig <= stop; everything is closed as taker;
  re-anchor after lat_ms.
* Basket rules use cycle P&L = realised cash since the cycle began (entry fees included) + open MTM at px,
  in "unit-steps" (q0 * s dollars: one unit moving one step).
* Funding (constant rate per interval, epoch-aligned settlement times): cash -= net_qty * px * rate at every
  settlement crossed while a position is open (a long pays a positive rate).
* Causality: every decision on event i reads only events <= i plus parameters fixed before the run; the
  vol-scaled step array is computed from closed minutes strictly before the event's minute
  (step_from_vol). tests/test_stopgrid_causality.py changes the future and checks nothing before it moves.

Everything here is float research arithmetic (GROUND_TRUTH 0.2: acceptable for research statistics only).
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional, Sequence

import numpy as np
from numba import njit

EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False

# ---------------------------------------------------------------- action bits, reasons, fill kinds
ACT_RESET = 1
ACT_CLOSE_LONG = 2
ACT_CLOSE_SHORT = 4
ACT_CANCEL_BUY = 8
ACT_CANCEL_SELL = 16

REASONS = {0: "end_of_data", 1: "flat_after_tp", 2: "basket_tp", 3: "trail_stop", 4: "max_loss",
           5: "time_stop", 6: "minute_reset", 7: "data_gap", 8: "start"}
KIND_ENTRY, KIND_TP, KIND_CLOSE, KIND_TRAIL = 0, 1, 2, 3

TP_POS, TP_BASKET, TP_TRAIL = 1, 2, 4          # tp_mode bits (composable)
OPP_HEDGE, OPP_CANCEL, OPP_SAR = 0, 1, 2       # opposite-ladder policy


# ---------------------------------------------------------------- configuration objects
@dataclass(frozen=True)
class GridConfig:
    """Grid geometry and exit rules. Steps are bp of the anchor price (step_bp) or k x short-horizon vol
    (vol_k > 0 overrides step_bp; see step_from_vol)."""
    name: str = "video"
    step_bp: float = 0.5            # video: 1.5 index points at ~29,100 = 0.515 bp
    vol_k: float = 0.0              # >0: step = vol_k x sigma(1-min returns, prior 60 closed minutes)
    n_levels: int = 19              # levels per side (video: 19 buy / 20 sell)
    gap_steps: float = 1.0          # first level at anchor +/- gap*step (video: 1)
    ratio: float = 2.0              # lot multiplier every `every` levels (video 2; flat control 1)
    every: int = 2                  # levels per doubling (video 2)
    progression: str = "ceil"       # m[k] = ratio ** ceil(k/every) ("ceil", video buy side) or floor
    tp_mode: int = TP_POS           # bits: TP_POS | TP_BASKET | TP_TRAIL
    tp_steps: float = 2.0           # per-position TP distance in steps (fits the clip: +3 points)
    basket_tp_us: float = 8.0       # basket target in unit-steps
    trail_k: float = 2.0            # trailing basket stop distance in steps
    opposite: int = OPP_HEDGE       # hedge (keep both ladders) / cancel on first fill / stop-and-reverse
    max_loss_us: float = 0.0        # per-cycle max loss in unit-steps (0 = off)
    cycle_s: float = 0.0            # time stop after first fill (0 = off)
    minute_reset: bool = False      # close all + re-anchor at each new UTC minute
    anchor_jitter_steps: float = 0.0  # random-anchor control: anchor += U(-J, J) * step
    seed: int = 7

    def lots(self) -> np.ndarray:
        return lot_progression(self.n_levels, self.ratio, self.every, self.progression)

    def to_dict(self) -> Dict:
        return asdict(self)


@dataclass(frozen=True)
class CostModel:
    """Venue cost model. bp are per side on fill notional. hs (half spread) comes from the stream."""
    name: str
    taker_bp: float
    maker_bp: float
    comm_bp: float = 0.0            # extra commission on every fill (CFD broker), bp of notional
    slip_bp: float = 0.0            # extra taker slippage beyond the half spread
    impact_bp_per_10k: float = 0.0  # size-dependent taker impact
    hs_mult: float = 1.0            # scales the stream's half spread (0 = frictionless control run)
    lat_ms: int = 250               # client action latency
    fill_delay_ms: int = 0          # taker fills at the adverse extreme of [t, t + delay] (same-ms burst at 0)
    tick: float = 0.01
    lot_step: float = 0.0           # 0 = continuous research sizes
    unit_usd: float = 10.0          # notional of one unit (0.01 lot) at the anchor; HL minimum order is $10
    trig_on_quote: bool = False     # True for quote-mid streams (stops trigger on ask/bid = mid +/- hs)
    fund_interval_ms: int = 3_600_000
    fund_rate: float = 0.0          # per interval, long pays when positive

    def to_dict(self) -> Dict:
        return asdict(self)


def lot_progression(n: int, ratio: float = 2.0, every: int = 2, mode: str = "ceil") -> np.ndarray:
    """Units per level. ceil: 1,2,2,4,4,8,8,... (clip's buy side); floor: 1,1,2,2,4,4,... (clip's 2nd-grid sell side)."""
    if n < 1 or every < 1 or ratio <= 0:
        raise ValueError("bad progression")
    k = np.arange(n)
    e = np.ceil(k / every) if mode == "ceil" else np.floor(k / every)
    return np.power(float(ratio), e).astype(np.float64)


# ---------------------------------------------------------------- causal vol-scaled step
def step_from_vol(ts_ms: np.ndarray, px: np.ndarray, k: float, window_min: int = 60,
                  floor_bp: float = 0.2, cap_bp: float = 200.0, default_bp: float = 2.0) -> np.ndarray:
    """Per-event step in bp = k x stdev of 1-minute log returns over the `window_min` minutes CLOSED
    before the event's minute (strictly causal: an event in minute M sees closes of minutes <= M-1)."""
    ts_ms = np.asarray(ts_ms, dtype=np.int64)
    px = np.asarray(px, dtype=np.float64)
    if len(ts_ms) == 0:
        return np.zeros(0)
    minute = ts_ms // 60_000
    m0, m1 = int(minute[0]), int(minute[-1])
    nmin = m1 - m0 + 1
    close = np.full(nmin, np.nan)
    idx = minute - m0
    # last price in each minute (events are time-sorted)
    last = np.r_[idx[1:] != idx[:-1], True]
    close[idx[last]] = px[last]
    # forward-fill empty minutes
    for j in range(1, nmin):
        if np.isnan(close[j]):
            close[j] = close[j - 1]
    r = np.full(nmin, np.nan)
    r[1:] = np.log(close[1:] / close[:-1]) * 1e4
    # sigma available at the START of minute j uses returns of minutes j-window..j-1 (all closed)
    sig = np.full(nmin, np.nan)
    rr = np.nan_to_num(r)
    cnt = np.r_[0, np.cumsum(~np.isnan(r))]
    s1 = np.r_[0.0, np.cumsum(rr)]
    s2 = np.r_[0.0, np.cumsum(rr * rr)]
    for j in range(nmin):
        lo, hi = max(0, j - window_min), j  # returns indices lo..j-1
        n = cnt[hi] - cnt[lo]
        if n >= max(10, window_min // 3):
            mu = (s1[hi] - s1[lo]) / n
            var = max((s2[hi] - s2[lo]) / n - mu * mu, 0.0) * n / max(n - 1, 1)
            sig[j] = math.sqrt(var)
    step = np.where(np.isnan(sig), default_bp, k * sig)
    step = np.clip(step, floor_bp, cap_bp)
    return step[idx].astype(np.float64)


# ---------------------------------------------------------------- the kernel
@njit(cache=True)
def _round_tick(x, tick):
    return np.round(x / tick) * tick


@njit(cache=True)
def _kernel(ts, px, hs, fill_hi, fill_lo, brk, step_bp_at,
            m_buy, m_sell, gap_steps,
            tp_mode, tp_steps, basket_tp_us, trail_k, opposite, max_loss_us, cycle_ms, minute_reset,
            jitter, seed,
            taker_bp, maker_bp, comm_bp, slip_bp, impact10k, lat_ms, tick, lot_step, unit_usd,
            trig_on_quote, fund_ms, fund_rate,
            t0_hour, n_hours, max_cycles, max_log):
    n = ts.shape[0]
    N = m_buy.shape[0]
    np.random.seed(seed)
    # outputs
    eq_h = np.full(n_hours, np.nan)
    cyc_start = np.zeros(max_cycles, np.int64)
    cyc_end = np.zeros(max_cycles, np.int64)
    cyc_pnl = np.zeros(max_cycles)
    cyc_fee = np.zeros(max_cycles)
    cyc_nfill = np.zeros(max_cycles, np.int64)
    cyc_gross = np.zeros(max_cycles)
    cyc_minmtm = np.zeros(max_cycles)
    cyc_reason = np.zeros(max_cycles, np.int64)
    lg_ts = np.zeros(max_log, np.int64)
    lg_side = np.zeros(max_log, np.int64)
    lg_kind = np.zeros(max_log, np.int64)
    lg_lvl = np.zeros(max_log, np.int64)
    lg_px = np.zeros(max_log)
    lg_qty = np.zeros(max_log)
    lg_fee = np.zeros(max_log)
    n_log = 0
    # ladders
    buy_lv = np.zeros(N)
    sell_lv = np.zeros(N)
    buy_next = N
    sell_next = N
    buy_on = False
    sell_on = False
    # positions (each level fills at most once per cycle)
    P = 2 * N
    p_side = np.zeros(P, np.int64)
    p_qty = np.zeros(P)
    p_ent = np.zeros(P)
    p_tp = np.zeros(P)
    p_open = np.zeros(P, np.bool_)
    p_birth = np.zeros(P, np.int64)
    p_lvl = np.zeros(P, np.int64)
    n_slots = 0
    n_open = 0
    net_qty = 0.0
    long_qty = 0.0
    short_qty = 0.0
    signed_cost = 0.0
    best_long = -1e300
    best_short = 1e300
    cyc_hi = -1e300
    cyc_lo = 1e300
    direction = 0
    # money
    cash = 0.0
    fees = 0.0
    fund_paid = 0.0
    vol_usd = 0.0
    n_fill = 0
    n_taker = 0
    n_maker = 0
    eq_peak = 0.0
    max_dd = 0.0
    min_eq = 0.0
    peak_gross = 0.0
    peak_net = 0.0
    # cycle
    in_cycle = False
    cyc_i = 0
    cyc_over = 0
    cyc_t0 = 0
    cyc_cash0 = 0.0
    cyc_fee0 = 0.0
    cyc_fills = 0
    cyc_pg = 0.0
    cyc_mm = 0.0
    first_fill_ts = -1
    had_fill = False
    anchor = 0.0
    step = 0.0
    q0 = 0.0
    # pending client action
    act_mask = ACT_RESET
    act_due = ts[0] if n > 0 else 0
    act_reason = 8
    cur_min = ts[0] // 60000 if n > 0 else 0
    next_fund = ((ts[0] // fund_ms) + 1) * fund_ms if (n > 0 and fund_ms > 0) else 0
    last_p = px[0] if n > 0 else 0.0
    last_hs = hs[0] if n > 0 else 0.0
    last_ts = ts[0] if n > 0 else 0

    for i in range(n):
        t = ts[i]
        p = px[i]
        h = hs[i]
        fh = fill_hi[i]
        fl = fill_lo[i]
        trig = h if trig_on_quote else 0.0
        tp_thr = 0.0 if trig_on_quote else tick
        # ---------------- data gap: force close at the previous price, restart the grid now
        if brk[i] and i > 0:
            if n_open > 0 or in_cycle:
                for j in range(n_slots):
                    if p_open[j]:
                        s = p_side[j]
                        q = p_qty[j]
                        notional = last_p * q
                        sl = (slip_bp + impact10k * notional / 1e4) * 1e-4 * last_p
                        fp = last_p - s * (last_hs + sl)
                        fee = fp * q * (taker_bp + comm_bp) * 1e-4
                        cash += s * q * (fp - p_ent[j]) - fee
                        fees += fee
                        vol_usd += fp * q
                        n_taker += 1
                        n_fill += 1
                        if n_log < max_log:
                            lg_ts[n_log] = last_ts; lg_side[n_log] = -s; lg_kind[n_log] = KIND_CLOSE
                            lg_lvl[n_log] = p_lvl[j]; lg_px[n_log] = fp; lg_qty[n_log] = q; lg_fee[n_log] = fee
                        n_log += 1
                        p_open[j] = False
                n_open = 0
                net_qty = 0.0; long_qty = 0.0; short_qty = 0.0; signed_cost = 0.0
                if in_cycle and had_fill:
                    if cyc_i < max_cycles:
                        cyc_start[cyc_i] = cyc_t0; cyc_end[cyc_i] = last_ts
                        cyc_pnl[cyc_i] = cash - cyc_cash0; cyc_fee[cyc_i] = fees - cyc_fee0
                        cyc_nfill[cyc_i] = cyc_fills; cyc_gross[cyc_i] = cyc_pg; cyc_minmtm[cyc_i] = cyc_mm
                        cyc_reason[cyc_i] = 7
                        cyc_i += 1
                    else:
                        cyc_over += 1
                in_cycle = False
            buy_on = False
            sell_on = False
            act_mask = ACT_RESET
            act_due = t
            act_reason = 8
            if fund_ms > 0:
                next_fund = ((t // fund_ms) + 1) * fund_ms
        # ---------------- funding settlements crossed (position held through them)
        if fund_ms > 0:
            while t >= next_fund:
                if net_qty != 0.0:
                    f = net_qty * last_p * fund_rate
                    cash -= f
                    fund_paid += f
                next_fund += fund_ms
        # ---------------- execute a due client action
        if act_mask != 0 and t >= act_due:
            if act_mask & ACT_RESET:
                for j in range(n_slots):
                    if p_open[j]:
                        s = p_side[j]
                        q = p_qty[j]
                        notional = p * q
                        sl = (slip_bp + impact10k * notional / 1e4) * 1e-4 * p
                        fp = (fl - h - sl) if s > 0 else (fh + h + sl)
                        fee = fp * q * (taker_bp + comm_bp) * 1e-4
                        cash += s * q * (fp - p_ent[j]) - fee
                        fees += fee
                        vol_usd += fp * q
                        n_taker += 1
                        n_fill += 1
                        cyc_fills += 1
                        if n_log < max_log:
                            lg_ts[n_log] = t; lg_side[n_log] = -s; lg_kind[n_log] = KIND_CLOSE
                            lg_lvl[n_log] = p_lvl[j]; lg_px[n_log] = fp; lg_qty[n_log] = q; lg_fee[n_log] = fee
                        n_log += 1
                        p_open[j] = False
                n_open = 0
                net_qty = 0.0; long_qty = 0.0; short_qty = 0.0; signed_cost = 0.0
                if in_cycle and had_fill:
                    if cyc_i < max_cycles:
                        cyc_start[cyc_i] = cyc_t0; cyc_end[cyc_i] = t
                        cyc_pnl[cyc_i] = cash - cyc_cash0; cyc_fee[cyc_i] = fees - cyc_fee0
                        cyc_nfill[cyc_i] = cyc_fills; cyc_gross[cyc_i] = cyc_pg; cyc_minmtm[cyc_i] = cyc_mm
                        cyc_reason[cyc_i] = act_reason
                        cyc_i += 1
                    else:
                        cyc_over += 1
                # new cycle and grid anchored at the current price
                step = _round_tick(step_bp_at[i] * 1e-4 * p, tick)
                if step < tick:
                    step = tick
                a = p
                if jitter > 0.0:
                    a = p + (np.random.random() * 2.0 - 1.0) * jitter * step
                anchor = _round_tick(a, tick)
                q0 = unit_usd / p
                if lot_step > 0.0:
                    q0 = max(np.floor(q0 / lot_step) * lot_step, lot_step)
                for k in range(N):
                    buy_lv[k] = _round_tick(anchor + (gap_steps + k) * step, tick)
                    sell_lv[k] = _round_tick(anchor - (gap_steps + k) * step, tick)
                buy_next = 0
                sell_next = 0
                buy_on = True
                sell_on = True
                n_slots = 0
                best_long = -1e300
                best_short = 1e300
                cyc_hi = p
                cyc_lo = p
                direction = 0
                in_cycle = True
                cyc_t0 = t
                cyc_cash0 = cash
                cyc_fee0 = fees
                cyc_fills = 0
                cyc_pg = 0.0
                cyc_mm = 0.0
                first_fill_ts = -1
                had_fill = False
            else:
                if act_mask & (ACT_CLOSE_LONG | ACT_CLOSE_SHORT):
                    for j in range(n_slots):
                        if p_open[j]:
                            s = p_side[j]
                            if (s > 0 and (act_mask & ACT_CLOSE_LONG)) or (s < 0 and (act_mask & ACT_CLOSE_SHORT)):
                                q = p_qty[j]
                                notional = p * q
                                sl = (slip_bp + impact10k * notional / 1e4) * 1e-4 * p
                                fp = (fl - h - sl) if s > 0 else (fh + h + sl)
                                fee = fp * q * (taker_bp + comm_bp) * 1e-4
                                cash += s * q * (fp - p_ent[j]) - fee
                                fees += fee
                                vol_usd += fp * q
                                n_taker += 1
                                n_fill += 1
                                cyc_fills += 1
                                if n_log < max_log:
                                    lg_ts[n_log] = t; lg_side[n_log] = -s; lg_kind[n_log] = KIND_CLOSE
                                    lg_lvl[n_log] = p_lvl[j]; lg_px[n_log] = fp; lg_qty[n_log] = q; lg_fee[n_log] = fee
                                n_log += 1
                                p_open[j] = False
                                n_open -= 1
                                net_qty -= s * q
                                signed_cost -= s * q * p_ent[j]
                                if s > 0:
                                    long_qty -= q
                                else:
                                    short_qty -= q
                if act_mask & ACT_CANCEL_BUY:
                    buy_on = False
                if act_mask & ACT_CANCEL_SELL:
                    sell_on = False
            act_mask = 0
            act_reason = 0
        # ---------------- minute boundary
        mnow = t // 60000
        if mnow != cur_min:
            cur_min = mnow
            if minute_reset and in_cycle:
                if act_mask == 0:
                    act_due = t + lat_ms
                else:
                    act_due = max(act_due, t + lat_ms)
                act_mask |= ACT_RESET
                act_reason = 6
        # ---------------- stop-order entries (server side)
        if in_cycle:
            if buy_on:
                while buy_next < N and p + trig >= buy_lv[buy_next]:
                    k = buy_next
                    q = m_buy[k] * q0
                    notional = p * q
                    sl = (slip_bp + impact10k * notional / 1e4) * 1e-4 * p
                    fp = fh + h + sl
                    fee = fp * q * (taker_bp + comm_bp) * 1e-4
                    cash -= fee
                    fees += fee
                    vol_usd += fp * q
                    n_taker += 1
                    n_fill += 1
                    cyc_fills += 1
                    j = n_slots
                    n_slots += 1
                    p_side[j] = 1; p_qty[j] = q; p_ent[j] = fp; p_open[j] = True; p_birth[j] = i; p_lvl[j] = k
                    p_tp[j] = buy_lv[k] + tp_steps * step
                    n_open += 1
                    net_qty += q
                    long_qty += q
                    signed_cost += q * fp
                    if buy_lv[k] > best_long:
                        best_long = buy_lv[k]
                    if n_log < max_log:
                        lg_ts[n_log] = t; lg_side[n_log] = 1; lg_kind[n_log] = KIND_ENTRY
                        lg_lvl[n_log] = k; lg_px[n_log] = fp; lg_qty[n_log] = q; lg_fee[n_log] = fee
                    n_log += 1
                    buy_next += 1
                    if not had_fill:
                        had_fill = True
                        first_fill_ts = t
                        if opposite == OPP_CANCEL:
                            act_due = t + lat_ms if act_mask == 0 else max(act_due, t + lat_ms)
                            act_mask |= ACT_CANCEL_SELL
                    if direction == 0:
                        direction = 1
                    elif direction == -1 and opposite == OPP_SAR:
                        direction = 1
                        act_due = t + lat_ms if act_mask == 0 else max(act_due, t + lat_ms)
                        act_mask |= ACT_CLOSE_SHORT | ACT_CANCEL_SELL
            if sell_on:
                while sell_next < N and p - trig <= sell_lv[sell_next]:
                    k = sell_next
                    q = m_sell[k] * q0
                    notional = p * q
                    sl = (slip_bp + impact10k * notional / 1e4) * 1e-4 * p
                    fp = fl - h - sl
                    fee = fp * q * (taker_bp + comm_bp) * 1e-4
                    cash -= fee
                    fees += fee
                    vol_usd += fp * q
                    n_taker += 1
                    n_fill += 1
                    cyc_fills += 1
                    j = n_slots
                    n_slots += 1
                    p_side[j] = -1; p_qty[j] = q; p_ent[j] = fp; p_open[j] = True; p_birth[j] = i; p_lvl[j] = k
                    p_tp[j] = sell_lv[k] - tp_steps * step
                    n_open += 1
                    net_qty -= q
                    short_qty += q
                    signed_cost -= q * fp
                    if sell_lv[k] < best_short:
                        best_short = sell_lv[k]
                    if n_log < max_log:
                        lg_ts[n_log] = t; lg_side[n_log] = -1; lg_kind[n_log] = KIND_ENTRY
                        lg_lvl[n_log] = k; lg_px[n_log] = fp; lg_qty[n_log] = q; lg_fee[n_log] = fee
                    n_log += 1
                    sell_next += 1
                    if not had_fill:
                        had_fill = True
                        first_fill_ts = t
                        if opposite == OPP_CANCEL:
                            act_due = t + lat_ms if act_mask == 0 else max(act_due, t + lat_ms)
                            act_mask |= ACT_CANCEL_BUY
                    if direction == 0:
                        direction = -1
                    elif direction == 1 and opposite == OPP_SAR:
                        direction = -1
                        act_due = t + lat_ms if act_mask == 0 else max(act_due, t + lat_ms)
                        act_mask |= ACT_CLOSE_LONG | ACT_CANCEL_BUY
        if in_cycle:
            if p > cyc_hi:
                cyc_hi = p
            if p < cyc_lo:
                cyc_lo = p
        # ---------------- per-position take-profits (maker, server side)
        if (tp_mode & TP_POS) and n_open > 0:
            for j in range(n_slots):
                if p_open[j] and p_birth[j] < i:
                    s = p_side[j]
                    hit = (p - trig >= p_tp[j] + tp_thr) if s > 0 else (p + trig <= p_tp[j] - tp_thr)
                    if hit:
                        q = p_qty[j]
                        fp = p_tp[j]
                        fee = fp * q * (maker_bp + comm_bp) * 1e-4
                        cash += s * q * (fp - p_ent[j]) - fee
                        fees += fee
                        vol_usd += fp * q
                        n_maker += 1
                        n_fill += 1
                        cyc_fills += 1
                        if n_log < max_log:
                            lg_ts[n_log] = t; lg_side[n_log] = -s; lg_kind[n_log] = KIND_TP
                            lg_lvl[n_log] = p_lvl[j]; lg_px[n_log] = fp; lg_qty[n_log] = q; lg_fee[n_log] = fee
                        n_log += 1
                        p_open[j] = False
                        n_open -= 1
                        net_qty -= s * q
                        signed_cost -= s * q * p_ent[j]
                        if s > 0:
                            long_qty -= q
                        else:
                            short_qty -= q
        # ---------------- trailing basket stop (server side)
        if (tp_mode & TP_TRAIL) and n_open > 0 and in_cycle:
            fire = False
            # the stop follows the last fill; once that side's ladder is used up it follows the best price
            # (otherwise an exhausted ladder freezes the stop and the basket becomes an unbounded trend hold)
            # a perfectly hedged basket (net 0, e.g. both first levels filled inside the cancel latency) keeps
            # the first-fill direction, otherwise no stop would ever fire and the lock would be held forever
            side_now = 0
            if net_qty > 1e-12 * q0:
                side_now = 1
            elif net_qty < -1e-12 * q0:
                side_now = -1
            else:
                side_now = direction
            if side_now > 0 and best_long > -1e299:
                ref = cyc_hi if buy_next >= N else best_long
                fire = p - trig <= ref - trail_k * step
            elif side_now < 0 and best_short < 1e299:
                ref = cyc_lo if sell_next >= N else best_short
                fire = p + trig >= ref + trail_k * step
            if fire:
                for j in range(n_slots):
                    if p_open[j]:
                        s = p_side[j]
                        q = p_qty[j]
                        notional = p * q
                        sl = (slip_bp + impact10k * notional / 1e4) * 1e-4 * p
                        fp = (fl - h - sl) if s > 0 else (fh + h + sl)
                        fee = fp * q * (taker_bp + comm_bp) * 1e-4
                        cash += s * q * (fp - p_ent[j]) - fee
                        fees += fee
                        vol_usd += fp * q
                        n_taker += 1
                        n_fill += 1
                        cyc_fills += 1
                        if n_log < max_log:
                            lg_ts[n_log] = t; lg_side[n_log] = -s; lg_kind[n_log] = KIND_TRAIL
                            lg_lvl[n_log] = p_lvl[j]; lg_px[n_log] = fp; lg_qty[n_log] = q; lg_fee[n_log] = fee
                        n_log += 1
                        p_open[j] = False
                n_open = 0
                net_qty = 0.0; long_qty = 0.0; short_qty = 0.0; signed_cost = 0.0
                # pending stops stay live until the client's reset lands (lat_ms later)
                act_due = t + lat_ms if act_mask == 0 else max(act_due, t + lat_ms)
                act_mask |= ACT_RESET
                act_reason = 3
        # ---------------- cycle P&L rules, time stop, flat re-anchor (client side)
        if in_cycle and had_fill and not (act_mask & ACT_RESET):
            mtm = net_qty * p - signed_cost
            cyc_val = cash - cyc_cash0 + mtm
            unit_step = q0 * step
            if (tp_mode & TP_BASKET) and n_open > 0 and cyc_val >= basket_tp_us * unit_step:
                act_due = t + lat_ms if act_mask == 0 else max(act_due, t + lat_ms)
                act_mask |= ACT_RESET
                act_reason = 2
            elif max_loss_us > 0.0 and cyc_val <= -max_loss_us * unit_step:
                act_due = t + lat_ms if act_mask == 0 else max(act_due, t + lat_ms)
                act_mask |= ACT_RESET
                act_reason = 4
            elif cycle_ms > 0 and t - first_fill_ts >= cycle_ms:
                act_due = t + lat_ms if act_mask == 0 else max(act_due, t + lat_ms)
                act_mask |= ACT_RESET
                act_reason = 5
            elif n_open == 0:
                act_due = t + lat_ms if act_mask == 0 else max(act_due, t + lat_ms)
                act_mask |= ACT_RESET
                act_reason = 1
        # ---------------- equity, drawdown, exposure (tick level, MTM at px without exit costs)
        mtm = net_qty * p - signed_cost
        eq = cash + mtm
        if eq > eq_peak:
            eq_peak = eq
        if eq_peak - eq > max_dd:
            max_dd = eq_peak - eq
        if eq < min_eq:
            min_eq = eq
        g = (long_qty + short_qty) * p
        if g > peak_gross:
            peak_gross = g
        if abs(net_qty) * p > peak_net:
            peak_net = abs(net_qty) * p
        if in_cycle:
            if g > cyc_pg:
                cyc_pg = g
            cv = cash - cyc_cash0 + mtm
            if cv < cyc_mm:
                cyc_mm = cv
        hb = (t - t0_hour) // 3_600_000
        if 0 <= hb < n_hours:
            eq_h[hb] = eq
        last_p = p
        last_hs = h
        last_ts = t

    # ---------------- end of data: close everything as taker at the last price (conservative)
    if n > 0:
        for j in range(n_slots):
            if p_open[j]:
                s = p_side[j]
                q = p_qty[j]
                notional = last_p * q
                sl = (slip_bp + impact10k * notional / 1e4) * 1e-4 * last_p
                fp = last_p - s * (last_hs + sl)
                fee = fp * q * (taker_bp + comm_bp) * 1e-4
                cash += s * q * (fp - p_ent[j]) - fee
                fees += fee
                vol_usd += fp * q
                n_taker += 1
                n_fill += 1
                cyc_fills += 1
                if n_log < max_log:
                    lg_ts[n_log] = last_ts; lg_side[n_log] = -s; lg_kind[n_log] = KIND_CLOSE
                    lg_lvl[n_log] = p_lvl[j]; lg_px[n_log] = fp; lg_qty[n_log] = q; lg_fee[n_log] = fee
                n_log += 1
                p_open[j] = False
        if in_cycle and had_fill:
            if cyc_i < max_cycles:
                cyc_start[cyc_i] = cyc_t0; cyc_end[cyc_i] = last_ts
                cyc_pnl[cyc_i] = cash - cyc_cash0; cyc_fee[cyc_i] = fees - cyc_fee0
                cyc_nfill[cyc_i] = cyc_fills; cyc_gross[cyc_i] = cyc_pg; cyc_minmtm[cyc_i] = cyc_mm
                cyc_reason[cyc_i] = act_reason if (act_mask & ACT_RESET) else 0  # exit decided, reset pending
                cyc_i += 1
            else:
                cyc_over += 1
        hb = (last_ts - t0_hour) // 3_600_000
        if 0 <= hb < n_hours:
            eq_h[hb] = cash
    scal = np.array([cash, fees, fund_paid, vol_usd, n_fill, n_taker, n_maker, max_dd, min_eq,
                     peak_gross, peak_net, cyc_over, n_log])
    return (scal, eq_h, cyc_start[:cyc_i], cyc_end[:cyc_i], cyc_pnl[:cyc_i], cyc_fee[:cyc_i],
            cyc_nfill[:cyc_i], cyc_gross[:cyc_i], cyc_minmtm[:cyc_i], cyc_reason[:cyc_i],
            lg_ts[:min(n_log, max_log)], lg_side[:min(n_log, max_log)], lg_kind[:min(n_log, max_log)],
            lg_lvl[:min(n_log, max_log)], lg_px[:min(n_log, max_log)], lg_qty[:min(n_log, max_log)],
            lg_fee[:min(n_log, max_log)])


@njit(cache=True)
def _adverse_window(ts, px, delay_ms, max_scan):
    n = ts.shape[0]
    hi = np.empty(n)
    lo = np.empty(n)
    for i in range(n):
        a = px[i]
        b = px[i]
        lim = ts[i] + delay_ms
        j = i + 1
        while j < n and ts[j] <= lim and j - i <= max_scan:
            if px[j] > a:
                a = px[j]
            if px[j] < b:
                b = px[j]
            j += 1
        hi[i] = a
        lo[i] = b
    return hi, lo


def adverse_fill_window(ts: np.ndarray, px: np.ndarray, delay_ms: int = 0, max_scan: int = 20_000) -> tuple:
    """Worst price a taker order triggered at event i can get: max (buy) / min (sell) of the prints from i
    through every print stamped <= ts_i + delay_ms. With delay 0 this is the rest of the same-millisecond
    burst: a stop-market is executed after the aggressive order that triggered it has finished sweeping,
    never at the first print of the sweep. Uses only prints at or after i (the fill happens after the
    trigger), so it adds cost; it never informs a decision."""
    return _adverse_window(np.ascontiguousarray(ts, dtype=np.int64), np.ascontiguousarray(px, dtype=np.float64),
                           int(delay_ms), int(max_scan))


# ---------------------------------------------------------------- python wrapper
@dataclass
class Stream:
    """Time-sorted event stream. hs = half spread (price units) per event; brk = data-gap restart flag."""
    name: str
    ts: np.ndarray
    px: np.ndarray
    hs: np.ndarray
    brk: np.ndarray
    fidelity: str = "tick"          # tick | quote_1s | bar_1m (lower fidelity)
    meta: Dict = field(default_factory=dict)

    @staticmethod
    def make(name: str, ts, px, hs=None, brk=None, fidelity: str = "tick", meta: Optional[Dict] = None,
             max_gap_ms: int = 0) -> "Stream":
        ts = np.ascontiguousarray(ts, dtype=np.int64)
        px = np.ascontiguousarray(px, dtype=np.float64)
        if len(ts) != len(px):
            raise ValueError("ts/px length mismatch")
        if len(ts) > 1 and np.any(np.diff(ts) < 0):
            raise ValueError("stream must be time-sorted")
        if not np.all(np.isfinite(px)) or (len(px) and px.min() <= 0):
            raise ValueError("non-finite or non-positive price in stream")
        if hs is None:
            hs = np.zeros(len(ts))
        elif np.isscalar(hs):
            hs = np.full(len(ts), float(hs))
        hs = np.ascontiguousarray(hs, dtype=np.float64)
        if brk is None:
            brk = np.zeros(len(ts), dtype=np.bool_)
            if max_gap_ms > 0 and len(ts) > 1:
                brk[1:] = np.diff(ts) > max_gap_ms
        brk = np.ascontiguousarray(brk, dtype=np.bool_)
        return Stream(name, ts, px, hs, brk, fidelity, dict(meta or {}))

    def __len__(self) -> int:
        return len(self.ts)


@dataclass
class SimResult:
    cfg: GridConfig
    cost: CostModel
    stream: str
    pnl: float
    fees: float
    funding: float
    volume_usd: float
    n_fills: int
    n_taker: int
    n_maker: int
    max_dd: float
    min_equity: float
    peak_gross: float
    peak_net: float
    ladder_usd: float               # one side's full-ladder notional at unit_usd (the account normaliser)
    hour_t0: int
    equity_h: np.ndarray            # equity at each hour's last event (ffilled), $
    cycles: Dict[str, np.ndarray]
    fills: Dict[str, np.ndarray]
    cycles_overflow: int = 0

    def hourly_pnl(self) -> np.ndarray:
        e = np.r_[0.0, self.equity_h]
        return np.diff(e)

    def daily_pnl(self) -> np.ndarray:
        """P&L per UTC day covered by the stream (hour buckets start at a UTC midnight)."""
        hp = self.hourly_pnl()
        nd = int(math.ceil(len(hp) / 24))
        pad = np.zeros(nd * 24)
        pad[: len(hp)] = hp
        return pad.reshape(nd, 24).sum(axis=1)


def simulate(stream: Stream, cfg: GridConfig, cost: CostModel, step_bp_at: Optional[np.ndarray] = None,
             max_cycles: Optional[int] = None, max_log: int = 0,
             fill_window: Optional[tuple] = None) -> SimResult:
    """Run one configuration over one stream. Pure: same inputs -> identical outputs."""
    n = len(stream)
    if n == 0:
        raise ValueError("empty stream")
    if fill_window is None:
        fill_window = adverse_fill_window(stream.ts, stream.px, cost.fill_delay_ms)
    fhi, flo = fill_window
    hs = stream.hs if cost.hs_mult == 1.0 else np.ascontiguousarray(stream.hs * float(cost.hs_mult))
    if step_bp_at is None:
        if cfg.vol_k > 0:
            step_bp_at = step_from_vol(stream.ts, stream.px, cfg.vol_k)
        else:
            step_bp_at = np.full(n, float(cfg.step_bp))
    step_bp_at = np.ascontiguousarray(step_bp_at, dtype=np.float64)
    m = cfg.lots()
    if cfg.progression not in ("ceil", "floor"):
        raise ValueError("progression must be ceil or floor")
    t0_hour = int(stream.ts[0] // 86_400_000 * 86_400_000)
    n_hours = int((stream.ts[-1] - t0_hour) // 3_600_000) + 1
    if max_cycles is None:
        max_cycles = int(min(n // 2 + 2, 3_000_000))
    out = _kernel(stream.ts, stream.px, hs, fhi, flo, stream.brk, step_bp_at,
                  m, m, float(cfg.gap_steps),
                  int(cfg.tp_mode), float(cfg.tp_steps), float(cfg.basket_tp_us), float(cfg.trail_k),
                  int(cfg.opposite), float(cfg.max_loss_us), int(cfg.cycle_s * 1000), bool(cfg.minute_reset),
                  float(cfg.anchor_jitter_steps), int(cfg.seed),
                  float(cost.taker_bp), float(cost.maker_bp), float(cost.comm_bp), float(cost.slip_bp),
                  float(cost.impact_bp_per_10k), int(cost.lat_ms), float(cost.tick), float(cost.lot_step),
                  float(cost.unit_usd), bool(cost.trig_on_quote), int(cost.fund_interval_ms),
                  float(cost.fund_rate), t0_hour, n_hours, int(max_cycles), int(max_log))
    (scal, eq_h, cs, ce, cp, cf, cn, cg, cm, cr, lts, lside, lkind, llvl, lpx, lqty, lfee) = out
    eq = eq_h.copy()
    # forward-fill hours without events; leading empty hours are 0 equity
    last = 0.0
    for k in range(len(eq)):
        if np.isnan(eq[k]):
            eq[k] = last
        else:
            last = eq[k]
    return SimResult(
        cfg=cfg, cost=cost, stream=stream.name, pnl=float(scal[0]), fees=float(scal[1]), funding=float(scal[2]),
        volume_usd=float(scal[3]), n_fills=int(scal[4]), n_taker=int(scal[5]), n_maker=int(scal[6]),
        max_dd=float(scal[7]), min_equity=float(scal[8]), peak_gross=float(scal[9]), peak_net=float(scal[10]),
        ladder_usd=float(m.sum() * cost.unit_usd), hour_t0=t0_hour, equity_h=eq,
        cycles={"start": cs, "end": ce, "pnl": cp, "fees": cf, "n_fills": cn, "peak_gross": cg,
                "min_mtm": cm, "reason": cr},
        fills={"ts": lts, "side": lside, "kind": lkind, "level": llvl, "px": lpx, "qty": lqty, "fee": lfee},
        cycles_overflow=int(scal[11]))


# ---------------------------------------------------------------- bar fallback (lower fidelity)
def bars_to_adverse_path(t_open_ms: Sequence[int], o, h, l, c, bar_ms: int = 60_000,
                         res_bp: float = 0.25) -> tuple:
    """Turn OHLC bars into a price path with the explicit ADVERSE intrabar assumption: each bar visits
    the extreme on the side of its close FIRST, then the other extreme, then the close (O-H-L-C for an up
    bar, O-L-H-C for a down bar). That is the longest path through the bar's range, i.e. the most
    whipsaw a two-sided stop grid can suffer within the bar. Monotone legs are interpolated every res_bp
    so stops fill near their levels (a bar hides gaps; add bar slippage in the cost model).
    Events are stamped inside the bar (open + 0..bar_ms-1) so a bar's path is only known after it opened:
    the path is a replay device, never used to decide anything before the bar ended in real time."""
    t_open_ms = np.asarray(t_open_ms, dtype=np.int64)
    o, h, l, c = (np.asarray(x, dtype=np.float64) for x in (o, h, l, c))
    ts_out: List[np.ndarray] = []
    px_out: List[np.ndarray] = []
    for k in range(len(o)):
        if c[k] >= o[k]:
            pts = [o[k], h[k], l[k], c[k]]
        else:
            pts = [o[k], l[k], h[k], c[k]]
        seg_px = [np.array([pts[0]])]
        for a, b in zip(pts[:-1], pts[1:]):
            d = abs(b - a)
            res = max(res_bp * 1e-4 * max(a, 1e-12), 1e-12)
            m = int(min(max(math.ceil(d / res), 1), 400))
            seg_px.append(np.linspace(a, b, m + 1)[1:])
        path = np.concatenate(seg_px)
        tt = t_open_ms[k] + np.floor(np.linspace(0, bar_ms - 1, len(path))).astype(np.int64)
        ts_out.append(tt)
        px_out.append(path)
    if not ts_out:
        return np.zeros(0, np.int64), np.zeros(0)
    return np.concatenate(ts_out), np.concatenate(px_out)


def summarize(res: SimResult) -> Dict:
    """Scalar summary used by the sweep tables (dollars at unit_usd; returns on the one-side ladder)."""
    cyc = res.cycles["pnl"]
    d = res.daily_pnl()
    acct = res.ladder_usd
    out = {
        "stream": res.stream, "cfg": res.cfg.name, "venue": res.cost.name,
        "pnl": res.pnl, "fees": res.fees, "funding": res.funding, "gross_pnl": res.pnl + res.fees,
        "volume_usd": res.volume_usd, "n_fills": res.n_fills, "n_taker": res.n_taker, "n_maker": res.n_maker,
        "n_cycles": int(len(cyc)), "cycles_overflow": res.cycles_overflow,
        "win_rate": float((cyc > 0).mean()) if len(cyc) else float("nan"),
        "cycle_mean": float(cyc.mean()) if len(cyc) else 0.0,
        "cycle_p01": float(np.quantile(cyc, 0.01)) if len(cyc) else 0.0,
        "cycle_p50": float(np.quantile(cyc, 0.5)) if len(cyc) else 0.0,
        "cycle_p99": float(np.quantile(cyc, 0.99)) if len(cyc) else 0.0,
        "worst_cycle": float(cyc.min()) if len(cyc) else 0.0,
        # concentration: how much of the P&L is one or a handful of cycles (one lucky trend hold)
        "top1_cycle": float(cyc.max()) if len(cyc) else 0.0,
        "pnl_ex_top1": float(res.pnl - (cyc.max() if len(cyc) else 0.0)),
        "pnl_ex_top1pct": float(res.pnl - (np.sort(cyc)[-max(1, len(cyc) // 100):].sum() if len(cyc) else 0.0)),
        "max_cycle_hours": float(((res.cycles["end"] - res.cycles["start"]).max() / 3.6e6) if len(cyc) else 0.0),
        "best_cycle": float(cyc.max()) if len(cyc) else 0.0,
        "worst_cycle_mtm": float(res.cycles["min_mtm"].min()) if len(cyc) else 0.0,
        "worst_day": float(d.min()) if len(d) else 0.0,
        "best_day": float(d.max()) if len(d) else 0.0,
        "n_days": int(len(d)),
        "max_dd": res.max_dd, "peak_gross": res.peak_gross, "peak_net": res.peak_net,
        "ladder_usd": acct,
        "peak_gross_x_ladder": res.peak_gross / acct if acct else float("nan"),
        "ret_on_ladder": res.pnl / acct if acct else float("nan"),
        "maxdd_on_ladder": res.max_dd / acct if acct else float("nan"),
        # break-even: the extra cost per fill (bp of fill notional) that would take P&L to zero
        "breakeven_extra_bp": (res.pnl / res.volume_usd * 1e4) if res.volume_usd > 0 else float("nan"),
        "gross_bp_per_fill_notional": ((res.pnl + res.fees) / res.volume_usd * 1e4) if res.volume_usd > 0 else float("nan"),
    }
    return out
