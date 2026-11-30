"""The registered gold_sar study (docs/pending/gold_sar_scalper.md). Research only: reads files, writes reports, never touches an order or an account.

  python -m apex.gold_sar.study build   --cell bnum_xauusdt --period dev     # rebuild the quote cache from the downloaded trades
  python -m apex.gold_sar.study scale                                        # k = sigma_inst / sigma_gold on development dates
  python -m apex.gold_sar.study dev     --cell bnum_xauusdt                  # 216 points, plateau, walk-forward, PBO, DSR, stresses, controls
  python -m apex.gold_sar.study holdout --cell bnum_xauusdt                  # opened once, only after a development pass
  python -m apex.gold_sar.study hl      --coin xyz:GOLD --kind fullrate      # descriptive venue check, after every holdout decision
  python -m apex.gold_sar.study bounce_check                                 # the trade-sign quote rebuild against HL's real book

Outputs go to reports/gold_sar/ (gitignored); docs/research/gold_sar/REPORT.md is written from them by `report`.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass, replace
from datetime import datetime, time as session_time, timedelta, timezone
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Unpack
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from apex.sessions.session_desk import SessionDeskValidationError, is_us_cash_session
from apex.strategies.hl_mm.study import Wave34StudyInputs, _wave34_study_cost_and_evidence
from apex.throne.strategies.breakout_strategy import (
    Wave34Number,
    _WAVE34_CONTEXT,
    _wave34_clock,
    _wave34_decimal,
    _wave34_direction,
    _wave34_intent,
    _wave34_regime,
    _wave34_result,
)

from . import controls, costs, engine, params, stats, ticks
from .fills import FillModel
from .params import SARParams

ROOT = Path(__file__).resolve().parents[2]
DATA = Path(os.environ.get("APEX_GOLD_SAR_DATA") or (ROOT / "data")) / "gold_sar"
REPORTS = ROOT / "reports" / "gold_sar"
HOLDOUT_START = "2026-07-01"
HL_COINS = ["xyz:GOLD", "PAXG", "xyz:SILVER", "xyz:PLATINUM", "xyz:CL", "xyz:NATGAS", "xyz:XYZ100", "xyz:SP500", "xyz:EUR", "xyz:JPY",
            "BTC", "ETH", "SOL", "HYPE"]
HOLDOUT_END = "2026-11-25"          # last full UTC day in the archives when downloaded: 2026-11-24
NOTIONAL = 40_000.0
MAX_TRADES = 4_000_000

WAVE33_INFRA_UPGRADED = True
WAVE34_RESURRECTION_UPGRADED = True
PAPER_SHADOW_ONLY = True
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE = False
live_order_capable = False


def _wave34_gold_sessions(at: datetime) -> list[str]:
    active = []
    for name, zone, open_hour in (("ASIA", "Asia/Tokyo", 9), ("LONDON", "Europe/London", 8)):
        local = at.astimezone(ZoneInfo(zone))
        if local.weekday() < 5 and session_time(open_hour) <= local.time() < session_time(17):
            active.append(name)
    if is_us_cash_session(at):
        active.append("NYSE")
    return active


def apply_wave33_infra_overlay(
    *, live: bool = False, reduce_only: bool = False, order_intent: str = "ENTRY",
    telemetry_ts_ms: int | None = None, now_ms: int | None = None, max_age_ms: int = 300_000,
    atr: Wave34Number | None = None, trail_anchor_price: Wave34Number | None = None,
    previous_stop_price: Wave34Number | None = None, side: int | None = None,
    btc_price: Wave34Number | None = None, btc_ma200: Wave34Number | None = None,
    r2_box_stress_bp: Wave34Number | None = None, local_funding_interval_hours: int | None = None,
    peer_funding_interval_hours: int | None = None,
    **inputs: Unpack[Wave34StudyInputs],
) -> dict[str, object]:
    """Evaluate a Gold/PAXG paper trial using price-unit ATR and bp maker costs.

    The trailing anchor is the most favorable observed price. A four-ATR
    stop can tighten the previous stop. Require one modeled cash session:
    Tokyo and London weekday windows or the holiday-aware NYSE calendar.
    H5 pauses within five minutes of settlement; H6 includes the peer clock
    when it differs. Supply observed funding intervals on a UTC midnight
    anchor. An unfunded leg uses zero hours.
    """
    strategy = "gold_sar.study"
    intent = _wave34_intent(live, reduce_only, order_intent)
    if intent not in {"ENTRY", "NORMAL"}:
        return _wave34_result(strategy, intent, promotion_eligible=False)
    vetoes = _wave34_clock(telemetry_ts_ms, now_ms, max_age_ms)
    regime = _wave34_regime(btc_price, btc_ma200, r2_box_stress_bp)
    atr_value = _wave34_decimal(atr, "atr", positive=True)
    anchor = _wave34_decimal(trail_anchor_price, "trail_anchor_price", positive=True)
    previous = _wave34_decimal(previous_stop_price, "previous_stop_price", positive=True)
    side = _wave34_direction(side, "side")
    cost, evidence = _wave34_study_cost_and_evidence(vetoes, vpin_limit=Decimal("0.80"), **inputs)
    intervals = (local_funding_interval_hours, peer_funding_interval_hours)
    for interval in intervals:
        if interval is not None and (type(interval) is not int or interval not in (0, 1, 2, 3, 4, 6, 8, 12, 24)):
            raise ValueError("funding_interval_hours must be zero or a positive integer divisor of 24")
    if None in (regime, atr_value, anchor, side, *intervals):
        vetoes.append("MISSING_GOLD_STUDY_TELEMETRY")

    active = []
    h5_window = False
    h6_mismatch = None not in intervals and intervals[0] != intervals[1]
    if now_ms is not None:
        at = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=now_ms)
        try:
            active = _wave34_gold_sessions(at)
        except (SessionDeskValidationError, OverflowError):
            vetoes.append("GOLD_SESSION_CALENDAR_UNAVAILABLE")
        for hours in intervals:
            if hours:
                period = hours * 3_600_000
                since = now_ms % period
                h5_window |= min(since, period - since) <= 5 * 60_000
    if not active:
        vetoes.append("GOLD_SESSION_CLOSED")
    if h5_window:
        vetoes.append("H5_H6_SETTLEMENT_WINDOW")

    stop = None
    if None not in (anchor, atr_value, side):
        with localcontext(_WAVE34_CONTEXT):
            stop = anchor - side * 4 * atr_value
            if previous is not None:
                stop = max(stop, previous) if side > 0 else min(stop, previous)
        if stop <= 0:
            vetoes.append("NONPOSITIVE_ATR_STOP")
    return _wave34_result(
        strategy, intent, vetoes, regime, **cost, **evidence,
        trailing_stop_price=str(stop) if stop is not None else None,
        regime_size_mult=str(regime) if regime is not None else None,
        active_sessions=active, h5_settlement_window=h5_window, h6_schedule_mismatch=h6_mismatch,
        promotion_eligible=not vetoes and not evidence["promotion_veto_reasons"],
    )


@dataclass(frozen=True)
class Cell:
    name: str
    kind: str                # binance | mt5 | hl
    market: str              # um | spot | mt5 server | hl kind
    symbol: str
    dev_start: str
    gold: bool
    venue: str
    dev_end: str = HOLDOUT_START
    pass_eligible: bool = True


CELLS: Dict[str, Cell] = {c.name: c for c in [
    Cell("mt5_icm_xauusd", "mt5", "ICMarketsSC-Demo", "XAUUSD", "2025-01-01", True, "icm_raw"),      # registered, unrun: no IC Markets login
    Cell("mt5_mqdemo_xauusd", "mt5", "MetaQuotes-Demo", "XAUUSD", "2025-01-01", True, "icm_raw"),     # addendum 1
    Cell("mt5_mqdemo_xagusd", "mt5", "MetaQuotes-Demo", "XAGUSD", "2025-01-01", False, "icm_raw"),    # addendum 3
    Cell("mt5_mqdemo_xptusd", "mt5", "MetaQuotes-Demo", "XPTUSD", "2025-01-01", False, "icm_raw"),
    Cell("mt5_mqdemo_eurusd", "mt5", "MetaQuotes-Demo", "EURUSD", "2025-01-01", False, "icm_raw"),
    Cell("mt5_mqdemo_gbpusd", "mt5", "MetaQuotes-Demo", "GBPUSD", "2025-01-01", False, "icm_raw"),
    Cell("mt5_mqdemo_us500", "mt5", "MetaQuotes-Demo", "US500", "2025-01-01", False, "cfd_index"),
    Cell("mt5_mqdemo_ustec", "mt5", "MetaQuotes-Demo", "USTEC", "2025-01-01", False, "cfd_index"),
    Cell("mt5_mqdemo_us30", "mt5", "MetaQuotes-Demo", "US30", "2025-01-01", False, "cfd_index"),
    Cell("bnum_xauusdt", "binance", "um", "XAUUSDT", "2025-12-18", True, "binance_um"),
    Cell("bnum_paxgusdt", "binance", "um", "PAXGUSDT", "2025-04-03", True, "binance_um"),
    Cell("bnspot_paxgusdt", "binance", "spot", "PAXGUSDT", "2024-07-01", True, "binance_spot"),
    Cell("bnum_xagusdt", "binance", "um", "XAGUSDT", "2026-01-14", False, "binance_um"),
    Cell("bnum_xptusdt", "binance", "um", "XPTUSDT", "2026-02-06", False, "binance_um"),
    Cell("bnum_clusdt", "binance", "um", "CLUSDT", "2026-04-08", False, "binance_um"),
    Cell("bnum_natgasusdt", "binance", "um", "NATGASUSDT", "2026-04-08", False, "binance_um"),
    Cell("bnum_qqqusdt", "binance", "um", "QQQUSDT", "2026-04-13", False, "binance_um"),
    Cell("bnum_spyusdt", "binance", "um", "SPYUSDT", "2026-04-13", False, "binance_um"),
    Cell("bnum_btcusdt", "binance", "um", "BTCUSDT", "2026-04-01", False, "binance_um"),
    Cell("bnum_ethusdt", "binance", "um", "ETHUSDT", "2026-04-01", False, "binance_um"),
    Cell("bnum_solusdt", "binance", "um", "SOLUSDT", "2026-04-01", False, "binance_um"),
    Cell("bnum_hypeusdt", "binance", "um", "HYPEUSDT", "2026-04-01", False, "binance_um"),
    # descriptive what-if, not a pass cell: Binance's gold tape with the ECN's commission (no ECN ticks were reachable)
    Cell("whatif_xauusdt_ecn_fee", "binance", "um", "XAUUSDT", "2025-12-18", True, "icm_raw", pass_eligible=False),
]}


# ----------------------------------------------------------------------------------------------------------- data
def quotes_dir(cell: Cell, period: str) -> Path:
    src = cell.name if cell.kind != "binance" else f"{cell.market}_{cell.symbol}"
    return DATA / "quotes" / src / period


def period_bounds(cell: Cell, period: str) -> Tuple[pd.Timestamp, pd.Timestamp]:
    if period == "dev":
        return pd.Timestamp(cell.dev_start), pd.Timestamp(cell.dev_end)
    if period == "holdout":
        return pd.Timestamp(HOLDOUT_START), pd.Timestamp(HOLDOUT_END)
    raise ValueError(period)


def build(cell: Cell, period: str, log=print) -> ticks.Ticks:
    """Trades -> quote ticks for one period, cached under data/gold_sar/quotes/. The holdout is built only by `holdout` after the opening is recorded."""
    out = quotes_dir(cell, period)
    if (out / "meta.json").exists():
        return ticks.Ticks.load(out)
    a, b = period_bounds(cell, period)
    t0 = time.time()
    if cell.kind == "binance":
        tr = ticks.load_binance_trades(DATA / "trades" / f"{cell.market}_{cell.symbol}", a, b)
        if not len(tr):
            raise FileNotFoundError(f"no trades for {cell.name} {period}")
        tk = ticks.quotes_from_trades(tr, source=f"binance_{cell.market}:{cell.symbol}")
        del tr
    elif cell.kind == "mt5":
        folder = DATA / "mt5" / f"{cell.market}_{cell.symbol}"
        parts = [pd.read_parquet(f) for f in ticks.month_files(folder, a, b)]
        if not parts:
            raise FileNotFoundError(f"no MT5 ticks for {cell.name} {period}")
        df = pd.concat(parts, ignore_index=True)
        df["t_ms"] = ticks.server_to_utc_ms(df.server_ms.to_numpy(np.int64), ticks.SERVER_CLOCKS.get(cell.market, "ny7"))   # measured clock rule
        df = df.sort_values("t_ms", kind="stable")
        df = df[(df.t_ms >= int(a.value // 10 ** 6)) & (df.t_ms < int(b.value // 10 ** 6))]
        sess = folder / "sessions.csv"
        if not sess.exists():
            raise FileNotFoundError(f"{sess}: dump the symbol's trade sessions with the EA first (mt5/README.md)")
        from . import mt5io
        keep = mt5io.trade_session_mask(df.server_ms.to_numpy(np.int64), mt5io.read_sessions(sess))
        log(f"{cell.name}: {int((~keep).sum()):,} of {len(df):,} ticks outside the symbol's trade sessions dropped")
        df = df[keep]
        spec = mt5_spec(cell)
        tk = ticks.quotes_from_bbo(df.t_ms.to_numpy(np.int64), df.bid.to_numpy(float), df.ask.to_numpy(float), tick=float(spec["trade_tick_size"]),
                                   source=f"mt5:{cell.market}:{cell.symbol}")
    else:
        raise ValueError(cell.kind)
    tk.save(out)
    log(f"built {cell.name} {period}: {len(tk):,} quote ticks, tick {tk.tick}, {time.time() - t0:.0f}s")
    return ticks.Ticks.load(out)


def mt5_spec(cell: Cell) -> Dict:
    return json.loads((DATA / "mt5" / f"{cell.market}_{cell.symbol}" / "symbol_spec.json").read_text())


def cell_cost(cell: Cell) -> costs.VenueCost:
    """Registered venue cost; for MT5 cells the $3.50-a-lot commission is per the symbol's own contract size (index CFDs: spread only)."""
    if cell.kind != "mt5":
        return costs.VENUES[cell.venue]
    spec = mt5_spec(cell)
    if cell.venue == "cfd_index":
        return costs.VenueCost("cfd_index", source="ECN index CFDs: no commission, spread only (addendum 3)")
    return costs.VenueCost("ecn_3.50_per_lot", per_unit_side=3.50 / float(spec["trade_contract_size"]),
                           source=f"$3.50 per lot per side, lot = {spec['trade_contract_size']} units")


