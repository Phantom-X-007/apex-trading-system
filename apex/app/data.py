"""Readers for the Control Center. Read-only: nothing here writes outside state/app.

Every reader works from what the runners, scorers and loops already leave on disk, so the app shows exactly what the
system itself sees. A missing or unreadable file is reported as missing, never guessed.
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
STATE = ROOT / "state"
EXEC = STATE / "hl_core_exec"
TESTNET = STATE / "testnet"
APP = STATE / "app"
TESTNET_SUB = "testnet"
RUNNER_ORDER = ("paper", "stack", "stack_c", "stack_n", "stack_max", "stack_lab", "stack_max_1k", "stack_all")
TESTNET_RUNNERS = ("stack", "stack_c", "stack_n", "stack_max", "stack_lab", "stack_max_1k", "stack_all")
LOOPS = ("stack_testnet", "fast_watch", "hl_outcomes_trades", "hl_outcomes_record")
LOOP_LABEL = {"stack_testnet": "Testnet copy", "fast_watch": "5-minute limit watch", "hl_outcomes_trades": "Outcome trade feed",
              "hl_outcomes_record": "Outcome book recorder"}
TASKS = ("APEX fund", "APEX crypto paper book", "APEX keepalive", "APEX recorder", "APEX outcomes", "APEX outcome trades")
TAPE_KINDS = ("bbo", "book", "ctx", "trades")
BOOKS = {"fund": STATE / "fund", "crypto_book": STATE / "crypto_book"}

# Never shown, whatever asks: the testnet key file and anything that looks like a key.
SECRET_FILES = {"run.ps1", ".env", "token"}
_SECRET_RE = [
    (re.compile(r"(?i)(HL_TESTNET_KEY|_KEY|SECRET|TOKEN|PASSWORD|API_KEY)(\s*[=:]\s*)(\"?)[^\s\"']{8,}"), r"\1\2\3[redacted]"),
    (re.compile(r"\b0x[0-9a-fA-F]{64}\b"), "0x[redacted-64-hex]"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"), "sk-[redacted]"),
]


def redact(text: str) -> str:
    for rx, rep in _SECRET_RE:
        text = rx.sub(rep, text)
    return text


# ------------------------------------------------------------------------------------------------ small helpers
def now_utc() -> float:
    return time.time()


def iso_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())


def jload(p: Path) -> dict:
    try:
        d = json.loads(Path(p).read_text(encoding="utf-8"))
        return d if isinstance(d, (dict, list)) else {}
    except (OSError, ValueError):
        return {}


def text(p: Path, limit: int = 4000) -> Optional[str]:
    try:
        return Path(p).read_text(encoding="utf-8", errors="replace")[:limit]
    except OSError:
        return None


def mtime(p: Path) -> Optional[float]:
    try:
        return Path(p).stat().st_mtime
    except OSError:
        return None


def age_s(p: Path) -> Optional[float]:
    m = mtime(p)
    return None if m is None else max(0.0, now_utc() - m)


def parse_ts(s: Any) -> Optional[float]:
    """Epoch seconds from the ISO stamps the system writes. Stamps without a zone are UTC (every writer here uses UTC)."""
    if not s or not isinstance(s, str):
        return None
    from datetime import datetime, timezone
    t = s.strip().replace("Z", "+00:00")
    if " " in t and "T" not in t:
        t = t.replace(" ", "T", 1)
    try:
        d = datetime.fromisoformat(t)
    except ValueError:
        try:
            d = datetime.fromisoformat(t[:19])
        except ValueError:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.timestamp()


def age_of(stamp: Any) -> Optional[float]:
    t = parse_ts(stamp)
    return None if t is None else now_utc() - t


def tail_lines(p: Path, n: int = 200, max_bytes: int = 2_000_000) -> List[str]:
    """The last n lines without reading a large file whole."""
    try:
        with open(p, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            block, data = 65536, b""
            pos = size
            while pos > 0 and data.count(b"\n") <= n and size - pos < max_bytes:
                step = min(block, pos)
                pos -= step
                f.seek(pos)
                data = f.read(step) + data
        lines = data.decode("utf-8", errors="replace").splitlines()
        if pos > 0 and lines:
            lines = lines[1:]                     # the first is probably cut
        return lines[-n:]
    except OSError:
        return []


def tail_jsonl(p: Path, n: int = 100) -> List[dict]:
    out = []
    for line in tail_lines(p, n):
        try:
            rec = json.loads(line)
            if isinstance(rec, dict):
                out.append(rec)
        except ValueError:
            continue
    return out


def fnum(v, d: Optional[float] = None) -> Optional[float]:
    try:
        x = float(v)
        return x if math.isfinite(x) else d
    except (TypeError, ValueError):
        return d


class Cache:
    """Values recomputed when their time-to-live passes or a watched file changes."""

    def __init__(self):
        self._d: Dict[str, Tuple[float, Any, Any]] = {}
        self._lock = threading.Lock()

    def get(self, key: str, ttl: float, fn: Callable[[], Any], watch: Optional[List[Path]] = None):
        sig = tuple(mtime(p) for p in watch) if watch else None
        with self._lock:
            hit = self._d.get(key)
        if hit and now_utc() - hit[0] < ttl and (sig is None or hit[2] == sig):
            return hit[1]
        val = fn()
        with self._lock:
            self._d[key] = (now_utc(), val, sig)
        return val


CACHE = Cache()


# ------------------------------------------------------------------------------------------------ health (hl_status)
class Health:
    """hl_status.check() in the background: it reads the tape and every scorer (about 5-10 s), so the page never waits on it."""

    def __init__(self, every_s: float = 90.0):
        self.every_s = every_s
        self.result: dict = {"lines": [], "bad": [], "at": None, "took_s": None, "error": None, "running": False}
        self._lock = threading.Lock()
        self._kick = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="apex-health", daemon=True)
            self._thread.start()

    def refresh(self):
        self._kick.set()

    def _loop(self):
        while True:
            self.run_once()
            self._kick.wait(self.every_s)
            self._kick.clear()

    def run_once(self):
        with self._lock:
            self.result["running"] = True
        t0 = time.monotonic()
        try:
            from apex import hl_status
            lines, bad = hl_status.check()
            res = {"lines": [redact(x) for x in lines], "bad": [redact(x) for x in bad], "error": None}
        except Exception as e:                    # a broken check is itself the news
            res = {"lines": [], "bad": [f"hl_status.check failed: {type(e).__name__}: {e}"], "error": f"{type(e).__name__}: {e}"}
        res.update(at=iso_now(), took_s=round(time.monotonic() - t0, 2), running=False)
        with self._lock:
            self.result = res

    def get(self) -> dict:
        with self._lock:
            return dict(self.result)


HEALTH = Health()


def health_blocks(lines: List[str]) -> List[dict]:
    """hl_status's lines grouped: each unindented line is a heading, the indented ones under it are its detail."""
    blocks: List[dict] = []
    for ln in lines:
        if not ln.strip():
            continue
        if ln.startswith(" ") and blocks:
            blocks[-1]["detail"].append(ln.strip())
        else:
            head, _, rest = ln.partition(": ")
            if not rest:
                head, rest = ln, ""
            blocks.append({"title": head.strip(), "text": rest.strip(), "detail": []})
    for b in blocks:
        t = b["title"].lower()
        b["group"] = ("runner" if t.startswith("runner") else "books" if "paper" in t and "book" in t or t.startswith("paper scoring")
                      else "tape" if "tape" in t or "recorder" in t else "forward")
    return blocks


