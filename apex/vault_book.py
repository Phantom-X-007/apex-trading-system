"""Vault book: what Hyperliquid's vaults hold, HLP and the largest user vaults, snapshotted each hour, because a vault's past positions cannot be
downloaded later.

python -m apex.vault_book record    refresh the cohort if it is a week old, then record one snapshot (the hourly tick does this)
python -m apex.vault_book show      the cohort and the newest snapshot

Why this exists. The wallet book (apex/wallet_book.py) records 300 leaderboard wallets; vaults are a separate cohort it does not see. The public
API serves a vault's open positions now (clearinghouseState on the vault address) and its account value history, but no history of its
positions: fills reach back only so far and a position that was not recorded is gone. So this records them, and the two signals below are
defined now and scored forward only, once four weeks of record exist.

REGISTERED DESIGN (2026-11-12, docs/HL_EDGE.md section on the vault book, written before any value of either signal was computed)
Cohort, rebuilt from the public vault list (stats-data.hyperliquid.xyz/Mainnet/vaults, one read-only GET) when the last one is 7 days old:
  hlp   the HLP parent vault and every child the list names under it (relationship "parent" -> childAddresses)
  user  the 50 vaults with the largest TVL among those with relationship "normal", not closed, TVL $100,000 or more; ties by address
Snapshot: every cohort vault's open perp positions on the main dex, once an hour: coin, szi, signed position value, entry price, leverage,
unrealized PnL, and the vault's account value (its TVL at that hour). Stored under floor(start); known at the close of that hour.
Nothing is stored for an hour in which any HLP address or more than half the user vaults went unread: no partial hour.
Signals per coin per hour:
  vault_pos  mean over user vaults read that hour (account value $1,000 or more) of signed position value over account value, clipped at 3
             either way; a vault without the coin counts 0. Needs 5 user vaults holding the coin.
  hlp_pos    HLP's net signed position value in the coin summed over parent and children, over their summed account value. HLP makes the
             market, so its inventory is the mirror of net taker flow. A coin HLP does not hold is 0. No minimum count (one book).
Both are NaN before DEFINED_FROM (2026-12-10 00:00 UTC, 28 days of record) and in hours not recorded; nothing is carried forward.
Not recorded: follower counts (vaultDetails lists at most 100 followers, not a count), builder-dex positions (a second request per vault).
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

import numpy as np
import pandas as pd
import requests

STATE = Path("state/vault_book")
INFO = "https://api.hyperliquid.xyz/info"
VAULTS = "https://stats-data.hyperliquid.xyz/Mainnet/vaults"
HLP = "0xdfc24b077bc1425ad1dea75bcb6f8158e10df303"
SIGNALS = ("vault_pos", "hlp_pos")
TOP_N = 50
MIN_TVL = 100_000.0
MIN_AV = 1_000.0
REFRESH_DAYS = 7
CLIP = 3.0
MIN_HOLDERS = 5
DEFINED_FROM = pd.Timestamp("2026-12-10")
PAUSE_S = 0.5                  # about 58 requests of weight 2 an hour, two a second at most
COHORT_COLS = ["vault", "group", "name", "tvl", "leader", "created"]
SNAP_COLS = ["vault", "group", "av", "coin", "szi", "value", "entry", "lev", "upnl"]


# ------------------------------------------------------------------------------------------------ cohort
def pick_cohort(rows: List[dict]) -> pd.DataFrame:
    """The registered rule on one download of the vault list."""
    hlp, user = [], []
    for r in rows:
        s = r.get("summary", r)
        a = str(s.get("vaultAddress", "")).lower()
        if not a:
            continue
        rel = s.get("relationship") or {}
        row = {"vault": a, "name": str(s.get("name", "")), "tvl": float(s.get("tvl", 0) or 0), "leader": str(s.get("leader", "")).lower(),
               "created": s.get("createTimeMillis")}
        if a == HLP:
            hlp.append(dict(row, group="hlp"))
            kids = {k.lower() for k in (rel.get("data") or {}).get("childAddresses", [])}
            hlp += [dict(x, group="hlp") for x in _rows_for(rows, kids)]
        elif rel.get("type", "normal") == "normal" and not s.get("isClosed") and row["tvl"] >= MIN_TVL:
            user.append(dict(row, group="user"))
    u = pd.DataFrame(user, columns=COHORT_COLS).sort_values(["tvl", "vault"], ascending=[False, True]).head(TOP_N)
    h = pd.DataFrame(hlp, columns=COHORT_COLS).drop_duplicates("vault")
    return pd.concat([h, u], ignore_index=True)[COHORT_COLS]


def _rows_for(rows: List[dict], addrs: set) -> List[dict]:
    out = []
    for r in rows:
        s = r.get("summary", r)
        a = str(s.get("vaultAddress", "")).lower()
        if a in addrs:
            out.append({"vault": a, "name": str(s.get("name", "")), "tvl": float(s.get("tvl", 0) or 0), "leader": str(s.get("leader", "")).lower(),
                        "created": s.get("createTimeMillis")})
            addrs = addrs - {a}
    return out + [{"vault": a, "name": "", "tvl": np.nan, "leader": "", "created": None} for a in sorted(addrs)]   # a child not in the list is kept


def cohort_files(state: Path = STATE) -> List[Path]:
    return sorted((Path(state) / "cohorts").glob("*.csv"))


def _download() -> List[dict]:
    r = requests.get(VAULTS, timeout=180)
    r.raise_for_status()
    return r.json()


def cohort(state: Path = STATE, now: Optional[pd.Timestamp] = None, fetch: Optional[Callable[[], List[dict]]] = None) -> Optional[pd.DataFrame]:
    """The current cohort, rebuilt when it is a week old; every cohort used stays on disk under the hour it was picked. None when the list
    cannot be read and no earlier cohort exists."""
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    files = cohort_files(state)
    if files and now - pd.Timestamp(files[-1].stem.replace("_", " ")) < pd.Timedelta(days=REFRESH_DAYS):
        return pd.read_csv(files[-1], encoding="utf-8")
    try:
        c = pick_cohort((fetch or _download)())
        if not (c["group"] == "hlp").any() or not (c["group"] == "user").any():
            raise ValueError("vault list without HLP or user vaults")
    except Exception:
        return pd.read_csv(files[-1], encoding="utf-8") if files else None      # a failed download keeps last week's vaults
    p = Path(state) / "cohorts" / f"{now:%Y-%m-%d_%H}.csv"
    p.parent.mkdir(parents=True, exist_ok=True)
    c.to_csv(p, index=False, encoding="utf-8", lineterminator="\n")
    return c


# ------------------------------------------------------------------------------------------------ snapshot
def _state(vault: str, tries: int = 4) -> Optional[dict]:
    from . import ratelimit as rl
    body = {"type": "clearinghouseState", "user": vault}
    for i in range(tries):
        time.sleep(PAUSE_S)
        rl.acquire(rl.info_weight(body), "research")
        try:
            r = requests.post(INFO, json=body, timeout=30)
        except requests.RequestException:
            continue
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(15 * (i + 1))
            continue
        try:
            return r.json() if r.ok else None
        except ValueError:
            return None
    return None


def _f(x, default=np.nan) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def rows_of(vault: str, group: str, s: dict) -> List[dict]:
    av = _f((s.get("marginSummary") or {}).get("accountValue"), 0.0)
    out = [{"vault": vault, "group": group, "av": av, "coin": "", "szi": 0.0, "value": 0.0, "entry": np.nan, "lev": np.nan, "upnl": 0.0}]   # read, even if flat
    for a in s.get("assetPositions", []) or []:
        p = a.get("position", {}) or {}
        szi = _f(p.get("szi"), 0.0)
        if szi:
            lev = p.get("leverage")
            out.append({"vault": vault, "group": group, "av": av, "coin": p["coin"], "szi": szi, "value": float(np.sign(szi) * abs(_f(p.get("positionValue"), 0.0))),
                        "entry": _f(p.get("entryPx")), "lev": _f(lev.get("value") if isinstance(lev, dict) else lev), "upnl": _f(p.get("unrealizedPnl"), 0.0)})
    return out


def snap_path(state: Path, hour: pd.Timestamp) -> Path:
    return Path(state) / "snaps" / f"{hour:%Y-%m-%d}" / f"{hour:%H}.parquet"


def record(state: Path = STATE, now: Optional[pd.Timestamp] = None, read: Callable[[str], Optional[dict]] = _state, fetch=None, clock=None) -> dict:
    """One snapshot, stored under the hour it started in. A second call in the same hour does nothing; a failed hour stores nothing.
    Sweep 2026-11-20: one that finishes in a later hour is not stored either (read after its hour closed), as wallet_book.snap."""
    start = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    hour = start.floor("h")
    path = snap_path(state, hour)
    if path.exists():
        return {"status": "already taken", "hour": str(hour)}
    c = cohort(state, start, fetch)
    if c is None or not len(c):
        return {"status": "no cohort, nothing stored", "hour": str(hour)}
    rows, missed = [], {"hlp": 0, "user": 0}
    for v, g in zip(c["vault"], c["group"]):
        try:
            s = read(v)
        except Exception:
            s = None
        if not isinstance(s, dict):
            missed[g] = missed.get(g, 0) + 1
            continue
        rows += rows_of(v, g, s)
    n_user = int((c["group"] == "user").sum())
    if missed["hlp"] or missed["user"] > n_user // 2:
        return {"status": "vaults unread, nothing stored", "hour": str(hour), "missed": missed}
    done = clock() if clock is not None else (start if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None))
    if done.floor("h") != hour:
        return {"status": "ran past the hour, nothing stored", "hour": str(hour), "finished": str(done)}
    d = pd.DataFrame(rows, columns=SNAP_COLS)
    d["started"], d["finished"] = start, done
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    d.to_parquet(tmp, index=False)
    tmp.replace(path)                                                              # the hour appears whole or not at all
    held = d[d["coin"] != ""]
    return {"status": "ok", "hour": str(hour), "vaults": int(d["vault"].nunique()), "positions": int(len(held)), "coins": int(held["coin"].nunique()),
            "missed": missed, "seconds": round((pd.Timestamp.now(tz="UTC").tz_localize(None) - start).total_seconds(), 1) if now is None else None}


def snap_hours(state: Path = STATE) -> List[pd.Timestamp]:
    return sorted(pd.Timestamp(f"{p.parent.name} {p.stem}:00") for p in (Path(state) / "snaps").glob("*/*.parquet"))


# ------------------------------------------------------------------------------------------------ signals
def hour_signals(d: pd.DataFrame) -> pd.DataFrame:
    """coin x (vault_pos, hlp_pos) from one snapshot."""
    out = {}
    u = d[(d["group"] == "user") & (d["av"] >= MIN_AV)]
    n = u["vault"].nunique()
    held = u[u["coin"] != ""]
    if n and len(held):
        tilt = (held["value"] / held["av"]).clip(-CLIP, CLIP).groupby(held["coin"]).sum() / n
        out["vault_pos"] = tilt.where(held.groupby("coin")["vault"].nunique() >= MIN_HOLDERS)
    h = d[d["group"] == "hlp"]
    av = h.groupby("vault")["av"].first().sum()
    hh = h[h["coin"] != ""]
    if av > 0 and len(hh):
        out["hlp_pos"] = hh["value"].groupby(hh["coin"]).sum() / av
    return pd.DataFrame(out).reindex(columns=list(SIGNALS))


def signals(p: Dict[str, pd.DataFrame], state: Path = STATE, defined_from: pd.Timestamp = DEFINED_FROM) -> Dict[str, pd.DataFrame]:
    """hour x coin for each registered signal on the tape panel's grid (p["mid_close"]). NaN before `defined_from` and in hours not recorded.
    hlp_pos is 0 for a grid coin HLP did not hold in a recorded hour; vault_pos stays NaN where fewer than MIN_HOLDERS vaults hold it."""
    close = p["mid_close"]
    out = {k: pd.DataFrame(np.nan, index=close.index, columns=close.columns) for k in SIGNALS}
    for t in close.index[close.index >= defined_from]:
        f = snap_path(state, t)
        if not f.exists():
            continue
        s = hour_signals(pd.read_parquet(f))
        out["vault_pos"].loc[t] = s["vault_pos"].reindex(close.columns)
        out["hlp_pos"].loc[t] = s["hlp_pos"].reindex(close.columns).fillna(0.0)
    return out


def signal(p: Dict[str, pd.DataFrame], state: Path = STATE, defined_from: pd.Timestamp = DEFINED_FROM, name: str = "vault_pos") -> pd.DataFrame:
    """One signal, the same shape as fresh_flow.signal: hour x coin on the panel's grid."""
    return signals(p, state, defined_from)[name]


