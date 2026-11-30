"""The registered study (docs/pending/hl_mm_engine.md): grid on the development days, one choice per family, controls, the bar, and
the holdout opened once.

    python -m apex.strategies.hl_mm.study fetch            Binance aggTrades for every twin and day (data.binance.vision, cached)
    python -m apex.strategies.hl_mm.study prep             per-market caches of the HL quotes/trades for every day
    python -m apex.strategies.hl_mm.study leadlag --phase dev
    python -m apex.strategies.hl_mm.study dev              grid + controls + sensitivity on the development days; writes the choice
    python -m apex.strategies.hl_mm.study diag             post-hoc diagnostics on the development days (never gates)
    python -m apex.strategies.hl_mm.study holdout          opens the holdout ONCE (apex.validation.holdout.open_once), runs the choice;
                                                           by the registration's discipline it is run only after a development pass

Options: --data-root (default APEX_DATA_ROOT or ./data), --reports (default <data-root>/../reports), --workers.
Outputs: <reports>/hl_mm/{runs_<phase>.jsonl, <phase>.json, leadlag_<phase>.json}. Research only: no order, no key, no live file.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict, replace
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple, TypedDict, Unpack

import numpy as np
import pandas as pd

from apex.throne.strategies.breakout_strategy import (
    Wave34MarketInputs,
    Wave34Number,
    _WAVE34_CONTEXT,
    _wave34_alo,
    _wave34_clock,
    _wave34_cost_gate,
    _wave34_decimal,
    _wave34_intent,
    _wave34_result,
)
from apex.trials import REGISTRY_TRIALS

from . import data, fees, lead, sim
from .policy import INF, WAVE34_PASSIVE_VPIN_LIMIT, QuoteParams, grid

WAVE33_INFRA_UPGRADED = True
WAVE34_RESURRECTION_UPGRADED = True
PAPER_SHADOW_ONLY = True
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE = False
live_order_capable = False


class Wave34EvidenceInputs(TypedDict, total=False):
    prefix_sha256: str
    shuffled_prefix_sha256: str
    dsr: Wave34Number
    pbo: Wave34Number
    dsr_trial_count: int
    purged_walk_forward_passed: bool


class Wave34StudyInputs(Wave34EvidenceInputs, Wave34MarketInputs):
    pass


def _wave34_study_evidence(
    *, prefix_sha256: str | None = None, shuffled_prefix_sha256: str | None = None,
    dsr: Wave34Number | None = None, pbo: Wave34Number | None = None, dsr_trial_count: int | None = None,
    purged_walk_forward_passed: bool = False,
) -> dict[str, object]:
    """Check archived research evidence supplied by the caller's validation run."""
    sharpe = _wave34_decimal(dsr, "dsr", maximum=1)
    overfit = _wave34_decimal(pbo, "pbo", maximum=1)
    if dsr_trial_count is not None and (type(dsr_trial_count) is not int or dsr_trial_count < 0):
        raise ValueError("dsr_trial_count must be a nonnegative integer")
    if not isinstance(purged_walk_forward_passed, bool):
        raise ValueError("purged_walk_forward_passed must be bool")
    causal = (
        isinstance(prefix_sha256, str)
        and isinstance(shuffled_prefix_sha256, str)
        and re.fullmatch(r"[0-9a-f]{64}", prefix_sha256) is not None
        and prefix_sha256 == shuffled_prefix_sha256
    )
    failures = []
    if not causal:
        failures.append("PREFIX_SHA256_PROOF_REQUIRED")
    if (sharpe is None or sharpe <= Decimal("0.90") or dsr_trial_count is None
            or dsr_trial_count < REGISTRY_TRIALS):
        failures.append("FIRM_TRIAL_DSR_BAR_NOT_MET")
    if overfit is None or overfit > Decimal("0.50"):
        failures.append("PBO_BAR_NOT_MET")
    if not purged_walk_forward_passed:
        failures.append("PURGED_WALK_FORWARD_REQUIRED")
    return {
        "causal_prefix_verified": causal,
        "minimum_dsr_trial_count": REGISTRY_TRIALS,
        "promotion_veto_reasons": failures,
    }


