"""Execution meter: what the mainnet price did after each order the runners sent, and how much they really trade.

python -m apex.exec_meter            every runner's journal against the recorded tape
python -m apex.exec_meter --runner stack_max

Reads journals and the tape. No keys, no orders, nothing in the runners changes, and it adds no trial: it is a measurement.

Two numbers the backtests never had:
  markout   the mid one, five, fifteen and sixty minutes after an order, signed by the order's side, in bp. Above zero: the price kept going
            the order's way, so trading at once was right and waiting would have cost. Below zero: it came back, so the order was early.
            reports/maker_exec_251 found the turnover, not the order type, is the cost; this says whether the hour's timing adds to it.
  turnover  dollars traded a day over equity, a year. Every basis point saved on that is that many times a basis point of return.
Orders in one cycle share the market's move, so the cycle is the sample: the mean and its error are taken across cycles. A cycle's first
build of a new book is left out of the turnover. Coins the recorder does not follow cannot be measured and are counted as off tape.

REGISTERED READING (2026-11-11, written with 8 stack_max cycles seen: 15 and 60 minute markouts below zero, with errors as large as the means).
When stack_max has 60 rebalance cycles on tape, its 15-minute and 60-minute markouts are read once. If either has a cycle mean at or below
-3 errors, orders are being sent early, and a paper runner that waits that long before sending is registered as one cluster and run beside
the live one. Until then the figures are a measurement and no order is delayed. The runners' cycles overlap in time, so the rows of the table
are not separate evidence.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd

from apex import runner_names as _runner_names
from apex.tape_io import hour_path, read_path

EXEC = Path("state/hl_core_exec")
TAPE = Path("data/hl/tape")
STATE = Path("state/exec_meter")
RUNNERS = _runner_names.PAPER_RUNNERS   # the one list (2026-11-20 review); a runner without a journal is skipped
HORIZONS_S = (60, 300, 900, 3600)
MAX_QUOTE_AGE_S = 120        # a quote older than this is not the price at that moment
BUILD_TURNOVER = 0.5         # a cycle trading more than this share of equity is a build or a rebuild, not a rebalance


def orders(journal: Path) -> pd.DataFrame:
    """One row per filled order: cycle time (UTC), coin, side, dollars, equity."""
    rows = []
    if not Path(journal).exists():
        return pd.DataFrame(columns=["t", "coin", "side", "usd", "equity"])
    for line in Path(journal).read_text(encoding="utf-8").splitlines():
        try:
            j = json.loads(line)
        except ValueError:
            continue
        if not j.get("ran") or not j.get("equity"):
            continue
        side = {o["coin"]: (o["side"], o.get("mid")) for o in j.get("orders") or []}
        for f in j.get("fills") or []:
            q, px = f.get("filled_qty") or 0.0, f.get("avg_px")
            if f.get("ok") and q and f["coin"] in side:
                rows.append((pd.Timestamp(j["ran"]), f["coin"], side[f["coin"]][0], abs(q) * float(px or side[f["coin"]][1] or 0.0), float(j["equity"])))
    return pd.DataFrame(rows, columns=["t", "coin", "side", "usd", "equity"])


class Mids:
    """The tape's quoted mid by coin, read an hour at a time and kept, since many orders share an hour."""

    def __init__(self, tape: Path = TAPE):
        self.tape, self.hours = Path(tape), {}

    def _hour(self, h: pd.Timestamp) -> Dict[str, Tuple[np.ndarray, np.ndarray]]:
        if h not in self.hours:
            p = hour_path(self.tape, "bbo", f"{h:%Y-%m-%d}", f"{h:%H}")
            out = {}
            if p.exists():
                try:
                    b = read_path(p).dropna(subset=["bid", "ask"]).sort_values("time")
                    b["mid"] = (b["bid"] + b["ask"]) / 2
                    out = {c: (g["time"].to_numpy(), g["mid"].to_numpy()) for c, g in b.groupby("coin")}
                except (OSError, EOFError, ValueError):
                    out = {}
            self.hours[h] = out
        return self.hours[h]

    def at(self, coin: str, t: pd.Timestamp) -> float:
        """The last quoted mid at or before t, NaN if the tape has none within MAX_QUOTE_AGE_S."""
        ms = int(t.timestamp() * 1000)
        for h in (t.floor("h"), t.floor("h") - pd.Timedelta(hours=1)):
            times, mids = self._hour(h).get(coin, (None, None))
            if times is None:
                continue
            i = int(np.searchsorted(times, ms, side="right")) - 1
            if i >= 0:
                return float(mids[i]) if ms - times[i] <= MAX_QUOTE_AGE_S * 1000 else float("nan")
        return float("nan")