def cell_qty(cell: Cell, tk: ticks.Ticks) -> float:
    if cell.gold:
        return 10.0
    if cell.kind == "mt5":
        spec = mt5_spec(cell)
        first_week = tk.window(int(tk.t[0]), int(tk.t[0]) + 7 * 86_400_000)
        px = float(np.median(0.5 * (first_week.bid + first_week.ask)))
        cs, step = float(spec["trade_contract_size"]), float(spec["volume_step"])
        lots = max(step, round(NOTIONAL / (px * cs) / step) * step)
        return float(lots * cs)
    first_week = tk.window(int(tk.t[0]), int(tk.t[0]) + 7 * 86_400_000)
    px = float(np.median(0.5 * (first_week.bid + first_week.ask)))
    q = NOTIONAL / px
    digits = 3 - int(math.floor(math.log10(q))) - 1
    return float(round(q, digits))


def scale_k(cell: Cell, log=print) -> float:
    """Registered scaling: sigma of 1-minute mid changes (median over development days), instrument over gold on the instrument's development dates."""
    if cell.gold:
        return 1.0
    path = REPORTS / "scale.json"
    cache = json.loads(path.read_text()) if path.exists() else {}
    if cell.name in cache:
        return float(cache[cell.name]["k"])
    tk = build(cell, "dev")
    gold = build(CELLS["mt5_mqdemo_xauusd" if cell.kind == "mt5" else "bnum_xauusdt"], "dev")      # addendum 3: same-feed gold for MT5
    a, b = period_bounds(cell, "dev")
    g = gold.window(int(a.value // 10 ** 6), int(b.value // 10 ** 6))
    s_i, s_g = ticks.minute_sigma(tk), ticks.minute_sigma(g)
    k = s_i / s_g
    cache[cell.name] = {"k": k, "sigma_inst": s_i, "sigma_gold": s_g, "tick": tk.tick, "dates": [str(a.date()), str(b.date())]}
    REPORTS.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cache, indent=1))
    log(f"scale {cell.name}: sigma {s_i:.6g} vs gold {s_g:.6g} -> k {k:.6g}")
    return k