def _wave34_study_cost_and_evidence(
    vetoes: list[str], *, vpin_limit: Decimal, **inputs: Unpack[Wave34StudyInputs],
) -> tuple[dict, dict]:
    market = {key: value for key, value in inputs.items() if key in Wave34MarketInputs.__annotations__}
    evidence = {key: value for key, value in inputs.items() if key not in market}
    _, cost = _wave34_cost_gate(vetoes, vpin_limit=vpin_limit, **market)
    return cost, _wave34_study_evidence(**evidence)


def apply_wave33_infra_overlay(
    *, live: bool = False, reduce_only: bool = False, order_intent: str = "ENTRY",
    telemetry_ts_ms: int | None = None, now_ms: int | None = None, max_age_ms: int = 2_000,
    atr: Wave34Number | None = None, vpin: Wave34Number | None = None,
    hl_cancel_priority_rtt_ms: Wave34Number | None = None,
    **evidence: Unpack[Wave34EvidenceInputs],
) -> dict[str, object]:
    """Configure a paper MM trial with a 4 ATR inventory stop in quote currency.

    Passive quotes require VPIN below 0.70 and an observed cancel RTT of at
    most 40 ms. Promotion additionally requires future-shuffled prefix
    invariance, firm-trial DSR > 0.90, CSCV PBO <= 0.50 and purged OOS results.
    """
    strategy = "hl_mm.study"
    intent = _wave34_intent(live, reduce_only, order_intent)
    if intent not in {"ENTRY", "NORMAL"}:
        return _wave34_result(strategy, intent, promotion_eligible=False)
    vetoes = _wave34_clock(telemetry_ts_ms, now_ms, max_age_ms)
    atr_value = _wave34_decimal(atr, "atr", positive=True)
    toxicity = _wave34_decimal(vpin, "vpin", maximum=1)
    priority = _wave34_alo(hl_cancel_priority_rtt_ms)
    report = _wave34_study_evidence(**evidence)
    if atr_value is None or toxicity is None:
        vetoes.append("MISSING_MM_STUDY_TELEMETRY")
    if toxicity is not None and toxicity >= WAVE34_PASSIVE_VPIN_LIMIT:
        vetoes.append("VPIN_TOXICITY_PAUSE")
    if not priority:
        vetoes.append("CANCEL_PRIORITY_ALO_REQUIRED")
    with localcontext(_WAVE34_CONTEXT):
        stop = 4 * atr_value if atr_value is not None else None
    return _wave34_result(
        strategy, intent, vetoes, **report,
        inventory_stop_distance=str(stop) if stop is not None else None,
        vpin_pause_threshold=str(WAVE34_PASSIVE_VPIN_LIMIT),
        cancel_priority_eligible=priority,
        promotion_eligible=not vetoes and not report["promotion_veto_reasons"],
    )

# ------------------------------------------------------------------------------------------------ the registration, as code
DAYS = lambda a, b: [d.strftime("%Y-%m-%d") for d in pd.date_range(a, b)]
SPLIT = {"fullrate": {"dev": DAYS("2026-11-19", "2026-11-22"), "holdout": DAYS("2026-11-23", "2026-11-25")},
         "tape_1s": {"dev": DAYS("2026-11-05", "2026-11-19"), "holdout": DAYS("2026-11-20", "2026-11-25")}}
