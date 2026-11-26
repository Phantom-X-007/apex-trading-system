"""Paper shadow of the market maker on the live public feeds: virtual quotes, would-fills by the conservative rule, markouts.

Used by scripts/run_hl_mm_paper.py. PAPER ONLY: it reads public market data (Hyperliquid's websocket; Binance USD-M only where the
site rule allows it) and keeps every quote in memory. It holds no key, imports no signer and has no order endpoint.

What it does with each frame (parsed by apex.strategies.production_rescore.venue_tape.parse, the collector's tested parser):
- HL `bbo` -> the true book of that market in the simulator's Engine (sim.Engine.on_quote), then a decision as seen `pi_hl_ms` later
  (sim.Engine.on_decision) with the lead gap from the recent Binance and HL mids (lead.gap_bp, the same function as the backtest);
- HL `trades` -> sim.Engine.on_trade, which applies the pessimistic queue rule to the virtual quotes;
- Binance `trade` -> the Binance mid proxy history (only when the site rule allows the Binance socket).
Venue times drive everything, exactly as in the backtest; receipt times are kept beside them for the delay record only.
Every completed fill is written with its 1, 5, 30 and 60 s markouts once the HL mid at those times has been seen.

The operator's kill switch: a HALT file in the output folder pulls every virtual quote (RiskBook.halt) until it is removed.
"""
from __future__ import annotations

import json
import math
import os
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Deque, Dict, List, Optional, Tuple

import numpy as np

from . import fees
from .lead import gap_bp
from .policy import QuoteParams
from .sim import MARKOUTS_S, Engine, SimConfig

EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False

KEEP_MS = 120_000           # mid history kept for the lead gap and the markouts


@dataclass
class Market:
    coin: str
    engine: Engine
    tick: float
    bn_symbol: Optional[str] = None
    hl_t: Deque[int] = field(default_factory=deque)
    hl_mid: Deque[float] = field(default_factory=deque)
    seen: Tuple[int, int, float, float, int] = (0, 0, 0.0, 0.0, -10 ** 15)
    done_fills: int = 0
    pending: List[dict] = field(default_factory=list)


def tick_from_levels(prices: List[float]) -> float:
    """The venue's tick from the prices of a book side (the smallest step), else from the price's five significant figures."""
    ps = sorted({float(p) for p in prices if p})
    d = [b - a for a, b in zip(ps, ps[1:]) if b > a]
    if d:
        m = min(d)
        e = 10.0 ** math.floor(math.log10(m))
        return round(m / e) * e
    p = ps[0] if ps else 1.0
    return 10.0 ** (math.floor(math.log10(p)) - 4)