# ------------------------------------------------------------------------------------------------ runners
def runner_names() -> List[str]:
    if not EXEC.exists():
        return []
    present = [p.name for p in EXEC.iterdir() if p.is_dir()]
    return [r for r in RUNNER_ORDER if r in present] + sorted(r for r in present if r not in RUNNER_ORDER)


def runner_dir(name: str) -> Path:
    """name is 'stack_max' or 'stack_max/testnet'. Anything else is refused."""
    base, _, sub = name.partition("/")
    if base not in runner_names() or (sub and sub != TESTNET_SUB):
        raise KeyError(f"unknown runner {name!r}")
    return EXEC / base / sub if sub else EXEC / base


def _positions(venue: dict, marks: Optional[Dict[str, float]] = None, equity: Optional[float] = None) -> List[dict]:
    qty = venue.get("qty") or {}
    px = dict(venue.get("px") or {})
    if marks:
        px.update({k: v for k, v in marks.items() if v})
    eq = equity if equity is not None else fnum(venue.get("equity"))
    rows = []
    for coin, q in qty.items():
        q = fnum(q, 0.0)
        p = fnum(px.get(coin))
        if not q:
            continue
        notional = q * p if p is not None else None
        rows.append({"coin": coin, "qty": q, "px": p, "notional": notional, "weight": (notional / eq) if (notional is not None and eq) else None,
                     "side": "long" if q > 0 else "short", "venue": "xyz" if coin.startswith("xyz:") else ("outcome" if coin.startswith("#") else "crypto")})
    rows.sort(key=lambda r: -abs(r["notional"] or 0))
    return rows


def _exposure(rows: List[dict], equity: Optional[float]) -> dict:
    long_ = sum(r["notional"] for r in rows if r["notional"] and r["notional"] > 0)
    short = sum(-r["notional"] for r in rows if r["notional"] and r["notional"] < 0)
    eq = equity or 0
    return {"long": long_, "short": short, "gross": long_ + short, "net": long_ - short, "n": len(rows),
            "gross_x": (long_ + short) / eq if eq else None, "net_x": (long_ - short) / eq if eq else None}


def _journal_curve(p: Path, max_points: int = 1500) -> Tuple[List[list], List[dict]]:
    """Equity points [epoch_ms, equity] from a runner journal, and its cycle records (compact)."""
    def build():
        curve, cycles = [], []
        try:
            with open(p, encoding="utf-8") as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    t = parse_ts(r.get("ran"))
                    eq = fnum(r.get("equity"))
                    if t and eq:
                        curve.append([int(t * 1000), round(eq, 2)])
                    fills = r.get("fills") or []
                    cycles.append({"ran": r.get("ran"), "cycle": r.get("cycle"), "status": r.get("status"), "venue": r.get("venue"), "equity": eq,
                                   "reason": r.get("reason"), "orders": len(r.get("orders") or []), "fills_ok": sum(1 for x in fills if x.get("ok")),
                                   "failed": r.get("failed") or 0, "flatten": r.get("flatten"), "hedge_gap": r.get("hedge_gap"),
                                   "slippage_bp": r.get("slippage_bp"), "notes": [redact(str(n)) for n in (r.get("notes") or [])][:8],
                                   "risk_notes": [str(n) for n in (r.get("risk_notes") or [])][:8],
                                   "blocked": sorted(((r.get("gate") or {}).get("blocked") or {}).keys())})
        except OSError:
            pass
        if len(curve) > max_points:
            step = len(curve) / max_points
            curve = [curve[int(i * step)] for i in range(max_points)] + [curve[-1]]
        return curve, cycles
    return CACHE.get(f"journal:{p}", 30, build, watch=[p])


def _dd(curve: List[list]) -> Optional[float]:
    hi, worst = None, 0.0
    for _, v in curve:
        hi = v if hi is None else max(hi, v)
        if hi:
            worst = max(worst, 1 - v / hi)
    return worst if curve else None


def runner_summary(name: str) -> dict:
    d = runner_dir(name)
    testnet = name.endswith("/" + TESTNET_SUB)
    last = jload(d / "last_run.json")
    risk = jload(d / "risk.json")
    fast = jload(d / "last_fast.json")
    watch = jload(d / "last_watch.json")
    gate = jload(d / "order_gate.json")
    curve, cycles = _journal_curve(d / "journal.jsonl")
    venue = jload(d / "paper_venue.json") if not testnet else {}
    start_eq = curve[0][1] if curve else None
    baseline = None
    if testnet:
        # The account was funded after its first passes; the gap measurement names the comparable start. Before it, deposits are not returns.
        gap = jload(d / "gap.json")
        t0, e0 = parse_ts(gap.get("from")), fnum(gap.get("testnet_equity_from"))
        if t0 and e0:
            curve = [p for p in curve if p[0] >= t0 * 1000] or curve
            start_eq, baseline = e0, gap.get("from")
    eq_now = fnum(fast.get("equity")) or (curve[-1][1] if curve else None) or fnum(venue.get("equity"))
    peak = max([fnum(risk.get("peak"), 0.0) or 0.0] + [v for _, v in curve] + ([eq_now] if eq_now else [])) or None
    day_start = fnum(risk.get("day_start")) if risk.get("day") == time.strftime("%Y-%m-%d", time.gmtime()) else None
    out = {
        "name": name, "testnet": testnet, "base": name.split("/")[0], "baseline_from": baseline,
        "equity": eq_now, "start_equity": start_eq, "peak": peak,
        "return": (eq_now / start_eq - 1) if (eq_now and start_eq) else None,
        "drawdown": fnum(fast.get("drawdown")) if fast.get("drawdown") is not None else ((1 - eq_now / peak) if (eq_now and peak) else None),
        "day_pnl": (eq_now - day_start) if (eq_now and day_start) else None,
        "day_return": (eq_now / day_start - 1) if (eq_now and day_start) else None,
        "max_dd": _dd(curve),
        "margin_use": fnum(fast.get("margin_use")) if fast.get("margin_use") is not None else fnum(last.get("margin_use")),
        "funding_paid": fnum(last.get("funding_paid")),
        "hedge_gap": fnum(last.get("hedge_gap")),
        "status": last.get("status"), "trigger": last.get("trigger"), "ran": last.get("ran"), "last_traded": last.get("last_traded"),
        "ran_age_s": age_of(last.get("ran")), "traded_age_s": age_of(last.get("last_traded") or last.get("ran")),
        "notes": [redact(str(x)) for x in (last.get("notes") or [])],
        "funding_stopped": last.get("funding_stopped") or [], "net_cap": last.get("net_cap"), "fade_legs": last.get("fade_legs"),
        "fast": {"ran": fast.get("ran"), "age_s": age_of(fast.get("ran")), "status": fast.get("status"), "reasons": fast.get("reasons") or [],
                 "day_loss": fnum(fast.get("day_loss"))},
        "watch": {"ran": watch.get("ran"), "age_s": age_of(watch.get("ran")), "no_price": watch.get("no_price") or []},
        "gate": gate, "tripped": risk.get("tripped"),
        "flags": {"HALT": (d / "HALT").exists(), "FLATTEN": (d / "FLATTEN").exists(), "REFUSED": (d / "REFUSED").exists() if testnet else False},
        "has_testnet": (EXEC / name.split("/")[0] / TESTNET_SUB).is_dir() and not testnet,
        "curve": curve, "cycles_n": len(cycles), "failed_recent": sum(c["failed"] for c in cycles[-24:]),
    }
    return out


