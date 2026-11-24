"""An LLM desk call as a forward-scored source: written down before the outcome, scored against a random call, never traded and never read as a signal.

python -m apex.llm_desk enable    turns it on (it is off until then: a key being present is not consent to spend)
python -m apex.llm_desk run       records today's calls if due, then scores; scripts/fund_tick.py calls tick() hourly (docs/pending/llm_desk_wiring.md)
python -m apex.llm_desk score     scores what is recorded
python -m apex.llm_desk show      the table and the status line

Why it looks like this. The plan (APEX 2.0, "outside repos") takes TradingAgents' idea of a daily LLM call per coin and puts it where the
committee (apex/fund/committee.py, cluster 36) already sits: scored forward by apex/fwd_desk.py, "never as the trader". A model that has read
the internet remembers prices, so it cannot be backtested; the only honest score is one on calls written before the outcome. So:

- Once a day, between 01:00 and 04:00 UTC, each of the 10 most traded coins gets one compact factual brief (the last 30 daily returns, funding,
  open-interest change, and shock events from state/shocks if any), and the abliteration model (apex/idea_mill.py's key and client) answers
  with one JSON object: call (long, short or flat), confidence 0 to 1, and a one-line reason. The reply is validated strictly. A bad reply
  is recorded as invalid, not retried, so a day cannot be re-asked until it looks right.
- The call is appended to state/llm_desk/calls.jsonl with its timestamp and the day of the data it saw. The file is append-only, each line
  carries the hash of the line before it, and a call is refused if the data already holds a bar after the day it saw.
- Each call is recorded with a random control drawn in the same line: flat where the model is flat, else a coin flip from a hash of the coin and
  the day, so the control abstains exactly as often as the model.
- Scored 1, 3 and 7 days after the day it saw, on the daily close, as the signed return; the paired figure is the model's minus its control's.
  The 3 and 7 day figures use calls spaced that many days apart, so one move is not counted several times.

It never trades: there is no order, size, limit or weight in this file, and nothing reads calls as a signal. The only readers are its own score
and fwd_desk, which scores the record like every other forward source (plan_items). Brief text holds numbers and event types only; an event's
free text is never sent, because a planted instruction there would reach the model.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional

import numpy as np
import pandas as pd

from .fsutil import write_durable

STATE = Path("state/llm_desk")
UNIVERSE = Path("data/universe")           # Binance daily: close, qvol, funding (apex/data/perp_universe.py)
METRICS = Path("data/metrics")             # hourly Binance positioning, if cached: oi_usd (apex/data/metrics.py)
TOP_N = 10
LOOKBACK = 30
HORIZONS = (1, 3, 7)
RECORD_FROM_H, RECORD_TO_H = 1, 4          # UTC hours in which today's calls may be recorded; after that the day is skipped, not made up later
MAX_DATA_LAG_DAYS = 3                      # fail closed when universe data is stale (>3 days behind now) so stale snapshots never burn calls
SHOCK_DAYS = 7
MIN_CALLS = 60                             # per coin and horizon, directional and non-overlapping, before a cell can read as a verdict
T_BAR = 2.0
COST_BP = 13.0                             # the round trip the committee scores net of (cluster 31); the paired figure cancels it
MAX_TOKENS = 16000
LOCK_H = 2.0                               # a lock older than this is taken to belong to a run that died
VIEWS = ("long", "short", "flat")
SIGN = {"long": 1, "short": -1, "flat": 0}
STABLES = {"USDCUSDT", "FDUSDUSDT", "TUSDUSDT", "USDPUSDT", "BUSDUSDT", "DAIUSDT"}
KEYS = {"call", "confidence", "reason"}

SYSTEM = """You are an analyst on a crypto desk. For one perpetual future you get a short factual brief: its last 30 daily returns, daily funding, open-interest change, and any recent shock events. Give your view on its direction over the next one to seven days.

Your call is logged and scored against later prices and against a random call. It places no trade. "flat" is a good answer when you see no edge: you are scored on being right, not on activity.

