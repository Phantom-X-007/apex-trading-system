"""Stop-grid study: venues, streams, configuration grid, sweep, walk-forward, DSR/PBO, controls, tail risk.

PAPER / RESEARCH ONLY. Registered design (docs/pending/stopgrid_trial.md, docs/research/stopgrid/SPEC.md):
* Configuration grid (per stream): 9 steps (0.5/1/2/4/8/16 bp of the anchor; 0.5/1/2 x 1-minute sigma)
  x 3 ladder depths (19/10/5 levels) x 2 sizings (video doubling r=2; flat control r=1) x 9 exit variants,
  plus the random-anchor control (anchor jitter 0.9 step) on every 19-level doubling config = 567 configs.
* Statistics: Sharpe of daily P&L on the one-side ladder notional (annualised sqrt(365)); PSR/DSR
  (Bailey-Lopez de Prado, apex.fund.benchmark_certifier.compute_psr_dsr, firm sd 0.91, trials =
  REGISTRY_TRIALS + every configuration evaluated in this study); PBO by CSCV on the hourly P&L matrix
  (apex.validation.overfit.pbo_cscv); expanding-window walk-forward selection by trailing hourly Sharpe.
* Controls: flat sizing (r=1) with the same grid; random anchor (jitter); run-continuation probability of
  the price lattice (a martingale gives 0.5) as the mechanism check.
"""
from __future__ import annotations

import json
import math
import os
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple, Unpack

import numpy as np
import pandas as pd
from numba import njit

from apex.strategies.hl_mm.study import Wave34StudyInputs, _wave34_study_cost_and_evidence
from apex.strategies.stopgrid import (OPP_CANCEL, OPP_HEDGE, OPP_SAR, TP_BASKET, TP_POS, TP_TRAIL, CostModel,
                                      GridConfig, Stream, adverse_fill_window, bars_to_adverse_path, simulate,
                                      step_from_vol, summarize)
from apex.throne.strategies.breakout_strategy import (
    Wave34Number,
    _WAVE34_CONTEXT,
    _wave34_clock,
    _wave34_decimal,
    _wave34_intent,
    _wave34_result,
)

EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
live_order_capable = False
WAVE33_INFRA_UPGRADED = True
WAVE34_RESURRECTION_UPGRADED = True


def apply_wave33_infra_overlay(
    *, live: bool = False, reduce_only: bool = False, order_intent: str = "ENTRY",
    telemetry_ts_ms: int | None = None, now_ms: int | None = None, max_age_ms: int = 300_000,
    atr: Wave34Number | None = None, base_grid_spacing: Wave34Number | None = None,
    bocpd_changepoint_prob: Wave34Number | None = None,
    **inputs: Unpack[Wave34StudyInputs],
) -> dict[str, object]:
    """Evaluate a paper grid using quote-currency spacing max(base, 1.5 ATR).

    Pause new rungs at a BOCPD changepoint probability of 0.50 or higher.
    The gate requires gross maker edge to clear twice modeled round-trip cost.
    """
    strategy = "stopgrid.study"
    intent = _wave34_intent(live, reduce_only, order_intent)
    if intent not in {"ENTRY", "NORMAL"}:
        return _wave34_result(strategy, intent, promotion_eligible=False, nettable_flow_tag=None)
    vetoes = _wave34_clock(telemetry_ts_ms, now_ms, max_age_ms)
    atr_value = _wave34_decimal(atr, "atr", positive=True)
    base = _wave34_decimal(base_grid_spacing, "base_grid_spacing", positive=True)
    probability = _wave34_decimal(bocpd_changepoint_prob, "bocpd_changepoint_prob", maximum=1)
    cost, evidence = _wave34_study_cost_and_evidence(vetoes, vpin_limit=Decimal("0.80"), **inputs)
    if None in (atr_value, base, probability):
        vetoes.append("MISSING_STOPGRID_TELEMETRY")
    if probability is not None and probability >= Decimal("0.50"):
        vetoes.append("BOCPD_TREND_BREAK_PAUSE")
    spacing = None
    if atr_value is not None and base is not None:
        with localcontext(_WAVE34_CONTEXT):
            spacing = max(base, Decimal("1.5") * atr_value)
    return _wave34_result(
        strategy, intent, vetoes, **cost, **evidence,
        grid_spacing=str(spacing) if spacing is not None else None,
        nettable_flow_tag=None if vetoes else "CENTER_BOOK_NETTABLE",
        promotion_eligible=not vetoes and not evidence["promotion_veto_reasons"],
    )