def markouts(o: pd.DataFrame, mids: Mids) -> pd.DataFrame:
    """Adds m60, m300, ... in bp: the signed move of the tape's mid from the order's time."""
    out = o.copy()
    base = [mids.at(c, t) for c, t in zip(o["coin"], o["t"])]
    out["on_tape"] = np.isfinite(base)
    for s in HORIZONS_S:
        later = [mids.at(c, t + pd.Timedelta(seconds=s)) for c, t in zip(o["coin"], o["t"])]
        out[f"m{s}"] = o["side"].to_numpy() * (np.array(later) / np.array(base) - 1) * 1e4
    return out


def _mean_se(x: pd.Series) -> Tuple[float, float]:
    x = x.dropna()
    return (float(x.mean()), float(x.std(ddof=1) / np.sqrt(len(x))) if len(x) > 1 else float("nan")) if len(x) else (float("nan"), float("nan"))


def summary(m: pd.DataFrame) -> dict:
    if not len(m):
        return {"orders": 0}
    cyc = m.groupby("t").agg(usd=("usd", "sum"), equity=("equity", "first"))
    cyc["share"] = cyc["usd"] / cyc["equity"]
    days = max((cyc.index.max() - cyc.index.min()).total_seconds() / 86400, 1e-9)
    rebal = cyc.iloc[1:]
    rebal = rebal[rebal["share"] <= BUILD_TURNOVER]
    out = {"orders": int(len(m)), "cycles": int(len(cyc)), "days": days, "usd": float(m["usd"].sum()), "on_tape_usd_share": float(m.loc[m["on_tape"], "usd"].sum() / m["usd"].sum()),
           "builds_left_out": int(len(cyc) - len(rebal)), "turnover_x_year": float(rebal["share"].sum() / days * 365) if len(rebal) and len(cyc) > 2 else float("nan"), "markout": {}}
    t = m[m["on_tape"]]
    for s in HORIZONS_S:
        col = f"m{s}"
        ok = t.dropna(subset=[col])
        by_cycle = (ok[col] * ok["usd"]).groupby(ok["t"]).sum() / ok["usd"].groupby(ok["t"]).sum()       # dollar-weighted within a cycle
        mean, se = _mean_se(by_cycle)
        out["markout"][str(s)] = {"bp": mean, "se": se, "cycles": int(by_cycle.notna().sum()), "orders": int(len(ok))}
    return out


def run(runners: Iterable[str] = RUNNERS, exec_dir: Path = EXEC, tape: Path = TAPE, state: Optional[Path] = STATE) -> Dict[str, dict]:
    mids, out = Mids(tape), {}
    for r in runners:
        o = orders(Path(exec_dir) / r / "journal.jsonl")
        if len(o):
            out[r] = summary(markouts(o, mids))
    if state is not None and out:
        Path(state).mkdir(parents=True, exist_ok=True)
        (Path(state) / "summary.json").write_text(json.dumps({"ran": str(pd.Timestamp.now(tz="UTC")), "runners": out}, indent=1, default=str), encoding="utf-8")
    return out


def lines(res: Dict[str, dict]) -> List[str]:
    out = ["Execution meter: the mainnet mid after each order, signed by its side (above zero: it kept going; below: it came back). Mean across cycles, with its error.",
           f"{'Runner':10} {'cycles':>6} {'orders':>6} {'on tape':>8} {'turnover x/yr':>13} " + " ".join(f"{f'+{s // 60}m bp':>14}" for s in HORIZONS_S)]
    for r, s in res.items():
        if not s.get("orders"):
            continue
        marks = " ".join(f"{s['markout'][str(h)]['bp']:>+7.1f} ({s['markout'][str(h)]['se']:>4.1f})" for h in HORIZONS_S)
        turn = f"{s['turnover_x_year']:>13.0f}" if np.isfinite(s["turnover_x_year"]) else f"{'n/a':>13}"
        out.append(f"{r:10} {s['cycles']:>6} {s['orders']:>6} {s['on_tape_usd_share']:>8.0%} {turn} {marks}")
    out.append("  Turnover leaves out builds (a cycle trading over half of equity) and each runner's first cycle. A handful of cycles says little: read the error.")
    return out


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    a.add_argument("--runner")
    x = a.parse_args()
    print("\n".join(lines(run((x.runner,) if x.runner else RUNNERS))))
