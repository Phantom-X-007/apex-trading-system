"""Fetch and cache the public data for the two inefficiency studies (read-only; no keys, no orders).

  python scripts/inefficiency_fetch.py binance1 --root <data>   Study 1: Binance funding + 1m premium/mark/index/klines (U20),
                                                                funding + 1h premium for every HL/Binance overlap coin, USDCUSDT 1d
  python scripts/inefficiency_fetch.py hl1 --root <data>        Study 1: HL fundingHistory (rate, premium) and 15m/1h candles (U20)
  python scripts/inefficiency_fetch.py tape --root <data> --tape <data>/hl/tape   split the recorded HL tape per coin and day
  python scripts/inefficiency_fetch.py binance2 --root <data>   Study 2: Binance aggTrades (trade by trade) and 5m OI metrics

Output under <root>/inefficiency/ (gitignored with data/). HL requests go through apex.ratelimit; from a worktree set
APEX_RATELIMIT_DIR to the main checkout's state/ratelimit so the live machine's budget is shared.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import pandas as pd

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from apex.strategies import inefficiency_data as D  # noqa: E402

NOV_DAYS = [d.strftime("%Y-%m-%d") for d in pd.date_range("2026-11-01", "2026-11-25")]
TAPE_DAYS2 = [d.strftime("%Y-%m-%d") for d in pd.date_range("2026-11-05", "2026-11-25")]
KINDS = ("premiumIndexKlines", "markPriceKlines", "indexPriceKlines", "klines")


def _save(df: pd.DataFrame, p: Path) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    df.to_parquet(tmp)
    tmp.replace(p)


def overlap_coins() -> list:
    meta = D.hl_post({"type": "meta"})
    return [u["name"] for u in meta["universe"] if not u.get("isDelisted") and ":" not in u["name"]]


def binance1(root: Path) -> None:
    out = root / "inefficiency" / "binance"
    jobs = [(k, D.binance_symbol(c)) for c in D.U20 for k in KINDS]

    def kl(job):
        k, s = job
        p = out / k / f"{s}.parquet"
        if not p.exists():
            _save(D.binance_klines(k, s, D.MONTHS, NOV_DAYS), p)
        return job

    for j in D.parallel_map(kl, jobs, 16):
        print("klines", *j, flush=True)
    coins = overlap_coins()

    def fu(c):
        s = D.binance_symbol(c)
        p = out / "fundingRate" / f"{s}.parquet"
        if not p.exists():
            f = D.binance_funding(s, D.MONTHS)
            if len(f):
                _save(f, p)
                q = out / "premium1h" / f"{s}.parquet"
                if not q.exists():
                    _save(D.binance_klines("premiumIndexKlines", s, D.MONTHS, NOV_DAYS, interval="1h"), q)
        return c

    D.parallel_map(fu, coins, 16)
    _save(D.binance_spot_daily("USDCUSDT", D.MONTHS, NOV_DAYS), out / "spot" / "USDCUSDT_1d.parquet")
    (out / "overlap_coins.json").write_text(json.dumps(coins))
    print("binance1 done", len(coins), flush=True)


def hl1(root: Path, coins=None) -> None:
    out = root / "inefficiency" / "hl"
    start = int(pd.Timestamp("2025-11-01").timestamp() * 1000)
    end = int(pd.Timestamp("2026-11-26").timestamp() * 1000)
    for c in coins or D.U20:
        p = out / "funding" / f"{c}.parquet"
        if not p.exists():
            _save(D.hl_funding(c, start, end), p)
        for iv in ("15m", "1h"):
            q = out / f"candles_{iv}" / f"{c}.parquet"
            if not q.exists():
                _save(D.hl_candles(c, iv, start, end), q)
        print("hl", c, flush=True)


def tape(root: Path, tape_dir: Path) -> None:
    out = root / "inefficiency" / "tape"
    coins = sorted(set(D.U20) | set(D.CASCADE10))
    res = D.extract_tape(tape_dir, out, ("trades", "bbo", "ctx"), coins, workers=12)
    res.update(D.extract_tape(tape_dir, out, ("book",), D.CASCADE10, workers=6))
    (out / "extract_log.json").write_text(json.dumps(res))
    print("tape done", len(res), flush=True)


def binance2(root: Path) -> None:
    out = root / "inefficiency" / "binance_tape"
    jobs = [(D.binance_symbol(c), d) for c in D.CASCADE10 for d in TAPE_DAYS2]

    def one(job):
        s, d = job
        p = out / "aggtrades" / s / f"{d}.parquet"
        if not p.exists():
            a = D.binance_aggtrades_day(s, d)
            if a is not None:
                _save(a, p)
        q = out / "metrics" / s / f"{d}.parquet"
        if not q.exists():
            m = D.binance_metrics_day(s, d)
            if m is not None:
                _save(m, q)
        return job

    for j in D.parallel_map(one, jobs, 6):
        print("agg", *j, flush=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["binance1", "hl1", "tape", "binance2"])
    ap.add_argument("--root", default=str(REPO / "data"))
    ap.add_argument("--tape", default=str(REPO / "data" / "hl" / "tape"))
    a = ap.parse_args(argv)
    t0 = time.time()
    root = Path(a.root)
    {"binance1": lambda: binance1(root), "hl1": lambda: hl1(root), "tape": lambda: tape(root, Path(a.tape)),
     "binance2": lambda: binance2(root)}[a.cmd]()
    print(f"{a.cmd} {time.time() - t0:.0f}s", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