# ----------------------------------------------------------------------------------------------------------- workers
_W: Dict[str, object] = {}


def _init_worker(folder: str):
    _W["tk"] = ticks.Ticks.load(Path(folder))


@dataclass
class Days:
    """Day lists for one cell and period (review findings 2, 8, 12). Workers return P&L on the dense calendar `cal` (every UTC day from the first to the
    last tick); a setting's daily series is that P&L folded onto its own list of trading days: a day with no quotes (a weekend on MT5, a Saturday close
    of a London+NY position) adds into the next listed day instead of being dropped.
      weekday_src: the source does not quote on Saturdays (MT5); its Sunday-evening open folds into Monday.
      list for a setting: weekdays if it trades London+NY or the source is weekday-only (annualised by sqrt 252), else every quoted day (sqrt 365)."""
    cal: np.ndarray
    all_days: np.ndarray
    wk: np.ndarray
    weekday_src: bool

    @staticmethod
    def of(t_ms: np.ndarray) -> "Days":
        d = stats.trading_days(t_ms)
        sat_share = float(((d + 3) % 7 == 5).mean()) if len(d) else 0.0
        return Days(np.arange(int(d[0]), int(d[-1]) + 1, dtype=np.int64), d, d[(d + 3) % 7 < 5], sat_share < 0.02)

    def keep(self, p: SARParams) -> Tuple[np.ndarray, float]:
        if p.sessions == "london_ny" or self.weekday_src:
            return self.wk, 252.0
        return self.all_days, 365.0

    def fold(self, dense: np.ndarray, keep: np.ndarray) -> np.ndarray:
        idx = np.clip(np.searchsorted(keep, self.cal, side="left"), 0, len(keep) - 1)
        out = np.zeros(len(keep))
        np.add.at(out, idx, np.asarray(dense, dtype=float))
        return out

    def series(self, dense: np.ndarray, p: SARParams, lo: Optional[int] = None, hi: Optional[int] = None) -> Tuple[pd.Series, float]:
        keep, ann = self.keep(p)
        s = pd.Series(self.fold(dense, keep), index=keep)
        if lo is not None:
            s = s[s.index >= lo]
        if hi is not None:
            s = s[s.index < hi]
        return s, ann