FAMILIES: Dict[str, Dict] = {
    "A1": {"label": "growth-mode HIP-3, full rate", "source": "fullrate", "growth": True,
           "markets": {"xyz:NVDA": "NVDAUSDT", "xyz:SILVER": "XAGUSDT", "xyz:GOOGL": "GOOGLUSDT", "xyz:CL": "CLUSDT",
                       "xyz:BRENTOIL": "BZUSDT", "xyz:AAPL": "AAPLUSDT", "xyz:TSLA": "TSLAUSDT", "xyz:CRCL": "CRCLUSDT"}},
    "A2": {"label": "standard-fee HIP-3 (gold), full rate", "source": "fullrate", "growth": False,
           "markets": {"xyz:GOLD": "XAUUSDT"}},
    "A3": {"label": "HL core majors, full rate", "source": "fullrate", "growth": None,
           "markets": {"BTC": "BTCUSDT", "ETH": "ETHUSDT", "SOL": "SOLUSDT", "HYPE": "HYPEUSDT", "XRP": "XRPUSDT", "DOGE": "DOGEUSDT"}},
    "B": {"label": "growth-mode HIP-3, 1-second tape", "source": "tape_1s", "growth": True,
          "markets": {"xyz:XYZ100": "QQQUSDT", "xyz:SP500": "SPYUSDT"}},
}
SIZE_USD = {"BTC": 5_000.0, "ETH": 5_000.0}
DEFAULT_SIZE = 2_000.0
STALE_MS = {"fullrate": 2_000, "tape_1s": 5_000}
RANDOM_DRAWS = 5
SENSITIVITY = {"L100": {"latency_ms": 100}, "L300": {"latency_ms": 300}, "L500": {"latency_ms": 500},
               "pi50": {"pi_hl_ms": 50}, "pi250": {"pi_hl_ms": 250}, "clk-50": {"clock_shift_ms": -50},
               "clk+50": {"clock_shift_ms": 50}}
GRID_SIZE = 18
HOURS_PER_YEAR = 24 * 365


def schedule(family: str, coin: str, growth_flags: Dict[str, bool]) -> fees.FeeSchedule:
    """The base-tier fee of a market, checked against what the registration fixed: a market that left growth mode stops the run."""
    s = fees.schedule_for(coin, growth_flags)
    want = FAMILIES[family]["growth"]
    if want is True and s != fees.GROWTH:
        raise SystemExit(f"{coin} is no longer in growth mode: the registration's fee no longer holds")
    if want is False and s != fees.BUILDER_STANDARD:
        raise SystemExit(f"{coin} is in growth mode now; the registration ran it at the standard fee")
    return s


def base_config(coin: str, source: str, sched: fees.FeeSchedule, p: QuoteParams) -> sim.SimConfig:
    p = replace(p, size_usd=SIZE_USD.get(coin, DEFAULT_SIZE))
    return sim.SimConfig(p, maker_bp=sched.maker_bp, taker_bp=sched.taker_bp, stale_ms=STALE_MS[source])


def label(p: QuoteParams) -> str:
    if p.beta == 0.0 and p.theta_bp == INF:
        return f"no_lead_e{p.edge_bp}"
    return f"e{p.edge_bp}_th{p.theta_bp}_w{p.window_ms}"


# ------------------------------------------------------------------------------------------------ workers (one market-day each)
def _load(source: str, day: str, coin: str, sym: str, root: str) -> Optional[sim.MarketDay]:
    hl = data.load_cached(source, day, coin, root=root)
    if hl is None or len(hl.bbo) < 10 or not hl.segments:
        return None
    bn = data.binance_aggtrades(sym, day, root=root, fetch=False)
    if bn is None or len(bn) == 0:
        print(f"skipped {coin} {day}: no Binance {sym} file (a lead variant must never run silently without its lead)", flush=True)
        return None
    return sim.market_day(hl, bn)


def _slim(r: Dict, keep_pulls: bool = False) -> Dict:
    r = dict(r)
    if not keep_pulls:
        r.pop("pulls", None)
    return r


def task_grid(args: Tuple) -> List[Dict]:
    family, coin, sym, day, source, root, growth = args
    md = _load(source, day, coin, sym, root)
    if md is None:
        return []
    sched = schedule(family, coin, growth)
    out = []
    edges = sorted({p.edge_bp for p in grid()})
    for p in list(grid()) + [QuoteParams(edge_bp=e).no_lead() for e in edges]:
        c = base_config(coin, source, sched, p)
        r = sim.run_day(md, c)
        r.update({"family": family, "label": label(p), "variant": "grid" if p.beta else "no_lead", "maker_bp": c.maker_bp})
        out.append(_slim(r))
    return out


