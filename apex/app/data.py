"""Readers for the Control Center. Read-only: nothing here writes outside state/app.

Every reader works from what the runners, scorers and loops already leave on disk, so the app shows exactly what the
system itself sees. A missing or unreadable file is reported as missing, never guessed.
"""
from __future__ import annotations

import hashlib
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
# The stacks' margin is a model, not an exchange's figure: portfolio margin, the spot HYPE as collateral at 65% LTV, perps at 5x and the
# hedge at 10x (stack_exec.margin_use). Mainnet refuses portfolio margin. The book is fitted to MODEL_MARGIN_TARGET; the hourly watch
# cuts it back when it passes the trigger (stack_exec.MARGIN_CAP), which a runner's last_run.json names as margin_trigger when it does.
MODEL_MARGIN_TARGET = 0.80
MODEL_MARGIN_TRIGGER = 0.90
from ..runner_names import PAPER_RUNNERS as RUNNER_ORDER  # noqa: E402  (one list, apex/runner_names.py)
from ..runner_names import STACK_RUNNERS as TESTNET_RUNNERS  # noqa: E402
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


def _topics() -> list:
    """The configured ntfy topic and the path of APEX_ALERT_URL: whoever has either can read and send the owner's alerts."""
    out = []
    try:
        from urllib.parse import urlsplit
        from apex import alert_config as AC
        t = str(AC.load().get("topic") or "").strip()
        if t:
            out.append(t)
        env = os.environ.get("APEX_ALERT_URL", "").strip()
        tail = urlsplit(env).path.strip("/") if env else ""
        if tail:
            out.append(tail)
    except Exception:
        pass
    return [t for t in out if len(t) >= 6]


def redact(text: str) -> str:
    for rx, rep in _SECRET_RE:
        text = rx.sub(rep, text)
    text = _BARE_HEX64.sub("[redacted-64-hex]", text)
    for t in _topics():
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
    out = {"config": {k: cfg[k] for k in ("address", "agent_address", "cap_usd", "max_dd", "max_day", "runner", "hedge")},
           "hard_cap": mn.HARD_CAP_USD, "arm_phrase": mn.arm_phrase(cfg), "armed": mn.armed(),
           "halt": mn.HALT.exists(), "flatten": mn.FLATTEN.exists(), "launcher": mn.key_in_place(cfg)[0],      # the PC's launcher file, or a server's checked env-file key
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
        out.append({"name": n, "label": f"{label} ({note})" if note.startswith("not started") else label, "running": running, "pid": pid, "proc": info, "note": note})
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
            **ops_telemetry(),
            "child_errors": [{"name": p.name, "age_s": age_s(p), "size": p.stat().st_size} for p in child if p.is_file()]}


# ------------------------------------------------------------------------------------------------ ops sentinel, carry margin defense & data lake telemetry (viewer-safe)
_ADDR_MASK_RE = re.compile(r"0x[0-9a-fA-F]{40}(?![0-9a-fA-F])")
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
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


def _safe_telemetry_str(val: Any, limit: int = 240) -> str:
    """Redact secrets, mask any 0x wallet address, and scrub local host paths for viewer-safe telemetry."""
    s = redact(str(val or ""))
    s = _ADDR_MASK_RE.sub(lambda m: m.group(0)[:6] + "…" + m.group(0)[-4:], s)
    for root_variant in dict.fromkeys((str(ROOT), str(ROOT).replace("\\", "/"), str(ROOT).replace("/", "\\"))):
        if root_variant and root_variant in s:
            s = s.replace(root_variant, "<apex>")
    # Preserve repo-relative state/... tails while stripping any host prefix before /state/.
    s = re.sub(r"(?:[A-Za-z]:[\\/]|/(?:Users|home|root|tmp|var)/)[^\s\"'<>]*?[\\/]state[\\/]([^\s\"'<>]+)", lambda m: "state/" + m.group(1).replace("\\", "/"), s)
    s = re.sub(r"(?:[A-Za-z]:[\\/]|/(?:Users|home|root)/)[^\s\"'<>]+", "<path>", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:limit]


def _read_json_strict(path: Path) -> Tuple[str, Any]:
    """Return ('missing', None), ('corrupt', None), or ('ok', parsed_obj) without raising."""
    if not path.is_file():
        return "missing", None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "corrupt", None
    return ("ok", raw) if isinstance(raw, dict) else ("corrupt", None)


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
    snap_age = max(0.0, now_utc() - checked_at_ms / 1000.0) if checked_at_ms is not None else age_s(p)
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

    kind, raw = _read_json_strict(p)
    if kind == "missing":
        return _empty("MISSING")
    if kind == "corrupt":
        return _empty("CRIT", err="state/telemetry_spine.json is unreadable or corrupt", file_age=age_s(p))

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
            payload_no_sha = {k: v for k, v in raw.items() if k != "snapshot_sha256"}
            try:
                canon = json.dumps(payload_no_sha, sort_keys=True, separators=(",", ":"), allow_nan=False)
                hash_verified = hashlib.sha256(canon.encode("utf-8")).hexdigest() == sha_clean.lower()
            except (TypeError, ValueError):
                hash_verified = False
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


def ops_telemetry() -> dict:
    """Combined viewer-safe operational telemetry bundle (sentinel, carry margin defense, data lake, multi-venue telemetry spine)."""
    return {
        "ops_sentinel": ops_sentinel_snapshot(),
        "margin_defense": carry_margin_defense_snapshot(),
        "data_lake": catalog_manifest_snapshot(),
        "telemetry_spine": telemetry_spine_snapshot(),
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
        tn.update({"equity": s.get("equity"), "drawdown": s.get("drawdown"), "margin_use": s.get("margin_use"), "margin_trigger": s.get("margin_trigger"), "day_pnl": s.get("day_pnl"),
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
            "flags": flags, "machine": machine(), "mainnet": _mainnet_brief(), "notices": _notices_brief(),
            **ops_telemetry()}


def _notices_brief() -> List[dict]:
    try:
        return [n for n in strategies().get("notices") or [] if n.get("kind") != "change" or n.get("major")]   # the overview: admissions, cuts and reviews only
    except Exception:
        return []


def _mainnet_brief() -> dict:
    try:
        from apex.live import mainnet as _mn
        a = _mn.armed()
        return {"armed": bool(a), "cap": _mn.config().get("cap_usd"), "since": (a or {}).get("at")}
    except Exception as e:
        return {"error": type(e).__name__}
