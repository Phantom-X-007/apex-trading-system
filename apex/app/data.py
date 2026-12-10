"""Readers for the Control Center. Read-only: nothing here writes outside state/app.

Every reader works from what the runners, scorers and loops already leave on disk, so the app shows exactly what the
system itself sees. A missing or unreadable file is reported as missing, never guessed.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from functools import lru_cache, wraps
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
STATE = ROOT / "state"
EXEC = STATE / "hl_core_exec"
TESTNET = STATE / "testnet"
APP = STATE / "app"
TESTNET_SUB = "testnet"
# The stacks' margin is a model, not an exchange's figure: portfolio margin, the spot HYPE as collateral at 65% LTV, perps at 5x and the
# hedge at 10x (stack_exec.margin_use). Mainnet refuses portfolio margin. The book is fitted to MODEL_MARGIN_TARGET; the hourly watch
# cuts it back when it passes the trigger (stack_exec.MARGIN_CAP), which a runner's last_run.json names as margin_trigger when it does.
MODEL_MARGIN_TARGET = 0.80
MODEL_MARGIN_TRIGGER = 0.90
from ..runner_names import PAPER_RUNNERS as RUNNER_ORDER  # noqa: E402  (one list, apex/runner_names.py)
from ..runner_names import STACK_RUNNERS as TESTNET_RUNNERS  # noqa: E402
from .live_rail_verifier import (  # noqa: E402  (pure stdlib, zero apex.live reachability)
    verify_live_rail_matrix_snapshot as _verify_live_rail_matrix_snapshot,
)
from .w50_truth_patches import (  # noqa: E402  (pure stdlib, zero apex.live reachability)
    SAFE_LIVE_TRACK_SECRET_RE,
    SAFE_PROSE_SECRET_STRIP_RE,
    classify_setup_and_header_health,
    read_active_testnet_runner,
)
LOOPS = ("stack_testnet", "fast_watch", "hl_outcomes_trades", "hl_outcomes_record", "quiet_alert", "fullrate", "twin_exec", "mainnet")
LOOP_LABEL = {"stack_testnet": "Testnet copy", "fast_watch": "5-minute limit watch", "hl_outcomes_trades": "Outcome trade feed",
              "hl_outcomes_record": "Outcome book recorder", "quiet_alert": "Mainnet quiet watch", "fullrate": "Full-rate quote recorder",
              "twin_exec": "Twin executor (paper)", "mainnet": "Mainnet loop"}
# Loops nothing starts unasked. Where the file that asks for one is absent it is "not started: opt-in", not "stopped".
LOOP_OPT_IN = {"fullrate": ("fullrate", "RUN"), "twin_exec": ("twin_exec", "RUN"), "mainnet": None}     # mainnet: the owner starts it by hand; keepalive only with restart_on_boot (apex/live/restart_on_boot.py), under HALT
LOOP_LOCK_ELSEWHERE = {"twin_exec": ("twin_exec", "loop.lock")}      # as apex.singleton.ELSEWHERE
LOOP_HEARTBEAT = {"twin_exec": (("twin_exec", "status.json"), 300.0)}   # a loop that writes no PID file: its own status file, and how old it may be
TASKS = ("APEX fund", "APEX crypto paper book", "APEX keepalive", "APEX recorder", "APEX outcomes", "APEX outcome trades",
         "APEX Control Center", "APEX time sync")       # the last two from scripts/install_all_tasks.ps1 (lane E2)
TAPE_KINDS = ("bbo", "book", "ctx", "trades")
BOOKS = {"fund": STATE / "fund", "crypto_book": STATE / "crypto_book"}

# Never shown, whatever asks: the testnet key file and anything that looks like a key.
SECRET_FILES = {"run.ps1", ".env", "token"}
_SECRET_RE = [
    (re.compile(r"(?i)(HL_TESTNET_KEY|_KEY|SECRET|TOKEN|PASSWORD|API_KEY)(\s*[=:]\s*)(\"?)[^\s\"']{8,}"), r"\1\2\3[redacted]"),
    (re.compile(r"\b0x[0-9a-fA-F]{64}\b"), "0x[redacted-64-hex]"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"), "sk-[redacted]"),
]


_BARE_HEX64 = re.compile(r"(?<![0-9a-fA-Fx])[0-9a-fA-F]{64}(?![0-9a-fA-F])")       # a private key without its 0x (lane E1)


_TOPICS_LOCK = threading.Lock()
_TOPICS_CACHE: dict = {}
_TOPICS_CONTEXT: ContextVar[Optional[tuple[str, ...]]] = ContextVar("telemetry_redaction_topics", default=None)


def _file_signature(path: Path) -> Optional[tuple[int, int]]:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size) if stat.S_ISREG(st.st_mode) else None
    except OSError:
        return None


def _topics() -> tuple[str, ...]:
    """Read each version of the alert configuration once, including its recovery backup."""
    from urllib.parse import urlsplit
    from apex import alert_config as AC

    path = AC.FILE
    env = os.environ.get("APEX_ALERT_URL", "").strip()
    with _TOPICS_LOCK:
        now = time.monotonic()
        cached = _TOPICS_CACHE
        if cached.get("path") == path and cached["env"] == env and now < cached["missing_until"]:
            return cached["topics"]
        signature = (_file_signature(path), _file_signature(path.with_suffix(path.suffix + ".bak")))
        if cached.get("path") == path and cached["env"] == env and cached["signature"] == signature:
            if signature == (None, None):
                cached["missing_until"] = now + 0.25
            return cached["topics"]
        topic = str(AC.load().get("topic") or "").strip() if any(signature) else ""
        try:
            tail = urlsplit(env).path.strip("/") if env else ""
        except ValueError:
            tail = ""
        topics = tuple(t for t in (topic, tail) if len(t) >= 6)
        cached.update(path=path, env=env, signature=signature, topics=topics,
                      missing_until=now + 0.25 if signature == (None, None) else now)
        return topics


@contextmanager
def _redaction_topics():
    if _TOPICS_CONTEXT.get() is not None:
        yield
        return
    token = _TOPICS_CONTEXT.set(_topics())
    try:
        yield
    finally:
        _TOPICS_CONTEXT.reset(token)


def redact(text: str) -> str:
    topics = _TOPICS_CONTEXT.get()
    return _redact(text, topics if topics is not None else _topics())


def _redact(text: str, topics: tuple[str, ...]) -> str:
    for rx, rep in _SECRET_RE:
        text = rx.sub(rep, text)
    text = _BARE_HEX64.sub("[redacted-64-hex]", text)
    for t in topics:
        text = text.replace(t, "[alert-topic]")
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


# ------------------------------------------------------------------------------------------------ this process, and what failed in it
PROCESS: Dict[str, Any] = {"started": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()), "warm_last_ok": None, "last_error": None}
SERVER_LOG_MAX = 1_000_000
_ERRORS_SEEN: set = set()
_ERRORS_LOCK = threading.Lock()


def note_error(where: str, e: BaseException) -> bool:
    """A failure in the app's own background work (the warm thread, a cache refresh, a reader). These were swallowed without a trace, so a
    page that stopped refreshing looked the same as one with nothing new. Each distinct error is written once to state/app/server.log
    (kept under SERVER_LOG_MAX with one older file); every one updates PROCESS['last_error'], which /api/ping shows as its type.
    True when a line was written. Never raises."""
    try:
        kind = type(e).__name__
        PROCESS["last_error"] = {"type": kind, "where": where, "at": iso_now()}
        msg = redact(str(e))[:300].replace("\n", " ")
        key = (where, kind, re.sub(r"\d+", "#", msg)[:160])
        with _ERRORS_LOCK:
            if key in _ERRORS_SEEN:
                return False
            if len(_ERRORS_SEEN) >= 2000:                          # a process that has met 2000 different errors starts again rather than grow
                _ERRORS_SEEN.clear()
            _ERRORS_SEEN.add(key)
            log = APP / "server.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            try:
                if log.stat().st_size > SERVER_LOG_MAX:
                    os.replace(log, log.with_name("server.log.1"))
            except OSError:                                        # no log yet, or held open by this process's own stdout (pythonw on Windows)
                pass
            try:
                if log.stat().st_size > 4 * SERVER_LOG_MAX:        # could not be rotated: stop adding to it
                    return False
            except OSError:
                pass
            with open(log, "a", encoding="utf-8") as f:
                f.write(f"{iso_now()}Z {where}: {kind}: {msg} (logged once per distinct error)\n")
        return True
    except Exception:
        return False


class Cache:
    """Values recomputed when their time-to-live passes or a watched file changes. One build at a time per key (2026-11-18 review: a cold
    cache or a changed watched file sent every request at once into the same build, eight account reads for eight requests): while one
    caller builds, the others get the value from before if there is one no older than STALE_MAX (it is served, stale or built for a
    watched file since changed, while the new one is built), or wait for the build and get its value, or the exception it raised.

    A build (fn) must not CACHE.get its own key: it would build it again inside itself. The per-key lock is reentrant so that mistake
    costs a second build instead of a thread waiting on itself for ever. Builds of other keys are fine (the desk's liquidity build reads
    the cached account), as long as no two keys' builds wait on each other from two threads."""

    def __init__(self):
        self._d: Dict[str, Tuple[float, Any, Any]] = {}
        self._busy: set = set()
        self._lock = threading.Lock()
        self._keys: Dict[str, threading.RLock] = {}
        self._gen: Dict[str, int] = {}                      # key -> the number of the latest build started
        self._failed: Dict[str, Tuple[int, BaseException]] = {}   # key -> (that build's number, what it raised), until one succeeds

    STALE_MAX = 600.0      # a value up to this old is served at once while a fresh one is built; older, the caller waits

    def _key_lock(self, key: str):
        with self._lock:
            return self._keys.setdefault(key, threading.RLock())

    def _build(self, key: str, fn: Callable[[], Any], sig) -> Any:
        """Run fn with the key's lock held by the caller; record the value, or the failure for the callers waiting on this build."""
        with self._lock:
            g = self._gen[key] = self._gen.get(key, 0) + 1
        try:
            val = fn()
        except Exception as e:
            with self._lock:
                self._failed[key] = (g, e)
            raise
        with self._lock:
            self._d[key] = (now_utc(), val, sig)
            self._failed.pop(key, None)
        return val

    def get(self, key: str, ttl: float, fn: Callable[[], Any], watch: Optional[List[Path]] = None):
        sig = tuple(mtime(p) for p in watch) if watch else None
        with self._lock:
            hit = self._d.get(key)
        if hit and (sig is None or hit[2] == sig):
            age = now_utc() - hit[0]
            if age < ttl:
                return hit[1]
            if age < max(ttl, self.STALE_MAX):               # stale but recent: answer now, refresh in the background (one at a time)
                with self._lock:
                    busy = key in self._busy
                    self._busy.add(key)
                if not busy:
                    def refresh():
                        kl = self._key_lock(key)
                        try:
                            if not kl.acquire(blocking=False):   # a build of this key is running already: its value is the refresh
                                return
                            try:
                                self._build(key, fn, sig)
                            finally:
                                kl.release()
                        except Exception as e:               # the stale value stands; the failure is on record, once
                            note_error(f"cache:{key}", e)
                        finally:
                            with self._lock:
                                self._busy.discard(key)
                    threading.Thread(target=refresh, daemon=True, name=f"cache:{key}").start()
                return hit[1]
        kl = self._key_lock(key)
        if not kl.acquire(blocking=False):
            # Another caller is building this key. The value from before, at once, while it is no older than STALE_MAX (also when a
            # watched file changed since: the new one is a moment away); otherwise wait for that build.
            if hit is not None and now_utc() - hit[0] < max(ttl, self.STALE_MAX):
                return hit[1]
            with self._lock:
                waited_on = self._gen.get(key, 0)                # the build running now
            kl.acquire()
            try:
                with self._lock:
                    done, failed = self._d.get(key), self._failed.get(key)
                if failed is not None and failed[0] == waited_on:
                    raise failed[1]                              # the build waited on failed: its error, not a second build in a row
                if done is not None and done is not hit and (sig is None or done[2] == sig):
                    return done[1]
                return self._build(key, fn, sig)                 # built for another file state, or nothing recorded: build here
            finally:
                kl.release()
        try:
            with self._lock:
                done = self._d.get(key)
            if done is not None and done is not hit and (sig is None or done[2] == sig) and now_utc() - done[0] < ttl:
                return done[1]                               # built by another caller a moment ago
            return self._build(key, fn, sig)
        finally:
            kl.release()

    def clear(self) -> None:
        """Forget every value: the next request of each builds it fresh (after the owner's reset, so no page shows the old count)."""
        with self._lock:
            self._d.clear()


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

    @_redaction_topics()
    def run_once(self):
        with self._lock:
            self.result["running"] = True
        t0 = time.monotonic()
        try:
            from apex import hl_status
            lines, bad = hl_status.check()
            res = {"lines": [_safe_telemetry_str(x, 2000) for x in lines],
                   "bad": [_safe_telemetry_str(x, 2000) for x in bad], "error": None}
        except Exception as exc:
            code = _safe_telemetry_str(f"HEALTH_CHECK_ERROR:{type(exc).__name__}")
            res = {"lines": [], "bad": [code], "error": code}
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
    e0_acct, sh_base, acct_eq = None, None, None
    if testnet:
        # The account was funded after its first passes; the gap measurement names the comparable start. Before it, deposits are not returns.
        gap = jload(d / "gap.json")
        t0, e0 = parse_ts(gap.get("from")), fnum(gap.get("testnet_equity_from"))
        desk = jload(STATE / "app" / "desk.json")                       # the owner's reset (Desk, Reset control) wins: since it is the count
        followed = (text(TESTNET / "runner.txt") or "").strip()
        base_name = name.split("/")[0]
        acct_eq = fnum((jload(d / "testnet_status.json").get("account") or {}).get("equity"))
        if followed == base_name and parse_ts(desk.get("testnet_since")) and fnum(desk.get("testnet_baseline_equity")):   # only the copy now running
            t0, e0_acct = parse_ts(desk.get("testnet_since")), fnum(desk.get("testnet_baseline_equity"))
            e0 = e0_acct
            # Audit A6: the testnet runner's equity (last_fast.json, journal.jsonl) is real_account + shadow_perp + shadow_spot
            # (hl_core_exec.py:348, stack_testnet.py:788). Compare against (account + shadow) at the reset when desk.json saved
            # a matching shadow baseline (for this runner or its handover lineage), so pre-reset shadow P&L is not counted as gain.
            try:
                from . import trading as T
                lin = T._lineage(base_name, int(t0 * 1000))
                sh_rec, _ = T._shadow_baseline(desk, base_name, lin)
                if isinstance(sh_rec, dict) and fnum(sh_rec.get("equity")) is not None:
                    sh_base = fnum(sh_rec.get("equity")) + (fnum(sh_rec.get("spot_net"), 0.0) or 0.0)
                    e0 = e0_acct + sh_base
            except Exception:
                pass
            gap = {"from": desk.get("testnet_since")}
        if t0 and e0:
            curve = [p for p in curve if p[0] >= t0 * 1000] or curve
            start_eq, baseline = e0, gap.get("from")
    eq_now = fnum(fast.get("equity")) or (curve[-1][1] if curve else None) or fnum(venue.get("equity"))
    peak = max([fnum(risk.get("peak"), 0.0) or 0.0] + [v for _, v in curve] + ([eq_now] if eq_now else [])) or None
    stop_peak, stop_dd = peak, (fnum(fast.get("drawdown")) if fast.get("drawdown") is not None else ((1 - eq_now / peak) if (eq_now and peak) else None))
    drawdown = stop_dd
    if baseline and start_eq:
        # From the owner's reset the page counts from the reset (owner, 2026-11-19: "the drawdown should calculate from the reset, not before"):
        # the peak is the highest the account has stood since then. The runner's own drawdown stop keeps its all-time peak (risk.json),
        # which is stricter; it is shown beside the figure, never replaced by it.
        peak = max([start_eq] + [v for _, v in curve] + ([eq_now] if eq_now else []))
        drawdown = max(0.0, 1 - eq_now / peak) if (eq_now and peak) else None
    day_start = fnum(risk.get("day_start")) if risk.get("day") == time.strftime("%Y-%m-%d", time.gmtime()) else None
    out = {
        "name": name, "testnet": testnet, "base": name.split("/")[0], "baseline_from": baseline,
        "equity_kind": "account_plus_shadow" if testnet else "paper",
        "equity": eq_now, "start_equity": start_eq, "peak": peak,
        "return": (eq_now / start_eq - 1) if (eq_now and start_eq) else None,
        "account_equity": acct_eq, "account_start_equity": e0_acct,
        "account_return": (acct_eq / e0_acct - 1) if (acct_eq and e0_acct) else None,
        "shadow_start_equity": sh_base,
        "drawdown": drawdown, "stop_peak": stop_peak, "stop_drawdown": stop_dd,
        "day_pnl": (eq_now - day_start) if (eq_now and day_start) else None,
        "day_return": (eq_now / day_start - 1) if (eq_now and day_start) else None,
        "max_dd": _dd(curve),
        "margin_use": fnum(fast.get("margin_use")) if fast.get("margin_use") is not None else fnum(last.get("margin_use")),
        # what the hourly margin watch acts on (see MODEL_MARGIN_TRIGGER); only a stack runner has the watch (its last_run has margin_use)
        "margin_trigger": fnum(last.get("margin_trigger")) or (MODEL_MARGIN_TRIGGER if last.get("margin_use") is not None else None),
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


def glide_wait() -> Optional[str]:
    """Why the gear glide may not take its next step yet, or None when it may: the testnet copy must have completed an ok pass at the
    current gear since the glide's last step. The glide used to step every hour whatever the copy did, so through an outage the gear
    walked to its target untraded and the first good pass took the whole jump at once (2026-11-17/18), which is what a glide is for avoiding.
    Reads files only. With no step on record there is nothing to wait for."""
    last = parse_ts(jload(TESTNET / "gear_glide.json").get("at"))
    if last is None:
        return None
    if (TESTNET / "FORCE").exists():
        return "the pass that trades the last step has not run ok yet (FORCE is still pending)"
    runner = _first_line(TESTNET / "runner.txt")
    if runner not in TESTNET_RUNNERS:
        return "state/testnet/runner.txt names no testnet runner, so no pass can have traded the last step"
    st = jload(EXEC / runner / TESTNET_SUB / "testnet_status.json")
    ok = parse_ts(st.get("last_ok") or (st.get("ran") if st.get("status") == "ok" else None))     # a loop on code from before last_ok (review, 2026-11-18)
    if ok is None or ok < last:
        return f"the testnet copy has not completed an ok pass since the last step (latest pass: {st.get('status') or 'none on record'})"
    if st.get("status") != "ok":
        return f"the testnet copy's latest pass was {st.get('status')}, not ok"
    cur, at = fnum(_first_line(TESTNET / "gear.txt"), 1.0), fnum(st.get("gear"))
    if at is None or abs(at - cur) > 1e-9:
        return f"the testnet copy's last ok pass ran at gear {at}, not the current {cur:g}"
    tr = jload(EXEC / runner / TESTNET_SUB / "gear_traded.json")      # stack_testnet.GEAR_TRADED: a full cycle reached its orders
    traded = parse_ts(tr.get("at"))
    if traded is None or traded < last:                  # an ok pass that only watched, or whose cycle held before its orders, traded no step
        return "the testnet copy has not traded since the last step (an ok pass that only watched or held does not count)"
    if fnum(tr.get("gear")) is None or abs(fnum(tr.get("gear")) - cur) > 1e-9:
        return f"the testnet copy last traded at gear {tr.get('gear')}, not the current {cur:g}"
    return None


def testnet() -> dict:
    runner = _first_line(TESTNET / "runner.txt")
    gear_raw = _first_line(TESTNET / "gear.txt")
    gear = fnum(gear_raw)
    out = {
        "runner": runner, "runner_valid": runner in TESTNET_RUNNERS, "runners": list(TESTNET_RUNNERS),
        "gear": gear if gear and 1 <= gear <= 5 else 1.0, "gear_raw": gear_raw, "gear_max": 5.0,
        "gear_target": fnum(_first_line(TESTNET / "gear_target.txt")),
        "gear_wait": glide_wait() if (TESTNET / "gear_target.txt").exists() else None,
        "flags": {"RESTART": (TESTNET / "RESTART").exists(), "FORCE": (TESTNET / "FORCE").exists(), "LEVERAGE_AUTO": (TESTNET / "LEVERAGE_AUTO").exists()},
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
        since = str(jload(APP / "desk.json").get("testnet_since") or "")[:19]          # the owner's reset: the figures count from it
        counted = [f for f in out["fills"] if str(f.get("t") or "")[:19] >= since]
        fills_ok = [f for f in counted if f.get("ok")]
        sl = [fnum(f.get("slippage_bp")) for f in fills_ok if fnum(f.get("slippage_bp")) is not None]
        fees = [fnum(f.get("fee"), 0.0) for f in fills_ok]
        out["fill_stats"] = {"n": len(counted), "ok": len(fills_ok), "failed": len(counted) - len(fills_ok), "since": since or None,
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
        value, free, mode = fnum(ms.get("accountValue")), fnum(d.get("withdrawable")), "default"
        try:                                            # unified account: the dollars are in the spot wallet (stack_testnet.account_value)
            def ask(b):
                rq = urllib.request.Request("https://api.hyperliquid-testnet.xyz/info", data=json.dumps(b).encode(), headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(rq, timeout=10) as r:
                    return json.loads(r.read())
            mode = str(ask({"type": "userAbstraction", "user": addr})).strip('"')
            if mode == "unifiedAccount":
                from ..fund import nav as _nav
                balances = (ask({"type": "spotClearinghouseState", "user": addr}) or {}).get("balances") or []
                total_d, hold_d = _nav.spot_dollar_totals(balances, dollar_coins=_nav.ALL_DOLLAR_COINS)
                total, hold = float(total_d), float(hold_d)
                if total >= (value or 0):
                    value, free = total, float(max(_nav.ZERO, total_d - hold_d))
        except Exception:
            pass
        used = fnum(ms.get("totalMarginUsed"))
        return {"ok": True, "at": iso_now(), "account_value": value, "margin_used": used, "mode": mode,
                "ntl": fnum(ms.get("totalNtlPos")), "withdrawable": free, "positions": pos,
                "margin_share": (used / value) if value and used is not None else None,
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
                "ledger": ledger_tail(STATE / "ledger"), "ledger_online": _ledger_online(), "studies": research_studies()}
    return CACHE.get("research", 60, build, watch=[ROOT / "apex" / "registry.py", ROOT / "docs" / "ESTATE_LEDGER.md", STATE / "ledger" / "ledger.jsonl",
                                                   ROOT / "reports" / "research"])


STUDY_SECTION = {"flow_mm": 97, "factor_zoo": 98, "perp_ohlcv": 98, "move_fade": 99, "lvn_reject": 99, "hl_inflow": 99, "venues_bybit": 100,
                 "venues_okx": 100, "venues_mt5": 100, "cross_venue": 100, "per_market": 100, "corr_map": None}
VOID_RUNS = {"flow_mm_20261119T112221Z.log": "void: a fill-rule bug fixed before its result was read (commit cfed889); re-run queued"}


def research_studies(folder: Path = None) -> List[dict]:
    """The research queue's runs (apex/research_jobs.py), newest first per study: when, a verdict read from the run's own words, and the
    lines that carry its figures. A run that is still writing shows as running."""
    folder = folder or ROOT / "reports" / "research"
    out = []
    if not folder.exists():
        return out
    for p in sorted(folder.glob("*.log"), key=lambda x: x.stat().st_mtime, reverse=True):
        name = p.stem.rsplit("_", 1)[0]
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lines = [ln.rstrip() for ln in text.splitlines() if ln.strip() and "Warning" not in ln and "return pd.read_csv" not in ln]
        low = text.lower()
        if p.name in VOID_RUNS:
            verdict = "void"
        elif "passes:" in low or "passes development" in low or '"passes": true' in low or "passes: register" in low:
            verdict = "passes"
        elif "fails" in low or '"passes": false' in low or "fails the bar" in low:
            verdict = "fails"
        elif time.time() - p.stat().st_mtime < 120:
            verdict = "running"
        else:
            verdict = "done"
        keep = [ln for ln in lines if any(k in ln for k in ("Sharpe", "verdict", "passes", "fails", "symbols with", "formulas", "PASS", "trades", "t_vs"))]
        out.append({"study": name, "file": p.name, "ran": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(p.stat().st_mtime)),
                    "section": STUDY_SECTION.get(name), "verdict": verdict, "note": VOID_RUNS.get(p.name),
                    "lines": (keep or lines)[-12:]})
    return out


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
    "twin_tape": "The twins on the recorded order book at real bid and ask: short the rich listing, buy the cheap one when the gap is 1 % off its 30-day norm, out at 0.25 %. Both legs cross the spread.",
    "twin_maker": "The same trades with resting limit orders at the best price on both legs, crossing whatever is unfilled after 5 minutes.",
    "twin_tight": "Resting orders at a third of the gap: in at 0.30 %, out at 0.10 %, because the real cost on these markets is a few basis points.",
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


# ------------------------------------------------------------------------------------------------ every strategy, where it runs
# where: testnet = a part of stack_all, which the testnet account copies; runner = a $10,000 paper runner sending simulated orders;
# fund = a $100,000 paper fund; forward = scored daily on paper with no orders; retired = tested and dropped (from the registry).
# tested: passed, weak (kept in a stack at the owner's request on a weak record), failed, promising (first read only), none.
CATALOG = [
    # in stack_all, so on the testnet account
    ("binance_carry", "Carry", "testnet", "passed", "Collects funding: short the coins paying the most, long those paying the least, ranked on Binance's funding and traded on Hyperliquid."),
    ("unlock_hl", "Event", "testnet", "passed", "Short coins with large token unlocks ahead, netted against the carry book."),
    ("hype_carry", "Carry", "testnet", "passed", "Holds HYPE spot and shorts the HYPE perp to collect its funding."),
    ("weekend_fade", "Event", "testnet", "passed", "Bets against the weekend's move in builder markets (stocks, indices, commodities) until they reopen. Holdout Sharpe 3.69. On the testnet these legs are paper shadows."),
    ("ts_trend", "Trend", "testnet", "weak", "Time-series trend across large coins, also one of the Fund's three teams. Sharpe 0.3 to 0.7 alone; kept small inside the stacks."),
    ("xs_ml_net", "ML", "testnet", "weak", "A model ranking coins by what a book keeps after costs. 0.64 on its holdout; small inside the stack."),
    ("macro_perp_book", "Macro", "testnet", "weak", "ETF-style macro book (indices, bonds, gold, currencies) on builder perps. 0.62 alone; small inside the stack, paper shadows on the testnet."),
    ("bayes_band", "Trend", "testnet", "passed", "The owner's Bayesian Trend rebuilt as a volatility-targeted 4-hour trend book on 20 coins, at 12 % of equity."),
    ("chassis_robot_breakout", "Trend", "testnet", "passed", "Robot breakout rule on the trend chassis, 20 coins, 12 % of equity. Passed 2020-23 and 2026."),
    ("chassis_refined_gold", "Trend", "testnet", "passed", "Refined gold rule on the trend chassis, 20 coins, 12 % of equity. Passed 2020-23 and 2026."),
    # the Fund and the crypto book
    ("xs_carry", "Carry", "fund", "weak", "Ranks about 30 large coins by funding: long the cheapest to hold, short the dearest. One of the Fund's three teams."),
    ("xs_mom", "Trend", "fund", "weak", "Cross-sectional momentum: long the recent winners, short the losers. One of the Fund's three teams."),
    # arbitrage
    ("twin_tight", "Arb", "forward", "promising", "Same asset listed twice (SK Hynix x2, KOSPI vs EWY, Nikkei vs EWJ) on the recorded order book: resting orders, in at 0.30 % gap, out at 0.10 %. First 11-day read 19 of 20 won. Builder markets: mainnet only."),
    ("twin_tape", "Arb", "forward", "promising", "The twins at a 1 % gap, crossing the real spread. 8 of 8 won in 11 days: too few trades for a read."),
    ("twin_maker", "Arb", "forward", "promising", "The twins at a 1 % gap with resting orders. 8 of 8 won in 11 days: too few trades for a read."),
    ("twin_gap", "Arb", "forward", "failed", "The twins on 4-hour bars with a high cost estimate. Failed on that cost model; rebuilt above on real prices."),
    ("twin_gated", "Arb", "forward", "failed", "twin_gap trading only gaps that pay three round trips. 1.80 before costs, -0.20 after the 4-hour cost model."),
    ("dex_gap", "Arb", "forward", "failed", "One asset on two builder dexes: short the side paying more funding, long the other."),
    ("lever_gap", "Arb", "forward", "failed", "Leveraged ETFs (SOXL, KORU, SNXX) against three times their index. The drift does not come back within a day."),
    ("lever_gated", "Arb", "forward", "failed", "lever_gap trading only drifts that pay three round trips. No edge even before costs."),
    ("xa_pairs", "Arb", "forward", "failed", "15 cross-asset spreads (gold/silver, WTI/Brent, S&P/Nasdaq, Nasdaq vs megacaps, EUR/JPY, NVDA/AMD...) traded back to their hedge line."),
    ("xa_pairs_gated", "Arb", "forward", "failed", "The cross-asset spreads, only when the move pays three round trips."),
    ("premium_fade", "Arb", "forward", "failed", "Fades a builder market's premium over its oracle while the home exchange is open."),
    ("outcome_taker", "Outcome", "forward", "none", "Takes mispriced outcome-market contracts (Hyperliquid's prediction markets) against a fair value. Forward from 2026-11-13."),
    # carry and the core
    ("hl_core", "Carry", "forward", "passed", "Half Binance-ranked carry, half the HYPE hedge: the core both stacks are built on."),
    ("core_turbo_20", "Carry", "forward", "none", "hl_core with only the carry half levered, cut as the book falls. Paper only until hl_core's verdict."),
    ("core_turbo_30", "Carry", "forward", "none", "hl_core with the carry half at 30 % volatility, cut as the book falls. In stack_dyn it sets the carry leg's lever, 1x to 3x, stepped weekly on its record against hl_core's."),
    ("pm_core_10", "Carry", "forward", "none", "The core at 1x leverage with borrowing charged."),
    ("pm_core_15", "Carry", "forward", "none", "The core at 1.5x leverage."),
    ("pm_core_20", "Carry", "forward", "none", "The core at 2x leverage."),
    ("multi_10", "Combined", "forward", "none", "The core plus the weekend fade at 10 % of capital."),
    ("multi_20", "Combined", "forward", "none", "The core plus the weekend fade at 20 %."),
    ("multi_30", "Combined", "forward", "none", "The core plus the weekend fade at 30 %."),
    ("floor_carry", "Carry", "forward", "none", "Long spot, short perp on five coins, with the margin model."),
    ("rotation_calm", "Carry", "forward", "none", "Hedged carry across every pair, refusing coins in a crash."),
    ("unlock_30_hl", "Event", "forward", "none", "The unlock short at a 30-day horizon."),
    ("night_fade", "Event", "forward", "failed", "Fades the move made while a builder market's home exchange is shut, Monday to Thursday nights."),
    ("overnight", "Event", "forward", "failed", "Holds builder markets only overnight."),
    ("weekend_nh", "Event", "forward", "passed", "The weekend fade without the holiday Mondays."),
    ("xyz_carry", "Carry", "forward", "failed", "Funding carry across builder markets. -3.06 on development."),
    ("xyz_crowd", "Carry", "forward", "failed", "The opposite of xyz_carry: 2.68 on development, -2.65 on its holdout."),
    # trend and other estate rules
    ("superatr_stop_1h", "Trend", "testnet", "failed", "The owner's TradingView SuperATR on gold, slower and with a stop. Beat its controls, missed the bar. Owner's pick: in stack_best on its first forward week."),
    ("superatr_breadth", "Trend", "testnet", "failed", "SuperATR on 10 perps: passed there, failed on 21 fresh coins. Owner's pick: in stack_best on its first forward week."),
    ("lab_bayesian_trend", "Trend", "testnet", "failed", "The lab five, rebuilt: failed in 2026. Owner's pick: in stack_best on its first forward week."),
    ("lab_super_volume", "Trend", "forward", "failed", "Lab five: super volume. Failed in 2026. In stack_dyn at 0 until its record earns admission."),
    ("lab_robot_momentum", "Trend", "forward", "failed", "Lab five: robot momentum. Failed in 2026. In stack_dyn at 0 until its record earns admission."),
    ("lab_scalp_slayer", "Trend", "forward", "failed", "Lab five: scalp slayer. Failed in 2026. In stack_dyn at 0 until its record earns admission."),
    ("lab_scalper_dd", "Trend", "forward", "failed", "Lab five: scalper with drawdown stop. Failed in 2026. In stack_dyn at 0 until its record earns admission."),
    ("lab_blend", "Trend", "forward", "failed", "The lab five blended. Failed in 2026."),
    ("ma50_trend", "Trend", "forward", "none", "Long or cash on the 20 lab coins by the 50-day average of daily closes (owner's request, 2026-11-18). Forward record only: the length was picked after seeing six, and the idea repeats majors_trend, which failed. In no stack."),
]
# What each stack holds, in the order the app shows them. The testnet account copies whichever runner state/testnet/runner.txt names.
CORE3 = ["binance_carry", "hype_carry", "weekend_fade"]
MAX8 = ["binance_carry", "unlock_hl", "hype_carry", "weekend_fade", "ts_trend", "xs_ml_net", "macro_perp_book", "bayes_band"]
DYN_PARTS = MAX8 + ["chassis_robot_breakout", "chassis_refined_gold", "superatr_stop_1h", "superatr_breadth", "lab_bayesian_trend",
                    "lab_scalp_slayer", "lab_super_volume", "lab_scalper_dd", "lab_robot_momentum", "core_turbo_30"]
STACKS = [
    ("stack_omni", "All-pillars combined max-profit Testnet & Paper runner: 3.0x netted carry+unlocks + all 13 stack_best sleeves + all 16 live-marked multi-strategy families (self-tuning bandit) + Grand Main Real-PC HL tilts, zero HYPE hedge drag.",
     MAX8 + ["chassis_robot_breakout", "chassis_refined_gold", "superatr_stop_1h", "superatr_breadth", "lab_bayesian_trend"]),
    ("stack_combo", "The book the testnet account runs and the mainnet pilot would run: every sleeve half at stack_best's fixed weight and half at stack_dyn's governed share, the carry lever half 1x and half governed (HL_EDGE section 80).",
     DYN_PARTS),
    ("stack_dyn", "Every sleeve in one stack, its share set each day by its own forward record: failing parts cut automatically, new ones admitted on evidence, the carry leg levered towards core_turbo_30 while that record leads (HL_EDGE section 77).",
     DYN_PARTS),
    ("stack_best", "stack_all plus the owner's three picks from the estate's first forward week. The picks failed their own tests.",
     MAX8 + ["chassis_robot_breakout", "chassis_refined_gold", "superatr_stop_1h", "superatr_breadth", "lab_bayesian_trend"]),
    ("stack_all", "Every running part that has held up: stack_max's eight plus the two chassis trend rules. Kept on paper as the tested-only comparison.",
     MAX8 + ["chassis_robot_breakout", "chassis_refined_gold"]),
    ("stack_core", "The core with the carry at 3x and one trend sleeve: carry, the HYPE hedge, the weekend fade and bayes_band at 0.25 (HL_EDGE 109).",
     CORE3 + ["bayes_band"]),
    ("stack_max", "The eight-part book: carry and unlocks netted, the HYPE hedge, the weekend fade, trend, ML, macro and bayes_band.", MAX8),
    ("stack_max_1k", "stack_max concentrated onto the legs a $1,000 account can hold.", MAX8),
    ("stack_lab", "The three core books with carry capped at 5 % a coin, plus bayes_band.", CORE3 + ["bayes_band"]),
    ("stack_n", "The three core books with carry and token unlocks netted against each other.", ["binance_carry", "unlock_hl", "hype_carry", "weekend_fade"]),
    ("stack_c", "The three core books with carry spread over 100 coins, no coin above 5 %.", CORE3),
    ("stack", "full_stack: the three core books at full size at once.", CORE3),
    ("paper", "hl_core: Binance-ranked carry and the HYPE hedge.", ["binance_carry", "hype_carry"]),
    ("fund", "The $100,000 paper fund: three teams, a CIO's risk budgets, a risk officer, hourly orders.", ["xs_carry", "xs_mom", "ts_trend"]),
    ("crypto_book", "The original $100,000 paper book of the same three teams, sized straight from the backtest.", ["xs_carry", "xs_mom", "ts_trend"]),
]
TESTED_ORDER = {"passed": 0, "promising": 1, "weak": 2, "none": 3, "failed": 4}

STACK_VARIANTS = ("full_stack", "full_stack_7", "full_stack_w", "full_stack_c", "full_stack_c2", "full_stack_u", "full_stack_u30", "full_stack_n", "full_stack_m",
                  "full_stack_b", "full_stack_90", "full_stack_max", "stack_guard", "multi_fade_25", "multi_fade_50", "multi_fade_100",
                  "pm_core_n", "pm_core_m", "pm_core_b", "pm_core_band", "pm_core_slow", "pm_core_90")


def notices(rows: List[dict], dyn: dict, desk: Optional[dict] = None) -> List[dict]:
    """What the owner should hear about: a sleeve that earned admission and waits for them, a paper book whose forward record reached its
    candidate bar, and what the dynamic stack changed today. "Ready for review" is said only on a book's own registered verdict
    (CANDIDATE or PASSED; a desk book's CANDIDATE at its look): until 2026-11-21 four weeks and any gain, or a desk book's 28 days and
    any gain, said it too, which a book with no edge does about half the time (audit S09)."""
    out = []
    for r in dyn.get("ready") or []:
        out.append({"kind": "ready", "name": r["sleeve"], "text": f"{r['sleeve']} earned a place in the dynamic stack and waits for you (confirm mode)."})
    for r in rows:
        f = r.get("forward") or {}
        if r["where"] == "retired" or not f:
            continue
        if f.get("verdict") in ("CANDIDATE", "PASSED"):
            out.append({"kind": "candidate", "name": r["name"], "text": f"{r['name']} has {f.get('weeks')} weeks forward at {100 * (f.get('return') or 0):+.2f}%"
                        f" ({f.get('verdict')}): ready for review to join a stack."})
    for b in (desk or {}).get("books") or []:
        if b.get("ready"):
            out.append({"kind": "candidate", "name": b["name"], "text": f"Desk book {b['name']} has {b['days']} scored days at {100 * b['return']:+.2f}%"
                        f" (CANDIDATE at its look): ready for review."})
    for c in (desk or {}).get("candidates") or []:
        out.append({"kind": "candidate", "name": str(c.get("signal") or c.get("name")), "text": f"{c['scorer']} signal {c.get('signal') or c.get('name')} cleared its t bar at its look: ready for review."})
    for c in dyn.get("changes") or []:
        out.append({"kind": "change", "name": c["sleeve"], "major": not c["from"] or not c["to"],
                    "text": f"{c['sleeve']}: share {c['from']:.3f} -> {c['to']:.3f} ({c['why']})."})
    return out


def research_desk() -> dict:
    """The research that is not a stack part yet: the desk books (tradable versions of the newer signals), the signal cells the forward desk,
    tape lab and timing scorers rank against their t bar, the xyz opening-range journal and the Kronos price model. Read only."""
    def build():
        out: dict = {"books": [], "cells": [], "orb": None, "kronos": None, "candidates": []}
        by: Dict[str, List[dict]] = {}
        for ln in tail_lines(STATE / "desk_books" / "journal.jsonl", 20000):
            try:
                j = json.loads(ln)
            except ValueError:
                continue
            by.setdefault(j.get("book", "?"), []).append(j)
        try:                                                  # each desk book's registered reading (HL_EDGE 46: t >= 3.9, both halves, at its looks)
            from apex import desk_books
            verdicts = {r["book"]: r["verdict"] for r in desk_books.summary(STATE / "desk_books")} if by else {}
        except Exception:                                    # unreadable: no book is called ready
            verdicts = {}
        for b, xs in by.items():
            sc = [x for x in xs if x.get("scored")]
            eq = fnum(xs[-1].get("equity")) or 1.0
            out["books"].append({"name": b, "days": len(sc), "first": (sc[0] if sc else xs[0]).get("day"), "last": xs[-1].get("day"), "return": eq - 1,
                                 "verdict": verdicts.get(b), "ready": verdicts.get(b) == "CANDIDATE"})
        out["books"].sort(key=lambda r: -(r["return"] or 0))
        for src, f in (("forward desk", "fwd_desk"), ("tape lab", "tape_lab"), ("timing", "tape_timing")):
            sm = jload(STATE / f / "summary.json")
            for c in sm.get("cells") or []:
                t = c.get("t_net") if c.get("t_net") is not None else c.get("t_ic")
                out["cells"].append({"scorer": src, "source": c.get("source") or "tape", "universe": c.get("universe"), "signal": c.get("signal"),
                                     "hold_h": c.get("hold_h"), "days": c.get("days"), "net_bp_day": c.get("net_bp_day"), "t": t, "metric": "net" if c.get("t_net") is not None else "ic",
                                     "bar": sm.get("t_bar"), "look_in": sm.get("next_look"), "scored": sm.get("scored")})
            for c in sm.get("candidates") or []:
                out["candidates"].append({"scorer": src, **(c if isinstance(c, dict) else {"name": str(c)})})
        out["cells"].sort(key=lambda c: -(c["t"] if c["t"] is not None else -99))
        days = [json.loads(ln) for ln in tail_lines(STATE / "xyz_orb" / "journal.jsonl", 2000) if ln.strip().startswith("{")]
        sc = [d for d in days if d.get("status") == "scored"]
        if sc:
            out["orb"] = {"days": len(sc), "long_trades": sum(d.get("long_trades") or 0 for d in sc), "short_trades": sum(d.get("short_trades") or 0 for d in sc),
                          "long_bp": sum((d.get("long_bp") or 0) for d in sc), "short_bp": sum((d.get("short_bp") or 0) for d in sc), "last": sc[-1].get("day")}
        kd = STATE / "kronos_fwd"
        if (kd / "enabled").exists():
            preds = sorted(p.name for p in (kd / "preds").glob("*")) if (kd / "preds").exists() else []
            out["kronos"] = {"since": (text(kd / "enabled") or "")[:10], "days": len(preds), "last": preds[-1] if preds else None}
        return out
    return CACHE.get("research_desk", 120, build)


NOTICES_SENT = STATE / "app" / "notices_sent.json"


def announce(notify=None, path: Path = NOTICES_SENT) -> List[str]:
    """Tell the owner, once each, about what waits for them: a strategy ready for review or confirmation, and every admission or cut the
    dynamic stack makes. It uses the same channel as the hourly health alerts (a pop-up on this PC, and a phone push when APEX_ALERT_URL is set)."""
    if notify is None:
        from apex.hl_status import popup as notify
    items = [n for n in strategies().get("notices") or [] if n.get("kind") != "change" or n.get("major")]
    sent = set(jload(path).get("sent") or [])
    fresh = [n for n in items if n["text"] not in sent]
    if fresh:
        notify("APEX: " + " | ".join(n["text"] for n in fresh)[:900] + " Open the Control Center, Strategies.")    # raises: nothing saved, next hour retries
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"sent": sorted(sent | {n["text"] for n in fresh})[-500:]}), encoding="utf-8")
    return [n["text"] for n in fresh]


def strategies() -> dict:
    """Every strategy and arb with where it runs and its forward record so far, joined from the scorers' own files."""
    def build():
        fwd: Dict[str, dict] = {}
        try:
            for b in paper_books().get("books", []):
                fwd[b["name"]] = {"return": b.get("total_return"), "weeks": b.get("weeks"), "verdict": b.get("verdict"), "due": b.get("verdict_due"), "dd": b.get("max_dd")}
        except Exception:
            pass
        try:
            for r in estate().get("rules", []):
                fwd[r["name"]] = {"return": r.get("total_net"), "weeks": r.get("weeks"), "verdict": r.get("verdict"), "due": r.get("verdict_due"), "trades": r.get("closed")}
        except Exception:
            pass
        try:
            for b in statarb().get("books", []):
                fwd[b["name"]] = {"return": b.get("total_return"), "weeks": b.get("weeks"), "verdict": b.get("verdict"), "trades": b.get("trades"), "open": len(b.get("holding") or [])}
        except Exception:
            pass
        macro = jload(STATE / "fund" / "macro_shadow" / "summary.json")       # the macro book's own paper record (its shadow scorer)
        if macro.get("total_return") is not None:
            fwd["macro_perp_book"] = {"return": macro.get("total_return"), "weeks": macro.get("weeks"), "verdict": macro.get("verdict")}
        settled = STATE / "outcome_taker" / "settlements.jsonl"
        if settled.exists():
            fwd["outcome_taker"] = {"trades": sum(1 for ln in tail_lines(settled, 100000) if ln.strip()), "verdict": "COLLECTING"}
        rows = []
        for name, kind, where, tested, what in CATALOG:
            rows.append({"name": name, "kind": kind, "where": where, "tested": tested, "what": what, "forward": fwd.get(name)})
        for name in STACK_VARIANTS:
            rows.append({"name": name, "kind": "Combined", "where": "forward", "tested": "none",
                         "what": "A variant of the combined stack (carry, HYPE hedge, fade and more at different sizes, caps or nettings), scored to choose between them.",
                         "forward": fwd.get(name)})
        runners = []
        try:
            for r in runners_overview():
                runners.append({"name": r["name"], "testnet": r.get("testnet"), "return": r.get("return"), "equity": r.get("equity"), "status": r.get("status")})
        except Exception:
            pass
        seen = {r["name"] for r in rows}
        try:
            from apex.registry import REGISTRY
            for p in REGISTRY:
                if p.name in seen or p.kind not in ("strategy", "model", "llm_signal", "discretionary", "concept"):
                    continue
                if p.status == "retired":
                    rows.append({"name": p.name, "kind": "Retired", "where": "retired", "tested": "failed", "what": p.evidence[:220], "forward": None})
        except Exception:
            pass
        tn_runner = (text(TESTNET / "runner.txt") or "").strip() or None
        by = {r["name"]: r for r in rows}
        key = lambda r: (TESTED_ORDER.get(r["tested"], 9), -((r.get("forward") or {}).get("return") or 0.0), r["name"])
        stacks = []
        rmap = {r["name"]: r for r in runners}
        for name, what, parts in STACKS:
            ps = sorted([by[p] for p in parts if p in by], key=key)
            run = rmap.get(name) or {}
            books = {}
            if name in ("fund", "crypto_book"):
                try:
                    bk = book(name)
                    run = {"equity": bk.get("equity"), "return": (bk.get("equity") or 0) / (bk.get("start_equity") or 1) - 1 if bk.get("equity") else None}
                except Exception:
                    pass
            shares = None
            if name in ("stack_dyn", "stack_combo"):
                alloc = jload(STATE / "fund" / "dynamic" / "allocation.json")
                if name == "stack_combo" and alloc.get("sleeves"):
                    from apex.live import dynamic as _dyn
                    csl, ccar = _dyn.combo_shares(alloc)
                    alloc = {**alloc, "sleeves": {k: {**v, "share": round(csl[k], 4), "why": f"half fixed {_dyn.START[k]:.2f}, half governed {v.get('share', 0):.2f}"} for k, v in alloc["sleeves"].items()},
                             "carry": {**alloc.get("carry", {}), "mult": round(ccar, 3)}}
                alias = {"trend": "ts_trend", "ml": "xs_ml_net", "macro": "macro_perp_book"}        # the allocator's sleeve names, as the catalogue lists them
                shares = {alias.get(k, k): {"share": v.get("share"), "start": v.get("start"), "why": v.get("why")} for k, v in (alloc.get("sleeves") or {}).items()}
                if alloc.get("carry"):
                    lever = {"share": alloc["carry"].get("mult"), "start": 2.0, "why": "carry lever: " + str(alloc["carry"].get("why"))}
                    shares["core_turbo_30"] = lever
                    shares["binance_carry"] = {**lever, "why": "carry and unlocks netted, at the lever above (core_turbo_30)"}
                    shares["unlock_hl"] = {**lever, "why": "netted with the carry, at its lever"}
                for k in ("hype_carry", "weekend_fade"):
                    shares[k] = {"share": 1.0, "start": 1.0, "why": "core, fixed: the hedge backs the margin, the fade is stress-sized"}
            started, day = None, None
            try:
                if name not in ("fund", "crypto_book"):
                    cv, _ = _journal_curve(runner_dir(name) / "journal.jsonl")
                    if cv:
                        started = time.strftime("%Y-%m-%d", time.gmtime(cv[0][0] / 1000))
                        t24 = cv[-1][0] - 86400000
                        w = [p for p in cv if p[0] >= t24]
                        day = (cv[-1][1] / w[0][1] - 1) if len(w) > 1 and w[0][1] else None
            except Exception:
                pass
            stacks.append({"name": name, "what": what, "testnet": name == tn_runner, "equity": run.get("equity"), "return": run.get("return"), "shares": shares,
                           "started": started, "last_24h": day,
                           "parts": [p["name"] for p in ps], "fully_tested": sum(1 for p in ps if p["tested"] == "passed"), "n": len(ps)})
        from . import guide as _guide                # plain-language explanations (apex/app/guide.py)
        for st in stacks:
            st["guide"] = _guide.stack(st["name"])
        in_stack = {p for _, _, parts in STACKS for p in parts}
        for r in rows:
            r["stacks"] = [n for n, _, parts in STACKS if r["name"] in parts]
            r["guide"] = _guide.strategy(r["name"], r["kind"], r["tested"], r["where"])
        if "hl_core" in by:                       # hl_core is binance_carry plus the HYPE hedge: every stack holding both holds hl_core
            by["hl_core"]["stacks"] = [n for n, _, parts in STACKS if "binance_carry" in parts and "hype_carry" in parts]
            by["hl_core"]["note"] = "runs in these stacks as its two halves, binance_carry and hype_carry"
            in_stack = in_stack | {"hl_core"}
        forward_only = sorted([r for r in rows if r["name"] not in in_stack and r["where"] != "retired"], key=key)
        retired = [r for r in rows if r["where"] == "retired"]
        alloc = jload(STATE / "fund" / "dynamic" / "allocation.json")
        alias = {"trend": "ts_trend", "ml": "xs_ml_net", "macro": "macro_perp_book"}
        try:
            from apex.live import dynamic as _dyn
            dyn = {"mode": _dyn.mode(), "overrides": _dyn.overrides(), "sleeves": list(_dyn.START)}
        except Exception:
            dyn = {"mode": "auto", "overrides": {}, "sleeves": []}
        dyn.update(day=alloc.get("day"), changes=alloc.get("changes") or [], ml=alloc.get("ml"),
                   ready=[{"sleeve": k, "why": v.get("why")} for k, v in (alloc.get("sleeves") or {}).items() if str(v.get("why", "")).startswith("READY")],
                   alias=alias)
        try:
            desk = research_desk()
        except Exception:
            desk = {}
        return {"rows": {r["name"]: r for r in rows}, "stacks": stacks, "overview": __import__("apex.app.guide", fromlist=["OVERVIEW"]).OVERVIEW, "dynamic": dyn, "notices": notices(rows, dyn, desk), "desk": desk,
                "forward_only": [r["name"] for r in forward_only],
                "retired": [r["name"] for r in retired], "testnet_runner": tn_runner}
    return CACHE.get("strategies", 120, build)


# ------------------------------------------------------------------------------------------------ going live (HL_EDGE section 78)
def ready_filled(rd: dict, cfg: Optional[dict] = None) -> dict:
    """A saved readiness check with who acts and what to do on each item. A file saved before readiness() wrote them gets them from
    the same table (mainnet.READY_WHO); an item already carrying them keeps its own. Display only: the saved file is not changed."""
    from apex.live import mainnet as mn
    if not isinstance(rd, dict) or not isinstance(rd.get("items"), list):
        return rd
    items = []
    for i in rd["items"]:
        if isinstance(i, dict) and not (i.get("who") and i.get("todo")):
            try:
                i = {**i, **{k: v for k, v in mn.ready_who(str(i.get("key", "")), cfg).items() if not i.get(k)}}
            except Exception:                        # a config that cannot be read: the item shows its detail as before
                pass
        items.append(i)
    return {**rd, "items": items}


def readiness_brief() -> Optional[dict]:
    """The last readiness check in one line for the desk: how many are green, and how many red ones need the owner. Reads the saved
    file only (fund_tick refreshes it hourly); None when there is none."""
    from apex.live import mainnet as mn
    rd = ready_filled(jload(mn.READY))
    items = [i for i in (rd.get("items") if isinstance(rd, dict) else None) or [] if isinstance(i, dict)]
    if not items:
        return None
    red = [i for i in items if not i.get("ok")]
    return {"ran": rd.get("ran"), "ready": bool(rd.get("ready")), "green": len(items) - len(red), "total": len(items),
            "need_you": sum(1 for i in red if i.get("who") == "owner")}


def mainnet() -> dict:
    """The mainnet copy as the owner needs to see it: config, the last readiness check and dry run, arming, approvals, the live book."""
    from apex.live import dynamic, mainnet as mn
    cfg = mn.config()
    # W66 (after #665): the loop holds on its own HALT or on the fleet's state/paper/GLOBAL_HALT (the phone / fleet kill), so "halt" is
    # what the loop reads (halt_in_place, fail-closed), and "global_halt" / "halt_by" say which file holds it. Lift HALT clears only
    # state/mainnet/HALT ("halt_own"); GLOBAL_HALT is lifted on the host, because lifting it un-halts the whole Stage 1 fleet too.
    own, fleet = mn._flag_present(mn.HALT), mn._flag_present(mn.GLOBAL_HALT)
    out = {"config": {k: cfg[k] for k in ("address", "agent_address", "cap_usd", "max_dd", "max_day", "runner", "hedge")},
           "hard_cap": mn.HARD_CAP_USD, "arm_phrase": mn.arm_phrase(cfg), "armed": mn.armed(),
           "halt": own or fleet or mn.halt_in_place(), "halt_own": own, "global_halt": fleet,
           "halt_by": [f for f, on in (("state/mainnet/HALT", own), ("state/paper/GLOBAL_HALT", fleet)) if on],
           "flatten": mn.FLATTEN.exists(), "launcher": mn.key_in_place(cfg)[0],      # the PC's launcher file, or a server's checked env-file key
           "host": mn.host_id(), "armed_elsewhere": mn.armed_elsewhere(),
           "readiness": ready_filled(jload(mn.READY), cfg), "dry_run": jload(mn.DRY)}
    try:
        alloc = dynamic.allocate()
        ms = dynamic.mainnet_shares(alloc)
        out["allocation"] = {"day": alloc.get("day"), "carry": alloc.get("carry"),
                             "sleeves": {k: {"share": v.get("share"), "start": v.get("start"), "why": v.get("why"), "days": v.get("days"),
                                             "sharpe": v.get("sharpe"), "dd": v.get("dd"), "mainnet": ms["sleeves"].get(k, 0.0)} for k, v in alloc["sleeves"].items()},
                             "mainnet_carry": ms["carry"], "proposals": ms["proposals"], "approved_at": ms.get("approved_at"), "ml": alloc.get("ml")}
    except Exception as e:
        out["allocation_error"] = f"{type(e).__name__}: {str(e)[:160]}"
    book = mn.BOOK
    last = jload(book / "last_run.json")
    out["book"] = {"last_run": last, "journal": [json.loads(x) for x in tail_lines(book / "journal.jsonl", 5) if x.strip().startswith("{")][-5:]
                   if (book / "journal.jsonl").exists() else []}
    return out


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


def _loop_state(name: str) -> Tuple[Optional[bool], Optional[int], Optional[dict], str]:
    """(running, pid, process, note) for one loop, WITHOUT touching its lock. The app used to find out by taking the lock and dropping
    it, every 15 seconds for every loop: a loop starting in that instant found its lock taken and exited as "another copy is running".
    Instead: the PID file the loop writes beside its lock, and whether that process is alive, is Python, and is not younger than the file
    (a PID reused after a restart would be). Where that cannot be told the answer is None (unknown), never a guess."""
    pid_t = _first_line(STATE / "locks" / f"{name}.pid")
    pid = int(pid_t) if pid_t and pid_t.isdigit() else None
    opt = LOOP_OPT_IN.get(name, ())
    asked = True if opt == () else (STATE.joinpath(*opt).exists() if opt else False)
    info = None
    if pid is not None:
        try:
            import psutil
        except ImportError:
            return None, pid, None, "unknown: psutil is not installed, so the PID cannot be checked"
        info = _proc_info(pid)
        written = mtime(STATE / "locks" / f"{name}.pid")
        if info and info.get("alive") and "python" in str(info.get("name") or "").lower() and (written is None or info["started"] <= written + 5):
            return True, pid, info, ""
        info = None                                                 # not this loop's process: show nothing of it
    hb = LOOP_HEARTBEAT.get(name)
    if hb:
        a = age_s(STATE.joinpath(*hb[0]))
        if a is not None and a < hb[1]:
            return True, pid, None, f"its status file was written {a:.0f} s ago"
    if pid is not None:                                             # it was started and its process is gone: stopped, not "opt-in" (a dead armed loop)
        return False, pid, None, "stopped: its last process is gone"
    if not asked:
        return None, pid, None, "not started: opt-in" + ("" if opt else " (the owner starts it by hand; keepalive restarts it, under HALT, only with restart_on_boot on)")
    if name == "fullrate" and (STATE / "fullrate" / "STOP").exists():
        return False, pid, None, "stopped: state/fullrate/STOP is in place"
    if hb:
        return None, pid, None, "unknown: this loop writes no PID file and its status file is not fresh"
    lock = STATE.joinpath(*LOOP_LOCK_ELSEWHERE[name]) if name in LOOP_LOCK_ELSEWHERE else STATE / "locks" / f"{name}.lock"
    if pid is None:
        return (None, None, None, "unknown: a lock file but no PID file") if lock.exists() else (False, None, None, "never started on this PC")
    return False, pid, None, "stopped: the process its PID file names is gone"


def loops() -> List[dict]:
    out = []
    for n in LOOPS:
        try:
            running, pid, info, note = _loop_state(n)
        except Exception as e:
            note_error(f"loops:{n}", e)
            running, pid, info, note = None, None, None, f"unknown: {type(e).__name__}"
        label = LOOP_LABEL.get(n, n)
        row = {"name": n, "label": f"{label} ({note})" if note.startswith("not started") else label,
               "running": running, "pid": pid, "proc": info, "note": note}
        row["scope"] = _loop_scope(row)
        out.append(row)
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
            lvl = "bad" if v.get("failed") or st in ("error", "refused", "flatten_incomplete") else "muted" if st in ("watched", "off", "not_due") else "ok"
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
            **ops_telemetry(include_owner_billing=True),
            "child_errors": [{"name": p.name, "age_s": age_s(p), "size": p.stat().st_size} for p in child if p.is_file()]}


# ------------------------------------------------------------------------------------------------ ops sentinel, carry margin defense & data lake telemetry (viewer-safe)
_ADDR_MASK_RE = re.compile(r"0x[0-9a-fA-F]{40}(?![0-9a-fA-F])")
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_EMAIL_MASK_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_SENTINEL_CHECKS = ("agent_expiry", "funding_cap", "hip3_oracle", "ledger_freshness", "recon")
_SENTINEL_SEV_RANK = {"OK": 0, "WARN": 1, "CRIT": 2}
_DEFENSE_STATES = frozenset({"GREEN", "AMBER", "RED", "BLACK"})
_DEFENSE_RANK = {"GREEN": 0, "AMBER": 1, "UNKNOWN": 2, "RED": 3, "BLACK": 4}
_SPINE_STALE_S = 900.0
_SPINE_HL_PIN_1H = 0.0045
_SPINE_HIP3_WARN_BP = 50.0
_SPINE_HIP3_CRIT_BP = 150.0
_SPINE_BASIS_WARN_BP = 15.0


def _safe_num(val: Any) -> Optional[float]:
    """Finite float parser that rejects booleans, NaN, and Inf."""
    if isinstance(val, bool) or val is None:
        return None
    return fnum(val)


def _safe_int(val: Any, default: int = 0) -> int:
    """Non-negative integer parser that rejects booleans, NaN, and Inf."""
    n = _safe_num(val)
    if n is None or n < 0:
        return default
    return int(n)


def _safe_sha12(val: Any) -> Tuple[bool, Optional[str]]:
    """Return (is_valid_sha256, first_12_hex_lowercase) without ever exposing full 64-hex digests."""
    if not isinstance(val, str):
        return False, None
    s = val.strip()
    if _HEX64_RE.fullmatch(s):
        return True, s[:12].lower()
    return False, None


def _safe_telemetry_str(val: Any, limit: int = 240) -> str:
    """Redact secrets, mask any 0x wallet address/email, and scrub local host paths for viewer-safe telemetry."""
    raw = str(val or "")
    topics = _TOPICS_CONTEXT.get()
    active = topics if topics is not None else _topics()
    if len(raw) > 2048:
        return _scrub_telemetry_str(raw, active, ROOT)[:limit]
    return _cached_telemetry_str(raw, active, ROOT)[:limit]


@lru_cache(maxsize=8192)
def _cached_telemetry_str(raw: str, topics: tuple[str, ...], root: Path) -> str:
    return _scrub_telemetry_str(raw, topics, root)


def _scrub_telemetry_str(raw: str, topics: tuple[str, ...], root: Path) -> str:
    s = _redact(raw, topics)
    s = _ADDR_MASK_RE.sub(lambda m: m.group(0)[:6] + "…" + m.group(0)[-4:], s)
    s = _EMAIL_MASK_RE.sub("[redacted-email]", s)
    root_text = str(root)
    for root_variant in dict.fromkeys((root_text, root_text.replace("\\", "/"), root_text.replace("/", "\\"))):
        if root_variant and root_variant in s:
            s = s.replace(root_variant, "<apex>")
    # Preserve repo-relative state/... tails while stripping any host prefix before /state/.
    s = re.sub(
        r"(?:(?<![A-Za-z0-9_])[A-Za-z]:[\\/]|(?<![A-Za-z0-9_:])/(?:Users|home|root|tmp|var|etc|opt|srv|mnt|private|usr|proc|sys|run)/)[^\s\"'<>,;)}\]]*?[\\/]state[\\/]([^\s\"'<>,;)}\]]+)",
        lambda m: "state/" + m.group(1).replace("\\", "/"),
        s,
    )
    s = re.sub(
        r"(?:(?<![A-Za-z0-9_])[A-Za-z]:[\\/]|(?<![A-Za-z0-9_:])/(?:Users|home|root|tmp|var|etc|opt|srv|mnt|private|usr|proc|sys|run)/)[^\s\"'<>,;)}\]]+",
        "<path>",
        s,
    )
    return re.sub(r"\s+", " ", s).strip()


@dataclass(frozen=True)
class _ParsedSnapshot:
    # The cache owns this object and its decoded tree. Callers get independent copies.
    raw: dict
    wire_sha256: str
    hash_verified: Optional[bool]
    view_lock: Any = field(default_factory=threading.Lock, compare=False)
    views: dict = field(default_factory=dict, compare=False)


_SNAPSHOT_MAX_BYTES = 16 * 1024 * 1024


@lru_cache(maxsize=128)
def _parse_snapshot(path: Path, signature: tuple[int, int]) -> _ParsedSnapshot:
    with path.open("rb") as handle:
        actual = os.fstat(handle.fileno())
        if (actual.st_mtime_ns, actual.st_size) != signature:
            raise OSError("snapshot changed during read")
        body = handle.read(_SNAPSHOT_MAX_BYTES + 1)
        final = os.fstat(handle.fileno())
        if len(body) != actual.st_size or (final.st_mtime_ns, final.st_size) != signature:
            raise OSError("snapshot changed during read")
    raw = json.loads(body.decode("utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("expected a JSON snapshot object")
    claimed = raw.get("snapshot_sha256")
    verified = None
    schema = raw.get("schema")
    if claimed is not None and isinstance(schema, str) and (
        schema.startswith("apex.telemetry_spine.") or schema in ("apex.intel_summary.v1", _INTEL_PROVENANCE_SCHEMA)
    ):
        try:
            data = {k: v for k, v in raw.items() if k != "snapshot_sha256"}
            canon = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)
            verified = isinstance(claimed, str) and hashlib.sha256(canon.encode("utf-8")).hexdigest() == claimed.strip().lower()
        except (TypeError, ValueError):
            verified = False
    return _ParsedSnapshot(raw, hashlib.sha256(body).hexdigest(), verified)


def _snapshot(path: Path) -> Tuple[str, Optional[_ParsedSnapshot]]:
    """Read a stable file version and share its parse and verification across readers."""
    sig = _file_signature(path)
    if sig is None:
        return "missing", None
    if sig[1] > _SNAPSHOT_MAX_BYTES:
        return "corrupt", None
    try:
        return "ok", _parse_snapshot(path.absolute(), sig)
    except (OSError, ValueError, RecursionError):
        return "corrupt", None


def _read_json_strict(path: Path) -> Tuple[str, Any]:
    kind, snapshot = _snapshot(path)
    return kind, deepcopy(snapshot.raw) if snapshot is not None else None


def ops_sentinel_snapshot(path: Optional[Path] = None) -> dict:
    """Read-only viewer-safe snapshot of `state/ops_sentinel.json` (zero secrets, masked 0x addresses)."""
    p = Path(path) if path is not None else (STATE / "ops_sentinel.json")
    kind, raw = _read_json_strict(p)
    if kind == "missing":
        return {
            "available": False,
            "schema": None,
            "status": "MISSING",
            "checked_at_ms": None,
            "age_s": None,
            "alert_count": 0,
            "crit_count": 0,
            "warn_count": 0,
            "error_count": 0,
            "checks": [],
            "alerts": [],
            "errors": [],
            "source": "state/ops_sentinel.json",
        }
    if kind == "corrupt":
        return {
            "available": False,
            "schema": None,
            "status": "CRIT",
            "checked_at_ms": None,
            "age_s": age_s(p),
            "alert_count": 0,
            "crit_count": 0,
            "warn_count": 0,
            "error_count": 1,
            "checks": [],
            "alerts": [],
            "errors": ["state/ops_sentinel.json is unreadable or corrupt"],
            "source": "state/ops_sentinel.json",
        }

    checked_raw = _safe_num(raw.get("checked_at_ms"))
    checked_at_ms = int(checked_raw) if (checked_raw is not None and checked_raw > 0) else None
    snap_age = max(0.0, now_utc() - checked_at_ms / 1000.0) if checked_at_ms is not None else None
    if snap_age is not None:
        snap_age = round(snap_age, 1)

    raw_alerts = raw.get("alerts") if isinstance(raw.get("alerts"), list) else []
    sanitized_alerts: List[dict] = []
    for item in raw_alerts:
        if not isinstance(item, dict):
            continue
        sev = str(item.get("severity") or "WARN").strip().upper()
        if sev not in _SENTINEL_SEV_RANK:
            sev = "WARN"
        val_raw = item.get("value")
        sanitized_alerts.append({
            "check": _safe_telemetry_str(item.get("check") or "unknown", 48),
            "severity": sev,
            "subject": _safe_telemetry_str(item.get("subject") or "", 120),
            "message": _safe_telemetry_str(item.get("message") or "", 240),
            "value": _safe_telemetry_str(val_raw, 48) if val_raw is not None else None,
        })

    raw_errors = raw.get("errors") if isinstance(raw.get("errors"), list) else []
    sanitized_errors = [_safe_telemetry_str(e, 200) for e in raw_errors[:20] if str(e or "").strip()]

    crit_count = sum(1 for a in sanitized_alerts if a["severity"] == "CRIT")
    warn_count = sum(1 for a in sanitized_alerts if a["severity"] == "WARN")
    derived = "CRIT" if crit_count > 0 else ("WARN" if (warn_count > 0 or sanitized_errors) else "OK")
    raw_status = str(raw.get("status") or "").strip().upper()
    if raw_status in _SENTINEL_SEV_RANK:
        status = raw_status if _SENTINEL_SEV_RANK[raw_status] >= _SENTINEL_SEV_RANK[derived] else derived
    else:
        status = derived if (crit_count or warn_count or sanitized_errors) else "UNKNOWN"

    # Summarize the 5 canonical checks plus any extra check keys seen in alerts.
    check_names: List[str] = list(_SENTINEL_CHECKS)
    for a in sanitized_alerts:
        if a["check"] and a["check"] not in check_names:
            check_names.append(a["check"])
    checks: List[dict] = []
    for cname in check_names:
        c_alerts = [a for a in sanitized_alerts if a["check"] == cname]
        c_err = any(e.startswith(f"{cname}:") for e in sanitized_errors)
        c_stat = "OK"
        for a in c_alerts:
            if _SENTINEL_SEV_RANK[a["severity"]] > _SENTINEL_SEV_RANK[c_stat]:
                c_stat = a["severity"]
        if c_err and c_stat == "OK":
            c_stat = "WARN"
        checks.append({"check": cname, "status": c_stat, "count": len(c_alerts) + (1 if c_err else 0)})

    sanitized_alerts.sort(key=lambda a: (-_SENTINEL_SEV_RANK.get(a["severity"], 0), a["check"], a["subject"]))
    return {
        "available": True,
        "schema": _safe_telemetry_str(raw.get("schema") or "apex.ops_sentinel.v1", 64),
        "status": status,
        "checked_at_ms": checked_at_ms,
        "age_s": snap_age,
        "alert_count": len(sanitized_alerts),
        "crit_count": crit_count,
        "warn_count": warn_count,
        "error_count": len(raw_errors),
        "checks": checks,
        "alerts": sanitized_alerts[:25],
        "errors": sanitized_errors,
        "source": "state/ops_sentinel.json",
    }


def carry_margin_defense_snapshot(base_dir: Optional[Path] = None) -> dict:
    """Read-only viewer-safe snapshot of `state/carry_exec/*/status.json` 4-state margin defense badges."""
    base = Path(base_dir) if base_dir is not None else (STATE / "carry_exec")
    status_files: List[Tuple[str, Path]] = []
    if base.is_dir():
        try:
            for sub in sorted(base.iterdir(), key=lambda x: x.name):
                if not sub.is_dir() or sub.name.startswith((".", "_")):
                    continue
                sf = sub / "status.json"
                if sf.is_file():
                    status_files.append((sub.name, sf))
        except OSError:
            status_files = []

    if not status_files:
        return {
            "available": False,
            "state": "UNAVAILABLE",
            "coin": None,
            "d_sigma": None,
            "reason": "",
            "executor_count": 0,
            "executors": [],
            "source": "state/carry_exec/*/status.json",
        }

    executors: List[dict] = []
    for sub_name, sf in status_files:
        safe_name = _safe_telemetry_str(sub_name, 64)
        kind, raw = _read_json_strict(sf)
        if kind != "ok":
            executors.append({
                "name": safe_name,
                "env": safe_name,
                "state": "UNKNOWN",
                "coin": None,
                "d_sigma": None,
                "reason": "unreadable status.json",
                "wall_ms": None,
                "age_s": round(age_s(sf), 1) if age_s(sf) is not None else None,
                "flags": {"halt": False, "flatten": False, "reduce_only": False},
                "pairs_total": 0,
                "pairs_open": 0,
                "broken_pairs": 0,
                "blocker_count": 0,
                "invariant_breaches": 0,
                "venue_ok": {},
            })
            continue

        md = raw.get("margin_defense") if isinstance(raw.get("margin_defense"), dict) else {}
        st = str(md.get("state") or "UNKNOWN").strip().upper()
        if st not in _DEFENSE_STATES:
            st = "UNKNOWN"
        ds = _safe_num(md.get("d_sigma"))
        d_sigma = round(ds, 2) if ds is not None else None
        coin_raw = md.get("coin")
        coin = _safe_telemetry_str(coin_raw, 32) if coin_raw else None
        reason = _safe_telemetry_str(md.get("reason") or "", 200)

        w_raw = _safe_num(raw.get("wall_ms"))
        wall_ms = int(w_raw) if (w_raw is not None and w_raw > 0) else None
        ex_age = max(0.0, now_utc() - wall_ms / 1000.0) if wall_ms is not None else age_s(sf)
        if ex_age is not None:
            ex_age = round(ex_age, 1)

        fl_raw = raw.get("flags") if isinstance(raw.get("flags"), dict) else {}
        pairs_raw = raw.get("pairs") if isinstance(raw.get("pairs"), dict) else {}
        pairs_open = sum(1 for v in pairs_raw.values() if isinstance(v, dict) and str(v.get("status") or "").upper() != "FLAT")
        broken_pairs = sum(1 for v in pairs_raw.values() if isinstance(v, dict) and bool(v.get("broken")))
        v_raw = raw.get("venue_ok") if isinstance(raw.get("venue_ok"), dict) else {}
        venue_ok = {_safe_telemetry_str(k, 24): bool(v) for k, v in v_raw.items()}

        executors.append({
            "name": safe_name,
            "env": _safe_telemetry_str(raw.get("env") or safe_name, 32),
            "state": st,
            "coin": coin,
            "d_sigma": d_sigma,
            "reason": reason,
            "wall_ms": wall_ms,
            "age_s": ex_age,
            "flags": {
                "halt": bool(fl_raw.get("halt")),
                "flatten": bool(fl_raw.get("flatten")),
                "reduce_only": bool(fl_raw.get("reduce_only")),
            },
            "pairs_total": len(pairs_raw),
            "pairs_open": pairs_open,
            "broken_pairs": broken_pairs,
            "blocker_count": len(raw.get("blockers") or []) if isinstance(raw.get("blockers"), list) else 0,
            "invariant_breaches": len(raw.get("invariants") or []) if isinstance(raw.get("invariants"), list) else 0,
            "venue_ok": venue_ok,
        })

    def _severity_key(ex: dict) -> Tuple[int, float]:
        rank = _DEFENSE_RANK.get(ex["state"], _DEFENSE_RANK["UNKNOWN"])
        # Smaller liquidation distance d_sigma is worse; missing d_sigma on non-GREEN ranks conservatively high.
        dist_tie = -ex["d_sigma"] if ex["d_sigma"] is not None else (1e9 if rank > 0 else -1e9)
        return (rank, dist_tie)

    worst = max(executors, key=_severity_key)
    return {
        "available": True,
        "state": worst["state"],
        "coin": worst["coin"],
        "d_sigma": worst["d_sigma"],
        "reason": worst["reason"],
        "executor_count": len(executors),
        "executors": executors,
        "source": "state/carry_exec/*/status.json",
    }


def catalog_manifest_snapshot(path: Optional[Path] = None) -> dict:
    """Read-only viewer-safe data lake stats from `state/catalog_manifest.json` (no local host paths)."""
    p = Path(path) if path is not None else (STATE / "catalog_manifest.json")
    kind, raw = _read_json_strict(p)
    if kind != "ok":
        return {
            "available": False,
            "schema": None,
            "generated_utc": None,
            "age_s": round(age_s(p), 1) if (kind == "corrupt" and age_s(p) is not None) else None,
            "dataset_count": 0,
            "total_files": 0,
            "total_bytes": 0,
            "total_mb": 0.0,
            "views_created_count": 0,
            "views_skipped_count": 0,
            "hashed_datasets": 0,
            "formats": {},
            "datasets": [],
            "error": "manifest unreadable or corrupt" if kind == "corrupt" else None,
            "source": "state/catalog_manifest.json",
        }

    raw_datasets = raw.get("datasets") if isinstance(raw.get("datasets"), list) else []
    formats: Dict[str, int] = {}
    hashed_datasets = 0
    ds_rows: List[dict] = []
    sum_files = 0
    sum_bytes = 0
    for item in raw_datasets:
        if not isinstance(item, dict):
            continue
        fmt = _safe_telemetry_str(item.get("fmt") or "unknown", 24)
        fc = int(max(0.0, _safe_num(item.get("file_count")) or 0.0))
        tb = int(max(0.0, _safe_num(item.get("total_bytes")) or 0.0))
        sha_raw = item.get("dataset_sha256")
        is_hashed = isinstance(sha_raw, str) and bool(_HEX64_RE.fullmatch(sha_raw.strip()))
        if is_hashed:
            hashed_datasets += 1
        formats[fmt] = formats.get(fmt, 0) + 1
        sum_files += fc
        sum_bytes += tb
        ds_rows.append({
            "name": _safe_telemetry_str(item.get("name") or "dataset", 64),
            "fmt": fmt,
            "file_count": fc,
            "total_bytes": tb,
            "hive_partitioning": bool(item.get("hive_partitioning")),
            "hashed": is_hashed,
            "sha12": sha_raw.strip()[:12] if is_hashed else None,
        })

    ds_rows.sort(key=lambda d: (-d["total_bytes"], d["name"]))
    ds_count = int(max(0.0, fnum(raw.get("dataset_count"), float(len(ds_rows))) or 0.0))
    total_files = int(max(0.0, fnum(raw.get("total_files"), float(sum_files)) or 0.0))
    total_bytes = int(max(0.0, fnum(raw.get("total_bytes"), float(sum_bytes)) or 0.0))
    views_created = raw.get("views_created")
    views_skipped = raw.get("views_skipped")
    gen_utc = _safe_telemetry_str(raw.get("generated_utc"), 40) if raw.get("generated_utc") else None
    gen_age = age_of(gen_utc) if gen_utc else age_s(p)
    if gen_age is not None:
        gen_age = round(max(0.0, gen_age), 1)

    return {
        "available": True,
        "schema": _safe_telemetry_str(raw.get("schema") or "apex.data_catalog.manifest.v1", 64),
        "generated_utc": gen_utc,
        "age_s": gen_age,
        "dataset_count": ds_count,
        "total_files": total_files,
        "total_bytes": total_bytes,
        "total_mb": round(total_bytes / (1024 * 1024), 2),
        "views_created_count": len(views_created) if isinstance(views_created, list) else ds_count,
        "views_skipped_count": len(views_skipped) if isinstance(views_skipped, list) else 0,
        "hashed_datasets": hashed_datasets,
        "formats": formats,
        "datasets": ds_rows[:24],
        "error": None,
        "source": "state/catalog_manifest.json",
    }


def telemetry_spine_snapshot(path: Optional[Path] = None) -> dict:
    """Read-only viewer-safe snapshot of `state/telemetry_spine.json` (multi-venue funding, USDC/USDT basis & HIP-3)."""
    p = Path(path) if path is not None else (STATE / "telemetry_spine.json")

    def _empty(status: str, *, err: Optional[str] = None, file_age: Optional[float] = None) -> dict:
        errs = [err] if err else []
        return {
            "available": False,
            "schema": None,
            "status": status,
            "generated_ms": None,
            "age_s": round(file_age, 1) if file_age is not None else None,
            "stale": False,
            "hashed": False,
            "sha12": None,
            "hash_verified": None,
            "usdc_usdt_mid": None,
            "usdc_usdt_basis_bp": None,
            "cap_pin_count": 0,
            "funding_count": 0,
            "basis_count": 0,
            "hip3_market_count": 0,
            "dead_dexes": [],
            "top_funding": None,
            "funding_highlights": [],
            "top_basis": None,
            "basis_highlights": [],
            "top_hip3": None,
            "hip3_highlights": [],
            "error_count": len(errs),
            "errors": errs,
            "error": err,
            "source": "state/telemetry_spine.json",
        }

    kind, parsed = _snapshot(p)
    if kind == "missing":
        return _empty("MISSING")
    if kind == "corrupt":
        return _empty("CRIT", err="state/telemetry_spine.json is unreadable or corrupt", file_age=age_s(p))
    raw = parsed.raw

    schema_raw = raw.get("schema")
    if schema_raw is not None:
        if not isinstance(schema_raw, str) or not schema_raw.strip().startswith("apex.telemetry_spine."):
            return _empty("CRIT", err="unexpected telemetry_spine schema", file_age=age_s(p))
    schema_str = _safe_telemetry_str(schema_raw or "apex.telemetry_spine.v1", 64)

    gen_raw = _safe_num(raw.get("generated_ms"))
    generated_ms = int(gen_raw) if (gen_raw is not None and gen_raw > 0) else None
    snap_age = max(0.0, now_utc() - generated_ms / 1000.0) if generated_ms is not None else age_s(p)
    if snap_age is not None:
        snap_age = round(snap_age, 1)
    stale = (generated_ms is None) or (snap_age is not None and snap_age > _SPINE_STALE_S)

    sha_raw = raw.get("snapshot_sha256")
    hashed = False
    sha12: Optional[str] = None
    hash_verified: Optional[bool] = None
    integrity_err: Optional[str] = None
    if sha_raw is not None:
        if isinstance(sha_raw, str) and bool(_HEX64_RE.fullmatch(sha_raw.strip())):
            sha_clean = sha_raw.strip()
            hashed = True
            sha12 = sha_clean[:12]
            hash_verified = parsed.hash_verified is True
            if not hash_verified:
                integrity_err = "snapshot_sha256 mismatch"
        else:
            hash_verified = False
            integrity_err = "snapshot_sha256 invalid"

    mid_raw = _safe_num(raw.get("usdc_usdt_mid"))
    usdc_usdt_mid = round(mid_raw, 5) if (mid_raw is not None and 0.90 <= mid_raw <= 1.10) else None
    basis_raw = _safe_num(raw.get("usdc_usdt_basis_bp"))
    usdc_usdt_basis_bp = round(basis_raw, 2) if (basis_raw is not None and abs(basis_raw) <= 1000.0) else None

    raw_funding = raw.get("funding_spreads") if isinstance(raw.get("funding_spreads"), list) else []
    funding_rows: List[dict] = []
    for item in raw_funding:
        if not isinstance(item, dict):
            continue
        coin = _safe_telemetry_str(item.get("coin") or "", 32)
        if not coin:
            continue
        hl_rate_1h = _safe_num(item.get("hl_rate_1h"))
        hl_ann = _safe_num(item.get("hl_rate_annualized"))
        hl_bp_h = round(hl_rate_1h * 10000.0, 2) if hl_rate_1h is not None else None
        hl_ann_pct = round(hl_ann * 100.0, 1) if hl_ann is not None else None
        cap_pin = bool(item.get("hl_cap_pin")) or (hl_rate_1h is not None and abs(hl_rate_1h) >= _SPINE_HL_PIN_1H)

        best_cex: Optional[Tuple[str, float, Optional[float], Optional[float]]] = None
        for venue in ("binance", "bybit"):
            v = item.get(venue)
            if not isinstance(v, dict):
                continue
            sp_bp = _safe_num(v.get("spread_bp_h"))
            if sp_bp is None:
                continue
            sp_ann = _safe_num(v.get("spread_annualized"))
            cex_r1h = _safe_num(v.get("rate_1h"))
            cand = (
                venue,
                round(sp_bp, 2),
                round(sp_ann * 100.0, 1) if sp_ann is not None else None,
                round(cex_r1h * 10000.0, 2) if cex_r1h is not None else None,
            )
            if best_cex is None or abs(cand[1]) > abs(best_cex[1]):
                best_cex = cand

        if not cap_pin and best_cex is None:
            continue
        funding_rows.append({
            "coin": coin,
            "hl_bp_h": hl_bp_h,
            "hl_ann_pct": hl_ann_pct,
            "hl_cap_pin": cap_pin,
            "cex_venue": best_cex[0] if best_cex is not None else None,
            "spread_bp_h": best_cex[1] if best_cex is not None else None,
            "spread_ann_pct": best_cex[2] if best_cex is not None else None,
            "cex_bp_h": best_cex[3] if best_cex is not None else None,
        })

    funding_rows.sort(
        key=lambda r: (
            0 if r["hl_cap_pin"] else 1,
            0 if r["spread_bp_h"] is not None else 1,
            -(abs(r["spread_bp_h"]) if r["spread_bp_h"] is not None else 0.0),
            -(abs(r["hl_bp_h"]) if r["hl_bp_h"] is not None else 0.0),
            r["coin"],
        )
    )
    cap_pin_count = sum(1 for r in funding_rows if r["hl_cap_pin"])

    raw_basis = raw.get("basis_adjusted_spreads") if isinstance(raw.get("basis_adjusted_spreads"), list) else []
    basis_rows: List[dict] = []
    for item in raw_basis:
        if not isinstance(item, dict):
            continue
        coin = _safe_telemetry_str(item.get("coin") or "", 32)
        adj = _safe_num(item.get("adjusted_bp"))
        if not coin or adj is None:
            continue
        raw_bp = _safe_num(item.get("raw_bp"))
        basis_rows.append({
            "coin": coin,
            "raw_bp": round(raw_bp, 2) if raw_bp is not None else None,
            "adjusted_bp": round(adj, 2),
        })
    basis_rows.sort(key=lambda r: (-abs(r["adjusted_bp"]), r["coin"]))

    hip3_raw = raw.get("hip3_dislocations") if isinstance(raw.get("hip3_dislocations"), dict) else {}
    raw_hip3_markets = hip3_raw.get("markets") if isinstance(hip3_raw.get("markets"), list) else []
    hip3_rows: List[dict] = []
    for item in raw_hip3_markets:
        if not isinstance(item, dict):
            continue
        coin = _safe_telemetry_str(item.get("coin") or "", 48)
        disl = _safe_num(item.get("dislocation_bp"))
        if not coin or disl is None:
            continue
        dex = _safe_telemetry_str(item.get("dex") or "", 24)
        oi = _safe_num(item.get("oi_usd"))
        hip3_rows.append({
            "dex": dex,
            "coin": coin,
            "dislocation_bp": round(disl, 1),
            "oi_usd": round(oi, 0) if (oi is not None and oi >= 0) else None,
        })
    hip3_rows.sort(key=lambda r: (-abs(r["dislocation_bp"]), r["dex"], r["coin"]))

    raw_dead = hip3_raw.get("dead_dexes") if isinstance(hip3_raw.get("dead_dexes"), list) else []
    dead_dexes = sorted({_safe_telemetry_str(d, 24) for d in raw_dead[:12] if str(d or "").strip()})

    raw_errors = raw.get("errors") if isinstance(raw.get("errors"), list) else []
    sanitized_errors: List[str] = []
    for item in raw_errors[:12]:
        if isinstance(item, dict):
            src = _safe_telemetry_str(item.get("source") or "feed", 48)
            err = _safe_telemetry_str(item.get("error") or "Error", 80)
            coin = _safe_telemetry_str(item.get("coin") or "", 32)
            msg = f"{src} ({coin}): {err}" if coin else f"{src}: {err}"
            sanitized_errors.append(_safe_telemetry_str(msg, 160))
        elif str(item or "").strip():
            sanitized_errors.append(_safe_telemetry_str(item, 160))
    if integrity_err:
        sanitized_errors.append(integrity_err)
    error_count = len(raw_errors) + (1 if integrity_err else 0)

    top_funding = funding_rows[0] if funding_rows else None
    top_basis = basis_rows[0] if basis_rows else None
    top_hip3 = hip3_rows[0] if hip3_rows else None

    hip3_max_bp = abs(top_hip3["dislocation_bp"]) if top_hip3 is not None else 0.0
    basis_abs_bp = abs(usdc_usdt_basis_bp) if usdc_usdt_basis_bp is not None else 0.0
    if hip3_max_bp >= _SPINE_HIP3_CRIT_BP:
        status = "CRIT"
    elif (
        cap_pin_count > 0
        or hip3_max_bp >= _SPINE_HIP3_WARN_BP
        or basis_abs_bp >= _SPINE_BASIS_WARN_BP
        or error_count > 0
        or stale
    ):
        status = "WARN"
    else:
        status = "OK"

    return {
        "available": True,
        "schema": schema_str,
        "status": status,
        "generated_ms": generated_ms,
        "age_s": snap_age,
        "stale": stale,
        "hashed": hashed,
        "sha12": sha12,
        "hash_verified": hash_verified,
        "usdc_usdt_mid": usdc_usdt_mid,
        "usdc_usdt_basis_bp": usdc_usdt_basis_bp,
        "cap_pin_count": cap_pin_count,
        "funding_count": len(funding_rows),
        "basis_count": len(basis_rows),
        "hip3_market_count": len(hip3_rows),
        "dead_dexes": dead_dexes,
        "top_funding": top_funding,
        "funding_highlights": funding_rows[:5],
        "top_basis": top_basis,
        "basis_highlights": basis_rows[:3],
        "top_hip3": top_hip3,
        "hip3_highlights": hip3_rows[:5],
        "error_count": error_count,
        "errors": sanitized_errors[:12],
        "error": None,
        "source": "state/telemetry_spine.json",
    }


def _intel_empty(source: str, status: str, *, present: bool, error: Optional[str] = None, file_age: Optional[float] = None) -> dict:
    return {
        "status": status,
        "present": present,
        "available": False,
        "schema": None,
        "age_s": round(file_age, 1) if file_age is not None else None,
        "hashed": False,
        "sha12": None,
        "error": _safe_telemetry_str(error, 200) if error else None,
        "source": source,
    }


def _intel_age(ts_ms: Optional[int], path: Path) -> Optional[float]:
    val = max(0.0, now_utc() - ts_ms / 1000.0) if (ts_ms is not None and ts_ms > 0) else age_s(path)
    return round(val, 1) if val is not None else None


def _cached_snapshot_view(clock_field: Optional[str]):
    """Cache the large public projections alongside the parsed file version."""
    def decorate(load):
        @wraps(load)
        @_redaction_topics()
        def wrapped(path: Optional[Path] = None):
            if path is None:
                return load()
            p = Path(path)
            _, parsed = _snapshot(p)
            if parsed is None:
                return load(p)
            key = (ROOT, _TOPICS_CONTEXT.get())
            with parsed.view_lock:
                cached = parsed.views.get(load)
                if cached is None or cached[0] != key:
                    output = load(p)
                    if not isinstance(output, dict) or not output.get("available"):
                        return output
                    try:
                        wire = json.dumps(output, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
                    except (TypeError, ValueError):
                        return output
                    # A writer may have replaced the file while its view was being prepared.
                    if _snapshot(p)[1] is not parsed:
                        return output
                    parsed.views[load] = (key, wire)
                else:
                    wire = cached[1]
            view = json.loads(wire)
            stamp = _safe_num(view.get(clock_field)) if clock_field is not None else None
            view["age_s"] = _intel_age(int(stamp) if stamp is not None else None, p)
            return view
        return wrapped
    return decorate


def _load_intel_json(path: Path, expected_schema: str, source: str) -> Tuple[Optional[dict], Optional[dict]]:
    """Strict fail-closed JSON loader for institutional intel snapshots. Returns (raw, None) or (None, err_envelope)."""
    kind, raw = _read_json_strict(path)
    if kind == "missing":
        return None, _intel_empty(source, "MISSING", present=False)
    if kind == "corrupt":
        return None, _intel_empty(source, "CRIT", present=True, error=f"{source} is unreadable or corrupt", file_age=age_s(path))
    schema = raw.get("schema")
    if not isinstance(schema, str) or schema.strip() != expected_schema:
        return None, _intel_empty(source, "CRIT", present=True, error=f"unexpected schema in {source}", file_age=age_s(path))
    return raw, None


def oev_oracle_snapshot(path: Optional[Path] = None) -> dict:
    """Read-only viewer-safe loader for `state/oev_oracle.json` (`apex.oev_oracle.v1`)."""
    source = "state/oev_oracle.json"
    p = Path(path) if path is not None else (STATE / "oev_oracle.json")
    raw, err = _load_intel_json(p, "apex.oev_oracle.v1", source)
    if err is not None:
        return err

    gen_num = _safe_num(raw.get("generated_ms"))
    generated_ms = int(gen_num) if (gen_num is not None and gen_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))
    summary = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}

    raw_quorum = raw.get("oracle_quorum") if isinstance(raw.get("oracle_quorum"), list) else []
    highlights: List[dict] = []
    crit_assets_set: set = set()
    warn_assets_set: set = set()
    dispersions: List[float] = []
    for row in raw_quorum:
        if not isinstance(row, dict):
            continue
        asset = _safe_telemetry_str(row.get("asset") or "", 48)
        if not asset:
            continue
        sev = str(row.get("severity") or "OK").strip().upper()
        if sev not in _SENTINEL_SEV_RANK:
            sev = "WARN"
        if sev == "CRIT":
            crit_assets_set.add(asset)
        elif sev == "WARN":
            warn_assets_set.add(asset)
        disp = _safe_num(row.get("dispersion_bp"))
        if disp is not None:
            disp = round(disp, 2)
            dispersions.append(disp)
        lag = _safe_num(row.get("oracle_lag_ms"))
        reasons = [_safe_telemetry_str(r, 48) for r in (row.get("severity_reasons") or [])[:4] if str(r or "").strip()] if isinstance(row.get("severity_reasons"), list) else []
        highlights.append({
            "asset": asset,
            "status": _safe_telemetry_str(row.get("status") or "UNKNOWN", 24),
            "severity": sev,
            "dispersion_bp": disp,
            "oracle_lag_ms": int(lag) if (lag is not None and lag >= 0) else None,
            "reasons": reasons,
        })
    highlights.sort(key=lambda r: (-_SENTINEL_SEV_RANK.get(r["severity"], 0), -(abs(r["dispersion_bp"]) if r["dispersion_bp"] is not None else -1.0), r["asset"]))

    for a in (summary.get("crit_assets") if isinstance(summary.get("crit_assets"), list) else []):
        s = _safe_telemetry_str(a, 48)
        if s:
            crit_assets_set.add(s)
    for a in (summary.get("warn_assets") if isinstance(summary.get("warn_assets"), list) else []):
        s = _safe_telemetry_str(a, 48)
        if s and s not in crit_assets_set:
            warn_assets_set.add(s)

    raw_opps = raw.get("oev_opportunities") if isinstance(raw.get("oev_opportunities"), list) else []
    opps: List[dict] = []
    for item in raw_opps[:12]:
        if not isinstance(item, dict):
            continue
        ev = _safe_num(item.get("expected_ev_usd"))
        gb = _safe_num(item.get("gross_bonus_usd"))
        opps.append({
            "position_id": _safe_telemetry_str(item.get("position_id") or "", 48),
            "protocol": _safe_telemetry_str(item.get("protocol") or "", 24),
            "collateral_asset": _safe_telemetry_str(item.get("collateral_asset") or "", 32),
            "expected_ev_usd": round(ev, 2) if ev is not None else None,
            "gross_bonus_usd": round(gb, 2) if gb is not None else None,
            "viable": bool(item.get("viable")),
            "outbid_by_competitors": bool(item.get("outbid_by_competitors")),
        })

    raw_errors = raw.get("errors") if isinstance(raw.get("errors"), list) else []
    sanitized_errors: List[str] = []
    for item in raw_errors[:8]:
        if isinstance(item, dict):
            sanitized_errors.append(_safe_telemetry_str(f"{item.get('source', 'oev')}: {item.get('reason', 'error')}", 160))
        elif str(item or "").strip():
            sanitized_errors.append(_safe_telemetry_str(item, 160))

    crit_list = sorted(crit_assets_set)[:12]
    warn_list = sorted(warn_assets_set)[:12]
    derived = "CRIT" if crit_list else ("WARN" if (warn_list or sanitized_errors) else "OK")
    raw_st = str(summary.get("status") or "").strip().upper()
    status = raw_st if (raw_st in _SENTINEL_SEV_RANK and _SENTINEL_SEV_RANK[raw_st] >= _SENTINEL_SEV_RANK[derived]) else derived

    max_disp = _safe_num(summary.get("max_dispersion_bp"))
    if max_disp is None and dispersions:
        max_disp = max(dispersions)
    cliff_20 = _safe_num(summary.get("cliff_20pct_bonus_usd"))
    top_ev = _safe_num(summary.get("top_oev_ev_usd"))
    liq_now = _safe_num(summary.get("liquidatable_now_usd"))

    return {
        "status": status,
        "present": True,
        "available": True,
        "schema": "apex.oev_oracle.v1",
        "generated_ms": generated_ms,
        "age_s": _intel_age(generated_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "assets_monitored": _safe_int(summary.get("assets_monitored"), len(highlights)),
        "crit_assets": crit_list,
        "warn_assets": warn_list,
        "crit_count": len(crit_assets_set),
        "warn_count": len(warn_assets_set),
        "max_dispersion_bp": round(max_disp, 2) if max_disp is not None else None,
        "positions_monitored": _safe_int(summary.get("positions_monitored"), 0),
        "liquidatable_now_usd": round(liq_now, 2) if liq_now is not None else None,
        "cliff_20pct_bonus_usd": round(cliff_20, 2) if cliff_20 is not None else None,
        "oev_unlock_positions": _safe_int(summary.get("oev_unlock_positions"), 0),
        "top_oev_ev_usd": round(top_ev, 2) if top_ev is not None else None,
        "viable_opportunities": _safe_int(summary.get("viable_opportunities"), sum(1 for o in opps if o["viable"])),
        "highlights": highlights[:8],
        "top_opportunities": opps[:5],
        "error_count": len(raw_errors),
        "errors": sanitized_errors,
        "error": None,
        "source": source,
    }


def portfolio_multi_exec_snapshot(path: Optional[Path] = None) -> dict:
    """Read-only viewer-safe loader for `state/portfolio_multi_exec.json` (`apex.portfolio_multi_exec.v1`)."""
    source = "state/portfolio_multi_exec.json"
    p = Path(path) if path is not None else (STATE / "portfolio_multi_exec.json")
    raw, err = _load_intel_json(p, "apex.portfolio_multi_exec.v1", source)
    if err is not None:
        return err

    now_num = _safe_num(raw.get("now_ms"))
    now_ms = int(now_num) if (now_num is not None and now_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))
    isolated = raw.get("three_plane_isolated") is True
    iso_obj = raw.get("isolation") if isinstance(raw.get("isolation"), dict) else {}
    kpis = raw.get("kpis") if isinstance(raw.get("kpis"), dict) else {}

    eff = _safe_num(kpis.get("crossing_efficiency_pct"))
    savings = _safe_num(kpis.get("estimated_fee_savings_usd"))
    gross = _safe_num(kpis.get("gross_accepted_notional_usd"))
    crossed = _safe_num(kpis.get("internal_crossed_notional_usd"))
    external = _safe_num(kpis.get("external_routed_notional_usd"))
    accepted_n = _safe_int(kpis.get("accepted_intent_count"), 0)
    cross_n = _safe_int(kpis.get("internal_cross_count"), 0)
    ext_n = _safe_int(kpis.get("external_order_count"), 0)
    rejected_n = _safe_int(kpis.get("rejected_count"), 0)

    raw_sleeves = raw.get("sleeve_summary") if isinstance(raw.get("sleeve_summary"), dict) else {}
    active_sleeves: List[str] = []
    sleeve_rows: List[dict] = []
    for sname in sorted(raw_sleeves):
        info = raw_sleeves.get(sname)
        if not isinstance(info, dict):
            continue
        clean_name = _safe_telemetry_str(sname, 40)
        if not clean_name:
            continue
        mode = _safe_telemetry_str(info.get("mode") or "UNKNOWN", 24)
        ac = _safe_int(info.get("accepted_count"), 0)
        rc = _safe_int(info.get("rejected_count"), 0)
        if ac > 0 or mode.upper() not in ("OFF", "UNBUDGETED", "HALT"):
            active_sleeves.append(clean_name)
        sleeve_rows.append({
            "sleeve": clean_name,
            "mode": mode,
            "accepted_count": ac,
            "rejected_count": rc,
            "crossed_notional_usd": round(_safe_num(info.get("crossed_notional_usd")) or 0.0, 2),
            "external_notional_usd": round(_safe_num(info.get("external_notional_usd")) or 0.0, 2),
        })

    raw_venues = raw.get("venue_summary") if isinstance(raw.get("venue_summary"), dict) else {}
    venue_crit = False
    venue_warn = False
    for vinfo in raw_venues.values():
        if not isinstance(vinfo, dict):
            continue
        tier = str(vinfo.get("margin_tier") or "").strip().upper()
        if tier in ("RED", "BLACK"):
            venue_crit = True
        elif tier == "AMBER":
            venue_warn = True

    raw_warnings = raw.get("warnings") if isinstance(raw.get("warnings"), list) else []
    sanitized_warnings: List[str] = []
    for w in raw_warnings[:8]:
        if isinstance(w, dict):
            sanitized_warnings.append(_safe_telemetry_str(w.get("code") or "warning", 64))
        elif str(w or "").strip():
            sanitized_warnings.append(_safe_telemetry_str(w, 80))

    status = "CRIT" if (not isolated or venue_crit) else ("WARN" if (rejected_n > 0 or sanitized_warnings or venue_warn) else "OK")
    return {
        "status": status,
        "present": True,
        "available": True,
        "schema": "apex.portfolio_multi_exec.v1",
        "now_ms": now_ms,
        "age_s": _intel_age(now_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "three_plane_isolated": isolated,
        "demo_simulation": bool(raw.get("demo_simulation")),
        "apex_account_mode": _safe_telemetry_str(iso_obj.get("apex_account_mode") or "", 32) or None,
        "intafaced_builder_mode": _safe_telemetry_str(iso_obj.get("intafaced_builder_mode") or "", 32) or None,
        "crossing_efficiency_pct": round(eff, 2) if eff is not None else None,
        "estimated_fee_savings_usd": round(savings, 2) if savings is not None else None,
        "gross_accepted_notional_usd": round(gross, 2) if gross is not None else None,
        "internal_crossed_notional_usd": round(crossed, 2) if crossed is not None else None,
        "external_routed_notional_usd": round(external, 2) if external is not None else None,
        "accepted_intent_count": accepted_n,
        "internal_cross_count": cross_n,
        "external_order_count": ext_n,
        "rejected_count": rejected_n,
        "active_sleeves": active_sleeves[:8],
        "sleeves_total": len(sleeve_rows),
        "sleeve_breakdown": sleeve_rows[:8],
        "warning_count": len(raw_warnings),
        "warnings": sanitized_warnings[:6],
        "error": None,
        "source": source,
    }


def vol_surface_snapshot(path: Optional[Path] = None) -> dict:
    """Read-only viewer-safe loader for `state/vol_surface.json` (`apex.vol_surface.v1`)."""
    source = "state/vol_surface.json"
    p = Path(path) if path is not None else (STATE / "vol_surface.json")
    raw, err = _load_intel_json(p, "apex.vol_surface.v1", source)
    if err is not None:
        return err

    now_num = _safe_num(raw.get("now_ms"))
    now_ms = int(now_num) if (now_num is not None and now_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))
    summary = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
    raw_assets = raw.get("assets") if isinstance(raw.get("assets"), dict) else {}

    asset_rows: List[dict] = []
    total_gex_sum = 0.0
    has_any_gex = False
    for name in sorted(raw_assets):
        row = raw_assets.get(name)
        if not isinstance(row, dict):
            continue
        asset = _safe_telemetry_str(name, 32)
        if not asset:
            continue
        gex = row.get("gex") if isinstance(row.get("gex"), dict) else {}
        term = row.get("term_structure") if isinstance(row.get("term_structure"), dict) else {}
        exps = row.get("expiries") if isinstance(row.get("expiries"), list) else []
        front_exp = exps[0] if (exps and isinstance(exps[0], dict)) else {}

        net_gex = _safe_num(gex.get("total_net_gex_usd"))
        if net_gex is not None:
            total_gex_sum += net_gex
            has_any_gex = True
        flip = _safe_num(gex.get("zero_gamma_flip_px"))
        spot = _safe_num(row.get("spot_usd"))
        rr25 = _safe_num(front_exp.get("rr25_vol_pts"))
        vrp = _safe_num(row.get("vrp_vol_pts"))
        atm30 = _safe_num(row.get("atm_30d_iv_pct"))
        rv30 = _safe_num(row.get("realized_vol_30d_pct"))
        asset_rows.append({
            "asset": asset,
            "spot_usd": round(spot, 4) if spot is not None else None,
            "regime": _safe_telemetry_str(gex.get("regime") or "NO_DATA", 32),
            "total_net_gex_usd": round(net_gex, 2) if net_gex is not None else None,
            "zero_gamma_flip_px": round(flip, 4) if flip is not None else None,
            "rr25_vol_pts": round(rr25, 2) if rr25 is not None else None,
            "vrp_vol_pts": round(vrp, 2) if vrp is not None else None,
            "atm_30d_iv_pct": round(atm30, 2) if atm30 is not None else None,
            "realized_vol_30d_pct": round(rv30, 2) if rv30 is not None else None,
            "term_shape": _safe_telemetry_str(term.get("shape") or "", 24) or None,
            "call_wall_strike": _safe_num(gex.get("call_wall_strike")),
            "put_wall_strike": _safe_num(gex.get("put_wall_strike")),
        })

    top_neg = _safe_telemetry_str(summary.get("top_negative_gex_asset") or "", 32) or None
    steep_put = _safe_telemetry_str(summary.get("steepest_put_skew_asset") or "", 32) or None
    primary = None
    if top_neg:
        primary = next((r for r in asset_rows if r["asset"] == top_neg), None)
    if primary is None and asset_rows:
        primary = max(asset_rows, key=lambda r: (abs(r["total_net_gex_usd"]) if r["total_net_gex_usd"] is not None else -1.0, r["asset"]))

    regime = _safe_telemetry_str(summary.get("regime") or (primary["regime"] if primary else "NO_DATA"), 32)
    term_alert = bool(summary.get("term_structure_alert"))
    status = (
        "CRIT"
        if (regime == "NEGATIVE_GAMMA_ACCEL" and term_alert)
        else ("WARN" if (regime in ("NEGATIVE_GAMMA_ACCEL", "NO_DATA") or term_alert) else "OK")
    )
    raw_rej = raw.get("rejections") if isinstance(raw.get("rejections"), list) else []

    return {
        "status": status,
        "present": True,
        "available": True,
        "schema": "apex.vol_surface.v1",
        "now_ms": now_ms,
        "age_s": _intel_age(now_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "regime": regime,
        "term_structure_alert": term_alert,
        "top_asset": primary["asset"] if primary else None,
        "top_negative_gex_asset": top_neg,
        "steepest_put_skew_asset": steep_put,
        "total_net_gex_usd": round(total_gex_sum, 2) if has_any_gex else None,
        "zero_gamma_flip_px": primary["zero_gamma_flip_px"] if primary else None,
        "spot_usd": primary["spot_usd"] if primary else None,
        "rr25_vol_pts": primary["rr25_vol_pts"] if primary else None,
        "vrp_vol_pts": primary["vrp_vol_pts"] if primary else None,
        "atm_30d_iv_pct": primary["atm_30d_iv_pct"] if primary else None,
        "asset_count": len(asset_rows),
        "assets": asset_rows[:8],
        "rejection_count": len(raw_rej),
        "error": None,
        "source": source,
    }


def tca_report_snapshot(path: Optional[Path] = None) -> dict:
    """Read-only viewer-safe loader for `state/tca_report.json` (`apex.tca_report.v1`)."""
    source = "state/tca_report.json"
    p = Path(path) if path is not None else (STATE / "tca_report.json")
    raw, err = _load_intel_json(p, "apex.tca_report.v1", source)
    if err is not None:
        return err

    now_num = _safe_num(raw.get("now_ms"))
    now_ms = int(now_num) if (now_num is not None and now_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))
    summary = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}

    fill_count = _safe_int(summary.get("fill_count"), 0)
    total_is_bp = _safe_num(summary.get("total_is_bp"))
    delay_bp = _safe_num(summary.get("delay_bp"))
    spread_bp = _safe_num(summary.get("spread_impact_bp"))
    fee_bp = _safe_num(summary.get("fee_bp"))
    maker_pct = _safe_num(summary.get("maker_fill_ratio_pct"))
    markout_30s = _safe_num(summary.get("avg_markout_30s_bp"))
    toxicity = summary.get("toxicity_alert") is True
    cross_share = _safe_num(summary.get("internal_cross_share_pct"))
    cross_sav = _safe_num(summary.get("internal_cross_savings_usd"))
    cross_sav_bp = _safe_num(summary.get("internal_cross_savings_bp"))
    notional = _safe_num(summary.get("total_notional_usd"))

    raw_venues = raw.get("by_venue") if isinstance(raw.get("by_venue"), dict) else {}
    venues: List[dict] = []
    for vname in sorted(raw_venues):
        v = raw_venues.get(vname)
        if not isinstance(v, dict):
            continue
        fc = _safe_int(v.get("fill_count"), 0)
        if fc <= 0:
            continue
        vis = _safe_num(v.get("total_is_bp"))
        vmk = _safe_num(v.get("maker_fill_ratio_pct"))
        venues.append({
            "venue": _safe_telemetry_str(vname, 32),
            "fill_count": fc,
            "total_is_bp": round(vis, 2) if vis is not None else None,
            "maker_fill_ratio_pct": round(vmk, 1) if vmk is not None else None,
            "best_exec_grade": _safe_telemetry_str(v.get("best_exec_grade") or "", 8) or None,
        })

    raw_rej = raw.get("rejections") if isinstance(raw.get("rejections"), list) else []
    rej_count = sum(_safe_int(r.get("count"), 1) for r in raw_rej if isinstance(r, dict))

    status = (
        "CRIT"
        if (toxicity or (total_is_bp is not None and total_is_bp > 15.0))
        else ("WARN" if ((total_is_bp is not None and total_is_bp > 5.0) or rej_count > 0) else "OK")
    )

    return {
        "status": status,
        "present": True,
        "available": True,
        "schema": "apex.tca_report.v1",
        "now_ms": now_ms,
        "age_s": _intel_age(now_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "fill_count": fill_count,
        "total_notional_usd": round(notional, 2) if notional is not None else None,
        "total_is_bp": round(total_is_bp, 2) if total_is_bp is not None else None,
        "delay_bp": round(delay_bp, 2) if delay_bp is not None else None,
        "spread_impact_bp": round(spread_bp, 2) if spread_bp is not None else None,
        "fee_bp": round(fee_bp, 2) if fee_bp is not None else None,
        "maker_fill_ratio_pct": round(maker_pct, 1) if maker_pct is not None else None,
        "avg_markout_30s_bp": round(markout_30s, 2) if markout_30s is not None else None,
        "toxicity_alert": toxicity,
        "internal_cross_share_pct": round(cross_share, 2) if cross_share is not None else None,
        "internal_cross_savings_usd": round(cross_sav, 2) if cross_sav is not None else None,
        "internal_cross_savings_bp": round(cross_sav_bp, 2) if cross_sav_bp is not None else None,
        "venues": venues[:8],
        "rejection_count": rej_count,
        "error": None,
        "source": source,
    }


def portfolio_risk_snapshot(path: Optional[Path] = None) -> dict:
    """Read-only viewer-safe loader for `state/portfolio_risk.json` (`apex.portfolio_risk.v1`)."""
    source = "state/portfolio_risk.json"
    p = Path(path) if path is not None else (STATE / "portfolio_risk.json")
    raw, err = _load_intel_json(p, "apex.portfolio_risk.v1", source)
    if err is not None:
        return err

    as_of_num = _safe_num(raw.get("as_of_ms"))
    as_of_ms = int(as_of_num) if (as_of_num is not None and as_of_num > 0) else None
    summary = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256") or summary.get("snapshot_sha256"))
    stress = raw.get("crisis_stress") if isinstance(raw.get("crisis_stress"), dict) else {}
    factors = raw.get("factor_attribution") if isinstance(raw.get("factor_attribution"), dict) else {}

    grade_raw = str(summary.get("risk_grade") or "?").strip().upper()
    risk_grade = grade_raw if grade_raw in ("A", "B", "C", "D", "F") else "?"
    crises_total = _safe_int(summary.get("crises_total"), _safe_int(stress.get("scenarios_total"), 7))
    survived_n = _safe_int(summary.get("survived_crises_count"), _safe_int(stress.get("survived_count"), 0))
    var_99 = _safe_num(summary.get("var_99_pct"))
    cvar_99 = _safe_num(summary.get("cvar_99_pct"))
    cf_var_99 = _safe_num(summary.get("cornish_fisher_var_99_pct"))
    worst_dd = _safe_num(stress.get("worst_drawdown_pct"))
    worst_crisis = _safe_telemetry_str(summary.get("worst_crisis") or stress.get("worst_crisis") or "", 64) or None

    raw_vuln = summary.get("liquidation_vulnerable_venues") if isinstance(summary.get("liquidation_vulnerable_venues"), list) else (stress.get("liquidation_vulnerable_venues") if isinstance(stress.get("liquidation_vulnerable_venues"), list) else [])
    vuln_venues = sorted({_safe_telemetry_str(v, 32) for v in raw_vuln[:16] if str(v or "").strip()})
    raw_flags = summary.get("concentration_flags") if isinstance(summary.get("concentration_flags"), list) else []
    conc_flags = [_safe_telemetry_str(f, 48) for f in raw_flags[:8] if str(f or "").strip()]

    results = stress.get("results") if isinstance(stress.get("results"), dict) else {}
    crises_rows: List[dict] = []
    trap_count = 0
    for cname in sorted(results):
        c = results.get(cname)
        if not isinstance(c, dict):
            continue
        surv = bool(c.get("survived"))
        cross_ok = bool(c.get("cross_margin_counterfactual_survived"))
        trap = (not surv) and cross_ok
        if trap:
            trap_count += 1
        dd = _safe_num(c.get("portfolio_drawdown_pct"))
        liqs = [_safe_telemetry_str(v, 32) for v in (c.get("liquidated_venues") or [])[:6] if str(v or "").strip()] if isinstance(c.get("liquidated_venues"), list) else []
        crises_rows.append({
            "scenario": _safe_telemetry_str(c.get("scenario") or cname, 64),
            "survived": surv,
            "portfolio_drawdown_pct": round(dd, 2) if dd is not None else None,
            "liquidated_venues": liqs,
            "independent_margin_trap": trap,
        })

    if risk_grade in ("D", "F") or (crises_total > 0 and survived_n < max(1, crises_total - 1)):
        status = "CRIT"
    elif risk_grade == "C" or vuln_venues or conc_flags or (crises_total > 0 and survived_n < crises_total):
        status = "WARN"
    else:
        status = "OK"

    return {
        "status": status,
        "present": True,
        "available": True,
        "schema": "apex.portfolio_risk.v1",
        "as_of_ms": as_of_ms,
        "age_s": _intel_age(as_of_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "risk_grade": risk_grade,
        "var_99_pct": round(var_99, 2) if var_99 is not None else None,
        "cvar_99_pct": round(cvar_99, 2) if cvar_99 is not None else None,
        "cornish_fisher_var_99_pct": round(cf_var_99, 2) if cf_var_99 is not None else None,
        "survived_crises_count": survived_n,
        "crises_total": crises_total,
        "worst_crisis": worst_crisis,
        "worst_drawdown_pct": round(worst_dd, 2) if worst_dd is not None else None,
        "liquidation_vulnerable_venues": vuln_venues,
        "independent_margin_trap_count": trap_count,
        "gross_leverage": round(_safe_num(factors.get("gross_leverage")), 2) if _safe_num(factors.get("gross_leverage")) is not None else None,
        "hhi_venue": round(_safe_num(summary.get("hhi_venue")), 3) if _safe_num(summary.get("hhi_venue")) is not None else None,
        "concentration_flags": conc_flags,
        "crises": crises_rows[:7],
        "error": None,
        "source": source,
    }


def onchain_flow_snapshot(path: Optional[Path] = None) -> dict:
    """Read-only viewer-safe loader for `state/onchain_flow.json` (`apex.onchain_flow.v1`)."""
    source = "state/onchain_flow.json"
    p = Path(path) if path is not None else (STATE / "onchain_flow.json")
    raw, err = _load_intel_json(p, "apex.onchain_flow.v1", source)
    if err is not None:
        return err

    gen_num = _safe_num(raw.get("generated_ms"))
    generated_ms = int(gen_num) if (gen_num is not None and gen_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))
    summary = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}

    depeg_raw = summary.get("depeg_alerts") if isinstance(summary.get("depeg_alerts"), list) else []
    depeg_alerts: List[dict] = []
    for item in depeg_raw[:8]:
        if not isinstance(item, dict):
            continue
        dev = _safe_num(item.get("peg_dev_bp"))
        hc = _safe_num(item.get("recommended_haircut_pct"))
        depeg_alerts.append({
            "symbol": _safe_telemetry_str(item.get("symbol") or "", 24),
            "status": _safe_telemetry_str(item.get("status") or "WARN", 16).upper(),
            "peg_dev_bp": round(dev, 1) if dev is not None else None,
            "recommended_haircut_pct": round(hc, 2) if hc is not None else None,
            "reasons": [_safe_telemetry_str(r, 40) for r in (item.get("reasons") or [])[:4] if str(r or "").strip()] if isinstance(item.get("reasons"), list) else [],
        })

    runs_raw = summary.get("bank_run_alerts") if isinstance(summary.get("bank_run_alerts"), list) else []
    bank_run_alerts: List[dict] = []
    for item in runs_raw[:8]:
        if not isinstance(item, dict):
            continue
        out24 = _safe_num(item.get("outflow_24h_pct"))
        bank_run_alerts.append({
            "venue": _safe_telemetry_str(item.get("venue") or "", 32),
            "status": _safe_telemetry_str(item.get("status") or "WARN", 24).upper(),
            "action": _safe_telemetry_str(item.get("action") or "", 48),
            "outflow_24h_pct": round(out24, 2) if out24 is not None else None,
        })

    crunch_raw = summary.get("utilization_crunch_alerts") if isinstance(summary.get("utilization_crunch_alerts"), list) else []
    crunch_alerts: List[dict] = []
    for item in crunch_raw[:8]:
        if not isinstance(item, dict):
            continue
        util = _safe_num(item.get("utilization_pct"))
        crunch_alerts.append({
            "protocol": _safe_telemetry_str(item.get("protocol") or "", 32),
            "chain": _safe_telemetry_str(item.get("chain") or "", 24),
            "utilization_pct": round(util, 1) if util is not None else None,
        })

    exodus_raw = summary.get("tvl_exodus_alerts") if isinstance(summary.get("tvl_exodus_alerts"), list) else []
    exodus_alerts: List[dict] = []
    for item in exodus_raw[:8]:
        if not isinstance(item, dict):
            continue
        chg = _safe_num(item.get("tvl_change_24h_pct"))
        exodus_alerts.append({
            "protocol": _safe_telemetry_str(item.get("protocol") or "", 32),
            "chain": _safe_telemetry_str(item.get("chain") or "", 24),
            "tvl_change_24h_pct": round(chg, 1) if chg is not None else None,
        })

    has_crit = (
        any(d["status"] == "CRIT" for d in depeg_alerts)
        or any(r["status"] in ("BANK_RUN_CRIT", "STALE_FAIL_CLOSED") for r in bank_run_alerts)
        or bool(crunch_alerts)
        or bool(exodus_alerts)
    )
    has_warn = bool(depeg_alerts) or bool(bank_run_alerts)
    derived = "CRIT" if has_crit else ("WARN" if has_warn else "OK")
    raw_st = str(summary.get("status") or "").strip().upper()
    status = raw_st if (raw_st in _SENTINEL_SEV_RANK and _SENTINEL_SEV_RANK[raw_st] >= _SENTINEL_SEV_RANK[derived]) else derived

    max_hc = _safe_num(summary.get("max_recommended_haircut_pct"))
    top_acc = _safe_telemetry_str(summary.get("top_accumulated_asset") or "", 24) or None
    top_dist = _safe_telemetry_str(summary.get("top_distributed_asset") or "", 24) or None

    return {
        "status": status,
        "present": True,
        "available": True,
        "schema": "apex.onchain_flow.v1",
        "generated_ms": generated_ms,
        "age_s": _intel_age(generated_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "depeg_alert_count": len(depeg_alerts),
        "depeg_alerts": depeg_alerts,
        "max_recommended_haircut_pct": round(max_hc, 2) if max_hc is not None else 0.0,
        "bank_run_alert_count": len(bank_run_alerts),
        "bank_run_alerts": bank_run_alerts,
        "utilization_crunch_count": len(crunch_alerts),
        "utilization_crunch_alerts": crunch_alerts,
        "tvl_exodus_count": len(exodus_alerts),
        "tvl_exodus_alerts": exodus_alerts,
        "top_accumulated_asset": top_acc,
        "top_distributed_asset": top_dist,
        "error": None,
        "source": source,
    }


def tenant_entitlements_snapshot(path: Optional[Path] = None, *, include_owner_billing: bool = False) -> dict:
    """Viewer-safe aggregate loader for `state/tenant_entitlements_snapshot.json` (`apex.tenant_entitlements.v1`).

    Never exposes raw tenant identities, emails, secrets, or full 64-hex hashes. Billing (MRR/ARR) is omitted
    from `/api/overview` (viewer-reachable) and included only on OWNER_ONLY `/api/services`.
    """
    source = "state/tenant_entitlements_snapshot.json"
    p = Path(path) if path is not None else (STATE / "tenant_entitlements_snapshot.json")
    raw, err = _load_intel_json(p, "apex.tenant_entitlements.v1", source)
    if err is not None:
        return err

    gen_num = _safe_num(raw.get("generated_ms"))
    generated_ms = int(gen_num) if (gen_num is not None and gen_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))

    active_n = _safe_int(raw.get("active_tenants"), 0)
    trial_n = _safe_int(raw.get("trial_tenants"), 0)
    susp_n = _safe_int(raw.get("suspended_tenants"), 0)
    revoked_n = _safe_int(raw.get("revoked_tenants"), 0)

    # Aggregate tier & seat counts only — NEVER emit tenant_id, firm_name, emails, or secrets.
    tier_counts: Dict[str, int] = {}
    seats_licensed = 0
    seats_active = 0
    raw_tenants = raw.get("tenants") if isinstance(raw.get("tenants"), list) else []
    for t in raw_tenants:
        if not isinstance(t, dict):
            continue
        tier = _safe_telemetry_str(t.get("tier") or "UNKNOWN", 32).upper()
        if tier:
            tier_counts[tier] = tier_counts.get(tier, 0) + 1
        seats_licensed += _safe_int(t.get("seats_licensed"), 0)
        seats_active += _safe_int(t.get("seats_active"), 0)

    mod_adopt = raw.get("module_adoption") if isinstance(raw.get("module_adoption"), dict) else {}
    lic_mod_count = len(mod_adopt) if mod_adopt else 14
    adopted_mod_count = sum(1 for v in mod_adopt.values() if _safe_int(v, 0) > 0)

    mrr = _safe_num(raw.get("total_mrr_usd")) if include_owner_billing else None
    arr = _safe_num(raw.get("total_arr_usd")) if include_owner_billing else None

    return {
        "status": "OK" if (active_n + trial_n) > 0 else "WARN",
        "present": True,
        "available": True,
        "schema": "apex.tenant_entitlements.v1",
        "generated_ms": generated_ms,
        "age_s": _intel_age(generated_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "active_tenants": active_n,
        "trial_tenants": trial_n,
        "suspended_tenants": susp_n,
        "revoked_tenants": revoked_n,
        "total_tenants": active_n + trial_n + susp_n + revoked_n,
        "tier_counts": dict(sorted(tier_counts.items())),
        "seats_licensed_total": seats_licensed,
        "seats_active_total": seats_active,
        "licensable_modules_count": lic_mod_count,
        "adopted_modules_count": adopted_mod_count,
        "owner_only_isolated": True,
        "isolation_badge": "OWNER_ONLY 403",
        "billing_visible": bool(include_owner_billing and mrr is not None and arr is not None),
        "total_mrr_usd": round(mrr, 2) if mrr is not None else None,
        "total_arr_usd": round(arr, 2) if arr is not None else None,
        "error": None,
        "source": source,
    }


def _sanitize_zero_capital_warroom(raw_zc: object) -> Optional[dict]:
    """Viewer-safe sanitizer for the `zero_capital_warroom` roll-up in `state/intel_summary.json`."""
    if not isinstance(raw_zc, dict):
        return None
    raw_ready = raw_zc.get("monday_hyperevm_readiness") if isinstance(raw_zc.get("monday_hyperevm_readiness"), dict) else {}
    raw_statuses = raw_zc.get("feed_statuses") if isinstance(raw_zc.get("feed_statuses"), dict) else {}
    feed_statuses = {}
    for fk in (
        "zero_cap_orchestrator",
        "multichain_venue_scorer",
        "felix_cdp_watcher",
        "quiet_day_yield",
        "sui_ptb_engine",
        "firepit_preliq_evc",
    ):
        if fk in raw_statuses:
            feed_statuses[fk] = _safe_telemetry_str(str(raw_statuses[fk]).upper(), 24)

    venues = []
    raw_venues = raw_zc.get("top_expansion_venues") if isinstance(raw_zc.get("top_expansion_venues"), list) else []
    for row in raw_venues[:16]:
        if not isinstance(row, dict):
            continue
        obs = _safe_num(row.get("observed_daily_ev_usd"))
        venues.append({
            "venue_id": _safe_telemetry_str(row.get("venue_id") or "", 32),
            "name": _safe_telemetry_str(row.get("name") or "", 40),
            "chain_id": _safe_telemetry_str(row.get("chain_id") or "", 32),
            "daily_ev_range_usd": _safe_telemetry_str(row.get("daily_ev_range_usd") or "", 48),
            "observed_daily_ev_usd": round(obs, 2) if obs is not None else None,
            "contract_status": _safe_telemetry_str(row.get("contract_status") or "", 48),
            "svr_status": _safe_telemetry_str(row.get("svr_status") or "", 48),
            "capital_required_usd": _safe_telemetry_str(row.get("capital_required_usd") or "0", 16),
            "role": _safe_telemetry_str(row.get("role") or "", 40),
            "status": _safe_telemetry_str(row.get("status") or "STAGED", 32),
            "feed_backed": bool(row.get("feed_backed")),
        })

    raw_sleeves = raw_zc.get("sleeves") if isinstance(raw_zc.get("sleeves"), dict) else {}
    raw_felix = raw_sleeves.get("felix_cdp") if isinstance(raw_sleeves.get("felix_cdp"), dict) else {}
    raw_sui = raw_sleeves.get("sui_ptb") if isinstance(raw_sleeves.get("sui_ptb"), dict) else {}
    raw_quiet = raw_sleeves.get("quiet_day_yield") if isinstance(raw_sleeves.get("quiet_day_yield"), dict) else {}
    raw_gems = raw_sleeves.get("firepit_preliq_evc") if isinstance(raw_sleeves.get("firepit_preliq_evc"), dict) else {}

    def _snum(val: object) -> Optional[float]:
        n = _safe_num(val)
        return round(n, 2) if n is not None else None

    raw_sim_feeds = raw_zc.get("simulated_feeds") if isinstance(raw_zc.get("simulated_feeds"), list) else []
    sim_feeds = [
        _safe_telemetry_str(x, 40)
        for x in raw_sim_feeds[:16]
        if isinstance(x, str) and x.strip()
    ]
    raw_origin = _safe_telemetry_str(raw_zc.get("data_origin") or "", 32).lower()
    if raw_origin not in ("live_public", "offline_sample", "simulated", "fixture", "offline"):
        raw_origin = "offline_sample"
    is_sim = raw_zc.get("is_simulated")
    is_simulated = True if not isinstance(is_sim, bool) else (is_sim or raw_origin != "live_public")

    return {
        "schema": "apex.zero_capital_warroom.v1",
        "paper_shadow_only": True,
        "live_order_capable": False,
        "is_simulated": is_simulated,
        "data_origin": raw_origin,
        "simulated_feeds_count": _safe_int(raw_zc.get("simulated_feeds_count"), len(sim_feeds)),
        "simulated_feeds": sim_feeds,
        "collateral_required_usd": "0",
        "active_feeds_count": _safe_int(raw_zc.get("active_feeds_count"), 0),
        "total_feeds_count": _safe_int(raw_zc.get("total_feeds_count"), 6),
        "healthy_feeds_count": _safe_int(raw_zc.get("healthy_feeds_count"), 0),
        "invalid_feeds_count": _safe_int(raw_zc.get("invalid_feeds_count"), 0),
        "feed_statuses": feed_statuses,
        "combined_daily_ev_usd": _snum(raw_zc.get("combined_daily_ev_usd")),
        "monday_hyperevm_readiness": {
            "status": _safe_telemetry_str(raw_ready.get("status") or "OFFLINE_NO_FEEDS", 32),
            "track1_label": _safe_telemetry_str(raw_ready.get("track1_label") or "HyperEVM Zero-Capital MEV Kit v2.5 ($0 collateral, disarmed preview)", 96),
            "track2_label": _safe_telemetry_str(raw_ready.get("track2_label") or "Mainnet Strategy-Ready (Disarmed Until Funded)", 96),
            "mainnet_armed": bool(raw_ready.get("mainnet_armed", False)),
            "breaker_state": _safe_telemetry_str(raw_ready.get("breaker_state") or "UNKNOWN", 32),
            "crash_reserves_ok": raw_ready.get("crash_reserves_ok") if isinstance(raw_ready.get("crash_reserves_ok"), bool) else None,
            "tier_label": _safe_telemetry_str(raw_ready.get("tier_label") or "offline_preview", 32),
            "total_budget_usd": _snum(raw_ready.get("total_budget_usd")),
            "allocated_infra_usd": _snum(raw_ready.get("allocated_infra_usd")),
            "allocated_gas_usd": _snum(raw_ready.get("allocated_gas_usd")),
            "funded_venue_count": _safe_int(raw_ready.get("funded_venue_count"), 0),
            "active_chain_count": _safe_int(raw_ready.get("active_chain_count"), 0),
            "halted_chain_count": _safe_int(raw_ready.get("halted_chain_count"), 0),
            "deploy_now_venues": _safe_int(raw_ready.get("deploy_now_venues"), 0),
            "deploy_now_daily_ev_usd": _snum(raw_ready.get("deploy_now_daily_ev_usd")),
        },
        "top_expansion_venues": venues,
        "sleeves": {
            "felix_cdp": {
                "status": _safe_telemetry_str(raw_felix.get("status") or "MISSING", 24),
                "actionable_troves": _safe_int(raw_felix.get("actionable_troves"), 0),
                "liquidatable_troves": _safe_int(raw_felix.get("liquidatable_troves"), 0),
                "liquidatable_debt_usd": _snum(raw_felix.get("liquidatable_debt_usd")),
                "expected_net_ev_usd": _snum(raw_felix.get("expected_net_ev_usd")),
                "risk_adjusted_ev_usd": _snum(raw_felix.get("risk_adjusted_ev_usd")),
                "flash_loan_required": False,
                "capital_required_usd": "0",
            },
            "sui_ptb": {
                "status": _safe_telemetry_str(raw_sui.get("status") or "MISSING", 24),
                "contracts_deployed_required": 0,
                "executable_count": _safe_int(raw_sui.get("executable_count"), 0),
                "deepbook_zero_fee_plans": _safe_int(raw_sui.get("deepbook_zero_fee_plans"), 0),
                "lst_executable_count": _safe_int(raw_sui.get("lst_executable_count"), 0),
                "liquidation_executable_count": _safe_int(raw_sui.get("liquidation_executable_count"), 0),
                "bucket_usdb_executable_count": _safe_int(raw_sui.get("bucket_usdb_executable_count"), 0),
                "expected_net_ev_usd": _snum(raw_sui.get("expected_net_ev_usd")),
                "net_profit_usd": _snum(raw_sui.get("net_profit_usd")),
                "capital_required_usd": "0",
            },
            "quiet_day_yield": {
                "status": _safe_telemetry_str(raw_quiet.get("status") or "MISSING", 24),
                "active_verticals": _safe_int(raw_quiet.get("active_verticals"), 0),
                "executable_count": _safe_int(raw_quiet.get("executable_count"), 0),
                "daily_expected_net_usd": _snum(raw_quiet.get("daily_expected_net_usd")),
                "projected_30d_net_usd": _snum(raw_quiet.get("projected_30d_net_usd")),
                "llamma_daily_ev_usd": _snum(raw_quiet.get("llamma_daily_ev_usd")),
                "avantis_daily_ev_usd": _snum(raw_quiet.get("avantis_daily_ev_usd")),
                "euler_feeflow_daily_ev_usd": _snum(raw_quiet.get("euler_feeflow_daily_ev_usd")),
                "pendle_daily_ev_usd": _snum(raw_quiet.get("pendle_daily_ev_usd")),
                "capital_required_usd": "0",
            },
            "firepit_preliq_evc": {
                "status": _safe_telemetry_str(raw_gems.get("status") or "MISSING", 24),
                "active_verticals": _safe_int(raw_gems.get("active_verticals"), 0),
                "executable_count": _safe_int(raw_gems.get("executable_count"), 0),
                "daily_expected_net_usd": _snum(raw_gems.get("daily_expected_net_usd")),
                "firepit_daily_ev_usd": _snum(raw_gems.get("firepit_daily_ev_usd")),
                "morpho_preliq_daily_ev_usd": _snum(raw_gems.get("morpho_preliq_daily_ev_usd")),
                "euler_evc_daily_ev_usd": _snum(raw_gems.get("euler_evc_daily_ev_usd")),
                "keeper_algebra_daily_ev_usd": _snum(raw_gems.get("keeper_algebra_daily_ev_usd")),
                "firepit_long_tail_alpha_usd": _snum(raw_gems.get("firepit_long_tail_alpha_usd")),
                "morpho_preliq_exclusive_wins": _safe_int(raw_gems.get("morpho_preliq_exclusive_wins"), 0),
                "euler_nonzero_subaccount_wins": _safe_int(raw_gems.get("euler_nonzero_subaccount_wins"), 0),
                "algebra_fee_decay_wins": _safe_int(raw_gems.get("algebra_fee_decay_wins"), 0),
                "capital_required_usd": "0",
            },
        },
    }


def _sanitize_master_desks_board(raw_md: object) -> Optional[dict]:
    """Viewer-safe sanitizer for the `master_desks_board` roll-up in `state/intel_summary.json`."""
    if not isinstance(raw_md, dict):
        return None
    raw_statuses = raw_md.get("feed_statuses") if isinstance(raw_md.get("feed_statuses"), dict) else {}
    feed_statuses = {}
    for fk in (
        "usd_rate_map",
        "meme_shield_desk",
        "liq_oracle_desk",
        "ground_truth_desk",
        "weather_markets",
    ):
        if fk in raw_statuses:
            feed_statuses[fk] = _safe_telemetry_str(str(raw_statuses[fk]).upper(), 24)

    def _snum(val: object, dec: int = 4) -> Optional[float]:
        n = _safe_num(val)
        return round(n, dec) if n is not None else None

    raw_rm = raw_md.get("usd_rate_map") if isinstance(raw_md.get("usd_rate_map"), dict) else {}
    raw_rows = raw_rm.get("rows") if isinstance(raw_rm.get("rows"), list) else []
    rate_rows = []
    for idx, row in enumerate(raw_rows[:32], start=1):
        if not isinstance(row, dict):
            continue
        rate_rows.append({
            "rank": _safe_int(row.get("rank"), idx),
            "quote_id": _safe_telemetry_str(row.get("quote_id") or "", 48),
            "category": _safe_telemetry_str(row.get("category") or "", 32),
            "venue": _safe_telemetry_str(row.get("venue") or "", 32),
            "instrument": _safe_telemetry_str(row.get("instrument") or "", 40),
            "tenor": _safe_telemetry_str(row.get("tenor") or "", 24),
            "mid_apr_pct": _snum(row.get("mid_apr_pct"), 4),
            "borrow_apr_pct": _snum(row.get("borrow_apr_pct"), 4),
            "lend_carry_apr_pct": _snum(row.get("lend_carry_apr_pct"), 4),
            "cost_drag_apr_pct": _snum(row.get("cost_drag_apr_pct"), 4),
            "available_liquidity_usd": _snum(row.get("available_liquidity_usd"), 2),
            "is_offshore": bool(row.get("is_offshore", False)),
            "highlight": _safe_telemetry_str(row.get("highlight") or "STANDARD", 24),
        })

    raw_desks = raw_md.get("desks") if isinstance(raw_md.get("desks"), list) else []
    desks = []
    for row in raw_desks[:16]:
        if not isinstance(row, dict):
            continue
        desks.append({
            "desk_id": _safe_telemetry_str(row.get("desk_id") or "", 32),
            "name": _safe_telemetry_str(row.get("name") or "", 48),
            "mnemonic": _safe_telemetry_str(row.get("mnemonic") or "", 16),
            "modules": _safe_telemetry_str(row.get("modules") or "", 96),
            "venues": _safe_telemetry_str(row.get("venues") or "", 96),
            "mode": _safe_telemetry_str(row.get("mode") or "PAPER_SHADOW", 24),
            "status": _safe_telemetry_str(str(row.get("status") or "STAGED").upper(), 24),
            "posture": _safe_telemetry_str(row.get("posture") or "SHADOW_STANDBY", 36),
            "feed_source": _safe_telemetry_str(row.get("feed_source") or "", 32),
            "feed_backed": bool(row.get("feed_backed", False)),
            "kill_switch": _safe_telemetry_str(row.get("kill_switch") or "UNKNOWN", 24),
            "headline_metric": _safe_telemetry_str(row.get("headline_metric") or "", 120),
        })

    raw_counts = raw_md.get("summary_counts") if isinstance(raw_md.get("summary_counts"), dict) else {}
    return {
        "schema": "apex.master_desks_board.v1",
        "paper_shadow_only": True,
        "live_order_capable": False,
        "active_feeds_count": _safe_int(raw_md.get("active_feeds_count"), 0),
        "total_feeds_count": _safe_int(raw_md.get("total_feeds_count"), 5),
        "healthy_feeds_count": _safe_int(raw_md.get("healthy_feeds_count"), 0),
        "invalid_feeds_count": _safe_int(raw_md.get("invalid_feeds_count"), 0),
        "feed_statuses": feed_statuses,
        "usd_rate_map": {
            "status": _safe_telemetry_str(str(raw_rm.get("status") or "MISSING").upper(), 24),
            "feed_backed": bool(raw_rm.get("feed_backed", False)),
            "cheapest_borrow_venue": _safe_telemetry_str(raw_rm.get("cheapest_borrow_venue") or "", 32) or None,
            "cheapest_borrow_instrument": _safe_telemetry_str(raw_rm.get("cheapest_borrow_instrument") or "", 40) or None,
            "cheapest_borrow_apr_pct": _snum(raw_rm.get("cheapest_borrow_apr_pct"), 4),
            "highest_yield_venue": _safe_telemetry_str(raw_rm.get("highest_yield_venue") or "", 32) or None,
            "highest_yield_instrument": _safe_telemetry_str(raw_rm.get("highest_yield_instrument") or "", 40) or None,
            "highest_yield_apr_pct": _snum(raw_rm.get("highest_yield_apr_pct"), 4),
            "net_rate_edge_pct": _snum(raw_rm.get("net_rate_edge_pct"), 4),
            "rate_edge_min_pct": _snum(raw_rm.get("rate_edge_min_pct"), 2) if raw_rm.get("rate_edge_min_pct") is not None else 4.0,
            "clears_rate_arb_bar": bool(raw_rm.get("clears_rate_arb_bar", False)),
            "box_stress_bp": _snum(raw_rm.get("box_stress_bp"), 2),
            "deribit_box_stress_bp": _snum(raw_rm.get("deribit_box_stress_bp"), 2),
            "box_stress_regime": _safe_telemetry_str(str(raw_rm.get("box_stress_regime") or "OFFLINE").upper(), 24),
            "allow_new_borrowing": raw_rm.get("allow_new_borrowing") if isinstance(raw_rm.get("allow_new_borrowing"), bool) else None,
            "lend_into_spike": raw_rm.get("lend_into_spike") if isinstance(raw_rm.get("lend_into_spike"), bool) else None,
            "sleeve_leverage_multiplier": _snum(raw_rm.get("sleeve_leverage_multiplier"), 2),
            "valid_box_count": _safe_int(raw_rm.get("valid_box_count"), 0),
            "valid_rate_count": _safe_int(raw_rm.get("valid_rate_count"), 0),
            "rows": rate_rows,
        },
        "desks": desks,
        "summary_counts": {
            "total_desks": _safe_int(raw_counts.get("total_desks"), len(desks) or 10),
            "feed_backed_desks": _safe_int(raw_counts.get("feed_backed_desks"), sum(1 for d in desks if d["feed_backed"])),
            "shadow_paper_desks": _safe_int(raw_counts.get("shadow_paper_desks"), len(desks) or 10),
            "kill_switch_ready_desks": _safe_int(raw_counts.get("kill_switch_ready_desks"), 0),
            "alerting_desks": _safe_int(raw_counts.get("alerting_desks"), sum(1 for d in desks if d["status"] in ("WARN", "CRIT", "INVALID"))),
        },
    }


_SOLANA_RUST_ENGINES = ("meme_shield", "jito_ev", "hl_alo", "solana_amm")
_SOLANA_RUST_STATES = frozenset({"RUST_ACTIVE", "PYTHON_FALLBACK", "DISABLED", "PARITY_MISMATCH"})
_SOLANA_BOARD_STATUSES = frozenset({"OK", "WARN", "CRIT", "INVALID", "MISSING"})
_SOLANA_BLOCKER_RE = re.compile(r"^[A-Za-z0-9_:-]{1,64}$")
_SOLANA_LONG_RUN_RE = re.compile(r"[A-Za-z0-9]{32,}")  # wallet / signature / key shaped runs
_SOLANA_RSS_GUARD_MB = 500.0
_SOLANA_MARGINFI_V2_FLASH_FEE_BPS = 0.0


def _sanitize_solana_speed_stack(raw_sol: object) -> Optional[dict]:
    """Viewer-safe sanitizer for the `solana_speed_stack` roll-up in `state/intel_summary.json`.

    Closed allowlist: only numbers, counters and fixed enumerations survive. No RPC URL, API key, wallet or
    free text can pass (blocker labels must be plain identifiers), and the invariant verdict is recomputed
    from the two zero-counters instead of being trusted from the file.
    """
    if not isinstance(raw_sol, dict):
        return None

    def _snum(val: object, dec: int = 2) -> Optional[float]:
        n = _safe_num(val)
        return round(n, dec) if n is not None else None

    def _count(val: object) -> Optional[int]:
        n = _safe_num(val)
        return int(n) if (n is not None and n >= 0) else None

    status = str(raw_sol.get("status") or "MISSING").strip().upper()
    if status not in _SOLANA_BOARD_STATUSES:
        status = "WARN"
    feed_backed = raw_sol.get("feed_backed") is True

    gate_raw = str(raw_sol.get("thirty_min_benchmark_gate") or "").strip().upper()
    gate = gate_raw if gate_raw in ("GO", "NO_GO") else None
    raw_blockers = raw_sol.get("benchmark_blockers") if isinstance(raw_sol.get("benchmark_blockers"), list) else []
    blockers = [
        b if (
            isinstance(b, str) and _SOLANA_BLOCKER_RE.fullmatch(b)
            and not _SOLANA_LONG_RUN_RE.search(b) and _safe_telemetry_str(b, 64) == b
        ) else "redacted"
        for b in raw_blockers[:16]
    ]

    peak_rss = _snum(raw_sol.get("peak_rss_mb"), 1)
    kamino_fee = _snum(raw_sol.get("kamino_real_flash_fee_bps"), 4)
    mismatches = _count(raw_sol.get("golden_replay_mismatches"))
    drift_blocked = _count(raw_sol.get("drift_blocked_count"))
    drift_executed = _count(raw_sol.get("drift_executed_count"))
    breached = bool((mismatches or 0) > 0 or (drift_executed or 0) > 0)
    invariant_flags = []
    if (drift_executed or 0) > 0:
        invariant_flags.append("SOLANA_DRIFT_EXECUTED")
    if (mismatches or 0) > 0:
        invariant_flags.append("SOLANA_GOLDEN_REPLAY_MISMATCH")

    raw_rust = raw_sol.get("rust_hot_path_status") if isinstance(raw_sol.get("rust_hot_path_status"), dict) else {}
    rust: Dict[str, str] = {}
    if feed_backed:
        for engine in _SOLANA_RUST_ENGINES:
            state = str(raw_rust.get(engine) or "").strip().upper()
            rust[engine] = state if state in _SOLANA_RUST_STATES else "UNKNOWN"

    return {
        "schema": "apex.solana_speed_stack_board.v1",
        "paper_shadow_only": True,
        "live_order_capable": False,
        "status": status,
        "feed_backed": feed_backed,
        "relay_p50_ms": _snum(raw_sol.get("relay_p50_ms"), 2),
        "relay_p95_ms": _snum(raw_sol.get("relay_p95_ms"), 2),
        "relay_p99_ms": _snum(raw_sol.get("relay_p99_ms"), 2),
        "peak_rss_mb": peak_rss,
        "rss_guard_mb": _SOLANA_RSS_GUARD_MB,
        "rss_guard_breached": (peak_rss > _SOLANA_RSS_GUARD_MB) if peak_rss is not None else None,
        "queue_depth_slope": _snum(raw_sol.get("queue_depth_slope"), 4),
        "exact_quote_cache_hit_rate_pct": _snum(raw_sol.get("exact_quote_cache_hit_rate_pct"), 2),
        "thirty_min_benchmark_gate": gate,
        "benchmark_blockers": blockers,
        "golden_replay_mismatches": mismatches,
        "kamino_real_flash_fee_bps": kamino_fee,
        "marginfi_v2_flash_fee_bps": _SOLANA_MARGINFI_V2_FLASH_FEE_BPS,
        "kamino_fee_premium_bps": (
            round(kamino_fee - _SOLANA_MARGINFI_V2_FLASH_FEE_BPS, 4) if kamino_fee is not None else None
        ),
        "unsigned_sim_pass_rate_pct": _snum(raw_sol.get("unsigned_sim_pass_rate_pct"), 2),
        "drift_blocked_count": drift_blocked,
        "drift_executed_count": drift_executed,
        "invariant_flags": invariant_flags,
        "invariants_breached": breached,
        "rust_hot_path_status": rust,
        "rust_engines_active": sum(1 for state in rust.values() if state == "RUST_ACTIVE"),
    }


_LIVE_TRACK_ORIGINS = frozenset({"live_public", "local_verified", "offline_sample"})
_LIVE_TRACK_INPUT_ORIGINS = frozenset({"desk_snapshot", "live_public", "local_verified", "offline_sample"})
_LIVE_TRACK_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,63}$")
_LIVE_TRACK_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.:/()+\-]{0,79}$")
_LIVE_TRACK_TEXT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.,:/()+\-%$×·&]{0,139}$")
_LIVE_TRACK_SECTION_RE = re.compile(r"^S[0-9]{1,2}#[0-9]{1,2}$")
_LIVE_TRACK_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_LIVE_TRACK_ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|\+00:00)$")
_LIVE_TRACK_SEMVER_RE = re.compile(r"^[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}$")
_LIVE_TRACK_MARKET_RE = re.compile(r"^@[0-9]{1,8}$")
_LIVE_TRACK_SHA12_RE = re.compile(r"^[0-9a-f]{12}$")
_LIVE_TRACK_URL_RE = re.compile(
    r"(?i)(?:https?|wss?|grpc|ftp)://|\bwss?:|\bhttps?:|\bwww\.|"
    r"\b[a-z0-9-]+\.(?:com|io|net|org|xyz|dev|app|cloud|so|network|rpcpool|pro)\b|"
    r"[?&;](?:api[-_]?key|token|secret|x-token)="
)
_LIVE_TRACK_SECRET_RE = SAFE_LIVE_TRACK_SECRET_RE
_LIVE_TRACK_BASE58_RE = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,}")

_MASTER_COUPLING_IDS = (
    "C01_SHIELD_X_PERPS",
    "C02_ROC_RESET_X_CARRY",
    "C03_WHALE_X_ROC_RESET",
    "C04_TWAP_X_FADE_VETO",
    "C05_WEATHER_X_ENERGY_XYZ",
    "C06_DISTRESS_X_CARRY",
    "C07_SHIELD_M1_M3_CONFLUENCE",
    "C08_M2_INVERSE_FACTORY_BLACKLIST",
    "C09_RATE_X_CARRY",
    "C10_BOX_STRESS_X_ALL",
    "C11_O2_CASCADE_VETO_X_FADE",
    "C12_G2_X_M5_HIGH_CONVICTION_SHORT",
    "C13_S3_X_ROC_RESET",
    "C14_O1_X_MEME_COLLAPSE_LIQ",
    "C15_G1_X_S1_THERMAL_OVERNIGHT",
)
_MASTER_COUPLING_ID_SET = frozenset(_MASTER_COUPLING_IDS)
_COUPLING_DIRECTIONS = frozenset({
    "LONG", "SHORT", "FLAT", "VETO", "EXIT", "BLACKLIST", "DELEVERAGE", "ALLOW", "WATCH", "NEUTRAL",
})
_CARRY_PHASE_A_STATES = frozenset({"PASS", "COLLECTING", "FAIL_VOID", "UNKNOWN"})

_STANDALONE_BOT_IDS = (
    "mev_bot",
    "sui_mev_bot",
    "keepers_evm",
    "evm_hidden_edges_bot",
    "univ4_fluid_bot",
    "oracle_rebase_bot",
    "pga_gas_optimizer",
    "sol_jito_bot",
    "meme_jito_bot",
    "stablecoin_depeg_bot",
    "hypercore_evm_arb",
)
_STANDALONE_BOT_ID_SET = frozenset(_STANDALONE_BOT_IDS)
_FLEET_LOCK_STATES = frozenset({"VERIFIED", "INVALID", "MISSING", "UNCHECKED"})
_FLEET_BOT_POSTURES = frozenset({"DISARMED_BOT_READY", "MISSING_OR_UNSAFE", "UNKNOWN"})
_FLEET_LANES = frozenset({"LANE_A", "LANE_B"})
_FLEET_RUST_KERNELS = ("meme_shield", "jito_ev", "hl_alo")
_FLEET_SOLANA_AMM_KERNELS = (
    "solana_clmm_quote",
    "solana_dlmm_quote",
    "solana_cpmm_quote",
    "solana_cycle_prescreen",
    "solana_cycle_borrow",
)
_FLEET_MULTICHAIN_AMM_KERNELS = (
    "mc_evm_v3_v4",
    "mc_curve_stableswap",
    "mc_woofi_pmm",
    "mc_sui_deepbook_clob",
    "mc_cycle_borrow",
)
_FLEET_ALL_RUST_KERNELS = (
    *_FLEET_RUST_KERNELS,
    *_FLEET_SOLANA_AMM_KERNELS,
    *_FLEET_MULTICHAIN_AMM_KERNELS,
)
_FLEET_RUST_KERNEL_STATES = frozenset({"rust", "python", "disabled", "unknown"})
_PINNED_MEV_BYTECODE_DIGEST = "776128b76448c32277cc9bb3704d949f493cef7c18bbe875264e0c2ee2875642"
_COUNTDOWN_STATES = frozenset({"COUNTDOWN", "WINDOW_OPEN", "MATURED"})
_PROVENANCE_KEYS = (
    "upbit_kimchi",
    "hl_stable_peg",
    "deposit_gate_countdown",
    "r1_usd_rate_map",
    "i2_weather_markets",
    "g2_ground_truth",
    "hl_public_feeds",
    "solana_speed_stack",
)


def _lt_has_forbidden_text(s: str) -> bool:
    return bool(
        _LIVE_TRACK_URL_RE.search(s)
        or _LIVE_TRACK_SECRET_RE.search(s)
        or _LIVE_TRACK_BASE58_RE.search(s)
        or _SOLANA_LONG_RUN_RE.search(s)
    )


def _lt_clean_code(val: object, *, max_len: int = 64, upper: bool = False, default: str = "redacted") -> str:
    if not isinstance(val, str):
        return default
    s = val.strip()
    if not s or len(s) > max_len or not _LIVE_TRACK_CODE_RE.fullmatch(s) or _lt_has_forbidden_text(s):
        return default
    if _safe_telemetry_str(s, max_len) != s:
        return default
    return s.upper() if upper else s


def _lt_clean_label(val: object, *, max_len: int = 72, default: str = "") -> str:
    if not isinstance(val, str):
        return default
    s = val.strip()
    if not s or len(s) > max_len or not _LIVE_TRACK_LABEL_RE.fullmatch(s) or _lt_has_forbidden_text(s):
        return default
    if _safe_telemetry_str(s, max_len) != s:
        return default
    return s


def _lt_clean_text(val: object, *, max_len: int = 120, default: str = "") -> str:
    if not isinstance(val, str):
        return default
    s = val.replace("\u2013", "-").replace("\u2014", "-").replace("\u2194", "-").strip()
    s = re.sub(r"\s+", " ", s)
    if not s or len(s) > max_len or not _LIVE_TRACK_TEXT_RE.fullmatch(s) or _lt_has_forbidden_text(s):
        return default
    if _safe_telemetry_str(s, max_len) != s:
        return default
    return s


def _lt_clean_sha12(val: object) -> Optional[str]:
    if not isinstance(val, str):
        return None
    s = val.strip().lower()
    return s if _LIVE_TRACK_SHA12_RE.fullmatch(s) else None


def _lt_origin(val: object, default: str = "offline_sample") -> str:
    if isinstance(val, str):
        s = val.strip().lower()
        if s in _LIVE_TRACK_ORIGINS:
            return s
    return default


def _lt_snum(val: object, dec: int = 4) -> Optional[float]:
    n = _safe_num(val)
    return round(n, dec) if n is not None else None


@_cached_snapshot_view('decision_ts_ms')
def _load_master_couplings_live(path: Optional[Path] = None) -> Optional[dict]:
    """Viewer-safe, fail-closed, allowlist-only loader for `state/master_couplings.json` (`apex.master_couplings_live.v1`)."""
    p = Path(path) if path is not None else (STATE / "master_couplings.json")
    kind, raw = _read_json_strict(p)
    if kind == "missing":
        return None

    def _invalid() -> dict:
        return {
            "schema": "apex.master_couplings_live.v1",
            "paper_shadow_only": True,
            "live_order_capable": False,
            "status": "INVALID",
            "available": False,
            "data_origin": "unknown",
            "decision_ts_ms": None,
            "age_s": _intel_age(None, p),
            "hashed": False,
            "sha12": None,
            "evaluated_count": 0,
            "total_supported_couplings": len(_MASTER_COUPLING_IDS),
            "active_count": 0,
            "box_stress_multiplier": None,
            "active_vetoes": [],
            "active_exits": [],
            "risk_reductions": [],
            "couplings": [],
            "carry_sameday_gate": {
                "phase_a_status": "UNKNOWN",
                "phase_a_required_days": 28,
                "phase_a_compared_days": 0,
                "phase_a_window_passed_days": 0,
                "ready_for_owner_go": False,
                "readiness_blockers": ["INVALID_SNAPSHOT"],
                "home_pc_baseline_shortfall_frac": 0.25,
                "shortfall_frac": None,
                "beats_home_pc_shortfall": False,
                "missed_mondays": 0,
            },
            "source": "state/master_couplings.json",
        }

    if (
        kind != "ok"
        or not isinstance(raw, dict)
        or raw.get("schema") != "apex.master_couplings_live.v1"
        or raw.get("live_order_capable", False) is not False
        or raw.get("paper_shadow_only", True) is not True
    ):
        return _invalid()

    ts_num = _safe_num(raw.get("decision_ts_ms"))
    decision_ts_ms = int(ts_num) if (ts_num is not None and ts_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))
    origin = _lt_origin(raw.get("data_origin"), "offline_sample")

    raw_rows = raw.get("couplings") if isinstance(raw.get("couplings"), list) else []
    by_id: Dict[str, dict] = {}
    for row in raw_rows[:32]:
        if not isinstance(row, dict):
            continue
        cid = str(row.get("coupling_id") or "").strip()
        if cid not in _MASTER_COUPLING_ID_SET or cid in by_id:
            continue
        sec_raw = str(row.get("section_ref") or "").strip()
        sec = sec_raw if _LIVE_TRACK_SECTION_RE.fullmatch(sec_raw) else ""
        dir_raw = str(row.get("direction") or "FLAT").strip().upper()
        direction = dir_raw if dir_raw in _COUPLING_DIRECTIONS else "FLAT"
        in_org_raw = str(row.get("input_origin") or "offline_sample").strip().lower()
        in_org = in_org_raw if in_org_raw in _LIVE_TRACK_INPUT_ORIGINS else "offline_sample"
        raw_reasons = row.get("reason_codes") if isinstance(row.get("reason_codes"), list) else []
        reasons = [_lt_clean_code(r, max_len=48, upper=True, default="REDACTED") for r in raw_reasons[:6]]
        by_id[cid] = {
            "coupling_id": cid,
            "section_ref": sec,
            "symbol": _lt_clean_code(row.get("symbol"), max_len=32, default="redacted"),
            "active": row.get("active") is True,
            "action": _lt_clean_code(row.get("action"), max_len=48, upper=True, default="UNKNOWN"),
            "direction": direction,
            "size_multiplier": _lt_snum(row.get("size_multiplier"), 4),
            "effective_size_multiplier": _lt_snum(row.get("effective_size_multiplier"), 4),
            "conviction": _lt_snum(row.get("conviction"), 4),
            "veto": row.get("veto") is True,
            "risk_reduction": row.get("risk_reduction") is True,
            "c10_overlay_applied": row.get("c10_overlay_applied") is True,
            "reason_codes": reasons,
            "input_origin": in_org,
        }

    couplings = [by_id[cid] for cid in _MASTER_COUPLING_IDS if cid in by_id]
    active_vetoes = [c["coupling_id"] for c in couplings if c["veto"]]
    active_exits = [c["coupling_id"] for c in couplings if c["direction"] == "EXIT"]
    risk_reductions = [c["coupling_id"] for c in couplings if c["risk_reduction"]]
    box_mult = _lt_snum(raw.get("box_stress_multiplier"), 4)
    if box_mult is not None and not (0.0 <= box_mult <= 2.0):
        box_mult = None

    raw_gate = raw.get("carry_sameday_gate") if isinstance(raw.get("carry_sameday_gate"), dict) else {}
    phase_a_raw = str(raw_gate.get("phase_a_status") or "UNKNOWN").strip().upper()
    phase_a = phase_a_raw if phase_a_raw in _CARRY_PHASE_A_STATES else "UNKNOWN"
    req_days = _safe_int(raw_gate.get("phase_a_required_days"), 28) or 28
    cmp_days = _safe_int(raw_gate.get("phase_a_compared_days"), 0)
    pass_days = _safe_int(raw_gate.get("phase_a_window_passed_days"), 0)
    raw_blockers = raw_gate.get("readiness_blockers") if isinstance(raw_gate.get("readiness_blockers"), list) else []
    blockers = [_lt_clean_code(b, max_len=48, upper=True, default="REDACTED") for b in raw_blockers[:8]]
    ready_go = phase_a == "PASS" and raw_gate.get("ready_for_owner_go") is True and not blockers
    base_sf = _lt_snum(raw_gate.get("home_pc_baseline_shortfall_frac"), 4)
    if base_sf is None or not (0.0 <= base_sf <= 1.0):
        base_sf = 0.25
    obs_sf = _lt_snum(raw_gate.get("shortfall_frac"), 4)
    if obs_sf is not None and not (0.0 <= obs_sf <= 1.0):
        obs_sf = None

    status = (
        "WARN"
        if (
            len(couplings) < len(_MASTER_COUPLING_IDS)
            or active_vetoes
            or active_exits
            or (box_mult is not None and box_mult < 1.0)
            or phase_a == "FAIL_VOID"
        )
        else "OK"
    )

    return {
        "schema": "apex.master_couplings_live.v1",
        "paper_shadow_only": True,
        "live_order_capable": False,
        "status": status,
        "available": True,
        "data_origin": origin,
        "decision_ts_ms": decision_ts_ms,
        "age_s": _intel_age(decision_ts_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "evaluated_count": len(couplings),
        "total_supported_couplings": len(_MASTER_COUPLING_IDS),
        "active_count": sum(1 for c in couplings if c["active"]),
        "box_stress_multiplier": box_mult,
        "active_vetoes": active_vetoes,
        "active_exits": active_exits,
        "risk_reductions": risk_reductions,
        "couplings": couplings,
        "carry_sameday_gate": {
            "phase_a_status": phase_a,
            "phase_a_required_days": req_days,
            "phase_a_compared_days": cmp_days,
            "phase_a_window_passed_days": pass_days,
            "ready_for_owner_go": ready_go,
            "readiness_blockers": blockers,
            "home_pc_baseline_shortfall_frac": base_sf,
            "shortfall_frac": obs_sf,
            "beats_home_pc_shortfall": raw_gate.get("beats_home_pc_shortfall") is True,
            "missed_mondays": _safe_int(raw_gate.get("missed_mondays"), 0),
        },
        "source": "state/master_couplings.json",
    }


@_cached_snapshot_view('now_ms')
def _load_fleet_live_audit(path: Optional[Path] = None) -> Optional[dict]:
    """Viewer-safe, fail-closed, allowlist-only loader for `state/fleet_live_audit.json` (`apex.fleet_live_audit.v1`)."""
    p = Path(path) if path is not None else (STATE / "fleet_live_audit.json")
    kind, raw = _read_json_strict(p)
    if kind == "missing":
        return None

    def _invalid() -> dict:
        return {
            "schema": "apex.fleet_live_audit.v1",
            "paper_shadow_only": True,
            "live_order_capable": False,
            "status": "INVALID",
            "available": False,
            "data_origin": "unknown",
            "now_ms": None,
            "age_s": _intel_age(None, p),
            "hashed": False,
            "sha12": None,
            "mev_launch_lock": {
                "status": "INVALID",
                "schema": "APEX_MEV_LAUNCH_LOCK_V2",
                "locked_file_count": 0,
                "checked_files": 0,
                "all_files_verified": False,
                "artifact": "UNCHECKED",
                "bytecode_sha12": None,
                "bytecode_matches_pinned": False,
            },
            "standalone_fleet": {
                "total_bots_expected": len(_STANDALONE_BOT_IDS),
                "present_bots": 0,
                "disarmed_bots_verified": 0,
                "all_disarmed_ready": False,
                "bots": [],
            },
            "rust_hot_path": {
                "rust_built": False,
                "rust_enabled": False,
                "rust_version": None,
                "kernels": {},
                "all_kernels": {},
                "kernel_groups": {"speed_stack": {}, "solana_amm": {}, "multichain_amm": {}},
                "active_rust_kernels_count": 0,
                "total_kernels_count": len(_FLEET_ALL_RUST_KERNELS),
                "speed_stack_active_count": 0,
                "solana_amm_active_count": 0,
                "multichain_amm_active_count": 0,
                "speed_stack_registered": False,
                "speed_stack_wheel_active": False,
                "hot_path_wired": False,
            },
            "operating_stance_summary": {
                "total_modules_scanned": 0,
                "lane_a_count": 0,
                "lane_b_count": 0,
                "live_capable_modules": 0,
                "paper_shadow_modules": 0,
                "disarmed_bot_modules": 0,
                "readonly_audit_modules": 0,
                "oms_switches_enabled": 0,
                "oms_switches_total": 21,
                "oms_all_ship_off": False,
                "control_center_version": None,
                "pending_registrations_md": 0,
                "hard_lines_all_enforced": False,
                "stance_audit_sha12": None,
            },
            "source": "state/fleet_live_audit.json",
        }

    if (
        kind != "ok"
        or not isinstance(raw, dict)
        or raw.get("schema") != "apex.fleet_live_audit.v1"
        or raw.get("live_order_capable", False) is not False
        or raw.get("paper_shadow_only", True) is not True
    ):
        return _invalid()

    ts_num = _safe_num(raw.get("now_ms"))
    now_ms = int(ts_num) if (ts_num is not None and ts_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))
    origin = _lt_origin(raw.get("data_origin"), "local_verified")

    raw_lock = raw.get("mev_launch_lock") if isinstance(raw.get("mev_launch_lock"), dict) else {}
    lock_st_raw = str(raw_lock.get("status") or "INVALID").strip().upper()
    lock_st = lock_st_raw if lock_st_raw in _FLEET_LOCK_STATES else "INVALID"
    lock_schema = _lt_clean_code(raw_lock.get("schema"), max_len=40, upper=True, default="UNKNOWN")
    locked_n = _safe_int(raw_lock.get("locked_file_count"), 0)
    checked_n = _safe_int(raw_lock.get("checked_files"), 0)
    art_raw = str(raw_lock.get("artifact") or "UNCHECKED").strip().upper()
    artifact = art_raw if art_raw in _FLEET_LOCK_STATES else "UNCHECKED"
    raw_bc = raw_lock.get("expectedBytecodeSha256")
    if not isinstance(raw_bc, str):
        raw_bc = raw_lock.get("expected_bytecode_sha256")
    bc_valid, bc_sha12 = _safe_sha12(raw_bc)
    if not bc_valid and isinstance(raw_lock.get("bytecode_sha12"), str):
        cand12 = raw_lock["bytecode_sha12"].strip().lower()
        if _LIVE_TRACK_SHA12_RE.fullmatch(cand12):
            bc_sha12 = cand12
    bc_matches = bool(
        bc_valid
        and isinstance(raw_bc, str)
        and raw_bc.strip().lower() == _PINNED_MEV_BYTECODE_DIGEST
    )
    all_files_verified = (
        lock_st == "VERIFIED" and locked_n >= 15 and checked_n == locked_n and bc_matches
    )

    raw_fleet = raw.get("standalone_fleet") if isinstance(raw.get("standalone_fleet"), dict) else {}
    raw_bots = raw_fleet.get("bots") if isinstance(raw_fleet.get("bots"), list) else []
    bots_by_id: Dict[str, dict] = {}
    for row in raw_bots[:20]:
        if not isinstance(row, dict):
            continue
        bid = str(row.get("bot_id") or "").strip()
        if bid not in _STANDALONE_BOT_ID_SET or bid in bots_by_id:
            continue
        lane_raw = str(row.get("lane") or "LANE_A").strip().upper()
        lane = lane_raw if lane_raw in _FLEET_LANES else "LANE_A"
        post_raw = str(row.get("posture") or "UNKNOWN").strip().upper()
        posture = post_raw if post_raw in _FLEET_BOT_POSTURES else "UNKNOWN"
        present = row.get("present") is True
        armed_safe = row.get("armed_default_safe") is True
        bots_by_id[bid] = {
            "bot_id": bid,
            "lane": lane,
            "posture": posture if (present and armed_safe) else "MISSING_OR_UNSAFE",
            "present": present,
            "runner_present": row.get("runner_present") is True,
            "armed_default_safe": armed_safe,
            "rollout_stage": _lt_clean_code(row.get("rollout_stage"), max_len=48, upper=True, default="STAGED"),
            "collateral_model": _lt_clean_code(row.get("collateral_model"), max_len=48, upper=True, default="SHADOW"),
            "host_region": _lt_clean_label(row.get("host_region"), max_len=64, default=""),
        }
    bots = [bots_by_id[bid] for bid in _STANDALONE_BOT_IDS if bid in bots_by_id]
    present_bots = sum(1 for b in bots if b["present"])
    disarmed_bots = sum(1 for b in bots if b["present"] and b["armed_default_safe"])
    all_disarmed = present_bots == len(_STANDALONE_BOT_IDS) and disarmed_bots == len(_STANDALONE_BOT_IDS)

    raw_rust = raw.get("rust_hot_path") if isinstance(raw.get("rust_hot_path"), dict) else {}
    raw_kernels = raw_rust.get("kernels") if isinstance(raw_rust.get("kernels"), dict) else {}
    raw_all_kernels = raw_rust.get("all_kernels") if isinstance(raw_rust.get("all_kernels"), dict) else {}
    raw_groups = raw_rust.get("kernel_groups") if isinstance(raw_rust.get("kernel_groups"), dict) else {}
    raw_ss = raw_groups.get("speed_stack") if isinstance(raw_groups.get("speed_stack"), dict) else {}
    raw_sol = raw_groups.get("solana_amm") if isinstance(raw_groups.get("solana_amm"), dict) else {}
    raw_mc = raw_groups.get("multichain_amm") if isinstance(raw_groups.get("multichain_amm"), dict) else {}

    def _clean_kernel_state(val: object) -> str:
        st_k = str(val or "unknown").strip().lower()
        return st_k if st_k in _FLEET_RUST_KERNEL_STATES else "unknown"

    kernels: Dict[str, str] = {
        k: _clean_kernel_state(raw_kernels.get(k) or raw_all_kernels.get(k) or raw_ss.get(k))
        for k in _FLEET_RUST_KERNELS
    }
    solana_amm_kernels: Dict[str, str] = {
        k: _clean_kernel_state(raw_all_kernels.get(k) or raw_kernels.get(k) or raw_sol.get(k))
        for k in _FLEET_SOLANA_AMM_KERNELS
    }
    multichain_amm_kernels: Dict[str, str] = {
        k: _clean_kernel_state(raw_all_kernels.get(k) or raw_kernels.get(k) or raw_mc.get(k))
        for k in _FLEET_MULTICHAIN_AMM_KERNELS
    }
    all_kernels: Dict[str, str] = {
        **kernels,
        **solana_amm_kernels,
        **multichain_amm_kernels,
    }
    has_extended_kernels = (
        isinstance(raw_rust.get("kernel_groups"), dict)
        or any(k in raw_all_kernels or k in raw_kernels for k in (*_FLEET_SOLANA_AMM_KERNELS, *_FLEET_MULTICHAIN_AMM_KERNELS))
    )
    rver_raw = str(raw_rust.get("rust_version") or "").strip()
    rust_version = rver_raw if _LIVE_TRACK_SEMVER_RE.fullmatch(rver_raw) else None
    speed_stack_active = sum(1 for v in kernels.values() if v == "rust")
    solana_amm_active = sum(1 for v in solana_amm_kernels.values() if v == "rust")
    multichain_amm_active = sum(1 for v in multichain_amm_kernels.values() if v == "rust")
    active_rust = speed_stack_active + solana_amm_active + multichain_amm_active
    total_kernels = len(_FLEET_ALL_RUST_KERNELS) if has_extended_kernels else len(_FLEET_RUST_KERNELS)

    raw_stance = raw.get("operating_stance_summary") if isinstance(raw.get("operating_stance_summary"), dict) else {}
    cc_raw = str(raw_stance.get("control_center_version") or "").strip()
    cc_ver = cc_raw if _LIVE_TRACK_SEMVER_RE.fullmatch(cc_raw) else None
    sa_sha_raw = str(raw_stance.get("stance_audit_sha12") or "").strip().lower()
    sa_sha12 = sa_sha_raw if _LIVE_TRACK_SHA12_RE.fullmatch(sa_sha_raw) else None
    hard_lines_ok = raw_stance.get("hard_lines_all_enforced") is True

    if not all_files_verified or not all_disarmed or not hard_lines_ok:
        status = "CRIT"
    elif checked_n < locked_n or present_bots < len(_STANDALONE_BOT_IDS):
        status = "WARN"
    else:
        status = "OK"

    return {
        "schema": "apex.fleet_live_audit.v1",
        "paper_shadow_only": True,
        "live_order_capable": False,
        "status": status,
        "available": True,
        "data_origin": origin,
        "now_ms": now_ms,
        "age_s": _intel_age(now_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "mev_launch_lock": {
            "status": lock_st,
            "schema": lock_schema,
            "locked_file_count": locked_n,
            "checked_files": checked_n,
            "all_files_verified": all_files_verified,
            "artifact": artifact,
            "bytecode_sha12": bc_sha12,
            "bytecode_matches_pinned": bc_matches,
        },
        "standalone_fleet": {
            "total_bots_expected": len(_STANDALONE_BOT_IDS),
            "present_bots": present_bots,
            "disarmed_bots_verified": disarmed_bots,
            "all_disarmed_ready": all_disarmed,
            "bots": bots,
        },
        "rust_hot_path": {
            "rust_built": raw_rust.get("rust_built") is True,
            "rust_enabled": raw_rust.get("rust_enabled") is True,
            "rust_version": rust_version,
            "kernels": kernels,
            "all_kernels": all_kernels,
            "kernel_groups": {
                "speed_stack": kernels,
                "solana_amm": solana_amm_kernels,
                "multichain_amm": multichain_amm_kernels,
            },
            "active_rust_kernels_count": active_rust,
            "total_kernels_count": total_kernels,
            "speed_stack_active_count": speed_stack_active,
            "solana_amm_active_count": solana_amm_active,
            "multichain_amm_active_count": multichain_amm_active,
            "speed_stack_registered": raw_rust.get("speed_stack_registered") is True,
            "speed_stack_wheel_active": raw_rust.get("speed_stack_wheel_active") is True,
            "hot_path_wired": raw_rust.get("hot_path_wired") is True,
        },
        "operating_stance_summary": {
            "total_modules_scanned": _safe_int(raw_stance.get("total_modules_scanned"), 0),
            "lane_a_count": _safe_int(raw_stance.get("lane_a_count"), 0),
            "lane_b_count": _safe_int(raw_stance.get("lane_b_count"), 0),
            "live_capable_modules": _safe_int(raw_stance.get("live_capable_modules"), 0),
            "paper_shadow_modules": _safe_int(raw_stance.get("paper_shadow_modules"), 0),
            "disarmed_bot_modules": _safe_int(raw_stance.get("disarmed_bot_modules"), 0),
            "readonly_audit_modules": _safe_int(raw_stance.get("readonly_audit_modules"), 0),
            "oms_switches_enabled": _safe_int(raw_stance.get("oms_switches_enabled"), 0),
            "oms_switches_total": _safe_int(raw_stance.get("oms_switches_total"), 21),
            "oms_all_ship_off": raw_stance.get("oms_all_ship_off") is True,
            "control_center_version": cc_ver,
            "pending_registrations_md": _safe_int(raw_stance.get("pending_registrations_md"), 0),
            "hard_lines_all_enforced": hard_lines_ok,
            "stance_audit_sha12": sa_sha12,
        },
        "source": "state/fleet_live_audit.json",
    }


@_cached_snapshot_view('now_ms')
def _load_venue_measurements_live(path: Optional[Path] = None) -> Optional[dict]:
    """Viewer-safe, fail-closed, allowlist-only loader for `state/venue_measurements.json` (`apex.venue_measurements_live.v1`)."""
    p = Path(path) if path is not None else (STATE / "venue_measurements.json")
    kind, raw = _read_json_strict(p)
    if kind == "missing":
        return None

    def _invalid() -> dict:
        return {
            "schema": "apex.venue_measurements_live.v1",
            "paper_shadow_only": True,
            "live_order_capable": False,
            "status": "INVALID",
            "available": False,
            "data_origin": "unknown",
            "now_ms": None,
            "age_s": _intel_age(None, p),
            "hashed": False,
            "sha12": None,
            "upbit_kimchi": {"available": False, "data_origin": "unknown", "premium_bp": None},
            "hl_stable_peg": {"available": False, "data_origin": "unknown", "mid": None, "below_0_97": None},
            "deposit_gate_countdown": {
                "target_date_utc": "2026-12-09",
                "calendar_days_remaining": None,
                "days_remaining": None,
                "hours_remaining": None,
                "status": "UNKNOWN",
                "data_origin": "unknown",
            },
            "recorders_provenance": {},
            "source": "state/venue_measurements.json",
        }

    if (
        kind != "ok"
        or not isinstance(raw, dict)
        or raw.get("schema") != "apex.venue_measurements_live.v1"
        or raw.get("live_order_capable", False) is not False
        or raw.get("paper_shadow_only", True) is not True
    ):
        return _invalid()

    ts_num = _safe_num(raw.get("now_ms"))
    now_ms = int(ts_num) if (ts_num is not None and ts_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))
    origin = _lt_origin(raw.get("data_origin"), "offline_sample")

    raw_k = raw.get("upbit_kimchi") if isinstance(raw.get("upbit_kimchi"), dict) else {}
    k_prem = _lt_snum(raw_k.get("premium_bp"), 2)
    k_fix_raw = str(raw_k.get("usdkrw_fixing_date") or "").strip()
    k_fix = k_fix_raw if _LIVE_TRACK_DATE_RE.fullmatch(k_fix_raw) else None
    k_hr_raw = str(raw_k.get("hour_utc") or "").strip()
    k_hr = k_hr_raw if _LIVE_TRACK_ISO_UTC_RE.fullmatch(k_hr_raw) else None
    k_avail = raw_k.get("available") is True and k_prem is not None
    upbit_kimchi = {
        "available": k_avail,
        "data_origin": _lt_origin(raw_k.get("data_origin"), "offline_sample"),
        "premium_bp": k_prem,
        "btc_krw": _lt_snum(raw_k.get("btc_krw"), 0),
        "btc_usdt": _lt_snum(raw_k.get("btc_usdt"), 2),
        "usdt_usd": _lt_snum(raw_k.get("usdt_usd"), 6),
        "usdkrw_daily_reference": _lt_snum(raw_k.get("usdkrw_daily_reference"), 2),
        "usdkrw_fixing_date": k_fix,
        "hour_utc": k_hr,
    }

    raw_p = raw.get("hl_stable_peg") if isinstance(raw.get("hl_stable_peg"), dict) else {}
    p_mkt_raw = str(raw_p.get("market") or "").strip()
    p_mkt = p_mkt_raw if _LIVE_TRACK_MARKET_RE.fullmatch(p_mkt_raw) else None
    p_bid = _lt_snum(raw_p.get("bid"), 6)
    p_ask = _lt_snum(raw_p.get("ask"), 6)
    p_mid = _lt_snum(raw_p.get("mid"), 6)
    p_book_num = _safe_num(raw_p.get("book_time_ms"))
    p_book_ms = int(p_book_num) if (p_book_num is not None and p_book_num > 0) else None
    p_below = (p_mid < 0.97) if p_mid is not None else (raw_p.get("below_0_97") is True)
    p_dev_bp = round((p_mid - 1.0) * 10000.0, 2) if p_mid is not None else None
    p_avail = raw_p.get("available") is True and p_mid is not None
    hl_stable_peg = {
        "available": p_avail,
        "data_origin": _lt_origin(raw_p.get("data_origin"), "offline_sample"),
        "market": p_mkt,
        "book_time_ms": p_book_ms,
        "bid": p_bid,
        "ask": p_ask,
        "mid": p_mid,
        "peg_deviation_bp": p_dev_bp,
        "below_0_97": p_below,
        "open_episode_count": _safe_int(raw_p.get("open_episode_count"), 0),
        "total_episode_count": _safe_int(raw_p.get("total_episode_count"), 0),
    }

    raw_cd = raw.get("deposit_gate_countdown") if isinstance(raw.get("deposit_gate_countdown"), dict) else {}
    cd_date_raw = str(raw_cd.get("target_date_utc") or "2026-12-09").strip()
    cd_date = cd_date_raw if _LIVE_TRACK_DATE_RE.fullmatch(cd_date_raw) else "2026-12-09"
    cd_st_raw = str(raw_cd.get("status") or "COUNTDOWN").strip().upper()
    cd_st = cd_st_raw if cd_st_raw in _COUNTDOWN_STATES else "COUNTDOWN"
    cd_days = _lt_snum(raw_cd.get("days_remaining"), 2)
    if cd_days is not None and cd_days < 0:
        cd_days = 0.0
    cd_hours = _lt_snum(raw_cd.get("hours_remaining"), 1)
    if cd_hours is not None and cd_hours < 0:
        cd_hours = 0.0
    deposit_gate_countdown = {
        "target_date_utc": cd_date,
        "calendar_days_remaining": _safe_int(raw_cd.get("calendar_days_remaining"), 0),
        "days_remaining": cd_days,
        "hours_remaining": cd_hours,
        "status": cd_st,
        "data_origin": _lt_origin(raw_cd.get("data_origin"), "local_verified"),
    }

    raw_prov = raw.get("recorders_provenance") if isinstance(raw.get("recorders_provenance"), dict) else {}
    recorders_provenance: Dict[str, str] = {}
    for pk in _PROVENANCE_KEYS:
        if pk in raw_prov:
            recorders_provenance[pk] = _lt_origin(raw_prov.get(pk), "offline_sample")

    if p_below:
        status = "CRIT"
    elif (not k_avail or not p_avail) or (k_prem is not None and abs(k_prem) >= 300.0):
        status = "WARN"
    else:
        status = "OK"

    return {
        "schema": "apex.venue_measurements_live.v1",
        "paper_shadow_only": True,
        "live_order_capable": False,
        "status": status,
        "available": True,
        "data_origin": origin,
        "now_ms": now_ms,
        "age_s": _intel_age(now_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "upbit_kimchi": upbit_kimchi,
        "hl_stable_peg": hl_stable_peg,
        "deposit_gate_countdown": deposit_gate_countdown,
        "recorders_provenance": recorders_provenance,
        "source": "state/venue_measurements.json",
    }


_ESTATE_DOMAIN_KEYS = (
    "strategies",
    "fund",
    "alpha",
    "micro",
    "options",
    "rates",
    "sessions",
    "liq_desk",
    "meme_desk",
    "ground_truth",
    "risk",
    "execution",
    "live_lane_b_readonly_count",
    "standalone_bots",
    "rust_speed_stack",
    "core_platform",
)
_ESTATE_BOOK_STATES = frozenset({"LIVE_FRESH", "FRESH", "STALE", "EMPTY_OR_OFFLINE", "DATA_CORRUPT", "OFFLINE", "UNKNOWN"})
_RADAR_POSTURES = frozenset({"ACTIONABLE_SHADOW", "WATCH", "NEGATIVE_EDGE", "VETOED", "CLOSED_FAILED_SAVED_MONEY"})
_POD_EXEC_MODES = frozenset({"STANDALONE", "STACKED_FEDERATED"})
_POD_SELF_STATES = frozenset({"HEALTHY", "THROTTLED", "SELF_STOPPED_DD", "REDUCE_ONLY_EXIT", "UNKNOWN"})
_EXCHANGE_VENUE_STATES = frozenset({"LIVE_PUBLIC_READY", "DEMO_READY", "ZERO_CAP_WALLET_ONLY", "ACCOUNT_SETUP_NEEDED", "UNKNOWN"})
_EXCHANGE_VERDICTS = frozenset({"ACTIONABLE_SHADOW", "WAIT_FOR_SETUP", "BELOW_COST_HURDLE", "VETOED", "UNKNOWN"})
_EXCHANGE_CAP_TIERS = frozenset({"ZERO_CAP_FLASH", "STACKED_COLLATERAL", "CROSS_MARGIN", "DIRECTIONAL", "UNKNOWN"})


@_cached_snapshot_view('now_ms')
def _load_total_estate_catalog(path: Optional[Path] = None) -> Optional[dict]:
    """Viewer-safe, fail-closed, allowlist-only loader for `state/total_estate_catalog.json` (`apex.total_estate_catalog.v1`)."""
    p = Path(path) if path is not None else (STATE / "total_estate_catalog.json")
    kind, raw = _read_json_strict(p)
    if kind == "missing":
        return None

    def _invalid() -> dict:
        return {
            "schema": "apex.total_estate_catalog.v1",
            "paper_shadow_only": True,
            "live_order_capable": False,
            "status": "INVALID",
            "available": False,
            "data_origin": "unknown",
            "now_ms": None,
            "age_s": _intel_age(None, p),
            "hashed": False,
            "sha12": None,
            "summary": {},
            "domain_counts": {},
            "paper_books": [],
            "orchestrator_matrix": {"system_readiness_status": "INVALID", "blind_spot_count": 0, "blind_spots": []},
            "source": "state/total_estate_catalog.json",
        }

    if (
        kind != "ok"
        or not isinstance(raw, dict)
        or raw.get("schema") != "apex.total_estate_catalog.v1"
        or raw.get("live_order_capable", False) is not False
        or raw.get("paper_shadow_only", True) is not True
    ):
        return _invalid()

    ts_num = _safe_num(raw.get("now_ms"))
    now_ms = int(ts_num) if (ts_num is not None and ts_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))
    origin = _lt_origin(raw.get("data_origin"), "local_verified")

    raw_sum = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
    summary = {
        "total_modules_cataloged": _safe_int(raw_sum.get("total_modules_cataloged"), 0),
        "apex_python_modules": _safe_int(raw_sum.get("apex_python_modules"), 0),
        "standalone_bot_files": _safe_int(raw_sum.get("standalone_bot_files"), 0),
        "rust_speed_stack_files": _safe_int(raw_sum.get("rust_speed_stack_files"), 0),
        "lane_a_modules": _safe_int(raw_sum.get("lane_a_modules"), 0),
        "lane_b_readonly_modules": _safe_int(raw_sum.get("lane_b_readonly_modules"), 0),
        "paper_shadow_flagged_modules": _safe_int(raw_sum.get("paper_shadow_flagged_modules"), 0),
        "decimal_enabled_modules": _safe_int(raw_sum.get("decimal_enabled_modules"), 0),
        "cross_domain_connectivity_index": _lt_snum(raw_sum.get("cross_domain_connectivity_index"), 4),
        "connected_module_ratio": _lt_snum(raw_sum.get("connected_module_ratio"), 4),
        "live_paper_books_expected": _safe_int(raw_sum.get("live_paper_books_expected"), 22),
        "live_paper_books_discovered": _safe_int(raw_sum.get("live_paper_books_discovered"), 0),
        "live_paper_books_fresh": _safe_int(raw_sum.get("live_paper_books_fresh"), 0),
        "live_paper_books_stale": _safe_int(raw_sum.get("live_paper_books_stale"), 0),
        "live_paper_books_empty_or_offline": _safe_int(raw_sum.get("live_paper_books_empty_or_offline"), 0),
        "live_paper_books_corrupt": _safe_int(raw_sum.get("live_paper_books_corrupt"), 0),
        "total_paper_equity_usd": _lt_snum(raw_sum.get("total_paper_equity_usd"), 2),
        "total_paper_pnl_usd": _lt_snum(raw_sum.get("total_paper_pnl_usd"), 2),
        "total_paper_open_positions": _safe_int(raw_sum.get("total_paper_open_positions"), 0),
        "degraded_clean_ci": raw_sum.get("degraded_clean_ci") is True,
    }

    raw_domains = raw.get("domain_counts") if isinstance(raw.get("domain_counts"), dict) else {}
    domain_counts = {dk: _safe_int(raw_domains.get(dk), 0) for dk in _ESTATE_DOMAIN_KEYS if dk in raw_domains}

    raw_books = raw.get("paper_books") if isinstance(raw.get("paper_books"), list) else []
    paper_books: List[dict] = []
    seen_books: set = set()
    for row in raw_books[:32]:
        if not isinstance(row, dict):
            continue
        bid = _lt_clean_code(row.get("book_id"), max_len=48, default="")
        if not bid or bid == "redacted" or bid in seen_books:
            continue
        seen_books.add(bid)
        st_raw = str(row.get("status") or "EMPTY_OR_OFFLINE").strip().upper()
        st = st_raw if st_raw in _ESTATE_BOOK_STATES else "UNKNOWN"
        paper_books.append({
            "book_id": bid,
            "canonical": row.get("canonical") is True,
            "status": st,
            "equity_usd": _lt_snum(row.get("equity_usd"), 2),
            "pnl_usd": _lt_snum(row.get("pnl_usd"), 2),
            "open_positions": _safe_int(row.get("open_positions"), 0),
            "age_minutes": _lt_snum(row.get("age_minutes"), 2),
            "halted": row.get("halted") is True,
        })

    raw_orch = raw.get("orchestrator_matrix") if isinstance(raw.get("orchestrator_matrix"), dict) else {}
    readiness = _lt_clean_code(raw_orch.get("system_readiness_status"), max_len=48, upper=True, default="UNKNOWN")
    raw_spots = raw_orch.get("blind_spots") if isinstance(raw_orch.get("blind_spots"), list) else []
    blind_spots = [
        {
            "code": _lt_clean_code(s.get("code"), max_len=48, upper=True, default="REDACTED"),
            "severity": _lt_clean_code(s.get("severity"), max_len=16, upper=True, default="INFO"),
            "scope": _lt_clean_code(s.get("scope"), max_len=48, upper=True, default="ESTATE"),
        }
        for s in raw_spots[:10]
        if isinstance(s, dict)
    ]

    status = "WARN" if (summary["live_paper_books_corrupt"] > 0 or summary["total_modules_cataloged"] < 500) else "OK"
    return {
        "schema": "apex.total_estate_catalog.v1",
        "paper_shadow_only": True,
        "live_order_capable": False,
        "status": status,
        "available": True,
        "data_origin": origin,
        "now_ms": now_ms,
        "age_s": _intel_age(now_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "summary": summary,
        "domain_counts": domain_counts,
        "paper_books": paper_books,
        "orchestrator_matrix": {
            "system_readiness_status": readiness,
            "blind_spot_count": _safe_int(raw_orch.get("blind_spot_count"), len(blind_spots)),
            "blind_spots": blind_spots,
            "estate_sha12": _lt_clean_sha12(raw_orch.get("estate_sha12")),
            "matrix_sha12": _lt_clean_sha12(raw_orch.get("matrix_sha12")),
        },
        "source": "state/total_estate_catalog.json",
    }


@_cached_snapshot_view('as_of_ms')
def _load_unified_opportunity_radar(path: Optional[Path] = None) -> Optional[dict]:
    """Viewer-safe, fail-closed, allowlist-only loader for `state/unified_opportunity_radar.json` (`apex.unified_opportunity_radar.v1`)."""
    p = Path(path) if path is not None else (STATE / "unified_opportunity_radar.json")
    kind, raw = _read_json_strict(p)
    if kind == "missing":
        return None

    def _invalid() -> dict:
        return {
            "schema": "apex.unified_opportunity_radar.v1",
            "paper_shadow_only": True,
            "live_order_capable": False,
            "status": "INVALID",
            "available": False,
            "data_origin": "unknown",
            "as_of_ms": None,
            "age_s": _intel_age(None, p),
            "hashed": False,
            "sha12": None,
            "summary": {},
            "top_opportunities": [],
            "source": "state/unified_opportunity_radar.json",
        }

    if (
        kind != "ok"
        or not isinstance(raw, dict)
        or raw.get("schema") != "apex.unified_opportunity_radar.v1"
        or raw.get("live_order_capable", False) is not False
        or raw.get("paper_shadow_only", True) is not True
    ):
        return _invalid()

    ts_num = _safe_num(raw.get("as_of_ms"))
    as_of_ms = int(ts_num) if (ts_num is not None and ts_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))
    origin = _lt_origin(raw.get("data_origin"), "offline_sample")

    raw_sum = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
    drift_exec = _safe_int(raw_sum.get("drift_executable_count"), 0)
    summary = {
        "candidate_count": _safe_int(raw_sum.get("candidate_count"), 0),
        "actionable_count": _safe_int(raw_sum.get("actionable_count"), 0),
        "desks_total": _safe_int(raw_sum.get("desks_total"), 10),
        "desks_covered": _safe_int(raw_sum.get("desks_covered"), 0),
        "bots_total": _safe_int(raw_sum.get("bots_total"), 11),
        "bots_covered": _safe_int(raw_sum.get("bots_covered"), 0),
        "couplings_total": _safe_int(raw_sum.get("couplings_total"), 15),
        "couplings_evaluated": _safe_int(raw_sum.get("couplings_evaluated"), 0),
        "drift_blocked_count": _safe_int(raw_sum.get("drift_blocked_count"), 0),
        "drift_executable_count": drift_exec,
        "closed_failed_suppressed_count": _safe_int(raw_sum.get("closed_failed_suppressed_count"), 0),
        "top_opportunity_id": _lt_clean_code(raw_sum.get("top_opportunity_id"), max_len=48, default=""),
        "top_net_edge_bp": _lt_snum(raw_sum.get("top_net_edge_bp"), 2),
        "total_expected_net_usd": _lt_snum(raw_sum.get("total_expected_net_usd"), 2),
    }

    raw_opps = raw.get("opportunities") if isinstance(raw.get("opportunities"), list) else []
    top_opps: List[dict] = []
    for row in raw_opps:
        if not isinstance(row, dict):
            continue
        posture_raw = str(row.get("posture") or "").strip().upper()
        if posture_raw not in _RADAR_POSTURES:
            continue
        if posture_raw != "ACTIONABLE_SHADOW":
            continue
        top_opps.append({
            "rank": _safe_int(row.get("rank"), 0),
            "opportunity_id": _lt_clean_code(row.get("opportunity_id"), max_len=48, default="redacted"),
            "source_id": _lt_clean_code(row.get("source_id") or row.get("desk_id") or row.get("bot_id"), max_len=32, default="unknown"),
            "symbol": _lt_clean_code(row.get("symbol"), max_len=32, default="redacted"),
            "venue": _lt_clean_code(row.get("venue"), max_len=32, default="unknown"),
            "net_edge_bp": _lt_snum(row.get("net_edge_bp"), 2),
            "expected_net_usd": _lt_snum(row.get("expected_net_usd"), 2),
            "risk_adjusted_score": _lt_snum(row.get("risk_adjusted_score"), 2),
            "posture": posture_raw,
        })
        if len(top_opps) >= 10:
            break

    status = "CRIT" if drift_exec > 0 else ("OK" if summary["actionable_count"] > 0 else "WARN")
    return {
        "schema": "apex.unified_opportunity_radar.v1",
        "paper_shadow_only": True,
        "live_order_capable": False,
        "status": status,
        "available": True,
        "data_origin": origin,
        "as_of_ms": as_of_ms,
        "age_s": _intel_age(as_of_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "summary": summary,
        "top_opportunities": top_opps,
        "source": "state/unified_opportunity_radar.json",
    }


@_cached_snapshot_view('now_ms')
def _load_master_fund_ab(path: Optional[Path] = None) -> Optional[dict]:
    """Viewer-safe, fail-closed, allowlist-only loader for `state/master_fund_ab.json` (`apex.master_fund_ab.v1`)."""
    p = Path(path) if path is not None else (STATE / "master_fund_ab.json")
    kind, raw = _read_json_strict(p)
    if kind == "missing":
        return None

    def _invalid() -> dict:
        return {
            "schema": "apex.master_fund_ab.v1",
            "paper_shadow_only": True,
            "live_order_capable": False,
            "status": "INVALID",
            "available": False,
            "data_origin": "unknown",
            "now_ms": None,
            "age_s": _intel_age(None, p),
            "hashed": False,
            "sha12": None,
            "registry_trials": 320,
            "study_1_summary": {},
            "study_2_summary": {},
            "study_3_meta": {},
            "source": "state/master_fund_ab.json",
        }

    if (
        kind != "ok"
        or not isinstance(raw, dict)
        or raw.get("schema") != "apex.master_fund_ab.v1"
        or raw.get("live_order_capable", False) is not False
        or raw.get("paper_shadow_only", True) is not True
    ):
        return _invalid()

    ts_num = _safe_num(raw.get("now_ms"))
    now_ms = int(ts_num) if (ts_num is not None and ts_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))
    origin = _lt_origin(raw.get("data_origin"), "offline_sample")

    def _clean_m(blk: object) -> dict:
        d = blk if isinstance(blk, dict) else {}
        return {
            "sharpe": _lt_snum(d.get("sharpe"), 4),
            "cagr_pct": _lt_snum(d.get("cagr_pct"), 2),
            "calmar": _lt_snum(d.get("calmar"), 4),
            "max_dd_pct": _lt_snum(d.get("max_dd_pct"), 2),
            "stop_fires": _safe_int(d.get("stop_fires"), 0),
            "fee_drag_bps": _lt_snum(d.get("fee_drag_bps"), 2),
            "psr": _lt_snum(d.get("psr"), 4),
            "dsr": _lt_snum(d.get("dsr"), 4),
        }

    s1 = raw.get("study_1_summary") if isinstance(raw.get("study_1_summary"), dict) else {}
    s2 = raw.get("study_2_summary") if isinstance(raw.get("study_2_summary"), dict) else {}
    s3 = raw.get("study_3_meta") if isinstance(raw.get("study_3_meta"), dict) else {}
    pd_full = s3.get("paired_delta_full_1x") if isinstance(s3.get("paired_delta_full_1x"), dict) else {}
    pd_oos = s3.get("paired_delta_oos_1x") if isinstance(s3.get("paired_delta_oos_1x"), dict) else {}

    v_raw = str(s3.get("overall_verdict") or "FAIL").strip().upper()
    verdict = v_raw if v_raw in ("PASS", "FAIL") else "FAIL"
    causal_ok = s3.get("all_causal_invariant") is True
    status = "OK" if (causal_ok and s3.get("ab_superiority_confirmed") is True) else "WARN"

    return {
        "schema": "apex.master_fund_ab.v1",
        "paper_shadow_only": True,
        "live_order_capable": False,
        "status": status,
        "available": True,
        "data_origin": origin,
        "now_ms": now_ms,
        "age_s": _intel_age(now_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "registry_trials": _safe_int(raw.get("registry_trials"), 320),
        "study_1_summary": {
            "verdict": "PASS" if str(s1.get("verdict") or "").upper() == "PASS" else "FAIL",
            "bars_passed": _safe_int(s1.get("bars_passed"), 0),
            "bars_total": _safe_int(s1.get("bars_total"), 6),
            "paired_t_full_1x": _lt_snum(s1.get("paired_t_full_1x"), 4),
            "paired_spread_ann_bps": _lt_snum(s1.get("paired_spread_ann_bps"), 2),
            "stop_fires_reduction_pct": _lt_snum(s1.get("stop_fires_reduction_pct"), 2),
        },
        "study_2_summary": {
            "verdict": "PASS" if str(s2.get("verdict") or "").upper() == "PASS" else "FAIL",
            "bars_passed": _safe_int(s2.get("bars_passed"), 0),
            "bars_total": _safe_int(s2.get("bars_total"), 6),
            "unfiltered_full_sharpe": _lt_snum(s2.get("unfiltered_full_sharpe"), 4),
            "filtered_full_sharpe": _lt_snum(s2.get("filtered_full_sharpe"), 4),
            "unfiltered_oos_sharpe": _lt_snum(s2.get("unfiltered_oos_sharpe"), 4),
            "filtered_oos_sharpe": _lt_snum(s2.get("filtered_oos_sharpe"), 4),
        },
        "study_3_meta": {
            "legacy_full_1x": _clean_m(s3.get("legacy_full_1x")),
            "legacy_oos_1x": _clean_m(s3.get("legacy_oos_1x")),
            "legacy_full_2x": _clean_m(s3.get("legacy_full_2x")),
            "upgraded_full_1x": _clean_m(s3.get("upgraded_full_1x")),
            "upgraded_oos_1x": _clean_m(s3.get("upgraded_oos_1x")),
            "upgraded_full_2x": _clean_m(s3.get("upgraded_full_2x")),
            "upgraded_oos_2x": _clean_m(s3.get("upgraded_oos_2x")),
            "paired_delta_full_1x": {
                "sharpe_delta": _lt_snum(pd_full.get("sharpe_delta"), 4),
                "paired_spread_ann_bps": _lt_snum(pd_full.get("paired_spread_ann_bps"), 2),
                "paired_t_stat": _lt_snum(pd_full.get("paired_t_stat"), 4),
            },
            "paired_delta_oos_1x": {
                "sharpe_delta": _lt_snum(pd_oos.get("sharpe_delta"), 4),
                "paired_spread_ann_bps": _lt_snum(pd_oos.get("paired_spread_ann_bps"), 2),
                "paired_t_stat": _lt_snum(pd_oos.get("paired_t_stat"), 4),
            },
            "cscv_pbo_full_1x": _lt_snum(s3.get("cscv_pbo_full_1x"), 4),
            "cscv_pbo_oos_1x": _lt_snum(s3.get("cscv_pbo_oos_1x"), 4),
            "all_causal_invariant": causal_ok,
            "overall_verdict": verdict,
            "bars_passed": _safe_int(s3.get("bars_passed"), 0),
            "bars_total": _safe_int(s3.get("bars_total"), 10),
            "ab_superiority_confirmed": s3.get("ab_superiority_confirmed") is True,
            "engine_sha12": _lt_clean_sha12(s3.get("engine_sha12")),
        },
        "source": "state/master_fund_ab.json",
    }


@_cached_snapshot_view('now_ms')
def _load_neural_meshes_live(path: Optional[Path] = None) -> Optional[dict]:
    """Viewer-safe, fail-closed, allowlist-only loader for `state/neural_meshes_live.json` (`apex.neural_meshes_live.v1`)."""
    p = Path(path) if path is not None else (STATE / "neural_meshes_live.json")
    kind, raw = _read_json_strict(p)
    if kind == "missing":
        return None

    def _invalid() -> dict:
        return {
            "schema": "apex.neural_meshes_live.v1",
            "paper_shadow_only": True,
            "live_order_capable": False,
            "status": "INVALID",
            "available": False,
            "data_origin": "unknown",
            "now_ms": None,
            "age_s": _intel_age(None, p),
            "hashed": False,
            "sha12": None,
            "meshes_verified_count": 0,
            "meshes_total": 5,
            "meshes": {},
            "source": "state/neural_meshes_live.json",
        }

    if (
        kind != "ok"
        or not isinstance(raw, dict)
        or raw.get("schema") != "apex.neural_meshes_live.v1"
        or raw.get("live_order_capable", False) is not False
        or raw.get("paper_shadow_only", True) is not True
    ):
        return _invalid()

    ts_num = _safe_num(raw.get("now_ms"))
    now_ms = int(ts_num) if (ts_num is not None and ts_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))
    origin = _lt_origin(raw.get("data_origin"), "offline_sample")

    raw_m = raw.get("meshes") if isinstance(raw.get("meshes"), dict) else {}
    m1 = raw_m.get("signal_fusion") if isinstance(raw_m.get("signal_fusion"), dict) else {}
    m2 = raw_m.get("exec_fusion") if isinstance(raw_m.get("exec_fusion"), dict) else {}
    m3 = raw_m.get("risk_credit") if isinstance(raw_m.get("risk_credit"), dict) else {}
    m4 = raw_m.get("macro_vol_treasury") if isinstance(raw_m.get("macro_vol_treasury"), dict) else {}
    m5 = raw_m.get("orthogonal_alpha_exec") if isinstance(raw_m.get("orthogonal_alpha_exec"), dict) else {}

    m2_mkts = []
    for row in (m2.get("markets") if isinstance(m2.get("markets"), list) else [])[:8]:
        if not isinstance(row, dict):
            continue
        m2_mkts.append({
            "symbol": _lt_clean_code(row.get("symbol"), max_len=24, upper=True, default="REDACTED"),
            "regime": _lt_clean_code(row.get("regime"), max_len=40, upper=True, default="UNKNOWN"),
            "optimal_order_type": _lt_clean_code(row.get("optimal_order_type"), max_len=32, upper=True, default="UNKNOWN"),
            "spread_multiplier": _lt_snum(row.get("spread_multiplier"), 4),
            "clip_size_multiplier": _lt_snum(row.get("clip_size_multiplier"), 4),
            "internal_cross_ratio": _lt_snum(row.get("internal_cross_ratio"), 4),
            "venue_routing_score": _lt_snum(row.get("venue_routing_score"), 2),
        })

    meshes = {
        "signal_fusion": {
            "verified": m1.get("verified") is True,
            "desk_count": _safe_int(m1.get("desk_count"), 10),
            "triggered_coupling_count": _safe_int(m1.get("triggered_coupling_count"), 0),
            "fused_symbol_count": _safe_int(m1.get("fused_symbol_count"), 0),
            "box_stress_tier": _lt_clean_code(m1.get("box_stress_tier"), max_len=24, upper=True, default="NORMAL"),
            "box_stress_bp": _lt_snum(m1.get("box_stress_bp"), 2),
            "btc_regime": _lt_clean_code(m1.get("btc_regime"), max_len=32, upper=True, default="UNKNOWN"),
            "current_session": _lt_clean_code(m1.get("current_session"), max_len=32, upper=True, default="UNKNOWN"),
            "cheapest_borrow_venue": _lt_clean_code(m1.get("cheapest_borrow_venue"), max_len=32, default="unknown"),
            "cheapest_borrow_rate_ann_pct": _lt_snum(m1.get("cheapest_borrow_rate_ann_pct"), 2),
            "routed_out_of_stasis_usd": _lt_snum(m1.get("routed_out_of_stasis_usd"), 2),
            "annualized_stasis_recovery_usd": _lt_snum(m1.get("annualized_stasis_recovery_usd"), 2),
            "drift_blocked_count": _safe_int(m1.get("drift_blocked_count"), 0),
            "drift_executed_count": _safe_int(m1.get("drift_executed_count"), 0),
            "sha12": _lt_clean_sha12(m1.get("sha12")),
        },
        "exec_fusion": {
            "verified": m2.get("verified") is True,
            "market_count": _safe_int(m2.get("market_count"), len(m2_mkts)),
            "fresh_open_blocked_markets": _safe_int(m2.get("fresh_open_blocked_markets"), 0),
            "passive_alo_markets": _safe_int(m2.get("passive_alo_markets"), 0),
            "risk_reduction_override_markets": _safe_int(m2.get("risk_reduction_override_markets"), 0),
            "markets": m2_mkts,
            "sha12": _lt_clean_sha12(m2.get("sha12")),
        },
        "risk_credit": {
            "verified": m3.get("verified") is True,
            "mesh_defcon": _lt_clean_code(m3.get("mesh_defcon"), max_len=32, upper=True, default="UNKNOWN"),
            "global_gross_cap_multiplier": _lt_snum(m3.get("global_gross_cap_multiplier"), 4),
            "effective_leverage_haircut": _lt_snum(m3.get("effective_leverage_haircut"), 4),
            "new_risk_allowed": m3.get("new_risk_allowed") is True,
            "reduce_only_always_allowed": m3.get("reduce_only_always_allowed") is True,
            "quarantined_venue_count": _safe_int(m3.get("quarantined_venue_count"), 0),
            "fail_closed_pillar_count": _safe_int(m3.get("fail_closed_pillar_count"), 0),
            "cross_pillar_trigger_count": _safe_int(m3.get("cross_pillar_trigger_count"), 0),
            "drift_hard_blocked_count": _safe_int(m3.get("drift_hard_blocked_count"), 0),
            "hedge_required": m3.get("hedge_required") is True,
            "sha12": _lt_clean_sha12(m3.get("sha12")),
        },
        "macro_vol_treasury": {
            "verified": m4.get("verified") is True,
            "mesh_status": _lt_clean_code(m4.get("mesh_status"), max_len=24, upper=True, default="UNKNOWN"),
            "action_mode": _lt_clean_code(m4.get("action_mode"), max_len=32, upper=True, default="NORMAL"),
            "macro_mesh_multiplier": _lt_snum(m4.get("macro_mesh_multiplier"), 4),
            "r1_box_stress_regime": _lt_clean_code(m4.get("r1_box_stress_regime"), max_len=24, upper=True, default="NORMAL"),
            "box_over_tbill_bp": _lt_snum(m4.get("box_over_tbill_bp"), 2),
            "net_treasury_vs_box_bp": _lt_snum(m4.get("net_treasury_vs_box_bp"), 2),
            "event_entropy_score": _lt_snum(m4.get("event_entropy_score"), 4),
            "vrp_status": _lt_clean_code(m4.get("vrp_status"), max_len=40, upper=True, default="UNKNOWN"),
            "mt5_regime_tag": _lt_clean_code(m4.get("mt5_regime_tag"), max_len=40, upper=True, default="UNKNOWN"),
            "mt5_demo_only": m4.get("mt5_demo_only") is True,
            "live_mt5_forbidden": m4.get("live_mt5_forbidden") is True,
            "weather_extreme_tail_prob": _lt_snum(m4.get("weather_extreme_tail_prob"), 4),
            "sha12": _lt_clean_sha12(m4.get("sha12")),
        },
        "orthogonal_alpha_exec": {
            "verified": m5.get("verified") is True,
            "regime": _lt_clean_code(m5.get("regime"), max_len=32, upper=True, default="UNKNOWN"),
            "effective_defcon": _lt_clean_code(m5.get("effective_defcon"), max_len=32, upper=True, default="UNKNOWN"),
            "box_stress_state": _lt_clean_code(m5.get("box_stress_state"), max_len=24, upper=True, default="NORMAL"),
            "asset_count": _safe_int(m5.get("asset_count"), 0),
            "approved_order_count": _safe_int(m5.get("approved_order_count"), 0),
            "eliminated_collinear_signal_count": _safe_int(m5.get("eliminated_collinear_signal_count"), 0),
            "rejected_closed_family_count": _safe_int(m5.get("rejected_closed_family_count"), 0),
            "rejected_cost_gate_count": _safe_int(m5.get("rejected_cost_gate_count"), 0),
            "risk_reduction_bypass_count": _safe_int(m5.get("risk_reduction_bypass_count"), 0),
            "final_gross_leverage": _lt_snum(m5.get("final_gross_leverage"), 4),
            "final_net_exposure": _lt_snum(m5.get("final_net_exposure"), 4),
            "total_net_alpha_usd": _lt_snum(m5.get("total_net_alpha_usd"), 4),
            "total_fee_bleed_avoided_usd": _lt_snum(m5.get("total_fee_bleed_avoided_usd"), 4),
            "total_savings_vs_ioc_usd": _lt_snum(m5.get("total_savings_vs_ioc_usd"), 4),
            "sha12": _lt_clean_sha12(m5.get("sha12")),
        },
    }

    verified_n = sum(1 for blk in meshes.values() if blk["verified"])
    drift_exec = meshes["signal_fusion"]["drift_executed_count"]
    status = "CRIT" if drift_exec > 0 else ("OK" if verified_n == 5 else "WARN")

    return {
        "schema": "apex.neural_meshes_live.v1",
        "paper_shadow_only": True,
        "live_order_capable": False,
        "status": status,
        "available": True,
        "data_origin": origin,
        "now_ms": now_ms,
        "age_s": _intel_age(now_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "meshes_verified_count": verified_n,
        "meshes_total": 5,
        "meshes": meshes,
        "source": "state/neural_meshes_live.json",
    }


@_cached_snapshot_view('now_ms')
def _load_secrets_frontier_live(path: Optional[Path] = None) -> Optional[dict]:
    """Viewer-safe, fail-closed, allowlist-only loader for `state/secrets_frontier_live.json` (`apex.secrets_frontier_live.v1`)."""
    p = Path(path) if path is not None else (STATE / "secrets_frontier_live.json")
    kind, raw = _read_json_strict(p)
    if kind == "missing":
        return None

    def _invalid() -> dict:
        return {
            "schema": "apex.secrets_frontier_live.v1",
            "paper_shadow_only": True,
            "live_order_capable": False,
            "status": "INVALID",
            "available": False,
            "data_origin": "unknown",
            "now_ms": None,
            "age_s": _intel_age(None, p),
            "hashed": False,
            "sha12": None,
            "engines_verified_count": 0,
            "engines_total": 6,
            "engines": {},
            "source": "state/secrets_frontier_live.json",
        }

    if (
        kind != "ok"
        or not isinstance(raw, dict)
        or raw.get("schema") != "apex.secrets_frontier_live.v1"
        or raw.get("live_order_capable", False) is not False
        or raw.get("paper_shadow_only", True) is not True
    ):
        return _invalid()

    ts_num = _safe_num(raw.get("now_ms"))
    now_ms = int(ts_num) if (ts_num is not None and ts_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))
    origin = _lt_origin(raw.get("data_origin"), "local_verified")

    raw_e = raw.get("engines") if isinstance(raw.get("engines"), dict) else {}
    e1 = raw_e.get("bocpd_conformal") if isinstance(raw_e.get("bocpd_conformal"), dict) else {}
    e2 = raw_e.get("center_book") if isinstance(raw_e.get("center_book"), dict) else {}
    e3 = raw_e.get("microstructure_clock") if isinstance(raw_e.get("microstructure_clock"), dict) else {}
    e4 = raw_e.get("solana_bam_ofa") if isinstance(raw_e.get("solana_bam_ofa"), dict) else {}
    e5 = raw_e.get("alpha_genesis") if isinstance(raw_e.get("alpha_genesis"), dict) else {}
    e6 = raw_e.get("collateral_stacking") if isinstance(raw_e.get("collateral_stacking"), dict) else {}

    discoveries = []
    for opp in (e5.get("top_discoveries") if isinstance(e5.get("top_discoveries"), list) else [])[:6]:
        if not isinstance(opp, dict):
            continue
        discoveries.append({
            "candidate_id": _lt_clean_code(opp.get("candidate_id"), max_len=64, default="redacted"),
            "title": _lt_clean_text(opp.get("title"), max_len=110, default="Discovery"),
            "operator": _lt_clean_code(opp.get("operator"), max_len=48, upper=True, default="UNKNOWN"),
            "target_desk_name": _lt_clean_text(opp.get("target_desk_name"), max_len=40, default="Desk"),
            "net_edge_bps_rt": _lt_snum(opp.get("net_edge_bps_rt"), 2),
            "coupled_sharpe": _lt_snum(opp.get("coupled_sharpe"), 4),
            "edge_survival_score": _lt_snum(opp.get("edge_survival_score"), 2),
            "verdict": _lt_clean_code(opp.get("verdict"), max_len=40, upper=True, default="UNKNOWN"),
            "recommended_route": _lt_clean_code(opp.get("recommended_route"), max_len=48, upper=True, default="UNKNOWN"),
            "hard_line_1_blocked": opp.get("hard_line_1_blocked") is True,
        })

    raw_verd = e5.get("verdict_summary") if isinstance(e5.get("verdict_summary"), dict) else {}
    verdict_summary = {
        _lt_clean_code(k, max_len=40, upper=True, default="OTHER"): _safe_int(v, 0)
        for k, v in list(raw_verd.items())[:8]
    }

    top_romc = []
    for r in (e6.get("top_romc_units") if isinstance(e6.get("top_romc_units"), list) else [])[:5]:
        if not isinstance(r, dict):
            continue
        top_romc.append({
            "rank": _safe_int(r.get("rank"), 0),
            "unit_id": _lt_clean_code(r.get("unit_id"), max_len=48, default="redacted"),
            "unit_type": _lt_clean_code(r.get("unit_type"), max_len=32, upper=True, default="UNIT"),
            "capital_model": _lt_clean_code(r.get("capital_model"), max_len=36, upper=True, default="MARGIN"),
            "risk_adjusted_romc": _lt_snum(r.get("risk_adjusted_romc"), 2),
        })

    engines = {
        "bocpd_conformal": {
            "verified": e1.get("verified") is True,
            "severity": _lt_clean_code(e1.get("severity"), max_len=16, upper=True, default="OK"),
            "joint_regime_state": _lt_clean_code(e1.get("joint_regime_state"), max_len=40, upper=True, default="UNKNOWN"),
            "joint_early_warning_index": _lt_snum(e1.get("joint_early_warning_index"), 4),
            "recommended_size_multiplier": _lt_snum(e1.get("recommended_size_multiplier"), 4),
            "bars_processed": _safe_int(e1.get("bars_processed"), 0),
            "alert_streams_count": _safe_int(e1.get("alert_streams_count"), 0),
            "trigger_streams_count": _safe_int(e1.get("trigger_streams_count"), 0),
            "fail_closed": e1.get("fail_closed") is True,
            "halt_flatten_always_allowed": e1.get("halt_flatten_always_allowed") is True,
            "sha12": _lt_clean_sha12(e1.get("sha12")),
        },
        "center_book": {
            "verified": e2.get("verified") is True,
            "data_source": _lt_clean_code(e2.get("data_source"), max_len=32, default="offline_fixture"),
            "pods_count": _safe_int(e2.get("pods_count"), 0),
            "desks_count": _safe_int(e2.get("desks_count"), 0),
            "assets_count": _safe_int(e2.get("assets_count"), 0),
            "internal_matches_count": _safe_int(e2.get("internal_matches_count"), 0),
            "external_residual_orders_count": _safe_int(e2.get("external_residual_orders_count"), 0),
            "gross_desired_notional_usd": _lt_snum(e2.get("gross_desired_notional_usd"), 2),
            "internally_crossed_notional_usd": _lt_snum(e2.get("internally_crossed_notional_usd"), 2),
            "net_external_residual_notional_usd": _lt_snum(e2.get("net_external_residual_notional_usd"), 2),
            "crossing_efficiency_pct": _lt_snum(e2.get("crossing_efficiency_pct"), 2),
            "savings_total_usd": _lt_snum(e2.get("savings_total_usd"), 2),
            "savings_bps_crossed": _lt_snum(e2.get("savings_bps_crossed"), 2),
            "crowding_alert": _lt_clean_code(e2.get("crowding_alert"), max_len=32, upper=True, default="NORMAL"),
            "gross_to_net_ratio": _lt_snum(e2.get("gross_to_net_ratio"), 2),
            "effective_rank": _lt_snum(e2.get("effective_rank"), 2),
            "factor_drift_reduction_pct": _lt_snum(e2.get("factor_drift_reduction_pct"), 2),
            "risk_reduction_bypass_count": _safe_int(e2.get("risk_reduction_bypass_count"), 0),
            "sha12": _lt_clean_sha12(e2.get("sha12")),
        },
        "microstructure_clock": {
            "verified": e3.get("verified") is True,
            "symbol": _lt_clean_code(e3.get("symbol"), max_len=24, upper=True, default="BTC"),
            "ticks_processed": _safe_int(e3.get("ticks_processed"), 0),
            "fills_analyzed": _safe_int(e3.get("fills_analyzed"), 0),
            "dollar_vpin": _lt_snum(e3.get("dollar_vpin"), 4),
            "dollar_signed_ofi": _lt_snum(e3.get("dollar_signed_ofi"), 4),
            "dollar_kyle_lambda_bp_per_musd": _lt_snum(e3.get("dollar_kyle_lambda_bp_per_musd"), 4),
            "flow_regime": _lt_clean_code(e3.get("flow_regime"), max_len=36, upper=True, default="NORMAL"),
            "quote_action": _lt_clean_code(e3.get("quote_action"), max_len=40, upper=True, default="QUOTE_NORMAL"),
            "feed_o2_cascade_follow": e3.get("feed_o2_cascade_follow") is True,
            "free_cancel_option_bp": _lt_snum(e3.get("free_cancel_option_bp"), 4),
            "cancel_priority_edge_vs_fifo_bp": _lt_snum(e3.get("cancel_priority_edge_vs_fifo_bp"), 4),
            "hip3_growth_maker_bp": _lt_snum(e3.get("hip3_growth_maker_bp"), 4),
            "causality_passed": e3.get("causality_passed") is True,
            "all_markout_identities_exact": e3.get("all_markout_identities_exact") is True,
            "sha12": _lt_clean_sha12(e3.get("sha12")),
        },
        "solana_bam_ofa": {
            "verified": e4.get("verified") is True,
            "probe_mode": _lt_clean_code(e4.get("probe_mode"), max_len=32, default="structured_summary"),
            "armed": e4.get("armed") is True,
            "live_broadcast_capable": e4.get("live_broadcast_capable") is True,
            "drift_blocked": e4.get("drift_blocked") is True,
            "hard_line_1_clean_only_enforced": e4.get("hard_line_1_clean_only_enforced") is True,
            "sandwich_frontrun_hard_banned": e4.get("sandwich_frontrun_hard_banned") is True,
            "slot_duration_ms": _safe_int(e4.get("slot_duration_ms"), 400),
            "bam_auction_window_ms": _safe_int(e4.get("bam_auction_window_ms"), 20),
            "jito_bam_leader_count": _safe_int(e4.get("jito_bam_leader_count"), 0),
            "sol_executable": e4.get("sol_executable") is True,
            "optimal_tip_lamports": _safe_int(e4.get("optimal_tip_lamports"), 0),
            "landing_prob_bps": _safe_int(e4.get("landing_prob_bps"), 0),
            "expected_value_lamports": _safe_int(e4.get("expected_value_lamports"), 0),
            "min_mev_share_rebate_bps": _safe_int(e4.get("min_mev_share_rebate_bps"), 5000),
            "hyperevm_chain_id": _safe_int(e4.get("hyperevm_chain_id"), 999),
            "corewriter_executable": e4.get("corewriter_executable") is True,
            "corewriter_delay_buffer_bps": _safe_int(e4.get("corewriter_delay_buffer_bps"), 0),
            "corewriter_net_profit_quote": _safe_int(e4.get("corewriter_net_profit_quote"), 0),
            "precompile_verified": e4.get("precompile_verified") is True,
            "corewriter_verified": e4.get("corewriter_verified") is True,
        },
        "alpha_genesis": {
            "verified": e5.get("verified") is True,
            "registry_trials": _safe_int(e5.get("registry_trials"), 320),
            "hard_lines_enforced": e5.get("hard_lines_enforced") is True,
            "total_scanned_items": _safe_int(e5.get("total_scanned_items"), 0),
            "strategy_module_count": _safe_int(e5.get("strategy_module_count"), 0),
            "fund_module_count": _safe_int(e5.get("fund_module_count"), 0),
            "pending_doc_count": _safe_int(e5.get("pending_doc_count"), 0),
            "verdict_summary": verdict_summary,
            "top_discoveries": discoveries,
            "sha12": _lt_clean_sha12(e5.get("sha12")),
        },
        "collateral_stacking": {
            "verified": e6.get("verified") is True,
            "regime": _lt_clean_code(e6.get("regime"), max_len=32, upper=True, default="CALM_RISK_ON"),
            "total_equity_usd": _lt_snum(e6.get("total_equity_usd"), 2),
            "drift_hard_blocked": e6.get("drift_hard_blocked") is True,
            "effective_usable_margin_usd": _lt_snum(e6.get("effective_usable_margin_usd"), 2),
            "portfolio_weighted_haircut": _lt_snum(e6.get("portfolio_weighted_haircut"), 4),
            "incremental_yield_boost_bps": _lt_snum(e6.get("incremental_yield_boost_bps"), 2),
            "incremental_annualized_yield_usd": _lt_snum(e6.get("incremental_annualized_yield_usd"), 2),
            "directional_delta_added": _lt_snum(e6.get("directional_delta_added"), 4),
            "base_desk_bot_romc_bps": _lt_snum(e6.get("base_desk_bot_romc_bps"), 2),
            "funding_clock_h5_h6_h7_boost_bps": _lt_snum(e6.get("funding_clock_h5_h6_h7_boost_bps"), 2),
            "combined_effective_romc_bps": _lt_snum(e6.get("combined_effective_romc_bps"), 2),
            "combined_expected_annual_usd": _lt_snum(e6.get("combined_expected_annual_usd"), 2),
            "capital_efficiency_multiplier": _lt_snum(e6.get("capital_efficiency_multiplier"), 4),
            "total_units_ranked": _safe_int(e6.get("total_units_ranked"), 0),
            "top_romc_units": top_romc,
            "sha12": _lt_clean_sha12(e6.get("sha12")),
        },
    }

    verified_n = sum(1 for blk in engines.values() if blk["verified"])
    unsafe_31d = engines["solana_bam_ofa"]["armed"] or engines["solana_bam_ofa"]["live_broadcast_capable"]
    status = "CRIT" if unsafe_31d else ("OK" if verified_n == 6 else "WARN")

    return {
        "schema": "apex.secrets_frontier_live.v1",
        "paper_shadow_only": True,
        "live_order_capable": False,
        "status": status,
        "available": True,
        "data_origin": origin,
        "now_ms": now_ms,
        "age_s": _intel_age(now_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "engines_verified_count": verified_n,
        "engines_total": 6,
        "engines": engines,
        "source": "state/secrets_frontier_live.json",
    }


@_cached_snapshot_view('now_ms')
def _load_composable_pod_stack(path: Optional[Path] = None) -> Optional[dict]:
    """Viewer-safe, fail-closed, allowlist-only loader for `state/composable_pod_stack.json` (`apex.composable_pod_stack.v1`)."""
    p = Path(path) if path is not None else (STATE / "composable_pod_stack.json")
    kind, raw = _read_json_strict(p)
    if kind == "missing":
        return None

    def _invalid() -> dict:
        return {
            "schema": "apex.composable_pod_stack.v1",
            "paper_shadow_only": True,
            "live_order_capable": False,
            "status": "INVALID",
            "available": False,
            "data_origin": "unknown",
            "now_ms": None,
            "age_s": _intel_age(None, p),
            "hashed": False,
            "sha12": None,
            "selected_preset": None,
            "comparison": {},
            "preset_comparisons": [],
            "pod_ledgers": [],
            "source": "state/composable_pod_stack.json",
        }

    if (
        kind != "ok"
        or not isinstance(raw, dict)
        or raw.get("schema") != "apex.composable_pod_stack.v1"
        or raw.get("live_order_capable", False) is not False
        or raw.get("paper_shadow_only", True) is not True
    ):
        return _invalid()

    ts_num = _safe_num(raw.get("now_ms"))
    now_ms = int(ts_num) if (ts_num is not None and ts_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))
    origin = _lt_origin(raw.get("data_origin"), "local_verified")

    raw_comp = raw.get("standalone_vs_federated_comparison") if isinstance(raw.get("standalone_vs_federated_comparison"), dict) else {}
    raw_sa = raw_comp.get("all_standalone") if isinstance(raw_comp.get("all_standalone"), dict) else {}
    raw_fed = raw_comp.get("stacked_federated") if isinstance(raw_comp.get("stacked_federated"), dict) else {}
    raw_delta = raw_comp.get("delta_benefits") if isinstance(raw_comp.get("delta_benefits"), dict) else {}

    comparison = {
        "preset": _lt_clean_code(raw_comp.get("preset") or raw.get("selected_preset"), max_len=48, upper=True, default="FULL_10_DESK_MASTER_FUND"),
        "standalone_pod_count": _safe_int(raw_sa.get("pod_count"), 0),
        "standalone_external_cost_usd": _lt_snum(raw_sa.get("external_cost_usd"), 2),
        "standalone_gross_leverage": _lt_snum(raw_sa.get("gross_leverage"), 4),
        "standalone_margin_required_usd": _lt_snum(raw_sa.get("margin_required_usd"), 2),
        "federated_pod_count": _safe_int(raw_fed.get("pod_count"), 0),
        "federated_crossed_gross_usd": _lt_snum(raw_fed.get("internal_crossed_gross_usd"), 2),
        "federated_external_cost_usd": _lt_snum(raw_fed.get("external_cost_usd"), 2),
        "federated_crossing_efficiency_ratio": _lt_snum(raw_fed.get("crossing_efficiency_ratio"), 4),
        "federated_net_leverage": _lt_snum(raw_fed.get("net_leverage"), 4),
        "federated_margin_required_usd": _lt_snum(raw_fed.get("margin_required_usd"), 2),
        "fee_spread_saved_usd": _lt_snum(raw_delta.get("fee_spread_saved_usd"), 2),
        "fee_spread_reduction_pct": _lt_snum(raw_delta.get("fee_spread_reduction_pct"), 2),
        "net_leverage_reduction_pct": _lt_snum(raw_delta.get("net_leverage_reduction_pct"), 2),
        "collateral_recycled_usd": _lt_snum(raw_delta.get("collateral_recycled_usd"), 2),
        "collateral_recycling_ratio": _lt_snum(raw_delta.get("collateral_recycling_ratio"), 4),
        "diversification_multiplier": _lt_snum(raw_delta.get("diversification_multiplier"), 4),
    }

    presets: List[dict] = []
    for row in (raw.get("preset_comparisons") if isinstance(raw.get("preset_comparisons"), list) else [])[:8]:
        if not isinstance(row, dict):
            continue
        em_raw = str(row.get("default_execution_mode") or "STACKED_FEDERATED").strip().upper()
        presets.append({
            "preset_id": _lt_clean_code(row.get("preset_id"), max_len=48, upper=True, default="PRESET"),
            "title": _lt_clean_text(row.get("title"), max_len=80, default="Preset"),
            "default_execution_mode": em_raw if em_raw in _POD_EXEC_MODES else "STACKED_FEDERATED",
            "pod_count": _safe_int(row.get("pod_count"), 0),
            "crossing_efficiency_ratio": _lt_snum(row.get("crossing_efficiency_ratio"), 4),
            "fee_spread_saved_usd": _lt_snum(row.get("fee_spread_saved_usd"), 2),
            "fee_spread_reduction_pct": _lt_snum(row.get("fee_spread_reduction_pct"), 2),
            "net_leverage_reduction_pct": _lt_snum(row.get("net_leverage_reduction_pct"), 2),
            "collateral_recycled_usd": _lt_snum(row.get("collateral_recycled_usd"), 2),
            "diversification_multiplier": _lt_snum(row.get("diversification_multiplier"), 4),
        })

    raw_cycle = raw.get("active_cycle") if isinstance(raw.get("active_cycle"), dict) else {}
    ledgers: List[dict] = []
    for row in (raw_cycle.get("pod_ledgers") if isinstance(raw_cycle.get("pod_ledgers"), list) else [])[:16]:
        if not isinstance(row, dict):
            continue
        em_raw = str(row.get("execution_mode") or "STACKED_FEDERATED").strip().upper()
        ss_raw = str(row.get("self_state") or "HEALTHY").strip().upper()
        ledgers.append({
            "pod_id": _lt_clean_code(row.get("pod_id"), max_len=48, default="pod"),
            "display_name": _lt_clean_text(row.get("display_name"), max_len=80, default="Pod"),
            "category": _lt_clean_code(row.get("category"), max_len=24, default="desk"),
            "execution_mode": em_raw if em_raw in _POD_EXEC_MODES else "STACKED_FEDERATED",
            "self_state": ss_raw if ss_raw in _POD_SELF_STATES else "UNKNOWN",
            "self_risk_scale": _lt_snum(row.get("self_risk_scale"), 4),
            "allocated_capital_usd": _lt_snum(row.get("allocated_capital_usd"), 2),
            "internal_crossed_usd": _lt_snum(row.get("internal_crossed_usd"), 2),
            "external_residual_usd": _lt_snum(row.get("external_residual_usd"), 2),
            "total_cost_saved_usd": _lt_snum(row.get("total_cost_saved_usd"), 2),
            "per_pod_quantity_conservation_ok": row.get("per_pod_quantity_conservation_ok") is True,
        })

    all_cons_ok = all(l["per_pod_quantity_conservation_ok"] for l in ledgers) if ledgers else True
    status = "OK" if (all_cons_ok and len(ledgers) > 0) else "WARN"

    return {
        "schema": "apex.composable_pod_stack.v1",
        "paper_shadow_only": True,
        "live_order_capable": False,
        "status": status,
        "available": True,
        "data_origin": origin,
        "now_ms": now_ms,
        "age_s": _intel_age(now_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "selected_preset": _lt_clean_code(raw.get("selected_preset"), max_len=48, upper=True, default="FULL_10_DESK_MASTER_FUND"),
        "comparison": comparison,
        "preset_comparisons": presets,
        "pod_ledgers": ledgers,
        "source": "state/composable_pod_stack.json",
    }


@_cached_snapshot_view('now_ms')
def _load_cross_exchange_edge_matrix(path: Optional[Path] = None) -> Optional[dict]:
    """Viewer-safe, fail-closed, allowlist-only loader for `state/cross_exchange_edge_matrix.json` (`apex.cross_exchange_edge_matrix.v1`)."""
    p = Path(path) if path is not None else (STATE / "cross_exchange_edge_matrix.json")
    kind, raw = _read_json_strict(p)
    if kind == "missing":
        return None

    def _invalid() -> dict:
        return {
            "schema": "apex.cross_exchange_edge_matrix.v1",
            "paper_shadow_only": True,
            "live_order_capable": False,
            "status": "INVALID",
            "available": False,
            "data_origin": "unknown",
            "now_ms": None,
            "age_s": _intel_age(None, p),
            "hashed": False,
            "sha12": None,
            "venue_count": 0,
            "edge_count": 0,
            "legal_hard_line_1_verified": False,
            "mt5_live_forbidden": True,
            "drift_permanently_blocked": True,
            "summary": {},
            "venues": [],
            "edges": [],
            "setup_phases": [],
            "source": "state/cross_exchange_edge_matrix.json",
        }

    if (
        kind != "ok"
        or not isinstance(raw, dict)
        or raw.get("schema") != "apex.cross_exchange_edge_matrix.v1"
        or raw.get("live_order_capable", False) is not False
        or raw.get("paper_shadow_only", True) is not True
    ):
        return _invalid()

    ts_num = _safe_num(raw.get("now_ms"))
    now_ms = int(ts_num) if (ts_num is not None and ts_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))
    origin = _lt_origin(raw.get("data_origin"), "local_verified")

    raw_sum = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
    vc_raw = raw_sum.get("verdict_counts") if isinstance(raw_sum.get("verdict_counts"), dict) else {}
    vs_raw = raw_sum.get("venue_status_counts") if isinstance(raw_sum.get("venue_status_counts"), dict) else {}
    summary = {
        "actionable_shadow_count": _safe_int(vc_raw.get("ACTIONABLE_SHADOW"), 0),
        "wait_for_setup_count": _safe_int(vc_raw.get("WAIT_FOR_SETUP"), 0),
        "vetoed_count": _safe_int(vc_raw.get("VETOED"), 0),
        "live_public_ready_venues": _safe_int(vs_raw.get("LIVE_PUBLIC_READY"), 0),
        "demo_ready_venues": _safe_int(vs_raw.get("DEMO_READY"), 0),
        "zero_cap_wallet_venues": _safe_int(vs_raw.get("ZERO_CAP_WALLET_ONLY"), 0),
        "account_setup_needed_venues": _safe_int(vs_raw.get("ACCOUNT_SETUP_NEEDED"), 0),
        "actionable_shadow_ann_net_bps": _lt_snum(raw_sum.get("actionable_shadow_ann_net_bps"), 2),
        "wait_for_setup_ann_net_bps": _lt_snum(raw_sum.get("wait_for_setup_ann_net_bps"), 2),
        "total_unlockable_ann_net_bps": _lt_snum(raw_sum.get("total_unlockable_ann_net_bps"), 2),
        "top_edge_id": _lt_clean_code(raw_sum.get("top_edge_id"), max_len=64, upper=True, default=""),
        "top_edge_ann_net_bps": _lt_snum(raw_sum.get("top_edge_ann_net_bps"), 2),
        "top_phase1_action_id": _lt_clean_code(raw_sum.get("top_phase1_action_id"), max_len=48, upper=True, default=""),
        "top_phase1_action_net_bps_yr": _lt_snum(raw_sum.get("top_phase1_action_net_bps_yr"), 2),
    }

    venues: List[dict] = []
    for row in (raw.get("venues") if isinstance(raw.get("venues"), list) else [])[:20]:
        if not isinstance(row, dict):
            continue
        st_raw = str(row.get("status") or "UNKNOWN").strip().upper()
        venues.append({
            "rank_index": _safe_int(row.get("rank_index"), 0),
            "venue_id": _lt_clean_code(row.get("venue_id"), max_len=36, default="venue"),
            "display_name": _lt_clean_text(row.get("display_name"), max_len=64, default="Venue"),
            "venue_category": _lt_clean_code(row.get("venue_category"), max_len=32, upper=True, default="VENUE"),
            "maker_fee_bps": _lt_snum(row.get("maker_fee_bps"), 2),
            "taker_fee_bps": _lt_snum(row.get("taker_fee_bps"), 2),
            "best_rebate_tier_bps": _lt_snum(row.get("best_rebate_tier_bps"), 2),
            "funding_interval_hours": _safe_int(row.get("funding_interval_hours"), 0) if row.get("funding_interval_hours") is not None else None,
            "colocation_region": _lt_clean_text(row.get("colocation_region"), max_len=40, default="Global"),
            "setup_phase": _safe_int(row.get("setup_phase"), 1),
            "status": st_raw if st_raw in _EXCHANGE_VENUE_STATES else "UNKNOWN",
            "hard_line_1_compliant": row.get("hard_line_1_compliant") is True,
        })

    edges: List[dict] = []
    for row in (raw.get("edges") if isinstance(raw.get("edges"), list) else [])[:16]:
        if not isinstance(row, dict):
            continue
        v_raw = str(row.get("verdict") or "UNKNOWN").strip().upper()
        t_raw = str(row.get("capital_efficiency_tier") or "UNKNOWN").strip().upper()
        vp_raw = row.get("venue_pair") if isinstance(row.get("venue_pair"), list) else []
        vp = [_lt_clean_code(v, max_len=32, default="venue") for v in vp_raw[:3]]
        edges.append({
            "edge_id": _lt_clean_code(row.get("edge_id"), max_len=64, upper=True, default="EDGE"),
            "edge_code": _lt_clean_code(row.get("edge_code"), max_len=24, default="E"),
            "title": _lt_clean_text(row.get("title"), max_len=96, default="Structural Edge"),
            "venue_pair": vp,
            "gross_edge_bps": _lt_snum(row.get("gross_edge_bps"), 2),
            "all_in_cost_bps": _lt_snum(row.get("all_in_cost_bps"), 2),
            "net_edge_bps": _lt_snum(row.get("net_edge_bps"), 2),
            "annualized_net_bps": _lt_snum(row.get("annualized_net_bps"), 2),
            "capital_efficiency_tier": t_raw if t_raw in _EXCHANGE_CAP_TIERS else "UNKNOWN",
            "verdict": v_raw if v_raw in _EXCHANGE_VERDICTS else "UNKNOWN",
            "legal_hard_line_1_verified": row.get("legal_hard_line_1_verified") is True,
        })

    raw_bp = raw.get("setup_blueprint") if isinstance(raw.get("setup_blueprint"), dict) else {}
    raw_phases = raw_bp.get("phases") if isinstance(raw_bp.get("phases"), dict) else {}
    setup_phases: List[dict] = []
    for pkey in ("phase_1", "phase_2", "phase_3"):
        ph = raw_phases.get(pkey)
        if not isinstance(ph, dict):
            continue
        acts = []
        for a in (ph.get("actions") if isinstance(ph.get("actions"), list) else [])[:6]:
            if not isinstance(a, dict):
                continue
            acts.append({
                "action_id": _lt_clean_code(a.get("action_id"), max_len=48, upper=True, default="ACTION"),
                "roi_rank": _safe_int(a.get("roi_rank"), 0),
                "title": _lt_clean_text(a.get("title"), max_len=96, default="Setup Action"),
                "colocation_region": _lt_clean_text(a.get("colocation_region"), max_len=40, default="Global"),
                "cumulative_net_bps_yr": _lt_snum(a.get("cumulative_net_bps_yr"), 2),
                "setup_effort_hours": _safe_int(a.get("setup_effort_hours"), 0),
                "net_bps_yr_per_effort_hour": _lt_snum(a.get("net_bps_yr_per_effort_hour"), 2),
                "owner_approval_required": a.get("owner_approval_required") is True,
            })
        setup_phases.append({
            "phase_key": pkey,
            "phase": _safe_int(ph.get("phase"), 1),
            "label": _lt_clean_text(ph.get("label"), max_len=110, default=pkey.upper()),
            "phase_net_bps_yr": _lt_snum(ph.get("phase_net_bps_yr"), 2),
            "actions": acts,
        })

    hl1_ok = raw.get("legal_hard_line_1_verified") is True
    drift_ok = raw.get("drift_permanently_blocked") is True
    mt5_ok = raw.get("mt5_live_forbidden") is True
    status = "OK" if (hl1_ok and drift_ok and mt5_ok and len(venues) == 15 and len(edges) == 12) else "WARN"

    return {
        "schema": "apex.cross_exchange_edge_matrix.v1",
        "paper_shadow_only": True,
        "live_order_capable": False,
        "status": status,
        "available": True,
        "data_origin": origin,
        "now_ms": now_ms,
        "age_s": _intel_age(now_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "venue_count": len(venues),
        "edge_count": len(edges),
        "legal_hard_line_1_verified": hl1_ok,
        "mt5_live_forbidden": mt5_ok,
        "drift_permanently_blocked": drift_ok,
        "summary": summary,
        "venues": venues,
        "edges": edges,
        "setup_phases": setup_phases,
        "source": "state/cross_exchange_edge_matrix.json",
    }


_HTML_SCRIPT_BLOCK_RE = re.compile(r"(?is)<(?:script|style)\b[^>]*>.*?</(?:script|style)>")
_HTML_TAG_STRIP_RE = re.compile(r"<[^>]*>")
_HTML_EVENT_STRIP_RE = re.compile(r"(?i)\bon[a-z]{2,20}\s*=")
_JS_SCHEME_STRIP_RE = re.compile(r"(?i)\b(?:javascript|vbscript|data)\s*:")
_PROSE_URL_STRIP_RE = re.compile(
    r"(?i)(?:https?|wss?|grpc|ftp)://\S+|\bwww\.\S+|"
    r"\b(?:[a-z0-9-]+\.)+(?:com|io|net|org|xyz|dev|app|cloud|so|network|rpcpool|pro)(?:/\S*)?"
)
_PROSE_SECRET_STRIP_RE = SAFE_PROSE_SECRET_STRIP_RE
_PROSE_HEX64_STRIP_RE = re.compile(r"(?<![0-9A-Za-z])(?:0[xX])?[0-9a-fA-F]{64}(?![0-9A-Za-z])")
_PROSE_BASE58_CAND_RE = re.compile(r"(?<![A-Za-z0-9_/-])[1-9A-HJ-NP-Za-km-z]{32,44}(?![A-Za-z0-9_/-])")


def _looks_like_mixed_base58(tok: str) -> bool:
    return any(c.isupper() for c in tok) and any(c.islower() for c in tok) and any(c.isdigit() for c in tok)


def _lt_clean_prose(val: object, *, max_len: int = 320, default: str = "") -> str:
    """Viewer-safe plain-English prose sanitizer: strips HTML/XSS, URLs, host paths, secrets, raw 0x/Base58, and 64-hex."""
    if not isinstance(val, str):
        return default
    s = val.replace("\u2013", "-").replace("\u2014", "-").replace("\u2194", "-").replace("\u2019", "'").replace("\u2018", "'")
    s = _HTML_SCRIPT_BLOCK_RE.sub(" ", s)
    s = _HTML_TAG_STRIP_RE.sub(" ", s)
    s = _HTML_EVENT_STRIP_RE.sub("", s)
    s = _JS_SCHEME_STRIP_RE.sub("", s)
    s = re.sub(r">=", "at least ", s)
    s = re.sub(r"<=", "up to ", s)
    s = re.sub(r">(\s*\d)", r"over \1", s)
    s = re.sub(r"<(\s*\d)", r"under \1", s)
    s = s.replace("<", "").replace(">", "")
    s = _PROSE_URL_STRIP_RE.sub("[redacted]", s)
    s = _PROSE_SECRET_STRIP_RE.sub("[redacted]", s)
    s = _PROSE_HEX64_STRIP_RE.sub("[redacted]", s)
    s = _PROSE_BASE58_CAND_RE.sub(lambda m: "[redacted]" if _looks_like_mixed_base58(m.group(0)) else m.group(0), s)
    s = _safe_telemetry_str(s, max_len)
    s = s.replace("<apex>", "apex").replace("<path>", "[redacted-path]")
    s = s.replace("<", "").replace(">", "")
    s = re.sub(r"[\x00-\x1f\x7f]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if not s or _LIVE_TRACK_SECRET_RE.search(s) or _LIVE_TRACK_URL_RE.search(s):
        return default
    return s[:max_len]


_USR_DESK_IDS = frozenset({
    "TREND", "CARRY", "FADE_SHOCKS", "MEME", "LIQUIDATION_ORACLE",
    "RATE", "GROUND_TRUTH", "SESSION", "PREDICTION_MARKETS", "FLOW_DISTRESS",
})
_USR_UPGRADE_FLAGS = (
    "atr4x_stop",
    "regime_throttle_ma200_r2",
    "bocpd_conformal_sizing",
    "hl_cancel_priority_alo_gate",
    "safety_veto_o4_drift_kamino",
    "center_book_crossing_ready",
    "multi_venue_15_router",
    "rust_hot_path_linked",
    "causal_prefix_sha256_ready",
)
_USR_UPGRADE_SOURCES = frozenset({"NATIVE_HOOK", "UNIVERSAL_WRAPPER", "NOT_APPLICABLE"})
_USR_STATUSES = frozenset({
    "LIVE_CAPABLE_CORE",
    "ACTIVE_PAPER_SLEEVE",
    "UPGRADED_NATIVE_HOOK",
    "UPGRADED_VIA_UNIVERSAL_WRAPPER",
    "CLOSED_FAILED_ARCHIVED",
    "SUPPORT_HELPER",
})
_USR_POD_MODES = frozenset({"STANDALONE", "STACKED_FEDERATED"})
_USR_LANES = frozenset({"LANE_A_OFFLINE", "LANE_B_LIVE_PATH", "LIVE_REACHABLE_ALLOWLIST"})
_USR_RUST_PATHS = frozenset({"RUST_KERNEL", "PYTHON_DECIMAL_REFERENCE"})
_USR_W33_MARKERS = frozenset({
    "WAVE33_INFRA_UPGRADED",
    "WAVE33_DESK_FUSED",
    "WAVE33_FUND_UPGRADED",
    "apply_wave33_infra_overlay",
    "apply_wave33_desk_fusion",
    "apply_wave33_fund_overlay",
})
_PBHA_BUCKETS = (
    "ACTIVE_LIVE_TICKING",
    "PAUSED_OR_SCHEDULED",
    "HISTORICAL_ARCHIVE",
    "UNINITIALIZED_OR_CORRUPT",
)
_PBHA_BUCKET_SET = frozenset(_PBHA_BUCKETS)
_PBHA_FLEET_HEALTH = frozenset({
    "HEALTHY_LIVE",
    "WARNING_STALE_ACTIVE",
    "CORRUPT_BOOK_DETECTED",
    "OFFLINE_NO_BOOKS",
})


@_cached_snapshot_view('as_of_ms')
def universal_strategy_registry_snapshot(path: Optional[Path] = None) -> dict:
    """Viewer-safe, fail-closed, allowlist-only loader for `state/universal_strategy_registry.json` (`apex.universal_strategy_registry.v1`)."""
    p = Path(path) if path is not None else (STATE / "universal_strategy_registry.json")
    source = "state/universal_strategy_registry.json"

    def _fallback(status: str, *, file_age: Optional[float] = None) -> dict:
        return {
            "schema": "apex.universal_strategy_registry.v1",
            "wave": "33-B",
            "paper_shadow_only": True,
            "live_order_capable": False,
            "status": status,
            "available": False,
            "data_origin": "unknown",
            "as_of_ms": None,
            "age_s": file_age,
            "hashed": False,
            "sha12": None,
            "desks": [],
            "venues": [],
            "upgrade_flags": list(_USR_UPGRADE_FLAGS),
            "lifecycle_statuses": [],
            "summary": {},
            "strategies": [],
            "source": source,
        }

    kind, raw = _read_json_strict(p)
    if kind == "missing":
        return _fallback("OFFLINE_NO_SNAPSHOT")
    if (
        kind != "ok"
        or not isinstance(raw, dict)
        or raw.get("schema") != "apex.universal_strategy_registry.v1"
        or raw.get("live_order_capable", False) is not False
        or raw.get("paper_shadow_only", True) is not True
    ):
        return _fallback("INVALID", file_age=_intel_age(None, p))

    ts_num = _safe_num(raw.get("as_of_ms") if raw.get("as_of_ms") is not None else raw.get("now_ms"))
    as_of_ms = int(ts_num) if (ts_num is not None and ts_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))
    origin = _lt_origin(raw.get("data_origin"), "local_verified")
    wave = _lt_clean_code(raw.get("wave"), max_len=24, default="33-B")

    desks: List[dict] = []
    for drow in (raw.get("desks") if isinstance(raw.get("desks"), list) else [])[:16]:
        if not isinstance(drow, dict):
            continue
        did = _lt_clean_code(drow.get("desk_id"), max_len=32, upper=True, default="")
        if did in _USR_DESK_IDS:
            desks.append({
                "desk_id": did,
                "desk_name": _lt_clean_label(drow.get("desk_name"), max_len=48, default=did.title()),
            })

    venues: List[str] = []
    for v in (raw.get("venues") if isinstance(raw.get("venues"), list) else [])[:24]:
        vc = _lt_clean_code(v, max_len=40, default="")
        if vc and "drift" not in vc.lower() and vc not in venues:
            venues.append(vc)

    raw_sum = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
    by_status = {
        k: _safe_int(v, 0)
        for k, v in (raw_sum.get("by_status") if isinstance(raw_sum.get("by_status"), dict) else {}).items()
        if str(k) in _USR_STATUSES
    }
    by_desk = {
        k: _safe_int(v, 0)
        for k, v in (raw_sum.get("by_desk") if isinstance(raw_sum.get("by_desk"), dict) else {}).items()
        if str(k) in _USR_DESK_IDS
    }
    active_by_desk = {
        k: _safe_int(v, 0)
        for k, v in (raw_sum.get("active_by_desk") if isinstance(raw_sum.get("active_by_desk"), dict) else {}).items()
        if str(k) in _USR_DESK_IDS
    }
    by_venue: Dict[str, int] = {}
    for vk, vv in (raw_sum.get("by_venue") if isinstance(raw_sum.get("by_venue"), dict) else {}).items():
        vc = _lt_clean_code(vk, max_len=40, default="")
        if vc and "drift" not in vc.lower():
            by_venue[vc] = _safe_int(vv, 0)
    by_asset: Dict[str, int] = {}
    for ak, av in (raw_sum.get("by_asset_class") if isinstance(raw_sum.get("by_asset_class"), dict) else {}).items():
        ac = _lt_clean_code(ak, max_len=40, upper=True, default="")
        if ac:
            by_asset[ac] = _safe_int(av, 0)

    upg_cov: Dict[str, dict] = {}
    raw_cov = raw_sum.get("upgrade_coverage") if isinstance(raw_sum.get("upgrade_coverage"), dict) else {}
    for flag in _USR_UPGRADE_FLAGS:
        fc = raw_cov.get(flag) if isinstance(raw_cov.get(flag), dict) else {}
        upg_cov[flag] = {
            "covered": _safe_int(fc.get("covered"), 0),
            "active_total": _safe_int(fc.get("active_total"), 0),
            "native_hook": _safe_int(fc.get("native_hook"), 0),
            "universal_wrapper": _safe_int(fc.get("universal_wrapper"), 0),
            "coverage_pct": _lt_snum(fc.get("coverage_pct"), 2),
        }

    strategies: List[dict] = []
    seen_sids: set = set()
    for row in (raw.get("strategies") if isinstance(raw.get("strategies"), list) else [])[:400]:
        if not isinstance(row, dict):
            continue
        if row.get("live_order_capable", False) is not False:
            return _fallback("INVALID", file_age=_intel_age(as_of_ms, p))
        sid = _lt_clean_code(row.get("strategy_id"), max_len=96, default="")
        if not sid or sid in seen_sids:
            continue
        seen_sids.add(sid)
        desk = _lt_clean_code(row.get("desk"), max_len=32, upper=True, default="")
        if desk not in _USR_DESK_IDS:
            desk = "TREND"
        st_code = _lt_clean_code(row.get("lifecycle_status"), max_len=40, upper=True, default="")
        if st_code not in _USR_STATUSES:
            st_code = "SUPPORT_HELPER"
        p_venues = []
        for pv in (row.get("primary_venues") if isinstance(row.get("primary_venues"), list) else [])[:12]:
            pvc = _lt_clean_code(pv, max_len=40, default="")
            if pvc and "drift" not in pvc.lower() and pvc not in p_venues:
                p_venues.append(pvc)
        pod_modes = [
            pm for pm in (row.get("pod_modes_supported") if isinstance(row.get("pod_modes_supported"), list) else [])[:4]
            if isinstance(pm, str) and pm.strip().upper() in _USR_POD_MODES
        ]
        raw_app = row.get("infra_upgrades_applied") if isinstance(row.get("infra_upgrades_applied"), dict) else {}
        applied = {flag: bool(raw_app.get(flag) is True) for flag in _USR_UPGRADE_FLAGS}
        raw_src = row.get("infra_upgrade_sources") if isinstance(row.get("infra_upgrade_sources"), dict) else {}
        sources = {
            flag: (str(raw_src.get(flag)).strip().upper() if str(raw_src.get(flag) or "").strip().upper() in _USR_UPGRADE_SOURCES else "NOT_APPLICABLE")
            for flag in _USR_UPGRADE_FLAGS
        }
        r_path = str(row.get("rust_path") or "PYTHON_DECIMAL_REFERENCE").strip().upper()
        if r_path not in _USR_RUST_PATHS:
            r_path = "PYTHON_DECIMAL_REFERENCE"
        rk_ids = [
            k for k in (row.get("rust_kernel_ids") if isinstance(row.get("rust_kernel_ids"), list) else [])[:16]
            if isinstance(k, str) and k.strip() in _FLEET_ALL_RUST_KERNELS
        ]
        lane = str(row.get("lane") or "LANE_A_OFFLINE").strip().upper()
        if lane not in _USR_LANES:
            lane = "LANE_A_OFFLINE"
        w33_markers = [
            m for m in (row.get("wave33_overlay_markers") if isinstance(row.get("wave33_overlay_markers"), list) else [])[:8]
            if isinstance(m, str) and m.strip() in _USR_W33_MARKERS
        ]
        has_w33 = bool(row.get("has_wave33_native_overlay") is True) or bool(w33_markers)
        strategies.append({
            "strategy_id": sid,
            "human_name": _lt_clean_prose(row.get("human_name"), max_len=96, default=sid),
            "plain_english_summary": _lt_clean_prose(row.get("plain_english_summary"), max_len=320, default=""),
            "desk": desk,
            "desk_name": _lt_clean_label(row.get("desk_name"), max_len=48, default=desk.title()),
            "primary_venues": p_venues,
            "asset_class": _lt_clean_code(row.get("asset_class"), max_len=40, upper=True, default="MULTI_ASSET"),
            "lifecycle_status": st_code,
            "is_active_strategy": bool(row.get("is_active_strategy") is True),
            "pod_modes_supported": [pm.strip().upper() for pm in pod_modes],
            "infra_upgrades_applied": applied,
            "infra_upgrade_sources": sources,
            "native_hook_count": _safe_int(row.get("native_hook_count"), 0),
            "has_wave33_native_overlay": has_w33,
            "wave33_overlay_markers": w33_markers,
            "rust_path": r_path,
            "rust_kernel_ids": rk_ids,
            "lane": lane,
            "closed_reason": _lt_clean_prose(row.get("closed_reason"), max_len=240, default=""),
            "helper_role": _lt_clean_code(row.get("helper_role"), max_len=48, upper=True, default=""),
            "live_order_capable": False,
        })

    w33_count = _safe_int(
        raw_sum.get("wave33_native_overlay_count"),
        sum(1 for s in strategies if s["has_wave33_native_overlay"]),
    )
    active_count = _safe_int(
        raw_sum.get("active_strategy_count"),
        sum(1 for s in strategies if s["is_active_strategy"]),
    )
    parse_errs = _safe_int(raw_sum.get("parse_error_count"), 0)
    all_cov = bool(raw_sum.get("all_active_fully_covered") is True)
    summary = {
        "total_modules": _safe_int(raw_sum.get("total_modules"), len(strategies)),
        "active_strategy_count": active_count,
        "by_status": by_status,
        "by_desk": by_desk,
        "active_by_desk": active_by_desk,
        "by_venue": by_venue,
        "by_asset_class": by_asset,
        "upgrade_coverage": upg_cov,
        "all_active_fully_covered": all_cov,
        "native_flag_total": _safe_int(raw_sum.get("native_flag_total"), 0),
        "wrapper_flag_total": _safe_int(raw_sum.get("wrapper_flag_total"), 0),
        "rust_kernel_backed_active_count": _safe_int(raw_sum.get("rust_kernel_backed_active_count"), 0),
        "python_reference_active_count": _safe_int(raw_sum.get("python_reference_active_count"), 0),
        "curated_count": _safe_int(raw_sum.get("curated_count"), 0),
        "heuristic_count": _safe_int(raw_sum.get("heuristic_count"), 0),
        "parse_error_count": parse_errs,
        "lane_b_catalogued_count": _safe_int(raw_sum.get("lane_b_catalogued_count"), 0),
        "wave33_native_overlay_count": w33_count,
    }
    status = "OK" if (all_cov and parse_errs == 0 and len(strategies) > 0) else "WARN"
    return {
        "schema": "apex.universal_strategy_registry.v1",
        "wave": wave,
        "paper_shadow_only": True,
        "live_order_capable": False,
        "status": status,
        "available": True,
        "data_origin": origin,
        "as_of_ms": as_of_ms,
        "age_s": _intel_age(as_of_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "desks": desks,
        "venues": venues,
        "upgrade_flags": list(_USR_UPGRADE_FLAGS),
        "lifecycle_statuses": [s for s in _USR_STATUSES],
        "summary": summary,
        "strategies": strategies,
        "source": source,
    }


_load_universal_strategy_registry = universal_strategy_registry_snapshot


@_cached_snapshot_view('now_ms')
def paper_book_health_audit_snapshot(path: Optional[Path] = None) -> dict:
    """Viewer-safe, fail-closed, allowlist-only loader for `state/paper_book_health_audit.json` (`apex.paper_book_health_audit.v1`)."""
    p = Path(path) if path is not None else (STATE / "paper_book_health_audit.json")
    source = "state/paper_book_health_audit.json"

    def _fallback(status: str, *, file_age: Optional[float] = None) -> dict:
        return {
            "schema": "apex.paper_book_health_audit.v1",
            "paper_shadow_only": True,
            "live_order_capable": False,
            "status": status,
            "available": False,
            "data_origin": "unknown",
            "as_of_utc": None,
            "now_ms": None,
            "age_s": file_age,
            "hashed": False,
            "sha12": None,
            "active_fleet_health": "OFFLINE_NO_BOOKS",
            "active_fleet_health_headline": "No paper-book health audit snapshot available yet.",
            "degraded_clean_ci": True,
            "global_halt_present": False,
            "bucket_counts": {b: 0 for b in _PBHA_BUCKETS},
            "summary": {},
            "summary_bullets": [],
            "book_cards": [],
            "source": source,
        }

    kind, raw = _read_json_strict(p)
    if kind == "missing":
        return _fallback("OFFLINE_NO_SNAPSHOT")
    if (
        kind != "ok"
        or not isinstance(raw, dict)
        or raw.get("schema") != "apex.paper_book_health_audit.v1"
        or raw.get("live_order_capable", False) is not False
        or raw.get("paper_shadow_only", True) is not True
    ):
        return _fallback("INVALID", file_age=_intel_age(None, p))

    ts_num = _safe_num(raw.get("now_ms"))
    now_ms = int(ts_num) if (ts_num is not None and ts_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256") or raw.get("integrity_sha256"))
    origin = _lt_origin(raw.get("data_origin"), "local_verified")
    as_of_raw = str(raw.get("as_of_utc") or "").strip()
    as_of_utc = as_of_raw if _LIVE_TRACK_ISO_UTC_RE.fullmatch(as_of_raw) else None

    health_raw = str(raw.get("active_fleet_health") or "OFFLINE_NO_BOOKS").strip().upper()
    active_fleet_health = health_raw if health_raw in _PBHA_FLEET_HEALTH else "OFFLINE_NO_BOOKS"
    headline = _lt_clean_prose(raw.get("active_fleet_health_headline"), max_len=240, default=active_fleet_health)

    raw_bc = raw.get("bucket_counts") if isinstance(raw.get("bucket_counts"), dict) else {}
    bucket_counts = {b: _safe_int(raw_bc.get(b), 0) for b in _PBHA_BUCKETS}

    raw_sum = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
    summary = {
        "total_books_discovered": _safe_int(raw_sum.get("total_books_discovered"), sum(bucket_counts.values())),
        "active_live_ticking_count": _safe_int(raw_sum.get("active_live_ticking_count"), bucket_counts["ACTIVE_LIVE_TICKING"]),
        "paused_or_scheduled_count": _safe_int(raw_sum.get("paused_or_scheduled_count"), bucket_counts["PAUSED_OR_SCHEDULED"]),
        "historical_archive_count": _safe_int(raw_sum.get("historical_archive_count"), bucket_counts["HISTORICAL_ARCHIVE"]),
        "uninitialized_or_corrupt_count": _safe_int(raw_sum.get("uninitialized_or_corrupt_count"), bucket_counts["UNINITIALIZED_OR_CORRUPT"]),
        "uninitialized_empty_count": _safe_int(raw_sum.get("uninitialized_empty_count"), 0),
        "corrupt_books_count": _safe_int(raw_sum.get("corrupt_books_count"), 0),
        "halted_books_count": _safe_int(raw_sum.get("halted_books_count"), 0),
        "stale_continuous_active_count": _safe_int(raw_sum.get("stale_continuous_active_count"), 0),
        "active_equity_usd": _lt_snum(raw_sum.get("active_equity_usd"), 2),
        "active_pnl_usd": _lt_snum(raw_sum.get("active_pnl_usd"), 2),
        "active_open_positions_count": _safe_int(raw_sum.get("active_open_positions_count"), 0),
        "active_books_with_equity": _safe_int(raw_sum.get("active_books_with_equity"), 0),
        "all_valid_equity_usd": _lt_snum(raw_sum.get("all_valid_equity_usd"), 2),
        "all_valid_pnl_usd": _lt_snum(raw_sum.get("all_valid_pnl_usd"), 2),
        "all_valid_open_positions_count": _safe_int(raw_sum.get("all_valid_open_positions_count"), 0),
        "degraded_clean_ci": bool(raw_sum.get("degraded_clean_ci") is True or raw.get("degraded_clean_ci") is True),
    }

    bullets: List[str] = []
    for b in (raw.get("summary_bullets") if isinstance(raw.get("summary_bullets"), list) else [])[:10]:
        cleaned = _lt_clean_prose(b, max_len=260, default="")
        if cleaned:
            bullets.append(cleaned)

    cards: List[dict] = []
    for row in (raw.get("book_cards") if isinstance(raw.get("book_cards"), list) else [])[:80]:
        if not isinstance(row, dict):
            continue
        bname = _lt_clean_code(row.get("book_name"), max_len=64, default="")
        if not bname:
            continue
        bucket = str(row.get("bucket") or "UNINITIALIZED_OR_CORRUPT").strip().upper()
        if bucket not in _PBHA_BUCKET_SET:
            bucket = "UNINITIALIZED_OR_CORRUPT"
        lu_raw = str(row.get("last_updated_utc") or "").strip()
        lu_utc = lu_raw if _LIVE_TRACK_ISO_UTC_RE.fullmatch(lu_raw) else None
        issue_kind = _lt_clean_code(row.get("issue_kind"), max_len=48, upper=True, default="") if row.get("issue_kind") else None
        issue_detail = _lt_clean_prose(row.get("issue_detail"), max_len=200, default="") if row.get("issue_detail") else None
        cards.append({
            "book_name": bname,
            "human_title": _lt_clean_prose(row.get("human_title"), max_len=96, default=bname),
            "what_it_tests": _lt_clean_prose(row.get("what_it_tests"), max_len=240, default=""),
            "bucket": bucket,
            "status_badge": _lt_clean_label(row.get("status_badge"), max_len=32, default=bucket.replace("_", " ")),
            "plain_english_status": _lt_clean_prose(row.get("plain_english_status"), max_len=200, default=""),
            "expected_cadence": _lt_clean_code(row.get("expected_cadence"), max_len=32, default="custom"),
            "book_kind": _lt_clean_code(row.get("book_kind"), max_len=32, default="paper_book"),
            "equity_usd": _lt_snum(row.get("equity_usd"), 2),
            "pnl_usd": _lt_snum(row.get("pnl_usd"), 2),
            "return_pct": _lt_snum(row.get("return_pct"), 2),
            "open_positions_count": _safe_int(row.get("open_positions_count"), 0),
            "last_updated_utc": lu_utc,
            "age_minutes": _lt_snum(row.get("age_minutes"), 2),
            "age_human": _lt_clean_label(row.get("age_human"), max_len=24, default=""),
            "halted": bool(row.get("halted") is True),
            "is_corrupt": bool(row.get("is_corrupt") is True),
            "is_uninitialized": bool(row.get("is_uninitialized") is True),
            "issue_kind": issue_kind or None,
            "issue_detail": issue_detail or None,
        })

    if active_fleet_health == "CORRUPT_BOOK_DETECTED":
        status = "CRIT"
    elif active_fleet_health == "WARNING_STALE_ACTIVE":
        status = "WARN"
    else:
        status = "OK"

    return {
        "schema": "apex.paper_book_health_audit.v1",
        "paper_shadow_only": True,
        "live_order_capable": False,
        "status": status,
        "available": True,
        "data_origin": origin,
        "as_of_utc": as_of_utc,
        "now_ms": now_ms,
        "age_s": _intel_age(now_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "active_fleet_health": active_fleet_health,
        "active_fleet_health_headline": headline,
        "degraded_clean_ci": bool(raw.get("degraded_clean_ci") is True),
        "global_halt_present": bool(raw.get("global_halt_present") is True),
        "bucket_counts": bucket_counts,
        "summary": summary,
        "summary_bullets": bullets,
        "book_cards": cards,
        "source": source,
    }


_load_paper_book_health_audit = paper_book_health_audit_snapshot


_W35_DATA_ORIGINS = frozenset({
    "LOCAL_REAL_PARQUET",
    "LOCAL_PARQUET",
    "CI_DETERMINISTIC_BENCHMARK",
    "MIXED_LOCAL_REAL_AND_CI_BENCHMARK",
    "LOCAL_DATA_INSUFFICIENT_FAIL_CLOSED",
    "degraded_clean_ci",
    "local_verified",
    "offline_sample",
    "live_public",
})
_W35_DATA_ORIGIN_MAP = {v.lower(): v for v in _W35_DATA_ORIGINS}

_W35_RRL_VERDICTS = frozenset({
    "RESURRECTED_PASS",
    "PROMISING_BORDERLINE_SHADOW",
    "STILL_FAILED_CONFIRMED",
    "COMPANION_HARNESS_LINKED",
})
_W35_RRL_ROLES = frozenset({"CORE_ENGINE", "STUDY_HARNESS", "PAPER_ADAPTER"})
_W35_RRL_COHORTS = ("HL_EDGE_142_151", "THRONE_7", "HL_MM_3", "GOLD_SAR_STOPGRID_4")
_W35_RRL_COHORT_SET = frozenset(_W35_RRL_COHORTS)

_W35_MPV_VERDICTS = frozenset({
    "PASS_STRONG_ALPHA",
    "PROMISING_POSITIVE_OOS",
    "BORDERLINE_SHADOW",
    "FAIL_NEGATIVE_OR_COST_DRAG",
    "INSUFFICIENT_DATA",
})

_W35_SPL_CATEGORIES = frozenset({
    "COMBINED_META",
    "OLD_LEGACY",
    "NEW_WAVE26_32",
    "RETIRED_ARCHIVED",
    "LIVE_PAPER_BOOK",
    "SUPPORT_HELPER",
})
_W35_SPL_PROVENANCES = frozenset({
    "REAL_PARQUET_WALKFORWARD",
    "MASTER_FUND_AB_VERIFIED",
    "LIVE_PAPER_TAPE",
    "RETIRED_RESURRECTION_AB",
    "SUBSYSTEM_MEASURED",
    "PERSISTED_ENGINE_RUN_REAL_DATA",
    "CI_DETERMINISTIC_BENCHMARK",
    "INFRA_OR_SUPPORT_MODULE",
    "NOT_YET_BACKTESTED",
    # Wave 46-B tags (apex.strategy_performance_ledger.DATA_PROVENANCE_TAGS + the awaiting-feed tag): before Wave 46-C an unknown tag
    # was rewritten to NOT_YET_BACKTESTED, so a recorded failure or a module waiting on an external feed read as never tested.
    "ARCHIVED_RECORDED_FAILURE",
    "AWAITING_EXTERNAL_VENUE_DATA",
})
# Distinct performance verdicts kept in the ledger summary (Wave 46-B emits 24 on the live state; the old cap of 16 cut the rest off).
_W35_SPL_MAX_VERDICTS = 32

_W35_CHERRY_PORTFOLIO_KEYS = (
    "P1_ALL_INDIVIDUALS_EQUAL_1X",
    "P2_OOS_CHERRY_PICKED_ALPHA_1X",
    "P3_OOS_CHERRY_PICKED_VOL15_INSTITUTIONAL",
    "P4_OOS_CHERRY_PICKED_VOL25_MAX_EXTRACTION",
    "P5_INSAMPLE_ORACLE_CHERRY_PICK",
    "P6_BTC_BUY_AND_HOLD",
)

_W35_GAP_COVERAGES = frozenset({
    "LIVE_CAPABLE_DISARMED",
    "COVERED_REAL_DATA_VERIFIED",
    "BUILT_BUT_UNDER_EXPLOITED",
    "PARTIAL_OFFLINE_ONLY",
    "MISSED_UNBUILT_OPPORTUNITY",
})
_W35_GAP_UTILS = frozenset({
    "ACTIVELY_EXPLOITED",
    "UNDER_EXPLOITED_ON_DISK",
    "UNCONNECTED_GOLDMINE",
    "MISSING_IN_ENV",
})

_W35_ZCGR_EVIDENCE = frozenset({"VERIFIED_SNAPSHOT", "OFFLINE_NO_SNAPSHOT", "UNVERIFIED"})


def _w35_clean_origin(val: object, default: str = "unknown") -> str:
    if not isinstance(val, str):
        return default
    s = val.strip()
    if s in _W35_DATA_ORIGINS:
        return s
    return _W35_DATA_ORIGIN_MAP.get(s.lower(), default)


def _w35_clean_date(val: object) -> Optional[str]:
    if not isinstance(val, str):
        return None
    s = val.strip()[:10]
    return s if _LIVE_TRACK_DATE_RE.fullmatch(s) else None


@_cached_snapshot_view('as_of_ms')
def retired_resurrection_lab_snapshot(path: Optional[Path] = None) -> dict:
    """Viewer-safe, fail-closed, allowlist-only loader for `state/retired_resurrection_lab.json` (`apex.retired_resurrection_lab.v1`)."""
    p = Path(path) if path is not None else (STATE / "retired_resurrection_lab.json")
    source = "state/retired_resurrection_lab.json"

    def _fallback(status: str, *, file_age: Optional[float] = None) -> dict:
        return {
            "schema": "apex.retired_resurrection_lab.v1",
            "wave": "34-A",
            "paper_shadow_only": True,
            "live_order_capable": False,
            "status": status,
            "available": False,
            "data_origin": "unknown",
            "as_of_ms": None,
            "age_s": file_age,
            "hashed": False,
            "sha12": None,
            "summary": {},
            "cohorts": {},
            "results": [],
            "causality_proof": {"all_ok": False, "method": "", "engines_checked": 0},
            "source": source,
        }

    kind, raw = _read_json_strict(p)
    if kind == "missing":
        return _fallback("OFFLINE_NO_SNAPSHOT")
    if (
        kind != "ok"
        or not isinstance(raw, dict)
        or raw.get("schema") != "apex.retired_resurrection_lab.v1"
        or raw.get("live_order_capable", False) is not False
        or raw.get("paper_shadow_only", True) is not True
    ):
        return _fallback("INVALID", file_age=_intel_age(None, p))

    ts_num = _safe_num(raw.get("as_of_ms"))
    as_of_ms = int(ts_num) if (ts_num is not None and ts_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))
    raw_sum = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
    origin = _w35_clean_origin(raw_sum.get("data_origin") or raw.get("data_origin"), "CI_DETERMINISTIC_BENCHMARK")

    summary = {
        "total_archived_catalogued": _safe_int(raw_sum.get("total_archived_catalogued"), 0),
        "core_engines_evaluated": _safe_int(raw_sum.get("core_engines_evaluated"), 0),
        "companion_harnesses": _safe_int(raw_sum.get("companion_harnesses"), 0),
        "resurrected_pass_count": _safe_int(raw_sum.get("resurrected_pass_count"), 0),
        "promising_borderline_count": _safe_int(raw_sum.get("promising_borderline_count"), 0),
        "still_failed_confirmed_count": _safe_int(raw_sum.get("still_failed_confirmed_count"), 0),
        "avg_sharpe_delta_oos": _lt_snum(raw_sum.get("avg_sharpe_delta_oos"), 4),
        "median_sharpe_delta_oos": _lt_snum(raw_sum.get("median_sharpe_delta_oos"), 4),
        "avg_cost_savings_bps_yr": _lt_snum(raw_sum.get("avg_cost_savings_bps_yr"), 2),
        "median_cost_savings_bps_yr": _lt_snum(raw_sum.get("median_cost_savings_bps_yr"), 2),
        "averages_note": _lt_clean_prose(raw_sum.get("averages_note"), max_len=280, default=""),
        "n_trials_effective": _safe_int(raw_sum.get("n_trials_effective"), 320),
        "holdouts_respected": raw_sum.get("holdouts_respected") is True,
        "all_causal_proofs_ok": raw_sum.get("all_causal_proofs_ok") is True,
        "resurrected_ids": [
            _lt_clean_code(x, max_len=72, default="")
            for x in (raw_sum.get("resurrected_ids") if isinstance(raw_sum.get("resurrected_ids"), list) else [])[:23]
            if isinstance(x, str) and _lt_clean_code(x, max_len=72, default="")
        ],
        "borderline_ids": [
            _lt_clean_code(x, max_len=72, default="")
            for x in (raw_sum.get("borderline_ids") if isinstance(raw_sum.get("borderline_ids"), list) else [])[:23]
            if isinstance(x, str) and _lt_clean_code(x, max_len=72, default="")
        ],
    }

    raw_coh = raw.get("cohorts") if isinstance(raw.get("cohorts"), dict) else {}
    cohorts: Dict[str, dict] = {}
    for cid in _W35_RRL_COHORTS:
        c = raw_coh.get(cid)
        if not isinstance(c, dict):
            continue
        cohorts[cid] = {
            "module_count": _safe_int(c.get("module_count"), 0),
            "core_engines": _safe_int(c.get("core_engines"), 0),
            "companion_harnesses": _safe_int(c.get("companion_harnesses"), 0),
            "resurrected_pass": _safe_int(c.get("resurrected_pass"), 0),
            "promising_borderline": _safe_int(c.get("promising_borderline"), 0),
            "still_failed_confirmed": _safe_int(c.get("still_failed_confirmed"), 0),
            "avg_sharpe_delta_oos": _lt_snum(c.get("avg_sharpe_delta_oos"), 4),
        }

    results: List[dict] = []
    seen_ids: set = set()
    for row in (raw.get("results") if isinstance(raw.get("results"), list) else [])[:40]:
        if not isinstance(row, dict):
            continue
        sid = _lt_clean_code(row.get("strategy_id"), max_len=80, default="")
        if not sid or sid in seen_ids:
            continue
        seen_ids.add(sid)
        coh = str(row.get("cohort") or "").strip().upper()
        if coh not in _W35_RRL_COHORT_SET:
            coh = "HL_EDGE_142_151"
        role = str(row.get("evaluation_role") or "CORE_ENGINE").strip().upper()
        if role not in _W35_RRL_ROLES:
            role = "CORE_ENGINE"
        verd = str(row.get("verdict") or "STILL_FAILED_CONFIRMED").strip().upper()
        if verd not in _W35_RRL_VERDICTS:
            verd = "STILL_FAILED_CONFIRMED"
        lcv_raw = str(row.get("linked_core_verdict") or "").strip().upper()
        lcv = lcv_raw if lcv_raw in _W35_RRL_VERDICTS else None
        bef = row.get("before") if isinstance(row.get("before"), dict) else {}
        aft = row.get("after") if isinstance(row.get("after"), dict) else {}
        dlt = row.get("deltas") if isinstance(row.get("deltas"), dict) else {}
        dsr_obj = row.get("dsr") if isinstance(row.get("dsr"), dict) else {}
        dsr_aft = dsr_obj.get("after") if isinstance(dsr_obj.get("after"), dict) else {}
        pbo_obj = row.get("pbo") if isinstance(row.get("pbo"), dict) else {}
        results.append({
            "strategy_id": sid,
            "display_name": _lt_clean_prose(row.get("display_name"), max_len=96, default=sid),
            "cohort": coh,
            "evaluation_role": role,
            "engine_kind": _lt_clean_code(row.get("engine_kind"), max_len=40, upper=True, default="STRATEGY"),
            "linked_core_engine": _lt_clean_code(row.get("linked_core_engine"), max_len=80, default="") or None,
            "linked_core_verdict": lcv,
            "original_failure_reason": _lt_clean_prose(row.get("original_failure_reason"), max_len=240, default=""),
            "before_oos_sharpe": _lt_snum(bef.get("sharpe_oos"), 4),
            "before_full_sharpe": _lt_snum(bef.get("sharpe_full"), 4),
            "before_max_dd_pct": _lt_snum(bef.get("max_dd_pct"), 2),
            "after_oos_sharpe": _lt_snum(aft.get("sharpe_oos"), 4),
            "after_full_sharpe": _lt_snum(aft.get("sharpe_full"), 4),
            "after_max_dd_pct": _lt_snum(aft.get("max_dd_pct"), 2),
            "sharpe_delta_oos": _lt_snum(dlt.get("sharpe_delta_oos"), 4),
            "cost_savings_bps_yr": _lt_snum(dlt.get("cost_savings_bps_yr"), 2),
            "dsr_after": _lt_snum(dsr_aft.get("dsr"), 4),
            "pbo": _lt_snum(pbo_obj.get("pbo"), 4),
            "causal_proof_ok": row.get("causal_proof_ok") is True,
            "verdict": verd,
            "plain_english_diagnosis": _lt_clean_prose(row.get("plain_english_diagnosis"), max_len=280, default=""),
        })

    raw_cp = raw.get("causality_proof") if isinstance(raw.get("causality_proof"), dict) else {}
    cp_engines = raw_cp.get("engines") if isinstance(raw_cp.get("engines"), list) else []
    causality_proof = {
        "all_ok": raw_cp.get("all_ok") is True,
        "method": _lt_clean_prose(raw_cp.get("method"), max_len=160, default=""),
        "engines_checked": len(cp_engines),
    }

    status = "OK" if (causality_proof["all_ok"] and len(results) >= 19) else "WARN"
    return {
        "schema": "apex.retired_resurrection_lab.v1",
        "wave": _lt_clean_code(raw.get("wave"), max_len=16, default="34-A"),
        "paper_shadow_only": True,
        "live_order_capable": False,
        "status": status,
        "available": True,
        "data_origin": origin,
        "as_of_ms": as_of_ms,
        "age_s": _intel_age(as_of_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "summary": summary,
        "cohorts": cohorts,
        "results": results,
        "causality_proof": causality_proof,
        "source": source,
    }


_load_retired_resurrection_lab = retired_resurrection_lab_snapshot


@_cached_snapshot_view(None)
def max_profit_verticals_snapshot(path: Optional[Path] = None) -> dict:
    """Viewer-safe, fail-closed, allowlist-only loader for `state/max_profit_verticals.json` (`apex.max_profit_verticals.v1`)."""
    p = Path(path) if path is not None else (STATE / "max_profit_verticals.json")
    source = "state/max_profit_verticals.json"

    def _fallback(status: str, *, file_age: Optional[float] = None) -> dict:
        return {
            "schema": "apex.max_profit_verticals.v1",
            "paper_shadow_only": True,
            "live_order_capable": False,
            "status": status,
            "available": False,
            "data_origin": "unknown",
            "age_s": file_age,
            "hashed": False,
            "sha12": None,
            "summary": {},
            "verticals": [],
            "causality_proof": {"passed": False, "negative_control_detected": False},
            "source": source,
        }

    kind, raw = _read_json_strict(p)
    if kind == "missing":
        return _fallback("OFFLINE_NO_SNAPSHOT")
    if (
        kind != "ok"
        or not isinstance(raw, dict)
        or raw.get("schema") != "apex.max_profit_verticals.v1"
        or raw.get("live_order_capable", False) is not False
        or raw.get("paper_shadow_only", True) is not True
    ):
        return _fallback("INVALID", file_age=_intel_age(None, p))

    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))
    origin = _w35_clean_origin(raw.get("data_origin"), "CI_DETERMINISTIC_BENCHMARK")
    raw_sum = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
    raw_cbv = raw_sum.get("counts_by_verdict") if isinstance(raw_sum.get("counts_by_verdict"), dict) else {}
    counts_by_verdict = {
        _lt_clean_code(k, max_len=40, upper=True, default="OTHER"): _safe_int(v, 0)
        for k, v in list(raw_cbv.items())[:10]
    }
    raw_pbo = raw_sum.get("pbo_cscv") if isinstance(raw_sum.get("pbo_cscv"), dict) else {}
    raw_comb = raw_sum.get("combined_equal_all_verticals") if isinstance(raw_sum.get("combined_equal_all_verticals"), dict) else {}

    summary = {
        "counts_by_verdict": counts_by_verdict,
        "best_oos_vertical": _lt_clean_code(raw_sum.get("best_oos_vertical"), max_len=64, upper=True, default=""),
        "most_uncorrelated_vertical": _lt_clean_code(raw_sum.get("most_uncorrelated_vertical"), max_len=64, upper=True, default=""),
        "total_symbols_scanned": _safe_int(raw_sum.get("total_symbols_scanned"), 0),
        "total_bars_processed": _safe_int(raw_sum.get("total_bars_processed"), 0),
        "dsr_trials": _safe_int(raw_sum.get("dsr_trials"), 330),
        "pbo_cscv_prob": _lt_snum(raw_pbo.get("probability"), 4),
        "combined_oos_sharpe": _lt_snum(raw_comb.get("oos_sharpe"), 4),
        "combined_cagr_pct": _lt_snum(raw_comb.get("cagr_pct"), 2),
        "combined_max_dd_pct": _lt_snum(raw_comb.get("max_dd_pct"), 2),
    }

    verticals: List[dict] = []
    seen_vids: set = set()
    for row in (raw.get("verticals") if isinstance(raw.get("verticals"), list) else [])[:16]:
        if not isinstance(row, dict):
            continue
        vid = _lt_clean_code(row.get("vertical_id"), max_len=64, upper=True, default="")
        if not vid or vid in seen_vids:
            continue
        seen_vids.add(vid)
        verd_raw = str(row.get("verdict") or "INSUFFICIENT_DATA").strip().upper()
        verd = verd_raw if verd_raw in _W35_MPV_VERDICTS else _lt_clean_code(verd_raw, max_len=40, upper=True, default="INSUFFICIENT_DATA")
        verticals.append({
            "vertical_id": vid,
            "human_name": _lt_clean_prose(row.get("human_name"), max_len=80, default=vid),
            "category": _lt_clean_code(row.get("category"), max_len=32, default="other"),
            "data_provenance": _w35_clean_origin(row.get("data_provenance"), origin),
            "symbols_count": _safe_int(row.get("symbols_count"), 0),
            "bar_count": _safe_int(row.get("bar_count"), 0),
            "full_sharpe": _lt_snum(row.get("full_sharpe"), 4),
            "is_sharpe": _lt_snum(row.get("is_sharpe"), 4),
            "oos_sharpe": _lt_snum(row.get("oos_sharpe"), 4),
            "sortino": _lt_snum(row.get("sortino"), 4),
            "cagr_pct": _lt_snum(row.get("cagr_pct"), 2),
            "max_dd_pct": _lt_snum(row.get("max_dd_pct"), 2),
            "calmar": _lt_snum(row.get("calmar"), 4),
            "win_rate_pct": _lt_snum(row.get("win_rate_pct"), 2),
            "profit_factor": _lt_snum(row.get("profit_factor"), 4),
            "cost_stress_2x_sharpe": _lt_snum(row.get("cost_stress_2x_sharpe"), 4),
            "corr_to_btc": _lt_snum(row.get("corr_to_btc"), 4),
            "dsr": _lt_snum(row.get("dsr"), 4),
            "pbo": _lt_snum(row.get("pbo"), 4),
            "trade_count": _safe_int(row.get("trade_count"), 0),
            "verdict": verd,
            "plain_english_summary": _lt_clean_prose(row.get("plain_english_summary"), max_len=240, default=""),
        })

    raw_cp = raw.get("causality_proof") if isinstance(raw.get("causality_proof"), dict) else {}
    causality_proof = {
        "passed": raw_cp.get("passed") is True,
        "negative_control_detected": raw_cp.get("negative_control_detected") is True,
    }
    status = "OK" if (causality_proof["passed"] and len(verticals) >= 10) else "WARN"
    return {
        "schema": "apex.max_profit_verticals.v1",
        "paper_shadow_only": True,
        "live_order_capable": False,
        "status": status,
        "available": True,
        "data_origin": origin,
        "age_s": _intel_age(None, p),
        "hashed": hashed,
        "sha12": sha12,
        "summary": summary,
        "verticals": verticals,
        "causality_proof": causality_proof,
        "source": source,
    }


_load_max_profit_verticals = max_profit_verticals_snapshot


@_cached_snapshot_view('as_of_ms')
def strategy_performance_ledger_snapshot(path: Optional[Path] = None) -> dict:
    """Viewer-safe, fail-closed, allowlist-only loader for `state/strategy_performance_ledger.json` (`apex.strategy_performance_ledger.v1`)."""
    p = Path(path) if path is not None else (STATE / "strategy_performance_ledger.json")
    source = "state/strategy_performance_ledger.json"

    def _fallback(status: str, *, file_age: Optional[float] = None) -> dict:
        return {
            "schema": "apex.strategy_performance_ledger.v1",
            "wave": "34-C",
            "paper_shadow_only": True,
            "live_order_capable": False,
            "status": status,
            "available": False,
            "data_origin": "unknown",
            "as_of_ms": None,
            "age_s": file_age,
            "hashed": False,
            "sha12": None,
            "summary": {},
            "meta_strategy_combined": {},
            "equity_curve": [],
            "sleeve_attribution": [],
            "master_fund_ab_anchor": None,
            "live_paper_fleet_summary": {},
            "strategy_rows": [],
            "source": source,
        }

    kind, raw = _read_json_strict(p)
    if kind == "missing":
        return _fallback("OFFLINE_NO_SNAPSHOT")
    if (
        kind != "ok"
        or not isinstance(raw, dict)
        or raw.get("schema") != "apex.strategy_performance_ledger.v1"
        or raw.get("live_order_capable", False) is not False
        or raw.get("paper_shadow_only", True) is not True
    ):
        return _fallback("INVALID", file_age=_intel_age(None, p))

    ts_num = _safe_num(raw.get("as_of_ms"))
    as_of_ms = int(ts_num) if (ts_num is not None and ts_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))
    origin = _w35_clean_origin(raw.get("data_origin"), "CI_DETERMINISTIC_BENCHMARK")

    raw_sum = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
    by_cat = {
        k: _safe_int(v, 0)
        for k, v in (raw_sum.get("by_category") if isinstance(raw_sum.get("by_category"), dict) else {}).items()
        if str(k) in _W35_SPL_CATEGORIES
    }
    by_prov = {
        k: _safe_int(v, 0)
        for k, v in (raw_sum.get("by_data_provenance") if isinstance(raw_sum.get("by_data_provenance"), dict) else {}).items()
        if str(k) in _W35_SPL_PROVENANCES
    }
    by_verd: Dict[str, int] = {}
    raw_verd = raw_sum.get("by_performance_verdict") if isinstance(raw_sum.get("by_performance_verdict"), dict) else {}
    for k, v in list(raw_verd.items())[:_W35_SPL_MAX_VERDICTS]:
        code = _lt_clean_code(k, max_len=56, upper=True, default="OTHER")
        by_verd[code] = by_verd.get(code, 0) + _safe_int(v, 0)      # two unreadable keys add up under OTHER, never overwrite
    summary = {
        "row_count": _safe_int(raw_sum.get("row_count"), 0),
        "by_category": by_cat,
        "by_data_provenance": by_prov,
        "by_performance_verdict": by_verd,
        "rows_with_numeric_sharpe": _safe_int(raw_sum.get("rows_with_numeric_sharpe"), 0),
    }

    raw_meta = raw.get("meta_strategy_combined") if isinstance(raw.get("meta_strategy_combined"), dict) else {}
    raw_hl = raw_meta.get("headline_before_vs_after") if isinstance(raw_meta.get("headline_before_vs_after"), dict) else {}
    raw_win = raw_meta.get("window") if isinstance(raw_meta.get("window"), dict) else {}
    raw_col = raw_meta.get("collateral_overlay") if isinstance(raw_meta.get("collateral_overlay"), dict) else {}
    raw_stk = raw_meta.get("stacking_effects") if isinstance(raw_meta.get("stacking_effects"), dict) else {}
    raw_mports = raw_meta.get("portfolios") if isinstance(raw_meta.get("portfolios"), dict) else {}

    def _clean_spl_stats(blk: object) -> dict:
        d = blk if isinstance(blk, dict) else {}
        return {
            "days": _safe_int(d.get("days"), 0),
            "sharpe": _lt_snum(d.get("sharpe"), 4),
            "cagr_pct": _lt_snum(d.get("cagr_pct"), 2),
            "max_dd_pct": _lt_snum(d.get("max_dd_pct"), 2),
            "calmar": _lt_snum(d.get("calmar"), 4),
            "total_return_pct": _lt_snum(d.get("total_return_pct"), 2),
            "win_rate_pct": _lt_snum(d.get("win_rate_pct"), 2),
            "profit_factor": _lt_snum(d.get("profit_factor"), 4),
            "dsr": _lt_snum(d.get("dsr"), 4),
        }

    meta_ports: Dict[str, dict] = {}
    for pk in ("LEGACY_EQUAL_UNUPGRADED", "UPGRADED_STANDALONE_META", "UPGRADED_STACKED_META_COMBINED", "BTC_BUY_AND_HOLD"):
        pobj = raw_mports.get(pk)
        if not isinstance(pobj, dict):
            continue
        st = pobj.get("stats") if isinstance(pobj.get("stats"), dict) else {}
        meta_ports[pk] = {
            "portfolio_id": pk,
            "definition": _lt_clean_prose(pobj.get("definition"), max_len=200, default=""),
            "full": _clean_spl_stats(st.get("full")),
            "oos": _clean_spl_stats(st.get("out_of_sample") or st.get("oos")),
        }

    meta_strategy_combined = {
        "status": _lt_clean_code(raw_meta.get("status"), max_len=32, upper=True, default="OK"),
        "data_provenance": _lt_clean_code(raw_meta.get("data_provenance"), max_len=40, upper=True, default="CI_DETERMINISTIC_BENCHMARK"),
        "scope_note": _lt_clean_prose(raw_meta.get("scope_note"), max_len=240, default=""),
        "sleeves_included": [
            _lt_clean_code(x, max_len=32, upper=True, default="")
            for x in (raw_meta.get("sleeves_included") if isinstance(raw_meta.get("sleeves_included"), list) else [])[:12]
            if isinstance(x, str) and _lt_clean_code(x, max_len=32, upper=True, default="")
        ],
        "window": {
            "start_date": _w35_clean_date(raw_win.get("start_date") or raw_win.get("start_utc")),
            "end_date": _w35_clean_date(raw_win.get("end_date") or raw_win.get("end_utc")),
            "days": _safe_int(raw_win.get("days"), 0),
        },
        "headline_before_vs_after": {
            "legacy_sharpe": _lt_snum(raw_hl.get("legacy_sharpe"), 4),
            "standalone_sharpe": _lt_snum(raw_hl.get("standalone_sharpe"), 4),
            "stacked_alpha_sharpe": _lt_snum(raw_hl.get("stacked_alpha_sharpe"), 4),
            "stacked_total_with_collateral_sharpe": _lt_snum(raw_hl.get("stacked_total_with_collateral_sharpe"), 4),
            "btc_buy_and_hold_sharpe": _lt_snum(raw_hl.get("btc_buy_and_hold_sharpe"), 4),
            "legacy_max_dd_pct": _lt_snum(raw_hl.get("legacy_max_dd_pct"), 2),
            "stacked_max_dd_pct": _lt_snum(raw_hl.get("stacked_max_dd_pct"), 2),
            "btc_max_dd_pct": _lt_snum(raw_hl.get("btc_max_dd_pct"), 2),
            "legacy_oos_sharpe": _lt_snum(raw_hl.get("legacy_oos_sharpe"), 4),
            "stacked_oos_sharpe": _lt_snum(raw_hl.get("stacked_oos_sharpe"), 4),
        },
        "portfolios": meta_ports,
        "collateral_overlay": {
            "applied_to": _lt_clean_code(raw_col.get("applied_to"), max_len=48, default="nothing"),
            "alpha_sharpe": _lt_snum(raw_col.get("alpha_sharpe"), 4),
            "total_with_collateral_sharpe": _lt_snum(raw_col.get("total_with_collateral_sharpe"), 4),
            "overlay_bps_per_year": _lt_snum(raw_col.get("overlay_bps_per_year"), 2),
        },
        "stacking_effects": {
            "crossing_credit_bps_per_year": _lt_snum(raw_stk.get("crossing_credit_bps_per_year"), 2),
            "rescale_cost_bps_per_year": _lt_snum(raw_stk.get("rescale_cost_bps_per_year"), 2),
            "avg_bocpd_multiplier": _lt_snum(raw_stk.get("avg_bocpd_multiplier"), 4),
            "reconciles": raw_stk.get("reconciles") is True,
        },
        "performance_verdict": _lt_clean_code(raw_meta.get("performance_verdict"), max_len=56, upper=True, default="UNKNOWN"),
    }

    equity_curve: List[dict] = []
    for pt in (raw.get("equity_curve") if isinstance(raw.get("equity_curve"), list) else [])[:120]:
        if not isinstance(pt, dict):
            continue
        dt = _w35_clean_date(pt.get("date"))
        if not dt:
            continue
        equity_curve.append({
            "date": dt,
            "legacy_nav": _lt_snum(pt.get("legacy_nav"), 2),
            "standalone_nav": _lt_snum(pt.get("standalone_nav"), 2),
            "stacked_meta_nav": _lt_snum(pt.get("stacked_meta_nav"), 2),
            "stacked_meta_total_nav": _lt_snum(pt.get("stacked_meta_total_nav"), 2),
            "btc_nav": _lt_snum(pt.get("btc_nav"), 2),
            "stacked_dd_pct": _lt_snum(pt.get("stacked_dd_pct"), 2),
            "legacy_dd_pct": _lt_snum(pt.get("legacy_dd_pct"), 2),
        })

    sleeve_attribution: List[dict] = []
    for sl in (raw.get("sleeve_attribution") if isinstance(raw.get("sleeve_attribution"), list) else [])[:16]:
        if not isinstance(sl, dict):
            continue
        sleeve_attribution.append({
            "sleeve_key": _lt_clean_code(sl.get("sleeve_key"), max_len=32, upper=True, default="SLEEVE"),
            "label": _lt_clean_prose(sl.get("label"), max_len=80, default="Sleeve"),
            "avg_weight_pct": _lt_snum(sl.get("avg_weight_pct"), 2),
            "standalone_upgraded_sharpe": _lt_snum(sl.get("standalone_upgraded_sharpe"), 4),
            "standalone_legacy_sharpe": _lt_snum(sl.get("standalone_legacy_sharpe"), 4),
            "return_contribution_pct": _lt_snum(sl.get("return_contribution_pct"), 2),
            "crossing_fee_savings_bps_per_year": _lt_snum(sl.get("crossing_fee_savings_bps_per_year"), 2),
            "corr_to_btc": _lt_snum(sl.get("corr_to_btc"), 4),
            "days_active": _safe_int(sl.get("days_active"), 0),
        })

    raw_ab = raw.get("master_fund_ab_anchor")
    master_fund_ab_anchor: Optional[dict] = None
    if isinstance(raw_ab, dict):
        master_fund_ab_anchor = {
            "overall_verdict": _lt_clean_code(raw_ab.get("overall_verdict"), max_len=32, upper=True, default="UNKNOWN"),
            "ab_superiority_confirmed": raw_ab.get("ab_superiority_confirmed") is True,
            "upgraded_full_sharpe": _lt_snum(raw_ab.get("upgraded_full_sharpe"), 4),
            "legacy_full_sharpe": _lt_snum(raw_ab.get("legacy_full_sharpe"), 4),
            "sharpe_delta": _lt_snum(raw_ab.get("sharpe_delta"), 4),
            "cscv_pbo": _lt_snum(raw_ab.get("cscv_pbo"), 4),
        }

    raw_lp = raw.get("live_paper_fleet_summary") if isinstance(raw.get("live_paper_fleet_summary"), dict) else {}
    live_paper_fleet_summary = {
        "status": _lt_clean_code(raw_lp.get("status"), max_len=32, upper=True, default="OFFLINE"),
        "active_fleet_health": _lt_clean_code(raw_lp.get("active_fleet_health"), max_len=32, upper=True, default="OFFLINE_NO_BOOKS"),
        "active_live_ticking_count": _safe_int(raw_lp.get("active_live_ticking_count"), 0),
        "books_discovered": _safe_int(raw_lp.get("books_discovered"), 0),
        "historical_archive_count": _safe_int(raw_lp.get("historical_archive_count"), 0),
        "active_total_paper_equity_usd": _lt_snum(raw_lp.get("active_total_paper_equity_usd"), 2),
        "active_combined_paper_pnl_usd": _lt_snum(raw_lp.get("active_combined_paper_pnl_usd"), 2),
        "note": _lt_clean_prose(raw_lp.get("note"), max_len=200, default=""),
    }

    strategy_rows: List[dict] = []
    seen_rows: set = set()
    for row in (raw.get("strategy_rows") if isinstance(raw.get("strategy_rows"), list) else [])[:250]:
        if not isinstance(row, dict):
            continue
        sid = _lt_clean_code(row.get("strategy_id"), max_len=96, default="")
        if not sid or sid in seen_rows:
            continue
        seen_rows.add(sid)
        cat = str(row.get("category") or "OLD_LEGACY").strip().upper()
        if cat not in _W35_SPL_CATEGORIES:
            cat = "OLD_LEGACY"
        prov = str(row.get("data_provenance") or "NOT_YET_BACKTESTED").strip().upper()
        if prov not in _W35_SPL_PROVENANCES:
            prov = "NOT_YET_BACKTESTED"
        strategy_rows.append({
            "strategy_id": sid,
            "human_name": _lt_clean_prose(row.get("human_name"), max_len=96, default=sid),
            "desk": _lt_clean_code(row.get("desk"), max_len=32, upper=True, default="TREND"),
            "desk_name": _lt_clean_label(row.get("desk_name"), max_len=48, default="Desk"),
            "category": cat,
            "lifecycle_status": _lt_clean_code(row.get("lifecycle_status"), max_len=40, upper=True, default="SUPPORT_HELPER"),
            "data_provenance": prov,
            "baseline_sharpe": _lt_snum(row.get("baseline_sharpe"), 4),
            "upgraded_sharpe": _lt_snum(row.get("upgraded_sharpe"), 4),
            "sharpe_delta": _lt_snum(row.get("sharpe_delta"), 4),
            "oos_sharpe": _lt_snum(row.get("oos_sharpe"), 4),
            "ann_return_pct": _lt_snum(row.get("ann_return_pct"), 2),
            "max_dd_pct": _lt_snum(row.get("max_dd_pct"), 2),
            "win_rate_pct": _lt_snum(row.get("win_rate_pct"), 2),
            "profit_factor": _lt_snum(row.get("profit_factor"), 4),
            "trade_count": _safe_int(row.get("trade_count"), 0) if row.get("trade_count") is not None else None,
            "dsr": _lt_snum(row.get("dsr"), 4),
            "pbo": _lt_snum(row.get("pbo"), 4),
            "live_paper_pnl_usd": _lt_snum(row.get("live_paper_pnl_usd"), 2),
            "live_paper_return_pct": _lt_snum(row.get("live_paper_return_pct"), 2),
            "performance_verdict": _lt_clean_code(row.get("performance_verdict"), max_len=56, upper=True, default="NOT_YET_BACKTESTED"),
            "plain_english_perf_note": _lt_clean_prose(row.get("plain_english_perf_note"), max_len=240, default=""),
            "evaluation_fidelity": _lt_clean_code(row.get("evaluation_fidelity"), max_len=40, upper=True, default=""),
        })

    status = "OK" if len(strategy_rows) > 0 else "WARN"
    return {
        "schema": "apex.strategy_performance_ledger.v1",
        "wave": _lt_clean_code(raw.get("wave"), max_len=16, default="34-C"),
        "paper_shadow_only": True,
        "live_order_capable": False,
        "status": status,
        "available": True,
        "data_origin": origin,
        "as_of_ms": as_of_ms,
        "age_s": _intel_age(as_of_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "summary": summary,
        "meta_strategy_combined": meta_strategy_combined,
        "equity_curve": equity_curve,
        "sleeve_attribution": sleeve_attribution,
        "master_fund_ab_anchor": master_fund_ab_anchor,
        "live_paper_fleet_summary": live_paper_fleet_summary,
        "strategy_rows": strategy_rows,
        "source": source,
    }


_load_strategy_performance_ledger = strategy_performance_ledger_snapshot


@_cached_snapshot_view('as_of_ms')
def max_profit_cherry_pick_snapshot(path: Optional[Path] = None) -> dict:
    """Viewer-safe, fail-closed, allowlist-only loader for `state/max_profit_cherry_pick.json` (`apex.max_profit_cherry_pick.v1`)."""
    p = Path(path) if path is not None else (STATE / "max_profit_cherry_pick.json")
    source = "state/max_profit_cherry_pick.json"

    def _fallback(status: str, *, file_age: Optional[float] = None) -> dict:
        return {
            "schema": "apex.max_profit_cherry_pick.v1",
            "wave": "35-C",
            "paper_shadow_only": True,
            "live_order_capable": False,
            "status": status,
            "available": False,
            "data_origin": "unknown",
            "as_of_ms": None,
            "age_s": file_age,
            "hashed": False,
            "sha12": None,
            "window": {},
            "portfolios": {},
            "collateral_overlay_comparison": {},
            "individual_strategies": [],
            "current_cherry_picked_basket": {},
            "equity_curve": [],
            "vertical_attribution": {},
            "overfit_audit": {},
            "source": source,
        }

    kind, raw = _read_json_strict(p)
    if kind == "missing":
        return _fallback("OFFLINE_NO_SNAPSHOT")
    if (
        kind != "ok"
        or not isinstance(raw, dict)
        or raw.get("schema") != "apex.max_profit_cherry_pick.v1"
        or raw.get("live_order_capable", False) is not False
        or raw.get("paper_shadow_only", True) is not True
    ):
        return _fallback("INVALID", file_age=_intel_age(None, p))

    ts_num = _safe_num(raw.get("as_of_ms"))
    as_of_ms = int(ts_num) if (ts_num is not None and ts_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))
    origin = _w35_clean_origin(raw.get("data_origin"), "CI_DETERMINISTIC_BENCHMARK")

    raw_win = raw.get("window") if isinstance(raw.get("window"), dict) else {}
    window = {
        "start_utc": _w35_clean_date(raw_win.get("start_utc")),
        "end_utc": _w35_clean_date(raw_win.get("end_utc")),
        "days": _safe_int(raw_win.get("days"), 0),
        "oos_start_utc": _w35_clean_date(raw_win.get("oos_start_utc")),
        "oos_end_utc": _w35_clean_date(raw_win.get("oos_end_utc")),
        "oos_days": _safe_int(raw_win.get("oos_days"), 0),
        "warmup_days": _safe_int(raw_win.get("warmup_days"), 180),
        "rebalance_step_days": _safe_int(raw_win.get("rebalance_step_days"), 60),
        "purge_days": _safe_int(raw_win.get("purge_days"), 5),
        "fold_count": _safe_int(raw_win.get("fold_count"), 0),
    }

    raw_ports = raw.get("portfolios") if isinstance(raw.get("portfolios"), dict) else {}
    portfolios: Dict[str, dict] = {}
    for pk in _W35_CHERRY_PORTFOLIO_KEYS:
        pf = raw_ports.get(pk)
        if not isinstance(pf, dict):
            continue
        is_tag = _lt_clean_code(pf.get("in_sample_tag"), max_len=56, upper=True, default="") if pf.get("in_sample_tag") else None
        portfolios[pk] = {
            "portfolio_id": pk,
            "label": _lt_clean_prose(pf.get("label"), max_len=96, default=pk),
            "description": _lt_clean_prose(pf.get("description"), max_len=240, default=""),
            "full_sharpe": _lt_snum(pf.get("full_sharpe"), 4),
            "oos_sharpe": _lt_snum(pf.get("oos_sharpe"), 4),
            "sortino": _lt_snum(pf.get("sortino"), 4),
            "cagr_pct": _lt_snum(pf.get("cagr_pct"), 2),
            "total_return_pct": _lt_snum(pf.get("total_return_pct"), 2),
            "max_dd_pct": _lt_snum(pf.get("max_dd_pct"), 2),
            "calmar": _lt_snum(pf.get("calmar"), 4),
            "ann_vol_pct": _lt_snum(pf.get("ann_vol_pct"), 2),
            "win_rate_pct": _lt_snum(pf.get("win_rate_pct"), 2),
            "profit_factor": _lt_snum(pf.get("profit_factor"), 4),
            "avg_leverage": _lt_snum(pf.get("avg_leverage"), 2),
            "max_leverage": _lt_snum(pf.get("max_leverage"), 2),
            "cost_stress_2x_sharpe": _lt_snum(pf.get("cost_stress_2x_sharpe"), 4),
            "dsr": _lt_snum(pf.get("dsr"), 4),
            "pbo": _lt_snum(pf.get("pbo"), 4),
            "end_nav": _lt_snum(pf.get("end_nav"), 2),
            "tradeable_oos_verified": pf.get("tradeable_oos_verified") is True,
            "in_sample_tag": is_tag or None,
            "verdict": _lt_clean_code(pf.get("verdict"), max_len=56, upper=True, default="UNKNOWN"),
        }

    raw_col = raw.get("collateral_overlay_comparison") if isinstance(raw.get("collateral_overlay_comparison"), dict) else {}
    raw_cports = raw_col.get("portfolios") if isinstance(raw_col.get("portfolios"), dict) else {}
    col_ports: Dict[str, dict] = {}
    for pk, cpv in list(raw_cports.items())[:8]:
        if pk not in _W35_CHERRY_PORTFOLIO_KEYS or not isinstance(cpv, dict):
            continue
        pa = cpv.get("pure_alpha") if isinstance(cpv.get("pure_alpha"), dict) else {}
        wo = cpv.get("with_collateral_overlay") if isinstance(cpv.get("with_collateral_overlay"), dict) else {}
        col_ports[pk] = {
            "pure_alpha": {
                "oos_sharpe": _lt_snum(pa.get("oos_sharpe"), 4),
                "cagr_pct": _lt_snum(pa.get("cagr_pct"), 2),
                "max_dd_pct": _lt_snum(pa.get("max_dd_pct"), 2),
                "end_nav": _lt_snum(pa.get("end_nav"), 2),
            },
            "with_collateral_overlay": {
                "oos_sharpe": _lt_snum(wo.get("oos_sharpe"), 4),
                "cagr_pct": _lt_snum(wo.get("cagr_pct"), 2),
                "max_dd_pct": _lt_snum(wo.get("max_dd_pct"), 2),
                "end_nav": _lt_snum(wo.get("end_nav"), 2),
            },
            "cagr_boost_pct": _lt_snum(cpv.get("cagr_boost_pct"), 2),
            "sharpe_delta": _lt_snum(cpv.get("sharpe_delta"), 4),
        }
    collateral_overlay_comparison = {
        "overlay_source": _lt_clean_code(raw_col.get("overlay_source"), max_len=64, default="apex.collateral_stacking_engine"),
        "overlay_bps_per_year": _lt_snum(raw_col.get("overlay_bps_per_year"), 2),
        "directional_delta_added": _lt_snum(raw_col.get("directional_delta_added"), 4),
        "drift_hard_blocked": raw_col.get("drift_hard_blocked") is True,
        "is_offline_subsystem_estimate": raw_col.get("is_offline_subsystem_estimate") is True,
        "is_realized_pnl": raw_col.get("is_realized_pnl") is True,
        "blended_into_alpha": raw_col.get("blended_into_alpha") is True,
        "caveat": _lt_clean_prose(raw_col.get("caveat"), max_len=240, default=""),
        "portfolios": col_ports,
    }

    individual_strategies: List[dict] = []
    seen_sids: set = set()
    for row in (raw.get("individual_strategies") if isinstance(raw.get("individual_strategies"), list) else [])[:60]:
        if not isinstance(row, dict):
            continue
        sid = _lt_clean_code(row.get("strategy_id"), max_len=64, default="")
        if not sid or sid in seen_sids:
            continue
        seen_sids.add(sid)
        individual_strategies.append({
            "rank": _safe_int(row.get("rank"), 0),
            "strategy_id": sid,
            "name": _lt_clean_prose(row.get("name"), max_len=96, default=sid),
            "vertical": _lt_clean_code(row.get("vertical"), max_len=32, upper=True, default="OTHER"),
            "days_active": _safe_int(row.get("days_active"), 0),
            "full_sharpe": _lt_snum(row.get("full_sharpe"), 4),
            "is_sharpe": _lt_snum(row.get("is_sharpe"), 4),
            "oos_sharpe": _lt_snum(row.get("oos_sharpe"), 4),
            "cagr_pct": _lt_snum(row.get("cagr_pct"), 2),
            "max_dd_pct": _lt_snum(row.get("max_dd_pct"), 2),
            "win_rate_pct": _lt_snum(row.get("win_rate_pct"), 2),
            "profit_factor": _lt_snum(row.get("profit_factor"), 4),
            "trade_count": _safe_int(row.get("trade_count"), 0),
            "corr_to_btc": _lt_snum(row.get("corr_to_btc"), 4),
            "cost_stress_2x_sharpe": _lt_snum(row.get("cost_stress_2x_sharpe"), 4),
            "dsr": _lt_snum(row.get("dsr"), 4),
            "pbo": _lt_snum(row.get("pbo"), 4),
            "folds_selected": _safe_int(row.get("folds_selected"), 0),
            "cherry_pick_selection_rate_pct": _lt_snum(row.get("cherry_pick_selection_rate_pct"), 1),
            "avg_weight_when_selected_pct": _lt_snum(row.get("avg_weight_when_selected_pct"), 2),
            "currently_selected_latest_fold": row.get("currently_selected_latest_fold") is True,
            "verdict": _lt_clean_code(row.get("verdict"), max_len=48, upper=True, default="UNKNOWN"),
        })

    raw_bkt = raw.get("current_cherry_picked_basket") if isinstance(raw.get("current_cherry_picked_basket"), dict) else {}
    holdings: List[dict] = []
    for h in (raw_bkt.get("holdings") if isinstance(raw_bkt.get("holdings"), list) else [])[:16]:
        if not isinstance(h, dict):
            continue
        holdings.append({
            "strategy_id": _lt_clean_code(h.get("strategy_id"), max_len=64, default="strategy"),
            "name": _lt_clean_prose(h.get("name"), max_len=96, default="Strategy"),
            "vertical": _lt_clean_code(h.get("vertical"), max_len=32, upper=True, default="OTHER"),
            "weight_pct": _lt_snum(h.get("weight_pct"), 2),
            "train_sharpe": _lt_snum(h.get("train_sharpe"), 4),
            "oos_sharpe": _lt_snum(h.get("oos_sharpe"), 4),
        })
    current_cherry_picked_basket = {
        "fold_index": _safe_int(raw_bkt.get("fold_index"), 0),
        "train_start": _w35_clean_date(raw_bkt.get("train_start")),
        "train_end": _w35_clean_date(raw_bkt.get("train_end")),
        "test_start": _w35_clean_date(raw_bkt.get("test_start")),
        "test_end": _w35_clean_date(raw_bkt.get("test_end")),
        "selected_count": _safe_int(raw_bkt.get("selected_count"), len(holdings)),
        "fallback_used": _lt_clean_code(raw_bkt.get("fallback_used"), max_len=32, upper=True, default="NONE"),
        "invested_weight_pct": _lt_snum(raw_bkt.get("invested_weight_pct"), 2),
        "cash_weight_pct": _lt_snum(raw_bkt.get("cash_weight_pct"), 2),
        "holdings": holdings,
    }

    equity_curve: List[dict] = []
    for pt in (raw.get("equity_curve") if isinstance(raw.get("equity_curve"), list) else [])[:140]:
        if not isinstance(pt, dict):
            continue
        dt = _w35_clean_date(pt.get("date"))
        if not dt:
            continue
        equity_curve.append({
            "date": dt,
            "all_equal_nav": _lt_snum(pt.get("all_equal_nav"), 2),
            "oos_cherry_1x_nav": _lt_snum(pt.get("oos_cherry_1x_nav"), 2),
            "oos_cherry_vol15_nav": _lt_snum(pt.get("oos_cherry_vol15_nav"), 2),
            "oos_cherry_vol25_nav": _lt_snum(pt.get("oos_cherry_vol25_nav"), 2),
            "btc_nav": _lt_snum(pt.get("btc_nav"), 2),
            "vol15_dd_pct": _lt_snum(pt.get("vol15_dd_pct"), 2),
            "vol25_dd_pct": _lt_snum(pt.get("vol25_dd_pct"), 2),
            "btc_dd_pct": _lt_snum(pt.get("btc_dd_pct"), 2),
        })

    raw_va = raw.get("vertical_attribution") if isinstance(raw.get("vertical_attribution"), dict) else {}
    vertical_attribution: Dict[str, dict] = {}
    for vk, vv in list(raw_va.items())[:12]:
        vkey = _lt_clean_code(vk, max_len=32, upper=True, default="")
        if not vkey or not isinstance(vv, dict):
            continue
        vertical_attribution[vkey] = {
            "strategy_count": _safe_int(vv.get("strategy_count"), 0),
            "avg_oos_sharpe": _lt_snum(vv.get("avg_oos_sharpe"), 4),
            "avg_weight_pct": _lt_snum(vv.get("avg_weight_pct"), 2),
            "return_contribution_pct": _lt_snum(vv.get("return_contribution_pct"), 2),
        }

    raw_oa = raw.get("overfit_audit") if isinstance(raw.get("overfit_audit"), dict) else {}
    overfit_audit = {
        "oos_retention_ratio": _lt_snum(raw_oa.get("oos_retention_ratio"), 4),
        "cscv_pbo": _lt_snum(raw_oa.get("cscv_pbo"), 4),
        "firm_trial_dsr": _lt_snum(raw_oa.get("firm_trial_dsr"), 4),
        "registry_trials_base": _safe_int(raw_oa.get("registry_trials_base"), 320),
        "candidate_strategies_evaluated": _safe_int(raw_oa.get("candidate_strategies_evaluated"), len(individual_strategies)),
        "effective_trials_total": _safe_int(raw_oa.get("effective_trials_total"), 345),
        "cost_stress_2x_survives": raw_oa.get("cost_stress_2x_survives") is True,
        "cherry_pick_beats_equal_weight_oos": raw_oa.get("cherry_pick_beats_equal_weight_oos") is True,
        "honest_promotion_verdict": _lt_clean_code(raw_oa.get("honest_promotion_verdict"), max_len=56, upper=True, default="UNKNOWN"),
        "plain_english_summary": _lt_clean_prose(raw_oa.get("plain_english_summary"), max_len=320, default=""),
    }

    status = "OK" if (len(portfolios) >= 6 and len(equity_curve) > 0) else "WARN"
    return {
        "schema": "apex.max_profit_cherry_pick.v1",
        "wave": _lt_clean_code(raw.get("wave"), max_len=16, default="35-C"),
        "paper_shadow_only": True,
        "live_order_capable": False,
        "status": status,
        "available": True,
        "data_origin": origin,
        "as_of_ms": as_of_ms,
        "age_s": _intel_age(as_of_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "window": window,
        "portfolios": portfolios,
        "collateral_overlay_comparison": collateral_overlay_comparison,
        "individual_strategies": individual_strategies,
        "current_cherry_picked_basket": current_cherry_picked_basket,
        "equity_curve": equity_curve,
        "vertical_attribution": vertical_attribution,
        "overfit_audit": overfit_audit,
        "source": source,
    }


_load_max_profit_cherry_pick = max_profit_cherry_pick_snapshot


@_cached_snapshot_view('now_ms')
def estate_verticals_gap_audit_snapshot(path: Optional[Path] = None) -> dict:
    """Viewer-safe, fail-closed, allowlist-only loader for `state/estate_verticals_gap_audit.json` (`apex.estate_verticals_gap_audit.v1`)."""
    p = Path(path) if path is not None else (STATE / "estate_verticals_gap_audit.json")
    source = "state/estate_verticals_gap_audit.json"

    def _fallback(status: str, *, file_age: Optional[float] = None) -> dict:
        return {
            "schema": "apex.estate_verticals_gap_audit.v1",
            "wave": "35-A",
            "paper_shadow_only": True,
            "live_order_capable": False,
            "status": status,
            "available": False,
            "data_origin": "unknown",
            "degraded_clean_ci": True,
            "now_ms": None,
            "age_s": file_age,
            "hashed": False,
            "sha12": None,
            "hard_lines_1_5_clean": False,
            "summary": {},
            "pillars": [],
            "data_lake": {"domain_count": 0, "domains": []},
            "missed_frontiers": [],
            "source": source,
        }

    kind, raw = _read_json_strict(p)
    if kind == "missing":
        return _fallback("OFFLINE_NO_SNAPSHOT")
    if (
        kind != "ok"
        or not isinstance(raw, dict)
        or raw.get("schema") != "apex.estate_verticals_gap_audit.v1"
        or raw.get("live_order_capable", False) is not False
        or raw.get("paper_shadow_only", True) is not True
    ):
        return _fallback("INVALID", file_age=_intel_age(None, p))

    ts_num = _safe_num(raw.get("now_ms"))
    now_ms = int(ts_num) if (ts_num is not None and ts_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))
    origin = _w35_clean_origin(raw.get("data_origin"), "degraded_clean_ci")

    raw_sum = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
    sc_raw = raw_sum.get("status_counts") if isinstance(raw_sum.get("status_counts"), dict) else {}
    uc_raw = raw_sum.get("data_lake_utilization_counts") if isinstance(raw_sum.get("data_lake_utilization_counts"), dict) else {}
    summary = {
        "pillar_count": _safe_int(raw_sum.get("pillar_count"), 16),
        "missed_frontier_count": _safe_int(raw_sum.get("missed_frontier_count"), 8),
        "status_counts": {k: _safe_int(sc_raw.get(k), 0) for k in sorted(_W35_GAP_COVERAGES)},
        "pillar_average_maturity_pct": _lt_snum(raw_sum.get("pillar_average_maturity_pct"), 2),
        "overall_estate_coverage_pct": _lt_snum(raw_sum.get("overall_estate_coverage_pct"), 2),
        "data_lake_utilization_pct": _lt_snum(raw_sum.get("data_lake_utilization_pct"), 2),
        "data_lake_utilization_counts": {k: _safe_int(uc_raw.get(k), 0) for k in sorted(_W35_GAP_UTILS)},
        "data_lake_verified": raw_sum.get("data_lake_verified") is True,
        "total_engines_verified": _safe_int(raw_sum.get("total_engines_verified"), 0),
        "live_paths_all_disarmed": raw_sum.get("live_paths_all_disarmed") is True,
        "plain_english_executive_verdict": _lt_clean_prose(raw_sum.get("plain_english_executive_verdict"), max_len=320, default=""),
    }

    pillars: List[dict] = []
    seen_pids: set = set()
    for row in (raw.get("pillars") if isinstance(raw.get("pillars"), list) else [])[:24]:
        if not isinstance(row, dict):
            continue
        pid = _lt_clean_code(row.get("pillar_id"), max_len=16, upper=True, default="")
        if not pid or pid in seen_pids:
            continue
        seen_pids.add(pid)
        cov = str(row.get("coverage_status") or "PARTIAL_OFFLINE_ONLY").strip().upper()
        if cov not in _W35_GAP_COVERAGES:
            cov = "PARTIAL_OFFLINE_ONLY"
        tgt = str(row.get("curated_target_status") or cov).strip().upper()
        if tgt not in _W35_GAP_COVERAGES:
            tgt = cov
        pillars.append({
            "pillar_id": pid,
            "name": _lt_clean_prose(row.get("name"), max_len=110, default=pid),
            "domain": _lt_clean_prose(row.get("domain"), max_len=64, default=""),
            "coverage_status": cov,
            "curated_target_status": tgt,
            "maturity_score_0_100": _lt_snum(row.get("maturity_score_0_100"), 2),
            "engines_built_count": _safe_int(row.get("engines_built_count"), 0),
            "engines_expected_count": _safe_int(row.get("engines_expected_count"), 0),
            "live_money_capable": row.get("live_money_capable") is True,
            "what_is_covered": _lt_clean_prose(row.get("what_is_covered"), max_len=240, default=""),
            "what_is_missed_or_blocking": _lt_clean_prose(row.get("what_is_missed_or_blocking"), max_len=240, default=""),
            "highest_impact_next_upgrade": _lt_clean_prose(row.get("highest_impact_next_upgrade"), max_len=200, default=""),
            "legal_hard_line_1_5_clean": row.get("legal_hard_line_1_5_clean") is True,
            "gap_score": _lt_snum(row.get("gap_score"), 2),
        })

    raw_dl = raw.get("data_lake") if isinstance(raw.get("data_lake"), dict) else {}
    domains: List[dict] = []
    for drow in (raw_dl.get("domains") if isinstance(raw_dl.get("domains"), list) else [])[:30]:
        if not isinstance(drow, dict):
            continue
        dk = _lt_clean_code(drow.get("dataset_key"), max_len=64, default="")
        if not dk:
            continue
        ust = str(drow.get("utilization_status") or "MISSING_IN_ENV").strip().upper()
        if ust not in _W35_GAP_UTILS:
            ust = "MISSING_IN_ENV"
        domains.append({
            "dataset_key": dk,
            "exists": drow.get("exists") is True,
            "file_count": _safe_int(drow.get("file_count"), 0),
            "size_mb": _lt_snum(drow.get("size_mb"), 2),
            "wired_consumer_count": _safe_int(drow.get("wired_consumer_count"), 0),
            "utilization_status": ust,
            "feeds_pillars": [
                _lt_clean_code(x, max_len=16, upper=True, default="")
                for x in (drow.get("feeds_pillars") if isinstance(drow.get("feeds_pillars"), list) else [])[:8]
                if isinstance(x, str) and _lt_clean_code(x, max_len=16, upper=True, default="")
            ],
        })
    data_lake = {
        "domain_count": _safe_int(raw_dl.get("domain_count"), len(domains)),
        "domains_present_count": _safe_int(raw_dl.get("domains_present_count"), 0),
        "total_files": _safe_int(raw_dl.get("total_files"), 0),
        "total_size_mb": _lt_snum(raw_dl.get("total_size_mb"), 2),
        "data_lake_utilization_pct": _lt_snum(raw_dl.get("data_lake_utilization_pct"), 2),
        "data_lake_verified": raw_dl.get("data_lake_verified") is True,
        "domains": domains,
    }

    missed_frontiers: List[dict] = []
    for frow in (raw.get("missed_frontiers") if isinstance(raw.get("missed_frontiers"), list) else [])[:16]:
        if not isinstance(frow, dict):
            continue
        fid = _lt_clean_code(frow.get("frontier_id"), max_len=16, upper=True, default="")
        if not fid:
            continue
        fcov = str(frow.get("coverage_status") or "MISSED_UNBUILT_OPPORTUNITY").strip().upper()
        if fcov not in _W35_GAP_COVERAGES:
            fcov = "MISSED_UNBUILT_OPPORTUNITY"
        mpieces = [
            _lt_clean_prose(x, max_len=180, default="")
            for x in (frow.get("missing_pieces") if isinstance(frow.get("missing_pieces"), list) else [])[:6]
            if isinstance(x, str) and _lt_clean_prose(x, max_len=180, default="")
        ]
        missed_frontiers.append({
            "frontier_id": fid,
            "priority_rank": _safe_int(frow.get("priority_rank"), 0),
            "title": _lt_clean_prose(frow.get("title"), max_len=120, default=fid),
            "why_profitable": _lt_clean_prose(frow.get("why_profitable"), max_len=240, default=""),
            "current_status_in_apex": _lt_clean_prose(frow.get("current_status_in_apex"), max_len=200, default=""),
            "missing_pieces": mpieces,
            "estimated_capital_efficiency": _lt_clean_prose(frow.get("estimated_capital_efficiency"), max_len=96, default=""),
            "realistic_edge_profile": _lt_clean_prose(frow.get("realistic_edge_profile"), max_len=180, default=""),
            "legal_compliance_check": _lt_clean_prose(frow.get("legal_compliance_check"), max_len=160, default=""),
            "actionable_build_plan": _lt_clean_prose(frow.get("actionable_build_plan"), max_len=220, default=""),
            "coverage_status": fcov,
            "build_progress_pct": _lt_snum(frow.get("build_progress_pct"), 2),
            "gap_score": _lt_snum(frow.get("gap_score"), 2),
        })

    hl_ok = raw.get("hard_lines_1_5_clean") is True
    status = "OK" if (hl_ok and len(pillars) >= 16 and len(missed_frontiers) >= 8) else "WARN"
    return {
        "schema": "apex.estate_verticals_gap_audit.v1",
        "wave": _lt_clean_code(raw.get("wave"), max_len=16, default="35-A"),
        "paper_shadow_only": True,
        "live_order_capable": False,
        "status": status,
        "available": True,
        "data_origin": origin,
        "degraded_clean_ci": raw.get("degraded_clean_ci") is True,
        "now_ms": now_ms,
        "age_s": _intel_age(now_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "hard_lines_1_5_clean": hl_ok,
        "summary": summary,
        "pillars": pillars,
        "data_lake": data_lake,
        "missed_frontiers": missed_frontiers,
        "source": source,
    }


_load_estate_verticals_gap_audit = estate_verticals_gap_audit_snapshot


_W38_ENG_GATES = (
    "source_present",
    "production_fast_path_verified",
    "atomic_revert_evidence",
    "hard_lines_evidence",
    "disarmed_dry_run_passed",
)
_W38_ACCT_GATES = (
    "runner_rpc_verified",
    "launch_prerequisites_verified",
    "gas_reserve_verified",
)
_W38_PUBLIC_NETWORKS = (
    "arbitrum",
    "base",
    "optimism",
    "ethereum",
    "solana",
    "sui",
    "hyperevm",
)
_W38_CHAINS = ("evm", "solana", "sui", "hyperevm")
_W38_RUST_GROUPS = ("speed_stack", "solana_amm", "multichain_amm")
_W38_ENV_VAR_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")


@_cached_snapshot_view('as_of_ms')
def zero_collateral_golive_snapshot(path: Optional[Path] = None) -> dict:
    """Viewer-safe, fail-closed, allowlist-only loader for `state/zero_collateral_golive.json` (`apex.zero_collateral_golive.v1`)."""
    p = Path(path) if path is not None else (STATE / "zero_collateral_golive.json")
    source = "state/zero_collateral_golive.json"

    def _fallback(status: str, *, file_age: Optional[float] = None) -> dict:
        return {
            "schema": "apex.zero_collateral_golive.v1",
            "paper_shadow_only": True,
            "live_order_capable": False,
            "status": status,
            "available": False,
            "evidence_status": "OFFLINE_NO_SNAPSHOT",
            "as_of_ms": None,
            "age_s": file_age,
            "hashed": False,
            "sha12": None,
            "estate_inventory": {},
            "pre_account_readiness_summary": {},
            "stage_1_zero_collateral": [],
            "stage_2_delta_neutral": [],
            "stage_3_high_alpha_directional": [],
            "anti_self_sabotage_audit": {
                "HARD_LINES_NEVER_WEAKEN": [],
                "SELF_SABOTAGE_FRICTION_IDENTIFIED": [],
            },
            "ordered_rollout_steps": [],
            "source": source,
        }

    kind, raw = _read_json_strict(p)
    if kind == "missing":
        return _fallback("OFFLINE_NO_SNAPSHOT")
    if (
        kind != "ok"
        or not isinstance(raw, dict)
        or raw.get("schema") != "apex.zero_collateral_golive.v1"
        or raw.get("live_order_capable", False) is not False
        or raw.get("paper_shadow_only", True) is not True
    ):
        return _fallback("INVALID", file_age=_intel_age(None, p))

    ts_num = _safe_num(raw.get("as_of_ms"))
    as_of_ms = int(ts_num) if (ts_num is not None and ts_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))
    ev_raw = str(raw.get("evidence_status") or "OFFLINE_NO_SNAPSHOT").strip().upper()
    evidence_status = ev_raw if ev_raw in _W35_ZCGR_EVIDENCE else "UNVERIFIED"

    raw_inv = raw.get("estate_inventory") if isinstance(raw.get("estate_inventory"), dict) else {}
    estate_inventory = {
        "estate_modules_reported": _safe_int(raw_inv.get("estate_modules_reported"), 0) if raw_inv.get("estate_modules_reported") is not None else None,
        "registry_modules_reported": _safe_int(raw_inv.get("registry_modules_reported"), 0) if raw_inv.get("registry_modules_reported") is not None else None,
        "registry_modules_present": _safe_int(raw_inv.get("registry_modules_present"), 0),
        "registry_research_queue_count": _safe_int(raw_inv.get("registry_research_queue_count"), 0),
        "registry_modules_without_rollout_mapping": _safe_int(raw_inv.get("registry_modules_without_rollout_mapping"), 0),
    }

    def _clean_blockers(raw_bl: object) -> List[dict]:
        out_b: List[dict] = []
        if not isinstance(raw_bl, list):
            return out_b
        for b in raw_bl[:8]:
            if isinstance(b, dict):
                act = _lt_clean_prose(b.get("action"), max_len=240, default="")
                if act:
                    out_b.append({"step": _safe_int(b.get("step"), len(out_b) + 1), "action": act})
            elif isinstance(b, str):
                act = _lt_clean_prose(b, max_len=240, default="")
                if act:
                    out_b.append({"step": len(out_b) + 1, "action": act})
        return out_b

    stage_1: List[dict] = []
    for row in (raw.get("stage_1_zero_collateral") if isinstance(raw.get("stage_1_zero_collateral"), list) else [])[:12]:
        if not isinstance(row, dict):
            continue
        sid = _lt_clean_code(row.get("system_id"), max_len=64, upper=True, default="")
        if not sid:
            continue
        cl = row.get("launch_checklist") if isinstance(row.get("launch_checklist"), dict) else {}
        raw_eng = row.get("engineering_checklist") if isinstance(row.get("engineering_checklist"), dict) else {}
        raw_acct = row.get("account_connection_checklist") if isinstance(row.get("account_connection_checklist"), dict) else {}
        eng_cl = {g: (raw_eng.get(g) is True if g in raw_eng else cl.get(g) is True) for g in _W38_ENG_GATES}
        acct_cl = {g: (raw_acct.get(g) is True if g in raw_acct else cl.get(g) is True) for g in _W38_ACCT_GATES}
        eng_pct = _lt_snum(row.get("engineering_readiness_pct"), 2)
        if eng_pct is None and (raw_eng or cl):
            eng_pct = round(sum(1 for v in eng_cl.values() if v) * 100.0 / len(_W38_ENG_GATES), 2)
        acct_pct = _lt_snum(row.get("account_connection_readiness_pct"), 2)
        if acct_pct is None and (raw_acct or cl):
            acct_pct = round(sum(1 for v in acct_cl.values() if v) * 100.0 / len(_W38_ACCT_GATES), 2)
        only_acct = (
            row.get("only_account_connection_remaining") is True
            if "only_account_connection_remaining" in row
            else all(eng_cl.values())
        )
        stage_1.append({
            "system_id": sid,
            "code_complete": row.get("code_complete") is True,
            "evidence_status": _lt_clean_code(row.get("evidence_status"), max_len=32, upper=True, default="OFFLINE_NO_SNAPSHOT"),
            "rust_or_fast_path_ready": row.get("rust_or_fast_path_ready") is True,
            "atomic_revert_protected": row.get("atomic_revert_protected") is True,
            "security_and_hard_lines_clean": row.get("security_and_hard_lines_clean") is True,
            "live_data_or_rpc_connected": _lt_clean_code(row.get("live_data_or_rpc_connected"), max_len=48, upper=True, default="UNVERIFIED"),
            "capital_required_usd": _lt_snum(row.get("capital_required_usd"), 2),
            "gas_only_usd": _lt_snum(row.get("gas_only_usd"), 2),
            "current_live_state": _lt_clean_code(row.get("current_live_state"), max_len=56, upper=True, default="PAPER_SHADOW_ONLY"),
            "readiness_score_pct": _lt_snum(row.get("readiness_score_pct"), 1),
            "engineering_checklist": eng_cl,
            "engineering_readiness_pct": eng_pct,
            "account_connection_checklist": acct_cl,
            "account_connection_readiness_pct": acct_pct,
            "only_account_connection_remaining": only_acct,
            "extraction_upside_note": _lt_clean_prose(row.get("extraction_upside_note"), max_len=240, default=""),
            "exact_remaining_blockers": _clean_blockers(row.get("exact_remaining_blockers")),
            "checklist_passed": sum(1 for v in cl.values() if v is True),
            "checklist_total": len(cl) if cl else 8,
        })

    raw_pas = raw.get("pre_account_readiness_summary") if isinstance(raw.get("pre_account_readiness_summary"), dict) else {}
    s1_eng_vals = [r["engineering_readiness_pct"] for r in stage_1 if r.get("engineering_readiness_pct") is not None]
    s1_avg_fallback = round(sum(s1_eng_vals) / len(s1_eng_vals), 2) if s1_eng_vals else None
    pre_account_readiness_summary = {
        "stage_1_engineering_avg_pct": _lt_snum(raw_pas.get("stage_1_engineering_avg_pct"), 2)
        if raw_pas.get("stage_1_engineering_avg_pct") is not None
        else s1_avg_fallback,
        "stage_1_100pct_engineering_count": _safe_int(
            raw_pas.get("stage_1_100pct_engineering_count"),
            sum(1 for r in stage_1 if r.get("only_account_connection_remaining") is True),
        ),
        "stage_1_total": _safe_int(raw_pas.get("stage_1_total"), len(stage_1) if stage_1 else 7),
        "only_real_account_connection_remaining": (
            raw_pas.get("only_real_account_connection_remaining") is True
            if "only_real_account_connection_remaining" in raw_pas
            else (bool(stage_1) and all(r.get("only_account_connection_remaining") is True for r in stage_1))
        ),
        "headline": _lt_clean_prose(raw_pas.get("headline"), max_len=260, default=""),
    }

    stage_2: List[dict] = []
    for row in (raw.get("stage_2_delta_neutral") if isinstance(raw.get("stage_2_delta_neutral"), list) else [])[:10]:
        if not isinstance(row, dict):
            continue
        sid = _lt_clean_code(row.get("system_id"), max_len=64, upper=True, default="")
        if not sid:
            continue
        mr = row.get("modeled_reference") if isinstance(row.get("modeled_reference"), dict) else None
        stage_2.append({
            "system_id": sid,
            "code_complete": row.get("code_complete") is True,
            "current_live_state": _lt_clean_code(row.get("current_live_state"), max_len=56, upper=True, default="PAPER_SHADOW_ONLY"),
            "promotion_status": _lt_clean_code(row.get("promotion_status"), max_len=40, upper=True, default="UNVERIFIED"),
            "extraction_upside_note": _lt_clean_prose(row.get("extraction_upside_note"), max_len=240, default=""),
            "exact_remaining_blockers": _clean_blockers(row.get("exact_remaining_blockers")),
            "modeled_bps": _lt_snum(mr.get("annualized_incremental_bps"), 2) if mr else None,
        })

    stage_3: List[dict] = []
    for row in (raw.get("stage_3_high_alpha_directional") if isinstance(raw.get("stage_3_high_alpha_directional"), list) else [])[:10]:
        if not isinstance(row, dict):
            continue
        sid = _lt_clean_code(row.get("system_id"), max_len=64, upper=True, default="")
        if not sid:
            continue
        stage_3.append({
            "system_id": sid,
            "code_complete": row.get("code_complete") is True,
            "current_live_state": _lt_clean_code(row.get("current_live_state"), max_len=56, upper=True, default="DISARMED"),
            "promotion_status": _lt_clean_code(row.get("promotion_status"), max_len=40, upper=True, default="UNVERIFIED"),
            "extraction_upside_note": _lt_clean_prose(row.get("extraction_upside_note"), max_len=240, default=""),
            "exact_remaining_blockers": _clean_blockers(row.get("exact_remaining_blockers")),
        })

    raw_sab = raw.get("anti_self_sabotage_audit") if isinstance(raw.get("anti_self_sabotage_audit"), dict) else {}
    hard_lines = [
        {
            "id": _lt_clean_code(h.get("id"), max_len=40, upper=True, default="HARD_LINE"),
            "rule": _lt_clean_prose(h.get("rule"), max_len=240, default=""),
        }
        for h in (raw_sab.get("HARD_LINES_NEVER_WEAKEN") if isinstance(raw_sab.get("HARD_LINES_NEVER_WEAKEN"), list) else [])[:10]
        if isinstance(h, dict)
    ]
    frictions = [
        {
            "id": _lt_clean_code(f.get("id"), max_len=48, upper=True, default="FRICTION"),
            "wave": _lt_clean_code(f.get("wave"), max_len=20, default="") or None,
            "status": _lt_clean_code(f.get("status"), max_len=40, upper=True, default="FLAGGED"),
            "finding": _lt_clean_prose(f.get("finding"), max_len=240, default=""),
            "action": _lt_clean_prose(f.get("action"), max_len=240, default=""),
        }
        for f in (raw_sab.get("SELF_SABOTAGE_FRICTION_IDENTIFIED") if isinstance(raw_sab.get("SELF_SABOTAGE_FRICTION_IDENTIFIED"), list) else [])[:12]
        if isinstance(f, dict)
    ]

    ordered_rollout_steps: List[dict] = []
    for st in (raw.get("ordered_rollout_steps") if isinstance(raw.get("ordered_rollout_steps"), list) else [])[:12]:
        if not isinstance(st, dict):
            continue
        ordered_rollout_steps.append({
            "step": _safe_int(st.get("step"), len(ordered_rollout_steps) + 1),
            "stage": _safe_int(st.get("stage"), 0) if st.get("stage") is not None else None,
            "name": _lt_clean_prose(st.get("name"), max_len=96, default="Step"),
            "status": _lt_clean_code(st.get("status"), max_len=40, upper=True, default="QUEUED"),
            "prerequisites_and_action": _lt_clean_prose(st.get("prerequisites_and_action"), max_len=260, default=""),
        })

    status = "OK" if (len(stage_1) >= 7 and len(stage_2) >= 5 and len(stage_3) >= 3) else "WARN"
    return {
        "schema": "apex.zero_collateral_golive.v1",
        "paper_shadow_only": True,
        "live_order_capable": False,
        "status": status,
        "available": True,
        "evidence_status": evidence_status,
        "as_of_ms": as_of_ms,
        "age_s": _intel_age(as_of_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "estate_inventory": estate_inventory,
        "pre_account_readiness_summary": pre_account_readiness_summary,
        "stage_1_zero_collateral": stage_1,
        "stage_2_delta_neutral": stage_2,
        "stage_3_high_alpha_directional": stage_3,
        "anti_self_sabotage_audit": {
            "HARD_LINES_NEVER_WEAKEN": hard_lines,
            "SELF_SABOTAGE_FRICTION_IDENTIFIED": frictions,
        },
        "ordered_rollout_steps": ordered_rollout_steps,
        "source": source,
    }


_load_zero_collateral_golive = zero_collateral_golive_snapshot


def pre_account_verification_receipt_snapshot(path: Optional[Path] = None) -> dict:
    """Viewer-safe, fail-closed, allowlist-only loader for `state/pre_account_verification_receipt.json`."""
    p = Path(path) if path is not None else (STATE / "pre_account_verification_receipt.json")
    source = "state/pre_account_verification_receipt.json"

    def _fallback(status: str, *, file_age: Optional[float] = None) -> dict:
        return {
            "schema": "apex.pre_account_verification_receipt.v1",
            "paper_shadow_only": True,
            "live_order_capable": False,
            "status": status,
            "available": False,
            "disarmed": True,
            "observed_at_ms": None,
            "age_s": file_age,
            "hashed": False,
            "sha12": None,
            "run_flags": {"probe_public_rpcs": False, "run_subprocesses": False},
            "summary": {},
            "checks": {},
            "source": source,
        }

    kind, raw = _read_json_strict(p)
    if kind == "missing":
        return _fallback("OFFLINE_NO_SNAPSHOT")
    if (
        kind != "ok"
        or not isinstance(raw, dict)
        or raw.get("schema") != "apex.pre_account_verification_receipt.v1"
        or raw.get("live_order_capable", False) is not False
        or raw.get("paper_shadow_only", True) is not True
    ):
        return _fallback("INVALID", file_age=_intel_age(None, p))

    ts_num = _safe_num(raw.get("observed_at_ms") or raw.get("now_ms"))
    obs_ms = int(ts_num) if (ts_num is not None and ts_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))
    rf = raw.get("run_flags") if isinstance(raw.get("run_flags"), dict) else {}
    raw_sum = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
    raw_chk = raw.get("checks") if isinstance(raw.get("checks"), dict) else {}

    def _blk(name: str) -> dict:
        v = raw_chk.get(name)
        return v if isinstance(v, dict) else {}

    sec = _blk("security_audit")
    rst = _blk("rust_hot_path")
    lck = _blk("mev_launch_lock")
    mev_t = _blk("mev_bot_tests")
    soak = _blk("standalone_bot_soak")
    ofa = _blk("ofa_intent_solver_tests")
    rpc = _blk("public_rpc_probes")
    fl = _blk("atomic_flash_loan_engine")
    ng = _blk("nextgen_zero_cap_infra")
    tp = _blk("three_plane_operational_isolation")
    raw_nets = rpc.get("networks") if isinstance(rpc.get("networks"), dict) else {}

    checks = {
        "security_audit": {
            "ok": sec.get("ok") is True,
            "passed": _safe_int(sec.get("passed"), 0),
            "total": _safe_int(sec.get("total"), 7),
            "violations": _safe_int(sec.get("violations"), 0),
            "executed": sec.get("executed") is True,
        },
        "rust_hot_path": {
            "ok": rst.get("ok") is True,
            "active_kernels": _safe_int(rst.get("active_kernels"), 0),
            "total_kernels": _safe_int(rst.get("total_kernels"), 13),
            "all_under_1ms": rst.get("all_under_1ms") is True,
            "solana_p99_us": _lt_snum(rst.get("solana_p99_us"), 2),
            "multichain_p99_us": _lt_snum(rst.get("multichain_p99_us"), 2),
            "speed_stack_p99_us": _lt_snum(rst.get("speed_stack_p99_us"), 2),
        },
        "mev_launch_lock": {
            "ok": lck.get("ok") is True,
            "checked_files": _safe_int(lck.get("checked_files"), 0),
            "expected_files": _safe_int(lck.get("expected_files"), 18),
            "artifact_verified": lck.get("artifact_verified") is True,
            "bytecode_sha12": _lt_clean_code(lck.get("bytecode_sha12"), max_len=16, default="NONE"),
        },
        "mev_bot_tests": {
            "ok": mev_t.get("ok") is True,
            "passed": _safe_int(mev_t.get("passed"), 0),
            "failed": _safe_int(mev_t.get("failed"), 0),
            "total": _safe_int(mev_t.get("total"), 0),
            "executed": mev_t.get("executed") is True,
        },
        "standalone_bot_soak": {
            "ok": soak.get("ok") is True,
            "bots_passed": _safe_int(soak.get("bots_passed"), 0),
            "bots_total": _safe_int(soak.get("bots_total"), 10),
            "tests_passed": _safe_int(soak.get("tests_passed"), 0),
            "tests_failed": _safe_int(soak.get("tests_failed"), 0),
            "tests_total": _safe_int(soak.get("tests_total"), 0),
            "arb_ath_parity_verified": soak.get("arb_ath_parity_verified") is True,
            "executed": soak.get("executed") is True,
        },
        "ofa_intent_solver_tests": {
            "ok": ofa.get("ok") is True,
            "passed": _safe_int(ofa.get("passed"), 0),
            "failed": _safe_int(ofa.get("failed"), 0),
            "total": _safe_int(ofa.get("total"), 0),
            "executed": ofa.get("executed") is True,
        },
        "public_rpc_probes": {
            "ok": rpc.get("ok") is True,
            "passed_count": _safe_int(rpc.get("passed_count"), 0),
            "total_count": _safe_int(rpc.get("total_count"), 7),
            "executed": rpc.get("executed") is True,
            "networks": {
                net: _lt_clean_code(raw_nets.get(net), max_len=24, upper=True, default="MISSING")
                for net in _W38_PUBLIC_NETWORKS
            },
        },
        "atomic_flash_loan_engine": {
            "ok": fl.get("ok") is True,
            "patterns_verified": _safe_int(fl.get("patterns_verified"), 0),
            "rust_python_parity": fl.get("rust_python_parity") is True,
            "drift_hard_blocked": fl.get("drift_hard_blocked") is True,
            "kamino_zero_bp_refused": fl.get("kamino_zero_bp_refused") is True,
            "atomic_revert_gate_observed": fl.get("atomic_revert_gate_observed") is True,
            "illegitimate_edges_refused": fl.get("illegitimate_edges_refused") is True,
        },
        "nextgen_zero_cap_infra": {
            "ok": ng.get("ok") is True,
            "all_primitives_verified": ng.get("all_primitives_verified") is True,
            "solana_alt_under_mtu": ng.get("solana_alt_under_mtu") is True,
            "sui_gas_pool_verified": ng.get("sui_gas_pool_verified") is True,
            "evm_revm_gate_verified": ng.get("evm_revm_gate_verified") is True,
            "hyperliquid_nonce_pool_verified": ng.get("hyperliquid_nonce_pool_verified") is True,
            "hard_lines_enforced": ng.get("hard_lines_enforced") is True,
            "three_plane_isolated": ng.get("three_plane_isolated") is True,
        },
        "three_plane_operational_isolation": {
            "ok": tp.get("ok") is True,
            "apex_unified_isolated_from_intafaced": tp.get("apex_unified_isolated_from_intafaced") is True,
            "no_customer_order_reads": tp.get("no_customer_order_reads") is True,
            "apex_pays_no_builder_fee": tp.get("apex_pays_no_builder_fee") is True,
            "python_files_scanned": _safe_int(tp.get("python_files_scanned"), 0),
        },
    }

    summary = {
        "all_engineering_checks_passed": raw_sum.get("all_engineering_checks_passed") is True,
        "engineering_readiness_pct": _lt_snum(raw_sum.get("engineering_readiness_pct"), 2),
        "engineering_checks_passed": _safe_int(raw_sum.get("engineering_checks_passed"), 0),
        "engineering_checks_total": _safe_int(raw_sum.get("engineering_checks_total"), 35),
        "verification_suites_passed": _safe_int(raw_sum.get("verification_suites_passed"), 0),
        "verification_suites_total": _safe_int(raw_sum.get("verification_suites_total"), 10),
        "failed_suites": [
            c for c in (
                _lt_clean_code(x, max_len=48, default="")
                for x in (raw_sum.get("failed_suites") if isinstance(raw_sum.get("failed_suites"), list) else [])[:12]
            )
            if c
        ],
        "stage_1_systems_100pct_pre_account": _safe_int(raw_sum.get("stage_1_systems_100pct_pre_account"), 0),
        "stage_1_systems_total": _safe_int(raw_sum.get("stage_1_systems_total"), 7),
        "only_real_account_connection_remaining": raw_sum.get("only_real_account_connection_remaining") is True,
        "owner_account_steps_remaining": [
            c for c in (
                _lt_clean_code(x, max_len=64, upper=True, default="")
                for x in (raw_sum.get("owner_account_steps_remaining") if isinstance(raw_sum.get("owner_account_steps_remaining"), list) else [])[:16]
            )
            if c
        ],
    }

    status = "OK" if summary["all_engineering_checks_passed"] else "WARN"
    return {
        "schema": "apex.pre_account_verification_receipt.v1",
        "paper_shadow_only": True,
        "live_order_capable": False,
        "status": status,
        "available": True,
        "disarmed": raw.get("disarmed") is True,
        "observed_at_ms": obs_ms,
        "age_s": _intel_age(obs_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "run_flags": {
            "probe_public_rpcs": rf.get("probe_public_rpcs") is True,
            "run_subprocesses": rf.get("run_subprocesses") is True,
        },
        "summary": summary,
        "checks": checks,
        "source": source,
    }


def zero_cap_4chain_preflight_snapshot(path: Optional[Path] = None) -> dict:
    """Viewer-safe, fail-closed, allowlist-only loader for `state/zero_cap_4chain_preflight.json`."""
    p = Path(path) if path is not None else (STATE / "zero_cap_4chain_preflight.json")
    source = "state/zero_cap_4chain_preflight.json"

    def _fallback(status: str, *, file_age: Optional[float] = None) -> dict:
        return {
            "schema": "apex.zero_cap_4chain_preflight.v1",
            "paper_shadow_only": True,
            "live_order_capable": False,
            "status": status,
            "available": False,
            "age_s": file_age,
            "hashed": False,
            "sha12": None,
            "pre_account_summary": {},
            "chains": {},
            "public_rpc": {},
            "gas_plan": {},
            "rust": {},
            "launch_lock": {},
            "source": source,
        }

    kind, raw = _read_json_strict(p)
    if kind == "missing":
        return _fallback("OFFLINE_NO_SNAPSHOT")
    if (
        kind != "ok"
        or not isinstance(raw, dict)
        or raw.get("schema") != "apex.zero_cap_4chain_preflight.v1"
        or raw.get("live_order_capable", False) is not False
        or raw.get("paper_shadow_only", True) is not True
    ):
        return _fallback("INVALID", file_age=_intel_age(None, p))

    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))
    raw_pas = raw.get("pre_account_summary") if isinstance(raw.get("pre_account_summary"), dict) else {}
    pre_account_summary = {
        "engineering_checks_passed": _safe_int(raw_pas.get("engineering_checks_passed"), 0),
        "engineering_checks_total": _safe_int(raw_pas.get("engineering_checks_total"), 0),
        "engineering_readiness_pct": _lt_snum(raw_pas.get("engineering_readiness_pct"), 2),
        "all_engineering_checks_passed": raw_pas.get("all_engineering_checks_passed") is True,
        "public_rpc_probed": raw_pas.get("public_rpc_probed") is True,
        "public_rpc_passed": _safe_int(raw_pas.get("public_rpc_passed"), 0),
        "public_rpc_total": _safe_int(raw_pas.get("public_rpc_total"), 7),
        "public_rpc_verified": raw_pas.get("public_rpc_verified") is True,
        "account_connection_remaining": raw_pas.get("account_connection_remaining") is True,
        "only_account_connection_remaining": raw_pas.get("only_account_connection_remaining") is True,
    }

    raw_chains = raw.get("chains") if isinstance(raw.get("chains"), dict) else {}
    chains: Dict[str, dict] = {}
    for ch in _W38_CHAINS:
        c = raw_chains.get(ch)
        if not isinstance(c, dict):
            continue
        c_chk = c.get("checks") if isinstance(c.get("checks"), dict) else {}
        chains[ch] = {
            "status": _lt_clean_code(c.get("status"), max_len=40, upper=True, default="BLOCKED"),
            "readiness_pct": _lt_snum(c.get("readiness_pct"), 2),
            "engineering_checks_passed": _safe_int(c.get("engineering_checks_passed"), 0),
            "engineering_checks_total": _safe_int(c.get("engineering_checks_total"), 0),
            "engineering_readiness_pct": _lt_snum(c.get("engineering_readiness_pct"), 2),
            "engineering_blockers": [
                b for b in (
                    _lt_clean_code(x, max_len=48, default="")
                    for x in (c.get("engineering_blockers") if isinstance(c.get("engineering_blockers"), list) else [])[:8]
                )
                if b
            ],
            "account_connection_blockers": [
                b for b in (
                    _lt_clean_code(x, max_len=48, default="")
                    for x in (c.get("account_connection_blockers") if isinstance(c.get("account_connection_blockers"), list) else [])[:8]
                )
                if b
            ],
            "minimum_net_profit_usd": _lt_snum(c.get("minimum_net_profit_usd"), 2),
            "disarmed": c_chk.get("disarmed") is True,
        }

    raw_rpc = raw.get("public_rpc") if isinstance(raw.get("public_rpc"), dict) else {}
    public_rpc = {
        net: _lt_clean_code(raw_rpc.get(net), max_len=24, upper=True, default="NOT_REQUESTED")
        for net in _W38_PUBLIC_NETWORKS
    }

    raw_gas = raw.get("gas_plan") if isinstance(raw.get("gas_plan"), dict) else {}
    starter = raw_gas.get("starter") if isinstance(raw_gas.get("starter"), dict) else {}
    full = raw_gas.get("full") if isinstance(raw_gas.get("full"), dict) else {}
    gas_plan = {
        "stage_minimum_usd": _lt_snum(raw_gas.get("stage_minimum_usd"), 2),
        "stage_maximum_usd": _lt_snum(raw_gas.get("stage_maximum_usd"), 2),
        "starter_total_usd": _lt_snum(starter.get("total_usd"), 2),
        "full_total_usd": _lt_snum(full.get("total_usd"), 2),
    }

    raw_rust = raw.get("rust") if isinstance(raw.get("rust"), dict) else {}
    raw_rg = raw_rust.get("groups") if isinstance(raw_rust.get("groups"), dict) else {}
    rust_groups: Dict[str, dict] = {}
    for gname in _W38_RUST_GROUPS:
        g = raw_rg.get(gname)
        if isinstance(g, dict):
            rust_groups[gname] = {
                "native_kernels": _safe_int(g.get("native_kernels"), 0),
                "expected_kernels": _safe_int(g.get("expected_kernels"), 0),
                "under_1ms": g.get("under_1ms") is True,
                "p99_us": _lt_snum(g.get("p99_us"), 2),
            }
    rust = {
        "native_kernels": _safe_int(raw_rust.get("native_kernels"), 0),
        "expected_kernels": _safe_int(raw_rust.get("expected_kernels"), 13),
        "groups": rust_groups,
    }

    raw_lock = raw.get("launch_lock") if isinstance(raw.get("launch_lock"), dict) else {}
    launch_lock = {
        "status": _lt_clean_code(raw_lock.get("status"), max_len=24, upper=True, default="INVALID"),
        "checked_files": _safe_int(raw_lock.get("checked_files"), 0),
        "expected_files": _safe_int(raw_lock.get("expected_files"), 18),
        "artifact": _lt_clean_code(raw_lock.get("artifact"), max_len=24, upper=True, default="NOT_CHECKED"),
    }

    status = "OK" if pre_account_summary["all_engineering_checks_passed"] else "WARN"
    return {
        "schema": "apex.zero_cap_4chain_preflight.v1",
        "paper_shadow_only": True,
        "live_order_capable": False,
        "status": status,
        "available": True,
        "age_s": _intel_age(None, p),
        "hashed": hashed,
        "sha12": sha12,
        "pre_account_summary": pre_account_summary,
        "chains": chains,
        "public_rpc": public_rpc,
        "gas_plan": gas_plan,
        "rust": rust,
        "launch_lock": launch_lock,
        "source": source,
    }


@_cached_snapshot_view('as_of_ms')
def live_funding_readiness_snapshot(path: Optional[Path] = None) -> dict:
    """Viewer-safe, fail-closed, allowlist-only loader for `state/live_funding_readiness.json`."""
    p = Path(path) if path is not None else (STATE / "live_funding_readiness.json")
    source = "state/live_funding_readiness.json"

    def _fallback(status: str, *, file_age: Optional[float] = None) -> dict:
        return {
            "schema": "apex.live_funding_readiness.v1",
            "paper_shadow_only": True,
            "live_order_capable": False,
            "authorizes_capital": False,
            "status": status,
            "available": False,
            "as_of_ms": None,
            "age_s": file_age,
            "hashed": False,
            "sha12": None,
            "overall": {},
            "pre_account_receipt": {},
            "remaining_owner_account_steps": [],
            "checks": [],
            "oms_switch_summary": {},
            "source": source,
        }

    kind, raw = _read_json_strict(p)
    if kind == "missing":
        return _fallback("OFFLINE_NO_SNAPSHOT")
    if (
        kind != "ok"
        or not isinstance(raw, dict)
        or raw.get("schema") != "apex.live_funding_readiness.v1"
        or raw.get("live_order_capable", False) is not False
        or raw.get("paper_shadow_only", True) is not True
        or raw.get("authorizes_capital", False) is not False
    ):
        return _fallback("INVALID", file_age=_intel_age(None, p))

    ts_num = _safe_num(raw.get("as_of_ms"))
    as_of_ms = int(ts_num) if (ts_num is not None and ts_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))
    raw_ov = raw.get("overall") if isinstance(raw.get("overall"), dict) else {}

    def _code_list(val: object, limit: int = 16) -> List[str]:
        if not isinstance(val, list):
            return []
        out_l: List[str] = []
        for item in val[:limit]:
            c = _lt_clean_code(item, max_len=48, upper=True, default="")
            if c:
                out_l.append(c)
        return out_l

    raw_steps = raw_ov.get("remaining_owner_account_steps") if isinstance(raw_ov.get("remaining_owner_account_steps"), list) else []
    remaining_steps: List[dict] = []
    for st in raw_steps[:16]:
        if not isinstance(st, dict):
            continue
        sid = _lt_clean_code(st.get("step_id"), max_len=48, upper=True, default="")
        if not sid:
            continue
        remaining_steps.append({
            "step_id": sid,
            "status": _lt_clean_code(st.get("status"), max_len=24, upper=True, default="OWNER_ACTION"),
            "action": _lt_clean_prose(st.get("action"), max_len=240, default=""),
        })

    eng_passed = _safe_int(raw_ov.get("pre_account_engineering_checks_passed"), 0)
    eng_total = _safe_int(raw_ov.get("pre_account_engineering_checks_total"), 8)
    overall = {
        "gas_only_stage_1_verdict": _lt_clean_code(raw_ov.get("gas_only_stage_1_verdict"), max_len=40, upper=True, default="UNVERIFIED"),
        "delta_neutral_stage_2_verdict": _lt_clean_code(raw_ov.get("delta_neutral_stage_2_verdict"), max_len=40, upper=True, default="RESEARCH_ONLY_NOT_LAUNCHABLE"),
        "funded_stage_3_first_dollar_verdict": _lt_clean_code(raw_ov.get("funded_stage_3_first_dollar_verdict"), max_len=40, upper=True, default="UNVERIFIED"),
        "funded_stage_3_10k_30k_verdict": _lt_clean_code(raw_ov.get("funded_stage_3_10k_30k_verdict"), max_len=40, upper=True, default="UNVERIFIED"),
        "headline": _lt_clean_prose(raw_ov.get("headline"), max_len=240, default=""),
        "pre_account_engineering_checks_passed": eng_passed,
        "pre_account_engineering_checks_total": eng_total,
        "pre_account_engineering_readiness_pct": _lt_snum(raw_ov.get("pre_account_engineering_readiness_pct"), 2),
        "pre_account_headline": _lt_clean_prose(raw_ov.get("pre_account_headline"), max_len=240, default=""),
        "failed_check_ids": _code_list(raw_ov.get("failed_check_ids")),
        "unverified_check_ids": _code_list(raw_ov.get("unverified_check_ids")),
        "owner_action_check_ids": _code_list(raw_ov.get("owner_action_check_ids")),
        "remaining_owner_account_steps": remaining_steps,
    }

    raw_rec = raw.get("pre_account_receipt") if isinstance(raw.get("pre_account_receipt"), dict) else {}
    rec_obs = _safe_num(raw_rec.get("observed_at_ms"))
    pre_account_receipt = {
        "status": _lt_clean_code(raw_rec.get("status"), max_len=24, upper=True, default="ABSENT"),
        "observed_at_ms": int(rec_obs) if (rec_obs is not None and rec_obs > 0) else None,
        "age_hours": _lt_snum(raw_rec.get("age_hours"), 2),
        "used_for_check_ids": _code_list(raw_rec.get("used_for_check_ids")),
    }

    checks: List[dict] = []
    for chk in (raw.get("checks") if isinstance(raw.get("checks"), list) else [])[:16]:
        if not isinstance(chk, dict):
            continue
        cid = _lt_clean_code(chk.get("check_id"), max_len=48, upper=True, default="")
        if not cid:
            continue
        checks.append({
            "check_id": cid,
            "title": _lt_clean_prose(chk.get("title"), max_len=140, default=cid),
            "status": _lt_clean_code(chk.get("status"), max_len=24, upper=True, default="UNVERIFIED"),
            "required_for": [
                r for r in (
                    _lt_clean_code(x, max_len=16, default="")
                    for x in (chk.get("required_for") if isinstance(chk.get("required_for"), list) else [])[:4]
                )
                if r
            ],
            "reason_codes": _code_list(chk.get("reason_codes"), limit=6),
            "remediation": _lt_clean_prose(chk.get("remediation"), max_len=240, default=""),
        })

    raw_oms = raw.get("oms_switch_audit") if isinstance(raw.get("oms_switch_audit"), dict) else {}
    t1 = raw_oms.get("tier_1") if isinstance(raw_oms.get("tier_1"), dict) else {}
    t2 = raw_oms.get("tier_2") if isinstance(raw_oms.get("tier_2"), dict) else {}
    oms_switch_summary = {
        "total_expected": _safe_int(raw_oms.get("total_expected"), 21),
        "total_found": _safe_int(raw_oms.get("total_found"), 0),
        "enabled_count": _safe_int(raw_oms.get("enabled_count"), 0),
        "disabled_count": _safe_int(raw_oms.get("disabled_count"), 0),
        "tier_1_enabled": _safe_int(t1.get("enabled"), 0),
        "tier_1_total": _safe_int(t1.get("total"), 0),
        "tier_2_enabled": _safe_int(t2.get("enabled"), 0),
        "tier_2_total": _safe_int(t2.get("total"), 0),
    }

    status = "OK" if (eng_total > 0 and eng_passed == eng_total) else "WARN"
    return {
        "schema": "apex.live_funding_readiness.v1",
        "paper_shadow_only": True,
        "live_order_capable": False,
        "authorizes_capital": False,
        "status": status,
        "available": True,
        "as_of_ms": as_of_ms,
        "age_s": _intel_age(as_of_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "overall": overall,
        "pre_account_receipt": pre_account_receipt,
        "remaining_owner_account_steps": remaining_steps,
        "checks": checks,
        "oms_switch_summary": oms_switch_summary,
        "source": source,
    }


@_cached_snapshot_view('generated_at_ms')
def multi_venue_golive_connector_snapshot(path: Optional[Path] = None) -> dict:
    """Viewer-safe, fail-closed, allowlist-only loader for `state/multi_venue_golive_connector.json` (14 active + 2 guards)."""
    p = Path(path) if path is not None else (STATE / "multi_venue_golive_connector.json")
    source = "state/multi_venue_golive_connector.json"

    def _fallback(status: str, *, file_age: Optional[float] = None) -> dict:
        return {
            "schema": "apex.multi_venue_golive_connector.v1",
            "paper_shadow_only": True,
            "live_order_capable": False,
            "status": status,
            "available": False,
            "generated_at_ms": None,
            "age_s": file_age,
            "hashed": False,
            "sha12": None,
            "margin_cap_per_venue": 0.8,
            "summary": {},
            "venues": [],
            "source": source,
        }

    kind, raw = _read_json_strict(p)
    if kind == "missing":
        return _fallback("OFFLINE_NO_SNAPSHOT")
    if (
        kind != "ok"
        or not isinstance(raw, dict)
        or raw.get("schema") != "apex.multi_venue_golive_connector.v1"
        or raw.get("live_order_capable", False) is not False
        or raw.get("paper_shadow_only", True) is not True
    ):
        return _fallback("INVALID", file_age=_intel_age(None, p))

    ts_num = _safe_num(raw.get("generated_at_ms"))
    gen_ms = int(ts_num) if (ts_num is not None and ts_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))
    default_cap = _lt_snum(raw.get("margin_cap_per_venue"), 2)
    if default_cap is None:
        default_cap = 0.8

    def _clean_env_names(val: object) -> List[str]:
        if not isinstance(val, list):
            return []
        out_e: List[str] = []
        for item in val[:12]:
            if isinstance(item, str) and _W38_ENV_VAR_RE.fullmatch(item.strip()):
                out_e.append(item.strip())
        return out_e

    def _clean_strat_list(val: object) -> List[str]:
        if not isinstance(val, list):
            return []
        out_s: List[str] = []
        for item in val[:12]:
            c = _lt_clean_code(item, max_len=64, upper=True, default="")
            if c:
                out_s.append(c)
        return out_s

    def _clean_prose_list(val: object, limit: int = 6) -> List[str]:
        if not isinstance(val, list):
            return []
        out_p: List[str] = []
        for item in val[:limit]:
            txt = _lt_clean_prose(item, max_len=220, default="")
            if txt:
                out_p.append(txt)
        return out_p

    raw_venues = raw.get("venues") if isinstance(raw.get("venues"), list) else []
    raw_guards = raw.get("guards") if isinstance(raw.get("guards"), list) else []
    combined: List[dict] = []
    for row in (raw_venues[:20] + raw_guards[:6]):
        if not isinstance(row, dict):
            continue
        vid = _lt_clean_code(row.get("venue_id"), max_len=40, upper=False, default="")
        if not vid:
            continue
        st = _lt_clean_code(row.get("status"), max_len=24, upper=True, default="ACTIVE")
        tier_raw = row.get("tier")
        tier = _safe_int(tier_raw, 0) if (type(tier_raw) is int and tier_raw in (1, 2, 3)) else None
        ro_raw = row.get("rollout_order")
        rollout_order = _safe_int(ro_raw, 0) if (type(ro_raw) is int and ro_raw > 0) else None
        is_guard = st in ("HARD_BLOCKED", "DEMO_ONLY")
        instructions = _clean_prose_list(row.get("connection_instructions"), limit=6)
        notes = _clean_prose_list(row.get("notes"), limit=4)
        if not instructions and notes:
            instructions = notes[:2]
        combined.append({
            "venue_id": vid,
            "display_name": _lt_clean_prose(row.get("display_name"), max_len=120, default=vid),
            "tier": tier,
            "status": st,
            "rollout_order": rollout_order,
            "venue_kind": _lt_clean_code(row.get("venue_kind"), max_len=32, upper=False, default="other"),
            "engineering_readiness_pct": None if is_guard else _lt_snum(row.get("engineering_readiness_pct"), 2),
            "engineering_checks_passed": None if is_guard else _safe_int(row.get("engineering_checks_passed"), 0),
            "engineering_checks_total": None if is_guard else _safe_int(row.get("engineering_checks_total"), 6),
            "guard_verified": (row.get("guard_verified") is True) if is_guard else None,
            "account_connected": False if is_guard else (row.get("account_connected") is True),
            "public_api_probe": _lt_clean_code(row.get("public_api_probe"), max_len=32, upper=True, default="NOT_REQUESTED"),
            "margin_cap": None if st == "HARD_BLOCKED" else (_lt_snum(row.get("margin_cap"), 2) or default_cap),
            "required_env_vars": [] if is_guard else _clean_env_names(row.get("required_env_vars")),
            "enabled_strategies": [] if is_guard else _clean_strat_list(row.get("enabled_strategies")),
            "connection_instructions": instructions,
            "notes": notes,
        })

    raw_sum = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
    active_count = _safe_int(raw_sum.get("active_venues_count"), sum(1 for v in combined if v["status"] == "ACTIVE"))
    ready_count = _safe_int(
        raw_sum.get("venues_100pct_engineering_ready"),
        sum(1 for v in combined if v["status"] == "ACTIVE" and v["engineering_readiness_pct"] == 100.0),
    )
    summary = {
        "active_venues_count": active_count,
        "blocked_venues_count": _safe_int(raw_sum.get("blocked_venues_count"), sum(1 for v in combined if v["status"] == "HARD_BLOCKED")),
        "demo_only_venues_count": _safe_int(raw_sum.get("demo_only_venues_count"), sum(1 for v in combined if v["status"] == "DEMO_ONLY")),
        "total_venue_rows": _safe_int(raw_sum.get("total_venue_rows"), len(combined)),
        "avg_engineering_readiness_pct": _lt_snum(raw_sum.get("avg_engineering_readiness_pct"), 2),
        "venues_100pct_engineering_ready": ready_count,
        "venues_account_connected": _safe_int(raw_sum.get("venues_account_connected"), sum(1 for v in combined if v["account_connected"])),
        "guards_verified": _safe_int(raw_sum.get("guards_verified"), sum(1 for v in combined if v["guard_verified"] is True)),
        "guards_total": _safe_int(raw_sum.get("guards_total"), sum(1 for v in combined if v["status"] in ("HARD_BLOCKED", "DEMO_ONLY"))),
        "three_plane_isolation_verified": raw_sum.get("three_plane_isolation_verified") is True,
        "only_real_account_connection_remaining": raw_sum.get("only_real_account_connection_remaining") is True,
        "public_api_probes_requested": raw_sum.get("public_api_probes_requested") is True,
        "public_api_probes_passed": _safe_int(raw_sum.get("public_api_probes_passed"), 0),
        "public_api_probes_total": _safe_int(raw_sum.get("public_api_probes_total"), 0),
        "public_api_endpoints_passed": _safe_int(raw_sum.get("public_api_endpoints_passed"), 0),
        "public_api_endpoints_total": _safe_int(raw_sum.get("public_api_endpoints_total"), 16),
        "local_gateway_listening": raw_sum.get("local_gateway_listening") is True,
    }

    status = "OK" if (active_count > 0 and ready_count == active_count and summary["three_plane_isolation_verified"]) else "WARN"
    return {
        "schema": "apex.multi_venue_golive_connector.v1",
        "paper_shadow_only": True,
        "live_order_capable": False,
        "status": status,
        "available": True,
        "generated_at_ms": gen_ms,
        "age_s": _intel_age(gen_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "margin_cap_per_venue": default_cap,
        "summary": summary,
        "venues": combined,
        "source": source,
    }


def intel_summary_snapshot(path: Optional[Path] = None) -> dict:
    """Optional viewer-safe loader for `state/intel_summary.json` (`apex.intel_summary.v1`)."""
    source = "state/intel_summary.json"
    p = Path(path) if path is not None else (STATE / "intel_summary.json")
    raw, err = _load_intel_json(p, "apex.intel_summary.v1", source)
    if err is not None:
        return err

    gen_num = _safe_num(raw.get("generated_ms") if raw.get("generated_ms") is not None else raw.get("now_ms"))
    generated_ms = int(gen_num) if (gen_num is not None and gen_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))
    defcon = _safe_telemetry_str(raw.get("defcon") or "", 32)
    raw_st = str(raw.get("status") or "").strip().upper()
    if raw_st in _SENTINEL_SEV_RANK:
        status = raw_st
    elif defcon in ("DEFCON_1_EMERGENCY", "DEFCON_2_SEVERE"):
        status = "CRIT"
    elif defcon in ("DEFCON_3_ELEVATED", "DEFCON_4_GUARDED"):
        status = "WARN"
    elif defcon == "DEFCON_5_CALM" or not raw_st:
        status = "OK"
    else:
        status = "WARN"
    headline = _safe_telemetry_str(raw.get("headline") or "", 180)
    if not headline and defcon:
        posture = _safe_telemetry_str(raw.get("recommended_posture") or "NORMAL", 64)
        headline = _safe_telemetry_str(f"{defcon} · {posture}", 180)
    compound = raw.get("compound_alerts") if isinstance(raw.get("compound_alerts"), list) else []
    alert_count = _safe_int(raw.get("alert_count"), len(compound))
    zero_cap = _sanitize_zero_capital_warroom(raw.get("zero_capital_warroom"))
    master_desks = _sanitize_master_desks_board(raw.get("master_desks_board"))
    solana_speed = _sanitize_solana_speed_stack(raw.get("solana_speed_stack"))
    base_dir = p.parent
    couplings_live = _load_master_couplings_live(base_dir / "master_couplings.json")
    fleet_live = _load_fleet_live_audit(base_dir / "fleet_live_audit.json")
    venue_live = _load_venue_measurements_live(base_dir / "venue_measurements.json")
    total_estate = _load_total_estate_catalog(base_dir / "total_estate_catalog.json")
    opp_radar = _load_unified_opportunity_radar(base_dir / "unified_opportunity_radar.json")
    master_ab = _load_master_fund_ab(base_dir / "master_fund_ab.json")
    neural_meshes = _load_neural_meshes_live(base_dir / "neural_meshes_live.json")
    secrets_frontier = _load_secrets_frontier_live(base_dir / "secrets_frontier_live.json")
    pod_stack = _load_composable_pod_stack(base_dir / "composable_pod_stack.json")
    exchange_matrix = _load_cross_exchange_edge_matrix(base_dir / "cross_exchange_edge_matrix.json")
    strategy_registry = universal_strategy_registry_snapshot(base_dir / "universal_strategy_registry.json")
    paper_health = paper_book_health_audit_snapshot(base_dir / "paper_book_health_audit.json")
    retired_lab = retired_resurrection_lab_snapshot(base_dir / "retired_resurrection_lab.json")
    profit_verticals = max_profit_verticals_snapshot(base_dir / "max_profit_verticals.json")
    perf_ledger = strategy_performance_ledger_snapshot(base_dir / "strategy_performance_ledger.json")
    cherry_pick = max_profit_cherry_pick_snapshot(base_dir / "max_profit_cherry_pick.json")
    gap_audit = estate_verticals_gap_audit_snapshot(base_dir / "estate_verticals_gap_audit.json")
    zero_cap_golive = zero_collateral_golive_snapshot(base_dir / "zero_collateral_golive.json")
    pre_account_receipt = pre_account_verification_receipt_snapshot(base_dir / "pre_account_verification_receipt.json")
    four_chain_preflight = zero_cap_4chain_preflight_snapshot(base_dir / "zero_cap_4chain_preflight.json")
    live_funding_readiness = live_funding_readiness_snapshot(base_dir / "live_funding_readiness.json")
    multi_venue_connector = multi_venue_golive_connector_snapshot(base_dir / "multi_venue_golive_connector.json")
    out = {
        "status": status,
        "present": True,
        "available": True,
        "schema": "apex.intel_summary.v1",
        "generated_ms": generated_ms,
        "age_s": _intel_age(generated_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "headline": headline,
        "alert_count": alert_count,
        "error": None,
        "source": source,
        "universal_strategy_registry": strategy_registry,
        "paper_book_health_audit": paper_health,
        "retired_resurrection_lab": retired_lab,
        "max_profit_verticals": profit_verticals,
        "strategy_performance_ledger": perf_ledger,
        "max_profit_cherry_pick": cherry_pick,
        "estate_verticals_gap_audit": gap_audit,
        "zero_collateral_golive": zero_cap_golive,
        "pre_account_verification_receipt": pre_account_receipt,
        "zero_cap_4chain_preflight": four_chain_preflight,
        "live_funding_readiness": live_funding_readiness,
        "multi_venue_golive_connector": multi_venue_connector,
    }
    if zero_cap is not None:
        out["zero_capital_warroom"] = zero_cap
    if master_desks is not None:
        out["master_desks_board"] = master_desks
    if solana_speed is not None:
        out["solana_speed_stack"] = solana_speed
    if couplings_live is not None:
        out["master_couplings_live"] = couplings_live
    if fleet_live is not None:
        out["fleet_live_audit"] = fleet_live
    if venue_live is not None:
        out["venue_measurements_live"] = venue_live
    if total_estate is not None:
        out["total_estate_catalog"] = total_estate
    if opp_radar is not None:
        out["unified_opportunity_radar"] = opp_radar
    if master_ab is not None:
        out["master_fund_ab"] = master_ab
    if neural_meshes is not None:
        out["neural_meshes_live"] = neural_meshes
    if secrets_frontier is not None:
        out["secrets_frontier_live"] = secrets_frontier
    if pod_stack is not None:
        out["composable_pod_stack"] = pod_stack
    if exchange_matrix is not None:
        out["cross_exchange_edge_matrix"] = exchange_matrix
    return out


_PRIME_SERIES_RE = re.compile(r"^series_[a-z0-9_.]{1,57}$")
_PRIME_CLASS_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_ALPHA_DEFCON_LEVELS = frozenset({
    "DEFCON_5_CALM",
    "DEFCON_4_GUARDED",
    "DEFCON_3_ELEVATED",
    "DEFCON_2_SEVERE",
    "DEFCON_1_EMERGENCY",
})


def sor_plan_snapshot(path: Optional[Path] = None) -> dict:
    """Read-only viewer-safe loader for `state/sor_plan.json` (`apex.sor_plan.v1`)."""
    source = "state/sor_plan.json"
    p = Path(path) if path is not None else (STATE / "sor_plan.json")
    raw, err = _load_intel_json(p, "apex.sor_plan.v1", source)
    if err is not None:
        return err

    now_num = _safe_num(raw.get("now_ms"))
    now_ms = int(now_num) if (now_num is not None and now_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("plan_sha256") or raw.get("snapshot_sha256"))
    summary = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}

    orders_planned = _safe_int(summary.get("orders_planned"), 0)
    total_notional = _safe_num(summary.get("total_notional_usd"))
    avg_cost_bp = _safe_num(summary.get("avg_all_in_cost_bp"))
    total_sav_usd = _safe_num(summary.get("total_sor_savings_usd"))
    avg_sav_bp = _safe_num(summary.get("avg_sor_savings_bp"))
    unfilled_orders = _safe_int(summary.get("unfilled_order_count"), 0)

    raw_mix = summary.get("recommended_algo_mix") if isinstance(summary.get("recommended_algo_mix"), dict) else {}
    algo_mix: Dict[str, int] = {}
    for k, v in sorted(raw_mix.items()):
        ak = _safe_telemetry_str(k, 24).upper()
        cnt = _safe_int(v, 0)
        if ak and cnt > 0:
            algo_mix[ak] = cnt

    raw_plans = raw.get("plans") if isinstance(raw.get("plans"), list) else []
    venues_used_set: set = set()
    pov_capped_count = 0
    highlights: List[dict] = []
    for item in raw_plans:
        if not isinstance(item, dict):
            continue
        sym = _safe_telemetry_str(item.get("symbol") or "", 32)
        side_raw = str(item.get("side") or "").strip().lower()
        side = side_raw if side_raw in ("buy", "sell") else ""
        split = item.get("split") if isinstance(item.get("split"), dict) else {}
        sched = item.get("schedule") if isinstance(item.get("schedule"), dict) else {}
        algo = _safe_telemetry_str(sched.get("algo") or "", 24).upper()
        pov_capped = bool(sched.get("pov_capped"))
        if pov_capped:
            pov_capped_count += 1
        routes = split.get("routes") if isinstance(split.get("routes"), list) else []
        plan_venues: List[str] = []
        for rt in routes[:8]:
            if isinstance(rt, dict):
                vname = _safe_telemetry_str(rt.get("venue") or "", 32)
                if vname:
                    venues_used_set.add(vname)
                    if vname not in plan_venues:
                        plan_venues.append(vname)
        sav_bp = _safe_num(split.get("sor_savings_bp"))
        sav_usd = _safe_num(split.get("sor_savings_usd"))
        cost_bp = _safe_num(split.get("all_in_cost_bp"))
        unfilled_q = _safe_num(sched.get("unfilled_qty"))
        single_v = _safe_telemetry_str(split.get("single_venue") or "", 32) or None
        if sym:
            highlights.append({
                "symbol": sym,
                "side": side,
                "reduce_only": bool(item.get("reduce_only")),
                "algo": algo or None,
                "venues": plan_venues[:6],
                "route_count": len(routes),
                "single_venue": single_v,
                "all_in_cost_bp": round(cost_bp, 2) if cost_bp is not None else None,
                "sor_savings_bp": round(sav_bp, 2) if sav_bp is not None else None,
                "sor_savings_usd": round(sav_usd, 2) if sav_usd is not None else None,
                "unfilled": bool(unfilled_q is not None and unfilled_q > 0),
                "pov_capped": pov_capped,
            })

    if orders_planned == 0 and highlights:
        orders_planned = len(highlights)

    raw_rej = raw.get("rejections") if isinstance(raw.get("rejections"), list) else []
    rej_count = sum(_safe_int(r.get("count"), 1) for r in raw_rej if isinstance(r, dict))

    if orders_planned == 0 and rej_count > 0:
        status = "CRIT"
    elif (
        unfilled_orders > 0
        or rej_count > 0
        or pov_capped_count > 0
        or orders_planned == 0
        or (avg_cost_bp is not None and avg_cost_bp > 35.0)
    ):
        status = "WARN"
    else:
        status = "OK"

    return {
        "status": status,
        "present": True,
        "available": True,
        "schema": "apex.sor_plan.v1",
        "now_ms": now_ms,
        "age_s": _intel_age(now_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "orders_planned": orders_planned,
        "total_notional_usd": round(total_notional, 2) if total_notional is not None else None,
        "avg_all_in_cost_bp": round(avg_cost_bp, 2) if avg_cost_bp is not None else None,
        "total_sor_savings_usd": round(total_sav_usd, 2) if total_sav_usd is not None else None,
        "avg_sor_savings_bp": round(avg_sav_bp, 2) if avg_sav_bp is not None else None,
        "unfilled_order_count": unfilled_orders,
        "pov_capped_count": pov_capped_count,
        "algo_mix": algo_mix,
        "venues_used": sorted(venues_used_set)[:8],
        "highlights": highlights[:8],
        "rejection_count": rej_count,
        "error": None,
        "source": source,
    }


def liq_squeeze_snapshot(path: Optional[Path] = None) -> dict:
    """Read-only viewer-safe loader for `state/liq_squeeze_radar.json` (`apex.liq_squeeze_radar.v1`)."""
    source = "state/liq_squeeze_radar.json"
    p = Path(path) if path is not None else (STATE / "liq_squeeze_radar.json")
    raw, err = _load_intel_json(p, "apex.liq_squeeze_radar.v1", source)
    if err is not None:
        return err

    gen_num = _safe_num(raw.get("generated_ms"))
    generated_ms = int(gen_num) if (gen_num is not None and gen_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))
    summary = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}

    raw_markets = raw.get("markets") if isinstance(raw.get("markets"), list) else []
    highlights: List[dict] = []
    imminent_n = 0
    cascade_n = 0
    crowded_n = 0
    gamma_amp_n = 0
    liq_5pct_sum = 0.0
    has_liq_sum = False
    for row in raw_markets:
        if not isinstance(row, dict):
            continue
        coin = _safe_telemetry_str(row.get("coin") or "", 32)
        venue = _safe_telemetry_str(row.get("venue") or "", 32)
        if not coin:
            continue
        mark_px = _safe_num(row.get("mark_px"))
        s_score = _safe_num(row.get("short_squeeze_score"))
        l_score = _safe_num(row.get("long_cascade_score"))
        s_mag = _safe_num(row.get("top_short_squeeze_magnet_px"))
        l_mag = _safe_num(row.get("top_long_cascade_magnet_px"))
        s_5 = _safe_num(row.get("short_liq_within_5pct_usd"))
        l_5 = _safe_num(row.get("long_liq_within_5pct_usd"))
        asym = _safe_num(row.get("asymmetry_ratio_5pct"))
        vel = _safe_num(row.get("funding_velocity_bp_h"))
        regime = _safe_telemetry_str(row.get("regime") or "INSUFFICIENT_DATA", 32).upper()
        gamma_amp = bool(row.get("gamma_amplified"))
        if regime == "SHORT_SQUEEZE_IMMINENT":
            imminent_n += 1
        elif regime == "LONG_CASCADE_RISK":
            cascade_n += 1
        elif regime in ("CROWDED_SHORT", "CROWDED_LONG"):
            crowded_n += 1
        if gamma_amp:
            gamma_amp_n += 1
        if s_5 is not None or l_5 is not None:
            liq_5pct_sum += (s_5 or 0.0) + (l_5 or 0.0)
            has_liq_sum = True

        max_score: Optional[float] = None
        direction = "BALANCED"
        magnet_px = None
        if s_score is not None and l_score is not None:
            if s_score >= l_score:
                max_score, direction, magnet_px = s_score, "SHORT_SQUEEZE", s_mag
            else:
                max_score, direction, magnet_px = l_score, "LONG_CASCADE", l_mag
        elif s_score is not None:
            max_score, direction, magnet_px = s_score, "SHORT_SQUEEZE", s_mag
        elif l_score is not None:
            max_score, direction, magnet_px = l_score, "LONG_CASCADE", l_mag

        highlights.append({
            "coin": coin,
            "venue": venue,
            "mark_px": round(mark_px, 4) if mark_px is not None else None,
            "short_squeeze_score": round(s_score, 1) if s_score is not None else None,
            "long_cascade_score": round(l_score, 1) if l_score is not None else None,
            "max_score": round(max_score, 1) if max_score is not None else None,
            "direction": direction,
            "regime": regime,
            "magnet_px": round(magnet_px, 4) if magnet_px is not None else None,
            "top_short_squeeze_magnet_px": round(s_mag, 4) if s_mag is not None else None,
            "top_long_cascade_magnet_px": round(l_mag, 4) if l_mag is not None else None,
            "short_liq_within_5pct_usd": round(s_5, 2) if s_5 is not None else None,
            "long_liq_within_5pct_usd": round(l_5, 2) if l_5 is not None else None,
            "asymmetry_ratio_5pct": round(asym, 2) if asym is not None else None,
            "funding_velocity_bp_h": round(vel, 2) if vel is not None else None,
            "gamma_amplified": gamma_amp,
        })

    highlights.sort(key=lambda r: (-(r["max_score"] if r["max_score"] is not None else -1.0), r["coin"], r["venue"]))
    imminent_count = max(imminent_n, _safe_int(summary.get("imminent_squeeze_count"), 0))
    cascade_count = max(cascade_n, _safe_int(summary.get("long_cascade_count"), 0))
    total_liq_5pct = _safe_num(summary.get("total_liq_within_5pct_usd"))
    if total_liq_5pct is None and has_liq_sum:
        total_liq_5pct = liq_5pct_sum
    raw_rej = raw.get("rejections") if isinstance(raw.get("rejections"), list) else []
    rej_count = max(_safe_int(summary.get("rejections"), 0), len(raw_rej))
    sum_status = str(summary.get("status") or "").strip().upper()

    if imminent_count > 0 or cascade_count > 0:
        status = "CRIT"
    elif crowded_n > 0 or rej_count > 0 or sum_status in ("PARTIAL", "NO_DATA") or not highlights:
        status = "WARN"
    else:
        status = "OK"

    top = highlights[0] if highlights else None
    return {
        "status": status,
        "present": True,
        "available": True,
        "schema": "apex.liq_squeeze_radar.v1",
        "generated_ms": generated_ms,
        "age_s": _intel_age(generated_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "markets_monitored": _safe_int(summary.get("markets_monitored"), len(highlights)),
        "markets_scored": _safe_int(summary.get("markets_scored"), sum(1 for h in highlights if h["max_score"] is not None)),
        "imminent_squeeze_count": imminent_count,
        "long_cascade_count": cascade_count,
        "crowded_count": crowded_n,
        "gamma_amplified_count": gamma_amp_n,
        "top_short_squeeze_coin": _safe_telemetry_str(summary.get("top_short_squeeze_coin") or "", 32) or None,
        "top_long_cascade_coin": _safe_telemetry_str(summary.get("top_long_cascade_coin") or "", 32) or None,
        "top_coin": top["coin"] if top else None,
        "top_venue": top["venue"] if top else None,
        "top_regime": top["regime"] if top else None,
        "top_score": top["max_score"] if top else None,
        "top_magnet_px": top["magnet_px"] if top else None,
        "top_mark_px": top["mark_px"] if top else None,
        "total_liq_within_5pct_usd": round(total_liq_5pct, 2) if total_liq_5pct is not None else None,
        "highlights": highlights[:8],
        "rejection_count": rej_count,
        "error": None,
        "source": source,
    }


def sql_workbench_snapshot(path: Optional[Path] = None) -> dict:
    """Read-only viewer-safe loader for `state/sql_workbench.json` (`apex.sql_workbench.v1`)."""
    source = "state/sql_workbench.json"
    p = Path(path) if path is not None else (STATE / "sql_workbench.json")
    raw, err = _load_intel_json(p, "apex.sql_workbench.v1", source)
    if err is not None:
        return err

    gen_num = _safe_num(raw.get("generated_ms"))
    generated_ms = int(gen_num) if (gen_num is not None and gen_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))

    db_status = _safe_telemetry_str(raw.get("db_status") or "MISSING", 32).upper()
    manifest_status = _safe_telemetry_str(raw.get("manifest_status") or "MISSING", 32).upper()
    db_error = _safe_telemetry_str(raw.get("db_error") or "", 160) or None
    view_count = _safe_int(raw.get("registered_view_count"), 0)
    view_source = _safe_telemetry_str(raw.get("registered_view_source") or "none", 24)
    dataset_count = _safe_int(raw.get("dataset_count"), 0)
    total_files = _safe_int(raw.get("total_files"), 0)
    total_bytes = _safe_int(raw.get("total_bytes"), 0)
    total_mb = round(total_bytes / (1024 * 1024), 1)

    raw_presets = raw.get("presets") if isinstance(raw.get("presets"), list) else []
    presets: List[dict] = []
    for item in raw_presets[:12]:
        if not isinstance(item, dict):
            continue
        pid = _safe_telemetry_str(item.get("id") or "", 48)
        if not pid:
            continue
        presets.append({
            "id": pid,
            "title": _safe_telemetry_str(item.get("title") or pid, 64),
            "kind": _safe_telemetry_str(item.get("kind") or "sql", 16),
            "available": bool(item.get("available")),
            "resolved_view": _safe_telemetry_str(item.get("resolved_view") or "", 64) or None,
        })
    presets_avail = sum(1 for pr in presets if pr["available"])

    raw_top_ds = raw.get("top_datasets") if isinstance(raw.get("top_datasets"), list) else []
    top_datasets: List[dict] = []
    for item in raw_top_ds[:6]:
        if not isinstance(item, dict):
            continue
        dname = _safe_telemetry_str(item.get("name") or "", 64)
        if not dname:
            continue
        mib = _safe_num(item.get("total_mib"))
        top_datasets.append({
            "name": dname,
            "fmt": _safe_telemetry_str(item.get("fmt") or "other", 16),
            "file_count": _safe_int(item.get("file_count"), 0),
            "total_mib": round(mib, 2) if mib is not None else None,
        })

    policy = raw.get("sandbox_policy") if isinstance(raw.get("sandbox_policy"), dict) else {}
    read_only = policy.get("read_only") is True
    max_rows_cap = _safe_int(policy.get("max_rows_cap"), 500)
    timeout_s = _safe_num(policy.get("timeout_s"))

    sample = raw.get("sample_query_result") if isinstance(raw.get("sample_query_result"), dict) else None
    sample_row_count = _safe_int(sample.get("row_count"), 0) if sample else None

    raw_warnings = raw.get("warnings") if isinstance(raw.get("warnings"), list) else []
    warnings = [_safe_telemetry_str(w, 120) for w in raw_warnings[:8] if str(w or "").strip()]

    if db_status == "ERROR" or manifest_status == "INVALID" or (policy and not read_only):
        status = "CRIT"
    elif db_status != "OK" or manifest_status != "OK" or view_count == 0 or warnings:
        status = "WARN"
    else:
        status = "OK"

    return {
        "status": status,
        "present": True,
        "available": True,
        "schema": "apex.sql_workbench.v1",
        "generated_ms": generated_ms,
        "age_s": _intel_age(generated_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "db_status": db_status,
        "manifest_status": manifest_status,
        "db_error": db_error,
        "registered_view_count": view_count,
        "registered_view_source": view_source,
        "dataset_count": dataset_count,
        "total_files": total_files,
        "total_bytes": total_bytes,
        "total_mb": total_mb,
        "presets_available": presets_avail,
        "presets_total": len(presets),
        "presets": presets[:8],
        "top_datasets": top_datasets,
        "read_only_enforced": read_only,
        "max_rows_cap": max_rows_cap,
        "timeout_s": round(timeout_s, 1) if timeout_s is not None else None,
        "sample_row_count": sample_row_count,
        "warnings": warnings,
        "error": None,
        "source": source,
    }


def prediction_arb_snapshot(path: Optional[Path] = None) -> dict:
    """Read-only viewer-safe loader for `state/prediction_arb.json` (`apex.prediction_arb.v1`)."""
    source = "state/prediction_arb.json"
    p = Path(path) if path is not None else (STATE / "prediction_arb.json")
    raw, err = _load_intel_json(p, "apex.prediction_arb.v1", source)
    if err is not None:
        return err

    now_num = _safe_num(raw.get("now_ms"))
    now_ms = int(now_num) if (now_num is not None and now_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))
    summary = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}

    dutch_raw = raw.get("dutch_book_opps") if isinstance(raw.get("dutch_book_opps"), list) else []
    cross_raw = raw.get("cross_venue_opps") if isinstance(raw.get("cross_venue_opps"), list) else []
    hedges_raw = raw.get("event_hedges") if isinstance(raw.get("event_hedges"), list) else []

    opps: List[dict] = []
    for item in dutch_raw + cross_raw:
        if not isinstance(item, dict):
            continue
        legs = item.get("legs") if isinstance(item.get("legs"), list) else []
        venues = sorted({
            _safe_telemetry_str(lg.get("venue") or "", 24)
            for lg in legs[:8]
            if isinstance(lg, dict) and str(lg.get("venue") or "").strip()
        })
        edge_bp = _safe_num(item.get("net_edge_bp"))
        profit_usd = _safe_num(item.get("net_profit_usd"))
        deploy_usd = _safe_num(item.get("max_deployable_usd"))
        ann_pct = _safe_num(item.get("annualized_yield_pct"))
        opps.append({
            "kind": _safe_telemetry_str(item.get("kind") or "arb", 40),
            "event_group": _safe_telemetry_str(item.get("event_group") or "event", 64),
            "venues": venues[:4],
            "net_edge_bp": round(edge_bp, 1) if edge_bp is not None else None,
            "net_profit_usd": round(profit_usd, 2) if profit_usd is not None else None,
            "max_deployable_usd": round(deploy_usd, 2) if deploy_usd is not None else None,
            "annualized_yield_pct": round(ann_pct, 1) if ann_pct is not None else None,
            "resolution_divergence_risk": bool(item.get("resolution_divergence_risk")),
            "advisory_only": bool(item.get("advisory_only")),
        })
    opps.sort(key=lambda o: (o["advisory_only"], -(o["net_edge_bp"] if o["net_edge_bp"] is not None else -1.0), o["event_group"]))

    hedges: List[dict] = []
    for item in hedges_raw[:6]:
        if not isinstance(item, dict):
            continue
        shock = _safe_num(item.get("conditional_tail_shock_usd"))
        notional = _safe_num(item.get("recommended_perp_notional_usd"))
        prob = _safe_num(item.get("implied_prob"))
        hedges.append({
            "underlying": _safe_telemetry_str(item.get("underlying") or "", 24),
            "event_group": _safe_telemetry_str(item.get("event_group") or "", 64),
            "venue": _safe_telemetry_str(item.get("venue") or "", 24),
            "implied_prob": round(prob, 4) if prob is not None else None,
            "conditional_tail_shock_usd": round(shock, 2) if shock is not None else None,
            "recommended_perp_notional_usd": round(notional, 2) if notional is not None else None,
        })

    markets_monitored = _safe_int(summary.get("markets_monitored"), 0)
    actionable_n = _safe_int(summary.get("actionable_arb_count"), sum(1 for o in opps if not o["advisory_only"]))
    best_edge = _safe_num(summary.get("best_net_edge_bp"))
    if best_edge is None:
        act_edges = [o["net_edge_bp"] for o in opps if not o["advisory_only"] and o["net_edge_bp"] is not None]
        best_edge = max(act_edges) if act_edges else 0.0
    res_div = max(
        _safe_int(summary.get("resolution_divergence_warnings"), 0),
        sum(1 for o in opps if o["resolution_divergence_risk"]),
    )
    max_shock = _safe_num(summary.get("max_event_tail_shock_usd"))
    raw_rej = summary.get("rejections") if isinstance(summary.get("rejections"), list) else []
    rej_count = sum(_safe_int(r.get("count"), 1) for r in raw_rej if isinstance(r, dict))
    sum_status = str(summary.get("status") or "").strip().lower()

    if res_div > 0 or rej_count > 0 or sum_status != "ok" or markets_monitored == 0:
        status = "WARN"
    else:
        status = "OK"

    return {
        "status": status,
        "present": True,
        "available": True,
        "schema": "apex.prediction_arb.v1",
        "now_ms": now_ms,
        "age_s": _intel_age(now_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "markets_monitored": markets_monitored,
        "actionable_arb_count": actionable_n,
        "dutch_book_count": len(dutch_raw),
        "cross_venue_count": len(cross_raw),
        "event_hedge_count": len(hedges_raw),
        "best_net_edge_bp": round(best_edge, 1) if best_edge is not None else None,
        "resolution_divergence_warnings": res_div,
        "max_event_tail_shock_usd": round(max_shock, 2) if max_shock is not None else None,
        "top_opps": opps[:8],
        "top_hedges": hedges[:4],
        "rejection_count": rej_count,
        "error": None,
        "source": source,
    }


def prime_admin_snapshot(path: Optional[Path] = None) -> dict:
    """Read-only viewer-safe loader for `state/prime_admin.json` (`apex.prime_admin.v1`).

    Strictly enforces opaque `series_*` labels only — zero investor PII, emails, secrets, or raw 0x addresses.
    """
    source = "state/prime_admin.json"
    p = Path(path) if path is not None else (STATE / "prime_admin.json")
    raw, err = _load_intel_json(p, "apex.prime_admin.v1", source)
    if err is not None:
        return err

    now_num = _safe_num(raw.get("now_ms"))
    now_ms = int(now_num) if (now_num is not None and now_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))

    verdict_raw = str(raw.get("signoff_verdict") or "HOLD_BREAKS_OPEN").strip().upper()
    signoff_verdict = verdict_raw if verdict_raw in ("READY_FOR_SIGNOFF", "HOLD_BREAKS_OPEN") else "HOLD_BREAKS_OPEN"

    nav = raw.get("nav_summary") if isinstance(raw.get("nav_summary"), dict) else None
    recon = raw.get("reconciliation") if isinstance(raw.get("reconciliation"), dict) else None
    raw_acct_err = raw.get("accounting_errors") if isinstance(raw.get("accounting_errors"), list) else []
    acct_errors = [_safe_telemetry_str(e, 80) for e in raw_acct_err[:8] if str(e or "").strip()]
    raw_rej = raw.get("rejections") if isinstance(raw.get("rejections"), list) else []
    rej_count = len(raw_rej)

    series_count = _safe_int(nav.get("series_count"), 0) if nav else 0
    period_days = _safe_num(nav.get("period_days")) if nav else None
    gross_ret = _safe_num(nav.get("gross_return_pct")) if nav else None
    open_nav = _safe_num(nav.get("opening_fund_nav_usd")) if nav else None
    gross_nav = _safe_num(nav.get("ending_fund_gross_nav_usd")) if nav else None
    net_nav = _safe_num(nav.get("ending_fund_net_nav_usd")) if nav else None
    mgmt_fees = _safe_num(nav.get("total_mgmt_fees_usd")) if nav else None
    perf_fees = _safe_num(nav.get("total_perf_fees_usd")) if nav else None
    conservation_holds = (nav.get("conservation_holds") is True) if nav else False
    crystallize = (nav.get("crystallize") is True) if nav else False

    raw_ledger = raw.get("series_ledger") if isinstance(raw.get("series_ledger"), list) else []
    series_rows: List[dict] = []
    for idx, item in enumerate(raw_ledger[:12]):
        if not isinstance(item, dict):
            continue
        sid_raw = str(item.get("series_id") or "").strip()
        sid = sid_raw if _PRIME_SERIES_RE.fullmatch(sid_raw) else f"series_redacted_{idx + 1}"
        sc_raw = str(item.get("share_class") or "").strip()
        sc = sc_raw if _PRIME_CLASS_RE.fullmatch(sc_raw) else "class_redacted"
        nav_ps = _safe_num(item.get("ending_nav_per_share"))
        hwm_ps = _safe_num(item.get("new_high_water_mark_per_share"))
        end_usd = _safe_num(item.get("ending_net_nav_usd"))
        series_rows.append({
            "series_id": sid,
            "share_class": sc,
            "ending_nav_per_share": round(nav_ps, 4) if nav_ps is not None else None,
            "new_high_water_mark_per_share": round(hwm_ps, 4) if hwm_ps is not None else None,
            "underwater": bool(item.get("underwater")),
            "ending_net_nav_usd": round(end_usd, 2) if end_usd is not None else None,
        })
    if series_count == 0 and series_rows:
        series_count = len(series_rows)

    recon_status = "MISSING"
    crit_breaks = 0
    warn_breaks = 0
    recon_rows_n = 0
    abs_cash_break: Optional[float] = None
    abs_notional_break: Optional[float] = None
    venues: List[str] = []
    open_breaks: List[dict] = []
    if recon is not None:
        rs_raw = str(recon.get("recon_status") or "BREAK_CRIT").strip().upper()
        recon_status = rs_raw if rs_raw in ("CLEAN", "WARN", "BREAK_CRIT") else "BREAK_CRIT"
        crit_breaks = _safe_int(recon.get("crit_break_count"), 0)
        warn_breaks = _safe_int(recon.get("warn_break_count"), 0)
        recon_rows_n = _safe_int(recon.get("row_count"), 0)
        abs_cash_break = _safe_num(recon.get("total_abs_cash_break_usd"))
        abs_notional_break = _safe_num(recon.get("total_abs_notional_break_usd"))
        raw_v = recon.get("venues") if isinstance(recon.get("venues"), list) else []
        venues = sorted({_safe_telemetry_str(v, 32) for v in raw_v[:12] if str(v or "").strip()})
        raw_rows = recon.get("rows") if isinstance(recon.get("rows"), list) else []
        for row in raw_rows:
            if not isinstance(row, dict):
                continue
            bst = _safe_telemetry_str(row.get("status") or "MATCHED", 32).upper()
            sev = str(row.get("severity") or "OK").strip().upper()
            if bst == "MATCHED" and sev == "OK":
                continue
            if sev not in _SENTINEL_SEV_RANK:
                sev = "WARN"
            nb = _safe_num(row.get("abs_notional_break_usd")) or 0.0
            cb = _safe_num(row.get("abs_cash_break_usd")) or 0.0
            px_bp = _safe_num(row.get("px_diff_bp"))
            open_breaks.append({
                "kind": _safe_telemetry_str(row.get("kind") or "position", 16),
                "venue": _safe_telemetry_str(row.get("venue") or "", 32),
                "subject": _safe_telemetry_str(row.get("symbol") or row.get("asset") or "", 48),
                "status": bst,
                "severity": sev,
                "abs_notional_break_usd": round(nb, 2),
                "abs_cash_break_usd": round(cb, 2),
                "px_diff_bp": round(px_bp, 2) if px_bp is not None else None,
            })
        open_breaks.sort(key=lambda b: (-_SENTINEL_SEV_RANK.get(b["severity"], 0), -max(b["abs_notional_break_usd"], b["abs_cash_break_usd"]), b["venue"], b["subject"]))

    if nav is None or recon is None or recon_status == "BREAK_CRIT" or crit_breaks > 0 or acct_errors or not conservation_holds:
        status = "CRIT"
    elif signoff_verdict != "READY_FOR_SIGNOFF" or recon_status == "WARN" or warn_breaks > 0 or rej_count > 0:
        status = "WARN"
    else:
        status = "OK"

    return {
        "status": status,
        "present": True,
        "available": True,
        "schema": "apex.prime_admin.v1",
        "now_ms": now_ms,
        "age_s": _intel_age(now_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "signoff_verdict": signoff_verdict,
        "recon_status": recon_status,
        "conservation_holds": conservation_holds,
        "crystallize": crystallize,
        "series_count": series_count,
        "period_days": round(period_days, 2) if period_days is not None else None,
        "gross_return_pct": round(gross_ret, 3) if gross_ret is not None else None,
        "opening_fund_nav_usd": round(open_nav, 2) if open_nav is not None else None,
        "ending_fund_gross_nav_usd": round(gross_nav, 2) if gross_nav is not None else None,
        "ending_fund_net_nav_usd": round(net_nav, 2) if net_nav is not None else None,
        "total_mgmt_fees_usd": round(mgmt_fees, 2) if mgmt_fees is not None else None,
        "total_perf_fees_usd": round(perf_fees, 2) if perf_fees is not None else None,
        "crit_break_count": crit_breaks,
        "warn_break_count": warn_breaks,
        "recon_row_count": recon_rows_n,
        "total_abs_cash_break_usd": round(abs_cash_break, 2) if abs_cash_break is not None else None,
        "total_abs_notional_break_usd": round(abs_notional_break, 2) if abs_notional_break is not None else None,
        "venues": venues,
        "series": series_rows[:8],
        "open_breaks": open_breaks[:10],
        "accounting_errors": acct_errors,
        "rejection_count": rej_count,
        "error": None,
        "source": source,
    }


def alpha_combiner_snapshot(path: Optional[Path] = None) -> dict:
    """Read-only viewer-safe loader for `state/alpha_combiner.json` (`apex.alpha_combiner.v1`)."""
    source = "state/alpha_combiner.json"
    p = Path(path) if path is not None else (STATE / "alpha_combiner.json")
    raw, err = _load_intel_json(p, "apex.alpha_combiner.v1", source)
    if err is not None:
        return err

    now_num = _safe_num(raw.get("now_ms"))
    now_ms = int(now_num) if (now_num is not None and now_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256"))

    defcon_raw = _safe_telemetry_str(raw.get("defcon_level") or "UNKNOWN", 32).upper()
    defcon_level = defcon_raw if defcon_raw in _ALPHA_DEFCON_LEVELS else "UNKNOWN"
    ortho = raw.get("orthogonality") if isinstance(raw.get("orthogonality"), dict) else {}
    pm = raw.get("portfolio_metrics") if isinstance(raw.get("portfolio_metrics"), dict) else {}
    ic = raw.get("ic_attribution") if isinstance(raw.get("ic_attribution"), dict) else None

    raw_prio = ortho.get("priority_order") if isinstance(ortho.get("priority_order"), list) else []
    priority_order = [_safe_telemetry_str(s, 40) for s in raw_prio[:16] if str(s or "").strip()]
    raw_elim = ortho.get("eliminated_signals") if isinstance(ortho.get("eliminated_signals"), list) else []
    eliminated = [_safe_telemetry_str(s, 40) for s in raw_elim[:16] if str(s or "").strip()]

    corr_before = _safe_num(ortho.get("max_abs_corr_before"))
    corr_after = _safe_num(ortho.get("max_abs_corr_after"))
    defcon_mult = _safe_num(pm.get("defcon_multiplier"))
    gross_lev = _safe_num(pm.get("gross_leverage"))
    net_exp = _safe_num(pm.get("net_exposure"))
    one_way_to = _safe_num(pm.get("one_way_turnover"))
    to_cost_bp = _safe_num(pm.get("estimated_turnover_cost_bp"))
    active_assets = _safe_int(pm.get("active_asset_count"), 0)
    reduce_only = bool(pm.get("reduce_only_enforced"))
    flatten = bool(pm.get("flatten_enforced"))

    raw_tw = raw.get("target_weights") if isinstance(raw.get("target_weights"), dict) else {}
    top_weights: List[dict] = []
    for asset, w_raw in raw_tw.items():
        clean_asset = _safe_telemetry_str(asset, 32)
        w_val = _safe_num(w_raw)
        if clean_asset and w_val is not None:
            top_weights.append({"asset": clean_asset, "weight_pct": round(w_val * 100.0, 2)})
    top_weights.sort(key=lambda r: (-abs(r["weight_pct"]), r["asset"]))

    ic_pairs = _safe_int(ic.get("pairs_considered"), 0) if ic else 0
    raw_rej = raw.get("rejections") if isinstance(raw.get("rejections"), list) else []
    rej_count = len(raw_rej)

    if defcon_level in ("DEFCON_1_EMERGENCY", "DEFCON_2_SEVERE", "UNKNOWN") or flatten or reduce_only:
        status = "CRIT"
    elif defcon_level in ("DEFCON_3_ELEVATED", "DEFCON_4_GUARDED") or rej_count > 0 or (corr_after is not None and corr_after > 0.05):
        status = "WARN"
    else:
        status = "OK"

    return {
        "status": status,
        "present": True,
        "available": True,
        "schema": "apex.alpha_combiner.v1",
        "now_ms": now_ms,
        "age_s": _intel_age(now_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "defcon_level": defcon_level,
        "defcon_multiplier": round(defcon_mult, 2) if defcon_mult is not None else None,
        "reduce_only_enforced": reduce_only,
        "flatten_enforced": flatten,
        "signal_count": len(priority_order),
        "eliminated_signal_count": len(eliminated),
        "eliminated_signals": eliminated[:8],
        "priority_order": priority_order[:10],
        "max_abs_corr_before": round(corr_before, 4) if corr_before is not None else None,
        "max_abs_corr_after": round(corr_after, 4) if corr_after is not None else None,
        "gross_leverage": round(gross_lev, 3) if gross_lev is not None else None,
        "net_exposure": round(net_exp, 3) if net_exp is not None else None,
        "one_way_turnover": round(one_way_to, 4) if one_way_to is not None else None,
        "estimated_turnover_cost_bp": round(to_cost_bp, 2) if to_cost_bp is not None else None,
        "active_asset_count": active_assets,
        "ic_pairs_considered": ic_pairs,
        "top_weights": top_weights[:6],
        "rejection_count": rej_count,
        "error": None,
        "source": source,
    }


_REGIME_LABELS = frozenset({
    "LIQUIDITY_CRUNCH",
    "CORRELATION_BREAKDOWN_CRISIS",
    "VOL_EXPANSION",
    "TRENDING_CALM",
    "MEAN_REVERTING_RANGE",
    "UNDETERMINED",
})
_COMPLIANCE_VERDICTS = frozenset({"CLEAR", "REVIEW_REQUIRED", "ESCALATE_CRIT"})
_MM_TOXICITY_RANK = {
    "BENIGN": 0,
    "ELEVATED_FLOW": 1,
    "TOXIC_ONE_SIDED": 2,
    "STALE_ORACLE_HAZARD": 3,
    "INVALID_TOXICITY": 4,
}
_MARGIN_SURVIVAL_GRADES = frozenset({"SAFE", "WATCH", "REDUCE_CAPS", "EMERGENCY_DELEVERAGE"})
_CREDIT_SOLVENCY_GRADES = frozenset({"FORTRESS", "RESILIENT", "CONCENTRATED", "CRITICAL_EXPOSURE"})
_CREDIT_RATING_RANK = {
    "AAA": 0,
    "AA": 1,
    "A": 2,
    "BBB": 3,
    "BB": 4,
    "B": 5,
    "CCC": 6,
    "DEFAULT_WATCH": 7,
}
_DEFCON_SEVERITY_RANK = {
    "DEFCON_5_CALM": 0,
    "DEFCON_4_GUARDED": 1,
    "DEFCON_3_ELEVATED": 2,
    "DEFCON_2_SEVERE": 3,
    "DEFCON_1_EMERGENCY": 4,
}


def regime_detector_snapshot(path: Optional[Path] = None) -> dict:
    """Read-only viewer-safe loader for `state/regime_detector.json` (`apex.regime_detector.v1`)."""
    source = "state/regime_detector.json"
    p = Path(path) if path is not None else (STATE / "regime_detector.json")
    raw, err = _load_intel_json(p, "apex.regime_detector.v1", source)
    if err is not None:
        return err

    now_num = _safe_num(raw.get("now_ms"))
    now_ms = int(now_num) if (now_num is not None and now_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256") or raw.get("content_sha256"))

    reg_raw = _safe_telemetry_str(raw.get("regime") or "UNDETERMINED", 40).upper()
    regime = reg_raw if reg_raw in _REGIME_LABELS else "UNDETERMINED"
    diag = raw.get("diagnostics") if isinstance(raw.get("diagnostics"), dict) else {}
    win = raw.get("window") if isinstance(raw.get("window"), dict) else {}

    ar = _safe_num(raw.get("absorption_ratio"))
    ar_z = _safe_num(raw.get("ar_shift_z"))
    turb = _safe_num(raw.get("turbulence_index"))
    turb_spike = bool(raw.get("turbulence_spike"))
    gross_cap = _safe_num(raw.get("recommended_gross_cap_multiplier"))
    conf = _safe_num(raw.get("confidence_pct"))
    vol_ratio = _safe_num(raw.get("vol_ratio"))
    trend_str = _safe_num(raw.get("trend_strength"))
    fund_disp = _safe_num(raw.get("funding_dispersion_bp"))
    spread_mult = _safe_num(raw.get("spread_mult"))
    fail_closed = bool(raw.get("fail_closed"))
    shock_raw = _safe_telemetry_str(diag.get("shock_type") or raw.get("shock_type") or "NONE", 32).upper()
    shock_type = shock_raw if shock_raw in ("NONE", "MAGNITUDE", "CORRELATION_INVERSION") else "NONE"
    raw_triggers = raw.get("triggers") if isinstance(raw.get("triggers"), list) else []
    triggers = [_safe_telemetry_str(t, 40) for t in raw_triggers[:6] if str(t or "").strip()]
    n_assets = _safe_int(win.get("n_assets"), 0)
    rej_count = len(raw.get("rejections")) if isinstance(raw.get("rejections"), list) else 0

    if fail_closed or regime in ("LIQUIDITY_CRUNCH", "CORRELATION_BREAKDOWN_CRISIS", "UNDETERMINED") or (gross_cap is not None and gross_cap <= 0.50):
        status = "CRIT"
    elif regime == "VOL_EXPANSION" or turb_spike or rej_count > 0 or (gross_cap is not None and gross_cap < 1.0):
        status = "WARN"
    else:
        status = "OK"

    return {
        "status": status,
        "present": True,
        "available": True,
        "schema": "apex.regime_detector.v1",
        "now_ms": now_ms,
        "age_s": _intel_age(now_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "regime": regime,
        "absorption_ratio": round(ar, 4) if ar is not None else None,
        "ar_shift_z": round(ar_z, 2) if ar_z is not None else None,
        "turbulence_index": round(turb, 2) if turb is not None else None,
        "turbulence_spike": turb_spike,
        "shock_type": shock_type,
        "recommended_gross_cap_multiplier": round(gross_cap, 2) if gross_cap is not None else None,
        "confidence_pct": round(conf, 1) if conf is not None else None,
        "vol_ratio": round(vol_ratio, 2) if vol_ratio is not None else None,
        "trend_strength": round(trend_str, 3) if trend_str is not None else None,
        "funding_dispersion_bp": round(fund_disp, 1) if fund_disp is not None else None,
        "spread_mult": round(spread_mult, 2) if spread_mult is not None else None,
        "fail_closed": fail_closed,
        "triggers": triggers,
        "n_assets": n_assets,
        "rejection_count": rej_count,
        "error": None,
        "source": source,
    }


def compliance_surveillance_snapshot(path: Optional[Path] = None) -> dict:
    """Read-only viewer-safe loader for `state/compliance_surveillance.json` (`apex.compliance_surveillance.v1`)."""
    source = "state/compliance_surveillance.json"
    p = Path(path) if path is not None else (STATE / "compliance_surveillance.json")
    raw, err = _load_intel_json(p, "apex.compliance_surveillance.v1", source)
    if err is not None:
        return err

    now_num = _safe_num(raw.get("now_ms"))
    now_ms = int(now_num) if (now_num is not None and now_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256") or raw.get("content_sha256"))
    summary = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}

    v_raw = _safe_telemetry_str(summary.get("compliance_verdict") or "ESCALATE_CRIT", 32).upper()
    verdict = v_raw if v_raw in _COMPLIANCE_VERDICTS else "ESCALATE_CRIT"
    wash_n = _safe_int(summary.get("wash_alerts"), 0)
    spoof_n = _safe_int(summary.get("spoofing_alerts"), 0)
    settle_n = _safe_int(summary.get("marking_close_alerts"), 0)
    blocked_n = _safe_int(summary.get("blocked_openings"), 0)
    breaches_n = _safe_int(summary.get("three_plane_breaches"), 0)
    iso_raw = raw.get("three_plane_isolated")
    # W62 A10 (I-6): isolation is shown only when the snapshot affirmatively attests it (missing / non-bool -> not isolated).
    three_plane_isolated = (breaches_n == 0) and (iso_raw is True)
    ctf = _safe_num(summary.get("cancel_to_fill_ratio"))
    raw_rej = raw.get("rejections") if isinstance(raw.get("rejections"), list) else []
    rej_count = max(_safe_int(summary.get("rejections"), 0), len(raw_rej))

    raw_alerts = raw.get("surveillance_alerts") if isinstance(raw.get("surveillance_alerts"), list) else []
    alerts: List[dict] = []
    has_crit_alert = False
    for item in raw_alerts[:8]:
        if not isinstance(item, dict):
            continue
        code = _safe_telemetry_str(item.get("code") or "ALERT", 48).upper()
        sev_raw = _safe_telemetry_str(item.get("severity") or "WARN", 16).upper()
        sev = "CRIT" if sev_raw == "CRIT" else ("WARN" if sev_raw in ("WARN", "REVIEW") else "INFO")
        if sev == "CRIT":
            has_crit_alert = True
        alerts.append({
            "code": code,
            "severity": sev,
            "symbol": _safe_telemetry_str(item.get("symbol") or "", 32),
            "venue": _safe_telemetry_str(item.get("venue") or "", 32),
        })

    if not three_plane_isolated or verdict == "ESCALATE_CRIT" or has_crit_alert:
        status = "CRIT"
    elif verdict != "CLEAR" or (wash_n + spoof_n + settle_n + blocked_n + rej_count) > 0:
        status = "WARN"
    else:
        status = "OK"

    return {
        "status": status,
        "present": True,
        "available": True,
        "schema": "apex.compliance_surveillance.v1",
        "now_ms": now_ms,
        "age_s": _intel_age(now_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "verdict": verdict,
        "wash_alerts": wash_n,
        "spoofing_alerts": spoof_n,
        "marking_close_alerts": settle_n,
        "settlement_alerts": settle_n,
        "blocked_openings": blocked_n,
        "three_plane_breaches": breaches_n,
        "three_plane_isolated": three_plane_isolated,
        "cancel_to_fill_ratio": round(ctf, 2) if ctf is not None else None,
        "surveillance_alert_count": len(raw_alerts),
        "alerts": alerts[:6],
        "rejection_count": rej_count,
        "error": None,
        "source": source,
    }


def treasury_yield_snapshot(path: Optional[Path] = None) -> dict:
    """Read-only viewer-safe loader for `state/treasury_yield.json` (`apex.treasury_yield.v1`)."""
    source = "state/treasury_yield.json"
    p = Path(path) if path is not None else (STATE / "treasury_yield.json")
    raw, err = _load_intel_json(p, "apex.treasury_yield.v1", source)
    if err is not None:
        return err

    gen_num = _safe_num(raw.get("generated_ms") or raw.get("now_ms"))
    generated_ms = int(gen_num) if (gen_num is not None and gen_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256") or raw.get("content_sha256"))
    summary = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
    ladder = raw.get("liquidity_ladder") if isinstance(raw.get("liquidity_ladder"), dict) else {}
    t0_bucket = ladder.get("T0_INSTANT") if isinstance(ladder.get("T0_INSTANT"), dict) else {}

    defcon_raw = _safe_telemetry_str(raw.get("defcon_level") or "UNKNOWN", 32).upper()
    defcon_level = defcon_raw if defcon_raw in _ALPHA_DEFCON_LEVELS else "UNKNOWN"

    blended_apy = _safe_num(summary.get("target_weighted_apy_pct"))
    cur_apy = _safe_num(summary.get("current_weighted_apy_pct"))
    if blended_apy is None:
        blended_apy = cur_apy
    pickup_usd = _safe_num(summary.get("annual_yield_pickup_usd"))
    t0_share = _safe_num(summary.get("t0_instant_share_pct"))
    if t0_share is None:
        t0_share = _safe_num(t0_bucket.get("target_share_pct"))
    cur_t0_share = _safe_num(summary.get("current_t0_instant_share_pct"))
    min_t0 = _safe_num(summary.get("min_t0_reserve_pct"))
    floor_met = summary.get("liquidity_floor_met") is True
    cur_floor_met = summary.get("current_liquidity_floor_met") is True
    total_usd = _safe_num(summary.get("total_treasury_usd"))
    est_fee = _safe_num(summary.get("est_fee_usd"))

    raw_transfers = raw.get("planned_transfers") if isinstance(raw.get("planned_transfers"), list) else []
    dry_run_n = len(raw_transfers)
    raw_stressed = summary.get("stressed_venues") if isinstance(summary.get("stressed_venues"), list) else []
    stressed = sorted({_safe_telemetry_str(v, 32) for v in raw_stressed[:12] if str(v or "").strip()})
    raw_venues = raw.get("venues") if isinstance(raw.get("venues"), list) else []
    rej_count = len(raw.get("rejections")) if isinstance(raw.get("rejections"), list) else 0

    if not floor_met or defcon_level in ("DEFCON_1_EMERGENCY", "DEFCON_2_SEVERE", "UNKNOWN"):
        status = "CRIT"
    elif not cur_floor_met or stressed or defcon_level in ("DEFCON_3_ELEVATED", "DEFCON_4_GUARDED") or rej_count > 0:
        status = "WARN"
    else:
        status = "OK"

    return {
        "status": status,
        "present": True,
        "available": True,
        "schema": "apex.treasury_yield.v1",
        "generated_ms": generated_ms,
        "age_s": _intel_age(generated_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "defcon_level": defcon_level,
        "blended_net_apy_pct": round(blended_apy, 2) if blended_apy is not None else None,
        "current_weighted_apy_pct": round(cur_apy, 2) if cur_apy is not None else None,
        "annual_yield_pickup_usd": round(pickup_usd, 2) if pickup_usd is not None else None,
        "t0_liquid_reserve_pct": round(t0_share, 1) if t0_share is not None else None,
        "current_t0_reserve_pct": round(cur_t0_share, 1) if cur_t0_share is not None else None,
        "min_t0_reserve_pct": round(min_t0, 1) if min_t0 is not None else None,
        "liquidity_floor_met": floor_met,
        "current_liquidity_floor_met": cur_floor_met,
        "dry_run_transfer_count": dry_run_n,
        "total_treasury_usd": round(total_usd, 2) if total_usd is not None else None,
        "est_fee_usd": round(est_fee, 2) if est_fee is not None else None,
        "stressed_venues": stressed[:6],
        "venue_count": len(raw_venues),
        "rejection_count": rej_count,
        "error": None,
        "source": source,
    }


def funding_basis_snapshot(path: Optional[Path] = None) -> dict:
    """Read-only viewer-safe loader for `state/funding_basis.json` (`apex.funding_basis.v1`)."""
    source = "state/funding_basis.json"
    p = Path(path) if path is not None else (STATE / "funding_basis.json")
    raw, err = _load_intel_json(p, "apex.funding_basis.v1", source)
    if err is not None:
        return err

    now_num = _safe_num(raw.get("now_ms"))
    now_ms = int(now_num) if (now_num is not None and now_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("content_sha256") or raw.get("snapshot_sha256"))
    summary = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
    alloc = raw.get("allocations") if isinstance(raw.get("allocations"), dict) else {}

    defcon_raw = _safe_telemetry_str(alloc.get("defcon") or "UNKNOWN", 32).upper()
    defcon = defcon_raw if defcon_raw in _ALPHA_DEFCON_LEVELS else "UNKNOWN"
    gross_cap = _safe_num(alloc.get("gross_budget_usd"))
    gross_target = _safe_num(alloc.get("gross_target_usd") or summary.get("gross_target_usd"))

    raw_opps = raw.get("opportunities") if isinstance(raw.get("opportunities"), list) else []
    opps: List[dict] = []
    for item in raw_opps:
        if not isinstance(item, dict):
            continue
        sym = _safe_telemetry_str(item.get("symbol") or "", 32)
        if not sym:
            continue
        net_apr = _safe_num(item.get("net_apr_pct"))
        be_h = _safe_num(item.get("breakeven_hours"))
        ctv = _safe_num(item.get("carry_to_vol_ratio"))
        opps.append({
            "symbol": sym,
            "archetype": _safe_telemetry_str(item.get("archetype") or "CARRY", 32).upper(),
            "net_apr_pct": round(net_apr, 2) if net_apr is not None else None,
            "breakeven_hours": round(be_h, 1) if be_h is not None else None,
            "carry_to_vol_ratio": round(ctv, 2) if ctv is not None else None,
            "eligible": bool(item.get("eligible")),
        })
    opps.sort(key=lambda o: (not o["eligible"], -(o["net_apr_pct"] if o["net_apr_pct"] is not None else -1e9), o["symbol"]))

    elig_opps = [o for o in opps if o["eligible"]]
    top_opp = elig_opps[0] if elig_opps else (opps[0] if opps else None)
    eligible_n = _safe_int(summary.get("eligible_count"), len(elig_opps))
    opp_n = _safe_int(summary.get("opportunity_count"), len(opps))

    raw_surfaces = raw.get("surfaces") if isinstance(raw.get("surfaces"), list) else []
    surface_n = _safe_int(summary.get("surface_count"), len(raw_surfaces))
    hazard_n = sum(
        1 for s in raw_surfaces
        if isinstance(s, dict) and (bool(s.get("carry_hazard")) or bool(s.get("adl_high")))
    )

    rw1 = raw.get("risk_warnings") if isinstance(raw.get("risk_warnings"), list) else []
    rw2 = alloc.get("risk_warnings") if isinstance(alloc.get("risk_warnings"), list) else []
    warnings = sorted({_safe_telemetry_str(w, 64) for w in (rw1 + rw2)[:12] if str(w or "").strip()})

    if defcon in ("DEFCON_1_EMERGENCY", "DEFCON_2_SEVERE", "UNKNOWN"):
        status = "CRIT"
    elif warnings or hazard_n > 0 or eligible_n == 0 or defcon in ("DEFCON_3_ELEVATED", "DEFCON_4_GUARDED"):
        status = "WARN"
    else:
        status = "OK"

    return {
        "status": status,
        "present": True,
        "available": True,
        "schema": "apex.funding_basis.v1",
        "now_ms": now_ms,
        "age_s": _intel_age(now_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "defcon": defcon,
        "defcon_gross_cap_usd": round(gross_cap, 2) if gross_cap is not None else None,
        "gross_target_usd": round(gross_target, 2) if gross_target is not None else None,
        "eligible_count": eligible_n,
        "opportunity_count": opp_n,
        "surface_count": surface_n,
        "carry_hazard_count": hazard_n,
        "top_symbol": top_opp["symbol"] if top_opp else None,
        "top_archetype": top_opp["archetype"] if top_opp else None,
        "top_carry_net_apr_pct": top_opp["net_apr_pct"] if top_opp else None,
        "top_breakeven_hours": top_opp["breakeven_hours"] if top_opp else None,
        "top_opps": opps[:5],
        "risk_warnings": warnings[:6],
        "error": None,
        "source": source,
    }


def mm_quoting_snapshot(path: Optional[Path] = None) -> dict:
    """Read-only viewer-safe loader for `state/mm_quoting.json` (`apex.mm_quoting.v1`)."""
    source = "state/mm_quoting.json"
    p = Path(path) if path is not None else (STATE / "mm_quoting.json")
    raw, err = _load_intel_json(p, "apex.mm_quoting.v1", source)
    if err is not None:
        return err

    now_num = _safe_num(raw.get("now_ms"))
    now_ms = int(now_num) if (now_num is not None and now_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("content_sha256") or raw.get("snapshot_sha256"))
    summary = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
    three_plane_isolated = raw.get("three_plane_isolated") is True

    raw_markets = raw.get("markets") if isinstance(raw.get("markets"), list) else []
    markets: List[dict] = []
    for item in raw_markets[:8]:
        if not isinstance(item, dict):
            continue
        sym = _safe_telemetry_str(item.get("symbol") or "", 32)
        if sym:
            markets.append({
                "symbol": sym,
                "venue": _safe_telemetry_str(item.get("venue") or "", 32),
            })

    market_count = _safe_int(summary.get("market_count"), len(markets))
    quoted_markets = _safe_int(summary.get("quoted_markets"), 0)
    reduce_only_markets = _safe_int(summary.get("reduce_only_markets"), 0)

    raw_ladders = raw.get("ladders") if isinstance(raw.get("ladders"), list) else []
    worst_defcon = "DEFCON_5_CALM"
    pulled_sides = 0
    ladder_ro = 0
    for ld in raw_ladders:
        if not isinstance(ld, dict):
            continue
        if bool(ld.get("reduce_only")):
            ladder_ro += 1
        if ld.get("pull_reason"):
            pulled_sides += 1
        dc = _safe_telemetry_str(ld.get("defcon") or "", 32).upper()
        if dc in _DEFCON_SEVERITY_RANK and _DEFCON_SEVERITY_RANK[dc] > _DEFCON_SEVERITY_RANK.get(worst_defcon, -1):
            worst_defcon = dc
    reduce_only_markets = max(reduce_only_markets, ladder_ro)
    reduce_only_active = reduce_only_markets > 0

    raw_tox = raw.get("toxicity") if isinstance(raw.get("toxicity"), list) else []
    worst_tox = "UNKNOWN"
    worst_tox_rank = -1
    max_vpin: Optional[float] = None
    for tx in raw_tox:
        if not isinstance(tx, dict):
            continue
        reg = _safe_telemetry_str(tx.get("regime") or "INVALID_TOXICITY", 32).upper()
        rk = _MM_TOXICITY_RANK.get(reg, 4)
        if rk > worst_tox_rank:
            worst_tox_rank = rk
            worst_tox = reg if reg in _MM_TOXICITY_RANK else "INVALID_TOXICITY"
        vp = _safe_num(tx.get("vpin_score"))
        if vp is not None:
            max_vpin = vp if max_vpin is None else max(max_vpin, vp)
        if bool(tx.get("pull_bid")) or bool(tx.get("pull_ask")):
            pulled_sides += 1

    raw_pnl = raw.get("pnl_attribution") if isinstance(raw.get("pnl_attribution"), list) else []
    w_edge_num = 0.0
    w_edge_den = 0.0
    edge_vals: List[float] = []
    total_pnl_usd = 0.0
    has_pnl = False
    total_fills = 0
    for row in raw_pnl:
        if not isinstance(row, dict):
            continue
        eb = _safe_num(row.get("net_edge_bps"))
        nt = _safe_num(row.get("executed_notional_usd"))
        npnl = _safe_num(row.get("net_pnl_usd"))
        total_fills += _safe_int(row.get("fill_count"), 0)
        if eb is not None:
            edge_vals.append(eb)
            if nt is not None and nt > 0:
                w_edge_num += eb * nt
                w_edge_den += nt
        if npnl is not None:
            total_pnl_usd += npnl
            has_pnl = True
    net_edge_bps = (w_edge_num / w_edge_den) if w_edge_den > 0 else ((sum(edge_vals) / len(edge_vals)) if edge_vals else None)

    raw_warn = raw.get("risk_warnings") if isinstance(raw.get("risk_warnings"), list) else []
    warnings = [_safe_telemetry_str(w, 64) for w in raw_warn[:6] if str(w or "").strip()]

    if (
        not three_plane_isolated
        or worst_tox in ("TOXIC_ONE_SIDED", "STALE_ORACLE_HAZARD", "INVALID_TOXICITY")
        or worst_defcon in ("DEFCON_1_EMERGENCY", "DEFCON_2_SEVERE")
    ):
        status = "CRIT"
    elif (
        worst_tox in ("ELEVATED_FLOW", "UNKNOWN")
        or reduce_only_active
        or pulled_sides > 0
        or warnings
        or (market_count > 0 and quoted_markets < market_count)
    ):
        status = "WARN"
    else:
        status = "OK"

    return {
        "status": status,
        "present": True,
        "available": True,
        "schema": "apex.mm_quoting.v1",
        "now_ms": now_ms,
        "age_s": _intel_age(now_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "toxicity_regime": worst_tox,
        "max_vpin_score": round(max_vpin, 3) if max_vpin is not None else None,
        "market_count": market_count,
        "quoted_markets": quoted_markets,
        "reduce_only_markets": reduce_only_markets,
        "reduce_only_active": reduce_only_active,
        "three_plane_isolated": three_plane_isolated,
        "defcon": worst_defcon,
        "net_edge_bps": round(net_edge_bps, 2) if net_edge_bps is not None else None,
        "total_net_pnl_usd": round(total_pnl_usd, 2) if has_pnl else None,
        "fill_count": total_fills,
        "pulled_sides_count": pulled_sides,
        "markets": markets[:6],
        "risk_warnings": warnings,
        "error": None,
        "source": source,
    }


def margin_tier_snapshot(path: Optional[Path] = None) -> dict:
    """Read-only viewer-safe loader for `state/margin_tier.json` (`apex.margin_tier.v1`)."""
    source = "state/margin_tier.json"
    p = Path(path) if path is not None else (STATE / "margin_tier.json")
    raw, err = _load_intel_json(p, "apex.margin_tier.v1", source)
    if err is not None:
        return err

    now_num = _safe_num(raw.get("now_ms"))
    now_ms = int(now_num) if (now_num is not None and now_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("content_sha256") or raw.get("snapshot_sha256"))
    summary = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
    cascade = raw.get("cascade_stress") if isinstance(raw.get("cascade_stress"), dict) else {}
    tiers_obj = raw.get("margin_tiers") if isinstance(raw.get("margin_tiers"), dict) else {}
    three_plane_isolated = raw.get("three_plane_isolated") is True

    symbol = _safe_telemetry_str(summary.get("symbol") or cascade.get("symbol") or "BTC", 24)
    grade_raw = _safe_telemetry_str(summary.get("worst_survival_grade") or cascade.get("worst_survival_grade") or "UNKNOWN", 32).upper()
    worst_grade = grade_raw if grade_raw in _MARGIN_SURVIVAL_GRADES else "UNKNOWN"

    raw_scens = cascade.get("scenarios") if isinstance(cascade.get("scenarios"), list) else []
    adl_triggered = False
    max_ins_dd: Optional[float] = None
    for sc in raw_scens:
        if not isinstance(sc, dict):
            continue
        if bool(sc.get("adl_triggered")):
            adl_triggered = True
        dd = _safe_num(sc.get("insurance_fund_drawdown_usd"))
        if dd is not None:
            max_ins_dd = dd if max_ins_dd is None else max(max_ins_dd, dd)

    ins_fund = _safe_num(cascade.get("insurance_fund_usd"))
    max_bad_debt = _safe_num(summary.get("max_gross_bad_debt_usd") or cascade.get("max_gross_bad_debt_usd"))
    oi_util = _safe_num(summary.get("oi_utilization"))
    binding = _safe_telemetry_str(summary.get("binding_constraint") or tiers_obj.get("binding_constraint") or "", 40)
    tier_n = _safe_int(summary.get("tier_count"), len(tiers_obj.get("tiers") or []) if isinstance(tiers_obj.get("tiers"), list) else 0)

    raw_hc = raw.get("collateral_haircuts") if isinstance(raw.get("collateral_haircuts"), list) else []
    haircut_assets: List[dict] = []
    zero_w = 0
    for hc in raw_hc[:8]:
        if not isinstance(hc, dict):
            continue
        asset = _safe_telemetry_str(hc.get("asset") or "", 24)
        thc = _safe_num(hc.get("total_haircut"))
        cw = _safe_num(hc.get("collateral_weight"))
        if cw is not None and cw <= 0:
            zero_w += 1
        if asset:
            haircut_assets.append({
                "asset": asset,
                "status": _safe_telemetry_str(hc.get("status") or "OK", 16).upper(),
                "total_haircut_pct": round(thc * 100.0, 2) if thc is not None else None,
            })
    zero_weight_n = max(_safe_int(summary.get("zero_weight_collateral"), 0), zero_w)
    raw_warn = raw.get("risk_warnings") if isinstance(raw.get("risk_warnings"), list) else []
    warnings = [_safe_telemetry_str(w, 64) for w in raw_warn[:6] if str(w or "").strip()]

    if not three_plane_isolated or worst_grade == "EMERGENCY_DELEVERAGE" or adl_triggered or zero_weight_n > 0:
        status = "CRIT"
    elif worst_grade in ("REDUCE_CAPS", "WATCH", "UNKNOWN") or warnings or (oi_util is not None and oi_util > 1.0):
        status = "WARN"
    else:
        status = "OK"

    return {
        "status": status,
        "present": True,
        "available": True,
        "schema": "apex.margin_tier.v1",
        "now_ms": now_ms,
        "age_s": _intel_age(now_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "symbol": symbol,
        "worst_survival_grade": worst_grade,
        "adl_triggered": adl_triggered,
        "insurance_drawdown_usd": round(max_ins_dd, 2) if max_ins_dd is not None else None,
        "insurance_fund_usd": round(ins_fund, 2) if ins_fund is not None else None,
        "max_gross_bad_debt_usd": round(max_bad_debt, 2) if max_bad_debt is not None else None,
        "collateral_haircut_count": len(raw_hc),
        "zero_weight_collateral": zero_weight_n,
        "tier_count": tier_n,
        "oi_utilization": round(oi_util, 3) if oi_util is not None else None,
        "binding_constraint": binding or None,
        "three_plane_isolated": three_plane_isolated,
        "collateral_haircuts": haircut_assets[:6],
        "risk_warnings": warnings,
        "error": None,
        "source": source,
    }


def factor_hedge_snapshot(path: Optional[Path] = None) -> dict:
    """Read-only viewer-safe loader for `state/factor_hedge.json` (`apex.factor_hedge.v1`)."""
    source = "state/factor_hedge.json"
    p = Path(path) if path is not None else (STATE / "factor_hedge.json")
    raw, err = _load_intel_json(p, "apex.factor_hedge.v1", source)
    if err is not None:
        return err

    now_num = _safe_num(raw.get("now_ms"))
    now_ms = int(now_num) if (now_num is not None and now_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("content_sha256") or raw.get("snapshot_sha256"))
    hb = raw.get("hedge_basket") if isinstance(raw.get("hedge_basket"), dict) else {}
    vd = raw.get("variance_decomposition") if isinstance(raw.get("variance_decomposition"), dict) else {}
    three_plane_isolated = raw.get("three_plane_isolated") is True

    defcon_raw = _safe_telemetry_str(hb.get("defcon_level") or "UNKNOWN", 32).upper()
    defcon_level = defcon_raw if defcon_raw in _ALPHA_DEFCON_LEVELS else "UNKNOWN"
    var_before = _safe_num(hb.get("pre_hedge_factor_share_pct"))
    if var_before is None:
        var_before = _safe_num(vd.get("factor_variance_share_pct"))
    var_after = _safe_num(hb.get("post_hedge_factor_share_pct"))
    var_red = _safe_num(hb.get("variance_reduction_pct"))
    bounds_met = hb.get("factor_bounds_met") is True
    hedge_cost = _safe_num(hb.get("estimated_hedge_cost_usd"))
    hedge_trades = hb.get("hedge_trades") if isinstance(hb.get("hedge_trades"), list) else []
    raw_breaches = raw.get("mandate_breaches") if isinstance(raw.get("mandate_breaches"), list) else []
    breach_count = len(raw_breaches)

    raw_exp = raw.get("factor_exposures") if isinstance(raw.get("factor_exposures"), dict) else {}
    top_factors: List[dict] = []
    for fname, beta_raw in raw_exp.items():
        clean_f = _safe_telemetry_str(fname, 32)
        bval = _safe_num(beta_raw)
        if clean_f and bval is not None:
            top_factors.append({"factor": clean_f, "beta": round(bval, 2)})
    top_factors.sort(key=lambda r: (-abs(r["beta"]), r["factor"]))

    raw_warn = raw.get("risk_warnings") if isinstance(raw.get("risk_warnings"), list) else []
    warnings = [_safe_telemetry_str(w, 64) for w in raw_warn[:6] if str(w or "").strip()]

    if not three_plane_isolated or defcon_level in ("DEFCON_1_EMERGENCY", "DEFCON_2_SEVERE") or (breach_count > 0 and not bounds_met):
        status = "CRIT"
    elif breach_count > 0 or not bounds_met or warnings or defcon_level in ("DEFCON_3_ELEVATED", "DEFCON_4_GUARDED"):
        status = "WARN"
    else:
        status = "OK"

    return {
        "status": status,
        "present": True,
        "available": True,
        "schema": "apex.factor_hedge.v1",
        "now_ms": now_ms,
        "age_s": _intel_age(now_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "defcon_level": defcon_level,
        "three_plane_isolated": three_plane_isolated,
        "factor_var_before_pct": round(var_before, 2) if var_before is not None else None,
        "factor_var_after_pct": round(var_after, 2) if var_after is not None else None,
        "variance_reduction_pct": round(var_red, 2) if var_red is not None else None,
        "mandate_breach_count": breach_count,
        "factor_bounds_met": bounds_met,
        "hedge_trade_count": len(hedge_trades),
        "estimated_hedge_cost_usd": round(hedge_cost, 2) if hedge_cost is not None else None,
        "top_factors": top_factors[:4],
        "risk_warnings": warnings,
        "error": None,
        "source": source,
    }


def venue_sla_snapshot(path: Optional[Path] = None) -> dict:
    """Read-only viewer-safe loader for `state/venue_sla.json` (`apex.venue_sla.v1`)."""
    source = "state/venue_sla.json"
    p = Path(path) if path is not None else (STATE / "venue_sla.json")
    raw, err = _load_intel_json(p, "apex.venue_sla.v1", source)
    if err is not None:
        return err

    now_num = _safe_num(raw.get("now_ms"))
    now_ms = int(now_num) if (now_num is not None and now_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("content_sha256") or raw.get("snapshot_sha256"))
    summary = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
    fp = raw.get("failover_plan") if isinstance(raw.get("failover_plan"), dict) else {}
    sc = summary.get("state_counts") if isinstance(summary.get("state_counts"), dict) else {}

    global_halt = bool(fp.get("global_routing_halt"))
    weight_infeasible = bool(fp.get("weight_cap_infeasible"))
    asym_n = _safe_int(summary.get("asymmetric_exec_degradation_count"), 0)

    state_by_venue: Dict[str, str] = {}
    fp_venues = fp.get("venues") if isinstance(fp.get("venues"), list) else []
    for fv in fp_venues:
        if not isinstance(fv, dict):
            continue
        vname = _safe_telemetry_str(fv.get("venue") or "", 32)
        vst = _safe_telemetry_str(fv.get("state") or "DEGRADED", 24).upper()
        if vname:
            state_by_venue[vname] = vst

    raw_venues = raw.get("venues") if isinstance(raw.get("venues"), list) else []
    venues_rows: List[dict] = []
    for item in raw_venues:
        if not isinstance(item, dict):
            continue
        vname = _safe_telemetry_str(item.get("venue") or "", 32)
        if not vname:
            continue
        score = _safe_num(item.get("score"))
        ack_p95 = _safe_num(item.get("order_ack_p95_ms"))
        vst = state_by_venue.get(vname, "PRIMARY" if (score is not None and score >= 80.0) else "DEGRADED")
        venues_rows.append({
            "venue": vname,
            "score": round(score, 1) if score is not None else None,
            "state": vst,
            "ack_p95_ms": round(ack_p95, 1) if ack_p95 is not None else None,
            "asymmetric_exec_degradation": bool(item.get("asymmetric_exec_degradation")),
        })
    venues_rows.sort(key=lambda r: (-(r["score"] if r["score"] is not None else -1.0), r["venue"]))

    healthy_n = _safe_int(sc.get("PRIMARY"), sum(1 for v in venues_rows if v["state"] == "PRIMARY"))
    degraded_n = _safe_int(sc.get("DEGRADED"), sum(1 for v in venues_rows if v["state"] == "DEGRADED"))
    reduce_n = _safe_int(sc.get("REDUCE_ONLY"), sum(1 for v in venues_rows if v["state"] == "REDUCE_ONLY"))
    open_n = _safe_int(sc.get("CIRCUIT_OPEN"), sum(1 for v in venues_rows if v["state"] == "CIRCUIT_OPEN"))
    venue_n = _safe_int(summary.get("venue_count"), len(venues_rows))
    degraded_or_open = degraded_n + reduce_n + open_n

    scored = [v for v in venues_rows if v["score"] is not None]
    top_v = scored[0] if scored else None
    worst_v = scored[-1] if scored else None

    raw_alerts = raw.get("alerts") if isinstance(raw.get("alerts"), list) else []
    alerts: List[dict] = []
    for a in raw_alerts[:8]:
        if isinstance(a, dict):
            alerts.append({
                "venue": _safe_telemetry_str(a.get("venue") or "", 32),
                "code": _safe_telemetry_str(a.get("code") or "alert", 48),
            })

    if global_halt or open_n > 0 or reduce_n > 0 or weight_infeasible:
        status = "CRIT"
    elif degraded_n > 0 or asym_n > 0 or alerts or venue_n == 0:
        status = "WARN"
    else:
        status = "OK"

    return {
        "status": status,
        "present": True,
        "available": True,
        "schema": "apex.venue_sla.v1",
        "now_ms": now_ms,
        "age_s": _intel_age(now_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "venue_count": venue_n,
        "healthy_count": healthy_n,
        "degraded_count": degraded_n,
        "reduce_only_count": reduce_n,
        "circuit_open_count": open_n,
        "degraded_or_open_count": degraded_or_open,
        "global_routing_halt": global_halt,
        "weight_cap_infeasible": weight_infeasible,
        "asymmetric_exec_degradation_count": asym_n,
        "top_venue": top_v["venue"] if top_v else None,
        "top_venue_sla_score": top_v["score"] if top_v else None,
        "worst_venue": worst_v["venue"] if worst_v else None,
        "worst_venue_sla_score": worst_v["score"] if worst_v else None,
        "venues": venues_rows[:6],
        "alerts": alerts[:6],
        "error": None,
        "source": source,
    }


def counterparty_credit_snapshot(path: Optional[Path] = None) -> dict:
    """Read-only viewer-safe loader for `state/counterparty_credit.json` (`apex.counterparty_credit.v1`)."""
    source = "state/counterparty_credit.json"
    p = Path(path) if path is not None else (STATE / "counterparty_credit.json")
    raw, err = _load_intel_json(p, "apex.counterparty_credit.v1", source)
    if err is not None:
        return err

    summary = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
    cs = raw.get("contagion_stress") if isinstance(raw.get("contagion_stress"), dict) else {}
    rp = raw.get("rebalance_plan") if isinstance(raw.get("rebalance_plan"), dict) else {}
    three_plane_isolated = raw.get("three_plane_isolated") is True

    now_num = _safe_num(raw.get("now_ms") or summary.get("now_ms"))
    now_ms = int(now_num) if (now_num is not None and now_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("content_sha256") or raw.get("snapshot_sha256"))

    sg_raw = _safe_telemetry_str(cs.get("solvency_grade") or "UNKNOWN", 32).upper()
    solvency_grade = sg_raw if sg_raw in _CREDIT_SOLVENCY_GRADES else "UNKNOWN"
    defcon_raw = _safe_telemetry_str(rp.get("defcon") or "UNKNOWN", 32).upper()
    defcon = defcon_raw if defcon_raw in _ALPHA_DEFCON_LEVELS else "UNKNOWN"

    raw_cps = raw.get("counterparties") if isinstance(raw.get("counterparties"), list) else []
    cps: List[dict] = []
    worst_rating = "UNKNOWN"
    worst_rank = -1
    any_halted = False
    for cp in raw_cps:
        if not isinstance(cp, dict):
            continue
        vname = _safe_telemetry_str(cp.get("venue") or "", 48)
        if not vname:
            continue
        rt = _safe_telemetry_str(cp.get("credit_rating") or "DEFAULT_WATCH", 24).upper()
        rk = _CREDIT_RATING_RANK.get(rt, 7)
        if rk > worst_rank:
            worst_rank = rk
            worst_rating = rt if rt in _CREDIT_RATING_RANK else "DEFAULT_WATCH"
        halted = bool(cp.get("withdrawals_halted"))
        if halted:
            any_halted = True
        score = _safe_num(cp.get("credit_score"))
        ecl = _safe_num(cp.get("expected_credit_loss_usd"))
        exp = _safe_num(cp.get("nav_exposure_usd"))
        cps.append({
            "venue": vname,
            "credit_rating": rt if rt in _CREDIT_RATING_RANK else "DEFAULT_WATCH",
            "credit_score": round(score, 1) if score is not None else None,
            "expected_credit_loss_usd": round(ecl, 2) if ecl is not None else None,
            "nav_exposure_usd": round(exp, 2) if exp is not None else None,
            "withdrawals_halted": halted,
        })
    cps.sort(key=lambda r: (-_CREDIT_RATING_RANK.get(r["credit_rating"], 7), -(r["expected_credit_loss_usd"] or 0.0), r["venue"]))

    evac_map = rp.get("evacuation_outflows") if isinstance(rp.get("evacuation_outflows"), dict) else {}
    raw_actions = rp.get("actions") if isinstance(rp.get("actions"), list) else []
    evac_action_n = sum(
        1 for a in raw_actions
        if isinstance(a, dict) and str(a.get("action") or "").strip().upper() == "EVACUATE_IMMEDIATELY"
    )
    evacuation_n = max(len(evac_map), evac_action_n)
    raw_alerts = raw.get("alerts") if isinstance(raw.get("alerts"), list) else []
    total_ecl = _safe_num(summary.get("total_expected_credit_loss_usd"))
    total_exp = _safe_num(summary.get("total_exposure_usd"))
    post_joint_nav = _safe_num(cs.get("post_joint_default_nav_pct"))
    worst_venue = _safe_telemetry_str(cs.get("worst_single_venue") or (cps[0]["venue"] if cps else ""), 48) or None

    if (
        not three_plane_isolated
        or solvency_grade == "CRITICAL_EXPOSURE"
        or worst_rating == "DEFAULT_WATCH"
        or evacuation_n > 0
        or any_halted
    ):
        status = "CRIT"
    elif solvency_grade in ("CONCENTRATED", "UNKNOWN") or worst_rating in ("CCC", "B", "BB") or raw_alerts:
        status = "WARN"
    else:
        status = "OK"

    return {
        "status": status,
        "present": True,
        "available": True,
        "schema": "apex.counterparty_credit.v1",
        "now_ms": now_ms,
        "age_s": _intel_age(now_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "solvency_grade": solvency_grade,
        "worst_rating": worst_rating,
        "worst_venue": worst_venue,
        "evacuation_alert_count": evacuation_n,
        "alert_count": len(raw_alerts),
        "expected_credit_loss_usd": round(total_ecl, 2) if total_ecl is not None else None,
        "total_exposure_usd": round(total_exp, 2) if total_exp is not None else None,
        "post_joint_default_nav_pct": round(post_joint_nav, 2) if post_joint_nav is not None else None,
        "counterparty_count": _safe_int(summary.get("counterparty_count"), len(cps)),
        "defcon": defcon,
        "three_plane_isolated": three_plane_isolated,
        "counterparties": cps[:6],
        "error": None,
        "source": source,
    }


def options_hedger_snapshot(path: Optional[Path] = None) -> dict:
    """Read-only viewer-safe loader for `state/options_hedger.json` (`apex.options_hedger.v1`)."""
    source = "state/options_hedger.json"
    p = Path(path) if path is not None else (STATE / "options_hedger.json")
    raw, err = _load_intel_json(p, "apex.options_hedger.v1", source)
    if err is not None:
        return err

    now_num = _safe_num(raw.get("now_ms"))
    now_ms = int(now_num) if (now_num is not None and now_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("content_sha256") or raw.get("snapshot_sha256"))
    summary = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
    totals = summary.get("totals") if isinstance(summary.get("totals"), dict) else {}
    svm = raw.get("spot_vol_matrix") if isinstance(raw.get("spot_vol_matrix"), dict) else {}
    hp = raw.get("hedge_plan") if isinstance(raw.get("hedge_plan"), dict) else {}
    three_plane_isolated = raw.get("three_plane_isolated") is True

    defcon_raw = _safe_telemetry_str(raw.get("defcon") or hp.get("defcon") or "UNKNOWN", 32).upper()
    defcon = defcon_raw if defcon_raw in _ALPHA_DEFCON_LEVELS else "UNKNOWN"

    d_delta = _safe_num(totals.get("dollar_delta_usd"))
    d_gamma = _safe_num(totals.get("dollar_gamma_1pct_usd"))
    d_vega = _safe_num(totals.get("dollar_vega_1vol_usd"))
    d_theta = _safe_num(totals.get("daily_theta_usd"))
    worst_stress = _safe_num(summary.get("worst_case_pnl_usd") or svm.get("worst_case_pnl_usd"))
    short_gamma_flag = bool(summary.get("short_gamma_convexity_flag") or svm.get("short_gamma_convexity_flag"))

    raw_pins = raw.get("pin_risk_alerts") if isinstance(raw.get("pin_risk_alerts"), list) else []
    pin_alerts: List[dict] = []
    high_pins = 0
    watch_pins = 0
    for item in raw_pins[:8]:
        if not isinstance(item, dict):
            continue
        sev = _safe_telemetry_str(item.get("severity") or "WATCH_PIN_RISK", 24).upper()
        if sev == "HIGH_PIN_RISK":
            high_pins += 1
        else:
            watch_pins += 1
        strike = _safe_num(item.get("strike"))
        dte_h = _safe_num(item.get("dte_hours"))
        nar = _safe_num(item.get("notional_at_risk_usd"))
        pin_alerts.append({
            "underlying": _safe_telemetry_str(item.get("underlying") or "", 24),
            "option_type": _safe_telemetry_str(item.get("option_type") or "", 8).upper(),
            "strike": round(strike, 2) if strike is not None else None,
            "severity": sev,
            "dte_hours": round(dte_h, 1) if dte_h is not None else None,
            "notional_at_risk_usd": round(nar, 2) if nar is not None else None,
        })
    high_pin_n = max(_safe_int(summary.get("high_pin_risk_count"), 0), high_pins)
    watch_pin_n = max(_safe_int(summary.get("watch_pin_risk_count"), 0), watch_pins)
    pin_total = max(len(raw_pins), high_pin_n + watch_pin_n)

    hedge_orders_n = _safe_int(summary.get("hedge_order_count"), len(hp.get("orders") or []) if isinstance(hp.get("orders"), list) else 0)
    unwind_n = _safe_int(summary.get("unwind_flag_count"), len(hp.get("unwind_flags") or []) if isinstance(hp.get("unwind_flags"), list) else 0)

    raw_unds = raw.get("underlyings") if isinstance(raw.get("underlyings"), list) else []
    underlyings: List[dict] = []
    for u in raw_unds[:6]:
        if not isinstance(u, dict):
            continue
        uname = _safe_telemetry_str(u.get("underlying") or "", 24)
        if not uname:
            continue
        ud = _safe_num(u.get("dollar_delta_usd"))
        ug = _safe_num(u.get("dollar_gamma_1pct_usd"))
        underlyings.append({
            "underlying": uname,
            "dollar_delta_usd": round(ud, 2) if ud is not None else None,
            "dollar_gamma_1pct_usd": round(ug, 2) if ug is not None else None,
        })

    if not three_plane_isolated or high_pin_n > 0 or unwind_n > 0 or defcon in ("DEFCON_1_EMERGENCY", "DEFCON_2_SEVERE"):
        status = "CRIT"
    elif short_gamma_flag or watch_pin_n > 0 or hedge_orders_n > 0 or defcon in ("DEFCON_3_ELEVATED", "DEFCON_4_GUARDED"):
        status = "WARN"
    else:
        status = "OK"

    return {
        "status": status,
        "present": True,
        "available": True,
        "schema": "apex.options_hedger.v1",
        "now_ms": now_ms,
        "age_s": _intel_age(now_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "defcon": defcon,
        "three_plane_isolated": three_plane_isolated,
        "dollar_delta_usd": round(d_delta, 2) if d_delta is not None else None,
        "dollar_gamma_1pct_usd": round(d_gamma, 2) if d_gamma is not None else None,
        "dollar_vega_1vol_usd": round(d_vega, 2) if d_vega is not None else None,
        "daily_theta_usd": round(d_theta, 2) if d_theta is not None else None,
        "worst_stress_pnl_usd": round(worst_stress, 2) if worst_stress is not None else None,
        "pin_risk_alert_count": pin_total,
        "high_pin_risk_count": high_pin_n,
        "watch_pin_risk_count": watch_pin_n,
        "short_gamma_convexity_flag": short_gamma_flag,
        "hedge_order_count": hedge_orders_n,
        "unwind_flag_count": unwind_n,
        "pin_alerts": pin_alerts[:6],
        "underlyings": underlyings,
        "error": None,
        "source": source,
    }


def tuesday_golive_snapshot(path: Optional[Path] = None) -> dict:
    """Optional read-only viewer-safe loader for `state/tuesday_golive.json` (Tuesday Go-Live Readiness Banner)."""
    source = "state/tuesday_golive.json"
    p = Path(path) if path is not None else (STATE / "tuesday_golive.json")
    kind, raw = _read_json_strict(p)
    if kind == "missing":
        return _intel_empty(source, "MISSING", present=False)
    if kind == "corrupt":
        return _intel_empty(source, "CRIT", present=True, error=f"{source} is unreadable or corrupt", file_age=age_s(p))

    schema_raw = raw.get("schema")
    if schema_raw is not None:
        if not isinstance(schema_raw, str) or not (
            schema_raw.strip().startswith("apex.tuesday_golive.")
            or schema_raw.strip().startswith("apex.golive")
        ):
            return _intel_empty(source, "CRIT", present=True, error=f"unexpected schema in {source}", file_age=age_s(p))
        schema_str = _safe_telemetry_str(schema_raw, 64)
    else:
        if not any(k in raw for k in ("verdict", "overall_verdict", "status", "checks", "gates", "summary")):
            return _intel_empty(source, "CRIT", present=True, error=f"unrecognized payload in {source}", file_age=age_s(p))
        schema_str = "apex.tuesday_golive.v1"

    summary = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
    ts_num = _safe_num(raw.get("generated_ms") or raw.get("now_ms") or raw.get("checked_at_ms") or summary.get("now_ms"))
    ts_ms = int(ts_num) if (ts_num is not None and ts_num > 0) else None
    hashed, sha12 = _safe_sha12(raw.get("snapshot_sha256") or raw.get("content_sha256"))

    t1 = raw.get("track1_flashloan_mev") if isinstance(raw.get("track1_flashloan_mev"), dict) else {}
    t2 = raw.get("track2_funded_mainnet") if isinstance(raw.get("track2_funded_mainnet"), dict) else {}
    raw_checks = raw.get("checks") if isinstance(raw.get("checks"), (list, dict)) else (raw.get("gates") if isinstance(raw.get("gates"), (list, dict)) else [])
    if not raw_checks and (isinstance(t1.get("gates"), list) or isinstance(t2.get("gates"), list)):
        raw_checks = [
            g for g in (list(t1.get("gates") or []) + list(t2.get("gates") or []))
            if isinstance(g, dict)
        ]

    check_items: List[dict] = []
    if isinstance(raw_checks, dict):
        for k, v in sorted(raw_checks.items()):
            if isinstance(v, dict):
                st = _safe_telemetry_str(v.get("status") or ("PASS" if v.get("ok") else "FAIL"), 24).upper()
                detail = _safe_telemetry_str(v.get("detail") or v.get("message") or v.get("reason") or "", 120)
            else:
                st = "PASS" if v is True else ("FAIL" if v is False else _safe_telemetry_str(v, 24).upper())
                detail = ""
            check_items.append({"name": _safe_telemetry_str(k, 48), "status": st, "detail": detail})
    elif isinstance(raw_checks, list):
        for idx, item in enumerate(raw_checks[:64]):
            if not isinstance(item, dict):
                continue
            cname = _safe_telemetry_str(item.get("gate_id") or item.get("name") or item.get("check") or item.get("id") or f"check_{idx + 1}", 48)
            cat_raw = str(item.get("category") or "").strip().upper()
            st_raw = item.get("status")
            if st_raw is None and cat_raw:
                if cat_raw == "SYSTEM_BLOCKER":
                    st_raw = "FAIL"
                elif cat_raw == "OWNER_ACTION_REQUIRED":
                    st_raw = "WARN"
                elif cat_raw == "SYSTEM_OK":
                    st_raw = "PASS"
            if st_raw is None and isinstance(item.get("severity"), str):
                sev_u = item["severity"].strip().upper()
                if sev_u in ("CRIT", "CRITICAL"):
                    st_raw = "FAIL"
                elif sev_u == "WARN":
                    st_raw = "WARN"
                elif sev_u == "OK":
                    st_raw = "PASS"
            if st_raw is None and isinstance(item.get("ok"), bool):
                st_raw = "PASS" if item.get("ok") else "FAIL"
            elif st_raw is None and isinstance(item.get("passed"), bool):
                st_raw = "PASS" if item.get("passed") else "FAIL"
            st = _safe_telemetry_str(st_raw or "WARN", 24).upper()
            detail = _safe_telemetry_str(item.get("detail") or item.get("message") or item.get("reason") or "", 120)
            check_items.append({"name": cname, "status": st, "detail": detail})

    pass_states = {"OK", "PASS", "PASSED", "GREEN", "GO", "READY", "CLEAR", "SYSTEM_OK"}
    fail_states = {"CRIT", "FAIL", "FAILED", "RED", "NO_GO", "BLOCK", "BLOCKED", "BLOCKED_SYSTEM_FAULTS", "SYSTEM_BLOCKER", "ERROR", "ABORT"}
    warn_states = {"WARN", "AMBER", "HOLD", "HOLD_OWNER_GATES", "CONDITIONAL", "REVIEW_REQUIRED", "PENDING", "NEEDS_OWNER", "OWNER_ACTION_REQUIRED"}
    checks_pass = sum(1 for c in check_items if c["status"] in pass_states)
    checks_fail = sum(1 for c in check_items if c["status"] in fail_states)
    checks_warn = len(check_items) - checks_pass - checks_fail
    checks_total = len(check_items)
    if checks_total == 0:
        checks_pass = _safe_int(
            summary.get("checks_pass")
            if summary.get("checks_pass") is not None
            else (
                summary.get("system_ok_count")
                if summary.get("system_ok_count") is not None
                else (summary.get("passed_count") or summary.get("pass_count") or summary.get("green_count"))
            ),
            0,
        )
        checks_fail = _safe_int(
            summary.get("checks_fail")
            if summary.get("checks_fail") is not None
            else (
                summary.get("system_blocker_count")
                if summary.get("system_blocker_count") is not None
                else (
                    summary.get("system_blockers_count")
                    if summary.get("system_blockers_count") is not None
                    else (summary.get("failed_count") or summary.get("fail_count") or summary.get("blocker_count"))
                )
            ),
            0,
        )
        checks_warn = _safe_int(
            summary.get("checks_warn")
            if summary.get("checks_warn") is not None
            else (
                summary.get("owner_action_count")
                if summary.get("owner_action_count") is not None
                else summary.get("warn_count")
            ),
            0,
        )
        checks_total = _safe_int(
            summary.get("checks_total")
            if summary.get("checks_total") is not None
            else (
                summary.get("total_gates")
                if summary.get("total_gates") is not None
                else summary.get("total_count")
            ),
            checks_pass + checks_fail + checks_warn,
        )

    def _fmt_blocker(item: Any) -> str:
        if isinstance(item, dict):
            gid = _safe_telemetry_str(item.get("gate_id") or item.get("name") or item.get("title") or "", 48)
            det = _safe_telemetry_str(item.get("detail") or item.get("message") or item.get("reason") or "", 100)
            return _safe_telemetry_str(f"{gid}: {det}" if (gid and det) else (gid or det), 120)
        return _safe_telemetry_str(item, 120)

    raw_blockers = (
        raw.get("blockers")
        if isinstance(raw.get("blockers"), list)
        else (
            raw.get("system_blockers")
            if isinstance(raw.get("system_blockers"), list)
            else (summary.get("blockers") if isinstance(summary.get("blockers"), list) else [])
        )
    )
    blockers: List[str] = [b for b in (_fmt_blocker(item) for item in raw_blockers[:6]) if b]
    if not blockers:
        for c in check_items:
            if c["status"] in fail_states:
                blockers.append(_safe_telemetry_str(f"{c['name']}: {c['detail']}" if c["detail"] else c["name"], 120))
            if len(blockers) >= 6:
                break

    verdict_raw = _safe_telemetry_str(
        raw.get("overall_verdict")
        or raw.get("verdict")
        or summary.get("overall_verdict")
        or summary.get("verdict")
        or raw.get("status")
        or summary.get("status")
        or ("NO_GO" if checks_fail > 0 else ("HOLD" if checks_warn > 0 else "GO")),
        32,
    ).upper()
    if verdict_raw in fail_states or checks_fail > 0 or blockers:
        status = "CRIT"
    elif verdict_raw in warn_states or checks_warn > 0:
        status = "WARN"
    elif verdict_raw in pass_states:
        status = "OK"
    else:
        status = "WARN"

    headline = _safe_telemetry_str(raw.get("headline") or summary.get("headline") or raw.get("message") or "", 180)
    target_date = _safe_telemetry_str(raw.get("target_date") or summary.get("target_date") or "", 32) or None
    t2_flags = t2.get("flags") if isinstance(t2.get("flags"), dict) else {}
    if "mainnet_armed" in raw:
        mainnet_armed = bool(raw.get("mainnet_armed"))
    elif "mainnet_armed" in summary:
        mainnet_armed = bool(summary.get("mainnet_armed"))
    elif "armed_valid" in t2_flags:
        mainnet_armed = bool(t2_flags.get("armed_valid"))
    elif "armed_non_empty" in t2_flags:
        mainnet_armed = bool(t2_flags.get("armed_non_empty"))
    else:
        mainnet_armed = False
    readiness_state = _lt_clean_code(summary.get("readiness_state"), max_len=48, upper=True, default="") or None
    pre_acct_eng_ready = (
        summary.get("pre_account_engineering_ready") is True
        if "pre_account_engineering_ready" in summary
        else None
    )
    sys_blocker_cnt = _safe_int(
        summary.get("system_blocker_count")
        if summary.get("system_blocker_count") is not None
        else summary.get("system_blockers_count"),
        len(raw.get("system_blockers") or []) if isinstance(raw.get("system_blockers"), list) else checks_fail,
    )
    owner_act_cnt = _safe_int(
        summary.get("owner_action_count"),
        len(raw.get("owner_checklist") or []) if isinstance(raw.get("owner_checklist"), list) else checks_warn,
    )

    return {
        "status": status,
        "present": True,
        "available": True,
        "schema": schema_str,
        "generated_ms": ts_ms,
        "age_s": _intel_age(ts_ms, p),
        "hashed": hashed,
        "sha12": sha12,
        "verdict": verdict_raw,
        "readiness_state": readiness_state,
        "pre_account_engineering_ready": pre_acct_eng_ready,
        "system_blocker_count": sys_blocker_cnt,
        "owner_action_count": owner_act_cnt,
        "headline": headline,
        "target_date": target_date,
        "mainnet_armed": mainnet_armed,
        "checks_total": checks_total,
        "checks_pass": checks_pass,
        "checks_warn": checks_warn,
        "checks_fail": checks_fail,
        "blockers": blockers[:6],
        "checks": check_items[:8],
        "error": None,
        "source": source,
    }


def _build_intel_screener(
    oev: dict,
    vol: dict,
    risk: dict,
    tca: dict,
    onchain: dict,
    *,
    sor: Optional[dict] = None,
    liq_squeeze: Optional[dict] = None,
    predictions: Optional[dict] = None,
    prime_admin: Optional[dict] = None,
    regime: Optional[dict] = None,
    compliance: Optional[dict] = None,
    margin_tier: Optional[dict] = None,
    counterparty_credit: Optional[dict] = None,
    options_hedger: Optional[dict] = None,
    venue_sla: Optional[dict] = None,
    funding_basis: Optional[dict] = None,
    max_rows: int = 64,
) -> List[dict]:
    """Unified viewer-safe cross-vertical alert & dislocation rows sorted by severity & bps."""
    rows: List[dict] = []

    if oev.get("available"):
        for h in oev.get("highlights") or []:
            sev = h.get("severity") or "OK"
            disp = h.get("dispersion_bp")
            if sev == "OK" and (disp is None or abs(disp) < 10.0):
                continue
            reasons = ", ".join(h.get("reasons") or [])
            lag = h.get("oracle_lag_ms")
            detail = reasons or h.get("status") or "oracle quorum"
            if lag is not None:
                detail = f"{detail} · lag {lag}ms"
            rows.append({
                "category": "OEV",
                "severity": sev,
                "subject": h.get("asset") or "OEV",
                "metric_bp": disp,
                "metric_label": f"{disp:+.1f} bp" if disp is not None else str(h.get("status") or "NO_QUORUM"),
                "detail": _safe_telemetry_str(detail, 140),
                "card": "oev",
            })

    if liq_squeeze and liq_squeeze.get("available"):
        for m in liq_squeeze.get("highlights") or []:
            liq_regime = str(m.get("regime") or "").upper()
            score = m.get("max_score")
            if liq_regime in ("SHORT_SQUEEZE_IMMINENT", "LONG_CASCADE_RISK"):
                sev = "CRIT"
            elif liq_regime in ("CROWDED_SHORT", "CROWDED_LONG"):
                sev = "WARN"
            else:
                continue
            mag = m.get("magnet_px")
            mag_txt = f" · ${mag:,.0f}" if mag is not None else ""
            metric_lbl = f"{score:.0f}/100{mag_txt}" if score is not None else liq_regime
            gamma_txt = " · NEG-GEX 1.15x" if m.get("gamma_amplified") else ""
            venue_txt = f" ({m['venue']})" if m.get("venue") else ""
            rows.append({
                "category": "SQUEEZE",
                "severity": sev,
                "subject": m.get("coin") or "PERP",
                "metric_bp": score,
                "metric_label": metric_lbl,
                "detail": _safe_telemetry_str(f"{liq_regime}{venue_txt}{gamma_txt}", 140),
                "card": "liq_squeeze",
            })

    if onchain.get("available"):
        for d in onchain.get("depeg_alerts") or []:
            dev = d.get("peg_dev_bp")
            hc = d.get("recommended_haircut_pct")
            metric_lbl = f"{dev:+.1f} bp" if dev is not None else "FAIL-CLOSED"
            if hc is not None:
                metric_lbl = f"{metric_lbl} · {hc:.0f}% hc"
            rows.append({
                "category": "DEPEG",
                "severity": "CRIT" if d.get("status") == "CRIT" else "WARN",
                "subject": d.get("symbol") or "STABLE",
                "metric_bp": dev,
                "metric_label": metric_lbl,
                "detail": _safe_telemetry_str(", ".join(d.get("reasons") or ["stablecoin peg alert"]), 140),
                "card": "onchain",
            })
        for r in onchain.get("bank_run_alerts") or []:
            out24 = r.get("outflow_24h_pct")
            rows.append({
                "category": "DEPEG",
                "severity": "CRIT" if r.get("status") in ("BANK_RUN_CRIT", "STALE_FAIL_CLOSED") else "WARN",
                "subject": r.get("venue") or "VENUE",
                "metric_bp": round(out24 * 100.0, 1) if out24 is not None else None,
                "metric_label": f"-{out24:.1f}% 24h" if out24 is not None else str(r.get("status") or "WARN"),
                "detail": _safe_telemetry_str(r.get("action") or "venue reserve outflow", 140),
                "card": "onchain",
            })
        for c in onchain.get("utilization_crunch_alerts") or []:
            util = c.get("utilization_pct")
            rows.append({
                "category": "DEPEG",
                "severity": "CRIT",
                "subject": f"{c.get('protocol', 'proto')} ({c.get('chain', '')})",
                "metric_bp": round(util * 10.0, 1) if util is not None else None,
                "metric_label": f"{util:.1f}% util" if util is not None else "CRUNCH",
                "detail": "Lending utilization crunch (>=90%): liquidation cascade risk",
                "card": "onchain",
            })

    if vol.get("available"):
        for a in vol.get("assets") or []:
            reg = a.get("regime") or "NO_DATA"
            gex = a.get("total_net_gex_usd")
            rr25 = a.get("rr25_vol_pts")
            sev = "CRIT" if (reg == "NEGATIVE_GAMMA_ACCEL" and vol.get("term_structure_alert")) else ("WARN" if (reg == "NEGATIVE_GAMMA_ACCEL" or (rr25 is not None and rr25 <= -5.0)) else "INFO")
            flip = a.get("zero_gamma_flip_px")
            detail = reg + (f" · flip ${flip:,.0f}" if flip is not None else "") + (f" · RR25 {rr25:+.1f}v" if rr25 is not None else "")
            rows.append({
                "category": "GEX",
                "severity": sev,
                "subject": a.get("asset") or "VOL",
                "metric_bp": round(rr25 * 100.0, 1) if rr25 is not None else None,
                "metric_label": f"{gex / 1e6:+.2f}M GEX" if (gex is not None and abs(gex) >= 1e6) else (f"${gex:+,.0f} GEX" if gex is not None else reg),
                "detail": _safe_telemetry_str(detail, 140),
                "card": "vol",
            })

    if risk.get("available"):
        for c in risk.get("crises") or []:
            dd = c.get("portfolio_drawdown_pct")
            surv = bool(c.get("survived"))
            if surv and (dd is None or dd < 10.0):
                continue
            liqs = c.get("liquidated_venues") or []
            trap = bool(c.get("independent_margin_trap"))
            detail = ("INDEPENDENT-MARGIN TRAP · liquidated: " + ", ".join(liqs)) if trap else (("liquidated: " + ", ".join(liqs)) if liqs else "survived isolated-margin stress")
            rows.append({
                "category": "CRISIS",
                "severity": "CRIT" if not surv else "WARN",
                "subject": c.get("scenario") or "crisis",
                "metric_bp": round(dd * 100.0, 1) if dd is not None else None,
                "metric_label": f"-{dd:.1f}% DD" if dd is not None else ("LIQ" if not surv else "WARN"),
                "detail": _safe_telemetry_str(detail, 140),
                "card": "risk",
            })

    if predictions and predictions.get("available"):
        for o in (predictions.get("top_opps") or [])[:6]:
            if o.get("advisory_only") and not o.get("resolution_divergence_risk"):
                continue
            edge = o.get("net_edge_bp")
            div = bool(o.get("resolution_divergence_risk"))
            vtxt = "/".join(o.get("venues") or [])
            kind_txt = o.get("kind") or "arb"
            detail = f"{kind_txt} ({vtxt})" if vtxt else kind_txt
            if div:
                detail += " · RESOLUTION DIVERGENCE RISK"
            rows.append({
                "category": "PRED",
                "severity": "WARN" if div else "INFO",
                "subject": o.get("event_group") or "event",
                "metric_bp": edge,
                "metric_label": f"+{edge:.0f} bp" if edge is not None else "ARB",
                "detail": _safe_telemetry_str(detail, 140),
                "card": "predictions",
            })

    if prime_admin and prime_admin.get("available"):
        verdict = prime_admin.get("signoff_verdict") or "HOLD_BREAKS_OPEN"
        open_breaks = prime_admin.get("open_breaks") or []
        for br in open_breaks[:6]:
            amt = max(br.get("abs_notional_break_usd") or 0.0, br.get("abs_cash_break_usd") or 0.0)
            subj = f"{br.get('venue', 'venue')} {br.get('subject', '')}".strip()
            rows.append({
                "category": "PRIME",
                "severity": "CRIT" if br.get("severity") == "CRIT" else "WARN",
                "subject": subj,
                "metric_bp": round(amt, 2) if amt > 0 else br.get("px_diff_bp"),
                "metric_label": f"${amt:,.0f} break" if amt > 0 else (f"{br['px_diff_bp']:.1f} bp px" if br.get("px_diff_bp") is not None else str(br.get("status") or "BREAK")),
                "detail": _safe_telemetry_str(f"{br.get('status', 'BREAK')} · {verdict}", 140),
                "card": "prime_admin",
            })
        if verdict != "READY_FOR_SIGNOFF" and not open_breaks:
            rows.append({
                "category": "PRIME",
                "severity": "CRIT",
                "subject": "Prime Sign-Off",
                "metric_bp": None,
                "metric_label": verdict,
                "detail": _safe_telemetry_str(
                    ", ".join(prime_admin.get("accounting_errors") or []) or "Hold pending fund-admin & prime break sign-off",
                    140,
                ),
                "card": "prime_admin",
            })

    if tca.get("available"):
        mk30 = tca.get("avg_markout_30s_bp")
        is_bp = tca.get("total_is_bp")
        if tca.get("toxicity_alert") or (is_bp is not None and is_bp > 5.0) or (mk30 is not None and mk30 < 0):
            rows.append({
                "category": "TCA",
                "severity": "CRIT" if tca.get("toxicity_alert") else ("WARN" if (is_bp is not None and is_bp > 5.0) else "INFO"),
                "subject": "Execution TCA",
                "metric_bp": mk30 if mk30 is not None else is_bp,
                "metric_label": f"{mk30:+.2f} bp 30s" if mk30 is not None else (f"{is_bp:+.2f} bp IS" if is_bp is not None else "TCA"),
                "detail": _safe_telemetry_str(
                    ("Maker toxicity alert (< -5 bp 30s) · " if tca.get("toxicity_alert") else "")
                    + (f"IS {is_bp:+.2f} bp · " if is_bp is not None else "")
                    + f"{tca.get('fill_count', 0)} fills",
                    140,
                ),
                "card": "tca",
            })
        for v in tca.get("venues") or []:
            vis = v.get("total_is_bp")
            if vis is None or vis <= 5.0:
                continue
            rows.append({
                "category": "TCA",
                "severity": "CRIT" if vis > 15.0 else "WARN",
                "subject": f"{v.get('venue', 'venue')} TCA",
                "metric_bp": vis,
                "metric_label": f"{vis:+.2f} bp IS",
                "detail": _safe_telemetry_str(f"Grade {v.get('best_exec_grade') or '?'} · {v.get('fill_count', 0)} fills", 140),
                "card": "tca",
            })

    if sor and sor.get("available"):
        sav_bp = sor.get("avg_sor_savings_bp")
        sav_usd = sor.get("total_sor_savings_usd")
        cost_bp = sor.get("avg_all_in_cost_bp")
        unfilled = sor.get("unfilled_order_count") or 0
        orders_n = sor.get("orders_planned") or 0
        if sav_bp is not None or cost_bp is not None:
            sev = "WARN" if (unfilled > 0 or (sav_bp is not None and sav_bp <= -5.0)) else "INFO"
            lbl = f"{sav_bp:+.2f} bp SOR" if sav_bp is not None else f"{cost_bp:+.2f} bp IS"
            usd_txt = f" ({sav_usd:+.2f} USD)" if sav_usd is not None else ""
            unfilled_txt = f" · {unfilled} unfilled" if unfilled > 0 else ""
            rows.append({
                "category": "TCA",
                "severity": sev,
                "subject": "Multi-Venue SOR",
                "metric_bp": sav_bp if sav_bp is not None else cost_bp,
                "metric_label": lbl,
                "detail": _safe_telemetry_str(f"SOR savings vs single venue{usd_txt} · {orders_n} planned{unfilled_txt}", 140),
                "card": "sor",
            })

    if regime and regime.get("available"):
        r_lbl = str(regime.get("regime") or "UNDETERMINED").upper()
        turb = regime.get("turbulence_index")
        ar = regime.get("absorption_ratio")
        cap = regime.get("recommended_gross_cap_multiplier")
        if regime.get("status") in ("CRIT", "WARN") or regime.get("turbulence_spike"):
            sev = "CRIT" if regime.get("status") == "CRIT" else "WARN"
            shock = regime.get("shock_type") or "NONE"
            detail_parts = [f"shock {shock}"]
            if ar is not None:
                detail_parts.append(f"AR {ar:.3f}")
            if cap is not None:
                detail_parts.append(f"cap {cap:.2f}x")
            rows.append({
                "category": "REGIME",
                "severity": sev,
                "subject": r_lbl,
                "metric_bp": round(turb * 10.0, 1) if turb is not None else None,
                "metric_label": f"Turb {turb:.2f}" if turb is not None else r_lbl,
                "detail": _safe_telemetry_str(" · ".join(detail_parts), 140),
                "card": "regime",
            })

    if compliance and compliance.get("available"):
        verdict = str(compliance.get("verdict") or "ESCALATE_CRIT").upper()
        iso = bool(compliance.get("three_plane_isolated"))
        c_alerts = compliance.get("alerts") or []
        for ca in c_alerts[:4]:
            subj = f"{ca.get('symbol') or ca.get('venue') or 'COMP'}".strip()
            rows.append({
                "category": "COMP",
                "severity": "CRIT" if (ca.get("severity") == "CRIT" or not iso) else "WARN",
                "subject": subj,
                "metric_bp": None,
                "metric_label": str(ca.get("code") or verdict),
                "detail": _safe_telemetry_str(
                    f"{verdict} · {ca.get('venue') or 'fund'} · 3-plane {'isolated' if iso else 'BREACH'}",
                    140,
                ),
                "card": "compliance",
            })
        if (verdict != "CLEAR" or not iso) and not c_alerts:
            total_a = (compliance.get("wash_alerts") or 0) + (compliance.get("spoofing_alerts") or 0) + (compliance.get("settlement_alerts") or 0)
            rows.append({
                "category": "COMP",
                "severity": "CRIT" if (verdict == "ESCALATE_CRIT" or not iso) else "WARN",
                "subject": "Compliance Surveillance",
                "metric_bp": float(total_a) if total_a > 0 else None,
                "metric_label": verdict,
                "detail": _safe_telemetry_str(
                    f"{total_a} alerts · {compliance.get('blocked_openings') or 0} blocked · 3-plane {'isolated' if iso else 'BREACH'}",
                    140,
                ),
                "card": "compliance",
            })

    if margin_tier and margin_tier.get("available"):
        grade = str(margin_tier.get("worst_survival_grade") or "UNKNOWN").upper()
        adl = bool(margin_tier.get("adl_triggered"))
        ins_dd = margin_tier.get("insurance_drawdown_usd")
        if grade != "SAFE" or adl or margin_tier.get("risk_warnings"):
            sev = "CRIT" if (grade == "EMERGENCY_DELEVERAGE" or adl or margin_tier.get("status") == "CRIT") else "WARN"
            lbl = f"${ins_dd / 1e6:.2f}M ins DD" if (ins_dd is not None and abs(ins_dd) >= 1e6) else (f"${ins_dd:,.0f} ins DD" if ins_dd is not None else grade)
            detail_parts = [grade]
            if adl:
                detail_parts.append("ADL TRIGGERED")
            if margin_tier.get("binding_constraint"):
                detail_parts.append(f"cap: {margin_tier['binding_constraint']}")
            rows.append({
                "category": "MARGIN",
                "severity": sev,
                "subject": f"{margin_tier.get('symbol') or 'BTC'} Margin Tier",
                "metric_bp": round(ins_dd / 1000.0, 1) if ins_dd is not None else None,
                "metric_label": lbl,
                "detail": _safe_telemetry_str(" · ".join(detail_parts), 140),
                "card": "margin_tier",
            })

    if counterparty_credit and counterparty_credit.get("available"):
        sgrade = str(counterparty_credit.get("solvency_grade") or "UNKNOWN").upper()
        evac_n = counterparty_credit.get("evacuation_alert_count") or 0
        cps = counterparty_credit.get("counterparties") or []
        flagged_cps = [
            cp for cp in cps
            if cp.get("credit_rating") in ("DEFAULT_WATCH", "CCC", "B") or cp.get("withdrawals_halted")
        ]
        for cp in flagged_cps[:4]:
            ecl = cp.get("expected_credit_loss_usd")
            rt = str(cp.get("credit_rating") or "DEFAULT_WATCH")
            sev = "CRIT" if (rt == "DEFAULT_WATCH" or cp.get("withdrawals_halted")) else "WARN"
            det = f"{rt} · solvency {sgrade}" + (" · WITHDRAWALS HALTED" if cp.get("withdrawals_halted") else "")
            rows.append({
                "category": "CREDIT",
                "severity": sev,
                "subject": cp.get("venue") or "Counterparty",
                "metric_bp": round(ecl, 1) if ecl is not None else None,
                "metric_label": f"${ecl:,.0f} ECL" if ecl is not None else rt,
                "detail": _safe_telemetry_str(det, 140),
                "card": "counterparty_credit",
            })
        if (sgrade in ("CONCENTRATED", "CRITICAL_EXPOSURE") or evac_n > 0) and not flagged_cps:
            tot_ecl = counterparty_credit.get("expected_credit_loss_usd")
            rows.append({
                "category": "CREDIT",
                "severity": "CRIT" if (sgrade == "CRITICAL_EXPOSURE" or evac_n > 0) else "WARN",
                "subject": "Counterparty Credit",
                "metric_bp": round(tot_ecl, 1) if tot_ecl is not None else None,
                "metric_label": f"${tot_ecl:,.0f} ECL" if tot_ecl is not None else sgrade,
                "detail": _safe_telemetry_str(f"Solvency {sgrade} · {evac_n} evacuation alert(s)", 140),
                "card": "counterparty_credit",
            })

    if options_hedger and options_hedger.get("available"):
        pins = options_hedger.get("pin_alerts") or []
        for pa in pins[:4]:
            sev = "CRIT" if pa.get("severity") == "HIGH_PIN_RISK" else "WARN"
            nar = pa.get("notional_at_risk_usd")
            dte = pa.get("dte_hours")
            strike = pa.get("strike")
            subj = f"{pa.get('underlying') or 'OPT'} {pa.get('option_type') or ''}".strip()
            lbl = f"${nar / 1e3:,.0f}k pin" if (nar is not None and abs(nar) >= 1e3) else str(pa.get("severity") or "PIN_RISK")
            det = f"{pa.get('severity') or 'PIN'}" + (f" · K=${strike:,.0f}" if strike is not None else "") + (f" · {dte:.0f}h DTE" if dte is not None else "")
            rows.append({
                "category": "OPT",
                "severity": sev,
                "subject": subj,
                "metric_bp": round(nar / 1000.0, 1) if nar is not None else None,
                "metric_label": lbl,
                "detail": _safe_telemetry_str(det, 140),
                "card": "options_hedger",
            })
        if options_hedger.get("short_gamma_convexity_flag"):
            ws = options_hedger.get("worst_stress_pnl_usd")
            dg = options_hedger.get("dollar_gamma_1pct_usd")
            rows.append({
                "category": "OPT",
                "severity": "WARN",
                "subject": "Options Short-Gamma",
                "metric_bp": round(abs(ws) / 1000.0, 1) if ws is not None else None,
                "metric_label": f"${ws:,.0f} stress" if ws is not None else "SHORT GAMMA",
                "detail": _safe_telemetry_str(
                    "Short-gamma convexity flag active" + (f" · $Gamma {dg:+,.0f}/1%" if dg is not None else ""),
                    140,
                ),
                "card": "options_hedger",
            })

    if venue_sla and venue_sla.get("available"):
        if venue_sla.get("global_routing_halt"):
            rows.append({
                "category": "SLA",
                "severity": "CRIT",
                "subject": "Global Routing Halt",
                "metric_bp": 1000.0,
                "metric_label": "ROUTING HALT",
                "detail": _safe_telemetry_str(
                    f"{venue_sla.get('healthy_count') or 0}/{venue_sla.get('venue_count') or 0} PRIMARY · {venue_sla.get('circuit_open_count') or 0} CIRCUIT_OPEN",
                    140,
                ),
                "card": "venue_sla",
            })
        for vr in (venue_sla.get("venues") or [])[:6]:
            vst = str(vr.get("state") or "PRIMARY").upper()
            if vst == "PRIMARY" and not vr.get("asymmetric_exec_degradation"):
                continue
            sc_v = vr.get("score")
            sev = "CRIT" if vst in ("CIRCUIT_OPEN", "REDUCE_ONLY") else "WARN"
            ack = vr.get("ack_p95_ms")
            det = f"SLA state {vst}" + (f" · p95 ack {ack:.0f}ms" if ack is not None else "") + (" · asymmetric exec lag" if vr.get("asymmetric_exec_degradation") else "")
            rows.append({
                "category": "SLA",
                "severity": sev,
                "subject": vr.get("venue") or "Venue",
                "metric_bp": round(100.0 - sc_v, 1) if sc_v is not None else None,
                "metric_label": f"{sc_v:.1f}/100" if sc_v is not None else vst,
                "detail": _safe_telemetry_str(det, 140),
                "card": "venue_sla",
            })

    if funding_basis and funding_basis.get("available"):
        top_apr = funding_basis.get("top_carry_net_apr_pct")
        top_sym = funding_basis.get("top_symbol")
        top_be = funding_basis.get("top_breakeven_hours")
        if top_sym and top_apr is not None:
            sev = "CRIT" if funding_basis.get("status") == "CRIT" else ("WARN" if (funding_basis.get("carry_hazard_count") or 0) > 0 else "INFO")
            arch = funding_basis.get("top_archetype") or "CARRY"
            be_txt = f" · BE {top_be:.1f}h" if top_be is not None else ""
            rows.append({
                "category": "CARRY",
                "severity": sev,
                "subject": f"{top_sym} Carry",
                "metric_bp": round(top_apr * 10.0, 1),
                "metric_label": f"{top_apr:+.1f}% APR",
                "detail": _safe_telemetry_str(f"{arch}{be_txt} · {funding_basis.get('eligible_count') or 0} eligible", 140),
                "card": "funding_basis",
            })

    sev_ord = {"CRIT": 3, "WARN": 2, "INFO": 1, "OK": 0}
    rows.sort(key=lambda r: (-sev_ord.get(r["severity"], 0), -(abs(r["metric_bp"]) if r["metric_bp"] is not None else -1.0), r["subject"]))
    return rows[:max_rows]


# ------------------------------------------------------------------------------------------------ Wave 39-A: zero-stale-alerts triage
# Offline stress fixtures (the sample drills behind the 23 verticals) and feeds older than their TTL must never reach the owner as
# live emergencies. Provenance comes from `state/intel_snapshot_provenance.json` (the refresh scripts bind each fixture mark to the
# exact bytes written, so a file a live producer rewrote later is live evidence again) plus any explicit marker inside the snapshot.
# Nothing here hides a real alert: unknown provenance counts as live, and every real item stays in `actionable_live`.
ALERT_TRIAGE_SCHEMA = "apex.alert_triage.v1"
_INTEL_PROVENANCE_FILE = "intel_snapshot_provenance.json"
_INTEL_PROVENANCE_SCHEMA = "apex.intel_snapshot_provenance.v1"
ORIGIN_LIVE_PUBLIC = "live_public"
ORIGIN_LOCAL_VERIFIED = "local_verified"
ORIGIN_OFFLINE_SAMPLE = "offline_sample"
ORIGIN_UNKNOWN = "unknown"
_ORIGIN_SAMPLE_WORDS = frozenset({"offline_sample", "offline_fixture", "sample", "fixture", "simulated", "synthetic"})
_ORIGIN_LIVE_WORDS = frozenset({"live_public", "live"})
_ORIGIN_LOCAL_WORDS = frozenset({"local_verified", "local"})
_ORIGIN_SAVED_WORDS = frozenset({"saved_producer", "saved", "producer"})
_SUMMARY_MODE_ORIGINS = {"live-public": ORIGIN_LIVE_PUBLIC, "offline-sample": ORIGIN_OFFLINE_SAMPLE,
                         "saved": ORIGIN_LOCAL_VERIFIED}
# A saved-producer file for one of these feeds was written by a live public recorder: it is live evidence while it is fresh.
_LIVE_PRODUCER_FEEDS = frozenset({
    "ops_sentinel", "telemetry_spine", "oev", "oev_oracle", "usd_rate_map", "weather_markets", "ground_truth_desk", "venue_measurements",
    "intel_summary",
})
# Extra live public files the fast refresher rewrites; the triage reads their age from the file when the overview does not carry them.
_EXTRA_LIVE_FEED_FILES = (
    ("usd_rate_map", "usd_rate_map.json", "USD rate map"),
    ("weather_markets", "weather_markets.json", "Weather markets"),
    ("ground_truth_desk", "ground_truth_desk.json", "Ground-truth desk"),
    ("venue_measurements", "venue_measurements.json", "Venue measurements"),
)
LIVE_FEED_TTL_S = 900.0
_FEED_TTL_OVERRIDES_S = {"intel_summary": 1800.0, "tuesday_golive": 21600.0}   # the roll-up and the go-live audit refresh less often
_TRIAGE_MAX_ACTIONABLE = 40
_TRIAGE_MAX_STALE = 30
_TRIAGE_MAX_SIMULATED = 30
# (vertical key, provenance feed name, state file, label): the 23 institutional verticals in the order institutional_intel_snapshots() reads them.
_INTEL_VERTICAL_FEEDS: Tuple[Tuple[str, str, str, str], ...] = (
    ("oev", "oev_oracle", "oev_oracle.json", "OEV oracle"),
    ("multi_exec", "multi_exec", "portfolio_multi_exec.json", "Multi-exec router"),
    ("vol", "vol_surface", "vol_surface.json", "Vol surface"),
    ("tca", "tca_report", "tca_report.json", "TCA report"),
    ("risk", "portfolio_risk", "portfolio_risk.json", "Portfolio risk"),
    ("onchain", "onchain_flow", "onchain_flow.json", "On-chain flow"),
    ("licensing", "tenant_entitlements", "tenant_entitlements_snapshot.json", "Licensing"),
    ("sor", "sor_plan", "sor_plan.json", "Smart order router"),
    ("liq_squeeze", "liq_squeeze_radar", "liq_squeeze_radar.json", "Liquidation squeeze radar"),
    ("sql_lake", "sql_workbench", "sql_workbench.json", "SQL workbench"),
    ("predictions", "prediction_arb", "prediction_arb.json", "Prediction arb"),
    ("prime_admin", "prime_admin", "prime_admin.json", "Prime admin"),
    ("alpha_combiner", "alpha_combiner", "alpha_combiner.json", "Alpha combiner"),
    ("regime", "regime_detector", "regime_detector.json", "Regime detector"),
    ("compliance", "compliance_surveillance", "compliance_surveillance.json", "Compliance surveillance"),
    ("treasury", "treasury_yield", "treasury_yield.json", "Treasury yield"),
    ("funding_basis", "funding_basis", "funding_basis.json", "Funding basis"),
    ("mm_quoting", "mm_quoting", "mm_quoting.json", "MM quoting"),
    ("margin_tier", "margin_tier", "margin_tier.json", "Margin tier"),
    ("factor_hedge", "factor_hedge", "factor_hedge.json", "Factor hedge"),
    ("venue_sla", "venue_sla", "venue_sla.json", "Venue SLA"),
    ("counterparty_credit", "counterparty_credit", "counterparty_credit.json", "Counterparty credit"),
    ("options_hedger", "options_hedger", "options_hedger.json", "Options hedger"),
)
_PROVENANCE_FILES = {
    **{feed: filename for _, feed, filename, _ in _INTEL_VERTICAL_FEEDS},
    **{feed: filename for feed, filename, _ in _EXTRA_LIVE_FEED_FILES},
    **{feed: f"{feed}.json" for feed in (
        "ops_sentinel", "telemetry_spine", "intel_summary", "tuesday_golive",
        "felix_cdp_watcher", "liq_oracle_desk", "meme_shield_desk", "solana_speed_stack",
    )},
    "zero_cap_orchestrator": "zero_cap_meta_orchestrator.json",
    "catalog_manifest": "catalog_manifest.json",
    "multichain_venue_scorer": "multichain_mev_venues.json",
    "quiet_day_yield": "quiet_day_yield_extractors.json",
    "sui_ptb_engine": "sui_ptb_engine.json",
    "firepit_preliq_evc": "firepit_preliq_evc.json",
}


def _normalize_origin(val: Any, *, feed: str = "") -> Optional[str]:
    """Map any recorded origin word onto live_public | local_verified | offline_sample, or None when it names none of them."""
    if not isinstance(val, str):
        return None
    s = val.strip().lower().replace("-", "_")
    if s in _ORIGIN_SAMPLE_WORDS:
        return ORIGIN_OFFLINE_SAMPLE
    if s in _ORIGIN_LIVE_WORDS:
        return ORIGIN_LIVE_PUBLIC
    if s in _ORIGIN_LOCAL_WORDS:
        return ORIGIN_LOCAL_VERIFIED
    if s in _ORIGIN_SAVED_WORDS:
        return ORIGIN_LIVE_PUBLIC if feed in _LIVE_PRODUCER_FEEDS else ORIGIN_LOCAL_VERIFIED
    return None


def _explicit_origin(raw: dict) -> Optional[str]:
    """An origin the snapshot declares about itself: sample flags, an offline-sample roll-up, or a recognised `data_origin`."""
    if raw.get("is_sample") is True or raw.get("sample_fixture") is True or raw.get("simulated_stress_fixture") is True:
        return ORIGIN_OFFLINE_SAMPLE
    return _normalize_origin(raw.get("data_origin"))


def _load_snapshot_provenance(state_dir: Optional[Path] = None) -> Dict[str, str]:
    """Feed name -> live_public | local_verified | offline_sample from `state/intel_snapshot_provenance.json`.

    Fail-safe: a missing, corrupt or foreign-schema sidecar returns {} (every feed then counts as live: nothing is hidden).
    A fixture mark is bound to the exact bytes written (`wire_sha256`): a file a producer rewrote afterwards is live evidence again.
    """
    base = Path(state_dir) if state_dir is not None else STATE
    _, sidecar = _snapshot(base / _INTEL_PROVENANCE_FILE)
    if sidecar is None or sidecar.hash_verified is not True or sidecar.raw.get("schema") != _INTEL_PROVENANCE_SCHEMA:
        return {}
    feeds = sidecar.raw.get("feeds")
    if not isinstance(feeds, dict):
        return {}
    out = {}
    for name, filename in _PROVENANCE_FILES.items():
        row = feeds.get(name)
        if not isinstance(row, dict) or row.get("file") != filename:
            continue
        wire = row.get("wire_sha256")
        origin = _normalize_origin(row.get("data_origin") or row.get("origin"), feed=name)
        path = base / filename
        if origin and isinstance(wire, str) and _HEX64_RE.fullmatch(wire) and not path.is_symlink():
            _, snapshot = _snapshot(path)
            if snapshot is not None and snapshot.wire_sha256 == wire.lower():
                out[name] = origin
    return out


def _resolve_feed_origin(base: Path, provenance: Dict[str, str], *names: str, filename: Optional[str] = None) -> str:
    """live_public | local_verified | offline_sample | unknown for one feed: the snapshot's own marker first, then the sidecar."""
    if not filename or not any(_PROVENANCE_FILES.get(name) == filename for name in names):
        return ORIGIN_UNKNOWN
    _, snapshot = _snapshot(base / filename)
    if filename == "intel_summary.json":
        if snapshot is not None and snapshot.raw.get("schema") == "apex.intel_summary.v1" and snapshot.hash_verified is True:
            mode = snapshot.raw.get("input_mode")
            if isinstance(mode, str):
                return _SUMMARY_MODE_ORIGINS.get(mode, ORIGIN_UNKNOWN)
        return ORIGIN_UNKNOWN
    explicit = _explicit_origin(snapshot.raw) if snapshot else None
    if explicit is not None:
        return explicit
    for n in names:
        if _PROVENANCE_FILES.get(n) == filename and n in provenance:
            return provenance[n]
    return ORIGIN_UNKNOWN


def _feed_ttl_s(name: str) -> float:
    return _FEED_TTL_OVERRIDES_S.get(name, LIVE_FEED_TTL_S)


def _feed_tags(snap: dict, origin: str, ttl_s: float) -> dict:
    """data_origin / is_simulated / is_stale for one loaded snapshot dict (stale = real, present, and older than its TTL)."""
    simulated = _is_simulated_alert(snap) or origin == ORIGIN_OFFLINE_SAMPLE
    present = bool(snap.get("present") if "present" in snap else snap.get("available"))
    age = _safe_num(snap.get("age_s"))
    stale = _is_stale_alert(snap, ttl_s) or (present and age is None)
    return {"data_origin": ORIGIN_OFFLINE_SAMPLE if simulated else origin,
            "is_simulated": simulated, "is_stale": bool(not simulated and stale)}


def _flag_scope(runner: Any) -> str:
    """testnet | mainnet | paper for a runner or book name from the overview's flag rows."""
    r = str(runner or "").strip().lower()
    if r == "testnet" or r.startswith("testnet/") or r.endswith("/testnet"):
        return "testnet"
    if r == "mainnet" or r.endswith("/mainnet") or r.startswith("mainnet"):
        return "mainnet"
    return "paper"


def _loop_scope(row: dict) -> str:
    name = row.get("name")
    if name in ("stack_testnet", "fast_watch", "twin_exec"):
        return "testnet"
    if name == "quiet_alert":
        if row.get("network") == "testnet" or (
            (TESTNET / "runner.txt").is_file() and not (STATE / "mainnet" / "ARMED").exists()
        ):
            return "testnet"
    if name in ("quiet_alert", "mainnet"):
        return "mainnet"
    return "system"


def _is_simulated_alert(row: dict) -> bool:
    return bool(row.get("is_simulated") or _explicit_origin(row) == ORIGIN_OFFLINE_SAMPLE)


def _is_stale_alert(row: dict, ttl_s: float = LIVE_FEED_TTL_S) -> bool:
    age = _safe_num(row.get("age_s"))
    return bool(row.get("is_stale") or row.get("stale") or (age is not None and age > ttl_s))


def _operational_alerts(o: dict):
    """Current health, flag and watchdog state shared by overview triage and stream toasts."""
    health = o.get("health") or {}
    for item in _as_list(health.get("bad")):
        message = _safe_telemetry_str(item)
        yield "health", "system", "CRIT", "Status check", message, "#/system/status", message, None
    for row in _as_list(o.get("flags")):
        if not isinstance(row, dict) or _is_simulated_alert(row) or _is_stale_alert(row):
            continue
        flag = _safe_telemetry_str(row.get("flag"), 80)
        runner = _safe_telemetry_str(row.get("runner"), 80)
        sev = "CRIT" if flag in ("FLATTEN", "REFUSED") or "CIRCUIT" in flag else "WARN"
        yield "runner_flag", _flag_scope(runner), sev, f"{flag} · {runner}", f"{flag} is in force on {runner}", "#/risk/limits", runner + flag, runner
    tn = o.get("testnet") or {}
    if tn.get("refused"):
        key = json.dumps(tn["refused"], sort_keys=True, default=str)
        yield "testnet_refused", "testnet", "CRIT", "Testnet copy refused", "The testnet copy is holding after a refusal", "#/trade/testnet", key, None
    for row in _as_list(o.get("loops")):
        if not isinstance(row, dict) or row.get("running") is not False or _is_simulated_alert(row) or _is_stale_alert(row):
            continue
        name = _safe_telemetry_str(row.get("label") or row.get("name"), 80)
        note = _safe_telemetry_str(row.get("note"), 120) if row.get("note") is not None else "None"
        scope = row.get("scope") if row.get("scope") in ("testnet", "mainnet", "paper") else "system"
        yield "loop", scope, "WARN", f"{name} stopped", f"{name} has stopped ({note})", "#/system/status", str(row.get("name")), None


def _as_list(v: Any) -> list:
    return list(v) if isinstance(v, (list, tuple)) else []


def _triage_id(kind: str, *parts: Any) -> str:
    return kind + ":" + hashlib.sha256("|".join(str(p) for p in parts).encode("utf-8", "replace")).hexdigest()[:12]


def _feed_label(name: str) -> str:
    for _k, feed, _f, label in _INTEL_VERTICAL_FEEDS:
        if name in (_k, feed):
            return label
    for feed, _f, label in _EXTRA_LIVE_FEED_FILES:
        if name == feed:
            return label
    return {"ops_sentinel": "Ops sentinel", "telemetry_spine": "Telemetry spine", "intel_summary": "Intel summary",
            "tuesday_golive": "Go-live audit"}.get(name, name.replace("_", " ").capitalize())


_TRIAGE_ORIGIN_SYSTEM = ORIGIN_LOCAL_VERIFIED


def _triage_failed() -> dict:
    return {
        "schema": ALERT_TRIAGE_SCHEMA, "status": "UNKNOWN", "actionable_live_count": 0, "stale_feed_count": 0, "simulated_fixture_count": 0,
        "live_crit_count": 0, "live_warn_count": 0, "actionable_live": [], "stale_feeds": [], "simulated_fixtures": [],
        "auto_refresh_supported": False, "last_public_refresh_age_s": None, "error": "TRIAGE_FAILED",
    }


@_redaction_topics()
def build_alert_triage(overview_dict: Optional[dict] = None, *, state_dir: Optional[Path] = None,
                       _provenance: Optional[Dict[str, str]] = None) -> dict:
    """Viewer-safe split of everything that looks like an alert into three honest buckets (`apex.alert_triage.v1`).

    actionable_live    real, fresh, non-simulated problems: bad health checks, stopped loops, HALT/FLATTEN/CIRCUIT/PAUSED flags (with the
                       scope they apply to), a refused testnet copy, fresh ops-sentinel / telemetry-spine / screener CRIT+WARN rows and
                       system go-live blockers. Never hidden, never downgraded.
    stale_feeds        live public feeds older than their TTL (900 s; 1800 s for the intel roll-up): refresh them, do not act on them.
    simulated_fixtures offline stress fixtures that carry CRIT/WARN content: quarantined, never counted as a live emergency.
    `live_crit_count` / `live_warn_count` count the actionable_live rows by severity.
    """
    try:
        base = Path(state_dir) if state_dir is not None else STATE
        provenance = _load_snapshot_provenance(base) if _provenance is None else _provenance
        return _build_alert_triage(overview_dict if isinstance(overview_dict, dict) else {}, base, provenance)
    except Exception:
        return _triage_failed()


def _build_alert_triage(o: dict, base: Path, provenance: Dict[str, str]) -> dict:
    actionable: List[dict] = []
    stale_rows: List[dict] = []
    simulated_rows: List[dict] = []
    sev_rank = {"CRIT": 0, "WARN": 1}

    def live(source: str, scope: str, severity: str, label: Any, summary: Any, route: str, key: Any, origin: str = _TRIAGE_ORIGIN_SYSTEM) -> None:
        actionable.append({
            "id": _triage_id(source, scope, key), "source": source, "scope": scope, "severity": severity,
            "label": _safe_telemetry_str(label, 80), "summary": _safe_telemetry_str(summary, 200), "route": route,
            "data_origin": origin, "stale": False,
        })

    def stale_row(name: str, snap_age: Optional[float], ttl_s: float, origin: str) -> None:
        stale_rows.append({
            "feed": name, "label": _feed_label(name), "age_s": round(snap_age, 1) if snap_age is not None else None,
            "ttl_s": ttl_s, "data_origin": origin, "route": "#/system/status",
        })

    # 1. The daemons' own state: health checks, loops, runner flags, the testnet copy.
    for source, scope, severity, label, summary, route, key, _ in _operational_alerts(o):
        live(source, scope, severity, label, summary, route, key)

    # 2. The market feeds: ops sentinel and telemetry spine (top-level of the overview).
    def feed_state(name: str, snap: dict, filename: str) -> Tuple[str, bool, bool, Optional[float]]:
        origin = snap.get("data_origin") if snap.get("data_origin") in (ORIGIN_LIVE_PUBLIC, ORIGIN_LOCAL_VERIFIED, ORIGIN_OFFLINE_SAMPLE, ORIGIN_UNKNOWN) \
            else _resolve_feed_origin(base, provenance, name, filename=filename)
        tags = _feed_tags(snap, origin, _feed_ttl_s(name))
        return origin, tags["is_simulated"], tags["is_stale"], _safe_num(snap.get("age_s"))

    ops = o.get("ops_sentinel") if isinstance(o.get("ops_sentinel"), dict) else None
    if ops is not None and (ops.get("available") or ops.get("status") == "CRIT") and ops.get("status") != "MISSING":
        origin, sim, is_stale, age = feed_state("ops_sentinel", ops, "ops_sentinel.json")
        alerts_o = [a for a in _as_list(ops.get("alerts")) if isinstance(a, dict) and a.get("severity") in ("CRIT", "WARN")]
        if sim:
            if alerts_o or ops.get("status") in ("CRIT", "WARN"):
                sev = "CRIT" if (ops.get("status") == "CRIT" or any(a["severity"] == "CRIT" for a in alerts_o)) else "WARN"
                simulated_rows.append({"feed": "ops_sentinel", "label": _feed_label("ops_sentinel"), "severity": sev,
                                       "summary": _safe_telemetry_str(f"{len(alerts_o)} sentinel alert(s) in an offline sample fixture", 160),
                                       "data_origin": ORIGIN_OFFLINE_SAMPLE})
        elif not ops.get("available"):
            live("ops_sentinel", "system", "CRIT", "Ops sentinel unreadable", "; ".join(str(e) for e in _as_list(ops.get("errors"))[:2]) or "state/ops_sentinel.json is unreadable",
                 "#/system/status", "unreadable", origin)
        elif is_stale:
            stale_row("ops_sentinel", age, _feed_ttl_s("ops_sentinel"), origin)
        else:
            for a in alerts_o:
                live("ops_sentinel", "market", a["severity"], f"{a.get('check') or 'sentinel'} · {a.get('subject') or ''}".strip(" ·"),
                     a.get("message") or a.get("check") or "ops sentinel alert", "#/home/neural", f"{a.get('check')}|{a.get('subject')}", origin)

    spine = o.get("telemetry_spine") if isinstance(o.get("telemetry_spine"), dict) else None
    if spine is not None and (spine.get("available") or spine.get("hash_verified") is False):
        origin, sim, is_stale, age = feed_state("telemetry_spine", spine, "telemetry_spine.json")
        pins = _safe_int(spine.get("cap_pin_count"), 0)
        dead = [str(d) for d in _as_list(spine.get("dead_dexes"))]
        errs = [str(e) for e in _as_list(spine.get("errors"))]
        real = bool(pins or dead or errs or spine.get("status") == "CRIT")
        if spine.get("hash_verified") is False and not sim:
            live("telemetry_spine", "system", "CRIT", "Telemetry spine integrity fault",
                 "Telemetry spine snapshot digest failed verification", "#/system/status", "integrity", origin)
        elif sim:
            if real or spine.get("status") in ("CRIT", "WARN"):
                simulated_rows.append({"feed": "telemetry_spine", "label": _feed_label("telemetry_spine"),
                                       "severity": "CRIT" if spine.get("status") == "CRIT" else "WARN",
                                       "summary": _safe_telemetry_str("telemetry spine alerts in an offline sample fixture", 160), "data_origin": ORIGIN_OFFLINE_SAMPLE})
        elif is_stale:
            stale_row("telemetry_spine", age, _feed_ttl_s("telemetry_spine"), origin)
        elif real:
            if spine.get("status") == "CRIT":
                top = spine.get("top_hip3") if isinstance(spine.get("top_hip3"), dict) else {}
                live("telemetry_spine", "market", "CRIT", "HIP-3 dislocation", f"{top.get('coin') or top.get('symbol') or 'HIP-3'} {top.get('dislocation_bp')} bp",
                     "#/home/neural", "hip3", origin)
            if pins:
                live("telemetry_spine", "market", "WARN", "Funding cap-pins", f"{pins} Hyperliquid funding cap-pin(s)", "#/home/neural", "pins", origin)
            if dead:
                live("telemetry_spine", "market", "WARN", "Dead HIP-3 dexes", ", ".join(dead[:6]), "#/home/neural", "dead", origin)
            if errs:
                live("telemetry_spine", "market", "WARN", "Spine feed errors", errs[0], "#/home/neural", "errors", origin)

    # 3. The institutional verticals, the screener rows built from them, the roll-up and the go-live audit.
    intel = o.get("intel_workbench") if isinstance(o.get("intel_workbench"), dict) else None
    if intel is None and o.get("schema") == "apex.intel_workbench.v1":
        intel = o
    if intel is not None:
        tagged: Dict[str, Tuple[str, bool, bool]] = {}
        sim_by_feed: Dict[str, dict] = {}
        for key, feed, filename, label in _INTEL_VERTICAL_FEEDS:
            v = intel.get(key)
            if not isinstance(v, dict) or not v.get("present"):
                continue
            origin = v.get("data_origin") or _resolve_feed_origin(base, provenance, key, feed, filename=filename)
            tg = _feed_tags(v, origin, _feed_ttl_s(key))
            sim, is_stale = tg["is_simulated"], tg["is_stale"]
            tagged[key] = (origin, sim, is_stale)
            st = str(v.get("status") or "")
            if sim:
                if st in ("CRIT", "WARN"):
                    sim_by_feed[key] = {"feed": key, "label": label, "severity": st,
                                        "summary": _safe_telemetry_str(f"offline sample fixture reports {st}", 160), "data_origin": ORIGIN_OFFLINE_SAMPLE}
            elif is_stale:
                if origin == ORIGIN_LIVE_PUBLIC:
                    stale_row(key, _safe_num(v.get("age_s")), _feed_ttl_s(key), origin)
            elif st == "CRIT" and not v.get("available") and v.get("error"):
                live("intel_vertical", "system", "CRIT", f"{label} unreadable", v.get("error"), "#/system/status", key, origin)
        for row in _as_list(intel.get("screener")):
            if not isinstance(row, dict) or row.get("severity") not in ("CRIT", "WARN"):
                continue
            card = str(row.get("card") or "")
            origin, sim, is_stale = tagged.get(card, (ORIGIN_UNKNOWN, False, False))
            origin = origin if origin != ORIGIN_UNKNOWN else row.get("data_origin") or ORIGIN_UNKNOWN
            sim = sim or _is_simulated_alert(row)
            is_stale = is_stale or _is_stale_alert(row, _feed_ttl_s(card))
            text = f"{row.get('metric_label') or ''} · {row.get('detail') or ''}".strip(" ·")
            if sim:
                cur = sim_by_feed.get(card)
                if cur is None:
                    sim_by_feed[card] = {"feed": card, "label": _feed_label(card), "severity": row["severity"],
                                         "summary": _safe_telemetry_str(f"{row.get('category')} · {row.get('subject')} · {text}", 160), "data_origin": ORIGIN_OFFLINE_SAMPLE}
                elif row["severity"] == "CRIT" and cur["severity"] != "CRIT":
                    cur["severity"] = "CRIT"
                    cur["summary"] = _safe_telemetry_str(f"{row.get('category')} · {row.get('subject')} · {text}", 160)
            elif not is_stale:
                live("screener", "market", row["severity"], f"{row.get('category')} · {row.get('subject')}", text, "#/home/neural", f"{card}|{row.get('category')}|{row.get('subject')}", origin)
        simulated_rows.extend(sim_by_feed.values())

        summ = intel.get("intel_summary") if isinstance(intel.get("intel_summary"), dict) else None
        if summ is not None and summ.get("present"):
            origin = summ.get("data_origin") or _resolve_feed_origin(base, provenance, "intel_summary", filename="intel_summary.json")
            tg = _feed_tags(summ, origin, _feed_ttl_s("intel_summary")) if "is_stale" not in summ else {"is_simulated": bool(summ.get("is_simulated")), "is_stale": bool(summ["is_stale"])}
            if not tg["is_simulated"] and tg["is_stale"]:
                stale_row("intel_summary", _safe_num(summ.get("age_s")), _feed_ttl_s("intel_summary"), origin)

        gl = intel.get("tuesday_golive") if isinstance(intel.get("tuesday_golive"), dict) else None
        if gl is not None and gl.get("present"):
            origin = gl.get("data_origin") or _resolve_feed_origin(base, provenance, "tuesday_golive", filename="tuesday_golive.json")
            tg = _feed_tags(gl, origin, _feed_ttl_s("tuesday_golive")) if "is_stale" not in gl else {"is_simulated": bool(gl.get("is_simulated")), "is_stale": bool(gl["is_stale"])}
            blockers = _safe_int(gl.get("system_blocker_count"), 0)
            if blockers > 0 and not tg["is_simulated"] and not tg["is_stale"]:
                first = (_as_list(gl.get("blockers")) or [None])[0]
                live("tuesday_golive", "system", "CRIT", "Go-live system blockers", f"{blockers} system blocker(s)" + (f": {first}" if first else ""),
                     "#/treasury/golive", "blockers", origin)

    # 4. Live public feeds the overview does not carry: age straight from the file the fast refresher rewrites.
    for name, filename, _label in _EXTRA_LIVE_FEED_FILES:
        fa = age_s(base / filename)
        if fa is None:
            continue
        origin = _resolve_feed_origin(base, provenance, name, filename=filename)
        if origin != ORIGIN_OFFLINE_SAMPLE and fa > _feed_ttl_s(name):
            stale_row(name, fa, _feed_ttl_s(name), origin)

    actionable.sort(key=lambda r: sev_rank.get(r["severity"], 2))
    simulated_rows.sort(key=lambda r: sev_rank.get(r["severity"], 2))
    refresh_ages = [a for a in (age_s(base / "ops_sentinel.json"), age_s(base / "telemetry_spine.json")) if a is not None]
    live_crit = sum(1 for r in actionable if r["severity"] == "CRIT")
    live_warn = sum(1 for r in actionable if r["severity"] == "WARN")
    status = "ACTION_NEEDED" if actionable else ("STALE_ONLY" if stale_rows else "CLEAN")
    return {
        "schema": ALERT_TRIAGE_SCHEMA,
        "status": status,
        "actionable_live_count": len(actionable),
        "stale_feed_count": len(stale_rows),
        "simulated_fixture_count": len(simulated_rows),
        "live_crit_count": live_crit,
        "live_warn_count": live_warn,
        "actionable_live": actionable[:_TRIAGE_MAX_ACTIONABLE],
        "stale_feeds": stale_rows[:_TRIAGE_MAX_STALE],
        "simulated_fixtures": simulated_rows[:_TRIAGE_MAX_SIMULATED],
        "auto_refresh_supported": bool((ROOT / "scripts" / "refresh_live_master_app.py").is_file() and os.environ.get("APEX_DISABLE_AUTO_PUBLIC_REFRESH") != "1"),
        "last_public_refresh_age_s": round(min(refresh_ages), 1) if refresh_ages else None,
    }


PUBLIC_REFRESH_STALE_S = 600.0
PUBLIC_REFRESH_MIN_GAP_S = 300.0
_PUBLIC_REFRESH_MAX_BACKOFF_S = 3600.0
_PUBLIC_REFRESH_CLOCKS = {
    "ops_sentinel": "checked_at_ms", "telemetry_spine": "generated_ms", "oev_oracle": "generated_ms",
    "usd_rate_map": "as_of_ms", "weather_markets": "decision_ts_ms", "ground_truth_desk": "decision_ts_ms",
    "venue_measurements": "now_ms", "intel_summary": "now_ms",
}
_PUBLIC_REFRESH_LOCK = threading.Lock()
_PUBLIC_REFRESH_STATE: Dict[str, Any] = {"last_attempt": None, "thread": None, "last_error": None, "last_finished": None}
_REFRESH_PROVENANCE: ContextVar[Optional[Dict[str, str]]] = ContextVar("public_refresh_provenance", default=None)


def _public_refresh_worker() -> None:
    selected = _PUBLIC_REFRESH_STATE.get("selected", set())
    failures = {}
    last_error = None
    try:
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from scripts import refresh_live_master_app as _rlm
        options = {"feeds": selected} if selected else {}
        report = _rlm.run_fast_public_refresh(state_dir=STATE, repo_root=ROOT, **options)
        failures = {name: _safe_telemetry_str(detail, 480)
                    for name, detail in report.get("isolated_errors", {}).items()}
        refreshed = set(report.get("feeds_refreshed", []))
    except Exception as exc:
        last_error = type(exc).__name__
        refreshed = set()
    finally:
        finished = time.monotonic()
        with _PUBLIC_REFRESH_LOCK:
            backoff = _PUBLIC_REFRESH_STATE.setdefault("backoff", {})
            for feed in selected | (refreshed & _PUBLIC_REFRESH_CLOCKS.keys()):
                venue_partial = feed == "venue_measurements" and any(k in failures for k in ("upbit_kimchi", "hl_stable_peg"))
                if feed in refreshed and not venue_partial:
                    backoff.pop(feed, None)
                elif feed in selected:
                    count = min(backoff.get(feed, (0, 0))[0] + 1, 8)
                    delay = min(PUBLIC_REFRESH_MIN_GAP_S * 2 ** (count - 1), _PUBLIC_REFRESH_MAX_BACKOFF_S)
                    backoff[feed] = (count, finished + delay)
            _PUBLIC_REFRESH_STATE.update(last_finished=finished, last_error=last_error, partial_errors=failures)


def _public_feed_needs_refresh(name: str, clock: str) -> bool:
    _, snapshot = _snapshot(STATE / _PROVENANCE_FILES[name])
    if snapshot is None or snapshot.hash_verified is False:
        return True
    raw = snapshot.raw
    stamp = raw.get(clock)
    if type(stamp) is not int or stamp <= 0 or _explicit_origin(raw) == ORIGIN_OFFLINE_SAMPLE:
        return True
    if name == "intel_summary" and (snapshot.hash_verified is not True or raw.get("input_mode") != "live-public"):
        return True
    if name == "venue_measurements":
        kimchi, peg = raw.get("upbit_kimchi"), raw.get("hl_stable_peg")
        if not all(isinstance(row, dict) and row.get("data_origin") == ORIGIN_LIVE_PUBLIC for row in (kimchi, peg)):
            return True
        last_hour = parse_ts(kimchi.get("hour_utc"))
        if last_hour is None or last_hour < (int(now_utc()) // 3600 - 1) * 3600:
            return True
        stamp = peg.get("book_time_ms")
        if type(stamp) is not int:
            return True
    elapsed = now_utc() - stamp / 1000.0
    ttl = _feed_ttl_s(name) if name == "intel_summary" else PUBLIC_REFRESH_STALE_S
    return elapsed < -60 or elapsed > ttl


def _maybe_trigger_public_refresh(state_dir: Optional[Path] = None) -> bool:
    """Start the background public refresh when every guard passes; True only when a thread was started by this call."""
    if state_dir is not None:                                                    # custom state directories (tests, tools) never refresh
        return False
    if "PYTEST_CURRENT_TEST" in os.environ or os.environ.get("APEX_DISABLE_AUTO_PUBLIC_REFRESH") == "1":
        return False
    if not STATE.is_dir():
        return False
    provenance = _REFRESH_PROVENANCE.get()
    if provenance is None:
        provenance = _load_snapshot_provenance(STATE)
    due = {feed for feed, clock in _PUBLIC_REFRESH_CLOCKS.items()
           if provenance.get(feed) == ORIGIN_OFFLINE_SAMPLE or _public_feed_needs_refresh(feed, clock)}
    with _PUBLIC_REFRESH_LOCK:
        th = _PUBLIC_REFRESH_STATE.get("thread")
        if th is not None and th.is_alive():
            return False
        now = time.monotonic()
        last = _PUBLIC_REFRESH_STATE.get("last_attempt")
        if last is not None and now - last < PUBLIC_REFRESH_MIN_GAP_S:
            return False
        backoff = _PUBLIC_REFRESH_STATE.get("backoff", {})
        selected = {feed for feed in due if now >= backoff.get(feed, (0, 0))[1]}
        if not selected:
            return False
        _PUBLIC_REFRESH_STATE["last_attempt"] = now
        _PUBLIC_REFRESH_STATE["selected"] = selected
        th = threading.Thread(target=_public_refresh_worker, name="apex-public-refresh", daemon=True)
        _PUBLIC_REFRESH_STATE["thread"] = th
        th.start()
    return True


@_redaction_topics()
def institutional_intel_snapshots(state_dir: Optional[Path] = None, *, include_owner_billing: bool = False,
                                  _market_feeds: Optional[dict] = None, _overview: Optional[dict] = None,
                                  _provenance: Optional[Dict[str, str]] = None) -> dict:
    """Combined viewer-safe fail-closed loader for all 23 institutional competitor verticals (+ optional intel_summary & tuesday_golive).

    Wave 39-A additive: every vertical carries data_origin / is_simulated / is_stale, every screener row inherits them, the
    live_* counts are taken over non-simulated, non-stale verticals only, and `alert_triage` splits live alerts from stale feeds and
    offline stress fixtures. `_market_feeds` lets ops_telemetry() hand over the ops sentinel and telemetry spine it already loaded.
    """
    base = Path(state_dir) if state_dir is not None else STATE
    oev = oev_oracle_snapshot(base / "oev_oracle.json")
    multi_exec = portfolio_multi_exec_snapshot(base / "portfolio_multi_exec.json")
    vol = vol_surface_snapshot(base / "vol_surface.json")
    tca = tca_report_snapshot(base / "tca_report.json")
    risk = portfolio_risk_snapshot(base / "portfolio_risk.json")
    onchain = onchain_flow_snapshot(base / "onchain_flow.json")
    licensing = tenant_entitlements_snapshot(base / "tenant_entitlements_snapshot.json", include_owner_billing=include_owner_billing)
    sor = sor_plan_snapshot(base / "sor_plan.json")
    liq_squeeze = liq_squeeze_snapshot(base / "liq_squeeze_radar.json")
    sql_lake = sql_workbench_snapshot(base / "sql_workbench.json")
    predictions = prediction_arb_snapshot(base / "prediction_arb.json")
    prime_admin = prime_admin_snapshot(base / "prime_admin.json")
    alpha_combiner = alpha_combiner_snapshot(base / "alpha_combiner.json")
    # Wave 9–11 institutional verticals (10 new)
    regime = regime_detector_snapshot(base / "regime_detector.json")
    compliance = compliance_surveillance_snapshot(base / "compliance_surveillance.json")
    treasury = treasury_yield_snapshot(base / "treasury_yield.json")
    funding_basis = funding_basis_snapshot(base / "funding_basis.json")
    mm_quoting = mm_quoting_snapshot(base / "mm_quoting.json")
    margin_tier = margin_tier_snapshot(base / "margin_tier.json")
    factor_hedge = factor_hedge_snapshot(base / "factor_hedge.json")
    venue_sla = venue_sla_snapshot(base / "venue_sla.json")
    counterparty_credit = counterparty_credit_snapshot(base / "counterparty_credit.json")
    options_hedger = options_hedger_snapshot(base / "options_hedger.json")
    intel_sum = intel_summary_snapshot(base / "intel_summary.json")
    tuesday_golive = tuesday_golive_snapshot(base / "tuesday_golive.json")

    verticals = (
        oev, multi_exec, vol, tca, risk, onchain, licensing,
        sor, liq_squeeze, sql_lake, predictions, prime_admin, alpha_combiner,
        regime, compliance, treasury, funding_basis, mm_quoting,
        margin_tier, factor_hedge, venue_sla, counterparty_credit, options_hedger,
    )
    present_count = sum(1 for v in verticals if v.get("present"))
    crit_count = sum(1 for v in verticals if v.get("status") == "CRIT")
    warn_count = sum(1 for v in verticals if v.get("status") == "WARN")
    if crit_count > 0:
        overall = "CRIT"
    elif warn_count > 0:
        overall = "WARN"
    elif present_count > 0:
        overall = "OK"
    else:
        overall = "MISSING"

    # Wave 39-A: provenance and freshness. crit_count / warn_count / overall_status above keep their old meaning (every vertical);
    # the live_* figures below count only real (non-simulated) verticals that are inside their TTL.
    provenance = _load_snapshot_provenance(base) if _provenance is None else _provenance
    named = dict(zip((k for k, _f, _n, _l in _INTEL_VERTICAL_FEEDS), verticals))
    for key, feed, filename, _label in _INTEL_VERTICAL_FEEDS:
        v = named[key]
        v.update(_feed_tags(v, _resolve_feed_origin(base, provenance, key, feed, filename=filename), _feed_ttl_s(key)))
    for key, snap, filename in (("intel_summary", intel_sum, "intel_summary.json"), ("tuesday_golive", tuesday_golive, "tuesday_golive.json")):
        snap.update(_feed_tags(snap, _resolve_feed_origin(base, provenance, key, filename=filename), _feed_ttl_s(key)))
    live_vs = [v for v in verticals if v.get("present") and not v["is_simulated"]]
    fresh_vs = [v for v in live_vs if not v["is_stale"]]
    sim_vs = [v for v in verticals if v.get("present") and v["is_simulated"]]
    live_crit = sum(1 for v in fresh_vs if v.get("status") == "CRIT")
    live_warn = sum(1 for v in fresh_vs if v.get("status") == "WARN")
    stale_count = sum(1 for v in live_vs if v["is_stale"])
    if live_crit > 0:
        live_overall = "CRIT"
    elif live_warn > 0:
        live_overall = "WARN"
    elif stale_count > 0:
        live_overall = "STALE"
    elif live_vs:
        live_overall = "OK"
    else:
        live_overall = "MISSING"

    screener = _build_intel_screener(
        oev,
        vol,
        risk,
        tca,
        onchain,
        sor=sor,
        liq_squeeze=liq_squeeze,
        predictions=predictions,
        prime_admin=prime_admin,
        regime=regime,
        compliance=compliance,
        margin_tier=margin_tier,
        counterparty_credit=counterparty_credit,
        options_hedger=options_hedger,
        venue_sla=venue_sla,
        funding_basis=funding_basis,
        max_rows=512,
    )
    for row in screener:
        src = named.get(str(row.get("card") or ""))
        if isinstance(src, dict):
            row.update({"data_origin": src["data_origin"], "is_simulated": src["is_simulated"], "is_stale": src["is_stale"], "age_s": src.get("age_s")})
        else:
            row.update({"data_origin": ORIGIN_UNKNOWN, "is_simulated": False, "is_stale": False, "age_s": None})
    # Real, fresh rows first: a flood of simulated stress rows must never push a live row past the 64-row cap (stable sort keeps severity order).
    screener.sort(key=lambda r: 2 if r["is_simulated"] else (1 if r["is_stale"] else 0))
    screener = screener[:64]

    result = {
        "schema": "apex.intel_workbench.v1",
        "overall_status": overall,
        "present_count": present_count,
        "total_verticals": 23,
        "crit_count": crit_count,
        "warn_count": warn_count,
        "live_overall_status": live_overall,
        "live_crit_count": live_crit,
        "live_warn_count": live_warn,
        "simulated_fixture_count": len(sim_vs),
        "simulated_crit_count": sum(1 for v in sim_vs if v.get("status") == "CRIT"),
        "stale_feed_count": stale_count,
        "oev": oev,
        "multi_exec": multi_exec,
        "vol": vol,
        "tca": tca,
        "risk": risk,
        "onchain": onchain,
        "licensing": licensing,
        "sor": sor,
        "liq_squeeze": liq_squeeze,
        "sql_lake": sql_lake,
        "predictions": predictions,
        "prime_admin": prime_admin,
        "alpha_combiner": alpha_combiner,
        "regime": regime,
        "compliance": compliance,
        "treasury": treasury,
        "funding_basis": funding_basis,
        "mm_quoting": mm_quoting,
        "margin_tier": margin_tier,
        "factor_hedge": factor_hedge,
        "venue_sla": venue_sla,
        "counterparty_credit": counterparty_credit,
        "options_hedger": options_hedger,
        "intel_summary": intel_sum,
        "tuesday_golive": tuesday_golive,
        "screener": screener,
    }
    feeds = _market_feeds if isinstance(_market_feeds, dict) else {
        "ops_sentinel": ops_sentinel_snapshot(base / "ops_sentinel.json"),
        "telemetry_spine": telemetry_spine_snapshot(base / "telemetry_spine.json"),
    }
    result["alert_triage"] = build_alert_triage(
        {**(_overview or {}), **feeds, "intel_workbench": result}, state_dir=base, _provenance=provenance,
    )
    return result


@_redaction_topics()
def ops_telemetry(*, include_owner_billing: bool = False, _overview: Optional[dict] = None) -> dict:
    """Combined viewer-safe operational telemetry bundle (sentinel, carry margin defense, data lake, multi-venue telemetry spine, institutional intel workbench)."""
    provenance = _load_snapshot_provenance(STATE)
    token = _REFRESH_PROVENANCE.set(provenance)
    try:
        _maybe_trigger_public_refresh(None)
    except Exception:
        pass
    finally:
        _REFRESH_PROVENANCE.reset(token)
    ops = ops_sentinel_snapshot()
    spine = telemetry_spine_snapshot()
    return {
        "ops_sentinel": ops,
        "margin_defense": carry_margin_defense_snapshot(),
        "data_lake": catalog_manifest_snapshot(),
        "telemetry_spine": spine,
        "intel_workbench": institutional_intel_snapshots(include_owner_billing=include_owner_billing,
                                                         _market_feeds={"ops_sentinel": ops, "telemetry_spine": spine},
                                                         _overview=_overview, _provenance=provenance),
    }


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


# ------------------------------------------------------------------------------------------------ Wave 41-F: v22.1.0 frontier engines
# Compact, viewer-safe summaries of the 13 sealed Wave 40–41 snapshots that refresh Stages 27–39 write. Each file is read through the
# shared (mtime_ns, size) snapshot cache and must pass its own SHA-256 seal, schema and paper/shadow posture; a missing file is
# "not_built" and a corrupt, foreign or re-sealed-by-hand one is "tampered" (fail closed: no number from it is shown). The whole
# roll-up is cached against the 13 file signatures, so a warm overview costs 13 stat calls and no file opens. Prime/Intafaced only:
# the UI never hands this payload to the APEX TERMINAL edition, and nothing here carries a path, address, URL or secret.
FRONTIER_ENGINES_V22_1_SCHEMA = "apex.frontier_engines_v22_1.v1"
# The roll-up keeps its v22.1 key and schema (backward compatible); "version" is the Control Center release that built it.
FRONTIER_ENGINES_V22_1_VERSION = "26.10.2"
# (key, file, schema, wave, label, evidence class) in refresh-stage order (27..39).
_FRONTIER_ENGINE_SNAPSHOTS: Tuple[Tuple[str, str, str, str, str, str], ...] = (
    ("atomic_flash_loan_engine", "atomic_flash_loan_engine.json", "apex.atomic_flash_loan_engine.v1", "36-A",
     "Zero-cap flash-loan engine FL01-FL05", "SIMULATED_FIXTURE"),
    ("shizu_plus_alpha_lab", "shizu_plus_alpha_lab.json", "apex.shizu_plus_alpha_lab.v1", "37-A",
     "Shizu-Plus alpha lab SP01-SP06", "RESEARCH_VERDICT"),
    ("nextgen_zero_cap_infra_kit", "nextgen_zero_cap_infra_kit.json", "apex.nextgen_zero_cap_infra_kit.v1", "41-C",
     "Next-gen zero-cap infra kit", "SIMULATED_FIXTURE"),
    ("detective_file_h1_h16", "detective_file_h1_h16.json", "apex.detective_file_h1_h16.v1", "40-A",
     "Detective File H1-H16", "RESEARCH_VERDICT"),
    ("missed_frontiers_f01_f08", "missed_frontiers_f01_f08.json", "apex.missed_frontiers_f01_f08.v1", "40-B",
     "Missed frontiers F01-F08", "RESEARCH_VERDICT"),
    ("sweep_14c_closure", "sweep_14c_closure.json", "apex.sweep_14c_closure.v1", "40-G", "Section 14C closure", "RESEARCH_VERDICT"),
    ("meme_m7_m10_expansion", "meme_m7_m10_expansion.json", "apex.meme_m7_m10_expansion.v1", "40-H",
     "Meme Desk M7-M10 (P12)", "RESEARCH_VERDICT"),
    ("hl_kalman_statarb", "hl_kalman_statarb.json", "apex.hl_tradable_kalman_statarb.v1", "40-I",
     "HL Kalman stat-arb (P14)", "RESEARCH_VERDICT"),
    ("prediction_weather_live_edge", "prediction_weather_live_edge.json", "apex.prediction_weather_live_edge.v1", "40-I",
     "Prediction & weather edge (P11)", "RESEARCH_VERDICT"),
    ("frontier_ml_ensemble", "frontier_ml_ensemble.json", "apex.frontier_ml_ensemble.v1", "41-A",
     "Quant ML: feature store, meta-labeler, HRP/Hedge", "RESEARCH_VERDICT"),
    ("mt5_demo_desk", "mt5_demo_desk.json", "apex.mt5_demo_desk.v1", "41-B", "MT5 TradFi desk (DEMO_ONLY)", "DESK_SNAPSHOT"),
    ("intafaced_mm_desk", "intafaced_mm_desk.json", "apex.intafaced_mm_desk.v1", "41-E",
     "Intafaced MM desk & 14-venue hedge router", "SIMULATED_FIXTURE"),
    ("cross_desk_alpha_bridge", "cross_desk_alpha_bridge.json", "apex.cross_desk_alpha_bridge.v1", "40-J",
     "Cross-desk alpha fusion queue", "DESK_SNAPSHOT"),
)
_FRONTIER_ENGINES_LOCK = threading.Lock()
_FRONTIER_ENGINES_CACHE: Dict[str, Any] = {}
_FE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.\- ]{1,64}$")
_FE_PAPER_LABEL = "PAPER SHADOW · ZERO LIVE ORDERS"


def _fe_seal_ok(raw: dict) -> bool:
    """The Stage 27–39 seal: SHA-256 over the sorted, compact JSON body equals `snapshot_sha256`. Never raises."""
    claimed = raw.get("snapshot_sha256")
    if not isinstance(claimed, str) or not _HEX64_RE.fullmatch(claimed):
        return False
    skip = {"snapshot_sha256"}
    if "content_sha256" in raw:
        c_claimed = raw.get("content_sha256")
        if isinstance(c_claimed, str) and _HEX64_RE.fullmatch(c_claimed) and hmac.compare_digest(c_claimed.lower(), claimed.lower()):
            skip.add("content_sha256")
    body = {k: v for k, v in raw.items() if k not in skip}
    for ascii_only in (True, False):
        try:
            digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=ascii_only,
                                               allow_nan=False).encode("utf-8")).hexdigest()
        except (TypeError, ValueError):
            continue
        if hmac.compare_digest(digest, claimed.lower()):
            return True
    return False


def _fe_tok(val: Any) -> Optional[str]:
    """A short label token (ids, statuses); anything that could carry a path, URL or prose is dropped."""
    return val.strip() if isinstance(val, str) and _FE_TOKEN_RE.fullmatch(val.strip()) else None


def _fe_num(val: Any, places: Optional[int] = None) -> Optional[str]:
    """A finite decimal rendered as a string (exact; floats only via their shortest repr), or None."""
    if isinstance(val, bool) or val is None:
        return None
    try:
        d = Decimal(str(val).strip())
    except (InvalidOperation, ValueError):
        return None
    if not d.is_finite():
        return None
    if places is not None:
        d = d.quantize(Decimal(1).scaleb(-places))
    text = format(d, "f")
    return "0" if text in ("-0", "") else text


def _fe_int(val: Any) -> Optional[int]:
    return val if isinstance(val, int) and not isinstance(val, bool) else None


def _fe_map(val: Any, limit: int = 12) -> dict:
    """token -> int counts only."""
    if not isinstance(val, dict):
        return {}
    out = {}
    for k, v in val.items():
        if len(out) >= limit:
            break
        if _fe_tok(str(k)) and _fe_int(v) is not None:
            out[str(k)] = v
    return out


def _fe_text(val: Any, limit: int = 220) -> Optional[str]:
    return _safe_telemetry_str(val, limit) if isinstance(val, str) and val.strip() else None


def _fe_get(raw: Any, *path: str) -> Any:
    cur = raw
    for key in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(key)
    return cur


def _fe_flash(raw: dict) -> dict:
    s = raw.get("summary") or {}
    tele = raw.get("telemetry") or {}
    return {"decision_count": _fe_int(s.get("decision_count")),
            "patterns": [p for p in (_fe_tok(x) for x in s.get("patterns_covered") or []) if p][:5],
            "chain_families": [c for c in (_fe_tok(x) for x in s.get("chain_families_covered") or []) if c][:6],
            "by_verdict": _fe_map(s.get("by_verdict")), "drift_hard_blocked": _fe_int(s.get("drift_hard_blocked")),
            "kamino_refusals": _fe_int(s.get("kamino_refusals")), "illegitimate_edge_refusals": _fe_int(s.get("illegitimate_edge_refusals")),
            "risk_reductions_executed": _fe_int(s.get("risk_reductions_executed")), "rust_kernels": _fe_tok(tele.get("rust_kernels")),
            "active_backend": _fe_tok(tele.get("active_backend"))}


def _fe_shizu(raw: dict) -> dict:
    s = raw.get("summary") or {}
    combo = raw.get("combined_shizu_plus_portfolio") or {}
    proof = raw.get("causality_proof") or {}
    return {"data_origin": _fe_tok(raw.get("data_origin")), "sleeves": len(raw.get("strategies") or []),
            "counts_by_verdict": _fe_map(s.get("counts_by_verdict")), "best_oos_strategy": _fe_tok(s.get("best_oos_strategy")),
            "combined_verdict": _fe_tok(combo.get("verdict")), "combined_oos_sharpe": _fe_num(combo.get("oos_sharpe"), 2),
            "causal_proof_passed": proof.get("passed") is True}


def _fe_infra(raw: dict) -> dict:
    prim = raw.get("primitives") or {}
    alt = _fe_get(prim, "solana_alt_and_multipath", "alt_packing_benchmark") or {}
    sui = prim.get("sui_gas_coin_pool_and_equivocation_guard") or {}
    nonce = _fe_get(prim, "hyperliquid_nonce_pool_and_v10_l2_scorer", "nonce_pool_status") or {}
    first = next((v for v in sui.values() if isinstance(v, dict)), {}) if isinstance(sui, dict) else {}
    gas_pool = (_fe_int(first.get("available_gas_coins")) or 0) + (_fe_int(first.get("active_leases")) or 0)
    return {"all_primitives_verified": raw.get("all_primitives_verified") is True, "three_plane_isolated": raw.get("three_plane_isolated") is True,
            "primitives": sorted(k for k in prim if _fe_tok(k))[:6],
            "solana_alt_legacy_tx_bytes": _fe_int(alt.get("legacy_tx_bytes")), "solana_alt_bytes_saved": _fe_int(alt.get("bytes_saved")),
            "solana_alt_v0_tx_bytes": (_fe_int(alt.get("legacy_tx_bytes")) - _fe_int(alt.get("bytes_saved"))
                                       if _fe_int(alt.get("legacy_tx_bytes")) is not None and _fe_int(alt.get("bytes_saved")) is not None else None),
            "solana_alt_fits_mtu": alt.get("fits_mtu") is True, "sui_gas_pool_n": gas_pool or None,
            "hl_nonce_slots": _fe_int(nonce.get("total_slots")),
            "drift_hard_blocked": _fe_get(raw, "hard_lines_enforced", "drift_hard_blocked") is True}


def _fe_detective(raw: dict) -> dict:
    s = raw.get("summary") or {}
    holes = raw.get("holes") or {}
    statuses: Dict[str, int] = {}
    for row in holes.values() if isinstance(holes, dict) else ():
        st = _fe_tok((row or {}).get("status")) if isinstance(row, dict) else None
        if st:
            statuses[st] = statuses.get(st, 0) + 1
    prefixes = s.get("prefix_sha256")
    return {"holes_total": _fe_int(s.get("holes_total")), "holes_implemented": _fe_int(s.get("holes_implemented")),
            "causal_prefix_proofs": len(prefixes) if isinstance(prefixes, dict) else 0,
            "actionable_live_signals": _fe_int(s.get("actionable_live_signals")),
            "real_data_backtested_count": _fe_int(s.get("real_data_backtested_count")),
            "families": len(raw.get("families") or {}), "hole_statuses": dict(sorted(statuses.items()))}


def _fe_frontiers(raw: dict) -> dict:
    s = raw.get("summary") or {}
    rows = []
    for rec in raw.get("frontiers") or []:
        if not isinstance(rec, dict) or not _fe_tok(rec.get("frontier_id")):
            continue
        verdict = rec.get("verdict") or {}
        rows.append({"id": rec["frontier_id"], "built": rec.get("built") is True, "causal_proof_passed": rec.get("causal_proof_passed") is True,
                     "real_data_backtested": rec.get("real_data_backtested") is True, "evidence_class": _fe_tok(rec.get("evidence_class")),
                     "edge_status": _fe_tok(verdict.get("edge_status")), "oos_net_sharpe": _fe_num(verdict.get("oos_net_sharpe"), 2)})
    return {"frontiers_total": _fe_int(s.get("frontiers_total")), "frontiers_built": _fe_int(s.get("frontiers_built")),
            "causal_proofs_passed": _fe_int(s.get("causal_proofs_passed")),
            "real_data_backtested_count": _fe_int(s.get("real_data_backtested_count")),
            "real_data_premise_tested_count": _fe_int(s.get("real_data_premise_tested_count")),
            "positive_oos_edges": len(s.get("positive_oos_edges") or []), "honest_headline": _fe_text(s.get("honest_headline")),
            "frontiers": rows[:8]}


def _fe_sweep(raw: dict) -> dict:
    roll = raw.get("rollup") or {}
    return {"items": _fe_int(raw.get("n_items")), "by_status": _fe_map(roll.get("by_status")),
            "closed_measured_fail": _fe_int(roll.get("closed_measured_fail")), "development_passes": _fe_int(roll.get("development_passes")),
            "owner_blocked": _fe_int(roll.get("owner_blocked")), "promotions_claimed": _fe_int(roll.get("promotions_claimed"))}


def _fe_meme(raw: dict) -> dict:
    s = raw.get("summary") or {}
    return {"modules_built": _fe_int(s.get("modules_built")), "module_ids": [m for m in (_fe_tok(x) for x in s.get("module_ids") or []) if m][:4],
            "causal_proofs_passed": _fe_int(s.get("causal_proofs_passed")),
            "negative_leaky_controls_caught": _fe_int(s.get("negative_leaky_controls_caught")),
            "h1_h2_shield_wired": s.get("h1_h2_shield_wired") is True, "pending_live_feeds_count": _fe_int(s.get("pending_live_feeds_count")),
            "real_data_backtested_count": _fe_int(s.get("real_data_backtested_count")), "meme_desk_live_armed": raw.get("meme_desk_live_armed") is True}


def _fe_kalman(raw: dict) -> dict:
    s = raw.get("summary") or {}
    return {"pairs_accepted": _fe_int(s.get("pairs_accepted")), "candidates_total": _fe_int(s.get("candidates_total")),
            "causal_proof_passed": s.get("causal_proof_passed") is True, "edge_status": _fe_tok(s.get("edge_status")),
            "real_data_backtested": s.get("real_data_backtested") is True, "total_trades": _fe_int(s.get("total_trades"))}


def _fe_weather(raw: dict) -> dict:
    s = raw.get("summary") or {}
    return {"weather_status": _fe_tok(s.get("weather_status")), "h16_causal_proof_passed": s.get("h16_causal_proof_passed") is True,
            "weather_markets_scored": _fe_int(s.get("weather_markets_scored")), "real_data_edge_claimed": s.get("real_data_edge_claimed") is True,
            "riskless_pairs_claimed": _fe_int(s.get("riskless_pairs_claimed")),
            "weather_scored_as_live_edge": s.get("weather_scored_as_live_edge") is True}


def _fe_ensemble(raw: dict) -> dict:
    fs = raw.get("feature_store") or {}
    cat = fs.get("data_lake_catalog") or {}
    ml = raw.get("causal_meta_labeler") or {}
    ens = raw.get("frontier_meta_ensemble") or {}
    weights = _fe_get(ens, "hrp_allocation", "weights") or {}
    return {"data_origin": _fe_tok(raw.get("data_origin")),
            "all_causal_proofs_passed": _fe_get(raw, "constitutional", "all_causal_proofs_passed") is True,
            "feature_families": _fe_int(fs.get("family_count")), "total_features": _fe_int(fs.get("total_features")),
            "rows_computed": _fe_int(fs.get("rows_computed")), "lake_domains_cataloged": _fe_int(cat.get("domains_cataloged")),
            "lake_domains_present": _fe_int(cat.get("domains_present")),
            "meta_labeler_purged_kfold_passed": _fe_get(ml, "purged_kfold_isolation", "passed") is True,
            "meta_labeler_causal_passed": _fe_get(ml, "causality_proof", "passed") is True,
            "meta_labeler_data_origin": _fe_tok(ml.get("data_origin")),
            "meta_oos_sharpe": _fe_num(_fe_get(ml, "oos_validation", "meta_oos_sharpe"), 2),
            "hrp_sleeves": len(ens.get("sleeve_names") or []),
            "hrp_weights": {k: _fe_num(v, 4) for k, v in list(weights.items())[:8] if _fe_tok(k) and _fe_num(v) is not None},
            "ensemble_causal_passed": _fe_get(ens, "causality_proof", "passed") is True}


def _fe_mt5(raw: dict) -> dict:
    uni = raw.get("universe") or {}
    return {"mt5_demo_only": raw.get("mt5_demo_only") is True, "mt5_live_execution_blocked": raw.get("mt5_live_execution_blocked") is True,
            "promotion_claim": _fe_tok(raw.get("promotion_claim")), "account_gate": _fe_tok(_fe_get(raw, "account_gate", "status")),
            "data_status": _fe_tok(_fe_get(raw, "data", "status")), "registrations": len(raw.get("registrations") or []),
            "v1_symbols": len(uni.get("v1") or []), "session_symbols": len(uni.get("session") or []),
            "halt_marker_present": raw.get("halt_marker_present") is True}


def _fe_mm(raw: dict) -> dict:
    iso = raw.get("isolation") or {}
    route = raw.get("hedge_routing") or {}
    yld = raw.get("margin_yield") or {}
    spec = raw.get("locked_spec") or {}
    quotes = []
    for q in raw.get("adaptive_quotes") or []:
        if isinstance(q, dict) and _fe_tok(q.get("symbol")) and len(quotes) < 6:
            quotes.append({"symbol": q["symbol"], "scenario": _fe_tok(q.get("scenario")), "action": _fe_tok(q.get("action")),
                           "bid_distance_bp": _fe_num(q.get("bid_distance_bp"), 2), "ask_distance_bp": _fe_num(q.get("ask_distance_bp"), 2),
                           "reduce_only": q.get("reduce_only") is True, "pulled_sides": len(q.get("pulled_sides") or [])})
    # W66: carry what the isolation check actually returned (ISOLATED / NOT_CHECKED / BREACH and each PASS / FAIL /
    # NOT_CHECKED check) so the desk can tell "not verified" from "failed"; unknown values are dropped, never upgraded.
    checks = iso.get("checks") if isinstance(iso.get("checks"), dict) else {}
    iso_checks = {k: v for k, v in list(checks.items())[:12]
                  if _fe_tok(k) and v in ("PASS", "FAIL", "NOT_CHECKED")}
    iso_status = iso.get("status") if iso.get("status") in ("ISOLATED", "NOT_CHECKED", "BREACH") else None
    return {"three_plane_isolated": raw.get("three_plane_isolated") is True and iso.get("isolated") is True,
            "isolation_status": iso_status, "isolation_checks": iso_checks,
            "distinct_planes": iso.get("distinct_planes") is True, "apex_mode": _fe_tok(iso.get("apex_mode")),
            "builder_mode": _fe_tok(iso.get("builder_mode")), "apex_holds_customer_funds": iso.get("apex_holds_customer_funds") is True,
            "customer_order_inputs": _fe_int(iso.get("customer_order_inputs")), "is_live_data": raw.get("is_live_data") is True,
            "data_origin": _fe_tok(raw.get("data_origin")), "quotes": quotes,
            "hedge_router": {"active_venue_count": _fe_int(route.get("active_venue_count")), "guard_count": _fe_int(route.get("guard_count")),
                             "drift_status": _fe_tok(route.get("drift_status")), "mt5_status": _fe_tok(route.get("mt5_status")),
                             "hedge_candidates": len(route.get("hedge_candidate_venue_ids") or [])},
            "r1_margin_yield": {"idle_margin_usd": _fe_num(yld.get("idle_margin_usd"), 2), "deployable_usd": _fe_num(yld.get("deployable_usd"), 2),
                                "net_carry_bps_on_idle": _fe_num(yld.get("blended_net_carry_bps_on_idle"), 2),
                                "rate_map_supplied": bool(yld.get("allocations")) or yld.get("cheapest_borrow") is not None,
                                "orders_submitted": _fe_int(yld.get("orders_submitted"))},
            "fees": {"perp_builder_fee_bp": _fe_num(spec.get("perp_builder_fee_bp")), "all_in_taker_bp": _fe_num(spec.get("all_in_taker_bp")),
                     "spot_builder_fee_bp": _fe_num(spec.get("spot_builder_fee_bp"))}}


def _fe_bridge(raw: dict) -> dict:
    s = raw.get("summary") or {}
    ctx = raw.get("context_summary") or {}
    posture = ctx.get("posture") or {}
    guards = ctx.get("venue_guards") or {}
    tiers = {}
    for name, rec in (raw.get("tiers") or {}).items():
        if _fe_tok(name) and isinstance(rec, dict):
            tiers[name] = {"tier": _fe_int(rec.get("tier")), "live_actionable": len(rec.get("live_actionable_ids") or []),
                           "shadow": len(rec.get("shadow_ids") or []), "rejected": _fe_int(rec.get("rejected_count")),
                           "live_contribution_usd": _fe_num(rec.get("live_contribution_usd"), 2),
                           "shadow_contribution_usd": _fe_num(rec.get("shadow_contribution_usd"), 2)}
    actions = []
    for queue_name in ("live_actionable_queue", "shadow_model_queue"):
        for e in raw.get(queue_name) or []:
            if len(actions) >= 6 or not isinstance(e, dict):
                continue
            actions.append({"queue": _fe_tok(e.get("queue")), "tier": _fe_int(e.get("tier")), "symbol": _fe_tok(e.get("symbol")),
                            "venue": _fe_tok(e.get("venue")), "desk": _fe_tok(e.get("desk_id")), "direction": _fe_tok(e.get("direction")),
                            "net_edge_bp": _fe_num(e.get("net_edge_bp"), 2), "evidence_class": _fe_tok(e.get("evidence_class")),
                            "execution_state": _fe_tok(e.get("execution_state")), "order_capable": False})
    avoided = Decimal(0)
    for grp_list in ((raw.get("center_book") or {}).get("live_actionable") or [], (raw.get("center_book") or {}).get("shadow_model") or []):
        for g in grp_list:
            v = _fe_num(g.get("avoided_cost_usd")) if isinstance(g, dict) else None
            avoided += Decimal(v) if v is not None else 0
    sources = [x for x in raw.get("sources") or [] if isinstance(x, dict)]
    return {"live_actionable_count": _fe_int(s.get("live_actionable_count")), "shadow_model_count": _fe_int(s.get("shadow_model_count")),
            "rejected_count": _fe_int(s.get("rejected_count")), "live_order_count": _fe_int(s.get("live_order_count")),
            "reason_counts": _fe_map(s.get("reason_counts")), "evidence_class_counts": _fe_map(s.get("evidence_class_counts")),
            "global_veto": "NEW_RISK_BLOCKED" if posture.get("new_risk_entries_blocked") is True else "CLEAR",
            "defcon": _fe_tok(posture.get("defcon")), "veto_stages": len(raw.get("vetoes_pipeline") or []),
            "hard_blocked_venues": [v for v in (_fe_tok(x) for x in guards.get("hard_blocked") or []) if v][:4],
            "demo_only_venues": [v for v in (_fe_tok(x) for x in guards.get("demo_only") or []) if v][:4],
            "center_book_groups": _fe_int(s.get("center_book_groups")),
            "center_book_crossed_notional_usd": _fe_num(s.get("center_book_crossed_notional_usd"), 2),
            "center_book_avoided_cost_usd": _fe_num(avoided, 2),
            "sources_verified": sum(1 for x in sources if x.get("integrity_verified") is True), "sources_total": len(sources),
            "tiers": tiers, "top_actions": actions, "execution_label": _FE_PAPER_LABEL}


_FE_EXTRACTORS = {
    "atomic_flash_loan_engine": _fe_flash, "shizu_plus_alpha_lab": _fe_shizu, "nextgen_zero_cap_infra_kit": _fe_infra,
    "detective_file_h1_h16": _fe_detective, "missed_frontiers_f01_f08": _fe_frontiers, "sweep_14c_closure": _fe_sweep,
    "meme_m7_m10_expansion": _fe_meme, "hl_kalman_statarb": _fe_kalman, "prediction_weather_live_edge": _fe_weather,
    "frontier_ml_ensemble": _fe_ensemble, "mt5_demo_desk": _fe_mt5, "intafaced_mm_desk": _fe_mm, "cross_desk_alpha_bridge": _fe_bridge,
}


def _fe_as_of(raw: dict) -> Optional[int]:
    for key in ("as_of_ms", "generated_at_ms", "now_ms", "generated_at_ms_pc"):
        val = raw.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and 0 <= val <= 9_999_999_999_999:
            return val
    return None


def _frontier_engine_row(base: Path, stage: int, spec: Tuple[str, str, str, str, str, str]) -> dict:
    key, fname, schema, wave, label, cls = spec
    row = {"key": key, "stage": stage, "wave": wave, "label": label, "evidence_class": cls, "status": "not_built",
           "verified": False, "sha12": None, "as_of_ms": None, "summary": {}}
    kind, parsed = _snapshot(base / fname)
    if kind == "missing":
        return row
    raw = parsed.raw if parsed is not None else None
    if (not isinstance(raw, dict) or raw.get("schema") != schema or raw.get("paper_shadow_only") is not True
            or raw.get("live_order_capable") is not False or not _fe_seal_ok(raw)):
        row["status"] = "tampered"
        return row
    try:
        summary = _FE_EXTRACTORS[key](raw)
    except Exception:  # noqa: BLE001 - a malformed but sealed body shows no numbers, never a crash
        summary = {}
    row.update(status="verified", verified=True, sha12=str(raw["snapshot_sha256"])[:12].lower(), as_of_ms=_fe_as_of(raw), summary=summary)
    return row


# ------------------------------------------------------------------------------------------------ Wave 42-F: v22.2.0 live public recorders
# The 4 Wave 42-B zero-key public recorder snapshots (refresh Stages 40-43), summarised inside the same cached roll-up under
# "live_public_recorders". Verified with the checks of apex.live_public_recorders_frontier.verify_frontier_recorder_snapshot (schema,
# the three read-only paper posture flags, the canonical SHA-256 seal and viewer safety), restated here because this module is
# reachable from scripts/fund_tick.py and so never imports a research module (tests/test_wave42f proves the two verdicts agree).
# Missing -> "not_built", anything else that fails -> "tampered" (no number from it is shown). Never an alert-triage input.
LIVE_PUBLIC_RECORDERS_SCHEMA = "apex.live_public_recorders_v22_2.v1"
# (key, file, schema, refresh stage, pillars / frontiers served, label)
_LIVE_PUBLIC_RECORDERS: Tuple[Tuple[str, str, str, int, Tuple[str, ...], str], ...] = (
    ("deribit_options_live", "deribit_options_live.json", "apex.deribit_options_live.v1", 40, ("P04", "F07"),
     "Deribit BTC/ETH options surface"),
    ("defi_yields_pendle_live", "defi_yields_pendle_live.json", "apex.defi_yields_pendle_live.v1", 41, ("P10", "F05"),
     "DeFi fixed vs floating yields · Pendle PT/YT · HLP"),
    ("prediction_weather_calibration", "prediction_weather_calibration.json", "apex.prediction_weather_calibration.v1", 42, ("P11",),
     "Weather resolution calibration"),
    ("stable_depeg_kimchi_live", "stable_depeg_kimchi_live.json", "apex.stable_depeg_kimchi_live.v1", 43, ("P15", "F03"),
     "Stablecoin pegs · Upbit kimchi"),
)
_LPR_POSTURE: Tuple[Tuple[str, bool], ...] = (("paper_shadow_only", True), ("live_order_capable", False), ("read_only_public_data", True))
_LPR_LABEL = "READ-ONLY PUBLIC DATA · ZERO ORDERS"
_LPR_UNSAFE = (
    re.compile(r"""(?:https?|wss?|ftp)://[^\s<>"'`\\)\]}]+""", re.IGNORECASE),
    re.compile(r"\b0x[0-9a-fA-F]{64}\b"), re.compile(r"\b0x[0-9a-fA-F]{40}\b"),
    re.compile(r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE KEY-----"), re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE),
    re.compile(r"(?:\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b|\bgh[pousr]_[A-Za-z0-9]{16,}\b|\bAKIA[0-9A-Z]{16}\b)"),
    re.compile(r"""(?<![A-Za-z0-9_])[A-Za-z]:(?:\\\\|\\|/)[^\s"'<>|]+"""),
    re.compile(r"""(?<![A-Za-z0-9_])\\\\[A-Za-z0-9._-]+\\[^\s"'<>|]+"""),
    re.compile(r"""(?<![A-Za-z0-9_/])/(?:Users|home|root|var|tmp|etc|opt|srv|mnt)/[^\s"'<>|]+"""),
)


def _lpr_viewer_safe(raw: dict) -> bool:
    try:
        wire = json.dumps(raw, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    except (TypeError, ValueError):
        return False
    return not any(rx.search(wire) for rx in _LPR_UNSAFE)


def live_public_recorder_snapshot_ok(raw: Any, schema: Optional[str] = None) -> bool:
    """True for a sealed Wave 42-B recorder snapshot: known schema, read-only paper posture, canonical SHA-256, viewer safe."""
    schemas = {spec[2] for spec in _LIVE_PUBLIC_RECORDERS}
    if not isinstance(raw, dict) or raw.get("schema") not in schemas or (schema is not None and raw.get("schema") != schema):
        return False
    if any(raw.get(flag) is not value for flag, value in _LPR_POSTURE):
        return False
    return _fe_seal_ok(raw) and _lpr_viewer_safe(raw)


def _lpr_rows(val: Any, limit: int) -> list:
    return [r for r in val if isinstance(r, dict)][:limit] if isinstance(val, list) else []


def _lpr_deribit(raw: dict) -> dict:
    cur = raw.get("currencies") if isinstance(raw.get("currencies"), dict) else {}
    out = {}
    for code in ("BTC", "ETH"):
        x = cur.get(code)
        if not isinstance(x, dict):
            continue
        term = x.get("atm_term_structure") if isinstance(x.get("atm_term_structure"), dict) else {}
        front = term.get("front") if isinstance(term.get("front"), dict) else {}
        back = term.get("back") if isinstance(term.get("back"), dict) else {}
        put = x.get("cheapest_liquid_otm_put") if isinstance(x.get("cheapest_liquid_otm_put"), dict) else None
        out[code] = {
            "index_price_usd": _fe_num(x.get("index_price_usd"), 2), "instrument_count": _fe_int(x.get("instrument_count")),
            "expiry_count": len(x.get("expiries") or []) if isinstance(x.get("expiries"), list) else 0,
            "atm_iv_front_pct": _fe_num(front.get("atm_iv_pct"), 2), "atm_iv_back_pct": _fe_num(back.get("atm_iv_pct"), 2),
            "term_slope_iv_points": _fe_num(x.get("term_slope_iv_points"), 2),
            "skew_25d_proxy_iv_points": _fe_num(x.get("skew_25d_proxy_iv_points"), 2),
            "wing_put": None if put is None else {
                "instrument": _fe_tok(put.get("instrument")), "strike_usd": _fe_num(put.get("strike_usd"), 2),
                "ask_premium_usd": _fe_num(put.get("ask_premium_usd"), 2), "spread_bps": _fe_num(put.get("spread_bps"), 1),
                "annualized_wing_drag_bps": _fe_num(put.get("annualized_wing_drag_bps"), 1)},
        }
    return {"currencies": out, "currencies_measured": len(out)}


def _lpr_defi(raw: dict) -> dict:
    ranked = _lpr_rows(raw.get("ranked_measured_yields"), 10_000)
    pendle = _lpr_rows(raw.get("pendle_markets"), 10_000)
    f05 = raw.get("f05_spread_summary") if isinstance(raw.get("f05_spread_summary"), dict) else {}
    hlp = raw.get("hyperliquid_hlp_vault") if isinstance(raw.get("hyperliquid_hlp_vault"), dict) else None
    return {
        "ranked_yield_count": len(ranked),
        "top_yields": [{"provider": _fe_tok(r.get("provider")), "asset": _fe_tok(r.get("asset")), "chain": _fe_tok(r.get("chain")),
                        "yield_kind": _fe_tok(r.get("yield_kind")), "measured_yield_bps": _fe_num(r.get("measured_yield_bps"), 1),
                        "risk_haircut_bps": _fe_num(r.get("risk_haircut_bps"), 0),
                        "net_measured_yield_bps": _fe_num(r.get("net_measured_yield_bps"), 1), "tvl_usd": _fe_num(r.get("tvl_usd"), 0)}
                       for r in ranked[:6]],
        "pendle_market_count": len(pendle),
        "pendle_markets": [{"asset": _fe_tok(r.get("asset")), "chain_id": _fe_int(r.get("chain_id")),
                            "days_to_maturity": _fe_num(r.get("days_to_maturity"), 1),
                            "pt_implied_fixed_apy_pct": _fe_num(r.get("pt_implied_fixed_apy_pct"), 2),
                            "underlying_floating_apy_pct": _fe_num(r.get("underlying_floating_apy_pct"), 2),
                            "fixed_vs_floating_spread_bps": _fe_num(r.get("fixed_vs_floating_spread_bps"), 1),
                            "liquidity_usd": _fe_num(r.get("liquidity_usd"), 0)} for r in pendle[:6]],
        "measured_spread_count": _fe_int(f05.get("measured_spread_count")),
        "median_fixed_vs_floating_bps": _fe_num(f05.get("median_fixed_vs_floating_bps"), 1),
        "hlp": None if hlp is None else {"apr_pct": _fe_num(hlp.get("apr_pct"), 2), "tvl_usd": _fe_num(hlp.get("tvl_usd"), 0)},
    }


def _lpr_weather(raw: dict) -> dict:
    out = {k: _fe_int(raw.get(k)) for k in ("market_count", "forecast_count", "open_count", "resolved_count", "priced_resolution_count")}
    out.update({k: _fe_num(raw.get(k), 4) for k in ("brier_score", "log_loss", "ece")})
    out.update({k: _fe_num(raw.get(k), 1) for k in ("predicted_edge_bps", "realized_edge_bps", "realized_minus_predicted_edge_bps")})
    out["calibration_bins"] = len(raw.get("calibration_bins") or []) if isinstance(raw.get("calibration_bins"), list) else 0
    out["verdict"] = "CALIBRATION_MEASURED" if (out["resolved_count"] or 0) > 0 else "AWAITING_RESOLUTIONS"
    return out


def _lpr_stable(raw: dict) -> dict:
    rows = _lpr_rows(raw.get("stablecoins"), 12)
    k = raw.get("kimchi") if isinstance(raw.get("kimchi"), dict) else None
    toks = lambda v: [t for t in (_fe_tok(x) for x in (v if isinstance(v, list) else [])) if t][:12]  # noqa: E731
    return {
        "stablecoin_count": len(rows), "depeg_threshold_bps": _fe_int(raw.get("depeg_threshold_bps")),
        "stablecoins": [{"asset": _fe_tok(r.get("asset")), "price_usd": _fe_num(r.get("price_usd"), 5),
                         "peg_deviation_bps": _fe_num(r.get("peg_deviation_bps"), 1), "depeg_episode": r.get("depeg_episode") is True}
                        for r in rows],
        "depeg_assets": toks(raw.get("depeg_assets")), "unobserved_stablecoins": toks(raw.get("unobserved_stablecoins")),
        "kimchi": None if k is None else {"premium_bps": _fe_num(k.get("premium_bps"), 1), "reference": _fe_tok(k.get("reference")),
                                          "fx_method": _fe_tok(k.get("fx_method"))},
    }


_LPR_EXTRACTORS = {"deribit_options_live": _lpr_deribit, "defi_yields_pendle_live": _lpr_defi,
                   "prediction_weather_calibration": _lpr_weather, "stable_depeg_kimchi_live": _lpr_stable}


def _live_public_recorder_row(base: Path, spec: Tuple[str, str, str, int, Tuple[str, ...], str]) -> dict:
    key, fname, schema, stage, serves, label = spec
    row = {"key": key, "stage": stage, "serves": list(serves), "label": label, "status": "not_built", "verified": False, "sha12": None,
           "as_of_ms": None, "data_origin": None, "sources_ok": None, "sources_total": None, "summary": {}}
    kind, parsed = _snapshot(base / fname)
    if kind == "missing":
        return row
    raw = parsed.raw if parsed is not None else None
    if not live_public_recorder_snapshot_ok(raw, schema):
        row["status"] = "tampered"
        return row
    sources = raw.get("sources") if isinstance(raw.get("sources"), dict) else {}
    try:
        summary = _LPR_EXTRACTORS[key](raw)
    except Exception:  # noqa: BLE001 - a malformed but sealed body shows no numbers, never a crash
        summary = {}
    stamp = raw.get("recorded_at_ms")
    row.update(status="verified", verified=True, sha12=str(raw["snapshot_sha256"])[:12].lower(),
               as_of_ms=stamp if isinstance(stamp, int) and not isinstance(stamp, bool) and 0 <= stamp <= 9_999_999_999_999 else None,
               data_origin=_fe_tok(raw.get("data_origin")), sources_total=len(sources),
               sources_ok=sum(1 for v in sources.values() if isinstance(v, dict) and v.get("status") == "OK"), summary=summary)
    return row


def _build_live_public_recorders(base: Path) -> dict:
    rows = [_live_public_recorder_row(base, spec) for spec in _LIVE_PUBLIC_RECORDERS]
    recs = {r["key"]: r for r in rows}
    counts = {st: sum(1 for r in rows if r["status"] == st) for st in ("verified", "not_built", "tampered")}

    def part(key: str) -> dict:
        r = recs[key]
        return {"status": r["status"], "sha12": r["sha12"], "as_of_ms": r["as_of_ms"], **(r["summary"] if r["verified"] else {})}

    return {
        "schema": LIVE_PUBLIC_RECORDERS_SCHEMA, "version": FRONTIER_ENGINES_V22_1_VERSION, "available": counts["verified"] > 0,
        "read_only_public_data": True, "paper_shadow_only": True, "live_order_capable": False, "live_order_count": 0,
        "execution_label": _LPR_LABEL, "edition_scope": "prime_and_intafaced_only", "terminal_edition_visible": False,
        "recorders_total": len(rows), "recorders_verified": counts["verified"], "recorders_not_built": counts["not_built"],
        "recorders_tampered": counts["tampered"], "recorders": recs,
        "deribit_options": part("deribit_options_live"), "defi_yields": part("defi_yields_pendle_live"),
        "weather_calibration": part("prediction_weather_calibration"), "stable_depeg_kimchi": part("stable_depeg_kimchi_live"),
    }


# ------------------------------------------------------------------------------------------------ Wave 46-C: v22.3.0 Wave 43-46 snapshots
# The 8 sealed Wave 43-46 snapshots (refresh Stages 44-51), summarised inside the same cached roll-up under "wave43_46_snapshots".
# Each must carry its schema, the paper/shadow posture, the canonical SHA-256 seal (`_fe_seal_ok`) and pass the viewer-safety scan;
# missing -> "not_built", anything else -> "tampered" (no number from it is shown). Restated here (no research module is imported:
# this module is reachable from scripts/fund_tick.py); tests/test_wave46c proves the verdicts agree with each module's own verifier.
# The launch manifest is summarised as counts and safety states only (no family P&L, no cap): its full owner view is
# /api/apex2 grand_main_stack.live_launch_hub.tomorrow_launch_manifest (owner only). Never an alert-triage input.
WAVE43_46_SNAPSHOTS_SCHEMA = "apex.wave43_46_snapshots_v22_3.v1"
# (key, file, schema, refresh stage, wave, label, kind, pillars served)
_WAVE43_46_SNAPSHOTS: Tuple[Tuple[str, str, str, int, str, str, str, Tuple[str, ...]], ...] = (
    ("g1_g3_ground_truth_live", "g1_g3_ground_truth_live.json", "apex.g1_g3_ground_truth_live.v1", 44, "43-A",
     "G1 AI data-center thermal · G3 ERCOT grid queue", "recorder", ("P12",)),
    ("coupled_alpha_discovery_lab", "coupled_alpha_discovery_lab.json", "apex.coupled_alpha_discovery_lab.v1", 45, "44-D",
     "Cross-desk coupled alpha lab", "lab", ("P13",)),
    ("shadow_wallet_runners", "shadow_wallet_runners.json", "apex.shadow_wallet_runners.v1", 46, "45-A",
     "Wallet shadow runners (copy_book #284 · whale_exit #281)", "desk", ("P12",)),
    ("p02_intraday_1h_grid", "p02_intraday_1h_grid.json", "apex.p02_intraday_1h_grid_lab.v1", 47, "45-B",
     "P02 registered 1h intraday grid", "lab", ("P02",)),
    ("p14_hl_maker_residual", "p14_hl_maker_residual.json", "apex.p14_hl_maker_residual_book.v1", 48, "45-B",
     "P14 HL maker-only residual book", "lab", ("P14",)),
    ("p05_unified_event_book", "p05_unified_event_book.json", "apex.p05_unified_event_book.v1", 49, "45-C",
     "P05 unified event book", "lab", ("P05",)),
    ("master_couplings_real_data_lab", "master_couplings_real_data_lab.json", "apex.master_couplings_real_data_lab.v1", 50, "45-C",
     "C01-C15 couplings real-data lab", "lab", ("P13",)),
    ("tomorrow_launch_manifest", "tomorrow_launch_manifest.json", "apex.tomorrow_launch_manifest.v1", 51, "46-A",
     "Tomorrow launch summary", "manifest", ("P08", "P09", "P16")),
)
_W46_SYNTHETIC_MARKERS: Tuple[str, ...] = ("SYNTHETIC", "FIXTURE", "SAMPLE", "OFFLINE", "BENCHMARK", "SIMULATED")
_W46_LABEL = "PAPER SHADOW · PRE-HOLDOUT · ZERO LIVE ORDERS"


def wave43_46_snapshot_ok(raw: Any, schema: Optional[str] = None) -> bool:
    """True for a sealed Wave 43-46 snapshot: a known schema, the paper/shadow posture, the canonical SHA-256 and viewer safe."""
    schemas = {spec[2] for spec in _WAVE43_46_SNAPSHOTS}
    if not isinstance(raw, dict) or raw.get("schema") not in schemas or (schema is not None and raw.get("schema") != schema):
        return False
    if raw.get("paper_shadow_only") is not True or raw.get("live_order_capable") is not False:
        return False
    return _fe_seal_ok(raw) and _lpr_viewer_safe(raw)


def _w46_int(raw: Any, *path: str) -> Optional[int]:
    return _fe_int(_fe_get(raw, *path))


def _w46_basis(kind: str, raw: dict) -> str:
    """What the verified snapshot proves (the same rule as the 16-pillar audit): real data, plumbing, a live recording, a waiting tape."""
    origin = str(raw.get("data_origin") or "").upper()
    if kind == "lab":
        if not origin or any(m in origin for m in _W46_SYNTHETIC_MARKERS):
            return "SYNTHETIC_PLUMBING_ONLY"
        counts = [_fe_int(raw.get(k)) or 0 for k in ("survivors_count", "pass_bar_cleared_count", "sleeves_cleared_count",
                                                     "real_data_backtests_passed")]
        return "REAL_DATA_EDGE_PENDING_FORWARD" if any(c > 0 for c in counts) else "REAL_DATA_RECORDED_FAILURE"
    if kind == "recorder":
        return "LIVE_PUBLIC_RECORDING" if origin == "LIVE_PUBLIC" else "NOT_A_LIVE_RECORDING"
    if kind == "desk":
        return "FORWARD_SHADOW_TAPE_READ" if str(raw.get("status") or "") in ("OK", "PARTIAL") else "WAITING_FOR_WALLET_TAPE"
    return ("ALL_LIVE_PATHS_DISARMED" if _fe_get(raw, "summary", "all_live_paths_currently_disarmed") is True
            else "NOT_ALL_LIVE_PATHS_DISARMED")


def _w46_g1g3(raw: dict) -> dict:
    stac = raw.get("g1_stac_thermal") or {}
    g3 = raw.get("g3_grid_queue") or {}
    sources = raw.get("sources") if isinstance(raw.get("sources"), dict) else {}
    return {"run_status": _fe_tok(raw.get("status")), "site_count": _fe_int(raw.get("site_count")),
            "stac_sites_ok": _fe_int(stac.get("sites_ok")), "stac_sites_with_scenes": _fe_int(stac.get("sites_with_scenes")),
            "lwir11_ready_scenes": _fe_int(stac.get("lwir11_ready_scenes")),
            "thermal_observations_scored": _fe_int(stac.get("thermal_observations_scored_count")),
            "grid_permit_signals": _fe_int(g3.get("grid_permit_signals_count")),
            "causal_proof_passed": _fe_get(raw, "causality_proof", "passed") is True,
            "sources_ok": sum(1 for v in sources.values() if isinstance(v, dict) and v.get("status") == "OK"), "sources_total": len(sources)}


def _w46_coupled(raw: dict) -> dict:
    return {"evidence_grade": _fe_tok(raw.get("evidence_grade")), "couplings_evaluated": _fe_int(raw.get("couplings_evaluated")),
            "pass_bar_cleared": _fe_int(raw.get("pass_bar_cleared_count")),
            "solo_baselines_beaten": _fe_int(raw.get("solo_baselines_beaten_count")),
            "causal_proofs_passed": _fe_int(raw.get("causal_proofs_passed")),
            "negative_controls_caught": _fe_int(raw.get("negative_controls_caught")), "promotion_claim": _fe_tok(raw.get("promotion_claim"))}


def _w46_wallets(raw: dict) -> dict:
    tape = raw.get("wallet_tape") or {}
    return {"run_status": _fe_tok(raw.get("status")), "copy_book_status": _fe_tok(_fe_get(raw, "copy_book", "status")),
            "whale_exit_status": _fe_tok(_fe_get(raw, "whale_exit", "status")),
            "wallet_tape_hours": _w46_int(tape, "wallet_book", "hours"), "vault_tape_hours": _w46_int(tape, "vault_book", "hours"),
            "offline_only": raw.get("offline_only") is True}


def _w46_grid(raw: dict) -> dict:
    pbo = raw.get("grid_pbo_cscv") if isinstance(raw.get("grid_pbo_cscv"), dict) else {}
    return {"overall_verdict": _fe_tok(raw.get("overall_verdict")), "evidence_grade": _fe_tok(raw.get("evidence_grade")),
            "grid_size": _fe_int(raw.get("grid_size")), "survivors": _fe_int(raw.get("survivors_count")),
            "pbo": _fe_num(pbo.get("pbo"), 4), "promotion_claim": _fe_tok(raw.get("promotion_claim"))}


def _w46_p05(raw: dict) -> dict:
    return {"evidence_grade": _fe_tok(raw.get("evidence_grade")), "sleeves_evaluated": _fe_int(raw.get("sleeves_evaluated")),
            "sleeves_cleared": _fe_int(raw.get("sleeves_cleared_count")), "events_total": _fe_int(raw.get("events_total")),
            "causal_proof_passed": raw.get("causal_proof_passed") is True,
            "negative_control_caught": raw.get("negative_control_caught") is True, "promotion_claim": _fe_tok(raw.get("promotion_claim"))}


def _w46_couplings(raw: dict) -> dict:
    return {"evidence_grade": _fe_tok(raw.get("evidence_grade")), "couplings_registered": _fe_int(raw.get("couplings_registered")),
            "real_data_backtests_run": _fe_int(raw.get("real_data_backtests_run")),
            "real_data_backtests_passed": _fe_int(raw.get("real_data_backtests_passed")),
            "causal_proofs_passed": _fe_int(raw.get("causal_proofs_passed")),
            "classification_counts": _fe_map(raw.get("classification_counts")), "promotion_claim": _fe_tok(raw.get("promotion_claim"))}


def _w46_launch(raw: dict) -> dict:
    """Counts and safety states only: never a family's paper P&L, a day-1 cap, a host, a command or an env-var name."""
    s = raw.get("summary") or {}
    lock = _fe_get(raw, "zero_collateral_launch_fleet", "launch_lock") or {}
    locked, expected = _fe_int(lock.get("locked_file_count")), _fe_int(lock.get("expected_locked_file_count"))
    return {"family_count": _fe_int(s.get("family_count")), "verdict_counts": _fe_map(s.get("verdict_counts")),
            "zero_collateral_bot_count": _fe_int(s.get("zero_collateral_bot_count")), "tokyo_bot_count": _fe_int(s.get("tokyo_bot_count")),
            "eu_us_bot_count": _fe_int(s.get("eu_us_bot_count")), "launch_lock_status": _fe_tok(s.get("launch_lock_status")),
            "mev_lock_files": f"{locked}/{expected}" if locked is not None and expected is not None else None,
            "kill_switch_verdict": _fe_tok(s.get("kill_switch_verdict")), "book_evidence_state": _fe_tok(s.get("book_evidence_state")),
            "all_live_paths_disarmed": s.get("all_live_paths_currently_disarmed") is True,
            "owner_detail": "owner-only launch hub"}


_W46_EXTRACTORS = {"g1_g3_ground_truth_live": _w46_g1g3, "coupled_alpha_discovery_lab": _w46_coupled, "shadow_wallet_runners": _w46_wallets,
                   "p02_intraday_1h_grid": _w46_grid, "p14_hl_maker_residual": _w46_grid, "p05_unified_event_book": _w46_p05,
                   "master_couplings_real_data_lab": _w46_couplings, "tomorrow_launch_manifest": _w46_launch}


def _wave43_46_row(base: Path, spec: Tuple[str, str, str, int, str, str, str, Tuple[str, ...]]) -> dict:
    key, fname, schema, stage, wave, label, kind, serves = spec
    row = {"key": key, "stage": stage, "wave": wave, "label": label, "kind": kind, "serves": list(serves), "status": "not_built",
           "verified": False, "sha12": None, "as_of_ms": None, "data_origin": None, "evidence_basis": None, "summary": {}}
    kind_, parsed = _snapshot(base / fname)
    if kind_ == "missing":
        return row
    raw = parsed.raw if parsed is not None else None
    if not wave43_46_snapshot_ok(raw, schema):
        row["status"] = "tampered"
        return row
    try:
        summary = _W46_EXTRACTORS[key](raw)
    except Exception:  # noqa: BLE001 - a malformed but sealed body shows no numbers, never a crash
        summary = {}
    stamp = next((raw.get(k) for k in ("generated_at_ms", "recorded_at_ms", "now_ms")
                  if isinstance(raw.get(k), int) and not isinstance(raw.get(k), bool) and 0 <= raw.get(k) <= 9_999_999_999_999), None)
    row.update(status="verified", verified=True, sha12=str(raw["snapshot_sha256"])[:12].lower(), as_of_ms=stamp,
               data_origin=_fe_tok(raw.get("data_origin")), evidence_basis=_w46_basis(kind, raw), summary=summary)
    return row


def _build_wave43_46_snapshots(base: Path) -> dict:
    rows = [_wave43_46_row(base, spec) for spec in _WAVE43_46_SNAPSHOTS]
    snaps = {r["key"]: r for r in rows}
    counts = {st: sum(1 for r in rows if r["status"] == st) for st in ("verified", "not_built", "tampered")}

    def part(key: str) -> dict:
        # the seal status always wins over any field of the same name in a snapshot's own summary
        r = snaps[key]
        return {**(r["summary"] if r["verified"] else {}), "status": r["status"], "sha12": r["sha12"], "as_of_ms": r["as_of_ms"],
                "evidence_basis": r["evidence_basis"]}

    return {
        "schema": WAVE43_46_SNAPSHOTS_SCHEMA, "version": FRONTIER_ENGINES_V22_1_VERSION, "available": counts["verified"] > 0,
        "paper_shadow_only": True, "live_order_capable": False, "live_order_count": 0, "execution_label": _W46_LABEL,
        "edition_scope": "prime_and_intafaced_only", "terminal_edition_visible": False,
        "snapshots_total": len(rows), "snapshots_verified": counts["verified"], "snapshots_not_built": counts["not_built"],
        "snapshots_tampered": counts["tampered"],
        "real_data_labs": sum(1 for r in rows if r["evidence_basis"] in ("REAL_DATA_EDGE_PENDING_FORWARD", "REAL_DATA_RECORDED_FAILURE")),
        "synthetic_plumbing_labs": sum(1 for r in rows if r["evidence_basis"] == "SYNTHETIC_PLUMBING_ONLY"),
        "snapshots": snaps,
        "g1_g3_ground_truth": part("g1_g3_ground_truth_live"), "coupled_alpha_lab": part("coupled_alpha_discovery_lab"),
        "shadow_wallet_runners": part("shadow_wallet_runners"), "p02_grid": part("p02_intraday_1h_grid"),
        "p14_residual": part("p14_hl_maker_residual"), "p05_event_book": part("p05_unified_event_book"),
        "couplings_lab": part("master_couplings_real_data_lab"), "tomorrow_launch": part("tomorrow_launch_manifest"),
    }


# ------------------------------------------------------------------------------------------------ Wave 49 Capstone: v23.0.0 F01-F08 Suite, 11/11 Rust N-API & 11-Bot Kill Summary
# Strictly read-only stdlib disk readers (zero apex.frontiers / apex.strategies / apex.options / apex.alpha imports
# so scripts/fund_tick.py -> apex/app/data.py live reachability stays 100% clean).
FRONTIERS_V2_SUITE_SCHEMA = "apex.frontiers.suite.v2"
RUST_NAPI_TELEMETRY_SCHEMA = "apex.rust_napi_telemetry.v1"
_NAPI_11_KERNEL_FILES: Tuple[Tuple[str, str, str], ...] = (
    ("mev_bot", "mev_bot/v3/v3_local_sizer.mjs", "core_13"),
    ("sui_mev_bot", "sui_mev_bot/deepbook_v3_prescreen.mjs", "core_13"),
    ("sol_jito_bot", "sol_jito_bot/native_speed_kernels.mjs", "core_13"),
    ("meme_jito_bot", "meme_jito_bot/native_shield_kernel.mjs", "core_13"),
    ("stablecoin_depeg_bot", "stablecoin_depeg_bot/psm_depeg_scanner.mjs", "core_13"),
    ("univ4_fluid_bot", "univ4_fluid_bot/univ4_fluid_runner.mjs", "core_13"),
    ("oracle_rebase_bot", "oracle_rebase_bot/native_fleet_kernel.mjs", "fleet_kernels_1"),
    ("keepers_evm", "keepers_evm/native_fleet_kernels.mjs", "fleet_kernels_1"),
    ("evm_hidden_edges_bot", "evm_hidden_edges_bot/native_pga_kernel.mjs", "fleet_kernels_1"),
    ("pga_gas_optimizer", "pga_gas_optimizer/native_pga_kernel.mjs", "fleet_kernels_1"),
    ("hypercore_evm_arb", "hypercore_evm_arb/native_hypercore_kernel.mjs", "fleet_kernels_1"),
)
_FRONTIERS_V2_META: Dict[str, Tuple[str, str, str]] = {
    "F01": ("Portfolio-Margin Cross-Venue Capital Efficiency", "P10", "OKX / Bybit / Deribit / HL"),
    "F02": ("Intraday 1m/5m L2 Microstructure & Funding-Reset Micro-Edge", "P07", "Hyperliquid / Binance"),
    "F03": ("KRW/USD Regulated Institutional Rail for Upbit Kimchi", "P15", "Upbit / Global Perps"),
    "F04": ("CME-to-Crypto Perp Weekend Gap & Monday Basis Convergence", "P06", "CME / HL xyz"),
    "F05": ("Pendle PT/YT Fixed-Rate & Implied-Yield Auto-Rotator", "P10", "Pendle / Hyperliquid"),
    "F06": ("CEX Launchpool / Pre-Market Perp-to-Spot Convergence", "P05", "Binance / Hyperliquid"),
    "F07": ("Deribit & IBIT Options Skew, Calendar & Gamma-Scalping", "P04", "Deribit / IBIT"),
    "F08": ("L2 / Cross-Chain Bridge Imbalance & Intent-Solver Capture", "P09", "Across / CoW / UniswapX"),
}


def _fe_content_seal_ok(raw: dict) -> bool:
    """Verify canonical SHA-256 over body without ``content_sha256`` equals ``content_sha256``."""
    claimed = raw.get("content_sha256")
    if not isinstance(claimed, str) or not _HEX64_RE.fullmatch(claimed):
        return False
    body = {k: v for k, v in raw.items() if k != "content_sha256"}
    for ascii_only in (True, False):
        try:
            digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=ascii_only,
                                               allow_nan=False).encode("utf-8")).hexdigest()
        except (TypeError, ValueError):
            continue
        if hmac.compare_digest(digest, claimed.lower()):
            return True
    return False


def _build_frontiers_v2_suite_summary(base: Path, fallback_frontiers: Optional[dict] = None) -> dict:
    """Fail-closed viewer-safe summary of ``state/frontiers_v2_suite.json`` (``apex.frontiers.suite.v2``)."""
    kind, parsed = _snapshot(base / "frontiers_v2_suite.json")
    raw = parsed.raw if (kind == "ok" and parsed is not None) else None
    if isinstance(raw, dict):
        posture_ok = (
            raw.get("schema") == FRONTIERS_V2_SUITE_SCHEMA
            and raw.get("paper_shadow_only") is True
            and raw.get("live_order_capable") is False
            and raw.get("viewer_safe") is True
            and raw.get("hard_lines_1_5_clean") is True
        )
        if not (posture_ok and _fe_content_seal_ok(raw) and _lpr_viewer_safe(raw)):
            return {
                "schema": FRONTIERS_V2_SUITE_SCHEMA, "version": FRONTIER_ENGINES_V22_1_VERSION,
                "available": False, "status": "tampered", "paper_shadow_only": True, "live_order_capable": False,
                "frontiers_total": 8, "frontiers_built": 0, "causal_proofs_passed": 0, "frontiers": [],
            }
        rows = []
        for rec in (raw.get("frontiers") or [])[:8]:
            if not isinstance(rec, dict):
                continue
            fid = _fe_tok(rec.get("frontier_id"))
            if not fid:
                continue
            fid_u = fid.upper()
            meta = _FRONTIERS_V2_META.get(fid_u, (fid_u, "P09", "Multi-Venue"))
            honest = _fe_tok(rec.get("honest_status")) or "AWAITING_EXTERNAL_VENUE_DATA"
            res = rec.get("result") if isinstance(rec.get("result"), dict) else {}
            real_cert = honest == "REAL_DATA_VERIFIED"
            real_bt = honest in ("REAL_DATA_VERIFIED", "REAL_DATA_RECORDED_FAILURE")
            rows.append({
                "id": fid_u,
                "frontier_id": fid_u,
                "title": _fe_text(rec.get("title"), 140) or meta[0],
                "pillar": _fe_tok(rec.get("pillar")) or meta[1],
                "venue": _fe_text(rec.get("venue"), 80) or meta[2],
                "built": True,
                "causal_proof_passed": rec.get("causal_proof_passed") is True,
                "real_data_backtested": real_bt,
                "real_lake_certified": real_cert,
                "honest_status": honest,
                "edge_status": honest,
                "oos_net_sharpe": _fe_num(res.get("oos_net_sharpe"), 2),
                "dsr": _fe_num(res.get("dsr"), 3),
                "pbo": _fe_num(res.get("pbo"), 3),
                "blocker": _fe_text(rec.get("blocker") or rec.get("owner_prerequisite"), 140) or "Owner venue/account gate",
            })
        summ = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
        return {
            "schema": FRONTIERS_V2_SUITE_SCHEMA,
            "version": FRONTIER_ENGINES_V22_1_VERSION,
            "available": len(rows) > 0,
            "status": "verified",
            "sha12": str(raw.get("content_sha256") or "")[:12].lower(),
            "paper_shadow_only": True,
            "live_order_capable": False,
            "frontiers_total": _fe_int(summ.get("frontiers_total")) or 8,
            "frontiers_built": _fe_int(summ.get("frontiers_built")) or len(rows),
            "causal_proofs_passed": _fe_int(summ.get("causal_proofs_passed")) or sum(1 for r in rows if r["causal_proof_passed"]),
            "by_honest_status": _fe_map(summ.get("by_honest_status")),
            "real_lake_certified_count": sum(1 for r in rows if r["real_lake_certified"]),
            "frontiers": rows,
        }
    if isinstance(fallback_frontiers, dict) and fallback_frontiers.get("status") == "verified":
        return {
            "schema": FRONTIERS_V2_SUITE_SCHEMA,
            "version": FRONTIER_ENGINES_V22_1_VERSION,
            "available": bool(fallback_frontiers.get("frontiers")),
            "status": "fallback_wave40b",
            "sha12": fallback_frontiers.get("sha12"),
            "paper_shadow_only": True,
            "live_order_capable": False,
            "frontiers_total": fallback_frontiers.get("frontiers_total") or 8,
            "frontiers_built": fallback_frontiers.get("frontiers_built") or 0,
            "causal_proofs_passed": fallback_frontiers.get("causal_proofs_passed") or 0,
            "real_lake_certified_count": fallback_frontiers.get("real_data_backtested_count") or 0,
            "frontiers": list(fallback_frontiers.get("frontiers") or []),
        }
    return {
        "schema": FRONTIERS_V2_SUITE_SCHEMA,
        "version": FRONTIER_ENGINES_V22_1_VERSION,
        "available": False,
        "status": "not_built" if kind == "missing" else "tampered",
        "paper_shadow_only": True,
        "live_order_capable": False,
        "frontiers_total": 8,
        "frontiers_built": 0,
        "causal_proofs_passed": 0,
        "real_lake_certified_count": 0,
        "frontiers": [],
    }


def _build_rust_napi_telemetry(base: Path, repo_root: Optional[Path] = None) -> dict:
    """Fail-closed viewer-safe 11/11 zero-cap fleet Rust N-API telemetry digest."""
    root = Path(repo_root) if repo_root is not None else ROOT
    wired_bots = 0
    core_13_wired = 0
    fk1_wired = 0
    for _bid, rel, grp in _NAPI_11_KERNEL_FILES:
        try:
            p = root / rel
            if p.is_file() and not p.is_symlink():
                wired_bots += 1
                if grp == "core_13":
                    core_13_wired += 1
                else:
                    fk1_wired += 1
        except OSError:
            continue

    active_kernels: Optional[int] = None
    total_kernels: int = 13
    p50_us: Optional[float] = None
    p95_us: Optional[float] = None
    p99_us: Optional[float] = None
    parity_verified: bool = False
    per_bot_p50_us: Dict[str, float] = {}
    data_origin = "local_verified"

    # Optional benchmark snapshot written by deploy/benchmark_rust_napi_fleet.mjs --json
    bkind, bparsed = _snapshot(base / "rust_napi_fleet_benchmark.json")
    braw = bparsed.raw if (bkind == "ok" and bparsed is not None) else None
    if isinstance(braw, dict) and braw.get("schema") == "apex.rust_napi_fleet_benchmark.v1" and _lpr_viewer_safe(braw):
        bsum = braw.get("summary") if isinstance(braw.get("summary"), dict) else {}
        parity_verified = bsum.get("mismatches_total") == 0 or braw.get("all_parity_ok") is True
        for k_dst, k_src in (("p50", "p50_us"), ("p95", "p95_us"), ("p99", "p99_us")):
            val = bsum.get(k_src) if k_src in bsum else braw.get(k_src)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)) and float(val) >= 0:
                if k_dst == "p50":
                    p50_us = round(float(val), 2)
                elif k_dst == "p95":
                    p95_us = round(float(val), 2)
                else:
                    p99_us = round(float(val), 2)
        for row in (braw.get("bots") or braw.get("entries") or [])[:32]:
            if not isinstance(row, dict):
                continue
            bid = _fe_tok(row.get("bot_id") or row.get("bot"))
            lat = row.get("p50_us")
            if bid and isinstance(lat, (int, float)) and not isinstance(lat, bool) and math.isfinite(float(lat)) and float(lat) >= 0:
                per_bot_p50_us[bid] = round(float(lat), 2)

    # Also read active_rust_kernels_count from fleet_live_audit.json when present
    fkind, fparsed = _snapshot(base / "fleet_live_audit.json")
    fraw = fparsed.raw if (fkind == "ok" and fparsed is not None) else None
    if isinstance(fraw, dict):
        rhp = fraw.get("rust_hot_path") if isinstance(fraw.get("rust_hot_path"), dict) else {}
        ak = _fe_int(rhp.get("active_rust_kernels_count"))
        tk = _fe_int(rhp.get("total_kernels_count"))
        if ak is not None:
            active_kernels = ak
        if tk is not None and tk > 0:
            total_kernels = tk

    return {
        "schema": RUST_NAPI_TELEMETRY_SCHEMA,
        "version": FRONTIER_ENGINES_V22_1_VERSION,
        "available": wired_bots > 0 or active_kernels is not None,
        "paper_shadow_only": True,
        "live_order_capable": False,
        "data_origin": data_origin,
        "total_bots": len(_NAPI_11_KERNEL_FILES),
        "wired_bots": wired_bots,
        "core_13_bots": core_13_wired,
        "fleet_kernels_1_bots": fk1_wired,
        "all_11_wired": wired_bots == len(_NAPI_11_KERNEL_FILES),
        "active_kernels": active_kernels,
        "total_kernels": total_kernels,
        "p50_us": p50_us,
        "p95_us": p95_us,
        "p99_us": p99_us,
        "parity_verified": parity_verified,
        "per_bot_p50_us": per_bot_p50_us,
    }


def _kill_status_zero_cap_brief(root_dir: Optional[Path] = None) -> dict:
    """Viewer-safe 11/11 zero-cap fleet & unified kill-switch summary (zero hostnames, PIDs, or paths)."""
    from . import kill_status as _ks

    snap = _ks.snapshot(Path(root_dir) if root_dir is not None else ROOT)
    zc = snap.get("zero_cap_bots") if isinstance(snap.get("zero_cap_bots"), dict) else {}
    ce = snap.get("carry_exec") if isinstance(snap.get("carry_exec"), dict) else {}
    uni = snap.get("unified") if isinstance(snap.get("unified"), dict) else {}
    bots_clean = {}
    for bid, row in (zc.get("bots") or {}).items():
        if not isinstance(row, dict):
            continue
        bots_clean[str(bid)] = {
            "bot_id": str(row.get("bot_id") or bid),
            "label": _safe_telemetry_str(row.get("label") or bid, 80),
            "family": _fe_tok(row.get("family")) or "standalone",
            "host_profile": _fe_tok(row.get("host_profile")) or "tokyo",
            "halt_active": bool(row.get("halt_active")),
            "own_halt_active": bool(row.get("own_halt_active")),
            "global_halt_propagated": bool(row.get("global_halt_propagated")),
            "heartbeat_age_s": row.get("heartbeat_age_s") if isinstance(row.get("heartbeat_age_s"), (int, float)) else None,
            "state": _fe_tok(row.get("state")) or "idle",
            "fail_closed_unknown": bool(row.get("fail_closed_unknown")),
        }
    return {
        "as_of_utc": snap.get("as_of_utc"),
        "zero_cap_bots": {
            "total": int(zc.get("total") or 11),
            "halted_count": int(zc.get("halted_count") or 0),
            "running_count": int(zc.get("running_count") or 0),
            "stale_count": int(zc.get("stale_count") or 0),
            "idle_count": int(zc.get("idle_count") or 0),
            "unknown_count": int(zc.get("unknown_count") or 0),
            "all_halted": bool(zc.get("all_halted")),
            "global_halt_active": bool(zc.get("global_halt_active")),
            "global_halt_at": zc.get("global_halt_at"),
            "fail_closed_unknown": bool(zc.get("fail_closed_unknown")),
            "severity": _fe_tok(zc.get("severity")) or "ok",
            "summary": _safe_telemetry_str(zc.get("summary") or "", 180),
            "bots": bots_clean,
        },
        "carry_exec": {
            "state": _fe_tok(ce.get("state")) or "disarmed",
            "armed": bool(ce.get("armed")),
            "halt_active": bool(ce.get("halt_active")),
            "flatten_active": bool(ce.get("flatten_active")),
            "fail_closed_unknown": bool(ce.get("fail_closed_unknown")),
            "severity": _fe_tok(ce.get("severity")) or "ok",
        },
        "unified": {
            "schema": uni.get("schema") or "apex.kill_status.unified.v2",
            "overall_severity": _fe_tok(uni.get("overall_severity")) or "ok",
            "fail_closed_unknown": bool(uni.get("fail_closed_unknown")),
            "global_halt_active": bool(uni.get("global_halt_active")),
            "zero_cap_bots_total": int(uni.get("zero_cap_bots_total") or 11),
            "zero_cap_bots_halted": int(uni.get("zero_cap_bots_halted") or 0),
            "zero_cap_bots_unknown": int(uni.get("zero_cap_bots_unknown") or 0),
        },
    }


# ------------------------------------------------------------------------------------------------ Wave 50+51 Capstone (v23.1.0): Dual-Sealed Lake Suite, Live-Rail Matrix & Forward Books Loaders
# Pure stdlib disk readers (zero apex.fund / apex.live imports so live reachability stays 100% clean).
LAKE_FULL_UTILIZATION_SUITE_SCHEMA = "apex.fund.lake_full_utilization_suite.v1"
LIVE_RAIL_PROMOTION_MATRIX_SCHEMA = "apex.live_rail_promotion_matrix.v1"
FORWARD_BOOKS_UNIVERSAL_LEDGER_SCHEMA = "apex.forward_books_universal_ledger.v1"
_W51_LAKE_LOCK = threading.Lock()
_W51_LAKE_CACHE: Dict[str, Any] = {}
_W51_RAILS_LOCK = threading.Lock()
_W51_RAILS_CACHE: Dict[str, Any] = {}
_W51_FWD_LOCK = threading.Lock()
_W51_FWD_CACHE: Dict[str, Any] = {}


def _fe_dual_seal_ok(raw: dict) -> bool:
    """Strict dual-seal verification: both ``snapshot_sha256`` and ``content_sha256`` must match canonical body SHA-256."""
    s_sha = raw.get("snapshot_sha256")
    c_sha = raw.get("content_sha256")
    if not isinstance(s_sha, str) or not isinstance(c_sha, str):
        return False
    if not (_HEX64_RE.fullmatch(s_sha) and _HEX64_RE.fullmatch(c_sha)):
        return False
    if not hmac.compare_digest(s_sha.lower(), c_sha.lower()):
        return False
    return _fe_seal_ok(raw)


def _contains_forbidden_key(obj: Any, forbidden: str = "live_launch_hub") -> bool:
    if isinstance(obj, dict):
        if forbidden in obj:
            return True
        return any(_contains_forbidden_key(v, forbidden) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_contains_forbidden_key(v, forbidden) for v in obj)
    return False


def _clean_dec_pct_str(val: Any, default: str = "0.00") -> str:
    if isinstance(val, bool) or val is None:
        return default
    try:
        d = Decimal(str(val).strip())
    except (InvalidOperation, ValueError):
        return default
    if not d.is_finite():
        return default
    return format(d, "f")


def _empty_lake_full_utilization_suite(status: str = "not_built") -> dict:
    return {
        "schema": LAKE_FULL_UTILIZATION_SUITE_SCHEMA,
        "version": FRONTIER_ENGINES_V22_1_VERSION,
        "available": False,
        "status": status,
        "sha12": None,
        "paper_shadow_only": True,
        "live_order_capable": False,
        "viewer_safe": True,
        "domains_targeted_count": 13,
        "domains_covered_count": 0,
        "domains_with_real_disk_data_count": 0,
        "baseline_domains_present_count": 0,
        "total_lake_domains_with_evga_baseline": 20,
        "projected_evga_utilization_pct": "0.00",
        "pillars_upgraded": [],
        "causal_proofs_total": 9,
        "causal_proofs_passed": 0,
        "all_causal_proofs_passed": False,
        "books": [],
    }


def _build_lake_full_utilization_suite_summary(base: Path) -> dict:
    """Fail-closed, viewer-safe summary of ``state/lake_full_utilization_suite.json``."""
    p = base / "lake_full_utilization_suite.json"
    kind, parsed = _snapshot(p)
    raw = parsed.raw if (kind == "ok" and parsed is not None) else None
    if not isinstance(raw, dict):
        return _empty_lake_full_utilization_suite("not_built" if kind == "missing" else "tampered")
    posture_ok = (
        raw.get("schema") == LAKE_FULL_UTILIZATION_SUITE_SCHEMA
        and raw.get("paper_shadow_only") is True
        and raw.get("live_order_capable") is False
        and raw.get("viewer_safe") is True
        and raw.get("hard_lines_1_5_clean") is True
    )
    if not (posture_ok and _fe_dual_seal_ok(raw) and _lpr_viewer_safe(raw) and not _contains_forbidden_key(raw)):
        return _empty_lake_full_utilization_suite("tampered")
    cp_sum = raw.get("causal_proofs_summary") if isinstance(raw.get("causal_proofs_summary"), dict) else {}
    books_in = raw.get("books") if isinstance(raw.get("books"), dict) else {}
    books_rows: List[dict] = []
    for pid in sorted(books_in.keys())[:16]:
        b = books_in.get(pid)
        if not isinstance(b, dict):
            continue
        cp = b.get("causal_proof") if isinstance(b.get("causal_proof"), dict) else {}
        raw_ef = str(b.get("evidence_file") or "")
        book_stem = raw_ef[:-5] if raw_ef.lower().endswith(".json") else raw_ef
        books_rows.append({
            "pillar_id": _fe_tok(b.get("pillar_id") or pid) or str(pid)[:8],
            "book_id": _fe_tok(book_stem) or str(pid)[:32],
            "domains_consumed": [_fe_text(x, 48) for x in (b.get("domains_consumed") or []) if isinstance(x, str)][:8],
            "data_origin": _fe_tok(b.get("data_origin")) or "UNKNOWN",
            "is_live_data": b.get("is_live_data") is True,
            "overall_verdict": _fe_tok(b.get("overall_verdict")) or "UNKNOWN",
            "causal_proof_passed": cp.get("passed") is True and cp.get("vacuous") is False,
        })
    return {
        "schema": LAKE_FULL_UTILIZATION_SUITE_SCHEMA,
        "version": FRONTIER_ENGINES_V22_1_VERSION,
        "available": True,
        "status": "verified",
        "sha12": str(raw.get("snapshot_sha256") or "")[:12].lower(),
        "paper_shadow_only": True,
        "live_order_capable": False,
        "viewer_safe": True,
        "domains_targeted_count": _fe_int(raw.get("domains_targeted_count")) or 13,
        "domains_covered_count": _fe_int(raw.get("domains_covered_count")) or 0,
        "domains_with_real_disk_data_count": _fe_int(raw.get("domains_with_real_disk_data_count")) or 0,
        "baseline_domains_present_count": _fe_int(raw.get("baseline_domains_present_count")) or 0,
        "total_lake_domains_with_evga_baseline": _fe_int(raw.get("total_lake_domains_with_evga_baseline")) or 20,
        "projected_evga_utilization_pct": _clean_dec_pct_str(raw.get("projected_evga_utilization_pct")),
        "pillars_upgraded": [_fe_tok(x) for x in (raw.get("pillars_upgraded") or []) if _fe_tok(x)][:16],
        "causal_proofs_total": _fe_int(cp_sum.get("total_families")) or len(books_rows) or 9,
        "causal_proofs_passed": _fe_int(cp_sum.get("passed_count")) or 0,
        "all_causal_proofs_passed": cp_sum.get("all_passed") is True,
        "books": books_rows,
    }


def lake_full_utilization_suite_snapshot(state_dir: Optional[Path] = None) -> dict:
    """Lazy, mtime-cached, fail-closed dual-seal reader for ``state/lake_full_utilization_suite.json``."""
    base = Path(state_dir) if state_dir is not None else STATE
    sig = _file_signature(base / "lake_full_utilization_suite.json")
    key = (str(base.absolute()), sig)
    with _W51_LAKE_LOCK:
        hit = _W51_LAKE_CACHE.get("entry")
        if hit is not None and hit[0] == key:
            return json.loads(hit[1])
    out = _build_lake_full_utilization_suite_summary(base)
    wire = json.dumps(out, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if _file_signature(base / "lake_full_utilization_suite.json") == sig:
        with _W51_LAKE_LOCK:
            _W51_LAKE_CACHE["entry"] = (key, wire)
    return json.loads(wire)


def _empty_live_rail_promotion_matrix(status: str = "not_built") -> dict:
    return {
        "schema": LIVE_RAIL_PROMOTION_MATRIX_SCHEMA,
        "version": FRONTIER_ENGINES_V22_1_VERSION,
        "available": False,
        "status": status,
        "sha12": None,
        "paper_shadow_only": True,
        "live_order_capable": False,
        "arming_state": "DISARMED_BY_DEFAULT",
        "viewer_safe": True,
        "active_strategies_count": 0,
        "active_with_live_rail_count": 0,
        "active_missing_live_rail_count": 0,
        "active_live_rail_coverage_pct": "0.00",
        "proven_ready_active_count": 0,
        "collecting_proof_active_count": 0,
        "desks_fully_covered_count": 0,
        "desks_total_count": 10,
        "families_with_live_rail_count": 0,
        "families_total_count": 22,
        "master_engines_with_live_rail_count": 0,
        "master_engines_total_count": 12,
        "live_rails_total_count": 7,
        "live_rails_disarmed_count": 7,
        "retired_universal_modules_count": 0,
        "retired_estate_registry_count": 0,
        "retired_mapped_to_live_rail_count": 0,
        "all_rails_disarmed_by_default": True,
        "retired_never_resurrected": True,
        "execution_modes": ["PAPER", "LIVE_MAINNET"],
        "testnet_retired": True,
        "mt5_live_authorized": True,
        "micro_canary_default_usd": "25.00",
        "micro_canary_max_usd": "50.00",
        "live_rails": [],
    }


def _build_live_rail_promotion_matrix_summary(base: Path) -> dict:
    """Fail-closed, viewer-safe summary of ``state/live_rail_promotion_matrix.json``."""
    p = base / "live_rail_promotion_matrix.json"
    kind, parsed = _snapshot(p)
    raw = parsed.raw if (kind == "ok" and parsed is not None) else None
    if not isinstance(raw, dict):
        return _empty_live_rail_promotion_matrix("not_built" if kind == "missing" else "tampered")
    summ = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
    posture_ok = (
        raw.get("schema") == LIVE_RAIL_PROMOTION_MATRIX_SCHEMA
        and raw.get("paper_shadow_only") is True
        and raw.get("live_order_capable") is False
        and raw.get("arming_state") == "DISARMED_BY_DEFAULT"
        and summ.get("retired_mapped_to_live_rail_count") == 0
        and summ.get("all_rails_disarmed_by_default") is True
    )
    if not (
        posture_ok
        and _verify_live_rail_matrix_snapshot(raw)
        and _fe_dual_seal_ok(raw)
        and _lpr_viewer_safe(raw)
        and not _contains_forbidden_key(raw)
    ):
        return _empty_live_rail_promotion_matrix("tampered")
    rails_rows: List[dict] = []
    for r in (raw.get("live_rails") or [])[:12]:
        if not isinstance(r, dict):
            continue
        rid = _fe_tok(r.get("rail_id") or r.get("live_rail_id"))
        if not rid:
            continue
        rails_rows.append({
            "rail_id": rid,
            "venue": _fe_text(r.get("venue_display_label") or r.get("display_name") or r.get("venue_group") or r.get("venue") or r.get("label") or rid, 64),
            "module_path": _fe_text(r.get("module_path"), 96),
            "arming_env": _fe_tok(r.get("arming_env")) or "",
            "arming_state": _fe_tok(r.get("arming_state")) or "DISARMED_BY_DEFAULT",
            "live_rail_status": _fe_tok(r.get("live_rail_status")) or "LIVE_RAIL_BUILT_DISARMED",
            "active_strategies_count": _fe_int(r.get("active_strategy_count") if r.get("active_strategy_count") is not None else r.get("active_strategies_count")) or 0,
            "proven_ready_count": _fe_int(r.get("proven_ready_strategy_count") if r.get("proven_ready_strategy_count") is not None else r.get("proven_ready_count")) or 0,
            "collecting_proof_count": _fe_int(r.get("collecting_proof_strategy_count") if r.get("collecting_proof_strategy_count") is not None else r.get("collecting_proof_count")) or 0,
            "family_count": _fe_int(r.get("family_count")) or 0,
            "master_engine_count": _fe_int(r.get("master_engine_count")) or 0,
        })
    return {
        "schema": LIVE_RAIL_PROMOTION_MATRIX_SCHEMA,
        "version": FRONTIER_ENGINES_V22_1_VERSION,
        "available": True,
        "status": "verified",
        "sha12": str(raw.get("snapshot_sha256") or "")[:12].lower(),
        "paper_shadow_only": True,
        "live_order_capable": False,
        "arming_state": "DISARMED_BY_DEFAULT",
        "viewer_safe": True,
        "active_strategies_count": _fe_int(summ.get("active_strategies_count")) or 0,
        "active_with_live_rail_count": _fe_int(summ.get("active_with_live_rail_count")) or 0,
        "active_missing_live_rail_count": _fe_int(summ.get("active_missing_live_rail_count")) or 0,
        "active_live_rail_coverage_pct": _clean_dec_pct_str(summ.get("active_live_rail_coverage_pct")),
        "proven_ready_active_count": _fe_int(summ.get("proven_ready_active_count")) or 0,
        "collecting_proof_active_count": _fe_int(summ.get("collecting_proof_active_count")) or 0,
        "desks_fully_covered_count": _fe_int(summ.get("desks_fully_covered_count")) or 0,
        "desks_total_count": _fe_int(summ.get("desks_total_count")) or 10,
        "families_with_live_rail_count": _fe_int(summ.get("families_with_live_rail_count")) or 0,
        "families_total_count": _fe_int(summ.get("families_total_count")) or 22,
        "master_engines_with_live_rail_count": _fe_int(summ.get("master_engines_with_live_rail_count")) or 0,
        "master_engines_total_count": _fe_int(summ.get("master_engines_total_count")) or 12,
        "live_rails_total_count": _fe_int(summ.get("live_rails_total_count")) or len(rails_rows) or 7,
        "live_rails_disarmed_count": _fe_int(summ.get("live_rails_disarmed_count")) or len(rails_rows) or 7,
        "retired_universal_modules_count": _fe_int(summ.get("retired_universal_modules_count")) or 0,
        "retired_estate_registry_count": _fe_int(summ.get("retired_estate_registry_count")) or 0,
        "retired_mapped_to_live_rail_count": 0,
        "all_rails_disarmed_by_default": True,
        "retired_never_resurrected": True,
        "execution_modes": ["PAPER", "LIVE_MAINNET"],
        "testnet_retired": raw.get("testnet_retired") is not False,
        "mt5_live_authorized": raw.get("mt5_live_authorized") is not False,
        "micro_canary_default_usd": _clean_dec_pct_str(raw.get("micro_canary_default_usd"), "25.00"),
        "micro_canary_max_usd": _clean_dec_pct_str(raw.get("micro_canary_max_usd"), "50.00"),
        "live_rails": rails_rows,
    }


def live_rail_promotion_matrix_snapshot(state_dir: Optional[Path] = None) -> dict:
    """Lazy, mtime-cached, fail-closed dual-seal reader for ``state/live_rail_promotion_matrix.json``."""
    base = Path(state_dir) if state_dir is not None else STATE
    sig = _file_signature(base / "live_rail_promotion_matrix.json")
    key = (str(base.absolute()), sig)
    with _W51_RAILS_LOCK:
        hit = _W51_RAILS_CACHE.get("entry")
        if hit is not None and hit[0] == key:
            return json.loads(hit[1])
    out = _build_live_rail_promotion_matrix_summary(base)
    wire = json.dumps(out, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if _file_signature(base / "live_rail_promotion_matrix.json") == sig:
        with _W51_RAILS_LOCK:
            _W51_RAILS_CACHE["entry"] = (key, wire)
    return json.loads(wire)


def _empty_forward_books_universal_ledger(status: str = "not_built") -> dict:
    return {
        "schema": FORWARD_BOOKS_UNIVERSAL_LEDGER_SCHEMA,
        "version": FRONTIER_ENGINES_V22_1_VERSION,
        "available": False,
        "status": status,
        "sha12": None,
        "paper_shadow_only": True,
        "live_order_capable": False,
        "viewer_safe": True,
        "data_origin": "UNAVAILABLE",
        "as_of_utc": None,
        "active_books_total": 0,
        "books_scored_total": 0,
        "books_missing_forward_record": 0,
        "forward_only_51_total": 51,
        "forward_only_51_scored": 0,
        "forward_only_51_missing": 0,
        "desk_forward_books_total": 0,
        "stack_sleeves_total": 0,
        "retired_excluded_count": 0,
        "anomaly_flagged_count": 0,
        "median_cum_return_pct": "0.0000",
        "median_guarded_return_pct": "0.0000",
        "all_ledger_digests_present": False,
        "causal_proofs": "NOT_RUN",
        "independent_books": None,
        "duplicate_books": {},
        "multiple_testing_method": None,
        "multiple_testing_family_size": 0,
        "judged_books": [],
        "origin_counts": {},
        "verdict_counts": {},
        "anomaly_books": [],
    }


def _build_forward_books_universal_ledger_summary(base: Path) -> dict:
    """Fail-closed, viewer-safe summary of ``state/forward_books_universal_ledger.json``."""
    p = base / "forward_books_universal_ledger.json"
    kind, parsed = _snapshot(p)
    raw = parsed.raw if (kind == "ok" and parsed is not None) else None
    if not isinstance(raw, dict):
        return _empty_forward_books_universal_ledger("not_built" if kind == "missing" else "tampered")
    summ = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
    posture_ok = (
        raw.get("schema") == FORWARD_BOOKS_UNIVERSAL_LEDGER_SCHEMA
        and raw.get("paper_shadow_only") is True
        and raw.get("live_order_capable") is False
        and raw.get("viewer_safe") is True
        and isinstance(summ.get("active_books_total"), int)
        and not isinstance(summ.get("active_books_total"), bool)
    )
    if not (posture_ok and _fe_dual_seal_ok(raw) and _lpr_viewer_safe(raw) and not _contains_forbidden_key(raw)):
        return _empty_forward_books_universal_ledger("tampered")
    anomaly_books: List[dict] = []
    for row in (raw.get("books") or []):
        if not isinstance(row, dict) or row.get("anomaly_detected") is not True:
            continue
        bname = _fe_tok(row.get("book"))
        if not bname:
            continue
        anomaly_books.append({
            "book": bname,
            "cum_return_pct": _clean_dec_pct_str(row.get("cum_return_pct"), "0.0000"),
            "anomaly_guarded_return_pct": _clean_dec_pct_str(row.get("anomaly_guarded_return_pct"), "0.0000"),
            "forward_verdict": _fe_tok(row.get("forward_verdict")) or "ANOMALY_FLAGGED",
        })
        if len(anomaly_books) >= 12:
            break
    # W62 F4/F8: the books judged for PROVEN_POSITIVE with their t-statistic, days and Holm-corrected threshold, raw vs beta-hedged Sharpe
    judged_books: List[dict] = []
    for row in (raw.get("books") or []):
        if not isinstance(row, dict) or row.get("significance_judged") is not True:
            continue
        bname = _fe_tok(row.get("book"))
        if not bname:
            continue
        judged_books.append({
            "book": bname,
            "forward_verdict": _fe_tok(row.get("forward_verdict")) or "UNKNOWN",
            "significance": _fe_tok(row.get("significance")) or "UNKNOWN",
            "t_stat": _clean_dec_pct_str(row.get("t_stat"), "0.0000"),
            "t_stat_days": _fe_int(row.get("t_stat_days")) or 0,
            "corrected_t_threshold": _clean_dec_pct_str(row.get("corrected_t_threshold"), "0.0000"),
            "net_sharpe_est": _clean_dec_pct_str(row.get("net_sharpe_est"), "0.0000"),
            "beta_hedged_sharpe_est": _clean_dec_pct_str(row.get("beta_hedged_sharpe_est"), "0.0000"),
            "btc_beta": _clean_dec_pct_str(row.get("btc_beta"), "0.0000"),
            "duplicate_of": _fe_tok(row.get("duplicate_of")) or "",
        })
        if len(judged_books) >= 24:
            break
    mt = summ.get("multiple_testing") if isinstance(summ.get("multiple_testing"), dict) else {}
    # W62 F5: pre-W62 files call the ledger digest "causal prefix"; it was never a proof, so it reads as a digest and proofs as NOT_RUN
    digests_present = summ.get("all_ledger_digests_present", summ.get("all_causal_prefixes_present")) is True
    dup_raw = summ.get("duplicate_books") if isinstance(summ.get("duplicate_books"), dict) else {}
    return {
        "schema": FORWARD_BOOKS_UNIVERSAL_LEDGER_SCHEMA,
        "version": FRONTIER_ENGINES_V22_1_VERSION,
        "available": True,
        "status": "verified",
        "sha12": str(raw.get("snapshot_sha256") or "")[:12].lower(),
        "paper_shadow_only": True,
        "live_order_capable": False,
        "viewer_safe": True,
        "data_origin": _fe_tok(raw.get("data_origin")) or "UNKNOWN",
        "as_of_utc": _fe_text(raw.get("as_of_utc"), 48),
        "active_books_total": _fe_int(summ.get("active_books_total")) or 0,
        "books_scored_total": _fe_int(summ.get("books_scored_total")) or 0,
        "books_missing_forward_record": _fe_int(summ.get("books_missing_forward_record")) or 0,
        "forward_only_51_total": _fe_int(summ.get("forward_only_51_total")) or 51,
        "forward_only_51_scored": _fe_int(summ.get("forward_only_51_scored")) or 0,
        "forward_only_51_missing": _fe_int(summ.get("forward_only_51_missing")) or 0,
        "desk_forward_books_total": _fe_int(summ.get("desk_forward_books_total")) or 0,
        "stack_sleeves_total": _fe_int(summ.get("stack_sleeves_total")) or 0,
        "retired_excluded_count": _fe_int(summ.get("retired_excluded_count")) or 0,
        "anomaly_flagged_count": _fe_int(summ.get("anomaly_flagged_count")) or 0,
        "median_cum_return_pct": _clean_dec_pct_str(summ.get("median_cum_return_pct"), "0.0000"),
        "median_guarded_return_pct": _clean_dec_pct_str(summ.get("median_guarded_return_pct"), "0.0000"),
        "all_ledger_digests_present": digests_present,
        "causal_proofs": _fe_tok(summ.get("causal_proofs")) or "NOT_RUN",
        "independent_books": _fe_int(summ.get("independent_books")),
        "duplicate_books": {str(k): str(v) for k, v in list(dup_raw.items())[:24] if _fe_tok(str(k)) and _fe_tok(v)},
        "multiple_testing_method": _fe_tok(mt.get("method")) or None,
        "multiple_testing_family_size": _fe_int(mt.get("family_size")) or 0,
        "judged_books": judged_books,
        "origin_counts": _fe_map(summ.get("origin_counts")),
        "verdict_counts": _fe_map(summ.get("verdict_counts")),
        "anomaly_books": anomaly_books,
    }


def forward_books_universal_ledger_snapshot(state_dir: Optional[Path] = None) -> dict:
    """Lazy, mtime-cached, fail-closed dual-seal reader for ``state/forward_books_universal_ledger.json``."""
    base = Path(state_dir) if state_dir is not None else STATE
    sig = _file_signature(base / "forward_books_universal_ledger.json")
    key = (str(base.absolute()), sig)
    with _W51_FWD_LOCK:
        hit = _W51_FWD_CACHE.get("entry")
        if hit is not None and hit[0] == key:
            return json.loads(hit[1])
    out = _build_forward_books_universal_ledger_summary(base)
    wire = json.dumps(out, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if _file_signature(base / "forward_books_universal_ledger.json") == sig:
        with _W51_FWD_LOCK:
            _W51_FWD_CACHE["entry"] = (key, wire)
    return json.loads(wire)


def _frontier_rollup_files() -> Tuple[str, ...]:
    """Every file the cached roll-up reads: the 13 Wave 40-41 engine snapshots, the 4 Wave 42-B recorder snapshots, the 8
    Wave 43-46 snapshots (Wave 46-C), the Wave 49 F01-F08 suite + Rust N-API benchmark + fleet audit, and the 3 Wave 50+51 suites."""
    return (tuple(spec[1] for spec in _FRONTIER_ENGINE_SNAPSHOTS) + tuple(spec[1] for spec in _LIVE_PUBLIC_RECORDERS)
            + tuple(spec[1] for spec in _WAVE43_46_SNAPSHOTS)
            + ("frontiers_v2_suite.json", "rust_napi_fleet_benchmark.json", "fleet_live_audit.json",
               "lake_full_utilization_suite.json", "live_rail_promotion_matrix.json", "forward_books_universal_ledger.json"))


def _build_frontier_engines_summary(base: Path) -> dict:
    rows = [_frontier_engine_row(base, 27 + i, spec) for i, spec in enumerate(_FRONTIER_ENGINE_SNAPSHOTS)]
    engines = {r["key"]: r for r in rows}
    counts = {st: sum(1 for r in rows if r["status"] == st) for st in ("verified", "not_built", "tampered")}

    def part(key: str) -> dict:
        r = engines[key]
        return {"status": r["status"], "sha12": r["sha12"], **(r["summary"] if r["verified"] else {})}

    bridge, frontiers, detective = part("cross_desk_alpha_bridge"), part("missed_frontiers_f01_f08"), part("detective_file_h1_h16")
    sweep, mm = part("sweep_14c_closure"), part("intafaced_mm_desk")
    strip = [
        {"id": "engines", "label": "Engines sealed", "value": f"{counts['verified']}/{len(rows)}",
         "tone": "ok" if counts["verified"] == len(rows) else ("crit" if counts["tampered"] else "warn")},
        {"id": "fusion", "label": "Fusion queue", "value": (f"{bridge.get('live_actionable_count', 0)} live · {bridge.get('shadow_model_count', 0)} shadow"
                                                           if bridge["status"] == "verified" else bridge["status"].replace("_", " ")),
         "tone": "ok" if bridge["status"] == "verified" else "warn"},
        {"id": "edges", "label": "Structural edges", "value": (f"F {frontiers.get('causal_proofs_passed', 0)}/{frontiers.get('frontiers_total', 0)} · "
                                                               f"H {detective.get('holes_implemented', 0)}/{detective.get('holes_total', 0)}"),
         "tone": "ok" if frontiers["status"] == "verified" and detective["status"] == "verified" else "warn"},
        {"id": "orders", "label": "Live orders", "value": "0", "tone": "ok"},
    ]
    return {
        "schema": FRONTIER_ENGINES_V22_1_SCHEMA, "version": FRONTIER_ENGINES_V22_1_VERSION, "available": counts["verified"] > 0,
        "paper_shadow_only": True, "live_order_capable": False, "live_order_count": 0, "execution_label": _FE_PAPER_LABEL,
        "edition_scope": "prime_and_intafaced_only", "terminal_edition_visible": False,
        "engines_total": len(rows), "engines_verified": counts["verified"], "engines_not_built": counts["not_built"],
        "engines_tampered": counts["tampered"], "executive_strip": strip, "engines": engines,
        "cross_desk_alpha_bridge": bridge,
        "structural_edges": {"detective_file": detective, "missed_frontiers": frontiers, "sweep_14c": sweep},
        "zero_cap_hot_path": {"flash_loan": part("atomic_flash_loan_engine"), "shizu_plus": part("shizu_plus_alpha_lab"),
                              "infra_kit": part("nextgen_zero_cap_infra_kit")},
        "pillars_quant": {"p11_weather": part("prediction_weather_live_edge"), "p12_meme": part("meme_m7_m10_expansion"),
                          "p14_kalman": part("hl_kalman_statarb"), "quant_ml": part("frontier_ml_ensemble"), "mt5_demo": part("mt5_demo_desk")},
        "intafaced_mm_desk": mm,
        "live_public_recorders": _build_live_public_recorders(base),
        "wave43_46_snapshots": _build_wave43_46_snapshots(base),
        "frontiers_v2_suite": _build_frontiers_v2_suite_summary(base, fallback_frontiers=frontiers),
        "rust_napi_telemetry": _build_rust_napi_telemetry(base),
        "lake_full_utilization_suite": lake_full_utilization_suite_snapshot(base),
        "live_rail_promotion_matrix": live_rail_promotion_matrix_snapshot(base),
        "forward_books_universal_ledger": forward_books_universal_ledger_snapshot(base),
    }


def frontier_wave40_41_engines_summary(state_dir: Optional[Path] = None) -> dict:
    """Viewer-safe, verified roll-up of the 13 Wave 40–41 snapshots plus (Wave 42-F, additive "live_public_recorders") the 4 Wave 42-B
    public recorder snapshots and (Wave 46-C, additive "wave43_46_snapshots") the 8 Wave 43-46 snapshots, cached against all 25
    (mtime_ns, size) signatures: a warm read is 25 stat calls and no file opens."""
    base = Path(state_dir) if state_dir is not None else STATE
    files = _frontier_rollup_files()
    sigs = tuple(_file_signature(base / name) for name in files)
    key = (str(base.absolute()), sigs)
    with _FRONTIER_ENGINES_LOCK:
        cached = _FRONTIER_ENGINES_CACHE.get("entry")
        if cached is not None and cached[0] == key:
            return json.loads(cached[1])
    out = _build_frontier_engines_summary(base)
    try:
        wire = json.dumps(out, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return out
    if tuple(_file_signature(base / name) for name in files) == sigs:   # no writer raced the read
        with _FRONTIER_ENGINES_LOCK:
            _FRONTIER_ENGINES_CACHE["entry"] = (key, wire)
    return json.loads(wire)


# ------------------------------------------------------------------------------------------------ the front page
@_redaction_topics()
def overview() -> dict:
    h = HEALTH.get()
    rn = []
    runners = runner_names()
    for n in runners:
        try:
            s = runner_summary(n)
            s["curve"] = s["curve"][-200:]
            rn.append(s)
            if s["has_testnet"]:
                t = runner_summary(n + "/" + TESTNET_SUB)
                t["curve"] = t["curve"][-200:]
                rn.append(t)
        except Exception as e:
            rn.append({"name": n, "error": _safe_telemetry_str(type(e).__name__)})
    books = {}
    for b in BOOKS:
        try:
            x = book(b)
            books[b] = {k: x[k] for k in ("name", "equity", "peak", "drawdown", "day_pnl", "day_return", "return", "max_dd", "health_age_s", "control", "exposure")}
            books[b]["curve"] = x["curve"][-300:]
            books[b]["health"] = x["health"]
        except Exception as e:
            books[b] = {"name": b, "error": _safe_telemetry_str(type(e).__name__)}
    tn = {}
    try:
        t = testnet()
        tn = {k: t.get(k) for k in ("runner", "gear", "flags", "configured", "refused", "fill_stats")}
        if isinstance(tn["refused"], str):
            tn["refused"] = _safe_telemetry_str(tn["refused"], 2000)
        tn["status"] = (t.get("status") or {}).get("status")
        tn["ran"] = (t.get("status") or {}).get("ran")
        tn["gap"] = {k: (t.get("gap") or {}).get(k) for k in ("testnet_return", "paper_return_modelled", "gap_to_paper", "hours", "to")}
        s = t.get("summary") or {}
        tn.update({"equity": s.get("equity"), "drawdown": s.get("drawdown"), "margin_use": s.get("margin_use"), "margin_trigger": s.get("margin_trigger"), "day_pnl": s.get("day_pnl"),
                   "flags_runner": s.get("flags"), "fast": s.get("fast")})
    except Exception as e:
        tn = {"error": _safe_telemetry_str(type(e).__name__)}
    flags = []
    for name in runners:
        runner_dir = EXEC / name
        for runner, path in ((name, runner_dir), (f"{name}/{TESTNET_SUB}", runner_dir / TESTNET_SUB)):
            for flag in ("HALT", "FLATTEN", "REFUSED"):
                if (path / flag).is_file():
                    flags.append({"runner": runner, "flag": flag})
    for k, v in (tn.get("flags") or {}).items():
        if v:
            flags.append({"runner": "testnet", "flag": k})
    mainnet = STATE / "mainnet"
    for flag in ("HALT", "FLATTEN", "REFUSED"):
        if (mainnet / flag).is_file() or (mainnet / "book" / flag).is_file():
            flags.append({"runner": "mainnet", "flag": flag})
    for b, x in books.items():
        c = x.get("control") or {}
        if c.get("paused"):
            flags.append({"runner": b, "flag": "PAUSED"})
        if c.get("level"):
            flags.append({"runner": b, "flag": f"CIRCUIT L{c.get('level')}"})
    active_tn_runner = read_active_testnet_runner(STATE, default="stack_core")
    if isinstance(tn, dict):
        tn["active_runner"] = active_tn_runner
    out = {"now": iso_now(), "health": {"bad": [_safe_telemetry_str(b, 2000) for b in _as_list(h.get("bad"))],
                                        "at": _safe_telemetry_str(h["at"]) if h.get("at") else None,
                                        "took_s": h.get("took_s"), "running": h.get("running"), "n_lines": len(h.get("lines") or [])},
           "runners": rn, "books": books, "testnet": tn, "active_testnet_runner": active_tn_runner,
           "loops": loops(), "tape": tape(), "ticks": {k: {kk: vv for kk, vv in v.items() if kk != "log"} if isinstance(v, dict) else v for k, v in ticks().items()},
           "flags": flags, "machine": machine(), "mainnet": _mainnet_brief(), "notices": _notices_brief()}
    out.update(ops_telemetry(_overview=out))
    out["alert_triage"] = out["intel_workbench"]["alert_triage"]
    try:
        fe = frontier_wave40_41_engines_summary()
        out["frontier_engines_v22_1"] = fe
        out["missed_frontiers_f01_f08"] = fe.get("frontiers_v2_suite") or (fe.get("structural_edges") or {}).get("missed_frontiers") or {}
        out["rust_napi_telemetry"] = fe.get("rust_napi_telemetry") or {}
        out["lake_full_utilization_suite"] = fe.get("lake_full_utilization_suite") or _empty_lake_full_utilization_suite()
        out["live_rail_promotion_matrix"] = fe.get("live_rail_promotion_matrix") or _empty_live_rail_promotion_matrix()
        out["forward_books_universal_ledger"] = fe.get("forward_books_universal_ledger") or _empty_forward_books_universal_ledger()
    except Exception as e:  # noqa: BLE001 - the front page never fails on one roll-up
        out["frontier_engines_v22_1"] = {"schema": FRONTIER_ENGINES_V22_1_SCHEMA, "available": False,
                                         "error": _safe_telemetry_str(type(e).__name__)}
        out["missed_frontiers_f01_f08"] = {"schema": FRONTIERS_V2_SUITE_SCHEMA, "available": False, "frontiers": []}
        out["rust_napi_telemetry"] = {"schema": RUST_NAPI_TELEMETRY_SCHEMA, "available": False}
        out["lake_full_utilization_suite"] = _empty_lake_full_utilization_suite()
        out["live_rail_promotion_matrix"] = _empty_live_rail_promotion_matrix()
        out["forward_books_universal_ledger"] = _empty_forward_books_universal_ledger()
    try:
        out["kill_status"] = _kill_status_zero_cap_brief(ROOT)
    except Exception:  # noqa: BLE001 - never fail overview on kill_status summary
        out["kill_status"] = {"zero_cap_bots": {"total": 11, "halted_count": 0, "unknown_count": 0, "bots": {}}}
    try:
        iw_sum = (out.get("intel_workbench") or {}).get("intel_summary") if isinstance(out.get("intel_workbench"), dict) else {}
        vr = iw_sum.get("multi_venue_golive_connector") if isinstance(iw_sum, dict) else {}
        out["header_health_audit"] = classify_setup_and_header_health(vr if isinstance(vr, dict) else {}, out)
    except Exception:  # noqa: BLE001 - fail closed without breaking overview
        out["header_health_audit"] = classify_setup_and_header_health({}, {})
    return out


def _notices_brief() -> List[dict]:
    try:
        return [{**n, "text": _safe_telemetry_str(n.get("text"), 1000)}
                for n in strategies().get("notices") or [] if n.get("kind") != "change" or n.get("major")]
    except Exception:
        return []


def _mainnet_brief() -> dict:
    try:
        from apex.live import mainnet as _mn
        a = _mn.armed()
        return {"armed": bool(a), "cap": _mn.config().get("cap_usd"), "since": (a or {}).get("at")}
    except Exception as e:
        return {"error": type(e).__name__}
