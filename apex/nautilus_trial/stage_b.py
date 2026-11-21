"""Stage B of the Nautilus trial: backtest parity. The weekend fade (cluster 62) in both engines, on the same bars, leg by leg.

python -m apex.nautilus_trial.stage_b run [--start 2026-01-01] [--end 2026-06-30] [--capital 100000]

Why the fade: it is the one stack_exec rule decided wholly from bars at fixed hours (stack_exec.fade_targets calls hl_xyz.fade_from_prices),
so any difference is the engine's, not the data's. The rule, as apex.hl_xyz.weekend_fade has it (H4 rows stamped with the bar's open):
the move from the price at Saturday 00:00 UTC to Sunday 20:00 on each xyz: market; markets with a 30-day median daily volume of $1m or more
on Friday and a move of 1 % or more are faded (side against the move), weighted 1/(30-day daily volatility at Friday), the whole book one
times capital, entered at the Sunday 20:00 price and closed at Monday 04:00.

The APEX side is weekend_fade itself, with its own leg breakdown (fade_legs, fee_bp, slip_bp, _held_funding) checked to add back to it. The
Nautilus side is WeekendFade below, a Strategy fed 4-hour and daily bars (stamped at their close, Nautilus's convention), with market orders
filled by Nautilus's matching engine at the bar close, and Nautilus's commission at the market's taker rate (fee_bp). Expected differences,
each reported apart, not hidden in one number:
  - slippage: APEX charges 3 x slip_bp (twice going in); Nautilus fills on bars at the close with none;
  - funding: APEX charges what the venue paid through the hold; Nautilus 1.231's backtest has no funding module (only FX rollover);
  - fees: APEX takes 2 x fee on the entry notional; Nautilus takes the fee on each fill's own notional, so the exit's differs by the move;
  - size: Nautilus rounds each quantity to the market's size increment;
  - hindsight: APEX's research enters a market only if its exit price exists; Nautilus cannot know, so a market whose data stops is held.
What is left after these ("unexplained") is the parity check: it should be zero to rounding.

Research only: a simulated venue, no network, no key, no order anywhere. Output: reports/nautilus_trial/stage_b_<UTC time>.json.
"""
from __future__ import annotations

import argparse
import json
import math
import time
from collections import defaultdict, deque
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from . import OUT, VENUE, require

HOUR = pd.Timedelta(hours=1)
CAPITAL = 100_000.0
PRECISION = 6                     # price and size decimals for the simulated markets (Hyperliquid prices have at most 5 significant figures)
WARMUP_DAYS = 45                  # daily bars before the first weekend, for the 30-day statistics
VOL_DAYS, VOL_MIN = 30, 10        # as hl_xyz: rolling(30, min_periods=10)


def nautilus_symbol(name: str) -> str:
    return f"{name}-USD-PERP"


