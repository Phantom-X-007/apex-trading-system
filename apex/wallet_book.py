"""Wallet book: what the leaderboard's wallets hold, snapshotted each hour, because a position that was not recorded cannot be downloaded later.

python -m apex.wallet_book snap      refresh the cohort if it is a week old, then record one snapshot (the hourly tick does this)
python -m apex.wallet_book show      the cohort and the newest snapshot

Why this exists. Cluster 39 rebuilt wallet positions from fills and could not tell skill from the shared positioning of large wallets. Fills reach
back only so far, liquidation prices are not in them at all, and the venue serves no history of either. The public API does serve any wallet's
open positions with their liquidation prices now. So this records them, and the signals below are scored forward by apex/fwd_desk.py.

REGISTERED DESIGN (2026-11-11, docs/HL_EDGE.md section 43, written before the first snapshot was read)
Cohort, rebuilt from the public leaderboard when the last one is 7 days old, using only what the leaderboard says at that moment:
  eligible  account value of $100,000 or more, month volume above zero and at most 50 times account value (above that it is a market maker,
            whose position is inventory)
  ranked    the 150 eligible wallets with the largest month PnL among those whose all-time PnL is positive
  big       the 150 eligible wallets with the largest account value that are not in ranked: the control cluster 39 said was needed
Snapshot: every wallet's open perp positions on the main dex, once an hour. A snapshot started at time s is known at the close of the hour that
contains s, never earlier: it is stored under floor(s) and the tape lab's row for that hour closes after it.
Signals per crypto perp per hour:
  ranked_pos  mean over ranked wallets of signed position value over account value, clipped at 3 either way; a wallet without the coin counts 0
  ranked_chg  ranked_pos less ranked_pos 24 hours before
  edge_pos    ranked_pos less the same measure on big (big needs no minimum count: a coin none of them holds is 0)
The signals need 5 ranked wallets in the coin.
Dropped on coverage, before any return was read: liq_tilt (shorts less longs within 15 % of liquidation) was registered and the first snapshot
had it on 2 coins, because these wallets carry little leverage; a cross-section needs 12. Liquidation prices are still recorded. Builder markets are not snapshotted (a second request per wallet, and few hold them).
"""
from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from typing import Dict, List, Optional, Union

import numpy as np
import pandas as pd
import requests

from . import http_keepalive as keepalive
from . import ratelimit
from .fsutil import write_parquet_atomic

STATE = Path("state/wallet_book")
INFO = "https://api.hyperliquid.xyz/info"
LEADERBOARD = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"
SIGNALS = ("ranked_pos", "ranked_chg", "edge_pos")
COHORT = 150
MIN_AV = 100_000.0
MAX_TURNOVER = 50.0
REFRESH_DAYS = 7
CLIP = 3.0
MIN_HOLDERS = 5
CHG_H = 24
PAUSE_S = 0.25                 # 300 requests of weight 2 in about 90 seconds, well under 1200 weight a minute
SNAP_COLS = ["wallet", "cohort", "av", "coin", "szi", "value", "entry", "liq"]


# ------------------------------------------------------------------------------------------------ cohort
def pick_cohort(rows: List[dict]) -> pd.DataFrame:
    """The registered rule on one leaderboard download."""
    out = []
    for r in rows:
        w = {k: v for k, v in r.get("windowPerformances", [])}
        av, month, life = float(r.get("accountValue", 0)), w.get("month", {}), w.get("allTime", {})
        vlm = float(month.get("vlm", 0))
        if av >= MIN_AV and 0 < vlm <= MAX_TURNOVER * av:
            out.append({"wallet": r["ethAddress"].lower(), "av": av, "month_pnl": float(month.get("pnl", 0)), "life_pnl": float(life.get("pnl", 0)), "month_vlm": vlm})
    d = pd.DataFrame(out, columns=["wallet", "av", "month_pnl", "life_pnl", "month_vlm"])
    ranked = d[d["life_pnl"] > 0].sort_values(["month_pnl", "wallet"], ascending=[False, True]).head(COHORT)
    big = d[~d["wallet"].isin(ranked["wallet"])].sort_values(["av", "wallet"], ascending=[False, True]).head(COHORT)
    return pd.concat([ranked.assign(cohort="ranked"), big.assign(cohort="big")], ignore_index=True)


def cohort_files(state: Path = STATE) -> List[Path]:
    return sorted((Path(state) / "cohorts").glob("*.csv"))


def cohort(state: Path = STATE, now: Optional[pd.Timestamp] = None, fetch=None) -> pd.DataFrame:
    """The current cohort, rebuilt when it is a week old. Every cohort ever used stays on disk under the hour it was picked."""
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    files = cohort_files(state)
    if files and now - pd.Timestamp(files[-1].stem.replace("_", " ")) < pd.Timedelta(days=REFRESH_DAYS):
        return pd.read_csv(files[-1])
    fetch = fetch or (lambda: requests.get(LEADERBOARD, timeout=180).json()["leaderboardRows"])
    try:
        c = pick_cohort(fetch())
    except Exception:
        if files:
            return pd.read_csv(files[-1])                      # a failed download keeps last week's wallets
        raise
    p = Path(state) / "cohorts" / f"{now:%Y-%m-%d_%H}.csv"
    p.parent.mkdir(parents=True, exist_ok=True)
    c.to_csv(p, index=False, encoding="utf-8")
    return c


