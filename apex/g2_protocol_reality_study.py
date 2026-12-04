"""G2 stream (d), "protocol reality": short a perp whose protocol's fees and revenue collapse under a pumping price. Research only.

Registration: docs/pending/W61_A15_G2_PROTOCOL_REALITY.md, committed before any real-data return was read. The trigger is the one
docs/pending/ground_truth_g1_g2.md section 3 (4) registered and `apex.ground_truth.thermal_and_onchain.score_g2_protocol_reality`
implements (price up 15 % over 7 days, the worse of the fee and revenue changes at or below -25 %); this module adds the data, hold, book,
split and clauses, and measures it.

    python -m apex.g2_protocol_reality_study census --data-root DIR            what exists (no return is read)
    python -m apex.g2_protocol_reality_study run --data-root DIR --reports DIR  census, causality proof, development, holdout only on a pass

Data: `data/fees/{fees,revenue}/<SYM>.parquet` (DefiLlama daily USD by token symbol; `data/llama` holds TVL and stablecoin supply only) and
`data/universe/<SYM>USDT.parquet` (Binance perps, daily close, quote volume, funding). Flows for a day are published after it, so the
decision at the close of day t reads flows through t-1. The development run is handed panels cut at the development end, so no holdout price
is in memory; the holdout opens once through `apex.validation.holdout.open_once` and only after every development clause passes.

Costs and P&L: `apex.hl_multi._net`, unchanged (Binance taker 4.5 bp + slippage by liquidity rank, funding as paid). Not here: no order, no
key, no network, no `apex.live` import, no write to docs/HL_EDGE.md or apex/trials.py.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from .backtest.metrics import deflated_sharpe, probabilistic_sharpe
from .broad import eligible
from .hl_multi import DEV_END, DEV_START, HOLD_END, HOLD_START, _net
from .sessions.session_desk import FIRM_VAR_SR_365
from .trials import REGISTRY_TRIALS
from .validation.overfit import pbo_cscv

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
NAME = "g2_protocol_reality"
REGISTRATION = "docs/pending/W61_A15_G2_PROTOCOL_REALITY.md"
SCHEMA = "apex.g2_protocol_reality_study.v1"

PUMP_MIN, DROP_MAX = 0.15, -0.25          # ground_truth_g1_g2.md section 3 (4); G2OnChainConfig defi_pump_min_pct / defi_revenue_drop_max_pct
PRICE_DAYS, SHORT_DAYS, LONG_DAYS = 7, 7, 30
HOLD, HOLDS_PBO, SLOTS, LIST_TOP = 7, (3, 7, 14), 10, 100
HEDGE = "BTCUSDT"
DEV_BAR, HOLD_BAR, MIN_EVENTS, PBO_MAX, CONTROL_DRAWS, CONTROL_SEED = 0.75, 0.50, 100, 0.5, 200, 61_152
OPENED_FILE = "g2_protocol_reality_holdouts_opened.txt"


class G2StudyError(ValueError):
    """Input the study refuses."""


# ------------------------------------------------------------------------------------------------ data
def load_universe(root: Path, start: str = "2022-01-01") -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    C, Q, F = {}, {}, {}
    for p in sorted((Path(root) / "universe").glob("*.parquet")):
        d = pd.read_parquet(p)
        if len(d) < 30:
            continue
        C[p.stem], Q[p.stem], F[p.stem] = d["close"], d["qvol"], d["funding"]
    if not C:
        raise FileNotFoundError(f"no universe files under {Path(root) / 'universe'}")
    P = pd.concat(C, axis=1).sort_index()
    P = P[P.index >= start]
    return P, pd.concat(Q, axis=1).reindex_like(P), pd.concat(F, axis=1).reindex_like(P)


def flow_panel(folder: Path, index: pd.DatetimeIndex, columns: Sequence[str]) -> pd.DataFrame:
    out = {}
    for c in columns:
        p = Path(folder) / f"{str(c).replace('USDT', '')}.parquet"
        if p.exists():
            s = pd.read_parquet(p)["usd"].astype(float)
            s.index = pd.DatetimeIndex(s.index).floor("D")
            out[c] = s[~s.index.duplicated(keep="last")]
    return pd.DataFrame(out).reindex(index=index, columns=list(columns)) if out else pd.DataFrame(index=index, columns=list(columns), dtype=float)


def census(root: Path) -> Dict[str, Any]:
    """What exists for the study, by file only (no price, no return)."""
    root = Path(root)
    stem = lambda d: {p.stem for p in (root / d).glob("*.parquet")}
    fees, rev, tvl = stem("fees/fees"), stem("fees/revenue"), stem("llama/tvl")
    uni = {s.replace("USDT", "") for s in stem("universe") if s.endswith("USDT")}
    both = fees & rev
    rng = {}
    for d in ("fees/fees", "fees/revenue", "universe"):
        firsts, lasts = [], []
        for p in sorted((root / d).glob("*.parquet"))[:400]:
            ix = pd.read_parquet(p, columns=[]).index
            if len(ix):
                firsts.append(ix.min())
                lasts.append(ix.max())
        rng[d] = {"first": str(min(firsts)) if firsts else None, "last": str(max(lasts)) if lasts else None}
    return {"fees_tokens": len(fees), "revenue_tokens": len(rev), "fees_and_revenue": len(both), "with_binance_perp": len(both & uni),
            "with_perp_and_tvl": len(both & uni & tvl), "tokens": sorted(both & uni), "date_ranges": rng,
            "llama_dir_holds": sorted(p.name for p in (root / "llama").iterdir()) if (root / "llama").is_dir() else [],
            "missing": {"fdv_usd": "no daily circulating/max supply history (data/unlocks are today's schedules: look-ahead), so fdv_to_tvl is "
                                   "not computed; it was never part of the trigger",
                        "fees_in_data_llama": "data/llama has TVL and stablecoin supply only; fees and revenue are in data/fees"}}


# ------------------------------------------------------------------------------------------------ signal (pure)
def signal_frames(P: pd.DataFrame, fees: pd.DataFrame, rev: pd.DataFrame) -> Dict[str, pd.DataFrame]:
    """fee_chg, rev_chg, worst and price_ret at the close of each day, flows read one day late. NaN where a window is incomplete."""
    def chg(f: pd.DataFrame) -> pd.DataFrame:
        f = f.reindex(index=P.index, columns=P.columns)
        s7 = f.rolling(SHORT_DAYS, min_periods=SHORT_DAYS).sum().shift(1)
        s30 = f.rolling(LONG_DAYS, min_periods=LONG_DAYS).sum().shift(1)
        wk = (s30 * SHORT_DAYS / LONG_DAYS).where(lambda x: x > 0)
        return s7 / wk - 1.0
    fc, rc = chg(fees), chg(rev)
    worst = np.minimum(fc, rc).where(fc.notna() & rc.notna())
    pr = P / P.shift(PRICE_DAYS) - 1.0
    return {"fee_chg": fc, "rev_chg": rc, "worst": worst, "price_ret": pr}


def trigger_matrix(P: pd.DataFrame, Q: pd.DataFrame, fees: pd.DataFrame, rev: pd.DataFrame, *, leak: bool = False) -> pd.DataFrame:
    """True where the registered trigger fires on an eligible coin. `leak=True` swaps the price change for the NEXT 7 days' (negative control)."""
    s = signal_frames(P, fees, rev)
    pr = (P.shift(-PRICE_DAYS) / P - 1.0) if leak else s["price_ret"]
    elig = eligible(P, Q, LIST_TOP)[0]
    trig = (pr >= PUMP_MIN) & (s["worst"] <= DROP_MAX) & elig
    if HEDGE in trig.columns:
        trig[HEDGE] = False
    return trig.fillna(False).astype(bool)