# ------------------------------------------------------------------ venues (base costs; stress = x2 slippage)
# HL core perps base tier (GROUND_TRUTH 1.1); HIP-3 xyz growth mode with deployerFeeScale 1.0: 4.5 x 2 x 0.1 =
# 0.9 bp taker, 0.3 bp maker (HL fees docs + live meta(dex=xyz) 2026-11-26: XYZ100/SP500 growthMode enabled);
# Binance USD-M base tier 5/2 (venue_profiles, unverified); CFD broker: spread in points, no commission.
HL_FUND_H = 1.25e-5          # 0.00125 %/h floor (GROUND_TRUTH 1.1)
XYZ_FUND_H = 0.0548 / 8760   # typical resting xyz rate, annualised 5.48 % (GROUND_TRUTH 1.1)
BIN_FUND_8H = 1e-4           # 0.01 % / 8 h baseline

VENUES: Dict[str, CostModel] = {
    "hl_core": CostModel("hl_core", taker_bp=4.5, maker_bp=1.5, slip_bp=0.5, lat_ms=250, fill_delay_ms=100,
                         fund_interval_ms=3_600_000, fund_rate=HL_FUND_H),
    "hl_hip3": CostModel("hl_hip3_growth", taker_bp=0.9, maker_bp=0.3, slip_bp=0.5, lat_ms=250, fill_delay_ms=100,
                         fund_interval_ms=3_600_000, fund_rate=XYZ_FUND_H),
    "binance_um": CostModel("binance_um", taker_bp=5.0, maker_bp=2.0, slip_bp=0.5, lat_ms=150, fill_delay_ms=0,
                            fund_interval_ms=8 * 3_600_000, fund_rate=BIN_FUND_8H),
    "cfd": CostModel("cfd_ustec", taker_bp=0.0, maker_bp=0.0, comm_bp=0.0, slip_bp=0.1, lat_ms=300,
                     trig_on_quote=True, tick=0.01, fund_interval_ms=0, fund_rate=0.0),
}
CFD_REF_PX = 29_100.0        # USTEC level in the clip
CFD_SPREADS_PTS = (0.5, 1.0, 2.0)

STEPS_BP = (0.5, 1.0, 2.0, 4.0, 8.0, 16.0)
VOL_KS = (0.5, 1.0, 2.0)
LEVELS = (19, 10, 5)
RATIOS = (2.0, 1.0)
JITTER = 0.9

EXITS: Dict[str, Dict] = {
    "video": dict(tp_mode=TP_POS, tp_steps=2.0, opposite=OPP_HEDGE),
    "pos_maxloss": dict(tp_mode=TP_POS, tp_steps=2.0, opposite=OPP_HEDGE, max_loss_us=64.0),
    "pos_time10m": dict(tp_mode=TP_POS, tp_steps=2.0, opposite=OPP_HEDGE, cycle_s=600.0),
    "basket_hedge": dict(tp_mode=TP_BASKET, basket_tp_us=8.0, opposite=OPP_HEDGE, max_loss_us=64.0),
    "basket_cancel": dict(tp_mode=TP_BASKET, basket_tp_us=8.0, opposite=OPP_CANCEL, max_loss_us=64.0),
    "trail_cancel": dict(tp_mode=TP_TRAIL, trail_k=2.0, opposite=OPP_CANCEL),
    "trail_hedge": dict(tp_mode=TP_TRAIL, trail_k=2.0, opposite=OPP_HEDGE),
    "sar_trail": dict(tp_mode=TP_TRAIL, trail_k=2.0, opposite=OPP_SAR),
    "minute_reset": dict(tp_mode=TP_POS, tp_steps=2.0, opposite=OPP_HEDGE, minute_reset=True),
}


def cfg_name(exit_name: str, step: str, n: int, r: float, j: float) -> str:
    return f"{exit_name}|{step}|n{n}|r{r:g}|j{j:g}"


