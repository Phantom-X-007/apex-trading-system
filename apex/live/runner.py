"""Live / paper runner.

Same Arbiter, RiskGovernor, ManagedTrade and MetaModel objects as the backtester. Per cycle:
  1. kill switch       → flatten everything and stop
  2. reconcile         → adopt orphan broker positions; detect broker-side stop-outs
  3. tick management   → lifecycle.on_tick(bid); partial closes; mirror ratcheted stop to broker
  4. on new closed bar → bar-close rules, signal, exits/reversals, sizing, entry with broker-side SL
  5. persist state + journal every decision (with its reason)

Operator control (apex.live.control): command inbox / local HTTP for pause, per-symbol and per-strategy
disable, flatten, kill, live risk edits, size multiplier and a 5-level circuit breaker. Open trades are
always managed; the controls gate and scale NEW entries only, except flatten/kill/level 5.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

from ..alpha.base import LifecycleConfig
from ..ensemble.arbiter import Arbiter
from ..execution.brokers import Broker
from ..features.context import build_context
from ..ml.meta import MetaModel, build_features
from ..risk.governor import RiskGovernor
from ..trade.lifecycle import ManagedTrade
from .control import Control


class Journal:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)

    def log(self, event: str, **kw):
        rec = {"ts": datetime.now(timezone.utc).isoformat(), "event": event, **kw}
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, default=str) + "\n")


@dataclass
class SymbolRunner:
    symbol: str
    timeframe: str
    arbiter: Arbiter
    lifecycles: Dict[str, LifecycleConfig]
    meta: Optional[MetaModel] = None
    group: str = ""
    window: int = 3000
    trade: Optional[ManagedTrade] = None
    ticket: Optional[int] = None
    owner: str = ""
    last_bar: Optional[str] = None
    entry_risk: float = 0.0
    broker_sl: float = 0.0

    def state(self) -> dict:
        return {"symbol": self.symbol, "ticket": self.ticket, "owner": self.owner, "last_bar": self.last_bar,
                "entry_risk": self.entry_risk, "broker_sl": self.broker_sl,
                "trade": self.trade.snapshot() if self.trade else None}

    def load(self, d: dict):
        self.ticket, self.owner, self.last_bar = d.get("ticket"), d.get("owner", ""), d.get("last_bar")
        self.entry_risk, self.broker_sl = d.get("entry_risk", 0.0), d.get("broker_sl", 0.0)
        if d.get("trade") and self.owner in self.lifecycles:
            self.trade = ManagedTrade.restore(d["trade"], self.lifecycles[self.owner])


class LiveRunner:
    def __init__(self, broker: Broker, runners: List[SymbolRunner], governor: RiskGovernor, state_dir: str = "state",
                 poll_seconds: float = 2.0, control: Optional[Control] = None):
        self.broker = broker
        self.runners = runners
        self.gov = governor
        self.dir = Path(state_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.journal = Journal(self.dir / "journal.jsonl")
        self.poll = poll_seconds
        self.kill_file = self.dir / "KILL"
        self.control = control or Control(self.dir, governor.cfg)
        self.control.actions.update({"flatten_all": self._op_flatten_all, "flatten_symbol": self._op_flatten_symbol,
                                     "kill": self._op_kill})
        self._stop_reason: Optional[str] = None
        self.halted = self.control.state.level >= 5
        for r in runners:
            p = self.dir / f"{r.symbol}.json"
            if p.exists():
                r.load(json.loads(p.read_text()))
                self.journal.log("state_restored", symbol=r.symbol, ticket=r.ticket, owner=r.owner)

    # ------------------------------------------------------------------ helpers
    def _save(self, r: SymbolRunner):
        from ..fsutil import replace_retry
        tmp = self.dir / f"{r.symbol}.json.tmp"
        tmp.write_text(json.dumps(r.state(), default=str))
        replace_retry(tmp, self.dir / f"{r.symbol}.json")

    def _close(self, r: SymbolRunner, lots: float, reason: str):
        res = self.broker.close(r.symbol, r.ticket, lots)
        self.journal.log("close", symbol=r.symbol, ticket=r.ticket, lots=lots, reason=reason, ok=res.ok,
                         price=res.price, error=res.error)
        return res

    def _finish(self, r: SymbolRunner, reason: str):
        eq = self.broker.equity()
        self.gov.register_close(r.group, r.trade.side if r.trade else 0, r.entry_risk)
        self.journal.log("trade_closed", symbol=r.symbol, reason=reason, equity=eq, owner=r.owner)
        r.trade, r.ticket, r.owner, r.entry_risk, r.broker_sl = None, None, "", 0.0, 0.0

    def flatten_all(self, reason: str):
        for r in self.runners:
            for res in self.broker.close_all(r.symbol):
                self.journal.log("flatten", symbol=r.symbol, reason=reason, ok=res.ok, error=res.error)
            if r.trade:
                self._finish(r, reason)
            self._save(r)

    # ------------------------------------------------------------------ operator actions
    def _op_flatten_all(self, reason: str) -> str:
        self.flatten_all(reason)
        return "flattened all"

    def _op_flatten_symbol(self, symbol: str, reason: str) -> str:
        r = next((x for x in self.runners if x.symbol == symbol), None)
        if r is None:
            raise KeyError(f"unknown symbol {symbol}")
        for res in self.broker.close_all(symbol):
            self.journal.log("flatten", symbol=symbol, reason=reason, ok=res.ok, error=res.error)
        if r.trade:
            self._finish(r, reason)
        self._save(r)
        return f"flattened {symbol}"

    def _op_kill(self, reason: str) -> str:
        self.flatten_all(reason)
        self._stop_reason = reason
        return "killed"

    def status(self) -> dict:
        return {"equity": self.broker.equity(), "halted": self.halted, "peak_equity": self.gov.peak_equity,
                "positions": {r.symbol: r.state() for r in self.runners}}

    # ------------------------------------------------------------------ one cycle
    def step(self, r: SymbolRunner):
        b = self.broker
        pos = b.positions(r.symbol)
        # ---- reconcile
        if r.trade and not pos:
            self.journal.log("broker_side_exit", symbol=r.symbol, ticket=r.ticket, stop=r.trade.stop)
            self.gov.on_trade_closed(-1.0 if r.trade.r_of(r.trade.stop) < 0 else 1.0)
            self._finish(r, "broker_stop")
        elif not r.trade and pos:
            p = pos[0]
            sl = p.sl
            bars = b.bars(r.symbol, r.timeframe, 200).iloc[:-1]
            atr = float((bars["high"] - bars["low"]).rolling(14).mean().iloc[-1])
            if not sl:
                sl = p.price - p.side * 2 * atr
                b.modify_sl(r.symbol, p.ticket, sl)
            lc = LifecycleConfig(tp_mults=[1.0], tp_fracs=[1.0], trail_after_tp=0)
            r.trade = ManagedTrade(p.side, p.price, p.lots, abs(p.price - sl), 3 * atr, 2 * atr, lc)
            r.lifecycles.setdefault("adopted", lc)
            r.ticket, r.owner, r.broker_sl = p.ticket, "adopted", sl
            self.journal.log("orphan_adopted", symbol=r.symbol, ticket=p.ticket, side=p.side, lots=p.lots, sl=sl)
        # ---- tick management
        if r.trade:
            bid, ask = b.quote(r.symbol)
            r.trade.spread = ask - bid
            for f in r.trade.on_tick(bid):
                self._close(r, f.lots, f.reason)
            if r.trade.remaining <= 0:
                self._finish(r, "lifecycle")
            elif abs(r.trade.stop - r.broker_sl) >= b.spec(r.symbol).tick_size:
                if b.modify_sl(r.symbol, r.ticket, r.trade.stop):
                    self.journal.log("sl_moved", symbol=r.symbol, sl=r.trade.stop, state=r.trade.state)
                    r.broker_sl = r.trade.stop
        # ---- bar close
        bars = b.bars(r.symbol, r.timeframe, r.window)
        closed = bars.iloc[:-1]
        if len(closed) < 500:
            return
        t = str(closed.index[-1])
        if t == r.last_bar:
            return
        r.last_bar = t
        c = float(closed["close"].iloc[-1])
        eq = b.equity()
        self.gov.on_bar(closed.index[-1], eq)
        lvl = self.control.update_circuit(eq, self.gov.peak_equity, self.gov.day_start_equity)
        if lvl is not None:
            self.journal.log("circuit_level", level=lvl, equity=eq, peak=self.gov.peak_equity)
            if lvl >= 5:
                self.flatten_all("circuit_level_5")
                self.halted = True
                return
        if r.trade:
            for f in r.trade.on_bar_close(c):
                self._close(r, f.lots, f.reason)
            if r.trade.remaining <= 0:
                self._finish(r, "bar_close_rule")
        ctx = build_context(closed)
        sig = r.arbiter.run(closed, ctx)
        last = sig.iloc[-1]
        side = int(last["side"])
        self.journal.log("bar", symbol=r.symbol, t=t, close=c, regime=ctx["regime"].iloc[-1], signal=side,
                         strategy=last["strategy"], equity=eq, in_trade=bool(r.trade))
        if r.trade:
            reason = r.trade.on_signal(float(last["strength"]), side)
            if reason:
                self._close(r, r.trade.remaining, reason)
                owner = r.owner
                self._finish(r, reason)
                if not (reason == "opposite_signal" and r.lifecycles.get(owner, LifecycleConfig()).reverse_on_opposite):
                    return
            else:
                return
        if side == 0 or not np.isfinite(last["stop_dist"]):
            return
        blocked = "halted" if self.halted else self.control.entry_allowed(r.symbol, str(last["strategy"]))
        if blocked:
            self.journal.log("entry_blocked", symbol=r.symbol, reason=blocked, signal=side, strategy=last["strategy"])
            return
        scale = self.control.size_scale()
        prob = None
        if r.meta is not None:
            ev = pd.DataFrame({"strategy": [last["strategy"]]}, index=[sig.index[-1]])
            prob = float(r.meta.predict(build_features(ev, sig, ctx)).iloc[0])
        spec = b.spec(r.symbol)
        dec = self.gov.size(spec, eq, float(last["stop_dist"]), float(last["size_mult"]) * scale, prob,
                            float(last["tp_dist"] / last["stop_dist"]), r.group, side)
        if dec.rejected:
            self.journal.log("entry_rejected", symbol=r.symbol, reason=dec.reason, prob=prob)
            return
        bid, ask = b.quote(r.symbol)
        ref = ask if side > 0 else bid
        sl = ref - side * float(last["stop_dist"])
        res = b.market_order(r.symbol, side, dec.lots, sl, comment=f"apex:{last['strategy']}")
        if not res.ok:
            self.journal.log("entry_failed", symbol=r.symbol, error=res.error)
            return
        inv = float(last["invalidation"]) if np.isfinite(last["invalidation"]) else None
        r.owner = str(last["strategy"])
        r.trade = ManagedTrade(side, res.price, res.lots, float(last["stop_dist"]), float(last["tp_dist"]),
                               float(last["trail_dist"]), r.lifecycles[r.owner], spread=ask - bid, invalidation=inv,
                               vol_step=spec.vol_step)
        r.ticket, r.entry_risk, r.broker_sl = res.ticket, dec.risk_amount, sl
        self.gov.register_open(r.group, side, dec.risk_amount)
        self.journal.log("entry", symbol=r.symbol, side=side, lots=res.lots, price=res.price, sl=sl, prob=prob,
                         strategy=r.owner, risk=dec.risk_amount, regime=ctx["regime"].iloc[-1])

    def run(self, max_cycles: Optional[int] = None, on_cycle=None):
        self.journal.log("start", broker=self.broker.name, symbols=[r.symbol for r in self.runners])
        n = 0
        while max_cycles is None or n < max_cycles:
            self.control.poll_inbox(self.journal)
            if self._stop_reason:
                self.journal.log("stopped", reason=self._stop_reason)
                return
            if self.control.state.level < 5:
                self.halted = False
            if self.kill_file.exists():
                self.flatten_all("kill_switch")
                self.journal.log("stopped", reason="kill_switch")
                return
            if self.gov.killed:
                self.flatten_all("dd_kill")
                self.journal.log("stopped", reason="dd_kill")
                return
            for r in self.runners:
                try:
                    self.step(r)
                except Exception as e:  # never die silently mid-position: journal and keep managing
                    self.journal.log("error", symbol=r.symbol, error=repr(e))
                self._save(r)
            n += 1
            if on_cycle is not None:
                if on_cycle() is False:
                    break
            else:
                time.sleep(self.poll)