def runner_detail(name: str) -> dict:
    d = runner_dir(name)
    s = runner_summary(name)
    testnet = s["testnet"]
    curve, cycles = _journal_curve(d / "journal.jsonl")
    if testnet:
        owned = jload(d / "owned.json")
        marks = {}
        last_rec = tail_jsonl(d / "journal.jsonl", 3)
        for r in reversed(last_rec):
            m = (r.get("marks") or {})
            if m:
                marks = {**(m.get("mainnet") or {}), **(m.get("testnet") or {})}
                break
        real = _positions({"qty": owned.get("perp") or {}, "px": {}}, marks, s["equity"])
        for r in real:
            r["leg"] = "real"
        shadow_v = jload(d / "shadow" / "paper_venue.json")
        shadow = _positions(shadow_v, marks or None, s["equity"])
        for r in shadow:
            r["leg"] = "shadow"
        positions = real + shadow
        s["owned_at"] = owned.get("at")
        s["shadow_equity"] = fnum(shadow_v.get("equity"))
    else:
        venue = jload(d / "paper_venue.json")
        positions = _positions(venue, None, s["equity"])
        s["funding_paid_total"] = fnum(venue.get("funding_paid"))
    spot = jload(d / "paper_spot.json") if not testnet else jload(d / "shadow" / "paper_spot.json")
    sq = fnum(spot.get("qty"), 0.0)
    if sq:
        hype = next((p["px"] for p in positions if p["coin"] == "HYPE" and p["px"]), None)
        n = sq * hype if hype else None
        positions.append({"coin": "HYPE spot", "qty": sq, "px": hype, "notional": n, "weight": (n / s["equity"]) if (n is not None and s["equity"]) else None,
                          "side": "long" if sq > 0 else "short", "venue": "spot", "leg": "shadow" if testnet else None})
        positions.sort(key=lambda r: -abs(r["notional"] or 0))
    s.update({
        "positions": positions, "exposure": _exposure(positions, s["equity"]),
        "spot": spot, "cycles": cycles[-120:][::-1],
        "tickets": [redact(x) for x in tail_lines(d / "tickets.log", 160)],
        "last_run": {k: v for k, v in jload(d / "last_run.json").items() if k not in ("extra_applied",)},
        "extra_applied": jload(d / "last_run.json").get("extra_applied") or {},
        "funding_stop": jload(d / "funding_stop.json"),
        "fade_legs_detail": jload(d / "fade_legs.json"),
        "files": sorted(p.name for p in d.iterdir() if p.is_file() and p.name not in SECRET_FILES) if d.exists() else [],
    })
    return s


def runners_overview() -> List[dict]:
    out = []
    for n in runner_names():
        try:
            r = runner_summary(n)
            r["curve"] = r["curve"][-400:]
            out.append(r)
            if r["has_testnet"]:
                t = runner_summary(n + "/" + TESTNET_SUB)
                t["curve"] = t["curve"][-400:]
                out.append(t)
        except Exception as e:
            out.append({"name": n, "error": f"{type(e).__name__}: {e}"})
    return out


# ------------------------------------------------------------------------------------------------ testnet
def _first_line(p: Path) -> Optional[str]:
    t = text(p, 200)
    return t.strip().splitlines()[0].strip() if t and t.strip() else None


def testnet_address() -> Optional[str]:
    """The testnet account's public address (on chain, not a secret), from the startup check's log."""
    for r in reversed(tail_jsonl(STATE / "testnet_check" / "log.jsonl", 20)):
        a = r.get("account")
        if isinstance(a, str) and re.fullmatch(r"0x[0-9a-fA-F]{40}", a):
            return a
    return None


def testnet() -> dict:
    runner = _first_line(TESTNET / "runner.txt")
    gear_raw = _first_line(TESTNET / "gear.txt")
    gear = fnum(gear_raw)
    out = {
        "runner": runner, "runner_valid": runner in TESTNET_RUNNERS, "runners": list(TESTNET_RUNNERS),
        "gear": gear if gear and 1 <= gear <= 5 else 1.0, "gear_raw": gear_raw, "gear_max": 5.0,
        "flags": {"RESTART": (TESTNET / "RESTART").exists(), "FORCE": (TESTNET / "FORCE").exists()},
        "configured": (TESTNET / "run.ps1").exists(),                    # only whether it exists: it is never read here
        "address": testnet_address(),
        "keepalive": [redact(x) for x in tail_lines(TESTNET / "keepalive.log", 40)],
        "loop_log": [redact(x)[:600] for x in tail_lines(TESTNET / "loop.log", 30)],
        "copies": [],
    }
    for n in runner_names():
        sub = EXEC / n / TESTNET_SUB
        if not sub.is_dir():
            continue
        st = jload(sub / "testnet_status.json")
        out["copies"].append({"runner": n, "status": st.get("status"), "ran": st.get("ran"), "handover": jload(sub / "handover.json") or None,
                              "handed_over": (sub / "owned.handed_over.json").exists() and not (sub / "owned.json").exists(),
                              "refused": text(sub / "REFUSED", 600)})
    if runner and (EXEC / runner / TESTNET_SUB).is_dir():
        sub = EXEC / runner / TESTNET_SUB
        st = jload(sub / "testnet_status.json")
        out["status"] = st
        out["gap"] = jload(sub / "gap.json")
        out["refused"] = text(sub / "REFUSED", 2000)
        out["no_book"] = jload(sub / "no_book.json")
        out["handover"] = jload(sub / "handover.json")
        out["fills"] = list(reversed(tail_jsonl(EXEC / runner / "testnet_fills.jsonl", 150)))
        out["skipped"] = list(reversed(tail_jsonl(EXEC / runner / "testnet_skipped.jsonl", 80)))
        fills_ok = [f for f in out["fills"] if f.get("ok")]
        sl = [fnum(f.get("slippage_bp")) for f in fills_ok if fnum(f.get("slippage_bp")) is not None]
        fees = [fnum(f.get("fee"), 0.0) for f in fills_ok]
        out["fill_stats"] = {"n": len(out["fills"]), "ok": len(fills_ok), "failed": len(out["fills"]) - len(fills_ok),
                             "avg_slip_bp": (sum(sl) / len(sl)) if sl else None, "fees": sum(fees)}
        out["summary"] = runner_summary(runner + "/" + TESTNET_SUB)
    prof = sorted((ROOT / "reports").glob("testnet_profitability_*.json"))
    if prof:
        out["profitability"] = {"file": prof[-1].name, "data": jload(prof[-1])}
    return out


