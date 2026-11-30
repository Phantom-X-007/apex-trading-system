"""The stop-and-reverse order state machine over bid/ask ticks (brief section 2; registration "The rule").

Inputs are four arrays of equal length, in time order: t (int64, exchange ms, UTC), bid, ask (float64), n1s (quote updates in the 1 s up to and including
the tick, for the slippage model). Nothing at tick i reads anything after i, so the run is causal by construction; tests/test_gold_sar.py checks that
changing the future leaves every decision before it unchanged.

Per tick, in this order (the same order the EA follows in OnTick):
  1. modifications and placements whose latency has passed become live;
  2. resting levels are checked against this tick (orders placed at an earlier tick only): a long's SL and a resting sell stop on the bid, a short's SL
     and a buy stop on the ask. A position is closed before the reverse opens; if a reverse stop fills while the old leg is still open (possible only after
     a refused modify), the old leg is closed at the same tick first and the event is `guard_close`, so two opposite positions never exist;
  3. the UTC day rolls the daily caps; a session end, a daily cap or the end of the data closes at market and cancels both stops;
  4. inside the session: the new position's SL is set to fill -/+ init_stop, the opposite stop is placed at SL -/+ rev_gap, and the trail runs
     (every tick, or on the first tick of each new M5 bar in bar_close mode). A modify is sent only if it beats the current SL by trail_step, respects
     the stops and freeze levels and the per-order throttle, and no earlier modify is still in flight;
  5. flat and allowed (session, spread, caps): place the first entry (two stops init_stop either side, or a market order for the controls).

Order levels are rounded to the tick. P&L is side x (exit - entry) x qty minus fees; fees come from costs.VenueCost through the parameter vector.
Trades come back as a DataFrame (one row a closed position) and, when asked, an event log with one row per order event (the EA's CSV schema).
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Mapping, Optional

import numpy as np
import pandas as pd

from .fills import fill_price, njit
from .params import (I_BAR_MS, I_DAYLOCK, I_DAYLOSS, I_FEE_BP, I_FEE_MULT, I_FEE_UNIT, I_FIRST, I_FREEZE, I_GAP, I_INIT, I_LAT_MS, I_MAXFLIPS,
                     I_MAXMODS, I_MAXSPR, I_MODE, I_QTY, I_REARM, I_REVERSE, I_REVSL, I_SEED, I_SESS_A, I_SESS_B, I_SESSION, I_SLIP_A, I_SLIP_CAP,
                     I_SLIP_N0, I_STOPS, I_TICK, I_TRAIL, I_TSTART, I_TSTEP, I_XHALF, I_XTICKS, I_DOUBLE, I_FILL_LAT)

DAY_MS = 86_400_000

# trade columns
(T_SIDE, T_T0, T_PX0, T_TRIG0, T_MID0, T_T1, T_PX1, T_TRIG1, T_MID1, T_REASON, T_FEES, T_SPR0, T_SPR1, T_N0, T_N1, T_MFE, T_MODS, T_KIND0) = range(18)
N_TCOLS = 18
TRADE_COLS = ["side", "t0", "px0", "trig0", "mid0", "t1", "px1", "trig1", "mid1", "reason", "fees", "spr0", "spr1", "n0", "n1", "mfe", "mods", "kind0"]
REASONS = {1: "sl", 2: "session", 3: "guard_close", 4: "day_cap", 5: "end_of_data", 6: "time_exit"}
ENTRY_KINDS = {0: "stop", 1: "market"}

# event columns and codes (the EA's CSV uses the same names)
(E_T, E_CODE, E_SIDE, E_PX, E_LVL, E_BID, E_ASK) = range(7)
N_ECOLS = 7
EVENTS = {1: "place_buy_stop", 2: "place_sell_stop", 3: "modify_sl", 4: "modify_stop", 5: "fill_entry", 6: "fill_exit", 7: "cancel_stop",
          8: "session_close", 9: "guard_close", 10: "skip_stops_level", 11: "skip_freeze_level", 12: "skip_throttle", 13: "day_cap_flat",
          14: "market_entry", 15: "end_close", 16: "skip_busy"}


@njit(cache=True)
def _rt(x, tick):
    return np.floor(x / tick + 0.5) * tick


@njit(cache=True)
def _log(ev, n_ev, on, t, code, side, px, lvl, b, a):
    if on and n_ev < ev.shape[0]:
        ev[n_ev, E_T] = t
        ev[n_ev, E_CODE] = code
        ev[n_ev, E_SIDE] = side
        ev[n_ev, E_PX] = px
        ev[n_ev, E_LVL] = lvl
        ev[n_ev, E_BID] = b
        ev[n_ev, E_ASK] = a
        return n_ev + 1
    return n_ev


@njit(cache=True)
def _throttle_ok(ring, k, now):
    if k <= 0:
        return True
    oldest = ring[0]
    for j in range(1, k):
        if ring[j] < oldest:
            oldest = ring[j]
    return now - oldest >= 1000.0


@njit(cache=True)
def _throttle_push(ring, k, now):
    if k <= 0:
        return
    j_min = 0
    for j in range(1, k):
        if ring[j] < ring[j_min]:
            j_min = j
    ring[j_min] = now


@njit(cache=True)
def _close(out, n_tr, dagg, day0, side, t0, px0, trig0, mid0, t1, px1, trig1, mid1, reason, fees, spr0, spr1, n0, n1, mfe, mods, kind0, qty):
    """Record one closed position: a trade row when `out` has room (an empty `out` keeps only the day totals), and the day aggregates
    (net, mid-to-mid gross, fees, trades) under the exit's UTC day."""
    overflow = False
    if out.shape[0] > 0:
        if n_tr < out.shape[0]:
            out[n_tr, T_SIDE] = side
            out[n_tr, T_T0] = t0
            out[n_tr, T_PX0] = px0
            out[n_tr, T_TRIG0] = trig0
            out[n_tr, T_MID0] = mid0
            out[n_tr, T_T1] = t1
            out[n_tr, T_PX1] = px1
            out[n_tr, T_TRIG1] = trig1
            out[n_tr, T_MID1] = mid1
            out[n_tr, T_REASON] = reason
            out[n_tr, T_FEES] = fees
            out[n_tr, T_SPR0] = spr0
            out[n_tr, T_SPR1] = spr1
            out[n_tr, T_N0] = n0
            out[n_tr, T_N1] = n1
            out[n_tr, T_MFE] = mfe
            out[n_tr, T_MODS] = mods
            out[n_tr, T_KIND0] = kind0
        else:
            overflow = True
    if dagg.shape[0] > 0:
        d = int(t1 // DAY_MS) - day0
        if d >= 0 and d < dagg.shape[0]:
            dagg[d, 0] += side * (px1 - px0) * qty - fees
            dagg[d, 1] += side * (mid1 - mid0) * qty
            dagg[d, 2] += fees
            dagg[d, 3] += 1.0
    return n_tr + 1, overflow


@njit(cache=True)
def run_kernel(t, bid, ask, n1s, p, out, ev, log_events, dagg, day0):
    """Returns (n_trades, n_events, overflow); n_trades counts every closed position even when `out` is empty. Day totals go to dagg[day - day0]."""
    n = t.shape[0]
    tick = p[I_TICK]
    init, trail, gap, tstart, tstep, revsl, maxspr = p[I_INIT], p[I_TRAIL], p[I_GAP], p[I_TSTART], p[I_TSTEP], p[I_REVSL], p[I_MAXSPR]
    bar_mode = p[I_MODE] > 0.5
    bar_ms = p[I_BAR_MS]
    sess_on = p[I_SESSION] > 0.5
    sa, sb = p[I_SESS_A], p[I_SESS_B]
    first = int(p[I_FIRST])
    rearm = p[I_REARM] > 0.5
    reverse = p[I_REVERSE] > 0.5
    kmods = int(p[I_MAXMODS])
    lat = p[I_LAT_MS]
    stops_lvl, freeze_lvl = p[I_STOPS], p[I_FREEZE]
    qty = p[I_QTY]
    fee_bp, fee_unit, fee_mult = p[I_FEE_BP], p[I_FEE_UNIT], p[I_FEE_MULT]
    sa_, sn0, scap, xt, xh = p[I_SLIP_A], p[I_SLIP_N0], p[I_SLIP_CAP], p[I_XTICKS], p[I_XHALF]
    maxflips = int(p[I_MAXFLIPS])
    dayloss, daylock = p[I_DAYLOSS], p[I_DAYLOCK]
    dbl = int(p[I_DOUBLE])
    fill_lat = p[I_FILL_LAT]
    np.random.seed(int(p[I_SEED]))
    eps = tick * 1e-6

    max_tr = out.shape[0]
    n_tr = 0
    n_ev = 0
    overflow = False

    # position
    pos = 0
    e_px = 0.0
    e_t = 0.0
    e_trig = np.nan
    e_mid = 0.0
    e_spr = 0.0
    e_n = 0.0
    e_fee = 0.0
    e_kind = 0.0
    sl = 0.0
    best = 0.0
    best_prev = 0.0
    mods = 0.0
    need_init = False
    # resting stops: buy stop and sell stop (price, attached SL, live from time, placed at index)
    bs_on = False
    bs_px = 0.0
    bs_sl = 0.0
    bs_live_t = 0.0
    bs_i = -1
    ss_on = False
    ss_px = 0.0
    ss_sl = 0.0
    ss_live_t = 0.0
    ss_i = -1
    # in-flight modification (latency): new SL and new opposite-stop price, live at mod_t
    mod_on = False
    mod_sl = 0.0
    mod_st = 0.0
    mod_t = 0.0
    ring_sl = np.full(8, -1e18)
    ring_st = np.full(8, -1e18)
    kk = kmods if kmods <= 8 else 8
    # day, flips, bars
    cur_day = -1
    day_pnl = 0.0
    locked = False
    flip_ring = np.full(64, -1e18)
    kf = maxflips if maxflips <= 64 else 64
    last_bar = -1
    close1 = np.nan
    close2 = np.nan
    flat_since = -1
    prev_mid = 0.0
    # a triggered stop in flight (fill latency): the flags seen at the trigger tick, executed at the first tick >= pend_t
    pend = False
    pend_t = 0.0
    p_sl = False
    p_rv = False
    p_bh = False
    p_sh = False

    for i in range(n):
        ti = float(t[i])
        b = bid[i]
        a = ask[i]
        nn = float(n1s[i])
        spr = a - b
        mid = 0.5 * (a + b)
        day = t[i] // DAY_MS
        if day != cur_day:
            cur_day = day
            day_pnl = 0.0
            locked = False
        bar = int(t[i] // bar_ms)
        new_bar = (last_bar >= 0) and (bar != last_bar)
        if new_bar:
            close2 = close1
            close1 = prev_mid
        last_bar = bar

        # ---- 1. latency: in-flight modifications land
        if mod_on and ti >= mod_t:
            mod_on = False
            valid = (pos > 0 and mod_sl < b - eps and b - mod_sl >= stops_lvl - eps) or \
                    (pos < 0 and mod_sl > a + eps and mod_sl - a >= stops_lvl - eps)
            if pos != 0 and not valid:
                n_ev = _log(ev, n_ev, log_events, ti, 10.0, float(pos), mod_sl, mod_sl, b, a)
            if pos != 0 and valid:
                sl = mod_sl
                if pos > 0 and ss_on:
                    ss_px = mod_st
                    ss_sl = mod_st + revsl
                elif pos < 0 and bs_on:
                    bs_px = mod_st
                    bs_sl = mod_st - revsl

        bs_live = bs_on and i > bs_i and ti >= bs_live_t
        ss_live = ss_on and i > ss_i and ti >= ss_live_t

        # ---- 2. triggers
        opened = 0
        o_trig = 0.0
        o_sl = 0.0
        exec_now = True
        if pend:
            if ti < pend_t and i < n - 1:
                prev_mid = mid
                continue                                     # the triggered order is in flight: nothing else happens until it fills
            pend = False
        elif fill_lat > 0:
            # detect a trigger; if one fires, it fills at the first tick >= now + fill_lat (no other action meanwhile)
            if pos > 0:
                q_sl = b <= sl + eps
                q_rv = ss_live and b <= ss_px + eps
                q_bh = False
                q_sh = False
            elif pos < 0:
                q_sl = a >= sl - eps
                q_rv = bs_live and a >= bs_px - eps
                q_bh = False
                q_sh = False
            else:
                q_sl = False
                q_rv = False
                q_bh = bs_live and a >= bs_px - eps
                q_sh = ss_live and b <= ss_px + eps
            if (q_sl or q_rv or q_bh or q_sh) and i < n - 1:
                pend = True
                pend_t = ti + fill_lat
                p_sl, p_rv, p_bh, p_sh = q_sl, q_rv, q_bh, q_sh
                prev_mid = mid
                continue
            exec_now = False
        else:
            exec_now = False
        use_p = exec_now                                     # True only when a pending trigger executes on this tick
        if pos > 0:
            sl_hit = p_sl if use_p else (b <= sl + eps)
            rv_hit = p_rv if use_p else (ss_live and b <= ss_px + eps)
            if sl_hit or rv_hit:
                px = fill_price(-1, b, a, nn, tick, sa_, sn0, scap, xt, xh, sl_hit)
                fee = fee_mult * (fee_unit * qty + fee_bp * 1e-4 * px * qty)
                reason = 1.0 if sl_hit else 3.0
                n_tr, of = _close(out, n_tr, dagg, day0, 1.0, e_t, e_px, e_trig, e_mid, ti, px, sl if sl_hit else np.nan, mid, reason, e_fee + fee,
                                  e_spr, spr, e_n, nn,
                                  best - e_px, mods, e_kind, qty)
                overflow = overflow or of
                day_pnl += (px - e_px) * qty - e_fee - fee
                n_ev = _log(ev, n_ev, log_events, ti, 9.0 if reason == 3.0 else 6.0, -1.0, px, sl, b, a)
                pos = 0
                mod_on = False
                flat_since = i
                if rv_hit and reverse:
                    opened = -1
                    o_trig = ss_px
                    o_sl = ss_sl
                    ss_on = False
                elif ss_on and rearm:
                    ss_on = False
                    n_ev = _log(ev, n_ev, log_events, ti, 7.0, -1.0, ss_px, ss_px, b, a)
        elif pos < 0:
            sl_hit = p_sl if use_p else (a >= sl - eps)
            rv_hit = p_rv if use_p else (bs_live and a >= bs_px - eps)
            if sl_hit or rv_hit:
                px = fill_price(1, b, a, nn, tick, sa_, sn0, scap, xt, xh, sl_hit)
                fee = fee_mult * (fee_unit * qty + fee_bp * 1e-4 * px * qty)
                reason = 1.0 if sl_hit else 3.0
                n_tr, of = _close(out, n_tr, dagg, day0, -1.0, e_t, e_px, e_trig, e_mid, ti, px, sl if sl_hit else np.nan, mid, reason, e_fee + fee,
                                  e_spr, spr, e_n, nn,
                                  e_px - best, mods, e_kind, qty)
                overflow = overflow or of
                day_pnl += (e_px - px) * qty - e_fee - fee
                n_ev = _log(ev, n_ev, log_events, ti, 9.0 if reason == 3.0 else 6.0, 1.0, px, sl, b, a)
                pos = 0
                mod_on = False
                flat_since = i
                if rv_hit and reverse:
                    opened = 1
                    o_trig = bs_px
                    o_sl = bs_sl
                    bs_on = False
                elif bs_on and rearm:
                    bs_on = False
                    n_ev = _log(ev, n_ev, log_events, ti, 7.0, 1.0, bs_px, bs_px, b, a)
        else:
            bh = p_bh if use_p else (bs_live and a >= bs_px - eps)
            sh = p_sh if use_p else (ss_live and b <= ss_px + eps)
            if bh and sh:
                keep_long = (a - bs_px) >= (ss_px - b)
                if dbl == 2:
                    # one-way venue: both stops fill on this tick and net to flat (one round trip at the two stop fills)
                    bpx = fill_price(1, b, a, nn, tick, sa_, sn0, scap, xt, xh, True)
                    spx = fill_price(-1, b, a, nn, tick, sa_, sn0, scap, xt, xh, True)
                    f2 = fee_mult * (fee_unit * qty + fee_bp * 1e-4 * bpx * qty) + fee_mult * (fee_unit * qty + fee_bp * 1e-4 * spx * qty)
                    n_tr, of = _close(out, n_tr, dagg, day0, 1.0, ti, bpx, bs_px, mid, ti, spx, ss_px, mid, 3.0, f2, spr, spr, nn, nn,
                                      0.0, 0.0, 0.0, qty)
                    overflow = overflow or of
                    day_pnl += (spx - bpx) * qty - f2
                    n_ev = _log(ev, n_ev, log_events, ti, 5.0, 1.0, bpx, bs_px, b, a)
                    n_ev = _log(ev, n_ev, log_events, ti, 5.0, -1.0, spx, ss_px, b, a)
                    n_ev = _log(ev, n_ev, log_events, ti, 9.0, -1.0, spx, ss_px, b, a)
                    bs_on = False
                    ss_on = False
                    bh = False
                    sh = False
                    flat_since = i
                elif dbl == 1:
                    # hedging account: both fill; the leg with the smaller overshoot is closed at market on the same tick (the EA's guard)
                    o = -1 if keep_long else 1
                    opx = fill_price(o, b, a, nn, tick, sa_, sn0, scap, xt, xh, True)
                    cpx = fill_price(-o, b, a, nn, tick, sa_, sn0, scap, xt, xh, False)
                    f2 = fee_mult * (fee_unit * qty + fee_bp * 1e-4 * opx * qty) + fee_mult * (fee_unit * qty + fee_bp * 1e-4 * cpx * qty)
                    n_tr, of = _close(out, n_tr, dagg, day0, float(o), ti, opx, ss_px if o < 0 else bs_px, mid, ti, cpx, np.nan, mid, 3.0, f2,
                                      spr, spr, nn, nn, 0.0, 0.0, 0.0, qty)
                    overflow = overflow or of
                    day_pnl += float(o) * (cpx - opx) * qty - f2
                    n_ev = _log(ev, n_ev, log_events, ti, 5.0, float(o), opx, ss_px if o < 0 else bs_px, b, a)
                    n_ev = _log(ev, n_ev, log_events, ti, 9.0, float(-o), cpx, np.nan, b, a)
                    if keep_long:
                        sh = False
                        ss_on = False
                    else:
                        bh = False
                        bs_on = False
                elif keep_long:
                    sh = False
                else:
                    bh = False
            if bh:
                opened = 1
                o_trig = bs_px
                o_sl = bs_sl
                bs_on = False
                if ss_on:
                    ss_on = False
                    n_ev = _log(ev, n_ev, log_events, ti, 7.0, -1.0, ss_px, ss_px, b, a)
            elif sh:
                opened = -1
                o_trig = ss_px
                o_sl = ss_sl
                ss_on = False
                if bs_on:
                    bs_on = False
                    n_ev = _log(ev, n_ev, log_events, ti, 7.0, 1.0, bs_px, bs_px, b, a)

        if opened != 0:
            px = fill_price(opened, b, a, nn, tick, sa_, sn0, scap, xt, xh, True)
            pos = opened
            e_px = px
            e_t = ti
            e_trig = o_trig
            e_mid = mid
            e_spr = spr
            e_n = nn
            e_kind = 0.0
            e_fee = fee_mult * (fee_unit * qty + fee_bp * 1e-4 * px * qty)
            sl = o_sl
            best = b if pos > 0 else a
            best_prev = best
            mods = 0.0
            need_init = True
            n_ev = _log(ev, n_ev, log_events, ti, 5.0, float(pos), px, o_trig, b, a)
            if kf > 0:
                _throttle_push(flip_ring, kf, ti)          # reuse: the oldest entry time is replaced

        # ---- 3. session, day caps
        wd = (t[i] // DAY_MS + 3) % 7
        mod_min = (t[i] % DAY_MS) // 60000
        in_sess = True
        if sess_on:
            in_sess = (wd < 5) and (mod_min >= sa) and (mod_min < sb)
        cap_hit = (dayloss > 0 and day_pnl <= -dayloss) or (daylock > 0 and day_pnl >= daylock)
        if cap_hit and not locked:
            locked = True
        stop_all = (not in_sess) or locked or (i == n - 1)
        if stop_all:
            if pos != 0:
                side = -pos
                px = fill_price(side, b, a, nn, tick, sa_, sn0, scap, xt, xh, False)
                fee = fee_mult * (fee_unit * qty + fee_bp * 1e-4 * px * qty)
                reason = 5.0 if i == n - 1 else (4.0 if locked else 2.0)
                n_tr, of = _close(out, n_tr, dagg, day0, float(pos), e_t, e_px, e_trig, e_mid, ti, px, np.nan, mid, reason, e_fee + fee, e_spr, spr, e_n, nn,
                                  (best - e_px) if pos > 0 else (e_px - best), mods, e_kind, qty)
                overflow = overflow or of
                day_pnl += float(pos) * (px - e_px) * qty - e_fee - fee
                code = 15.0 if i == n - 1 else (13.0 if locked else 8.0)
                n_ev = _log(ev, n_ev, log_events, ti, code, float(side), px, np.nan, b, a)
                pos = 0
                mod_on = False
                flat_since = i
            if bs_on:
                bs_on = False
                n_ev = _log(ev, n_ev, log_events, ti, 7.0, 1.0, bs_px, bs_px, b, a)
            if ss_on:
                ss_on = False
                n_ev = _log(ev, n_ev, log_events, ti, 7.0, -1.0, ss_px, ss_px, b, a)
            prev_mid = mid
            continue

        # ---- 4. manage the open position
        if pos != 0:
            if pos > 0:
                if b > best:
                    best = b
            else:
                if a < best:
                    best = a
            # 4a. SL to fill -/+ init_stop right after the fill (exempt from trail_step)
            if need_init:
                target = _rt(e_px - init, tick) if pos > 0 else _rt(e_px + init, tick)
                better = (target > sl + 0.5 * tick) if pos > 0 else (target < sl - 0.5 * tick)
                if not better:
                    need_init = False
                elif mod_on:
                    pass
                else:
                    ok_lvl = (b - target >= stops_lvl - eps and target < b - eps) if pos > 0 else (target - a >= stops_lvl - eps and target > a + eps)
                    ok_frz = freeze_lvl <= 0 or ((b - sl) > freeze_lvl if pos > 0 else (sl - a) > freeze_lvl)
                    ok_thr = _throttle_ok(ring_sl, kk, ti)
                    if ok_lvl and ok_frz and ok_thr:
                        _throttle_push(ring_sl, kk, ti)
                        st_t = _rt(target - gap, tick) if pos > 0 else _rt(target + gap, tick)
                        if lat > 0:
                            mod_on = True
                            mod_sl = target
                            mod_st = st_t
                            mod_t = ti + lat
                        else:
                            sl = target
                            if pos > 0 and ss_on:
                                ss_px = st_t
                                ss_sl = st_t + revsl
                                n_ev = _log(ev, n_ev, log_events, ti, 4.0, -1.0, st_t, st_t, b, a)
                            elif pos < 0 and bs_on:
                                bs_px = st_t
                                bs_sl = st_t - revsl
                                n_ev = _log(ev, n_ev, log_events, ti, 4.0, 1.0, st_t, st_t, b, a)
                        mods += 1.0
                        need_init = False
                        n_ev = _log(ev, n_ev, log_events, ti, 3.0, float(pos), target, target, b, a)
                    else:
                        c = 10.0 if not ok_lvl else (11.0 if not ok_frz else 12.0)
                        n_ev = _log(ev, n_ev, log_events, ti, c, float(pos), target, target, b, a)
            # 4b. the opposite stop, placed at SL -/+ rev_gap (not while max_flips_per_hour is used up: the stop-out then goes flat)
            if reverse and (kf <= 0 or _throttle_ok_window(flip_ring, kf, ti)):
                if pos > 0 and not ss_on:
                    lvl = _rt(sl - gap, tick)
                    if b - lvl >= stops_lvl - eps and lvl < b - eps:
                        ss_on = True
                        ss_px = lvl
                        ss_sl = lvl + revsl
                        ss_live_t = ti + lat
                        ss_i = i
                        n_ev = _log(ev, n_ev, log_events, ti, 2.0, -1.0, lvl, ss_sl, b, a)
                elif pos < 0 and not bs_on:
                    lvl = _rt(sl + gap, tick)
                    if lvl - a >= stops_lvl - eps and lvl > a + eps:
                        bs_on = True
                        bs_px = lvl
                        bs_sl = lvl - revsl
                        bs_live_t = ti + lat
                        bs_i = i
                        n_ev = _log(ev, n_ev, log_events, ti, 1.0, 1.0, lvl, bs_sl, b, a)
            # 4c. trail
            eval_now = (not bar_mode) or new_bar
            if eval_now and opened == 0:
                ref = best_prev if bar_mode else best
                prof = (ref - e_px) if pos > 0 else (e_px - ref)
                if prof >= tstart - eps:
                    cand = _rt(ref - trail, tick) if pos > 0 else _rt(ref + trail, tick)
                    better = (cand >= sl + tstep - eps) if pos > 0 else (cand <= sl - tstep + eps)
                    if better:
                        if mod_on:
                            n_ev = _log(ev, n_ev, log_events, ti, 16.0, float(pos), cand, cand, b, a)
                        else:
                            st_new = _rt(cand - gap, tick) if pos > 0 else _rt(cand + gap, tick)
                            has_st = ss_on if pos > 0 else bs_on
                            if pos > 0:
                                ok_lvl = (b - cand >= stops_lvl - eps) and (cand < b - eps)
                                ok_frz = freeze_lvl <= 0 or ((b - sl) > freeze_lvl and ((not ss_on) or (b - ss_px) > freeze_lvl))
                            else:
                                ok_lvl = (cand - a >= stops_lvl - eps) and (cand > a + eps)
                                ok_frz = freeze_lvl <= 0 or ((sl - a) > freeze_lvl and ((not bs_on) or (bs_px - a) > freeze_lvl))
                            ok_thr = _throttle_ok(ring_sl, kk, ti) and ((not has_st) or _throttle_ok(ring_st, kk, ti))
                            if ok_lvl and ok_frz and ok_thr:
                                _throttle_push(ring_sl, kk, ti)
                                if has_st:
                                    _throttle_push(ring_st, kk, ti)
                                if lat > 0:
                                    mod_on = True
                                    mod_sl = cand
                                    mod_st = st_new
                                    mod_t = ti + lat
                                else:
                                    sl = cand
                                    if pos > 0 and ss_on:
                                        ss_px = st_new
                                        ss_sl = st_new + revsl
                                    elif pos < 0 and bs_on:
                                        bs_px = st_new
                                        bs_sl = st_new - revsl
                                mods += 1.0
                                n_ev = _log(ev, n_ev, log_events, ti, 3.0, float(pos), cand, cand, b, a)
                                if has_st:
                                    n_ev = _log(ev, n_ev, log_events, ti, 4.0, float(-pos), st_new, st_new, b, a)
                            else:
                                c = 10.0 if not ok_lvl else (11.0 if not ok_frz else 12.0)
                                n_ev = _log(ev, n_ev, log_events, ti, c, float(pos), cand, cand, b, a)
            best_prev = best

        # ---- 5. flat: first entry
        elif i > flat_since:
            flips_ok = kf <= 0 or _throttle_ok_window(flip_ring, kf, ti)
            if (not bs_on) and (not ss_on) and flips_ok and spr <= maxspr + eps:
                if first == 0:
                    up = _rt(a + init, tick)
                    dn = _rt(b - init, tick)
                    if up - a >= stops_lvl - eps and b - dn >= stops_lvl - eps:
                        bs_on = True
                        bs_px = up
                        bs_sl = up - revsl
                        bs_live_t = ti + lat
                        bs_i = i
                        ss_on = True
                        ss_px = dn
                        ss_sl = dn + revsl
                        ss_live_t = ti + lat
                        ss_i = i
                        n_ev = _log(ev, n_ev, log_events, ti, 1.0, 1.0, up, bs_sl, b, a)
                        n_ev = _log(ev, n_ev, log_events, ti, 2.0, -1.0, dn, ss_sl, b, a)
                else:
                    if first == 1:
                        d = 1 if (np.isnan(close1) or np.isnan(close2) or close1 >= close2) else -1
                    else:
                        d = 1 if np.random.random() < 0.5 else -1
                    px = fill_price(d, b, a, nn, tick, sa_, sn0, scap, xt, xh, False)
                    pos = d
                    e_px = px
                    e_t = ti
                    e_trig = np.nan
                    e_mid = mid
                    e_spr = spr
                    e_n = nn
                    e_kind = 1.0
                    e_fee = fee_mult * (fee_unit * qty + fee_bp * 1e-4 * px * qty)
                    sl = _rt(px - init, tick) if d > 0 else _rt(px + init, tick)
                    best = b if d > 0 else a
                    best_prev = best
                    mods = 0.0
                    need_init = False
                    n_ev = _log(ev, n_ev, log_events, ti, 14.0, float(d), px, np.nan, b, a)
                    if kf > 0:
                        _throttle_push(flip_ring, kf, ti)
                    if reverse:
                        if d > 0:
                            lvl = _rt(sl - gap, tick)
                            if lvl < b - eps:
                                ss_on = True
                                ss_px = lvl
                                ss_sl = lvl + revsl
                                ss_live_t = ti + lat
                                ss_i = i
                                n_ev = _log(ev, n_ev, log_events, ti, 2.0, -1.0, lvl, ss_sl, b, a)
                        else:
                            lvl = _rt(sl + gap, tick)
                            if lvl > a + eps:
                                bs_on = True
                                bs_px = lvl
                                bs_sl = lvl - revsl
                                bs_live_t = ti + lat
                                bs_i = i
                                n_ev = _log(ev, n_ev, log_events, ti, 1.0, 1.0, lvl, bs_sl, b, a)
        prev_mid = mid

    return n_tr, n_ev, overflow


@njit(cache=True)
def _throttle_ok_window(ring, k, now):
    """At most k entries in the last hour (max_flips_per_hour)."""
    oldest = ring[0]
    for j in range(1, k):
        if ring[j] < oldest:
            oldest = ring[j]
    return now - oldest >= 3_600_000.0


@dataclass
class RunResult:
    trades: pd.DataFrame
    events: Optional[pd.DataFrame]
    overflow: bool


def run(t: np.ndarray, bid: np.ndarray, ask: np.ndarray, n1s: np.ndarray, pvec: np.ndarray, log_events: bool = False,
        max_trades: Optional[int] = None, max_events: int = 2_000_000) -> RunResult:
    """Run the state machine over ticks and return the closed trades (and the event log when asked)."""
    t = np.ascontiguousarray(t, dtype=np.int64)
    bid = np.ascontiguousarray(bid, dtype=np.float64)
    ask = np.ascontiguousarray(ask, dtype=np.float64)
    n1s = np.ascontiguousarray(n1s, dtype=np.float64)
    if not (len(t) == len(bid) == len(ask) == len(n1s)):
        raise ValueError("tick arrays differ in length")
    if len(t) > 1 and np.any(np.diff(t) < 0):
        raise ValueError("ticks are not in time order")
    cap = max_trades or max(1000, min(len(t) // 2 + 10, 3_000_000))
    out = np.zeros((cap, N_TCOLS))
    ev = np.zeros((max_events if log_events else 1, N_ECOLS))
    n_tr, n_ev, overflow = run_kernel(t, bid, ask, n1s, np.ascontiguousarray(pvec, dtype=np.float64), out, ev, log_events, np.zeros((0, 4)), 0)
    tr = pd.DataFrame(out[:min(n_tr, cap)], columns=TRADE_COLS)
    tr["qty"] = float(pvec[I_QTY])
    for c in ("t0", "t1"):
        tr[c] = tr[c].astype(np.int64)
    tr["pnl_gross_px"] = tr["side"] * (tr["px1"] - tr["px0"]) * tr["qty"]        # after spread and slippage, before fees
    tr["pnl"] = tr["pnl_gross_px"] - tr["fees"]
    tr["pnl_mid"] = tr["side"] * (tr["mid1"] - tr["mid0"]) * tr["qty"]           # mid to mid: the mechanism before any cost
    tr["hold_ms"] = tr["t1"] - tr["t0"]
    events = None
    if log_events:
        events = pd.DataFrame(ev[:n_ev], columns=["t", "code", "side", "px", "lvl", "bid", "ask"])
        events["t"] = events["t"].astype(np.int64)
        events["event"] = events["code"].astype(int).map(EVENTS)
    return RunResult(tr, events, bool(overflow))


def run_days(t: np.ndarray, bid: np.ndarray, ask: np.ndarray, n1s: np.ndarray, pvec: np.ndarray, days: np.ndarray) -> pd.DataFrame:
    """Day totals only (no trade rows), for the 216-point grid: net, mid-to-mid gross, fees and trades by exit UTC day, on `days`
    (UTC day numbers, sorted). A trade closing on a day not in `days` is dropped from the frame; `days` comes from the same ticks, so none is."""
    days = np.asarray(days, dtype=np.int64)
    day0 = int(days[0])
    dagg = np.zeros((int(days[-1]) - day0 + 1, 4))
    run_kernel(np.ascontiguousarray(t, dtype=np.int64), np.ascontiguousarray(bid, dtype=np.float64), np.ascontiguousarray(ask, dtype=np.float64),
               np.ascontiguousarray(n1s, dtype=np.float64), np.ascontiguousarray(pvec, dtype=np.float64), np.zeros((0, N_TCOLS)),
               np.zeros((1, N_ECOLS)), False, dagg, day0)
    return pd.DataFrame(dagg[days - day0], index=pd.Index(days, name="day"), columns=["net", "gross_mid", "fees", "trades"])


EXECUTION_MODE = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
WAVE33_INFRA_UPGRADED = True


def _wave33_box_multiplier(stress_bp: Decimal) -> Decimal:
    """R2 thresholds use the box spread over the Treasury bill rate."""
    if stress_bp >= 130:
        return Decimal("0.25")
    if stress_bp >= 100:
        return Decimal("0.50")
    if stress_bp >= 60:
        return Decimal("0.75")
    return Decimal(1)


def apply_wave33_infra_overlay(
    telemetry: Mapping[str, object] | None,
    *,
    now_ms: int,
    max_age_ms: int = 5_000,
    reduce_only: bool = False,
    action: str = "OPEN",
) -> dict[str, object]:
    """Apply the demo-only guard, S1/S2 alignment and an R2-throttled 4x ATR stop.

    Entry, mark and ATR are in the same price units. The terminal must
    report demo mode explicitly, and both session signals must align.

    Supply a point-in-time snapshot with an observed_at_ms UTC timestamp.
    Numeric prices, rates and ratios are finite Decimal values.
    """
    if reduce_only is True or (type(action) is str and action in ("HALT", "FLATTEN")):
        return {"allowed": True, "reason": "RISK_REDUCTION"}
    if reduce_only is not False or type(action) is not str or action not in ("OPEN", "ADD", "REBALANCE"):
        return {"allowed": False, "reason": "INVALID_INTENT"}
    snapshot = telemetry
    observed = snapshot.get("observed_at_ms") if isinstance(snapshot, Mapping) else None
    if (
        type(observed) is not int or type(now_ms) is not int or type(max_age_ms) is not int
        or observed < 0 or not 0 <= now_ms - observed <= max_age_ms
    ):
        return {"allowed": False, "reason": "STALE_TELEMETRY"}

    def number(key, minimum=None, maximum=None):
        value = snapshot[key]
        if type(value) is not Decimal or not value.is_finite():
            raise ValueError("finite Decimal required")
        if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
            raise ValueError(key)
        return value

    def integer(key, minimum=None, maximum=None):
        value = snapshot[key]
        if type(value) is not int:
            raise ValueError(key)
        if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
            raise ValueError(key)
        return value

    def flag(key):
        value = snapshot[key]
        if type(value) is not bool:
            raise ValueError(key)
        return value

    try:
        account_mode = snapshot["account_mode"]
        if type(account_mode) is not str or account_mode != "demo":
            return {"allowed": False, "reason": "MT5_DEMO_REQUIRED"}
        entry = number("entry_px", 0)
        mark = number("mark_px", 0)
        atr = number("atr", 0)
        side = integer("side", -1, 1)
        s1 = flag("s1_aligned")
        s2 = flag("s2_aligned")
        stress = number("box_stress_bp")
        if min(entry, mark, atr) <= 0 or side == 0:
            raise ValueError("prices, ATR and direction")
        stop = entry - side * 4 * atr
        if side * (mark - stop) <= 0:
            return {"allowed": False, "reason": "ATR_STOP", "stop_px": stop}
        if not (s1 and s2):
            return {"allowed": False, "reason": "SESSION_ALIGNMENT"}
        return {
            "allowed": True, "reason": "PASS", "stop_px": stop,
            "size_multiplier": _wave33_box_multiplier(stress),
        }
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return {"allowed": False, "reason": "INVALID_TELEMETRY"}