# ------------------------------------------------------------------------------------------------ the strategy
def strategy_class():
    """Built on first use, so importing this module needs no Nautilus."""
    require()
    from nautilus_trader.config import StrategyConfig
    from nautilus_trader.model.currencies import USDC
    from nautilus_trader.model.data import BarType
    from nautilus_trader.model.enums import BarAggregation, OrderSide
    from nautilus_trader.model.identifiers import InstrumentId, Venue
    from nautilus_trader.trading.strategy import Strategy

    class WeekendFadeConfig(StrategyConfig, frozen=True):
        instrument_ids: tuple = ()
        min_move: float = 0.01
        min_usd: float = 1e6
        first_sunday: str = ""                 # weekends outside these are not traded (the bars before are the statistics' warm-up)
        last_sunday: str = ""

    class WeekendFade(Strategy):
        """cluster 62 from bars alone. A daily bar's close is Friday's when it closes on Saturday 00:00; the 4-hour bars closing at Saturday
        00:00, Sunday 20:00 and Monday 04:00 are the reference, the entry and the exit. The entry waits for every market's Sunday 20:00 bar
        (a time alert 1 ms later), since the weights are shared across markets."""

        def __init__(self, config: WeekendFadeConfig) -> None:
            super().__init__(config)
            self.closes: Dict[str, deque] = defaultdict(lambda: deque(maxlen=VOL_DAYS + 1))
            self.usd: Dict[str, deque] = defaultdict(lambda: deque(maxlen=VOL_DAYS))
            self.fri: Dict[Tuple[pd.Timestamp, str], Tuple[float, float]] = {}
            self.ref: Dict[Tuple[pd.Timestamp, str], float] = {}
            self.entry_px: Dict[Tuple[pd.Timestamp, str], float] = {}
            self.legs: Dict[pd.Timestamp, Dict[str, dict]] = {}
            self.equity_at: Dict[pd.Timestamp, float] = {}
            self.alerts: set = set()

        def on_start(self) -> None:
            for s in self.config.instrument_ids:
                self.subscribe_bars(BarType.from_str(f"{s}-4-HOUR-LAST-EXTERNAL"))
                self.subscribe_bars(BarType.from_str(f"{s}-1-DAY-LAST-EXTERNAL"))

        def on_bar(self, bar) -> None:
            iid = str(bar.bar_type.instrument_id)
            t = pd.Timestamp(bar.ts_event, tz="UTC").tz_localize(None)
            close = float(bar.close)
            if bar.bar_type.spec.aggregation == BarAggregation.DAY:
                self.closes[iid].append(close)
                self.usd[iid].append(float(bar.volume) * close)
                day = t - pd.Timedelta(days=1)
                if day.dayofweek == 4:
                    r = np.diff(np.log(np.array(self.closes[iid])))[-VOL_DAYS:]
                    u = np.array(self.usd[iid])
                    vol = float(np.std(r, ddof=1)) if len(r) >= VOL_MIN else float("nan")
                    med = float(np.median(u)) if len(u) >= VOL_MIN else float("nan")
                    self.fri[(day.normalize() + pd.Timedelta(days=2), iid)] = (vol, med)
                return
            opened = t - 4 * HOUR
            if opened.dayofweek == 4 and opened.hour == 20:
                self.ref[(opened.normalize() + pd.Timedelta(days=2), iid)] = close
            elif opened.dayofweek == 6 and opened.hour == 16:
                s = opened.normalize()
                self.entry_px[(s, iid)] = close
                if s not in self.alerts:
                    self.alerts.add(s)
                    self.clock.set_time_alert(f"fade-{s.date()}", (t + pd.Timedelta(milliseconds=1)).tz_localize("UTC"), self._enter)
            elif opened.dayofweek == 0 and opened.hour == 0:
                s = opened.normalize() - pd.Timedelta(days=1)
                if iid in self.legs.get(s, {}):
                    for p in self.cache.positions_open(instrument_id=bar.bar_type.instrument_id, strategy_id=self.id):
                        self.close_position(p)

        def _enter(self, event) -> None:
            s = pd.Timestamp(event.name.split("-", 1)[1])
            if (self.config.first_sunday and s < pd.Timestamp(self.config.first_sunday)) or (self.config.last_sunday and s > pd.Timestamp(self.config.last_sunday)):
                return
            go = {}
            for iid in self.config.instrument_ids:
                key = (s, iid)
                if key not in self.ref or key not in self.entry_px or key not in self.fri:
                    continue
                vol, med = self.fri[key]
                move = math.log(self.entry_px[key] / self.ref[key])
                if np.isfinite(vol) and vol > 0 and np.isfinite(med) and med >= self.config.min_usd and abs(move) >= self.config.min_move:
                    go[iid] = (move, vol)
            if not go:
                return
            inv = {k: 1.0 / v for k, (_, v) in go.items()}
            tot = sum(inv.values())
            equity = float(self.portfolio.account(Venue(VENUE)).balance_total(USDC).as_double())
            self.equity_at[s] = equity
            self.legs[s] = {}
            for iid, (move, _) in go.items():
                inst = self.cache.instrument(InstrumentId.from_str(iid))
                w = inv[iid] / tot
                qty = inst.make_qty(w * equity / self.entry_px[(s, iid)])
                if float(qty) <= 0:
                    continue
                side = OrderSide.SELL if move > 0 else OrderSide.BUY
                self.legs[s][iid] = {"side": -1.0 if move > 0 else 1.0, "w": w, "qty": float(qty)}
                self.submit_order(self.order_factory.market(inst.id, side, qty))

    return WeekendFade, WeekendFadeConfig