_LIVE_LOCK = threading.Lock()


def live_testnet_account(post=None) -> dict:
    """The testnet account straight from Hyperliquid's public info endpoint (no key, no signing). Cached 15 s."""
    addr = testnet_address()
    if not addr:
        return {"ok": False, "error": "no testnet address recorded (state/testnet_check/log.jsonl)"}

    def fetch():
        import urllib.request
        body = json.dumps({"type": "clearinghouseState", "user": addr}).encode()
        req = urllib.request.Request("https://api.hyperliquid-testnet.xyz/info", data=body, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                d = json.loads(r.read())
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}", "at": iso_now()}
        ms = d.get("marginSummary") or {}
        pos = []
        for ap in d.get("assetPositions") or []:
            p = ap.get("position") or {}
            pos.append({"coin": p.get("coin"), "qty": fnum(p.get("szi")), "entry": fnum(p.get("entryPx")), "value": fnum(p.get("positionValue")),
                        "upnl": fnum(p.get("unrealizedPnl")), "lev": (p.get("leverage") or {}).get("value"), "lev_type": (p.get("leverage") or {}).get("type"),
                        "liq": fnum(p.get("liquidationPx")), "margin": fnum(p.get("marginUsed")),
                        "funding_since_open": fnum(((p.get("cumFunding") or {}).get("sinceOpen")))})
        pos.sort(key=lambda r: -abs(r["value"] or 0))
        return {"ok": True, "at": iso_now(), "account_value": fnum(ms.get("accountValue")), "margin_used": fnum(ms.get("totalMarginUsed")),
                "ntl": fnum(ms.get("totalNtlPos")), "withdrawable": fnum(d.get("withdrawable")), "positions": pos,
                "upnl": sum(p["upnl"] or 0 for p in pos)}
    with _LIVE_LOCK:
        return CACHE.get("live_testnet", 15, fetch)


# ------------------------------------------------------------------------------------------------ fund and crypto book
def _decisions_curve(p: Path) -> Tuple[List[list], List[dict]]:
    def build():
        curve, recent = [], []
        try:
            with open(p, encoding="utf-8") as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if r.get("event") != "cycle":
                        continue
                    t, eq = parse_ts(r.get("ts")), fnum(r.get("equity"))
                    if t and eq:
                        curve.append([int(t * 1000), round(eq, 2)])
                    recent.append(r)
                    recent = recent[-60:]
        except OSError:
            pass
        return curve, recent
    return CACHE.get(f"decisions:{p}", 60, build, watch=[p])


def _crypto_curve(p: Path) -> Tuple[List[list], List[dict]]:
    def build():
        curve, recent = [], []
        try:
            with open(p, encoding="utf-8") as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    t = parse_ts(r.get("ts") or r.get("t") or r.get("ran"))
                    eq = fnum(r.get("equity"))
                    if t and eq:
                        curve.append([int(t * 1000), round(eq, 2)])
                        recent.append(r)
                        recent = recent[-60:]
        except OSError:
            pass
        return curve, recent
    return CACHE.get(f"crypto:{p}", 60, build, watch=[p])


def book(name: str) -> dict:
    if name not in BOOKS:
        raise KeyError(f"unknown book {name!r}")
    d = BOOKS[name]
    health = jload(d / "health.json")
    venue = jload(d / ("paper_venue.json" if name == "fund" else "paper.json"))
    st = jload(d / "state.json") if name == "fund" else venue
    control = jload(d / "control" / "control.json")
    if name == "fund":
        curve, recent = _decisions_curve(d / "decisions.jsonl")
    else:
        curve, recent = _crypto_curve(d / "journal.jsonl")
    eq = fnum(venue.get("equity"))
    peak = fnum(st.get("peak"))
    day_start = fnum(st.get("day_start")) if st.get("day") == time.strftime("%Y-%m-%d", time.gmtime()) else None
    pos = _positions(venue, None, eq)
    done = []
    for f in sorted((d / "control" / "commands" / "done").glob("*.json"), key=lambda p: mtime(p) or 0)[-30:][::-1]:
        done.append({"file": f.name, "at": mtime(f), **jload(f)})
    pending = [{"file": f.name, **jload(f)} for f in sorted((d / "control" / "commands").glob("*.json"))]
    last = recent[-1] if recent else {}
    return {
        "name": name, "equity": eq, "peak": peak, "start_equity": curve[0][1] if curve else None,
        "drawdown": (1 - eq / peak) if (eq and peak) else None, "day_pnl": (eq - day_start) if (eq and day_start) else None,
        "day_return": (eq / day_start - 1) if (eq and day_start) else None, "max_dd": _dd(curve),
        "return": (eq / curve[0][1] - 1) if (eq and curve) else None,
        "health": health, "health_age_s": age_of(health.get("last_ok")), "state": st if name == "fund" else {k: venue.get(k) for k in ("peak", "day", "day_start", "fees", "funding_paid", "last_bar", "funding_through")},
        "funding_paid": fnum(venue.get("funding_paid")),
        "control": control or {"paused": False, "level": 0, "size_multiplier": 1.0, "disabled_symbols": [], "disabled_strategies": [], "note": "no control.json yet: defaults"},
        "positions": pos, "exposure": _exposure(pos, eq), "curve": curve[-2000:],
        "last_cycle": _compact_cycle(last) if name == "fund" else {k: last.get(k) for k in list(last)[:30] if not isinstance(last.get(k), (dict, list)) or k in ("weights", "notes", "warnings")},
        "recent": [_compact_cycle(r) for r in recent[-30:]][::-1] if name == "fund" else [{k: (v if not isinstance(v, (dict, list)) else None) for k, v in r.items()} for r in recent[-30:]][::-1],
        "commands_done": done, "commands_pending": pending,
        "strategies": ["xs_carry", "xs_mom", "ts_trend"],
    }