def _run_one(args) -> Dict:
    key, pvec, cal, want_trades = args
    tk = _W["tk"]
    if not want_trades:                                       # grid and stress runs: day totals straight from the kernel, on the dense calendar
        dd = engine.run_days(tk.t, tk.bid, tk.ask, tk.n1s, pvec, np.asarray(cal))
        return {"key": key, "daily": dd["net"].to_numpy(), "trades": int(dd["trades"].sum()), "net": float(dd["net"].sum()),
                "gross_mid": float(dd["gross_mid"].sum()), "fees": float(dd["fees"].sum()), "overflow": False}
    r = engine.run(tk.t, tk.bid, tk.ask, tk.n1s, pvec, max_trades=MAX_TRADES)
    if r.overflow:
        r = engine.run(tk.t, tk.bid, tk.ask, tk.n1s, pvec, max_trades=MAX_TRADES * 4)
    tr = r.trades
    d = stats.daily_pnl(tr, np.asarray(cal))
    return {"key": key, "daily": d.to_numpy(), "trades": len(tr), "net": float(tr["pnl"].sum()) if len(tr) else 0.0,
            "gross_mid": float(tr["pnl_mid"].sum()) if len(tr) else 0.0, "fees": float(tr["fees"].sum()) if len(tr) else 0.0,
            "overflow": r.overflow, "trade_frame": tr}


def _run_c3(args) -> Dict:
    key, pvec, cal, rule_trades, seed = args
    tr = controls.c3_trades(_W["tk"], pvec, rule_trades, seed)
    return {"key": key, "daily": stats.daily_pnl(tr, np.asarray(cal)).to_numpy(), "trades": len(tr), "net": float(tr["pnl"].sum()) if len(tr) else 0.0}


def _pool(folder: Path, workers: int) -> ProcessPoolExecutor:
    return ProcessPoolExecutor(max_workers=workers, initializer=_init_worker, initargs=(str(folder),))


# ----------------------------------------------------------------------------------------------------------- the study
def _neighbours(frame: pd.DataFrame, idx: int, k: int = 10) -> np.ndarray:
    """The same neighbourhood `plateau_select` scores (same distance, same argsort), so the bar grades what was chosen (review finding 9)."""
    X = frame.to_numpy(float)
    rng = X.max(axis=0) - X.min(axis=0)
    rng[rng == 0] = 1
    Xn = (X - X.min(axis=0)) / rng
    d = np.linalg.norm(Xn - Xn[idx], axis=1)
    return np.argsort(d)[:k]


def _sharpes(dense: List[np.ndarray], points: List[SARParams], days: Days, lo: Optional[int] = None, hi: Optional[int] = None) -> np.ndarray:
    out = np.zeros(len(points))
    for j, p in enumerate(points):
        s, ann = days.series(dense[j], p, lo, hi)
        out[j] = stats.sharpe(s, ann)
    return out


def _select(dense, points, frame, days: Days, lo=None, hi=None) -> int:
    from apex.validation.overfit import plateau_select
    return int(plateau_select(frame, pd.Series(_sharpes(dense, points, days, lo, hi)), k=10))


def n_trials(n_cells: int) -> int:
    from apex.trials import REGISTRY_TRIALS
    return int(REGISTRY_TRIALS) + 216 * n_cells


def _ann_empirical(s: pd.Series) -> float:
    """Periods a year of a mixed series (walk-forward folds may pick 7-day and weekday settings): days listed per calendar year."""
    if len(s) < 2:
        return 365.0
    span = float(s.index.max() - s.index.min() + 1)
    return 365.25 * len(s) / span


