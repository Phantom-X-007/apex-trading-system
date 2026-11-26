"""Forward liquidation map for Hyperliquid (Study 2, H4; docs/pending/inefficiency_liquidation_cascades.md).

Read-only, public data, no keys, no orders. For positioning and liquidity provision only: forcing liquidations is manipulation and out
of scope.

  snapshot   addresses seen in the last 24 h of the recorded HL tape (buyer/seller of each trade) on the study coins, ranked by notional;
             each one's public clearinghouseState read politely through the shared apex.ratelimit budget (research priority, weight 2);
             positions summed by liquidation price per coin; written whole to state/liq_map/<YYYYmmddTHHMMZ>.json.gz (gitignored).
             Addresses are NOT written: the map needs only coin, side, size and liquidation price.
  --loop     one snapshot an hour at minute --minute (default 40, away from the fund tick's :06 and the testnet loop's :20) until --hours.
  evaluate   for every stored snapshot older than its horizon or the newest data: map level vs mirrored and random levels on HL 1-minute
             candles (candleSnapshot) that open after the snapshot. Writes reports/liq_map_eval.json.

To share the live machine's rate budget from a worktree, set APEX_RATELIMIT_DIR to the main checkout's state/ratelimit.

  python scripts/hl_liq_map.py snapshot --tape C:/Users/User/apex-trading-system/data/hl/tape
  python scripts/hl_liq_map.py snapshot --loop --hours 12
  python scripts/hl_liq_map.py evaluate
"""
from __future__ import annotations

import argparse
import gzip
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

import pandas as pd

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from apex.strategies import liq_map as LM  # noqa: E402

HL_INFO = "https://api.hyperliquid.xyz/info"
COINS = ("BTC", "ETH", "HYPE", "SOL", "ZEC", "XRP", "NEAR", "ENA", "DOGE", "SUI")
OUT = REPO / "state" / "liq_map"


def _default_post(body: dict) -> object:
    from apex.data.funding import _get              # shared budget, 429 back-off, transient retries
    return json.loads(_get(HL_INFO, json.dumps(body).encode(), timeout=30, priority="research"))


def tape_trades(tape: Path, since_ms: int, until_ms: int, coins: Sequence[str]) -> pd.DataFrame:
    """Recorded trades (GROUND_TRUTH 3: time = exchange ms, file = UTC hour) in [since_ms, until_ms) for the coins."""
    parts = []
    for h in pd.date_range(pd.Timestamp(since_ms, unit="ms").floor("h"), pd.Timestamp(until_ms, unit="ms"), freq="h"):
        f = tape / "trades" / h.strftime("%Y-%m-%d") / f"{h:%H}.csv.gz"
        g = f.with_suffix("").with_suffix(".parquet")
        try:
            if f.exists():
                d = pd.read_csv(f, usecols=["time", "coin", "px", "sz", "buyer", "seller"])
            elif g.exists():
                d = pd.read_parquet(g, columns=["time", "coin", "px", "sz", "buyer", "seller"])
            else:
                continue
        except (EOFError, OSError, ValueError, pd.errors.ParserError):
            continue                                    # a file being written can be torn at its tail; skip it
        parts.append(d[d["coin"].isin(coins) & (d["time"] >= since_ms) & (d["time"] < until_ms)])
    return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=["time", "coin", "px", "sz", "buyer", "seller"])


def marks(post: Callable[[dict], object]) -> Dict[str, float]:
    meta, ctx = post({"type": "metaAndAssetCtxs"})
    return {u["name"]: float(c["markPx"]) for u, c in zip(meta["universe"], ctx) if c.get("markPx") is not None}


