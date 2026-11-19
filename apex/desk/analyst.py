"""The Analyst: an LLM reads public hourly numbers and writes directional calls to a log for scoring.

Advisory only. It returns nothing the Risk Officer or Executioner reads. The prompt holds numbers computed here
and no outside text, and it holds no account or position data, so no portfolio is disclosed to the provider.
Spend is capped: at most one batch every EVERY_H hours and MAX_BATCHES_PER_DAY a day.
"""
from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from .llm import LLMError

EVERY_H = 4.0
MAX_BATCHES_PER_DAY = 6
HORIZONS = (1, 4, 24)
VIEWS = ("long", "short", "flat")

SYSTEM = """You are the market analyst on a crypto perpetual futures desk. You get hourly statistics per coin.
Say which coins you expect to move, and in which direction, over the stated horizon. A round trip costs 13 basis
points, so only call a direction when you expect the move to exceed that. "flat" is a good answer and is expected
for most coins most of the time. Your calls are logged and scored against later prices. They do not place trades.

Reply with one JSON object and nothing else:
{"calls":[{"coin":"BTC","view":"long|short|flat","confidence":0.0,"horizon_h":1|4|24,"thesis":"one short sentence"}]}"""


def load_cached_panel(cache_dir: str = "data/live_hl", coins: Optional[List[str]] = None,
                      now: Optional[pd.Timestamp] = None) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Closed hourly bars from the paper book's cache. No network, and the cache is not written to."""
    now = now or pd.Timestamp.now(tz="UTC").tz_localize(None)
    d = Path(cache_dir)
    names = coins or sorted(p.name[:-len("_1h.parquet")] for p in d.glob("*_1h.parquet"))
    close, vol, fund, bars = {}, {}, {}, {}
    from ..fsutil import read_parquet_safe
    unreadable: List[str] = []
    for c in names:
        x = read_parquet_safe(d / f"{c}_1h.parquet", unreadable)     # lane F, F-3: one torn file leaves that coin out, noted, not the tick
        if x is None:
            continue
        bars[c] = x[x.index + pd.Timedelta(hours=1) <= now]
    from ..edges import fresh_coins
    live, skipped = fresh_coins({c: (x.index[-1] if len(x) else None) for c, x in bars.items()})
    for c in live:                                           # a delisted coin (TON, from 2026-06-15) is skipped, not shown at its last price
        x = bars[c]
        close[c], vol[c] = x["close"], x["volume"] * x["close"]
        f = read_parquet_safe(d / f"{c}_funding.parquet", unreadable)
        if f is not None and "rate" in f:
            f = f["rate"]
            fund[c] = f[f.index <= now]
    P = pd.concat(close, axis=1).sort_index() if close else pd.DataFrame()
    V = pd.concat(vol, axis=1).reindex(P.index) if vol else pd.DataFrame()
    F = pd.concat(fund, axis=1).sort_index() if fund else pd.DataFrame()
    P.attrs["skipped"] = skipped
    P.attrs["unreadable"] = unreadable
    return P, V, F


def build_snapshot(P: pd.DataFrame, V: pd.DataFrame, F: pd.DataFrame) -> Dict[str, dict]:
    out = {}
    for c in P.columns:
        px = P[c].dropna()
        if len(px) < 24 * 8:
            continue
        ret = lambda h: round(float(px.iloc[-1] / px.iloc[-1 - h] - 1) * 100, 2)
        hourly = px.pct_change().iloc[-24:]
        v = V[c].dropna() if c in V else pd.Series(dtype=float)
        v_ratio = float(v.iloc[-24:].sum() / (v.iloc[-24 * 30:].mean() * 24)) if len(v) >= 48 and v.iloc[-24 * 30:].mean() > 0 else None
        f = F[c].dropna().iloc[-24:] if c in F else pd.Series(dtype=float)
        out[c] = {"price": float(px.iloc[-1]), "ret_1h_pct": ret(1), "ret_4h_pct": ret(4), "ret_24h_pct": ret(24), "ret_7d_pct": ret(24 * 7),
                  "vol_24h_ann_pct": round(float(hourly.std() * math.sqrt(8760)) * 100, 1),
                  "volume_vs_30d": None if v_ratio is None else round(v_ratio, 2),
                  "funding_24h_ann_pct": round(float(f.sum()) * 365 * 100, 1) if len(f) else None}
    return out