def events_from_trigger(trig: pd.DataFrame, start: str, end: str, hold: int = HOLD) -> List[Tuple[str, pd.Timestamp]]:
    """One open event per coin: a trigger while the coin's event is open is ignored. Decision dates inside [start, end]."""
    out = []
    sub = trig.loc[start:end]
    for c in sub.columns:
        dates = sub.index[sub[c].to_numpy()]
        busy_until = None
        for t in dates:
            if busy_until is not None and t < busy_until:
                continue
            out.append((c, t))
            busy_until = t + pd.Timedelta(days=hold)
    return sorted(out, key=lambda x: (x[1], x[0]))


def weights_from_events(events: Sequence[Tuple[str, pd.Timestamp]], index: pd.DatetimeIndex, columns: Sequence[str], hold: int = HOLD,
                        delay: int = 0) -> pd.DataFrame:
    """Short the coin and long BTC, 1/SLOTS each, from the close of t (+delay days) for `hold` days (weights at dates t .. t+hold-1)."""
    w = pd.DataFrame(0.0, index=index, columns=list(columns))
    pos = {d: i for i, d in enumerate(index)}
    for c, t in events:
        i = pos.get(t)
        if i is None:
            continue
        a, b = i + delay, min(len(index), i + delay + hold)
        if a >= len(index):
            continue
        w.iloc[a:b, w.columns.get_loc(c)] -= 1.0 / SLOTS
        w.iloc[a:b, w.columns.get_loc(HEDGE)] += 1.0 / SLOTS
    return w