Reply with one JSON object and nothing else, with exactly these keys:
{"call": "long" | "short" | "flat", "confidence": a number from 0 to 1, "reason": "one short line"}"""


# ------------------------------------------------------------------------------------------------ data
def _clock() -> pd.Timestamp:
    return pd.Timestamp.now(tz="UTC").tz_localize(None)


def load_universe(universe: Path = UNIVERSE, metrics: Path = METRICS) -> Dict[str, pd.DataFrame]:
    """{symbol: daily frame (close, qvol, funding, and oi when cached)} from the files the research already keeps. Empty when there are none."""
    out = {}
    for p in sorted(Path(universe).glob("*.parquet")):
        if p.stem in STABLES or not p.stem.endswith("USDT"):
            continue
        d = pd.read_parquet(p)
        d.index = pd.DatetimeIndex(d.index).normalize()
        m = Path(metrics) / f"{p.stem}_1h.parquet"
        if m.exists():
            try:
                d["oi"] = pd.read_parquet(m)["oi_usd"].resample("1D").last().reindex(d.index)
            except Exception:
                pass
        out[p.stem] = d
    return out


def base_name(symbol: str) -> str:
    return re.sub(r"^1000", "", symbol[:-4] if symbol.endswith("USDT") else symbol)


def top_coins(data: Dict[str, pd.DataFrame], asof: pd.Timestamp, n: int = TOP_N) -> List[str]:
    """The n most traded by mean quote volume over the 30 days to `asof`, using nothing after it."""
    vol = {}
    for s, d in data.items():
        if s in STABLES:
            continue
        w = d.loc[asof - pd.Timedelta(days=LOOKBACK - 1):asof]
        if len(w) >= LOOKBACK - 5 and asof in d.index and np.isfinite(d.loc[asof, "close"]):
            vol[s] = float(w["qvol"].mean())
    return sorted(vol, key=lambda s: (-vol[s], s))[:n]


def last_complete_day(data: Dict[str, pd.DataFrame], now: pd.Timestamp) -> Optional[pd.Timestamp]:
    """The newest finished day most coins have a bar for (a coin whose data stopped earlier does not hold the others back). Never today's."""
    today = now.normalize()
    days = [d.index[d.index < today].max() for d in data.values() if (d.index < today).any()]
    return pd.Timestamp(pd.Series(days).mode().max()) if days else None


def shock_rows(coin: str, now: pd.Timestamp, shocks_fn: Optional[Callable] = None) -> List[dict]:
    """Event type, size, unit and hours ago for this coin in the last SHOCK_DAYS. No free text. [] if there is no shock record."""
    try:
        if shocks_fn is None:
            from . import shocks
            shocks_fn = lambda n, h: shocks.recent(n, hours=h)
        rows = shocks_fn(now, SHOCK_DAYS * 24)
    except Exception:
        return []
    out = []
    for r in rows:
        if str(r.get("coin")) != coin:
            continue
        try:
            at = pd.Timestamp(str(r["detected_at"]).rstrip("Z"))
            at = at.tz_convert(None) if at.tzinfo else at
        except Exception:
            continue
        if at > now:
            continue
        out.append({"type": str(r.get("type"))[:40], "size": round(float(r.get("size") or 0), 2), "unit": str(r.get("size_unit"))[:12], "hours_ago": round((now - at).total_seconds() / 3600, 1)})
    return out[:10]


def build_brief(symbol: str, d: pd.DataFrame, asof: pd.Timestamp, now: pd.Timestamp, shocks_fn: Optional[Callable] = None) -> str:
    """The brief for one coin as compact JSON. Only data up to `asof` (a finished day) goes in: rows after it are cut here."""
    d = d.loc[:asof]
    w = d.iloc[-(LOOKBACK + 1):]
    ret = (w["close"].pct_change(fill_method=None).iloc[1:] * 100).round(2)
    fund = (w["funding"].iloc[1:] * 1e4).round(2) if "funding" in w else pd.Series(dtype=float)
    brief = {"coin": base_name(symbol), "last_day": str(asof.date()), "daily_returns_pct_oldest_first": [None if not np.isfinite(x) else float(x) for x in ret],
             "funding_bp_per_day_oldest_first": [None if not np.isfinite(x) else float(x) for x in fund]}
    if "oi" in d and d["oi"].notna().sum() > 8:
        oi = d["oi"].dropna()
        brief["open_interest_change_pct"] = {f"{k}d": round(float((oi.iloc[-1] / oi.iloc[-1 - k] - 1) * 100), 1) for k in (7, 30) if len(oi) > k and oi.iloc[-1 - k] > 0}
    else:
        brief["open_interest_change_pct"] = None
    brief["shock_events_last_7d"] = shock_rows(base_name(symbol), now, shocks_fn)
    return json.dumps(brief, separators=(",", ":"))