def parse_calls(text: str, universe) -> Tuple[List[dict], int]:
    """Strict: a malformed call is dropped and counted, never repaired. Returns (calls, dropped)."""
    s = text.strip()
    a, b = s.find("{"), s.rfind("}")
    try:
        raw = json.loads(s[a:b + 1])["calls"] if a >= 0 and b > a else None
    except (json.JSONDecodeError, KeyError, TypeError):
        raw = None
    if not isinstance(raw, list):
        return [], 1
    calls, dropped, seen = [], 0, set()
    for c in raw:
        try:
            coin, view, conf, hz = c["coin"], c["view"], float(c["confidence"]), int(c["horizon_h"])
        except (KeyError, TypeError, ValueError):
            dropped += 1
            continue
        if coin not in universe or coin in seen or view not in VIEWS or hz not in HORIZONS or not 0.0 <= conf <= 1.0:
            dropped += 1
            continue
        seen.add(coin)
        calls.append({"coin": coin, "view": view, "confidence": conf, "horizon_h": hz, "thesis": str(c.get("thesis", ""))[:300]})
    return calls, dropped


class Analyst:
    def __init__(self, client, state_dir: Path, every_h: float = EVERY_H, max_per_day: int = MAX_BATCHES_PER_DAY):
        self.client, self.every_h, self.max_per_day = client, every_h, max_per_day
        self.dir = Path(state_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.log_path, self.state_path = self.dir / "analyst_calls.jsonl", self.dir / "analyst_state.json"

    def _state(self) -> dict:
        return json.loads(self.state_path.read_text(encoding="utf-8")) if self.state_path.exists() else {}

    def due(self, now: datetime) -> Optional[str]:
        """None when a batch may run, otherwise why it may not."""
        s = self._state()
        if s.get("day") == now.strftime("%Y-%m-%d") and s.get("n", 0) >= self.max_per_day:
            return "daily_cap"
        if s.get("last") and (now - datetime.fromisoformat(s["last"])).total_seconds() < self.every_h * 3600 - 300:
            return "not_due"
        return None

    def run(self, snapshot: Dict[str, dict], mids: Dict[str, float], now: Optional[datetime] = None) -> dict:
        now = now or datetime.now(timezone.utc)
        if self.client is None:
            return {"status": "no_key"}
        why = self.due(now)
        if why:
            return {"status": why}
        if not snapshot:
            return {"status": "no_data"}
        user = "Hourly statistics, UTC " + now.strftime("%Y-%m-%d %H:%M") + ":\n" + json.dumps(snapshot)
        s = self._state()                                     # count the attempt before calling: failures also cost money
        n = s.get("n", 0) + 1 if s.get("day") == now.strftime("%Y-%m-%d") else 1
        self.state_path.write_text(json.dumps({"last": now.isoformat(), "day": now.strftime("%Y-%m-%d"), "n": n}), encoding="utf-8")
        try:
            reply = self.client.complete(SYSTEM, user)
        except LLMError as e:
            return {"status": "error", "error": str(e)}
        calls, dropped = parse_calls(reply.text, set(snapshot))
        batch = now.isoformat(timespec="seconds")
        with open(self.log_path, "a", encoding="utf-8") as f:
            for c in calls:
                f.write(json.dumps({"batch": batch, "provider": reply.provider, "model": reply.model, **c, "mid": mids.get(c["coin"]),
                                    "prompt_sha": hashlib.sha256(user.encode()).hexdigest()[:16],
                                    "reply_sha": hashlib.sha256(reply.text.encode()).hexdigest()[:16]}) + "\n")
        active = sum(c["view"] != "flat" for c in calls)
        return {"status": "ok", "provider": reply.provider, "model": reply.model, "calls": len(calls), "directional": active,
                "dropped": dropped, "usage": reply.usage}

    def calls(self) -> List[dict]:
        if not self.log_path.exists():
            return []
        return [json.loads(x) for x in self.log_path.read_text(encoding="utf-8").splitlines() if x.strip()]