def run_dev(cell: Cell, workers: int = 16, log=print) -> Dict:
    tk = build(cell, "dev")
    folder = quotes_dir(cell, "dev")
    days = Days.of(tk.t)
    k = scale_k(cell, log)
    qty = cell_qty(cell, tk)
    fill = FillModel(tick=tk.tick)
    cost = cell_cost(cell)
    stops = 0.0
    if cell.kind == "mt5":
        spec = mt5_spec(cell)
        stops = float(spec["trade_stops_level"]) * float(spec["point"])
    base = SARParams(qty=qty, double_fill="hedging" if cell.kind == "mt5" else "netting")
    points = [replace(p.scaled(k, tk.tick) if k != 1.0 else p, stops_level=stops) for p in params.grid(base)]
    frame = params.grid_frame(params.grid(base))
    log(f"{cell.name}: {len(tk):,} ticks, {len(days.all_days)} quoted days (weekday source {days.weekday_src}), qty {qty}, k {k:.4g}, tick {tk.tick}, "
        f"venue {cost.name} ({cost.taker_bp} bp, {cost.per_unit_side}/unit)")
    t0 = time.time()
    jobs = [(j, p.vector(cost, fill), days.cal, False) for j, p in enumerate(points)]
    with _pool(folder, workers) as ex:
        res = sorted(ex.map(_run_one, jobs, chunksize=1), key=lambda r: r["key"])
    log(f"  grid done in {time.time() - t0:.0f}s")
    dense = [r["daily"] for r in res]
    sh = _sharpes(dense, points, days)
    grid_rows = []
    for j, (p, r) in enumerate(zip(points, res)):
        d, ann = days.series(dense[j], p)
        grid_rows.append({**{c: getattr(p, c) for c in ("init_stop", "trail_dist", "rev_gap", "trail_start", "trail_step", "max_spread")},
                          "trail_mode": p.trail_mode, "sessions": p.sessions, "sharpe": sh[j], "net": r["net"], "gross_mid": r["gross_mid"],
                          "fees": r["fees"], "trades": r["trades"], "max_dd": stats.max_drawdown(d), "overflow": r["overflow"]})
    grid_df = pd.DataFrame(grid_rows)
    sel = _select(dense, points, frame, days)
    nb = _neighbours(frame, sel)
    # purged walk-forward inside development: 4 expanding folds on calendar dates (the first 30 % of quoted days training only), a 1-day embargo
    main = days.wk if days.weekday_src else days.all_days
    nd = len(main)
    edges = np.linspace(int(0.3 * nd), nd, 5).astype(int)
    oos, wf = [], []
    for f in range(4):
        if edges[f + 1] <= edges[f]:
            continue
        t_lo = int(main[edges[f]])
        t_hi = int(main[edges[f + 1] - 1]) + 1
        s = _select(dense, points, frame, days, None, t_lo - 1)
        col, _ = days.series(dense[s], points[s], t_lo, t_hi)
        oos.append(col)
        wf.append({"fold": f, "train_to_day": t_lo - 1, "test_from_day": t_lo, "test_to_day": t_hi - 1, "chosen": int(s), "test_net": float(col.sum())})
    oos_s = pd.concat(oos) if oos else pd.Series(dtype=float)
    wf_sharpe = stats.sharpe(oos_s, _ann_empirical(oos_s))
    from apex.validation.overfit import pbo_cscv
    mat = np.column_stack([days.fold(x, days.wk) for x in dense])  # one weekday index for every column (review finding 12)
    try:
        pbo = pbo_cscv(mat, n_splits=16)
    except (np.linalg.LinAlgError, ValueError) as e:          # e.g. columns with no variance on a degenerate cell
        pbo = {"pbo": float("nan"), "error": str(e)}
    p_sel = points[sel]
    out = {"cell": asdict(cell), "k": k, "qty": qty, "tick": tk.tick, "n_ticks": len(tk), "days": int(len(days.all_days)), "weekday_source": days.weekday_src,
           "first_day": str(pd.Timestamp(int(days.all_days[0]) * 86_400_000, unit="ms").date()),
           "last_day": str(pd.Timestamp(int(days.all_days[-1]) * 86_400_000, unit="ms").date()),
           "venue": asdict(cost), "fill": asdict(fill), "grid": grid_df.to_dict(orient="list"), "selected": int(sel), "selected_params": asdict(p_sel),
           "neighbours": nb.tolist(), "neighbour_sharpes": sh[nb].tolist(), "walk_forward": wf, "wf_oos_sharpe": wf_sharpe, "pbo": pbo}
    _, ann_sel = days.series(dense[sel], p_sel)
    var_own = float(np.var(sh, ddof=1)) / ann_sel             # the grid's own cross-trial Sharpe variance, per period
    out["var_own_per_period"] = var_own
    out.update(_detail(cell, folder, tk, days, p_sel, cost, fill, workers, log, var_own=var_own))
    bar = {"sharpe_ge_0.75": out["base"]["sharpe"] >= 0.75, "neighbours_median_ge_0.5": float(np.median(sh[nb])) >= 0.5,
           "double_cost_pos": out["stress"]["double_cost"]["net"] > 0, "plus_one_tick_pos": out["stress"]["plus_one_tick"]["net"] > 0,
           "wf_oos_sharpe_gt_0": wf_sharpe > 0, "pbo_le_0.5": bool(pbo["pbo"] <= 0.5),
           "fill_latency_50ms_pos": out["stress"]["fill_latency_50ms"]["net"] > 0}                     # addendum 2
    out["dev_bar"] = bar
    out["dev_pass"] = bool(all(bar.values())) and cell.pass_eligible
    REPORTS.mkdir(parents=True, exist_ok=True)
    (REPORTS / f"{cell.name}_dev.json").write_text(json.dumps(out, indent=1, default=_js))
    log(f"  {cell.name}: selected #{sel} sharpe {sh[sel]:.2f} net {res[sel]['net']:.0f} | WF {wf_sharpe:.2f} | PBO {pbo['pbo']:.2f} | dev pass {out['dev_pass']}")
    return out


def _js(o):
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.floating,)):
        return float(o)
    if isinstance(o, np.ndarray):
        return o.tolist()
    if isinstance(o, (np.bool_,)):
        return bool(o)
    return str(o)