class PaperRunner:
    """Feeds parsed public frames into one Engine per market and writes would-fills with markouts. No network in here."""

    def __init__(self, markets: Dict[str, Optional[str]], out_dir: Path, growth: Dict[str, bool], params: Optional[QuoteParams] = None,
                 latency_ms: int = 200, pi_hl_ms: int = 100, pi_bn_ms: int = 10, use_binance: bool = False,
                 sizes: Optional[Dict[str, float]] = None, clock: Callable[[], float] = None):
        self.out = Path(out_dir)
        self.out.mkdir(parents=True, exist_ok=True)
        self.params = params or QuoteParams(edge_bp=1.0, theta_bp=1.0, window_ms=500)
        if not use_binance:
            self.params = self.params.no_lead()
        self.use_binance = use_binance
        self.growth, self.sizes = growth, sizes or {}
        self.lat, self.pi_hl, self.pi_bn = latency_ms, pi_hl_ms, pi_bn_ms
        self.markets: Dict[str, Market] = {}
        self.want = dict(markets)
        self.bn_t: Dict[str, Deque[int]] = {}
        self.bn_mid: Dict[str, Deque[float]] = {}
        self._last_buy: Dict[str, Tuple[int, float]] = {}
        self._last_sell: Dict[str, Tuple[int, float]] = {}
        self.delays: Deque[int] = deque(maxlen=5_000)
        self.clock = clock or (lambda: 0.0)
        self.halted = False

    # -------------------------------------------------------------------------------------------- setup
    def _market(self, coin: str, prices: List[float]) -> Optional[Market]:
        m = self.markets.get(coin)
        if m is not None:
            return m
        if coin not in self.want:
            return None
        tick = tick_from_levels(prices)
        sched = fees.schedule_for(coin, self.growth)
        from dataclasses import replace
        p = replace(self.params, size_usd=self.sizes.get(coin, self.params.size_usd))
        cfg = SimConfig(p, maker_bp=sched.maker_bp, taker_bp=sched.taker_bp, latency_ms=self.lat, pi_hl_ms=self.pi_hl,
                        pi_bn_ms=self.pi_bn)
        m = Market(coin, Engine(cfg, tick), tick, self.want[coin])
        self.markets[coin] = m
        return m

    # -------------------------------------------------------------------------------------------- frames
    def on_record(self, rec: dict, recv_ms: int) -> None:
        """One normalised record from venue_tape.parse (HL bbo/trade, Binance trade)."""
        v, ch = rec.get("v"), rec.get("ch")
        if v == "hyperliquid" and ch == "bbo":
            self._hl_bbo(rec, recv_ms)
        elif v == "hyperliquid" and ch == "trade":
            self._hl_trades(rec)
        elif v == "binance_usdm" and ch == "trade" and self.use_binance:
            self._bn_trades(rec)

    def _hl_bbo(self, rec: dict, recv_ms: int) -> None:
        if not rec.get("b") or not rec.get("a") or rec.get("ex_ms") is None:
            return
        t = int(rec["ex_ms"])
        bid, bsz = float(rec["b"][0][0]), float(rec["b"][0][1])
        ask, asz = float(rec["a"][0][0]), float(rec["a"][0][1])
        m = self._market(rec["sym"], [bid, ask])
        if m is None or not (ask > bid > 0):
            return
        self.delays.append(recv_ms - t)
        bt, at = int(round(bid / m.tick)), int(round(ask / m.tick))
        m.engine.on_quote(t, bt, at, bsz, asz)
        mid = 0.5 * (bid + ask)
        m.hl_t.append(t)
        m.hl_mid.append(mid)
        while m.hl_t and m.hl_t[0] < t - KEEP_MS:
            m.hl_t.popleft()
            m.hl_mid.popleft()
        m.seen = (bt, at, bsz, asz, t)
        self._markouts(m, t)
        self._decide(m, t + self.pi_hl)

    def _hl_trades(self, rec: dict) -> None:
        m = self.markets.get(rec.get("sym"))
        if m is None:
            return
        for px, sz, side, t, _tid in rec.get("t") or []:
            m.engine.on_trade(int(t), side == "buy", int(round(float(px) / m.tick)), float(sz))

    def _bn_trades(self, rec: dict) -> None:
        sym = rec.get("sym")
        for px, sz, side, t, _id in rec.get("t") or []:
            t, px = int(t), float(px)
            (self._last_buy if side == "buy" else self._last_sell)[sym] = (t, px)
            lb, ls = self._last_buy.get(sym), self._last_sell.get(sym)
            mid = 0.5 * (lb[1] + ls[1]) if lb and ls and t - lb[0] <= 1_000 and t - ls[0] <= 1_000 else px
            dt, dm = self.bn_t.setdefault(sym, deque()), self.bn_mid.setdefault(sym, deque())
            dt.append(t)
            dm.append(mid)
            while dt and dt[0] < t - KEEP_MS:
                dt.popleft()
                dm.popleft()

    # -------------------------------------------------------------------------------------------- decisions
    def _gap(self, m: Market, t: int) -> float:
        if not self.use_binance or not m.bn_symbol or m.bn_symbol not in self.bn_t or len(m.hl_t) < 2:
            return 0.0
        g = gap_bp(np.array([t], np.int64), np.fromiter(m.hl_t, np.int64), np.fromiter(m.hl_mid, float),
                   np.fromiter(self.bn_t[m.bn_symbol], np.int64), np.fromiter(self.bn_mid[m.bn_symbol], float),
                   m.engine.cfg.params.window_ms, self.pi_hl, self.pi_bn, m.engine.cfg.bn_stale_ms)
        return float(g[0])

    def _decide(self, m: Market, t: int) -> None:
        halt = (self.out / "HALT").exists()
        if halt and not m.engine.risk.halted:
            m.engine.risk.halt()
        elif not halt and m.engine.risk.halted:
            m.engine.risk.resume()
        m.engine.on_decision(t, m.seen, self._gap(m, t), advance=False)
        while m.done_fills < len(m.engine.fills):
            f = m.engine.fills[m.done_fills]
            m.pending.append({"coin": m.coin, "t": f[0], "side": "buy" if f[1] > 0 else "sell", "px": f[2], "qty": f[3],
                              "reason": f[4], "mid": f[5] * 0.5 * m.tick, "queue_at_join": None if f[6] == math.inf else f[6]})
            m.done_fills += 1

    def _markouts(self, m: Market, t_now: int) -> None:
        if not m.pending:
            return
        keep = []
        ts, mids = np.fromiter(m.hl_t, np.int64), np.fromiter(m.hl_mid, float)
        for f in m.pending:
            if t_now < f["t"] + max(MARKOUTS_S) * 1000:
                keep.append(f)
                continue
            s = 1.0 if f["side"] == "buy" else -1.0
            for h in MARKOUTS_S:
                j = int(np.searchsorted(ts, f["t"] + h * 1000, side="right")) - 1
                f[f"mo{h}_bp"] = None if j < 0 else round(s * (mids[j] - f["px"]) / f["px"] * 1e4, 4)
            self._write("fills.jsonl", f)
        m.pending = keep

    def _write(self, name: str, rec: dict) -> None:
        day = _utc_day(rec["t"])
        p = self.out / day / name
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(rec, allow_nan=False) + "\n")

    def summary(self) -> dict:
        out = {"execution_mode": EXECUTION_MODE, "live_order_capable": LIVE_ORDER_CAPABLE, "use_binance": self.use_binance,
               "params": {k: (None if isinstance(v, float) and not math.isfinite(v) else v) for k, v in vars(self.params).items()},
               "latency_ms": self.lat, "pi_hl_ms": self.pi_hl,
               "feed_delay_ms_median": float(np.median(self.delays)) if self.delays else None, "markets": {}}
        for c, m in self.markets.items():
            e = m.engine
            eq = e.equity()
            out["markets"][c] = {"fills": len(e.fills), "inventory": e.inv, "equity_usd": None if not math.isfinite(eq) else round(eq, 4),
                                 "fees_usd": round(e.fees, 4), "actions": e.n_actions, "rejects": e.n_rejects, "kills": e.n_kills,
                                 "halted": e.risk.halted}
        return out

    def write_summary(self) -> None:
        p = self.out / "summary.json"
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.summary(), indent=1, allow_nan=False), encoding="utf-8")
        os.replace(tmp, p)


def _utc_day(t_ms: int) -> str:
    import time
    return time.strftime("%Y-%m-%d", time.gmtime(t_ms / 1000))
