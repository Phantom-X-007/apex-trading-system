"""Hyperliquid's own public data, cached locally. Rules for what is done with it are in docs/HL_EDGE.md.

python -m apex.hl_data market    bulk daily stats, daily candles for every perp, funding and spot candles for the carry coins
python -m apex.hl_data vaults    every vault's history (resumable)
python -m apex.hl_data wallets   a seeded random sample of wallets (resumable)
"""
from __future__ import annotations

import argparse
import json
import random
import time
from pathlib import Path
from typing import Dict, Iterable, List, Optional

import pandas as pd
import requests

from . import http_keepalive as keepalive
from . import ratelimit

INFO = "https://api.hyperliquid.xyz/info"
STATS = "https://d2v1fiwobg9w6.cloudfront.net"
LISTS = "https://stats-data.hyperliquid.xyz/Mainnet"
ROOT = Path("data/hl")
BULK = ("funding_rate", "open_interest", "hlp_positions", "daily_usd_volume_by_coin", "daily_notional_liquidated_by_coin")
CARRY = {"BTC": "UBTC", "ETH": "UETH", "SOL": "USOL", "HYPE": "HYPE", "ZEC": "UZEC"}
WALLET_SEED = 37
WALLET_SAMPLE = 2000
MIN_WALLET_VLM = 1e6
MIN_VAULT_PNL = 1000.0


def post(body: dict, pause: float = 1.3, tries: int = 6):
    """Stays well under the IP limit of 1200 weight a minute, which every process shares (apex.ratelimit); backs off on 429.
    The ledger, hl_shadow and the xyz refresh all read through here, as research: they wait while the budget is short."""
    for i in range(tries):
        time.sleep(pause)
        ratelimit.acquire(ratelimit.info_weight(body), "research")
        r = keepalive.post(INFO, json=body, timeout=60)         # the same request as requests.post, on a kept-alive connection
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(30 * (i + 1))
            continue
        r.raise_for_status()
        out = r.json()
        ratelimit.charge_items(body, out)
        return out
    raise RuntimeError(f"gave up on {body.get('type')}")


INTERVAL_MS = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000, "1h": 3_600_000, "2h": 7_200_000, "4h": 14_400_000,
               "8h": 28_800_000, "12h": 43_200_000, "1d": 86_400_000, "3d": 259_200_000, "1w": 604_800_000}


def _candles(coin: str, interval: str, start: int = 0) -> pd.DataFrame:
    """Candles labelled by their OPEN time (UTC, naive). The one still forming is left out (data-layer review, 2026-11-20): endTime is now, so
    the newest candle came back part-way through its period, was cached with a close that was only the latest trade, and read as that bar's
    close by every loader that does not cut at `now` (hl_xyz.load does; hl_search3.extended_panel, cap_study and hl_edge do not)."""
    now_ms = int(time.time() * 1000)
    rows = post({"type": "candleSnapshot", "req": {"coin": coin, "interval": interval, "startTime": start, "endTime": now_ms}})
    if not rows:
        return pd.DataFrame()
    d = pd.DataFrame(rows)
    if interval in INTERVAL_MS:
        d = d[d["t"].astype("int64") + INTERVAL_MS[interval] <= now_ms]
    d.index = pd.to_datetime(d["t"], unit="ms")
    for c in "ohlcv":
        d[c] = d[c].astype(float)
    return d[list("ohlcv")]


def _funding(coin: str, start: int = 0) -> pd.DataFrame:
    out: List[dict] = []
    while True:
        page = post({"type": "fundingHistory", "coin": coin, "startTime": start}, pause=2.5)
        if not page:
            break
        out += page
        start = page[-1]["time"] + 1
        if len(page) < 500:
            break
    d = pd.DataFrame(out)
    d.index = pd.to_datetime(d["time"], unit="ms")
    return pd.DataFrame({"rate": d["fundingRate"].astype(float), "premium": d["premium"].astype(float)})