def prefix_sha256(frames: Sequence[pd.DataFrame], cut: pd.Timestamp) -> str:
    """Hash of every frame's rows at or before `cut`: the signal inputs as known at each close (price change, worst flow change), the
    trigger and the weights. Rounded to 12 decimals; NaN hashed as a fixed sentinel."""
    h = hashlib.sha256()
    for f in frames:
        x = f.loc[:cut].to_numpy(dtype=float)
        h.update(np.ascontiguousarray(np.round(np.nan_to_num(x, nan=-1.0e30), 12)).tobytes())
    return h.hexdigest()


def mirror_after(P: pd.DataFrame, fees: pd.DataFrame, rev: pd.DataFrame, cut: pd.Timestamp) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Prices after the cut reflected about the cut's close (every later move changes sign); flows after the cut x 0.3."""
    P2, f2, r2 = P.copy(), fees.copy(), rev.copy()
    after = P2.index > cut
    k = P2.loc[:cut].ffill().iloc[-1] ** 2
    P2.loc[after] = (1.0 / P2.loc[after]).mul(k, axis=1)
    f2.loc[f2.index > cut] *= 0.3
    r2.loc[r2.index > cut] *= 0.3
    return P2, f2, r2


def causality_proof(P: pd.DataFrame, Q: pd.DataFrame, fees: pd.DataFrame, rev: pd.DataFrame, cut: pd.Timestamp, start: str,
                    end: str) -> Dict[str, Any]:
    P2, f2, r2 = mirror_after(P, fees, rev, cut)

    def one(PP, ff, rr, leak):
        sf = signal_frames(PP, ff, rr)
        pr = (PP.shift(-PRICE_DAYS) / PP - 1.0) if leak else sf["price_ret"]
        tr = trigger_matrix(PP, Q, ff, rr, leak=leak)
        w = weights_from_events(events_from_trigger(tr, start, end), PP.index, PP.columns)
        return [pr, sf["worst"], tr.astype(float), w], tr
    f0, t0 = one(P, fees, rev, False)
    f1, t1 = one(P2, f2, r2, False)
    l0, _ = one(P, fees, rev, True)
    l1, _ = one(P2, f2, r2, True)
    p0, p1 = prefix_sha256(f0, cut), prefix_sha256(f1, cut)
    after = t0.index > cut
    changed = bool(not t0.loc[after].equals(t1.loc[after]))
    leak_changed = prefix_sha256(l0, cut) != prefix_sha256(l1, cut)
    return {"cut": str(cut), "prefix_sha256": p0, "prefix_sha256_after_mutation": p1, "prefix_equal": p0 == p1,
            "post_cut_triggers_changed": changed, "leaky_control_prefix_changed": leak_changed,
            "passes": bool(p0 == p1 and changed and leak_changed)}


# ------------------------------------------------------------------------------------------------ measurement
def _sr(x: pd.Series) -> float:
    sd = float(x.std())
    return float(x.mean() / sd * math.sqrt(365)) if len(x) > 2 and sd > 0 else 0.0


def book(w: pd.DataFrame, P: pd.DataFrame, Q: pd.DataFrame, F: pd.DataFrame, start: str, end: str, cost_mult: float = 1.0) -> pd.Series:
    """Daily net of the book on every day of [start, end] (flat days are zero), through `hl_multi._net`."""
    net, _ = _net(w, P, Q, F, cost_mult)
    days = pd.date_range(start, end, freq="D")
    return net.reindex(days).fillna(0.0)


