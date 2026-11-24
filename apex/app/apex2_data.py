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
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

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
    ("CARRY_NET_CAPS", "B6", "Enforce net dollar & alt caps on carry sleeve"),
    ("STEPPED_REENTRY", "B8", "Step re-entry inside turnover cap after flatten"),
    ("CANONICAL_SPOT_ONLY", "S10", "Reject non-canonical wrapped spot pairs & >5% depegs"),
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


def _load_grand_main_live_cockpit(base: Path, role: str = "owner") -> Dict[str, Any]:
    """Read-only loader for Wave 20 Grand All-Waves Combined Main Super-Stack (summary + live forward shadow).

    Never fabricates missing state, never reads secrets, never imports live execution engines,
    strictly PAPER_SHADOW_ONLY (live_order_capable=False), and strictly RFC-8259 JSON safe (no NaN / Inf).
    """
    gm_dir = base / "state" / "paper" / "grand_main_stack"
    enabled = (gm_dir / "ENABLED").is_file()
    fwd_p = gm_dir / "forward_shadow_latest.json"
    sum_p = gm_dir / "grand_main_summary.json"
    cfg_p = base / "state" / "mainnet" / "config.json"
    mainnet_armed = (base / "state" / "mainnet" / "ARMED").is_file()
    is_owner = str(role or "").lower() not in ("viewer", "lp", "read_only", "readonly")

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
    if fwd_p.is_file():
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
    }
    if is_owner and hl_active_cap is not None:
        out["owner_mainnet_cap_usd"] = hl_active_cap
    return out


# ------------------------------------------------------------------------------------------------ Sprint 13: Flagship WOW Terminal read-only payloads
def cockpit(root: Optional[Path] = None, role: str = "owner", ttl_s: float = 30.0) -> dict:
    """Read-only Visual Intelligence Cockpit payload (Venue Constellation, Regime DNA, 5-Second Brief, Workspaces, Glossary)."""
    from . import cockpit_data as CD
    from . import terminal_layouts as TL

    base = Path(root) if root is not None else Path(".")
    norm_role = "viewer" if str(role or "").lower() in ("viewer", "lp", "read_only", "readonly") else "owner"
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
        gm_cockpit = _load_grand_main_live_cockpit(base, role=norm_role)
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
        }

    snap = _cockpit_brief_snapshot(
        gm_cockpit,
        pm,
        carry_ann_pct=carry_ann_pct,
        carry_source=carry_source,
        halt_state=halt_state,
        primary_book=prim if isinstance(prim, str) else None,
    )
    brief = CD.explain_portfolio_plain_english(snap)

    res = {
        "schema_version": 1,
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "read_only": True,
        "role": norm_role,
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
    if ttl_s > 0:
        _cache[key] = (now_t, res)
    return res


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