def status_line(state: Path = STATE) -> str:
    hours = snap_hours(state)
    if not hours:
        return ""
    latest = snap_path(state, hours[-1])
    try:
        if not latest.is_file() or latest.stat().st_size == 0:
            return (f"Vault book: {len(hours)} hourly snapshots since {hours[0]:%Y-%m-%d %H:%M}, "
                    f"newest {hours[-1]:%m-%d %H:%M} UTC unreadable (empty snapshot file).")
        d = pd.read_parquet(latest)
    except Exception as e:
        return (f"Vault book: {len(hours)} hourly snapshots since {hours[0]:%Y-%m-%d %H:%M}, "
                f"newest {hours[-1]:%m-%d %H:%M} UTC unreadable ({type(e).__name__}).")
    held = d[d["coin"] != ""]
    return (f"Vault book: {len(hours)} hourly snapshots since {hours[0]:%Y-%m-%d %H:%M}, newest {hours[-1]:%m-%d %H:%M} UTC with "
            f"{d['vault'].nunique()} vaults ({d.loc[d['group'] == 'hlp', 'vault'].nunique()} HLP) and {len(held)} positions; "
            f"signals defined from {DEFINED_FROM:%Y-%m-%d}, nothing scored before.")


def tick() -> dict:
    return record()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", nargs="?", default="show", choices=["record", "show"])
    a = ap.parse_args()
    if a.cmd == "record":
        print(json.dumps(record(), default=str))
    else:
        files = cohort_files()
        if files:
            c = pd.read_csv(files[-1], encoding="utf-8")
            print(f"Cohort {files[-1].stem}: {int((c['group'] == 'hlp').sum())} HLP addresses, {int((c['group'] == 'user').sum())} user vaults, "
                  f"user TVL ${c.loc[c['group'] == 'user', 'tvl'].sum():,.0f}")
    print(status_line() or "No snapshot yet.")


if __name__ == "__main__":
    main()