# ------------------------------------------------------------------------------------------------ the Nautilus engine
def _instrument(name: str, taker: float):
    from nautilus_trader.model.currencies import USDC
    from nautilus_trader.model.enums import CurrencyType
    from nautilus_trader.model.identifiers import InstrumentId, Symbol, Venue
    from nautilus_trader.model.instruments import CryptoPerpetual
    from nautilus_trader.model.objects import Currency, Price, Quantity
    base = name.split(":")[-1].upper()[:16]
    inc = "0." + "0" * (PRECISION - 1) + "1"
    fee = Decimal(str(round(taker, 10)))
    return CryptoPerpetual(instrument_id=InstrumentId(Symbol(nautilus_symbol(name)), Venue(VENUE)), raw_symbol=Symbol(name),
                           base_currency=Currency(base, PRECISION, 0, base, CurrencyType.CRYPTO), quote_currency=USDC, settlement_currency=USDC,
                           is_inverse=False, price_precision=PRECISION, price_increment=Price.from_str(inc), size_precision=PRECISION,
                           size_increment=Quantity.from_str(inc), max_quantity=None, min_quantity=None, max_notional=None, min_notional=None,
                           max_price=None, min_price=None, margin_init=Decimal("0.05"), margin_maint=Decimal("0.025"), maker_fee=fee, taker_fee=fee,
                           ts_event=0, ts_init=0)


def bars_for(d: Dict[str, object], names: List[str], start: pd.Timestamp, end: pd.Timestamp) -> Tuple[list, dict]:
    """4-hour bars from d["H4"] and daily bars from d["P"] with volume Q/P, stamped at their close, from WARMUP_DAYS before start."""
    from nautilus_trader.model.data import Bar, BarType
    from apex.hl_xyz import fee_bp
    fees = fee_bp(d["growth"], names)
    insts = {n: _instrument(n, float(fees[n]) * 1e-4) for n in names}
    lo, hi = start - pd.Timedelta(days=WARMUP_DAYS), end + pd.Timedelta(days=2)
    out = []
    for n, inst in insts.items():
        bt4 = BarType.from_str(f"{inst.id}-4-HOUR-LAST-EXTERNAL")
        bt1 = BarType.from_str(f"{inst.id}-1-DAY-LAST-EXTERNAL")
        h4 = d["H4"][n]
        h4 = h4[(h4.index >= lo) & (h4.index <= hi)].dropna()
        for t, c in h4.items():
            p, ts = inst.make_price(float(c)), int((t + 4 * HOUR).value)
            out.append(Bar(bt4, p, p, p, p, inst.make_qty(0.0), ts, ts))
        P, Q = d["P"][n], d["Q"][n].reindex(d["P"].index)
        ok = P.notna() & (P.index >= lo) & (P.index <= hi)
        for t in P.index[ok]:
            c, q = float(P[t]), float(Q[t]) if np.isfinite(Q[t]) else 0.0
            p, ts = inst.make_price(c), int((t + pd.Timedelta(days=1)).value)
            out.append(Bar(bt1, p, p, p, p, inst.make_qty(q / c), ts, ts))
    return out, insts


def nautilus_run(d: Dict[str, object], names: List[str], start: pd.Timestamp, end: pd.Timestamp, capital: float = CAPITAL) -> dict:
    require()
    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.config import LoggingConfig
    from nautilus_trader.model.currencies import USDC
    from nautilus_trader.model.enums import AccountType, OmsType
    from nautilus_trader.model.events import OrderFilled
    from nautilus_trader.model.identifiers import TraderId, Venue
    from nautilus_trader.model.objects import Money
    WeekendFade, WeekendFadeConfig = strategy_class()
    bars, insts = bars_for(d, names, start, end)
    eng = BacktestEngine(BacktestEngineConfig(trader_id=TraderId("APEXNTQ-001"), logging=LoggingConfig(log_level="ERROR")))
    eng.add_venue(Venue(VENUE), OmsType.NETTING, AccountType.MARGIN, [Money(capital, USDC)], base_currency=USDC, default_leverage=Decimal(5))
    for inst in insts.values():
        eng.add_instrument(inst)
    eng.add_data(bars)
    strat = WeekendFade(WeekendFadeConfig(instrument_ids=tuple(str(i.id) for i in insts.values()), first_sunday=str(start.date()), last_sunday=str(end.date())))
    eng.add_strategy(strat)
    t0 = time.time()
    eng.run()
    fills = []
    for o in eng.cache.orders():
        for e in o.events:
            if isinstance(e, OrderFilled):
                fills.append({"iid": str(o.instrument_id), "ts": pd.Timestamp(e.ts_event, tz="UTC").tz_localize(None), "side": 1.0 if o.side.name == "BUY" else -1.0,
                              "px": float(e.last_px), "qty": float(e.last_qty), "fee": float(e.commission.as_double()), "reduce": bool(o.is_reduce_only)})
    open_left = [str(p.instrument_id) for p in eng.cache.positions_open()]
    out = {"fills": fills, "legs": strat.legs, "equity_at": strat.equity_at, "open_at_end": open_left, "run_s": round(time.time() - t0, 2),
           "bars": len(bars)}
    eng.dispose()
    return out