# ------------------------------------------------------------------------------------------------ the reply, strictly
class BadReply(ValueError):
    pass


def _classify_error(err: str) -> str:
    """Categorize a provider or reply failure for diagnostics and fail-fast handling (no secrets)."""
    low = (err or "").lower()
    if "http 402" in low or "insufficient_credits" in low or "billing account" in low or "payment required" in low:
        return "billing"
    if "http 401" in low or "http 403" in low or "invalid_api_key" in low or "unauthorized" in low or "forbidden" in low:
        return "auth"
    if "http 429" in low or "rate limit" in low or "too many requests" in low:
        return "rate_limit"
    if "badreply" in low:
        return "bad_reply"
    if "max_tokens" in low or "cut off" in low:
        return "truncated"
    if "network error" in low or "timeout" in low or "connection" in low:
        return "network"
    if "http 5" in low:
        return "http_5xx"
    return "other"


def validate(text: str) -> dict:
    """The call in a reply, or BadReply. Exactly one JSON object (optional leading closed <think>...</think> block and one code fence around
    the JSON are tolerated), exactly the three keys, call one of long, short or flat in lower case, confidence a real number in [0, 1] and not
    a boolean, reason a non-empty single line of at most 200 characters."""
    if not isinstance(text, str):
        raise BadReply("reply text must be a string")
    t = text.lstrip("\ufeff").strip()
    think = re.match(r"^(?:<think>.*?</think>\s*)+", t, re.S)
    if think:
        t = t[think.end():].strip()
    m = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", t, re.S)
    if m:
        t = m.group(1)
    try:
        obj = json.loads(t)
    except ValueError:
        raise BadReply("not a single JSON object") from None
    if not isinstance(obj, dict) or set(obj) != KEYS:
        raise BadReply("keys must be exactly call, confidence, reason")
    call, conf, reason = obj["call"], obj["confidence"], obj["reason"]
    if not isinstance(call, str) or call not in VIEWS:
        raise BadReply("call must be long, short or flat")
    if isinstance(conf, bool) or not isinstance(conf, (int, float)) or not math.isfinite(conf) or not 0 <= conf <= 1:
        raise BadReply("confidence must be a number from 0 to 1")
    if not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 200 or "\n" in reason.strip():
        raise BadReply("reason must be one non-empty line of at most 200 characters")
    return {"call": call, "confidence": float(conf), "reason": reason.strip()}


def control_view(coin: str, asof: str, view: str) -> str:
    """The random control: flat when the model is flat, else long or short by a hash of the coin and the day."""
    if view == "flat":
        return "flat"
    h = hashlib.sha256(f"llm_desk_control|{coin}|{asof}".encode()).digest()[0]
    return "long" if h & 1 else "short"


# ------------------------------------------------------------------------------------------------ the record
def _read(state: Path) -> List[dict]:
    p = Path(state) / "calls.jsonl"
    rows = []
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue                                       # a half-written last line is skipped, never repaired
    return rows


def _line_hash(line: str) -> str:
    return hashlib.sha256(line.encode()).hexdigest()[:16]


def append(state: Path, row: dict) -> dict:
    """Appends one line, chained to the one before it. The file is only ever opened for append."""
    p = Path(state) / "calls.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    prev = ""
    if p.exists():
        lines = [x for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]
        prev = _line_hash(lines[-1]) if lines else ""
    row = {**row, "prev": prev}
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, separators=(",", ":"), ensure_ascii=False, allow_nan=False) + "\n")
    return row