def task_selected(args: Tuple) -> List[Dict]:
    """The chosen configuration, its two controls (no_lead, five random-pull draws) and the latency/clock sensitivity."""
    family, coin, sym, day, source, root, growth, chosen = args
    md = _load(source, day, coin, sym, root)
    if md is None:
        return []
    sched = schedule(family, coin, growth)
    p = QuoteParams(**chosen)
    c = base_config(coin, source, sched, p)
    out = []
    main = sim.run_day(md, c)
    main.update({"family": family, "label": label(p), "variant": "selected"})
    out.append(_slim(main))
    nl = base_config(coin, source, sched, p.no_lead())
    r = sim.run_day(md, nl)
    r.update({"family": family, "label": label(p.no_lead()), "variant": "no_lead"})
    out.append(_slim(r))
    for k in range(RANDOM_DRAWS):
        seed = _seed(coin, day, k)
        ext = sim.shuffle_pulls(main["pulls"], md.segments, seed)
        r = sim.run_day(md, nl, ext_pulls=ext)
        r.update({"family": family, "label": f"random_pull_{k}", "variant": "random_pull", "seed": seed})
        out.append(_slim(r))
    for name, kw in SENSITIVITY.items():
        r = sim.run_day(md, c.with_(**kw))
        r.update({"family": family, "label": f"{label(p)}@{name}", "variant": f"sens_{name}"})
        out.append(_slim(r))
    r = sim.run_day(md, nl.with_(latency_ms=300))
    r.update({"family": family, "label": "no_lead@L300", "variant": "no_lead_L300"})
    out.append(_slim(r))
    return out


def _seed(coin: str, day: str, k: int) -> int:
    """A fixed seed per (market, day, draw), the same on every machine (Python's hash() is salted per process)."""
    import hashlib
    h = hashlib.sha256(f"hl_mm|{coin}|{day}|{k}".encode()).hexdigest()
    return int(h[:8], 16)


def task_leadlag(args: Tuple) -> Dict:
    family, coin, sym, day, source, root = args
    md = _load(source, day, coin, sym, root)
    if md is None or md.bn_t is None:
        return {}
    mid = 0.5 * (md.q_b + md.q_a) * md.tick
    r = lead.lead_lag(md.q_t, mid, md.bn_t, md.bn_mid, md.segments)
    r.update({"family": family, "coin": coin, "day": day})
    return r


def _pool(fn, tasks: Sequence, workers: int):
    res = []
    if workers <= 1:
        for t in tasks:
            res.append(fn(t))
        return res
    with ProcessPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(fn, t): t for t in tasks}
        for i, f in enumerate(as_completed(futs)):
            res.append(f.result())
            if (i + 1) % 10 == 0:
                print(f"  {i + 1}/{len(tasks)} done", flush=True)
    return res


# ------------------------------------------------------------------------------------------------ statistics
def tstat(x: Sequence[float]) -> float:
    x = np.asarray([v for v in x if math.isfinite(v)], float)
    if len(x) < 3 or x.std(ddof=1) <= 0:
        return float("nan")
    return float(x.mean() / (x.std(ddof=1) / math.sqrt(len(x))))


def hours_frame(runs: List[Dict]) -> pd.DataFrame:
    """One row per (label, coin, hour) with the hour's net $ (hours summed across days are distinct by their start time)."""
    rows = []
    for r in runs:
        for h, v in r.get("hours", {}).items():
            rows.append((r["family"], r["label"], r["variant"], r["coin"], int(h), float(v)))
    return pd.DataFrame(rows, columns=["family", "label", "variant", "coin", "hour", "pnl"])