def market() -> None:
    (ROOT / "stats").mkdir(parents=True, exist_ok=True)
    for ep in BULK:
        rows = requests.get(f"{STATS}/{ep}", timeout=120).json()["chart_data"]
        pd.DataFrame(rows).to_parquet(ROOT / "stats" / f"{ep}.parquet")
        print(ep, len(rows), flush=True)
    meta, ctx = post({"type": "metaAndAssetCtxs"})
    names = [u["name"] for u in meta["universe"]]
    known = set(pd.read_parquet(ROOT / "stats" / "daily_usd_volume_by_coin.parquet")["coin"])
    coins = sorted(c for c in set(names) | known if "/" not in c and "@" not in c)      # the stats also list spot pairs
    (ROOT / "d1").mkdir(exist_ok=True)
    for c in coins:
        p = ROOT / "d1" / f"{c}.parquet"
        if p.exists():
            continue
        try:
            d = _candles(c, "1d")
        except requests.HTTPError:
            continue
        if len(d):
            d.to_parquet(p)
    print("daily candles", len(list((ROOT / "d1").glob("*.parquet"))), flush=True)
    spot, sctx = post({"type": "spotMetaAndAssetCtxs"})
    tok = {t["index"]: t["name"] for t in spot["tokens"]}
    vol = {x["coin"]: float(x.get("dayNtlVlm", 0)) for x in sctx}
    pair: Dict[str, str] = {}
    for u in spot["universe"]:
        if tok[u["tokens"][1]] != "USDC":
            continue
        t = tok[u["tokens"][0]]
        if t in CARRY.values() and vol.get(u["name"], 0) > vol.get(pair.get(t, ""), -1):
            pair[t] = u["name"]
    (ROOT / "carry").mkdir(exist_ok=True)
    json.dump(pair, open(ROOT / "carry" / "pairs.json", "w", encoding="utf-8"))
    for perp, t in CARRY.items():
        _candles(pair[t], "1d").to_parquet(ROOT / "carry" / f"{t}_spot.parquet")
        _candles(perp, "1d").to_parquet(ROOT / "carry" / f"{perp}_perp.parquet")
        _funding(perp).to_parquet(ROOT / "carry" / f"{perp}_funding.parquet")
        print("carry", perp, flush=True)


def _done(path: Path, key: str) -> set:
    if not path.exists():
        return set()
    out = set()
    for line in open(path, encoding="utf-8"):
        try:
            out.add(json.loads(line)[key])
        except ValueError:
            pass
    return out


def _history(portfolio: Iterable) -> Optional[dict]:
    for name, h in portfolio:
        if name == "allTime":
            return {"av": h["accountValueHistory"], "pnl": h["pnlHistory"], "vlm": h.get("vlm")}
    return None


def vaults() -> None:
    ROOT.mkdir(parents=True, exist_ok=True)
    rows = requests.get(f"{LISTS}/vaults", timeout=120).json()
    keep = []
    for v in rows:
        s = v["summary"]
        if (s.get("relationship") or {}).get("type") == "child":
            continue
        pnl = next((p[1] for p in v["pnls"] if p[0] == "allTime"), [])
        if pnl and max(abs(float(x)) for x in pnl) >= MIN_VAULT_PNL:
            keep.append(s)
    print("vaults listed", len(rows), "to fetch", len(keep), flush=True)
    path = ROOT / "vaults.jsonl"
    done = _done(path, "address")
    with open(path, "a", encoding="utf-8") as f:
        for s in keep:
            a = s["vaultAddress"]
            if a in done:
                continue
            d = post({"type": "vaultDetails", "vaultAddress": a})
            h = _history(d["portfolio"]) if d else None
            if h:
                f.write(json.dumps({"address": a, "name": s["name"], "created": s["createTimeMillis"], "closed": s["isClosed"], **h}) + "\n")
                f.flush()


def wallet_sample() -> List[str]:
    p = ROOT / "wallet_sample.json"
    if p.exists():
        return json.load(open(p, encoding="utf-8"))
    rows = requests.get(f"{LISTS}/leaderboard", timeout=120).json()["leaderboardRows"]
    eligible = []
    for r in rows:
        perf = dict((k, v) for k, v in r["windowPerformances"])
        if float(perf["allTime"]["vlm"]) >= MIN_WALLET_VLM:
            eligible.append(r["ethAddress"])
    eligible.sort()
    pick = random.Random(WALLET_SEED).sample(eligible, min(WALLET_SAMPLE, len(eligible)))
    ROOT.mkdir(parents=True, exist_ok=True)
    json.dump(pick, open(p, "w", encoding="utf-8"))
    print("wallets listed", len(rows), "with volume", len(eligible), flush=True)
    return pick


def wallets() -> None:
    pick = wallet_sample()
    path = ROOT / "wallets.jsonl"
    done = _done(path, "address")
    with open(path, "a", encoding="utf-8") as f:
        for a in pick:
            if a in done:
                continue
            h = _history(post({"type": "portfolio", "user": a}))
            if h:
                f.write(json.dumps({"address": a, **h}) + "\n")
                f.flush()


def fills(address: str, start_ms: int, pause: float = 3.0) -> Optional[List[dict]]:
    """All fills since start_ms, oldest first; None if the 10,000 fills the API keeps do not reach back that far."""
    out: List[dict] = []
    t = start_ms
    while True:
        page = post({"type": "userFillsByTime", "user": address, "startTime": t, "aggregateByTime": True}, pause=pause)
        if not page:
            break
        out += page
        t = page[-1]["time"] + 1
        if len(page) < 2000:
            break
        if len(out) >= 10000:
            return None
    return out


if __name__ == "__main__":
    a = argparse.ArgumentParser()
    a.add_argument("what", choices=["market", "vaults", "wallets"])
    {"market": market, "vaults": vaults, "wallets": wallets}[a.parse_args().what]()