def _compact_cycle(r: dict) -> dict:
    if not r:
        return {}
    pods = r.get("pods") or {}
    risk = r.get("risk") or {}
    ex = r.get("execution") or r.get("exec") or {}
    return {"ts": r.get("ts"), "cycle_id": r.get("cycle_id"), "equity": r.get("equity"), "level": r.get("level"), "data_age_h": r.get("data_age_h"),
            "funding_paid": r.get("funding_paid"), "budgets": pods.get("budgets"), "leverage": pods.get("leverage"), "pod_notes": pods.get("notes"),
            "gross": (r.get("book") or {}).get("gross"), "approved": risk.get("approved"), "reason": risk.get("reason"), "risk_notes": risk.get("notes"),
            "orders": len(ex.get("orders") or []) if isinstance(ex, dict) else None}


# ------------------------------------------------------------------------------------------------ scoring, estate, research
# The verdict windows, as apex.dashboard reads them: hl_shadow core books judge at 12 weeks, binance_carry at 52, estate rules at 26.
CORE_WEEKS, CARRY_WEEKS, ESTATE_WEEKS, XYZ_DEFAULT_WEEKS = 12, 52, 26, 26


def _due(start: Optional[str], weeks: float) -> Optional[str]:
    t = parse_ts(start)
    return time.strftime("%Y-%m-%d", time.gmtime(t + weeks * 7 * 86400)) if t else None


def _daily_curve(p: Path) -> List[list]:
    """A paper book's growth of 1 from its daily net returns."""
    def build():
        try:
            import pandas as pd
            d = pd.read_parquet(p)
        except Exception:
            return []
        if d.empty:
            return []
        r = d["net"] if "net" in d.columns else d.iloc[:, 0]
        eq = (1 + r.astype(float).fillna(0.0)).cumprod()
        out = []
        for i, v in eq.items():
            try:
                t = pd.Timestamp(i)
                t = t.tz_localize("UTC") if t.tzinfo is None else t
                out.append([int(t.timestamp() * 1000), float(v)])
            except (ValueError, TypeError):
                continue
        return out
    return CACHE.get(f"daily:{p}", 300, build, watch=[p])


def paper_books() -> dict:
    def build():
        from apex import hl_status as hs
        try:
            from apex.fund.xyz_shadow import WEEKS as XW
            xw = dict(XW)
        except Exception:
            xw = {}
        shadow = ROOT / hs.SHADOW
        s, xyz = jload(shadow / "summary.json"), jload(shadow / "xyz_summary.json")
        rows, missing = [], [str(p.relative_to(ROOT)) for p, d in ((shadow / "summary.json", s), (shadow / "xyz_summary.json", xyz)) if not d]
        for group, src, names in (("core", s, hs.BOOKS), ("builder", xyz, hs.XYZ_BOOKS)):
            for b in names:
                x = src.get(b)
                if not isinstance(x, dict):
                    continue
                weeks = (CARRY_WEEKS if "t" in x else CORE_WEEKS) if group == "core" else xw.get(b, XYZ_DEFAULT_WEEKS)
                rows.append({"name": b, "group": group, "verdict": x.get("verdict", "?"), "weeks": x.get("weeks", 0), "total_return": x.get("total_return"),
                             "ann_return": x.get("ann_return"), "max_dd": x.get("max_dd"), "worst_day": x.get("worst_day"), "t": x.get("t"),
                             "start": src.get("start"), "verdict_weeks": weeks, "verdict_due": _due(src.get("start"), weeks),
                             "curve": _daily_curve(shadow / f"{b}_daily.parquet")})
        return {"books": rows, "missing": missing, "ran": s.get("ran"), "ran_age_s": age_of(s.get("ran")), "start": s.get("start"),
                "xyz_ran": xyz.get("ran"), "xyz_ran_age_s": age_of(xyz.get("ran"))}
    return CACHE.get("paper_books", 120, build, watch=[STATE / "fund" / "hl_shadow" / "summary.json", STATE / "fund" / "hl_shadow" / "xyz_summary.json"])


def estate() -> dict:
    def build():
        e = jload(STATE / "fund" / "estate_shadow" / "summary.json")
        rules = []
        for k, v in (e.get("rules") or {}).items():
            rules.append({"name": k, "cluster": v.get("cluster"), "start": v.get("start"), "weeks": v.get("weeks", 0), "verdict": v.get("verdict", "error"),
                          "closed": v.get("closed"), "open": v.get("open"), "coins": v.get("coins"), "total_net": v.get("total_net"), "sharpe": v.get("sharpe"),
                          "mean_net_bp": v.get("mean_net_bp"), "design": v.get("design", ""), "error": v.get("error"), "verdict_due": _due(v.get("start"), ESTATE_WEEKS)})
        return {"ran": e.get("ran"), "ran_age_s": age_of(e.get("ran")), "last_bar": e.get("last_bar"), "rules": rules}
    return CACHE.get("estate", 120, build, watch=[STATE / "fund" / "estate_shadow" / "summary.json"])


def ledger_clusters(path: Path) -> List[dict]:
    """Each '### Cluster N' section of the estate ledger with its first bold sentence, which is where the verdict is written."""
    try:
        txt = Path(path).read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for m in re.finditer(r"^###\s+Clusters?\s+([\d, and]+?)\s*:\s*(.+?)$(.*?)(?=^##|\Z)", txt, re.M | re.S):
        body = m.group(3)
        bold = re.search(r"\*\*(.+?)\*\*", body, re.S)
        verdict = re.sub(r"\s+", " ", bold.group(1) if bold else body.strip().split(". ")[0]).strip()
        title = re.sub(r"\s*\(`.*$", "", m.group(2)).strip()
        low = verdict.lower()
        tag = "fail" if re.search(r"\bfail|none pass|no rule pass|not\b", low) else ("pass" if re.search(r"\bpass|held|plateau", low) else "info")
        nums = [int(n) for n in re.findall(r"\d+", m.group(1))]
        out.append({"cluster": nums[0] if nums else 0, "clusters": m.group(1).strip(), "title": title, "verdict": verdict[:400], "tag": tag})
    return sorted(out, key=lambda r: -r["cluster"])


def ledger_tail(folder: Path) -> Optional[dict]:
    p = Path(folder) / "ledger.jsonl"
    lines = tail_lines(p, 5)
    if not lines:
        return None
    last = {}
    for line in reversed(lines):
        try:
            last = json.loads(line)
            break
        except ValueError:
            continue
    try:
        with open(p, "rb") as f:
            n = sum(chunk.count(b"\n") for chunk in iter(lambda: f.read(1 << 20), b""))
    except OSError:
        n = None
    return {"entries": n, "last": last.get("t"), "kind": last.get("kind"), "seq": last.get("seq")}