def event_returns(events, P: pd.DataFrame, hold: int = HOLD) -> pd.Series:
    """Gross close-to-close hedged return per event (short coin, long BTC), information only (costs are in the book)."""
    out = {}
    for c, t in events:
        i = P.index.get_loc(t)
        j = min(len(P.index) - 1, i + hold)
        out[(c, t)] = -(P[c].iloc[j] / P[c].iloc[i] - 1.0) + (P[HEDGE].iloc[j] / P[HEDGE].iloc[i] - 1.0)
    return pd.Series(out, dtype=float)


def random_control(events, trig_elig: pd.DataFrame, P, Q, F, start, end, draws: int, seed: int, hold: int = HOLD) -> np.ndarray:
    """Each event moved to a uniformly random eligible date of the same coin in the window; same hold, hedge, costs."""
    rng = np.random.default_rng(seed)
    win = trig_elig.loc[start:end]
    cand = {c: win.index[win[c].to_numpy()] for c in {c for c, _ in events}}
    out = []
    for _ in range(draws):
        ev = [(c, cand[c][rng.integers(len(cand[c]))]) for c, _ in events if len(cand[c])]
        out.append(_sr(book(weights_from_events(ev, P.index, P.columns, hold), P, Q, F, start, end)))
    return np.asarray(out)


def _stats(net: pd.Series) -> Dict[str, Any]:
    sd = float(net.std())
    return {"psr": round(float(probabilistic_sharpe(net, 0.0)), 4) if sd > 1e-15 else 0.0,
            "dsr": round(float(deflated_sharpe(net, int(REGISTRY_TRIALS), FIRM_VAR_SR_365)), 4) if sd > 1e-15 else 0.0,
            "trials": int(REGISTRY_TRIALS)}


def evaluate(P, Q, F, fees, rev, start: str, end: str, *, draws: int = CONTROL_DRAWS, pbo: bool = True) -> Dict[str, Any]:
    """Every development clause on [start, end]. The caller hands panels that end at `end` (no later price in memory)."""
    trig = trigger_matrix(P, Q, fees, rev)
    ev = events_from_trigger(trig, start, end)
    w = weights_from_events(ev, P.index, P.columns)
    net = book(w, P, Q, F, start, end)
    rec: Dict[str, Any] = {"window": [start, end], "events": len(ev), "coins_with_events": len({c for c, _ in ev}),
                           "events_by_year": pd.Series([t.year for _, t in ev], dtype=int).value_counts().sort_index().to_dict() if ev else {},
                           "sharpe": _sr(net), "ann_return_pct": float(net.mean() * 365 * 100), **_stats(net)}
    rec["sharpe_double_cost"] = _sr(book(w, P, Q, F, start, end, 2.0))
    rec["sharpe_one_day_late"] = _sr(book(weights_from_events(ev, P.index, P.columns, delay=1), P, Q, F, start, end))
    er = event_returns(ev, P)
    rec["event_gross_mean_bp"] = float(er.mean() * 1e4) if len(er) else None
    rec["event_gross_t"] = float(er.mean() / er.std(ddof=1) * math.sqrt(len(er))) if len(er) > 2 and er.std() > 0 else None
    rec["event_hit_rate"] = float((er > 0).mean()) if len(er) else None
    eq = (1 + net).cumprod()
    rec["max_dd_pct"] = float((eq / eq.cummax() - 1).min() * 100)
    elig = eligible(P, Q, LIST_TOP)[0]
    rec["control_draws"], rec["control_p95"], rec["control_median"] = 0, None, None
    if ev and draws > 0:
        c = random_control(ev, elig, P, Q, F, start, end, draws, CONTROL_SEED)
        rec["control_draws"], rec["control_p95"], rec["control_median"] = int(draws), float(np.percentile(c, 95)), float(np.median(c))
    if pbo and ev:
        cols = {h: book(weights_from_events(events_from_trigger(trig, start, end, h), P.index, P.columns, h), P, Q, F, start, end) for h in HOLDS_PBO}
        rec["pbo"] = pbo_cscv(pd.concat(cols, axis=1).to_numpy(), 16)
        rec["pbo_hold_sharpes"] = {str(h): _sr(s) for h, s in cols.items()}
    return rec


