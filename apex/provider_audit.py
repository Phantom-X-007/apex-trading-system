"""What is an account really doing? Reads a trade history and looks for what a leaderboard return hides.

python -m apex.provider_audit history.csv          a MetaTrader or copy-trading export, one row per closed trade
python -m apex.provider_audit --hl 0xADDRESS       a Hyperliquid wallet's public fills

Reads files and public data only. It places no orders and cannot follow anyone.
"""
from __future__ import annotations

import argparse
import json
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

MERGE_S = 60                 # one order fills in many pieces
MIN_AGE_DAYS = 365
MIN_CYCLES = 100
AVG_DOWN_SHARE = 0.5
ESCALATION = 1.3
GRID_ADDS = 3
GRID_SHARE = 0.10
TAIL_WIN_RATE = 0.75
TAIL_RATIO = 10.0
MIN_ADDS = 20
EPS = 1e-9
NAMES = {"time": ["time", "open time", "opentime", "open_time", "date", "open date"], "close_time": ["close time", "closetime", "close_time", "close date"],
         "symbol": ["symbol", "item", "instrument", "asset"], "type": ["type", "side", "direction", "action"], "size": ["volume", "size", "lots", "lot", "quantity", "qty"],
         "open_px": ["open price", "openprice", "open_price", "entry price", "price"], "close_px": ["close price", "closeprice", "close_price", "exit price"], "profit": ["profit", "pnl", "net profit", "p/l"]}


def merge_fills(f: pd.DataFrame) -> pd.DataFrame:
    """Columns time, symbol, side (+1 or -1), size, px. Pieces of one order become one fill at their average price."""
    f = f.sort_values("time").reset_index(drop=True)
    out = []
    for (sym, side), g in f.groupby(["symbol", "side"], sort=False):
        block = (g["time"].diff().dt.total_seconds().fillna(0) > MERGE_S).cumsum()
        for _, b in g.groupby(block):
            size = b["size"].sum()
            out.append({"time": b["time"].iloc[0], "symbol": sym, "side": side, "size": size, "px": (b["px"] * b["size"]).sum() / size})
    return pd.DataFrame(out).sort_values("time").reset_index(drop=True)


def cycles(f: pd.DataFrame, start: Optional[Dict[str, float]] = None) -> pd.DataFrame:
    """Walks each symbol from flat to flat. A cycle records its profit, adds, losing adds, size growth and worst unrealised loss at any fill."""
    rows = []
    for sym, g in f.groupby("symbol", sort=False):
        pos, avg, pnl, adds, under, last, grow, worst, opened = 0.0, 0.0, 0.0, 0, 0, 0.0, [], 0.0, None
        if start and abs(start.get(sym, 0.0)) > EPS:      # already open when the history began: priced at its first fill, so its profit is understated
            pos, avg, opened, last = start[sym], float(g["px"].iloc[0]), g["time"].iloc[0], abs(start[sym])
        for t, side, size, px in zip(g["time"], g["side"], g["size"], g["px"]):
            q = side * size
            if abs(pos) <= EPS:
                pos, avg, pnl, adds, under, last, grow, worst, opened = q, px, 0.0, 0, 0, size, [], 0.0, t
                continue
            if np.sign(q) == np.sign(pos):
                adds += 1
                if (px - avg) * np.sign(pos) < 0:
                    under += 1
                    if last > 0:
                        grow.append(size / last)
                worst = min(worst, (px - avg) * pos)
                avg = (avg * abs(pos) + px * size) / (abs(pos) + size)
                pos += q
                last = size
                continue
            worst = min(worst, (px - avg) * pos)
            closed = min(size, abs(pos))
            pnl += (px - avg) * closed * np.sign(pos)
            pos += np.sign(q) * closed
            left = size - closed
            if abs(pos) <= EPS * max(1.0, size):
                rows.append({"symbol": sym, "opened": opened, "closed": t, "pnl": pnl, "adds": adds, "under": under, "growth": list(grow), "worst": worst})
                pos, pnl = 0.0, 0.0
                if left > EPS:                            # flipped through flat: the rest opens the next cycle
                    pos, avg, adds, under, last, grow, worst, opened = np.sign(q) * left, px, 0, 0, left, [], 0.0, t
    return pd.DataFrame(rows, columns=["symbol", "opened", "closed", "pnl", "adds", "under", "growth", "worst"])


