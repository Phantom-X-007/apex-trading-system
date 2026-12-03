"""The APEX 2.0 systems in one read for the new Control Center (/api/apex2), and the reads behind the panels that were "not connected
yet" until 2026-11-20 (/api/candles, /api/ideas, /api/shocks). Read-only: files and tables, and one public exchange read (candles).

venues: every venue profile (apex/venue_profiles.py) with what is unverified, and whether its market is open now (apex/venue_calendar.py).
liquidation: mainnet's last liquidation watch (state/mainnet/liq_watch.json, written at each account read; absent until mainnet runs).
clone_groups: books whose daily returns move together (apex/clone_guard.py) over the shadow books' daily files, cached for an hour.
runners, trials: the one runner list and the firm-wide trial count.
stops: the exchange-side protective stops (apex/live/exch_stops.py) as each copy last recorded them: the testnet copy's in its runner's
  testnet folder, mainnet's in state/mainnet. The record of the last sync, never the exchange's own list: the page says when it was made.
clock: this PC's clock against Hyperliquid's, as hl_status.record_clock last measured it (health.json "clock").
accounts: the owner's setup checklist of venues and accounts, each one's state worked out from what this checkout can see. Never an address.
ledger: transfers and profit sweeps recorded in state/treasury/*.jsonl, when any exist. Nothing here moves money.

candles(): Hyperliquid mainnet's public candleSnapshot, through an injectable post, cached 60 s in this process. A failed read says why;
  no line is ever drawn from anything but the exchange's answer.
ideas(): the idea mill's queues (state/ideas/*.json, apex/idea_mill.py) and the desk notes beside them. Hypotheses, not trials.
shocks(): the shock recorder's events (state/shocks/<date>.jsonl, apex/shocks.py) of the last 48 hours, newest first.
"""
from __future__ import annotations

import json
import math
import re
import threading
import time
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .w50_truth_patches import (
    coerce_flashloan_mev_suite_shape,
    read_active_testnet_runner,
)

LIQ = Path("state/mainnet/liq_watch.json")
SHADOW = Path("state/fund/hl_shadow")
MAINNET = Path("state/mainnet")
TESTNET = Path("state/testnet")
EXEC = Path("state/hl_core_exec")
HEALTH = Path("state/fund/health.json")
IDEAS = Path("state/ideas")
SHOCKS = Path("state/shocks")
TREASURY = Path("state/treasury")
_cache: Dict[str, tuple] = {}

CANDLE_TTL_S = 60.0
CANDLE_READS_MIN = 8           # new reads of the exchange a minute, all coins together: a page (or a team link) asking for coin after coin waits
DEPTH_TTL_S = 15.0
DEPTH_READS_MIN = 12
VIEWER_DEPTH_RESERVE = 4       # reserve 4 of 12/min depth reads exclusively for the owner
# How far back each interval reads: about 150 to 400 bars, enough to see the trend around our fills without a heavy answer.
CANDLE_SPAN = {"15m": timedelta(days=3), "1h": timedelta(days=10), "4h": timedelta(days=45), "1d": timedelta(days=365)}
_COIN = re.compile(r"^[A-Za-z0-9]{1,20}(?::[A-Za-z0-9]{1,20})?$")       # BTC, kPEPE, xyz:GOLD (a builder market)
_NAME = re.compile(r"^[a-z0-9_]{1,40}$")
_ADDR = re.compile(r"0x[0-9a-fA-F]{40}(?![0-9a-fA-F])")
SHOCK_HOURS = 48
MAX_SHOCKS = 500