def research() -> dict:
    def build():
        try:
            from apex.registry import REGISTRY
            parts = [{"name": p.name, "kind": p.kind, "status": p.status, "source": p.source, "evidence": p.evidence} for p in REGISTRY]
        except Exception as e:
            parts = [{"name": "registry unavailable", "kind": "-", "status": "error", "source": "", "evidence": f"{type(e).__name__}: {e}"}]
        counts: Dict[str, int] = {}
        for p in parts:
            counts[p["status"]] = counts.get(p["status"], 0) + 1
        return {"registry": parts, "counts": counts, "clusters": ledger_clusters(ROOT / "docs" / "ESTATE_LEDGER.md"),
                "ledger": ledger_tail(STATE / "ledger"), "ledger_online": _ledger_online()}
    return CACHE.get("research", 300, build, watch=[ROOT / "apex" / "registry.py", ROOT / "docs" / "ESTATE_LEDGER.md", STATE / "ledger" / "ledger.jsonl"])


def _ledger_online() -> Optional[dict]:
    files = sorted((ROOT / "reports" / "ledger_online").glob("*.txt"))
    if not files:
        return None
    last = tail_lines(files[-1], 6)
    verdict = "PASS" if any("PASS" in x for x in last) else ("FAIL" if any("FAIL" in x for x in last) else "running or unknown")
    return {"file": files[-1].name, "verdict": verdict, "tail": last}


# ------------------------------------------------------------------------------------------------ statistical arbitrage (HL_EDGE sections 72 and 74)
STATARB = STATE / "fund" / "statarb_shadow"
STATARB_BOOKS = {
    "xa_pairs": "15 cross-asset spreads (gold/silver, WTI/Brent, S&P/Nasdaq, Nasdaq vs its megacaps, EUR/JPY, NVDA/AMD and more): in when a spread is 2 standard deviations from its 30-day hedge line, out when it is back.",
    "xa_pairs_gated": "The same spreads, entering only when the expected move pays three round trips of fees and slippage and the position is not paying funding.",
    "twin_gated": "One asset listed twice on Hyperliquid (SK Hynix twice, KOSPI vs EWY, Nikkei vs EWJ, same name on two dexes): trade the gap back, only when it pays three round trips.",
    "lever_gated": "Leveraged ETFs against their index (SOXL vs 3x SMH, KORU vs 3x EWY): trade a day's drift back, only when it pays three round trips.",
}


def statarb() -> dict:
    s = jload(STATARB / "summary.json")
    books = []
    for name, what in STATARB_BOOKS.items():
        v = (s.get("books") or {}).get(name, {})
        p = STATARB / f"{name}_daily.parquet"
        curve = []
        if p.exists():
            try:
                import pandas as pd
                r = pd.read_parquet(p)["net"]
                eq = (1 + r).cumprod()
                curve = [[int(pd.Timestamp(i).tz_localize("UTC").timestamp() * 1000), float(x)] for i, x in eq.items()]
            except Exception:
                curve = []
        books.append({"name": name, "what": what, **v, "backtest": (s.get("backtest") or {}).get(name), "holding": (s.get("holding") or {}).get(name, []), "curve": curve})
    return {"ran": s.get("ran"), "ran_age_s": age_of(s.get("ran")), "start": s.get("start"), "bar": s.get("bar"), "books": books, "now": s.get("now") or [],
            "errors": s.get("book_errors"), "missing": not s}


# ------------------------------------------------------------------------------------------------ the attention list, explained
GROWTH = STATE / "fund" / "hl_shadow" / "growth_seen.json"


def growth_lost() -> List[dict]:
    """Markets the builder-book watch says left growth mode, and whether any scored book can trade them (xyz books, or a same-name pair on two dexes)."""
    seen = jload(GROWTH)
    lost = seen.get("lost") or []
    names = {c.split(":")[-1] for c in (seen.get("on") or [])}
    out = []
    for m in lost:
        base = m.split(":")[-1]
        twins = [c for c in (seen.get("on") or []) if c != m and c.split(":")[-1] == base]
        used = m.startswith("xyz:") or bool(twins)
        out.append({"market": m, "used_by_books": used, "why": "an xyz market, which the builder books trade" if m.startswith("xyz:") else
                    (f"paired with {', '.join(twins)} in twin_gap/dex_gap" if twins else "not an xyz market and no same-name market on another dex: no book trades it")})
    return out


# ------------------------------------------------------------------------------------------------ services and machine
def _proc_info(pid: int) -> Optional[dict]:
    try:
        import psutil
        p = psutil.Process(pid)
        with p.oneshot():
            return {"pid": pid, "name": p.name(), "alive": p.is_running(), "started": p.create_time(), "rss_mb": round(p.memory_info().rss / 1e6, 1),
                    "cpu": p.cpu_percent(interval=None)}
    except Exception:
        return None


def loops() -> List[dict]:
    out = []
    try:
        from apex import singleton
    except Exception:
        singleton = None
    for n in LOOPS:
        held = None
        if singleton is not None:
            try:
                held = singleton.held(n, ROOT)
            except Exception:
                held = None
        pid_t = _first_line(STATE / "locks" / f"{n}.pid")
        pid = int(pid_t) if pid_t and pid_t.isdigit() else None
        info = _proc_info(pid) if pid else None
        out.append({"name": n, "label": LOOP_LABEL.get(n, n), "running": held, "pid": pid, "proc": info})
    return out


def tape() -> dict:
    root = ROOT / "data" / "hl" / "tape"
    out = {}
    day = time.strftime("%Y-%m-%d", time.gmtime())
    for k in TAPE_KINDS:
        folder = root / k / day
        newest = None
        try:
            files = sorted(folder.iterdir(), key=lambda p: p.stat().st_mtime)
            newest = files[-1] if files else None
        except OSError:
            pass
        out[k] = {"file": f"{k}/{day}/{newest.name}" if newest else None, "age_s": age_s(newest) if newest else None}
    return out


def scheduled_tasks() -> List[dict]:
    if sys.platform != "win32":
        return [{"name": t, "status": "n/a (not Windows)"} for t in TASKS]

    def build():
        rows = []
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        for t in TASKS:
            try:
                r = subprocess.run(["schtasks", "/query", "/tn", t, "/fo", "LIST", "/v"], capture_output=True, text=True, timeout=10, creationflags=flags)
            except (OSError, subprocess.SubprocessError) as e:
                rows.append({"name": t, "status": f"unreadable: {e}"})
                continue
            if r.returncode != 0:
                rows.append({"name": t, "status": "not installed"})
                continue
            info = {}
            for line in r.stdout.splitlines():
                k, sep, v = line.partition(":")
                if sep:
                    info[k.strip()] = v.strip()
            rows.append({"name": t, "status": info.get("Status"), "last_run": info.get("Last Run Time"), "last_result": info.get("Last Result"),
                         "next_run": info.get("Next Run Time"), "state": info.get("Scheduled Task State")})
        return rows
    return CACHE.get("tasks", 120, build)