def summarize_label(runs: List[Dict]) -> Dict:
    n = sum(r["n_fills"] for r in runs)
    ntl = sum(r["notional"] for r in runs)
    pnl = sum(r["pnl"] for r in runs if math.isfinite(r["pnl"]))
    mk = sum(r.get("maker_fees", 0.0) for r in runs)
    out = {"fills": n, "notional": ntl, "pnl": pnl, "pnl_bp_per_fill_notional": pnl / ntl * 1e4 if ntl else float("nan"),
           "maker_fees": mk, "break_even_maker_bp": (pnl + mk) / ntl * 1e4 if ntl else float("nan"),
           "actions": sum(r["n_actions"] for r in runs), "rejects": sum(r["n_rejects"] for r in runs),
           "kills": sum(r["n_kills"] for r in runs), "flat_cost": sum(r["flat_cost"] for r in runs)}
    out["actions_per_fill"] = out["actions"] / n if n else float("nan")
    for k in ("capture_bp", "mo1", "mo5", "mo30", "mo60"):
        w = [(r[k], r["notional"]) for r in runs if r["n_fills"] and math.isfinite(r.get(k, float("nan")))]
        out[k] = sum(a * b for a, b in w) / sum(b for _, b in w) if w else float("nan")
    reasons: Dict[str, float] = {}
    for r in runs:
        for k, v in r.get("fills_by_reason", {}).items():
            reasons[k] = reasons.get(k, 0.0) + v
    out["fill_share_by_reason"] = {k: v / ntl for k, v in reasons.items()} if ntl else {}
    return out


def dsr(hourly: Sequence[float], n_trials: int) -> Dict[str, float]:
    from apex.fund.benchmark_certifier import DEFAULT_FIRM_SR_SD, compute_psr_dsr
    r = [float(v) for v in hourly if math.isfinite(v)]
    if len(r) < 10 or np.std(r) <= 0:
        return {"psr": float("nan"), "dsr": float("nan"), "n": len(r)}
    out = compute_psr_dsr(r, n_trials=int(n_trials), firm_sr_sd=DEFAULT_FIRM_SR_SD, periods_per_year=HOURS_PER_YEAR)
    return {k: (float(v) if isinstance(v, (int, float)) else v) for k, v in out.items()}


def pbo(matrix: np.ndarray) -> Dict[str, float]:
    from apex.validation.overfit import pbo_cscv
    m = np.asarray(matrix, float)
    m = m[:, m.std(axis=0) > 0] if m.size else m
    T = m.shape[0] if m.ndim == 2 else 0
    splits = 16 if T >= 64 else (8 if T >= 32 else (4 if T >= 16 else 0))
    if m.ndim != 2 or m.shape[1] < 2 or splits == 0:
        return {"pbo": float("nan"), "T": int(T), "splits": splits}
    r = pbo_cscv(m, n_splits=splits)
    r = {k: float(v) for k, v in r.items()}
    r.update({"T": int(T), "splits": splits})
    return r


def n_trials() -> int:
    return int(REGISTRY_TRIALS) + 4 * GRID_SIZE


# ------------------------------------------------------------------------------------------------ phases
def market_tasks(phase: str, families: Iterable[str], root: str, growth: Dict[str, bool]):
    for fam in families:
        f = FAMILIES[fam]
        for coin, sym in f["markets"].items():
            for day in SPLIT[f["source"]][phase]:
                yield fam, coin, sym, day, f["source"], root, growth