def _read(p: Path) -> dict:
    try:
        d = json.loads(Path(p).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _mask(o):
    """Every full 0x address as its first six and last four characters (the portfolio page's form), so no ledger row hands one out."""
    if isinstance(o, str):
        return _ADDR.sub(lambda m: m.group(0)[:6] + "…" + m.group(0)[-4:], o)
    if isinstance(o, dict):
        return {k: _mask(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_mask(v) for v in o]
    return o


def _when(v) -> Optional[datetime]:
    """A stamp as an aware UTC time: ISO text (no zone means UTC, as the system writes them) or epoch seconds or milliseconds."""
    try:
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return datetime.fromtimestamp(v / 1000 if v > 1e11 else v, tz=timezone.utc)
        if isinstance(v, str) and v:
            d = datetime.fromisoformat(v.replace("Z", "+00:00").replace(" ", "T"))
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None
    return None


def venues(now: datetime = None) -> list:
    from .. import venue_calendar as vc, venue_profiles as vp
    now = now or datetime.now(timezone.utc)
    out = []
    for name, p in vp.PROFILES.items():
        d = asdict(p)
        d.pop("verified", None)
        d["unverified"] = vp.unverified(name)
        try:
            d["now"] = vc.status(name, "", now)
        except (KeyError, ValueError):
            d["now"] = None
        out.append(d)
    return out


def clone_groups(folder: Path = SHADOW, ttl_s: float = 3600.0) -> dict:
    hit = _cache.get("clones")
    if hit and time.time() - hit[0] < ttl_s:
        return hit[1]
    from .. import clone_guard as cg
    try:
        g, short = cg.groups(cg._load(Path(folder)))
        res = {"threshold": cg.THRESHOLD, "window_days": cg.WINDOW, "groups": g, "too_little_history": short, "source": str(folder),
               "at": datetime.now(timezone.utc).isoformat()}
    except Exception as e:                                   # a missing or unreadable folder: say so, never a made-up answer
        res = {"error": f"{type(e).__name__}: {str(e)[:160]}", "source": str(folder)}
    _cache["clones"] = (time.time(), res)
    return res


# ------------------------------------------------------------------------------------------------ exchange stops and the clock
def testnet_runner() -> Optional[str]:
    """The runner the testnet copy follows (state/testnet/runner.txt), or None. A name that is not a plain folder name is ignored."""
    try:
        n = (TESTNET / "runner.txt").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return n if _NAME.match(n) else None


def _stop_record(folder: Path, on: bool, switch: str, pct: Optional[float]) -> dict:
    from ..live import exch_stops as xs
    p = Path(folder) / xs.STATUS
    st = xs.status(Path(folder))
    rows = []
    for coin, r in sorted((st.get("resting") or {}).items()):
        if not isinstance(r, dict):
            continue
        try:
            side = int(r.get("side") or 0)
        except (TypeError, ValueError):
            side = 0
        rows.append({"coin": str(r.get("coin") or coin), "protects": "long" if side < 0 else "short" if side > 0 else None,
                     "qty": r.get("qty"), "trigger": r.get("trigger")})
    failed = st.get("failed") if isinstance(st.get("failed"), dict) else {}
    return {"source": p.as_posix(), "recorded": p.exists(), "on": on, "switch": switch, "pct": st.get("pct") if st.get("pct") is not None else pct,
            "ran": st.get("ran"), "resting": rows, "failed": {str(k): str(v)[:200] for k, v in failed.items()},
            "gone": list(st.get("gone") or []), "error": st.get("error"), "other_orders": st.get("other_orders"), "notes": list(st.get("notes") or [])[:10]}


def stops() -> dict:
    """Each copy's exchange stops as last recorded. On/off is the owner's switch: the file state/testnet/EXCH_STOPS for the testnet copy,
    exch_stops true in state/mainnet/config.json for mainnet (exch_stops.switched_on, so a hand-typed "true" string is still off)."""
    from ..live import exch_stops as xs
    out: dict = {}
    tn = testnet_runner()
    sw = TESTNET / "EXCH_STOPS"
    if tn:
        out["testnet"] = {"runner": tn, **_stop_record(EXEC / tn / "testnet", sw.exists(), f"{sw.as_posix()} present", xs.STOP_PCT)}
    else:
        out["testnet"] = {"runner": None, "error": f"no testnet runner named in {(TESTNET / 'runner.txt').as_posix()}", "resting": [], "on": False}
    cfg = _read(MAINNET / "config.json")
    try:
        pct = xs.pct_of(cfg)
    except ValueError:
        pct = None
    out["mainnet"] = _stop_record(MAINNET, xs.switched_on(cfg), f"exch_stops true in {(MAINNET / 'config.json').as_posix()}", pct)
    # The per-leg sizing (2026-11-20): shown read-only, as the config holds it. Only the JSON value true is "on" (xs.by_weight_on), and a
    # leg-loss figure outside its range reads as None: the page says "not readable" instead of a made-up percentage. No writer here.
    try:
        leg = xs.leg_loss_of(cfg if isinstance(cfg, dict) else {})
    except ValueError:
        leg = None
    out["mainnet"]["by_weight"] = xs.by_weight_on(cfg)
    out["mainnet"]["leg_loss"] = leg
    return out


def clock(now: Optional[datetime] = None) -> dict:
    """The PC clock against Hyperliquid's, with hl_status's own sentence and verdict (its thresholds, so the two pages never disagree)."""
    import pandas as pd
    from .. import hl_status as hs
    c = _read(HEALTH).get("clock")
    if not isinstance(c, dict) or c.get("skew_s") is None:
        return {"source": HEALTH.as_posix(), "measured": False}
    now = now or datetime.now(timezone.utc)
    lines, bad = hs.clock_lines(HEALTH, pd.Timestamp(now).tz_convert("UTC").tz_localize(None))
    return {"source": HEALTH.as_posix(), "measured": True, "skew_s": c.get("skew_s"), "prev_skew_s": c.get("prev_skew_s"), "at": c.get("at"),
            "line": lines[0] if lines else None, "bad": bad, "warn_s": hs.CLOCK_SKEW_S, "hard_s": hs.CLOCK_SKEW_HARD_S, "stale_h": hs.CLOCK_STALE_H}


# ------------------------------------------------------------------------------------------------ the owner's setup checklist
CONNECTED, DEMO, NOT_SET_UP = "connected", "demo", "not set up"
# What the fund needs, in the order the owner sets it up. "from" says what the state is worked out from; "how" what turns it on.
CHECKLIST = (
    {"key": "hl_main", "label": "Hyperliquid main account", "group": "Venues", "from": "config:address",
     "how": "Enter the account address on Go live (classic view). It is read publicly; no key is needed to watch it."},
    {"key": "hl_agent", "label": "Hyperliquid API wallet (agent)", "group": "Venues", "from": "config:agent_address",
     "how": "Approve an API wallet on Hyperliquid with withdrawals impossible, and enter its address on Go live. Its key goes in the launcher, never this app."},
    {"key": "binance", "label": "Binance", "group": "Venues", "from": "venue:binance",
     "how": "A demo account first, through the venue layer trial; trading on, withdrawals off, IP allow-list."},
    {"key": "okx", "label": "OKX", "group": "Venues", "from": "venue:okx", "how": "A demo account first, through the venue layer trial."},
    {"key": "bybit", "label": "Bybit", "group": "Venues", "from": "venue:bybit", "how": "A demo account first, through the venue layer trial."},
    {"key": "icmarkets", "label": "IC Markets MT5, read-only", "group": "Venues", "from": "venue:icmarkets",
     "how": "An MT5 investor (read-only) login for the futures book and FX carry; demo first."},
    {"key": "deribit", "label": "Deribit", "group": "Venues", "from": "venue:deribit", "how": "Needed for options; a test account first."},
    {"key": "tokyo", "label": "Tokyo server", "group": "Machines", "from": "file:server_key",
     "how": "The server runs the loops with this PC as a viewer. Its mainnet service records its key check in state/mainnet/server_key.json."},
    {"key": "cold", "label": "Cold treasury", "group": "Wallets", "from": "none",
     "how": "A hardware wallet or Safe that profits are swept to by hand. No address for it exists in this checkout; this app never moves money."},
)
_PATH_STATE = {"live": CONNECTED, "read-only": CONNECTED, "readonly": CONNECTED, "testnet": DEMO, "paper": DEMO, "demo": DEMO}


def accounts() -> dict:
    """Each checklist item with its state. For the mainnet addresses only whether each is set: the values never leave this function."""
    from .. import venue_profiles as vp
    cfg = _read(MAINNET / "config.json")
    out = []
    for it in CHECKLIST:
        kind, _, arg = it["from"].partition(":")
        if kind == "config":
            set_ = bool(str(cfg.get(arg) or "").strip())
            state, seen = (CONNECTED if set_ else NOT_SET_UP), f"{arg} in {(MAINNET / 'config.json').as_posix()}: {'set' if set_ else 'not set'}"
        elif kind == "venue":
            p = vp.PROFILES.get(arg)
            path = p.order_path if p else None
            state, seen = _PATH_STATE.get(str(path), NOT_SET_UP), f"venue profile order path: {path or 'no profile'}"
        elif kind == "file":
            f = MAINNET / "server_key.json"
            state, seen = (CONNECTED if f.exists() else NOT_SET_UP), f"{f.as_posix()}: {'present' if f.exists() else 'absent on this machine'}"
        else:
            state, seen = NOT_SET_UP, "nothing in this checkout records it"
        out.append({k: it[k] for k in ("key", "label", "group", "how")} | {"status": state, "seen": seen})
    n = {s: sum(1 for x in out if x["status"] == s) for s in (CONNECTED, DEMO, NOT_SET_UP)}
    return {"items": out, "counts": n, "total": len(out)}


def ledger(folder: Path = None, limit: int = 200) -> dict:
    """Transfers and profit sweeps as recorded in state/treasury/*.jsonl, newest first, addresses shortened. Absent: no rows."""
    folder = Path(folder or TREASURY)
    files = sorted(folder.glob("*.jsonl")) if folder.is_dir() else []
    rows, bad = [], 0
    for f in files:
        try:
            text = f.read_text(encoding="utf-8")
        except OSError:
            bad += 1
            continue
        for ln in text.splitlines():
            if not ln.strip():
                continue
            try:
                r = json.loads(ln)
            except ValueError:
                bad += 1                                  # a half-written last line: counted, not guessed at
                continue
            if isinstance(r, dict):
                rows.append({**_mask(r), "file": f.name})
    key = lambda r: (_when(r.get("t") or r.get("at") or r.get("time") or r.get("ts")) or datetime.min.replace(tzinfo=timezone.utc))
    rows.sort(key=key, reverse=True)
    return {"source": folder.as_posix(), "files": [f.name for f in files], "rows": rows[:limit], "unreadable": bad}


# ------------------------------------------------------------------------------------------------ price history (one public read)
def _default_post(body: dict):
    from . import trading as T
    return T._info(body, testnet=False, timeout=10)                # Hyperliquid mainnet's public info URL, as the desk's benchmark reads it


VIEWER_CANDLE_RESERVE = 3   # Audit A15: reserve 3 of 8/min candle reads exclusively for the owner (viewers cap at 5/min)


def candles(coin: str, interval: str = "1h", post: Optional[Callable[[dict], object]] = None, now_ms: Optional[int] = None, role: str = "owner") -> dict:
    """Hyperliquid mainnet candles for one coin: {"ok", "coin", "interval", "candles": [[t_ms, open, high, low, close, volume]], "at"}.
    A bad coin or interval is refused before anything is sent; a failed or empty read is {"ok": False, "error"}, cached like a good one
    so a page left open cannot hammer the exchange."""
    coin = str(coin or "").strip()
    if coin.endswith(" spot"):
        coin = coin[:-5]
    if not _COIN.match(coin):
        return {"ok": False, "coin": coin, "interval": interval, "error": "not a coin name this page can ask for"}
    if interval not in CANDLE_SPAN:
        return {"ok": False, "coin": coin, "interval": interval, "error": f"interval must be one of {', '.join(CANDLE_SPAN)}"}
    k = f"candles:{coin}:{interval}"
    hit = _cache.get(k)
    if hit and time.time() - hit[0] < CANDLE_TTL_S:
        return hit[1]
    with _CANDLE_LOCK:                                        # 2026-11-20 security review: one budget for every caller and thread
        reads = [t for t in _cache.get("candle_reads", (0, []))[1] if time.time() - t < 60]
        cap = CANDLE_READS_MIN if role == "owner" else max(1, CANDLE_READS_MIN - VIEWER_CANDLE_RESERVE)
        if len(reads) >= cap:
            return {"ok": False, "coin": coin, "interval": interval, "error": f"{cap} price reads in the last minute already: try again shortly"}
        _cache["candle_reads"] = (time.time(), reads + [time.time()])
    end = int(now_ms if now_ms is not None else time.time() * 1000)
    start = end - int(CANDLE_SPAN[interval].total_seconds() * 1000)
    res: dict = {"coin": coin, "interval": interval, "source": "Hyperliquid mainnet public candles (candleSnapshot)",
                 "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    try:
        raw = (post or _default_post)({"type": "candleSnapshot", "req": {"coin": coin, "interval": interval, "startTime": start, "endTime": end}})
        if not isinstance(raw, list):
            raise ValueError(f"the exchange answered {type(raw).__name__}, not a list of candles")
        rows = []
        for c in raw:
            try:
                rows.append([int(c["t"]), float(c["o"]), float(c["h"]), float(c["l"]), float(c["c"]), float(c.get("v") or 0.0)])
            except (KeyError, TypeError, ValueError):
                continue                                  # one malformed bar is dropped, never filled in
        rows.sort(key=lambda r: r[0])
        if not rows:
            res.update(ok=False, error=f"Hyperliquid mainnet has no {interval} candles for {coin} (not listed there, or a testnet-only name)")
        else:
            res.update(ok=True, candles=rows)
    except Exception as e:                                # urllib, JSON and the exchange raise many types
        res.update(ok=False, error=f"{type(e).__name__}: {str(e)[:160]}")
    for old in [x for x, v in list(_cache.items()) if x.startswith("candles:") and time.time() - v[0] >= CANDLE_TTL_S]:
        _cache.pop(old, None)
    _cache[k] = (time.time(), res)
    return res


# ------------------------------------------------------------------------------------------------ the idea mill
IDEA_FIELDS = ("name", "lens", "mechanism", "signal", "counterparty", "horizon", "universe", "cost_estimate", "falsifier")


def _triage(idea: dict) -> dict:
    """The idea's triage as recorded: an explicit "triage" field when a human or job wrote one, else the hostile reviewer's score
    (idea_mill.attack, which orders reading and passes or kills nothing), else none yet."""
    t = idea.get("triage")
    if isinstance(t, dict):
        return {"status": str(t.get("status") or t.get("verdict") or "triaged"), "why": t.get("why") or t.get("note")}
    if isinstance(t, str) and t.strip():
        return {"status": t.strip(), "why": None}
    rv = idea.get("review")
    if isinstance(rv, dict) and rv.get("survival") is not None:
        return {"status": f"reviewed {rv.get('survival')}/10", "why": rv.get("fatal_flaw"), "restates": rv.get("restates"), "survival": rv.get("survival")}
    return {"status": "not triaged", "why": None}


_CANDLE_LOCK = threading.Lock()
READ_TTL_S = 60.0                # ideas and shocks are read from disk at most once a minute for every caller (security review, 2026-11-20)
MAX_FILE_BYTES = 20_000_000      # a file larger than this is skipped, never read whole into memory


def _once_a_minute(key: str, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < READ_TTL_S:
        return hit[1]
    res = fn()
    _cache[key] = (time.time(), res)
    return res


def ideas(folder: Path = None, limit: int = 300) -> dict:
    if folder is None:
        try:                                                   # a new run file changes the folder's time: read again at once
            stamp = Path(IDEAS).stat().st_mtime_ns
        except OSError:
            stamp = 0
        return _once_a_minute(f"ideas:{limit}:{IDEAS}:{stamp}", lambda: _ideas(IDEAS, limit))
    return _ideas(folder, limit)


def shocks(folder: Path = None, now: Optional[datetime] = None, hours: int = SHOCK_HOURS) -> list:
    if folder is None and now is None:
        return _once_a_minute(f"shocks:{hours}:{SHOCKS}", lambda: _shocks(SHOCKS, None, hours))
    return _shocks(folder, now, hours)


def _ideas(folder: Path = None, limit: int = 300) -> dict:
    """Every queued idea across the mill's runs, newest run first and each name once (a tandem run re-ranks an earlier queue, so its copy
    with the review wins), with the runs and the desk notes. Unregistered hypotheses: none is a trial."""
    folder = Path(folder or IDEAS)
    if not folder.is_dir():
        return {"source": folder.as_posix(), "runs": [], "ideas": [], "notes": [], "missing": True}
    runs, out, seen = [], [], set()
    for f in sorted(folder.glob("*.json"), reverse=True):
        d = _read(f) if f.stat().st_size <= MAX_FILE_BYTES else None
        if not d:
            runs.append({"file": f.name, "error": "unreadable"})
            continue
        q = [x for x in d.get("queue") or [] if isinstance(x, dict)]
        runs.append({"file": f.name, "created": d.get("created"), "status": d.get("status"), "kind": "tandem" if f.stem.endswith("_tandem") else "mill",
                     "queued": len(q), "rejected": len(d.get("rejected") or []), "errors": sorted((d.get("errors") or {}).keys())})
        for x in q:
            name = str(x.get("name") or "").strip()
            if not name or name in seen:
                continue
            seen.add(name)
            out.append({**{k: x.get(k) for k in IDEA_FIELDS}, "premise": x.get("mechanism"), "triage": _triage(x), "file": f.name, "created": d.get("created")})
    notes = []
    for f in sorted(folder.glob("notes_*.md"), reverse=True)[:20]:
        try:
            notes.append({"file": f.name, "mtime": datetime.fromtimestamp(f.stat().st_mtime, tz=timezone.utc).isoformat(timespec="seconds"),
                          "text": f.open(encoding="utf-8", errors="replace").read(6000)})
        except OSError:
            continue
    return {"source": folder.as_posix(), "runs": runs, "ideas": out[:limit], "total": len(out), "notes": notes}


# ------------------------------------------------------------------------------------------------ the shock recorder
def _shocks(folder: Path = None, now: Optional[datetime] = None, hours: int = SHOCK_HOURS) -> list:
    """The shock recorder's events of the last `hours`, newest first: {type, coin, size, source, detected_at, links} as apex/shocks.py
    writes them, plus the file each came from. No folder: []. An event with no readable detected_at cannot be placed in time and is left out."""
    folder = Path(folder or SHOCKS)
    if not folder.is_dir():
        return []
    now = now or datetime.now(timezone.utc)
    cut = now - timedelta(hours=hours)
    first = (cut - timedelta(days=1)).date().isoformat()     # a file is named by its date; one day either side covers any writer's zone
    out = []
    for f in sorted(folder.glob("*.jsonl")):
        if f.stem < first:
            continue
        try:
            if f.stat().st_size > MAX_FILE_BYTES:
                continue
            text = f.read_text(encoding="utf-8")
        except OSError:
            continue
        for ln in text.splitlines():
            try:
                e = json.loads(ln) if ln.strip() else None
            except ValueError:
                continue
            if not isinstance(e, dict):
                continue
            t = _when(e.get("detected_at"))
            if t is None or t < cut or t > now + timedelta(minutes=10):
                continue
            out.append({"type": e.get("type"), "coin": e.get("coin"), "size": e.get("size"), "source": e.get("source"),
                        "detected_at": e.get("detected_at"), "links": e.get("links"), "file": f.name, "_t": t.timestamp()})
    out.sort(key=lambda e: e["_t"], reverse=True)
    for e in out:
        e.pop("_t", None)
    return out[:MAX_SHOCKS]


def shock_recorder(folder: Path = None) -> dict:
    """Whether the recorder has written anything at all: the page's "not connected yet" until it has."""
    folder = Path(folder or SHOCKS)
    files = sorted(folder.glob("*.jsonl")) if folder.is_dir() else []
    return {"source": folder.as_posix(), "files": len(files), "newest": files[-1].name if files else None}


def evidence_sizing(root: Optional[Path] = None, ttl_s: float = 60.0) -> dict:
    """Read-only Evidence-to-Size Governor summary (apex/evidence_sizing.py), cached briefly for mobile polls."""
    from .. import evidence_sizing as es
    base = Path(root) if root is not None else Path(".")
    key = f"evidence_sizing:{base.resolve()}"
    now_t = time.time()
    hit = _cache.get(key)
    if hit and now_t - hit[0] < ttl_s:
        return hit[1]
    rows = es.daily_screen(root=base, hard_cap_usd=es.DEFAULT_HARD_CAP_USD, capacity_usd=es.DEFAULT_CAPACITY_USD)
    compact = []
    for r in rows:
        f = r["forward"]
        ev = r["evidence"]
        sz = r["sizing"]
        compact.append({
            "name": r["name"],
            "label": r["label"],
            "days": f["days"],
            "fwd_return": f["total_return"],
            "fwd_sharpe": f["sharpe"] if f["days"] >= 2 else None,
            "backtest_sr": r["backtest_sr"],
            "z_fwd_vs_bt": r["z_fwd_vs_bt"],
            "shrunk_sr": ev["shrunk_sr"],
            "p_positive": ev["p_positive"],
            "recommended_share": sz["recommended_share"],
            "recommended_usd": sz["recommended_usd"],
            "binding_cap": sz["binding_cap"],
        })
    res = {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "hard_cap_usd": es.DEFAULT_HARD_CAP_USD,
        "capacity_usd": es.DEFAULT_CAPACITY_USD,
        "rows": compact,
    }
    _cache[key] = (now_t, res)
    return res


_OMS_SWITCH_META = (
    ("FRESH_MID", "M1", "Re-read stale mids before live orders"),
    ("EXIT_BAND", "E12", "Escalate kill-switch IOC band 0.5% -> 2% -> 5%"),
    ("FUNDING_STOP_BY_LEVERAGE", "B5", "Scale funding stop threshold by carry leverage"),
    ("TRANSFER_ADJUST", "E09", "Adjust mainnet peak/day_start for deposits & withdrawals"),
    ("FOREIGN_WATERMARK", "E17", "Watermark foreign-fill audit + fail closed if unreadable"),
    ("MARGIN_INCLUDE_ORDER", "M2", "Include order's own margin in ceiling check"),
    ("SUBMIN_VENUE_SKIP", "M7", "Classify sub-$10 rounded openings as venue skips"),
    ("FOREIGN_HALT_REDUCE", "E10", "Allow target reductions when foreign-fill HALT is active"),
    ("STAGGER_FULL_PASS", "E10", "Stagger host full-pass minute to avoid dual-host collisions"),
    ("OWNED_RETRY", "DST-1", "Retry check_owned on late testnet fill visibility"),
    ("PRUNE_ACCOUNTED_FILLS", "M6", "Prune old fill IDs from owned.json"),
    ("TESTNET_HALT_PER_ORDER", "L2", "Re-check testnet HALT flag before every opening order"),
    ("CYCLE_ID_SUFFIX", "DST-4", "Suffix cycle_id on intentional same-hour re-runs"),
    ("TURNOVER_ALLOW_EXITS", "M5", "Allow due exits during turnover hold"),
    ("FLATTEN_WITHOUT_HYPE", "L1", "Allow FLATTEN on unhedged books if HYPE price missing"),
    ("BAK_TRIP_STICKY", "L7", "Treat tripped risk.json.bak as sticky"),
    ("DAY_STOP_ACROSS_GAP", "DAY-GAP", "Judge the day stop across a PC outage (needs TRANSFER_ADJUST)"),
    ("CARRY_NET_CAPS", "B6", "Enforce net dollar & alt caps on carry sleeve"),
    ("STEPPED_REENTRY", "B8", "Step re-entry inside turnover cap after flatten"),
    ("CANONICAL_SPOT_ONLY", "S10", "Reject non-canonical wrapped spot pairs & >5% depegs"),
    ("PARTIAL_ACCOUNT_READ", "PAR", "Let a FLATTEN or trip close past a failed side read; hold openings"),
)


def oms_switches(mainnet_dir: Optional[Path] = None, ideas_dir: Optional[Path] = None) -> dict:
    """Read-only inventory of all audit safety switches (oms_switches.py, mainnet config switches, TARGETS_AT_CLOSE, paper_ideas)."""
    from ..fund import hl_shadow as hs
    from ..fund import paper_ideas as pi
    from ..live import mainnet as mn
    from ..live import oms_switches as sw

    switches = []
    for attr, code, label in _OMS_SWITCH_META:
        switches.append({"name": attr, "code": code, "group": "oms_switches.py", "on": bool(getattr(sw, attr, False)), "label": label})

    cfg = _read((mainnet_dir or MAINNET) / "config.json")
    for name in mn.SWITCHES:
        switches.append({"name": name, "code": "E02-05/Y07", "group": "mainnet/config.json", "on": cfg.get(name) is True, "label": f"Mainnet config switch {name}"})

    switches.append({"name": "TARGETS_AT_CLOSE", "code": "S02/Y06", "group": "hl_shadow.py", "on": bool(getattr(hs, "TARGETS_AT_CLOSE", False)),
                     "label": "Trade daily targets within ~20 min of UTC close"})

    ideas_state = Path(ideas_dir) if ideas_dir is not None else pi.STATE
    paper_twins = {n: bool(pi.enabled(n, ideas_state)) for n in pi.NAMES}
    on_count = sum(1 for s in switches if s["on"])
    return {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "on_count": on_count,
        "total_count": len(switches),
        "switches": switches,
        "paper_ideas": paper_twins,
    }


def brand(path: Optional[Path] = None) -> dict:
    """White-label branding, workspaces, and licensing catalog (apex/app/brand.py)."""
    from . import brand as BR
    return BR.config(path=path)


def cross_venue_matrix(
    venues_dir: Optional[Path] = None,
    ttl_s: float = 60.0,
    max_age_s: float = 7200.0,
    now: Optional[datetime] = None,
) -> dict:
    """Read-only cross-venue annualised funding & spread matrix across recorded venue feeds.

    GROUND_TRUTH §1.2: Never compare raw funding rates across venues with different intervals.
    Every venue rate is annualised on its own interval clock: `rate * (24 / interval_h) * 365`.

    Wave 1 Audit Finding #12: reads actual recorded row timestamps (read_at / venue_ts / t / at / time),
    surfaces explicit ``last_ts``, ``age_s``, ``stale``, ``fresh``, ``has_data``, and freshness-gated
    ``connected`` flags per venue and per spread leg, and annualises Hyperliquid ``bin_rate`` on
    ``bin_interval_h`` (default 8.0) instead of hardcoding 8.0.
    """
    from .. import venue_profiles as vp
    base = Path(venues_dir) if venues_dir is not None else Path("data/venues/funding")
    max_age = float(max_age_s) if max_age_s is not None else 7200.0
    key = f"cross_venue_matrix:{base.resolve()}:{max_age:.1f}"
    now_t = time.time()
    if now is None and ttl_s > 0:
        hit = _cache.get(key)
        if hit and now_t - hit[0] < ttl_s:
            return hit[1]

    import gzip

    now_dt = now or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    else:
        now_dt = now_dt.astimezone(timezone.utc)

    venue_latest: Dict[str, Dict[str, dict]] = {}
    venue_meta: Dict[str, dict] = {}
    for vname, prof in vp.PROFILES.items():
        vdir = base / vname
        default_ih = float(prof.interval_h or 8.0)
        vmeta = {
            "venue": vname,
            "label": prof.label,
            "order_path": prof.order_path,
            "taker_bp": prof.taker_bp,
            "maker_bp": prof.maker_bp,
            "default_interval_h": prof.interval_h,
            "files": 0,
            "newest_file": None,
            "coins": 0,
            "has_data": False,
            "last_ts": None,
            "age_s": None,
            "stale": True,
            "fresh": False,
            "connected": False,
        }
        if vdir.is_dir():
            files = sorted(list(vdir.glob("*.jsonl.gz")) + list(vdir.glob("*.jsonl")))
            vmeta["files"] = len(files)
            if files:
                newest = files[-1]
                vmeta["newest_file"] = newest.name
                latest_by_coin: Dict[str, dict] = {}
                try:
                    raw = gzip.decompress(newest.read_bytes()).decode("utf-8", errors="replace") if newest.suffix == ".gz" else newest.read_text(encoding="utf-8", errors="replace")
                    for ln in raw.splitlines()[-4000:]:
                        if not ln.strip():
                            continue
                        try:
                            row = json.loads(ln)
                        except ValueError:
                            continue
                        if not isinstance(row, dict):
                            continue
                        coin = str(row.get("coin") or row.get("symbol") or "").strip().upper()
                        if not coin:
                            continue
                        rate = row.get("rate")
                        if rate is None:
                            rate = row.get("funding")
                        try:
                            rate_f = float(rate)
                        except (TypeError, ValueError):
                            continue
                        ih = float(row.get("interval_h") or default_ih)
                        if ih <= 0:
                            ih = default_ih
                        ann = rate_f * (24.0 / ih) * 365.0
                        raw_ts = row.get("read_at") or row.get("venue_ts") or row.get("t") or row.get("at") or row.get("time")
                        parsed_dt = _when(raw_ts)
                        age_s = round(max(0.0, (now_dt - parsed_dt).total_seconds()), 1) if parsed_dt is not None else None
                        is_stale = (age_s is None) or (age_s > max_age)
                        last_ts_iso = parsed_dt.isoformat(timespec="seconds") if parsed_dt is not None else (str(raw_ts) if raw_ts is not None else None)
                        latest_by_coin[coin] = {
                            "rate": rate_f,
                            "interval_h": ih,
                            "ann": ann,
                            "t": last_ts_iso,
                            "dt": parsed_dt,
                            "age_s": age_s,
                            "stale": is_stale,
                            "bin_rate": row.get("bin_rate"),
                        }
                        # Hyperliquid predictedFundings rows can carry bin_rate (Binance predicted funding)
                        if vname == "hyperliquid" and row.get("bin_rate") is not None:
                            try:
                                br = float(row["bin_rate"])
                                bin_ih = float(row.get("bin_interval_h") or 8.0)
                                if bin_ih <= 0:
                                    bin_ih = 8.0
                                venue_latest.setdefault("binance_pred", {})[coin] = {
                                    "rate": br,
                                    "interval_h": bin_ih,
                                    "ann": br * (24.0 / bin_ih) * 365.0,
                                    "t": last_ts_iso,
                                    "dt": parsed_dt,
                                    "age_s": age_s,
                                    "stale": is_stale,
                                }
                            except (TypeError, ValueError):
                                pass
                except OSError:
                    latest_by_coin = {}
                if latest_by_coin:
                    venue_latest[vname] = latest_by_coin
                    vmeta["coins"] = len(latest_by_coin)
                    vmeta["has_data"] = True
                    newest_dt = max((r["dt"] for r in latest_by_coin.values() if r.get("dt") is not None), default=None)
                    if newest_dt is not None:
                        v_age_s = round(max(0.0, (now_dt - newest_dt).total_seconds()), 1)
                        v_stale = v_age_s > max_age
                        vmeta["last_ts"] = newest_dt.isoformat(timespec="seconds")
                        vmeta["age_s"] = v_age_s
                        vmeta["stale"] = v_stale
                        vmeta["fresh"] = not v_stale
                        vmeta["connected"] = not v_stale
                    else:
                        vmeta["last_ts"] = next((r.get("t") for r in latest_by_coin.values() if r.get("t") is not None), None)
                        vmeta["age_s"] = None
                        vmeta["stale"] = True
                        vmeta["fresh"] = False
                        vmeta["connected"] = False
        venue_meta[vname] = vmeta

    # Compute cross-venue annualised funding spreads across all coins observed on >=2 feeds
    all_coins: set = set()
    for cmap in venue_latest.values():
        all_coins.update(cmap.keys())
    spreads = []
    for coin in sorted(all_coins):
        obs = []
        for vname, cmap in venue_latest.items():
            if coin in cmap:
                obs.append((vname, cmap[coin]))
        if len(obs) < 2:
            continue
        obs.sort(key=lambda x: x[1]["ann"])
        lo_v, lo = obs[0]
        hi_v, hi = obs[-1]
        ann_spread = hi["ann"] - lo["ann"]
        lo_prof = vp.PROFILES.get(lo_v.replace("_pred", ""))
        hi_prof = vp.PROFILES.get(hi_v.replace("_pred", ""))
        rt_cost_bp = 2.0 * ((lo_prof.taker_bp if lo_prof else 5.0) + (hi_prof.taker_bp if hi_prof else 5.0))
        daily_edge_bp = (ann_spread / 365.0) * 10_000.0
        breakeven_d = (rt_cost_bp / daily_edge_bp) if daily_edge_bp > 1e-6 else None
        lo_stale = bool(lo.get("stale", True))
        hi_stale = bool(hi.get("stale", True))
        spreads.append({
            "coin": coin,
            "long_venue": lo_v,
            "long_ann": round(lo["ann"], 4),
            "long_ts": lo.get("t"),
            "long_age_s": lo.get("age_s"),
            "long_stale": lo_stale,
            "short_venue": hi_v,
            "short_ann": round(hi["ann"], 4),
            "short_ts": hi.get("t"),
            "short_age_s": hi.get("age_s"),
            "short_stale": hi_stale,
            "stale": lo_stale or hi_stale,
            "ann_spread": round(ann_spread, 4),
            "rt_cost_bp": round(rt_cost_bp, 1),
            "breakeven_days": round(breakeven_d, 1) if breakeven_d is not None else None,
        })
    spreads.sort(key=lambda x: x["ann_spread"], reverse=True)

    # Also list top Hyperliquid standalone annualised carry rates if only 1 venue is connected
    hl_top = []
    for coin, r in sorted((venue_latest.get("hyperliquid") or {}).items(), key=lambda kv: abs(kv[1]["ann"]), reverse=True)[:20]:
        hl_top.append({
            "coin": coin,
            "ann": round(r["ann"], 4),
            "interval_h": r["interval_h"],
            "rate": r["rate"],
            "last_ts": r.get("t"),
            "age_s": r.get("age_s"),
            "stale": bool(r.get("stale", True)),
        })

    fresh_venues = sorted(k for k, cmap in venue_latest.items() if any(not r.get("stale", True) for r in cmap.values()))
    stale_venues = sorted(k for k, cmap in venue_latest.items() if cmap and all(r.get("stale", True) for r in cmap.values()))
    res = {
        "at": now_dt.isoformat(timespec="seconds"),
        "max_age_s": max_age,
        "source": base.as_posix(),
        "venues": list(venue_meta.values()),
        "connected_venues": sorted(k for k, v in venue_latest.items() if v),
        "fresh_venues": fresh_venues,
        "stale_venues": stale_venues,
        "spreads": spreads[:30],
        "hl_funding_leaders": hl_top,
        "clock_rule": "Every rate annualised on its own venue interval: rate * (24 / interval_h) * 365",
    }
    if now is None and ttl_s > 0:
        _cache[key] = (now_t, res)
    return res


def intafaced_mm(root: Optional[Path] = None) -> dict:
    """Read-only status of APEX's house market-making modules & Intafaced Exchange adapter boundary."""
    from ..live import mainnet as mn
    base = Path(root) if root is not None else Path(".")
    modules = (
        ("Avellaneda-Stoikov & Flow MM", "apex/flow_mm.py", "Inventory-skewed quoting, informed-flow & toxicity filter"),
        ("Intafaced House MM Adapter", "apex/desk/intafaced_adapter.py", "Decoupled MultiVenueAdapter, A-S engine, external hedge & desk_snapshot"),
        ("Microstructure Quoting Engine", "apex/micro/mm.py", "Queue position, spread dynamics & order-book microstructure"),
        ("Multi-Venue OMS Spine", "apex/desk/venue_spine.py", "Idempotent SentJournal, lookup-before-resend, cross-venue risk"),
        ("Cross-Venue Arb & L2 Router", "apex/strategies/cross_venue_arb.py", "Venue-clock funding arb, L2 basis walk & globally optimal smart router"),
        ("Flashloan & MEV Arb Simulator", "apex/strategies/flashloan_arb.py", "0 bp vs 5 bp flashloan & MEV builder auction causal simulator"),
        ("Verified ADL Risk Monitor", "apex/adl.py", "Verified price-gain x leverage ADL priority index (WATCH 1.5 / HIGH 3.0)"),
        ("Exchange-Side Protective Stops", "apex/live/exch_stops.py", "Reduce-only stop-market placement while host is offline"),
        ("Audit Safety Switches (24)", "apex/live/oms_switches.py", "Staged live-path guardrails (all OFF until approved)"),
    )
    items = []
    for label, rel, role in modules:
        p = base / rel
        items.append({"label": label, "path": rel, "role": role, "present": p.is_file()})
    return {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "exchange": "Intafaced Exchange",
        "adapter_status": "decoupled_staged",
        "adapter_boundary": "Separate repository (intafaced-github: svc-trade, exchange-contract, svc-quant). Connects strictly via apex/desk/venue_spine.MultiVenueAdapter; zero direct internal imports.",
        "modules": items,
        "ready_modules": sum(1 for x in items if x["present"]),
        "total_modules": len(items),
        "pilot_envelope": {
            "hard_cap_usd": float(mn.HARD_CAP_USD),
            "max_gross": float(mn.MAX_GROSS),
            "max_coin": float(mn.MAX_COIN),
            "margin_max": float(mn.MARGIN_MAX),
        },
    }


def investor_tearsheet(root: Optional[Path] = None) -> dict:
    """Read-only LP / Family Office tear sheet summary from the tamper-evident forward ledger & governor."""
    import hashlib
    base = Path(root) if root is not None else Path(".")
    ledger_dir = base / "state" / "ledger"
    ledger_file = ledger_dir / "ledger.jsonl"
    fills_on = (ledger_dir / "fills.json").exists()
    books: List[str] = []
    lines = 0
    first_t = None
    last_t = None
    head_prefix = None
    if ledger_file.is_file():
        for raw in ledger_file.read_text(encoding="utf-8", errors="replace").splitlines():
            if not raw.strip():
                continue
            lines += 1
            head_prefix = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            if isinstance(row, dict):
                t = row.get("t")
                if first_t is None and t:
                    first_t = t
                if t:
                    last_t = t
                reg_books = (row.get("registry") or {}).get("books") if isinstance(row.get("registry"), dict) else None
                if isinstance(reg_books, dict):
                    for b in sorted(reg_books):
                        if b not in books:
                            books.append(b)
                ch = row.get("change") if isinstance(row.get("change"), dict) else None
                if ch and isinstance(ch.get("add_books"), dict):
                    for b in sorted(ch["add_books"]):
                        if b not in books:
                            books.append(b)
    return {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "ledger_present": ledger_file.is_file(),
        "ledger_lines": lines,
        "ledger_books": books,
        "ledger_first_t": first_t,
        "ledger_last_t": last_t,
        "ledger_head_prefix": head_prefix,
        "fills_chaining_on": fills_on,
        **_ledger_anchor_evidence(ledger_dir),
    }


_ANCHOR_RECEIPT_RE = re.compile(r"(\d{6})\.([a-z0-9_]{1,24})\.(tsr|ots)")
_TSA_NAMES = {"digicert": "DigiCert", "sectigo": "Sectigo"}


def _ledger_anchor_evidence(ledger_dir: Path) -> Dict[str, Any]:
    """Describe timestamp anchoring and custody from on-disk evidence only (pure read, no network).

    Counts RFC 3161 (``NNNNNN.<tsa>.tsr``) and OpenTimestamps (``NNNNNN.<calendar>.ots``) receipt files that
    ``apex.fund.ledger.stamp`` writes under ``state/ledger/anchors/``. File presence is reported as presence only;
    cryptographic validity and Bitcoin confirmation are verified offline by ``apex.fund.ledger_verify``. Custody
    controls (exchange withdrawal permissions) have no on-disk receipt, so they are labelled as a policy target.
    """
    anchors_dir = Path(ledger_dir) / "anchors"
    counts: Dict[str, int] = {"rfc3161_tsr": 0, "opentimestamps_ots": 0}
    tsa_seen: List[str] = []
    last_seq: Optional[int] = None
    try:
        entries = sorted(anchors_dir.iterdir()) if anchors_dir.is_dir() else []
    except OSError:
        entries = []
    for f in entries[:100_000]:
        m = _ANCHOR_RECEIPT_RE.fullmatch(f.name)
        if not m:
            continue
        try:
            if not f.is_file() or f.stat().st_size <= 0:
                continue
        except OSError:
            continue
        seq, svc, ext = int(m.group(1)), m.group(2), m.group(3)
        if ext == "tsr":
            counts["rfc3161_tsr"] += 1
            label = _TSA_NAMES.get(svc, svc)
            if label not in tsa_seen:
                tsa_seen.append(label)
        else:
            counts["opentimestamps_ots"] += 1
        last_seq = seq if last_seq is None else max(last_seq, seq)

    total = counts["rfc3161_tsr"] + counts["opentimestamps_ots"]
    if total:
        parts: List[str] = []
        if counts["rfc3161_tsr"]:
            parts.append(f"{' + '.join(sorted(tsa_seen))} RFC 3161 ({counts['rfc3161_tsr']} receipts)")
        if counts["opentimestamps_ots"]:
            parts.append(f"OpenTimestamps ({counts['opentimestamps_ots']} proofs; Bitcoin confirmation checked by ledger_verify)")
        anchors_txt = "On-disk receipts: " + " + ".join(parts)
    else:
        anchors_txt = (
            "Policy target: DigiCert + Sectigo RFC 3161 + Bitcoin OpenTimestamps "
            "(independent on-disk receipt pending)"
        )
    return {
        "anchors": anchors_txt,
        "anchors_evidence": "ON_DISK_RECEIPTS" if total else "POLICY_TARGET_RECEIPT_PENDING",
        "anchor_receipts": dict(counts),
        "anchor_last_seq": last_seq,
        "custody": (
            "Policy target: self-custodied API/agent wallets with withdrawals disabled on exchange "
            "(independent on-disk receipt pending)"
        ),
        "custody_evidence": "POLICY_TARGET_RECEIPT_PENDING",
    }


def depth(coin: str, post: Optional[Callable[[dict], object]] = None, role: str = "owner") -> dict:
    """Hyperliquid mainnet public L2 orderbook + microstructure analytics (apex/app/orderbook_depth.py)."""
    from . import orderbook_depth as OD
    coin = str(coin or "").strip()
    if coin.endswith(" spot"):
        coin = coin[:-5]
    if not _COIN.match(coin):
        return {"ok": False, "coin": coin, "error": "not a coin name this page can ask for"}
    k = f"depth:{coin}"
    hit = _cache.get(k)
    if hit and time.time() - hit[0] < DEPTH_TTL_S:
        return hit[1]
    with _CANDLE_LOCK:
        reads = [t for t in _cache.get("depth_reads", (0, []))[1] if time.time() - t < 60]
        cap = DEPTH_READS_MIN if role == "owner" else max(1, DEPTH_READS_MIN - VIEWER_DEPTH_RESERVE)
        if len(reads) >= cap:
            return {"ok": False, "coin": coin, "error": f"{cap} orderbook reads in the last minute already: try again shortly"}
        _cache["depth_reads"] = (time.time(), reads + [time.time()])
    res: dict = {"coin": coin, "source": "Hyperliquid mainnet public l2Book", "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    try:
        raw = (post or _default_post)({"type": "l2Book", "coin": coin})
        levels = raw.get("levels") if isinstance(raw, dict) else None
        if not isinstance(levels, list) or len(levels) < 2:
            raise ValueError("exchange returned no L2 orderbook levels")
        bids = [[float(x["px"]), float(x["sz"])] for x in (levels[0] or []) if isinstance(x, dict) and "px" in x and "sz" in x]
        asks = [[float(x["px"]), float(x["sz"])] for x in (levels[1] or []) if isinstance(x, dict) and "px" in x and "sz" in x]
        if not bids or not asks:
            raise ValueError(f"Hyperliquid mainnet returned an empty orderbook for {coin}")
        res.update(ok=True, bids=bids, asks=asks, analytics=OD.book_analytics(bids, asks))
        res["microstructure"] = res["analytics"].get("microstructure")   # Wave 41-F: top-level lift; analytics.microstructure stays
    except Exception as e:
        res.update(ok=False, error=f"{type(e).__name__}: {str(e)[:160]}")
    for old in [x for x, v in list(_cache.items()) if x.startswith("depth:") and time.time() - v[0] >= DEPTH_TTL_S]:
        _cache.pop(old, None)
    _cache[k] = (time.time(), res)
    return res


def port_analytics(root: Optional[Path] = None, ttl_s: float = 60.0) -> dict:
    """Read-only Bloomberg PORT-grade institutional metrics + monthly heatmap from verified forward books."""
    import pandas as pd
    from . import analytics_pro as AP
    base = Path(root) if root is not None else Path(".")
    key = f"port_analytics:{base.resolve()}"
    now_t = time.time()
    hit = _cache.get(key)
    if hit and now_t - hit[0] < ttl_s:
        return hit[1]

    shadow_dir = base / "state" / "fund" / "hl_shadow"
    books_out: Dict[str, dict] = {}
    series_map: Dict[str, pd.Series] = {}
    for name in ("hl_core", "full_stack_b", "full_stack_n", "binance_carry"):
        p = shadow_dir / f"{name}_daily.parquet"
        if not p.is_file():
            continue
        try:
            df = pd.read_parquet(p)
            if "net" not in df.columns or len(df) < 2:
                continue
            s = pd.to_numeric(df["net"], errors="coerce").dropna()
            if len(s) < 2:
                continue
            series_map[name] = s
            books_out[name] = {
                "metrics": AP.portfolio_metrics(s),
                "monthly": AP.monthly_return_matrix(s),
                "underwater": AP.underwater_series(s)[-180:],
            }
        except Exception:
            continue
    primary = "hl_core" if "hl_core" in books_out else (next(iter(books_out)) if books_out else None)
    res = {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "primary": primary,
        "books": books_out,
        "correlation": AP.correlation_matrix(series_map) if len(series_map) >= 2 else {},
    }
    _cache[key] = (now_t, res)
    return res


def themes() -> list:
    """Validated white-label visual theme presets (apex/app/licensing.py)."""
    from . import licensing as LIC
    return [{"id": k, "label": v["label"], "description": v["description"], "css_vars": dict(v["css_vars"])} for k, v in LIC.THEME_PRESETS.items()]


def tearsheet_html(root: Optional[Path] = None) -> str:
    """Render self-contained, address-scrubbed, print/PDF-ready LP executive tear sheet HTML."""
    from . import licensing as LIC
    base = Path(root) if root is not None else Path(".")
    br = brand(path=base / "state" / "app" / "brand.json")
    pa = port_analytics(root=base, ttl_s=60.0)
    prim = pa.get("primary")
    pbook = (pa.get("books") or {}).get(prim) if prim else {}
    ts = investor_tearsheet(root=base)
    mm = intafaced_mm(root=base)
    brand_cfg = {
        **br,
        "firm_name": br.get("firm_name") or br.get("product_name") or "APEX Terminal",
        "strategy_name": br.get("strategy_name") or br.get("tagline") or "Intafaced Market Maker · Multi-Venue Systematic Fund",
        "as_of": pa.get("at") or datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    gov = {
        "hard_cap_usd": (mm.get("pilot_envelope") or {}).get("hard_cap_usd"),
        "max_gross": (mm.get("pilot_envelope") or {}).get("max_gross"),
        "max_coin": (mm.get("pilot_envelope") or {}).get("max_coin"),
        "ready_mm_modules": f"{mm.get('ready_modules', 0)}/{mm.get('total_modules', 0)}",
        "custody": ts.get("custody"),
    }
    return LIC.render_tearsheet_html(
        brand_cfg=brand_cfg,
        metrics=(pbook or {}).get("metrics") or {},
        monthly_matrix=(pbook or {}).get("monthly") or [],
        ledger_summary=ts,
        governance_summary=gov,
    )


_SUITE_LOCK = threading.Lock()
_TOTAL_SYSTEM_CACHE: Dict[str, Any] = {"fn_id": None, "payload": None}
_TOTAL_SYSTEM_WARM_EVENT: Optional[threading.Event] = None
_TOTAL_SYSTEM_WARM_FN_ID: Optional[int] = None
_TOTAL_SYSTEM_ASYNC_WAIT_CAP_S: float = 0.05
_TOTAL_SYSTEM_BG_HEADSTART_S: float = 0.25
_FLASHLOAN_MEV_CACHE: Dict[str, Any] = {"fn_key": None, "payload": None}
_FLASHLOAN_COMPUTE_LOCK = threading.Lock()
_FLASHLOAN_WARM_THREAD: Optional[threading.Thread] = None
_FLASHLOAN_RETRY_AT = 0.0
_MOD_IMSN: Any = None
_MOD_PG: Any = None
_MOD_EROI: Any = None
_MOD_KS: Any = None

_FLASH_VECTOR_LABELS: Dict[str, str] = {
    "V1_ATOMIC_DEX_ARB": "V1 · Atomic Multi-Hop DEX Arb",
    "V2_OEV_LIQUIDATION": "V2 · OEV Flash Liquidation",
    "V3_PEG_MINT_REDEEM": "V3 · Peg / Pendle PT+YT Arb",
    "V4_ATOMIC_REFI_LOOP": "V4 · Atomic Debt Refi & Loop",
    "V5_JIT_LIQUIDITY": "V5 · JIT Concentrated Liquidity",
    "V6_CROSS_DOMAIN_SOLVER": "V6 · Cross-Domain Intent Solver",
}


def _v20_reject_nonfinite(tok: str) -> None:
    raise ValueError(f"Non-finite JSON constant: {tok}")


def _v20_fnum(v: Any, nd: int = 4, lim: float = 1e15) -> Optional[float]:
    if isinstance(v, bool) or v is None or not isinstance(v, (int, float, str)):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(x) or abs(x) > lim:
        return None
    r = round(x, nd)
    return 0.0 if r == 0.0 else r


def _v20_fnum_pct(v: Any, nd: int = 2, abs_val: bool = False) -> Optional[float]:
    x = _v20_fnum(v, 10, 1e9)
    if x is None:
        return None
    if abs_val:
        x = abs(x)
    r = round(x * 100.0, nd)
    return 0.0 if r == 0.0 else r


def _v20_inum(v: Any) -> Optional[int]:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(v) if (math.isfinite(v) and v.is_integer()) else None
    if isinstance(v, str) and re.fullmatch(r"[+-]?\d+", v.strip()):
        try:
            return int(v.strip())
        except ValueError:
            return None
    return None


def _v20_sval(v: Any, max_len: int = 160) -> Optional[str]:
    if not isinstance(v, str):
        return None
    s = v.strip()
    return s[:max_len] if s else None


def _v20_dec_str(v: Any) -> Optional[str]:
    if isinstance(v, bool) or v is None or not isinstance(v, (int, float, str)):
        return None
    if isinstance(v, float) and not math.isfinite(v):
        return None
    raw_s = v.strip() if isinstance(v, str) else str(v)
    if not raw_s or len(raw_s) > 64:
        return None
    try:
        d = Decimal(raw_s)
    except (InvalidOperation, ValueError):
        return None
    if not d.is_finite():
        return None
    if d == 0:
        return "0.00"
    if abs(d.adjusted()) > 30:
        return None
    return format(d, "f")


def _unavailable_total_system_suite(status: str = "UNAVAILABLE", disclosure: Optional[str] = None) -> Dict[str, Any]:
    return {
        "available": False,
        "status": status,
        "source": None,
        "provenance_tier": "OFFLINE_CALIBRATED_12PILLAR_MODEL",
        "execution_mode": "PAPER_SHADOW_ONLY",
        "live_order_capable": False,
        "fee_schedule_verified": False,
        "is_live_data": False,
        "live_claims": False,
        "starting_capital_usd": "200000.00",
        "pillar_count": 12,
        "profiles": [],
        "profiles_by_id": {},
        "pillars": [],
        "headline": {},
        "crises_survived": None,
        "crises_total": 7,
        "summary_sha256": None,
        "disclosure": disclosure or (
            "OFFLINE_CALIBRATED_12PILLAR_MODEL: deterministic 12-pillar total-system orchestrator; "
            "live_order_capable=False, is_live_data=False, live_claims=False."
        ),
    }


def _normalize_total_system_12pillar_suite(raw: Any, *, source: str) -> Dict[str, Any]:
    """Strictly validate & normalize 12-Pillar Total-System summary into RFC-8259 JSON."""
    if not isinstance(raw, dict):
        return _unavailable_total_system_suite("INVALID_PAYLOAD")
    if raw.get("live_order_capable") is not False:
        return _unavailable_total_system_suite("FAIL_CLOSED_LIVE_FLAG")
    if raw.get("is_live_data") is True or raw.get("live_claims") is True:
        return _unavailable_total_system_suite("FAIL_CLOSED_PROVENANCE")

    # Ensure raw itself has zero NaN/Inf anywhere we consume
    try:
        json.dumps(raw, allow_nan=False)
    except (TypeError, ValueError):
        return _unavailable_total_system_suite("FAIL_CLOSED_NONFINITE")

    raw_profiles = raw.get("profile_benchmark_table")
    if raw_profiles is None:
        raw_profiles = raw.get("profiles")
    prof_rows: List[Dict[str, Any]] = []
    if isinstance(raw_profiles, dict):
        items = [(k, v) for k, v in raw_profiles.items()]
    elif isinstance(raw_profiles, list):
        items = [(None, v) for v in raw_profiles]
    else:
        items = []

    for pk, pv in items[:16]:
        if not isinstance(pv, dict):
            continue
        pid = _v20_sval(pv.get("profile"), 64) or _v20_sval(pv.get("profile_id"), 64) or _v20_sval(pk, 64)
        if not pid:
            continue
        cagr_pct = _v20_fnum(pv.get("cagr_pct"), 2, 1e6)
        if cagr_pct is None:
            cagr_pct = _v20_fnum_pct(pv.get("cagr"), 2)
        sharpe = _v20_fnum(pv.get("net_sharpe") if pv.get("net_sharpe") is not None else pv.get("sharpe"), 2, 1e3)
        max_dd_pct = _v20_fnum(
            pv.get("max_dd_pct") if pv.get("max_dd_pct") is not None else pv.get("max_drawdown_pct"),
            2,
            1e4,
        )
        if max_dd_pct is not None:
            max_dd_pct = abs(max_dd_pct)
        else:
            max_dd_pct = _v20_fnum_pct(pv.get("max_drawdown"), 2, abs_val=True)
        target_vol_pct = _v20_fnum(
            pv.get("target_vol_pct") if pv.get("target_vol_pct") is not None else pv.get("target_vol_ann_pct"),
            1,
            1e4,
        )
        if target_vol_pct is None:
            target_vol_pct = _v20_fnum_pct(pv.get("target_vol_ann"), 1, abs_val=True)
        worst_crisis_pct = _v20_fnum(
            pv.get("worst_crisis_dd_pct") if pv.get("worst_crisis_dd_pct") is not None else pv.get("worst_crisis_drawdown_pct"),
            2,
            1e4,
        )
        if worst_crisis_pct is not None:
            worst_crisis_pct = abs(worst_crisis_pct)
        else:
            worst_crisis_pct = _v20_fnum_pct(pv.get("worst_crisis_drawdown"), 2, abs_val=True)
        margin_pct = _v20_fnum(
            pv.get("avg_margin_util_pct") if pv.get("avg_margin_util_pct") is not None else pv.get("max_standalone_margin_util_pct"),
            2,
            1e4,
        )
        if margin_pct is None:
            margin_pct = _v20_fnum_pct(pv.get("avg_margin_util"), 2, abs_val=True)
        prof_rows.append({
            "profile": pid,
            "display_name": _v20_sval(pv.get("display_name"), 96) or pid,
            "target_vol_pct": target_vol_pct,
            "cagr_pct": cagr_pct,
            "sharpe": sharpe,
            "max_dd_pct": max_dd_pct,
            "avg_enb": _v20_fnum(pv.get("avg_enb"), 2, 1e3),
            "avg_gross_leverage": _v20_fnum(pv.get("avg_gross_leverage"), 2, 1e3),
            "avg_margin_util_pct": margin_pct,
            "dsr": _v20_fnum(pv.get("dsr"), 4, 10.0),
            "psr": _v20_fnum(pv.get("psr"), 4, 10.0),
            "starting_nav_usd": _v20_dec_str(pv.get("starting_nav_usd")) or _v20_dec_str(raw.get("starting_capital_usd")) or "200000.00",
            "yr1_nav_usd": _v20_dec_str(pv.get("yr1_nav_usd")),
            "yr2_nav_usd": _v20_dec_str(pv.get("yr2_nav_usd")),
            "yr3_projected_nav_usd": _v20_dec_str(pv.get("yr3_projected_nav_usd") if pv.get("yr3_projected_nav_usd") is not None else pv.get("yr3_nav_usd")),
            "worst_crisis_dd_pct": worst_crisis_pct,
            "all_7_crises_survived": pv.get("all_7_crises_survived") is True,
            "exact_nav_conservation": (pv.get("exact_nav_conservation") is True or pv.get("exact_conservation") is True),
            "liquidated": pv.get("liquidated") is True,
        })

    if not prof_rows:
        return _unavailable_total_system_suite("EMPTY_PROFILES")

    profiles_by_id = {p["profile"]: p for p in prof_rows}
    latest_w = raw.get("flagship_latest_weights") if isinstance(raw.get("flagship_latest_weights"), dict) else {}

    pillars_raw = raw.get("pillars")
    pillars_out: List[Dict[str, Any]] = []
    if isinstance(pillars_raw, list):
        for pv in pillars_raw[:32]:
            if not isinstance(pv, dict):
                continue
            pid = _v20_sval(pv.get("pillar_id"), 80) or _v20_sval(pv.get("id"), 80)
            if not pid:
                continue
            scagr = _v20_fnum(pv.get("standalone_cagr_pct"), 2, 1e6)
            if scagr is None:
                scagr = _v20_fnum_pct(pv.get("standalone_post_haircut_cagr"), 2)
            sdd = _v20_fnum(pv.get("standalone_max_dd_pct"), 2, 1e4)
            if sdd is not None:
                sdd = abs(sdd)
            else:
                sdd = _v20_fnum_pct(pv.get("standalone_post_haircut_max_dd"), 2, abs_val=True)
            pillars_out.append({
                "pillar_id": pid,
                "display_name": _v20_sval(pv.get("display_name"), 96) or pid.replace("_", " "),
                "pillar_type": _v20_sval(pv.get("pillar_type"), 48),
                "margin_layer": _v20_sval(pv.get("margin_layer"), 64),
                "primary_venue": _v20_sval(pv.get("primary_venue"), 64),
                "standalone_cagr_pct": scagr,
                "standalone_sharpe": _v20_fnum(pv.get("standalone_sharpe") if pv.get("standalone_sharpe") is not None else pv.get("standalone_post_haircut_sharpe"), 2, 1e3),
                "standalone_max_dd_pct": sdd,
                "roundtrip_cost_bp": _v20_fnum(pv.get("roundtrip_cost_bp"), 2, 1e4),
                "flagship_weight": _v20_fnum(latest_w.get(pid) if pid in latest_w else pv.get("flagship_weight"), 4, 100.0),
            })

    mp = profiles_by_id.get("MAX_PROP_50V") or {}
    dr = profiles_by_id.get("DYNAMIC_RATCHET_TOTAL") or {}
    lp = profiles_by_id.get("LP_10V") or {}
    ba = profiles_by_id.get("BALANCED_20V") or {}
    pr = profiles_by_id.get("PROP_35V") or {}

    all_surv = all(p.get("all_7_crises_survived") is True for p in prof_rows)
    crises_survived = 7 if (mp.get("all_7_crises_survived") is True or all_surv) else sum(1 for p in prof_rows if p.get("all_7_crises_survived"))
    if not all_surv and mp.get("all_7_crises_survived") is not True:
        crises_survived = min(crises_survived, 6)

    headline = {
        "max_prop_50v_cagr_pct": mp.get("cagr_pct"),
        "max_prop_50v_sharpe": mp.get("sharpe"),
        "max_prop_50v_max_dd_pct": mp.get("max_dd_pct"),
        "max_prop_50v_enb": mp.get("avg_enb"),
        "max_prop_50v_yr1_nav_usd": mp.get("yr1_nav_usd"),
        "max_prop_50v_yr2_nav_usd": mp.get("yr2_nav_usd"),
        "max_prop_50v_yr3_nav_usd": mp.get("yr3_projected_nav_usd"),
        "dynamic_ratchet_cagr_pct": dr.get("cagr_pct"),
        "dynamic_ratchet_sharpe": dr.get("sharpe"),
        "dynamic_ratchet_max_dd_pct": dr.get("max_dd_pct"),
        "dynamic_ratchet_enb": dr.get("avg_enb"),
        "lp_10v_cagr_pct": lp.get("cagr_pct"),
        "balanced_20v_cagr_pct": ba.get("cagr_pct"),
        "prop_35v_cagr_pct": pr.get("cagr_pct"),
        "crises_survived": crises_survived,
        "crises_total": 7,
        "pillar_count": len(pillars_out) or _v20_inum(raw.get("pillar_count")) or 12,
    }

    out = {
        "available": True,
        "status": "READY",
        "source": source,
        "provenance_tier": "OFFLINE_CALIBRATED_12PILLAR_MODEL",
        "execution_mode": "PAPER_SHADOW_ONLY",
        "live_order_capable": False,
        "fee_schedule_verified": False,
        "is_live_data": False,
        "live_claims": False,
        "starting_capital_usd": _v20_dec_str(raw.get("starting_capital_usd")) or mp.get("starting_nav_usd") or "200000.00",
        "simulation_days": _v20_inum(raw.get("simulation_days")),
        "pillar_count": len(pillars_out) or _v20_inum(raw.get("pillar_count")) or 12,
        "profiles": prof_rows,
        "profiles_by_id": profiles_by_id,
        "pillars": pillars_out,
        "headline": headline,
        "crises_survived": crises_survived,
        "crises_total": 7,
        "summary_sha256": _v20_sval(raw.get("summary_sha256"), 64),
        "disclosure": (
            "OFFLINE_CALIBRATED_12PILLAR_MODEL: deterministic 12-pillar total-system orchestrator across 5 risk "
            "profiles (LP_10V to MAX_PROP_50V) with 7-crisis stress & exact Decimal accounting; live_order_capable=False, "
            "is_live_data=False, live_claims=False."
        ),
    }
    json.dumps(out, allow_nan=False)
    return out


def _load_total_system_12pillar_suite(sum_d: Dict[str, Any], *, wait_s: Optional[float] = None) -> Dict[str, Any]:
    """Read total_system_12pillar_suite from grand_main_summary.json or compute & cache via orchestrator."""
    global _TOTAL_SYSTEM_WARM_EVENT, _TOTAL_SYSTEM_WARM_FN_ID
    disk_raw = sum_d.get("total_system_12pillar_suite")
    if isinstance(disk_raw, dict):
        norm = _normalize_total_system_12pillar_suite(disk_raw, source="grand_main_summary.json")
        if norm.get("available"):
            return norm
        # If disk explicitly had tampered/non-finite data, fail closed rather than silently masking it
        if norm.get("status", "").startswith("FAIL_CLOSED"):
            return norm

    try:
        from ..fund import apex_total_system_orchestrator as atso
        fn = atso.build_total_system_summary
    except Exception:
        return _unavailable_total_system_suite("ORCHESTRATOR_IMPORT_ERROR")

    fn_id = id(fn)
    with _SUITE_LOCK:
        if _TOTAL_SYSTEM_CACHE.get("fn_id") == fn_id and isinstance(_TOTAL_SYSTEM_CACHE.get("payload"), dict):
            return json.loads(json.dumps(_TOTAL_SYSTEM_CACHE["payload"], allow_nan=False))

    if wait_s is None:
        try:
            raw = fn()
            norm = _normalize_total_system_12pillar_suite(raw, source="apex_total_system_orchestrator")
        except Exception:
            return _unavailable_total_system_suite("COMPUTE_ERROR")
        if norm.get("available"):
            with _SUITE_LOCK:
                _TOTAL_SYSTEM_CACHE["fn_id"] = fn_id
                _TOTAL_SYSTEM_CACHE["payload"] = norm
        return json.loads(json.dumps(norm, allow_nan=False))

    # Non-blocking request path: never spawn a multi-second pure-Python Jacobi/replay simulation inside HTTP/SSE
    # request threads (it starves the GIL and delays concurrent cockpit/kill-switch requests). Serve disk snapshot
    # (`grand_main_summary.json`) or warm in-memory cache immediately; otherwise report honest NOT_INITIALIZED.
    return _unavailable_total_system_suite(
        "NOT_INITIALIZED",
        "Offline 12-pillar total-system orchestrator summary not on disk yet (zero live orders; build state/paper/grand_main_stack/grand_main_summary.json offline).",
    )


def _unavailable_flashloan_suite(status: str = "UNAVAILABLE") -> Dict[str, Any]:
    return {
        "available": False,
        "status": status,
        "mode": "DRY_RUN_PLAN_ONLY",
        "execution_mode": "DRY_RUN_PLAN_ONLY",
        "provenance_tier": "OFFLINE_DRY_RUN_PLAN_ONLY",
        "live_order_capable": False,
        "live_execution_enabled": False,
        "fee_schedule_verified": False,
        "is_live_data": False,
        "live_claims": False,
        "source": None,
        "vectors_count": 0,
        "vectors": [],
        "allocator_summary": {},
        "safety_verifier": {
            "verifier_mode": "DRY_RUN_VERIFIER_ONLY",
            "verdict": "UNAVAILABLE",
            "approved_for_private_sim": False,
            "gates_passed": 0,
            "gates_total": 8,
            "gates_blocked": 0,
            "gates_warned": 0,
            "gates": [],
        },
        "disclosure": "DRY_RUN_PLAN_ONLY: flashloan/MEV planner and 8-gate safety verifier; live_order_capable=False, is_live_data=False.",
    }


def _normalize_flashloan_mev_suite(raw: Any, *, source: str) -> Dict[str, Any]:
    """Strictly validate & normalize 6-Vector Flashloan & MEV + 8-Gate Safety Verifier payload.

    Delegates to ``coerce_flashloan_mev_suite_shape`` (Wave 50-6) so BOTH legacy flat
    ``grand_main_summary.json`` and canonical nested ``safety_verifier``/``allocator_summary``
    shapes normalize cleanly to ``8/8 PASS`` / ``APPROVED_FOR_PRIVATE_SIM`` with exact Decimal
    allocator totals while failing closed to ``BLOCKED_UNSAFE`` on any blocked/missing gate.
    """
    coerced = coerce_flashloan_mev_suite_shape(raw)
    if not coerced.get("available"):
        return _unavailable_flashloan_suite(str(coerced.get("status") or "INVALID_PAYLOAD"))
    coerced["source"] = source
    json.dumps(coerced, allow_nan=False)
    return coerced


def _build_flashloan_mev_suite(sum_d: Dict[str, Any], *, direct: bool = True) -> Dict[str, Any]:
    """Serve a validated saved suite, or warm the offline model without importing it on a request thread."""
    global _FLASHLOAN_WARM_THREAD
    disk_raw = sum_d.get("flashloan_mev_suite")
    if isinstance(disk_raw, dict):
        norm = _normalize_flashloan_mev_suite(disk_raw, source="grand_main_summary.json")
        if norm.get("available") or norm.get("status", "").startswith("FAIL_CLOSED"):
            return norm
    if direct:
        with _FLASHLOAN_COMPUTE_LOCK:
            return _compute_flashloan_mev_suite()
    with _SUITE_LOCK:
        cached = _FLASHLOAN_MEV_CACHE.get("payload")
        if isinstance(cached, dict):
            return json.loads(json.dumps(cached, allow_nan=False))
        if time.monotonic() < _FLASHLOAN_RETRY_AT:
            return _unavailable_flashloan_suite("COMPUTE_ERROR")
        if _FLASHLOAN_WARM_THREAD is None or not _FLASHLOAN_WARM_THREAD.is_alive():
            _FLASHLOAN_WARM_THREAD = threading.Thread(
                target=_warm_flashloan_mev_suite, daemon=True, name="apex-flashloan-warm",
            )
            _FLASHLOAN_WARM_THREAD.start()
    return _unavailable_flashloan_suite("COMPUTING_CACHE")


def _warm_flashloan_mev_suite() -> None:
    global _FLASHLOAN_RETRY_AT
    with _FLASHLOAN_COMPUTE_LOCK:
        try:
            result = _compute_flashloan_mev_suite()
        except Exception:
            result = {}
        if not result.get("available"):
            with _SUITE_LOCK:
                _FLASHLOAN_RETRY_AT = time.monotonic() + 15.0


def _compute_flashloan_mev_suite() -> Dict[str, Any]:
    try:
        from ..strategies import flashloan_master_engine as flm
        from ..strategies import flashloan_safety_verifier as fls
    except Exception:
        return _unavailable_flashloan_suite("ENGINE_IMPORT_ERROR")

    fn_key = (id(flm.rank_flashloan_opportunities), id(fls.verify_flashloan_bundle_preflight))
    with _SUITE_LOCK:
        if _FLASHLOAN_MEV_CACHE.get("fn_key") == fn_key and isinstance(_FLASHLOAN_MEV_CACHE.get("payload"), dict):
            return json.loads(json.dumps(_FLASHLOAN_MEV_CACHE["payload"], allow_nan=False))

    try:
        v1 = flm.evaluate_atomic_dex_arb(
            flm.PoolSpec.cpmm("hl_a", chain="hyperevm", reserve_quote=1_000_000.0, reserve_base=500.0, fee_bp=5.0),
            flm.PoolSpec.cpmm("hl_b", chain="hyperevm", reserve_quote=1_015_000.0, reserve_base=500.0, fee_bp=5.0),
            gas_cost_usd=0.05,
            builder_tip_share=0.05,
            win_probability=0.90,
            opportunity_id="ref_v1_atomic_dex_arb",
        )
        v2 = flm.evaluate_oev_liquidation_flash(
            collateral_usd=250_000.0,
            debt_usd=220_000.0,
            liquidation_threshold=0.82,
            liquidation_bonus_bp=550.0,
            n_competing_bidders=4,
            opportunity_id="ref_v2_oev_liquidation",
        )
        v3 = flm.evaluate_peg_mint_redeem_flash(
            mode="pendle_pt_yt",
            pt_price_in_sy=0.912,
            yt_price_in_sy=0.077,
            amm_pool_depth_usd=6_000_000.0,
            protocol_cap_usd=250_000.0,
            opportunity_id="ref_v3_peg_mint_redeem",
        )
        v4 = flm.evaluate_atomic_refi_and_loop(
            operation="debt_refinance",
            equity_usd=40_000.0,
            collateral_usd=160_000.0,
            debt_usd=120_000.0,
            source_borrow_apr=0.12,
            target_borrow_apr=0.045,
            holding_horizon_days=90.0,
            opportunity_id="ref_v4_atomic_refi_loop",
        )
        v5 = flm.evaluate_jit_liquidity_flash(
            whale_swap_usd=800_000.0,
            pool_fee_bp=30.0,
            existing_active_liquidity_usd=200_000.0,
            jit_liquidity_usd=1_800_000.0,
            annual_volatility=0.40,
            hedge_perp_leverage=20.0,
            opportunity_id="ref_v5_jit_liquidity",
        )
        v6 = flm.evaluate_cross_domain_solver_flash(
            fill_notional_usd=40_000.0,
            gross_spread_bp=18.0,
            daily_fill_count=25.0,
            perp_leverage=5.0,
            margin_safety_buffer_frac=0.35,
            opportunity_id="ref_v6_cross_domain_solver",
        )
        all_cands = [v1, v2, v3, v4, v5, v6]
        plan = flm.rank_flashloan_opportunities(
            all_cands,
            total_margin_budget_usd=100_000.0,
            max_gas_budget_usd=500.0,
            max_stress_loss_budget_usd=25_000.0,
        )
        selected_ids = {row.get("opportunity_id") for row in plan.get("selected_plan", []) if isinstance(row, dict)}
        vec_rows = []
        for cand in all_cands:
            opp = cand.to_opportunity()
            d = opp.to_dict()
            prov_fee = getattr(cand, "provider_fee_bp", 0.0)
            vec_rows.append({
                "vector_id": d.get("vector"),
                "label": _FLASH_VECTOR_LABELS.get(str(d.get("vector")), str(d.get("vector"))),
                "opportunity_id": d.get("opportunity_id"),
                "chain": d.get("chain"),
                "provider": d.get("provider_name"),
                "provider_fee_bp": prov_fee,
                "flashloan_notional_usd": d.get("flashloan_notional_usd"),
                "posted_margin_usd": d.get("required_margin_usd"),
                "expected_net_profit_usd": d.get("expected_net_profit_usd"),
                "daily_expected_net_profit_usd": d.get("daily_expected_net_profit_usd"),
                "annualized_romc": d.get("annualized_romc"),
                "channel": d.get("channel"),
                "executable": bool(d.get("executable")),
                "allocated": d.get("opportunity_id") in selected_ids,
            })

        # 8-Gate Safety Verifier: clean Balancer V3 0-bp reference route + adversarial control
        borrow_usd = 25_000.0
        x1, y1, f1 = 2_000_000.0, 1_000.0, 5.0
        dy = fls.cpmm_amount_out(borrow_usd, x1, y1, f1)
        x2, y2, f2 = 2_120_000.0, 1_000.0, 5.0
        dx_out = fls.cpmm_amount_out(dy, y2, x2, f2)
        toks = (
            fls.TokenSecurityProfile(symbol="USDC", address="0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48", chain="ethereum", decimals=6, is_mutable_proxy=True, proxy_whitelisted=True),
            fls.TokenSecurityProfile(symbol="WETH", address="0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2", chain="ethereum", decimals=18),
        )

        def _make_spec(bundle_id: str, channel: str, slip_frac: float, rev_prot: bool) -> Any:
            h1 = fls.RouteHop(
                hop_id="leg1_buy_weth", venue="balancer_v3", pool_type="cpmm",
                token_in="USDC", token_out="WETH", amount_in=borrow_usd,
                expected_amount_out=dy, min_amount_out=dy * (1.0 - slip_frac),
                token_in_price_usd=1.0, token_out_price_usd=2_000.0, fee_bp=f1,
                reserve_in=x1, reserve_out=y1,
            )
            h2 = fls.RouteHop(
                hop_id="leg2_sell_weth", venue="sushiswap_v2", pool_type="cpmm",
                token_in="WETH", token_out="USDC", amount_in=dy,
                expected_amount_out=dx_out, min_amount_out=dx_out * (1.0 - slip_frac),
                token_in_price_usd=2_000.0, token_out_price_usd=1.0, fee_bp=f2,
                reserve_in=y2, reserve_out=x2,
            )
            return fls.FlashloanBundleSpec(
                bundle_id=bundle_id, chain="ethereum", route_type="arb",
                flashloan_provider="balancer_v3", borrow_token="USDC", borrow_amount_usd=borrow_usd,
                execution_channel=channel, relay_name="flashbots_buildernet",
                hops=(h1, h2), tokens=toks, base_gas_usd=12.0, l1_blob_fee_usd=0.0,
                builder_tip_frac=0.20, pre_balance_usd=1_000.0, min_net_profit_usd=50.0,
                revert_protection=rev_prot, onchain_profit_check=True, bundle_deadline_blocks=1,
            )

        clean_v = fls.verify_flashloan_bundle_preflight(_make_spec("balv3_atomic_arb_001", "private_bundle", 0.0, True))
        adv_v = fls.verify_flashloan_bundle_preflight(_make_spec("adv_public_5pct_slip", "public_mempool", 0.05, False))

        gates_rows = []
        for g in clean_v.gates:
            gates_rows.append({
                "gate_number": int(g.gate_number),
                "gate_name": str(g.gate_name),
                "status": str(g.status),
                "summary": str(g.summary),
                "blocker_codes": list(g.blocker_codes),
                "warning_codes": list(g.warning_codes),
            })

        ps = plan.get("portfolio_summary") if isinstance(plan.get("portfolio_summary"), dict) else {}
        raw_built = {
            "live_order_capable": False,
            "live_execution_enabled": False,
            "is_live_data": False,
            "live_claims": False,
            "vectors": vec_rows,
            "allocator_summary": {
                "total_candidates": ps.get("total_candidates"),
                "executable_count": sum(1 for r in vec_rows if r["executable"]),
                "allocated_count": ps.get("selected_count"),
                "total_expected_net_profit_usd": ps.get("total_expected_net_profit_usd"),
                "total_daily_expected_net_profit_usd": ps.get("total_daily_expected_net_profit_usd"),
                "total_flashloan_notional_usd": ps.get("total_flashloan_notional_usd"),
                "total_margin_allocated_usd": ps.get("total_margin_allocated_usd"),
                "total_gas_allocated_usd": ps.get("total_gas_allocated_usd"),
                "portfolio_capital_velocity_multiplier": ps.get("portfolio_capital_velocity_multiplier"),
            },
            "safety_verifier": {
                "verifier_mode": str(clean_v.mode),
                "bundle_id": str(clean_v.bundle_id),
                "verdict": str(clean_v.verdict),
                "approved_for_private_sim": bool(clean_v.approved_for_private_sim),
                "gates_passed": sum(1 for g in clean_v.gates if g.status == "PASS"),
                "gates_total": len(clean_v.gates),
                "gates_blocked": sum(1 for g in clean_v.gates if g.status == "BLOCK"),
                "gates_warned": sum(1 for g in clean_v.gates if g.status == "WARN"),
                "expected_net_profit_usd": float(clean_v.expected_net_profit_usd),
                "sandwich_extractable_usd": float(clean_v.sandwich_extractable_usd),
                "max_worst_case_loss_usd": float(clean_v.max_worst_case_loss_usd),
                "adversarial_control_blocked": (adv_v.verdict == "BLOCKED_UNSAFE"),
                "adversarial_blocker_codes": list(adv_v.blocker_codes)[:6],
                "gates": gates_rows,
            },
        }
        norm = _normalize_flashloan_mev_suite(raw_built, source="flashloan_master_engine+safety_verifier")
        if norm.get("available"):
            with _SUITE_LOCK:
                _FLASHLOAN_MEV_CACHE["fn_key"] = fn_key
                _FLASHLOAN_MEV_CACHE["payload"] = norm
        return json.loads(json.dumps(norm, allow_nan=False))
    except Exception:
        return _unavailable_flashloan_suite("COMPUTE_ERROR")


def _parse_full_system_omnibus(sum_d: Dict[str, Any]) -> Dict[str, Any]:
    """Strictly validate Mode 2 (82-Engine Full System Omnibus) from grand_main_summary.json."""
    empty = {
        "available": False,
        "provenance_tier": "OFFLINE_FULL_SYSTEM_INFRA_MODEL",
        "execution_mode": "PAPER_SHADOW_ONLY",
        "live_order_capable": False,
        "fee_schedule_verified": False,
        "is_live_data": False,
        "live_claims": False,
        "total_sleeves": None,
        "real_pc_sleeves_count": None,
        "external_infra_sleeves_count": None,
        "total_engines": None,
        "flagship_separate_margin": {},
        "flagship_separate_margin_070_haircut": {},
        "flagship_separate_margin_2x_cost": {},
        "separate_margin_max_prop_50v": {},
        "prime_custody_dynamic_ratchet": {},
        "prime_custody_max_prop_50v": {},
        "hyperliquid_plus_hyperevm_ratchet": {},
        "pillars": [],
        "external_engines_roadmap": [],
        "disclosure": (
            "OFFLINE_FULL_SYSTEM_INFRA_MODEL: combines Real-PC sleeves with 16 calibrated external-infra engine models; "
            "live_order_capable=False, is_live_data=False."
        ),
    }
    raw = sum_d.get("full_system_omnibus_model")
    if raw is None:
        raw = sum_d.get("full_system_omnibus")
    if not isinstance(raw, dict):
        return empty
    if raw.get("live_order_capable") is not False or raw.get("is_live_data") is True or raw.get("live_claims") is True:
        return empty
    try:
        json.dumps(raw, allow_nan=False)
    except (TypeError, ValueError):
        return empty

    def _pack_profile(obj: Any) -> Dict[str, Any]:
        if not isinstance(obj, dict):
            return {}
        cagr_p = _v20_fnum(obj.get("cagr_pct"), 2, 1e6)
        if cagr_p is None:
            cagr_p = _v20_fnum_pct(obj.get("cagr"), 2)
        dd_p = _v20_fnum(obj.get("max_drawdown_pct") if obj.get("max_drawdown_pct") is not None else obj.get("max_dd_pct"), 2, 1e4)
        if dd_p is not None:
            dd_p = abs(dd_p)
        else:
            dd_p = _v20_fnum_pct(obj.get("max_drawdown"), 2, abs_val=True)
        return {
            "profile": _v20_sval(obj.get("profile"), 64),
            "venue_mode": _v20_sval(obj.get("venue_mode"), 64),
            "eligible_sleeves": _v20_inum(obj.get("eligible_sleeves")),
            "cagr_pct": cagr_p,
            "sharpe": _v20_fnum(obj.get("sharpe"), 2, 1e3),
            "ann_vol_pct": _v20_fnum(obj.get("ann_vol_pct"), 2, 1e4),
            "max_dd_pct": dd_p,
            "avg_enb": _v20_fnum(obj.get("avg_enb"), 2, 1e3),
            "avg_gross_leverage": _v20_fnum(obj.get("avg_gross_leverage"), 2, 1e3),
            "max_standalone_venue_margin_util_pct": _v20_fnum(obj.get("max_standalone_venue_margin_util_pct"), 2, 1e4),
            "btc_beta": _v20_fnum(obj.get("btc_beta"), 3, 100.0),
            "ending_nav_usd": _v20_dec_str(obj.get("ending_nav_usd")),
            "net_pnl_usd": _v20_dec_str(obj.get("net_pnl_usd")),
            "conservation_residual_usd": _v20_dec_str(obj.get("conservation_residual_usd")),
            "exact_conservation_passed": obj.get("exact_conservation_passed") is True,
        }

    pil_rows: List[Dict[str, Any]] = []
    pil_raw = raw.get("pillars")
    pil_items = list(pil_raw.items()) if isinstance(pil_raw, dict) else ([(None, x) for x in pil_raw] if isinstance(pil_raw, list) else [])
    for pk, pv in pil_items[:64]:
        if not isinstance(pv, dict):
            continue
        pid = _v20_sval(pv.get("pillar_id") or pv.get("pillar") or pk, 64)
        if not pid:
            continue
        pil_rows.append({
            "pillar_id": pid,
            "pnl_usd": _v20_dec_str(pv.get("pnl_usd") if pv.get("pnl_usd") is not None else pv.get("pnl_contribution_usd")),
            "weight_share": _v20_fnum(pv.get("weight_share") if pv.get("weight_share") is not None else pv.get("avg_weight"), 4, 1e3),
            "sleeve_count": _v20_inum(pv.get("sleeve_count")),
        })
    pil_rows.sort(key=lambda r: r["pillar_id"])

    roadmap_out: List[Dict[str, Any]] = []
    rm_raw = raw.get("external_engines_roadmap")
    if isinstance(rm_raw, list):
        for item in rm_raw[:32]:
            if not isinstance(item, dict):
                continue
            sid = _v20_sval(item.get("sleeve_id"), 96)
            if not sid:
                continue
            roadmap_out.append({
                "sleeve_id": sid,
                "engine_id": _v20_sval(item.get("engine_id"), 64),
                "pillar": _v20_sval(item.get("pillar"), 64),
                "hl_ecosystem": item.get("hl_ecosystem") is True,
                "live_prerequisite": _v20_sval(item.get("live_prerequisite"), 160),
                "provenance": _v20_sval(item.get("provenance"), 64) or "OFFLINE_INFRA_MODEL_PENDING_LIVE_FEED",
            })

    sep = _pack_profile(raw.get("flagship_separate_margin"))
    hc = _pack_profile(raw.get("flagship_separate_margin_070_haircut"))
    c2x = _pack_profile(raw.get("flagship_separate_margin_2x_cost"))
    smax = _pack_profile(raw.get("separate_margin_max_prop_50v"))
    pr_r = _pack_profile(raw.get("prime_custody_dynamic_ratchet"))
    pr_m = _pack_profile(raw.get("prime_custody_max_prop_50v"))
    hl_r = _pack_profile(raw.get("hyperliquid_plus_hyperevm_ratchet"))
    avail = bool(sep.get("cagr_pct") is not None or pr_m.get("cagr_pct") is not None)

    return {
        "available": avail,
        "provenance_tier": "OFFLINE_FULL_SYSTEM_INFRA_MODEL",
        "execution_mode": "PAPER_SHADOW_ONLY",
        "live_order_capable": False,
        "fee_schedule_verified": False,
        "is_live_data": False,
        "live_claims": False,
        "total_sleeves": _v20_inum(raw.get("total_sleeves")),
        "real_pc_sleeves_count": _v20_inum(raw.get("real_pc_sleeves_count")),
        "external_infra_sleeves_count": _v20_inum(raw.get("external_infra_sleeves_count")),
        "total_engines": _v20_inum(raw.get("total_engines")),
        "flagship_separate_margin": sep,
        "flagship_separate_margin_070_haircut": hc,
        "flagship_separate_margin_2x_cost": c2x,
        "separate_margin_max_prop_50v": smax,
        "prime_custody_dynamic_ratchet": pr_r,
        "prime_custody_max_prop_50v": pr_m,
        "hyperliquid_plus_hyperevm_ratchet": hl_r,
        "pillars": pil_rows,
        "external_engines_roadmap": roadmap_out,
        "disclosure": _v20_sval(raw.get("disclosure"), 400) or empty["disclosure"],
    }


def _parse_forward_paper_book(base: Path, fwd_d: Dict[str, Any], sum_d: Dict[str, Any]) -> Dict[str, Any]:
    """Read live incremental $200k forward_paper_book from forward_shadow_latest.json / disk (never fabricated)."""
    empty = {
        "available": False,
        "provenance_tier": "NOT_INITIALIZED",
        "execution_mode": "PAPER_SHADOW_ONLY",
        "live_order_capable": False,
        "starting_nav_usd": None,
        "nav_usd": None,
        "cumulative_pnl_usd": None,
        "daily_pnl_usd": None,
        "return_pct": None,
        "max_dd_pct": None,
        "ticks": None,
        "positions_count": None,
        "latest_bar_date": None,
        "as_of_utc": None,
        "exact_conservation": False,
    }
    raw = fwd_d.get("forward_paper_book")
    if not isinstance(raw, dict):
        raw = sum_d.get("forward_paper_book")
    if not isinstance(raw, dict):
        for fname in ("paper_book_state.json", "forward_paper_book.json"):
            fpb_file = base / "state" / "paper" / "grand_main_stack" / fname
            if fpb_file.is_file():
                try:
                    cand = json.loads(fpb_file.read_text(encoding="utf-8"), parse_constant=_v20_reject_nonfinite)
                    if isinstance(cand, dict) and cand.get("live_order_capable") is not True:
                        raw = cand
                        break
                except Exception:
                    raw = None
    if not isinstance(raw, dict):
        return empty
    if raw.get("live_order_capable") is True:
        return empty
    nav_s = _v20_dec_str(raw.get("nav_usd") if raw.get("nav_usd") is not None else raw.get("current_nav_usd"))
    start_s = _v20_dec_str(raw.get("starting_nav_usd") if raw.get("starting_nav_usd") is not None else raw.get("starting_capital_usd"))
    cum_pnl_raw = (
        raw.get("cumulative_pnl_usd")
        if raw.get("cumulative_pnl_usd") is not None
        else (raw.get("cum_net_pnl_usd") if raw.get("cum_net_pnl_usd") is not None else raw.get("pnl_usd"))
    )
    cum_pnl_s = _v20_dec_str(cum_pnl_raw)
    last_settle = raw.get("last_settlement") if isinstance(raw.get("last_settlement"), dict) else {}
    day_pnl_raw = (
        raw.get("daily_pnl_usd")
        if raw.get("daily_pnl_usd") is not None
        else (raw.get("last_tick_pnl_usd") if raw.get("last_tick_pnl_usd") is not None else last_settle.get("net_pnl_usd"))
    )
    day_pnl_s = _v20_dec_str(day_pnl_raw)
    if nav_s is None and cum_pnl_s is None:
        return empty
    ret_pct = _v20_fnum(raw.get("return_pct") if raw.get("return_pct") is not None else raw.get("total_return_pct"), 2, 1e6)
    if ret_pct is None and raw.get("return") is not None:
        ret_pct = _v20_fnum_pct(raw.get("return"), 2)
    if ret_pct is None and nav_s is not None and start_s is not None:
        try:
            sv = float(start_s)
            if sv > 0.0:
                ret_pct = round(((float(nav_s) - sv) / sv) * 100.0, 2)
        except Exception:
            ret_pct = None
    dd_pct = _v20_fnum(raw.get("max_dd_pct") if raw.get("max_dd_pct") is not None else raw.get("max_drawdown_pct"), 2, 1e4)
    if dd_pct is not None:
        dd_pct = abs(dd_pct)
    else:
        peak_s = _v20_dec_str(raw.get("peak_nav_usd"))
        if peak_s is not None and nav_s is not None:
            try:
                pk = float(peak_s)
                if pk > 0.0:
                    dd_pct = round(max(0.0, (pk - float(nav_s)) / pk) * 100.0, 2)
            except Exception:
                dd_pct = None
    ticks_raw = raw.get("ticks")
    if ticks_raw is None:
        ticks_raw = raw.get("tick_count")
    if ticks_raw is None:
        ticks_raw = raw.get("settled_bars")
    if ticks_raw is None:
        ticks_raw = raw.get("ledger_entries")
    return {
        "available": True,
        "provenance_tier": "LIVE_FORWARD_ON_DISK_PAPER_BOOK",
        "execution_mode": "PAPER_SHADOW_ONLY",
        "live_order_capable": False,
        "starting_nav_usd": start_s,
        "nav_usd": nav_s,
        "cumulative_pnl_usd": cum_pnl_s,
        "daily_pnl_usd": day_pnl_s,
        "return_pct": ret_pct,
        "max_dd_pct": dd_pct,
        "ticks": _v20_inum(ticks_raw),
        "positions_count": _v20_inum(raw.get("positions_count") if raw.get("positions_count") is not None else raw.get("active_sleeves")),
        "latest_bar_date": _v20_sval(raw.get("latest_bar_date") or raw.get("last_settled_date"), 32) or _v20_sval(fwd_d.get("latest_bar_date"), 32),
        "as_of_utc": _v20_sval(raw.get("as_of_utc"), 64) or _v20_sval(fwd_d.get("as_of_utc"), 64),
        "exact_conservation": raw.get("exact_conservation") is True or raw.get("exact_conservation_passed") is True,
    }


def _parse_venue_freshness(fwd_d: Dict[str, Any], sum_d: Dict[str, Any]) -> Dict[str, Any]:
    """Strictly validate Wave 21 per-venue feed freshness without fabricating timestamps."""
    src = fwd_d.get("venue_freshness")
    if not isinstance(src, (dict, list)):
        src = sum_d.get("venue_freshness")
    venues_out: List[Dict[str, Any]] = []
    if isinstance(src, dict):
        # Accept either {"venues": [...]} or {"hyperliquid": {...}, ...}
        if isinstance(src.get("venues"), list):
            items = [(None, x) for x in src["venues"]]
        else:
            items = [(k, v) for k, v in src.items() if isinstance(v, dict)]
    elif isinstance(src, list):
        items = [(None, x) for x in src]
    else:
        items = []

    for vk, vv in items[:24]:
        if not isinstance(vv, dict):
            continue
        vid = _v20_sval(vv.get("venue_id") or vv.get("venue") or vk, 64)
        if not vid:
            continue
        age_h = _v20_fnum(vv.get("age_hours"), 2, 1e6)
        age_s = _v20_fnum(vv.get("age_s"), 1, 1e9)
        if age_h is None and age_s is not None:
            age_h = round(age_s / 3600.0, 2)
        fresh = vv.get("fresh") is True if "fresh" in vv else (age_h is not None and age_h <= 48.0)
        venues_out.append({
            "venue_id": vid,
            "label": _v20_sval(vv.get("label"), 80) or vid.replace("_", " "),
            "status": _v20_sval(vv.get("status"), 32) or ("FRESH" if fresh else "STALE"),
            "fresh": fresh,
            "age_hours": age_h,
            "last_bar": _v20_sval(vv.get("last_bar") or vv.get("latest_bar_date") or vv.get("as_of_utc"), 64),
        })
    venues_out.sort(key=lambda r: r["venue_id"])
    fresh_cnt = sum(1 for v in venues_out if v["fresh"])
    return {
        "available": len(venues_out) > 0,
        "fresh_count": fresh_cnt,
        "total_count": len(venues_out),
        "all_fresh": len(venues_out) > 0 and fresh_cnt == len(venues_out),
        "venues": venues_out,
    }


def _probe_disk_engine_freshness(paths: List[Path], now_ts: float) -> Dict[str, Any]:
    """Read-only mtime probe of on-disk state files (returns relative freshness only, zero host paths)."""
    newest_mtime: Optional[float] = None
    found = False
    for p in paths:
        try:
            if p.is_file():
                found = True
                mt = p.stat().st_mtime
                if newest_mtime is None or mt > newest_mtime:
                    newest_mtime = mt
            elif p.is_dir():
                for child in list(p.iterdir())[:40]:
                    if child.is_file() and child.suffix in (".json", ".jsonl", ".csv", ".txt"):
                        found = True
                        mt = child.stat().st_mtime
                        if newest_mtime is None or mt > newest_mtime:
                            newest_mtime = mt
        except OSError:
            continue
    if not found or newest_mtime is None:
        return {"found": False, "age_s": None, "updated_utc": None}
    age_s = max(0.0, round(now_ts - newest_mtime, 1))
    upd = datetime.fromtimestamp(newest_mtime, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    return {"found": True, "age_s": age_s, "updated_utc": upd}


def _build_unified_engines_status(
    base: Path,
    fwd_d: Dict[str, Any],
    sum_d: Dict[str, Any],
    fpb: Dict[str, Any],
    ts_suite: Dict[str, Any],
    fl_suite: Dict[str, Any],
    *,
    fwd_active: bool,
    sum_present: bool,
    enabled: bool,
) -> Dict[str, Any]:
    """Build honest multi-engine live/paper/model status across all 8 unified APEX engines."""
    now_ts = time.time()
    ext_map: Dict[str, Dict[str, Any]] = {}
    ext_src = fwd_d.get("unified_engines_status")
    if not isinstance(ext_src, (dict, list)):
        ext_src = sum_d.get("unified_engines_status")
    if isinstance(ext_src, dict):
        src_list = ext_src.get("engines") if isinstance(ext_src.get("engines"), list) else [{"id": k, **v} for k, v in ext_src.items() if isinstance(v, dict)]
    elif isinstance(ext_src, list):
        src_list = ext_src
    else:
        src_list = []
    for row in src_list[:24]:
        if isinstance(row, dict):
            eid = _v20_sval(row.get("id") or row.get("engine_id"), 64)
            if eid:
                ext_map[eid] = row

    def _from_ext_or_probe(eid: str, label: str, prov: str, probe_paths: List[Path], stale_s: float = 86400.0) -> Dict[str, Any]:
        ov = ext_map.get(eid)
        if isinstance(ov, dict):
            st = _v20_sval(ov.get("status"), 48) or "UNKNOWN"
            active = ov.get("active") is True or ov.get("running") is True or st.upper() in ("RUNNING", "ACTIVE", "FRESH", "OK", "READY")
            age_s = _v20_fnum(ov.get("age_s"), 1, 1e9)
            tone = "ok" if active else ("warn" if st.upper() in ("STALE", "PAUSED", "AWAITING_TICK") else "muted")
            return {
                "id": eid,
                "label": label,
                "provenance_tier": _v20_sval(ov.get("provenance_tier"), 64) or prov,
                "status": st,
                "tone": tone,
                "active": active,
                "live_order_capable": False,
                "headline": _v20_sval(ov.get("headline"), 96) or st,
                "detail": _v20_sval(ov.get("detail"), 160) or "",
                "age_s": age_s,
                "updated_utc": _v20_sval(ov.get("updated_utc") or ov.get("as_of_utc"), 64),
            }
        pr = _probe_disk_engine_freshness(probe_paths, now_ts)
        if pr["found"]:
            fresh = pr["age_s"] is not None and pr["age_s"] <= stale_s
            return {
                "id": eid,
                "label": label,
                "provenance_tier": prov,
                "status": "ACTIVE_ON_DISK" if fresh else "STALE_ON_DISK",
                "tone": "ok" if fresh else "warn",
                "active": fresh,
                "live_order_capable": False,
                "headline": "Fresh on-disk state" if fresh else "State older than 24h",
                "detail": "Read-only on-disk paper/demo heartbeat",
                "age_s": pr["age_s"],
                "updated_utc": pr["updated_utc"],
            }
        return {
            "id": eid,
            "label": label,
            "provenance_tier": prov,
            "status": "NOT_STARTED",
            "tone": "muted",
            "active": False,
            "live_order_capable": False,
            "headline": "No state on disk",
            "detail": "Not running in this checkout yet",
            "age_s": None,
            "updated_utc": None,
        }

    # 1. Grand Main Paper Book
    if fpb.get("available"):
        gm_eng = {
            "id": "grand_main_paper_book",
            "label": "Grand Main Paper Book",
            "provenance_tier": "LIVE_FORWARD_ON_DISK_PAPER_BOOK",
            "status": "LIVE_PAPER_TICKING",
            "tone": "ok",
            "active": True,
            "live_order_capable": False,
            "headline": f"${fpb['nav_usd']} NAV" if fpb.get("nav_usd") else "Live Paper Book",
            "detail": f"Tick #{fpb['ticks']}" if fpb.get("ticks") is not None else "Incremental paper shadow",
            "age_s": None,
            "updated_utc": fpb.get("as_of_utc"),
        }
    elif fwd_active:
        gm_eng = {
            "id": "grand_main_paper_book",
            "label": "Grand Main Paper Book",
            "provenance_tier": "LIVE_FORWARD_ON_DISK_SHADOW",
            "status": "ACTIVE_SHADOW_TICK",
            "tone": "ok",
            "active": True,
            "live_order_capable": False,
            "headline": "Forward Shadow Active",
            "detail": f"Bar {fwd_d.get('latest_bar_date') or 'latest'}",
            "age_s": None,
            "updated_utc": _v20_sval(fwd_d.get("as_of_utc"), 64),
        }
    elif sum_present:
        gm_eng = {
            "id": "grand_main_paper_book",
            "label": "Grand Main Paper Book",
            "provenance_tier": "OFFLINE_CERTIFICATION_PREVIEW",
            "status": "AWAITING_TICK" if enabled else "STUDY_READY_SHADOW_OFF",
            "tone": "info" if enabled else "warn",
            "active": False,
            "live_order_capable": False,
            "headline": "Study Ready" if not enabled else "Enabled · Awaiting Tick",
            "detail": "PAPER_SHADOW_ONLY · 0 real orders",
            "age_s": None,
            "updated_utc": None,
        }
    else:
        gm_eng = {
            "id": "grand_main_paper_book",
            "label": "Grand Main Paper Book",
            "provenance_tier": "NOT_INITIALIZED",
            "status": "NOT_INITIALIZED",
            "tone": "muted",
            "active": False,
            "live_order_capable": False,
            "headline": "Not initialized",
            "detail": "Run shadow tick to initialize",
            "age_s": None,
            "updated_utc": None,
        }

    # 2. 12-Pillar Total System
    ts_hl = ts_suite.get("headline") if isinstance(ts_suite.get("headline"), dict) else {}
    ts_avail = ts_suite.get("available") is True
    ts_cagr = ts_hl.get("max_prop_50v_cagr_pct")
    ts_eng = {
        "id": "total_system_12pillar",
        "label": "12-Pillar Total System",
        "provenance_tier": "OFFLINE_CALIBRATED_12PILLAR_MODEL",
        "status": "MODEL_READY" if ts_avail else (ts_suite.get("status") or "UNAVAILABLE"),
        "tone": "info" if ts_avail else "warn",
        "active": ts_avail,
        "live_order_capable": False,
        "headline": f"+{ts_cagr:.2f}% Max-Prop" if isinstance(ts_cagr, (int, float)) else (ts_suite.get("status") or "Warming"),
        "detail": " · ".join(
            x for x in (
                f"{ts_suite.get('pillar_count')} pillars" if isinstance(ts_suite.get("pillar_count"), int) else None,
                f"{ts_suite.get('crises_survived')}/{ts_suite.get('crises_total')} crises survived (model)"
                if isinstance(ts_suite.get("crises_survived"), int) and isinstance(ts_suite.get("crises_total"), int) else None,
                "offline model",
            ) if x
        ),
        "age_s": None,
        "updated_utc": None,
    }

    # 3. 6-Vector Flashloans & MEV
    fl_sv = fl_suite.get("safety_verifier") if isinstance(fl_suite.get("safety_verifier"), dict) else {}
    fl_avail = fl_suite.get("available") is True
    fl_eng = {
        "id": "flashloan_mev_suite",
        "label": "6-Vector Flashloans & MEV",
        "provenance_tier": "OFFLINE_DRY_RUN_PLAN_ONLY",
        "status": "DRY_RUN_PLAN_ONLY" if fl_avail else "UNAVAILABLE",
        "tone": "info" if fl_avail else "warn",
        "active": fl_avail,
        "live_order_capable": False,
        "headline": (
            f"{fl_suite.get('vectors_count')} vectors · {fl_sv.get('gates_passed')}/{fl_sv.get('gates_total')} gates"
            if fl_avail and all(isinstance(v, int) and not isinstance(v, bool) for v in (fl_suite.get("vectors_count"), fl_sv.get("gates_passed"), fl_sv.get("gates_total")))
            else "not available"
        ),
        "detail": "DRY_RUN_PLAN_ONLY · 0 live broadcasts",
        "age_s": None,
        "updated_utc": None,
    }

    # 4-8. Live Testnet + On-Disk Paper Engines
    tn_runner = "stack_combo"
    try:
        r_txt = base / "state" / "testnet" / "runner.txt"
        if r_txt.is_file():
            val = r_txt.read_text(encoding="utf-8").strip()
            if val and _NAME.match(val):
                tn_runner = val
    except OSError:
        pass
    engines = [
        gm_eng,
        ts_eng,
        fl_eng,
        _from_ext_or_probe(
            "hl_testnet_stack_core",
            f"Live HL Testnet ({tn_runner})",
            "TESTNET_DEMO",
            [base / "state" / "hl_core_exec" / tn_runner / "testnet", base / "state" / "hl_core_exec" / "stack_core" / "testnet", base / "state" / "testnet"],
        ),
        _from_ext_or_probe(
            "hip3_twin_arb",
            "HIP-3 Twin Arb (twin_exec)",
            "LIVE_FORWARD_ON_DISK",
            [base / "state" / "twin_exec"],
        ),
        _from_ext_or_probe(
            "hl_outcomes_0bp",
            "HL Outcomes (0bp)",
            "LIVE_FORWARD_ON_DISK",
            [base / "state" / "outcome_taker"],
        ),
        _from_ext_or_probe(
            "whale_exit",
            "Whale Exit",
            "LIVE_FORWARD_ON_DISK",
            [base / "state" / "whale_exit"],
        ),
        _from_ext_or_probe(
            "crypto_paper_book",
            "Crypto Paper Book",
            "LIVE_FORWARD_ON_DISK",
            [base / "state" / "crypto_book", base / "state" / "fund" / "crypto_book"],
        ),
    ]
    return {
        "active_count": sum(1 for e in engines if e["active"]),
        "total_count": len(engines),
        "engines": engines,
    }


def warm_frontier_v20_suites(root: Optional[Path] = None) -> Dict[str, Any]:
    """Pre-warm deterministic v20 Total-System 12-Pillar & Flashloan/MEV suites once at server boot."""
    base = Path(root) if root is not None else Path(".")
    sum_p = base / "state" / "paper" / "grand_main_stack" / "grand_main_summary.json"
    sum_d: Dict[str, Any] = {}
    if sum_p.is_file():
        try:
            obj = json.loads(sum_p.read_text(encoding="utf-8"), parse_constant=_v20_reject_nonfinite)
            if isinstance(obj, dict) and obj.get("live_order_capable") is False:
                sum_d = obj
        except Exception:
            sum_d = {}
    fl = _build_flashloan_mev_suite(sum_d)
    ts = _load_total_system_12pillar_suite(sum_d, wait_s=None)
    return {"total_system_available": bool(ts.get("available")), "flashloan_available": bool(fl.get("available"))}


def _is_owner_role(role: Any) -> bool:
    """True only for the explicit owner role. Unknown, empty or misspelled roles are treated as viewers (fail closed)."""
    return isinstance(role, str) and role.strip().lower() == "owner"


def _load_grand_main_live_cockpit(
    base: Path,
    role: str = "owner",
    *,
    total_system_wait_s: Optional[float] = None,
    fwd_preloaded: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Read-only loader for Wave 20/21 Grand All-Waves Combined Main Super-Stack + v20 Unified Suites.

    Exposes 4 strictly provenance-separated, strictly RFC-8259-validated modes:
      1. Mode 1 — flagship & hl_only + live incremental forward_paper_book + venue_freshness + unified_engines_status
      2. Mode 2 — full_system_omnibus (82+ sleeves = Real-PC + 16 external infra engines, OFFLINE_FULL_SYSTEM_INFRA_MODEL)
      3. Mode 3 — total_system_12pillar_suite (5 profiles up to MAX_PROP_50V +144.73% + 12 pillars, OFFLINE_CALIBRATED_12PILLAR_MODEL)
      4. Mode 4 — flashloan_mev_suite (6 Flashloan/MEV vectors + 8-Gate Safety Verifier, DRY_RUN_PLAN_ONLY)

    Never fabricates missing state, never reads secrets, never imports live execution engines,
    strictly PAPER_SHADOW_ONLY (live_order_capable=False), and strictly RFC-8259 JSON safe (no NaN / Inf).
    """
    gm_dir = base / "state" / "paper" / "grand_main_stack"
    enabled = (gm_dir / "ENABLED").is_file()
    fwd_p = gm_dir / "forward_shadow_latest.json"
    sum_p = gm_dir / "grand_main_summary.json"
    cfg_p = base / "state" / "mainnet" / "config.json"
    mainnet_armed = (base / "state" / "mainnet" / "ARMED").is_file()
    is_owner = _is_owner_role(role)                # fail closed: only an explicit "owner" sees owner-only fields

    def _reject_nonfinite(tok: str) -> None:
        raise ValueError(f"Non-finite JSON constant: {tok}")

    def _strict_loads(text: str) -> Any:
        return json.loads(text, parse_constant=_reject_nonfinite)

    def _as_dict(v: Any) -> Dict[str, Any]:
        return v if isinstance(v, dict) else {}

    def _fnum(v: Any, nd: int = 4) -> Optional[float]:
        if isinstance(v, bool) or v is None or not isinstance(v, (int, float, str)):
            return None
        try:
            x = float(v)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(x):
            return None
        r = round(x, nd)
        return 0.0 if r == 0.0 else r

    def _fnum_scaled(v: Any, scale: float = 100.0, nd: int = 2, abs_val: bool = False) -> Optional[float]:
        x = _fnum(v, 12)
        if x is None:
            return None
        if abs_val:
            x = abs(x)
        y = x * scale
        if not math.isfinite(y):
            return None
        r = round(y, nd)
        return 0.0 if r == 0.0 else r

    def _pick_fnum(a: Any, b: Any, nd: int = 3) -> Optional[float]:
        va = _fnum(a, nd)
        return va if va is not None else _fnum(b, nd)

    def _inum(v: Any) -> Optional[int]:
        if isinstance(v, bool) or v is None:
            return None
        if isinstance(v, int):
            return v
        if isinstance(v, float):
            return int(v) if (math.isfinite(v) and v.is_integer()) else None
        if isinstance(v, str):
            s = v.strip()
            if re.fullmatch(r"[+-]?\d+", s):
                try:
                    return int(s)
                except ValueError:
                    return None
        return None

    def _sval(v: Any, max_len: int = 128) -> Optional[str]:
        if not isinstance(v, str):
            return None
        s = v.strip()
        return s[:max_len] if s else None

    def _dec_str(v: Any) -> Optional[str]:
        if isinstance(v, bool) or v is None or not isinstance(v, (int, float, str)):
            return None
        if isinstance(v, float) and not math.isfinite(v):
            return None
        raw_s = v.strip() if isinstance(v, str) else str(v)
        if not raw_s or len(raw_s) > 64:
            return None
        try:
            d = Decimal(raw_s)
        except (InvalidOperation, ValueError):
            return None
        if not d.is_finite():
            return None
        if d == 0:
            return "0.00"
        if abs(d.adjusted()) > 30:
            return None
        return format(d, "f")

    def _btrue(v: Any) -> bool:
        return v is True

    hl_active_cap: Optional[float] = None
    if is_owner and cfg_p.is_file():
        try:
            _c = _strict_loads(cfg_p.read_text(encoding="utf-8"))
            if isinstance(_c, dict):
                _cv = _fnum(_c.get("cap_usd"), 2)
                if _cv is not None and _cv > 0:
                    hl_active_cap = _cv
        except Exception:
            hl_active_cap = None

    fwd_raw: Optional[Dict[str, Any]] = None
    if isinstance(fwd_preloaded, dict):
        if (
            fwd_preloaded.get("execution_mode") == "PAPER_SHADOW_ONLY"
            and fwd_preloaded.get("live_order_capable") is False
        ):
            fwd_raw = fwd_preloaded
    elif fwd_p.is_file():
        try:
            obj = _strict_loads(fwd_p.read_text(encoding="utf-8"))
            if (
                isinstance(obj, dict)
                and obj.get("execution_mode") == "PAPER_SHADOW_ONLY"
                and obj.get("live_order_capable") is False
            ):
                fwd_raw = obj
        except Exception:
            fwd_raw = None

    sum_raw: Optional[Dict[str, Any]] = None
    if sum_p.is_file():
        try:
            obj = _strict_loads(sum_p.read_text(encoding="utf-8"))
            if (
                isinstance(obj, dict)
                and obj.get("execution_mode") == "PAPER_SHADOW_ONLY"
                and obj.get("live_order_capable") is False
            ):
                sum_raw = obj
        except Exception:
            sum_raw = None

    fwd_d = _as_dict(fwd_raw)
    sum_d = _as_dict(sum_raw)
    fwd_active = fwd_raw is not None and fwd_d.get("status") == "ACTIVE_FORWARD_SHADOW_TICK"
    sum_present = sum_raw is not None

    fg = _as_dict(sum_d.get("flagship_grand_stack"))
    fg_m = _as_dict(fg.get("metrics"))
    fg_t = _as_dict(fg.get("portfolio_telemetry"))
    fg_a = _as_dict(fg.get("decimal_nav_accounting"))
    hl_only_sum = _as_dict(sum_d.get("hyperliquid_only_flagship"))
    hl_only_m = _as_dict(hl_only_sum.get("metrics"))
    ablation = _as_dict(sum_d.get("wave20_profit_uncapping_ablation"))
    hygiene = _as_dict(sum_d.get("sleeve_hygiene_summary"))
    stat_val = _as_dict(sum_d.get("statistical_validation"))
    pwf = _as_dict(stat_val.get("purged_walk_forward_oos"))
    lookahead_d = _as_dict(stat_val.get("lookahead_invariance"))
    dr = _as_dict(sum_d.get("date_range"))

    fwd_sep = _as_dict(fwd_d.get("all_exchanges_separate_snapshot"))
    fwd_hl = _as_dict(fwd_d.get("hl_only_snapshot"))
    fwd_lv = _as_dict(fwd_d.get("ledger_verification"))

    # Live active target weights (prefer forward shadow tick; fall back cleanly to verified real-PC summary)
    sep_weights_src = fwd_sep.get("target_weights") if isinstance(fwd_sep.get("target_weights"), dict) else fg_t.get("latest_scaled_weights")
    sep_weights_list: List[Dict[str, Any]] = []
    if isinstance(sep_weights_src, dict):
        parsed_sep = []
        for sid, wv in sep_weights_src.items():
            wn = _fnum(wv, 6)
            sid_s = _sval(sid, 96)
            notional = _fnum_scaled(wn, 100_000.0, 2) if (wn is not None and abs(wn) <= 1e6) else None
            if sid_s is not None and wn is not None and notional is not None and abs(wn) > 1e-9:
                parsed_sep.append((sid_s, wn, notional))
        for sid_s, wn, notional in sorted(parsed_sep, key=lambda kv: (-abs(kv[1]), kv[0])):
            sep_weights_list.append({
                "sleeve_id": sid_s,
                "weight": wn,
                "notional_per_100k_usd": notional,
            })

    hl_weights_src = fwd_hl.get("target_weights") if isinstance(fwd_hl.get("target_weights"), dict) else {}
    hl_weights_list: List[Dict[str, Any]] = []
    if isinstance(hl_weights_src, dict):
        parsed_hl = []
        for sid, wv in hl_weights_src.items():
            wn = _fnum(wv, 6)
            sid_s = _sval(sid, 96)
            notional = _fnum_scaled(wn, 100_000.0, 2) if (wn is not None and abs(wn) <= 1e6) else None
            if sid_s is not None and wn is not None and notional is not None and abs(wn) > 1e-9:
                parsed_hl.append((sid_s, wn, notional))
        for sid_s, wn, notional in sorted(parsed_hl, key=lambda kv: (-abs(kv[1]), kv[0])):
            hl_weights_list.append({
                "sleeve_id": sid_s,
                "weight": wn,
                "notional_per_100k_usd": notional,
            })

    # Live 6-venue collateral split (strictly PAPER_SHADOW_ONLY; never conflate with live mainnet)
    if is_owner:
        if mainnet_armed:
            hl_exec_status = (
                f"PAPER_SHADOW_ONLY (HL mainnet ARMED · ${hl_active_cap:,.0f} cap)"
                if hl_active_cap is not None
                else "PAPER_SHADOW_ONLY (HL mainnet ARMED)"
            )
            hip3_exec_status = "PAPER_SHADOW_ONLY (HL unified · mainnet ARMED)"
        else:
            hl_exec_status = (
                f"PAPER_SHADOW_ONLY (HL live gated on ARMED · ${hl_active_cap:,.0f} cap)"
                if hl_active_cap is not None
                else "PAPER_SHADOW_ONLY (HL live path gated on ARMED)"
            )
            hip3_exec_status = "PAPER_SHADOW_ONLY (HL unified path gated on ARMED)"
    else:
        hl_exec_status = "PAPER_SHADOW_ONLY (HL live path gated on ARMED)"
        hip3_exec_status = "PAPER_SHADOW_ONLY (HL unified path gated on ARMED)"

    col_src = fwd_sep.get("venue_collateral_shares") if isinstance(fwd_sep.get("venue_collateral_shares"), dict) else fg_t.get("latest_venue_collateral_shares")
    venue_meta = {
        "ic_markets_mt5": ("IC Markets MT5 (Gold / Macro / FX)", "PAPER_SHADOW_ONLY"),
        "hyperliquid_perp": ("Hyperliquid Mainnet Perp", hl_exec_status),
        "binance_cex": ("Binance USD-M Futures", "PAPER_SHADOW_ONLY"),
        "okx_bybit_cex": ("OKX / Bybit CEX", "PAPER_SHADOW_ONLY"),
        "hip3_builder": ("HIP-3 Builder (xyz:)", hip3_exec_status),
        "deribit_defi_pred": ("Deribit / DeFi / Pred", "PAPER_SHADOW_ONLY"),
    }
    venue_split_100k: List[Dict[str, Any]] = []
    if isinstance(col_src, dict):
        parsed_col = []
        for vid, sv in col_src.items():
            sn = _fnum(sv, 6)
            vid_s = _sval(vid, 64)
            if vid_s is not None and sn is not None and abs(sn) <= 1e6:
                sh_pct = _fnum_scaled(sn, 100.0, 2)
                usd_100k = _fnum_scaled(sn, 100_000.0, 2)
                if sh_pct is not None and usd_100k is not None:
                    parsed_col.append((vid_s, sn, sh_pct, usd_100k))
        for vid_s, _sn, sh_pct, usd_100k in sorted(parsed_col, key=lambda kv: (-kv[1], kv[0])):
            lbl, st = venue_meta.get(vid_s, (vid_s, "PAPER_SHADOW_ONLY"))
            venue_split_100k.append({
                "venue_id": vid_s,
                "label": lbl,
                "share_pct": sh_pct,
                "usd_at_100k": usd_100k,
                "execution_status": st,
            })

    exact_cons = (
        _btrue(fwd_sep.get("exact_conservation"))
        if "exact_conservation" in fwd_sep
        else _btrue(fg_a.get("exact_conservation_passed"))
    )
    head_sha = _sval(fwd_lv.get("head_sha256"), 64)
    total_sleeves_val = _inum(hygiene.get("total_sleeves"))
    if total_sleeves_val is None:
        total_sleeves_val = _inum(sum_d.get("total_sleeves_loaded"))

    # ---------------------------------------------------------------- v19.0.0 real on-disk pass-through
    # Every value below is copied from grand_main_summary.json only after strict validation; absent or
    # malformed inputs yield None / [] / {} (honest empty state), never a synthesized default.
    _F_LIM = 1e12

    def _fb(v: Any, nd: int = 4, lim: float = _F_LIM) -> Optional[float]:
        x = _fnum(v, nd)
        return x if (x is not None and abs(x) <= lim) else None

    def _dec_nonneg(v: Any) -> Optional[str]:
        s = _dec_str(v)
        if s is None:
            return None
        try:
            return s if Decimal(s) >= 0 else None
        except (InvalidOperation, ValueError):
            return None

    _date_re = re.compile(r"\d{4}-\d{2}-\d{2}([T ][0-9:.]+Z?)?")

    eq_tail_out: List[Dict[str, Any]] = []
    eq_raw = fg.get("equity_curve_tail")
    if isinstance(eq_raw, list):
        last_date: Optional[str] = None
        for pt in eq_raw[-2000:]:
            if not isinstance(pt, dict):
                continue
            d_s = _sval(pt.get("date"), 32)
            nav_s = _dec_nonneg(pt.get("nav_usd"))
            if d_s is None or nav_s is None or not _date_re.fullmatch(d_s):
                continue
            if last_date is not None and d_s <= last_date:
                continue  # non-monotonic timestamps are dropped (fail-closed timestamp hygiene)
            last_date = d_s
            eq_tail_out.append({"date": d_s, "nav_usd": nav_s})
        eq_tail_out = eq_tail_out[-180:]

    pillars_out: List[Dict[str, Any]] = []
    pil_raw = fg.get("pillars")
    pil_items: List[Any] = []
    if isinstance(pil_raw, dict):
        pil_items = [(k, v) for k, v in pil_raw.items()]
    elif isinstance(pil_raw, list):
        pil_items = [(None, v) for v in pil_raw]
    for key, pv in pil_items[:64]:
        if not isinstance(pv, dict):
            continue
        pid = _sval(pv.get("pillar_id"), 64) or _sval(pv.get("pillar"), 64) or _sval(key, 64)
        if pid is None:
            continue
        pnl_src = pv.get("pnl_usd") if pv.get("pnl_usd") is not None else pv.get("pnl_contribution_usd")
        ws_src = pv.get("weight_share") if pv.get("weight_share") is not None else pv.get("avg_weight")
        pillars_out.append({
            "pillar_id": pid,
            "pnl_usd": _dec_str(pnl_src),
            "weight_share": _fb(ws_src, 4, 1e3),
            "sleeve_count": _inum(pv.get("sleeve_count")),
        })
    pillars_out.sort(key=lambda r: r["pillar_id"])

    waterfall_keys = (
        "starting_nav_usd", "alpha_pnl_usd", "idle_yield_pnl_usd", "put_payoff_usd", "put_spend_usd",
        "rebal_cost_usd", "financing_cost_usd", "transfer_cost_usd", "insolvency_writeoff_usd",
        "net_pnl_usd", "ending_nav_usd", "conservation_residual_usd",
    )
    waterfall_out: Dict[str, Any] = {}
    if fg_a:
        waterfall_out = {k: _dec_str(fg_a.get(k)) for k in waterfall_keys}
        waterfall_out["exact_conservation_passed"] = _btrue(fg_a.get("exact_conservation_passed"))
        waterfall_out["rounding_mode"] = _sval(fg_a.get("rounding_mode"), 32)

    ladder_out: List[Dict[str, Any]] = []
    ladder_raw = sum_d.get("cost_stress_ladder")
    if isinstance(ladder_raw, list):
        for row in ladder_raw[:16]:
            if not isinstance(row, dict):
                continue
            mult = _fb(row.get("cost_mult") if row.get("cost_mult") is not None else row.get("multiplier"), 2, 100.0)
            if mult is None or mult <= 0:
                continue
            dd_src = row.get("max_drawdown_pct") if row.get("max_drawdown_pct") is not None else row.get("max_dd_pct")
            dd_v = _fb(dd_src, 2, 1e4)
            ladder_out.append({
                "multiplier": mult,
                "cagr_pct": _fb(row.get("cagr_pct"), 2, 1e6),
                "sharpe": _fb(row.get("sharpe"), 2, 1e3),
                "max_dd_pct": abs(dd_v) if dd_v is not None else None,
                "ending_nav_usd": _dec_str(row.get("ending_nav_usd")),
                "passes_positive_return": _btrue(row.get("passes_positive_return")),
            })
        ladder_out.sort(key=lambda r: r["multiplier"])

    cap_src = _as_dict(_as_dict(sum_d.get("aum_capacity_by_venue_mode")).get("ALL_EXCHANGES_SEPARATE_MARGIN"))
    aum_out: Dict[str, Any] = {}
    if cap_src:
        tiers_out: List[Dict[str, Any]] = []
        tiers_raw = cap_src.get("tiers")
        if isinstance(tiers_raw, list):
            for t in tiers_raw[:16]:
                if not isinstance(t, dict):
                    continue
                aum_v = _fb(t.get("aum_usd"), 2, 1e13)
                if aum_v is None or aum_v <= 0:
                    continue
                tiers_out.append({
                    "aum_usd": aum_v,
                    "pov_pct": _fb(t.get("pov_pct"), 4, 1e6),
                    "annual_impact_pct": _fb(t.get("annual_impact_pct"), 3, 1e6),
                    "net_ann_return_pct": _fb(t.get("net_ann_return_pct"), 2, 1e6),
                    "net_sharpe": _fb(t.get("net_sharpe"), 3, 1e3),
                    "est_annual_profit_usd": _fb(t.get("est_annual_profit_usd"), 2, 1e13),
                })
        aum_out = {
            "venue_mode": "ALL_EXCHANGES_SEPARATE_MARGIN",
            "breakeven_aum_sr1_usd": _fb(cap_src.get("breakeven_aum_sr1_usd"), 2, 1e15),
            "optimal_profit_aum_usd": _fb(cap_src.get("optimal_profit_aum_usd"), 2, 1e15),
            "zero_alpha_aum_usd": _fb(cap_src.get("zero_alpha_aum_usd"), 2, 1e15),
            "tiers": tiers_out,
        }

    crisis_raw = sum_d.get("seven_crisis_stress")
    if crisis_raw is None:
        crisis_raw = fg.get("seven_crisis_stress")
    crisis_out: Dict[str, Any] = {}
    crisis_rows_raw: Any = None
    crisis_d: Dict[str, Any] = {}
    if isinstance(crisis_raw, dict):
        crisis_d = crisis_raw
        crisis_rows_raw = crisis_raw.get("crises")
    elif isinstance(crisis_raw, list):
        crisis_rows_raw = crisis_raw
    if crisis_d or isinstance(crisis_rows_raw, list):
        rows_out: List[Dict[str, Any]] = []
        for c in (crisis_rows_raw if isinstance(crisis_rows_raw, list) else [])[:16]:
            if not isinstance(c, dict):
                continue
            cid = _sval(c.get("crisis_id"), 64)
            if cid is None:
                continue
            rows_out.append({
                "crisis_id": cid,
                "label": _sval(c.get("label"), 96),
                "window": _sval(c.get("window"), 32),
                "evaluation_mode": _sval(c.get("evaluation_mode"), 48),
                "est_loss_pct": _fb(c.get("est_loss_pct"), 2, 1e4),
                "insolvency_breach": _btrue(c.get("insolvency_breach")),
            })
        crisis_out = {
            "crises_covered": _inum(crisis_d.get("crises_covered")) if crisis_d else len(rows_out),
            "all_seven_covered": _btrue(crisis_d.get("all_seven_covered")) if crisis_d else len(rows_out) == 7,
            "insolvencies_ge_50pct": _inum(crisis_d.get("insolvencies_ge_50pct")) if crisis_d else sum(1 for r in rows_out if r["insolvency_breach"]),
            "worst_crisis_loss_pct": _fb(crisis_d.get("worst_crisis_loss_pct"), 2, 1e4) if crisis_d else max(
                (r["est_loss_pct"] for r in rows_out if r["est_loss_pct"] is not None), default=None
            ),
            "crises": rows_out,
        }

    sleeves_out: List[Dict[str, Any]] = []
    sl_raw = fg.get("sleeves")
    sl_items: List[Any] = []
    if isinstance(sl_raw, dict):
        sl_items = list(sl_raw.items())
    elif isinstance(sl_raw, list):
        sl_items = [(None, v) for v in sl_raw]
    for key, sv in sl_items[:2000]:
        if not isinstance(sv, dict):
            continue
        sid = _sval(sv.get("sleeve_id"), 96) or _sval(sv.get("id"), 96) or _sval(key, 96)
        if sid is None:
            continue
        w_src = sv.get("latest_scaled_weight") if sv.get("latest_scaled_weight") is not None else sv.get("weight")
        pnl_src = sv.get("pnl_contribution_usd") if sv.get("pnl_contribution_usd") is not None else sv.get("pnl_usd")
        sh_src = sv.get("standalone_sharpe") if sv.get("standalone_sharpe") is not None else sv.get("sharpe")
        sleeves_out.append({
            "sleeve_id": sid,
            "bucket": _sval(sv.get("pillar"), 64) or _sval(sv.get("bucket"), 64),
            "status": _sval(sv.get("pruning_status"), 48) or _sval(sv.get("status"), 48),
            "pnl_usd": _dec_str(pnl_src),
            "sharpe": _fb(sh_src, 2, 1e3),
            "weight": _fb(w_src, 4, 1e3),
        })

    def _sleeve_sort_key(r: Dict[str, Any]) -> Any:
        try:
            pnl_v = float(Decimal(r["pnl_usd"])) if r["pnl_usd"] is not None else 0.0
        except (InvalidOperation, ValueError, OverflowError):
            pnl_v = 0.0
        return (-abs(r["weight"] or 0.0), -pnl_v, r["sleeve_id"])

    sleeves_out.sort(key=_sleeve_sort_key)
    sleeves_out = sleeves_out[:100]

    oos_cagr_pct_val = _fb(pwf.get("oos_cagr_pct"), 2, 1e6)
    if oos_cagr_pct_val is None:
        oos_cagr_pct_val = _fnum_scaled(pwf.get("oos_cagr"), 100.0, 2)
    days_src = dr.get("sim_days") if dr.get("sim_days") is not None else dr.get("days")

    # ---------------------------------------------------------------- v20.0.0 4-Mode Unified Provenance-Separated Suites
    # Perform fast local imports & owner/paper JSON reads BEFORE triggering async background warmers
    # so cold /api/cockpit never contends with scipy.optimize import locks or pure-Python Jacobi GIL loops.
    global _MOD_IMSN, _MOD_PG, _MOD_EROI
    if _MOD_IMSN is None:
        from apex.fund import independent_multi_stack_netter as _imsn
        _MOD_IMSN = _imsn
    if _MOD_PG is None:
        try:
            from apex.fund import pod_governance as _pg
            _MOD_PG = _pg
        except Exception:
            _MOD_PG = False
    if _MOD_EROI is None:
        try:
            from apex.fund import execution_roi_monitor as _eroi
            _MOD_EROI = _eroi
        except Exception:
            _MOD_EROI = False

    full_omnibus = _parse_full_system_omnibus(sum_d)
    forward_paper_book = _parse_forward_paper_book(base, fwd_d, sum_d)
    venue_freshness = _parse_venue_freshness(fwd_d, sum_d)

    hl_only_dd_pct = _fnum_scaled(hl_only_m.get("max_drawdown"), 100.0, 2, abs_val=True)
    flagship_mode1 = {
        "provenance_tier": "LIVE_FORWARD_ON_DISK_SHADOW" if fwd_active else ("REAL_PC_DATA_ONLY" if sum_present else "NOT_INITIALIZED"),
        "execution_mode": "PAPER_SHADOW_ONLY",
        "live_order_capable": False,
        "real_historical_market_data": _btrue(sum_d.get("real_historical_market_data")),
        "cagr_pct": _fnum_scaled(fg_m.get("cagr"), 100.0, 2),
        "sharpe": _fnum(fg_m.get("sharpe"), 2),
        "max_dd_pct": _fnum_scaled(fg_m.get("max_drawdown"), 100.0, 2, abs_val=True),
        "avg_enb": _fnum(fg_t.get("avg_enb"), 2),
        "ending_nav_usd": _dec_str(fwd_sep.get("ending_nav_usd")) or _dec_str(fg_a.get("ending_nav_usd")),
        "oos_cagr_pct": oos_cagr_pct_val,
        "oos_sharpe": _fnum(pwf.get("oos_sharpe"), 2),
        "dsr_320": _fnum(fg_m.get("dsr_320"), 4),
        "cscv_pbo": _fnum(_as_dict(stat_val.get("cscv_pbo")).get("pbo"), 4),
        "lookahead_passed": _btrue(lookahead_d.get("passed")),
        "gross_leverage": _pick_fnum(fwd_sep.get("gross_leverage"), fg_t.get("avg_gross_leverage"), 3),
        "regime": _sval(fwd_sep.get("regime"), 64) or _sval(fg_t.get("latest_regime"), 64),
        "latest_bar_date": _sval(fwd_d.get("latest_bar_date"), 32) or _sval(dr.get("end"), 32),
        "active_sleeves_count": len(sep_weights_list),
    }
    hl_only_mode1 = {
        "provenance_tier": "LIVE_FORWARD_ON_DISK_SHADOW" if fwd_active else ("REAL_PC_DATA_ONLY" if sum_present else "NOT_INITIALIZED"),
        "execution_mode": "PAPER_SHADOW_ONLY",
        "live_order_capable": False,
        "real_historical_market_data": _btrue(sum_d.get("real_historical_market_data")),
        "cagr_pct": _fnum_scaled(hl_only_m.get("cagr"), 100.0, 2),
        "sharpe": _fnum(hl_only_m.get("sharpe"), 2),
        "max_dd_pct": hl_only_dd_pct,
        "eligible_sleeves": _inum(hl_only_sum.get("eligible_sleeves")),
        "ending_nav_usd": _dec_str(fwd_hl.get("ending_nav_usd")) or _dec_str(_as_dict(hl_only_sum.get("decimal_nav_accounting")).get("ending_nav_usd")),
        "gross_leverage": _fnum(fwd_hl.get("gross_leverage"), 3),
        "active_sleeves_count": len(hl_weights_list),
        "target_sleeves": hl_weights_list[:8],
    }

    multi_venue_router: Dict[str, Any] = {"available": False, "live_order_capable": False}
    mvr_p = base / "state" / "paper" / "multi_venue_router" / "latest_plan.json"
    if mvr_p.is_file():
        try:
            _mv = _strict_loads(mvr_p.read_text(encoding="utf-8"))
            if isinstance(_mv, dict) and _mv.get("live_order_capable") is False:
                multi_venue_router = {**_mv, "available": True}
        except Exception:
            multi_venue_router = {"available": False, "live_order_capable": False}

    master_all_stacks: Dict[str, Any] = {"available": False, "live_order_capable": False}
    mas_p = base / "state" / "paper" / "master_all_stacks" / "latest.json"
    if mas_p.is_file():
        try:
            _ms = _strict_loads(mas_p.read_text(encoding="utf-8"))
            if isinstance(_ms, dict) and _ms.get("live_order_capable") is False:
                master_all_stacks = {**_ms, "available": True}
                if not is_owner:
                    if isinstance(master_all_stacks.get("ambition_tiers"), list):
                        master_all_stacks["ambition_tiers"] = [
                            t for t in master_all_stacks["ambition_tiers"]
                            if isinstance(t, dict) and t.get("audience") != "INTERNAL_OWNER_ONLY"
                        ]
                    for _ok in ("repo_strategy_census", "prop_lab_tickets_count", "prop_lab_venues_active", "prop_lab_planned_notional_usd", "prop_lab_plan_sha16"):
                        master_all_stacks.pop(_ok, None)
        except Exception:
            master_all_stacks = {"available": False, "live_order_capable": False}

    live_edge_book: Dict[str, Any] = {"available": False, "live_order_capable": False}
    leb_p = base / "state" / "paper" / "live_edge_book" / "book_state.json"
    if leb_p.is_file():
        try:
            _lb = _strict_loads(leb_p.read_text(encoding="utf-8"))
            if isinstance(_lb, dict) and _lb.get("live_order_capable") is False:
                live_edge_book = {**_lb, "available": True}
        except Exception:
            live_edge_book = {"available": False, "live_order_capable": False}

    onchain_mev: Dict[str, Any] = {"available": False, "live_order_capable": False}
    if is_owner:
        mev_p = base / "state" / "paper" / "onchain_mev" / "latest.json"
        if mev_p.is_file():
            try:
                _mv = _strict_loads(mev_p.read_text(encoding="utf-8"))
                if isinstance(_mv, dict) and _mv.get("live_order_capable") is False:
                    onchain_mev = {**_mv, "available": True}
            except Exception:
                onchain_mev = {"available": False, "live_order_capable": False}

    bubblemap_alpha: Dict[str, Any] = {"available": False, "live_order_capable": False}
    if is_owner:
        bm_p = base / "state" / "paper" / "bubblemap_alpha" / "latest.json"
        if bm_p.is_file():
            try:
                _bm = _strict_loads(bm_p.read_text(encoding="utf-8"))
                if isinstance(_bm, dict) and _bm.get("live_order_capable") is False:
                    bubblemap_alpha = {**_bm, "available": True}
            except Exception:
                bubblemap_alpha = {"available": False, "live_order_capable": False}

    wave25_extraction: Dict[str, Any] = {"available": False, "live_order_capable": False}
    if is_owner:
        _w25: Dict[str, Any] = {"available": False, "live_order_capable": False}
        for _key, _rel in (
            ("hyperlend_keeper", ("state", "paper", "hyperlend_keeper", "latest.json")),
            ("xarb_engine", ("state", "paper", "xarb_engine", "latest.json")),
            ("solana_jito", ("state", "paper", "solana_jito_extractor", "latest.json")),
        ):
            _fp = base.joinpath(*_rel)
            if _fp.is_file():
                try:
                    _d = _strict_loads(_fp.read_text(encoding="utf-8"))
                    if isinstance(_d, dict) and _d.get("live_order_capable") is False:
                        _w25[_key] = _enrich_hyperlend_keeper_payload(_d) if _key == "hyperlend_keeper" else _d
                        _w25["available"] = True
                except Exception:
                    pass
        wave25_extraction = _w25

    max_profit_blueprint: Dict[str, Any] = {"available": False, "live_order_capable": False}
    if is_owner:
        mpb_p = base / "state" / "paper" / "max_profit_blueprint" / "latest.json"
        if mpb_p.is_file():
            try:
                _mpb = _strict_loads(mpb_p.read_text(encoding="utf-8"))
                if isinstance(_mpb, dict) and _mpb.get("live_order_capable") is False:
                    max_profit_blueprint = _enrich_max_profit_blueprint({**_mpb, "available": True}, base)
            except Exception:
                max_profit_blueprint = {"available": False, "live_order_capable": False}

    live_launch_hub: Optional[Dict[str, Any]] = None
    if is_owner:
        live_launch_hub = _load_live_launch_hub(
            base,
            mainnet_armed=mainnet_armed,
            hl_active_cap=hl_active_cap,
            wave25_extraction=wave25_extraction,
            bubblemap_alpha=bubblemap_alpha,
            live_edge_book=live_edge_book,
            max_profit_blueprint=max_profit_blueprint,
        )

    # Trigger suite loaders last (after all fast imports & disk reads) so background warmers never stall request imports
    total_system_suite = _load_total_system_12pillar_suite(sum_d, wait_s=total_system_wait_s)
    flashloan_suite = _build_flashloan_mev_suite(sum_d, direct=total_system_wait_s is None)
    unified_engines_status = _build_unified_engines_status(
        base,
        fwd_d,
        sum_d,
        forward_paper_book,
        total_system_suite,
        flashloan_suite,
        fwd_active=fwd_active,
        sum_present=sum_present,
        enabled=enabled,
    )

    # ---------------------------------------------------------------- v21.0.0 Wave 22 Independent Multi-Stack & Pre-Execution Netting
    independent_multi_stack = _MOD_IMSN.build_independent_multi_stack_payload(
        summary_data=sum_d,
        forward_data=fwd_d,
        flashloan_suite=flashloan_suite,
        live=False,
    )
    try:
        if _MOD_PG:
            pod_ctrls = _MOD_PG.load_pod_controls(state_dir)
            independent_multi_stack = _MOD_PG.apply_pod_controls_to_payload(independent_multi_stack, pod_ctrls)
        else:
            pod_ctrls = {"pods": {}, "halted_pods": [], "halted_count": 0}
    except Exception:
        pod_ctrls = {"pods": {}, "halted_pods": [], "halted_count": 0}

    execution_roi_monitor: Dict[str, Any] = {"available": False, "live_order_capable": False}
    try:
        if _MOD_EROI:
            execution_roi_monitor = _MOD_EROI.build_execution_roi_monitor(
                base,
                independent_multi_stack=independent_multi_stack,
                mainnet_armed=mainnet_armed,
            )
            execution_roi_monitor["available"] = True
    except Exception:
        execution_roi_monitor = {"available": False, "live_order_capable": False}

    internal_prop_lab: Optional[Dict[str, Any]] = None
    if is_owner:
        prop_router: Dict[str, Any] = {"available": False, "live_order_capable": False}
        pr_p = base / "state" / "paper" / "multi_venue_router" / "prop_unchained_plan.json"
        if pr_p.is_file():
            try:
                _pr = _strict_loads(pr_p.read_text(encoding="utf-8"))
                if isinstance(_pr, dict) and _pr.get("live_order_capable") is False:
                    prop_router = {**_pr, "available": True}
            except Exception:
                prop_router = {"available": False, "live_order_capable": False}
        internal_prop_lab = {
            "available": bool(prop_router.get("available") or master_all_stacks.get("available")),
            "audience": "INTERNAL_OWNER_ONLY",
            "execution_mode": "PAPER_SHADOW_ONLY",
            "live_order_capable": False,
            "gate_profile": str((independent_multi_stack.get("pod_controls") or {}).get("gate_profile") or master_all_stacks.get("gate_profile") or "prop_unchained"),
            "prop_router_plan": prop_router,
            "live_edge_book": live_edge_book,
            "onchain_mev": onchain_mev,
            "bubblemap_alpha": bubblemap_alpha,
            "wave25_extraction": wave25_extraction,
            "max_profit_blueprint": max_profit_blueprint,
            "repo_strategy_census": master_all_stacks.get("repo_strategy_census") if isinstance(master_all_stacks.get("repo_strategy_census"), dict) else {},
        }

    live_edge_scanner: Dict[str, Any] = {"available": False, "live_order_capable": False}
    edge_p = base / "state" / "paper" / "edge_scanner" / "latest.json"
    if edge_p.is_file():
        try:
            _es = _strict_loads(edge_p.read_text(encoding="utf-8"))
            if isinstance(_es, dict) and _es.get("live_order_capable") is False:
                live_edge_scanner = {
                    "available": True,
                    "live_order_capable": False,
                    "as_of_utc": _sval(_es.get("as_of_utc"), 64),
                    "total_live_signals": _inum(_es.get("total_live_signals")) or 0,
                    "sources_ok": _es.get("sources_ok") if isinstance(_es.get("sources_ok"), dict) else {},
                    "counts": _es.get("counts") if isinstance(_es.get("counts"), dict) else {},
                    "hyperevm_rpc": _es.get("hyperevm_rpc") if isinstance(_es.get("hyperevm_rpc"), dict) else {},
                    "hyperliquid_funding_opps": (_es.get("hyperliquid_funding_opps") or [])[:8],
                    "hyperliquid_oracle_dislocations": (_es.get("hyperliquid_oracle_dislocations") or [])[:8],
                    "hyperliquid_spot_perp_basis": (_es.get("hyperliquid_spot_perp_basis") or [])[:8],
                    "cross_venue_funding_spreads": (_es.get("cross_venue_funding_spreads") or [])[:8],
                    "solana_dex_arbs": (_es.get("solana_dex_arbs") or [])[:8],
                    "polymarket_dutch_book": (_es.get("polymarket_dutch_book") or [])[:6],
                    "polymarket_catalysts": (_es.get("polymarket_catalysts") or [])[:6],
                }
        except Exception:
            live_edge_scanner = {"available": False, "live_order_capable": False}

    out: Dict[str, Any] = {
        "execution_mode": "PAPER_SHADOW_ONLY",
        "live_order_capable": False,
        "fee_schedule_verified": False,
        "provenance_tier": "LIVE_FORWARD_ON_DISK_SHADOW" if fwd_active else ("OFFLINE_CERTIFICATION_PREVIEW" if sum_present else "NOT_INITIALIZED"),
        "enabled": enabled,
        "forward_active": fwd_active,
        "summary_present": sum_present,
        "mainnet_armed": mainnet_armed,
        "state_dir": "state/paper/grand_main_stack",
        "engine_version": _sval(sum_d.get("engine_version")) or _sval(fwd_d.get("engine_version")),
        "forward_tick": {
            "status": _sval(fwd_d.get("status")) or ("ENABLED_AWAITING_TICK" if enabled else "DISABLED_OFF_BY_DEFAULT"),
            "as_of_utc": _sval(fwd_d.get("as_of_utc"), 64),
            "latest_bar_date": _sval(fwd_d.get("latest_bar_date"), 32) or _sval(dr.get("end"), 32),
            "regime": _sval(fwd_sep.get("regime"), 64) or _sval(fg_t.get("latest_regime"), 64),
            "all_exchanges_gross": _pick_fnum(fwd_sep.get("gross_leverage"), fg_t.get("avg_gross_leverage"), 3),
            "all_exchanges_nav_usd": _dec_str(fwd_sep.get("ending_nav_usd")) or _dec_str(fg_a.get("ending_nav_usd")),
            "all_exchanges_active_sleeves": len(sep_weights_list),
            "hl_only_gross": _fnum(fwd_hl.get("gross_leverage"), 3),
            "hl_only_nav_usd": _dec_str(fwd_hl.get("ending_nav_usd")),
            "hl_only_active_sleeves": len(hl_weights_list),
            "exact_conservation": exact_cons,
            "ledger_valid": _btrue(fwd_lv.get("valid")),
            "ledger_entries": _inum(fwd_lv.get("entries")),
            "ledger_head_sha16": head_sha[:16] if head_sha is not None else None,
        },
        "verified_study": {
            "real_historical_market_data": _btrue(sum_d.get("real_historical_market_data")),
            "total_sleeves_loaded": _inum(sum_d.get("total_sleeves_loaded")),
            "date_start": _sval(dr.get("start"), 32),
            "date_end": _sval(dr.get("end"), 32),
            "days": _inum(days_src),
            "cagr_pct": _fnum_scaled(fg_m.get("cagr"), 100.0, 2),
            "sharpe": _fnum(fg_m.get("sharpe"), 2),
            "max_dd_pct": _fnum_scaled(fg_m.get("max_drawdown"), 100.0, 2, abs_val=True),
            "avg_enb": _fnum(fg_t.get("avg_enb"), 2),
            "ending_nav_usd": _dec_str(fg_a.get("ending_nav_usd")),
            "conservation_residual_usd": _dec_str(fg_a.get("conservation_residual_usd")),
            "oos_cagr_pct": oos_cagr_pct_val,
            "oos_sharpe": _fnum(pwf.get("oos_sharpe"), 2),
            "dsr_320": _fnum(fg_m.get("dsr_320"), 4),
            "cscv_pbo": _fnum(_as_dict(stat_val.get("cscv_pbo")).get("pbo"), 4),
            "w20_cagr_delta_pp": _fnum(ablation.get("cagr_delta_pct_pts"), 2),
            "w20_nav_delta_usd": _dec_str(ablation.get("ending_nav_delta_usd")),
            "hl_only_cagr_pct": _fnum_scaled(hl_only_m.get("cagr"), 100.0, 2),
            "hl_only_sharpe": _fnum(hl_only_m.get("sharpe"), 2),
            "hl_only_eligible_sleeves": _inum(hl_only_sum.get("eligible_sleeves")),
            "lookahead_passed": _btrue(lookahead_d.get("passed")),
        },
        "sleeve_hygiene": {
            "total_sleeves": total_sleeves_val,
            "active_diamonds": _inum(hygiene.get("active_diamonds")),
            "active_diversifiers": _inum(hygiene.get("active_diversifiers")),
            "causally_quarantined_bleeders": _inum(hygiene.get("causally_quarantined_bleeders")),
            "inactive_insufficient_data": _inum(hygiene.get("inactive_insufficient_data")),
            "causally_standby_marginal": _inum(hygiene.get("causally_standby_marginal")),
        },
        "live_target_sleeves": sep_weights_list[:12],
        "hl_only_target_sleeves": hl_weights_list[:8],
        "venue_split_100k": venue_split_100k,
        "equity_curve_tail": eq_tail_out,
        "pillars": pillars_out,
        "accounting_waterfall": waterfall_out,
        "cost_stress_ladder": ladder_out,
        "aum_capacity": aum_out,
        "seven_crisis_stress": crisis_out,
        "sleeves_catalog": sleeves_out,
        "flagship": flagship_mode1,
        "hl_only": hl_only_mode1,
        "forward_paper_book": forward_paper_book,
        "venue_freshness": venue_freshness,
        "unified_engines_status": unified_engines_status,
        "full_system_omnibus": full_omnibus,
        "total_system_12pillar_suite": total_system_suite,
        "flashloan_mev_suite": flashloan_suite,
        "independent_multi_stack": independent_multi_stack,
        "live_edge_scanner": live_edge_scanner,
        "execution_roi_monitor": execution_roi_monitor,
        "multi_venue_router": multi_venue_router,
        "master_all_stacks": master_all_stacks,
    }
    if is_owner and hl_active_cap is not None:
        out["owner_mainnet_cap_usd"] = hl_active_cap
    if is_owner and internal_prop_lab is not None:
        out["internal_prop_lab"] = internal_prop_lab
    if is_owner:
        out["live_edge_book"] = live_edge_book
        out["onchain_mev"] = onchain_mev
        out["bubblemap_alpha"] = bubblemap_alpha
        out["wave25_extraction"] = wave25_extraction
        out["max_profit_blueprint"] = max_profit_blueprint
        if live_launch_hub is not None:
            out["live_launch_hub"] = live_launch_hub
    if not is_owner:
        out = _mask(out)
    json.dumps(out, allow_nan=False)
    return out


def _lh_strict_loads(text: str) -> Any:
    def _reject_const(c: str) -> Any:
        raise ValueError(f"non-finite JSON constant: {c}")
    return json.loads(text, parse_constant=_reject_const)


def _lh_sval(v: Any, max_len: int = 128) -> Optional[str]:
    if v is None:
        return None
    s = str(v).strip()
    return s[:max_len] if s else None


def _lh_fnum(v: Any, digits: int = 2) -> Optional[float]:
    if isinstance(v, bool) or v is None:
        return None
    try:
        x = float(v)
    except Exception:
        return None
    if not math.isfinite(x):
        return None
    r = round(x, digits)
    return 0.0 if r == 0.0 else r


def _lh_inum(v: Any) -> Optional[int]:
    if isinstance(v, bool) or v is None:
        return None
    try:
        x = float(v)
    except Exception:
        return None
    if not math.isfinite(x):
        return None
    return int(round(x))


def _read_jsonl_tail(path: Path, max_lines: int = 120) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except Exception:
        return []
    out: List[Dict[str, Any]] = []
    for ln in lines[-max_lines:]:
        ln = ln.strip()
        if not ln:
            continue
        try:
            obj = _lh_strict_loads(ln)
            if isinstance(obj, dict):
                out.append(obj)
        except Exception:
            continue
    return out


MEV_MEASURED_MIN_HOURS = 24.0     # no yearly figure from less than a day of clean scan coverage
MEV_COMPETITION_HAIRCUT = 0.5     # other searchers see the same gaps: assume we win half of what our own simulation priced


def _load_measured_mev(base: Path) -> Dict[str, Any]:
    """Measured MEV capture from real-chain dry runs (scripts/mev_measured_capture.py ledger). Nothing here is a constant or a model:
    every figure is a sum over recorded keeper sessions, and the yearly line stays None until MEV_MEASURED_MIN_HOURS of coverage."""
    empty: Dict[str, Any] = {"available": False, "provenance": "MEASURED_DRY_RUN_REAL_CHAIN", "sessions": 0,
                             "min_hours_for_projection": MEV_MEASURED_MIN_HOURS, "competition_haircut": MEV_COMPETITION_HAIRCUT}
    p = base / "state" / "paper" / "mev_measured" / "sessions.json"
    try:
        doc = _lh_strict_loads(p.read_text(encoding="utf-8"))
    except Exception:
        return empty
    rows = [r for r in (doc.get("sessions") if isinstance(doc, dict) and isinstance(doc.get("sessions"), list) else []) if isinstance(r, dict)]
    if not rows:
        return empty
    cov = sum(_lh_fnum(r.get("coverage_hours"), 6) or 0.0 for r in rows)
    would = sum(_lh_fnum(r.get("would_capture_usd"), 6) or 0.0 for r in rows)
    pairs: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        for q in r.get("pairs") if isinstance(r.get("pairs"), list) else []:
            if not isinstance(q, dict):
                continue
            key = _lh_sval(q.get("pools"), 100)
            mx, fee = _lh_fnum(q.get("max_spread_bp"), 2), _lh_fnum(q.get("fee_bp"), 2)
            if not key or mx is None or fee is None or fee <= 0:
                continue
            cur = pairs.setdefault(key, {"pools": key, "pair": _lh_sval(q.get("pair"), 24) or "?", "fee_bp": fee, "max_spread_bp": mx, "scans": 0, "beats": 0})
            cur["fee_bp"] = max(cur["fee_bp"], fee)
            cur["max_spread_bp"] = max(cur["max_spread_bp"], mx)
            cur["scans"] += _lh_inum(q.get("scans")) or 0
            cur["beats"] += _lh_inum(q.get("beats")) or 0
    pair_rows = sorted(pairs.values(), key=lambda q: (-q["max_spread_bp"] / q["fee_bp"], q["pools"]))[:8]
    last = max(rows, key=lambda r: str(r.get("started_utc") or ""))
    per_day = (would / cov * 24.0) if cov > 0 else None
    enough = cov >= MEV_MEASURED_MIN_HOURS
    bests = [b for b in (_lh_fnum(r.get("best_over_hurdle_bp"), 2) for r in rows) if b is not None]
    return {
        **empty,
        "available": True,
        "sessions": len(rows),
        "coverage_hours": round(cov, 2),
        "scans_ok": sum(_lh_inum(r.get("scans_ok")) or 0 for r in rows),
        "scans_failed": sum(_lh_inum(r.get("scans_failed")) or 0 for r in rows),
        "opportunities_priced": sum(_lh_inum(r.get("opportunities_priced")) or 0 for r in rows),
        "executed": sum(_lh_inum(r.get("executed")) or 0 for r in rows),
        "would_capture_usd": round(would, 2),
        "would_capture_usd_per_day": None if per_day is None else round(per_day, 2),
        "hurdle_beat_scans": sum(_lh_inum(r.get("hurdle_beat_scans")) or 0 for r in rows),
        "best_over_hurdle_bp": max(bests) if bests else None,
        "hours_short": round(max(0.0, MEV_MEASURED_MIN_HOURS - cov), 1),
        "projected_12m_usd": round(per_day * 365.0 * MEV_COMPETITION_HAIRCUT, 0) if (enough and per_day is not None) else None,
        "latest": {
            "label": _lh_sval(last.get("label"), 80),
            "started_utc": _lh_sval(last.get("started_utc"), 40),
            "ended_utc": _lh_sval(last.get("ended_utc"), 40),
            "rpc": _lh_sval(last.get("rpc"), 12) or "unknown",
            "pools": _lh_inum(last.get("pools")) or 0,
            "scans_ok": _lh_inum(last.get("scans_ok")) or 0,
            "scans_failed": _lh_inum(last.get("scans_failed")) or 0,
            "latency_ms_p50": _lh_inum(last.get("latency_ms_p50")),
            "latency_ms_p90": _lh_inum(last.get("latency_ms_p90")),
            "borrowers_tracked": _lh_inum(last.get("borrowers_tracked")) or 0,
            "liquidatable_max": _lh_inum(last.get("liquidatable_max")) or 0,
            "closest_hf_min": _lh_fnum(last.get("closest_hf_min"), 4),
        },
        "pairs": pair_rows,
    }


# ------------------------------------------------------------------------------------------------ Wave 46-C: owner-only launch manifest
# state/tomorrow_launch_manifest.json (refresh Stage 51, apex.tomorrow_launch_manifest.v1) projected for the owner's Tomorrow Go-Live &
# Zero-Collateral Launch Readiness card (frontier_viz.js). It is attached ONLY inside the owner-only live_launch_hub (server.py
# GM_OWNER_ONLY / LICENSED_DROP_KEYS drop it again for every viewer and APEX TERMINAL answer). The file must pass the orchestrator's own
# verify_tomorrow_launch_manifest (imported lazily: this module is never reachable from a live entry point) or nothing is shown.
TOMORROW_LAUNCH_VIEW_SCHEMA = "apex.tomorrow_launch_manifest_view.v1"
_TLM_CACHE: Dict[str, Any] = {}
_TLM_LOCK = threading.Lock()
_TLM_MAX_BYTES = 4 * 1024 * 1024
_TLM_BADGES = {"LAUNCH_READY_ZERO_COLLATERAL": "LAUNCH READY (ZERO-CAP)", "LAUNCH_READY_ON_ACCOUNT": "LAUNCH READY (ON ACCOUNT)",
               "INCUBATING_SHADOW_ONLY": "INCUBATING (SHADOW)", "AUTO_BLOCKED_BLEEDER": "AUTO-BLOCKED BLEEDER"}
_TLM_ZERO_COLLATERAL = frozenset({"ZERO_COLLATERAL_FLASHLOAN", "MICRO_GAS_AND_CAP"})
_TLM_VAULT_RULE = "30% of each positive net harvest is swept to the extracted-profit vault"


def _tlm_words(v: Any, max_len: int = 96) -> Optional[str]:
    s = _lh_sval(v, max_len)
    return s.replace("_", " ") if s else None


def _tlm_dec(v: Any) -> Optional[str]:
    """An exact decimal string (money stays Decimal text, never a float), or None."""
    if isinstance(v, bool) or not isinstance(v, (str, int)):
        return None
    try:
        d = Decimal(str(v).strip())
    except (InvalidOperation, ValueError):
        return None
    return format(d, "f") if d.is_finite() else None


def _tlm_project(man: Dict[str, Any]) -> Dict[str, Any]:
    """The card's view: 22 families, 11 bots, the 18-file MEV lock, hosts and the kill switch. No env-var names, commands or keys."""
    fleet = man.get("zero_collateral_launch_fleet") if isinstance(man.get("zero_collateral_launch_fleet"), dict) else {}
    book = man.get("twenty_family_launch_book") if isinstance(man.get("twenty_family_launch_book"), dict) else {}
    summ = man.get("summary") if isinstance(man.get("summary"), dict) else {}
    lock = fleet.get("launch_lock") if isinstance(fleet.get("launch_lock"), dict) else {}
    kill = fleet.get("kill_switch") if isinstance(fleet.get("kill_switch"), dict) else {}
    hosts = [h for h in (fleet.get("hosts") or []) if isinstance(h, dict)]
    region_of = {str(h.get("host_id")): _lh_sval(h.get("region"), 120) or "not reported" for h in hosts}
    families = []
    for f in book.get("families") or []:
        if not isinstance(f, dict) or not _lh_sval(f.get("family_id"), 64):
            continue
        pm = f.get("live_paper_metrics") if isinstance(f.get("live_paper_metrics"), dict) else {}
        verdict = str(f.get("promotion_verdict") or "")
        rail = _lh_sval(f.get("live_execution_rail"), 48) or "rail not mapped"
        rail_status = _tlm_words(f.get("rail_status"), 64)
        families.append({
            "family": str(f["family_id"]), "promotion_verdict": verdict, "launch_badge": _TLM_BADGES.get(verdict, "INCUBATING (SHADOW)"),
            "launch_tier": _tlm_words(f.get("launch_tier"), 48), "venue": _lh_sval(f.get("venue"), 32),
            "rail": rail + (" · " + rail_status if rail_status else ""), "collateral": _tlm_words(f.get("collateral_model"), 48) or "not mapped",
            "zero_cap": str(f.get("collateral_model") or "") in _TLM_ZERO_COLLATERAL,
            "net_pnl_usd": _tlm_dec(pm.get("net_pnl_usd")), "closed_count": _lh_inum(_tlm_dec(pm.get("closed_count"))) or 0,
            "open_count": _lh_inum(_tlm_dec(pm.get("open_count"))) or 0, "bandit_scale": _tlm_dec(pm.get("bandit_scale")),
            "promotion_status": _lh_sval(pm.get("book_promotion_status"), 40) or "NOT_STATED",
            "evidence_state": _lh_sval(pm.get("evidence_state"), 40), "day1_risk_cap_usd": _tlm_dec(f.get("day1_risk_cap_usd")),
            "owner_armable_after_soak": f.get("owner_armable_after_soak") is True, "live_today": False, "vault_rule": _TLM_VAULT_RULE,
            "owner_unblocks_count": len(f.get("required_owner_unblocks") or []),
        })
    bots = []
    for b in fleet.get("bots") or []:
        if not isinstance(b, dict) or not _lh_sval(b.get("bot_id"), 48):
            continue
        disarmed = b.get("default_armed_all_zero") is True
        bots.append({"id": str(b["bot_id"]), "name": _lh_sval(b.get("label"), 80) or str(b["bot_id"]), "chain": _lh_sval(b.get("chain"), 40) or "—",
                     "vps_region": region_of.get(str(b.get("vps_host")), "not reported"), "rollout_phase": _tlm_words(b.get("rollout_phase"), 40),
                     "status": "DISARMED" if disarmed else "CHECK_ARMED_FLAGS", "entry_present": b.get("entry_present") is True,
                     "halt_file_present": b.get("halt_file_present") is True})
    locked, expected = _lh_inum(lock.get("locked_file_count")), _lh_inum(lock.get("expected_locked_file_count"))
    return {
        "schema": TOMORROW_LAUNCH_VIEW_SCHEMA, "source_schema": man.get("schema"), "available": True, "verified": True,
        "audience": "OWNER_AND_INTERNAL_TEAM_ONLY", "paper_shadow_only": True, "live_order_capable": False,
        "sha12": str(man.get("snapshot_sha256") or "")[:12], "now_utc": _lh_sval(man.get("now_utc"), 32),
        "family_count": len(families), "families": families, "bot_count": len(bots), "bots": bots,
        "mev_lock": {"verified": _lh_inum(lock.get("checked_files")) if lock.get("status") == "VERIFIED" else locked, "locked": locked,
                     "total": expected, "sealed": lock.get("status") == "VERIFIED", "status": _lh_sval(lock.get("status"), 32),
                     "bytecode_sha256_pinned": lock.get("bytecode_sha256_pinned") is True},
        "vps_regions": [region_of[k] for k in region_of],
        "kill_switch": {"name": "GLOBAL_HALT", "state": _lh_sval(kill.get("verdict"), 40) or "not reported",
                        "global_halt_present_now": kill.get("global_halt_present_now") is True},
        "summary": {"verdict_counts": {k: v for k, v in (summ.get("verdict_counts") or {}).items() if isinstance(v, int)},
                    "profitable_family_count": _lh_inum(summ.get("profitable_family_count")),
                    "zero_collateral_bot_count": _lh_inum(summ.get("zero_collateral_bot_count")),
                    "book_evidence_state": _lh_sval(summ.get("book_evidence_state"), 40),
                    "all_live_paths_currently_disarmed": summ.get("all_live_paths_currently_disarmed") is True},
    }


def _load_tomorrow_launch_manifest_view(base: Path) -> Dict[str, Any]:
    """The verified owner view of state/tomorrow_launch_manifest.json, cached on (mtime_ns, size); fail closed to available=False."""
    p = base / "state" / "tomorrow_launch_manifest.json"
    try:
        st = p.stat() if (p.is_file() and not p.is_symlink()) else None
    except OSError:
        st = None
    if st is None:
        return {"schema": TOMORROW_LAUNCH_VIEW_SCHEMA, "available": False, "verified": False, "status": "not_built"}
    key = (str(p.absolute()), st.st_mtime_ns, st.st_size)
    with _TLM_LOCK:
        hit = _TLM_CACHE.get("entry")
        if hit is not None and hit[0] == key:
            return json.loads(hit[1])
    view: Dict[str, Any] = {"schema": TOMORROW_LAUNCH_VIEW_SCHEMA, "available": False, "verified": False, "status": "tampered"}
    try:
        if st.st_size <= _TLM_MAX_BYTES:
            from apex.tomorrow_launch_orchestrator import verify_tomorrow_launch_manifest
            man = _lh_strict_loads(p.read_text(encoding="utf-8"))
            if isinstance(man, dict) and verify_tomorrow_launch_manifest(man) is True:
                view = {**_tlm_project(man), "status": "verified"}
    except Exception:  # noqa: BLE001 - an unreadable or foreign manifest shows nothing, never a crash
        view = {"schema": TOMORROW_LAUNCH_VIEW_SCHEMA, "available": False, "verified": False, "status": "tampered"}
    wire = json.dumps(view, allow_nan=False)
    with _TLM_LOCK:
        _TLM_CACHE["entry"] = (key, wire)
    return json.loads(wire)


# The owner's Max-Profit Turn-On Ladder (apex/max_profit_turn_on_ladder.py): every max-profit engine grouped in the order it is switched on,
# zero-collateral first, each capital stage only once the earlier ones make profit. Built from three sealed artifacts, each re-verified by
# its own module; attached ONLY inside the owner-only live_launch_hub (never a top-level cockpit key; tests/test_server_viewer_hardening.py).
# Cached on the (mtime_ns, size) of all three sources, so the Strategy page reads it at no cost between refreshes.
_MPL_SOURCES = ("tomorrow_launch_manifest.json", "max_profit_cherry_pick.json", "strategy_performance_ledger.json")
_MPL_LOCK = threading.Lock()
_MPL_CACHE: Dict[str, Any] = {}
_F2_LOCK = threading.Lock()
_F2_CACHE: Dict[str, Any] = {}


def _load_frontiers_v2_suite_view(base: Path) -> Dict[str, Any]:
    """Read & verify Wave 49-S5 ``state/frontiers_v2_suite.json`` lazily via ``apex.frontiers.suite``, mtime-cached & fail-closed."""
    p = base / "state" / "frontiers_v2_suite.json"
    try:
        st = p.stat() if (p.is_file() and not p.is_symlink()) else None
    except OSError:
        st = None
    key = (str(p.absolute()), st.st_mtime_ns if st is not None else None, st.st_size if st is not None else None)
    with _F2_LOCK:
        hit = _F2_CACHE.get("entry")
        if hit is not None and hit[0] == key:
            return json.loads(hit[1])
    if st is None:
        view: Dict[str, Any] = {
            "schema": "apex.frontiers.suite.v2",
            "available": False,
            "paper_shadow_only": True,
            "live_order_capable": False,
            "status": "not_built",
            "frontiers_total": 8,
            "frontiers_built": 0,
            "causal_proofs_passed": 0,
            "frontiers": [],
        }
    else:
        try:
            raw = _lh_strict_loads(p.read_text(encoding="utf-8"))
            from apex.frontiers.suite import verify_frontiers_v2_suite_snapshot
            if isinstance(raw, dict) and verify_frontiers_v2_suite_snapshot(raw):
                summ = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
                view = {
                    "schema": "apex.frontiers.suite.v2",
                    "available": True,
                    "paper_shadow_only": True,
                    "live_order_capable": False,
                    "status": "verified",
                    "sha12": str(raw.get("content_sha256") or "")[:12].lower(),
                    "frontiers_total": int(summ.get("frontiers_total") or 8),
                    "frontiers_built": int(summ.get("frontiers_built") or 0),
                    "causal_proofs_passed": int(summ.get("causal_proofs_passed") or 0),
                    "by_honest_status": dict(summ.get("by_honest_status") or {}),
                    "frontiers": [
                        {
                            "frontier_id": str(r.get("frontier_id") or ""),
                            "causal_proof_passed": r.get("causal_proof_passed") is True,
                            "honest_status": str(r.get("honest_status") or ""),
                        }
                        for r in (raw.get("frontiers") or [])[:8]
                        if isinstance(r, dict)
                    ],
                }
            else:
                view = {
                    "schema": "apex.frontiers.suite.v2",
                    "available": False,
                    "paper_shadow_only": True,
                    "live_order_capable": False,
                    "status": "seal_not_verified",
                    "frontiers_total": 8,
                    "frontiers_built": 0,
                    "causal_proofs_passed": 0,
                    "frontiers": [],
                }
        except Exception:  # noqa: BLE001 - fail closed
            view = {
                "schema": "apex.frontiers.suite.v2",
                "available": False,
                "paper_shadow_only": True,
                "live_order_capable": False,
                "status": "unreadable",
                "frontiers_total": 8,
                "frontiers_built": 0,
                "causal_proofs_passed": 0,
                "frontiers": [],
            }
    wire = json.dumps(view, allow_nan=False)
    with _F2_LOCK:
        _F2_CACHE["entry"] = (key, wire)
    return json.loads(wire)


def _load_kill_status_11bot_view(base: Path) -> Dict[str, Any]:
    """Owner-only 11/11 zero-cap fleet & carry_exec kill-switch summary inside live_launch_hub."""
    global _MOD_KS
    try:
        if _MOD_KS is None:
            from . import kill_status as _ks
            _MOD_KS = _ks
        snap = _MOD_KS.snapshot(base)
        zc = snap.get("zero_cap_bots") if isinstance(snap.get("zero_cap_bots"), dict) else {}
        uni = snap.get("unified") if isinstance(snap.get("unified"), dict) else {}
        return {
            "available": True,
            "as_of_utc": snap.get("as_of_utc"),
            "overall_severity": str(uni.get("overall_severity") or "ok"),
            "global_halt_active": bool(zc.get("global_halt_active")),
            "total_bots": int(zc.get("total") or 11),
            "halted_count": int(zc.get("halted_count") or 0),
            "running_count": int(zc.get("running_count") or 0),
            "idle_count": int(zc.get("idle_count") or 0),
            "unknown_count": int(zc.get("unknown_count") or 0),
            "all_halted": bool(zc.get("all_halted")),
            "summary": str(zc.get("summary") or "")[:180],
        }
    except Exception:  # noqa: BLE001
        return {"available": False, "total_bots": 11, "halted_count": 0, "unknown_count": 0}


def _load_turn_on_ladder_view(base: Path) -> Dict[str, Any]:
    """The owner's ladder from <base>/state, cached on its three sources' stat; fail closed to available=False (never a crash)."""
    stats = []
    for name in _MPL_SOURCES:
        p = base / "state" / name
        try:
            st = p.stat() if (p.is_file() and not p.is_symlink()) else None
        except OSError:
            st = None
        stats.append((name, st.st_mtime_ns, st.st_size) if st is not None else (name, None, None))
    key = (str((base / "state").absolute()), *stats)
    with _MPL_LOCK:
        hit = _MPL_CACHE.get("entry")
        if hit is not None and hit[0] == key:
            return json.loads(hit[1])
    try:
        from apex.max_profit_turn_on_ladder import load_turn_on_ladder
        view = load_turn_on_ladder(base)
    except Exception:  # noqa: BLE001 - an unreadable or foreign source shows nothing, never a crash
        view = {"schema": "apex.max_profit_turn_on_ladder.v1", "available": False, "live_order_capable": False, "status": "unreadable"}
    wire = json.dumps(view, allow_nan=False)
    with _MPL_LOCK:
        _MPL_CACHE["entry"] = (key, wire)
    return json.loads(wire)


_HL_DEC_ZERO = Decimal("0")
_HL_DEC_Q2 = Decimal("0.01")
_HL_TRIGGER_HF = Decimal("0.99")
_HL_CLOSE_FACTOR = Decimal("0.50")
_HL_NET_BONUS_RATE = Decimal("0.060")
_HL_GROSS_BONUS_MULT = Decimal("1.065")
_HL_OEV_KEEPER_SHARE = Decimal("0.85")


def _hl_safe_dec(val: Any, default: Decimal = _HL_DEC_ZERO) -> Decimal:
    if isinstance(val, bool) or val is None:
        return default
    try:
        d = Decimal(str(val).strip())
    except (InvalidOperation, ValueError):
        return default
    return d if d.is_finite() else default


def _hl_projected_trigger_usd(debt_usd: Any, lt: Any = "0.80", gas_usd: Any = "0.05") -> float:
    debt_d = _hl_safe_dec(debt_usd)
    if debt_d < Decimal("50"):
        return 0.0
    lt_d = max(Decimal("0.05"), min(Decimal("0.98"), _hl_safe_dec(lt, Decimal("0.80"))))
    gas_d = max(_HL_DEC_ZERO, _hl_safe_dec(gas_usd, Decimal("0.05")))
    col_at_trigger = (_HL_TRIGGER_HF * debt_d) / lt_d
    max_col_repay = col_at_trigger / _HL_GROSS_BONUS_MULT
    repay_d = min(debt_d * _HL_CLOSE_FACTOR, max_col_repay).quantize(_HL_DEC_Q2, rounding=ROUND_HALF_UP)
    net_d = (repay_d * _HL_NET_BONUS_RATE * _HL_OEV_KEEPER_SHARE - gas_d).quantize(_HL_DEC_Q2, rounding=ROUND_HALF_UP)
    return float(max(_HL_DEC_ZERO, net_d))


def _enrich_hyperlend_keeper_payload(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Ensure HyperLend borrower rows and summary cleanly expose both instant and projected trigger profit (@ HF 0.99)."""
    out = dict(raw)
    chain = out.get("chain") if isinstance(out.get("chain"), dict) else {}
    gas_usd = _lh_fnum(chain.get("est_liq_gas_usd"), 4)
    gas_val = gas_usd if gas_usd is not None else 0.05

    def _norm_row(row: Any) -> Any:
        if not isinstance(row, dict):
            return row
        r = dict(row)
        hf = _lh_fnum(r.get("health_factor"), 6)
        debt = _lh_fnum(r.get("debt_usd"), 2) or 0.0
        est_net = _lh_fnum(r.get("est_net_profit_usd"), 2) or 0.0
        inst = _lh_fnum(r.get("instant_est_net_profit_usd"), 2)
        trig = _lh_fnum(
            r.get("projected_trigger_net_profit_usd")
            if r.get("projected_trigger_net_profit_usd") is not None
            else r.get("trigger_net_profit_usd"),
            2,
        )
        if hf is not None and hf < 1.0:
            if inst is None:
                inst = est_net
            if trig is None:
                trig = max(0.0, inst)
            r.setdefault("profit_basis", "INSTANT_LIQUIDATABLE_NOW")
        elif hf is not None and hf <= 1.25 and debt >= 50.0:
            if inst is None:
                inst = 0.0
            if trig is None:
                trig = est_net if est_net > 0.0 else _hl_projected_trigger_usd(debt, r.get("liquidation_threshold", "0.80"), gas_val)
            r.setdefault("profit_basis", "PROJECTED_AT_HF_099_TRIGGER")
        else:
            if inst is None:
                inst = 0.0
            if trig is None:
                trig = 0.0
            r.setdefault("profit_basis", "HEALTHY_SKIP")
        r["instant_est_net_profit_usd"] = round(float(inst), 2)
        r["projected_trigger_net_profit_usd"] = round(float(trig), 2)
        r["trigger_net_profit_usd"] = round(float(trig), 2)
        return r

    for list_key in ("liquidatable_now", "critical_watch", "closest_to_liquidation"):
        if isinstance(out.get(list_key), list):
            out[list_key] = [_norm_row(r) for r in out[list_key]]

    closest = out.get("closest_to_liquidation") if isinstance(out.get("closest_to_liquidation"), list) else []
    inst_sum_d = sum((_hl_safe_dec(r.get("instant_est_net_profit_usd")) for r in closest if isinstance(r, dict) and r.get("tier") == "LIQUIDATABLE_NOW"), _HL_DEC_ZERO)
    trig_sum_d = sum((_hl_safe_dec(r.get("projected_trigger_net_profit_usd")) for r in closest if isinstance(r, dict) and r.get("tier") in ("CRITICAL_WATCH", "AT_RISK")), _HL_DEC_ZERO)

    for blk_key in ("summary", "counts"):
        blk = dict(out.get(blk_key)) if isinstance(out.get(blk_key), dict) else {}
        if blk.get("instant_liq_net_profit_usd") is None:
            blk["instant_liq_net_profit_usd"] = float(inst_sum_d.quantize(_HL_DEC_Q2, rounding=ROUND_HALF_UP))
        if blk.get("projected_watchlist_net_profit_usd") is None:
            blk["projected_watchlist_net_profit_usd"] = float(trig_sum_d.quantize(_HL_DEC_Q2, rounding=ROUND_HALF_UP))
        blk["projected_trigger_net_profit_usd"] = _lh_fnum(blk.get("projected_watchlist_net_profit_usd"), 2) or 0.0
        out[blk_key] = blk
    return out


def _enrich_max_profit_blueprint(raw: Dict[str, Any], base: Path) -> Dict[str, Any]:
    """Sync active testnet runner & compute honest 12/12 Master Engine readiness without false live-ready claims."""
    out = dict(raw)
    tn_runner = read_active_testnet_runner(base, default="stack_core")
    out["testnet_runner"] = tn_runner
    unwired_status = "BUILT · DISARMED · NOT WIRED TO A LIVE ENTRY POINT"

    groups = out.get("groups") if isinstance(out.get("groups"), list) else []
    all_engines: List[Dict[str, Any]] = []
    engine_5_status: Optional[str] = None
    for g in groups:
        if not isinstance(g, dict):
            continue
        for eng in (g.get("engines") or []):
            if not isinstance(eng, dict):
                continue
            all_engines.append(eng)
            eng["display_status"] = unwired_status
            eng["mainnet_ready_disarmed"] = False
            eng["wired_to_live_entry_point"] = False
            if eng.get("rank") == 5 or eng.get("id") == "V4_V5_CLMM_JIT_REFI":
                engine_5_status = _lh_sval(eng.get("status"), 48)

    summ = dict(out.get("summary")) if isinstance(out.get("summary"), dict) else {}
    if all_engines:
        sc: Dict[str, int] = {}
        for eng in all_engines:
            st = str(eng.get("status") or "")
            sc[st] = sc.get(st, 0) + 1
        live_tn = sc.get("LIVE_TESTNET_ACTIVE", 0)
        live_ps = sc.get("LIVE_PAPER_TRACKED", 0) + sc.get("LIVE_SCANNER_ACTIVE", 0)
        dry_rk = sc.get("DRY_RUN_READY", 0)
        off_rd = sc.get("OFFLINE_ENGINE_READY", 0) + sc.get("OFFLINE", 0)
        total_e = len(all_engines)
        ready_e = live_tn + live_ps + dry_rk
        summ["total_master_engines"] = total_e
        summ["live_testnet_active"] = live_tn
        summ["live_paper_or_scanner_active"] = live_ps
        summ["dry_run_ready_for_keys"] = dry_rk
        summ["offline_engine_ready"] = off_rd
        summ["engines_ready_count"] = ready_e
        summ["master_engines_ready_ratio"] = f"{ready_e}/{total_e}"
        summ["all_12_engines_ready"] = bool(total_e == 12 and ready_e == 12 and off_rd == 0)
    else:
        total_e = _lh_inum(summ.get("total_master_engines")) or 0
        ready_e = (_lh_inum(summ.get("live_testnet_active")) or 0) + (_lh_inum(summ.get("live_paper_or_scanner_active")) or 0) + (_lh_inum(summ.get("dry_run_ready_for_keys")) or 0)
        summ["engines_ready_count"] = ready_e
        summ["master_engines_ready_ratio"] = f"{ready_e}/{total_e}" if total_e else "0/0"
        summ["all_12_engines_ready"] = bool(total_e == 12 and ready_e == 12 and (_lh_inum(summ.get("offline_engine_ready")) or 0) == 0)
    if engine_5_status:
        summ["engine_5_clmm_status"] = engine_5_status
    summ["testnet_runner"] = tn_runner
    summ["live_mainnet_ready_disarmed"] = 0
    summ["built_disarmed_unwired_count"] = total_e
    summ["strict_paper_and_mainnet_only"] = True
    summ["testnet_retired"] = not (base / "state" / "testnet" / "runner.txt").is_file()
    summ["mt5_live_authorized"] = True
    summ["micro_canary_scope"] = "UNWIRED_7_RAIL_FLEET_RUNTIME_ONLY"
    summ["hl_mainnet_per_coin_cap_rule"] = "cap_usd * MAX_COIN"
    summ["micro_canary_default_usd"] = 25
    summ["micro_canary_max_usd"] = 50
    summ["top_profit_status"] = (
        f"{unwired_status} ($15-$50 fleet runtime micro-canary; "
        "active HL mainnet loop per-coin cap is cap_usd * MAX_COIN)"
    )
    out["summary"] = summ
    return out


def _load_live_launch_hub(
    base: Path,
    *,
    mainnet_armed: bool,
    hl_active_cap: Optional[float],
    wave25_extraction: Dict[str, Any],
    bubblemap_alpha: Dict[str, Any],
    live_edge_book: Dict[str, Any],
    max_profit_blueprint: Dict[str, Any],
) -> Dict[str, Any]:
    """Owner-only plain-English Live Launch Command Center telemetry.

    Reads real on-disk launch lock, compiled contract, frozen Tokyo bundle, live MEV
    keeper JSONL logs, HyperLend/XArb/Solana scanners, and Testnet/Mainnet readiness.
    Strictly separated from projected haircutted capital stages (zero blending).
    """
    lock_p = base / "mev_bot" / "launch_lock.json"
    art_p = base / "mev_bot" / "artifacts" / "ApexAtomicFlashExecutor.json"
    bundle_p = next((base / "state" / "releases" / f"apex-mev-launch-v{v}.tar.gz" for v in (2, 1)
                     if (base / "state" / "releases" / f"apex-mev-launch-v{v}.tar.gz").is_file()),
                    base / "state" / "releases" / "apex-mev-launch-v2.tar.gz")
    preflight_p = base / "state" / "paper" / "mev_bot" / "deploy_preflight.json"
    deployed_p = base / "state" / "paper" / "mev_bot" / "deployed_executor.json"
    ws_log_p = base / "state" / "paper" / "mev_bot" / "ws_events.jsonl"
    jito_log_p = base / "state" / "paper" / "mev_bot" / "jito_events.jsonl"
    conc_p = base / "state" / "paper" / "multi_venue_router" / "concentrated_plan.json"
    tn_runner_p = base / "state" / "testnet" / "runner.txt"

    lock_d: Dict[str, Any] = {}
    if lock_p.is_file():
        try:
            _l = _lh_strict_loads(lock_p.read_text(encoding="utf-8"))
            if isinstance(_l, dict):
                lock_d = _l
        except Exception:
            lock_d = {}

    art_d: Dict[str, Any] = {}
    if art_p.is_file():
        try:
            _a = _lh_strict_loads(art_p.read_text(encoding="utf-8"))
            if isinstance(_a, dict):
                art_d = _a
        except Exception:
            art_d = {}

    pref_d: Dict[str, Any] = {}
    if preflight_p.is_file():
        try:
            _pf = _lh_strict_loads(preflight_p.read_text(encoding="utf-8"))
            if isinstance(_pf, dict):
                pref_d = _pf
        except Exception:
            pref_d = {}

    dep_d: Dict[str, Any] = {}
    if deployed_p.is_file():
        try:
            _dp = _lh_strict_loads(deployed_p.read_text(encoding="utf-8"))
            if isinstance(_dp, dict) and _dp.get("executorAddress"):
                dep_d = _dp
        except Exception:
            dep_d = {}

    ws_events = _read_jsonl_tail(ws_log_p, 200)
    ws_last = ws_events[-1] if ws_events else {}
    live_tx_sent = 0
    live_tx_succeeded = 0
    for ev in ws_events:
        if ev.get("broadcastAttempted") is True or ev.get("liveBroadcast") is True:
            live_tx_sent += 1
            exr = ev.get("executionResult") if isinstance(ev.get("executionResult"), dict) else {}
            if exr.get("status") == "EXECUTED_PROFIT_CAPTURED":
                live_tx_succeeded += 1

    jito_events = _read_jsonl_tail(jito_log_p, 60)
    jito_last = jito_events[-1] if jito_events else {}

    conc_d: Dict[str, Any] = {}
    if conc_p.is_file():
        try:
            _cp = _lh_strict_loads(conc_p.read_text(encoding="utf-8"))
            if isinstance(_cp, dict):
                conc_d = _cp
        except Exception:
            conc_d = {}

    tn_runner = read_active_testnet_runner(base, default="stack_core")

    bundle_ready = bundle_p.is_file()
    bundle_kb = round(bundle_p.stat().st_size / 1024.0, 1) if bundle_ready else 0.0

    hl_k = wave25_extraction.get("hyperlend_keeper") if isinstance(wave25_extraction.get("hyperlend_keeper"), dict) else {}
    xa_e = wave25_extraction.get("xarb_engine") if isinstance(wave25_extraction.get("xarb_engine"), dict) else {}
    sj_e = wave25_extraction.get("solana_jito") if isinstance(wave25_extraction.get("solana_jito"), dict) else {}

    hl_sum = hl_k.get("summary") if isinstance(hl_k.get("summary"), dict) else {}
    hl_cnt = hl_k.get("counts") if isinstance(hl_k.get("counts"), dict) else {}
    xa_sum = xa_e.get("summary") if isinstance(xa_e.get("summary"), dict) else {}
    sj_tip = sj_e.get("jito_tip_floor") if isinstance(sj_e.get("jito_tip_floor"), dict) else {}
    bm_cnt = bubblemap_alpha.get("counts") if isinstance(bubblemap_alpha.get("counts"), dict) else {}
    mpb_sum = max_profit_blueprint.get("summary") if isinstance(max_profit_blueprint.get("summary"), dict) else {}

    hl_inst_profit = _lh_fnum(
        hl_sum.get("instant_liq_net_profit_usd")
        if hl_sum.get("instant_liq_net_profit_usd") is not None
        else hl_cnt.get("instant_liq_net_profit_usd"),
        2,
    ) or 0.0
    hl_trig_profit = _lh_fnum(
        hl_sum.get("projected_watchlist_net_profit_usd")
        if hl_sum.get("projected_watchlist_net_profit_usd") is not None
        else (
            hl_cnt.get("projected_watchlist_net_profit_usd")
            if hl_cnt.get("projected_watchlist_net_profit_usd") is not None
            else hl_sum.get("projected_trigger_net_profit_usd")
        ),
        2,
    ) or 0.0

    leb_open = live_edge_book.get("open_positions") if isinstance(live_edge_book.get("open_positions"), list) else []
    shizu_count = sum(1 for p in leb_open if isinstance(p, dict) and str(p.get("vector") or "").startswith("SHIZU_"))

    top_xarb_pairs: List[Dict[str, Any]] = []
    raw_pairs = xa_e.get("pairs") if isinstance(xa_e.get("pairs"), list) else (xa_e.get("planned_pairs") or [])
    for row in raw_pairs[:5]:
        if not isinstance(row, dict):
            continue
        raw_sp = _lh_fnum(row.get("raw_spread_ann_pct"), 1)
        if raw_sp is None:
            raw_sp = _lh_fnum(row.get("realistic_haircut_ann_pct"), 1)
        top_xarb_pairs.append({
            "symbol": _lh_sval(row.get("symbol"), 24) or "?",
            "ext_venue": (_lh_sval(row.get("cex_venue") or row.get("ext_venue"), 24) or "Bybit/Binance").capitalize(),
            "hl_side": (_lh_sval(row.get("hl_side"), 12) or "LONG").upper(),
            "ext_side": (_lh_sval(row.get("cex_side") or row.get("ext_side"), 12) or "SHORT").upper(),
            "raw_spread_ann_pct": abs(raw_sp) if raw_sp is not None else 0.0,
            "haircut_daily_usd": _lh_fnum(row.get("est_daily_funding_usd") or row.get("haircut_daily_usd"), 2) or 0.0,
            "breakeven_days": _lh_fnum(row.get("breakeven_days"), 2),
        })

    contract_compiled = bool(art_d.get("bytecode")) or bool(pref_d.get("artifactCompiled"))
    lock_sealed = bool(lock_d.get("files"))
    contract_deployed = bool(dep_d.get("executorAddress"))
    mev_armed = str(ws_last.get("mode") or "") == "LIVE_ARMED_ATOMIC"

    raw_exec_addr = _lh_sval(dep_d.get("executorAddress"), 64)
    masked_exec = (raw_exec_addr[:8] + "..." + raw_exec_addr[-6:]) if (raw_exec_addr and len(raw_exec_addr) > 16) else raw_exec_addr

    return {
        "available": True,
        "audience": "OWNER_AND_INTERNAL_TEAM_ONLY",
        "security_and_readiness": {
            "contract_compiled": contract_compiled,
            "bytecode_bytes": _lh_inum(art_d.get("deployedBytecodeBytes") or pref_d.get("deployedBytecodeBytes")) or 0,
            "compiler_version": _lh_sval(art_d.get("compilerVersion"), 48),
            "lock_sealed": lock_sealed,
            "locked_file_count": _lh_inum(lock_d.get("lockedFileCount")) or len(lock_d.get("files") or {}),
            "lock_owner": _lh_sval(lock_d.get("owner"), 32) or "Phantom-X-007",
            "sealed_at_utc": _lh_sval(lock_d.get("sealedAtUtc"), 48),
            "frozen_bundle_ready": bundle_ready,
            "frozen_bundle_kb": bundle_kb,
            "frozen_bundle_path": f"state/releases/{bundle_p.name}",
            "whitelist_verified": bool(pref_d.get("allTargetsHaveBytecode")),
            "whitelist_count": len(pref_d.get("verifiedWhitelist") or []),
            "est_deploy_gas_usd": _lh_fnum(pref_d.get("estDeployGasUsd"), 4),
            "contract_deployed": contract_deployed,
            "executor_address_masked": masked_exec,
            "mev_bot_armed": mev_armed,
            "mainnet_armed": bool(mainnet_armed),
            "mainnet_cap_usd": _lh_fnum(hl_active_cap, 0),       # None when state/mainnet/config.json has no cap: never a default
            "bybit_binance_api_connected": False,
        },
        "live_mev_telemetry": {
            "hyperevm_block": _lh_inum(ws_last.get("blockNumber") or pref_d.get("blockNumber")) or 0,
            "hyperevm_gas_gwei": _lh_fnum(ws_last.get("gasGwei") or pref_d.get("gasGwei"), 4),
            "hyperevm_latency_ms": _lh_inum(ws_last.get("latencyMs")) or 0,
            "hyperevm_mode": _lh_sval(ws_last.get("mode"), 32) or "DRY_RUN_WS_KEEPER",
            "hyperevm_as_of_utc": _lh_sval(ws_last.get("asOfUtc") or pref_d.get("asOfUtc"), 48),
            "active_borrowers": _lh_inum(ws_last.get("activeBorrowers") or hl_sum.get("active_debt_borrowers")) or 0,
            "liquidatable_now": _lh_inum(ws_last.get("liquidatableNow") or hl_sum.get("liquidatable_now")) or 0,
            "closest_hf": _lh_fnum((ws_last.get("closestBorrower") or {}).get("hf") if isinstance(ws_last.get("closestBorrower"), dict) else hl_sum.get("closest_hf"), 4),
            "hyperlend_debt_usd": _lh_fnum(hl_sum.get("total_monitored_debt_usd"), 0) or 0.0,
            "hyperlend_instant_est_net_profit_usd": hl_inst_profit,
            "hyperlend_projected_trigger_net_profit_usd": hl_trig_profit,
            "projected_trigger_net_profit_usd": hl_trig_profit,
            "pair_spreads": ws_last.get("pairSpreads") if isinstance(ws_last.get("pairSpreads"), list) else [],
            "live_tx_sent": live_tx_sent,
            "live_tx_succeeded": live_tx_succeeded,
            "real_captured_profit_usd": 0.0,
            "solana_sol_usd": _lh_fnum(jito_last.get("solUsd"), 2),
            "solana_jito_p50_usd": _lh_fnum(jito_last.get("jitoP50Usd") or sj_tip.get("p50_usd"), 5),
            "solana_jito_p95_usd": _lh_fnum(jito_last.get("jitoP95Usd") or sj_tip.get("p95_usd"), 5),
            "solana_latency_ms": _lh_inum(jito_last.get("latencyMs")) or 0,
            "solana_as_of_utc": _lh_sval(jito_last.get("asOfUtc"), 48),
        },
        "live_engines_snapshot": {
            "xarb_matched_pairs": _lh_inum(xa_sum.get("active_delta_neutral_pairs") or xa_sum.get("matched_pairs_count")) or len(top_xarb_pairs),
            "xarb_daily_est_usd": _lh_fnum(xa_sum.get("est_daily_funding_usd") or xa_sum.get("projected_haircut_daily_usd"), 0) or 0.0,
            "xarb_monthly_est_usd": _lh_fnum(xa_sum.get("est_monthly_funding_usd") or xa_sum.get("projected_haircut_monthly_usd"), 0) or 0.0,
            "xarb_top_pairs": top_xarb_pairs,
            "testnet_runner": tn_runner,
            "testnet_gear": _lh_inum(max_profit_blueprint.get("testnet_gear")),
            "master_engines_ready_count": _lh_inum(mpb_sum.get("engines_ready_count")) or 0,
            "master_engines_total_count": _lh_inum(mpb_sum.get("total_master_engines")) or 12,
            "all_12_engines_ready": mpb_sum.get("all_12_engines_ready") is True,
            "engine_5_clmm_status": _lh_sval(mpb_sum.get("engine_5_clmm_status"), 48) or "LIVE_SCANNER_ACTIVE",
            "concentrated_tickets": len(conc_d.get("tickets") or []),
            "vault_extracted_usd": _lh_fnum(live_edge_book.get("extracted_profit_vault_usd"), 2) or 0.0,
            "partial_harvests_count": _lh_inum(live_edge_book.get("partial_harvests_count")) or 0,
            "forward_open_positions": len(leb_open),
            "shizu_d1_positions": shizu_count,
            "bubloo_launches_scanned": _lh_inum(bm_cnt.get("launches_scanned")) or 0,
            "bubloo_rug_vetoes": _lh_inum(bm_cnt.get("rug_vetoes")) or 0,
        },
        "measured_mev": _load_measured_mev(base),
        # Wave 46-C: inside the owner-only hub (never a new top-level cockpit key; tests/test_server_viewer_hardening.py).
        "tomorrow_launch_manifest": _load_tomorrow_launch_manifest_view(base),
        # Wave 47: the owner's Max-Profit Turn-On Ladder for the Strategy page (same owner-only hub, same rule).
        "max_profit_turn_on_ladder": _load_turn_on_ladder_view(base),
        # Wave 49 Capstone (v23.0.0): F01-F08 causal frontiers v2 suite + 11/11 zero-cap kill status (owner-only hub).
        "wave49_frontiers_v2_suite": _load_frontiers_v2_suite_view(base),
        "kill_status_11bot": _load_kill_status_11bot_view(base),
    }


# ------------------------------------------------------------------------------------------------ Sprint 13: Flagship WOW Terminal read-only payloads
def cockpit(root: Optional[Path] = None, role: str = "owner", ttl_s: float = 30.0, *, total_system_wait_s: Optional[float] = None) -> dict:
    """Read-only Visual Intelligence Cockpit payload (Venue Constellation, Regime DNA, 5-Second Brief, Workspaces, Glossary)."""
    from . import cockpit_data as CD
    from . import terminal_layouts as TL

    base = Path(root) if root is not None else Path(".")
    norm_role = "owner" if _is_owner_role(role) else "viewer"      # fail closed: unknown or empty roles get the viewer payload
    key = f"cockpit:{base.resolve()}:{norm_role}"
    now_t = time.time()
    if ttl_s > 0:
        hit = _cache.get(key)
        if hit and now_t - hit[0] < ttl_s:
            return hit[1]

    xm = cross_venue_matrix(venues_dir=base / "data" / "venues" / "funding", ttl_s=ttl_s)
    pa = port_analytics(root=base, ttl_s=max(ttl_s, 60.0))
    vc = venue_connectivity(root=base, ttl_s=ttl_s)
    constellation = CD.build_venue_constellation(cross_venue_matrix=xm)
    overlay = vc.get("constellation_overlay") or {}
    if isinstance(overlay, dict) and isinstance(constellation.get("nodes"), list):
        for nd in constellation["nodes"]:
            if not isinstance(nd, dict) or nd.get("is_hub"):
                continue
            ov = overlay.get(nd.get("id"))
            if isinstance(ov, dict):
                for k in ("pipeline", "headline_status", "status_tone", "coins", "feed_fresh", "feed_age_s", "fee_verified", "taker_bp", "maker_bp", "carry_clock", "verified_loc_total", "deep_link"):
                    if k in ov:
                        nd[k] = ov[k]
    regime_dna = CD.build_regime_dna_payload(port_analytics=pa)

    prim = pa.get("primary")
    pbook = (pa.get("books") or {}).get(prim) if prim else {}
    pm = (pbook or {}).get("metrics") or {}
    spreads = xm.get("spreads") or []
    hl_leaders = xm.get("hl_funding_leaders") or []
    carry_ann_pct: Optional[float] = None
    carry_source: Optional[str] = None
    if spreads and spreads[0].get("ann_spread") is not None:
        try:
            carry_ann_pct = float(spreads[0]["ann_spread"]) * 100.0
            carry_source = "top cross-venue funding spread (annualized, not book carry)"
        except (TypeError, ValueError):
            carry_ann_pct = None
    elif hl_leaders and hl_leaders[0].get("ann") is not None:
        try:
            carry_ann_pct = float(hl_leaders[0]["ann"]) * 100.0
            carry_source = "top Hyperliquid funding leader (annualized, not book carry)"
        except (TypeError, ValueError):
            carry_ann_pct = None
    if carry_ann_pct is not None and not math.isfinite(carry_ann_pct):
        carry_ann_pct, carry_source = None, None

    halt_state = "OK"
    if (base / "state" / "mainnet" / "FLATTEN").exists():
        halt_state = "FLATTEN"
    elif (base / "state" / "mainnet" / "HALT").exists():
        halt_state = "HALT"

    ux = TL.build_terminal_ux_payload(role=norm_role)
    try:
        gm_cockpit = _load_grand_main_live_cockpit(
            base, role=norm_role, total_system_wait_s=0.0 if total_system_wait_s is None else total_system_wait_s,
        )
    except Exception:
        gm_cockpit = {
            "execution_mode": "PAPER_SHADOW_ONLY",
            "live_order_capable": False,
            "fee_schedule_verified": False,
            "provenance_tier": "LOAD_ERROR",
            "enabled": False,
            "forward_active": False,
            "summary_present": False,
            "mainnet_armed": False,
            "state_dir": "state/paper/grand_main_stack",
            "engine_version": None,
            "forward_tick": {},
            "verified_study": {},
            "sleeve_hygiene": {},
            "live_target_sleeves": [],
            "hl_only_target_sleeves": [],
            "venue_split_100k": [],
            "equity_curve_tail": [],
            "pillars": [],
            "accounting_waterfall": {},
            "cost_stress_ladder": [],
            "aum_capacity": {},
            "seven_crisis_stress": {},
            "sleeves_catalog": [],
            "flagship": {"execution_mode": "PAPER_SHADOW_ONLY", "live_order_capable": False, "provenance_tier": "LOAD_ERROR"},
            "hl_only": {"execution_mode": "PAPER_SHADOW_ONLY", "live_order_capable": False, "provenance_tier": "LOAD_ERROR"},
            "forward_paper_book": {"available": False, "execution_mode": "PAPER_SHADOW_ONLY", "live_order_capable": False, "provenance_tier": "LOAD_ERROR"},
            "venue_freshness": {"available": False, "fresh_count": 0, "total_count": 0, "all_fresh": False, "venues": []},
            "unified_engines_status": {"active_count": 0, "total_count": 0, "engines": []},
            "full_system_omnibus": _parse_full_system_omnibus({}),
            "total_system_12pillar_suite": _unavailable_total_system_suite("LOAD_ERROR"),
            "flashloan_mev_suite": _unavailable_flashloan_suite("LOAD_ERROR"),
        }

    snap = _cockpit_brief_snapshot(
        gm_cockpit,
        pm,
        carry_ann_pct=carry_ann_pct,
        carry_source=carry_source,
        halt_state=halt_state,
        primary_book=prim if isinstance(prim, str) else None,
    )
    snap["stage1_live_fleet"] = _cockpit_stage1_live_fleet(base)
    brief = CD.explain_portfolio_plain_english(snap)

    res = {
        "schema_version": 1,
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "read_only": True,
        "role": norm_role,
        "mainnet_execution_policy": CD.build_mainnet_execution_policy(snap),
        "constellation": constellation,
        "venue_connectivity": vc,
        "regime_dna": regime_dna,
        "brief": brief,
        "grand_main_stack": gm_cockpit,
        "workspaces": ux["workspaces"],
        "default_workspace": ux["default_workspace"],
        "panel_modes": ux["panel_modes"],
        "default_mode": ux["default_mode"],
        "glossary": ux["glossary"],
        "alert_types": ux["alert_types"],
    }
    ts_warming = (
        isinstance(gm_cockpit.get("total_system_12pillar_suite"), dict)
        and gm_cockpit["total_system_12pillar_suite"].get("status") == "COMPUTING_CACHE"
    )
    fl_warming = (gm_cockpit.get("flashloan_mev_suite") or {}).get("status") in ("COMPUTING_CACHE", "COMPUTE_ERROR")
    if ttl_s > 0 and not (ts_warming or fl_warming):
        _cache[key] = (now_t, res)
    return res


def _cockpit_stage1_live_fleet(base: Path) -> Optional[Dict[str, Any]]:
    """Wave 59 Stage 1 live-fleet payload for the Cockpit Brief (read-only, offline, viewer-safe; never raises).

    Built by ``apex.app.war_room_data.build_stage1_live_fleet``. Any failure degrades to that module's fail-closed
    ``STAGE1_FLEET_ERROR`` payload (``runtime_available = False``), or to ``None`` when even that cannot load, so the
    brief reports the fleet as failed-closed / not loaded instead of breaking ``cockpit()``.
    """
    try:
        from . import war_room_data as WRD
    except Exception:
        return None
    try:
        fleet = WRD.build_stage1_live_fleet(base)
        if isinstance(fleet, dict):
            return fleet
    except Exception:
        pass
    try:
        return WRD._stage1_unavailable(datetime.now(timezone.utc))
    except Exception:
        return None


def _cockpit_brief_snapshot(
    gm_cockpit: Any,
    port_metrics: Any,
    *,
    carry_ann_pct: Optional[float] = None,
    carry_source: Optional[str] = None,
    halt_state: str = "OK",
    primary_book: Optional[str] = None,
) -> Dict[str, Any]:
    """Pure builder of the Cockpit Brief input snapshot (no I/O).

    The brief must never contradict the Hero rendered from ``grand_main_stack``: gross leverage and regime come
    from the same ``forward_tick`` fields the Hero shows. Fields with no measured source (net exposure, account
    margin) are passed as ``None`` and labelled unmeasured instead of a fabricated ``0.0``. When no book telemetry
    exists at all, ``book_status = "UNMEASURED"`` and the brief issues no health grade.
    """
    gm = gm_cockpit if isinstance(gm_cockpit, dict) else {}
    ft = gm.get("forward_tick") if isinstance(gm.get("forward_tick"), dict) else {}
    pmx = port_metrics if isinstance(port_metrics, dict) else {}

    def _fin(v: Any) -> Optional[float]:
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        x = float(v)
        return x if math.isfinite(x) else None

    gross = _fin(ft.get("all_exchanges_gross"))
    regime = ft.get("regime") if isinstance(ft.get("regime"), str) and ft.get("regime").strip() else None
    if gross is not None and gm.get("forward_active") is True:
        book_status = "PAPER_SHADOW_FORWARD"
        book_label = "Best Stack of Everything (paper shadow forward tick, all exchanges, separate margin)"
    elif gross is not None and gm.get("summary_present") is True:
        book_status = "OFFLINE_SUMMARY_PREVIEW"
        book_label = "Best Stack of Everything (offline verified-study telemetry, no forward tick yet)"
    else:
        book_status = "UNMEASURED"
        book_label = "No active book loaded"
        gross = None
        regime = None

    max_dd_raw = _fin(pmx.get("max_dd"))
    sharpe = _fin(pmx.get("sharpe"))
    days = pmx.get("days")
    window_days = int(days) if isinstance(days, int) and not isinstance(days, bool) and days >= 0 else None
    record_label = f"{primary_book} forward record" if primary_book else None
    return {
        "book_status": book_status,
        "book_label": book_label,
        "regime": regime,
        "gross": gross,
        "net": None,
        "margin_util_pct": None,
        "carry_ann_pct": carry_ann_pct,
        "carry_source": carry_source,
        "max_dd_pct": abs(max_dd_raw) * 100.0 if max_dd_raw is not None else None,
        "sharpe": sharpe,
        "sharpe_window_days": window_days,
        "record_source": record_label if (max_dd_raw is not None or sharpe is not None) else None,
        "halt_state": halt_state,
        "crash_exit_pct": None,
    }


def sim_studio(root: Optional[Path] = None, ttl_s: float = 60.0) -> dict:
    """Read-only Interactive Simulation & Strategy Studio payload (offline, zero live orders)."""
    from . import sim_studio_data as SSD

    base = Path(root) if root is not None else Path(".")
    key = f"sim_studio:{base.resolve()}"
    now_t = time.time()
    if ttl_s > 0:
        hit = _cache.get(key)
        if hit and now_t - hit[0] < ttl_s:
            return hit[1]
    res = SSD.build_sim_studio_defaults(root=base)
    if ttl_s > 0:
        _cache[key] = (now_t, res)
    return res


def war_room(root: Optional[Path] = None, ttl_s: float = 60.0) -> dict:
    """Read-only Executive War-Room payload (PnL Waterfall, Liquidation Clusters, AI Council, Go-Live 10-Gate Board)."""
    from . import war_room_data as WRD

    base = Path(root) if root is not None else Path(".")
    key = f"war_room:{base.resolve()}"
    now_t = time.time()
    if ttl_s > 0:
        hit = _cache.get(key)
        if hit and now_t - hit[0] < ttl_s:
            return hit[1]
    res = WRD.build_war_room_snapshot(root=base)
    if ttl_s > 0:
        _cache[key] = (now_t, res)
    return res


def ddq(root: Optional[Path] = None, ttl_s: float = 120.0) -> dict:
    """Read-only AIMA Institutional Investor DDQ JSON payload (zero secrets, strictly address-scrubbed)."""
    from . import ddq_packager as DDQ

    base = Path(root) if root is not None else Path(".")
    key = f"ddq:{base.resolve()}"
    now_t = time.time()
    if ttl_s > 0:
        hit = _cache.get(key)
        if hit and now_t - hit[0] < ttl_s:
            return hit[1]
    br = brand(path=base / "state" / "app" / "brand.json")
    res = DDQ.build_ddq_payload(root=base, brand_cfg=br)
    if ttl_s > 0:
        _cache[key] = (now_t, res)
    return res


def ddq_html(root: Optional[Path] = None, ttl_s: float = 120.0) -> str:
    """Render self-contained, zero-CDN, print/PDF-ready AIMA Institutional Investor DDQ HTML export."""
    from . import ddq_packager as DDQ

    return DDQ.render_ddq_html(ddq(root=root, ttl_s=ttl_s))


def admin_control_plane(root: Optional[Path] = None, role: str = "owner", ttl_s: float = 15.0) -> dict:
    """Strictly owner-only Super-Admin multi-tenant licensee, user-tracking & revenue dashboard payload."""
    import hashlib
    from . import admin_control_plane as ACP
    from . import remote as R

    ACP.for_viewer_guard(role)

    base = Path(root) if root is not None else Path(".")
    key = f"admin_cp:{base.resolve()}"
    now_t = time.time()
    if ttl_s > 0:
        hit = _cache.get(key)
        if hit and now_t - hit[0] < ttl_s:
            return hit[1]

    reg_dir = base / "state" / "admin_registry"
    if (reg_dir / "admin_registry.json").is_file():
        store = ACP.AdminRegistryStore(state_dir=reg_dir)
    else:
        store = ACP.build_sample_demo_registry()

    payload = ACP.build_admin_dashboard_payload(store=store, root=base, actor_role=role)

    # Attach read-only, strictly token-free local Tailscale viewer summary (never raw tokens!)
    local_viewers = []
    try:
        for v in R.viewers():
            raw_tok = str(v.get("token") or "")
            fp = hashlib.sha256(f"apex-local-viewer-v1:{raw_tok}".encode("utf-8")).hexdigest()[:16] if raw_tok else "0" * 16
            local_viewers.append({
                "name": str(v.get("name") or "team")[:48],
                "token_fingerprint": fp,
                "created": v.get("created") or v.get("at"),
                "role": "LP_READ_ONLY_VIEWER",
            })
    except Exception:
        local_viewers = []

    payload["local_viewer_links"] = {
        "count": len(local_viewers),
        "items": local_viewers,
        "remote_hosts_count": len(R.hosts()),
    }
    ACP.assert_no_secrets(payload)

    if ttl_s > 0:
        _cache[key] = (now_t, payload)
    return payload


def arsenal(root: Optional[Path] = None, ttl_s: float = 600.0) -> dict:
    """Read-only Complete Old + New Strategy Arsenal, APEX Prime v3 Super-Stack & 10-Pillar Certification payload."""
    from . import arsenal_data as ARD

    base = Path(root) if root is not None else Path(".")
    key = f"arsenal:{base.resolve()}"
    now_t = time.time()
    if ttl_s > 0:
        hit = _cache.get(key)
        if hit and now_t - hit[0] < ttl_s:
            return hit[1]
    res = ARD.build_arsenal_payload(root=base)
    if ttl_s > 0:
        _cache[key] = (now_t, res)
    return res


def options_surface(root: Optional[Path] = None, ttl_s: float = 60.0) -> dict:
    """Read-only Live Gatheral SVI Options Volatility Surface & Funding-Financed Tail-Crash Insurance payload."""
    from . import arsenal_data as ARD

    base = Path(root) if root is not None else Path(".")
    key = f"options_surface:{base.resolve()}"
    now_t = time.time()
    if ttl_s > 0:
        hit = _cache.get(key)
        if hit and now_t - hit[0] < ttl_s:
            return hit[1]
    res = ARD.build_options_surface_payload(root=base)
    if ttl_s > 0:
        _cache[key] = (now_t, res)
    return res


def venue_connectivity(root: Optional[Path] = None, ttl_s: float = 30.0) -> dict:
    """Read-only 4-layer Multi-Venue Connectivity & Adapter Verification payload (11 venues + CCXT 108+ cluster)."""
    from . import venue_connectivity as VC

    base = Path(root) if root is not None else Path(".")
    key = f"venue_connectivity:{base.resolve()}"
    now_t = time.time()
    if ttl_s > 0:
        hit = _cache.get(key)
        if hit and now_t - hit[0] < ttl_s:
            return hit[1]
    xm = cross_venue_matrix(venues_dir=base / "data" / "venues" / "funding", ttl_s=max(ttl_s, 30.0))
    res = VC.build_venue_connectivity_payload(
        root=base,
        cross_venue_matrix=xm,
        accounts_data=accounts(),
        clock_data=clock(),
        stops_data=stops(),
        intafaced_mm=intafaced_mm(root=base),
    )
    if ttl_s > 0:
        _cache[key] = (now_t, res)
    return res


def predictions(root: Optional[Path] = None, ttl_s: float = 60.0) -> dict:
    """Read-only Live Predictions, On-Disk Forward Desk & Multi-Stack Equity/Correlation Telemetry payload."""
    from . import predictions_data as PD

    base = Path(root) if root is not None else Path(".")
    key = f"predictions:{base.resolve()}"
    now_t = time.time()
    if ttl_s > 0:
        hit = _cache.get(key)
        if hit and now_t - hit[0] < ttl_s:
            return hit[1]
    res = PD.build_predictions_and_performance_payload(root=base)
    if ttl_s > 0:
        _cache[key] = (now_t, res)
    return res


def page() -> dict:
    from .. import runner_names as rn
    from ..trials import REGISTRY_TRIALS
    liq = _read(LIQ)
    out = {"at": datetime.now(timezone.utc).isoformat(), "venues": venues(),
           "liquidation": liq or None, "clone_groups": clone_groups(),
           "runners": {"stack": list(rn.STACK_RUNNERS), "paper": list(rn.PAPER_RUNNERS)}, "trials": REGISTRY_TRIALS}
    for k, fn in (("stops", stops), ("clock", clock), ("accounts", accounts), ("ledger", ledger),
                  ("shock_recorder", shock_recorder), ("evidence_sizing", evidence_sizing), ("oms_switches", oms_switches),
                  ("brand", brand), ("cross_venue_matrix", cross_venue_matrix), ("intafaced_mm", intafaced_mm),
                  ("investor_tearsheet", investor_tearsheet), ("port_analytics", port_analytics), ("themes", themes)):
        try:                                              # one unreadable part costs that panel, not the page
            out[k] = fn()
        except Exception as e:
            out[k] = {"error": f"{type(e).__name__}: {str(e)[:160]}"}
    return out