def _detail(cell: Cell, folder: Path, tk: ticks.Ticks, days: Days, p: SARParams, cost: costs.VenueCost, fill: FillModel, workers: int,
            log=print, var_own: Optional[float] = None) -> Dict:
    """The selected point: base run with trades, stresses, filter effects and the three controls, on the same ticks."""
    other_sess = replace(p, sessions="all" if p.sessions == "london_ny" else "london_ny")
    variants = {
        "base": (p, cost, fill),
        "double_cost": (p, cost.doubled(), fill.doubled()),
        "plus_one_tick": (p, cost, fill.plus_one_tick()),
        "latency_250ms": (replace(p, latency_ms=250), cost, fill),
        "fill_latency_1ms": (replace(p, fill_latency_ms=1), cost, fill),
        "fill_latency_10ms": (replace(p, fill_latency_ms=10), cost, fill),
        "fill_latency_50ms": (replace(p, fill_latency_ms=50), cost, fill),
        "fill_latency_250ms": (replace(p, fill_latency_ms=250), cost, fill),
        "gross_latency_50ms": (replace(p, fill_latency_ms=50), costs.VENUES["gross"], fill),
        "no_spread_filter": (replace(p, max_spread=1e9), cost, fill),
        "tight_spread_filter": (replace(p, max_spread=p.max_spread * 0.4), cost, fill),
        "other_session": (other_sess, cost, fill),
        "gross_no_fee": (p, costs.VENUES["gross"], fill),
        "c2_no_reversal": (controls.c2_params(p), cost, fill),
    }
    for s in range(controls.N_SEEDS):
        variants[f"c1_seed{s}"] = (controls.c1_params(p, controls.C_SEED + s), cost, fill)
    jobs = [(name, pp.vector(cc, ff), days.cal, name in ("base", "c2_no_reversal")) for name, (pp, cc, ff) in variants.items()]
    t0 = time.time()
    with _pool(folder, workers) as ex:
        res = {r["key"]: r for r in ex.map(_run_one, jobs, chunksize=1)}
        base_tr = res["base"]["trade_frame"]
        holds = base_tr[["hold_ms"]].copy()                 # C3 needs only the rule's trade count and holding times
        c3_jobs = [(f"c3_seed{s}", p.vector(cost, fill), days.cal, holds, controls.C_SEED + 100 + s) for s in range(controls.N_SEEDS)]
        for r in ex.map(_run_c3, c3_jobs, chunksize=1):
            res[r["key"]] = r
    log(f"  detail runs done in {time.time() - t0:.0f}s")
    sh_hours = stats.session_hours(tk.t, p.sessions)

    def summ(name, pp):
        d, ann = days.series(res[name]["daily"], pp)
        return {"net": res[name]["net"], "trades": res[name]["trades"], "sharpe": stats.sharpe(d, ann), "max_dd": stats.max_drawdown(d),
                "max_dd_pct_capital": stats.max_drawdown(d) / stats.CAPITAL}
    base_d, ann = days.series(res["base"]["daily"], p)
    from apex.hl_edge import FIRM_SR_SD
    firm_var = FIRM_SR_SD ** 2 / ann                          # per-period variance for this series' own annualisation (252 or 365)
    n_cells = sum(1 for c in CELLS.values() if c.pass_eligible)
    out = {"base": {**summ("base", p), **stats.trade_summary(base_tr, sh_hours), **stats.top_days(base_d),
                    "dsr_firm_var": stats.dsr(base_d, n_trials(n_cells), firm_var), "n_trials": n_trials(n_cells),
                    "session_hours": sh_hours, "ann": ann},
           "by_session": stats.by_session(base_tr).reset_index().to_dict(orient="list"),
           "by_month": stats.by_month(base_tr).reset_index().to_dict(orient="list"),
           "stress": {name: summ(name, variants[name][0]) for name in ("double_cost", "plus_one_tick", "latency_250ms", "no_spread_filter",
                                                                       "tight_spread_filter", "other_session", "gross_no_fee", "fill_latency_1ms",
                                                                       "fill_latency_10ms", "fill_latency_50ms", "fill_latency_250ms",
                                                                       "gross_latency_50ms")}}
    out["base_daily"] = {str(int(k)): float(v) for k, v in base_d.items()}   # the selected setting's daily P&L (combined book)
    out["base"]["dsr"] = out["base"]["dsr_firm_var"]
    if var_own is not None:                                   # the stricter of the firm's and the grid's own variance (registration)
        out["base"]["dsr_own_var"] = stats.dsr(base_d, n_trials(n_cells), var_own)
        out["base"]["dsr"] = min(out["base"]["dsr_own_var"], out["base"]["dsr_firm_var"])
    c1 = np.array([res[f"c1_seed{s}"]["net"] for s in range(controls.N_SEEDS)])
    c3 = np.array([res[f"c3_seed{s}"]["net"] for s in range(controls.N_SEEDS)])
    c2_d, _ = days.series(res["c2_no_reversal"]["daily"], p)
    c2_sd = controls.block_bootstrap_sd(c2_d)
    rule = res["base"]["net"]
    out["controls"] = {
        "c1_random_first_entry": {"mean": float(c1.mean()), "sd": float(c1.std(ddof=1)), "beats_by_2sd": bool(rule > c1.mean() + 2 * c1.std(ddof=1))},
        "c2_no_reversal": {"mean": res["c2_no_reversal"]["net"], "sd": c2_sd, "trades": res["c2_no_reversal"]["trades"],
                           "beats_by_2sd": bool(rule > res["c2_no_reversal"]["net"] + 2 * c2_sd)},
        "c3_time_matched_random": {"mean": float(c3.mean()), "sd": float(c3.std(ddof=1)),
                                   "trades_mean": float(np.mean([res[f"c3_seed{s}"]["trades"] for s in range(controls.N_SEEDS)])),
                                   "beats_by_2sd": bool(rule > c3.mean() + 2 * c3.std(ddof=1))},
    }
    if cell.kind == "mt5" and len(base_tr):
        spec = mt5_spec(cell)
        if int(spec.get("swap_mode", 0)) == 1:              # SYMBOL_SWAP_MODE_POINTS: points per lot per night
            per_lot = float(spec["trade_contract_size"])
            per_unit = lambda x: float(x) * float(spec["point"]) * float(spec.get("trade_tick_value", 1.0)) / float(spec["trade_tick_size"]) / per_lot \
                if float(spec.get("trade_tick_size", 0) or 0) > 0 else float(x) * float(spec["point"])
            trip = (int(spec.get("swap_rollover3days", 3)) - 1) % 7                     # MT5 0 = Sunday -> pandas 0 = Monday
            sw = costs.swap_cost(base_tr, per_unit(spec["swap_long"]), per_unit(spec["swap_short"]), triple_weekday=trip)
            out["base"]["swap_cost_total"] = float(sw.sum())
            out["base"]["net_after_swap"] = float(base_tr["pnl"].sum() - sw.sum())
    # hold-time share across funding settlements (perp venues: 00/08/16 UTC on Binance, every hour on HL)
    if len(base_tr):
        t0s, t1s = base_tr["t0"].to_numpy(np.int64), base_tr["t1"].to_numpy(np.int64)
        crosses8 = (t1s // (8 * 3_600_000)) > (t0s // (8 * 3_600_000))
        out["base"]["share_trades_across_8h_funding"] = float(crosses8.mean())
    # the December 2025 jump in MetaQuotes-Demo tick density: score the halves apart (inventory review)
    if cell.kind == "mt5":
        cut = int(pd.Timestamp("2025-12-01").value // 86_400_000_000_000)
        out["base"]["net_before_2025_12"] = float(base_d[base_d.index < cut].sum())
        out["base"]["net_from_2025_12"] = float(base_d[base_d.index >= cut].sum())
    return out


# ----------------------------------------------------------------------------------------------------------- holdout and HL
def run_holdout(cell: Cell, workers: int = 16, log=print) -> Dict:
    dev_path = REPORTS / f"{cell.name}_dev.json"
    if not dev_path.exists():
        raise SystemExit(f"{cell.name}: no development result; the holdout is not opened")
    dev = json.loads(dev_path.read_text())
    if not dev.get("dev_pass"):
        raise SystemExit(f"{cell.name}: failed the development bar; under the registration its holdout stays unopened")
    sel_file = ROOT / "docs" / "research" / "gold_sar" / "selection.json"
    if not sel_file.exists() or cell.name not in json.loads(sel_file.read_text()):
        raise SystemExit("commit docs/research/gold_sar/selection.json with this cell's frozen setting before opening its holdout")
    from apex.validation.holdout import open_once
    open_once(f"gold_sar:{cell.name}", ROOT / "reports" / "gold_sar_holdouts_opened.txt", __file__)
    tk = build(cell, "holdout")
    days = Days.of(tk.t)
    p = SARParams(**json.loads(sel_file.read_text())[cell.name]["params"])
    cost = cell_cost(cell)
    fill = FillModel(tick=tk.tick)
    out = {"cell": asdict(cell), "params": asdict(p), "days": int(len(days.all_days))}
    out.update(_detail(cell, quotes_dir(cell, "holdout"), tk, days, p, cost, fill, workers, log, var_own=dev.get("var_own_per_period")))
    (REPORTS / f"{cell.name}_holdout.json").write_text(json.dumps(out, indent=1, default=_js))
    return out


def run_hl(coin: str, kind: str, p: SARParams, label: str, workers: int = 8, log=print, tk: Optional[ticks.Ticks] = None,
           gold: Optional[ticks.Ticks] = None) -> Dict:
    """Descriptive only (registration): HL's recorded quotes with the frozen setting scaled by HL's own volatility against xyz:GOLD."""
    tk = tk if tk is not None else ticks.load_hl_bbo(coin, kind)
    if coin in ("xyz:GOLD", "PAXG"):
        k = 1.0
    else:
        g = gold if gold is not None else ticks.load_hl_bbo("xyz:GOLD", kind)
        k = ticks.minute_sigma(tk) / ticks.minute_sigma(g)
    mid0 = float(np.median(0.5 * (tk.bid[:5000] + tk.ask[:5000])))
    qty = 10.0 if coin in ("xyz:GOLD", "PAXG") else float(f"{NOTIONAL / mid0:.3g}")
    pp = replace(p.scaled(k, tk.tick) if k != 1.0 else p, qty=qty)
    venue = costs.venue_for_cell("hl_" + coin.replace(":", "_") if coin.startswith("xyz") else "hl_" + coin)
    if coin == "xyz:GOLD":
        venue = costs.VENUES["hl_hip3_standard"]
    fill = FillModel(tick=tk.tick)
    days = stats.trading_days(tk.t)
    variants = {"base": (pp, venue), "gross_no_fee": (pp, costs.VENUES["gross"]), "double_cost": (pp, venue.doubled()),
                "fill_latency_50ms": (replace(pp, fill_latency_ms=50), venue), "gross_latency_50ms": (replace(pp, fill_latency_ms=50), costs.VENUES["gross"])}
    res = {}
    for name, (q, c) in variants.items():
        ff = fill.doubled() if name == "double_cost" else fill
        r = engine.run(tk.t, tk.bid, tk.ask, tk.n1s, q.vector(c, ff), max_trades=MAX_TRADES)
        tr = r.trades
        d = stats.daily_pnl(tr, days)
        res[name] = {"net": float(tr["pnl"].sum()) if len(tr) else 0.0, "trades": len(tr), "sharpe": stats.sharpe(d, 365),
                     **({k2: v for k2, v in stats.trade_summary(tr, stats.session_hours(tk.t, q.sessions)).items()} if name == "base" else {})}
    out = {"coin": coin, "kind": kind, "label": label, "k": k, "qty": qty, "tick": tk.tick, "venue": asdict(venue), "days": int(len(days)),
           "first": str(pd.Timestamp(int(tk.t[0]), unit="ms")), "last": str(pd.Timestamp(int(tk.t[-1]), unit="ms")), "n_ticks": len(tk),
           "spread_median": float(np.median(tk.ask - tk.bid)), "params": asdict(pp), "results": res}
    REPORTS.mkdir(parents=True, exist_ok=True)
    (REPORTS / f"hl_{kind}_{coin.replace(':', '_')}_{label}.json").write_text(json.dumps(out, indent=1, default=_js))
    log(f"HL {coin} {kind} {label}: net {res['base']['net']:.0f} over {res['base']['trades']} trades; gross(no fee) {res['gross_no_fee']['net']:.0f}")
    return out


def bounce_check(coin: str = "xyz:GOLD", log=print) -> Dict:
    """Rebuild HL's quote from HL trades with the Binance method and compare it with HL's recorded book at each trade (registration: before use)."""
    tr = ticks.load_hl_trades(coin)
    bbo = ticks.load_hl_bbo(coin, "fullrate")
    lo, hi = int(bbo.t[0]), int(bbo.t[-1])
    tr = tr[(tr["time"] >= lo) & (tr["time"] <= hi)]
    # which side the HL `side` code means is read off the book itself: the code whose trades print nearer the ask is the buyer-taker code
    i = np.searchsorted(bbo.t, tr["time"].to_numpy(np.int64), side="right") - 1
    ok = i >= 0
    tr, i = tr[ok], i[ok]
    b, a = bbo.bid[i], bbo.ask[i]
    px = tr["px"].to_numpy(float)
    near_ask = np.abs(px - a) < np.abs(px - b)
    codes = tr["side"].astype(str).to_numpy()
    share = {c: float(near_ask[codes == c].mean()) for c in np.unique(codes)}
    buy_code = max(share, key=share.get)
    bm = codes != buy_code                                    # a seller-taker trade hit the bid: "buyer was maker"
    df = pd.DataFrame({"t_ms": tr["time"].to_numpy(np.int64), "px": px, "qty": tr["sz"].to_numpy(float), "bm": bm})
    rb, ra = ticks.bounce_quotes(df.t_ms.to_numpy(), df.px.to_numpy(), df.bm.to_numpy(), bbo.tick, 50, 1000)
    true_spr = a - b
    est_spr = ra - rb
    out = {"coin": coin, "trades": int(len(df)), "buy_code": buy_code, "near_ask_share_by_code": share,
           "true_spread_median": float(np.median(true_spr)), "est_spread_median": float(np.median(est_spr)),
           "true_spread_mean": float(np.mean(true_spr)), "est_spread_mean": float(np.mean(est_spr)),
           "bid_abs_err_median": float(np.median(np.abs(rb - b))), "ask_abs_err_median": float(np.median(np.abs(ra - a))),
           "bid_abs_err_p90": float(np.percentile(np.abs(rb - b), 90)), "ask_abs_err_p90": float(np.percentile(np.abs(ra - a), 90)),
           "tick": bbo.tick, "from": str(pd.Timestamp(lo, unit="ms")), "to": str(pd.Timestamp(hi, unit="ms"))}
    REPORTS.mkdir(parents=True, exist_ok=True)
    (REPORTS / f"bounce_check_{coin.replace(':', '_')}.json").write_text(json.dumps(out, indent=1, default=_js))
    log(json.dumps(out, indent=1, default=_js))
    return out


def diagnostics(log=print) -> Dict:
    """Engine bias on random walks, and the parity week on both feeds across fill latencies (development data). Written to reports/gold_sar/."""
    out = {"random_walk": [], "latency_week": []}
    rng = np.random.default_rng(42)
    n = 3_000_000
    t0 = int(pd.Timestamp("2026-01-05").value // 10 ** 6)
    t = t0 + np.cumsum(rng.integers(20, 200, n))
    for name, steps in {"gaussian": np.round(rng.normal(0, 0.02, n), 2), "plus_minus_one_tick": rng.choice([-0.01, 0.01], n)}.items():
        mid = 4000 + np.cumsum(steps)
        for spr in (0.0, 0.04):
            b, a = np.round(mid - spr / 2, 2), np.round(mid + spr / 2, 2)
            for lab, p in {"video default": SARParams(), "trail_start 0": SARParams(trail_start=0.0)}.items():
                tr = engine.run(t, b, a, np.ones(n), p.vector(costs.VENUES["gross"], FillModel.parity(0.01))).trades
                se = float(tr.pnl_mid.std() / math.sqrt(len(tr)) / 10)
                out["random_walk"].append({"walk": name, "spread": spr, "setting": lab, "trades": len(tr), "mid_per_trade_usd_oz": float(tr.pnl_mid.mean() / 10),
                                           "se": se, "after_spread_per_trade_usd_oz": float(tr.pnl_gross_px.mean() / 10)})
    par = DATA / "parity"
    if (par / "GoldSAR_ticks.csv").exists():
        from . import mt5io
        tk = pd.read_csv(par / "GoldSAR_ticks.csv")
        tk = tk[mt5io.trade_session_mask(tk.time_msc.to_numpy(np.int64), mt5io.read_sessions(par / "GoldSAR_sessions.csv"))]
        mt_t = ticks.server_to_utc_ms(tk.time_msc.to_numpy(np.int64), ticks.SERVER_CLOCKS["MetaQuotes-Demo"])
        o = np.argsort(mt_t, kind="stable")
        feeds = {"MetaQuotes-Demo XAUUSD": (mt_t[o], tk.bid.to_numpy(float)[o], tk.ask.to_numpy(float)[o], None, "hedging")}
        bq = quotes_dir(CELLS["bnum_xauusdt"], "dev")
        if (bq / "meta.json").exists():
            bn = ticks.Ticks.load(bq).window(int(mt_t.min()), int(mt_t.max()) + 1)
            feeds["Binance XAUUSDT"] = (bn.t, bn.bid, bn.ask, bn.n1s, "netting")
        for fname, (tt, bb, aa, nn, dbl) in feeds.items():
            nn = np.ones(len(tt)) if nn is None else nn
            for lat in (0, 1, 10, 50, 250):
                for lab, p in {"video default (0.30)": SARParams(), "0.50 stops": SARParams(init_stop=0.5, rev_sl=0.5, trail_dist=0.5)}.items():
                    p = replace(p, fill_latency_ms=lat, double_fill=dbl)
                    tr = engine.run(tt, bb, aa, nn, p.vector(costs.VENUES["gross"], FillModel.parity(0.01))).trades
                    out["latency_week"].append({"feed": fname, "setting": lab, "fill_latency_ms": lat, "trades": len(tr), "mid_to_mid": float(tr.pnl_mid.sum()),
                                                "after_spread": float(tr.pnl.sum())})
            dm = np.diff(0.5 * (aa + bb))
            dm = dm[dm != 0]
            out.setdefault("feed_autocorr_tick_changes", {})[fname] = float(np.corrcoef(dm[:-1], dm[1:])[0, 1])
    REPORTS.mkdir(parents=True, exist_ok=True)
    (REPORTS / "diagnostics.json").write_text(json.dumps(out, indent=1, default=_js))
    log(pd.DataFrame(out["random_walk"]).to_string())
    log(pd.DataFrame(out["latency_week"]).to_string())
    log(json.dumps(out.get("feed_autocorr_tick_changes", {})))
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="gold_sar registered study")
    ap.add_argument("cmd", choices=["build", "scale", "dev", "holdout", "hl", "bounce_check", "diagnostics"])
    ap.add_argument("--cell", action="append")
    ap.add_argument("--period", default="dev")
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--coin")
    ap.add_argument("--kind", default="fullrate")
    ap.add_argument("--label", default="gold_default", help="comma list: gold_default and/or cells from selection.json")
    a = ap.parse_args(argv)
    log = lambda s: print(s, flush=True)
    cells = [CELLS[c] for c in (a.cell or [])]
    if a.cmd == "build":
        for c in cells:
            build(c, a.period, log)
    elif a.cmd == "scale":
        for c in (cells or [c for c in CELLS.values() if not c.gold]):
            scale_k(c, log)
    elif a.cmd == "dev":
        for c in cells:
            run_dev(c, a.workers, log)
    elif a.cmd == "holdout":
        for c in cells:
            run_holdout(c, a.workers, log)
    elif a.cmd == "hl":
        sel = ROOT / "docs" / "research" / "gold_sar" / "selection.json"
        labels = (a.label or "gold_default").split(",")
        coins = (a.coin or ",".join(HL_COINS)).split(",")
        many = ticks.load_hl_bbo_many(sorted(set(coins) | {"xyz:GOLD"}), a.kind)
        for lab in labels:
            p = SARParams()
            if lab != "gold_default":
                p = SARParams(**json.loads(sel.read_text())[lab]["params"])
                p = replace(p, qty=10.0, stops_level=0.0, double_fill="netting")
            for c in coins:
                if c in many:
                    run_hl(c, a.kind, p, lab, log=log, tk=many[c], gold=many.get("xyz:GOLD"))
                else:
                    log(f"HL {c} {a.kind}: no quotes recorded")
    elif a.cmd == "diagnostics":
        diagnostics(log)
    elif a.cmd == "bounce_check":
        bounce_check(a.coin or "xyz:GOLD", log)
    return 0


if __name__ == "__main__":
    sys.exit(main())