def build_configs() -> List[GridConfig]:
    out: List[GridConfig] = []
    steps = [(f"s{s:g}", s, 0.0) for s in STEPS_BP] + [(f"v{k:g}", 0.0, k) for k in VOL_KS]
    for ex, kw in EXITS.items():
        for sname, sbp, vk in steps:
            for n in LEVELS:
                for r in RATIOS:
                    out.append(GridConfig(name=cfg_name(ex, sname, n, r, 0.0), step_bp=sbp or 1.0, vol_k=vk,
                                          n_levels=n, ratio=r, **kw))
            out.append(GridConfig(name=cfg_name(ex, sname, 19, 2.0, JITTER), step_bp=sbp or 1.0, vol_k=vk,
                                  n_levels=19, ratio=2.0, anchor_jitter_steps=JITTER, **kw))
    return out


def build_bar_configs() -> List[GridConfig]:
    """Reduced set for the long-history 1-minute-bar fallback (bars cannot resolve sub-4 bp steps)."""
    out: List[GridConfig] = []
    steps = [(f"s{s:g}", s, 0.0) for s in (4.0, 8.0, 16.0)] + [(f"v{k:g}", 0.0, k) for k in (1.0, 2.0)]
    for ex in ("video", "pos_maxloss", "basket_cancel", "trail_cancel", "sar_trail"):
        for sname, sbp, vk in steps:
            for r in RATIOS:
                out.append(GridConfig(name=cfg_name(ex, sname, 19, r, 0.0), step_bp=sbp or 1.0, vol_k=vk,
                                      n_levels=19, ratio=r, **EXITS[ex]))
    return out


# ------------------------------------------------------------------ stream registry
HL_STREAMS = {  # name: (coin, venue, tick, max_gap_ms)
    "HL_BTC": ("BTC", "hl_core", 1.0, 120_000),
    "HL_ETH": ("ETH", "hl_core", 0.1, 120_000),
    "HL_HYPE": ("HYPE", "hl_core", 0.001, 120_000),
    "HL_SOL": ("SOL", "hl_core", 0.001, 300_000),
    "HL_XYZ100": ("xyz:XYZ100", "hl_hip3", 1.0, 900_000),
    "HL_SP500": ("xyz:SP500", "hl_hip3", 0.1, 900_000),
}
BIN_STREAMS = {  # name: (symbol, tick, extreme-days?)
    "BIN_BTC": ("BTCUSDT", 0.1, False),
    "BIN_ETH": ("ETHUSDT", 0.01, False),
    "BIN_BTC_X": ("BTCUSDT", 0.1, True),
    "BIN_ETH_X": ("ETHUSDT", 0.01, True),
}
BIN_CONTIG = ("2026-11-05", "2026-11-24")


def _stream_path(out: Path, name: str) -> Path:
    return out / "streams" / f"{name}.npz"