def audit(f: pd.DataFrame, start: Optional[Dict[str, float]] = None) -> dict:
    f = merge_fills(f)
    c = cycles(f, start)
    days = (f["time"].iloc[-1] - f["time"].iloc[0]) / pd.Timedelta(days=1) if len(f) else 0.0
    out: dict = {"days": round(float(days), 1), "fills": int(len(f)), "cycles": int(len(c)), "flags": []}
    if not len(c):
        out["flags"].append("NO CLOSED TRADES")
        out["verdict"] = "CANNOT JUDGE"
        return out
    wins, losses = c[c["pnl"] > 0]["pnl"], c[c["pnl"] <= 0]["pnl"]
    adds, under = int(c["adds"].sum()), int(c["under"].sum())
    growth = [x for g in c["growth"] for x in g]
    hold = (c["closed"] - c["opened"]) / pd.Timedelta(hours=1)
    held_w, held_l = hold[c["pnl"] > 0].median(), hold[c["pnl"] <= 0].median()
    by_symbol = c.groupby("symbol")["pnl"].apply(lambda x: x.abs().sum())
    avg_win = float(wins.mean()) if len(wins) else 0.0
    worst = float(c["pnl"].min())
    out.update({"win_rate": round(float((c["pnl"] > 0).mean()), 3), "avg_win": round(avg_win, 2), "avg_loss": round(float(losses.mean()) if len(losses) else 0.0, 2), "worst_trade": round(worst, 2),
                "worst_vs_avg_win": round(abs(worst) / avg_win, 1) if avg_win > 0 else None, "profit_factor": round(float(wins.sum() / -losses.sum()), 2) if losses.sum() < 0 else None,
                "total_pnl": round(float(c["pnl"].sum()), 2), "losing_add_share": round(under / adds, 3) if adds else 0.0, "size_growth_on_losing_adds": round(float(np.median(growth)), 2) if growth else None,
                "deep_cycle_share": round(float((c["under"] >= GRID_ADDS).mean()), 3), "worst_unrealised": round(float(c["worst"].min()), 2), "unrealised_vs_worst_closed": round(float(c["worst"].min()) / worst, 1) if worst < 0 else None,
                "hours_held_winner": round(float(held_w), 1) if pd.notna(held_w) else None, "hours_held_loser": round(float(held_l), 1) if pd.notna(held_l) else None,
                "top_symbol": by_symbol.idxmax(), "top_symbol_share": round(float(by_symbol.max() / by_symbol.sum()), 3) if by_symbol.sum() > 0 else 0.0})
    fl = out["flags"]
    if days < MIN_AGE_DAYS:
        fl.append(f"YOUNG: {days:.0f} days, under {MIN_AGE_DAYS}")
    if len(c) < MIN_CYCLES:
        fl.append(f"FEW TRADES: {len(c)}, under {MIN_CYCLES}")
    if adds >= MIN_ADDS and under / adds >= AVG_DOWN_SHARE:
        fl.append(f"AVERAGES DOWN: {under / adds:.0%} of adds were into a loss")
    if growth and len(growth) >= MIN_ADDS and np.median(growth) >= ESCALATION:
        fl.append(f"MARTINGALE: losing adds grow {np.median(growth):.2f}x")
    if len(c) >= MIN_CYCLES / 5 and (c["under"] >= GRID_ADDS).mean() >= GRID_SHARE:
        fl.append(f"GRID: {(c['under'] >= GRID_ADDS).mean():.0%} of cycles added {GRID_ADDS}+ times into a loss")
    if (c["pnl"] > 0).mean() >= TAIL_WIN_RATE and avg_win > 0 and abs(worst) >= TAIL_RATIO * avg_win:
        fl.append(f"HIDDEN TAIL: wins {(c['pnl'] > 0).mean():.0%} of the time, worst loss is {abs(worst) / avg_win:.0f}x the average win")
    kinds = {x.split(":")[0] for x in fl}
    if kinds & {"MARTINGALE", "HIDDEN TAIL"}:
        out["verdict"] = "DANGEROUS"
    elif kinds & {"AVERAGES DOWN", "GRID"}:          # on 117 real wallets these alone did not lose more often, so they are a prompt to look, not a finding
        out["verdict"] = "ADDS INTO LOSSES, CHECK THE SIZING"
    elif kinds & {"YOUNG", "FEW TRADES"}:
        out["verdict"] = "TOO LITTLE HISTORY"
    else:
        out["verdict"] = "NOTHING FOUND, WORTH STUDYING"
    return out