def machine() -> dict:
    out = {"platform": sys.platform, "python": sys.version.split()[0], "root": str(ROOT)}
    try:
        du = shutil.disk_usage(ROOT)
        out["disk_free_gb"] = round(du.free / 1e9, 1)
        out["disk_total_gb"] = round(du.total / 1e9, 1)
    except OSError:
        pass
    try:
        import psutil
        vm = psutil.virtual_memory()
        out["mem_used_pct"] = vm.percent
        out["mem_avail_gb"] = round(vm.available / 1e9, 1)
        out["cpu_pct"] = psutil.cpu_percent(interval=None)
        out["boot"] = psutil.boot_time()
    except Exception:
        pass
    try:
        from apex.hl_status import commit_free_gb
        c = commit_free_gb()
        if c is not None:
            out["commit_free_gb"] = round(c, 1)
    except Exception:
        pass
    return out


STEP_NAMES = {"fund": "Fund paper book", "hl_health": "Status check", "hl_limits": "Paper runner limits", "fwd_desk": "Forward desk data",
              "ledger": "Tamper-evident ledger", "hl_xyz": "Builder market data", "statarb": "Stat arb books", "estate": "Estate shadow rules",
              "testnet_gap": "Testnet vs paper gap", "execution_audit": "Execution cost audit", "tape_lab": "Tape lab", "xyz_orb": "Opening-range study",
              "macro": "Macro sleeve", "unlocks": "Token unlocks", "hl_books": "Paper scoring", "shadow": "Shadow books", "memo": "Daily memo",
              "committee": "Committee", "outcome_taker": "Outcome taker", "hl_outcomes": "Outcome markets", "hl_core_exec": "Paper runner"}


def _step_summary(name: str, v: Any) -> Tuple[str, str]:
    """One plain line and a level (ok / wait / warn / bad / muted) for a step's logged result."""
    if isinstance(v, str):
        try:
            inner = json.loads(v)
            if isinstance(inner, (dict, list)):
                return _step_summary(name, inner)
        except ValueError:
            pass
        if v.startswith("{"):                              # the log cuts long results: read what survives
            m = re.search(r'"ran": "[0-9-]+T(\d\d:\d\d)', v)
            return (f"ran {m.group(1)} UTC" if m else "logged; details in the raw log"), "ok"
        low = v.lower()
        if low == "not_due":
            return "not due this hour", "muted"
        if low in ("refreshing", "started"):
            return low, "wait"
        if "error" in low or "traceback" in low or "fail" in low:
            return v[:200], "bad"
        return v[:200], "ok"
    if isinstance(v, list):
        if name == "hl_health":
            return ("all clear", "ok") if not v else (f"{len(v)} item{'s' if len(v) != 1 else ''} to look at: " + "; ".join(str(x)[:120] for x in v[:2]), "warn")
        return f"{len(v)} item{'s' if len(v) != 1 else ''}", "ok"
    if isinstance(v, dict):
        if v.get("error"):
            return f"error: {str(v['error'])[:180]}", "bad"
        if "seq" in v:
            anchors = v.get("anchors") or {}
            bad = [k for k, x in anchors.items() if x != "ok"]
            return f"entry {v['seq']} {v.get('status', '')}" + (f", anchors not ok: {','.join(bad)}" if bad else ", all anchors ok"), "warn" if bad else "ok"
        if "approved" in v:
            return (f"{v.get('orders', 0)} orders, {v.get('failed', 0)} failed, equity ${float(v.get('equity') or 0):,.0f}",
                    "bad" if v.get("failed") else "ok")
        if "status" in v and len(v) <= 8 and not isinstance(v.get("status"), dict):
            st = str(v.get("status"))
            bits = ["checked limits, nothing to do" if st == "watched" else st]
            if v.get("trigger"):
                bits.append(f"trigger {v['trigger']}")
            if v.get("failed"):
                bits.append(f"{v['failed']} failed")
            if isinstance(v.get("equity"), (int, float)):
                bits.append(f"equity ${float(v['equity']):,.2f}")
            lvl = "bad" if v.get("failed") or st in ("error", "refused") else "muted" if st in ("watched", "off", "not_due") else "ok"
            return ", ".join(bits), lvl
        if all(isinstance(x, str) for x in v.values()) and v:
            vals = list(v.values())
            if len(set(vals)) == 1:
                return f"{len(vals)} books: {vals[0].lower()}", "ok"
            return ", ".join(f"{k} {x.lower()}" for k, x in list(v.items())[:6]), "ok"
        if all(isinstance(x, dict) and "status" in x for x in v.values()) and v:
            return _step_summary(name, next(iter(v.values())))
        if "ran" in v:
            return f"ran {str(v['ran'])[11:16]} UTC" + (f", {len(v['rules'])} rules" if isinstance(v.get("rules"), dict) else ""), "ok"
        return ", ".join(f"{k.replace('_', ' ')}: {x}" if not isinstance(x, (dict, list)) else f"{k.replace('_', ' ')} done" for k, x in list(v.items())[:5]), "ok"
    return str(v)[:200], "ok"


def last_tick_steps(lines: List[str]) -> dict:
    """The latest fund tick, one row per step, from logs/fund_tick.log ("--- <time> fund tick" then "<step> <json>" lines)."""
    start = max((i for i, ln in enumerate(lines) if ln.startswith("--- ")), default=None)
    if start is None:
        return {"at": None, "steps": []}
    at = lines[start][4:].split(" ")[0]
    steps = []
    for ln in lines[start + 1:]:
        ln = ln.strip()
        if not ln:
            continue
        if ln.startswith("{"):
            name, raw = "fund", ln
        else:
            name, _, raw = ln.partition(" ")
        try:
            val = json.loads(raw)
        except ValueError:
            val = raw
        text, level = _step_summary(name, val)
        steps.append({"step": name, "label": STEP_NAMES.get(name) or (f"{name[:-7]} limits" if name.endswith("_limits") else f"{name} runner" if name.startswith("stack") else name.replace("_", " ")), "summary": redact(text), "level": level})
    return {"at": at, "steps": steps}