def run_dev(root: str, reports: Path, workers: int, families: Sequence[str]) -> Dict:
    growth = data.growth_mode(root)
    tasks = list(market_tasks("dev", families, root, growth))
    t0 = time.time()
    runs = [r for rs in _pool(task_grid, tasks, workers) for r in rs]
    print(f"grid: {len(runs)} runs in {time.time() - t0:.0f}s", flush=True)
    out_dir = reports / "hl_mm"
    out_dir.mkdir(parents=True, exist_ok=True)
    _write_jsonl(out_dir / "runs_dev_grid.jsonl", runs)
    hf = hours_frame(runs)
    result: Dict = {"phase": "dev", "n_trials": n_trials(), "families": {}}
    chosen: Dict[str, Dict] = {}
    for fam in families:
        fr = [r for r in runs if r["family"] == fam]
        if not fr:
            continue
        by = {}
        for r in fr:
            by.setdefault(r["label"], []).append(r)
        table = {lab: summarize_label(rs) for lab, rs in by.items()}
        cands = {lab: v for lab, v in table.items() if not lab.startswith("no_lead")}
        best = max(cands, key=lambda k: cands[k]["pnl"])
        p = next(QuoteParams(edge_bp=q.edge_bp, theta_bp=q.theta_bp, window_ms=q.window_ms) for q in grid() if label(q) == best)
        chosen[fam] = {"edge_bp": p.edge_bp, "theta_bp": p.theta_bp, "window_ms": p.window_ms}
        # PBO on the family-hour matrix of the 18 grid configurations
        g = hf[(hf.family == fam) & (hf.variant == "grid")].groupby(["hour", "label"])["pnl"].sum().unstack("label").fillna(0.0)
        result["families"][fam] = {"label": FAMILIES[fam]["label"], "grid": table, "chosen": best, "chosen_params": chosen[fam],
                                   "pbo": pbo(g.to_numpy()) if g.shape[1] >= 2 else {"pbo": float("nan")}}
    # the chosen configuration's controls and sensitivity
    sel_tasks = [t + (chosen[t[0]],) for t in tasks if t[0] in chosen]
    t0 = time.time()
    sel = [r for rs in _pool(task_selected, sel_tasks, workers) for r in rs]
    print(f"selected: {len(sel)} runs in {time.time() - t0:.0f}s", flush=True)
    _write_jsonl(out_dir / "runs_dev_selected.jsonl", sel)
    for fam in chosen:
        result["families"][fam].update(evaluate(fam, [r for r in sel if r["family"] == fam], "dev"))
    _write_json(out_dir / "dev.json", result)
    _write_json(out_dir / "chosen.json", {"chosen": chosen, "written": pd.Timestamp.now(tz="UTC").isoformat()})
    return result


def evaluate(fam: str, runs: List[Dict], phase: str) -> Dict:
    """The bar's numbers for one family: the chosen run, its controls, latency, DSR, $/day per market."""
    hf = hours_frame(runs)
    piv = hf.groupby(["coin", "hour", "variant"])["pnl"].sum().unstack("variant")
    out: Dict = {}
    sel = piv.get("selected")
    if sel is None:
        return {"error": "no runs"}
    rnd = hf[hf.variant == "random_pull"].groupby(["coin", "hour"])["pnl"].sum() / RANDOM_DRAWS
    out["market_hours"] = int(sel.notna().sum())
    out["net_usd"] = float(sel.sum())
    out["t_net"] = tstat(sel.dropna().tolist())
    for ctrl, series in (("no_lead", piv.get("no_lead")), ("random_pull", rnd)):
        if series is None:
            continue
        d = (sel - series.reindex(sel.index)).dropna()
        out[f"vs_{ctrl}"] = {"diff_usd": float(d.sum()), "t_paired": tstat(d.tolist()), "ctrl_net_usd": float(series.sum())}
    for v in [c for c in piv.columns if c.startswith("sens_")] + ["no_lead_L300"]:
        if v in piv:
            out[v] = {"net_usd": float(piv[v].sum()), "t": tstat(piv[v].dropna().tolist())}
    fam_hour = hf[hf.variant == "selected"].groupby("hour")["pnl"].sum()
    out["dsr"] = dsr(fam_hour.tolist(), n_trials())
    by = {}
    for r in runs:
        by.setdefault((r["variant"], r["coin"]), []).append(r)
    per = {}
    for coin in sorted({r["coin"] for r in runs}):
        rs = by.get(("selected", coin), [])
        if not rs:
            continue
        s = summarize_label(rs)
        hrs = hf[(hf.variant == "selected") & (hf.coin == coin)]["hour"].nunique()
        s["connected_hours"] = int(hrs)
        s["usd_per_24h"] = s["pnl"] / hrs * 24 if hrs else float("nan")
        s["fills_per_hour"] = s["fills"] / hrs if hrs else float("nan")
        s["notional_per_hour"] = s["notional"] / hrs if hrs else float("nan")
        nl = by.get(("no_lead", coin), [])
        s["no_lead_pnl"] = sum(r["pnl"] for r in nl)
        s["no_lead_bp"] = summarize_label(nl)["pnl_bp_per_fill_notional"] if nl else float("nan")
        per[coin] = s
    out["per_market"] = per
    out["selected"] = summarize_label([r for r in runs if r["variant"] == "selected"])
    out["no_lead"] = summarize_label([r for r in runs if r["variant"] == "no_lead"])
    out["random_pull"] = summarize_label([r for r in runs if r["variant"] == "random_pull"])
    return out