# ------------------------------------------------------------------------------------------------ the APEX engine, leg by leg
def apex_weeks(d: Dict[str, object], start: pd.Timestamp, end: pd.Timestamp) -> Dict[pd.Timestamp, dict]:
    """weekend_fade's result per weekend, with its legs from APEX's own helpers, and whether the legs add back to it."""
    from apex import hl_xyz as x
    r, _ = x.weekend_fade(d)
    C, H = d["H4"], d["H"]
    fees = x.fee_bp(d["growth"], C.columns)
    out = {}
    for s in pd.date_range(start.normalize(), end, freq="W-SUN"):
        day = s + pd.Timedelta(days=1)
        if day not in r.index or r.loc[day] == 0.0 or (s + 24 * HOUR) not in C.index:
            continue
        legs = x.fade_legs(d, s)
        legs = legs[C.loc[s + 24 * HOUR, legs.index].notna()]                    # weekend_fade's own hindsight: entered only where the exit exists
        rows = {}
        for c, lg in legs.iterrows():
            e, xp = float(C.loc[s + 16 * HOUR, c]), float(C.loc[s + 24 * HOUR, c])
            fund = float(x._held_funding(H, s + 20 * HOUR, s + 28 * HOUR).get(c, 0.0)) if c in H.columns else 0.0
            rows[c] = {"side": float(lg["side"]), "w": float(lg["w"]), "entry": e, "exit": xp, "gross": float(lg["w"] * lg["side"] * (xp / e - 1)),
                       "fee": float(lg["w"] * 2 * fees[c] * 1e-4), "slip": float(lg["w"] * 3 * lg["slip"] * 1e-4), "funding": float(lg["w"] * lg["side"] * (0.0 if np.isnan(fund) else fund))}
        tot = {k: sum(v[k] for v in rows.values()) for k in ("gross", "fee", "slip", "funding")}
        out[s] = {"ret": float(r.loc[day]), "legs": rows, **tot, "legs_add_up": abs(tot["gross"] - tot["fee"] - tot["slip"] - tot["funding"] - float(r.loc[day])) < 1e-12}
    return out