# ------------------------------------------------------------------------------------------------ snapshot
def _state(wallet: str, tries: int = 4) -> Optional[dict]:
    for i in range(tries):
        time.sleep(PAUSE_S)
        ratelimit.acquire(ratelimit.info_weight({"type": "clearinghouseState"}), "research")      # the budget every process shares
        try:
            r = keepalive.post(INFO, json={"type": "clearinghouseState", "user": wallet}, timeout=30)     # one kept-alive connection for all 300
        except requests.RequestException:
            continue
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(15 * (i + 1))
            continue
        return r.json() if r.ok else None
    return None


def rows_of(wallet: str, group: str, s: dict) -> List[dict]:
    av = float(s.get("marginSummary", {}).get("accountValue", 0) or 0)
    out = [{"wallet": wallet, "cohort": group, "av": av, "coin": "", "szi": 0.0, "value": 0.0, "entry": np.nan, "liq": np.nan}]      # the wallet was read, even if flat
    for a in s.get("assetPositions", []):
        p = a.get("position", {})
        szi = float(p.get("szi", 0) or 0)
        if szi:
            liq = p.get("liquidationPx")
            out.append({"wallet": wallet, "cohort": group, "av": av, "coin": p["coin"], "szi": szi, "value": float(np.sign(szi) * abs(float(p.get("positionValue", 0) or 0))),
                        "entry": float(p.get("entryPx") or np.nan), "liq": float(liq) if liq else np.nan})
    return out


def snap_path(state: Path, hour: pd.Timestamp) -> Path:
    return Path(state) / "snaps" / f"{hour:%Y-%m-%d}" / f"{hour:%H}.parquet"


def snap(state: Path = STATE, now: Optional[pd.Timestamp] = None, read=_state, fetch=None, clock=None) -> dict:
    """One snapshot, stored under the hour it started in. A second call in the same hour does nothing. Sweep 2026-11-20: a snapshot that
    finishes in a later hour holds positions read after its hour closed, so it is not stored (as kronos_fwd.run); `finished` is kept.
    clock: the time the reads finished (the wall clock by default; `now` when a test gives `now` and no clock)."""
    start = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    path = snap_path(state, start.floor("h"))
    if path.exists():
        return {"status": "already taken", "hour": str(start.floor("h"))}
    c = cohort(state, start, fetch)
    rows, missed = [], 0
    for w, g in zip(c["wallet"], c["cohort"]):
        s = read(w)
        if s is None:
            missed += 1
            continue
        rows += rows_of(w, g, s)
    if missed > len(c) // 2:
        return {"status": "too many wallets unread, nothing stored", "missed": missed}
    d = pd.DataFrame(rows, columns=SNAP_COLS)
    done = clock() if clock is not None else (start if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None))
    if done.floor("h") != start.floor("h"):
        return {"status": "ran past the hour, nothing stored", "started": str(start), "finished": str(done)}
    d["started"], d["finished"] = start, done
    write_parquet_atomic(d, path, index=False)                  # whole or absent: a half file would read as "already taken" for the hour
    return {"status": "ok", "hour": str(start.floor("h")), "wallets": int(d["wallet"].nunique()), "positions": int((d["coin"] != "").sum()), "missed": missed}


def snap_hours(state: Path = STATE) -> List[pd.Timestamp]:
    return sorted(pd.Timestamp(f"{p.parent.name} {p.stem}:00") for p in (Path(state) / "snaps").glob("*/*.parquet"))


# ------------------------------------------------------------------------------------------------ signals
def hour_signals(d: pd.DataFrame) -> pd.DataFrame:
    """coin x (ranked_pos, big_pos) from one snapshot."""
    d = d[d["av"] >= 1_000.0]
    out = {}
    held = d[d["coin"] != ""]
    for g in ("ranked", "big"):
        n = d.loc[d["cohort"] == g, "wallet"].nunique()
        h = held[held["cohort"] == g]
        if not n or not len(h):
            continue
        tilt = (h["value"] / h["av"]).clip(-CLIP, CLIP).groupby(h["coin"]).sum() / n
        out[f"{g}_pos"] = tilt.where(h.groupby("coin")["wallet"].nunique() >= MIN_HOLDERS) if g == "ranked" else tilt
    return pd.DataFrame(out).reindex(columns=["ranked_pos", "big_pos"])


