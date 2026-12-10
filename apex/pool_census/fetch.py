"""Public-data fetchers for the pool census. Read-only: no keys, no signing, no account endpoints.

Each fetcher takes an injectable `post(url, json) -> obj` / `get(url, params) -> obj | bytes` so tests run on fixtures. Requests are
paced (HL: weight 20 + items/20 per fundingHistory page against 1,200/min per IP, GROUND_TRUTH 1.1; this keeps under ~1,100/min).
Venues reached from this PC on 2026-12-09: api.hyperliquid.xyz, api.bybit.com and www.okx.com public market data, data.binance.vision.
fapi.binance.com does not connect from here and is not worked around (AGENTS.md / memory: never route around a block); Binance perp
funding comes from the public monthly archive instead, which lags by a month.
"""
from __future__ import annotations

import io
import json
import time
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

HL_INFO = "https://api.hyperliquid.xyz/info"
BYBIT_FUNDING = "https://api.bybit.com/v5/market/funding/history"
OKX_FUNDING = "https://www.okx.com/api/v5/public/funding-rate-history"
BINANCE_VISION = "https://data.binance.vision/data/futures/um/monthly/fundingRate/{s}/{s}-fundingRate-{ym}.zip"
HLP_PARENT = "0xdfc24b077bc1425ad1dea75bcb6f8158e10df303"
DAY_MS = 86_400_000

Post = Callable[[str, Dict[str, Any]], Any]
Get = Callable[[str, Dict[str, Any]], Any]


def _requests_post(url: str, body: Dict[str, Any]) -> Any:   # pragma: no cover - network
    import requests
    for attempt in range(6):
        r = requests.post(url, json=body, timeout=30)
        if r.status_code == 429:
            time.sleep(8 * (attempt + 1))
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError("HL info kept answering 429")


def _requests_get(url: str, params: Dict[str, Any]) -> Any:   # pragma: no cover - network
    import requests
    r = requests.get(url, params=params, timeout=30)
    if url.endswith(".zip"):
        return r.content if r.status_code == 200 else b""
    r.raise_for_status()
    return r.json()


def hl_ctx(post: Post = _requests_post, dex: Optional[str] = None) -> List[Dict[str, Any]]:
    """Every live perp of one dex: name, OI in USD (OI x mark), hourly funding, premium, 24 h volume, growth mode, oracle, mid."""
    body: Dict[str, Any] = {"type": "metaAndAssetCtxs"}
    if dex:
        body["dex"] = dex
    meta, ctx = post(HL_INFO, body)
    out = []
    for u, c in zip(meta["universe"], ctx):
        if u.get("isDelisted"):
            continue
        mark = float(c.get("markPx") or 0)
        out.append({"coin": u["name"], "dex": dex or "", "oi_usd": float(c["openInterest"]) * mark, "funding": float(c["funding"]),
                    "premium": float(c.get("premium") or 0), "vol_usd": float(c["dayNtlVlm"]), "growth": u.get("growthMode"),
                    "mark": mark, "oracle": float(c.get("oraclePx") or 0), "mid": float(c["midPx"]) if c.get("midPx") else None})
    return out


def hl_funding_history(coin: str, start_ms: int, end_ms: int, post: Post = _requests_post, pace_s: float = 2.5) -> List[List[float]]:
    """[[time_ms, rate, premium]] from fundingHistory, paged 500 at a time."""
    recs: List[List[float]] = []
    t = start_ms
    while t < end_ms:
        page = post(HL_INFO, {"type": "fundingHistory", "coin": coin, "startTime": t, "endTime": end_ms})
        if pace_s:
            time.sleep(pace_s)
        if not page:
            break
        recs += [[int(x["time"]), float(x["fundingRate"]), float(x.get("premium") or 0)] for x in page]
        nt = int(page[-1]["time"]) + 1
        if len(page) < 500 or nt <= t:
            break
        t = nt
    return recs


def bybit_funding(symbol: str, start_ms: int, end_ms: int, get: Get = _requests_get) -> List[List[float]]:
    recs: List[List[float]] = []
    end = end_ms
    for _ in range(10):
        j = get(BYBIT_FUNDING, {"category": "linear", "symbol": symbol, "startTime": start_ms, "endTime": end, "limit": 200})
        page = (j.get("result") or {}).get("list") or []
        if not page:
            break
        recs += [[int(x["fundingRateTimestamp"]), float(x["fundingRate"])] for x in page]
        end = int(page[-1]["fundingRateTimestamp"]) - 1
        if len(page) < 200:
            break
    return sorted(recs)


def okx_funding(inst_id: str, start_ms: int, get: Get = _requests_get) -> List[List[float]]:
    recs: List[List[float]] = []
    after: Optional[str] = None
    for _ in range(10):
        params: Dict[str, Any] = {"instId": inst_id, "limit": 100}
        if after:
            params["after"] = after
        page = get(OKX_FUNDING, params).get("data") or []
        if not page:
            break
        recs += [[int(x["fundingTime"]), float(x["realizedRate"])] for x in page]
        after = page[-1]["fundingTime"]
        if int(after) < start_ms:
            break
    return sorted(r for r in recs if r[0] >= start_ms)


