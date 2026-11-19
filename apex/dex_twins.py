"""Cluster 276: twin_tight's rule on every stock listed on two of Hyperliquid's builder dexes (docs/HL_EDGE.md section 104, registered
2026-11-19 before any of its data was recorded)

python -m apex.dex_twins      first read on the full-rate recording; writes reports/dex_twins.json

Section 75's twins (one company or index listed twice on the xyz dex) are the one family that has paid on real prices: twin_tight won
19 of 20. The same stock is also listed on other builder dexes: io (growth mode, the same low fees) and para (standard fees), 21 names
that are on xyz too (NVDA, AAPL, META, INTC, EWY, SKHX, SMH, AVGO, CRWD ...). Each has its own deployer, oracle and book, so their prices
can drift apart and must come back. cluster 65 (dex_gap) read these on 4-hour bars at the backtest's high assumed cost and lost; this
reads them at real quotes as section 75 did. The main recorder tapes only xyz, so from 2026-11-19 the full-rate recorder keeps every
quote and trade of these markets (state/fullrate/config.json); this converts them into the tape's layout and runs apex.twin_tape's
evaluate unchanged on the new pairs: twin_tape (1 % / 0.25 %, taker) for reference and twin_tight (0.30 % / 0.10 %, resting, crossing
after 5 min), the same baseline (median of 180 closed 4-hour bars), sizing, fees by each market's growth mode, funding, the 5-minute-late
and double-cost readings and the 30 random-side controls. With no recorded book, a taker fills at the touch.

Read as section 75: promising when net Sharpe is above 0.75, positive 5 minutes late and at double cost, above the controls' mean, with
10 closed trades at least. Promising pairs are scored forward on paper beside twin_tight; nothing trades on this read.
"""
from __future__ import annotations

import gzip
import io
import json
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

import pandas as pd

from . import hl_xyz as x
from . import twin_tape as T

SRC = Path("data/fullrate/hl")
DST = Path("state/research/dex_twins/tape")
CACHE = Path("state/research/dex_twins/cache")
REPORT = Path("reports/dex_twins.json")
DEXES = ("xyz", "io", "para")
READ_RULES = ("twin_tape", "twin_tight")


def cross_pairs(coins: Sequence[str]) -> List[Tuple[str, str]]:
    """Same name on two different builder dexes; xyz first where it is one of the two."""
    out = []
    for a, b in x.pairs_of([c for c in coins if c.split(":")[0] in DEXES]):
        if a.split(":")[0] == b.split(":")[0]:
            continue
        out.append((a, b) if a.startswith("xyz:") or not b.startswith("xyz:") else (b, a))
    return sorted(out)


def _read(p: Path) -> pd.DataFrame:
    try:
        with gzip.open(p, "rb") as f:
            return pd.read_csv(io.BytesIO(f.read()))
    except Exception:                       # the hour being written may end mid-line
        return pd.DataFrame()


def convert(coins: Sequence[str], src: Path = SRC, dst: Path = DST) -> Dict[str, int]:
    """The full-rate files into the tape's layout (kind/day/HH.csv.gz by the exchange's UTC hour), these coins only."""
    n = {}
    for kind, cols in (("bbo", ["time", "coin", "bid", "bid_sz", "ask", "ask_sz"]), ("trades", ["time", "coin", "side", "px", "sz", "tid"])):
        parts = [d for d in (_read(p) for p in sorted(Path(src).glob(f"*/{kind}-*.csv.gz"))) if len(d)]
        if not parts:
            continue
        df = pd.concat(parts, ignore_index=True)
        df = df[df["coin"].isin(coins)].rename(columns={"exch_ms": "time"})
        if kind == "trades":
            df = df.drop_duplicates(subset=["coin", "tid"])
        df = df.sort_values("time")
        hour = pd.to_datetime(df["time"], unit="ms").dt.floor("h")
        for h, g in df.groupby(hour):
            out = Path(dst) / kind / h.strftime("%Y-%m-%d") / f"{h:%H}.csv.gz"
            out.parent.mkdir(parents=True, exist_ok=True)
            g[cols].to_csv(out, index=False, compression="gzip")
        n[kind] = int(len(df))
    return n


def run(src: Path = SRC, dst: Path = DST, cache: Path = CACHE, end: pd.Timestamp = None) -> dict:
    cfg = json.loads(Path("state/fullrate/config.json").read_text(encoding="utf-8")) if Path("state/fullrate/config.json").exists() else {}
    pairs = cross_pairs(list(cfg.get("markets", {})))
    coins = sorted({c for p in pairs for c in p})
    rows = convert(coins, src, dst)
    saved = (T.PAIRS, T.COINS, T.RULES)
    try:
        T.PAIRS, T.COINS = tuple(pairs), tuple(coins)
        T.RULES = {k: v for k, v in saved[2].items() if k in READ_RULES}
        start = T.tape_start(dst)
        end = end or pd.Timestamp.now(tz="UTC").tz_localize(None).floor("h")
        res = T.evaluate(start, end, root=dst, cache=cache)
    finally:
        T.PAIRS, T.COINS, T.RULES = saved
    res.update({"pairs": [list(p) for p in pairs], "rows": rows})
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    for name, r in res["rules"].items():
        print(name, {k: v for k, v in r.items() if k not in ("trade_list", "what")})
    return res


if __name__ == "__main__":
    run()