DIAGNOSTICS = {                     # post-hoc, never gates: how far the verdict rests on the registered assumptions
    "queue_proportional": {"sim": {"queue_model": "proportional"}},
    "queue_front": {"sim": {"queue_model": "front"}},
    "no_lead_queue_front": {"sim": {"queue_model": "front"}, "no_lead": True},
    "edge2": {"params": {"edge_bp": 2.0}},
    "edge5": {"params": {"edge_bp": 5.0}},
    "clk+200": {"sim": {"clock_shift_ms": 200}},
    "L50_pi20": {"sim": {"latency_ms": 50, "pi_hl_ms": 20}},
}


def task_diag(args: Tuple) -> List[Dict]:
    family, coin, sym, day, source, root, growth, chosen = args
    md = _load(source, day, coin, sym, root)
    if md is None:
        return []
    sched = schedule(family, coin, growth)
    out = []
    for name, spec in DIAGNOSTICS.items():
        p = replace(QuoteParams(**chosen), **spec.get("params", {}))
        if spec.get("no_lead"):
            p = p.no_lead()
        c = base_config(coin, source, sched, p).with_(**spec.get("sim", {}))
        r = sim.run_day(md, c)
        r.update({"family": family, "label": name, "variant": f"diag_{name}"})
        out.append(_slim(r))
    return out


def run_diag(root: str, reports: Path, workers: int, families: Sequence[str]) -> Dict:
    chosen = json.loads((reports / "hl_mm" / "chosen.json").read_text(encoding="utf-8"))["chosen"]
    growth = data.growth_mode(root)
    tasks = [t + (chosen[t[0]],) for t in market_tasks("dev", families, root, growth) if t[0] in chosen]
    runs = [r for rs in _pool(task_diag, tasks, workers) for r in rs]
    _write_jsonl(reports / "hl_mm" / "runs_dev_diag.jsonl", runs)
    hf = hours_frame(runs)
    out: Dict = {"phase": "dev", "post_hoc": True, "families": {}}
    for fam in chosen:
        fr = [r for r in runs if r["family"] == fam]
        res = {}
        for name in DIAGNOSTICS:
            rs = [r for r in fr if r["label"] == name]
            if not rs:
                continue
            s = summarize_label(rs)
            h = hf[(hf.family == fam) & (hf.label == name)].groupby(["coin", "hour"])["pnl"].sum()
            s["t_net"] = tstat(h.tolist())
            res[name] = s
        out["families"][fam] = res
    _write_json(reports / "hl_mm" / "dev_diagnostics.json", out)
    return out


def run_holdout(root: str, reports: Path, workers: int, families: Sequence[str]) -> Dict:
    from apex.validation.holdout import open_once
    chosen = json.loads((reports / "hl_mm" / "chosen.json").read_text(encoding="utf-8"))["chosen"]
    open_once("hl_mm_engine", reports / "hl_mm_holdouts_opened.txt", source=__file__)
    growth = data.growth_mode(root)
    tasks = [t + (chosen[t[0]],) for t in market_tasks("holdout", families, root, growth) if t[0] in chosen]
    t0 = time.time()
    sel = [r for rs in _pool(task_selected, tasks, workers) for r in rs]
    print(f"holdout: {len(sel)} runs in {time.time() - t0:.0f}s", flush=True)
    out_dir = reports / "hl_mm"
    _write_jsonl(out_dir / "runs_holdout.jsonl", sel)
    result = {"phase": "holdout", "n_trials": n_trials(), "chosen": chosen, "families": {}}
    for fam in chosen:
        result["families"][fam] = evaluate(fam, [r for r in sel if r["family"] == fam], "holdout")
    _write_json(out_dir / "holdout.json", result)
    return result