def binance_vision_funding(symbol: str, year_month: str, get: Get = _requests_get) -> List[List[float]]:
    """One month of Binance USD-M settlements from the public archive (calc_time, interval, rate CSV)."""
    raw = get(BINANCE_VISION.format(s=symbol, ym=year_month), {})
    if not raw:
        return []
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        text = zf.read(zf.namelist()[0]).decode()
    rows = [line.split(",") for line in text.strip().splitlines()[1:]]
    return [[int(r[0]), float(r[2])] for r in rows if len(r) >= 3]


def hlp_vault(post: Post = _requests_post) -> Dict[str, Any]:
    return post(HL_INFO, {"type": "vaultDetails", "vaultAddress": HLP_PARENT})


R4_PAIRS = [("xyz:GOLD", "okx", "XAU-USDT-SWAP"), ("xyz:GOLD", "bybit", "XAUUSDT"), ("xyz:SILVER", "okx", "XAG-USDT-SWAP"),
            ("xyz:SILVER", "bybit", "XAGUSDT"), ("xyz:CL", "okx", "CL-USDT-SWAP"), ("xyz:CL", "bybit", "CLUSDT"),
            ("xyz:BRENTOIL", "okx", "BZ-USDT-SWAP"), ("xyz:NVDA", "okx", "NVDA-USDT-SWAP"), ("xyz:NVDA", "bybit", "NVDAUSDT"),
            ("xyz:SKHX", "bybit", "SKHYNIXUSDT"), ("xyz:CRCL", "bybit", "CRCLUSDT")]
R6_PAIRS = [("UZEC", "@272", "ZEC"), ("HXMR", "@1193", "XMR"), ("USOL", "@156", "SOL"), ("UETH", "@151", "ETH"),
            ("XAUT0", "@182", "xyz:GOLD"), ("NVDAX", "@702", "xyz:NVDA")]


def r6_inputs(end_ms: int, post: Post = _requests_post) -> Dict[str, Any]:
    """Hourly candles of each R6 spot pair and its perp (31 days), and their books at three aggregation levels (read now)."""
    start = end_ms - 31 * DAY_MS
    out: Dict[str, Any] = {}
    for name, spot, perp in R6_PAIRS:
        cs = post(HL_INFO, {"type": "candleSnapshot", "req": {"coin": spot, "interval": "1h", "startTime": start, "endTime": end_ms}})
        cp = post(HL_INFO, {"type": "candleSnapshot", "req": {"coin": perp, "interval": "1h", "startTime": start, "endTime": end_ms}})
        deep: Dict[str, Dict[str, Any]] = {"spot": {}, "perp": {}}
        for leg, coin in (("spot", spot), ("perp", perp)):
            for nsf in (None, 4, 3):
                body: Dict[str, Any] = {"type": "l2Book", "coin": coin}
                if nsf:
                    body["nSigFigs"] = nsf
                deep[leg][str(nsf)] = post(HL_INFO, body)["levels"]
        out[name] = {"spot": spot, "perp": perp, "cs": [[c["t"], float(c["c"]), float(c["v"])] for c in cs],
                     "cp": [[c["t"], float(c["c"])] for c in cp], "deep": deep}
    return out


def snapshot(out_dir: Path, end_ms: int, n_main: int = 45, n_hip3: int = 40, post: Post = _requests_post, get: Get = _requests_get) -> Dict[str, str]:
    """Write the census inputs for the 30 days ending end_ms into out_dir (the same files `run` reads)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    start = end_ms - 30 * DAY_MS
    main = hl_ctx(post)
    dexes = [d["name"] for d in post(HL_INFO, {"type": "perpDexs"}) if d]
    hip3 = [row for dx in dexes for row in hl_ctx(post, dx)]
    main_coins = [r["coin"] for r in sorted(main, key=lambda r: -r["oi_usd"]) if not r["coin"].startswith("k")][:n_main]
    hip3_coins = [r["coin"] for r in sorted(hip3, key=lambda r: -r["oi_usd"])][:n_hip3]
    hip3_coins += [r["coin"] for r in hip3 if r["dex"] in ("io", "para") and r["oi_usd"] > 5e5 and r["coin"] not in hip3_coins]
    files = {
        "ctx.json": {"end_ms": end_ms, "main": main, "hip3": hip3},
        "funding_main.json": {"window": [start, end_ms], "hl": {c: hl_funding_history(c, start, end_ms, post) for c in main_coins},
                              "bybit": {c: bybit_funding(c + "USDT", start, end_ms, get) for c in main_coins},
                              "okx": {c: okx_funding(c + "-USDT-SWAP", start, get) for c in main_coins}},
        "funding_hip3.json": {"window": [start, end_ms], "hl": {c: hl_funding_history(c, start, end_ms, post) for c in hip3_coins + ["PAXG"]}},
        "hlp.json": hlp_vault(post),
        "tradfi.json": {"okx": {s: okx_funding(s, start, get) for c, v, s in R4_PAIRS if v == "okx"},
                        "bybit": {s: bybit_funding(s, start, end_ms, get) for c, v, s in R4_PAIRS if v == "bybit"}},
        "r6.json": r6_inputs(end_ms, post),
    }
    files["hlp_children.json"] = {c: post(HL_INFO, {"type": "vaultDetails", "vaultAddress": c})
                                  for c in files["hlp.json"]["relationship"]["data"]["childAddresses"]}
    for name, obj in files.items():
        (out_dir / name).write_text(json.dumps(obj), encoding="utf-8")
    return {k: str(out_dir / k) for k in files}