def chain_ok(state: Path = STATE) -> bool:
    lines = [x for x in (Path(state) / "calls.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()] if (Path(state) / "calls.jsonl").exists() else []
    prev = ""
    for ln in lines:
        try:
            if json.loads(ln).get("prev") != prev:
                return False
        except ValueError:
            return False
        prev = _line_hash(ln)
    return True


def enabled(state: Path = STATE) -> bool:
    return (Path(state) / "enabled").exists()


def record_day(client, data: Dict[str, pd.DataFrame], now: Optional[pd.Timestamp] = None, state: Path = STATE, shocks_fn: Optional[Callable] = None,
               model: str = "") -> dict:
    """One call per top coin for the last finished day, appended before any outcome exists. Idempotent for a day: a coin already recorded
    (valid or invalid) for that day is not asked again. Fails closed on stale universe data (>MAX_DATA_LAG_DAYS behind now) and stops
    immediately on provider-wide billing/auth errors (HTTP 401/402/403) instead of writing 10 invalid rows."""
    now = now if now is not None else _clock()
    asof = last_complete_day(data, now)
    if asof is None:
        return {"status": "no data"}
    lag_days = int((now.normalize() - asof).days)
    if lag_days > MAX_DATA_LAG_DAYS:
        return {"status": "stale data", "asof": str(asof.date()), "lag_days": lag_days}
    coins = top_coins(data, asof)
    done = {(r["symbol"], r["asof"]) for r in _read(state) if r.get("symbol")}
    made, invalid = 0, 0
    for s in coins:
        key = (s, str(asof.date()))
        if key in done:
            continue
        d = data[s]
        entry_close = float(d.loc[asof, "close"])
        if not math.isfinite(entry_close) or entry_close <= 0:
            continue
        brief = build_brief(s, d, asof, now, shocks_fn)
        row = {"symbol": s, "coin": base_name(s), "asof": str(asof.date()), "recorded_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
               "entry_close": entry_close, "brief_sha": hashlib.sha256(brief.encode()).hexdigest()[:16], "brief": brief}
        try:
            reply = client.complete(SYSTEM, brief)
            text = getattr(reply, "text", None)
            if not isinstance(text, str):
                raise BadReply("reply missing text")
            call = validate(text)
            row.update(status="ok", model=getattr(reply, "model", model) or model, **call, control=control_view(s, row["asof"], call["call"]))
            made += 1
        except Exception as e:
            err_msg = f"{type(e).__name__}: {str(e)[:160]}"
            kind = _classify_error(err_msg)
            if kind in ("billing", "auth"):
                # Provider-wide account error (e.g. HTTP 402 insufficient_credits): fail closed immediately without poisoning calls.jsonl
                return {"status": "provider_error", "error_kind": kind, "error": err_msg, "asof": str(asof.date()),
                        "calls": made, "invalid": invalid, "coins": len(coins)}
            row.update(status="invalid", error_kind=kind, error=err_msg, model=model)
            invalid += 1
        append(state, row)
    return {"status": "recorded", "asof": str(asof.date()), "calls": made, "invalid": invalid, "coins": len(coins)}


# ------------------------------------------------------------------------------------------------ scoring
def _t(x: np.ndarray) -> float:
    if len(x) < 2:
        return 0.0
    sd = float(np.std(x, ddof=1))
    return float(np.mean(x) / (sd / math.sqrt(len(x)))) if sd > 1e-12 else 0.0


def _spaced(rows: List[dict], h: int) -> List[dict]:
    """Calls at least h days apart, earliest first, so a 3 or 7 day move is one observation."""
    out, last = [], None
    for r in sorted(rows, key=lambda r: r["asof"]):
        day = pd.Timestamp(r["asof"])
        if last is None or (day - last).days >= h:
            out.append(r)
            last = day
    return out


def score(state: Path = STATE, data: Optional[Dict[str, pd.DataFrame]] = None, write: bool = True) -> dict:
    """Per coin and horizon: directional calls scored, the model's mean signed return, the control's, the paired mean and its t (over calls spaced
    h days apart), and whether the cell clears the bar. A flat call earns zero and is not in the paired figure, because its control is flat too."""
    data = data if data is not None else load_universe()
    rows = [r for r in _read(state) if r.get("status") == "ok"]
    cells = []
    for s in sorted({r["symbol"] for r in rows}):
        mine = [r for r in rows if r["symbol"] == s]
        close = data[s]["close"] if s in data else pd.Series(dtype=float)
        for h in HORIZONS:
            pts = []
            for r in _spaced([x for x in mine if x["call"] != "flat"], h):
                t0, t1 = pd.Timestamp(r["asof"]), pd.Timestamp(r["asof"]) + pd.Timedelta(days=h)
                if t0 in close.index and t1 in close.index and np.isfinite(close[t0]) and np.isfinite(close[t1]) and close[t0] > 0:
                    ret = float(close[t1] / close[t0] - 1)
                    pts.append((SIGN[r["call"]] * ret, SIGN[r["control"]] * ret))
            a = np.array(pts, dtype=float).reshape(-1, 2)
            diff = a[:, 0] - a[:, 1]
            t = _t(diff)
            cells.append({"coin": base_name(s), "symbol": s, "hold_d": h, "calls": len(mine), "flat": sum(x["call"] == "flat" for x in mine), "scored": int(len(a)),
                          "model_bp": float(a[:, 0].mean() * 1e4) if len(a) else 0.0, "model_net_bp": float(a[:, 0].mean() * 1e4 - COST_BP) if len(a) else 0.0,
                          "control_bp": float(a[:, 1].mean() * 1e4) if len(a) else 0.0, "paired_bp": float(diff.mean() * 1e4) if len(a) else 0.0, "t": t,
                          "clears": bool(len(a) >= MIN_CALLS and diff.mean() > 0 and t >= T_BAR)})
    all_rows = _read(state)
    invalid_rows = [r for r in all_rows if r.get("status") == "invalid"]
    invalid_reasons: Dict[str, int] = {}
    for r in invalid_rows:
        k = r.get("error_kind") or _classify_error(str(r.get("error") or ""))
        invalid_reasons[k] = invalid_reasons.get(k, 0) + 1
    out = {"scored": str(_clock()), "records": len(all_rows), "invalid": len(invalid_rows),
           "invalid_reasons": invalid_reasons,
           **({"last_invalid_error": str(invalid_rows[-1].get("error") or "")[:160]} if invalid_rows else {}),
           "chain_ok": chain_ok(state),
           "bar": f"paired mean above 0 and t >= {T_BAR} after {MIN_CALLS} directional calls per coin and horizon", "cells": cells,
           "cells_clearing": sum(c["clears"] for c in cells), "cells_total": len(cells)}
    if write:
        write_durable(Path(state) / "summary.json", json.dumps(out, indent=1, allow_nan=False), backup=False)
    return out


def table(s: dict) -> str:
    rows = ["Forward only. Nothing here decides anything before 60 directional calls per coin; the paired figure is the model less its random control.",
            f"{'coin':7} {'hold':>4} {'calls':>5} {'flat':>4} {'scored':>6} {'model bp':>9} {'random bp':>9} {'paired bp':>9} {'t':>6}"]
    for c in s["cells"]:
        rows.append(f"{c['coin']:7} {c['hold_d']:>3}d {c['calls']:>5} {c['flat']:>4} {c['scored']:>6} {c['model_bp']:>+9.1f} {c['control_bp']:>+9.1f} {c['paired_bp']:>+9.1f} "
                    f"{c['t']:>+6.2f}{'  CLEARS' if c['clears'] else ''}" if c["scored"] >= 5 else f"{c['coin']:7} {c['hold_d']:>3}d {c['calls']:>5} {c['flat']:>4} {c['scored']:>6}")
    return "\n".join(rows)


# ------------------------------------------------------------------------------------------------ fwd_desk
def signals(index: pd.DatetimeIndex, state: Path = STATE, hold_h: int = 24) -> Dict[str, pd.DataFrame]:
    """fwd_desk's shape (see kronos_fwd.signals): one frame per signal, hour x coin, long +1, short -1, flat 0, carried for `hold_h` hours from
    the time the call was recorded and never before it. The coin is the Hyperliquid name, as the tape's columns are. {} when nothing is recorded."""
    rows = [r for r in _read(state) if r.get("status") == "ok"]
    if not rows:
        return {}
    out = {}
    for name, field in (("llm_call", "call"), ("llm_random", "control")):
        per: Dict[pd.Timestamp, Dict[str, float]] = {}
        for r in rows:
            at = pd.Timestamp(r["recorded_at"].rstrip("Z")).floor("h")
            per.setdefault(at, {})[r["coin"]] = float(SIGN[r[field]])
        grid = index.union(pd.DatetimeIndex(list(per)))
        f = pd.DataFrame(per).T.sort_index().reindex(grid).ffill(limit=hold_h).reindex(index)
        out[name] = f.dropna(axis=1, how="all")
    return out


def plan_items(index: pd.DatetimeIndex, state: Path = STATE) -> list:
    """fwd_desk.plan()'s tuples (source, signal, frame, universes, holds, read the timing cell): the call and its random control, crypto, held 24 hours."""
    return [("llm", name, f, ("crypto",), (24,), False) for name, f in signals(index, state).items() if f.shape[1]]


def status_line(state: Path = STATE) -> str:
    rows = _read(state)
    if not enabled(state):
        return "LLM desk call: off. `python -m apex.llm_desk enable` turns it on." if rows else ""
    ok = [r for r in rows if r.get("status") == "ok"]
    inv = [r for r in rows if r.get("status") != "ok"]
    days = len({r["asof"] for r in ok})
    detail = ""
    if inv:
        counts: Dict[str, int] = {}
        for r in inv:
            k = r.get("error_kind") or _classify_error(str(r.get("error") or ""))
            counts[k] = counts.get(k, 0) + 1
        detail = " (" + ", ".join(f"{k}: {v}" for k, v in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))) + ")"
    return f"LLM desk call: {len(ok)} calls over {days} days recorded, {len(inv)} invalid{detail}; forward only, scored against a random call, never traded."