def build_streams(data: Path, out: Path) -> Dict[str, Dict]:
    """Materialise every stream once as .npz (ts, px, hs, brk) plus its venue/tick metadata."""
    from apex.strategies import stopgrid_data as D

    (out / "streams").mkdir(parents=True, exist_ok=True)
    reg: Dict[str, Dict] = {}
    hl_root = data / "stopgrid" / "hl"

    def save(name: str, st: Stream, venue: str, tick: float, extra: Optional[Dict] = None) -> None:
        np.savez(_stream_path(out, name), ts=st.ts, px=st.px, hs=st.hs, brk=st.brk)
        days = sorted(set((st.ts // 86_400_000).tolist()))
        reg[name] = {"venue": venue, "tick": tick, "fidelity": st.fidelity, "n": int(len(st)),
                     "n_breaks": int(st.brk.sum()), "first": int(st.ts[0]), "last": int(st.ts[-1]),
                     "n_days": len(days), "source": st.meta.get("source", ""), **(extra or {})}

    for name, (coin, venue, tick, gap) in HL_STREAMS.items():
        days = D.hl_days(hl_root, coin)
        st = D.hl_trade_stream(hl_root, coin, days, default_hs=tick / 2, max_gap_ms=gap)
        save(name, st, venue, tick, {"coin": coin, "days": days})
    # XYZ100 mid streams. Trade-implied mid (tick resolution, no bid-ask bounce): HIP-3 costs with a mark-like
    # trigger, and the CFD broker model (stops on ask/bid, CFD spread). The 1-second BBO mid is kept as a
    # lower-fidelity comparison (it cannot see intra-second whipsaws).
    days = D.hl_days(hl_root, "xyz:XYZ100")
    tm = D.hl_trade_mid_stream(hl_root, "xyz:XYZ100", days, default_hs=0.5, max_gap_ms=900_000)
    save("HL_XYZ100_TMID", tm, "hl_hip3", 1.0, {"coin": "xyz:XYZ100", "days": days})
    q = D.hl_quote_stream(hl_root, "xyz:XYZ100", days, max_gap_ms=900_000)
    for base, src, fid in (("CFD_XYZ100_TMID", tm, "tick_mid"), ("CFD1S_XYZ100", q, "quote_1s")):
        for sp in CFD_SPREADS_PTS:
            hs = src.px * (sp / 2.0) / CFD_REF_PX
            c = Stream.make(f"{base}_S{sp:g}", src.ts, src.px, hs, src.brk, fidelity=fid,
                            meta={"source": f"HL xyz:XYZ100 {fid} mid + CFD spread model"})
            save(f"{base}_S{sp:g}", c, "cfd", 0.01, {"spread_pts_at_29100": sp})
    b_root = data / "stopgrid" / "binance"
    for name, (sym, tick, extreme) in BIN_STREAMS.items():
        all_days = D.binance_days(b_root, sym)
        if extreme:
            days = [d for d in all_days if not (BIN_CONTIG[0] <= d <= BIN_CONTIG[1])]
        else:
            days = [d for d in all_days if BIN_CONTIG[0] <= d <= BIN_CONTIG[1]]
        st = D.binance_stream(b_root, sym, days, hs=tick / 2, max_gap_ms=120_000)
        save(name, st, "binance_um", tick, {"symbol": sym, "days": days})
    # bar fallback on the HL candle window + the tick tape restricted to the same window (fidelity check)
    c_root = data / "stopgrid" / "hl_candles"
    for name, (coin, venue, tick, gap) in HL_STREAMS.items():
        p = c_root / f"{D.safe_coin(coin)}_1m.parquet"
        if not p.exists():
            continue
        bars = pd.read_parquet(p)
        for order in ("adverse", "favorable"):
            ts, px = bars_path(bars.t.values, bars.o.values, bars.h.values, bars.l.values, bars.c.values,
                               res_bp=0.25, order=order)
            bst = Stream.make(f"BAR_{name}_{order}", ts, px, hs=tick / 2, fidelity="bar_1m", max_gap_ms=gap,
                              meta={"source": f"HL candleSnapshot 1m, {order} intrabar path"})
            save(f"BAR1M_{name}_{order}", bst, venue, tick, {"coin": coin, "order": order})
        tk = np.load(_stream_path(out, name))
        lo, hi = int(bars.t.min()), int(bars.t.max()) + 60_000
        m = (tk["ts"] >= lo) & (tk["ts"] < hi)
        wst = Stream.make(f"TICKWIN_{name}", tk["ts"][m], tk["px"][m], tk["hs"][m], tk["brk"][m], fidelity="tick")
        if len(wst):
            wst.brk[0] = False
            save(f"TICKWIN_{name}", wst, venue, tick, {"coin": coin, "window": [lo, hi]})
    (out / "streams" / "registry.json").write_text(json.dumps(reg, indent=1, default=str), encoding="utf-8")
    return reg


@njit(cache=True)
def _bar_path_kernel(t, o, h, l, c, res_bp, favorable, bar_ms):
    n = t.shape[0]
    cnt = 0
    for k in range(n):
        a = np.array([o[k], 0.0, 0.0, c[k]])
        up = c[k] >= o[k]
        if (up and not favorable) or ((not up) and favorable):
            a[1] = h[k]; a[2] = l[k]
        else:
            a[1] = l[k]; a[2] = h[k]
        cnt += 1
        for s in range(3):
            d = abs(a[s + 1] - a[s])
            res = max(res_bp * 1e-4 * a[s], 1e-12)
            m = int(math.ceil(d / res))
            if m < 1:
                m = 1
            if m > 400:
                m = 400
            cnt += m
    ts = np.zeros(cnt, np.int64)
    px = np.zeros(cnt)
    i = 0
    for k in range(n):
        a = np.array([o[k], 0.0, 0.0, c[k]])
        up = c[k] >= o[k]
        if (up and not favorable) or ((not up) and favorable):
            a[1] = h[k]; a[2] = l[k]
        else:
            a[1] = l[k]; a[2] = h[k]
        i0 = i
        px[i] = a[0]
        i += 1
        for s in range(3):
            d = abs(a[s + 1] - a[s])
            res = max(res_bp * 1e-4 * a[s], 1e-12)
            m = int(math.ceil(d / res))
            if m < 1:
                m = 1
            if m > 400:
                m = 400
            for u in range(1, m + 1):
                px[i] = a[s] + (a[s + 1] - a[s]) * u / m
                i += 1
        L = i - i0
        for u in range(L):
            ts[i0 + u] = t[k] + (u * (bar_ms - 1)) // max(L - 1, 1)
    return ts, px


def bars_path(t, o, h, l, c, res_bp: float = 0.25, order: str = "adverse", bar_ms: int = 60_000):
    """Numba version of stopgrid.bars_to_adverse_path; order='favorable' visits the extremes the other way
    round (shortest path through the bar) to bracket the bar-fidelity error from the optimistic side."""
    return _bar_path_kernel(np.asarray(t, np.int64), np.asarray(o, float), np.asarray(h, float),
                            np.asarray(l, float), np.asarray(c, float), float(res_bp), order == "favorable",
                            int(bar_ms))


# ------------------------------------------------------------------ run-continuation diagnostic
@njit(cache=True)
def _continuation(ts, px, brk, step_bp):
    """First-passage run continuation on a lattice of cell size step_bp (bp of each day's/segment's first
    price). From the last lattice level touched L, the next move is to L+size or L-size, whichever price
    reaches first (a jump across several levels is ONE move, landing on the last level crossed). Returns
    (#moves with a previous move, #moves in the same direction as the previous one). For a martingale the
    two neighbours are equidistant, so the continuation probability is exactly 0.5; a stop grid can only
    earn its costs back if it is materially above 0.5 at its step."""
    n = ts.shape[0]
    moves = 0
    cont = 0
    size = step_bp * 1e-4 * px[0]
    lvl = np.round(px[0] / size) * size
    last_dir = 0
    day = ts[0] // 86_400_000
    for i in range(n):
        d = ts[i] // 86_400_000
        if brk[i] or d != day:
            day = d
            size = step_bp * 1e-4 * px[i]
            lvl = np.round(px[i] / size) * size
            last_dir = 0
            continue
        p = px[i]
        dr = 0
        if p >= lvl + size:
            k = np.floor((p - lvl) / size)
            lvl = lvl + k * size
            dr = 1
        elif p <= lvl - size:
            k = np.floor((lvl - p) / size)
            lvl = lvl - k * size
            dr = -1
        if dr != 0:
            if last_dir != 0:
                moves += 1
                if dr == last_dir:
                    cont += 1
            last_dir = dr
    return moves, cont


def continuation_table(stream_npz: Dict[str, np.ndarray], steps=(0.25, 0.5, 1, 2, 4, 8, 16)) -> List[Dict]:
    rows = []
    for s in steps:
        mv, ct = _continuation(stream_npz["ts"], stream_npz["px"], stream_npz["brk"], float(s))
        p = ct / mv if mv else float("nan")
        se = math.sqrt(p * (1 - p) / mv) if mv else float("nan")
        rows.append({"step_bp": s, "moves": int(mv), "p_continue": p, "se": se,
                     "z_vs_half": (p - 0.5) / se if mv and se > 0 else float("nan")})
    return rows


# ------------------------------------------------------------------ sweep workers
_CACHE: Dict[str, Tuple] = {}
HEAVY_PREFIX = ("BIN_",)  # ~20-37M events: fewer workers so the per-worker caches fit in memory


def _load(out: str, name: str):
    if name not in _CACHE:
        _CACHE.clear()  # one stream per worker at a time
        z = np.load(_stream_path(Path(out), name))
        st = Stream.make(name, z["ts"], z["px"], z["hs"], z["brk"])
        t0 = int(st.ts[0] // 86_400_000 * 86_400_000)
        hb = np.unique((st.ts - t0) // 3_600_000)
        _CACHE[name] = (st, {"hours": hb, "days": np.unique(hb // 24)})
    return _CACHE[name]


def _active(cache: Dict, n_hours: int) -> Tuple[np.ndarray, np.ndarray]:
    hmask = np.zeros(n_hours, bool)
    hmask[cache["hours"][cache["hours"] < n_hours]] = True
    nd = int(math.ceil(n_hours / 24))
    dmask = np.zeros(nd, bool)
    dmask[cache["days"][cache["days"] < nd]] = True
    return hmask, dmask


def _run_batch(args) -> str:
    out, name, venue, tick, cfgs, cost_over, dst = args
    if Path(dst).exists():
        return dst
    st, cache = _load(out, name)
    cost = replace(VENUES[venue], tick=tick, **(cost_over or {}))
    fkey = ("fill", cost.fill_delay_ms)
    if fkey not in cache:
        cache[fkey] = adverse_fill_window(st.ts, st.px, cost.fill_delay_ms)
    fw = cache[fkey]
    rows = []
    for cfg in cfgs:
        sb = None
        if cfg.vol_k > 0:
            key = ("vol", cfg.vol_k)
            if key not in cache:
                for k in [k for k in cache if isinstance(k, tuple) and k[0] == "vol"]:
                    del cache[k]  # keep one vol-step array per worker
                cache[key] = step_from_vol(st.ts, st.px, cfg.vol_k)
            sb = cache[key]
        r = simulate(st, cfg, cost, step_bp_at=sb, fill_window=fw, max_cycles=int(min(len(st) // 2 + 2, 1_000_000)))
        s = summarize(r)
        hp = r.hourly_pnl()
        dp = r.daily_pnl()
        hmask, dmask = _active(cache, len(hp))
        cyc = r.cycles["pnl"]
        s.update({"stream": name, "venue": venue, "cfg": cfg.name, "exit": cfg.name.split("|")[0],
                  "step": cfg.name.split("|")[1], "levels": cfg.n_levels, "ratio": cfg.ratio,
                  "jitter": cfg.anchor_jitter_steps, "hour_t0": r.hour_t0,
                  "hourly": hp[hmask].astype(np.float64).tolist(), "daily": dp[dmask].astype(np.float64).tolist(),
                  "cyc_reason_counts": json.dumps({int(k): int(v) for k, v in
                                                   zip(*np.unique(r.cycles["reason"], return_counts=True))}),
                  "cyc_q": np.quantile(cyc, [0.001, 0.01, 0.05, 0.25, 0.5, 0.75, 0.95, 0.99, 0.999]).tolist()
                  if len(cyc) else []})
        rows.append(s)
    tmp = Path(dst).with_suffix(".tmp")
    pd.DataFrame(rows).to_parquet(tmp, index=False)
    tmp.replace(dst)
    return dst


def run_sweep(data: Path, out: Path, workers: int = 16, only: Optional[Sequence[str]] = None,
              cost_tag: str = "base", cost_over: Optional[Dict] = None, heavy_workers: int = 3,
              batch: int = 24, subset: Optional[str] = None) -> pd.DataFrame:
    """Every (stream, config) once; each batch of configs is written as soon as it finishes and is skipped
    on a rerun (resume after a crash). Heavy (Binance) streams run last with fewer workers."""
    out.mkdir(parents=True, exist_ok=True)
    reg_p = out / "streams" / "registry.json"
    if not reg_p.exists():
        t = time.time()
        build_streams(data, out)
        print(f"streams built in {time.time() - t:.0f}s", flush=True)
    reg = json.loads(reg_p.read_text(encoding="utf-8"))
    cfgs = sorted(build_configs(), key=lambda c: (c.vol_k, c.step_bp, c.name))  # batches share one step array
    if subset == "n19j0":
        cfgs = [c for c in cfgs if c.n_levels == 19 and c.anchor_jitter_steps == 0]
    bdir = out / "batches" / cost_tag
    bdir.mkdir(parents=True, exist_ok=True)
    light, heavy = [], []
    for name, meta in reg.items():
        if only and name not in only:
            continue
        if subset and name.startswith(("BAR1M_", "TICKWIN_", "CFD1S_")):
            continue
        sub = cfgs if not name.startswith(("BAR1M_", "TICKWIN_")) else [
            c for c in cfgs if c.n_levels == 19 and c.anchor_jitter_steps == 0]
        for i in range(0, len(sub), batch):
            job = (str(out), name, meta["venue"], float(meta["tick"]), sub[i:i + batch], cost_over,
                   str(bdir / f"{name}__{i // batch:03d}.parquet"))
            (heavy if name.startswith(HEAVY_PREFIX) else light).append(job)
    print(f"{len(light)} light + {len(heavy)} heavy batches, {len(cfgs)} configs", flush=True)
    t = time.time()
    for jobs, nw in ((light, workers), (heavy, heavy_workers)):
        todo = [j for j in jobs if not Path(j[-1]).exists()]
        with ProcessPoolExecutor(max_workers=nw) as ex:
            for k, _ in enumerate(ex.map(_run_batch, todo, chunksize=1)):
                if (k + 1) % 25 == 0:
                    print(f"  {k + 1}/{len(todo)} batches (workers={nw}) {time.time() - t:.0f}s", flush=True)
    files = sorted(bdir.glob("*.parquet"))
    keep = {Path(j[-1]).name for j in light + heavy}
    df = pd.concat([pd.read_parquet(f) for f in files if f.name in keep], ignore_index=True)
    df.to_parquet(out / f"sweep_{cost_tag}.parquet", index=False)
    print(f"sweep {cost_tag}: {len(df)} rows in {time.time() - t:.0f}s", flush=True)
    return df


# ------------------------------------------------------------------ long-history bar fallback (Binance 1m)
def _m1_job(args) -> List[Dict]:
    root, coin, month, cfgs, order = args
    from apex.strategies.stopgrid_data import load_m1_bars

    start = pd.Timestamp(month)
    end = start + pd.offsets.MonthBegin(1)
    bars = load_m1_bars(coin, str(start), str(end), Path(root))
    if len(bars) < 100:
        return []
    ts, px = bars_path(bars.t.values, bars.o.values, bars.h.values, bars.l.values, bars.c.values,
                       res_bp=1.0, order=order)
    tick = {"BTC": 0.1, "ETH": 0.01, "SOL": 0.001}.get(coin, 0.01)
    st = Stream.make(f"M1_{coin}_{month}", ts, px, hs=tick / 2, fidelity="bar_1m", max_gap_ms=180_000)
    cost = replace(VENUES["binance_um"], tick=tick)
    vol_cache: Dict[float, np.ndarray] = {}
    rows = []
    for cfg in cfgs:
        sb = None
        if cfg.vol_k > 0:
            if cfg.vol_k not in vol_cache:
                # sigma from the bar closes only (one point per minute), causal
                vol_cache[cfg.vol_k] = step_from_vol(st.ts, st.px, cfg.vol_k)
            sb = vol_cache[cfg.vol_k]
        r = simulate(st, cfg, cost, step_bp_at=sb, max_cycles=1_000_000)
        dp = r.daily_pnl()
        t0 = int(st.ts[0] // 86_400_000 * 86_400_000)
        days = np.unique((st.ts - t0) // 86_400_000)
        dmask = np.zeros(len(dp), bool)
        dmask[days[days < len(dp)]] = True
        s = summarize(r)
        rows.append({"coin": coin, "month": month, "order": order, "cfg": cfg.name, "pnl": s["pnl"],
                     "fees": s["fees"], "volume_usd": s["volume_usd"], "n_fills": s["n_fills"],
                     "n_cycles": s["n_cycles"], "worst_cycle": s["worst_cycle"], "max_dd": s["max_dd"],
                     "peak_gross": s["peak_gross"], "ladder_usd": s["ladder_usd"],
                     "day0": int(r.hour_t0 // 86_400_000), "daily": dp[dmask].tolist()})
    return rows


def run_m1_sweep(root: Path, out: Path, coins=("BTC", "ETH", "SOL"), start="2024-01", end="2026-09",
                 workers: int = 16) -> pd.DataFrame:
    months = [str(p.date())[:7] for p in pd.date_range(start + "-01", end + "-01", freq="MS")]
    cfgs = build_bar_configs()
    jobs = [(str(root), c, m, cfgs, o) for c in coins for m in months for o in ("adverse", "favorable")]
    rows: List[Dict] = []
    t = time.time()
    with ProcessPoolExecutor(max_workers=workers) as ex:
        for k, r in enumerate(ex.map(_m1_job, jobs, chunksize=1)):
            rows.extend(r)
            if (k + 1) % 20 == 0:
                print(f"  m1 {k + 1}/{len(jobs)} {time.time() - t:.0f}s", flush=True)
    df = pd.DataFrame(rows)
    df.to_parquet(out / "sweep_m1.parquet", index=False)
    print(f"m1 sweep: {len(df)} rows in {time.time() - t:.0f}s", flush=True)
    return df


# ------------------------------------------------------------------ statistics
def sharpe(x: np.ndarray, ppy: float) -> float:
    x = np.asarray(x, float)
    if len(x) < 3 or x.std(ddof=1) <= 1e-15:
        return 0.0
    return float(x.mean() / x.std(ddof=1) * math.sqrt(ppy))


def dsr(returns: Sequence[float], n_trials: int) -> Dict[str, float]:
    from apex.fund.benchmark_certifier import DEFAULT_FIRM_SR_SD, compute_psr_dsr

    r = [float(v) for v in returns]
    if len(r) < 2:
        return {"psr": 0.0, "dsr": 0.0}
    return compute_psr_dsr(r, n_trials=int(n_trials), firm_sr_sd=DEFAULT_FIRM_SR_SD, periods_per_year=365)


def pbo(matrix: np.ndarray, n_splits: int = 16) -> Dict[str, float]:
    from apex.validation.overfit import pbo_cscv

    m = np.asarray(matrix, float)
    keep = m.std(axis=0) > 0
    m = m[:, keep]
    if m.shape[1] < 2 or m.shape[0] < n_splits * 2:
        return {"pbo": float("nan"), "n_candidates": int(m.shape[1]), "T": int(m.shape[0])}
    r = pbo_cscv(m, n_splits=n_splits)
    r.update({"n_candidates": int(m.shape[1]), "T": int(m.shape[0])})
    return r


def walk_forward(df_stream: pd.DataFrame, min_train_days: int = 7) -> Dict:
    """Expanding window: on each day d >= min_train_days pick the config with the best hourly Sharpe over all
    earlier days (returns on its ladder notional), book its day-d return. Selection never sees day d."""
    daily = np.array([np.asarray(v, float) for v in df_stream["daily"]])            # (C, D)
    ladder = df_stream["ladder_usd"].to_numpy(float)
    C, Dn = daily.shape
    picks, oos = [], []
    for d in range(min_train_days, Dn):
        tr = daily[:, :d] / ladder[:, None]
        mu = tr.mean(axis=1)
        sd = tr.std(axis=1, ddof=1)
        score = np.where(sd > 0, mu / np.where(sd > 0, sd, 1), -np.inf)
        best = int(np.argmax(score))
        picks.append(df_stream["cfg"].iloc[best])
        oos.append(float(daily[best, d] / ladder[best]))
    return {"oos_daily_ret": oos, "picks": picks, "n_oos_days": len(oos),
            "oos_mean": float(np.mean(oos)) if oos else float("nan"),
            "oos_sharpe": sharpe(np.asarray(oos), 365) if len(oos) > 2 else float("nan"),
            "oos_total": float(np.sum(oos)) if oos else float("nan")}


def stream_stats(df: pd.DataFrame, n_trials: int) -> Dict[str, Dict]:
    res: Dict[str, Dict] = {}
    for name, g in df.groupby("stream"):
        g = g.reset_index(drop=True)
        daily = np.array([np.asarray(v, float) for v in g["daily"]])
        hourly = np.array([np.asarray(v, float) for v in g["hourly"]])
        ladder = g["ladder_usd"].to_numpy(float)
        dret = daily / ladder[:, None]
        hret = hourly / ladder[:, None]
        sh = np.array([sharpe(x, 365) for x in dret])
        best = int(np.argmax(sh))
        d = dsr(dret[best], n_trials)
        p = pbo(hret.T, n_splits=16)
        wf = walk_forward(g)
        wf_d = dsr(wf["oos_daily_ret"], n_trials) if wf["n_oos_days"] >= 3 else {"psr": 0.0, "dsr": 0.0}
        res[name] = {
            "n_configs": int(len(g)), "n_days": int(daily.shape[1]), "n_hours": int(hourly.shape[1]),
            "frac_configs_net_positive": float((g["pnl"] > 0).mean()),
            "frac_configs_gross_positive": float((g["gross_pnl"] > 0).mean()),
            "best_cfg": g["cfg"].iloc[best], "best_sharpe": float(sh[best]),
            "best_pnl": float(g["pnl"].iloc[best]), "best_ret_on_ladder": float(g["ret_on_ladder"].iloc[best]),
            "best_psr": d.get("psr", 0.0), "best_dsr": d.get("dsr", 0.0),
            "pbo": p.get("pbo"), "pbo_detail": p,
            "wf_oos_sharpe": wf["oos_sharpe"], "wf_oos_mean": wf["oos_mean"], "wf_oos_total": wf["oos_total"],
            "wf_n_oos_days": wf["n_oos_days"], "wf_dsr": wf_d.get("dsr", 0.0), "wf_picks": wf["picks"],
            "median_sharpe": float(np.median(sh)),
        }
    return res


# ------------------------------------------------------------------ report assembly
def build_report(out: Path, docs: Path) -> None:
    from apex.strategies import stopgrid_report as R

    R.build(out, docs)
