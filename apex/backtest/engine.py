"""Event-driven bar backtester.

Uses the same Alpha → Arbiter → RiskGovernor → ManagedTrade objects as live trading.

Timeline per bar i:
  open   : execute the entry decided at bar i-1's close (ask/bid + slippage)
  intra  : lifecycle resolves gaps → stop → TP ladder (conservative ordering)
  close  : swap on day roll, opposite-signal / thesis / structure exits at close,
           new entry decision (queued for bar i+1 open), equity mark-to-market
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

from ..alpha.base import LifecycleConfig
from ..core.types import SymbolSpec, TradeRecord
from ..risk.governor import RiskConfig, RiskGovernor
from ..trade.lifecycle import ManagedTrade, Fill


@dataclass
class BacktestResult:
    trades: List[TradeRecord]
    equity: pd.Series
    initial_equity: float
    spec: SymbolSpec
    rejections: Dict[str, int] = field(default_factory=dict)

    def trades_df(self) -> pd.DataFrame:
        return pd.DataFrame([t.to_dict() for t in self.trades])


def run_backtest(df: pd.DataFrame, signals: pd.DataFrame, lifecycles: Dict[str, LifecycleConfig], spec: SymbolSpec,
                 risk: RiskConfig | None = None, initial_equity: float = 10_000.0,
                 meta_prob: Optional[pd.Series] = None, ctx: Optional[pd.DataFrame] = None,
                 group: str = "") -> BacktestResult:
    risk = risk or RiskConfig()
    gov = RiskGovernor(risk, peak_equity=initial_equity)
    O = df["open"].to_numpy(float)
    H = df["high"].to_numpy(float)
    L = df["low"].to_numpy(float)
    C = df["close"].to_numpy(float)
    idx = df.index
    spread_col = df["spread_px"].to_numpy(float) if "spread_px" in df else None
    side_a = signals["side"].to_numpy(int)
    strength_a = signals["strength"].to_numpy(float)
    stop_a = signals["stop_dist"].to_numpy(float)
    tp_a = signals["tp_dist"].to_numpy(float)
    trail_a = signals["trail_dist"].to_numpy(float)
    inval_a = signals["invalidation"].to_numpy(float)
    mult_a = signals["size_mult"].to_numpy(float)
    strat_a = signals["strategy"].to_numpy(object) if "strategy" in signals else np.full(len(df), "alpha", dtype=object)
    prob_a = meta_prob.reindex(idx).to_numpy(float) if meta_prob is not None else None
    sess_a = ctx["session"].to_numpy(object) if ctx is not None and "session" in ctx else None
    reg_a = ctx["regime"].to_numpy(object) if ctx is not None and "regime" in ctx else None

    cash = initial_equity
    eq = np.empty(len(df))
    trades: List[TradeRecord] = []
    rejections: Dict[str, int] = {}
    tr: Optional[ManagedTrade] = None
    rec: Optional[TradeRecord] = None
    pending: Optional[int] = None
    last_day = None
    tid = 0
    exit_value = 0.0

    def realize(fills: List[Fill], i: int):
        nonlocal cash, tr, rec, exit_value
        for f in fills:
            px = f.price - tr.side * spec.slippage if f.market else f.price
            gross = tr.side * (px - tr.entry_price) * f.lots * spec.contract_size
            comm = spec.commission_per_lot * f.lots
            cash += gross - comm
            rec.pnl += gross - comm
            rec.costs += comm
            exit_value += px * f.lots
            rec.exit_reason = f.reason
        if tr.remaining <= 0:
            rec.exit_time = idx[i]
            rec.exit_price = exit_value / rec.lots
            rec.bars_held = tr.bars
            rec.r_multiple = rec.pnl / (tr.stop_dist * rec.lots * spec.contract_size)
            rec.mfe_r, rec.mae_r = tr.mfe_mae_r()
            trades.append(rec)
            gov.on_trade_closed(rec.pnl)
            gov.register_close(group, tr.side, tr.stop_dist * rec.lots * spec.contract_size)
            tr, rec = None, None

    def unrealized(i: int) -> float:
        if tr is None:
            return 0.0
        sp = spread_col[i] if spread_col is not None else spec.spread
        exit_px = C[i] if tr.side > 0 else C[i] + sp
        return tr.side * (exit_px - tr.entry_price) * tr.remaining * spec.contract_size

    for i in range(len(df)):
        sp = spread_col[i] if spread_col is not None else spec.spread
        # ---- open: execute queued entry
        if pending is not None and tr is None:
            j = pending
            pending = None
            equity_now = cash
            prob = prob_a[j] if prob_a is not None else None
            lc = lifecycles[strat_a[j]]
            payoff = tp_a[j] / stop_a[j] if stop_a[j] > 0 else 1.0
            dec = gov.size(spec, equity_now, stop_a[j], mult_a[j], prob, payoff, group, side_a[j])
            if dec.rejected:
                rejections[dec.reason] = rejections.get(dec.reason, 0) + 1
            else:
                s = side_a[j]
                entry = (O[i] + sp if s > 0 else O[i]) + s * spec.slippage
                tr = ManagedTrade(s, entry, dec.lots, stop_a[j], tp_a[j], trail_a[j], lc, spread=sp,
                                  invalidation=inval_a[j] if np.isfinite(inval_a[j]) else None, vol_step=spec.vol_step)
                tid += 1  # commission is a round-trip figure charged as lots are closed
                rec = TradeRecord(tid, spec.symbol, strat_a[j], s, idx[i], entry, dec.lots, tr.stop,
                                  meta_prob=None if prob is None or not np.isfinite(prob) else float(prob),
                                  session=sess_a[j] if sess_a is not None else "",
                                  regime=reg_a[j] if reg_a is not None else "")
                rec.tags["risk_amount"] = dec.risk_amount
                exit_value = 0.0
                gov.register_open(group, s, dec.risk_amount)
        # ---- intrabar
        if tr is not None:
            tr.spread = sp
            fills = tr.on_bar(O[i], H[i], L[i], C[i])
            if fills:
                realize(fills, i)
        # ---- swap on day roll
        day = idx[i].date()
        if tr is not None and last_day is not None and day != last_day:
            sw = (spec.swap_long if tr.side > 0 else spec.swap_short) * tr.remaining
            cash += sw
            rec.pnl += sw
            rec.costs -= sw
        last_day = day
        # ---- close: signal-driven management
        s = side_a[i]
        if tr is not None:
            reason = tr.on_signal(strength_a[i], s)
            if reason:
                ec = C[i] if tr.side > 0 else C[i] + sp
                owner = rec.strategy
                realize(tr.close_all(ec, reason), i)
                if reason == "opposite_signal" and lifecycles[owner].reverse_on_opposite and np.isfinite(stop_a[i]):
                    pending = i
        elif s != 0 and np.isfinite(stop_a[i]):
            pending = i
        gov.on_bar(idx[i], cash + unrealized(i))
        eq[i] = cash + unrealized(i)

    if tr is not None:  # mark open trade out at the last close
        ec = C[-1] if tr.side > 0 else C[-1] + spec.spread
        realize(tr.close_all(ec, "end_of_data"), len(df) - 1)
        eq[-1] = cash
    return BacktestResult(trades, pd.Series(eq, index=idx), initial_equity, spec, rejections)