def snapshot(tape: Path, coins: Sequence[str] = COINS, top: int = 2000, post: Callable[[dict], object] = _default_post,
             now_ms: Optional[int] = None, workers: int = 4, out_dir: Path = OUT) -> Path:
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    tr = tape_trades(tape, now_ms - 24 * 3600_000, now_ms, coins)
    addrs = LM.rank_addresses(tr, top)
    t_start = int(time.time() * 1000)

    def one(a: str):
        try:
            return LM.positions_from_state(post({"type": "clearinghouseState", "user": a}))
        except Exception:                               # one unreadable account is a gap, not a failed snapshot
            return None

    with ThreadPoolExecutor(workers) as ex:
        res = list(ex.map(one, addrs))
    pos = [p for r in res if r for p in r]
    mk = marks(post)                                    # marks read after the positions, so every liq price is compared with a
    t_done = int(time.time() * 1000)                    # mark no older than the read that produced it
    cmap = LM.build_map(pos, mk, coins)
    doc = {"t_ms": t_done, "t_start_ms": t_start, "tape_trades": int(len(tr)), "addresses": len(addrs),
           "read_ok": int(sum(r is not None for r in res)), "positions": len(pos), "coins": list(coins),
           "bin_pct": LM.BIN_PCT, "span_pct": LM.SPAN_PCT,
           "map": {c: {**{k: v for k, v in r.items() if k not in ("long", "short")},
                       "long": {str(b): v for b, v in sorted(r["long"].items())},
                       "short": {str(b): v for b, v in sorted(r["short"].items())}} for c, r in cmap.items()}}
    out_dir.mkdir(parents=True, exist_ok=True)
    name = datetime.fromtimestamp(t_done / 1000, tz=timezone.utc).strftime("%Y%m%dT%H%MZ") + ".json.gz"
    tmp = out_dir / (name + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(doc, f)
    tmp.replace(out_dir / name)                         # whole-or-nothing
    return out_dir / name


def load_snapshot(p: Path) -> dict:
    with gzip.open(p, "rt", encoding="utf-8") as f:
        d = json.load(f)
    for r in d["map"].values():
        r["long"] = {int(b): v for b, v in r["long"].items()}
        r["short"] = {int(b): v for b, v in r["short"].items()}
    return d


def candles_1m(coin: str, start_ms: int, end_ms: int, post: Callable[[dict], object] = _default_post) -> pd.DataFrame:
    rows = post({"type": "candleSnapshot", "req": {"coin": coin, "interval": "1m", "startTime": int(start_ms), "endTime": int(end_ms)}})
    if not rows:
        return pd.DataFrame(columns=["h", "l", "c"])
    d = pd.DataFrame(rows)
    out = pd.DataFrame({"h": d["h"].astype(float).to_numpy(), "l": d["l"].astype(float).to_numpy(),
                        "c": d["c"].astype(float).to_numpy()}, index=d["t"].astype("int64").to_numpy())
    return out[~out.index.duplicated()].sort_index()


def evaluate(snap_dir: Path = OUT, post: Callable[[dict], object] = _default_post, now_ms: Optional[int] = None) -> dict:
    """Out-of-sample hit test of every stored snapshot (registration H4). Only 1-minute bars that OPEN at or after the snapshot's t_ms
    and CLOSE before now are used; a snapshot whose horizon is not over is scored on what exists and flagged partial."""
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    snaps = sorted(snap_dir.glob("*.json.gz"))
    rows: List[dict] = []
    cache: Dict[str, pd.DataFrame] = {}
    if not snaps:
        return {"snapshots": 0, "rows": []}
    t_first = min(load_snapshot(p)["t_ms"] for p in snaps)
    for p in snaps:
        d = load_snapshot(p)
        cmap = d["map"]
        lv = LM.map_levels(cmap)
        nl = LM.null_levels(cmap, seed=int(d["t_ms"] // 1000))
        for c in cmap:
            if c not in cache:
                cache[c] = candles_1m(c, t_first, now_ms, post)
            bars = cache[c][cache[c].index + 60_000 <= now_ms]
            partial = d["t_ms"] + LM.HORIZON_MIN * 60_000 > now_ms
            for side, (px, ntl, _b) in lv.get(c, {}).items():
                hit = LM.level_hit(bars, px, side, d["t_ms"])
                mir = nl.get(c, {}).get(side + "_mirror")
                rnd = nl.get(c, {}).get(side + "_random")
                mside = "short" if side == "long" else "long"
                rows.append({"snap": p.name, "coin": c, "side": side, "level_px": px, "ntl": ntl, "partial": partial,
                             "reached": hit[0], "accel": hit[1],
                             "mirror_reached": LM.level_hit(bars, mir[0], mside, d["t_ms"])[0] if mir else None,
                             "mirror_accel": LM.level_hit(bars, mir[0], mside, d["t_ms"])[1] if mir else None,
                             "random_reached": LM.level_hit(bars, rnd[0], side, d["t_ms"])[0] if rnd else None,
                             "random_accel": LM.level_hit(bars, rnd[0], side, d["t_ms"])[1] if rnd else None})
    df = pd.DataFrame(rows)
    summ = {"snapshots": len(snaps), "first": snaps[0].name, "last": snaps[-1].name,
            "forward_hours": round((now_ms - t_first) / 3600_000, 2), "rows": len(df)}
    if len(df):
        for k in ("reached", "accel", "mirror_reached", "mirror_accel", "random_reached", "random_accel"):
            summ[k + "_rate"] = float(pd.to_numeric(df[k], errors="coerce").mean())
        acc = df[df["reached"]]
        summ["accel_given_reached"] = float(acc["accel"].mean()) if len(acc) else None
    return {"summary": summ, "rows": df.to_dict("records")}


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("snapshot")
    s.add_argument("--tape", default=str(REPO / "data" / "hl" / "tape"))
    s.add_argument("--top", type=int, default=2000)
    s.add_argument("--out", default=str(OUT))
    s.add_argument("--loop", action="store_true")
    s.add_argument("--hours", type=float, default=12.0)
    s.add_argument("--minute", type=int, default=40)
    e = sub.add_parser("evaluate")
    e.add_argument("--snaps", default=str(OUT))
    e.add_argument("--out", default=str(REPO / "reports" / "liq_map_eval.json"))
    a = ap.parse_args(argv)
    if a.cmd == "snapshot":
        end = time.time() + a.hours * 3600
        while True:
            p = snapshot(Path(a.tape), top=a.top, out_dir=Path(a.out))
            print(f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%MZ} wrote {p}", flush=True)
            if not a.loop:
                return 0
            now = datetime.now(timezone.utc)
            nxt = now.replace(minute=a.minute, second=0, microsecond=0)
            nxt = nxt if nxt.timestamp() > now.timestamp() + 60 else nxt + pd.Timedelta(hours=1)
            if nxt.timestamp() > end:
                return 0
            time.sleep(max(0.0, nxt.timestamp() - time.time()))
    res = evaluate(Path(a.snaps))
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(res, default=str, indent=1))
    print(json.dumps(res.get("summary", res), indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
