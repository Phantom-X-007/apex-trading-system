"""How much capital can hl_core's positions hold before real costs pass the ones the backtest assumed? Measured from the recorded order books.

python -m apex.hl_capacity

Measurement only: no strategy rule changes and it adds no trial. Building every position in one sweep is the worst case, so this overstates a day's
rebalance. It does not measure what size does to funding, which is where a carry book's return comes from, or how fast the book refills after a sweep.
A size the recorded depth cannot fill counts against the book. It must not read as cheap.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Sequence, Tuple

import numpy as np
import pandas as pd

from .hl_recorder import HYPE_SPOT, ROOT, walk_cost_bp

TARGETS = Path("state/fund/hl_shadow/hl_core_targets.json")
EQUITIES = (10_000, 25_000, 50_000, 100_000, 250_000, 500_000, 1_000_000, 2_500_000, 5_000_000, 10_000_000)
SAMPLE_S = 60
MAX_DAY_SHARE = 0.01         # a position above 1 % of a coin's daily volume is hard to leave in a bad hour, whatever the book shows
MAX_THIN = 0.5               # recorded depth could not fill this share of the snapshots: treated as not fillable
LARGE_N = 10
ASSUMED_LARGE_BP, ASSUMED_SMALL_BP, ASSUMED_SPOT_BP = 2.0, 6.0, 2.0     # docs/HL_EDGE.md

Levels = List[Tuple[float, float]]


@dataclass
class Snapshot:
    mid: float
    bids: Levels
    asks: Levels


def positions(targets: dict, equity: float) -> Dict[str, float]:
    """Signed dollars per market, with the hedge's short added to any HYPE the sleeve holds, and the spot leg as its own market."""
    out = {c: float(w) * equity for c, w in targets["binance_sleeve_perps"].items()}
    out["HYPE"] = out.get("HYPE", 0.0) + float(targets["hype_sleeve"]["perp_HYPE"]) * equity
    out[HYPE_SPOT] = float(targets["hype_sleeve"]["spot_HYPE"]) * equity
    return {c: v for c, v in out.items() if v}


def _read(files: Iterable[Path], **kw) -> Tuple[List[pd.DataFrame], int]:
    """Skips a file that cannot be read, such as one being written, and counts it, so a short sample is visible."""
    frames, skipped = [], 0
    for f in files:
        try:
            frames.append(pd.read_csv(f, **kw))
        except (EOFError, OSError, ValueError):            # pandas' parser errors are ValueErrors
            skipped += 1
    return frames, skipped