def run_leadlag(root: str, reports: Path, workers: int, families: Sequence[str], phase: str) -> List[Dict]:
    tasks = [t[:6] for t in market_tasks(phase, families, root, {})]
    res = [r for r in _pool(task_leadlag, tasks, workers) if r]
    _write_json(reports / "hl_mm" / f"leadlag_{phase}.json", res)
    return res


def run_prep(root: str, workers: int) -> None:
    jobs = []
    for source in ("fullrate", "tape_1s"):
        coins = [c for f in FAMILIES.values() if f["source"] == source for c in f["markets"]]
        for phase in ("dev", "holdout"):
            for day in SPLIT[source][phase]:
                jobs.append((source, day, tuple(coins), root))
    for r in _pool(_prep_one, jobs, workers):
        print(r, flush=True)


def _prep_one(job):
    source, day, coins, root = job
    t0 = time.time()
    n = data.cache_day(source, day, coins, root=root)
    return f"{source} {day}: {n} ({time.time() - t0:.0f}s)"


def run_fetch(root: str) -> None:
    for source in ("fullrate", "tape_1s"):
        syms = [s for f in FAMILIES.values() if f["source"] == source for s in f["markets"].values()]
        days = SPLIT[source]["dev"] + SPLIT[source]["holdout"]
        print(json.dumps(data.download(syms, days, root=root)), flush=True)


def _clean(o):
    if isinstance(o, float):
        return None if not math.isfinite(o) else round(o, 6)
    if isinstance(o, dict):
        return {str(k): _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    if isinstance(o, (np.floating,)):
        return _clean(float(o))
    if isinstance(o, (np.integer,)):
        return int(o)
    return o


def _write_json(p: Path, obj) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(_clean(obj), indent=1, allow_nan=False), encoding="utf-8")
    os.replace(tmp, p)


def _write_jsonl(p: Path, rows: List[Dict]) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(_clean(r), allow_nan=False) + "\n")
    os.replace(tmp, p)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["fetch", "prep", "leadlag", "dev", "diag", "holdout"])
    ap.add_argument("--data-root", default=None)
    ap.add_argument("--reports", default=None)
    ap.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 4))
    ap.add_argument("--families", default=",".join(FAMILIES))
    ap.add_argument("--phase", default="dev", choices=["dev", "holdout"])
    a = ap.parse_args(argv)
    root = str(data.data_root(a.data_root))
    reports = Path(a.reports) if a.reports else Path(root).resolve().parent / "reports"
    fams = [f for f in a.families.split(",") if f]
    if a.cmd == "fetch":
        run_fetch(root)
    elif a.cmd == "prep":
        run_prep(root, a.workers)
    elif a.cmd == "leadlag":
        if a.phase == "holdout" and not (reports / "hl_mm_holdouts_opened.txt").exists():
            raise SystemExit("the holdout is not open: run `holdout` first")
        res = run_leadlag(root, reports, a.workers, fams, a.phase)
        print(f"{len(res)} market-days")
    elif a.cmd == "dev":
        r = run_dev(root, reports, a.workers, fams)
        print(json.dumps(_clean({f: {k: v for k, v in x.items() if k in ("chosen", "net_usd", "t_net", "vs_no_lead",
                                                                          "vs_random_pull", "pbo")} for f, x in r["families"].items()}), indent=1))
    elif a.cmd == "diag":
        r = run_diag(root, reports, a.workers, fams)
        print(json.dumps(_clean({f: {k: {m: v.get(m) for m in ("pnl", "pnl_bp_per_fill_notional", "break_even_maker_bp", "fills", "t_net")}
                                     for k, v in x.items()} for f, x in r["families"].items()}), indent=1))
    elif a.cmd == "holdout":
        r = run_holdout(root, reports, a.workers, fams)
        print(json.dumps(_clean({f: {k: v for k, v in x.items() if k in ("net_usd", "t_net", "vs_no_lead", "vs_random_pull",
                                                                          "sens_L300", "dsr")} for f, x in r["families"].items()}), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
