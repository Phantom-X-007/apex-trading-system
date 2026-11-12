"""Read-only testnet slippage accounting and contemporaneous mainnet tape replay.

Registered in docs/HL_EDGE.md before the first recorded-data run. No keys, no
network, no orders and no ledger edits. The tape is MAINNET; fills are TESTNET.
Replay is a venue comparison, never a claim about attainable testnet savings.
Only snapshots <= fill log time are read; quotes expire at 2 seconds, books at
15 seconds. Incomplete displayed depth is missing, never extrapolated.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import pandas as pd

from ..tape_lab import _read
from ..tape_io import hour_signature

TAPE = Path("data/hl/tape")
EXEC = Path("state/hl_core_exec")
MAX_QUOTE_AGE_MS = 2000
MAX_BOOK_AGE_MS = 15000


def read_fills(path: Path) -> tuple[list[dict], int]:
    """Successful nonzero perp fills; malformed records are counted explicitly."""
    rows, bad = [], 0
    if not path.exists():
        return rows, bad
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
            if not r.get("ok") or r.get("kind") != "perp" or not r.get("filled"):
                continue
            q, px, mid = float(r["filled"]), float(r["avg_px"]), float(r["mid"])
            side = int(r["side"])
            if side not in (-1, 1) or any(not math.isfinite(x) or x <= 0 for x in (q, px, mid)):
                raise ValueError("invalid fill")
            t = pd.Timestamp(r["t"])
            t = t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")
            if pd.isna(t) or not r.get("coin"):
                raise ValueError("invalid fill timestamp or coin")
            rows.append({**r, "t": t, "filled": q, "usd": q * px,
                         "slippage_bp": side * (px / mid - 1) * 10000})
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            bad += 1
    return rows, bad


def fill_summary(rows: list[dict]) -> dict:
    usd = sum(r["usd"] for r in rows)
    if not usd:
        return {"fills": 0, "notional": 0}
    fee_rows = [r for r in rows if r.get("fee") is not None]
    return {"fills": len(rows), "notional": usd,
            "order_mean_bp": sum(r["slippage_bp"] for r in rows) / len(rows),
            "dollar_mean_bp": sum(r["slippage_bp"] * r["usd"] for r in rows) / usd,
            "known_fee_notional_share": sum(r["usd"] for r in fee_rows) / usd,
            "known_fee_dollars": sum(float(r["fee"]) for r in fee_rows)}


def replay_one(bbo: pd.DataFrame, book: pd.DataFrame, ms: int, side: int, qty: float) -> dict:
    """Sweep recorded displayed mainnet depth; report gaps instead of invented fills."""
    out = {"mid": None, "half_spread_bp": None, "sweep_bp": None, "depth_bp": None,
           "quote_age_ms": None, "book_age_ms": None, "book_spread_bp": None, "snapshot_drift_bp": None, "reason": "no fresh quote"}
    q = bbo[(bbo["time"] <= ms) & (bbo["time"] >= ms - MAX_QUOTE_AGE_MS)].sort_values("time") if len(bbo) else bbo
    if not len(q):
        return out
    q = q.iloc[-1]
    bid, ask = float(q["bid"]), float(q["ask"])
    if not (math.isfinite(bid) and math.isfinite(ask) and 0 < bid <= ask):
        return out
    mid = (bid + ask) / 2
    top = ask if side > 0 else bid
    half = side * (top / mid - 1) * 10000
    out.update(mid=mid, half_spread_bp=half, quote_age_ms=int(ms - q["time"]), reason="no fresh book")
    k = book[(book["time"] <= ms) & (book["time"] >= ms - MAX_BOOK_AGE_MS)] if len(book) else book
    if not len(k):
        return out
    newest = k["time"].max()
    snap = k[k["time"] == newest].sort_values("level")
    bids, asks = snap[snap["side"] == "B"], snap[snap["side"] == "A"]
    if not len(bids) or not len(asks):
        out["reason"] = "incomplete book sides"
        return out
    bb, ba = float(bids.iloc[0]["px"]), float(asks.iloc[0]["px"])
    if not (math.isfinite(bb) and math.isfinite(ba) and 0 < bb <= ba):
        out["reason"] = "invalid book"
        return out
    book_mid, book_top = (bb + ba) / 2, ba if side > 0 else bb
    k = asks if side > 0 else bids
    out["book_age_ms"] = int(ms - newest)
    left, cost = qty, 0.0
    for r in k.itertuples():
        px, sz = float(r.px), float(r.sz)
        if not (math.isfinite(px) and math.isfinite(sz) and px > 0 and sz >= 0):
            out["reason"] = "invalid book"
            return out
        take = min(left, sz)
        cost += take * px
        left -= take
        if left <= 1e-12:
            sweep = side * ((cost / qty) / mid - 1) * 10000
            out.update(sweep_bp=sweep, depth_bp=side * (cost / qty - book_top) / mid * 10000,
                       book_spread_bp=side * (book_top - book_mid) / mid * 10000,
                       snapshot_drift_bp=side * (book_mid - mid) / mid * 10000, reason="ok")
            return out
    out["reason"] = "insufficient depth"
    return out


def run(runner: str = "stack_max", exec_dir: Path = EXEC, tape: Path = TAPE, previous: dict | None = None) -> dict:
    state = Path(exec_dir) / runner
    rows, bad = read_fills(state / "testnet_fills.jsonl")
    cycles = {}
    malformed_journal = 0
    journal = state / "testnet" / "journal.jsonl"
    if journal.exists():
        for line in journal.read_text(encoding="utf-8").splitlines():
            try:
                j = json.loads(line)
                t = pd.Timestamp(j["ran"])
                t = t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")
                for o in j.get("orders") or []:
                    cycles.setdefault(o["cloid"], []).append(t)
            except (ValueError, TypeError, KeyError):
                malformed_journal += 1
    cache, replay, delays, cycle_fills = {}, [], [], {}
    previous_rows = {(z.get("t"), z.get("coin"), z.get("side"), z.get("filled")): z for z in (previous or {}).get("replay_rows", [])}
    reused = 0
    rows.sort(key=lambda r: r["t"])
    for r in rows:
        t = r["t"].tz_localize(None)
        hour = t.floor("h")
        eligible_cycles = [t for t in cycles.get(r.get("cloid"), []) if t <= r["t"]]
        if eligible_cycles:
            cycle = max(eligible_cycles)
            delays.append((r["t"] - cycle).total_seconds())
            cycle_fills.setdefault(cycle, []).append(r["t"])
        signature = []
        for kind in ("bbo", "book"):
            for h in (hour - pd.Timedelta(hours=1), hour):
                # A parquet hour (apex.compact) or one that newly arrived must change the key. A plain CSV hour keeps the
                # old [mtime, size] form, so the cache written before parquet existed stays valid.
                sig = hour_signature(tape, kind, f"{h:%Y-%m-%d}", f"{h:%H}")
                signature.append(sig[0][1:] if sig and len(sig) == 1 and sig[0][0] == ".csv.gz" else sig)
        prior = previous_rows.get((str(r["t"]), r["coin"], r["side"], r["filled"]))
        if prior and prior.get("tape_signature") == signature:
            replay.append({**prior, "usd": r["usd"]})
            reused += 1
            continue
        frames = {}
        for kind in ("bbo", "book"):
            for h in (hour - pd.Timedelta(hours=1), hour):
                if (kind, h) not in cache:
                    cache[kind, h] = _read(kind, h, tape)
            parts = [cache[kind, h] for h in (hour - pd.Timedelta(hours=1), hour) if cache[kind, h] is not None]
            f = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
            frames[kind] = f[f["coin"] == r["coin"]] if len(f) else f
        z = replay_one(frames["bbo"], frames["book"], int(r["t"].timestamp() * 1000), r["side"], r["filled"])
        replay.append({"coin": r["coin"], "t": str(r["t"]), "side": r["side"], "filled": r["filled"],
                       "usd": r["usd"], "tape_signature": signature, **z})
        # At most two hours are needed per chronological fill; bounded memory on long records.
        for key in list(cache):
            if key[1] < hour - pd.Timedelta(hours=1):
                del cache[key]
    total = sum(r["usd"] for r in rows)
    comparable = [z for z in replay if z["sweep_bp"] is not None]
    covered = sum(z["usd"] for z in comparable)
    reasons = {}
    for z in replay:
        reasons[z["reason"]] = reasons.get(z["reason"], 0) + 1
    by_coin = {c: fill_summary([r for r in rows if r["coin"] == c]) for c in sorted({r["coin"] for r in rows})}
    for c, v in by_coin.items():
        v["contribution_bp_all_dollars"] = v["dollar_mean_bp"] * v["notional"] / total
    out = {"runner": runner, "built_at": str(pd.Timestamp.now(tz="UTC")), "cached_replays": reused, "measurement": "testnet fills versus mainnet tape; no savings verdict",
           "timestamp_limit": "fill timestamp is log completion after order and possible fee fetch, not exchange fill time",
           "summary": fill_summary(rows), "malformed_fills": bad, "malformed_journal": malformed_journal,
           "by_coin": by_coin, "mainnet_replay": {"fills": len(comparable), "notional_share": covered / total if total else 0,
            "reasons": reasons, **{key: sum(z[key] * z["usd"] for z in comparable) / covered if covered else None
             for key in ("half_spread_bp", "sweep_bp", "depth_bp", "book_spread_bp", "snapshot_drift_bp")}},
           "cycle_start_to_fill_log_seconds": {"matched": len(delays), "median": float(pd.Series(delays).median()) if delays else None,
             "maximum": max(delays) if delays else None},
           "cycle_spans": [{"cycle": str(t), "fills": len(v), "first_to_last_fill_log_seconds": (max(v) - min(v)).total_seconds()}
                           for t, v in sorted(cycle_fills.items())], "replay_rows": replay}
    return out


def update(runner: str = "stack_max", exec_dir: Path = EXEC, tape: Path = TAPE,
           state: Path = Path("state/execution_audit")) -> dict:
    """Hourly derived report; reuse replay only while tape-file size and mtime agree."""
    p = Path(state) / f"{runner}.json"
    previous = {}
    if p.exists():
        try:
            previous = json.loads(p.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            pass
    out = run(runner, exec_dir, tape, previous=previous)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, indent=2, allow_nan=False), encoding="utf-8")
    tmp.replace(p)
    return out


def status_line(result: dict) -> str:
    s, r = result.get("summary", {}), result.get("mainnet_replay", {})
    if not s.get("fills"):
        return "Execution audit: no real perp fills"
    bp = r.get("sweep_bp")
    tape = "unavailable" if bp is None else f"{bp:.2f} bp"
    return (f"Execution audit: testnet slip {s['dollar_mean_bp']:+.2f} bp by dollars "
            f"({s['order_mean_bp']:+.2f} by fill); mainnet sweep {tape}, "
            f"{r.get('notional_share', 0):.0%} covered; venue comparison only")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--runner", default="stack_max")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = run(args.runner)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, indent=2, allow_nan=False), encoding="utf-8")
    print(status_line(result))
    print(json.dumps({k: v for k, v in result.items() if k != "replay_rows"}, indent=2, allow_nan=False))
