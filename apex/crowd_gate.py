"""crowd_gate: the shared positioning of large wallets as a gate on bayes_band's BTC and ETH legs. Rules: docs/pending/crowd_gate.md.

python -m apex.crowd_gate download                fetch the fills of cluster 39's eligible wallets (network; appends, never rewrites)
python -m apex.crowd_gate run                     development: 2026-05-15 to 2026-11-20 (a precondition)
python -m apex.crowd_gate run --open-holdout      the forward reading at 12 weeks from registration, once, only if development passed

Why. Cluster 39 found that the best, the worst and random large wallets were all right over seven months: what paid was their shared
positioning, not skill. So the crowd's net position is used as a gate, not followed: bayes_band's BTC and ETH legs are held only while the
net position of all 39's eligible wallets in that coin has the same sign as the leg; otherwise the leg is flat. Different from copy_book (284,
mirrors vetted wallets) and whale_exit (281, exits when the best wallets leave).

Reused, unchanged: hl_wallets.wallet_scores (39's eligibility: $25k at T0, 180 days, 20 PnL points), hl_wallets.positions (positions rebuilt
from fills, each fill carrying the position before it), hl_wallets.CLIP (+/-3 of account value a wallet), hl_data.fills (the venue's fills by
time); the trend legs from estate_shadow.bayes_band_book on Hyperliquid's own 1-hour candles, as the paper record trades them, costed by
bayes_band_audit.components and net (4.5 bp a side, Hyperliquid funding); the control's spells from hl_more.random_spells.
hl_wallets.exposure is the same sum over wallets, but it reads cluster 39's own fills folder; this study keeps its own (data/hl/crowd_fills),
so cluster 39's registered later look (delete its folder on or after 2027-05-01 and refetch) is not disturbed.

Nothing here sends an order, reads a key or writes anything a book reads. It writes data/hl/crowd_fills and reports/crowd_gate_<time>.json.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from . import bayes_band_audit as ba
from . import hl_data
from . import hl_wallets as hw
from . import strat_lab as sl
from .fund import estate_shadow as es
from .hl_edge import T0
from .hl_more import random_spells

NAME = "crowd_gate"
COINS = ("BTC", "ETH")
FILLS = Path("data/hl/crowd_fills")
DEV = (pd.Timestamp("2026-05-15"), pd.Timestamp("2026-11-20"))     # T0 is 2026-04-15; Hyperliquid's hourly candles here start about 2026-04-22
FORWARD_START = pd.Timestamp("2026-11-21")
WEEKS = 12
LAG = pd.Timedelta(hours=2)          # a 4-hour bar stamped s closes at s + 4 h; the crowd used is the hour ending s + 3 h, known an hour before
CONTROL_DRAWS, SEED = 100, 39_284
OPENED = Path("reports/crowd_gate_holdouts_opened.txt")
REPORTS = Path("reports")


# ------------------------------------------------------------------------------------------------ the crowd
def _ms(t: pd.Timestamp) -> int:
    return int(pd.Timestamp(t).timestamp() * 1000)


def download(root: Optional[Path] = None, get: Optional[Callable[[str, int], Optional[List[dict]]]] = None,
             scores: Optional[Callable[[], pd.DataFrame]] = None, now: Optional[pd.Timestamp] = None) -> dict:
    """The first call freezes the wallet list (39's eligible wallets and their account value at T0) and fetches each one's fills from T0; a
    wallet whose fills since T0 overflow the venue's 10,000 is dropped, as 39 dropped them. Later calls fetch only what is new and append it.
    A wallet whose new fills overflow is marked stale from its last kept fill and counts as unknown (zero) from then on."""
    root = Path(root) if root is not None else FILLS
    get = get or hl_data.fills
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    root.mkdir(parents=True, exist_ok=True)
    listing = root / "wallets.csv"
    if not listing.exists():
        s = (scores or hw.wallet_scores)()
        s[["av0"]].to_csv(listing)
    W = pd.read_csv(listing, index_col=0)
    meta_p = root / "meta.json"
    meta = json.loads(meta_p.read_text(encoding="utf-8")) if meta_p.exists() else {"dropped": [], "stale_from": {}}
    for a in W.index:
        if a in meta["dropped"] or a in meta["stale_from"]:
            continue
        p = root / f"{a}.json"
        old = json.loads(p.read_text(encoding="utf-8")) if p.exists() else None
        start = _ms(T0) if old is None else (max(f["time"] for f in old) + 1 if old else _ms(T0))
        new = get(a, start)
        if new is None:
            if old is None:
                meta["dropped"].append(a)
            else:
                meta["stale_from"][a] = start - 1
            continue
        p.write_text(json.dumps((old or []) + new), encoding="utf-8")
    meta["fetched_through"] = str(now)
    meta["wallets"] = int(len(W))
    meta_p.write_text(json.dumps(meta, indent=1), encoding="utf-8")
    return meta


def crowd(P: pd.DataFrame, root: Optional[Path] = None) -> Tuple[pd.DataFrame, dict]:
    """Per coin and hour: the mean over the kept wallets of position value over account value at T0, each clipped at +/-3 (cluster 39's
    measure, as hl_wallets.exposure sums it). A stale wallet counts zero from the hour after its last kept fill."""
    root = Path(root) if root is not None else FILLS
    W = pd.read_csv(root / "wallets.csv", index_col=0)
    meta = json.loads((root / "meta.json").read_text(encoding="utf-8"))
    total = pd.DataFrame(0.0, index=P.index, columns=P.columns)
    kept = 0
    for a in W.index:
        p = root / f"{a}.json"
        if a in meta["dropped"] or not p.exists():
            continue
        x = (hw.positions(json.loads(p.read_text(encoding="utf-8")), list(P.columns), P.index) * P / float(W.loc[a, "av0"])).clip(-hw.CLIP, hw.CLIP).fillna(0.0)
        if a in meta["stale_from"]:
            x[x.index > pd.Timestamp(meta["stale_from"][a], unit="ms").floor("h")] = 0.0
        total += x
        kept += 1
    return total / max(kept, 1), {"listed": int(len(W)), "kept": kept, "dropped": len(meta["dropped"]), "stale": len(meta["stale_from"]),
                                  "fetched_through": meta.get("fetched_through")}


# ------------------------------------------------------------------------------------------------ the gate
def crowd_at(d: pd.DataFrame, E: pd.Series) -> pd.Series:
    """The crowd's net position each 4-hour bar's decision may use: the hour stamped open + 2 h (the hour ending open + 3 h), known an hour
    before the close at open + 4 h. The latest such hour at or before it, if one is missing."""
    return E.sort_index().reindex(d.index + LAG, method="ffill").set_axis(d.index)


def gate_shut(w: pd.Series, at: pd.Series) -> pd.Series:
    """True where the leg holds a side the crowd does not share (a crowd of exactly zero, or unknown, shares no side)."""
    return (w != 0) & (np.sign(at.fillna(0.0)) != np.sign(w))


def gated(w: pd.Series, shut: pd.Series) -> pd.Series:
    return w.where(~shut, 0.0)


def control_shut(w: pd.Series, shut: pd.Series, rng: np.random.Generator) -> pd.Series:
    """The same number of held bars shut, in spells of the same lengths, placed at random among the bars the leg holds (hl_more.random_spells
    on the held bars only), so the control removes as much time in the market as the gate."""
    held = (w != 0).to_numpy()
    out = np.zeros(len(w), dtype=bool)
    if held.any():
        m = pd.DataFrame({"x": shut.to_numpy()[held].astype(float)})
        out[np.flatnonzero(held)] = random_spells(m, rng)["x"].to_numpy() != 0
    return pd.Series(out, index=w.index)


def legs(hrs: Dict[str, pd.DataFrame]) -> Dict[Tuple[str, int], Tuple[pd.DataFrame, pd.Series]]:
    return {(c, n): es.bayes_band_book(hrs[c], n) for c in COINS if c in hrs for n in es.BAYES_BAND_LENGTHS}


def book(L, fund: Dict[str, pd.Series], days: pd.DatetimeIndex, shut: Optional[Dict] = None) -> pd.Series:
    """Daily net of the legs (2 coins x 3 lengths, fixed slots), each with its shut bars flat."""
    tot = pd.Series(0.0, index=days)
    for k, (d, w) in L.items():
        x = w if shut is None else gated(w, shut[k])
        tot = tot.add(ba.net(ba.components(d, x, fund.get(k[0])).reindex(days, fill_value=0.0)), fill_value=0.0)
    return tot / (len(COINS) * len(es.BAYES_BAND_LENGTHS))


def max_dd(r: pd.Series) -> float:
    eq = (1 + r).cumprod()
    return float((eq / eq.cummax() - 1).min()) if len(r) else 0.0


def measure(L, fund, E: pd.DataFrame, days: pd.DatetimeIndex, draws: int = CONTROL_DRAWS, seed: int = SEED) -> dict:
    shut = {k: gate_shut(w, crowd_at(d, E[k[0]])) for k, (d, w) in L.items()}
    a, b = book(L, fund, days, shut), book(L, fund, days)
    rng = np.random.default_rng(seed)
    ctrl = [sl.sharpe(book(L, fund, days, {k: control_shut(w, shut[k], rng) for k, (d, w) in L.items()})) for _ in range(draws)]
    held = sum(int((w != 0).sum()) for d, w in L.values())
    return {"days": int(len(days)), "gated": {"sharpe": round(sl.sharpe(a), 3), "max_dd": round(max_dd(a), 4), "total": round(float(a.sum()), 4)},
            "ungated": {"sharpe": round(sl.sharpe(b), 3), "max_dd": round(max_dd(b), 4), "total": round(float(b.sum()), 4)},
            "share_of_held_bars_shut": round(sum(int(s.sum()) for s in shut.values()) / held, 3) if held else 0.0,
            "control_p95": round(float(np.percentile(ctrl, 95)), 3) if ctrl else None, "control_mean": round(float(np.mean(ctrl)), 3) if ctrl else None}


def passes(m: dict) -> bool:
    """The draft's bar: Sharpe above the ungated legs', drawdown no larger, above the random-spell control's 95th percentile."""
    g, u = m["gated"], m["ungated"]
    return m["control_p95"] is not None and g["sharpe"] > u["sharpe"] and g["max_dd"] >= u["max_dd"] and g["sharpe"] > m["control_p95"]


# ------------------------------------------------------------------------------------------------ the run
def load_live(root: Path = es.HOURS_DIR) -> Tuple[Dict[str, pd.DataFrame], Dict[str, pd.Series]]:
    hrs = {c: pd.read_parquet(Path(root) / f"{c}_1h.parquet") for c in COINS if (Path(root) / f"{c}_1h.parquet").exists()}
    return hrs, {c: es._hl_funding(c) for c in hrs}


def prices(hrs: Dict[str, pd.DataFrame]) -> pd.DataFrame:
    """Hourly closes stamped by the bar's open: the price at the end of the hour the position is stamped with."""
    return pd.concat({c: h["close"] for c, h in hrs.items()}, axis=1).sort_index()


def final_day(L, fund, fetched_through: Optional[str], now: pd.Timestamp) -> pd.Timestamp:
    """The first day that can still change: the paper record's rule on bars and funding, and no later than the last fills fetched."""
    cut = min(es.final_from(now, [d.index[-1] for d, w in L.values() if len(d)]), es.final_from(now, [f.index[-1] for f in fund.values() if len(f)]))
    return min(cut, pd.Timestamp(fetched_through).floor("D")) if fetched_through else cut


def _note_opened(name: str = NAME, path: Optional[Path] = None) -> None:
    path = Path(path) if path is not None else OPENED
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and name in path.read_text(encoding="utf-8").split():
        print(f"note: {name}'s forward reading was opened before, so this repeats the same numbers and is not new evidence", flush=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(name + "\n")


def run(open_holdout: bool = False, live_fn: Optional[Callable] = None, fills: Optional[Path] = None, now: Optional[pd.Timestamp] = None,
        draws: int = CONTROL_DRAWS, opened: Optional[Path] = None) -> dict:
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    out: dict = {"study": NAME, "registered": "docs/pending/crowd_gate.md (2026-11-20, before any run)",
                 "development_dates": [str(DEV[0].date()), str(DEV[1].date())], "forward_start": str(FORWARD_START.date()), "holdout": None}
    if not (Path(fills or FILLS) / "meta.json").exists():
        out.update(development={"refused": "no fills: run 'python -m apex.crowd_gate download' first", "passes": False}, verdict="FAIL")
        if open_holdout:
            out["holdout"] = {"refused": "development did not pass, so the forward reading stays locked"}
        print(f"{NAME}: {out['development']['refused']}", flush=True)
        return out
    hrs, fund = (live_fn or load_live)()
    L = legs(hrs)
    E, cover = crowd(prices(hrs), fills)
    final = final_day(L, fund, cover["fetched_through"], now)
    out["wallets"] = cover
    dev_days = pd.date_range(DEV[0], min(DEV[1], final - pd.Timedelta(days=1)), freq="D")
    if final <= DEV[1]:
        out["development"] = {"refused": f"development needs final days through {DEV[1].date()}; final through {(final - pd.Timedelta(days=1)).date()}", "passes": False}
    else:
        dev = measure(L, fund, E, dev_days, draws)
        out["development"] = {**dev, "passes": passes(dev)}
    ok = bool(out["development"]["passes"])
    d = out["development"]
    print(f"{NAME} development: " + (d["refused"] if "refused" in d else
          f"gated SR {d['gated']['sharpe']:.2f} DD {d['gated']['max_dd']:.1%}, ungated SR {d['ungated']['sharpe']:.2f} DD {d['ungated']['max_dd']:.1%}, "
          f"control p95 {d['control_p95']:.2f}, {d['share_of_held_bars_shut']:.0%} of held bars shut")
          + f". {'PASSES development' if ok else 'fails development: the forward reading stays locked'}", flush=True)
    weeks = max(0.0, (final - FORWARD_START) / pd.Timedelta(weeks=1))
    if open_holdout and not ok:
        out["holdout"] = {"refused": "development did not pass, so the forward reading stays locked"}
    elif open_holdout and weeks < WEEKS:
        out["holdout"] = {"refused": f"{weeks:.1f} of {WEEKS} forward weeks are final; nothing read"}
    elif open_holdout:
        _note_opened(path=opened)
        f = measure(L, fund, E, pd.date_range(FORWARD_START, final - pd.Timedelta(days=1), freq="D"), draws)
        out["holdout"] = {**f, "weeks": round(weeks, 1), "passes": passes(f)}
        print(f"{NAME} FORWARD ({weeks:.1f} weeks): gated SR {f['gated']['sharpe']:.2f}, ungated {f['ungated']['sharpe']:.2f}, control p95 {f['control_p95']:.2f}. "
              f"{'PASSES' if out['holdout']['passes'] else 'fails'}", flush=True)
    if out["holdout"] and "refused" in out["holdout"]:
        print(out["holdout"]["refused"], flush=True)
    out["verdict"] = "PASS" if ok and out["holdout"] and out["holdout"].get("passes") else ("PASSES DEVELOPMENT" if ok else "FAIL")
    return out


def write_report(out: dict, root: Optional[Path] = None, now: Optional[pd.Timestamp] = None) -> Path:
    root = Path(root) if root is not None else REPORTS
    now = now if now is not None else pd.Timestamp.now(tz="UTC")
    root.mkdir(parents=True, exist_ok=True)
    p = root / f"{out['study']}_{now.strftime('%Y%m%dT%H%M%SZ')}.json"
    p.write_text(json.dumps(out, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o)), encoding="utf-8")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["run", "download"])
    ap.add_argument("--open-holdout", nargs="?", const=NAME, default=None, choices=[NAME],
                    help="the research queue passes its reading name after it: 'crowd_gate holdout crowd_gate'")
    a = ap.parse_args(argv)
    if a.cmd == "download":
        m = download()
        print(f"{NAME} download: {m['wallets']} wallets listed, {len(m['dropped'])} dropped (fills since T0 over 10,000), {len(m['stale_from'])} stale, "
              f"through {m['fetched_through']}", flush=True)
        return 0
    out = run(open_holdout=bool(a.open_holdout))
    print(f"report: {write_report(out)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
