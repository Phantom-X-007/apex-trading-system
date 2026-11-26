"""Queue-aware event simulator for resting quotes on Hyperliquid (one market, one day, venue clock).

Spec: docs/pending/hl_mm_engine.md, "Latency" and "Fill rule". In short:

Clocks and latency. Every event carries the venue time of the block it happened in. The engine SEES an HL event `pi_hl` ms after it
and a Binance trade `pi_bn` ms after its `T`. An action (place, cancel, replace = cancel + place, the kill switch) takes effect
`latency` ms after the decision that sent it. Hyperliquid executes cancels and post-only orders before IOC orders inside a block,
so an action in effect by time t acts before the trades stamped t: actions are applied before any event at or after their time.
The engine learns of its own fills `pi_hl` ms after them (the user feed is no faster than the book feed).

Pessimistic queue (price-time priority) for a resting bid at p (the ask is the mirror):
  1. joining: a price better than the touch has queue 0; at the touch the queue is the displayed size, and the first book update
     within `join_window_ms` sets it to that update's displayed size (a same-block joiner is counted ahead of us); behind the touch
     the queue is unknown (infinite) until p becomes the touch, when it is the whole displayed size at that moment;
  2. a seller-initiated trade AT p consumes the queue ahead first, and only the excess fills us (partial fills allowed);
  3. any trade BELOW p, or a buyer-initiated trade at or below p, fills the whole remainder at p (the level was swept or crossed);
  4. a best ask at or below p fills the whole remainder at p (a seller would have hit us);
  5. a displayed size that shrinks without trades never moves us forward, except that the queue is capped at the displayed size;
  6. a post-only order that would cross at its effective time is rejected.
So a fill that is good for us needs the queue in front to be seen consumed, while a fill that is bad for us is assumed whenever the
data allows it.

Costs: the maker fee on every fill notional; inventory marked to the HL mid; the kill switch and the end of the day flatten at the
touch with the taker fee, and any quantity past the displayed touch size pays one more full spread.

Holes: outside the connected segments nothing is quoted or filled; working quotes are dropped at a segment's end (a feed loss is met
by HL's dead-man's switch, `scheduleCancel`), and inventory is carried and marked at the next quote.

No I/O and no randomness: the same arrays give the same result. tests/test_hl_mm.py pins the fill rules on hand-built books.
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field, replace
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

from .lead import emit_events, gap_bp, mid_proxy
from .policy import INF, QuoteParams, quote
from .risk import HOUR_MS, Limits, RiskBook

BID, ASK = 0, 1
K_TRADE, K_QUOTE, K_DECIDE = 0, 1, 2          # order inside one millisecond: trades of the block, then its book, then decisions
R_QUEUE, R_THROUGH, R_CROSS = "queue", "through", "cross"
MARKOUTS_S = (1, 5, 30, 60)


@dataclass(frozen=True)
class SimConfig:
    params: QuoteParams
    maker_bp: float
    taker_bp: float
    latency_ms: int = 200
    pi_hl_ms: int = 100
    pi_bn_ms: int = 10
    clock_shift_ms: int = 0
    stale_ms: int = 2_000
    bn_stale_ms: int = 2_000
    hour_loss_bp: float = 50.0
    day_loss_bp: float = 150.0
    join_window_ms: int = 150
    bn_step_bp: float = 0.2
    queue_model: str = "pessimistic"   # the registered rule. Diagnostics only: "proportional" (unexplained shrink of the touch
                                       # moves us up pro rata), "front" (always first in line at the touch: an upper bound)

    def with_(self, **kw) -> "SimConfig":
        return replace(self, **kw)


class Order:
    __slots__ = ("px", "qty", "queue", "t_eff", "join_until", "disp", "traded")

    def __init__(self, px: int, qty: float, queue: float, t_eff: int, join_until: int):
        self.px, self.qty, self.queue, self.t_eff, self.join_until = px, qty, queue, t_eff, join_until
        self.disp, self.traded = -1.0, 0.0


class Engine:
    """The virtual order book of one market. Fed in venue-time order by `run_day` (recorded data) or the paper runner (live data)."""

    def __init__(self, cfg: SimConfig, tick: float):
        self.cfg, self.tick = cfg, float(tick)
        self.live: List[Optional[Order]] = [None, None]
        self.intent: List[Optional[int]] = [None, None]       # the price last sent per side (None = no quote sent)
        self.actions: deque = deque()                         # (t_eff, kind, side, px, qty)
        self.inv = self.cash = self.fees = self.flat_cost = 0.0
        self.book = (0, 0, 0.0, 0.0)                         # the TRUE book now: bid_t, ask_t, bid_sz, ask_sz
        self.fills: List[Tuple] = []                          # (t, s, px, qty, reason, mid_t2, queue_at_join)
        self.recent: deque = deque()                          # (t, dq) fills the engine does not know of yet
        self.n_actions = self.n_rejects = self.n_decisions = 0
        self.pull_on = [False, False]
        self.pulls: List[List[Tuple[int, int]]] = [[], []]
        self._pull_start = [0, 0]
        q_usd = cfg.params.size_usd * cfg.params.inv_max_mult
        self.risk = RiskBook(Limits(q_usd, cfg.hour_loss_bp, cfg.day_loss_bp, cfg.stale_ms))
        self.n_kills = 0
        self.gone_at = [0, 0]                                 # venue time the side's last order filled in full or was rejected
        self.front = cfg.queue_model == "front"
        self.prop = cfg.queue_model == "proportional"

    # ----------------------------------------------------------------------------------------------- the venue side
    def advance(self, t: int) -> None:
        a = self.actions
        while a and a[0][0] <= t:
            t_eff, kind, side, px, qty = a.popleft()
            if kind == "set":
                self._set(t_eff, side, px, qty)
            else:
                self._kill(t_eff)

    def _set(self, t: int, side: int, px: Optional[int], qty: float) -> None:
        self.live[side] = None                                # a replace is a cancel and a new order: priority is lost
        if px is None or qty <= 0.0:
            return
        b, a, bsz, asz = self.book
        if b <= 0 or a <= 0:
            self.n_rejects += 1
            self.gone_at[side] = t
            return
        if side == BID:
            if px >= a:                                        # post-only would cross: rejected
                self.n_rejects += 1
                self.gone_at[side] = t
                return
            q = 0.0 if px > b else (bsz if px == b else INF)
            if self.front and px == b:
                q = 0.0
        else:
            if px <= b:
                self.n_rejects += 1
                self.gone_at[side] = t
                return
            q = 0.0 if px < a else (asz if px == a else INF)
            if self.front and px == a:
                q = 0.0
        o = Order(px, qty, q, t, -1 if self.front else t + self.cfg.join_window_ms)
        o.disp = (bsz if side == BID else asz) if q != INF else -1.0
        self.live[side] = o

    def _kill(self, t: int) -> None:
        self.live = [None, None]
        self.flatten(t)
        self.n_kills += 1

    def flatten(self, t: int) -> None:
        """Close the inventory as a taker at the true touch; quantity past the displayed size pays one more spread."""
        if abs(self.inv) <= 0.0:
            return
        b, a, bsz, asz = self.book
        if b <= 0 or a <= 0:
            return
        tick = self.tick
        spread = (a - b) * tick
        if self.inv > 0:
            q = self.inv
            px1, sz1 = b * tick, bsz
            ntl = min(q, sz1) * px1 + max(0.0, q - sz1) * (px1 - spread)
            self.cash += ntl
        else:
            q = -self.inv
            px1, sz1 = a * tick, asz
            ntl = min(q, sz1) * px1 + max(0.0, q - sz1) * (px1 + spread)
            self.cash -= ntl
        fee = ntl * self.cfg.taker_bp * 1e-4
        self.fees += fee
        self.flat_cost += fee + abs(q) * spread * 0.5 + max(0.0, abs(q) - sz1) * spread
        self.inv = 0.0

    def _fill(self, t: int, side: int, o: Order, qty: float, reason: str) -> None:
        px = o.px * self.tick
        s = 1 if side == BID else -1
        self.inv += s * qty
        self.cash -= s * qty * px
        fee = qty * px * self.cfg.maker_bp * 1e-4
        self.fees += fee
        b, a = self.book[0], self.book[1]
        self.fills.append((t, s, px, qty, reason, b + a, o.queue))
        self.recent.append((t, s * qty, -s * qty * px - fee))
        o.qty -= qty
        if o.qty <= 1e-12:
            self.live[side] = None
            self.gone_at[side] = t

    def on_trade(self, t: int, buy: bool, px: int, sz: float) -> None:
        self.advance(t)
        o = self.live[BID]
        if o is not None:
            if px < o.px or (buy and px <= o.px):
                self._fill(t, BID, o, o.qty, R_THROUGH if px < o.px else R_CROSS)
            elif (not buy) and px == o.px and o.queue != INF:
                o.traded += sz
                if o.queue >= sz:
                    o.queue -= sz
                else:
                    q = min(o.qty, sz - o.queue)
                    o.queue = 0.0
                    self._fill(t, BID, o, q, R_QUEUE)
        o = self.live[ASK]
        if o is not None:
            if px > o.px or ((not buy) and px >= o.px):
                self._fill(t, ASK, o, o.qty, R_THROUGH if px > o.px else R_CROSS)
            elif buy and px == o.px and o.queue != INF:
                o.traded += sz
                if o.queue >= sz:
                    o.queue -= sz
                else:
                    q = min(o.qty, sz - o.queue)
                    o.queue = 0.0
                    self._fill(t, ASK, o, q, R_QUEUE)

    def on_quote(self, t: int, b: int, a: int, bsz: float, asz: float) -> None:
        self.advance(t)
        self.book = (b, a, bsz, asz)
        o = self.live[BID]
        if o is not None:
            if a <= o.px:
                self._fill(t, BID, o, o.qty, R_CROSS)
            elif o.px > b:
                o.queue = 0.0
            elif o.px == b:
                self._touch(o, t, bsz)
        o = self.live[ASK]
        if o is not None:
            if b >= o.px:
                self._fill(t, ASK, o, o.qty, R_CROSS)
            elif o.px < a:
                o.queue = 0.0
            elif o.px == a:
                self._touch(o, t, asz)

    def _touch(self, o: Order, t: int, disp: float) -> None:
        """Our price is the touch and shows `disp`: the queue rules 1 and 5 (and the diagnostic models)."""
        if o.queue == INF:
            o.queue = 0.0 if self.front else disp
            o.join_until = -1
        elif t <= o.join_until:
            o.queue = disp
            o.join_until = -1
        else:
            if self.prop and o.disp > 0.0:
                drop = o.disp - disp - o.traded               # shrink not explained by prints at our price: cancels
                if drop > 0.0:
                    o.queue = max(0.0, o.queue - drop * o.queue / o.disp)
            if disp < o.queue:
                o.queue = disp
        o.disp, o.traded = disp, 0.0

    def drop_quotes(self) -> None:
        """A hole in the feed: working quotes are gone (dead-man's switch) and nothing in flight survives it."""
        self.live = [None, None]
        self.actions.clear()
        self.intent = [None, None]
        self.recent.clear()

    # ----------------------------------------------------------------------------------------------- the engine side
    def known(self, t: int) -> Tuple[float, float]:
        """(inventory, cash net of fees) as the engine knows them at t: fills reach it pi_hl ms after they happen."""
        lag = self.cfg.pi_hl_ms
        r = self.recent
        while r and r[0][0] <= t - lag:
            r.popleft()
        inv, cash = self.inv, self.cash - self.fees
        for _, dq, dc in r:
            inv -= dq
            cash -= dc
        return inv, cash

    def on_decision(self, t: int, seen: Tuple[int, int, float, float, int], gap: float,
                    ext_pull_bid: bool = False, ext_pull_ask: bool = False, advance: bool = True) -> None:
        """`seen` = (bid_t, ask_t, bid_sz, ask_sz, its venue time) as last seen at t; `gap` = the lead gap in bp as seen at t.
        A live feed calls this before the events between `seen` and t have arrived, so it passes advance=False: actions then take
        effect only when a later event reaches their time, as in the recorded replay."""
        if advance:
            self.advance(t)
        self.n_decisions += 1
        cfg, p = self.cfg, self.cfg.params
        b, a, bsz, asz, tq = seen
        inv, cash = self.known(t)
        mid_seen = 0.5 * (b + a) * self.tick if (b > 0 and a > b) else float("nan")
        eq = cash + inv * mid_seen
        trip = self.risk.check(t, eq) if math.isfinite(mid_seen) else None
        if trip is not None:
            self.actions.append((t + cfg.latency_ms, "kill", -1, None, 0.0))
            self.n_actions += 1
            self.intent = [None, None]
            return
        # the lead pull, recorded for the random-pull control
        lead_b = gap <= -p.theta_bp
        lead_a = gap >= p.theta_bp
        for side, on in ((BID, lead_b), (ASK, lead_a)):
            if on and not self.pull_on[side]:
                self.pull_on[side], self._pull_start[side] = True, t
            elif not on and self.pull_on[side]:
                self.pull_on[side] = False
                self.pulls[side].append((self._pull_start[side], t))
        if (t - tq) > cfg.stale_ms or not self.risk.may_quote(t) or not (a > b > 0):
            want = [(None, 0.0), (None, 0.0)]
        else:
            q = quote(b, a, bsz, asz, self.tick, gap, inv, p, pull_bid=ext_pull_bid, pull_ask=ext_pull_ask)
            want = [(q.bid_t, q.bid_qty), (q.ask_t, q.ask_qty)]
        for side in (BID, ASK):
            px, qty = want[side]
            cur = self.intent[side]
            if (cur is not None and self.live[side] is None and t >= self.gone_at[side] + cfg.pi_hl_ms
                    and not self._in_flight(side)):
                cur = None                                    # the last order filled or was rejected, and the engine has heard
                self.intent[side] = None
            if px == cur:
                continue
            self.actions.append((t + cfg.latency_ms, "set", side, px, qty))
            self.intent[side] = px
            self.n_actions += 1

    def _in_flight(self, side: int) -> bool:
        return any(x[2] == side or x[1] == "kill" for x in self.actions)

    def close_pulls(self, t: int) -> None:
        for side in (BID, ASK):
            if self.pull_on[side]:
                self.pull_on[side] = False
                self.pulls[side].append((self._pull_start[side], t))

    def equity(self) -> float:
        b, a = self.book[0], self.book[1]
        if b <= 0 or a <= b:
            return float("nan")
        return self.cash + self.inv * 0.5 * (b + a) * self.tick - self.fees


# --------------------------------------------------------------------------------------------------- one market-day from arrays
@dataclass
class MarketDay:
    coin: str
    day: str
    tick: float
    q_t: np.ndarray
    q_b: np.ndarray           # ticks
    q_a: np.ndarray
    q_bsz: np.ndarray
    q_asz: np.ndarray
    tr_t: np.ndarray
    tr_buy: np.ndarray
    tr_px: np.ndarray         # ticks
    tr_sz: np.ndarray
    segments: List[Tuple[int, int]]
    bn_t: Optional[np.ndarray] = None
    bn_mid: Optional[np.ndarray] = None
    source: str = ""


def infer_tick(prices: np.ndarray) -> float:
    """The smallest positive step between distinct recorded prices, snapped to a power-of-ten multiple of 1, 2 or 5."""
    u = np.unique(np.asarray(prices, float))
    d = np.diff(u)
    d = d[d > 0]
    if not len(d):
        return float("nan")
    m = float(np.min(d))
    e = 10.0 ** math.floor(math.log10(m))
    for k in (1.0, 2.0, 5.0, 10.0):
        if abs(m - k * e) <= 1e-6 * m:
            return k * e
    return round(m / e) * e


def market_day(hl, bn=None) -> MarketDay:
    """From data.HLDay (+ an aggTrades frame t, px, qty, sell) to the arrays the simulator walks."""
    q, tr = hl.bbo, hl.trades
    tick = infer_tick(np.r_[q["bid"].to_numpy(), q["ask"].to_numpy()])
    to_t = lambda x: np.rint(np.asarray(x, float) / tick).astype(np.int64)
    md = MarketDay(hl.coin, hl.day, tick, q["t"].to_numpy(np.int64), to_t(q["bid"]), to_t(q["ask"]),
                   q["bid_sz"].to_numpy(float), q["ask_sz"].to_numpy(float),
                   tr["t"].to_numpy(np.int64) if len(tr) else np.empty(0, np.int64),
                   tr["buy"].to_numpy(bool) if len(tr) else np.empty(0, bool),
                   to_t(tr["px"]) if len(tr) else np.empty(0, np.int64),
                   tr["sz"].to_numpy(float) if len(tr) else np.empty(0), list(hl.segments), source=hl.source)
    if bn is not None and len(bn):
        md.bn_t = bn["t"].to_numpy(np.int64)
        md.bn_mid = mid_proxy(md.bn_t, bn["px"].to_numpy(float), bn["sell"].to_numpy(bool))
    return md


def _in_segments(t: np.ndarray, segs: Sequence[Tuple[int, int]]) -> np.ndarray:
    """Segment id of each time (-1 outside)."""
    if not segs:
        return np.full(len(t), -1)
    a = np.array([s[0] for s in segs], np.int64)
    b = np.array([s[1] for s in segs], np.int64)
    i = np.searchsorted(a, t, side="right") - 1
    ok = (i >= 0) & (t <= b[np.maximum(i, 0)])
    return np.where(ok, i, -1)


def _membership(t: np.ndarray, intervals: Sequence[Tuple[int, int]]) -> np.ndarray:
    if not intervals:
        return np.zeros(len(t), bool)
    iv = sorted(intervals)
    merged = []
    for s, e in iv:
        if merged and s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    a = np.array([m[0] for m in merged], np.int64)
    b = np.array([m[1] for m in merged], np.int64)
    i = np.searchsorted(a, t, side="right") - 1
    return (i >= 0) & (t < b[np.maximum(i, 0)])


def run_day(md: MarketDay, cfg: SimConfig, ext_pulls: Optional[Tuple[Sequence, Sequence]] = None) -> Dict:
    """Simulate one market-day. `ext_pulls` = (bid intervals, ask intervals) for the random-pull control."""
    p = cfg.params
    use_lead = (p.beta != 0.0 or p.theta_bp != INF) and md.bn_t is not None
    q_mid = 0.5 * (md.q_b + md.q_a) * md.tick
    # decisions: every quote as seen, Binance moves as seen and their window expiry, external pull edges
    dec = [md.q_t + cfg.pi_hl_ms]
    bn_t = None
    if use_lead:
        bn_t = md.bn_t + cfg.clock_shift_ms
        ev = emit_events(bn_t, md.bn_mid, cfg.bn_step_bp)
        te = bn_t[ev] + cfg.pi_bn_ms
        dec += [te, te + p.window_ms + 1]
    if ext_pulls is not None:
        for iv in ext_pulls:
            for s, e in iv:
                dec.append(np.array([s, e], np.int64))
    dec_t = np.unique(np.concatenate(dec).astype(np.int64))
    seg_d = _in_segments(dec_t, md.segments)
    dec_t = dec_t[seg_d >= 0]
    gaps = gap_bp(dec_t, md.q_t, q_mid, bn_t, md.bn_mid, p.window_ms, cfg.pi_hl_ms, cfg.pi_bn_ms, cfg.bn_stale_ms) \
        if use_lead else np.zeros(len(dec_t))
    seen_i = np.searchsorted(md.q_t, dec_t - cfg.pi_hl_ms, side="right") - 1
    if ext_pulls is not None:
        pb, pa = _membership(dec_t, ext_pulls[0]), _membership(dec_t, ext_pulls[1])
    else:
        pb = pa = np.zeros(len(dec_t), bool)
    # merged static stream
    seg_q, seg_tr = _in_segments(md.q_t, md.segments), _in_segments(md.tr_t, md.segments)
    qi = np.nonzero(seg_q >= 0)[0]
    ti = np.nonzero(seg_tr >= 0)[0]
    di = np.arange(len(dec_t))
    times = np.concatenate([md.tr_t[ti], md.q_t[qi], dec_t])
    kinds = np.concatenate([np.full(len(ti), K_TRADE), np.full(len(qi), K_QUOTE), np.full(len(di), K_DECIDE)])
    idx = np.concatenate([ti, qi, di])
    order = np.lexsort((kinds, times))
    times, kinds, idx = times[order].tolist(), kinds[order].tolist(), idx[order].tolist()
    segs = _in_segments(np.asarray(times, np.int64), md.segments).tolist()
    # python lists for the loop
    qt, qb, qa, qbs, qas = md.q_t.tolist(), md.q_b.tolist(), md.q_a.tolist(), md.q_bsz.tolist(), md.q_asz.tolist()
    trt, trb, trp, trs = md.tr_t.tolist(), md.tr_buy.tolist(), md.tr_px.tolist(), md.tr_sz.tolist()
    g_l, si_l, pb_l, pa_l = gaps.tolist(), seen_i.tolist(), pb.tolist(), pa.tolist()
    eng = Engine(cfg, md.tick)
    hours: Dict[int, float] = {}
    cur_hour, eq_mark, cur_seg, last_t = None, 0.0, None, None
    for t, k, i, sg in zip(times, kinds, idx, segs):
        if sg != cur_seg:
            if cur_seg is not None:
                eng.advance(last_t)
                eng.drop_quotes()
                eng.close_pulls(last_t)
            cur_seg = sg
        h = t - t % HOUR_MS
        if h != cur_hour:
            e = eng.equity()
            if cur_hour is not None and math.isfinite(e):
                hours[cur_hour] = hours.get(cur_hour, 0.0) + (e - eq_mark)
                eq_mark = e
            elif cur_hour is None:
                eq_mark = 0.0
            cur_hour = h
        if k == K_TRADE:
            eng.on_trade(t, trb[i], trp[i], trs[i])
        elif k == K_QUOTE:
            eng.on_quote(t, qb[i], qa[i], qbs[i], qas[i])
        else:
            j = si_l[i]
            seen = (qb[j], qa[j], qbs[j], qas[j], qt[j]) if j >= 0 else (0, 0, 0.0, 0.0, -10**15)
            eng.on_decision(t, seen, g_l[i], pb_l[i], pa_l[i])
        last_t = t
    if last_t is not None:
        eng.advance(last_t)
        eng.live = [None, None]
        eng.close_pulls(last_t)
        eng.flatten(last_t)
        e = eng.equity()
        if math.isfinite(e) and cur_hour is not None:
            hours[cur_hour] = hours.get(cur_hour, 0.0) + (e - eq_mark)
    return summarize(md, cfg, eng, hours, q_mid)


def summarize(md: MarketDay, cfg: SimConfig, eng: Engine, hours: Dict[int, float], q_mid: np.ndarray) -> Dict:
    f = eng.fills
    n = len(f)
    out: Dict = {"coin": md.coin, "day": md.day, "source": md.source, "tick": md.tick, "n_fills": n,
                 "pnl": float(eng.cash - eng.fees) if abs(eng.inv) == 0 else float("nan"),
                 "fees": float(eng.fees), "flat_cost": float(eng.flat_cost), "n_actions": eng.n_actions,
                 "n_rejects": eng.n_rejects, "n_decisions": eng.n_decisions, "n_kills": eng.n_kills,
                 "hours": {int(k): float(v) for k, v in hours.items()},
                 "pulls": [list(eng.pulls[0]), list(eng.pulls[1])]}
    if n == 0:
        out.update({"notional": 0.0, "pnl_bp": float("nan"), "maker_fees": 0.0})
        for h in MARKOUTS_S:
            out[f"mo{h}"] = float("nan")
        out["capture_bp"] = float("nan")
        out["fills_by_reason"] = {}
        return out
    t = np.array([x[0] for x in f], np.int64)
    s = np.array([x[1] for x in f], float)
    px = np.array([x[2] for x in f], float)
    qty = np.array([x[3] for x in f], float)
    mid0 = np.array([x[5] for x in f], float) * 0.5 * md.tick
    ntl = px * qty
    out["notional"] = float(ntl.sum())
    out["maker_fees"] = float((ntl * cfg.maker_bp * 1e-4).sum())
    out["pnl_bp"] = out["pnl"] / out["notional"] * 1e4 if out["notional"] > 0 else float("nan")
    w = ntl / ntl.sum()
    out["capture_bp"] = float((w * s * (mid0 - px) / px * 1e4).sum())
    seg = _in_segments(t, md.segments)
    for h in MARKOUTS_S:
        th = t + h * 1000
        j = np.searchsorted(md.q_t, th, side="right") - 1
        ok = (j >= 0) & (_in_segments(th, md.segments) == seg)
        m = np.where(ok, q_mid[np.maximum(j, 0)], np.nan)
        mo = s * (m - px) / px * 1e4
        okm = np.isfinite(mo)
        out[f"mo{h}"] = float((mo[okm] * ntl[okm]).sum() / ntl[okm].sum()) if okm.any() else float("nan")
        out[f"mo{h}_n"] = int(okm.sum())
    reasons: Dict[str, float] = {}
    for x in f:
        reasons[x[4]] = reasons.get(x[4], 0.0) + x[2] * x[3]
    out["fills_by_reason"] = reasons
    out["max_abs_inv_usd"] = float(np.max(np.abs(np.cumsum(s * qty))) * float(np.nanmedian(px)))
    return out


def shuffle_pulls(pulls: Sequence[Sequence[Tuple[int, int]]], segments: Sequence[Tuple[int, int]], seed: int) -> Tuple[list, list]:
    """The random-pull control: each interval moved by a uniform circular offset inside its own segment (count and durations kept)."""
    rng = np.random.default_rng(seed)
    out = []
    for side in pulls:
        moved = []
        for s, e in side:
            seg = next(((a, b) for a, b in segments if a <= s <= b), None)
            if seg is None:
                continue
            a, b = seg
            span = b - a
            d = e - s
            if span <= d or span <= 0:
                moved.append((s, e))
                continue
            off = int(rng.integers(0, span))
            s2 = a + (s - a + off) % span
            e2 = s2 + d
            if e2 > b:                                       # wraps: split across the segment's end
                moved.append((s2, b))
                moved.append((a, a + (e2 - b)))
            else:
                moved.append((s2, e2))
        out.append(moved)
    return out[0], out[1]