def dev_clauses(rec: Mapping[str, Any]) -> Dict[str, bool]:
    return {"1_sharpe_ge_0.75": rec["sharpe"] >= DEV_BAR, "2_double_cost_gt_0": rec["sharpe_double_cost"] > 0,
            "3_one_day_late_gt_0": rec["sharpe_one_day_late"] > 0,
            "4_beats_control_p95": bool(rec["control_p95"] is not None and rec["sharpe"] > rec["control_p95"]),
            "5_events_ge_100": rec["events"] >= MIN_EVENTS,
            "6_pbo_lt_0.5": bool(rec.get("pbo") is not None and rec["pbo"]["pbo"] < PBO_MAX)}


def _cut(df: pd.DataFrame, end: str) -> pd.DataFrame:
    return df.loc[:end]


def run(root: Path, reports: Path, *, draws: int = CONTROL_DRAWS) -> Dict[str, Any]:
    root, reports = Path(root), Path(reports)
    out: Dict[str, Any] = {"schema": SCHEMA, "registration": REGISTRATION, "census": census(root)}
    P_all, Q_all, F_all = load_universe(root)
    if HEDGE not in P_all.columns:
        raise G2StudyError("no BTCUSDT in data/universe")
    # Development: every panel is cut at the development end before anything is computed.
    P, Q, F = (_cut(x, DEV_END) for x in (P_all, Q_all, F_all))
    fees = flow_panel(root / "fees" / "fees", P.index, P.columns)
    rev = flow_panel(root / "fees" / "revenue", P.index, P.columns)
    out["census"]["tokens_with_complete_windows_in_dev"] = int(signal_frames(P, fees, rev)["worst"].loc[DEV_START:DEV_END].notna().any().sum())
    out["proof"] = causality_proof(P, Q, fees, rev, pd.Timestamp("2023-07-01"), DEV_START, DEV_END)
    out["holdout_opened"] = False
    if not out["proof"]["passes"]:
        out["verdict"] = "REFUSED_CAUSALITY_PROOF_FAILED"
        return out
    dev = evaluate(P, Q, F, fees, rev, DEV_START, DEV_END, draws=draws)
    dev["clauses"] = dev_clauses(dev)
    out["development"] = dev
    if dev["events"] < MIN_EVENTS:
        out["verdict"] = "INSUFFICIENT_EVENTS"
    elif not all(dev["clauses"].values()):
        out["verdict"] = "FAIL_DEVELOPMENT"
    else:
        from .validation.holdout import open_once
        open_once(NAME, reports / OPENED_FILE, __file__)
        P, Q, F = (_cut(x, HOLD_END) for x in (P_all, Q_all, F_all))
        fees = flow_panel(root / "fees" / "fees", P.index, P.columns)
        rev = flow_panel(root / "fees" / "revenue", P.index, P.columns)
        hold = evaluate(P, Q, F, fees, rev, HOLD_START, HOLD_END, draws=0, pbo=False)
        hold["clauses"] = {"sharpe_ge_0.50": hold["sharpe"] >= HOLD_BAR, "double_cost_gt_0": hold["sharpe_double_cost"] > 0}
        out["holdout"] = hold
        out["verdict"] = "PASSES_HOLDOUT" if all(hold["clauses"].values()) else "FAIL_HOLDOUT"
    out["holdout_opened"] = "holdout" in out
    return out


def _default(o: Any) -> Any:
    if isinstance(o, (np.floating, np.integer)):
        return o.item()
    if isinstance(o, np.bool_):
        return bool(o)
    return str(o)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="apex.g2_protocol_reality_study")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("census")
    c.add_argument("--data-root", default="data")
    r = sub.add_parser("run")
    r.add_argument("--data-root", default="data")
    r.add_argument("--reports", default="reports")
    r.add_argument("--draws", type=int, default=CONTROL_DRAWS)
    a = ap.parse_args(argv)
    if a.cmd == "census":
        print(json.dumps(census(Path(a.data_root)), indent=1, default=_default))
        return 0
    res = run(Path(a.data_root), Path(a.reports), draws=a.draws)
    Path(a.reports, f"{NAME}.json").write_text(json.dumps(res, indent=1, default=_default), encoding="utf-8", newline="\n")
    d = res.get("development", {})
    print(f"{NAME}: {res.get('verdict')}  events {d.get('events')}  dev Sharpe {d.get('sharpe')}  2x {d.get('sharpe_double_cost')}  "
          f"late {d.get('sharpe_one_day_late')}  control p95 {d.get('control_p95')}  pbo {(d.get('pbo') or {}).get('pbo')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