# ------------------------------------------------------------------------------------------------ the comparison
def compare(d: Dict[str, object], start: str, end: str, capital: float = CAPITAL) -> dict:
    start_t, end_t = pd.Timestamp(start), pd.Timestamp(end)
    names = [c for c in d["H4"].columns if str(c).startswith("xyz:") and d["H4"][c].loc[start_t - pd.Timedelta(days=WARMUP_DAYS):end_t].notna().any()]
    ap = apex_weeks(d, start_t, end_t)
    nt = nautilus_run(d, names, start_t, end_t, capital)
    sym = {f"{nautilus_symbol(n)}.{VENUE}": n for n in names}
    fills = pd.DataFrame(nt["fills"])
    weeks, worst = [], {"entry_px": 0.0, "exit_px": 0.0, "weight": 0.0}
    for s in sorted(set(ap) | set(nt["legs"])):
        a, legs_n = ap.get(s), {sym[k]: v for k, v in nt["legs"].get(s, {}).items()}
        eq = nt["equity_at"].get(s, float("nan"))
        row = {"sunday": str(s.date()), "apex_legs": sorted(a["legs"]) if a else [], "nautilus_legs": sorted(legs_n)}
        row["same_legs"] = row["apex_legs"] == row["nautilus_legs"] and all(a["legs"][c]["side"] == legs_n[c]["side"] for c in legs_n) if a else not legs_n
        g = fills[(fills["ts"] >= s) & (fills["ts"] < s + pd.Timedelta(days=2))] if len(fills) else fills
        n_gross = n_fee = 0.0
        for iid, c in sym.items():
            f = g[g["iid"] == iid] if len(g) else g
            if not len(f):
                continue
            ent, ext = f[~f["reduce"]], f[f["reduce"]]
            qty = float(ent["qty"].sum())
            px_in = float((ent["px"] * ent["qty"]).sum() / qty) if qty else float("nan")
            px_out = float((ext["px"] * ext["qty"]).sum() / ext["qty"].sum()) if len(ext) else float("nan")
            side = float(ent["side"].iloc[0]) if len(ent) else 0.0
            n_gross += side * qty * (px_out - px_in) if len(ext) else 0.0
            n_fee += float(f["fee"].sum())
            if a and c in a["legs"]:
                al = a["legs"][c]
                worst["entry_px"] = max(worst["entry_px"], abs(px_in / al["entry"] - 1))
                if len(ext):
                    worst["exit_px"] = max(worst["exit_px"], abs(px_out / al["exit"] - 1))
                worst["weight"] = max(worst["weight"], abs(qty * px_in / eq - al["w"]))
        row.update({"apex_ret": a["ret"] if a else 0.0, "apex_gross": a["gross"] if a else 0.0, "apex_fee": a["fee"] if a else 0.0,
                    "apex_slip": a["slip"] if a else 0.0, "apex_funding": a["funding"] if a else 0.0, "apex_legs_add_up": a["legs_add_up"] if a else True,
                    "nautilus_ret": (n_gross - n_fee) / eq if np.isfinite(eq) else 0.0, "nautilus_gross": n_gross / eq if np.isfinite(eq) else 0.0,
                    "nautilus_fee": n_fee / eq if np.isfinite(eq) else 0.0})
        row["unexplained"] = row["apex_gross"] - row["nautilus_gross"]          # fees, slippage and funding are each reported above
        weeks.append(row)
    tot = {k: float(sum(w[k] for w in weeks)) for k in ("apex_ret", "nautilus_ret", "apex_gross", "nautilus_gross", "apex_fee", "nautilus_fee",
                                                       "apex_slip", "apex_funding", "unexplained")}
    return {"period": [start, end], "markets": len(names), "weekends": len(weeks), "weeks": weeks, "totals": tot,
            "max_rel_diff": worst, "all_same_legs": all(w["same_legs"] for w in weeks), "apex_legs_add_up": all(w["apex_legs_add_up"] for w in weeks),
            "open_at_end": nt["open_at_end"], "nautilus_run_s": nt["run_s"], "bars": nt["bars"],
            "differences": {"slippage": tot["apex_slip"], "funding": tot["apex_funding"], "fees": tot["apex_fee"] - tot["nautilus_fee"],
                            "unexplained_gross": tot["unexplained"]}}


def show(res: dict) -> None:
    t = res["totals"]
    print(f"weekend fade parity, {res['period'][0]} to {res['period'][1]}: {res['markets']} markets, {res['weekends']} weekends traded, "
          f"Nautilus ran {res['bars']} bars in {res['nautilus_run_s']} s", flush=True)
    print(f"  same legs and sides every weekend: {res['all_same_legs']}; APEX legs add back to weekend_fade: {res['apex_legs_add_up']}")
    print(f"  worst fill difference: entry {res['max_rel_diff']['entry_px']:.2e}, exit {res['max_rel_diff']['exit_px']:.2e} (relative); "
          f"worst weight difference {res['max_rel_diff']['weight']:.2e}")
    print(f"  sum of weekly returns: APEX {t['apex_ret']:+.4%} (gross {t['apex_gross']:+.4%}, fees {t['apex_fee']:.4%}, slippage {t['apex_slip']:.4%}, "
          f"funding {t['apex_funding']:+.4%}); Nautilus {t['nautilus_ret']:+.4%} (gross {t['nautilus_gross']:+.4%}, fees {t['nautilus_fee']:.4%})")
    print(f"  unexplained gross difference {t['unexplained']:+.2e}; positions open at the end {res['open_at_end']}", flush=True)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["run"])
    ap.add_argument("--start", default="2026-01-01")
    ap.add_argument("--end", default="2026-06-30")
    ap.add_argument("--capital", type=float, default=CAPITAL)
    a = ap.parse_args(argv)
    from apex import hl_xyz as x
    res = compare(x.load(pd.Timestamp(a.end) + pd.Timedelta(days=3)), a.start, a.end, a.capital)
    show(res)
    OUT.mkdir(parents=True, exist_ok=True)
    p = OUT / f"stage_b_{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}.json"
    p.write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    print(f"written to {p}", flush=True)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ImportError as e:                                   # the optional package is missing: say how to install it, exit 2
        print(str(e), flush=True)
        raise SystemExit(2)