def ticks() -> dict:
    """The scheduled hourly cycles: when each last ran and how it ended."""
    fund_lock = STATE / "fund" / "tick.lock"
    fh = jload(STATE / "fund" / "health.json")
    ch = jload(STATE / "crypto_book" / "health.json")
    return {
        "fund": {"last_ok": fh.get("last_ok"), "age_s": age_of(fh.get("last_ok")), "errors": fh.get("consecutive_errors"), "reason": fh.get("reason"),
                 "running": fund_lock.exists() and (age_s(fund_lock) or 1e9) < 50 * 60, "log": [redact(x) for x in tail_lines(ROOT / "logs" / "fund_tick.log", 40)],
                 "last": last_tick_steps(tail_lines(ROOT / "logs" / "fund_tick.log", 120))},
        "crypto_book": {"last_ok": ch.get("last_ok"), "age_s": age_of(ch.get("last_ok")), "errors": ch.get("consecutive_errors"), "warnings": ch.get("warnings") or [],
                        "last_error": ch.get("error"), "last_error_at": ch.get("last_error"), "log": [redact(x) for x in tail_lines(ROOT / "logs" / "paper_tick.log", 30)]},
        "fast_watch": jload(EXEC / "fast_watch.json"),
    }


def services() -> dict:
    ops = sorted((ROOT / "reports").glob("ops_check_*.json")) or [ROOT / "reports" / "ops_latest.json"]
    child = sorted((ROOT / "logs" / "child_errors").glob("*"), key=lambda p: mtime(p) or 0)[-15:][::-1]
    return {"loops": loops(), "tape": tape(), "tasks": scheduled_tasks(), "machine": machine(), "ticks": ticks(),
            "ops_audit": {"file": ops[-1].name, "data": jload(ops[-1])} if ops[-1].exists() else None,
            "child_errors": [{"name": p.name, "age_s": age_s(p), "size": p.stat().st_size} for p in child if p.is_file()]}


# ------------------------------------------------------------------------------------------------ logs, docs, reports
def _allowed_logs() -> Dict[str, Path]:
    found: Dict[str, Path] = {}
    for base, pat in ((ROOT / "logs", "*.log"), (TESTNET, "*.log"), (ROOT / "logs" / "child_errors", "*"), (APP / "jobs", "*.log"),
                      (ROOT / "reports" / "ledger_online", "*.txt"), (APP, "server.log")):
        for p in base.glob(pat):
            if p.is_file() and p.name not in SECRET_FILES:
                found[str(p.relative_to(ROOT)).replace("\\", "/")] = p
    return found


def logs_list() -> List[dict]:
    return sorted(({"name": k, "size": p.stat().st_size, "age_s": age_s(p)} for k, p in _allowed_logs().items()), key=lambda r: r["age_s"] if r["age_s"] is not None else 1e12)


def log_tail(name: str, n: int = 400, grep: str = "") -> dict:
    allowed = _allowed_logs()
    if name not in allowed:
        raise KeyError(f"not a viewable log: {name}")
    lines = tail_lines(allowed[name], max(10, min(int(n), 5000)))
    if grep:
        g = grep.lower()
        lines = [x for x in lines if g in x.lower()]
    return {"name": name, "lines": [redact(x)[:4000] for x in lines], "size": allowed[name].stat().st_size, "age_s": age_s(allowed[name])}


def _allowed_docs() -> Dict[str, Path]:
    found: Dict[str, Path] = {}
    for p in [ROOT / "README.md", ROOT / "AGENTS.md"] + list((ROOT / "docs").glob("*.md")) + list((ROOT / "docs" / "outside-review").glob("*.md")) + \
            list((ROOT / "reports").glob("*.md")):
        if p.is_file():
            found[str(p.relative_to(ROOT)).replace("\\", "/")] = p
    return found


def docs_list() -> List[dict]:
    rows = [{"name": k, "size": p.stat().st_size, "mtime": mtime(p)} for k, p in _allowed_docs().items()]
    return sorted(rows, key=lambda r: (not r["name"].startswith("docs/"), r["name"].startswith("reports/") and -(r["mtime"] or 0), r["name"]))


def doc(name: str) -> dict:
    allowed = _allowed_docs()
    if name not in allowed:
        raise KeyError(f"not a viewable document: {name}")
    return {"name": name, "text": redact(allowed[name].read_text(encoding="utf-8", errors="replace")[:1_500_000]), "mtime": mtime(allowed[name])}


# ------------------------------------------------------------------------------------------------ the front page
def overview() -> dict:
    h = HEALTH.get()
    rn = []
    for n in runner_names():
        try:
            s = runner_summary(n)
            s["curve"] = s["curve"][-200:]
            rn.append(s)
            if s["has_testnet"]:
                t = runner_summary(n + "/" + TESTNET_SUB)
                t["curve"] = t["curve"][-200:]
                rn.append(t)
        except Exception as e:
            rn.append({"name": n, "error": f"{type(e).__name__}: {e}"})
    books = {}
    for b in BOOKS:
        try:
            x = book(b)
            books[b] = {k: x[k] for k in ("name", "equity", "peak", "drawdown", "day_pnl", "day_return", "return", "max_dd", "health_age_s", "control", "exposure")}
            books[b]["curve"] = x["curve"][-300:]
            books[b]["health"] = x["health"]
        except Exception as e:
            books[b] = {"name": b, "error": f"{type(e).__name__}: {e}"}
    tn = {}
    try:
        t = testnet()
        tn = {k: t.get(k) for k in ("runner", "gear", "flags", "configured", "refused", "fill_stats")}
        tn["status"] = (t.get("status") or {}).get("status")
        tn["ran"] = (t.get("status") or {}).get("ran")
        tn["gap"] = {k: (t.get("gap") or {}).get(k) for k in ("testnet_return", "paper_return_modelled", "gap_to_paper", "hours", "to")}
        s = t.get("summary") or {}
        tn.update({"equity": s.get("equity"), "drawdown": s.get("drawdown"), "margin_use": s.get("margin_use"), "day_pnl": s.get("day_pnl"),
                   "flags_runner": s.get("flags"), "fast": s.get("fast")})
    except Exception as e:
        tn = {"error": f"{type(e).__name__}: {e}"}
    flags = []
    for r in rn:
        for k, v in (r.get("flags") or {}).items():
            if v:
                flags.append({"runner": r["name"], "flag": k})
    for k, v in (tn.get("flags") or {}).items():
        if v:
            flags.append({"runner": "testnet", "flag": k})
    for b, x in books.items():
        c = x.get("control") or {}
        if c.get("paused"):
            flags.append({"runner": b, "flag": "PAUSED"})
        if c.get("level"):
            flags.append({"runner": b, "flag": f"CIRCUIT L{c.get('level')}"})
    return {"now": iso_now(), "health": {"bad": h.get("bad"), "at": h.get("at"), "took_s": h.get("took_s"), "running": h.get("running"), "n_lines": len(h.get("lines") or [])},
            "runners": rn, "books": books, "testnet": tn, "loops": loops(), "tape": tape(), "ticks": {k: {kk: vv for kk, vv in v.items() if kk != "log"} if isinstance(v, dict) else v for k, v in ticks().items()},
            "flags": flags, "machine": machine()}