def load_snapshots(root: Path, coins: Iterable[str], sample_s: int = SAMPLE_S) -> Tuple[Dict[str, List[Snapshot]], int]:
    """One complete book per coin per sample period. Each file is cut down as it is read: a day of depth is too large to hold whole."""
    wanted, keep = set(coins), []
    files = sorted((Path(root) / "book").glob("*/*.csv.gz"))
    skipped = 0
    for f in files:
        frames, n = _read([f], usecols=["time", "coin", "side", "level", "px", "sz"])
        skipped += n
        for d in frames:
            d = d[d["coin"].isin(wanted)]
            first = d.groupby(["coin", d["time"] // (sample_s * 1000)])["time"].transform("min")
            keep.append(d[d["time"] == first])
    out: Dict[str, List[Snapshot]] = {}
    if not keep:
        return out, skipped
    all_rows = pd.concat(keep, ignore_index=True).sort_values(["coin", "time", "side", "level"])
    for (coin, _), s in all_rows.groupby(["coin", "time"], sort=False):
        bid, ask = s[s["side"] == "B"], s[s["side"] == "A"]
        if len(bid) and len(ask):
            b, a = list(zip(bid["px"], bid["sz"])), list(zip(ask["px"], ask["sz"]))
            out.setdefault(coin, []).append(Snapshot((b[0][0] + a[0][0]) / 2, b, a))
    return out, skipped


def day_volumes(root: Path) -> Dict[str, float]:
    """Median 24-hour dollar volume per coin, as the venue reports it."""
    frames, _ = _read(sorted((Path(root) / "ctx").glob("*/*.csv.gz")), usecols=["coin", "day_ntl"])
    if not frames:
        return {}
    return pd.concat(frames, ignore_index=True).groupby("coin")["day_ntl"].median().dropna().to_dict()


def assumed_bp(coin: str, volumes: Dict[str, float]) -> float:
    """The backtest's slippage: 2 bp on the 10 largest by volume and 6 bp on the rest, 2 bp on the hedge's spot leg. A coin with no volume figure is not large."""
    if coin == HYPE_SPOT:
        return ASSUMED_SPOT_BP
    perps = sorted((c for c in volumes if not c.startswith("@")), key=lambda c: -volumes[c])
    return ASSUMED_LARGE_BP if coin in perps[:LARGE_N] else ASSUMED_SMALL_BP


def cost_at(snaps: Sequence[Snapshot], usd: float) -> Tuple[float, float, float]:
    """Median and 95th percentile cost in bp to take abs(usd) from the side the position trades into, and the share of snapshots too thin to fill it."""
    if not snaps:
        return float("nan"), float("nan"), 1.0
    v = np.array([walk_cost_bp(s.asks if usd > 0 else s.bids, s.mid, abs(usd)) for s in snaps], dtype=float)
    ok = np.isfinite(v)
    if not ok.any():
        return float("nan"), float("nan"), 1.0
    return float(np.median(v[ok])), float(np.percentile(v[ok], 95)), float((~ok).mean())


def at_equity(targets: dict, snaps: Dict[str, List[Snapshot]], volumes: Dict[str, float], equity: float) -> dict:
    """The whole book at one size. It passes only if every market is measured and fillable, costs are within the assumption, and no position is too large against its volume."""
    pos = positions(targets, equity)
    total = sum(abs(v) for v in pos.values())
    paid = assumed = stressed = measured = 0.0
    no_tape, thin, big = [], [], []
    worst_share, worst_coin = 0.0, ""
    for coin, usd in pos.items():
        if not snaps.get(coin):
            no_tape.append(coin)
            continue
        bp, p95, too_thin = cost_at(snaps[coin], usd)
        if too_thin > MAX_THIN or not np.isfinite(bp):
            thin.append(coin)
        else:
            weight = abs(usd)
            measured += weight
            paid += bp * weight
            stressed += p95 * weight
            assumed += assumed_bp(coin, volumes) * weight
        vol = volumes.get(coin)
        share = abs(usd) / vol if vol else float("inf")
        if share > MAX_DAY_SHARE:
            big.append(coin)
        if share > worst_share:
            worst_share, worst_coin = share, coin
    cost = paid / measured if measured else float("nan")
    allowed = assumed / measured if measured else float("nan")
    return {"equity": equity, "cost_bp": cost, "p95_bp": stressed / measured if measured else float("nan"), "assumed_bp": allowed, "measured": measured / total if total else 0.0,
            "no_tape": no_tape, "thin": thin, "too_big": big, "worst_day_share": worst_share, "worst_coin": worst_coin,
            "ok": not no_tape and not thin and not big and bool(measured) and cost <= allowed}


def capacity(rows: List[dict]) -> float:
    """The largest size before the first failure. A larger size that happens to pass after a failure does not count, and zero means even the smallest failed."""
    best = 0.0
    for r in sorted(rows, key=lambda x: x["equity"]):
        if not r["ok"]:
            break
        best = r["equity"]
    return best


def report(root: Path = ROOT, targets_path: Path = TARGETS, equities: Sequence[int] = EQUITIES) -> dict:
    targets = json.loads(Path(targets_path).read_text(encoding="utf-8"))
    coins = list(positions(targets, 1.0))
    snaps, skipped = load_snapshots(root, coins)
    volumes = day_volumes(root)
    rows = [at_equity(targets, snaps, volumes, e) for e in equities]
    counts = [len(v) for v in snaps.values()]
    print(f"hl_core targets as of {targets['as_of']}. {len(snaps)} of {len(coins)} markets have tape, median {int(np.median(counts)) if counts else 0} snapshots each, {skipped} unreadable files")
    print(f"{'equity':>12} {'cost bp':>8} {'p95 bp':>7} {'assumed':>8} {'measured':>9} {'largest vs day volume':>26}  result")
    for r in rows:
        why = "; ".join(f"{label}: {','.join(r[k][:6])}" for label, k in (("no tape", "no_tape"), ("too thin", "thin"), ("too big", "too_big")) if r[k])
        if r["measured"] and r["cost_bp"] > r["assumed_bp"]:
            why = f"{why}; cost over assumed" if why else "cost over assumed"
        why = why or "ok"
        print(f"{r['equity']:>12,} {r['cost_bp']:>8.2f} {r['p95_bp']:>7.2f} {r['assumed_bp']:>8.2f} {r['measured']:>9.0%} {r['worst_day_share']:>18.2%} {r['worst_coin']:>7}  {why}")
    cap = capacity(rows)
    print(f"capacity on this tape: {cap:,.0f}" if cap else "capacity on this tape: not established, the smallest size failed")
    return {"rows": rows, "capacity": cap, "snapshots": counts, "skipped": skipped}


if __name__ == "__main__":
    report()