# ------------------------------------------------------------------------------------------------ the daily step
def due(state: Path = STATE, now: Optional[pd.Timestamp] = None, data: Optional[Dict[str, pd.DataFrame]] = None) -> bool:
    now = now if now is not None else _clock()
    if not RECORD_FROM_H <= now.hour < RECORD_TO_H:
        return False
    marker = Path(state) / "last_run.txt"
    return not (marker.exists() and marker.read_text(encoding="utf-8").strip() == str(now.date()))


def tick(state: Path = STATE, now: Optional[pd.Timestamp] = None, data: Optional[Dict[str, pd.DataFrame]] = None, client=None, shocks_fn: Optional[Callable] = None) -> dict:
    """For fund_tick, hourly: records once in the 01 to 04 UTC window when on, then scores. Off, or outside the window, it only scores."""
    now = now if now is not None else _clock()
    out: dict = {}
    if not enabled(state):
        return {"status": "off"}
    data = data if data is not None else load_universe()
    if due(state, now) and data:
        if client is None:
            from . import idea_mill
            from .desk.llm import AbliterationClient
            key = idea_mill._key()
            if not key:
                return {"status": "no key"}
            client = AbliterationClient(key, temperature=0.2, max_tokens=MAX_TOKENS)
        lock = Path(state) / "running.txt"
        if lock.exists():
            try:
                lock_ts = pd.Timestamp(lock.read_text(encoding="utf-8").strip())
                if pd.notna(lock_ts) and (now - lock_ts) < pd.Timedelta(hours=LOCK_H):
                    return {"status": "running"}                       # two copies would ask the same coins twice
            except (OSError, ValueError, TypeError):
                pass
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text(str(now), encoding="utf-8")
        try:
            out = record_day(client, data, now, state, shocks_fn)
        finally:
            lock.unlink(missing_ok=True)
        if out.get("status") == "recorded":
            (Path(state) / "last_run.txt").write_text(str(now.date()), encoding="utf-8")
    if data and (Path(state) / "calls.jsonl").exists():
        s = score(state, data)
        out["cells_clearing"], out["records"] = s["cells_clearing"], s["records"]
    out.setdefault("status", "not due")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", nargs="?", default="show", choices=["enable", "run", "score", "show"])
    a = ap.parse_args(argv)
    if a.cmd == "enable":
        STATE.mkdir(parents=True, exist_ok=True)
        (STATE / "enabled").write_text(str(_clock()), encoding="utf-8")
    if a.cmd == "run":
        print(json.dumps(tick(), default=str))
    if a.cmd == "score":
        print(table(score()))
    p = STATE / "summary.json"
    if a.cmd == "show" and p.exists():
        print(table(json.loads(p.read_text(encoding="utf-8"))))
    print(status_line() or "LLM desk call: nothing recorded.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