def lever_tilt(d: pd.DataFrame) -> pd.Series:
    """Who is levered, per coin, from one snapshot of both cohorts (HL_EDGE section 56). Each position is weighted by its notional times its
    wallet's leverage (all notional held over account value, clipped at 3 times CLIP), signed by its side; the sum is over all notional held in
    the coin, and minus that: coins where the levered money is long are faded. 5 holders needed."""
    d = d[(d["av"] >= 1_000.0) & (d["coin"] != "")]
    if not len(d):
        return pd.Series(dtype=float)
    lev = (d["value"].abs().groupby(d["wallet"]).sum() / d.groupby("wallet")["av"].first()).clip(upper=3 * CLIP)
    w = d["value"] * d["wallet"].map(lev)
    tilt = -w.groupby(d["coin"]).sum() / d["value"].abs().groupby(d["coin"]).sum()
    return tilt.where(d.groupby("coin")["wallet"].nunique() >= MIN_HOLDERS).dropna()


def derived_path(cache: Path, hour: pd.Timestamp) -> Path:
    return Path(cache) / f"{hour:%Y-%m-%d}" / f"{hour:%H}.parquet"


def cached_hour_signals(state: Path, hour: pd.Timestamp, cache: Optional[Path]) -> pd.DataFrame:
    """hour_signals of one snapshot, worked out once and kept beside the book: the hourly callers read every snapshot each hour, which grew
    with the record. The kept frame is only a copy: it is used while it is newer than its snapshot and is rebuilt the same way when it is
    missing or older, so deleting the folder changes nothing. A copy that would not read back as computed is not kept."""
    src = snap_path(state, hour)
    if cache is None:
        return hour_signals(pd.read_parquet(src))
    st = src.stat()
    key = (str(src.resolve()), st.st_mtime_ns, st.st_size, str(Path(cache).resolve()))
    if key in _SEEN:                                            # the desk, the learner and the books each ask in one process
        return _SEEN[key]
    _SEEN[key] = f = _derive(src, st, derived_path(cache, hour))
    return f


_SEEN: Dict[tuple, pd.DataFrame] = {}


def _derive(src: Path, st: os.stat_result, p: Path) -> pd.DataFrame:
    try:
        if p.stat().st_mtime_ns >= st.st_mtime_ns:
            return pd.read_parquet(p)
    except (OSError, ValueError):
        pass
    f = hour_signals(pd.read_parquet(src))
    if len(f):                                                  # an empty frame's column types need not survive the round trip
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(f"{p.stem}.{os.getpid()}.tmp")
            f.to_parquet(tmp)
            try:
                pd.testing.assert_frame_equal(pd.read_parquet(tmp), f)
            except AssertionError:
                tmp.unlink(missing_ok=True)
                return f
            tmp.replace(p)
        except OSError:                                         # another process has it open, or the disk is full: work without the copy
            pass
    return f


def signals(index: pd.DatetimeIndex, state: Path = STATE, cache: Union[Path, bool, None] = True) -> Dict[str, pd.DataFrame]:
    """hour x coin for each registered signal, on the tape lab's hours. An hour with no snapshot has no signal; nothing is carried forward.
    cache: True keeps each hour's derived frame under state/derived, a folder puts it there instead, False works from the snapshots alone."""
    cache = Path(state) / "derived" if cache is True else (Path(cache) if cache else None)
    per = {}
    for h in snap_hours(state):
        if h in index:
            per[h] = cached_hour_signals(state, h, cache)
    if not per:
        return {}
    wide = lambda col: pd.DataFrame({h: f[col] for h, f in per.items() if col in f}).T.reindex(index)
    ranked, big = wide("ranked_pos"), wide("big_pos")
    out = {"ranked_pos": ranked, "ranked_chg": ranked - ranked.shift(CHG_H), "edge_pos": ranked - big.reindex(columns=ranked.columns).fillna(0.0)}
    return {k: v.dropna(axis=1, how="all") for k, v in out.items()}


def status_line(state: Path = STATE) -> str:
    hours = snap_hours(state)
    if not hours:
        return ""
    latest = snap_path(state, hours[-1])
    try:
        if not latest.is_file() or latest.stat().st_size == 0:
            return (f"Wallet book: {len(hours)} hourly snapshots since {hours[0]:%Y-%m-%d %H:%M}, "
                    f"newest {hours[-1]:%m-%d %H:%M} UTC unreadable (empty snapshot file).")
        d = pd.read_parquet(latest)
    except Exception as e:
        return (f"Wallet book: {len(hours)} hourly snapshots since {hours[0]:%Y-%m-%d %H:%M}, "
                f"newest {hours[-1]:%m-%d %H:%M} UTC unreadable ({type(e).__name__}).")
    return (f"Wallet book: {len(hours)} hourly snapshots since {hours[0]:%Y-%m-%d %H:%M}, newest {hours[-1]:%m-%d %H:%M} UTC with "
            f"{d['wallet'].nunique()} wallets and {int((d['coin'] != '').sum())} positions.")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", nargs="?", default="show", choices=["snap", "show"])
    a = ap.parse_args()
    if a.cmd == "snap":
        print(json.dumps(snap(), default=str))
    print(status_line() or "No snapshot yet.")


if __name__ == "__main__":
    main()