def _column(df: pd.DataFrame, key: str, required: bool = True) -> Optional[str]:
    low = {str(c).strip().lower(): c for c in df.columns}
    for name in NAMES[key]:
        if name in low:
            return low[name]
    if required:
        raise ValueError(f"no {key} column; expected one of {NAMES[key]}, found {list(df.columns)}")
    return None


def from_roundtrips(df: pd.DataFrame) -> pd.DataFrame:
    """One row per closed trade, as MetaTrader and most copy platforms export it. Balance, deposit and pending-order rows are dropped."""
    ty = df[_column(df, "type")].astype(str).str.strip().str.lower()
    keep = ty.isin(["buy", "sell", "long", "short"])
    d = df[keep]
    side = np.where(ty[keep].isin(["buy", "long"]), 1, -1)
    size = pd.to_numeric(d[_column(d, "size")], errors="coerce")
    t0 = pd.to_datetime(d[_column(d, "time")], errors="coerce")
    t1 = pd.to_datetime(d[_column(d, "close_time")], errors="coerce")
    p0 = pd.to_numeric(d[_column(d, "open_px")], errors="coerce")
    p1 = pd.to_numeric(d[_column(d, "close_px")], errors="coerce")
    sym = d[_column(d, "symbol")].astype(str)
    ok = size.notna() & t0.notna() & t1.notna() & p0.notna() & p1.notna()
    opens = pd.DataFrame({"time": t0, "symbol": sym, "side": side, "size": size, "px": p0})[ok]
    shut = pd.DataFrame({"time": t1, "symbol": sym, "side": -side, "size": size, "px": p1})[ok]
    return pd.concat([opens, shut]).sort_values("time", kind="stable").reset_index(drop=True)


def from_hl_fills(fl: List[dict]) -> tuple:
    if not fl:
        return pd.DataFrame(columns=["time", "symbol", "side", "size", "px"]), {}
    d = pd.DataFrame(fl)
    d = d[~d["coin"].astype(str).str.startswith("@") & ~d["coin"].astype(str).str.contains("/")].sort_values("time")
    f = pd.DataFrame({"time": pd.to_datetime(d["time"], unit="ms"), "symbol": d["coin"], "side": np.where(d["side"] == "B", 1, -1), "size": d["sz"].astype(float), "px": d["px"].astype(float)})
    start = {c: float(g["startPosition"].iloc[0]) for c, g in d.groupby("coin")}
    return f.reset_index(drop=True), start


if __name__ == "__main__":
    a = argparse.ArgumentParser(description="Audit an account's trade history.")
    a.add_argument("file", nargs="?")
    a.add_argument("--hl")
    x = a.parse_args()
    if x.hl:
        from .hl_data import fills
        f, st = from_hl_fills(fills(x.hl, 0) or [])
        print(json.dumps(audit(f, st), indent=1, default=str))
    else:
        print(json.dumps(audit(from_roundtrips(pd.read_csv(x.file))), indent=1, default=str))
